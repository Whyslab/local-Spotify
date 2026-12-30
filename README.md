# 🎵 local-Spotify

*[Русская версия](README.ru.md)*

[![CI](https://github.com/Whyslab/local-Spotify/actions/workflows/ci.yml/badge.svg)](https://github.com/Whyslab/local-Spotify/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](adder/requirements.txt)

**A self-hosted music library: drop in a YouTube link, get back a tagged track with cover art in a personal library you can stream to your phone through the project's own web player.**

`local-Spotify` is a small home-network service. It pulls audio from YouTube, normalises it into a consistent shape — clean filenames, ID3/MP4 tags, HD cover art — and files it into a library that the service itself streams. On a phone it behaves like your own Spotify: the player in `web/` runs as a home-screen shortcut on an iPhone or in a laptop browser, with its own queue, shuffles, radio, DJ transitions and offline downloads.

It is not built to be a public SaaS or to work around YouTube's restrictions — it is a tool for one person or household on a trusted network.

---

## Contents

* [Features](#-features)
* [Architecture](#️-architecture)
* [Quick start](#-quick-start)
* [Configuration](#️-configuration)
* [API](#-api)
* [Production: systemd](#-production-systemd)
* [Tests](#-tests)
* [Troubleshooting](#-troubleshooting)
* [Security](#-security)
* [Project layout](#-project-layout)
* [Limitations](#️-limitations)
* [Roadmap](#️-roadmap)
* [Licence](#-licence)

---

## ✨ Features

* **Add music by link** — POST a list of YouTube URLs; the service handles the rest.
* **Background queue with multiple workers** — downloads run in parallel (`MAX_WORKERS`) and never block the API.
* **Studio recording instead of the clip** — a link to a clip (or to a video titled «Official Video») is downloaded as the studio recording of the same song from YouTube Music: no clip sound or inserts, and with the swearing when the recording has an explicit version (the clean one is not taken then). Other people's uploads are downloaded as sent. Playlist import, «Whole artist», radio and search look for the studio recording first too. `scripts/studio_audit.py` checks the existing library.
* **Automatic metadata cleanup** — `Song (Official Video) [4K]` becomes a clean `Artist / Song`, while genuine variants like `(Live)` or `(Remix)` are preserved in the tags.
* **Fades** — track changes can fade out and in over 3 or 6 seconds, or blend beat to beat «как диджей» (on an iPhone only where the page can set volume, iOS 26). The sleep timer was removed on 2026-11-15.
* **DJ transitions** (laptop; iPhone where the page sets the volume) — with «Как диджей» chosen, the service mixes the end of one track into the start of the next, like a DJ: matched tempo where the tempos are close, the outgoing track fading over the incoming one's intro, or a quick cut when the singing starts at once. The mix is made ahead of time on the server (`scripts/render_transition.py`, needs the analysis packages) and the player switches to it and back sample for sample. Album neighbours, tracks from outside the library and short tracks keep the plain fade.
* **Even loudness (ReplayGain)** — every track is measured with ffmpeg (EBU R 128) and tagged; the player applies ReplayGain so everything plays at the same level, and on an iPhone the gain is also written into the Opus stream header. Quiet passages — mostly intros — are additionally lifted by up to 6 dB while they play («Ровная громкость», a switch under «Настройки»): the server measures each track second by second once, the files stay untouched, and the loud parts sound exactly as before.
* **Headphone correction** — «Поправка под наушники» under «Настройки» evens out the sound of the headphones themselves with filters in the page (`web/eq.js`): Logitech G435 (AutoEq, from RTINGS measurements) or AirPods 5 (fitted to unheardlab's). The choice is per device — a computer starts with the G435, an iPhone with the AirPods, other devices with none; switch it off for speakers. The files stay untouched.
* **Sound check** — every new file is measured: a cut top, mono instead of stereo, a second lossy encode. For a bad one the service looks for the same recording on YouTube, compares it in 0.15-second windows and by tone, and swaps it in only when it is proven the same and better (the old sound is kept, «⋯» → «Откатить замену»); otherwise it says so under «Настройки» → «Фонотека» and looks again in a month. What was in the library before the check is measured too, but searched for only on request (`adder/soundcheck.py`).
* **Uncensored, in one place** — words muted in a track are found by itself (synced lyrics, a comparison with other versions, a nightly speech-recognition pass) and shown on one screen, «Без цензуры»: what can be fixed, what needs your ear, what was not found. A clean version is looked for on YouTube Music, YouTube and SoundCloud; when the clean one sounds worse or is sped up, only the missing word is put into your file and the rest of the sound stays. «Исправить всё» fixes everything proven, «Вернуть» brings the old sound back; a switch lets the service fix proven tracks by itself (off by default).
* **Real album data** — album, track number, release date and every credited artist come from Deezer, and from MusicBrainz (with the Cover Art Archive) when Deezer does not know the track; only when both miss is a track filed as its own single.
* **HD cover art** — iTunes Search API with a fallback to the YouTube thumbnail; a separate script (`fix_covers.py`) backfills missing artwork afterwards via iTunes → Deezer, and replaces a cover that is not a real JPEG or PNG (or re-encodes it when nothing is found).
* **Content-based deduplication** — each track is hashed (SHA-256) and compared against what is already in the library, rather than matched on filename.
* **Retry with exponential backoff** — transient network and download failures are retried automatically; permanent ones are not.
* **Graceful shutdown and recovery** — `SIGTERM` stops workers cleanly, including child `yt-dlp`/`ffmpeg` processes, and unfinished tasks survive a service restart.
* **File integrity checks** — every M4A is validated before and after tags are written, so corrupt files never reach the library.
* **Resource limits** — caps on queue size, links per request, and free disk space required before a download starts.
* **Bearer-token auth on the API**; without a token the health check answers only whether the service is up.
* **Web interface** — a minimal single-page UI for adding links and watching the queue (`web/`).
* **Playlists as files** — every playlist is an `.m3u` in the library root, edited by rewriting it.
* **Reordering that survives duplicates** — a line is identified by its index, not its path. `Monday.m3u` holds nineteen tracks that appear twice.
* **Concurrent edits are refused, not merged** — every read hands out a hash of the file and every write must present it; a stale edit gets `409` instead of quietly overwriting a newer one.
* **Playlist covers** — stored as files by the service (`adder/covers.py`) and shown in the player. The type is decided by the bytes, not by the file name.
* **A player** — the same page in two widths, with playback served through short-lived signed URLs, so an `<audio>` element can seek without the API token ever entering a URL.
* **Play journal** — a log of plays, not just a counter: it records track, time, how far it got and whether it was skipped.
* **Queue, ♥ and playlist views in the player** — «Play next» and «Add to queue»; the queue can be edited (remove, drag, «Shuffle again») and survives a restart. On the phone the mini-player swipes to the next or previous track, and the lock screen offers previous/next. ♥ puts a track into the Monday playlist. A playlist can be shown by title, artist, album or length, in either direction (⇅), or only what is downloaded; the playlist file itself does not change. «Stats» and the «Recently heard» shelf are counted from the play journal. A playlist kept on the phone downloads what is new in it by itself while the player is open; «Стоп», or taking a track off the phone, holds that back.
* **Shuffling that has a shape** — the library has no genre or BPM tags at all, so `scripts/analyze_audio.py` measures tempo, energy, brightness and key from the audio itself, and queues are walked rather than sampled: neighbours are close in tempo, the same artist does not follow itself, and a track heard recently is unlikely to come back. Both shuffles keep a score per track (`adder/taste.py`): a skip in the first 30 seconds is a strong penalty, a later skip a weak one, removing a track from the queue a penalty, hearing it through a reward; plays in order count too, the artist is never blamed, and everything is forgiven over about two months. In the plain shuffle the score moves a track earlier or later in its round (an early skip and a removal act at once, the rest from the next round or «Shuffle again»); in the smart one it is the track's weight (checked against the journal by `scripts/backtest_shuffle.py`). New tracks in the smart shuffle are fresh each time: nothing shown in the last four days, nothing skipped early or removed in the last two months, nothing heard through in the last week, the never-shown first. «Какое перемешивание лучше» in «Сервис» compares it blind with a plain shuffle. See `scripts/README.md`.
* **Radio** — «Радио» in a track's or an artist's «⋯» starts an endless queue: the artist, the artists Deezer calls similar that are in the library, and about one track in three from outside it. It comes in portions of 20, the next one asked for when fewer than five are left; the last 50 tracks and anything recently skipped are left out. Downloads from outside are capped at 20 an hour (and «В фонотеку» at 10 of its own) and wait while the add queue is busy.
* **New releases** — every night, for the 150 biggest library artists Deezer knows by the same name, albums, EPs and singles of the last 60 days that are not in the library yet go to a «Новые релизы» shelf on the home page, with a desktop notification for the ones seen for the first time. A card opens the artist's discography with ticks. Downloading them by itself is a setting, `NEW_RELEASES_AUTO`, off by default; what was found while it was off is not downloaded later.
* **Weekly selection** — once a week (the night to Monday) 25 tracks not in the library, picked from the artists listened to over the last four weeks and the ones Deezer calls similar, at most two per artist and nothing offered in the last six months while there are fresh ones (when the circle runs out, the tracks offered longest ago come back first). They play like the smart shuffle's new tracks: downloaded on request to a cache, «В фонотеку» in the player keeps one. «Слушать» starts from a track already downloaded.
* **Library audit tooling** — offline scripts for finding duplicates, checking metadata, and bulk-migrating a playlist from CSV.

---

## 🏗️ Architecture

```text
                         ┌──────────────┐
                         │ iPhone /     │
                         │ laptop       │
                         │ (web player) │
                         └──────┬───────┘
                                │ signed /api/stream URLs
                                ▼
┌──────────┐   POST /api/add   ┌──────────────┐   ┌──────────────────┐
│  client  │ ─────────────────▶│  adder API   │   │ Normalized Library│
│ (curl/UI)│                   │  (FastAPI)   │   │  Artist/Singles/  │
└──────────┘                   └──────┬───────┘   └────────▲──────────┘
                                       │ task queue                 │
                                       ▼                             │
                              ┌──────────────────┐                   │
                              │  N worker threads │───────────────────┘
                              │  yt-dlp → ffmpeg  │   validate, then write
                              │  → mutagen (tags) │   only once checks pass
                              └──────────────────┘
```

The governing principle: a file never lands in the library directly. Downloading and processing happen in a temporary directory (`adder/tmp/`), and only after metadata, integrity and duplicate checks all pass is the file moved atomically into `Normalized Library`.

---

## 🚀 Quick start

Tested on Debian/Ubuntu. Every step ends with a command that proves it worked — do not move on until it does.

### 1. System packages

| Needed | Why | Check |
| --- | --- | --- |
| Linux with systemd | the production unit (step 6) | `systemctl --user status` |
| Python **3.12+** with `venv` | the service | `python3 --version` |
| **FFmpeg** (with `ffprobe`) | yt-dlp extracts the audio with it; without it every download fails | `ffmpeg -version && ffprobe -version` |
| **Deno** | yt-dlp needs a JavaScript runtime to solve YouTube's player challenges; Deno is the one it uses by default | `deno --version` |
| git | cloning | `git --version` |

```bash
sudo apt update
sudo apt install -y python3 python3-venv ffmpeg git curl unzip libnotify-bin

# Deno into /usr/local/bin, so the systemd service finds it on its default PATH.
# (The official installer's default, ~/.deno/bin, is on your shell's PATH but not the service's.)
curl -fsSLo /tmp/deno.zip \
  "https://github.com/denoland/deno/releases/latest/download/deno-$(uname -m)-unknown-linux-gnu.zip"
sudo unzip -o /tmp/deno.zip -d /usr/local/bin
deno --version
```

On Ubuntu 22.04 and older `python3` is 3.10/3.11: install 3.12 (for example from the deadsnakes PPA as `python3.12` + `python3.12-venv`) and use `python3.12` instead of `python3` below.

### 2. Clone

```bash
git clone https://github.com/Whyslab/local-Spotify.git
cd local-Spotify
```

All commands below are run from this directory.

### 3. Virtualenv and dependencies

```bash
python3 -m venv .venv
.venv/bin/pip install -r adder/requirements.txt
.venv/bin/python -m yt_dlp --version     # prints a version, e.g. 2026.08.19
```

Optional: the smart shuffle measures tempo, key and energy of each track with librosa, which is kept out of the main requirements because it pulls in a compiler toolchain. Without it everything else works:

```bash
.venv/bin/pip install -r scripts/requirements-analysis.txt
```

The venv must be at `.venv` in the repository root: `deploy/install.sh` and the systemd unit look for it there.

### 4. Configure

```bash
cp .env.example adder/.env
TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
sed -i "s|^API_TOKEN=.*|API_TOKEN=$TOKEN|" adder/.env
grep '^API_TOKEN=' adder/.env             # must NOT be CHANGE_ME_...
```

That is the only required setting. The service refuses to start with an empty token or with the placeholder from `.env.example`.

Optional, in `adder/.env`:

* `LIBRARY_PATH` — where the music goes. Default: `~/Music/Normalized Library`. To change it, uncomment the line and give an absolute path **without quotes**.
* `COOKIES_FROM_BROWSER` — only if YouTube starts answering "Sign in to confirm you're not a bot" (see [Troubleshooting](#-troubleshooting)).

The full list is under [Configuration](#️-configuration).

### 5. Run and check

```bash
.venv/bin/python -m adder.server
```

The service listens on `http://0.0.0.0:8787`. In a second terminal:

```bash
TOKEN=$(grep '^API_TOKEN=' adder/.env | cut -d= -f2-)
curl -s http://127.0.0.1:8787/health -H "Authorization: Bearer $TOKEN"
```

Without the token `/health` answers only `{"status": ...}`. Expect `"status":"healthy"`, `"ffmpeg":"ok"` and `"js_runtime":"ok"`. A `503` with `"ffmpeg":"missing"` means step 1 is incomplete; the startup log says the same.

Add a track:

```bash
curl -X POST http://127.0.0.1:8787/api/add \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"links": ["https://www.youtube.com/watch?v=dQw4w9WgXcQ"]}'
# {"added":[1]}

curl -s http://127.0.0.1:8787/api/tasks -H "Authorization: Bearer $TOKEN"
# status goes queued -> downloading -> tagging -> done
```

The file appears as `<LIBRARY_PATH>/<Artist>/Singles/<Title>.m4a`. The log line `Task finished: stored` marks it; on failure the log has an `ERROR` line with the cause and `/api/tasks` has it in `error` / `error_type`.

The web interface is at `http://<host>:8787/`: paste the token once, then add links and watch the queue from a phone. On an iPhone, a Shortcuts action puts **Share → local-Spotify** straight into the YouTube app: see [docs/iphone-shortcut.md](docs/iphone-shortcut.md) (in Russian). What to check by hand on an iPhone after a change to the offline player: [docs/iphone-checklist.md](docs/iphone-checklist.md) (in Russian).

Stop the service with `Ctrl+C` before step 6.

### 6. Run permanently (systemd)

```bash
./deploy/install.sh
systemctl --user status music-adder       # active (running)
curl -s http://127.0.0.1:8787/health     # {"status":"healthy"}
```

See [Production: systemd](#-production-systemd) for what the script does.

---

## ⚙️ Configuration

Everything is read from `adder/.env` (see `.env.example`); real environment variables take precedence. The service refuses to start without a valid `API_TOKEN` — a deliberate choice, since the API is reachable from the whole local network.

| Variable | Default | Purpose |
| --- | --- | --- |
| `API_TOKEN` | *(required)* | Bearer token for API access. Empty or the `.env.example` placeholder is rejected |
| `LIBRARY_PATH` | `~/Music/Normalized Library` | Where the music library lives. Absolute path, no quotes |
| `PORT` / `HOST` | `8787` / `0.0.0.0` | Listen address |
| `ALLOWED_NETS` | this machine and Tailscale | Who gets an answer; everyone else (the home LAN) gets 403. `*` lets everyone in |
| `MAX_WORKERS` | `2` | Parallel download workers |
| `MAX_LINKS_PER_REQUEST` | `100` | Link cap for one `/api/add` call |
| `MAX_QUEUE_SIZE` | `5000` | Maximum queued tasks |
| `PRESERVE_FEAT_ARTISTS` | `true` | Keep `feat./ft.` in the artist directory name |
| `MAX_RETRIES` | `3` | Attempts per task on transient errors (network, HTTP 429) |
| `RETRY_BACKOFF_BASE` | `2.0` | Exponential backoff base, in seconds |
| `RATE_LIMIT_BACKOFF` | `60` | After YouTube rate-limits (HTTP 429), seconds to wait per attempt; no yt-dlp call starts meanwhile |
| `MAX_DURATION_MINUTES` | `30` | Longest video accepted, in minutes; `0` for no limit. Live streams are always refused |
| `DESKTOP_NOTIFICATIONS` | `true` | Pop-up notifications on this machine: tracks added (batched), downloads failed, a yt-dlp update rolled back. Needs `notify-send` |
| `LISTENBRAINZ_TOKEN` | *(empty)* | User token from listenbrainz.org/settings: listens in the web player (half a track or 4 minutes) are sent to ListenBrainz, queued so none are lost offline |
| `SHUTDOWN_TIMEOUT` | `30` | Graceful shutdown timeout, in seconds |
| `MIN_FREE_SPACE_MB` | `2048` | Free disk space required before downloading |
| `TMP_TTL_HOURS` | `24` | Age at which stranded temp files are cleaned up |
| `COOKIES_FROM_BROWSER` | *(empty)* | yt-dlp `--cookies-from-browser` value: `firefox`, `chrome`, or `firefox:/path/to/profile` |
| `MAX_COVER_BYTES` | `8388608` | Largest accepted playlist cover upload |
| `PLAY_HISTORY_DAYS` | `400` | How long the play journal is kept |
| `DELAY_BETWEEN_TRACKS` | `1.1` | Pause between tracks in the offline scripts, not the service |

Changes take effect after a restart (`systemctl --user restart music-adder`).

---

## 🔌 API

Authorise with an `Authorization: Bearer <API_TOKEN>` header. `/health` without it returns only `{"status": ...}`; the full answer below needs the token.

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/health` | Status of the service, database, library, ffmpeg, JS runtime and queue |
| `POST` | `/api/add` | Add one or more YouTube links |
| `GET` | `/api/tasks` | Up to 50 unfinished tasks (failed ones for two weeks) and the 50 finished last, with their status |
| `POST` | `/api/tasks/retry-failed` | Queue every failed task of the last two weeks again (also a button in the panel) |
| `GET` | `/api/duplicates` | Tracks stored with a "looks like one you have" warning, each beside its twin |
| `POST` | `/api/duplicates/resolve` | `{"task", "keep": "new"\|"existing"\|"both"}`: the other copy goes to `trash/`, playlists follow |
| `GET` | `/api/levels` | How much to lift the quiet places of each track, second by second (`ETag`/304) |
| `GET` | `/api/library/health` | Tracks without cover, album or ReplayGain, unreadable files, and the state of a running fix |
| `POST` | `/api/library/health/fix` | `{"what": "covers"\|"loudness"}`: find missing covers or measure missing loudness in the background |
| `GET` | `/api/clean` | «Без цензуры»: tracks with a muted word and what is offered for each, what was replaced, how «fix all» is going |
| `GET` | `/api/clean/listen` | An excerpt of the place: `which=current`, `candidate` or an excerpt number |
| `POST` | `/api/clean/{action}` | One track: `replace`, `keep`, `again`, `search`, `retry` or `heard` |
| `POST` | `/api/clean/replace-all` `/api/clean/drop-old-sound` | Fix everything proven; delete the kept old sound |
| `GET` | `/` | Web interface |
| `GET` | `/api/playlists` | List playlists |
| `POST` | `/api/playlists` | Create a playlist |
| `PATCH` | `/api/playlists/{name}` | Rename a playlist |
| `DELETE` | `/api/playlists/{name}` | Delete a playlist (the file goes to `trash/`) |
| `GET` | `/api/playlists/{name}/tracks` | A playlist's tracks, with the revision needed to edit it |
| `PUT` | `/api/playlists/{name}/tracks` | Replace order and contents; `409` if the revision is stale |
| `POST` `GET` `DELETE` | `/api/playlists/{name}/cover` | Upload, fetch or remove a playlist cover |
| `GET` | `/api/stream-url` | Mint a short-lived signed URL for one track |
| `GET` | `/api/stream` | Serve a track to `<audio>`; authorised by that signature, not the token |
| `POST` | `/api/plays` | Record a finished or abandoned track |
| `GET` | `/api/plays/stats` | Skip rate overall and per queue kind |
| `POST` | `/api/import` | Take audio files from disk through the same pipeline |
| `GET` | `/api/search` | Look for a track on YouTube without downloading; marks what is already in the library (`have`) or on its way (`active`) |
| `POST` | `/api/import-playlist` | Queue a whole playlist from one link: YouTube (including YouTube Music albums), Spotify, or a Deezer album. YouTube and Spotify run in the background (answer 202 with a job id; capped by `MAX_QUEUE_SIZE`) |
| `GET` | `/api/import-playlist/{job}` | Progress and result of that import: read / queued / not found / did not fit. 404 after a service restart |
| `GET` | `/api/albums/search?q=` | Albums on Deezer matching free text, to choose one |
| `POST` | `/api/import-album` | `{"id"}`: queue every track of that Deezer album, tagged as that album |
| `GET` | `/api/shuffle` | Build a queue (`mode=smart` or `plain`) |
| `POST` | `/api/shuffle/blind` | Two queues, one of each kind, unlabelled |
| `POST` | `/api/shuffle/blind/{id}` | Record which one was preferred |
| `GET` | `/api/shuffle/blind/results` | How the comparison stands |
| `GET` | `/api/track` | A track's tags plus its tempo, key and energy |
| `PATCH` | `/api/track` | Correct title, artists and album; `refetch_cover` looks the cover up again |
| `GET` | `/api/cover` | The artwork inside the file; `?size=96\|300\|600` for a cached thumbnail |
| `POST` | `/api/covers` | A screen's thumbnails in one answer (`{"items": [{"path", "size"}]}`, up to 64); one still to be made is answered "later" |
| `GET` `DELETE` | `/api/library` | The library (search, sort, paging) / move a track to `trash/` and out of every playlist |
| `POST` | `/api/replace` `/api/replace-file` | Replace a track by a better version, keeping its place in every playlist |
| `GET` | `/api/home` | Home page shelves, the night's new releases among them |
| `GET` | `/api/discover-external` | Tracks by similar artists that are not in the library; a new set on every call, with Deezer covers |
| `GET` | `/api/web-cover` | A Deezer picture (`?url=` on `*.dzcdn.net` only), fetched once and kept in `adder/web-covers/` |
| `GET` | `/api/artists/search` `/api/artists/find` | Deezer artists by name / the library artist on Deezer (exact name first) |
| `GET` | `/api/artists/{id}/discography` | Albums, EPs and singles with tracks; versions and repeats hidden, what the library has is marked |
| `GET` `POST` `DELETE` | `/api/artists/import` | Chosen tracks wait on disk and are searched on YouTube one by one in the background |
| `GET` `POST` `DELETE` | `/api/artist-photo` | Artist header: your own picture if uploaded, otherwise the Deezer photo; `/info` says which |
| `POST` | `/api/shuffle/smart` | Smart shuffle of any set of tracks (album, current queue); about a third are new tracks |
| `POST` | `/api/feedback` | The player says a track was removed from the queue (a taste penalty) |
| `POST` `GET` | `/api/events` | Action journal: the page sends its events; read them back by time, source, text, track |
| `GET` `POST` | `/api/outside/status` `/api/outside/prefetch` | State of new (non-library) tracks; download ahead |
| `POST` | `/api/outside/{key}/keep` | Put a new track into the library through the normal import |
| `POST` | `/api/radio` | Next portion of a radio from a track or an artist, without the recent tracks sent |
| `GET` | `/api/lyrics` | Lyrics, with timings where available |
| `GET` `POST` | `/api/lyrics/candidates` `/api/lyrics/choose` `/api/lyrics/custom` | Pick lyrics by hand or paste your own |

<details>
<summary><code>POST /api/add</code> — example</summary>

```bash
curl -X POST http://127.0.0.1:8787/api/add \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "links": [
      "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
      "https://youtu.be/anotherVideoId"
    ]
  }'
```

```json
{ "added": [12], "skipped": [{ "url": "https://www.youtube.com/watch?v=anotherVideoId", "why": "have", "track": { "path": "Artist/Singles/Title.m4a", "title": "Title" } }] }
```

Only links to `youtube.com`, `m.youtube.com`, `music.youtube.com` and `youtu.be` are accepted. Shorts, live and embed links (`/shorts/ID`, `/live/ID`, `/embed/ID`) are accepted too. Different URL forms pointing at the same video are canonicalised, so they do not create duplicate tasks. A link that is not queued comes back in `skipped` with the reason: `active` — already on its way, `have` — already in the library (`track` is its row). A link whose task ended in `error`, or whose track was deleted since, can be re-submitted to queue it again.

</details>

<details>
<summary><code>GET /api/tasks</code> — task statuses and error types</summary>

`status` is one of `queued`, `downloading`, `tagging`, `done`, `error`. For `error`, `error` holds yt-dlp's own error line and `error_type` says what to do:

| `error_type` | Retried automatically | Meaning |
| --- | --- | --- |
| `network_error`, `download_error`, `artwork_error` | yes | Transient failure |
| `rate_limited` | yes, and again by itself an hour later (up to 3 times) | YouTube is throttling (HTTP 429 / "try again later") |
| `youtube_not_found` | no | Video removed, private or blocked in your region |
| `unsupported_video` | no | A live stream, or longer than `MAX_DURATION_MINUTES` |
| `youtube_auth_required` | a bot check — by itself an hour later (up to 3 times); the rest — no | Bot check, age gate, members-only: set `COOKIES_FROM_BROWSER` |
| `dependency_error` | no | ffmpeg/ffprobe missing on this machine |
| `invalid_url`, `filesystem_error`, `database_error`, `metadata_error`, `internal_error`, `unknown_error` | no | See the service log for the task id |

A failed link can be re-submitted once the cause is fixed.

</details>

<details>
<summary><code>GET /health</code> — example response</summary>

```json
{
  "status": "healthy",
  "database": "ok",
  "library": "ok",
  "library_path": "/home/user/Music/Normalized Library",
  "ffmpeg": "ok",
  "js_runtime": "ok",
  "workers": 2,
  "queue_size": 0,
  "max_queue_size": 5000
}
```

If the database is unreachable, the library directory is missing or ffmpeg/ffprobe are not installed, the status becomes `unhealthy` and the response code `503`. A missing Deno shows as `"js_runtime": "missing"` but does not make the service unhealthy.

</details>

---

## 🖥 Production: systemd

For continuous background operation the service runs as a systemd user unit. The install script checks that `.venv` exists and `API_TOKEN` is filled in, and generates the unit:

```bash
./deploy/install.sh
```

The script refuses to continue without `.venv` or with an unset/placeholder `API_TOKEN`; writes the unit for `LIBRARY_PATH` and enables lingering; and installs four timers — nightly ReplayGain tagging and audio analysis, nightly shelf export, a weekly yt-dlp update that rolls itself back if the new version cannot read YouTube, and a nightly consistent snapshot of `adder.db` ahead of the machine backup. It needs no `sudo` and opens no firewall port. Phones and laptops reach the service only through Tailscale: the tailnet address, or `tailscale serve`. The service listens on all addresses but answers only this machine and Tailscale addresses (`ALLOWED_NETS`); the home LAN gets 403. The old «Adder LAN» firewall rule from earlier installs is no longer needed: delete it by hand (`sudo ufw status numbered`, then `sudo ufw delete <number>`).

```bash
systemctl --user status music-adder
journalctl --user -u music-adder -f      # one line per task: Processing / Task finished / ERROR
systemctl --user restart music-adder     # after editing adder/.env
```

Updating:

```bash
git fetch origin main:work               # the new version goes to a branch of its own
./deploy/deploy.sh                       # waits for silence, installs, checks /health, rolls back on failure
```

The unit runs with `WorkingDirectory` at the repository root and permits writes only to `adder/` (database and temp files), `trash/` (deleted tracks) and the library path. `ProtectSystem=strict` alone is not enough for that: it mounts `/` read-only but leaves `/home` writable, since `/home` is a separate mount point. `ProtectHome=read-only` closes it, and the paths above are carved back out with `ReadWritePaths`. Deleted files stay in `trash/` for 30 days (counted from when they were moved there); after that the service removes them for good once a day, logging every name.

Back up state (SQLite plus `.env`):

```bash
./deploy/backup.sh      # to ~/local-spotify-backups, keeps the last 10
```

---

## 🧪 Tests

```bash
.venv/bin/pip install -r requirements-dev.txt   # pytest, ruff, playwright
.venv/bin/python -m playwright install chromium  # once, for the browser tests
.venv/bin/pytest -q                              # everything, ~15 min
.venv/bin/pytest -q -m "not browser and not sound"  # the quick run, ~2 min
.venv/bin/ruff check . && .venv/bin/ruff format --check adder scripts tests
.venv/bin/mypy                                   # type check, settings in mypy.ini
```

The suite runs fully offline and needs no real `.env`; the import and streaming tests need `ffmpeg`, which CI installs. `tests/conftest.py` fails any test that opens a network connection, so YouTube, Deezer, MusicBrainz and iTunes are always mocked. It covers:

* **downloading** — the yt-dlp commands, reading its JSON and its `ERROR:` line, the subprocess runner (timeouts, shutdown, large output), and which failures are retried;
* **metadata** — splitting YouTube titles into artist and title, and Deezer and MusicBrainz enrichment against canned API responses;
* **writing into the library** — `process()` end to end on a real one-second AAC file (`tests/fixtures/tone.m4a`): tags read back with mutagen, the `Artist/Singles/Title.m4a` layout, cover fallback, corrupt downloads, content deduplication;
* the API: authorisation, link validation and canonicalisation, deletion and path traversal, `/health`, task recovery after a restart, graceful shutdown, and an XSS regression in the frontend;
* **the panel and player in a real browser** (`tests/test_ui.py`, Playwright + Chromium): tag editing, ReplayGain volume, fades, the DJ transition's handover (`tests/test_ui_mix.py`), retry, library health, album choice, duplicates, and titles rendered as text;
* playlists, streaming signatures, file import, lyrics, shuffles, the radio and the smart-shuffle downloads.

CI (`.github/workflows/ci.yml`) runs `ruff check`, `ruff format --check`, `mypy`, `compileall` and the full suite on a clean environment for every push and pull request.

---

## 🛠 Troubleshooting

Start with `curl -s http://127.0.0.1:8787/health -H "Authorization: Bearer $TOKEN"` and `journalctl --user -u music-adder -n 50`. Everything that happened — every tap in the player, every request, every service message — is in the action journal for 90 days: `.venv/bin/python scripts/journal.py --last 1h` (see `scripts/README.md`).

| Symptom | Cause and fix |
| --- | --- |
| `RuntimeError: API_TOKEN is required` at startup | Token empty or still the placeholder. Redo [step 4](#4-configure). |
| `PermissionError` creating the library at startup | `LIBRARY_PATH` points somewhere you cannot write. Fix it in `adder/.env` or comment it out for the default. |
| `/health` → `"ffmpeg": "missing"`, tasks fail with `dependency_error` | `sudo apt install ffmpeg`, then restart the service. |
| `/health` → `"js_runtime": "missing"`, log warns about Deno | Install Deno into `/usr/local/bin` as in [step 1](#1-system-packages). A Deno under `~/.deno/bin` works in your shell but not in the systemd service. |
| `youtube_auth_required`: "Sign in to confirm you're not a bot" | YouTube distrusts this IP. Log in to YouTube in a browser on the same machine and set `COOKIES_FROM_BROWSER=firefox` (or `chrome`, or `firefox:/path/to/profile`) in `adder/.env`, restart, re-submit the link. |
| Many `rate_limited` errors | YouTube is throttling; the service already pauses all downloads for `RATE_LIMIT_BACKOFF` seconds per attempt. If it persists, lower `MAX_WORKERS` to `1`, wait an hour and re-submit the failed links. |
| Downloads that used to work start failing | YouTube changed something. yt-dlp updates itself weekly; to update now run `.venv/bin/python scripts/update_ytdlp.py` (no restart needed). `journalctl --user -u music-ytdlp-update` shows past runs. |
| Deleting a track from the web interface fails | Deleted files go to `trash/` in the repository root. After `git pull`, re-run `./deploy/install.sh` so the unit has `ReadWritePaths` for it. |
| Web interface says the token is wrong | Paste the value of `API_TOKEN` from `adder/.env`, without `API_TOKEN=`. |

---

## 🔒 Security

* The API is protected by a Bearer token compared with `secrets.compare_digest` (timing-attack resistant); the service will not start without one.
* Data from YouTube (video title, uploader) is treated as untrusted: the frontend renders it only through `textContent`/`replaceChildren`, never `innerHTML`.
* Only YouTube URLs with an exact host match are accepted, which blocks bypasses of the `youtube.com.evil.example` variety.
* The systemd unit sets `ProtectSystem=strict`, `ProtectHome=read-only`, `NoNewPrivileges` and `PrivateTmp`, and permits writes only to `adder/`, `trash/` and the library path. `ProtectHome` is what actually confines the process: `ProtectSystem=strict` does not cover `/home`, so without it the service could write to the whole home folder. `adder/` holds the service's own `.py` files too: `web/`, `scripts/`, `deploy/` and `.git` are the part it cannot change.
* The token and `.env` are never committed (`.gitignore`). Do not paste a real `API_TOKEN` into a README or an issue.

Found a vulnerability? Please open a private security advisory on the repository rather than a public issue.

---

## 📁 Project layout

```text
local-Spotify/
├── adder/                                                               # Ingest, processing and the player's server
│   ├── app.py, http_layers.py, api_common.py                            # FastAPI app: start-up, settings, the page; request layers; the token check
│   ├── api_import.py, api_library.py, api_playlists.py                  # Routes: adding music; the library, lyrics and sound; playlists
│   ├── api_shuffle.py, api_home.py, api_quality.py, api_stats.py        # Routes: shuffles and radio; the home page; repairs; the play journal
│   ├── runtime.py, config.py, server.py                                 # Shared state, .env configuration, entry point (uvicorn)
│   ├── db.py, queue.py                                                  # SQLite task table; background queue, retries, workers
│   ├── ingest.py, sources.py, enrich.py                                 # From a link or a name to a tagged track in the library
│   ├── library.py, library_health.py                                    # The library on disk; what is wrong with it and how to fix it
│   ├── duplicates.py, censor.py, censor_words.py                        # Duplicate copies; censored vs clean recordings
│   ├── clean.py, clean_search.py, splice.py, ear.py, uncensored.py      # «Без цензуры»: the one list, the wider search, putting a word back, the check by ear
│   ├── covers.py, thumbs.py, webcovers.py                               # Playlist covers, thumbnails, Deezer images
│   ├── artist_photos.py, fix_covers.py                                  # Artist photos; offline backfill of missing covers
│   ├── loudness.py, leveling.py, opusgain.py, analysis.py               # ReplayGain, lifting quiet places, Opus gain, scheduled audio analysis
│   ├── playlists.py, shelves.py, moods.py                               # Playlists (.m3u), home-page shelves, mood mixes
│   ├── weekly.py, releases.py, discography.py, stats.py                 # Weekly mix, new releases, whole discographies, listening stats
│   ├── shuffle.py, deck.py, djorder.py, sonic.py, taste.py              # Shuffles: deck, DJ order, sound-based, track scoring
│   ├── similar.py, artist_graph.py, playlist_similar.py, radio.py, outside.py # Similar artists and tracks, radio, tracks from outside the library
│   ├── transitions.py                                                   # DJ-style transitions between tracks
│   ├── studio.py, repair.py, lyrics.py                                  # Studio versions, repair queue, lyrics
│   ├── handoff.py, journal.py, listenbrainz.py, notify.py, signing.py   # Continue on another device, action log, ListenBrainz, notifications, signed stream URLs
│   └── requirements.txt
├── web/                                                                 # Static web interface (vanilla JS): app.js, views.js, player.js, mix.js, sw.js, ...
├── scripts/                                                             # Offline tools: audits, analysis, measurements; see scripts/README.md
├── deploy/                                                              # systemd units and timers, install, backup and venv scripts
├── docs/                                                                # iPhone setup notes
├── tests/                                                               # pytest
├── AUDIT.md                                                             # Audit findings, open ones first
└── .env.example
```

---

## ⚠️ Limitations

This is a self-hosted home project. It is not intended for:

* a public SaaS or high-load production deployment;
* bulk or commercial use;
* circumventing YouTube's regional or other restrictions.

Before downloading third-party content, make sure you have the right to do so.

---

## 🗺️ Roadmap

* [x] Deleting and editing tracks through the API (`DELETE /api/library`, `PATCH /api/track`)
* [x] Importing whole albums and playlists, not just individual links (`/api/import-album`, `/api/import-playlist`)
* [ ] A Docker image, for deployment without systemd
* [ ] Prometheus metrics on top of the current `/health`

---

## 📜 Licence

[MIT](LICENSE). Make sure you have the right to download and store any third-party content you add to the library.

---

<p align="center">
  <a href="https://github.com/Whyslab">Whyslab</a> ·
  <a href="https://github.com/Whyslab/local-Spotify">local-Spotify</a>
</p>
