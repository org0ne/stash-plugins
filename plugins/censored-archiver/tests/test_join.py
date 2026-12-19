"""Tests for the join mode: join_core's helpers, real joins of small clips
(needs ffmpeg), and the whole mode against a fake Stash. From the plugin
folder: python3 -m unittest discover -s tests"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import censored_archiver_core as core  # noqa: E402
import join_core as jc  # noqa: E402

FFMPEG = shutil.which("ffmpeg")


def read(path):
    with open(path) as fh:
        return fh.read()


def write(path, text):
    with open(path, "w") as fh:
        fh.write(text)


class Files(unittest.TestCase):
    def test_each_part_keeps_its_own_files(self):
        names = ["BID-037-pt1.wmv", "BID-037-pt1.en.srt", "BID-037-pt1.ja.whisperjav.srt", "BID-037-pt1.nfo",
                 "BID-037-pt1-whisper-command.txt", ".BID-037-pt1_upscale_complete", "BID-037-pt10.wmv",
                 "BID-037-pt2.wmv", "BID-037-pt2.en.srt", "BID-037-pt2.vtt", "folder.jpg", "BID-037a_CAPS.jpg"]
        own = jc.per_part_files(names, ["BID-037-pt1.wmv", "BID-037-pt2.wmv"])
        self.assertEqual(own["BID-037-pt1.wmv"], [".BID-037-pt1_upscale_complete", "BID-037-pt1-whisper-command.txt",
                                                  "BID-037-pt1.en.srt", "BID-037-pt1.ja.whisperjav.srt",
                                                  "BID-037-pt1.nfo", "BID-037-pt1.wmv"])
        self.assertNotIn("BID-037-pt10.wmv", own["BID-037-pt1.wmv"])
        subs = jc.subtitle_sets(own, ["BID-037-pt1.wmv", "BID-037-pt2.wmv"])
        self.assertEqual(subs, {".en.srt": ["BID-037-pt1.en.srt", "BID-037-pt2.en.srt"],
                                ".ja.whisperjav.srt": ["BID-037-pt1.ja.whisperjav.srt", None],
                                ".vtt": [None, "BID-037-pt2.vtt"]})


SRT1 = "1\n00:00:01,000 --> 00:00:02,500\nhello\n\n2\n00:59:59,000 --> 01:00:00,000\nend of one\n"
SRT2 = "\ufeff1\r\n00:00:00,500 --> 00:00:01,000\r\nfirst of two\r\nsecond line\r\n"


class Subtitles(unittest.TestCase):
    def test_srt_cues_move_by_the_runtimes_before_them(self):
        out = jc.merge_subtitles(".en.srt", [SRT1, SRT2], [0.0, 3600.5])
        self.assertEqual(out, "1\n00:00:01,000 --> 00:00:02,500\nhello\n\n"
                              "2\n00:59:59,000 --> 01:00:00,000\nend of one\n\n"
                              "3\n01:00:01,000 --> 01:00:01,500\nfirst of two\nsecond line\n")

    def test_a_part_without_the_set_still_moves_the_next(self):
        out = jc.merge_subtitles(".srt", [None, SRT2, SRT2], [0.0, 10.0, 20.0])
        self.assertIn("00:00:10,500 --> 00:00:11,000", out)
        self.assertIn("3" not in out.split("\n\n")[0] and "00:00:20,500 --> 00:00:21,000", out)

    def test_cues_without_blank_lines_between(self):
        cramped = "1\n00:00:01,000 --> 00:00:02,000\na\n2\n00:00:03,000 --> 00:00:04,000\nb\n"
        self.assertEqual([c[3] for c in jc.cues(cramped)], [["a"], ["b"]])

    def test_vtt_keeps_its_header_and_cue_settings(self):
        v1 = "WEBVTT\n\n00:01.000 --> 00:02.000 align:start\nhi\n"
        v2 = "WEBVTT\n\nid-7\n00:00:00.250 --> 00:00:01.000\nthere\n"
        out = jc.merge_subtitles(".vtt", [v1, v2], [0.0, 61.0])
        self.assertEqual(out, "WEBVTT\n\n00:00:01.000 --> 00:00:02.000 align:start\nhi\n\n"
                              "00:01:01.250 --> 00:01:02.000\nthere\n")

    def test_ass_events_move_and_the_first_header_stays(self):
        head = "[Script Info]\nTitle: x\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, " \
               "MarginV, Effect, Text\n"
        a1 = head + "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,one, with a comma\n"
        a2 = head.replace("Title: x", "Title: y") + "Dialogue: 0,0:00:00.50,0:00:01.00,Default,,0,0,0,,two\n"
        out = jc.merge_subtitles(".ja.ass", [a1, a2], [0.0, 3600.0])
        self.assertIn("Title: x", out)
        self.assertNotIn("Title: y", out)
        self.assertIn("Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,one, with a comma", out)
        self.assertIn("Dialogue: 0,1:00:00.50,1:00:01.00,Default,,0,0,0,,two", out)


def probe(vcodec="h264", fmt="mov,mp4,m4a,3gp,3g2,mj2", w=1920, h=1080, acodec="aac", vhash="v1", ahash="a1", dur=3600):
    return {"format": {"format_name": fmt, "duration": str(dur)},
            "streams": [{"codec_type": "video", "codec_name": vcodec, "width": w, "height": h, "pix_fmt": "yuv420p",
                         "r_frame_rate": "30000/1001", "extradata_hash": vhash},
                        {"codec_type": "audio", "codec_name": acodec, "sample_rate": "48000", "channels": 2,
                         "extradata_hash": ahash}]}


class Planning(unittest.TestCase):
    def test_matching_parts_join(self):
        self.assertIsNone(jc.mismatch([probe(), probe()]))
        self.assertEqual(jc.plan([probe(), probe()]), (".mp4", None))
        self.assertEqual(jc.offsets([probe(dur=100), probe(dur=50), probe()]), [0.0, 100.0, 150.0])

    def test_what_stops_a_join(self):
        self.assertIn("in width: 1280 vs 1920", jc.mismatch([probe(), probe(h=720, w=1280)]) or "")
        self.assertIn("other wmv3 settings", jc.mismatch([probe("wmv3", vhash="x"), probe("wmv3", vhash="y")]) or "")
        self.assertIn("audio", jc.mismatch([probe(), probe(acodec="mp3")]) or "")
        self.assertIn("other wmapro settings", jc.mismatch([probe(acodec="wmapro", ahash="x"),
                                                            probe(acodec="wmapro", ahash="y")]) or "")
        self.assertIsNone(jc.mismatch([probe(acodec="mp3", ahash="x"), probe(acodec="mp3", ahash="y")]))
        self.assertEqual(jc.mismatch([probe()]), "there is only one part")

    def test_containers(self):
        wmv = probe("vc1", "asf", acodec="wmapro")
        self.assertEqual(jc.plan([wmv, wmv]), (".mkv", None))
        avi = probe("mpeg4", "avi", acodec="mp3")
        self.assertEqual(jc.plan([avi, avi]), (".mkv", "mpeg4_unpack_bframes"))
        # separately encoded H.264 parts: MKV with the parameter sets in-band
        self.assertIsNone(jc.mismatch([probe(vhash="x"), probe(vhash="y")]))
        self.assertEqual(jc.plan([probe(vhash="x"), probe(vhash="y")]), (".mkv", "dump_extra=freq=keyframe"))

    def test_concat_list_quotes(self):
        self.assertEqual(jc.concat_list(["/a/it's.mp4"]), "ffconcat version 1.0\nfile '/a/it'\\''s.mp4'\n")


def clip(path, seconds=3, crf=23, size="320x240", freq=440):
    subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=30", "-f", "lavfi",
                    "-i", f"sine=frequency={freq}:sample_rate=48000", "-t", str(seconds), "-c:v", "libx264",
                    "-preset", "ultrafast", "-crf", str(crf), "-c:a", "aac", "-y", path], check=True)
    return path


@unittest.skipUnless(FFMPEG, "needs ffmpeg")
class RealJoin(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_two_parts_become_one_mp4_that_checks_out(self):
        parts = [clip(os.path.join(self.dir, f"X-pt{i}.mp4")) for i in (1, 2)]
        probes = [jc.probe(p) for p in parts]
        self.assertIsNone(jc.mismatch(probes))
        ext, bsf = jc.plan(probes)
        self.assertEqual((ext, bsf), (".mp4", None))
        out = os.path.join(self.dir, "out.tmp")
        jc.join(parts, out, ext, bsf)
        why, warnings = jc.check(out, probes, [os.path.getsize(p) for p in parts])
        self.assertIsNone(why)
        self.assertAlmostEqual(jc.duration(jc.probe(out)), 6.0, delta=0.2)

    def test_separately_encoded_h264_joins_as_mkv(self):
        parts = [clip(os.path.join(self.dir, "Y-pt1.mp4"), crf=20), clip(os.path.join(self.dir, "Y-pt2.mp4"), crf=35)]
        probes = [jc.probe(p) for p in parts]
        ext, bsf = jc.plan(probes)
        if bsf is None:
            self.skipTest("x264 wrote the same parameter sets for both")
        self.assertEqual(ext, ".mkv")
        out = os.path.join(self.dir, "y.tmp")
        jc.join(parts, out, ext, bsf)
        self.assertIsNone(jc.check(out, probes, [0, 0])[0])

    def test_avi_parts_without_timestamps_join_as_mkv(self):
        """XviD AVI rips carry no packet timestamps; Matroska needs them (ABS-163)."""
        parts = []
        for i in (1, 2):
            p = os.path.join(self.dir, f"Z-cd{i}.avi")
            subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30", "-f", "lavfi",
                            "-i", "sine=frequency=440:sample_rate=48000", "-t", "3", "-c:v", "mpeg4", "-bf", "2",
                            "-c:a", "ac3", "-y", p], check=True)
            parts.append(p)
        probes = [jc.probe(p) for p in parts]
        ext, bsf = jc.plan(probes)
        self.assertEqual(ext, ".mkv")
        out = os.path.join(self.dir, "z.tmp")
        jc.join(parts, out, ext, bsf)
        self.assertIsNone(jc.check(out, probes, [os.path.getsize(p) for p in parts])[0])
        self.assertAlmostEqual(jc.duration(jc.probe(out)), 6.0, delta=0.3)


# -- the whole join mode, against a fake Stash ------------------------------

def load_plugin():
    if "stashapi" not in sys.modules:           # outside Stash's venv: just enough of stashapi
        log = types.SimpleNamespace(info=lambda *a: None, warning=lambda *a: None, error=lambda *a: None,
                                    progress=lambda *a: None, exit=lambda *a, **k: None)
        sys.modules["stashapi"] = types.ModuleType("stashapi")
        sys.modules["stashapi.log"] = log
        sys.modules["stashapi.stashapp"] = types.SimpleNamespace(StashInterface=object)
    spec = importlib.util.spec_from_file_location("plugin", os.path.join(HERE, "censored-archiver.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeStash:
    """Scenes for the files on disk under the folder; moveFiles renames."""

    def __init__(self, library, files):
        self.library, self.files, self.moved = library, files, []      # files: path -> (scene id, file id)

    def get_configuration(self, *_):
        return {"general": {"stashes": [{"path": self.library}]}}

    def find_scenes(self, f=None, fragment=None, **_):
        want = f["path"]["value"].strip('"')
        return [{"id": sid, "code": "X", "files": [{"id": fid, "path": p}]}
                for p, (sid, fid) in self.files.items() if p.startswith(want)]

    def call_GQL(self, query, variables):
        inp = variables["input"]
        by_id = {fid: p for p, (_, fid) in self.files.items()}
        for fid in inp["ids"]:
            src = by_id[fid]
            dst = os.path.join(inp["destination_folder"], os.path.basename(src))
            shutil.move(src, dst)
            self.files[dst] = self.files.pop(src)
            self.moved.append((src, dst))
        return {"moveFiles": True}


@unittest.skipUnless(FFMPEG, "needs ffmpeg")
class JoinMode(unittest.TestCase):
    def setUp(self):
        self.plugin = load_plugin()
        self.root = tempfile.mkdtemp()
        self.sorted = os.path.join(self.root, "Sorted")
        self.censored = os.path.join(self.sorted, "Censored")
        self.trash = os.path.join(self.sorted, "z_trash")
        os.makedirs(self.trash)

    def tearDown(self):
        shutil.rmtree(self.root)

    def run_join(self, stash, **args):
        settings = {"censoredRoots": self.censored, "referenceRoots": "/nowhere", "archiveRoot": self.trash,
                    "logFile": os.path.join(self.root, "undo.jsonl")}
        cfg = self.plugin.Config(settings, {"mode": "join", "trash_root": self.trash, **args})
        return json.loads(self.plugin.Run(stash, cfg).join())

    def test_parts_in_place_are_joined_and_go_to_the_trash(self):
        folder = os.path.join(self.censored, "Censored SD", "X-1 Someone - Title (2012-01-01)")
        os.makedirs(os.path.join(folder, "extrafanart"))
        for i in (1, 2):
            clip(os.path.join(folder, f"X-1-pt{i}.mp4"))
            write(os.path.join(folder, f"X-1-pt{i}.en.srt"), f"1\n00:00:01,000 --> 00:00:02,000\nline {i}\n")
            write(os.path.join(folder, f"X-1-pt{i}.nfo"), f"<movie>{i}</movie>")
        write(os.path.join(folder, "folder.jpg"), "art")
        stash = FakeStash(self.sorted, {os.path.join(folder, f"X-1-pt{i}.mp4"): (f"{i}", f"f{i}") for i in (1, 2)})
        r = self.run_join(stash, folder=folder, parts=["X-1-pt1.mp4", "X-1-pt2.mp4"], name="X-1", target=folder)
        self.assertEqual(r["output"], os.path.join(folder, "X-1.mp4"))
        self.assertEqual(sorted(os.listdir(folder)), ["X-1.en.srt", "X-1.mp4", "X-1.nfo", "extrafanart", "folder.jpg"])
        merged = read(os.path.join(folder, "X-1.en.srt"))
        self.assertIn("00:00:04,000 --> 00:00:05,000\nline 2", merged)
        self.assertEqual(read(os.path.join(folder, "X-1.nfo")), "<movie>1</movie>")
        gone = os.path.join(self.trash, "Censored", "Censored SD", "X-1 Someone - Title (2012-01-01)")
        self.assertEqual(sorted(os.listdir(gone)), ["X-1-pt1.en.srt", "X-1-pt1.mp4", "X-1-pt1.nfo",
                                                    "X-1-pt2.en.srt", "X-1-pt2.mp4", "X-1-pt2.nfo"])
        self.assertEqual(len(stash.moved), 2)                       # the videos through moveFiles
        record = json.loads(read(os.path.join(self.root, "undo.jsonl")).splitlines()[-1])
        self.assertEqual(record["mode"], "join")
        self.assertEqual({f["file_id"] for f in record["files"]}, {"f1", "f2"})

    def test_copies_join_into_a_new_folder_and_are_deleted(self):
        staging = os.path.join(self.root, "Downloads", "_join", "X-2")
        os.makedirs(os.path.join(staging, "extrafanart"))
        for i in (1, 2):
            clip(os.path.join(staging, f"X-2-pt{i}.mp4"))
            write(os.path.join(staging, f"X-2-pt{i}.nfo"), f"<movie>{i}</movie>")
        write(os.path.join(staging, "fanart.jpg"), "art")
        write(os.path.join(staging, "extrafanart", "fanart1.jpg"), "art")
        target = os.path.join(self.censored, "Censored HD", "X-2 Someone - Title (2020-01-01)")
        r = self.run_join(FakeStash(self.sorted, {}), folder=staging, parts=["X-2-pt1.mp4", "X-2-pt2.mp4"],
                          name="X-2", target=target, copies=True)
        self.assertEqual(r["deleted"], 4)
        self.assertFalse(os.path.exists(staging))
        self.assertEqual(sorted(os.listdir(target)), ["X-2.mp4", "X-2.nfo", "extrafanart", "fanart.jpg"])
        self.assertEqual(os.listdir(os.path.join(target, "extrafanart")), ["fanart1.jpg"])

    def run_mode(self, stash, mode, **args):
        settings = {"censoredRoots": self.censored, "referenceRoots": "/nowhere", "archiveRoot": self.trash,
                    "logFile": os.path.join(self.root, "undo.jsonl")}
        cfg = self.plugin.Config(settings, {"mode": mode, "trash_root": self.trash, **args})
        return json.loads(getattr(self.plugin.Run(stash, cfg), mode)())

    def test_an_upgrade_is_joined_in_staging_then_placed_after_javinizer(self):
        staging = os.path.join(self.root, "Downloads", "_join", "X-3")
        os.makedirs(staging)
        for n in ("X-3 A.mp4", "X-3 B.mp4"):
            clip(os.path.join(staging, n))
            write(os.path.join(staging, n[:-4] + ".en.srt"), "1\n00:00:01,000 --> 00:00:02,000\nhi\n")
        stash = FakeStash(self.sorted, {})
        joined = os.path.join(staging, "joined")
        r = self.run_join(stash, folder=staging, parts=["X-3 A.mp4", "X-3 B.mp4"], name="X-3", target=joined,
                          copies=True)
        self.assertEqual(r["output"], os.path.join(joined, "X-3.mp4"))
        self.assertEqual(sorted(os.listdir(staging)), ["joined"])          # copies deleted, staging kept
        # javinizer organizes the joined file inside staging (here: by hand)
        org = os.path.join(staging, "organized", "X-3 Someone - Title (2020-01-01)")
        os.makedirs(org)
        shutil.move(os.path.join(joined, "X-3.mp4"), os.path.join(org, "X-3.mp4"))
        write(os.path.join(org, "X-3.nfo"), "<movie/>")
        target = os.path.join(self.censored, "Censored HD", "X-3 Someone - Title (2020-01-01)")
        with self.assertRaises(SystemExit):                                # not a staging folder
            self.run_mode(stash, "place", source=os.path.join(self.censored, "x"), target=target)
        r = self.run_mode(stash, "place", source=org, target=target, extras_folder=joined, extras_name="X-3")
        self.assertEqual(r["video"], os.path.join(target, "X-3.mp4"))
        self.assertEqual(sorted(os.listdir(target)), ["X-3.en.srt", "X-3.mp4", "X-3.nfo"])
        with self.assertRaises(SystemExit):                                # a library folder is never deleted
            self.run_mode(stash, "unstage", folder=target)
        self.run_mode(stash, "unstage", folder=staging)
        self.assertFalse(os.path.exists(staging))

    def test_an_ltx_copy_is_placed_under_a_reference_root_and_nowhere_else(self):
        """0.8.0: jav-scout files a downloaded LTX copy in Jasna DL (a reference root)."""
        ref = os.path.join(self.sorted, "Jasna DL")
        job = os.path.join(self.root, "Downloads", "jav-scout", "usenet", "X-7-nz0123")
        org = os.path.join(job, "organized", "X-7 Someone - [LTX] Title (2020-01-01)")
        os.makedirs(org)
        clip(os.path.join(org, "X-7_ltx_jasna-dl.mp4"))
        stash = FakeStash(self.sorted, {})
        settings = {"censoredRoots": self.censored, "referenceRoots": ref, "archiveRoot": self.trash,
                    "logFile": os.path.join(self.root, "undo.jsonl")}

        def place(target):
            cfg = self.plugin.Config(settings, {"mode": "place", "source": org, "target": target})
            return json.loads(self.plugin.Run(stash, cfg).place())
        with self.assertRaises(SystemExit) as e:
            place(os.path.join(self.root, "elsewhere", "X-7"))
        self.assertIn("not under a censored or reference root", str(e.exception.code))
        target = os.path.join(ref, "X-7 Someone - [LTX] Title (2020-01-01)")
        self.assertEqual(place(target)["video"], os.path.join(target, "X-7_ltx_jasna-dl.mp4"))

    def test_parts_in_a_download_subfolder_join_into_the_job_folder(self):
        """JDownloader saves a file host's parts in <job>/<package>/; they join into <job>/joined."""
        job = os.path.join(self.root, "Downloads", "jav-scout", "filehosts", "X-6-uploadgig0123")
        pkg = os.path.join(job, "X-6 (review 1)")
        os.makedirs(pkg)
        for n in ("X6A.mp4", "X6B.mp4"):
            clip(os.path.join(pkg, n))
        stash = FakeStash(self.sorted, {})
        with self.assertRaises(SystemExit) as e:                           # outside staging and the censored roots
            self.run_join(stash, folder=pkg, parts=["X6A.mp4", "X6B.mp4"], name="X-6",
                          target=os.path.join(self.root, "elsewhere"), copies=True)
        self.assertIn("not under a censored root", str(e.exception.code))
        joined = os.path.join(job, "joined")
        r = self.run_join(stash, folder=pkg, parts=["X6A.mp4", "X6B.mp4"], name="X-6", target=joined, copies=True)
        self.assertEqual(r["output"], os.path.join(joined, "X-6.mp4"))
        self.assertEqual(os.listdir(pkg), [])                              # copies deleted

    def test_the_new_staging_folders_are_staging_too(self):
        """jav-scout 0.51 stages under <root>/joins, /filehosts and /usenet."""
        stash = FakeStash(self.sorted, {})
        root = os.path.join(self.root, "Downloads", "jav-scout")
        for child in ("usenet", "filehosts", "joins"):
            job = os.path.join(root, child, "X-5-nz0123")
            org = os.path.join(job, "organized", "X-5 Someone - Title (2020-01-01)")
            os.makedirs(org)
            clip(os.path.join(org, "X-5.mp4"))
            target = os.path.join(self.censored, "Censored HD", f"X-5 {child}")
            r = self.run_mode(stash, "place", source=org, target=target)
            self.assertEqual(r["video"], os.path.join(target, "X-5.mp4"))
            with self.assertRaises(SystemExit):                            # the staging folder itself stays
                self.run_mode(stash, "unstage", folder=os.path.join(root, child))
            with self.assertRaises(SystemExit):                            # only a job folder directly in it
                self.run_mode(stash, "unstage", folder=os.path.join(job, "organized"))
            self.run_mode(stash, "unstage", folder=job)
            self.assertFalse(os.path.exists(job))
        self.assertFalse(core.in_staging(os.path.join(root, "pikpak", "X-5")))     # PikPak copies aren't staging

    def test_parts_that_differ_stop_before_anything_changes(self):
        folder = os.path.join(self.censored, "Censored SD", "X-3 x")
        os.makedirs(folder)
        clip(os.path.join(folder, "X-3-pt1.mp4"))
        clip(os.path.join(folder, "X-3-pt2.mp4"), size="640x480")
        with self.assertRaises(SystemExit) as e:
            self.run_join(FakeStash(self.sorted, {}), folder=folder, parts=["X-3-pt1.mp4", "X-3-pt2.mp4"],
                          name="X-3", target=folder)
        self.assertIn("without re-encoding", str(e.exception.code))
        self.assertEqual(sorted(os.listdir(folder)), ["X-3-pt1.mp4", "X-3-pt2.mp4"])

    def test_parts_that_differ_can_be_re_encoded_into_one_h264(self):
        staging = os.path.join(self.root, "Downloads", "_join", "X-4")
        os.makedirs(staging)
        clip(os.path.join(staging, "X-4 A.mp4"), seconds=2)
        clip(os.path.join(staging, "X-4 B.mp4"), seconds=2, size="640x480", freq=880)
        write(os.path.join(staging, "X-4 B.en.srt"), "1\n00:00:01,000 --> 00:00:02,000\nhi\n")
        args = dict(folder=staging, parts=["X-4 A.mp4", "X-4 B.mp4"], name="X-4",
                    target=os.path.join(staging, "joined"), copies=True)
        with self.assertRaises(SystemExit):
            self.run_join(FakeStash(self.sorted, {}), **args)
        r = self.run_join(FakeStash(self.sorted, {}), reencode=True, **args)
        self.assertTrue(r["reencoded"])
        self.assertEqual(r["output"], os.path.join(staging, "joined", "X-4.mp4"))
        pr = jc.probe(r["output"])
        v = jc.streams(pr, "video")[0]
        self.assertEqual((v["codec_name"], v["width"], v["height"]), ("h264", 320, 240))     # part 1's size
        self.assertEqual(jc.streams(pr, "audio")[0]["codec_name"], "aac")
        self.assertAlmostEqual(jc.duration(pr), 4.0, delta=0.2)
        self.assertIn("00:00:03,000 --> 00:00:04,000", read(os.path.join(staging, "joined", "X-4.en.srt")))


if __name__ == "__main__":
    unittest.main()
