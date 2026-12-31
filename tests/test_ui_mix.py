"""Переход «как диджей» в настоящем браузере (Playwright + Chromium).

Служба — как в tests/test_ui.py, но со своей фонотекой: три трека по 70 с
розового шума (у шума корреляция однозначна, у синуса — нет: плеер находит
место по звуку). Связку сводит не librosa, а простая подмена с теми же краями:
чистый конец A, наложение, чистое начало B. Проверяется плеер: что он встаёт
на A и на B до отсчёта, передаёт трек, а кнопки посреди перехода не ломают
очередь. Как звучит само сведение — tests/test_transition_render.py и слух.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright.sync_api")
np = pytest.importorskip("numpy")

OWN_RUNTIME = True

from adder import (  # noqa: E402
    analysis,
    api_stats,  # noqa: E402
    config,
    covers,
    discography,
    enrich,
    ingest,
    library,
    listenbrainz,
    lyrics,
    outside,
    playlists,
    runtime,
    similar,
    transitions,
)

TOKEN = "ui-mix-token"
SR = 48000
TRACKS = {
    "a": "Alpha/Singles/One.opus",
    "b": "Bravo/Singles/Two.opus",
    "c": "Charlie/Singles/Three.opus",
    # У этого A файл кончается посреди связки (на её 6-й секунде): так бывает
    # и у настоящих треков — дальше звучит только связка.
    "d": "Delta/Singles/Four.opus",
    # Связка в этот трек с провалом посреди наложения (fake_render): плеер
    # должен услышать его и записать в журнал.
    "e": "Echo/Singles/Five.opus",
}
# TAIL — как в render_transition.py. LEAD там 4 с, здесь 7: за это время страница
# должна узнать трек по звуку, а время звуковое, настоящее. На занятой машине 4 с не
# хватало («не успели до начала перехода») — по очереди падали пять разных тестов
# (под нагрузкой 3 прогона из 4, с семью секундами — 0 из 4; 30.12.2026).
LEAD, MIX, TAIL = 7.0, 4.0, 10.0
EARLY_END = LEAD + 2.0  # с от начала связки, когда кончается файл трека "d"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _noise_track(root: Path, rel: str, seed: int):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi",
         "-i", f"anoisesrc=d=70:c=pink:r=48000:a=0.3:seed={seed}",
         "-ac", "2", "-c:a", "libopus", "-b:a", "128k", str(path)],
        check=True,
    )  # fmt: skip
    title = Path(rel).stem
    ingest.write_tags(
        path, enrich.TrackInfo(album=title, artists=[rel.split("/")[0]]), title, None, None
    )


def _decode(path: Path, start: float, length: float) -> np.ndarray:
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-ss", f"{start:.6f}", "-t", f"{length:.6f}",
         "-f", "f32le", "-ac", "2", "-ar", str(SR), "-"],
        capture_output=True, check=True,
    ).stdout  # fmt: skip
    return np.frombuffer(raw, dtype=np.float32).reshape(-1, 2)


def fake_render(job: dict) -> dict:
    """Связка с теми же краями, что у настоящей: чистое A, наложение 4 с, 10 с B."""
    a, b = Path(job["a"]), Path(job["b"])
    duration = float(
        json.loads(
            subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(a)],
                capture_output=True, text=True, check=True,
            ).stdout
        )["format"]["duration"]
    )  # fmt: skip
    a_from = duration - (EARLY_END if a.name == "Four.opus" else LEAD + 10.0)
    tail_a = _decode(a, a_from, LEAD + MIX)
    tail_a = np.pad(tail_a, ((0, max(0, int((LEAD + MIX) * SR) - len(tail_a))), (0, 0)))
    head_b = _decode(b, 0.0, MIX + TAIL)
    n = int(MIX * SR)
    t = np.linspace(0, 1, n, dtype=np.float32)[:, None]
    out_a = tail_a[int(LEAD * SR) : int(LEAD * SR) + n]
    mixed = out_a * np.cos(t * np.pi / 2) + head_b[:n] * np.sin(t * np.pi / 2)
    if b.name == "Five.opus":
        mixed[int(1.0 * SR) : int(3.0 * SR)] *= 0.01  # −40 дБ на две секунды
    bridge = np.concatenate([tail_a[: int(LEAD * SR)], mixed, head_b[n : n + int(TAIL * SR)]])
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "f32le", "-ac", "2", "-ar", str(SR), "-i", "-",
         "-c:a", "flac", "-sample_fmt", "s16", job["out"]],
        input=bridge.astype(np.float32).tobytes(), check=True,
    )  # fmt: skip
    return {
        "version": transitions.RENDER_VERSION,
        "case": "test",
        "sample_rate": SR,
        "a_from": a_from,
        "lead": LEAD,
        "b_from": MIX,
        "b_solo_at": LEAD + MIX,
        "length": len(bridge) / SR,
    }


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    import uvicorn

    from adder import app as app_module

    tmp = tmp_path_factory.mktemp("ui-mix")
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
        "TRANSITIONS_DIR": tmp / "transitions",
    }.items():
        mp.setattr(runtime, name, value)
    mp.setattr(playlists, "HISTORY_DIR", tmp / "history")
    mp.setattr(covers, "COVERS_DIR", tmp / "covers")
    mp.setattr(lyrics, "CACHE_DIR", tmp / "lyrics")
    # Предел «60 событий плеера в минуту» — на весь сервер, а сервер здесь
    # один на модуль: события сотни тестов подряд упирались в 429 (CI плавал).
    mp.setattr(api_stats, "EVENTS_PER_MINUTE", 10**6)
    mp.setattr(lyrics, "start_backfill", lambda: None)
    mp.setattr(lyrics, "_ask", lambda *a, **k: {})
    mp.setattr(lyrics, "_search", lambda *a, **k: {})
    mp.setattr(listenbrainz, "start", lambda: None)
    mp.setattr(outside, "candidates", lambda *a, **k: [])
    mp.setattr(analysis, "analyse_track", lambda path: None)
    mp.setattr(similar, "_ask", lambda *a, **k: None)
    mp.setattr(similar, "_ask_top", lambda *a, **k: None)
    mp.setattr(similar, "_ask_picture", lambda *a, **k: None)
    mp.setattr(discography, "start", lambda queue_one: None)
    mp.setattr(enrich, "lookup", lambda a, t: None)
    mp.setattr(enrich, "musicbrainz_lookup", lambda a, t: None)
    mp.setattr(ingest, "check_dependencies", lambda: {"ffmpeg": "ok", "js_runtime": "ok"})
    mp.setattr(transitions, "_render", fake_render)
    mp.setattr(transitions, "_available", lambda: True)
    transitions.reset()

    for seed, rel in enumerate(TRACKS.values(), start=1):
        _noise_track(root, rel, seed)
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
    transitions.reset()
    mp.undo()
    runtime.shutdown_event.clear()


@pytest.fixture(scope="module")
def browser():
    with playwright.sync_playwright() as p:
        instance = p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        yield instance
        instance.close()


CSP_WATCH = """
window.__csp = [];
document.addEventListener("securitypolicyviolation", (e) =>
    window.__csp.push(e.effectiveDirective + " " + e.blockedURI));
"""


def _open(server, browser, init: str = ""):
    context = browser.new_context(service_workers="block")
    context.add_init_script(f"localStorage.setItem('token', '{TOKEN}');")
    context.add_init_script(CSP_WATCH)
    if init:
        context.add_init_script(init)
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    plays: list[dict] = []
    events: list[dict] = []

    def on_request(request):
        if request.method == "POST" and request.url.endswith("/api/plays"):
            plays.append(json.loads(request.post_data or "{}"))
        if request.method == "POST" and request.url.endswith("/api/player-event"):
            events.append(json.loads(request.post_data or "{}"))

    page.on("request", on_request)
    page.goto(server["url"] + "/")
    wait(page, "typeof switchView === 'function' && typeof mixTick === 'function'")
    return context, page, errors, plays, events


# В CI два ядра на браузер, службу и сам звук: события приходят позже. Предел
# ожидания там втрое больше — проверке это силы не убавляет, а случайные
# падения «не дождались» были здесь (ревью 20.12, п. 34).
PATIENCE = 3 if os.environ.get("CI") else 1


def wait(page, expression, timeout=30.0):
    """Ожидание через evaluate: строгий CSP страницы не даёт Playwright eval."""
    deadline = time.monotonic() + timeout * PATIENCE
    while True:
        value = page.evaluate(expression)
        if value:
            return value
        if time.monotonic() > deadline:
            raise TimeoutError(f"не дождались: {expression}")
        page.wait_for_timeout(20)


def wait_event(page, events, name, timeout=5.0):
    """События запросов Playwright отдаёт Python не сразу — дождаться нужного."""
    deadline = time.monotonic() + timeout * PATIENCE
    while not any(e["event"] == name for e in events):
        if time.monotonic() > deadline:
            raise AssertionError(f"нет события {name}: {events}")
        page.wait_for_timeout(50)


@pytest.fixture()
def opened(server, browser):
    context, page, errors, plays, events = _open(server, browser)
    yield page, plays, events
    violations = page.evaluate("window.__csp || []")
    context.close()
    assert errors == [], f"JavaScript errors on the page: {errors}"
    assert violations == [], f"blocked by the page's CSP: {violations}"


def start_dj(*keys: str, at: int = 0) -> str:
    order = [TRACKS[k] for k in keys or ("a", "b", "c")]
    return """async () => {
        setFade('dj');
        const r = await fetch('/api/library', { headers: headers() });
        const rows = await r.json();
        const tracks = ORDER.map(p => rows.find(t => t.path === p));
        playQueue(tracks, AT);
    }""".replace("ORDER", json.dumps(order)).replace("AT", str(at))


START_DJ = start_dj()


def start_and_reach_the_bridge(page, *keys: str, at: int = 0):
    page.evaluate(start_dj(*keys, at=at))
    wait(page, "!player.audio.paused && player.audio.currentTime > 0.2")
    wait(page, "mix.prep && mix.prep.status === 'ready'")
    plan = page.evaluate("mix.prep.plan")
    # Перемотка к началу связки (секунда до неё) — ждать минуту незачем.
    page.evaluate(f"player.audio.currentTime = {plan['a_from'] - 1.0}")
    return plan


def test_the_next_track_is_handed_over_sample_exact(opened):
    page, plays, events = opened
    plan = start_and_reach_the_bridge(page)
    first = page.evaluate("player.audio")
    assert first is not None

    # Связка заменила A: в этот момент они звучат одно и то же — отсчёт в отсчёт.
    wait(page, "mix.run && mix.run.phase === 'bridge'", timeout=15)
    page.evaluate("handoff.pressedAt = 0")
    lag = page.evaluate(
        """async () => {
            const run = mix.run;
            const tapA = mix.nodes.get(run.a).tap;
            const tapS = new AudioWorkletNode(mix.ctx, 'mix-tap');
            run.src.connect(tapS);
            tapS.connect(mix.silent);
            const [ra, rs] = await Promise.all([record(tapA, 0.4), record(tapS, 0.4)]);
            // Совместить по кадрам часов и найти лучший сдвиг в ±10 мс.
            const shift = rs.frame - ra.frame;
            let best = -Infinity, at = 0;
            for (let lag = -480; lag <= 480; lag++) {
                let dot = 0;
                for (let i = 600; i < ra.data.length - 600; i++) {
                    const j = i - shift + lag;
                    if (j >= 0 && j < rs.data.length) dot += ra.data[i] * rs.data[j];
                }
                if (dot > best) { best = dot; at = lag; }
            }
            return at;
        }"""
    )
    assert lag == 0

    # Трек B стал текущим, стык — меньше половины миллисекунды.
    wait(page, "player.index === 1", timeout=20)
    last = page.evaluate("mix.last")
    assert last["docked"] is True and abs(last["delta"]) <= 0.0005, last
    b_at = page.evaluate("player.audio.currentTime")
    assert plan["b_from"] < b_at < plan["b_from"] + TAIL + 2
    assert page.evaluate("!player.audio.paused && player.queue[player.index].path") == TRACKS["b"]
    # Следующий пошёл сам: это не «нажали играть здесь» (handoff.js), и музыку,
    # которую только что забрал ноутбук, переход обратно не отбирает.
    assert page.evaluate("[handoff.pressedAt, handoff.advancing]") == [0, False]
    # Прежний элемент отпущен, A записан доигравшим, лишнего «дальше» нет.
    assert page.evaluate("deck.filter(el => el !== player.audio)[0].getAttribute('src')") is None
    page.wait_for_timeout(1500)
    assert page.evaluate("player.index") == 1
    a_play = [p for p in plays if p.get("path") == TRACKS["a"]]
    assert len(a_play) == 1 and a_play[0]["skipped"] is False
    wait_event(page, events, "mix")
    assert not any(e["event"] == "mix-fail" for e in events), events
    # Без выхода из тишины: начало B уже прозвучало в связке.
    assert page.evaluate("player.fadeLevel") == 1


def test_the_deck_is_followed_through_a_transition_too(opened):
    """Ревью 25.12: переход «как диджей» менял трек мимо playAt — прослушивание
    уходило с меткой прежнего трека, а с колодой плеер не сверялся вовсе."""
    page, plays, _ = opened
    start_and_reach_the_bridge(page)
    page.evaluate(
        """() => {
            window.__synced = 0;
            window.fetchDeck = async () => { window.__synced += 1; throw new Error('стенд'); };
            const tracks = player.queue.map(t => t.path);
            player.shuffle = 'plain';
            player.deck = { ...newDeck({ kind: 'library' }, true), key: 'library', round: 3, order: tracks,
                sinceSync: DECK_SYNC_EVERY - 1, syncedAt: Date.now() };
            player.queue[1].queued = false;
        }"""
    )
    wait(page, "player.index === 1", timeout=20)
    assert page.evaluate("player.playingDeck") == {"key": "library", "round": 3}
    assert page.evaluate("window.__synced") == 1
    page.evaluate("player.audio.pause(); reportPlay(false); true")
    page.wait_for_timeout(500)
    b_play = [p for p in plays if p.get("path") == TRACKS["b"]]
    assert b_play and b_play[-1]["deck"] == {"key": "library", "round": 3}


WEBKIT_TIMING = """
    // Как WebKitGTK: currentTime опережает звук в графе на секунду, перемотка
    // ложится мимо на несколько миллисекунд.
    const real = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'currentTime');
    Object.defineProperty(HTMLMediaElement.prototype, 'currentTime', {
        get() { const t = real.get.call(this); return t > 0 && !this.paused ? t + 1.0 : t; },
        // На 5 мс, у каждого элемента попеременно вперёд и назад. Не случайно:
        // плеер вычитает прошлый промах из следующей перемотки, и два случайных
        // промаха, совпавшие до 0,5 мс, ставили B без подгонки — тест падал
        // изредка (CI 13.12.2026). Попеременно остаток после перемотки — 10 мс:
        // ни мимо подгонки связкой (до 12 мс), ни «уже встал» (до 0,5 мс).
        set(v) {
            this.__miss = this.__miss === 0.005 ? -0.005 : 0.005;
            real.set.call(this, Math.max(0, v + this.__miss));
        },
        configurable: true,
    });
"""


def test_webkit_timing_is_made_up_for(server, browser):
    """Слушать A по кругу, пока не узнан; B — подогнать связкой, а не перемоткой."""
    context, page, errors, _, events = _open(server, browser, WEBKIT_TIMING)
    try:
        page.evaluate(START_DJ)
        wait(page, "!player.audio.paused && player.audio.currentTime > 1.2")
        wait(page, "mix.prep && mix.prep.status === 'ready'")
        plan = page.evaluate("mix.prep.plan")
        page.evaluate(f"player.audio.currentTime = {plan['a_from'] - 1.0}")
        wait(page, "player.index === 1 && mix.last", timeout=40)
        last = page.evaluate("mix.last")
        assert last["docked"] is True and abs(last["delta"]) <= 0.0005, last
        assert last["lag"] == pytest.approx(1.0, abs=0.06)
        # Первая перемотка легла мимо — значит, стык подгоняли, а не угадали.
        assert abs(last["trace"][0][0]) > 0.5 and len(last["trace"]) >= 2, last
        wait_event(page, events, "mix")
        assert errors == []
    finally:
        context.close()


def test_pause_during_the_bridge_goes_back_to_the_outgoing_track(opened):
    page, _, _ = opened
    start_and_reach_the_bridge(page)
    wait(page, "mix.run && mix.run.phase === 'bridge'", timeout=15)
    page.evaluate("togglePlay()")
    assert page.evaluate("mix.run === null && player.index === 0 && player.audio.paused")
    # И кнопка, и система знают, что это пауза.
    assert (
        page.evaluate("document.getElementById('playerToggle').getAttribute('aria-label')")
        == "Играть"
    )
    assert page.evaluate("navigator.mediaSession.playbackState") == "paused"
    # A снова со своей громкостью — не остался приглушённым.
    level = page.evaluate("mix.nodes.get(player.audio).gain.gain.value")
    assert level > 0.5
    # И дальше обычный конец: связку для этой пары плеер больше не пробует.
    assert page.evaluate("mix.prep.status") == "done"


def test_next_during_the_bridge_starts_the_next_track_from_the_top(opened):
    page, _, _ = opened
    start_and_reach_the_bridge(page)
    wait(page, "mix.run && mix.run.phase === 'bridge'", timeout=15)
    page.evaluate("nextTrack()")
    # Пока B грузится, ещё звучит A: index уже новый, а время — прежнее.
    wait(page, "player.index === 1 && !player.switching && !player.audio.paused")
    assert page.evaluate("mix.run") is None
    assert page.evaluate("player.audio.currentTime") < 3


def test_the_chosen_transition_is_marked_and_remembered(opened):
    page, _, _ = opened
    page.evaluate("setFade('dj')")
    assert (
        page.evaluate(
            "document.querySelector('#playerFadeMenu [data-fade=dj]').getAttribute('aria-checked')"
        )
        == "true"
    )
    assert page.evaluate("localStorage.getItem('playerFade')") == "dj"
    assert page.evaluate("player.fadeSeconds") == 3  # где не выйдет — затухание
    page.evaluate("setFade(6)")
    assert page.evaluate("player.djMode") is False


def test_where_the_page_cannot_set_volume_no_audio_graph_is_made(server, browser):
    """iPhone: громкость только кнопками, Web Audio обрывает фон — графа нет вовсе."""
    ios = """
        Object.defineProperty(HTMLMediaElement.prototype, 'volume',
            { get() { return 1; }, set(v) {}, configurable: true });
        window.__contexts = 0;
        const Real = window.AudioContext;
        window.AudioContext = function (...args) { window.__contexts += 1; return new Real(...args); };
        localStorage.setItem('playerFade', 'dj');
    """
    context, page, errors, _, _ = _open(server, browser, ios)
    try:
        assert page.evaluate("player.volumeAdjustable") is False
        page.evaluate(START_DJ)
        wait(page, "!player.audio.paused && player.audio.currentTime > 0.5")
        page.wait_for_timeout(1500)
        assert page.evaluate("window.__contexts") == 0
        assert page.evaluate("mix.ctx") is None
        assert errors == []
    finally:
        context.close()


def reach_the_end_of_a(page):
    """Трек "d": его файл кончается посреди связки — дальше звучит только она."""
    start_and_reach_the_bridge(page, "d", "b", "c")
    wait(page, "mix.run && mix.run.phase === 'bridge' && player.audio.ended", timeout=20)
    assert page.evaluate("audioPaused()") is False  # музыка-то играет
    # И кнопка с системой это знают: «пауза» приходит раньше «конца», рисуют по ней.
    label = "document.getElementById('playerToggle').getAttribute('aria-label')"
    assert page.evaluate(label) == "Пауза"
    assert page.evaluate("navigator.mediaSession.playbackState") == "playing"


def test_pause_after_the_outgoing_track_ended_stops_the_music(opened):
    """«Пауза», когда A уже доиграл и звучит одна связка: встать на B и молчать.
    (Раньше этот путь проверял таймер сна; таймер убран 15.11.2026.)"""
    page, _, _ = opened
    reach_the_end_of_a(page)
    page.evaluate("togglePlay()")
    page.wait_for_timeout(800)
    assert page.evaluate("mix.run") is None
    assert page.evaluate("audioPaused()") is True
    assert page.evaluate("deck.every(el => el.paused)") is True


def test_the_transition_button_is_absent_where_volume_is_fixed(server, browser):
    """iPhone: громкость страницы не слушается — переходов нет, кнопки тоже."""
    ios = """
        Object.defineProperty(HTMLMediaElement.prototype, 'volume',
            { get() { return 1; }, set(v) {}, configurable: true });
    """
    context, page, errors, _, _ = _open(server, browser, ios)
    try:
        assert page.evaluate("player.volumeAdjustable") is False
        assert page.locator("#playerFadeWrap").is_hidden()
        assert errors == []
    finally:
        context.close()


def test_a_seek_after_the_outgoing_track_ended_plays_it_from_there(opened):
    page, _, _ = opened
    reach_the_end_of_a(page)
    page.evaluate("player.audio.currentTime = 30")
    page.wait_for_timeout(1000)
    assert page.evaluate("mix.run") is None
    assert page.evaluate("player.index") == 0
    assert page.evaluate("!player.audio.paused") is True
    assert 30 < page.evaluate("player.audio.currentTime") < 33


HANG_B = """
    // Поток трека B «завис»: play() не кончается ничем.
    const realPlay = HTMLMediaElement.prototype.play;
    HTMLMediaElement.prototype.play = function () {
        if (window.__hangB && typeof player !== 'undefined' && this !== player.audio) {
            return new Promise(() => {});
        }
        return realPlay.call(this);
    };
"""


def test_a_stuck_incoming_track_does_not_leave_silence(server, browser):
    context, page, errors, _, events = _open(server, browser, HANG_B)
    try:
        start_and_reach_the_bridge(page, "d", "b", "c")
        page.evaluate("window.__hangB = true")
        wait(page, "mix.run && mix.run.phase === 'bridge'", timeout=15)
        # Связка (16 с) кончилась — плеер сам уходит на B обычным путём.
        wait(page, "mix.run === null && player.index === 1 && !player.audio.paused", timeout=30)
        wait_event(page, events, "mix-fail")
        assert any(e["event"] == "mix-fail" and "завис" in e.get("detail", "") for e in events), (
            events
        )
        assert errors == []
    finally:
        context.close()


def test_the_queue_shifting_under_the_transition_does_not_cancel_it(opened):
    page, _, _ = opened
    # Очередь C, A, B, играет A; перед самым переходом C уходит из очереди
    # (так её сдвигает, например, возврат из умного перемешивания).
    start_and_reach_the_bridge(page, "c", "a", "b", at=1)
    page.evaluate(
        """() => {
            player.queue.splice(0, 1);
            player.index -= 1;
            player.order = player.order.filter(i => i !== 0).map(i => i - 1);
            player.orderAt = player.order.indexOf(player.index);
        }"""
    )
    wait(page, "player.index === 1 && mix.last", timeout=30)
    assert page.evaluate("mix.last.docked") is True
    assert page.evaluate("player.queue[player.index].path") == TRACKS["b"]


def test_mute_does_not_deafen_the_transition(opened):
    page, _, _ = opened
    page.evaluate("setFade('dj')")
    page.evaluate("toggleMute()")
    start_and_reach_the_bridge(page)
    wait(page, "player.index === 1 && mix.last", timeout=30)
    assert page.evaluate("mix.last.docked") is True
    gain = "mix.nodes.get(player.audio).gain.gain.value"
    assert page.evaluate(gain) == 0  # без звука — и B без звука
    page.evaluate("toggleMute()")
    page.wait_for_timeout(100)
    assert page.evaluate(gain) > 0.5


def test_a_quiet_passage_is_found_next_to_a_louder_repeat(opened):
    """Сходство считается по форме, а не по громкости: тихое место не
    подменяется громким повтором той же музыки."""
    page, _, _ = opened
    at = page.evaluate(
        """() => {
            let seed = 7;
            const noise = () => { seed = (seed * 16807) % 2147483647; return seed / 2147483647 - 0.5; };
            const n = 48000;
            const quiet = new Float32Array(n).map(() => noise() * 0.02);
            const ref = new Float32Array(2 * n);
            ref.set(quiet);
            for (let i = 0; i < n; i++) ref[n + i] = quiet[i] * 10 + noise() * 0.2;
            return locate(quiet.subarray(10000, 34000), ref);
        }"""
    )
    assert at["at"] == 10000 and at["score"] > 0.99, at


IPHONE_SEEK = """
    // Как айфон (журнал 22.11.2026): перемотка ложится мимо на 20–60 мс.
    // Знак — по очереди: со случайным знаком вторая перемотка в четверти
    // прогонов почти гасила промах первой (ошибка = разность промахов), и
    // подгонка скоростью не требовалась — тест падал и на старом коде (2 из 8).
    const real = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'currentTime');
    const seeks = new WeakMap();
    Object.defineProperty(HTMLMediaElement.prototype, 'currentTime', {
        get() { return real.get.call(this); },
        set(v) {
            const n = seeks.get(this) || 0;
            seeks.set(this, n + 1);
            const off = (0.02 + Math.random() * 0.04) * (n % 2 ? -1 : 1);
            real.set.call(this, Math.max(0, v + off));
        },
        configurable: true,
    });
"""


def test_seeks_that_keep_missing_are_made_up_by_holding_b_back(server, browser):
    """Стык на айфоне не вставал (46 мс): каждая новая перемотка B ложилась
    снова мимо. Теперь B ставится чуть вперёд и придерживается узлом задержки —
    точно, сколько бы перемотка ни промахнулась."""
    context, page, errors, _, events = _open(server, browser, IPHONE_SEEK)
    try:
        start_and_reach_the_bridge(page)
        wait(page, "player.index === 1 && mix.last", timeout=40)
        last = page.evaluate("mix.last")
        assert last["docked"] is True and abs(last["delta"]) <= 0.0005, str(last)
        # Отстал больше 12 мс или лёг вперёд — только придержкой.
        assert last["behind"] > 0 or -12 <= last["trace"][0][0] <= 0, str(last)
        assert page.evaluate("player.audio.playbackRate") == 1
        wait_event(page, events, "mix")
        assert errors == []
    finally:
        context.close()


IPHONE_PIPE = """
    // Айфон 17.12.2026 (iOS 27): после перемотки в граф ещё 0,65–0,8 с идёт
    // прежний звук, новый приходит с этим опозданием — каждый раз чуть другим.
    // Новая перемотка сбрасывает ждущую. Смена скорости сбивает звук, поэтому
    // любая скорость, кроме 1, здесь — ошибка.
    const real = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'currentTime');
    const LATE = [0.72, 0.80, 0.65, 0.78, 0.68, 0.75];
    window.__seeks = 0;
    window.__rates = [];
    const waiting = new WeakMap();
    Object.defineProperty(HTMLMediaElement.prototype, 'currentTime', {
        get() { return real.get.call(this); },
        set(v) {
            clearTimeout(waiting.get(this));
            if (this.paused || this.readyState < 3) { real.set.call(this, v); return; }
            const late = LATE[window.__seeks++ % LATE.length];
            waiting.set(this, setTimeout(() => real.set.call(this, v), late * 1000));
        },
        configurable: true,
    });
    const rate = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'playbackRate');
    Object.defineProperty(HTMLMediaElement.prototype, 'playbackRate', {
        get() { return rate.get.call(this); },
        set(v) { if (v !== 1) window.__rates.push(v); rate.set.call(this, v); },
        configurable: true,
    });
"""


def test_sound_that_arrives_late_after_a_seek_still_docks(server, browser):
    """Журнал 17.12.2026: на айфоне встал один стык из шести, остальные мимо на
    0,08–1,5 с. Плеер мерил звук, который играл ещё до перемотки, «исправлял»
    его и мотал снова — до конца связки."""
    context, page, errors, _, events = _open(server, browser, IPHONE_PIPE)
    try:
        start_and_reach_the_bridge(page)
        wait(page, "player.index === 1 && mix.last", timeout=40)
        first = page.evaluate("mix.last")
        assert first["docked"] is True and abs(first["delta"]) <= 0.0005, str(first)
        assert first["seeks"] <= 2, str(first)
        assert 0.6 <= first["late"] <= 0.9, str(first)

        # Опоздание теперь известно: второй стык встаёт без поправок перемоткой.
        wait(page, "mix.prep && mix.prep.status === 'ready' && mix.prep.to.startsWith('Charlie')")
        plan = page.evaluate("mix.prep.plan")
        page.evaluate(f"player.audio.currentTime = {plan['a_from'] - 1.0}")
        wait(page, "player.index === 2", timeout=40)
        second = page.evaluate("mix.last")
        assert second["docked"] is True and abs(second["delta"]) <= 0.0005, str(second)
        assert second["seeks"] == 0 and second["behind"] > 0, str(second)
        assert page.evaluate("window.__rates") == []
        wait_event(page, events, "mix")
        assert not any(e["event"] == "mix-fail" for e in events), events
        assert errors == []

        # Пауза придержку не трогает (звук, что ещё в узле, не пропадает), слова
        # идут по звуку, а не по currentTime; перемотка — снимает.
        held = page.evaluate("mix.nodes.get(player.audio).behind")
        assert held > 0
        page.evaluate("player.audio.pause()")
        page.wait_for_timeout(300)
        assert page.evaluate("mix.nodes.get(player.audio).behind") == held
        gap = page.evaluate("player.audio.currentTime - mixHeardTime(player.audio)")
        assert gap == pytest.approx(held, abs=1e-6)
        page.evaluate("player.audio.play()")
        page.evaluate("player.audio.currentTime = 30")
        wait(page, "mix.nodes.get(player.audio).behind === 0", timeout=5)
        wait(page, "mix.nodes.get(player.audio).delay.delayTime.value === 0", timeout=5)
    finally:
        context.close()


IPHONE_SEEK_BEHIND = """
    // Журнал 23–24.11.2026: 6 стыков из 133 не встали, B мимо на 0,29–0,38 с.
    // Промах у перемотки не постоянный: первая ложится точно, следующие — на
    // 0,3 с дальше. После второй перемотки B впереди на 0,3 с, и догонять это
    // скоростью 4 % — 7,5 с: столько у связки нет, переход сдавался.
    const real = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'currentTime');
    const seeks = new WeakMap();
    Object.defineProperty(HTMLMediaElement.prototype, 'currentTime', {
        get() { return real.get.call(this); },
        set(v) {
            const n = seeks.get(this) || 0;
            if (v > 0) seeks.set(this, n + 1);
            real.set.call(this, v > 0 && n > 0 ? v + 0.3 : v);
        },
        configurable: true,
    });
"""


def test_a_seek_that_lands_a_third_of_a_second_behind_still_docks(server, browser):
    """Подгонка скоростью 4 % на 0,3 с — 7,5 с, столько у связки не было, и
    переход сдавался на второй секунде B («mix-fail … стык −300 мс»). Теперь
    B, который впереди, придерживает узел задержки — сразу и точно."""
    context, page, errors, _, events = _open(server, browser, IPHONE_SEEK_BEHIND)
    try:
        start_and_reach_the_bridge(page)
        wait(page, "player.index === 1 && mix.last", timeout=40)
        last = page.evaluate("mix.last")
        assert last["docked"] is True and abs(last["delta"]) <= 0.0005, str(last)
        assert page.evaluate("player.audio.playbackRate") == 1
        wait_event(page, events, "mix")
        assert not any(e["event"] == "mix-fail" for e in events), events
        assert errors == []
    finally:
        context.close()


# Через сколько секунд после перемотки B плеер впервые узнал звук: {номер: с}.
# 1 — перемотка A в самом тесте, 2 — первая постановка B, 3 — первая поправка.
HEARD_AFTER_A_SEEK = """() => {
    const hold = mixHoldBack;
    const find = locate;
    let seek = 0;
    let at = 0;
    window.__heard = {};
    mixHoldBack = (el, by) => { if (by === 0) { seek += 1; at = mix.ctx.currentTime; } return hold(el, by); };
    locate = (...args) => {
        const found = find(...args);
        if (found.score >= MIX_MATCH) window.__heard[seek] ??= mix.ctx.currentTime - at;
        return found;
    };
}"""


def test_the_sound_from_before_a_seek_is_not_taken_for_the_new_one(server, browser):
    """Вторая перемотка доходит вдвое дольше первой: в замер попадает звук,
    который играл до неё, — с тем же промахом. Это не новый промах: ждать, а не
    мотать снова."""
    late = "const LATE = [0.65, 1.6, 0.65, 1.6];"
    init = IPHONE_PIPE.replace("const LATE = [0.72, 0.80, 0.65, 0.78, 0.68, 0.75];", late)
    assert late in init
    # Две первые перемотки в счёте — свои: к связке (A) и первая у B.
    init = init.replace("window.__seeks = 0;", "window.__seeks = 3;")
    for _ in range(3):
        context, page, errors, _, _ = _open(server, browser, init)
        try:
            page.evaluate(HEARD_AFTER_A_SEEK)
            start_and_reach_the_bridge(page)
            wait(page, "player.index === 1 && mix.last", timeout=40)
            last = page.evaluate("mix.last")
            assert last["docked"] is True and abs(last["delta"]) <= 0.0005, str(last)
            assert errors == []
            # Компьютер замер, и замер пришёл позже MIX_STALE — плеер вправе мотать снова.
            overdue = page.evaluate("window.__heard[3] - MIX_STALE") + last["trace"][0][0] / 1000
            if overdue > -0.05:
                continue
            assert last["seeks"] <= 2 and last["stale"] >= 1, str(last)
            return
        finally:
            context.close()
    pytest.fail(
        f"замер трижды опоздал на {overdue:.2f} с сверх MIX_STALE: перегружен компьютер"
        f" или плеер стал ждать дольше; {last}"
    )


# ---------------- Ровная громкость (18.12.2026) ----------------

QUIET_LIFT = """() => {
    // У шума из теста поправки нет — дать: поднимать можно только в её пределах.
    const real = streamUrlFor;
    streamUrlFor = async (...a) => ({ ...(await real(...a)), gain: -9 });
    levels.at = Date.now();
    levels.curves = CURVES;
}"""


def _lift(page, curves):
    page.evaluate(
        QUIET_LIFT.replace("CURVES", json.dumps({TRACKS[k]: v for k, v in curves.items()}))
    )


def _power(page, seconds=1.0):
    """Средний уровень на выходе за последние секунды, дБ."""
    return page.evaluate(
        """(s) => {
            const c = meter.chunks[meter.chunks.length - 1];
            const end = (c.frame + c.win * c.p.length) / mix.ctx.sampleRate;
            const w = meterWindows(end - s, end);
            return 10 * Math.log10(w.p.reduce((x, y) => x + y, 0) / w.p.length);
        }""",
        seconds,
    )


def test_a_quiet_place_is_lifted_and_the_switch_turns_it_off(opened):
    page, _, _ = opened
    _lift(page, {"a": "c" * 70})
    page.evaluate(START_DJ)
    wait(page, "player.audio.currentTime > 5 && meter.chunks.length > 8")
    assert page.evaluate("player.boost") == 6
    lifted = _power(page)
    page.evaluate("setQuietLift(false)")
    page.wait_for_timeout(1900)
    plain = _power(page)
    assert lifted - plain == pytest.approx(6, abs=0.6)
    page.evaluate("setQuietLift(true)")
    page.wait_for_timeout(1900)
    assert _power(page) - plain == pytest.approx(6, abs=0.6)


def test_the_lift_goes_through_the_transition_without_a_step(opened):
    """A поднят на 6 дБ, B — нет: связка ведёт громкость от одного к другому, и
    ни на одной из двух замен скачка нет."""
    page, _, events = opened
    _lift(page, {"a": "c" * 70, "b": "c" * 10})
    page.evaluate(START_DJ)
    wait(page, "mix.prep && mix.prep.status === 'ready'")
    # Служба сводит связку уже с поправкой треков, подмена в стенде — без неё.
    page.evaluate(
        """() => { for (let c = 0; c < mix.prep.buffer.numberOfChannels; c++) {
            const data = mix.prep.buffer.getChannelData(c);
            for (let i = 0; i < data.length; i++) data[i] *= Math.pow(10, -9 / 20);
        } mix.prep.peaks = peaksOf(mix.prep.buffer); }"""
    )
    page.evaluate("player.audio.currentTime = mix.prep.plan.a_from - 1.0")
    wait(page, "mix.run && mix.run.phase === 'bridge'", timeout=15)
    swap = page.evaluate("mix.run.swapA")
    wait(page, f"mix.ctx.currentTime > {swap} + 1.2")
    around = page.evaluate(
        """([a, b, c, d]) => [[a, b], [c, d]].map(([x, y]) => {
            const w = meterWindows(x, y);
            return 10 * Math.log10(w.p.reduce((s, v) => s + v, 0) / w.p.length);
        })""",
        [swap - 0.14, swap, swap + 0.03, swap + 0.5],
    )
    # Скачок без ведения громкости — 9 дБ; окна по 0,14 и 0,47 с сами
    # расходятся до 1,2 дБ (CI 21.12), поэтому допуск 2.
    assert around[0] == pytest.approx(around[1], abs=2.0)
    wait(page, "player.index === 1", timeout=20)
    wait(page, "mix.history.length && mix.history[0].heard", timeout=15)
    heard = page.evaluate("mix.history[0].heard")
    assert abs(heard["step"]) < 1.0 and "swap-step" not in heard["flags"], heard


def test_the_song_getting_louder_by_itself_is_not_a_step(opened):
    """Половина переходов помечалась «скачком», когда на замене просто
    менялась громкость самой песни (18–23.12, 25.12 по журналу)."""
    page, _, _ = opened
    page.evaluate(START_DJ)
    wait(page, "!player.audio.paused && !!meter.node && !!mix.ctx")
    steps = page.evaluate(
        """() => {
            const real = { ctx: mix.ctx, windows: meterWindows };
            const db = (v) => Math.pow(10, v / 20);
            const heard = (played, own) => {  // дБ после замены: в ушах и в связке
                const ref = new Float32Array(20 * 8000);
                for (let i = 0; i < ref.length; i++) {
                    ref[i] = 0.1 * Math.sin(i * 0.7) * (i / 8000 > 10 ? db(own) : 1);
                }
                const w = { t: [], p: [], h: [], pk: [] };
                for (let t = 1; t < 16; t += 0.005) {
                    w.t.push(t); w.p.push(0.005 * (t > 10 ? db(played) ** 2 : 1)); w.h.push(1e-6); w.pk.push(0.1);
                }
                meterWindows = () => w;
                const rec = { startAt: 5, soloAt: 9, swapA: 5, swapB: 10, swapLength: 0.03, zero: 0, ref,
                    generation: player.generation, touched: false, muted: false, volume: player.userVolume,
                    case: "cut", key: "k", docked: true, delta: null, predicted: null, from: "a", to: "b" };
                mix.ctx = { currentTime: 100, sampleRate: 8000 };
                try { mixHeard(rec); } finally { mix.ctx = real.ctx; meterWindows = real.windows; }
                return [rec.heard.step, rec.heard.flags.includes("swap-step")];
            };
            return [heard(6, 6), heard(6, 0), heard(0, 6)];
        }"""
    )
    assert steps == [[0, False], [6, True], [-6, True]]


def test_the_end_of_a_held_back_track_is_not_cut(opened):
    """У трека после перехода звук придержан. Следующий стык обычный: конец
    музыки ещё в узле, и новый источник его не выбрасывает."""
    page, _, _ = opened
    page.evaluate(START_DJ)
    wait(page, "player.audio.currentTime > 0.2 && mix.nodes.get(player.audio)")
    page.evaluate("player.audio.currentTime = player.audio.duration - 2")
    page.wait_for_timeout(700)
    page.evaluate("() => { mix.prep = null; mixTick = () => {}; mixHoldBack(player.audio, 0.4); }")
    wait(page, "player.index === 1 && player.audio.currentTime > 0.3", timeout=15)
    assert page.evaluate("mix.nodes.get(player.audio).behind") == pytest.approx(0.4)
    # Перемотал человек, когда хвост уже дозвучал, — время снова совпадает со звуком.
    wait(page, "mix.ctx.currentTime > mix.nodes.get(player.audio).tail")
    page.evaluate("player.audio.currentTime = 5")
    wait(page, "mix.nodes.get(player.audio).behind === 0", timeout=5)


def test_the_bridge_starts_on_time_on_a_slow_machine(opened):
    """Счёт огибающей занял 300 мс — связка всё равно идёт в такт с A. Раньше он
    стоял между выбором срока и пуском, и связка на сервере отставала на 189 мс."""
    page, _, _ = opened
    page.evaluate(
        """() => { const real = bridgeEnvelope; bridgeEnvelope = (prep) => {
            const t = performance.now(); while (performance.now() - t < 300) {}
            return real(prep);
        }; }"""
    )
    start_and_reach_the_bridge(page)
    wait(page, "mix.run && mix.run.phase === 'bridge' && !mix.run.bridgeHeld", timeout=15)
    late = page.evaluate(
        """async () => {
            const run = mix.run;
            const tap = new AudioWorkletNode(mix.ctx, "mix-tap");
            run.bridgeGain.connect(tap);
            tap.connect(mix.silent);
            const rec = await record(tap, 0.5);
            const found = locate(rec.data, run.prep.ref);
            return [found.score, rec.frame - found.at - run.zero * mix.ctx.sampleRate];
        }"""
    )
    assert late[0] > 0.9 and abs(late[1]) < 48, late  # меньше 1 мс


def test_a_bridge_that_missed_its_moment_is_not_played(opened):
    """Срок пуска прошёл — перехода нет: A доигрывает, дальше обычный стык."""
    page, _, events = opened
    page.evaluate(
        """() => { const real = AudioBufferSourceNode.prototype.start;
        AudioBufferSourceNode.prototype.start = function (...a) {
            const t = performance.now(); while (performance.now() - t < 200) {}
            return real.apply(this, a);
        }; }"""
    )
    start_and_reach_the_bridge(page)
    wait_event(page, events, "mix-fail")
    assert any("опоздали" in e.get("detail", "") for e in events), events
    assert page.evaluate("player.index === 0 && !player.audio.paused")
    assert page.evaluate("mix.nodes.get(player.audio).gain.gain.value") > 0.1


def test_the_level_a_track_played_at_is_written_down(opened):
    page, _, _ = opened
    _lift(page, {"a": "c" * 70})
    page.evaluate(
        """() => { window.__levels = []; const real = journal;
            journal = (what, ...rest) => { if (what === 'sound:level') __levels.push(rest); real(what, ...rest); }; }"""
    )
    page.evaluate(START_DJ)
    wait(page, "meter.level && meter.level.n > 4400", timeout=45)
    page.evaluate("nextTrack()")
    wait(page, "window.__levels.length === 1")
    detail, path = page.evaluate("window.__levels[0]")
    assert path == TRACKS["a"]
    assert detail["gain"] == -9 and detail["boost"] == 6 and detail["s"] >= 20
    assert detail["offline"] is False and -40 < detail["db"] < -5


# ---------------- Айфон в кармане (журнал 12.12.2026) ----------------


def test_sound_cut_off_by_the_system_waits_where_it_stopped(opened):
    """Экран погас посреди трека, iOS прервала Web Audio («interrupted»), а
    resume() в фоне не вышел: элемент, подключённый к графу, доиграл «Maestro»
    до конца в тишину. Теперь трек встаёт там, где пропал звук, и идёт дальше
    сам, когда звук вернулся."""
    page, _, events = opened
    page.evaluate(START_DJ)
    wait(
        page,
        "!player.audio.paused && player.audio.currentTime > 0.5 && mix.nodes.has(player.audio)",
    )
    page.evaluate(
        """() => {
            window.__realResume = mix.ctx.resume.bind(mix.ctx);
            mix.ctx.resume = () => Promise.resolve();  // как iOS в фоне: не поднимается
            window.__cutAt = player.audio.currentTime;
            mix.ctx.suspend();
        }"""
    )
    wait(page, "player.audio.paused", timeout=6)
    cut = page.evaluate("window.__cutAt")
    assert abs(page.evaluate("player.audio.currentTime") - cut) < 0.6
    assert page.evaluate("player.index") == 0
    wait_event(page, events, "pause")
    assert any("прерван" in e.get("detail", "") for e in events if e["event"] == "pause"), events
    # Звук вернулся (кончился звонок, разблокировали) — дальше с того же места.
    page.evaluate("mix.ctx.resume = window.__realResume; mix.ctx.resume()")
    wait(page, "!player.audio.paused && mix.ctx.state === 'running'", timeout=6)
    assert page.evaluate("player.index") == 0
    assert page.evaluate("player.audio.currentTime") < cut + 3


def test_play_into_a_context_that_does_not_wake_stops_instead_of_going_silent(opened):
    """Звук прервали на паузе, «играть» нажали на экране блокировки, а resume()
    не вышел: сигнала statechange нет, и трек шёл в тишину до конца."""
    page, _, events = opened
    page.evaluate(START_DJ)
    wait(
        page,
        "!player.audio.paused && player.audio.currentTime > 0.5 && mix.nodes.has(player.audio)",
    )
    page.evaluate(
        """async () => {
            player.audio.pause();
            window.__realResume = mix.ctx.resume.bind(mix.ctx);
            await mix.ctx.suspend();
            mix.ctx.resume = () => Promise.resolve();
            window.__from = player.audio.currentTime;
            await player.audio.play();
        }"""
    )
    wait(page, "player.audio.paused", timeout=6)
    assert page.evaluate("player.audio.currentTime - window.__from") < 0.3
    # Касание страницы сторожа не снимает, а перемотка сдвигает точку.
    page.evaluate(
        """async () => {
            await player.audio.play();
            document.dispatchEvent(new PointerEvent('pointerdown'));
            player.audio.currentTime = 7;
        }"""
    )
    wait(page, "player.audio.paused", timeout=6)
    assert abs(page.evaluate("player.audio.currentTime") - 7) < 0.2
    assert page.evaluate("mix.cut") is None  # само уже не включится
    page.evaluate("player.audio.play()")
    page.evaluate("mix.ctx.resume = window.__realResume; mix.ctx.resume()")
    wait(page, "!player.audio.paused && mix.ctx.state === 'running'", timeout=6)


def test_a_short_cut_off_that_comes_back_does_not_pause(opened):
    page, _, _ = opened
    page.evaluate(START_DJ)
    wait(
        page,
        "!player.audio.paused && player.audio.currentTime > 0.5 && mix.nodes.has(player.audio)",
    )
    page.evaluate("mix.ctx.suspend()")  # resume() настоящий — контекст сразу встаёт
    page.wait_for_timeout(2500)
    assert page.evaluate("!player.audio.paused && mix.ctx.state === 'running'")


def test_a_user_pause_during_the_cut_off_is_not_undone(opened):
    page, _, _ = opened
    page.evaluate(START_DJ)
    wait(
        page,
        "!player.audio.paused && player.audio.currentTime > 0.5 && mix.nodes.has(player.audio)",
    )
    page.evaluate(
        """() => {
            window.__realResume = mix.ctx.resume.bind(mix.ctx);
            mix.ctx.resume = () => Promise.resolve();
            mix.ctx.suspend();
        }"""
    )
    wait(page, "player.audio.paused", timeout=6)
    # Человек сам включил и снова выключил, пока звук ещё не вернулся, — его
    # пауза главнее: вернувшийся звук трек не включает.
    page.evaluate("togglePlay()")
    wait(page, "!player.audio.paused")
    page.evaluate("togglePlay()")
    page.evaluate("mix.ctx.resume = window.__realResume; mix.ctx.resume()")
    wait(page, "mix.ctx.state === 'running'")
    page.wait_for_timeout(1000)
    assert page.evaluate("player.audio.paused")


def _start_and_cut(page):
    page.evaluate(START_DJ)
    wait(
        page,
        "!player.audio.paused && player.audio.currentTime > 0.5 && mix.nodes.has(player.audio)",
    )
    page.evaluate(
        """() => {
            window.__realResume = mix.ctx.resume.bind(mix.ctx);
            mix.ctx.resume = () => Promise.resolve();
            mix.ctx.suspend();
        }"""
    )


def test_a_pause_from_elsewhere_during_the_cut_off_is_not_undone(opened):
    """Пока звук прерван, музыку забрало другое устройство (или починка, или
    сбой звука поставили паузу): вернувшийся звук трек сам не включает."""
    page, _, _ = opened
    _start_and_cut(page)
    page.evaluate("player.pauseReason = 'продолжили на другом устройстве'; player.audio.pause()")
    page.wait_for_timeout(2000)
    page.evaluate("mix.ctx.resume = window.__realResume; mix.ctx.resume()")
    wait(page, "mix.ctx.state === 'running'")
    page.wait_for_timeout(1000)
    assert page.evaluate("player.audio.paused")


def test_a_second_signal_of_the_same_cut_off_keeps_the_spot(opened):
    """iOS может прислать interrupted, а потом suspended: трек встаёт туда, где
    пропал звук при первом сигнале, а не при втором."""
    page, _, _ = opened
    page.evaluate(START_DJ)
    wait(
        page,
        "!player.audio.paused && player.audio.currentTime > 0.5 && mix.nodes.has(player.audio)",
    )
    page.evaluate(
        """() => {
            window.__realResume = mix.ctx.resume.bind(mix.ctx);
            mix.ctx.resume = () => Promise.resolve();
            window.__cutAt = player.audio.currentTime;
            mix.ctx.suspend();
        }"""
    )
    page.wait_for_timeout(500)
    # Тишина шла дальше (у айфона элемент играет; Chromium стоит, поэтому — так),
    # и пришёл второй сигнал.
    page.evaluate(
        """() => {
            const real = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'currentTime');
            Object.defineProperty(player.audio, 'currentTime', { configurable: true,
                get() { return real.get.call(this) + 5; }, set(v) { window.__put = v; } });
            mix.ctx.dispatchEvent(new Event('statechange'));
        }"""
    )
    wait(page, "player.audio.paused", timeout=6)
    assert abs(page.evaluate("window.__put - window.__cutAt")) < 0.6
    page.evaluate("delete player.audio.currentTime")
    page.evaluate("mix.ctx.resume = window.__realResume; mix.ctx.resume()")


HIDDEN_AND_STUCK = """
    // Страница «скрыта» по просьбе теста; ссылка на звук не доходит до
    // элемента, пока стоит __stall (как застрявший запрос на айфоне).
    Object.defineProperty(document, 'hidden', { get: () => window.__hidden === true, configurable: true });
    Object.defineProperty(document, 'visibilityState', {
        get: () => (window.__hidden === true ? 'hidden' : 'visible'), configurable: true });
    const srcProp = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'src');
    Object.defineProperty(HTMLMediaElement.prototype, 'src', {
        configurable: true,
        get() { return srcProp.get.call(this); },
        set(v) {
            if (window.__stall && String(v).includes('/api/stream')) {
                (this.__held = this.__held || []).push(String(v));
                v = URL.createObjectURL(new MediaSource());  // грузится вечно, как по-настоящему
            }
            srcProp.set.call(this, v);
        },
    });
"""


def test_a_track_stuck_in_the_background_is_retried_on_the_same_element(server, browser):
    """12.12.2026: трек не пошёл при погасшем экране, сторож взял свежий
    элемент — и iOS не дала ему играть (NotAllowedError). В фоне повтор — тем
    же элементом; свежий — только когда страницу открыли, а трек так и стоит."""
    context, page, errors, _, events = _open(server, browser, HIDDEN_AND_STUCK)
    try:
        page.evaluate(
            """async () => {
                const r = await fetch('/api/library', { headers: headers() });
                const rows = await r.json();
                window.__hidden = true;
                window.__stall = true;
                playQueue([rows.find(t => t.path === ONE)], 0);
                window.__first = player.audio;
            }""".replace("ONE", json.dumps(TRACKS["a"]))
        )
        wait_event(page, events, "load-stuck", timeout=15)
        assert page.evaluate("player.audio === window.__first")
        assert page.evaluate("(window.__first.__held || []).length") == 2
        # Открыли страницу: трек всё стоит — теперь свежий элемент, и он играет.
        page.evaluate(
            # Только что: на занятой машине до открытия прошло бы 15 с (stopSilent).
            "heardAt = Date.now(); window.__stall = false; window.__hidden = false;"
            " document.dispatchEvent(new Event('visibilitychange'))"
        )
        wait(
            page,
            "player.audio !== window.__first && !player.audio.paused"
            " && player.audio.currentTime > 0.2",
            timeout=10,
        )
        assert errors == []
    finally:
        context.close()


@pytest.mark.parametrize("slept", [10, 10800])
def test_a_track_silent_in_the_pocket_does_not_start_when_opened(server, browser, slept):
    """Трек застрял в кармане, телефон открыли через три часа — и музыка пошла
    «сама»: сторож загрузки брал свежий элемент, сколько бы времени ни прошло.
    Повтор, сделанный самим плеером за это время, — не звук: ждали те же 18 с."""
    context, page, errors, _, events = _open(server, browser, HIDDEN_AND_STUCK)
    try:
        page.evaluate(
            """async () => {
                const r = await fetch('/api/library', { headers: headers() });
                const rows = await r.json();
                window.__hidden = true;
                document.dispatchEvent(new Event('visibilitychange'));
                window.__stall = true;
                playQueue([rows.find(t => t.path === ONE)], 0);
            }""".replace("ONE", json.dumps(TRACKS["a"]))
        )
        wait_event(page, events, "load-stuck", timeout=15)
        page.evaluate(OPEN_LATER.replace("3 * 3600", str(slept)))
        page.wait_for_timeout(1500)
        assert page.evaluate("deck.every(el => el.paused) && player.index === 0")
        page.evaluate("togglePlay()")  # а нажали — играет
        wait(page, "!player.audio.paused && player.audio.currentTime > 0.2", timeout=10)
        assert errors == []
    finally:
        context.close()


@pytest.mark.parametrize("answer", ["fulfilled", "failed"])
def test_a_link_asked_for_in_the_pocket_does_not_play_hours_later(pocket, answer):
    """Ссылку спросили в кармане, телефон уснул, ответ пришёл при открытии:
    трек (или скачанный вместо него) начинал играть сам."""
    page, _ = pocket
    page.evaluate(
        """(answer) => {
            __show(false);
            player.audio.pause();
            nextStream = null;
            laterStreams.clear();
            const real = streamUrlFor;
            let first = true;
            streamUrlFor = async (path, fresh) => {
                if (!first) return real(path, fresh);
                first = false;
                await new Promise((resolve) => { window.__wake = resolve; });
                if (answer === "fulfilled") return real(path, fresh);
                throw Object.assign(new Error("Сервер недоступен"), { unreachable: true });
            };
            playAt(1);
        }""",
        answer,
    )
    wait(page, "Boolean(window.__wake)")
    page.evaluate(OPEN_LATER.replace("window.__hidden = false;", "__show(true); window.__wake();"))
    wait(page, "!player.switching")
    page.wait_for_timeout(700)
    assert page.evaluate("deck.every((el) => el.paused)")
    page.evaluate("togglePlay()")  # а нажали — играет
    wait(page, "!player.audio.paused && player.audio.currentTime > 0.2", timeout=10)


# Открыли приложение через три часа; сеть вернулась.
OPEN_LATER = """() => {
    const now = Date.now.bind(Date);
    Date.now = () => now() + 3 * 3600 * 1000;
    window.__stall = false;
    window.__hidden = false;
    document.dispatchEvent(new Event('visibilitychange'));
}"""


# ---------------- Что прозвучало: замер на выходе и отметка «плохо» ----------------

CATCH_JOURNAL = """
    window.__j = [];
    const realJournal = journal;
    journal = (a, d = null, p = '') => { window.__j.push({ a, d, p }); return realJournal(a, d, p); };
    true
"""


def journaled(page, action, timeout=15.0):
    return wait(page, f"window.__j.filter(e => e.a === {json.dumps(action)})", timeout=timeout)


def test_a_clean_transition_is_heard_as_clean(opened):
    page, _, events = opened
    page.evaluate(CATCH_JOURNAL)
    start_and_reach_the_bridge(page)
    wait(page, "player.index === 1", timeout=25)
    heard = journaled(page, "mix:heard")[0]
    assert heard["p"] == TRACKS["b"] and heard["d"]["from"] == TRACKS["a"]
    h = heard["d"]["heard"]
    assert heard["d"]["flags"] == [], h
    assert abs(h["dip"]) < 3 and abs(h["step"]) < 1.5 and h["silence_ms"] == 0, h
    assert not any(e["event"] == "mix-bad" for e in events)


def test_a_hole_in_the_transition_is_heard_and_reported(opened):
    page, _, events = opened
    page.evaluate(CATCH_JOURNAL)
    start_and_reach_the_bridge(page, "a", "e")
    wait(page, "player.index === 1", timeout=25)
    heard = journaled(page, "mix:heard")[0]["d"]
    assert "dip" in heard["flags"] and heard["heard"]["dip"] > 15, heard
    wait_event(page, events, "mix-bad", timeout=10)
    assert "dip" in next(e for e in events if e["event"] == "mix-bad")["detail"]


def test_b_marks_the_transition_just_heard_as_bad(opened):
    page, _, events = opened
    page.evaluate(CATCH_JOURNAL)
    start_and_reach_the_bridge(page)
    wait(page, "player.index === 1", timeout=25)
    assert page.evaluate("soundMarkLabel()") == "Переход звучал плохо"
    page.locator("body").press("b")
    mark = journaled(page, "sound:bad")[0]["d"]
    assert mark["kind"] == "transition" and mark["how"] == "key"
    assert mark["from"] == TRACKS["a"] and mark["to"] == TRACKS["b"] and mark["key"]
    assert 100 <= len(mark["levels"]) <= 121 and mark["levels"][-1] is not None
    wait_event(page, events, "sound-bad")
    assert "Отмечено" in page.locator("#playerNote").inner_text()


def test_without_a_transition_the_mark_is_about_the_track(opened):
    page, _, events = opened
    page.evaluate(CATCH_JOURNAL)
    page.evaluate(START_DJ)
    wait(page, "!player.audio.paused && player.audio.currentTime > 0.5")
    page.locator("#playerMore").click()
    item = page.locator(".player-more-menu .row-menu-item", has_text="Звук плохой — отметить")
    item.click()
    mark = journaled(page, "sound:bad")[0]
    assert mark["d"]["kind"] == "track" and mark["d"]["how"] == "menu" and mark["p"] == TRACKS["a"]
    wait_event(page, events, "sound-bad")


def test_a_refused_bridge_is_written_down(opened):
    page, _, _ = opened
    page.evaluate(CATCH_JOURNAL)
    page.evaluate(
        """() => {
            const real = window.fetch;
            window.fetch = (url, opts) => String(url).endsWith('/api/transitions')
                ? Promise.resolve(new Response(JSON.stringify({ status: 'none', reason: 'failed' }),
                    { status: 200, headers: { 'Content-Type': 'application/json' } }))
                : real(url, opts);
        }"""
    )
    page.evaluate(START_DJ)
    none = journaled(page, "mix:none")[0]
    assert none["d"]["reason"] == "failed" and none["p"] == TRACKS["a"]


def test_mute_is_not_written_down_as_silence(opened):
    """Измеритель слышит звук после ползунка: «без звука» — не сбой звука."""
    page, _, _ = opened
    page.evaluate(CATCH_JOURNAL)
    page.evaluate(START_DJ)
    wait(page, "!player.audio.paused && player.audio.currentTime > 2.5 && meter.chunks.length > 4")
    page.evaluate("toggleMute()")
    wait(page, "player.audio.currentTime > 6.5", timeout=15)
    assert page.evaluate("window.__j.filter(e => e.a === 'sound:silence').length") == 0
    page.evaluate("toggleMute()")


def test_a_quiet_slider_does_not_hide_the_measurement(opened):
    """Журнал 15–16.12.2026: слушают на 4 %, а всё тише 5 % измеритель считал
    «без звука» — 119 замеров из 121 пропали. Числа не зависят от ползунка."""
    page, _, _ = opened
    page.evaluate(CATCH_JOURNAL)
    page.evaluate("setVolumeFromSlider(4)")
    start_and_reach_the_bridge(page, "a", "e")
    wait(page, "player.index === 1", timeout=25)
    heard = journaled(page, "mix:heard")[0]["d"]
    assert not heard.get("interrupted"), heard
    # Провал на месте, а громкость — та же, что была бы на полной (шум −20 дБ с лишним).
    assert "dip" in heard["flags"] and heard["heard"]["dip"] > 15, heard
    assert heard["heard"]["pre"] > -30, heard


def test_an_interrupted_measurement_says_why(opened):
    page, _, _ = opened
    page.evaluate(CATCH_JOURNAL)
    start_and_reach_the_bridge(page)
    wait(page, "player.index === 1", timeout=25)
    page.evaluate("setVolumeFromSlider(40)")
    heard = journaled(page, "mix:heard")[0]["d"]
    assert heard["interrupted"] is True and heard["why"] == "крутили громкость", heard


# ---------------- Айфон не даёт включить B (журнал 14.12.2026) ----------------

REFUSE_B = """
    // iOS: элементу, которого не касались в нажатии, play() отказывает.
    const realPlay = HTMLMediaElement.prototype.play;
    const refusal = () => new DOMException('not allowed', 'NotAllowedError');
    HTMLMediaElement.prototype.play = function () {
        if (window.__refuseB !== undefined && typeof player !== 'undefined' && this !== player.audio) {
            return new Promise((_, no) => setTimeout(() => no(refusal()), window.__refuseB));
        }
        return realPlay.call(this);
    };
"""


def test_a_refused_incoming_track_is_known_before_anything_is_heard(server, browser):
    """Отказ приходил, когда из связки уже звучал B, и музыка прыгала назад в
    хвост A — четыре перехода подряд, после чего «как диджей» выключили."""
    context, page, errors, _, events = _open(server, browser, REFUSE_B)
    try:
        page.evaluate(CATCH_JOURNAL)
        page.evaluate("window.__refuseB = 0")
        start_and_reach_the_bridge(page)
        cancel = journaled(page, "mix:cancel")[0]["d"]
        assert cancel["phase"] == "listen", cancel  # связка не звучала
        assert page.evaluate("player.index === 0 && !player.audio.paused")
        gain = "mix.nodes.get(player.audio).gain.gain.value"
        wait(page, f"{gain} > 0.1", timeout=3)
        # A доиграл — B включается обычным путём, с начала.
        wait(page, "player.index === 1 && !player.audio.paused", timeout=30)
        assert page.evaluate("player.audio.currentTime") < 3
        assert errors == []
    finally:
        context.close()


def test_a_late_refusal_goes_on_with_b_not_back_to_a(server, browser):
    """Отказ пришёл поздно, из связки уже звучит B — продолжать B с того же
    места, а не возвращаться в конец A."""
    context, page, errors, _, _ = _open(server, browser, REFUSE_B)
    try:
        page.evaluate(CATCH_JOURNAL)
        page.evaluate("window.__refuseB = 9000")
        start_and_reach_the_bridge(page)
        cancel = journaled(page, "mix:cancel", timeout=25)[0]["d"]
        assert cancel["phase"] == "bridge" and cancel["aEnded"] is False, cancel
        wait(page, "player.index === 1 && !player.audio.paused", timeout=3)
        wait(page, "player.audio.currentTime > 2.5 && player.audio.currentTime < 8", timeout=4)
        assert errors == []
    finally:
        context.close()


def test_a_refusal_before_the_middle_returns_to_a_at_once(server, browser):
    """Отказ пришёл позже MIX_REFUSAL_MS, но до середины перехода: A всё ещё идёт в
    такт связке, вернуться к нему можно сразу, а не обрывать под конец."""
    context, page, errors, _, _ = _open(server, browser, REFUSE_B)
    try:
        page.evaluate(CATCH_JOURNAL)
        page.evaluate("window.__refuseB = 900")
        start_and_reach_the_bridge(page)
        journaled(page, "mix:cancel", timeout=5)
        assert page.evaluate("player.index === 0 && !player.audio.paused && !player.audio.ended")
        assert page.evaluate("mix.nodes.get(player.audio).gain.gain.value > 0")
        # Не разрешённый элемент откроется заново при следующем нажатии.
        assert page.evaluate("mixOpened.has(spareDeck())") is False
        assert errors == []
    finally:
        context.close()


def test_repeat_one_chosen_in_the_bridge_does_not_jump_to_b(server, browser):
    context, page, errors, _, _ = _open(server, browser, REFUSE_B)
    try:
        page.evaluate(CATCH_JOURNAL)
        page.evaluate("window.__refuseB = 3000")
        start_and_reach_the_bridge(page)
        wait(page, "mix.run && mix.run.phase === 'bridge'", timeout=15)
        page.evaluate("player.repeat = 'one'")
        journaled(page, "mix:cancel", timeout=25)
        page.wait_for_timeout(500)
        assert page.evaluate("player.index") == 0
        assert errors == []
    finally:
        context.close()


def test_a_click_prepares_the_spare_element_for_ios(server, browser):
    """Запасной элемент должен получить load() внутри настоящего нажатия — иначе
    iOS не даст ему play() без нажатия (сам запрет есть только на айфоне)."""
    spy = """
        window.__loads = [];
        const realLoad = HTMLMediaElement.prototype.load;
        HTMLMediaElement.prototype.load = function () {
            window.__loads.push({ spare: typeof player !== 'undefined' && this !== player.audio,
                active: navigator.userActivation.isActive, src: this.getAttribute('src') });
            return realLoad.call(this);
        };
    """
    context, page, errors, _, _ = _open(server, browser, spy)
    try:
        page.evaluate(START_DJ)
        wait(page, "!player.audio.paused && player.audio.currentTime > 0.3")
        page.evaluate("deck.length = 1; window.__loads = []")  # запасного ещё нет
        page.locator("#playerMore").click()
        page.locator("body").press("Escape")
        loads = [x for x in page.evaluate("window.__loads") if x["spare"]]
        assert loads == [{"spare": True, "active": True, "src": None}]
        page.locator("#playerMore").click()  # второе нажатие — уже готов
        assert len([x for x in page.evaluate("window.__loads") if x["spare"]]) == 1
        assert page.evaluate("!player.audio.paused")
        assert errors == []
    finally:
        context.close()


# ---------------- Экран блокировки айфона и самозапуск (30.12.2026) ----------------
#
# Самого экрана блокировки здесь нет — проверяется то, по чему его рисует iOS
# (исходники WebKit, MediaElementSession::canShowControlsManager и
# HTMLMediaElement::selectBestMediaSession).


def test_the_track_that_left_is_no_candidate_for_the_lock_screen(opened):
    """Музыка играет, а на экране блокировки треугольник: iOS показывала паузу
    элемента, который доиграл до перехода. Адрес трека (currentSrc) у него
    остаётся и пустого, а касались его позже — он и выигрывал. Элемент «без
    звука» iOS не берёт вовсе."""
    page, _, _ = opened
    page.evaluate(
        """() => {
            window.__started = [];
            const real = HTMLMediaElement.prototype.play;
            HTMLMediaElement.prototype.play = function () {
                window.__started.push(this.muted);
                return real.call(this);
            };
        }"""
    )
    start_and_reach_the_bridge(page)
    wait(page, "player.index === 1", timeout=25)
    spare = "deck.filter(el => el !== player.audio)"
    state = page.evaluate(f"{spare}.map(el => [el.muted, el.paused, el.getAttribute('src')])")
    assert state == [[True, True, None]]
    assert page.evaluate("player.audio.muted") is False

    # Второй переход: тот же элемент снова играет — уже со звуком, с самого пуска.
    wait(page, "mix.prep && mix.prep.status === 'ready' && mix.prep.from === player.queue[1].path")
    at = page.evaluate("mix.prep.plan.a_from")
    page.evaluate(f"player.audio.currentTime = {at - 1.0}")
    wait(page, "player.index === 2", timeout=25)
    assert page.evaluate("window.__started") == [False] * page.evaluate("window.__started.length")
    assert page.evaluate("player.audio.muted") is False
    assert page.evaluate(f"{spare}.every(el => el.muted && el.paused)")
    page.wait_for_timeout(1200)
    assert _power(page) > -40


def test_a_track_that_ended_inside_the_transition_leaves_the_lock_screen(opened):
    """Файл уходящего трека кончился, а связка ещё звучит — до 7 с: на экране
    блокировки быть тому, кто играет (B под связкой), а не доигравшему."""
    page, _, _ = opened
    reach_the_end_of_a(page)
    candidates = "deck.filter(el => !el.muted && el.currentSrc).map(el => el.paused)"
    wait(page, "mix.run && mix.run.aEnded")
    assert page.evaluate(candidates) == [False]
    page.evaluate("setVolumeFromSlider(40)")  # ползунок «без звука» не снимает
    assert page.evaluate(candidates) == [False]
    page.evaluate("player.audio.currentTime = 30")  # вернулись в него — снова со звуком
    wait(page, "!mix.run && !player.audio.paused")
    assert page.evaluate("player.index === 0 && !player.audio.muted")


def test_nothing_left_after_the_transition_gives_the_sound_back(opened):
    """Всё следующее убрали из очереди в последний миг стыка: остаётся
    доигравший трек — и «играть» включало его без звука."""
    page, _, _ = opened
    reach_the_end_of_a(page)
    wait(page, "mix.run && mix.run.aEnded")
    page.evaluate("player.order = [player.index]; player.orderAt = 0; mixAdopt(mix.run, true, 0)")
    assert page.evaluate("!mix.run && player.index === 0 && !player.audio.muted")


def test_a_cancelled_transition_leaves_no_candidate_either(opened):
    page, _, _ = opened
    start_and_reach_the_bridge(page)
    wait(page, "mix.run && mix.run.phase === 'bridge' && mix.run.b", timeout=15)
    page.evaluate("togglePlay()")
    wait(page, "!mix.run && player.audio.paused")
    assert page.evaluate(
        "deck.filter(el => el !== player.audio).every(el => el.muted && el.paused)"
    )
    assert page.evaluate("player.audio.muted") is False


HIDEABLE = """
    Object.defineProperty(document, 'hidden', { get: () => window.__hidden === true, configurable: true });
    Object.defineProperty(document, 'visibilityState', {
        get: () => (window.__hidden === true ? 'hidden' : 'visible'), configurable: true });
    window.__show = (visible) => {
        window.__hidden = !visible;
        document.dispatchEvent(new Event('visibilitychange'));
    };
    // Так запускает сам WebKit: мимо play() страницы.
    window.__system = (el) => HTMLMediaElement.prototype.play.call(el);
    window.__playing = 0;
"""


@pytest.fixture()
def pocket(server, browser):
    """Трек играет, страницу можно «убрать в карман»; ловится журнал."""
    context, page, errors, _, events = _open(server, browser, HIDEABLE)
    page.evaluate(CATCH_JOURNAL)
    page.evaluate(START_DJ)
    wait(
        page,
        "!player.audio.paused && player.audio.currentTime > 0.5 && mix.nodes.has(player.audio)",
    )
    yield page, events
    context.close()
    assert errors == [], f"JavaScript errors on the page: {errors}"


def test_opening_the_app_does_not_start_the_music(pocket):
    """Паузу поставили наушниками в кармане, а через полчаса, когда открыли
    приложение, WebKit «закончил прерывание» и включил трек сам. Около 24 раз
    за месяц. Ещё и отбирал музыку у ноутбука: запуск считался нажатием."""
    page, _ = pocket
    page.evaluate("__show(false); mediaHandlers.pause()")
    wait(page, "player.audio.paused")
    page.wait_for_timeout(300)
    at = page.evaluate("player.audio.currentTime")
    page.evaluate("handoff.lastPlayingAt = 0; handoff.claimDue = false; window.__j.length = 0")
    page.evaluate("__show(true); __system(player.audio).catch(() => {}); true")
    page.wait_for_timeout(1000)
    assert page.evaluate("player.audio.paused")
    assert abs(page.evaluate("player.audio.currentTime") - at) < 0.1
    assert page.evaluate("handoff.claimDue") is False
    assert page.evaluate("document.getElementById('playerToggle').getAttribute('aria-label')") == (
        "Играть"
    )
    assert journaled(page, "player:self-start", timeout=3)
    # Нажали сами — играет, даже в ту же секунду.
    page.evaluate("__show(false); __show(true); togglePlay()")
    page.wait_for_timeout(800)
    assert page.evaluate("!player.audio.paused")


def test_a_start_just_before_the_page_is_shown_is_caught_too(pocket):
    """WebKit включает трек и раньше, чем страница узнаёт, что её открыли."""
    page, _ = pocket
    page.evaluate("__show(false); mediaHandlers.pause()")
    wait(page, "player.audio.paused")
    page.wait_for_timeout(300)
    page.evaluate("handoff.lastPlayingAt = 0; handoff.lastSent = 0; handoff.claimDue = false")
    page.evaluate(
        """() => {
            window.__claims = 0;
            const real = window.fetch;
            window.fetch = (url, options = {}) => {
                if (url === '/api/now' && String(options.body).includes('"claim":true')) window.__claims += 1;
                return real(url, options);
            };
        }"""
    )
    page.evaluate("__system(player.audio).catch(() => {}); true")
    wait(page, "player.audio.selfStartedAt")
    # «Полсекунды назад» — числом, а не ожиданием: на занятой машине оно длилось
    # бы дольше секунды, и это была бы уже музыка, пошедшая в кармане.
    page.evaluate(
        "player.audio.selfStartedAt = Date.now() - 500; handoff.lastSent = Date.now(); __show(true)"
    )
    page.wait_for_timeout(800)
    assert page.evaluate("player.audio.paused")
    assert page.evaluate("window.__claims") == 0  # ноутбук играет дальше
    # А нажали «играть» сразу же — это уже человек: музыка идёт сюда.
    page.evaluate("togglePlay()")
    wait(page, "!player.audio.paused && (window.__claims > 0 || handoff.claimDue)", timeout=6)


def test_music_started_in_the_pocket_goes_on(pocket):
    """Кнопка «играть» на экране блокировки, пока страница о ней не знает, или
    конец звонка: музыка пошла в кармане — открытие её не трогает."""
    page, _ = pocket
    page.evaluate("__show(false); mediaHandlers.pause()")
    wait(page, "player.audio.paused")
    page.wait_for_timeout(300)
    page.evaluate("__system(player.audio).catch(() => {}); true")
    page.wait_for_timeout(1500)
    assert page.evaluate("!player.audio.paused")
    page.evaluate("__show(true)")
    page.wait_for_timeout(800)
    assert page.evaluate("!player.audio.paused")
    wait(page, "!handoff.claimDue", timeout=8)  # заявка «играю здесь» всё же ушла


def test_a_play_from_the_system_while_playing_leaves_a_trace(pocket):
    """Треугольник на экране блокировки при играющей музыке: нажали — музыка
    идёт дальше, а в журнале видно, что у системы была не та кнопка."""
    page, _ = pocket
    page.evaluate("__show(false); mediaHandlers.play()")
    assert journaled(page, "player:system-play-while-playing", timeout=3)[0]["d"] == {
        "hidden": True
    }
    page.wait_for_timeout(300)
    assert page.evaluate("!player.audio.paused")


def test_a_blink_of_the_system_does_not_stop_the_music(pocket):
    """Система на миг отняла звук и сама вернула — как раз когда открыли
    приложение. Музыка играла, она и должна играть."""
    page, _ = pocket
    page.evaluate("__show(false); __show(true)")
    page.evaluate(
        """async () => {
            const el = player.audio;
            HTMLMediaElement.prototype.pause.call(el);
            await new Promise((r) => el.addEventListener('pause', r, { once: true }));
            await new Promise((r) => setTimeout(r, 200));
            __system(el).catch(() => {});
        }"""
    )
    page.wait_for_timeout(800)
    assert page.evaluate("!player.audio.paused")


def test_a_blink_during_the_transition_does_not_silence_the_next_track(pocket):
    """То же посреди перехода: следующий трек уже ведёт запасной элемент, и
    остановить его — это тишина на стыке, показанный трек стоит на паузе."""
    page, _ = pocket
    wait(page, "mix.prep && mix.prep.status === 'ready'")
    # Моргает сама страница в первый миг стыковки: до него mixDock включил бы B
    # сам, а из Python сюда не успеть — проверка проходила бы и без лечения.
    page.evaluate(
        """() => {
            player.audio.currentTime = mix.prep.plan.a_from - 1.0;
            window.__blinked = false;
            const watch = setInterval(async () => {
                if (!(mix.run && mix.run.trace)) return;
                clearInterval(watch);
                const el = mix.run.b;
                HTMLMediaElement.prototype.pause.call(el);
                await new Promise((r) => el.addEventListener('pause', r, { once: true }));
                await new Promise((r) => setTimeout(r, 120));
                __system(el).catch(() => {});
                window.__blinked = true;
            }, 5);
        }"""
    )
    wait(page, "window.__blinked")
    wait(page, "player.index === 1 && !mix.run")
    page.wait_for_timeout(800)
    assert page.evaluate("!player.audio.paused")


def test_a_track_cut_by_the_network_waits_where_it_stopped(pocket):
    """Сеть пропала посреди трека в кармане; через три часа открыли: стоит на
    своём месте. А играющий (данные есть) открытие не трогает."""
    page, _ = pocket
    page.evaluate("__show(false)")
    page.evaluate(OPEN_LATER)
    page.wait_for_timeout(500)
    assert page.evaluate("!player.audio.paused")  # играл всё это время
    page.evaluate("__show(false)")
    # Одним вызовом: играющий трек отмечает «играло» четыре раза в секунду.
    at = page.evaluate(
        """() => {
            Object.defineProperty(player.audio, 'readyState', { get: () => 2, configurable: true });
            heardAt = 0;
            pageHiddenAt = 1;
            const at = player.audio.currentTime;
            __show(true);
            return at;
        }"""
    )
    assert page.evaluate("player.audio.paused && player.resumeAt") == pytest.approx(at, abs=0.5)
    page.evaluate("delete player.audio.readyState; togglePlay()")
    wait(page, "!player.audio.paused && player.audio.currentTime > 0.2", timeout=10)
    assert page.evaluate("player.audio.currentTime") == pytest.approx(at, abs=3)


# Телефон спал и проснулся, а страница ещё не знает, что её открыли.
WAKE = """([what, slept]) => {
    const el = player.audio;
    const real = Date.now.bind(Date);
    const later = () => { Date.now = () => real() + slept * 1000; };
    // Трек «молчит»: на деле он играет и отмечал бы это четыре раза в секунду.
    el.addEventListener('timeupdate', (event) => event.stopImmediatePropagation(), true);
    const starving = () => Object.defineProperty(el, 'readyState', { get: () => 1, configurable: true });
    const timer = window.setTimeout;
    let watch;
    window.setTimeout = (run, ms, ...rest) =>
        (ms === LOAD_WATCH_MS || ms === STALL_MS ? (watch = run, 0) : timer(run, ms, ...rest));
    const link = streamUrlFor;
    let answer;
    const slowLink = (fail) => {
        streamUrlFor = (...args) => {
            streamUrlFor = link;  // дальше — как обычно
            return new Promise((ok, no) => {
                answer = fail ? () => no(Object.assign(new Error('x'), { unreachable: true })) : ok;
            }).then(() => link(...args));
        };
    };
    const broken = () => {
        Object.defineProperty(el, 'error', { get: () => ({ code: 2, message: '' }), configurable: true });
        el.dispatchEvent(new Event('error'));
    };
    if (what === 'load') {
        player.started = false;
        watchLoad(player.generation, player.queue[player.index], el.src, {});
        starving(); later(); watch();
    } else if (what === 'stall') {
        starving(); el.dispatchEvent(new Event('waiting')); later(); watch();
    } else if (what === 'link') {
        starving(); slowLink(); el.dispatchEvent(new Event('waiting')); watch(); later(); answer();
    } else if (what === 'link fail') {
        starving(); slowLink(true); el.dispatchEvent(new Event('waiting')); watch(); later(); answer();
    } else if (what === 'error fail') {
        slowLink(true); broken(); later(); answer();
    } else if (what === 'error') {
        later(); broken();
    } else if (what === 'error link') {
        slowLink(); broken(); later(); answer();
    } else {
        later(); el.dispatchEvent(new Event('playing'));
    }
    window.setTimeout = timer;
}"""


@pytest.mark.parametrize(
    ("what", "slept"),
    [("load", 40), ("stall", 40), ("link", 40), ("link fail", 40), ("error", 300)]
    + [("error link", 40), ("error fail", 40), ("network", 10800)],
)
def test_waking_up_does_not_start_the_music(pocket, what, slept):
    """Плеер сам повторяет заглохший трек — и, проспав с телефоном, включал его
    при открытии. Таймер мог сработать и до visibilitychange."""
    page, events = pocket
    page.evaluate("handoffReport = () => { window.__told = player.audio.paused; }")
    page.evaluate("__show(false)")
    page.evaluate("(args) => { heardAt = Date.now(); (" + WAKE + ")(args); }", [what, slept])
    page.wait_for_timeout(600)
    # Уже сейчас, до открытия: visibilitychange остановил бы и сам.
    assert page.evaluate("deck.every((el) => el.paused)")
    page.evaluate("__show(true)")
    page.wait_for_timeout(300)
    assert page.evaluate("deck.every((el) => el.paused)")
    assert "нажмите «играть»" in page.evaluate("document.getElementById('playerNote').textContent")
    # Службе о паузе сказано: load() стирает событие, и она считала, что здесь играют.
    wait_event(page, events, "pause")
    assert [e["detail"] for e in events if e["event"] == "pause"] == ["молчала в кармане"]
    assert page.evaluate("window.__told === true && !player.pauseReason")
    page.evaluate("for (const el of deck) { delete el.readyState; delete el.error; } togglePlay()")
    wait(page, "!player.audio.paused && player.audio.currentTime > 0.2", timeout=10)


def test_falling_asleep_during_a_transition_stops_both_tracks(opened):
    """load() стирает событие «пауза», переход его не узнавал: на экране «нажмите
    «играть»», а следующий трек играет."""
    page, _, _ = opened
    start_and_reach_the_bridge(page)
    wait(page, "mix.run && mix.run.phase === 'bridge' && mix.run.b", timeout=15)
    page.evaluate("stopSilent(player.audio)")
    page.wait_for_timeout(1000)
    assert page.evaluate("mix.run === null && deck.every((el) => el.paused)")
    assert page.evaluate("document.getElementById('player').classList.contains('is-paused')")


# Ответ на просьбу «включи» приходит через slept секунд, телефон уже в кармане.
LATE_ANSWER = """async ([what, slept, how]) => {
    const tracks = player.queue.map((t) => ({ ...t }));
    const real = Date.now.bind(Date);
    let answer;
    const late = (value) => () => new Promise((ok) => { answer = () => ok(value); });
    const json = (data) => ({ ok: true, status: 200, json: async () => data });
    if (what === 'deck') {
        fetchDeck = late({ key: 'k', round: 1, order: tracks.map((t) => t.path) });
    } else if (/whole|downloads/.test(what)) {
        fetchDeck = async () => { throw new Error('колода молчит'); };
        const web = fetchWithin;
        fetchWithin = async (url, ...rest) => {
            if (/api.shuffle/.test(url)) throw new Error('нет связи');
            return web(url, ...rest);
        };
        serverReachable = async () => false;
        downloadedTracks = late(tracks);
        if (what === 'whole, downloads') offline.paths = new Set(['x']);
    } else {
        const web = fetchWithin;
        const slow = late(json(what === 'outside' || what === 'weekly' ? { status: {} } : { queue: tracks, artist: 'А' }));
        fetchWithin = (url, ...rest) =>
            /outside.status|api.radio|api.shuffle/.test(url) ? slow() : web(url, ...rest);
    }
    if (what === 'library') labIndex = late(tracks);
    if (what === 'weekly') {
        const web = window.fetch;
        window.fetch = (url, ...rest) => /outside.status/.test(url) ? late(json({}))() : web(url, ...rest);
    }
    if (how !== 'music') {
        player.audio.pause();
        heardAt = 0;  // на паузе давно: решает только время нажатия
    }
    if (what === 'deck') playFromDeck(tracks, { kind: 'library' }, null);
    else if (what === 'smart' || what === 'smart, downloads') loadShuffle('smart');
    else if (what === 'whole') shuffleWhole(late(tracks), '', null);
    else if (what === 'whole, downloads') shuffleWhole(async () => [], '', null);
    else if (what === 'radio') startRadio({ artist: 'А' });
    else if (what === 'library') playWholeLibrary();
    else if (what === 'weekly') playWeekly(tracks.map((t) => ({ ...t, state: 'ready' })), 0, document.body);
    else {
        const own = { path: 'outside/' + 'a'.repeat(40), title: 'Чужая', artist: 'А', outside: true };
        player.queue = [own, ...tracks]; buildOrder(0);
        const generation = ++player.generation;
        player.index = 0; player.switching = true;
        skipToReady(own, generation, 0, 1, {});
    }
    if (how !== 'watching') __show(false);
    Date.now = () => real() + slept * 1000;
    if (how === 'self-start') {
        await new Promise((ok) => setTimeout(ok, 100));  // «пауза» дошла — как за три часа
        const started = new Promise((ok) => player.audio.addEventListener('play', ok, { once: true }));
        __system(player.audio).catch(() => {});
        await started;
    }
    if (how === 'music') heardAt = Date.now();  // всё это время играло — и не спало
    else if (how !== 'watching') __show(true);
    // Открыли и коснулись экрана раньше, чем пришёл ответ.
    document.body.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
    document.body.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    window.__before = player.generation;
    while (!answer) await new Promise((ok) => setTimeout(ok, 10));
    answer();
}"""


@pytest.mark.parametrize(
    ("what", "how"),
    [(what, "away") for what in ("deck", "smart", "radio", "outside", "weekly", "library")]
    + [(what, "away") for what in ("whole", "whole, downloads", "smart, downloads")]
    # В то же открытие трек включил сам WebKit: это не «музыка только что звучала».
    + [("smart", "self-start")],
)
def test_an_answer_that_slept_does_not_start_the_music(pocket, what, how):
    """«Перемешать», телефон в карман, через три часа открыли — заиграло само."""
    page, _ = pocket
    page.evaluate(LATE_ANSWER, [what, 10800, how])
    wait(page, "player.generation > window.__before && !player.switching", timeout=10)
    page.wait_for_timeout(700)
    assert page.evaluate("deck.every((el) => el.paused)")
    page.evaluate("togglePlay()")
    wait(page, "!player.audio.paused && player.audio.currentTime > 0.2", timeout=10)


@pytest.mark.parametrize(("slept", "sounds"), [(5, True), (10800, False)])
def test_an_excerpt_that_slept_does_not_sound(pocket, slept, sounds):
    """Отрывок в «Чистке»: нажали, убрали телефон, открыли через три часа."""
    page, _ = pocket
    page.evaluate(
        """async (slept) => {
            player.audio.pause();
            const sound = await (await fetch(player.audio.src)).blob();
            const real = Date.now.bind(Date);
            const web = window.fetch;
            let answer;
            window.fetch = (url, ...rest) => url === '/отрывок'
                ? new Promise((ok) => { answer = () => ok(new Response(sound)); }) : web(url, ...rest);
            const box = document.createElement('div');
            const button = document.createElement('button');
            box.append(button);
            window.__excerpt = playExcerpt('/отрывок', button, document.createElement('p'));
            __show(false);
            Date.now = () => real() + slept * 1000;
            __show(true);
            answer();
            await window.__excerpt;
        }""",
        slept,
    )
    assert page.evaluate("Boolean(excerpt)") is sounds
    page.evaluate("stopExcerpt()")


def test_a_track_that_did_not_start_is_reported_as_silence(pocket):
    """Ссылки нет, музыка встала: load() стирал «паузу», и служба считала, что
    здесь играют, а следующая пауза от наушников не попадала в журнал."""
    page, events = pocket
    page.evaluate(
        """() => {
            handoffReport = () => { window.__told = player.audio.paused; };
            nextStream = null; laterStreams.clear();
            streamUrlFor = async () => { throw new Error('нет ссылки'); };
            playAt(1);
        }"""
    )
    wait(page, "window.__told === true && !player.switching")
    assert page.evaluate("player.pauseReason") == ""
    page.wait_for_timeout(300)
    assert not any(e["event"] == "pause" for e in events)


@pytest.mark.parametrize(
    ("what", "slept", "how"),
    [("deck", 12, "away"), ("smart", 12, "away"), ("outside", 12, "away")]
    + [("smart", 60, "watching"), ("weekly", 60, "music")],
)
def test_a_slow_answer_still_starts_the_music(pocket, what, slept, how):
    """Ждали, глядя на экран, отошли ненадолго или слушали прежнее — включить."""
    page, _ = pocket
    page.evaluate(LATE_ANSWER, [what, slept, how])
    wait(page, "player.generation > window.__before && !player.switching", timeout=10)
    wait(page, "!player.audio.paused && player.audio.currentTime > 0.2", timeout=10)


SLOW_SOUND = """async () => {
    const link = streamUrlFor;
    const real = Date.now.bind(Date);
    // Ссылка сразу, а звука всё нет — и сторож через 40 с пробует ещё раз.
    streamUrlFor = async () => ({ url: URL.createObjectURL(new MediaSource()), gain: 1 });
    const first = reloadCurrentSource();
    await new Promise((ok) => setTimeout(ok, 100));
    Date.now = () => real() + 40 * 1000;
    streamUrlFor = link;
    reloadCurrentSource();
    return await first;
}"""


def test_a_second_retry_on_a_slow_network_is_not_stopped_by_the_first(pocket):
    """Новый повтор обрывает play() прежнего, а тот считал своё ожидание сном и
    ставил паузу: на плохой связи музыка вставала насовсем."""
    page, _ = pocket
    assert page.evaluate(SLOW_SOUND) == "failed"
    wait(page, "!player.audio.paused && player.audio.currentTime > 0.2", timeout=10)


@pytest.mark.parametrize(("slept", "goes_on"), [(40, True), (10800, False)])
def test_a_track_that_never_sounded_is_skipped_only_while_awake(pocket, slept, goes_on):
    """Свежая ссылка не помогла: через 40 с — следующий трек, через три часа — тишина."""
    page, _ = pocket
    page.evaluate(
        """async (slept) => {
            const el = player.audio;
            const real = Date.now.bind(Date);
            const play = el.play;
            let refuse;
            el.play = () => { play().catch(() => {}); return new Promise((_, no) => { refuse = no; }); };
            const link = streamUrlFor;
            streamUrlFor = async () => ({ url: URL.createObjectURL(new MediaSource()), gain: 1 });
            el.addEventListener('timeupdate', (event) => event.stopImmediatePropagation(), true);
            Object.defineProperty(el, 'error', { get: () => ({ code: 2, message: '' }), configurable: true });
            heardAt = real();
            el.dispatchEvent(new Event('error'));
            while (!refuse) await new Promise((ok) => setTimeout(ok, 20));
            delete el.error; el.play = play; streamUrlFor = link;
            Date.now = () => real() + slept * 1000;
            refuse(new DOMException('x', 'NotSupportedError'));
        }""",
        slept,
    )
    if goes_on:
        wait(page, "player.index === 1 && !player.audio.paused && player.audio.currentTime > 0.2")
        return
    page.wait_for_timeout(800)
    assert page.evaluate("player.index === 0 && deck.every((el) => el.paused)")


def test_play_right_after_a_replacement_on_a_long_pause_plays(pocket):
    """Четверть часа на паузе, трек заменили, «играть» — нажатие становилось паузой."""
    page, _ = pocket
    page.evaluate(
        """async () => {
            player.audio.pause();
            await new Promise((ok) => setTimeout(ok, 200));
            // Иначе успел бы отметиться и первый звук: порядок событий случаен.
            player.audio.addEventListener('timeupdate', (event) => event.stopImmediatePropagation(), true);
            heardAt = Date.now() - 16 * 60 * 1000;
            await reloadCurrentSource();
            togglePlay();
        }"""
    )
    page.wait_for_timeout(500)
    wait(page, "!player.audio.paused && player.audio.currentTime > 0.2", timeout=5)


def test_a_short_loss_of_network_still_heals_by_itself(pocket):
    """Туннель в метро: через минуту музыка должна пойти сама, и в кармане."""
    page, _ = pocket
    page.evaluate("__show(false)")
    page.evaluate(
        """() => {
            heardAt = Date.now() - 60 * 1000;
            Object.defineProperty(player.audio, 'error',
                { get: () => ({ code: 2, message: '' }), configurable: true });
            player.audio.dispatchEvent(new Event('error'));
            delete player.audio.error;
        }"""
    )
    wait(page, "!player.audio.paused && player.audio.currentTime > 0.2", timeout=10)
    page.evaluate(
        "heardAt = Date.now() - 5 * 60 * 1000; player.audio.dispatchEvent(new Event('playing'))"
    )
    assert page.evaluate("!player.audio.paused")


def test_a_pause_on_the_next_track_survives_an_old_link(pocket):
    """Проспавшая ссылка старого трека стирала паузу, нажатую на новом."""
    page, _ = pocket
    page.evaluate(
        """() => {
            nextStream = null; laterStreams.clear();
            const link = streamUrlFor;
            const waits = [];
            streamUrlFor = (...args) => new Promise((ok) => waits.push(ok)).then(() => link(...args));
            playAt(1); playAt(0);
            player.heldFor = player.generation;  // «пауза», пока грузится
            const real = Date.now.bind(Date);
            Date.now = () => real() + 3 * 3600 * 1000;
            waits[0]();
            setTimeout(() => { Date.now = real; waits[1](); }, 200);
        }"""
    )
    wait(page, "!player.switching")
    page.wait_for_timeout(300)
    assert page.evaluate("player.index === 0 && player.audio.paused")


def test_quick_presses_are_still_the_persons(pocket):
    """Пауза и снова «играть» подряд сразу после открытия: оба события «play»
    вызваны нажатием, хотя между ними была пауза."""
    page, _ = pocket
    page.evaluate("__show(false); __show(true)")
    page.evaluate("togglePlay(); togglePlay(); togglePlay(); togglePlay()")
    page.wait_for_timeout(800)
    assert page.evaluate("!player.audio.paused")
    # И смена трека сразу после открытия.
    page.evaluate("__show(false); __show(true); nextTrack()")
    wait(page, "player.index === 1 && !player.audio.paused && player.audio.currentTime > 0.5")


def test_the_empty_spare_never_plays_by_itself(pocket):
    """Запасной элемент система «включает» и пустым (журнал айфона: paused
    false, сети нет) — и держала бы его кандидатом на экран блокировки."""
    page, _ = pocket
    page.evaluate("pageShownAt = 0")  # открыли давно: ловит правило запасного, а не открытия
    page.evaluate("__system(spareDeck()).catch(() => {}); true")
    page.wait_for_timeout(300)
    assert page.evaluate("spareDeck().paused && !player.audio.paused")


@pytest.mark.parametrize(("ago", "plays"), [(5, True), (219, False)])
def test_sound_back_on_opening_goes_on_only_after_a_short_cut(pocket, ago, plays):
    """17.12.2026: звук прервала система, приложение открыли через 219 с — и
    музыка пошла сама. Только что прервали — продолжить можно."""
    page, _ = pocket
    page.evaluate(
        """() => {
            __show(false);
            window.__realResume = mix.ctx.resume.bind(mix.ctx);
            mix.ctx.resume = () => Promise.resolve();
            mix.ctx.suspend();
        }"""
    )
    wait(page, "player.audio.paused && mix.cut && mix.cut.held", timeout=6)
    page.evaluate(f"mix.cut.when = Date.now() - {ago * 1000}")
    page.evaluate("__show(true); mix.ctx.resume = window.__realResume; mix.ctx.resume()")
    wait(page, "mix.ctx.state === 'running'")
    page.wait_for_timeout(1000)
    assert page.evaluate("!player.audio.paused") is plays


def test_sound_back_in_the_pocket_goes_on(pocket):
    """Кончился звонок, телефон в кармане — музыка идёт дальше, как и шла."""
    page, _ = pocket
    page.evaluate(
        """() => {
            __show(false);
            window.__realResume = mix.ctx.resume.bind(mix.ctx);
            mix.ctx.resume = () => Promise.resolve();
            mix.ctx.suspend();
        }"""
    )
    wait(page, "player.audio.paused && mix.cut && mix.cut.held", timeout=6)
    page.evaluate("mix.cut.when = Date.now() - 200000")
    page.evaluate("mix.ctx.resume = window.__realResume; mix.ctx.resume()")
    wait(page, "!player.audio.paused && mix.ctx.state === 'running'", timeout=6)


# ---------------- Поправка под наушники (19.12.2026) ----------------

IPHONE_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15"


def _expected_db(profile: dict, freqs) -> np.ndarray:
    """Кривая профиля по формулам Audio EQ Cookbook — без браузера."""
    w = 2 * np.pi * np.asarray(freqs) / SR
    z = np.exp(-1j * w)
    total = np.zeros(len(w))
    for kind, freq, gain, *q in profile["filters"]:
        a = 10 ** (gain / 40)
        w0 = 2 * np.pi * freq / SR
        c, alpha = np.cos(w0), np.sin(w0) / (2 * (q[0] if q else np.sqrt(0.5)))
        if kind == "peaking":
            b = (1 + alpha * a, -2 * c, 1 - alpha * a)
            d = (1 + alpha / a, -2 * c, 1 - alpha / a)
        else:
            s = 1 if kind == "lowshelf" else -1
            r = 2 * np.sqrt(a) * alpha
            b = (
                a * ((a + 1) - s * (a - 1) * c + r),
                s * 2 * a * ((a - 1) - s * (a + 1) * c),
                a * ((a + 1) - s * (a - 1) * c - r),
            )
            d = (
                (a + 1) + s * (a - 1) * c + r,
                s * -2 * ((a - 1) + s * (a + 1) * c),
                (a + 1) + s * (a - 1) * c - r,
            )
        top = b[0] + b[1] * z + b[2] * z**2
        low = d[0] + d[1] * z + d[2] * z**2
        total += 20 * np.log10(np.abs(top / low))
    return total


EQ_RENDER = """async ({ choice, samples }) => {
    const ctx = new OfflineAudioContext(1, samples.length, 48000);
    const buffer = ctx.createBuffer(1, samples.length, 48000);
    buffer.getChannelData(0).set(samples);
    const src = ctx.createBufferSource();
    src.buffer = buffer;
    src.connect(eqBranch(ctx, choice).gain);
    src.start();
    return Array.from((await ctx.startRendering()).getChannelData(0));
}"""


def _through_eq(page, choice, samples) -> np.ndarray:
    return np.array(
        page.evaluate(EQ_RENDER, {"choice": choice, "samples": [float(x) for x in samples]})
    )


@pytest.mark.parametrize("choice", ["g435", "airpods5"])
def test_the_headphone_curve_is_the_one_measured(opened, choice):
    """Звук на выходе ветки = кривая профиля, посчитанная отдельно от браузера."""
    page, _, _ = opened
    impulse = np.zeros(32768)
    impulse[0] = 0.5
    out = np.abs(np.fft.rfft(_through_eq(page, choice, impulse))) / 0.5
    freqs = np.geomspace(25, 18000, 60)
    heard = 20 * np.log10(np.interp(freqs, np.arange(len(out)) * SR / 32768, out))
    expected = _expected_db(page.evaluate(f"EQ_PROFILES['{choice}']"), freqs)
    assert np.ptp(expected) > 2  # кривая не ровная: сравнивать есть что
    assert np.max(np.abs(heard - expected)) < 0.15


def test_the_headphone_curve_never_clips_and_leaves_quiet_sound_alone(opened):
    page, _, _ = opened
    t = np.arange(24000) / SR
    tone = np.sin(2 * np.pi * 3996 * t)  # ровно в отсчёте спектра: иначе растекается
    # Подъём G435 на 4 кГц с полной шкалы ушёл бы за предел — пик прижат.
    raised = 10 ** (_expected_db(page.evaluate("EQ_PROFILES.g435"), [3996])[0] / 20)
    assert 1.6 * raised > 0.9
    loud = _through_eq(page, "g435", 1.6 * tone)[4800:]
    assert 0.9 < np.max(np.abs(loud)) <= 1.0
    # Ниже порога — чистая синусоида: искажений нет.
    quiet = _through_eq(page, "g435", 0.5 * tone)[4800 : 4800 + 12000]
    spectrum = np.abs(np.fft.rfft(quiet * np.hanning(12000)))
    main = int(np.argmax(spectrum))
    spectrum[main - 4 : main + 5] = 0
    assert np.max(spectrum) < 12000 / 4 * 1e-4


def test_flicking_through_the_choices_never_jumps_up(opened):
    """Список листают стрелками: третья ветка приходит, пока вторая ещё нарастает."""
    page, _, _ = opened
    peak = page.evaluate(
        """async () => {
            for (const name of ["a", "b", "c"]) EQ_PROFILES[name] = { filters: [] };
            const ctx = new OfflineAudioContext(1, 24000, 48000);
            const src = ctx.createConstantSource();
            src.offset.value = 0.5;
            const out = ctx.createGain();
            src.connect(out);
            src.start();
            const was = { ...eq };
            eq.branch = null;
            eq.since = 0;
            eq.choice = "a";
            eqApply(ctx, out);
            for (const [at, name] of [[0.1, "b"], [0.11, "c"]]) {
                ctx.suspend(at).then(() => { eq.choice = name; eqApply(ctx, out); ctx.resume(); });
            }
            const done = await ctx.startRendering();
            Object.assign(eq, was);
            const x = Array.from(done.getChannelData(0));
            return [Math.max(...x), Math.min(...x.slice(480)), x[23000]];
        }"""
    )
    # Вверх — никогда; вниз в этом месте можно на пару дБ, на сотые доли секунды.
    assert peak[0] < 0.505 and peak[1] > 0.38 and abs(peak[2] - 0.5) < 1e-3, peak


def test_silence_stays_on_an_element_outside_the_graph(opened):
    """«Без звука» в графе держит узел, а свежий элемент мог в граф не попасть."""
    page, _, _ = opened
    assert page.evaluate(
        """() => {
            player.muted = true;
            const el = freshDeck(player.audio);
            el.muted = false;
            applyVolume();
            return [mix.nodes.has(el), player.audio === el, el.muted];
        }"""
    ) == [False, True, True]


def test_headphones_are_chosen_per_device_and_remembered(opened):
    page, _, _ = opened
    assert page.evaluate("eqDefault('X11; Linux x86_64 Firefox')") == "g435"
    assert page.evaluate(f"eqDefault('{IPHONE_UA}')") == "airpods5"
    assert page.evaluate("eqDefault('Linux; Android 16')") == "off"
    page.evaluate("setHeadphoneEq('off')")
    assert page.evaluate("[localStorage.getItem('headphoneEq'), eqChoice()]") == ["off", "off"]
    page.evaluate("localStorage.setItem('headphoneEq', 'toString')")  # мусор — как не выбрано
    assert page.evaluate("eqChoice()") == page.evaluate("eqDefault()")


def test_headphones_work_without_the_dj_mode_and_switch_on_the_fly(server, browser):
    context, page, errors, _, _ = _open(server, browser)
    try:
        assert page.evaluate("player.djMode") is False
        assert page.evaluate("document.getElementById('headphoneEqRow').hidden") is False
        assert page.evaluate("document.getElementById('headphoneEq').value") == "g435"
        page.evaluate(START_DJ.replace("setFade('dj')", "setFade(0)"))
        assert page.evaluate("player.djMode") is False
        wait(page, "mix.nodes.has(player.audio) && player.audio.currentTime > 1")
        # Что слышно: спектр после ветки. Розовый шум одинаков, меняется кривая.
        page.evaluate(
            """() => { window.__ear = mix.ctx.createAnalyser(); __ear.fftSize = 32768;
                __ear.smoothingTimeConstant = 0; }"""
        )
        at_3k = """async () => {
            const last = eq.branch.nodes[eq.branch.nodes.length - 1];
            last.connect(__ear);
            // Один спектр шума гуляет на децибел: складываем десять.
            const d = new Float32Array(__ear.frequencyBinCount);
            const k = 32768 / mix.ctx.sampleRate;
            const sum = (a, b) => d.slice(Math.round(a * k), Math.round(b * k))
                .reduce((x, y) => x + Math.pow(10, y / 10), 0) / (b - a);
            let high = 0, low = 0;
            for (let i = 0; i < 10; i++) {
                await new Promise(r => setTimeout(r, 700));
                __ear.getFloatFrequencyData(d);
                high += sum(2700, 3300);
                low += sum(900, 1200);
            }
            last.disconnect(__ear);
            return 10 * Math.log10(high / low);
        }"""
        on = page.evaluate(at_3k)
        page.evaluate("setHeadphoneEq('off')")
        page.wait_for_timeout(400)
        off = page.evaluate(at_3k)
        curves = page.evaluate("EQ_PROFILES")

        def difference(choice):  # насколько кривая меняет 3 кГц против 1 кГц
            power = [
                np.mean(10 ** (_expected_db(curves[choice], np.linspace(*band, 50)) / 10))
                for band in ((2700, 3300), (900, 1200))
            ]
            return 10 * np.log10(power[0] / power[1])

        assert difference("g435") < -2 and difference("airpods5") > 1
        assert on - off == pytest.approx(difference("g435"), abs=0.8)
        page.evaluate("setHeadphoneEq('airpods5')")
        page.wait_for_timeout(400)
        assert page.evaluate(at_3k) - off == pytest.approx(difference("airpods5"), abs=0.8)
        assert page.evaluate("!player.audio.paused && mix.run === null")
        assert errors == []
    finally:
        context.close()


def test_no_headphones_and_no_dj_means_no_audio_graph(server, browser):
    context, page, errors, _, _ = _open(
        server, browser, "localStorage.setItem('headphoneEq', 'off');"
    )
    try:
        page.evaluate(START_DJ.replace("setFade('dj')", "setFade(0)"))
        wait(page, "!player.audio.paused && player.audio.currentTime > 0.5")
        assert page.evaluate("mix.ctx") is None
        assert errors == []
    finally:
        context.close()


SLOW_CONTEXT = """
    // Контекст просыпается не сразу: так бывает с первым треком на странице.
    const state = Object.getOwnPropertyDescriptor(BaseAudioContext.prototype, 'state');
    window.__asleep = true;
    Object.defineProperty(BaseAudioContext.prototype, 'state', {
        get() { return window.__asleep ? 'suspended' : state.get.call(this); }, configurable: true,
    });
"""


def test_a_track_started_before_the_graph_woke_up_still_gets_the_curve(server, browser):
    context, page, errors, _, _ = _open(server, browser, SLOW_CONTEXT)
    try:
        page.evaluate(START_DJ.replace("setFade('dj')", "setFade(0)"))
        wait(page, "mix.ctx && !player.audio.paused && player.audio.currentTime > 0.5")
        assert page.evaluate("mix.nodes.has(player.audio)") is False
        page.evaluate(
            "() => { __asleep = false; mix.ctx.dispatchEvent(new Event('statechange')); }"
        )
        assert page.evaluate("mix.nodes.has(player.audio) && !player.audio.paused") is True
        at = page.evaluate("player.audio.currentTime")
        wait(page, f"player.audio.currentTime > {at} + 0.5")
        assert errors == []
    finally:
        context.close()


def test_a_restored_queue_gets_the_curve_when_play_is_pressed(server, browser):
    """После перезапуска трек стоит на паузе: граф подключает «играть»."""
    context, page, errors, _, _ = _open(server, browser)
    try:
        page.evaluate("setHeadphoneEq('off')")
        page.evaluate(START_DJ.replace("setFade('dj')", "setFade(0)"))
        wait(page, "!player.audio.paused && player.audio.currentTime > 0.3")
        page.evaluate("togglePlay()")
        page.evaluate("setHeadphoneEq('g435')")  # на паузе граф ещё не нужен
        assert page.evaluate("mix.ctx") is None
        page.evaluate("togglePlay()")
        wait(page, "mix.nodes.has(player.audio) && !player.audio.paused", timeout=5)
        assert errors == []
    finally:
        context.close()
