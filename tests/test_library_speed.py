"""Ревью 02.12.2026: строка по пути словарём, старый список фонотеки, пока
строится новый, и режим WAL — один раз."""

import sqlite3
import threading
import time

from adder import config, db, library, runtime


def _library(tmp_path, monkeypatch, names):
    root = tmp_path / "lib"
    root.mkdir()
    for name in names:
        (root / name).write_bytes(b"")
    monkeypatch.setattr(config, "LIBRARY", root)
    monkeypatch.setattr(
        library,
        "read_tags",
        lambda f: {
            "artist": "A",
            "title": f.stem,
            "album": "",
            "track": None,
            "albumartist": "",
            "duration": 100.0,
        },
    )
    library.invalidate_library_index()
    return root


def test_row_for_finds_by_path_and_follows_changes(tmp_path, monkeypatch):
    root = _library(tmp_path, monkeypatch, ["a.m4a", "b.m4a"])
    assert library.row_for("b.m4a")["title"] == "b"
    assert library.row_for("nope.m4a") is None
    (root / "c.m4a").write_bytes(b"")
    library.invalidate_library_index()
    assert library.row_for("c.m4a")["title"] == "c"


def test_row_for_works_with_a_substituted_index(monkeypatch):
    """Тесты подменяют library_index — row_for тогда перебирает подменённое."""
    monkeypatch.setattr(library, "library_index", lambda: [{"path": "x.m4a", "title": "X"}])
    assert library.row_for("x.m4a")["title"] == "X"
    assert library.row_for("y.m4a") is None


def test_a_stale_index_is_served_while_another_thread_rebuilds(tmp_path, monkeypatch):
    _library(tmp_path, monkeypatch, ["a.m4a"])
    first = library.library_index()
    # Только устарел по времени — не изменён службой.
    library._LIBRARY_INDEX["at"] = time.time() - library.LIBRARY_INDEX_TTL - 1
    library._LIBRARY_INDEX_LOCK.acquire()  # «другой поток» перестраивает
    try:
        got = []
        reader = threading.Thread(target=lambda: got.append(library.library_index()))
        reader.start()
        reader.join(timeout=2)
        assert not reader.is_alive(), "читатель ждал перестройки"
        assert [r["path"] for r in got[0]] == [r["path"] for r in first]
    finally:
        library._LIBRARY_INDEX_LOCK.release()


def test_after_a_change_by_the_service_readers_wait_for_the_fresh_list(tmp_path, monkeypatch):
    root = _library(tmp_path, monkeypatch, ["a.m4a"])
    library.library_index()
    (root / "b.m4a").write_bytes(b"")
    library.invalidate_library_index()
    # Изменение через службу видно сразу, а не через минуту.
    assert {r["path"] for r in library.library_index()} == {"a.m4a", "b.m4a"}


def test_wal_is_switched_on_once_per_file(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "DB_PATH", tmp_path / "x.db")
    db.connect().close()
    assert str(runtime.DB_PATH) in db._WAL_DONE
    mode = sqlite3.connect(runtime.DB_PATH).execute("PRAGMA journal_mode").fetchone()[0]
    assert mode == "wal"
