#!/usr/bin/env python3
"""Stash plugin entry point for color-cast.

Measures each scene's video with jasna-batch's auto-LUT estimator (the
yellow-cast / skin-redness measurement behind --auto-lut) and tags the scenes
that the MIGD-358 LUT would help, so they can be filtered in Stash and given
a jasna-batch trigger tag for a preset with --auto-lut.

Runs per library: the "Scan" buttons this plugin adds to its settings
(one per Stash library), or the tasks, which cover the libraries ticked
there (all libraries when none is). PikPak paths are never read.

Results live in <stash config>/plugin-data/color-cast/state.sqlite, so
"Scan New Scenes" skips what is done (a stopped task resumes where it left
off) and tags can be redone after a settings change without measuring.
"""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import sqlite3
import sys
import time
import traceback
import urllib.request
from concurrent.futures import ProcessPoolExecutor, as_completed

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import color_cast_core as core  # noqa: E402

PLUGIN_ID = "color-cast"
BATCH = 50          # scenes per bulkSceneUpdate
FLUSH_EVERY = 100   # write tags after this many measurements, so a stopped task keeps them
LOG_LEVELS = {"trace": "t", "debug": "d", "info": "i", "warning": "w", "error": "e"}


def log(message, level="info"):
    code = LOG_LEVELS.get(level, "i")
    for line in str(message).split("\n"):
        sys.stderr.write(f"\x01{code}\x02{line}\n")
    sys.stderr.flush()


def progress(fraction):
    sys.stderr.write(f"\x01p\x02{min(max(fraction, 0.0), 1.0):.4f}\n")
    sys.stderr.flush()


# ------------------------------------------------------------------ stash

class StashError(RuntimeError):
    pass


class Stash:
    def __init__(self, server: dict):
        host = server.get("Host", "localhost")
        if host in ("0.0.0.0", "::", ""):
            host = "localhost"
        self.url = f"{server.get('Scheme', 'http')}://{host}:{server.get('Port', 9999)}/graphql"
        self.headers = {"Content-Type": "application/json"}
        cookie = server.get("SessionCookie") or {}
        if cookie.get("Name") and cookie.get("Value"):
            self.headers["Cookie"] = f"{cookie['Name']}={cookie['Value']}"
        self._tags: dict[str, str] = {}

    def call(self, query, variables=None):
        req = urllib.request.Request(self.url, json.dumps({"query": query, "variables": variables or {}}).encode(),
                                     self.headers)
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                out = json.load(r)
        except OSError as exc:
            raise StashError(str(exc)) from exc
        if out.get("errors"):
            raise StashError("; ".join(e.get("message", str(e)) for e in out["errors"]))
        return out["data"]

    def settings(self):
        plugins = self.call("{ configuration { plugins } }")["configuration"]["plugins"] or {}
        return plugins.get(PLUGIN_ID) or {}

    def libraries(self):
        stashes = self.call("{ configuration { general { stashes { path } } } }")["configuration"]["general"]["stashes"]
        return [core.norm_root(s["path"]) for s in stashes or []]

    SCENE_FIELDS = "id files { path fingerprints { type value } } tags { id name }"

    def scenes(self, ids=None, root=None):
        """Yield scenes: the given ids, those under `root`, or all, 500 per request."""
        if ids is not None:
            for sid in ids:   # findScenes(ids:) errors on one missing id
                s = self.call(f"query($id:ID!){{findScene(id:$id){{{self.SCENE_FIELDS}}}}}", {"id": sid})["findScene"]
                if s:
                    yield s
            return
        flt = {}
        if root:
            # quoted: unquoted INCLUDES splits the value on spaces
            flt = {"path": {"value": '"' + root.rstrip("/") + '/"', "modifier": "INCLUDES"}}
        page = 1
        while True:
            q = ("query($f:FindFilterType,$s:SceneFilterType){findScenes(filter:$f,scene_filter:$s)"
                 f"{{scenes{{{self.SCENE_FIELDS}}}}}}}")
            batch = self.call(q, {"f": {"per_page": 500, "page": page, "sort": "id", "direction": "ASC"},
                                  "s": flt})["findScenes"]["scenes"]
            yield from batch
            if len(batch) < 500:
                return
            page += 1

    def tag_id(self, name, create=True):
        if name in self._tags:
            return self._tags[name]
        found = self.call("query($n:String!){findTags(tag_filter:{name:{value:$n,modifier:EQUALS}}){tags{id}}}",
                          {"n": name})["findTags"]["tags"]
        if found:
            tid = found[0]["id"]
        elif create:
            tid = self.call("mutation($n:String!){tagCreate(input:{name:$n}){id}}", {"n": name})["tagCreate"]["id"]
        else:
            return None
        self._tags[name] = tid
        return tid

    def bulk_tags(self, scene_ids, tag_id, mode):
        for i in range(0, len(scene_ids), BATCH):
            self.call("mutation($i:BulkSceneUpdateInput!){bulkSceneUpdate(input:$i){id}}",
                      {"i": {"ids": scene_ids[i:i + BATCH], "tag_ids": {"ids": [tag_id], "mode": mode}}})


def primary(scene):
    """(path, oshash) of the scene's first file."""
    files = scene.get("files") or []
    if not files:
        return None, None
    f = files[0]
    h = next((fp["value"] for fp in f.get("fingerprints") or [] if fp["type"] == "oshash"), None)
    return f["path"], h


# ------------------------------------------------------------------ state

class State:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.db = sqlite3.connect(path, timeout=60, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS results (
                scene_id INTEGER PRIMARY KEY, path TEXT, oshash TEXT, method TEXT,
                status TEXT, scanned_at REAL, data TEXT);
        """)

    def results(self):
        out = {}
        for sid, path, h, method, status, data in self.db.execute(
                "SELECT scene_id, path, oshash, method, status, data FROM results"):
            d = json.loads(data or "{}")
            d.update(path=path, oshash=h, method=method, status=status)
            out[sid] = d
        return out

    def save(self, sid, path, h, method, status, data):
        self.db.execute("INSERT OR REPLACE INTO results VALUES (?,?,?,?,?,?,?)",
                        (int(sid), path, h, method, status, time.time(), json.dumps(data)))


def state_path(server):
    return os.path.join(server.get("Dir") or HERE, "plugin-data", PLUGIN_ID, "state.sqlite")


# ---------------------------------------------------------------- settings

class Config:
    def __init__(self, settings, args):
        def pick(key, default=None):
            v = args.get(key, settings.get(key))
            return default if v in (None, "") else v

        self.prefix = pick("tagPrefix", core.DEFAULT_PREFIX)
        # Stash shows an unset NUMBER setting as 0, and saving that stores 0:
        # 0 means the default for both numbers (for minBlend: no extra filter)
        try:
            self.min_blend = float(pick("minBlend", 0)) or core.DEFAULT_MIN_BLEND
        except (TypeError, ValueError):
            self.min_blend = core.DEFAULT_MIN_BLEND
        self.orange = bool(pick("tagOrangeSkin", True))
        self.sidecars = bool(pick("writeSidecars", False))
        self.dry = bool(pick("dryRun", False))
        self.libraries = core.parse_libraries(pick("libraries", ""))
        try:
            self.workers = max(1, int(pick("workers", 0)) or 4)
        except (TypeError, ValueError):
            self.workers = 4


# ---------------------------------------------------------------- measuring

def measure_job(job):
    """Worker: (scene_id, path, remeasure) -> (scene_id, status, data).
    A jasna-batch .lut.json beside the video is used instead of measuring:
    a manual one always, an earlier measurement unless remeasuring."""
    sid, path, remeasure = job
    L = core.jasna_lut_module()
    rec = core.read_sidecar(path)
    current = rec and (rec.get("method") or 1) >= L.METHOD and rec.get("warmth") is not None
    if rec and (rec.get("manual") or (not remeasure and current)):
        keep = {k: rec.get(k) for k in ("blend", "manual", "warmth", "skin_rg", "rg", "bg", "size",
                                        "black_floor", "black_fix", "method")}
        return sid, "ok", dict(keep, source="sidecar")
    try:
        m = L.measure(path)
    except L.LutError as exc:
        return sid, "error", {"error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return sid, "error", {"error": f"{type(exc).__name__}: {exc}"}
    return sid, "ok", dict(m, manual=False, source="measured")


def method_tag(L):
    """Changes when jasna-batch measures differently, so old results are measured again."""
    return f"{L.FRAMES}f@{L.SAMPLE_W}m{getattr(L, 'METHOD', 1)}"


class Tagger:
    """Collects tag changes and writes them in batches."""

    def __init__(self, stash, cfg, L):
        self.stash, self.cfg, self.L = stash, cfg, L
        self.adds, self.drops = {}, {}
        self.counts = {}

    def reconcile(self, scene, result):
        have = {t["name"] for t in scene["tags"] if t["name"].startswith(self.cfg.prefix)}
        want = core.wanted_tags(self.L, result, self.cfg.prefix, self.cfg.min_blend, self.cfg.orange)
        for t in want:
            self.counts[t] = self.counts.get(t, 0) + 1
        for t in want - have:
            self.adds.setdefault(t, []).append(str(scene["id"]))
        for t in have - want:
            self.drops.setdefault(t, []).append(str(scene["id"]))

    def flush(self):
        for t, ids in sorted(self.adds.items()):
            log(f"{'[dry-run] ' if self.cfg.dry else ''}+{t}: {len(ids)} scene(s)")
            if not self.cfg.dry:
                self.stash.bulk_tags(ids, self.stash.tag_id(t), "ADD")
        for t, ids in sorted(self.drops.items()):
            log(f"{'[dry-run] ' if self.cfg.dry else ''}-{t}: {len(ids)} scene(s)")
            tid = None if self.cfg.dry else self.stash.tag_id(t, create=False)
            if tid:
                self.stash.bulk_tags(ids, tid, "REMOVE")
        self.adds, self.drops = {}, {}


def measure_scenes(stash, state, cfg, L, scenes, remeasure):
    jobs, meta = [], {}
    for s in scenes:
        path, h = primary(s)
        meta[int(s["id"])] = (s, path, h)
        jobs.append((int(s["id"]), path, remeasure))
    if not jobs:
        log("Nothing to measure")
        return
    log(f"Measuring {len(jobs)} scene(s) with {cfg.workers} worker(s) "
        f"({L.FRAMES} frames each; about 15-30 s per file per worker)")
    tagger = Tagger(stash, cfg, L)
    t0, errors, sidecars = time.time(), 0, 0
    ctx = mp.get_context("forkserver")
    with ProcessPoolExecutor(cfg.workers, mp_context=ctx) as ex:
        futures = [ex.submit(measure_job, j) for j in jobs]
        for n, fut in enumerate(as_completed(futures), 1):
            sid, status, data = fut.result()
            scene, path, h = meta[sid]
            state.save(sid, path, h, method_tag(L), status, data)
            if status != "ok":
                errors += 1
                log(f"scene {sid} ({os.path.basename(path)}): {data.get('error')}", "warning")
            else:
                blend = core.blend_of(L, data)
                black = L.black_fix_floor(data)
                log(f"{os.path.basename(path)}: warmth {data.get('warmth') or 0:+.3f}, skin "
                    + (f"{data['skin_rg']:+.3f}" if data.get("skin_rg") is not None else "n/a")
                    + f", blend {blend:.2f}, white balance {core.wb_of(L, data):.2f}{' (manual)' if data.get('manual') else ''}"
                    + (f", black floor {data['black_floor']:.0f}" if data.get("black_floor") is not None else "")
                    + (" -> black fix" if black is not None else "")
                    + (" [sidecar]" if data.get("source") == "sidecar" else ""),
                    "info" if core.changes_colour(L, data, cfg.min_blend) or black is not None
                    else "debug")
                if (cfg.sidecars and not cfg.dry and data.get("source") == "measured"
                        and (core.changes_colour(L, data, cfg.min_blend) or black is not None)):
                    try:
                        core.write_sidecar(core.sidecar_json(path), core.sidecar_record(L, path, data))
                        sidecars += 1
                    except OSError as exc:
                        log(f"could not write the .lut.json for {os.path.basename(path)}: {exc}", "warning")
            tagger.reconcile(scene, dict(data, status=status))
            if n % FLUSH_EVERY == 0:
                tagger.flush()
            progress(n / len(jobs))
    tagger.flush()
    dt = time.time() - t0
    log(f"Measured {len(jobs)} in {dt / 60:.1f} min ({dt / len(jobs):.1f} s each, {cfg.workers} at a time); "
        f"{errors} failed; tagged: {tagger.counts or 'none'}"
        + (f"; {sidecars} .lut.json written" if sidecars else ""))


# ------------------------------------------------------------------- modes

def target_roots(stash, cfg, args):
    if args.get("library"):
        roots = [core.norm_root(args["library"])]
    elif cfg.libraries:
        roots = cfg.libraries
    else:
        roots = stash.libraries()
    skipped = [r for r in roots if core.is_pikpak(r)]
    if skipped:
        log(f"Skipping PikPak (every read is billed): {', '.join(skipped)}")
    return [r for r in roots if not core.is_pikpak(r)]


def library_scenes(stash, roots):
    seen = {}
    for root in roots:
        for s in stash.scenes(root=root):
            path, _ = primary(s)
            if path and core.in_libraries(path, [root]) and not core.is_pikpak(path):
                seen[int(s["id"])] = s
    return list(seen.values())


def run_task(stash, state, settings, args):
    L = core.jasna_lut_module()
    cfg = Config(settings, args)
    mode = args.get("mode", "new")
    if cfg.dry:
        log("Dry run: nothing will be tagged or written")
    log(f"Tagging {cfg.prefix}{core.WARM_TAG} when --auto-lut changes colours"
        + (f" (MIGD blend >= {cfg.min_blend:.2f}; the white balance not counted)" if cfg.min_blend > 0
           else f" (white balance {getattr(L, 'WB_STRENGTH', 0):.2f} of the cast from warmth {L.WARM_MIN}, plus MIGD)")
        + f", {cfg.prefix}{core.BLACKS_TAG} when it corrects blacks (jasna-batch cut-offs: warmth >= {L.WARM_MIN}, "
        f"full at {L.WARM_HI}, skin {L.SKIN_FULL}-{L.SKIN_NONE}, black floor >= {L.BLACK_MIN:.0f})")

    if mode in ("new", "all"):
        roots = target_roots(stash, cfg, args)
        if not roots:
            log("No library to scan")
            return
        log("Libraries: " + "; ".join(roots))
        scenes = library_scenes(stash, roots)
        if mode == "new":
            done = state.results()

            def stale(s):
                r = done.get(int(s["id"]))
                path, h = primary(s)
                return r is None or r["oshash"] != h or r["path"] != path or r["method"] != method_tag(L)
            fresh = [s for s in scenes if not stale(s)]
            scenes = [s for s in scenes if stale(s)]
            log(f"{len(scenes)} scene(s) new or changed; {len(fresh)} already measured")
            # settings may have changed since: bring the measured ones' tags in line
            tagger = Tagger(stash, cfg, L)
            for s in fresh:
                tagger.reconcile(s, done[int(s["id"])])
            tagger.flush()
        measure_scenes(stash, state, cfg, L, scenes, remeasure=(mode == "all"))
    elif mode == "scene":
        ids = [x.strip() for x in str(args.get("scene_id", "")).split(",") if x.strip()]
        if not ids:
            raise StashError("mode 'scene' needs a scene_id argument")
        scenes = [s for s in stash.scenes(ids) if primary(s)[0] and not core.is_pikpak(primary(s)[0])]
        measure_scenes(stash, state, cfg, L, scenes, remeasure=True)
    elif mode == "retag":
        done = state.results()
        tagger = Tagger(stash, cfg, L)
        for s in stash.scenes():
            has = any(t["name"].startswith(cfg.prefix) for t in s["tags"])
            if int(s["id"]) in done or has:
                tagger.reconcile(s, done.get(int(s["id"])))
        tagger.flush()
        log(f"Tagged: {tagger.counts or 'none'}")
    elif mode == "clear":
        tagger = Tagger(stash, cfg, L)
        for s in stash.scenes():
            for t in s["tags"]:
                if t["name"].startswith(cfg.prefix):
                    tagger.drops.setdefault(t["name"], []).append(str(s["id"]))
        tagger.flush()
    else:
        raise StashError(f"unknown mode {mode!r}")
    progress(1.0)


def main():
    try:
        payload = json.load(sys.stdin)
    except ValueError as exc:
        log(f"Invalid plugin input: {exc}", "error")
        return 1
    server = payload.get("server_connection") or {}
    args = payload.get("args") or {}
    stash = Stash(server)
    try:
        run_task(stash, State(state_path(server)), stash.settings(), args)
    except ImportError as exc:
        log(f"{exc}. numpy must be installed in Stash's Python: "
            f"<python> -m pip install -r {os.path.join(HERE, 'requirements.txt')}", "error")
        return 1
    except StashError as exc:
        log(f"Stash error: {exc}", "error")
        return 1
    except Exception:  # noqa: BLE001
        log(traceback.format_exc(), "error")
        return 1
    print(json.dumps({"output": "ok"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
