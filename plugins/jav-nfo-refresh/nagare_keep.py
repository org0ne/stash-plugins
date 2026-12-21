"""Write only sidecars belonging to one verified Nagare destination."""
import os
from pathlib import Path
import re
import stat
import tempfile
from types import SimpleNamespace
import xml.etree.ElementTree as ET


def publish(path, writer, replace=False):
    if path.is_symlink():
        raise ValueError("Refusing linked sidecar")
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temp = Path(tmp.name)
    try:
        writer(temp)
        temp.chmod(mode)
        if replace:
            temp.replace(path)
        elif path.exists():
            if path.read_bytes() != temp.read_bytes():
                raise ValueError("Existing Nagare subtitles differ")
        else:
            # Mounted NAS filesystems may not support hard links.
            with path.open("xb") as dest:
                dest.write(temp.read_bytes())
    finally:
        temp.unlink(missing_ok=True)


def sync(plugin, stash, cfg, args):
    if cfg.dry_run:
        raise ValueError("Dry runs cannot finalize a promotion")
    if not cfg.write_nfo:
        raise ValueError("NFO writes disabled")
    scene = stash.find_scene(int(args["scene_id"]), fragment=plugin.SCENE_FRAGMENT)
    path = Path(args["path"])
    code = args["code"]
    if (not scene or scene.get("code") != code or not code or not path.is_absolute()
            or [f["path"] for f in scene["files"]] != [str(path)]
            or not path.is_file() or path.is_symlink() or path.suffix.lower() not in
            (".mp4", ".mkv", ".avi", ".wmv", ".m4v", ".mov", ".ts", ".m2ts", ".mpg", ".mpeg")
            or code.casefold() not in path.stem.casefold()
            or not any(t["name"] == "Watch: trial" for t in scene["tags"])):
        raise ValueError("Expected one verified trial file at its permanent path")
    scene["tags"] = [t for t in scene["tags"] if t["name"] != "Watch: trial"]
    run = SimpleNamespace(drive_wait_exhausted=False, javstash_endpoint=plugin.javstash_endpoint_and_key(stash, cfg)[0])
    ctx = plugin.SceneContext(scene, cfg, run)
    nfo = path.with_suffix(".nfo")
    if nfo.is_symlink() or nfo.with_suffix(".nfo.bak").is_symlink() or ctx.load_nfo():
        raise ValueError("Unsafe or unreadable NFO")
    exists = ctx.root is not None
    if exists and ctx.root.tag != "movie":
        raise ValueError("Unexpected NFO type")
    if not exists:
        ctx.root = ET.Element("movie")
        ctx.tree = ET.ElementTree(ctx.root)
        ctx.nfo_path = nfo
        ctx.nfo_before = ctx.nfo_snapshot()
    plugin.sync_stash_to_nfo(ctx, run)
    if ctx.root is not None and ctx.nfo_changed():
        if exists:
            plugin.core.backup_nfo_file(nfo, "once")
        publish(nfo, lambda p: plugin.core.write_nfo(ctx.tree, p), replace=exists)
    root = ET.parse(nfo).getroot()
    for field, key in (("title", "title"), ("details", "plot"), ("code", "tagline")):
        if scene.get(field) and (root.findtext(key) or "").strip() != scene[field].replace("\r\n", "\n").strip():
            raise ValueError("NFO verification failed")
    track = args.get("track")
    if track:
        text = track["text"]
        if len(text) > 5000000 or not re.match(r"1\n\d+:\d\d:\d\d,\d{3} --> ", text):
            raise ValueError("Invalid subtitle track")
        suffix = ".en.srt"
        if track["partial"]:
            # Stash matches only basename[.language].extension.
            suffix = ".en.vtt"
            text = "WEBVTT\n\nNOTE Nagare partial translation\n\n" + re.sub(
                r"(?m)^(\d+:\d+:\d+),(\d+) --> (\d+:\d+:\d+),(\d+)$", r"\1.\2 --> \3.\4", text)
        if any(path.with_suffix(ext).exists() for ext in (".en.srt", ".en.vtt", ".eng.srt", ".eng.vtt")):
            candidate = path.with_suffix(suffix)
            if candidate.is_symlink() or not candidate.exists() or candidate.read_text(encoding="utf-8") != text:
                # A previously curated English track wins. Archive this translation separately.
                suffix = ".nagare-partial.en.vtt" if track["partial"] else ".nagare.en.srt"
        publish(path.with_suffix(suffix), lambda p: p.write_text(text, encoding="utf-8"))
    return {"synced": True, "captions": bool(track)}
