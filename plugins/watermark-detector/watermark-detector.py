#!/usr/bin/env python3
"""Stash plugin entry point for watermark-detector.

Stash runs post hooks synchronously inside the scan, and a new scene's
preview is generated later in that same scan, so the hook cannot analyse
anything. It only records the scene in a queue and, once per batch, queues
the "Process Queue" task. Stash runs jobs one at a time, so that task starts
after the scan (and its preview generation) has finished.

Results live in a small SQLite database under <stash config>/plugin-data/
watermark-detector/, so "Scan New Scenes" can skip what is already done and
tags can be reconciled without re-analysing.

Tags: one per detected kind ("Watermark: pirate", "Watermark: ticker", ...)
for the kinds chosen in settings, plus optionally one per logo name
("Watermark: av9.cc"). Every tag starting with the prefix is owned by this
plugin and is added or removed to match the latest result.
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
from concurrent.futures import ProcessPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

PLUGIN_ID = "watermark-detector"
DETECTOR_VERSION = 3           # bump when wm_core changes what it finds (2: opacity, on-screen; 3: wider ticker zone)
DEFAULT_KINDS = ("pirate", "ticker")
DEFAULT_PREFIX = "Watermark: "
TASK_PENDING_TTL = 6 * 3600    # a queued task older than this is assumed lost
BATCH = 50                     # scenes per bulkSceneUpdate
# removal-method tags (after the prefix), from the 2026-11-30 removal test:
# MiniMax-Remover handles both kinds and is the only one that cleans
# see-through logos; ProPainter is a little faster on solid marks.
METHOD_TAGS = {"see-through": "remove with MiniMax", "solid": "remove with ProPainter"}
METHOD_PARENT = "removal method"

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

    def generated_dir(self):
        return self.call("{ configuration { general { generatedPath } } }")["configuration"]["general"][
            "generatedPath"]

    SCENE_FIELDS = "id files { fingerprints { type value } } tags { id name }"

    def scenes(self, ids=None):
        """Yield scenes, all of them or the given ids, 500 per request."""
        if ids is not None:
            ids = list(ids)
            for i in range(0, len(ids), 500):
                q = f"query($ids:[ID!]){{findScenes(ids:$ids){{scenes{{{self.SCENE_FIELDS}}}}}}}"
                yield from self.call(q, {"ids": ids[i:i + 500]})["findScenes"]["scenes"]
            return
        page = 1
        while True:
            q = (f"query($f:FindFilterType){{findScenes(filter:$f){{count scenes{{{self.SCENE_FIELDS}}}}}}}")
            data = self.call(q, {"f": {"per_page": 500, "page": page, "sort": "id", "direction": "ASC"}})
            batch = data["findScenes"]["scenes"]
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

    def set_parent(self, child, parent, prefix):
        """Make tag `child` a child of `parent`. Parents outside the plugin's
        prefix are kept; an old managed parent (kind changed) is replaced.
        Returns 1 if the tag was changed, 0 if it already sat there."""
        cid = self.tag_id(child, create=False)
        if not cid:
            return 0
        pid = self.tag_id(parent)
        tag = self.call("query($id:ID!){findTag(id:$id){parents{id name}}}", {"id": cid})["findTag"]
        current = {p["id"]: p["name"] for p in tag["parents"]}
        keep = [i for i, n in current.items() if not n.startswith(prefix)]
        wanted = sorted(set(keep) | {pid})
        if sorted(current) == wanted:
            return 0
        self.call("mutation($i:TagUpdateInput!){tagUpdate(input:$i){id}}",
                  {"i": {"id": cid, "parent_ids": wanted}})
        return 1

    def bulk_tags(self, scene_ids, tag_id, mode, on_done=None):
        # Each updated scene fires every plugin's Scene.Update.Post hook, so
        # this runs at only a few scenes per second; small batches keep the
        # progress bar moving.
        for i in range(0, len(scene_ids), BATCH):
            chunk = scene_ids[i:i + BATCH]
            self.call("mutation($i:BulkSceneUpdateInput!){bulkSceneUpdate(input:$i){id}}",
                      {"i": {"ids": chunk, "tag_ids": {"ids": [tag_id], "mode": mode}}})
            if on_done:
                on_done(len(chunk))

    def run_task(self, task_name, description=None):
        return self.call("mutation($p:ID!,$t:String,$d:String){runPluginTask(plugin_id:$p,task_name:$t,description:$d)}",
                         {"p": PLUGIN_ID, "t": task_name, "d": description})


def oshash(scene):
    for f in scene.get("files") or []:
        for fp in f["fingerprints"]:
            if fp["type"] == "oshash":
                return fp["value"]
    return None


# ------------------------------------------------------------------ state

class State:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.db = sqlite3.connect(path, timeout=60, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS queue (scene_id INTEGER PRIMARY KEY, queued_at REAL);
            CREATE TABLE IF NOT EXISTS results (
                scene_id INTEGER PRIMARY KEY, oshash TEXT, status TEXT, scanned_at REAL,
                detector INTEGER, catalog TEXT, overlays TEXT);
            CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
        """)

    def enqueue(self, scene_id):
        self.db.execute("INSERT OR IGNORE INTO queue VALUES (?, ?)", (int(scene_id), time.time()))

    def claim_task_slot(self):
        """True if the caller should queue a Process Queue task (none pending)."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT v FROM meta WHERE k='task_pending'").fetchone()
            if row and time.time() - float(row[0]) < TASK_PENDING_TTL:
                self.db.execute("COMMIT")
                return False
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('task_pending', ?)", (str(time.time()),))
            self.db.execute("COMMIT")
            return True
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    def release_task_slot(self):
        self.db.execute("DELETE FROM meta WHERE k='task_pending'")

    def queued(self):
        return [r[0] for r in self.db.execute("SELECT scene_id FROM queue ORDER BY queued_at")]

    def dequeue(self, ids):
        self.db.executemany("DELETE FROM queue WHERE scene_id=?", [(int(i),) for i in ids])

    def results(self):
        return {r[0]: dict(oshash=r[1], status=r[2], detector=r[3], catalog=r[4])
                for r in self.db.execute("SELECT scene_id, oshash, status, detector, catalog FROM results")}

    def save(self, scene_id, oshash_, status, catalog, overlays):
        self.db.execute("INSERT OR REPLACE INTO results VALUES (?,?,?,?,?,?,?)",
                        (int(scene_id), oshash_, status, time.time(), DETECTOR_VERSION, catalog,
                         json.dumps(overlays)))


def state_path(server):
    base = server.get("Dir") or HERE
    return os.path.join(base, "plugin-data", PLUGIN_ID, "state.sqlite")


# ---------------------------------------------------------------- analysis

class Config:
    def __init__(self, settings, args):
        def pick(key, default=None):
            v = args.get(key, settings.get(key))
            return default if v in (None, "") else v

        raw = pick("tagKinds", ",".join(DEFAULT_KINDS))
        self.kinds = {k.strip().lower() for k in str(raw).split(",") if k.strip()}
        self.prefix = pick("tagPrefix", DEFAULT_PREFIX)
        self.names = bool(pick("tagLogoNames", False))
        self.methods = bool(pick("tagRemovalMethod", False))
        self.dry = bool(pick("dryRun", False))
        try:
            self.workers = max(1, int(pick("workers", 0)) or (os.cpu_count() or 2) // 2)
        except (TypeError, ValueError):
            self.workers = max(1, (os.cpu_count() or 2) // 2)

    def method(self, overlays):
        """Removal-method tag for a scene's overlays of the tagged kinds:
        MiniMax if any is see-through, else ProPainter. None when off, when
        nothing is tagged, or for results from before opacity was measured."""
        ops = [b.get("opacity") for b in overlays
               if b.get("label") and b["label"]["kind"] in self.kinds]
        if not self.methods or not ops or None in ops:
            return None
        return self.prefix + METHOD_TAGS["see-through" if "see-through" in ops else "solid"]

    def wanted(self, labels, overlays=()):
        out = set()
        m = self.method(overlays)
        if m:
            out.add(m)
        for lab in labels:
            if lab and lab["kind"] in self.kinds:
                out.add(self.prefix + lab["kind"])
                if self.names and lab["kind"] != "ticker":
                    out.add(self.prefix + lab["name"])
        return out

    def parents(self, labels, overlays=()):
        """{child tag: parent tag}: logo tags under their kind tag, the
        removal-method tag under "<prefix>removal method"."""
        out = {}
        m = self.method(overlays)
        if m:
            out[m] = self.prefix + METHOD_PARENT
        if self.names:
            out.update({self.prefix + lab["name"]: self.prefix + lab["kind"]
                        for lab in labels if lab and lab["kind"] in self.kinds and lab["kind"] != "ticker"})
        return out


def process(stash, state, cfg, scenes, generated, catalog, label="scenes"):
    """Analyse scenes (list of Stash scene dicts), store results, reconcile tags."""
    import wm_core
    jobs, meta, skipped = [], {}, []
    for s in scenes:
        h = oshash(s)
        path = os.path.join(generated, "screenshots", f"{h}.mp4") if h else None
        meta[int(s["id"])] = (s, h)
        if path and os.path.exists(path):
            jobs.append((int(s["id"]), path))
        else:
            skipped.append(int(s["id"]))
    for sid in skipped:
        state.save(sid, meta[sid][1], "no_preview", catalog.version, [])
    if skipped:
        shown = ", ".join(str(i) for i in skipped[:50]) + (" ..." if len(skipped) > 50 else "")
        log(f"{len(skipped)} scene(s) have no preview yet; generate previews, then run "
            f"'Scan New Scenes'. Scene ids: {shown}")
    if not jobs:
        return
    log(f"Analysing {len(jobs)} {label} with {cfg.workers} worker(s)")
    adds, drops, counts, parents = {}, {}, {}, {}
    t0 = time.time()
    ctx = mp.get_context("forkserver")
    with ProcessPoolExecutor(cfg.workers, mp_context=ctx) as ex:
        for n, (sid, status, payload) in enumerate(ex.map(wm_core.analyse_job, jobs, chunksize=8), 1):
            scene, h = meta[sid]
            if status != "ok":
                log(f"scene {sid}: {status}: {payload}", "warning")
                state.save(sid, h, status, catalog.version, [])
                labels = None
                overlays = []
            else:
                labels = [catalog.label(b) for b in payload]
                overlays = []
                for b, lab in zip(payload, labels):
                    b.pop("fp")
                    b["label"] = lab
                    overlays.append(b)
                state.save(sid, h, "ok", catalog.version, overlays)
                for lab in labels:
                    if lab:
                        counts[lab["kind"]] = counts.get(lab["kind"], 0) + 1
            if labels is not None:
                have = {t["name"] for t in scene["tags"] if t["name"].startswith(cfg.prefix)}
                want = cfg.wanted(labels, overlays)
                parents.update(cfg.parents(labels, overlays))
                for t in want - have:
                    adds.setdefault(t, []).append(str(sid))
                for t in have - want:
                    drops.setdefault(t, []).append(str(sid))
            if n % 100 == 0 or n == len(jobs):
                progress(0.5 * n / len(jobs))
    dt = time.time() - t0
    log(f"Analysed {len(jobs)} in {dt:.0f}s ({dt / len(jobs):.2f}s each); overlays by kind: {counts or 'none'}")
    apply_tags(stash, cfg, adds, drops, parents)
    progress(1.0)


def apply_tags(stash, cfg, adds, drops, parents=None, start=0.5):
    """Write tag changes; the progress bar runs from `start` to 1.0 meanwhile."""
    if not adds and not drops:
        log("Scene tags already up to date")
    total = max(1, sum(len(v) for v in adds.values()) + sum(len(v) for v in drops.values()))
    done = [0]

    def tick(n):
        done[0] += n
        progress(start + (1 - start) * done[0] / total)

    for t, ids in sorted(adds.items()):
        log(f"{'[dry-run] ' if cfg.dry else ''}+{t}: {len(ids)} scene(s)")
        if not cfg.dry:
            stash.bulk_tags(ids, stash.tag_id(t), "ADD", tick)
    for t, ids in sorted(drops.items()):
        log(f"{'[dry-run] ' if cfg.dry else ''}-{t}: {len(ids)} scene(s)")
        if not cfg.dry:
            tid = stash.tag_id(t, create=False)
            if tid:
                stash.bulk_tags(ids, tid, "REMOVE", tick)
    # logo tags sit under their kind tag ("Watermark: av9.cc" -> "Watermark: pirate"),
    # method tags under "Watermark: removal method"
    moved = 0
    for child, parent in sorted((parents or {}).items()):
        if cfg.dry:
            continue
        try:
            moved += stash.set_parent(child, parent, cfg.prefix)
        except StashError as exc:
            log(f"could not put {child!r} under {parent!r}: {exc}", "warning")
    if moved:
        log(f"Placed {moved} tag(s) under their parent tag")


def retag_from_state(stash, state, cfg):
    """Re-derive tags from stored labels: for a settings change, no analysis."""
    import wm_core  # noqa: F401  (keeps the import error message in one place)
    rows = {r[0]: json.loads(r[1]) for r in
            state.db.execute("SELECT scene_id, overlays FROM results WHERE status='ok'")}
    adds, drops, parents = {}, {}, {}
    scenes = list(stash.scenes())
    for i, s in enumerate(scenes, 1):
        sid = int(s["id"])
        have = {t["name"] for t in s["tags"] if t["name"].startswith(cfg.prefix)}
        if sid not in rows and not have:
            continue
        overlays = rows.get(sid, [])
        labels = [b.get("label") for b in overlays]
        parents.update(cfg.parents(labels, overlays))
        want = cfg.wanted(labels, overlays)
        for t in want - have:
            adds.setdefault(t, []).append(str(sid))
        for t in have - want:
            drops.setdefault(t, []).append(str(sid))
        if i % 1000 == 0:
            progress(0.5 * i / len(scenes))
    apply_tags(stash, cfg, adds, drops, parents)
    progress(1.0)


# ------------------------------------------------------------------- modes

def run_hook(stash, state, settings, ctx):
    if not settings.get("enableScanHook", False):
        return
    sid = ctx.get("id")
    if sid is None:
        return
    state.enqueue(sid)
    if state.claim_task_slot():
        try:
            stash.run_task("Process Queue", "Watermark detector: new scenes")
            log(f"scene {sid} queued; Process Queue task scheduled", "debug")
        except StashError as exc:
            state.release_task_slot()
            log(f"could not schedule Process Queue: {exc}", "warning")


def run_task(stash, state, settings, args):
    import wm_core
    cfg = Config(settings, args)
    mode = args.get("mode", "queue")
    catalog = wm_core.Catalog(os.path.join(HERE, "catalog"))
    if cfg.dry:
        log("Dry run: nothing will be tagged")
    log(f"Catalog {catalog.version}: {len(catalog.entries)} logos; tagging kinds: "
        f"{', '.join(sorted(cfg.kinds))}{' + logo names' if cfg.names else ''}")

    if mode == "queue":
        state.release_task_slot()   # new arrivals from here on schedule another run
        ids = state.queued()
        if not ids:
            log("Queue is empty")
            return
        scenes = list(stash.scenes(ids))
        process(stash, state, cfg, scenes, stash.generated_dir(), catalog, "queued scenes")
        state.dequeue(ids)
    elif mode == "scene":
        sid = args.get("scene_id")
        if sid is None:
            raise StashError("mode 'scene' needs a scene_id argument")
        ids = [s.strip() for s in str(sid).split(",") if s.strip()]
        process(stash, state, cfg, list(stash.scenes(ids)), stash.generated_dir(), catalog, "scene(s)")
    elif mode in ("new", "all"):
        done = state.results()
        scenes = list(stash.scenes())
        if mode == "new":
            def stale(s):
                r = done.get(int(s["id"]))
                return (r is None or r["status"] == "no_preview" or r["oshash"] != oshash(s)
                        or r["detector"] != DETECTOR_VERSION or r["catalog"] != catalog.version)
            scenes = [s for s in scenes if stale(s)]
            log(f"{len(scenes)} scene(s) new, changed or scanned with an older catalog")
        process(stash, state, cfg, scenes, stash.generated_dir(), catalog,
                "new scenes" if mode == "new" else "scenes")
    elif mode == "retag":
        retag_from_state(stash, state, cfg)
    elif mode == "clear":
        drops = {}
        for s in stash.scenes():
            for t in s["tags"]:
                if t["name"].startswith(cfg.prefix):
                    drops.setdefault(t["name"], []).append(s["id"])
        apply_tags(stash, cfg, {}, drops, start=0.0)
    else:
        raise StashError(f"unknown mode {mode!r}")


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
        settings = stash.settings()
        state = State(state_path(server))
        if args.get("hookContext"):
            run_hook(stash, state, settings, args["hookContext"])
        else:
            run_task(stash, state, settings, args)
    except ImportError as exc:
        log(f"{exc}. Install the requirements into Stash's Python: "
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
