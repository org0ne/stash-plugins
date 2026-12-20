"""Tests for censored_archiver_core (no Stash needed): from the plugin
folder, python3 -m unittest discover -s tests"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import censored_archiver_core as core  # noqa: E402

R = "/lib/Sorted"
CEN = [f"{R}/Censored", f"{R}/Web Censored"]
REF = [f"{R}/LTX", f"{R}/Jasna DL"]


def scene(sid, code, *paths):
    return {"id": sid, "code": code, "files": [{"id": f"f{sid}{i}", "path": p} for i, p in enumerate(paths)]}


class Paths(unittest.TestCase):
    def test_parse_roots(self):
        self.assertEqual(core.parse_roots(" /a/Web Censored/ , //b,, /a/Web Censored"), ["/a/Web Censored", "/b"])
        self.assertEqual(core.parse_roots(""), [])

    def test_parse_roots_quoted(self):
        self.assertEqual(core.parse_roots('"/a/Censored","/a/Web Censored"'), ["/a/Censored", "/a/Web Censored"])
        self.assertEqual(core.parse_roots("'/a/x', \"/a/b, c\""), ["/a/x", "/a/b, c"])
        self.assertEqual(core.unquote(' "/a/Archived" '), "/a/Archived")

    def test_destination_mirrors_tree(self):
        folder = f"{R}/Censored/Censored HD/ABP-984 A - T (2020-06-12)"
        dest, why = core.archive_destination(folder, CEN, f"{R}/Archived")
        self.assertEqual(dest, f"{R}/Archived/Censored/Censored HD/ABP-984 A - T (2020-06-12)")
        dest, _ = core.archive_destination(f"{R}/Web Censored/Web Censored SD/X/", CEN, f"{R}/Archived")
        self.assertEqual(dest, f"{R}/Archived/Web Censored/Web Censored SD/X")

    def test_a_long_folder_name_is_shortened_keeping_the_date(self):
        name = "FSET-347 " + "Shizuku Hasegawa, " * 12 + "and more (01-07-2012)"
        dest, _ = core.archive_destination(f"{R}/Censored/Censored HD/{name}", CEN, f"{R}/Archived")
        short = os.path.basename(dest)
        self.assertLessEqual(len(short.encode()), core.MAX_NAME_BYTES)
        self.assertTrue(short.startswith("FSET-347 Shizuku Hasegawa"))
        self.assertTrue(short.endswith("... (01-07-2012)"))
        self.assertEqual(core.short_name("ABC-001 " + "ü" * 150), "ABC-001 " + "ü" * 94 + "...")
        self.assertEqual(core.short_name("short (2020)"), "short (2020)")

    def test_shallow_folders_never_move(self):
        for folder in (f"{R}/Censored", f"{R}/Censored/Censored HD"):
            dest, why = core.archive_destination(folder, CEN, f"{R}/Archived")
            self.assertIsNone(dest)
            self.assertIn("level", why)

    def test_already_archived_and_outside(self):
        self.assertEqual(core.archive_destination(f"{R}/Archived/Censored/HD/X", CEN, f"{R}/Archived")[1],
                         "already in the archive")
        self.assertIsNone(core.archive_destination(f"{R}/Censoredx/HD/X", CEN, f"{R}/Archived")[0])

    def test_nesting(self):
        self.assertEqual(core.nesting_problems({"c": CEN, "r": REF, "a": [f"{R}/Archived"]}), [])
        self.assertTrue(core.nesting_problems({"c": CEN, "a": [f"{R}/Censored/Archived"]}))


class Matching(unittest.TestCase):
    def setUp(self):
        self.scenes = [
            scene("1", " abp-984 ", f"{R}/Censored/Censored HD/ABP-984 x/ABP-984.mp4"),
            scene("2", "ABP-984", f"{R}/Jasna DL/ABP-984 y/ABP-984.mp4"),
            scene("3", "MIDA-844", f"{R}/Censored/Censored SD/MIDA-844 x/MIDA-844.mp4",
                  f"{R}/Uncensored/MIDA-844/MIDA-844.mp4"),
            scene("4", "mida-844", f"{R}/LTX/MIDA-844 [LTX]/MIDA-844.mp4"),
            scene("5", "SSIS-001", f"{R}/Censored/Censored HD/SSIS-001 x/SSIS-001.mp4"),
            scene("6", "", f"{R}/Censored/Censored HD/nocode/a.mp4"),
            scene("7", None, f"{R}/LTX/nocode/a.mp4"),
            scene("8", "M50RIO", f"{R}/Jasna-Test/M50RIO/a.mp4"),
            scene("9", "M50RIO", f"{R}/Censored/Censored HD/M50RIO x/a.mp4"),
        ]

    def test_reference_codes(self):
        self.assertEqual(core.reference_codes(self.scenes, REF), {"ABP-984": {"Jasna DL"}, "MIDA-844": {"LTX"}})

    def test_candidates(self):
        found = core.candidate_folders(self.scenes, CEN, core.reference_codes(self.scenes, REF))
        self.assertEqual(sorted(found), [f"{R}/Censored/Censored HD/ABP-984 x", f"{R}/Censored/Censored SD/MIDA-844 x"])
        mida = found[f"{R}/Censored/Censored SD/MIDA-844 x"]
        # Only the censored file of a multi-file scene moves.
        self.assertEqual([c["path"] for c in mida], [f"{R}/Censored/Censored SD/MIDA-844 x/MIDA-844.mp4"])
        self.assertEqual(mida[0]["matched"], ["LTX"])

    def test_merge_nested(self):
        a = [{"path": "/c/HD/X/X.mp4"}]
        b = [{"path": "/c/HD/X/extras/X-2.mp4"}]
        c = [{"path": "/c/HD/Y/Y.mp4"}]
        merged = core.merge_nested({"/c/HD/X/extras": b, "/c/HD/X": a, "/c/HD/Y": c})
        self.assertEqual(merged, {"/c/HD/X": a + b, "/c/HD/Y": c})
        self.assertEqual(core.merge_nested({"/c/HD/X1": a, "/c/HD/X": c}), {"/c/HD/X1": a, "/c/HD/X": c})


class OnDisk(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = os.path.join(self.tmp.name, "src")
        self.dst = os.path.join(self.tmp.name, "dst")
        os.makedirs(os.path.join(self.src, "extrafanart"))
        for name in ("ABP-984.mp4", "ABP-984.nfo", "ABP-984.en.srt", "fanart.jpg", "extrafanart/1.jpg"):
            open(os.path.join(self.src, name), "w").close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_plan_and_collisions(self):
        moves, taken = core.plan_archive(self.src, self.dst)
        self.assertEqual(len(moves), 5)
        self.assertIn((os.path.join(self.src, "extrafanart", "1.jpg"),
                       os.path.join(self.dst, "extrafanart", "1.jpg")), moves)
        self.assertEqual(taken, [])
        os.makedirs(self.dst)
        open(os.path.join(self.dst, "fanart.jpg"), "w").close()
        self.assertEqual(core.plan_archive(self.src, self.dst)[1], ["fanart.jpg"])

    def test_stray_videos(self):
        video = os.path.join(self.src, "ABP-984.mp4")
        cands = [{"path": video}]
        self.assertEqual(core.stray_videos(self.src, cands, {video: {"id": "1"}}), [])
        other = os.path.join(self.src, "ABP-984-2.mp4")
        open(other, "w").close()
        self.assertEqual(core.stray_videos(self.src, cands, {}), ["ABP-984-2.mp4 (not a scene in Stash)"])
        self.assertEqual(core.stray_videos(self.src, cands, {other: {"id": "9", "code": "xyz-1"}}),
                         ["ABP-984-2.mp4 (scene 9, code XYZ-1)"])

    def test_remove_empty_dirs(self):
        for dirpath, _d, files in os.walk(self.src):
            for f in files:
                os.remove(os.path.join(dirpath, f))
        self.assertEqual(core.remove_empty_dirs(self.src), [])
        self.assertFalse(os.path.exists(self.src))

    def test_log_record(self):
        cands = [{"scene_id": "10", "code": "ABP-984", "matched": ["Jasna DL"]},
                 {"scene_id": "9", "code": "ABP-984", "matched": ["LTX"]}]
        rec = core.log_record("/s", "/d", cands, [], [("/s/a", "/d/a")], "boom")
        self.assertEqual(rec["scenes"], ["9", "10"])
        self.assertEqual(rec["matched"], ["Jasna DL", "LTX"])
        self.assertEqual(rec["sidecars"], [["/s/a", "/d/a"]])
        self.assertEqual(rec["error"], "boom")


class Trash(unittest.TestCase):
    SRC = core.trash_sources(CEN, [f"{R}/LTX", f"{R}/Jasna DL"], f"{R}/Archived")
    T = f"{R}/z_trash"

    def test_censored_archived_and_reference_mirror(self):
        for folder, want in ((f"{R}/Censored/Censored SD/STAR-721 X", f"{R}/z_trash/Censored/Censored SD/STAR-721 X"),
                             (f"{R}/Archived/Censored/Censored SD/STAR-721 X/", f"{R}/z_trash/Censored/Censored SD/STAR-721 X"),
                             (f"{R}/Archived/Web Censored/Web Censored HD/Y", f"{R}/z_trash/Web Censored/Web Censored HD/Y"),
                             (f"{R}/LTX/STAR-721 [LTX] X", f"{R}/z_trash/LTX/STAR-721 [LTX] X"),
                             (f"{R}/Jasna DL/Z", f"{R}/z_trash/Jasna DL/Z")):
            self.assertEqual(core.trash_destination(folder, self.SRC, self.T), (want, ""))

    def test_grouping_and_outside_folders_stay(self):
        for folder in (f"{R}/Archived/Censored/Censored SD", f"{R}/Censored/Censored HD", f"{R}/LTX",
                       f"{R}/Archived/Other/A/B", f"{R}/z_trash/Censored/Censored SD/X", "/elsewhere/A/B"):
            self.assertIsNone(core.trash_destination(folder, self.SRC, self.T)[0], folder)

    def test_no_archive_root(self):
        roots = [r for r, _ in core.trash_sources(CEN, [], "")]
        self.assertEqual(sorted(roots), sorted(core.clean_dir(c) for c in CEN))


if __name__ == "__main__":
    unittest.main()


def test_watch_trial_folders_count_as_staging():
    """0.9: jav-scout 0.149's Keep places a trial from <staging root>/watch/<client>/<ID>/."""
    t = "/storage/pool/Downloads/jav-scout/watch/SABnzbd/SNOS-558"
    assert core.watch_trial(t) == t and core.watch_trial(t + "/organized/X (2026)") == t
    assert core.in_staging(t + "/organized/X (2026)") and core.in_staging(t)
    assert core.watch_trial("/storage/pool/Downloads/jav-scout/watch/SABnzbd") is None
    assert core.watch_trial("/storage/pool/.pr0n/Sorted/watch/Other/X") is None
    assert not core.in_staging("/storage/pool/Downloads/jav-scout/watch/SABnzbd")
