"""Tests for av1-compress (no Stash or worker needed): from the plugin folder,
python3 -m unittest discover -s tests"""
import importlib.util
import io
import os
import sys
import unittest
from contextlib import redirect_stderr

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import av1_compress_core as core  # noqa: E402

spec = importlib.util.spec_from_file_location("plugin", os.path.join(HERE, "av1-compress.py"))
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

DL = "/storage/pool/.pr0n/Sorted/Jasna DL"


def scene(sid, path, rate=8_000_000, codec="h264", tags=()):
    return {"id": str(sid), "title": "", "files": [{"path": path, "video_codec": codec, "bit_rate": rate, "size": 1}],
            "tags": [{"id": "t" + n, "name": n} for n in tags]}


class SettingsTest(unittest.TestCase):
    def test_defaults(self):
        s = core.Settings({})
        self.assertEqual((s.worker_url, s.target_vmaf, s.max_size_ratio, s.auto_queue, s.batch_size, s.purge_min_age),
                         (core.DEFAULT_WORKER, 97.5, 0.75, False, 10, 7.0))
        self.assertEqual(s.job_params(), {"target_vmaf": 97.5, "max_size_ratio": 0.75})

    def test_parsing(self):
        s = core.Settings({"targetVmaf": " 98.5 ", "maxSizeRatio": "70%", "skipFpsAbove": 50, "autoQueue": True,
                           "batchSize": 0, "purgeMinAgeDays": 0, "roots": f"{DL}/ , /x", "workerUrl": "http://h:1/"})
        self.assertEqual((s.target_vmaf, s.max_size_ratio, s.batch_size, s.purge_min_age, s.worker_url),
                         (98.5, 0.70, 10, 0, "http://h:1"))
        self.assertEqual(s.roots, [DL, "/x"])
        self.assertEqual(s.job_params()["skip_fps_above"], 50)
        self.assertEqual(core.Settings({"maxSizeRatio": "0.6"}).max_size_ratio, 0.6)

    def test_verify_settings(self):
        s = core.Settings({"verifyVmaf": "97", "verifyFloor": " 95.5 ", "reviewBandPct": "0"})
        self.assertEqual(s.job_params(), {"target_vmaf": 97.5, "max_size_ratio": 0.75, "verify_vmaf": 97.0,
                                          "verify_floor": 95.5, "review_band_pct": 0.0})
        self.assertIn("misses are rejected", s.verify_summary())
        self.assertIn("mean >= 97 (target - 0.5), every window >= 95 (target - 2.5); a miss up to 1%",
                      core.Settings({}).verify_summary())
        for raw in ({"verifyVmaf": "96", "verifyFloor": "97"}, {"reviewBandPct": "50"}, {"verifyFloor": "x"}):
            with self.assertRaises(ValueError):
                core.Settings(raw)

    def test_review_job_line(self):
        j = {"path": "/x/MEYD-156.mp4", "state": "review", "review": {"why": "mean VMAF 96.80 is under 97"}}
        self.assertEqual(core.describe_job(j), "[review] MEYD-156.mp4: needs a decision: mean VMAF 96.80 is under 97")
        self.assertIn("AV1 tag", core.eligibility(scene(1, DL + "/a.mp4", tags=[core.TAG_REVIEW]), [DL]))

    def test_bad_values(self):
        for raw in ({"targetVmaf": "high"}, {"targetVmaf": "30"}, {"targetVmaf": "101"}):
            with self.assertRaises(ValueError):
                core.Settings(raw)


class EligibilityTest(unittest.TestCase):
    def test_rules(self):
        roots = [DL]
        self.assertEqual(core.eligibility(scene(1, DL + "/A/a.mp4"), roots), "")
        self.assertIn("roots", core.eligibility(scene(2, DL + "X/a.mp4"), roots))
        self.assertIn("AV1 tag", core.eligibility(scene(3, DL + "/a.mp4", tags=["AV1: skipped"]), roots))
        self.assertIn("AV1 tag", core.eligibility(scene(4, DL + "/a.mp4", tags=["AV1: restored"]), roots))
        self.assertEqual(core.eligibility(scene(5, DL + "/a.mp4", tags=["AV1 target"]), roots), "")
        self.assertEqual(core.eligibility(scene(6, DL + "/a.mp4", codec="av1"), roots), "already AV1")

    def test_pick_by_bitrate(self):
        scenes = [scene(1, DL + "/a.mp4", 5e6), scene(2, DL + "/b.mp4", 14e6), scene(3, DL + "/c.mp4", 9e6),
                  scene(4, DL + "/d.mp4", 20e6, tags=["AV1: compressed"])]
        self.assertEqual([s["id"] for s in core.pick(scenes, [DL], 2)], ["2", "3"])
        self.assertEqual(len(core.pick(scenes, [DL])), 3)


class FakeStash:
    def __init__(self, scenes):
        self.by_id = {s["id"]: s for s in scenes}
        self.tag_calls = []

    def scene(self, sid):
        return self.by_id.get(str(sid))

    def scenes(self, root=None, tag=None):
        for s in self.by_id.values():
            if tag and tag not in core.tag_names(s):
                continue
            if root and not core.target_file(s, [root]):
                continue
            yield s

    def tags(self, sid, add=(), remove=()):
        self.tag_calls.append((sid, tuple(add), tuple(remove)))

    def libraries(self):
        return ["/storage/pool/.pr0n/Sorted/Censored", DL]

    def plugins(self):
        return {"trigger-tag-gate": {"version": "0.2.0", "enabled": True}}

    def tag_id(self, name, create=True, parent=None):
        return "1"


class FakeWorker:
    def __init__(self):
        self.calls = []
        self.done = set()

    def roots(self):
        return [DL]

    def health(self):
        return {"version": "0.1.0", "tools": {"av1_qsv": True}, "roots": {DL: True},
                "trash_root": "/storage/pool/.pr0n/Sorted/z_trash", "stash": True}

    def submit(self, path, scene_id, params, force=False):
        self.calls.append(("submit", path, scene_id, params, force))
        if path in self.done and not force:
            return 409, {"message": "already done"}
        return 201, {"job": {"id": "j" + scene_id}}

    def call(self, method, path, body=None, **kw):
        self.calls.append((method, path, body))
        if path == "/restore":
            return 200, {"orig_size": 5e9, "av1_trash": "/t/a.mp4.av1"}
        if path == "/purge":
            key = "would_purge" if body["dry_run"] else "purged"
            return 200, {key: [{"trash": "/t/a.mp4", "bytes": 4e9}], "kept_too_young": [], "bytes": 4e9}
        return 200, {}


def tasks(scenes, settings=None, dry=False):
    cfg = core.Settings(settings or {})
    st, wk = FakeStash(scenes), FakeWorker()
    return plugin.Tasks(st, wk, cfg, dry), st, wk


def quiet(fn, *a):
    buf = io.StringIO()
    with redirect_stderr(buf):
        fn(*a)
    return buf.getvalue()


class TasksTest(unittest.TestCase):
    def test_queue_top_highest_bitrate(self):
        sc = [scene(i, f"{DL}/{i}.mp4", rate=i * 1e6) for i in range(1, 15)] + [scene(99, "/elsewhere/z.mp4", 9e9)]
        t, st, wk = tasks(sc, {"batchSize": 3, "targetVmaf": "98"})
        quiet(t.queue_eligible, 3)
        subs = [c for c in wk.calls if c[0] == "submit"]
        self.assertEqual([c[2] for c in subs], ["14", "13", "12"])
        self.assertEqual(subs[0][3], {"target_vmaf": 98.0, "max_size_ratio": 0.75})

    def test_dry_run_submits_nothing(self):
        t, st, wk = tasks([scene(1, DL + "/a.mp4")], dry=True)
        out = quiet(t.queue_eligible, None)
        self.assertEqual(wk.calls, [])
        self.assertIn("would queue scene 1", out)

    def test_queue_tagged_forces_and_removes_tag(self):
        t, st, wk = tasks([scene(1, DL + "/a.mp4", tags=["AV1: queue", "AV1: skipped"]),
                           scene(2, "/elsewhere/b.mp4", tags=["AV1: queue"])])
        out = quiet(t.queue_tagged)
        self.assertEqual([(c[2], c[4]) for c in wk.calls if c[0] == "submit"], [("1", True)])
        self.assertEqual(st.tag_calls, [("1", (), ("AV1: queue",))])
        self.assertIn("tag left on", out)

    def test_queue_scene_respects_switch(self):
        t, st, wk = tasks([scene(1, DL + "/a.mp4")])
        quiet(t.queue_scene, "1")
        self.assertEqual(wk.calls, [])
        t, st, wk = tasks([scene(1, DL + "/a.mp4"), scene(2, DL + "/b.mp4", tags=["AV1: failed"])],
                          {"autoQueue": True})
        quiet(t.queue_scene, "1")
        quiet(t.queue_scene, "2")
        quiet(t.queue_scene, "3")
        self.assertEqual([c[2] for c in wk.calls if c[0] == "submit"], ["1"])

    def test_restore_swaps_tags(self):
        t, st, wk = tasks([scene(1, DL + "/a.mp4", tags=["AV1: restore", "AV1: compressed"])])
        quiet(t.restore_tagged)
        self.assertEqual(wk.calls, [("POST", "/restore", {"path": DL + "/a.mp4"})])
        self.assertEqual(st.tag_calls, [("1", ("AV1: restored",), ("AV1: restore", "AV1: compressed"))])

    def test_purge_passes_age_and_dry_run(self):
        t, st, wk = tasks([], {"purgeMinAgeDays": 3}, dry=True)
        out = quiet(t.purge)
        self.assertEqual(wk.calls, [("POST", "/purge", {"dry_run": True, "min_age_days": 3})])
        self.assertIn("would delete /t/a.mp4", out)
        self.assertIn("4.0 GB would be freed", out)

    def test_check_runs(self):
        t, st, wk = tasks([scene(1, DL + "/a.mp4")])
        out = quiet(t.check)
        self.assertNotIn("\x01e\x02", out, out)
        self.assertIn("1 eligible", out)

    def test_check_flags_trash_inside_a_library(self):
        t, st, wk = tasks([])
        st.libraries = lambda: ["/storage/pool/.pr0n/Sorted"]
        self.assertIn("\x01w\x02trash root /storage/pool/.pr0n/Sorted/z_trash is inside a Stash library", quiet(t.check))


if __name__ == "__main__":
    unittest.main()
