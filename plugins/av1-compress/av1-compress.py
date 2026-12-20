#!/usr/bin/env python3
"""Stash plugin entry point for av1-compress.

Queues scenes on av1-worker (github.com/org0ne/av1-worker), which re-encodes
them to AV1 on an Intel Arc at a target VMAF and swaps the file in place,
keeping the original in its trash root. The worker rescans the scene and sets
"AV1: compressed / skipped / failed" itself; this plugin submits, restores,
purges and reports.

Scene triggers go through trigger-tag-gate (0.2.0+): "AV1: queue" and
"AV1: restore" tags, and, while "Auto-queue new scenes" is on, every scene
Stash creates under the roots.
"""
from __future__ import annotations

import json
import os
import re
import sys
import traceback
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import av1_compress_core as core  # noqa: E402

PLUGIN_ID = "av1-compress"
LOG_LEVELS = {"debug": "d", "info": "i", "warning": "w", "error": "e"}


def log(message, level="info"):
    code = LOG_LEVELS.get(level, "i")
    for line in str(message).split("\n"):
        sys.stderr.write(f"\x01{code}\x02{line}\n")
    sys.stderr.flush()


def progress(fraction):
    sys.stderr.write(f"\x01p\x02{min(max(fraction, 0.0), 1.0):.4f}\n")
    sys.stderr.flush()


class StashError(RuntimeError):
    pass


class WorkerError(RuntimeError):
    pass


# ------------------------------------------------------------------ stash

class Stash:
    SCENE_FIELDS = "id title files { path video_codec bit_rate size } tags { id name }"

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

    def settings(self) -> dict:
        plugins = self.call("{ configuration { plugins } }")["configuration"]["plugins"] or {}
        return plugins.get(PLUGIN_ID) or {}

    def libraries(self) -> list[str]:
        st = self.call("{ configuration { general { stashes { path } } } }")["configuration"]["general"]["stashes"]
        # Stash keeps paths as typed: "//storage/pool/x/" must match /storage/pool/x
        return [re.sub("/+", "/", s["path"]).rstrip("/") for s in st or []]

    def plugins(self) -> dict:
        return {p["id"]: p for p in self.call("{ plugins { id version enabled } }")["plugins"] or []}

    def scene(self, sid):
        return self.call(f"query($id:ID!){{findScene(id:$id){{{self.SCENE_FIELDS}}}}}", {"id": str(sid)})["findScene"]

    def scenes(self, root=None, tag=None):
        flt = {}
        if root:   # quoted: unquoted INCLUDES splits the value on spaces
            flt["path"] = {"value": '"' + root.rstrip("/") + '/"', "modifier": "INCLUDES"}
        if tag:
            tid = self.tag_id(tag, create=False)
            if not tid:
                return
            flt["tags"] = {"value": [tid], "modifier": "INCLUDES"}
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

    def tag_id(self, name, create=True, parent=None):
        if name in self._tags:
            return self._tags[name]
        found = self.call("query($n:String!){findTags(tag_filter:{name:{value:$n,modifier:EQUALS}}){tags{id}}}",
                          {"n": name})["findTags"]["tags"]
        if found:
            self._tags[name] = found[0]["id"]
        elif create:
            inp = {"name": name}
            if parent:
                inp["parent_ids"] = [self.tag_id(parent)]
            self._tags[name] = self.call("mutation($i:TagCreateInput!){tagCreate(input:$i){id}}", {"i": inp})[
                "tagCreate"]["id"]
            log(f"created tag {name!r}")
        else:
            return None
        return self._tags[name]

    def tags(self, sid, add=(), remove=()):
        for names, mode in ((add, "ADD"), (remove, "REMOVE")):
            ids = [self.tag_id(n, create=(mode == "ADD"), parent=core.TAG_PARENT) for n in names]
            ids = [i for i in ids if i]
            if ids:
                self.call("mutation($i:BulkSceneUpdateInput!){bulkSceneUpdate(input:$i){id}}",
                          {"i": {"ids": [str(sid)], "tag_ids": {"ids": ids, "mode": mode}}})


# ------------------------------------------------------------------ worker

class Worker:
    def __init__(self, cfg: core.Settings):
        self.url, self.token = cfg.worker_url, cfg.worker_token

    def call(self, method, path, body=None, auth=True, ok=(200, 201)):
        req = urllib.request.Request(self.url + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json"})
        if auth:
            if not self.token:
                raise WorkerError("the Worker token setting is empty (it is [server] token in worker.toml)")
            req.add_header("Authorization", "Bearer " + self.token)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            try:
                data = json.load(e)
            except ValueError:
                data = {"error": e.reason}
            if e.code in ok:
                return e.code, data
            if e.code == 401:
                raise WorkerError("the worker refused the token (Worker token setting)") from e
            raise WorkerError(f"{method} {path}: HTTP {e.code}: {data.get('error') or data}") from e
        except OSError as e:
            raise WorkerError(f"cannot reach the worker at {self.url}: {e}") from e

    def health(self):
        return self.call("GET", "/health", auth=False)[1]

    def roots(self) -> list[str]:
        return list(self.health().get("roots") or {})

    def submit(self, path, scene_id, params, force=False):
        return self.call("POST", "/jobs", {"path": path, "scene_id": str(scene_id), "params": params,
                                           "force": force}, ok=(200, 201, 409))


# ------------------------------------------------------------------ tasks

class Tasks:
    def __init__(self, stash: Stash, worker: Worker, cfg: core.Settings, dry_run: bool):
        self.stash, self.worker, self.cfg, self.dry = stash, worker, cfg, dry_run
        self._roots = None

    @property
    def roots(self):
        if self._roots is None:
            self._roots = self.cfg.roots or self.worker.roots()
            if not self._roots:
                raise WorkerError("the worker reports no roots")
        return self._roots

    def _submit(self, scene, force=False) -> bool:
        f = core.target_file(scene, self.roots)
        params = self.cfg.job_params()
        if self.dry:
            log(f"would queue scene {scene['id']}: {f['path']} ({(f.get('bit_rate') or 0) / 1e6:.1f} Mbps) {params}")
            return True
        st, r = self.worker.submit(f["path"], scene["id"], params, force=force)
        if st == 201:
            log(f"queued scene {scene['id']}: {f['path']} (job {r['job']['id']})")
        else:
            log(f"scene {scene['id']}: not queued: {r.get('message')}", "warning" if not force else "info")
        return st == 201

    # -- queueing
    def queue_scene(self, sid):
        if not self.cfg.auto_queue:
            log(f"scene {sid}: Auto-queue new scenes is off; nothing queued")
            return
        scene = self.stash.scene(sid)
        if not scene:
            log(f"scene {sid} is gone", "warning")
            return
        why = core.eligibility(scene, self.roots)
        if why:
            log(f"scene {sid}: not queued: {why}", "debug")
            return
        self._submit(scene)

    def queue_tagged(self):
        scenes = list(self.stash.scenes(tag=core.TAG_QUEUE))
        if not scenes:
            log(f"no scene is tagged {core.TAG_QUEUE!r}")
        for s in scenes:
            if core.target_file(s, self.roots) is None:
                log(f"scene {s['id']}: no file under the worker's roots {self.roots}; tag left on", "warning")
                continue
            # a tag is a request: redo even a skipped / failed / compressed one
            self._submit(s, force=True)
            if not self.dry:
                self.stash.tags(s["id"], remove=[core.TAG_QUEUE])

    def queue_eligible(self, limit=None):
        scenes = []
        for root in self.roots:
            scenes += list(self.stash.scenes(root=root))
        chosen = core.pick(scenes, self.roots, limit)
        total = len([s for s in scenes if not core.eligibility(s, self.roots)])
        log(f"{len(scenes)} scenes under {', '.join(self.roots)}; {total} eligible; "
            f"{'would queue' if self.dry else 'queueing'} {len(chosen)}"
            + (" (highest bitrate first)" if limit else ""))
        n = 0
        for i, s in enumerate(chosen):
            n += self._submit(s)
            progress((i + 1) / len(chosen))
        if not self.dry:
            log(f"{n} queued")

    # -- restore / purge
    def restore_tagged(self):
        scenes = list(self.stash.scenes(tag=core.TAG_RESTORE))
        if not scenes:
            log(f"no scene is tagged {core.TAG_RESTORE!r}")
        for s in scenes:
            f = core.target_file(s, self.roots)
            if f is None:
                log(f"scene {s['id']}: no file under the worker's roots; tag left on", "warning")
                continue
            if self.dry:
                st, undo = self.worker.call("GET", "/undo?path=" + urllib.request.quote(f["path"]))
                last = (undo.get("records") or [{}])[-1]
                log(f"would restore scene {s['id']}: {f['path']} from {last.get('trash', '(no undo record)')}")
                continue
            try:
                _, r = self.worker.call("POST", "/restore", {"path": f["path"]})
            except WorkerError as e:
                log(f"scene {s['id']}: restore failed, tag left on: {e}", "error")
                continue
            log(f"restored scene {s['id']}: {f['path']} ({core.gb(r.get('orig_size'))}); "
                f"the AV1 file went to {r.get('av1_trash')}")
            if r.get("warning"):
                log(f"scene {s['id']}: {r['warning']}", "warning")
            self.stash.tags(s["id"], add=[core.TAG_RESTORED], remove=[core.TAG_RESTORE, core.TAG_COMPRESSED])

    def purge(self):
        body = {"dry_run": self.dry, "min_age_days": self.cfg.purge_min_age}
        _, r = self.worker.call("POST", "/purge", body)
        key = "would_purge" if self.dry else "purged"
        for item in r.get(key) or []:
            log(f"{'would delete' if self.dry else 'deleted'} {item['trash']} ({core.gb(item.get('bytes'))})")
        young = r.get("kept_too_young") or []
        if young:
            log(f"{len(young)} original(s) kept: swapped less than {self.cfg.purge_min_age:g} days ago "
                "(Purge minimum age setting)")
        for e in r.get("errors") or []:
            log(f"purge error: {e}", "error")
        log(f"{len(r.get(key) or [])} original(s), {core.gb(r.get('bytes'))} "
            f"{'would be freed' if self.dry else 'freed'}")

    # -- worker state
    def status(self):
        _, st = self.worker.call("GET", "/status")
        counts = ", ".join(f"{k} {v}" for k, v in sorted((st.get("counts") or {}).items())) or "no jobs"
        log(f"worker {st.get('version')} at {self.cfg.worker_url}: {'PAUSED, ' if st.get('paused') else ''}{counts}"
            f"; live: {self.cfg.worker_url}/queue")
        if st.get("current"):
            log("now: " + core.describe_job(st["current"]))
        _, rv = self.worker.call("GET", "/jobs?state=review&order=run")
        for j in rv.get("jobs") or []:
            log(core.describe_job(j) + f" -> decide on {self.cfg.worker_url}/queue", "warning")
        _, jobs = self.worker.call("GET", "/jobs?limit=30")
        for j in jobs.get("jobs") or []:
            if j["state"] not in ("running", "review"):
                log(core.describe_job(j))

    def pause(self, paused: bool):
        _, r = self.worker.call("POST", "/pause" if paused else "/resume")
        log("worker paused: the running job finishes, nothing new starts" if r.get("paused")
            else "worker resumed")

    # -- check
    def check(self):
        c = self.cfg
        log(f"worker {c.worker_url}; target VMAF {c.target_vmaf:g}; max size {c.max_size_ratio:.0%}; "
            f"fps cap {c.skip_fps_above or 'off'}; auto-queue {'ON' if c.auto_queue else 'off'}; "
            f"batch {c.batch_size}; purge minimum age {c.purge_min_age:g} days")
        log(c.verify_summary())
        h = self.worker.health()
        log(f"worker {h.get('version')}: tools {h.get('tools')}; Stash configured: {h.get('stash')}")
        if tuple(int(x) for x in str(h.get("version") or "0").split(".")[:2]) < (0, 5):
            log(f"worker {h.get('version')} predates the review step and the Verify settings (needs 0.5.0): "
                "jobs it gets with a Verify setting are refused", "warning")
        missing = [k for k, v in (h.get("tools") or {}).items() if v is False]
        if missing:
            log(f"the worker is missing: {', '.join(missing)}", "error")
        self.worker.call("GET", "/status")
        log("token accepted")
        libs = self.stash.libraries()
        worker_roots = list(h.get("roots") or {})
        for r in self.roots:
            ok = (h.get("roots") or {}).get(r)
            if r not in worker_roots:
                log(f"root {r} (Roots setting) is not one of the worker's roots {worker_roots}: "
                    "the worker would refuse its files", "error")
            elif not ok:
                log(f"root {r}: the worker cannot see it", "error")
            if not core.under_any(r, libs):
                log(f"root {r} is not inside a Stash library", "error")
            else:
                log(f"root {r}: ok")
        trash = h.get("trash_root") or ""
        if trash and core.under_any(trash, libs):
            log(f"trash root {trash} is inside a Stash library: originals become scenes of their own when it is "
                "scanned (handy for comparing; after Purge, Stash's Clean removes those scenes)", "warning")
        elif trash:
            log(f"trash root {trash}: outside every library, ok")
        plugins = self.stash.plugins()
        gate = plugins.get("trigger-tag-gate")
        if not gate or not gate.get("enabled"):
            log("trigger-tag-gate is not enabled: the AV1: queue / AV1: restore tags and auto-queue do nothing",
                "warning")
        elif tuple(int(x) for x in str(gate.get("version") or "0").split(".")[:2]) < (0, 2):
            log(f"trigger-tag-gate {gate.get('version')} predates av1-compress support (needs 0.2.0)", "warning")
        else:
            log(f"trigger-tag-gate {gate.get('version')}: ok")
        if not self.dry:
            for name in core.ALL_TAGS:
                self.stash.tag_id(name, parent=core.TAG_PARENT)
        scenes = []
        for r in self.roots:
            scenes += list(self.stash.scenes(root=r))
        log(f"{len(scenes)} scenes under the roots, "
            f"{sum(1 for s in scenes if not core.eligibility(s, self.roots))} eligible")


def run_task(stash: Stash, settings: dict, args: dict):
    cfg = core.Settings(settings)
    mode = args.get("mode") or "check"
    t = Tasks(stash, Worker(cfg), cfg, bool(args.get("dry_run")))
    if mode == "check":
        t.check()
    elif mode == "queue_scene":
        t.queue_scene(args.get("scene_id"))
    elif mode == "queue_tagged":
        t.queue_tagged()
    elif mode == "queue_top":
        t.queue_eligible(limit=cfg.batch_size)
    elif mode == "queue_eligible":
        t.queue_eligible()
    elif mode == "restore_tagged":
        t.restore_tagged()
    elif mode == "purge":
        t.purge()
    elif mode == "status":
        t.status()
    elif mode in ("pause", "resume"):
        t.pause(mode == "pause")
    else:
        raise ValueError(f"unknown mode {mode!r}")


def main():
    try:
        payload = json.load(sys.stdin)
    except ValueError as exc:
        log(f"Invalid plugin input: {exc}", "error")
        return 1
    stash = Stash(payload.get("server_connection") or {})
    try:
        run_task(stash, stash.settings(), payload.get("args") or {})
    except (StashError, WorkerError, ValueError) as exc:
        log(str(exc), "error")
        return 1
    except Exception:  # noqa: BLE001
        log(traceback.format_exc(), "error")
        return 1
    print(json.dumps({"output": "ok"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
