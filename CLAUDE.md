# CLAUDE.md

## What this is

`local-Spotify` is a self-hosted music library for one household. A YouTube link (or a Spotify
playlist, a search, an uploaded file) goes in; a tagged audio file with cover art comes out in a
library folder. The same service streams it to its own web player (playlists, lyrics, "smart"
shuffles, radio, DJ transitions, offline on the phone). (Navidrome/Subsonic support was removed on 2026-12-02; unused since 2026-11-24.) It runs as a systemd user unit on a home Linux
machine; phones and laptops reach it only through Tailscale. It binds 0.0.0.0 (tailscale serve
comes from 127.0.0.1, devices also hit the tailnet address directly), and `OnlyAllowedNets` in
`http_layers.py` answers 403 to anything outside `config.ALLOWED_NETS` (loopback + Tailscale ranges).

Ingest flow: `POST /api/add` → SQLite task + in-memory queue → worker thread (`queue.process`) →
`ingest.download_to_temp` (`yt-dlp -J`, then `yt-dlp -x --audio-format best` into `adder/tmp/` and
`ensure_m4a`, which moves Opus into .m4a without re-encoding,
integrity check) → `ingest.ingest_temp_file` (Deezer lookup via `enrich`, cover Deezer → iTunes →
YouTube thumbnail, tags, content-hash duplicate check) → atomic move to
`<LIBRARY_PATH>/<Artist>/Singles/<Title>.<ext>`. A file never reaches the library before every
check has passed.

## Stack

- Python 3.12+, FastAPI + uvicorn, worker threads, SQLite (`adder/adder.db`)
- yt-dlp (+ `yt-dlp-ejs`) as a subprocess; needs **ffmpeg/ffprobe** and **Deno** on `PATH`
- mutagen for tags (m4a, mp3, flac, opus); `requests`, `httpx`, `urllib` for HTTP
- Optional librosa (`scripts/requirements-analysis.txt`) for tempo/key/energy analysis
- Vanilla JS UI in `web/` (`app.js` panel, `player.js` player, `offline.js` downloads, `look.js`
  the «Обложка» look: cover-colour tint and the phone's full-screen player), served by the same app;
  the Onest font is self-hosted in `web/fonts/`
- systemd user unit (`deploy/`); outside access through Tailscale only
- pytest, ruff; CI in `.github/workflows/ci.yml` (installs ffmpeg)

## Layout

- `adder/app.py` — start-up, settings, `/health`, the page; the routes live in `adder/api_*.py`
  (HTTP surface only), request limits/CSP/static cache in `adder/http_layers.py`, the token check in
  `adder/api_common.py`. A route calls another module's helper as `api_shuffle._stamp(...)`, never by
  `from … import`, so tests can replace it
- `adder/runtime.py` — process-wide state: paths (`TMP_DIR`, `DB_PATH`, `TRASH_DIR`, …), logging,
  `TASK_QUEUE`, `PROCESSING_URLS`, `shutdown_event`
- `adder/config.py` — reads `adder/.env`; validates at import time (refuses an empty or
  placeholder `API_TOKEN`)
- `adder/queue.py` — retry policy, workers, recovery after restart
- `adder/ingest.py` — naming, yt-dlp calls, `classify_error`, tagging, filing into the library
- `adder/enrich.py` — Deezer metadata; every failure returns `None`, never raises
- `adder/library.py` — library index, path resolution, deletion to `trash/`
- `adder/playlists.py`, `covers.py` — `.m3u` playlists and their covers
- `adder/shuffle.py`, `outside.py`, `similar.py`, `moods.py`, `shelves.py`, `analysis.py` —
  shuffles, home shelves, tracks from outside the library, audio analysis scheduling
- `adder/playlist_import.py` — import of a YouTube/Spotify playlist in a background thread (in-memory jobs, polled by `GET /api/import-playlist/{job}`; limited by `MAX_QUEUE_SIZE`)
- `adder/lyrics.py`, `signing.py` (signed stream URLs), `sources.py` (search, playlist import)
- `adder/studio.py` — YouTube Music lookup: the studio recording (explicit when there is one) instead
  of a clip, for links, imports, radio and search; any failure there means "download as before"
- «Без цензуры» (muted words), one screen over several sources: `adder/clean.py` (the merged list and
  every decision, `/api/clean*` in `api_quality.py`, `web/clean.js`), `repair.py` (per-track queue:
  versions, comparison, replacing, undo), `uncensored.py` (found clean copies), `ear.py` (nightly speech
  check), `clean_search.py` (YouTube + SoundCloud), `splice.py` (puts only the missing word into the
  file; runs as its own process). A file changes only by a button, or by itself when the owner turned
  `clean_by_itself` on
- `adder/thumbs.py` — track cover thumbnails: ffmpeg (two at a time), disk cache by cover hash,
  in-memory file-stamp map so a warm request skips the tag parse; made on ingest and nightly
- `adder/journal.py` — action journal (`adder/journal.db`, 90 days): every request (ASGI middleware), every
  log record, every page event (`web/journal.js` → `POST /api/events`). First stop when something
  misbehaved: `.venv/bin/python scripts/journal.py --last 1h`. Tests must never touch the real file
  (conftest points `runtime.JOURNAL_PATH` at tmp; `flush()` refuses the real path under test)
- `adder/taste.py` — per-track score (skips, queue removals, heard-through; ~2-month forgiveness) used by
  both shuffles: `deck.py` (plain, order within a round) and `shuffle.taste_weight` (smart)
- `scripts/`, `adder/fix_covers.py` — offline tools; `scripts/README.md` describes them
- `tests/` — offline pytest suite; `tests/fixtures/tone.m4a` is a real 1-second AAC file
- `AUDIT.md` — known problems by priority and their status

## Commands

```bash
# setup
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt   # service deps + pytest + ruff + playwright
.venv/bin/python -m playwright install chromium  # browser tests (tests/test_ui.py)
cp .env.example adder/.env    # then set API_TOKEN

# run
.venv/bin/python -m adder.server              # http://0.0.0.0:8787

# test and lint — exactly what CI runs (import/streaming tests need ffmpeg)
.venv/bin/pytest -q
.venv/bin/ruff check .
.venv/bin/ruff format --check adder scripts tests
.venv/bin/mypy                                  # settings in mypy.ini
.venv/bin/python -m compileall -q adder scripts tests

# production
./deploy/install.sh
journalctl --user -u music-adder -f
```

## Conventions and gotchas

- **Tests must stay offline.** `tests/conftest.py` stubs Deezer, lyrics, analysis and outside
  downloads for every test, and fails any test that opens a non-loopback socket (or connects to
  an HTTP proxy). Network helpers swallow errors on purpose, so an unmocked call would otherwise
  pass silently. To test a stubbed function for real, capture it at module import
  (`real = enrich.lookup`) before the fixture replaces it.
- Paths live on `runtime` and config values on `config`, and modules read them at call time:
  in tests patch `runtime.TMP_DIR`, `config.LIBRARY`, `config.MAX_RETRIES`, … — never a copy.
- `runtime.TASK_QUEUE`, `PROCESSING_URLS` and `shutdown_event` are shared across tests; drain or
  reset them in tests that touch workers. The YouTube rate-limit pause (`runtime.pause_youtube`)
  holds every yt-dlp call process-wide; conftest resets it per test.
- Errors: `ingest.classify_error()` maps a message to an `error_type`; only
  `ingest.RETRYABLE_ERRORS` are retried. yt-dlp failures carry its last `ERROR:` line
  (`ingest.ytdlp_error()`). New yt-dlp wordings go into `classify_error` with a test in
  `tests/test_error_classification.py`.
- Anything from YouTube or tags is untrusted: filenames go through `ingest.sanitize_filename`,
  and the frontend renders it with `textContent` only (an XSS regression test enforces this).
- The systemd unit uses `ProtectSystem=strict` + `ProtectHome=read-only`: the service may write
  only to `adder/`, `trash/` and `LIBRARY_PATH`. A new writable path must live there or be added
  to `deploy/music-adder.service.template`.
- Log with `extra={"task_id": ...}` (`"system"` outside a task).
- `tests/test_ui.py` runs the real service in a thread and drives it with Chromium. Played tracks
  there are Opus: Playwright's Chromium has no AAC decoder. Stub anything the page triggers that
  reaches the network (e.g. `similar._ask` for the home page) in its module fixture.
- Keep `ruff format` clean; CI fails on formatting before it runs the tests.
- `README.md` and `README.ru.md` are kept in sync line for line.
