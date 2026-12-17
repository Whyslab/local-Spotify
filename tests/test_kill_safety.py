"""Убитый посреди записи процесс не должен стоить ни одного трека.

Свойства:
  1. Копия между дисками при замене трека идёт ДО того, как старый файл
     сходит с места: пока копируется, старый лежит на своём имени.
  2. Копия оборвалась (исключение) — старый трек на месте, как был; ни .part,
     ни .replaced не осталось.
  3. Замена удалась — на месте новый, старый в корзине, .part и .replaced нет.
  4. Состояния, которые оставляет убитый процесс, разбираются при запуске:
       .replaced без основного файла  -> возвращается на место;
       .replaced при основном файле   -> уходит в корзину (не удаляется);
       .part старше суток             -> удаляется; моложе — остаётся;
     и ни одна из этих уборок не уничтожает единственную копию трека.
  5. Служба при запуске эту уборку действительно зовёт.
  6. move_atomic не падает, если исходник исчез после успешной замены.
"""

import errno
import os
import shutil
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from adder import config, ingest, library, runtime

FIXTURE = Path(__file__).parent / "fixtures" / "tone.m4a"


@pytest.fixture()
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "API_TOKEN", "test-secret")
    monkeypatch.setattr(config, "MAX_WORKERS", 0)
    folder = config.LIBRARY / "A" / "Singles"
    folder.mkdir(parents=True)
    runtime.TMP_DIR.mkdir(parents=True, exist_ok=True)
    runtime.TRASH_DIR.mkdir(parents=True, exist_ok=True)
    return folder


def _old(lib: Path) -> Path:
    path = lib / "Song.m4a"
    path.write_bytes(b"OLD" * 100)
    return path


def _new() -> Path:
    path = runtime.TMP_DIR / "new.m4a"
    shutil.copy(FIXTURE, path)
    return path


def _leftovers(root: Path) -> list[str]:
    return sorted(p.name for p in root.rglob("*") if p.is_file() and p.name.startswith("."))


def _cross_disk(monkeypatch):
    monkeypatch.setattr(ingest, "_same_disk", lambda file, folder: False)


def test_the_copy_runs_while_the_old_track_still_lies_in_its_place(lib, monkeypatch):
    target = _old(lib)
    _cross_disk(monkeypatch)
    seen = []
    real = shutil.copyfileobj

    def spying(src, dst, *args, **kwargs):
        seen.append((target.exists(), (lib / ".Song.m4a.replaced").exists()))
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, "copyfileobj", spying)

    ingest._take_its_place(_new(), target, 1)

    assert seen == [(True, False)], "старый файл ушёл с места до копии"


def test_a_copy_that_breaks_leaves_the_old_track_untouched(lib, monkeypatch):
    target = _old(lib)
    _cross_disk(monkeypatch)

    def broken(src, dst, *args, **kwargs):
        dst.write(src.read(50))
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(shutil, "copyfileobj", broken)
    source = _new()

    with pytest.raises(OSError):
        ingest._take_its_place(source, target, 1)

    assert target.read_bytes() == b"OLD" * 100
    assert _leftovers(config.LIBRARY) == []
    assert source.exists()


def test_a_successful_replacement_between_disks_leaves_no_hidden_files(lib, monkeypatch):
    target = _old(lib)
    _cross_disk(monkeypatch)
    source = _new()

    ingest._take_its_place(source, target, 1)

    assert target.read_bytes() == FIXTURE.read_bytes()
    assert not source.exists()
    assert _leftovers(config.LIBRARY) == []
    assert [p.read_bytes() for p in runtime.TRASH_DIR.rglob("Song.m4a")] == [b"OLD" * 100]


def test_a_failure_between_the_two_renames_puts_the_old_track_back(lib, monkeypatch):
    target = _old(lib)
    _cross_disk(monkeypatch)
    real = os.replace

    def replace(src, dst, *args, **kwargs):
        if str(src).endswith(".part"):
            raise OSError(errno.EIO, "boom")
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)

    with pytest.raises(OSError):
        ingest._take_its_place(_new(), target, 1)

    assert target.read_bytes() == b"OLD" * 100
    assert _leftovers(config.LIBRARY) == []


def test_a_replacement_on_one_disk_is_still_just_renames(lib):
    target = _old(lib)
    ingest._take_its_place(_new(), target, 1)
    assert target.read_bytes() == FIXTURE.read_bytes()
    assert _leftovers(config.LIBRARY) == []


# ---------------------------------------------------------------------------
# Что остаётся после убитого процесса
# ---------------------------------------------------------------------------


def test_a_hold_without_its_track_returns_to_its_place(lib):
    hold = lib / ".Song.m4a.replaced"
    hold.write_bytes(b"OLD" * 100)  # убили между двумя переименованиями

    counts = ingest.recover_library_leftovers()

    assert (lib / "Song.m4a").read_bytes() == b"OLD" * 100
    assert not hold.exists()
    assert counts["restored"] == 1


def test_a_hold_beside_its_track_goes_to_the_trash_not_to_nothing(lib):
    target = lib / "Song.m4a"
    target.write_bytes(b"NEW")
    (lib / ".Song.m4a.replaced").write_bytes(b"OLD" * 100)

    counts = ingest.recover_library_leftovers()

    assert target.read_bytes() == b"NEW"
    assert [p.read_bytes() for p in runtime.TRASH_DIR.rglob("Song.m4a")] == [b"OLD" * 100]
    assert _leftovers(config.LIBRARY) == []
    assert counts["trashed"] == 1


def test_a_hold_the_trash_refuses_stays_where_it_is(lib, monkeypatch):
    (lib / "Song.m4a").write_bytes(b"NEW")
    hold = lib / ".Song.m4a.replaced"
    hold.write_bytes(b"OLD" * 100)

    def refuse(file, relative):
        raise OSError(errno.EACCES, "no")

    monkeypatch.setattr(library, "move_to_trash", refuse)

    counts = ingest.recover_library_leftovers()

    assert hold.read_bytes() == b"OLD" * 100
    assert counts["kept"] == 1


def test_old_partial_copies_go_and_young_ones_stay(lib):
    old = lib / f".Song.{'a' * 16}.part"
    young = lib / f".Other.{'b' * 16}.part"
    for part in (old, young):
        part.write_bytes(b"half")
    day = 24 * 3600
    os.utime(old, (time.time() - day - 60, time.time() - day - 60))

    counts = ingest.recover_library_leftovers()

    assert not old.exists()
    assert young.exists()
    assert counts["parts_removed"] == 1


def test_only_our_temporary_files_are_removed(lib):
    """Чужие скрытые файлы и треки не трогаются, как бы стары ни были."""
    keep = [
        lib / "Song.m4a",
        lib / ".hidden-note.txt",
        lib / ".Song.m4a.part",  # не наше имя: без 16 знаков хвоста
        lib / ".nothex.zzzzzzzzzzzzzzzz.part",
    ]
    for path in keep:
        path.write_bytes(b"data")
        os.utime(path, (1, 1))

    ingest.recover_library_leftovers()

    assert all(p.exists() for p in keep)


def test_hidden_folders_are_not_entered(lib):
    folder = config.LIBRARY / ".stfolder"
    folder.mkdir()
    hold = folder / ".Song.m4a.replaced"
    hold.write_bytes(b"x")

    ingest.recover_library_leftovers()

    assert hold.exists()
    assert not (folder / "Song.m4a").exists()


def test_the_service_runs_the_cleanup_when_it_starts(lib):
    hold = lib / ".Song.m4a.replaced"
    hold.write_bytes(b"OLD" * 100)
    from adder import app as app_module

    with TestClient(app_module.app):
        pass

    assert (lib / "Song.m4a").read_bytes() == b"OLD" * 100


def test_a_failing_cleanup_does_not_stop_the_service(lib, monkeypatch):
    def boom():
        raise RuntimeError("diskfull")

    monkeypatch.setattr(ingest, "recover_library_leftovers", boom)
    from adder import app as app_module

    with TestClient(app_module.app) as client:
        assert client.get("/health").status_code in (200, 503)


def test_a_source_that_vanished_after_the_copy_is_not_an_error(lib, monkeypatch):
    source = _new()
    target = lib / "Moved.m4a"
    real = os.replace
    crossed = []

    def replace(src, dst, *args, **kwargs):
        if not crossed and Path(src) == source:
            crossed.append(1)
            raise OSError(errno.EXDEV, "cross-device")
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    real_copystat = shutil.copystat

    def copystat_then_lose_source(src, dst, *args, **kwargs):
        real_copystat(src, dst, *args, **kwargs)
        Path(src).unlink()  # его убрала чистка tmp

    monkeypatch.setattr(shutil, "copystat", copystat_then_lose_source)

    ingest.move_atomic(source, target)

    assert target.read_bytes() == FIXTURE.read_bytes()


def test_an_old_version_waiting_for_the_trash_is_not_overwritten_by_the_next_replacement(lib):
    """Корзина отказала в прошлый раз, версия лежит как .replaced — другой копии нет."""
    target = _old(lib)
    hold = lib / ".Song.m4a.replaced"
    hold.write_bytes(b"FIRST")

    ingest._take_its_place(_new(), target, 1)

    assert target.read_bytes() == FIXTURE.read_bytes()
    kept = sorted(p.read_bytes() for p in runtime.TRASH_DIR.rglob("*.m4a"))
    assert kept == sorted([b"FIRST", b"OLD" * 100])
    assert _leftovers(config.LIBRARY) == []


@pytest.mark.parametrize("cross_disk", [False, True])
def test_a_waiting_version_the_trash_still_refuses_stops_the_replacement(
    lib, monkeypatch, cross_disk
):
    target = _old(lib)
    hold = lib / ".Song.m4a.replaced"
    hold.write_bytes(b"FIRST")
    if cross_disk:
        _cross_disk(monkeypatch)

    def refuse(*args, **kwargs):
        raise OSError(errno.EACCES, "no")

    monkeypatch.setattr(library, "move_to_trash", refuse)
    source = _new()

    with pytest.raises(OSError):
        ingest._take_its_place(source, target, 1)

    assert target.read_bytes() == b"OLD" * 100
    assert hold.read_bytes() == b"FIRST"
    assert source.exists()
    assert _leftovers(config.LIBRARY) == [".Song.m4a.replaced"]


def test_one_device_number_that_cannot_rename_is_copied_instead(lib, monkeypatch):
    """bind-mount: st_dev совпал, а rename даёт EXDEV — замена всё равно проходит."""
    target = _old(lib)
    source = _new()
    real = os.replace

    def replace(src, dst, *args, **kwargs):
        if Path(src) == source:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)

    ingest._take_its_place(source, target, 1)

    assert target.read_bytes() == FIXTURE.read_bytes()
    assert not source.exists()
    assert _leftovers(config.LIBRARY) == []
    assert [p.read_bytes() for p in runtime.TRASH_DIR.rglob("Song.m4a")] == [b"OLD" * 100]


def test_a_deleted_track_does_not_come_back_as_its_older_version(lib):
    target = _old(lib)
    (lib / ".Song.m4a.replaced").write_bytes(b"FIRST")

    library.delete_track(str(target.relative_to(config.LIBRARY)))
    ingest.recover_library_leftovers()

    assert not target.exists()
    kept = sorted(p.read_bytes() for p in runtime.TRASH_DIR.rglob("*.m4a"))
    assert kept == sorted([b"FIRST", b"OLD" * 100])


def test_the_only_living_copy_returns_before_a_replacement(lib, monkeypatch):
    """Трек остался только как .replaced: сбой замены не должен увезти его в корзину."""
    target = lib / "Song.m4a"
    (lib / ".Song.m4a.replaced").write_bytes(b"ONLY")
    source = _new()
    real = os.replace

    def replace(src, dst, *args, **kwargs):
        if Path(src) == source:
            raise OSError(errno.EIO, "boom")
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)

    with pytest.raises(OSError):
        ingest._take_its_place(source, target, 1)

    assert target.read_bytes() == b"ONLY"
    assert not list(runtime.TRASH_DIR.rglob("*.m4a"))
