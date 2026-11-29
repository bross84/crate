"""Crate's candidate engine: finds albums to suggest, without an AI model.

1. Seeds: a rotating sample of artists from your ListenBrainz or Koito stats (recent and all
   time, including the long tail) and from picks you marked ♥, Got or Want. Seeds used in
   the last couple of runs sit out, so each run starts somewhere new.
2. Neighbours: ListenBrainz similar artists for each seed, plus a second hop from a few
   lesser-known neighbours, which is where most deep cuts come from.
3. Filters: drops artists you already listen to, own or were suggested recently, albums in
   your Navidrome library, and every album suggested before.
4. Slots: close matches, deep cuts (small artists, or overlooked albums by artists you play a
   lot) and wildcards (a weighted-random draw from further down the list).

Engine.build_shortlist() returns more candidates than a run needs. A model can choose from them
(model_prompt() and parse_choices()), and choose() makes the final list either way.

For a dry run, use Dry run on the settings page. From a checkout with settings.json next to this
file, `uv run --with httpx discover.py` also prints a shortlist without saving anything.
"""
import concurrent.futures
import hashlib
import json
import pathlib
import random
import re
import secrets
import threading
import time
import unicodedata
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime

import httpx

LB = "https://api.listenbrainz.org/1"
LABS = "https://labs.api.listenbrainz.org"
MB = "https://musicbrainz.org/ws/2"
# ListenBrainz's session-based similarity model, the one listenbrainz.org uses for artist pages.
SIMILARITY_ALGORITHM = "session_based_days_7500_session_300_contribution_5_threshold_10_limit_100_filter_True_skip_30"
UA = {"User-Agent": "crate/0.2 (self-hosted music discovery)"}

PICKS_PER_RUN = {"close": 5, "deep": 3, "wildcard": 2}  # "deep" covers small artists and overlooked albums
SHORTLIST = {"close": 12, "deep": 10, "wildcard": 8}    # what a model gets to choose from
SEEDS = {"recent": 3, "liked": 3, "history": 3, "long_tail": 2}
SEED_FACTOR = {"recent": 1.2, "liked": 1.3, "history": 1.0, "long_tail": 1.0}
SEED_REST_RUNS = 2       # a seed sits out this many runs after it's used
SEED_RESERVES = 2        # extra seeds per group, standing in for ones ListenBrainz has no neighbours for
BRIDGES = 4              # lesser-known neighbours whose own neighbours are added (the second hop)
HOP2_FACTOR = 0.5        # second-hop artists count for less than direct neighbours
MAX_PER_SEED = 3         # shortlist entries that may trace back to the same seed
LESSER_ALBUMS = 4        # overlooked albums by artists you play, among the deep cuts
DEEP_USERS_CAP = 8000    # never call an artist with more ListenBrainz listeners than this a deep cut
WORKERS = 4

LABELS = {"close": "", "deep": "Deep cut.", "lesser": "Overlooked album.", "wildcard": "Wildcard."}
NOT_STUDIO = re.compile(
    r"\b(live|best of|greatest hits|anthology|collection|demos?|rarities|b-sides|box set|"
    r"the essential|singles|unplugged|sessions|early years|chronicles)\b"
    r"|\b(19|20)\d\d\s*[-–]\s*(19|20)\d\d\b", re.I)  # a year range in the title: a compilation


def fold(text):
    """Lowercase, strip accents and punctuation: for loose name matching."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def bare(title):
    """A title without bracketed extras like (Remastered) or [Deluxe Edition]."""
    return fold(re.sub(r"[\(\[].*?[\)\]]", " ", title or ""))


def album_key(artist, album):
    return fold(artist), bare(album)


def sample(rng, items, weights, k):
    """Up to k items, drawn without replacement with the given weights."""
    items, weights = list(items), [max(w, 1e-9) for w in weights]
    out = []
    while items and len(out) < k:
        i = rng.choices(range(len(items)), weights)[0]
        out.append(items.pop(i))
        weights.pop(i)
    return out


@dataclass
class Seed:
    mbid: str
    name: str
    bucket: str
    factor: float
    reserve: bool = False


@dataclass
class Candidate:
    mbid: str
    name: str
    affinity: float = 0.0
    seeds: dict = field(default_factory=dict)  # seed name -> how strongly it points here
    depth: int = 1
    via: str = ""                              # the neighbour a second-hop artist was found through
    users: int | None = None                   # ListenBrainz listeners

    @property
    def primary(self):
        return max(self.seeds, key=self.seeds.get) if self.seeds else ""

    def top_seeds(self, n=2):
        return sorted(self.seeds, key=self.seeds.get, reverse=True)[:n]


@dataclass
class Shortlist:
    picks: list                 # dicts, see Engine.pick()
    seeds: list                 # Seed
    notes: list = field(default_factory=list)


class Engine:
    def __init__(self, history, lb_token="", navidrome=None, cache_path=None, log=print, rng=None):
        """history: where your listening comes from, either {"source": "listenbrainz", "user": ...}
        or {"source": "koito", "url": ..., "token": ...}. Similar artists and popularity always
        come from ListenBrainz; lb_token (optional, any account) lets Crate rank artists' albums."""
        self.history = history
        if history.get("source") == "koito":
            if not (history.get("url") and history.get("token")):
                raise RuntimeError("Add your Koito address and API key on the settings page first.")
        elif not history.get("user"):
            raise RuntimeError("Add your ListenBrainz username on the settings page first.")
        self.token = lb_token
        self.navidrome = navidrome or {}
        self.cache_path = pathlib.Path(cache_path) if cache_path else None
        self.log = log
        self.rng = rng or random.Random()
        self.http = httpx.Client(headers=UA, timeout=30, follow_redirects=True)
        self.mb_lock = threading.Lock()
        self.mb_last = 0.0
        self.cache = self._read_cache()

    # --- HTTP ---

    def lb(self, url, params=None, body=None):
        headers = {"Authorization": f"Token {self.token}"} if self.token else {}
        for attempt in range(4):
            if body is None:
                r = self.http.get(url, params=params, headers=headers)
            else:
                r = self.http.post(url, json=body, headers=headers)
            if r.status_code == 204:
                return None  # stats not calculated yet
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(float(r.headers.get("X-RateLimit-Reset-In") or 2 ** attempt))
                continue
            r.raise_for_status()
            return r.json()
        r.raise_for_status()

    def mb(self, path, params):
        """MusicBrainz allows about one request a second and answers 503 when busy."""
        with self.mb_lock:
            for attempt in range(4):
                wait = 1.05 * 2 ** attempt - (time.monotonic() - self.mb_last)
                if wait > 0:
                    time.sleep(wait)
                self.mb_last = time.monotonic()
                r = self.http.get(f"{MB}/{path}", params={**params, "fmt": "json"})
                if r.status_code != 503:
                    r.raise_for_status()
                    return r.json()
            r.raise_for_status()

    def parallel(self, fn, items):
        """fn(item) for each item, a few at a time; a failed call gives None."""
        def safe(item):
            try:
                return fn(item)
            except Exception as exc:
                self.log(f"  {fn.__name__}({item}) failed: {exc}")
                return None
        with concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:
            return list(pool.map(safe, items))

    # --- Data sources ---

    def top_artists(self, scope):
        """Your top artists, most played first: [{"artist_name", "artist_mbid" (may be None),
        "listen_count"}]. scope is "all_time" (up to 1,000) or "recent" (this month and quarter)."""
        if self.history.get("source") == "koito":
            periods = ["all_time"] if scope == "all_time" else ["month", "week"]
            out = []
            for period in periods:
                out += self.koito("/apis/web/v1/top/artists", {"period": period}, pages=2 if scope == "all_time" else 1,
                                  convert=lambda r: {"artist_name": r["item"].get("name", ""),
                                                     "artist_mbid": r["item"].get("musicbrainz_id"),
                                                     "listen_count": r["item"].get("listen_count", 0)})
            return out
        user = urllib.parse.quote(self.history["user"])
        ranges = [("all_time", 1000)] if scope == "all_time" else [("quarter", 100), ("this_month", 100)]
        out = []
        for range_, count in ranges:
            data = self.lb(f"{LB}/stats/user/{user}/artists", {"range": range_, "count": count})
            out += ((data or {}).get("payload") or {}).get("artists", [])
        return out

    def heard_albums(self):
        """Albums you've played, as release-group MBIDs and (artist, album) keys."""
        if self.history.get("source") == "koito":
            rows = self.koito("/apis/web/v1/top/albums", {"period": "all_time"}, pages=4,
                              convert=lambda r: r["item"])
            return {album_key(a, r.get("title")) for r in rows for a in [x.get("name") for x in r.get("artists") or []]}
        data = self.lb(f"{LB}/stats/user/{urllib.parse.quote(self.history['user'])}/release-groups",
                       {"range": "all_time", "count": 1000})
        rows = ((data or {}).get("payload") or {}).get("release_groups", [])
        return ({r["release_group_mbid"] for r in rows if r.get("release_group_mbid")}
                | {album_key(r.get("artist_name"), r.get("release_group_name")) for r in rows})

    def koito(self, path, params, pages=1, convert=lambda r: r):
        """A paged Koito list (500 per page), with each item passed through convert()."""
        out = []
        for page in range(1, pages + 1):
            r = self.http.get(self.history["url"].rstrip("/") + path,
                              params={**params, "limit": 500, "page": page},
                              headers={"Authorization": f"Token {self.history['token']}"})
            r.raise_for_status()
            data = r.json()
            out += [convert(item) for item in data.get("items") or [] if item.get("item")]
            if not data.get("has_next_page"):
                break
        return out

    def similar(self, mbid):
        return self.lb(f"{LABS}/similar-artists/json",
                       {"artist_mbids": mbid, "algorithm": SIMILARITY_ALGORITHM}) or []

    def popularity(self, mbids):
        """{mbid: listener count or None}."""
        chunks = [mbids[i:i + 100] for i in range(0, len(mbids), 100)]

        def fetch(chunk):
            return self.lb(f"{LB}/popularity/artist", body={"artist_mbids": chunk}) or []
        fetch.__name__ = "popularity"
        out = {}
        for rows in self.parallel(fetch, chunks):
            for r in rows or []:
                out[r["artist_mbid"]] = r.get("total_user_count")
        return out

    def albums(self, mbid):
        """(studio albums, most popular first, and the artist's genre tags)."""
        albums, tags = [], []
        if self.token:
            rows = self.lb(f"{LB}/popularity/top-release-groups-for-artist/{mbid}") or []
            for r in rows:
                rg = r.get("release_group") or {}
                if rg.get("type") not in (None, "Album") or NOT_STUDIO.search(rg.get("name", "")):
                    continue
                albums.append({"album": rg.get("name", ""), "year": (rg.get("date") or "")[:4],
                               "rg_mbid": r.get("release_group_mbid"),
                               "caa_release_mbid": rg.get("caa_release_mbid"),
                               "listens": r.get("total_listen_count")})
            if rows:
                artist_tags = (rows[0].get("tag") or {}).get("artist") or []
                tags = [t["tag"] for t in sorted(artist_tags, key=lambda t: -t.get("count", 0))][:4]
        if not albums:  # nothing on ListenBrainz (small artists often aren't): ask MusicBrainz
            data = self.mb("release-group", {"artist": mbid, "type": "album", "limit": 100})
            for rg in (data or {}).get("release-groups", []):
                if rg.get("secondary-types") or NOT_STUDIO.search(rg.get("title", "")):
                    continue
                albums.append({"album": rg["title"], "year": (rg.get("first-release-date") or "")[:4],
                               "rg_mbid": rg["id"], "caa_release_mbid": None, "listens": None})
        seen, unique = set(), []
        for a in albums:
            if a["album"] and bare(a["album"]) not in seen:
                seen.add(bare(a["album"]))
                unique.append(a)
        return unique, tags

    def artist_mbid(self, name):
        """MusicBrainz ID for an artist name, remembered in the cache file."""
        key = fold(name)
        mbids = self.cache.setdefault("artist_mbids", {})
        if key not in mbids:
            data = self.mb("artist", {"query": f'artist:"{name}"', "limit": 1})
            best = ((data or {}).get("artists") or [None])[0]
            mbids[key] = best["id"] if best and best.get("score", 0) >= 90 else None
            self._write_cache()
        return mbids[key]

    def library(self):
        """(artists, albums) in Navidrome, as folded names. Empty when Navidrome isn't set up."""
        nd = self.navidrome
        if not nd.get("url"):
            return set(), set()
        salt = secrets.token_hex(6)
        auth = {"u": nd.get("username", ""), "s": salt, "v": "1.16.1", "c": "crate", "f": "json",
                "t": hashlib.md5((nd.get("password", "") + salt).encode()).hexdigest()}
        artists, albums, offset = set(), set(), 0
        while True:
            r = self.http.get(nd["url"].rstrip("/") + "/rest/getAlbumList2",
                              params={**auth, "type": "alphabeticalByName", "size": 500, "offset": offset})
            r.raise_for_status()
            body = r.json()["subsonic-response"]
            if body.get("status") != "ok":
                raise RuntimeError((body.get("error") or {}).get("message", "Navidrome said no"))
            page = (body.get("albumList2") or {}).get("album", [])
            for a in page:
                artists.add(fold(a.get("artist")))
                albums.add(album_key(a.get("artist"), a.get("name")))
            if len(page) < 500:
                return artists, albums
            offset += 500

    # --- Cache ---

    def _read_cache(self):
        try:
            return json.loads(self.cache_path.read_text()) if self.cache_path else {}
        except (FileNotFoundError, ValueError):
            return {}

    def _write_cache(self):
        if self.cache_path:
            tmp = self.cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.cache, indent=1))
            tmp.replace(self.cache_path)

    # --- The shortlist ---

    def build_shortlist(self, marks=None, suggested=(), recent_artists=(), recent_seeds=()):
        """marks: {"artist|album": kind}; suggested: (artist, album) from every run so far;
        recent_artists: artists from recent runs; recent_seeds: seed MBIDs from the last runs."""
        marks = marks or {}
        notes = []
        t0 = time.monotonic()

        # What you already know. Artists without an MBID still count as known, but can't be seeds.
        all_time_all = self.top_artists("all_time")
        recent_all = self.top_artists("recent")
        all_time = [a for a in all_time_all if a.get("artist_mbid")]
        recent = {a["artist_mbid"]: a for a in recent_all if a.get("artist_mbid")}
        try:
            heard = self.heard_albums()
        except httpx.HTTPError:
            heard = set()
        try:
            owned_artists, owned_albums = self.library()
        except Exception as exc:
            owned_artists, owned_albums = set(), set()
            notes.append(f"Couldn't read the Navidrome library ({exc}), so some picks may be albums you own.")
        known_mbids = {a["artist_mbid"] for a in all_time} | set(recent)
        known_names = {fold(a.get("artist_name")) for a in all_time_all + recent_all}
        marked_artists = {fold(k.split("|", 1)[0]) for k in marks}
        skip_artists = known_names | owned_artists | marked_artists | {fold(a) for a in recent_artists}
        taken = {album_key(a, b) for a, b in suggested} | owned_albums
        taken |= {album_key(*k.split("|", 1)) for k in marks if "|" in k}

        drawn = self.pick_seeds(all_time, list(recent.values()), marks, set(recent_seeds))
        if not drawn:
            source = "Koito" if self.history.get("source") == "koito" else "ListenBrainz"
            raise RuntimeError(f"{source} has no listening stats for you yet, so there's nothing to start from.")

        # Each seed's neighbours. A seed with none gives its place to a reserve from its group.
        neighbours = {}
        batch = [s for s in drawn if not s.reserve]
        while batch:
            for seed, rows in zip(batch, self.parallel(lambda s: self.similar(s.mbid), batch)):
                neighbours[seed.mbid] = rows or []
            short = [s.bucket for s in batch if not neighbours[s.mbid]]
            batch = []
            for bucket in short:
                stand_in = next((s for s in drawn if s.reserve and s.bucket == bucket), None)
                if stand_in:
                    stand_in.reserve = False
                    batch.append(stand_in)
        seeds = [s for s in drawn if not s.reserve and neighbours.get(s.mbid)]
        if not seeds:
            raise RuntimeError("ListenBrainz had no similar artists for any of this run's seeds. Try again later.")
        self.log(f"seeds: {', '.join(f'{s.name} ({s.bucket})' for s in seeds)}")
        seed_mbids = {s.mbid for s in drawn}

        def is_new(mbid, name):
            return mbid not in known_mbids and mbid not in seed_mbids and fold(name) not in skip_artists

        # First hop.
        pool = {}
        for seed in seeds:
            rows = neighbours[seed.mbid]
            top = max(r["score"] for r in rows) or 1
            for r in rows:
                if not is_new(r["artist_mbid"], r["name"]):
                    continue
                c = pool.setdefault(r["artist_mbid"], Candidate(r["artist_mbid"], r["name"]))
                weight = r["score"] / top * seed.factor
                c.affinity += weight
                c.seeds[seed.name] = max(c.seeds.get(seed.name, 0), weight)
        for mbid, users in self.popularity(list(pool)).items():
            if mbid in pool:
                pool[mbid].users = users

        # Second hop: neighbours of a few lesser-known first-hop artists, from different seeds.
        ranked = sorted(pool.values(), key=lambda c: -c.affinity)[:60]
        counts = sorted(c.users for c in ranked if c.users)
        median = counts[len(counts) // 2] if counts else 0
        bridges, used = [], set()
        for c in ranked:
            if c.users and c.users <= median and c.primary not in used:
                bridges.append(c)
                used.add(c.primary)
            if len(bridges) == BRIDGES:
                break
        hop2 = {}
        for bridge, rows in zip(bridges, self.parallel(lambda b: self.similar(b.mbid), bridges)):
            if not rows:
                continue
            top = max(r["score"] for r in rows) or 1
            for r in rows:
                if r["artist_mbid"] in pool or r["artist_mbid"] == bridge.mbid or not is_new(r["artist_mbid"], r["name"]):
                    continue
                c = hop2.setdefault(r["artist_mbid"], Candidate(r["artist_mbid"], r["name"], depth=2, via=bridge.name))
                weight = r["score"] / top * HOP2_FACTOR
                c.affinity += weight
                for s, w in bridge.seeds.items():
                    c.seeds[s] = max(c.seeds.get(s, 0), w * weight)
        for mbid, users in self.popularity(list(hop2)).items():
            if mbid in hop2:
                hop2[mbid].users = users
        pool.update(hop2)
        self.log(f"{len(pool)} candidate artists ({len(hop2)} from the second hop through "
                 f"{', '.join(b.name for b in bridges) or 'nobody'})")

        # Slots.
        everyone = sorted(pool.values(), key=lambda c: -c.affinity)
        listeners = sorted(c.users for c in everyone[:300] if c.users)
        deep_max = min(DEEP_USERS_CAP, listeners[len(listeners) // 4]) if listeners else DEEP_USERS_CAP
        is_deep = lambda c: (c.users or 0) <= deep_max
        # Round-robin across seeds, so artists many seeds share don't crowd out each seed's own corner.
        close = self.round_robin([c for c in everyone if c.depth == 1 and not is_deep(c)])
        deep = self.round_robin([c for c in everyone if is_deep(c)])

        per_seed = {}
        picks = []

        def fill(kind, candidates, n):
            """Add up to n picks of this kind, fetching albums a few artists at a time."""
            added = 0
            queue = [c for c in candidates if c.mbid not in {p["artist_mbid"] for p in picks}]
            while queue and added < n:
                batch = []
                while queue and len(batch) < WORKERS * 2:
                    c = queue.pop(0)
                    if per_seed.get(c.primary, 0) < MAX_PER_SEED:
                        batch.append(c)
                for c, found in zip(batch, self.parallel(lambda c: self.albums(c.mbid), batch)):
                    if added >= n or per_seed.get(c.primary, 0) >= MAX_PER_SEED or not found:
                        continue
                    albums, tags = found
                    album = next((a for a in albums if album_key(c.name, a["album"]) not in taken), None)
                    if not album:
                        continue
                    picks.append(self.pick(kind, c, album, tags))
                    taken.add(album_key(c.name, album["album"]))
                    per_seed[c.primary] = per_seed.get(c.primary, 0) + 1
                    added += 1

        fill("close", close, SHORTLIST["close"])
        fill("deep", deep, SHORTLIST["deep"] - LESSER_ALBUMS)
        picks += self.lesser_albums(all_time, owned_artists, taken, heard)
        # Wildcards: a weighted-random draw from further down, so each run has some surprise.
        rest = [c for c in everyone[:250] if not is_deep(c) and c.mbid not in {p["artist_mbid"] for p in picks}]
        fill("wildcard", self.round_robin(sample(self.rng, rest, [c.affinity for c in rest], len(rest))),
             SHORTLIST["wildcard"])

        for i, p in enumerate(picks, 1):
            p["id"] = f"c{i}"
        self.log(f"shortlist of {len(picks)} in {time.monotonic() - t0:.0f}s "
                 f"(deep cuts: under {deep_max:,} listeners)")
        return Shortlist(picks, seeds, notes)

    def round_robin(self, candidates):
        """Each seed's candidates in their given order, taking one from each seed in turn."""
        groups = {}
        for c in candidates:
            groups.setdefault(c.primary, []).append(c)
        order = list(groups)
        self.rng.shuffle(order)
        out = []
        while len(out) < len(candidates):
            for seed in order:
                if groups[seed]:
                    out.append(groups[seed].pop(0))
        return out

    def pick_seeds(self, all_time, recent, marks, resting):
        """A weighted-random sample from each seed bucket, skipping seeds that are resting."""
        mbid_by_name = {fold(a["artist_name"]): a["artist_mbid"] for a in all_time + recent}
        liked = {}
        for key, kind in marks.items():
            artist = key.split("|", 1)[0]
            liked[artist] = liked.get(artist, 0) + {"love": 3, "got": 2, "want": 1.5}.get(kind, 0)
        pools = {
            "recent": [(a["artist_name"], a["artist_mbid"], a.get("listen_count", 1)) for a in recent],
            "history": [(a["artist_name"], a["artist_mbid"], 1 / (i + 1) ** 0.5) for i, a in enumerate(all_time[:30])],
            "long_tail": [(a["artist_name"], a["artist_mbid"], a.get("listen_count", 1)) for a in all_time[30:]],
            "liked": [(name, None, w) for name, w in liked.items() if w > 0],
        }
        seeds, chosen = [], set()
        for bucket, k in SEEDS.items():
            rows = [r for r in pools[bucket] if fold(r[0]) not in chosen]
            fresh = [r for r in rows if (r[1] or mbid_by_name.get(fold(r[0]))) not in resting]
            rows = fresh if len(fresh) >= k else rows
            got = 0
            for name, mbid, _ in sample(self.rng, rows, [r[2] for r in rows], len(rows)):
                if got == k + SEED_RESERVES:
                    break
                mbid = mbid or mbid_by_name.get(fold(name))
                if not mbid:
                    try:
                        mbid = self.artist_mbid(name)
                    except httpx.HTTPError:
                        mbid = None
                if not mbid or mbid in {s.mbid for s in seeds}:
                    continue
                display = name if bucket != "liked" else next(
                    (k.split("|", 1)[0] for k in marks if fold(k.split("|", 1)[0]) == fold(name)), name)
                seeds.append(Seed(mbid, display.title() if display.islower() else display, bucket,
                                  SEED_FACTOR[bucket], reserve=got >= k))
                chosen.add(fold(name))
                got += 1
        return seeds

    def lesser_albums(self, all_time, owned_artists, taken, heard):
        """Albums you haven't heard by artists you play a lot, skipping each artist's best-known one."""
        top = all_time[:80]
        artists = sample(self.rng, top, [a.get("listen_count", 1) for a in top], LESSER_ALBUMS * 3)
        picks = []
        for a, found in zip(artists, self.parallel(lambda a: self.albums(a["artist_mbid"]), artists)):
            if len(picks) == LESSER_ALBUMS or not found:
                continue
            albums, tags = found
            album = next((x for x in albums[1:] if x["rg_mbid"] not in heard
                          and album_key(a["artist_name"], x["album"]) not in heard
                          and album_key(a["artist_name"], x["album"]) not in taken), None)
            if album:
                c = Candidate(a["artist_mbid"], a["artist_name"])
                p = self.pick("lesser", c, album, tags)
                p["plays"] = a.get("listen_count")
                picks.append(p)
                taken.add(album_key(a["artist_name"], album["album"]))
        return picks

    @staticmethod
    def pick(kind, c, album, tags):
        return {"kind": kind, "artist": c.name, "artist_mbid": c.mbid, "album": album["album"],
                "year": album["year"], "rg_mbid": album["rg_mbid"],
                "caa_release_mbid": album["caa_release_mbid"], "listeners": c.users, "tags": tags,
                "seeds": c.top_seeds(), "via": c.via}


# --- Choosing the final list ---

def slot(kind):
    return "deep" if kind == "lesser" else kind


def fallback_why(p):
    tags = f" ({', '.join(p['tags'][:2])})" if p.get("tags") else ""
    seeds = " and ".join(p["seeds"]) or "your listening"
    if p["kind"] == "lesser":
        return f"You play a lot of {p['artist']}, and this is one of their less-played albums{tags}."
    if p["kind"] == "deep":
        via = f" by way of {p['via']}" if p.get("via") else ""
        size = f", with about {p['listeners']:,} ListenBrainz listeners" if p.get("listeners") else ""
        return f"A small artist near {seeds}{via}{size}{tags}."
    if p["kind"] == "wildcard":
        return f"Further out from {seeds}{tags}."
    return f"Close to {seeds}{tags}."


def choose(shortlist, choices=None):
    """The final picks: the model's choices where valid (list of {"id", "why"}), topped up so
    each slot gets its share, in the shortlist's own order otherwise."""
    by_id = {p["id"]: p for p in shortlist}
    quota = dict(PICKS_PER_RUN)
    final = []
    for c in choices or []:
        p = by_id.pop(str(c.get("id")), None)
        if p and quota.get(slot(p["kind"]), 0) > 0:
            quota[slot(p["kind"])] -= 1
            final.append({**p, "why": str(c.get("why") or "").strip() or fallback_why(p)})
    # Top up, in shortlist order. Deep cuts include one overlooked album when there is one.
    for s in ("close", "deep", "wildcard"):
        left = [p for p in by_id.values() if slot(p["kind"]) == s]
        if s == "deep" and quota[s] and not any(p["kind"] == "lesser" for p in final):
            lesser = [p for p in left if p["kind"] == "lesser"][:1]
            left = lesser + [p for p in left if p not in lesser]
        for p in left[:quota[s]]:
            final.append({**p, "why": fallback_why(p)})
    return final


def model_prompt(shortlist, taste, marks):
    def line(p):
        bits = [f"{p['id']}: {p['artist']} – {p['album']}" + (f" ({p['year']})" if p.get("year") else "")]
        if p.get("tags"):
            bits.append(", ".join(p["tags"]))
        if p["kind"] == "lesser":
            bits.append(f"I've played this artist {p.get('plays') or 'a lot'} times, but not this album")
        elif p.get("seeds"):
            bits.append("near " + ", ".join(p["seeds"]) + (f" (via {p['via']})" if p.get("via") else ""))
        if p.get("listeners"):
            bits.append(f"{p['listeners']:,} ListenBrainz listeners")
        return "- " + " · ".join(bits)

    sections = {
        "close": f"### Close matches: choose {PICKS_PER_RUN['close']}",
        "deep": f"### Deep cuts: choose {PICKS_PER_RUN['deep']} (mix small artists and overlooked albums when both are listed)",
        "wildcard": f"### Wildcards: choose {PICKS_PER_RUN['wildcard']}",
    }
    blocks = []
    for s, head in sections.items():
        rows = [line(p) for p in shortlist if slot(p["kind"]) == s]
        if rows:
            blocks.append(head + "\n" + "\n".join(rows))

    def listed(kind):
        rows = [" – ".join(k.split("|", 1)) for k, m in sorted(marks.items()) if m == kind]
        return "\n".join(f"- {r}" for r in rows) or "(none yet)"

    total = sum(PICKS_PER_RUN.values())
    return (
        f"Today is {datetime.now():%Y-%m-%d}. Help me choose this week's {total} album picks.\n\n"
        f"{taste.strip()}\n\n"
        "## Candidates\n"
        "Every album below is real, isn't in my library and hasn't been suggested before. "
        "Choose only from this list, using the ids.\n\n"
        + "\n\n".join(blocks) + "\n\n"
        "## Earlier picks I loved (my strongest taste signal)\n" + listed("love") + "\n\n"
        "## Earlier picks I got or wishlisted\n" + listed("got") + "\n" + listed("want") + "\n\n"
        "## Earlier picks I passed on (a mild 'less of this')\n" + listed("pass") + "\n\n"
        "## Reply\n"
        'Reply with only JSON, no other text: {"picks": [{"id": "c1", "why": "..."}]}, with exactly '
        f"{total} picks and the number asked for from each section. Keep the {total} varied: spread them "
        "across as many of the different 'near' artists and genres as you can, with no more than three "
        "sharing a main genre. \"why\" is one or two sentences, "
        "in plain words, on why it fits my taste: name the sound and the artists I play that it's close to. "
        "Don't use any tools."
    )


def parse_choices(text):
    match = re.search(r"\{.*\}", text or "", re.S)
    if not match:
        raise ValueError("the model didn't reply with JSON")
    picks = json.loads(match.group(0)).get("picks")
    if not isinstance(picks, list):
        raise ValueError("the model's JSON had no picks list")
    return [p for p in picks if isinstance(p, dict)]


def render(final, seeds, notes=()):
    """The run's markdown: the table the page shows, then where this run started from."""
    def cell(text):
        return str(text or "").replace("|", "/").replace("\n", " ").strip()

    rows = ["| Artist | Album | Year | Why it fits | Bandcamp |", "|---|---|---|---|---|"]
    for p in final:
        q = urllib.parse.quote(f"{p['artist']} {p['album']}")
        label = LABELS[p["kind"]]
        why = f"**{label}** {cell(p['why'])}" if label else cell(p["why"])
        rows.append(f"| {cell(p['artist'])} | {cell(p['album'])} | {cell(p['year'])} | {why} | "
                    f"[Search](https://bandcamp.com/search?item_type=a&q={q}) |")
    out = "\n".join(rows) + "\n\n"
    out += "Started from " + ", ".join(s.name for s in seeds) + ".\n"
    for n in notes:
        out += f"\n{n}\n"
    return out


if __name__ == "__main__":  # dry run: uv run discover.py
    import sys
    base = pathlib.Path(__file__).resolve().parent
    settings = json.loads((base / "settings.json").read_text())
    marks = json.loads((base / "marks.json").read_text()) if (base / "marks.json").exists() else {}
    engine = Engine({"source": "listenbrainz", "user": settings["listenbrainz"]["username"]},
                    settings["listenbrainz"]["token"], settings.get("navidrome"),
                    log=lambda m: print(m, file=sys.stderr))
    result = engine.build_shortlist(marks)
    for p in result.picks:
        print(f"{p['id']:>4} {p['kind']:<9} {p['artist']} – {p['album']} ({p['year']}) "
              f"[{p.get('listeners')}] {', '.join(p['tags'][:2])} ← {', '.join(p['seeds'])}")
    print(render(choose(result.picks), result.seeds, result.notes))
