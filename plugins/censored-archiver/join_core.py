"""
join_core.py -- joining a movie's parts into one file (censored-archiver's
join mode, run by jav-scout). What needs no Stash lives here: which files
belong to which part, whether the parts join by copying their streams (no
re-encoding), the container, merging each subtitle set with the parts'
runtimes as offsets, and the ffmpeg run with its check. Tested by
tests/test_join.py.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from typing import Dict, List, Optional, Tuple

SUB_EXTS = (".srt", ".vtt", ".ass", ".ssa")
# Streams an MP4 holds when joined; anything else (WMV/VC-1, WMA, AVI's
# DivX) goes into MKV, which takes any codec and has none of the ASF/AVI
# timestamp quirks.
MP4_VIDEO = {"h264", "hevc", "av1", "mpeg4"}
MP4_AUDIO = {"aac", "mp3", "ac3", "eac3", "alac"}
# H.264/HEVC parts encoded separately carry different parameter sets: in MKV
# with them repeated in-band (dump_extra) every part still decodes. Other
# codecs with differing setup data don't join.
INBAND_OK = {"h264", "hevc"}
# Audio codecs whose setup data the decoder needs (WMA's flags, AAC's config);
# MP3, AC-3 and PCM frames describe themselves, so theirs may differ.
AUDIO_SETUP = {"wmav1", "wmav2", "wmapro", "wmalossless", "wmavoice", "aac", "vorbis", "opus", "flac", "alac"}
TIMEOUT = 3 * 3600
ENCODE_TIMEOUT = 8 * 3600


class JoinError(Exception):
    """The parts can't be joined, or the join didn't check out."""


def tool(name: str) -> str:
    return shutil.which(name) or name


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

def belongs(name: str, stem: str) -> bool:
    """`name` is the part `stem`'s own file: the video, its subtitles, NFO,
    transcripts, or a hidden marker like .<stem>_upscale_complete. The
    character after the stem may not be a letter or digit, so pt1 doesn't
    claim pt10's files."""
    n = name[1:] if name.startswith(".") else name
    return n == stem or (n.startswith(stem) and not n[len(stem)].isalnum())


def per_part_files(names: List[str], parts: List[str]) -> Dict[str, List[str]]:
    """part file name -> the folder's files that belong to that part (the
    part itself included); a file matching two stems goes to the longer."""
    stems = {p: os.path.splitext(p)[0] for p in parts}
    out: Dict[str, List[str]] = {p: [] for p in parts}
    for name in sorted(names):
        owners = [p for p in parts if belongs(name, stems[p])]
        if owners:
            out[max(owners, key=lambda p: len(stems[p]))].append(name)
    return out


def subtitle_sets(per_part: Dict[str, List[str]], parts: List[str]) -> Dict[str, List[Optional[str]]]:
    """suffix (".en.srt", ".ja.whisperjav.srt", ".vtt") -> each part's file
    with it, None where a part has none."""
    out: Dict[str, List[Optional[str]]] = {}
    for i, part in enumerate(parts):
        stem = os.path.splitext(part)[0]
        for name in per_part.get(part, []):
            if name.startswith(".") or not name.lower().endswith(SUB_EXTS):
                continue
            out.setdefault(name[len(stem):], [None] * len(parts))[i] = name
    return out


# ---------------------------------------------------------------------------
# Probing and planning
# ---------------------------------------------------------------------------

def probe(path: str) -> dict:
    p = subprocess.run([tool("ffprobe"), "-v", "error", "-show_format", "-show_streams", "-show_data_hash", "SHA256",
                        "-of", "json", path], capture_output=True, text=True, timeout=300)
    if p.returncode:
        raise JoinError(f"ffprobe {os.path.basename(path)}: {p.stderr.strip().splitlines()[-1:] or 'failed'}")
    return json.loads(p.stdout or "{}")


def streams(pr: dict, kind: str) -> List[dict]:
    return [s for s in pr.get("streams") or [] if s.get("codec_type") == kind]


def duration(pr: dict) -> float:
    return float((pr.get("format") or {}).get("duration") or 0)


VIDEO_KEYS = ("codec_name", "profile", "width", "height", "pix_fmt", "r_frame_rate", "sample_aspect_ratio")
AUDIO_KEYS = ("codec_name", "profile", "sample_rate", "channels")


def unusable(probes: List[dict]) -> Optional[str]:
    """Why the parts can't be joined at all, even by re-encoding, or None."""
    if len(probes) < 2:
        return "there is only one part"
    for i, pr in enumerate(probes):
        if not streams(pr, "video"):
            return f"part {i + 1} has no video"
        if not duration(pr):
            return f"part {i + 1} has no runtime"
    if len({bool(streams(pr, "audio")) for pr in probes}) > 1:
        return "some parts have audio and some don't"
    return None


def mismatch(probes: List[dict]) -> Optional[str]:
    """Why the parts can't be joined by copying their streams, or None."""
    why = unusable(probes)
    if why:
        return why
    v0, a0 = streams(probes[0], "video")[0], streams(probes[0], "audio")
    for i, pr in enumerate(probes[1:], 2):
        v, a = streams(pr, "video")[0], streams(pr, "audio")
        for k in VIDEO_KEYS:
            if v.get(k) != v0.get(k):
                return f"part {i}'s video differs from part 1's in {k}: {v.get(k)} vs {v0.get(k)}"
        if v.get("extradata_hash") != v0.get("extradata_hash") and v0.get("codec_name") not in INBAND_OK:
            return f"part {i} was encoded with other {v0.get('codec_name')} settings than part 1"
        if len(a) != len(a0):
            return f"part {i} has {len(a)} audio track(s), part 1 has {len(a0)}"
        for x, x0 in zip(a, a0):
            for k in AUDIO_KEYS:
                if x.get(k) != x0.get(k):
                    return f"part {i}'s audio differs from part 1's in {k}: {x.get(k)} vs {x0.get(k)}"
            if x.get("extradata_hash") != x0.get("extradata_hash") and x0.get("codec_name") in AUDIO_SETUP:
                return f"part {i}'s audio was encoded with other {x0.get('codec_name')} settings than part 1"
    return None


def plan(probes: List[dict]) -> Tuple[str, Optional[str]]:
    """(container extension, video bitstream filter or None) for joined parts
    that passed mismatch()."""
    v = streams(probes[0], "video")[0]
    vcodec = v.get("codec_name")
    inband = len({streams(p, "video")[0].get("extradata_hash") for p in probes}) > 1
    mp4 = (all("mp4" in ((p.get("format") or {}).get("format_name") or "") for p in probes)
           and vcodec in MP4_VIDEO and all(a.get("codec_name") in MP4_AUDIO for a in streams(probes[0], "audio"))
           and not inband)
    if inband:
        return ".mkv", "dump_extra=freq=keyframe"
    if vcodec == "mpeg4" and not mp4:      # AVI's DivX/Xvid: packed B-frames don't belong in MKV
        return ".mkv", "mpeg4_unpack_bframes"
    return (".mp4" if mp4 else ".mkv"), None


def offsets(probes: List[dict]) -> List[float]:
    """Where each part starts in the joined file: the runtimes before it
    (ffmpeg's concat demuxer moves each file on by the one before's)."""
    out, t = [], 0.0
    for pr in probes:
        out.append(t)
        t += duration(pr)
    return out


# ---------------------------------------------------------------------------
# Subtitles
# ---------------------------------------------------------------------------

TIMING = re.compile(r"^\s*((?:\d+:)?\d{1,2}:\d{2}[.,]\d{1,3})\s*-->\s*((?:\d+:)?\d{1,2}:\d{2}[.,]\d{1,3})(.*)$")
ASS_TIME = re.compile(r"^(\d+):(\d{2}):(\d{2})\.(\d{2})$")


def read_text(path: str) -> str:
    with open(path, "rb") as fh:
        raw = fh.read()
    for enc in ("utf-8-sig", "cp932"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


def _secs(stamp: str) -> float:
    parts = stamp.replace(",", ".").split(":")
    h, m, s = (["0"] * (3 - len(parts)) + parts)
    return int(h) * 3600 + int(m) * 60 + float(s)


def _stamp(t: float, sep: str) -> str:
    ms = max(0, round(t * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def cues(text: str) -> List[Tuple[float, float, str, List[str]]]:
    """(start, end, settings after the timing, lines) of each SRT/VTT cue."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out, i = [], 0
    while i < len(lines):
        m = TIMING.match(lines[i])
        if not m:
            i += 1
            continue
        body, i = [], i + 1
        while i < len(lines) and lines[i].strip():
            if TIMING.match(lines[i]):          # a cue with no blank line before the next
                break
            body.append(lines[i])
            i += 1
        if body and body[-1].strip().isdigit() and i < len(lines) and TIMING.match(lines[i]):
            body.pop()                          # the next SRT cue's number
        out.append((_secs(m[1]), _secs(m[2]), m[3].rstrip(), body))
    return out


def merge_timed(texts: List[Optional[str]], starts: List[float], kind: str) -> str:
    """SRT or WebVTT made of the parts' cues, each part's moved to where it
    starts in the joined file; VTT keeps the first file's header line."""
    merged = []
    for text, off in zip(texts, starts):
        if text:
            merged += [(a + off, b + off, extra, body) for a, b, extra, body in cues(text)]
    if kind == "vtt":
        first = next(t for t in texts if t)
        head = first.lstrip("﻿").split("\n", 1)[0].strip() or "WEBVTT"
        blocks = [f"{_stamp(a, '.')} --> {_stamp(b, '.')}{extra}\n" + "\n".join(body) for a, b, extra, body in merged]
        return (head if head.startswith("WEBVTT") else "WEBVTT") + "\n\n" + "\n\n".join(blocks) + "\n"
    blocks = [f"{n}\n{_stamp(a, ',')} --> {_stamp(b, ',')}\n" + "\n".join(body)
              for n, (a, b, extra, body) in enumerate(merged, 1)]
    return "\n\n".join(blocks) + "\n"


def _ass_shift(stamp: str, off: float) -> str:
    m = ASS_TIME.match(stamp.strip())
    if not m:
        return stamp
    cs = max(0, round((int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]) + int(m[4]) / 100 + off) * 100))
    h, cs = divmod(cs, 360_000)
    mi, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{mi:02d}:{s:02d}.{cs:02d}"


def merge_ass(texts: List[Optional[str]], starts: List[float]) -> str:
    """The first file's header and styles, then every part's events moved
    to where the part starts."""
    first = next(t for t in texts if t)
    lines = first.replace("\r\n", "\n").split("\n")
    at = next((i for i, l in enumerate(lines) if l.strip().lower() == "[events]"), len(lines))
    head = lines[:at + 1]
    fmt = next((l for l in lines[at + 1:] if l.lower().startswith("format:")), None)
    fields = [f.strip().lower() for f in fmt.split(":", 1)[1].split(",")] if fmt else []
    si, ei = (fields.index("start"), fields.index("end")) if "start" in fields and "end" in fields else (1, 2)
    events = []
    for text, off in zip(texts, starts):
        if not text:
            continue
        for l in text.replace("\r\n", "\n").split("\n"):
            kind, sep, rest = l.partition(":")
            if sep and kind.strip().lower() in ("dialogue", "comment"):
                vals = rest.split(",", len(fields) - 1) if fields else rest.split(",", 9)
                if len(vals) > max(si, ei):
                    vals[si], vals[ei] = (" " if vals[si].startswith(" ") else "") + _ass_shift(vals[si], off), \
                        _ass_shift(vals[ei], off)
                events.append(f"{kind}:{','.join(vals)}")
    return "\n".join(head + ([fmt] if fmt else []) + events) + "\n"


def merge_subtitles(suffix: str, texts: List[Optional[str]], starts: List[float]) -> str:
    ext = suffix.lower().rsplit(".", 1)[-1]
    if ext in ("ass", "ssa"):
        return merge_ass(texts, starts)
    return merge_timed(texts, starts, "vtt" if ext == "vtt" else "srt")


# ---------------------------------------------------------------------------
# The join
# ---------------------------------------------------------------------------

def concat_list(paths: List[str]) -> str:
    return "ffconcat version 1.0\n" + "".join("file '" + p.replace("'", "'\\''") + "'\n" for p in paths)


def join(paths: List[str], out: str, ext: str, bsf: Optional[str] = None) -> None:
    """Copy the parts' streams, in order, into `out` (any name: the format
    comes from `ext`). Video and every audio track; subtitles and data
    streams stay behind."""
    with tempfile.NamedTemporaryFile("w", suffix=".ffconcat", delete=False, encoding="utf-8") as fh:
        fh.write(concat_list(paths))
    try:
        # +genpts: AVI parts (XviD rips) carry no timestamps, and Matroska
        # refuses a packet without one ("Can't write packet with unknown
        # timestamp", ABS-163); ffmpeg fills in the missing ones
        cmd = [tool("ffmpeg"), "-nostdin", "-hide_banner", "-v", "error", "-fflags", "+genpts",
               "-f", "concat", "-safe", "0", "-i", fh.name,
               "-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-avoid_negative_ts", "make_zero"]
        if bsf:
            cmd += ["-bsf:v", bsf]
        cmd += (["-movflags", "+faststart", "-f", "mp4"] if ext == ".mp4" else ["-f", "matroska"]) + ["-y", out]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT)
        if p.returncode:
            raise JoinError(f"ffmpeg: {p.stderr.strip().splitlines()[-1:] or 'failed'}")
    finally:
        os.unlink(fh.name)


# Re-encoding (parts whose streams can't be copied together: old WMV2/VC-1
# parts each carry their own encoder settings in a small header, and a copy
# join keeps only part 1's, so part 2 decodes into coloured blocks). Each
# part is decoded with its own settings and the whole is encoded once.
X264 = ["-c:v", "libx264", "-preset", "slow", "-crf", "18", "-pix_fmt", "yuv420p"]
AAC = ["-c:a", "aac", "-b:a", "192k"]


def reencode_cmd(paths: List[str], probes: List[dict], out: str) -> List[str]:
    """ffmpeg decoding every part and encoding them, in order, as one H.264 +
    AAC MP4 at part 1's picture size, aspect and frame rate (a part that
    differs is scaled and retimed to it); the first audio track only."""
    v0 = streams(probes[0], "video")[0]
    w, h = v0.get("width"), v0.get("height")
    sar = (v0.get("sample_aspect_ratio") or "1:1").replace(":", "/")
    sar = "1" if sar in ("0/1", "N/A") else sar
    rate = v0.get("r_frame_rate") or "30/1"
    audio = bool(streams(probes[0], "audio"))
    a0 = streams(probes[0], "audio")[0] if audio else {}
    layout = "mono" if int(a0.get("channels") or 2) == 1 else "stereo"
    rate_a = int(a0.get("sample_rate") or 48000)
    chains, pads = [], ""
    for i in range(len(paths)):
        chains.append(f"[{i}:v:0]scale={w}:{h},setsar={sar},fps={rate},format=yuv420p[v{i}]")
        pads += f"[v{i}]"
        if audio:
            chains.append(f"[{i}:a:0]aresample={rate_a}:async=1,aformat=sample_fmts=fltp:channel_layouts={layout}[a{i}]")
            pads += f"[a{i}]"
    graph = ";".join(chains) + f";{pads}concat=n={len(paths)}:v=1:a={int(audio)}[v]" + ("[a]" if audio else "")
    cmd = [tool("ffmpeg"), "-nostdin", "-hide_banner", "-v", "error"]
    for p in paths:
        cmd += ["-i", p]
    cmd += ["-filter_complex", graph, "-map", "[v]"] + (["-map", "[a]"] if audio else []) + X264 + (AAC if audio else [])
    return cmd + ["-movflags", "+faststart", "-f", "mp4", "-y", out]


def reencode(paths: List[str], probes: List[dict], out: str) -> None:
    p = subprocess.run(reencode_cmd(paths, probes, out), capture_output=True, text=True, timeout=ENCODE_TIMEOUT)
    if p.returncode:
        raise JoinError(f"ffmpeg: {p.stderr.strip().splitlines()[-1:] or 'failed'}")


def check(out: str, probes: List[dict], sizes: List[int], encoded: bool = False) -> Tuple[Optional[str], List[str]]:
    """(why the joined file is wrong or None, warnings). The runtime must be
    the parts' together, video and audio both there, the size about theirs
    (not for a re-encode, which keeps one audio track and any size); and the
    seconds around each join must decode."""
    pr = probe(out)
    total, got = sum(duration(p) for p in probes), duration(pr)
    if abs(got - total) > max(2.0, total * 0.002):
        return f"the joined file runs {got:.1f} s, the parts {total:.1f} s together", []
    if not streams(pr, "video"):
        return "the joined file has no video", []
    want = min(1, len(streams(probes[0], "audio"))) if encoded else len(streams(probes[0], "audio"))
    if want and len(streams(pr, "audio")) != want:
        return "the joined file lost an audio track", []
    if not encoded and os.path.getsize(out) < 0.9 * sum(sizes):
        return f"the joined file is {os.path.getsize(out) >> 20} MiB, the parts {sum(sizes) >> 20} MiB", []
    warnings = []
    for at in offsets(probes)[1:]:
        p = subprocess.run([tool("ffmpeg"), "-nostdin", "-hide_banner", "-v", "error", "-ss", f"{max(0.0, at - 3):.2f}",
                            "-t", "6", "-i", out, "-f", "null", "-"], capture_output=True, text=True, timeout=600)
        if p.returncode:
            return f"the joined file doesn't decode around {at:.0f} s: {p.stderr.strip().splitlines()[-1:]}", []
        if p.stderr.strip():
            warnings.append(f"around {at:.0f} s: {p.stderr.strip().splitlines()[0][:160]}")
    return None, warnings
