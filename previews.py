"""Preview playlists: a couple of top songs from each album in a run.

For each pick, the songs are chosen by ListenBrainz popularity (needs a ListenBrainz token on the
settings page). When ListenBrainz knows too little about an album, the
album's MusicBrainz tracklist is ranked by YouTube views instead.

Audio goes to previews/<run>/ with a playlist.json, and never touches Navidrome.
"""
import json
import math
import pathlib
import re
import shutil
import subprocess
import time
import unicodedata

import httpx
import yt_dlp

SONGS_PER_ALBUM = 2
UA = {"User-Agent": "crate-previews/0.1"}
LB = "https://api.listenbrainz.org/1"
MB = "https://musicbrainz.org/ws/2"
# Words that mark a video as something other than the album version, unless the song title has them too.
NOT_ALBUM_VERSION = re.compile(
    r"\b(live|cover|reaction|lesson|tutorial|karaoke|remix|playthrough|drum ?cam|guitar ?cam|"
    r"full album|instrumental|acoustic|slowed|sped up|nightcore|8d|rehearsal|bass cover|vocal cover|demo)\b",
    re.I,
)
FILLER_TRACK = re.compile(r"^(?:intro|outro|interlude|skit|segue|silence|untitled|hidden track)(?:\s+\d+)?$", re.I)
# Loudness: on import, rsgain measures each song (EBU R128) and ffmpeg rewrites it at
# LOUDNESS_TARGET, so every player, the iPhone lock screen included, hears the playlist evened
# out. A limiter keeps boosted songs under PEAK_CEILING. rsgain then writes standard ReplayGain 2.0
# tags (-18 LUFS reference) to the result, for any player that reads them.
LOUDNESS_TARGET = -14  # LUFS, the level Spotify and YouTube play at
PEAK_CEILING = -1.0  # dBTP
REPLAYGAIN_REFERENCE = -18  # LUFS
RSGAIN_FORMATS = {".mp3", ".m4a", ".mp4", ".opus", ".ogg", ".oga", ".flac", ".wav", ".aiff", ".wv", ".ape"}
# How each format is re-encoded. WebM becomes Ogg Opus, which rsgain can measure and tag.
ENCODE = {
    ".mp3": (".mp3", ["-c:a", "libmp3lame", "-q:a", "0", "-id3v2_version", "3"]),
    ".m4a": (".m4a", ["-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart"]),
    ".mp4": (".m4a", ["-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart"]),
    ".webm": (".opus", ["-c:a", "libopus", "-b:a", "160k"]),
    ".opus": (".opus", ["-c:a", "libopus", "-b:a", "160k"]),
    ".ogg": (".ogg", ["-c:a", "libvorbis", "-q:a", "6"]),
    ".flac": (".flac", ["-c:a", "flac"]),
    ".wav": (".wav", ["-c:a", "pcm_s16le"]),
}
ALTERNATE_TRACK = re.compile(r"(?:[\[(]|[-–—])\s*(?:live|demo|remix|rehearsal|alternate take)\b|\s(?:demo|live version|alternate take)$", re.I)


def fold(text):
    """Lowercase, strip accents and punctuation: for loose name matching."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def bare(title):
    """A title without bracketed extras like (Remastered) or [Deluxe Edition]."""
    return fold(re.sub(r"[\(\[].*?[\)\]]", " ", title or ""))


def has_words(haystack, needle):
    """True if needle appears in haystack as whole words, after folding both."""
    needle = fold(needle)
    return bool(needle) and f" {needle} " in f" {fold(haystack)} "


def preview_song(title):
    """Exclude standalone filler and alternate versions from representative previews."""
    return bool(bare(title)) and not FILLER_TRACK.fullmatch(bare(title)) and not ALTERNATE_TRACK.search(title)


def parse_picks(markdown):
    """(artist, album) for each row of the first table with Artist and Album columns."""
    def cells(line):
        return [clean(c) for c in line.strip().strip("|").split("|")]

    def clean(cell):
        cell = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", cell)  # [text](url) -> text
        return cell.replace("**", "").replace("`", "").strip()

    lines = [l for l in markdown.splitlines() if l.strip().startswith("|")]
    for i, line in enumerate(lines):
        heads = [h.lower() for h in cells(line)]
        if "artist" in heads and "album" in heads:
            ai, bi = heads.index("artist"), heads.index("album")
            rows = []
            for row in lines[i + 1:]:
                c = cells(row)
                if set("".join(c)) <= set("-: "):
                    continue  # the |---|---| divider
                if len(c) > max(ai, bi) and c[ai] and c[bi]:
                    rows.append((c[ai], c[bi]))
            return rows
    return []


class Lookup:
    """ListenBrainz and MusicBrainz lookups, keeping to MusicBrainz's one request a second."""

    def __init__(self, token):
        self.token = token
        self.http = httpx.Client(headers=UA, timeout=30, follow_redirects=True)
        self.mb_last = 0.0

    def mb(self, path, **params):
        for attempt in range(5):
            wait = 1.05 * 2**attempt - (time.monotonic() - self.mb_last)
            if wait > 0:
                time.sleep(wait)
            resp = self.http.get(f"{MB}/{path}", params={**params, "fmt": "json"})
            self.mb_last = time.monotonic()
            if resp.status_code != 503:
                resp.raise_for_status()
                return resp.json()
        resp.raise_for_status()

    def artist_mbid(self, artist):
        found = self.mb("artist", query=f'artist:"{artist}"', limit=5).get("artists", [])
        exact = [a for a in found if fold(a["name"]) == fold(artist)]
        return (exact or found or [{}])[0].get("id")

    def lb(self, path, body=None):
        """Retry a transient ListenBrainz connection failure before falling back."""
        headers = {"Authorization": f"Token {self.token}"}
        for attempt in range(2):
            try:
                if body is None:
                    response = self.http.get(f"{LB}/{path}", headers=headers, timeout=15)
                else:
                    response = self.http.post(f"{LB}/{path}", headers=headers, json=body, timeout=15)
                if response.status_code < 500 or attempt:
                    return response
            except httpx.TransportError:
                if attempt:
                    raise
            time.sleep(.75)

    def popular_songs(self, artist_mbid, album):
        """The album's songs ranked by ListenBrainz listens: [(title, seconds, art URL, recording MBID)], unknowns None."""
        if not (self.token and artist_mbid):
            return []
        resp = self.lb(f"popularity/top-recordings-for-artist/{artist_mbid}")
        if resp.status_code != 200:
            return []
        want = bare(album)
        songs, seen = [], set()
        for rec in sorted(resp.json(), key=lambda r: r.get("total_listen_count") or 0, reverse=True):
            if bare(rec.get("release_name")) != want:
                continue
            key = bare(rec.get("recording_name"))
            if key in seen or not preview_song(rec.get("recording_name") or ""):
                continue
            seen.add(key)
            length = rec.get("length")
            art = (f"https://coverartarchive.org/release/{rec['caa_release_mbid']}/{rec['caa_id']}-250.jpg"
                   if rec.get("caa_release_mbid") and rec.get("caa_id") else None)
            songs.append((rec["recording_name"], length / 1000 if length else None, art, rec.get("recording_mbid")))
        return songs

    def tracklist(self, artist_mbid, album, release_group_mbid=None):
        """The album's songs in order from MusicBrainz: [(title, seconds or None, art URL, recording MBID)]."""
        if not release_group_mbid:
            if not artist_mbid:
                return []
            groups = self.mb(
                "release-group", query=f'releasegroup:"{album}" AND arid:{artist_mbid}', limit=5
            ).get("release-groups", [])
            group = next((g for g in groups if bare(g["title"]) == bare(album)), None)
            if not group:
                return []
            release_group_mbid = group["id"]
        releases = self.mb("release", **{"release-group": release_group_mbid, "inc": "recordings", "limit": 5})
        for release in releases.get("releases", []):
            tracks = [t for medium in release.get("media", []) for t in medium.get("tracks", [])]
            if tracks:
                art = f"https://coverartarchive.org/release-group/{release_group_mbid}/front-250"
                return [(t["title"], t["length"] / 1000 if t.get("length") else None, art,
                         (t.get("recording") or {}).get("id")) for t in tracks]
        return []

    def rank_by_listens(self, tracks):
        """Return ranked tracks when ListenBrainz has counts for their recording IDs."""
        ids = list(dict.fromkeys(t[3] for t in tracks if t[3]))
        if not self.token or not ids:
            return []
        counts = {}
        for start in range(0, len(ids), 100):
            resp = self.lb("popularity/recording", {"recording_mbids": ids[start:start + 100]})
            resp.raise_for_status()
            counts.update({r["recording_mbid"]: r.get("total_listen_count") or 0 for r in resp.json()})
        if not any(counts.values()):
            return []
        return sorted(tracks, key=lambda t: counts.get(t[3], 0), reverse=True)


def search(query, count=8):
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "extract_flat": True,
                           "socket_timeout": 10, "retries": 1, "extractor_retries": 1,
                           "js_runtimes": {"node": {}}}) as ydl:
        return ydl.extract_info(f"ytsearch{count}:{query}", download=False).get("entries") or []


def candidates(artist, title, seconds):
    """Search results that look like the album version of a song, most likely first."""
    scored = []
    for e in search(f"{artist} {title}"):
        name, dur = e.get("title") or "", e.get("duration")
        if not dur or not has_words(name, title):
            continue
        if NOT_ALBUM_VERSION.search(name) and not NOT_ALBUM_VERSION.search(title):
            continue
        # Lengths from ListenBrainz/MusicBrainz are sometimes for another version of the song, so
        # only a length that's way off rules a video out. A close length is a tie-breaker below.
        if seconds:
            if abs(dur - seconds) > max(30, 0.35 * seconds):
                continue
        elif not 30 <= dur <= 1500:
            continue
        channel = e.get("channel") or e.get("uploader") or ""
        topic = fold(channel).endswith(" topic")  # YouTube's auto-generated album uploads
        score = (
            # Where it's from: the official album upload beats the artist's channel, which beats
            # anyone else (labels, fans) whose video title names the artist.
            3 if topic and has_words(channel, artist) else 2 if has_words(channel, artist)
            else 1 if topic or has_words(name, artist) else 0,
            not seconds or abs(dur - seconds) <= max(15, 0.12 * seconds),  # about the right length
            e.get("view_count") or 0,  # then the most watched, usually the best-sounding copy
        )
        scored.append((score, e))
    return [e for _, e in sorted(scored, key=lambda x: x[0], reverse=True)]


def rank_by_views(artist, album, tracks):
    """Order an album's tracks by YouTube views, from one search for the album."""
    views = {}
    for e in search(f"{artist} {album}", count=25):
        name = e.get("title") or ""
        if NOT_ALBUM_VERSION.search(name):
            continue
        for title, seconds, *_ in tracks:
            duration = e.get("duration")
            if duration and seconds and abs(duration - seconds) > max(30, .35 * seconds):
                continue
            if bare(title) and has_words(name, bare(title)):
                views[title] = max(views.get(title, 0), e.get("view_count") or 0)
    ranked = sorted((t for t in tracks if t[0] in views), key=lambda t: views[t[0]], reverse=True)
    return ranked + [t for t in tracks if t[0] not in views]


def rsgain(path, tag=False):
    """rsgain's track measurement: {"lufs", "gain_db", "peak"} (gain to -18 LUFS, true peak), or None."""
    path = pathlib.Path(path)
    binary = shutil.which("rsgain")
    if not binary or path.suffix.lower() not in RSGAIN_FORMATS:
        return None
    try:
        result = subprocess.run(
            [binary, "custom", f"--tagmode={'i' if tag else 's'}", f"--loudness={REPLAYGAIN_REFERENCE}",
             "--true-peak", "--clip-mode=p", "--output", "--quiet", str(path)],
            capture_output=True, text=True, timeout=300,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in result.stdout.splitlines():
        cols = line.split("\t")
        if len(cols) >= 4 and cols[0] == path.name:
            try:
                return {"lufs": float(cols[1]), "gain_db": float(cols[2]), "peak": float(cols[3])}
            except ValueError:
                return None
    return None


def even_out(path):
    """Rewrite a song at LOUDNESS_TARGET. Returns (file name, details for playlist.json).

    The name changes only when WebM becomes Opus. Without ffmpeg or rsgain, or for a format
    neither handles, the song is left as it is and the details are empty.
    """
    path = pathlib.Path(path)
    ffmpeg = shutil.which("ffmpeg")
    suffix, codec = ENCODE.get(path.suffix.lower(), (path.suffix, None))
    if path.suffix.lower() == ".webm" and ffmpeg:  # rsgain can't read WebM: measure the Opus copy
        opus = path.with_suffix(".opus")
        if subprocess.run([ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i", str(path), "-map", "0:a:0",
                           "-map_metadata", "0", "-c:a", "copy", str(opus)], capture_output=True, timeout=300).returncode:
            opus.unlink(missing_ok=True)
            return path.name, {}
        path.unlink()
        path, suffix, codec = opus, *ENCODE[".opus"]
    level = rsgain(path)
    if not level:
        return path.name, {}
    gain = LOUDNESS_TARGET - level["lufs"]
    if abs(gain) >= 0.5:
        if not (ffmpeg and codec):
            rsgain(path, tag=True)
            return path.name, {}
        filters = [f"volume={gain:.2f}dB"]
        if 20 * math.log10(max(level["peak"], 1e-6)) + gain > PEAK_CEILING:
            # alimiter works on sample peaks: aim half a dB lower to keep true peaks under the ceiling.
            filters.append(f"alimiter=limit={10 ** ((PEAK_CEILING - 0.5) / 20):.4f}:level=0:attack=5:release=50")
        tmp = path.with_name(f"{path.stem}.even{suffix}")
        try:
            done = subprocess.run(
                [ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i", str(path), "-map", "0:a:0",
                 "-map_metadata", "0", "-af", ",".join(filters), *codec, str(tmp)],
                capture_output=True, timeout=600,
            ).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            done = False
        if not done:
            tmp.unlink(missing_ok=True)
            rsgain(path, tag=True)
            return path.name, {}
        final = path.with_suffix(suffix)
        tmp.replace(final)
        if final != path:
            path.unlink(missing_ok=True)
        path = final
    level = rsgain(path, tag=True) or level
    return path.name, {"loudness": "even", "lufs": round(level["lufs"], 2), "peak": round(level["peak"], 6)}


def normalize(folder):
    """Even out every song in folder/playlist.json that isn't yet. How many were done."""
    manifest = folder / "playlist.json"
    try:
        playlist = json.loads(manifest.read_text())
    except (OSError, ValueError):
        return 0
    if not isinstance(playlist, dict) or playlist.get("state") == "building":
        return 0
    done = 0
    for track in playlist.get("tracks", []):
        file = folder / pathlib.Path(track.get("file", "")).name
        if track.get("loudness") == "even" or not file.is_file():
            continue
        name, details = even_out(file)
        if not details:
            continue
        track.pop("gain_db", None)
        track.update(file=name, **details)
        done += 1
        tmp = manifest.with_suffix(".tmp")  # save as it goes, so a restart doesn't redo songs
        tmp.write_text(json.dumps(playlist, indent=1))
        tmp.replace(manifest)
    return done


def download(video_id, dest_stem):
    opts = {
        "quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True,
        # AAC first: rsgain can't read WebM, so WebM has to be converted to Opus before measuring.
        "retries": 3, "format": "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio",
        "outtmpl": f"{dest_stem}.%(ext)s",
        "js_runtimes": {"node": {}},
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=True)
    return pathlib.Path(info["requested_downloads"][0]["filepath"]).name


def build(picks_md, folder, token, songs_per_album=SONGS_PER_ALBUM, skip=(), progress=lambda done, total, detail=None: None,
          slskd_client=None, slskd_quality="lossy_320", resume=None, pick_metadata=()):
    """Download previews for a run into folder and write folder/playlist.json as it goes.

    skip holds "artist|album" keys (lowercased, as in marks.json) of albums to leave out.
    """
    folder.mkdir(parents=True, exist_ok=True)
    picks, skipped = [], []
    for artist, album in parse_picks(picks_md):
        (skipped if f"{artist}|{album}".lower() in skip else picks).append((artist, album))
    previous = resume or {}
    saved_tracks = [t for t in previous.get("tracks", [])
                    if (folder / pathlib.Path(t["file"]).name).is_file()]
    playlist = {"state": "building", "albums": len(picks), "tracks": saved_tracks,
                "missing": previous.get("missing", []),
                "skipped": [{"artist": a, "album": b} for a, b in skipped]}
    manifest = folder / "playlist.json"
    number = max((int(path.stem) for path in folder.iterdir()
                  if path.is_file() and path.stem.isdecimal()), default=0) + 1

    def save():
        tmp = manifest.with_suffix(".tmp")
        tmp.write_text(json.dumps(playlist, indent=1))
        tmp.replace(manifest)

    save()
    lookup = Lookup(token)
    metadata = {(fold(p.get("artist")), bare(p.get("album"))): p for p in pick_metadata}
    for n, (artist, album) in enumerate(picks):
        existing = [t for t in playlist["tracks"] if (t["artist"], t["album"]) == (artist, album)]
        if len(existing) >= songs_per_album or any(
            (entry["artist"], entry["album"]) == (artist, album) for entry in playlist["missing"]
        ):
            continue
        progress(n, len(picks), {"artist": artist, "album": album, "stage": "Looking up tracks"})
        last_error = None
        songs = []
        try:
            pick = metadata.get((fold(artist), bare(album)), {})
            mbid = pick.get("artist_mbid")
            try:
                mbid = mbid or lookup.artist_mbid(artist)
                songs = [(*song, "listenbrainz") for song in lookup.popular_songs(mbid, album)]
            except Exception as exc:
                last_error = str(exc)
            if len(songs) < songs_per_album:
                try:
                    tracks = [t for t in lookup.tracklist(mbid, album, pick.get("rg_mbid")) if preview_song(t[0])]
                    try:
                        ranked = lookup.rank_by_listens(tracks)
                    except (httpx.HTTPError, ValueError):
                        ranked = []
                    if ranked:
                        tracks = ranked
                    elif tracks:
                        try:
                            tracks = rank_by_views(artist, album, tracks)
                        except Exception:
                            pass
                    have = {bare(t) for t, *_ in songs}
                    songs += [(*song, "listenbrainz" if ranked else "tracklist") for song in tracks if bare(song[0]) not in have]
                except Exception as exc:
                    last_error = str(exc)
            if slskd_client and len(songs) < songs_per_album * 2:
                try:
                    supplement = slskd_client.album_tracks(
                        artist, album, slskd_quality, limit=None,
                        progress=lambda stage: progress(n, len(picks), {
                            "artist": artist, "album": album, "stage": stage,
                        }),
                    )
                    have = {bare(t) for t, *_ in songs}
                    tracks = [(title, seconds, None, None) for title, seconds in supplement
                              if preview_song(title) and bare(title) not in have]
                    if not songs and not tracks:
                        last_error = "slskd returned no matching preview tracks for the configured quality preset."
                    # Avoid very short snippets when the album has more substantial tracks.
                    tracks.sort(key=lambda t: bool(t[1] and t[1] < 20))
                    if tracks and len(songs) < songs_per_album:
                        try:
                            progress(n, len(picks), {"artist": artist, "album": album, "stage": "Ranking album tracks"})
                            tracks = rank_by_views(artist, album, tracks)
                        except Exception:
                            pass
                    songs += [(*song, "slskd-album") for song in tracks]
                except Exception as exc:
                    if not songs:
                        last_error = str(exc)
            got = len(existing)
            existing_titles = {bare(t["title"]) for t in existing}
            songs = [song for song in songs if bare(song[0]) not in existing_titles]
            if slskd_client:
                songs = songs[:songs_per_album * 2]
            for title, seconds, art, recording_mbid, source in songs:
                if got == songs_per_album:
                    break
                file = video = None
                selection_source = source
                if slskd_client:
                    try:
                        def report_stage(stage):
                            progress(n, len(picks), {"artist": artist, "album": album,
                                                    "track": title, "stage": stage})

                        file = slskd_client.download_preview(artist, album, title, seconds, folder, number,
                                                              slskd_quality, folder.name,
                                                              progress=report_stage)
                        video = {"id": None, "duration": seconds}
                        source = "slskd"
                    except Exception as exc:
                        last_error = str(exc)
                else:
                    for video in candidates(artist, title, seconds)[:3]:
                        try:  # YouTube sometimes refuses one video (403); try the next match
                            file = download(video["id"], folder / f"{number:02d}")
                            break
                        except yt_dlp.utils.DownloadError as exc:
                            last_error = str(exc)
                if not file:
                    continue
                progress(n, len(picks), {"artist": artist, "album": album, "track": title,
                                         "stage": "Evening out loudness"})
                try:
                    file, level = even_out(folder / file)
                except Exception:  # an odd file plays as downloaded rather than losing the song
                    level = {}
                playlist["tracks"].append({
                    "artist": artist, "album": album, "title": title, "file": file,
                    "video_id": video.get("id") if video else None, "picked_by": source,
                    "selection_source": selection_source, "recording_mbid": recording_mbid,
                    "seconds": round(seconds or (video or {}).get("duration") or 0),
                    "art": art or (f"https://i.ytimg.com/vi/{video['id']}/hqdefault.jpg" if video and video.get("id") else None),
                    **level,
                })
                got += 1
                number += 1
                save()
            if not got:
                playlist["missing"].append({"artist": artist, "album": album,
                                            "reason": last_error or ("No matching songs found on slskd." if slskd_client
                                                                     else "No matching songs found on YouTube.")})
        except Exception as exc:  # one album failing shouldn't stop the rest
            playlist["missing"].append({"artist": artist, "album": album, "reason": str(exc)[:300]})
        save()
    playlist["state"] = "done"
    save()
    progress(len(picks), len(picks))
    return playlist
