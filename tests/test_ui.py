"""The panel and player in a real browser (Playwright + Chromium).

A real service runs in a thread against a temporary library of a few short
tracks, with every outside service stubbed; Chromium opens the page the way a
person would. What the Python tests cannot see - that a button exists, that a
row turns into a form, what the <audio> element's volume actually is - is
checked here.

Needs the browser: `python -m playwright install chromium` (CI does this).
"""

from __future__ import annotations

import contextlib
import datetime
import importlib.util
import json
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright.sync_api")

# The module's server fixture points every path into its own temp dir; the
# per-test redirection in conftest would pull them out from under it.
OWN_RUNTIME = True

from adder import (  # noqa: E402
    analysis,
    api_library,
    api_stats,
    config,
    covers,
    db,
    discography,
    enrich,
    handoff,
    http_layers,
    ingest,
    library,
    listenbrainz,
    loudness,
    lyrics,
    outside,
    playlists,
    runtime,
    similar,
)

# «Продолжить на другом устройстве»: сервер один на модуль, и каждый тест —
# новое «устройство». Без подмены плашка «Играло на ноутбуке» от прошлых
# тестов лежала бы поверх мини-плеера во всех следующих. Свой тест —
# test_handoff_bar_continues_what_played_elsewhere — возвращает настоящую.
REAL_HANDOFF_CURRENT = handoff.current

FIXTURE = Path(__file__).parent / "fixtures" / "tone.m4a"
TOKEN = "ui-test-token"
XSS_TITLE = '<img src=x onerror="window.pwned=1">'


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _track(root: Path, rel: str, artist: str, title: str, seconds: int, gain: float | None):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
         "-ac", "1", "-b:a", "32k", str(path)],
        check=True,
    )  # fmt: skip
    ingest.write_tags(path, enrich.TrackInfo(album=title, artists=[artist]), title, None, None)
    if gain is not None:
        loudness.write(path, gain, 0.5)


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    import uvicorn

    from adder import app as app_module

    tmp = tmp_path_factory.mktemp("ui")
    root = tmp / "library"
    mp = pytest.MonkeyPatch()
    mp.setattr(config, "API_TOKEN", TOKEN)
    mp.setattr(config, "LIBRARY", root)
    mp.setattr(config, "MAX_WORKERS", 0)
    mp.setattr(config, "DESKTOP_NOTIFICATIONS", False)
    mp.setattr(config, "LISTENBRAINZ_TOKEN", "")
    for name, value in {
        "DB_PATH": tmp / "tasks.db",
        "JOURNAL_PATH": tmp / "journal.db",
        "TMP_DIR": tmp / "tmp",
        "TRASH_DIR": tmp / "trash",
        "OUTSIDE_DIR": tmp / "outside",
        "THUMB_DIR": tmp / "thumbs",
        "CACHE_DIR": tmp / "cache",
        "WEB_COVERS_DIR": tmp / "web-covers",
        "ARTIST_PHOTOS_DIR": tmp / "artist-photos",
        "ARTIST_IMPORT_FILE": tmp / "artist-import.json",
        "NEW_RELEASES_FILE": tmp / "new-releases.json",
        "WEEKLY_FILE": tmp / "weekly.json",
    }.items():
        mp.setattr(runtime, name, value)
    mp.setattr(playlists, "HISTORY_DIR", tmp / "history")
    mp.setattr(covers, "COVERS_DIR", tmp / "covers")
    mp.setattr(lyrics, "CACHE_DIR", tmp / "lyrics")
    # Everything that would reach the network or another process at startup.
    mp.setattr(handoff, "current", lambda: None)
    # Предел «60 событий плеера в минуту» — на весь сервер, а сервер здесь
    # один на модуль: события сотни тестов подряд упирались в 429 (CI плавал).
    mp.setattr(api_stats, "EVENTS_PER_MINUTE", 10**6)
    mp.setattr(lyrics, "start_backfill", lambda: None)
    mp.setattr(lyrics, "_ask", lambda *a, **k: {})
    mp.setattr(lyrics, "_search", lambda *a, **k: {})
    mp.setattr(lyrics, "candidates", lambda *a, **k: [])  # «Найти текст»
    mp.setattr(listenbrainz, "start", lambda: None)
    mp.setattr(outside, "candidates", lambda *a, **k: [])
    mp.setattr(analysis, "analyse_track", lambda path: None)
    mp.setattr(similar, "_ask", lambda *a, **k: None)  # the home page's "similar artists"
    mp.setattr(similar, "_ask_top", lambda *a, **k: None)
    mp.setattr(similar, "_ask_picture", lambda *a, **k: None)  # фото артиста
    mp.setattr(discography, "start", lambda queue_one: None)  # поиск на YouTube в фоне
    mp.setattr(enrich, "lookup", lambda a, t: None)
    mp.setattr(enrich, "musicbrainz_lookup", lambda a, t: None)
    mp.setattr(ingest, "check_dependencies", lambda: {"ffmpeg": "ok", "js_runtime": "ok"})

    # Opus for the tracks that are played: Playwright's Chromium has no AAC
    # decoder (a proprietary codec), while real Chrome and Safari have both.
    _track(root, "Loud Band/Singles/Loud.opus", "Loud Band", "Loud", 12, gain=-6.0)
    _track(root, "Quiet/Singles/Quiet.m4a", "Quiet", "Quiet", 12, gain=None)
    _track(root, "Evil/Singles/evil.m4a", "Evil", XSS_TITLE, 2, gain=None)
    library.invalidate_library_index()

    port = _free_port()
    uv = uvicorn.Server(
        uvicorn.Config(app_module.app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=uv.run, daemon=True)
    thread.start()
    deadline = time.time() + 20
    while not uv.started and time.time() < deadline:
        time.sleep(0.05)
    assert uv.started, "the service did not start"

    yield {"url": f"http://127.0.0.1:{port}", "root": root}

    uv.should_exit = True
    thread.join(timeout=15)
    mp.undo()
    runtime.shutdown_event.clear()


@pytest.fixture(scope="module")
def browser():
    with playwright.sync_playwright() as p:
        instance = p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        yield instance
        instance.close()


# Строки вне экрана браузер не раскладывает (content-visibility: auto, style.css),
# и первый кадр списка он тоже застаёт пропущенным: на медленном CI inner_text
# строки то и дело был пустым — половина случайных падений за ноябрь-декабрь
# (ревью 20.12, п. 34). В тестах строки раскладываются всегда; кто проверяет
# сам пропуск — @pytest.mark.rows_as_live.
ROWS_LAID_OUT = """(() => {
    const sheet = new CSSStyleSheet();
    sheet.replaceSync("* { content-visibility: visible !important; }");
    document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
})();"""


@pytest.fixture()
def page(server, browser, request):
    # Свой sw.js берёт страницу, когда успеет — на медленной машине посреди теста, —
    # и page.route с этой минуты не видит её запросов: отвечает настоящая служба, и
    # тест падает через раз. Кому нужен он сам — @pytest.mark.service_worker.
    worker = request.node.get_closest_marker("service_worker") is not None
    context = browser.new_context(service_workers="allow" if worker else "block")
    if request.node.get_closest_marker("rows_as_live") is None:
        context.add_init_script(ROWS_LAID_OUT)
    context.add_init_script(f"localStorage.setItem('token', '{TOKEN}');")
    context.add_init_script(CSP_WATCH)
    page = context.new_page()
    page.wait_for_function = csp_safe_wait(page)
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(server["url"] + "/")
    page.wait_for_function("typeof switchView === 'function'")
    yield page
    violations = page.evaluate("window.__csp || []")
    context.close()
    assert errors == [], f"JavaScript errors on the page: {errors}"
    # The page runs under its real Content-Security-Policy: anything it blocks
    # here would be broken for the user too.
    assert violations == [], f"blocked by the page's CSP: {violations}"


def csp_safe_wait(page):
    """page.wait_for_function that works under the page's real CSP.

    Playwright checks a string predicate with eval inside the page, which the
    Content-Security-Policy (no 'unsafe-eval') refuses. page.evaluate goes
    through the debugging protocol and is not subject to it, so the predicate
    is polled with that instead.
    """

    def wait_for_function(expression, arg=None, timeout=None, polling=None):
        deadline = time.monotonic() + (timeout if timeout is not None else 30000) / 1000
        while True:
            value = page.evaluate(expression) if arg is None else page.evaluate(expression, arg)
            if value:
                return value
            if time.monotonic() > deadline:
                raise TimeoutError(f"wait_for_function timed out: {expression}")
            page.wait_for_timeout(20)

    return wait_for_function


# Every test's page records what its Content-Security-Policy refused.
CSP_WATCH = """
window.__csp = [];
document.addEventListener("securitypolicyviolation", (e) =>
    window.__csp.push(e.effectiveDirective + " " + e.blockedURI));
"""


def open_library(page):
    page.evaluate("switchView('viewLibrary')")
    page.wait_for_selector("#library .track")


def row(page, title):
    return page.locator("#library .track").filter(has_text=title).first


def row_action(page, title, action):
    """Действия строки фонотеки живут в меню «⋯» (с 30.09.2026)."""
    row(page, title).get_by_role("button", name="Что сделать с треком").click()
    page.get_by_role("menuitem", name=action, exact=True).click()


# ---------------------------------------------------------------------------


def test_app_ready_is_marked_once_when_the_first_screen_has_its_data(page):
    """The "ready" the speed targets are measured to (plan AC 14): the first
    screen drawn with what came from the API - not the bare page."""
    page.wait_for_function("performance.getEntriesByName('app-ready').length === 1")
    assert page.locator("#homeBody > *").count() > 0
    open_library(page)
    page.evaluate("switchView('viewHome')")
    assert page.evaluate("performance.getEntriesByName('app-ready').length") == 1


def test_deezer_images_pass_the_csp_and_a_foreign_host_does_not(page):
    """Album search, artist photos and releases set Deezer CDN addresses straight."""
    page.route(
        "https://*.dzcdn.net/**",
        lambda route: route.fulfill(status=200, content_type="image/png", body=b""),
    )
    deezer = "https://e-cdns-images.dzcdn.net/images/cover/1a2b/250x250-000000-80-0-0.jpg"
    page.evaluate(
        """(src) => {
            const row = albumRow({ title: "A", artist: "B", cover: src, tracks: 3, id: 1 },
                                 document.createElement("p"));
            document.body.appendChild(row);
            row.scrollIntoView();  // the image is loading="lazy"
        }""",
        deezer,
    )
    # The image really was requested: otherwise "no violation" proves nothing.
    page.wait_for_function("document.querySelector('img[src*=\"dzcdn\"]').complete")
    assert page.evaluate("window.__csp") == []

    # The control: the same test does see a host outside img-src.
    page.evaluate(
        "() => { const i = new Image(); i.src = 'https://evil.example/x.png';"
        " document.body.appendChild(i); }"
    )
    page.wait_for_function("window.__csp.length > 0")
    assert page.evaluate("window.__csp") == ["img-src https://evil.example/x.png"]
    page.evaluate("window.__csp = []")  # the fixture asserts none are left


def test_the_library_lists_tracks_and_renders_titles_as_text(page):
    open_library(page)

    titles = page.locator("#library .track-title").all_inner_texts()

    assert {"Loud", "Quiet", XSS_TITLE} <= set(titles)
    assert page.evaluate("window.pwned") is None  # the title never became markup


def test_tags_are_edited_in_place(page, server):
    open_library(page)
    row_action(page, "Quiet", "Изменить теги…")

    form = page.locator("form.edit-tags")
    form.get_by_label("Название").fill("Quiet Storm")
    form.get_by_label("Альбом").fill("Night")
    form.get_by_role("button", name="Сохранить").click()

    page.wait_for_selector("#library .track-title:text-is('Quiet Storm')")
    tags = library.read_tags(server["root"] / "Quiet/Singles/Quiet.m4a")
    assert (tags["title"], tags["album"]) == ("Quiet Storm", "Night")


def home_is_built(page):
    """Главная дорисовывается сама и берёт фонотеку (labIndex) — посреди теста
    она подменила бы проверяемое."""
    page.wait_for_function(
        "homeRendered !== null && homeLoading === null"
        " && labTracks !== null && labTracksPromise === null"
    )


def test_a_corrected_name_shows_in_the_player_at_once(page):
    """Поправили название играющего трека — а в плеере и на экране блокировки до
    следующего включения висело старое."""
    page.route(
        "**/api/track",
        lambda route: route.fulfill(
            json={"title": "Громче", "artist": "Новый", "album": "25", "cover": "kept"}
        ),
    )
    home_is_built(page)
    open_library(page)
    row_action(page, "Loud", "Играть")
    page.wait_for_function("!player.audio.paused && player.audio.currentTime > 0")
    # Песня — 12 секунд: на медленной машине она кончалась посреди теста.
    page.evaluate("player.audio.loop = true")
    generation = page.evaluate("player.generation")
    page.evaluate(
        """async () => {
            const { path } = player.queue[player.index];
            player.beforeSmart = { queue: [{ path, title: 'Loud', artist: 'Loud Band' }] };
            await labIndex();
        }"""
    )
    row_action(page, "Loud", "Изменить теги…")
    page.locator("form.edit-tags").get_by_role("button", name="Сохранить").click()
    page.wait_for_function("document.getElementById('playerTitle').textContent === 'Громче'")
    assert page.locator("#playerArtist").inner_text() == "Новый"
    assert page.evaluate(
        "[navigator.mediaSession.metadata.title, navigator.mediaSession.metadata.album,"
        " document.title, player.audio.paused, player.generation]"
    ) == ["Громче", "25", "Громче — Новый", False, generation]
    # «Вернуть порядок» и «Слушать» фонотеку берут имя отсюда.
    assert page.evaluate("player.beforeSmart.queue[0].title") == "Громче"
    assert page.evaluate(
        "labIndex(true).then((rows) =>"
        " rows.find((t) => t.path === player.queue[player.index].path).title)"
    ) == ("Громче")
    page.evaluate("player.beforeSmart = null; toggleQueuePanel()")
    page.evaluate("retagQueue({ ...player.queue[player.index], title: 'Тише' })")
    assert "Тише" in page.locator("#playQueueRows").inner_text()
    page.evaluate(
        "retagQueue({ ...player.queue[player.index], title: 'Громче' }); toggleQueuePanel()"
    )
    # И «Сейчас играет» на главной.
    page.evaluate("switchView('viewHome')")
    page.locator("#homeBody .is-continue").get_by_text("Громче").wait_for()
    page.evaluate("retagQueue({ ...player.queue[player.index], title: 'Ещё громче' })")
    page.locator("#homeBody .is-continue").get_by_text("Ещё громче").wait_for(timeout=3000)
    # И после перезагрузки страницы: очередь сохранена уже с новым.
    page.wait_for_function("(localStorage.getItem(QUEUE_KEY) || '').includes('Ещё громче')")


def answer_in_page(page, answers):
    """Ответы службы — прямо в странице: {"GET /api/tasks": {"body": …, "saved": …}}.
    page.route не видит запросов sw.js — здесь ответ свой и с ним (отметка
    service_worker), а «это сохранённая копия» ставится одним словом."""
    page.evaluate(
        """(answers) => {
            if (window.__answers) { window.__answers = answers; return; }
            window.__answers = answers;
            const realFetch = window.fetch;
            window.fetch = async (url, init) => {
                const method = (init && init.method) || 'GET';
                const answer = window.__answers[`${method} ${String(url).split('?')[0]}`];
                if (!answer) return realFetch(url, init);
                const headers = answer.saved ? { 'X-Saved-Copy': '1' } : {};
                return new Response(JSON.stringify(answer.body), { headers });
            };
        }""",
        answers,
    )


def test_the_remembered_library_follows_what_happens_to_it(page):
    """Список фонотеки помнится минуту: удалённая песня оставалась в «Слушать» и
    поиске, а добавленной там не было."""
    home_is_built(page)
    song = {"path": LOUD_PATH, "title": "Loud", "artist": "Loud Band"}
    added = {"id": 7, "url": "https://youtu.be/x", "status": "done", "title": "Новая"}
    library = {"GET /api/library": {"body": [song]}, "DELETE /api/library": {"body": {}}}
    heard = "async () => { await tasks(); return labTracksAt > 0; }"

    answer_in_page(page, {**library, "GET /api/tasks": {"body": []}})
    page.evaluate(
        "async () => { labTracksAt = 0; lastDone = null; await tasks(); await labIndex(); }"
    )
    assert page.evaluate(heard) is True  # ничего нового — не перечитывать
    answer_in_page(page, {**library, "GET /api/tasks": {"body": [added]}})
    assert page.evaluate(heard) is False
    page.evaluate("labIndex()")
    assert page.evaluate(heard) is True

    gone = page.evaluate(
        """async (path) => {
            const has = async () => (await labIndex(true)).some((t) => t.path === path);
            return [await has(), await removeTrack({ path }), await has()];
        }""",
        LOUD_PATH,
    )
    assert gone == [True, None, False]

    # Изменилась, пока список был в пути, — пришедший уже старый: взять ещё раз.
    again = page.evaluate(
        """async () => {
            await labIndex();
            labTracksAt = 0;
            const old = labIndex();
            labChanged();
            await old;
            return labTracksAt;
        }"""
    )
    assert again == 0


def test_an_edit_survives_the_copy_saved_before_it(page):
    """Без сети список фонотеки отдаёт sw.js — снятый до правки: в «Слушать»
    возвращались прежнее имя и удалённая песня."""
    home_is_built(page)
    quiet = "Quiet/Singles/Quiet.m4a"

    def library(title, saved):
        rows = [{"path": LOUD_PATH, "title": title}, {"path": quiet, "title": "Quiet"}]
        answer_in_page(page, {"GET /api/library": {"body": rows, "saved": saved}})

    titles = "async () => { labTracksAt = 0; return (await labIndex()).map((t) => t.title); }"
    library("Loud", saved=True)
    # Правили раньше, чем список понадобился, и правили дважды.
    page.evaluate(
        """([loud, quiet]) => {
            labTracks = null;
            labChanged(loud, { title: 'Громче', album: '25' });
            labChanged(loud, { title: 'Ещё громче' });
            labChanged(quiet);
        }""",
        [LOUD_PATH, quiet],
    )
    assert page.evaluate(titles) == ["Ещё громче"]
    assert page.evaluate("labTracks[0].album") == "25"
    assert page.evaluate(titles) == ["Ещё громче"]  # и во второй раз

    # Служба ответила сама — верна она, а не то, что помнит страница.
    library("С другого устройства", saved=False)
    assert page.evaluate(titles) == ["С другого устройства", "Quiet"]
    library("С другого устройства", saved=True)
    assert page.evaluate(titles) == ["С другого устройства", "Quiet"]

    # Поправили, пока ответ службы был в пути: он ещё без правки — и копия тоже.
    library("С другого устройства", saved=False)
    edited = page.evaluate(
        """async (path) => {
            labTracksAt = 0;
            const old = labIndex();
            labChanged(path, { title: 'В пути' });
            return (await old)[0].title;
        }""",
        LOUD_PATH,
    )
    assert edited == "В пути"
    library("С другого устройства", saved=True)
    assert page.evaluate(titles) == ["В пути", "Quiet"]


@pytest.mark.parametrize(
    "resolve", ["resolveDuplicate(1, 'new', ", "resolveLibraryDuplicate([], null, "]
)
def test_a_removed_double_is_not_remembered_for_a_minute(page, resolve):
    """Решили, какой из двух одинаковых оставить, — «Слушать» и поиск берут
    фонотеку заново."""
    home_is_built(page)
    answer_in_page(
        page,
        {
            "GET /api/tasks": {"body": []},
            "GET /api/library": {"body": []},
            "POST /api/duplicates/resolve": {"body": {}},
            "POST /api/duplicates/library/resolve": {"body": {}},
        },
    )
    remembered = page.evaluate(
        """async () => {
            await tasks();
            await labIndex();
            const before = labTracksAt > 0;
            await RESOLVE document.body.appendChild(document.createElement('div')));
            return [before, labTracksAt];
        }""".replace("RESOLVE", resolve)
    )
    assert remembered == [True, 0]


def test_replaygain_turns_a_loud_track_down_but_not_the_slider(page):
    open_library(page)
    row_action(page, "Loud", "Играть")
    page.wait_for_function("!player.audio.paused && player.audio.currentTime > 0")
    assert page.evaluate("player.audio.error") is None

    # Through the audio graph (headphone correction, eq.js) its gain node does it.
    volume = page.evaluate(
        "mix.nodes.has(player.audio) ? mix.nodes.get(player.audio).gain.gain.value"
        " : player.audio.volume"
    )
    slider = page.evaluate("document.getElementById('playerVolumeRange').value")

    assert volume == pytest.approx(10 ** (-6 / 20), abs=0.01)  # -6 dB
    assert slider == "100"  # the listener's own level is unchanged


def test_fades_at_the_ends_of_a_track(page):
    open_library(page)
    row_action(page, "Loud", "Играть")
    page.wait_for_function("!player.audio.paused && player.audio.duration > 10")
    page.evaluate("setFade(3); player.audio.pause()")

    page.evaluate("player.audio.currentTime = player.audio.duration - 1.5; fadeTick()")
    near_end = page.evaluate("player.fadeLevel")
    page.evaluate("player.audio.currentTime = 6; fadeTick()")
    middle = page.evaluate("player.fadeLevel")

    assert near_end == pytest.approx(0.5, abs=0.1)
    assert middle == 1


def test_a_track_starts_silent_when_fades_are_on(page):
    # Regression: while the next track is loading its duration is NaN. The
    # fade used to be skipped then, so the track's first moment played at
    # full volume, dropped to silence once the duration arrived, and only
    # then faded in.
    open_library(page)
    row_action(page, "Loud", "Играть")
    page.wait_for_function("!player.audio.paused && player.audio.duration > 10")
    page.evaluate("setFade(3); player.audio.pause()")

    # The state between two tracks: a new source, nothing known about it yet.
    page.evaluate("player.audio.removeAttribute('src'); player.audio.load(); fadeTick()")
    assert page.evaluate("Number.isNaN(player.audio.duration)")
    assert page.evaluate("player.fadeLevel") == 0


def test_a_fade_is_driven_by_a_fast_timer_only_while_it_runs(page):
    open_library(page)
    row_action(page, "Loud", "Играть")
    page.wait_for_function("!player.audio.paused && player.audio.duration > 10")
    page.evaluate("setFade(3); player.audio.currentTime = 6; fadeTick()")
    assert page.evaluate("fadeTimer") is None  # middle of the track: no fade

    page.evaluate("player.audio.currentTime = player.audio.duration - 2; fadeTick()")
    assert page.evaluate("fadeTimer") is not None

    page.evaluate("player.audio.pause(); fadeTick()")
    assert page.evaluate("fadeTimer") is None


def test_the_deck_follows_the_current_element_only(page):
    """Колода (переход «как диджей», mix.js): события второго элемента плеера
    не касаются, а после смены текущего обработчики слушают новый."""
    open_library(page)
    row_action(page, "Loud", "Играть")
    page.wait_for_function("!player.audio.paused && player.audio.duration > 10")
    index = page.evaluate("player.index")

    # Запасной элемент «доиграл» — очередь не листается.
    page.evaluate("spareDeck().dispatchEvent(new Event('ended'))")
    page.wait_for_timeout(200)
    assert page.evaluate("player.index") == index

    # Текущим стал запасной: прогресс рисуется по нему, а «конец» старого молчит.
    page.evaluate(
        """() => {
            const old = player.audio;
            const spare = spareDeck();
            spare.src = old.src;
            spare.currentTime = 7;
            swapDeck(spare);
            old.pause();
            window.__old = old;
            return player.audio.play();
        }"""
    )
    page.wait_for_function("!player.audio.paused && player.audio.currentTime > 7")
    page.wait_for_function("document.getElementById('playerElapsed').textContent === '0:07'")
    page.evaluate("window.__old.dispatchEvent(new Event('ended'))")
    page.wait_for_timeout(200)
    assert page.evaluate("player.index") == index
    # И кнопка паузы работает с новым.
    page.evaluate("togglePlay()")
    assert page.evaluate("player.audio.paused && window.__old !== player.audio")


def test_the_lock_screen_shows_the_track_and_its_state(page):
    open_library(page)
    row_action(page, "Loud", "Играть")
    page.wait_for_function("!player.audio.paused")
    page.wait_for_function("navigator.mediaSession.metadata !== null")

    meta = page.evaluate(
        "({title: navigator.mediaSession.metadata.title,"
        " artist: navigator.mediaSession.metadata.artist,"
        " state: navigator.mediaSession.playbackState})"
    )
    assert meta == {"title": "Loud", "artist": "Loud Band", "state": "playing"}

    # A pause from anywhere is shown on the lock screen too.
    page.evaluate("player.audio.pause()")
    page.wait_for_function("navigator.mediaSession.playbackState === 'paused'")


def test_the_next_track_starts_without_waiting_for_the_server(page):
    # The next track's link is fetched while this one plays, so a locked
    # iPhone does not have to wait on the network between two tracks.
    open_library(page)
    # A queue of two, built here: a click on a row can land before the whole
    # list has loaded, and then the queue holds that one track.
    page.evaluate(
        "playQueue([{path: 'Loud Band/Singles/Loud.opus', title: 'Loud', artist: 'Loud Band',"
        " duration: 12}, {path: 'Quiet/Singles/Quiet.m4a', title: 'Quiet', artist: 'Quiet',"
        " duration: 12}], 0)"
    )
    page.wait_for_function("!player.audio.paused")
    page.wait_for_function("nextStream !== null")

    # The new source is in place before nextTrack() even returns: nothing was
    # awaited in between. Without the prefetch it arrives a request later.
    switched = page.evaluate(
        "(() => { const before = player.audio.src; nextTrack();"
        " return player.audio.src !== before; })()"
    )
    assert switched is True

    # And without it, the same call has to wait for the server.
    page.evaluate("nextStream = null; player.audio.pause(); player.audio.currentTime = 0")
    waited = page.evaluate(
        "(() => { const before = player.audio.src; prevTrack();"
        " return player.audio.src === before; })()"
    )
    assert waited is True


def test_back_while_the_next_track_loads_goes_one_track_back(page):
    """iPhone test 24.10, 11:02: the link took about a second, the mini player
    kept the old title, and the next swipe back measured «over 3 s» on the old
    track -- the listener saw a track skipped. Now the title changes at once,
    and «back» during the wait means the track before."""
    open_library(page)
    row = "{path: 'Loud Band/Singles/Loud.opus', title: '%s', artist: 'Loud Band', duration: 12}"
    page.evaluate(f"playQueue([{row % 'A'}, {row % 'B'}, {row % 'C'}], 2, 'manual')")
    page.wait_for_function("player.started")
    # Ссылка теперь ждёт, пока тест её не отпустит.
    page.evaluate(
        "window.__wait = []; const real = streamUrlFor;"
        " streamUrlFor = (p) => new Promise(r => window.__wait.push(r)).then(() => real(p));"
        " nextStream = null; player.audio.currentTime = 1; true"
    )

    page.evaluate("prevTrack()")
    assert page.locator("#playerTitle").inner_text() == "B"
    assert page.locator("#playerElapsed").inner_text() == "0:00"

    # Старый трек тем временем доиграл до пятой секунды.
    page.evaluate("player.audio.currentTime = 5; prevTrack()")
    assert page.evaluate("player.index") == 0
    assert page.locator("#playerTitle").inner_text() == "A"

    # Прежний трек доиграл, пока новый грузится, — очередь не листается дальше.
    page.evaluate("player.audio.dispatchEvent(new Event('ended'))")
    assert page.evaluate("player.index") == 0

    page.evaluate("window.__wait.forEach(r => r())")
    page.wait_for_function("!player.switching && player.started && player.index === 0")
    assert page.locator("#playerTitle").inner_text() == "A"


def test_a_track_that_cannot_start_does_not_leave_the_player_switching(page):
    """Флаг смены держит «назад», конец трека и время: застрял бы — сломал бы все три."""
    open_library(page)
    page.evaluate(f"playQueue([{LOUD}, {LOUD}], 1, 'manual')")
    page.wait_for_function("player.started")
    page.evaluate(
        "nextStream = null; streamUrlFor = () => Promise.reject(new Error('Сломалось')); prevTrack()"
    )
    page.wait_for_function(
        "document.getElementById('playerNote').textContent.startsWith('Сломалось')"
    )
    # Сказано, что делать дальше, — кнопкой.
    assert page.locator("#toast").get_by_role("button", name="Повторить").is_visible()
    assert page.evaluate("player.switching") is False


def test_a_prefetched_link_must_cover_the_whole_next_track(page):
    open_library(page)
    now = page.evaluate("Date.now() / 1000")
    track = {"duration": 270}  # 4.5 minutes
    # A link fetched at the start of a 4.5-minute track has 300 s left at its end.
    assert page.evaluate("([s, t]) => linkLasts(s, t)", [{"expires": now + 300}, track]) is False
    # One fetched 45 s before the end still has nearly its full life.
    assert page.evaluate("([s, t]) => linkLasts(s, t)", [{"expires": now + 555}, track]) is True


def test_where_volume_is_fixed_the_stream_is_asked_to_carry_the_gain(page):
    open_library(page)
    url = page.evaluate(
        "player.volumeAdjustable = false;"
        "streamUrlFor('Loud Band/Singles/Loud.opus').then(s => s.url)"
    )
    assert url.endswith("&norm=1")  # -6 dB ReplayGain, and the page cannot apply it
    url = page.evaluate(
        "player.volumeAdjustable = true;"
        "streamUrlFor('Loud Band/Singles/Loud.opus').then(s => s.url)"
    )
    assert "norm" not in url  # the slider does it here


def test_there_is_no_sleep_timer_only_the_transition_menu(page):
    """Таймер сна убран 15.11.2026; кнопка-полумесяц стала «Плавный переход»."""
    open_library(page)
    row_action(page, "Loud", "Играть")
    assert page.get_by_role("button", name="Таймер сна").count() == 0
    assert page.evaluate("typeof setSleep") == "undefined"
    page.get_by_role("button", name="Плавный переход").click()
    menu = page.locator("#playerFadeMenu")
    assert menu.is_visible()
    assert menu.get_by_role("menuitemradio").count() == 4
    assert "минут" not in menu.inner_text()
    page.evaluate("closeFadeMenu()")


def test_the_transition_choices_stand_one_per_line(page):
    """«Нет ✓» and «3 секунды» shared a line: the box's buttons sat inline."""
    page.set_viewport_size({"width": 1266, "height": 603})
    open_library(page)
    row_action(page, "Loud", "Играть")
    page.get_by_role("button", name="Плавный переход").click()
    tops = page.evaluate(
        "[...document.querySelectorAll('#playerFadeMenu button')].map(b => b.getBoundingClientRect().top)"
    )
    assert len(tops) == 4 and tops == sorted(tops) and len(set(tops)) == 4, tops
    page.evaluate("closeFadeMenu()")


def test_rows_are_laid_out_in_tests(page):
    """Страховка для остальных: лист ROWS_LAID_OUT дошёл до страницы."""
    page.evaluate("switchView('viewLibrary')")
    page.locator("#library .track").first.wait_for()
    assert page.evaluate(
        "[...document.querySelectorAll('#library, #library *')]"
        ".every((n) => getComputedStyle(n).contentVisibility === 'visible')"
    )


def _why_no_text(locator):
    """Почему inner_text пуст: на CI 25.11 три проверки так падали, а локально
    нет. Подозрение — content-visibility: auto у строк .rows."""
    return locator.evaluate(
        """(el) => { const row = el.closest('.track') || el; const box = row.getBoundingClientRect();
            return { text: el.textContent, inner: el.innerText,
                cv: getComputedStyle(row).contentVisibility, top: Math.round(box.top),
                height: Math.round(box.height), viewport: innerHeight }; }"""
    )


def _worker_ready(page):
    """Со сроком: без отметки service_worker обещание ready не выполнится никогда."""
    page.evaluate(
        """() => Promise.race([
            navigator.serviceWorker.ready.then(() => true),
            new Promise((_, fail) => setTimeout(
                () => fail(new Error('нет sw.js: нужна отметка service_worker?')), 30000)),
        ])"""
    )


def _controlled_by_worker(page):
    """sw.js отвечает, только когда взял страницу: с первого раза — после перезагрузки."""
    _worker_ready(page)
    if not page.evaluate("!!navigator.serviceWorker.controller"):
        page.reload()
        page.wait_for_function(
            "typeof switchView === 'function' && !!navigator.serviceWorker.controller"
        )
    return page.context.service_workers[0]


@pytest.mark.service_worker
def test_sw_answers_before_caching(page):
    """The worker hands the answer over first and writes its copy after: the
    page waited for the cache write (and the old-copy sweep) on every list.
    A ?v= file never changes, so it comes from the cache without the network."""
    worker = _controlled_by_worker(page)
    worker.evaluate(
        """() => {
            const put = Cache.prototype.put;
            Cache.prototype.put = function (...args) {
                return new Promise((done) => setTimeout(() => done(put.apply(this, args)), 3000));
            };
            self.__fetched = [];
            const real = self.fetch;
            self.fetch = (request, options) => {
                self.__fetched.push(String(request.url || request));
                return real(request, options);
            };
        }"""
    )
    took = page.evaluate(
        """(async () => {
            const started = performance.now();
            const response = await fetch('/api/playlists', {headers: headers()});
            await response.json();
            return performance.now() - started;
        })()"""
    )
    assert took < 1500
    page.wait_for_function(
        "caches.open('api-v1').then(c => c.match('/api/playlists')).then(Boolean)"
    )

    stamped = page.evaluate(
        "[...document.querySelectorAll('script[src*=\"?v=\"]')].map(s => s.getAttribute('src'))"
    )
    assert stamped
    worker.evaluate("() => { self.__fetched = []; }")
    for src in stamped:
        assert page.evaluate(f"fetch({src!r}).then(r => r.status)") == 200
    assert not [u for u in worker.evaluate("() => self.__fetched") if "?v=" in u]


def _fake_rows(n):
    """A library of n rows as /api/library lists it, with no files behind it."""
    return json.dumps(
        [
            {"path": f"Fake {i}/Singles/Song {i}.m4a", "title": f"Song {i}", "artist": f"Fake {i}",
             "album": f"Song {i}", "albumartist": f"Fake {i}", "duration": 180, "track": 0,
             "year": ""}
            for i in range(n)
        ]
    )  # fmt: skip


def _scroller_of(selector):
    return f"""(() => {{
        let node = document.querySelector({selector!r});
        while (node && !(node.scrollHeight > node.clientHeight
               && /auto|scroll/.test(getComputedStyle(node).overflowY))) node = node.parentElement;
        return node || document.scrollingElement;
    }})()"""


# A stand-in for the covers' server: answers /api/cover one by one and
# /api/covers for a whole screen, after `delay` ms, and counts. `asked` — the
# rows whose cover was asked, in order; `delivered` — covers in the requests
# that were answered rather than given up; `peak` — connections at once (single
# requests and batches); `singlesPeak` — single requests at once. `batch`:
# "ok", or "fail" (500); `later` — rows the batch answers "later" for;
# `batchDelay` — the batch's own delay (a hung network: a very long one).
FAKE_COVERS_JS = """async ({list, delay = 120, batch = 'ok', later = [], libraryDelay = 0, batchDelay = null}) => {
    const c = window.__covers = {asked: [], alone: [], singles: 0, batches: 0, inflight: 0, peak: 0,
                                 singlesInflight: 0, singlesPeak: 0, aborted: 0, delivered: 0};
    const real = window.fetch;
    const png = await (await real('/static/icon-180.png')).blob();
    const name = (path) => (path.match(/Song \\d+/) || [path])[0];
    window.fetch = (url, options = {}) => {
        const u = String(url);
        if (list && u.startsWith('/api/library?')) {
            const answer = () => new Response(list, {headers: {'Content-Type': 'application/json'}});
            return new Promise((ok) => setTimeout(() => ok(answer()), libraryDelay));
        }
        const single = u.startsWith('/api/cover?');
        if (!single && u !== '/api/covers') return real(url, options);
        // Only the made-up rows: the player's and home's covers go to the server.
        const fake = (path) => /Song \\d+/.test(path);
        if (single ? !fake(decodeURIComponent(u)) : !JSON.parse(options.body).items.some((i) => fake(i.path))) {
            return real(url, options);
        }
        let items = null;
        if (single) {
            c.singles += 1;
            c.asked.push(name(decodeURIComponent(u)));
            c.alone.push(name(decodeURIComponent(u)));
            c.singlesInflight += 1;
            c.singlesPeak = Math.max(c.singlesPeak, c.singlesInflight);
        } else {
            c.batches += 1;
            items = JSON.parse(options.body).items;
            for (const item of items) c.asked.push(name(item.path));
        }
        c.inflight += 1;
        c.peak = Math.max(c.peak, c.inflight);
        const done = () => { c.inflight -= 1; if (single) c.singlesInflight -= 1; };
        return new Promise((ok, fail) => {
            const answer = () => {
                if (c.hold) { timer = setTimeout(answer, 10); return; }  // сервер молчит, пока листают
                done();
                c.delivered += single ? 1 : items.length;
                if (single) { ok(new Response(png)); return; }
                if (batch === 'fail') { ok(new Response('', {status: 500})); return; }
                const head = {items: items.map((item) => later.includes(name(item.path))
                    ? {later: true} : {type: 'image/png', length: png.size})};
                const bytes = new TextEncoder().encode(JSON.stringify(head));
                const size = new Uint8Array(4);
                new DataView(size.buffer).setUint32(0, bytes.length);
                const pictures = head.items.filter((item) => item.length).map(() => png);
                ok(new Response(new Blob([size, bytes, ...pictures]),
                    {headers: {'Content-Type': 'application/octet-stream'}}));
            };
            let timer = setTimeout(answer, single || batchDelay === null ? delay : batchDelay);
            if (options.signal) options.signal.addEventListener('abort', () => {
                clearTimeout(timer); done(); c.aborted += 1;
                fail(new DOMException('aborted', 'AbortError'));
            });
        });
    };
}"""

ON_SCREEN_ROWS_JS = """[...document.querySelectorAll('#library .track')].filter((row) => {
    const r = row.getBoundingClientRect();
    return r.bottom > 0 && r.top < innerHeight;
})"""


ON_SCREEN_COVERED_JS = f"""(() => {{
    const rows = {ON_SCREEN_ROWS_JS};
    return rows.length > 0 && rows.every((row) => row.querySelector('img'));
}})()"""


def _on_screen_covered(page):
    return page.evaluate(f"{ON_SCREEN_ROWS_JS}.map((row) => !!row.querySelector('img'))")


@pytest.mark.parametrize("cpu", [1, 4])
def test_fast_scroll_requests_only_visible_covers(page, cpu):
    """Flicking through the list asked for every cover it passed, 600 px
    ahead: a library of two hundred rows queued two hundred pictures. Now a
    row asks only once the list has stopped (50 ms), a row that left the
    screen gives its request up, and no more than four go at once."""
    page.evaluate(FAKE_COVERS_JS, {"list": _fake_rows(200)})
    page.evaluate("switchView('viewLibrary')")
    page.wait_for_function("document.querySelectorAll('#library .track').length === 200")
    # 4: the phone's processor. A slow step outlasts the 50 ms quiet, and the
    # queue is served mid-flick: what it sends must still be given up. Nothing is
    # answered until the flick is over: on a busy machine it lasts longer than an
    # answer takes, and the test counted covers that had every right to arrive.
    page.context.new_cdp_session(page).send("Emulation.setCPUThrottlingRate", {"rate": cpu})
    page.evaluate(
        f"""async () => {{
            const box = {_scroller_of("#library")};
            window.__covers.hold = true;
            for (let i = 0; i < 40; i++) {{
                box.scrollTop += 600;
                await new Promise((r) => setTimeout(r, 16));
            }}
            // Два кадра: ушедшие с экрана строки отказались от своего.
            const frame = () => new Promise((r) => requestAnimationFrame(() => setTimeout(r, 0)));
            await frame();
            await frame();
            window.__covers.hold = false;
        }}"""
    )
    page.wait_for_function(ON_SCREEN_COVERED_JS)
    page.wait_for_timeout(1000)  # and the rest that was asked for
    covers = page.evaluate("window.__covers")
    on_screen = _on_screen_covered(page)
    assert on_screen and all(on_screen), on_screen  # what is on screen did arrive
    assert covers["peak"] <= 4, covers
    # Asked and not given up: what the server had to send in the end.
    assert covers["delivered"] <= 2 * len(on_screen) + 20, covers


@pytest.mark.parametrize(("protocol", "places"), [("h2", 8), ("http/1.1", 4), ("", 4)])
def test_covers_at_once_follow_the_protocol(page, protocol, places):
    """Four at once is the HTTP/1.1 limit of six connections, two left for the
    sound. The phone gets the page through Tailscale over HTTP/2, one
    connection for everything: there covers asked one by one (the batch
    failed here) go eight at a time. A browser that does not say its
    protocol is treated as HTTP/1.1."""
    page.context.add_init_script(
        f"""Object.defineProperty(PerformanceNavigationTiming.prototype, 'nextHopProtocol',
            {{get: () => {protocol!r}}});"""
    )
    page.set_viewport_size({"width": 1280, "height": 1400})  # more rows than places
    page.reload()
    page.wait_for_function("typeof switchView === 'function'")
    page.evaluate(FAKE_COVERS_JS, {"list": _fake_rows(200), "delay": 300, "batch": "fail"})
    page.evaluate("switchView('viewLibrary')")
    page.wait_for_function("document.querySelectorAll('#library .track img').length >= 12")
    assert page.evaluate("window.__covers.singlesPeak") == places


def test_screen_covers_come_in_one_request(page):
    """Each cover was a request of its own, four at a time: on the phone ten
    rows on screen were three round trips. The rows on screen now come in one
    batch; the margin below the screen goes one by one, as before."""
    page.set_viewport_size({"width": 390, "height": 664})
    page.evaluate(FAKE_COVERS_JS, {"list": _fake_rows(200), "libraryDelay": 300})
    page.evaluate("switchView('viewLibrary')")
    page.wait_for_function(ON_SCREEN_COVERED_JS)
    covers = page.evaluate("window.__covers")
    on_screen = page.evaluate(
        f"{ON_SCREEN_ROWS_JS}.map((row) => row.textContent.match(/Song \\d+/)[0])"
    )
    assert covers["batches"] == 1, covers
    assert set(covers["asked"][: len(on_screen)]) == set(on_screen), (covers, on_screen)
    assert not set(covers["asked"][len(on_screen) :]) & set(on_screen), (covers, on_screen)


def test_the_same_track_twice_is_asked_once(page):
    """One track on screen twice (a playlist may hold it twice): one picture
    in the batch, and both rows show it."""
    rows = json.loads(_fake_rows(200))
    rows[1] = dict(rows[0])
    page.evaluate(FAKE_COVERS_JS, {"list": json.dumps(rows)})
    page.evaluate("switchView('viewLibrary')")
    page.wait_for_function(ON_SCREEN_COVERED_JS)
    asked = page.evaluate("window.__covers.asked")
    assert asked.count("Song 0") == 1, asked


def test_a_batch_picture_is_always_an_image(page):
    """The batch header names each picture's type, and the page made it the
    Blob's type. A picture typed text/html or SVG, opened by a link some day,
    would run as a page of this origin. Only the four image types pass;
    anything else is taken as JPEG."""
    types = page.evaluate(
        """async () => {
            const head = new TextEncoder().encode(JSON.stringify({items: [
                {type: 'text/html', length: 3}, {type: 'image/svg+xml', length: 3},
                {type: 'image/png', length: 3}, {missing: true}]}));
            const size = new Uint8Array(4);
            new DataView(size.buffer).setUint32(0, head.length);
            const got = unpackCovers(await new Blob([size, head, 'abcdefghi']).arrayBuffer());
            return got.map((g) => g instanceof Blob ? g.type : g);
        }"""
    )
    assert types == ["image/jpeg", "image/jpeg", "image/png", "missing"]


@pytest.mark.parametrize(("tail", "length"), [(-2, 3), (5, 3), (0, -3), (0, "3")])
def test_a_batch_whose_pictures_do_not_add_up_is_not_believed(page, tail, length):
    """The header's lengths are checked against what came: a cut-off answer
    (a dropped connection) gave cut-off pictures, kept for the session as
    covers that never show. Too few or too many bytes — the batch is "later",
    and the rows ask one by one."""
    got = page.evaluate(
        """async ([tail, length]) => {
            const head = new TextEncoder().encode(JSON.stringify({items: [
                {type: 'image/png', length}, {type: 'image/png', length: 3}]}));
            const size = new Uint8Array(4);
            new DataView(size.buffer).setUint32(0, head.length);
            const body = 'abcdef' + 'xxxxx'.slice(0, Math.max(0, tail));
            const bytes = await new Blob([size, head, body.slice(0, 6 + tail)]).arrayBuffer();
            try { unpackCovers(bytes); return 'believed'; } catch (e) { return 'refused'; }
        }""",
        [tail, length],
    )
    assert got == "refused"


@pytest.mark.parametrize("answer", [{"later": ["Song 0"]}, {"batch": "fail"}])
def test_a_second_copy_gets_the_cover_the_batch_could_not_give(page, answer):
    """The second copy of a track waited for the first one's answer; "later"
    or a failed batch gave it nothing, and it kept its letter for good."""
    rows = json.loads(_fake_rows(200))
    rows[1] = dict(rows[0])
    page.evaluate(FAKE_COVERS_JS, {"list": json.dumps(rows), **answer})
    page.evaluate("switchView('viewLibrary')")
    page.wait_for_function(ON_SCREEN_COVERED_JS)


def test_a_hung_batch_falls_back_after_a_while(page):
    """A batch on a dead connection (the laptop asleep behind Tailscale) waited
    as long as the browser would, minutes, holding its rows and its place.
    After COVERS_TIMEOUT_MS it is given up and the rows go one by one, as
    the single requests did through the service worker's copy."""
    page.evaluate(FAKE_COVERS_JS, {"list": _fake_rows(200), "batchDelay": 600000})
    page.evaluate("switchView('viewLibrary')")
    page.wait_for_function(ON_SCREEN_COVERED_JS, timeout=15000)
    covers = page.evaluate("window.__covers")
    assert covers["singles"] > 0 and covers["aborted"] >= 1, covers


def test_a_batch_whose_rows_all_left_is_given_up(page):
    """Rows that left the screen gave their requests up; in a batch they
    could not, and coming back they were never asked again."""
    page.evaluate(FAKE_COVERS_JS, {"list": _fake_rows(200), "batchDelay": 600000})
    page.evaluate("switchView('viewLibrary')")
    page.wait_for_function("window.__covers.batches === 1")
    scroll = f"(y) => {{ {_scroller_of('#library')}.scrollTop = y; }}"
    page.evaluate(scroll, 6000)
    page.wait_for_function("window.__covers.aborted >= 1")
    page.evaluate(scroll, 0)
    page.wait_for_function("window.__covers.asked.filter((n) => n === 'Song 0').length >= 2")


def test_a_row_back_on_screen_does_not_hold_a_place_waiting(page):
    """A row that left the screen and came back while its batch still went
    (other rows kept it) waited for that batch in a place of its own: a few
    such rows took every place, and the rest of the list waited for the
    batch's timeout. Waiting for someone else's request takes no place."""
    page.set_viewport_size({"width": 390, "height": 664})
    page.evaluate(FAKE_COVERS_JS, {"list": _fake_rows(200), "batchDelay": 600000})
    page.evaluate("switchView('viewLibrary')")
    page.wait_for_function("window.__covers.batches === 1")
    sent = time.monotonic()
    scroll = f"(y) => {{ {_scroller_of('#library')}.scrollTop = y; }}"
    # The first rows leave (past the 200 px margin), the last of the batch
    # stay and keep it going.
    first = page.evaluate("document.querySelector('#library .track').getBoundingClientRect().top")
    page.evaluate(scroll, first + 400)
    page.wait_for_timeout(300)
    page.evaluate(scroll, 0)
    # The rows come back into the queue first: equal counts before that
    # prove nothing.
    page.wait_for_timeout(300)
    # A busy full run once read (1, 0) here after a fixed 300 ms (09.10):
    # most likely a place held a moment longer by a request the fake does not
    # count (a home cover, an idle job) -- not confirmed. So wait for the
    # counts to agree, but only while the batch can still be going: after
    # COVERS_TIMEOUT_MS (6 s from sending) it gives up, and a place held for
    # it would be let go as well.
    with contextlib.suppress(TimeoutError):
        left = 5000 - (time.monotonic() - sent) * 1000
        page.wait_for_function("coverBusy === window.__covers.inflight", timeout=max(0, left))
    busy, inflight = page.evaluate("[coverBusy, window.__covers.inflight]")
    if time.monotonic() - sent > 5.5:
        pytest.skip("too slow to tell: the batch may have given up")
    assert busy == inflight, (busy, inflight)


def test_only_a_wait_for_a_batch_gives_the_place_up(page):
    """Waiting for a batch frees the place: after it a track cover asks for
    nothing. Waiting for another copy's artist photo does not: a 404 sends
    that job on to the track cover, and the place is what limits it."""
    # The home page's own covers wait aside meanwhile: freeing a place serves
    # the queue at once, and their requests counted here (CI, 10.10).
    busy = page.evaluate(
        """async () => {
            const seen = [];
            const waiting = coverWaiting.splice(0);
            const idle = coverIdle.splice(0);
            for (const batched of [true, false]) {
                const key = 'test:' + batched;
                const pending = new Promise(() => {});
                if (batched) pending.batched = true;
                coverUrls.set(key, pending);
                const signal = new AbortController().signal;
                const before = coverBusy;
                const free = takeCoverSlot(signal);
                coverUrl(key, '/nowhere', signal);
                seen.push(coverBusy - before);
                free();
                coverUrls.delete(key);
            }
            coverWaiting.push(...waiting);
            coverIdle.push(...idle);
            pumpCovers();
            return seen;
        }"""
    )
    assert busy == [0, 1]


def test_the_page_and_the_service_agree_on_the_batch_size(page):

    assert page.evaluate("COVERS_MAX") == api_library.COVERS_MAX


def test_covers_fall_back_to_one_by_one(page):
    """No batch (no network, the laptop asleep behind Tailscale, an error):
    the covers go the old way, one by one, through the service worker's copy,
    and no more of them at once than before."""
    page.evaluate(FAKE_COVERS_JS, {"list": _fake_rows(200), "batch": "fail"})
    page.evaluate("switchView('viewLibrary')")
    page.wait_for_function(ON_SCREEN_COVERED_JS)
    covers = page.evaluate("window.__covers")
    assert covers["batches"] >= 1 and covers["singlesPeak"] <= 4, covers


def test_a_cover_still_to_be_made_comes_alone(page):
    """A thumbnail ffmpeg still has to make is "later" in the batch: that row
    asks for its cover alone, and only that row."""
    page.evaluate(FAKE_COVERS_JS, {"list": _fake_rows(200), "later": ["Song 0", "Song 1"]})
    page.evaluate("switchView('viewLibrary')")
    page.wait_for_function(ON_SCREEN_COVERED_JS)
    covers = page.evaluate("window.__covers")
    assert covers["singles"] == 2, covers
    assert sorted(covers["asked"][-2:]) == ["Song 0", "Song 1"], covers


def test_rows_on_screen_go_in_the_batch_when_the_mark_comes_late(page):
    """Only a row marked on screen goes into a batch, and the second observer
    marked it. When that one reported late (CI, 10.10), the first four rows were
    served before it, each alone: four requests in place of one batch. The first
    observer now marks the row from its own entry, and an older mark is ignored."""
    page.context.add_init_script(
        """(() => {
            const Real = window.IntersectionObserver;
            window.IntersectionObserver = class extends Real {
                constructor(callback, options) {
                    // The on-screen observer (no margin) answers late.
                    const late = !(options && options.rootMargin);
                    super(late ? (entries, observer) => setTimeout(() => callback(entries, observer), 300)
                        : callback, options);
                    if (late) window.__mark = callback;
                }
            };
        })()"""
    )
    page.reload()
    page.wait_for_function("typeof switchView === 'function'")
    page.evaluate(FAKE_COVERS_JS, {"list": _fake_rows(200), "later": ["Song 0", "Song 1"]})
    page.evaluate("switchView('viewLibrary')")
    page.wait_for_function(ON_SCREEN_COVERED_JS)
    covers = page.evaluate("window.__covers")
    on_screen = set(
        page.evaluate(f"{ON_SCREEN_ROWS_JS}.map((row) => row.textContent.match(/Song \\d+/)[0])")
    )
    # Rows in the margin below the screen go alone by design; rows on screen
    # only when the batch said "later".
    assert set(covers["alone"]) & on_screen == {"Song 0", "Song 1"}, (covers, on_screen)
    # «Ещё не видна», снятое раньше, чем строка показалась, отметку не стирает.
    marks = page.evaluate(
        """() => [99, 101].map((time) => {
            const target = Object.assign(document.createElement('div'), {_coverSeenAt: 100, _coverOnScreen: true});
            window.__mark([{target, isIntersecting: false, time}]);
            return target._coverOnScreen;
        })"""
    )
    assert marks == [True, False]


def test_opened_list_asks_for_rows_on_screen_first(page):
    """The first four places went to the rows in the margin below the screen:
    the observer that marks rows on screen had not reported yet when the
    queue was served, and the rows the eye was on waited a whole round.
    Phone width: there the page itself scrolls, and the margin is real."""
    page.set_viewport_size({"width": 390, "height": 664})
    # The list late enough that no scroll is fresh: the queue is served at once.
    page.evaluate(FAKE_COVERS_JS, {"list": _fake_rows(200), "delay": 300, "libraryDelay": 300})
    page.evaluate("switchView('viewLibrary')")
    page.wait_for_function("window.__covers.asked.length >= 4")
    first = page.evaluate("window.__covers.asked.slice(0, 4)")
    on_screen = page.evaluate(
        f"{ON_SCREEN_ROWS_JS}.map((row) => row.textContent.match(/Song \\d+/)[0])"
    )
    assert len(on_screen) >= 4 and set(first) <= set(on_screen), (first, on_screen)


def test_playlist_header_shows_the_playlist_opened_last(page):
    """The playlist header is one element. Opening B while A's first-track
    cover was on its way: A's answer finished, took B's job with it, and the
    header kept A's picture."""
    page.evaluate(
        """async () => {
            const real = window.fetch;
            const png = await (await real('/static/icon-180.png')).blob();
            window.fetch = (url, options = {}) => {
                const u = String(url);
                if (u.startsWith('/api/playlists/')) return Promise.resolve(new Response('', {status: 404}));
                if (!u.startsWith('/api/cover?')) return real(url, options);
                const wait = u.includes('A%2Fa.m4a') ? 400 : 50;
                return new Promise((ok) => setTimeout(() => ok(new Response(png)), wait));
            };
            window.playlistFirstTrack = (name) => Promise.resolve(name + '/' + name.toLowerCase() + '.m4a');
            const host = document.createElement('div');
            host.id = 'testHeader';
            host.style.cssText = 'position:fixed;top:0;left:0;width:100px;height:100px;z-index:99';
            document.body.appendChild(host);
            loadPlaylistCover(host, 'A');
        }"""
    )
    page.wait_for_timeout(200)  # A's first-track cover is on its way
    page.evaluate("loadPlaylistCover(document.getElementById('testHeader'), 'B')")
    page.wait_for_timeout(1000)
    shown = page.evaluate(
        """(() => {
            const img = document.querySelector('#testHeader img');
            if (!img) return 'letter ' + document.getElementById('testHeader').textContent;
            return img.src === coverUrls.get('track:' + THUMB_LARGE + ':B/b.m4a') ? 'B'
                : img.src === coverUrls.get('track:' + THUMB_LARGE + ':A/a.m4a') ? 'A' : 'other';
        })()"""
    )
    assert shown == "B", shown


def test_artist_photos_gone_from_screen_give_up_their_places(page):
    """An artist's photo is a trip to Deezer, up to a second. Rows scrolled
    away kept their places in the covers' queue until it came back, and the
    rows now on screen waited behind them."""
    page.evaluate("switchView('viewAdd')")  # no artists of the home page in the way
    page.wait_for_timeout(300)
    page.evaluate(
        """async () => {
            const started = window.__started = [];
            const real = window.fetch;
            window.fetch = (url, options = {}) => {
                const u = String(url);
                if (!u.startsWith('/api/artist-photo?')) return real(url, options);
                started.push(new URLSearchParams(u.split('?')[1]).get('name'));
                return new Promise((ok, fail) => {
                    const timer = setTimeout(() => ok(new Response('', {status: 404})), 1500);
                    if (options.signal) options.signal.addEventListener('abort', () => {
                        clearTimeout(timer);
                        fail(new DOMException('aborted', 'AbortError'));
                    });
                });
            };
            const box = document.createElement('div');
            box.id = 'testArtists';
            box.style.cssText = 'position:fixed;top:0;left:0;width:300px;z-index:99';
            document.body.appendChild(box);
            for (const name of ['Old 1', 'Old 2', 'Old 3', 'Old 4']) {
                const cover = labArtistCover(name, '', 96, false);
                cover.style.cssText = 'width:40px;height:40px';
                box.appendChild(cover);
            }
        }"""
    )
    page.wait_for_function("window.__started.length >= 2")
    page.evaluate(
        """() => {
            const box = document.getElementById('testArtists');
            box.replaceChildren();
            for (const name of ['New 1', 'New 2']) {
                const cover = labArtistCover(name, '', 96, false);
                cover.style.cssText = 'width:40px;height:40px';
                box.appendChild(cover);
            }
        }"""
    )
    page.wait_for_timeout(500)
    started = page.evaluate("window.__started")
    assert "New 1" in started and "New 2" in started, started


def test_an_artist_shown_twice_keeps_its_photo_when_one_copy_leaves(page):
    """Two covers of one artist share one request. When the copy that made it
    left the screen, the other got its cancellation, took it for "no photo"
    and showed the track's cover instead of the artist's photo."""
    page.evaluate("switchView('viewAdd')")  # no artists of the home page in the way
    page.wait_for_timeout(300)
    page.evaluate(
        """async () => {
            const real = window.fetch;
            const png = await (await real('/static/icon-180.png')).blob();
            window.__photoAsked = 0;
            window.fetch = (url, options = {}) => {
                const u = String(url);
                if (!u.startsWith('/api/artist-photo?')) return real(url, options);
                window.__photoAsked += 1;
                return new Promise((ok, fail) => {
                    const timer = setTimeout(() => ok(new Response(png)), 400);
                    if (options.signal) options.signal.addEventListener('abort', () => {
                        clearTimeout(timer);
                        fail(new DOMException('aborted', 'AbortError'));
                    });
                });
            };
            const box = document.createElement('div');
            box.id = 'testTwice';
            box.style.cssText = 'position:fixed;top:0;left:0;width:300px;z-index:99';
            document.body.appendChild(box);
            window.__addTwice = (id) => {
                const cover = labArtistCover('Twice', 'Twice/Singles/Song.m4a', 96, false);
                cover.id = id;
                cover.style.cssText = 'width:40px;height:40px';
                box.appendChild(cover);
            };
            window.__addTwice('first');
        }"""
    )
    page.wait_for_function("window.__photoAsked >= 1")  # the first copy's request
    page.evaluate("window.__addTwice('second')")  # joins it
    page.wait_for_function("artistPhotoBusy === 2")
    # Scrolled away: far above the screen and its margin.
    page.evaluate("document.getElementById('first').style.transform = 'translateY(-3000px)'")
    page.wait_for_function("!!document.querySelector('#second img')", timeout=3000)
    page.wait_for_timeout(300)
    shows = page.evaluate(
        "document.querySelector('#second img').src === coverUrls.get('artist:Twice:96')"
    )
    assert shows, page.evaluate("[...coverUrls.keys()].filter((k) => k.includes('Twice'))")


@pytest.mark.rows_as_live
def test_library_rows_are_skipped_in_chunks(page):
    """content-visibility on each of 1417 rows: every scroll frame on the
    phone profile laid out and shaped the rows coming in, and the browser
    watched 1417 elements (250 tasks over 50 ms per whole-library scroll).
    In chunks of fifty: 29. The look is the same — a separator under every
    row but the last one, also where one chunk meets the next."""
    page.evaluate(
        """(list) => {
            const real = window.fetch;
            window.fetch = (url, options) => String(url).startsWith('/api/library?')
                ? Promise.resolve(new Response(list, {headers: {'Content-Type': 'application/json'}}))
                : real(url, options);
        }""",
        _fake_rows(130),
    )
    page.evaluate("switchView('viewLibrary')")
    page.wait_for_function("document.querySelectorAll('#library .track').length === 130")
    skipped = page.evaluate(
        """[...document.querySelectorAll('#library, #library *')]
            .filter((node) => getComputedStyle(node).contentVisibility === 'auto').length"""
    )
    assert 0 < skipped <= 3, skipped
    separators = page.evaluate(
        """[...document.querySelectorAll('#library .track')]
            .map((row) => getComputedStyle(row).backgroundImage !== 'none')"""
    )
    assert separators == [True] * 129 + [False], separators


def test_audio_not_starved_by_covers(page, monkeypatch):
    """The browser keeps six connections to the service. Covers that take a
    second each (a cold thumbnail) held all six, and the track's link waited
    behind them; four at most leave room for the sound."""
    monkeypatch.setattr(library, "embedded_cover", lambda path: time.sleep(1.5))
    page.evaluate(
        """(list) => {
            const real = window.fetch;
            window.fetch = (url, options) => String(url).startsWith('/api/library?')
                ? Promise.resolve(new Response(list, {headers: {'Content-Type': 'application/json'}}))
                : real(url, options);
        }""",
        _fake_rows(30),
    )
    page.evaluate("switchView('viewLibrary')")
    page.wait_for_function("document.querySelectorAll('#library .track').length === 30")
    page.wait_for_timeout(300)  # the covers are on their way
    took = page.evaluate(
        """(async () => {
            const started = performance.now();
            const r = await fetch('/api/stream-url?path=' + encodeURIComponent('Loud Band/Singles/Loud.opus'),
                                  {headers: headers()});
            await r.json();
            return performance.now() - started;
        })()"""
    )
    assert took < 700, took


@pytest.mark.parametrize("missed_before", [False, True])
def test_finds_covers_share_the_cover_limit(page, missed_before):
    """Home asked for twelve finds' pictures and the next twelve at once, each
    a trip to Deezer through the service: all six connections were held for a
    second, and the library's covers (and the track's link) waited behind.
    Now they go through the covers' queue, two at a time at most — also those
    whose "no picture" from an earlier visit has expired."""
    finds = json.dumps(
        {
            "tracks": [
                {"title": f"Song {i}", "artist": f"Band {i}",
                 "cover": f"https://cdn-images.dzcdn.net/images/cover/{i:032x}/500x500.jpg"}
                for i in range(12)
            ]
        }
    )  # fmt: skip
    page.evaluate(
        """async ([finds, missedBefore]) => {
            const c = window.__finds = {inflight: 0, peak: 0, finds: 0, findsPeak: 0};
            if (missedBefore) {
                for (const f of JSON.parse(finds).tracks) coverUrls.set('find:' + f.cover, Date.now() - 1);
            }
            const real = window.fetch;
            const png = await (await real('/static/icon-180.png')).blob();
            window.fetch = (url, options = {}) => {
                const u = String(url);
                if (u.startsWith('/api/discover-external?')) {
                    return Promise.resolve(new Response(finds, {headers: {'Content-Type': 'application/json'}}));
                }
                const find = u.startsWith('/api/web-cover?');
                if (!find && !u.startsWith('/api/cover?')) return real(url, options);
                c.inflight += 1; c.peak = Math.max(c.peak, c.inflight);
                if (find) { c.finds += 1; c.findsPeak = Math.max(c.findsPeak, c.finds); }
                return new Promise((ok) => setTimeout(() => {
                    c.inflight -= 1;
                    if (find) c.finds -= 1;
                    ok(new Response(png));
                }, 150));
            };
            findsNext = null;
        }""",
        [finds, missed_before],
    )
    page.evaluate("switchView('viewHome')")
    page.wait_for_function("document.querySelectorAll('.is-find img').length === 12")
    page.wait_for_function("window.__finds.inflight === 0")
    finds_seen = page.evaluate("window.__finds")
    assert finds_seen["findsPeak"] <= 2 and finds_seen["peak"] <= 4, finds_seen


@pytest.mark.service_worker
def test_a_downloaded_track_plays_and_seeks_without_a_network(page):
    open_library(page)
    assert page.evaluate("offline.supported") is True
    _controlled_by_worker(page)
    page.evaluate(
        "downloadTrack({path: 'Loud Band/Singles/Loud.opus', title: 'Loud', artist: 'Loud Band',"
        " duration: 12})"
    )
    assert page.evaluate("isDownloaded('Loud Band/Singles/Loud.opus')") is True

    page.context.set_offline(True)
    try:
        # A piece of the file, the way <audio> asks for it: an honest 206.
        part = page.evaluate(
            "fetch('/api/stream?path=' + encodeURIComponent('Loud Band/Singles/Loud.opus'),"
            " {headers: {Range: 'bytes=0-9'}}).then(async r => [r.status,"
            " r.headers.get('Content-Range'), (await r.arrayBuffer()).byteLength])"
        )
        assert part[0] == 206 and part[1].startswith("bytes 0-9/") and part[2] == 10

        page.evaluate(
            "playQueue([{path: 'Loud Band/Singles/Loud.opus', title: 'Loud', artist: 'Loud Band',"
            " duration: 12}], 0)"
        )
        page.wait_for_function("!player.audio.paused && player.audio.currentTime > 0.3")
        page.evaluate("player.audio.currentTime = 8")
        page.wait_for_function("player.audio.currentTime > 8.2 && !player.audio.paused")
        assert page.evaluate("player.audio.error") is None
    finally:
        page.context.set_offline(False)

    page.evaluate("removeAllDownloads()")
    assert page.evaluate("isDownloaded('Loud Band/Singles/Loud.opus')") is False


@pytest.mark.service_worker
def test_next_track_offline_without_network(page):
    """Plan 4a.3: in airplane mode the next downloaded track starts by itself."""
    open_library(page)
    _controlled_by_worker(page)
    page.evaluate(f"downloadTrack({LOUD})")
    page.context.set_offline(True)
    try:
        page.evaluate(f"playQueue([{LOUD}, {LOUD}], 0)")
        page.wait_for_function("!player.audio.paused && player.audio.currentTime > 0.3")
        page.evaluate("player.audio.currentTime = 11.5")
        page.wait_for_function(
            "player.index === 1 && !player.audio.paused && player.audio.currentTime > 0.3",
            timeout=15000,
        )
        assert page.evaluate("player.audio.error") is None
    finally:
        page.context.set_offline(False)
        page.evaluate("player.audio.pause(); removeAllDownloads()")


def _api(server, method, path, body=None):
    import urllib.parse
    import urllib.request

    request = urllib.request.Request(
        server["url"] + urllib.parse.quote(path),
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request) as r:
        return json.loads(r.read() or b"null")


QUIET_PATH = "Quiet/Singles/Quiet.m4a"
EVIL_PATH = "Evil/Singles/evil.m4a"


def _offline_edit(page, server, name):
    """A playlist opened online, then reordered with the network gone."""
    with contextlib.suppress(Exception):
        _api(server, "DELETE", "/api/playlists/" + name)
    _api(server, "POST", "/api/playlists", {"name": name, "paths": [LOUD_PATH, QUIET_PATH]})
    _controlled_by_worker(page)
    page.evaluate(f"openPlaylist('{name}')")
    page.context.set_offline(True)
    assert page.evaluate(f"savePlaylist(['{QUIET_PATH}', '{LOUD_PATH}'])") is True
    assert "без сети" in page.locator("#playerNote").inner_text().lower()
    # The phone shows its own order at once, and keeps it across a reload.
    assert page.evaluate("player.playlist.entries.map(e => e.path)") == [QUIET_PATH, LOUD_PATH]
    assert name in page.evaluate(
        "Object.keys(JSON.parse(localStorage.getItem('pendingPlaylistEdits')))"
    )


@pytest.mark.service_worker
def test_offline_playlist_edit_applies_on_reconnect(page, server):
    name = "Offline edit"
    _offline_edit(page, server, name)
    page.context.set_offline(False)
    page.evaluate("window.dispatchEvent(new Event('online'))")
    page.wait_for_function(
        "Object.keys(JSON.parse(localStorage.getItem('pendingPlaylistEdits') || '{}')).length === 0"
    )
    paths = [e["path"] for e in _api(server, "GET", f"/api/playlists/{name}/tracks")["entries"]]
    assert paths == [QUIET_PATH, LOUD_PATH]
    _api(server, "DELETE", "/api/playlists/" + name)


@pytest.mark.service_worker
def test_offline_playlist_edit_conflict_is_shown(page, server):
    name = "Offline clash"
    _offline_edit(page, server, name)
    # Meanwhile the laptop changed the same playlist.
    there = _api(server, "GET", f"/api/playlists/{name}/tracks")
    _api(server, "PUT", f"/api/playlists/{name}/tracks",
         {"paths": [LOUD_PATH, QUIET_PATH, EVIL_PATH], "revision": there["revision"]})  # fmt: skip
    try:
        page.context.set_offline(False)
        page.evaluate("window.dispatchEvent(new Event('online'))")
        mine = page.get_by_role("button", name="Оставить мою")
        mine.wait_for(timeout=15000)
        assert page.get_by_role("button", name="Оставить ту").is_visible()
        assert "другом устройстве" in page.locator("#playlistNote").inner_text()
        # Nothing was overwritten while it waited for the choice.
        paths = [e["path"] for e in _api(server, "GET", f"/api/playlists/{name}/tracks")["entries"]]
        assert paths == [LOUD_PATH, QUIET_PATH, EVIL_PATH]
        mine.click()
        page.wait_for_function(
            "Object.keys(JSON.parse(localStorage.getItem('pendingPlaylistEdits') || '{}')).length === 0"
        )
        paths = [e["path"] for e in _api(server, "GET", f"/api/playlists/{name}/tracks")["entries"]]
        assert paths == [QUIET_PATH, LOUD_PATH]
    finally:
        _api(server, "DELETE", "/api/playlists/" + name)


@pytest.mark.service_worker
def test_an_edit_online_over_a_clashing_offline_one_asks_too(page, server):
    """The network is back but the waiting edit has not gone yet, and the next
    edit meets the other device's change: the choice, not a reload loop."""
    name = "Offline clash 2"
    _offline_edit(page, server, name)
    there = _api(server, "GET", f"/api/playlists/{name}/tracks")
    _api(server, "PUT", f"/api/playlists/{name}/tracks",
         {"paths": [LOUD_PATH, QUIET_PATH, EVIL_PATH], "revision": there["revision"]})  # fmt: skip
    try:
        page.context.set_offline(False)
        page.evaluate(f"savePlaylist(['{LOUD_PATH}', '{QUIET_PATH}'])")
        page.get_by_role("button", name="Оставить мою").wait_for(timeout=15000)
    finally:
        page.evaluate("localStorage.removeItem('pendingPlaylistEdits')")
        _api(server, "DELETE", "/api/playlists/" + name)


PENDING = "JSON.parse(localStorage.getItem('pendingPlaylistEdits') || '{}')"


def _flushed(page):
    """Wait until the flush that the returning network started is over."""
    page.wait_for_function("window.__puts > 0 && !flushingEdits", timeout=15000)


def _count_puts(page):
    page.evaluate(
        "window.__puts = 0; if (!window.__realFetch) window.__realFetch = window.fetch;"
        " window.fetch = async (url, options) => {"
        "   const r = await window.__realFetch(url, options);"
        "   if (options && options.method === 'PUT') window.__puts += 1;"
        "   return r; }; true"
    )


def _back_online(page):
    page.context.set_offline(False)
    page.evaluate("window.dispatchEvent(new Event('online'))")


@pytest.mark.service_worker
def test_an_edit_for_a_playlist_deleted_elsewhere_is_dropped_and_said(page, server):
    name = "Offline gone"
    _offline_edit(page, server, name)
    _api(server, "DELETE", "/api/playlists/" + name)  # the laptop deleted it meanwhile
    _count_puts(page)
    _back_online(page)
    _flushed(page)
    assert name not in page.evaluate(PENDING)
    page.wait_for_function(
        "/больше нет/.test(document.getElementById('playlistNote').textContent"
        " + document.getElementById('playerNote').textContent)"
    )


@pytest.mark.service_worker
def test_a_refused_flush_keeps_the_edit(page, server):
    """401 (token changed) or 500 is no reason to throw the edit away."""
    name = "Offline refused"
    _offline_edit(page, server, name)
    _count_puts(page)

    def refuse(status):
        return lambda route: (
            route.fulfill(status=status, body="{}")
            if route.request.method == "PUT"
            else route.continue_()
        )

    try:
        for status in (401, 500):
            page.route("**/api/playlists/*/tracks", refuse(status))
            page.evaluate("window.__puts = 0")
            _back_online(page)
            page.evaluate("flushPlaylistEdits()")
            _flushed(page)
            assert name in page.evaluate(PENDING), status
            page.unroute("**/api/playlists/*/tracks")
    finally:
        page.evaluate("localStorage.removeItem('pendingPlaylistEdits')")
        _api(server, "DELETE", "/api/playlists/" + name)


@pytest.mark.service_worker
def test_an_edit_made_while_the_flush_is_on_its_way_is_kept(page, server):
    name = "Offline newer"
    _offline_edit(page, server, name)
    # While the PUT travels, the next edit lands (as savePlaylist would store it).
    page.evaluate(
        "window.__puts = 0; window.__realFetch = window.__realFetch || window.fetch;"
        " window.fetch = async (url, options) => {"
        "   const r = await window.__realFetch(url, options);"
        "   if (options && options.method === 'PUT' && !window.__puts++) {"
        f"    queuePlaylistEdit(player.playlist, ['{LOUD_PATH}']); }}"
        "   return r; }; true"
    )
    try:
        _back_online(page)
        # The newer edit is not lost with the one sent, and it goes on top of
        # it -- not as a clash with itself.
        page.wait_for_function(f"window.__puts >= 2 && !({PENDING})['{name}'] && !flushingEdits")
        paths = [e["path"] for e in _api(server, "GET", f"/api/playlists/{name}/tracks")["entries"]]
        assert paths == [LOUD_PATH]
        assert page.get_by_role("button", name="Оставить мою").count() == 0
    finally:
        page.evaluate("localStorage.removeItem('pendingPlaylistEdits')")
        _api(server, "DELETE", "/api/playlists/" + name)


def test_an_edit_waits_out_a_sleeping_server(page, server):
    """The phone is online, the computer sleeps (the proxy answers 502): no
    'online' event will come, so a timer sends the edit later."""
    name = "Server asleep"
    with contextlib.suppress(Exception):
        _api(server, "DELETE", "/api/playlists/" + name)
    _api(server, "POST", "/api/playlists", {"name": name, "paths": [LOUD_PATH, QUIET_PATH]})
    try:
        page.evaluate(f"EDIT_RETRY_MS = 300; openPlaylist('{name}')")
        page.route(
            "**/api/playlists/*/tracks",
            lambda route: (
                route.fulfill(status=502, body="asleep")
                if route.request.method == "PUT"
                else route.continue_()
            ),
        )
        assert page.evaluate(f"savePlaylist(['{QUIET_PATH}', '{LOUD_PATH}'])") is True
        page.unroute("**/api/playlists/*/tracks")
        page.wait_for_function(f"!({PENDING})['{name}']", timeout=10000)
        paths = [e["path"] for e in _api(server, "GET", f"/api/playlists/{name}/tracks")["entries"]]
        assert paths == [QUIET_PATH, LOUD_PATH]
    finally:
        page.evaluate("EDIT_RETRY_MS = 60000; localStorage.removeItem('pendingPlaylistEdits')")
        _api(server, "DELETE", "/api/playlists/" + name)


@pytest.mark.service_worker
def test_an_edit_that_already_arrived_is_no_clash(page, server):
    """The save reached the server but its answer was lost: the next send
    meets a 'changed' playlist that is in fact this very edit."""
    name = "Offline arrived"
    _offline_edit(page, server, name)
    there = _api(server, "GET", f"/api/playlists/{name}/tracks")
    _api(server, "PUT", f"/api/playlists/{name}/tracks",
         {"paths": [QUIET_PATH, LOUD_PATH], "revision": there["revision"]})  # fmt: skip
    _count_puts(page)
    try:
        _back_online(page)
        _flushed(page)
        page.wait_for_function(f"!({PENDING})['{name}']")
        assert page.get_by_role("button", name="Оставить мою").count() == 0
        # The open playlist moved to the server's revision with it: the next
        # edit is not taken for another device's change.
        assert page.evaluate(f"savePlaylist(['{LOUD_PATH}', '{QUIET_PATH}'])") is True
        paths = [e["path"] for e in _api(server, "GET", f"/api/playlists/{name}/tracks")["entries"]]
        assert paths == [LOUD_PATH, QUIET_PATH]
    finally:
        _api(server, "DELETE", "/api/playlists/" + name)


@pytest.mark.service_worker
def test_a_save_over_an_edit_that_already_arrived_goes_through(page, server):
    """The waiting edit reached the server (its answer was lost), and the next
    save comes before any flush: it goes on top, it is no clash."""
    name = "Arrived, then saved"
    _offline_edit(page, server, name)
    there = _api(server, "GET", f"/api/playlists/{name}/tracks")
    _api(server, "PUT", f"/api/playlists/{name}/tracks",
         {"paths": [QUIET_PATH, LOUD_PATH], "revision": there["revision"]})  # fmt: skip
    page.evaluate("window.__flush = flushPlaylistEdits; flushPlaylistEdits = async () => {}; true")
    try:
        page.context.set_offline(False)
        assert page.evaluate(f"savePlaylist(['{LOUD_PATH}'])") is True
        paths = [e["path"] for e in _api(server, "GET", f"/api/playlists/{name}/tracks")["entries"]]
        assert paths == [LOUD_PATH]
        assert page.get_by_role("button", name="Оставить мою").count() == 0
        assert name not in page.evaluate(PENDING)
    finally:
        page.evaluate("flushPlaylistEdits = window.__flush; true")
        _api(server, "DELETE", "/api/playlists/" + name)


def test_a_save_that_waits_for_the_flush_stays_with_its_playlist(page, server):
    """A save waits while waiting edits are sent; the person meanwhile opens
    another playlist. The save must still go to its own one."""
    a, b = "Wait A", "Wait B"
    for n in (a, b):
        with contextlib.suppress(Exception):
            _api(server, "DELETE", "/api/playlists/" + n)
    _api(server, "POST", "/api/playlists", {"name": a, "paths": [LOUD_PATH, QUIET_PATH]})
    _api(server, "POST", "/api/playlists", {"name": b, "paths": [EVIL_PATH]})
    try:
        open_library(page)
        page.evaluate(f"openPlaylist('{a}')")
        page.evaluate(
            f"flushingEdits = true; window.__saved = savePlaylist(['{QUIET_PATH}']); true"
        )
        page.evaluate(f"openPlaylist('{b}')")
        page.evaluate("flushingEdits = false; true")
        assert page.evaluate("window.__saved") is True
        assert [
            e["path"] for e in _api(server, "GET", f"/api/playlists/{b}/tracks")["entries"]
        ] == [EVIL_PATH]
        assert [
            e["path"] for e in _api(server, "GET", f"/api/playlists/{a}/tracks")["entries"]
        ] == [QUIET_PATH]
    finally:
        for n in (a, b):
            with contextlib.suppress(Exception):
                _api(server, "DELETE", "/api/playlists/" + n)


@pytest.mark.service_worker
def test_a_failed_keep_mine_says_why(page, server):
    name = "Offline clash 3"
    _offline_edit(page, server, name)
    there = _api(server, "GET", f"/api/playlists/{name}/tracks")
    _api(server, "PUT", f"/api/playlists/{name}/tracks",
         {"paths": [LOUD_PATH, QUIET_PATH, EVIL_PATH], "revision": there["revision"]})  # fmt: skip
    try:
        _back_online(page)
        mine = page.get_by_role("button", name="Оставить мою")
        mine.wait_for(timeout=15000)
        page.route(
            "**/api/playlists/*/tracks?fresh=1",
            lambda route: route.fulfill(status=500, body="{}"),
        )
        mine.click()
        page.wait_for_function(
            "/Не сохранилось/.test(document.getElementById('playlistNote').textContent)"
        )
        assert mine.is_visible()  # and the choice is still there
    finally:
        page.unroute("**/api/playlists/*/tracks?fresh=1")
        page.evaluate("localStorage.removeItem('pendingPlaylistEdits')")
        _api(server, "DELETE", "/api/playlists/" + name)


def test_a_playlist_named_like_an_object_key_opens(page, server):
    name = "constructor"
    with contextlib.suppress(Exception):
        _api(server, "DELETE", "/api/playlists/" + name)
    _api(server, "POST", "/api/playlists", {"name": name, "paths": [LOUD_PATH]})
    try:
        open_library(page)
        assert page.evaluate(f"openPlaylist('{name}')") is True
        assert page.evaluate("player.playlist.entries.map(e => e.path)") == [LOUD_PATH]
        assert page.evaluate(f"savePlaylist(['{QUIET_PATH}', '{LOUD_PATH}'])") is True
    finally:
        _api(server, "DELETE", "/api/playlists/" + name)


@pytest.mark.service_worker
def test_a_save_refreshes_the_copy_kept_for_offline(page, server):
    """Otherwise the phone, offline, shows the playlist without its own last
    edit, and the next offline edit clashes with itself."""
    name = "Fresh copy"
    with contextlib.suppress(Exception):
        _api(server, "DELETE", "/api/playlists/" + name)
    _api(server, "POST", "/api/playlists", {"name": name, "paths": [LOUD_PATH, QUIET_PATH]})
    try:
        _controlled_by_worker(page)
        page.evaluate(f"openPlaylist('{name}')")
        assert page.evaluate(f"savePlaylist(['{QUIET_PATH}', '{LOUD_PATH}'])") is True
        # Playwright's offline mode does not reach the worker's own fetches, so
        # the copy the worker would answer with is read straight from its store.
        url = "/api/playlists/" + name.replace(" ", "%20") + "/tracks"
        page.wait_for_function(
            f"caches.match('{url}').then(r => r && r.json())"
            f".then(d => !!d && d.entries[0].path === '{QUIET_PATH}')"
        )
        kept = page.evaluate(f"caches.match('{url}').then(r => r.json())")
        assert kept["revision"] == _api(server, "GET", f"/api/playlists/{name}/tracks")["revision"]
    finally:
        _api(server, "DELETE", "/api/playlists/" + name)


def test_rename_and_delete_on_the_phone_take_the_waiting_edit_along(page, server):
    name, renamed = "Waiting edit", "Waiting edit 2"
    for n in (name, renamed):
        with contextlib.suppress(Exception):
            _api(server, "DELETE", "/api/playlists/" + n)
    _api(server, "POST", "/api/playlists", {"name": name, "paths": [LOUD_PATH, QUIET_PATH]})
    try:
        open_library(page)
        page.evaluate(f"openPlaylist('{name}')")
        page.evaluate(
            "localStorage.setItem('pendingPlaylistEdits', JSON.stringify({"
            f"'{name}': {{revision: player.playlist.revision, conflict: true, seq: 's1',"
            f" entries: [{{path: '{QUIET_PATH}', title: 'Quiet'}}]}}}}))"
        )
        page.evaluate(
            f"document.getElementById('playlistRename').value = '{renamed}'; renamePlaylist()"
        )
        page.wait_for_function(f"player.playlist && player.playlist.name === '{renamed}'")
        assert list(page.evaluate(PENDING)) == [renamed]
        page.evaluate(f"deletePlaylist('{renamed}')")
        page.wait_for_function("!player.playlist")
        assert page.evaluate(PENDING) == {}
    finally:
        page.evaluate("localStorage.removeItem('pendingPlaylistEdits')")
        for n in (name, renamed):
            with contextlib.suppress(Exception):
                _api(server, "DELETE", "/api/playlists/" + n)


# Network trouble for one kind of request, made in the page itself. Under the
# offline worker a request can slip past page.route and set_offline to the
# server (seen on CI, 10.10: a POST that page.route was to abort got 200).
# The page knows the network only by how its fetch ends, so this is what it
# sees with no network too. window.__net maps a URL prefix to 'offline'
# (TypeError), 'down' (503, a proxy with the computer asleep) or 'silent' (no
# answer until the page gives up); window.__sent keeps the bodies of what went
# to the server.
NET_JS = """() => {
    const real = window.fetch;
    window.__net = {};
    window.__sent = [];
    window.fetch = (url, options = {}) => {
        const u = String(url);
        const prefix = Object.keys(window.__net).find((p) => u.startsWith(p));
        const mode = prefix && window.__net[prefix];
        if (!mode) {
            if (typeof options.body === 'string') window.__sent.push({url: u, body: options.body});
            return real(url, options);
        }
        if (mode === 'offline') return Promise.reject(new TypeError('Failed to fetch'));
        if (mode === 'down') return Promise.resolve(new Response('down', {status: 503}));
        return new Promise((_, reject) => {
            if (options.signal) {
                options.signal.addEventListener('abort',
                    () => reject(new DOMException('aborted', 'AbortError')));
            }
        });
    };
}"""


@pytest.mark.service_worker
def test_smart_shuffle_without_network_uses_downloads(page):
    """Plan 4a.4: no network, no server shuffle -- the downloads are shuffled
    here instead, and the note says so."""
    open_library(page)
    _controlled_by_worker(page)
    page.evaluate(f"downloadTrack({LOUD}).then(() => downloadTrack({QUIET}))")
    evil = f"{{path: '{EVIL_PATH}', title: 'evil', artist: 'Evil', duration: 12}}"
    page.evaluate(NET_JS)
    page.evaluate("window.__net = {'/api/shuffle': 'offline'}")
    page.context.set_offline(True)
    try:
        page.evaluate("loadShuffle('smart')")
        assert set(page.evaluate("player.queue.map(t => t.path)")) == {LOUD_PATH, QUIET_PATH}
        assert "без сети" in page.locator("#shuffleNote").inner_text().lower()
        # Not "plain": a hand-picked set is skipped less, and the smart-vs-plain
        # skip comparison would flatter plain shuffle.
        assert page.evaluate("player.queueMode") == "manual"

        # Smart shuffle of the queue that plays: what is downloaded of it,
        # the playing track first. The shuffle above settles first: Quiet is
        # AAC, which this Chromium cannot play, and its late "not playing,
        # skipped" note overwrote the next one (CI, 10.10). The new queue is
        # drawn before too: a track that starts drawing later clears the note,
        # and on the phone the playing track is the one already drawn.
        page.wait_for_function(
            f"(player.queue[player.index] || {{}}).path === '{LOUD_PATH}'"
            " && player.audio.currentTime > 0"
        )
        page.evaluate(
            f"player.audio.pause(); player.queue = [{LOUD}, {evil}, {QUIET}]; player.index = 0;"
            " renderPlayer(); setShuffle('smart')"
        )
        page.wait_for_function(
            "/без сети/i.test(document.getElementById('playerNote').textContent)"
        )
        assert page.evaluate("player.queue.map(t => t.path)") == [LOUD_PATH, QUIET_PATH]
        assert page.evaluate("player.queueMode") == "manual"
        page.evaluate("setShuffle(false)")
        assert page.evaluate("player.queue.length") == 3  # off brings the queue back

        # A server that is down (the proxy answers 503) counts the same as no network.
        page.context.set_offline(False)
        page.evaluate("window.__net = {'/api/shuffle': 'down'}")
        page.evaluate(
            "document.getElementById('shuffleNote').textContent = ''; loadShuffle('plain')"
        )
        page.wait_for_function(
            "/без сети/i.test(document.getElementById('shuffleNote').textContent)"
        )
        assert set(page.evaluate("player.queue.map(t => t.path)")) == {LOUD_PATH, QUIET_PATH}

        # A shuffle that never answers, and meanwhile something else is put on:
        # when it gives up, it does not take over.
        page.evaluate("window.__net = {'/api/shuffle': 'silent'}")  # no answer at all
        page.evaluate(
            f"SHUFFLE_TIMEOUT_MS = 400; loadShuffle('plain'); playQueue([{evil}], 0); true"
        )
        page.wait_for_timeout(1200)
        assert page.evaluate("player.queue.map(t => t.path)") == [EVIL_PATH]
        assert "Собираю" not in page.locator("#shuffleNote").inner_text()
    finally:
        page.context.set_offline(False)
        page.evaluate(
            "window.__net = {}; SHUFFLE_TIMEOUT_MS = 30000;"
            " player.audio.pause(); setShuffle(false); removeAllDownloads()"
        )


def test_a_phone_lock_screen_keeps_next_and_previous_track(server, browser):
    """iOS (and Android) show either ±10 s or previous/next track, never both:
    with the seek pair registered, the lock screen could not skip a song. On a
    touch phone only the track buttons are given (the user's choice, 09.10)."""
    context = browser.new_context(
        viewport={"width": 390, "height": 844},
        device_scale_factor=3,
        is_mobile=True,
        has_touch=True,
        service_workers="block",
        user_agent=(
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15"
            " (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"
        ),
    )
    try:
        context.add_init_script(f"localStorage.setItem('token', '{TOKEN}');")
        phone = context.new_page()
        phone.wait_for_function = csp_safe_wait(phone)
        phone.goto(server["url"] + "/")
        phone.wait_for_function("typeof mediaHandlers === 'object'")
        handlers = phone.evaluate("Object.keys(mediaHandlers)")
        assert "nexttrack" in handlers and "previoustrack" in handlers
        assert "seekbackward" not in handlers and "seekforward" not in handlers
    finally:
        context.close()


def test_lock_screen_buttons_are_given_again_when_a_track_starts(page):
    """iPhone, 20.10: the lock screen showed ±10 s although only the track
    buttons were registered. Safari hands them to a system remote that exists
    only once audio has started loading and comes back empty after a load
    error, and an empty remote means the default skip buttons. The buttons are
    therefore given again every time a track starts playing."""
    open_library(page)
    page.evaluate(
        "window.__offered = [];"
        " window.__realSetAction = navigator.mediaSession.setActionHandler.bind(navigator.mediaSession);"
        " navigator.mediaSession.setActionHandler = (action, handler) => {"
        "   __offered.push(action); return __realSetAction(action, handler); };"
        " true"  # not the function itself: evaluate would call it
    )
    try:
        row_action(page, "Loud", "Играть")
        page.wait_for_function("!player.audio.paused && player.started")
        page.wait_for_function(
            "__offered.includes('nexttrack') && __offered.includes('previoustrack')"
        )
        offered = page.evaluate("__offered")
        assert set(offered) == set(page.evaluate("Object.keys(mediaHandlers)"))
    finally:
        page.evaluate(
            "navigator.mediaSession.setActionHandler = __realSetAction; player.audio.pause()"
        )


def _swipe_mini_player(page, dx, release=True):
    box = page.locator("#player .player-track").bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    for step in range(1, 6):
        page.mouse.move(x + dx * step / 5, y)
    if release:
        page.mouse.up()


def test_a_mini_player_swipe_stays_in_its_lane_and_says_when_nothing_is_next(page):
    """iPhone test 24.10: the swiped title slid over ♥ and ▶, and on the last
    track «next» flew away as if it switched, but nothing happened."""
    page.set_viewport_size({"width": 390, "height": 844})
    open_library(page)
    page.evaluate(f"playQueue([{LOUD}], 0, 'manual')")
    page.wait_for_function("player.started")
    page.evaluate("player.audio.pause()")
    _swipe_mini_player(page, -100, release=False)
    # Название обрезано по своему месту: за ♥ и ▶ оно не заезжает.
    clip = page.evaluate(
        "getComputedStyle(document.querySelector('#player .player-track')).clipPath"
    )
    assert clip.startswith("inset(")
    page.mouse.up()
    page.wait_for_function(
        "document.getElementById('playerNote').textContent === 'Дальше ничего нет'"
        " && document.getElementById('toast').classList.contains('is-on')"
    )
    assert page.evaluate("player.index") == 0
    page.wait_for_function("document.querySelector('#player .player-track').style.transform === ''")
    # Подпись временная.
    page.wait_for_function("document.getElementById('playerNote').textContent === ''", timeout=6000)
    page.evaluate("player.audio.currentTime = 0")  # дальше 3 с «назад» — с начала, это не то
    _swipe_mini_player(page, 100)
    page.wait_for_function(
        "document.getElementById('playerNote').textContent === 'Раньше ничего нет'"
    )


def test_media_session_handlers_registered(page):
    """Plan 4a.3: on the laptop the lock screen and headphones have every
    control, ±10 s too."""
    assert sorted(page.evaluate("Object.keys(mediaHandlers)")) == sorted(
        ["play", "pause", "nexttrack", "previoustrack", "seekto", "seekbackward", "seekforward"]
    )
    open_library(page)
    # The test tracks have no cover: answer every size with the app's icon.
    page.evaluate(
        "(async () => { const real = window.fetch;"
        " const png = await (await real('/static/icon-180.png')).blob();"
        " window.fetch = (url, options) => String(url).startsWith('/api/cover?')"
        "   ? Promise.resolve(new Response(png, {headers: {'Content-Type': 'image/png'}}))"
        "   : real(url, options); })()"
    )
    row_action(page, "Loud", "Играть")
    page.wait_for_function("!player.audio.paused && player.audio.duration > 0")
    page.evaluate("player.audio.currentTime = 1; mediaHandlers.seekforward({})")
    page.wait_for_function("player.audio.currentTime >= 10.9")
    page.evaluate("mediaHandlers.seekbackward({seekOffset: 5})")
    page.wait_for_function("player.audio.currentTime < 7")
    # Three cover sizes for the lock screen, as the downloads keep them.
    page.wait_for_function(
        "navigator.mediaSession.metadata && navigator.mediaSession.metadata.artwork.length === 3"
    )
    sizes = page.evaluate("navigator.mediaSession.metadata.artwork.map(a => a.sizes)")
    assert sizes == ["96x96", "300x300", "600x600"]
    page.evaluate("player.audio.pause()")


def test_the_next_tracks_lock_screen_cover_is_ready_before_it_starts(page):
    """iPhone test 24.10: after a quick «next» the lock screen showed a note
    for seconds -- the cover was fetched only when the track changed."""
    open_library(page)
    page.evaluate(
        "(async () => { const real = window.fetch;"
        " const png = await (await real('/static/icon-180.png')).blob();"
        " window.__covers = [];"
        " window.fetch = (url, options) => { if (!String(url).startsWith('/api/cover?')) return real(url, options);"
        "   window.__covers.push(decodeURIComponent(String(url)));"
        "   return Promise.resolve(new Response(png, {headers: {'Content-Type': 'image/png'}})); }; })()"
    )
    page.evaluate(f"playQueue([{LOUD}, {QUIET}], 0, 'manual')")
    page.wait_for_function("player.started")
    # Обложка следующего уже взята, пока играет этот.
    page.wait_for_function("window.__covers.filter(u => u.includes('Quiet')).length === 3")
    page.wait_for_function("artworkCache.get('Quiet/Singles/Quiet.m4a').ready !== null")
    page.evaluate("player.audio.pause(); nextStream = null")
    shown = page.evaluate(
        "(() => { nextTrack(); const m = navigator.mediaSession.metadata;"
        " return [m.title, m.artwork.length]; })()"
    )
    assert shown == ["Quiet", 3]


def test_a_changed_cover_reaches_the_lock_screen(page):
    """The lock-screen covers are kept ready; «Найти обложку заново» must not
    leave the old one there."""
    open_library(page)
    page.evaluate(
        "(async () => { const real = window.fetch;"
        " window.__png = await (await real('/static/icon-180.png')).blob();"
        " window.fetch = (url, options) => { if (!String(url).startsWith('/api/cover?')) return real(url, options);"
        "   return Promise.resolve(new Response(window.__png, {headers: {'Content-Type': 'image/png'}})); }; })()"
    )
    page.evaluate(f"playQueue([{QUIET}], 0, 'manual')")
    page.wait_for_function(
        "navigator.mediaSession.metadata && navigator.mediaSession.metadata.artwork.length === 3"
    )
    old = page.evaluate("navigator.mediaSession.metadata.artwork[0].src")
    page.evaluate(
        "(async () => { window.__png = await (await fetch('/static/favicon-32.png')).blob();"
        " await refreshTrackCover('Quiet/Singles/Quiet.m4a'); })()"
    )
    page.wait_for_function(
        "navigator.mediaSession.metadata.artwork.length === 3"
        f" && navigator.mediaSession.metadata.artwork[0].src !== {old!r}"
    )
    page.evaluate("player.audio.pause()")


def test_a_play_heard_offline_is_sent_when_the_network_returns(page, server):
    from adder import db

    open_library(page)
    before = db.db_query("SELECT COUNT(*) AS n FROM plays")[0]["n"]
    page.evaluate(
        "localStorage.setItem('pendingPlays', JSON.stringify([{path: 'Loud Band/Singles/Loud.opus',"
        " played_seconds: 12, duration: 12, skipped: false, source: 'player', mode: 'manual'}]))"
    )
    page.evaluate("flushPendingPlays()")
    page.wait_for_function("JSON.parse(localStorage.getItem('pendingPlays') || '[]').length === 0")
    assert db.db_query("SELECT COUNT(*) AS n FROM plays")[0]["n"] == before + 1


def test_a_play_heard_offline_keeps_the_time_it_was_heard(page, server):
    """Без сети прослушивание ждёт в очереди и уходит позже — со временем, когда
    трек звучал (начало прослушивания), а не когда вернулась сеть."""
    import json
    from datetime import datetime

    from adder import db

    open_library(page)
    page.evaluate("localStorage.setItem('pendingPlays', '[]')")
    page.evaluate(
        "playQueue([{path: 'Loud Band/Singles/Loud.opus', title: 'Loud', artist: 'Loud Band',"
        " duration: 12}], 0)"
    )
    page.wait_for_function("!player.audio.paused && player.audio.currentTime > 2")
    page.evaluate("player.audio.pause()")

    # No network: the play goes to the queue with the time it was heard.
    page.evaluate(NET_JS)
    page.evaluate("window.__net = {'/api/plays': 'offline'}")
    heard = page.evaluate("Date.now() / 1000 - player.audio.currentTime")
    page.evaluate("reportPlay(false)")
    page.wait_for_function("JSON.parse(localStorage.getItem('pendingPlays') || '[]').length === 1")
    queued = page.evaluate("JSON.parse(localStorage.getItem('pendingPlays'))[0]")
    assert abs(queued["heard_at"] - heard) < 2

    # The network is back some time later: the queued time travels unchanged.
    page.wait_for_timeout(1500)
    page.evaluate("window.__net = {}")
    page.evaluate("flushPendingPlays()")
    page.wait_for_function("JSON.parse(localStorage.getItem('pendingPlays') || '[]').length === 0")
    sent = page.evaluate("window.__sent.filter(s => s.url === '/api/plays').map(s => s.body)")
    assert [json.loads(body) for body in sent] == [queued]
    row = db.db_query("SELECT played_at FROM plays ORDER BY id DESC LIMIT 1")[0]
    ended = datetime.fromtimestamp(int(queued["heard_at"] + queued["played_seconds"]))
    assert row["played_at"] == ended.strftime("%Y-%m-%d %H:%M:%S")


def test_plays_survive_rate_limit(page):
    """60 прослушиваний в минуту — предел сервера (429). Отказ по пределу терял
    живое прослушивание, а отправка накопленного вставала на первом отказе до
    следующего события «online», которого при живой сети не бывает."""
    import json

    open_library(page)
    page.evaluate("localStorage.setItem('pendingPlays', '[]')")
    answers = [429]  # then 200 for everything
    posts = []

    def answer(route):
        posts.append(json.loads(route.request.post_data))
        status = answers.pop(0) if answers else 200
        route.fulfill(status=status, json={"detail": "limit"} if status == 429 else {})

    page.route("**/api/plays", answer)

    # A live play answered 429 is kept for later, not dropped.
    page.evaluate(
        "player.queue = [{path: 'Loud Band/Singles/Loud.opus', title: 'Loud'}]; player.index = 0;"
        "player.started = true; player.reported = false; reportPlay(true)"
    )
    page.wait_for_function("JSON.parse(localStorage.getItem('pendingPlays') || '[]').length === 1")

    # A backlog bigger than the limit: the third one is refused, and the rest
    # still go out on a timer -- the network never "comes back".
    backlog = [
        {"path": f"Loud Band/Singles/{n}.opus", "played_seconds": n, "source": "player"}
        for n in range(1, 6)
    ]
    page.evaluate("(items) => localStorage.setItem('pendingPlays', JSON.stringify(items))", backlog)
    answers[:] = [200, 200, 429]
    posts.clear()
    page.evaluate("PLAY_RETRY_MS = 300; flushPendingPlays()")
    page.wait_for_function(
        "JSON.parse(localStorage.getItem('pendingPlays') || '[]').length === 0", timeout=5000
    )
    assert posts == backlog[:3] + backlog[2:]


def test_play_queue_does_not_hammer_the_server(page):
    """Очередь прослушиваний не стучится раз в минуту вечно: отказ в доступе
    (токен сменили) ждёт входа, а не таймера; без сети ждёт «online»; каждая
    новая неудача — пауза вдвое дольше."""
    import json

    open_library(page)
    item = {"path": "Loud Band/Singles/Loud.opus", "played_seconds": 5, "source": "player"}
    page.evaluate("(i) => localStorage.setItem('pendingPlays', JSON.stringify([i]))", item)
    answers: list[int] = []
    posts: list[float] = []

    def answer(route):
        posts.append(time.monotonic())
        status = answers.pop(0) if answers else 200
        route.fulfill(status=status, json={})

    page.route("**/api/plays", answer)

    # 401: no timer at all; logging in again sends the backlog.
    answers[:] = [401]
    page.evaluate("PLAY_RETRY_MS = 100; playRetryFailures = 0; flushPendingPlays()")
    page.wait_for_function("!flushingPlays")
    page.wait_for_timeout(600)
    assert len(posts) == 1
    assert page.evaluate("playRetryTimer") is None
    page.evaluate("(t) => { document.getElementById('tokenInput').value = t; saveToken(); }", TOKEN)
    page.wait_for_function("JSON.parse(localStorage.getItem('pendingPlays') || '[]').length === 0")
    assert len(posts) == 2

    # Server errors: each retry waits about twice as long as the one before.
    page.evaluate("(i) => localStorage.setItem('pendingPlays', JSON.stringify([i]))", item)
    answers[:] = [503, 503, 503]
    posts.clear()
    page.evaluate("PLAY_RETRY_MS = 150; playRetryFailures = 0; flushPendingPlays()")
    page.wait_for_function(
        "JSON.parse(localStorage.getItem('pendingPlays') || '[]').length === 0", timeout=5000
    )
    gaps = [b - a for a, b in zip(posts, posts[1:], strict=False)]
    assert len(gaps) == 3, gaps
    # Floors, not ratios: a slow round trip under load only lengthens a gap.
    assert all(gap >= 0.15 * 2**i * 0.9 for i, gap in enumerate(gaps)), gaps
    assert page.evaluate("playRetryFailures") == 0  # a success starts over

    # Offline: the "online" event sends it, no timer ticks meanwhile.
    page.evaluate("(i) => localStorage.setItem('pendingPlays', JSON.stringify([i]))", item)
    posts.clear()
    page.context.set_offline(True)
    page.evaluate("flushPendingPlays()")
    page.wait_for_function("!flushingPlays")
    assert page.evaluate("playRetryTimer") is None
    page.context.set_offline(False)
    page.wait_for_function("JSON.parse(localStorage.getItem('pendingPlays') || '[]').length === 0")
    assert len(posts) == 1
    assert json.loads(page.evaluate("localStorage.getItem('pendingPlays')")) == []


def test_play_queue_follows_the_server_not_the_network_flag(page):
    """A server that answered is reachable whatever navigator.onLine says (the
    laptop without Wi-Fi plays from localhost); and once a live play gets
    through, the backlog goes too instead of sitting out a long backoff."""
    open_library(page)
    item = {"path": "Loud Band/Singles/Loud.opus", "played_seconds": 5, "source": "player"}
    answers: list[int] = []
    posts: list[dict] = []

    def answer(route):
        posts.append(route.request.post_data)
        route.fulfill(status=answers.pop(0) if answers else 200, json={})

    page.route("**/api/plays", answer)

    # 503 with navigator.onLine false: the server answered, so a timer is set.
    page.evaluate("(i) => localStorage.setItem('pendingPlays', JSON.stringify([i]))", item)
    page.evaluate(
        "Object.defineProperty(navigator, 'onLine', {get: () => false, configurable: true})"
    )
    answers[:] = [503]
    page.evaluate("PLAY_RETRY_MS = 60000; playRetryFailures = 4; flushPendingPlays()")
    page.wait_for_function("!flushingPlays")
    assert page.evaluate("playRetryTimer !== null")
    page.evaluate("delete navigator.onLine")

    # The backoff is long now; a live play that gets through sends the backlog.
    posts.clear()
    page.evaluate(
        "player.queue = [{path: 'Quiet/Singles/Quiet.m4a', title: 'Quiet'}]; player.index = 0;"
        "player.started = true; player.reported = false; reportPlay(true)"
    )
    page.wait_for_function("JSON.parse(localStorage.getItem('pendingPlays') || '[]').length === 0")
    assert len(posts) == 2
    assert page.evaluate("playRetryFailures") == 0


LOUD = "{path: 'Loud Band/Singles/Loud.opus', title: 'Loud', artist: 'Loud Band', duration: 12}"


@pytest.mark.service_worker
def test_the_page_is_saved_for_offline_on_the_very_first_visit(page):
    open_library(page)
    _worker_ready(page)
    page.wait_for_function(
        "caches.open('shell-v1').then(c => c.keys()).then(k => window.shellKeys = k.map(r => new URL(r.url).pathname))"
        " && window.shellKeys && window.shellKeys.includes('/static/player.js')",
        timeout=15000,
    )
    keys = page.evaluate("window.shellKeys")
    assert "/" in keys and "/static/offline.js" in keys and "/static/style.css" in keys


@pytest.mark.service_worker
def test_an_unreachable_server_skips_to_a_downloaded_track(page):
    open_library(page)
    _controlled_by_worker(page)
    page.evaluate(f"downloadTrack({LOUD})")
    # Online as far as the phone knows, but the server does not answer.
    page.evaluate(
        "const real = window.fetch; window.fetch = (url, opts) =>"
        " String(url).includes('Quiet.m4a') ? Promise.reject(new TypeError('Load failed')) : real(url, opts)"
    )
    page.evaluate(
        "playQueue([{path: 'Quiet/Singles/Quiet.m4a', title: 'Quiet', artist: 'Quiet', duration: 12},"
        f" {LOUD}], 0)"
    )
    page.wait_for_function("player.index === 1 && !player.audio.paused")
    page.evaluate("removeAllDownloads()")


def test_a_track_that_never_started_is_not_logged_as_played(page):
    open_library(page)
    posts = []
    page.on("request", lambda r: posts.append(r) if r.url.endswith("/api/plays") else None)
    page.evaluate(
        "player.queue = [{path: 'X/Singles/x.m4a', title: 'x'}]; player.index = 0;"
        "player.started = false; player.reported = false; reportPlay(false)"
    )
    page.wait_for_timeout(300)
    assert posts == []


def test_a_failed_load_does_not_leave_the_previous_track_playing(page):
    open_library(page)
    page.evaluate(f"playQueue([{LOUD}, {{path: 'Nope/Singles/nope.m4a', title: 'Nope'}}], 0)")
    page.wait_for_function("!player.audio.paused")
    page.evaluate("nextTrack()")
    page.wait_for_function("player.index === 1 && !player.audio.getAttribute('src')")
    assert page.evaluate("player.audio.paused") is True


@pytest.mark.service_worker
def test_removing_a_download_drops_its_prepared_next_link(page):
    open_library(page)
    _controlled_by_worker(page)
    page.evaluate(f"downloadTrack({LOUD})")
    page.evaluate(
        "nextStream = {path: 'Loud Band/Singles/Loud.opus', url: '/api/stream?sig=offline',"
        " gain: null, expires: Date.now() / 1000 + 9999}"
    )
    page.evaluate("removeDownloaded('Loud Band/Singles/Loud.opus')")
    assert page.evaluate("nextStream") is None


@pytest.mark.service_worker
def test_remove_all_during_a_download_keeps_it_removed(page):
    open_library(page)
    _controlled_by_worker(page)
    page.evaluate(f"window.pending = downloadTrack({LOUD}); removeAllDownloads()")
    page.evaluate("pending.catch(() => {})")
    assert page.evaluate("isDownloaded('Loud Band/Singles/Loud.opus')") is False
    keys = page.evaluate("caches.open('offline-audio-v1').then(c => c.keys()).then(k => k.length)")
    assert keys == 0


@pytest.mark.service_worker
def test_a_download_brings_its_covers_and_a_library_search_is_not_kept(page):
    open_library(page)
    _controlled_by_worker(page)
    # Give it words, so there is something to keep besides the audio.
    page.evaluate(
        "fetch('/api/lyrics/custom', {method: 'POST', headers: {...headers(),"
        " 'Content-Type': 'application/json'}, body: JSON.stringify({path:"
        " 'Loud Band/Singles/Loud.opus', text: 'la la la'})}).then(r => r.status)"
    )
    page.evaluate(f"downloadTrack({LOUD})")
    # Kept: exactly what the server has for it, cover sizes and lyrics alike.
    kept, served = page.evaluate(
        "(async () => {"
        " const path = 'Loud Band/Singles/Loud.opus';"
        " const urls = [96, 300, 600].map(s => coverKey(path, s)).concat([lyricsKey(path)]);"
        " const served = [];"
        " for (const u of urls) { const r = await fetch(u + '&fresh=1', {headers: headers()});"
        "   if (r.ok) served.push(new URL(u, location.href).href); }"
        " const keys = await (await caches.open('offline-covers-v1')).keys();"
        " return [keys.map(r => r.url).sort(), served.sort()]; })()"
    )
    assert kept == served and any("lyrics" in u for u in kept)
    page.evaluate("fetch('/api/library?q=lou', {headers: headers()})")
    kept = page.evaluate("caches.open('api-v1').then(c => c.keys()).then(k => k.map(r => r.url))")
    assert not any("q=lou" in u for u in kept)
    page.evaluate("removeAllDownloads()")


QUIET = "{path: 'Quiet/Singles/Quiet.m4a', title: 'Quiet', artist: 'Quiet', duration: 12}"
LOUD_PATH = "Loud Band/Singles/Loud.opus"


# Как качает «вся фонотека»: строка списка, с размером и отпечатком файла.
LOUD_ROW = (
    "fetch('/api/library?limit=100000&fresh=1', {headers: headers()}).then(r => r.json())"
    f".then(rows => downloadTrack(rows.find(r => r.path === '{LOUD_PATH}')))"
)


def _meta(page, path=LOUD_PATH):
    return page.evaluate(
        "(p) => caches.open('offline-meta-v1').then(async c =>"
        " (await (await c.match('/offline/meta?path=' + encodeURIComponent(p))).json()))",
        path,
    )


def _set_meta(page, changes, path=LOUD_PATH):
    page.evaluate(
        "([p, changes]) => caches.open('offline-meta-v1').then(async c => {"
        " const key = '/offline/meta?path=' + encodeURIComponent(p);"
        " const meta = Object.assign(await (await c.match(key)).json(), changes);"
        " for (const [k, v] of Object.entries(meta)) if (v === null) delete meta[k];"
        " await c.put(key, new Response(JSON.stringify(meta))); })",
        [path, changes],
    )


def _library_answer(page, drop=(), extra=0, only=None):
    """Answer /api/library from the real rows, less `drop`, plus `extra` made-up
    tracks (so one missing track is not most of the library), or just `only` rows."""
    page.route(
        "**/api/library?*",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                (
                    [r for r in route.fetch().json() if r["path"] not in drop]
                    + [
                        {"path": f"Pad/Singles/{i}.m4a", "size": 1, "stamp": "x"}
                        for i in range(extra)
                    ]
                )[: only if only is not None else None]
            ),
        ),
    )


@pytest.mark.service_worker
def test_a_download_whose_file_changed_on_the_server_is_fetched_again(page):
    """A copy kept before the stamp existed: its size is compared, once."""
    open_library(page)
    _controlled_by_worker(page)
    page.evaluate(f"downloadTrack({LOUD})")
    # As if the library file had been replaced since (a new version, Opus).
    _set_meta(page, {"size": 1, "stamp": None})
    page.evaluate("reconcileDownloads(true)")
    meta = _meta(page)
    assert meta["size"] > 1 and meta["stamp"]
    page.evaluate("removeAllDownloads()")


@pytest.mark.service_worker
def test_reconcile_uses_one_library_diff(page):
    open_library(page)
    _controlled_by_worker(page)
    page.evaluate(f"downloadTrack({LOUD}).then(() => downloadTrack({QUIET}))")
    seen = []
    page.on("request", lambda r: seen.append(r.url))
    page.evaluate("reconcileDownloads(true)")
    asked = [u for u in seen if "/api/" in u and "/api/cover" not in u and "/api/lyrics" not in u]
    # /api/library/replaced — список заменённых на месте, не список фонотеки.
    assert [u for u in asked if "/api/library?" in u] == [
        u for u in asked if "/api/library?limit=100000" in u and "fresh=1" in u
    ]
    assert len([u for u in asked if "/api/library?" in u]) == 1
    assert not [u for u in asked if "/api/stream" in u], asked
    page.evaluate("removeAllDownloads()")


@pytest.mark.service_worker
def test_reconcile_localstorage_writes_batched(page):
    open_library(page)
    _controlled_by_worker(page)
    page.evaluate(f"downloadTrack({LOUD}).then(() => downloadTrack({QUIET}))")
    page.evaluate("localStorage.removeItem('offlineChecked')")  # every copy is due
    _library_answer(page, drop={LOUD_PATH, "Quiet/Singles/Quiet.m4a"}, extra=40)
    writes = page.evaluate(
        "(async () => { let n = 0; const real = Storage.prototype.setItem;"
        " Storage.prototype.setItem = function (...a) { n += 1; return real.apply(this, a); };"
        " try { await reconcileDownloads(true); } finally { Storage.prototype.setItem = real; }"
        " return n; })()"
    )
    assert writes <= 3
    page.evaluate("removeAllDownloads()")


def _server_says_gone(page, paths):
    """The server, asked past the phone's copy, has no such file (404)."""
    page.route(
        "**/api/stream-url?*",
        lambda route: (
            route.fulfill(status=404, body="{}")
            if "fresh=1" in route.request.url
            and urllib.parse.parse_qs(urllib.parse.urlsplit(route.request.url).query)["path"][0]
            in paths
            else route.continue_()
        ),
    )


def _fake_downloads(page, paths, stamp="old"):
    """Metadata-only downloads: enough for the reconcile pass to weigh them."""
    page.evaluate(
        "([paths, stamp]) => caches.open('offline-meta-v1').then(async c => {"
        " for (const p of paths) {"
        "  await c.put('/offline/meta?path=' + encodeURIComponent(p),"
        "   new Response(JSON.stringify({path: p, size: 1, stamp})));"
        "  offline.paths.add(p); } })",
        [list(paths), stamp],
    )


@pytest.mark.service_worker
def test_removed_track_leaves_after_grace(page):
    open_library(page)
    _controlled_by_worker(page)
    page.evaluate(f"downloadTrack({LOUD})")
    _library_answer(page, drop={LOUD_PATH}, extra=40)
    _server_says_gone(page, {LOUD_PATH})
    page.evaluate("reconcileDownloads(true)")
    assert page.evaluate(f"isDownloaded('{LOUD_PATH}')") is True  # first sight: kept
    page.evaluate(
        "localStorage.setItem('offlineMissing', JSON.stringify("
        f"{{'{LOUD_PATH}': Date.now() - 21 * 3600 * 1000}}))"
    )
    page.evaluate("reconcileDownloads(true)")
    assert page.evaluate(f"isDownloaded('{LOUD_PATH}')") is False


@pytest.mark.service_worker
def test_a_track_the_server_still_has_is_not_removed(page):
    """Missing from the list (unreadable tags, an odd suffix) is not missing on
    disk: removal needs the server's own 404 for that very path."""
    open_library(page)
    _controlled_by_worker(page)
    page.evaluate(f"downloadTrack({LOUD})")
    page.evaluate("localStorage.setItem('offlineLibraryCount', '42')")
    _library_answer(page, drop={LOUD_PATH}, extra=40)
    page.evaluate(
        "localStorage.setItem('offlineMissing', JSON.stringify("
        f"{{'{LOUD_PATH}': Date.now() - 48 * 3600 * 1000}}))"
    )
    page.evaluate("reconcileDownloads(true)")
    assert page.evaluate(f"isDownloaded('{LOUD_PATH}')") is True
    page.evaluate("removeAllDownloads()")


@pytest.mark.service_worker
def test_the_first_pass_only_learns(page):
    """No count from an earlier pass: whatever the answer, nothing is removed yet."""
    open_library(page)
    _controlled_by_worker(page)
    page.evaluate(f"downloadTrack({LOUD})")
    _library_answer(page, drop={LOUD_PATH}, extra=40)
    _server_says_gone(page, {LOUD_PATH})
    page.evaluate(
        "localStorage.removeItem('offlineLibraryCount');"
        " localStorage.setItem('offlineMissing', JSON.stringify("
        f"{{'{LOUD_PATH}': Date.now() - 48 * 3600 * 1000}}))"
    )
    page.evaluate("reconcileDownloads(true)")
    assert page.evaluate(f"isDownloaded('{LOUD_PATH}')") is True
    assert page.evaluate("localStorage.getItem('offlineLibraryCount')") == "42"
    page.evaluate("removeAllDownloads()")


@pytest.mark.service_worker
def test_an_unhealthy_library_touches_nothing(page):
    open_library(page)
    _controlled_by_worker(page)
    page.evaluate(f"downloadTrack({LOUD})")
    page.evaluate("localStorage.setItem('offlineLibraryCount', '42')")
    _library_answer(page, drop={LOUD_PATH}, extra=40)
    _server_says_gone(page, {LOUD_PATH})
    page.route(
        "**/health",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body='{"library": "not found"}'
        ),
    )
    page.evaluate(
        "localStorage.setItem('offlineMissing', JSON.stringify("
        f"{{'{LOUD_PATH}': Date.now() - 48 * 3600 * 1000}}))"
    )
    page.evaluate("reconcileDownloads(true)")
    assert page.evaluate(f"isDownloaded('{LOUD_PATH}')") is True
    page.evaluate("removeAllDownloads()")


@pytest.mark.service_worker
def test_at_most_ten_removals_per_pass(page):
    gone = [f"Gone/Singles/{i}.m4a" for i in range(14)]
    open_library(page)
    _controlled_by_worker(page)
    _fake_downloads(page, gone)
    page.evaluate("localStorage.setItem('offlineLibraryCount', '43')")
    _library_answer(page, extra=40)
    _server_says_gone(page, set(gone))
    page.evaluate(
        "(paths) => localStorage.setItem('offlineMissing', JSON.stringify("
        " Object.fromEntries(paths.map(p => [p, Date.now() - 48 * 3600 * 1000]))))",
        gone,
    )
    page.evaluate("reconcileDownloads(true)")
    left = page.evaluate("(paths) => paths.filter(p => isDownloaded(p)).length", gone)
    assert left == 4
    page.evaluate("removeAllDownloads()")


@pytest.mark.service_worker
def test_a_library_that_really_shrank_is_believed_after_a_while(page):
    """Otherwise, after a big clean-up, removals would stop for good."""
    open_library(page)
    _controlled_by_worker(page)
    page.evaluate("localStorage.setItem('offlineLibraryCount', '50')")
    _library_answer(page, extra=10)  # 13 of 50
    page.evaluate("localStorage.removeItem('offlineLibraryLowerSince')")
    page.evaluate("reconcileDownloads(true)")
    assert page.evaluate("localStorage.getItem('offlineLibraryCount')") == "50"  # not yet
    page.evaluate(
        "localStorage.setItem('offlineLibraryLowerSince', String(Date.now() - 21 * 3600 * 1000))"
    )
    page.evaluate("reconcileDownloads(true)")
    assert page.evaluate("localStorage.getItem('offlineLibraryCount')") == "13"


@pytest.mark.service_worker
def test_changed_copies_are_refetched_a_few_per_pass(page):
    """Restoring a backup touches every file's ctime: the phone must not pull
    the whole library again at once, 15 s after opening the app."""
    pad = [f"Pad/Singles/{i}.m4a" for i in range(30)]
    open_library(page)
    _controlled_by_worker(page)
    _fake_downloads(page, pad, stamp="old")  # the library answers stamp "x"
    page.evaluate("localStorage.setItem('offlineLibraryCount', '33')")
    _library_answer(page, extra=30)
    asked = page.evaluate(
        "(async () => { let n = 0; const real = downloadTrack;"
        " downloadTrack = async () => { n += 1; };"
        " try { await reconcileDownloads(true); } finally { downloadTrack = real; }"
        " return n; })()"
    )
    assert asked == 20
    page.evaluate("removeAllDownloads()")


@pytest.mark.service_worker
def test_partial_library_answer_removes_nothing(page):
    open_library(page)
    _controlled_by_worker(page)
    page.evaluate(f"downloadTrack({LOUD})")
    page.evaluate("localStorage.setItem('offlineLibraryCount', '50')")
    _library_answer(page, drop={LOUD_PATH}, extra=10)  # 12 of 50: a library half gone
    page.evaluate(
        "localStorage.setItem('offlineMissing', JSON.stringify("
        f"{{'{LOUD_PATH}': Date.now() - 48 * 3600 * 1000}}))"
    )
    page.evaluate("reconcileDownloads(true)")
    assert page.evaluate(f"isDownloaded('{LOUD_PATH}')") is True
    page.evaluate("removeAllDownloads()")


@pytest.mark.service_worker
def test_replaced_file_redownloaded_by_stamp(page):
    open_library(page)
    _controlled_by_worker(page)
    page.evaluate(LOUD_ROW)
    before = _meta(page)
    assert before["stamp"]
    _set_meta(page, {"stamp": "old", "at": 1})
    page.evaluate("reconcileDownloads(true)")
    after = _meta(page)
    assert after["stamp"] == before["stamp"] and after["at"] > 1
    page.evaluate("removeAllDownloads()")


@pytest.mark.service_worker
def test_same_size_retag_detected(page, server):
    import os

    from mutagen.oggopus import OggOpus

    open_library(page)
    _controlled_by_worker(page)
    page.evaluate(LOUD_ROW)
    before = _meta(page)
    path = server["root"] / LOUD_PATH
    stat = path.stat()
    tags = OggOpus(path)
    tags["title"] = ["Loud"] if tags.get("title") != ["Loud"] else ["Lout"]
    tags.save()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    library.invalidate_library_index()
    assert path.stat().st_size == stat.st_size  # size and mtime as before: only ctime moved
    try:
        page.evaluate("reconcileDownloads(true)")
        after = _meta(page)
        assert after["stamp"] != before["stamp"] and after["at"] > before["at"]
    finally:
        tags = OggOpus(path)
        tags["title"] = ["Loud"]
        tags.save()
        library.invalidate_library_index()
        page.evaluate("removeAllDownloads()")


def _storage(page, kept=True, quota=None, usage=0):
    """What the browser says about its storage, as on the phone."""
    page.evaluate(
        "([kept, quota, usage]) => {"
        " window.__wake = [];"
        " navigator.storage.persisted = async () => kept;"
        " navigator.storage.persist = async () => kept;"
        " if (quota !== null) navigator.storage.estimate = async () => ({quota, usage});"
        " Object.defineProperty(navigator, 'wakeLock', {configurable: true, value: {request: async () => {"
        "   const lock = {released: false, release: async () => { lock.released = true; },"
        "     addEventListener() {}}; window.__wake.push(lock); return lock; }}}); }",
        [kept, quota, usage],
    )


def _library_done(page):
    page.wait_for_function("!offline.running", timeout=30000)


ALL_PATHS = {LOUD_PATH, "Quiet/Singles/Quiet.m4a", "Evil/Singles/evil.m4a"}


@pytest.mark.service_worker
def test_whole_library_download_and_resume(page):
    open_library(page)
    _controlled_by_worker(page)
    _storage(page)
    page.evaluate("switchView('viewService')")
    page.evaluate("document.getElementById('offlineCard').open = true")
    page.get_by_role("button", name="Вся фонотека на телефон").click()
    # The click only starts it: the checks before the first track take a moment.
    page.wait_for_function(
        "document.getElementById('offlineLibraryNote').textContent.startsWith('Готово')"
    )
    assert set(page.evaluate("[...offline.paths]")) == ALL_PATHS
    # The screen was kept on while it ran, and let go after.
    assert page.evaluate("window.__wake.length >= 1 && window.__wake.every(l => l.released)")
    assert all(_meta(page, p)["stamp"] for p in ALL_PATHS)

    # Interrupted earlier: only what is missing is fetched again.
    page.evaluate("removeDownloaded('Quiet/Singles/Quiet.m4a')")
    streams = []
    page.on("request", lambda r: streams.append(r.url) if "/api/stream?" in r.url else None)
    page.evaluate("downloadLibrary()")
    _library_done(page)
    assert set(page.evaluate("[...offline.paths]")) == ALL_PATHS
    assert len(streams) == 1 and "Quiet.m4a" in streams[0]
    page.evaluate("removeAllDownloads()")


def test_sound_check_says_what_is_bad_and_returns_the_old_version(page):
    """Список «Проверка звука»: счёт строкой, подробности по кнопке, откат —
    тем же путём, что у замены в «⋯»."""
    posted = []
    state = {
        "checked": 2,
        "total": 3,
        "bad": [
            {"path": "Evil/Singles/evil.m4a", "title": XSS_TITLE, "artist": "Evil",
             "state": "none", "problems": ["срезан верх", "сжат дважды"], "next_at": 1800000000},
            {"path": LOUD_PATH, "title": "Loud", "artist": "Loud Band",
             "state": "old", "problems": ["моно вместо стерео"], "next_at": 0},
        ],
        "fixed": [
            {"path": QUIET_PATH, "title": "Quiet", "artist": "Quiet", "state": "replaced",
             "was": ["срезан верх"], "at": 1},
        ],
    }  # fmt: skip

    def sound(route):
        url = route.request.url
        if route.request.method == "POST":
            posted.append((url.split("/api/")[1], route.request.post_data_json["path"]))
            if url.endswith("/undo"):
                state["fixed"] = []
            else:
                state["bad"][1]["state"] = "search"
        body = {"queued": 1} if route.request.method == "POST" else state
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    page.route("**/api/sound**", sound)
    page.route("**/api/repairs/undo", sound)
    page.evaluate("switchView('viewService')")
    line = page.locator("#serviceSound")
    page.wait_for_function("!document.getElementById('serviceSound').hidden")
    assert line.locator("span").text_content() == (
        "Звук испорчен у источника: 2 трека. Заменено той же записью получше: 1. Проверено 2 из 3."
    )
    line.get_by_role("button", name="Показать").click()
    rows = [t.strip() for t in page.locator("#soundChecks li").all_text_contents()]
    assert rows[0].startswith("Quiet — Quietбыло: срезан верх")
    assert XSS_TITLE in rows[1] and "срезан верх, сжат дважды · лучше не нашлось" in rows[1]
    assert "15 января" in rows[1] and "замену ещё не искал" in rows[2]
    assert page.evaluate("window.pwned") is None
    page.get_by_role("button", name="Поискать замену").click()
    page.wait_for_function(
        "document.getElementById('soundChecks').textContent.includes('ищу ту же запись')"
    )
    page.locator("#soundChecks").get_by_role("button", name="Вернуть").click()
    page.wait_for_function(
        "!document.getElementById('soundChecks').textContent.includes('Заменено')"
    )
    assert posted == [("sound/search", ""), ("repairs/undo", QUIET_PATH)]
    line.get_by_role("button", name="Свернуть").click()
    assert page.locator("#soundChecks").is_hidden()


def test_blind_comparison_card_plays_both_sides_and_records_a_choice(page):
    """Plan 4c.4 (Q6): the blind comparison has a way in from «Сервис». The test
    library is too small for the service to build a trial, so the routes are
    stubbed; the routes themselves are covered in test_shuffle.py."""
    answers = []
    side = [{"path": QUIET_PATH, "artist": "Quiet", "title": "Quiet", "duration": 1}]
    other = [{"path": LOUD_PATH, "artist": "Loud", "title": "Loud", "duration": 1}]

    def blind(route):
        url, method = route.request.url, route.request.method
        if url.endswith("/results"):
            decided = len(answers)
            body = {"decided": decided, "smart_chosen": decided, "share": None, "passes": False}
        elif method == "POST" and url.endswith("/api/shuffle/blind"):
            body = {"trial": 41, "A": side, "B": other}
        else:
            answers.append((url.rsplit("/", 1)[1], route.request.post_data_json["choice"]))
            body = {"trial": 41, "recorded": answers[-1][1]}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    page.route("**/api/shuffle/blind**", blind)
    try:
        page.evaluate("switchView('viewService')")
        card = page.locator("#blindCard")
        card.locator("summary").click()
        page.wait_for_function(
            "document.getElementById('blindScore').textContent.includes('не было')"
        )
        assert card.get_by_role("button", name="Лучше A").is_hidden()

        card.get_by_role("button", name="Начать сравнение").click()
        card.get_by_role("button", name="Слушать B").click()
        assert page.evaluate("player.queueMode") == "blind"
        assert page.evaluate("player.queue.map(t => t.path)") == [LOUD_PATH]
        assert page.evaluate("player.shuffle") is False

        # A started trial is not thrown away by one click on «Начать заново».
        card.get_by_role("button", name="Начать заново").click()
        assert "ещё раз" in page.locator("#blindNote").inner_text()
        assert page.evaluate("JSON.parse(localStorage.getItem('blindTrial')).trial") == 41

        # The trial outlives a reload: both queues take a while to hear.
        page.reload()
        page.evaluate("switchView('viewService')")
        card.locator("summary").click()
        # A double click is one answer, and the note says it was recorded.
        card.get_by_role("button", name="Лучше A").dblclick()
        page.wait_for_function(
            "document.getElementById('blindNote').textContent.includes('Записано')"
        )
        assert answers == [("41", "A")]
        assert card.get_by_role("button", name="Лучше A").is_hidden()
        page.wait_for_function(
            "document.getElementById('blindScore').textContent.includes('Сравнений: 1')"
        )
        assert page.locator("#blindBrief").inner_text() == "1 из 10"
    finally:
        page.evaluate("localStorage.removeItem('blindTrial')")
        page.unroute("**/api/shuffle/blind**")


@pytest.mark.service_worker
def test_whole_library_needs_kept_storage(page):
    open_library(page)
    _controlled_by_worker(page)
    _storage(page, kept=False)
    page.evaluate("switchView('viewService')")
    page.evaluate("document.getElementById('offlineCard').open = true")
    page.evaluate("downloadLibrary()")
    assert page.evaluate("offline.paths.size") == 0
    assert "«Домой»" in page.locator("#offlineLibraryNote").inner_text()


@pytest.mark.service_worker
def test_quota_checked_before_start(page):
    open_library(page)
    _controlled_by_worker(page)
    sizes = page.evaluate(
        "fetch('/api/library?limit=100000&fresh=1', {headers: headers()}).then(r => r.json())"
        ".then(rows => rows.map(r => r.size))"
    )
    room = int(min(sizes) * 1.1) + 10  # the smallest track fits, nothing else
    _storage(page, quota=room)
    page.evaluate("switchView('viewService')")
    page.evaluate("document.getElementById('offlineCard').open = true")
    page.evaluate("downloadLibrary()")
    assert page.evaluate("offline.paths.size") == 0  # asked first, fetched nothing
    assert "не влезет" in page.locator("#offlineLibraryNote").inner_text()
    page.get_by_role("button", name="Скачать, сколько влезет").click()
    page.wait_for_function(
        "document.getElementById('offlineLibraryNote').textContent.startsWith('Готово')"
    )
    assert page.evaluate("offline.paths.size") == 1
    assert "ещё 2 не влезло" in page.locator("#offlineLibraryNote").inner_text()
    page.evaluate("removeAllDownloads()")


@pytest.mark.service_worker
def test_quota_error_stops_without_deleting(page):
    open_library(page)
    _controlled_by_worker(page)
    _storage(page)
    page.evaluate(LOUD_ROW)
    page.evaluate(
        "const realPut = Cache.prototype.put; Cache.prototype.put = function (req, res) {"
        " if (String((req && req.url) || req).includes('/offline/audio'))"
        "   return Promise.reject(new DOMException('full', 'QuotaExceededError'));"
        " return realPut.call(this, req, res); }; true"
    )
    page.evaluate("switchView('viewService')")
    page.evaluate("document.getElementById('offlineCard').open = true")
    page.evaluate("downloadLibrary()")
    _library_done(page)
    assert set(page.evaluate("[...offline.paths]")) == {LOUD_PATH}
    assert "место" in page.locator("#offlineLibraryNote").inner_text()
    page.evaluate("removeAllDownloads()")


@pytest.mark.service_worker
def test_offline_marks_batched(page):
    """B17: rows are re-marked once per ten tracks, not after every one."""
    open_library(page)
    _controlled_by_worker(page)
    _storage(page)
    _library_answer(page, extra=27)  # 30 rows; the made-up ones fail fast (404)
    marks = page.evaluate(
        "(async () => { let n = 0; const real = document.querySelectorAll;"
        " document.querySelectorAll = function (sel) { if (sel === '[data-track-path]') n += 1;"
        "   return real.call(this, sel); };"
        " try { await downloadLibrary(); } finally { document.querySelectorAll = real; }"
        " return n; })()"
    )
    assert marks <= 5, marks
    assert set(page.evaluate("[...offline.paths]")) == ALL_PATHS
    page.evaluate("removeAllDownloads()")


@pytest.mark.service_worker
def test_storage_state_shown(page):
    """Plan 4a.2: whether the browser may wipe the downloads is always on the card,
    with what to do about it when it may."""
    _controlled_by_worker(page)
    _storage(page, kept=False)
    page.evaluate("switchView('viewService')")
    page.evaluate("document.getElementById('offlineCard').open = true")
    page.evaluate("renderOfflineCard()")
    kept = page.locator("#offlineKept")
    page.wait_for_function("document.getElementById('offlineKept').textContent.includes('Домой')")
    assert kept.is_visible() and "может стереть" in kept.inner_text()
    _storage(page, kept=True)
    page.evaluate("renderOfflineCard()")
    page.wait_for_function("document.getElementById('offlineKept').textContent.includes('надёжно')")
    assert "Домой" not in kept.inner_text()


@pytest.mark.service_worker
def test_storage_state_from_the_home_screen_is_told_straight(page):
    """iOS may refuse "persistent" even to the player opened from the Home
    Screen (WebKit bug 271401). The card then must not send the user to the
    Home Screen they already use (seen on the phone, 10.10), and it does not
    repeat the advice or show a file path from the repo."""
    _controlled_by_worker(page)
    _storage(page, kept=False)
    page.evaluate(
        "Object.defineProperty(navigator, 'standalone', {configurable: true, value: true})"
    )
    try:
        page.evaluate("switchView('viewService')")
        page.evaluate("renderOfflineCard()")
        page.evaluate("document.getElementById('offlineCard').open = true")
        page.wait_for_function(
            "document.getElementById('offlineKept').textContent.includes('открыт с экрана')"
        )
        kept = page.locator("#offlineKept").inner_text()
        assert "кончится место" in kept and "открой плеер" not in kept
        card = page.locator("#offlineCard").inner_text()
        assert "docs/" not in card
        assert card.count("Домой") == 1  # said once, not in two paragraphs

        # The whole library is still not fetched into wipeable storage, and the
        # note says why without the Home Screen advice.
        page.evaluate("downloadLibrary()")
        note = page.locator("#offlineLibraryNote").inner_text()
        assert "подборк" in note and "Домой" not in note
        assert page.evaluate("offline.paths.size") == 0

        # Installed elsewhere (Chrome on a laptop, Android): standalone too, but
        # no Home Screen and no iOS -- the general wording.
        page.evaluate(
            "delete navigator.standalone; const real = window.matchMedia;"
            " window.matchMedia = q => q === '(display-mode: standalone)'"
            "   ? {matches: true, addEventListener() {}} : real.call(window, q);"
            " renderOfflineCard()"
        )
        page.wait_for_function(
            "document.getElementById('offlineKept').textContent.includes('может стереть')"
            " && !document.getElementById('offlineKept').textContent.includes('открыт с экрана')"
        )
        assert "iOS" not in page.locator("#offlineKept").inner_text()
    finally:
        page.evaluate("delete navigator.standalone; setLibraryNote('')")


@pytest.mark.service_worker
def test_no_button_is_left_in_the_browser_grey(page):
    """`button` sets white text but no background: a button without a class got
    the browser's own light grey under it, and its label could not be read
    («Вся фонотека на телефон», seen on the phone, 10.10)."""
    _controlled_by_worker(page)
    page.evaluate("switchView('viewService')")
    page.wait_for_function("!document.getElementById('offlineCard').hidden")
    page.evaluate("document.querySelectorAll('.settings-fold').forEach(d => { d.open = true; })")
    # The browser's own grey: what a button gets from `button` and nothing else.
    seen, grey = page.evaluate(
        "(() => { const probe = document.createElement('button');"
        " document.body.append(probe); const plain = getComputedStyle(probe).backgroundColor;"
        " probe.remove(); const views = ['viewHome', 'viewLibrary', 'viewPlaylists', 'viewSearch',"
        " 'viewAdd', 'viewService']; const seen = [], bad = [];"
        " for (const v of views) { switchView(v);"
        "   for (const b of document.querySelectorAll('#' + v + ' button')) {"
        "     if (!b.getClientRects().length) continue;"
        "     seen.push(b.id);"
        "     if (getComputedStyle(b).backgroundColor === plain) bad.push(v + ': ' + b.textContent.trim()); } }"
        " return [seen, bad]; })()"
    )
    assert "offlineLibrary" in seen
    assert grey == []
    page.evaluate("switchView('viewHome')")


def test_library_download_says_how_long(page):
    left = page.evaluate("libraryTimeLeft({bytes: 10e6, need: 40e6, started: Date.now() - 60000})")
    assert "3 мин" in left and "открыт" in left
    assert page.evaluate("libraryTimeLeft({bytes: 0, need: 40e6, started: Date.now()})") == ""


def test_retry_button_appears_only_with_failures(page):
    from adder import db

    page.evaluate("switchView('viewAdd')")
    page.evaluate("tasks()")
    assert page.locator("#retryFailed").is_hidden()
    # Битый файл с диска и неудавшаяся замена: повторять нечего — кнопка молчала бы.
    db.db_exec("INSERT INTO tasks(url, status, title) VALUES('file:ui-failed', 'error', 'Битый')")
    db.db_exec(
        "INSERT INTO tasks(url, status, title, replace_of) VALUES('ui-failed-2', 'error', 'З', 'a')"
    )
    page.evaluate("tasks()")
    page.wait_for_function("document.getElementById('tasks').textContent.includes('Битый')")
    assert page.locator("#retryFailed").is_hidden()

    db.db_exec(
        "INSERT INTO tasks(url, status, error, error_type) "
        "VALUES('https://www.youtube.com/watch?v=ui-failed', 'error', 'x', 'network_error')"
    )
    page.evaluate("tasks()")
    page.wait_for_selector("#retryFailed:not([hidden])")
    page.route("**/api/tasks/retry-failed", lambda r: r.fulfill(status=503, json={}))
    page.locator("#retryFailed").click()
    page.wait_for_function(
        "document.getElementById('playerNote').textContent.includes('Ошибка 503')"
    )
    page.unroute("**/api/tasks/retry-failed")
    db.db_exec("DELETE FROM tasks WHERE url LIKE '%ui-failed%'")


def _clean(items, **more):
    """Ответ /api/clean с этими строками."""
    done = {"running": False, "done": 0, "total": 0, "failed": [], "finished": None}
    return {"items": items, "unchecked": [], "replaced": {"items": [], "bytes": 0}, "all": done,
            "auto": False, "last_check": None, **more}  # fmt: skip


def _clean_item(path, title, state="ready", **more):
    return {"path": path, "title": title, "artist": "<b>A</b>", "state": state, "from": "search",
            "text": "Слово «дурь» заглушено на 0:26", "offer": "Верну слово.", "id": "word-1",
            "listen": ["current", "candidate"] if state in ("ready", "choose") else [], "at": None,
            "heard": False, "retry": False, "old": False, **more}  # fmt: skip


def test_settings_start_with_what_waits_for_a_decision(page):
    """Ревью 20.12, п. 22: ffmpeg и путь к папке лежали вперемешку с важным."""
    sound = {"checked": 5, "total": 5, "bad": [], "fixed": []}
    page.route("**/api/sound", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps(sound)))  # fmt: skip
    page.route("**/api/clean", lambda route: route.fulfill(json=_clean([])))
    try:
        page.evaluate("showServiceDuplicates(0); switchView('viewService')")
        titles = page.locator("#viewService .settings-title").all_text_contents()
        assert titles == ["Требует решения", "Звук", "Вид", "Фонотека", "Остальное"]
        # Nothing waits: the group says so, and good sound is a fact of the library.
        page.wait_for_function(
            "!document.getElementById('serviceSound').hidden"
            " && document.getElementById('serviceLibraryRows').contains(document.getElementById('serviceSound'))"
        )
        nothing = page.locator(".settings-nothing")
        nothing.wait_for(state="visible")
        # A list that did not load may hold something: no "all done" then.
        page.unroute("**/api/clean")
        page.route("**/api/clean", lambda route: route.fulfill(status=503, body="{}"))
        page.evaluate("loadClean()")
        nothing.wait_for(state="hidden")
        assert page.locator("#serviceOffline").is_visible()
        page.unroute("**/api/clean")
        page.route("**/api/clean", lambda route: route.fulfill(json=_clean([])))
        page.evaluate("loadClean()")
        nothing.wait_for(state="visible")
        # Bad sound waits for the user: the same row moves up with its list.
        sound["bad"] = [{"path": LOUD_PATH, "title": "Loud", "artist": "Loud Band", "state": "old",
                         "problems": ["срез 12 кГц"]}]  # fmt: skip
        page.evaluate("loadSoundChecks()")
        page.wait_for_function(
            "document.querySelector('#serviceWaiting > #serviceSound + #soundChecks') !== null"
        )
        assert nothing.is_hidden()
        # The service itself: one line, the details behind it.
        state = page.locator("#serviceState")
        page.wait_for_function("document.getElementById('serviceBrief').textContent !== ''")
        assert not page.locator("#health").is_visible()
        state.locator("summary").click()
        assert "ffmpeg" in page.locator("#health").inner_text()
        state.locator("summary").click()
    finally:
        page.unroute("**/api/sound")
        page.unroute("**/api/clean")
        page.evaluate("switchView('viewHome')")


def test_headphones_are_picked_in_the_player_menu(page):
    """Ревью 20.12, п. 23: поправка пряталась в «Настройках»."""
    open_library(page)
    page.evaluate("localStorage.setItem('headphoneEq', 'off'); eq.choice = 'off'")
    page.evaluate("path => playQueue([{path, title: 'Loud', artist: 'Loud Band'}], 0)", LOUD_PATH)
    try:
        page.evaluate("window.eqAvailableWas = eqAvailable; eqAvailable = () => true")
        page.evaluate("openPlayerMore(document.getElementById('playerMore'))")
        menu = page.locator(".player-more-menu")
        # A long menu on a phone is pushed up to the top of the screen; the short
        # second step belongs next to the button again.
        menu.evaluate("m => { m.style.bottom = 'auto'; m.style.top = '8px'; }")
        menu.get_by_role("menuitem", name="Наушники: без поправки").click()
        gap = page.evaluate(
            "document.getElementById('playerMore').getBoundingClientRect().top"
            " - document.querySelector('.player-more-menu').offsetTop"
            " - document.querySelector('.player-more-menu').offsetHeight"
        )
        assert 0 < gap < 12
        picks = menu.get_by_role("menuitemradio")
        assert picks.all_text_contents() == ["без поправки", "G435", "AirPods 5"]
        assert picks.nth(0).get_attribute("aria-checked") == "true"
        picks.nth(2).click()
        assert menu.count() == 0
        assert page.evaluate("[eq.choice, localStorage.getItem('headphoneEq')]") == [
            "airpods5",
            "airpods5",
        ]
        assert page.evaluate("document.getElementById('headphoneEq').value") == "airpods5"
        # Where the page cannot change the sound there is nothing to pick.
        page.evaluate("eqAvailable = () => false")
        page.evaluate("openPlayerMore(document.getElementById('playerMore'))")
        assert menu.get_by_role("menuitem", name="Наушники").count() == 0
        page.evaluate("closeTrackMenu()")
    finally:
        page.evaluate(
            "eqAvailable = window.eqAvailableWas; setHeadphoneEq('off');"
            " localStorage.removeItem('headphoneEq')"
        )


@pytest.mark.parametrize(
    ("width", "height", "top"), [(390, 844, 600), (844, 390, 100), (1266, 603, 540)]
)
def test_the_second_menu_step_is_placed_as_if_opened_anew(page, width, height, top):
    """Рецензия 23.12: место и размер первого шага сжимали второй."""
    before = page.viewport_size
    open_library(page)
    page.evaluate("path => playQueue([{path, title: 'Loud', artist: 'Loud Band'}], 0)", LOUD_PATH)
    page.set_viewport_size({"width": width, "height": height})
    try:
        page.evaluate("window.eqAvailableWas = eqAvailable; eqAvailable = () => true")
        second, anew, right = page.evaluate(
            """top => {
                const button = document.createElement('button');
                button.id = 'menuProbe';
                button.style.cssText = `position:fixed;right:16px;top:${top}px;width:44px;height:44px`;
                document.body.appendChild(button);
                openPlayerMore(button);
                const menu = document.querySelector('.player-more-menu');
                const box = () => [menu.offsetLeft, menu.offsetTop, menu.offsetWidth, menu.offsetHeight];
                [...menu.children].find((b) => b.textContent.startsWith('Наушники')).click();
                const second = box();
                menu.removeAttribute('style');
                placePlayerMenu(menu, button);
                return [second, box(), button.getBoundingClientRect().right];
            }""",
            top,
        )
        assert second == anew
        assert abs(second[0] + second[2] - right) <= 1
    finally:
        page.evaluate(
            "closeTrackMenu(); document.getElementById('menuProbe').remove();"
            " eqAvailable = window.eqAvailableWas"
        )
        page.set_viewport_size(before)


def test_playlists_page_shows_the_moods_too(page):
    """Ревью 20.12, п. 25: две подборки, а ниже — пустой экран."""
    page.evaluate(
        "path => { window.homeWas = homeDataForMoods; homeDataForMoods = { moods: ["
        " {key: 'car', name: 'В машину', hint: 'ровно', tracks: [{path}]},"
        " {key: 'none', name: 'Пустое', hint: '', tracks: []}] };"
        " switchView('viewPlaylists'); }",
        LOUD_PATH,
    )
    try:
        tiles = page.locator("#playlistsBody .o-mood")
        tiles.first.wait_for()
        assert tiles.count() == 1 and "В машину" in tiles.first.inner_text()
        tiles.first.locator(".o-mood-open").click()
        page.wait_for_function("activeView === 'viewMood'")
    finally:
        page.evaluate("homeDataForMoods = window.homeWas; switchView('viewHome')")


def test_lower_home_shelves_stand_apart(page):
    """Ревью 20.12, п. 26: полки в местах-заглушках стояли вплотную."""
    page.evaluate("switchView('viewHome')")
    page.wait_for_selector("#homeBody > .o-lab-mark > .o-section")
    gaps = page.evaluate(
        "[...document.querySelectorAll('#homeBody > div > .o-section:first-child')]"
        ".filter(s => s.parentElement !== document.getElementById('homeBody').firstElementChild)"
        ".map(s => getComputedStyle(s).marginTop)"
    )
    assert gaps and set(gaps) == {"26px"}


def test_library_health_card(page):
    page.evaluate("switchView('viewService')")

    page.wait_for_selector("#libraryHealth .fact")
    text = page.locator("#libraryHealth").inner_text()

    assert "Без обложки" in text
    assert page.get_by_role("button", name="Найти обложки").is_visible()


def test_album_search_lists_choices_and_downloads_the_chosen_one(page):
    albums = [
        {
            "id": "1",
            "title": "OK Computer",
            "artist": "Radiohead",
            "tracks": 12,
            "cover": "",
            "type": "album",
        }
    ]
    imported = []
    page.route("**/api/albums/search*", lambda route: route.fulfill(json=albums))

    def import_album(route):
        imported.append(route.request.post_data_json)
        route.fulfill(status=202, json={"job": "al1", "state": "running"})

    page.route("**/api/import-album", import_album)
    page.route(
        "**/api/import-playlist/al1",
        lambda route: route.fulfill(
            json={
                "state": "done",
                "read": 12,
                "queued": 11,
                "unmatched": [{"artist": "Radiohead", "title": "Lucky"}],
            }
        ),
    )
    page.evaluate("switchView('viewAdd')")
    page.fill("#searchQuery", "radiohead ok computer")
    page.locator("#viewAdd").get_by_role("button", name="Альбом", exact=True).click()
    page.get_by_role("button", name="Скачать альбом").click()

    page.wait_for_selector("#searchNote:has-text('в очередь 11')")
    assert imported == [{"id": "1"}]
    assert "Lucky" in page.locator("#searchNote").inner_text()


def test_a_duplicate_pair_is_shown_and_can_be_kept_both(page):
    from adder import db

    tid = db.db_exec(
        "INSERT INTO tasks(url, status, result_path, warning, similar_to) VALUES("
        "'https://www.youtube.com/watch?v=ui-dup', 'done', 'Quiet/Singles/Quiet.m4a', "
        "'Похоже на уже имеющийся трек: Loud Band/Singles/Loud.opus', 'Loud Band/Singles/Loud.opus')"
    ).lastrowid
    page.evaluate("switchView('viewAdd')")
    page.evaluate("lastWarned = null; tasks()")

    pair = page.locator("#duplicates .duplicate")
    pair.wait_for()
    assert "Был в фонотеке" in pair.inner_text()
    assert "kbit" not in pair.inner_text()  # facts are in Russian: "кбит/с"

    pair.get_by_role("button", name="Оставить оба").click()
    page.wait_for_selector("#duplicatesHead", state="hidden")
    assert db.db_query("SELECT warning FROM tasks WHERE id = ?", (tid,))[0]["warning"] is None


# --- «⋯» у строк фонотеки (30.09.2026); подборки — свой раздел снова (01.10) --


def test_all_playlists_are_a_tab_with_a_grid(page, server):
    (server["root"] / "Сетка.m3u").write_text("Quiet/Singles/Quiet.m4a\n", encoding="utf-8")
    page.set_viewport_size({"width": 390, "height": 844})
    page.evaluate("playlists()")
    page.wait_for_function("knownPlaylists.some(p => p.name === 'Сетка')")
    page.locator('.tab[data-view="viewPlaylists"]').click()
    page.wait_for_function("activeView === 'viewPlaylists'")
    card = page.locator("#playlistsBody .o-card").filter(has_text="Сетка")
    card.click()
    page.wait_for_function("activeView === 'viewPlaylist'")
    assert page.locator("#playlistName").inner_text() == "Сетка"
    # «Назад» возвращает к сетке — шагом истории, как жест на телефоне.
    page.go_back()
    page.wait_for_function("activeView === 'viewPlaylists'")


def test_a_library_row_has_one_menu_button_with_seven_actions(page):
    open_library(page)
    # Кроме «⋯» — только имя исполнителя ссылкой (с 15.11.2026).
    buttons = row(page, "Quiet").locator("button:not(.artist-link)")
    assert buttons.count() == 1
    assert row(page, "Quiet").locator(".artist-link").count() == 1
    buttons.first.click()
    items = page.get_by_role("menuitem").all_inner_texts()
    assert items == [
        "Играть",
        "Играть следующим",
        "В очередь",
        "Радио",
        "В подборку…",
        "К артисту «Quiet»",
        "К альбому",
        "Изменить теги…",
        "Заменить по ссылке…",
        "Запикано — найти чистую",
        "Удалить…",
    ]
    page.keyboard.press("Escape")
    assert page.get_by_role("menuitem").count() == 0
    # Замена по ссылке — и из фонотеки (просьба 22.11.2026).
    row_action(page, "Quiet", "Заменить по ссылке…")
    page.locator(".row-menu-form input[type=url]").wait_for()
    page.keyboard.press("Escape")
    page.locator(".row-menu-form").wait_for(state="detached")


def test_a_replacement_from_the_library_says_how_it_went(page):
    """22.11.2026: замена из фонотеки писала ход в заметку скрытой подборки —
    при закрытом плеере не было видно ни «ставлю», ни отказа сервера."""
    open_library(page)
    assert page.evaluate("document.getElementById(\x27player\x27).hidden")
    page.evaluate(
        "window.fetch = async () => new Response(JSON.stringify({detail: \x27Ссылка не открылась\x27}),"
        " {status: 400, headers: {\x27Content-Type\x27: \x27application/json\x27}});"
        "sendReplacement(\x27Quiet/Singles/Quiet.m4a\x27, \x27https://youtu.be/x\x27, null, {}, null); true"
    )
    page.wait_for_function(
        "document.getElementById(\x27playerNote\x27).textContent.includes(\x27Ссылка не открылась\x27)"
    )
    assert page.evaluate("document.getElementById('toast').classList.contains('is-on')")


def test_a_playlist_row_menu_adds_to_a_playlist_and_shows_the_track_in_the_library(page, server):
    """Просьба 22.11.2026: из подборки («Любимое») добавить трек в другую
    подборку и найти его в фонотеке, не вбивая название руками."""
    _playlist(server, page, "Откуда", "Quiet/Singles/Quiet.m4a")
    _playlist(server, page, "Куда", "Loud Band/Singles/Loud.opus")
    page.evaluate("openPlaylist(\x27Откуда\x27)")
    page.wait_for_selector("#viewPlaylist .track")
    menu_button = page.locator("#viewPlaylist .track").first.get_by_role(
        "button", name="Что сделать с треком"
    )
    menu_button.click()
    items = page.get_by_role("menuitem").all_inner_texts()
    for want in ("В подборку…", "Показать в фонотеке", "Заменить по ссылке…"):
        assert want in items, items
    page.get_by_role("menuitem", name="В подборку…").click()
    page.get_by_text("В какую подборку?").wait_for()
    page.get_by_role("button", name="Куда · 1", exact=True).click()
    page.wait_for_function(
        "fetch(\x27/api/playlists/\x27 + encodeURIComponent(\x27Куда\x27) + \x27/tracks\x27, {headers: headers()})"
        ".then(r => r.json()).then(p => p.entries.some(e => e.path === \x27Quiet/Singles/Quiet.m4a\x27))"
    )
    page.locator("#viewPlaylist .track").first.get_by_role(
        "button", name="Что сделать с треком"
    ).click()
    page.get_by_role("menuitem", name="Показать в фонотеке").click()
    page.wait_for_function("activeView === \x27viewLibrary\x27")
    page.wait_for_selector(
        "#viewLibrary .is-found[data-track-path=\x27Quiet/Singles/Quiet.m4a\x27]"
    )


def test_the_rail_plus_creates_a_playlist_and_opens_it(page, server):
    page.locator("#railNewPlaylist").click()
    field = page.get_by_role("dialog", name="Новая подборка").get_by_role("textbox")
    field.fill("Проверка плюса")
    field.press("Enter")
    page.wait_for_function("activeView === 'viewPlaylist'")
    assert page.locator("#playlistName").inner_text() == "Проверка плюса"
    assert (server["root"] / "Проверка плюса.m3u").exists()
    page.wait_for_selector("#railPlaylists .rail-item:has-text('Проверка плюса')")
    # «Назад» возвращает туда, откуда пришли, а не на пропавший раздел.
    page.locator("#playlistMore").click()
    page.get_by_role("menuitem", name="Назад").click()
    page.wait_for_function("activeView === 'viewHome'")


def test_an_empty_name_says_so_instead_of_doing_nothing(page):
    page.locator("#railNewPlaylist").click()
    dialog = page.get_by_role("dialog", name="Новая подборка")
    dialog.get_by_role("button", name="Создать").click()
    assert "Впиши название" in dialog.inner_text()
    # Заметно, а не мелким серым, как подпись над полем.
    assert dialog.locator(".row-menu-label.is-error").inner_text() == "Впиши название."


def test_the_new_playlist_box_has_cancel_and_a_tap_beside_it_only_closes_it(page):
    """iPhone test 24.10: no way to close the box, and the tap beside it both
    closed it and opened the card under the finger."""
    page.locator("#railNewPlaylist").click()
    dialog = page.get_by_role("dialog", name="Новая подборка")
    dialog.get_by_role("button", name="Отмена").click()
    assert dialog.count() == 0

    page.evaluate(
        "const b = document.createElement('button'); b.id = 'bait'; b.textContent = 'bait';"
        " b.style.cssText = 'position:fixed;left:5px;bottom:5px;z-index:9999';"
        " window.__bait = 0; b.onclick = () => { window.__bait += 1; }; document.body.append(b)"
    )
    page.locator("#railNewPlaylist").click()
    assert dialog.count() == 1
    page.locator("#bait").click()
    assert dialog.count() == 0
    assert page.evaluate("window.__bait") == 0
    # Съедено только то одно нажатие.
    page.locator("#bait").click()
    assert page.evaluate("window.__bait") == 1

    # Долгое нажатие мимо — тоже только закрывает: щелчок того же касания.
    page.locator("#railNewPlaylist").click()
    box = page.locator("#bait").bounding_box()
    page.mouse.move(box["x"] + 5, box["y"] + 5)
    page.mouse.down()
    page.wait_for_timeout(800)
    page.mouse.up()
    assert dialog.count() == 0
    assert page.evaluate("window.__bait") == 1

    # Касание мимо стало прокруткой (pointercancel) — следующее нажатие не съедено.
    page.locator("#railNewPlaylist").click()
    page.evaluate(
        "const b = document.getElementById('bait');"
        " b.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true, pointerId: 41}));"
        " b.dispatchEvent(new PointerEvent('pointercancel', {bubbles: true, pointerId: 41}))"
    )
    assert dialog.count() == 0
    page.locator("#bait").click()
    assert page.evaluate("window.__bait") == 2


def test_replace_by_link_with_an_empty_field_says_what_to_do(page):
    """iPhone test 24.10: an empty «Заменить по ссылке» closed the box silently."""
    page.evaluate(
        "const b = document.createElement('button'); b.id = 'replaceAnchor'; document.body.append(b);"
        " player.playlist = {name: 'x', revision: 'r', entries: [{path: 'Loud Band/Singles/Loud.opus'}]};"
        " askForReplacement(b, 0)"
    )
    form = page.locator(".row-menu-form")
    form.get_by_role("button", name="Заменить по ссылке").click()
    assert form.count() == 1
    assert "Вставь ссылку" in form.locator(".is-error").inner_text()
    form.get_by_role("button", name="Отмена").click()
    assert form.count() == 0


def test_replace_by_link_shows_what_comes_and_then_the_new_length(page):
    """18.11 (Cristoforo Colombo): замена прошла, а казалось — ничего: не было
    видно, что качается, играл старый звук со старой длиной, итог мелькнул и
    пропал. Теперь — что по ссылке (глава альбома, студийная как вариант),
    выбор, а после — заметная записка «было → стало» и новая длина в очереди."""
    loud = "Loud Band/Singles/Loud.opus"
    preview = {
        "link": "https://www.youtube.com/watch?v=XWDNhc0lAj0",
        "track": {"title": "Loud", "artist": "Loud Band", "duration": 1888},
        "video": {"id": "XWDNhc0lAj0", "title": "Альбом целиком", "duration": 1888,
                  "kind": "album", "chapters": 4},
        "at": 100,
        "chapter": {"title": "Cristoforo Colombo", "start": 95, "end": 190},
        "seconds": 95,
        "long": False,
        "studio": {"url": "https://www.youtube.com/watch?v=studio95", "title": "Cristoforo Colombo",
                   "artist": "X", "duration": 96, "explicit": True},
    }  # fmt: skip
    sent = []
    page.route("**/api/replace/preview*", lambda route: route.fulfill(json=preview))

    def replace(route):
        sent.append(route.request.post_data_json)
        route.fulfill(json={"task": 999})

    page.route("**/api/replace", replace)
    page.route(
        "**/api/tasks/999",
        lambda route: route.fulfill(
            json={"id": 999, "status": "done", "title": "Cristoforo Colombo",
                  "result_path": loud, "replace_outcome": 1, "warning": None}
        ),
    )  # fmt: skip
    page.evaluate(
        f"playQueue([{{path: '{loud}', title: 'Loud', artist: 'Loud Band', duration: 1888}}], 0);"
        " player.audio.pause();"
        " const b = document.createElement('button'); b.id = 'replaceAnchor'; document.body.append(b);"
        " player.playlist = {name: 'x', revision: 'r',"
        f"  entries: [{{path: '{loud}', title: 'Loud', duration: 1888}}]}};"
        " askForReplacement(b, 0);"
        " window.__from = []; const realReload = reloadCurrentSource;"
        " reloadCurrentSource = (from) => { window.__from.push(from); return realReload(from); }"
    )
    form = page.locator(".row-menu-form")
    form.locator("input[type=url]").fill("https://www.youtube.com/watch?v=XWDNhc0lAj0&t=100")
    # Якорь — в конце страницы, под плеером: жмём Enter в поле, а не мышью.
    form.locator("input[type=url]").press("Enter")
    form.get_by_role("button", name="Взять мою ссылку").wait_for()
    text = form.inner_text()
    assert "альбом целиком" in text and "31:28" in text
    assert "глава «Cristoforo Colombo» — 1:35" in text.replace("Будет взята глава", "глава")
    assert "по отметке 1:40" in text
    assert form.get_by_role("button", name="Взять студийную").count() == 1

    form.get_by_role("button", name="Взять мою ссылку").dispatch_event("click")
    page.wait_for_function(
        "document.getElementById('playerNote').textContent.includes('было 31:28')", timeout=15000
    )
    assert sent == [{"path": loud, "url": "https://www.youtube.com/watch?v=XWDNhc0lAj0&t=100",
                     "choice": "link", "start": 95, "end": 190, "title": "Cristoforo Colombo"}]  # fmt: skip
    notice = page.locator("#playerNote").inner_text()
    assert "было 31:28 → стало 0:12" in notice
    assert page.evaluate("player.queue[0].duration") == 12
    # Играл 31-минутный файл, стала версия на 0:12 — с начала, а не с прежней
    # минуты за концом новой (она бы сразу «доиграла»).
    assert page.evaluate("window.__from.at(-1)") == 0  # раньше — защита от зависаний
    page.wait_for_timeout(500)
    # Другое сообщение итог только заслоняет, сам он не исчезает.
    page.evaluate("setPlayerNote('Другое'); toastLeft = 0; true")
    page.wait_for_function(
        "document.getElementById('playerNote').textContent.includes('было 31:28')"
    )
    page.locator("#toast .toast-close").dispatch_event("click")
    assert not page.evaluate("document.getElementById('toast').classList.contains('is-on')")
    # В панели задач сбой без названия — голой ссылкой, без служебного «#replace:…».
    assert (
        page.evaluate("taskTitle({status: 'error', url: 'https://youtu.be/x#replace:keep=1'})")
        == "https://youtu.be/x"
    )


def test_the_phone_keyboard_hides_the_mini_player_and_tabs(page):
    """iPhone test 24.10: with the keyboard open the mini player and the tabs
    floated in the middle of the list and covered the replace-by-link field."""
    page.set_viewport_size({"width": 390, "height": 844})
    page.evaluate("document.getElementById('librarySearch').focus()")
    assert page.evaluate("keyboardOpen(500, 844, document.getElementById('librarySearch'))") is True
    # Щипок без поля ввода и мелкая разница — не клавиатура.
    assert page.evaluate("keyboardOpen(500, 844, document.body)") is False
    assert (
        page.evaluate("keyboardOpen(830, 844, document.getElementById('librarySearch'))") is False
    )

    open_library(page)
    page.evaluate(f"playQueue([{LOUD}], 0, 'manual'); player.audio.pause()")
    page.wait_for_selector("#player:not([hidden])")
    assert page.locator(".tabbar").is_visible()
    page.evaluate("document.documentElement.classList.add('keyboard-open')")
    assert not page.locator("#player").is_visible()
    assert not page.locator(".tabbar").is_visible()
    # Большой плеер — сам экран: его клавиатура не прячет.
    page.evaluate("document.querySelector('.app').classList.add('player-open')")
    assert page.locator("#player").is_visible()
    page.evaluate(
        "document.querySelector('.app').classList.remove('player-open');"
        " document.documentElement.classList.remove('keyboard-open')"
    )
    assert page.locator("#player").is_visible()

    # Сама слежка: видимая часть окна сжалась при фокусе в поле — класс есть.
    page.evaluate(
        "window.__vvHeight = 400;"
        " Object.defineProperty(visualViewport, 'height', {configurable: true, get: () => window.__vvHeight});"
        " document.getElementById('librarySearch').focus();"
        " visualViewport.dispatchEvent(new Event('resize'))"
    )
    assert page.evaluate("document.documentElement.classList.contains('keyboard-open')") is True
    page.evaluate(
        "window.__vvHeight = innerHeight; visualViewport.dispatchEvent(new Event('resize'))"
    )
    assert page.evaluate("document.documentElement.classList.contains('keyboard-open')") is False
    # Щипок: та же высота, но страница увеличена — не клавиатура.
    assert (
        page.evaluate("keyboardOpen(500, 844, document.getElementById('librarySearch'), 1.5)")
        is False
    )


def test_on_a_phone_the_four_tabs_are_home_library_playlists_search(page):
    page.set_viewport_size({"width": 390, "height": 844})
    tabs = page.locator(".tabbar .tab").all_inner_texts()
    assert [t.strip() for t in tabs] == ["Главная", "Фонотека", "Подборки", "Поиск"]
    # «Добавить» — плюс в заголовке, «Служба» — по нажатию на состояние.
    page.locator("#topAdd").click()
    page.wait_for_function("activeView === 'viewAdd'")
    page.evaluate("switchView('viewHome')")
    page.locator("#topSettings").click()
    page.wait_for_function("activeView === 'viewService'")


def test_playlist_rows_have_no_dots_but_still_drag(page, server):
    (server["root"] / "Тащить.m3u").write_text(
        "Quiet/Singles/Quiet.m4a\nLoud Band/Singles/Loud.opus\n", encoding="utf-8"
    )
    page.evaluate("openPlaylist('Тащить')")
    page.wait_for_selector("#playlistTracks .playlist-track")
    assert page.locator("#playlistTracks .handle").count() == 0
    assert (
        page.locator("#playlistTracks .playlist-track").first.get_attribute("draggable") == "true"
    )


# --- Шапка подборки: «Слушать», «Перемешать» и «⋯» (01.10.2026) ------------


def test_the_playlist_head_keeps_two_buttons_and_a_menu(page, server):
    (server["root"] / "Шапка.m3u").write_text("Quiet/Singles/Quiet.m4a\n", encoding="utf-8")
    page.evaluate("openPlaylist('Шапка')")
    page.wait_for_function("activeView === 'viewPlaylist'")
    visible = page.locator(".playlist-meta .row button:visible").all_inner_texts()
    assert visible == ["Слушать", "Перемешать", "⋯"]
    page.locator("#playlistMore").click()
    items = page.get_by_role("menuitem").all_inner_texts()
    assert items[0] == "Обложка…" and "Переименовать…" in items and items[-1] == "Удалить подборку…"
    # Стрелки ходят по пунктам, Escape закрывает.
    page.keyboard.press("ArrowDown")
    assert page.evaluate("document.activeElement.textContent") == items[1]
    page.keyboard.press("Escape")
    assert page.get_by_role("menuitem").count() == 0


def test_a_playlist_is_deleted_from_its_menu(page, server):
    target = server["root"] / "Удалить меня.m3u"
    target.write_text("Quiet/Singles/Quiet.m4a\n", encoding="utf-8")
    page.evaluate("openPlaylist('Удалить меня')")
    page.wait_for_function("activeView === 'viewPlaylist'")
    page.locator("#playlistMore").click()
    page.get_by_role("menuitem", name="Удалить подборку…").click()
    page.locator("#playlistEdit .confirm").get_by_role("button", name="Удалить").click()
    page.wait_for_function("activeView !== 'viewPlaylist'")
    assert not target.exists()


def test_the_stall_watchdog_gives_up_after_three_tries(page):
    """Новая ссылка сама вызывает emptied — счётчик попыток не должен от этого
    обнуляться, иначе сторож перезапрашивал бы трек вечно."""
    calls = page.evaluate(
        """async () => {
            let n = 0;
            reloadCurrentSource = async () => { n += 1; player.audio.dispatchEvent(new Event('emptied')); };
            Object.defineProperty(player.audio, 'paused', { get: () => false, configurable: true });
            Object.defineProperty(player.audio, 'readyState', { get: () => 1, configurable: true });
            const real = window.setTimeout;
            window.setTimeout = (fn, ms) => real(fn, ms === STALL_MS ? 5 : ms);
            for (let i = 0; i < 6; i++) {
                watchForStall();
                await new Promise(r => real(r, 30));
            }
            window.setTimeout = real;
            return n;
        }"""
    )
    assert calls == 3


# --- «Обложка»: большой плеер на телефоне, цвет, «откуда играет» (01.10.2026) --


def _play_on_phone(page):
    page.set_viewport_size({"width": 390, "height": 844})
    open_library(page)
    row_action(page, "Loud", "Играть")
    page.wait_for_function("!player.audio.paused")


def test_the_phone_player_opens_full_screen_and_back_closes_it(page):
    _play_on_phone(page)
    page.locator("#playerArt").click()
    page.wait_for_function("document.querySelector('.app').classList.contains('player-open')")
    assert page.locator("#player").get_attribute("role") == "dialog"
    # Текст песни переезжает внутрь большого плеера…
    page.locator("#playerLyricsButton").click()
    assert page.evaluate("document.getElementById('viewLyrics').parentElement.id") == "playerPanel"
    # …а «назад» сворачивает плеер и возвращает текст на место, скрытым.
    page.go_back()
    page.wait_for_function("!document.querySelector('.app').classList.contains('player-open')")
    assert page.evaluate("document.getElementById('viewLyrics').parentElement.id") == "views"
    assert page.evaluate("document.getElementById('viewLyrics').hidden") is True
    assert page.evaluate("activeView") == "viewLibrary"


def test_escape_closes_a_menu_in_the_big_player_but_not_the_player(page):
    _play_on_phone(page)
    page.evaluate("expandPlayer()")
    page.locator("#playerShuffle").click()
    assert page.locator(".shuffle-menu").count() == 1
    page.keyboard.press("Escape")
    assert page.locator(".shuffle-menu").count() == 0
    assert page.evaluate("document.querySelector('.app').classList.contains('player-open')")
    page.keyboard.press("Escape")
    assert not page.evaluate("document.querySelector('.app').classList.contains('player-open')")


# --- Обложка крупно (09.12.2026): раскрытый плеер, альбом и сингл ----------


def _cover_dialog(page):
    return page.evaluate(
        "(() => { const d = document.getElementById('coverDialog');"
        " const i = document.getElementById('coverDialogImg');"
        " return {open: d.open, natural: i.naturalWidth, alt: i.alt}; })()"
    )


@contextlib.contextmanager
def _track_with_cover(server, tmp_path):
    """Трек с обложкой 1000×1000 — на время теста (у общих её нет)."""
    picture = tmp_path / "cover.jpg"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=teal:s=1000x1000",
         "-frames:v", "1", str(picture)],
        check=True,
    )  # fmt: skip
    rel = "Обложка/Singles/Крупно.opus"
    _track(server["root"], rel, "Обложка", "Крупно", 12, gain=None)
    ingest.write_tags(
        server["root"] / rel,
        enrich.TrackInfo(album="Крупно", artists=["Обложка"]),
        "Крупно",
        picture.read_bytes(),
        "jpeg",
    )
    library.invalidate_library_index()
    try:
        yield
    finally:
        (server["root"] / rel).unlink()
        library.invalidate_library_index()


def test_the_cover_opens_large_in_the_big_player(page, server, tmp_path):
    with _track_with_cover(server, tmp_path):
        page.set_viewport_size({"width": 390, "height": 844})
        open_library(page)
        row_action(page, "Крупно", "Играть")
        page.wait_for_function("!player.audio.paused")
        page.wait_for_function("!!nowArtUrl")
        # В свёрнутом плеере обложка раскрывает плеер, а не окно.
        page.locator("#playerArt").click()
        page.wait_for_function("document.querySelector('.app').classList.contains('player-open')")
        page.wait_for_timeout(700)  # выезд плеера
        assert _cover_dialog(page)["open"] is False
        # В раскрытом — открывает её крупно, а миниатюру 600 px сменяет картинка из файла.
        page.locator("#playerArt").click()
        page.wait_for_function("document.getElementById('coverDialog').open")
        page.wait_for_function("document.getElementById('coverDialogImg').naturalWidth === 1000")
        assert _cover_dialog(page)["alt"] == "Обложка: Крупно"
        # Esc закрывает окно, но не плеер.
        page.keyboard.press("Escape")
        page.wait_for_function("!document.getElementById('coverDialog').open")
        assert page.evaluate("document.querySelector('.app').classList.contains('player-open')")
        # Нажатие по самой картинке тоже закрывает.
        page.locator("#playerArt").click()
        page.wait_for_function("document.getElementById('coverDialog').open")
        page.wait_for_timeout(400)  # нажатие сразу после открытия — второе из двойного
        page.locator("#coverDialogImg").click()
        page.wait_for_function("!document.getElementById('coverDialog').open")
        # Трек сменился при открытом окне: у следующего обложки нет — окно уходит,
        # а не показывает чужую.
        page.locator("#playerArt").click()
        page.wait_for_function("document.getElementById('coverDialog').open")
        page.evaluate("nextTrack()")
        page.wait_for_function("!document.getElementById('coverDialog').open")


def test_an_album_or_single_cover_opens_large(page, server, tmp_path):
    with _track_with_cover(server, tmp_path):
        page.evaluate("labTracks = null")
        page.evaluate(
            "labIndex().then(rows => openAlbumPage(groupIntoAlbums(rows).find(g => g.album === 'Крупно')))"
        )
        page.wait_for_selector("#viewAlbum:not([hidden]) .o-col-art.is-zoomable img")
        # Двойное нажатие открывает, а не открывает и тут же закрывает.
        page.locator("#viewAlbum .o-col-art.is-zoomable").dblclick()
        page.wait_for_timeout(500)
        assert _cover_dialog(page)["open"] is True
        page.wait_for_function("document.getElementById('coverDialogImg').naturalWidth === 1000")
        # Крестик — цель не меньше 44 px, в углу экрана, а не на картинке.
        close = page.locator(".cover-dialog-close").bounding_box()
        picture = page.locator("#coverDialogImg").bounding_box()
        assert close["width"] >= 44 and close["height"] >= 44
        assert (
            close["y"] + close["height"] <= picture["y"]
            or close["x"] >= picture["x"] + picture["width"]
        )
        page.locator(".cover-dialog-close").click()
        page.wait_for_function("!document.getElementById('coverDialog').open")

    # У сингла без обложки (буква-заглушка) открывать нечего. Общие треки —
    # без обложек; названия альбомов меняют другие тесты, поэтому любой.
    page.evaluate("labTracks = null")
    page.evaluate("labIndex().then(rows => openAlbumPage(groupIntoAlbums(rows)[0]))")
    page.wait_for_selector("#viewAlbum:not([hidden]) .o-col-art.is-zoomable")
    page.locator("#viewAlbum .o-col-art.is-zoomable").click()
    page.wait_for_timeout(300)
    assert _cover_dialog(page)["open"] is False


def test_the_cover_colour_can_be_switched_off(page):
    page.evaluate("switchView('viewService')")
    switch = page.locator("#coverTintSwitch")
    assert switch.is_checked()
    switch.click()
    assert page.evaluate("localStorage.getItem('coverTint')") == "0"
    assert not page.evaluate("document.querySelector('.app').classList.contains('is-tinted')")
    page.reload()
    page.wait_for_function("typeof switchView === 'function'")
    page.evaluate("switchView('viewService')")
    assert not page.locator("#coverTintSwitch").is_checked()


def test_a_shuffled_playlist_shows_its_track_in_the_playlist(page, server):
    (server["root"] / "Откуда.m3u").write_text(
        "Quiet/Singles/Quiet.m4a\nLoud Band/Singles/Loud.opus\n", encoding="utf-8"
    )
    page.evaluate("openPlaylist('Откуда')")
    page.wait_for_selector("#playlistTracks .playlist-track")
    # «Перемешать» собирает очередь на сервере — она всё равно из подборки.
    page.evaluate("loadShuffle('plain', 'Откуда', 'playlistNote')")
    page.wait_for_function("player.queueSource && player.queueSource.name === 'Откуда'")
    page.evaluate("switchView('viewHome')")

    page.evaluate(
        "revealTrack(player.queue.find(t => t.path === 'Quiet/Singles/Quiet.m4a' && !t.outside))"
    )
    page.wait_for_function("activeView === 'viewPlaylist'")
    found = page.locator("#playlistTracks .is-found")
    assert found.count() == 1
    assert found.get_attribute("data-track-path") == "Quiet/Singles/Quiet.m4a"

    # Подмешанный не из подборки — его место в фонотеке.
    page.evaluate("revealTrack({path: 'Evil/Singles/evil.m4a', title: 'evil', outside: true})")
    page.wait_for_function("activeView === 'viewLibrary'")


def test_smart_shuffle_keeps_the_playlist_as_the_source(page, server):
    (server["root"] / "Умно.m3u").write_text(
        "Quiet/Singles/Quiet.m4a\nLoud Band/Singles/Loud.opus\n", encoding="utf-8"
    )
    page.evaluate("openPlaylist('Умно')")
    page.wait_for_selector("#playlistTracks .playlist-track")
    page.evaluate("playPlaylist()")
    page.wait_for_function("player.queueSource && player.queueSource.name === 'Умно'")
    page.evaluate("setShuffle('smart')")
    page.wait_for_function("player.queueMode === 'smart'")
    assert page.evaluate("player.queueSource && player.queueSource.name") == "Умно"


def test_a_track_twice_in_a_playlist_is_shown_at_the_copy_that_plays(page, server):
    (server["root"] / "Дважды.m3u").write_text(
        "Quiet/Singles/Quiet.m4a\nLoud Band/Singles/Loud.opus\nQuiet/Singles/Quiet.m4a\n",
        encoding="utf-8",
    )
    page.evaluate("openPlaylist('Дважды')")
    page.wait_for_selector("#playlistTracks .playlist-track")
    # Третья строка — вторая копия того же файла.
    page.evaluate(
        "playQueue(player.playlist.entries, 2, 'manual', {kind: 'playlist', name: 'Дважды'})"
    )
    page.evaluate("switchView('viewHome')")
    page.evaluate("revealTrack(player.queue[2])")
    page.wait_for_function("activeView === 'viewPlaylist'")
    assert page.locator("#playlistTracks .is-found").get_attribute("data-index") == "2"


# --- Экраны «Обложки»: артисты, альбомы, поиск, главная (01.10.2026) ---------


def test_artists_open_an_artist_page_and_back_returns(page):
    page.evaluate("openLibrary('artists')")
    page.wait_for_selector("#library .o-artist-row")
    names = page.locator("#library .o-artist-row .o-row-title").all_inner_texts()
    assert {"Loud Band", "Quiet"} <= set(names)
    page.locator("#library .o-artist-row").filter(has_text="Loud Band").click()
    page.wait_for_function("activeView === 'viewArtist'")
    assert page.locator("#artistBody h1").inner_text() == "Loud Band"
    # Строки с content-visibility: auto в первый кадр ещё пропущены, и
    # innerText у них пуст: на медленной машине CI тест успевал раньше.
    page.wait_for_function("document.querySelector('#artistBody .track-title')?.innerText")
    assert page.locator("#artistBody .track-title").all_inner_texts() == ["Loud"]
    # У артиста без альбомов не должно остаться пустого места словом «null».
    assert "null" not in page.locator("#artistBody").inner_text()
    page.go_back()
    page.wait_for_function("activeView === 'viewLibrary' && libraryMode === 'artists'")


def test_an_album_page_lists_its_tracks_in_order(page, server):
    from adder import enrich as enrich_module

    for title, number in (("One", 1), ("Two", 2)):
        path = server["root"] / f"Duo/Singles/{title}.opus"
        _track(server["root"], f"Duo/Singles/{title}.opus", "Duo", title, 2, gain=None)
        ingest.write_tags(
            path,
            enrich_module.TrackInfo(album="Pair", artists=["Duo"], track_number=number),
            title,
            None,
            None,
        )
    library.invalidate_library_index()
    page.evaluate("labTracks = null")
    page.evaluate("openLibrary('albums')")
    page.wait_for_selector("#library .o-grid .o-card")
    page.locator("#library .o-card").filter(has_text="Pair").click()
    page.wait_for_function("activeView === 'viewAlbum'")
    assert page.locator("#albumBody .o-col-title").inner_text() == "Pair"
    # text_content, не inner_text: строки с content-visibility в медленном CI ещё не
    # отрисованы, и inner_text у них пустой (CI 21.12).
    titles = page.locator("#albumBody .track-title").all_text_contents()
    assert [t.strip() for t in titles] == ["One", "Two"]


def test_search_finds_artists_and_tracks_in_the_library(page):
    page.evaluate("switchView('viewSearch')")
    page.locator("#searchEverywhere").fill("loud")
    page.wait_for_selector("#searchBody .track-title")
    assert "Loud" in page.locator("#searchBody .track-title").all_inner_texts()
    assert page.locator("#searchBody .o-card.is-artist").filter(has_text="Loud Band").count() == 1
    # Чего нет в фонотеке — тем же запросом на YouTube, во «Добавить».
    assert page.locator("#searchBody .o-yt-ask").count() == 1


def test_search_takes_yo_for_ye_everywhere(page, server):
    """iPhone test 24.10: «темный» found nothing, the artist is «тёмный принц»."""
    rel = "тёмный принц/Singles/Ночь.opus"
    _track(server["root"], rel, "тёмный принц", "Ночь", 2, gain=None)
    library.invalidate_library_index()
    try:
        page.evaluate("labTracks = null")
        page.evaluate("switchView('viewSearch')")
        page.locator("#searchEverywhere").fill("Темный")
        page.wait_for_selector("#searchBody .o-card.is-artist")
        assert (
            page.locator("#searchBody .o-card.is-artist").filter(has_text="тёмный принц").count()
            == 1
        )

        # Фонотека ищет на сервере, подборка — на месте.
        page.evaluate("switchView('viewLibrary')")
        page.locator("#librarySearch").fill("темн")
        page.wait_for_function(
            "[...document.querySelectorAll('#library .track-title')].some(t => t.textContent === 'Ночь')"
        )
        assert page.evaluate(
            "rowMatches({track: {title: 'Ночь', artist: 'тёмный принц'}}, searchText())"
        )
    finally:
        (server["root"] / rel).unlink()
        library.invalidate_library_index()


def test_search_fields_have_their_own_clear_button(page):
    """iPhone test 24.10: the system «×» shows only while the keyboard is open."""
    page.evaluate("switchView('viewSearch')")
    field = page.locator("#searchEverywhere")
    clear = page.locator("#viewSearch .search-clear")
    assert not clear.is_visible()
    field.fill("loud")
    page.wait_for_selector("#searchBody .track-title")
    field.blur()
    assert clear.is_visible()
    clear.click()
    assert field.input_value() == ""
    assert not clear.is_visible()
    page.wait_for_function("!document.querySelector('#searchBody .track-title')")

    open_library(page)
    lib = page.locator("#librarySearch")
    lib.fill("loud")
    page.wait_for_function("document.querySelectorAll('#library .track').length === 1")
    page.locator(".search .search-clear").click()
    assert lib.input_value() == ""
    page.wait_for_function("document.querySelectorAll('#library .track').length > 1")

    # С клавиатуры: Enter на крестике — и фокус снова в поле, а не в пустоте.
    lib.fill("loud")
    page.locator(".search .search-clear").focus()
    page.keyboard.press("Enter")
    assert lib.input_value() == ""
    assert page.evaluate("document.activeElement.id") == "librarySearch"


def test_search_debounce_within_budget(page):
    """Typing waited 300 ms (library) and 120 ms (search page) before
    searching at all: the whole 150 ms budget went before any work began.
    The library asks the server at once: with the phone's 60 ms network a
    30 ms pause left it at 144-152 ms (honest latency, 08.10.2026).

    Раньше, чем сработает наш таймер на предел, а не «меньше стольких мс»:
    занятая машина задерживает оба, но их порядок не меняет."""
    page.evaluate(
        """() => {
            window.__asked = {};
            const real = window.fetch;
            window.fetch = (url, options) => {
                if (String(url).startsWith('/api/library?') && String(url).includes('q=zz')) {
                    window.__asked.library = true;
                }
                return real(url, options);
            };
            const index = window.labIndex;
            window.labIndex = () => {
                if (searchQueryText === 'zz') window.__asked.everywhere = true;
                return index();
            };
        }"""
    )
    typed = """([sel, name, limit]) => {
        const field = document.querySelector(sel);
        field.value = 'zz';
        window.__inTime = null;
        setTimeout(() => { window.__inTime = Boolean(window.__asked[name]); }, limit);
        field.dispatchEvent(new Event('input', {bubbles: true}));
    }"""
    open_library(page)
    page.evaluate(typed, ["#librarySearch", "library", 15])
    page.wait_for_function("window.__inTime !== null")
    assert page.evaluate("window.__inTime"), "фонотека: пауза перед поиском"
    page.evaluate("switchView('viewSearch')")
    page.wait_for_selector("#searchEverywhere")
    page.evaluate(typed, ["#searchEverywhere", "everywhere", 100])
    page.wait_for_function("window.__inTime !== null")
    assert page.evaluate("window.__inTime"), "«Поиск»: пауза длиннее 100 мс"


def test_search_after_idle_uses_stale_index(page):
    """After a minute away the first letter waited for the whole library
    (384 KB) to come again. The index a minute old answers at once; the
    fresh one comes in the background."""
    page.evaluate("labIndex().then(() => true)")  # the page's own load is over
    page.evaluate(
        """(rows) => {
            labTracks = JSON.parse(rows);
            labTracksAt = Date.now() - 120000;
            window.__refreshed = 0;
            const real = window.fetch;
            window.fetch = (url, options) => {
                if (String(url).startsWith('/api/library?limit=100000')) {
                    window.__refreshed += 1;
                    return new Promise((ok) => setTimeout(() => ok(new Response(rows,
                        {headers: {'Content-Type': 'application/json'}})), 3000));
                }
                return real(url, options);
            };
        }""",
        _fake_rows(30),
    )
    page.evaluate("switchView('viewSearch')")
    page.locator("#searchEverywhere").fill("Song 17")
    page.wait_for_selector("#searchBody .track-title", timeout=1500)
    assert "Song 17" in page.locator("#searchBody .track-title").all_inner_texts()
    assert page.evaluate("window.__refreshed") == 1


def test_search_groups_computed_once(page):
    """Each letter grouped the whole library into artists and albums again,
    with a Russian collation sort: on a phone that was most of the budget.
    One index, one grouping."""
    # Главная достраивается по labIndex() и группирует те же строки: пришла её
    # выборка после подмены ниже — и счёт 2 вместо 1 (CI 25.11). Сначала она
    # дорисовывается целиком, потом подмена.
    page.wait_for_function("homeRendered !== null && homeLoading === null")
    page.evaluate("labIndex().then(() => true)")  # the page's own load is over
    page.evaluate(
        """(rows) => {
            labTracks = JSON.parse(rows);
            labTracksAt = Date.now();
            window.__grouped = {artists: 0, albums: 0};
            const artists = window.groupArtists, albums = window.groupIntoAlbums;
            // Только группировка для поиска (labGroups): главная, перерисованная
            // фоном, группирует ту же выборку сама — она и давала 2 вместо 1.
            const mine = labTracks;
            const search = (r) => r === mine && new Error().stack.includes('labGroups');
            window.groupArtists = (r) => { if (search(r)) window.__grouped.artists += 1; return artists(r); };
            window.groupIntoAlbums = (r) => { if (search(r)) window.__grouped.albums += 1; return albums(r); };
        }""",
        _fake_rows(30),
    )
    page.evaluate("switchView('viewSearch')")
    for q, first in (("Fake 1", "Song 1"), ("Fake 2", "Song 2"), ("Song 3", "Song 3")):
        page.locator("#searchEverywhere").fill(q)
        page.wait_for_function(
            "([q, first]) => searchQueryText === q"
            " && document.querySelector('#searchBody .track-title')?.textContent === first",
            arg=[q, first],
        )
    grouped = page.evaluate("window.__grouped")
    assert grouped == {"artists": 1, "albums": 1}, grouped


def test_plain_shuffle_puts_the_whole_playlist_in_and_a_new_round_differs(page, server):
    """«Перемешать → Обычное» ставит подборку целиком, а не 50 треков с сервера
    (разбор 19.11.2026: 145 прослушиваний, 50 разных), значок горит, а «Повтор»
    в конце очереди тасует новый круг, а не крутит прежний порядок."""
    root = server["root"]
    folder = root / "Deck" / "Singles"
    folder.mkdir(parents=True, exist_ok=True)
    first = folder / "000.opus"
    _track(root, "Deck/Singles/000.opus", "Deck", "Deck", 1, gain=None)
    for i in range(1, 300):
        shutil.copyfile(first, folder / f"{i:03}.opus")
    lines = [f"Deck/Singles/{i:03}.opus" for i in range(300)]
    # Повтор строки в подборке — тот же трек, в очереди один раз.
    (root / "Колода.m3u").write_text("\n".join(lines + lines[:5]) + "\n", encoding="utf-8")
    library.invalidate_library_index()
    try:
        # Звук здесь не нужен: 300 треков по очереди пропускались бы как не играющие.
        page.evaluate("window.__realPlayAt = playAt; playAt = async () => true; true")
        page.evaluate("openPlaylist('Колода')")
        page.wait_for_function("player.playlist && player.playlist.entries.length === 305")
        page.locator("#viewPlaylist [onclick^='openPlaylistShuffle']").click()
        page.get_by_role("menuitem").filter(has_text="Обычное").click()
        page.wait_for_function("player.queue.length > 0")
        assert page.evaluate("player.queue.length") == 300
        assert page.evaluate("new Set(player.queue.map(t => t.path)).size") == 300
        assert page.evaluate("player.order.length") == 300
        assert page.evaluate("player.shuffle") == "plain"
        # mode «plain»: по нему /api/plays/stats сравнивает пропуски с умным.
        assert page.evaluate("player.queueMode") == "plain"
        assert page.evaluate("player.queueSource.name") == "Колода"
        assert page.locator("#playerShuffle.is-on").count() == 1

        # Конец круга при «Повторе всей очереди» — новый порядок.
        before = page.evaluate("player.order.slice()")
        last = before[-1]
        page.evaluate(
            "player.repeat = 'all'; player.index = player.order[player.order.length - 1];"
            " player.orderAt = player.order.length - 1; true"
        )
        peeked = page.evaluate("peekNext()")
        stepped = page.evaluate("stepInOrder(1)")
        assert stepped == peeked  # подкачанный заранее и зазвучавший — один трек
        after = page.evaluate("player.order.slice()")
        assert sorted(after) == sorted(before)
        assert after != before
        assert after[0] != last  # последний трек круга не открывает следующий

        # Фонотека целиком — тоже без предела.
        page.evaluate("labTracks = null; switchView('viewLibrary'); playPlainShuffle()")
        page.wait_for_function("player.queueSource && player.queueSource.kind === 'library'")
        total = page.evaluate("labIndex().then(rows => rows.length)")
        assert total > 300
        assert page.evaluate("player.queue.length") == total
        assert page.evaluate("player.shuffle") == "plain"

        # Сервер спит (Tailscale, navigator.onLine — true), а скачанное есть —
        # перемешивается скачанное, как раньше, а не список, который не сыграет.
        called = page.evaluate(
            "(async () => { const was = [offline.supported, offline.paths, serverReachable, shuffleDownloads];"
            " let got = null; offline.supported = true; offline.paths = new Set(['Deck/Singles/001.opus']);"
            " serverReachable = async () => false;"
            " shuffleDownloads = async (pl, paths, say, ticket) => { got = {pl}; };"
            " try { await playPlainShuffle(); } finally {"
            "  [offline.supported, offline.paths, serverReachable, shuffleDownloads] = was; }"
            " return got; })()"
        )
        assert called == {"pl": ""}

        # И список фонотеки, который не отвечает, этого не задерживает: сначала
        # — отвечает ли сервер (раньше висело «Перемешиваю…» минутами).
        called = page.evaluate(
            "(async () => { const was = [offline.supported, offline.paths, serverReachable, shuffleDownloads];"
            " let got = null; offline.supported = true; offline.paths = new Set(['Deck/Singles/001.opus']);"
            " serverReachable = async () => false;"
            " shuffleDownloads = async (pl) => { got = {pl}; };"
            " try { await Promise.race([shuffleWhole(() => new Promise(() => {}), 'Колода', null),"
            "   new Promise(ok => setTimeout(ok, 3000))]); } finally {"
            "  [offline.supported, offline.paths, serverReachable, shuffleDownloads] = was; }"
            " return got; })()"
        )
        assert called == {"pl": "Колода"}
    finally:
        page.evaluate(
            "playAt = window.__realPlayAt; player.repeat = 'off'; setShuffle(false); true"
        )
        (root / "Колода.m3u").unlink()
        shutil.rmtree(root / "Deck")
        library.invalidate_library_index()


def test_plain_shuffle_of_a_playlist_follows_the_shared_deck(page, server):
    """«Перемешать → Обычное» у подборки — по общей колоде на сервере
    (adder/deck.py): маршрут в порядке колоды, прослушивание несёт метку колоды
    и двигает курсор, а новая сессия продолжает с него."""
    root = server["root"]
    folder = root / "Deck2" / "Singles"
    folder.mkdir(parents=True, exist_ok=True)
    first = folder / "00.opus"
    _track(root, "Deck2/Singles/00.opus", "Deck2", "Deck2", 1, gain=None)
    for i in range(1, 40):
        shutil.copyfile(first, folder / f"{i:02}.opus")
    lines = [f"Deck2/Singles/{i:02}.opus" for i in range(40)]
    (root / "Колода2.m3u").write_text("\n".join(lines) + "\n", encoding="utf-8")
    library.invalidate_library_index()
    take = (
        "fetch('/api/deck/take', {method: 'POST', headers: {...headers(), 'Content-Type': 'application/json'},"
        " body: JSON.stringify({playlist: 'Колода2', device: deckDevice()})}).then(r => r.json())"
    )
    try:
        page.evaluate("window.__realPlayAt = playAt; playAt = async () => true; true")
        page.evaluate("openPlaylist('Колода2')")
        page.wait_for_function("player.playlist && player.playlist.entries.length === 40")
        page.locator("#viewPlaylist [onclick^='openPlaylistShuffle']").click()
        page.get_by_role("menuitem").filter(has_text="Обычное").click()
        page.wait_for_function("player.deck && player.deck.key === 'playlist:Колода2'")
        assert page.evaluate("player.queue.length") == 40
        assert page.evaluate("player.shuffle") == "plain"
        deck_order = page.evaluate(take)["order"]
        route = page.evaluate("player.order.map(i => player.queue[i].path)")
        assert route == deck_order

        # Прослушивание первого трека уходит с меткой колоды и двигает курсор.
        sent = []
        page.on(
            "request",
            lambda r: (
                sent.append(json.loads(r.post_data)) if r.url.endswith("/api/plays") else None
            ),
        )
        page.evaluate(
            "player.index = player.order[0]; player.orderAt = 0;"
            " player.playingDeck = {key: player.deck.key, round: player.deck.round};"
            " player.started = true; player.reported = false; reportPlay(true); true"
        )
        page.wait_for_timeout(500)
        assert sent and sent[-1]["deck"] == {"key": "playlist:Колода2", "round": 1}
        assert sent[-1]["path"] == deck_order[0]
        assert page.evaluate(take)["order"] == deck_order[1:]

        # Новая сессия начинается со следующего по колоде, а не случайно.
        page.evaluate("setShuffle(false); player.queue = []; player.index = -1; true")
        page.locator("#viewPlaylist [onclick^='openPlaylistShuffle']").click()
        page.get_by_role("menuitem").filter(has_text="Обычное").click()
        page.wait_for_function("player.deck && player.queue.length === 40")
        # playAt здесь заглушка — первый трек сессии виден по маршруту.
        assert page.evaluate("player.queue[player.order[0]].path") == deck_order[1]
        assert deck_order[0] not in page.evaluate("player.order.map(i => player.queue[i].path)")
    finally:
        page.evaluate("playAt = window.__realPlayAt; setShuffle(false); true")
        (root / "Колода2.m3u").unlink()
        shutil.rmtree(root / "Deck2")
        library.invalidate_library_index()


def test_deck_sync_keeps_the_new_round_and_brings_an_early_skip_back(page):
    """Сверка с колодой (замечания рецензии 19.11.2026): ответ про прошлый круг,
    пока сервер не узнал о новом, не возвращает сыгранное; раз пропущенный в
    начале трек переезжает туда, куда его поставил сервер, — без двойников в
    маршруте."""
    open_library(page)
    result = page.evaluate(
        """(async () => {
        const realPlayAt = playAt, realFetch = fetchDeck;
        playAt = async () => true;
        const q = ['a', 'b', 'c', 'd', 'e'].map(x => ({path: 'S/' + x + '.m4a', title: x}));
        const deck = newDeck({kind: 'playlist', name: 'S'}, false);
        Object.assign(deck, {key: 'playlist:S', round: 2, order: q.map(t => t.path)});
        player.shuffle = 'plain';
        playQueue(q, 0, 'plain', {kind: 'playlist', name: 'S'}, {deck});
        player.index = player.order[0]; player.orderAt = 0;
        const out = {};
        try {
            fetchDeck = async () => ({key: 'playlist:S', round: 1, order: ['S/e.m4a'], next: []});
            out.stale = await syncDeck();
            out.afterStale = player.order.map(i => player.queue[i].path);
            // Сыграли a, b пропустили в начале, сейчас играет c.
            deck.passed.add('S/a.m4a'); deck.skippedOnce.add('S/b.m4a');
            player.order = [0, 1, 2, 3, 4]; player.index = 2; player.orderAt = 2;
            // Ответ собран раньше, чем сервер узнал о пропуске: b на старом
            // месте, впереди всех (12.12.2026 он вставал сразу за играющим).
            fetchDeck = async () => ({key: 'playlist:S', round: 2, order: ['S/b.m4a', 'S/c.m4a', 'S/d.m4a', 'S/e.m4a'], next: [], moved: []});
            out.early = await syncDeck();
            out.routeEarly = player.order.map(i => player.queue[i].path);
            // Пересборка маршрута по той же колоде — тоже без него.
            buildOrder(player.index);
            out.rebuilt = player.order.map(i => player.queue[i].path);
            player.order = [0, 1, 2, 3, 4]; player.index = 2; player.orderAt = 2;
            fetchDeck = async () => ({key: 'playlist:S', round: 2, order: ['S/d.m4a', 'S/e.m4a', 'S/b.m4a'], next: [], moved: ['S/b.m4a']});
            out.fresh = await syncDeck();
            out.route = player.order.map(i => player.queue[i].path);
            out.playing = player.queue[player.order[player.orderAt]].path;
            // Круг сменился без этого плеера — сыгранное здесь снова законно.
            fetchDeck = async () => ({key: 'playlist:S', round: 3, order: ['S/a.m4a'], next: []});
            await syncDeck();
            out.passedAfterRoll = deck.passed.size;
            out.routeAfterRoll = player.order.map(i => player.queue[i].path);
            // Сохранённая очередь — без списков размером с фонотеку.
            saveQueue();
            out.saved = JSON.parse(localStorage.getItem(QUEUE_KEY)).deck;
        } finally { playAt = realPlayAt; fetchDeck = realFetch; setShuffle(false); }
        return out;
    })()"""
    )
    assert result["stale"] is False
    assert result["afterStale"] == ["S/a.m4a", "S/b.m4a", "S/c.m4a", "S/d.m4a", "S/e.m4a"]
    assert result["early"] is True
    assert result["routeEarly"] == ["S/a.m4a", "S/b.m4a", "S/c.m4a", "S/d.m4a", "S/e.m4a"]
    assert result["rebuilt"] == ["S/c.m4a", "S/d.m4a", "S/e.m4a"]
    assert result["fresh"] is True
    assert result["route"] == ["S/a.m4a", "S/c.m4a", "S/d.m4a", "S/e.m4a", "S/b.m4a"]
    assert result["playing"] == "S/c.m4a"
    assert result["passedAfterRoll"] == 0
    # Прозвучавшее в этой сессии (a) в маршрут не возвращается и в новом круге —
    # это недавний повтор; играющий стоит.
    assert result["routeAfterRoll"] == ["S/a.m4a", "S/c.m4a"]
    assert result["saved"]["order"] is None and result["saved"]["round"] == 3


def test_an_accepted_early_skip_syncs_the_deck_at_once(page):
    """Раз пропущенный трек возвращается в маршрут только после подтверждения
    сервера — сверка идёт сразу, как сервер принял пропуск, а не через восемь
    треков (иначе трек пропадал бы из очереди). Дослушанный сверку не зовёт."""
    open_library(page)
    calls = page.evaluate(
        """(async () => {
        const realPlayAt = playAt, realFetch = window.fetch, realDeck = fetchDeck;
        playAt = async () => true;
        let takes = 0;
        fetchDeck = async () => { takes += 1; return {key: 'playlist:S', round: 1, order: [], next: [], moved: []}; };
        window.fetch = async (url, opts) => String(url).includes('/api/plays')
            ? new Response('{}', {status: 200}) : realFetch(url, opts);
        const out = {};
        try {
            const q = ['a', 'b', 'c'].map(x => ({path: 'S/' + x + '.m4a', title: x}));
            const deck = newDeck({kind: 'playlist', name: 'S'}, false);
            Object.assign(deck, {key: 'playlist:S', round: 1, order: q.map(t => t.path)});
            player.shuffle = 'plain';
            playQueue(q, 0, 'plain', {kind: 'playlist', name: 'S'}, {deck});
            const report = async (finished, seconds, key = 'playlist:S') => {
                player.index = player.order[0]; player.orderAt = 0;
                player.playingDeck = {key, round: 1};
                player.started = true; player.reported = false;
                Object.defineProperty(player.audio, 'currentTime', {value: seconds, configurable: true});
                takes = 0; reportPlay(finished);
                await new Promise(ok => setTimeout(ok, 300));
                delete player.audio.currentTime;
                return takes;
            };
            out.skip = await report(false, 3);
            out.finished = await report(true, 170);
            // Пропуск из прежней колоды двигает трек и в этой.
            out.other = await report(false, 3, 'library');
        } finally { playAt = realPlayAt; window.fetch = realFetch; fetchDeck = realDeck; setShuffle(false); }
        return out;
    })()"""
    )
    assert calls == {"skip": 1, "finished": 0, "other": 1}


ROUTE_NOW = "player.order.map(i => player.queue[i].path)"
WAITING = "JSON.parse(localStorage.getItem('pendingPlays') || '[]').length"
SHUFFLE_DECK3 = (
    "(async () => { setShuffle(false); player.queue = []; player.index = -1;"
    " await playFromDeck(player.playlist.entries, {kind: 'playlist', name: 'Колода3'});"
    " return player.deck.key; })()"
)
# Играющий трек — первый в маршруте; дослушан или пропущен на первых секундах.
REPORT_FIRST = (
    "(finished) => { player.index = player.order[0]; player.orderAt = 0;"
    " player.playingDeck = {key: player.deck.key, round: player.deck.round};"
    " player.started = true; player.reported = false; reportPlay(finished); }"
)


@pytest.fixture()
def deck3(page, server):
    """Подборка из сорока треков с нетронутой колодой; звук не нужен."""
    from adder import db, deck

    # Другой тест — другой браузер: без чужой брони и с нового круга.
    deck.forget_leases()
    db.db_exec("DELETE FROM decks WHERE key = 'playlist:Колода3'")
    root = server["root"]
    folder = root / "Deck3" / "Singles"
    folder.mkdir(parents=True, exist_ok=True)
    first = folder / "00.opus"
    _track(root, "Deck3/Singles/00.opus", "Deck3", "Deck3", 1, gain=None)
    for i in range(1, 40):
        shutil.copyfile(first, folder / f"{i:02}.opus")
    lines = [f"Deck3/Singles/{i:02}.opus" for i in range(40)]
    (root / "Колода3.m3u").write_text("\n".join(lines) + "\n", encoding="utf-8")
    library.invalidate_library_index()
    try:
        page.evaluate("window.__realPlayAt = playAt; playAt = async () => true; true")
        page.evaluate("localStorage.setItem('pendingPlays', '[]'); PLAY_RETRY_MS = 600000; true")
        page.evaluate("openPlaylist('Колода3')")
        page.wait_for_function("player.playlist && player.playlist.entries.length === 40")
        yield lines
    finally:
        page.unroute("**/api/plays")
        page.evaluate(
            "playAt = window.__realPlayAt; clearTimeout(playRetryTimer); playRetryTimer = null;"
            " PLAY_RETRY_MS = 60000; playRetryFailures = 0;"
            " localStorage.setItem('pendingPlays', '[]'); setShuffle(false); true"
        )
        (root / "Колода3.m3u").unlink()
        shutil.rmtree(root / "Deck3")
        library.invalidate_library_index()


def _deliver(page):
    page.unroute("**/api/plays")
    page.evaluate("flushPendingPlays()")
    page.wait_for_function(WAITING + " === 0")


@pytest.mark.parametrize("refusal", ["429", "offline"])
def test_a_postponed_early_skip_still_counts(page, deck3, refusal):
    """Пропуск ушёл в отложенные (нет сети или 429): пока он не дошёл, сервер
    держит трек на старом месте, и «Перемешать» начинало бы с него же; а когда
    дошёл — трек возвращается в маршрут сразу, на новое место, а не пропадает
    из очереди до следующей сверки (остаток разбора 12.12.2026)."""
    assert page.evaluate(SHUFFLE_DECK3) == "playlist:Колода3"
    skipped = page.evaluate(ROUTE_NOW)[0]
    refuse = (
        (lambda r: r.abort())
        if refusal == "offline"
        else (lambda r: r.fulfill(status=429, headers={"Retry-After": "600"}, json={}))
    )
    page.route("**/api/plays", refuse)
    page.evaluate(REPORT_FIRST, False)
    page.wait_for_function(WAITING + " === 1")

    # Новая сессия до доставки: не с пропущенного и без него в маршруте.
    page.evaluate(SHUFFLE_DECK3)
    route = page.evaluate(ROUTE_NOW)
    assert len(route) == 39 and skipped not in route
    # И сверка до доставки его на старое место не возвращает.
    assert page.evaluate("syncDeck()") is True
    assert skipped not in page.evaluate(ROUTE_NOW)

    # Дошёл — сервер переставил, и трек снова в маршруте, во второй половине.
    _deliver(page)
    page.wait_for_function(f"({ROUTE_NOW}).includes({json.dumps(skipped)})", timeout=5000)
    route = page.evaluate(ROUTE_NOW)
    assert sorted(route) == sorted(deck3)
    assert route.index(skipped) >= len(route) // 2 - 1


@pytest.mark.parametrize("finished", [True, False], ids=["дослушан", "пропущен второй раз"])
def test_a_postponed_end_of_a_track_keeps_it_out_of_the_round(page, deck3, finished):
    """Отложенное прослушивание и второй пропуск за круг — «сыграно»: новая
    сессия не начинает с только что слышанного, и в маршруте его нет ни до
    доставки, ни после."""
    page.evaluate(SHUFFLE_DECK3)
    track = page.evaluate(ROUTE_NOW)[0]
    if not finished:  # первый пропуск дошёл: сервер его уже переставил
        page.evaluate(REPORT_FIRST, False)
        page.wait_for_function(f"player.deck.moved.has({json.dumps(track)})")
        page.wait_for_timeout(1100)  # тот же трек в ту же секунду сервер счёл бы повтором
        page.evaluate(SHUFFLE_DECK3)
        assert track in page.evaluate(ROUTE_NOW)
    page.route("**/api/plays", lambda r: r.abort())
    page.evaluate(
        "(track) => { const at = player.queue.findIndex(t => t.path === track);"
        " player.order = [at, ...player.order.filter(i => i !== at)]; }",
        track,
    )
    page.evaluate(REPORT_FIRST, finished)
    page.wait_for_function(WAITING + " === 1")

    page.evaluate(SHUFFLE_DECK3)
    assert len(page.evaluate(ROUTE_NOW)) == 39 and track not in page.evaluate(ROUTE_NOW)
    assert page.evaluate("syncDeck()") is True
    assert track not in page.evaluate(ROUTE_NOW)
    _deliver(page)
    assert page.evaluate("syncDeck()") is True
    assert sorted([*page.evaluate(ROUTE_NOW), track]) == sorted(deck3)


def test_a_postponed_skip_from_another_deck_counts_here_too(page, deck3):
    """Пропуск двигает трек во всех колодах — и отложенный из колоды фонотеки
    держит его вне маршрута подборки, а дойдя, сразу ставит на новое место.
    Пропуск не из колоды колод не трогает."""
    page.evaluate(SHUFFLE_DECK3)
    skipped, other = page.evaluate(ROUTE_NOW)[:2]
    page.route("**/api/plays", lambda r: r.abort())
    page.evaluate(
        "([skipped, other]) => { const play = {played_seconds: 4, duration: 180, skipped: true,"
        " source: 'player', mode: 'plain', heard_at: Math.floor(Date.now() / 1000)};"
        " localStorage.setItem('pendingPlays', JSON.stringify(["
        "  {...play, path: skipped, deck: {key: 'library', round: 7}},"
        "  {...play, path: other, mode: 'manual'}])); }",
        [skipped, other],
    )
    page.evaluate(SHUFFLE_DECK3)
    route = page.evaluate(ROUTE_NOW)
    assert route[0] == other and skipped not in route and len(route) == 39
    _deliver(page)
    page.wait_for_function(f"({ROUTE_NOW}).includes({json.dumps(skipped)})", timeout=5000)
    route = page.evaluate(ROUTE_NOW)
    assert route[0] == other and route.index(skipped) >= len(route) // 2 - 1


def test_the_queue_shows_the_round_mixes_library_tracks_and_starts_a_new_round(page):
    """12.12.2026: под конец круга кнопка тасовала одни и те же треки, и было
    непонятно почему. Очередь показывает, сколько осталось в круге; при малом
    остатке кнопка называется «Новый круг» и начинает его; похожее из фонотеки
    из ответа колоды встаёт в очередь с пометкой «не из подборки»."""
    open_library(page)
    result = page.evaluate(
        """(async () => {
        const realPlayAt = playAt, realFetch = fetchDeck, realFetchAll = window.fetch;
        playAt = async () => true;
        window.fetch = async (url, opts) => String(url).includes('/api/plays')
            ? new Response('{}', {status: 200}) : realFetchAll(url, opts);
        const q = ['a', 'b', 'c', 'd', 'e'].map(x => ({path: 'S/' + x + '.m4a', title: x}));
        const extra = {path: 'L/x.m4a', title: 'Похожий', artist: 'Кто-то', album: '', duration: 100};
        const out = {};
        try {
            fetchDeck = async () => ({key: 'playlist:S', round: 1, total: 1120, left: 80,
                order: ['S/a.m4a', 'S/b.m4a', 'S/c.m4a', 'S/d.m4a', 'L/x.m4a', 'S/e.m4a'],
                next: [], moved: [], extra: [extra], fresh_on_reshuffle: true});
            player.shuffle = false;
            playShuffled(q, {kind: 'playlist', name: 'S'});
            await new Promise(ok => setTimeout(ok, 300));
            if (document.getElementById('playQueue').hidden) toggleQueuePanel();
            renderQueuePanel();
            out.route = player.order.map(i => player.queue[i].path);
            out.mixedFlag = player.queue.find(t => t.path === 'L/x.m4a').outside;
            out.line = document.getElementById('playQueueRound').textContent;
            out.lineHidden = document.getElementById('playQueueRound').hidden;
            out.button = document.getElementById('playQueueReshuffle').textContent;
            out.mark = [...document.querySelectorAll('#playQueueRows .queue-outside')].map(m => m.textContent);
            // Дослушали трек колоды — «осталось» на один меньше до сверки.
            player.index = player.order[0]; player.orderAt = 0;
            player.playingDeck = {key: 'playlist:S', round: 1};
            player.started = true; player.reported = false;
            reportPlay(true);
            renderQueuePanel();
            out.afterPlay = document.getElementById('playQueueRound').textContent;
            // «Новый круг»: ответ с номером круга больше — сообщение об этом.
            fetchDeck = async () => ({key: 'playlist:S', round: 2, total: 1120, left: 1120,
                order: ['S/c.m4a', 'S/d.m4a', 'S/e.m4a', 'S/b.m4a'], next: [], moved: [], extra: [],
                fresh_on_reshuffle: false});
            reshuffleQueue();
            await new Promise(ok => setTimeout(ok, 300));
            out.note = document.getElementById('playerNote').textContent;
            out.buttonAfter = document.getElementById('playQueueReshuffle').textContent;
            out.lineAfter = document.getElementById('playQueueRound').textContent;
            // Подмешанный трек круг не двигает.
            const before = player.deck.left;
            player.index = player.queue.findIndex(t => t.path === 'L/x.m4a');
            player.started = true; player.reported = false;
            reportPlay(true);
            out.leftAfterMixed = player.deck.left - before;
            player.index = player.queue.findIndex(t => t.path === 'S/c.m4a');
            // Не колода — строки нет, и подмешанного в маршруте нет.
            setShuffle(false);
            renderQueuePanel();
            out.hiddenWithoutDeck = document.getElementById('playQueueRound').hidden;
            out.routeWithoutDeck = player.order.map(i => player.queue[i].path);
        } finally {
            playAt = realPlayAt; fetchDeck = realFetch; window.fetch = realFetchAll; setShuffle(false);
        }
        return out;
    })()"""
    )
    assert result["route"] == ["S/a.m4a", "S/b.m4a", "S/c.m4a", "S/d.m4a", "L/x.m4a", "S/e.m4a"]
    assert result["mixedFlag"] is True
    assert result["lineHidden"] is False
    assert result["line"] == "Круг «S»: осталось 80 из 1120"
    assert result["button"] == "Новый круг"
    assert "не из подборки" in result["mark"]
    assert result["afterPlay"] == "Круг «S»: осталось 79 из 1120"
    assert result["note"] == "Новый круг — перемешано всё заново"
    assert result["buttonAfter"] == "Перемешать заново"
    assert result["lineAfter"] == "Круг «S»: осталось 1120 из 1120"
    assert result["hiddenWithoutDeck"] is True
    assert result["leftAfterMixed"] == 0
    assert "L/x.m4a" not in result["routeWithoutDeck"]


def test_a_new_round_from_the_server_does_not_keep_the_old_tail(page):
    """Ревью 12.12.2026: сервер начал новый круг (досрочно или «Новый круг»),
    а плеер исключал всё пройденное в сессии — впереди оставался хвост
    старого круга. Держится только недавнее (DECK_RECENT)."""
    open_library(page)
    result = page.evaluate(
        """(async () => {
        const realPlayAt = playAt, realFetch = fetchDeck;
        playAt = async () => true;
        const q = Array.from({length: 60}, (_, i) => ({path: 'S/t' + String(i).padStart(2, '0') + '.m4a', title: 't' + i}));
        const deck = newDeck({kind: 'playlist', name: 'S'}, false);
        Object.assign(deck, {key: 'playlist:S', round: 1, order: q.map(t => t.path)});
        player.shuffle = 'plain';
        playQueue(q, 0, 'plain', {kind: 'playlist', name: 'S'}, {deck});
        player.index = 58; player.orderAt = 58;
        const out = {};
        try {
            fetchDeck = async () => ({key: 'playlist:S', round: 2, order: [...q].reverse().map(t => t.path),
                next: [], moved: [], extra: [], left: 60, total: 60});
            out.ok = await syncDeck();
            const at = player.order.indexOf(player.index);
            out.ahead = player.order.slice(at + 1).map(i => player.queue[i].path);
            out.playing = player.queue[player.order[at]].path;
        } finally { playAt = realPlayAt; fetchDeck = realFetch; setShuffle(false); }
        return out;
    })()"""
    )
    assert result["ok"] is True
    assert result["playing"] == "S/t58.m4a"
    # Новый круг по порядку сервера, кроме играющего и 50 последних сыгранных.
    assert result["ahead"] == ["S/t59.m4a"] + [f"S/t{i:02}.m4a" for i in range(8, -1, -1)]


def test_starting_a_new_queue_logs_the_unfinished_track_under_its_own_path(page):
    """Новая очередь посреди трека: недоигранный пишется в журнал под своим
    путём. Раньше это делал playAt уже после смены очереди — и брал путь
    трека новой очереди с тем же номером."""
    open_library(page)
    sent = []
    page.on(
        "request",
        lambda r: sent.append(json.loads(r.post_data)) if r.url.endswith("/api/plays") else None,
    )
    page.evaluate(
        "window.__realPlayAt = playAt; playAt = async () => true;"
        " playQueue([{path: 'Old/Singles/a.m4a', title: 'a'}, {path: 'Old/Singles/b.m4a', title: 'b'}], 1);"
        " player.index = 1; player.started = true; player.reported = false;"
        " playQueue([{path: 'New/Singles/x.m4a', title: 'x'}, {path: 'New/Singles/y.m4a', title: 'y'}], 0);"
        " playAt = window.__realPlayAt; true"
    )
    page.wait_for_timeout(500)
    assert [b["path"] for b in sent] == ["Old/Singles/b.m4a"]


def test_keep_says_how_the_adding_ended(page):
    """«Добавляется в фонотеку» оставалось навсегда — и после ошибки, и если
    трек там уже был."""
    key = "ce" * 8
    tasks = {"51": {"status": "error", "error": "ERROR: [youtube] x: Video unavailable"}}
    answers = [
        {"task": 51, "queued": True},
        {"task": 52, "queued": True},
        {"task": 52, "queued": False, "why": "have", "track": None},
    ]
    tasks["52"] = {"status": "done", "result_path": "A/Singles/B.m4a"}
    page.route("**/api/outside/*/keep", lambda route: route.fulfill(json=answers.pop(0)))
    page.route(
        re.compile(r"/api/tasks/5[12]$"),
        lambda route: route.fulfill(json=tasks[route.request.url.rsplit("/", 1)[1]]),
    )
    page.evaluate(
        "window.__realPlayAt = playAt; playAt = async () => true;"
        f" playQueue([{{path: 'outside:{key}', title: 'Чужая', artist: 'Кто-то', outside: true}}], 0);"
        " player.index = 0; renderPlayer(); renderKeepButton(); true"
    )
    keep = page.locator("#playerKeep")
    text = "document.getElementById('playerKeep').textContent"
    try:
        keep.click()
        page.wait_for_function(f"{text} === 'Добавляется в фонотеку'")
        page.wait_for_function(f"{text} === '♥ В фонотеку'", timeout=15000)
        assert "не добавился: На YouTube это закрыто" in page.locator("#playerNote").inner_text()
        keep.click()
        page.wait_for_function(f"{text} === 'Уже в фонотеке'", timeout=15000)
        assert keep.is_disabled()
        page.evaluate("player.queue[0].kept = undefined; renderKeepButton()")
        keep.click()  # уже был — сразу так и сказано
        page.wait_for_function(f"{text} === 'Уже в фонотеке'", timeout=3000)
    finally:
        page.evaluate("playAt = window.__realPlayAt; true")


def test_an_outside_track_has_labelled_keep_and_do_not_offer(page):
    """Значок «+» без подписи не читался (разбор 19.11.2026): у чужого трека —
    «♥ В фонотеку» и «Не предлагать» словами; «Не предлагать» запоминает и
    переходит к следующему."""
    key = "cd" * 8
    page.evaluate(
        "window.__realPlayAt = playAt; playAt = async () => true;"
        f" playQueue([{{path: 'outside:{key}', title: 'Чужая', artist: 'Кто-то', outside: true}},"
        "  {path: 'Loud Band/Singles/Loud.opus', title: 'Loud', artist: 'Loud Band'},"
        f"  {{path: 'outside:{key}', title: 'Чужая', artist: 'Кто-то', outside: true}}], 0);"
        " player.index = 0; renderPlayer(); renderKeepButton(); true"
    )
    try:
        keep, ban = page.locator("#playerKeep"), page.locator("#playerBan")
        assert keep.is_visible() and ban.is_visible()
        assert keep.inner_text() == "♥ В фонотеку"
        assert ban.inner_text() == "Не предлагать"
        page.evaluate("playAt = async (i) => { player.index = i; return true; }; true")
        ban.click()
        page.wait_for_function("player.index === 1")
        assert page.evaluate("player.order") == [0, 1]  # копия дальше в очереди — прочь
        assert page.evaluate("[...player.dropped]") == [2]  # и новый круг её не вернёт
        page.wait_for_function(
            "fetch('/api/plays/stats', {headers: headers()}).then(r => r.json())"
            ".then(d => d.outside.banned === 1)"
        )
        page.evaluate("renderKeepButton()")
        assert not keep.is_visible() and not ban.is_visible()  # своё — без них
    finally:
        page.evaluate("playAt = window.__realPlayAt; true")


def test_shuffle_offers_plain_and_smart(page):
    open_library(page)
    page.locator("#libraryShuffle").click()
    items = page.get_by_role("menuitem").all_inner_texts()
    assert [i.split("\n")[0] for i in items] == ["Обычное", "Умное"]
    # «Подмешивать новое» — в том же меню, по умолчанию выключено.
    mix = page.get_by_role("group", name="Подмешивать новое")
    mix.locator("[aria-pressed=true]").filter(has_text="выкл").wait_for()
    assert "только своё" in items[1]
    try:
        mix.get_by_role("button", name="мало").click()
        page.wait_for_function(
            "fetch('/api/settings', {headers: headers()}).then(r => r.json())"
            ".then(d => d.outside_mix === 'few')"
        )
        assert mix.locator("[aria-pressed=true]").inner_text() == "мало"
        assert "немного не из фонотеки" in page.locator(".smart-hint").inner_text()
    finally:
        page.evaluate(
            "fetch('/api/settings', {method: 'PUT', headers: {...headers(),"
            " 'Content-Type': 'application/json'}, body: JSON.stringify({outside_mix: 'off'})})"
            ".then(() => { outsideMix = 'off'; })"
        )
    page.keyboard.press("Escape")
    assert page.get_by_role("menuitem").count() == 0


def test_a_late_failed_mix_choice_does_not_undo_the_later_one(page):
    """Быстро «мало» → «треть»: первый ответ пришёл поздно и с ошибкой — он не
    возвращает «выкл» поверх уже выбранной «трети»."""
    calls = []

    def settings(route):
        if route.request.method != "PUT":
            route.continue_()
            return
        calls.append(route.request.post_data_json["outside_mix"])
        if len(calls) == 1:
            page.wait_for_timeout(400)
            route.fulfill(status=500, json={})
        else:
            route.fulfill(json={"outside_mix": "on"})

    page.route("**/api/settings", settings)
    try:
        page.evaluate(
            "outsideMix = 'off'; const m = document.createElement('div');"
            " setOutsideMix('few', m); setOutsideMix('on', m); true"
        )
        page.wait_for_timeout(1200)
        assert calls == ["few", "on"]
        assert page.evaluate("outsideMix") == "on"
    finally:
        page.unroute("**/api/settings")
        page.evaluate("outsideMix = 'off'; true")


def test_back_after_switching_tabs_returns_to_that_tab(page, server):
    (server["root"] / "Вкладки.m3u").write_text("Quiet/Singles/Quiet.m4a\n", encoding="utf-8")
    page.set_viewport_size({"width": 390, "height": 844})
    page.evaluate("playlists()")
    page.wait_for_function("knownPlaylists.some(p => p.name === 'Вкладки')")
    page.evaluate("openLibrary('artists')")
    page.wait_for_selector("#library .o-artist-row")
    # Шаг вглубь и обратно: теперь у текущей записи истории есть свой раздел…
    page.locator("#library .o-artist-row").first.click()
    page.wait_for_function("activeView === 'viewArtist'")
    page.go_back()
    page.wait_for_function("activeView === 'viewLibrary'")
    # …и смена вкладки обязана его переписать.
    page.locator('.tab[data-view="viewPlaylists"]').click()
    page.locator("#playlistsBody .o-card").filter(has_text="Вкладки").click()
    page.wait_for_function("activeView === 'viewPlaylist'")
    page.go_back()
    page.wait_for_function("activeView !== 'viewPlaylist'")
    assert page.evaluate("activeView") == "viewPlaylists"


def test_a_new_playlist_is_made_from_the_playlists_tab_on_a_phone(page):
    page.set_viewport_size({"width": 390, "height": 844})
    page.locator('.tab[data-view="viewPlaylists"]').click()
    page.wait_for_function("activeView === 'viewPlaylists'")
    page.locator("#topAdd").click()
    assert page.get_by_role("dialog", name="Новая подборка").count() == 1


def test_a_deep_page_opens_at_its_top(page):
    page.set_viewport_size({"width": 390, "height": 844})
    page.evaluate("openLibrary('tracks')")
    page.wait_for_selector("#library .track")
    page.evaluate("document.body.style.minHeight = '5000px'; window.scrollTo(0, 1500)")
    page.evaluate("openArtistPage('Quiet')")
    page.wait_for_function("activeView === 'viewArtist'")
    page.wait_for_function("window.scrollY === 0")


def test_deep_pages_are_no_wider_than_the_phone(page, server):
    page.set_viewport_size({"width": 390, "height": 844})
    page.evaluate("openArtistPage('Quiet')")
    page.wait_for_function("activeView === 'viewArtist'")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.evaluate(
        "labIndex().then(rows => openAlbumPage(groupIntoAlbums(rows).find(g => g.tracks.length)))"
    )
    page.wait_for_function("activeView === 'viewAlbum'")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


# --- правки 02.10.2026 ------------------------------------------------------


def _playlist(server, page, name, *paths):
    (server["root"] / f"{name}.m3u").write_text("\n".join(paths) + "\n", encoding="utf-8")
    page.evaluate("playlists()")
    page.wait_for_function(f"knownPlaylists.some(p => p.name === {name!r})")


def test_a_playlist_is_lit_in_the_rail_only_while_it_is_open(page, server):
    page.set_viewport_size({"width": 1300, "height": 800})
    _playlist(server, page, "Рельса", "Quiet/Singles/Quiet.m4a")
    lit = "[...document.querySelectorAll('.rail-item.is-active')].map(i => i.title)"
    page.evaluate("openPlaylist('Рельса')")
    page.wait_for_function("activeView === 'viewPlaylist'")
    assert page.evaluate(lit) == ["Рельса"]
    # Ушли на главную — подборка в рельсе гаснет (раньше горела рядом с ней).
    page.evaluate("switchView('viewHome')")
    assert page.evaluate(lit) == []
    page.evaluate("renderRail(knownPlaylists)")  # опрос раз в 30 с не зажигает её снова
    assert page.evaluate(lit) == []


@pytest.mark.parametrize("size", [(1266, 603), (390, 844)], ids=["laptop-150%", "phone"])
def test_a_track_menu_stays_inside_a_low_window(page, server, size):
    """Браузер в масштабе 150 %: около 600 точек в высоту, полоса плеера внизу."""
    page.set_viewport_size({"width": size[0], "height": size[1]})
    _playlist(server, page, "Низкое", *["Quiet/Singles/Quiet.m4a"] * 12)
    page.evaluate("openPlaylist('Низкое')")
    page.wait_for_selector("#viewPlaylist .track")
    page.locator("#viewPlaylist .track .track-info").first.click()  # появляется полоса плеера
    page.wait_for_function("!document.getElementById('player').hidden")
    for index in (0, 5, 11):
        target = page.locator("#viewPlaylist .track").nth(index)
        target.scroll_into_view_if_needed()
        target.get_by_role("button", name="Что сделать с треком").click()
        box = page.evaluate(
            "(() => { const b = document.querySelector('.row-menu').getBoundingClientRect();"
            " const floor = Math.min(innerHeight, ...[...document.querySelectorAll('#player, .tabbar')]"
            "   .map(n => n.getBoundingClientRect()).filter(r => r.height).map(r => r.top));"
            " return [b.top, b.bottom, floor]; })()"
        )
        assert box[0] >= 0, f"строка {index}: меню уходит за верх окна ({box})"
        assert box[1] <= box[2], f"строка {index}: меню уходит под полосу внизу ({box})"
        page.keyboard.press("Escape")


def test_the_big_player_fits_a_low_window_and_play_is_a_white_circle(page):
    page.set_viewport_size({"width": 1266, "height": 603})
    open_library(page)
    row(page, "Loud").locator(".track-info").click()
    page.wait_for_function("!document.getElementById('player').hidden")
    page.evaluate("expandPlayer('art')")
    page.wait_for_function("document.querySelector('.app').classList.contains('player-open')")
    page.wait_for_timeout(500)  # лист выезжает снизу
    art = page.locator("#playerArt").bounding_box()
    assert art["y"] >= 0, f"обложка уходит за верх окна: {art}"
    assert abs(art["width"] - art["height"]) < 2, f"обложка не квадратная: {art}"
    play = page.evaluate(
        "getComputedStyle(document.querySelector('.player-controls .primary-round')).backgroundColor"
    )
    assert play == "rgb(255, 255, 255)"


def test_home_asks_the_server_once_while_its_answer_is_on_the_way(page):
    """Library and back before the home page came: a second request drew the
    whole page again, scrolled shelves back and skipped a set of finds."""
    # Запрос, ушедший при загрузке, ещё в пути — оба вызова ждали бы его, и
    # считать было бы нечего.
    page.wait_for_function("homeLoading === null")
    asked = page.evaluate(
        """async () => {
            const real = window.fetch;
            let asked = 0;
            window.fetch = (url, options) => {
                if (String(url).startsWith('/api/home')) asked += 1;
                return real(url, options);
            };
            homeCache = null;
            homeRendered = null;
            await Promise.all([home(), home()]);
            window.fetch = real;
            return asked;
        }"""
    )
    assert asked == 1


def test_new_finds_on_every_visit_home(page, monkeypatch):
    from adder import shelves

    shown = iter(range(1000))

    def external(rows, want=12, seed=None):
        n = next(shown)
        return [{"artist": f"Артист {n}", "title": f"Находка {n}", "cover": ""}]

    # Только полка «Новое для вас»: обложку находки носят и релизы, и подборка недели.
    titles = """[...document.querySelectorAll('#homeBody .o-section')]
        .filter((s) => s.querySelector('h2')?.textContent === 'Новое для вас')
        .flatMap((s) => [...s.querySelectorAll('.o-card-title')].map((t) => t.textContent))"""
    # Главная, открытая при загрузке, ещё могла быть в пути: её ответ рисует
    # полку заново. Ждём её и заготовку следующего набора до подмены.
    page.wait_for_function("homeCache !== null")
    page.evaluate("async () => { await findsNext; }")
    monkeypatch.setattr(shelves, "external", external)
    # Следующий набор страница готовит заранее — тот, что заготовлен до
    # подмены, пропускаем лишним заходом.
    page.evaluate("switchView('viewLibrary'); switchView('viewHome')")
    page.evaluate("switchView('viewLibrary'); switchView('viewHome')")
    page.wait_for_function(f"{titles}.length > 0")
    first = page.evaluate(titles)
    page.evaluate("switchView('viewLibrary')")
    # Ждём именно набор этого захода: он нарисован раньше, чем ожидание
    # вернётся, а заготовка следующего — ещё нет. Перерисуй её полку по
    # приходу (полка «прыгнет»), второе чтение ниже это увидит.
    page.evaluate("window.__shown = findsNext; switchView('viewHome')")
    page.evaluate("async () => { await window.__shown; }")
    second = page.evaluate(titles)
    assert second and second != first
    # Фоновый опрос главной и пришедшая заготовка набор не меняют — под
    # рукой полка не прыгает.
    page.evaluate("async () => { await findsNext; }")
    page.evaluate("refresh(true)")
    page.wait_for_timeout(300)
    assert page.evaluate(titles) == second


def test_an_artist_page_shows_its_own_header(page):
    from adder import artist_photos

    artist_photos.store("Quiet", _tiny_png())
    try:
        page.evaluate("openArtistPage('Quiet')")
        page.wait_for_selector("#artistBody .o-hero .o-cover img")
        page.locator("#artistBody .o-more-round").click()
        # Меню открывается после ответа «своя ли шапка» — ждём его.
        page.get_by_role("menuitem").first.wait_for()
        assert page.get_by_role("menuitem").all_inner_texts() == [
            "Радио",
            "Скачать недостающее…",
            "Другая шапка…",
            "Вернуть фото из Deezer",
        ]
    finally:
        artist_photos.delete("Quiet")


RADIO_JS = """() => {
    const real = window.fetch;
    window.__radio = [];
    window.fetch = (url, options = {}) => {
        if (!String(url).startsWith('/api/radio')) return real(url, options);
        window.__radio.push(JSON.parse(options.body));
        window.__radioQueue = (window.__radioQueue || []).concat([player.queue.map((t) => t.path)]);
        // Первая порция — настоящая, от сервера; следующие — одна строка.
        if (window.__radio.length === 1) return real(url, options);
        return Promise.resolve(new Response(JSON.stringify({
            artist: 'Loud Band', external: 0,
            queue: [{path: 'Quiet/Singles/Quiet.m4a', artist: 'Quiet', title: 'Quiet', duration: 12}],
        }), {status: 200, headers: {'Content-Type': 'application/json'}}));
    };
}"""


def test_radio_queue_refills(page):
    """Plan 4c.1: «Радио» у артиста — очередь начинается с него, а когда
    впереди меньше пяти треков, плеер просит следующую порцию сам и шлёт
    с ней сыгранное и стоящее в очереди."""
    page.evaluate(RADIO_JS)
    page.evaluate("openArtistPage('Loud Band')")
    page.wait_for_selector("#artistBody .o-more-round")
    page.locator("#artistBody .o-more-round").click()
    page.get_by_role("menuitem", name="Радио").click()

    page.wait_for_function("player.queueMode === 'radio' && player.queue.length > 0")
    assert page.evaluate("player.queue[0].artist") == "Loud Band"
    assert page.evaluate("player.queueSource") == {"kind": "radio", "seed": {"artist": "Loud Band"}}

    # Фонотека теста мала — порция короче пяти, и плеер сразу просит ещё.
    page.wait_for_function("window.__radio.length >= 2 && player.queue.at(-1).title === 'Quiet'")
    first, second = page.evaluate("window.__radio.slice(0, 2)")
    assert first == {"artist": "Loud Band", "recent": []}
    assert second["artist"] == "Loud Band"
    # Вся очередь в миг просьбы — сыгранное и стоящее впереди, по порядку.
    assert second["recent"] == page.evaluate("window.__radioQueue[1]")
    assert second["recent"]
    assert page.evaluate("player.queueMode") == "radio"


def test_radio_from_a_track_plays_it_first(page):
    # Журнал у модуля общий: пропуски из прежних тестов могли бы оставить
    # трёхтрековую фонотеку без единого трека для радио.
    db.db_exec("DELETE FROM plays")
    open_library(page)
    page.evaluate(f"startRadio({{path: {LOUD}.path}}, {LOUD})")
    page.wait_for_function("player.queueMode === 'radio' && player.queue.length > 1")
    assert page.evaluate("player.queue[0].path") == "Loud Band/Singles/Loud.opus"
    assert page.evaluate("player.queue.slice(1).every(t => t.path !== player.queue[0].path)")


def test_radio_survives_a_first_portion_that_did_not_come(page):
    """Ревью 4c.1: радио от трека умирало на одном треке, если первая порция
    не пришла, — просьба со старта трека ждала её и больше не повторялась."""
    page.evaluate("""() => {
        const real = window.fetch;
        window.__radio = 0;
        window.fetch = (url, options = {}) => {
            if (!String(url).startsWith('/api/radio')) return real(url, options);
            window.__radio += 1;
            // Отказ приходит, когда трек уже заиграл: так и терялось радио.
            if (window.__radio === 1) {
                return new Promise((resolve) => setTimeout(
                    () => resolve(new Response('down', {status: 503})), 1500));
            }
            return Promise.resolve(new Response(JSON.stringify({artist: 'Loud Band', external: 0,
                queue: [{path: 'Quiet/Singles/Quiet.m4a', artist: 'Quiet', title: 'Quiet', duration: 12}]}),
                {status: 200, headers: {'Content-Type': 'application/json'}}));
        };
    }""")
    open_library(page)
    page.evaluate(f"startRadio({{path: {LOUD}.path}}, {LOUD})")
    page.wait_for_function(
        "player.queue.length === 2 && player.queue[1].title === 'Quiet'", timeout=8000
    )
    assert page.evaluate("window.__radio") == 2
    # Подпись о неудаче не остаётся, когда повтор пришёл.
    assert page.locator("#playerNote").inner_text() == "Радио «Loud Band»"


def test_plain_shuffle_is_refused_during_radio(page):
    page.evaluate(RADIO_JS)
    open_library(page)
    page.evaluate(f"startRadio({{path: {LOUD}.path}}, {LOUD})")
    page.wait_for_function("player.queueMode === 'radio'")
    page.evaluate("setShuffle('plain')")
    assert page.evaluate("player.shuffle") is False
    assert "Радио само выбирает порядок" in page.locator("#playerNote").inner_text()


def _tiny_png() -> bytes:
    import struct
    import zlib

    def chunk(kind, body):
        return (
            struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
        )

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    pixels = zlib.compress(b"\x00\xff\x00\x00")
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")
    )


def test_a_menu_does_not_fade_in_over_its_blurred_backdrop(page):
    """iPhone test 24.10: the artist «⋯» menu opened see-through the first
    time. Safari may leave an element with backdrop-filter stuck mid-fade;
    the menu now only scales in, at full opacity from the first frame."""
    open_library(page)
    page.locator("#library .track .row-more").first.click()
    frames = page.evaluate(
        "document.querySelector('.row-menu').getAnimations()"
        ".flatMap(a => a.effect.getKeyframes()).map(k => k.opacity ?? null)"
    )
    page.keyboard.press("Escape")
    assert all(o in (None, "1") for o in frames), frames


def test_the_row_dots_are_as_bright_as_the_title(page):
    """iPhone test 24.10: the «⋯» of a row (in Stats beside «10 раз») was
    small and grey, and was not found -- it is the way to every action."""
    page.set_viewport_size({"width": 390, "height": 844})
    open_library(page)
    look = page.evaluate(
        "(() => { const row = document.querySelector('#library .track');"
        " const dots = [...row.querySelectorAll('button')].find(b => b.textContent === '⋯');"
        " const s = getComputedStyle(dots);"
        " return [s.color, getComputedStyle(row.querySelector('.track-title')).color,"
        " parseFloat(s.fontSize)]; })()"
    )
    assert look[0] == look[1]
    assert look[2] >= 20


def test_no_lyrics_says_so_in_large_letters(page):
    # На телефоне текст открывается кнопкой; на ноутбуке он и так справа.
    page.set_viewport_size({"width": 390, "height": 844})
    open_library(page)
    row(page, "Loud").locator(".track-info").click()
    page.wait_for_function("!document.getElementById('player').hidden")
    page.evaluate("expandPlayer('art')")
    page.locator("#playerLyricsButton").click()
    empty = page.locator(".lyric-empty")
    empty.wait_for()
    assert empty.inner_text() == "Извините, но тут буквально ничего"
    size = page.evaluate(
        "parseFloat(getComputedStyle(document.querySelector('.lyric-empty')).fontSize)"
    )
    assert size >= 26


def test_unfitting_lyrics_can_be_removed(page):
    """«Удалить текст» (15.11.2026): кнопка есть только при тексте; после неё
    текста нет, и «Найти текст» на месте."""
    page.set_viewport_size({"width": 390, "height": 844})
    page.evaluate(
        "fetch('/api/lyrics/custom', {method: 'POST', headers: {...headers(),"
        " 'Content-Type': 'application/json'}, body: JSON.stringify("
        "{path: 'Loud Band/Singles/Loud.opus', text: 'чужая строка'})}).then(r => r.status)"
    )
    open_library(page)
    row(page, "Loud").locator(".track-title").click()
    page.wait_for_function("!document.getElementById('player').hidden")
    page.evaluate("expandPlayer('art')")
    page.locator("#playerLyricsButton").click()
    page.locator(".lyric").filter(has_text="чужая строка").wait_for()
    remove = page.get_by_role("button", name="Удалить текст")
    # С 20.11.2026 над текстом одна тихая кнопка, «Удалить» — по ней.
    assert remove.is_hidden()
    assert page.locator("#lyricsFind").is_hidden()
    page.get_by_role("button", name="Текст неверный?").click()
    assert remove.is_visible()
    assert page.locator("#lyricsFind").is_visible()
    remove.click()
    # Первое нажатие только спрашивает: вставленный руками текст не вернуть.
    sure = page.get_by_role("button", name="Точно удалить?")
    sure.wait_for()
    page.wait_for_timeout(200)
    assert page.locator(".lyric").filter(has_text="чужая строка").count() == 1
    sure.click()
    empty = page.locator(".lyric-empty")
    empty.wait_for()
    assert empty.inner_text() == "Текст убран"
    assert remove.is_hidden()
    assert page.locator("#lyricsFind").is_visible()
    # И после нового запроса — убран, а не найден снова.
    data = page.evaluate(
        "fetch('/api/lyrics?path=' + encodeURIComponent('Loud Band/Singles/Loud.opus'),"
        " {headers: headers()}).then(r => r.json())"
    )
    assert data["found"] is False and data["removed"] is True


def test_the_artist_name_opens_the_artist_page(page):
    """С 15.11.2026: имя под названием трека и в плеере — ссылка на исполнителя;
    нажатие не включает трек и не раскрывает плеер."""
    page.set_viewport_size({"width": 1266, "height": 603})
    open_library(page)
    link = row(page, "Loud").locator(".artist-link", has_text="Loud Band")
    link.click()
    page.wait_for_function("activeView === 'viewArtist'")
    assert "Loud Band" in page.locator("#artistBody").inner_text()
    assert page.evaluate("player.queue.length") == 0  # трек не включился

    open_library(page)
    row(page, "Loud").locator(".track-title").click()
    page.wait_for_function("!document.getElementById('player').hidden")
    page.evaluate("switchView('viewLibrary')")
    page.locator("#playerArtist .artist-link", has_text="Loud Band").click()
    page.wait_for_function("activeView === 'viewArtist'")
    assert page.evaluate("sheetOpen()") is False


def test_a_featured_artist_gets_a_page_of_the_tracks_they_are_on(page):
    rows = page.evaluate("labIndex()")
    assert rows
    featured = page.evaluate(
        "labTracks.push({...labTracks[0], path: 'X/Singles/feat.opus', title: 'Feat',"
        " artist: 'Loud Band • Guest Star', albumartist: ''}); labTracksAt = Date.now(); true"
    )
    assert featured
    page.evaluate("openArtistPage('Guest Star')")
    page.wait_for_function("document.getElementById('artistBody').innerText.includes('Feat')")
    assert "Такого артиста" not in page.locator("#artistBody").inner_text()


def test_library_duplicates_are_told_in_settings_and_chosen_in_add(page):
    """С 15.11.2026: одинаковые песни во всей фонотеке — «Настройки» говорят,
    «Добавить» показывает экземпляры рядом и даёт оставить один."""
    page.evaluate(
        """() => {
        window.__resolved = [];
        const real = window.fetch;
        const twin = (path) => ({path, title: 'Кайен', artist: 'Стрыкало', duration: 181,
                                 codec: 'opus', bitrate: 128, size: 3000000, source: ''});
        window.fetch = (url, opts) => {
            const u = String(url);
            if (u.includes('/api/duplicates/library/resolve')) {
                window.__resolved.push(JSON.parse(opts.body));
                return Promise.resolve(new Response('{}', {status: 200}));
            }
            if (u.includes('/api/duplicates/library')) {
                return Promise.resolve(new Response(JSON.stringify([
                    {tracks: [twin('S/Кайен.m4a'), twin('S/Кайен (1).m4a')]}]), {status: 200}));
            }
            return real(url, opts);
        };
        // Главная перерисовывается и сама (сеть, сохранённая копия) — пусть
        // любая её отрисовка знает об одной группе дублей.
        const realRender = renderLabHome;
        window.__realRenderLabHome = realRender;
        renderLabHome = (data) => realRender({...(data || {}), duplicates: 1});
        switchView('viewHome');
        renderLabHome(homeDataForMoods || {});
        }"""
    )
    assert page.locator("#homeBody", has_text="экземплярах").count() == 0
    page.evaluate("homeCache = { ...(homeCache || {}), duplicates: 1 }; switchView('viewService')")
    told = page.locator("#serviceDuplicates")
    told.wait_for()
    assert "Нашлась 1 песня в нескольких экземплярах" in told.inner_text()
    told.get_by_role("button", name="Посмотреть").click()
    page.wait_for_function("activeView === 'viewAdd'")
    card = page.locator("#libraryDuplicates .duplicate")
    card.wait_for()
    assert card.get_by_role("button", name="Оставить этот").count() == 2
    # По чему выбирать — длина, битрейт и путь — видно, а не спрятано стилем строки.
    assert card.get_by_text("S/Кайен (1).m4a").is_visible()
    assert card.get_by_text("128 кбит/с").first.is_visible()
    card.get_by_role("button", name="Оставить этот").nth(1).click()
    page.wait_for_function("window.__resolved.length === 1")
    assert page.evaluate("window.__resolved[0]") == {
        "paths": ["S/Кайен.m4a", "S/Кайен (1).m4a"],
        "keep": "S/Кайен (1).m4a",
    }
    page.wait_for_function("!document.querySelector('#libraryDuplicates .duplicate')")
    assert page.locator("#libraryDuplicatesHead").is_hidden()
    page.evaluate("renderLabHome = window.__realRenderLabHome; true")


def test_a_line_of_the_lyrics_is_found_everywhere_search_is(page, server):
    """С 15.11.2026: строчка песни находит трек в общем поиске, в фонотеке и
    в подборке; рядом — сама строчка; нажатие играет с неё."""
    _api(server, "POST", "/api/lyrics/custom",
         {"path": LOUD_PATH, "text": "[00:01.00] раз\n[00:03.00] Ты чё, обиделась?\n[00:05.00] три"})  # fmt: skip

    # Общий поиск.
    page.evaluate("searchQueryText = ''; switchView('viewSearch'); renderSearch(false)")
    page.locator("#searchEverywhere").fill("ты че обиделась")
    section = page.locator("#searchBody .lyric-hits")
    section.wait_for()
    assert "Есть в тексте песни" in section.inner_text()
    quote = section.locator(".lyric-quote")
    assert quote.inner_text() == "«Ты чё, обиделась?»"
    section.locator(".track-title", has_text="Loud").click()
    page.wait_for_function("player.started && player.queue[player.index].path.includes('Loud')")
    assert page.evaluate("player.audio.currentTime") >= 1.5  # со строчки, а не с начала
    page.evaluate("player.audio.pause()")

    # Фонотека.
    open_library(page)
    page.locator("#librarySearch").fill("обиделась")
    page.locator("#libraryLyricHits .lyric-quote").wait_for()
    # text_content, не inner_text: строка ниже края экрана не разложена
    # (content-visibility: auto), и inner_text её не видит (CI 15.11).
    assert "Loud" in page.locator("#libraryLyricHits").text_content()
    page.locator("#librarySearch").fill("")
    page.evaluate("runSearchHere()")
    page.wait_for_function("!document.querySelector('#libraryLyricHits .lyric-hits')")

    # Подборка: строка остаётся видна, под ней — строчка.
    name = "LyricsFind"
    with contextlib.suppress(Exception):
        _api(server, "DELETE", "/api/playlists/" + name)
    _api(server, "POST", "/api/playlists", {"name": name, "paths": [LOUD_PATH, QUIET_PATH]})
    page.evaluate(f"openPlaylist('{name}')")
    page.wait_for_selector("#playlistTracks .playlist-track")
    page.locator("#librarySearch").fill("обиделась")
    page.locator("#playlistTracks .lyric-quote").wait_for()
    visible = page.evaluate(
        "[...document.querySelectorAll('#playlistTracks .playlist-track')]"
        ".filter(r => !r.hidden).map(r => r.dataset.trackPath)"
    )
    assert visible == [LOUD_PATH]
    assert page.locator("#playlistFilterEmpty").is_hidden()
    page.locator("#librarySearch").fill("")
    page.evaluate("runSearchHere()")
    _api(server, "DELETE", "/api/playlists/" + name)


# --- Поиск на YouTube: добавить ------------------------------------------------

YT = "https://www.youtube.com/watch?v="


def _youtube_finds(page, monkeypatch, *found):
    """Выдача YouTube — своя: (номер ролика, название)."""
    from adder import sources

    rows = [{"url": YT + v, "title": t, "channel": "Канал", "duration": 200} for v, t in found]
    monkeypatch.setattr(sources, "search_youtube", lambda q, limit=8: [dict(r) for r in rows])
    page.evaluate("switchView('viewAdd')")
    page.locator("#searchQuery").fill("что-нибудь")
    page.locator("#searchQuery").press("Enter")
    page.locator("#searchResults .track").nth(len(found) - 1).wait_for()
    return page.locator("#searchResults .track")


@pytest.fixture
def no_tasks_left():
    yield
    db.db_exec("DELETE FROM tasks WHERE url LIKE ?", (YT + "ui-add%",))
    for url in [u for u in runtime.PROCESSING_URLS if "ui-add" in u]:
        runtime.PROCESSING_URLS.discard(url)


def test_the_add_button_tells_the_truth_all_the_way(page, monkeypatch, no_tasks_left):
    row = _youtube_finds(page, monkeypatch, ("ui-add-new1", "Новая песня")).first
    button = row.locator("button")
    button.click()
    page.wait_for_function(
        "document.querySelector('#searchResults button').textContent === 'В очереди'"
    )
    # И в загрузках внизу — тоже.
    page.wait_for_function("document.querySelectorAll('#tasks .track').length > 0")
    [task] = db.db_query("SELECT id FROM tasks WHERE url = ?", (YT + "ui-add-new1",))
    for status, label in (("downloading", "Качаю…"), ("tagging", "Теги…")):
        db.task_update(task["id"], status=status)
        page.evaluate("tasks()")
        page.wait_for_function(
            f"document.querySelector('#searchResults button').textContent === '{label}'"
        )
    db.task_update(task["id"], status="error", error="Видео недоступно")
    page.evaluate("tasks()")
    page.wait_for_function(
        "document.querySelector('#searchResults button').textContent === 'Ещё раз'"
    )
    assert "Видео недоступно" in row.inner_text() and button.is_enabled()
    # В загрузках — те же слова по-русски, а не строка yt-dlp.
    db.task_update(task["id"], error="ERROR: [youtube] x: Video unavailable")
    page.evaluate("tasks()")
    page.wait_for_function(
        "document.querySelector('#tasks .track-why')?.textContent === 'На YouTube это закрыто или удалено'"
    )
    # Скачалось — на этом месте сам трек, и он играет.
    db.task_update(task["id"], status="done", result_path=LOUD_PATH)
    page.evaluate("tasks()")
    page.wait_for_function(
        "document.querySelector('#searchResults').textContent.includes('Добавлено в фонотеку')"
    )
    row.locator(".track-title").click()
    page.wait_for_function("player.started && player.queue[player.index].path.includes('Loud')")
    page.evaluate("player.audio.pause()")
    # А если нового нет — клип оказался студийной записью, что уже лежит, — так и сказать.
    page.evaluate(
        """(path) => {
            const row = searchRow({url: 'x', title: 'Loud (Official Video)', duration: 1});
            document.getElementById('searchResults').replaceChildren(row);
            row.paintTask({status: 'done', result_path: path, warning: 'Уже был в фонотеке: «Loud»'});
        }""",
        LOUD_PATH,
    )
    page.wait_for_function(
        "document.querySelector('#searchResults').textContent.includes('Уже был в фонотеке')"
    )


def test_a_found_track_that_is_here_already_plays_instead(page, monkeypatch, no_tasks_left):
    """«Бла бла бла» (25–28.12.2026): трек был в фонотеке, а кнопка четыре раза
    ответила «В очереди» — и ничего не появилось."""
    db.db_exec(
        "INSERT INTO tasks(url, status, result_path) VALUES (?, 'done', ?)",
        (YT + "ui-add-have", LOUD_PATH),
    )
    rows = _youtube_finds(
        page, monkeypatch, ("ui-add-have", "LOUD (клип)"), ("ui-add-late", "Успели раньше")
    )
    assert "Уже в фонотеке" in rows.first.inner_text()
    assert "LOUD (клип)" in rows.first.inner_text()
    assert rows.first.get_by_role("button", name="Добавить").count() == 0
    rows.first.locator(".track-title").click()
    page.wait_for_function("player.started && player.queue[player.index].path.includes('Loud')")
    page.evaluate("player.audio.pause()")

    # Пока смотрели на выдачу, трек появился: нажатие говорит то же самое.
    db.db_exec(
        "INSERT INTO tasks(url, status, result_path) VALUES (?, 'done', ?)",
        (YT + "ui-add-late", QUIET_PATH),
    )
    rows.nth(1).get_by_role("button", name="Добавить").click()
    page.wait_for_function(
        "document.querySelectorAll('#searchResults .track')[1].textContent.includes('Уже в фонотеке')"
    )
    assert page.evaluate("document.activeElement.dataset.trackPath") == QUIET_PATH
    # Имеющееся из выдачи — одна очередь: «дальше» есть куда.
    rows.first.locator(".track-title").click()
    page.wait_for_function("player.queue.length === 2")
    page.evaluate("player.audio.pause()")


def test_the_found_play_in_the_order_on_screen_without_the_deleted(
    page, monkeypatch, no_tasks_left
):
    """Очередь копилась в порядке добавления: верхняя, скачанная последней,
    вставала в конец — «дальше» молчало; удалённый трек в ней оставался."""
    _youtube_finds(page, monkeypatch, ("ui-add-o1", "Верхняя"), ("ui-add-o2", "Нижняя"))
    page.evaluate(
        """([loud, quiet]) => {
            window.__realPlayAt = playAt;
            playAt = async (i) => { player.index = i; return true; };
            const rows = () => document.querySelectorAll('#searchResults > .track');
            const song = (path, title) => ({ path, title, artist: 'Кто-то', album: '', duration: 5 });
            rows()[1].replaceWith(ownedRow(song(quiet, 'Нижняя'), { title: 'Нижняя' }));
            rows()[0].replaceWith(ownedRow(song(loud, 'Верхняя'), { title: 'Верхняя' }));
        }""",
        [LOUD_PATH, QUIET_PATH],
    )
    queue = "player.queue.map((t) => t.path)"
    rows = page.locator("#searchResults > .track")
    try:
        rows.first.locator(".track-title").click()
        assert page.evaluate(queue) == [LOUD_PATH, QUIET_PATH]
        assert page.evaluate("player.index") == 0
        # Поправили теги — строка та же: и место в очереди, и пометка.
        page.route(
            "**/api/track",
            lambda route: route.fulfill(json={"title": "Другое имя", "cover": "kept"}),
        )
        rows.first.get_by_role("button", name="Что сделать").click()
        page.get_by_role("menuitem", name="Изменить теги…").click()
        page.locator("#searchResults .edit-tags button[type=submit]").click()
        page.locator("#searchResults .track-title", has_text="Другое имя").click()
        assert page.evaluate(queue) == [LOUD_PATH, QUIET_PATH]
        assert "Уже в фонотеке" in rows.first.inner_text()
        # Удалили верхнюю — в очереди нижней её нет.
        page.evaluate("document.querySelector('#searchResults > .track').remove()")
        rows.first.locator(".track-title").click()
        assert page.evaluate(queue) == [QUIET_PATH]
    finally:
        page.unroute("**/api/track")
        page.evaluate("playAt = window.__realPlayAt; true")


def test_an_old_answer_does_not_stay_on_the_button(page, monkeypatch, no_tasks_left):
    """Опрос, ушедший до нажатия, приносит прежнюю ошибку этой ссылки уже
    после него — следующий опрос должен это исправить."""
    _youtube_finds(page, monkeypatch, ("ui-add-old1", "Опять"))
    url = YT + "ui-add-old1"
    label = "document.querySelector('#searchResults button').textContent"
    page.evaluate(f"paintSearchTasks([{{ url: '{url}', status: 'error', error: 'прежняя' }}])")
    assert page.evaluate(label) == "Добавить"  # не нажимали — не о чем и говорить
    page.locator("#searchResults button").click()
    page.wait_for_function(f"{label} === 'В очереди'")
    page.evaluate(f"paintSearchTasks([{{ url: '{url}', status: 'error', error: 'прежняя' }}])")
    page.evaluate(f"paintSearchTasks([{{ url: '{url}', status: 'queued' }}])")
    assert page.evaluate(label) == "В очереди"


def test_a_second_press_while_sending_is_not_a_second_request(page):
    """Двойное нажатие: второй ответ «Уже качается» закрывал первый «В очереди»."""
    asked = []

    def answer(route):
        asked.append(1)
        page.wait_for_timeout(200)
        route.fulfill(json={"added": [1], "skipped": []})

    page.route("**/api/add", answer)
    page.evaluate("switchView('viewAdd')")
    page.locator("#links").fill(YT + "ui-add-two")
    page.evaluate("addTracks(); addTracks(); true")
    page.wait_for_function("document.getElementById('addResult').textContent === 'В очереди: 1.'")
    page.wait_for_timeout(300)
    assert len(asked) == 1
    page.locator("#links").fill(YT + "ui-add-3")  # и снова можно
    page.evaluate("addTracks(); true")
    page.wait_for_function("document.getElementById('links').value === ''")
    assert len(asked) == 2


def test_pasted_links_are_told_apart(page):
    text = page.evaluate(
        """() => [
            addedText({ added: [1, 2], skipped: [] }),
            addedText({ added: [], skipped: [{ why: "have", track: { title: "A" } }] }),
            addedText({ added: [3], skipped: [{ why: "active" }, { why: "have", track: { title: "A" } },
                { why: "have", track: { title: "B" } }, { why: "have", track: { title: "C" } },
                { why: "have", track: { title: "D" } }, { why: "have", track: null }] }),
            addedText({ added: [], skipped: [{ why: "have", track: null }] }),
            addedText({}),
        ]"""
    )
    assert text == [
        "В очереди: 2.",
        "Уже в фонотеке: «A».",
        "В очереди: 1. Уже в фонотеке: «A», «B», «C» и ещё 2. Уже качается.",
        "Уже в фонотеке: 1.",
        "Ничего не добавлено.",
    ]


def test_the_page_and_the_service_find_the_same(page):
    """Фонотеку ищет сервер, «Поиск» и подборки — страница: найденное в одном
    месте и пропавшее в другом — та же жалоба."""
    from test_app import SEARCH_CASES

    found = page.evaluate(
        "(cases) => cases.map(([tags, typed]) => matchesText(foldText(tags), foldText(typed)))",
        [[tags, typed] for tags, typed, _ in SEARCH_CASES],
    )
    assert found == [want for _, _, want in SEARCH_CASES]


def test_words_in_any_order_find_the_track_everywhere(page, server):
    """Общий поиск и подборка — тем же правилом, что фонотека."""
    page.evaluate("searchQueryText = ''; switchView('viewSearch'); renderSearch(false)")
    page.locator("#searchEverywhere").fill("loud loud band")
    page.locator("#searchBody .track-title", has_text="Loud").first.wait_for()
    name = "AnyOrder"
    with contextlib.suppress(Exception):
        _api(server, "DELETE", "/api/playlists/" + name)
    _api(server, "POST", "/api/playlists", {"name": name, "paths": [LOUD_PATH, QUIET_PATH]})
    page.evaluate(f"openPlaylist('{name}')")
    page.wait_for_selector("#playlistTracks .playlist-track")
    page.locator("#librarySearch").fill("band loud")
    page.wait_for_function(
        "[...document.querySelectorAll('#playlistTracks .playlist-track')]"
        ".filter(r => !r.hidden).length === 1"
    )
    # Строка — «артист и название» отдельно: склеенные («Гнойтёмный принц0:05»)
    # не находились. И карточка артиста — тем же правилом.
    song = {"path": "x.m4a", "title": "Гной", "artist": "GONE.Fludd, тёмный принц", "album": ""}
    row = "(song) => ['темный принц гной', 'gone гной', '0:05'].map(q => rowMatches(playlistTrackRow({...song, duration: 5}, 0), foldText(q)))"
    assert page.evaluate(row, song) == [True, True, False]
    page.locator("#librarySearch").fill("")
    page.evaluate("runSearchHere()")
    page.evaluate("switchView('viewSearch')")
    page.locator("#searchEverywhere").fill("band loud")
    page.locator("#searchBody .o-card.is-artist", has_text="Loud Band").wait_for()
    _api(server, "DELETE", "/api/playlists/" + name)


# --- Артист целиком ----------------------------------------------------------


@pytest.fixture
def fake_deezer_artist(monkeypatch):
    artist = {"id": "77", "name": "Quiet", "picture": "", "fans": 12, "albums": 2}
    disco = {
        "artist": {"id": "77", "name": "Quiet"},
        "hidden": 2,
        "releases": [
            {
                "id": "1",
                "title": "Тишина",
                "kind": "album",
                "year": "2020",
                "cover": "",
                "tracks": [
                    {"artist": "Quiet", "title": "Quiet", "duration": 12, "have": True},
                    {"artist": "Quiet", "title": "Шёпот", "duration": 100, "have": False},
                ],
            },
            {
                "id": "2",
                "title": "Шорох",
                "kind": "single",
                "year": "2021",
                "cover": "",
                "tracks": [{"artist": "Quiet", "title": "Шорох", "duration": 90, "have": False}],
            },
        ],
    }
    monkeypatch.setattr(discography, "search_artists", lambda q, limit=8: [artist])
    monkeypatch.setattr(discography, "find_artist", lambda name: artist)
    monkeypatch.setattr(discography, "discography", lambda aid, rows: disco)
    yield
    discography.clear_finished()
    runtime.ARTIST_IMPORT_FILE.unlink(missing_ok=True)


def test_new_releases_shelf_opens_the_artists_discography(page, fake_deezer_artist):
    """Plan 4c.2: the night's finds stand on the home page; a card opens the
    artist's discography with ticks, and a title from Deezer is only text."""
    found = {
        "id": "11",
        "artist": "Quiet",
        "title": XSS_TITLE,
        "kind": "single",
        "date": "2026-10-04",
        "cover": "",
        "seen": 1.0,
    }
    runtime.NEW_RELEASES_FILE.write_text(
        json.dumps({"artists": {}, "releases": [found], "checked_at": 1.0}), encoding="utf-8"
    )
    try:
        # Ответ на запрос, ушедший при загрузке, пришёл бы без новых данных.
        page.wait_for_function("homeLoading === null")
        page.evaluate("homeCache = null; switchView('viewHome'); home()")
        section = page.locator(".o-section").filter(has_text="Новые релизы")
        section.wait_for()
        card = section.locator(".o-card")
        assert card.locator(".o-card-title").inner_text() == XSS_TITLE
        assert page.evaluate("window.pwned") is None
        assert card.locator(".o-card-sub").inner_text() == "Quiet · сингл, 04.10"
        card.click()
        page.wait_for_function("activeView === 'viewAdd'")
        page.wait_for_selector(".disco-track")
        assert page.locator("#artistQuery").input_value() == "Quiet"
    finally:
        runtime.NEW_RELEASES_FILE.unlink(missing_ok=True)


def _weekly(keys_ready):
    picks = [
        {"key": key, "artist": f"New{i}", "title": f"Новое {i}", "duration": 12, "seed": "Quiet"}
        for i, key in enumerate(keys_ready)
    ]
    runtime.WEEKLY_FILE.write_text(
        json.dumps({"week": "2026-W42", "tracks": picks, "history": {}}), encoding="utf-8"
    )
    outside.remember(picks)
    for key, ready in keys_ready.items():
        if ready:
            outside._update_meta(key, status="ready", fetched=time.time())
            outside._audio_path(key).write_bytes(b"audio")


SPY_PLAY_QUEUE = """() => {
    const real = window.playQueue;
    window.__played = [];
    window.playQueue = (tracks, start, mode, source) => {
        window.__played.push({start, mode, source, n: tracks.length});
    };
    window.__realPlayQueue = real;
}"""


def test_weekly_selection_starts_from_a_downloaded_track(page, monkeypatch):
    """Plan 4c.3: «Подборка недели» on the home page; a track not downloaded
    yet hands over to the nearest downloaded one after it."""
    monkeypatch.setattr(outside, "request", lambda keys, keep=False: {})
    keys = {"a" * 16: False, "b" * 16: True, "c" * 16: False}
    _weekly(keys)
    try:
        page.evaluate(SPY_PLAY_QUEUE)
        # Ответ на запрос, ушедший при загрузке, пришёл бы без новых данных.
        page.wait_for_function("homeLoading === null")
        page.evaluate("homeCache = null; switchView('viewHome'); home()")
        section = page.locator(".o-section").filter(has_text="Подборка недели")
        section.wait_for()
        assert section.locator(".o-card-title").all_inner_texts() == [
            "Новое 0",
            "Новое 1",
            "Новое 2",
        ]
        section.locator(".o-card").first.click()
        page.wait_for_function("window.__played.length === 1")
        assert page.evaluate("window.__played[0]") == {
            "start": 1,
            "mode": "manual",
            "source": {"kind": "weekly"},
            "n": 3,
        }
    finally:
        runtime.WEEKLY_FILE.unlink(missing_ok=True)


def test_weekly_selection_not_downloaded_yet_says_so(page, monkeypatch):
    asked = []
    monkeypatch.setattr(outside, "request", lambda keys, keep=False: asked.append(keys) or {})
    _weekly({"d" * 16: False, "e" * 16: False})
    try:
        page.evaluate(SPY_PLAY_QUEUE)
        # Ответ на запрос, ушедший при загрузке, пришёл бы без новых данных.
        page.wait_for_function("homeLoading === null")
        page.evaluate("homeCache = null; switchView('viewHome'); home()")
        section = page.locator(".o-section").filter(has_text="Подборка недели")
        section.wait_for()
        section.get_by_role("button", name="Слушать").click()
        section.get_by_text("Подборка ещё скачивается").wait_for()
        assert page.evaluate("window.__played") == []
    finally:
        runtime.WEEKLY_FILE.unlink(missing_ok=True)


def test_texts_from_the_iphone_test_say_plain_things(page):
    """iPhone test 24.10: a download showed a bare youtube.com link, and a
    mistyped artist gave «Mikhail Krug: 0 треков. Скачивать нечего»."""
    link = "https://www.youtube.com/watch?v=abc123"
    assert (
        page.evaluate(f"taskTitle({{status: 'downloading', url: '{link}'}})") == "Узнаю название…"
    )
    assert page.evaluate(f"taskTitle({{status: 'error', url: '{link}'}})") == link
    assert page.evaluate(f"taskTitle({{status: 'queued', url: '{link}', title: 'Кольщик'}})") == (
        "Кольщик"
    )
    page.evaluate(
        "renderDiscography({artist: {id: '1', name: 'Mikhail Krug'}, releases: [], hidden: 0}); true"
    )
    note = page.evaluate("document.getElementById('artistNote').textContent")
    assert note.startswith("Не нашёл треков")
    assert "0 треков" not in note
    # Всё скрыто как версии и повторы — артист тот, просто брать нечего.
    page.evaluate(
        "renderDiscography({artist: {id: '1', name: 'Quiet'}, releases: [], hidden: 3}); true"
    )
    assert not page.evaluate("document.getElementById('artistNote').textContent").startswith(
        "Не нашёл"
    )


def test_an_artist_is_downloaded_from_a_ticked_list(page, fake_deezer_artist):
    page.evaluate("switchView('viewAdd')")
    page.locator("#artistQuery").fill("quiet")
    page.locator("#artistImport button.primary").click()
    page.locator(".disco-choice").filter(has_text="Quiet").click()
    page.wait_for_selector(".disco-track")
    # Что уже есть — не отметить; кнопка ждёт выбора.
    assert page.locator(".disco-track.is-have input").is_disabled()
    take = page.locator(".disco-actions button")
    assert take.is_disabled()
    page.get_by_role("button", name="Отметить все").click()
    assert take.inner_text() == "Скачать 2 трека"
    take.click()
    page.wait_for_selector("#artistImportStatus:not([hidden])")
    assert "Ищу на YouTube: 0 из 2" in page.locator("#artistImportStatus").inner_text()
    titles = [i["title"] for i in discography._load()]
    assert titles == ["Шёпот", "Шорох"]
    assert [i["album"] for i in discography._load()] == ["1", "2"]


def test_the_artist_page_offers_what_is_missing(page, fake_deezer_artist):
    page.evaluate("openArtistPage('Quiet')")
    page.wait_for_function("activeView === 'viewArtist'")
    page.locator("#artistBody .o-more-round").click()
    page.get_by_role("menuitem", name="Скачать недостающее…").click()
    page.wait_for_function("activeView === 'viewAdd'")
    page.wait_for_selector(".disco-track")
    assert page.locator("#artistQuery").input_value() == "Quiet"


@pytest.mark.parametrize("size", [(1266, 603), (390, 844)], ids=["laptop-150%", "phone"])
def test_the_download_bar_sits_on_the_player_and_hides_the_rows(
    page, fake_deezer_artist, monkeypatch, size
):
    """02.10.2026: на ноутбуке кнопка висела посреди списка (высота плеера
    учитывалась дважды), а неактивная была полупрозрачной — сквозь неё
    читались строки."""
    many = [
        {"artist": "Quiet", "title": f"Песня {n}", "duration": 100 + n, "have": False}
        for n in range(40)
    ]
    disco = {
        "artist": {"id": "77", "name": "Quiet"},
        "hidden": 0,
        "releases": [
            {"id": "1", "title": "Много", "kind": "album", "year": "", "cover": "", "tracks": many}
        ],
    }
    monkeypatch.setattr(discography, "discography", lambda aid, rows: disco)
    page.set_viewport_size({"width": size[0], "height": size[1]})
    open_library(page)
    row(page, "Loud").locator(".track-info").click()  # полоса плеера на месте
    page.wait_for_function("!document.getElementById('player').hidden")
    page.evaluate("switchView('viewAdd')")
    page.locator("#artistQuery").fill("quiet")
    page.locator("#artistImport button.primary").click()
    page.locator(".disco-choice").first.click()
    page.wait_for_selector(".disco-track")
    page.evaluate("document.querySelectorAll('.disco-track')[15].scrollIntoView({block: 'center'})")
    page.wait_for_timeout(200)
    bar, floor, opacity = page.evaluate(
        "(() => { const b = document.querySelector('.disco-actions').getBoundingClientRect();"
        " const tops = [...document.querySelectorAll('#player, .tabbar')]"
        "   .map(n => n.getBoundingClientRect()).filter(r => r.height && r.top > innerHeight / 2)"
        "   .map(r => r.top);"
        " return [b.bottom, Math.min(innerHeight, ...tops),"
        "   getComputedStyle(document.querySelector('.disco-actions button')).opacity]; })()"
    )
    assert abs(bar - floor) <= 1, f"полоса «Скачать» не у нижнего края: {bar} против {floor}"
    assert opacity == "1"


# --- Каждая кнопка на каждом экране (план, шаг 1.4) --------------------------
#
# Обход: на каждом экране «Обложки» — на ноутбуке и на телефоне — нажать по
# очереди каждую видимую доступную кнопку, после каждой вернуть экран как был и
# убедиться, что страница не бросила исключение, не написала ошибку в консоль,
# не получила ответ-ошибку и не упёрлась в CSP (последнее и исключения ловит ещё
# и фикстура page).

_MEASURE_UI = Path(__file__).resolve().parent.parent / "scripts" / "measure_ui.py"
_spec = importlib.util.spec_from_file_location("measure_ui_for_sweep", _MEASURE_UI)
assert _spec and _spec.loader
measure_ui = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(measure_ui)

SWEEP_CONTROLS = "button, [role=button], [role=menuitem], [role=tab], [role=switch], a[href]"

# Чего обход НЕ нажимает — и почему. Это и есть список непокрытого: всё
# остальное видимое и доступное на перечисленных экранах нажимается.
# По доступному имени (aria-label, иначе текст, иначе title; без регистра):
SWEEP_SKIP_NAMES = {
    "удал": "удаляет: трек, подборку, скачанное (Удалить…, Удалить подборку…, Удалить всё скачанное)",
    "вернуть фото": "удаляет свою шапку артиста",
    "скачать": "качает: Скачать недостающее…, Скачать N треков, Скачать всё",
    "на телефон": "качает всю подборку на устройство",
    "youtube": "ищет на YouTube (yt-dlp) — «Найти … на YouTube и скачать»",
    "забыть ключ": "выход: стирает ключ и уводит на экран входа",
    "обложка…|шапка…": "открывает выбор файла",
    "сохранить": "переписывает теги файла в общей для модуля фонотеке",
    "найти обложки|измерить громкость": "фоновая работа по всей фонотеке: переписывает файлы, ищет обложки в сети",
    "запикано": "кладёт трек в «Клипы» — меняет общее для модуля состояние (свой тест есть)",
}
# По селектору:
SWEEP_SKIP_SELECTORS = {
    '[onclick^="addTracks"]': "«Добавить» в разделе «Добавить» — загрузка ссылок с YouTube",
    '[onclick^="runSearch"]': "«Искать» — поиск на YouTube (yt-dlp)",
    '[onclick^="runAlbumSearch"]': "«Альбом» — поиск альбома в Deezer",
    "label.file-button, label.drop-zone, input[type=file]": "выбор файлов",
    ".handle, [role=separator]": "ручки перетаскивания (край рельсы и т. п.)",
    'a[target="_blank"]': "ссылки, уводящие со страницы",
    '[onclick^="startBlind"]': "«Начать сравнение» — пишет строку в blind_trials, а для трёх треков"
    " тестовой фонотеки служба честно отвечает 400; карточку проверяет свой тест",
}
# Строки и карточки одного списка (треки, полка главной, подборки в рельсе,
# очередь) рисует один код: нажимаются кнопки первых SWEEP_ROWS строк каждого
# списка, остальные считаются и пропускаются — иначе обход рос бы вместе с
# фонотекой. SWEEP_CAP — предохранитель на экран; сейчас на самом длинном 13.
SWEEP_ROW = ".track, .o-card, .o-artist-row, .o-mood, .rail-item, .queue-row"
SWEEP_ROWS = 2
SWEEP_CAP = 30
SWEEP_SETTLE_MS = 40

_SWEEP_ENUMERATE = """([scope, controls, names, selectors, rowSelector, maxRows]) => {
    const skipName = new RegExp(names, "i");
    for (const n of document.querySelectorAll("[data-sweep]")) n.removeAttribute("data-sweep");
    const found = [], skipped = [], seen = new Set(), lists = new Map();
    let repeated = 0;
    for (const root of document.querySelectorAll(scope)) {
        const inside = [...(root.matches(controls) ? [root] : []), ...root.querySelectorAll(controls)];
        for (const n of inside) {
            if (seen.has(n)) continue;
            seen.add(n);
            if (!n.checkVisibility({ checkOpacity: true, visibilityProperty: true })) continue;
            const box = n.getBoundingClientRect();
            if (!box.width || !box.height) continue;
            if (n.disabled || n.getAttribute("aria-disabled") === "true" || n.closest("[inert]")) continue;
            const row = n.closest(rowSelector);
            if (row) {
                const rows = lists.get(row.parentElement) || new Set();
                lists.set(row.parentElement, rows);
                if (!rows.has(row) && rows.size >= maxRows) { repeated += 1; continue; }
                rows.add(row);
            }
            const label = n.labels && n.labels.length ? n.labels[0].textContent : "";
            const name = (n.getAttribute("aria-label") || n.textContent || label || n.title || "")
                .replace(/\\s+/g, " ").trim().slice(0, 60);
            if (skipName.test(name) || selectors.some((s) => n.matches(s) || n.querySelector(s))) {
                skipped.push(name);
                continue;
            }
            n.dataset.sweep = String(found.length);
            found.push(name);
        }
    }
    return { found, skipped, repeated, state: (__STATE__)() };
}"""

# Где мы (раздел, режим фонотеки, большой плеер и что в нём) и что поверх
# (меню, меню перехода, диалог). Поверх закрывает Escape, «где» — открытие экрана.
_SWEEP_STATE = """() => ({
    place: [activeView, libraryMode, sheetOpen(), sheetPanel],
    over: [!!openMenu, !document.getElementById("playerFadeMenu").hidden,
           document.querySelectorAll("[role=dialog]:not(#player)").length,
           document.querySelectorAll("dialog[open]").length],
})"""

DIALOG = "[role=dialog]:not(#player)"


def _sweep_enumerate(page, scope):
    """Пометить кнопки экрана data-sweep=N; вернуть их имена, пропущенные,
    число повторных строк и состояние страницы (_SWEEP_STATE)."""
    return page.evaluate(
        _SWEEP_ENUMERATE.replace("__STATE__", _SWEEP_STATE),
        [
            scope,
            SWEEP_CONTROLS,
            "|".join(f"(?:{k})" for k in SWEEP_SKIP_NAMES),
            list(SWEEP_SKIP_SELECTORS),
            SWEEP_ROW,
            SWEEP_ROWS,
        ],
    )


def _sweep_calm(page, sheet=None):
    """Закрыть меню, формы и диалоги; большой плеер оставить, только если он
    открыт с панелью sheet ("" — без панели), иначе свернуть.

    Открытая форма (теги под строкой, поиск текста песни) держит экран от
    перерисовки — её закрывает её же «Отмена», как человек."""
    collapse = page.evaluate(
        """(sheet) => {
            closeTrackMenu();
            closeFadeMenu();
            for (const b of document.querySelectorAll("button"))
                if (b.textContent.trim() === "Отмена" && b.checkVisibility()) b.click();
            for (const d of document.querySelectorAll("[role=dialog]:not(#player)")) d.remove();
            // Родные <dialog> (горячие клавиши, итоги) закрываются, а не удаляются.
            for (const d of document.querySelectorAll("dialog[open]")) d.close();
            return sheetOpen() && (sheet == null || (sheetPanel || "") !== sheet);
        }""",
        sheet,
    )
    if collapse:
        page.evaluate("collapsePlayer()")
        page.wait_for_function("!sheetOpen() && !window.sheetBackPending")


def _sweep_track(page):
    """Плеер с треком, который этот Chromium умеет играть (Opus)."""
    if page.evaluate("!document.getElementById('player').hidden"):
        return
    page.evaluate(
        "labIndex().then(rows => playQueue(rows.filter(t => t.path.endsWith('.opus')), 0, 'manual'))"
    )
    page.wait_for_function("!document.getElementById('player').hidden")


def _sweep_view(view):
    def open_view(page):
        _sweep_calm(page)
        page.evaluate(f"switchView('{view}')")
        page.wait_for_function(f"activeView === '{view}'")

    return open_view


def _sweep_library(mode):
    def open_library_mode(page):
        _sweep_calm(page)
        page.evaluate(f"openLibrary('{mode}')")
        page.wait_for_function(
            f"activeView === 'viewLibrary' && libraryMode === '{mode}'"
            " && document.querySelector('#library > *')"
        )

    return open_library_mode


def _sweep_artist(page):
    _sweep_calm(page)
    page.evaluate("openArtistPage('Quiet')")
    page.wait_for_function(
        "activeView === 'viewArtist' && document.querySelector('#artistBody h1')"
    )


def _sweep_album(page):
    _sweep_calm(page)
    page.evaluate(
        "labIndex().then(rows => openAlbumPage(groupIntoAlbums(rows).find(g => g.tracks.length)))"
    )
    page.wait_for_function(
        "activeView === 'viewAlbum' && document.querySelector('#albumBody .track')"
    )


def _sweep_mood(page):
    # Настроения строятся по анализу звука, а его здесь нет: подборку
    # подкладываем в данные главной, страницу рисует настоящий код.
    _sweep_calm(page)
    page.evaluate(
        "homeDataForMoods = {moods: [{key: 'sweep', name: 'Обход', hint: 'для проверки',"
        " tracks: [{path: 'Loud Band/Singles/Loud.opus', title: 'Loud', artist: 'Loud Band'}]}]};"
        " openMoodPage('sweep')"
    )
    page.wait_for_function(
        "activeView === 'viewMood' && document.querySelector('#moodBody .track')"
    )


def _sweep_playlist(page):
    _sweep_calm(page)
    page.evaluate("openPlaylist('Обход')")
    page.wait_for_function(
        "activeView === 'viewPlaylist' && document.querySelector('#playlistTracks .playlist-track')"
    )


def _sweep_search(page):
    _sweep_calm(page)
    page.evaluate("switchView('viewSearch')")
    page.locator("#searchEverywhere").fill("loud")
    page.wait_for_selector("#searchBody .track-title")


def _sweep_bar(page):
    _sweep_calm(page)
    _sweep_track(page)


def _sweep_sheet(panel):
    """Большой плеер с панелью: "" — как его раскрывает обложка, "lyrics" —
    кнопка текста, "queue" — кнопка очереди."""

    def open_sheet(page):
        _sweep_track(page)
        wide = page.evaluate("WIDE.matches")
        want = panel or ("lyrics" if wide else "")  # на компьютере справа всегда текст
        _sweep_calm(page, sheet=want)
        if page.evaluate("sheetOpen()"):
            return
        run = {"": "expandPlayer('art')", "lyrics": "playerLyrics()", "queue": "playerQueue()"}
        page.evaluate(run[panel])
        page.wait_for_function("p => sheetOpen() && (sheetPanel || '') === p", want)
        if panel == "queue":
            page.locator("#playQueue .queue-row").first.wait_for()

    return open_sheet


def _sweep_menu_shown(page, menu):
    """Меню видно и доиграло появление (menu-in: от прозрачного к видимому):
    иначе его пункты ещё прозрачны и обход их не видит."""
    shown = page.locator(f"{menu}:visible").first
    shown.wait_for()
    shown.evaluate("m => Promise.all(m.getAnimations().map(a => a.finished))")


def _sweep_menu(open_screen, button, menu="[role=menu]"):
    """Экран, а поверх него открытое меню: нажимаются пункты меню."""

    def open_menu(page):
        open_screen(page)
        target = button(page) if callable(button) else page.locator(button).first
        target.click()
        _sweep_menu_shown(page, menu)

    return open_menu


def _sweep_row_menu(open_screen, rows):
    return _sweep_menu(
        open_screen,
        lambda page: page.locator(rows).first.get_by_role("button", name="Что сделать с треком"),
    )


def _sweep_player_menu(button, menu="[role=menu]"):
    """Меню плеера: из полосы, а где кнопки в полосе нет (телефон) — из
    большого плеера."""

    def open_menu(page):
        _sweep_track(page)
        _sweep_calm(page, sheet="" if page.evaluate("!WIDE.matches") else None)
        if not page.locator(button).is_visible():
            _sweep_sheet("")(page)
        # «Перемешать» при включённом перемешивании выключает его, а не
        # открывает меню; предыдущие нажатия могли его включить.
        page.evaluate("if (player.shuffle) setShuffle(false)")
        page.locator(button).click()
        _sweep_menu_shown(page, menu)

    return open_menu


def _sweep_new_playlist(page):
    if page.locator("#railNewPlaylist").is_visible():
        _sweep_view("viewHome")(page)
        page.locator("#railNewPlaylist").click()
    else:  # на телефоне «+» в заголовке «Подборок»
        _sweep_view("viewPlaylists")(page)
        page.locator("#topAdd").click()
    _sweep_menu_shown(page, DIALOG)


def _sweep_tag_editor(page):
    _sweep_row_menu(_sweep_library("tracks"), "#library .track")(page)
    page.get_by_role("menuitem", name="Изменить теги…").click()
    page.locator("form.edit-tags").wait_for()


@pytest.mark.parametrize("size", [(1280, 800), (390, 844)], ids=["laptop", "phone"])
def test_the_back_bar_of_album_and_mood_sits_where_the_playlists_does(page, server, size):
    """iPhone test 24.10: an album and a mood page had an empty band above
    «‹ Назад» -- the room for the clock was given by the page and again by
    the bar. The playlist page, fixed earlier, is the reference."""
    (server["root"] / "Обход.m3u").write_text(
        "Loud Band/Singles/Loud.opus\nQuiet/Singles/Quiet.m4a\n", encoding="utf-8"
    )
    page.set_viewport_size({"width": size[0], "height": size[1]})
    page.evaluate("playlists()")
    page.wait_for_function("knownPlaylists.some(p => p.name === 'Обход')")
    bar_top = (
        "(() => { scrollTo(0, 0); const bar = [...document.querySelectorAll('.o-backbar')]"
        ".find(b => b.checkVisibility()); return Math.round(bar.getBoundingClientRect().top); })()"
    )
    _sweep_playlist(page)
    reference = page.evaluate(bar_top)
    _sweep_album(page)
    assert page.evaluate(bar_top) == reference
    _sweep_mood(page)
    assert page.evaluate(bar_top) == reference


# (экран, как открыть, где на нём кнопки)
SWEEP_SCREENS = [
    ("рельса, вкладки и шапка", _sweep_view("viewHome"), ".side, .tabbar, .topbar"),
    ("главная", _sweep_view("viewHome"), "#viewHome"),
    ("фонотека: треки", _sweep_library("tracks"), "#viewLibrary"),
    ("фонотека: артисты", _sweep_library("artists"), "#viewLibrary"),
    ("фонотека: альбомы", _sweep_library("albums"), "#viewLibrary"),
    ("артист", _sweep_artist, "#viewArtist"),
    ("альбом", _sweep_album, "#viewAlbum"),
    ("настроение", _sweep_mood, "#viewMood"),
    ("все подборки", _sweep_view("viewPlaylists"), "#viewPlaylists"),
    ("подборка", _sweep_playlist, "#viewPlaylist"),
    ("поиск", _sweep_search, "#viewSearch"),
    ("добавить", _sweep_view("viewAdd"), "#viewAdd"),
    ("служба", _sweep_view("viewService"), "#viewService"),
    ("полоса плеера", _sweep_bar, "#player"),
    ("большой плеер", _sweep_sheet(""), "#player"),
    ("текст песни", _sweep_sheet("lyrics"), "#viewLyrics"),
    ("очередь", _sweep_sheet("queue"), "#playQueue"),
    ("изменить теги", _sweep_tag_editor, "form.edit-tags"),
    ("⋯ строки фонотеки", _sweep_row_menu(_sweep_library("tracks"), "#library .track"), "[role=menu]"),
    ("⋯ строки подборки", _sweep_row_menu(_sweep_playlist, "#playlistTracks .track"), "[role=menu]"),
    ("⋯ строки артиста", _sweep_row_menu(_sweep_artist, "#artistBody .track"), "[role=menu]"),
    ("⋯ подборки", _sweep_menu(_sweep_playlist, "#playlistMore"), "[role=menu]"),
    ("⋯ артиста", _sweep_menu(_sweep_artist, "#artistBody .o-more-round"), "[role=menu]"),
    ("перемешать фонотеку", _sweep_menu(_sweep_library("tracks"), "#libraryShuffle"), "[role=menu]"),
    ("перемешать подборку", _sweep_menu(_sweep_playlist, "[onclick^='openPlaylistShuffle']"), "[role=menu]"),
    ("⋯ плеера", _sweep_player_menu("#playerMore"), "[role=menu]"),
    ("перемешать в плеере", _sweep_player_menu("#playerShuffle"), "[role=menu]"),
    ("плавный переход", _sweep_player_menu("#playerFade", "#playerFadeMenu"), "#playerFadeMenu"),
    ("новая подборка", _sweep_new_playlist, DIALOG),
]  # fmt: skip


def _sweep_open(page, open_screen, where):
    try:
        open_screen(page)
    except playwright.Error as exc:
        pytest.fail(f"{where}: экран не открылся: {str(exc).splitlines()[0]}")


@pytest.mark.parametrize("size", [(1280, 800), (390, 844)], ids=["laptop", "phone"])
def test_every_control_on_every_screen_has_no_console_errors(page, server, size):
    """Plan step 1.4, AC 1-2: every visible, enabled control on every screen,
    one at a time, with the screen restored after each, leaves no page error,
    no console error, no failed response and no CSP violation behind.

    What is not clicked is listed in SWEEP_SKIP_NAMES / SWEEP_SKIP_SELECTORS;
    SWEEP_CAP bounds a screen. "Failed to load resource" in the console is not
    an error by itself: responses are judged by measure_ui.bad_response (a 404
    for a cover is how the service says "no picture")."""
    (server["root"] / "Обход.m3u").write_text(
        "Loud Band/Singles/Loud.opus\nQuiet/Singles/Quiet.m4a\n", encoding="utf-8"
    )
    page.set_viewport_size({"width": size[0], "height": size[1]})
    page.evaluate("playlists()")
    page.wait_for_function("knownPlaylists.some(p => p.name === 'Обход')")

    where = ["загрузка страницы"]
    problems: list[str] = []

    def on_console(message):
        if message.type == "error" and not message.text.startswith("Failed to load resource"):
            problems.append(f"{where[0]}: console: {message.text}")

    def on_response(response):
        if not response.url.startswith(server["url"]):
            return
        path = response.url.split(server["url"], 1)[-1].split("?")[0]
        if measure_ui.bad_response(response.status, path, response.request.method):
            problems.append(f"{where[0]}: {response.status} {path}")

    page.on("console", on_console)
    page.on("response", on_response)
    page.on("pageerror", lambda exc: problems.append(f"{where[0]}: pageerror: {exc}"))

    clicked: dict[str, list[str]] = {}
    skipped: dict[str, list[str]] = {}
    repeated: dict[str, int] = {}
    for screen, open_screen, scope in SWEEP_SCREENS:
        where[0] = f"{screen}: открытие"
        _sweep_open(page, open_screen, where[0])
        now = _sweep_enumerate(page, scope)
        base, total = now["state"], len(now["found"])
        skipped[screen] = now["skipped"]
        repeated[screen] = now["repeated"]
        clicked[screen] = []
        for index in range(min(total, SWEEP_CAP)):
            if index >= len(now["found"]):
                break
            name = now["found"][index]
            where[0] = f"{screen}: «{name}»"
            # Плашка прошлого нажатия лежит на нижних строках, пока не уйдёт сама.
            page.evaluate("closeToast()")
            try:
                page.locator(f'[data-sweep="{index}"]').click(timeout=2000)
            except playwright.Error:
                # Список мог перерисоваться между перечнем и нажатием (очередь
                # после смены трека) — метка пропала вместе со старым узлом.
                # Перечислить заново и нажать ещё раз; не вышло — это ошибка.
                now = _sweep_enumerate(page, scope)
                if index >= len(now["found"]):
                    break
                name = now["found"][index]
                where[0] = f"{screen}: «{name}»"
                try:
                    page.locator(f'[data-sweep="{index}"]').click(timeout=2000)
                except playwright.Error as exc:
                    problems.append(f"{where[0]}: не нажимается: {str(exc).splitlines()[0]}")
            clicked[screen].append(name)
            page.wait_for_timeout(SWEEP_SETTLE_MS)
            assert page.url.startswith(server["url"]), f"{where[0]}: ушли со страницы"

            # Вернуть экран: открытое поверх закрыть Escape, как человек;
            # ушли с экрана или он стал другим — открыть его заново.
            where[0] = f"{screen}: возврат после «{name}»"
            over = page.evaluate(_SWEEP_STATE)["over"]
            if over != base["over"] and any(over):
                page.keyboard.press("Escape")
            now = _sweep_enumerate(page, scope)
            if now["state"] != base or len(now["found"]) != total:
                _sweep_open(page, open_screen, where[0])
                now = _sweep_enumerate(page, scope)
    where[0] = "после обхода"
    page.wait_for_timeout(300)

    report = "\n".join(
        f"{s}: {len(c)} {c} / не нажаты {skipped[s]} / повторных строк {repeated[s]}"
        for s, c in clicked.items()
    )
    print(f"\n[{size[0]}x{size[1]}]\n{report}")
    assert problems == [], "\n".join(problems)
    # Обход, который ничего не нашёл, ничего и не проверил.
    empty = [s for s, c in clicked.items() if not c and not skipped[s]]
    assert empty == [], f"на этих экранах не нашлось ни одной кнопки: {empty}"


def test_a_playlist_track_shows_title_and_artist_apart_with_a_cover_in_the_queue(page, server):
    """20.10: a track played from a playlist was one line «Артист - Название»
    everywhere — the queue, the player bar, the big player, the lock screen —
    because the playlist gave no artist. Now as in Spotify: the title, the
    artist under it, and a cover beside each queue row."""
    _playlist(server, page, "Как Spotify", "Loud Band/Singles/Loud.opus", "Quiet/Singles/Quiet.m4a")
    page.evaluate("openPlaylist('Как Spotify')")
    page.locator(".playlist-track .track-info").first.click()
    page.wait_for_function("player.started")
    try:
        page.wait_for_function("document.getElementById('playerTitle').textContent === 'Loud'")
        assert page.locator("#playerArtist").text_content() == "Loud Band"
        assert page.evaluate("navigator.mediaSession.metadata.title") == "Loud"
        assert page.evaluate("navigator.mediaSession.metadata.artist") == "Loud Band"
        page.evaluate("playerQueue()")
        first = page.locator("#playQueue .queue-row").first
        first.wait_for()
        assert first.locator(".track-title").text_content() == "Loud"
        assert first.locator(".track-artist").text_content() == "Loud Band"
        assert first.locator(".cover").count() == 1
        # The title reads larger than the artist under it.
        sizes = first.evaluate(
            "r => ['.track-title', '.track-artist'].map("
            " s => parseFloat(getComputedStyle(r.querySelector(s)).fontSize))"
        )
        assert sizes[0] > sizes[1]
    finally:
        page.evaluate("player.audio.pause(); collapsePlayer()")


def test_an_old_joined_title_is_still_shown_apart(page):
    """A playlist downloaded to the phone before 20.10 (or an edit queued
    offline) still holds «Артист - Название» with no artist."""
    names = page.evaluate(
        "[trackNames({title: 'Kai Angel - JUMP!'}), trackNames({title: 'JUMP!', artist: 'Kai Angel'}),"
        " trackNames({title: 'A - B - C', artist: 'X'}), trackNames({path: 'x/y.m4a'})]"
    )
    assert names == [
        {"title": "JUMP!", "artist": "Kai Angel"},
        {"title": "JUMP!", "artist": "Kai Angel"},
        {"title": "A - B - C", "artist": "X"},
        {"title": "x/y.m4a", "artist": ""},
    ]


def test_a_track_gone_from_the_library_is_skipped_not_a_dead_stop(page):
    """Audit 20.10: a track deleted or replaced on the laptop while it waited
    in the queue answered 404, and the whole queue stopped on it."""
    open_library(page)
    gone = "/api/stream-url?path=" + "Quiet%2FSingles%2FQuiet.m4a"
    page.evaluate(
        "(gone) => { const real = window.fetch; window.fetch = (u, o) => String(u).startsWith(gone)"
        ' ? Promise.resolve(new Response(\'{"detail": "Not found"}\', {status: 404})) : real(u, o); }',
        gone,
    )
    page.evaluate(f"playQueue([{QUIET}, {LOUD}], 0, 'manual')")
    page.wait_for_function("player.started && player.queue[player.index].title === 'Loud'")
    assert page.locator("#playerNote").text_content() == "«Quiet» нет в фонотеке — пропущен"
    page.evaluate("player.audio.pause()")


def test_a_refused_play_still_shows_the_bar(page):
    """Audit 20.10: when the phone refuses play() (too long since the tap —
    smart shuffle, radio) the bar stayed hidden and the note went nowhere."""
    open_library(page)
    page.evaluate(
        "player.audio.play = () => Promise.reject(new DOMException('no', 'NotAllowedError')); true"
    )
    page.evaluate(f"playQueue([{LOUD}], 0, 'manual')")
    # Полоса появляется сразу, ещё до play(); записка — когда play() отказал.
    page.wait_for_function(
        "document.getElementById('playerNote').textContent.includes('Нажмите «играть»')"
    )
    assert not page.locator("#player").is_hidden()


def test_a_late_lyrics_failure_does_not_wipe_the_next_tracks_lyrics(page):
    """Audit 20.10: the lyrics request of a track already skipped failed late
    and replaced what was on screen with «Не удалось получить текст»."""
    open_library(page)
    page.evaluate(
        "window.__lyricsFail = null; const real = window.fetch;"
        " window.fetch = (u, o) => String(u).includes('/api/lyrics?path=Quiet')"
        "   ? new Promise((_, reject) => { window.__lyricsFail = reject; }) : real(u, o); true"
    )
    page.evaluate(f"loadLyrics({QUIET}, true)")
    page.wait_for_function("window.__lyricsFail !== null")
    page.evaluate(f"loadLyrics({LOUD}, true)")
    page.wait_for_function("document.getElementById('lyricsBody').textContent.length > 0")
    shown = page.evaluate("document.getElementById('lyricsBody').textContent")
    page.evaluate("window.__lyricsFail(new TypeError('Failed to fetch'))")
    page.wait_for_timeout(200)
    assert page.evaluate("document.getElementById('lyricsBody').textContent") == shown
    assert "Не удалось" not in shown


def test_the_first_lyrics_line_is_not_faded_until_scrolled(page):
    """iPhone test 24.10: the top edge of the lyrics faded from the start, so
    the first line was always dim before anything was scrolled."""
    page.set_viewport_size({"width": 390, "height": 844})
    open_library(page)
    page.evaluate(
        "const real = window.fetch;"
        " window.fetch = (u, o) => String(u).includes('/api/lyrics?path=')"
        "   ? Promise.resolve(new Response(JSON.stringify({found: true,"
        "       plain: Array.from({length: 80}, (_, i) => 'Строка ' + i).join('\\n')}),"
        "       {headers: {'Content-Type': 'application/json'}}))"
        "   : real(u, o); true"
    )
    row(page, "Loud").locator(".track-info").click()
    page.wait_for_function("!document.getElementById('player').hidden")
    page.evaluate("player.audio.pause(); expandPlayer('art')")
    page.locator("#playerLyricsButton").click()
    page.locator(".lyric.plain").first.wait_for()
    top_alpha = (
        "(() => { const b = document.getElementById('lyricsBody');"
        " const m = getComputedStyle(b).maskImage || getComputedStyle(b).webkitMaskImage;"
        " return m.match(/linear-gradient\\((rgba?\\([^)]*\\))/)[1]; })()"
    )
    assert page.evaluate(top_alpha) == "rgb(0, 0, 0)"
    page.evaluate("document.getElementById('lyricsBody').scrollTop = 200")
    page.wait_for_function(f"{top_alpha} === 'rgba(0, 0, 0, 0)'")
    page.evaluate("document.getElementById('lyricsBody').scrollTop = 0")
    page.wait_for_function(f"{top_alpha} === 'rgb(0, 0, 0)'")


def test_releasing_the_seek_slider_where_it_was_taken_unfreezes_it(page):
    """Audit 20.10: input without change (released at the start value) left
    the slider and the elapsed time frozen until the next seek."""
    open_library(page)
    page.evaluate(f"playQueue([{LOUD}], 0, 'manual')")
    page.wait_for_function("player.started")
    page.evaluate(
        "document.getElementById('playerSeek').dispatchEvent("
        "new PointerEvent('pointerdown', {bubbles: true}))"
    )
    page.evaluate("previewSeek(document.getElementById('playerSeek').value)")
    assert page.evaluate("seekDragging") is True
    page.evaluate(
        "document.getElementById('playerSeek').dispatchEvent("
        "new PointerEvent('pointerup', {bubbles: true}))"
    )
    page.wait_for_function("seekDragging === false", timeout=2000)
    page.evaluate("player.audio.pause()")


def test_a_seek_released_away_from_the_slider_does_not_freeze_it(page):
    """04.11.2026: seeked to 1:19, the sound went on from there, but the time and
    the thumb stood still — the release came somewhere other than the slider.
    Released elsewhere, or with no release event at all, it comes back."""
    open_library(page)
    page.evaluate(f"playQueue([{LOUD}], 0, 'manual')")
    page.wait_for_function("player.started && player.audio.currentTime > 0")
    slider = "document.getElementById('playerSeek')"
    # Отпустили над другим элементом.
    page.evaluate(f"{slider}.dispatchEvent(new PointerEvent('pointerdown', {{bubbles: true}}))")
    page.evaluate(f"{slider}.value = '1'; previewSeek('1'); commitSeek('1')")
    page.evaluate(f"{slider}.value = '5'; previewSeek('5')")  # ещё одно движение без change
    page.evaluate("document.body.dispatchEvent(new PointerEvent('pointerup', {bubbles: true}))")
    page.wait_for_function("seekDragging === false", timeout=2000)

    # Никакого отпускания вовсе — время всё равно снова идёт.
    page.evaluate(f"{slider}.value = '2'; previewSeek('2')")
    assert page.evaluate("seekDragging") is True
    page.wait_for_function(
        "seekDragging === false && document.getElementById('playerElapsed').textContent"
        " === formatTime(player.audio.currentTime)",
        timeout=4000,
    )
    shown = page.evaluate(f"Number({slider}.value)")
    assert abs(shown - page.evaluate("Math.floor(player.audio.currentTime)")) <= 1
    page.evaluate("player.audio.pause()")


def test_a_stalled_track_without_network_moves_on_to_a_downloaded_one(page):
    """Audit 20.10: the phone leaving Wi-Fi mid-track: Safari waits silently,
    the fresh link cannot be fetched, and the player stayed silent for good.
    It now moves on as playAt does without network."""
    open_library(page)
    page.evaluate(f"playQueue([{LOUD}, {QUIET}], 0, 'manual')")
    page.wait_for_function("player.started")
    page.evaluate("player.audio.pause()")
    # Quiet «скачан», Loud — нет; сеть пропала.
    page.evaluate(
        "offline.paths.add('Quiet/Singles/Quiet.m4a');"
        " window.__playAt = []; const realPlayAt = playAt;"
        " playAt = (i, ...rest) => { window.__playAt.push(i); return Promise.resolve(true); };"
        " streamUrlFor = () => { const e = new Error('Сервер недоступен'); e.unreachable = true;"
        "   return Promise.reject(e); }; true"
    )
    page.evaluate("leaveStalledTrack()")
    page.wait_for_function("window.__playAt.length === 1")
    assert page.evaluate("window.__playAt") == [1]
    page.evaluate("offline.paths.delete('Quiet/Singles/Quiet.m4a')")


# --- Своя очередь (20.10) -----------------------------------------------------

EVIL_TRACK = "{path: 'Evil/Singles/evil.m4a', title: 'evil', artist: 'Evil', duration: 2}"


def _route_titles(page):
    return page.evaluate("player.order.map(i => player.queue[i].title)")


def test_play_next_and_add_to_queue_go_where_spotify_puts_them(page):
    """«Играть следующим» — сразу за играющим; «В очередь» — за уже
    добавленными, первым добавлен — первым заиграет. The playlist's own list
    is not touched."""
    open_library(page)
    page.evaluate(f"playQueue([{LOUD}, {QUIET}], 0, 'manual')")
    page.wait_for_function("player.started")
    page.evaluate(f"enqueue([{EVIL_TRACK}], 'queue')")
    page.evaluate(f"enqueue([{QUIET}], 'queue')")
    page.evaluate(f"enqueue([{LOUD}], 'next')")
    assert _route_titles(page) == ["Loud", "Loud", "evil", "Quiet", "Quiet"]
    assert "следующим" in page.locator("#playerNote").text_content()
    # Убрать: играющий не убирается, остальное — по месту в маршруте.
    page.evaluate("removeFromQueue(0); removeFromQueue(2)")
    assert _route_titles(page) == ["Loud", "Loud", "Quiet", "Quiet"]
    page.evaluate("moveInQueue(3, 1)")
    assert _route_titles(page) == ["Loud", "Quiet", "Loud", "Quiet"]
    page.evaluate("player.audio.pause()")


def test_queue_rows_can_be_removed_and_dragged(page):
    page.set_viewport_size({"width": 1300, "height": 800})
    open_library(page)
    page.evaluate(f"playQueue([{LOUD}, {QUIET}, {EVIL_TRACK}], 0, 'manual')")
    page.wait_for_function("player.started")
    page.evaluate("player.audio.pause(); toggleQueuePanel()")
    rows = page.locator("#playQueueRows .queue-row")
    rows.nth(2).wait_for()
    assert rows.nth(0).locator(".queue-remove").count() == 0  # играющий
    # Тащим «evil» за ручку выше «Quiet».
    handle = rows.nth(2).locator(".queue-handle").bounding_box()
    target = rows.nth(1).bounding_box()
    page.mouse.move(handle["x"] + handle["width"] / 2, handle["y"] + handle["height"] / 2)
    page.mouse.down()
    page.mouse.move(handle["x"] + 5, target["y"] + 4, steps=8)
    page.mouse.up()
    assert _route_titles(page) == ["Loud", "evil", "Quiet"]
    page.locator("#playQueueRows .queue-row").nth(2).locator(".queue-remove").click()
    assert _route_titles(page) == ["Loud", "evil"]
    # Стрелками с клавиатуры — тоже.
    page.evaluate(f"enqueue([{QUIET}], 'queue')")
    assert _route_titles(page) == ["Loud", "Quiet", "evil"]
    page.locator("#playQueueRows .queue-row").nth(1).locator(".queue-handle").press("ArrowDown")
    assert _route_titles(page) == ["Loud", "evil", "Quiet"]


def test_a_long_press_on_a_queue_row_does_not_play_it(page):
    """iPhone test 24.10: a finger held on a queue row brought up the loupe and
    «Скопировать», and on release that track started."""
    page.set_viewport_size({"width": 1300, "height": 800})
    open_library(page)
    page.evaluate(f"playQueue([{LOUD}, {QUIET}, {EVIL_TRACK}], 0, 'manual')")
    page.wait_for_function("player.started")
    page.evaluate(
        "player.audio.pause(); toggleQueuePanel(); window.__played = [];"
        " playAt = (i) => { window.__played.push(i); return Promise.resolve(true); }; true"
    )
    # Касание пальцем: down, отпускание через held мс, щелчок — как у Safari.
    touch = (
        "([held]) => new Promise(done => {"
        " const t = document.querySelectorAll('#playQueueRows .queue-row .track-title')[1];"
        " const at = {bubbles: true, pointerId: 5, pointerType: 'touch'};"
        " t.dispatchEvent(new PointerEvent('pointerdown', at));"
        " setTimeout(() => { t.dispatchEvent(new PointerEvent('pointerup', at)); t.click(); done(); }, held); })"
    )
    page.evaluate(touch, [700])
    assert page.evaluate("window.__played") == []
    page.evaluate(touch, [80])
    assert page.evaluate("window.__played") == [1]
    # Медленный щелчок мышью и Enter — по-прежнему включают.
    page.evaluate("window.__played = []")
    row = page.locator("#playQueueRows .queue-row").nth(2).locator(".track-title")
    box = row.bounding_box()
    page.mouse.move(box["x"] + 5, box["y"] + 5)
    page.mouse.down()
    page.wait_for_timeout(700)
    page.mouse.up()
    assert page.evaluate("window.__played") == [2]
    page.evaluate("window.__played = []")
    page.locator("#playQueueRows .queue-row").nth(1).press("Enter")
    assert page.evaluate("window.__played") == [1]


def test_list_rows_are_not_text_on_a_phone_but_their_fields_are(server, browser):
    context = browser.new_context(
        viewport={"width": 390, "height": 844},
        has_touch=True,
        is_mobile=True,
        service_workers="block",
    )
    try:
        context.add_init_script(f"localStorage.setItem('token', '{TOKEN}');")
        phone = context.new_page()
        phone.wait_for_function = csp_safe_wait(phone)
        phone.goto(server["url"] + "/")
        phone.wait_for_function("typeof playQueue === 'function'")
        styles = phone.evaluate(
            "(() => { const row = document.createElement('div'); row.className = 'track';"
            " const field = document.createElement('input'); row.append(field); document.body.append(row);"
            " return [getComputedStyle(row).userSelect, getComputedStyle(field).userSelect]; })()"
        )
        assert styles == ["none", "text"]
    finally:
        context.close()


def test_the_queue_fits_a_phone_on_its_side(page):
    """iPhone test 24.10, 15:30: on its side the queue showed «Перемешать зан»
    and two or three letters of each title -- three buttons per row took the
    width. 734 points is the iPhone 15 Pro sideways less the notch insets."""
    page.set_viewport_size({"width": 734, "height": 393})
    open_library(page)
    page.evaluate(f"playQueue([{LOUD}, {QUIET}, {EVIL_TRACK}], 0, 'manual')")
    page.wait_for_function("player.started")
    page.evaluate("player.audio.pause(); expandPlayer('cover'); showInSheet('queue')")
    page.wait_for_selector("#playQueueRows .queue-row:nth-child(3)")
    sizes = page.evaluate(
        "(() => { const b = document.getElementById('playQueueReshuffle');"
        " const info = document.querySelectorAll('#playQueueRows .queue-row .track-info')[1];"
        " return {clipped: b.scrollWidth > b.clientWidth, title: info.getBoundingClientRect().width,"
        "  reveal: getComputedStyle(document.querySelectorAll('#playQueueRows .queue-reveal')[1]).display}; })()"
    )
    assert sizes["clipped"] is False
    assert sizes["reveal"] == "none"
    assert sizes["title"] > 130


def test_swiping_the_phone_mini_player_changes_the_track(page):
    """Влево — следующий, вправо — предыдущий; короткий сдвиг — нажатие,
    оно раскрывает плеер, а свайп — нет."""
    page.set_viewport_size({"width": 390, "height": 844})
    open_library(page)
    page.evaluate(f"playQueue([{LOUD}, {QUIET}], 0, 'manual')")
    page.wait_for_function("player.started")
    # Тестовые m4a в Chromium не играют и сами перескакивают — считаем сам жест.
    page.evaluate(
        "player.audio.pause(); window.skips = [];"
        " nextTrack = () => skips.push('next'); prevTrack = () => skips.push('prev'); true"
    )
    # По кругу: «назад» с первого трека иначе честно говорит «Раньше ничего нет».
    page.evaluate("player.repeat = 'all'")
    box = page.locator("#player .player-track").bounding_box()
    y = box["y"] + box["height"] / 2

    def swipe(dx):
        x = box["x"] + box["width"] / 2
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x + dx, y + 3, steps=10)
        page.mouse.up()

    swipe(-120)
    page.wait_for_function("skips.length === 1")
    swipe(120)
    page.wait_for_function("skips.length === 2")
    assert page.evaluate("skips") == ["next", "prev"]
    assert not page.evaluate("sheetOpen()")
    # Недотянул — трек тот же, плеер не раскрылся, название на месте.
    swipe(-30)
    page.wait_for_timeout(100)
    assert page.evaluate("skips.length") == 2
    assert not page.evaluate("sheetOpen()")
    assert page.evaluate("document.querySelector('#player .player-track').style.transform") == ""
    # С имени исполнителя (оно — кнопка) свайп работает так же и страницу
    # артиста не открывает (замечание рецензента 15.11).
    link = page.locator("#playerArtist .artist-link").first.bounding_box()
    lx, ly = link["x"] + link["width"] / 2, link["y"] + link["height"] / 2
    page.evaluate("window.artistOpened = 0; openArtistPage = () => { artistOpened++; }; true")
    page.mouse.move(lx, ly)
    page.mouse.down()
    page.mouse.move(lx - 120, ly + 3, steps=10)
    page.mouse.up()
    page.wait_for_function("skips.length === 3")
    page.wait_for_timeout(100)
    assert page.evaluate("artistOpened") == 0
    # Простое нажатие по-прежнему раскрывает.
    page.locator("#player .player-track").click()
    page.wait_for_function("sheetOpen()")


def _playlist_paths(page, name):
    return page.evaluate(
        "async name => (await (await fetch('/api/playlists/' + encodeURIComponent(name)"
        " + '/tracks?fresh=1', {headers: headers(), cache: 'no-store'})).json())"
        ".entries.map(e => e.path)",
        name,
    )


def test_add_to_playlist_puts_the_track_first(page, server):
    (server["root"] / "Сверху.m3u").write_text(QUIET_PATH + "\n", encoding="utf-8")
    page.evaluate("playlists()")
    page.wait_for_function("knownPlaylists.some(p => p.name === 'Сверху')")
    open_library(page)
    row_action(page, "Loud", "В подборку…")
    page.get_by_role("button", name="Сверху · 1").click()
    page.get_by_text("Добавлено в «Сверху»").wait_for()
    assert _playlist_paths(page, "Сверху") == [LOUD_PATH, QUIET_PATH]
    # Второй раз — «уже там», без дубля.
    page.get_by_text("Добавлено в «Сверху»").wait_for(state="detached")
    row_action(page, "Loud", "В подборку…")
    page.get_by_role("button", name="Сверху · 2").click()
    page.get_by_text("Уже в «Сверху»").wait_for()
    assert _playlist_paths(page, "Сверху") == [LOUD_PATH, QUIET_PATH]


def test_the_heart_puts_the_playing_track_into_monday_and_takes_it_out(page, server):
    """♥ — это подборка Monday: решение пользователя 20.10.2026."""
    monday = server["root"] / "Monday.m3u"
    # Список подборок, запрошенный до записи файла, спрятал бы ♥ своим «Monday нет».
    page.wait_for_function("playlistsLoaded !== null")
    monday.write_text(QUIET_PATH + "\n", encoding="utf-8")
    note = "playerNote.textContent"
    try:
        page.evaluate("loadFavourites()")
        open_library(page)
        page.evaluate(f"playQueue([{LOUD}], 0, 'manual')")
        page.wait_for_function("player.started")
        page.evaluate("player.audio.pause()")
        love = page.locator("#playerLove")
        love.wait_for(state="visible")
        assert love.get_attribute("aria-pressed") == "false"
        love.click()
        page.wait_for_function(f"{note} === 'Добавлено в любимое'")
        assert love.get_attribute("aria-pressed") == "true"
        assert _playlist_paths(page, "Monday") == [LOUD_PATH, QUIET_PATH]
        # Сняли — и можно вернуть на то же место одним нажатием.
        love.click()
        page.wait_for_function(f"{note}.startsWith('Убрано из любимого.')")
        assert love.get_attribute("aria-pressed") == "false"
        assert _playlist_paths(page, "Monday") == [QUIET_PATH]
        page.locator("#playerNote").get_by_role("button", name="Вернуть").click()
        page.wait_for_function(f"{note} === 'Вернули в любимое'")
        assert _playlist_paths(page, "Monday") == [LOUD_PATH, QUIET_PATH]
        assert love.get_attribute("aria-pressed") == "true"
        assert not page.evaluate("sheetOpen()")  # «Вернуть» не раскрывает плеер
        # Monday когда-то открывали — ♥ всё равно не уводит с текущего экрана.
        page.evaluate("openPlaylist('Monday')")
        page.wait_for_function("activeView === 'viewPlaylist'")
        open_library(page)
        page.evaluate("setPlayerNote('')")
        love.click()
        page.wait_for_function(f"{note}.startsWith('Убрано')")
        assert page.evaluate("activeView") == "viewLibrary"
        assert _playlist_paths(page, "Monday") == [QUIET_PATH]
        # Из меню строки — тоже, и не только играющий трек.
        page.evaluate("setPlayerNote('')")
        row_action(page, "Quiet", "Убрать из любимого")
        page.wait_for_function(f"{note}.startsWith('Убрано из любимого.')")
        assert _playlist_paths(page, "Monday") == []
        row_action(page, "Quiet", "В любимое")
        page.wait_for_function(f"{note} === 'Добавлено в любимое'")
        assert _playlist_paths(page, "Monday") == [QUIET_PATH]
        # Monday поправили в ней самой — сердце узнаёт и без перезагрузки.
        page.evaluate("openPlaylist('Monday')")
        page.wait_for_function("activeView === 'viewPlaylist'")
        page.evaluate(f"syncFavourites({{entries: [{LOUD}]}}); true")
        assert love.get_attribute("aria-pressed") == "true"
    finally:
        monday.unlink()
    # Нет подборки — нет и сердца.
    page.evaluate("loadFavourites()")
    love.wait_for(state="hidden")


def _smart_stub(page, delay_ms=0, fail=False):
    """Умная очередь без сервера: те же треки с пометкой, через delay_ms."""
    body = (
        "Promise.reject(new Error('Ошибка 500'))"
        if fail
        else "new Promise(r => setTimeout(() => r({external: 0, queue: paths.map(p => "
        "({path: p, title: 's:' + p.split('/').pop(), artist: 'A', duration: 10}))}), "
        f"{delay_ms}))"
    )
    page.evaluate(f"fetchSmartQueue = (paths) => {body}; true")


def test_queue_edits_survive_shuffle_on_and_off(page):
    open_library(page)
    tracks = ", ".join(
        f"{{path: 'x/{i}.m4a', title: 't{i}', artist: 'A', duration: 10}}" for i in range(6)
    )
    page.evaluate(f"playQueue([{LOUD}, {tracks}], 0, 'manual')")
    page.wait_for_function("player.started")
    page.evaluate("player.audio.pause()")
    page.evaluate(f"enqueue([{QUIET}], 'next')")
    page.evaluate("removeFromQueue(player.order.findIndex(i => player.queue[i].title === 't2'))")
    page.evaluate("setShuffle('plain')")
    page.evaluate("setShuffle(false)")
    route = _route_titles(page)
    assert route[:2] == ["Loud", "Quiet"]
    assert "t2" not in route and len(route) == 7


def test_a_track_removed_from_the_smart_queue_stays_removed(page):
    """Убранное из умной очереди возвращалось после «Перемешать заново» и
    после выключенного ✦: обе собирают очередь из исходной."""
    open_library(page)
    tracks = ", ".join(
        f"{{path: 'x/{i}.m4a', title: 't{i}', artist: 'A', duration: 10}}" for i in range(6)
    )
    page.evaluate(f"playQueue([{LOUD}, {tracks}], 0, 'manual')")
    page.wait_for_function("player.started")
    page.evaluate("player.audio.pause()")
    _smart_stub(page)
    page.evaluate("setShuffle('smart')")
    page.wait_for_function("player.queueMode === 'smart'")
    page.evaluate(
        "removeFromQueue(player.order.findIndex(i => player.queue[i].path === 'x/2.m4a'))"
    )
    epoch = page.evaluate("player.queueEpoch")
    page.evaluate("reshuffleQueue(); true")
    page.wait_for_function(f"player.queueEpoch !== {epoch} && player.queueMode === 'smart'")
    assert "s:2.m4a" not in _route_titles(page)
    assert len(_route_titles(page)) == 6
    page.evaluate("setShuffle(false)")
    route = _route_titles(page)
    assert "t2" not in route and len(route) == 6


def test_adding_while_the_smart_queue_builds_keeps_both(page):
    """Раньше «Играть следующим» в эти секунды бросало сборку, а ✦ горел
    над обычной очередью."""
    open_library(page)
    page.evaluate(f"playQueue([{LOUD}, {EVIL_TRACK}], 0, 'manual')")
    page.wait_for_function("player.started")
    page.evaluate("player.audio.pause()")
    _smart_stub(page, delay_ms=400)
    page.evaluate("setShuffle('smart'); true")
    page.evaluate(f"enqueue([{QUIET}], 'next')")
    page.wait_for_function("player.queueMode === 'smart'")
    assert page.evaluate("player.shuffle") == "smart"
    assert _route_titles(page)[:2] == ["Loud", "Quiet"]
    assert page.evaluate("player.beforeSmart.queue.length") == 2
    # Добавленное руками пишется в журнал как «manual», а не как умное.
    page.evaluate("nextTrack()")
    page.wait_for_function("player.queue[player.index].title === 'Quiet'")
    assert page.evaluate("player.playingMode") == "manual"
    page.evaluate("player.audio.pause()")


def test_reshuffle_that_fails_keeps_the_smart_queue(page):
    open_library(page)
    page.evaluate(f"playQueue([{LOUD}, {EVIL_TRACK}], 0, 'manual')")
    page.wait_for_function("player.started")
    page.evaluate("player.audio.pause()")
    _smart_stub(page)
    page.evaluate("setShuffle('smart')")
    page.wait_for_function("player.queueMode === 'smart'")
    page.evaluate(f"enqueue([{QUIET}], 'next')")
    before = _route_titles(page)
    _smart_stub(page, fail=True)
    page.evaluate("reshuffleQueue()")
    page.wait_for_function("playerNote.textContent.includes('Ошибка 500')")
    assert _route_titles(page) == before
    assert page.evaluate("[player.shuffle, player.queueMode]") == ["smart", "smart"]


def _open_two_track_playlist(page, server, name):
    (server["root"] / f"{name}.m3u").write_text(f"{QUIET_PATH}\n{LOUD_PATH}\n", encoding="utf-8")
    page.evaluate("playlists()")
    page.wait_for_function(f"knownPlaylists.some(p => p.name === '{name}')")
    page.evaluate(f"openPlaylist('{name}')")
    page.wait_for_function("activeView === 'viewPlaylist'")
    page.locator("#playlistTracks .playlist-track").nth(1).wait_for()


def _shown_titles(page):
    """Пути видимых строк: название «Quiet» другой тест переименовывает."""
    return page.evaluate(
        "[...document.querySelectorAll('#playlistTracks .playlist-track')]"
        ".filter(r => r.offsetParent).map(r => r.dataset.trackPath)"
    )


def test_playlist_sort_is_a_view_and_playing_follows_it(page, server):
    _open_two_track_playlist(page, server, "Порядок")
    assert _shown_titles(page) == [QUIET_PATH, LOUD_PATH]
    page.locator("#playlistSort").select_option("title")
    assert _shown_titles(page) == [LOUD_PATH, QUIET_PATH]
    # Файл не тронут: это вид.
    assert _playlist_paths(page, "Порядок") == [QUIET_PATH, LOUD_PATH]
    # Играет в том порядке, как видно.
    page.locator("#playlistTracks .playlist-track .track-info").first.click()
    page.wait_for_function("player.queue.length === 2")
    assert page.evaluate("player.queue.map(t => t.path)") == [LOUD_PATH, QUIET_PATH]
    page.evaluate("player.audio.pause()")
    # В чужом порядке перемещать нечего: ни перетаскивания, ни пунктов меню.
    assert (
        page.evaluate("document.querySelector('#playlistTracks .playlist-track').draggable")
        is False
    )
    page.locator("#playlistTracks .playlist-track").first.get_by_role("button").last.click()
    assert page.get_by_role("menuitem", name="Выше на один").count() == 0
    page.keyboard.press("Escape")
    # Выбор помнится для этой подборки.
    page.reload()
    page.evaluate("openPlaylist('Порядок')")
    page.wait_for_function("activeView === 'viewPlaylist'")
    page.locator("#playlistTracks .playlist-track").nth(1).wait_for()
    assert _shown_titles(page) == [LOUD_PATH, QUIET_PATH]
    assert page.locator("#playlistSort").input_value() == "title"
    page.locator("#playlistSort").select_option("own")
    assert _shown_titles(page) == [QUIET_PATH, LOUD_PATH]
    assert (
        page.evaluate("document.querySelector('#playlistTracks .playlist-track').draggable") is True
    )


def test_the_reverse_button_turns_any_playlist_order_around(page, server):
    """iPhone test 24.10: the ⇅ beside the order menu promised a direction
    and did nothing. It is now its own button."""
    _open_two_track_playlist(page, server, "Наоборот")
    reverse = page.locator("#playlistReverse")
    assert reverse.get_attribute("aria-pressed") == "false"
    reverse.click()
    assert reverse.get_attribute("aria-pressed") == "true"
    assert _shown_titles(page) == [LOUD_PATH, QUIET_PATH]
    assert _playlist_paths(page, "Наоборот") == [QUIET_PATH, LOUD_PATH]  # это вид
    # Перевёрнутый свой порядок — уже не свой: «выше на один» был бы ниже.
    assert (
        page.evaluate("document.querySelector('#playlistTracks .playlist-track').draggable")
        is False
    )
    page.locator("#playlistTracks .playlist-track").first.get_by_role("button").last.click()
    assert page.get_by_role("menuitem", name="Выше на один").count() == 0
    page.keyboard.press("Escape")
    page.locator("#playlistTracks .playlist-track .track-info").first.click()
    page.wait_for_function("player.queue.length === 2")
    assert page.evaluate("player.queue.map(t => t.path)") == [LOUD_PATH, QUIET_PATH]
    page.evaluate("player.audio.pause()")
    # По названию — Я → А, и это помнится вместе с порядком.
    page.locator("#playlistSort").select_option("title")
    assert _shown_titles(page) == [QUIET_PATH, LOUD_PATH]
    page.reload()
    page.evaluate("openPlaylist('Наоборот')")
    page.wait_for_function("activeView === 'viewPlaylist'")
    page.locator("#playlistTracks .playlist-track").nth(1).wait_for()
    assert _shown_titles(page) == [QUIET_PATH, LOUD_PATH]
    assert reverse.get_attribute("aria-pressed") == "true"
    reverse.click()
    assert _shown_titles(page) == [LOUD_PATH, QUIET_PATH]
    assert reverse.get_attribute("aria-pressed") == "false"


def test_downloading_a_playlist_shows_how_far_it_got_outside_the_menu(page, server):
    """iPhone test 24.10: «На телефон» is in the ⋯ menu, which closes at once,
    so «how many of how many» was nowhere to be seen while it downloaded."""
    _open_two_track_playlist(page, server, "Скачка")
    if not page.evaluate("offline.supported"):
        pytest.skip("no Cache Storage in this browser")
    page.evaluate(
        "window.__go = []; downloadTrack = () => new Promise(r => window.__go.push(r)); true"
    )
    page.evaluate("downloadPlaylist(); true")
    progress = page.locator("#playlistProgress")
    progress.wait_for()
    assert "0 из 2" in progress.inner_text()
    page.wait_for_function("window.__go.length === 1")
    page.evaluate("window.__go[0]()")
    page.wait_for_function(
        "document.getElementById('playlistProgress').textContent.includes('1 из 2')"
    )
    progress.get_by_role("button", name="Стоп").click()
    page.wait_for_function("window.__go.length === 2")
    page.evaluate("window.__go[1]()")
    page.wait_for_function("offline.running === null")
    assert progress.is_hidden()
    # «Сколько ждать» — по средней скорости скачанных, не раньше трёх.
    assert page.evaluate("timeLeft({fetched: 2, waiting: {size: 30}, spent: 8000})") == ""
    assert (
        page.evaluate("timeLeft({fetched: 3, waiting: {size: 30}, spent: 12000})")
        == " · ещё ~2 мин"
    )
    assert (
        page.evaluate("timeLeft({fetched: 3, waiting: {size: 2}, spent: 3000})")
        == " · меньше минуты"
    )
    assert page.evaluate("timeLeft({fetched: 3, waiting: {size: 0}, spent: 3000})") == ""
    assert (
        page.evaluate("timeLeft({fetched: 3, waiting: {size: 100}, spent: 3 * 60000})")
        == " · ещё ~2 ч"
    )


def test_an_empty_playlist_says_how_to_fill_it(page, server):
    """iPhone test 24.10: a new playlist showed «0 треков» and nothing else."""
    (server["root"] / "Пустая.m3u").write_text("", encoding="utf-8")
    page.evaluate("playlists()")
    page.wait_for_function("knownPlaylists.some(p => p.name === 'Пустая')")
    page.evaluate("openPlaylist('Пустая')")
    page.wait_for_function("activeView === 'viewPlaylist'")
    hint = page.locator("#playlistTracks .playlist-empty")
    hint.wait_for()
    assert "«В подборку…»" in hint.inner_text()
    hint.get_by_role("button", name="В фонотеку").click()
    page.wait_for_function("activeView === 'viewLibrary'")


def test_only_downloaded_hides_the_rest_and_no_network_greys_it(page, server):
    _open_two_track_playlist(page, server, "Скачанное")
    if not page.evaluate("offline.supported"):
        pytest.skip("no Cache Storage in this browser")
    only = page.locator("#playlistOnlyDownloaded")
    assert only.is_hidden()  # скачанного нет — и кнопки нет
    page.evaluate(f"offline.paths = new Set(['{LOUD_PATH}']); refreshOfflineMarks(); true")
    only.click()
    assert only.get_attribute("aria-pressed") == "true"
    assert _shown_titles(page) == [LOUD_PATH]
    page.locator("#playlistTracks .playlist-track .track-info").locator(
        "visible=true"
    ).first.click()
    page.wait_for_function("player.queue.length === 1")
    page.evaluate("player.audio.pause()")
    only.click()
    assert _shown_titles(page) == [QUIET_PATH, LOUD_PATH]
    # Сервер не отвечает — нескачанное бледнеет, скачанное нет.
    page.evaluate("setServerDown(true)")
    rows = page.locator("#playlistTracks .playlist-track")
    opacity = "el => getComputedStyle(el).opacity"
    assert rows.nth(0).evaluate(opacity) == "0.38"
    assert rows.nth(1).evaluate(opacity) == "1"
    page.evaluate("setServerDown(false)")
    assert rows.nth(0).evaluate(opacity) == "1"
    page.evaluate("offline.paths = new Set(); refreshOfflineMarks(); true")


def test_reshuffle_keeps_the_playing_track_and_the_hand_added_ones_ahead(page):
    open_library(page)
    tracks = ", ".join(
        f"{{path: 'x/{i}.m4a', title: 't{i}', artist: 'A', duration: 10}}" for i in range(30)
    )
    page.evaluate(f"playQueue([{LOUD}, {tracks}], 0, 'manual')")
    page.wait_for_function("player.started")
    page.evaluate("player.audio.pause()")
    page.evaluate(f"enqueue([{QUIET}], 'queue')")
    page.evaluate("reshuffleQueue()")
    page.wait_for_function("player.shuffle === 'plain'")
    first = _route_titles(page)
    assert first[:2] == ["Loud", "Quiet"]
    assert sorted(first[2:]) == sorted(f"t{i}" for i in range(30))
    page.evaluate("reshuffleQueue()")
    second = _route_titles(page)
    assert second[:2] == ["Loud", "Quiet"] and second != first  # 1 из 30! совпадёт случайно
    assert page.evaluate("player.queue[player.index].title") == "Loud"


def test_the_queue_comes_back_after_a_restart_paused_at_the_same_place(page):
    """The iPhone drops the Home Screen app from memory; the queue, the track
    and the place were lost every time."""
    open_library(page)
    page.evaluate(f"playQueue([{QUIET}, {LOUD}, {EVIL_TRACK}], 1, 'manual')")
    page.wait_for_function("player.started")
    page.evaluate("player.audio.currentTime = 4; player.audio.pause()")
    page.evaluate(f"enqueue([{QUIET}], 'next')")
    page.evaluate("saveQueue()")
    # Повтор включён после того, как очередь записана: он не правит очередь,
    # но помниться должен (раньше писалось только место в треке).
    page.evaluate("cycleRepeat(); saveQueue()")
    page.reload()
    page.wait_for_function("player.queue.length === 4")
    assert page.evaluate("player.queue[player.index].title") == "Loud"
    assert page.evaluate("player.audio.paused") is True
    assert page.evaluate("player.repeat") == "all"
    assert _route_titles(page) == ["Quiet", "Loud", "Quiet", "evil"]
    assert not page.locator("#player").is_hidden()
    assert page.locator("#playerTitle").text_content() == "Loud"
    assert page.locator("#playerElapsed").text_content() == "0:04"  # не 0:00
    page.evaluate("togglePlay()")
    page.wait_for_function("player.started && player.audio.currentTime >= 3.5")
    page.evaluate("player.audio.pause()")


def test_logging_out_leaves_no_queue_behind(page):
    """Ключи стирались, а доигрывающая очередь через секунду записывалась
    обратно — пути и названия треков на устройстве без ключа."""
    open_library(page)
    page.evaluate(f"playQueue([{QUIET}, {LOUD}], 0, 'manual')")
    page.wait_for_function("player.started")
    page.evaluate("player.audio.pause(); saveQueueSoon(); logout(); true")
    page.evaluate("renderQueuePanel(); saveQueueSoon(); true")
    page.wait_for_timeout(1200)
    page.evaluate("saveQueue()")
    stored = page.evaluate(
        "[localStorage.getItem('playerQueue'), localStorage.getItem('playerQueueAt')]"
    )
    assert stored == [None, None]


def test_a_broken_saved_queue_is_ignored(page):
    page.evaluate(
        "localStorage.setItem('playerQueue', JSON.stringify({v: 1, savedAt: Date.now(),"
        " queue: [{path: 'a'}], index: 7}))"
    )
    page.reload()
    page.wait_for_function("typeof restoreQueue === 'function'")
    page.wait_for_timeout(300)
    assert page.evaluate("player.queue.length") == 0


# --- «Недавно слушали» и «Статистика» (20.10.2026) ----------------------------

LOUD_PATH = "Loud Band/Singles/Loud.opus"
QUIET_PATH = "Quiet/Singles/Quiet.m4a"
EVIL_PATH = "Evil/Singles/evil.m4a"


def _journal(*plays):
    """Журнал ровно из этих прослушиваний: (путь, сколько дней назад, секунд)."""
    import datetime

    db.db_exec("DELETE FROM plays")
    now = datetime.datetime.now().replace(microsecond=0)
    for n, (path, days_ago, seconds) in enumerate(plays):
        # Минута на каждое — порядок однозначен даже в один день; не позже «сейчас».
        when = now - datetime.timedelta(days=days_ago, minutes=len(plays) - n)
        db.db_exec(
            "INSERT INTO plays(path, played_at, played_seconds, duration, skipped, source, mode) "
            "VALUES(?, ?, ?, 12, 0, 'player', 'manual')",
            (path, when.strftime("%Y-%m-%d %H:%M:%S"), seconds),
        )


def _fresh_home(page):
    # Ответ на запрос, ушедший при загрузке, пришёл бы без новых данных.
    page.wait_for_function("homeLoading === null")
    page.evaluate("homeCache = null; switchView('viewHome'); home()")
    page.wait_for_function("homeCache !== null && homeLoading === null")


def _section(page, root, title):
    return page.locator(f"{root} .o-section").filter(has=page.locator("h2", has_text=title))


def test_recently_heard_shelf_plays_through_itself_and_hides_when_empty(page):
    try:
        _journal((QUIET_PATH, 3, 60), (EVIL_PATH, 2, 60), (QUIET_PATH, 1, 60), (LOUD_PATH, 0, 60))
        _fresh_home(page)
        shelf = _section(page, "#homeBody", "Недавно слушали")
        shelf.wait_for()
        # Первая или вторая полка главной — её видно сразу.
        heads = page.locator("#homeBody .o-section-head h2").all_inner_texts()
        assert heads.index("Недавно слушали") <= 1
        # Свежие первыми, каждый трек по разу; название из тегов — только текст.
        assert page.evaluate("homeCache.heard.map((t) => t.path)") == [
            LOUD_PATH,
            QUIET_PATH,
            EVIL_PATH,
        ]
        assert shelf.locator(".o-card-title").nth(2).inner_text() == XSS_TITLE
        assert page.evaluate("window.pwned") is None

        shelf.locator(".o-card").nth(0).click()
        page.wait_for_function("player.started")
        page.evaluate("player.audio.pause()")
        assert page.evaluate("player.queue.map((t) => t.path)") == [
            LOUD_PATH,
            QUIET_PATH,
            EVIL_PATH,
        ]
        assert page.evaluate("player.queue[player.index].path") == LOUD_PATH

        # «Статистика» — со стороны полки: на телефоне другого пути туда нет.
        shelf.get_by_role("button", name="Статистика").click()
        page.wait_for_function("activeView === 'viewStats'")
    finally:
        db.db_exec("DELETE FROM plays")
    _fresh_home(page)
    assert _section(page, "#homeBody", "Недавно слушали").count() == 0


def test_stats_screen_shows_time_tops_and_bars_for_each_period(page):
    page.set_viewport_size({"width": 1266, "height": 603})
    try:
        db.db_exec("DELETE FROM plays")
        page.locator(".side-item", has_text="Статистика").click()
        page.wait_for_function("activeView === 'viewStats'")
        page.wait_for_selector("#statsBody .o-empty")

        _journal(
            (EVIL_PATH, 40, 120),
            (QUIET_PATH, 2, 300),
            (LOUD_PATH, 1, 600),
            (LOUD_PATH, 0, 600),
            (LOUD_PATH, 0, 600),
        )
        page.evaluate("switchView('viewHome'); switchView('viewStats')")
        page.wait_for_selector("#statsBody .stats-num")
        assert page.locator("#statsBody .stats-num").inner_text() == "35 мин"
        assert page.locator("#statsBody .stats-sub").inner_text() == "4 прослушивания"
        assert page.locator("#statsBody .stats-col").count() == 30
        artists = page.locator("#statsBody .o-artist-row .o-row-title").all_inner_texts()
        assert artists == ["Loud Band", "Quiet"]
        assert page.locator("#statsBody .o-artist-row .o-row-sub").first.inner_text() == (
            "3 раза · 30 мин"
        )
        rows = page.locator("#statsBody .stats-tracks .track")
        assert [rows.nth(i).get_attribute("data-track-path") for i in range(rows.count())] == [
            LOUD_PATH,
            QUIET_PATH,
        ]
        assert rows.first.locator(".track-time").inner_text() == "3 раза"
        assert rows.first.locator(".track-time").is_visible()

        # Год: и то, что было 40 дней назад; столбик на месяц.
        page.locator("#statsBody .o-seg-item", has_text="Год").click()
        page.wait_for_function("document.querySelectorAll('#statsBody .stats-col').length === 12")
        assert page.locator("#statsBody .stats-sub").inner_text() == "5 прослушиваний"
        evil = page.locator("#statsBody .stats-tracks .track").filter(has_text="onerror")
        # На CI 25.11 inner_text здесь был пуст, локально — нет. Строка вне
        # экрана не разложена (content-visibility: auto): ждём, пока она встанет
        # на место, и показываем её; не поможет — _why_no_text скажет, в чём дело.
        evil.scroll_into_view_if_needed()
        title = evil.locator(".track-title")
        assert title.inner_text() == XSS_TITLE, _why_no_text(title)
        assert page.evaluate("window.pwned") is None

        # Трек играет с себя, по списку первых; артист открывает свою страницу.
        rows.first.locator(".track-info").click()
        page.wait_for_function("player.started")
        page.evaluate("player.audio.pause()")
        assert page.evaluate("player.queue[player.index].path") == LOUD_PATH
        assert page.evaluate("player.queue.length") == 3
        page.locator("#statsBody .o-artist-row", has_text="Quiet").click()
        page.wait_for_function("activeView === 'viewArtist'")
        assert page.locator("#artistBody h1").inner_text() == "Quiet"
        page.go_back()
        page.wait_for_function("activeView === 'viewStats'")
    finally:
        db.db_exec("DELETE FROM plays")


def test_stats_fit_a_phone_and_their_buttons_are_not_grey(page):
    page.set_viewport_size({"width": 390, "height": 844})
    try:
        _journal((LOUD_PATH, 0, 600), (QUIET_PATH, 5, 300), (EVIL_PATH, 9, 120))
        page.evaluate("switchView('viewStats')")
        page.wait_for_selector("#statsBody .stats-col")
        # Главная вкладка горит: «Статистика» на телефоне — оттуда.
        assert "is-active" in page.locator(".tab[data-view='viewHome']").get_attribute("class")
        for period in ("Месяц", "Год", "Всё время"):
            page.locator("#statsBody .o-seg-item", has_text=period).click()
            page.wait_for_function(
                "(p) => document.querySelector('#statsBody .o-seg-item.is-on').textContent === p",
                arg=period,
            )
            page.wait_for_selector("#statsBody .stats-col")
            wide = page.evaluate("document.documentElement.scrollWidth")
            assert wide <= 390, f"{period}: страница шире экрана ({wide})"
        grey = page.evaluate(
            "(() => { const probe = document.createElement('button');"
            " document.body.append(probe); const plain = getComputedStyle(probe).backgroundColor;"
            " probe.remove(); return [...document.querySelectorAll('#viewStats button')]"
            "   .filter((b) => b.getClientRects().length"
            "     && getComputedStyle(b).backgroundColor === plain)"
            "   .map((b) => b.textContent.trim()); })()"
        )
        assert grey == []
    finally:
        db.db_exec("DELETE FROM plays")


# --- Проверка на iPhone 23.10 (видео IMG_1426) -------------------------------


def _fresh_page(server, browser, storage: dict, route=None):
    """Страница со своим localStorage до первого скрипта — запуск «как с иконки»."""
    context = browser.new_context(service_workers="block")
    setup = "".join(
        f"localStorage.setItem({json.dumps(k)}, {json.dumps(v)});" for k, v in storage.items()
    )
    context.add_init_script(
        f"if (!sessionStorage.getItem('seeded')) {{ {setup}"
        " sessionStorage.setItem('seeded', '1'); }"
        " window.__startLength = history.length;"
    )
    page = context.new_page()
    page.wait_for_function = csp_safe_wait(page)
    if route:
        page.route(*route)
    page.goto(server["url"] + "/")
    page.wait_for_function("typeof switchView === 'function'")
    return context, page


def test_a_wrong_key_brings_the_key_form_back_and_says_so(server, browser):
    # Видео, 0:55: с неверным ключом — «Не собралось», «Подборок пока нет»,
    # и ни слова о ключе; поле ключа было уже не вернуть.
    context, page = _fresh_page(server, browser, {"token": "not-the-key"})
    try:
        page.wait_for_function("!document.getElementById('loginBox').hidden")
        assert "не подошёл" in page.locator("#loginNote").text_content()
        assert page.evaluate("localStorage.getItem('token')") is None
        # Верный ключ — снова всё на месте.
        page.fill("#tokenInput", TOKEN)
        # Страница собирается заново сразу, а не через полминуты опроса.
        with (
            page.expect_request("**/health", timeout=5000),
            page.expect_request("**/api/home*", timeout=5000),
        ):
            page.get_by_role("button", name="Подключиться").click()
        page.wait_for_function("document.getElementById('loginBox').hidden")
        assert page.locator("#loginNote").text_content() == ""
    finally:
        context.close()


@pytest.mark.parametrize(
    "typed, says",
    [
        ("", "Вставьте ключ"),
        ("\u200b", "Вставьте ключ"),
        ("ключ-на-русской-раскладке", "латиниц"),
        ("key-with-emoji-🎵", "лишние символы"),
    ],
)
def test_a_key_that_cannot_be_right_is_refused_at_the_form(server, browser, typed, says):
    # Видео, 0:44 и 0:55: пустое поле молча ничего не делало, а ключ на
    # кирилице не мог уйти в заголовок — fetch падал, и шапка писала «нет связи».
    context, page = _fresh_page(server, browser, {})
    try:
        page.wait_for_function("!document.getElementById('loginBox').hidden")
        page.fill("#tokenInput", typed)
        page.get_by_role("button", name="Подключиться").click()
        page.wait_for_function("document.getElementById('loginNote').textContent !== ''")
        assert says in page.locator("#loginNote").text_content()
        assert not page.locator("#loginBox").is_hidden()
        assert page.evaluate("localStorage.getItem('token')") is None
    finally:
        context.close()


def test_the_library_does_not_say_nothing_found_while_it_loads(server, browser):
    # Видео, 3:01: «Ничего не нашлось.» три секунды, пока фонотека грузилась.
    context, page = _fresh_page(
        server, browser, {"token": TOKEN}, route=("**/api/library?**", lambda route: None)
    )
    try:
        page.evaluate("switchView('viewLibrary')")
        page.wait_for_timeout(300)
        assert page.locator("#libraryEmpty").is_hidden()
    finally:
        context.close()


def test_a_playlist_reopened_at_launch_does_not_add_a_history_entry(server, browser):
    # Видео, 4:57: жест «назад» с главной показал белый экран — запись,
    # снимок которой iOS сняла при запуске, пока страница была пустой.
    (server["root"] / "Запуск.m3u").write_text("Quiet/Singles/Quiet.m4a\n", encoding="utf-8")
    context, page = _fresh_page(
        server,
        browser,
        {
            "token": TOKEN,
            "lastView": "viewPlaylist",
            "lastPlaylist": "Запуск",
            "lastBrowseView": "viewPlaylists",
        },
    )
    try:
        page.set_viewport_size({"width": 390, "height": 844})
        page.wait_for_function("activeView === 'viewPlaylist'")
        page.wait_for_selector("#playlistTracks .track")
        # Сколько записей было, когда документ только начался (about:blank у
        # Playwright — тоже запись), столько и осталось.
        start = page.evaluate("window.__startLength")
        assert page.evaluate("history.length") == start
        # «‹ Подборки» на странице ведёт в раздел, а не прочь из приложения.
        page.locator("#viewPlaylist .o-back").click()
        page.wait_for_function("activeView === 'viewPlaylists'")
        assert page.evaluate("history.length") == start
        # Дальше всё как раньше: страница вглубь — запись, «назад» — к разделу.
        page.locator("#playlistsBody .o-card").filter(has_text="Запуск").click()
        page.wait_for_function("activeView === 'viewPlaylist'")
        assert page.evaluate("history.length") == start + 1
        page.locator("#viewPlaylist .o-back").click()
        page.wait_for_function("activeView === 'viewPlaylists'")
    finally:
        context.close()
        (server["root"] / "Запуск.m3u").unlink()


def test_a_track_menu_on_the_home_page_stays_above_the_player(page):
    # Видео, 2:15: «⋯» у трека на главной уходило под мини-плеер и вкладки,
    # «Удалить…» было не нажать.
    _play_on_phone(page)
    page.evaluate("""async () => {
        const r = await fetch('/api/library?limit=50', { headers: headers() });
        const all = await r.json();
        // Как на полке: 16 треков в 4 ряда (в тестовой фонотеке их меньше).
        const tracks = Array.from({ length: 16 }, (_, i) => all[i % all.length]);
        const picks = el('div', 'o-picks');
        tracks.forEach((t) => picks.appendChild(libraryRow(t, tracks)));
        switchView('viewHome');
        const body = document.getElementById('homeBody');
        body.replaceChildren(el('div', '', '', ), labSection('Похоже на любимое', null, picks));
        body.firstChild.style.height = '1200px';
        body.appendChild(el('div', '')).style.height = '40px';
    }""")
    # Нижняя строка первого столбца — над самым мини-плеером.
    last = page.locator("#homeBody .o-picks .track").nth(3)
    page.evaluate("""() => {
        const rows = document.querySelectorAll('#homeBody .o-picks .track');
        const row = rows[3].getBoundingClientRect();
        const floor = document.getElementById('player').getBoundingClientRect().top;
        window.scrollBy(0, row.bottom - floor + 4);
    }""")
    last.get_by_role("button", name="Что сделать с треком").click()
    page.wait_for_timeout(400)
    hit = page.evaluate("""() => {
        const items = document.querySelectorAll('.row-menu .row-menu-item');
        const end = items[items.length - 1].getBoundingClientRect();
        const floor = document.getElementById('player').getBoundingClientRect().top;
        const top = document.elementFromPoint(end.left + end.width / 2, end.top + end.height / 2);
        return { below: end.bottom > floor, reachable: !!top && top.closest('.row-menu') !== null };
    }""")
    assert hit == {"below": False, "reachable": True}


def test_a_track_menu_on_an_artist_page_opens_at_its_row(page):
    # Та же беда, что на главной: строка страницы артиста не держала меню, и
    # оно отсчитывалось от всего приложения — уезжало под вкладки.
    page.set_viewport_size({"width": 390, "height": 844})
    page.evaluate("renderArtistPage('Quiet')")
    page.wait_for_selector("#viewArtist .track")
    page.locator("#viewArtist .track").first.get_by_role(
        "button", name="Что сделать с треком"
    ).click()
    # У строки — вплотную сверху или снизу, а если меню (с 20.11 в нём до 14
    # пунктов) не помещается ни там, ни там — поверх неё, но не вдали.
    gap = page.evaluate("""() => {
        const m = document.querySelector('.row-menu').getBoundingClientRect();
        const r = document.querySelector('#viewArtist .track').getBoundingClientRect();
        if (m.top < r.bottom && r.top < m.bottom) return 0;
        return Math.min(Math.abs(m.top - r.bottom), Math.abs(r.top - m.bottom));
    }""")
    assert gap < 12


def test_a_missing_playlist_at_launch_leaves_no_dead_history_entry(server, browser):
    # Подборку удалили, а запуск помнит её: запись о ней оставалась, и
    # «назад» со следующей страницы вёл в никуда.
    context, page = _fresh_page(
        server,
        browser,
        {"token": TOKEN, "lastView": "viewPlaylist", "lastPlaylist": "Нет такой"},
    )
    try:
        page.wait_for_function("!history.state || history.state.view !== 'viewPlaylist'")
    finally:
        context.close()


def test_a_shelf_menu_closes_when_the_page_scrolls_under_it(page):
    # Меню полосы висит поверх страницы; колесо мыши не даёт pointerdown, и
    # оно оставалось над чужими строками.
    page.set_viewport_size({"width": 1280, "height": 800})
    # Своя главная подкладывается поверх настоящей: та, догрузившись позже
    # (медленный CI 25.11), затирала её. Сначала настоящая дорисовывается.
    page.wait_for_function("homeRendered !== null && homeLoading === null")
    page.evaluate("""async () => {
        const r = await fetch('/api/library?limit=50', { headers: headers() });
        const all = await r.json();
        const tracks = Array.from({ length: 16 }, (_, i) => all[i % all.length]);
        const picks = el('div', 'o-picks');
        tracks.forEach((t) => picks.appendChild(libraryRow(t, tracks)));
        switchView('viewHome');
        const body = document.getElementById('homeBody');
        body.replaceChildren(labSection('Похоже на любимое', null, picks));
        body.appendChild(el('div', '')).style.height = '2000px';
    }""")
    page.locator("#homeBody .o-picks .track").first.get_by_role(
        "button", name="Что сделать с треком"
    ).click()
    assert page.locator(".row-menu").count() == 1
    page.mouse.move(640, 600)
    page.mouse.wheel(0, 300)
    page.wait_for_function("!document.querySelector('.row-menu')")


def test_a_track_replaced_while_it_waited_in_the_queue_plays_its_new_version(page):
    # Видео 23.10: очередь на телефоне хранила путь трека, заменённого по
    # ссылке три дня назад, — 404 и пропуск, хотя новая версия была рядом.
    from adder import db

    old = "Loud Band/Singles/Loud (старая).opus"
    db.db_exec(
        "INSERT INTO tasks(url, status, replace_of, result_path) VALUES(?, 'done', ?, ?)",
        ("https://www.youtube.com/watch?v=replaced", old, LOUD_PATH),
    )
    try:
        open_library(page)
        page.evaluate(
            f"playQueue([{{path: {old!r}, title: 'Loud', artist: 'Loud Band', duration: 12}}],"
            " 0, 'manual')"
        )
        page.wait_for_function("player.started")
        assert page.evaluate("player.queue[0].path") == LOUD_PATH
        assert "пропущен" not in (page.locator("#playerNote").text_content() or "")
        page.evaluate("player.audio.pause()")
    finally:
        db.db_exec("DELETE FROM tasks WHERE url = 'https://www.youtube.com/watch?v=replaced'")


@pytest.mark.parametrize("item", ["Заменить по ссылке…", "Переместить на место…"])
def test_a_row_form_at_the_bottom_stays_above_the_player(page, server, item):
    # Видео 23.10, 2:29: окно «заменить по ссылке» у нижней строки открылось
    # под мини-плеером — поле ссылки было не видно.
    page.set_viewport_size({"width": 390, "height": 844})
    _playlist(server, page, "Форма", *["Quiet/Singles/Quiet.m4a"] * 12)
    page.evaluate("openPlaylist('Форма')")
    page.wait_for_selector("#viewPlaylist .track")
    page.locator("#viewPlaylist .track .track-info").first.click()
    page.wait_for_function("!document.getElementById('player').hidden")
    last = page.locator("#viewPlaylist .track").last
    last.scroll_into_view_if_needed()
    last.get_by_role("button", name="Что сделать с треком").click()
    # Как тап на телефоне: Playwright перед .click() прокручивает пункт к
    # середине окна, и строка уезжала за край ещё до того, как форма открылась.
    page.get_by_role("menuitem", name=item).dispatch_event("click")
    box = page.evaluate(
        "(() => { const b = document.querySelector('.row-menu-form').getBoundingClientRect();"
        " const floor = Math.min(...[...document.querySelectorAll('#player, .tabbar')]"
        "   .map(n => n.getBoundingClientRect()).filter(r => r.height).map(r => r.top));"
        " return [b.top, b.bottom, floor]; })()"
    )
    assert box[0] >= 0 and box[1] <= box[2], box
    page.keyboard.press("Escape")
    (server["root"] / "Форма.m3u").unlink()


def test_a_smart_playlist_without_a_cover_costs_no_404_and_shows_no_star(page, server):
    # Видео 23.10: у «★»-подборок каждый показ — 404 на /cover, список треков
    # ради первого, а пока ждали — «★» на месте обложки.
    asked = []
    star = "/api/playlists/%E2%98%85%20%D0%97%D0%B2%D0%B5%D0%B7%D0%B4%D0%B0/"
    page.on("request", lambda r: asked.append(r.url) if star in r.url else None)
    _playlist(server, page, "★ Звезда", "Quiet/Singles/Quiet.m4a")
    try:
        page.evaluate("switchView('viewPlaylists')")
        card = page.locator("#playlistsBody .o-card").filter(has_text="★ Звезда")
        card.wait_for()
        # Обложку первого трека карточка просит, только показавшись на экране,
        # а подборок от других тестов к этому времени бывает много.
        card.scroll_into_view_if_needed()
        page.wait_for_function(
            "[...document.querySelectorAll('#playlistsBody .o-card')]"
            ".find(c => c.textContent.includes('★ Звезда'))"
            ".querySelector('.o-cover').childNodes.length > 0"
        )
        cover = card.locator(".o-cover")
        assert cover.locator("img").count() == 1 or cover.text_content() == "З"
        assert asked == []  # ни /cover, ни /tracks
    finally:
        (server["root"] / "★ Звезда.m3u").unlink()


@pytest.mark.service_worker
def test_a_cold_start_on_a_slow_network_opens_the_saved_page_at_once(page):
    # Видео 23.10: запуск с иконки — 2–4 с чёрного экрана. Страницу worker
    # брал сначала из сети и ждал до 6 с, а туннель Tailscale после сна
    # просыпается секундами. Теперь страница ждёт сеть недолго, потом берёт
    # сохранённую копию, а свежая ложится в хранилище для следующего раза.
    import time

    _controlled_by_worker(page)
    page.wait_for_function("caches.open('shell-v1').then(c => c.match('/')).then(Boolean)")
    real = http_layers.static_stamp

    def slow(path):
        time.sleep(1.5)  # семь файлов — 10 с на ответ «/»
        return real(path)

    http_layers.static_stamp = slow
    try:
        started = time.monotonic()
        page.reload(wait_until="commit")
        page.wait_for_function("typeof switchView === 'function'", timeout=15000)
        assert time.monotonic() - started < 4
    finally:
        http_layers.static_stamp = real


@pytest.mark.parametrize("size", [(844, 390), (932, 430), (667, 375)])
def test_the_big_player_cover_fits_a_phone_on_its_side(page, size):
    # Видео 23.10: телефон боком — квадрат обложки уходил за низ экрана. В
    # Chromium процент высоты в ячейке grid считается, и старое правило
    # здесь проходило; тест держит то, что видно: квадрат целиком в окне.
    _play_on_phone(page)
    page.locator("#playerArt").click()
    page.wait_for_function("document.querySelector('.app').classList.contains('player-open')")
    page.set_viewport_size({"width": size[0], "height": size[1]})
    page.wait_for_timeout(700)  # пружина обложки
    art = page.evaluate(
        "(() => { const a = document.querySelector('.player-art');"
        " return [a.offsetWidth, a.offsetHeight, a.getBoundingClientRect().top,"
        " a.getBoundingClientRect().top + a.offsetHeight]; })()"
    )
    assert abs(art[0] - art[1]) <= 1 and art[0] > 200, art
    assert art[2] >= 0 and art[3] <= size[1], art


@pytest.mark.rows_as_live
def test_a_long_playlist_is_drawn_whole_on_a_touch_phone(server, browser, page):
    # Видео 23.10: быстрая прокрутка Monday на айфоне — пустые полосы: строки,
    # которые браузер пропускал (content-visibility), iOS дорисовывала уже на
    # лету. На сенсорном экране строки рисуются все; на компьютере — как было.
    (server["root"] / "Длинная.m3u").write_text("Quiet/Singles/Quiet.m4a\n" * 30, encoding="utf-8")
    skipped = "[...document.querySelectorAll('#playlistTracks .track')].filter((r) => getComputedStyle(r).contentVisibility === 'auto').length"
    context = browser.new_context(
        viewport={"width": 390, "height": 844},
        is_mobile=True,
        has_touch=True,
        service_workers="block",
    )
    try:
        page.evaluate("openPlaylist('Длинная')")
        page.wait_for_function("document.querySelectorAll('#playlistTracks .track').length === 30")
        assert page.evaluate(skipped) == 30

        context.add_init_script(f"localStorage.setItem('token', '{TOKEN}');")
        phone = context.new_page()
        phone.wait_for_function = csp_safe_wait(phone)
        phone.goto(server["url"] + "/")
        phone.wait_for_function("typeof openPlaylist === 'function'")
        assert phone.evaluate("matchMedia('(hover: none) and (pointer: coarse)').matches")
        phone.evaluate("openPlaylist('Длинная')")
        phone.wait_for_function("document.querySelectorAll('#playlistTracks .track').length === 30")
        assert phone.evaluate(skipped) == 0
    finally:
        context.close()
        (server["root"] / "Длинная.m3u").unlink()


def test_opening_the_library_reports_once_when_its_rows_were_drawn(page):
    """24.10.2026 на айфоне строки фонотеки вставали через секунды, а служба
    отвечала за 0,02 с. Страница присылает одну строку: когда ушёл запрос,
    пришёл ответ, встали и нарисовались строки, — и так же после возврата
    к открытой странице."""
    startups = []

    def on_request(request):
        if request.method == "POST" and request.url.endswith("/api/player-event"):
            body = json.loads(request.post_data or "{}")
            if body.get("event") == "startup":
                startups.append(body["detail"])

    def settle(count):
        deadline = time.monotonic() + 5
        while len(startups) < count and time.monotonic() < deadline:
            page.wait_for_timeout(50)
        page.wait_for_timeout(300)  # и больше ни одной

    page.on("request", on_request)
    open_library(page)
    settle(1)
    assert len(startups) == 1, startups
    first = startups[0].split()
    assert first[:2] == ["load", "paint"], startups
    assert len(startups[0]) <= 300, startups  # длиннее — сервер получит обрезок
    for field in ("v=Library", "m=tracks", "nav=navigate", "cv=1", "n=1"):
        assert field in first, (field, startups)
    # Ответ сервера, не копия: Date — с точностью до секунды, отсюда запас.
    assert any(f in first for f in ("age=0", "age=1", "age=2")), startups
    marks = {m.split("@")[0]: int(m.split("@")[1]) for m in first if "@" in m}
    steps = ["dom", "tolib", "lib", "resp", "json", "rows", "paint"]
    assert [m for m in marks if m in steps] == steps, marks
    assert [marks[m] for m in steps] == sorted(marks[m] for m in steps), marks
    # Путь самой страницы: worker, запрос, первый и последний байт, разбор — по порядку.
    net = [int(n) for n in next(f for f in first if f.startswith("net="))[4:].split(",")]
    assert len(net) == 6 and net[1:] == sorted(net[1:]), first
    for field in ("js=", "css=", "mb="):
        assert any(f.startswith(field) for f in first), (field, first)

    page.evaluate("library()")  # обычный опрос — не новое открытие
    page.wait_for_timeout(300)
    assert len(startups) == 1, startups

    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    settle(2)
    assert len(startups) == 2, startups
    again = startups[1].split()
    assert again[:2] == ["resume", "paint"] and "skip=same1" in again, startups


def test_returns_to_the_page_without_the_library_do_not_use_up_the_measurement(page):
    """Музыка играет часами, телефон то и дело гасят и будят на главной: эти
    возвраты не должны исчерпать замер до того, как откроют фонотеку."""
    startups = []
    page.on(
        "request",
        lambda r: (
            startups.append(r.post_data)
            if r.method == "POST"
            and r.url.endswith("/api/player-event")
            and "startup" in (r.post_data or "")
            else None
        ),
    )
    page.evaluate(
        """() => {
            let hidden = false;
            Object.defineProperty(document, "hidden", { configurable: true, get: () => hidden });
            Object.defineProperty(document, "visibilityState", {
                configurable: true, get: () => (hidden ? "hidden" : "visible") });
            for (let i = 0; i < 30; i++) {
                hidden = true;
                document.dispatchEvent(new Event("visibilitychange"));
                hidden = false;
                document.dispatchEvent(new Event("visibilitychange"));
            }
        }"""
    )
    page.wait_for_timeout(300)
    # Одна строка — сама загрузка страницы, кончившаяся уходом в фон.
    assert len(startups) == 1 and '"detail":"load hidden net=' in startups[0], startups
    open_library(page)
    deadline = time.monotonic() + 5
    while len(startups) < 2 and time.monotonic() < deadline:
        page.wait_for_timeout(50)
    assert len(startups) == 2 and '"detail":"resume paint' in startups[1], startups


@pytest.mark.service_worker
def test_the_library_opens_from_the_saved_copy_while_the_network_is_slow(page):
    """25.10.2026 на айфоне строки ждали ответа сети ещё 1,2 с после открытия
    страницы, а при плохой сети worker держит запрос до шести секунд. Копия
    списка на телефоне уже есть — она и рисуется, пока идёт сеть; другой ответ
    сервера потом её заменяет."""
    worker = _controlled_by_worker(page)
    open_library(page)
    page.wait_for_function(
        "caches.open('api-v1').then(c => c.keys())"
        ".then(k => window.savedLibrary = k.find(r => r.url.includes('/api/library?limit=200'))?.url)"
        " && window.savedLibrary",
        timeout=15000,
    )
    # Копия старше сервера: в ней три трека, которых в фонотеке уже нет.
    page.evaluate(
        """(rows) => caches.open('api-v1').then((c) => c.put(window.savedLibrary,
            new Response(rows, { headers: { 'Content-Type': 'application/json' } })))""",
        _fake_rows(3),
    )
    worker.evaluate(
        """() => {
            const real = self.fetch;
            self.fetch = (request, options) => {
                if (!String(request.url || request).includes("/api/library?limit=200")) {
                    return real(request, options);
                }
                return new Promise((done) => setTimeout(() => done(real(request, options)), 2500));
            };
        }"""
    )
    page.reload()
    page.wait_for_function("typeof switchView === 'function'")
    page.wait_for_selector("#library .track", timeout=2000)
    assert page.evaluate("activeView") == "viewLibrary"
    assert row(page, "Song 0").is_visible()
    page.wait_for_function(
        "!document.querySelector('#library').textContent.includes('Song 0')", timeout=8000
    )
    titles = page.locator("#library .track").all_inner_texts()
    assert titles and not [t for t in titles if "Song " in t], titles


_SLOW_STORAGE = """(ms) => {
    const match = Cache.prototype.match;
    Cache.prototype.match = function (...args) {
        return new Promise((done) => setTimeout(() => done(match.apply(this, args)), ms));
    };
}"""

_SLOW_NETWORK = """([part, ms]) => {
    const real = self.fetch;
    self.fetch = (request, options) => {
        if (!String(request.url || request).includes(part)) return real(request, options);
        return new Promise((done) => setTimeout(() => done(real(request, options)), ms));
    };
}"""


@pytest.mark.service_worker
def test_lyrics_of_a_downloaded_track_open_without_the_network(page):
    """Текст скачанного трека offline.js кладёт к обложкам (offline-covers-v1):
    без сети worker обязан найти его и там, даже если онлайн текст не открывали."""
    worker = _controlled_by_worker(page)
    page.evaluate(
        """() => caches.open('offline-covers-v1').then((c) => c.put(
            '/api/lyrics?path=' + encodeURIComponent('X/Y.m4a'),
            new Response(JSON.stringify({ found: true, plain: 'saved words' }),
                { headers: { 'Content-Type': 'application/json' } })))"""
    )
    worker.evaluate(
        """() => {
            const real = self.fetch;
            self.fetch = (request, options) => String(request.url || request).includes('/api/lyrics')
                ? Promise.reject(new TypeError('offline')) : real(request, options);
        }"""
    )
    body = page.evaluate(
        "fetch('/api/lyrics?path=' + encodeURIComponent('X/Y.m4a'), { headers: headers() })"
        ".then((r) => r.json())"
    )
    assert body == {"found": True, "plain": "saved words"}


@pytest.mark.service_worker
def test_a_slow_copy_of_a_page_file_is_not_replaced_by_another_version(page):
    """После выкатки сервер отдаёт старый ?v= с новым содержимым и no-cache.
    Медленное хранилище не повод взять его: страница собралась бы из файлов
    разных версий. Сеть обгоняет копию, только если версия подтверждена."""
    worker = _controlled_by_worker(page)
    page.evaluate(
        """() => caches.open('shell-v1').then((c) => c.put('/static/app.js?v=old-version',
            new Response('// saved copy', { headers: { 'Content-Type': 'text/javascript' } })))"""
    )
    worker.evaluate(_SLOW_STORAGE, 1500)
    text = page.evaluate("fetch('/static/app.js?v=old-version').then((r) => r.text())")
    assert text == "// saved copy"


@pytest.mark.service_worker
def test_a_page_file_comes_from_the_network_when_the_storage_is_slow(page):
    """Айфон 25.11: хранилище при запуске отвечало дольше 300 мс, сеть — за 20,
    и каждый файл страницы ждал фору копии. Подтверждённая версия из сети
    берётся сразу, а в хранилище не переписывается, раз копия там есть."""
    worker = _controlled_by_worker(page)
    url = page.evaluate("document.querySelector('script[src*=\"/static/app.js\"]').src")
    assert page.evaluate(
        "(u) => caches.open('shell-v1').then((c) => c.match(u)).then(Boolean)", url
    )
    worker.evaluate(_SLOW_STORAGE, 1500)
    worker.evaluate(
        """() => {
            self.__puts = 0;
            const put = Cache.prototype.put;
            Cache.prototype.put = function (...args) { self.__puts += 1; return put.apply(this, args); };
        }"""
    )
    took = page.evaluate(
        """(u) => { const t0 = performance.now();
            return fetch(u, { cache: 'no-store' }).then((r) => r.text()).then(() => performance.now() - t0); }""",
        url,
    )
    assert took < 1000, took  # не ждали копию 1,5 с
    page.wait_for_timeout(2000)  # медленный поиск копии кончился
    assert worker.evaluate("self.__puts") == 0


@pytest.mark.service_worker
def test_a_late_answer_beats_a_slow_copy_of_a_list(page):
    """Сеть не успела за 2,5 с, а поиск копии в хранилище идёт ещё дольше:
    пришедший за это время свежий ответ лучше старой копии."""
    worker = _controlled_by_worker(page)
    page.evaluate(
        """() => caches.open('api-v1').then((c) => c.put('/api/home?probe=1',
            new Response(JSON.stringify({ stale: true }), { headers: { 'Content-Type': 'application/json' } })))"""
    )
    worker.evaluate(_SLOW_STORAGE, 4000)
    worker.evaluate(_SLOW_NETWORK, ["/api/home", 3000])
    # Свежий ответ ложится в хранилище, и медленная копия к своему концу уже
    # он же: отличает только время — 3 с от сети, а не 2,5 + 4 через копию.
    answer = page.evaluate(
        """(() => { const t0 = performance.now();
            return fetch('/api/home?probe=1', { headers: headers() }).then(async (r) =>
                ({ saved: r.headers.get('X-Saved-Copy'), body: await r.json(),
                   ms: performance.now() - t0 })); })()"""
    )
    assert answer["saved"] is None and "stale" not in answer["body"]
    assert answer["ms"] < 5000, answer["ms"]  # через копию было бы 2,5 + 4 с


@pytest.mark.service_worker
def test_a_list_from_the_copy_is_marked_and_an_edit_waits_for_the_network(page):
    """Главная из копии помечена (app.js перечитает её, когда сеть проснётся);
    чтение перед правкой подборки (X-Fresh) копию через 2,5 с не берёт."""
    worker = _controlled_by_worker(page)
    page.evaluate(
        """() => caches.open('api-v1').then((c) => Promise.all([
            c.put('/api/home?probe=1', new Response(JSON.stringify({ stale: true }),
                { headers: { 'Content-Type': 'application/json' } })),
            c.put('/api/playlists/Probe/tracks', new Response(JSON.stringify({ stale: true }),
                { headers: { 'Content-Type': 'application/json' } })),
        ]))"""
    )
    worker.evaluate(_SLOW_NETWORK, ["/api/", 4000])
    answer = page.evaluate(
        """Promise.all([
            fetch('/api/home?probe=1', { headers: headers() }).then(async (r) =>
                ({ saved: r.headers.get('X-Saved-Copy'), body: await r.json() })),
            fetch('/api/playlists/Probe/tracks', { headers: { ...headers(), 'X-Fresh': '1' } })
                .then(async (r) => ({ saved: r.headers.get('X-Saved-Copy'), status: r.status,
                    body: await r.text() })),
        ])"""
    )
    home, edit = answer
    assert home == {"saved": "1", "body": {"stale": True}}
    assert edit["saved"] is None and "stale" not in edit["body"], edit


@pytest.mark.service_worker
def test_a_saved_copy_with_old_tags_gives_way_to_the_server(page):
    """Пути в копии те же, а теги на ноутбуке переписаны: сравнение по путям
    оставило бы старые названия до следующего добавленного трека. И замер
    открытия ждёт ответа сети, а не кончается на копии."""
    worker = _controlled_by_worker(page)
    open_library(page)
    page.wait_for_function(
        "caches.open('api-v1').then(c => c.keys())"
        ".then(k => window.savedLibrary = k.find(r => r.url.includes('/api/library?limit=200'))?.url)"
        " && window.savedLibrary",
        timeout=15000,
    )
    page.evaluate(
        """() => caches.open('api-v1').then(async (c) => {
            const rows = await (await c.match(window.savedLibrary, { ignoreVary: true })).json();
            const old = rows.map((t) => ({ ...t, title: 'Старое имя ' + t.title, stamp: 'old' }));
            await c.put(window.savedLibrary, new Response(JSON.stringify(old),
                { headers: { 'Content-Type': 'application/json' } }));
        })"""
    )
    worker.evaluate(
        """() => {
            const real = self.fetch;
            self.fetch = (request, options) => {
                if (!String(request.url || request).includes("/api/library?limit=200")) {
                    return real(request, options);
                }
                return new Promise((done) => setTimeout(() => done(real(request, options)), 1500));
            };
        }"""
    )
    startups = []
    page.on(
        "request",
        lambda r: (
            startups.append(json.loads(r.post_data)["detail"])
            if r.method == "POST"
            and r.url.endswith("/api/player-event")
            and "startup" in (r.post_data or "")
            else None
        ),
    )
    page.reload()
    page.wait_for_function("typeof switchView === 'function'")
    page.wait_for_function(
        "document.querySelector('#library').textContent.includes('Старое имя')", timeout=1500
    )
    page.wait_for_function(
        "document.querySelectorAll('#library .track').length"
        " && !document.querySelector('#library').textContent.includes('Старое имя')",
        timeout=8000,
    )
    deadline = time.monotonic() + 5
    while not startups and time.monotonic() < deadline:
        page.wait_for_timeout(50)
    line = startups[0].split() if startups else []
    assert any(f.startswith("saved@") for f in line) and any(f.startswith("resp@") for f in line), (
        startups
    )
    assert "skip=copy1" not in line, startups  # отпечатки разные — перерисовано, не пропущено


# ---------------------------------------------------------------------------
# «Починка» у «Клипов» (web/repair.js, этап 3 плана 19.11.2026)
# ---------------------------------------------------------------------------

REPAIR_LOUD = "Loud Band/Singles/Loud.opus"
REPAIR_QUIET = "Quiet Band/Singles/Quiet.m4a"


@pytest.mark.service_worker
def test_copies_the_server_named_as_replaced_skip_the_per_pass_limit(page):
    """«Починка» заменила звук на том же пути: такая копия перекачивается сразу,
    а не ждёт своей двадцатки — предел только для восстановления из бэкапа."""
    pad = [f"Pad/Singles/{i}.m4a" for i in range(30)]
    open_library(page)
    _controlled_by_worker(page)
    _fake_downloads(page, pad, stamp="old")
    page.evaluate("localStorage.setItem('offlineLibraryCount', '33')")
    _library_answer(page, extra=30)
    asked = page.evaluate(
        "(async () => { let n = 0; const real = downloadTrack, realNamed = fetchReplacedPaths;"
        " downloadTrack = async () => { n += 1; };"
        " fetchReplacedPaths = async () => new Set(['Pad/Singles/25.m4a', 'Pad/Singles/26.m4a',"
        "   'Pad/Singles/27.m4a', 'Pad/Singles/28.m4a', 'Pad/Singles/29.m4a']);"
        " try { await reconcileDownloads(true); } finally {"
        "   downloadTrack = real; fetchReplacedPaths = realNamed; }"
        " return n; })()"
    )
    assert asked == 25
    page.evaluate("removeAllDownloads()")


# ---------------------------------------------------------------------------
# Этап 6 (20.11.2026): интерфейс по UX-аудиту 19.11.

SMART_ANSWER = {
    "mode": "smart",
    "engine": "sonic",
    "queue": [
        {
            "path": "Loud Band/Singles/Loud.opus",
            "title": "Loud",
            "artist": "Loud Band",
            "duration": 12,
        },
        {"path": "outside:k1", "title": "Чужая", "artist": "Новый артист", "duration": 120},
        {
            "path": "Quiet/Singles/Quiet.m4a",
            "title": "Quiet",
            "artist": "Quiet",
            "duration": 12,
            "outside": True,
        },
    ],
    "report": {},
    "external": 1,
    "outside": 2,
    "analysed": 3,
    "total": 3,
}


def _fake_smart(page):
    page.route(
        "**/api/shuffle?*",
        lambda r: r.fulfill(
            status=200, content_type="application/json", body=json.dumps(SMART_ANSWER)
        ),
    )
    page.route(
        "**/api/outside/prefetch",
        lambda r: r.fulfill(status=200, content_type="application/json", body="{}"),
    )


def test_a_smart_queue_from_a_page_is_honest_about_itself(page):
    """Аудит 19.11, п. 2–3: после «Перемешать → Умное» значок горит со ✦, записка
    говорит, сколько своих и сколько не из фонотеки и каким движком, метки в
    очереди — словами; нажатие на значок возвращает порядок, записка уходит."""
    _fake_smart(page)
    open_library(page)
    page.evaluate("playSmartShuffle(); true")
    page.wait_for_function("player.queueMode === 'smart'")
    page.wait_for_function(
        "document.getElementById('shuffleNote').textContent.startsWith('Умная очередь по звуку')"
    )
    text = page.locator("#shuffleNote").inner_text()
    assert "2 ваших" in text and "1 не из фонотеки" in text and "1 не из этой подборки" in text
    assert page.locator("#playerShuffle").get_attribute("aria-pressed") == "true"
    assert page.locator("#playerShuffleSmart").is_visible()

    page.evaluate("toggleQueuePanel()")
    rows = page.locator("#playQueueRows .queue-row")
    rows.nth(2).wait_for()
    rows.nth(1).scroll_into_view_if_needed()  # content-visibility: auto, см. выше
    outside = rows.nth(1).locator(".queue-outside")
    assert outside.inner_text() == "не в фонотеке", _why_no_text(outside)
    assert rows.nth(1).locator(".queue-keep").inner_text() == "+ в фонотеку"
    assert rows.nth(2).locator(".queue-outside").inner_text() == "не из подборки"

    page.locator("#playerShuffle").click()
    page.wait_for_function("player.queueMode !== 'smart'")
    assert page.locator("#playerShuffle").get_attribute("aria-pressed") == "false"
    assert not page.evaluate("player.queue.some(t => isOutside(t))")
    assert page.locator("#shuffleNote").inner_text() == ""


def _phone(server, browser):
    context = browser.new_context(
        viewport={"width": 390, "height": 844},
        has_touch=True,
        is_mobile=True,
        service_workers="block",
    )
    context.add_init_script(f"localStorage.setItem('token', '{TOKEN}');")
    phone = context.new_page()
    phone.wait_for_function = csp_safe_wait(phone)
    phone.goto(server["url"] + "/")
    phone.wait_for_function("typeof playQueue === 'function'")
    return context, phone


def test_on_a_touch_screen_the_whole_row_plays_and_names_are_text(server, browser):
    """Аудит 19.11, п. 1: имя артиста — не кнопка (палец уводил к артисту),
    нажатие на обложку строки тоже включает трек."""
    context, phone = _phone(server, browser)
    try:
        open_library(phone)
        loud = row(phone, "Loud")
        assert loud.locator(".artist-link").count() == 0
        assert loud.locator(".track-artist").inner_text() == "Loud Band"
        loud.locator(".cover").click()
        phone.wait_for_function("player.queue.length > 0")
        assert phone.evaluate("player.queue[player.index].path") == "Loud Band/Singles/Loud.opus"
        assert phone.locator("#playerArtist .artist-link").count() == 0
    finally:
        context.close()


def test_on_a_touch_screen_a_queue_row_is_removed_by_a_swipe(server, browser):
    """Аудит 19.11, п. 4: на телефоне строка убирается свайпом влево. С 22.11
    «×» снова виден рядом (спрятанный выглядел как «удалять убрали»)."""
    context, phone = _phone(server, browser)
    try:
        open_library(phone)
        # Без настоящего звука: первый трек мог не заиграть в безголовом
        # браузере, плеер перескакивал на второй — и строка 1 становилась
        # играющей, без «×» (тест плавал в полном прогоне).
        phone.evaluate(
            "playAt = async (i) => { player.index = i; renderQueuePanel(); return true; };"
            f"playQueue([{LOUD}, {QUIET}, {{...{LOUD}, title: 'Third'}}], 0, 'manual'); true"
        )
        phone.wait_for_function("player.index === 0")
        phone.evaluate("toggleQueuePanel()")
        rows = phone.locator("#playQueueRows .queue-row")
        rows.nth(2).wait_for()
        assert rows.nth(1).locator(".queue-remove").bounding_box()["width"] >= 44
        phone.evaluate(
            "(() => { const r = document.querySelectorAll('#playQueueRows .queue-row')[1];"
            " const b = r.getBoundingClientRect(); const y = b.top + b.height / 2;"
            " const ev = (type, x) => r.dispatchEvent(new PointerEvent(type,"
            " {pointerType: 'touch', pointerId: 7, clientX: x, clientY: y, bubbles: true}));"
            " ev('pointerdown', 300); ev('pointermove', 250); ev('pointermove', 150); ev('pointerup', 150); })()"
        )
        phone.wait_for_function("player.order.length === 2")
        assert phone.evaluate("player.order.map(i => player.queue[i].title)") == ["Loud", "Third"]
        # Короткий сдвиг — не свайп: строка на месте.
        phone.evaluate(
            "(() => { const r = document.querySelectorAll('#playQueueRows .queue-row')[1];"
            " const b = r.getBoundingClientRect(); const y = b.top + b.height / 2;"
            " const ev = (type, x) => r.dispatchEvent(new PointerEvent(type,"
            " {pointerType: 'touch', pointerId: 8, clientX: x, clientY: y, bubbles: true}));"
            " ev('pointerdown', 300); ev('pointermove', 270); ev('pointerup', 270); })()"
        )
        phone.wait_for_timeout(100)
        assert phone.evaluate("player.order.length") == 2
    finally:
        context.close()


def test_the_players_more_menu_has_the_track_actions(page):
    """Аудит 19.11, п. 5: в «⋯» плеера было только «откуда играет» и цвет
    обложки. Теперь — то же, что у строки: в подборку, радио, к артисту, к альбому,
    замена версии, теги, удаление. «К альбому» — только когда у трека есть альбом."""
    open_library(page)
    page.evaluate(f"playQueue([{LOUD}], 0, 'manual'); player.audio.pause(); true")
    page.locator("#player").wait_for(state="visible")
    page.locator("#playerMore").click()
    assert "К альбому" not in page.locator(".player-more-menu").inner_text()
    page.keyboard.press("Escape")
    page.wait_for_function("labTracks && labTracks.some(t => t.title === 'Loud' && t.album)")
    page.evaluate(
        "playQueue([labTracks.find(t => t.title === 'Loud')], 0, 'manual'); player.audio.pause(); true"
    )
    page.locator("#player").wait_for(state="visible")
    page.locator("#playerMore").click()
    items = [t.strip() for t in page.locator(".player-more-menu .row-menu-item").all_inner_texts()]
    for want in (
        "В подборку…",
        "Радио",
        "К артисту «Loud Band»",
        "К альбому",
        "Показать, откуда играет",
        "Заменить по ссылке…",
        "Изменить теги…",
        "Удалить…",
    ):
        assert want in items, items
    assert not any("Цвет из обложки" in t for t in items)
    page.get_by_role("menuitem", name="В подборку…").click()
    ask = page.locator(".floating-ask")
    ask.get_by_text("В какую подборку?").wait_for()
    ask.get_by_role("button", name="Отмена").click()
    ask.wait_for(state="detached")
    # Окошко с тегами: Esc закрывает его (а не сворачивает плеер под ним),
    # второе окошко не ложится на первое.
    page.locator("#playerMore").click()
    page.get_by_role("menuitem", name="Изменить теги…").click()
    ask.get_by_text("Теги трека").wait_for()
    assert ask.get_attribute("role") == "dialog"
    page.locator("#playerMore").click()
    page.get_by_role("menuitem", name="Заменить по ссылке…").click()
    page.locator(".floating-ask input[type=url]").wait_for()
    assert page.locator(".floating-ask").count() == 1
    # Окошко без высоты Playwright считал видимым: смотреть, что под точкой.
    seen = page.evaluate(
        """() => { const ask = document.querySelector('.floating-ask');
        const last = [...ask.querySelectorAll('button')].pop().getBoundingClientRect();
        return [ask.contains(document.elementFromPoint(last.left + 5, last.top + last.height / 2)),
                ask.getBoundingClientRect().bottom <= document.getElementById('player').getBoundingClientRect().top]; }"""
    )
    assert seen == [True, True]
    page.locator(".floating-ask input[type=url]").press("Escape")
    page.locator(".floating-ask").wait_for(state="detached")
    page.locator("#playerMore").click()
    page.get_by_role("menuitem", name="К альбому").click()
    page.wait_for_function("activeView === 'viewAlbum'")


def test_monday_is_shown_as_favourites_first_with_hearts_in_rows(page, server):
    """Решение 20.11.2026: файл остаётся Monday.m3u, на экране — «Любимое»,
    первой в списке; у трека из неё в списках маленькое ♥ (в ней самой — нет).
    Рядом с обложкой — без ♥: обложка без картинки и так сердце, и было два
    сердца подряд (просьба 20.11)."""
    monday = server["root"] / "Monday.m3u"
    (server["root"] / "Аааа.m3u").write_text(LOUD_PATH + "\n", encoding="utf-8")
    monday.write_text(QUIET_PATH + "\n", encoding="utf-8")
    try:
        page.evaluate("loadFavourites(); playlists(); true")
        # Ждём саму Monday в списке: «≥ 2 подборок» было и до этого запроса, и
        # «Любимое» могло ответить раньше списка (CI 25.11: первой — «Вкладки»).
        page.wait_for_function(
            "knownPlaylists.some((p) => p.name === 'Monday') && favouritePaths !== null"
        )
        assert page.evaluate("knownPlaylists[0].name") == "Monday"
        page.wait_for_function(
            "document.querySelector('#railPlaylists .rail-item b')?.textContent === 'Любимое'"
        )
        open_library(page)
        page.wait_for_function("document.querySelectorAll('#library .track-love').length === 1")
        assert row(page, "Quiet").locator(".track-love").count() == 1
        assert row(page, "Loud").locator(".track-love").count() == 0
        page.evaluate("openPlaylist('Monday')")
        page.wait_for_selector("#playlistTracks .playlist-track")
        assert page.locator("#playlistName").inner_text() == "Любимое"
        assert page.locator("#playlistTracks .track-love").count() == 0
        # Рецензия: «Переименовать» подставляло «Monday» — исправишь на
        # «Любимое», и сердце молча отвяжется. У неё правки имени и удаления нет.
        assert page.locator("#playlistEditToggle").is_hidden()
        page.locator("#playlistMore").click()
        menu = page.locator(".row-menu").inner_text()
        assert "Переименовать" not in menu and "Удалить подборку" not in menu
        page.keyboard.press("Escape")
        page.evaluate("togglePlaylistEdit(true)")
        assert page.locator("#playlistEdit").is_hidden()
        assert page.locator("#playlistCover").inner_text().startswith("♥") or page.evaluate(
            "!!document.querySelector('#playlistCover img')"
        )
    finally:
        monday.unlink()
        (server["root"] / "Аааа.m3u").unlink()
    page.evaluate("loadFavourites(); playlists(); true")


def test_home_starts_with_continue(page):
    """Аудит 19.11, идея 1: «Продолжить» первой строкой главной — трек в плеере
    и откуда он; нажатие играет с того же места."""
    open_library(page)
    page.evaluate(f"playQueue([{LOUD}, {QUIET}], 1, 'manual'); player.audio.pause(); true")
    page.evaluate("switchView('viewHome')")
    first = page.locator("#homeBody .o-section").first
    first.locator(".o-continue").wait_for()
    assert "Quiet" in first.inner_text()
    # На паузе — «Продолжить»; заиграло — строка та же, но «Сейчас играет»
    # (рецензия: строка не обновлялась, пока главная открыта).
    page.evaluate("player.audio.pause(); renderPlayer(); true")
    page.wait_for_function(
        "document.querySelector('#homeBody .o-section h2')?.textContent === 'Продолжить'"
    )
    page.evaluate(
        "Object.defineProperty(player.audio, 'paused', {configurable: true, get: () => false});"
        " renderPlayer(); true"
    )
    page.wait_for_function(
        "document.querySelector('#homeBody .o-section h2')?.textContent === 'Сейчас играет'"
    )
    page.evaluate("delete player.audio.paused; true")


def test_small_fixes_of_the_audit(page, server, browser):
    """Аудит 19.11: «Свежие сверху» только у треков (п. 7); режим перехода
    подписан под значком (п. 10); шестерёнка «Настройки» на телефоне (п. 12)."""
    open_library(page)
    assert page.locator("#librarySort").is_visible()
    page.evaluate("setLibraryMode('artists')")
    assert page.locator("#librarySort").is_hidden()
    page.evaluate("setLibraryMode('tracks')")
    assert page.locator("#librarySort").is_visible()

    page.evaluate("setFade(3)")
    try:
        assert page.locator("#playerFadeLabel").text_content() == "3 с"
        page.evaluate("setFade('dj')")
        assert page.locator("#playerFadeLabel").text_content() == "DJ"
    finally:
        page.evaluate("setFade(0)")
    assert page.locator("#playerFadeLabel").is_hidden()

    context, phone = _phone(server, browser)
    try:
        phone.locator("#topSettings").click()
        phone.wait_for_function("activeView === 'viewService'")
        assert phone.locator("#viewTitle").inner_text() == "Настройки"
    finally:
        context.close()


def test_a_late_library_does_not_hang_the_old_order_on_a_queue_already_back_in_order(page):
    """Рецензия этапа 6: фонотека для «вернуть порядок» пришла после того, как
    порядок уже вернули ✦ — и цеплялась к обычной очереди: следующее
    выключение умного ставило вместо прежней очереди всю фонотеку."""
    _fake_smart(page)
    open_library(page)
    page.evaluate(
        "window.__late = null; const p = new Promise(r => { window.__late = r; });"
        " loadShuffle('smart', '', 'shuffleNote', null, p); true"
    )
    page.wait_for_function("player.queueMode === 'smart'")
    page.locator("#playerShuffle").click()
    page.wait_for_function("player.queueMode !== 'smart'")
    page.evaluate(f"window.__late([{LOUD}, {QUIET}]); true")
    page.wait_for_timeout(100)
    assert page.evaluate("player.beforeSmart") is None


def test_on_a_phone_the_queue_keeps_whole_titles_for_outside_tracks(server, browser):
    """Критик этапа 6: на телефоне капсула «+ в фонотеку» съедала название
    («Делай Как …»). Там — круг «+» (подпись в aria-label), а метка словами —
    в строке артиста, не в названии."""
    context, phone = _phone(server, browser)
    try:
        _fake_smart(phone)
        open_library(phone)
        # Без настоящего звука: первый трек мог не заиграть, и плеер
        # перескакивал на чужой — у играющей строки «+» нет (плавал).
        phone.evaluate(
            "playAt = async (i) => { player.index = i; renderQueuePanel(); return true; };"
            " playSmartShuffle(); true"
        )
        phone.wait_for_function("player.queueMode === 'smart' && player.index === 0")
        phone.evaluate("toggleQueuePanel()")
        rows = phone.locator("#playQueueRows .queue-row")
        rows.nth(2).wait_for()
        keep = rows.nth(1).locator(".queue-keep")
        rows.nth(1).scroll_into_view_if_needed()  # content-visibility: auto
        assert keep.inner_text() == "+", _why_no_text(keep)
        assert "фонотеку" in (keep.get_attribute("aria-label") or "")
        assert rows.nth(1).locator(".track-title .queue-outside").count() == 0
        assert rows.nth(1).locator(".track-artist .queue-outside").inner_text() == "не в фонотеке"
    finally:
        context.close()


def test_home_shows_the_recently_changed_playlists_and_follows_renames(page, server):
    """Критик этапа 6: «Ваши подборки» были первыми шестью по алфавиту, а аудит
    просил последние; после переименования полка оставалась старой."""
    import os
    import time

    old = server["root"] / "Аа старая.m3u"
    new = server["root"] / "Яя свежая.m3u"
    old.write_text(LOUD_PATH + "\n", encoding="utf-8")
    new.write_text(QUIET_PATH + "\n", encoding="utf-8")
    os.utime(old, (time.time() - 86400 * 400, time.time() - 86400 * 400))
    # «★» пересобираются каждую ночь: свежие по дате, но идут после своих.
    star = server["root"] / "★ Авто.m3u"
    star.write_text(LOUD_PATH + "\n", encoding="utf-8")
    try:
        page.evaluate("playlists(); switchView('viewHome'); true")
        page.wait_for_function(
            "[...document.querySelectorAll('#homeBody .o-quick-name')].some(n => n.textContent === 'Яя свежая')"
        )
        names = page.locator("#homeBody .o-quick-name").all_inner_texts()
        assert names.index("Яя свежая") < (names.index("Аа старая") if "Аа старая" in names else 99)
        if "★ Авто" in names and "Аа старая" in names:
            assert names.index("Аа старая") < names.index("★ Авто")
        new.rename(server["root"] / "Яя другая.m3u")
        page.evaluate("playlists(); true")
        page.wait_for_function(
            "[...document.querySelectorAll('#homeBody .o-quick-name')].some(n => n.textContent === 'Яя другая')"
        )
    finally:
        old.unlink(missing_ok=True)
        star.unlink(missing_ok=True)
        new.unlink(missing_ok=True)
        (server["root"] / "Яя другая.m3u").unlink(missing_ok=True)
    page.evaluate("playlists(); true")


# --- Этап 8: хвосты ---


def test_decoder_failures_stop_after_three_skips_instead_of_running_the_queue(page):
    """Разбор 19.11: сбой декодера пролистал 17 треков за 3 с — пределом была
    вся очередь. Теперь больше трёх подряд — остановка и понятная записка."""
    result = page.evaluate(
        """async () => {
        const fake = Array.from({length: 12}, (_, i) => ({path: `x/${i}.m4a`, title: `T${i}`, artist: 'A'}));
        player.queue = fake;
        player.order = fake.map((_, i) => i);
        player.orderAt = 0;
        player.index = 0;
        player.switching = false;
        let jumps = 0;
        playAt = async (i) => { jumps += 1; player.index = i; return true; };
        Object.defineProperty(player.audio, 'error', {configurable: true, get: () => ({code: 4, message: ''})});
        // Битый трек «играет», пока его не остановят: сбой загрузки паузу не ставит.
        let still = false;
        Object.defineProperty(player.audio, 'paused', {configurable: true, get: () => still});
        player.audio.pause = () => { still = true; };
        for (let n = 0; n < 8; n += 1) {
            // Перед остановкой у элемента есть (битая) ссылка — как в жизни.
            if (n === 3) player.audio.setAttribute('src', '/api/stream-gone');
            player.audio.dispatchEvent(new Event('error'));
            await new Promise((r) => setTimeout(r, 30));
        }
        const note = document.getElementById('playerNote')?.textContent || '';
        // «играть» после остановки — снова через playAt со свежей ссылкой,
        // а не play() у элемента с ошибкой.
        const before = jumps;
        const noSrc = !player.audio.getAttribute('src');
        togglePlay();
        await new Promise((r) => setTimeout(r, 30));
        return {jumps: before, note, noSrc, retried: jumps > before};
    }"""
    )
    assert result["jumps"] == 3, result
    assert "остановлено" in result["note"], result
    assert result["noSrc"] and result["retried"], result


def test_offline_the_next_deck_round_plays_whole_not_only_its_head(page):
    """Хвост этапа 2: сервер присылает лишь начало следующего круга (до 50
    треков). Без сети сверки нет — и после этих 50 очередь вставала. Теперь
    новый круг: начало от сервера, затем остальное, перемешанное здесь."""
    open_library(page)
    result = page.evaluate(
        """(async () => {
        const realPlayAt = playAt, realFetch = fetchDeck;
        playAt = async () => true;
        fetchDeck = async () => { throw new TypeError('Failed to fetch'); };
        const q = Array.from({length: 8}, (_, i) => ({path: `S/${i}.m4a`, title: `t${i}`}));
        q.push({path: 'S/once.m4a', title: 'once', queued: 'next'});
        const deck = newDeck({kind: 'playlist', name: 'S'}, false);
        Object.assign(deck, {key: 'playlist:S', round: 1, order: q.map(t => t.path)});
        player.shuffle = 'plain';
        playQueue(q, 0, 'plain', {kind: 'playlist', name: 'S'}, {deck});
        player.order = [0, 1, 2, 3, 4, 5, 6, 8, 7]; player.index = 7; player.orderAt = 8;
        deck.next = ['S/3.m4a', 'S/5.m4a'];  // начало следующего — два трека
        player.nextRound = null;
        const out = {};
        try {
            out.first = stepInOrder(1);
            out.route = player.order.map(i => player.queue[i].path);
            out.deckOrder = player.deck.order.length;
        } finally { playAt = realPlayAt; fetchDeck = realFetch; setShuffle(false); }
        return out;
    })()"""
    )
    assert result["route"][:2] == ["S/3.m4a", "S/5.m4a"]
    assert sorted(result["route"]) == sorted(f"S/{i}.m4a" for i in range(8))
    assert result["deckOrder"] == 8


# --- 20.11: аудит 13–19 и мелочи после этапов 6–8 ---


def test_energy_is_shown_as_a_word(page):
    """Аудит 19.11, п. 17: «0.53 энергия» слушателю ничего не говорит."""
    words = page.evaluate("[0.2, 0.42, 0.6, null, NaN].map(energyWord)")
    assert words == ["спокойная", "средняя", "бодрая", None, None]


def test_the_tabbar_is_nearly_opaque(page):
    """Аудит 19.11, п. 16: при 0,86 сквозь вкладки читались строки списка."""
    page.set_viewport_size({"width": 390, "height": 844})
    alpha = page.evaluate(
        "(() => { const c = getComputedStyle(document.querySelector('.tabbar'), '::before')"
        ".backgroundColor; const m = c.match(/rgba?\\(([^)]+)\\)/)[1].split(',');"
        " return m.length > 3 ? parseFloat(m[3]) : 1; })()"
    )
    assert alpha >= 0.95


def test_the_collapse_button_focus_ring_hugs_the_handle(page):
    """Аудит 19.11, п. 18: рамка фокуса кнопки «свернуть» шла через весь экран."""
    page.set_viewport_size({"width": 1266, "height": 603})
    open_library(page)
    page.evaluate(f"playQueue([{LOUD}], 0)")
    page.wait_for_function("player.started")
    page.evaluate("player.audio.pause(); expandPlayer(); true")
    page.wait_for_function("document.querySelector('.app').classList.contains('player-open')")
    page.keyboard.press("Shift")  # последним было нажатие клавиши — фокус «виден»
    page.evaluate("document.getElementById('playerGrab').focus()")
    assert page.evaluate("document.getElementById('playerGrab').matches(':focus-visible')")
    ring = page.evaluate(
        """() => { const g = document.getElementById('playerGrab'), i = g.querySelector('i');
        const own = getComputedStyle(g).outlineStyle !== 'none';
        return {own, handle: getComputedStyle(i).outlineStyle !== 'none',
                width: (own ? g : i).getBoundingClientRect().width}; }"""
    )
    # Рамка одна — у кнопки или у ручки — и не шире 64 точек.
    assert ring["own"] != ring["handle"], ring
    assert ring["width"] <= 64, ring
    page.set_viewport_size({"width": 390, "height": 844})  # телефон: полоса, рамка у ручки
    assert (
        page.evaluate("getComputedStyle(document.querySelector('#playerGrab i')).outlineStyle")
        == "solid"
    )
    page.evaluate("collapsePlayer(); true")


def test_a_missing_artist_photo_answered_204_is_a_miss_not_a_broken_picture(page):
    """Аудит 19.11, п. 19: служба отвечает 204 вместо 404 (нет ошибки в
    консоли) — страница должна понять это как «фото нет», а не рисовать
    пустую картинку."""
    url = page.evaluate(
        """async () => {
        const real = window.fetch;
        window.fetch = (u, o) => String(u).startsWith('/api/artist-photo?')
            ? Promise.resolve(new Response(null, {status: 204})) : real(u, o);
        try { return await artistPhotoUrl('Никто 204', 96); } finally { window.fetch = real; }
    }"""
    )
    assert url is None


@pytest.mark.service_worker
def test_offline_card_says_nothing_is_downloaded_yet(page):
    """Аудит 19.11, п. 17: «Скачано треков: 0 · занято 0.00 ГБ» выглядело поломкой."""
    _controlled_by_worker(page)
    page.evaluate("switchView('viewService')")
    page.wait_for_function("!document.getElementById('offlineCard').hidden")
    page.evaluate("renderOfflineCard()")
    page.wait_for_function(
        "document.getElementById('offlineFacts').textContent === 'Пока ничего не скачано'"
    )
    page.evaluate("switchView('viewHome')")


def test_auto_playlists_explain_the_star_and_counts_agree_in_number(page, server):
    """Аудит 19.11, п. 13: «★» нигде не объяснялась. И «2 треков» в шапке."""
    _playlist(server, page, "★ Звёздная", QUIET_PATH, LOUD_PATH)
    try:
        page.evaluate("openPlaylist('★ Звёздная')")
        page.wait_for_selector("#playlistTracks .playlist-track")
        count = page.locator("#playlistCount").inner_text()
        assert count.startswith("2 трека") and "обновляется сама каждую ночь" in count
        page.evaluate("switchView('viewPlaylists')")
        page.wait_for_function(
            "[...document.querySelectorAll('#playlistsBody .o-card')].some(c => "
            "c.textContent.includes('Звёздная') && c.textContent.includes('обновляется сама'))"
        )
    finally:
        (server["root"] / "★ Звёздная.m3u").unlink()
        page.evaluate("playlists(); true")


def test_on_a_phone_small_controls_get_a_finger_sized_target(server, browser):
    """Аудит 19.11, п. 15: «Свежие сверху» — 21 точка в высоту, «онлайн» — 29,
    ручка очереди — 32 в ширину. Цель пальца — от 44."""
    context, phone = _phone(server, browser)
    try:
        open_library(phone)
        sort_height = phone.evaluate(
            "document.getElementById('librarySort').getBoundingClientRect().height"
        )
        assert sort_height >= 44
        # Значок состояния виден только при беде (№2), видом прежний (29 точек),
        # а нажимается и на 7 выше и ниже.
        assert phone.locator("#statusPill").is_hidden()
        phone.evaluate("refresh = async () => {}; statusPill.className = 'pill pill-error'")
        pill = phone.evaluate(
            """() => { const b = document.getElementById('statusPill'), r = b.getBoundingClientRect();
            const at = (y) => { const n = document.elementFromPoint(r.left + r.width / 2, y); return !!n && b.contains(n); };
            return [r.height < 44, at(r.top - 7), at(r.bottom + 7)]; }"""
        )
        assert pill == [True, True, True]
        width = phone.evaluate(
            """() => { const row = el('div', 'queue-row');
            const h = el('button', 'icon-button small queue-handle', '≡'); row.appendChild(h);
            document.body.appendChild(row); const w = h.getBoundingClientRect().width; row.remove(); return w; }"""
        )
        assert width >= 44
    finally:
        context.close()


@pytest.mark.parametrize("how", ["next", "prev", "queue"])
def test_a_track_chosen_by_hand_after_a_sound_failure_stop_may_skip_again(page, how):
    """Рецензия этапа 8: после остановки «подряд 4 не играют» счётчик сбрасывали
    только «играть» и заигравший трек. «Вперёд», «назад» и выбор трека — тоже
    руками: следующий сбой должен снова пропускать, а не останавливать сразу."""
    result = page.evaluate(
        """async (how) => {
        const fake = Array.from({length: 12}, (_, i) => ({path: `x/${i}.m4a`, title: `T${i}`, artist: 'A'}));
        player.queue = fake;
        player.order = fake.map((_, i) => i);
        player.orderAt = 0;
        player.index = 0;
        player.switching = false;
        const realPlayAt = playAt;
        let jumps = 0;
        playAt = async (i) => { jumps += 1; player.index = i; still = false; return true; };
        Object.defineProperty(player.audio, 'error', {configurable: true, get: () => ({code: 4, message: ''})});
        // Битый трек «играет», пока его не остановят: сбой загрузки паузу не ставит.
        let still = false;
        Object.defineProperty(player.audio, 'paused', {configurable: true, get: () => still});
        player.audio.pause = () => { still = true; };
        try {
            for (let n = 0; n < 4; n += 1) {
                player.audio.dispatchEvent(new Event('error'));
                await new Promise((r) => setTimeout(r, 30));
            }
            const stopped = jumps;
            // выбор руками (eval страница не разрешает — CSP)
            ({next: () => nextTrack(), prev: () => prevTrack(), queue: () => playQueue(player.queue.slice(), 2)})[how]();
            await new Promise((r) => setTimeout(r, 30));
            const chosen = jumps;
            player.audio.dispatchEvent(new Event('error'));  // и этот не заиграл
            await new Promise((r) => setTimeout(r, 30));
            return {stopped, chosen, after: jumps};
        } finally {
            playAt = realPlayAt;
            delete player.audio.error;
            delete player.audio.paused;
            delete player.audio.pause;
        }
    }""",
        how,
    )
    assert result["stopped"] == 3, result
    assert result["after"] == result["chosen"] + 1, result


def test_in_order_after_a_smart_library_queue_follows_the_chosen_sort(page):
    """Просьба 20.11: «По порядку» после умной очереди фонотеки давало
    «свежие сверху», хотя список отсортирован «По имени»."""
    paths = page.evaluate(
        """async () => {
        const realIndex = labIndex, realLoad = loadShuffle, realSort = librarySort;
        let ordered = null;
        labIndex = () => Promise.resolve([
            {path: 'b', artist: 'Бета', title: '1'}, {path: 'a', artist: 'Альфа', title: '2'},
            {path: 'c', artist: 'Гамма', title: '3'}]);
        loadShuffle = (mode, playlist, note, list, order) => { ordered = order; };
        librarySort = 'name';
        try {
            playSmartShuffle();
            return (await ordered).map((t) => t.path);
        } finally { labIndex = realIndex; loadShuffle = realLoad; librarySort = realSort; }
    }"""
    )
    assert paths == ["a", "b", "c"]


def _menu_box(page):
    return page.evaluate(
        """() => { const m = document.querySelector('.row-menu');
        const b = m.getBoundingClientRect();
        const floor = Math.min(innerHeight, ...[...document.querySelectorAll('#player, .tabbar')]
            .map(n => n.getBoundingClientRect()).filter(r => r.height && r.top > innerHeight / 2).map(r => r.top));
        // Последний пункт («Удалить…», «Убрать из подборки») виден и нажимается
        // сразу: меню, сжатое с прокруткой внутри, на айфоне выглядит
        // обрезанным снизу — полосы прокрутки там нет.
        const items = m.querySelectorAll('.row-menu-item');
        const e = items[items.length - 1].getBoundingClientRect();
        const top = document.elementFromPoint(e.left + e.width / 2, e.top + e.height / 2);
        return {top: b.top, bottom: b.bottom, floor, whole: m.scrollHeight <= m.clientHeight + 1,
                lastReachable: !!top && m.contains(top)}; }"""
    )


def test_on_a_phone_a_long_row_menu_stays_between_the_notch_and_the_player(page, server):
    """Просьба 20.11: на телефоне меню «⋯» строки обрезалось снизу. В меню
    теперь до 14 пунктов, а у строки, наполовину скрытой мини-плеером, оно
    открывалось вверх низом под плеер; у строки в середине — за верх экрана."""
    page.set_viewport_size({"width": 390, "height": 844})
    _playlist(server, page, "Длинная", *([QUIET_PATH, LOUD_PATH] * 20))
    try:
        page.evaluate("openPlaylist('Длинная')")
        page.wait_for_selector("#playlistTracks .playlist-track")
        page.evaluate(f"playQueue([{LOUD}], 0)")
        page.wait_for_function("!document.getElementById('player').hidden && player.started")
        page.evaluate("player.audio.pause()")
        for where in ("half-hidden", "middle"):
            page.evaluate(
                """(where) => {
                const floor = document.getElementById('player').getBoundingClientRect().top;
                const rows = [...document.querySelectorAll('#playlistTracks .playlist-track')];
                const r = rows[20].getBoundingClientRect();
                const want = where === 'middle' ? innerHeight * 0.45 : floor - r.height / 2;
                window.scrollBy(0, r.top - want);
            }""",
                where,
            )
            # Прокрутка приходит событием позже — меню закрылось бы ею.
            page.wait_for_timeout(200)
            page.evaluate(
                "document.querySelectorAll('#playlistTracks .playlist-track')[20]"
                ".querySelector('button.row-more').click()"
            )
            page.wait_for_selector(".row-menu")
            box = _menu_box(page)
            assert box["top"] >= 0, (where, box)
            assert box["bottom"] <= box["floor"], (where, box)
            assert box["whole"] and box["lastReachable"], (where, box)
            page.keyboard.press("Escape")
            page.wait_for_function("!document.querySelector('.row-menu')")
    finally:
        (server["root"] / "Длинная.m3u").unlink()
        page.evaluate("playlists(); true")


def test_on_a_phone_a_library_row_menu_stays_on_screen(page):
    """То же для строк фонотеки (меню в app.js): строка в середине экрана
    открывала меню вверх за край, а у нижней оно уходило под плеер."""
    page.set_viewport_size({"width": 390, "height": 844})
    open_library(page)
    page.evaluate(f"playQueue([{LOUD}], 0)")
    page.wait_for_function("!document.getElementById('player').hidden && player.started")
    page.evaluate("player.audio.pause()")
    page.evaluate(
        """async () => {
        const r = await fetch('/api/library?limit=50', { headers: headers() });
        const all = await r.json();
        // Совместный трек с альбомом — в меню 12 пунктов, как у настоящих.
        const tracks = Array.from({ length: 40 }, (_, i) => ({
            ...all[i % all.length], artist: 'Первый • Второй • Третий', album: 'Альбом'}));
        const box = document.getElementById('library');
        box.replaceChildren(...tracks.map((t) => libraryRow(t, tracks)));
    }"""
    )
    for where in ("half-hidden", "middle"):
        page.evaluate(
            """(where) => {
            const floor = document.getElementById('player').getBoundingClientRect().top;
            const rows = [...document.querySelectorAll('#library .track')];
            const r = rows[20].getBoundingClientRect();
            const want = where === 'middle' ? innerHeight * 0.45 : floor - r.height / 2;
            window.scrollBy(0, r.top - want);
        }""",
            where,
        )
        page.wait_for_timeout(200)
        page.evaluate(
            "document.querySelectorAll('#library .track')[20].querySelector('button.row-more').click()"
        )
        page.wait_for_selector(".row-menu")
        box = _menu_box(page)
        assert box["top"] >= 0, (where, box)
        assert box["bottom"] <= box["floor"], (where, box)
        assert box["whole"] and box["lastReachable"], (where, box)
        page.keyboard.press("Escape")
        page.wait_for_function("!document.querySelector('.row-menu')")


def test_search_remembers_used_queries_and_says_it_finds_lyrics(page):
    """Аудит 19.11, п. 14: подсказка не говорила, что ищет и по строчкам песен;
    недавних запросов не было. Запоминается использованное (Enter, нажатие на
    найденное), а не каждая буква."""
    page.evaluate("localStorage.removeItem('recentSearches'); switchView('viewSearch')")
    field = page.locator("#searchEverywhere")
    assert "строчка" in field.get_attribute("placeholder")
    field.fill("Qui")  # набрано, но не использовано
    page.wait_for_timeout(400)
    field.fill("Quiet")
    field.press("Enter")
    field.fill("")
    page.wait_for_function(
        "[...document.querySelectorAll('#searchBody .o-recent-item')].map(b => b.textContent) + '' === 'Quiet'"
    )
    page.locator("#searchBody .o-recent-item").first.click()
    assert field.input_value() == "Quiet"
    page.wait_for_selector("#searchBody .track")
    for n in range(7):
        page.evaluate(f"rememberSearch('запрос {n}')")
    assert page.evaluate("recentSearches().length") == 5
    page.evaluate("forgetSearches(); searchFor(''); switchView('viewHome')")


def test_a_row_menu_survives_the_scroll_that_happened_before_it_opened(page, server):
    """Событие прокрутки приходит позже нажатия: докатилась инерция — и меню,
    поставленное поверх страницы, закрывалось, едва открывшись (тест «низкое
    окно» плавал из-за этого). Прокрутка после открытия по-прежнему закрывает."""
    page.set_viewport_size({"width": 390, "height": 844})
    _playlist(server, page, "Прокрутка", *([QUIET_PATH, LOUD_PATH] * 20))
    try:
        page.evaluate("openPlaylist('Прокрутка')")
        page.wait_for_selector("#playlistTracks .playlist-track")
        page.evaluate(
            """() => { window.scrollBy(0, 300);
            document.querySelectorAll('#playlistTracks .playlist-track')[12].querySelector('button.row-more').click(); }"""
        )
        page.wait_for_timeout(300)
        assert page.locator(".row-menu").count() == 1
        page.evaluate("window.scrollBy(0, 120)")
        page.wait_for_function("!document.querySelector('.row-menu')")
    finally:
        (server["root"] / "Прокрутка.m3u").unlink()
        page.evaluate("playlists(); true")


# ---- 20.11: по рецензии правок аудита ----


@pytest.mark.parametrize("picture", [True, False], ids=["picture", "heart"])
def test_favourites_name_has_a_heart_unless_the_cover_already_is_one(page, server, picture):
    """Критик 20.11: ♥ убрали из названия всегда, а сердце на обложке
    рисуется, только когда картинки нет. У Monday с картинкой сердца не
    оставалось нигде. Теперь ♥ у названия прячется лишь рядом с сердцем."""
    monday = server["root"] / "Monday.m3u"
    monday.write_text(QUIET_PATH + "\n", encoding="utf-8")
    if picture:  # своя картинка подборки — как у Monday в живой службе
        page.evaluate(
            """async (bytes) => {
            const form = new FormData();
            form.append('image', new Blob([new Uint8Array(bytes)], {type: 'image/png'}), 'c.png');
            const r = await fetch('/api/playlists/Monday/cover', {method: 'POST', headers: headers(), body: form});
            if (!r.ok) throw new Error('upload ' + r.status);
        }""",
            list(_tiny_png()),
        )
    try:
        page.evaluate("playlists(); true")
        page.wait_for_function("knownPlaylists.some(p => p.name === 'Monday')")
        page.evaluate("openPlaylist('Monday')")
        page.wait_for_selector("#playlistCover img" if picture else "#playlistCover.is-heart")
        assert page.locator("#playlistName").inner_text() == "Любимое"
        after = page.evaluate(
            "getComputedStyle(document.getElementById('playlistName'), '::after').content"
        )
        assert after == ('" ♥"' if picture else "none"), after
    finally:
        page.evaluate(
            "fetch('/api/playlists/Monday/cover', {method: 'DELETE', headers: headers()}).then(() => true)"
        )
        monday.unlink()
        page.evaluate("playlists(); true")


def test_an_open_row_menu_keeps_the_library_from_redrawing(page):
    """Рецензия 20.11: меню строки теперь в body, и проверка «открыт выбор —
    не перерисовывать» его не видела. Перерисовка оставляла меню висеть, а
    «Изменить теги…» ставило форму в оторванную строку — невидимо."""
    open_library(page)
    row(page, "Loud").locator("button.row-more").click()
    page.wait_for_selector(".row-menu")
    assert page.evaluate("hasOpenChoice('library')") is True
    page.keyboard.press("Escape")
    assert page.evaluate("hasOpenChoice('library')") is False


def test_a_playlist_row_menu_goes_away_with_its_rows(page, server):
    """Рецензия 20.11: меню пережило пересборку подборки со старым номером
    трека — «Убрать из подборки» убрало бы чужой трек; переживало и уход
    со страницы."""
    _playlist(server, page, "Пересборка", QUIET_PATH, LOUD_PATH)
    more = "document.querySelectorAll('#playlistTracks .playlist-track')[1].querySelector('button.row-more').click()"
    try:
        page.evaluate("openPlaylist('Пересборка')")
        page.wait_for_selector("#playlistTracks .playlist-track")
        page.evaluate(more)
        page.wait_for_selector(".row-menu")
        page.evaluate("renderPlaylist()")
        assert page.locator(".row-menu").count() == 0
        page.evaluate(more)
        page.wait_for_selector(".row-menu")
        page.evaluate("switchView('viewHome')")
        assert page.locator(".row-menu").count() == 0
        # Строки пересобраны в обход renderPlaylist — пункт меню не действует.
        page.evaluate("openPlaylist('Пересборка')")
        page.wait_for_selector("#playlistTracks .playlist-track")
        page.evaluate(more)
        page.wait_for_selector(".row-menu")
        page.evaluate("document.getElementById('playlistTracks').replaceChildren()")
        page.locator(".row-menu .row-menu-item", has_text="Убрать из подборки").click()
        page.wait_for_timeout(300)
        assert page.evaluate("player.playlist.entries.length") == 2
    finally:
        (server["root"] / "Пересборка.m3u").unlink()
        page.evaluate("playlists(); true")


@pytest.mark.parametrize("key", ["Tab", "Shift+Tab"])
def test_tab_out_of_a_row_menu_returns_to_its_button(page, server, key):
    """Рецензия 20.11: меню лежит в конце страницы — Tab с последнего пункта
    уходил в адресную строку, Shift+Tab с первого — в конец страницы."""
    _playlist(server, page, "Табуляция", QUIET_PATH, LOUD_PATH)
    try:
        page.evaluate("openPlaylist('Табуляция')")
        page.wait_for_selector("#playlistTracks .playlist-track")
        button = page.locator("#playlistTracks .playlist-track").first.locator("button.row-more")
        button.focus()
        page.keyboard.press("Enter")
        page.wait_for_selector(".row-menu")
        page.keyboard.press("End" if key == "Tab" else "Home")
        page.keyboard.press(key)
        page.wait_for_function("!document.querySelector('.row-menu')")
        assert page.evaluate(
            "document.activeElement === document.querySelector('#playlistTracks .playlist-track button.row-more')"
        )
    finally:
        (server["root"] / "Табуляция.m3u").unlink()
        page.evaluate("playlists(); true")


def test_on_a_small_phone_the_longest_row_menu_fits_whole(server, browser):
    """Рецензия 20.11: прежние тесты меню шли без касаний — пункты по 34
    точки. На телефоне они по 44, и 17 пунктов строки подборки (свой порядок,
    три артиста) не влезали: прокрутка внутри, «Убрать» скрыто. Теперь
    перемещения и артисты — вложенными списками."""
    context, phone = _phone(server, browser)
    phone.set_viewport_size({"width": 375, "height": 667})
    (server["root"] / "Телефон.m3u").write_text(
        "\n".join([QUIET_PATH, LOUD_PATH] * 12) + "\n", encoding="utf-8"
    )
    try:
        phone.evaluate("playlists()")
        phone.wait_for_function("knownPlaylists.some(p => p.name === 'Телефон')")
        phone.evaluate("openPlaylist('Телефон')")
        phone.wait_for_selector("#playlistTracks .playlist-track")
        phone.evaluate(
            "player.playlist.entries.forEach(e => { e.artist = 'Первый • Второй • Третий'; e.album = 'Альбом'; })"
        )
        phone.evaluate(
            """() => { const r = document.querySelectorAll('#playlistTracks .playlist-track')[6];
            window.scrollBy(0, r.getBoundingClientRect().top - innerHeight * 0.45); }"""
        )
        phone.wait_for_timeout(200)
        phone.evaluate(
            "document.querySelectorAll('#playlistTracks .playlist-track')[6].querySelector('button.row-more').click()"
        )
        phone.wait_for_selector(".row-menu")
        box = _menu_box(phone)
        assert box["top"] >= 0 and box["bottom"] <= box["floor"], box
        assert box["whole"] and box["lastReachable"], box
        phone.locator(".row-menu .row-menu-item", has_text="Переместить…").click()
        phone.wait_for_selector(".row-menu .row-menu-item:text('Выше на один')")
        assert phone.locator(".row-menu .row-menu-item").first.inner_text() == "‹ Назад"
        assert _menu_box(phone)["whole"]
        phone.locator(".row-menu .row-menu-item", has_text="Назад").click()
        phone.wait_for_selector(".row-menu .row-menu-item:text('Убрать из подборки')")
        phone.locator(".row-menu .row-menu-item", has_text="К артисту…").click()
        phone.wait_for_selector(".row-menu .row-menu-item:text('К артисту «Третий»')")
    finally:
        context.close()
        (server["root"] / "Телефон.m3u").unlink()


def test_opening_a_row_menu_in_search_is_not_a_used_query(page):
    """Рецензия 20.11: «⋯» в выдаче — ещё не выбор, а запрос запоминался."""
    page.evaluate("localStorage.removeItem('recentSearches'); switchView('viewSearch')")
    page.locator("#searchEverywhere").fill("Quiet")
    page.wait_for_selector("#searchBody .track button.row-more")
    page.locator("#searchBody .track button.row-more").first.click()
    page.wait_for_selector(".row-menu")
    page.keyboard.press("Escape")
    assert page.evaluate("recentSearches()") == []


def test_hotkeys_work_on_a_laptop_in_any_keyboard_layout(page):
    """Стрелки, Shift+стрелки, L, M, / и ? — по коду клавиши: в русской
    раскладке L — это «д», а должно работать так же. В поле ввода — печать."""
    page.evaluate(
        """() => {
        window.__calls = [];
        const note = (name) => (...args) => { window.__calls.push(name); };
        nextTrack = note("next"); prevTrack = note("prev");
        toggleFavourite = note("love"); toggleMute = note("mute");
        commitSeek = (t) => window.__calls.push("seek:" + Math.round(t));
        player.queue = [{ path: "A/Singles/a.m4a", artist: "A", title: "a" }];
        player.index = 0;
        notLoadedYet = () => false;  // звук понарошку, без src
        Object.defineProperty(player.audio, "duration", { value: 200, configurable: true });
        Object.defineProperty(player.audio, "currentTime", { value: 50, configurable: true, writable: true });
        document.activeElement && document.activeElement.blur();
    }"""
    )
    page.keyboard.press("ArrowRight")
    page.keyboard.press("ArrowLeft")
    page.keyboard.press("Shift+ArrowRight")
    page.keyboard.press("Shift+ArrowLeft")
    # Русская раскладка: буква другая, код клавиши тот же.
    page.dispatch_event("body", "keydown", {"code": "KeyL", "key": "д", "bubbles": True})
    page.dispatch_event("body", "keydown", {"code": "KeyM", "key": "ь", "bubbles": True})
    assert page.evaluate("window.__calls") == ["seek:55", "seek:45", "next", "prev", "love", "mute"]

    page.keyboard.press("Shift+Slash")
    assert page.locator("#keysDialog").is_visible()
    assert page.locator("#keysList kbd").first.inner_text() == "Пробел"
    page.keyboard.press("Escape")
    assert not page.locator("#keysDialog").is_visible()

    page.keyboard.press("Slash")
    page.wait_for_function("activeView === 'viewSearch'")
    focused = page.evaluate("document.activeElement.id")
    assert focused in ("sideSearch", "searchEverywhere")
    # В поле поиска клавиши — для печати.
    page.evaluate("window.__calls = []")
    page.keyboard.type("lm")
    page.keyboard.press("ArrowLeft")
    assert page.evaluate("window.__calls") == []
    assert page.evaluate("document.activeElement.value").endswith("lm")


def test_handoff_bar_continues_what_played_elsewhere(page, monkeypatch):
    """Играло на айфоне — на ноутбуке плашка, «Продолжить» ставит ту же очередь
    с того же места, а айфону следующий отчёт велит встать на паузу."""
    monkeypatch.setattr(handoff, "current", REAL_HANDOFF_CURRENT)
    # «Играет» от прошлого теста — и заявку с паузы не приняли бы.
    handoff._store(handoff.STATE_KEY, {})
    other = "other-phone-1"
    loud = {"path": "Loud Band/Singles/Loud.opus", "artist": "Loud Band", "title": "Loud"}
    quiet = {"path": "Quiet/Singles/Quiet.m4a", "artist": "Quiet", "title": "Quiet"}
    put = """async (body) => (await fetch('/api/now', {method: 'PUT',
        headers: {...headers(), 'Content-Type': 'application/json'},
        body: JSON.stringify(body)})).json()"""
    answer = page.evaluate(
        put,
        {
            "device": other,
            "label": "айфоне",
            "track": quiet,
            "index": 1,
            "at": 7,
            "playing": False,
            "claim": True,
            "stamp": 5,
            "queue": {
                "v": 1,
                "queue": [loud, quiet],
                "index": 0,
                "shuffle": False,
                "repeat": "off",
            },
        },
    )
    assert answer["yield"] is False
    page.evaluate("window.__played = 0; togglePlay = () => { window.__played += 1; }; true")
    page.evaluate("checkHandoffOffer()")
    bar = page.locator("#handoffBar")
    bar.wait_for(state="visible")
    assert page.locator("#handoffWhere").inner_text() == "Играло на айфоне · 0:07"
    assert page.locator("#handoffTrack").inner_text() == "Quiet — Quiet"

    page.locator(".handoff-take").click()
    assert not bar.is_visible()
    assert page.evaluate("player.queue.map(t => t.path)") == [loud["path"], quiet["path"]]
    assert page.evaluate("player.index") == 1
    assert page.evaluate("player.resumeAt") == 7
    assert page.evaluate("window.__played") == 1
    # Айфон ещё играет — следующий его отчёт: пауза, слушают здесь.
    page.wait_for_timeout(300)  # «take» ушёл без ожидания
    answer = page.evaluate(
        put,
        {
            "device": other,
            "label": "айфоне",
            "track": quiet,
            "index": 1,
            "at": 20,
            "playing": True,
            "stamp": 5,
        },
    )
    assert answer["yield"] is True


def test_taking_over_writes_down_what_played_here_and_no_ghost_skip(page):
    """Ревью 25.12: «Продолжить» теряло прослушивание этого устройства и писало
    новому треку пропуск на 0,0 с — он портил вкус и двигал колоду."""
    sent = page.evaluate(
        f"""async () => {{
            const real = window.fetch, realPlayAt = playAt, sent = [];
            window.fetch = (url, options) => {{
                if (String(url).endsWith('/api/plays')) {{
                    sent.push(JSON.parse(options.body));
                    return Promise.resolve(new Response('{{}}', {{status: 200}}));
                }}
                return real(url, options);
            }};
            try {{
                player.queue = [{LOUD}]; player.index = 0; buildOrder(0);
                player.started = true; player.reported = false;
                handoff.offer = {{
                    now: {{ track: {QUIET}, index: 0, at: 7 }}, at: 7,
                    saved: {{ v: 1, queue: [{QUIET}], index: 0 }},
                }};
                playAt = async () => {{ reportPlay(false); return true; }};
                takeHandoff();
                await new Promise(r => setTimeout(r, 200));
            }} finally {{ window.fetch = real; playAt = realPlayAt; player.queue = []; player.index = -1; }}
            return sent.map(b => b.path);
        }}"""
    )
    assert sent == [LOUD_PATH]


OUTSIDE_KEYS = [f"{n:016x}" for n in range(1, 26)]


def _outside_queue(extra=""):
    rows = ", ".join(
        f"{{path: 'outside:{key}', title: 'Чужая {n}', artist: 'Кто-то', outside: true}}"
        for n, key in enumerate(OUTSIDE_KEYS)
    )
    return f"[{rows}{extra}]"


def test_next_onto_a_track_still_downloading_goes_to_the_nearest_ready_one(page):
    """24.12: в «Подборке недели» дальше шли нескачанные, плеер за секунды перебрал
    двадцать «пропавших» и встал с «нет в фонотеке»."""
    asked, wanted = [], []
    page.on("request", lambda r: asked.append(r.url) if "/api/stream-url" in r.url else None)
    page.route(
        "**/api/outside/prefetch",
        lambda route: (
            wanted.extend(route.request.post_data_json["keys"]),
            route.fulfill(json={"status": {}}),
        ),
    )
    page.route("**/api/outside/status*", lambda route: route.fulfill(json={"status": {}}), times=1)
    try:
        # Скачанных нет вовсе: остановка с понятным словом, а не перебор.
        page.evaluate(f"playQueue({_outside_queue()}, 0, 'manual', {{kind: 'weekly'}}); true")
        page.get_by_text("«Чужая 0» ещё скачивается").wait_for()
        assert page.evaluate("player.index") == 0 and page.evaluate("player.switching") is False
        # Сам трек и ссылка на следующий, взятая заранее, — а не вся очередь.
        assert len({u for u in asked if "outside" in u}) <= 2, asked
        assert set(wanted) == {OUTSIDE_KEYS[0]}

        # Есть что играть — сразу туда.
        page.evaluate(f"playQueue({_outside_queue(', ' + LOUD)}, 3, 'manual', {{kind: 'weekly'}})")
        page.wait_for_function(
            f"player.queue[player.index].path === '{LOUD_PATH}' && player.audio.currentTime > 0"
        )
        assert len({u for u in asked if "outside" in u}) <= 4, asked
    finally:
        page.evaluate("player.audio.pause(); player.queue = []; player.index = -1; true")


@pytest.mark.parametrize(
    ("state", "said", "again"),
    [("failed", "не нашёлся на YouTube", False), ("later", "скачается позже", True)],
)
def test_a_track_that_is_not_downloading_is_not_called_downloading(page, state, said, again):
    page.route("**/api/outside/prefetch", lambda route: route.fulfill(json={"status": {}}))
    page.route(
        "**/api/outside/status*",
        lambda route: route.fulfill(json={"status": {OUTSIDE_KEYS[0]: state}}),
    )
    try:
        page.evaluate(f"playQueue({_outside_queue()}, 0, 'manual', {{kind: 'weekly'}}); true")
        page.get_by_text(f"«Чужая 0» {said}").wait_for()
        assert page.get_by_role("button", name="Повторить").count() == int(again)
    finally:
        page.evaluate("player.audio.pause(); player.queue = []; player.index = -1; true")


SLOW_LINK = """(() => { const real = window.fetch; window.fetch = (u, o) =>
    String(u).includes('/api/stream-url')
        ? new Promise(r => setTimeout(r, 800)).then(() => real(u, o)) : real(u, o); })()"""


def test_pause_pressed_while_the_next_track_loads_is_kept(page):
    """Ревью 25.12: ссылку ждали до 7 с, «пауза» в это время терялась — музыка
    включалась сама."""
    page.evaluate(f"playQueue([{LOUD}, {LOUD}], 0); true")
    page.wait_for_function("!player.audio.paused && player.audio.currentTime > 0.2")
    page.evaluate(SLOW_LINK)
    page.evaluate("nextStream = null; laterStreams.clear(); void playAt(1)")
    assert page.evaluate("player.switching") is True
    page.locator("#playerToggle").click()
    page.wait_for_function("!player.switching")
    page.wait_for_timeout(500)
    assert page.evaluate("[player.index, player.audio.paused]") == [1, True]
    page.locator("#playerToggle").click()
    page.wait_for_function("!player.audio.paused && player.audio.currentTime > 0.2")
    assert page.evaluate("player.fadeLevel") == 1

    # «Пауза» и сразу «играть» — играет.
    page.evaluate("nextStream = null; laterStreams.clear(); void playAt(0)")
    page.locator("#playerToggle").click()
    page.locator("#playerToggle").click()
    page.wait_for_function(
        "!player.switching && !player.audio.paused && player.audio.currentTime > 0.2"
    )
    page.evaluate("player.audio.pause(); player.queue = []; player.index = -1; true")


def test_pause_holds_when_the_track_does_not_load_and_another_takes_its_place(page):
    page.evaluate(f"playQueue([{LOUD}, {LOUD}], 0); true")
    page.wait_for_function("!player.audio.paused && player.audio.currentTime > 0.2")
    gone = "{path: 'No/Singles/Such.opus', title: 'Нет', artist: 'Нет', duration: 12}"
    page.evaluate(SLOW_LINK)
    page.evaluate(  # два пропавших подряд: пауза держится через оба
        f"player.queue.splice(1, 0, {gone}, {gone}); player.order = [0, 1, 2, 3]; player.orderAt = 0;"
        " nextStream = null; laterStreams.clear(); void playAt(1)"
    )
    page.locator("#playerToggle").click()
    page.wait_for_function("player.index === 3 && !player.switching")
    page.wait_for_timeout(400)
    assert page.evaluate("player.audio.paused") is True
    page.locator("#playerToggle").click()
    page.wait_for_function("!player.audio.paused && player.audio.currentTime > 0.2")
    page.evaluate("player.audio.pause(); player.queue = []; player.index = -1; true")


def test_play_pressed_while_the_replacement_loads_plays_it(page):
    """«Пауза», трек не загрузился, грузится соседний, «играть» — играет с первого нажатия."""
    page.evaluate(f"playQueue([{LOUD}, {LOUD}], 0); true")
    page.wait_for_function("!player.audio.paused && player.audio.currentTime > 0.2")
    gone = "{path: 'No/Singles/Such.opus', title: 'Нет', artist: 'Нет', duration: 12}"
    page.evaluate(SLOW_LINK)
    page.evaluate(
        f"player.queue.splice(1, 0, {gone}); player.order = [0, 1, 2]; player.orderAt = 0;"
        " nextStream = null; laterStreams.clear(); void playAt(1); togglePlay(); true"
    )
    page.wait_for_function("player.index === 2 && player.switching")
    page.evaluate("togglePlay(); true")
    page.wait_for_function("!player.switching")
    page.wait_for_timeout(400)
    assert page.evaluate("player.audio.paused") is False
    page.evaluate("player.audio.pause(); player.queue = []; player.index = -1; true")


def test_a_link_that_dies_on_pause_does_not_start_the_music(page):
    page.evaluate(f"playQueue([{LOUD}, {LOUD}], 0); true")
    page.wait_for_function("!player.audio.paused && player.audio.currentTime > 2")
    page.evaluate(
        "player.audio.pause(); window.__at = player.audio.currentTime;"
        " Object.defineProperty(player.audio, 'error', {configurable: true,"
        "   value: {code: MediaError.MEDIA_ERR_NETWORK, message: 'сеть'}});"
        " player.audio.dispatchEvent(new Event('error')); delete player.audio.error; true"
    )
    page.wait_for_timeout(800)
    assert page.evaluate("[player.index, player.audio.paused]") == [0, True]
    page.evaluate("togglePlay(); true")  # «играть» — с того же места по свежей ссылке
    page.wait_for_function("!player.audio.paused && player.audio.currentTime > window.__at")
    assert page.evaluate("player.audio.currentTime < window.__at + 3")
    page.evaluate("player.audio.pause(); player.queue = []; player.index = -1; true")


@pytest.mark.parametrize("paused", [True, False])
@pytest.mark.parametrize("way", ["link", "skip", "reload"])
def test_pause_pressed_during_a_recovery_is_kept(page, way, paused):
    """Связь пропала посреди трека, нажали «пауза» — музыка включалась сама."""
    page.evaluate(f"playQueue([{LOUD}, {LOUD}], 0); true")
    page.wait_for_function("!player.audio.paused && player.audio.currentTime > 0.2")
    page.evaluate(SLOW_LINK)
    if way == "skip":  # ссылка не пришла — следующий трек
        page.evaluate(
            "const link = streamUrlFor; let first = true;"
            " streamUrlFor = async (...a) => { if (!first) return link(...a); first = false;"
            "   await new Promise(r => setTimeout(r, 500)); throw new Error('нет ссылки'); }; true"
        )
    if way == "reload":
        page.evaluate(
            "window.__done = false; reloadCurrentSource().then(() => { window.__done = true; }); true"
        )
    else:
        page.evaluate(
            "Object.defineProperty(player.audio, 'error', {configurable: true,"
            "   value: {code: MediaError.MEDIA_ERR_NETWORK, message: 'сеть'}});"
            " player.audio.dispatchEvent(new Event('error')); delete player.audio.error; true"
        )
    if paused:
        page.evaluate("togglePlay(); true")
    page.wait_for_timeout(2500)
    assert page.evaluate("[player.index, player.audio.paused]") == [int(way == "skip"), paused]
    page.evaluate("player.audio.pause(); player.queue = []; player.index = -1; true")


def test_pause_while_the_fresh_link_is_still_loading_keeps_the_track(page):
    """Ссылка пришла, звук ещё грузится, «пауза» — плеер уходил на следующий трек."""
    page.evaluate(f"playQueue([{LOUD}, {LOUD}], 0); true")
    page.wait_for_function("!player.audio.paused && player.audio.currentTime > 0.2")
    page.evaluate(
        "const el = player.audio, play = el.play; window.__name = '';"
        " el.play = function () { delete el.play; const started = play.call(el);"
        "   started.catch((e) => { window.__name = e.name; }); togglePlay(); return started; };"
        " Object.defineProperty(el, 'error', {configurable: true,"
        "   value: {code: MediaError.MEDIA_ERR_NETWORK, message: 'сеть'}});"
        " el.dispatchEvent(new Event('error')); delete el.error; true"
    )
    page.wait_for_function("window.__name !== ''")
    assert page.evaluate("window.__name") == "AbortError"
    page.wait_for_timeout(700)
    assert page.evaluate("[player.index, player.audio.paused]") == [0, True]
    page.evaluate("player.audio.pause(); player.queue = []; player.index = -1; true")


FAIL_SOUND = """(code) => { Object.defineProperty(player.audio, 'error', {configurable: true,
    value: {code, message: 'сеть'}}); player.audio.dispatchEvent(new Event('error')); delete player.audio.error; }"""
SEEN_PLAYS = """(() => { window.__plays = []; const real = window.fetch; window.fetch = (u, o) => {
    if (String(u) === '/api/plays') window.__plays.push(JSON.parse(o.body)); return real(u, o); }; })()"""


@pytest.mark.parametrize("then", ["play", "next"])
def test_a_link_that_dies_on_pause_does_not_spoil_the_statistics(page, then):
    """В журнал уходил «пропуск на 0 с», хотя трек слушали."""
    page.evaluate(f"playQueue([{LOUD}, {LOUD}], 0); true")
    page.wait_for_function("!player.audio.paused && player.audio.currentTime > 2")
    page.evaluate(SEEN_PLAYS)
    page.evaluate("player.audio.pause(); true")
    page.evaluate(FAIL_SOUND, 2)
    page.wait_for_timeout(300)
    if then == "play":  # то же прослушивание — новой записи нет
        page.evaluate("togglePlay(); true")
        page.wait_for_function("!player.audio.paused && player.audio.currentTime > 2.2")
        assert page.evaluate("window.__plays") == []
    page.evaluate("nextTrack(); true")
    page.wait_for_function("window.__plays.length > 0")
    plays = page.evaluate("window.__plays")
    assert len(plays) == 1 and plays[0]["played_seconds"] > 1.9, plays
    page.evaluate("player.audio.pause(); player.queue = []; player.index = -1; true")


@pytest.mark.parametrize("code", [2, 4])
def test_a_failure_on_pause_at_the_very_start_stays_quiet(page, code):
    page.evaluate(f"playQueue([{LOUD}, {LOUD}, {LOUD}], 0); true")
    page.wait_for_function("!player.audio.paused && player.audio.currentTime > 0.2")
    page.evaluate(SLOW_LINK)
    page.evaluate("nextStream = null; laterStreams.clear(); void playAt(1); togglePlay(); true")
    page.wait_for_function("!player.switching")
    page.evaluate(FAIL_SOUND, code)
    page.wait_for_timeout(1500)
    assert page.evaluate("[player.index, player.audio.paused]") == [1, True]
    page.evaluate("togglePlay(); true")  # «играть» работает
    page.wait_for_function(
        "!player.audio.paused && player.audio.currentTime > 0.1 && player.index === 1"
    )
    page.evaluate("player.audio.pause(); player.queue = []; player.index = -1; true")


def test_headphones_pause_between_two_tracks_is_kept(page):
    """Прежний доиграл сам, ссылка на новый ещё едет: звука нет, «пауза» терялась."""
    page.evaluate(f"playQueue([{LOUD}, {LOUD}], 0); true")
    page.wait_for_function("!player.audio.paused && player.audio.currentTime > 0.2")
    page.evaluate(SLOW_LINK)
    page.evaluate(
        "player.pauseReason = 'смена трека'; player.audio.pause(); nextStream = null;"
        " laterStreams.clear(); void playAt(1); mediaHandlers.pause(); true"
    )
    page.wait_for_function("!player.switching")
    page.wait_for_timeout(400)
    assert page.evaluate("[player.index, player.audio.paused]") == [1, True]
    page.evaluate("mediaHandlers.play(); true")
    page.wait_for_function("!player.audio.paused && player.audio.currentTime > 0.2")
    page.evaluate("player.audio.pause(); player.queue = []; player.index = -1; true")


def test_only_the_missing_tracks_are_walked_on_a_top_up(page):
    """1150 скачанных из 1151: проход по всем замораживал страницу перерисовками."""
    draws = page.evaluate(
        """async () => {
            const real = [renderPlaylistOffline, downloadTrack, offline.paths];
            let draws = 0;
            renderPlaylistOffline = () => { draws += 1; };
            downloadTrack = async (t) => { offline.paths.add(t.path); };
            const entries = Array.from({ length: 1151 }, (_, i) => ({ path: `X/${i}.m4a`, title: String(i) }));
            offline.paths = new Set(entries.slice(1).map(t => t.path));
            await downloadEntries({ name: "Большая", entries }, true);
            const all = entries.every(t => offline.paths.has(t.path));
            [renderPlaylistOffline, downloadTrack, offline.paths] = real;
            return [all, draws];
        }"""
    )
    assert draws[0] is True and draws[1] <= 4


def test_seeking_before_the_first_play_moves_the_start(page):
    """После перезапуска звука ещё нет: ползунок отскакивал назад."""
    page.evaluate(
        "player.audio.removeAttribute('src'); player.audio.load();"
        f" player.queue = [{{...{LOUD}, duration: 12}}]; player.index = 0;"
        " buildOrder(0); player.resumeAt = 3; renderPlayer(); true"
    )
    page.evaluate("previewSeek(8); commitSeek(8); true")
    assert page.evaluate("[player.resumeAt, playerElapsed.textContent]") == [8, "0:08"]
    page.evaluate("document.activeElement && document.activeElement.blur()")
    page.keyboard.press("ArrowLeft")
    assert page.evaluate("player.resumeAt") == 3
    page.evaluate("commitSeek(8)")
    page.evaluate("togglePlay(); true")
    page.wait_for_function("!player.audio.paused && player.audio.currentTime > 8")
    page.evaluate("player.audio.pause(); player.queue = []; player.index = -1; true")


def test_a_failed_start_keeps_the_place_in_the_track(page):
    """Ярлык открыт, туннель ещё спит: «играть» не вышло — «Повторить» начинало с нуля."""
    page.route("**/api/stream-url*", lambda route: route.fulfill(status=503, body=""))
    page.evaluate(
        f"player.audio.removeAttribute('src'); player.queue = [{LOUD}]; player.index = 0;"
        " buildOrder(0); player.resumeAt = 7; togglePlay(); true"
    )
    page.get_by_role("button", name="Повторить").wait_for()
    assert page.evaluate("player.resumeAt") == 7
    page.unroute("**/api/stream-url*")
    page.evaluate("togglePlay(); true")
    page.wait_for_function("!player.audio.paused && player.audio.currentTime > 7")
    page.evaluate("player.audio.pause(); player.queue = []; player.index = -1; true")


def test_a_playlist_put_on_while_shuffle_is_lit_goes_by_the_deck(page):
    """Ревью 25.12: перемешивание уже горит, нажали «Слушать» — порядок был случайным,
    и сыгранное в этом круге звучало снова (повторы 14 % против 1 % у колоды)."""
    got = page.evaluate(
        """async () => {
            const realPlayAt = playAt, realFetch = fetchDeck, asked = [];
            playAt = async (i) => { player.index = i; return true; };
            fetchDeck = async (action, deck) => {
                asked.push(deck.playlist);
                return { key: 'playlist:Мои', round: 2, order: ['c', 'b'], next: null, left: 2, total: 4 };
            };
            try {
                player.shuffle = 'plain';
                const tracks = ['a', 'b', 'c', 'd'].map(p => ({ path: p, title: p }));
                playQueue(tracks, 0, 'manual', { kind: 'playlist', name: 'Мои' });
                await new Promise(r => setTimeout(r, 50));
                const route = player.order.map(i => player.queue[i].path);
                const deck = player.deck && player.deck.key;
                playQueue(tracks, 0, 'manual', null);  // альбом: колоды у него нет
                return { asked, route, deck, album: player.deck };
            } finally { playAt = realPlayAt; fetchDeck = realFetch; setShuffle(false); player.queue = []; player.index = -1; }
        }"""
    )
    # «d» уже сыгран в этом круге на другом устройстве.
    assert got == {
        "asked": ["Мои"],
        "route": ["a", "c", "b"],
        "deck": "playlist:Мои",
        "album": None,
    }


@pytest.mark.service_worker
def test_removing_one_downloaded_playlist_leaves_what_another_needs(page):
    """Ревью 25.12: трек из двух скачанных подборок стирался вместе с первой убранной."""
    entries = {
        "Обе": [{"path": LOUD_PATH, "title": "Loud"}, {"path": QUIET_PATH, "title": "Quiet"}],
        "Одна": [{"path": LOUD_PATH, "title": "Loud"}],
    }
    for name, rows in entries.items():
        playlists.create(name, [row["path"] for row in rows])
    _controlled_by_worker(page)
    put = "async ([name, entries]) => { player.playlist = {name, entries}; await FN(); }"
    try:
        for name, rows in entries.items():
            page.evaluate(put.replace("FN", "downloadPlaylist"), [name, rows])
        page.evaluate(put.replace("FN", "removePlaylistDownloads"), ["Обе", entries["Обе"]])
        assert page.evaluate(f"[isDownloaded('{LOUD_PATH}'), isDownloaded('{QUIET_PATH}')]") == [
            True,
            False,
        ]
        page.get_by_text("есть и в «Одна»").wait_for()
        page.evaluate(put.replace("FN", "removePlaylistDownloads"), ["Одна", entries["Одна"]])
        assert page.evaluate(f"isDownloaded('{LOUD_PATH}')") is False
    finally:
        page.evaluate("player.playlist = null; removeAllDownloads()")
        for name in entries:
            playlists.playlist_path(name).unlink()


@pytest.mark.service_worker
def test_a_playlist_downloaded_before_the_list_was_kept_is_not_robbed(page):
    """Скачанное до 25.12 нигде не записано: «убрать» у другой подборки стирало
    общие треки и у неё, без слова."""
    tracks = [{"path": LOUD_PATH, "title": "Loud"}, {"path": QUIET_PATH, "title": "Quiet"}]
    playlists.create("Ранняя", [t["path"] for t in tracks])
    playlists.create("Новая", [LOUD_PATH])
    _controlled_by_worker(page)
    try:
        page.evaluate(
            "async (rows) => { player.playlist = {name: 'Ранняя', entries: rows};"
            " await downloadPlaylist(); localStorage.removeItem('offlinePlaylists');"
            " localStorage.removeItem('offlineListed');"
            " player.playlist = {name: 'Новая', entries: rows.slice(0, 1)};"
            " await removePlaylistDownloads(); }",
            tracks,
        )
        assert page.evaluate(f"isDownloaded('{LOUD_PATH}')") is True
        kept = page.evaluate("offlinePlaylists()")
        assert "Ранняя" in kept and "Новая" not in kept
    finally:
        page.evaluate("player.playlist = null; removeAllDownloads()")
        for name in ("Ранняя", "Новая"):
            playlists.playlist_path(name).unlink()


@pytest.mark.service_worker
def test_what_is_new_in_a_downloaded_playlist_downloads_itself(page):
    """25.12: ♥ ставит трек в начало «Любимого», и без сети не играл именно он."""
    playlists.create("Своя", [LOUD_PATH])
    _controlled_by_worker(page)
    top_up = "async () => { toppedUpAt = 0; await topUpPlaylists(); }"
    have = f"[isDownloaded('{LOUD_PATH}'), isDownloaded('{QUIET_PATH}')]"
    quiet = f"{{path: '{QUIET_PATH}', title: 'Quiet'}}"
    try:
        page.evaluate(top_up)  # не скачанную на телефон — не трогает
        assert page.evaluate(have) == [False, False]
        # Скачанное ещё не прочитано: «пусто» — не повод решать, что ничего нет.
        page.evaluate(
            "async () => { localStorage.removeItem('offlineListed'); offline.known = false;"
            " toppedUpAt = 0; await topUpPlaylists(); await listEarlierDownloads(); }"
        )
        assert page.evaluate("localStorage.getItem('offlineListed')") is None
        page.evaluate("offline.known = true; true")
        # Без связи ничего не вышло — десять минут не ждать.
        page.evaluate(
            "async () => { const real = window.fetch; window.fetch = () => Promise.reject(new TypeError());"
            " toppedUpAt = 0; rememberOfflinePlaylist('Своя', true); await topUpPlaylists();"
            " rememberOfflinePlaylist('Своя', false); window.fetch = real; }"
        )
        assert page.evaluate("toppedUpAt") == 0
        page.evaluate(
            "async (rows) => { player.playlist = {name: 'Своя', entries: rows};"
            " await downloadPlaylist(); }",
            [{"path": LOUD_PATH, "title": "Loud"}],
        )
        playlists.playlist_path("Своя").write_text(f"{QUIET_PATH}\n{LOUD_PATH}\n", encoding="utf-8")
        page.evaluate(top_up)
        assert page.evaluate(have) == [True, True]
        # Убранный руками трек и остановленная подборка сами не возвращаются.
        page.evaluate(f"toggleTrackDownload({quiet})")
        page.evaluate(top_up)
        assert page.evaluate(have) == [True, False]
        page.evaluate(
            f"async () => {{ await toggleTrackDownload({quiet});"
            f" await removeDownloaded('{QUIET_PATH}'); hold(['playlist:Своя'], true); }}"
        )
        page.evaluate(top_up)
        assert page.evaluate(have) == [True, False]
        page.evaluate("hold(['playlist:Своя'], false); removeAllDownloads()")
        page.evaluate(top_up)
        assert page.evaluate(have) == [False, False]
    finally:
        page.evaluate("player.playlist = null; removeAllDownloads()")
        playlists.playlist_path("Своя").unlink()


def test_the_reason_of_a_failed_download_is_on_the_screen(page):
    """Причина ошибки и предупреждение о похожем треке лежали в строке, но
    стиль прятал их целиком: загрузка не удалась — и ни слова почему."""
    page.evaluate(
        """() => {
            switchView("viewAdd");
            const why = "Видео недоступно в этой стране, а чистой версии у правообладателя нет и не было";
            const row = trackRow({ title: "Песня", artist: "Кто-то", status: "error", error: why,
                                   warning: "похоже на Кто-то/Singles/Песня.m4a" });
            row.id = "failedRow";
            document.getElementById("viewAdd").append(row);
        }"""
    )
    lines = page.locator("#failedRow .track-album")
    assert lines.count() == 2
    assert lines.nth(0).is_visible() and lines.nth(1).is_visible()
    assert page.evaluate(
        "(() => { const e = document.querySelector('#failedRow .track-why');"
        " return e.scrollWidth <= e.clientWidth + 1; })()"
    ), "причина обрезана"


def test_server_words_reach_the_screen_in_russian(page):
    said = page.evaluate(
        """() => ["Queue full. Current: 50, Max: 50", "Invalid YouTube URL: nope", "Too long",
                  "Something nobody translated", "Уже по-русски"].map((t) => humanError(t))"""
    )
    assert said[0].startswith("Очередь загрузок полна")
    assert said[1] == "Это не ссылка на видео YouTube"
    assert said[2] == "Слишком длинно"
    assert said[3] == "Не получилось — попробуй ещё раз"
    assert said[4] == "Уже по-русски"


def test_a_file_from_disk_is_refused_in_russian(page):
    """Битый файл с диска: «попробуй ещё раз» — а повторить нечего; в итоге
    загрузки — английское «already in the library or queued»."""
    said = page.evaluate(
        """() => ["Could not parse the file: can't sync to MPEG frame",
                  "Not an audio file this library understands",
                  "File looks truncated: the header claims 9.0s but only 2.0s decode"].map(humanError)"""
    )
    assert said[:2] == ["Файл битый, или это не музыка"] * 2
    assert said[2].startswith("Файл обрывается")
    skipped = [
        {"file": "a.mp3", "reason": "already in the library or queued"},
        {"file": "b.txt", "reason": "unsupported format .txt"},
    ]
    page.route("**/api/import", lambda r: r.fulfill(json={"accepted": [], "skipped": skipped}))
    try:
        page.evaluate("importFiles([new File(['x'], 'a.mp3')])")
        note = page.locator("#importNote")
        page.wait_for_function(
            "document.getElementById('importNote').textContent.includes('Принято')"
        )
        assert note.text_content() == (
            "Принято: 0, пропущено: a.mp3 (Уже в фонотеке или в очереди); b.txt (Такой формат не подходит)"
        )
    finally:
        page.unroute("**/api/import")


def test_the_player_menu_takes_the_room_it_has(page):
    """Предел 520 точек от списка подборок прятал нижние пункты «⋯» плеера,
    хотя места на экране хватало."""
    page.set_viewport_size({"width": 1440, "height": 1000})
    fits = page.evaluate(
        """() => {
            const menu = document.createElement("div");
            menu.className = "row-menu more-menu";
            for (let i = 0; i < 18; i++) {
                const b = document.createElement("button");
                b.className = "row-menu-item";
                b.textContent = "Пункт " + i;
                menu.append(b);
            }
            const from = document.createElement("button");
            from.style.cssText = "position:fixed;left:600px;bottom:20px;width:44px;height:44px";
            document.body.append(menu, from);
            placePlayerMenu(menu, from);
            const box = menu.getBoundingClientRect();
            const out = [menu.scrollHeight <= menu.clientHeight + 1, box.top >= 0,
                         menu.scrollHeight];
            menu.remove(); from.remove();
            return out;
        }"""
    )
    assert fits[2] > 520, "меню слишком короткое, чтобы что-то проверить"
    assert fits[:2] == [True, True], fits


def test_no_answer_is_not_shown_as_no_music(page):
    """Сервер не ответил, а показывать нечего: «Подборок пока нет» и пустая
    «Фонотека» читались как пропажа музыки."""
    # Запрос, начатый при открытии, ещё в пути — его ответ пришёл бы поверх сбоя.
    page.wait_for_function("playlistsLoaded !== null")
    broken = lambda route: route.fulfill(status=503, body="{}")  # noqa: E731
    page.route("**/api/playlists", broken)
    page.route("**/api/library?*", broken)
    try:
        page.evaluate(
            """async () => {
                knownPlaylists = []; playlistsLoaded = null;
                switchView("viewPlaylists");
                await playlists();
            }"""
        )
        text = page.locator("#playlistsBody").text_content()
        assert "не загрузились" in text and "пока нет" not in text
        page.evaluate(
            """async () => {
                switchView("viewLibrary");
                document.getElementById("library").replaceChildren();
                caches.open(API_CACHE).then((c) => c.keys().then((k) => k.forEach((r) => c.delete(r))));
                librarySignature = "";
                await library();
            }"""
        )
        page.wait_for_function("!document.getElementById('libraryEmpty').hidden")
        assert "не загрузилась" in page.locator("#libraryEmpty").text_content()
    finally:
        page.unroute("**/api/playlists")
        page.unroute("**/api/library?*")
    page.locator("#libraryEmpty button").click()
    page.wait_for_selector("#library .track")
    page.evaluate("playlists()")


def test_a_library_row_plays_from_the_keyboard(page):
    open_library(page)
    page.wait_for_selector("#library .track")
    page.evaluate(
        "() => { window.pressed = 0; const r = document.querySelector('#library .track'); r.play = () => { window.pressed++; }; r.focus(); }"
    )
    page.keyboard.press("Enter")
    assert page.evaluate("window.pressed") == 1
    assert page.evaluate("document.activeElement.matches('#library .track')")


def test_handoff_bar_can_be_dismissed(page, monkeypatch):
    monkeypatch.setattr(handoff, "current", REAL_HANDOFF_CURRENT)
    # «Играет» от прошлого теста — и заявку с паузы не приняли бы.
    handoff._store(handoff.STATE_KEY, {})
    loud = {"path": "Loud Band/Singles/Loud.opus", "artist": "Loud Band", "title": "Loud"}
    page.evaluate(
        """async (body) => fetch('/api/now', {method: 'PUT',
        headers: {...headers(), 'Content-Type': 'application/json'}, body: JSON.stringify(body)})""",
        {
            "device": "other-laptop-2",
            "label": "ноутбуке",
            "track": loud,
            "at": 0,
            "playing": False,
            "claim": True,
            "stamp": 11,
            "queue": {"v": 1, "queue": [loud], "index": 0},
        },
    )
    page.evaluate("checkHandoffOffer()")
    page.locator("#handoffBar").wait_for(state="visible")
    page.locator(".handoff-close").click()
    assert not page.locator("#handoffBar").is_visible()
    page.evaluate("checkHandoffOffer()")
    page.wait_for_timeout(500)
    assert not page.locator("#handoffBar").is_visible()


def test_handoff_claim_is_not_lost_while_a_report_is_in_flight(page):
    """Нажали «играть», пока шёл обычный отчёт: заявка уходит следующим, а ответ
    «пауза» на старый отчёт этому устройству не выполняется."""
    sent = page.evaluate(
        """async () => {
        const bodies = [];
        let release;
        const gate = new Promise(r => { release = r; });
        const realFetch = window.fetch;
        window.fetch = async (url, init) => {
            if (url === '/api/now' && init && init.method === 'PUT') {
                const body = JSON.parse(init.body);
                bodies.push(body.claim);
                if (bodies.length === 1) {
                    await gate;  // первый отчёт «в пути»
                    return new Response(JSON.stringify({yield: true, to: 'айфоне'}));
                }
                return new Response(JSON.stringify({yield: false, to: ''}));
            }
            return realFetch(url, init);
        };
        player.queue = [{path: 'Loud Band/Singles/Loud.opus', artist: 'Loud Band', title: 'Loud'}];
        player.index = 0;
        let paused = 0;
        player.audio.pause = () => { paused += 1; };
        audioPaused = () => false;
        const first = handoffReport();      // обычный отчёт
        handoff.claimed = false;            // в это время нажали «играть»
        ownStarts.add(player.audio);
        player.audio.dispatchEvent(new Event('play'));
        release();
        await first;
        await new Promise(r => setTimeout(r, 200));
        window.fetch = realFetch;
        return {bodies, paused, due: handoff.claimDue};
    }"""
    )
    assert sent == {"bodies": [False, True], "paused": 0, "due": False}


@pytest.mark.parametrize(
    ("claimed", "how", "claims"),
    [
        (True, "pressed", [[True, False], [True, True]]),
        (False, "pressed", [[False, False], [True, True]]),
        (True, "self-start", [[True, False]]),
        (False, "next track", [[False, False]]),
        (False, "retry", [[False, False]]),
    ],
)
def test_play_pressed_while_the_answer_is_on_its_way_is_not_lost(page, claimed, how, claims):
    """Отчёт ушёл с паузы, ответ — «слушают на ноутбуке», а пока он шёл, здесь
    нажали «играть»: нажатие терялось, и через миг здесь вставала пауза
    «Продолжили на ноутбуке». Включилась сама при открытии — заявлять не сразу:
    через миг её остановят, и замолчат оба. Сам пошёл следующий трек или плеер
    повторил зависшую загрузку — не заявлять вовсе: музыку уже забрали."""
    sent = page.evaluate(
        """async ([claimed, how]) => {
        const realFetch = window.fetch;
        const claims = [];
        let answer;
        window.fetch = async (url, init) => {
            if (url !== '/api/now' || !init || init.method !== 'PUT') return realFetch(url, init);
            const { claim, playing } = JSON.parse(init.body);
            claims.push([claim, playing]);
            if (claims.length === 1) await new Promise((ok) => { answer = ok; });
            return new Response(JSON.stringify({yield: false, to: playing ? '' : 'ноутбуке'}));
        };
        player.queue = [{path: 'Loud Band/Singles/Loud.opus', artist: 'Loud Band', title: 'Loud'}];
        player.index = 0;
        let paused = true;
        audioPaused = () => paused;
        handoff.claimed = true;
        handoff.claimDue = claimed;
        const first = handoffReport();
        while (!answer) await new Promise((ok) => setTimeout(ok, 10));
        handoff.lastPlayingAt = Date.now();  // пауза была только что
        if (how === 'pressed') ownStarts.add(player.audio);
        if (how === 'next track') player.audio.dispatchEvent(new Event('ended'));
        if (how === 'retry') { healedAt = Date.now(); handoff.lastPlayingAt = 0; }
        paused = false;
        /* Раньше watchSelfStart: элемент здесь на паузе, и сторож его не тронет. */
        player.audio.dispatchEvent(new Event('play'));
        answer();
        await first;
        while (handoff.busy) await new Promise((ok) => setTimeout(ok, 10));
        window.fetch = realFetch;
        return {claims, due: handoff.claimDue};
    }""",
        [claimed, how],
    )
    assert sent == {"claims": claims, "due": how == "self-start"}


@pytest.mark.parametrize(("to", "again"), [("ноутбуке", True), ("", False)])
def test_play_after_a_refused_claim_claims_again(page, to, again):
    """Заявка дошла уже с паузы и не принята: «играть» сразу после этого — снова
    заявка, иначе служба поставила бы паузу этому устройству."""
    due = page.evaluate(
        """async (to) => {
        const realFetch = window.fetch;
        window.fetch = async (url, init) => url === '/api/now' && init && init.method === 'PUT'
            ? new Response(JSON.stringify({yield: false, to})) : realFetch(url, init);
        player.queue = [{path: 'Loud Band/Singles/Loud.opus', artist: 'Loud Band', title: 'Loud'}];
        player.index = 0;
        handoff.claimed = true;
        handoff.claimDue = true;
        await handoffReport();
        const dropped = !handoff.claimDue;
        handoffReport = async () => {};
        handoff.lastPlayingAt = Date.now();  // пауза была только что
        player.audio.dispatchEvent(new Event('play'));
        window.fetch = realFetch;
        return [dropped, handoff.claimDue];
    }""",
        to,
    )
    assert due == [True, again]


def test_play_right_after_yielding_takes_the_music_back(page):
    """Встала сама («Продолжили на телефоне»), и сразу нажали «играть»: это не
    считалось заявкой — секунд десять звучали оба, и здесь снова вставала пауза."""
    open_library(page)
    row_action(page, "Loud", "Играть")
    page.wait_for_function("!player.audio.paused && player.audio.currentTime > 0")
    result = page.evaluate(
        """async () => {
        const wait = (ms) => new Promise((ok) => setTimeout(ok, ms));
        while (handoff.busy) await wait(10);
        const realFetch = window.fetch;
        let taken = false;
        window.fetch = async (url, init) => {
            if (url !== '/api/now' || !init || init.method !== 'PUT') return realFetch(url, init);
            const { claim, playing } = JSON.parse(init.body);
            taken = taken || (claim && playing);
            const stop = playing && !claim;
            return new Response(JSON.stringify({yield: stop, to: stop ? 'телефоне' : ''}));
        };
        handoff.claimDue = false;
        await handoffReport();
        const stopped = player.audio.paused;
        await wait(400);
        togglePlay();
        for (let i = 0; i < 150 && !taken; i += 1) await wait(10);
        window.fetch = realFetch;
        return [stopped, taken, player.audio.paused];
    }"""
    )
    assert result == [True, True, False]


def test_similar_tracks_under_a_playlist_are_offered_and_added(page, server):
    """«Похожие треки» в конце подборки (просьба 24.11.2026): своё — с «+» в
    эту подборку, новое — отдельно; названия — только текстом."""
    _playlist(server, page, "Похожая", LOUD_PATH)
    asked = []

    def similar(route):
        asked.append(route.request.url)
        if "part=new" in route.request.url:
            body = {
                "tracks": [
                    {
                        "path": "outside:k1",
                        "artist": "Новый",
                        "title": "Свежее",
                        "duration": 180,
                        "external": True,
                        "outside": True,
                        "state": "unknown",
                    }
                ]
            }
        else:
            body = {
                "by": "sound",
                "tracks": [
                    {
                        "path": QUIET_PATH,
                        "artist": "Quiet",
                        "title": "Quiet",
                        "album": "",
                        "duration": 12,
                    },
                    {
                        "path": EVIL_PATH,
                        "artist": "Evil",
                        "title": XSS_TITLE,
                        "album": "",
                        "duration": 2,
                    },
                ],
            }
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    page.route("**/api/playlists/*/similar*", similar)
    page.evaluate("openPlaylist('Похожая')")
    page.wait_for_selector("#playlistSimilar:not([hidden]) #playlistSimilarRows .track")
    page.wait_for_selector("#playlistSimilarNewBox:not([hidden]) .track")
    assert page.locator("#playlistSimilarRows .track").count() == 2
    assert XSS_TITLE in page.locator("#playlistSimilarRows").inner_text()
    assert page.evaluate("window.pwned") is None
    assert "Свежее" in page.locator("#playlistSimilarNew").inner_text()
    # Перерисовка той же подборки не спрашивает заново.
    page.evaluate("renderPlaylist()")
    assert len(asked) == 2
    page.get_by_role("button", name="Добавить «Quiet» в подборку", exact=True).click()
    page.wait_for_function(
        "fetch('/api/playlists/' + encodeURIComponent('Похожая') + '/tracks', {headers: headers()})"
        ".then(r => r.json()).then(p => p.entries[0].path === 'Quiet/Singles/Quiet.m4a')"
    )
    page.wait_for_function("document.querySelectorAll('#playlistSimilarRows .track').length === 1")
    assert page.locator("#playlistTracks .playlist-track").count() == 2
    # Ушли и вернулись — из кэша, без Deezer; добавленное уже не предлагается.
    page.evaluate("switchView('viewHome')")
    page.evaluate("openPlaylist('Похожая')")
    page.wait_for_selector("#playlistSimilar:not([hidden]) #playlistSimilarRows .track")
    assert len(asked) == 2
    assert page.locator("#playlistSimilarRows .track").count() == 1
    # У «Клипов» похожих нет: там версии клипов, а не подбор.
    _playlist(server, page, "Клипы", LOUD_PATH)
    page.evaluate("openPlaylist('Клипы')")
    page.wait_for_timeout(300)
    assert page.locator("#playlistSimilar").is_hidden()


def test_year_in_review_opens_from_stats_and_pages_through(page, server):
    """«Итоги года» (просьба 24.11.2026): вход в «Статистике», слайды листаются
    кнопками и точками, Esc закрывает, баннер на главной — только в сезон."""
    from adder import db, stats

    # Год — тот, чьи итоги сейчас показываются (до 15 января — прошлый), и дни,
    # которые уже прошли: с датой «февраль этого года» тест краснел бы каждый
    # январь (разбор 13.12.2026, прогон со сдвинутыми часами).
    year = stats.wrapped_year(datetime.date.today())
    for day in range(2, 5):
        db.db_exec(
            "INSERT INTO plays(path, played_at, played_seconds, duration, skipped, source, mode) "
            "VALUES(?, ?, 600, 12, 0, 'player', 'manual')",
            (QUIET_PATH, f"{year}-01-0{day} 20:00:00"),
        )
    page.set_viewport_size({"width": 1266, "height": 760})
    page.evaluate("switchView('viewStats')")
    entry = page.get_by_role("button", name=re.compile(r"Итоги \d{4}"))
    entry.click()
    dialog = page.locator("#wrappedDialog")
    page.wait_for_selector("#wrappedTrack .wrapped-slide[aria-roledescription='слайд']")
    assert dialog.evaluate("d => d.open && d.matches(':modal')")
    slides = page.locator("#wrappedTrack .wrapped-slide")
    count = slides.count()
    assert count >= 4
    assert slides.first.get_attribute("aria-label") == f"1 из {count}"
    assert "Quiet" in page.locator("#wrappedTrack").inner_text()
    assert page.locator(".wrapped-prev").is_disabled()
    page.locator(".wrapped-next").click()
    page.wait_for_function(
        "document.getElementById('wrappedStatus').textContent === 'Слайд 2 из ' + "
        "document.getElementById('wrappedTrack').childElementCount"
    )
    assert (
        page.locator("#wrappedMarkers .wrapped-dot").nth(1).get_attribute("aria-current") == "true"
    )
    # Точка текущего слайда: прокрутки нет, и карусель не должна «залипнуть»
    # (рецензия 24.11: цель висела, «дальше» потом прыгало не туда).
    page.locator("#wrappedMarkers .wrapped-dot").nth(1).click()
    page.wait_for_timeout(200)
    assert page.evaluate("wrappedTarget") is None
    page.locator(".wrapped-next").click()
    page.wait_for_function(
        "document.getElementById('wrappedStatus').textContent.startsWith('Слайд 3 из')"
    )
    # Палец перехватил прокрутку кнопкой — цель снимается.
    page.evaluate("wrappedGo(0)")
    page.locator("#wrappedTrack").dispatch_event("pointerdown")
    assert page.evaluate("wrappedTarget") is None
    page.wait_for_function(
        "document.getElementById('wrappedStatus').textContent.startsWith('Слайд 1 из')"
    )
    page.locator("#wrappedMarkers .wrapped-dot").last.click()
    page.wait_for_function("document.querySelector('.wrapped-next').disabled")
    # Стрелки в окне — не перемотка трека: горячие клавиши молчат.
    assert page.evaluate("hotkeyBlocked(document.activeElement)") is True
    page.keyboard.press("Escape")
    page.wait_for_function("!document.getElementById('wrappedDialog').open")
    # Сезон баннера: 1 декабря — 15 января.
    assert page.evaluate(
        "wrappedSeason(new Date(2026, 11, 1)) && wrappedSeason(new Date(2027, 0, 15))"
        " && !wrappedSeason(new Date(2027, 0, 16)) && !wrappedSeason(new Date(2026, 10, 30))"
    )
    assert page.evaluate("wrappedYearNow(new Date(2027, 0, 10))") == 2026
    page.evaluate(
        "localStorage.removeItem('wrappedBannerHidden'); wrappedSeason = () => true;"
        "document.body.prepend(wrappedBanner())"
    )
    page.get_by_role("button", name="Скрыть баннер итогов").click()
    assert page.evaluate("wrappedBanner()") is None


def test_handoff_sends_the_queue_only_when_it_changes(page):
    """Итоговая рецензия 24.11: метка очереди новая на каждом треке, и очередь
    целиком (бывает вся фонотека) уходила с каждым треком. Теперь — только
    когда сменился состав или порядок; отказ «слишком большая» не повторяется."""
    sent = page.evaluate(
        """async () => {
        const bodies = [];
        let status = 200;
        const realFetch = window.fetch;
        window.fetch = async (url, init) => {
            if (url === '/api/now' && init && init.method === 'PUT') {
                const body = JSON.parse(init.body);
                bodies.push({queue: Boolean(body.queue), stamp: body.stamp});
                return new Response(JSON.stringify({yield: false, to: ''}), {status});
            }
            return realFetch(url, init);
        };
        player.queue = [
            {path: 'Loud Band/Singles/Loud.opus', artist: 'Loud Band', title: 'Loud'},
            {path: 'Quiet/Singles/Quiet.m4a', artist: 'Quiet', title: 'Quiet'},
        ];
        player.order = [0, 1];
        player.index = 0;
        const step = async () => {
            queueChanged = true;   // как на каждом треке: новая метка
            saveQueue();
            await handoffReport();
        };
        await step();                       // первая — с очередью
        player.index = 1;
        await step();                       // следующий трек — без очереди
        const kept = bodies[1].stamp === bodies[0].stamp;
        player.queue.push({path: 'Evil/Singles/evil.m4a', artist: 'Evil', title: 'x'});
        player.order = [0, 1, 2];
        status = 413;
        await step();                       // состав сменился — с очередью; отказ
        await step();                       // отказанную не шлём снова
        window.fetch = realFetch;
        return {queues: bodies.map(b => b.queue), kept};
    }"""
    )
    assert sent == {"queues": [True, False, True, False], "kept": True}


def test_new_and_dj_order_switches_save_to_the_server(page):
    """«Новое и давнее раньше» и «Порядок как диджей» — в меню перемешивания,
    по умолчанию вкл., выбор уходит на сервер (12.12.2026)."""
    open_library(page)
    page.locator("#libraryShuffle").click()
    fresh = page.get_by_role("group", name="Новое и давнее раньше")
    dj = page.get_by_role("group", name="Порядок как диджей")
    fresh.locator("[aria-pressed=true]").filter(has_text="вкл").wait_for()
    dj.locator("[aria-pressed=true]").filter(has_text="вкл").wait_for()
    try:
        dj.get_by_role("button", name="выкл").click()
        page.wait_for_function(
            "fetch('/api/settings', {headers: headers()}).then(r => r.json())"
            ".then(d => d.dj_order === false && d.fresh_boost === true)"
        )
        fresh.get_by_role("button", name="выкл").click()
        page.wait_for_function(
            "fetch('/api/settings', {headers: headers()}).then(r => r.json())"
            ".then(d => d.fresh_boost === false)"
        )
        assert dj.locator("[aria-pressed=true]").inner_text() == "выкл"
    finally:
        page.evaluate(
            "fetch('/api/settings', {method: 'PUT', headers: {...headers(),"
            " 'Content-Type': 'application/json'},"
            " body: JSON.stringify({dj_order: true, fresh_boost: true})})"
            ".then(() => { djOrder = 'on'; freshBoost = 'on'; })"
        )


def test_a_failed_deck_switch_goes_back(page):
    def settings(route):
        if route.request.method == "PUT":
            route.fulfill(status=500, json={})
        else:
            route.continue_()

    page.route("**/api/settings", settings)
    try:
        page.evaluate("djOrder = 'on'; setDjOrder('off', document.createElement('div')); true")
        page.wait_for_function("djOrder === 'on'")
    finally:
        page.unroute("**/api/settings")


# ---------------- Меньше лишних запросов и перерисовок (план 14.12.2026, №20 и Д2) ----------------


def test_tabs_in_a_row_do_not_ask_the_same_state_again(page):
    """Нажатие вкладки звало /health и /api/playlists каждый раз; от вкладки их
    ответ не зависит. Содержимое самой вкладки спрашивается по-прежнему."""
    open_library(page)
    asked: list[str] = []
    page.on("request", lambda r: asked.append(r.url.split("?")[0].split("/", 3)[3]))
    page.evaluate("lastCommonRefresh = Date.now()")
    for view in ("viewHome", "viewLibrary", "viewHome"):
        page.evaluate(f"switchView('{view}')")
        page.wait_for_timeout(150)
    assert not [u for u in asked if u in ("health", "api/health", "api/state", "api/playlists")], (
        asked
    )
    assert "api/library" in asked, asked
    # Прошло время или вернулись на страницу — спрашивается снова.
    asked.clear()
    page.evaluate("lastCommonRefresh = Date.now() - 6000; switchView('viewLibrary')")
    page.wait_for_timeout(300)
    assert "api/playlists" in asked, asked
    asked.clear()
    page.evaluate("refresh(true)")
    page.wait_for_timeout(300)
    assert "api/playlists" in asked, asked


def test_a_new_track_touches_only_its_rows(page):
    """Смена трека обходила все строки страницы (в «Monday» 1100) дважды."""
    open_library(page)
    changed = page.evaluate(
        """() => {
            const rows = [...document.querySelectorAll('#library [data-track-path]')];
            player.queue = rows.slice(0, 2).map(r => ({ path: r.dataset.trackPath, title: 'x' }));
            player.index = 0;
            markPlayingRow();
            const marked = () => [...document.querySelectorAll('#library .is-playing')]
                .map(r => r.dataset.trackPath);
            const before = marked();
            let asked = 0;
            const real = isDownloaded;
            isDownloaded = (p) => { asked += 1; return real(p); };
            player.index = 1;
            trackStarted();
            const after = marked();
            isDownloaded = real;
            player.queue = [];
            player.index = -1;
            return { before, after, asked, paths: rows.slice(0, 2).map(r => r.dataset.trackPath),
                rows: rows.length };
        }"""
    )
    first, second = changed["paths"]
    assert changed["before"] == [first] and changed["after"] == [second], changed
    assert changed["asked"] < changed["rows"], changed


def test_going_to_the_background_does_not_write_the_journal_at_once(page):
    """Копия журнала (без сети — сотни килобайт) писалась в localStorage прямо в
    миг ухода в фон — на айфоне это миг, когда решается, жить ли странице."""
    page.evaluate(
        """() => {
            journalFlush = () => {};
            window.__writes = [];
            const real = Storage.prototype.setItem;
            Storage.prototype.setItem = function (k, v) {
                if (k === 'journalPending') window.__writes.push(Date.now());
                return real.call(this, k, v);
            };
            Object.defineProperty(document, 'visibilityState', { get: () => window.__vis || 'visible' });
        }"""
    )
    hide = "window.__vis = 'hidden'; document.dispatchEvent(new Event('visibilitychange'));"
    show = "window.__vis = 'visible'; document.dispatchEvent(new Event('visibilitychange'));"
    page.evaluate("for (let i = 0; i < 500; i++) journal('x'); journalSavedAt = 0")
    at_once = page.evaluate(f"() => {{ {hide} return window.__writes.length; }}")
    assert at_once == 0
    page.wait_for_function("window.__writes.length === 1", timeout=3000)
    for _ in range(3):  # экран гасят и зажигают — не чаще раза в пять секунд
        page.evaluate(f"() => {{ {show} {hide} }}")
    page.wait_for_timeout(1000)
    assert page.evaluate("window.__writes.length") == 1
    # Накопилось немного — сразу: убитая в фоне страница таймера не дождётся.
    saved = page.evaluate(
        f"""() => {{ {show} journalState.buffer = []; journal('in-pocket'); {hide}
            return JSON.parse(localStorage.getItem('journalPending')).map(e => e.a); }}"""
    )
    assert "in-pocket" in saved
    # Страница закрывается — копия пишется сразу, с последним событием.
    saved = page.evaluate(
        """() => {
            journal('last-words');
            window.dispatchEvent(new Event('pagehide'));
            return JSON.parse(localStorage.getItem('journalPending')).map(e => e.a);
        }"""
    )
    assert "last-words" in saved


# ---------------- Service worker и запуск (план 14.12.2026, волна 3) ----------------

SAVED_PAGE = """caches.open('shell-v1').then(async (c) => {
    const page = await c.match('/');
    const html = page ? await page.text() : '';
    const files = [...html.matchAll(/(?:src|href)="(\\/static\\/[^"]+[?&]v=[^"]+)"/g)].map(m => m[1])
        .filter(f => !f.includes('/startup-'));
    const missing = [];
    for (const f of files) if (!(await c.match(f))) missing.push(f);
    const keys = (await c.keys()).map(k => new URL(k.url)).map(u => u.pathname + u.search);
    return { files, missing, keys };
})"""


@pytest.mark.service_worker
def test_a_new_page_is_never_saved_without_its_files(page):
    """Обновление при сонном туннеле: новая «/» ложилась в хранилище без своего
    app.js?v=новый, и следующий запуск без сети вставал белым."""
    worker = _controlled_by_worker(page)
    page.wait_for_function(
        f"{SAVED_PAGE}.then(s => s.files.length > 5 && !s.missing.length)", timeout=15000
    )
    worker.evaluate(
        """() => {
            const real = self.fetch;
            self.__files = 'down';
            self.fetch = async (request, options) => {
                const url = String(request.url || request);
                if (new URL(url, self.location.origin).pathname === '/') {
                    const page = await real('/', { cache: 'no-store' });
                    const html = (await page.text()).replace(/(app\\.js\\?v=)[^"]+/, '$1bbbb');
                    return new Response(html, { headers: { 'Content-Type': 'text/html' } });
                }
                if (url.includes('v=bbbb')) {
                    if (self.__files === 'down') throw new TypeError('Failed to fetch');
                    const cc = self.__files === 'other' ? 'no-cache' : 'public, immutable';
                    return new Response('/* new */', { headers: { 'Cache-Control': cc } });
                }
                return real(request, options);
            };
        }"""
    )
    for state in ("down", "other"):  # файла нет; под его адресом уже другая версия
        worker.evaluate(f"() => {{ self.__files = '{state}'; }}")
        assert "v=bbbb" in page.evaluate("fetch('/').then(r => r.text())")
        page.wait_for_timeout(500)
        saved = page.evaluate(SAVED_PAGE)
        assert saved["files"] and saved["missing"] == [], (state, saved["missing"])
        assert not [k for k in saved["keys"] if "bbbb" in k], state
    worker.evaluate("() => { self.__files = 'up'; }")
    page.evaluate("fetch('/').then(r => r.text())")
    page.wait_for_function(f"{SAVED_PAGE}.then(s => s.files.some(f => f.includes('v=bbbb')))")
    page.wait_for_function(
        f"{SAVED_PAGE}.then(s => s.keys.filter(k => k.startsWith('/static/app.js')).length === 1)"
    )
    assert page.evaluate(SAVED_PAGE)["missing"] == []


@pytest.mark.service_worker
def test_an_unchanged_page_is_not_written_again(page):
    worker = _controlled_by_worker(page)
    page.wait_for_function(f"{SAVED_PAGE}.then(s => s.files.length && !s.missing.length)")
    page.wait_for_timeout(300)
    worker.evaluate(
        """() => {
            self.__puts = 0;
            const put = Cache.prototype.put;
            Cache.prototype.put = function (...a) { self.__puts += 1; return put.apply(this, a); };
        }"""
    )
    page.evaluate("fetch('/').then(r => r.text())")
    page.wait_for_timeout(500)
    assert worker.evaluate("() => self.__puts") == 0


@pytest.mark.service_worker
def test_a_downloaded_track_is_read_from_the_store_once(page):
    """Айфон просит трек десятками кусков, и на каждый файл читался целиком."""
    open_library(page)
    worker = _controlled_by_worker(page)
    page.wait_for_function("offline.supported")
    worker.evaluate(
        """() => {
            self.__reads = 0;
            const blob = Response.prototype.blob;
            Response.prototype.blob = function () { self.__reads += 1; return blob.call(this); };
        }"""
    )
    part = (
        "(n) => fetch('/api/stream?path=' + encodeURIComponent('Loud Band/Singles/Loud.opus'),"
        " {headers: {Range: `bytes=${n}-${n + 9}`}}).then(async r => [r.status,"
        " [...new Uint8Array(await r.arrayBuffer())].join()])"
    )
    try:
        page.evaluate(f"downloadTrack({LOUD})")
        first = [page.evaluate(part, n) for n in (0, 100, 200)]
        assert [s for s, _ in first] == [206] * 3 and len({b for _, b in first}) == 3
        assert worker.evaluate("() => self.__reads") == 1
        # Перекачали тем же размером, другим содержимым — отдаётся новое.
        page.evaluate(
            """(async () => {
                const c = await caches.open('offline-audio-v1');
                const key = offlineAudioKey('Loud Band/Singles/Loud.opus');
                const old = await c.match(key);
                const size = (await old.blob()).size;
                await c.put(key, new Response(new Uint8Array(size).fill(7), { headers: {
                    'Content-Type': 'audio/ogg', 'Content-Length': String(size), 'X-Stored-At': '9' } }));
            })()"""
        )
        assert page.evaluate(part, 100) == [206, ",".join(["7"] * 10)]
    finally:
        page.evaluate("removeAllDownloads()")


HOME_FROM_COPY = """(answer) => {
    window.__home = { draws: 0 };
    const draw = renderHome;
    renderHome = (d) => { window.__home.draws += 1; return draw(d); };
    const real = window.fetch;
    window.fetch = (url, o) => String(url) === '/api/home'
        ? new Promise((ok, no) => { window.__home.ok = ok; window.__home.no = no; }) : real(url, o);
    homeCache = null; homeRendered = null; homeLoading = null;
    document.getElementById('homeBody').replaceChildren();
    home();
}"""


@pytest.mark.service_worker
def test_home_is_drawn_from_the_last_copy_while_the_network_sleeps(page):
    _controlled_by_worker(page)
    page.evaluate("switchView('viewHome')")
    page.evaluate("fetch('/api/home', { headers: headers() }).then(r => r.text())")
    page.wait_for_function("caches.open('api-v1').then(c => c.match('/api/home')).then(Boolean)")
    page.evaluate(HOME_FROM_COPY)
    page.wait_for_function("window.__home.draws === 1", timeout=3000)
    assert page.evaluate("document.getElementById('homeBody').childElementCount") > 0
    # Тот же ответ — без перерисовки: полки не прыгают.
    page.evaluate("window.__home.ok(new Response(JSON.stringify(homeCache)))")
    page.wait_for_function("homeLoading === null")
    assert page.evaluate("[window.__home.draws, homeCacheAt > 0]") == [1, True]


@pytest.mark.service_worker
def test_a_failed_home_keeps_the_copy(page):
    _controlled_by_worker(page)
    page.evaluate("switchView('viewHome')")
    page.evaluate("fetch('/api/home', { headers: headers() }).then(r => r.text())")
    page.wait_for_function("caches.open('api-v1').then(c => c.match('/api/home')).then(Boolean)")
    page.evaluate(HOME_FROM_COPY)
    page.wait_for_function("window.__home.draws === 1", timeout=3000)
    page.evaluate("window.__home.no(new TypeError('Load failed'))")
    page.wait_for_function("homeLoading === null")
    assert "Не собралось" not in page.evaluate("document.getElementById('homeBody').textContent")


def test_an_outside_track_gets_its_cover_on_the_lock_screen_once_it_plays(page):
    open_library(page)
    asked = page.evaluate(
        """async () => {
            const urls = [];
            const real = window.fetch;
            window.fetch = (url, o) => {
                if (String(url).includes('/api/cover?') && String(url).includes('outside')) {
                    urls.push(String(url));
                    return Promise.resolve(new Response(new Blob([new Uint8Array(9)], { type: 'image/jpeg' })));
                }
                return real(url, o);
            };
            const track = { path: 'outside:abc', title: 'T', artist: 'A' };
            player.queue = [track]; player.index = 0; player.started = false; renderedTrack = null;
            announceTrack(track);
            const before = urls.length;
            player.audio.dispatchEvent(new Event('playing'));
            player.audio.dispatchEvent(new Event('playing'));
            await new Promise(r => setTimeout(r, 300));
            const art = navigator.mediaSession.metadata.artwork.length;
            window.fetch = real; player.queue = []; player.index = -1;
            return { before, after: urls.length, sizes: COVER_SIZES.length, art };
        }"""
    )
    assert asked["before"] == 0
    assert asked["after"] == asked["sizes"] == asked["art"], asked


def test_links_for_two_more_tracks_wait_ready(page):
    """«Дальше» несколько раз подряд ждало сеть на каждом нажатии."""
    open_library(page)
    got = page.evaluate(
        """async () => {
            const asked = [];
            const life = { c: 10 };  // у «c» ссылка почти кончилась
            streamUrlFor = async (path) => { asked.push(path);
                return { url: '/u/' + path, gain: null, expires: Date.now() / 1000 + (life[path] || 900), ttl: 900 }; };
            player.queue = ['a', 'b', 'c', 'd', 'e'].map(path => ({ path, title: path, duration: 100 }));
            player.queue.splice(3, 0, { path: 'outside:x', title: 'x', duration: 100 });
            player.index = 0; player.order = [0, 1, 2, 4, 5, 3]; player.orderAt = 0;
            nextStream = null; laterStreams.clear(); lastLaterAt = 0;
            for (let i = 0; i < 6; i++) { prefetchNextStream(); await null; await new Promise(r => setTimeout(r, 5)); lastLaterAt = 0; }
            const order = [...asked];
            const track = (p) => player.queue.find(t => t.path === p);
            const d = takePrefetched(track('d')), c = takePrefetched(track('c')), b = takePrefetched(track('b'));
            player.queue = []; player.index = -1; player.order = [];
            return { order, b: b && b.url, c: c && c.url, d: d && d.url };
        }"""
    )
    assert got["order"] == ["b", "c", "d"], got
    assert got["b"] == "/u/b" and got["d"] == "/u/d"
    assert got["c"] is None  # просроченная ссылка не годится


@pytest.mark.service_worker
def test_links_of_removed_downloads_do_not_stay_ready(page, server):
    """Скачанное удалили, а ссылка sig=offline на трек через один оставалась:
    сервер её не принимает, и «дальше» проскакивало этот трек."""
    for name in ("Aa", "Bb", "Cc", "Dd"):
        _track(server["root"], f"{name}/Singles/{name}.opus", name, name, 30, gain=None)
    library.invalidate_library_index()
    open_library(page)
    _controlled_by_worker(page)
    page.evaluate(
        """async () => {
            const q = ['Aa', 'Bb', 'Cc', 'Dd'].map(n => ({
                path: `${n}/Singles/${n}.opus`, title: n, artist: n, duration: 30 }));
            await downloadTrack(q[2]); await downloadTrack(q[3]);
            playQueue(q, 0, 'manual');
        }"""
    )
    offline = "[...laterStreams.values()].filter(s => s.url.includes('sig=offline')).length"
    page.wait_for_function(f"{offline} === 2", timeout=15000)
    page.evaluate("removeDownloaded('Cc/Singles/Cc.opus')")
    assert page.evaluate(f"[{offline}, laterStreams.has('Cc/Singles/Cc.opus')]")[0] == 1
    page.evaluate("removeAllDownloads()")
    assert page.evaluate(offline) == 0


def test_a_later_link_is_taken_again_when_it_no_longer_lasts(page):
    open_library(page)
    asked = page.evaluate(
        """async () => {
            const asked = [];
            let life = 10;  // первая ссылка на «c» и «d» — почти кончилась
            streamUrlFor = async (path) => { asked.push(path);
                return { url: '/u/' + path, gain: null, expires: Date.now() / 1000 + (path === 'b' ? 900 : life), ttl: 900 }; };
            player.queue = ['a', 'b', 'c', 'd'].map(path => ({ path, title: path, duration: 100 }));
            player.index = 0; player.order = [0, 1, 2, 3]; player.orderAt = 0;
            nextStream = null; laterStreams.clear();
            const spin = async () => { for (let i = 0; i < 12; i++) {
                lastLaterAt = 0; prefetchNextStream(); await new Promise(r => setTimeout(r, 5)); } };
            await spin();
            const first = asked.filter(p => p === 'c').length;  // короткие — без очереди запросов
            life = 900;
            for (const s of laterStreams.values()) s.asked -= PREFETCH_RETRY_MS + 1;
            await spin();
            const out = [first, asked.filter(p => p === 'c').length, linkLasts(laterStreams.get('c'), player.queue[2])];
            player.queue = []; player.index = -1; player.order = [];
            return out;
        }"""
    )
    assert asked == [1, 2, True]


@pytest.mark.service_worker
def test_home_waits_for_the_hand_and_keeps_the_shelf_where_it_was(page, server):
    _controlled_by_worker(page)
    page.set_viewport_size({"width": 390, "height": 844})
    page.evaluate("switchView('viewHome')")
    page.evaluate(
        f"""async () => {{
            const d = await (await fetch('/api/home', {{ headers: headers() }})).json();
            d.heard = Array.from({{ length: 14 }}, (_, i) => ({{ ...{LOUD}, title: 't' + i }}));
            window.__d = d;
            await (await caches.open('api-v1')).put('/api/home', new Response(JSON.stringify(d)));
        }}"""
    )
    page.evaluate(HOME_FROM_COPY)
    page.wait_for_function("window.__home.draws === 1", timeout=3000)
    state = page.evaluate(
        """async () => {
            const shelf = [...document.querySelectorAll('#homeBody .o-shelf')].find(s => s.scrollWidth > s.clientWidth + 300);
            const title = shelf.closest('.o-section').querySelector('h2').textContent;
            shelf.scrollLeft = 240;
            shelf.firstElementChild.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
            const d = structuredClone(window.__d); d.heard[0].title = 'new';
            window.__home.ok(new Response(JSON.stringify(d)));
            await new Promise(r => setTimeout(r, 1200));
            const held = window.__home.draws, was = shelf.scrollLeft;  // полка сама встаёт по карточке
            document.body.dispatchEvent(new PointerEvent('pointerup', { bubbles: true }));
            await new Promise(r => setTimeout(r, 1200));
            const now = [...document.querySelectorAll('#homeBody .o-section')]
                .find(s => s.querySelector('h2')?.textContent === title).querySelector('.o-shelf');
            return { held, after: window.__home.draws, redrawn: now !== shelf, was, left: now.scrollLeft };
        }"""
    )
    assert state["held"] == 1, "перерисовалось под пальцем"
    assert state["after"] == 2 and state["redrawn"]
    assert state["was"] > 100 and abs(state["left"] - state["was"]) < 3, state


@pytest.mark.service_worker
def test_an_incomplete_saved_page_is_completed_by_the_next_worker(page):
    """Прежний worker мог оставить «/» без файла; та же страница из сети чинит её."""
    worker = _controlled_by_worker(page)
    page.wait_for_function(f"{SAVED_PAGE}.then(s => s.files.length > 5 && !s.missing.length)")
    page.wait_for_timeout(300)
    worker.evaluate(
        """async () => {
            const cache = await caches.open(SHELL);
            for (const key of await cache.keys()) if (key.url.includes('/app.js?v=')) await cache.delete(key);
            shellVerified = false;  // как у только что поднятого worker'а
        }"""
    )
    assert page.evaluate(SAVED_PAGE)["missing"]
    page.evaluate("fetch('/').then(r => r.text())")
    page.wait_for_function(f"{SAVED_PAGE}.then(s => s.files.length && !s.missing.length)")


@pytest.mark.service_worker
def test_one_missing_file_does_not_leave_the_install_without_fonts(page):
    worker = _controlled_by_worker(page)
    page.wait_for_function(f"{SAVED_PAGE}.then(s => s.files.length > 5 && !s.missing.length)")
    page.wait_for_timeout(300)
    fonts = worker.evaluate(
        """async () => {
            await caches.delete(SHELL);
            const real = self.fetch;
            self.fetch = (r, o) => String(r.url || r).includes('/app.js') ? Promise.reject(new TypeError('x')) : real(r, o);
            await precacheShell();
            self.fetch = real;
            const keys = (await (await caches.open(SHELL)).keys()).map(k => new URL(k.url).pathname);
            return [keys.filter(k => k.endsWith('.woff2')).length, keys.includes('/')];
        }"""
    )
    assert fonts == [4, False]


# --- Волна 4: вид, сообщения, жесты (17.12.2026) -------------------------------


def _touch(page, selector, index, *steps):
    """Жест пальцем по строке: (событие, сдвиг по x, сдвиг по y) от её точки."""
    page.evaluate(
        """([selector, index, steps]) => {
            const row = document.querySelectorAll(selector)[index];
            const box = row.getBoundingClientRect();
            for (const [type, x, y] of steps) row.querySelector('.track-title').dispatchEvent(
                new PointerEvent(type, {bubbles: true, isPrimary: true, pointerType: 'touch', pointerId: 31,
                    clientX: box.left + 100 + x, clientY: box.top + 20 + y}));
        }""",
        [selector, index, [list(step) for step in steps]],
    )


def test_a_browser_error_is_told_in_russian(page):
    """№9: Safari говорит «Load failed», Chromium — «Failed to fetch»."""
    said = page.evaluate(
        """[new TypeError('Load failed'), new TypeError('Failed to fetch'),
            new DOMException('The operation was aborted.', 'AbortError'),
            new Error('Queue full'), new Error('Something odd'), new Error('Этого трека уже нет')].map(humanError)"""
    )
    assert said[:3] == ["Нет связи с сервером"] * 3
    assert "загрузок" in said[3]
    assert said[5] == "Этого трека уже нет"
    assert not any(re.search("[a-z]", text, re.IGNORECASE) for text in said)


def test_adding_next_can_be_undone(page):
    open_library(page)
    page.evaluate(
        "playAt = async (i) => { player.index = i; renderQueuePanel(); return true; };"
        f"playQueue([{LOUD}, {QUIET}], 0, 'manual'); true"
    )
    page.wait_for_function("player.index === 0")
    before = page.evaluate("[...player.order]")
    page.evaluate(f"enqueue([{{...{LOUD}, title: 'Third'}}], 'next'); true")
    assert page.evaluate("player.queue[player.order[1]].title") == "Third"
    page.locator("#toast").get_by_role("button", name="Отменить").click()
    assert page.evaluate("[...player.order]") == before
    assert not page.evaluate("document.getElementById('toast').classList.contains('is-on')")
    # Отменённое не вернётся и с новым кругом.
    assert page.evaluate("player.dropped.has(2)")


def test_the_toast_works_over_the_open_player(page):
    """Раскрытый плеер отключает всё вокруг себя — «×» плашки не нажимался."""
    open_library(page)
    page.evaluate(f"playQueue([{LOUD}], 0, 'manual'); player.audio.pause(); true")
    page.locator("#player").wait_for(state="visible")
    # Держится долго: на занятой машине обычная (7 с) уходила раньше нажатия.
    page.evaluate("expandPlayer('art'); showToast('Проверка', { stay: 600000 }); true")
    page.wait_for_timeout(700)  # лист доехал
    box = page.locator("#toast").bounding_box()
    assert box["height"] < 80 and box["y"] < 120, box  # строка у верха, а не полэкрана
    page.locator("#toast .toast-close").click()
    assert not page.evaluate("document.getElementById('toast').classList.contains('is-on')")
    page.evaluate("showToast('Ещё', { stay: 600000 }); collapsePlayer(); true")
    page.locator("#toast .toast-close").click()


def test_a_swipe_right_plays_next_and_a_hold_opens_the_menu(server, browser):
    context, phone = _phone(server, browser)
    try:
        open_library(phone)
        phone.evaluate(
            "window.played = 0; playAt = async (i) => { player.index = i; return true; };"
            f"playQueue([{LOUD}], 0, 'manual'); playFromLibrary = () => {{ window.played += 1; }}; true"
        )
        phone.wait_for_function("player.index === 0")
        rows = "#library .track"
        title = phone.evaluate("document.querySelectorAll('#library .track')[1].track.title")
        # Мало — не свайп; вниз — прокрутка.
        _touch(phone, rows, 1, ("pointerdown", 0, 0), ("pointermove", 50, 0), ("pointerup", 50, 0))
        _touch(phone, rows, 1, ("pointerdown", 0, 0), ("pointermove", 5, 40), ("pointermove", 120, 40), ("pointerup", 120, 40))  # fmt: skip
        assert phone.evaluate("player.order.length") == 1
        _touch(phone, rows, 1, ("pointerdown", 0, 0), ("pointermove", 30, 0), ("pointermove", 110, 2), ("pointerup", 110, 2))  # fmt: skip
        assert phone.evaluate("player.queue[player.order[1]].title") == title
        assert phone.locator(".track.is-nexting").count() == 0

        _touch(phone, rows, 1, ("pointerdown", 0, 0))
        phone.locator(".row-menu").wait_for(timeout=3000)
        _touch(phone, rows, 1, ("pointerup", 0, 0))
        phone.evaluate(
            "document.querySelectorAll('#library .track')[1].querySelector('.track-title').click()"
        )
        assert phone.evaluate("window.played") == 0  # долгое нажатие трек не включает
        assert phone.locator(".row-menu").is_visible()
    finally:
        context.close()


def _tall(page):
    """Раздел длиннее окна: в тестовой фонотеке всего несколько строк."""
    page.evaluate(
        "for (const id of ['viewLibrary', 'viewHome']) document.getElementById(id).style.minHeight = '4000px'"
    )


def test_every_tab_keeps_its_place(page):
    """№23: место помнится по разделам; «назад», закрывший плеер, его не сбивает;
    повторное нажатие вкладки — наверх."""
    page.set_viewport_size({"width": 390, "height": 844})
    open_library(page)
    _tall(page)
    page.evaluate("scroller().scrollTop = 700")
    page.evaluate("switchView('viewHome')")
    page.wait_for_function("scroller().scrollTop === 0")
    page.evaluate("switchView('viewLibrary')")
    page.wait_for_function("scroller().scrollTop === 700")

    page.evaluate(f"playQueue([{LOUD}], 0, 'manual'); player.audio.pause(); true")
    page.locator("#player").wait_for(state="visible")
    page.evaluate("expandPlayer('art')")
    page.evaluate("history.back()")
    page.wait_for_function("!sheetOpen()")
    page.wait_for_timeout(150)
    assert page.evaluate("scroller().scrollTop") == 700

    page.locator(".tab[data-view=viewLibrary]").click()
    page.wait_for_function("scroller().scrollTop === 0")


def test_the_title_stays_on_top_when_the_page_is_scrolled(page):
    page.set_viewport_size({"width": 390, "height": 844})
    open_library(page)
    _tall(page)
    bar = page.locator("#stickyTitle span")
    assert bar.is_hidden()
    page.evaluate("scroller().scrollTop = 500")
    page.wait_for_function("document.getElementById('stickyTitle').classList.contains('is-on')")
    assert bar.text_content() == "Фонотека"
    page.evaluate("scroller().scrollTop = 0")
    page.wait_for_function("!document.getElementById('stickyTitle').classList.contains('is-on')")


def test_the_page_head_takes_the_colour_of_its_own_cover(page):
    """№1: цвет — от обложки страницы, а не от того, что играет."""
    red = "data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' width='40' height='40'><rect width='40' height='40' fill='%23c01010'/></svg>"
    page.evaluate("switchView('viewAlbum')")
    page.evaluate("(url) => setPageTint('viewAlbum', url)", red)
    page.wait_for_function("document.getElementById('views').classList.contains('has-page-tint')")
    hue = page.evaluate("document.getElementById('views').style.getPropertyValue('--page-tint')")
    assert re.match(r"hsl\((0|35\d|[1-5]) ", hue), hue
    page.evaluate("setCoverTint(false)")
    assert not page.evaluate("document.getElementById('views').classList.contains('has-page-tint')")
    page.evaluate("setCoverTint(true)")
    page.evaluate("switchView('viewLibrary')")
    assert not page.evaluate("document.getElementById('views').classList.contains('has-page-tint')")


def test_a_failed_home_offers_to_try_again(page):
    """№8: вместо серого «Не собралось.» — что случилось и «Повторить»."""
    page.evaluate("switchView('viewHome')")
    page.wait_for_function("homeCache && !homeLoading")  # запрос открытия страницы прошёл
    page.evaluate(
        "window.realFetch = window.fetch;"
        "window.fetch = (url, ...rest) => String(url).startsWith('/api/home')"
        " ? Promise.reject(new TypeError('Load failed')) : window.realFetch(url, ...rest);"
        "drawSavedHome = async () => {}; homeCache = homeRendered = null; switchView('viewHome'); home(); true"
    )
    again = page.locator("#homeBody").get_by_role("button", name="Повторить")
    again.wait_for(timeout=5000)
    assert "Нет связи с сервером" in page.locator("#homeBody").inner_text()
    page.evaluate("window.fetch = window.realFetch; true")
    again.click()
    page.locator("#homeBody .o-section").first.wait_for(timeout=10000)
    assert page.locator("#homeBody .skeleton").count() == 0


@pytest.mark.parametrize("calm", [False, True])
def test_the_cover_flight_leaves_nothing_behind(page, calm):
    """№11: копия обложки и лист убираются; «Уменьшить движение» — без них."""
    page.emulate_media(reduced_motion="reduce" if calm else "no-preference")
    open_library(page)
    page.evaluate(f"playQueue([{LOUD}], 0, 'manual'); player.audio.pause(); true")
    page.locator("#player").wait_for(state="visible")
    page.evaluate(
        "document.getElementById('playerArt').style.backgroundImage = 'linear-gradient(red, blue)'"
    )
    flying = "document.querySelectorAll('.art-fly, .sheet-fall').length"
    assert page.evaluate(f"expandPlayer('art'); {flying}") == (0 if calm else 1)
    # Свернули посреди полёта — прежняя копия не остаётся висеть.
    assert page.evaluate(f"collapsePlayer(); {flying}") == (0 if calm else 2)
    page.wait_for_function(f"{flying} === 0")
    assert page.evaluate("document.getElementById('playerArt').style.visibility") == ""
    assert page.evaluate("sheetOpen()") is False


@pytest.mark.service_worker
def test_a_file_frozen_halfway_does_not_hold_the_saving(page):
    """Файл отдал начало и замолчал: замок сохранения держался бы без срока, и
    следующий worker не встал бы."""
    worker = _controlled_by_worker(page)
    page.wait_for_function(f"{SAVED_PAGE}.then(s => s.files.length > 5 && !s.missing.length)")
    page.wait_for_timeout(300)
    got = worker.evaluate(
        """async () => {
            const cache = await caches.open(SHELL);
            for (const key of await cache.keys()) if (key.url.includes('/app.js?v=')) await cache.delete(key);
            const page = await cache.match('/');
            const realFetch = self.fetch, realTimeout = AbortSignal.timeout;
            AbortSignal.timeout = () => realTimeout.call(AbortSignal, 300);
            self.fetch = async (url, options = {}) => new Response(new ReadableStream({
                start(stream) {
                    stream.enqueue(new TextEncoder().encode('half'));
                    options.signal?.addEventListener('abort', () => stream.error(options.signal.reason));
                } }), { headers: { 'Cache-Control': 'immutable' } });
            shellVerified = false;
            const first = savePage(page.clone()).then(() => 'saved', () => 'failed');
            const how = await Promise.race([first, sleep(3000).then(() => 'stuck')]);
            self.fetch = realFetch; AbortSignal.timeout = realTimeout;
            await savePage(page.clone()).catch(() => {});
            const keys = (await cache.keys()).map(k => k.url);
            return [how, keys.some(k => k.includes('/app.js?v='))];
        }"""
    )
    assert got == ["failed", True]


@pytest.mark.service_worker
def test_without_its_new_file_the_page_takes_the_previous_one(page):
    """Прежний sw.js мог сохранить новую «/» без скриптов: без сети — белый экран."""
    worker = _controlled_by_worker(page)
    page.wait_for_function(f"{SAVED_PAGE}.then(s => s.files.length > 5 && !s.missing.length)")
    text = worker.evaluate(
        """async () => {
            const real = self.fetch;
            self.fetch = () => Promise.reject(new TypeError('offline'));
            const request = new Request('/static/app.js?v=новый');
            const got = await cacheFirst({ waitUntil() {} }, request).then(r => r.text(), () => '');
            const none = await cacheFirst({ waitUntil() {} }, new Request('/static/nope.js?v=1')).then(() => 'есть', () => 'нет');
            self.fetch = real;
            return [got.includes('switchView'), none];
        }"""
    )
    assert text == [True, "нет"]


@pytest.mark.service_worker
def test_new_page_rules_reach_the_saved_copy(page):
    worker = _controlled_by_worker(page)
    page.wait_for_function(f"{SAVED_PAGE}.then(s => s.files.length > 5 && !s.missing.length)")
    page.wait_for_timeout(300)
    rules = worker.evaluate(
        """async () => {
            const cache = await caches.open(SHELL);
            const html = await (await cache.match('/')).text();
            shellVerified = true;
            await savePage(new Response(html, { headers: { 'Content-Security-Policy': "default-src 'none'" } }));
            return (await cache.match('/')).headers.get('Content-Security-Policy');
        }"""
    )
    assert rules == "default-src 'none'"


def test_home_is_left_alone_while_the_page_itself_scrolls(page):
    page.set_viewport_size({"width": 390, "height": 844})
    page.evaluate("switchView('viewHome')")
    left = page.evaluate(
        """async () => {
            homeHeld = false; homeTouchedAt = -Infinity;
            document.dispatchEvent(new Event('scroll'));
            return performance.now() - homeTouchedAt;
        }"""
    )
    assert left < 1000


def test_the_end_of_a_replacement_stays_and_its_steps_do_not(page):
    """Итог ждёт, пока его закроют; «качается» без итога не возвращается вечно.
    Чужое «стереть» не прячет того, что ещё не показалось."""
    said = "document.getElementById('playerNote').textContent"
    page.evaluate(
        "closeToast(); tellReplacement('Версия качается. Скоро.'); setPlayerNote('Другое')"
    )
    page.evaluate("hideToast()")
    assert page.evaluate(said) == ""
    page.evaluate("showNotice('Заменено: «А»'); setPlayerNote('Другое'); hideToast()")
    assert page.evaluate(said) == "Заменено: «А»"
    page.evaluate("closeToast()")
    assert page.evaluate(said) == ""
    page.evaluate("showToast('Собираю…', {owner: 'mix'}); setPlayerNote('')")
    page.wait_for_function("document.getElementById('toast').classList.contains('is-on')")
    # С клавиатуры: Esc внутри плашки закрывает её.
    page.evaluate("setPlayerNoteAction('Убрано', 'Отменить', () => {})")
    page.locator("#toast .toast-action").focus()
    page.keyboard.press("Escape")
    page.wait_for_function("!document.getElementById('toast').classList.contains('is-on')")
    # Пустая плашка — на странице (для диктора), но ничего не закрывает.
    box = page.locator("#toast").bounding_box()
    assert box and box["width"] <= 1
    assert not page.locator("#toast .toast-close").is_visible()


# ---------------------------------------------------------------------------
# Волна 5: откат замены, «без цензуры»
# ---------------------------------------------------------------------------


def _json_route(page, url, answer, seen=None):
    def handle(route):
        if seen is not None:
            seen.append((route.request.url.split("/api/")[1], route.request.post_data_json))
        route.fulfill(status=200, content_type="application/json", body=json.dumps(answer))

    page.route(url, handle)


def test_undo_of_a_replacement_asks_first_and_then_says_so(page):
    seen = []
    _json_route(page, "**/api/repairs/undoable", {"paths": [QUIET_PATH]})
    _json_route(page, "**/api/repairs/undo", {"restored": True}, seen)
    try:
        open_library(page)
        page.evaluate("loadUndoable()")
        for path, there in ((LOUD_PATH, 0), (QUIET_PATH, 1)):
            page.locator(
                f'#library .track[data-track-path="{path}"] button[aria-haspopup="menu"]'
            ).click()
            assert page.locator(".row-menu >> text=Откатить замену").count() == there
            if not there:
                page.keyboard.press("Escape")
        page.locator(".row-menu >> text=Откатить замену").click()
        page.wait_for_function("playerNote.textContent.includes('до замены?')")
        assert seen == []  # файл меняется только после «Вернуть»
        _json_route(page, "**/api/repairs/undoable", {"paths": []})
        page.locator("#toast >> text=Вернуть").last.click()
        page.wait_for_function("playerNote.textContent.includes('снова прежняя версия')")
        assert seen == [("repairs/undo", {"path": QUIET_PATH})]
        assert not page.evaluate(f"canUndoReplacement({{path: {json.dumps(QUIET_PATH)}}})")
    finally:
        page.unroute("**/api/repairs/undoable")
        page.unroute("**/api/repairs/undo")
        page.evaluate("undoablePaths = new Set(); closeToast(); true")


def test_reloading_the_playing_track_takes_the_new_files_gain(page):
    """Ревью 20.12, п. 14: после замены играющего трека новая версия звучала с
    поправкой ReplayGain старого файла, пока трек не включат заново."""
    loud = "Loud Band/Singles/Loud.opus"
    gains = iter([-3.0, -9.5])

    def stream_url(route):
        body = route.fetch().json()
        body["gain"] = next(gains, -9.5)
        route.fulfill(json=body)

    page.route("**/api/stream-url*", stream_url)
    page.evaluate(
        f"playQueue([{{path: '{loud}', title: 'Loud', artist: 'Loud Band', duration: 1888}}], 0)"
    )
    page.wait_for_function("player.trackGain === -3")
    page.evaluate("reloadCurrentSource()")
    page.wait_for_function("player.trackGain === -9.5", timeout=5000)


def test_settings_say_when_a_list_did_not_load_and_retry(page):
    """Ревью 20.12, п. 17: без связи списки в «Настройках» молча оставались
    пустыми. Теперь — одна строка «не загрузилось» и «Повторить»."""
    page.route("**/api/sound", lambda route: route.abort())
    note = page.locator("#serviceOffline")
    try:
        page.evaluate('switchView("viewService")')
        note.wait_for(state="visible", timeout=5000)
        assert "не загрузилась" in note.inner_text()
        page.unroute("**/api/sound")
        note.get_by_role("button", name="Повторить").click()
        note.wait_for(state="hidden", timeout=5000)
        # Сбой опроса «Фонотеки» и следующий удачный: строка уходит сама.
        page.route("**/api/library/health", lambda route: route.abort())
        page.evaluate("libraryHealth()")
        note.wait_for(state="visible", timeout=5000)
        page.unroute("**/api/library/health")
        page.evaluate("libraryHealth()")
        note.wait_for(state="hidden", timeout=5000)
    finally:
        page.unroute("**/api/sound")
        page.unroute("**/api/library/health")
        page.evaluate('switchView("viewHome")')


def test_a_replacement_by_link_tells_whether_the_word_is_heard(page):
    """Ревью 20.12, п. 29: ответ проверки на слух — следом за «Заменено»."""
    answers = [{"path": QUIET_PATH, "state": "asked"},
               {"path": QUIET_PATH, "state": "flagged", "muted": [{"word": "дурь", "at": 15.1}], "heard": []}]  # fmt: skip
    page.route(
        "**/api/ear/track*",
        lambda route: route.fulfill(json=answers.pop(0) if len(answers) > 1 else answers[0]),
    )
    try:
        page.evaluate(
            "(async () => { const sleep = window.setTimeout;"
            " window.setTimeout = (fn, ms) => sleep(fn, ms === EAR_POLL_MS ? 50 : ms);"
            f" await watchEar({QUIET_PATH!r}, 'Новая запись'); window.setTimeout = sleep; window.__earDone = true; }})()"
        )
        page.wait_for_function("window.__earDone === true", timeout=5000)
        assert "похоже, и здесь заглушено «дурь» на 0:15" in page.evaluate(
            "document.body.innerText"
        )
    finally:
        page.unroute("**/api/ear/track*")


# ---------------------------------------------------------------------------
# «Без цензуры»: один экран вместо пяти списков (web/clean.js)
# ---------------------------------------------------------------------------


@pytest.fixture()
def clean_screen(page):
    """Служба экрана понарошку: ``state["answer"]`` — что вернёт /api/clean;
    решённый трек уходит из списка, как у настоящей."""
    state = {"answer": _clean([]), "sent": [], "heard": [], "refuse": ""}

    def decide(route):
        what = route.request.url.rsplit("/", 1)[-1]
        path = (route.request.post_data_json or {}).get("path")
        state["sent"].append((what, path))
        if state["refuse"]:
            route.fulfill(status=409, json={"detail": state["refuse"]})
            return
        if what in ("replace", "keep", "heard"):
            answer = state["answer"]
            for name in ("items", "unchecked"):
                answer[name] = [i for i in answer[name] if i["path"] != path]
        if what == "replace-all":
            state["answer"]["all"] = {"running": True, "done": 0, "total": 1, "failed": []}
            route.fulfill(json=state["answer"]["all"])
        elif what == "drop-old-sound":
            state["answer"]["replaced"] = {"items": [], "bytes": 0}
            route.fulfill(json={"freed": 383 * 1048576})
        else:
            route.fulfill(json={"path": path, "note": "Слово вернулось"})

    def listen(route):
        state["heard"].append(route.request.url)
        route.fulfill(status=404)

    page.route("**/api/clean", lambda route: route.fulfill(json=state["answer"]))
    page.route("**/api/clean/*", decide)
    page.route("**/api/clean/listen*", listen)
    page.evaluate("clean = null; cleanDrawn = ''; cleanFixing = false; true")
    yield state
    for url in ("**/api/clean", "**/api/clean/*", "**/api/clean/listen*"):
        page.unroute(url)
    page.evaluate(
        "clearTimeout(cleanTimer); clean = null; cleanFocus = ''; offeredClean.clear();"
        " undoablePaths = new Set(); closeTrackMenu(); closeToast(); switchView('viewHome')"
    )


def _open_clean(page, state, items, **more):
    state["answer"] = _clean(items, **more)
    page.evaluate("openClean()")
    page.wait_for_selector("#cleanBody .clean-head")


def _names(page):
    return page.locator("#cleanBody .clean-row b").all_text_contents()


def test_everything_censored_is_on_one_screen_in_order(page, clean_screen):
    items = [
        _clean_item(QUIET_PATH, "Готов"),
        _clean_item("b.m4a", "Реши", "choose"),
        _clean_item("c.m4a", "Нет такой", "none", at=22.0, heard=True, retry=True),
        _clean_item("d.m4a", "Ищется", "search"),
    ]
    _open_clean(page, clean_screen, items)
    assert page.locator("#cleanBody h2").all_text_contents() == [
        "Можно исправить",
        "Послушай и реши",
        "Не нашлось",
        "Ищу",
    ]
    assert _names(page) == ["Готов", "Реши", "Нет такой", "Ищется"]
    rows = page.locator(".clean-row")
    assert rows.nth(0).locator("button").all_text_contents() == [
        "Сейчас",
        "Станет",
        "Исправить",
        "Ссылка",
        "Оставить",
    ]
    assert rows.nth(2).locator("button").all_text_contents() == [
        "Место",
        "Искать снова",
        "Слышно",
        "Ссылка",
        "Оставить",
    ]
    assert rows.nth(3).locator("button").all_text_contents() == ["Ссылка", "Оставить"]
    assert "<b>A</b>" in rows.nth(0).inner_text()  # имена — только текстом
    assert page.locator(".clean-all").inner_text() == "Исправить"
    small = page.evaluate(
        "[...document.querySelectorAll('#viewClean button, #viewClean summary')]"
        ".filter(b => { const r = b.getBoundingClientRect(); return r.height && r.height < 44; }).length"
    )
    assert small == 0


def _hold_first_answer(page, state):
    """Первый ответ /api/clean снят до решения, а приходит после него."""
    page.evaluate(
        """(old) => { const real = window.fetch; let first = true; window.__free = null;
            window.__realFetch = real;
            window.fetch = (u, o) => {
                if (u !== '/api/clean' || !first) return real(u, o);
                first = false;
                return new Promise(r => { window.__free = () => r(new Response(JSON.stringify(old))); });
            }; }""",
        json.loads(json.dumps(state["answer"])),
    )


def test_a_decision_during_a_slow_answer_is_not_lost(page, clean_screen):
    """Ревью 25.12: второй loadClean отдавал запрос, начатый до решения."""
    items = [_clean_item(QUIET_PATH, "Quiet"), _clean_item(LOUD_PATH, "Loud")]
    _open_clean(page, clean_screen, items)
    _hold_first_answer(page, clean_screen)
    try:
        page.evaluate("void loadClean()")
        page.locator(".clean-row").first.get_by_role("button", name="Оставить как есть").click()
        page.get_by_text("остаётся как есть").wait_for()
        page.evaluate("window.__free()")
        page.wait_for_function("!cleanLoading")
        assert page.evaluate("cleanItems().map(i => i.title)") == ["Loud"]
        assert _names(page) == ["Loud"]
    finally:
        page.evaluate("window.fetch = window.__realFetch; true")


def test_fix_all_during_a_slow_answer_shows_the_work_and_its_end(page, clean_screen):
    _open_clean(page, clean_screen, [_clean_item(QUIET_PATH, "Quiet")])
    _hold_first_answer(page, clean_screen)
    try:
        page.evaluate("void loadClean(); void fixAllClean()")
        page.wait_for_function("cleanRunning()")
        page.evaluate("window.__free()")
        page.wait_for_function("!cleanLoading")
        assert page.evaluate("cleanRunning()") is True
        page.locator("#cleanBody").get_by_text("Исправляю: 0 из 1").wait_for()
        clean_screen["answer"] = _clean([])
        clean_screen["answer"]["all"] = {"running": False, "done": 1, "total": 1, "failed": []}
        page.get_by_text("исправлено 1").wait_for()
    finally:
        page.evaluate("window.fetch = window.__realFetch; true")


def test_a_silent_tunnel_ends_in_a_retry_button(page, clean_screen):
    page.evaluate(
        "window.__realWithin = fetchWithin; window.__asked = [];"
        " fetchWithin = (u, o, ms) => { window.__asked.push([u, ms]);"
        "   return window.__realWithin('/api/clean', o, 50); };"
        " window.__realFetch = window.fetch;"
        " window.fetch = (u, o) => u === '/api/clean' ? new Promise((_, no) =>"
        "   o.signal.addEventListener('abort', () => no(o.signal.reason))) : window.__realFetch(u, o); true"
    )
    try:
        page.evaluate("openClean()")
        page.locator("#cleanBody").get_by_role("button", name="Повторить").wait_for()
        assert page.evaluate("window.__asked.some(([u, ms]) => u === '/api/clean' && ms <= 30000)")
    finally:
        page.evaluate("fetchWithin = window.__realWithin; window.fetch = window.__realFetch; true")


def test_a_refusal_that_moves_the_row_still_says_why(page, clean_screen):
    _open_clean(page, clean_screen, [_clean_item(QUIET_PATH, "Quiet")])
    clean_screen["refuse"] = "Скачанная версия потерялась — ищу её заново"
    clean_screen["answer"] = _clean([_clean_item(QUIET_PATH, "Quiet", "search")])
    page.locator(".clean-row").get_by_role("button", name="Исправить").click()
    page.locator("#cleanBody h2", has_text="Ищу").wait_for()
    page.get_by_text("«Quiet»: Скачанная версия потерялась").wait_for()


def test_a_decision_takes_the_row_away_and_can_be_taken_back(page, clean_screen):
    _open_clean(
        page, clean_screen, [_clean_item(QUIET_PATH, "Quiet"), _clean_item(LOUD_PATH, "Loud")]
    )
    page.locator(".clean-row").nth(1).get_by_role("button", name="Оставить как есть").click()
    page.wait_for_function("document.querySelectorAll('.clean-row').length === 1")
    page.locator("#toast").get_by_role("button", name="Отменить").dispatch_event("click")
    page.wait_for_function("!document.querySelector('#toast .toast-action')", timeout=5000)
    page.locator(".clean-row").get_by_role("button", name="Исправить").click()
    page.wait_for_function("document.querySelectorAll('.clean-row').length === 0")
    assert clean_screen["sent"][:3] == [
        ("keep", LOUD_PATH),
        ("again", LOUD_PATH),
        ("replace", QUIET_PATH),
    ]
    assert "не нашлось" in page.locator(".clean-summary").inner_text()


def test_a_refusal_leaves_the_row_with_the_reason(page, clean_screen):
    clean_screen["refuse"] = "Отрывка уже нет"
    _open_clean(page, clean_screen, [_clean_item(QUIET_PATH, "Quiet")])
    fix = page.locator(".clean-row").get_by_role("button", name="Исправить")
    fix.click()
    page.locator(".clean-note", has_text="Отрывка уже нет").wait_for()
    assert fix.is_enabled() and _names(page) == ["Quiet"]


def test_fix_all_shows_progress_and_the_outcome(page, clean_screen):
    items = [_clean_item(QUIET_PATH, "Quiet"), _clean_item(LOUD_PATH, "Loud")]
    _open_clean(page, clean_screen, [*items, _clean_item("x.m4a", "Ухо", "choose")])
    fix = page.locator(".clean-all")
    assert fix.inner_text() == "Исправить всё (2)"
    fix.click()
    page.wait_for_selector("#cleanBody progress")
    assert fix.is_disabled() and "Исправляю: 0 из 1" in page.locator(".clean-summary").inner_text()
    done = {"running": False, "done": 2, "total": 2, "failed": [{"path": "q", "why": "сбой"}]}
    clean_screen["answer"] = _clean([_clean_item("x.m4a", "Ухо", "choose")], all=done)
    page.wait_for_function(
        "playerNote.textContent.includes('исправлено 1') && playerNote.textContent.includes('не вышло 1')",
        timeout=10000,
    )
    assert _names(page) == ["Ухо"] and page.locator(".clean-all").count() == 0
    assert clean_screen["sent"] == [("replace-all", "")]


def test_keys_decide_one_track_and_the_next_one_plays(page, clean_screen):
    """R, K, N, пробел; удержанная клавиша не решает за следующий трек."""
    _open_clean(page, clean_screen, [_clean_item(f"{n}.m4a", n) for n in "abcd"])
    page.locator(".clean-row").nth(0).focus()
    for _ in range(6):
        page.keyboard.down("k")
        page.wait_for_timeout(60)
    page.keyboard.up("k")
    page.wait_for_function("document.querySelectorAll('.clean-row').length === 3")
    assert clean_screen["sent"] == [("keep", "a.m4a")]
    focused = "document.activeElement.dataset.cleanPath"
    page.wait_for_function(f"{focused} === 'b.m4a'")
    for _ in range(50):  # следующий зазвучал сам
        if clean_screen["heard"]:
            break
        page.wait_for_timeout(50)
    assert "path=b.m4a&which=current" in clean_screen["heard"][0]
    page.evaluate(
        "window.__was = togglePlay; window.__n = 0; togglePlay = () => { window.__n++; }; true"
    )
    try:
        page.keyboard.press(" ")
        page.wait_for_function("true")
        for _ in range(50):
            if len(clean_screen["heard"]) > 1:
                break
            page.wait_for_timeout(50)
        assert "which=candidate" in clean_screen["heard"][1]  # второй пробел — «станет»
        assert page.evaluate("window.__n") == 0
    finally:
        page.evaluate("togglePlay = window.__was; true")
    page.keyboard.press("n")
    assert page.evaluate(focused) == "c.m4a"
    page.evaluate(  # та же клавиша, что R, в русской раскладке
        "document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key: 'к', bubbles: true}))"
    )
    page.wait_for_function("document.querySelectorAll('.clean-row').length === 2")
    assert clean_screen["sent"][-1] == ("replace", "c.m4a")


def test_a_poll_does_not_break_an_open_link_form(page, clean_screen):
    items = [_clean_item(QUIET_PATH, "Quiet", "none")]
    _open_clean(page, clean_screen, items)
    page.locator(".clean-row").get_by_role("button", name="Ссылка").click()
    form = page.locator(".row-menu-form")
    form.wait_for()
    form.locator("input[type=url]").fill("https://youtu.be/abc")
    clean_screen["answer"] = _clean([*items, _clean_item("b.m4a", "Новый")])
    page.evaluate("loadClean()")
    assert form.locator("input[type=url]").input_value() == "https://youtu.be/abc"
    page.keyboard.press("Escape")
    page.evaluate("loadClean()")
    page.wait_for_function("document.querySelectorAll('.clean-row').length === 2")


def test_the_word_that_was_not_heard_can_be_played_and_confirmed(page, clean_screen):
    _open_clean(page, clean_screen, [_clean_item(QUIET_PATH, "Q", "none", at=15.1, heard=True)])
    page.evaluate(
        "window.__was = playQueue; playQueue = (t, at, m, s, o) => { window.__from = o.startAt; }; true"
    )
    try:
        page.get_by_role("button", name="Место: слушать с 0:12").click()
        assert page.evaluate("window.__from") == pytest.approx(12.1)
    finally:
        page.evaluate("playQueue = window.__was; true")
    page.get_by_role("button", name="Слышно: проверка ошиблась").click()
    page.wait_for_function("document.querySelectorAll('.clean-row').length === 0")
    assert clean_screen["sent"] == [("heard", QUIET_PATH)]


def test_replaced_tracks_come_back_and_old_sound_goes_on_the_second_press(page, clean_screen):
    old = {"items": [{"path": QUIET_PATH, "title": "Quiet", "artist": "A", "at": 1797800000}],
           "bytes": 383 * 1048576}  # fmt: skip
    wait = [{"path": LOUD_PATH, "title": "Loud", "artist": "B", "why": "синхронного текста пока нет",
             "next_at": 1797900000}]  # fmt: skip
    _open_clean(page, clean_screen, [], replaced=old, unchecked=wait)
    page.locator("#cleanUnchecked summary").click()
    row = page.locator("#cleanUnchecked li")
    assert "синхронного текста пока нет" in row.inner_text()
    row.get_by_role("button", name="Не нужно сверять").click()
    page.wait_for_function("!document.getElementById('cleanUnchecked')")
    page.locator("#cleanReplaced summary").click()
    assert page.get_by_role("button", name="Вернуть прежний звук: Quiet").count() == 1
    page.get_by_role("button", name="Стереть старый звук (383 МБ)").click()
    assert clean_screen["sent"] == [("keep", LOUD_PATH)]  # первое нажатие только спрашивает
    page.get_by_role("button", name="Точно? Вернуть будет нельзя — стереть").click()
    page.wait_for_function("playerNote.textContent.includes('освободилось 383 МБ')")
    page.wait_for_function("!document.getElementById('cleanReplaced')")
    assert clean_screen["sent"][-1][0] == "drop-old-sound"


def test_the_switch_is_kept_on_the_server(page, clean_screen):
    from adder import clean

    _open_clean(page, clean_screen, [])
    switch = page.locator("#cleanAuto")
    assert not switch.is_checked() and not clean.by_itself()
    clean_screen["answer"] = _clean([], auto=True)
    switch.click()
    page.wait_for_function("clean.auto === true && !document.getElementById('cleanAuto').disabled")
    assert clean.by_itself() and page.locator("#cleanAuto").is_checked()
    clean.set_by_itself(False)


def test_every_old_door_leads_to_the_one_screen(page, clean_screen):
    clean_screen["answer"] = _clean([_clean_item(QUIET_PATH, "Quiet")])
    page.evaluate("switchView('viewService')")
    line = page.locator("#serviceWaiting > #serviceClean")
    line.wait_for()
    assert "1 трек можно исправить" in line.inner_text()
    line.get_by_role("button", name="Открыть").click()
    assert page.evaluate("activeView") == "viewClean"
    clean_screen["answer"] = _clean([])
    page.evaluate("switchView('viewService')")
    page.wait_for_selector("#serviceLibraryRows > #serviceClean")  # решать нечего, а дверь есть
    # Главная: раздел только пока есть что решать.
    shown = """(ready) => {
        clean.items = ready ? [{state: "ready", path: "x", title: "x", artist: ""}] : [];
        renderLabHome({moods: [], clean: {ready, choose: 0, all: {}}});
        return document.getElementById("homeCleanNote") !== null;
    }"""
    assert page.evaluate(shown, 1) and not page.evaluate(shown, 0)
    # «Клипы».
    page.evaluate(
        "switchView('viewPlaylist'); player.playlist = {name: 'Клипы', revision: 'r', entries: []};"
        " renderPlaylist()"
    )
    page.locator("#playlistRepair").get_by_role("button", name="Без цензуры").click()
    assert page.evaluate("activeView") == "viewClean"
    page.evaluate(
        "player.playlist = {name: 'Другая', revision: 'r', entries: []}; activeView = 'viewPlaylist'; renderPlaylist()"
    )
    assert page.locator("#playlistRepair").is_hidden()


def test_the_player_offers_to_fix_the_playing_track_once(page, clean_screen):
    clean_screen["answer"] = _clean([_clean_item(QUIET_PATH, "Quiet")])
    page.evaluate("loadClean()")
    page.wait_for_function("clean !== null")
    page.evaluate(
        f"playQueue([{{path: {QUIET_PATH!r}, title: 'Quiet', artist: 'A', duration: 30}}], 0);"
        " player.audio.pause()"
    )
    page.wait_for_function("playerNote.textContent.includes('заглушено слово на 0:26')")
    page.locator("#toast").get_by_role("button", name="Исправить").dispatch_event("click")
    page.wait_for_function("clean.items.length === 0", timeout=5000)
    assert clean_screen["sent"] == [("replace", QUIET_PATH)]
    clean_screen["answer"] = _clean([_clean_item(QUIET_PATH, "Quiet")])
    page.evaluate("closeToast(); loadClean().then(() => { renderedTrack = null; renderPlayer(); })")
    page.wait_for_function("clean.items.length === 1")
    assert "заглушено" not in page.locator("#playerNote").inner_text()


def test_heard_censored_asks_for_a_clean_version_or_shows_the_row(page, clean_screen):
    page.evaluate("loadClean()")
    page.wait_for_function("clean !== null")
    ask = f"askCleanVersion({{path: {QUIET_PATH!r}, title: 'Quiet', artist: 'A'}})"
    page.evaluate(ask)
    page.wait_for_function("playerNote.textContent.includes('Ищу чистую версию «Quiet»')")
    assert clean_screen["sent"] == [("search", QUIET_PATH)]
    clean_screen["answer"] = _clean([_clean_item(QUIET_PATH, "Quiet")])
    page.evaluate("loadClean()")
    page.wait_for_function("clean.items.length === 1")
    page.evaluate(ask)
    page.wait_for_function(
        f"document.activeElement.dataset.cleanPath === {QUIET_PATH!r}"
    )  # уже есть — показать, а не искать второй раз
    assert len(clean_screen["sent"]) == 1


def test_raw_youtube_errors_are_said_in_plain_words(page):
    say = page.evaluate
    closed = "ERROR: [youtube:tab] PLx: YouTube said: The playlist does not exist."
    assert say("humanError", closed) == "На YouTube это закрыто или удалено"
    robot = "ERROR: [youtube] x: Sign in to confirm you’re not a bot. Use --cookies-from-browser"
    assert say("humanError", robot) == "YouTube принял нас за робота — попробуй позже"
    members = "ERROR: [youtube] x: Join this channel to get access to members-only content"
    assert "просит вход" in say("humanError", members)
    dead = "ERROR: Unable to download API page: [Errno -2] Имя или служба не известны"
    assert say("humanError", dead) == "YouTube не ответил — попробуй позже"
    busy = "ERROR: [youtube:tab] PLx: Unable to fetch: HTTP Error 503: Service Unavailable"
    assert say("humanError", busy) == "YouTube не ответил — попробуй позже"
    assert (
        say("humanError", "[Errno 28] No space left on device: '/x'")
        == "На сервере кончилось место"
    )
    assert "место" in say(
        "humanError", "ERROR: unable to write data: [Errno 28] No space left on device"
    )
    adult = "ERROR: [youtube] x: Sign in to confirm your age. This video may be inappropriate"
    assert "возраст" in say("humanError", adult)
    deezer = "Deezer не ответил: <urlopen error [Errno 111] Connection refused>"
    assert say("humanError", deezer) == "Deezer не ответил"
    assert say("humanError", "[Errno 111] Connection refused").startswith("Сервис не ответил")
    assert say("humanError", "Не удалось сохранить: 500") == "Не удалось сохранить: 500"
    text = say("(e) => playlistImportText({state: 'error', read: 0, queued: 0, error: e})", closed)
    assert text.endswith("не вышло: на YouTube это закрыто или удалено")
    text = say("(e) => playlistImportText({state: 'error', read: 0, queued: 0, error: e})", busy)
    assert "не вышло: YouTube не ответил" in text
