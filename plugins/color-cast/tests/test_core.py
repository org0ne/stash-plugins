"""Tests for color_cast_core (no Stash needed): from this folder,
python3 -m unittest discover -s tests  (needs numpy and ../jasna-batch)."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import color_cast_core as core  # noqa: E402

L = core.jasna_lut_module()
P = core.DEFAULT_PREFIX


def ok(**kw):
    return dict(status="ok", manual=False, **kw)


class Libraries(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(core.parse_libraries("/a/b, /c/"), ["/a/b/", "/c/"])
        # a comma inside a folder name survives when newlines separate
        self.assertEqual(core.parse_libraries("/x/Rio, Yuri\n/y"), ["/x/Rio, Yuri/", "/y/"])
        self.assertEqual(core.parse_libraries(""), [])
        self.assertEqual(core.parse_libraries("//storage/pool/Uncensored/"), ["/storage/pool/Uncensored/"])

    def test_prefix_is_a_folder(self):
        self.assertTrue(core.in_libraries("/s/Censored/a.avi", ["/s/Censored/"]))
        self.assertFalse(core.in_libraries("/s/Censored SD/a.avi", ["/s/Censored/"]))
        self.assertTrue(core.in_libraries("//s/Uncensored/a.avi", [core.norm_root("//s/Uncensored/")]))

    def test_pikpak(self):
        self.assertTrue(core.is_pikpak("/mnt/pikpak/Scraped"))
        self.assertTrue(core.is_pikpak("/mnt/pikpak"))
        self.assertFalse(core.is_pikpak("/mnt/pikpak2/x"))


class Tags(unittest.TestCase):
    def tags(self, r, min_blend=0.5, orange=True):
        return core.wanted_tags(L, r, P, min_blend, orange)

    def test_kisd019_is_warm(self):   # measured 2026-12-12
        self.assertEqual(self.tags(ok(warmth=0.260, skin_rg=0.274)), {P + "warm cast"})

    def test_neutral(self):
        self.assertEqual(self.tags(ok(warmth=0.03, skin_rg=0.2)), set())

    def test_threshold(self):
        mid = ok(warmth=0.13, skin_rg=0.2)      # blend 0.58 x 0.75 (jasna-batch 0.29 BLEND_SCALE) = 0.44
        self.assertEqual(self.tags(mid, min_blend=0.45), set())
        self.assertEqual(self.tags(mid, min_blend=0.4), {P + "warm cast"})

    def test_orange_skin(self):
        r = ok(warmth=0.25, skin_rg=0.40)       # no MIGD: the white balance alone
        self.assertEqual(self.tags(r, min_blend=0), {P + "warm cast", P + "orange skin"})
        self.assertEqual(self.tags(r, min_blend=0, orange=False), {P + "warm cast"})
        self.assertEqual(self.tags(r), {P + "orange skin"})          # min_blend set: MIGD strength only

    def test_manual_white_balance(self):
        self.assertEqual(self.tags(dict(status="ok", manual=True, blend=0, wb=0.6, warmth=0.3), min_blend=0),
                         {P + "warm cast"})
        self.assertEqual(self.tags(dict(status="ok", manual=True, blend=0, warmth=0.3), min_blend=0), set())

    def test_manual_blend_wins(self):
        self.assertEqual(self.tags(dict(status="ok", manual=True, blend=0, warmth=0.3, skin_rg=0.2)), set())
        self.assertEqual(self.tags(dict(status="ok", manual=True, blend=0.8)), {P + "warm cast"})

    def test_weak_cast_untagged(self):
        self.assertEqual(self.tags(ok(warmth=0.11, skin_rg=0.2), min_blend=0), set())
        self.assertEqual(self.tags(ok(warmth=0.13, skin_rg=0.2), min_blend=0), {P + "warm cast"})

    def test_oned913_tagged_by_default(self):   # blend 0.36, wanted the LUT
        self.assertEqual(self.tags(ok(warmth=0.240, skin_rg=0.293), min_blend=0), {P + "warm cast"})

    def test_lifted_blacks(self):
        r = ok(warmth=0.03, skin_rg=0.2, black_floor=33.2)     # CSDX-004-like: blacks only
        self.assertEqual(self.tags(r), {P + "lifted blacks"})
        self.assertEqual(self.tags(ok(warmth=0.03, skin_rg=0.2, black_floor=27.7)), set())
        both = ok(warmth=0.25, skin_rg=0.25, black_floor=50.3)
        self.assertEqual(self.tags(both), {P + "warm cast", P + "lifted blacks"})
        manual_off = dict(status="ok", manual=True, blend=0.8, black_floor=45, black_fix=False)
        self.assertEqual(self.tags(manual_off), {P + "warm cast"})

    def test_errors_untagged(self):
        self.assertEqual(self.tags({"status": "error"}), set())
        self.assertEqual(self.tags(None), set())


class Sidecar(unittest.TestCase):
    def test_round_trip_is_what_jasna_batch_reuses(self):
        with tempfile.TemporaryDirectory() as d:
            video = os.path.join(d, "X-001.mp4")
            m = dict(size="640x480", frames=80, frames_measured=80, rg=0.1, bg=-0.15, warmth=0.25,
                     skin_rg=0.27, blend=1.0)
            core.write_sidecar(core.sidecar_json(video), core.sidecar_record(L, video, m))
            rec = core.read_sidecar(video)
            self.assertEqual(rec["blend"], 1.0)
            self.assertFalse(rec["manual"])
            self.assertEqual(rec["base_lut"], os.path.basename(L.BASE_LUT))
            with open(core.sidecar_json(video), "w") as f:
                json.dump({"nope": 1}, f)
            self.assertIsNone(core.read_sidecar(video))


if __name__ == "__main__":
    unittest.main()
