"""Tests for wm_core and the plugin's tag logic (no Stash needed): from the
plugin folder, python3 -m unittest discover -s tests"""
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest

import cv2
import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import wm_core as core  # noqa: E402

spec = importlib.util.spec_from_file_location("plugin", os.path.join(HERE, "watermark-detector.py"))
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

W, H = 640, 360


def moving_frames(n=45, seed=1):
    """Frames whose content changes every frame (random shapes on noise)."""
    rng = np.random.default_rng(seed)
    out = []
    for _ in range(n):
        f = cv2.GaussianBlur(rng.integers(0, 255, (H, W), dtype=np.uint8), (0, 0), 6)
        for _ in range(12):
            c = tuple(int(v) for v in rng.integers(0, [W, H]))
            cv2.circle(f, c, int(rng.integers(10, 60)), int(rng.integers(0, 255)), -1)
        out.append(f)
    return np.stack(out)


def stamp(frames, text, org, scale=0.8, thick=2):
    for f in frames:
        cv2.putText(f, text, org, cv2.FONT_HERSHEY_SIMPLEX, scale, 255, thick, cv2.LINE_AA)
    return frames


class Detector(unittest.TestCase):
    def test_static_logo_found_in_corner(self):
        fr = stamp(moving_frames(), "www.example.cc", (440, 340))
        blobs = core.find_blobs(core.persistence(fr))
        self.assertTrue(blobs, "no overlay found")
        b = blobs[0]
        self.assertGreater(b["cx"], 0.75)
        self.assertGreater(b["cy"], 0.85)

    def test_clean_video_has_no_overlay(self):
        self.assertEqual(core.find_blobs(core.persistence(moving_frames())), [])

    def test_letterbox_lines_dropped(self):
        fr = moving_frames()
        fr[:, :40] = 0
        fr[:, -40:] = 0
        self.assertEqual(core.find_blobs(core.persistence(fr)), [])

    def test_fingerprint_matches_same_logo_not_other(self):
        a = stamp(moving_frames(seed=1), "LOGO.tv", (480, 340))
        b = stamp(moving_frames(seed=2), "LOGO.tv", (480, 340))
        c = stamp(moving_frames(seed=3), "zzqq88", (480, 340))
        fps = []
        for fr in (a, b, c):
            p = core.persistence(fr)
            blob = core.find_blobs(p)[0]
            fps.append((core.fingerprint(p, blob), blob))
        same = core.same_logo(*fps[0], *fps[1])
        other = core.same_logo(*fps[0], *fps[2])
        self.assertGreater(same, core.MATCH_SIM)
        self.assertLess(other, same)

    def test_position_gate(self):
        f = np.ones(core.FP_SIZE[::-1], np.float32)
        a = dict(cx=0.9, cy=0.9, aspect=4)
        self.assertEqual(core.same_logo(f, a, f, dict(cx=0.1, cy=0.9, aspect=4)), 0.0)
        self.assertEqual(core.same_logo(f, a, f, dict(cx=0.9, cy=0.9, aspect=12)), 0.0)


class Ticker(unittest.TestCase):
    band = dict(cx=0.5, cy=0.03, w=560, h=22, aspect=25.4, hv=1.1)

    def test_cjk_band_at_top(self):
        self.assertTrue(core.is_ticker(self.band))

    def test_latin_url_is_not(self):
        self.assertFalse(core.is_ticker(dict(self.band, hv=0.8)))

    def test_mid_frame_or_thin_line_is_not(self):
        self.assertFalse(core.is_ticker(dict(self.band, cy=0.5)))
        self.assertFalse(core.is_ticker(dict(self.band, h=11)))
        self.assertFalse(core.is_ticker(dict(self.band, hv=8.0)))   # ruled line

    def test_stroke_ratio_orders_scripts(self):
        horiz = np.zeros((24, 200), np.uint8)
        horiz[::4] = 255
        vert = horiz.T.copy()
        self.assertGreater(core.stroke_ratio(horiz), 1)
        self.assertLess(core.stroke_ratio(vert), 1)


class CatalogAndTags(unittest.TestCase):
    def test_catalog_add_and_label(self):
        with tempfile.TemporaryDirectory() as d:
            fr = stamp(moving_frames(), "LOGO.tv", (480, 340))
            p = core.persistence(fr)
            b = core.find_blobs(p)[0]
            b["fp"] = core.fingerprint(p, b)
            b["hv"] = 0.8
            self.assertIsNone(core.Catalog(d).label(b))
            core.Catalog(d).add("Logo", "pirate", b["fp"], b, "1_0")
            cat = core.Catalog(d)
            lab = cat.label(b)
            self.assertEqual((lab["name"], lab["kind"]), ("Logo", "pirate"))
            self.assertRaises(ValueError, cat.add, "x", "nonsense", b["fp"], b, "1_1")

    def test_wanted_tags(self):
        cfg = plugin.Config({"tagKinds": "pirate, ticker"}, {})
        labels = [dict(name="av9.cc", kind="pirate"), dict(core.TICKER_LABEL),
                  dict(name="IPPA", kind="stamp"), None]
        self.assertEqual(cfg.wanted(labels), {"Watermark: pirate", "Watermark: ticker"})
        cfg = plugin.Config({"tagKinds": "pirate,stamp", "tagLogoNames": True}, {})
        self.assertEqual(cfg.wanted(labels), {"Watermark: pirate", "Watermark: av9.cc",
                                              "Watermark: stamp", "Watermark: IPPA"})

    def test_logo_tags_parented_to_kind(self):
        labels = [dict(name="av9.cc", kind="pirate"), dict(core.TICKER_LABEL),
                  dict(name="IPPA", kind="stamp"), None]
        cfg = plugin.Config({"tagKinds": "pirate,ticker", "tagLogoNames": True}, {})
        self.assertEqual(cfg.parents(labels), {"Watermark: av9.cc": "Watermark: pirate"})
        self.assertEqual(plugin.Config({}, {}).parents(labels), {})   # names off

    def test_opacity_solid_vs_see_through(self):
        def analyse(alpha):
            # textured frames, like real footage: flat fills (moving_frames'
            # circles) repeat exactly by chance and would mask see-through
            rng = np.random.default_rng(3)
            fr = np.stack([cv2.GaussianBlur(rng.integers(0, 255, (H, W), dtype=np.uint8), (0, 0), 2)
                           for _ in range(45)])
            for f in fr:
                logo = f.copy()
                cv2.rectangle(logo, (400, 300), (600, 340), 40, -1)
                cv2.putText(logo, "pirate.cc", (410, 332), cv2.FONT_HERSHEY_SIMPLEX, 1.0, 230, 3, cv2.LINE_AA)
                box = (slice(300, 341), slice(400, 601))
                f[box] = (alpha * logo[box] + (1 - alpha) * f[box]).astype(np.uint8)
            edges = core.edge_stack(fr)
            pers = core.persistence(fr, edges)
            b = max(core.find_blobs(pers), key=lambda b: b["px"])
            return core.opacity(fr, edges, pers, b)
        solid = analyse(1.0)
        self.assertEqual(solid["opacity"], "solid")
        self.assertEqual(solid["on"], 1.0)
        self.assertEqual(analyse(0.5)["opacity"], "see-through")

    def test_removal_method_tag(self):
        pirate = dict(name="av9.cc", kind="pirate")
        stamp = dict(name="IPPA", kind="stamp")
        solid = dict(label=pirate, opacity="solid")
        see = dict(label=pirate, opacity="see-through")
        see_stamp = dict(label=stamp, opacity="see-through")   # kind not tagged
        cfg = plugin.Config({"tagRemovalMethod": True}, {})
        self.assertEqual(cfg.method([solid, see_stamp]), "Watermark: remove with ProPainter")
        self.assertEqual(cfg.method([solid, see]), "Watermark: remove with MiniMax")
        self.assertIsNone(cfg.method([see_stamp]))
        self.assertIsNone(cfg.method([dict(label=pirate)]))     # result from before 0.3.0
        self.assertIsNone(plugin.Config({}, {}).method([see]))  # setting off
        self.assertEqual(cfg.wanted([pirate], [see]), {"Watermark: pirate", "Watermark: remove with MiniMax"})
        self.assertEqual(cfg.parents([pirate], [see]),
                         {"Watermark: remove with MiniMax": "Watermark: removal method"})

    def test_blank_settings_use_defaults(self):
        cfg = plugin.Config({"tagKinds": "", "tagPrefix": ""}, {})
        self.assertEqual(cfg.kinds, set(plugin.DEFAULT_KINDS))
        self.assertEqual(cfg.prefix, plugin.DEFAULT_PREFIX)


class State(unittest.TestCase):
    def test_task_slot_claimed_once(self):
        with tempfile.TemporaryDirectory() as d:
            s = plugin.State(os.path.join(d, "x", "state.sqlite"))
            s.enqueue(5)
            s.enqueue(5)
            self.assertEqual(s.queued(), [5])
            self.assertTrue(s.claim_task_slot())
            self.assertFalse(s.claim_task_slot())
            s.release_task_slot()
            self.assertTrue(s.claim_task_slot())
            s.dequeue([5])
            self.assertEqual(s.queued(), [])


class EndToEnd(unittest.TestCase):
    def test_analyse_preview_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "p.mp4")
            fr = stamp(moving_frames(270), "www.example.cc", (440, 340))
            enc = subprocess.Popen(["ffmpeg", "-v", "error", "-f", "rawvideo", "-pix_fmt", "gray",
                                    "-s", f"{W}x{H}", "-r", "30", "-i", "-", "-pix_fmt", "yuv420p", path],
                                   stdin=subprocess.PIPE)
            enc.communicate(fr.tobytes())
            sid, status, ov = core.analyse_job((7, path))
            self.assertEqual((sid, status), (7, "ok"))
            self.assertTrue(ov and ov[0]["cy"] > 0.85)
            self.assertNotIn("img", ov[0])


if __name__ == "__main__":
    unittest.main()
