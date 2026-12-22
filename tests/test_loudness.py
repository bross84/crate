import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import previews

HEADER = "Filename\tLoudness (LUFS)\tGain (dB)\tPeak\t Peak (dB)\tPeak Type\tClipping Adjustment?\n"


def scan(name, lufs, peak):
    return f"{HEADER}{name}\t{lufs}\t{-18 - lufs:.2f}\t{peak}\t0\tTrue\tN\n"


class FakeTools:
    """rsgain and ffmpeg stand-ins: ffmpeg 'encodes' by writing its output file."""

    def __init__(self, before, after, ffmpeg=True):
        self.before, self.after, self.ffmpeg = before, after, ffmpeg
        self.calls = []
        self.encoded = False

    def which(self, name):
        return None if name == "ffmpeg" and not self.ffmpeg else f"/usr/bin/{name}"

    def run(self, cmd, **kwargs):
        self.calls.append(cmd)
        if cmd[0].endswith("ffmpeg"):
            pathlib.Path(cmd[-1]).write_bytes(b"even")
            self.encoded = True
            return subprocess.CompletedProcess(cmd, 0, "", "")
        name = pathlib.Path(cmd[-1]).name
        lufs, peak = self.after if self.encoded else self.before
        return subprocess.CompletedProcess(cmd, 0, scan(name, lufs, peak), "")


class LoudnessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = pathlib.Path(self.temp.name)
        (self.folder / "01.mp3").write_bytes(b"audio")

    def tools(self, fake):
        return patch.multiple(previews, shutil=fake, subprocess=type("P", (), {
            "run": fake.run, "TimeoutExpired": subprocess.TimeoutExpired}))

    def ffmpeg_filters(self, fake):
        cmd = next(c for c in fake.calls if c[0].endswith("ffmpeg"))
        return cmd[cmd.index("-af") + 1]

    def test_loud_song_is_turned_down_without_limiter(self):
        fake = FakeTools(before=(-8.0, 0.9), after=(-14.0, 0.45))
        with self.tools(fake):
            name, details = previews.even_out(self.folder / "01.mp3")
        self.assertEqual(name, "01.mp3")
        self.assertEqual(details, {"loudness": "even", "lufs": -14.0, "peak": 0.45})
        self.assertEqual(self.ffmpeg_filters(fake), "volume=-6.00dB")
        self.assertEqual((self.folder / "01.mp3").read_bytes(), b"even")
        self.assertIn("--tagmode=i", fake.calls[-1])  # tags written to the rewritten file

    def test_boost_past_the_ceiling_adds_limiter(self):
        fake = FakeTools(before=(-20.0, 0.8), after=(-14.1, 0.84))
        with self.tools(fake):
            previews.even_out(self.folder / "01.mp3")
        self.assertTrue(self.ffmpeg_filters(fake).startswith("volume=6.00dB,alimiter=limit=0.8414:level=0"))

    def test_song_already_at_target_is_only_tagged(self):
        fake = FakeTools(before=(-14.2, 0.9), after=None)
        with self.tools(fake):
            name, details = previews.even_out(self.folder / "01.mp3")
        self.assertFalse(any(c[0].endswith("ffmpeg") for c in fake.calls))
        self.assertEqual(details["loudness"], "even")

    def test_without_ffmpeg_song_is_tagged_but_not_marked_even(self):
        fake = FakeTools(before=(-8.0, 0.9), after=None, ffmpeg=False)
        with self.tools(fake):
            self.assertEqual(previews.even_out(self.folder / "01.mp3"), ("01.mp3", {}))
        self.assertIn("--tagmode=i", fake.calls[-1])

    def test_webm_becomes_opus(self):
        (self.folder / "02.webm").write_bytes(b"audio")
        fake = FakeTools(before=(-9.0, 0.9), after=(-14.0, 0.5))
        real_run = fake.run

        def run(cmd, **kwargs):  # the remux isn't an encode: don't flip to the "after" levels
            if cmd[0].endswith("ffmpeg") and "copy" in cmd:
                pathlib.Path(cmd[-1]).write_bytes(b"opus")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real_run(cmd, **kwargs)

        fake.run = run
        with self.tools(fake):
            name, details = previews.even_out(self.folder / "02.webm")
        self.assertEqual(name, "02.opus")
        self.assertFalse((self.folder / "02.webm").exists())
        self.assertEqual(details["lufs"], -14.0)

    def test_normalize_does_songs_not_yet_even(self):
        manifest = self.folder / "playlist.json"
        manifest.write_text(json.dumps({"state": "done", "tracks": [
            {"file": "01.mp3", "title": "a", "gain_db": -10.0},
            {"file": "02.mp3", "title": "b", "loudness": "even"},
        ]}))
        fake = FakeTools(before=(-8.0, 0.9), after=(-14.0, 0.45))
        with self.tools(fake):
            self.assertEqual(previews.normalize(self.folder), 1)
        tracks = json.loads(manifest.read_text())["tracks"]
        self.assertEqual(tracks[0]["loudness"], "even")
        self.assertNotIn("gain_db", tracks[0])

    def test_normalize_leaves_building_playlists_alone(self):
        (self.folder / "playlist.json").write_text(json.dumps({"state": "building", "tracks": [{"file": "01.mp3"}]}))
        with self.tools(FakeTools(before=(-8.0, 0.9), after=(-14.0, 0.45))):
            self.assertEqual(previews.normalize(self.folder), 0)


if __name__ == "__main__":
    unittest.main()
