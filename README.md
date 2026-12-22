# Crate

A small self-hosted web page that suggests albums you probably haven't heard, based on what you've been listening to.

![Crate showing a table of sample album picks, with Boris marked Got (green), Low loved and Khruangbin passed (grey). Slint is highlighted in blue while its preview plays. The side column has search and the preview playlist with album covers, and the player bar along the bottom is playing Slint's Breadcrumb Trail](docs/screenshot-playlist.png)

Press **Dig up new picks** and Crate starts from a rotating handful of artists in your listening history on [ListenBrainz](https://listenbrainz.org/) or [Koito](https://koito.io), finds their neighbours, skips anything in your [Navidrome](https://www.navidrome.org/) library or suggested before, and builds a shortlist of real albums. An AI model (any OpenAI-compatible API, such as [OpenRouter](https://openrouter.ai), with your own key, or [Claude Code](https://claude.com/claude-code) on your server) chooses 10 from the shortlist and says why each one fits. You can also run Crate with no model at all. Each pick has a Bandcamp search link, and a preview playlist or a YouTube search link so you can hear it.

Every list mixes three kinds of pick:

- **Close matches** (5): albums by artists near the ones you play.
- **Deep cuts** (3): small artists, with few ListenBrainz listeners, and overlooked albums by artists you play a lot.
- **Wildcards** (2): a random draw from further out, so each list has some surprises.

See [How picks are chosen](#how-picks-are-chosen).

Then mark each pick:

- **Got**: you picked it up. The row turns green.
- **♥**: it really stood out. The row is highlighted.
- **Want**: you'd like to pick it up later. The row turns amber and the album goes on your wishlist.
- **Pass**: you previewed it and it's not for you. The row turns grey.

Press **Wishlist** next to Settings (or under **Wishlist** in the sidebar) to see every album you've marked Want, from all your lists. Press **Got** on one once you've picked it up and it leaves the wishlist. If you connect [slskd](https://github.com/slskd/slskd), each pick gets **Search slskd** to start a search you can review and download from manually.

Your marks are fed back into every future run. Loved albums count most, Got and Want albums count as liked, and passed albums are a mild "less of this" hint. An album is never suggested twice, and artists from the last 12 runs are left out too.

Each list also gets a **preview playlist**: after a run, Crate downloads the 2 most popular songs from each album and plays them in a player at the bottom of the page. Choose YouTube or slskd as the source under **Settings → Preview playlists**. Press **▶ Play all** under **Playlist** in the sidebar for all of them, **▶ Play** on a row for one album, or a song in the playlist to start there, and mark albums as you listen. Albums you've marked Got or Pass are skipped. The player works with your computer's media keys and media controls. See [Preview playlists](#preview-playlists).

On a phone, the playlist comes first and the picks turn into cards. On an iPhone, Safari's **Share → Add to Home Screen** gives Crate its own icon.

<p align="center"><img src="docs/screenshot-phone.png" width="320" alt="Crate on an iPhone: the Dig up new picks button, then the preview playlist with album covers, Slint's Breadcrumb Trail highlighted as playing, and the player along the bottom"></p>

Use **Search** in the sidebar to find a pick across all your lists, by artist, album, year or any word in the description.

To tidy up the sidebar, open a list and press **Archive this list**. Archived lists move to a collapsed "Archived" section, still show up in searches, and still count as suggested, so they won't come back. From there you can **Restore** a list or **Delete** it permanently. Deleting a list keeps your Got, ♥, Want and Pass marks.

To get new picks without pressing the button, open **Settings** (under the button) and set the **Schedule**: pick the days and a time, and Crate digs up picks on its own while it's running. Times use the server's clock.

## How it works

- `app.py`: a FastAPI server that serves the page, stores your prompt, marks and schedule, and starts each run, either when you press the button or on schedule. Each run is saved to `picks/YYYY-MM-DD_HHMM.md`, with a `.json` file next to it holding the run's seeds and shortlist. Archived lists move to `picks/archive/`.
- `discover.py`: finds the candidates (see below).
- `previews.py`: builds each list's preview playlist with [yt-dlp](https://github.com/yt-dlp/yt-dlp) (see below).
- `index.html`: the picks page, and `settings.html`: the prompt, schedule, model, accounts and dry run. Plain HTML with no build step.
- `listenbrainz_mcp.py` and `.mcp.example.json`: not used by Crate itself. They're MCP servers for your own Claude Code sessions in this folder, if you want to dig through your listening by hand.

The model gets no tools: everything it needs is in its prompt, and it can only choose albums from the shortlist. Crate writes the table itself, so album titles and years always come from ListenBrainz or MusicBrainz, never from the model's memory.

## How picks are chosen

1. **Seeds.** From your ListenBrainz or Koito history (your choice in Settings), Crate draws 11 artists: 3 you've played this month or quarter, 3 from picks you marked ♥, Got or Want, 3 from your all-time top 30 and 2 from further down your all-time list. The draw is weighted but random, and a seed sits out the next 2 runs, so each run starts somewhere new. When ListenBrainz knows no similar artists for a seed, a stand-in from the same group takes its place.
2. **Neighbours.** ListenBrainz's similar artists for each seed (this part needs no ListenBrainz account). Crate then takes a few of the lesser-known neighbours and adds *their* neighbours too. That second step is where most deep cuts come from.
3. **Filters.** Out go artists you already listen to, own or marked, artists from the last 12 runs, albums in your Navidrome library, and every album suggested before.
4. **Slots.** Candidates are taken from each seed's neighbours in turn, so one corner of your taste doesn't crowd out the rest, and no more than 3 shortlist albums come from the same seed. Deep cuts are artists in the bottom quarter of the candidates by listeners (and never more than 8,000). Overlooked albums are albums you haven't played by artists in your top 80, skipping each artist's best-known album.
5. **Choosing.** The model gets about 30 candidates, your prompt and your marks, and chooses 5 close matches, 3 deep cuts and 2 wildcards. If the model step fails, or with **No model** chosen in Settings, Crate takes the top of each slot and writes a short reason itself.

The numbers are at the top of `discover.py`.

## Requirements

- [uv](https://docs.astral.sh/uv/) (installs the Python dependencies automatically), or Docker
- Node.js, for yt-dlp, which uses it to get past YouTube's JavaScript checks when downloading previews (the Docker image includes it)
- Your listening history in one of:
  - A free [ListenBrainz](https://listenbrainz.org/) account, with its token (on your [ListenBrainz settings page](https://listenbrainz.org/settings/)). Navidrome can scrobble to ListenBrainz (turn it on under Personal in its web UI), and ListenBrainz can [import your Last.fm history](https://listenbrainz.org/settings/import/). New accounts and fresh imports can take a day or so before stats appear.
  - A self-hosted [Koito](https://koito.io) server and an API key from it (Koito: Settings → API Keys). Koito can import from Last.fm, ListenBrainz, Maloja and Spotify. Adding a token from a free ListenBrainz account too is worth it: without one, Crate can't rank an artist's albums by popularity, so it takes them from MusicBrainz instead, which is slower.
- Optional: a Navidrome server, so Crate skips albums you own
- Optional: [slskd](https://github.com/slskd/slskd), to source preview tracks or search for an album from a pick
- Optional, for the model step: an API key for any OpenAI-compatible provider (e.g. [OpenRouter](https://openrouter.ai/keys)), a local model server, or [Claude Code](https://claude.com/claude-code)

## Setup

**With Docker:**

```sh
git clone https://github.com/bross84/crate.git
cd crate
cp docker-compose.example.yml docker-compose.yml
docker compose up -d --build
```

Then open the page, go to **Settings → Model**, and enter an API key and model (see [Choosing a model](#choosing-a-model)). Your picks, marks, settings, previews and covers go in `./data`. Set `TZ` in the compose file so the schedule uses your clock. The container checks for a newer yt-dlp each time it starts.

To use Claude Code in the container instead, build with `--build-arg INSTALL_CLAUDE=true`, choose **Claude Code** under Settings → Model, and pass `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`) in the compose file's environment.

**Without Docker:**

```sh
git clone https://github.com/bross84/crate.git
cd crate
# Optional: cp .env.example .env && $EDITOR .env   (see "Choosing a model")
uv run --upgrade-package yt-dlp app.py
```

To keep it running in the background, see `crate.service.example` for a systemd user service. Personal files go in the project folder, or in `CRATE_DATA` if you set it.

Open <http://localhost:8095> and go to **Settings** (under the button):

1. Under **Model and accounts**, set up the model (see [Choosing a model](#choosing-a-model)), choose where picks start from (ListenBrainz or Koito) and enter that account, and optionally your Navidrome login and a Discogs token. Press **Test** on each, then **Save**. Everything is saved in `settings.json` (readable only by you), and keys, tokens and passwords aren't shown on the page again.
2. Edit the prompt if you like and press **Save prompt**. It's your taste notes for the model; it starts from `prompt.example.md` and is saved to `prompt.md`.
3. Optionally, press **Start dry run** at the bottom to see what a run would pick, without saving anything.

Album covers in the picks and the playlist come from the Cover Art Archive (MusicBrainz). When it has none, Crate tries Discogs if you've saved a personal access token, which you can generate on your [Discogs developer settings](https://www.discogs.com/settings/developers) page. Crate downloads each cover once and keeps it in `art/`.

To use slskd, see [slskd downloads](#slskd-downloads) for the shared-folder setup, then add its web address and a read/write API key under **Settings → Connections → slskd**. Set the playlist quality preset under **Settings → Quality** and save it there; test slskd and save its account details under **Connections**.

Crate has to be running for scheduled runs to happen.

## Choosing a model

Pick the model under **Settings → Model**, and press **Test** to check it. To see what a full run would pick with your settings, use **Dry run** at the bottom of Settings: it runs the whole process and shows the picks and the songs each preview playlist would start from, without saving a list, downloading anything or counting toward what's been suggested.

- **OpenAI-compatible API** (the default): OpenRouter, OpenAI, Ollama, LM Studio or anything else that speaks the OpenAI chat API. Enter the API address (OpenRouter's, `https://openrouter.ai/api/v1`, if you leave it blank), your key, and a model. The model box lists what the provider offers. A run is a single request with no tool calls: with OpenRouter and `anthropic/claude-haiku-5.5` it costs well under a cent, and small local models handle it too.
- **Claude Code:** uses the `claude` command and its login on the server. Leave the model blank for Claude Code's default, or enter one like `claude-haiku-5-5`. To bill an Anthropic API key instead of a Claude subscription, set `ANTHROPIC_API_KEY` in Crate's environment.
- **No model:** Crate takes the top of each slot itself, with short reasons like "Close to Rorcal and Cult of Luna (post-metal, sludge metal)".

The key is saved in `settings.json` with your other accounts and never shown on the page again. `CRATE_BACKEND`, `CRATE_BASE_URL`, `CRATE_API_KEY`, `CRATE_MODEL` and `CRATE_CLAUDE_MODEL` (in the environment or a `.env` file, see `.env.example`) are used for anything left blank in Settings.

## Preview playlists

After each run, Crate makes a playlist of a couple of songs per pick, so you can hear them without leaving the page. Under **Settings → Preview playlists**, choose **YouTube (yt-dlp)** or **slskd** as the track source. With slskd, Crate searches for each selected song, downloads one matching track, and moves it into Crate's temporary playlist folder. The default **Lossy, up to 320 kbps** preset avoids large FLAC preview files; **Best available, including FLAC** is also available.

1. Crate ranks songs by ListenBrainz listen counts using the artist IDs saved with your picks. When there are too few ranked songs, it ranks the album's MusicBrainz tracklist by recording listen counts or YouTube views. If metadata lookups fail, slskd can supply the album's tracklist. Generic intros, outros, interludes and alternate versions are excluded from preview selection.
2. With YouTube selected, yt-dlp finds each song, skipping live versions, covers and videos whose length doesn't match the album version, and downloads only the audio (Opus or AAC, about 130 kbps). With slskd selected, Crate searches for that track and prefers peers with available upload slots within the configured quality preset. Preview transfers that fail, queue for 20 seconds, or stall for 25 seconds are retried with another peer. Crate limits each song to four peers and a 90-second retry budget, then continues with the next track.
3. The audio and a `playlist.json` go in `previews/<run>/`. Nothing is added to Navidrome.
4. Crate evens out the loudness of each song as it arrives. [rsgain](https://github.com/complexlogic/rsgain) measures it (EBU R128, true peak), and [ffmpeg](https://ffmpeg.org) rewrites it at -14 LUFS, the level Spotify and YouTube play at, with a limiter that keeps boosted songs under -1 dB true peak. This changes the audio itself, so it works in any player, including on an iPhone with the screen locked. MP3s are re-encoded at VBR V0, AAC at 256 kbps and Opus at 160 kbps; FLAC stays lossless. YouTube WebM audio is converted to Opus first, since rsgain can't read WebM. rsgain then writes ReplayGain 2.0 tags (-18 LUFS reference) to the result. The Docker image includes both (rsgain on x86-64 only); without them, songs keep their original loudness. When Crate starts, it evens out songs in earlier playlists that haven't been done yet.

To turn downloads off, untick **Download preview songs after each run** under **Settings → Preview playlists**. Runs then skip yt-dlp entirely, each pick gets a YouTube search link in place of **▶ Play**, and playlists already made are kept. With downloads on, the YouTube link only shows for albums no previews were found for.

A playlist takes a few minutes to build, and the page shows songs as they arrive. Archiving or deleting a list deletes its previews. **Make playlist** above a list builds one again. YouTube previews take about 3–5 MB a song; slskd preview files are moved out of its downloads folder after Crate receives them.

## slskd downloads

Crate offers two separate slskd actions:

- **Playlist tracks** are short term preview files. Choose slskd as the playlist source and set the preview quality preset. Crate downloads only the individual tracks selected for the playlist, then moves them from the temporary `Crate Previews` folder into its own `previews/` data folder. If your music library scans all of slskd's downloads, exclude `Crate Previews` so it doesn't pick up a track during this brief handoff.
- **Search slskd** starts an album search in slskd so you can choose the files and download the album manually. Crate leaves these searches available for review and removes the searches and temporary folders used for its automatic previews.

For playlist tracks, Crate must be able to read and move completed files. Mount the same host downloads folder into both Docker containers at the same container path (`/app/downloads`, as in Aurral). In a `.env` file next to Crate's compose file, set `SLSKD_DOWNLOADS_PATH` to that host folder; it appears inside Crate as `/app/downloads`. For example:

```sh
SLSKD_DOWNLOADS_PATH=/srv/slskd/downloads
```

Then mount that same host folder into slskd at `/app/downloads` (for example, `/srv/slskd/downloads:/app/downloads` in slskd's compose file), and set **Shared slskd folder path inside Crate** to `/app/downloads`. This setting only tells Crate where the shared folder is mounted; it does not change slskd's configured download path. Ensure your local Crate compose file includes the volume mapping shown in `docker-compose.example.yml`. The default bind path `./slskd-downloads` is only a placeholder unless slskd uses that same host folder.

Manual album searches do not need the shared folder mounted into Crate. Open slskd after pressing **Search slskd** and choose the files you want to download.

YouTube changes often, and an old yt-dlp stops working. The Docker image and `crate.service.example` both check for a newer yt-dlp every time Crate starts (`uv run --upgrade-package yt-dlp app.py`); do the same if you start Crate by hand.

**Scrobbling.** The player scrobbles what you hear to ListenBrainz and Koito, whichever you've set up (each has an on/off switch under **Accounts** in Settings). The song shows as playing now when it starts, and a listen is recorded once you've heard half of it or 4 minutes, whichever comes first. Listens are sent by Crate's server, so your tokens never reach the browser. If a service is down, listens are kept in `listens.pending.json` and retried every 10 minutes, with the time you actually heard them. Keep in mind that scrobbled previews become part of the listening history future picks are based on.

Matching isn't perfect: now and then a song is the wrong version or the wrong band.

## Settings

Near the top of `app.py`:

| Setting | Default | What it does |
|---|---|---|
| `PORT` | `8095` | The port the page is served on |
| `HISTORY_RUNS` | `12` | Artists from this many recent runs aren't suggested again (albums never are) |
| `TIMEOUT_SECONDS` | `900` | How long a run can take before it's stopped |
| `SONGS_PER_ALBUM` (in `previews.py`) | `2` | How many songs per pick go in the preview playlist |

The server listens on all network interfaces and has no login: anyone who can open the page can run picks and change your settings and accounts (though not read your saved keys, tokens or passwords). Run it on a trusted network, or put it behind a reverse proxy with authentication.

## Your data stays local

These files hold credentials or personal listening data. They're git-ignored and never committed:
`settings.json`, `.env`, `prompt.md`, `marks.json`, `schedule.json`, `listens.pending.json`, `cache.json`, `picks/`, `previews/`, `art/`, and `data/` when you run Crate in Docker.

What leaves your server: Crate reads your listening stats from ListenBrainz or Koito and looks artists and albums up on ListenBrainz and MusicBrainz. The model step sends the shortlist, your prompt and the albums you've marked to the model provider you choose (nothing with a local model, or with No model). Preview lookups use YouTube or slskd, depending on your selected source; slskd searches are sent to the Soulseek network.

## Credits

Parts of Crate are based on [Aurral](https://github.com/lklynet/aurral) by lklynet (MIT License):

- The Koito connector follows Aurral's: the endpoints it calls, the `Token` API-key header, and the address cleanup that strips a pasted `/apis/listenbrainz` path (`koito_base()` in `app.py` is a port of Aurral's `normalizeKoitoBaseUrl`).
- The ideas behind `discover.py`'s seed selection come from Aurral's recommendation pipeline: mixing seeds from liked artists and listening history, and adding a second hop through lesser-known similar artists to reach deeper cuts. Crate's code is its own, written in Python.
