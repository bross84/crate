import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import previews

RSGAIN_OUTPUT = (
    "Filename\tLoudness (LUFS)\tGain (dB)\tPeak\t Peak (dB)\tPeak Type\tClipping Adjustment?\n"
    "01.mp3\t-7.95\t-10.05\t1.003026\t0.03\tTrue\tN\n"
)


class LoudnessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = pathlib.Path(self.temp.name)
        (self.folder / "01.mp3").write_bytes(b"audio")

    def run_rsgain(self, stdout=RSGAIN_OUTPUT):
        return patch.multiple(
            previews,
            shutil=type("S", (), {"which": staticmethod(lambda name: "/usr/bin/rsgain")}),
            subprocess=type("P", (), {
                "run": staticmethod(lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout, "")),
                "TimeoutExpired": subprocess.TimeoutExpired,
            }),
        )

    def test_reads_track_gain_and_peak(self):
        with self.run_rsgain():
            self.assertEqual(previews.loudness(self.folder / "01.mp3"), {"gain_db": -10.05, "peak": 1.003026})

    def test_skips_formats_rsgain_cannot_tag(self):
        (self.folder / "02.webm").write_bytes(b"audio")
        with self.run_rsgain():
            self.assertIsNone(previews.loudness(self.folder / "02.webm"))

    def test_no_rsgain_installed(self):
        with patch.object(previews.shutil, "which", return_value=None):
            self.assertIsNone(previews.loudness(self.folder / "01.mp3"))

    def test_normalize_fills_missing_gain_only(self):
        manifest = self.folder / "playlist.json"
        manifest.write_text(json.dumps({"state": "done", "tracks": [
            {"file": "01.mp3", "title": "a"},
            {"file": "02.mp3", "title": "b", "gain_db": -3.0, "peak": 0.9},
        ]}))
        with self.run_rsgain():
            self.assertEqual(previews.normalize(self.folder), 1)
        tracks = json.loads(manifest.read_text())["tracks"]
        self.assertEqual(tracks[0]["gain_db"], -10.05)
        self.assertEqual(tracks[1]["gain_db"], -3.0)

    def test_normalize_leaves_building_playlists_alone(self):
        (self.folder / "playlist.json").write_text(json.dumps({"state": "building", "tracks": [{"file": "01.mp3"}]}))
        with self.run_rsgain():
            self.assertEqual(previews.normalize(self.folder), 0)


if __name__ == "__main__":
    unittest.main()
