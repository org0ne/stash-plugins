#!/usr/bin/env python3
"""
censored-archiver.py -- Stash plugin entry point.

Finds every censored scene whose studio code (scene.code, trimmed, case
ignored) is also the code of a scene in one of the reference libraries
(restored versions: LTX, Jasna DL, ...) and moves its whole scene folder
into the archive root, mirroring the tree:

  Censored/Censored HD/ABP-984 .../  ->  Archived/Censored/Censored HD/ABP-984 .../

Videos go through Stash's moveFiles, so each scene keeps its id, metadata,
history and captions and no scan is needed; the other files in the folder
(NFO, artwork, subtitles, extrafanart/, ...) follow by rename once every
video has arrived. Nothing is overwritten or deleted. The run stops at the
first error, and every moved folder is appended to a JSONL undo log.

Invoked by Stash with a JSON payload on stdin:
  {"server_connection": {...}, "args": {"mode": "check"|"archive", "dry_run": bool}}
  {"server_connection": {...}, "args": {"mode": "trash", "scene_ids": "1,2", "trash_root": "...", "dry_run": bool}}
  (trash: jav-scout's upgrade Accept, through runPluginOperation; the named
  scenes' censored folders move to the trash root, mirrored like the archive)
  {"server_connection": {...}, "args": {"mode": "join", "folder": "...", "parts": ["X-pt1.wmv", ...],
   "name": "X", "target": "...", "trash_root": "...", "copies": bool, "reencode": bool, "dry_run": bool}}
  (join: jav-scout's Multi-part page; the parts are joined into <target>/<name>.mp4|.mkv
  with their subtitles, then trashed like the trash mode, or deleted when
  they are copies; the result comes back as JSON. reencode: parts that
  can't be copied together (WMV2 parts with their own encoder settings, say)
  are decoded each with its own and encoded once as H.264 + AAC MP4 at part
  1's size. Copies may be joined into
  a subfolder of their own staging folder, for an upgrade javinizer then
  organizes there)
  {"server_connection": {...}, "args": {"mode": "place", "source": "...", "target": "...",
   "extras_folder": "...", "extras_name": "X"}}
  (place: jav-scout's upgrade Accept with "join the parts"; the folder javinizer
  organized in the staging folder moves to <target> under a censored root, or
  under a reference root for an LTX copy (0.8.0), with the joined file's subtitles renamed after the video)
  {"server_connection": {...}, "args": {"mode": "unstage", "folder": ".../usenet/X"}}
  (unstage: deletes a staging folder of jav-scout's, outside every library)

Everything that needs no Stash lives in censored_archiver_core.py.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import stashapi.log as log
from stashapi.stashapp import StashInterface

import censored_archiver_core as core
import join_core as jc

PLUGIN_ID = "censored-archiver"
PLUGIN_VERSION = "0.8.0"

LOG_NAME = ".censored-archiver.jsonl"
SCENE_FRAGMENT = "id code files { id path }"


class Config:
    def __init__(self, settings: Dict[str, Any], args: Dict[str, Any]):
        def text(key: str) -> str:
            value = settings.get(key)
            return value.strip() if isinstance(value, str) else ""

        self.censored_roots = core.parse_roots(text("censoredRoots"))
        self.reference_roots = core.parse_roots(text("referenceRoots"))
        self.archive_root = core.clean_dir(core.unquote(text("archiveRoot")))
        # The undo log lives with the archive by default: plugin folders are
        # replaced when the plugin is updated from its source.
        self.log_file = core.unquote(text("logFile")) or (os.path.join(self.archive_root, LOG_NAME) if self.archive_root else "")
        self.clean_after = bool(settings.get("cleanAfter"))
        # trash mode (jav-scout's upgrade Accept): these scenes' censored
        # folders go to the trash root, mirrored like the archive.
        self.scene_ids = [x.strip() for x in str(args.get("scene_ids") or "").split(",") if x.strip()]
        self.trash_root = core.clean_dir(core.unquote(str(args.get("trash_root") or "")))
        self.mode = (args.get("mode") or "check").strip().lower()
        self.dry_run = bool(args.get("dry_run"))
        self.args = args

    def problems(self) -> List[str]:
        out = []
        if not self.censored_roots:
            out.append("Censored roots is not set")
        if not self.reference_roots:
            out.append("Reference roots is not set")
        if not self.archive_root:
            out.append("Archive root is not set")
        out += core.nesting_problems({"censored": self.censored_roots, "reference": self.reference_roots,
                                      "archive": [self.archive_root] if self.archive_root else []})
        return out


def path_filter(folder: str) -> dict:
    """Scenes with a file under `folder`. Stash splits an unquoted INCLUDES
    value into words ("Web Censored/" would match every "Censored" path),
    so the path goes in quotes unless it holds one itself."""
    value = folder.rstrip("/") + "/"
    if '"' not in value:
        value = f'"{value}"'
    return {"path": {"value": value, "modifier": "INCLUDES"}}


class ArchiveError(Exception):
    """Stops the run: something moved, or was about to, that should not."""


class Run:
    def __init__(self, stash: StashInterface, cfg: Config):
        self.stash = stash
        self.cfg = cfg
        self._libraries: Optional[List[str]] = None

    def library_paths(self) -> List[str]:
        if self._libraries is None:
            stashes = (self.stash.get_configuration("general { stashes { path } }") or {}) \
                .get("general", {}).get("stashes", [])
            self._libraries = [core.clean_dir(s["path"]) for s in stashes if s.get("path")]
        return self._libraries

    def scenes_under(self, roots: List[str]) -> List[dict]:
        """Every scene with a file under one of the roots, once each. The
        path filter is a substring match, so callers re-check with is_under."""
        seen: Dict[str, dict] = {}
        for root in roots:
            for scene in self.stash.find_scenes(f=path_filter(root), fragment=SCENE_FRAGMENT) or []:
                seen[scene["id"]] = scene
        return list(seen.values())

    def stash_files_under(self, folder: str) -> Dict[str, dict]:
        """Path -> scene for every scene file under the folder."""
        out: Dict[str, dict] = {}
        for scene in self.scenes_under([folder]):
            for f in scene.get("files") or []:
                if f.get("path") and core.is_under(f["path"], folder):
                    out[f["path"]] = scene
        return out

    # -- check -------------------------------------------------------------

    def check(self) -> None:
        cfg = self.cfg
        problems = cfg.problems()
        log.info(f"{PLUGIN_ID} {PLUGIN_VERSION}: check settings")
        libraries = self.library_paths()

        def covered(path: str) -> str:
            return core.covering_root(path, libraries) or ""

        for label, roots in (("Censored root", cfg.censored_roots), ("Reference root", cfg.reference_roots)):
            for root in roots:
                ok = os.path.isdir(root)
                count = self.stash.find_scenes(f=path_filter(root), filter={"per_page": 1}, fragment="id",
                                               get_count=True)[0]
                log.info(f"  {label}: {root} -- {'found' if ok else 'NOT FOUND'} on the Stash host, "
                         f"{count} scene(s), library {covered(root) or 'NONE'}")
                if not ok:
                    problems.append(f"{label.lower()} {root} is not a directory on the Stash host")
        if cfg.archive_root:
            ok = os.path.isdir(cfg.archive_root) and os.access(cfg.archive_root, os.W_OK)
            lib = covered(cfg.archive_root)
            log.info(f"  Archive root: {cfg.archive_root} -- {'writable' if ok else 'NOT a writable directory'}, "
                     f"library {lib or 'NONE'}")
            if not ok:
                problems.append(f"archive root {cfg.archive_root} is not a writable directory on the Stash host")
            if not lib:
                problems.append("no Stash library path covers the archive root; moveFiles only moves into a library")
        log.info(f"  Undo log: {cfg.log_file or '(none)'}")
        log.info(f"  Clean afterwards: {cfg.clean_after}")
        if problems:
            for p in problems:
                log.error(p)
            raise SystemExit(f"{len(problems)} problem(s) found; see above.")
        log.info("All checks passed.")

    # -- archive -----------------------------------------------------------

    def archive(self) -> None:
        cfg = self.cfg
        problems = cfg.problems()
        if problems:
            raise SystemExit("; ".join(problems) + " (Settings > Plugins > Censored Archiver).")
        tag = " [dry run]" if cfg.dry_run else ""
        log.info(f"{PLUGIN_ID} {PLUGIN_VERSION}{tag}: censored {cfg.censored_roots}, reference "
                 f"{cfg.reference_roots}, archive {cfg.archive_root}")
        if not cfg.dry_run and not os.path.isdir(cfg.archive_root):
            raise SystemExit(f"Archive root {cfg.archive_root} is not there (is the share mounted?)")

        refcodes = core.reference_codes(self.scenes_under(cfg.reference_roots), cfg.reference_roots)
        log.info(f"{len(refcodes)} distinct code(s) in the reference libraries")
        folders = core.merge_nested(core.candidate_folders(self.scenes_under(cfg.censored_roots),
                                                           cfg.censored_roots, refcodes))
        n_files = sum(len(c) for c in folders.values())
        log.info(f"{n_files} censored file(s) in {len(folders)} folder(s) have a reference version")

        c = {"moved": 0, "skipped": 0}
        moved_from: List[str] = []
        errors: List[str] = []
        for i, (folder, candidates) in enumerate(sorted(folders.items())):
            log.progress(i / max(1, len(folders)))
            try:
                outcome = self.archive_folder(folder, candidates)
            except ArchiveError as err:
                errors.append(str(err))
                # A real run stops here; a dry run lists every problem.
                if not cfg.dry_run:
                    break
                log.error(str(err))
                continue
            c[outcome] += 1
            if outcome == "moved":
                moved_from.append(folder)
        log.progress(1.0)

        if moved_from and cfg.clean_after and not cfg.dry_run:
            job = self.stash.metadata_clean(paths=moved_from, dry_run=False)
            log.info(f"Clean queued for {len(moved_from)} old folder(s) (job {job})")
        verb = "would move" if cfg.dry_run else "moved"
        summary = (f"Archive{tag}: {c['moved']} folder(s) {verb} to {cfg.archive_root}, {c['skipped']} skipped"
                   + (f"; undo log {cfg.log_file}" if c["moved"] and not cfg.dry_run and cfg.log_file else ""))
        if errors and not cfg.dry_run:
            log.error(errors[0])
            log.info(summary)
            raise SystemExit(f"Stopped at the first error: {errors[0]}")
        log.info(summary)
        if errors:
            raise SystemExit(f"{len(errors)} folder(s) would stop a real run; see above.")

    # -- trash ---------------------------------------------------------------

    def trash(self) -> None:
        """Move the folders of the given scenes (a replaced copy) to the trash
        root, the same way the archive moves them: scenes under a censored
        root, its mirror in the archive (an archived copy being replaced) or a
        reference root (an LTX copy, trashed so the archiver leaves the new
        censored copy alone until Jasna makes a new one). Anything that can't
        move whole fails the task, so the caller knows."""
        cfg = self.cfg
        if not cfg.censored_roots:
            raise SystemExit("Censored roots is not set (Settings > Plugins > Censored Archiver).")
        if not cfg.trash_root or not cfg.scene_ids:
            raise SystemExit("trash needs the scene_ids and trash_root arguments")
        if core.nesting_problems({"censored": cfg.censored_roots, "reference": cfg.reference_roots,
                                  "archive": [cfg.archive_root] if cfg.archive_root else [],
                                  "trash": [cfg.trash_root]}):
            raise SystemExit(f"trash root {cfg.trash_root} overlaps a censored, reference or archive root")
        sources = core.trash_sources(cfg.censored_roots, cfg.reference_roots, cfg.archive_root)
        roots = [r for r, _ in sources]
        tag = " [dry run]" if cfg.dry_run else ""
        log.info(f"{PLUGIN_ID} {PLUGIN_VERSION}{tag}: trash scenes {', '.join(cfg.scene_ids)} to {cfg.trash_root}")
        if not core.covering_root(cfg.trash_root, self.library_paths()):
            raise SystemExit(f"no Stash library covers {cfg.trash_root}; moveFiles only moves into a library")
        if not cfg.dry_run and not os.path.isdir(cfg.trash_root):
            raise SystemExit(f"Trash root {cfg.trash_root} is not there (is the share mounted?)")
        folders: Dict[str, List[dict]] = {}
        for sid in cfg.scene_ids:
            scene = self.stash.find_scene(sid, fragment=SCENE_FRAGMENT)
            if not scene:
                raise SystemExit(f"no scene {sid} in Stash")
            files = [f for f in scene.get("files") or [] if core.covering_root(f.get("path") or "", roots)]
            if not files:
                raise SystemExit(f"scene {sid} has no file under a censored root")   # jav-scout matches this text
            for f in files:
                folders.setdefault(os.path.dirname(f["path"]), []).append({
                    "scene_id": scene["id"], "code": core.norm_code(scene.get("code")) or "none",
                    "file_id": f["id"], "path": f["path"], "matched": ["upgrade"]})
        moved = []
        for folder, candidates in sorted(core.merge_nested(folders).items()):
            try:
                outcome = self.archive_folder(folder, candidates, cfg.trash_root, "trashed", sources)
            except ArchiveError as err:
                raise SystemExit(str(err)) from err
            if outcome != "moved":
                raise SystemExit(f"{os.path.basename(folder)} was not moved (see the log)")
            moved.append(folder)
        if moved and cfg.clean_after and not cfg.dry_run:
            job = self.stash.metadata_clean(paths=moved, dry_run=False)
            log.info(f"Clean queued for {len(moved)} old folder(s) (job {job})")
        log.info(f"Trash{tag}: {len(moved)} folder(s) {'would move' if cfg.dry_run else 'moved'} to {cfg.trash_root}")

    # -- join --------------------------------------------------------------

    def join(self) -> str:
        """Join a movie's parts into one file in `target` (a Censored HD/SD/VGA
        folder): the video by copying streams, each subtitle set merged with
        the parts' runtimes as offsets, part 1's NFO as <name>.nfo. A joined
        file is checked (runtime, streams, size, the joins decode) before
        anything else happens. Then the parts and their own files (subtitles,
        NFO, transcripts) go to the trash root like the trash mode (videos
        through moveFiles, the rest by rename, an undo log line), or are
        deleted when they are copies (from PikPak, staged outside Stash). Files
        the parts share (art, extrafanart/) move along when the target is
        another folder. Returns the result as JSON for jav-scout."""
        cfg, a = self.cfg, self.cfg.args
        folder = core.clean_dir(core.unquote(str(a.get("folder") or "")))
        target = core.clean_dir(core.unquote(str(a.get("target") or ""))) or folder
        name = str(a.get("name") or "").strip()
        raw = a.get("parts") or []
        parts = [str(x) for x in (json.loads(raw) if isinstance(raw, str) else raw)]
        copies = bool(a.get("copies"))
        encode = bool(a.get("reencode"))
        if not cfg.censored_roots:
            raise SystemExit("Censored roots is not set (Settings > Plugins > Censored Archiver).")
        if not folder or len(parts) < 2 or not name or "/" in name or name.startswith("."):
            raise SystemExit("join needs folder, two or more parts and a plain name")
        if any("/" in p for p in parts):
            raise SystemExit("parts are file names in the folder")
        # copies joined into jav-scout's staging: under the parts' folder, or anywhere in a staging
        # folder (JDownloader puts a download's parts in a package folder beside <job>/joined)
        staged = copies and target != folder and (target.startswith(folder + "/") or core.in_staging(target))
        if staged and core.in_staging(target):
            self._staging(target, "target")
        if not staged and not core.covering_root(target, cfg.censored_roots):
            raise SystemExit(f"target {target} is not under a censored root")
        if not copies:
            if not core.covering_root(folder, cfg.censored_roots):
                raise SystemExit(f"{folder} is not under a censored root")
            if not cfg.trash_root:
                raise SystemExit("join needs trash_root for the parts")
            if core.nesting_problems({"censored": cfg.censored_roots, "trash": [cfg.trash_root]}):
                raise SystemExit(f"trash root {cfg.trash_root} overlaps a censored root")
        if not os.path.isdir(folder):
            raise SystemExit(f"{folder} is not there (is the share mounted?)")
        if target != folder and os.path.isdir(target) and any(core.is_video(n) for n in os.listdir(target)):
            raise SystemExit(f"{target} exists and holds videos already; join into it only from its own parts")
        paths = [os.path.join(folder, p) for p in parts]
        missing = [p for p in parts if not os.path.isfile(os.path.join(folder, p))]
        if missing:
            raise SystemExit(f"{', '.join(missing)} not in {folder}")
        tag = " [dry run]" if cfg.dry_run else ""
        log.info(f"{PLUGIN_ID} {PLUGIN_VERSION}{tag}: join {', '.join(parts)} in {folder} into {target}/{name}")

        probes = [jc.probe(p) for p in paths]
        if encode:
            why = jc.unusable(probes)
            if why:
                raise SystemExit(f"can't join {name}: {why}")
            ext, bsf = ".mp4", None
        else:
            why = jc.mismatch(probes)
            if why:
                raise SystemExit(f"can't join {name} without re-encoding: {why}")
            ext, bsf = jc.plan(probes)
        starts = jc.offsets(probes)
        out = os.path.join(target, name + ext)
        names = sorted(os.listdir(folder))
        own = jc.per_part_files(names, parts)
        subs = jc.subtitle_sets(own, parts)
        nfo = next((n for n in own[parts[0]] if n == os.path.splitext(parts[0])[0] + ".nfo"), None)
        result = {"output": out, "container": ext, "parts": len(parts), "subtitles": sorted(name + s for s in subs),
                  "reencoded": encode,
                  "duration": round(sum(jc.duration(p) for p in probes), 1), "dry_run": cfg.dry_run}
        if cfg.dry_run:
            log.info(f"[dry run] would write {out} ({'re-encoded as H.264, ' if encode else ''}{ext[1:]}"
                     f"{', ' + bsf if bsf else ''}) and "
                     f"{len(subs)} subtitle file(s); {sum(len(v) for v in own.values())} part file(s) would "
                     f"{'be deleted' if copies else 'go to the trash'}")
            return json.dumps(result)

        os.makedirs(target, exist_ok=True)
        if os.path.lexists(out):
            why, _ = jc.check(out, probes, [os.path.getsize(p) for p in paths], encoded=encode)
            if why:
                raise SystemExit(f"{out} is there already and isn't these parts joined ({why})")
            log.info(f"{name + ext} is there already and checks out: reusing it")
            warnings: List[str] = []
        else:
            tmp = os.path.join(target, f".{name}.joining")
            if encode:
                log.info(f"re-encoding {len(parts)} parts as H.264 + AAC (each decoded with its own settings)")
                try:
                    jc.reencode(paths, probes, tmp)
                except Exception:
                    if os.path.lexists(tmp):
                        os.unlink(tmp)
                    raise
            else:
                jc.join(paths, tmp, ext, bsf)
            why, warnings = jc.check(tmp, probes, [os.path.getsize(p) for p in paths], encoded=encode)
            if why:
                os.unlink(tmp)
                raise SystemExit(f"joining {name} went wrong, nothing else changed: {why}")
            os.rename(tmp, out)
        for w in warnings:
            log.warning(f"decoder messages {w}")
        created = [out]
        for suffix, files in sorted(subs.items()):
            dst = os.path.join(target, name + suffix)
            text = jc.merge_subtitles(suffix, [jc.read_text(os.path.join(folder, f)) if f else None for f in files],
                                      starts)
            with open(dst, "w", encoding="utf-8") as fh:
                fh.write(text)
            created.append(dst)
        if nfo and not os.path.lexists(os.path.join(target, name + ".nfo")):
            shutil.copy2(os.path.join(folder, nfo), os.path.join(target, name + ".nfo"))
            created.append(os.path.join(target, name + ".nfo"))

        mine = {n for files in own.values() for n in files}
        moved_other: List[Tuple[str, str]] = []
        if target != folder and not staged:   # the shared files go with the movie
            for src, dst in core.plan_archive(folder, target)[0]:
                if os.path.basename(src) in mine and os.path.dirname(src) == folder:
                    continue
                if os.path.lexists(dst):
                    log.warning(f"  kept {src}: {dst} exists")
                    continue
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.move(src, dst)
                moved_other.append((src, dst))
        record = {"mode": "join", "source_folder": folder, "destination_folder": target, "output": out,
                  "created": created, "shared": [[s, d] for s, d in moved_other]}
        if copies:
            for n in sorted(mine):
                os.unlink(os.path.join(folder, n))
            record["deleted"] = sorted(mine)
            result["deleted"] = len(mine)
        else:
            moved_files, trashed = self.trash_part_files(folder, sorted(mine), set(parts))
            record.update(files=moved_files, sidecars=[[s, d] for s, d in trashed])
            result["trashed"] = len(moved_files) + len(trashed)
        if target != folder and not staged:
            left = core.remove_empty_dirs(folder)
            if left:
                log.warning(f"  {folder} kept: {', '.join(left[:5])}")
        self.write_log(record)
        result.update(size=os.path.getsize(out), warnings=warnings)
        log.info(f"Joined {len(parts)} parts into {out} ({os.path.getsize(out) >> 20} MiB, {len(subs)} subtitle "
                 f"file(s)); the parts {'are deleted' if copies else 'are in the trash'}")
        return json.dumps(result)

    def _staging(self, path: str, what: str) -> None:
        """A staging folder of jav-scout's: inside one of its staging folders
        (core.STAGING_DIRS), outside every censored root, the trash and every
        Stash library."""
        if not core.in_staging(path):
            raise SystemExit(f"{what} {path} is not in a staging folder ({', '.join(core.STAGING_DIRS)}, "
                             f"or a Watch trial's)")
        roots = list(self.cfg.censored_roots) + ([self.cfg.trash_root] if self.cfg.trash_root else [])
        watch = core.watch_trial(path) is not None      # 0.9: the watch folder is a library by design
        if core.covering_root(path, roots) or (not watch and core.covering_root(path, self.library_paths())):
            raise SystemExit(f"{what} {path} is inside a Stash library or the trash")

    def place(self) -> str:
        """Move the folder javinizer organized in a staging folder (`source`)
        to `target` under a censored root (or a reference root: an LTX copy), and the joined file's subtitles
        (<extras_name>.<lang>.srt... in `extras_folder`) in beside the video,
        renamed after it. Nothing is overwritten. Returns JSON {video, files}."""
        cfg, a = self.cfg, self.cfg.args
        source = core.clean_dir(core.unquote(str(a.get("source") or "")))
        target = core.clean_dir(core.unquote(str(a.get("target") or "")))
        extras = core.clean_dir(core.unquote(str(a.get("extras_folder") or "")))
        base = str(a.get("extras_name") or "").strip()
        if not source or not target:
            raise SystemExit("place needs source and target")
        self._staging(source, "source")
        if extras:
            self._staging(extras, "extras_folder")
        # 0.8.0: or under a reference root, for an LTX copy jav-scout downloaded (Jasna DL)
        if not core.covering_root(target, list(cfg.censored_roots) + list(cfg.reference_roots)):
            raise SystemExit(f"target {target} is not under a censored or reference root")
        if not os.path.isdir(source):
            raise SystemExit(f"{source} is not there")
        videos = [n for n in sorted(os.listdir(source)) if core.is_video(n)]
        if len(videos) != 1:
            raise SystemExit(f"{source} holds {len(videos)} videos; place moves a folder with one")
        if os.path.isdir(target) and os.listdir(target):
            raise SystemExit(f"{target} exists and isn't empty")
        stem = os.path.splitext(videos[0])[0]
        moves = [(os.path.join(source, n), os.path.join(target, n)) for n in sorted(os.listdir(source))]
        if extras and base and os.path.isdir(extras):
            for n in sorted(os.listdir(extras)):
                if n.startswith(base + ".") and not core.is_video(n) and not n.endswith(".nfo"):
                    dst = os.path.join(target, stem + n[len(base):])
                    if dst not in {d for _, d in moves}:
                        moves.append((os.path.join(extras, n), dst))
        if cfg.dry_run:
            return json.dumps({"video": os.path.join(target, videos[0]), "files": len(moves), "dry_run": True})
        os.makedirs(target, exist_ok=True)
        for src, dst in moves:
            shutil.move(src, dst)
        core.remove_empty_dirs(source)
        self.write_log({"mode": "place", "source_folder": source, "destination_folder": target,
                        "files": [[s, d] for s, d in moves]})
        log.info(f"Placed {videos[0]} and {len(moves) - 1} other file(s) in {target}")
        return json.dumps({"video": os.path.join(target, videos[0]), "files": len(moves)})

    def unstage(self) -> str:
        """Delete a staging folder of jav-scout's (see _staging)."""
        folder = core.clean_dir(core.unquote(str(self.cfg.args.get("folder") or "")))
        if not folder:
            raise SystemExit("unstage needs folder")
        self._staging(folder, "folder")
        if core.watch_trial(folder) != folder.rstrip("/") and \
                os.path.basename(os.path.dirname(folder)) not in core.STAGING_DIRS:
            raise SystemExit(f"{folder} is not a folder directly in a staging folder ({', '.join(core.STAGING_DIRS)})")
        if os.path.isdir(folder) and not self.cfg.dry_run:
            shutil.rmtree(folder)
            log.info(f"Deleted the staging folder {folder}")
        return json.dumps({"deleted": folder})

    def trash_part_files(self, folder: str, names: List[str], videos: set) -> Tuple[List[dict], List[Tuple[str, str]]]:
        """Move these files of `folder` to the trash root, mirrored like the
        archive: the part videos through moveFiles (Stash follows them), the
        rest by rename. Nothing is overwritten."""
        dest, why = core.archive_destination(folder, self.cfg.censored_roots, self.cfg.trash_root)
        if dest is None:
            raise SystemExit(f"the parts can't go to the trash: {why}")
        if not core.covering_root(dest, self.library_paths()):
            raise SystemExit(f"no Stash library covers {dest}; moveFiles only moves into a library")
        if any(os.path.lexists(os.path.join(dest, n)) for n in names):     # trashed before under these names
            dest = os.path.join(os.path.dirname(dest), core.short_name(
                f"{os.path.basename(dest)} (parts {datetime.now():%Y-%m-%d %H%M%S})"))
        known = self.stash_files_under(folder)
        ids = {}
        for n in names:
            if n in videos:
                path = os.path.join(folder, n)
                scene = known.get(path)
                fid = next((f["id"] for f in (scene or {}).get("files") or [] if f.get("path") == path), None)
                if not fid:
                    raise SystemExit(f"Stash has no file at {path}; scan first or join it as copies")
                ids[n] = (scene["id"], fid)
        os.makedirs(dest, exist_ok=True)
        moved_files: List[dict] = []
        if ids:
            self.stash.call_GQL("mutation MoveFiles($input: MoveFilesInput!) { moveFiles(input: $input) }",
                                {"input": {"ids": [fid for _, fid in ids.values()], "destination_folder": dest}})
            for n, (sid, fid) in ids.items():
                if os.path.lexists(os.path.join(folder, n)) or not os.path.exists(os.path.join(dest, n)):
                    raise SystemExit(f"Stash's moveFiles did not move {n} to {dest}")
                moved_files.append({"scene_id": sid, "file_id": fid, "source": os.path.join(folder, n),
                                    "destination": os.path.join(dest, n)})
        moved_other = []
        for n in names:
            if n in ids:
                continue
            shutil.move(os.path.join(folder, n), os.path.join(dest, n))
            moved_other.append((os.path.join(folder, n), os.path.join(dest, n)))
        return moved_files, moved_other

    def archive_folder(self, folder: str, candidates: List[dict], root: Optional[str] = None,
                       verb: str = "archived", sources: Optional[List[Tuple[str, int]]] = None) -> str:
        """Move one censored scene folder, whole, under `root` (the archive root
        by default; with `sources`, the trash mode's roots, mirrored by
        core.trash_destination). Returns moved or skipped; raises ArchiveError
        for anything that has to stop the run."""
        name = os.path.basename(folder)
        codes = ", ".join(sorted({c["code"] for c in candidates}))
        matched = ", ".join(sorted({m for c in candidates for m in c["matched"]}))
        dest, why = (core.trash_destination(folder, sources, root) if sources else
                     core.archive_destination(folder, self.cfg.censored_roots, root or self.cfg.archive_root))
        if dest is None:
            log.warning(f"{name} [{codes}]: skipped: {why}")
            return "skipped"
        if not os.path.isdir(folder):
            raise ArchiveError(f"{folder}: the folder is not there (is the share mounted?)")
        missing = [c["path"] for c in candidates if not os.path.isfile(c["path"])]
        if missing:
            raise ArchiveError(f"{name}: Stash lists {', '.join(map(os.path.basename, missing))} but it is not on disk")
        stray = core.stray_videos(folder, candidates, self.stash_files_under(folder))
        if stray:
            log.warning(f"{name} [{codes}]: skipped: the folder also holds {', '.join(stray)}")
            return "skipped"
        moves, taken = core.plan_archive(folder, dest)
        if taken:
            raise ArchiveError(f"{name}: {dest} already has {', '.join(taken[:5])}"
                               + (f" and {len(taken) - 5} more" if len(taken) > 5 else "")
                               + " (nothing is overwritten)")
        videos = {c["path"]: c for c in candidates}
        others = len(moves) - len(videos)
        if self.cfg.dry_run:
            log.info(f"[dry run] {name} [{codes}, in {matched}]: would move to {dest} "
                     f"({len(videos)} video(s) through Stash, {others} other file(s))")
            return "moved"

        moved_files: List[dict] = []
        moved_other: List[Tuple[str, str]] = []
        try:
            self.move_folder(folder, moves, videos, moved_files, moved_other)
        except Exception as err:
            core.remove_empty_dirs(dest)   # only folders this left empty
            self.write_log(core.log_record(folder, dest, candidates, moved_files, moved_other, str(err)))
            raise ArchiveError(f"{name}: archiving stopped: {err}. What moved is in {dest} (see the undo log), "
                               f"the rest is in {folder}") from err
        self.write_log(core.log_record(folder, dest, candidates, moved_files, moved_other))
        self.verify(dest, candidates)
        log.info(f"{name} [{codes}, in {matched}]: {verb} to {dest} ({len(videos)} video(s), {others} other file(s))")
        return "moved"

    def move_folder(self, folder: str, moves: List[Tuple[str, str]], videos: Dict[str, dict],
                    moved_files: List[dict], moved_other: List[Tuple[str, str]]) -> None:
        """Videos first, through moveFiles, each arrival checked on disk; then
        the rest by rename, and the emptied folder is removed. moved_files and
        moved_other are filled as things move, for the undo log."""
        by_dir: Dict[str, List[str]] = {}
        for src, dst in moves:
            if src in videos:
                by_dir.setdefault(os.path.dirname(dst), []).append(src)
        for dst_dir, sources in sorted(by_dir.items()):
            os.makedirs(dst_dir, exist_ok=True)
            self.stash.call_GQL("mutation MoveFiles($input: MoveFilesInput!) { moveFiles(input: $input) }",
                                {"input": {"ids": [videos[s]["file_id"] for s in sources],
                                           "destination_folder": dst_dir}})
            for src in sources:
                dst = os.path.join(dst_dir, os.path.basename(src))
                if os.path.lexists(src) or not os.path.exists(dst):
                    raise ArchiveError(f"Stash's moveFiles did not move {os.path.basename(src)} to {dst_dir}")
                moved_files.append({"scene_id": videos[src]["scene_id"], "file_id": videos[src]["file_id"],
                                    "source": src, "destination": dst})
        for src, dst in moves:
            if src in videos:
                continue
            if os.path.lexists(dst):   # appeared since the plan was made
                raise ArchiveError(f"{dst} already exists (nothing is overwritten)")
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(src, dst)   # a rename on one filesystem
            moved_other.append((src, dst))
        left = core.remove_empty_dirs(folder)
        if left:
            log.warning(f"  {folder} kept: {', '.join(left[:5])} appeared there during the move")

    def verify(self, dest: str, candidates: List[dict]) -> None:
        """Stash itself has to show each scene's file in its new place."""
        for cand in candidates:
            scene = self.stash.find_scene(cand["scene_id"], fragment="files { id path }") or {}
            paths = {f["id"]: f["path"] for f in scene.get("files") or []}
            if not core.is_under(paths.get(cand["file_id"], ""), dest):
                raise ArchiveError(f"scene {cand['scene_id']}: Stash still has file {cand['file_id']} at "
                                   f"{paths.get(cand['file_id'], '(no such file)')}, not under {dest}")

    def write_log(self, record: dict) -> None:
        if not self.cfg.log_file:
            return
        record = {"time": datetime.now().isoformat(timespec="seconds"), **record}
        try:
            with open(self.cfg.log_file, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as err:
            # The move itself is done and Stash knows it; losing the undo line
            # must not hide that, but it does stop the run.
            log.error(f"Could not write the undo log {self.cfg.log_file}: {err}. Record: {json.dumps(record)}")
            raise ArchiveError(f"undo log not writable: {err}") from err


def main() -> None:
    payload = json.loads(sys.stdin.read() or "{}")
    stash = StashInterface(payload.get("server_connection") or {})
    settings = (stash.get_configuration() or {}).get("plugins", {}).get(PLUGIN_ID) or {}
    cfg = Config(settings, payload.get("args") or {})
    run = Run(stash, cfg)
    output = "ok"
    try:
        if cfg.mode == "check":
            run.check()
        elif cfg.mode == "archive":
            run.archive()
        elif cfg.mode == "trash":
            run.trash()
        elif cfg.mode == "join":
            try:
                output = run.join()
            except jc.JoinError as err:
                raise SystemExit(str(err)) from err
        elif cfg.mode == "place":
            output = run.place()
        elif cfg.mode == "unstage":
            output = run.unstage()
        else:
            raise SystemExit(f"Unknown task mode {cfg.mode!r}.")
    except SystemExit as exc:
        if exc.code not in (None, 0):
            log.error(str(exc.code))
            log.exit(err=str(exc.code))
        raise
    log.exit(output)


if __name__ == "__main__":
    main()
