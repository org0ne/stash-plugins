#!/usr/bin/env python3
"""
jasna-batch.py -- Stash plugin entry point.

Tag a scene "Jasna-Batch Queue: <preset>" and it is queued on stash-jasna-bridge for an
offline Jasna restoration with that preset's flags. The bridge runs the
jobs one at a time on the GPU it shares with the live JASNA ON stream,
then runs this plugin's "Sync jobs" task after every state change. With
several bridges (one per GPU host) in the Bridge URL setting, each job
goes to the node with the least video waiting for its speed, among those
that take the preset, and Sync walks every node. Sync
moves the original scene's status tag (Queued / Processing / Done /
Failed) and, for a finished job, prepares the result for Stash: copies the
source folder's sidecars next to the restored file under the new name,
writes an edited .nfo (marker in the title, extra genres, Jellyfin/Kodi
leftovers stripped), drops a -jasna-command.txt sidecar and scans the new
folder. Everything the NFO needs is in place before the scan, so the
nfoSceneParser already hooked on Scene.Create.Post fills the new scene
from it as the scan creates it; this plugin does nothing NFO -> Stash.

Invoked by Stash with a JSON payload on stdin:
  {"server_connection": {...},
   "args": {"mode": "check"|"queue"|"sync"|"refresh"|"restored"|"archive"|"options"|"preview"|"lut_save"|"lut_reset", "dry_run": bool, "job_id": str}
        or {"hookContext": {"id": ..., "type": "Scene.Update.Post", ...}}}

Everything that needs no Stash lives in jasna_batch_core.py.
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

import stashapi.log as log
from stashapi.stashapp import StashInterface

import jasna_batch_core as core

PLUGIN_ID = "jasna-batch"
PLUGIN_VERSION = "0.18.0"

PARENT_TAG = core.TAG_PREFIX
STATUS_TAGS = {
    "queued": f"{core.TAG_PREFIX} Status: Queued",
    "running": f"{core.TAG_PREFIX} Status: Processing",
    "done": f"{core.TAG_PREFIX} Status: Done",
    "failed": f"{core.TAG_PREFIX} Status: Failed",
}
OUTPUT_TAG = f"{core.TAG_PREFIX}: Output"
# Names before 0.5.0. A tag found under its old name is renamed in place, so
# it keeps its id, its scenes and the saved filters that use it.
LEGACY_TAGS = {
    PARENT_TAG: "Jasna Batch",
    STATUS_TAGS["queued"]: "Jasna: Queued",
    STATUS_TAGS["running"]: "Jasna: Processing",
    STATUS_TAGS["done"]: "Jasna: Done",
    STATUS_TAGS["failed"]: "Jasna: Failed",
    f"{core.TAG_PREFIX}: Restored": "Jasna: Restored",
}
TAG_DESCRIPTIONS = {
    PARENT_TAG: f"Tags of the jasna-batch plugin. '{core.trigger_tag('<preset>')}' queues a scene for an offline "
                f"Jasna restoration; the Status tags show where its job is; Restored and Output mark finished work.",
    "trigger": "Queue this scene for a Jasna restoration with preset {name!r}: {flags} (jasna-batch).",
    "queued": "Waiting on the bridge's job queue (jasna-batch).",
    "running": "Jasna is restoring this scene's file now (jasna-batch). JASNA ON is unavailable meanwhile.",
    "done": "Restored and ingested: the new scene lives in the target folder (jasna-batch).",
    "failed": "The job or its ingestion failed; the reason is in the Stash log and the bridge's job log. "
              "Fix the cause and run the Sync jobs task to retry ingestion, or re-tag the scene to run again.",
    "restored": "A Jasna restoration of this scene's file exists under the target root (jasna-batch). Added on "
                "success and never removed by the plugin; the sub-tags name the preset. Exclude it, sub-tags "
                "included, to leave restored scenes out of future runs.",
    "restored_preset": "A Jasna restoration of this scene's file with preset {name!r} exists under the target "
                       "root (jasna-batch).",
    "output": "This scene's file is a Jasna restoration made by jasna-batch; the sub-tags name the preset.",
    "output_preset": "This scene's file is a Jasna restoration made by jasna-batch with preset {name!r}.",
}
DEFAULT_RESTORED_TAG = f"{core.TAG_PREFIX}: Restored"
DEFAULT_BRIDGE_URL = "http://127.0.0.1:8770/jasna"
DEFAULT_MARKER = "[LTX]"
DEFAULT_GENRES = "LTX, Jasna"
DEFAULT_IGNORE = "*.bak, .lada_*"
DEFAULT_SCAN_GENERATE = "sprites"
DEFAULT_AUDIO = "aac"
# Names accepted in the scanGenerate setting -> ScanMetadataInput flags.
SCAN_GENERATORS = {"covers": "scanGenerateCovers", "previews": "scanGeneratePreviews",
                   "imagepreviews": "scanGenerateImagePreviews", "sprites": "scanGenerateSprites",
                   "phashes": "scanGeneratePhashes", "thumbnails": "scanGenerateThumbnails",
                   "clippreviews": "scanGenerateClipPreviews"}
PENDING_SCAN = "pending-scan"   # ingest()'s answer while the scan it queued has not run yet
SCENE_FRAGMENT = "id title tags { id name } files { id path height } custom_fields"
METADATA_FRAGMENT = ("id title code date details director urls rating100 studio { id } performers { id } "
                     "groups { group { id } scene_index } tags { id name } files { id path } paths { screenshot }")
KNOWN_SETTINGS = {"bridgeUrl", "bridgeToken", "queuePageUrl", "presets", "targetRoot", "titleMarker",
                  "extraGenres", "cleanHtml", "ignorePatterns", "stopAfter", "scanGenerate", "audioCodec",
                  "restoredTag", "archiveRoot", "archiveOnRestore", "cloudArchive", "rcloneMount", "rcloneUrl",
                  "rcloneCredentials", "noSubtitleSync"}
# After ingesting, Sync queues subtitle-sync's carry for the new scenes'
# codes: a replaced copy's subtitles on another timeline than the restoration
# (an upgrade with upgrade_timed off) are re-timed onto it.
SUBTITLE_SYNC_ID = "subtitle-sync"
SUBTITLE_SYNC_TASK = "Carry subtitles to upgraded copies"
DEFAULT_RCLONE_MOUNT = "/mnt/pikpak = pikpak:"
DEFAULT_RCLONE_URL = "http://192.168.11.102:5572"
DEFAULT_RCLONE_CREDS = "~/.config/jasna-batch/rclone-rc.env"
NO_GENERATORS = {flag: False for flag in ("scanGenerateCovers", "scanGeneratePreviews", "scanGenerateImagePreviews",
                                          "scanGenerateSprites", "scanGeneratePhashes", "scanGenerateThumbnails",
                                          "scanGenerateClipPreviews")}


class Config:
    def __init__(self, settings: Dict[str, Any], args: Dict[str, Any]):
        def text(key: str, default: str = "") -> str:
            value = settings.get(key)
            return (value.strip() if isinstance(value, str) else "") or default

        self.raw = dict(settings)
        # One bridge, or several: "name = url speed=N only=preset; ..."
        self.nodes, self.node_problems = core.parse_nodes(text("bridgeUrl"), DEFAULT_BRIDGE_URL)
        self.bridge_token = text("bridgeToken")
        self.queue_page_url = text("queuePageUrl")
        self.presets, self.preset_problems = core.parse_presets(text("presets"))
        self.target_root = text("targetRoot").rstrip("/")
        # Permanent mark on a source scene once a restoration of it exists.
        self.restored_tag = text("restoredTag", DEFAULT_RESTORED_TAG)
        taken = {t.lower() for t in STATUS_TAGS.values()} | {PARENT_TAG.lower(), OUTPUT_TAG.lower()}
        if self.restored_tag.lower() in taken:
            self.preset_problems.append(f"Restored tag {self.restored_tag!r} is the name of a status tag; "
                                        f"using {DEFAULT_RESTORED_TAG!r}")
            self.restored_tag = DEFAULT_RESTORED_TAG
        for p in list(self.presets):
            if p.tag.lower() == self.restored_tag.lower():
                self.preset_problems.append(f"{p.name!r}: its trigger tag is the Restored tag; preset skipped")
                self.presets.remove(p)
        # Restored sources' folders move under here ("" = never), by the
        # Archive task or, with archive_on_restore, by Sync as they finish.
        self.archive_root = core.clean_dir(text("archiveRoot"))
        self.archive_on_restore = bool(settings.get("archiveOnRestore"))
        # Restored sources on a cloud mount move inside the cloud instead,
        # through the mount's rclone RC: "source folder = destination; ...".
        self.cloud_archive, self.cloud_problems = core.parse_folder_map(text("cloudArchive"))
        self.rclone_mount, problem = core.parse_rclone_mount(text("rcloneMount", DEFAULT_RCLONE_MOUNT))
        if problem:
            self.cloud_problems.append(f"Rclone mount: {problem}")
        self.rclone_url = text("rcloneUrl", DEFAULT_RCLONE_URL)
        self.rclone_creds = text("rcloneCredentials", DEFAULT_RCLONE_CREDS)
        self.marker = text("titleMarker", DEFAULT_MARKER)
        self.genres = [g.strip() for g in text("extraGenres", DEFAULT_GENRES).split(",") if g.strip()]
        self.clean_html = bool(settings.get("cleanHtml"))
        self.ignore_patterns = [p.strip() for p in text("ignorePatterns", DEFAULT_IGNORE).split(",") if p.strip()]
        self.stop_after = text("stopAfter").lower()   # "" or "prepare"
        # Jasna copies the source's audio stream; the bridge re-encodes any
        # other codec to this one after Jasna finishes. "copy" leaves it.
        self.audio_codec = text("audioCodec", DEFAULT_AUDIO).lower()
        if self.audio_codec in ("copy", "none", "off", "keep"):
            self.audio_codec = ""
        # Generators forced ON for this plugin's scans, on top of Stash's own
        # scan defaults (Settings > Tasks > Scan). "none" = the defaults only.
        wanted = [w.strip().lower().replace(" ", "").replace("_", "") for w in text("scanGenerate", DEFAULT_SCAN_GENERATE).split(",")]
        self.scan_generate = [w for w in wanted if w in SCAN_GENERATORS]
        self.scan_generate_unknown = [w for w in wanted if w and w not in SCAN_GENERATORS and w != "none"]
        self.mode = (args.get("mode") or "").strip().lower()
        self.dry_run = bool(args.get("dry_run"))
        self.job_id = str(args.get("job_id") or "").strip()
        self.event = str(args.get("event") or "").strip()
        # Set by the follow-up Sync this plugin queues behind a scan: the
        # scan for cfg.job_id has run by the time this one executes. Sent as
        # the int 1, not True: stashapi's run_plugin_task tests int before
        # bool and would send a bool as an Int, which Stash rejects (422).
        self.after_scan = str(args.get("after_scan") or "").strip().lower() in ("1", "true", "yes")
        self.subtitle_sync = not settings.get("noSubtitleSync")

    def preset(self, name: str) -> Optional[core.Preset]:
        for p in self.presets:
            if p.name.lower() == name.lower():
                return p
        return None


# ---------------------------------------------------------------------------
# Bridge client
# ---------------------------------------------------------------------------

class BridgeError(Exception):
    def __init__(self, status: int, message: str, body: Optional[dict] = None):
        super().__init__(message)
        self.status = status
        self.body = body or {}


class Bridge:
    """Client for one bridge node."""

    def __init__(self, node: core.Node, token: str):
        self.node = node
        self.name = node.name
        self.base = node.url
        self.token = token

    def call(self, method: str, path: str, body: Optional[dict] = None, timeout: float = 30) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                ctype = resp.headers.get_content_type()
        except urllib.error.HTTPError as err:
            with err:
                raw = err.read()
            try:
                payload = json.loads(raw.decode())
            except ValueError:
                payload = {"error": raw.decode(errors="replace")[:200] or f"HTTP {err.code}"}
            raise BridgeError(err.code, payload.get("error") or f"HTTP {err.code}", payload)
        except (urllib.error.URLError, OSError) as err:
            raise BridgeError(0, f"cannot reach the bridge at {self.base}: {err}")
        except TimeoutError as err:
            raise BridgeError(0, f"the bridge at {self.base} did not answer in {timeout:g}s: {err}")
        if ctype == "text/plain":
            return raw.decode(errors="replace")
        try:
            return json.loads(raw.decode())
        except ValueError:
            raise BridgeError(0, f"{self.base}{path} did not answer JSON (is {self.base} routed to the bridge?)")

    def health(self) -> dict:
        return self.call("GET", "/health")

    def submit(self, scene_id: str, file_path: str, output_path: str, preset: core.Preset, audio: str = "") -> dict:
        return self.call("POST", "/jobs", {"scene_id": str(scene_id), "file_path": file_path,
                                           "output_path": output_path, "preset": preset.name,
                                           "flags": preset.flags, "audio": audio})

    def jobs(self, unacknowledged: bool = True) -> List[dict]:
        q = "?unacknowledged=1" if unacknowledged else ""
        return self.call("GET", "/jobs" + q).get("jobs", [])

    def batch_info(self) -> dict:
        return self.call("GET", "/batch") or {}

    def active_jobs(self) -> List[dict]:
        """Queued and running jobs: this node's load."""
        return self.call("GET", "/jobs?state=queued,running", timeout=10).get("jobs", [])

    def job(self, job_id: str) -> dict:
        return self.call("GET", f"/jobs/{job_id}")["job"]

    def cancel(self, job_id: str) -> dict:
        return self.call("DELETE", f"/jobs/{job_id}")

    def move(self, job_id: str, before: str) -> None:
        self.call("POST", f"/jobs/{job_id}/move", {"before": before})

    def ack(self, job_id: str, scene_id: Optional[str] = None) -> None:
        # scene_id = the Stash scene made from the output; the queue page links the done job to it
        self.call("POST", f"/jobs/{job_id}/ack", {"scene_id": str(scene_id)} if scene_id else None)

    def log_tail(self, job_id: str, lines: int = 15) -> str:
        try:
            text = self.call("GET", f"/jobs/{job_id}/log")
        except BridgeError:
            return ""
        return "\n".join(str(text).rstrip().splitlines()[-lines:])


# ---------------------------------------------------------------------------
# Stash helpers
# ---------------------------------------------------------------------------

class Tags:
    """Case-insensitive name -> id over every tag, loaded on first use;
    creates on demand (never in a dry run).

    Loading every tag is a ~0.4 s, 450 KB request on a large library. The
    Scene.Update.Post hook runs once per scene of every bulk edit and almost
    always has nothing to do, so it must not pay for this up front."""

    def __init__(self, stash: StashInterface, dry_run: bool):
        self.stash = stash
        self.dry_run = dry_run
        self._loaded = False
        self._ids_map: Dict[str, str] = {}
        self._parents_map: Dict[str, List[str]] = {}
        self.created: List[str] = []

    def _load(self) -> None:
        if self._loaded:
            return
        for tag in self.stash.find_tags(fragment="id name parents { id }") or []:
            self._ids_map.setdefault(tag["name"].strip().lower(), tag["id"])
            self._parents_map[tag["id"]] = [p["id"] for p in tag.get("parents") or []]
        self._loaded = True

    @property
    def _ids(self) -> Dict[str, str]:
        self._load()
        return self._ids_map

    @property
    def _parents(self) -> Dict[str, List[str]]:
        self._load()
        return self._parents_map

    def get(self, name: str) -> Optional[str]:
        return self._ids.get(name.strip().lower())

    def children(self, tag_id: str) -> List[str]:
        return [t for t, parents in self._parents.items() if tag_id in parents]

    def ensure(self, name: str, description: str = "", parent_id: Optional[str] = None,
               legacy: Optional[str] = None) -> Optional[str]:
        """The tag's id, created if missing. A tag still under its `legacy`
        name is renamed instead, keeping its id and scenes."""
        tag_id = self.get(name)
        if not tag_id and legacy and self.get(legacy):
            tag_id = self.get(legacy)
            if self.dry_run:
                log.info(f"[dry-run] would rename tag {legacy!r} to {name!r}")
            else:
                update: Dict[str, Any] = {"id": tag_id, "name": name.strip()}
                if description:
                    update["description"] = description
                self.stash.update_tag(update)
                self.created.append(f"{legacy} -> {name}")
                log.info(f"renamed tag {legacy!r} to {name!r} (id {tag_id})")
                del self._ids[legacy.strip().lower()]
            self._ids[name.strip().lower()] = tag_id
        if tag_id:
            if parent_id and parent_id not in self._parents.get(tag_id, []) and not self.dry_run:
                parents = self._parents.get(tag_id, []) + [parent_id]
                self.stash.update_tag({"id": tag_id, "parent_ids": parents})
                self._parents[tag_id] = parents
            return tag_id
        if self.dry_run:
            if name not in self.created:
                self.created.append(name)
                log.info(f"[dry-run] would create tag {name!r}")
            return None
        tag_in: Dict[str, Any] = {"name": name.strip()}
        if description:
            tag_in["description"] = description
        if parent_id:
            tag_in["parent_ids"] = [parent_id]
        created = self.stash.create_tag(tag_in)
        self._ids[name.strip().lower()] = created["id"]
        self._parents[created["id"]] = [parent_id] if parent_id else []
        self.created.append(name)
        log.info(f"created tag {name!r} (id {created['id']})")
        return created["id"]


def scene_label(scene: dict) -> str:
    path = scene_primary_path(scene)
    return f"scene {scene['id']} ({os.path.basename(path) if path else 'no file'})"


def scene_primary_path(scene: dict) -> Optional[str]:
    for f in scene.get("files") or []:
        if f.get("path"):
            return f["path"]
    return None


class Upgrade:
    """A scene that is a better copy of another one, linked by jav-scout's
    upgrade Accept through custom fields on the new copy's scene:
      upgrade_of     the scene id of the copy it replaces (one part of it)
      upgrade_stem   "1": the parts line up, name the file after that part
      upgrade_timed  "1": the runtimes match, its subtitles fit too
    The restoration is named after the replaced copy, and its sidecars and
    metadata come from there instead of from the new copy (a PikPak
    download with neither)."""

    def __init__(self, scene: dict, path: str, stem: bool, timed: bool):
        self.scene, self.path, self.stem, self.timed = scene, path, stem, timed

    @staticmethod
    def flag(value: Any) -> bool:
        return str(value).strip().lower() in ("1", "true", "yes")


def scene_tag_names(scene: dict) -> List[str]:
    return [t["name"] for t in scene.get("tags") or []]


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------

class IngestError(Exception):
    pass


class ArchiveError(Exception):
    pass


class RcloneError(Exception):
    pass


class Rclone:
    """The rclone RC of the mount Stash sees a cloud remote through (the
    NAS's `rclone mount pikpak:` with --rc). Every call names the remote's
    root Fs ("pikpak:") plus a path inside it, never "pikpak:<path>": a path
    Fs is a second login whose token refresh logs the mount out (PikPak
    rotates the refresh token)."""

    def __init__(self, url: str, remote: str, creds_file: str):
        self.url = url.rstrip("/")
        self.remote = remote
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

    def call(self, command: str, timeout: float = 60, **params: Any) -> dict:
        req = urllib.request.Request(f"{self.url}/{command}", data=json.dumps(params).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": self._auth})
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

    def files(self, path: str) -> Optional[List[str]]:
        """Every file under `path` (recursive), relative to it; None if the
        folder does not exist."""
        try:
            listing = self.call("operations/list", timeout=120, fs=self.remote, remote=path,
                                opt={"recurse": True, "filesOnly": True}).get("list") or []
        except RcloneError as err:
            if "not found" in str(err).lower():
                return None
            raise
        return sorted(e["Path"][len(path) + 1:] if path else e["Path"] for e in listing)

    def movefile(self, src: str, dst: str) -> None:
        """A server-side move inside the remote (instant on PikPak); the
        destination's folders are made as needed."""
        self.call("operations/movefile", timeout=600, srcFs=self.remote, srcRemote=src,
                  dstFs=self.remote, dstRemote=dst)

    def rmdirs(self, path: str) -> None:
        """Remove the empty folders under `path`, and `path` if empty."""
        self.call("operations/rmdirs", timeout=120, fs=self.remote, remote=path, leaveRoot=False)

    def refresh(self, *paths: str) -> None:
        """Make the mount re-read these folders and every one above them now
        (it otherwise keeps listings for an hour): the root, then one level
        per call, top down; several folders in one call miss new ones."""
        self.call("vfs/refresh")
        for d in core.parent_levels(*paths):
            self.call("vfs/refresh", dir=d)


class Run:
    def __init__(self, stash: StashInterface, cfg: Config):
        self.stash = stash
        self.cfg = cfg
        self.bridges = [Bridge(n, cfg.bridge_token) for n in cfg.nodes]
        self.tags = Tags(stash, cfg.dry_run)
        self._rclone: Optional[Rclone] = None
        self.counts = {"queued": 0, "skipped": 0, "errors": 0, "ingested": 0, "tagged": 0}
        # Per node, the queued+running jobs as last fetched (None = the node
        # could not be asked; the reason is in _node_errors), plus scene
        # durations, for the scheduler. One fetch per run, updated locally
        # as jobs are submitted.
        self._node_jobs: Dict[str, Optional[List[dict]]] = {}
        self._node_errors: Dict[str, str] = {}
        self._node_batch: Dict[str, dict] = {}
        self._durations: Dict[str, Optional[float]] = {}
        self._active_scenes: set = set()   # Sync: scenes with a queued or running job
        self._restored_now: List[dict] = []   # Sync: source scenes marked restored this run
        self._carry_codes: List[str] = []     # Sync: codes of the scenes ingested this run, for subtitle-sync
        self._libraries: Optional[List[str]] = None

    @property
    def multi(self) -> bool:
        return len(self.bridges) > 1

    def bridge_for(self, job: dict) -> Bridge:
        """The node a job came from (Sync stamps job["node"])."""
        for b in self.bridges:
            if b.name == job.get("node"):
                return b
        return self.bridges[0]

    def job_ref(self, job: dict) -> str:
        return f"job {job.get('id')}" + (f" on {job['node']}" if self.multi and job.get("node") else "")

    # -- scheduling --------------------------------------------------------

    def node_jobs(self, bridge: Bridge) -> Optional[List[dict]]:
        if bridge.name not in self._node_jobs:
            try:
                self._node_jobs[bridge.name] = bridge.active_jobs()
            except BridgeError as err:
                self._node_jobs[bridge.name] = None
                self._node_errors[bridge.name] = str(err)
        return self._node_jobs[bridge.name]

    def node_batch(self, bridge: Bridge) -> dict:
        if bridge.name not in self._node_batch:
            try:
                self._node_batch[bridge.name] = bridge.batch_info()
            except BridgeError:
                self._node_batch[bridge.name] = {}
        return self._node_batch[bridge.name]

    def node_paused(self, bridge: Bridge) -> bool:
        """True while the node's queue is paused (its queue page's Pause
        button): new jobs go elsewhere, unless every node is paused."""
        return bool(self.node_batch(bridge).get("paused"))

    def scene_duration(self, scene_id: str) -> Optional[float]:
        if scene_id not in self._durations:
            duration = None
            try:
                scene = self.stash.find_scene(scene_id, fragment="id files { duration }") if scene_id else None
                for f in (scene or {}).get("files") or []:
                    if f.get("duration"):
                        duration = float(f["duration"])
                        break
            except Exception:
                pass
            self._durations[scene_id] = duration
        return self._durations[scene_id]

    def find_existing(self, source: str, preset_name: str) -> Optional[Tuple[Bridge, dict]]:
        """A queued or running job for this file and preset on any node."""
        for b in self.bridges:
            for job in self.node_jobs(b) or []:
                if job.get("stash_source") == source and (job.get("preset") or "").lower() == preset_name.lower():
                    return b, job
        return None

    def choose_node(self, preset: core.Preset) -> Tuple[Optional[Bridge], List[str]]:
        """The node to send a job with this preset to: among the nodes that
        take the preset and can be asked, the one with the least video
        waiting divided by its speed; the setting's order on a tie. Also
        returns one line per node for the log."""
        loads: List[Tuple[core.Node, float]] = []
        paused: List[Tuple[core.Node, float]] = []
        by_name = {b.name: b for b in self.bridges}
        notes: List[str] = []
        for b in self.bridges:
            if not b.node.accepts(preset.name):
                notes.append(f"{b.name}: does not take preset {preset.name!r}")
                continue
            if preset.wrapper_flags and not self.node_batch(b).get("wrapper"):
                notes.append(f"{b.name}: no batch.wrapper, cannot run {' '.join(preset.wrapper_flags)}")
                continue
            jobs = self.node_jobs(b)
            if jobs is None:
                notes.append(f"{b.name}: {self._node_errors.get(b.name, 'unavailable')}")
                continue
            load = core.estimate_load(jobs, self.scene_duration)
            is_paused = self.node_paused(b)
            (paused if is_paused else loads).append((b.node, load))
            notes.append(f"{b.name}: {len(jobs)} job(s), {load / 3600:.1f}h of video"
                         + (f" / speed {b.node.speed:g} = {load / b.node.speed / 3600:.1f}h" if b.node.speed != 1 else "")
                         + (" (paused)" if is_paused else ""))
        if not loads and paused:
            notes.append("every node is paused; queueing on the least loaded one anyway")
            loads = paused
        if not loads:
            return None, notes
        best = core.rank_nodes(loads)[0][0]
        return by_name[best.name], notes

    # -- tags --------------------------------------------------------------

    def ensure_tag_tree(self) -> None:
        """Create the plugin's tags, renaming any still under a pre-0.5.0
        name. Makes no Stash call once they all exist."""
        parent = self.parent_tag()
        for key, name in STATUS_TAGS.items():
            self.tags.ensure(name, TAG_DESCRIPTIONS[key], parent, LEGACY_TAGS.get(name))
        self.preset_tag("restored", "")
        self.preset_tag("output", "")
        for p in self.cfg.presets:
            description = TAG_DESCRIPTIONS["trigger"].format(name=p.name, flags=" ".join(p.flags))
            self.tags.ensure(p.tag, description + (f" ({p.comment})" if p.comment else ""), parent,
                             core.legacy_trigger_tag(p.name))

    def parent_tag(self) -> Optional[str]:
        return self.tags.ensure(PARENT_TAG, TAG_DESCRIPTIONS[PARENT_TAG], legacy=LEGACY_TAGS[PARENT_TAG])

    def preset_tag_name(self, kind: str, preset_name: str) -> str:
        """kind "restored" (source scene) or "output" (the new scene): the
        tag for that preset, or the bare parent tag when the preset is ""."""
        parent = self.cfg.restored_tag if kind == "restored" else OUTPUT_TAG
        return core.preset_child_tag(parent, preset_name) if preset_name else parent

    def preset_tag(self, kind: str, preset_name: str) -> Optional[str]:
        """The id of preset_tag_name(kind, preset_name), created (under its
        parent) on demand: a preset since renamed or deleted keeps its tag."""
        parent_name = self.preset_tag_name(kind, "")
        parent = self.tags.ensure(parent_name, TAG_DESCRIPTIONS[kind], self.parent_tag(), LEGACY_TAGS.get(parent_name))
        if not preset_name:
            return parent
        return self.tags.ensure(self.preset_tag_name(kind, preset_name),
                                TAG_DESCRIPTIONS[f"{kind}_preset"].format(name=preset_name), parent)

    def _with_preset_tag(self, wanted: List[str], kind: str, preset_name: str) -> Tuple[List[str], Optional[str]]:
        """`wanted` plus the kind's tag for the preset. A preset's tag
        replaces the bare parent, which only marks work of an unknown preset."""
        tag = self.preset_tag(kind, preset_name)
        bare = self.tags.get(self.preset_tag_name(kind, ""))
        out = [t for t in wanted if not (preset_name and t == bare)]
        if tag and tag not in out:
            out.append(tag)
        return out, tag

    def set_status(self, scene: dict, status: Optional[str], drop_triggers: List[str] = (), note: str = "",
                   restored: Optional[str] = None) -> None:
        """Replace the scene's jasna-batch status tag with `status` (None =
        none), drop the named trigger tags and, with `restored` (the preset's
        name, "" if unknown), add the permanent Restored tag. One
        sceneUpdate, only if something changes."""
        status_ids = {self.tags.get(n) for n in STATUS_TAGS.values()} - {None}
        drop_ids = {self.tags.get(n) for n in drop_triggers} - {None}
        current = [t["id"] for t in scene.get("tags") or []]
        wanted = [t for t in current if t not in status_ids and t not in drop_ids]
        if status:
            sid = self.tags.get(STATUS_TAGS[status])
            if sid and sid not in wanted:
                wanted.append(sid)
        label = STATUS_TAGS[status] if status else "no status tag"
        if restored is not None:
            wanted, tag = self._with_preset_tag(wanted, "restored", restored)
            if tag and tag not in current:
                label += f" + {self.preset_tag_name('restored', restored)}"
        self.update_tags(scene, wanted, label, note)

    def add_preset_tag(self, scene: dict, kind: str, preset_name: str, note: str = "") -> bool:
        """Add the kind's tag for the preset, leaving every other tag as it
        is (but a bare parent the preset's tag replaces). True if the scene
        needed it."""
        name = self.preset_tag_name(kind, preset_name)
        current = [t["id"] for t in scene.get("tags") or []]
        wanted, tag = self._with_preset_tag(current, kind, preset_name)
        if tag is None:   # a dry run that would first create the tag
            log.info(f"[dry-run] {scene_label(scene)}: would set {name}" + (f" ({note})" if note else ""))
            return True
        if sorted(wanted) == sorted(current):
            return False
        self.update_tags(scene, wanted, name, note)
        return True

    def version_parent_tag(self) -> Optional[str]:
        return self.tags.ensure(core.VERSION_TAG_PARENT, "The Jasna release that made this restored file; the "
                                "sub-tags name the version (jasna-batch).")

    def add_version_tag(self, scene: dict, version: str, note: str = "") -> bool:
        """Add "Jasna <version>" (under "Jasna version"), leaving every other
        tag as it is. True if the scene needed it; False also for an unknown
        version."""
        name = core.version_tag(version)
        if not name:
            log.warning(f"{scene_label(scene)}: Jasna version unknown; no version tag" + (f" ({note})" if note else ""))
            return False
        tag = self.tags.ensure(name, f"Restored by Jasna {name[len('Jasna '):]} (jasna-batch).",
                               self.version_parent_tag())
        current = [t["id"] for t in scene.get("tags") or []]
        if tag is None:   # a dry run that would first create the tag
            log.info(f"[dry-run] {scene_label(scene)}: would set {name}" + (f" ({note})" if note else ""))
            return True
        if tag in current:
            return False
        self.update_tags(scene, current + [tag], name, note)
        return True

    def update_tags(self, scene: dict, wanted: List[str], label: str, note: str = "") -> None:
        current = [t["id"] for t in scene.get("tags") or []]
        if sorted(wanted) == sorted(current):
            return
        if self.cfg.dry_run:
            log.info(f"[dry-run] {scene_label(scene)}: would set {label}" + (f" ({note})" if note else ""))
            return
        if not scene.get("tags") and not self.stash.find_scene(scene["id"], fragment="id"):
            return  # a stand-in for a deleted scene: nothing to tag
        self.stash.update_scene({"id": scene["id"], "tag_ids": wanted})
        self.counts["tagged"] += 1
        log.info(f"{scene_label(scene)}: {label}" + (f" ({note})" if note else ""))

    # -- queueing ----------------------------------------------------------

    def triggers_on(self, scene: dict) -> List[core.Preset]:
        """Presets whose trigger tag the scene carries. A pre-0.5.0 trigger
        name counts too: ensure_tag_tree renames that tag in place (same id),
        so matching the old name before the rename is the same answer."""
        names = {n.lower() for n in scene_tag_names(scene)}
        return [p for p in self.cfg.presets
                if p.tag.lower() in names or core.legacy_trigger_tag(p.name).lower() in names]

    def upgrade_of(self, scene: dict) -> Optional[Upgrade]:
        """The copy this scene replaces, if jav-scout linked one (Upgrade)."""
        fields = scene.get("custom_fields") or {}
        old_id = str(fields.get("upgrade_of") or "").strip()
        if not old_id:
            return None
        old = self.stash.find_scene(old_id, fragment=SCENE_FRAGMENT)
        path = scene_primary_path(old) if old else None
        if not path:
            log.warning(f"{scene_label(scene)}: upgrade_of {old_id}, but that scene (or its file) is gone; "
                        f"treated as a plain source")
            return None
        return Upgrade(old, path, Upgrade.flag(fields.get("upgrade_stem")), Upgrade.flag(fields.get("upgrade_timed")))

    def sidecar_plan(self, job: dict, scene: dict) -> core.SidecarPlan:
        """Sidecars for a finished job: from the source's folder, or for an
        upgrade from the replaced copy's folder (renamed onto the new stem)."""
        plan = self.plan_for(job)
        up = self.upgrade_of(scene)
        if up is None:
            return core.plan_sidecars(plan, self.cfg.ignore_patterns)
        old = core.OutputPlan(up.path, os.path.dirname(up.path), os.path.splitext(os.path.basename(up.path))[0],
                              plan.dest_dir, plan.new_stem, plan.video)
        return core.plan_sidecars(old, self.cfg.ignore_patterns, timed=up.timed)

    def submit_scene(self, scene: dict, preset: core.Preset) -> None:
        source = scene_primary_path(scene)
        label = scene_label(scene)
        if not source:
            log.warning(f"{label}: has no file; leaving the {preset.tag!r} tag")
            self.counts["errors"] += 1
            return
        if len(scene.get("files") or []) > 1:
            log.info(f"{label}: has {len(scene['files'])} files; the primary one is restored")
        height = (scene["files"][0].get("height") or 0) if preset.upscale else 0
        if height > core.UPSCALE_MAX_HEIGHT:
            why = f"{height}p source; {core.UPSCALE_FLAG} takes sources up to {core.UPSCALE_MAX_HEIGHT}p"
            log.error(f"{label}: not queued for preset {preset.name!r}: {why}")
            self.counts["errors"] += 1
            self.set_status(scene, "failed", [preset.tag], why)
            return
        up = self.upgrade_of(scene)
        plan = core.plan_output(source, self.cfg.target_root, preset.name, self.cfg.marker,
                                folder_from=up.path if up else None, stem_from=up.path if up and up.stem else None)
        if up:
            log.info(f"{label}: an upgrade of scene {up.scene['id']}; named after {os.path.basename(up.path)}")
        if os.path.exists(plan.video):
            log.info(f"{label}: {plan.video} already exists; skipped (same scene, same preset)")
            self.counts["skipped"] += 1
            self.set_status(scene, "done", [preset.tag], "output already existed", restored=preset.name)
            return
        existing = self.find_existing(source, preset.name)
        if existing:
            bridge, job = existing
            log.info(f"{label}: already {job.get('state')} on {bridge.name} as job {job.get('id')}")
            self.set_status(scene, "queued", [preset.tag])
            return
        bridge, notes = self.choose_node(preset)
        if self.multi:
            for n in notes:
                log.debug(f"  node {n}")
        if bridge is None:
            why = "; ".join(notes)
            log.error(f"{label}: no bridge node can take preset {preset.name!r} ({why}) "
                      f"(the {preset.tag!r} tag is kept; fix the cause and run 'Queue tagged scenes')")
            self.counts["errors"] += 1
            self.set_status(scene, "failed", [], why[:80])
            return
        where = f" on {bridge.name}" if self.multi else ""
        if self.cfg.dry_run:
            log.info(f"[dry-run] {label}: would queue preset {preset.name!r}{where} -> {plan.video}")
            self.counts["queued"] += 1
            return
        try:
            result = bridge.submit(scene["id"], source, plan.video, preset, self.cfg.audio_codec)
        except BridgeError as err:
            if err.status == 409 and err.body.get("job"):
                log.info(f"{label}: already queued{where} as job {err.body['job'].get('id')}")
                self.set_status(scene, "queued", [preset.tag])
                return
            log.error(f"{label}: the bridge{where} refused the job for preset {preset.name!r}: {err} "
                      f"(the {preset.tag!r} tag is kept; fix the cause and run 'Queue tagged scenes')")
            self.counts["errors"] += 1
            self.set_status(scene, "failed", [], str(err)[:80])
            return
        job = result["job"]
        log.info(f"{label}: queued{where} as job {job['id']} (position {result.get('position')}), preset "
                 f"{preset.name!r} -> {plan.video}")
        self.counts["queued"] += 1
        # Count it towards the node's load for the rest of this run.
        if self._node_jobs.get(bridge.name) is not None:
            self._node_jobs[bridge.name].append(job)
        self.set_status(scene, "queued", [preset.tag])

    def hook(self, context: dict) -> None:
        if not str(context.get("type") or "").startswith("Scene.Update"):
            return
        scene_id = context.get("id")
        if not scene_id:
            return
        # This hook runs once per scene of every bulk edit, so the no-op path
        # must stay cheap: no tag-map load, no tag tree, one scene lookup.
        fields = context.get("inputFields")
        if fields and "tag_ids" not in fields:
            return  # the edit did not touch tags, so it cannot have added a trigger
        scene = self.stash.find_scene(scene_id, fragment=SCENE_FRAGMENT)
        if not scene:
            return
        presets = self.triggers_on(scene)
        if not presets:
            return  # every other scene edit: nothing to do
        self.ensure_tag_tree()   # renames pre-0.5.0 triggers; creates missing status tags
        if not self.cfg.target_root:
            log.error("Target root is not set (Settings > Plugins > Jasna Batch); the trigger tag is kept")
            return
        for preset in presets:
            self.submit_scene(scene, preset)

    def queue(self) -> None:
        if not self.cfg.presets:
            raise SystemExit("No presets configured (Settings > Plugins > Jasna Batch > Presets).")
        if not self.cfg.target_root:
            raise SystemExit("Target root is not set.")
        self.ensure_tag_tree()
        for preset in self.cfg.presets:
            tag_id = self.tags.get(preset.tag)
            if not tag_id:
                continue
            scenes = self.stash.find_scenes(
                f={"tags": {"value": [tag_id], "modifier": "INCLUDES", "depth": 0}}, fragment=SCENE_FRAGMENT) or []
            scenes.sort(key=lambda s: scene_primary_path(s) or "")
            log.info(f"{len(scenes)} scene(s) tagged {preset.tag!r}")
            for i, scene in enumerate(scenes):
                log.progress(i / max(1, len(scenes)))
                self.submit_scene(scene, preset)
        log.progress(1.0)
        c = self.counts
        log.info(f"Queue done: {c['queued']} queued, {c['skipped']} skipped, {c['errors']} error(s)"
                 + (" [dry run]" if self.cfg.dry_run else ""))

    # -- sync --------------------------------------------------------------

    def sync(self) -> None:
        """Reconcile status tags with the bridge's jobs and ingest the
        finished ones. Run by the bridge after every job state change, and
        by hand from Settings > Tasks."""
        if self.cfg.job_id:
            log.debug(f"sync triggered by the bridge: job {self.cfg.job_id} {self.cfg.event}")
        self.ensure_tag_tree()
        jobs: List[dict] = []
        down: List[str] = []
        for bridge in self.bridges:
            try:
                found = bridge.jobs(unacknowledged=True)
            except BridgeError as err:
                down.append(f"{bridge.name}: {err}")
                continue
            for job in found:
                job["node"], job["node_url"] = bridge.name, bridge.base
            jobs += found
        if down and len(down) == len(self.bridges):
            raise SystemExit("Cannot list jobs: " + "; ".join(down))
        for d in down:
            log.warning(f"bridge node {d}; its jobs are skipped this run")
        if not jobs:
            log.info("No unacknowledged jobs on " + ("any bridge node." if self.multi else "the bridge."))
            return
        self._active_scenes = {str(j.get("scene_id")) for j in jobs if j.get("state") in ("queued", "running")}
        for i, job in enumerate(jobs):
            log.progress(i / len(jobs))
            try:
                self.sync_job(job)
            except Exception as err:  # keep going through the list
                log.error(f"job {job.get('id')}: {err}")
                self.counts["errors"] += 1
        log.progress(1.0)
        if self._restored_now and self.cfg.archive_on_restore and (self.cfg.archive_root or self.cfg.cloud_archive):
            self.archive_scenes(self._restored_now, progress=False)
        self.queue_subtitle_sync()
        c = self.counts
        log.info(f"Sync done: {c['ingested']} ingested, {c['tagged']} scene(s) re-tagged, {c['errors']} error(s)"
                 + (" [dry run]" if self.cfg.dry_run else ""))

    def sync_job(self, job: dict) -> None:
        scene = self.stash.find_scene(job["scene_id"], fragment=SCENE_FRAGMENT)
        state = job["state"]
        src = os.path.basename(job.get("stash_source") or "")
        if scene is None:
            log.warning(f"{self.job_ref(job)} ({src}): scene {job['scene_id']} no longer exists in Stash"
                        + ("; ingesting the result anyway" if state == "done" else ""))
            if state == "done":
                # The restored file is still worth a scene of its own.
                scene = {"id": job["scene_id"], "tags": [], "files": [{"path": job.get("stash_source")}]}
            else:
                self.ack(job)
                return
        ref = self.job_ref(job)
        if state in ("queued", "running"):
            self.set_status(scene, state, note=ref)
            return
        if state == "cancelled":
            # A scene with another job queued or running keeps that job's
            # status: Refresh queued jobs replaces a job, and this Sync can
            # run after the replacement is queued; or another preset is.
            if str(job.get("scene_id")) not in self._active_scenes:
                self.set_status(scene, None, note=f"{ref} cancelled")
            self.ack(job)
            return
        output = job.get("stash_output") or ""
        if state == "failed" and output and os.path.exists(output):
            # Another job for this scene and preset made the file (BUR-144,
            # 2026-11-20: a retried job whose redo had been ingested on 11-10).
            # The scene has its restoration; this failure is not news.
            log.warning(f"{scene_label(scene)}: {ref} failed ({job.get('error')}), but {output} already exists "
                        f"from another job; marked done")
            self.set_status(scene, "done", note=f"{ref}: output already existed", restored=job.get("preset") or "")
            self._restored_now.append(scene)
            self.ack(job)
            return
        if state == "failed":
            tail = self.bridge_for(job).log_tail(job["id"])
            log.error(f"{scene_label(scene)}: {ref} failed: {job.get('error')}"
                      + (f"\n--- bridge job log (tail) ---\n{tail}" if tail else ""))
            self.set_status(scene, "failed", note=ref)
            self.ack(job)
            return
        # done
        if self.cfg.dry_run:
            self.describe_ingest(job)
            return
        try:
            new_id = self.ingest(job, scene)
        except IngestError as err:
            log.error(f"{scene_label(scene)}: {ref} finished but ingestion failed: {err}. "
                      f"Fix the cause and run 'Sync jobs' to retry.")
            self.counts["errors"] += 1
            self.set_status(scene, "failed", note="ingestion failed")
            return
        if new_id == PENDING_SCAN:
            return  # the follow-up Sync behind the scan finishes this job
        self.counts["ingested"] += 1
        preset = job.get("preset") or ""
        self.set_status(scene, "done", note=f"new scene {new_id}" if new_id else "prepared", restored=preset)
        self._restored_now.append(scene)
        if new_id:
            new_scene = self.stash.find_scene(new_id, fragment=SCENE_FRAGMENT)
            up = self.upgrade_of(scene)
            if new_scene and up:
                # the replaced copy's Stash metadata, on top of its NFO
                new_scene = self.copy_metadata(up.scene, new_scene) or new_scene
            elif new_scene and core.plan_sidecars(self.plan_for(job), self.cfg.ignore_patterns).nfo is None:
                new_scene = self.copy_metadata(scene, new_scene) or new_scene
            if new_scene:
                self.add_preset_tag(new_scene, "output", preset, f"made by {ref}")
                # re-read: add_preset_tag's update is not in new_scene's tags
                new_scene = self.stash.find_scene(new_id, fragment=SCENE_FRAGMENT) or new_scene
                self.add_version_tag(new_scene, job.get("jasna_version") or "", f"made by {ref}")
                self.want_subtitle_sync(new_scene)
        self.ack(job, new_id)

    def want_subtitle_sync(self, new_scene: dict) -> None:
        if not self.cfg.subtitle_sync:
            return
        found = self.stash.find_scene(new_scene["id"], fragment="id code") or {}
        code = (found.get("code") or "").strip().upper()
        if not code:
            log.info(f"  {scene_label(new_scene)}: no code, so subtitle-sync cannot look for a replaced copy")
        elif code not in self._carry_codes:
            self._carry_codes.append(code)

    def queue_subtitle_sync(self) -> None:
        """One subtitle-sync carry for the codes ingested this run, queued
        behind this Sync and its scans. It writes only subtitles a copy is
        missing, so subtitles copied at ingestion stay, and a code with no
        replaced copy in the trash costs nothing."""
        if not self._carry_codes or self.cfg.dry_run:
            return
        codes = ",".join(self._carry_codes)
        try:
            self.stash.run_plugin_task(SUBTITLE_SYNC_ID, SUBTITLE_SYNC_TASK, {"mode": "carry", "codes": codes})
            log.info(f"queued subtitle-sync's carry for {codes}")
        except Exception as err:
            log.warning(f"could not queue subtitle-sync's carry for {codes} ({err}); run it by hand with codes "
                        f"{codes}, or tick 'Leave subtitles to me' if subtitle-sync is not installed")

    def copy_metadata(self, source: dict, new_scene: dict) -> Optional[dict]:
        """A source without an NFO (a PikPak download, scraped in Stash)
        leaves nfoSceneParser nothing to fill the new scene from, so give
        the new scene the source scene's metadata instead: the title with
        the marker, code, date, details, director, rating, URLs, studio,
        performers, groups, the source's tags (not the plugin's own) plus
        the extra genres as tags, and the cover if the source has a real
        one. Only fields the new scene has empty are filled; tags, performers
        and the cover are added to. Returns the updated scene."""
        src = self.stash.find_scene(source["id"], fragment=METADATA_FRAGMENT)
        dst = self.stash.find_scene(new_scene["id"], fragment=METADATA_FRAGMENT)
        if not src or not dst:
            return None
        update: Dict[str, Any] = {}
        stem = os.path.splitext(os.path.basename(scene_primary_path(dst) or ""))[0]
        if src.get("title") and (not dst.get("title") or dst["title"] == stem):
            update["title"] = core.insert_marker(src["title"], self.cfg.marker)
        for key in ("code", "date", "details", "director", "rating100"):
            if src.get(key) and not dst.get(key):
                update[key] = src[key]
        if src.get("urls") and not dst.get("urls"):
            update["urls"] = src["urls"]
        if src.get("studio") and not dst.get("studio"):
            update["studio_id"] = src["studio"]["id"]
        if src.get("groups") and not dst.get("groups"):
            update["groups"] = [{"group_id": g["group"]["id"], "scene_index": g.get("scene_index")}
                                for g in src["groups"]]
        performers = [p["id"] for p in dst.get("performers") or []]
        added = [p["id"] for p in src.get("performers") or [] if p["id"] not in performers]
        if added:
            update["performer_ids"] = performers + added
        own = (core.TAG_PREFIX.lower(), self.cfg.restored_tag.lower())
        tags = [t["id"] for t in dst.get("tags") or []]
        wanted = [t["id"] for t in src.get("tags") or []
                  if not t["name"].lower().startswith(own) and not core.is_version_tag(t["name"])]
        wanted += [self.tags.ensure(g) for g in self.cfg.genres]
        new_tags = [t for t in dict.fromkeys(wanted) if t and t not in tags]
        if new_tags:
            update["tag_ids"] = tags + new_tags
        cover = self.real_cover(src)
        if cover:
            update["cover_image"] = cover
        label = scene_label(dst)
        fields = ", ".join(k.replace("_ids", "s").replace("_id", "").replace("_image", "") for k in update) or "nothing"
        if self.cfg.dry_run:
            log.info(f"[dry-run] {label}: no NFO beside the source; would copy from scene {src['id']}: {fields}")
            return None
        if not update:
            return None
        self.stash.update_scene({"id": dst["id"], **update})
        log.info(f"{label}: no NFO beside the source; copied from scene {src['id']}: {fields}")
        return self.stash.find_scene(dst["id"], fragment=SCENE_FRAGMENT)

    def real_cover(self, scene: dict) -> Optional[str]:
        """The scene's cover as a data URL, or None when it has none (Stash
        then serves its SVG placeholder)."""
        url = (scene.get("paths") or {}).get("screenshot")
        if not url:
            return None
        try:
            resp = self.stash.s.get(url, timeout=30)
        except Exception as err:
            log.warning(f"  could not fetch scene {scene['id']}'s cover: {err}")
            return None
        kind = resp.headers.get("Content-Type", "").split(";")[0].strip()
        if resp.status_code != 200 or kind not in ("image/jpeg", "image/png", "image/webp"):
            return None
        return f"data:{kind};base64," + base64.b64encode(resp.content).decode()

    def ack(self, job: dict, new_scene_id: Optional[str] = None) -> None:
        if self.cfg.dry_run:
            return
        try:
            self.bridge_for(job).ack(job["id"], new_scene_id)
        except BridgeError as err:
            log.warning(f"{self.job_ref(job)}: could not acknowledge on the bridge: {err}")

    # -- restored sources --------------------------------------------------

    def tag_restored(self) -> None:
        """Walk the target root and put the Restored tag on the source scene
        of every restoration found there, however it was made (the plugin,
        an earlier run of Jasna by hand). The source scene is the one whose
        file has the stem the output name was built from, outside the
        target root."""
        root = self.cfg.target_root
        if not root or not os.path.isdir(root):
            raise SystemExit(f"Target root {root or '(unset)'} is not a folder on the Stash server.")
        self.ensure_tag_tree()
        outputs = []
        preset_names = [p.name for p in self.cfg.presets]
        for dirpath, _dirs, files in os.walk(root):
            for name in sorted(files):
                parsed = core.parse_output_name(name, preset_names)
                if parsed:
                    outputs.append((os.path.join(dirpath, name), *parsed))
        log.info(f"{len(outputs)} restored file(s) under {root}")
        # The file name holds the preset's slug; a slug no configured preset
        # has (renamed, deleted, or not made by this plugin) gets the bare
        # Restored / Output tags.
        by_slug = {core.preset_slug(p.name).lower(): p.name for p in self.cfg.presets}
        c = {"tagged": 0, "already": 0, "missing": 0, "ambiguous": 0, "outputs": 0}
        for i, (video, stem, slug) in enumerate(outputs):
            log.progress(i / max(1, len(outputs)))
            short = os.path.relpath(video, root)
            preset = by_slug.get(slug.lower(), "")
            if not preset:
                log.info(f"{short}: no configured preset writes {slug!r}; tagged without a preset")
            output_scene = self.find_scene_by_path(video)
            if output_scene and self.add_preset_tag(output_scene, "output", preset, short):
                c["outputs"] += 1
            sources = self.find_sources_by_stem(stem)
            if not sources:
                log.warning(f"{short}: no scene outside the target root has a file named {stem}.*")
                c["missing"] += 1
                continue
            if len(sources) > 1:
                ids = ", ".join(f"{s['id']} ({scene_primary_path(s)})" for s in sources)
                log.warning(f"{short}: {len(sources)} scenes have a file named {stem}.*; tag one by hand: {ids}")
                c["ambiguous"] += 1
                continue
            if self.add_preset_tag(sources[0], "restored", preset, short):
                c["tagged"] += 1
            else:
                c["already"] += 1
        log.progress(1.0)
        log.info(f"Tag restored sources done: {c['tagged']} tagged, {c['already']} already tagged, "
                 f"{c['outputs']} output scene(s) tagged, "
                 f"{c['missing']} source(s) not in Stash, {c['ambiguous']} ambiguous"
                 + (" [dry run]" if self.cfg.dry_run else ""))

    def tag_versions(self) -> None:
        """Walk the target root and add "Jasna <version>" to the scene of
        every restored file with a command sidecar beside it, the version
        read from the sidecar's "Jasna version" line."""
        root = self.cfg.target_root
        if not root or not os.path.isdir(root):
            raise SystemExit(f"Target root {root or '(unset)'} is not a folder on the Stash server.")
        suffix = core.COMMAND_SIDECAR_SUFFIX
        found = []   # (video, version or None)
        no_sidecar = []
        for dirpath, _dirs, files in os.walk(root):
            names = set(files)
            for name in sorted(files):
                if not core.is_video(name):
                    continue
                stem = os.path.splitext(name)[0]
                video = os.path.join(dirpath, name)
                if stem + suffix not in names:
                    no_sidecar.append(video)
                    continue
                with open(os.path.join(dirpath, stem + suffix), encoding="utf-8", errors="replace") as fh:
                    found.append((video, core.sidecar_jasna_version(fh.read())))
        log.info(f"{len(found)} restored file(s) with a command sidecar under {root}")
        scenes = self.stash_files_under(root)
        c = {"tagged": 0, "already": 0, "unknown": 0, "not_in_stash": 0}
        by_version: Dict[str, int] = {}
        for i, (video, version) in enumerate(found):
            log.progress(i / max(1, len(found)))
            short = os.path.relpath(video, root)
            if not version:
                log.warning(f"{short}: its sidecar names no Jasna version; left alone")
                c["unknown"] += 1
                continue
            by_version[version] = by_version.get(version, 0) + 1
            hit = scenes.get(video)
            if not hit:
                log.warning(f"{short}: no Stash scene has this file (not scanned yet?)")
                c["not_in_stash"] += 1
                continue
            if self.add_version_tag(hit[1], version, short):
                c["tagged"] += 1
            else:
                c["already"] += 1
        log.progress(1.0)
        for video in no_sidecar:
            log.info(f"{os.path.relpath(video, root)}: no command sidecar beside it; version unknown, left alone")
        versions = ", ".join(f"{v}: {n}" for v, n in sorted(by_version.items(), key=lambda kv: core.version_key(kv[0])))
        log.info(f"Tag Jasna versions done: {c['tagged']} tagged, {c['already']} already tagged, "
                 f"{c['not_in_stash']} not in Stash, {c['unknown']} sidecar(s) without a version, "
                 f"{len(no_sidecar)} video(s) without a sidecar; by version: {versions or 'none'}"
                 + (" [dry run]" if self.cfg.dry_run else ""))

    def find_sources_by_stem(self, stem: str) -> List[dict]:
        root = self.cfg.target_root.rstrip("/") + "/"
        found = self.stash.find_scenes(
            f={"path": {"value": stem + ".", "modifier": "INCLUDES"}}, fragment=SCENE_FRAGMENT) or []
        out = []
        for scene in found:
            for f in scene.get("files") or []:
                path = f.get("path") or ""
                if not path.startswith(root) and os.path.splitext(os.path.basename(path))[0] == stem:
                    out.append(scene)
                    break
        return out

    # -- archive -----------------------------------------------------------

    def archive(self) -> None:
        """Move the folder of every restored source scene into the archive
        root. Run by hand from Settings > Tasks; with archiveOnRestore, Sync
        does the same for the scenes it has just marked restored."""
        if not self.cfg.archive_root and not self.cfg.cloud_archive:
            raise SystemExit("Neither Archive root nor Cloud archive is set (Settings > Plugins > Jasna Batch).")
        self.ensure_tag_tree()
        parent = self.tags.get(self.cfg.restored_tag)
        scenes = []
        if parent:
            scenes = self.stash.find_scenes(
                f={"tags": {"value": [parent], "modifier": "INCLUDES", "depth": -1}}, fragment=SCENE_FRAGMENT) or []
        log.info(f"{len(scenes)} scene(s) tagged {self.cfg.restored_tag!r} (sub-tags included)")
        self.archive_scenes(scenes)

    def archive_scenes(self, scenes: List[dict], progress: bool = True) -> None:
        """Archive the folders these scenes' files are in, each once every
        video in it is restored and none has a job queued or running."""
        folders = sorted({os.path.dirname(p) for p in map(scene_primary_path, scenes) if p})
        active = self.active_sources()
        if active is None:
            down = "; ".join(f"{n}: {e}" for n, e in self._node_errors.items())
            log.warning(f"Archive: nothing moved, a bridge node cannot say which jobs are queued ({down})")
            return
        parent = self.tags.get(self.cfg.restored_tag)
        restored = {parent, *self.tags.children(parent)} if parent else set()
        c = {"moved": 0, "waiting": 0, "already": 0, "skipped": 0, "errors": 0}
        for i, folder in enumerate(folders):
            if progress:
                log.progress(i / max(1, len(folders)))
            try:
                c[self.archive_folder(folder, restored, active)] += 1
            except Exception as err:  # keep going through the list
                log.error(f"{folder}: not archived: {err}")
                c["errors"] += 1
        if progress:
            log.progress(1.0)
        self.counts["errors"] += c["errors"]
        where = " and ".join(filter(None, [self.cfg.archive_root] + [d for _, d in self.cfg.cloud_archive]))
        log.info(f"Archive done: {c['moved']} folder(s) moved to {where}, {c['waiting']} waiting "
                 f"for other videos or jobs, {c['already']} already archived, {c['skipped']} not movable, "
                 f"{c['errors']} error(s)" + (" [dry run]" if self.cfg.dry_run else ""))

    def archive_folder(self, folder: str, restored: set, active: List[str]) -> str:
        """Move one source folder, whole, to its place in the archive. The
        counter it counts towards: moved, waiting, already, skipped, errors.
        A folder under a Cloud archive source moves inside the cloud instead."""
        name = os.path.basename(folder)
        cloud_dest, cloud_why = core.cloud_destination(folder, self.cfg.cloud_archive)
        if cloud_dest:
            return self.archive_cloud_folder(folder, cloud_dest, restored, active)
        if cloud_why:
            if cloud_why.startswith("already"):
                return "already"
            log.info(f"{folder}: not archived: {cloud_why}")
            return "skipped"
        if not self.cfg.archive_root:
            log.info(f"{folder}: not archived: no Archive root, and no Cloud archive entry covers it")
            return "skipped"
        dest, why = core.archive_destination(folder, self.library_paths(), self.cfg.archive_root,
                                             self.cfg.target_root)
        if dest is None:
            if core.is_under(folder, self.cfg.archive_root) or core.is_under(folder, self.cfg.target_root):
                return "already"
            log.info(f"{folder}: not archived: {why}")
            return "skipped"
        if not os.path.isdir(folder):
            log.warning(f"{folder}: not archived: the folder is not there (is the share mounted?)")
            return "skipped"
        if not os.access(folder, os.W_OK):
            # A cloud mount (PikPak at /mnt/pikpak is mounted read-only): the
            # source stays where it lives.
            log.info(f"{folder}: not archived: the folder is read-only")
            return "skipped"
        # Every video in the folder has to be a restored scene's file: a part
        # not restored yet keeps the whole folder where it is.
        files = self.stash_files_under(folder)
        waiting = []
        for dirpath, _dirs, names in os.walk(folder):
            for video in filter(core.is_video, sorted(names)):
                path = os.path.join(dirpath, video)
                rel = os.path.relpath(path, folder)
                if path not in files:
                    waiting.append(f"{rel} (not a scene in Stash)")
                elif not restored & {t["id"] for t in files[path][1].get("tags") or []}:
                    waiting.append(f"{rel} (scene {files[path][1]['id']}, not restored)")
        if waiting:
            log.info(f"{name}: not archived yet, waiting for {', '.join(waiting)}")
            return "waiting"
        busy = [os.path.basename(s) for s in active if s and core.is_under(s, folder)]
        if busy:
            log.info(f"{name}: not archived yet, {', '.join(busy)} has a job queued or running")
            return "waiting"
        moves, taken = core.plan_archive(folder, dest)
        if taken:
            log.error(f"{name}: not archived: {dest} already has {', '.join(taken[:5])}"
                      + (f" and {len(taken) - 5} more" if len(taken) > 5 else "") + " (nothing is overwritten)")
            return "errors"
        videos = sum(1 for src, _ in moves if src in files)
        if self.cfg.dry_run:
            log.info(f"[dry-run] {name}: would move to {dest} ({videos} video(s) through Stash, "
                     f"{len(moves) - videos} other file(s))")
            return "moved"
        try:
            self.move_folder(folder, dest, moves, files)
        except Exception as err:
            core.remove_empty_dirs(dest)   # only folders this left empty
            log.error(f"{name}: archiving stopped: {err}. What moved is in {dest}, the rest in {folder}; "
                      f"fix the cause and run 'Archive restored sources' to finish.")
            return "errors"
        log.info(f"{name}: archived to {dest} ({videos} video(s), {len(moves) - videos} other file(s))")
        return "moved"

    def rclone(self) -> Rclone:
        if self._rclone is None:
            if not self.cfg.rclone_mount:
                raise RcloneError("Rclone mount is not set")
            self._rclone = Rclone(self.cfg.rclone_url, self.cfg.rclone_mount[1], self.cfg.rclone_creds)
        return self._rclone

    def archive_cloud_folder(self, folder: str, dest: str, restored: set, active: List[str]) -> str:
        """Move a restored source folder on a cloud mount (PikPak) to `dest`
        on the same cloud, with server-side moves over the mount's rclone RC,
        so nothing is downloaded. Stash cannot move a file on the read-only
        mount, so the scene follows by a scan of `dest`: Stash finds the file
        it knows under a new path (same fingerprint, old path gone) and
        updates the path, keeping the scene's id, history and tags."""
        name = os.path.basename(folder)
        if not any(core.is_under(dest, lib) for lib in self.library_paths()):
            log.error(f"{name}: not archived: {dest} is not under a Stash library path, so the scene would "
                      f"lose its file (add it as a library, or pick a destination inside one)")
            return "errors"
        mount = self.cfg.rclone_mount[0]
        try:
            rc = self.rclone()
            src_rel, dst_rel = core.remote_path(folder, mount), core.remote_path(dest, mount)
            names = rc.files(src_rel)
        except (RcloneError, ValueError) as err:
            log.error(f"{name}: not archived: {err}")
            return "errors"
        if names is None:
            log.warning(f"{folder}: not archived: the folder is not on {rc.remote} any more")
            return "skipped"
        files = self.stash_files_under(folder)
        waiting = []
        for rel in filter(core.is_video, names):
            path = os.path.join(folder, rel)
            if path not in files:
                waiting.append(f"{rel} (not a scene in Stash)")
            elif not restored & {t["id"] for t in files[path][1].get("tags") or []}:
                waiting.append(f"{rel} (scene {files[path][1]['id']}, not restored)")
        if waiting:
            log.info(f"{name}: not archived yet, waiting for {', '.join(waiting)}")
            return "waiting"
        busy = [os.path.basename(s) for s in active if s and core.is_under(s, folder)]
        if busy:
            log.info(f"{name}: not archived yet, {', '.join(busy)} has a job queued or running")
            return "waiting"
        try:
            there = set(rc.files(dst_rel) or [])
        except RcloneError as err:
            log.error(f"{name}: not archived: {err}")
            return "errors"
        taken = [rel for rel in names if rel in there]
        if taken:
            log.error(f"{name}: not archived: {dest} already has {', '.join(taken[:5])}"
                      + (f" and {len(taken) - 5} more" if len(taken) > 5 else "") + " (nothing is overwritten)")
            return "errors"
        videos = sum(1 for rel in names if os.path.join(folder, rel) in files)
        if self.cfg.dry_run:
            log.info(f"[dry-run] {name}: would move to {dest} on {rc.remote} ({videos} video(s), "
                     f"{len(names) - videos} other file(s)), then scan it so Stash follows")
            return "moved"
        moved = 0
        failure = None
        try:
            for rel in names:
                rc.movefile(f"{src_rel}/{rel}", f"{dst_rel}/{rel}")
                moved += 1
            rc.rmdirs(src_rel)
        except RcloneError as err:
            failure = err
        if moved:
            # Even after a failure: the files that moved need Stash to follow.
            try:
                rc.refresh(os.path.dirname(src_rel), dst_rel)
                scan_job = self.stash.metadata_scan([dest], dict(NO_GENERATORS))
            except Exception as err:
                log.error(f"{name}: moved {moved} file(s) to {dest}, but could not refresh the mount or queue "
                          f"the scan ({err}); scan {dest} by hand so Stash follows the files")
                return "errors"
        if failure:
            log.error(f"{name}: archiving stopped: {failure}. {moved} of {len(names)} file(s) are in {dest}, "
                      f"the rest in {folder}; fix the cause and run 'Archive restored sources' to finish.")
            return "errors"
        log.info(f"{name}: archived to {dest} on {rc.remote} ({videos} video(s), {len(names) - videos} other "
                 f"file(s)); Stash job {scan_job} scans it so the scene follows")
        return "moved"

    def move_folder(self, folder: str, dest: str, moves: List[Tuple[str, str]],
                    files: Dict[str, Tuple[str, dict]]) -> None:
        """Videos go through Stash's moveFiles, which moves the file and its
        record together, so each scene keeps its id, history and markers.
        The other files (NFO, subtitles, artwork; Stash at most knows them as
        images) are renamed after them, and the emptied folder is removed."""
        by_dir: Dict[str, List[str]] = {}
        for src, dst in moves:
            if src in files:
                by_dir.setdefault(os.path.dirname(dst), []).append(src)
        for dst_dir, sources in sorted(by_dir.items()):
            os.makedirs(dst_dir, exist_ok=True)
            self.stash.call_GQL("mutation MoveFiles($input: MoveFilesInput!) { moveFiles(input: $input) }",
                                {"input": {"ids": [files[s][0] for s in sources], "destination_folder": dst_dir}})
            for src in sources:
                dst = os.path.join(dst_dir, os.path.basename(src))
                if os.path.lexists(src) or not os.path.exists(dst):
                    raise ArchiveError(f"Stash's moveFiles did not move {os.path.basename(src)} to {dst_dir}")
        for src, dst in moves:
            if src not in files:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.move(src, dst)   # a rename on one filesystem
        left = core.remove_empty_dirs(folder)
        if left:
            log.warning(f"  {folder} kept: {', '.join(left[:5])} appeared there during the move")

    def stash_files_under(self, folder: str) -> Dict[str, Tuple[str, dict]]:
        """Path -> (file id, scene) for every scene file under the folder."""
        found = self.stash.find_scenes(
            f={"path": {"value": folder.rstrip("/") + "/", "modifier": "INCLUDES"}}, fragment=SCENE_FRAGMENT) or []
        out: Dict[str, Tuple[str, dict]] = {}
        for scene in found:
            for f in scene.get("files") or []:
                if f.get("path") and core.is_under(f["path"], folder):
                    out[f["path"]] = (f["id"], scene)
        return out

    def active_sources(self) -> Optional[List[str]]:
        """The source file of every queued or running job on every node;
        None when a node cannot be asked."""
        out: List[str] = []
        for bridge in self.bridges:
            jobs = self.node_jobs(bridge)
            if jobs is None:
                return None
            out += [j.get("stash_source") or "" for j in jobs]
        return out

    def library_paths(self) -> List[str]:
        if self._libraries is None:
            stashes = (self.stash.get_configuration("general { stashes { path } }") or {}) \
                .get("general", {}).get("stashes", [])
            self._libraries = [s["path"] for s in stashes if s.get("path")]
        return self._libraries

    # -- ingestion ---------------------------------------------------------

    def plan_for(self, job: dict) -> core.OutputPlan:
        source, video = job["stash_source"], job["stash_output"]
        return core.OutputPlan(source, os.path.dirname(source), os.path.splitext(os.path.basename(source))[0],
                               os.path.dirname(video), os.path.splitext(os.path.basename(video))[0], video)

    def describe_ingest(self, job: dict) -> None:
        plan = self.plan_for(job)
        scene = self.stash.find_scene(job["scene_id"], fragment=SCENE_FRAGMENT) or {}
        side = self.sidecar_plan(job, scene)
        log.info(f"[dry-run] job {job['id']}: would ingest {plan.video}")
        for s, d in side.renames + side.copies + side.trees:
            log.info(f"[dry-run]   {os.path.basename(s)} -> {os.path.relpath(d, plan.dest_dir)}")
        if side.nfo:
            log.info(f"[dry-run]   {os.path.basename(side.nfo[0])} -> {os.path.basename(side.nfo[1])} (edited)")
        for name, why in side.skipped:
            log.info(f"[dry-run]   skip {name}: {why}")

    def ingest(self, job: dict, scene: dict) -> Optional[str]:
        plan = self.plan_for(job)
        if not os.path.isfile(plan.video):
            raise IngestError(f"restored file not found at {plan.video} (is the share mounted on the Stash host?)")
        if not os.path.isdir(plan.source_dir):
            raise IngestError(f"source folder is gone: {plan.source_dir}")
        side = self.sidecar_plan(job, scene)
        copied = 0
        for src, dst in side.renames + side.copies:
            if _same_size(src, dst):
                continue
            shutil.copy2(src, dst)
            copied += 1
        for src, dst in side.trees:
            shutil.copytree(src, dst, dirs_exist_ok=True)
            copied += 1
        for name, why in side.skipped:
            log.debug(f"  skipped {name}: {why}")
        nfo_written = False
        if side.nfo:
            nfo_src, nfo_dst = side.nfo
            try:
                with open(nfo_src, "r", encoding="utf-8-sig") as fh:
                    original = fh.read()
                result = core.edit_nfo(original, self.cfg.marker, self.cfg.genres, self.cfg.clean_html)
            except (OSError, core.ET.ParseError) as err:
                log.warning(f"  {os.path.basename(nfo_src)}: cannot edit ({err}); copied unchanged")
                shutil.copy2(nfo_src, nfo_dst)
            else:
                with open(nfo_dst, "w", encoding="utf-8") as fh:
                    fh.write(result.text)
                log.info(f"  wrote {os.path.basename(nfo_dst)}: title {result.title_after!r}, genres added "
                         f"{result.genres_added}" + (" (fixed bare '&')" if result.fixed_ampersands else ""))
            nfo_written = True
        else:
            log.warning(f"  no {plan.source_stem}.nfo beside the source; nfoSceneParser will have nothing to "
                        f"fill the new scene from")
        info_path = os.path.join(plan.dest_dir, plan.new_stem + core.COMMAND_SIDECAR_SUFFIX)
        with open(info_path, "w", encoding="utf-8") as fh:
            fh.write(core.command_sidecar(job, self.cfg.preset(job["preset"]), PLUGIN_VERSION))
        log.info(f"{scene_label(scene)}: prepared {plan.dest_dir} ({copied} sidecar(s) copied, "
                 f"{'NFO edited' if nfo_written else 'no NFO'})")
        if self.cfg.stop_after == "prepare":
            log.info("  stopAfter = prepare: not scanning")
            return None
        # Scan just the new folder. The NFO is complete by now, so the
        # nfoSceneParser hooked on Scene.Create.Post fills the scene as the
        # scan creates it. Stash runs its jobs one at a time and this task
        # IS a Stash job, so the scan cannot be waited for from here (that
        # deadlocked until the timeout, seen 2026-10-23): queue the scan,
        # then queue another Sync behind it to find the scene and finish.
        new_scene = self.find_scene_by_path(plan.video)
        if new_scene is not None:
            log.info(f"  scene {new_scene['id']} {new_scene.get('title')!r}")
            return new_scene["id"]
        if self.cfg.after_scan and self.cfg.job_id == job["id"]:
            raise IngestError(f"Stash did not create a scene for {plan.video} after the scan (is "
                              f"{self.cfg.target_root} one of the library paths, and is .mp4 not excluded?)")
        try:
            flags = self.scan_flags()
            scan_job = self.stash.metadata_scan([plan.dest_dir], flags)
            self.stash.run_plugin_task(PLUGIN_ID, "Sync jobs", {"job_id": job["id"], "event": "scanned",
                                                                 "after_scan": 1})
        except Exception as err:
            raise IngestError(f"could not queue the scan of {plan.dest_dir}: {err}")
        on = sorted(k.replace("scanGenerate", "").lower() for k, v in flags.items() if v is True)
        log.info(f"  scan queued (Stash job {scan_job}, generating {', '.join(on) or 'nothing'}); "
                 f"the Sync behind it marks the scene Done")
        return PENDING_SCAN

    def scan_flags(self) -> dict:
        """Stash's own scan defaults with the scanGenerate setting's
        generators forced on. The library passes the defaults when given no
        flags, but those leave sprites off on a stock Stash, and a restored
        film without a scrubber is the first thing one notices."""
        flags = {}
        try:
            flags = dict((self.stash.get_configuration_defaults("scan { ...ScanMetadataOptions }") or {}).get("scan") or {})
        except Exception as err:
            log.warning(f"  could not read Stash's scan defaults ({err}); scanning with the plugin's generators only")
        for name in self.cfg.scan_generate:
            flags[SCAN_GENERATORS[name]] = True
        return flags

    def find_scene_by_path(self, path: str) -> Optional[dict]:
        found = self.stash.find_scenes(
            f={"path": {"value": os.path.basename(path), "modifier": "INCLUDES"}}, fragment=SCENE_FRAGMENT) or []
        for scene in found:
            if any(f.get("path") == path for f in scene.get("files") or []):
                return scene
        return None

    # -- check -------------------------------------------------------------

    # -- refresh -----------------------------------------------------------

    def stale_jobs(self, bridge: Bridge) -> List[Tuple[dict, Optional[core.Preset]]]:
        """This node's queued jobs whose flags are not their preset's flags
        now (a job keeps the flags it was queued with), with that preset;
        None for a preset no longer configured. In queue order."""
        out = []
        for job in self.node_jobs(bridge) or []:
            if job.get("state") != "queued":
                continue
            preset = self.cfg.preset(job.get("preset") or "")
            if preset is None or list(job.get("flags") or []) != preset.flags:
                out.append((job, preset))
        return out

    def refresh(self) -> None:
        """Queue every stale queued job again with its preset's current
        flags, in the same place in its node's queue. The bridge cannot
        edit a job, so: cancel it, submit the same file, preset and output,
        and move the new job before the one that followed the old."""
        found = 0
        for bridge in self.bridges:
            jobs = self.node_jobs(bridge)
            if jobs is None:
                log.warning(f"{bridge.name}: {self._node_errors.get(bridge.name)}; its jobs are skipped this run")
                continue
            order = [j["id"] for j in jobs if j.get("state") == "queued"]
            # Last first, so the job each one goes before is already the new one.
            for job, preset in reversed(self.stale_jobs(bridge)):
                found += 1
                ref = f"{self.job_ref({**job, 'node': bridge.name})} ({os.path.basename(job.get('stash_source') or '')})"
                if preset is None:
                    log.warning(f"{ref}: preset {job.get('preset')!r} is no longer configured; left as it is")
                    continue
                old, new = " ".join(job.get("flags") or []), " ".join(preset.flags)
                at = order.index(job["id"])
                after = order[at + 1] if at + 1 < len(order) else None
                if self.cfg.dry_run:
                    log.info(f"[dry-run] {ref}: would requeue at position {at + 1} with {new} (was {old})")
                    continue
                self.requeue(bridge, job, preset, ref, after, order, at)
        log.info(f"Refresh done: {found} stale queued job(s), {self.counts['queued']} requeued, "
                 f"{self.counts['errors']} error(s)" + (" [dry run]" if self.cfg.dry_run else ""))

    def requeue(self, bridge: Bridge, job: dict, preset: core.Preset, ref: str, after: Optional[str],
                order: List[str], at: int) -> None:
        try:
            if bridge.job(job["id"]).get("state") != "queued":
                log.info(f"{ref}: no longer queued; left as it is")
                return
            bridge.cancel(job["id"])
        except BridgeError as err:
            log.error(f"{ref}: could not cancel: {err}")
            self.counts["errors"] += 1
            return
        scene = self.stash.find_scene(job["scene_id"], fragment=SCENE_FRAGMENT)
        try:
            result = bridge.submit(job["scene_id"], job["stash_source"], job["stash_output"], preset,
                                   job.get("audio") or "")
        except BridgeError as err:
            log.error(f"{ref}: cancelled, but the bridge refused it again: {err}; tag the scene "
                      f"{preset.tag!r} to queue it once the cause is fixed")
            self.counts["errors"] += 1
            if scene:
                self.set_status(scene, "failed", note=str(err)[:80])
            return
        new_id = result["job"]["id"]
        order[at] = new_id
        if after:
            try:
                bridge.move(new_id, before=after)
            except BridgeError as err:
                log.warning(f"{ref}: requeued as job {new_id} at the end of the queue; could not move it back "
                            f"to position {at + 1}: {err}")
        log.info(f"{ref}: requeued as job {new_id} with preset {preset.name!r}'s current flags")
        self.counts["queued"] += 1
        if scene:
            self.set_status(scene, "queued", note=f"job {new_id}")

    # ----- preset builder (jasna-batch-ui.js, through runPluginOperation) -----
    def builder_options(self) -> dict:
        """Jasna's options for the preset builder's form, from the first
        node that answers GET /options (bridge 0.8.0+). The nodes may run
        different Jasna versions; the form shows one node's options."""
        errors = []
        for node in self.cfg.nodes:
            bridge = Bridge(node, self.cfg.bridge_token)
            try:
                found = bridge.call("GET", "/options", timeout=150)
            except BridgeError as err:
                hint = " (the bridge needs 0.8.0 or later)" if err.status == 404 else ""
                errors.append(f"{node.name or node.url}: {err}{hint}")
                continue
            groups = found.get("groups") or []
            known = set()
            for g in groups:
                for o in g.get("options") or []:
                    known.add(o["flag"])
                    known.update(o.get("aliases") or [])
                    if o.get("kind") == "bool":
                        known.add("--no-" + o["flag"][2:])
            return {"node": node.name or node.url, "version": found.get("version") or "",
                    "groups": core.builder_options(groups), "known": sorted(known),
                    "denied": sorted(core.FLAG_DENYLIST), "errors": errors}
        return {"node": "", "version": "", "groups": [], "known": [], "denied": sorted(core.FLAG_DENYLIST),
                "errors": errors or ["no bridge configured"]}

    def check_presets(self, text: Optional[str]) -> dict:
        """The preset builder's draft, read the way every task reads the
        setting: the presets as parsed, and every problem that would make a
        task skip one. Without a draft (text None): the live setting, as this
        run's Config read it, which jav-scout's Jasna tab lists (0.21.1).
        Each preset also says what the tab needs to know about it, so the tab
        never parses flags itself: its trigger tag, whether it upscales first
        or uses the auto LUT, a fixed --lut, and the nodes that take it."""
        if text is None:
            presets, problems = list(self.cfg.presets), list(self.cfg.preset_problems)
        else:
            presets, problems = core.parse_presets(text)
        out = []
        for p in presets:
            fixed = next((f.split("=", 1)[1] if "=" in f else (p.flags[i + 1] if i + 1 < len(p.flags) else "")
                          for i, f in enumerate(p.flags) if f == "--lut" or f.startswith("--lut=")), None)
            if p.auto_lut and fixed is not None:
                problems.append(f"{p.name!r}: has both {core.AUTO_LUT_FLAG} and --lut; use one")
            takers = [n.name for n in self.cfg.nodes if n.accepts(p.name)]
            if not takers:
                problems.append(f"{p.name!r}: no bridge node takes it (their only= lists leave it out)")
            out.append({"name": p.name, "flags": p.flags, "comment": p.comment, "tag": p.tag,
                        "upscale": p.upscale, "auto_lut": p.auto_lut, "lut": fixed, "nodes": takers})
        return {"presets": out, "problems": problems, "text": core.presets_text(presets),
                "upscale_max_height": core.UPSCALE_MAX_HEIGHT}

    def check(self) -> None:
        cfg, raw = self.cfg, self.cfg.raw
        problems: List[str] = []

        def src(key: str) -> str:
            return "setting" if raw.get(key) not in (None, "", False) else "default"

        def line(label: str, value: Any, key: Optional[str] = None, note: str = "") -> None:
            origin = f" [{src(key)}]" if key else ""
            log.info(f"  {label:<26} {value}{origin}" + (f"  -- {note}" if note else ""))

        log.info(f"=== {PLUGIN_ID} v{PLUGIN_VERSION} settings check ===")
        unknown = sorted(k for k in raw if k not in KNOWN_SETTINGS)
        if unknown:
            problems.append(f"unknown setting key(s) stored for this plugin: {unknown}")

        log.info("Bridge nodes" if self.multi else "Bridge")
        line("Bridge token", "set" if cfg.bridge_token else "none", "bridgeToken")
        line("Queue page", cfg.queue_page_url or "<stash-origin>/jasna/queue", "queuePageUrl",
             "linked under this setting on Settings > Plugins" + (", one link per node" if self.multi else ""))
        for problem in cfg.node_problems:
            line("node problem", problem)
            problems.append(f"bridge node: {problem}")
        # Per node: health, the batch queue, the bridge's own environment
        # checks, and which presets it takes.
        node_info: Dict[str, dict] = {}
        for bridge in self.bridges:
            prefix = f"{bridge.name}: " if self.multi else ""
            line(f"{prefix}Bridge URL", bridge.node.describe(), "bridgeUrl")
            try:
                health = bridge.health()
                line(f"{prefix}Bridge", f"v{health.get('version')} up {health.get('uptime_seconds')}s")
                batch = health.get("batch") or {}
                if not batch.get("enabled"):
                    problems.append(f"{prefix}the bridge has batch.enabled = false (bridge.toml); jobs cannot be queued")
                    continue
                line(f"{prefix}Batch queue", f"{batch.get('queued')} queued, running: "
                     f"{(batch.get('running') or {}).get('id') or 'none'}, "
                     f"{batch.get('unacknowledged')} unacknowledged"
                     + (", PAUSED (new jobs go to another node)" if batch.get("paused") else ""))
                check = bridge.call("GET", "/batch/check", timeout=180)
                node_info[bridge.name] = check
                for c in check.get("checks", []):
                    line(("ok  " if c["ok"] else "FAIL") + " " + prefix + c["label"], c.get("detail", ""))
                    if not c["ok"]:
                        problems.append(f"{prefix}bridge check failed: {c['label']} - {c.get('detail', '')}")
            except BridgeError as err:
                line(f"{prefix}Bridge", f"UNREACHABLE: {err}")
                problems.append(f"{prefix}bridge: {err}")
            stale = self.stale_jobs(bridge)
            for job, preset in stale:
                line(f"{prefix}Stale job", f"{job.get('id')} {os.path.basename(job.get('stash_source') or '')} "
                     f"({job.get('preset')})", None,
                     "preset no longer configured" if preset is None else "queued with flags its preset no longer has")
            if stale:
                problems.append(f"{prefix}{len(stale)} queued job(s) carry flags their preset no longer has; "
                                f"run 'Refresh queued jobs'")
            if self.multi:
                takes = [p.name for p in cfg.presets if bridge.node.accepts(p.name)]
                line(f"{prefix}Takes presets", ", ".join(takes) or "NONE of the configured ones")
                if cfg.presets and not takes:
                    problems.append(f"{prefix}only= names no configured preset ({', '.join(bridge.node.only)})")

        log.info("Presets")
        if not cfg.presets:
            problems.append("no presets configured")
        for p in cfg.presets:
            line(p.tag, " ".join(p.flags), "presets", p.comment)
            if self.multi and not any(b.node.accepts(p.name) for b in self.bridges):
                problems.append(f"preset {p.name!r}: no bridge node takes it (every node's only= excludes it)")
            if p.wrapper_flags and not any(b.node.accepts(p.name) and self.node_batch(b).get("wrapper")
                                           for b in self.bridges):
                problems.append(f"preset {p.name!r}: uses {' '.join(p.wrapper_flags)} but no bridge node that takes "
                                f"it has batch.wrapper set to jasna_batch_upscale.py")
            if p.auto_lut and any(f == "--lut" or f.startswith("--lut=") for f in p.flags):
                problems.append(f"preset {p.name!r}: has both {core.AUTO_LUT_FLAG} and --lut; use one")
        for problem in cfg.preset_problems:
            line("preset problem", problem)
            problems.append(f"preset: {problem}")
        for bridge in self.bridges:
            models = node_info.get(bridge.name, {}).get("models")
            if models is None:
                continue
            prefix = f"{bridge.name}: " if self.multi else ""
            for p in cfg.presets:
                if (bridge.node.accepts(p.name) and any(f.startswith("ltx") for f in p.flags)
                        and "ltx-restore" not in models):
                    problems.append(f"{prefix}preset {p.name!r} uses an LTX model but the bridge host has no ltx-restore "
                                    f"in model_weights (Jasna would stop at its download prompt)"
                                    + ("; keep it off that node with only=" if self.multi else ""))

        log.info("Output")
        if not cfg.target_root:
            line("Target root", "NOT SET", "targetRoot")
            problems.append("Target root is not set")
        else:
            ok = os.path.isdir(cfg.target_root) and os.access(cfg.target_root, os.W_OK)
            line("Target root", cfg.target_root, "targetRoot", "writable" if ok else "NOT a writable directory on the Stash host")
            if not ok:
                problems.append(f"target root {cfg.target_root} is not a writable directory on the Stash host")
            for bridge in self.bridges:
                roots = node_info.get(bridge.name, {}).get("output_roots") or []
                if roots and not any(cfg.target_root.startswith(r) for r in roots):
                    problems.append(f"{bridge.name + ': ' if self.multi else ''}the bridge only accepts outputs "
                                    f"under {roots}; target root is {cfg.target_root}")
            try:
                paths = [p["path"] for p in (self.stash.get_configuration(
                    "general { stashes { path excludeVideo } }") or {}).get("general", {}).get("stashes", [])]
                covered = [p for p in paths if cfg.target_root.startswith(p.rstrip("/"))]
                line("Library path", covered[0] if covered else "NONE covers the target root", None,
                     "" if covered else "add it under Settings > Library, or the scan finds nothing")
                if not covered:
                    problems.append("no Stash library path covers the target root")
            except Exception as err:
                line("Library path", f"could not read ({err})")
        line("Title marker", cfg.marker, "titleMarker", f"folder and <title>: 'A - B' -> 'A - {cfg.marker} B'")
        line("Restored tag", cfg.restored_tag, "restoredTag",
             f"'{self.preset_tag_name('restored', '<preset>')}' added to the source scene on success, never removed")
        line("Extra genres", ", ".join(cfg.genres), "extraGenres")
        line("Clean HTML in NFO", cfg.clean_html, "cleanHtml")
        line("Ignore patterns", ", ".join(cfg.ignore_patterns), "ignorePatterns")
        line("Audio codec", cfg.audio_codec or "copy (as Jasna wrote it)", "audioCodec",
             "non-matching audio is re-encoded by the bridge after Jasna" if cfg.audio_codec else "")
        try:
            on = sorted(k.replace("scanGenerate", "").lower() for k, v in self.scan_flags().items() if v is True)
            line("Scan generates", ", ".join(on) or "nothing", "scanGenerate",
                 f"Stash's scan defaults + forced on: {', '.join(cfg.scan_generate) or 'none'}")
        except Exception as err:
            line("Scan generates", f"could not resolve ({err})", "scanGenerate")
        if cfg.scan_generate_unknown:
            problems.append(f"scanGenerate names not understood: {cfg.scan_generate_unknown}; "
                            f"known: {', '.join(SCAN_GENERATORS)}")
        line("Stop after", cfg.stop_after or "(full chain)", "stopAfter")

        log.info("Archive")
        if not cfg.archive_root:
            line("Archive root", "not set (restored sources stay where they are)", "archiveRoot")
            if cfg.archive_on_restore:
                problems.append("Archive after restore is on, but Archive root is not set")
        else:
            ok = os.path.isdir(cfg.archive_root) and os.access(cfg.archive_root, os.W_OK)
            line("Archive root", cfg.archive_root, "archiveRoot",
                 "writable" if ok else "NOT a writable directory on the Stash host")
            if not ok:
                problems.append(f"archive root {cfg.archive_root} is not a writable directory on the Stash host")
            if cfg.target_root and (core.is_under(cfg.archive_root, cfg.target_root)
                                    or core.is_under(cfg.target_root, cfg.archive_root)):
                problems.append("the archive root and the target root may not be inside one another")
            try:
                covered = [p for p in self.library_paths() if core.is_under(cfg.archive_root, p)]
                line("Archive library", max(covered, key=len) if covered else "NONE covers the archive root", None,
                     "" if covered else "Stash moves files only into a library path")
                if not covered:
                    problems.append("no Stash library path covers the archive root")
            except Exception as err:
                line("Archive library", f"could not read ({err})")
        line("Subtitle sync", "carry queued after each ingestion" if cfg.subtitle_sync else "off",
             "noSubtitleSync", "subtitle-sync re-times a replaced copy's subtitles onto the restoration")
        line("Archive after restore", cfg.archive_on_restore, "archiveOnRestore",
             "Sync moves a source folder once its last video is restored" if cfg.archive_on_restore
             else "only the 'Archive restored sources' task moves folders")
        problems += cfg.cloud_problems
        if not cfg.cloud_archive:
            line("Cloud archive", "not set (restored sources on a read-only mount stay where they are)",
                 "cloudArchive")
        else:
            for from_dir, to_dir in cfg.cloud_archive:   # not src/dst: check() has a src() helper
                covered = [p for p in self.library_paths() if core.is_under(to_dir, p)]
                line("Cloud archive", f"{from_dir} -> {to_dir}", "cloudArchive",
                     f"library {max(covered, key=len)}" if covered else "NO Stash library covers the destination")
                if not covered:
                    problems.append(f"no Stash library path covers {to_dir}: a moved scene would lose its file")
                if not cfg.rclone_mount or not (core.is_under(from_dir, cfg.rclone_mount[0])
                                                and core.is_under(to_dir, cfg.rclone_mount[0])):
                    problems.append(f"{from_dir} -> {to_dir}: both must be under the Rclone mount")
            if cfg.rclone_mount:
                line("Rclone mount", f"{cfg.rclone_mount[0]} = {cfg.rclone_mount[1]}", "rcloneMount")
            try:
                rc = self.rclone()
                rc.call("rc/noopauth")
                line("Rclone RC", cfg.rclone_url, "rcloneUrl", f"logged in ({cfg.rclone_creds})")
            except RcloneError as err:
                line("Rclone RC", cfg.rclone_url, "rcloneUrl", f"FAILED: {err}")
                problems.append(f"the rclone RC at {cfg.rclone_url} does not answer: {err}")

        log.info("Ingestion")
        # The NFO -> Stash step is not this plugin's: it is whatever parser
        # runs on scene creation. Say which one that is, or that none does.
        try:
            plugins = self.stash.call_GQL("{ plugins { id enabled hooks { hooks } } }").get("plugins") or []
            on_create = [p["id"] for p in plugins if p.get("enabled")
                         and any("Scene.Create.Post" in (h.get("hooks") or []) for h in p.get("hooks") or [])]
            nfo_ones = [p for p in on_create if "nfo" in p.lower()]
            if nfo_ones:
                line("NFO parser on scan", ", ".join(nfo_ones), None, "hooked on Scene.Create.Post")
            elif on_create:
                line("NFO parser on scan", "none named *nfo*", None, f"Scene.Create.Post hooks: {on_create}")
                problems.append("no NFO parser plugin is hooked on Scene.Create.Post; the new scene would stay "
                                "unfilled (install/enable nfoSceneParser)")
            else:
                line("NFO parser on scan", "NONE")
                problems.append("no plugin is hooked on Scene.Create.Post; the new scene would stay unfilled "
                                "(install/enable nfoSceneParser)")
        except Exception as err:
            line("NFO parser on scan", f"could not list plugins ({err})")

        log.info("Tags")
        self.ensure_tag_tree()
        if self.tags.created:
            line("Created or renamed", ", ".join(self.tags.created))
        # Restored and Output count their preset sub-tags too.
        names = [(p.tag, 0) for p in cfg.presets] + [(n, 0) for n in STATUS_TAGS.values()]
        for kind in ("restored", "output"):
            names.append((self.preset_tag_name(kind, ""), -1))
            names += [(self.preset_tag_name(kind, p.name), 0) for p in cfg.presets]
        for name, depth in names:
            tag_id = self.tags.get(name)
            if tag_id:
                count = len(self.stash.find_scenes(
                    f={"tags": {"value": [tag_id], "modifier": "INCLUDES", "depth": depth}}, fragment="id") or [])
                line(name, f"{count} scene(s)" + (" with sub-tags" if depth else ""))
        old = [n for n in list(LEGACY_TAGS.values()) + [core.legacy_trigger_tag(p.name) for p in cfg.presets]
               if self.tags.get(n) and self.tags.get(n) not in {self.tags.get(m) for m, _ in names + [(PARENT_TAG, 0)]}]
        if old:
            problems.append(f"tags still under their pre-0.5.0 names next to the new ones: {old}; move their "
                            f"scenes to the new tag and delete them")

        if problems:
            for p in problems:
                log.error(p)
            raise SystemExit(f"{len(problems)} problem(s) found; see above.")
        log.info("All checks passed.")


def _same_size(src: str, dst: str) -> bool:
    try:
        return os.path.getsize(src) == os.path.getsize(dst)
    except OSError:
        return False


def preview_mode(stash: StashInterface, cfg: Config, args: dict, server: dict) -> dict:
    """Before/after frames of a preset's colour change on a scene (jav-scout's
    Jasna tab). args: scene_id, preset, allow_pikpak (1 = the user said yes to
    the cost). Answers {"error": ...} rather than failing, so the caller can
    show why."""
    import jasna_batch_preview as pv
    sid = str(args.get("scene_id") or "").strip()
    preset = cfg.preset(str(args.get("preset") or ""))
    if not sid.isdigit():
        return {"error": "no scene_id"}
    if preset is None:
        return {"error": f"no preset named {args.get('preset')!r} in jasna-batch"}
    scene = stash.find_scene(int(sid), fragment="id files { path fingerprint(type: \"oshash\") }")
    source = scene_primary_path(scene or {})
    if not source:
        return {"error": f"scene {sid} has no file"}
    oshash = next((f.get("fingerprint") for f in scene["files"] if f.get("path") == source), None)
    try:
        import jasna_batch_lut as L
    except ImportError as err:
        return {"error": f"the LUT code can't load in Stash's Python ({err}); it needs numpy"}
    L.log = lambda message: log.info(f"[lut] {message}")
    state_db = os.path.join(server.get("Dir") or "", "plugin-data", "color-cast", "state.sqlite") if server.get("Dir") else ""
    allow = str(args.get("allow_pikpak") or "").strip().lower() in ("1", "true", "yes")
    # 0.28: a PikPak file fetched to the NAS (bridge 0.9.0) is read there,
    # and its measurement and LUT sit beside that copy, where its job reads them
    work, copy = source, None
    if pv.is_pikpak(source):
        work, _, copy = nas_copy(cfg, source)
        work = work or source
    try:
        # jasna_batch_lut logs to stdout, which is this plugin's answer: keep it out
        with contextlib.redirect_stdout(sys.stderr):
            out = pv.preview(L, work, preset, scene_id=sid, oshash=oshash, state_db=state_db, allow_pikpak=allow,
                             adjust=args.get("adjust") or None)
    except (pv.PreviewError, L.LutError, OSError, ValueError) as err:
        return {"error": str(err), "path": source}
    if work != source:
        out["nas_copy"] = work
        out["notes"] = [f"read from its NAS copy ({work}), not PikPak"] + list(out.get("notes") or [])
    elif pv.is_pikpak(source):
        out["fetch"] = copy        # the copy under way, if any (the Jasna tab offers a fetch)
    if "frames" in out:
        log.info(f"scene {sid}: preview of preset {preset.name!r}, {len(out['frames'])} frames ({out['colour']})")
    return out


# ---------------------------------------------------------------------------
# NAS copies of PikPak sources (0.28, bridge 0.9.0 POST/GET /fetches)
# ---------------------------------------------------------------------------

NO_STAGING = "no bridge copies PikPak files to the NAS (it takes bridge 0.9.0 with batch.stage_dir set)"


def staging_bridge(cfg: Config) -> Optional[Bridge]:
    """The node that copies PikPak sources to the NAS: its /batch has staging."""
    for node in cfg.nodes:
        b = Bridge(node, cfg.bridge_token)
        try:
            if (b.batch_info() or {}).get("staging"):
                return b
        except BridgeError:
            continue
    return None


def nas_copies(cfg: Config) -> Tuple[Optional[Bridge], List[dict], str]:
    """(the staging node, every NAS copy it has, why there are none)."""
    b = staging_bridge(cfg)
    if b is None:
        return None, [], NO_STAGING
    try:
        return b, b.call("GET", "/fetches", timeout=15).get("fetches") or [], ""
    except BridgeError as err:
        return b, [], f"{b.name}: {err}"


def nas_copy(cfg: Config, source: str) -> Tuple[Optional[str], str, Optional[dict]]:
    """(path of a complete NAS copy of this PikPak file the plugin can read,
    else None; why not; the bridge's record of the copy, if any)."""
    _, copies, err = nas_copies(cfg)
    c = next((c for c in copies if c.get("stash_source") == source), None)
    if c is None:
        return None, err or "not fetched to the NAS", None
    if c.get("state") != "ready" or not c.get("path"):
        return None, f"its NAS copy is {c.get('state')}" + (f": {c['why']}" if c.get("why") else ""), c
    if not os.path.isfile(c["path"]):
        return None, f"its NAS copy {c['path']} is not visible on the Stash host", c
    return c["path"], "", c


def fetch_mode(stash: StashInterface, cfg: Config, args: dict) -> dict:
    """jav-scout's Fetch to NAS: copy the scene's PikPak file to the NAS now.
    Answers {"fetch": the bridge's record} or {"error"}."""
    import jasna_batch_preview as pv
    sid = str(args.get("scene_id") or "").strip()
    if not sid.isdigit():
        return {"error": "no scene_id"}
    source = scene_primary_path(stash.find_scene(int(sid), fragment="id files { path }") or {})
    if not source:
        return {"error": f"scene {sid} has no file"}
    if not pv.is_pikpak(source):
        return {"error": f"{source} is not on PikPak: it is read where it is"}
    b = staging_bridge(cfg)
    if b is None:
        return {"error": NO_STAGING}
    try:
        out = b.call("POST", "/fetches", {"scene_id": sid, "file_path": source}, timeout=30)
    except BridgeError as err:
        return {"error": f"{b.name}: {err}"}
    f = out.get("fetch") or {}
    log.info(f"scene {sid}: fetch to the NAS {f.get('state')} ({os.path.basename(source)}, "
             f"{(f.get('total') or 0) / 1e9:.2f} GB)")
    return {"fetch": f}


def fetch_state_mode(cfg: Config) -> dict:
    """Every NAS copy of a PikPak file the bridge has or is making, for the
    Jasna tab's cards: {"enabled", "fetches": [...], "error"}."""
    b, copies, err = nas_copies(cfg)
    return {"enabled": b is not None, "fetches": copies, "error": err or None}


def lut_mode(stash: StashInterface, cfg: Config, args: dict, mode: str) -> dict:
    """lut_save: the Jasna tab's adjustment ("adjust": blend, wb, black_fix,
    black_floor, skin_hue) as the scene's manual .lut.json, used by every job;
    lut_reset: back to the measured values (0.22). A PikPak file (read-only)
    keeps its .lut.json beside its NAS copy (0.28), which its job reads."""
    import jasna_batch_preview as pv
    sid = str(args.get("scene_id") or "").strip()
    if not sid.isdigit():
        return {"error": "no scene_id"}
    scene = stash.find_scene(int(sid), fragment="id files { path }")
    source = scene_primary_path(scene or {})
    if not source:
        return {"error": f"scene {sid} has no file"}
    if pv.is_pikpak(source):
        copy, why, _ = nas_copy(cfg, source)
        if not copy:
            return {"error": f"{os.path.basename(source)} is on PikPak, which is read-only: fetch it to the NAS "
                             f"first ({why})", "path": source}
        source = copy
    try:
        import jasna_batch_lut as L
    except ImportError as err:
        return {"error": f"the LUT code can't load in Stash's Python ({err}); it needs numpy"}
    L.log = lambda message: log.info(f"[lut] {message}")
    try:
        with contextlib.redirect_stdout(sys.stderr):
            out = pv.save_manual(L, source, args.get("adjust")) if mode == "lut_save" else pv.reset_auto(L, source)
    except (pv.PreviewError, L.LutError, OSError, ValueError) as err:
        return {"error": str(err), "path": source}
    log.info(f"scene {sid}: {'manual LUT values saved' if mode == 'lut_save' else 'LUT back to the measured values'}: "
             f"blend {out.get('blend')}" + (f", skin hue {out['skin_hue']:+g} deg" if out.get("skin_hue") else ""))
    return dict(out, path=source)


def main() -> None:
    payload = json.loads(sys.stdin.read() or "{}")
    stash = StashInterface(payload.get("server_connection") or {})
    settings = (stash.get_configuration() or {}).get("plugins", {}).get(PLUGIN_ID) or {}
    args = payload.get("args") or {}
    cfg = Config(settings, args)
    run = Run(stash, cfg)
    output: Any = "ok"
    try:
        if "hookContext" in args:
            run.hook(args["hookContext"] or {})
        elif cfg.mode == "check":
            run.check()
        elif cfg.mode == "queue":
            run.queue()
        elif cfg.mode == "sync":
            run.sync()
        elif cfg.mode == "refresh":
            run.refresh()
        elif cfg.mode == "restored":
            run.tag_restored()
        elif cfg.mode == "versions":
            run.tag_versions()
        elif cfg.mode == "archive":
            run.archive()
        elif cfg.mode == "options":
            output = run.builder_options()
        elif cfg.mode == "check_presets":
            output = run.check_presets(str(args.get("presets") or "") if "presets" in args else None)
        elif cfg.mode in ("lut_save", "lut_reset"):
            output = lut_mode(stash, cfg, args, cfg.mode)
        elif cfg.mode == "preview":
            output = preview_mode(stash, cfg, args, payload.get("server_connection") or {})
        elif cfg.mode == "fetch":
            output = fetch_mode(stash, cfg, args)
        elif cfg.mode == "fetch_state":
            output = fetch_state_mode(cfg)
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
