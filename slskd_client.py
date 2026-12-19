"""Small slskd REST client for Crate preview tracks and explicit album downloads."""
import pathlib
import re
import shutil
import time
import unicodedata
import uuid
from urllib.parse import quote

import httpx

AUDIO_LOSSY = {"mp3", "m4a", "aac", "ogg", "opus"}
AUDIO_LOSSLESS = {"flac", "wav"}


def fold(text):
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def safe_part(value, limit=100):
    value = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", " ", value or "")
    value = re.sub(r"\s+", " ", value).strip(" .")
    return value[:limit].strip(" .") or "Crate"


def safe_relative(value):
    """Clean a slskd destination path, rejecting absolute paths and traversal."""
    path = pathlib.PurePosixPath((value or "").replace("\\", "/"))
    if not path.parts or path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise ValueError("The slskd destination must be a relative folder path without '..'.")
    return "/".join(safe_part(part) for part in path.parts)


class Client:
    def __init__(self, url, api_key, downloads_path=""):
        self.base = url.rstrip("/") + "/api/v0"
        self.headers = {"X-API-Key": api_key}
        self.downloads_path = pathlib.Path(downloads_path).expanduser() if downloads_path else None
        self.http = httpx.Client(headers=self.headers, timeout=30)
        self.search_cache = {}
        self.last_search = 0.0

    def _request(self, method, path, **kwargs):
        response = self.http.request(method, self.base + path, **kwargs)
        if response.status_code in (401, 403):
            raise RuntimeError("slskd rejected the API key or it lacks read/write access.")
        response.raise_for_status()
        return response

    def check(self):
        self._request("GET", "/session")
        if self.downloads_path and not self.downloads_path.is_dir():
            raise RuntimeError(f"The slskd downloads folder isn't mounted in Crate: {self.downloads_path}")

    def close(self):
        self.http.close()

    @staticmethod
    def _files(responses):
        for response in responses or []:
            if not isinstance(response, dict):
                continue
            for item in response.get("files") or []:
                if isinstance(item, dict):
                    yield response, item

    def search(self, query, timeout_ms=15000):
        cache_key = fold(query)
        cached = self.search_cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < 900:
            return cached[1], cached[2]
        delay = 5 - (time.monotonic() - self.last_search)
        if delay > 0:
            time.sleep(delay)
        response = self._request("POST", "/searches", json={
            "searchText": query, "fileLimit": 10000, "filterResponses": True,
            "responseLimit": 500, "searchTimeout": timeout_ms,
        })
        self.last_search = time.monotonic()
        try:
            search_id = response.json().get("id")
        except ValueError:
            search_id = None
        if not search_id:
            raise RuntimeError("slskd started a search but didn't return its ID.")
        deadline = time.monotonic() + timeout_ms / 1000 + 8
        result = []
        while time.monotonic() < deadline:
            state = self._request("GET", f"/searches/{search_id}", params={"includeResponses": "true"}).json()
            result = list(self._files(state.get("responses")))
            if state.get("isComplete") or "complete" in str(state.get("state", "")).casefold():
                break
            time.sleep(.7)
        if not result:
            response = self._request("GET", f"/searches/{search_id}/responses")
            result = list(self._files(response.json()))
        self.search_cache[cache_key] = (time.monotonic(), search_id, result)
        return search_id, result

    @staticmethod
    def _audio_file(item, quality):
        filename = (item.get("filename") or "").replace("\\", "/")
        ext = (item.get("extension") or pathlib.PurePosixPath(filename).suffix.lstrip(".")).lower()
        if ext not in AUDIO_LOSSY | AUDIO_LOSSLESS:
            return None
        bitrate = item.get("bitRate")
        if quality == "lossy_320":
            if ext not in AUDIO_LOSSY or bitrate is None or int(bitrate) > 320:
                return None
            quality_score = int(bitrate)
        else:
            if ext in AUDIO_LOSSLESS:
                quality_score = 100000 + int(item.get("bitDepth") or 0) * 100 + int(item.get("sampleRate") or 0) // 1000
            else:
                quality_score = min(int(bitrate or 0), 320)
        return filename, ext, quality_score

    def _track_candidates(self, results, artist, album, title, seconds, quality):
        title_words = fold(title).split()
        album_words = fold(album).split()
        artist_words = fold(artist).split()
        ranked = []
        for response, item in results:
            info = self._audio_file(item, quality)
            filename = (item.get("filename") or "").replace("\\", "/")
            folded_name = f" {fold(filename)} "
            if not info or not title_words or any(f" {word} " not in folded_name for word in title_words):
                continue
            length = item.get("length")
            if seconds and length and abs(float(length) - seconds) > max(30, .35 * seconds):
                continue
            username = response.get("username")
            if not username:
                continue
            duration_score = -abs(float(length or seconds or 0) - float(seconds or length or 0))
            path_words = f" {fold(filename)} "
            album_match = bool(album_words) and all(f" {word} " in path_words for word in album_words)
            artist_match = any(f" {word} " in path_words for word in artist_words)
            peer_score = (bool(response.get("hasFreeUploadSlot")),
                          -int(response.get("queueLength") or 0), int(response.get("uploadSpeed") or 0))
            ranked.append(((album_match, artist_match, info[2], duration_score, peer_score), response, item, info))
        return sorted(ranked, key=lambda row: row[0], reverse=True)

    def album_tracks(self, artist, album, quality, limit=2, progress=None):
        """Find a small set of individual preview tracks from a matching album folder."""
        if progress:
            progress("Searching slskd for the album")
        search_id, results = self.search(f"{fold(artist)} {fold(album)}")
        groups = {}
        album_words = fold(album).split()
        artist_words = fold(artist).split()
        for response, item in results:
            info = self._audio_file(item, quality)
            filename = (item.get("filename") or "").replace("\\", "/")
            parent = str(pathlib.PurePosixPath(filename).parent)
            parent_words = f" {fold(parent)} "
            if not info or not response.get("username") or not album_words:
                continue
            if not all(f" {word} " in parent_words for word in album_words):
                continue
            key = response["username"], parent
            group = groups.setdefault(key, {"files": [], "response": response, "search_id": search_id})
            group["files"].append((item, info))
        ranked = []
        for (username, parent), group in groups.items():
            path_words = f" {fold(parent)} "
            artist_match = sum(f" {word} " in path_words for word in artist_words)
            quality_score = max((info[2] for _, info in group["files"]), default=0)
            peer = group["response"]
            peer_score = (bool(peer.get("hasFreeUploadSlot")), -int(peer.get("queueLength") or 0),
                          int(peer.get("uploadSpeed") or 0))
            ranked.append(((artist_match, len(group["files"]), quality_score, peer_score), group))
        if not ranked:
            return []
        group = max(ranked, key=lambda row: row[0])[1]
        files = sorted(group["files"], key=lambda row: (
            row[1][2], (row[0].get("filename") or "").casefold()), reverse=True
        )[:limit]
        tracks, seen = [], set()
        for item, info in files:
            name = pathlib.PurePosixPath(info[0]).stem
            name = re.sub(r"^\s*(?:\d{1,2}[ ._-]+)+", "", name).strip() or name
            key = fold(name)
            if not key or key in seen:
                continue
            seen.add(key)
            try:
                seconds = float(item.get("length") or 0) or None
            except (TypeError, ValueError):
                seconds = None
            tracks.append((name, seconds))
        return tracks

    def _enqueue(self, username, files, destination, search_id=None):
        body = {"username": username, "files": [{"filename": f["filename"], "size": int(f.get("size") or 0)} for f in files],
                "options": {"destination": destination}}
        if search_id:
            body["searchId"] = search_id
        response = self._request("POST", "/transfers/downloads/batches", json=body)
        data = response.json() if response.content else {}
        batch = data.get("batch") if isinstance(data, dict) else None
        batch_id = (batch or {}).get("id") if isinstance(batch, dict) else None
        if not batch_id:
            batch_id = data.get("id") if isinstance(data, dict) else None
        if not batch_id:
            raise RuntimeError("slskd accepted a download request but didn't return its batch ID.")
        failures = data.get("failures") or [] if isinstance(data, dict) else []
        if failures and len(failures) >= len(files):
            raise RuntimeError(f"slskd couldn't queue these files: {failures[0].get('message', 'unknown error')}")
        return batch_id, max(0, len(files) - len(failures))

    def _wait_for_file(self, batch_id, destination, filename, timeout=300, progress=None):
        if not self.downloads_path or not self.downloads_path.is_dir():
            raise RuntimeError("Mount slskd's downloads folder into Crate and set its path under Settings → slskd.")
        dest_root = (self.downloads_path / pathlib.PurePosixPath(destination)).resolve()
        root = self.downloads_path.resolve()
        if dest_root != root and root not in dest_root.parents:
            raise RuntimeError("The slskd preview destination is outside its configured downloads folder.")
        deadline = time.monotonic() + timeout
        started = time.monotonic()
        last_report = -10
        basename = pathlib.PurePosixPath(filename).name.casefold()
        while time.monotonic() < deadline:
            elapsed = int(time.monotonic() - started)
            if progress and elapsed - last_report >= 10:
                progress(f"Waiting for slskd transfer ({elapsed}s)")
                last_report = elapsed
            try:
                state = self._request("GET", f"/transfers/downloads/batches/{batch_id}").json()
            except httpx.HTTPStatusError:
                state = {}
            transfers = state.get("transfers") or []
            if transfers:
                states = [str(t.get("state") or "").casefold() for t in transfers]
                if any(any(term in s for term in ("errored", "failed", "cancelled")) for s in states):
                    raise RuntimeError("slskd couldn't complete the preview track download.")
            if dest_root.exists():
                matches = [p for p in dest_root.rglob("*") if p.is_file() and p.name.casefold() == basename]
                if matches:
                    return max(matches, key=lambda p: p.stat().st_mtime)
            if transfers and all(any(term in s for term in ("succeeded", "complete")) for s in states):
                # Some slskd versions finish the transfer record just before the file becomes visible.
                time.sleep(.5)
            else:
                time.sleep(1)
        raise TimeoutError("Timed out waiting for slskd to download the preview track.")

    def _cancel_batch(self, batch_id):
        try:
            transfers = self._request("GET", f"/transfers/downloads/batches/{batch_id}").json().get("transfers") or []
            for transfer in transfers:
                username, transfer_id = transfer.get("username"), transfer.get("id")
                if username and transfer_id:
                    self._request("DELETE", f"/transfers/downloads/{quote(username, safe='')}/{quote(str(transfer_id), safe='')}",
                                  params={"remove": "true"})
        except (httpx.HTTPError, RuntimeError, ValueError):
            pass

    def download_preview(self, artist, album, title, seconds, folder, number, quality, run_name, progress=None):
        queries = list(dict.fromkeys((
            f"{fold(artist)} {fold(album)}", f"{fold(artist)} {fold(title)}",
            f"{fold(album)} {fold(title)}", fold(title),
        )))
        seen, last_error = set(), None
        for query in queries:
            if progress:
                progress(f"Searching slskd for {query}")
            try:
                search_id, results = self.search(query)
            except (httpx.HTTPError, RuntimeError) as exc:
                last_error = str(exc)
                continue
            candidates = self._track_candidates(results, artist, album, title, seconds, quality)
            for _, response, item, info in candidates[:3]:
                identity = response.get("username"), info[0].casefold()
                if identity in seen:
                    continue
                seen.add(identity)
                destination = safe_relative(f"Crate Previews/{safe_part(run_name)}/{number:02d}-{uuid.uuid4().hex[:8]}")
                batch_id = None
                try:
                    if progress:
                        progress("Queueing a matching track")
                    batch_id, count = self._enqueue(response["username"], [item], destination, search_id)
                    if not count:
                        raise RuntimeError("slskd didn't queue the preview track.")
                    source = self._wait_for_file(batch_id, destination, info[0], progress=progress)
                    target = folder / f"{number:02d}.{info[1]}"
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if progress:
                        progress("Moving preview into Crate")
                    shutil.move(str(source), str(target))
                    return target.name
                except (httpx.HTTPError, RuntimeError, TimeoutError, OSError) as exc:
                    last_error = str(exc)
                    if batch_id:
                        self._cancel_batch(batch_id)
        if last_error:
            raise RuntimeError(last_error)
        raise RuntimeError(f"slskd found no matching {quality.replace('_', ' ')} file for {artist} — {title}.")

    def queue_album(self, artist, album, quality, destination_root):
        search_id, results = self.search(f"{artist} {album}", timeout_ms=20000)
        groups = {}
        for response, item in results:
            info = self._audio_file(item, quality)
            filename = (item.get("filename") or "").replace("\\", "/")
            if not info or not response.get("username"):
                continue
            parent = str(pathlib.PurePosixPath(filename).parent)
            key = (response["username"], parent)
            group = groups.setdefault(key, {"files": [], "score": 0, "response": response})
            group["files"].append((item, info))
            group["score"] += info[2]
        artist_words = fold(artist).split()
        album_words = fold(album).split()
        ranked = []
        for (username, parent), group in groups.items():
            folder = f" {fold(parent)} "
            album_match = bool(album_words) and all(f" {w} " in folder for w in album_words)
            artist_match = bool(artist_words) and all(f" {w} " in folder for w in artist_words)
            if not album_match:
                continue
            ranked.append(((artist_match, len(group["files"]), group["score"],
                            bool(group["response"].get("hasFreeUploadSlot")),
                            -int(group["response"].get("queueLength") or 0)), username, parent, group))
        if not ranked:
            raise RuntimeError(f"slskd found no matching album folder for {artist} — {album}.")
        _, username, parent, group = max(ranked, key=lambda row: row[0])
        files = [item for item, _ in group["files"]]
        destination = safe_relative(f"{destination_root}/{safe_part(artist)} - {safe_part(album)}")
        batch_id, count = self._enqueue(username, files, destination, search_id)
        return batch_id, count, destination
