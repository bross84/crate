"""Small slskd REST client for Crate preview tracks."""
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
PREVIEW_QUEUE_TIMEOUT = 20
PREVIEW_STALL_TIMEOUT = 25
PREVIEW_TRACK_TIMEOUT = 90
PREVIEW_MAX_PEERS = 4
SEARCH_RESULT_TIMEOUT = 60
FAILED_TRANSFER_STATES = {"rejected", "errored", "failed", "cancelled", "canceled", "aborted", "timedout"}
ALTERNATE_TRACK = re.compile(r"(?:[\[(]|[-–—])\s*(?:live|demo|remix|rehearsal|alternate take)\b|\s(?:demo|live version|alternate take)$", re.I)


def fold(text):
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def title_key(title):
    return fold(title.replace("'", "").replace("’", ""))


def track_title(filename, artist):
    name = pathlib.PurePosixPath(filename.replace("\\", "/")).stem
    name = re.sub(r"^\s*(?:\d{1,2}[ ._-]+)+", "", name).strip() or name
    return re.sub(rf"^{re.escape(artist)}\s*[-_]\s*", "", name, flags=re.I).strip() or name


def album_folder_score(parent, album):
    """Prefer an actual album directory over a larger collection containing its name."""
    words = fold(album).split()
    if not words:
        return 0
    folders = [fold(part) for part in pathlib.PurePosixPath(parent).parts]
    if fold(album) in folders:
        return 2
    return int(any(all(word in folder.split() for word in words) for folder in folders))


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
        self.pending_searches = {}
        self.owned_searches = set()
        self.preview_destinations = set()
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
        for search_id in tuple(self.owned_searches):
            try:
                self._request("DELETE", f"/searches/{search_id}", timeout=5)
                self.owned_searches.discard(search_id)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    self.owned_searches.discard(search_id)
            except (httpx.HTTPError, RuntimeError):
                pass
        for destination in self.preview_destinations:
            self._clean_preview_destination(destination)
        self.http.close()

    @staticmethod
    def _files(responses):
        for response in responses or []:
            if not isinstance(response, dict):
                continue
            for item in response.get("files") or []:
                if isinstance(item, dict):
                    yield response, item

    def search(self, query, timeout_ms=15000, deadline=None, progress=None):
        def request(method, path, **kwargs):
            remaining = deadline - time.monotonic() if deadline is not None else 30
            if remaining <= 0:
                raise TimeoutError("Reached the time limit for this preview track.")
            return self._request(method, path, timeout=min(30, remaining), **kwargs)

        cache_key = fold(query)
        cached = self.search_cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < 900:
            return cached[1], cached[2]
        search_id = self.pending_searches.get(cache_key)
        if not search_id:
            delay = 5 - (time.monotonic() - self.last_search)
            if delay > 0:
                if deadline is not None and time.monotonic() + delay >= deadline:
                    raise TimeoutError("Reached the time limit for this preview track.")
                time.sleep(delay)
            response = request("POST", "/searches", json={
                "searchText": query, "fileLimit": 10000, "filterResponses": True,
                "responseLimit": 500, "searchTimeout": timeout_ms,
            })
            self.last_search = time.monotonic()
            search_id = response.json().get("id")
            if not search_id:
                raise RuntimeError("slskd started a search but didn't return its ID.")
            self.pending_searches[cache_key] = search_id
            self.owned_searches.add(search_id)
        started = time.monotonic()
        search_deadline = started + max(SEARCH_RESULT_TIMEOUT, timeout_ms / 1000 + 8)
        if deadline is not None:
            search_deadline = min(search_deadline, deadline)
        file_count = 0
        last_report = started - 5
        while time.monotonic() < search_deadline:
            # slskd can count files while a search is running but only expose the responses
            # when it finishes processing them. Poll the search status before reading files.
            try:
                state = request("GET", f"/searches/{search_id}").json()
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    self.pending_searches.pop(cache_key, None)
                raise
            file_count = state.get("fileCount") or 0
            if state.get("isComplete") or "complete" in str(state.get("state", "")).casefold():
                response = request("GET", f"/searches/{search_id}/responses")
                result = list(self._files(response.json()))
                self.pending_searches.pop(cache_key, None)
                self.search_cache[cache_key] = (time.monotonic(), search_id, result)
                return search_id, result
            now = time.monotonic()
            if progress and now - last_report >= 5:
                progress(f"Searching slskd for {query} ({file_count} files, {int(now - started)}s)")
                last_report = now
            time.sleep(min(1, max(0, search_deadline - now)))
        raise TimeoutError(f"slskd was still collecting search results for {query} ({file_count} files reported).")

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
        wanted_title = title_key(title)
        artist_words = fold(artist).split()
        ranked = []
        for response, item in results:
            info = self._audio_file(item, quality)
            filename = (item.get("filename") or "").replace("\\", "/")
            name = track_title(filename, artist)
            candidate_title = title_key(name)
            if not info or not wanted_title or f" {wanted_title} " not in f" {candidate_title} ":
                continue
            if ALTERNATE_TRACK.search(name) and not ALTERNATE_TRACK.search(title):
                continue
            length = item.get("length")
            if seconds and length and abs(float(length) - seconds) > max(30, .35 * seconds):
                continue
            username = response.get("username")
            if not username:
                continue
            duration_score = -abs(float(length or seconds or 0) - float(seconds or length or 0))
            path_words = f" {fold(filename)} "
            album_match = album_folder_score(str(pathlib.PurePosixPath(filename).parent), album)
            artist_match = any(f" {word} " in path_words for word in artist_words)
            if not (album_match or artist_match):
                continue
            free_slot = bool(response.get("hasFreeUploadSlot"))
            queue_length = int(response.get("queueLength") or 0)
            upload_speed = int(response.get("uploadSpeed") or 0)
            ranked.append(((album_match, candidate_title == wanted_title, artist_match, free_slot, -queue_length,
                            info[2], duration_score, upload_speed),
                           response, item, info))
        return sorted(ranked, key=lambda row: row[0], reverse=True)

    def album_tracks(self, artist, album, quality, limit=2, progress=None):
        """Find the tracklist of a matching album folder in track order."""
        if progress:
            progress("Searching slskd for the album")
        _, results = self.search(f"{fold(artist)} {fold(album)}", progress=progress)
        groups = {}
        artist_words = fold(artist).split()
        for response, item in results:
            info = self._audio_file(item, quality)
            filename = (item.get("filename") or "").replace("\\", "/")
            parent = str(pathlib.PurePosixPath(filename).parent)
            album_match = album_folder_score(parent, album)
            if not info or not response.get("username") or not album_match:
                continue
            key = response["username"], parent
            group = groups.setdefault(key, {"files": {}, "response": response, "album_match": album_match})
            name = track_title(info[0], artist)
            title = title_key(name)
            if not title:
                continue
            previous = group["files"].get(title)
            if previous is None or info[2] > previous[1][2]:
                group["files"][title] = (item, info)
        ranked = []
        for (username, parent), group in groups.items():
            path_words = f" {fold(parent)} "
            artist_match = sum(f" {word} " in path_words for word in artist_words)
            quality_score = max((info[2] for _, info in group["files"].values()), default=0)
            peer = group["response"]
            peer_score = (bool(peer.get("hasFreeUploadSlot")), -int(peer.get("queueLength") or 0),
                          int(peer.get("uploadSpeed") or 0))
            ranked.append(((artist_match, group["album_match"], len(group["files"]), peer_score, quality_score), group))
        if not ranked:
            return []
        group = max(ranked, key=lambda row: row[0])[1]
        files = sorted(group["files"].values(), key=lambda row: row[1][0].casefold())[:limit]
        tracks = []
        for item, info in files:
            name = track_title(info[0], artist)
            try:
                seconds = float(item.get("length") or 0) or None
            except (TypeError, ValueError):
                seconds = None
            tracks.append((name, seconds))
        return tracks

    def _enqueue(self, username, files, destination, search_id=None, timeout=30):
        body = {"username": username, "files": [{"filename": f["filename"], "size": int(f.get("size") or 0)} for f in files],
                "options": {"destination": destination}}
        if search_id:
            body["searchId"] = search_id
        response = self._request("POST", "/transfers/downloads/batches", json=body, timeout=timeout)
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

    def _wait_for_file(self, batch_id, destination, filename, timeout=PREVIEW_TRACK_TIMEOUT, progress=None):
        if not self.downloads_path or not self.downloads_path.is_dir():
            raise RuntimeError("Mount slskd's downloads folder into Crate and set its path under Settings → slskd.")
        dest_root = (self.downloads_path / pathlib.PurePosixPath(destination)).resolve()
        root = self.downloads_path.resolve()
        if dest_root != root and root not in dest_root.parents:
            raise RuntimeError("The slskd preview destination is outside its configured downloads folder.")
        started = time.monotonic()
        deadline = started + timeout
        last_activity = started
        last_report = started - 5
        last_bytes = 0
        basename = pathlib.PurePosixPath(filename).name.casefold()
        while time.monotonic() < deadline:
            now = time.monotonic()
            try:
                state = self._request("GET", f"/transfers/downloads/batches/{batch_id}",
                                      timeout=min(5, max(.1, deadline - now))).json()
            except httpx.HTTPError:
                state = {}
            transfers = state.get("transfers") or []
            transfer = max(transfers, key=lambda t: t.get("requestedAt") or "", default={})
            flags = {part.strip().casefold() for part in str(transfer.get("state") or "").split(",")}
            received = int(transfer.get("bytesTransferred") or 0)
            size = int(transfer.get("size") or 0)
            if dest_root.exists():
                matches = [p for p in dest_root.rglob("*") if p.is_file() and p.name.casefold() == basename
                           and (not size or p.stat().st_size == size)]
                if matches:
                    return max(matches, key=lambda p: p.stat().st_mtime)
            if flags & FAILED_TRANSFER_STATES or (
                "completed" in flags and "succeeded" not in flags and (not size or received < size)
            ):
                raise RuntimeError(transfer.get("exception") or f"slskd transfer {transfer.get('state')}.")
            now = time.monotonic()
            if received > last_bytes:
                last_bytes = received
                last_activity = now
            idle = now - last_activity
            if "succeeded" in flags:
                stage = "Waiting for completed slskd file"
                if idle >= PREVIEW_STALL_TIMEOUT:
                    raise TimeoutError("slskd finished the transfer but the downloaded file is missing.")
            elif "queued" in flags or not received:
                stage = "Queued with peer" if "queued" in flags else "Waiting for peer to start"
                if idle >= PREVIEW_QUEUE_TIMEOUT:
                    raise TimeoutError(f"{stage} for {PREVIEW_QUEUE_TIMEOUT}s.")
            else:
                stage = f"Downloading from slskd ({received / 1048576:.1f}/{size / 1048576:.1f} MB)"
                if idle >= PREVIEW_STALL_TIMEOUT:
                    raise TimeoutError(f"slskd download stalled for {PREVIEW_STALL_TIMEOUT}s.")
            if progress and now - last_report >= 5:
                progress(f"{stage} · {int(now - started)}s")
                last_report = now
            time.sleep(min(1, max(0, deadline - now)))
        raise TimeoutError("Reached the time limit for this preview track.")

    def _cancel_batch(self, batch_id):
        try:
            transfers = self._request("GET", f"/transfers/downloads/batches/{batch_id}", timeout=5).json().get("transfers") or []
            for transfer in transfers:
                username, transfer_id = transfer.get("username"), transfer.get("id")
                if username and transfer_id:
                    self._request("DELETE", f"/transfers/downloads/{quote(username, safe='')}/{quote(str(transfer_id), safe='')}",
                                  params={"remove": "true"}, timeout=5)
        except (httpx.HTTPError, RuntimeError, ValueError):
            pass

    def _clean_preview_destination(self, destination):
        if not self.downloads_path:
            return
        root = self.downloads_path.resolve()
        path = self.downloads_path / pathlib.PurePosixPath(destination)
        if root not in path.resolve().parents or not destination.startswith("Crate Previews/"):
            return
        try:
            if path.exists():
                shutil.rmtree(path)
            # Remove empty run and preview folders without touching anyone else's files.
            for parent in (path.parent, path.parent.parent):
                try:
                    parent.rmdir()
                except OSError:
                    pass
        except OSError:
            pass

    def download_preview(self, artist, album, title, seconds, folder, number, quality, run_name, progress=None):
        queries = list(dict.fromkeys((
            f"{fold(artist)} {fold(album)}", f"{fold(artist)} {fold(title)}",
            f"{fold(album)} {fold(title)}", fold(title),
        )))
        attempted_peers, last_error = set(), None
        deadline = time.monotonic() + PREVIEW_TRACK_TIMEOUT
        for query in queries:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or len(attempted_peers) >= PREVIEW_MAX_PEERS:
                break
            if progress:
                progress(f"Searching slskd for {query}")
            try:
                search_id, results = self.search(query, timeout_ms=min(15000, max(1000, int(remaining * 1000))),
                                                 deadline=deadline, progress=progress)
            except (httpx.HTTPError, RuntimeError, TimeoutError) as exc:
                last_error = str(exc)
                continue
            candidates = self._track_candidates(results, artist, album, title, seconds, quality)
            for _, response, item, info in candidates:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or len(attempted_peers) >= PREVIEW_MAX_PEERS:
                    break
                username = response["username"]
                if username.casefold() in attempted_peers:
                    continue
                attempted_peers.add(username.casefold())
                destination = safe_relative(f"Crate Previews/{safe_part(run_name)}/{number:02d}-{uuid.uuid4().hex[:8]}")
                self.preview_destinations.add(destination)
                batch_id = None
                try:
                    if progress:
                        progress(f"Trying peer {len(attempted_peers)} of {PREVIEW_MAX_PEERS}")
                    batch_id, count = self._enqueue(username, [item], destination, search_id,
                                                    timeout=min(10, remaining))
                    if not count:
                        raise RuntimeError("slskd didn't queue the preview track.")
                    source = self._wait_for_file(batch_id, destination, info[0],
                                                 timeout=max(0, deadline - time.monotonic()),
                                                 progress=progress)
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
                    if progress:
                        progress(f"{last_error} Trying another peer")
                finally:
                    self._clean_preview_destination(destination)
        if last_error:
            raise RuntimeError(last_error)
        raise RuntimeError(f"slskd found no matching {quality.replace('_', ' ')} file for {artist} — {title}.")
