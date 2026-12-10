#!/usr/bin/env python3
"""
subtitle-sync.py -- Stash plugin entry point.

Two jobs:

carry  (upgrades) A scene replaced by a better copy (jav-scout's upgrade
       Accept trashes the old copy and tags it "Upgrade: replaced") leaves
       its subtitles behind, timed to the old copy. For each such code the
       old copy's subtitle files are moved onto every current copy with the
       same code: the two soundtracks are matched (align_core), which finds
       the offset, the cuts and the extra footage, and each cue is moved to
       where its moment is in the new copy (a cue whose moment was cut is
       dropped). Files go next to each part of the new copy under its stem;
       a file already there is never overwritten. Copies that share one
       timeline (a PikPak source and its Jasna restoration) are matched
       once. On the PikPak mount (read-only here) files go up through the
       mount's rclone RC. Where the copies differ by more than one offset,
       each line is then looked up again in the waveform near where the
       match put it (refine_core, Sushi's method), which needs both copies'
       audio whole.

resync Scenes tagged "Subtitles: resync": each subtitle file of the scene
       is re-timed with alass, against a reference subtitle made from this
       very file (the fleet's <stem>.co.srt) when there is one, otherwise
       against the audio. The original is kept as <name>.orig.

Every scene whose subtitles either job wrote or re-timed is tagged
"Subtitles: re-timed" (the tag is created when missing). A carry run also
tags a copy that has the -subtitle-sync.txt report of an earlier run.

Invoked by Stash with a JSON payload on stdin:
  {"server_connection": {...}, "args": {"mode": "check"}}
  {"server_connection": {...}, "args": {"mode": "carry", "codes": "ABP-123,SOE-368", "dry_run": bool}}
    (no codes: every code with a scene tagged with the replaced tag)
  {"server_connection": {...}, "args": {"mode": "resync", "scene_ids": "1,2", "dry_run": bool}}
    (no scene_ids: every scene tagged with the resync tag)
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import stashapi.log as log
from stashapi.stashapp import StashInterface

import align_core as ac
import refine_core as rc
import subs_core as sc

PLUGIN_ID = "subtitle-sync"
PLUGIN_VERSION = "0.5.0"

DEFAULT_TRASH_ROOT = "/storage/pool/.pr0n/Sorted/z_trash"
DEFAULT_REPLACED_TAG = "Upgrade: replaced"
DEFAULT_RESYNC_TAG = "Subtitles: resync"
DEFAULT_RETIMED_TAG = "Subtitles: re-timed"
DEFAULT_FLEET_CODES = "co,qu"
DEFAULT_REFERENCE = ".co.srt"
DEFAULT_RCLONE_MOUNT = "/mnt/pikpak = pikpak:"
# Censored copies are Jasna's source material, not what is watched: their
# subtitles would never be seen, and reading them costs (PikPak bills every
# byte). Only copies outside these folders and the mount are matched.
DEFAULT_SOURCE_DIRS = "/storage/pool/.pr0n/Sorted/Censored, /storage/pool/.pr0n/Sorted/Web Censored"
DEFAULT_RCLONE_URL = "http://192.168.11.102:5572"
DEFAULT_RCLONE_CREDS = "~/.config/jasna-batch/rclone-rc.env"
REPORT_SUFFIX = "-subtitle-sync.txt"
SAME_TIMELINE = 0.15      # s: copies whose parts last this alike share one timeline
REFINE_MODES = ("auto", "always", "off")

SCENE_FRAGMENT = "id code title files { id path duration size } captions { language_code caption_type }"
NO_GENERATORS = {flag: False for flag in ("scanGenerateCovers", "scanGeneratePreviews", "scanGenerateImagePreviews",
                                          "scanGenerateSprites", "scanGeneratePhashes", "scanGenerateThumbnails",
                                          "scanGenerateClipPreviews")}


def clean_dir(path: str) -> str:
    path = (path or "").strip().strip("'\"").rstrip("/")
    return os.path.normpath(path) if path else ""


def is_under(path: str, root: str) -> bool:
    return bool(root) and (path == root or path.startswith(root.rstrip("/") + "/"))


class Config:
    def __init__(self, settings: Dict[str, Any], args: Dict[str, Any]):
        def text(key: str, default: str = "") -> str:
            value = settings.get(key)
            return (value.strip() if isinstance(value, str) else "") or default

        self.trash_root = clean_dir(text("trashRoot", DEFAULT_TRASH_ROOT))
        self.replaced_tag = text("replacedTag", DEFAULT_REPLACED_TAG)
        self.skip_fleet = bool(settings.get("skipFleetSubtitles"))
        self.fleet_codes = [c.strip() for c in text("fleetLanguageCodes", DEFAULT_FLEET_CODES).split(",") if c.strip()]
        self.ffmpeg = text("ffmpegPath", "ffmpeg")
        self.alass = text("alassPath", "alass")
        self.resync_tag = text("resyncTag", DEFAULT_RESYNC_TAG)
        self.retimed_tag = text("retimedTag", DEFAULT_RETIMED_TAG)
        self.tag_retimed = not settings.get("noRetimedTag")
        self.reference = text("referenceSuffix", DEFAULT_REFERENCE)
        mount = text("rcloneMount", DEFAULT_RCLONE_MOUNT)
        path, _, remote = mount.partition("=")
        self.mount = (clean_dir(path), remote.strip()) if remote.strip().endswith(":") else None
        self.rclone_url = text("rcloneUrl", DEFAULT_RCLONE_URL)
        self.rclone_creds = text("rcloneCredentials", DEFAULT_RCLONE_CREDS)
        self.source_dirs = [d for d in (clean_dir(x) for x in text("sourceFolders", DEFAULT_SOURCE_DIRS).split(","))
                            if d]
        self.refine = text("refineLines", "auto").lower()
        if self.refine not in REFINE_MODES:
            log.warning(f"Refine line by line: {self.refine!r} is not one of {', '.join(REFINE_MODES)}; using auto")
            self.refine = "auto"

        self.mode = str(args.get("mode") or "check").strip().lower()
        self.dry_run = bool(args.get("dry_run"))
        self.codes = [c.strip() for c in str(args.get("codes") or "").split(",") if c.strip()]
        self.scene_ids = [s.strip() for s in str(args.get("scene_ids") or "").split(",") if s.strip()]

    def on_mount(self, path: str) -> bool:
        return bool(self.mount) and is_under(path, self.mount[0])

    def is_source(self, path: str) -> bool:
        """A copy that is source material: on the cloud mount (always) or
        under a source folder. It is never read, matched or written to."""
        return self.on_mount(path) or any(is_under(path, d) for d in self.source_dirs)

    def remote_path(self, path: str) -> str:
        return path[len(self.mount[0]):].lstrip("/")


# ---------------------------------------------------------------- rclone RC

class RcloneError(Exception):
    pass


class Rclone:
    """The NAS mount's rclone RC. Every call names the remote's root Fs
    ("pikpak:") plus a path in it, never "pikpak:<path>": a path Fs is a
    second login whose token refresh logs the mount out."""

    def __init__(self, url: str, remote: str, creds_file: str):
        self.url, self.remote = url.rstrip("/"), remote
        creds: Dict[str, str] = {}
        try:
            with open(os.path.expanduser(creds_file), encoding="utf-8") as fh:
                for line in fh:
                    key, sep, value = line.strip().partition("=")
                    if sep and not key.startswith("#"):
                        creds[key.strip()] = value.strip().strip("'\"")
        except OSError as err:
            raise RcloneError(f"cannot read the RC credentials {creds_file}: {err}")
        user, password = creds.get("RCLONE_RC_USER", ""), creds.get("RCLONE_RC_PASS", "")
        if not user or not password:
            raise RcloneError(f"{creds_file} needs RCLONE_RC_USER and RCLONE_RC_PASS")
        self._auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()

    def _open(self, req: urllib.request.Request, command: str, timeout: float) -> dict:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as err:
            try:
                message = json.loads(err.read() or b"{}").get("error") or err.reason
            except ValueError:
                message = err.reason
            raise RcloneError(f"{command}: {message} (HTTP {err.code})")
        except (urllib.error.URLError, OSError, ValueError) as err:
            raise RcloneError(f"{command}: {err}")

    def call(self, command: str, timeout: float = 60, **params: Any) -> dict:
        req = urllib.request.Request(f"{self.url}/{command}", data=json.dumps(params).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": self._auth})
        return self._open(req, command, timeout)

    def upload(self, folder: str, name: str, data: bytes) -> None:
        """One file into `folder` of the remote (operations/uploadfile)."""
        boundary = uuid.uuid4().hex
        safe = name.replace('"', "%22")
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file0\"; filename=\"{safe}\"\r\n"
                f"Content-Type: application/octet-stream\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
        query = urllib.parse.urlencode({"fs": self.remote, "remote": folder})
        req = urllib.request.Request(f"{self.url}/operations/uploadfile?{query}", data=body, method="POST",
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                                              "Authorization": self._auth})
        self._open(req, "operations/uploadfile", 300)

    def movefile(self, src: str, dst: str) -> None:
        self.call("operations/movefile", timeout=600, srcFs=self.remote, srcRemote=src,
                  dstFs=self.remote, dstRemote=dst)

    def refresh(self, *folders: str) -> None:
        """Make the mount re-read these folders now (it keeps listings for an
        hour): the root, then one level per call, top down."""
        self.call("vfs/refresh")
        levels: List[str] = []
        for path in folders:
            parts = [p for p in path.strip("/").split("/") if p]
            for i in range(1, len(parts) + 1):
                d = "/".join(parts[:i])
                if d not in levels:
                    levels.append(d)
        for d in sorted(levels, key=lambda d: d.count("/")):
            self.call("vfs/refresh", dir=d)


# ---------------------------------------------------------------- copies

@dataclass
class Part:
    scene: Optional[dict]        # None: a part Stash has no scene with the code for (an untagged -pt2)
    path: str
    duration: float
    size: int

    @property
    def folder(self) -> str:
        return os.path.dirname(self.path)

    @property
    def stem(self) -> str:
        return os.path.splitext(os.path.basename(self.path))[0]


@dataclass
class Copy:
    """One copy of a release: its parts in one folder, in order."""
    folder: str
    parts: List[Part] = field(default_factory=list)

    @property
    def duration(self) -> float:
        return sum(p.duration for p in self.parts)

    @property
    def size(self) -> int:
        return sum(p.size for p in self.parts)

    def label(self) -> str:
        names = ", ".join(os.path.basename(p.path) for p in self.parts)
        ids = [p.scene["id"] for p in self.parts if p.scene]
        return f"{names} (scene{'s' if len(ids) > 1 else ''} {', '.join(ids) or 'none'})"

    def offsets(self) -> List[float]:
        """Where each part starts on the joined timeline."""
        out, t = [], 0.0
        for p in self.parts:
            out.append(t)
            t += p.duration
        return out

    def same_timeline(self, other: "Copy") -> bool:
        return len(self.parts) == len(other.parts) and all(
            abs(a.duration - b.duration) <= SAME_TIMELINE for a, b in zip(self.parts, other.parts))


def probe_duration(path: str, ffmpeg: str) -> float:
    ffprobe = os.path.join(os.path.dirname(shutil.which(ffmpeg) or ""), "ffprobe")
    proc = subprocess.run([ffprobe if os.path.exists(ffprobe) else "ffprobe", "-v", "error", "-show_entries",
                           "format=duration", "-of", "csv=p=0", path], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=120)
    try:
        return float(proc.stdout.decode().strip())
    except ValueError:
        return 0.0


def copies_of(scenes: List[dict], code: str, ffmpeg: str) -> List[Copy]:
    """The copies the scenes' files belong to. A copy is every video in the
    folder named with the code (SOE-368.mp4 + SOE-368-pt2.mp4), so a part
    Stash has without the code still counts."""
    by_path: Dict[str, dict] = {}
    for s in scenes:
        f = (s.get("files") or [None])[0]
        if f and f.get("path"):
            by_path[f["path"]] = s
    out: Dict[str, Copy] = {}
    for path in by_path:
        folder = os.path.dirname(path)
        if folder in out:
            continue
        names = [n for n in listdir(folder) if sc.is_video(n) and sc.names_code(n, code)]
        paths = sorted({os.path.join(folder, n) for n in names} | {p for p in by_path if os.path.dirname(p) == folder},
                       key=lambda p: sc.natural_key(os.path.splitext(os.path.basename(p))[0]))
        copy = Copy(folder)
        for p in paths:
            s = by_path.get(p)
            f = (s or {}).get("files", [{}])[0] if s else {}
            dur = float(f.get("duration") or 0) or probe_duration(p, ffmpeg)
            try:
                size = int(f.get("size") or 0) or os.path.getsize(p)
            except OSError:
                size = 0
            copy.parts.append(Part(s, p, dur, size))
        out[folder] = copy
    return sorted(out.values(), key=lambda c: c.folder)


def listdir(folder: str) -> List[str]:
    try:
        return sorted(os.listdir(folder))
    except OSError:
        return []


# ---------------------------------------------------------------- cache

CACHE_FILE = os.path.expanduser("~/.cache/subtitle-sync/alignments.json")
CACHE_VERSION = 1      # bump when align_core changes its answers


def cache_key(old: Copy, new: Copy) -> str:
    """The two copies' files as they are now: a file replaced since (other
    size) is matched again."""
    side = lambda c: [[p.path, p.size, round(p.duration, 2)] for p in c.parts]
    return json.dumps([CACHE_VERSION, side(old), side(new)], ensure_ascii=False)


class Cache:
    """Alignments already worked out, so a run after its dry run (or a
    re-run after an error) does not read the audio again."""

    def __init__(self, path: str = CACHE_FILE):
        self.path = path
        try:
            with open(path, encoding="utf-8") as fh:
                self.data = json.load(fh)
        except (OSError, ValueError):
            self.data = {}

    def get(self, key: str) -> Optional[ac.Alignment]:
        d = self.data.get(key)
        try:
            return ac.from_dict(d) if d else None
        except (KeyError, TypeError, ValueError, IndexError):
            return None

    def put(self, key: str, al: ac.Alignment) -> None:
        self.data[key] = ac.to_dict(al)
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + f".{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError as err:
            log.warning(f"could not save the alignment cache {self.path}: {err}")


REFINE_FILE = os.path.expanduser("~/.cache/subtitle-sync/refined.json")
REFINE_VERSION = 1     # bump when refine_core changes its answers


def refine_key(align_key: str, suffix: str, sub: sc.SubFile) -> str:
    import hashlib
    digest = hashlib.sha1(sc.render(sub)).hexdigest()
    return json.dumps([REFINE_VERSION, rc.WINDOW, align_key, suffix, digest], ensure_ascii=False)


class RefineCache:
    """Line-by-line results: per cue of the input (in order), [start, end]
    on the new copy or None (dropped), so a run after its dry run reads no
    audio."""

    def __init__(self, path: str = REFINE_FILE):
        self.path = path
        try:
            with open(path, encoding="utf-8") as fh:
                self.data = json.load(fh)
        except (OSError, ValueError):
            self.data = {}

    def get(self, key: str, n_cues: int) -> Optional[Tuple[rc.Times, dict]]:
        d = self.data.get(key)
        if not d or len(d.get("times", [])) != n_cues:
            return None
        return [tuple(t) if t else None for t in d["times"]], d.get("stats", {})

    def put(self, key: str, times: rc.Times, stats: dict) -> None:
        self.data[key] = {"times": [list(t) if t else None for t in times], "stats": stats}
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + f".{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError as err:
            log.warning(f"could not save the refinement cache {self.path}: {err}")


# ---------------------------------------------------------------- the run

class Run:
    def __init__(self, stash: StashInterface, cfg: Config):
        self.stash, self.cfg = stash, cfg
        self._rclone: Optional[Rclone] = None
        self.counts = {"written": 0, "skipped": 0, "errors": 0}
        self.written: List[str] = []
        self.retimed: Dict[str, str] = {}       # video path -> scene id ("" = look it up by path)
        self.cache = Cache()
        self.refined = RefineCache()

    @property
    def rclone(self) -> Rclone:
        if self._rclone is None:
            if not self.cfg.mount:
                raise RcloneError("the Rclone mount setting is not '/mount/path = remote:'")
            self._rclone = Rclone(self.cfg.rclone_url, self.cfg.mount[1], self.cfg.rclone_creds)
        return self._rclone

    # -- Stash ---------------------------------------------------------

    def tag_id(self, name: str) -> Optional[str]:
        t = self.stash.find_tag(name)
        return t["id"] if t else None

    def scenes_tagged(self, name: str) -> List[dict]:
        tid = self.tag_id(name)
        if not tid:
            return []
        return self.stash.find_scenes({"tags": {"value": [tid], "modifier": "INCLUDES", "depth": 0}},
                                      fragment=SCENE_FRAGMENT) or []

    def scenes_with_code(self, code: str) -> List[dict]:
        return self.stash.find_scenes({"code": {"value": code, "modifier": "EQUALS"}}, fragment=SCENE_FRAGMENT) or []

    def scan(self, folders: List[str]) -> None:
        if not folders:
            return
        try:
            self.stash.metadata_scan(sorted(set(folders)), dict(NO_GENERATORS))
            log.info(f"queued a scan of {len(set(folders))} folder(s) so Stash picks up the subtitles")
        except Exception as err:
            log.error(f"could not queue the scan ({err}); scan these folders by hand: {', '.join(sorted(set(folders)))}")

    def mark_retimed(self, parts: List[Part]) -> None:
        for p in parts:
            self.retimed.setdefault(p.path, p.scene["id"] if p.scene else "")

    def tag_retimed_scenes(self) -> None:
        """Tag every scene whose subtitles this run wrote or re-timed."""
        cfg = self.cfg
        if not cfg.tag_retimed or not self.retimed:
            return
        ids = set()
        for path, sid in sorted(self.retimed.items()):
            if not sid:
                found = self.stash.find_scenes({"path": {"value": path, "modifier": "EQUALS"}},
                                               fragment="id") or []
                if not found:
                    log.warning(f"no scene for {path} yet; tag it {cfg.retimed_tag!r} after the scan")
                    continue
                sid = found[0]["id"]
            ids.add(str(sid))
        if not ids:
            return
        if cfg.dry_run:
            log.info(f"would tag {len(ids)} scene(s) {cfg.retimed_tag!r}")
            return
        try:
            tag = self.stash.find_tag(cfg.retimed_tag, create=True)
            self.stash.update_scenes({"ids": sorted(ids, key=int), "tag_ids": {"ids": [tag["id"]], "mode": "ADD"}})
            log.info(f"tagged {len(ids)} scene(s) {cfg.retimed_tag!r}")
        except Exception as err:
            log.error(f"could not tag scenes {', '.join(sorted(ids, key=int))} {cfg.retimed_tag!r}: {err}")

    # -- writing ---------------------------------------------------------

    def write(self, path: str, data: bytes, overwrite: bool = False) -> None:
        """A file next to a video: directly, or through the RC on the mount."""
        if self.cfg.on_mount(path):
            if os.path.exists(path) and not overwrite:      # an upload would replace it
                raise FileExistsError(path)
            remote = self.cfg.remote_path(path)
            self.rclone.upload(os.path.dirname(remote), os.path.basename(remote), data)
            self.written.append(path)
            return
        if os.path.exists(path) and not overwrite:
            raise FileExistsError(path)
        tmp = os.path.join(os.path.dirname(path), f".{os.path.basename(path)}.{os.getpid()}.tmp")
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)

    def refresh_mount(self, folders: List[str], wait: float = 300) -> None:
        """Make files sent through the RC visible here before a scan: the
        mount's listing is refreshed, then the share this host reads it
        through is polled (a scan queued at once found nothing)."""
        remote = [self.cfg.remote_path(f) for f in folders if self.cfg.on_mount(f)]
        if not remote:
            return
        self.rclone.refresh(*remote)
        # a stat finds a new file at once, but the folder listing a scan
        # walks is cached by this host's CIFS client for a minute or more
        pending = [p for p in self.written if self.cfg.on_mount(p)]
        end = time.time() + wait
        while pending and time.time() < end:
            listed = {d: set(listdir(d)) for d in {os.path.dirname(p) for p in pending}}
            pending = [p for p in pending if os.path.basename(p) not in listed[os.path.dirname(p)]]
            if pending:
                time.sleep(5)
        if pending:
            log.warning(f"{len(pending)} uploaded file(s) are not visible on {self.cfg.mount[0]} yet; "
                        f"if Stash misses their subtitles, scan their folders again later")

    # -- check -----------------------------------------------------------

    def check(self) -> None:
        cfg = self.cfg
        log.info(f"subtitle-sync {PLUGIN_VERSION}")
        log.info(f"Trash root: {cfg.trash_root} ({'found' if os.path.isdir(cfg.trash_root) else 'NOT FOUND'})")
        replaced = self.scenes_tagged(cfg.replaced_tag)
        log.info(f"Replaced tag {cfg.replaced_tag!r}: {len(replaced)} scene(s), "
                 f"{len({(s.get('code') or '').upper() for s in replaced if s.get('code')})} code(s)")
        log.info(f"Fleet subtitles: {'left out' if cfg.skip_fleet else 'carried'} (codes {', '.join(cfg.fleet_codes)})")
        log.info(f"Refine line by line: {cfg.refine} (window +-{rc.WINDOW:g} s)")
        log.info(f"Left out as source copies: {', '.join(([cfg.mount[0]] if cfg.mount else []) + cfg.source_dirs)}")
        for name, tool in (("ffmpeg", cfg.ffmpeg), ("alass", cfg.alass)):
            found = shutil.which(os.path.expanduser(tool))
            log.info(f"{name}: {found or 'NOT FOUND'} ({tool})")
        log.info(f"Resync tag {cfg.resync_tag!r}: {len(self.scenes_tagged(cfg.resync_tag))} scene(s); "
                 f"reference subtitle {cfg.reference!r}")
        if cfg.tag_retimed:
            log.info(f"Re-timed tag {cfg.retimed_tag!r}: {len(self.scenes_tagged(cfg.retimed_tag))} scene(s)")
        else:
            log.info("Re-timed tag: off")
        if cfg.mount:
            try:
                self.rclone.call("rc/noop", timeout=15)
                log.info(f"Rclone RC {cfg.rclone_url} for {cfg.mount[0]} = {cfg.mount[1]}: OK")
            except RcloneError as err:
                log.error(f"Rclone RC {cfg.rclone_url}: {err}")
        else:
            log.warning("Rclone mount: not set; copies on a read-only mount cannot get subtitles")

    # -- carry -------------------------------------------------------------

    def carry(self) -> None:
        cfg = self.cfg
        codes = cfg.codes
        if not codes:
            codes = sorted({(s.get("code") or "").strip().upper() for s in self.scenes_tagged(cfg.replaced_tag)
                            if (s.get("code") or "").strip()})
            log.info(f"{len(codes)} code(s) tagged {cfg.replaced_tag!r}")
        folders: List[str] = []
        for i, code in enumerate(codes):
            log.progress(i / max(1, len(codes)))
            try:
                folders.extend(self.carry_code(code))
            except Exception as err:
                self.counts["errors"] += 1
                log.error(f"{code}: {err}")
        log.progress(1.0)
        self.tag_retimed_scenes()
        if folders and not cfg.dry_run:
            try:
                self.refresh_mount(folders)
            except RcloneError as err:
                log.error(f"could not refresh the mount ({err}); Stash may not see the new files for an hour")
            self.scan(folders)
        verb = "would write" if cfg.dry_run else "wrote"
        log.info(f"done: {verb} {self.counts['written']} subtitle file(s); {self.counts['skipped']} skipped, "
                 f"{self.counts['errors']} error(s)")

    def old_subtitles(self, old: Copy) -> Dict[str, List[Optional[str]]]:
        """suffix -> per old part, the subtitle file (or None)."""
        names = listdir(old.folder)
        sets: Dict[str, List[Optional[str]]] = {}
        for i, p in enumerate(old.parts):
            for suf in sc.subtitle_suffixes(names, p.stem):
                sets.setdefault(suf, [None] * len(old.parts))[i] = os.path.join(old.folder, p.stem + suf)
        if self.cfg.skip_fleet:
            for suf in [s for s in sets if sc.fleet_made(s, self.cfg.fleet_codes)]:
                del sets[suf]
        return sets

    def missing(self, copy: Copy, suffixes: List[str]) -> List[str]:
        """The suffixes some part of `copy` has no file for."""
        names = set(listdir(copy.folder))
        return [s for s in suffixes if any(p.stem + s not in names for p in copy.parts)]

    def carry_code(self, code: str) -> List[str]:
        cfg = self.cfg
        scenes = self.scenes_with_code(code)
        old_scenes = [s for s in scenes if (s.get("files") or [{}])[0].get("path")
                      and is_under(s["files"][0]["path"], cfg.trash_root)]
        new_scenes = [s for s in scenes if s not in old_scenes and (s.get("files") or [{}])[0].get("path")]
        olds = copies_of(old_scenes, code, cfg.ffmpeg)
        if not olds:
            log.info(f"{code}: no copy in {cfg.trash_root}; nothing to carry")
            return []
        # the old copy with the most subtitle files
        best = max(olds, key=lambda c: (len(self.old_subtitles(c)), c.duration))
        subs = self.old_subtitles(best)
        if not subs:
            log.info(f"{code}: the old copy ({best.label()}) has no subtitle files to carry")
            return []
        sources = [s for s in new_scenes if cfg.is_source(s["files"][0]["path"])]
        targets = copies_of([s for s in new_scenes if s not in sources], code, cfg.ffmpeg)
        if not targets:
            if sources:
                log.info(f"{code}: only source copies ({len(sources)} scene(s): "
                         f"{', '.join(sorted({s['files'][0]['path'].rsplit('/', 1)[-1] for s in sources}))}); "
                         f"nothing to carry {len(subs)} subtitle file(s) to until the restoration is in")
            else:
                log.info(f"{code}: no current copy to carry {len(subs)} subtitle file(s) to")
            return []
        work = [(c, self.missing(c, sorted(subs))) for c in targets]
        for c, miss in work:
            if c.parts[0].stem + REPORT_SUFFIX in listdir(c.folder):
                self.mark_retimed(c.parts)          # carried by an earlier run
            if not miss:
                log.info(f"{code}: {c.label()} already has every subtitle the old copy has")
                self.counts["skipped"] += 1
        work = [(c, m) for c, m in work if m]
        if not work:
            return []
        # copies sharing one timeline are matched once, through the cheapest to read
        groups: List[List[Tuple[Copy, List[str]]]] = []
        for item in work:
            for g in groups:
                if g[0][0].same_timeline(item[0]):
                    g.append(item)
                    break
            else:
                groups.append([item])
        log.info(f"{code}: old copy {best.label()}, {best.duration:.0f}s, {len(subs)} subtitle file(s): "
                 f"{', '.join(sorted(subs))}")
        offs_a = best.offsets()
        audio_a: Optional[np.ndarray] = None          # decoded only if some group is not cached
        track_a: Optional[rc.Track] = None            # likewise, for refining
        merged = {}
        for suf, paths in subs.items():
            files = []
            for p in paths:
                if p is None:
                    files.append(None)
                    continue
                with open(p, "rb") as fh:
                    files.append(sc.parse(fh.read(), sc.kind_of(p)))
            merged[suf] = sc.merge(files, offs_a)
        touched: List[str] = []
        for group in groups:
            rep = min((c for c, _ in group), key=lambda c: c.size)
            offs_b = rep.offsets()
            durs_b = [p.duration for p in rep.parts]
            key = cache_key(best, rep)
            al = self.cache.get(key)
            if al is not None:
                log.info(f"{code}: {rep.label()}: matched before (cached)")
            else:
                t0 = time.time()
                log.info(f"{code}: matching the sound of {rep.label()}")
                if audio_a is None:
                    audio_a = self.decode_copy(best)
                al = ac.align(audio_a, self.decode_copy(rep))
                self.cache.put(key, al)
                log.info(f"{code}: read {al.read_b / 60:.0f} of {al.dur_b / 60:.0f} min of its audio in "
                         f"{time.time() - t0:.0f}s")
            log.info(f"{code}: {al.summary()}; {al.coverage_a():.0%} of the old copy is in the new one")
            why = al.problem()
            if why:
                log.error(f"{code}: not carried to {', '.join(c.label() for c, _ in group)}: {why}")
                self.counts["errors"] += 1
                continue
            mapper = al.cue_mapper()
            refine = cfg.refine == "always" or (cfg.refine == "auto" and rc.needs_refining(al))
            track_b: Optional[rc.Track] = None
            results, notes = {}, []
            for suf, sub in merged.items():
                if sub is None:
                    continue
                if refine:
                    rkey = refine_key(key, suf, sub)
                    got = self.refined.get(rkey, len(sub.cues))
                    if got is None:
                        if track_a is None:
                            track_a = self.track_of(best)
                        if track_b is None:
                            t0 = time.time()
                            track_b = self.track_of(rep)
                            log.info(f"{code}: read the whole audio of {rep.label()} to refine line by line "
                                     f"in {time.time() - t0:.0f}s")
                        t0 = time.time()
                        got = rc.refine_times(sub, al, track_a, track_b)
                        self.refined.put(rkey, *got)
                        log.info(f"{code}: {suf}: refined in {time.time() - t0:.0f}s")
                    times, st = got
                    moved, dropped = rc.apply_times(sub, times)
                    if st:
                        notes.append(f"{suf}: refined line by line (+-{rc.WINDOW:g} s): {st.get('refined', 0)} of "
                                     f"{st.get('groups', 0)} line groups found in the waveform, "
                                     f"{st.get('kept', 0)} kept the match's time")
                else:
                    moved, dropped = sc.retime(sub, mapper)
                results[suf] = (sc.split(moved, offs_b, durs_b), len(sub.cues), dropped)
            if refine:
                log.info(f"{code}: lines refined in the waveform ({len(al.segments)} stretches"
                         + (", refine = always" if cfg.refine == "always" else "") + ")")
            del track_b
            for copy, miss in group:
                touched.extend(self.write_copy(code, best, copy, miss, results, al, notes))
        return touched

    def track_of(self, copy: Copy) -> rc.Track:
        """The parts' audio joined at refine_core's rate, each part fitted to
        its duration (as decode_copy)."""
        chunks = []
        for p in copy.parts:
            a = rc.decode_pcm(p.path, ffmpeg=self.cfg.ffmpeg)
            n = int(round(p.duration * rc.RATE)) if p.duration > 0 else a.size
            chunks.append(a[:n] if a.size >= n else np.concatenate([a, np.zeros(n - a.size, a.dtype)]))
        return rc.Track(np.concatenate(chunks) if len(chunks) > 1 else chunks[0])

    def decode_copy(self, copy: Copy) -> np.ndarray:
        """The parts' audio joined, each part fitted to its duration so the
        parts start where Copy.offsets() says."""
        chunks = []
        for p in copy.parts:
            a = ac.decode_audio(p.path, ffmpeg=self.cfg.ffmpeg)
            n = int(round(p.duration * ac.RATE)) if p.duration > 0 else a.size
            chunks.append(a[:n] if a.size >= n else np.concatenate([a, np.zeros(n - a.size, np.float32)]))
        return np.concatenate(chunks) if len(chunks) > 1 else chunks[0]

    def write_copy(self, code: str, old: Copy, copy: Copy, miss: List[str], results: dict,
                   al: ac.Alignment, notes: Optional[List[str]] = None) -> List[str]:
        cfg = self.cfg
        names = set(listdir(copy.folder))
        report = [f"subtitle-sync {PLUGIN_VERSION}, {datetime.now():%Y-%m-%d %H:%M}",
                  f"from: {', '.join(p.path for p in old.parts)}",
                  f"to:   {', '.join(p.path for p in copy.parts)}",
                  f"timeline (new = old + offset): {al.summary()}",
                  f"old copy found in the new one: {al.coverage_a():.0%}; "
                  f"{al.good_probes} of {al.n_probes} stretches matched"] + list(notes or []) + [""]
        wrote = 0
        for suf in miss:
            if suf not in results:
                continue
            parts, total, dropped = results[suf]
            for part, sub in zip(copy.parts, parts):
                name = part.stem + suf
                if name in names:
                    continue
                if not sub.cues:
                    report.append(f"{name}: no cues fall in this part; not written")
                    continue
                line = (f"{name}: {len(sub.cues)} cue(s)"
                        + (f" ({dropped} of {total} dropped: their moments are not in the new copy)" if dropped else ""))
                report.append(line)
                if cfg.dry_run:
                    log.info(f"{code}: would write {os.path.join(copy.folder, name)}: {line.split(': ', 1)[1]}")
                    self.counts["written"] += 1
                    self.mark_retimed(copy.parts)
                    continue
                try:
                    self.write(os.path.join(copy.folder, name), sc.render(sub))
                    wrote += 1
                    self.counts["written"] += 1
                    log.info(f"{code}: wrote {os.path.join(copy.folder, name)}: {line.split(': ', 1)[1]}")
                except FileExistsError:
                    self.counts["skipped"] += 1
                except (OSError, RcloneError) as err:
                    self.counts["errors"] += 1
                    log.error(f"{code}: could not write {os.path.join(copy.folder, name)}: {err}")
        if wrote and not cfg.dry_run:
            self.mark_retimed(copy.parts)
            try:
                rpt = os.path.join(copy.folder, copy.parts[0].stem + REPORT_SUFFIX)
                self.write(rpt, ("\n".join(report) + "\n").encode("utf-8"), overwrite=True)
            except (OSError, RcloneError) as err:
                log.warning(f"{code}: could not write the report next to {copy.label()}: {err}")
            return [copy.folder]
        return []

    # -- resync (alass) ------------------------------------------------------

    def resync(self) -> None:
        cfg = self.cfg
        alass = shutil.which(os.path.expanduser(cfg.alass))
        if not alass:
            raise SystemExit(f"alass not found ({cfg.alass}); install it and set the alass path")
        scenes = ([self.stash.find_scene(i, fragment=SCENE_FRAGMENT) for i in cfg.scene_ids] if cfg.scene_ids
                  else self.scenes_tagged(cfg.resync_tag))
        scenes = [s for s in scenes if s]
        for s in [s for s in scenes if cfg.is_source(((s.get("files") or [{}])[0] or {}).get("path") or "")]:
            log.info(f"scene {s['id']}: left out, a source copy ({s['files'][0]['path']})")
            scenes.remove(s)
        tid = self.tag_id(cfg.resync_tag)
        log.info(f"{len(scenes)} scene(s) to re-sync")
        folders: List[str] = []
        for i, scene in enumerate(scenes):
            log.progress(i / max(1, len(scenes)))
            try:
                if self.resync_scene(scene, alass):
                    folders.append(os.path.dirname(scene["files"][0]["path"]))
                    if tid and not cfg.dry_run:
                        self.stash.update_scenes({"ids": [scene["id"]], "tag_ids": {"ids": [tid], "mode": "REMOVE"}})
            except Exception as err:
                self.counts["errors"] += 1
                log.error(f"scene {scene['id']}: {err}")
        log.progress(1.0)
        self.tag_retimed_scenes()
        if folders and not cfg.dry_run:
            try:
                self.refresh_mount(folders)
            except RcloneError as err:
                log.error(f"could not refresh the mount ({err})")
        verb = "would re-time" if cfg.dry_run else "re-timed"
        log.info(f"done: {verb} {self.counts['written']} subtitle file(s); {self.counts['errors']} error(s)")

    def resync_scene(self, scene: dict, alass: str) -> bool:
        cfg = self.cfg
        f = (scene.get("files") or [None])[0]
        if not f:
            log.warning(f"scene {scene['id']}: no file")
            return False
        video = f["path"]
        folder, stem = os.path.dirname(video), os.path.splitext(os.path.basename(video))[0]
        sufs = sc.subtitle_suffixes(listdir(folder), stem)
        ref = os.path.join(folder, stem + cfg.reference) if cfg.reference in sufs else None
        todo = [s for s in sufs if not (ref and s == cfg.reference)]
        if not todo:
            log.info(f"scene {scene['id']}: {os.path.basename(video)} has no subtitle to re-time"
                     + (f" besides the reference {cfg.reference}" if ref else ""))
            return True
        against = ref or video
        env = dict(os.environ)
        ff = shutil.which(os.path.expanduser(cfg.ffmpeg))
        if ff:
            env["ALASS_FFMPEG_PATH"] = ff
            probe = os.path.join(os.path.dirname(ff), "ffprobe")
            if os.path.exists(probe):
                env["ALASS_FFPROBE_PATH"] = probe
        done = failed = 0
        with tempfile.TemporaryDirectory(prefix="subtitle-sync-") as tmp:
            for suf in todo:
                src = os.path.join(folder, stem + suf)
                out = os.path.join(tmp, "out" + os.path.splitext(suf)[1])
                proc = subprocess.run([alass, against, src, out], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      env=env, timeout=3600)
                if proc.returncode != 0 or not os.path.exists(out):
                    self.counts["errors"] += 1
                    failed += 1
                    log.error(f"scene {scene['id']}: alass failed on {os.path.basename(src)}: "
                              f"{proc.stdout.decode('utf-8', 'replace').strip()[-300:]}")
                    continue
                with open(out, "rb") as fh:
                    data = fh.read()
                with open(src, "rb") as fh:
                    if fh.read() == data:
                        log.info(f"scene {scene['id']}: {os.path.basename(src)} already in sync")
                        continue
                self.counts["written"] += 1
                self.retimed[video] = str(scene["id"])
                via = f"the reference {os.path.basename(ref)}" if ref else "the audio"
                if cfg.dry_run:
                    log.info(f"scene {scene['id']}: would re-time {os.path.basename(src)} against {via}")
                    continue
                self.backup(src)
                self.write(src, data, overwrite=True)
                done += 1
                log.info(f"scene {scene['id']}: re-timed {os.path.basename(src)} against {via} "
                         f"(the original is {os.path.basename(src)}.orig)")
        return not failed           # the tag stays on a scene with a failure, for another try

    def backup(self, src: str) -> None:
        """Keep the first original as <name>.orig (never replaced)."""
        orig = src + ".orig"
        if self.cfg.on_mount(src):
            if not os.path.exists(orig):
                with open(src, "rb") as fh:
                    data = fh.read()
                remote = self.cfg.remote_path(orig)
                self.rclone.upload(os.path.dirname(remote), os.path.basename(remote), data)
            return
        if not os.path.exists(orig):
            shutil.copy2(src, orig)


def main() -> None:
    payload = json.loads(sys.stdin.read() or "{}")
    stash = StashInterface(payload.get("server_connection") or {})
    settings = (stash.get_configuration() or {}).get("plugins", {}).get(PLUGIN_ID) or {}
    cfg = Config(settings, payload.get("args") or {})
    run = Run(stash, cfg)
    try:
        if cfg.mode == "check":
            run.check()
        elif cfg.mode == "carry":
            run.carry()
        elif cfg.mode == "resync":
            run.resync()
        else:
            raise SystemExit(f"Unknown task mode {cfg.mode!r}.")
    except SystemExit as exc:
        if exc.code not in (None, 0):
            log.error(str(exc.code))
            log.exit(err=str(exc.code))
        raise
    log.exit("ok")


if __name__ == "__main__":
    main()
