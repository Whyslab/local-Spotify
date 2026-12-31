import os
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from adder import api_import, api_shuffle, api_stats, config, db, ingest, runtime
from adder import queue as adder_queue


@pytest.fixture()
def app_module(tmp_path, monkeypatch):
    """
    Import app with an isolated temporary SQLite database.
    No real YouTube downloads are performed by these tests.
    """
    monkeypatch.setenv("API_TOKEN", "test-secret")

    import sys

    project_root = str(Path(__file__).resolve().parents[1])
    if project_root not in sys.path:
        sys.path.insert(0, project_root)

    import importlib

    app_module = importlib.import_module("adder.app")

    # Isolate authentication from the real production token in adder/.env.
    monkeypatch.setattr(config, "API_TOKEN", "test-secret")

    # Disable background workers for API unit tests.
    # Worker execution is covered by dedicated worker tests below.
    monkeypatch.setattr(config, "MAX_WORKERS", 0)

    # Isolate database from the real project database.
    monkeypatch.setattr(
        runtime,
        "DB_PATH",
        tmp_path / "test.db",
    )

    # Isolate temporary files.
    monkeypatch.setattr(
        runtime,
        "TMP_DIR",
        tmp_path / "tmp",
    )

    # Isolate the music library. Without this, /health's "is the library
    # folder present" check depends on whether ~/Music/Normalized Library
    # already exists on whatever machine runs the tests - true on a
    # machine with a real library, false on a clean checkout or CI runner
    # (see ci.yml, which points LIBRARY_PATH at a directory that is never
    # created). That made this fixture non-hermetic.
    monkeypatch.setattr(
        config,
        "LIBRARY",
        tmp_path / "library",
    )

    runtime.PROJECT.mkdir(parents=True, exist_ok=True)
    runtime.TMP_DIR.mkdir(parents=True, exist_ok=True)
    config.LIBRARY.mkdir(parents=True, exist_ok=True)

    return app_module


@pytest.fixture()
def client(app_module):
    with TestClient(app_module.app) as client:
        yield client


def auth_headers():
    return {"Authorization": "Bearer test-secret"}


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


def test_tasks_requires_auth(client):
    response = client.get("/api/tasks")

    assert response.status_code == 401


def test_tasks_rejects_wrong_token(client):
    response = client.get(
        "/api/tasks",
        headers={"Authorization": "Bearer wrong-token"},
    )

    assert response.status_code == 401


def test_tasks_accepts_correct_token(client):
    response = client.get(
        "/api/tasks",
        headers=auth_headers(),
    )

    assert response.status_code == 200
    assert response.json() == []


def test_add_requires_auth(client):
    response = client.post(
        "/api/add",
        json={"links": ["https://www.youtube.com/watch?v=test-auth"]},
    )

    assert response.status_code == 401


def test_add_rejects_wrong_token(client):
    response = client.post(
        "/api/add",
        json={"links": ["https://www.youtube.com/watch?v=test-auth"]},
        headers={"Authorization": "Bearer wrong-token"},
    )

    assert response.status_code == 401


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


def test_add_accepts_valid_youtube_url(client):
    response = client.post(
        "/api/add",
        json={"links": ["https://www.youtube.com/watch?v=test-valid"]},
        headers=auth_headers(),
    )

    assert response.status_code == 200

    body = response.json()

    assert "added" in body
    assert len(body["added"]) == 1
    assert isinstance(body["added"][0], int)


def test_tasks_returns_added_task(client):
    add_response = client.post(
        "/api/add",
        json={"links": ["https://www.youtube.com/watch?v=test-task"]},
        headers=auth_headers(),
    )

    assert add_response.status_code == 200

    response = client.get(
        "/api/tasks",
        headers=auth_headers(),
    )

    assert response.status_code == 200

    tasks = response.json()

    assert len(tasks) == 1
    assert tasks[0]["url"] == "https://www.youtube.com/watch?v=test-task"
    assert tasks[0]["status"] == "queued"


def test_duplicate_url_is_not_added_twice(client):
    url = "https://www.youtube.com/watch?v=test-duplicate"

    first = client.post(
        "/api/add",
        json={"links": [url]},
        headers=auth_headers(),
    )

    second = client.post(
        "/api/add",
        json={"links": [url]},
        headers=auth_headers(),
    )

    assert first.status_code == 200
    assert second.status_code == 200

    assert len(first.json()["added"]) == 1
    assert second.json()["added"] == []


def _library_track(rel, artist, title, source=""):
    """Настоящий файл в фонотеке теста — с тегами и ссылкой, откуда он."""
    import shutil

    from mutagen.mp4 import MP4

    from adder import ingest, library

    path = config.LIBRARY / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(Path(__file__).parent / "fixtures" / "tone.m4a", path)
    tags = MP4(path)
    tags["\xa9ART"], tags["\xa9nam"] = [artist], [title]
    tags.save()
    if source:
        ingest.write_source(path, source)
    library.invalidate_library_index()
    return rel


def test_a_link_already_in_the_library_is_named_and_not_just_ignored(client):
    """25–28.12.2026 «Бла бла бла» и «Гной» добавляли по три раза: ответ был
    пустым, кнопка говорила «В очереди», а трек давно лежал в фонотеке."""
    url = "https://www.youtube.com/watch?v=blablabla11"
    rel = _library_track("Scally/Singles/БлаБлаБла.m4a", "Scally", "БлаБлаБла")
    db.db_exec("INSERT INTO tasks(url, status, result_path) VALUES (?, 'done', ?)", (url, rel))

    body = client.post("/api/add", json={"links": [url]}, headers=auth_headers()).json()

    assert body["added"] == []
    [skipped] = body["skipped"]
    assert (skipped["url"], skipped["why"]) == (url, "have")
    assert skipped["track"]["path"] == rel and skipped["track"]["title"] == "БлаБлаБла"
    assert "haystack" not in skipped["track"]


def test_a_link_on_its_way_is_named_too(client):
    url = "https://www.youtube.com/watch?v=onitsway111"
    new = "https://www.youtube.com/watch?v=brandnew111"
    client.post("/api/add", json={"links": [url]}, headers=auth_headers())

    body = client.post("/api/add", json={"links": [url, new]}, headers=auth_headers()).json()

    assert len(body["added"]) == 1
    assert body["skipped"] == [{"url": url, "why": "active"}]


def test_a_track_of_that_link_is_found_by_its_file_too(client):
    """Задачи нет (или её файл переименован), а трек по этой ссылке — вот он:
    второй раз его не качать."""
    url = "https://www.youtube.com/watch?v=bysource111"
    rel = _library_track("A/Singles/renamed.m4a", "A", "B", source=url)
    db.db_exec(
        "INSERT INTO tasks(url, status, result_path) VALUES (?, 'done', 'A/Singles/old.m4a')",
        (url,),
    )

    body = client.post("/api/add", json={"links": [url]}, headers=auth_headers()).json()

    assert body["added"] == [] and body["skipped"][0]["track"]["path"] == rel


def test_an_old_task_without_a_path_is_looked_up_not_believed(client):
    """До 18.09.2026 задача не помнила, куда лёг файл (таких в базе 209): трек
    давно удалён, а ссылка вечно отвечала «Уже есть»."""
    gone, by_name, by_link = (
        f"https://www.youtube.com/watch?v=oldpath{n}111" for n in ("a", "b", "c")
    )
    named = _library_track("A/Singles/B.m4a", "A", "B")
    _library_track("A/Singles/T.m4a", "A", "T (Audio)")  # хвост и в тегах самого файла
    linked = _library_track("C/Singles/D.m4a", "C", "Другое имя", source=by_link)
    old = ((gone, "X", "Удалён"), (by_name, "A, Z", "B (Audio)"), (by_link, "C", "D"))
    for url, artist, title in old:
        db.db_exec(
            "INSERT INTO tasks(url, status, artist, title) VALUES (?, 'done', ?, ?)",
            (url, artist, title),
        )

    [task] = db.db_query("SELECT * FROM tasks WHERE url = ?", (by_link,))
    assert not api_import._can_requeue(task)  # по ссылке в самом файле, имя у него другое
    assert not api_import._can_requeue({**task, "url": gone, "artist": "A", "title": "T (Audio)"})
    body = client.post(
        "/api/add", json={"links": [gone, by_name, by_link]}, headers=auth_headers()
    ).json()

    assert len(body["added"]) == 1
    assert [(s["url"], s["track"]["path"]) for s in body["skipped"]] == [
        (by_name, named),
        (by_link, linked),
    ]


def test_search_results_say_what_is_already_here(client, monkeypatch):
    from adder import sources

    have, active, new = (
        f"https://www.youtube.com/watch?v={name}"
        for name in ("have1111111", "wait1111111", "new11111111")
    )
    rel = _library_track("A/Singles/B.m4a", "A", "B")
    db.db_exec("INSERT INTO tasks(url, status, result_path) VALUES (?, 'done', ?)", (have, rel))
    client.post("/api/add", json={"links": [active]}, headers=auth_headers())
    found = [{"url": u, "title": "x", "channel": "", "duration": 1} for u in (have, active, new)]
    monkeypatch.setattr(sources, "search_youtube", lambda q, limit: [dict(row) for row in found])

    rows = client.get("/api/search", params={"q": "x"}, headers=auth_headers()).json()["results"]

    assert rows[0]["have"]["path"] == rel and "active" not in rows[0]
    assert rows[1]["active"] is True and "have" not in rows[1]
    assert rows[2] == found[2]


def test_a_task_put_back_in_the_queue_is_on_the_list(client):
    """Удалённый трек добавили снова: у задачи прежний номер, а список брал 50
    самых новых — и загрузки в нём не было вовсе."""
    old = "https://www.youtube.com/watch?v=oldoldold11"
    db.db_exec(
        "INSERT INTO tasks(url, status, result_path, updated_at)"
        " VALUES (?, 'done', 'A/Singles/gone.m4a', '2026-01-01 00:00:00')",
        (old,),
    )
    for n in range(60):
        db.db_exec(
            "INSERT INTO tasks(url, status, result_path, updated_at)"
            " VALUES (?, 'done', 'A/x.m4a', '2026-02-01 00:00:00')",
            (f"https://x/{n}",),
        )

    [tid] = client.post("/api/add", json={"links": [old]}, headers=auth_headers()).json()["added"]
    rows = client.get("/api/tasks", headers=auth_headers()).json()
    assert (rows[0]["id"], rows[0]["status"]) == (tid, "queued")

    # Скачалась — первая среди готовых, а не снова за пределами списка.
    db.task_update(tid, status="done")
    rows = client.get("/api/tasks", headers=auth_headers()).json()
    assert rows[0]["id"] == tid


def test_finished_tasks_stay_on_the_list_during_a_big_import(client):
    db.db_exec(
        "INSERT INTO tasks(url, status, result_path) VALUES ('https://x/d', 'done', 'A/x.m4a')"
    )
    db.db_exec("INSERT INTO tasks(url, status) VALUES ('https://x/e', 'error')")
    for n in range(70):
        db.db_exec("INSERT INTO tasks(url, status) VALUES (?, 'queued')", (f"https://x/{n}",))
    db.db_exec("INSERT INTO tasks(url, status) VALUES ('https://x/now', 'downloading')")

    rows = client.get("/api/tasks", headers=auth_headers()).json()

    assert rows[0]["url"] == "https://x/now"
    assert any(row["status"] == "done" for row in rows)
    assert len(rows) <= 100


def test_invalid_url_is_rejected(client):
    response = client.post(
        "/api/add",
        json={"links": ["https://example.com/not-youtube"]},
        headers=auth_headers(),
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Нужна ссылка на YouTube"


def test_a_bad_link_is_explained_in_russian_and_named_among_several(client):
    """iPhone test 24.10: «Aaaaa» answered «Invalid URL: URL must use http or https scheme»."""
    one = client.post("/api/add", json={"links": ["Aaaaa"]}, headers=auth_headers())
    assert one.json()["detail"] == "Это не ссылка — ссылка начинается с https://"

    many = client.post(
        "/api/add",
        json={"links": ["https://youtu.be/dQw4w9WgXcQ", "Aaaaa"]},
        headers=auth_headers(),
    )
    assert many.status_code == 400
    assert many.json()["detail"] == "Строка «Aaaaa»: Это не ссылка — ссылка начинается с https://"


def test_health_does_not_require_auth(client):
    response = client.get("/health")

    assert response.status_code == 200


# ---------------------------------------------------------------------------
# URL validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=abc123",
        "https://youtube.com/watch?v=xyz456",
        "https://m.youtube.com/watch?v=qwe789",
        "https://music.youtube.com/watch?v=asd987",
        "https://youtu.be/zxc654",
    ],
)
def test_supported_youtube_urls_are_accepted(client, url):
    response = client.post(
        "/api/add",
        json={"links": [url]},
        headers=auth_headers(),
    )

    assert response.status_code == 200
    assert len(response.json()["added"]) == 1


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/not-youtube",
        "https://vimeo.com/123456",
        "https://evil-youtube.com/watch?v=abc123",
        "https://youtube.com.evil.example/watch?v=abc123",
    ],
)
def test_non_youtube_urls_are_rejected(client, url):
    response = client.post(
        "/api/add",
        json={"links": [url]},
        headers=auth_headers(),
    )

    assert response.status_code == 400


# ---------------------------------------------------------------------------
# Security: XSS regression
# ---------------------------------------------------------------------------


WEB_DIR = Path(__file__).resolve().parent.parent / "web"
# Every script the page can load, found rather than listed: views.js (the whole
# «Обложка» look) was missing from a hand-written list and went unchecked.
WEB_SCRIPTS = sorted(
    p.relative_to(WEB_DIR).as_posix()
    for p in WEB_DIR.rglob("*.js")
    if not any(part.startswith(".") for part in p.relative_to(WEB_DIR).parts)
)
# The ones that put library data on the page must do it through the safe APIs.
ROW_BUILDERS = {"app.js", "player.js", "views.js"}


def test_the_script_list_covers_the_page():
    assert {"app.js", "player.js", "views.js", "offline.js", "look.js", "sw.js"} <= set(WEB_SCRIPTS)


@pytest.mark.parametrize("script", WEB_SCRIPTS)
def test_static_scripts_do_not_render_api_data_with_innerhtml(client, script):
    # The previous version of this test checked GET / (index.html), but
    # index.html only contains a <script src="/static/app.js"> tag - the
    # code that actually renders task.title/task.artist/task.url (all
    # derived from attacker-controlled YouTube metadata) lives in the
    # separately served app.js and was never inspected here. That let a
    # real stored-XSS regression (innerHTML template interpolation of
    # task fields, capable of exfiltrating the API token from
    # localStorage) ship silently. Check the files that matter -- player.js
    # renders playlist names and track titles from the same untrusted
    # sources, so it is under the same rule.
    response = client.get(f"/static/{script}")

    assert response.status_code == 200

    js = response.text

    # Task fields must be inserted through safe DOM APIs such as
    # textContent, never by assigning untrusted values to innerHTML.
    # (Checks for an actual assignment, not just the word - the file's
    # own comments legitimately mention innerHTML when explaining why
    # it's avoided.)
    assert re.search(r"\.innerHTML\s*=", js) is None
    # The other ways a string becomes markup. DOMParser is allowed only for
    # the icon set, which is parsed as SVG from constants in the file.
    assert (
        re.search(r"\.innerHTML\s*\+=|\.outerHTML\s*=|insertAdjacentHTML|document\.write", js)
        is None
    )
    assert '"text/html"' not in js
    # The two that build rows out of library data must use the safe APIs;
    # offline.js and look.js render no such data, only the absence is checked.
    if script in ROW_BUILDERS:
        assert "textContent" in js
        assert "replaceChildren" in js


def test_design_pages_are_gone(client):
    """The design lab was the «Обложка» look's sketch; the look is the player now."""
    for path in ("/design", "/static/design/index.html", "/static/design/v1.js"):
        assert client.get(path).status_code == 404, path


def test_index_links_every_local_file_with_its_fingerprint(client):
    """Each script and stylesheet the player links carries ?v=<hash>: one
    left out of the list in index() is served stale from the browser cache,
    and new markup then meets an old style sheet (look.js, the fonts)."""
    html = client.get("/").text

    linked = re.findall(r'(?:src|href)="(/static/[^"?]+\.(?:js|css)(?:\?[^"]*)?)"', html)
    assert {"/static/look.js", "/static/fonts/fonts.css"} <= {h.split("?")[0] for h in linked}
    assert all("?v=" in href for href in linked)


def test_processing_url_remains_locked_during_retry(app_module, monkeypatch):
    url = "https://www.youtube.com/watch?v=retry-lock-test"
    task_id = 1

    runtime.PROCESSING_URLS.clear()
    runtime.shutdown_event.clear()

    calls = []

    def fake_yt_meta(_url):
        calls.append("attempt")
        if len(calls) == 1:
            raise RuntimeError("network timeout")
        return {
            "id": "retry-lock-video",
            "title": "Test Track",
            "artist": "Test Artist",
        }

    def fake_task_update(*args, **kwargs):
        pass

    def fake_yt_download(*args, **kwargs):
        raise RuntimeError("stop after retry")

    monkeypatch.setattr(ingest, "yt_meta", fake_yt_meta)
    monkeypatch.setattr(db, "task_update", fake_task_update)
    monkeypatch.setattr(ingest, "yt_download", fake_yt_download)
    monkeypatch.setattr(config, "MAX_RETRIES", 2)
    monkeypatch.setattr(config, "RETRY_BACKOFF_BASE", 1)

    original_wait = runtime.shutdown_event.wait

    def check_lock_during_backoff(timeout):
        assert url in runtime.PROCESSING_URLS
        return original_wait(0)

    monkeypatch.setattr(runtime.shutdown_event, "wait", check_lock_during_backoff)

    runtime.PROCESSING_URLS.add(url)

    adder_queue.process(task_id, url)

    assert len(calls) == 2
    assert url not in runtime.PROCESSING_URLS


def test_failed_url_can_be_requeued_without_duplicate(client, app_module):
    url = "https://www.youtube.com/watch?v=failed-retry-test"

    # Create the original task through the API.
    first = client.post(
        "/api/add",
        json={"links": [url]},
        headers=auth_headers(),
    )

    assert first.status_code == 200
    first_id = first.json()["added"][0]

    # Simulate a permanently failed task.
    db.task_update(
        first_id,
        status="error",
        artist="Old Artist",
        title="Old Title",
        error="download failed",
        error_type="network",
        retry_count=3,
    )

    # Remove the simulated task from the in-memory processing lock so the
    # API follows the database retry path.
    with runtime.FILE_LOCK:
        runtime.PROCESSING_URLS.discard(url)

    # Re-submit the same URL.
    second = client.post(
        "/api/add",
        json={"links": [url]},
        headers=auth_headers(),
    )

    assert second.status_code == 200

    body = second.json()
    assert body["added"] == [first_id]

    # Verify that the same database row was reused.
    tasks = client.get(
        "/api/tasks",
        headers=auth_headers(),
    )

    assert tasks.status_code == 200

    matching = [task for task in tasks.json() if task["url"] == url]

    assert len(matching) == 1

    task = matching[0]

    assert task["id"] == first_id
    assert task["status"] == "queued"
    assert task["artist"] is None
    assert task["title"] is None
    assert task["error"] is None
    assert task["error_type"] is None
    assert task["retry_count"] == 0


def test_shutdown_during_retry_releases_processing_lock(app_module, monkeypatch):
    url = "https://www.youtube.com/watch?v=shutdown-cleanup-test"
    task_id = 1

    runtime.PROCESSING_URLS.clear()
    runtime.shutdown_event.clear()

    attempts = []

    def fake_yt_meta(_url):
        attempts.append("attempt")
        raise RuntimeError("network timeout")

    def fake_task_update(*args, **kwargs):
        pass

    monkeypatch.setattr(ingest, "yt_meta", fake_yt_meta)
    monkeypatch.setattr(db, "task_update", fake_task_update)
    monkeypatch.setattr(config, "MAX_RETRIES", 3)
    monkeypatch.setattr(config, "RETRY_BACKOFF_BASE", 1)

    runtime.PROCESSING_URLS.add(url)

    def trigger_shutdown(timeout):
        runtime.shutdown_event.set()
        return True

    monkeypatch.setattr(
        runtime.shutdown_event,
        "wait",
        trigger_shutdown,
    )

    adder_queue.process(task_id, url)

    assert attempts == ["attempt"]
    assert url not in runtime.PROCESSING_URLS


# ---------------------------------------------------------------------------
# Worker / startup lifecycle
# ---------------------------------------------------------------------------


def test_recover_queued_tasks_requeues_interrupted_tasks(app_module):
    db.db_init()

    queued_id = db.db_exec(
        """
        INSERT INTO tasks(url, status)
        VALUES (?, ?)
        """,
        ("https://www.youtube.com/watch?v=queued-recovery", "queued"),
    ).lastrowid

    downloading_id = db.db_exec(
        """
        INSERT INTO tasks(url, status)
        VALUES (?, ?)
        """,
        ("https://www.youtube.com/watch?v=downloading-recovery", "downloading"),
    ).lastrowid

    tagging_id = db.db_exec(
        """
        INSERT INTO tasks(url, status)
        VALUES (?, ?)
        """,
        ("https://www.youtube.com/watch?v=tagging-recovery", "tagging"),
    ).lastrowid

    runtime.PROCESSING_URLS.clear()

    while not runtime.TASK_QUEUE.empty():
        try:
            runtime.TASK_QUEUE.get_nowait()
            runtime.TASK_QUEUE.task_done()
        except Exception:
            break

    adder_queue.recover_queued_tasks()

    tasks = db.db_query("SELECT id, url, status FROM tasks ORDER BY id")

    assert len(tasks) == 3
    assert tasks[0]["id"] == queued_id
    assert tasks[0]["status"] == "queued"
    assert tasks[1]["id"] == downloading_id
    assert tasks[1]["status"] == "queued"
    assert tasks[2]["id"] == tagging_id
    assert tasks[2]["status"] == "queued"

    recovered = []

    while True:
        try:
            item = runtime.TASK_QUEUE.get_nowait()
        except Exception:
            break

        recovered.append(item)
        runtime.TASK_QUEUE.task_done()

    assert len(recovered) == 3
    assert {item[0] for item in recovered} == {
        queued_id,
        downloading_id,
        tagging_id,
    }

    assert {item[1] for item in recovered} == {
        "https://www.youtube.com/watch?v=queued-recovery",
        "https://www.youtube.com/watch?v=downloading-recovery",
        "https://www.youtube.com/watch?v=tagging-recovery",
    }


def test_recover_queued_tasks_does_not_duplicate_processing_urls(app_module):
    db.db_init()

    url = "https://www.youtube.com/watch?v=recovery-duplicate"

    task_id = db.db_exec(
        """
        INSERT INTO tasks(url, status)
        VALUES (?, ?)
        """,
        (url, "queued"),
    ).lastrowid

    runtime.PROCESSING_URLS.clear()

    while not runtime.TASK_QUEUE.empty():
        try:
            runtime.TASK_QUEUE.get_nowait()
            runtime.TASK_QUEUE.task_done()
        except Exception:
            break

    runtime.PROCESSING_URLS.add(url)

    adder_queue.recover_queued_tasks()

    assert runtime.TASK_QUEUE.empty()
    assert url in runtime.PROCESSING_URLS
    assert task_id > 0


def test_cleanup_old_temp_files_removes_only_expired_files(app_module):
    import time

    runtime.TMP_DIR.mkdir(parents=True, exist_ok=True)

    old_file = runtime.TMP_DIR / "old_processing.m4a"
    fresh_file = runtime.TMP_DIR / "fresh_processing.m4a"

    old_file.write_bytes(b"old")
    fresh_file.write_bytes(b"fresh")

    now = time.time()
    old_timestamp = now - (runtime.TMP_TTL_SECONDS + 60)

    os.utime(old_file, (old_timestamp, old_timestamp))

    ingest.cleanup_old_temp_files()

    assert not old_file.exists()
    assert fresh_file.exists()


def test_worker_processes_queue_and_calls_task_done(app_module, monkeypatch):
    import threading

    task_id = 123
    url = "https://www.youtube.com/watch?v=worker-test"

    processed = []

    def fake_process(tid, task_url):
        processed.append((tid, task_url))
        runtime.shutdown_event.set()

    monkeypatch.setattr(adder_queue, "process", fake_process)

    runtime.shutdown_event.clear()

    while not runtime.TASK_QUEUE.empty():
        try:
            runtime.TASK_QUEUE.get_nowait()
            runtime.TASK_QUEUE.task_done()
        except Exception:
            break

    runtime.TASK_QUEUE.put((task_id, url))

    worker_thread = threading.Thread(
        target=adder_queue.worker,
        daemon=True,
    )
    worker_thread.start()
    worker_thread.join(timeout=2)

    assert not worker_thread.is_alive()
    assert processed == [(task_id, url)]

    runtime.TASK_QUEUE.join()


def test_worker_stops_without_processing_when_shutdown_is_set(
    app_module,
    monkeypatch,
):
    processed = []

    def fake_process(*args):
        processed.append(args)

    monkeypatch.setattr(adder_queue, "process", fake_process)

    runtime.shutdown_event.set()

    runtime.TASK_QUEUE.put(
        (
            999,
            "https://www.youtube.com/watch?v=should-not-run",
        )
    )

    adder_queue.worker()

    assert processed == []

    runtime.TASK_QUEUE.task_done()
    runtime.shutdown_event.clear()


# ---------------------------------------------------------------------------
# YouTube URL canonicalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=abc12345678",
        "https://youtube.com/watch?v=abc12345678",
        "https://m.youtube.com/watch?v=abc12345678",
        "https://music.youtube.com/watch?v=abc12345678",
        "https://youtu.be/abc12345678",
        "https://www.youtu.be/abc12345678",
    ],
)
def test_youtube_urls_are_canonicalized(app_module, url):
    assert ingest.canonicalize_youtube_url(url) == ("https://www.youtube.com/watch?v=abc12345678")


def test_youtube_canonicalization_rejects_invalid_video_id(app_module):
    with pytest.raises(ValueError):
        ingest.canonicalize_youtube_url("https://www.youtube.com/watch?v=invalid%20video%21")


def test_equivalent_youtube_urls_are_not_added_twice(
    app_module,
    monkeypatch,
):
    db.db_init()
    runtime.PROCESSING_URLS.clear()

    while not runtime.TASK_QUEUE.empty():
        try:
            runtime.TASK_QUEUE.get_nowait()
            runtime.TASK_QUEUE.task_done()
        except Exception:
            break

    youtube_id = "CCHdMIEGaaM"

    first = api_import.add(
        api_import.AddRequest(links=[f"https://youtu.be/{youtube_id}"]),
        authenticated=True,
    )

    second = api_import.add(
        api_import.AddRequest(links=[f"https://www.youtube.com/watch?v={youtube_id}"]),
        authenticated=True,
    )

    assert len(first["added"]) == 1
    assert second["added"] == []

    rows = db.db_query(
        "SELECT url FROM tasks WHERE url = ?",
        (f"https://www.youtube.com/watch?v={youtube_id}",),
    )

    assert len(rows) == 1


def test_health_is_unhealthy_without_ffmpeg(client, monkeypatch):
    monkeypatch.setattr(
        ingest, "check_dependencies", lambda: {"ffmpeg": "missing", "js_runtime": "ok"}
    )

    response = client.get("/health", headers=auth_headers())

    assert response.status_code == 503
    assert response.json()["ffmpeg"] == "missing"


def test_health_stays_healthy_without_deno(client, monkeypatch):
    monkeypatch.setattr(
        ingest, "check_dependencies", lambda: {"ffmpeg": "ok", "js_runtime": "missing"}
    )

    response = client.get("/health", headers=auth_headers())

    assert response.status_code == 200
    assert response.json()["js_runtime"] == "missing"


def test_final_failure_is_logged_with_its_type(app_module, monkeypatch, caplog):
    def fake_yt_meta(_url):
        raise RuntimeError("ERROR: [youtube] abc: Video unavailable")

    monkeypatch.setattr(ingest, "yt_meta", fake_yt_meta)
    monkeypatch.setattr(db, "task_update", lambda *a, **k: None)
    monkeypatch.setattr(ingest, "check_disk_space", lambda *a, **k: (True, 10_000))

    with caplog.at_level("INFO"):
        adder_queue.process(7, "https://www.youtube.com/watch?v=abc")

    failures = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(failures) == 1
    assert failures[0].task_id == 7
    assert "youtube_not_found" in failures[0].getMessage()


# ---------------------------------------------------------------------------
# Retrying failed tasks: by hand, and after a rate limit by itself
# ---------------------------------------------------------------------------


def _failed(url, error_type="network_error", minutes_ago=0, **extra):
    tid = db.db_exec(
        "INSERT INTO tasks(url, status, error_type, updated_at) "
        "VALUES(?, 'error', ?, datetime('now', 'localtime', ?))",
        (url, error_type, f"-{minutes_ago} minutes"),
    ).lastrowid
    if extra:
        db.task_update(tid, **extra)
        db.db_exec(
            "UPDATE tasks SET updated_at = datetime('now', 'localtime', ?) WHERE id = ?",
            (f"-{minutes_ago} minutes", tid),
        )
    return tid


def _drain():
    while not runtime.TASK_QUEUE.empty():
        runtime.TASK_QUEUE.get_nowait()
        runtime.TASK_QUEUE.task_done()


def test_retry_failed_queues_every_failed_link(client, app_module):
    _drain()
    runtime.PROCESSING_URLS.clear()
    a = _failed("https://www.youtube.com/watch?v=a")
    b = _failed("https://www.youtube.com/watch?v=b", "youtube_not_found")
    db.db_exec("INSERT INTO tasks(url, status) VALUES('https://www.youtube.com/watch?v=c', 'done')")

    response = client.post("/api/tasks/retry-failed", headers=auth_headers())

    assert response.status_code == 200
    assert sorted(response.json()["requeued"]) == sorted([a, b])
    statuses = {r["id"]: r["status"] for r in db.db_query("SELECT id, status FROM tasks")}
    assert statuses[a] == statuses[b] == "queued"
    _drain()


def test_retry_failed_needs_the_token(client):
    assert client.post("/api/tasks/retry-failed").status_code == 401


def test_a_failed_replacement_and_a_vanished_upload_are_left_alone(client, app_module):
    _drain()
    runtime.PROCESSING_URLS.clear()
    _failed("https://www.youtube.com/watch?v=r", replace_of="A/Singles/B.m4a")
    _failed("file:" + "0" * 64)

    assert api_import.requeue_failed() == []


def test_rate_limited_tasks_come_back_by_themselves_after_an_hour(client, app_module):
    _drain()
    runtime.PROCESSING_URLS.clear()
    old = _failed("https://www.youtube.com/watch?v=old", "rate_limited", minutes_ago=61)
    _failed("https://www.youtube.com/watch?v=new", "rate_limited", minutes_ago=5)
    _failed("https://www.youtube.com/watch?v=gone", "youtube_not_found", minutes_ago=120)
    tired = _failed(
        "https://www.youtube.com/watch?v=tired", "rate_limited", minutes_ago=90, auto_requeues=3
    )

    assert api_import.requeue_failed(auto=True) == [old]
    row = db.db_query("SELECT status, auto_requeues FROM tasks WHERE id = ?", (old,))[0]
    assert row == {"status": "queued", "auto_requeues": 1}
    assert db.db_query("SELECT status FROM tasks WHERE id = ?", (tired,))[0]["status"] == "error"
    _drain()


def test_a_failure_long_forgotten_is_not_tried_again(client, app_module):
    """Песни, от которых отказались месяц назад, не появляются сами — ни от
    автоповтора, ни от «Повторить упавшие» из-за одной свежей ошибки."""
    _drain()
    runtime.PROCESSING_URLS.clear()
    day = 24 * 60
    fresh = _failed("https://www.youtube.com/watch?v=fresh", "rate_limited", 13 * day)
    old = _failed("https://www.youtube.com/watch?v=old90", "rate_limited", 15 * day)

    assert api_import.requeue_failed(auto=True) == [fresh]
    _drain()
    runtime.PROCESSING_URLS.clear()
    db.db_exec("UPDATE tasks SET status = 'error' WHERE id = ?", (fresh,))
    assert api_import.requeue_failed() == [fresh]
    _drain()
    # А саму ссылку, вставленную снова, — качать: просит человек.
    [row] = db.db_query("SELECT * FROM tasks WHERE id = ?", (old,))
    assert api_import._can_requeue(row)


def test_a_robot_check_is_tried_again_by_itself_an_age_gate_is_not(client, app_module):
    """28.12.2026: одна песня альбома упала на «not a bot» и так и осталась."""
    _drain()
    runtime.PROCESSING_URLS.clear()
    robot = _failed("https://www.youtube.com/watch?v=robot", "youtube_auth_required", 61)
    age = _failed("https://www.youtube.com/watch?v=age", "youtube_auth_required", 61)
    for tid, words in ((robot, "Sign in to confirm you’re not a bot."), (age, "confirm your age")):
        db.db_exec("UPDATE tasks SET error = ? WHERE id = ?", (words, tid))

    assert api_import.requeue_failed(auto=True) == [robot]
    _drain()


def test_a_manual_retry_resets_the_automatic_count(client, app_module):
    _drain()
    runtime.PROCESSING_URLS.clear()
    tid = _failed("https://www.youtube.com/watch?v=x", "rate_limited", 90, auto_requeues=3)

    assert api_import.requeue_failed() == [tid]
    assert db.db_query("SELECT auto_requeues FROM tasks WHERE id = ?", (tid,))[0] == {
        "auto_requeues": 0
    }
    _drain()


class _Ticks:
    """shutdown_event for one loop: ``passes`` waits that time out, then stop."""

    def __init__(self, passes):
        self.left = passes

    def wait(self, seconds):
        self.left -= 1
        return self.left < 0


def _stale_temp_and_old_play():
    db.db_init()
    stale = runtime.TMP_DIR / "old_processing.m4a"
    stale.write_bytes(b"x")
    os.utime(stale, (1_000_000_000, 1_000_000_000))
    db.db_exec(
        "INSERT INTO plays(path, played_at) VALUES('A/B.m4a', datetime('now', 'localtime', ?))",
        (f"-{config.PLAY_HISTORY_DAYS + 5} days",),
    )
    return stale


def test_temp_files_and_old_plays_are_cleared_daily_not_only_at_start(app_module, monkeypatch):
    """Служба живёт неделями; уборка только при запуске копила их всё это время."""
    stale = _stale_temp_and_old_play()
    monkeypatch.setattr(app_module, "HOUSEKEEPING_SECONDS", 0)
    monkeypatch.setattr(api_import, "requeue_failed", lambda auto: [])
    monkeypatch.setattr(runtime, "shutdown_event", _Ticks(1))
    runtime.PROCESSING_URLS.clear()

    app_module._auto_requeue_loop()

    assert not stale.exists()
    assert db.db_query("SELECT COUNT(*) AS n FROM plays")[0]["n"] == 0


def test_the_daily_cleanup_waits_while_something_is_being_added(app_module, monkeypatch):
    stale = _stale_temp_and_old_play()
    monkeypatch.setattr(app_module, "HOUSEKEEPING_SECONDS", 0)
    monkeypatch.setattr(api_import, "requeue_failed", lambda auto: [])
    monkeypatch.setattr(runtime, "shutdown_event", _Ticks(1))
    monkeypatch.setattr(runtime, "PROCESSING_URLS", {"https://www.youtube.com/watch?v=x"})

    app_module._auto_requeue_loop()

    assert stale.exists()  # an upload staged long ago may be the one being tagged


def test_the_list_says_which_failures_can_be_retried(client, app_module):
    """Те же, что поставит «Повторить упавшие», — иначе кнопка молчит."""
    link = _failed("https://www.youtube.com/watch?v=retryable")
    _failed("file:0123456789abcdef")  # загруженного файла уже нет
    _failed("https://www.youtube.com/watch?v=swap", replace_of="A/Singles/B.m4a")

    listed = client.get("/api/tasks", headers=auth_headers()).json()
    offered = [t["id"] for t in listed if t.get("retry")]

    _drain()
    runtime.PROCESSING_URLS.clear()
    assert offered == [link] == api_import.requeue_failed()
    _drain()


def test_the_iphone_shortcut_request_is_accepted(client, app_module):
    """The exact request docs/iphone-shortcut.md builds: JSON {"links": [url]}.

    A link shared from the YouTube app carries a ?si= tracking parameter; it
    must land as the same canonical task as the plain link.
    """
    _drain()
    runtime.PROCESSING_URLS.clear()

    first = client.post(
        "/api/add",
        json={"links": ["https://youtu.be/dQw4w9WgXcQ?si=AbCdEf123"]},
        headers={**auth_headers(), "Content-Type": "application/json"},
    )
    again = client.post(
        "/api/add",
        json={"links": ["https://www.youtube.com/watch?v=dQw4w9WgXcQ"]},
        headers=auth_headers(),
    )

    assert first.status_code == 200 and len(first.json()["added"]) == 1
    # The shortcut reads an empty "added" as "already there".
    assert again.json()["added"] == []
    _drain()


def _csp_directives(header: str) -> dict[str, list[str]]:
    out = {}
    for part in header.split(";"):
        words = part.split()
        if words:
            out[words[0]] = words[1:]
    return out


def test_index_sends_csp(client):
    """A second line behind textContent: no foreign scripts, frames or form targets.

    'unsafe-inline' stays in script-src for the onclick= handlers of index.html,
    so it does not stop a handler injected into the page; textContent and the
    innerHTML guard above are the first line, this is the second.
    """
    response = client.get("/")
    csp = _csp_directives(response.headers["content-security-policy"])
    assert csp["default-src"] == ["'self'"]
    assert csp["object-src"] == ["'none'"]
    assert csp["base-uri"] == ["'none'"]
    assert csp["frame-ancestors"] == ["'none'"]
    assert csp["connect-src"] == ["'self'"]
    assert "https:" not in csp["script-src"] and "*" not in csp["script-src"]
    # Deezer's CDN: album search, artist photos and releases set it straight.
    assert "https://*.dzcdn.net" in csp["img-src"]


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        # The shapes Deezer's API hands out in cover_medium / picture_medium.
        ("https://e-cdns-images.dzcdn.net/images/cover/1a2b/250x250-000000-80-0-0.jpg", True),
        ("https://cdn-images.dzcdn.net/images/artist/9f/250x250-000000-80-0-0.jpg", True),
        ("https://cdns-images.dzcdn.net/images/cover/x/250x250.jpg", True),
        ("http://cdn-images.dzcdn.net/a.jpg", False),
        ("https://dzcdn.net.evil.com/a.jpg", False),
        ("https://evil.com/a.jpg", False),
    ],
)
def test_backend_image_hosts_within_csp(client, url, allowed):
    from urllib.parse import urlsplit

    sources = _csp_directives(client.get("/").headers["content-security-policy"])["img-src"]
    parts = urlsplit(url)

    def matches(source: str) -> bool:
        if not source.startswith("https://"):
            return False
        host = source[len("https://") :]
        if host.startswith("*."):
            return parts.scheme == "https" and parts.hostname.endswith(host[1:])
        return parts.scheme == "https" and parts.hostname == host

    assert any(matches(s) for s in sources) is allowed


def test_play_keeps_time_it_was_heard(client, app_module, monkeypatch):
    """Телефон копит прослушивания без сети и шлёт их позже. Журнал и
    ListenBrainz должны получить время, когда трек звучал, а не когда дошёл
    запрос: иначе «давно не звучало» и история врут на часы и дни."""
    import time
    from datetime import datetime

    from adder import library, listenbrainz

    monkeypatch.setattr(api_stats, "_PLAYS_WINDOW", {})
    monkeypatch.setattr(config, "PLAY_HISTORY_DAYS", 30)
    monkeypatch.setattr(config, "LISTENBRAINZ_TOKEN", "lb-token")
    monkeypatch.setattr(
        library,
        "library_index",
        lambda: [{"path": "A/Singles/B.m4a", "artist": "A", "title": "B", "album": ""}],
    )

    def local(epoch: float) -> str:
        return datetime.fromtimestamp(int(epoch)).strftime("%Y-%m-%d %H:%M:%S")

    def play(**extra):
        body = {"path": "A/Singles/B.m4a", "played_seconds": 200, "duration": 248, **extra}
        return client.post("/api/plays", json=body, headers=auth_headers())

    def last():
        row = db.db_query("SELECT played_at FROM plays ORDER BY id DESC LIMIT 1")[0]
        listen = db.db_query("SELECT listened_at FROM listens ORDER BY id DESC LIMIT 1")[0]
        return row["played_at"], listen["listened_at"]

    # Heard three days ago (listening started then), sent now.
    heard = time.time() - 3 * 86400
    assert play(heard_at=heard).status_code == 200
    played_at, listened_at = last()
    assert listened_at == int(heard)  # ListenBrainz: when listening started
    assert played_at == local(heard + 200)  # journal: when the play ended, as before

    # A clock far ahead (a phone set wrong) loses nothing: the play counts as
    # of its arrival, as it did before the field existed.
    before = time.time()
    assert play(heard_at=before + 3600).status_code == 200
    played_at, listened_at = last()
    assert local(before) <= played_at <= local(time.time())
    assert int(before) - 200 <= listened_at <= int(time.time()) - 200 + 1

    # Older than the journal keeps, or not a time at all.
    count = len(db.db_query("SELECT id FROM plays"))
    assert play(heard_at=time.time() - 31 * 86400).status_code == 422
    assert play(heard_at="yesterday").status_code == 422
    assert len(db.db_query("SELECT id FROM plays")) == count

    # A clock slightly ahead is accepted, but nothing lands in the future.
    before = time.time()
    assert play(heard_at=before + 120).status_code == 200
    played_at, listened_at = last()
    assert played_at <= local(time.time())
    assert listened_at <= int(time.time()) - 200 + 1

    # An old queued play without the field still counts, as of now.
    before = time.time()
    assert play().status_code == 200
    played_at, listened_at = last()
    assert local(before) <= played_at <= local(time.time())
    assert int(before) - 200 <= listened_at <= int(time.time()) - 200 + 1
    assert listenbrainz.pending_count() == 4


def test_a_play_says_whether_its_order_was_shuffled(client, app_module, monkeypatch):
    """Тасовка в плеере писалась «manual» — вместе с игрой подборки по порядку;
    теперь у прослушивания отдельное поле (разбор 19.11.2026)."""
    monkeypatch.setattr(api_stats, "_PLAYS_WINDOW", {})
    monkeypatch.setattr(config, "LISTENBRAINZ_TOKEN", "")
    for shuffled in (True, False, None):
        body = {"path": "A/Singles/B.m4a", "played_seconds": 30, "duration": 200}
        if shuffled is not None:
            body["shuffled"] = shuffled
        assert client.post("/api/plays", json=body, headers=auth_headers()).status_code == 200
    rows = db.db_query("SELECT mode, shuffled FROM plays ORDER BY id")
    assert [(r["mode"], r["shuffled"]) for r in rows] == [
        ("manual", 1),
        ("manual", 0),
        ("manual", 0),  # старая запись из очереди телефона — без поля
    ]


def test_an_outside_play_goes_to_its_own_journal_and_not_to_listenbrainz(
    client, app_module, monkeypatch
):
    """Трек со стороны пишется (раньше не писался вовсе — доля пропусков умного
    врала), но в свой журнал: не в plays и не в ListenBrainz (решение 19.11.2026)."""
    from adder import listenbrainz, outside

    monkeypatch.setattr(api_stats, "_PLAYS_WINDOW", {})
    monkeypatch.setattr(config, "LISTENBRAINZ_TOKEN", "lb-token")
    key = "ab" * 8
    monkeypatch.setattr(outside, "read_meta", lambda k: {"artist": "Чужой", "title": "Песня"})

    def play(path, **extra):
        body = {"path": path, "played_seconds": 12, "duration": 200, "mode": "smart", **extra}
        return client.post("/api/plays", json=body, headers=auth_headers())

    assert play(outside.PREFIX + key, skipped=True).json()["outside"] is True
    assert play(outside.PREFIX + key, played_seconds=200).status_code == 200
    assert play(outside.PREFIX + "not-a-key").status_code == 422
    assert db.db_query("SELECT COUNT(*) AS n FROM plays")[0]["n"] == 0
    assert listenbrainz.pending_count() == 0
    rows = db.db_query("SELECT key, artist, title, skipped, mode FROM outside_plays ORDER BY id")
    assert [(r["key"], r["artist"], r["title"], r["skipped"], r["mode"]) for r in rows] == [
        (key, "Чужой", "Песня", 1, "smart"),
        (key, "Чужой", "Песня", 0, "smart"),
    ]
    # Своё в умном — 1 из 1 дослушан; вместе с чужими — 1 пропуск из 3.
    play("A/Singles/B.m4a", played_seconds=200)
    stats = client.get("/api/plays/stats", headers=auth_headers()).json()
    assert stats["by_mode"]["smart"]["skip_rate"] == 0
    assert stats["outside"]["plays"] == 2
    assert stats["outside"]["smart_with_outside_skip_rate"] == round(1 / 3, 4)


def test_do_not_offer_is_remembered(client):
    from adder import outside

    drop = outside.key_for("Dropped", "Song")
    assert client.post(f"/api/outside/{drop}/ban", headers=auth_headers()).status_code == 200
    assert client.post("/api/outside/bad/ban", headers=auth_headers()).status_code == 400
    assert outside.banned() == {drop}


def test_shuffle_recency_follows_when_heard_not_when_sent(client, app_module, monkeypatch):
    """Прослушивание трёхдневной давности, дошедшее последним (телефон был без
    сети), не делает трек «только что звучавшим» для умного перемешивания."""
    from adder import library

    monkeypatch.setattr(
        library,
        "library_index",
        lambda: [
            {"path": "A/Singles/Today.m4a", "artist": "A"},
            {"path": "B/Singles/Old.m4a", "artist": "B"},
        ],
    )
    for path, played_at in (
        ("A/Singles/Today.m4a", "datetime('now', 'localtime', '-1 hour')"),
        ("B/Singles/Old.m4a", "datetime('now', 'localtime', '-3 days')"),  # дошло позже
    ):
        db.db_exec(
            "INSERT INTO plays(path, played_at, played_seconds, duration, skipped, mode) "
            f"VALUES(?, {played_at}, 200, 248, 0, 'manual')",
            (path,),
        )
    rank = {t.path: t.last_play_rank for t in api_shuffle._shuffle_tracks()}
    assert rank == {"A/Singles/Today.m4a": 0, "B/Singles/Old.m4a": 1}


def test_every_html_page_has_the_csp_and_every_answer_nosniff(client):
    """/static/index.html is the same app as /, and went out without the policy."""
    for path in ("/", "/static/index.html"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert "default-src 'self'" in response.headers.get("content-security-policy", ""), path
        # Без этого переход по внешней ссылке уносил адрес страницы с собой.
        assert response.headers.get("referrer-policy") == "no-referrer", path
    for path in ("/static/app.js", "/health", "/api/library"):
        assert client.get(path).headers.get("x-content-type-options") == "nosniff", path


def test_deleting_a_track_takes_it_out_of_every_playlist(client, tmp_path, monkeypatch):
    """A line left pointing into the trash did not play, and a path the library
    did not know made external players reject the playlist."""
    from adder import playlists

    monkeypatch.setattr(runtime, "TRASH_DIR", tmp_path / "trash")
    monkeypatch.setattr(playlists, "HISTORY_DIR", tmp_path / "history")
    for name in ("gone.m4a", "kept.m4a"):
        (config.LIBRARY / "A" / "Singles").mkdir(parents=True, exist_ok=True)
        (config.LIBRARY / "A" / "Singles" / name).write_bytes(b"audio")
    playlists.create("Monday", ["A/Singles/kept.m4a", "A/Singles/gone.m4a", "A/Singles/kept.m4a"])
    playlists.create("Other", ["A/Singles/kept.m4a"])

    r = client.request(
        "DELETE", "/api/library", json={"path": "A/Singles/gone.m4a"}, headers=auth_headers()
    )

    assert r.status_code == 200
    assert r.json()["playlists"] == 1
    assert [e.path for e in playlists.read("Monday").entries] == [
        "A/Singles/kept.m4a",
        "A/Singles/kept.m4a",
    ]
    assert [e.path for e in playlists.read("Other").entries] == ["A/Singles/kept.m4a"]
    assert (tmp_path / "trash" / "A" / "Singles" / "gone.m4a").exists()


def _two_tracks(tmp_path, monkeypatch):
    from adder import playlists

    monkeypatch.setattr(runtime, "TRASH_DIR", tmp_path / "trash")
    monkeypatch.setattr(playlists, "HISTORY_DIR", tmp_path / "history")
    (config.LIBRARY / "A" / "Singles").mkdir(parents=True, exist_ok=True)
    for name in ("gone.m4a", "kept.m4a"):
        (config.LIBRARY / "A" / "Singles" / name).write_bytes(b"audio")
    return playlists


def _delete(client, path):
    return client.request("DELETE", "/api/library", json={"path": path}, headers=auth_headers())


def test_a_path_spelled_differently_still_leaves_the_playlists(client, tmp_path, monkeypatch):
    """The file is found through «A//Singles/./x»; the playlist line is «A/Singles/x»."""
    playlists = _two_tracks(tmp_path, monkeypatch)
    playlists.create("Monday", ["A/Singles/gone.m4a", "A/Singles/kept.m4a"])

    assert _delete(client, "A//Singles/./gone.m4a").status_code == 200
    assert [e.path for e in playlists.read("Monday").entries] == ["A/Singles/kept.m4a"]


def test_a_playlist_that_cannot_be_rewritten_keeps_the_track(client, tmp_path, monkeypatch):
    """Trashing first would leave the line for good: a second try finds no file."""
    playlists = _two_tracks(tmp_path, monkeypatch)
    playlists.create("Monday", ["A/Singles/gone.m4a"])

    def broken(path, text):
        raise OSError("disk says no")

    monkeypatch.setattr(playlists, "_atomic_write", broken)
    r = _delete(client, "A/Singles/gone.m4a")

    assert r.status_code == 409
    assert "Monday" in r.json()["detail"]
    assert (config.LIBRARY / "A" / "Singles" / "gone.m4a").exists()


def test_an_old_edit_does_not_bring_a_deleted_track_back(client, tmp_path, monkeypatch):
    """An edit the phone kept while offline still lists the track deleted since."""
    playlists = _two_tracks(tmp_path, monkeypatch)
    before = playlists.create("Monday", ["A/Singles/gone.m4a", "A/Singles/kept.m4a"])
    assert _delete(client, "A/Singles/gone.m4a").status_code == 200

    after = playlists.write("Monday", ["A/Singles/kept.m4a", "A/Singles/gone.m4a"], None)

    assert before.revision != after.revision
    assert [e.path for e in after.entries] == ["A/Singles/kept.m4a"]


def test_a_replaced_track_is_not_called_deleted(client):
    """The task that added the old version of a replaced track: «заменён», not «удалён»."""
    db.db_exec(
        "INSERT INTO tasks(url, status, result_path) VALUES ('https://x/old', 'done', 'A/old.m4a')"
    )
    (config.LIBRARY / "A").mkdir(parents=True)
    (config.LIBRARY / "A" / "new.m4a").write_bytes(b"audio")
    db.db_exec(
        "INSERT INTO tasks(url, status, result_path, replace_of)"
        " VALUES ('https://x/new', 'done', 'A/new.m4a', 'A/old.m4a')"
    )

    rows = {r["url"]: r for r in client.get("/api/tasks", headers=auth_headers()).json()}

    assert rows["https://x/old"]["gone"] and rows["https://x/old"]["replaced"]
    assert not rows["https://x/new"]["gone"]


def test_a_finished_task_whose_track_was_deleted_says_so(client):
    """«Недавно добавлены» showed a deleted track as «готово»."""
    (config.LIBRARY / "A" / "Singles").mkdir(parents=True)
    (config.LIBRARY / "A" / "Singles" / "here.m4a").write_bytes(b"audio")
    for url, path in (
        ("https://x/here", "A/Singles/here.m4a"),
        ("https://x/gone", "A/Singles/gone.m4a"),
    ):
        db.db_exec("INSERT INTO tasks(url, status, result_path) VALUES (?, 'done', ?)", (url, path))
    db.db_exec("INSERT INTO tasks(url, status) VALUES ('https://x/wait', 'queued')")

    rows = {
        row["url"]: row["gone"] for row in client.get("/api/tasks", headers=auth_headers()).json()
    }

    assert rows == {"https://x/here": False, "https://x/gone": True, "https://x/wait": False}


def test_library_search_takes_yo_for_ye(client):
    """«темный» found nothing: the artist is «тёмный принц»."""
    import shutil
    import unicodedata

    from mutagen.mp4 import MP4

    from adder import library

    (config.LIBRARY / "тёмный принц" / "Singles").mkdir(parents=True)
    path = config.LIBRARY / "тёмный принц" / "Singles" / "Ночь.m4a"
    shutil.copy(Path(__file__).parent / "fixtures" / "tone.m4a", path)
    tags = MP4(path)
    # В теге — «ё» из «е» и отдельного знака (NFD), как пишет Mac.
    tags["\xa9ART"] = [unicodedata.normalize("NFD", "тёмный принц")]
    tags["\xa9nam"] = ["Ночь"]
    tags.save()
    library.invalidate_library_index()

    # Последний — «ё» из «е» и отдельного знака (NFD), как пишет тег Mac.
    for q in ("темный", "ТЁМНЫЙ", "тёмный", "те\u0308мный"):
        rows = client.get(
            "/api/library", params={"q": q, "fresh": 1}, headers=auth_headers()
        ).json()
        assert [row["path"] for row in rows] == ["тёмный принц/Singles/Ночь.m4a"], q


def test_a_failure_leaves_the_list_after_two_weeks(client):
    """Видео, которого больше нет, повторять незачем, а убрать строку нечем."""
    for days in (13, 15):
        db.db_exec(
            "INSERT INTO tasks(url, status, updated_at)"
            " VALUES (?, 'error', datetime('now', 'localtime', ?))",
            (f"https://x/{days}", f"-{days} days"),
        )
    rows = client.get("/api/tasks", headers=auth_headers()).json()
    assert [row["url"] for row in rows] == ["https://x/13"]


SEARCH_CASES = [
    # (что в тегах, что набрали, находится ли)
    ("Scally Milano БлаБлаБла", "бла бла бла", True),
    ("Scally Milano БлаБлаБла", "Бла-бла-бла", True),
    ("Imagine Dragons Bla Bla Bla", "blablabla", True),
    ("тёмный принц гной", "Гной темный принц", True),
    ("тёмный принц гной", "гной принц", True),
    ("Ясми Думай и богатей", "думай и богатей ясми", True),
    ("The Weeknd Wicked Games", "the end", False),  # не слово, а кусок слова
    ("Moon Light", "nl", False),  # стык слов — только у длинного
    ("Moon Light", "ght", True),  # кусок слова подряд — как и раньше
    ("Queen Innuendo", "queen show", False),
    ("Queen Innuendo", "...", False),
]


@pytest.mark.parametrize(("tags", "typed", "found"), SEARCH_CASES)
def test_search_forgives_spaces_and_the_order_of_words(tags, typed, found):
    """«Бла бла бла» не находило «БлаБлаБла», а «Гной темный принц» — «тёмный
    принц — гной»: трек искали на YouTube и качали заново."""
    from adder import library

    assert library.matches(library.fold(tags), library.fold(typed)) is found


def test_exact_hits_come_before_the_forgiving_ones(client):
    _library_track("A/Singles/1.m4a", "Дождь", "Белый")
    _library_track("A/Singles/2.m4a", "Белый", "Дождь")
    os.utime(config.LIBRARY / "A/Singles/2.m4a", (1, 1))  # точный — старый
    rows = client.get("/api/library", params={"q": "белый дождь"}, headers=auth_headers()).json()
    assert [row["path"] for row in rows] == ["A/Singles/2.m4a", "A/Singles/1.m4a"]


def test_library_rows_have_size_and_stamp(client):
    """The phone reconciles its downloads with one /api/library answer (plan 4a.1):
    the size tells it how much room the rest needs, the stamp that a file changed,
    even when a retag kept the size and the mtime (the "added" date) the same."""
    import os
    import shutil

    from mutagen.mp4 import MP4

    from adder import library

    path = config.LIBRARY / "Tone/Singles/Tone.m4a"
    path.parent.mkdir(parents=True)
    shutil.copy(Path(__file__).parent / "fixtures" / "tone.m4a", path)
    library.invalidate_library_index()

    def the_row():
        library.invalidate_library_index()
        r = client.get("/api/library?limit=100000&fresh=1", headers=auth_headers())
        assert r.status_code == 200
        return next(row for row in r.json() if row["path"] == "Tone/Singles/Tone.m4a")

    before = the_row()
    assert before["size"] == path.stat().st_size
    assert isinstance(before["stamp"], str) and before["stamp"]

    stat = path.stat()
    tags = MP4(path)
    tags["\xa9nam"] = ["Tone"] if tags.get("\xa9nam") != ["Tone"] else ["Tonf"]
    tags.save()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    after = the_row()
    assert after["stamp"] != before["stamp"]


def test_a_failed_uploads_file_waits_a_week_for_a_manual_retry(app_module):
    """Уборка раз в сутки стирала файл упавшей загрузки через день, и
    «повторить» отвечало «файла больше нет»; замену сама служба не повторяет."""
    import time

    db.db_init()
    folder = runtime.TMP_DIR / ingest.IMPORT_DIR_NAME
    folder.mkdir(parents=True, exist_ok=True)
    failed, done = folder / "aaaa.m4a", folder / "bbbb.m4a"
    for path in (failed, done):
        path.write_bytes(b"x")
        old = time.time() - runtime.TMP_TTL_SECONDS - 3600
        os.utime(path, (old, old))
    db.db_exec("INSERT INTO tasks(url, status) VALUES('file:aaaa', 'error')")

    ingest.cleanup_old_temp_files()
    assert failed.exists() and not done.exists()

    week = time.time() - ingest.FAILED_UPLOAD_TTL_SECONDS - 3600
    os.utime(failed, (week, week))
    ingest.cleanup_old_temp_files()
    assert not failed.exists()


def test_lyrics_button_shows_a_microphone_not_quote_marks():
    """Две кавычки на телефоне читались как цифры («55», потом «99»): значок текста — микрофон."""
    html = (WEB_DIR / "index.html").read_text()
    button = re.search(r'<button id="playerLyricsButton".*?</button>', html, re.S).group(0)
    assert "icon-mic" in button
    assert "M10 13H6" not in button
