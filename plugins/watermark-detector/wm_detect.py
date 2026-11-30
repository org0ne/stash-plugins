#!/usr/bin/env python3
"""Watermark detector command line: build and check the logo catalog.

The Stash plugin (watermark-detector.py) does the tagging; this tool is for
growing the catalog it matches against. Detection itself lives in wm_core.

Commands
  scan    analyse scenes, write results.jsonl + crops, apply the catalog
  group   cluster unknown overlays from the last scan, write groups.html
  label   copy a group's templates (or one overlay's) into the catalog
  report  per-scene summary of the last scan (html)

Examples
  wm_detect.py scan --random 2000 --out ~/wm --workers 10   (or --tag / --path / --scene)
  wm_detect.py group --out ~/wm
  wm_detect.py label --out ~/wm 3 "1pondo" studio
  wm_detect.py label --out ~/wm --overlay 12597_0 "tora-tora-tora.com" studio
  wm_detect.py report --out ~/wm

Kinds: studio stamp pirate ticker subtitle ignore. "Possible ticker" is not a
catalog entry but the edge-band rule in wm_core; it only applies to overlays
no catalog entry matches.

Needs numpy + opencv-python-headless, ffmpeg/ffprobe on PATH. Stash URL, API
key and generated dir come from the Stash config.yml (--config).
"""
import argparse
import base64
import html
import json
import os
import sys
import time
import urllib.request
from concurrent.futures import ProcessPoolExecutor

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wm_core  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


# ---------------------------------------------------------------- stash

def load_config(path):
    cfg = {}
    with open(path) as fh:
        for line in fh:
            if line[:1] in " \t#" or ":" not in line:
                continue
            k, v = line.split(":", 1)
            cfg[k.strip()] = v.strip().strip('"')
    port = cfg.get("port", "9999")
    return dict(url=os.environ.get("STASH_URL", f"http://localhost:{port}/graphql"),
                key=os.environ.get("STASH_API_KEY", cfg.get("api_key", "")),
                generated=cfg.get("generated", ""))


def gql(conn, query, variables=None):
    req = urllib.request.Request(
        conn["url"], json.dumps({"query": query, "variables": variables or {}}).encode(),
        {"Content-Type": "application/json", "ApiKey": conn["key"]})
    with urllib.request.urlopen(req, timeout=120) as r:
        out = json.load(r)
    if out.get("errors"):
        raise RuntimeError(out["errors"])
    return out["data"]


SCENE_FIELDS = "id title studio{name} files{path basename width height fingerprints{type value}}"


def fetch_scenes(conn, a):
    if a.scene:
        q = f"query($ids:[ID!]){{findScenes(ids:$ids){{scenes{{{SCENE_FIELDS}}}}}}}"
        return gql(conn, q, {"ids": a.scene})["findScenes"]["scenes"]
    sf, flt = {}, {"per_page": -1}
    if a.tag:
        tags = gql(conn, "query($n:String!){findTags(tag_filter:{name:{value:$n,modifier:EQUALS}}){tags{id}}}",
                   {"n": a.tag})["findTags"]["tags"]
        if not tags:
            sys.exit(f"no tag named {a.tag!r}")
        sf["tags"] = {"value": [tags[0]["id"]], "modifier": "INCLUDES"}
    if a.path:
        sf["path"] = {"value": a.path, "modifier": "INCLUDES"}
    if a.random:
        flt = {"per_page": a.random, "sort": f"random_{a.seed}"}
    q = (f"query($f:FindFilterType,$s:SceneFilterType){{findScenes(filter:$f,scene_filter:$s)"
         f"{{scenes{{{SCENE_FIELDS}}}}}}}")
    return gql(conn, q, {"f": flt, "s": sf})["findScenes"]["scenes"]


def preview_path(conn, scene):
    if not scene["files"]:
        return None
    fp = {f["type"]: f["value"] for f in scene["files"][0]["fingerprints"]}
    oshash = fp.get("oshash")
    return os.path.join(conn["generated"], "screenshots", f"{oshash}.mp4") if oshash else None


def analyse(job):
    sid, path, outdir = job
    t = time.time()
    try:
        res = wm_core.analyse_preview(path)
    except Exception as e:  # noqa: BLE001 - report and move on
        return dict(id=sid, error=str(e)[:300])
    for i, b in enumerate(res["overlays"]):
        b["crop"] = f"crops/{sid}_{i}.png"
        cv2.imwrite(os.path.join(outdir, b["crop"]), b.pop("img"))
        np.save(os.path.join(outdir, "fp", f"{sid}_{i}.npy"), b.pop("fp"))
    return dict(id=sid, frames=res["frames"], sec=round(time.time() - t, 3), overlays=res["overlays"])


# -------------------------------------------------------------- commands

def cmd_scan(a):
    conn = load_config(a.config)
    for d in ("crops", "fp"):
        os.makedirs(os.path.join(a.out, d), exist_ok=True)
    scenes = fetch_scenes(conn, a)
    jobs, meta, missing = [], {}, 0
    for s in scenes:
        p = preview_path(conn, s)
        if not p or not os.path.exists(p):
            missing += 1
            continue
        jobs.append((s["id"], p, a.out))
        f = s["files"][0]
        meta[s["id"]] = dict(file=f["path"], name=f["basename"], res=f"{f['width']}x{f['height']}",
                             studio=(s.get("studio") or {}).get("name"))
    print(f"{len(scenes)} scenes, {len(jobs)} with a preview, {missing} without", file=sys.stderr)
    cat = wm_core.Catalog(a.catalog)
    t0 = time.time()
    with open(os.path.join(a.out, "results.jsonl"), "w") as out, \
            ProcessPoolExecutor(a.workers) as ex:
        for n, r in enumerate(ex.map(analyse, jobs, chunksize=4), 1):
            r.update(meta[r["id"]])
            for i, b in enumerate(r.get("overlays", [])):
                b["fp"] = np.load(os.path.join(a.out, "fp", f"{r['id']}_{i}.npy"))
                b["match"] = cat.label(b)
                del b["fp"]
            out.write(json.dumps(r) + "\n")
            if n % 200 == 0:
                print(f"  {n}/{len(jobs)}  {(time.time() - t0) / n:.2f}s/scene wall", file=sys.stderr)
    dt = time.time() - t0
    print(f"done: {len(jobs)} scenes in {dt:.1f}s ({dt / max(1, len(jobs)):.2f}s/scene wall, "
          f"{a.workers} workers)", file=sys.stderr)
    summarize(a.out)


def load_results(outdir):
    with open(os.path.join(outdir, "results.jsonl")) as fh:
        return [json.loads(line) for line in fh]


def summarize(outdir):
    rows = load_results(outdir)
    kinds, unknown, clean = {}, 0, 0
    for r in rows:
        ov = r.get("overlays", [])
        if not ov:
            clean += 1
        for b in ov:
            if b.get("match"):
                kinds[b["match"]["kind"]] = kinds.get(b["match"]["kind"], 0) + 1
            else:
                unknown += 1
    print(f"scenes: {len(rows)}  no overlay: {clean}  overlays by kind: {kinds}  unknown: {unknown}")


def unknown_overlays(outdir):
    items = []
    for r in load_results(outdir):
        for i, b in enumerate(r.get("overlays", [])):
            # tickers stay groupable: a recurring one is worth a real catalog entry
            if b.get("match") and b["match"]["kind"] != "ticker":
                continue
            items.append(dict(sid=r["id"], i=i, name=r["name"], b=b,
                              fp=np.load(os.path.join(outdir, "fp", f"{r['id']}_{i}.npy"))))
    return items


def cmd_group(a):
    items = unknown_overlays(a.out)
    n = len(items)
    sim = np.zeros((n, n), np.float32)
    for i in range(n):
        for j in range(i, n):
            sim[i, j] = sim[j, i] = wm_core.same_logo(items[i]["fp"], items[i]["b"],
                                                      items[j]["fp"], items[j]["b"])
    adj = sim >= wm_core.MATCH_SIM
    # star clustering: the overlay with the most look-alikes seeds a group of
    # its direct matches. Unlike connected components this does not chain
    # mywife.cc -> avdvd.tv through a run of similar corner text bars.
    lab = -np.ones(n, int)
    k = 0
    while (lab < 0).any():
        free = lab < 0
        seed = int(np.argmax(np.where(free, (adj & free[None, :]).sum(1), -1)))
        lab[adj[seed] & free] = k
        lab[seed] = k
        k += 1
    groups = {}
    for it, l in zip(items, lab):
        groups.setdefault(int(l), []).append(it)
    order = sorted(groups.values(), key=lambda g: -len(g))
    saved = [dict(group=gid, size=len(g),
                  members=[dict(sid=x["sid"], i=x["i"], name=x["name"], box=x["b"]) for x in g])
             for gid, g in enumerate(order)]
    with open(os.path.join(a.out, "groups.json"), "w") as fh:
        json.dump(saved, fh, indent=1)
    multi = sum(1 for g in saved if g["size"] > 1)
    print(f"{n} unknown overlays -> {len(saved)} groups ({multi} recurring, {len(saved) - multi} one-offs)")
    write_groups_html(a.out, saved)
    print(f"open {os.path.join(a.out, 'groups.html')}, then: label --out {a.out} <group> <name> <kind>")


def img_tag(outdir, rel, h=40):
    with open(os.path.join(outdir, rel), "rb") as fh:
        b64 = base64.b64encode(fh.read()).decode()
    return f'<img src="data:image/png;base64,{b64}" style="height:{h}px">'


PAGE = """<!doctype html><meta charset=utf-8><title>{title}</title><style>
body{{font:13px system-ui;background:#16161a;color:#ddd;margin:16px}}
.g{{border:1px solid #333;border-radius:6px;margin:10px 0;padding:8px}}
.g h3{{margin:0 0 6px;font-size:14px}} .m{{display:inline-block;margin:3px;text-align:center;
font-size:10px;color:#999;max-width:220px;overflow:hidden}} .k{{color:#8be9fd}} .u{{color:#ffb86c}}
table{{border-collapse:collapse}} td{{border-bottom:1px solid #333;padding:4px 8px;vertical-align:middle}}
</style><h2>{title}</h2>"""


def write_groups_html(outdir, groups):
    parts = [PAGE.format(title="Unknown overlay groups")]
    for g in groups:
        b = g["members"][0]["box"]
        parts.append(f'<div class=g><h3>group {g["group"]} &middot; {g["size"]} scene(s) '
                     f'&middot; at ({b["cx"]:.2f}, {b["cy"]:.2f})</h3>')
        for m in g["members"][:12]:
            parts.append(f'<div class=m>{img_tag(outdir, m["box"]["crop"])}<br>'
                         f'{html.escape(m["name"][:30])} ({m["sid"]}_{m["i"]})</div>')
        if g["size"] > 12:
            parts.append(f'<div class=m>+{g["size"] - 12} more</div>')
        parts.append("</div>")
    with open(os.path.join(outdir, "groups.html"), "w") as fh:
        fh.write("".join(parts))


def cmd_label(a):
    if a.overlay:
        sid, i = a.overlay.rsplit("_", 1)
        box = next(r["overlays"][int(i)] for r in load_results(a.out) if str(r["id"]) == sid)
        members = [dict(sid=sid, i=int(i), box=box)]
        name, kind = a.group, a.name   # positional shift: <name> <kind>
        if a.kind != "_":
            sys.exit("with --overlay give only: <name> <kind>")
    else:
        with open(os.path.join(a.out, "groups.json")) as fh:
            groups = json.load(fh)
        g = next((g for g in groups if g["group"] == int(a.group)), None)
        if not g:
            sys.exit(f"no group {a.group}")
        members, name, kind = g["members"][: a.templates], a.name, a.kind
    if kind not in wm_core.KINDS:
        sys.exit(f"kind must be one of {wm_core.KINDS}")
    cat = wm_core.Catalog(a.catalog)
    for m in members:
        key = f"{m['sid']}_{m['i']}"
        n = cat.add(name, kind, np.load(os.path.join(a.out, "fp", f"{key}.npy")), m["box"], key)
    print(f"catalog: {name} ({kind}) now has {n} template(s); re-run scan to apply")


def cmd_report(a):
    rows = load_results(a.out)
    parts = [PAGE.format(title="Watermark scan"), "<table>"]
    for r in sorted(rows, key=lambda r: -len(r.get("overlays", []))):
        cells = []
        for b in r.get("overlays", []):
            m = b.get("match")
            lab = (f'<span class=k>{html.escape(m["name"])} ({m["kind"]})</span>' if m
                   else '<span class=u>unknown</span>')
            cells.append(f'<div class=m>{img_tag(a.out, b["crop"], 32)}<br>{lab} px{b["px"]}</div>')
        parts.append(f'<tr><td>{r["id"]}</td><td>{html.escape(r.get("name", ""))}<br>'
                     f'<small>{r.get("res", "")} {html.escape(r.get("studio") or "")}</small></td>'
                     f'<td>{"".join(cells) or html.escape(r.get("error", "none"))}</td></tr>')
    parts.append("</table>")
    with open(os.path.join(a.out, "report.html"), "w") as fh:
        fh.write("".join(parts))
    summarize(a.out)
    print(f"wrote {os.path.join(a.out, 'report.html')}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="/srv/stash/config/config.yml")
    ap.add_argument("--catalog", default=os.path.join(HERE, "catalog"),
                    help="labelled logo templates (default: catalog/ beside this script)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan")
    s.add_argument("--out", required=True)
    s.add_argument("--scene", nargs="*", help="scene ids")
    s.add_argument("--tag", help="scenes carrying this tag name")
    s.add_argument("--path", help="scenes whose path contains this")
    s.add_argument("--random", type=int, help="random sample of N scenes")
    s.add_argument("--seed", type=int, default=4242)
    s.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    g = sub.add_parser("group")
    g.add_argument("--out", required=True)
    lb = sub.add_parser("label", usage="label --out DIR GROUP NAME KIND | label --out DIR --overlay SID_I NAME KIND")
    lb.add_argument("--out", required=True)
    lb.add_argument("--overlay", help="one overlay, as <scene id>_<index> (shown in groups.html)")
    lb.add_argument("group")
    lb.add_argument("name")
    lb.add_argument("kind", nargs="?", default="_")
    lb.add_argument("--templates", type=int, default=5)
    r = sub.add_parser("report")
    r.add_argument("--out", required=True)
    a = ap.parse_args()
    if a.cmd == "scan" and not (a.scene or a.tag or a.path or a.random):
        ap.error("scan needs --scene, --tag, --path or --random")
    for k in ("out", "catalog"):
        if hasattr(a, k):
            setattr(a, k, os.path.expanduser(getattr(a, k)))
    {"scan": cmd_scan, "group": cmd_group, "label": cmd_label, "report": cmd_report}[a.cmd](a)


if __name__ == "__main__":
    main()
