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
sharpening) is reproduced here with ffmpeg as set in CALIBRATION, which was
measured against Jasna 0.13.0's own output (--restoration-model-name none,
--codec ffv1) on four clips on 2026-12-13: within ~1 level on average.
Which YUV matrix Jasna works in depends on its version. 0.13.1 reads a
source with its tag (untagged: BT.601 at 576 lines or less, BT.709 above,
as mpv does), applies the LUT there and writes the same matrix and tag, so
"after" is graded on the very picture players show as "before". 0.13.0 (and
0.12.3) read every source as BT.709 and tagged the output BT.709; for a
BT.601 source stash-jasna-bridge then re-tags the output BT.601, so "after"
is read as BT.709, graded, written as BT.709 and shown as BT.601. Set
CALIBRATION["jasna_matrix"] to the running Jasna's rule.

Not shown: the restoration itself, an upscale (--pre-upscale runs before
Jasna and changes size, not colour) and deinterlacing.

Manual adjustment (0.22): a preview can be rendered with the user's own
colour strength ("blend"), white balance ("wb", 0.23), black fix, black
floor and skin hue ("skin_hue", degrees, 0.27) instead of the measured ones, and save_manual() writes them as a manual .lut.json, which every job
then uses as it stands (jasna_batch_lut.run() reads a manual record as is);
reset_auto() puts the measured values back. Each preview also answers what
helps choose them: the whole video's measurement with the cut-offs, each
frame's warmth, black level, brightness and skin redness before and after,
and the base LUT, so the page can show adjustments live.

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

# How ffmpeg reproduces Jasna's colour path, measured 2026-12-13 against
# Jasna 0.13.0 run with only --lut/--sharpen (--restoration-model-name none,
# lossless ffv1) on four clips (720p/1080p H.264 tagged BT.709, 406p/480p
# MPEG-4 untagged): identity LUT within 0.1-0.2 level with BT.709 in and a
# 16-bit intermediate (BT.601: 1-2.5 off, also when the source is tagged
# BT.601); with the LUT 0.6-0.8 (trilinear a hair better than tetrahedral,
# order makes no difference); Jasna's --sharpen 0.1 and 0.5 both match cas
# at ~0.64-0.67 on detail energy (cas at the same number is much weaker).
CALIBRATION: Dict[str, object] = {
    "calibrated": True,
    "jasna": "0.13.0",
    "jasna_matrix": "source",       # 0.13.1: the source's own (tag; untagged <= 576 lines BT.601). 0.13.0: "bt709"
    "after_range": "tv",
    "interp": "trilinear",          # lut3d interpolation
    "order": ("lut", "sharpen"),    # no measurable difference either way
    "cas": (0.635, 0.075),          # cas strength = a + b * Jasna's --sharpen (fitted at 0.1 and 0.5)
    # 0.13.1 (2026-12-13): same as 0.13.0 on BT.709 sources; BT.601 ones are now worked in
    # BT.601 (SD clips with the LUT: 0.76 level from this model, as 0.13.0 was from its own)
    "checked": {"0.13.0": "within 0.4-1.0 level (rule bt709)", "0.13.1": "within 0.5-1.0 level (rule source)"},
}


def jasna_matrix(cal: dict, source_matrix: str) -> str:
    """The matrix Jasna works in for a source players show as source_matrix."""
    rule = cal.get("jasna_matrix", "source")
    return source_matrix if rule == "source" else rule


def retagged(cal: dict, source_matrix: str) -> bool:
    """The bridge re-tags the output BT.601: Jasna wrote BT.709 for a BT.601 source."""
    return source_matrix == "bt601" and jasna_matrix(cal, source_matrix) == "bt709"


def display_filter(cal: dict, source_matrix: str) -> Optional[str]:
    """After the colour steps of a re-tagged output: written in Jasna's
    matrix, read in the source's."""
    if not retagged(cal, source_matrix):
        return None
    jm = jasna_matrix(cal, source_matrix)
    return (f"scale=out_color_matrix={jm}:out_range=tv:flags=accurate_rnd,format=yuv444p16le,"
            f"scale=in_color_matrix={source_matrix}:in_range=tv:flags=accurate_rnd+full_chroma_int,format=rgb48be")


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


def _wb_rule(L, warmth) -> float:
    return float(L.wb_for(warmth)) if hasattr(L, "wb_for") else 0.0


def sidecar_from_color_cast(L, source: str, m: dict) -> dict:
    """The record jasna_batch_lut.run() would have written had it measured
    `m` now: the blend is worked out with today's cut-offs."""
    import datetime
    return {
        "blend": round(L.blend_for(m["warmth"], m.get("skin_rg")), 4), "wb": _wb_rule(L, m["warmth"]),
        "manual": False,
        "base_lut": os.path.basename(L.BASE_LUT),
        "_help": 'to override, set "manual": true, your own "blend" (0 = no colour change, 1 = full base LUT), '
                 '"wb" (white balance: 0 = none, 1 = the whole measured cast), "black_fix" (true/false; corrects from "black_floor") '
                 'and "skin_hue" (degrees, + = skin toward red); delete this file to measure again',
        "date": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "made_by": "jasna-batch preview, from the color-cast plugin's measurement (jasna_batch_lut.measure)",
        "source": os.path.basename(source), **{k: m.get(k) for k in ("size", "frames", "frames_measured")},
        "warmth": m["warmth"], "skin_rg": m.get("skin_rg"), "rg": m.get("rg"), "bg": m.get("bg"),
        "black_floor": m.get("black_floor"),
        "black_fix": _fix_from(L, m.get("black_floor")) is not None,
        "method": L.METHOD,
        "cutoffs": {"warm_lo": L.WARM_LO, "warm_hi": L.WARM_HI, "warm_min": L.WARM_MIN, "skin_full": L.SKIN_FULL,
                    "skin_none": L.SKIN_NONE, "black_min": L.BLACK_MIN, "black_target": L.BLACK_TARGET,
                    "wb_strength": getattr(L, "WB_STRENGTH", 0.0)},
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


def player_matrix(space: Optional[str], height: int) -> str:
    """The matrix players show a stream with: its tag, else BT.601 up to 576
    lines and BT.709 above (mpv; Jasna 0.13.1 reads untagged files the same way)."""
    space = (space or "").lower()
    if space in ("bt709",):
        return "bt709"
    if space in ("smpte170m", "bt470bg", "bt601"):
        return "bt601"
    return "bt709" if height > SD_LINES else "bt601"


SD_LINES = 576


def stream_matrix(source: str) -> Optional[str]:
    done = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=color_space",
                           "-of", "csv=p=0", source], capture_output=True, text=True)
    return (done.stdout.strip() or None) if not done.returncode else None


def decode_filter(matrix: str, range_: str = "auto", fmt: str = "rgb24") -> str:
    return f"scale=in_color_matrix={matrix}:in_range={range_}:flags=accurate_rnd+full_chroma_int,format={fmt}"


def cas_strength(cal: dict, sharpen: float) -> float:
    a, b = cal.get("cas") or (0.0, 1.0)
    return round(min(0.99, max(0.0, a + b * sharpen)), 4)


def grade_filter(cal: dict, lut: Optional[str], sharpen: float) -> Optional[str]:
    """The ffmpeg filter for Jasna's colour steps on an RGB frame, or None when
    the preset changes nothing."""
    steps = {"lut": f"lut3d=file={_esc(lut)}:interp={cal['interp']}" if lut else None,
             "sharpen": f"cas=strength={cas_strength(cal, sharpen):g}" if sharpen > 0 else None}
    chain = [steps[s] for s in cal["order"] if steps.get(s)]
    return ",".join(chain) if chain else None


def _esc(path: str) -> str:
    """A path as an ffmpeg filter option value inside a -vf graph: escaped
    once for the option (\\ ' :) and again for the graph (\\ ' [ ] , ;).
    Before 0.28.1 it was quoted, which dropped an apostrophe (DVDPS-964,
    "Rio Hamasaki's ..."): lut3d then looked for a file that isn't there."""
    path = "".join("\\" + c if c in "\\':" else c for c in path)
    return "".join("\\" + c if c in "\\'[],;" else c for c in path)


def _run(cmd: List[str]) -> bytes:
    done = subprocess.run(cmd, capture_output=True)
    if done.returncode:
        raise PreviewError(f"ffmpeg failed: {done.stderr.decode(errors='replace').strip()[-300:]}")
    return done.stdout


def frame_pair(source: str, t: float, workdir: str, n: int, graded: Optional[str], cal: dict,
               run: Callable[[List[str]], bytes] = _run, before_matrix: str = "bt709") -> Dict[str, object]:
    """One seek: the frame as players show it (PNG, lossless) and as Jasna
    reads it (16-bit PNG), then the preset's colour steps on the latter;
    both as JPEG. When both reads are the same and nothing is graded, the
    two sides are the same picture."""
    before_png = os.path.join(workdir, f"f{n}.png")
    # a re-tagged output with no colour step is shown exactly as the source
    jm = jasna_matrix(cal, before_matrix)
    same = before_matrix == jm or (retagged(cal, before_matrix) and not graded)
    after_png = before_png if same else os.path.join(workdir, f"f{n}-jasna.png")
    if same:
        run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", f"{t:.3f}", "-i", source, "-frames:v", "1",
             "-vf", decode_filter(before_matrix, cal["after_range"], "rgb48be"), before_png])
    else:
        run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", f"{t:.3f}", "-i", source, "-frames:v", "1",
             "-filter_complex", f"[0:v]split[a][b];[a]{decode_filter(before_matrix, 'auto', 'rgb48be')}[pa];"
                                f"[b]{decode_filter(jm, cal['after_range'], 'rgb48be')}[pb]",
             "-map", "[pa]", "-frames:v", "1", before_png, "-map", "[pb]", "-frames:v", "1", after_png])
    out: Dict[str, object] = {"before_png": before_png, "after_png": after_png}
    for side, png, vf in (("before", before_png, None), ("after", after_png, graded)):
        if side == "after" and same and not vf:
            out["after"] = out["before"]
            break
        jpg = os.path.join(workdir, f"f{n}-{side}.jpg")
        run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", png] + (["-vf", vf] if vf else [])
            + ["-q:v", "2", jpg])
        with open(jpg, "rb") as f:
            out[side] = f.read()
    return out


def frame_stats(L, rgb) -> dict:
    """What the measurement looks at, on one frame (RGB 0..1, SAMPLE_W wide):
    warmth of the bright neutral surfaces, the darkest 1 % as TV-range luma
    (16 = video black), mean luma the same way, and the skin's ln(R/G)."""
    import numpy as np
    px = rgb.reshape(-1, 3)
    cast = L.bright_cast(px)
    y = px @ L.Y601 * 219 + 16
    skin = L.skin_redness([rgb])
    r = lambda v, n=3: None if v is None else round(float(v), n)  # noqa: E731
    return {"warmth": r(cast[0] - cast[1]) if cast else None, "black": r(np.percentile(y, 1), 1),
            "luma": r(y.mean(), 1), "skin_rg": r(skin), "skin_hue": r(skin_hue_deg(rgb), 1)}


def skin_hue_deg(rgb) -> Optional[float]:
    """Median hue (degrees, 0 = red, 60 = yellow) of the pixels skin_redness()
    counts as skin; None if there are too few."""
    import numpy as np
    px = rgb.reshape(-1, 3).astype(np.float64)
    r, g, b = px.T
    mx, mn = px.max(1), px.min(1)
    sat = (mx - mn) / np.maximum(mx, 1e-3)
    hue = np.degrees(np.arctan2(np.sqrt(3) * (g - b), 2 * r - g - b))
    skin = (r > g) & (g > b) & (sat > 0.15) & (sat < 0.65) & (hue > 5) & (hue < 45) \
        & (px @ np.array([0.2126, 0.7152, 0.0722]) > 0.2) & (mx < 0.97)
    return float(np.median(hue[skin])) if skin.sum() >= 200 else None


def _rgb(L, png: str, vf: Optional[str], w: int, h: int, run: Callable[[List[str]], bytes]):
    """The frame (graded by `vf`, if given) at the measurement's width, as RGB 0..1."""
    import numpy as np
    sh = max(2, round(h * L.SAMPLE_W / w / 2) * 2)
    chain = ([vf] if vf else []) + [f"scale={L.SAMPLE_W}:{sh}:flags=area", "format=rgb24"]
    raw = run(["ffmpeg", "-nostdin", "-v", "error", "-i", png, "-vf", ",".join(chain), "-f", "rawvideo", "-"])
    if len(raw) != L.SAMPLE_W * sh * 3:
        return None
    return np.frombuffer(raw, np.uint8).reshape(sh, L.SAMPLE_W, 3).astype(np.float32) / 255


def auto_values(L, rec: dict) -> dict:
    """What the measurement alone would apply: from a manual record's saved
    "auto" block, else worked out from its numbers with today's cut-offs."""
    if rec.get("manual") and isinstance(rec.get("auto"), dict):
        a = rec["auto"]
        # blocks saved before 0.29 hold the measured floor as "black_floor" (the rule corrected from it)
        return {"blend": a.get("blend"), "black_floor": a.get("black_floor"), "black_fix": bool(a.get("black_fix")),
                "measured_floor": a.get("measured_floor", a.get("black_floor")),
                "wb": a["wb"] if a.get("wb") is not None else _wb_rule(L, rec.get("warmth")), "skin_hue": 0.0}
    floor = rec.get("black_floor")
    blend = L.blend_for(rec["warmth"], rec.get("skin_rg")) if rec.get("warmth") is not None else rec.get("blend")
    fix_from = _fix_from(L, floor)
    return {"blend": None if blend is None else round(float(blend), 4),
            "black_floor": fix_from if fix_from is not None else floor, "measured_floor": floor,
            "black_fix": fix_from is not None, "wb": _wb_rule(L, rec.get("warmth")), "skin_hue": 0.0}


def _fix_from(L, floor) -> Optional[float]:
    """Where the rule's black fix corrects from (0.29: part of the lift), or None."""
    if floor is None:
        return None
    if hasattr(L, "black_fix_from"):
        return L.black_fix_from(floor)
    return float(floor) if float(floor) >= L.BLACK_MIN else None


def clean_adjust(adjust) -> Optional[dict]:
    """{"blend", "wb", "black_fix", "black_floor", "skin_hue"} from the caller, checked."""
    if not adjust:
        return None
    if isinstance(adjust, str):
        adjust = json.loads(adjust)
    try:
        blend = float(adjust["blend"])
        wb = float(adjust.get("wb") or 0)
        skin = float(adjust.get("skin_hue") or 0)
        fix = str(adjust.get("black_fix")).lower() in ("1", "true", "yes")
        floor = float(adjust["black_floor"]) if adjust.get("black_floor") not in (None, "") else None
    except (KeyError, TypeError, ValueError) as err:
        raise PreviewError(f"bad adjustment: {err}")
    if not 0 <= blend <= BLEND_MAX:
        raise PreviewError(f"colour strength {blend} is outside 0-{BLEND_MAX}")
    if not 0 <= wb <= WB_MAX:
        raise PreviewError(f"white balance {wb} is outside 0-{WB_MAX}")
    if not -SKIN_HUE_MAX <= skin <= SKIN_HUE_MAX:
        raise PreviewError(f"skin hue {skin} is outside +-{SKIN_HUE_MAX:g} degrees")
    if fix and (floor is None or not 16 <= floor <= 120):
        raise PreviewError("the black fix needs a black floor between 16 and 120")
    return {"blend": round(blend, 4), "wb": round(wb, 4), "black_fix": fix, "black_floor": None if floor is None else round(floor, 2),
            "skin_hue": round(skin, 2)}


BLEND_MAX = 1.5
WB_MAX = 1.0
SKIN_HUE_MAX = 15.0   # jasna_batch_lut.SKIN_HUE_MAX


def base_lut(L) -> dict:
    """The base LUT for the page's live view: size and rows (red fastest)."""
    lut = L.read_cube(L.BASE_LUT)
    return {"name": os.path.basename(L.BASE_LUT), "size": int(lut.shape[0]),
            "rows": [round(float(v), 5) for v in lut.reshape(-1)]}


def preview(L, source: str, preset: core.Preset, *, scene_id: str = "", oshash: Optional[str] = None,
            state_db: str = "", allow_pikpak: bool = False, frames: int = FRAMES,
            run: Callable[[List[str]], bytes] = _run, cal: Optional[dict] = None, adjust=None) -> dict:
    """The preview, or {"confirm": cost} when a PikPak file needs the user's
    OK first. L is jasna_batch_lut. `adjust` renders the auto LUT with the
    user's values instead of the measured ones (nothing is saved)."""
    adjust = clean_adjust(adjust)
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
            colour["auto"] = auto_values(L, rec) if rec else None
            colour["measured"] = {k: rec.get(k) for k in ("warmth", "skin_rg", "rg", "bg", "frames_measured", "size")}
            colour["measured"]["black_floor"] = (colour["auto"] or {}).get("measured_floor")
            rec_wb = L.wb_of(rec) if rec and hasattr(L, "wb_of") else None
            colour["wb"] = rec_wb[2] if rec_wb else 0.0
            skin_of = getattr(L, "skin_hue_of", lambda r: 0.0)
            colour["applied"] = {"blend": res.get("blend"), "wb": colour["wb"], "black_fix": colour["black_fix"],
                                 "black_floor": L.black_fix_floor(rec) if rec else None,
                                 "skin_hue": skin_of(rec) if rec else 0.0, "source": "manual" if rec.get("manual") else "auto"}
            if adjust is not None:
                floor = adjust["black_floor"] if adjust["black_fix"] else None
                lut = None
                wb = None
                if adjust["wb"] > 0:
                    if rec.get("rg") is None or rec.get("bg") is None:
                        raise PreviewError("the .lut.json has no cast measurement (rg/bg) for a white balance")
                    wb = (float(rec["rg"]), float(rec["bg"]), adjust["wb"])
                if adjust["skin_hue"] and not hasattr(L, "skin_hue"):
                    raise PreviewError("this jasna_batch_lut has no skin hue step")
                if adjust["blend"] > 0 or floor is not None or wb or adjust["skin_hue"]:
                    lut = os.path.join(work, "adjusted.cube")
                    extra = (adjust["skin_hue"],) if adjust["skin_hue"] else ()
                    L.save_cube(lut, L.build_lut(L.read_cube(L.BASE_LUT), adjust["blend"], floor, wb, *extra))
                colour["applied"] = dict(adjust, source="adjusted (not saved)")
            if not lut:
                notes.append("no colour change: the LUT leaves this video as it is" if adjust is not None
                             else "this video needs no colour change: the auto LUT leaves it as it is")
            colour["cutoffs"] = {"warm_lo": L.WARM_LO, "warm_hi": L.WARM_HI, "warm_min": L.WARM_MIN,
                                 "skin_full": L.SKIN_FULL, "skin_none": L.SKIN_NONE,
                                 "black_min": L.BLACK_MIN, "black_target": L.BLACK_TARGET,
                                 "black_share": getattr(L, "BLACK_SHARE", 1.0), "blend_scale": getattr(L, "BLEND_SCALE", 1.0),
                                 "wb_strength": getattr(L, "WB_STRENGTH", 0.0), "gamma": getattr(L, "GAMMA", 2.2)}
            colour["blend_max"] = BLEND_MAX
            colour["wb_max"] = WB_MAX
            colour["skin_hue_max"] = SKIN_HUE_MAX if hasattr(L, "skin_hue") else 0
            try:
                colour["base_lut"] = base_lut(L)
            except Exception as err:  # noqa: BLE001  (the live view is a nicety)
                notes.append(f"the base LUT couldn't be read for the live view: {err}")
        elif adjust is not None:
            raise PreviewError("only an --auto-lut preset takes colour and black adjustments")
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
        before_matrix = player_matrix(stream_matrix(source), info["h"])
        colour["matrix"] = {"source": before_matrix, "jasna": jasna_matrix(cal, before_matrix),
                            "retagged": retagged(cal, before_matrix)}
        if graded and retagged(cal, before_matrix):
            graded = graded + "," + display_filter(cal, before_matrix)
        shots = []
        stats = hasattr(L, "bright_cast")
        for n, t in enumerate(times(info["duration"], frames)):
            pair = frame_pair(source, t, work, n, graded, cal, run, before_matrix)
            shot = {"t": round(t, 2), "before": base64.b64encode(pair["before"]).decode(),
                    "after": base64.b64encode(pair["after"]).decode()}
            if stats:
                st = {}
                for side, png, vf in (("before", pair["before_png"], None), ("after", pair["after_png"], graded)):
                    rgb = _rgb(L, png, vf, info["w"], info["h"], run)
                    st[side] = frame_stats(L, rgb) if rgb is not None else None
                shot["stats"] = st
            shots.append(shot)
    return {"path": source, "preset": preset.name, "flags": shlex.join(preset.flags), "colour": colour,
            "size": f"{info['w']}x{info['h']}", "calibrated": bool(cal.get("calibrated")), "notes": notes,
            "filter": graded, "frames": shots}


def _sidecar(L, source: str) -> dict:
    json_path, _ = L.sidecar_paths(source)
    rec = _read_json(json_path)
    if not rec or rec.get("blend") is None:
        raise PreviewError(f"no {os.path.basename(json_path)} beside the file yet: preview it first")
    return rec


def _store(L, source: str, rec: dict) -> dict:
    """Write the record and have jasna_batch_lut make its cube, as a job would."""
    json_path, _ = L.sidecar_paths(source)
    tmp = json_path + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(rec, f, indent=2)
            f.write("\n")
        os.replace(tmp, json_path)
    except OSError as err:
        raise PreviewError(f"can't write {json_path}: {err}")
    res = L.run(source)
    return {"blend": res.get("blend"), "wb": res.get("wb"), "skin_hue": res.get("skin_hue", 0.0), "lut": bool(res.get("lut")), "how": res.get("how"),
            "record": rec}


def save_manual(L, source: str, adjust) -> dict:
    """The user's values as a manual .lut.json: every job uses them as they
    stand. The measured values are kept under "auto" for reset_auto()."""
    import datetime
    adj = clean_adjust(adjust)
    rec = _sidecar(L, source)
    if not rec.get("manual") or not isinstance(rec.get("auto"), dict):
        rec["auto"] = auto_values(L, rec)
    floor = adj["black_floor"] if adj["black_floor"] is not None else rec["auto"].get("black_floor")
    rec.update(manual=True, blend=adj["blend"], wb=adj["wb"], black_fix=adj["black_fix"], black_floor=floor, skin_hue=adj["skin_hue"],
               manual_date=datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
               manual_by="jav-scout's Jasna tab")
    return _store(L, source, rec)


def reset_auto(L, source: str) -> dict:
    """Back to the measured values: the manual flag off, the "auto" block's
    blend and black floor put back (blend worked out again with today's
    cut-offs when there is no block)."""
    rec = _sidecar(L, source)
    if not rec.get("manual"):
        return {"blend": rec.get("blend"), "how": "already automatic", "record": rec}
    auto = rec.pop("auto", None) or {}
    rec["manual"] = False
    measured = auto.get("measured_floor", auto.get("black_floor"))
    if measured is not None:
        rec["black_floor"] = measured
    rec["blend"] = round(float(L.blend_for(rec["warmth"], rec.get("skin_rg"))), 4) if rec.get("warmth") is not None \
        else auto.get("blend", rec.get("blend"))
    rec["black_fix"] = _fix_from(L, rec.get("black_floor")) is not None
    rec["wb"] = _wb_rule(L, rec.get("warmth"))
    for k in ("manual_date", "manual_by", "skin_hue"):
        rec.pop(k, None)
    return _store(L, source, rec)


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
