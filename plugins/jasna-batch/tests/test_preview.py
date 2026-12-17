"""Tests for jasna_batch_preview (the Jasna tab's colour preview):
python3 -m unittest discover -s tests  (the real-LUT test needs numpy)."""
import base64
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import jasna_batch_core as core  # noqa: E402
import jasna_batch_preview as pv  # noqa: E402

try:
    import numpy  # noqa: F401
    import jasna_batch_lut as LUT
except ImportError:
    LUT = None

HAVE_FFMPEG = bool(shutil.which("ffmpeg"))


def load(path):
    with open(path) as f:
        return json.load(f)


def preset(flags):
    return core.Preset("P", flags.split())


class FakeL:
    """jasna_batch_lut's surface, without numpy or measuring."""
    FRAMES, SAMPLE_W, METHOD = 80, 320, 2
    WARM_LO, WARM_HI, WARM_MIN, SKIN_FULL, SKIN_NONE, BLACK_MIN, BLACK_TARGET = .06, .18, .12, .28, .30, 29.0, 18.0
    BASE_LUT = "/x/Base.cube"
    LutError = RuntimeError

    def __init__(self):
        self.runs = []

    @staticmethod
    def sidecar_paths(source):
        stem = os.path.splitext(source)[0]
        return stem + ".lut.json", stem + ".lut.cube"

    @staticmethod
    def blend_for(warmth, skin):
        return 0.5 if warmth >= 0.12 else 0.0

    @staticmethod
    def black_fix_floor(rec):
        f = rec.get("black_floor")
        return f if f is not None and f >= 29 else None

    def run(self, source, fallback_dir=None, remeasure=False):
        j, _ = self.sidecar_paths(source)
        how = "earlier measurement" if os.path.exists(j) else "measured"
        if not os.path.exists(j):
            with open(j, "w") as f:
                json.dump({"blend": 0.4, "method": 2, "black_floor": 31}, f)
        self.runs.append(source)
        return {"lut": None, "blend": load(j)["blend"], "how": how}

    @staticmethod
    def video_info(path):
        return {"w": 64, "h": 48, "duration": 10.0}


def fake_ffmpeg(calls):
    def run(cmd):
        calls.append(cmd)
        with open(cmd[-1], "wb") as f:
            f.write(b"img")
        return b""
    return run


class PlanTest(unittest.TestCase):
    def test_what_a_preset_does_to_colours(self):
        self.assertEqual(pv.colour_plan(preset("--codec h264 --auto-lut --sharpen 0.1")),
                         {"kind": "auto-lut", "lut": None, "sharpen": 0.1})
        self.assertEqual(pv.colour_plan(preset("--lut=/a/b.cube --codec h264")),
                         {"kind": "lut", "lut": "/a/b.cube", "sharpen": 0.0})
        self.assertEqual(pv.colour_plan(preset("--codec h264"))["kind"], "none")

    def test_the_filter_follows_the_calibration(self):
        cal = dict(pv.CALIBRATION)
        self.assertEqual(pv.grade_filter(cal, "/a b/c:d.cube", 0.1),
                         "lut3d=file=/a b/c\\\\:d.cube:interp=trilinear,cas=strength=0.6425")
        self.assertEqual(pv.grade_filter(dict(cal, order=("sharpen", "lut"), interp="tetrahedral", cas=(0, 1)),
                                         "/c.cube", 0.2),
                         "cas=strength=0.2,lut3d=file=/c.cube:interp=tetrahedral")
        self.assertTrue(cal["calibrated"])
        self.assertIsNone(pv.grade_filter(cal, None, 0))

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_lut_paths_with_quotes_and_graph_characters_reach_ffmpeg(self):
        # DVDPS-964: "Rio Hamasaki's ..." lost its apostrophe on the way into lut3d
        with tempfile.TemporaryDirectory() as tmp:
            folder = os.path.join(tmp, "Rio Hamasaki's: a,b[c];d\\e")
            os.makedirs(folder)
            cube = os.path.join(folder, "x's.cube")
            with open(cube, "w") as f:
                f.write("LUT_3D_SIZE 2\n" + "".join(f"{r} {g} {b}\n" for b in (0, 1) for g in (0, 1) for r in (0, 1)))
            vf = pv.grade_filter(dict(pv.CALIBRATION), cube, 0.1)
            done = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=16x16",
                                   "-frames:v", "1", "-vf", vf, "-f", "null", "-"], capture_output=True)
            self.assertEqual(done.returncode, 0, done.stderr.decode())

    def test_players_matrix(self):
        self.assertEqual(pv.player_matrix("bt709", 480), "bt709")
        self.assertEqual(pv.player_matrix("smpte170m", 1080), "bt601")
        self.assertEqual(pv.player_matrix(None, 480), "bt601")
        self.assertEqual(pv.player_matrix("unknown", 720), "bt709")
        self.assertEqual(pv.player_matrix(None, 576), "bt601")       # PAL SD; mpv and Jasna 0.13.1 agree
        self.assertEqual(pv.player_matrix(None, 600), "bt709")

    def test_jasnas_matrix_by_version(self):
        now, old = pv.CALIBRATION, dict(pv.CALIBRATION, jasna_matrix="bt709")
        self.assertEqual(pv.jasna_matrix(now, "bt601"), "bt601")     # 0.13.1 keeps the source's
        self.assertFalse(pv.retagged(now, "bt601"))
        self.assertIsNone(pv.display_filter(now, "bt601"))
        self.assertEqual(pv.jasna_matrix(old, "bt601"), "bt709")     # 0.13.0 read all as BT.709
        self.assertTrue(pv.retagged(old, "bt601"))
        self.assertFalse(pv.retagged(old, "bt709"))

    def test_frames_spread_over_the_middle(self):
        self.assertEqual(pv.times(100, 3), [10.0, 50.0, 90.0])
        with self.assertRaises(pv.PreviewError):
            pv.times(0)

    def test_pikpak_cost(self):
        self.assertIsNone(pv.cost("/storage/a.mp4", False))
        c = pv.cost("/mnt/pikpak/Scraped/a.mp4", False)
        self.assertEqual((c["seeks"], c["measure"]), (86, True))
        self.assertEqual(pv.cost("/mnt/pikpak/Scraped/a.mp4", True)["seeks"], 6)


class PreviewTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.src = os.path.join(self.dir, "ABC-001.mp4")
        open(self.src, "wb").close()
        self.L = FakeL()
        self.calls = []

    def test_auto_lut_measures_like_the_job_and_shows_frames(self):
        out = pv.preview(self.L, self.src, preset("--auto-lut --sharpen 0.1"), run=fake_ffmpeg(self.calls))
        self.assertEqual(self.L.runs, [self.src])
        self.assertEqual(out["colour"]["how"], "measured")
        self.assertTrue(out["colour"]["black_fix"])
        self.assertEqual(len(out["frames"]), pv.FRAMES)
        self.assertEqual(base64.b64decode(out["frames"][0]["after"]), b"img")
        self.assertTrue(out["calibrated"])
        # one seek per frame: the graded frame is made from the decoded PNG, not the source again
        self.assertEqual(sum(1 for c in self.calls if self.src in c), pv.FRAMES)
        self.assertIn("this video needs no colour change: the auto LUT leaves it as it is", out["notes"])

    def test_a_preset_without_a_lut_changes_nothing(self):
        out = pv.preview(self.L, self.src, preset("--codec h264"), run=fake_ffmpeg(self.calls))
        self.assertEqual(self.L.runs, [])
        self.assertIsNone(out["filter"])
        self.assertIn("this preset has no LUT: colours stay as they are", out["notes"])

    def test_pikpak_asks_first_with_the_cost(self):
        src = "/mnt/pikpak/Scraped/X/x.mp4"
        orig = os.path.exists
        os.path.exists = lambda p: True if p == src else orig(p)
        try:
            out = pv.preview(self.L, src, preset("--auto-lut"), run=fake_ffmpeg(self.calls))
        finally:
            os.path.exists = orig
        self.assertEqual(out["confirm"]["seeks"], 86)
        self.assertEqual(self.calls, [])

    def _color_cast_db(self, **over):
        db = os.path.join(self.dir, "state.sqlite")
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE results (scene_id INTEGER PRIMARY KEY, path TEXT, oshash TEXT, method TEXT,"
                    " status TEXT, scanned_at REAL, data TEXT)")
        row = dict(path=self.src, oshash="abc", method="80f@320m2", status="ok",
                   data=json.dumps({"warmth": 0.15, "skin_rg": 0.2, "rg": 0.1, "bg": -0.05, "black_floor": 25,
                                    "blend": 0.9, "size": "64x48", "frames": 80, "frames_measured": 80,
                                    "source": "measured"}))
        row.update(over)
        con.execute("INSERT INTO results VALUES (7, :path, :oshash, :method, :status, 0, :data)", row)
        con.commit()
        con.close()
        return db

    def test_color_cast_measurement_becomes_the_sidecar(self):
        db = self._color_cast_db()
        out = pv.preview(self.L, self.src, preset("--auto-lut"), scene_id="7", oshash="abc", state_db=db,
                         run=fake_ffmpeg(self.calls))
        rec = load(self.L.sidecar_paths(self.src)[0])
        self.assertEqual(rec["blend"], 0.5)          # today's cut-offs, not the stored 0.9
        self.assertFalse(rec["black_fix"])
        self.assertEqual(out["colour"]["how"], "color-cast's measurement")

    def test_a_stale_color_cast_result_is_not_used(self):
        for over in ({"oshash": "other"}, {"method": "80f@320m1"}, {"status": "error"}):
            db = self._color_cast_db(**over)
            self.assertIsNone(pv.color_cast_record(self.L, db, "7", self.src, "abc"))
            os.remove(db)


@unittest.skipUnless(LUT and HAVE_FFMPEG, "needs numpy and ffmpeg")
class RealFfmpegTest(unittest.TestCase):
    def test_a_lut_changes_the_frame_and_none_keeps_it(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        src = os.path.join(d, "clip.mp4")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=10:duration=3",
                        "-pix_fmt", "yuv420p", "-colorspace", "bt709", "-color_primaries", "bt709",
                        "-color_trc", "bt709", src], check=True)
        sd = os.path.join(d, "sd.mp4")                              # untagged SD: BT.601 to players
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=10:duration=3",
                        "-pix_fmt", "yuv420p", sd], check=True)
        cube = os.path.join(d, "warm.cube")
        n = 2
        with open(cube, "w") as f:
            f.write(f"LUT_3D_SIZE {n}\n")
            for b in range(n):
                for g in range(n):
                    for r in range(n):
                        f.write(f"{r * 0.5:.3f} {g:.3f} {b:.3f}\n")     # halves red
        out = pv.preview(LUT, src, core.Preset("L", ["--lut", cube]), frames=2)
        same = pv.preview(LUT, src, core.Preset("N", ["--codec", "h264"]), frames=2)
        self.assertNotEqual(out["frames"][0]["before"], out["frames"][0]["after"])
        self.assertEqual(same["frames"][0]["before"], same["frames"][0]["after"])
        self.assertEqual(out["size"], "160x120")
        # untagged SD: Jasna 0.13.1 works in BT.601 like players, so no colour step = the source
        kept = pv.preview(LUT, sd, core.Preset("N", ["--codec", "h264"]), frames=1)
        self.assertEqual(kept["frames"][0]["before"], kept["frames"][0]["after"])
        self.assertEqual(kept["colour"]["matrix"], {"source": "bt601", "jasna": "bt601", "retagged": False})
        # 0.13.0 read it as BT.709 and the bridge re-tagged the output BT.601: no step = the source,
        # and a LUT's round trip ends where it began
        old = dict(pv.CALIBRATION, jasna_matrix="bt709")
        kept = pv.preview(LUT, sd, core.Preset("N", ["--codec", "h264"]), frames=1, cal=old)
        self.assertEqual(kept["frames"][0]["before"], kept["frames"][0]["after"])
        self.assertEqual(kept["colour"]["matrix"], {"source": "bt601", "jasna": "bt709", "retagged": True})
        ident = os.path.join(d, "ident.cube")
        with open(ident, "w") as f:
            f.write("LUT_3D_SIZE 2\n" + "".join(f"{r} {g} {b}\n" for b in (0, 1) for g in (0, 1) for r in (0, 1)))
        for c in (pv.CALIBRATION, old):
            round_trip = pv.preview(LUT, sd, core.Preset("I", ["--lut", ident]), frames=1, cal=c)
            st = round_trip["frames"][0]["stats"]
            self.assertAlmostEqual(st["before"]["luma"], st["after"]["luma"], delta=0.5)
            self.assertEqual("format=yuv444p16le" in round_trip["filter"], c is old)


if __name__ == "__main__":
    unittest.main()


class LivePresetsTest(unittest.TestCase):
    """0.21.1: check_presets without a draft lists the live setting for
    jav-scout's Jasna tab, with what it needs to know of each preset."""

    def setUp(self):
        import importlib.util
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        spec = importlib.util.spec_from_file_location("jasna_batch_plugin", os.path.join(here, "jasna-batch.py"))
        self.jb = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.jb)

    def run_for(self, settings):
        return self.jb.Run(object(), self.jb.Config(dict(settings, targetRoot="/out"), {}))

    def test_the_live_setting_with_each_presets_traits(self):
        run = self.run_for({"presets": "A = --codec h264; B = -pre-upscale --auto-lut --codec h264; "
                                       "C = --upscale --lut /l/x.cube; D = --upscale 2 --codec h264; bad",
                            "bridgeUrl": "one = http://a:1/jasna only=A; two = http://b:1/jasna only=B, C"})
        out = run.check_presets(None)
        by = {p["name"]: p for p in out["presets"]}
        self.assertEqual([(by[n]["upscale"], by[n]["auto_lut"], by[n]["lut"]) for n in "ABCD"],
                         [(False, False, None), (True, True, None), (True, False, "/l/x.cube"), (False, False, None)])
        self.assertEqual(by["B"]["tag"], "Jasna-Batch Queue: B")
        self.assertEqual((by["A"]["nodes"], by["C"]["nodes"], by["D"]["nodes"]), (["one"], ["two"], []))
        self.assertTrue(any("'bad'" in p for p in out["problems"]))
        self.assertTrue(any("'D': no bridge node takes it" in p for p in out["problems"]))
        self.assertEqual(out["upscale_max_height"], core.UPSCALE_MAX_HEIGHT)

    def test_a_draft_is_still_read_as_given(self):
        out = self.run_for({"presets": "A = --codec h264"}).check_presets("Z = --codec hevc")
        self.assertEqual([p["name"] for p in out["presets"]], ["Z"])


@unittest.skipUnless(LUT and HAVE_FFMPEG, "needs numpy and ffmpeg")
class AdjustTest(unittest.TestCase):
    """0.22: render with the user's values, frame statistics, manual save and reset."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        self.src = os.path.join(self.d, "clip.mp4")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=10:duration=3",
                        "-pix_fmt", "yuv420p", self.src], check=True)
        base = os.path.join(self.d, "base.cube")
        n = 4
        with open(base, "w") as f:                    # warms nothing, cools a little: any change will do
            f.write(f"LUT_3D_SIZE {n}\n")
            for b in range(n):
                for g in range(n):
                    for r in range(n):
                        f.write(f"{r / (n - 1) * 0.9:.4f} {g / (n - 1):.4f} {min(1, b / (n - 1) * 1.1):.4f}\n")
        self.old_base, LUT.BASE_LUT = LUT.BASE_LUT, base
        self.addCleanup(setattr, LUT, "BASE_LUT", self.old_base)
        with open(LUT.sidecar_paths(self.src)[0], "w") as f:
            json.dump({"blend": round(LUT.blend_for(0.15, 0.2), 4), "manual": False, "method": LUT.METHOD, "warmth": 0.15, "skin_rg": 0.2,
                       "rg": 0.1, "bg": -0.05, "black_floor": 31.0, "black_fix": True, "frames_measured": 80}, f)
        self.auto = core.Preset("A", ["--auto-lut", "--sharpen", "0.1"])

    def test_pre_029_manual_blocks_read_their_floor_as_measured(self):
        path = LUT.sidecar_paths(self.src)[0]
        rec = load(path)
        rec.update(manual=True, blend=0.1, wb=0.1, black_fix=True, black_floor=27.0,
                   auto={"blend": 0.5, "black_floor": 31.0, "black_fix": True, "wb": 0.55, "skin_hue": 0.0})
        with open(path, "w") as f:
            json.dump(rec, f)
        self.assertEqual(pv.auto_values(LUT, rec)["measured_floor"], 31.0)
        pv.reset_auto(LUT, self.src)
        rec = load(path)
        self.assertEqual((rec["black_floor"], rec["wb"]), (31.0, LUT.WB_STRENGTH))
        self.assertEqual(LUT.black_fix_floor(rec), 28.4)

    def test_a_render_with_the_users_values_saves_nothing(self):
        before = load(LUT.sidecar_paths(self.src)[0])
        out = pv.preview(LUT, self.src, self.auto, frames=2,
                         adjust={"blend": 0.2, "black_fix": False, "black_floor": None})
        self.assertEqual(out["colour"]["applied"]["source"], "adjusted (not saved)")
        self.assertEqual(out["colour"]["auto"]["black_fix"], True)
        self.assertEqual(out["colour"]["base_lut"]["size"], 4)
        self.assertEqual(len(out["colour"]["base_lut"]["rows"]), 4 ** 3 * 3)
        st = out["frames"][0]["stats"]
        self.assertEqual(set(st["before"]), {"warmth", "black", "luma", "skin_rg", "skin_hue"})
        self.assertNotEqual(st["before"]["warmth"], st["after"]["warmth"])
        after = load(LUT.sidecar_paths(self.src)[0])
        self.assertEqual({k: after[k] for k in ("blend", "manual", "black_floor")},
                         {k: before[k] for k in ("blend", "manual", "black_floor")})
        with self.assertRaises(pv.PreviewError):
            pv.preview(LUT, self.src, core.Preset("N", ["--codec", "h264"]), frames=1,
                       adjust={"blend": 0.2, "black_fix": False})
        with self.assertRaises(pv.PreviewError):
            pv.clean_adjust({"blend": 3, "black_fix": False})

    def test_save_manual_then_reset(self):
        out = pv.save_manual(LUT, self.src, {"blend": 0.3, "black_fix": True, "black_floor": 40})
        rec = load(LUT.sidecar_paths(self.src)[0])
        self.assertEqual((rec["manual"], rec["blend"], rec["black_floor"], rec["black_fix"]), (True, 0.3, 40, True))
        # 0.29: the rule corrects from 18 + 0.8 * (31 - 18) = 28.4; the measured floor is kept beside it
        self.assertEqual(rec["auto"], {"blend": round(LUT.blend_for(0.15, 0.2), 4), "black_floor": 28.4, "measured_floor": 31.0,
                                       "black_fix": True, "wb": LUT.WB_STRENGTH, "skin_hue": 0.0})
        self.assertEqual(rec["wb"], 0.0)                 # the adjustment had no white balance
        self.assertEqual(out["how"], "manual")
        self.assertTrue(os.path.exists(LUT.sidecar_paths(self.src)[1]))
        # a second save keeps the measured values, not the first save's
        pv.save_manual(LUT, self.src, {"blend": 0.0, "black_fix": False, "black_floor": None})
        self.assertEqual(load(LUT.sidecar_paths(self.src)[0])["auto"]["measured_floor"], 31.0)
        # and the preview shows what the job will use now
        prev = pv.preview(LUT, self.src, self.auto, frames=1)
        self.assertEqual(prev["colour"]["applied"]["source"], "manual")
        self.assertEqual(prev["colour"]["auto"]["black_floor"], 28.4)
        self.assertEqual(prev["colour"]["measured"]["black_floor"], 31.0)
        pv.reset_auto(LUT, self.src)
        rec = load(LUT.sidecar_paths(self.src)[0])
        self.assertEqual((rec["manual"], rec["black_floor"], "auto" in rec), (False, 31.0, False))
        self.assertEqual(rec["wb"], LUT.WB_STRENGTH)
        self.assertEqual(rec["blend"], round(LUT.blend_for(0.15, 0.2), 4))

    def test_skin_hue_adjustment_save_and_reset(self):
        plain = pv.preview(LUT, self.src, self.auto, frames=1, adjust={"blend": 0, "wb": 0, "black_fix": False})
        turned = pv.preview(LUT, self.src, self.auto, frames=1,
                            adjust={"blend": 0, "wb": 0, "black_fix": False, "skin_hue": 6})
        self.assertEqual(turned["colour"]["applied"]["skin_hue"], 6.0)
        self.assertEqual(turned["colour"]["skin_hue_max"], pv.SKIN_HUE_MAX)
        self.assertEqual(plain["colour"]["applied"]["skin_hue"], 0.0)
        self.assertIn("skin_hue", turned["frames"][0]["stats"]["after"])
        with self.assertRaises(pv.PreviewError):
            pv.clean_adjust({"blend": 0, "black_fix": False, "skin_hue": 20})
        out = pv.save_manual(LUT, self.src, {"blend": 0, "wb": 0, "black_fix": False, "skin_hue": 3})
        self.assertEqual((load(LUT.sidecar_paths(self.src)[0])["skin_hue"], out["skin_hue"], out["lut"]), (3.0, 3.0, True))
        self.assertEqual(pv.preview(LUT, self.src, self.auto, frames=1)["colour"]["applied"]["skin_hue"], 3.0)
        pv.reset_auto(LUT, self.src)
        self.assertNotIn("skin_hue", load(LUT.sidecar_paths(self.src)[0]))

    def test_skin_hue_deg(self):
        import numpy as np
        skin = np.tile(np.array([0.80, 0.62, 0.48]), (400, 1))
        self.assertAlmostEqual(pv.skin_hue_deg(skin), 25.9, delta=0.2)
        self.assertIsNone(pv.skin_hue_deg(np.full((400, 3), 0.5)))

    def test_white_balance_adjustment(self):
        plain = pv.preview(LUT, self.src, self.auto, frames=1, adjust={"blend": 0, "wb": 0, "black_fix": False})
        cooled = pv.preview(LUT, self.src, self.auto, frames=1, adjust={"blend": 0, "wb": 1, "black_fix": False})
        self.assertEqual(cooled["colour"]["applied"]["wb"], 1.0)
        self.assertEqual(cooled["colour"]["wb_max"], 1.0)
        self.assertLess(cooled["frames"][0]["stats"]["after"]["warmth"], plain["frames"][0]["stats"]["after"]["warmth"])
        with self.assertRaises(pv.PreviewError):
            pv.clean_adjust({"blend": 0, "wb": 2, "black_fix": False})
        pv.save_manual(LUT, self.src, {"blend": 0, "wb": 0.8, "black_fix": False})
        self.assertEqual(load(LUT.sidecar_paths(self.src)[0])["wb"], 0.8)
        self.assertEqual(pv.preview(LUT, self.src, self.auto, frames=1)["colour"]["applied"]["wb"], 0.8)


class NasCopyTest(unittest.TestCase):
    """0.28: PikPak files fetched to the NAS by the bridge (0.9.0 /fetches)
    are previewed there, and their manual LUT is saved beside that copy."""

    SRC = "/mnt/pikpak/Scraped/ABC-1 X - T (2020)/ABC-1.mp4"

    def setUp(self):
        import importlib.util
        import tempfile
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        spec = importlib.util.spec_from_file_location("jasna_batch_plugin", os.path.join(here, "jasna-batch.py"))
        self.jb = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.jb)
        self.tmp = tempfile.mkdtemp(prefix="jb-nas-")
        self.copy = os.path.join(self.tmp, "f-0123456789abcdef", "ABC-1.mp4")
        os.makedirs(os.path.dirname(self.copy))
        open(self.copy, "wb").close()
        self.cfg = self.jb.Config({"presets": "LTX = --auto-lut --codec h264", "targetRoot": "/out",
                                   "bridgeUrl": "one = http://a:1/jasna; two = http://b:1/jasna"}, {})
        self.calls = []
        self.fetches = [{"stash_source": self.SRC, "state": "ready", "path": self.copy, "total": 0}]
        test = self

        def batch_info(bridge):
            return {"staging": {"enabled": True}} if bridge.name == "two" else {"staging": None}

        def call(bridge, method, path, body=None, timeout=30):
            test.calls.append((bridge.name, method, path, body))
            if method == "GET" and path == "/fetches":
                return {"enabled": True, "fetches": test.fetches}
            if method == "POST" and path == "/fetches":
                return {"fetch": {"stash_source": body["file_path"], "state": "queued", "total": 5 * 10**9}}
            raise AssertionError(path)
        self.patches = [unittest.mock.patch.object(self.jb.Bridge, "batch_info", batch_info),
                        unittest.mock.patch.object(self.jb.Bridge, "call", call)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        import shutil
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    class Stash:
        def __init__(self, path):
            self.path = path

        def find_scene(self, sid, fragment=None):
            return {"id": str(sid), "files": [{"path": self.path, "fingerprint": "abc"}]}

    def test_a_ready_copy_is_found_on_the_staging_node(self):
        path, why, rec = self.jb.nas_copy(self.cfg, self.SRC)
        self.assertEqual((path, why), (self.copy, ""))
        self.assertTrue(all(c[0] == "two" for c in self.calls))

    def test_a_copy_under_way_says_so(self):
        self.fetches[0].update(state="copying", path="")
        path, why, rec = self.jb.nas_copy(self.cfg, self.SRC)
        self.assertIsNone(path)
        self.assertIn("copying", why)
        self.assertEqual(rec["state"], "copying")

    def test_fetch_posts_the_scenes_file_to_the_staging_node(self):
        out = self.jb.fetch_mode(self.Stash(self.SRC), self.cfg, {"scene_id": "12"})
        self.assertEqual(out["fetch"]["state"], "queued")
        self.assertEqual(self.calls[-1], ("two", "POST", "/fetches", {"scene_id": "12", "file_path": self.SRC}))

    def test_fetch_refuses_a_file_off_pikpak(self):
        out = self.jb.fetch_mode(self.Stash("/storage/pool/x.mp4"), self.cfg, {"scene_id": "12"})
        self.assertIn("not on PikPak", out["error"])

    def test_preview_reads_the_nas_copy(self):
        seen = {}

        def fake_preview(L, source, preset, **kw):
            seen["source"] = source
            return {"frames": [], "colour": {}, "notes": []}
        sys.modules.setdefault("jasna_batch_lut", unittest.mock.MagicMock())
        with unittest.mock.patch.object(pv, "preview", fake_preview):
            out = self.jb.preview_mode(self.Stash(self.SRC), self.cfg, {"scene_id": "12", "preset": "LTX"}, {})
        self.assertEqual(seen["source"], self.copy)
        self.assertEqual(out["nas_copy"], self.copy)
        self.assertIn("NAS copy", out["notes"][0])

    def test_preview_without_a_copy_reads_pikpak_and_names_the_fetch(self):
        self.fetches[0].update(state="copying", path="")
        seen = {}

        def fake_preview(L, source, preset, **kw):
            seen["source"] = source
            return {"confirm": {"seeks": 6}}
        sys.modules.setdefault("jasna_batch_lut", unittest.mock.MagicMock())
        with unittest.mock.patch.object(pv, "preview", fake_preview):
            out = self.jb.preview_mode(self.Stash(self.SRC), self.cfg, {"scene_id": "12", "preset": "LTX"}, {})
        self.assertEqual(seen["source"], self.SRC)
        self.assertEqual(out["fetch"]["state"], "copying")

    def test_save_needs_a_nas_copy(self):
        self.fetches.clear()
        out = self.jb.lut_mode(self.Stash(self.SRC), self.cfg, {"scene_id": "12", "adjust": "{}"}, "lut_save")
        self.assertIn("read-only: fetch it to the NAS first", out["error"])

    def test_save_writes_beside_the_nas_copy(self):
        seen = {}

        def fake_save(L, source, adjust):
            seen["source"] = source
            return {"blend": 0.4}
        sys.modules.setdefault("jasna_batch_lut", unittest.mock.MagicMock())
        with unittest.mock.patch.object(pv, "save_manual", fake_save):
            out = self.jb.lut_mode(self.Stash(self.SRC), self.cfg, {"scene_id": "12", "adjust": "{}"}, "lut_save")
        self.assertEqual(seen["source"], self.copy, out)
