# /// script
# requires-python = ">=3.11"
# dependencies = ["fastapi", "uvicorn", "httpx", "yt-dlp[default]"]
# ///
"""Crate: album picks from your ListenBrainz listening, on a small self-hosted page.

On each run, discover.py builds a shortlist of real albums you don't own and haven't been
suggested (close matches, deep cuts and wildcards), a model chooses ten and says why each one
fits, and the run is saved to picks/YYYY-MM-DD_HHMM.md with a .json sidecar next to it.

The model is set under Model on the settings page. CRATE_BACKEND, CRATE_BASE_URL, CRATE_API_KEY
and CRATE_MODEL (environment or .env file) are the defaults for anything left blank there:
  openai (default)  any OpenAI-compatible model (OpenRouter, OpenAI, Ollama, LM Studio, ...)
  claude            Claude Code: `claude -p`, with no tools
  none              no model: Crate chooses from the shortlist on its own

Personal files (picks, marks, settings, previews, covers) live in CRATE_DATA, which defaults
to this folder.
"""
import contextlib
import hashlib
import json
import os
import pathlib
import re
import shutil
import secrets
import subprocess
import threading
import time
from datetime import datetime, timedelta
from typing import Literal

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel

import discover
import previews

BASE = pathlib.Path(__file__).resolve().parent
DATA = pathlib.Path(os.environ.get("CRATE_DATA") or BASE).resolve()
PICKS = DATA / "picks"
ARCHIVE = PICKS / "archive"  # archived runs: hidden from the list, still searchable and still count as suggested
PROMPT = DATA / "prompt.md"  # your own prompt (git-ignored); starts from prompt.example.md
PROMPT_EXAMPLE = BASE / "prompt.example.md"
MARKS = DATA / "marks.json"  # {"artist|album" (lowercased): "got" | "love" | "want" | "pass"}
SCHEDULE = DATA / "schedule.json"  # {"enabled": bool, "days": [0-6, Monday = 0], "time": "HH:MM"}
OLD_GOT = DATA / "got.json"  # earlier format: a list of keys marked as got
PREVIEWS = DATA / "previews"  # previews/<run>/: downloaded preview songs and playlist.json
ART = DATA / "art"  # album covers, downloaded once and served from here: <hash>.jpg, or <hash>.none when there's none
SETTINGS = DATA / "settings.json"  # accounts and scrobbling, from the settings page (holds tokens and passwords)
PENDING_LISTENS = DATA / "listens.pending.json"  # {service: [listens it didn't take yet]}; retried every 10 minutes
CACHE = DATA / "cache.json"  # remembered MusicBrainz IDs for artists you marked
ARCHIVE.mkdir(parents=True, exist_ok=True)


def load_dotenv(path=BASE / ".env"):
    """Read KEY=value lines from .env without overriding the real environment."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            value = value.strip()
            if value[:1] in ("'", '"'):
                value = value[1:].split(value[0], 1)[0]  # quoted: keep everything inside the quotes
            else:
                value = re.split(r"\s+#", value, maxsplit=1)[0]  # unquoted: drop inline comments
            os.environ.setdefault(key.strip(), value)


load_dotenv()
# Defaults for the Model settings; what's saved on the settings page wins.
BACKENDS = ("openai", "claude", "none")
ENV_MODEL = {
    "backend": os.environ.get("CRATE_BACKEND", "openai").strip().lower(),
    "base_url": os.environ.get("CRATE_BASE_URL", ""),            # e.g. https://openrouter.ai/api/v1
    "api_key": os.environ.get("CRATE_API_KEY", ""),
    "model": os.environ.get("CRATE_MODEL", ""),
    "claude_model": os.environ.get("CRATE_CLAUDE_MODEL", ""),     # optional, e.g. claude-sonnet-5-5
}
if ENV_MODEL["backend"] not in BACKENDS:
    raise SystemExit(f"CRATE_BACKEND must be 'openai', 'claude' or 'none', not {ENV_MODEL['backend']!r}.")
DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"

HISTORY_RUNS = 12             # artists from this many recent runs aren't suggested again (albums never are)
TIMEOUT_SECONDS = 15 * 60
PORT = 8095

app = FastAPI()
state = {"running": False, "started": None, "error": None, "playlist": None}
lock = threading.Lock()
playlist_lock = threading.Lock()  # one playlist build at a time
art_lock = threading.Lock()  # one cover lookup at a time, keeping to MusicBrainz's rate limit


def read_prompt():
    for path in (PROMPT, PROMPT_EXAMPLE):
        if path.exists():
            return path.read_text()
    return ""


PICK_NAME = re.compile(r"\d{4}-\d{2}-\d{2}_\d{4}\.md")


def pick_files(folder=PICKS):
    return sorted(folder.glob("*.md"), reverse=True)


def all_pick_files():
    """Active and archived runs, newest first."""
    return sorted(pick_files() + pick_files(ARCHIVE), key=lambda p: p.name, reverse=True)


def find_pick(name):
    """Return (path, archived) for a run name, or raise 404."""
    if PICK_NAME.fullmatch(name):
        for folder, archived in ((PICKS, False), (ARCHIVE, True)):
            if (folder / name).exists():
                return folder / name, archived
    raise HTTPException(404, "No such picks file.")


def run_history():
    """What earlier runs tell this one: every (artist, album) suggested, artists from the last
    HISTORY_RUNS runs, and the seeds of the last few runs (from each run's .json sidecar)."""
    import previews

    files = all_pick_files()
    suggested, recent_artists, recent_seeds = [], set(), set()
    for i, path in enumerate(files):
        rows = previews.parse_picks(path.read_text())
        suggested += rows
        if i < HISTORY_RUNS:
            recent_artists |= {artist for artist, _ in rows}
        if i < discover.SEED_REST_RUNS:
            try:
                recent_seeds |= {s["mbid"] for s in json.loads(path.with_suffix(".json").read_text())["seeds"]}
            except (FileNotFoundError, ValueError, KeyError, TypeError):
                pass
    return suggested, recent_artists, recent_seeds


def model_config(settings=None):
    """The model to use: what's saved under Model in Settings, with the environment for anything blank."""
    saved = (settings or read_settings())["model"]
    backend = saved["backend"] or ENV_MODEL["backend"]
    model = saved["model"] or (ENV_MODEL["claude_model"] if backend == "claude" else ENV_MODEL["model"])
    return {"backend": backend, "model": model,
            "base_url": (saved["base_url"] or ENV_MODEL["base_url"] or DEFAULT_BASE_URL).rstrip("/"),
            "api_key": saved["api_key"] or ENV_MODEL["api_key"]}


def run_model(prompt, cfg, timeout=TIMEOUT_SECONDS, max_tokens=None):
    return (run_claude if cfg["backend"] == "claude" else run_openai)(prompt, cfg, timeout, max_tokens)


def run_claude(prompt, cfg, timeout=TIMEOUT_SECONDS, max_tokens=None):
    # No tools and no MCP servers: everything the model needs is in the prompt.
    if not shutil.which("claude"):
        raise RuntimeError("Claude Code (the claude command) isn't installed here")
    cmd = ["claude", "-p", prompt, "--tools", "", "--strict-mcp-config"]
    if cfg["model"]:
        cmd += ["--model", cfg["model"]]
    try:
        result = subprocess.run(cmd, cwd=BASE, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise TimeoutError
    output = result.stdout.strip()
    if result.returncode != 0 or not output:
        raise RuntimeError((result.stderr or output or "Claude returned no output.").strip()[-500:])
    return output


def run_openai(prompt, cfg, timeout=TIMEOUT_SECONDS, max_tokens=None):
    if not cfg["model"]:
        raise RuntimeError("no model is set (Settings → Model)")
    url = cfg["base_url"] + "/chat/completions"
    body = {"model": cfg["model"], "messages": [{"role": "user", "content": prompt}]}
    if max_tokens:
        body["max_tokens"] = max_tokens
    r = httpx.post(url, timeout=timeout, json=body,
                   # X-Title names the app on OpenRouter's activity page; other providers ignore it
                   headers={"Authorization": f"Bearer {cfg['api_key'] or 'none'}", "X-Title": "Crate"})
    if r.status_code >= 400:
        try:
            detail = r.json().get("error") or r.text
            detail = detail.get("message", detail) if isinstance(detail, dict) else detail
        except ValueError:
            detail = r.text
        raise RuntimeError(f"{r.status_code} from {url}: {str(detail)[:300]}")
    choice = (r.json().get("choices") or [{}])[0]
    content = (choice.get("message") or {}).get("content") or ""
    if isinstance(content, list):  # some providers send the reply as a list of parts
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    output = str(content).strip()
    if not output:
        why = choice.get("finish_reason")
        hint = " It ran out of room, likely spent on reasoning." if why == "length" else ""
        raise RuntimeError(f"The model returned no output (finish reason: {why or 'none given'}).{hint}")
    return output


def choose_picks(tag="run"):
    """The whole pick process, without saving anything: shortlist, then the model's (or Crate's) choice.
    Returns (final picks, the Shortlist, notes, model config, whether the model chose them)."""
    accounts = read_settings()
    marks = read_marks()
    suggested, recent_artists, recent_seeds = run_history()
    history = ({"source": "koito", **accounts["koito"]} if accounts["history"] == "koito"
               else {"source": "listenbrainz", "user": accounts["listenbrainz"]["username"]})
    engine = discover.Engine(
        history, accounts["listenbrainz"]["token"], accounts["navidrome"],
        cache_path=CACHE, log=lambda m: print(f"[{tag}] {m}", flush=True))
    shortlist = engine.build_shortlist(marks, suggested, recent_artists, recent_seeds)
    notes = shortlist.notes
    choices = None
    cfg = model_config(accounts)
    if cfg["backend"] != "none":
        try:
            prompt = discover.model_prompt(shortlist.picks, read_prompt(), marks)
            choices = discover.parse_choices(run_model(prompt, cfg))
        except Exception as exc:
            notes = notes + [f"The model step failed ({str(exc)[:200]}), so Crate chose these on its own."]
    final = discover.choose(shortlist.picks, choices)
    if not final:
        raise RuntimeError("No candidates were left after filtering. Try again later.")
    return final, shortlist, notes, cfg, bool(choices)


def run_picks():
    name = None
    try:
        final, shortlist, notes, cfg, by_model = choose_picks()
        name = datetime.now().strftime("%Y-%m-%d_%H%M") + ".md"
        (PICKS / name).write_text(discover.render(final, shortlist.seeds, notes))
        (PICKS / name).with_suffix(".json").write_text(json.dumps({
            "backend": cfg["backend"] if by_model else "none",
            "model": cfg["model"] if by_model else "",
            "seeds": [vars(s) for s in shortlist.seeds],
            "picks": final,
            "shortlist": shortlist.picks,
        }, indent=1))
    except TimeoutError:
        state["error"] = f"Stopped after {TIMEOUT_SECONDS // 60} minutes without finishing."
    except Exception as exc:
        state["error"] = f"Run failed: {str(exc)[-1500:]}"
    finally:
        downloads = bool(name) and read_settings()["previews"]
        if downloads and not state["playlist"]:  # mark it before the page sees the run finish
            state["playlist"] = {"name": name, "done": 0, "total": 0}
        state["running"] = False
    if downloads:
        build_playlist(name)  # the picks show right away; the playlist fills in behind them
    elif name:
        fetch_covers(name)


# --- Dry run: the whole pick process, shown on the settings page; nothing saved or downloaded ---

dry = {"running": False, "started": None, "finished": None, "error": None, "result": None}


def dry_run():
    import previews

    try:
        final, shortlist, notes, cfg, by_model = choose_picks("dry run")
        # The songs a playlist would start from: each album's most-played on ListenBrainz. A real
        # playlist then finds them on YouTube, and ranks the tracklist by views when ListenBrainz
        # knows too few; both need yt-dlp, so a dry run stops here.
        lookup = previews.Lookup(listenbrainz_token())
        for p in final:
            try:
                p["songs"] = [title for title, *_ in lookup.popular_songs(p["artist_mbid"], p["album"])][:previews.SONGS_PER_ALBUM]
            except Exception:
                p["songs"] = []
        failed = next((n for n in notes if n.startswith("The model step failed")), None)
        problem = None
        if not by_model:  # say why up front, not in a note under the table
            m = re.match(r"The model step failed \((.*)\), so Crate", failed or "")
            problem = ("no model is selected" if cfg["backend"] == "none"
                       else m.group(1) if m else "it didn't answer")
        dry["result"] = {
            "chosen_by": (cfg["model"] or "Claude Code") if by_model else "Crate",
            "model_problem": problem,
            "seeds": [s.name for s in shortlist.seeds], "notes": [n for n in notes if n != failed],
            "shortlist": len(shortlist.picks), "picks": final,
        }
    except TimeoutError:
        dry["error"] = f"Stopped after {TIMEOUT_SECONDS // 60} minutes without finishing."
    except Exception as exc:
        dry["error"] = f"Dry run failed: {str(exc)[-1500:]}"
    finally:
        dry.update(running=False, finished=time.time())


@app.post("/api/dry-run", status_code=202)
def start_dry_run():
    with lock:
        if state["running"] or dry["running"]:
            raise HTTPException(409, "A run is already in progress.")
        dry.update(running=True, started=time.time(), finished=None, error=None, result=None)
    threading.Thread(target=dry_run, daemon=True).start()
    return dry


@app.get("/api/dry-run")
def get_dry_run():
    return dry


# --- Accounts: saved from the settings page ---

# service -> field -> the environment variable it had in an older .mcp.json (copied over on first start)
ACCOUNT_FIELDS = {
    "listenbrainz": {"username": "LISTENBRAINZ_USERNAME", "token": "LISTENBRAINZ_TOKEN"},
    "model": {"backend": None, "base_url": None, "api_key": None, "model": None},  # blank: the CRATE_* environment
    "koito": {"url": None, "token": None},  # a self-hosted scrobbler with a ListenBrainz-compatible API
    "navidrome": {"url": "NAVIDROME_URL", "username": "NAVIDROME_USERNAME", "password": "NAVIDROME_PASSWORD"},
    "slskd": {"url": None, "api_key": None, "downloads_path": None,
              "preview_quality": None, "album_quality": None, "album_destination": None},
    "discogs": {"token": None},  # album covers when Cover Art Archive has none
}
SECRET_FIELDS = {"token", "password", "api_key"}  # never sent back to the page
HISTORY_SOURCES = ("listenbrainz", "koito")
settings_lock = threading.Lock()


def mcp_servers():
    """Server definitions: your .mcp.json if there is one, else the example's."""
    for path in (BASE / ".mcp.json", BASE / ".mcp.example.json"):
        try:
            return json.loads(path.read_text()).get("mcpServers", {})
        except FileNotFoundError:
            continue
    return {}


def read_settings():
    try:
        saved = json.loads(SETTINGS.read_text())
    except (FileNotFoundError, ValueError):
        saved = None
    if saved is None:  # first start: carry over the accounts already in .mcp.json
        servers = {} if not (BASE / ".mcp.json").exists() else mcp_servers()
        saved = {service: {field: (servers.get(service, {}).get("env") or {}).get(var, "") if var else ""
                           for field, var in fields.items()}
                 for service, fields in ACCOUNT_FIELDS.items()}
        if not saved["listenbrainz"]["token"]:
            saved["listenbrainz"]["token"] = os.environ.get("LISTENBRAINZ_TOKEN", "")
        if any(v for fields in saved.values() for v in fields.values()):
            write_settings(saved)
    settings = {service: {field: str((saved.get(service) or {}).get(field) or "") for field in fields}
                for service, fields in ACCOUNT_FIELDS.items()}
    settings["scrobble"] = saved.get("scrobble", True) is not False  # to ListenBrainz
    settings["scrobble_koito"] = saved.get("scrobble_koito", True) is not False
    settings["previews"] = saved.get("previews", True) is not False  # download preview songs with yt-dlp
    settings["preview_source"] = saved.get("preview_source", "youtube")
    if settings["preview_source"] not in ("youtube", "slskd"):
        settings["preview_source"] = "youtube"
    settings["slskd"]["downloads_path"] = settings["slskd"]["downloads_path"] or "/app/downloads"
    settings["slskd"]["preview_quality"] = settings["slskd"]["preview_quality"] or "lossy_320"
    settings["slskd"]["album_quality"] = settings["slskd"]["album_quality"] or "best"
    settings["slskd"]["album_destination"] = settings["slskd"]["album_destination"] or "Crate Albums"
    # Where picks start from: "listenbrainz", or "koito". Koito when it's the only one set up.
    history = saved.get("history")
    if history not in HISTORY_SOURCES:
        history = "koito" if settings["koito"]["url"] and not settings["listenbrainz"]["username"] else "listenbrainz"
    settings["history"] = history
    return settings


def write_settings(settings):
    tmp = SETTINGS.with_suffix(".tmp")
    tmp.touch(mode=0o600)
    tmp.write_text(json.dumps(settings, indent=2))
    tmp.replace(SETTINGS)


def public_settings():
    """Settings for the page: secrets only say whether they're set, plus their last 4 characters."""
    settings = read_settings()
    out = {key: settings[key] for key in ("scrobble", "scrobble_koito", "history", "previews", "preview_source")}
    # What a blank Model field falls back to, for the page to show (never the key itself)
    out["model_defaults"] = {"backend": ENV_MODEL["backend"], "base_url": ENV_MODEL["base_url"] or DEFAULT_BASE_URL,
                             "model": ENV_MODEL["model"], "claude_model": ENV_MODEL["claude_model"],
                             "api_key_set": bool(ENV_MODEL["api_key"]), "claude_installed": bool(shutil.which("claude"))}
    for service, fields in ACCOUNT_FIELDS.items():
        out[service] = {}
        for field in fields:
            value = settings[service][field]
            if field in SECRET_FIELDS:
                out[service][field] = {"set": bool(value), "hint": value[-4:] if len(value) >= 12 else ""}
            else:
                out[service][field] = value
    return out


class SettingsIn(BaseModel):
    # {service: {field: value}}. A secret left out or null keeps the saved one; "" removes it.
    listenbrainz: dict[str, str | None] = {}
    navidrome: dict[str, str | None] = {}
    slskd: dict[str, str | None] = {}
    discogs: dict[str, str | None] = {}
    koito: dict[str, str | None] = {}
    model: dict[str, str | None] = {}
    scrobble: bool | None = None
    scrobble_koito: bool | None = None
    previews: bool | None = None
    preview_source: Literal["youtube", "slskd"] | None = None
    history: Literal["listenbrainz", "koito"] | None = None


def merged_settings(body: SettingsIn):
    settings = read_settings()
    for service, fields in ACCOUNT_FIELDS.items():
        for field, value in (getattr(body, service) or {}).items():
            if field in fields and value is not None:
                settings[service][field] = value.strip()
    if settings["navidrome"]["url"]:
        settings["navidrome"]["url"] = settings["navidrome"]["url"].rstrip("/")
        if not re.match(r"https?://", settings["navidrome"]["url"]):
            raise HTTPException(400, "The Navidrome address needs to start with http:// or https://.")
    if settings["slskd"]["url"]:
        settings["slskd"]["url"] = settings["slskd"]["url"].rstrip("/")
        if not re.match(r"https?://", settings["slskd"]["url"]):
            raise HTTPException(400, "The slskd address needs to start with http:// or https://.")
    if body.scrobble is not None:
        settings["scrobble"] = body.scrobble
    for key in ("scrobble_koito", "history", "previews", "preview_source"):
        if getattr(body, key) is not None:
            settings[key] = getattr(body, key)
    m = settings["model"]
    if m["backend"] and m["backend"] not in BACKENDS:
        raise HTTPException(400, "Choose a model provider from the list.")
    if m["base_url"]:
        m["base_url"] = m["base_url"].rstrip("/")
        if not re.match(r"https?://", m["base_url"]):
            raise HTTPException(400, "The API address needs to start with http:// or https://.")
    if settings["koito"]["url"]:
        settings["koito"]["url"] = koito_base(settings["koito"]["url"])
        if not re.match(r"https?://", settings["koito"]["url"]):
            raise HTTPException(400, "The Koito address needs to start with http:// or https://.")
    sk = settings["slskd"]
    sk["downloads_path"] = sk["downloads_path"].strip()
    if sk["downloads_path"] and not pathlib.Path(sk["downloads_path"]).is_absolute():
        raise HTTPException(400, "The slskd downloads path must be absolute inside the Crate container.")
    if sk["preview_quality"] not in ("lossy_320", "best"):
        raise HTTPException(400, "Choose a slskd preview quality preset.")
    if sk["album_quality"] not in ("lossy_320", "best"):
        raise HTTPException(400, "Choose a slskd album quality preset.")
    try:
        import slskd_client
        sk["album_destination"] = slskd_client.safe_relative(sk["album_destination"])
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if settings["preview_source"] == "slskd" and not (sk["url"] and sk["api_key"]):
        raise HTTPException(400, "Save the slskd address and API key before choosing slskd for previews.")
    return settings


@app.get("/api/settings")
def get_settings():
    return public_settings()


@app.put("/api/settings")
def put_settings(body: SettingsIn):
    with settings_lock:
        before = read_settings()["discogs"]["token"]
        settings = merged_settings(body)
        write_settings(settings)
    if settings["discogs"]["token"] != before:  # covers not found before may be on Discogs: look again
        for marker in ART.glob("*.none"):
            marker.unlink(missing_ok=True)
    return public_settings()


LB_API = "https://api.listenbrainz.org/1"
DISCOGS_API = "https://api.discogs.com"


def check_account(service, a):
    """Try an account's details. Returns a sentence saying how it went; raises ValueError if they don't work."""
    with httpx.Client(timeout=20, headers={"User-Agent": "Crate (self-hosted music discovery)"}) as http:
        if service == "listenbrainz":
            if not a["username"]:
                raise ValueError("Enter your ListenBrainz username.")
            if a["token"]:
                r = http.get(f"{LB_API}/validate-token", headers={"Authorization": f"Token {a['token']}"})
                r.raise_for_status()
                info = r.json()
                if not info.get("valid"):
                    raise ValueError("ListenBrainz says that token isn't valid.")
                if info.get("user_name", "").lower() != a["username"].lower():
                    raise ValueError(f"That token belongs to {info.get('user_name')}, not {a['username']}.")
                return f"Connected as {info['user_name']}."
            r = http.get(f"{LB_API}/user/{a['username']}/listen-count")
            if r.status_code == 404:
                raise ValueError(f"ListenBrainz has no user called {a['username']}.")
            r.raise_for_status()
            return (f"Found {a['username']}. Without a token, Crate can't scrobble "
                    "and picks preview songs less well.")
        if service == "model":
            raise RuntimeError("tested in test_account")
        if service == "koito":
            if not (a["url"] and a["token"]):
                raise ValueError("Enter the Koito address and an API key (Koito: Settings → API keys).")
            r = http.get(f"{a['url']}/apis/listenbrainz/1/validate-token", headers={"Authorization": f"Token {a['token']}"})
            if r.status_code == 401:
                raise ValueError("Koito says that API key isn't valid.")
            r.raise_for_status()
            r = http.get(f"{a['url']}/apis/web/v1/top/artists", params={"period": "all_time", "limit": 1},
                         headers={"Authorization": f"Token {a['token']}"})
            r.raise_for_status()
            count = r.json().get("total_record_count")
            return "Connected to Koito" + (f": {count:,} artists in your history." if count is not None else ".")
        if service == "navidrome":
            if not (a["url"] and a["username"] and a["password"]):
                raise ValueError("Enter the Navidrome address, username and password.")
            salt = secrets.token_hex(6)
            r = http.get(f"{a['url']}/rest/ping.view", params={
                "u": a["username"], "s": salt, "t": hashlib.md5((a["password"] + salt).encode()).hexdigest(),
                "v": "1.16.1", "c": "crate", "f": "json",
            })
            r.raise_for_status()
            reply = r.json().get("subsonic-response", {})
            if reply.get("status") != "ok":
                raise ValueError(f"Navidrome says: {reply.get('error', {}).get('message', 'login failed')}")
            return f"Connected to Navidrome {reply.get('serverVersion', '')}".strip() + "."
        if service == "slskd":
            if not (a["url"] and a["api_key"]):
                raise ValueError("Enter the slskd address and an API key.")
            r = http.get(f"{a['url']}/api/v0/session", headers={"X-API-Key": a["api_key"]})
            if r.status_code in (401, 403):
                raise ValueError("slskd rejected that API key. Use a read/write key to start searches.")
            r.raise_for_status()
            return "Connected to slskd. The key can access the API."
        if service == "discogs":
            if not a["token"]:
                raise ValueError("Enter a Discogs personal access token.")
            r = http.get(f"{DISCOGS_API}/oauth/identity", headers={"Authorization": f"Discogs token={a['token']}"})
            if r.status_code == 401:
                raise ValueError("Discogs says that token isn't valid.")
            r.raise_for_status()
            return f"Connected as {r.json().get('username', 'your account')}."
    raise HTTPException(404, "No such account.")


def check_model(cfg):
    """Ask the model for a one-word reply, so a wrong key, address or model name shows up here."""
    if cfg["backend"] == "none":
        return "No model: Crate chooses from the shortlist on its own."
    if cfg["backend"] == "openai" and not cfg["model"]:
        raise ValueError("Choose a model.")
    try:
        # No token limit: models that reason first can use up a small one before they say anything.
        reply = run_model("Reply with the single word OK.", cfg, timeout=90)
    except (RuntimeError, TimeoutError) as exc:
        raise ValueError(f"That didn't work: {str(exc)[:300]}")
    name = cfg["model"] or "Claude Code's default model"
    return f"{name} answered: “{reply.strip()[:40]}”."


class ModelsIn(BaseModel):
    base_url: str = ""
    api_key: str = ""  # one typed on the page but not saved yet; blank uses the saved key


@app.post("/api/models")
def list_models(body: ModelsIn):
    """Model names the provider offers, for the picker. OpenAI-compatible APIs list them at /models."""
    cfg = model_config()
    url = (body.base_url.strip() or cfg["base_url"]).rstrip("/")
    if not re.match(r"https?://", url):
        raise HTTPException(400, "Bad address.")
    key = body.api_key.strip() or cfg["api_key"]
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    if key and "api.anthropic.com" in url:  # Anthropic lists models with its own key header
        headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
    try:
        r = httpx.get(f"{url}/models", timeout=20, headers=headers)
        r.raise_for_status()
        return sorted({m["id"] for m in r.json().get("data", []) if isinstance(m, dict) and m.get("id")})
    except (httpx.HTTPError, ValueError, AttributeError):
        return []


@app.post("/api/settings/test/{service}")
def test_account(service: str, body: SettingsIn):
    """Try the details on the page (unsaved ones too) without saving them."""
    if service not in ACCOUNT_FIELDS:
        raise HTTPException(404, "No such account.")
    try:
        settings = merged_settings(body)
        if service == "model":
            return {"ok": True, "message": check_model(model_config(settings))}
        message = check_account(service, settings[service])
        if service == "slskd" and settings["preview_source"] == "slskd":
            folder = pathlib.Path(settings["slskd"]["downloads_path"]).expanduser()
            if not folder.is_dir():
                raise ValueError(f"Mount slskd's downloads folder into Crate at {folder} to use it for playlist tracks.")
        return {"ok": True, "message": message}
    except ValueError as exc:
        return {"ok": False, "message": str(exc)}
    except httpx.TimeoutException:
        return {"ok": False, "message": "No answer after 20 seconds. The service may be down; try again later."}
    except (httpx.HTTPError, json.JSONDecodeError) as exc:
        return {"ok": False, "message": f"Couldn't check: {str(exc)[:200] or type(exc).__name__}"}


class SlskdSearchIn(BaseModel):
    artist: str
    album: str


@app.post("/api/slskd/search")
def slskd_search(body: SlskdSearchIn):
    """Start an album search that the user can review in slskd."""
    artist, album = body.artist.strip(), body.album.strip()
    if not artist or not album or len(artist) > 300 or len(album) > 300:
        raise HTTPException(400, "Enter a valid artist and album.")
    cfg = read_settings()["slskd"]
    if not (cfg["url"] and cfg["api_key"]):
        raise HTTPException(409, "Set up slskd under Settings → Accounts first.")
    try:
        response = httpx.post(f"{cfg['url'].rstrip('/')}/api/v0/searches",
                              headers={"X-API-Key": cfg["api_key"]},
                              json={"searchText": f"{artist} {album}", "fileLimit": 10000,
                                    "filterResponses": True, "responseLimit": 500, "searchTimeout": 15000},
                              timeout=20)
        if response.status_code in (401, 403):
            raise HTTPException(502, "slskd rejected the API key. Check that it has read/write access.")
        response.raise_for_status()
        result = response.json()
        return {"ok": True, "message": f"Searching slskd for {artist} — {album}.", "id": result.get("id")}
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, f"Couldn't start the slskd search: {str(exc)[:250] or type(exc).__name__}")


@app.post("/api/slskd/download-album")
def slskd_download_album(body: SlskdSearchIn):
    raise HTTPException(410, "Use Search slskd to choose and download album files manually.")


@app.get("/api/integrations")
def get_integrations():
    settings = read_settings()
    slskd = settings["slskd"]
    return {"slskd": bool(slskd["url"] and slskd["api_key"]), "preview_source": settings["preview_source"]}


# --- Scrobbling: the player reports a song when it starts and once you've heard half of it ---

class ScrobbleIn(BaseModel):
    name: str
    file: str
    kind: Literal["playing_now", "single"]
    listened_at: int | None = None  # when the song started (Unix seconds); for "single"


pending_lock = threading.Lock()


def scrobble_targets(settings):
    """The services to scrobble to: switched on and set up."""
    targets = []
    if settings["scrobble"] and settings["listenbrainz"]["token"]:
        targets.append("listenbrainz")
    if settings["scrobble_koito"] and settings["koito"]["url"] and settings["koito"]["token"]:
        targets.append("koito")
    return targets


def listen_payload(track, listened_at=None):
    """A listen in ListenBrainz's format."""
    info = {"media_player": "Crate", "submission_client": "Crate", "music_service": "youtube.com",
            "origin_url": f"https://www.youtube.com/watch?v={track.get('video_id', '')}"}
    if track.get("seconds"):
        info["duration_ms"] = int(track["seconds"]) * 1000
    if track.get("recording_mbid"):
        info["recording_mbid"] = track["recording_mbid"]
    listen = {"track_metadata": {"artist_name": track["artist"], "track_name": track["title"],
                                 "release_name": track["album"], "additional_info": info}}
    if listened_at:
        listen["listened_at"] = listened_at
    return listen


def koito_base(url):
    """A Koito address without a trailing slash or the /apis/listenbrainz part people sometimes paste.
    Ported from Aurral's normalizeKoitoBaseUrl (github.com/lklynet/aurral, MIT License)."""
    return re.sub(r"/apis/listenbrainz(/1)?/?$", "", url.strip().rstrip("/"), flags=re.I).rstrip("/")


def listen_api(service, settings):
    """(submit-listens base URL, token) for a scrobbling service. Koito speaks ListenBrainz's API."""
    if service == "koito":
        return f"{settings['koito']['url']}/apis/listenbrainz/1", settings["koito"]["token"]
    return LB_API, settings["listenbrainz"]["token"]


def submit_listens(api, token, listen_type, listens):
    r = httpx.post(f"{api}/submit-listens", timeout=20,
                   headers={"Authorization": f"Token {token}"},
                   json={"listen_type": listen_type, "payload": listens})
    r.raise_for_status()


def send_now(service, settings, track, kind, listened_at):
    """Send one listen to one service. Returns True if it went through. A finished listen that
    couldn't be sent for a reason that may pass (the service is down) is queued for later."""
    payload = listen_payload(track, listened_at if kind == "single" else None)
    try:
        submit_listens(*listen_api(service, settings), kind, [payload])
        return True
    except httpx.HTTPError:
        if kind == "single":  # "now playing" is only a live status; not worth keeping
            with pending_lock:
                pending = read_pending()
                pending[service] = (pending.get(service, []) + [payload])[-500:]
                write_pending(pending)
        return False


@app.post("/api/scrobble")
def scrobble(body: ScrobbleIn):
    settings = read_settings()
    targets = scrobble_targets(settings)
    if not targets:
        return {"sent": {}}
    find_pick(body.name)  # a real run name, not a path
    try:
        tracks = json.loads((preview_dir(body.name) / "playlist.json").read_text())["tracks"]
        track = next(t for t in tracks if t["file"] == body.file)
    except (FileNotFoundError, ValueError, KeyError, StopIteration):
        raise HTTPException(404, "No such preview song.")
    now = int(time.time())
    listened_at = min(body.listened_at or now, now)
    sent = {service: send_now(service, settings, track, body.kind, listened_at) for service in targets}
    if body.kind == "single" and any(sent.values()):
        threading.Thread(target=send_pending, daemon=True).start()  # a service is up: catch up
    return {"sent": sent}


def read_pending():
    try:
        pending = json.loads(PENDING_LISTENS.read_text())
    except (FileNotFoundError, ValueError):
        return {}
    return {"listenbrainz": pending} if isinstance(pending, list) else pending  # older format: a list


def write_pending(pending):
    pending = {service: listens for service, listens in pending.items() if listens}
    if pending:
        PENDING_LISTENS.write_text(json.dumps(pending))
    else:
        PENDING_LISTENS.unlink(missing_ok=True)


def send_pending():
    """Send listens a service couldn't take earlier. Quietly keeps them if it's still down."""
    with pending_lock:
        pending = read_pending()
        if not pending:
            return
        settings = read_settings()
        targets = scrobble_targets(settings)
        for service in targets:
            if pending.get(service):
                try:
                    submit_listens(*listen_api(service, settings), "import", pending[service])
                    pending[service] = []
                except httpx.HTTPError:
                    pass
        pending.pop("lastfm", None)  # left over from when Crate scrobbled to Last.fm too
        write_pending(pending)


def retry_pending_listens():
    while True:
        send_pending()
        time.sleep(10 * 60)


# --- Preview playlists: a couple of songs per pick, downloaded to previews/<run>/ ---

def listenbrainz_token():
    return read_settings()["listenbrainz"]["token"]


def preview_dir(name):
    return PREVIEWS / name.removesuffix(".md")


def build_playlist(name):
    """Download a run's preview songs. False if another build is already going."""
    if not playlist_lock.acquire(blocking=False):
        if (state["playlist"] or {}).get("name") == name and not state["playlist"]["total"]:
            state["playlist"] = None  # drop this run's placeholder; another build holds the lock
        return False
    slskd = None
    completed = False
    try:
        path, _ = find_pick(name)
        folder = preview_dir(name)
        resume = None
        with contextlib.suppress(OSError, ValueError):
            previous = json.loads((folder / "playlist.json").read_text())
            if isinstance(previous, dict) and previous.get("state") == "building":
                resume = previous
        if resume is None:
            shutil.rmtree(folder, ignore_errors=True)
        state["playlist"] = {"name": name, "done": 0, "total": 0}
        skip = {key for key, mark in read_marks().items() if mark in ("got", "pass")}
        accounts = read_settings()
        pick_metadata = []
        with contextlib.suppress(OSError, ValueError):
            details = json.loads(path.with_suffix(".json").read_text())
            if isinstance(details, dict):
                pick_metadata = details.get("picks") or []
        if accounts["preview_source"] == "slskd":
            import slskd_client
            cfg = accounts["slskd"]
            slskd = slskd_client.Client(cfg["url"], cfg["api_key"], cfg["downloads_path"])
            slskd.check()
        previews.build(
            path.read_text(), folder, listenbrainz_token(), skip=skip,
            progress=lambda done, total, detail=None: state.update(
                playlist={"name": name, "done": done, "total": total, **(detail or {})}
            ),
            slskd_client=slskd, slskd_quality=accounts["slskd"]["preview_quality"],
            resume=resume, pick_metadata=pick_metadata,
        )
        completed = True
    except Exception as exc:
        folder = preview_dir(name)
        folder.mkdir(parents=True, exist_ok=True)
        manifest = folder / "playlist.json"
        failed = {"tracks": [], "missing": []}
        with contextlib.suppress(OSError, ValueError):
            saved = json.loads(manifest.read_text())
            if isinstance(saved, dict):
                failed.update(saved)
        failed.update(state="failed", error=str(exc)[-500:])
        manifest.write_text(json.dumps(failed))
    finally:
        if slskd:
            slskd.close()
        state["playlist"] = None
        playlist_lock.release()
    if completed:
        fetch_covers(name)
    return True


def fetch_covers(name):
    """Covers for a run's table, ready before it's opened."""
    import previews

    path, _ = find_pick(name)
    for artist, album in previews.parse_picks(path.read_text()):
        with contextlib.suppress(Exception):
            album_art(artist, album)


def remove_playlist(name):
    shutil.rmtree(preview_dir(name), ignore_errors=True)


@app.get("/")
def index():
    return FileResponse(BASE / "index.html")


@app.get("/settings")
def settings():
    return FileResponse(BASE / "settings.html")


ICONS = {"icon.svg": "image/svg+xml", "apple-touch-icon.png": "image/png"}  # the PNG is icon.svg at 180×180


@app.get("/apple-touch-icon.png")  # iOS also looks here on its own when adding to the home screen
@app.get("/icons/{file}")
def icon(file: str = "apple-touch-icon.png"):
    if file not in ICONS:
        raise HTTPException(404, "No such icon.")
    return FileResponse(BASE / "icons" / file, media_type=ICONS[file],
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/state")
def get_state():
    return {**state, "previews": read_settings()["previews"]}


def try_start_run():
    """Start a run in the background. False if one is already going."""
    with lock:
        if state["running"] or dry["running"]:
            return False
        state.update(running=True, started=time.time(), error=None)
    threading.Thread(target=run_picks, daemon=True).start()
    return True


@app.post("/api/run", status_code=202)
def start_run():
    if not try_start_run():
        raise HTTPException(409, "A run is already in progress.")
    return state


# --- Schedule: automatic runs on chosen weekdays at a set time (server's local time) ---

class ScheduleIn(BaseModel):
    enabled: bool
    days: list[int]
    time: str


def read_schedule():
    try:
        return ScheduleIn(**json.loads(SCHEDULE.read_text()))
    except (FileNotFoundError, ValueError, TypeError):
        return ScheduleIn(enabled=False, days=[0], time="07:00")


def next_run(sched, now=None):
    if not sched.enabled or not sched.days:
        return None
    now = now or datetime.now()
    hour, minute = map(int, sched.time.split(":"))
    for ahead in range(8):
        when = (now + timedelta(days=ahead)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        if when.weekday() in sched.days and when > now:
            return when


def scheduler():
    fired = None    # the minute we last started a run for, so each slot runs once
    waiting = None  # when a due run started waiting for a dry run to finish
    while True:
        now = datetime.now()
        sched = read_schedule()
        slot = now.strftime("%Y-%m-%d %H:%M")
        if (sched.enabled and now.weekday() in sched.days
                and now.strftime("%H:%M") == sched.time and slot != fired):
            fired, waiting = slot, now
        if waiting:
            # A real run already going counts; a dry run is waited out, for up to half an hour.
            if state["running"] or try_start_run() or now - waiting > timedelta(minutes=30):
                waiting = None
        time.sleep(20)


@app.get("/api/schedule")
def get_schedule():
    sched = read_schedule()
    when = next_run(sched)
    return {**sched.model_dump(), "next": when.isoformat(timespec="minutes") if when else None}


@app.put("/api/schedule")
def put_schedule(body: ScheduleIn):
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", body.time):
        raise HTTPException(400, "Time must be HH:MM, 24-hour.")
    days = sorted(set(body.days))
    if any(d not in range(7) for d in days):
        raise HTTPException(400, "Days must be 0 (Monday) to 6 (Sunday).")
    if body.enabled and not days:
        raise HTTPException(400, "Pick at least one day.")
    body.days = days
    tmp = SCHEDULE.with_suffix(".tmp")
    tmp.write_text(json.dumps(body.model_dump(), indent=1))
    tmp.replace(SCHEDULE)
    return get_schedule()


class PromptIn(BaseModel):
    text: str


@app.get("/api/prompt")
def get_prompt():
    return {"text": read_prompt()}


@app.put("/api/prompt")
def put_prompt(body: PromptIn):
    if not body.text.strip():
        raise HTTPException(400, "The prompt can't be empty.")
    PROMPT.write_text(body.text)
    return {"ok": True}


def read_marks():
    try:
        return json.loads(MARKS.read_text())
    except FileNotFoundError:
        pass
    except ValueError:
        return {}
    try:  # carry over checks saved in the older got.json format
        return {key: "got" for key in json.loads(OLD_GOT.read_text())}
    except (FileNotFoundError, ValueError):
        return {}


class MarkIn(BaseModel):
    key: str
    mark: Literal["got", "love", "want", "pass"] | None


@app.get("/api/marks")
def get_marks():
    return read_marks()


@app.put("/api/marks")
def put_mark(body: MarkIn):
    with lock:
        marks = read_marks()
        if body.mark:
            marks[body.key] = body.mark
        else:
            marks.pop(body.key, None)
        tmp = MARKS.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(sorted(marks.items())), indent=1))
        tmp.replace(MARKS)
    return {"ok": True}


@app.get("/api/picks")
def list_picks():
    return {
        "active": [p.name for p in pick_files()],
        "archived": [p.name for p in pick_files(ARCHIVE)],
    }


@app.get("/api/search-index")
def search_index():
    """Every run's text, for searching across all picks in the page."""
    return [
        {"name": p.name, "archived": p.parent == ARCHIVE, "text": p.read_text()}
        for p in all_pick_files()
    ]


@app.get("/api/picks/{name}", response_class=PlainTextResponse)
def get_pick(name: str):
    return find_pick(name)[0].read_text()


def move_sidecar(path, folder):
    """A run's .json sidecar (seeds and shortlist) goes wherever its .md goes."""
    sidecar = path.with_suffix(".json")
    if sidecar.exists():
        sidecar.replace(folder / sidecar.name)


@app.post("/api/picks/{name}/archive")
def archive_pick(name: str):
    path, archived = find_pick(name)
    if not archived:
        path.replace(ARCHIVE / name)
        move_sidecar(path, ARCHIVE)
        remove_playlist(name)
    return {"ok": True}


@app.post("/api/picks/{name}/restore")
def restore_pick(name: str):
    path, archived = find_pick(name)
    if archived:
        path.replace(PICKS / name)
        move_sidecar(path, PICKS)
    return {"ok": True}


@app.delete("/api/picks/{name}")
def delete_pick(name: str):
    """Permanently delete an archived run. Marks on its albums are kept."""
    path, archived = find_pick(name)
    if not archived:
        raise HTTPException(409, "Archive this run before deleting it.")
    path.unlink()
    path.with_suffix(".json").unlink(missing_ok=True)
    remove_playlist(name)
    return {"ok": True}


@app.get("/api/picks/{name}/playlist")
def get_playlist(name: str):
    find_pick(name)
    building = state["playlist"] if (state["playlist"] or {}).get("name") == name else None
    try:
        playlist = json.loads((preview_dir(name) / "playlist.json").read_text())
    except (FileNotFoundError, ValueError):
        playlist = {"state": "building" if building else "none", "tracks": [], "missing": []}
    if building:
        playlist.update(state="building", progress=building)
    elif playlist.get("state") == "building":
        playlist.update(state="failed", error="Crate restarted before this playlist finished. Continue the playlist to download the remaining songs.",
                        interrupted=True)
    for track in playlist.get("tracks", []):
        file = track.get("file", "")
        if PREVIEW_FILE.fullmatch(file):
            with contextlib.suppress(OSError):
                stat = (preview_dir(name) / file).stat()
                track["version"] = f"{stat.st_mtime_ns}-{stat.st_size}"
    return playlist


@app.post("/api/picks/{name}/playlist", status_code=202)
def make_playlist(name: str):
    find_pick(name)
    if not read_settings()["previews"]:
        raise HTTPException(409, "Preview downloads are turned off in Settings.")
    if state["playlist"] or playlist_lock.locked():
        raise HTTPException(409, "Another playlist is being made. Try again when it's done.")
    state["playlist"] = {"name": name, "done": 0, "total": 0}
    threading.Thread(target=build_playlist, args=(name,), daemon=True).start()
    return {"ok": True}


NO_ART_RETRY = 24 * 3600  # look again for covers that weren't found after a day (thumbnails may still be coming)


def known_art(artist, album):
    """A cover URL a preview playlist already found for this album (from ListenBrainz), or None."""
    key = f"{artist}|{album}".lower()
    for manifest in PREVIEWS.glob("*/playlist.json"):
        with contextlib.suppress(OSError, ValueError):
            for t in json.loads(manifest.read_text()).get("tracks", []):
                if f"{t['artist']}|{t['album']}".lower() == key and "coverartarchive.org" in (t.get("art") or ""):
                    return t["art"]
    return None


def album_art(artist, album):
    """The cached cover file for an album, downloading it the first time. None if there isn't one."""
    import previews

    name = hashlib.sha1(f"{previews.fold(artist)}|{previews.bare(album)}".encode()).hexdigest()
    jpg, none = ART / f"{name}.jpg", ART / f"{name}.none"
    if jpg.exists():
        return jpg
    if none.exists() and time.time() - none.stat().st_mtime < NO_ART_RETRY:
        return None
    with art_lock:
        if jpg.exists():  # another request fetched it while this one waited
            return jpg
        lookup = previews.Lookup(None)
        try:
            return fetch_art(lookup, artist, album, jpg, none)
        finally:
            lookup.http.close()


def fetch_art(lookup, artist, album, jpg, none):
    """Try Cover Art Archive (through MusicBrainz), then Discogs. Saves the first image that downloads."""
    import previews

    busy = False  # a source failed in a way that may pass, so don't mark the album as having no cover

    def caa_urls():
        nonlocal busy
        if url := known_art(artist, album):
            yield url
        q = lambda text: text.replace('"', "")
        found = lookup.mb("release-group", query=f'releasegroup:"{q(album)}" AND artist:"{q(artist)}"', limit=25)
        if found is None:  # MusicBrainz kept answering "busy"
            busy = True
            return
        for g in found.get("release-groups", []):
            if previews.bare(g["title"]) == previews.bare(album) and any(
                    previews.fold(artist) in (previews.fold(c.get("name")), previews.fold(c.get("artist", {}).get("name")))
                    for c in g.get("artist-credit", []) if isinstance(c, dict)):
                yield f"https://coverartarchive.org/release-group/{g['id']}/front-250"
                return

    def discogs_urls():
        nonlocal busy
        token = read_settings()["discogs"]["token"]
        if not token:
            return
        want = previews.bare(f"{artist} {album}")  # Discogs titles are "Artist - Album"; bare() drops its "(2)"s
        for kind in ("master", "release"):
            r = lookup.http.get(f"{DISCOGS_API}/database/search", headers={"Authorization": f"Discogs token={token}"},
                                params={"type": kind, "artist": artist, "release_title": album, "per_page": 10})
            if r.status_code != 200:
                busy = True
                return
            for hit in r.json().get("results", []):
                image = hit.get("cover_image") or ""
                if previews.bare(hit.get("title")) == want and image and not image.endswith("spacer.gif"):
                    yield image
                    return

    for source in (caa_urls, discogs_urls):
        try:
            for url in source():
                resp = lookup.http.get(url)  # follows Cover Art Archive's redirects to archive.org
                if resp.status_code == 200 and resp.headers.get("content-type", "").startswith("image/"):
                    ART.mkdir(exist_ok=True)
                    tmp = jpg.with_suffix(".tmp")
                    tmp.write_bytes(resp.content)
                    tmp.replace(jpg)
                    none.unlink(missing_ok=True)
                    return jpg
                busy = busy or resp.status_code != 404
        except httpx.HTTPError:
            busy = True
    if not busy:  # every source answered and none had a cover
        ART.mkdir(exist_ok=True)
        none.touch()
    return None


@app.get("/api/art")
def get_art(artist: str, album: str):
    try:
        path = album_art(artist, album)
    except httpx.HTTPError:
        path = None
    if not path:
        raise HTTPException(404, "No cover found.")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=604800"})


PREVIEW_FILE = re.compile(r"\d{2}\.(webm|m4a|mp4|opus|ogg|mp3|aac|flac|wav)")


@app.get("/api/previews/{name}/{file}")
def get_preview(name: str, file: str):
    find_pick(name)
    path = preview_dir(name) / file
    if not PREVIEW_FILE.fullmatch(file) or not path.exists():
        raise HTTPException(404, "No such preview.")
    media = {"webm": "audio/webm", "m4a": "audio/mp4", "mp4": "audio/mp4", "opus": "audio/ogg", "ogg": "audio/ogg",
             "mp3": "audio/mpeg", "aac": "audio/aac", "flac": "audio/flac", "wav": "audio/wav"}
    return FileResponse(path, media_type=media[path.suffix[1:]], headers={"Cache-Control": "no-store"})


def normalize_previews():
    """Even out the loudness of songs in playlists made before Crate did it on import."""
    if not shutil.which("rsgain") or not PREVIEWS.is_dir():
        return
    for folder in sorted(PREVIEWS.iterdir()):
        if not folder.is_dir():
            continue
        with playlist_lock:  # never alongside a build writing the same playlist.json
            with contextlib.suppress(Exception):
                if measured := previews.normalize(folder):
                    print(f"Evened out loudness for {measured} preview songs in {folder.name}")


if __name__ == "__main__":
    threading.Thread(target=normalize_previews, daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    threading.Thread(target=retry_pending_listens, daemon=True).start()
    uvicorn.run(app, host="0.0.0.0", port=PORT)
