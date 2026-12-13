#!/usr/bin/env python3
"""
jasna_batch_preview.py -- before/after frames of a preset's colour change.

jav-scout's Jasna tab asks for this (the plugin's "preview" mode) so a user
sees what a preset will do to a video's colours before queueing it. To be
faithful it changes nothing a job would do differently:

  - the LUT is the job's own: --auto-lut runs jasna_batch_lut.run() on the
    same file the job restores (the scene's primary file), which reuses the
    .lut.json beside it or measures and writes one, so the job later reads
    the very measurement the preview showed; a preset's fixed --lut file is
    used as it is; a preset with neither changes no colours;
  - --sharpen is applied too (Jasna's help: "matches the ffmpeg cas filter");
  - frames come from the source itself, at full resolution.

What Jasna does on the GPU (YUV to RGB, the LUT's interpolation, then
sharpening) is reproduced here with ffmpeg as set in CALIBRATION. Until that
is checked against Jasna's own output on the same frames, previews say they
are uncalibrated.

Not shown: the restoration itself, an upscale (--pre-upscale runs before
Jasna and changes size, not colour) and deinterlacing.

color-cast (the Stash plugin) measures with the same jasna_batch_lut.measure()
call; when it has a current result for the file and no .lut.json is there,
that result is written as the .lut.json (what color-cast's own
"Write .lut.json Sidecars" setting does) instead of measuring for a minute.
"""
from __future__ import annotations

import base64
import json
import os
import shlex
import sqlite3
import subprocess
import tempfile
from typing import Callable, Dict, List, Optional

import jasna_batch_core as core

FRAMES = 6
PIKPAK_ROOT = "/mnt/pikpak/"
# What one seek into a PikPak file costs in download quota (rclone's
# read-ahead; Stash's cover grabs measured ~15-35 MB each).
SEEK_MB = (15, 35)

# How ffmpeg reproduces Jasna's colour path. Set from a side-by-side run of
# Jasna itself (only --lut/--sharpen) on the same frames; see the README.
CALIBRATION: Dict[str, object] = {
    "calibrated": False,
    "in_color_matrix": "auto",      # YUV -> RGB matrix: auto = the stream's tag, else ffmpeg's default
    "in_range": "auto",
    "interp": "tetrahedral",        # lut3d interpolation
    "order": ("lut", "sharpen"),    # Jasna: "applied on GPU before encoding", both
}


class PreviewError(Exception):
    pass


def is_pikpak(path: str) -> bool:
    return path.startswith(PIKPAK_ROOT)


def flag_value(flags: List[str], name: str) -> Optional[str]:
    """The value of --name in a preset's flags ("--x v" or "--x=v")."""
    for i, f in enumerate(flags):
        if f == name and i + 1 < len(flags):
            return flags[i + 1]
        if f.startswith(name + "="):
            return f.split("=", 1)[1]
    return None


def colour_plan(preset: core.Preset) -> dict:
    """What the preset does to colours: {"kind": "auto-lut" | "lut" | "none",
    "lut": a fixed --lut path, "sharpen": float or 0}."""
    fixed = flag_value(preset.flags, "--lut")
    try:
        sharpen = float(flag_value(preset.flags, "--sharpen") or 0)
    except ValueError:
        sharpen = 0.0
    kind = "auto-lut" if core.has_auto_lut(preset.flags) else "lut" if fixed else "none"
    return {"kind": kind, "lut": os.path.expanduser(fixed) if fixed and kind == "lut" else None, "sharpen": sharpen}


def has_sidecar(L, source: str) -> bool:
    """A current (or manual) .lut.json the job would reuse."""
    json_path, _ = L.sidecar_paths(source)
    try:
        with open(json_path) as f:
            rec = json.load(f)
        float(rec["blend"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return bool(rec.get("manual")) or (rec.get("method") or 1) >= L.METHOD


def color_cast_record(L, state_db: str, scene_id: str, source: str, oshash: Optional[str]) -> Optional[dict]:
    """color-cast's measurement of this very file, if it is current: same
    method tag (frames, sample width, method) and the same oshash."""
    if not state_db or not os.path.exists(state_db):
        return None
    tag = f"{L.FRAMES}f@{L.SAMPLE_W}m{getattr(L, 'METHOD', 1)}"
    try:
        con = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True, timeout=10)
        try:
            row = con.execute("SELECT path, oshash, method, status, data FROM results WHERE scene_id = ?",
                              (int(scene_id),)).fetchone()
        finally:
            con.close()
    except (sqlite3.Error, ValueError):
        return None
    if not row:
        return None
    path, h, method, status, data = row
    if status != "ok" or method != tag or path != source or (oshash and h and h != oshash):
        return None
    try:
        d = json.loads(data or "{}")
    except ValueError:
        return None
    if d.get("source") != "measured" or d.get("warmth") is None:
        return None
    return d


def sidecar_from_color_cast(L, source: str, m: dict) -> dict:
    """The record jasna_batch_lut.run() would have written had it measured
    `m` now: the blend is worked out with today's cut-offs."""
    import datetime
    return {
        "blend": round(L.blend_for(m["warmth"], m.get("skin_rg")), 4), "manual": False,
        "base_lut": os.path.basename(L.BASE_LUT),
        "_help": 'to override, set "manual": true, your own "blend" (0 = no colour change, 1 = full base LUT) '
                 'and "black_fix" (true/false; corrects from "black_floor"); delete this file to measure again',
        "date": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "made_by": "jasna-batch preview, from the color-cast plugin's measurement (jasna_batch_lut.measure)",
        "source": os.path.basename(source), **{k: m.get(k) for k in ("size", "frames", "frames_measured")},
        "warmth": m["warmth"], "skin_rg": m.get("skin_rg"), "rg": m.get("rg"), "bg": m.get("bg"),
        "black_floor": m.get("black_floor"),
        "black_fix": m.get("black_floor") is not None and m["black_floor"] >= L.BLACK_MIN,
        "method": L.METHOD,
        "cutoffs": {"warm_lo": L.WARM_LO, "warm_hi": L.WARM_HI, "warm_min": L.WARM_MIN, "skin_full": L.SKIN_FULL,
                    "skin_none": L.SKIN_NONE, "black_min": L.BLACK_MIN, "black_target": L.BLACK_TARGET},
        "lut": None,
    }


def cost(source: str, measured: bool, frames: int = FRAMES, measure_frames: int = 80) -> Optional[dict]:
    """PikPak download quota a preview of this file would use, as a range in
    bytes; None off PikPak."""
    if not is_pikpak(source):
        return None
    seeks = frames + (0 if measured else measure_frames)
    return {"seeks": seeks, "low": seeks * SEEK_MB[0] * 1_000_000, "high": seeks * SEEK_MB[1] * 1_000_000,
            "measure": not measured}


def times(duration: float, frames: int = FRAMES) -> List[float]:
    """Where the frames are taken: spread over 10-90 % of the video."""
    if duration <= 0:
        raise PreviewError("the source has no duration")
    if frames == 1:
        return [duration / 2]
    return [duration * (0.1 + 0.8 * k / (frames - 1)) for k in range(frames)]


def decode_filter(cal: dict) -> str:
    return f"scale=in_color_matrix={cal['in_color_matrix']}:in_range={cal['in_range']}:flags=accurate_rnd+full_chroma_int,format=rgb24"


def grade_filter(cal: dict, lut: Optional[str], sharpen: float) -> Optional[str]:
    """The ffmpeg filter for Jasna's colour steps on an RGB frame, or None when
    the preset changes nothing."""
    steps = {"lut": f"lut3d=file={_esc(lut)}:interp={cal['interp']}" if lut else None,
             "sharpen": f"cas=strength={sharpen:g}" if sharpen > 0 else None}
    chain = [steps[s] for s in cal["order"] if steps.get(s)]
    return ",".join(chain) if chain else None


def _esc(path: str) -> str:
    """A path inside an ffmpeg filter argument."""
    return "'" + path.replace("\\", "\\\\").replace("'", "'\\\\''").replace(":", "\\:") + "'"


def _run(cmd: List[str]) -> bytes:
    done = subprocess.run(cmd, capture_output=True)
    if done.returncode:
        raise PreviewError(f"ffmpeg failed: {done.stderr.decode(errors='replace').strip()[-300:]}")
    return done.stdout


def frame_pair(source: str, t: float, workdir: str, n: int, graded: Optional[str], cal: dict,
               run: Callable[[List[str]], bytes] = _run) -> Dict[str, bytes]:
    """One seek: the frame as decoded (PNG, lossless), then the preset's
    colour steps on that same frame; both as JPEG."""
    png = os.path.join(workdir, f"f{n}.png")
    run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", f"{t:.3f}", "-i", source, "-frames:v", "1",
         "-vf", decode_filter(cal), png])
    out = {}
    for side, vf in (("before", None), ("after", graded)):
        jpg = os.path.join(workdir, f"f{n}-{side}.jpg")
        run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", png] + (["-vf", vf] if vf else [])
            + ["-q:v", "2", jpg])
        with open(jpg, "rb") as f:
            out[side] = f.read()
    return out


def preview(L, source: str, preset: core.Preset, *, scene_id: str = "", oshash: Optional[str] = None,
            state_db: str = "", allow_pikpak: bool = False, frames: int = FRAMES,
            run: Callable[[List[str]], bytes] = _run, cal: Optional[dict] = None) -> dict:
    """The preview, or {"confirm": cost} when a PikPak file needs the user's
    OK first. L is jasna_batch_lut."""
    cal = cal or CALIBRATION
    if not os.path.exists(source):
        raise PreviewError(f"{source} is not there")
    plan = colour_plan(preset)
    measured = plan["kind"] != "auto-lut" or has_sidecar(L, source)
    cc = None
    if not measured:
        cc = color_cast_record(L, state_db, scene_id, source, oshash)
        measured = cc is not None
    price = cost(source, measured, frames)
    if price and not allow_pikpak:
        return {"confirm": price, "path": source, "preset": preset.name}
    notes, colour = [], {"kind": plan["kind"]}
    with tempfile.TemporaryDirectory(prefix="jasna-preview-") as work:
        lut = None
        if plan["kind"] == "auto-lut":
            if cc is not None:
                _write_sidecar(L, source, sidecar_from_color_cast(L, source, cc), notes)
            fallback = os.path.join(work, "lut")     # only when the source's folder isn't writable, as in a job
            res = L.run(source, fallback_dir=fallback)
            json_path, _ = L.sidecar_paths(source)
            rec = _read_json(json_path) or _read_json(os.path.join(fallback, os.path.basename(json_path))) or {}
            how = res.get("how")
            if cc is not None and how == "earlier measurement":
                how = "color-cast's measurement"
            lut = res.get("lut")
            colour.update(blend=res.get("blend"), how=how, black_floor=rec.get("black_floor"),
                          black_fix=L.black_fix_floor(rec) is not None if rec else None,
                          warmth=rec.get("warmth"), skin_rg=rec.get("skin_rg"), manual=bool(rec.get("manual")))
            if not lut:
                notes.append("this video needs no colour change: the auto LUT leaves it as it is")
        elif plan["kind"] == "lut":
            lut = plan["lut"]
            if not os.path.exists(lut):
                raise PreviewError(f"the preset's --lut file {lut} is not there")
            colour.update(lut=os.path.basename(lut))
        else:
            notes.append("this preset has no LUT: colours stay as they are")
        if plan["sharpen"]:
            colour["sharpen"] = plan["sharpen"]
        if core.has_upscale(preset.flags):
            notes.append("the upscale is not shown (it changes size, not colour)")
        graded = grade_filter(cal, lut, plan["sharpen"])
        info = L.video_info(source)
        shots = []
        for n, t in enumerate(times(info["duration"], frames)):
            pair = frame_pair(source, t, work, n, graded, cal, run)
            shots.append({"t": round(t, 2), "before": base64.b64encode(pair["before"]).decode(),
                          "after": base64.b64encode(pair["after"]).decode()})
    return {"path": source, "preset": preset.name, "flags": shlex.join(preset.flags), "colour": colour,
            "size": f"{info['w']}x{info['h']}", "calibrated": bool(cal.get("calibrated")), "notes": notes,
            "filter": graded, "frames": shots}


def _write_sidecar(L, source: str, record: dict, notes: List[str]) -> None:
    json_path, _ = L.sidecar_paths(source)
    try:
        tmp = json_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(record, f, indent=2)
            f.write("\n")
        os.replace(tmp, json_path)
    except OSError as err:
        notes.append(f"could not write {os.path.basename(json_path)} from color-cast's measurement ({err}); measured instead")


def _read_json(path: str) -> Optional[dict]:
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None
