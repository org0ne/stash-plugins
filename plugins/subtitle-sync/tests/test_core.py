"""Tests for subs_core and align_core. From the plugin folder, with the
Python Stash runs plugins with (numpy):
    /srv/stash/.venv/bin/python3 -m unittest discover -s tests"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import align_core as ac  # noqa: E402
import subs_core as sc  # noqa: E402

SRT = b"1\n00:00:01,000 --> 00:00:02,500\nhello\n\n2\n00:01:00,000 --> 00:01:01,000\nworld\ntwo lines\n\n"
VTT = b"WEBVTT\n\nNOTE made by hand\n\nc1\n00:00:01.000 --> 00:00:02.000 align:start\nhi\n\n00:00:05.000 --> 00:00:06.000\nthere\n"
ASS = (b"[Script Info]\nTitle: x\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
       b"Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,a, with comma\n"
       b"Comment: 0,0:00:03.00,0:00:04.00,Default,,0,0,0,,note\n")


class SubsTest(unittest.TestCase):
    def test_srt_roundtrip_and_shift(self):
        sub = sc.parse(SRT, "srt")
        self.assertEqual([(c.start, c.end) for c in sub.cues], [(1.0, 2.5), (60.0, 61.0)])
        moved, dropped = sc.retime(sub, lambda s, e: None if s > 30 else (s + 10, e + 10))
        self.assertEqual(dropped, 1)
        self.assertEqual(sc.render(moved), b"1\n00:00:11,000 --> 00:00:12,500\nhello\n\n")

    def test_vtt_keeps_header_ids_and_settings(self):
        sub = sc.parse(VTT, "vtt")
        self.assertEqual(len(sub.cues), 2)
        out = sc.render(sc.retime(sub, lambda s, e: (s + 1, e + 1))[0]).decode()
        self.assertTrue(out.startswith("WEBVTT\n\nNOTE made by hand\n\nc1\n00:00:02.000 --> 00:00:03.000 align:start\nhi\n"))
        self.assertIn("00:00:06.000 --> 00:00:07.000\nthere", out)

    def test_ass_events(self):
        sub = sc.parse(ASS, "ass")
        self.assertEqual([(c.start, c.end) for c in sub.cues], [(1.0, 2.0), (3.0, 4.0)])
        out = sc.render(sc.retime(sub, lambda s, e: (s + 61.5, e + 61.5))[0]).decode()
        self.assertIn("Dialogue: 0,0:01:02.50,0:01:03.50,Default,,0,0,0,,a, with comma", out)
        self.assertIn("Comment: 0,0:01:04.50,0:01:05.50,Default,,0,0,0,,note", out)
        self.assertTrue(out.startswith("[Script Info]"))

    def test_encodings_and_crlf_survive(self):
        raw = "1\r\n00:00:01,000 --> 00:00:02,000\r\nこんにちは\r\n\r\n".encode("cp932")
        sub = sc.parse(raw, "srt")
        self.assertEqual(sub.encoding, "cp932")
        self.assertEqual(sc.render(sub), raw)
        bom = b"\xef\xbb\xbf" + SRT
        self.assertTrue(sc.render(sc.parse(bom, "srt")).startswith(b"\xef\xbb\xbf1\n"))

    def test_merge_and_split_parts(self):
        a, b = sc.parse(SRT, "srt"), sc.parse(SRT, "srt")
        joined = sc.merge([a, None, b], [0.0, 100.0, 200.0])
        self.assertEqual([c.start for c in joined.cues], [1.0, 60.0, 201.0, 260.0])
        parts = sc.split(joined, [0.0, 150.0], [150.0, 150.0])
        self.assertEqual([c.start for c in parts[0].cues], [1.0, 60.0])
        self.assertEqual([c.start for c in parts[1].cues], [51.0, 110.0])

    def test_suffixes_and_fleet(self):
        names = ["X-1.mp4", "X-1.en.srt", "X-1.co.srt", "X-1_eng.vtt", "X-1.nfo", "X-10.mp4", "X-10.en.srt",
                 "X-1-pt2.mp4", "X-1-pt2.en.srt", "X-1.ja.pass1.srt"]
        self.assertEqual(sc.subtitle_suffixes(names, "X-1"), [".co.srt", ".en.srt", ".ja.pass1.srt", "_eng.vtt"])
        self.assertEqual(sc.subtitle_suffixes(names, "X-1-pt2"), [".en.srt"])
        self.assertTrue(sc.fleet_made(".co.srt", ["co", "qu"]))
        self.assertTrue(sc.fleet_made(".ja.pass1.english.srt", ["co"]))
        self.assertTrue(sc.fleet_made(".ja.whisperjav.srt", ["co"]))
        self.assertFalse(sc.fleet_made(".en.srt", ["co", "qu"]))


def soundtrack(seconds: float, seed: int) -> np.ndarray:
    """Speech-like test audio: bursts of filtered noise at random pitches
    and lengths, with pauses."""
    rng = np.random.default_rng(seed)
    out = np.zeros(int(seconds * ac.RATE), dtype=np.float32)
    t = 0
    while t < out.size:
        n = int(rng.uniform(0.15, 1.2) * ac.RATE)
        f = rng.uniform(200, 2500)
        k = np.arange(min(n, out.size - t))
        tone = np.sin(2 * np.pi * f * k / ac.RATE) * rng.uniform(0.05, 0.4)
        out[t:t + k.size] = tone + rng.normal(0, 0.02, k.size)
        t += k.size + int(rng.uniform(0.05, 0.6) * ac.RATE)
    return out


class AlignTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.a = soundtrack(1500, 1)
        r = ac.RATE
        other = soundtrack(90, 2)
        # B: 15 s of another intro, A[0:600], (A[600:700] cut), A[700:1200],
        # 90 s of foreign footage, A[1200:1500] at half the level
        cls.b = np.concatenate([other[:15 * r], cls.a[:600 * r], cls.a[700 * r:1200 * r], other,
                                0.5 * cls.a[1200 * r:]])
        cls.al = ac.align(cls.a, cls.b)

    @staticmethod
    def expected(t):
        if t < 600:
            return t + 15
        if t < 700:
            return None
        if t < 1200:
            return t - 100 + 15
        return t - 100 + 15 + 90

    def test_segments(self):
        self.assertIsNone(self.al.problem())
        self.assertEqual(len(self.al.segments), 3)
        offs = [round(s.offset, 1) for s in self.al.segments]
        self.assertEqual(offs, [-15.0, 85.0, -5.0])

    def test_mapping(self):
        errs, wrong = [], 0
        for t in np.arange(1, 1499, 3.7):
            e = self.expected(t)
            got, _ = self.al.map_time(float(t))
            if e is None:
                # inside the cut, only the edge slack may map it
                if got is not None and min(t - 600, 700 - t) > ac.EDGE_SLACK:
                    wrong += 1
            elif got is not None:
                errs.append(abs(got - e))
        self.assertEqual(wrong, 0)
        self.assertGreater(len(errs), 330)
        self.assertLess(max(errs), 0.1)

    def test_cue_never_spans_a_cut(self):
        m = self.al.cue_mapper()
        s, e = m(595.0, 605.0)            # starts before the cut, ends inside it
        self.assertAlmostEqual(s, 610.0, delta=0.1)
        self.assertAlmostEqual(e, 620.0, delta=0.1)
        self.assertIsNone(m(650.0, 652.0))

    def test_sparse_reading_finds_the_same_segments(self):
        calls = []

        def fetch(start, duration):
            calls.append(duration)
            i = int(round(start * ac.RATE))
            return self.b[i:i + int(round(duration * ac.RATE))]
        al = ac.align(self.a, ac.SparseB(self.b.size / ac.RATE, fetch))
        self.assertIsNone(al.problem())
        self.assertEqual([round(s.offset, 1) for s in al.segments], [-15.0, 85.0, -5.0])
        self.assertLess(al.read_b, 0.75 * self.b.size / ac.RATE)     # not read whole
        for t, e in ((100, 115), (650, None), (900, 815), (1400, 1405)):
            got, _ = al.map_time(t)
            if e is None:
                self.assertIsNone(got)
            else:
                self.assertAlmostEqual(got, e, delta=0.1)

    def test_cache_round_trip(self):
        al = ac.from_dict(ac.to_dict(self.al))
        self.assertEqual(al.summary(), self.al.summary())
        self.assertIsNone(al.problem())
        self.assertEqual(al.map_time(900.0)[0], self.al.map_time(900.0)[0])

    def test_unrelated_audio_is_refused(self):
        al = ac.align(self.a[:600 * ac.RATE], soundtrack(600, 9))
        self.assertIsNotNone(al.problem())


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class DecodeTest(unittest.TestCase):
    def test_timestamp_gap_is_kept(self):
        """Audio with a hole in its timestamps decodes to the player's clock."""
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "gap.mka")             # 3 s, a 2 s hole in the timestamps, 3 s
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=f=440:d=6",
                            "-af", "asetpts='if(gte(T,3),PTS+2/TB,PTS)'", "-c:a", "flac", out], check=True)
            audio = ac.decode_audio(out)
            self.assertAlmostEqual(audio.size / ac.RATE, 8.0, delta=0.15)


if __name__ == "__main__":
    unittest.main()
