#!/usr/bin/env python3
"""
jasna_batch_lut.py -- per-video colour LUT for presets with --auto-lut.

Older titles often have a yellow/warm cast and lifted (milky) blacks. For
each source this measures, over FRAMES frames,

  warmth  ln(R/G) - ln(B/G) of the brightest unclipped, not-too-saturated
          pixels (white-patch style; walls, sheets, clothing),
  skin    the median ln(R/G) of skin-like pixels, and
  black   the black floor: TV-range luma (16 = black) of each frame's
          darkest 1%, the 10th percentile over the frames,

and writes one LUT: a partial white balance, a black-point curve, then
BASE_LUT (Bombadil MIGD-358) blended with identity:

  wb      WB_STRENGTH of the measured cast taken out (0 below WARM_MIN): per-channel
          gains in linear light that cancel that share of ln R/G and ln B/G
          of the bright near-neutrals, luminance kept
  blend = ramp(warmth, WARM_LO -> WARM_HI) * ramp(skin, SKIN_NONE -> SKIN_FULL)
          (0 below WARM_MIN)
  black   floor >= BLACK_MIN: the floor is taken down to BLACK_TARGET, white
          kept, with a soft toe below it (detail compresses, nothing clips)

so a neutral video gets no colour change, a warm one the full LUT, and one
whose skin is already red none (MIGD-358 adds red to skin; MEYD-057 read too
warm). The colour cut-offs were judged by eye on 25 videos (2026-11-06) and
checked blind on 18 more (2026-12-12; a Grayness Index gate was tried there
and rejected). WARM_MIN and BLACK_MIN were set from blind A/B tests on
2026-12-12: the black fix won 9 of 9 at a raw-Y floor >= 30 and lost mostly at 24-29
(modern releases, where it looked artificial); the weakest casts judged
(warmth 0.13) were preferred with the LUT, nothing weaker was tested. A
straight white-balance (per-channel gains) was tried first and looked
washed out. MIGD-358 is a fixed look, not a white balance: it moves greys
toward magenta/blue, so a strong yellow cast (CPM-06) came out redder. The
partial white balance before it was judged blind on 2026-12-13 (23 videos,
3 versions each): a white balance won 17 of 23, and cancelling ~55% of the
cast fitted the verdicts best (skin redness made no difference; the weakest
casts judged, warmth 0.13, wanted it too).

Since 0.29.0 (2026-12-16) the rule is fitted to the 48 LUTs Scott set by hand
in jav-scout's Jasna tab (12-13/12-14), which were consistently subtler than
the rule: white balance 0.35 of the cast (was 0.55), MIGD at 0.75 of the
ramp (BLEND_SCALE; was 1), and the black fix takes out 80 % of the lift
(BLACK_SHARE: it corrects from 18 + 0.8 * (floor - 18), so the measured
floor lands a little above video black), still from a floor of 29. Mean distance from the hand-set
values: black 4.4 -> 2.8 levels, white balance 0.20 -> 0.15, blend 0.17 -> 0.14.
A measured (not manual) sidecar is worked out again from its stored numbers
under today's rule, so a rule change needs no new measurement.

Next to the source it writes

  <stem>.lut.json   what was measured and the blend (always), and
  <stem>.lut.cube   the LUT (only when blend > 0),

which the plugin's sidecar copy puts next to the restored file too. An
existing <stem>.lut.json is reused as it is: its blend is applied without
measuring again. Set "manual": true and your own "blend" (0 = no LUT, 1 =
full base LUT) and "wb" (0 = none, 1 = the whole measured cast) to override a
video (a manual record without "wb" gets none); delete the .lut.json to measure again.

A manual record can also turn skin hues: "skin_hue" in degrees (+ = toward
red, - = toward yellow; 0 or absent = none; never set by the measurement).
It runs last, on the LUT's output: hues 0-55 deg (full 12-38) at moderate
saturation turn about the grey axis, luminance kept, so greys and strong
colours stay put (wood and beige walls move a little with the skin). Judged
blind on 2026-12-13 (CPM-06, DLD-013: yellow skin at hue 25-28 deg read as
"green"): 3-6 deg won 8 of 12 frames, 10 never.

Needs numpy, so the wrapper runs this with a Python that has it (see
jasna_batch_upscale.lut_python). By hand, to measure ahead and review the
sidecars before queueing:

  python jasna_batch_lut.py VIDEO [VIDEO ...]

The last stdout line per source is "RESULT {json}" for the wrapper.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import subprocess
import sys
from typing import List, Optional

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import jasna_batch_core as core  # noqa: E402

BASE_LUT = core.AUTO_LUT_BASE
FRAMES = 80          # under ~30 the skin measurement wanders (6 frames got MEYD-057 wrong)
SAMPLE_W = 320
METHOD = 2           # what measure() returns; records from an older method are measured again
WARM_LO, WARM_HI = 0.06, 0.18
WARM_MIN = 0.12      # weaker casts get no colour LUT at all
SKIN_FULL, SKIN_NONE = 0.28, 0.30
WB_STRENGTH = 0.35   # share of the measured cast the white balance takes out (0.55 from the 12-13 blind A/B;
                     # 0.35 fits the hand-set LUTs of 12-13/12-14 best)
BLEND_SCALE = 0.75   # MIGD at its full ramp (fitted to the hand-set LUTs; was 1)
WB_MAX = 1.0
GAMMA = 2.2          # video-to-linear for the white balance gains
BLACK_MIN = 29.0     # black floor (TV-range luma, as black_floor() reads it) from which blacks are corrected:
                     # the A/B winners read >= 30.4, the 24-29 group <= 27.7 (raw Y reads ~1-2 higher). By hand
                     # (12-14) the gentler fix also went on at 27-28 (CRPD-222, IBW-079, ELO-138) but not TRX-02
                     # (27.7); 27 fits those a hair better (2.6 vs 2.8 levels), the blind test keeps 29
BLACK_SHARE = 0.8    # share of the lift (floor - BLACK_TARGET) taken out: the fix corrects from
                     # BLACK_TARGET + BLACK_SHARE * (floor - BLACK_TARGET) (hand-set median 0.80)
BLACK_TARGET = 18.0  # where the floor lands (IESP-390's clean master: 19)
LUMA = np.array([0.2126, 0.7152, 0.0722], np.float32)
SKIN_HUE_MAX = 15.0  # degrees either way for a manual "skin_hue"
Y601 = np.array([0.299, 0.587, 0.114], np.float32)   # ffmpeg's YUV -> RGB is BT.601 for these sources


class LutError(Exception):
    pass


def log(message: str) -> None:
    print(f"[lut] {message}", flush=True)


# ---------------------------------------------------------------- .cube

def white_balance(rgb: np.ndarray, rg: float, bg: float, k: float) -> np.ndarray:
    """RGB 0..1 with k of the cast (ln R/G = rg, ln B/G = bg, in video
    values) taken out: gains in linear light, then scaled back to the
    pixel's own luminance so only the colour moves."""
    if not k:
        return rgb
    lin = np.clip(rgb, 0, 1) ** GAMMA
    gains = np.array([np.exp(-k * rg * GAMMA), 1.0, np.exp(-k * bg * GAMMA)])
    out = lin * gains
    out *= ((lin @ LUMA.astype(np.float64)) / np.maximum(out @ LUMA.astype(np.float64), 1e-9))[..., None]
    return np.clip(out, 0, 1) ** (1 / GAMMA)


def skin_hue(rgb: np.ndarray, deg: float) -> np.ndarray:
    """(N,3) RGB 0..1 with skin-like hues turned `deg` degrees toward red
    (negative: toward yellow). Hue as skin_redness() reads it, atan2(sqrt3 (G-B),
    2R-G-B): full weight 12-38 deg, gone by 0 and 55; saturation weight from
    0.06 to 0.18 and back off from 0.70 to 0.85. Turned about the grey axis,
    then scaled back to the pixel's own luminance."""
    if not deg:
        return rgb
    x = np.clip(np.asarray(rgb, np.float64), 0, 1)
    r, g, b = x.T
    a, c = 2 * r - g - b, np.sqrt(3) * (g - b)
    hue = np.degrees(np.arctan2(c, a))
    wh = np.where((hue > 0) & (hue < 55),
                  np.where(hue < 12, np.sin(np.pi / 2 * hue / 12) ** 2,
                           np.where(hue <= 38, 1.0, np.cos(np.pi / 2 * (hue - 38) / 17) ** 2)), 0.0)
    mx, mn = x.max(1), x.min(1)
    sat = (mx - mn) / np.maximum(mx, 1e-3)
    ws = np.clip((sat - 0.06) / 0.12, 0, 1) * np.clip((0.85 - sat) / 0.15, 0, 1)
    th = -np.radians(deg) * wh * ws
    a2, c2 = a * np.cos(th) - c * np.sin(th), a * np.sin(th) + c * np.cos(th)
    m = x.mean(1)
    out = np.clip(np.stack([m + a2 / 3, m - a2 / 6 + c2 / (2 * np.sqrt(3)), m - a2 / 6 - c2 / (2 * np.sqrt(3))], 1), 0, 1)
    lum = LUMA.astype(np.float64)
    out *= ((x @ lum) / np.maximum(out @ lum, 1e-9))[:, None]
    return np.clip(out, 0, 1)


def read_cube(path: str) -> np.ndarray:
    """3D .cube -> array [b][g][r][3] (file order: red changes fastest)."""
    size, rows = None, []
    with open(path, errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key = line.split()[0].upper()
            if key == "LUT_3D_SIZE":
                size = int(line.split()[1])
            elif key in ("TITLE", "DOMAIN_MIN", "DOMAIN_MAX", "LUT_3D_INPUT_RANGE"):
                continue
            elif key == "LUT_1D_SIZE":
                raise LutError(f"{path}: 1D LUTs cannot be blended")
            else:
                rows.append([float(x) for x in line.split()[:3]])
    if size is None or len(rows) != size ** 3:
        raise LutError(f"{path}: not a 3D .cube ({len(rows)} rows, size {size})")
    return np.array(rows, dtype=np.float32).reshape(size, size, size, 3)


def save_cube(path: str, lut: np.ndarray) -> None:
    """Laid out like the Bombadil files Jasna is known to read: no TITLE,
    LUT_3D_SIZE then the rows (the blend is in the .lut.json)."""
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(f"LUT_3D_SIZE {lut.shape[0]}\n")
        np.savetxt(f, lut.reshape(-1, 3), fmt="%.6f")
    os.replace(tmp, path)


def blend_lut(base: np.ndarray, k: float) -> np.ndarray:
    """identity + k * (base - identity), on base's own grid."""
    i = np.linspace(0, 1, base.shape[0], dtype=np.float32)
    b, g, r = np.meshgrid(i, i, i, indexing="ij")
    ident = np.stack([r, g, b], -1)
    return np.clip(ident + k * (base - ident), 0, 1)


def black_curve(x: np.ndarray, floor_y: float) -> np.ndarray:
    """RGB 0..1 -> 0..1: the black floor (TV-range luma) to BLACK_TARGET,
    1 kept at 1, 0 at 0. A softplus toe below the floor compresses shadow
    detail instead of clipping it."""
    b = (floor_y - 16) / 219
    t = (BLACK_TARGET - 16) / 219
    if b <= t:
        return x
    s = t / np.log(2)                               # softplus at the floor = t
    f = lambda v: s * np.logaddexp(0, ((v - b) / (1 - b)) / s)  # noqa: E731
    lo, hi = f(0.0), f(1.0)
    return (f(x) - lo) / (hi - lo)


def apply_lut(lut: np.ndarray, rgb: np.ndarray) -> np.ndarray:
    """Trilinear lookup of (N,3) RGB in lut [b][g][r][3]."""
    n = lut.shape[0]
    x = np.clip(rgb, 0, 1) * (n - 1)
    i = np.minimum(x.astype(int), n - 2)
    f = x - i
    out = np.zeros_like(rgb)
    for db in (0, 1):
        for dg in (0, 1):
            for dr in (0, 1):
                w = ((f[:, 2] if db else 1 - f[:, 2]) * (f[:, 1] if dg else 1 - f[:, 1])
                     * (f[:, 0] if dr else 1 - f[:, 0]))
                out += w[:, None] * lut[i[:, 2] + db, i[:, 1] + dg, i[:, 0] + dr]
    return out


def build_lut(base: np.ndarray, blend: float, black_floor: Optional[float], wb: Optional[tuple] = None,
              skin: float = 0.0) -> np.ndarray:
    """One LUT on base's grid: the white balance (wb = (rg, bg, strength)),
    the black curve (when black_floor is given), base blended by `blend`,
    then the skin hue turn (`skin` degrees) on the output."""
    lut = _build_lut(base, blend, black_floor, wb)
    if not skin:
        return lut
    n = lut.shape[0]
    return skin_hue(lut.reshape(-1, 3), skin).reshape(n, n, n, 3).astype(np.float32)


def _build_lut(base: np.ndarray, blend: float, black_floor: Optional[float], wb: Optional[tuple]) -> np.ndarray:
    lut = blend_lut(base, blend)
    if black_floor is None and not (wb and wb[2]):
        return lut
    n = lut.shape[0]
    i = np.linspace(0, 1, n)
    b, g, r = np.meshgrid(i, i, i, indexing="ij")
    rgb = np.stack([r, g, b], -1).reshape(-1, 3)
    if wb and wb[2]:
        rgb = white_balance(rgb, *wb)
    if black_floor is not None:
        rgb = black_curve(rgb, black_floor)
    return np.clip(apply_lut(lut.astype(np.float64), rgb), 0, 1).reshape(n, n, n, 3).astype(np.float32)


def wb_for(warmth: Optional[float]) -> float:
    """The white balance strength the rule picks."""
    return WB_STRENGTH if warmth is not None and warmth >= WARM_MIN else 0.0


def wb_of(record: dict) -> Optional[tuple]:
    """(rg, bg, strength) for build_lut, or None: a record's own "wb", else the
    rule from its warmth (a manual record without "wb" gets none)."""
    if record.get("rg") is None or record.get("bg") is None:
        return None
    if "wb" in record and record["wb"] is not None:
        k = float(record["wb"])
    elif record.get("manual"):
        k = 0.0
    else:
        k = wb_for(record.get("warmth"))
    k = min(WB_MAX, max(0.0, k))
    return (float(record["rg"]), float(record["bg"]), k) if k else None


def skin_hue_of(record: dict) -> float:
    """A manual record's "skin_hue" in degrees (clamped), else 0: the
    measurement never turns skin."""
    if not record.get("manual"):
        return 0.0
    try:
        deg = float(record.get("skin_hue") or 0)
    except (TypeError, ValueError):
        return 0.0
    return min(SKIN_HUE_MAX, max(-SKIN_HUE_MAX, deg))


def black_fix_from(floor: Optional[float]) -> Optional[float]:
    """Where the rule's black fix corrects from for a measured floor, or None
    below BLACK_MIN: BLACK_SHARE of the lift comes out."""
    if floor is None or float(floor) < BLACK_MIN:
        return None
    return round(BLACK_TARGET + BLACK_SHARE * (float(floor) - BLACK_TARGET), 2)


def black_fix_floor(record: dict) -> Optional[float]:
    """The floor to correct from, or None: the rule's for a measured floor
    (black_fix_from), or a manual record's own "black_floor" when its
    "black_fix" is true."""
    floor = record.get("black_floor")
    if floor is None:
        return None
    if record.get("manual") and "black_fix" in record:
        return float(floor) if record["black_fix"] else None
    return black_fix_from(floor)


# ---------------------------------------------------------------- measuring

def ramp(x: float, zero_at: float, one_at: float) -> float:
    return min(1.0, max(0.0, (x - zero_at) / (one_at - zero_at)))


def blend_for(warmth: float, skin: Optional[float]) -> float:
    if warmth < WARM_MIN:
        return 0.0
    k = ramp(warmth, WARM_LO, WARM_HI)
    if skin is not None:
        k *= ramp(skin, SKIN_NONE, SKIN_FULL)
    return k * BLEND_SCALE


def bright_cast(rgb: np.ndarray, top: float = 0.10, max_sat: float = 0.5):
    """(ln R/G, ln B/G, pixels) of the median of the brightest `top` share of
    unclipped, not near-black, not strongly saturated pixels; None if too few."""
    mx, mn = rgb.max(1), rgb.min(1)
    p = rgb[(mn > 0.06) & (mx < 0.96) & ((mx - mn) / np.maximum(mx, 1e-3) < max_sat)]
    if len(p) < 300:
        return None
    y = p @ LUMA
    p = p[y >= np.quantile(y, 1 - top)]
    return float(np.median(np.log(p[:, 0] / p[:, 1]))), float(np.median(np.log(p[:, 2] / p[:, 1]))), len(p)


def black_floor(frames: List[np.ndarray]) -> Optional[float]:
    """TV-range luma of each frame's darkest 1% (16 = video black), the 10th
    percentile over frames, skipping black frames and fades. Below 16 it
    reads 16 (RGB clips there), which is fine: only >= BLACK_MIN matters.
    Within ~1 level of the raw Y plane on 44 videos (2026-12-12)."""
    p1 = []
    for f in frames:
        y = f.reshape(-1, 3) @ Y601 * 219 + 16
        if y.mean() > 20:
            p1.append(float(np.percentile(y, 1)))
    return float(np.percentile(p1, 10)) if len(p1) >= 10 else None


def skin_redness(frames: List[np.ndarray]) -> Optional[float]:
    """Median ln(R/G) of skin-like pixels (R>G>B, hue 5-45 deg, moderate
    saturation, not dark or clipped); None if there are too few."""
    px = np.concatenate([f.reshape(-1, 3) for f in frames])
    r, g, b = px.T
    mx, mn = px.max(1), px.min(1)
    sat = (mx - mn) / np.maximum(mx, 1e-3)
    hue = np.degrees(np.arctan2(np.sqrt(3) * (g - b), 2 * r - g - b))
    skin = (r > g) & (g > b) & (sat > 0.15) & (sat < 0.65) & (hue > 5) & (hue < 45) & (px @ LUMA > 0.2) & (mx < 0.97)
    if skin.sum() < 1000:
        return None
    return float(np.median(np.log(px[skin, 0] / px[skin, 1])))


def video_info(path: str) -> dict:
    done = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                           "stream=width,height:format=duration", "-of", "json", path], capture_output=True, text=True)
    if done.returncode:
        raise LutError(f"ffprobe failed: {done.stderr.strip()[:300]}")
    j = json.loads(done.stdout)
    if not j.get("streams"):
        raise LutError("the source has no video stream")
    s = j["streams"][0]
    return {"w": int(s["width"]), "h": int(s["height"]), "duration": float(j["format"].get("duration") or 0)}


def grab(path: str, t: float, w: int, h: int) -> Optional[np.ndarray]:
    sh = max(2, round(h * SAMPLE_W / w / 2) * 2)
    done = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{t:.3f}", "-i", path, "-frames:v", "1",
                           "-vf", f"scale={SAMPLE_W}:{sh}:flags=area", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                          capture_output=True)
    if done.returncode or len(done.stdout) != SAMPLE_W * sh * 3:
        return None
    return np.frombuffer(done.stdout, np.uint8).reshape(sh, SAMPLE_W, 3).astype(np.float32) / 255


def measure(path: str, frames: int = FRAMES) -> dict:
    info = video_info(path)
    d = info["duration"]
    if d <= 0:
        raise LutError("the source has no duration")
    shots = [f for f in (grab(path, d * (0.05 + 0.9 * (k + 0.5) / frames), info["w"], info["h"])
                         for k in range(frames)) if f is not None]
    casts = [c for c in (bright_cast(f.reshape(-1, 3)) for f in shots) if c]
    if len(casts) < max(10, frames // 4):
        raise LutError(f"only {len(casts)} of {frames} frames could be measured")
    a = np.array(casts)
    rg = float(np.average(a[:, 0], weights=a[:, 2]))
    bg = float(np.average(a[:, 1], weights=a[:, 2]))
    skin = skin_redness(shots)
    floor = black_floor(shots)
    return {"size": f"{info['w']}x{info['h']}", "frames": len(shots), "frames_measured": len(casts),
            "rg": rg, "bg": bg, "warmth": rg - bg, "skin_rg": skin, "blend": blend_for(rg - bg, skin), "wb": wb_for(rg - bg),
            "black_floor": floor, "black_fix": floor is not None and floor >= BLACK_MIN, "method": METHOD}


# ---------------------------------------------------------------- sidecars

def sidecar_paths(source: str):
    stem = os.path.splitext(source)[0]
    return stem + ".lut.json", stem + ".lut.cube"


def cutoffs() -> dict:
    return {"warm_lo": WARM_LO, "warm_hi": WARM_HI, "warm_min": WARM_MIN, "skin_full": SKIN_FULL,
            "skin_none": SKIN_NONE, "black_min": BLACK_MIN, "black_target": BLACK_TARGET,
            "black_share": BLACK_SHARE, "wb_strength": WB_STRENGTH, "blend_scale": BLEND_SCALE}


def refresh(record: dict) -> dict:
    """A measured record's blend, white balance and black fix worked out
    again from its stored numbers with today's rule (no new measurement).
    Manual records are left alone."""
    if record.get("manual") or record.get("warmth") is None:
        return record
    record["blend"] = round(blend_for(float(record["warmth"]), record.get("skin_rg")), 4)
    record["wb"] = wb_for(record["warmth"])
    record["black_fix"] = black_fix_from(record.get("black_floor")) is not None
    record["cutoffs"] = cutoffs()
    return record


def run(source: str, fallback_dir: Optional[str] = None, remeasure: bool = False) -> dict:
    """Make the source's LUT. Returns {"lut": path or None, "blend", "how"}."""
    if not os.path.exists(BASE_LUT):
        raise LutError(f"base LUT not found: {BASE_LUT} (set JASNA_LUT_BASE)")
    json_path, cube_path = sidecar_paths(source)
    record = None
    if os.path.exists(json_path):
        try:
            with open(json_path) as f:
                record = json.load(f)
            float(record["blend"])
        except (OSError, ValueError, KeyError, TypeError) as err:
            log(f"ignoring unreadable {os.path.basename(json_path)}: {err}")
            record = None
    current = record and (record.get("method") or 1) >= METHOD
    if record and (record.get("manual") or (current and not remeasure)):
        how = "manual" if record.get("manual") else "earlier measurement"
        if not record.get("manual"):
            refresh(record)
        log(f"using {os.path.basename(json_path)} ({how}): blend {float(record['blend']):.2f}"
            + (f", white balance {wb_of(record)[2]:.2f}" if wb_of(record) else "")
            + (f", black fix from {black_fix_floor(record):.0f}" if black_fix_floor(record) else "")
            + (f", skin hue {skin_hue_of(record):+.1f} deg" if skin_hue_of(record) else ""))
    else:
        if record and not current:
            log(f"{os.path.basename(json_path)} is from an older measurement (no black level): measuring again")
        log(f"measuring {FRAMES} frames")
        m = measure(source)
        m.setdefault("wb", wb_for(m.get("warmth")))
        log(f"warmth {m['warmth']:+.3f}, skin R/G "
            + (f"{m['skin_rg']:+.3f}" if m["skin_rg"] is not None else "n/a") + f" -> white balance {m['wb']:.2f}, blend {m['blend']:.2f}; "
            + (f"black floor {m['black_floor']:.0f}" if m["black_floor"] is not None else "black floor n/a")
            + (f" -> black fix to {BLACK_TARGET:.0f}" if m["black_fix"] else ""))
        how = "measured"
        record = {
            "blend": round(m["blend"], 4), "wb": m["wb"], "manual": False, "base_lut": os.path.basename(BASE_LUT),
            "_help": 'to override, set "manual": true, your own "blend" (0 = no colour change, 1 = full base LUT), '
                     '"wb" (white balance: 0 = none, 1 = the whole measured cast), "black_fix" (true/false; corrects from "black_floor") '
                     'and "skin_hue" (degrees, + = skin toward red); delete this file to measure again',
            "date": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "made_by": "jasna-batch jasna_batch_lut.py",
            "source": os.path.basename(source), **{k: m[k] for k in ("size", "frames", "frames_measured")},
            "warmth": m["warmth"], "skin_rg": m["skin_rg"], "rg": m["rg"], "bg": m["bg"],
            "black_floor": m["black_floor"], "black_fix": m["black_fix"], "method": METHOD,
            "cutoffs": cutoffs(),
        }
    blend = max(0.0, float(record["blend"]))

    # Beside the source when its folder is writable, else under the job's
    # working directory (used for this run, not kept).
    target_json, target_cube = json_path, cube_path
    if not os.access(os.path.dirname(source) or ".", os.W_OK):
        if not fallback_dir:
            raise LutError(f"cannot write next to {source}")
        os.makedirs(fallback_dir, exist_ok=True)
        base = os.path.join(fallback_dir, os.path.basename(os.path.splitext(source)[0]))
        target_json, target_cube = base + ".lut.json", base + ".lut.cube"
        log(f"source folder not writable; the LUT goes to {fallback_dir} and is not kept")

    lut_path = None
    floor = black_fix_floor(record)
    wb = wb_of(record)
    skin = skin_hue_of(record)
    if blend > 0 or floor is not None or wb or skin:
        base_name = os.path.basename(BASE_LUT)
        if blend > 0 and record.get("base_lut") and record["base_lut"] != base_name:
            log(f"note: {os.path.basename(json_path)} was made for {record['base_lut']}; applying {base_name}")
        save_cube(target_cube, build_lut(read_cube(BASE_LUT), blend, floor, wb, skin))
        lut_path = target_cube
    elif os.path.exists(target_cube):
        os.remove(target_cube)   # a stale LUT from an earlier, higher blend
    record["lut"] = os.path.basename(lut_path) if lut_path else None
    tmp = target_json + ".tmp"
    with open(tmp, "w") as f:
        json.dump(record, f, indent=2)
        f.write("\n")
    os.replace(tmp, target_json)
    log(f"{'LUT ' + lut_path if lut_path else 'no LUT needed'} ({how})")
    return {"lut": lut_path, "blend": blend, "wb": wb[2] if wb else 0.0, "skin_hue": skin, "how": how}


def main(argv: List[str]) -> int:
    ap = argparse.ArgumentParser(description="Per-video colour LUT for --auto-lut presets (see the module docstring).")
    ap.add_argument("sources", nargs="+")
    ap.add_argument("--fallback-dir", help="where the LUT goes when the source folder is not writable")
    ap.add_argument("--remeasure", action="store_true", help="measure again even when a .lut.json exists "
                                                             "(manual ones are still kept)")
    args = ap.parse_args(argv)
    failed = 0
    for source in args.sources:
        try:
            result = run(source, args.fallback_dir, args.remeasure)
        except (LutError, OSError) as err:
            log(f"FAILED for {source}: {err}")
            result, failed = {"error": str(err)}, failed + 1
        print("RESULT " + json.dumps(result), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
