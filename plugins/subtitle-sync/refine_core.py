"""Line-by-line refinement of a carried subtitle (the "hybrid").

align_core finds the stretches the two copies share and gives every cue an
offset from the stretch it falls in. That is right for big shifts, cuts and
reordered parts, but within a stretch it is one straight line: a cue can be
a second off where the old copy's timing wanders (an AVI with jitter), and a
few seconds off right at a short cut, where the edge was only found to ~1 s.

Here each line is looked up again, in the waveform itself, near where the
alignment put it: the method of Sushi (github.com/tp7/Sushi), ported to numpy.

  1. lines are grouped as Sushi does: a line under MAX_TS_DURATION joins its
     neighbours closer than MAX_TS_DISTANCE; a line with the same start and
     end as an earlier one, or of zero length, follows that one;
  2. a group's audio on A (its first start to its last end) is searched for
     on B within +-window of the time the alignment gives, by normalised
     squared difference (OpenCV's TM_SQDIFF_NORMED); the result is kept only
     when the group's two halves land at the same place too, else the
     alignment's time stands;
  3. lines at either end with an implausible match follow the nearest good
     one, and every shift is median-filtered over SMOOTH_RADIUS lines each
     side (a median keeps a step at a cut sharp).

A cue the alignment drops (its moment was cut) is dropped here too.

Audio is 12 kHz mono, normalised as Sushi does (clipped at 3x the median of
each sign, scaled to 0..1) and stored as uint8: a 4 h copy is ~170 MB.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

import numpy as np

import align_core as ac
import subs_core as sc

RATE = 12000
WINDOW = 8.0              # s either side of the alignment's time (3 s missed 5-7 s errors at short cuts)
AGREE = 0.1               # s: the halves must land this close to the whole
MAX_TS_DURATION = 0.417   # s: a line this short is grouped with its neighbours
MAX_TS_DISTANCE = 0.417
SMOOTH_RADIUS = 3
FALLBACK_DIFF = 0.5       # match score given to a line that keeps the alignment's time


# ---------------------------------------------------------------- audio

def decode_pcm(path: str, ffmpeg: str = "ffmpeg", rate: int = RATE) -> np.ndarray:
    """The first audio stream as mono int16 at `rate`, on the player's clock
    (as align_core.decode_audio)."""
    cmd = [ffmpeg, "-nostdin", "-v", "error", "-i", path, "-map", "0:a:0", "-vn", "-sn", "-dn",
           "-af", "aresample=async=1:first_pts=0", "-ac", "1", "-ar", str(rate), "-f", "s16le", "-"]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg could not read the audio of {path}: "
                           f"{proc.stderr.decode('utf-8', 'replace').strip()[-300:]}")
    return np.frombuffer(proc.stdout, dtype="<i2")


class Track:
    """A soundtrack ready for matching."""

    def __init__(self, pcm: np.ndarray, rate: int = RATE):
        self.rate = rate
        self.dur = pcm.size / rate
        sample = pcm[::16].astype(np.float32) if pcm.size else np.zeros(1, np.float32)
        pos, neg = sample[sample >= 0], sample[sample <= 0]
        hi = float(np.median(pos)) * 3 if pos.size else 1.0
        lo = float(np.median(neg)) * 3 if neg.size else -1.0
        if hi - lo <= 0:
            hi, lo = 1.0, -1.0
        self.data = np.empty(pcm.size, dtype=np.uint8)
        step = rate * 600
        for i in range(0, pcm.size, step):
            x = np.clip(pcm[i:i + step].astype(np.float32), lo, hi)
            self.data[i:i + step] = ((x - lo) / (hi - lo) * 255.0 + 0.5).astype(np.uint8)

    def get(self, start: float, end: float) -> np.ndarray:
        i, j = max(0, int(start * self.rate)), max(0, int(end * self.rate))
        return self.data[i:j].astype(np.float32) / 255.0

    def find(self, pattern: np.ndarray, center: float, window: float) -> Tuple[float, float]:
        """(difference, time) of the best match of `pattern` starting within
        center +- window. Difference: sum((T-I)^2) / sqrt(sum T^2 * sum I^2)."""
        n = pattern.size
        start = min(max(center - window, 0.0), self.dur)
        end = min(max(center + window, 0.0), self.dur)
        i0 = int(start * self.rate)
        region = self.data[i0:int(end * self.rate) + n].astype(np.float32) / 255.0
        if n == 0 or region.size < n:
            return 1.0, center
        size = 1 << int(np.ceil(np.log2(region.size + n)))
        corr = np.fft.irfft(np.fft.rfft(region, size) * np.conj(np.fft.rfft(pattern, size)), size)
        m = region.size - n + 1
        corr = corr[:m]
        c2 = np.concatenate(([0.0], np.cumsum(region.astype(np.float64) ** 2)))
        ii = c2[n:n + m] - c2[:m]
        tt = float(np.dot(pattern, pattern))
        den = np.sqrt(np.maximum(tt * ii, 1e-12))
        res = (tt + ii - 2.0 * corr) / den
        k = int(np.argmin(res))
        return float(res[k]), start + k / self.rate


# ---------------------------------------------------------------- lines

@dataclass
class _Line:
    cue: sc.Cue
    start: float
    end: float
    link: Optional["_Line"] = None
    shift: float = 0.0
    diff: float = 1.0

    def root(self) -> "_Line":
        x = self
        while x.link is not None:
            x = x.link
        return x


def _groups(lines: List[_Line]) -> List[List[_Line]]:
    last = None
    for i, ln in enumerate(lines):
        if ln.end <= ln.start:
            ln.link = lines[i + 1] if i + 1 < len(lines) else last
            continue
        twin = None
        for prev in reversed(lines[:i]):
            if prev.start != ln.start:
                break
            if prev.link is None and prev.end == ln.end:
                twin = prev
                break
        if twin is not None:
            ln.link = twin
        else:
            last = ln
    free = [ln for ln in lines if ln.link is None]
    groups: List[List[_Line]] = []
    done = set()
    for i, ln in enumerate(free):
        if i in done:
            continue
        done.add(i)
        if ln.end - ln.start > MAX_TS_DURATION:
            groups.append([ln])
            continue
        g, g_end, j = [ln], ln.end, i + 1
        while j < len(free) and abs(g_end - free[j].start) < MAX_TS_DISTANCE:
            if free[j].end - free[j].start <= MAX_TS_DURATION:
                done.add(j)
                g.append(free[j])
                g_end = max(g_end, free[j].end)
            j += 1
        groups.append(g)
    # a group inside an earlier group follows it
    out: List[List[_Line]] = []
    for idx, g in enumerate(groups):
        outer = next((o for o in reversed(groups[:idx]) if o[0].start <= g[0].start and o[-1].end >= g[-1].end
                      and o[0].link is None), None)
        if outer is not None:
            for ln in g:
                ln.link = outer[0]
        else:
            out.append(g)
    return out


def _fix_borders(lines: List[_Line]) -> int:
    """Lines at either end whose match is implausible (Sushi: outside 0.2-5x
    the typical difference) follow the first plausible one."""
    diffs = [ln.root().diff for ln in lines]
    if not diffs:
        return 0
    median = float(np.median(diffs))
    fixed = 0
    for seq in (lines, list(reversed(lines))):
        limit = min(float(np.median([ln.root().diff for ln in seq[:10]])), median)
        if not np.isfinite(limit) or limit <= 0:
            continue
        broken = []
        for ln in seq:
            r = ln.root().diff / limit
            if not np.isfinite(r) or not 0.2 < r < 5:
                broken.append(ln)
                continue
            for x in broken:
                if x.root() is not ln.root():
                    x.link = ln
            fixed += len(broken)
            break
    return fixed


def _median_filter(values: Sequence[float], radius: int) -> List[float]:
    n = len(values)
    if n == 0 or radius <= 0:
        return list(values)
    v = np.asarray(values, dtype=np.float64)
    return [float(np.median(v[max(0, i - radius):i + radius + 1])) for i in range(n)]


Times = List[Optional[Tuple[float, float]]]


def apply_times(sub: sc.SubFile, times: Times) -> Tuple[sc.SubFile, int]:
    """`sub` with each cue at its time in `times` (None drops it)."""
    out = sc.SubFile(sub.kind, list(sub.header), [], sub.encoding, sub.newline)
    dropped = 0
    for c, t in zip(sub.cues, times):
        if t is None:
            dropped += 1
        else:
            out.cues.append(sc.Cue(t[0], t[1], c.body, c.ident, c.tail))
    out.cues.sort(key=lambda c: c.start)
    return out, dropped


def refine_times(sub: sc.SubFile, al: ac.Alignment, a: Track, b: Track, window: float = WINDOW
                 ) -> Tuple[Times, dict]:
    """Per cue of `sub` (timed to A), its (start, end) on B, or None where the
    alignment says its moment was cut. Returns (times, stats)."""
    mapper = al.cue_mapper()
    times: Times = [None] * len(sub.cues)
    kept: List[_Line] = []
    index = {}
    for i, c in enumerate(sub.cues):
        if mapper(c.start, c.end) is not None:
            ln = _Line(c, c.start, c.end)
            index[id(ln)] = i
            kept.append(ln)
    kept.sort(key=lambda ln: ln.start)
    stats = {"groups": 0, "refined": 0, "kept": 0}
    for g in _groups(kept):
        stats["groups"] += 1
        t, t_end = g[0].start, max(ln.end for ln in g)
        bt, seg = al.map_time(t)
        if bt is None:
            _, seg = al.map_time(t_end)
            bt = seg.b_of(t) if seg is not None else t
        shift, diff = bt - t, FALLBACK_DIFF
        pat = a.get(t, t_end)
        if pat.size >= 4:
            d, new = b.find(pat, bt, window)
            half = pat.size // 2
            roff = half / a.rate
            lt = b.find(pat[:half], bt, window)[1]
            rt = b.find(pat[half:], bt + roff, window)[1] - roff
            if abs(lt - rt) <= AGREE and abs(new - lt) <= AGREE:
                shift, diff = new - t, d
        stats["kept" if diff == FALLBACK_DIFF else "refined"] += 1
        for ln in g:
            ln.shift, ln.diff = shift, diff
    stats["borders"] = _fix_borders(kept)
    free = [ln for ln in kept if ln.link is None]
    for ln, s in zip(free, _median_filter([ln.shift for ln in free], SMOOTH_RADIUS)):
        ln.shift = s
    for ln in kept:
        s = ln.root().shift
        start, end = ln.start + s, ln.end + s
        if end <= 0 or start >= b.dur:
            continue
        start = max(0.0, start)
        times[index[id(ln)]] = (start, max(start + 0.05, min(end, b.dur)))
    return times, stats


def refine(sub: sc.SubFile, al: ac.Alignment, a: Track, b: Track, window: float = WINDOW
           ) -> Tuple[sc.SubFile, int, dict]:
    """`sub` moved to B line by line: (file, dropped, stats)."""
    times, stats = refine_times(sub, al, a, b, window)
    out, dropped = apply_times(sub, times)
    return out, dropped, stats


def needs_refining(al: ac.Alignment) -> bool:
    """Worth the full read: the copies differ by more than one straight
    offset. In the 2026-12-05 test the one-stretch pairs gained nothing."""
    return len(al.segments) > 1
