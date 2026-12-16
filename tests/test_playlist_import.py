"""Импорт плейлиста в фоне: ответ сразу, потолок очереди, ход и итог.

Свойства (каждое — тест ниже):
  1. POST отвечает сразу, не дожидаясь поиска; номер задания работает как GET.
  2. Очередь никогда не длиннее MAX_QUEUE_SIZE; что не влезло — посчитано.
  3. Ничто не теряется: прочитано = встало + уже было + не нашлось + не влезло.
  4. YouTube: yt-dlp получает --playlist-end (не разбирает «Микс» целиком).
  5. Spotify при полной очереди остальное не ищет.
  6. Упавшее задание — состояние «ошибка», а не вечное «идёт».
  7. Номера нет (после перезапуска) — 404, не «идёт».
  8. Тот же адрес не запускает второе задание; больше MAX_RUNNING — 429.
  9. Ход виден, пока работа идёт.
"""

import threading
import time

import pytest
from fastapi.testclient import TestClient

from adder import config, covers, ingest, library, playlist_import, playlists, runtime, sources

SPOTIFY = "https://open.spotify.com/playlist/3HmDyWuVf4ahwjDLLvovv1"
YOUTUBE = "https://www.youtube.com/playlist?list=PLaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "API_TOKEN", "test-secret")
    monkeypatch.setattr(config, "MAX_WORKERS", 0)
    monkeypatch.setattr(config, "LIBRARY", tmp_path / "library")
    monkeypatch.setattr(runtime, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(runtime, "TMP_DIR", tmp_path / "tmp")
    monkeypatch.setattr(runtime, "TRASH_DIR", tmp_path / "trash")
    monkeypatch.setattr(playlists, "HISTORY_DIR", tmp_path / "history")
    monkeypatch.setattr(covers, "COVERS_DIR", tmp_path / "covers")
    config.LIBRARY.mkdir(parents=True)
    runtime.TMP_DIR.mkdir(parents=True)
    runtime.PROCESSING_URLS.clear()
    library.invalidate_library_index()
    # Очередь — состояние процесса: пустая у каждого теста.
    while not runtime.TASK_QUEUE.empty():
        runtime.TASK_QUEUE.get_nowait()
        runtime.TASK_QUEUE.task_done()
    from adder import app as app_module

    with TestClient(app_module.app) as test_client:
        test_client.headers.update({"Authorization": "Bearer test-secret"})
        yield test_client
    while not runtime.TASK_QUEUE.empty():
        runtime.TASK_QUEUE.get_nowait()
        runtime.TASK_QUEUE.task_done()


def _video(i: int) -> str:
    return f"https://www.youtube.com/watch?v={i:011d}"


def _wait(client, job, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = client.get(f"/api/import-playlist/{job}").json()
        if body["state"] != "running":
            return body
        time.sleep(0.02)
    raise AssertionError("задание не закончилось")


def _spotify(monkeypatch, count):
    cands = [sources.Candidate(f"A{i}", f"T{i}", 100) for i in range(count)]
    monkeypatch.setattr(sources, "spotify_playlist", lambda url: (cands, False))
    return cands


def test_the_post_answers_at_once_while_the_search_is_still_running(client, monkeypatch):
    _spotify(monkeypatch, 3)
    release = threading.Event()
    asked = threading.Event()

    def slow(candidate):
        asked.set()
        release.wait(5)
        return {"url": _video(int(candidate.title[1:]))}

    monkeypatch.setattr(sources, "best_youtube_match", slow)
    started = time.monotonic()
    response = client.post("/api/import-playlist", json={"url": SPOTIFY})
    took = time.monotonic() - started
    try:
        assert response.status_code == 202
        assert took < 2, "запрос дождался поиска"
        body = response.json()
        assert body["state"] == "running"
        assert asked.wait(5)
        # 9: ход виден, пока работа идёт.
        seen = client.get(f"/api/import-playlist/{body['job']}").json()
        assert seen["state"] == "running"
        assert seen["read"] == 3
    finally:
        release.set()
    final = _wait(client, body["job"])
    assert (final["state"], final["queued"], final["done"]) == ("done", 3, 3)


def test_the_queue_never_grows_past_the_ceiling_and_the_rest_is_counted(client, monkeypatch):
    monkeypatch.setattr(config, "MAX_QUEUE_SIZE", 3)
    monkeypatch.setattr(
        sources, "youtube_playlist", lambda url, limit=None: [_video(i) for i in range(10)]
    )

    started = client.post("/api/import-playlist", json={"url": YOUTUBE})
    final = _wait(client, started.json()["job"])

    assert runtime.TASK_QUEUE.qsize() == 3
    assert (final["queued"], final["not_fit"]) == (3, 7)
    assert "7" in final["note"]
    # 3: ничего не потеряно.
    assert (
        final["read"]
        == final["queued"] + final["already"] + len(final["unmatched"]) + final["not_fit"]
    )


def test_a_queue_that_is_already_nearly_full_leaves_only_the_room_that_is_left(client, monkeypatch):
    monkeypatch.setattr(config, "MAX_QUEUE_SIZE", 5)
    for i in range(100, 104):
        runtime.TASK_QUEUE.put((i, f"x{i}"))
    monkeypatch.setattr(
        sources, "youtube_playlist", lambda url, limit=None: [_video(i) for i in range(4)]
    )

    final = _wait(client, client.post("/api/import-playlist", json={"url": YOUTUBE}).json()["job"])

    assert runtime.TASK_QUEUE.qsize() == 5
    assert (final["queued"], final["not_fit"]) == (1, 3)


def test_yt_dlp_is_told_where_to_stop(client, monkeypatch):
    monkeypatch.setattr(config, "MAX_QUEUE_SIZE", 7)
    seen = []

    class Done:
        returncode = 0
        stdout = '{"entries": []}'
        stderr = ""

    monkeypatch.setattr(ingest, "run_yt_dlp", lambda args, **kw: seen.append(args) or Done())

    final = _wait(client, client.post("/api/import-playlist", json={"url": YOUTUBE}).json()["job"])

    assert final["state"] == "done"
    args = seen[0]
    assert args[args.index("--playlist-end") + 1] == "7"


def test_a_playlist_cut_by_the_limit_says_so(client, monkeypatch):
    monkeypatch.setattr(config, "MAX_QUEUE_SIZE", 4)
    monkeypatch.setattr(
        sources, "youtube_playlist", lambda url, limit=None: [_video(i) for i in range(limit)]
    )

    final = _wait(client, client.post("/api/import-playlist", json={"url": YOUTUBE}).json()["job"])

    assert final["truncated"] is True
    assert final["queued"] == 4


def test_spotify_does_not_search_for_what_has_no_room(client, monkeypatch):
    monkeypatch.setattr(config, "MAX_QUEUE_SIZE", 2)
    _spotify(monkeypatch, 6)
    searched = []

    def match(candidate):
        searched.append(candidate.title)
        return None if candidate.title == "T0" else {"url": _video(int(candidate.title[1:]))}

    monkeypatch.setattr(sources, "best_youtube_match", match)

    final = _wait(client, client.post("/api/import-playlist", json={"url": SPOTIFY}).json()["job"])

    assert runtime.TASK_QUEUE.qsize() == 2
    assert final["unmatched"] == [{"artist": "A0", "title": "T0"}]
    assert (final["queued"], final["not_fit"]) == (2, 3)
    assert searched == ["T0", "T1", "T2"], "искали то, что некуда ставить"
    assert (
        final["read"]
        == final["queued"] + final["already"] + len(final["unmatched"]) + final["not_fit"]
    )


def test_a_failing_job_ends_as_an_error_not_as_running_for_ever(client, monkeypatch):
    def boom(url, limit=None):
        raise RuntimeError("yt-dlp упал")

    monkeypatch.setattr(sources, "youtube_playlist", boom)

    final = _wait(client, client.post("/api/import-playlist", json={"url": YOUTUBE}).json()["job"])

    assert final["state"] == "error"
    assert "yt-dlp упал" in final["error"]


def test_an_unknown_job_is_a_404_which_is_what_a_restart_leaves(client, monkeypatch):
    monkeypatch.setattr(sources, "youtube_playlist", lambda url, limit=None: [])
    job = client.post("/api/import-playlist", json={"url": YOUTUBE}).json()["job"]
    _wait(client, job)
    assert client.get(f"/api/import-playlist/{job}").status_code == 200

    playlist_import._JOBS.clear()  # перезапуск службы стирает задания из памяти

    assert client.get(f"/api/import-playlist/{job}").status_code == 404
    assert client.get("/api/import-playlist/nope").status_code == 404


def test_the_status_needs_the_token(client):
    assert client.get("/api/import-playlist/x", headers={"Authorization": ""}).status_code == 401


def test_the_same_link_does_not_start_a_second_job_and_too_many_are_refused(client, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(sources, "youtube_playlist", lambda url, limit=None: release.wait(5) and [])
    try:
        first = client.post("/api/import-playlist", json={"url": YOUTUBE}).json()
        again = client.post("/api/import-playlist", json={"url": YOUTUBE}).json()
        assert again["job"] == first["job"]
        for n in range(playlist_import.MAX_RUNNING - 1):
            other = f"https://www.youtube.com/playlist?list=PL{n:032d}"
            assert client.post("/api/import-playlist", json={"url": other}).status_code == 202
        extra = "https://www.youtube.com/playlist?list=PL" + "z" * 32
        assert client.post("/api/import-playlist", json={"url": extra}).status_code == 429
    finally:
        release.set()
        for job in list(playlist_import._JOBS):
            _wait(client, job)
