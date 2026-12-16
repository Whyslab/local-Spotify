"""Кэши, которыми /health и /api/tasks обходятся при опросе раз в три секунды.

Свойства (по тестам ниже):
  1. Файл подборки, не менявшийся с прошлого вызова, не читается заново.
  2. Любая правка — службой или руками, в том числе с тем же размером и
     возвращённым mtime, — видна со следующего вызова; удалённая подборка
     пропадает, новая появляется.
  3. Кэшированный listing() равен тому, что дал бы чистый (и revision == revision_of).
  4. COUNT(plays) не пересчитывается, пока база не менялась, и точен после
     любой записи — службой или чужим процессом.
  5. check_dependencies не обходит PATH заново, пока ничего не менялось, и видит
     появление, исчезновение и потерю права запуска сразу.
  6. /api/tasks делает число запросов, не зависящее от числа строк, а флаг
     «replaced» тот же, что у replaced_by.
"""

import os
import sqlite3
import stat
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from adder import config, db, ingest, library, playlists, runtime

real_check = ingest.check_dependencies  # conftest подменяет его на каждый тест
LONG_AGO = time.time() - 3600


@pytest.fixture()
def lib(tmp_path):
    config.LIBRARY.mkdir(parents=True, exist_ok=True)
    playlists._LISTING_CACHE.clear()
    return config.LIBRARY


def _age(path: Path) -> None:
    """Файл «остыл»: его mtime давно в прошлом, и отпечатку можно верить."""
    os.utime(path, (LONG_AGO, LONG_AGO))


def _m3u(lib: Path, name: str, lines: list[str]) -> Path:
    path = lib / f"{name}.m3u"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class _Reads:
    def __init__(self, monkeypatch):
        self.n = 0
        real = Path.read_bytes

        def counting(path):
            if path.suffix == ".m3u":
                self.n += 1
            return real(path)

        monkeypatch.setattr(Path, "read_bytes", counting)


def test_an_unchanged_playlist_file_is_not_read_again(lib, monkeypatch):
    _age(_m3u(lib, "Один", ["A/x.m4a", "A/y.m4a"]))
    _age(_m3u(lib, "Два", ["B/z.m4a"]))
    playlists.listing()  # первый вызов читает
    reads = _Reads(monkeypatch)

    again = playlists.listing()

    assert reads.n == 0
    assert [(p["name"], p["tracks"]) for p in again] == [("Два", 1), ("Один", 2)]


def test_a_cached_listing_equals_a_fresh_one_and_the_revision_matches_the_file(lib):
    one = _m3u(lib, "Один", ["A/x.m4a", "A/y.m4a"])
    _age(one)
    first = playlists.listing()
    cached = playlists.listing()
    playlists._LISTING_CACHE.clear()
    fresh = playlists.listing()

    assert first == cached == fresh
    assert fresh[0]["revision"] == playlists.revision_of(one)
    assert fresh[0]["first"] == "A/x.m4a"


def test_an_edit_by_the_service_shows_at_once(lib):
    _age(_m3u(lib, "Один", ["A/x.m4a"]))
    before = playlists.listing()[0]

    playlists.write("Один", ["A/x.m4a", "A/y.m4a"], before["revision"])
    after = playlists.listing()[0]

    assert after["tracks"] == 2
    assert after["revision"] != before["revision"]


def test_a_hand_edit_with_the_same_size_and_the_old_mtime_shows_too(lib):
    path = _m3u(lib, "Один", ["A/x.m4a"])
    _age(path)
    before = playlists.listing()[0]
    old = path.stat()

    path.write_text("A/q.m4a\n", encoding="utf-8")  # тот же размер
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))  # и тот же mtime
    after = playlists.listing()[0]

    assert after["first"] == "A/q.m4a"
    assert after["revision"] != before["revision"]


def test_a_hand_edit_right_after_the_first_look_shows_too(lib):
    """Файловая система с грубыми часами: правка в ту же долю секунды."""
    path = _m3u(lib, "Один", ["A/x.m4a"])
    playlists.listing()

    path.write_text("A/q.m4a\n", encoding="utf-8")

    assert playlists.listing()[0]["first"] == "A/q.m4a"


def test_a_removed_playlist_goes_and_a_new_one_comes(lib):
    one = _m3u(lib, "Один", ["A/x.m4a"])
    _age(one)
    playlists.listing()

    one.unlink()
    _age(_m3u(lib, "Новая", ["B/z.m4a"]))

    assert [p["name"] for p in playlists.listing()] == ["Новая"]
    assert list(playlists._LISTING_CACHE) == [str(lib / "Новая.m3u")]


# ---------------------------------------------------------------------------
# COUNT(plays)
# ---------------------------------------------------------------------------


@pytest.fixture()
def counted(tmp_path, monkeypatch):
    db.db_init()
    monkeypatch.setattr(db, "_PLAYS_CACHE", None)
    queries = []
    real = db.db_query

    def spy(sql, params=()):
        queries.append(sql)
        return real(sql, params)

    monkeypatch.setattr(db, "db_query", spy)
    return queries


def _age_db() -> None:
    for suffix in ("", "-wal"):
        path = Path(f"{runtime.DB_PATH}{suffix}")
        if path.exists():
            _age(path)


def _insert_play(connect=None):
    con = connect() if connect else db.connect()
    con.execute(
        "INSERT INTO plays(path, played_at, played_seconds) VALUES('A/x.m4a', "
        "datetime('now','localtime'), 30)"
    )
    con.commit()
    con.close()


def test_the_play_count_is_not_recounted_while_the_database_is_still(counted):
    assert db.plays_logged() == 0
    _age_db()
    db.plays_logged()  # теперь отпечатку можно верить
    counted.clear()

    assert db.plays_logged() == 0
    assert counted == []


def test_the_play_count_is_exact_after_a_write_by_the_service_and_by_hand(counted):
    # Открытое соединение не даёт последнему закрывшемуся свернуть WAL в
    # основной файл: запись остаётся только в -wal, как при работе службы.
    keeper = db.connect()
    keeper.execute("SELECT COUNT(*) FROM plays").fetchall()
    db.plays_logged()
    _age_db()
    db.plays_logged()

    _insert_play()
    assert db.plays_logged() == 1

    _age_db()
    assert db.plays_logged() == 1
    # Чужой процесс (рука в sqlite3): тот же файл, мимо модуля db.
    con = sqlite3.connect(runtime.DB_PATH)
    con.execute("DELETE FROM plays")
    con.commit()
    con.close()
    keeper.close()
    assert db.plays_logged() == 0


# ---------------------------------------------------------------------------
# check_dependencies
# ---------------------------------------------------------------------------


@pytest.fixture()
def bins(tmp_path, monkeypatch):
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", str(folder))
    monkeypatch.setattr(ingest, "_DEPS_CACHE", None)
    return folder


def _program(folder: Path, name: str) -> Path:
    path = folder / name
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def test_dependencies_follow_what_is_installed_without_a_restart(bins):
    assert real_check() == {"ffmpeg": "missing", "js_runtime": "missing"}
    _program(bins, "ffmpeg")
    assert real_check()["ffmpeg"] == "missing"  # ffprobe ещё нет
    _program(bins, "ffprobe")
    deno = _program(bins, "deno")
    assert real_check() == {"ffmpeg": "ok", "js_runtime": "ok"}
    deno.chmod(0o644)  # потерял право на запуск
    assert real_check()["js_runtime"] == "missing"
    deno.chmod(0o755)
    assert real_check()["js_runtime"] == "ok"
    deno.unlink()
    assert real_check()["js_runtime"] == "missing"


def test_dependencies_do_not_walk_the_path_again_when_nothing_changed(bins, monkeypatch):
    for name in ("ffmpeg", "ffprobe", "deno"):
        _program(bins, name)
    assert real_check() == {"ffmpeg": "ok", "js_runtime": "ok"}
    calls = []
    real_which = ingest.shutil.which
    monkeypatch.setattr(
        ingest.shutil, "which", lambda *a, **k: calls.append(a) or real_which(*a, **k)
    )

    assert real_check() == {"ffmpeg": "ok", "js_runtime": "ok"}
    assert calls == []
    assert stat.S_ISREG(os.stat(bins / "deno").st_mode)


def test_a_changed_path_variable_is_noticed(bins, tmp_path, monkeypatch):
    for name in ("ffmpeg", "ffprobe"):
        _program(bins, name)
    assert real_check()["ffmpeg"] == "ok"
    monkeypatch.setenv("PATH", str(tmp_path))
    assert real_check()["ffmpeg"] == "missing"


# ---------------------------------------------------------------------------
# /api/tasks без N+1
# ---------------------------------------------------------------------------


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "API_TOKEN", "test-secret")
    monkeypatch.setattr(config, "MAX_WORKERS", 0)
    config.LIBRARY.mkdir(parents=True, exist_ok=True)
    library.invalidate_library_index()
    from adder import app as app_module

    with TestClient(app_module.app) as test_client:
        test_client.headers.update({"Authorization": "Bearer test-secret"})
        yield test_client


def _gone_tasks(count: int, replaced_every: int = 2) -> dict[str, bool]:
    """count готовых задач, чьих файлов нет; каждая replaced_every-я — заменена."""
    expected = {}
    for i in range(count):
        old = f"A/Singles/Old{i}.m4a"
        db.db_exec(
            "INSERT INTO tasks(url, status, result_path) VALUES(?, 'done', ?)",
            (f"https://www.youtube.com/watch?v={i:011d}", old),
        )
        if i % replaced_every == 0:
            new = f"A/Singles/New{i}.m4a"
            (config.LIBRARY / new).parent.mkdir(parents=True, exist_ok=True)
            (config.LIBRARY / new).write_bytes(b"x")
            db.db_exec("INSERT INTO swaps(old_path, new_path) VALUES(?, ?)", (old, new))
        expected[old] = i % replaced_every == 0
    library.invalidate_library_index()
    return expected


def test_the_task_list_asks_the_database_the_same_number_of_times_for_any_length(
    client, monkeypatch
):
    expected = _gone_tasks(40)
    queries = []
    real = db.db_query
    monkeypatch.setattr(
        db, "db_query", lambda sql, params=(): queries.append(sql) or real(sql, params)
    )

    rows = client.get("/api/tasks").json()

    assert len(rows) == 40
    assert len(queries) <= 4, queries
    assert {r["result_path"]: r["replaced"] for r in rows} == expected
    assert all(r["gone"] for r in rows)


def test_the_batch_answer_is_the_one_replaced_by_gives(client):
    expected = _gone_tasks(6)
    # Цепочка: замена, которая сама исчезла и была заменена.
    db.db_exec(
        "INSERT INTO swaps(old_path, new_path) VALUES('A/Singles/New0.m4a', 'A/Singles/Last.m4a')"
    )
    (config.LIBRARY / "A/Singles/Last.m4a").write_bytes(b"x")
    (config.LIBRARY / "A/Singles/New0.m4a").unlink()
    library.invalidate_library_index()
    paths = list(expected)

    batch = library.replaced_by_many(paths)

    assert batch == {p: library.replaced_by(p) for p in paths}
    assert batch["A/Singles/Old0.m4a"] == "A/Singles/Last.m4a"
