"""Burned-in watermark detection from a Stash preview clip (CPU only).

A burned-in overlay keeps the same edges in every frame while the picture
underneath changes. Stash's preview .mp4 is 12 short segments spread across
the whole video, so ~45 frames sampled from it give a very varied picture.
Per frame the strongest edges are marked; the fraction of frames in which a
pixel is an edge is its "persistence". Overlays stay high, content washes
out. Persistent pixels are merged into boxes ("overlays"), long straight
lines (letterbox, borders) are dropped.

Each overlay is then named:
  1. catalog match - its persistence fingerprint correlates with a labelled
     template at the same spot (1pondo logo, IPPA stamp, av9.cc, ...)
  2. ticker rule   - unmatched thin text band hugging the top/bottom edge
     whose strokes are CJK-like (many horizontal strokes): the scrolling
     Chinese casino/chat ads pirate re-encoders burn in. Text differs per
     file, so no template can catch these.

No Stash access here; wm_detect.py (CLI) and watermark-detector.py (plugin)
both build on this module.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess

import cv2
import numpy as np

KINDS = ("studio", "stamp", "pirate", "ticker", "subtitle", "ignore")

# detector parameters (tuned on ~4000 previews, 2026-11-29)
WIDTH = 640          # analysis width; Stash previews are 640 wide
FRAME_STEP = 6       # every 6th preview frame -> ~45 frames from a 270-frame preview
MIN_FRAMES = 8       # fewer means a broken preview (seen on some WMV sources)
EDGE_PCTL = 90       # per frame, pixels above this edge-strength percentile are edges
EDGE_FLOOR = 40      # ...and never below this Sobel magnitude (flat frames)
PERSIST = 0.5        # pixel must be an edge in >= this fraction of frames
MIN_PX = 150         # overlays with fewer persistent edge pixels are ignored
MAX_OVERLAYS = 6
FP_SIZE = (96, 24)   # fingerprint size (w, h)
MATCH_SIM = 0.72     # correlation needed to call two overlays the same logo; same
                     # logo scores 0.8-0.98, different text bars in one corner 0.6-0.68
MATCH_POS = 0.08     # ...and centres within this fraction of the frame

# ticker rule (CJK ad band near the top or in the lower quarter). Known
# tickers: 32 of 33 caught. Bold Latin studio URLs can also pass; catalog them
# as studio and the catalog match wins. 2026-12-02: the zone was the outer 7%;
# 13 ad bands sat just inside it (top 7.3-7.7%) or were raised off the bottom
# (79-89%, e.g. vip0078.com on BEB-086). The wider zone also took in 7 studio
# lines (Aquarium, Tokyo-Hot, Neo-Heaven.com, a title), now catalogued.
TICKER_TOP = 0.10          # centre at most this far down...
TICKER_BOTTOM = 0.75       # ...or at least this far down
TICKER_MIN_ASPECT = 7.0
TICKER_H = (14, 30)        # px at 640 wide; Tokyo-Hot style copyright lines are 10-12
TICKER_MIN_W = 130
TICKER_HV = (0.9, 3.0)     # horizontal/vertical stroke energy: CJK >= 0.9, Latin 0.7-0.87,
                           # >3 is a ruled line, not text

TICKER_LABEL = {"name": "Possible ticker", "kind": "ticker", "score": None}

# opacity: is the background visible through the overlay? Tuned 2026-11-30 on
# the removal test set (8 scenes, 12 overlays, all right) and on ~220 overlays
# of 31 catalog logos. Both measures use only the frames where the overlay is
# on screen (its persistent edges present in >= ON_EDGES of their pixels).
#   var:    10th-percentile per-pixel temporal std inside the box / median std
#           in a RING around it. Solid strokes never change (0.00-0.06);
#           see-through ones change with the scene behind them (0.15-0.8).
#   repeat: how much of the box repeats pixel-exactly (|diff| < 5) in a frame
#           from another part of the video, minus the same for the ring.
#           Solid marks repeat (0.3-0.5) even when the text rotates between a
#           few variants, which inflates var; see-through ones do not (< 0.27).
# Errors lean to "see-through": MiniMax removes both kinds, ProPainter smears
# see-through logos, so a solid mark misread costs only time.
ON_EDGES = 0.5
RING = 12
SEE_VAR = 0.15
SOLID_REPEAT = 0.30
REPEAT_GAP = 6       # frames this far apart come from different preview segments


# ------------------------------------------------------------------ frames

def read_frames(path: str) -> np.ndarray:
    pr = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                         "stream=width,height", "-of", "csv=p=0", path],
                        capture_output=True, text=True, check=True, timeout=60)
    w0, h0 = (int(v) for v in pr.stdout.strip().split(",")[:2])
    w = WIDTH
    h = max(2, int(round(h0 * w / w0 / 2)) * 2)
    p = subprocess.run(
        ["ffmpeg", "-v", "error", "-threads", "1", "-i", path, "-an", "-vf",
         f"select='not(mod(n\\,{FRAME_STEP}))',scale={w}:{h}:flags=area",
         "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
        capture_output=True, check=True, timeout=300)
    a = np.frombuffer(p.stdout, np.uint8)
    n = a.size // (w * h)
    return a[: n * w * h].reshape(n, h, w)


def edge_stack(frames: np.ndarray) -> np.ndarray:
    """Per-frame edge maps (bool, same shape as frames)."""
    out = np.empty(frames.shape, bool)
    for i, f in enumerate(frames):
        gx = cv2.Sobel(f, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(f, cv2.CV_32F, 0, 1, ksize=3)
        e = cv2.magnitude(gx, gy)
        out[i] = e > max(np.percentile(e, EDGE_PCTL), EDGE_FLOOR)
    return out


def persistence(frames: np.ndarray, edges: np.ndarray | None = None) -> np.ndarray:
    if edges is None:
        edges = edge_stack(frames)
    return edges.mean(0, dtype=np.float32)


# ---------------------------------------------------------------- overlays

def find_blobs(pers: np.ndarray) -> list[dict]:
    h, w = pers.shape
    m = (pers >= PERSIST).astype(np.uint8)
    lines = (cv2.morphologyEx(m, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (w // 3, 1)))
             | cv2.morphologyEx(m, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, h // 3))))
    m &= ~cv2.dilate(lines, np.ones((5, 5), np.uint8))
    merged = cv2.morphologyEx(m, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (15, 7)))
    k, lab, st, _ = cv2.connectedComponentsWithStats(merged, 8)
    out = []
    for i in range(1, k):
        x, y, bw, bh, _ = st[i]
        inside = lab == i
        px = int(m[inside].sum())
        if px < MIN_PX or bw < 8 or bh < 5:
            continue
        out.append(dict(x=int(x), y=int(y), w=int(bw), h=int(bh), px=px,
                        persist=round(float(pers[inside & (m > 0)].mean()), 3),
                        cx=round((x + bw / 2) / w, 3), cy=round((y + bh / 2) / h, 3),
                        aspect=round(bw / bh, 2)))
    out.sort(key=lambda b: -b["px"])
    return out[:MAX_OVERLAYS]


def fingerprint(pers: np.ndarray, b: dict) -> np.ndarray:
    c = pers[b["y"]:b["y"] + b["h"], b["x"]:b["x"] + b["w"]]
    c = cv2.GaussianBlur(cv2.resize(c, FP_SIZE, interpolation=cv2.INTER_AREA), (3, 3), 0)
    c = c - c.mean()
    return (c / (np.linalg.norm(c) + 1e-9)).astype(np.float32)


def crop(img: np.ndarray, b: dict, pad: int = 4) -> np.ndarray:
    return img[max(0, b["y"] - pad):b["y"] + b["h"] + pad, max(0, b["x"] - pad):b["x"] + b["w"] + pad]


def stroke_ratio(gray: np.ndarray) -> float:
    """Horizontal / vertical stroke energy. CJK glyphs are rich in horizontal
    strokes (>= ~0.9); Latin text is dominated by verticals (0.7-0.87)."""
    g = gray.astype(np.float32)
    gx = np.abs(cv2.Sobel(g, cv2.CV_32F, 1, 0)).sum()
    gy = np.abs(cv2.Sobel(g, cv2.CV_32F, 0, 1)).sum()
    return float(gy / (gx + 1e-6))


def is_ticker(b: dict) -> bool:
    return ((b["cy"] <= TICKER_TOP or b["cy"] >= TICKER_BOTTOM)
            and b["aspect"] >= TICKER_MIN_ASPECT
            and TICKER_H[0] <= b["h"] <= TICKER_H[1]
            and b["w"] >= TICKER_MIN_W
            and TICKER_HV[0] <= b.get("hv", 0) <= TICKER_HV[1])


def opacity(frames: np.ndarray, edges: np.ndarray, pers: np.ndarray, b: dict) -> dict:
    """On-screen fraction and see-through measures for one overlay (see the
    constants above). Works on the box plus a ring around it only."""
    n, H, Wd = frames.shape
    x, y, w, h = b["x"], b["y"], b["w"], b["h"]
    m = pers[y:y + h, x:x + w] >= PERSIST
    pres = edges[:, y:y + h, x:x + w][:, m].mean(1) if m.any() else np.ones(n)
    on = pres >= ON_EDGES
    idx = np.flatnonzero(on) if on.sum() >= 4 else np.arange(n)
    x0, y0, x1, y1 = max(0, x - RING), max(0, y - RING), min(Wd, x + w + RING), min(H, y + h + RING)
    crop_ = frames[idx, y0:y1, x0:x1].astype(np.int16)
    inbox = np.zeros((y1 - y0, x1 - x0), bool)
    inbox[y - y0:y - y0 + h, x - x0:x - x0 + w] = True
    std = crop_.std(0)
    ring_std = float(np.median(std[~inbox])) if (~inbox).any() else 0.0
    var = float(np.percentile(std[inbox], 10)) / (ring_std + 1e-6)
    box_px, ring_px = crop_[:, inbox], crop_[:, ~inbox]
    best = []
    for k, i in enumerate(idx):
        far = np.abs(idx - i) >= REPEAT_GAP
        if not far.any():
            continue
        same_box = (np.abs(box_px[far] - box_px[k]) < 5).mean(1)
        same_ring = (np.abs(ring_px[far] - ring_px[k]) < 5).mean(1) if ring_px.size else 0
        best.append(float((same_box - same_ring).max()))
    repeat = float(np.median(best)) if best else 0.0
    see = var >= SEE_VAR and repeat < SOLID_REPEAT
    return dict(on=round(float(on.mean()), 2), var=round(var, 3), repeat=round(repeat, 3),
                opacity="see-through" if see else "solid")


def analyse_preview(path: str) -> dict:
    """Overlays found in one preview. Each overlay carries its numpy
    fingerprint under "fp" and its median-frame crop under "img"; callers
    drop or save those before serialising."""
    frames = read_frames(path)
    if len(frames) < MIN_FRAMES:
        raise ValueError(f"broken preview: only {len(frames)} frames")
    edges = edge_stack(frames)
    pers = persistence(frames, edges)
    med = np.median(frames, 0).astype(np.uint8)
    blobs = find_blobs(pers)
    for b in blobs:
        b.update(opacity(frames, edges, pers, b))
        img = crop(med, b)
        b["hv"] = round(stroke_ratio(img), 3)
        b["fp"] = fingerprint(pers, b)
        b["img"] = img
    return dict(frames=len(frames), overlays=blobs)


def analyse_job(job: tuple) -> tuple:
    """Process-pool worker: (scene_id, preview path) -> (scene_id, status, overlays|message)."""
    sid, path = job
    try:
        res = analyse_preview(path)
    except ValueError as exc:
        return sid, "broken_preview", str(exc)
    except Exception as exc:  # noqa: BLE001 - one bad file must not stop a library scan
        return sid, "error", f"{type(exc).__name__}: {exc}"[:300]
    for b in res["overlays"]:
        b.pop("img")
    return sid, "ok", res["overlays"]


# ----------------------------------------------------------------- catalog

def same_logo(fa, ba, fb, bb) -> float:
    if abs(ba["cx"] - bb["cx"]) > MATCH_POS or abs(ba["cy"] - bb["cy"]) > MATCH_POS:
        return 0.0
    r = ba["aspect"] / bb["aspect"]
    if not 0.67 < r < 1.5:
        return 0.0
    return float((fa * fb).sum())


class Catalog:
    """Labelled logo templates: catalog.json + one .npy fingerprint each."""

    def __init__(self, cdir: str):
        self.dir = cdir
        self.path = os.path.join(cdir, "catalog.json")
        try:
            with open(self.path, "rb") as fh:
                raw = fh.read()
        except FileNotFoundError:
            raw = b"[]"
        self.version = hashlib.sha1(raw).hexdigest()[:12]
        self.entries = json.loads(raw)
        for e in self.entries:
            e["fps"] = [np.load(os.path.join(cdir, t["fp"])) for t in e["templates"]]

    def match(self, fp, b) -> tuple[dict | None, float]:
        best, score = None, 0.0
        for e in self.entries:
            for t, tf in zip(e["templates"], e["fps"]):
                s = same_logo(fp, b, tf, t["box"])
                if s > score:
                    best, score = e, s
        return (best if score >= MATCH_SIM else None), round(score, 3)

    def label(self, b: dict) -> dict | None:
        """{name, kind, score} for one analysed overlay, or None if unknown."""
        e, s = self.match(b["fp"], b)
        if e:
            return dict(name=e["name"], kind=e["kind"], score=s)
        if is_ticker(b):
            return dict(TICKER_LABEL)
        return None

    def add(self, name: str, kind: str, fp: np.ndarray, box: dict, src: str) -> int:
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {KINDS}")
        os.makedirs(self.dir, exist_ok=True)
        with open(self.path) if os.path.exists(self.path) else _empty() as fh:
            cat = json.load(fh)
        e = next((e for e in cat if e["name"] == name), None)
        if not e:
            e = dict(name=name, kind=kind, templates=[])
            cat.append(e)
        e["kind"] = kind
        safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in name)
        fname = f"{safe}_{src}.npy"
        np.save(os.path.join(self.dir, fname), fp)
        e["templates"].append(dict(fp=fname, box={k: box[k] for k in ("cx", "cy", "aspect", "w", "h")},
                                   src=src))
        with open(self.path, "w") as fh:
            json.dump(cat, fh, indent=1)
        return len(e["templates"])


class _empty:
    def __enter__(self):
        import io
        return io.StringIO("[]")

    def __exit__(self, *a):
        return False


def public(b: dict) -> dict:
    """An overlay without its numpy payloads, safe to json.dumps."""
    return {k: v for k, v in b.items() if k not in ("fp", "img")}
