"""Pure logic for av1-compress (no Stash, no network): settings, which scenes
are eligible, what a job asks the worker for. Tested in tests/test_core.py."""
from __future__ import annotations

TAG_PARENT = "AV1"
TAG_PREFIX = "AV1: "
TAG_QUEUE = "AV1: queue"
TAG_RESTORE = "AV1: restore"
TAG_RESTORED = "AV1: restored"
TAG_COMPRESSED = "AV1: compressed"
TAG_SKIPPED = "AV1: skipped"
TAG_FAILED = "AV1: failed"
TAG_REVIEW = "AV1: needs review"
ALL_TAGS = [TAG_COMPRESSED, TAG_SKIPPED, TAG_FAILED, TAG_REVIEW, TAG_QUEUE, TAG_RESTORE, TAG_RESTORED]

DEFAULT_WORKER = "http://192.168.11.92:8795"
DEFAULT_TARGET = 97.5
DEFAULT_RATIO = 0.75
DEFAULT_BATCH = 10
DEFAULT_PURGE_AGE = 7.0


def _num(value, default, lo=None, hi=None, kind=float):
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    try:
        v = kind(str(value).strip().rstrip("%")) if isinstance(value, str) else kind(value)
    except ValueError:
        raise ValueError(f"not a number: {value!r}")
    if (lo is not None and v < lo) or (hi is not None and v > hi):
        raise ValueError(f"{value!r} is outside {lo}-{hi}")
    return v


class Settings:
    """The plugin settings, with defaults. NUMBER settings Stash leaves unset
    come as missing or 0; text ones may carry a stray % sign."""
    def __init__(self, raw: dict):
        raw = raw or {}
        self.worker_url = (str(raw.get("workerUrl") or "").strip() or DEFAULT_WORKER).rstrip("/")
        self.worker_token = str(raw.get("workerToken") or "").strip()
        self.target_vmaf = _num(raw.get("targetVmaf"), DEFAULT_TARGET, 50, 100)
        ratio = _num(raw.get("maxSizeRatio"), DEFAULT_RATIO, 0.01, 100)
        self.max_size_ratio = ratio / 100 if ratio > 1 else ratio          # "75" or "75%" means 0.75
        self.skip_fps_above = _num(raw.get("skipFpsAbove"), 0.0, 0) or 0.0
        self.auto_queue = bool(raw.get("autoQueue"))
        self.batch_size = int(_num(raw.get("batchSize"), DEFAULT_BATCH, 0)) or DEFAULT_BATCH
        age = raw.get("purgeMinAgeDays")
        self.purge_min_age = DEFAULT_PURGE_AGE if age in (None, "") else _num(age, DEFAULT_PURGE_AGE, 0)
        self.roots = [r.strip().rstrip("/") for r in str(raw.get("roots") or "").split(",") if r.strip()]
        # blank: the worker derives them from the target (mean: target - 0.5, floor: target - 2.5, band 1%)
        self.verify_vmaf = _num(raw.get("verifyVmaf"), None, 50, 100)
        self.verify_floor = _num(raw.get("verifyFloor"), None, 50, 100)
        if self.verify_vmaf is not None and self.verify_floor is not None and self.verify_floor > self.verify_vmaf:
            raise ValueError("Verify floor must not be above Verify VMAF")
        self.review_band_pct = _num(raw.get("reviewBandPct"), None, 0, 20)

    def job_params(self) -> dict:
        p = {"target_vmaf": self.target_vmaf, "max_size_ratio": self.max_size_ratio}
        if self.skip_fps_above > 0:
            p["skip_fps_above"] = self.skip_fps_above
        for key in ("verify_vmaf", "verify_floor", "review_band_pct"):    # worker 0.5.0+
            if getattr(self, key) is not None:
                p[key] = getattr(self, key)
        return p

    def verify_summary(self) -> str:
        vt = f"{self.verify_vmaf:g}" if self.verify_vmaf is not None else f"{self.target_vmaf - 0.5:g} (target - 0.5)"
        fl = f"{self.verify_floor:g}" if self.verify_floor is not None else f"{self.target_vmaf - 2.5:g} (target - 2.5)"
        band = self.review_band_pct if self.review_band_pct is not None else 1.0
        return (f"verify mean >= {vt}, every window >= {fl}; "
                + (f"a miss up to {band:g}% asks for a decision" if band else "misses are rejected (no review)"))


def under(path: str, root: str) -> bool:
    path, root = path.rstrip("/"), root.rstrip("/")
    return path == root or path.startswith(root + "/")


def under_any(path: str, roots) -> bool:
    return any(under(path, r) for r in roots)


def tag_names(scene: dict) -> set[str]:
    return {t["name"] for t in scene.get("tags") or []}


def has_av1_tag(scene: dict) -> bool:
    return any(n == TAG_PARENT or n.startswith(TAG_PREFIX) for n in tag_names(scene))


def target_file(scene: dict, roots) -> dict | None:
    """The scene's first file under a root (Jasna DL scenes have one file)."""
    for f in scene.get("files") or []:
        if under_any(f.get("path") or "", roots):
            return f
    return None


def eligibility(scene: dict, roots) -> str:
    """'' when the scene should be queued, else why not."""
    f = target_file(scene, roots)
    if f is None:
        return "no file under the worker's roots"
    if has_av1_tag(scene):
        return "already has an AV1 tag (" + ", ".join(sorted(n for n in tag_names(scene)
                                                              if n.startswith(TAG_PREFIX) or n == TAG_PARENT)) + ")"
    if str(f.get("video_codec") or "").lower() == "av1":
        return "already AV1"
    return ""


def pick(scenes, roots, limit: int | None = None):
    """Eligible scenes, highest video bitrate first, at most limit."""
    out = [s for s in scenes if not eligibility(s, roots)]
    out.sort(key=lambda s: -(target_file(s, roots).get("bit_rate") or 0))
    return out[:limit] if limit else out


def gb(n) -> str:
    return f"{(n or 0) / 1e9:.1f} GB"


def describe_job(j: dict) -> str:
    name = (j.get("path") or "").rsplit("/", 1)[-1]
    state = j.get("state")
    if state == "done":
        r = j.get("result") or {}
        extra = (f"ICQ {r.get('icq')}, {r.get('size_ratio', 0):.0%} of the file, "
                 f"verify VMAF {r.get('verify_vmaf')} (target {r.get('target_vmaf')})")
    elif state == "skipped":
        extra = j.get("reason") or ""
    elif state == "failed":
        extra = j.get("error") or ""
    elif state == "review":
        extra = "needs a decision: " + ((j.get("review") or {}).get("why") or j.get("reason") or "")
    elif state == "running":
        extra = f"{j.get('stage')} {float(j.get('progress') or 0):.0%} {j.get('note') or ''}".strip()
    else:
        extra = j.get("note") or ""
    return f"[{state}] {name}" + (f": {extra}" if extra else "")
