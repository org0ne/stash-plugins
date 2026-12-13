"""color-cast: decisions that need no Stash (tested in tests/test_core.py).

The measurement itself is jasna-batch's (jasna_batch_lut.measure), imported
from the sibling plugin folder so the tags and the LUT that --auto-lut later
applies come from the same estimator and the same cut-offs.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import sys
from typing import Iterable, List, Optional

HERE = os.path.dirname(os.path.abspath(__file__))
PIKPAK_ROOTS = ("/mnt/pikpak",)   # PikPak bills every byte read: never measured
DEFAULT_PREFIX = "Color: "
DEFAULT_MIN_BLEND = 0.0   # tag whenever --auto-lut applies the colour LUT (its own WARM_MIN decides)
WARM_TAG = "warm cast"
ORANGE_TAG = "orange skin"
BLACKS_TAG = "lifted blacks"


def jasna_lut_module():
    """jasna-batch's jasna_batch_lut, from JASNA_BATCH_DIR or ../jasna-batch."""
    candidates = [os.environ.get("JASNA_BATCH_DIR")] if os.environ.get("JASNA_BATCH_DIR") else [
        os.path.join(os.path.dirname(d), "jasna-batch") for d in (HERE, os.path.realpath(HERE))]
    folder = next((c for c in candidates if os.path.exists(os.path.join(c, "jasna_batch_lut.py"))), candidates[0])
    if not os.path.exists(os.path.join(folder, "jasna_batch_lut.py")):
        raise ImportError(f"jasna-batch's jasna_batch_lut.py not found in {folder} "
                          "(install jasna-batch 0.19+ beside this plugin, or set JASNA_BATCH_DIR)")
    if folder not in sys.path:
        sys.path.insert(0, folder)
    import jasna_batch_lut  # noqa: E402
    if not hasattr(jasna_batch_lut, "black_fix_floor"):
        raise ImportError(f"jasna-batch in {folder} is older than 0.19 (no black-level measurement); update it")
    return jasna_batch_lut


def norm_path(path: str) -> str:
    """normpath, with '//x' (kept by POSIX normpath; one Stash library is
    configured that way) as '/x'."""
    return re.sub(r"^/+", "/", os.path.normpath(path.strip()))


def norm_root(path: str) -> str:
    return norm_path(path).rstrip("/") + "/"


def parse_libraries(raw) -> List[str]:
    """The libraries setting: paths separated by newlines, ';' or ','... but
    folder names may hold commas, so ',' only splits when no ';' or newline
    is used."""
    text = str(raw or "")
    seps = "\n;" if ("\n" in text or ";" in text) else ","
    for s in seps[1:]:
        text = text.replace(s, seps[0])
    return [norm_root(p) for p in text.split(seps[0]) if p.strip()]


def is_pikpak(path: str) -> bool:
    return any(norm_root(path).startswith(norm_root(r)) for r in PIKPAK_ROOTS)


def in_libraries(path: str, roots: Iterable[str]) -> bool:
    p = norm_path(path)
    return any(p.startswith(r) for r in roots)


def sidecar_json(video: str) -> str:
    return os.path.splitext(video)[0] + ".lut.json"


def read_sidecar(video: str) -> Optional[dict]:
    """A jasna-batch .lut.json beside the video, if readable."""
    try:
        with open(sidecar_json(video)) as f:
            rec = json.load(f)
        float(rec["blend"])
        return rec
    except (OSError, ValueError, KeyError, TypeError):
        return None


def sidecar_record(L, video: str, m: dict) -> dict:
    """Same shape jasna_batch_lut.run() writes, so --auto-lut reuses it as an
    'earlier measurement' instead of measuring again."""
    return {
        "blend": round(m["blend"], 4), "manual": False, "base_lut": os.path.basename(L.BASE_LUT),
        "_help": 'set "manual": true and your own "blend" (0 = no LUT, 1 = full base LUT) to override; '
                 "delete this file to measure again",
        "date": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "made_by": "color-cast plugin (jasna_batch_lut.measure)",
        "source": os.path.basename(video), **{k: m[k] for k in ("size", "frames", "frames_measured")},
        "warmth": m["warmth"], "skin_rg": m["skin_rg"], "rg": m["rg"], "bg": m["bg"],
        "black_floor": m.get("black_floor"), "black_fix": m.get("black_fix"), "method": m.get("method"),
        "cutoffs": {"warm_lo": L.WARM_LO, "warm_hi": L.WARM_HI, "warm_min": L.WARM_MIN, "skin_full": L.SKIN_FULL,
                    "skin_none": L.SKIN_NONE, "black_min": L.BLACK_MIN, "black_target": L.BLACK_TARGET},
        "lut": None,
    }


def write_sidecar(path: str, record: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(record, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def blend_of(L, result: dict) -> Optional[float]:
    """The blend a stored result stands for: a manual sidecar's own blend,
    otherwise recomputed from warmth/skin with jasna-batch's current cut-offs."""
    if result.get("manual"):
        return float(result["blend"])
    if result.get("warmth") is None:
        return None
    return L.blend_for(result["warmth"], result.get("skin_rg"))


def wb_of(L, result: dict) -> float:
    """The white balance strength --auto-lut applies (jasna-batch 0.23): a
    manual sidecar's own "wb" (none when it has no such key), otherwise the
    rule from warmth with jasna-batch's current cut-offs."""
    if not hasattr(L, "wb_for"):
        return 0.0
    if result.get("manual"):
        return float(result.get("wb") or 0)
    return float(L.wb_for(result.get("warmth")))


def changes_colour(L, result: dict, min_blend: float) -> bool:
    """--auto-lut changes this video's colours: the MIGD blend (at least
    min_blend when that is set), or, with no min_blend, the white balance."""
    blend = blend_of(L, result)
    if blend is not None and blend > 0 and blend >= min_blend:
        return True
    return not min_blend and wb_of(L, result) > 0


def wanted_tags(L, result: Optional[dict], prefix: str, min_blend: float, tag_orange: bool) -> set:
    if not result or result.get("status") != "ok":
        return set()
    out = set()
    if changes_colour(L, result, min_blend):
        out.add(prefix + WARM_TAG)
    if L.black_fix_floor(result) is not None:   # --auto-lut will correct the blacks
        out.add(prefix + BLACKS_TAG)
    # warm, and skin already red: MIGD-358 gets no say, the white balance
    # (jasna-batch 0.23) is what cools these
    skin = result.get("skin_rg")
    if (tag_orange and not result.get("manual") and result.get("warmth") is not None
            and result["warmth"] >= L.WARM_HI and skin is not None and skin >= L.SKIN_NONE):
        out.add(prefix + ORANGE_TAG)
    return out
