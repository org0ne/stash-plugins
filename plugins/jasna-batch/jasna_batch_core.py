"""jasna_batch_core.py -- the parts of the jasna-batch plugin that need no
Stash: preset parsing, bridge node parsing and scheduling, output naming,
the sidecar copy plan, the archive move plan, the NFO edits and the command sidecar. Pure functions over paths and text, so they are
testable without a Stash instance (tests/test_core.py).

The NFO edits are a port of clean_nfo_flexible.py (Scott's CLI): strip the
tags Jellyfin/Kodi leave behind (art, fileinfo, resume, ...), drop actor
<thumb>s, insert the marker after the first " - " of the title, add genres
after the last <genre>, optionally unescape HTML in the text fields, and
pretty-print keeping the original XML declaration.
"""
from __future__ import annotations

import fnmatch
import html
import os
import re
import shlex
import time
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from xml.dom import minidom

VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".wmv", ".mov", ".m4v", ".ts", ".m2ts", ".mpg", ".mpeg", ".flv",
              ".webm", ".vob", ".iso", ".divx", ".rm", ".rmvb", ".3gp", ".ogv"}
OUTPUT_EXT = ".mp4"
# Preset flag that upscales the source 2x before Jasna. Not a Jasna flag: the
# bridge's batch.wrapper (jasna_batch_upscale.py) removes it and does the work.
# Until 0.18.0 it was a bare `--upscale`, which still works (LEGACY_UPSCALE_FLAGS)
# when no value follows it; followed by a value (`--upscale span`) it is
# Jasna's own upscale after restore (0.12.3 and later), and passes through.
UPSCALE_FLAG = "--pre-upscale"
UPSCALE_FLAGS = (UPSCALE_FLAG, "-pre-upscale")   # the one-hyphen spelling also works
LEGACY_UPSCALE_FLAGS = ("--upscale", "-upscale")
UPSCALE_METHOD = "qtgmc-compact-2x"
UPSCALE_MAX_HEIGHT = 720
# Preset flag for a per-video colour and black LUT (jasna_batch_lut.py). Also not a
# Jasna flag: the wrapper measures the source, writes <stem>.lut.cube and
# <stem>.lut.json next to it and passes --lut to Jasna (or nothing, for a
# source that needs no LUT).
AUTO_LUT_FLAG = "--auto-lut"
AUTO_LUT_FLAGS = (AUTO_LUT_FLAG, "-auto-lut")
# The LUT blended per video (on the bridge host); JASNA_LUT_BASE overrides.
AUTO_LUT_BASE = os.path.expanduser(os.environ.get("JASNA_LUT_BASE")
                                   or "~/Applications/JasnaCubemaps/Bombadil_LUTs/Bombadil MIGD-358.cube")
# Flags the bridge refuses in a preset (it sets input/output itself); checked
# here too so Check settings can say so before anything is queued.
FLAG_DENYLIST = frozenset({
    "-h", "--help", "--version", "--benchmark", "--benchmark-filter", "--benchmark-video",
    "--input", "--output", "--output-pattern", "--working-directory", "--segments",
    "--stream", "--stream-port", "--stream-segment-duration", "--no-browser",
    "--license-email", "--license-key", "--license-code", "--activation-key", "--machine-key",
    "--post-export-action", "--post-export-command", "--post-export-video-command",
})
# The preset builder (jasna-batch-ui.js) leaves these out of its form, on
# top of FLAG_DENYLIST: they say nothing about how a video is restored, or
# belong to one machine, or to modes a batch job never runs in. A preset may
# still carry them, typed into the builder's "Other flags".
BUILDER_HIDDEN_FLAGS = frozenset({
    "--update", "--device", "--scan-output", "--no-progress", "--log-level",
    "--online", "--activation-status", "--image-restoration-model-name",
})
BUILDER_HIDDEN_GROUPS = frozenset({
    "Activation", "Streaming", "Benchmark", "Post-export action", "SD 1.5 image restoration", "Topaz Video",
})
# Jasna options a newer Jasna renamed or dropped. A job keeps the flags its
# preset had when it was queued, so a job queued before an upgrade can carry
# one (DV-1400, 2026-11-20: "unrecognized arguments"); the wrapper rewrites it
# before Jasna starts. Old option -> the flags that replace it ([] = drop it).
RENAMED_FLAGS: Dict[str, List[str]] = {
    # 0.12.2: the switch became a choice; 17 is the less-overlap mode (33 the old default)
    "--experimental-ltx-less-overlap": ["--ltx-overlap", "17"],
}
PRESET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._+-]{0,39}$")
# Every tag the plugin writes starts with this, so its tags stay apart from
# generic ones like "Jasna".
TAG_PREFIX = "Jasna-Batch"


# ---------------------------------------------------------------------------
# Presets: "name = flags # comment; name2 = flags"
# ---------------------------------------------------------------------------

@dataclass
class Preset:
    name: str
    flags: List[str]
    comment: str = ""

    @property
    def tag(self) -> str:
        return trigger_tag(self.name)

    @property
    def upscale(self) -> bool:
        return has_upscale(self.flags)

    @property
    def auto_lut(self) -> bool:
        return has_auto_lut(self.flags)

    @property
    def wrapper_flags(self) -> List[str]:
        """The flags in this preset only batch.wrapper understands."""
        return ([UPSCALE_FLAG] if self.upscale else []) + ([AUTO_LUT_FLAG] if self.auto_lut else [])


def wrapper_upscale_at(flags: List[str]) -> List[int]:
    """Positions of the wrapper's --pre-upscale, and of the older bare
    --upscale: one not followed by a value, which would make it Jasna's own
    --upscale."""
    return [i for i, f in enumerate(flags)
            if f in UPSCALE_FLAGS
            or (f in LEGACY_UPSCALE_FLAGS and (i + 1 == len(flags) or flags[i + 1].startswith("-")))]


def has_upscale(flags: Iterable[str]) -> bool:
    return bool(wrapper_upscale_at(list(flags)))


def has_auto_lut(flags: Iterable[str]) -> bool:
    return any(f in AUTO_LUT_FLAGS for f in flags)


_OPTION_RE = re.compile(r"^--?[A-Za-z][\w-]*")


def option_name(arg: str) -> Optional[str]:
    """'--lut=/x.cube' -> '--lut'; None for a value ('ltx', '-0.5')."""
    m = _OPTION_RE.match(arg)
    return m.group(0) if m else None


def help_options(help_text: str) -> set:
    """Every option `jasna --help` lists."""
    return {m.group(1) for m in re.finditer(r"(?<![\w-])(--?[A-Za-z][\w-]*)", help_text)}


def update_flags(flags: List[str], known: Optional[set] = None) -> Tuple[List[str], List[str], List[str]]:
    """Flags with every RENAMED_FLAGS option replaced, one line per change,
    and the options `known` (help_options of the Jasna about to run; None =
    not checked) does not take. A rename is skipped when that Jasna still
    takes the old option, and adds nothing the flags already have. The
    wrapper's own flags are never unknown."""
    out: List[str] = []
    notes: List[str] = []
    for arg in flags:
        new = RENAMED_FLAGS.get(arg)
        if new is None or (known is not None and arg in known):
            out.append(arg)
            continue
        added = [] if new and new[0] in flags else new
        out += added
        notes.append(f"{arg} -> {' '.join(added) or 'removed'} (renamed in a newer Jasna)")
    unknown: List[str] = []
    if known is not None:
        ours = set(AUTO_LUT_FLAGS) | set(UPSCALE_FLAGS) | {out[i] for i in wrapper_upscale_at(out)}
        for arg in out:
            name = option_name(arg)
            # argparse also takes an unambiguous prefix of an option
            if name and name not in ours and not any(k.startswith(name) for k in known) and name not in unknown:
                unknown.append(name)
    return out, notes, unknown


def trigger_tag(preset_name: str) -> str:
    return f"{TAG_PREFIX} Queue: {preset_name}"


def legacy_trigger_tag(preset_name: str) -> str:
    """The trigger tag's name before 0.5.0, renamed in place on first use."""
    return f"Jasna: {preset_name}"


def preset_child_tag(parent: str, preset_name: str) -> str:
    """'Jasna-Batch: Restored' + 'LTX' -> 'Jasna-Batch: Restored - LTX'."""
    return f"{parent} - {preset_name}"


def presets_text(presets: Iterable[Preset]) -> str:
    """The Presets setting for these presets, as parse_presets reads it."""
    entries = []
    for p in presets:
        entry = f"{p.name} = {shlex.join(p.flags)}"
        if p.comment:
            entry += f" # {p.comment}"
        entries.append(entry)
    return "; ".join(entries)


def builder_options(groups: List[dict]) -> List[dict]:
    """Jasna's option groups (the bridge's GET /options) as the preset
    builder shows them: hidden groups and flags left out."""
    hidden = set(FLAG_DENYLIST) | BUILDER_HIDDEN_FLAGS
    out = []
    for g in groups or []:
        if g.get("title") in BUILDER_HIDDEN_GROUPS:
            continue
        options = [o for o in g.get("options") or [] if o.get("flag") not in hidden]
        if options:
            out.append({**g, "options": options})
    return out


def parse_presets(text: str) -> Tuple[List[Preset], List[str]]:
    """Parse the Presets setting. Returns (presets, problems); an entry
    with a problem is skipped and described. Same syntax as jasna-switch's
    Custom presets: entries separated by ";", "name = flags", an unquoted
    "#" after the flags starts a comment."""
    presets: List[Preset] = []
    problems: List[str] = []
    seen = set()
    slugs: Dict[str, str] = {}
    for raw in (text or "").split(";"):
        entry = raw.strip()
        if not entry:
            continue
        if "=" not in entry:
            problems.append(f"{entry!r}: expected 'name = flags'")
            continue
        name, rest = entry.split("=", 1)
        name = name.strip()
        if not PRESET_NAME_RE.match(name):
            problems.append(f"{name!r}: a preset name is 1-40 characters of letters, digits, space, . _ + -")
            continue
        if name.lower() in seen:
            problems.append(f"{name!r}: duplicate preset name")
            continue
        # The output file names carry the slug, so two presets with one slug
        # would write the same file and could not be told apart afterwards.
        slug = preset_slug(name).lower()
        if slug in slugs:
            problems.append(f"{name!r}: names its output files like {slugs[slug]!r} does "
                            f"(both become {preset_slug(name)!r}); rename one")
            continue
        try:
            tokens = shlex.split(rest, comments=True)
        except ValueError as err:
            problems.append(f"{name!r}: cannot parse flags ({err})")
            continue
        comment = ""
        if "#" in rest:
            # shlex dropped it; keep the human text for logs
            comment = rest.split("#", 1)[1].strip()
        if not tokens:
            problems.append(f"{name!r}: no flags (the bridge needs at least one; use e.g. --codec hevc)")
            continue
        if not tokens[0].startswith("-"):
            problems.append(f"{name!r}: flags must start with a flag, not {tokens[0]!r}")
            continue
        bad = [t for t in tokens if (t.split("=", 1)[0] if t.startswith("-") else "") in FLAG_DENYLIST]
        if bad:
            problems.append(f"{name!r}: {', '.join(bad)} not allowed in a preset (the bridge sets those)")
            continue
        seen.add(name.lower())
        slugs[slug] = name
        presets.append(Preset(name, tokens, comment))
    return presets, problems


# ---------------------------------------------------------------------------
# Bridge nodes: "name = url speed=N only=preset, preset; name2 = url"
# ---------------------------------------------------------------------------

NODE_NAME_RE = PRESET_NAME_RE
DEFAULT_NODE_NAME = "bridge"
# A queued scene whose duration Stash does not know counts as this long.
DEFAULT_JOB_SECONDS = 2 * 3600.0


@dataclass
class Node:
    """One stash-jasna-bridge the plugin can send jobs to."""
    name: str
    url: str
    speed: float = 1.0            # relative throughput; 3 = three times the speed of a speed=1 node
    only: List[str] = field(default_factory=list)   # preset names this node takes; [] = any

    def accepts(self, preset_name: str) -> bool:
        return not self.only or preset_name.lower() in {o.lower() for o in self.only}

    def describe(self) -> str:
        extra = []
        if self.speed != 1.0:
            extra.append(f"speed={self.speed:g}")
        if self.only:
            extra.append("only=" + ", ".join(self.only))
        return self.url + (" " + " ".join(extra) if extra else "")


def _looks_like_url(text: str) -> bool:
    return "://" in text or text.startswith("/")


def parse_nodes(text: str, default_url: str) -> Tuple[List[Node], List[str]]:
    """Parse the Bridge URL setting into bridge nodes. One bare URL (or an
    empty setting, which means `default_url`) is the single node "bridge".
    Several entries are separated by ";" or newlines, each "name = url" with
    optional "speed=N" (relative throughput, default 1) and "only=A, B"
    (the presets this node takes) after the URL. A bare URL among several
    is named after its host. Returns (nodes, problems); a bad entry is
    skipped and described."""
    nodes: List[Node] = []
    problems: List[str] = []
    entries = [e.strip() for e in re.split(r"[;\n]", text or "") if e.strip()]
    if not entries:
        return [Node(DEFAULT_NODE_NAME, default_url.rstrip("/"))], problems
    seen = set()
    for entry in entries:
        name = ""
        rest = entry
        m = re.match(r"^([^=]+?)\s*=\s*(\S.*)$", entry)
        if m and not _looks_like_url(m.group(1).strip()):
            name, rest = m.group(1).strip(), m.group(2).strip()
        parts = rest.split(None, 1)
        url = parts[0].rstrip("/")
        opts = parts[1].strip() if len(parts) > 1 else ""
        if not _looks_like_url(url):
            problems.append(f"{entry!r}: expected a bridge URL (http://host:8770/jasna)")
            continue
        if not name:
            host = urllib.parse.urlsplit(url).hostname or ""
            name = DEFAULT_NODE_NAME if len(entries) == 1 else (
                "local" if host in ("127.0.0.1", "localhost", "::1") else host or DEFAULT_NODE_NAME)
        if not NODE_NAME_RE.match(name):
            problems.append(f"{name!r}: a node name is 1-40 characters of letters, digits, space, . _ + -")
            continue
        if name.lower() in seen:
            problems.append(f"{name!r}: duplicate node name")
            continue
        node = Node(name, url)
        bad = False
        for opt in (o for o in re.split(r"\s+(?=\w+=)", opts) if o):
            key, _, value = opt.partition("=")
            key, value = key.strip().lower(), value.strip()
            if key == "speed":
                try:
                    node.speed = float(value)
                    if node.speed <= 0:
                        raise ValueError
                except ValueError:
                    problems.append(f"{name!r}: speed must be a positive number, not {value!r}")
                    bad = True
            elif key == "only":
                node.only = [p.strip() for p in value.split(",") if p.strip()]
                if not node.only:
                    problems.append(f"{name!r}: only= needs at least one preset name")
                    bad = True
            else:
                problems.append(f"{name!r}: unknown option {key!r} (speed=, only=)")
                bad = True
        if bad:
            continue
        seen.add(name.lower())
        nodes.append(node)
    return nodes, problems


def estimate_load(jobs: Iterable[dict], duration_of: Callable[[str], Optional[float]],
                  default_s: float = DEFAULT_JOB_SECONDS) -> float:
    """Seconds of source video a node still has to restore: every queued
    job's full duration plus what is left of the running one (by the
    percent the bridge reports for it). `duration_of(scene_id)` answers in
    seconds or None."""
    total = 0.0
    for job in jobs:
        if job.get("state") not in ("queued", "running"):
            continue
        duration = duration_of(str(job.get("scene_id") or "")) or default_s
        if job.get("state") == "running":
            percent = (job.get("progress") or {}).get("percent")
            if isinstance(percent, (int, float)):
                duration *= max(0.0, 1.0 - float(percent) / 100.0)
        total += duration
    return total


def rank_nodes(loads: List[Tuple[Node, float]]) -> List[Tuple[Node, float]]:
    """Nodes in the order a job should try them: least waiting time first
    (load divided by the node's speed), the setting's order on a tie."""
    return sorted(loads, key=lambda t: t[1] / t[0].speed)


# ---------------------------------------------------------------------------
# Naming
# ---------------------------------------------------------------------------

def insert_marker(name: str, marker: str) -> str:
    """'CODE Performer - Title (date)' -> 'CODE Performer - [LTX] Title (date)'.
    The marker goes after the first ' - ' (clean_nfo_flexible's rule); a name
    without one gets it as a prefix. Idempotent."""
    marker = marker.strip()
    if not marker or marker in name:
        return name
    if " - " in name:
        return name.replace(" - ", f" - {marker} ", 1)
    return f"{marker} {name}"


def preset_slug(preset_name: str) -> str:
    """The preset's name as it appears in the output file name: spaces and
    anything outside [A-Za-z0-9._+-] become '-'."""
    return re.sub(r"[^A-Za-z0-9._+-]+", "-", preset_name.strip()).strip("-") or "jasna"


def output_stem(source_stem: str, preset_name: str) -> str:
    return f"{source_stem}_{preset_slug(preset_name)}_jasna"


OUTPUT_NAME_RE = re.compile(r"^(?P<stem>.+)_(?P<preset>[A-Za-z0-9.+-]+)_jasna$")


def parse_output_name(filename: str, preset_names: Iterable[str] = ()) -> Optional[Tuple[str, str]]:
    """Inverse of output_stem: (source stem, preset slug) for a restored
    file's name, or None for any other file. A configured preset's slug is
    matched first (longest first), since a slug may hold an underscore;
    otherwise the last underscore-free run before _jasna is the preset."""
    base, ext = os.path.splitext(os.path.basename(filename))
    if ext.lower() != OUTPUT_EXT or not base.endswith("_jasna"):
        return None
    body = base[:-len("_jasna")]
    for slug in sorted({preset_slug(n) for n in preset_names}, key=len, reverse=True):
        if body.endswith("_" + slug) and len(body) > len(slug) + 1:
            return body[:-len(slug) - 1], slug
    m = OUTPUT_NAME_RE.match(base)
    if not m:
        return None
    return m.group("stem"), m.group("preset")


@dataclass
class OutputPlan:
    source: str
    source_dir: str
    source_stem: str
    dest_dir: str
    new_stem: str
    video: str          # dest_dir/new_stem.mp4


def is_pack_dir(folder: str) -> bool:
    """True if a subfolder of `folder` (at any depth) holds a video: the
    folder holds several releases (a download pack's root such as PikPak's
    "My Pack", or a library root), so a video lying loose in it has no
    folder of its own. Stops at the first video; only lists directories."""
    for dirpath, _dirs, names in os.walk(folder):
        if dirpath != folder and any(is_video(n) for n in names):
            return True
    return False


def plan_output(source: str, target_root: str, preset_name: str, marker: str,
                folder_from: Optional[str] = None, stem_from: Optional[str] = None) -> OutputPlan:
    """Where a restoration of `source` goes: a folder under target_root
    named after the source's folder with the marker inserted, so every part
    of a multi-file release lands in the same place. A video loose in a
    pack folder (is_pack_dir) gets a folder named after its own stem.

    An upgrade (a better copy replacing a scene in the library) is named
    after the copy it replaces: `folder_from` is that copy's file, which
    names the folder, and `stem_from` (when the parts line up) names the
    file, so its sidecars carry over by stem."""
    source_dir = os.path.dirname(source)
    source_stem = os.path.splitext(os.path.basename(source))[0]
    naming = folder_from or source
    naming_dir = os.path.dirname(naming)
    naming_stem = os.path.splitext(os.path.basename(naming))[0]
    base = naming_stem if is_pack_dir(naming_dir) else os.path.basename(naming_dir.rstrip("/"))
    folder = insert_marker(base or naming_stem, marker)
    dest_dir = os.path.join(target_root.rstrip("/"), folder)
    new_stem = output_stem(os.path.splitext(os.path.basename(stem_from))[0] if stem_from else source_stem, preset_name)
    return OutputPlan(source, source_dir, source_stem, dest_dir, new_stem, os.path.join(dest_dir, new_stem + OUTPUT_EXT))


# ---------------------------------------------------------------------------
# Sidecars
# ---------------------------------------------------------------------------

@dataclass
class SidecarPlan:
    renames: List[Tuple[str, str]] = field(default_factory=list)   # (src, dst): bound to this file's stem
    copies: List[Tuple[str, str]] = field(default_factory=list)    # folder-level files (fanart.jpg, ...)
    trees: List[Tuple[str, str]] = field(default_factory=list)     # folder-level dirs (extrafanart/, .actors/)
    skipped: List[Tuple[str, str]] = field(default_factory=list)   # (name, why)
    nfo: Optional[Tuple[str, str]] = None                          # (src .nfo, dst .nfo)


def is_video(name: str) -> bool:
    return os.path.splitext(name)[1].lower() in VIDEO_EXTS


def stem_bound(name: str, stem: str) -> bool:
    """True if `name` belongs to the file with this stem: the stem itself
    followed by '.', '-' or '_' (CODE-1.en.srt, CODE-1-whisper-command.txt,
    CODE-1_CAPS.jpg). The separator matters: CODE-10.mkv is not CODE-1's."""
    if not name.startswith(stem):
        return False
    rest = name[len(stem):]
    return rest == "" or rest[0] in "._-"


# Sidecars timed to their video: right only for the same cut of it. An
# upgrade's subtitles carry over only when its runtime matches the old copy's.
TIMED_EXTS = (".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup", ".lrc", ".smi")


def is_timed(name: str, stem: str) -> bool:
    rest = name[len(stem):].lower() if name.startswith(stem) else name.lower()
    return rest.endswith(TIMED_EXTS) or "whisper" in rest


def plan_sidecars(plan: OutputPlan, ignore_patterns: Iterable[str] = (), timed: bool = True) -> SidecarPlan:
    """What to copy from the source's folder beside a restoration. With
    timed=False, subtitles and their WhisperJAV sidecars are left out."""
    out = SidecarPlan()
    try:
        names = sorted(os.listdir(plan.source_dir))
    except OSError as err:
        out.skipped.append((plan.source_dir, f"cannot list: {err}"))
        return out
    patterns = [p.strip() for p in ignore_patterns if p and p.strip()]
    other_stems = [os.path.splitext(n)[0] for n in names if is_video(n) and os.path.splitext(n)[0] != plan.source_stem]
    # Longest stems first, so CODE-1-pt10 wins over CODE-1-pt1.
    other_stems.sort(key=len, reverse=True)
    # In a pack folder the folder-level files and subfolders belong to the
    # pack (or to other releases), not to this video: copying the subfolders
    # would copy every other release in it, videos and all.
    pack = is_pack_dir(plan.source_dir)
    for name in names:
        src = os.path.join(plan.source_dir, name)
        if any(fnmatch.fnmatch(name.lower(), p.lower()) for p in patterns):
            out.skipped.append((name, "ignore pattern"))
            continue
        if os.path.isdir(src):
            if pack:
                out.skipped.append((name, "pack folder: subfolders are other releases"))
            else:
                out.trees.append((src, os.path.join(plan.dest_dir, name)))
            continue
        if is_video(name):
            out.skipped.append((name, "video file"))
            continue
        if stem_bound(name, plan.source_stem) and (
                not any(stem_bound(name, o) and len(o) > len(plan.source_stem) for o in other_stems)):
            new_name = plan.new_stem + name[len(plan.source_stem):]
            if not timed and is_timed(name, plan.source_stem):
                out.skipped.append((name, "timed to the old copy, whose runtime differs"))
                continue
            if name.lower().endswith(".nfo") and name[len(plan.source_stem):].lower() == ".nfo":
                out.nfo = (src, os.path.join(plan.dest_dir, plan.new_stem + ".nfo"))
            else:
                out.renames.append((src, os.path.join(plan.dest_dir, new_name)))
            continue
        bound_elsewhere = next((o for o in other_stems if stem_bound(name, o)), None)
        if bound_elsewhere:
            out.skipped.append((name, f"belongs to {bound_elsewhere}"))
            continue
        if pack:
            out.skipped.append((name, "pack folder: not this video's file"))
            continue
        out.copies.append((src, os.path.join(plan.dest_dir, name)))
    return out


# ---------------------------------------------------------------------------
# Archive (moving a restored source's folder)
# ---------------------------------------------------------------------------

def clean_dir(path: str) -> str:
    """A folder path compared by prefix: one leading '/', no trailing one
    (Stash keeps a library as '//storage/.../Uncensored/' if typed so)."""
    path = path.strip()
    if not path:
        return ""
    return ("/" + path.lstrip("/")).rstrip("/") or "/"


def is_under(path: str, root: str) -> bool:
    """True if `path` is `root` or inside it."""
    path, root = clean_dir(path), clean_dir(root)
    return bool(root) and (path == root or path.startswith(root + "/"))


def archive_destination(folder: str, libraries: Iterable[str], archive_root: str,
                        target_root: str = "") -> Tuple[Optional[str], str]:
    """Where a source folder goes in the archive: {archive_root}/{library
    folder name}/{path inside the library}, so folders from different
    libraries cannot collide and the old place stays readable from the new.
    (None, why) for a folder that is not moved: already archived, a
    restoration folder, outside every library, or a library's top folder."""
    folder = clean_dir(folder)
    if is_under(folder, archive_root):
        return None, "already in the archive"
    if target_root and is_under(folder, target_root):
        return None, "a restoration folder under the target root"
    covering = [clean_dir(lib) for lib in libraries if is_under(folder, lib)]
    if not covering:
        return None, "not under any Stash library path"
    library = max(covering, key=len)
    if folder == library:
        return None, f"the top folder of the library {library}; only a scene's own folder is moved"
    rel = folder[len(library) + 1:]
    return os.path.join(clean_dir(archive_root), os.path.basename(library), rel), ""


def parse_folder_map(text: str) -> Tuple[List[Tuple[str, str]], List[str]]:
    """'/mnt/pikpak/Scraped = /mnt/pikpak/Jasna Done; ...' -> [(source root,
    destination root)], longest source first, plus problems. A destination
    inside its own source is fine (folders already there are left alone)."""
    out: List[Tuple[str, str]] = []
    problems: List[str] = []
    for entry in (e.strip() for e in (text or "").split(";")):
        if not entry:
            continue
        src, sep, dst = entry.partition("=")
        src, dst = clean_dir(src), clean_dir(dst)
        if not sep or not src or not dst:
            problems.append(f"{entry!r}: expected 'source folder = destination folder'")
        elif src == dst:
            problems.append(f"{entry!r}: the destination is the source")
        else:
            out.append((src, dst))
    out.sort(key=lambda m: len(m[0]), reverse=True)
    return out, problems


def parse_rclone_mount(text: str) -> Tuple[Optional[Tuple[str, str]], Optional[str]]:
    """'/mnt/pikpak = pikpak:' -> (('/mnt/pikpak', 'pikpak:'), None): where
    Stash sees the remote, and the remote's name on the rclone RC."""
    if not (text or "").strip():
        return None, None
    path, sep, remote = text.partition("=")
    path, remote = clean_dir(path), remote.strip()
    if not sep or not path or not remote.endswith(":") or ":" in remote[:-1]:
        return None, f"{text!r}: expected '/mount/path = remote:'"
    return (path, remote), None


def cloud_destination(folder: str, maps: List[Tuple[str, str]]) -> Tuple[Optional[str], str]:
    """Where a restored source folder on a cloud mount goes: under the
    mapped destination, at its path inside the mapped source
    (.../Scraped/ABP-404 x/ -> .../Jasna Done/ABP-404 x/). (None, why) for a
    folder that stays: already under a destination, or a source's top
    folder; (None, "") when no mapping covers it."""
    for src, dst in maps:
        if is_under(folder, dst):
            return None, f"already under {dst}"
    for src, dst in maps:
        if is_under(folder, src):
            folder = clean_dir(folder)
            if folder == src:
                return None, f"the top folder {src}; only a scene's own folder is moved"
            return os.path.join(dst, folder[len(src) + 1:]), ""
    return None, ""


def remote_path(path: str, mount: str) -> str:
    """The path on the remote for a path under its mount ('' = the root)."""
    path, mount = clean_dir(path), clean_dir(mount)
    if not is_under(path, mount):
        raise ValueError(f"{path} is not under the rclone mount {mount}")
    return path[len(mount):].lstrip("/")


def parent_levels(*paths: str) -> List[str]:
    """Every folder from the top down to each path, shallowest first, for
    rclone's vfs/refresh: it only re-reads a folder it already knows, so a
    new one is found one level per call from the root."""
    levels: List[str] = []
    for path in paths:
        parts = [p for p in path.strip("/").split("/") if p]
        for i in range(1, len(parts) + 1):
            d = "/".join(parts[:i])
            if d not in levels:
                levels.append(d)
    return sorted(levels, key=lambda d: d.count("/"))


def plan_archive(folder: str, dest: str) -> Tuple[List[Tuple[str, str]], List[str]]:
    """Every file under `folder` with its place under `dest`, and the ones
    whose place is taken (nothing is overwritten). `dest` may exist: a run
    stopped half way is finished by the next one."""
    moves: List[Tuple[str, str]] = []
    taken: List[str] = []
    for dirpath, dirs, files in os.walk(folder):
        dirs.sort()
        rel = os.path.relpath(dirpath, folder)
        for name in sorted(files):
            dst = os.path.normpath(os.path.join(dest, rel, name))
            moves.append((os.path.join(dirpath, name), dst))
            if os.path.lexists(dst):
                taken.append(os.path.relpath(dst, dest))
    return moves, taken


def remove_empty_dirs(folder: str) -> List[str]:
    """Remove `folder` and the folders under it that are empty (deepest
    first). Returns what is left behind, relative to `folder`."""
    left: List[str] = []
    for dirpath, _dirs, files in os.walk(folder, topdown=False):
        left += [os.path.relpath(os.path.join(dirpath, f), folder) for f in files]
        try:
            os.rmdir(dirpath)
        except OSError:
            pass
    return sorted(left)


# ---------------------------------------------------------------------------
# NFO edits (port of clean_nfo_flexible.py)
# ---------------------------------------------------------------------------

TAGS_TO_REMOVE = [
    'lockdata', 'dateadded', 'art', 'isuserfavorite',
    'playcount', 'watched', 'resume', 'fileinfo',
    'votes', 'tag', 'tags', 'lastplayed', 'set', 'thumb', 'fanart', 'path', 'writer', 'credits', 'file',
    'filename', 'catalog', 'comment', 'notes', 'people', 'filenameandpath',
]
HTML_FIELDS_TO_CLEAN = ['plot', 'outline', 'tagline', 'title', 'originaltitle', 'original_title']


def _remove_tags_recursively(parent: ET.Element) -> None:
    for child in list(parent):
        if child.tag in TAGS_TO_REMOVE:
            parent.remove(child)
        else:
            _remove_tags_recursively(child)


def _remove_actor_thumbs(root: ET.Element) -> None:
    for actor in root.findall('.//actor'):
        for thumb in actor.findall('thumb'):
            actor.remove(thumb)


def _detect_indent(original_text: str, tag_name: str) -> str:
    match = re.search(rf'^[ \t]+(?=<{tag_name}\b)', original_text, re.MULTILINE)
    return match.group(0) if match else "  "


def _add_genres(root: ET.Element, original_text: str, genres_to_add: Iterable[str]) -> List[str]:
    """After the last <genre>, else before the first <actor>, else at the
    end. Existing genres (exact text) are not duplicated. Returns what was
    added."""
    if root.tag != "movie":
        return []
    existing = [g.text for g in root.findall("genre") if g.text]
    wanted = []
    for g in genres_to_add:
        g = (g or "").strip()
        if g and g not in existing and g not in wanted:
            wanted.append(g)
    if not wanted:
        return []
    children = list(root)
    last_genre = max((i for i, c in enumerate(children) if c.tag == "genre"), default=-1)
    if last_genre != -1:
        pos = last_genre + 1
    else:
        first_actor = next((i for i, c in enumerate(children) if c.tag == "actor"), None)
        pos = first_actor if first_actor is not None else len(children)
    for text in wanted:
        el = ET.Element("genre")
        el.text = text
        root.insert(pos, el)
        pos += 1
    return wanted


def clean_html_escaped_text(text: Optional[str]) -> Optional[str]:
    if text is None:
        return text
    cleaned = html.unescape(text)
    cleaned = re.sub(r'(?i)<br\s*/?>', ' ', cleaned)
    cleaned = re.sub(r'(?i)</p\s*>', ' ', cleaned)
    cleaned = re.sub(r'(?i)<p\s*>', '', cleaned)
    cleaned = re.sub(r'<[^>]+>', '', cleaned)
    cleaned = re.sub(r'\n{3,}', '\n\n', cleaned)
    cleaned = re.sub(r'[ \t]{2,}', ' ', cleaned)
    return cleaned.strip()


def _clean_html_in_fields(root: ET.Element) -> bool:
    changed = False
    for tag in HTML_FIELDS_TO_CLEAN:
        for el in root.findall(tag):
            if el.text:
                new = clean_html_escaped_text(el.text)
                if new != el.text:
                    el.text, changed = new, True
    for actor in root.findall('.//actor'):
        for tag in ('name', 'role'):
            el = actor.find(tag)
            if el is not None and el.text:
                new = clean_html_escaped_text(el.text)
                if new != el.text:
                    el.text, changed = new, True
    return changed


def escape_bare_ampersands(text: str) -> str:
    return re.sub(r'&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)', '&amp;', text)


def _pretty(element: ET.Element) -> str:
    rough = ET.tostring(element, encoding='utf-8')
    pretty = minidom.parseString(rough).toprettyxml(indent="  ")
    lines = pretty.splitlines()
    if lines and lines[0].startswith("<?xml"):
        lines = lines[1:]
    return "\n".join(line for line in lines if line.strip())


@dataclass
class NfoResult:
    text: str
    title_before: Optional[str]
    title_after: Optional[str]
    genres_added: List[str]
    fixed_ampersands: bool = False


def edit_nfo(original_text: str, marker: str, genres: Iterable[str], clean_html: bool = False) -> NfoResult:
    """The NFO as it should be written next to the restored file. Raises
    ET.ParseError if the text is not XML even after escaping bare '&'."""
    text = original_text.lstrip('﻿').lstrip()
    m = re.match(r'(<\?xml.*?\?>)', text)
    declaration = m.group(1) if m else "<?xml version='1.0' encoding='utf-8'?>"
    fixed = False
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        root = ET.fromstring(escape_bare_ampersands(text))
        fixed = True
    _remove_tags_recursively(root)
    _remove_actor_thumbs(root)
    title_el = root.find('title')
    before = title_el.text if title_el is not None else None
    if title_el is not None and title_el.text:
        title_el.text = insert_marker(title_el.text, marker)
    added = _add_genres(root, text, genres)
    if clean_html:
        _clean_html_in_fields(root)
    body = _pretty(root)
    return NfoResult(declaration + "\n" + body + "\n", before,
                     title_el.text if title_el is not None else None, added, fixed)


# ---------------------------------------------------------------------------
# Command sidecar ({new_stem}-jasna-command.txt)
# ---------------------------------------------------------------------------

def _fmt_time(epoch: Optional[float]) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch)) if epoch else "-"


def _fmt_duration(seconds: Optional[float]) -> str:
    if not seconds:
        return "-"
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m:02d}m {s:02d}s" if h else f"{m}m {s:02d}s"


def _audio_line(job: dict) -> str:
    """The sidecar's Audio line from the bridge's audio_result: what the
    output fix-up did to the audio, and whether the edit list was rewritten."""
    r = job.get("audio_result") or {}
    if r.get("from"):
        text = (f"{r.get('from')} -> {r.get('to')} {r.get('bitrate')} ({r.get('channels')}ch), "
                f"re-encoded by the bridge with ffmpeg after Jasna ({r.get('seconds')} s)")
    elif job.get("audio"):
        text = f"as Jasna wrote it (already {job['audio']}, or see Notes)"
    else:
        text = "as Jasna wrote it (copied from the source)"
    if r.get("edit_list"):
        text += "; edit list rewritten by the bridge (stream-copy remux)"
    return text


COMMAND_SIDECAR_SUFFIX = "-jasna-command.txt"
_SIDECAR_VERSION_RE = re.compile(r"^Jasna version\s*:\s*v?(\d+(?:\.\d+)+)\s*$", re.M)
# "Jasna 0.13.0": the Jasna release that made a restored file (0.15.0), under
# this parent. Deliberately not "Jasna-Batch ...": the user's name for them.
VERSION_TAG_PARENT = "Jasna version"
_VERSION_TAG_RE = re.compile(r"^Jasna \d+(?:\.\d+)+$", re.I)


def sidecar_jasna_version(text: str) -> Optional[str]:
    """The Jasna version a command sidecar records ("0.13.0"), or None when
    it says "unknown" or has no such line."""
    m = _SIDECAR_VERSION_RE.search(text)
    return m.group(1) if m else None


def version_tag(version: str) -> Optional[str]:
    """The tag naming a Jasna version: "0.13.0" or "v0.13.0" -> "Jasna 0.13.0";
    None for an empty or unknown version."""
    m = re.fullmatch(r"\s*v?(\d+(?:\.\d+)+)\s*", version or "")
    return f"Jasna {m.group(1)}" if m else None


def version_key(version: str) -> Tuple[int, ...]:
    """"0.12.10" sorts after "0.12.9"."""
    return tuple(int(p) for p in re.findall(r"\d+", version))


def is_version_tag(name: str) -> bool:
    return bool(_VERSION_TAG_RE.match((name or "").strip())) or (name or "").strip().lower() == VERSION_TAG_PARENT.lower()


def command_sidecar(job: dict, preset: Optional[Preset], plugin_version: str) -> str:
    """Text written next to the restored file: what ran, how long it took,
    where it came from. Modeled on the -whisper-command.txt sidecars."""
    cmd = job.get("command") or []
    lines = [
        f"Jasna batch (stash jasna-batch plugin {plugin_version})",
        f"Jasna version    : {job.get('jasna_version') or 'unknown'}",
        f"Preset           : {job.get('preset')}" + (f"  # {preset.comment}" if preset and preset.comment else ""),
        f"Preset flags     : {' '.join(job.get('flags') or [])}",
        *([f"Upscale          : {UPSCALE_METHOD}, before Jasna"] if has_upscale(job.get("flags") or []) else []),
        *(["Colour LUT       : per video (colour cast, lifted blacks), see the .lut.json next to this file"]
          if has_auto_lut(job.get("flags") or []) else []),
        f"Source file      : {job.get('stash_source')}",
        f"Source size      : {(job.get('source_bytes') or 0) / 1e9:.2f} GB",
        f"Output file      : {job.get('stash_output')}",
        f"Output size      : {(job.get('output_bytes') or 0) / 1e9:.2f} GB",
        "Audio            : " + _audio_line(job),
        f"Queued           : {_fmt_time(job.get('created'))}",
        f"Started          : {_fmt_time(job.get('started'))}",
        f"Finished         : {_fmt_time(job.get('finished'))}",
        f"Duration         : {_fmt_duration(job.get('duration_s'))}",
        f"Exit code        : {job.get('exit_code')}",
        f"Attempts         : {job.get('attempts')}",
        f"Bridge job id    : {job.get('id')}",
        f"Bridge node      : {job.get('node') or 'unknown'}" + (f" ({job.get('node_url')})" if job.get("node_url") else ""),
        f"Stash scene id   : {job.get('scene_id')} (the original)",
        "",
        "Command:",
        " ".join(shlex.quote(c) for c in cmd),
        "",
    ]
    if job.get("notes"):
        lines += ["Notes:"] + [f"  - {n}" for n in job["notes"]] + [""]
    return "\n".join(lines)
