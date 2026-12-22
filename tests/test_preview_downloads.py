import pathlib
import tempfile
import unittest
from unittest.mock import Mock, patch

import previews
import slskd_client


class Clock:
    def __init__(self):
        self.now = 100.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = pathlib.Path(self.temp.name)
        self.client = slskd_client.Client("http://slskd", "test", self.folder)
        self.addCleanup(self.client.close)
        self.clock = Clock()
        for name in ("monotonic", "sleep"):
            timer = patch.object(slskd_client.time, name, getattr(self.clock, name))
            timer.start()
            self.addCleanup(timer.stop)

    def transfer(self, state, received=0, **details):
        self.client._request = Mock()
        self.client._request.return_value.json.return_value = {
            "transfers": [{"state": state, "size": 100, "bytesTransferred": received, **details}]
        }

    def test_rejected_transfer_fails_immediately(self):
        self.transfer("Completed, Rejected", exception="File not shared")
        with self.assertRaisesRegex(RuntimeError, "File not shared"):
            self.client._wait_for_file("batch", "preview", "song.mp3")
        self.assertEqual(self.clock.now, 100)

    def test_search_waits_for_processed_responses_and_removes_owned_search(self):
        self.client._request = Mock()

        def request(method, path, **kwargs):
            response = Mock()
            if method == "POST":
                response.json.return_value = {"id": "search-id"}
            elif path.endswith("/responses"):
                response.json.return_value = [{"username": "peer", "files": [{"filename": "track.mp3"}]}]
            elif method == "GET":
                response.json.return_value = {"isComplete": self.clock.now >= 140, "fileCount": 200}
            return response

        self.client._request.side_effect = request
        with self.assertRaisesRegex(TimeoutError, "still collecting"):
            self.client.search("slow album", deadline=self.clock.now + 23)
        self.assertFalse(self.client.search_cache)
        search_id, results = self.client.search("slow album")
        self.assertEqual(search_id, "search-id")
        self.assertEqual(len(results), 1)
        self.assertEqual(self.clock.now, 140)
        self.assertEqual(sum(call.args[0] == "POST" for call in self.client._request.call_args_list), 1)
        self.client.close()
        self.client._request.assert_any_call("DELETE", "/searches/search-id", timeout=5)

    def test_cleanup_is_limited_to_crate_preview_destination(self):
        destination = "Crate Previews/run/01-test"
        preview = self.folder / destination
        preview.mkdir(parents=True)
        (preview / "song.mp3").write_bytes(b"temporary")
        manual = self.folder / "Manual Album"
        manual.mkdir()
        (manual / "song.mp3").write_bytes(b"keep")
        self.client._clean_preview_destination(destination)
        self.assertFalse(preview.exists())
        self.assertEqual((manual / "song.mp3").read_bytes(), b"keep")

    def test_remote_queue_has_short_timeout(self):
        self.transfer("Queued, Remotely")
        with self.assertRaisesRegex(TimeoutError, "Queued with peer"):
            self.client._wait_for_file("batch", "preview", "song.mp3")
        self.assertEqual(self.clock.now, 100 + slskd_client.PREVIEW_QUEUE_TIMEOUT)

    def test_stalled_transfer_has_inactivity_timeout(self):
        self.transfer("InProgress", received=30)
        with self.assertRaisesRegex(TimeoutError, "stalled"):
            self.client._wait_for_file("batch", "preview", "song.mp3")
        self.assertEqual(self.clock.now, 100 + slskd_client.PREVIEW_STALL_TIMEOUT)

    def test_completed_file_must_have_expected_size(self):
        self.transfer("Completed, Succeeded", received=100)
        destination = self.folder / "preview"
        destination.mkdir()
        downloaded = destination / "song.mp3"
        downloaded.write_bytes(b"x" * 100)
        self.assertEqual(self.client._wait_for_file("batch", "preview", "song.mp3"), downloaded)
        downloaded.write_bytes(b"partial")
        with self.assertRaisesRegex(TimeoutError, "file is missing"):
            self.client._wait_for_file("batch", "preview", "song.mp3")

    def test_prefers_available_peer_and_retries_a_different_peer(self):
        filename = "Artist\\Album\\Song.mp3"

        def result(user, free, queue, rate):
            return ({"username": user, "hasFreeUploadSlot": free, "queueLength": queue},
                    {"filename": filename, "bitRate": rate, "size": 100})

        results = [result("queued", False, 2, 320), result("free", True, 0, 192),
                   result("free", True, 0, 128)]
        self.client.search = Mock(return_value=("search", results))
        self.client._enqueue = Mock(side_effect=[("first", 1), ("second", 1)])
        self.client._cancel_batch = Mock()
        downloaded = self.folder / "downloaded.mp3"
        downloaded.write_bytes(b"audio")
        self.client._wait_for_file = Mock(side_effect=[RuntimeError("File not shared"), downloaded])
        preview = self.client.download_preview("Artist", "Album", "Song", None, self.folder, 1,
                                               "lossy_320", "run")
        self.assertEqual(preview, "01.mp3")
        self.assertEqual([call.args[0] for call in self.client._enqueue.call_args_list], ["free", "queued"])
        self.client._cancel_batch.assert_called_once_with("first")

    def test_retries_are_bounded_even_with_many_queued_peers(self):
        results = [({"username": f"peer-{i}", "queueLength": 2},
                    {"filename": "Artist\\Album\\Song.mp3", "bitRate": 320, "size": 100})
                   for i in range(20)]
        self.client.search = Mock(return_value=("search", results))
        self.client._enqueue = Mock(return_value=("batch", 1))
        self.client._cancel_batch = Mock()

        def wait(*args, timeout, **kwargs):
            self.clock.sleep(min(timeout, slskd_client.PREVIEW_QUEUE_TIMEOUT))
            raise TimeoutError("Queued with peer")

        self.client._wait_for_file = Mock(side_effect=wait)
        with self.assertRaisesRegex(RuntimeError, "Queued with peer"):
            self.client.download_preview("Artist", "Album", "Song", None, self.folder, 1, "lossy_320", "run")
        self.assertEqual(self.client._enqueue.call_count, slskd_client.PREVIEW_MAX_PEERS)
        self.assertEqual(self.client._cancel_batch.call_count, slskd_client.PREVIEW_MAX_PEERS)
        self.assertLessEqual(self.clock.now - 100, slskd_client.PREVIEW_TRACK_TIMEOUT)

    def test_title_must_match_song_filename_and_not_a_demo(self):
        peer = {"username": "peer", "hasFreeUploadSlot": True}
        results = [(peer, {"filename": f"Carcass\\Heartwork\\{name}.mp3", "bitRate": 320})
                   for name in ("01 Buried Dreams", "02 Heartwork - Demo", "03 Heartwork")]
        matches = self.client._track_candidates(results, "Carcass", "Heartwork", "Heartwork", None, "lossy_320")
        self.assertEqual([match[2]["filename"] for match in matches], ["Carcass\\Heartwork\\03 Heartwork.mp3"])

    def test_album_tracklist_prefers_the_album_over_combined_compilations(self):
        peer = {"username": "peer", "hasFreeUploadSlot": True}
        results = [(peer, {"filename": name, "bitRate": 320, "length": 100}) for name in (
            "Descendents\\Milo Goes to College - Somery\\01 All.mp3",
            "Descendents\\Milo Goes to College - Somery\\02 No All.mp3",
            "Descendents\\Milo Goes to College - Somery\\03 Compilation Song.mp3",
            "Descendents\\Milo Goes to College\\01 Myage.mp3",
            "Descendents\\Milo Goes to College\\02 Hope.mp3",
        )]
        self.client.search = Mock(return_value=("search", results))
        self.assertEqual(self.client.album_tracks("Descendents", "Milo Goes to College", "lossy_320", limit=None),
                         [("Myage", 100), ("Hope", 100)])


class PlaylistTests(unittest.TestCase):
    def test_saved_artist_id_uses_listenbrainz_popularity(self):
        markdown = "| Artist | Album |\n|---|---|\n| Bathory | Blood Fire Death |\n"
        lookup = previews.Lookup("token")
        self.addCleanup(lookup.http.close)
        lookup.artist_mbid = Mock(side_effect=RuntimeError("MusicBrainz unavailable"))
        lookup.http.get = Mock()
        response = lookup.http.get.return_value
        response.status_code = 200
        response.json.return_value = [
            {"recording_name": title, "release_name": "Blood Fire Death", "total_listen_count": count,
             "length": 300000, "recording_mbid": title}
            for title, count in (("Outro", 999), ("Blood Fire Death", 87), ("Dies Irae", 88), ("A Fine Day to Die", 130),
                                 ("Holocaust", 68))
        ]
        peer = Mock()
        peer.download_preview.side_effect = lambda *args, **kwargs: f"{args[5]:02d}.mp3"
        with tempfile.TemporaryDirectory() as path, patch.object(previews, "Lookup", return_value=lookup):
            playlist = previews.build(markdown, pathlib.Path(path), "token", slskd_client=peer,
                                      pick_metadata=[{"artist": "Bathory", "album": "Blood Fire Death", "artist_mbid": "id"}])
        lookup.artist_mbid.assert_not_called()
        self.assertEqual([track["title"] for track in playlist["tracks"]], ["A Fine Day to Die", "Dies Irae"])
        self.assertTrue(all(track["selection_source"] == "listenbrainz" for track in playlist["tracks"]))

    def test_resume_keeps_completed_tracks_and_skips_unavailable_song(self):
        markdown = "| Artist | Album |\n|---|---|\n| First | A |\n| Second | B |\n"
        with tempfile.TemporaryDirectory() as path:
            folder = pathlib.Path(path)
            first = {"artist": "First", "album": "A", "title": "One", "file": "01.mp3"}
            second = {"artist": "First", "album": "A", "title": "Two", "file": "02.mp3"}
            for track in (first, second):
                (folder / track["file"]).write_bytes(b"saved")
            lookup = Mock()
            lookup.popular_songs.return_value = [("Unavailable", 100, None, None),
                                                  ("Available", 100, None, None)]
            peer = Mock()
            peer.album_tracks.return_value = [("Backup", 100)]

            def download(artist, album, title, seconds, folder, number, *args, **kwargs):
                if title == "Unavailable":
                    raise TimeoutError("Queued with peer")
                filename = f"{number:02d}.mp3"
                (folder / filename).write_bytes(b"new")
                return filename

            peer.download_preview.side_effect = download
            with patch.object(previews, "Lookup", return_value=lookup):
                playlist = previews.build(markdown, folder, "", slskd_client=peer,
                                          resume={"tracks": [first, second], "missing": []})
            self.assertEqual(playlist["state"], "done")
            self.assertEqual([t["title"] for t in playlist["tracks"]], ["One", "Two", "Available", "Backup"])
            self.assertEqual((folder / "01.mp3").read_bytes(), b"saved")
            self.assertEqual((folder / "04.mp3").read_bytes(), b"new")


if __name__ == "__main__":
    unittest.main()
