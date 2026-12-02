"""Subtitle files and sidecars, without Stash: reading SRT / WebVTT / ASS,
moving their cues to another timeline, merging the parts of a multi-file
copy and splitting by the parts of another, and finding the subtitle
sidecars that belong to a video."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

SUB_EXTS = (".srt", ".vtt", ".ass", ".ssa")
VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".wmv", ".mov", ".m4v", ".mpg", ".mpeg", ".ts", ".m2ts", ".flv", ".webm",
              ".rmvb", ".rm", ".asf", ".divx", ".3gp", ".ogm", ".vob", ".iso"}

TIMING = re.compile(r"^\s*((?:\d+:)?\d{1,2}:\d{2}[.,]\d{1,3})\s*-->\s*((?:\d+:)?\d{1,2}:\d{2}[.,]\d{1,3})(.*)$")
ASS_EVENT = re.compile(r"^(Dialogue|Comment)\s*:\s*(.*)$", re.IGNORECASE)


# ---------------------------------------------------------------- text

def decode(raw: bytes) -> Tuple[str, str]:
    """(text, encoding to write it back with)."""
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16"), "utf-16"
    for enc in ("utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8", "cp932"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1"), "latin-1"


def secs(stamp: str) -> float:
    parts = stamp.strip().replace(",", ".").split(":")
    h, m, s = ["0"] * (3 - len(parts)) + parts
    return int(h) * 3600 + int(m) * 60 + float(s)


def stamp(t: float, sep: str) -> str:
    ms = max(0, int(round(t * 1000)))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def ass_stamp(t: float) -> str:
    cs = max(0, int(round(t * 100)))
    h, cs = divmod(cs, 360_000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


# ---------------------------------------------------------------- model

@dataclass
class Cue:
    start: float
    end: float
    body: List[str]                  # SRT/VTT: text lines; ASS: [fields before, fields after the times]
    ident: Optional[str] = None      # VTT cue id (kept), SRT number (renumbered)
    tail: str = ""                   # SRT/VTT settings after the end time


@dataclass
class SubFile:
    kind: str                        # "srt" | "vtt" | "ass"
    header: List[str] = field(default_factory=list)    # VTT/ASS lines before the cues
    cues: List[Cue] = field(default_factory=list)
    encoding: str = "utf-8"
    newline: str = "\n"


def kind_of(name: str) -> str:
    ext = os.path.splitext(name)[1].lower()
    return {".srt": "srt", ".vtt": "vtt", ".ass": "ass", ".ssa": "ass"}.get(ext, "")


def parse(raw: bytes, kind: str) -> SubFile:
    text, enc = decode(raw)
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    sub = SubFile(kind=kind, encoding=enc, newline=nl)
    if kind == "ass":
        for line in lines:
            m = ASS_EVENT.match(line)
            if m:
                fields = m.group(2).split(",", 9)
                if len(fields) >= 3:
                    try:
                        s, e = secs(fields[1]), secs(fields[2])
                    except ValueError:
                        sub.header.append(line)
                        continue
                    sub.cues.append(Cue(s, e, [m.group(1) + ": " + fields[0], ",".join(fields[3:])]))
                    continue
            if not sub.cues:
                sub.header.append(line)
            # anything after the first event that is not an event is kept with the header
            elif line.strip():
                sub.header.append(line)
        return sub
    # SRT / WebVTT: blank-line separated blocks
    block: List[str] = []

    def flush():
        if not block:
            return
        idx = next((i for i, l in enumerate(block) if TIMING.match(l)), None)
        if idx is None or idx > 1:
            if not sub.cues:
                sub.header.extend(block + [""])
            return
        m = TIMING.match(block[idx])
        try:
            s, e = secs(m.group(1)), secs(m.group(2))
        except ValueError:
            return
        ident = block[0].strip() if idx == 1 else None
        sub.cues.append(Cue(s, e, block[idx + 1:], ident, m.group(3)))

    for line in lines:
        if line.strip() == "":
            flush()
            block = []
        else:
            block.append(line)
    flush()
    while sub.header and sub.header[-1] == "":
        sub.header.pop()
    return sub


def render(sub: SubFile) -> bytes:
    out: List[str] = []
    if sub.kind == "ass":
        out.extend(sub.header)
        for c in sub.cues:
            out.append(f"{c.body[0]},{ass_stamp(c.start)},{ass_stamp(c.end)},{c.body[1]}")
        out.append("")
    else:
        sep = "," if sub.kind == "srt" else "."
        if sub.kind == "vtt":
            out.extend(sub.header or ["WEBVTT"])
            out.append("")
        n = 0
        for c in sub.cues:
            n += 1
            if sub.kind == "srt":
                out.append(str(n))
            elif c.ident:
                out.append(c.ident)
            out.append(f"{stamp(c.start, sep)} --> {stamp(c.end, sep)}{c.tail}")
            out.extend(c.body)
            out.append("")
    text = sub.newline.join(out) + (sub.newline if sub.kind != "ass" else "")
    return text.encode(sub.encoding if sub.encoding != "latin-1" else "utf-8", errors="replace")


# ---------------------------------------------------------------- timelines

Mapper = Callable[[float, float], Optional[Tuple[float, float]]]


def merge(parts: Sequence[Optional[SubFile]], offsets: Sequence[float]) -> Optional[SubFile]:
    """One SubFile on the joined timeline of a multi-part copy."""
    first = next((p for p in parts if p is not None), None)
    if first is None:
        return None
    out = SubFile(first.kind, list(first.header), [], first.encoding, first.newline)
    for p, off in zip(parts, offsets):
        if p is None:
            continue
        out.cues.extend(Cue(c.start + off, c.end + off, c.body, c.ident, c.tail) for c in p.cues)
    return out


def retime(sub: SubFile, mapper: Mapper) -> Tuple[SubFile, int]:
    """The cues moved by `mapper` (None drops one); returns (file, dropped)."""
    out = SubFile(sub.kind, list(sub.header), [], sub.encoding, sub.newline)
    dropped = 0
    for c in sub.cues:
        r = mapper(c.start, c.end)
        if r is None:
            dropped += 1
            continue
        out.cues.append(Cue(r[0], r[1], c.body, c.ident, c.tail))
    out.cues.sort(key=lambda c: c.start)
    return out, dropped


def split(sub: SubFile, offsets: Sequence[float], durations: Sequence[float]) -> List[SubFile]:
    """The joined timeline cut back into parts: a cue goes to the part its
    start falls in, its times made relative to that part."""
    outs = [SubFile(sub.kind, list(sub.header), [], sub.encoding, sub.newline) for _ in offsets]
    for c in sub.cues:
        for i, (off, dur) in enumerate(zip(offsets, durations)):
            last = i == len(offsets) - 1
            if off <= c.start < off + dur or (last and c.start >= off):
                end = min(c.end, off + dur) if not last else c.end
                outs[i].cues.append(Cue(c.start - off, max(c.start, end) - off, c.body, c.ident, c.tail))
                break
    return outs


# ---------------------------------------------------------------- sidecars

def natural_key(name: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def is_video(name: str) -> bool:
    return os.path.splitext(name)[1].lower() in VIDEO_EXTS


def stem_bound(name: str, stem: str) -> bool:
    """`name` belongs to the video with this stem: the stem followed by '.',
    '-' or '_' (CODE-1.en.srt, CODE-1_eng.srt); CODE-10.en.srt is not CODE-1's."""
    if not name.startswith(stem) or name == stem:
        return False
    return name[len(stem)] in "._-"


def subtitle_suffixes(names: Iterable[str], stem: str) -> List[str]:
    """Suffixes (".en.srt", "_eng.vtt", ...) of the subtitle files of the
    video `stem` among `names` (one folder's listing); a file that belongs to
    a longer stem of another video there (CODE-1-pt2 vs CODE-1) is not its."""
    names = list(names)
    others = [os.path.splitext(n)[0] for n in names if is_video(n) and os.path.splitext(n)[0] != stem]
    out = []
    for n in names:
        if not n.lower().endswith(SUB_EXTS) or not stem_bound(n, stem):
            continue
        if any(len(o) > len(stem) and stem_bound(n, o) for o in others):
            continue
        out.append(n[len(stem):])
    return sorted(out)


def names_code(name: str, code: str) -> bool:
    """`name` carries the release code: SOE-368 in SOE-368-pt2.mp4,
    SOE368.avi or [LTX] SOE_368.mkv, not in SOE-3680.mp4."""
    m = re.match(r"^([A-Za-z]+)[-_ ]?0*(\d+)$", code.strip())
    if not m:
        return code.strip().lower() in name.lower()
    pat = rf"(?<![A-Za-z]){re.escape(m.group(1))}[-_ ]?0*{m.group(2)}(?!\d)"
    return re.search(pat, name, re.IGNORECASE) is not None


def fleet_made(suffix: str, codes: Iterable[str]) -> bool:
    """A subtitle the WhisperJAV fleet writes (and would write again for the
    new copy): its output name <stem>.<code>.srt and its pass files."""
    s = suffix.lower()
    if any(s == f".{c.strip().lower()}.srt" for c in codes if c.strip()):
        return True
    return ".pass1" in s or ".pass2" in s or "whisperjav" in s
