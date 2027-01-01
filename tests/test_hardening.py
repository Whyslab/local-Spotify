"""Мелочи из полного разбора проекта 23.09.2026 — каждая когда-то была ошибкой.

Служба слушает всю домашнюю сеть, поэтому половина здесь — про то, что видно
без ключа и что происходит с кривым вводом.
"""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from adder import (
    config,
    covers,
    enrich,
    http_layers,
    ingest,
    library,
    playlists,
    runtime,
    signing,
)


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
    library.invalidate_library_index()

    from adder import app as app_module

    with TestClient(app_module.app) as test_client:
        yield test_client


AUTH = {"Authorization": "Bearer test-secret"}


def test_health_without_a_token_says_only_whether_it_is_alive(client):
    short = client.get("/health").json()
    assert short == {"status": "healthy"}
    full = client.get("/health", headers=AUTH).json()
    assert "library_path" in full and "active_tasks" in full
    # Страница узнаёт отвергнутый ключ по короткой форме: ровно {status}.
    assert len(full) > 1


def test_the_api_map_is_not_published(client):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404, path


def test_a_non_ascii_token_is_refused_not_a_crash(client):
    response = client.get("/api/playlists", headers={"Authorization": "Bearer ключ".encode()})
    assert response.status_code == 401


def test_a_non_ascii_signature_is_refused_not_a_crash():
    assert signing.verify("a.m4a", 9999999999, "подпись") is False


@pytest.mark.parametrize("bad", ["a.m4a\nb.m4a", "   ", "a\rb"])
def test_a_path_that_would_break_the_m3u_is_refused(client, bad):
    playlists.create("p", ["a.m4a"])
    response = client.put("/api/playlists/p/tracks", headers=AUTH, json={"paths": ["a.m4a", bad]})
    assert response.status_code == 400
    assert [line.path for line in playlists.read("p").entries] == ["a.m4a"]


def test_rename_never_overwrites_an_existing_playlist(client):
    playlists.create("a", ["1.m4a"])
    playlists.create("b", ["2.m4a"])
    with pytest.raises(Exception):  # noqa: B017 — HTTPException 409
        playlists.rename("a", "b")
    assert [line.path for line in playlists.read("b").entries] == ["2.m4a"]
    assert [line.path for line in playlists.read("a").entries] == ["1.m4a"]


def test_a_playlist_file_not_in_utf8_does_not_break_the_list(client):
    playlists.create("ok", ["a.m4a"])
    (config.LIBRARY / "старая.m3u").write_bytes("#EXTM3U\nПесня.m4a\n".encode("cp1251"))
    names = [row["name"] for row in client.get("/api/playlists", headers=AUTH).json()]
    assert names == ["ok"]
    assert client.get("/health", headers=AUTH).status_code == 200


def test_yo_and_ye_are_the_same_letter_when_matching():
    assert enrich.normalize("Ёлка") == enrich.normalize("Елка") == "елка"
    assert enrich.normalize("Мой") == "мои"  # й теряет кратку с обеих сторон одинаково


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("..", "Unknown"),
        ("???", "Unknown"),
        (".hidden", "hidden"),
        ("a\x00b\x1fc", "abc"),
        ("", "Unknown"),
    ],
)
def test_file_names_from_tags_are_safe(raw, expected):
    assert ingest.sanitize_filename(raw) == expected


def test_an_mp3_is_streamed_as_mp3(client, tmp_path):
    track = config.LIBRARY / "A" / "Singles" / "t.mp3"
    track.parent.mkdir(parents=True)
    track.write_bytes(b"ID3" + b"\x00" * 100)
    expires = int(time.time()) + 3600
    response = client.get(
        "/api/stream",
        params={
            "path": "A/Singles/t.mp3",
            "exp": expires,
            "sig": signing.sign("A/Singles/t.mp3", expires),
        },
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("audio/mpeg")


def test_shuffle_size_is_clamped(client, monkeypatch):
    monkeypatch.setattr(
        library,
        "library_index",
        lambda: [
            {"path": f"t{i}.m4a", "artist": f"A{i}", "title": "T", "duration": 1}
            for i in range(210)
        ],
    )
    for size, got in ((-1, 1), (1000, 200)):
        body = client.get("/api/shuffle", headers=AUTH, params={"size": size}).json()
        assert len(body["queue"]) == got, size


def _api_routes():
    """Все маршруты службы. Подключённый маршрутизатор FastAPI держит в
    app.routes одним предметом: обход без разворота видел бы только маршруты
    самого app.py, и проверки ниже проходили бы впустую."""
    from fastapi.routing import APIRoute

    from adder import app as app_module

    routes = [
        inner
        for route in app_module.app.routes
        for inner in getattr(getattr(route, "original_router", None), "routes", [route])
    ]
    return [route for route in routes if isinstance(route, APIRoute)]


def test_every_route_but_the_public_few_needs_the_token(client):
    """Новый адрес без verify_token — это дыра в домашней сети. Список тех,
    кому можно без ключа, короткий и явный."""

    # /sw.js is the offline worker: page code like /static/, no data in it.
    public = {"/api/stream", "/health", "/", "/sw.js"}
    open_routes = []
    routes = _api_routes()
    for route in routes:
        if route.path in public:
            continue
        names = {dep.call.__name__ for dep in route.dependant.dependencies if dep.call}
        if "verify_token" not in names:
            open_routes.append(route.path)
    assert open_routes == []
    assert len(routes) > 90, len(routes)


def test_an_oversized_upload_is_refused_before_it_is_read(client, monkeypatch):

    monkeypatch.setitem(http_layers.BODY_LIMITS, "/api/import", 1000)
    response = client.post(
        "/api/import", files={"files": ("a.mp3", b"x" * 5000, "audio/mpeg")}, headers=AUTH
    )
    assert response.status_code == 413


@pytest.mark.parametrize(
    "path", ["/api/import", "/api/replace-file", "/api/artist-photo", "/api/playlists/x/cover"]
)
@pytest.mark.parametrize("authorization", [None, b"Bearer wrong", b"Basic dGVzdA==", b"Bearer"])
def test_an_upload_without_the_token_is_refused_before_a_byte_is_read(client, path, authorization):
    """FastAPI parses the multipart form before verify_token runs: without a
    token anyone on the network could make the service read and spool 600 MB
    to /api/import before it answered 401."""
    import asyncio

    from adder import app as app_module

    headers = [
        (b"content-length", b"600000000"),
        (b"content-type", b"multipart/form-data; boundary=x"),
    ]
    if authorization is not None:
        headers.append((b"authorization", authorization))
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
        "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "",
        "query_string": b"name=x", "headers": headers, "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 8787),
    }  # fmt: skip
    sent = []

    async def receive():
        raise AssertionError("the body was read before the token was checked")

    async def send(message):
        sent.append(message)

    asyncio.run(app_module.app(scope, receive, send))

    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 401


def test_a_playlist_cannot_point_outside_the_library():
    from fastapi import HTTPException

    from adder import playlists

    for bad in ("/etc/shadow", "../../../../etc/passwd", "A/../../x.m4a", "A\\..\\x.m4a"):
        with pytest.raises(HTTPException):
            playlists._clean_paths([bad])
    fine = ["A/Singles/Wait....m4a", "B/Singles/..and more.m4a", "outside:0123456789abcdef"]
    assert playlists._clean_paths(fine) == fine


def test_a_zero_byte_in_a_path_is_a_refusal_not_a_crash():
    from fastapi import HTTPException

    from adder import library

    with pytest.raises(HTTPException) as refused:
        library.library_track("A/\0.m4a")
    assert refused.value.status_code == 400


def test_static_files_never_serve_dotfiles(monkeypatch, tmp_path):
    """web/.omc/… (служебные файлы инструментов) отдавались по /static с 200."""
    from adder import app as app_module

    web = tmp_path / "web"
    (web / ".omc").mkdir(parents=True)
    (web / ".omc" / "state.json").write_text("{}")
    (web / ".env").write_text("SECRET=1")
    (web / "app.js").write_text("// ok")
    (web / "sub").mkdir()
    (web / "sub" / ".hidden").write_text("x")
    static = next(r for r in app_module.app.routes if getattr(r, "path", None) == "/static")
    monkeypatch.setattr(static.app, "all_directories", [web])
    client = TestClient(app_module.app)

    assert client.get("/static/app.js").status_code == 200
    for path in (".env", ".omc/state.json", "sub/.hidden", "sub/../.env", "%2eenv"):
        assert client.get(f"/static/{path}").status_code == 404, path


def test_player_events_go_to_the_journal_and_need_the_token(client, caplog):
    """Страница сообщает о паузе, ошибке и застревании: 30.09.2026 музыка
    молча остановилась, и причину было не найти."""
    import logging

    body = {"event": "stall-reload", "path": "A/B.m4a", "at": 12.5, "detail": "попытка 1"}
    assert client.post("/api/player-event", json=body).status_code in (401, 403)
    with caplog.at_level(logging.INFO, logger="adder.app"):
        r = client.post("/api/player-event", json=body, headers=AUTH)
    assert r.status_code == 200
    assert "Player: stall-reload at 12.5s A/B.m4a (попытка 1)" in caplog.text
    bad = client.post("/api/player-event", json={"event": "rm -rf"}, headers=AUTH)
    assert bad.status_code == 422


def test_a_page_startup_measurement_is_one_info_line(client, caplog):
    """24.10.2026 строки фонотеки на айфоне появлялись через секунды, а служба
    отвечала за 0,02 с: страница присылает, когда что встало, — это замер, не
    тревога, поэтому INFO."""
    import logging

    body = {"event": "startup", "detail": "load paint nav=navigate n=1 lib@130 rows@520"}
    with caplog.at_level(logging.INFO, logger="adder.app"):
        r = client.post("/api/player-event", json=body, headers=AUTH)
    assert r.status_code == 200
    record = next(rec for rec in caplog.records if "Player: startup" in rec.getMessage())
    assert record.levelno == logging.INFO
    assert "(load paint nav=navigate n=1 lib@130 rows@520)" in record.getMessage()
    # На телефоне строка выходит за двести знаков; длиннее трёхсот — отказ.
    assert client.post(
        "/api/player-event", json={"event": "startup", "detail": "x" * 300}, headers=AUTH
    ).is_success
    too_long = {"event": "startup", "detail": "x" * 301}
    assert client.post("/api/player-event", json=too_long, headers=AUTH).status_code == 422


def test_player_strings_cannot_forge_a_journal_line(client, caplog):
    """path и detail приходят от страницы как есть: «\n» в них дописывал в
    журнал службы строку, неотличимую от настоящей."""
    import logging
    import time

    forged = "A/B.m4a\n2026-10-20 INFO Task finished: stored\x1b[2J"
    with caplog.at_level(logging.INFO, logger="adder.app"):
        client.post(
            "/api/player-event",
            json={"event": "stall", "path": forged, "detail": "x\ry\u202e"},
            headers=AUTH,
        )
        client.post(
            "/api/plays",
            json={"path": forged, "played_seconds": 10, "heard_at": time.time() + 86400},
            headers=AUTH,
        )
    messages = [r.getMessage() for r in caplog.records if forged[:7] in r.getMessage()]
    assert len(messages) == 2
    for message in messages:
        assert "\n" not in message and "\r" not in message and "\x1b" not in message
        assert "\u202e" not in message  # bidi: the line would read reversed
        assert "A/B.m4a\\n2026" in message  # escaped, still readable


def test_backup_rotation_removes_wal_and_shm(tmp_path):
    """Old snapshots went, their -wal and -shm stayed behind for good."""
    import shutil
    import sqlite3
    import subprocess

    project = tmp_path / "project"
    (project / "deploy").mkdir(parents=True)
    (project / "adder").mkdir()
    shutil.copy(Path(__file__).resolve().parent.parent / "deploy" / "backup.sh", project / "deploy")
    con = sqlite3.connect(project / "adder" / "adder.db")
    con.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY)")
    con.commit()
    con.close()

    backups = tmp_path / "backups"
    backups.mkdir()
    # Ten older snapshots: the run adds an eleventh, so the oldest one goes.
    for day in range(10, 20):
        (backups / f"adder_202609{day}_030000.db").write_bytes(b"db")
    for side in ("-wal", "-shm"):
        (backups / f"adder_20260910_030000.db{side}").write_bytes(b"")  # goes with its db
        (backups / f"adder_20260901_030000.db{side}").write_bytes(b"")  # db long gone
    (backups / "adder_20260919_030000.db-shm").write_bytes(b"")  # db stays: kept

    subprocess.run(
        ["bash", str(project / "deploy" / "backup.sh")],
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "BACKUP_DIR": str(backups)},
        check=True,
        capture_output=True,
    )

    names = sorted(p.name for p in backups.iterdir())
    assert len([n for n in names if n.endswith(".db")]) == 10
    assert "adder_20260910_030000.db" not in names
    sides = [n for n in names if n.endswith(("-wal", "-shm"))]
    assert sides == ["adder_20260919_030000.db-shm"]


def test_backup_snapshots_the_play_journal_too(tmp_path):
    """journal.db (журнал прослушиваний) тоже в WAL: borg копировал её как
    обычный файл, и копия без -wal могла не открыться (разбор 14.12.2026)."""
    import shutil
    import sqlite3
    import subprocess

    project = tmp_path / "project"
    (project / "deploy").mkdir(parents=True)
    (project / "adder").mkdir()
    shutil.copy(Path(__file__).resolve().parent.parent / "deploy" / "backup.sh", project / "deploy")
    con = sqlite3.connect(project / "adder" / "adder.db")
    con.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY)")
    con.commit()
    con.close()
    # Открытая запись в WAL: строка ещё только в journal.db-wal, не в самом файле.
    live = sqlite3.connect(project / "adder" / "journal.db")
    live.execute("PRAGMA journal_mode=WAL")
    live.execute("PRAGMA wal_autocheckpoint=0")
    live.execute("CREATE TABLE plays (id INTEGER PRIMARY KEY, track TEXT)")
    live.execute("INSERT INTO plays (track) VALUES ('a.m4a')")
    live.commit()
    backups = tmp_path / "backups"
    # Двенадцать старых снимков журнала: остаются последние десять.
    backups.mkdir()
    for day in range(10, 22):
        (backups / f"journal_202609{day}_030000.db").write_bytes(b"db")

    try:
        run = subprocess.run(
            ["bash", str(project / "deploy" / "backup.sh")],
            env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "BACKUP_DIR": str(backups)},
            capture_output=True,
            text=True,
        )
    finally:
        live.close()
    assert run.returncode == 0, run.stderr
    snapshots = sorted(backups.glob("journal_*.db"))
    assert len(snapshots) == 10
    newest = max(snapshots, key=lambda p: p.stat().st_mtime)
    copy = sqlite3.connect(newest)
    try:
        assert copy.execute("SELECT track FROM plays").fetchall() == [("a.m4a",)]
    finally:
        copy.close()


def test_backup_keeps_the_playlists_of_the_library(tmp_path):
    """Подборки (*.m3u в корне фонотеки) — в ночной снимок: свежая правка
    жила только в недельной копии borg (разбор 19.11.2026)."""
    import shutil
    import subprocess
    import tarfile

    project = tmp_path / "project"
    (project / "deploy").mkdir(parents=True)
    (project / "adder").mkdir()
    shutil.copy(Path(__file__).resolve().parent.parent / "deploy" / "backup.sh", project / "deploy")
    library = tmp_path / "Моя фонотека"
    (library / "Artist" / "Singles").mkdir(parents=True)
    (library / "Monday.m3u").write_text("Artist/Singles/a.m4a\n", encoding="utf-8")
    (library / "Вечер с пробелом.m3u").write_text("Artist/Singles/b.m4a\n", encoding="utf-8")
    (library / "Artist" / "nested.m3u").write_text("x\n", encoding="utf-8")  # не подборка
    (project / "adder" / ".env").write_text(
        f'API_TOKEN=x\nLIBRARY_PATH="{library}"  # фонотека\n', encoding="utf-8"
    )
    (project / "adder" / "artist-photos").mkdir()  # своя шапка: больше её взять негде
    (project / "adder" / "artist-photos" / "a.png").write_bytes(b"png")
    backups = tmp_path / "backups"

    run = subprocess.run(
        ["bash", str(project / "deploy" / "backup.sh")],
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "BACKUP_DIR": str(backups)},
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr
    (archive,) = backups.glob("m3u_*.tar.gz")
    (own,) = backups.glob("playlists_*.tar.gz")
    with tarfile.open(own) as tar:
        assert "artist-photos/a.png" in tar.getnames()
    with tarfile.open(archive) as tar:
        assert sorted(tar.getnames()) == ["Monday.m3u", "Вечер с пробелом.m3u"]
        member = tar.extractfile("Monday.m3u")
        assert member is not None and member.read() == b"Artist/Singles/a.m4a\n"


def test_install_env_value_matches_dotenv(tmp_path):
    """install.sh writes LIBRARY_PATH into the unit; it must read .env as the service does.

    It used to strip quotes only: "export X=…" and a trailing "# comment" reached
    the unit (and the config of the service then in use) as part of the path.
    """
    import subprocess
    import sys

    from dotenv import dotenv_values

    install = (Path(__file__).resolve().parent.parent / "deploy" / "install.sh").read_text()
    start = install.index("env_value() {")
    function = install[start : install.index("\n}\n", start) + 3]
    repo = tmp_path / "repo"
    (repo / "adder").mkdir(parents=True)
    (repo / ".venv" / "bin").mkdir(parents=True)
    (repo / ".venv" / "bin" / "python").symlink_to(sys.executable)
    env = repo / "adder" / ".env"
    env.write_text(
        "export LIBRARY_PATH=/srv/music  # the big disk\n"
        "PORT = '8787'\n"
        'SHUTDOWN_TIMEOUT="30"\n'
        "API_TOKEN=abc#def\n",
        encoding="utf-8",
    )
    expected = dotenv_values(env)
    for key in ("LIBRARY_PATH", "PORT", "SHUTDOWN_TIMEOUT", "API_TOKEN", "MISSING"):
        got = subprocess.run(
            ["bash", "-c", f'REPO="$1"\n{function}\nenv_value {key}', "_", str(repo)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert got == (expected.get(key) or ""), key


@pytest.mark.parametrize(
    "value",
    [
        r'"/srv/a\\b"',  # a backslash: an escape in a TOML config and the unit
        r'"/srv/a\"b"',
        "/srv/100%",
        r'"/srv/music\n"',  # dotenv turns it into a newline; $(...) would eat it
        r'"/srv/a\nb"',
        # Accepted as they are: a check that refused everything would pass the rest.
        "ok:/srv/Моя музыка & x",
        "ok:/srv/[it];`x` y",
    ],
)
def test_install_refuses_a_library_path_that_breaks_the_configs(tmp_path, value):
    import subprocess
    import sys

    install = (Path(__file__).resolve().parent.parent / "deploy" / "install.sh").read_text()
    start = install.index("env_value() {")
    function = install[start : install.index("\n}\n", start) + 3]
    check_from = install.index('LIBRARY_PATH_VALUE="$(env_value LIBRARY_PATH')
    check = install[check_from : install.index("\nfi\n", check_from) + 4]
    repo = tmp_path / "repo"
    (repo / "adder").mkdir(parents=True)
    (repo / ".venv" / "bin").mkdir(parents=True)
    (repo / ".venv" / "bin" / "python").symlink_to(sys.executable)
    # Single quotes: dotenv takes the text as it is, with no ${...} expansion.
    raw = f"'{value[3:]}'" if value.startswith("ok:") else value
    (repo / "adder" / ".env").write_text(f"LIBRARY_PATH={raw}\n", encoding="utf-8")
    script = (
        f'set -euo pipefail\nREPO="$1"\n{function}\n{check}\necho "accepted: [$LIBRARY_PATH_VALUE]"'
    )

    run = subprocess.run(["bash", "-c", script, "_", str(repo)], capture_output=True, text=True)

    if value.startswith("ok:"):
        assert run.returncode == 0, run.stderr
        assert run.stdout == f"accepted: [{value[3:]}]\n"
    else:
        assert run.returncode == 1, run.stdout
        assert "LIBRARY_PATH in adder/.env contains" in run.stderr


def test_backup_rotation_ignores_foreign_and_odd_names(tmp_path):
    """Rotation parsed ls: a name with a space could make it delete elsewhere."""
    import os
    import shutil
    import sqlite3
    import subprocess

    project = tmp_path / "project"
    (project / "deploy").mkdir(parents=True)
    (project / "adder").mkdir()
    shutil.copy(Path(__file__).resolve().parent.parent / "deploy" / "backup.sh", project / "deploy")
    con = sqlite3.connect(project / "adder" / "adder.db")
    con.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY)")
    con.commit()
    con.close()
    backups = tmp_path / "backups"
    backups.mkdir()
    victim = backups / "keep.txt"
    victim.write_text("keep me")
    for i in range(12):
        (backups / f"env_2026090{i % 10}_0{i}0000").write_text("x")
    # Old: ls | xargs split this into "env_x" and "keep.txt" and deleted the latter.
    (backups / "env_x keep.txt").write_text("odd")
    (backups / "env_notes").write_text("mine")
    # Oldest of all, so it is in the tail the rotation deletes.
    for odd in ("env_x keep.txt", "env_notes"):
        os.utime(backups / odd, (1, 1))
    # The old script stopped early without any playlists_* under pipefail.
    (backups / "playlists_20260901_000000.tar.gz").write_bytes(b"")

    run = subprocess.run(
        ["bash", str(project / "deploy" / "backup.sh")],
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "BACKUP_DIR": str(backups)},
        capture_output=True,
    )

    assert victim.exists(), "a file that is not a backup was deleted"
    assert run.returncode == 0, run.stderr
    assert victim.read_text() == "keep me"
    assert (backups / "env_notes").exists()
    assert (backups / "env_x keep.txt").exists()
    assert len(list(backups.glob("env_[0-9]*"))) == 10


def test_a_json_body_is_capped_before_it_is_read(client, monkeypatch):
    """FastAPI reads and parses a JSON body before verify_token runs: without
    a token, a 500 MB body to any POST was held in memory and parsed (security
    review, 08.10.2026). Every body now has a cap: by Content-Length at once,
    and by the bytes as they come for a body sent in chunks."""
    from fastapi.testclient import TestClient

    monkeypatch.setattr(http_layers, "DEFAULT_BODY_LIMIT", 1000)
    stranger = TestClient(client.app)
    big = b'{"items": [' + b"0," * 1000 + b"0]}"

    def chunks():
        for start in range(0, len(big), 100):
            yield big[start : start + 100]

    assert stranger.post("/api/covers", content=big).status_code == 413
    assert stranger.post("/api/covers", content=chunks()).status_code == 413
    assert client.put("/api/playlists/x/tracks", content=big).status_code == 413
    # Under the cap nothing changes: no token — 401.
    assert stranger.post("/api/covers", json={"items": []}).status_code == 401


def test_an_artist_photo_from_a_phone_is_not_refused_for_its_size(client):
    """The cap on every body (b441448) left /api/artist-photo at the 2 MB
    meant for JSON: a 3-6 MB photo straight from a phone got 413, though the
    handler takes up to MAX_COVER_BYTES (code review, 08.10.2026)."""
    from adder import config

    photo = b"\xff\xd8\xff" + b"\0" * (3 * 1024 * 1024)
    assert len(photo) < config.MAX_COVER_BYTES
    response = client.post(
        "/api/artist-photo",
        params={"name": "Nobody"},
        files={"image": ("photo.jpg", photo, "image/jpeg")},
        headers=AUTH,
    )
    assert response.status_code != 413, response.text


def test_every_upload_route_has_its_own_body_limit():
    """A route that takes a file must be listed with an upload limit; the
    default is for JSON and is far too small for a picture or a track."""
    import inspect

    from fastapi import UploadFile

    found = []
    for route in _api_routes():
        hints = inspect.signature(route.endpoint).parameters.values()
        if not any(
            UploadFile in (p.annotation, *getattr(p.annotation, "__args__", ())) for p in hints
        ):
            continue
        found.append(route.path)
        path = route.path.replace("{name}", "x").replace("{playlist}", "x")
        for method in route.methods:
            limit = http_layers.upload_limit(method, path)
            assert limit is not None and limit > http_layers.DEFAULT_BODY_LIMIT, (
                method,
                route.path,
            )
    # import, replace-file, a playlist's cover, an artist's photo: a check that
    # found none (string annotations, say) would pass for nothing.
    assert len(found) >= 4, found


def test_a_unicode_line_break_never_reaches_a_file_name():
    from adder import ingest

    assert ingest.sanitize_filename("Foo\u2028Bar\x85Baz\u2029") == "FooBarBaz"
    assert ingest.sanitize_filename("Семья\u00a0👨\u200d👩") == "Семья\u00a0👨\u200d👩"


def test_every_journal_message_stays_on_one_line():
    """Названия из тегов попадают в журнал во многих местах (тексты песен,
    треки со стороны); экранировать каждое — пропустить какое-то."""
    import logging

    from adder import runtime

    formatter = runtime.TaskIdFormatter("%(message)s")
    record = logging.LogRecord(
        "adder.lyrics",
        logging.WARNING,
        __file__,
        1,
        "LRCLIB failed for %s",
        ("Song\n[x] fake\u2028line",),
        None,
    )
    out = formatter.format(record)
    assert out == "LRCLIB failed for Song\\n[x] fake\\u2028line"
    plain = logging.LogRecord("adder.app", logging.INFO, __file__, 1, "Ок\u00a0тут", None, None)
    assert formatter.format(plain) == "Ок\u00a0тут"


def test_install_opens_no_ports_and_leaves_navidrome_alone():
    """С 02.12.2026 установщик не открывает порт домашней сети (снаружи — только
    Tailscale) и не трогает Navidrome: служба им больше не пользуется."""
    install = (Path(__file__).resolve().parent.parent / "deploy" / "install.sh").read_text()
    code = "\n".join(line for line in install.splitlines() if not line.lstrip().startswith("#"))
    assert "ufw allow" not in code
    assert "navidrome" not in code.lower()
    assert "sudo " not in code


def test_only_this_machine_and_tailscale_get_an_answer(monkeypatch):
    """02.12.2026: «слушать только через Tailscale» — домашней сети 403."""

    monkeypatch.setattr(config, "ALLOWED_NETWORKS", config.parse_nets(""))
    allowed = http_layers.OnlyAllowedNets.allowed
    for host in ("127.0.0.1", "::1", "100.101.102.103", "fd7a:115c:a1e0::1", "::ffff:127.0.0.1"):
        assert allowed(host, ("127.0.0.1", 8787)), host
    for host in ("10.1.2.3", "192.168.1.20", "8.8.8.8", "::ffff:10.1.2.3", "fe80::1", "junk"):
        assert not allowed(host, ("0.0.0.0", 8787)), host
    # Без адреса: сброшенное (RST) TCP-соединение — нет, unix-сокет — да.
    assert not allowed(None, ("127.0.0.1", 8787))
    assert allowed(None, None)
    assert not allowed("testclient", ("127.0.0.1", 8787))


def test_the_lan_gets_403_before_anything_else(monkeypatch):
    import asyncio
    import ipaddress

    monkeypatch.setattr(config, "ALLOWED_NETWORKS", [ipaddress.ip_network("100.64.0.0/10")])
    reached = []

    async def inner(scope, receive, send):
        reached.append(scope["path"])

    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request", "body": b""}

    guard = http_layers.OnlyAllowedNets(inner)
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/health",
        "headers": [],
        "client": ("10.1.2.3", 5000),
        "server": ("10.1.2.4", 8787),
        "query_string": b"",
    }
    asyncio.run(guard(scope, receive, send))
    assert reached == [] and sent[0]["status"] == 403
    sent.clear()
    asyncio.run(guard(dict(scope, client=None), receive, send))
    assert reached == [] and sent[0]["status"] == 403
    asyncio.run(guard(dict(scope, client=("100.101.102.103", 5000)), receive, send))
    assert reached == ["/health"]


def test_allowed_nets_empty_is_the_default_and_junk_stops_the_start():
    assert config.parse_nets("") == config.parse_nets(config._DEFAULT_NETS)
    assert config.parse_nets(" * ") is None
    for junk in ("bogus", "10.0.0.0/33", ","):
        with pytest.raises(ValueError):
            config.parse_nets(junk)


def test_the_tests_never_read_the_owners_env(tmp_path):
    """ADDER_ENV_FILE: у тестов пустой, у службы — adder/.env, как раньше."""
    assert os.environ["ADDER_ENV_FILE"] == os.devnull
    env_file = tmp_path / "other.env"
    env_file.write_text("API_TOKEN=from-file\nPORT=9999\n")
    code = "from adder import config; print(config.API_TOKEN, config.PORT)"
    clean = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
    }

    def run(**env):
        return subprocess.run(
            [sys.executable, "-c", code], env={**clean, **env}, capture_output=True, text=True
        )

    assert run(ADDER_ENV_FILE=str(env_file)).stdout.split() == ["from-file", "9999"]
    assert run(ADDER_ENV_FILE=os.devnull).returncode != 0  # ключа нет — служба не встаёт
