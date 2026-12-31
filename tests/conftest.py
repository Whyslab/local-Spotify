"""Test-wide setup that has to happen before any test module is imported.

adder.config refuses to import without an API_TOKEN -- deliberately, since the
API is reachable from the LAN and an empty token must fail closed. That means
test modules cannot import adder.* at the top level unless the variable is
already set, which is why this lives in conftest rather than in a fixture.
"""

import os
import socket
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("API_TOKEN", "test-secret")
# Настоящий adder/.env — фонотека, порт и ключи владельца — тестам не нужен:
# с ним они на разных машинах проверяли бы разное. Файла нет — и фонотека по
# умолчанию тоже не настоящая: пустая папка, которой никто не создавал.
os.environ["ADDER_ENV_FILE"] = os.devnull
os.environ.setdefault("LIBRARY_PATH", str(Path(tempfile.gettempdir()) / "local-spotify-no-library"))
# Рабочий стол — не часть теста: играющий браузер виден ему как плеер (MPRIS), и
# клавиша «стоп» или наушники останавливали музыку посреди теста (31.12.2026).
os.environ["DBUS_SESSION_BUS_ADDRESS"] = "disabled:"

PROJECT_ROOT = str(Path(__file__).resolve().parents[1])
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


import pytest  # noqa: E402

from adder import api_home  # noqa: E402

# Playwright's WebKit build does not start on Arch (libvpx.so.9 is in neither
# the repositories nor the AUR), so the iPhone-engine tests run in CI only,
# where RUN_WEBKIT=1. Left out loudly, in the run's header, not skipped quietly.
RUN_WEBKIT = os.environ.get("RUN_WEBKIT") == "1"
collect_ignore = [] if RUN_WEBKIT else ["test_ui_webkit.py"]


# Метки ставятся по файлу: «pytest -m "not browser and not sound"» — быстрый
# прогон без браузера и без сборки переходов (README, «Разработка»).
MARKS = {
    "test_ui.py": "browser",
    "test_ui_mix.py": "browser",
    "test_ui_webkit.py": "browser",
    "test_transition_render.py": "sound",
}


def pytest_configure(config):
    config.addinivalue_line("markers", "browser: интерфейс в настоящем браузере (Playwright)")
    config.addinivalue_line("markers", "sound: сборка переходов, минуты счёта")
    config.addinivalue_line(
        "markers", "rows_as_live: строки вне экрана пропускаются, как у человека (test_ui.py)"
    )
    config.addinivalue_line(
        "markers", "service_worker: страницу берёт настоящий sw.js, как у человека (test_ui.py)"
    )


def pytest_collection_modifyitems(items):
    for item in items:
        mark = MARKS.get(item.path.name)
        if mark:
            item.add_marker(mark)


def pytest_report_header(config):
    if RUN_WEBKIT:
        return "WebKit (iPhone engine): tests/test_ui_webkit.py included"
    return "WebKit (iPhone engine): tests/test_ui_webkit.py left out, runs in CI (RUN_WEBKIT=1)"


@pytest.fixture(autouse=True)
def _outside_stays_offline(monkeypatch, tmp_path, request):
    """Умное перемешивание спрашивает Deezer о новых треках — в тестах нет.

    Иначе любой тест, дёргающий /api/shuffle, ходил бы в сеть и писал в
    настоящий кэш рядом с кодом. Тесты самих треков со стороны возвращают
    настоящий подбор у себя (см. test_outside.py).
    """
    import collections
    import queue

    from adder import discography, outside, runtime

    monkeypatch.setattr(runtime, "OUTSIDE_DIR", tmp_path / "outside-cache")
    # Журнал действий — у каждого теста свой (настоящий journal.py и так не тронет).
    monkeypatch.setattr(runtime, "JOURNAL_PATH", tmp_path / "journal.db")
    monkeypatch.setattr(runtime, "THUMB_DIR", tmp_path / "thumb-cache")
    monkeypatch.setattr(runtime, "WEB_COVERS_DIR", tmp_path / "web-covers")
    monkeypatch.setattr(runtime, "ARTIST_PHOTOS_DIR", tmp_path / "artist-photos")
    monkeypatch.setattr(runtime, "ARTIST_IMPORT_FILE", tmp_path / "artist-import.json")
    monkeypatch.setattr(runtime, "NEW_RELEASES_FILE", tmp_path / "new-releases.json")
    monkeypatch.setattr(runtime, "WEEKLY_FILE", tmp_path / "weekly.json")
    # Фоновый разбор «Артиста целиком» тестам не нужен: шаг проверяется
    # напрямую (discography.step), а живой поток ходил бы на YouTube.
    monkeypatch.setattr(discography, "start", lambda queue_one: None)
    monkeypatch.setattr(runtime, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(outside, "candidates", lambda *args, **kwargs: [])
    # Добавление трека измеряет его отдельным процессом и спрашивает Deezer
    # об альбоме — в тестах ни того, ни другого.
    from adder import analysis, enrich, ingest

    monkeypatch.setattr(analysis, "analyse_track", lambda path: None)
    monkeypatch.setattr(enrich, "lookup", lambda artist, title: None)
    monkeypatch.setattr(enrich, "musicbrainz_lookup", lambda artist, title: None)
    # YouTube Music (студийная версия вместо клипа) — сеть: по умолчанию он
    # «не отвечает», и всё качается как прислано, без пометок. Свои тесты
    # (test_studio.py) подставляют выдачу сами.
    from adder import studio

    monkeypatch.setattr(studio, "_search", lambda query, limit: None)
    # Широкий поиск чистой записи (test_clean_search.py) — SoundCloud и YouTube.
    from adder import clean_search

    monkeypatch.setattr(clean_search, "versions", lambda *a, **k: ([], False))
    monkeypatch.setattr(studio, "kind", lambda video_id: None)
    monkeypatch.setattr(studio, "describe", lambda video_id: None)
    # «Починка» («Клипы»): скачанные версии и бэкапы — в папку теста, а
    # счётчики скачиваний — свои у каждого теста. Поток в тестах не стартует
    # (repair.start смотрит runtime.under_test), шаг зовут напрямую.
    from adder import repair

    monkeypatch.setattr(repair, "DIR", tmp_path / "repair")
    monkeypatch.setattr(repair, "BACKUP_DIR", tmp_path / "repair-backup")
    # Итог сверки с чистыми копиями — личные данные: у теста своя папка.
    from adder import uncensored

    monkeypatch.setattr(uncensored, "DATA", tmp_path / "fcensor-audit")
    monkeypatch.setattr(uncensored, "CLIPS_DATA", tmp_path / "clip-backups")
    monkeypatch.setattr(uncensored, "OLD_CLIPS", tmp_path / "old-clips")
    monkeypatch.setattr(repair, "_downloads", collections.deque())
    monkeypatch.setattr(repair, "_last_download", 0.0)
    monkeypatch.setattr(repair, "_banned_until", 0.0)
    monkeypatch.setattr(ingest, "LAST_DOWNLOAD", 0.0)
    monkeypatch.setattr(studio, "_KINDS", {})
    # Граф артистов — файл ночного прохода; у теста свой (пустой). Кэши
    # звучания и графа — состояние процесса: каждому тесту свои.
    from adder import artist_graph, sonic

    monkeypatch.setattr(artist_graph, "GRAPH_FILE", tmp_path / "artist-graph.json")
    sonic.forget()
    artist_graph.forget()
    # Найденные Deezer артисты помнятся в процессе — каждому тесту свои.
    from adder import similar, sources

    monkeypatch.setattr(similar, "_found", {})
    monkeypatch.setattr(similar, "_down", {})
    # Поиск YouTube внутри процесса — сеть мимо run_yt_dlp, который тесты
    # подменяют сами; выдача помнится 10 минут — каждому тесту своя.
    monkeypatch.setattr(sources, "_search_in_process", lambda query, count: None)
    monkeypatch.setattr(sources, "_search_cache", {})
    # «Под настроение» главной кэшируются в процессе — каждому тесту свои.

    monkeypatch.setitem(api_home._MOOD_CACHE, "key", None)
    # И обход текстов в фоне — тоже сеть.
    from adder import lyrics

    monkeypatch.setattr(lyrics, "start_backfill", lambda: None)
    # Добавление трека сразу спрашивает текст — в тестах каталог «не знает»
    # ничего, а кэш свой у каждого теста.
    monkeypatch.setattr(lyrics, "CACHE_DIR", tmp_path / "lyrics-cache")
    monkeypatch.setattr(lyrics, "_ask", lambda *args, **kwargs: {})
    monkeypatch.setattr(lyrics, "_search", lambda *args, **kwargs: {})
    # /health не должен зависеть от того, стоят ли на машине с тестами
    # ffmpeg и Deno (настоящая проверка — в test_dependencies.py).
    monkeypatch.setattr(ingest, "check_dependencies", lambda: {"ffmpeg": "ok", "js_runtime": "ok"})
    # Всплывающие уведомления на рабочем столе — не во время тестов.
    from adder import config

    monkeypatch.setattr(config, "DESKTOP_NOTIFICATIONS", False)
    # И ListenBrainz — только в своих тестах, с подменённым requests.
    monkeypatch.setattr(config, "LISTENBRAINZ_TOKEN", "")
    # Пауза после ограничения YouTube — состояние процесса; каждому тесту своя.
    monkeypatch.setattr(runtime, "_yt_pause_until", 0.0)
    # Очередь скачиваний — состояние модуля; каждому тесту своя.
    monkeypatch.setattr(outside, "_jobs", queue.Queue())
    monkeypatch.setattr(outside, "_pending", set())
    monkeypatch.setattr(outside, "_fetch_times", collections.deque())
    monkeypatch.setattr(outside, "_keep_times", collections.deque())
    monkeypatch.setattr(outside, "_asked_by_hand", set())
    # Адреса в очереди добавления — тоже состояние процесса: тест, который
    # ставит задачу без рабочих потоков, оставлял её здесь навсегда, и
    # скачивания со стороны в следующих тестах ждали «своих задач» вечно.
    monkeypatch.setattr(runtime, "PROCESSING_URLS", set())
    # Задания импорта плейлистов — тоже в памяти процесса; каждому тесту свои.
    from adder import playlist_import

    monkeypatch.setattr(playlist_import, "_JOBS", {})
    # Всё, куда служба пишет, — во временную папку теста, даже если тест
    # сам об этом не подумал. Иначе TestClient на выходе чистил настоящий
    # adder/tmp — там живая служба держит скачивания в процессе, — а на входе
    # читал настоящую базу и фонотеку.
    # Модуль, который сам поднимает сервер на все свои тесты (test_ui.py) и
    # сам указывает ему папки во временном каталоге, ставит OWN_RUNTIME.
    if not getattr(request.module, "OWN_RUNTIME", False):
        from adder import covers, playlists

        monkeypatch.setattr(runtime, "TMP_DIR", tmp_path / "tmp")
        monkeypatch.setattr(runtime, "DB_PATH", tmp_path / "adder.db")
        monkeypatch.setattr(runtime, "TRASH_DIR", tmp_path / "trash")
        monkeypatch.setattr(config, "LIBRARY", tmp_path / "library")
        monkeypatch.setattr(covers, "COVERS_DIR", tmp_path / "playlist-covers")
        monkeypatch.setattr(playlists, "HISTORY_DIR", tmp_path / "playlist-history")
    # TestClient приходит с адресом «testclient»: фильтр сетей — в своих тестах.
    monkeypatch.setattr(config, "ALLOWED_NETWORKS", None)
    # Текст для нового трека ищется в своём потоке, и тот переживал тест:
    # просыпался после снятия заглушек, звал настоящий LRCLIB, и сторож
    # ронял уже следующий, ни в чём не виноватый тест (плавающая ошибка
    # test_library_write). В тестах — сразу и тут же.
    monkeypatch.setattr(ingest, "_lyrics_for_new_track", lambda relative: None)


_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Tests must never reach YouTube, Deezer, iTunes, or LRCLIB.

    The service swallows network errors on purpose (a failed cover lookup must
    not fail a download), so simply blocking sockets would hide a test that
    forgot to mock something. Every attempted connection is recorded instead,
    and the test that made it fails at teardown, naming the address. Loopback
    stays open for tests that start a local server on purpose.
    """
    attempts = []

    def allowed(sock, address):
        if sock.family == socket.AF_UNIX:
            return True
        host = address[0] if isinstance(address, tuple) else address
        return host in ("127.0.0.1", "::1", "localhost") and not _is_proxy(address)

    def refuse(self, address):
        if allowed(self, address):
            return _real_connect(self, address)
        attempts.append(address)
        raise ConnectionRefusedError(f"network access in tests is blocked: {address}")

    def refuse_ex(self, address):
        if allowed(self, address):
            return _real_connect_ex(self, address)
        attempts.append(address)
        return 111  # ECONNREFUSED

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse_ex)

    yield

    assert not attempts, (
        f"test tried to open network connections {attempts}; "
        "mock the call (yt-dlp, enrich, requests, httpx) instead"
    )


def _is_proxy(address) -> bool:
    """An HTTP(S) proxy on loopback still leads to the internet."""
    from urllib.parse import urlparse

    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        proxy = urlparse(os.environ.get(name, ""))
        if proxy.port and proxy.port == address[1]:
            return True
    return False
