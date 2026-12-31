"""Writing into the library: process() end to end, offline.

Only the network is faked (yt-dlp, Deezer, cover downloads). The audio is a
real one-second AAC file, so tags are written and read back with the same
mutagen code external players rely on, and the file is really moved into
the library layout.
"""

import os
import shutil
import sys
import time
from pathlib import Path

import pytest
from mutagen.mp4 import MP4, MP4Cover

from adder import (
    api_import,  # noqa: E402
    config,
    db,
    enrich,
    ingest,
    library,
    lyrics,
    runtime,
)
from adder import queue as adder_queue

FIXTURE = Path(__file__).parent / "fixtures" / "tone.m4a"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
URL = "https://www.youtube.com/watch?v=abc123"


@pytest.fixture()
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "DB_PATH", tmp_path / "tasks.db")
    monkeypatch.setattr(runtime, "TMP_DIR", tmp_path / "tmp")
    monkeypatch.setattr(runtime, "TRASH_DIR", tmp_path / "trash")
    monkeypatch.setattr(config, "LIBRARY", tmp_path / "library")
    monkeypatch.setattr(config, "MAX_RETRIES", 1)
    monkeypatch.setattr(ingest, "check_disk_space", lambda *a, **k: (True, 10_000))
    runtime.TMP_DIR.mkdir()
    config.LIBRARY.mkdir()
    runtime.PROCESSING_URLS.clear()
    runtime.shutdown_event.clear()
    library.invalidate_library_index()
    db.db_init()
    return ingest


def youtube(app, monkeypatch, meta, audio=FIXTURE):
    """Fake yt-dlp: metadata from `meta`, and `audio` as the downloaded file."""
    monkeypatch.setattr(ingest, "yt_meta", lambda url: {"id": "abc123", **meta})

    def download(url, vid):
        target = runtime.TMP_DIR / f"{vid}.m4a"
        if isinstance(audio, bytes):
            target.write_bytes(audio)
        else:
            shutil.copy(audio, target)
        return target

    monkeypatch.setattr(ingest, "yt_download", download)


def deezer(app, monkeypatch, info):
    """Fake enrichment: `info` as a Deezer hit, or None for "not found"."""
    monkeypatch.setattr(enrich, "lookup", lambda artist, title: info)


def covers(app, monkeypatch, deezer_cover=None, fallback_cover=None):
    requested = []

    def by_url(url):
        requested.append(url)
        return (deezer_cover, "jpg") if deezer_cover else (None, None)

    def by_search(artist, title, thumb):
        requested.append(thumb)
        return (fallback_cover, "png") if fallback_cover else (None, None)

    monkeypatch.setattr(ingest, "fetch_cover_url", by_url)
    monkeypatch.setattr(ingest, "fetch_cover", by_search)
    return requested


def run(app, url=URL):
    tid = db.db_exec("INSERT INTO tasks(url, status) VALUES(?, 'queued')", (url,)).lastrowid
    adder_queue.process(tid, url)
    return db.db_query("SELECT * FROM tasks WHERE id = ?", (tid,))[0]


def library_files(app):
    return sorted(p.relative_to(config.LIBRARY) for p in config.LIBRARY.rglob("*.m4a"))


def test_deezer_match_is_tagged_and_filed(app, monkeypatch, caplog):
    youtube(app, monkeypatch, {"title": "Daft Punk - Get Lucky (Official Video)", "uploader": "x"})
    deezer(
        app,
        monkeypatch,
        enrich.TrackInfo(
            album="Random Access Memories",
            artists=["Daft Punk", "Pharrell Williams"],
            track_number=8,
            track_total=13,
            date="2013-05-17",
            cover_url="https://deezer/cover.jpg",
        ),
    )
    requested = covers(app, monkeypatch, deezer_cover=JPEG)

    with caplog.at_level("INFO"):
        task = run(app)

    assert task["status"] == "done", task["error"]
    assert (task["artist"], task["title"]) == ("Daft Punk", "Get Lucky")
    assert library_files(app) == [Path("Daft Punk/Singles/Get Lucky.m4a")]

    tags = MP4(config.LIBRARY / "Daft Punk/Singles/Get Lucky.m4a").tags
    assert tags["\xa9nam"] == ["Get Lucky"]
    assert tags["\xa9ART"] == ["Daft Punk", "Pharrell Williams"]  # one value per artist
    assert tags["aART"] == ["Daft Punk"]
    assert tags["\xa9alb"] == ["Random Access Memories"]
    assert tags["\xa9day"] == ["2013-05-17"]
    assert tags["trkn"] == [(8, 13)]
    assert tags["disk"] == [(1, 0)]  # disc 1 of an unknown number
    assert bytes(tags["covr"][0]) == JPEG
    assert tags["covr"][0].imageformat == MP4Cover.FORMAT_JPEG

    assert requested == ["https://deezer/cover.jpg"]  # no fallback needed
    assert list(runtime.TMP_DIR.iterdir()) == []
    assert any("Task finished: stored" in r.getMessage() for r in caplog.records)


def test_unknown_track_becomes_its_own_single_with_the_fallback_cover(app, monkeypatch):
    youtube(
        app,
        monkeypatch,
        {"title": "Rare Song (Live)", "uploader": "Small Band", "thumbnail": "https://yt/t.jpg"},
    )
    deezer(app, monkeypatch, None)
    requested = covers(app, monkeypatch, fallback_cover=PNG)

    task = run(app)

    assert task["status"] == "done", task["error"]
    # The version stays in the tag, not in the filename.
    assert library_files(app) == [Path("Small Band/Singles/Rare Song.m4a")]
    tags = MP4(config.LIBRARY / "Small Band/Singles/Rare Song.m4a").tags
    assert tags["\xa9nam"] == ["Rare Song (Live)"]
    assert tags["\xa9alb"] == ["Rare Song (Live)"]
    assert tags["\xa9ART"] == ["Small Band"]
    assert "trkn" not in tags
    assert tags["covr"][0].imageformat == MP4Cover.FORMAT_PNG
    assert requested == ["https://yt/t.jpg"]


def test_track_without_any_cover_is_still_added(app, monkeypatch):
    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x"})
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)

    task = run(app)

    assert task["status"] == "done", task["error"]
    assert "covr" not in MP4(config.LIBRARY / "A/Singles/B.m4a").tags


def test_same_name_different_audio_is_kept_beside_the_first(app, monkeypatch):
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)
    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x"})
    run(app, "https://www.youtube.com/watch?v=first")

    # Same name, different bytes: tagging a second copy changes nothing about
    # its audio, so make the audio itself differ.
    other = runtime.TMP_DIR.parent / "other.m4a"
    shutil.copy(FIXTURE, other)
    audio = MP4(other)
    audio["\xa9cmt"] = ["different"]
    audio.save()
    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x"}, audio=other)
    run(app, "https://www.youtube.com/watch?v=second")

    assert library_files(app) == [Path("A/Singles/B (1).m4a"), Path("A/Singles/B.m4a")]


def test_corrupt_download_never_reaches_the_library(app, monkeypatch):
    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x"}, audio=b"<html>not audio</html>")
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)

    task = run(app)

    assert task["status"] == "error"
    assert "M4A validation failed" in task["error"]
    assert library_files(app) == []
    assert list(runtime.TMP_DIR.iterdir()) == []


def test_unavailable_video_fails_once_without_retrying(app, monkeypatch):
    calls = []

    def unavailable(url):
        calls.append(url)
        raise RuntimeError("ERROR: [youtube] abc123: Private video. Sign in if you've been granted")

    monkeypatch.setattr(config, "MAX_RETRIES", 3)
    monkeypatch.setattr(ingest, "yt_meta", unavailable)

    task = run(app)

    assert task["status"] == "error"
    assert task["error_type"] == "youtube_not_found"
    assert len(calls) == 1
    assert library_files(app) == []


def test_rate_limit_is_retried_then_succeeds(app, monkeypatch):
    attempts = []

    def throttled_once(url):
        attempts.append(url)
        if len(attempts) == 1:
            raise RuntimeError("ERROR: [youtube] abc123: HTTP Error 429: Too Many Requests")
        return {"id": "abc123", "title": "A - B", "uploader": "x"}

    youtube(app, monkeypatch, {})
    monkeypatch.setattr(ingest, "yt_meta", throttled_once)
    monkeypatch.setattr(config, "MAX_RETRIES", 2)
    monkeypatch.setattr(runtime.shutdown_event, "wait", lambda seconds: False)  # no real backoff
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)

    task = run(app)

    assert len(attempts) == 2
    assert task["status"] == "done", task["error"]
    assert library_files(app) == [Path("A/Singles/B.m4a")]


def test_bot_check_error_tells_the_user_what_to_set(app, monkeypatch):
    def bot_check(url):
        raise RuntimeError("ERROR: [youtube] abc123: Sign in to confirm you're not a bot.")

    monkeypatch.setattr(ingest, "yt_meta", bot_check)

    task = run(app)

    assert task["error_type"] == "youtube_auth_required"
    assert "COOKIES_FROM_BROWSER" in task["error"]
    assert len(task["error"]) <= 300


def test_new_track_is_searchable_immediately(app, monkeypatch):
    library.library_index()  # warm the 60-second cache while the library is empty
    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x"})
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)

    run(app)

    assert [row["title"] for row in library.library_index()] == ["B"]


# ---------------------------------------------------------------------------
# The same song from a second video: kept, but flagged
# ---------------------------------------------------------------------------


def _task(tid):
    return db.db_query("SELECT * FROM tasks WHERE id = ?", (tid,))[0]


def test_same_song_from_another_video_is_kept_with_a_warning(app, monkeypatch, caplog):
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)
    youtube(app, monkeypatch, {"title": "Artist - Song (Official Video)", "uploader": "x"})
    first = run(app, "https://www.youtube.com/watch?v=clip")

    other = runtime.TMP_DIR.parent / "other.m4a"
    shutil.copy(FIXTURE, other)
    audio = MP4(other)
    audio["\xa9cmt"] = ["lyric video upload"]
    audio.save()
    youtube(
        app, monkeypatch, {"title": "Artist - Song (Lyric Video)", "uploader": "x"}, audio=other
    )
    with caplog.at_level("WARNING"):
        second = run(app, "https://www.youtube.com/watch?v=lyrics")

    assert first["status"] == second["status"] == "done"
    assert not first["warning"]
    assert library_files(app) == [
        Path("Artist/Singles/Song (1).m4a"),
        Path("Artist/Singles/Song.m4a"),
    ]
    assert second["warning"] == "Похоже на уже имеющийся трек: Artist/Singles/Song.m4a"
    assert any("similar track" in r.getMessage() for r in caplog.records)


def test_a_live_version_is_not_flagged(app, monkeypatch):
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)
    youtube(app, monkeypatch, {"title": "Artist - Song", "uploader": "x"})
    run(app, "https://www.youtube.com/watch?v=studio")

    other = runtime.TMP_DIR.parent / "live.m4a"
    shutil.copy(FIXTURE, other)
    audio = MP4(other)
    audio["\xa9cmt"] = ["live"]
    audio.save()
    youtube(app, monkeypatch, {"title": "Artist - Song (Live)", "uploader": "x"}, audio=other)
    live = run(app, "https://www.youtube.com/watch?v=live")

    assert live["status"] == "done"
    assert not live["warning"]


def test_a_different_length_is_not_the_same_recording(app, monkeypatch):
    monkeypatch.setattr(
        library,
        "library_index",
        lambda: [
            {
                "path": "A/Singles/B.m4a",
                "artist": "A",
                "albumartist": "A",
                "title": "B",
                "duration": 240.0,
            }
        ],
    )

    assert ingest.find_similar_library_track(["A"], "B", 239.0) == "A/Singles/B.m4a"
    assert ingest.find_similar_library_track(["A"], "B", 180.0) is None
    assert ingest.find_similar_library_track(["Someone Else"], "B", 240.0) is None
    assert ingest.find_similar_library_track(["A"], "B", None) == "A/Singles/B.m4a"


def test_resubmitting_clears_an_old_warning(app):
    tid = db.db_exec(
        "INSERT INTO tasks(url, status, warning) VALUES('u', 'error', 'old')"
    ).lastrowid

    api_import._reset_task(tid)

    assert not _task(tid)["warning"]


# ---------------------------------------------------------------------------
# Rate limiting: a long backoff, shared by every worker
# ---------------------------------------------------------------------------


def test_rate_limit_backs_off_for_a_minute_and_pauses_youtube(app, monkeypatch):
    waits = []

    def throttled_once(url):
        if not waits:
            raise RuntimeError("ERROR: [youtube] abc123: HTTP Error 429: Too Many Requests")
        return {"id": "abc123", "title": "A - B", "uploader": "x"}

    def record_wait(seconds):
        waits.append((seconds, runtime.youtube_pause_left()))
        return False

    youtube(app, monkeypatch, {})
    monkeypatch.setattr(ingest, "yt_meta", throttled_once)
    monkeypatch.setattr(config, "MAX_RETRIES", 2)
    monkeypatch.setattr(config, "RATE_LIMIT_BACKOFF", 60.0)
    monkeypatch.setattr(runtime.shutdown_event, "wait", record_wait)
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)

    task = run(app)

    assert task["status"] == "done", task["error"]
    ((backoff, pause_left),) = waits
    assert backoff == 60.0
    assert 55 < pause_left <= 60  # the other workers are held too


def test_yt_dlp_waits_out_a_rate_limit_pause(app):
    runtime.pause_youtube(0.4)

    started = time.monotonic()
    result = ingest.run_yt_dlp([sys.executable, "-c", "pass"], timeout=10)

    assert result.returncode == 0
    assert time.monotonic() - started >= 0.35


def test_shutdown_interrupts_a_rate_limit_pause(app):
    runtime.pause_youtube(30)
    runtime.shutdown_event.set()
    try:
        with pytest.raises(runtime.ShutdownRequested):
            ingest.run_yt_dlp([sys.executable, "-c", "pass"], timeout=10)
    finally:
        runtime.shutdown_event.clear()


# ---------------------------------------------------------------------------
# Live streams and over-long videos are refused before downloading
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "meta",
    [
        {"is_live": True},
        {"live_status": "is_upcoming"},
        {"duration": 31 * 60},
    ],
)
def test_unsuitable_videos_are_refused_without_downloading(app, monkeypatch, meta):
    downloads = []
    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x", **meta})
    monkeypatch.setattr(ingest, "yt_download", lambda *a: downloads.append(a))
    monkeypatch.setattr(config, "MAX_DURATION_MINUTES", 30)
    monkeypatch.setattr(config, "MAX_RETRIES", 3)

    task = run(app)

    assert task["status"] == "error"
    assert task["error_type"] == "unsupported_video"
    assert downloads == []


def test_duration_limit_can_be_switched_off(app, monkeypatch):
    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x", "duration": 5 * 3600})
    monkeypatch.setattr(config, "MAX_DURATION_MINUTES", 0)
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)

    assert run(app)["status"] == "done"


# ---------------------------------------------------------------------------
# Free space is checked where the file is going, not only where it lands first
# ---------------------------------------------------------------------------


def test_a_full_library_disk_stops_the_download(tmp_path, monkeypatch):
    library_disk = tmp_path / "library-disk"
    monkeypatch.setattr(runtime, "TMP_DIR", tmp_path / "tmp")
    monkeypatch.setattr(config, "LIBRARY", library_disk / "Music")
    monkeypatch.setattr(config, "MIN_FREE_SPACE_MB", 100)
    runtime.TMP_DIR.mkdir()
    library_disk.mkdir()

    def usage(path):
        free = 10 if Path(path).is_relative_to(library_disk) else 10_000
        return shutil._ntuple_diskusage(0, 0, free * 1024 * 1024)

    monkeypatch.setattr(ingest.shutil, "disk_usage", usage)

    assert ingest.check_disk_space() == (False, 10)


def test_a_finished_link_is_released_so_it_can_be_added_again(app, monkeypatch):
    # After a successful task the URL stayed in PROCESSING_URLS, and /api/add
    # skips anything in that set: deleting the track and re-adding the link
    # (which the API allows) was silently ignored until a restart.
    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x"})
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)
    runtime.PROCESSING_URLS.add(URL)

    assert run(app)["status"] == "done"
    assert URL not in runtime.PROCESSING_URLS


def test_a_duplicate_result_also_releases_the_link(app, monkeypatch):
    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x"})
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)
    run(app, "https://www.youtube.com/watch?v=first")

    runtime.PROCESSING_URLS.add(URL)
    run(app)  # byte-identical audio: stored as a duplicate, not a new file

    assert URL not in runtime.PROCESSING_URLS


def test_a_link_that_ended_as_a_duplicate_can_be_added_again_once_its_twin_is_gone(
    app, monkeypatch
):
    """«Дубликат» кончался готовой задачей без пути результата, и эту ссылку
    больше нельзя было добавить никогда — даже после удаления оставленного
    близнеца: ответ молча говорил «уже есть»."""

    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x"})
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)
    # Без ссылки внутри файла — как у треков до 24.09 и у загрузок: иначе
    # разные ссылки дают разные байты, и дубликатом не бывают.
    monkeypatch.setattr(ingest, "write_source", lambda path, url: None)
    run(app, "https://www.youtube.com/watch?v=first")
    task = run(app)
    assert library_files(app) == [Path("A/Singles/B.m4a")]

    assert task["result_path"] == "A/Singles/B.m4a"
    assert task["warning"] == "Уже был в фонотеке: «B»"  # «готово», а нового трека нет
    assert not api_import._can_requeue(task)  # the twin is still there
    library.delete_track("A/Singles/B.m4a")
    assert api_import._can_requeue(task)


def test_second_disc_is_not_written_as_2_of_1(app, monkeypatch):
    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x"})
    deezer(
        app,
        monkeypatch,
        enrich.TrackInfo(album="Double", artists=["A"], track_number=3, disc_number=2),
    )
    covers(app, monkeypatch)

    run(app)

    assert MP4(config.LIBRARY / "A/Singles/B.m4a").tags["disk"] == [(2, 0)]


# ---------------------------------------------------------------------------
# The source link travels inside the file
# ---------------------------------------------------------------------------


def test_the_video_link_is_written_into_the_file(app, monkeypatch):
    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x"})
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)

    run(app)

    assert library.read_tags(config.LIBRARY / "A/Singles/B.m4a")["source"] == URL
    library.invalidate_library_index()
    assert library.find_by_source(URL) == "A/Singles/B.m4a"


@pytest.mark.parametrize("suffix", [".mp3", ".flac", ".opus"])
def test_the_link_round_trips_in_every_format(tmp_path, suffix):
    import subprocess

    path = tmp_path / f"t{suffix}"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(FIXTURE), str(path)], check=True)

    ingest.write_source(path, URL)

    assert library.read_tags(path)["source"] == URL


def test_a_link_already_in_the_library_is_not_downloaded_again(app, monkeypatch):
    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x"})
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)
    run(app)

    # The task table is lost (a new database), the file is still there.
    runtime.DB_PATH.unlink()
    db.db_init()
    library.invalidate_library_index()
    downloads = []
    monkeypatch.setattr(ingest, "yt_meta", lambda url: downloads.append(url))

    task = run(app)

    assert downloads == []
    assert task["status"] == "done"
    assert task["result_path"] == "A/Singles/B.m4a"
    assert URL not in runtime.PROCESSING_URLS


def test_a_finished_and_a_failed_task_reach_the_desktop(app, monkeypatch):
    from adder import notify

    added, failed = [], []
    monkeypatch.setattr(notify, "track_added", lambda a, t: added.append((a, t)))
    monkeypatch.setattr(notify, "track_failed", lambda n, r: failed.append((n, r)))
    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x"})
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)
    run(app)

    def private(url):
        raise RuntimeError("ERROR: [youtube] x: Private video")

    monkeypatch.setattr(ingest, "yt_meta", private)
    run(app, "https://www.youtube.com/watch?v=gone")

    assert added == [("A", "B")]
    assert failed == [("https://www.youtube.com/watch?v=gone", "видео недоступно")]


def test_a_new_track_gets_replaygain_and_the_player_gets_it_with_the_link(app, monkeypatch):
    from fastapi.testclient import TestClient

    from adder import app as app_module

    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x"})
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)
    run(app)

    library.invalidate_library_index()
    assert library.library_index()[0]["gain"] == pytest.approx(3.9, abs=0.2)

    monkeypatch.setattr(config, "API_TOKEN", "test-secret")
    with TestClient(app_module.app) as client:
        response = client.get(
            "/api/stream-url",
            params={"path": "A/Singles/B.m4a"},
            headers={"Authorization": "Bearer test-secret"},
        )
    assert response.status_code == 200
    assert response.json()["gain"] == pytest.approx(3.9, abs=0.2)


# ---------------------------------------------------------------------------
# Editing tags by hand
# ---------------------------------------------------------------------------


def _client(monkeypatch):
    from fastapi.testclient import TestClient

    from adder import app as app_module

    monkeypatch.setattr(config, "API_TOKEN", "test-secret")
    monkeypatch.setattr(runtime, "guard_real_library", lambda *a, **k: None)
    return TestClient(app_module.app)


AUTH = {"Authorization": "Bearer test-secret"}


def test_tags_can_be_corrected_without_moving_the_file_or_its_date(app, monkeypatch):
    youtube(app, monkeypatch, {"title": "Adele - Helo", "uploader": "x"})
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch, fallback_cover=PNG)
    run(app)
    path = config.LIBRARY / "Adele/Singles/Helo.m4a"
    arrived = path.stat().st_mtime_ns

    with _client(monkeypatch) as client:
        response = client.patch(
            "/api/track",
            json={
                "path": "Adele/Singles/Helo.m4a",
                "title": "Hello",
                "artists": ["Adele", "Guest"],
                "album": "25",
            },
            headers=AUTH,
        )

    assert response.status_code == 200, response.text
    assert response.json()["title"] == "Hello"
    assert response.json()["cover"] == "kept"
    tags = MP4(path).tags
    assert tags["\xa9nam"] == ["Hello"]
    assert tags["\xa9ART"] == ["Adele", "Guest"]
    assert tags["\xa9alb"] == ["25"]
    assert tags["covr"][0].imageformat == MP4Cover.FORMAT_PNG  # untouched
    assert path.stat().st_mtime_ns == arrived


@pytest.mark.parametrize(
    ("cached", "asked_again"),
    [
        ({"found": False, "at": time.time(), "rules": 99}, True),
        ({"found": True, "plain": "слова", "at": 1}, False),  # найденное не теряем
        ({"found": False, "chosen": True, "at": 1}, False),  # «текст убран» руками
    ],
)
def test_missing_lyrics_are_looked_up_under_the_corrected_name(
    app, monkeypatch, cached, asked_again
):
    """Текста не было у «Helo»; поправили на «Hello» — а «текста нет» держалось две недели."""
    song = config.LIBRARY / "Adele/Singles/Helo.m4a"
    song.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(FIXTURE, song)
    rel = "Adele/Singles/Helo.m4a"
    lyrics._store(rel, cached)
    asked = []
    monkeypatch.setattr(
        lyrics, "_ask", lambda artist, title, *_: asked.append(title) or {"plainLyrics": "привет"}
    )
    with _client(monkeypatch) as client:
        body = {"path": rel, "title": "Hello", "artists": ["Adele"], "album": ""}
        assert client.patch("/api/track", json=body, headers=AUTH).status_code == 200
    lyrics.for_track(rel)
    assert asked == (["Hello"] if asked_again else [])


def test_the_cover_can_be_looked_up_again(app, monkeypatch):
    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x"})
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)
    run(app)
    deezer(app, monkeypatch, enrich.TrackInfo(album="X", artists=["A"], cover_url="https://dz/c"))
    monkeypatch.setattr(ingest, "fetch_cover_url", lambda url: (JPEG, "jpg"))

    with _client(monkeypatch) as client:
        response = client.patch(
            "/api/track",
            json={"path": "A/Singles/B.m4a", "title": "B", "artists": ["A"], "refetch_cover": True},
            headers=AUTH,
        )

    assert response.json()["cover"] == "updated"
    assert bytes(MP4(config.LIBRARY / "A/Singles/B.m4a").tags["covr"][0]) == JPEG


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"path": "A/Singles/B.m4a", "title": " ", "artists": ["A"]}, 400),
        ({"path": "A/Singles/B.m4a", "title": "B", "artists": [" "]}, 400),
        ({"path": "../outside.m4a", "title": "B", "artists": ["A"]}, 400),
        ({"path": "A/Singles/missing.m4a", "title": "B", "artists": ["A"]}, 404),
    ],
)
def test_bad_edits_are_refused(app, monkeypatch, body, status):
    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x"})
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)
    run(app)

    with _client(monkeypatch) as client:
        assert client.patch("/api/track", json=body, headers=AUTH).status_code == status
        assert client.patch("/api/track", json=body).status_code == 401


# ---------------------------------------------------------------------------
# After the move: the track is in the library, nothing may fail the task now
# ---------------------------------------------------------------------------


def _replace(app, monkeypatch, replace_of):
    """Замена, которая ложится на НОВЫЙ путь. С 20.12 замена MP4 → MP4 берёт
    имена старого трека и встаёт на его путь (test_replace_link); новый путь —
    когда имена не перенести (другой контейнер), и всё, что здесь проверяется,
    нужно именно ему."""
    monkeypatch.setattr(ingest, "_keep_old_names", lambda old, new: None)
    url = "https://www.youtube.com/watch?v=def456"
    youtube(app, monkeypatch, {"title": "A - New", "uploader": "x"})
    tid = db.db_exec(
        "INSERT INTO tasks(url, status, replace_of) VALUES(?, 'queued', ?)", (url, replace_of)
    ).lastrowid
    adder_queue.process(tid, url)
    return db.db_query("SELECT * FROM tasks WHERE id = ?", (tid,))[0]


def test_a_replacement_carries_plays_and_lyrics_to_the_new_file(app, monkeypatch):
    """Подборки переходили на новый файл, а прослушивания и выбранный руками
    текст оставались у старого — в корзине."""
    from adder import lyrics, playlists

    monkeypatch.setattr(playlists, "HISTORY_DIR", config.LIBRARY.parent / "history")
    monkeypatch.setattr(runtime, "guard_real_library", lambda *a, **k: None)
    youtube(app, monkeypatch, {"title": "A - Old", "uploader": "x"})
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)
    run(app)
    old = "A/Singles/Old.m4a"
    db.db_exec(
        "INSERT INTO plays(path, played_at, played_seconds) VALUES(?, '2026-10-01 20:00:00', 90)",
        (old,),
    )
    lyrics._write(old, {"found": True, "chosen": True, "plain": "la la", "at": 1.0})

    task = _replace(app, monkeypatch, old)

    assert task["status"] == "done", task["error"]
    assert [r["path"] for r in db.db_query("SELECT path FROM plays")] == ["A/Singles/New.m4a"]
    assert lyrics.for_track("A/Singles/New.m4a")["plain"] == "la la"


def test_an_odd_playlist_file_does_not_fail_a_replacement(app, monkeypatch):
    from adder import playlists

    monkeypatch.setattr(playlists, "HISTORY_DIR", config.LIBRARY.parent / "history")
    monkeypatch.setattr(runtime, "guard_real_library", lambda *a, **k: None)
    youtube(app, monkeypatch, {"title": "A - Old", "uploader": "x"})
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)
    run(app)
    playlists.create("Вечер", ["A/Singles/Old.m4a"])
    (config.LIBRARY / ".sync-conflict.m3u").write_text("#EXTM3U\nA/Singles/Old.m4a\n")

    task = _replace(app, monkeypatch, "A/Singles/Old.m4a")

    assert task["status"] == "done", task["error"]
    assert [e.path for e in playlists.read("Вечер").entries] == ["A/Singles/New.m4a"]
    # The odd file could not be rewritten and still lists the old track: the
    # old file stays instead of leaving that line pointing into the trash.
    assert (config.LIBRARY / "A/Singles/Old.m4a").is_file()
    assert ".sync-conflict.m3u" in (task["warning"] or "")


def test_a_replacement_with_every_playlist_rewritten_trashes_the_old_file(app, monkeypatch):
    from adder import playlists

    monkeypatch.setattr(playlists, "HISTORY_DIR", config.LIBRARY.parent / "history")
    monkeypatch.setattr(runtime, "guard_real_library", lambda *a, **k: None)
    youtube(app, monkeypatch, {"title": "A - Old", "uploader": "x"})
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)
    run(app)
    playlists.create("Вечер", ["A/Singles/Old.m4a"])

    task = _replace(app, monkeypatch, "A/Singles/Old.m4a")

    assert task["status"] == "done", task["error"]
    assert not (config.LIBRARY / "A/Singles/Old.m4a").exists()
    assert not task["warning"]


def test_a_failure_after_the_move_does_not_fail_the_stored_track(app, monkeypatch):
    from adder import analysis

    def broken(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(analysis, "analyse_track", broken)
    monkeypatch.setattr(ingest, "_apply_replacement", broken)
    monkeypatch.setattr(library, "invalidate_library_index", broken)
    # Замена: только у неё есть что «не заменить».
    monkeypatch.setattr(ingest, "_replace_of", lambda _tid: "A/Singles/Old.m4a")
    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x"})
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)

    task = run(app)

    assert task["status"] == "done", task["error"]
    assert task["result_path"] == "A/Singles/B.m4a"
    assert "не заменён" in task["warning"]
    assert task["replace_outcome"] == 0
    assert library_files(app) == [Path("A/Singles/B.m4a")]


def test_a_symlinked_library_path_still_finishes_the_task(app, monkeypatch, tmp_path):
    """Файл ложился на место, а задача падала на relative_to — и пробовалась снова."""
    real = tmp_path / "disk"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    monkeypatch.setattr(config, "LIBRARY", link)
    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x"})
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)

    task = run(app)

    assert task["status"] == "done", task["error"]
    assert task["result_path"] == "A/Singles/B.m4a"


def test_a_cover_looked_up_again_gets_a_new_thumbnail(app, monkeypatch):
    """Правка тегов возвращает файлу mtime — миниатюра по «путь|mtime|размер»
    оставалась от старой обложки навсегда."""
    import subprocess

    def jpeg(color):
        return subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color={color}:s=64x64",
             "-frames:v", "1", "-f", "mjpeg", "pipe:1"],
            capture_output=True,
            check=True,
        ).stdout  # fmt: skip

    red, blue = jpeg("red"), jpeg("blue")
    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x"})
    deezer(app, monkeypatch, None)
    monkeypatch.setattr(ingest, "fetch_cover_url", lambda url: (None, None))
    monkeypatch.setattr(ingest, "fetch_cover", lambda a, t, th: (red, "jpg"))
    run(app)
    query = {"path": "A/Singles/B.m4a", "size": 96}
    with _client(monkeypatch) as client:
        before = client.get("/api/cover", params=query, headers=AUTH).content
        monkeypatch.setattr(ingest, "get_hd_cover", lambda a, t: (blue, "jpg"))
        edit = {"path": "A/Singles/B.m4a", "title": "B", "artists": ["A"], "refetch_cover": True}
        assert client.patch("/api/track", json=edit, headers=AUTH).json()["cover"] == "updated"
        after = client.get("/api/cover", params=query, headers=AUTH).content

    assert after != before


def test_thumbnails_pregenerated_on_ingest(app, monkeypatch):
    """The list's 96 and the tile's 300 are made when the track is added, not
    on its first scroll past."""
    import hashlib
    import subprocess

    red = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=400x400",
         "-frames:v", "1", "-f", "mjpeg", "pipe:1"],
        capture_output=True,
        check=True,
    ).stdout  # fmt: skip
    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x"})
    deezer(app, monkeypatch, None)
    monkeypatch.setattr(ingest, "fetch_cover_url", lambda url: (None, None))
    monkeypatch.setattr(ingest, "fetch_cover", lambda a, t, th: (red, "jpg"))
    assert run(app)["status"] == "done"

    art = MP4(config.LIBRARY / "A/Singles/B.m4a").tags["covr"][0]
    for size in (96, 300):
        key = hashlib.sha1(bytes(art) + f"|{size}".encode()).hexdigest()
        assert (runtime.THUMB_DIR / f"{key}.jpg").is_file(), size


def test_a_replacement_under_the_same_name_takes_the_old_path(app, monkeypatch):
    """23.10: новая версия с тем же именем ложилась рядом как «… (1)», и путь
    менялся у всего, что его помнило: очередь на телефоне, скачанное. Теперь она встаёт на место старой, а та уезжает в корзину."""
    from adder import playlists

    monkeypatch.setattr(playlists, "HISTORY_DIR", config.LIBRARY.parent / "history")
    monkeypatch.setattr(runtime, "guard_real_library", lambda *a, **k: None)
    youtube(app, monkeypatch, {"title": "A - New", "uploader": "x"})
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)
    run(app)
    path = "A/Singles/New.m4a"
    before = (config.LIBRARY / path).read_bytes()
    playlists.create("Вечер", [path])
    db.db_exec(
        "INSERT INTO plays(path, played_at, played_seconds) VALUES(?, '2026-10-01 20:00:00', 90)",
        (path,),
    )

    task = _replace(app, monkeypatch, path)

    assert task["status"] == "done", task["error"]
    assert task["result_path"] == path
    assert (config.LIBRARY / path).read_bytes() != before
    assert (runtime.TRASH_DIR / path).read_bytes() == before
    assert sorted(p.name for p in (config.LIBRARY / "A/Singles").iterdir()) == ["New.m4a"]
    assert [e.path for e in playlists.read("Вечер").entries] == [path]
    assert [r["path"] for r in db.db_query("SELECT path FROM plays")] == [path]
    # «Похоже на уже имеющийся трек» — это же он и есть, заменённый.
    assert not task["warning"]


def test_a_replacement_in_place_rewrites_the_length_in_every_playlist(app, monkeypatch):
    """18.11: Cristoforo Colombo заменён на месте (31:28 → 1:35), а в подборке
    осталось #EXTINF:1888 — внешние плееры читают длину оттуда."""
    from adder import library, playlists

    monkeypatch.setattr(playlists, "HISTORY_DIR", config.LIBRARY.parent / "history")
    monkeypatch.setattr(runtime, "guard_real_library", lambda *a, **k: None)
    youtube(app, monkeypatch, {"title": "A - New", "uploader": "x"})
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)
    run(app)
    path = "A/Singles/New.m4a"
    playlists.create("Вечер", [path])
    playlists.create("Другая", ["A/Singles/Other.m4a"])
    stale = "#EXTM3U\n#EXTINF:1888,A - New (альбом целиком)\nA/Singles/New.m4a\n"
    (config.LIBRARY / "Вечер.m3u").write_text(stale, encoding="utf-8")
    other = (config.LIBRARY / "Другая.m3u").read_text(encoding="utf-8")

    task = _replace(app, monkeypatch, path)

    assert task["status"] == "done", task["error"]
    assert task["result_path"] == path
    text = (config.LIBRARY / "Вечер.m3u").read_text(encoding="utf-8")
    seconds = int(next(r for r in library.library_index() if r["path"] == path)["duration"])
    assert f"#EXTINF:{seconds},A - New\n" in text
    assert "1888" not in text
    assert playlists.parse(text) == [path]
    assert (config.LIBRARY / "Другая.m3u").read_text(encoding="utf-8") == other  # не тронута


def test_a_failed_move_in_place_puts_the_old_file_back(app, monkeypatch):
    monkeypatch.setattr(runtime, "guard_real_library", lambda *a, **k: None)
    monkeypatch.setattr(config, "MAX_RETRIES", 0)
    youtube(app, monkeypatch, {"title": "A - New", "uploader": "x"})
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch)
    run(app)
    path = config.LIBRARY / "A/Singles/New.m4a"
    before = path.read_bytes()
    real_replace = os.replace

    def failing(src, dst, *args, **kwargs):
        # Новый файл ложится на место старого (старый уже отложен) — отказ тут.
        if Path(dst) == path and Path(src).parent == runtime.TMP_DIR:
            raise OSError("disk full")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", failing)
    task = _replace(app, monkeypatch, "A/Singles/New.m4a")

    assert task["status"] == "error"
    assert path.read_bytes() == before
    assert sorted(p.name for p in path.parent.iterdir()) == ["New.m4a"]


def test_a_retry_starts_without_the_previous_attempts_file(app, monkeypatch):
    """Попытка упала после скачивания: её файл не должен лежать в tmp, пока
    идёт следующая (а у загрузки с другим именем — до чистки по сроку)."""
    monkeypatch.setattr(config, "MAX_RETRIES", 2)
    monkeypatch.setattr(config, "RETRY_BACKOFF_BASE", 0.0)
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch, fallback_cover=PNG)
    monkeypatch.setattr(ingest, "yt_meta", lambda url: {"id": "abc123", "title": "A - B"})
    attempts = []

    def download(url, vid):
        # Свой файл у каждой попытки; прежний к этому моменту уже убран.
        assert not list(runtime.TMP_DIR.glob("*_processing.*")), "leftover of the previous attempt"
        target = runtime.TMP_DIR / f"try{len(attempts)}.m4a"
        shutil.copy(FIXTURE, target)
        attempts.append(target)
        return target

    monkeypatch.setattr(ingest, "yt_download", download)
    real_ingest = ingest.ingest_temp_file

    def flaky(tid, temp_path, *args):
        if len(attempts) == 1:
            raise TimeoutError("Read timed out")
        return real_ingest(tid, temp_path, *args)

    monkeypatch.setattr(ingest, "ingest_temp_file", flaky)

    task = run(app)

    assert task["status"] == "done", task["error"]
    assert len(attempts) == 2
    assert not attempts[0].exists()


def _break_the_copy_half_way(monkeypatch):
    """Диск «другой»: rename в фонотеку не проходит, а копирование рвётся на полпути."""
    import errno
    import os

    real_rename, real_replace = os.rename, os.replace

    def crossing(real):
        def move(src, dst, *args, **kwargs):
            if Path(dst).is_relative_to(config.LIBRARY) and Path(src).is_relative_to(
                runtime.TMP_DIR
            ):
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real(src, dst, *args, **kwargs)

        return move

    # Что лежало в фонотеке под именем трека в тот миг, когда копирование оборвалось.
    seen = []

    def broken():
        seen.append(sorted(p.name for p in config.LIBRARY.rglob("*.m4a")))
        raise OSError(errno.ENOSPC, "No space left on device")

    real_copyfile, real_copyfileobj = shutil.copyfile, shutil.copyfileobj

    def half_file(src, dst, *args, **kwargs):  # так копирует shutil.move
        if not Path(dst).is_relative_to(config.LIBRARY):
            return real_copyfile(src, dst, *args, **kwargs)
        with open(src, "rb") as source, open(dst, "wb") as target:
            target.write(source.read(100))
        broken()

    def half_stream(fsrc, fdst, *args, **kwargs):  # так копирует ingest.move_atomic
        if not Path(fdst.name).is_relative_to(config.LIBRARY):
            return real_copyfileobj(fsrc, fdst, *args, **kwargs)
        fdst.write(fsrc.read(100))
        fdst.flush()
        broken()

    monkeypatch.setattr(os, "rename", crossing(real_rename))
    monkeypatch.setattr(os, "replace", crossing(real_replace))
    monkeypatch.setattr(shutil, "copyfile", half_file)
    monkeypatch.setattr(shutil, "copyfileobj", half_stream)
    return seen


def test_a_copy_that_breaks_half_way_leaves_nothing_in_the_library(app, monkeypatch):
    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x"})
    deezer(app, monkeypatch, None)
    covers(app, monkeypatch, fallback_cover=PNG)
    seen = _break_the_copy_half_way(monkeypatch)

    task = run(app)

    assert task["status"] == "error"
    assert seen == [[]], "a half-copied file sat under the track's own name"
    assert [p for p in config.LIBRARY.rglob("*") if p.is_file()] == []
    library.invalidate_library_index()
    assert library.library_index() == []


def test_a_copy_between_disks_lands_whole_and_leaves_no_temp_file(app, monkeypatch):
    import errno
    import os

    real_replace = os.replace
    crossed = []

    def replace(src, dst, *args, **kwargs):
        if not crossed and Path(src).is_relative_to(runtime.TMP_DIR):
            crossed.append(src)
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    source = runtime.TMP_DIR / "t.m4a"
    shutil.copy(FIXTURE, source)
    target = config.LIBRARY / "t.m4a"

    ingest.move_atomic(source, target)

    assert crossed
    assert target.read_bytes() == FIXTURE.read_bytes()
    assert not source.exists()
    assert [p.name for p in config.LIBRARY.iterdir()] == ["t.m4a"]


def test_an_uppercase_file_already_in_the_library_is_found_as_a_duplicate(app):
    held = config.LIBRARY / "A" / "Singles" / "B.M4A"
    held.parent.mkdir(parents=True)
    shutil.copy(FIXTURE, held)
    copy = runtime.TMP_DIR / "again.m4a"
    shutil.copy(FIXTURE, copy)

    assert ingest.find_duplicate_library_file(copy) == held


def _two_covers(monkeypatch):
    import subprocess

    def jpeg(color):
        return subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color={color}:s=64x64",
             "-frames:v", "1", "-f", "mjpeg", "pipe:1"],
            capture_output=True,
            check=True,
        ).stdout  # fmt: skip

    return jpeg("red"), jpeg("blue")


def test_a_cover_with_its_version_is_cached_for_good_and_a_stale_version_is_not(app, monkeypatch):
    red, blue = _two_covers(monkeypatch)
    youtube(app, monkeypatch, {"title": "A - B", "uploader": "x"})
    deezer(app, monkeypatch, None)
    monkeypatch.setattr(ingest, "fetch_cover_url", lambda url: (None, None))
    monkeypatch.setattr(ingest, "fetch_cover", lambda a, t, th: (red, "jpg"))
    run(app)
    path = "A/Singles/B.m4a"
    query = {"path": path, "size": 96}
    forever = "private, max-age=31536000, immutable"
    with _client(monkeypatch) as client:
        old = library.row_for(path)["stamp"]

        plain = client.get("/api/cover", params=query, headers=AUTH)
        versioned = client.get("/api/cover", params={**query, "v": old}, headers=AUTH)
        wrong = client.get("/api/cover", params={**query, "v": "0-0-0"}, headers=AUTH)
        assert plain.headers["cache-control"] == "private, max-age=86400"
        assert versioned.headers["cache-control"] == forever
        assert wrong.headers["cache-control"] == "private, max-age=86400"

        # Заменили обложку: у файла новая версия, у старой ссылки вечного кэша нет.
        monkeypatch.setattr(ingest, "get_hd_cover", lambda a, t: (blue, "jpg"))
        edit = {"path": path, "title": "B", "artists": ["A"], "refetch_cover": True}
        assert client.patch("/api/track", json=edit, headers=AUTH).json()["cover"] == "updated"
        library.invalidate_library_index()
        new = library.row_for(path)["stamp"]
        stale = client.get("/api/cover", params={**query, "v": old}, headers=AUTH)
        fresh = client.get("/api/cover", params={**query, "v": new}, headers=AUTH)

    assert new != old
    assert stale.headers["cache-control"] == "private, max-age=86400"
    assert fresh.headers["cache-control"] == forever
    assert fresh.content != versioned.content
