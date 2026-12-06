"""Audio-to-audio alignment of two copies of one video, for moving subtitles
timed to one copy (the old one, "A") onto another (the new one, "B").

Both copies carry the same soundtrack, re-encoded and maybe cut differently:
a studio intro added or dropped, a scene cut, a bonus clip appended, parts
split or joined. So instead of guessing from speech, every stretch of B is
looked up in A by its sound:

  1. features: both soundtracks as 8 kHz mono -> log energy in BANDS
     frequency bands every HOP seconds, high-passed in time (the level and EQ
     of each encode drop out, the rhythm of the sound stays);
  2. probes: B is cut into PROBE_S windows and each is cross-correlated
     (FFT) against the whole of A; a probe whose best match is clear gives
     one point (b, a);
  3. segments: runs of probes with the same offset a - b are one stretch of
     shared content (a straight line a = (1 + m) b + c, so a slow drift from
     a frame-rate rounding is followed too); the edges between runs are
     found to ~1 s with short windows scored against each run's line;
  4. mapping: a subtitle time on A goes to B through the segment whose A
     range holds it; a time in no segment was cut from B and the cue is
     dropped.

Pure numpy; no scipy. Times are in seconds throughout.
"""
from __future__ import annotations

import math
import subprocess
from dataclasses import dataclass, field
from typing import Iterable, List, Optional, Sequence, Tuple

import numpy as np

RATE = 8000          # Hz, audio decoded for matching
N_FFT = 512          # 64 ms analysis window
HOP_SAMPLES = 320    # 40 ms between feature frames
HOP = HOP_SAMPLES / RATE
BANDS = 20           # log-spaced bands, F_LO..F_HI
F_LO, F_HI = 150.0, 3800.0
SMOOTH_S = 1.0       # moving-average length removed from each band (high-pass)

PROBE_S = 30.0       # probe window of B
MIN_SCORE = 0.30     # normalised correlation a probe must reach
MAX_RIVAL = 0.80     # the best rival peak (>RIVAL_GAP away) must be below this x best
RIVAL_GAP = 2.0      # seconds
SAME_OFFSET = 0.6    # s: probes this close in offset are one run (plus drift)
FINE_S = 4.0         # window for locating segment edges
FINE_STEP = 1.0
FINE_SCORE = 0.25
EDGE_SLACK = 20.0    # s: a cue this close past a segment's edge still follows it

# A usable alignment: enough of B found in A, and found clearly
MIN_GOOD_PROBES = 5
MIN_GOOD_SHARE = 0.4  # of B's non-silent probes that A's length could fill


# ---------------------------------------------------------------- decoding

def decode_audio(path: str, ffmpeg: str = "ffmpeg", start: Optional[float] = None,
                 duration: Optional[float] = None) -> np.ndarray:
    """The first audio stream of `path` as mono float32 at RATE."""
    cmd = [ffmpeg, "-nostdin", "-v", "error"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", path]
    if duration is not None:
        cmd += ["-t", f"{duration:.3f}"]
    # Sample n must be at time n/RATE on the player's clock, which follows the
    # timestamps: a gap in them (Jasna's outputs have ~2 s of them over 2.5 h)
    # is filled with silence instead of closing up, and audio that starts
    # late is padded from 0.
    cmd += ["-map", "0:a:0", "-vn", "-sn", "-dn", "-af", "aresample=async=1:first_pts=0",
            "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg could not read the audio of {path}: "
                           f"{proc.stderr.decode('utf-8', 'replace').strip()[-300:]}")
    return np.frombuffer(proc.stdout, dtype="<i2").astype(np.float32) / 32768.0


# ---------------------------------------------------------------- features

def _band_matrix() -> np.ndarray:
    freqs = np.fft.rfftfreq(N_FFT, 1.0 / RATE)
    edges = np.geomspace(F_LO, F_HI, BANDS + 1)
    m = np.zeros((BANDS, freqs.size), dtype=np.float32)
    for i in range(BANDS):
        m[i, (freqs >= edges[i]) & (freqs < edges[i + 1])] = 1.0
    return m


_BANDS = _band_matrix()
_WINDOW = np.hanning(N_FFT).astype(np.float32)


def band_energies(audio: np.ndarray) -> np.ndarray:
    """log band energy, shape (BANDS, frames), frame i centred at i*HOP."""
    n = 1 + max(0, (audio.size - N_FFT) // HOP_SAMPLES)
    out = np.empty((BANDS, n), dtype=np.float32)
    chunk = 20000                     # frames per block, bounds memory
    for s in range(0, n, chunk):
        e = min(n, s + chunk)
        idx = (np.arange(s, e) * HOP_SAMPLES)[:, None] + np.arange(N_FFT)[None, :]
        idx = np.minimum(idx, audio.size - 1)
        frames = audio[idx] * _WINDOW
        power = np.abs(np.fft.rfft(frames, axis=1)) ** 2
        out[:, s:e] = (power @ _BANDS.T).T
    return np.log(out + 1e-7)


def _moving_average(x: np.ndarray, width: int) -> np.ndarray:
    c = np.cumsum(np.pad(x, ((0, 0), (width // 2 + 1, width - width // 2 - 1)), mode="edge"), axis=1)
    return (c[:, width:] - c[:, :-width]) / width


def features(audio: np.ndarray) -> np.ndarray:
    """High-passed, standardised band energies (BANDS, frames). Silence and
    near-silence are zeroed so they cannot match anything."""
    if audio.size < N_FFT:
        return np.zeros((BANDS, 0), dtype=np.float32)
    lg = band_energies(audio)
    width = max(3, int(round(SMOOTH_S / HOP)))
    hp = lg - _moving_average(lg, width)
    sd = hp.std(axis=1, keepdims=True) + 1e-6
    hp = np.clip(hp / sd, -3.0, 3.0)
    loud = lg.max(axis=0)
    quiet = loud < (np.percentile(loud, 99) - 9.0)      # ~40 dB under the loud parts
    hp[:, quiet] = 0.0
    return hp.astype(np.float32)


# ---------------------------------------------------------------- matching

@dataclass
class Probe:
    b: float          # start of the probe window in B
    a: float          # where it starts in A (best match)
    score: float
    rival: float      # best score > RIVAL_GAP away

    @property
    def offset(self) -> float:
        return self.a - self.b


class Matcher:
    """Cross-correlation of windows of B against the whole of A."""

    def __init__(self, fa: np.ndarray, max_window: int):
        self.fa = fa
        self.n = fa.shape[1]
        self.nfft = 1 << int(math.ceil(math.log2(self.n + max_window + 1)))
        self.FA = np.fft.rfft(fa, self.nfft, axis=1)
        energy = (fa.astype(np.float64) ** 2).sum(axis=0)
        self.cum = np.concatenate([[0.0], np.cumsum(energy)])

    def scores(self, win: np.ndarray) -> np.ndarray:
        """Normalised correlation of `win` (BANDS, L) at every lag of A."""
        L = win.shape[1]
        if L == 0 or L > self.n:
            return np.zeros(0)
        P = np.fft.rfft(win[:, ::-1], self.nfft, axis=1)
        full = np.fft.irfft((self.FA * P).sum(axis=0), self.nfft)
        corr = full[L - 1:self.n]                       # lag 0 .. n-L
        a_energy = self.cum[L:self.n + 1] - self.cum[:self.n - L + 1]
        p_norm = math.sqrt(float((win.astype(np.float64) ** 2).sum()))
        if p_norm < 1e-6:
            return np.zeros(corr.size)
        return corr / (p_norm * np.sqrt(np.maximum(a_energy, 1e-9)))

    def score_at(self, win: np.ndarray, lag: float, search: int = 2) -> float:
        """Best normalised correlation of `win` within +-search frames of lag."""
        L = win.shape[1]
        p_norm = math.sqrt(float((win.astype(np.float64) ** 2).sum()))
        if L == 0 or p_norm < 1e-6:
            return 0.0
        best = 0.0
        centre = int(round(lag))
        for k in range(centre - search, centre + search + 1):
            if k < 0 or k + L > self.n:
                continue
            seg = self.fa[:, k:k + L]
            den = p_norm * math.sqrt(float((seg.astype(np.float64) ** 2).sum()))
            if den > 1e-9:
                best = max(best, float((seg * win).sum()) / den)
        return best


def probe(matcher: Matcher, fb: np.ndarray, start_frame: int, length: int) -> Optional[Probe]:
    win = fb[:, start_frame:start_frame + length]
    if win.shape[1] < length // 2 or not np.any(win):
        return None
    if np.count_nonzero(np.any(win, axis=0)) < win.shape[1] * 0.4:     # mostly silent
        return None
    s = matcher.scores(win)
    if s.size == 0:
        return None
    k = int(np.argmax(s))
    best = float(s[k])
    gap = int(RIVAL_GAP / HOP)
    masked = s.copy()
    masked[max(0, k - gap):k + gap + 1] = -1.0
    rival = float(masked.max()) if masked.size else 0.0
    # sub-frame peak by a parabola through the three samples around it
    frac = 0.0
    if 0 < k < s.size - 1:
        y0, y1, y2 = s[k - 1], s[k], s[k + 1]
        den = y0 - 2 * y1 + y2
        if den < 0:
            frac = float(np.clip(0.5 * (y0 - y2) / den, -0.5, 0.5))
    return Probe(b=start_frame * HOP, a=(k + frac) * HOP, score=best, rival=rival)


def good(p: Optional[Probe]) -> bool:
    return p is not None and p.score >= MIN_SCORE and p.rival < MAX_RIVAL * p.score


# ---------------------------------------------------------------- segments

@dataclass
class Segment:
    """B [b0, b1) shows A at a = b + offset + drift * (b - b0)."""
    b0: float
    b1: float
    offset: float
    drift: float = 0.0
    probes: int = 0
    score: float = 0.0

    def a_of(self, b: float) -> float:
        return b + self.offset + self.drift * (b - self.b0)

    def b_of(self, a: float) -> float:
        return self.b0 + (a - self.b0 - self.offset) / (1.0 + self.drift)

    @property
    def a0(self) -> float:
        return self.a_of(self.b0)

    @property
    def a1(self) -> float:
        return self.a_of(self.b1)


def runs(probes: Sequence[Probe]) -> List[List[Probe]]:
    """Consecutive good probes with one offset (a slow drift allowed)."""
    out: List[List[Probe]] = []
    for p in probes:
        if out:
            last = out[-1][-1]
            tol = SAME_OFFSET + 0.003 * (p.b - last.b)
            if abs(p.offset - last.offset) <= tol:
                out[-1].append(p)
                continue
        out.append([p])
    # a lone probe between two runs that agree with each other is noise
    cleaned: List[List[Probe]] = []
    for i, r in enumerate(out):
        if len(r) == 1 and 0 < i < len(out) - 1:
            prev, nxt = out[i - 1][-1], out[i + 1][0]
            if abs(prev.offset - nxt.offset) <= SAME_OFFSET + 0.003 * (nxt.b - prev.b):
                continue
        if cleaned and len(r) >= 1:
            last = cleaned[-1][-1]
            if abs(r[0].offset - last.offset) <= SAME_OFFSET + 0.003 * (r[0].b - last.b):
                cleaned[-1].extend(r)
                continue
        cleaned.append(list(r))
    return cleaned


def fit(run: Sequence[Probe], b0: float) -> Tuple[float, float]:
    """(offset at b0, drift) by least squares; drift only over a long run."""
    bs = np.array([p.b for p in run])
    ds = np.array([p.offset for p in run])
    if len(run) >= 4 and bs[-1] - bs[0] >= 600:
        m, c = np.polyfit(bs - b0, ds, 1)
        # a drift beyond 0.5% is not a rounding: keep it constant
        if abs(m) <= 0.005:
            return float(c), float(m)
    return float(np.median(ds)), 0.0


@dataclass
class Alignment:
    segments: List[Segment]
    probes: List[Probe] = field(default_factory=list)
    good_probes: int = 0
    dur_a: float = 0.0
    dur_b: float = 0.0
    n_probes: int = 0
    read_b: float = 0.0      # seconds of B's audio read

    def map_time(self, t: float, prefer: Optional[Segment] = None, slack: float = 0.5
                 ) -> Tuple[Optional[float], Optional[Segment]]:
        """B time for A time t, and the segment used; (None, None) if cut."""
        cands = [s for s in self.segments if s.a0 - slack <= t <= s.a1 + slack]
        if not cands:
            # just past a segment's edge, where the edge search stopped early
            # (a quiet stretch): follow that segment while it lands in B
            # between segments, never inside another one
            near = [s for s in self.segments if min(abs(t - s.a0), abs(t - s.a1)) <= EDGE_SLACK]
            for s in sorted(near, key=lambda s: min(abs(t - s.a0), abs(t - s.a1))):
                b = s.b_of(t)
                if 0.0 <= b <= self.dur_b and not any(o.b0 <= b < o.b1 for o in self.segments if o is not s):
                    return b, s
            return None, None
        if prefer is not None and prefer in cands:
            seg = prefer
        else:
            inside = [s for s in cands if s.a0 <= t <= s.a1] or cands
            seg = max(inside, key=lambda s: s.b1 - s.b0)
        return seg.b_of(t), seg

    def cue_mapper(self):
        """(start, end) on A -> on B, or None for a cue whose moment was cut.
        A cue goes where its start went and its end follows the same
        stretch, so a cue never spans a cut."""
        def mapper(s: float, e: float) -> Optional[Tuple[float, float]]:
            b, seg = self.map_time(s)
            if b is None:
                b2, seg = self.map_time(e)
                if b2 is None:
                    return None
                b = seg.b_of(s)
            eb = seg.b_of(e)
            if eb <= 0 or b >= self.dur_b:
                return None
            b = max(0.0, b)
            return b, max(b + 0.05, min(eb, self.dur_b))
        return mapper

    def coverage_a(self) -> float:
        """Share of A that lands somewhere in B."""
        if self.dur_a <= 0:
            return 0.0
        spans = sorted((max(0.0, s.a0), min(self.dur_a, s.a1)) for s in self.segments)
        total, end = 0.0, -1.0
        for x0, x1 in spans:
            x0 = max(x0, end)
            if x1 > x0:
                total += x1 - x0
                end = x1
        return total / self.dur_a

    def problem(self) -> Optional[str]:
        """Why this alignment should not be trusted, or None."""
        if not self.segments or self.good_probes < MIN_GOOD_PROBES:
            return f"only {self.good_probes} stretch(es) of the new copy were found in the old one"
        could = self.matchable_probes()
        share = self.good_probes / could
        if share < MIN_GOOD_SHARE:
            of = (f"{self.n_probes}" if could >= self.n_probes
                  else f"the ~{could:.0f} (of {self.n_probes}) the old copy's length could fill")
            return (f"only {self.good_probes} of {of} stretches of the new copy were found in "
                    f"the old one ({share:.0%}): not the same recording?")
        return None

    def matchable_probes(self) -> float:
        """B's probes that A could match at all: when B is longer, A fills at
        most dur_a of it (the old copy was a short version; the rest of B is
        footage A never had, which says nothing against the match)."""
        frac = min(1.0, self.dur_a / self.dur_b) if self.dur_a > 0 and self.dur_b > 0 else 1.0
        return max(1.0, self.n_probes * frac)

    def summary(self) -> str:
        parts = [f"B {fmt(s.b0)}-{fmt(s.b1)} = A{s.offset:+.2f}s"
                 + (f" ({s.drift * 3600:+.1f}s/h)" if s.drift else "") for s in self.segments]
        return "; ".join(parts) or "no match"


def fmt(t: float) -> str:
    t = max(0.0, t)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{int(t % 60):02d}"


def _edge(matcher: Matcher, fb: np.ndarray, left: Segment, right: Segment, lo: float, hi: float
          ) -> Tuple[float, float]:
    """Where `left` ends and `right` starts, both within [lo, hi] of B:
    short windows scored against each line. Returns (left.b1, right.b0);
    content between them matches neither."""
    L = int(FINE_S / HOP)
    marks = []
    b = lo
    while b + FINE_S <= hi + 1e-6:
        win = fb[:, int(b / HOP):int(b / HOP) + L]
        if win.shape[1] == L and np.count_nonzero(np.any(win, axis=0)) >= L * 0.4:
            sl = matcher.score_at(win, left.a_of(b) / HOP)
            sr = matcher.score_at(win, right.a_of(b) / HOP)
            marks.append((b, sl, sr))
        b += FINE_STEP
    if not marks:
        mid = (lo + hi) / 2
        return mid, mid
    # the split point that best explains the windows: left before, right after
    best_k, best_v = 0, -1e9
    for k in range(len(marks) + 1):
        v = sum(m[1] for m in marks[:k]) + sum(m[2] for m in marks[k:])
        if v > best_v:
            best_k, best_v = k, v
    left_end = lo
    for m in marks[:best_k]:
        if m[1] >= FINE_SCORE:
            left_end = m[0] + FINE_S
    right_start = hi
    for m in reversed(marks[best_k:]):
        if m[2] >= FINE_SCORE:
            right_start = m[0]
    if not any(m[1] >= FINE_SCORE for m in marks[:best_k]):
        left_end = marks[best_k - 1][0] + FINE_S if best_k else lo
    if not any(m[2] >= FINE_SCORE for m in marks[best_k:]):
        right_start = marks[best_k][0] if best_k < len(marks) else hi
    left_end = min(left_end, hi)
    right_start = max(right_start, left_end if right_start < left_end else right_start)
    return left_end, max(right_start, left_end)


class FullB:
    """B decoded whole."""

    def __init__(self, audio: np.ndarray):
        self.dur = audio.size / RATE
        self.fb = features(audio)
        self.read = self.dur

    def probe_starts(self, length: int) -> Iterable[int]:
        return range(0, max(1, self.fb.shape[1] - length // 2), length)

    def densify(self, lo: float, hi: float) -> None:
        pass


class SparseB:
    """B read in windows: one PROBE_S window every `step` seconds, and the
    stretches around a change of offset in full once one is found. For a
    copy that is slow to read whole (the PikPak mount: ~3 min for 5 GB,
    while 8 windows at once take ~6 s).

    `fetch(start, duration)` returns B's audio from `start` (player clock).
    Unread stretches are silence, which matches nothing."""

    MARGIN = 1.0      # s read either side of a window, so the high-pass settles

    def __init__(self, dur: float, fetch, step: float = 120.0, workers: int = 8):
        self.dur, self.fetch, self.workers = dur, fetch, workers
        self.audio = np.zeros(int(dur * RATE) + 1, dtype=np.float32)
        self.known: List[Tuple[float, float]] = []
        self.starts = [float(t) for t in np.arange(0.0, max(dur - 5.0, 0.0) + 1e-6, step)]
        self._fb: Optional[np.ndarray] = None
        self.read = 0.0
        self._get([(max(0.0, t - self.MARGIN), min(dur, t + PROBE_S + self.MARGIN)) for t in self.starts])

    def _get(self, spans: List[Tuple[float, float]]) -> None:
        from concurrent.futures import ThreadPoolExecutor
        spans = [(a, b) for a, b in spans if b - a > 0.5]
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            for (a, b), audio in zip(spans, pool.map(lambda sp: self.fetch(sp[0], sp[1] - sp[0]), spans)):
                i = int(round(a * RATE))
                n = min(audio.size, self.audio.size - i, int(round((b - a) * RATE)))
                if n > 0:
                    self.audio[i:i + n] = audio[:n]
                self.known.append((a, b))
                self.read += b - a
        self._fb = None

    @property
    def fb(self) -> np.ndarray:
        if self._fb is None:
            self._fb = features(self.audio)
        return self._fb

    def probe_starts(self, length: int) -> Iterable[int]:
        return [int(round(t / HOP)) for t in self.starts]

    def densify(self, lo: float, hi: float, chunk: float = 60.0) -> None:
        """Read whatever of [lo, hi] is not read yet."""
        lo, hi = max(0.0, lo - self.MARGIN), min(self.dur, hi + self.MARGIN)
        gaps, t = [], lo
        for a, b in sorted(self.known):
            if b <= t or a >= hi:
                continue
            if a > t:
                gaps.append((t, a))
            t = max(t, b)
        if t < hi:
            gaps.append((t, hi))
        spans = []
        for a, b in gaps:
            while a < b:
                spans.append((a, min(b, a + chunk)))
                a += chunk
        if spans:
            self._get(spans)


def align(audio_a: np.ndarray, audio_b, log=None) -> Alignment:
    """Where each stretch of B comes from in A. `audio_b` is B's whole
    soundtrack, or a SparseB."""
    src = audio_b if isinstance(audio_b, SparseB) else FullB(audio_b)
    fa = features(audio_a)
    dur_a, dur_b = audio_a.size / RATE, src.dur
    L = int(PROBE_S / HOP)
    matcher = Matcher(fa, L)
    probes: List[Probe] = []
    fb = src.fb
    for start in src.probe_starts(L):
        p = probe(matcher, fb, start, L)
        if p is not None:
            probes.append(p)
    ok = [p for p in probes if good(p)]
    if log:
        log(f"{len(ok)} of {len(probes)} probes matched")
    segs: List[Segment] = []
    for r in runs(ok):
        b0 = r[0].b
        c, m = fit(r, b0)
        segs.append(Segment(b0=b0, b1=r[-1].b + PROBE_S, offset=c, drift=m, probes=len(r),
                            score=float(np.median([p.score for p in r]))))
    # edges between neighbouring segments, from short windows (a sparse B
    # reads the stretch between them first)
    bounds = []
    for i in range(len(segs) - 1):
        left, right = segs[i], segs[i + 1]
        lo = max(left.b0, left.b1 - PROBE_S - FINE_S)
        hi = min(right.b1, right.b0 + PROBE_S + FINE_S)
        bounds.append((lo, hi))
        if hi > lo:
            src.densify(lo, hi)
    fb = src.fb
    for i, (lo, hi) in enumerate(bounds):
        left, right = segs[i], segs[i + 1]
        if hi <= lo:
            continue
        e1, e2 = _edge(matcher, fb, left, right, lo, hi)
        # keep the fitted origin: move b0 with the offset recomputed
        new_b0 = max(e2, left.b0)
        right.offset = right.a_of(new_b0) - new_b0
        right.b0 = new_b0
        left.b1 = max(left.b0, min(e1, right.b0))
    # the ends: the first segment reaches back to B's start and the last to
    # its end, as far as A has sound there (an extra intro in B maps before
    # A's start, which no cue uses)
    if segs:
        first, last = segs[0], segs[-1]
        if first.b0 > 0:
            first.offset = first.a_of(0.0) - 0.0
            first.b0 = 0.0
        last.b1 = max(last.b1, dur_b)
        for s in segs:
            s.b1 = min(s.b1, dur_b)
    segs = [s for s in segs if s.b1 > s.b0]
    return Alignment(segs, probes, len(ok), dur_a, dur_b, n_probes=len(probes), read_b=src.read)


# ---------------------------------------------------------------- cache

def to_dict(al: Alignment) -> dict:
    return {"segments": [[s.b0, s.b1, s.offset, s.drift, s.probes, s.score] for s in al.segments],
            "good": al.good_probes, "probes": al.n_probes, "dur_a": al.dur_a, "dur_b": al.dur_b}


def from_dict(d: dict) -> Alignment:
    segs = [Segment(b0=x[0], b1=x[1], offset=x[2], drift=x[3], probes=int(x[4]), score=x[5]) for x in d["segments"]]
    return Alignment(segs, [], int(d["good"]), float(d["dur_a"]), float(d["dur_b"]), n_probes=int(d["probes"]))
