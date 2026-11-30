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

# ticker rule (CJK ad band at the frame edge). Known tickers: 32 of 33 caught.
# Bold Latin studio URLs can also pass; catalog them as studio and the
# catalog match wins.
TICKER_EDGE = 0.07         # centre within this fraction of the top or bottom
TICKER_MIN_ASPECT = 7.0
TICKER_H = (14, 30)        # px at 640 wide; Tokyo-Hot style copyright lines are 10-12
TICKER_MIN_W = 130
TICKER_HV = (0.9, 3.0)     # horizontal/vertical stroke energy: CJK >= 0.9, Latin 0.7-0.87,
                           # >3 is a ruled line, not text

TICKER_LABEL = {"name": "Possible ticker", "kind": "ticker", "score": None}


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


def persistence(frames: np.ndarray) -> np.ndarray:
    acc = np.zeros(frames.shape[1:], np.float32)
    for f in frames:
        gx = cv2.Sobel(f, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(f, cv2.CV_32F, 0, 1, ksize=3)
        e = cv2.magnitude(gx, gy)
        acc += e > max(np.percentile(e, EDGE_PCTL), EDGE_FLOOR)
    return acc / len(frames)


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
    return ((b["cy"] <= TICKER_EDGE or b["cy"] >= 1 - TICKER_EDGE)
            and b["aspect"] >= TICKER_MIN_ASPECT
            and TICKER_H[0] <= b["h"] <= TICKER_H[1]
            and b["w"] >= TICKER_MIN_W
            and TICKER_HV[0] <= b.get("hv", 0) <= TICKER_HV[1])


def analyse_preview(path: str) -> dict:
    """Overlays found in one preview. Each overlay carries its numpy
    fingerprint under "fp" and its median-frame crop under "img"; callers
    drop or save those before serialising."""
    frames = read_frames(path)
    if len(frames) < MIN_FRAMES:
        raise ValueError(f"broken preview: only {len(frames)} frames")
    pers = persistence(frames)
    med = np.median(frames, 0).astype(np.uint8)
    blobs = find_blobs(pers)
    for b in blobs:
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
