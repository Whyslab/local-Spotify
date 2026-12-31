/* Playback, the queue, and editing playlists.
 *
 * Same rule as app.js: values from the API reach the page through textContent
 * and DOM calls, never innerHTML. Track titles come from YouTube and from
 * third-party metadata, so they are untrusted strings that happen to be shown.
 *
 * Reordering rewrites the whole playlist file in one request rather than
 * sending a move instruction. That is what makes the write atomic on the
 * server, and it is why every edit carries the revision it was made against:
 * an edit built on a stale view is refused with 409 instead of silently
 * overwriting one made from the other device.
 */

const SKIP_THRESHOLD_SECONDS = 30;

const player = {
    audio: new Audio(),
    queue: [],
    index: -1,
    playlist: null,      // {name, revision, entries}
    reported: false,     // one journal entry per track, not one per pause
    started: false,      // the current track has actually played ("playing" fired)
    /* Трек уже сменили, а звук ещё прежний: playAt ждёт ссылку. Время и конец
     * в это время — прежнего трека, и к новому их не относить. */
    switching: false,
    queueMode: "manual", // "smart", "plain", "radio" or "manual" -- see reportPlay
    queueSource: null,   // {kind: "playlist", name} | {kind: "library"} | {kind: "radio", seed} | null

    /* Порядок обхода очереди — список её позиций, а не сама очередь.
     * Так перемешивание не перетасовывает список, который человек видит:
     * очередь остаётся той, что он собрал, меняется только маршрут по ней.
     * Выключил перемешивание — маршрут снова прямой, и ничего не потеряно. */
    order: [],
    orderAt: -1,
    /* Убранные из маршрута руками (номера в очереди) и номер самой очереди:
     * он меняется, только когда очередь заменили целиком (новая подборка,
     * умная сборка, возврат), а не когда в неё добавили. По нему ответ
     * сервера понимает, что пришёл про другую очередь. */
    dropped: new Set(),
    queueEpoch: 0,
    shuffle: false,      // false | "plain" | "smart"
    beforeSmart: null,   // очередь до умного перемешивания — вернуть при выключении
    smartTicket: 0,      // номер последней сборки умной очереди — см. smartifyQueue
    nextRound: null,     // следующий круг «Повтора» при обычном перемешивании — см. nextRound
    /* Колода обычного перемешивания подборки или фонотеки (adder/deck.py):
     * {key, playlist, only, round, order, next, passed, sinceSync, syncedAt}
     * или null. Порядок маршрута даёт сервер, общий для всех устройств. */
    deck: null,
    playingDeck: null,   // {key, round} колоды, из которой включён текущий трек — для журнала
    playingMode: null,   // из какой очереди начал играть текущий трек — для журнала
    repeat: "off",       // "off" | "all" | "one"
    generation: 0,       // номер последнего включения — см. playAt
    userVolume: 1,       // ползунок; звучит userVolume × поправка трека — см. applyVolume
    fadeLevel: 1,        // 0…1: затухание на стыке треков и перед сном — см. fadeTick
    fadeSeconds: 0,      // длина затухания на стыке, 0 — без него
    djMode: false,       // переход «как диджей» (mix.js); где не выйдет — затухание fadeSeconds
    mixAdopted: false,   // трек начался с середины (переход «как диджей») — без выхода из тишины
    trackGain: null,     // ReplayGain текущего трека в дБ, null — не измерен
    boost: 0,            // подъём тихого места сейчас, дБ (см. boostAt)
    volumeAdjustable: false,
    /* «Без звука». У элемента в графе Web Audio (mix.js) свой muted всегда
     * снят — там звук глушит узел; у остальных muted повторяет это. */
    muted: false,
};

/* ---------------- Колода ----------------
 *
 * Трек играет один <audio> — player.audio. Переход «как диджей» (mix.js)
 * держит рядом второй: следующий трек, который подводится под связку, а в
 * конце перехода становится player.audio. Обработчики вешаются через onAudio
 * на все элементы колоды, а срабатывают только у текущего: события элемента,
 * который готовится или доигрывает приглушённым, плеера не касаются. */
const deck = [player.audio];
const deckListeners = [];
watchSelfStart(player.audio);
if (typeof journalWatchAudio === "function") journalWatchAudio(player.audio, "a");

function onAudio(name, handler) {
    const guarded = (event) => { if (event.target === player.audio) handler(event); };
    deckListeners.push([name, guarded]);
    for (const el of deck) el.addEventListener(name, guarded);
}

/* Второй элемент колоды (создаётся при первой нужде). */
function spareDeck() {
    let spare = deck.find(el => el !== player.audio);
    if (!spare) {
        spare = new Audio();
        watchSelfStart(spare);
        for (const [name, guarded] of deckListeners) spare.addEventListener(name, guarded);
        deck.push(spare);
        if (typeof journalWatchAudio === "function") journalWatchAudio(spare, "b");
    }
    return spare;
}

/* Новый элемент вместо застрявшего (см. LOAD_WATCH_MS в playAt): старый
 * выбрасывается целиком. 01–02.12.2026 после перехода элементы страницы
 * перестали ходить за звуком вовсе — ни одного запроса к серверу на смену
 * трека, а прежний звук играл под новым названием; помогала только
 * перезагрузка страницы. Свежий элемент — та же перезагрузка, только для звука. */
let freshDecks = 0;
function freshDeck(old) {
    const el = new Audio();
    watchSelfStart(el);
    for (const [name, guarded] of deckListeners) el.addEventListener(name, guarded);
    const at = deck.indexOf(old);
    if (at >= 0) deck[at] = el; else deck.push(el);
    freshDecks += 1;
    if (typeof journalWatchAudio === "function") journalWatchAudio(el, "fresh" + freshDecks);
    el.muted = old.muted;
    if (player.audio === old) player.audio = el;
    restDeck(old);
    return el;
}

/* Элемент отыграл: опустошить и убрать с экрана блокировки. iOS рисует там
 * состояние одного элемента и выбирает его сама — того, которого касались
 * последним. Адрес трека (currentSrc) остаётся и у пустого, поэтому после
 * перехода «как диджей» она брала тот, что ушёл: музыка играет, а на экране
 * блокировки треугольник (жалоба 30.12.2026). Элемент «без звука» в выбор не
 * попадает (WebKit: MediaElementSession::canShowControlsManager). Звук ему
 * возвращает mixOpenNext — до play(). */
function restDeck(el) {
    el.muted = true;
    try { el.pause(); el.removeAttribute("src"); el.load(); } catch (e) { /* уже пуст */ }
}

/* ---------------- Сама не включается ----------------
 *
 * Паузу поставили в кармане, а при открытии приложения музыка пошла сама — около
 * 24 раз с 26.11 по 28.12.2026 (журнал). Наш код её не включал. Элемент, который
 * при уходе в фон молчал (на паузе или запасной «как диджей»), WebKit «прерывает»;
 * заиграл он в кармане — запоминает «играл», пауза там это не стирает, и, показав
 * страницу, WebKit вызывает play() сам. Поэтому помним свои запуски: событие «play» без
 * них сразу после открытия — чужое, и элемент встаёт обратно. Пошло в кармане
 * (конец звонка, «играть» на экране блокировки) — пусть играет. Система моргнула
 * звуком и сама его вернула — тоже: музыка и не кончалась. */
const SELF_START_MS = 3000;       // столько после открытия запуск мимо нас — не человек
const SELF_START_EARLY_MS = 1000; // он бывает и чуть раньше, чем страница узнаёт об открытии
/* В кармане и так было тихо (трек не загрузился, пропала сеть) дольше этого —
 * открыли приложение, а трек стоит: музыка началась бы как бы сама. */
const SILENT_OPEN_MS = 15 * 1000;
let pageShownAt = document.hidden ? 0 : Date.now();
let pageHiddenAt = 0;
let heardAt = 0;                  // когда последний раз звучало или попросили играть
let healedAt = 0;                 // плеер сам повторил заглохший трек: это ещё не звук
onAudio("timeupdate", () => { if (!player.audio.paused && player.audio.readyState >= 3) heardAt = Date.now(); });
onAudio("play", () => { if (Date.now() - healedAt > 1000) heardAt = Date.now(); });
const ownStarts = new WeakSet();  // элементы, которые после последней паузы включали мы

function watchSelfStart(el) {
    let ownPause = false;
    let pausedAt = 0;
    const forget = () => { if (el.paused) ownStarts.delete(el); };
    el.pause = () => {
        ownPause = true;
        HTMLMediaElement.prototype.pause.call(el);
    };
    el.play = () => {
        ownPause = false;
        ownStarts.add(el);
        const started = HTMLMediaElement.prototype.play.call(el);
        started.catch(forget);  // отказали — запуска не было
        return started;
    };
    /* Раньше всех остальных обработчиков: handoff.js на «play» отбирает музыку у
     * другого устройства. */
    el.addEventListener("play", (event) => {
        if (ownStarts.has(el) || el.paused) return;
        if (el !== player.audio) {
            /* Пустой запасной — пусть стоит. А в переходе он уже ведёт следующий
             * трек: система моргнула и вернула — остановить значит тишина на стыке. */
            if (!(typeof mix === "object" && mix.run && mix.run.b === el)) el.pause();
            return;
        }
        if (!ownPause && Date.now() - pausedAt < SELF_START_EARLY_MS) { ownStarts.add(el); return; }
        el.selfStartedAt = Date.now();
        el.heardBefore = heardAt;
        if (document.hidden || Date.now() - pageShownAt > SELF_START_MS) return;
        event.stopImmediatePropagation();
        stopSelfStart(el);
    });
    el.addEventListener("pause", () => { pausedAt = Date.now(); forget(); });
    el.addEventListener("emptied", forget);
}

function stopSelfStart(el) {
    if (typeof journal === "function") {
        const now = player.queue[player.index];
        journal("player:self-start", { at: +el.currentTime.toFixed(1), after: Date.now() - pageShownAt }, now ? now.path : "");
    }
    if (typeof handoff === "object") {
        handoff.claimDue = false;     // «играю здесь» — не о чем
        handoff.lastPlayingAt = 0;    // а нажмут «играть» сразу — заявить (иначе «Продолжили на…»)
    }
    player.pauseReason = "включилась сама при открытии";
    heardAt = el.heardBefore;  // этот миг — не «музыка только что звучала» (pressedLongAgo)
    el.pause();
}

document.addEventListener("visibilitychange", () => {
    if (document.hidden) { pageHiddenAt = Date.now(); return; }
    pageShownAt = Date.now();
    const el = player.audio;
    if (el.paused) return;
    if (!ownStarts.has(el) && pageShownAt - (el.selfStartedAt || 0) < SELF_START_EARLY_MS) stopSelfStart(el);
    else if (el.readyState < 3 && pageShownAt - Math.max(heardAt, pageHiddenAt) > SILENT_OPEN_MS) stopSilent(el);
});

/* Повтор, который плеер делает сам (сторожа, новая ссылка, обрыв), — а с начала
 * ожидания (since) прошло больше, чем оно длится: страница спала, и повтор
 * прозвучал бы сам по себе. Тогда — пауза. Не ждать visibilitychange:
 * проснувшись, таймер может сработать раньше него. */
function overslept(limit, since) {
    if (player.audio.paused || !since || Date.now() - since < limit) return false;  // 0 — ещё не звучало
    stopSilent(player.audio);
    return true;
}

/* Сеть вернулась, и трек пошёл дальше сам: в кармане это и нужно (туннель),
 * но не спустя полчаса. */
onAudio("playing", () => overslept(15 * 60 * 1000, heardAt));

/* Молчавший трек — на паузу с того же места; «играть» возьмёт свежую ссылку
 * (togglePlay без src). Раньше watchLoad, иначе он включил бы трек сам. */
function stopSilent(el) {
    if (typeof journal === "function") {
        const now = player.queue[player.index];
        journal("player:silent-open", { at: +el.currentTime.toFixed(1), rs: el.readyState }, now ? now.path : "");
    }
    player.resumeAt = el.currentTime || player.resumeAt || 0;
    pauseWithoutSource("молчала в кармане");
    setPlayerNote("Трек не догрузился — нажмите «играть»");
}

/* Пауза и без источника: «играть» возьмёт свежую ссылку. Событие «pause» load()
 * стирает — повторяем его: по нему кончается переход «как диджей» (иначе
 * следующий трек играл бы дальше), и служба узнаёт, что здесь не играют. */
function pauseWithoutSource(reason) {
    player.pauseReason = reason;
    player.audio.pause();
    player.audio.removeAttribute("src");
    player.audio.load();
    player.audio.dispatchEvent(new Event("pause"));
}

/* Нажали (askedAt) «Перемешать» или радио и убрали телефон, а ответ пришёл,
 * когда его снова открыли: очередь собрать, но не включать — нажатие было
 * давно. Музыка звучала только что — значит, не спали: играть. */
function pressedLongAgo(askedAt) {
    const now = Date.now();
    return pageHiddenAt >= askedAt && now - askedAt > SHUFFLE_TIMEOUT_MS + 5000 && now - heardAt > SILENT_OPEN_MS;
}

/* Сделать el текущим. Его muted ставит applyVolume: у доигравшего прежнего он
 * свой (mixOwnsEnd), и копия увела бы новый с экрана блокировки. */
function swapDeck(el) {
    player.audio = el;
}

/* ---------------- Journal ---------------- */

/* A play count and a last-played date are not a log, so the question "what
 * was playing at this hour" has no source but this one. */
function reportPlay(finished) {
    const current = player.queue[player.index];
    /* Трек со стороны тоже пишется (с 19.11.2026): сервер кладёт его в свой
     * журнал, не в журнал фонотеки, и в ListenBrainz не отправляет. Без него
     * доля пропусков умного перемешивания была лучше настоящей. */
    /* Только трек, который правда зазвучал: не скачанный без сети или не
     * загрузившийся иначе записывался бы со временем и длиной предыдущего —
     * как полное прослушивание. */
    if (!current || player.reported || !player.started) return;
    player.reported = true;
    // Звук оборвался на паузе (обработчик error): место — в resumeAt, у элемента уже ноль.
    const heard = (notLoadedYet() ? player.resumeAt : player.audio.currentTime) || 0;
    if (typeof journal === "function") {
        journal("player:heard", {
            finished, at: +heard.toFixed(1),
            dur: Number.isFinite(player.audio.duration) ? +player.audio.duration.toFixed(1) : null,
            mode: player.playingMode || player.queueMode,
        }, current.path);
    }

    const played = heard;
    const body = {
        path: current.path,
        played_seconds: Number(played.toFixed(2)),
        duration: player.audio.duration || current.duration || null,
        skipped: !finished && played < SKIP_THRESHOLD_SECONDS,
        source: "player",
        /* Which kind of queue this came out of. The comparison of skip
         * rates cannot be reconstructed later, so the label has to travel
         * with the play. */
        mode: player.playingMode || player.queueMode,
        /* Порядок перемешан (кнопкой в плеере, «Перемешать» на странице или
         * сервером), а не сыгран подряд. Раньше тасовка в плеере писалась
         * просто «manual» — вместе с игрой подборки по порядку, и повторы
         * перемешивания по журналу было не отличить (разбор 19.11.2026). */
        shuffled: Boolean(player.shuffle) || ["smart", "plain", "blind"].includes(player.playingMode || player.queueMode),
        /* Когда трек начал звучать, по часам устройства. Прослушивание без
         * сети уходит позже (offline.js), и время отправки соврало бы. */
        heard_at: Math.floor(Date.now() / 1000 - played),
    };
    /* Каким движком собрана умная очередь или радио (метка у каждого трека
     * от сервера): пропуски нового и старого не должны смешаться. */
    if (current.engine === "sonic" || current.engine === "classic") body.engine = current.engine;
    /* Из какой колоды и какого её круга: по этому сервер двигает курсор. */
    if (player.playingDeck) body.deck = player.playingDeck;
    /* Ранний пропуск сервер переносит во вторую половину остатка круга —
     * значит, трек ещё вернётся, и сюда тоже. Второй ранний пропуск — уже
     * «сыграно», как и у сервера. */
    if (player.deck) {
        const deck = player.deck;
        if (body.skipped && !deck.skippedOnce.has(current.path)) deck.skippedOnce.add(current.path);
        else {
            /* «Осталось в круге» до следующей сверки считается здесь;
             * подмешанное из фонотеки круг не двигает. */
            if (!deck.passed.has(current.path) && !current.outside && !current.queued && deck.left > 0) deck.left -= 1;
            deck.passed.add(current.path);
        }
    }
    fetch("/api/plays", {
        method: "POST",
        headers: { ...headers(), "Content-Type": "application/json" },
        body: JSON.stringify(body),
    })
        /* Без сети, при недоступном сервере или сверх предела в минуту (429) —
         * в очередь (offline.js): уйдёт позже. Воспроизведение из-за журнала
         * не прерывается. */
        .then(r => {
            if (r.ok) playAccepted();
            else if (r.status >= 500 || r.status === 429) queuePlay(body, r);
            /* Ранний пропуск сервер переставил — сверка сразу ставит трек на
             * новое место; до неё его нет в маршруте (см. syncDeck). Колода
             * могла уже смениться: пропуск двигает трек во всех. */
            if (r.ok && body.skipped && body.deck && player.deck) syncDeck();
        })
        .catch(() => queuePlay(body));
}

/* ---------------- Playback ---------------- */

/* Ссылка и поправка громкости трека (ReplayGain) приходят вместе. */
const STREAM_URL_TIMEOUT_MS = 15000;
const LINK_LATE_MS = STREAM_URL_TIMEOUT_MS + 5000;  // позже своего предела — страница спала

async function streamUrlFor(path, fresh = false) {
    let r;
    try {
        /* fresh — мимо скачанной копии (sw.js): спросить сам сервер. */
        /* С пределом: туннель к спящему компьютеру может молчать минутами.
         * Без него playAt всё это время показывал бы новое название над
         * прежней музыкой (player.switching), а дальше — тишину. Не дождались
         * — это «сервер недоступен», и playAt идёт к скачанному. */
        const url = "/api/stream-url?path=" + encodeURIComponent(path) + (fresh ? "&fresh=1" : "");
        r = await fetchWithin(url, { headers: headers() }, STREAM_URL_TIMEOUT_MS);
    } catch (e) {
        const error = new Error("Сервер недоступен");
        error.unreachable = true;
        throw error;
    }
    if (!r.ok) {
        const error = new Error(r.status === 404 ? "Трека нет в фонотеке" : "Не удалось получить ссылку на трек");
        error.status = r.status;
        error.unreachable = r.status >= 500;  // 502 от Tailscale, когда компьютер спит
        /* Трек заменили по ссылке — новая версия лежит под другим именем. */
        if (r.status === 404) {
            const body = await r.json().catch(() => null);
            if (body && typeof body.replaced_by === "string") error.replacedBy = body.replaced_by;
        }
        throw error;
    }
    const data = await r.json();
    const gain = typeof data.gain === "number" ? data.gain : null;
    /* Там, где странице громкость не подчиняется (iPhone), ReplayGain
     * применить нечем — и его просим вписать в сам поток: сервер ставит
     * поправку в заголовок Opus, её применяет декодер телефона (см.
     * adder/opusgain.py). Только вниз, как и ползунок. */
    const norm = !player.volumeAdjustable && gain !== null && gain < 0;
    return {
        url: norm ? data.url + "&norm=1" : data.url,
        gain,
        /* Срок — по своим часам, от ttl: часы телефона могут расходиться с
         * сервером, и по expires_at ссылка казалась бы короче или длиннее. */
        expires: typeof data.ttl === "number" ? Date.now() / 1000 + data.ttl
            : typeof data.expires_at === "number" ? data.expires_at : 0,
        ttl: typeof data.ttl === "number" ? data.ttl : 0,
    };
}

/* Ссылка на следующий трек берётся заранее, пока играет этот. На айфоне с
 * погашенным экраном следующий трек включается из обработчика «ended» или
 * кнопкой экрана блокировки, и запрос к серверу посередине давал системе
 * повод решить, что звук кончился: play() после паузы на сеть там бывает не
 * разрешён. С готовой ссылкой src меняется сразу, без ожидания.
 *
 * Ссылка живёт «длина трека + 5 минут»: взятая в начале длинного трека к
 * его концу уже не покрыла бы следующий. Поэтому она проверяется по ходу и
 * берётся заново, когда перестаёт хватать (linkLasts). */
let nextStream = null;   // {path, url, gain, expires (по своим часам), ttl}
/* И ещё двух за ним: «дальше» несколько раз подряд иначе ждёт сеть на каждом
 * нажатии. Путь → ссылка; годность проверяется, когда до трека дошли. */
const STREAMS_AHEAD = 2;
const laterStreams = new Map();
const STREAM_MARGIN_MS = 60 * 1000;
const PREFETCH_RETRY_MS = 20 * 1000;

function peekNext() {
    if (!player.order.length) return -1;
    let at = player.orderAt;
    if (at < 0 || player.order[at] !== player.index) at = player.order.indexOf(player.index);
    if (at + 1 < player.order.length) return player.order[at + 1];
    if (deckContinues()) return nextRound()[0];
    if (player.repeat === "all") return player.shuffle === "plain" ? nextRound()[0] : player.order[0];
    return -1;
}

/* «Повтор всей очереди» при обычном перемешивании — новый круг в новом
 * порядке, а не прежний ещё раз (разбор 19.11.2026: «перемешано» крутило те же
 * треки в том же порядке). Круг готовится заранее и запоминается: peekNext
 * подкачивает следующий трек, и зазвучать должен именно он. Маршрут сменили
 * или дополнили — круг считается заново. */
function nextRound() {
    const cached = player.nextRound;
    if (cached && cached.order === player.order && cached.length === player.order.length) return cached.round;
    if (deckContinues()) {
        /* Колода кончилась — начало следующей уже собрано сервером (50
         * треков). Остальное круга — следом, перемешанным здесь: без сети
         * сверки не будет, и раньше после этих 50 всё вставало. С сетью
         * первая же сверка заменит хвост серверным. */
        const head = deckIndices(player.deck.next, new Set());
        const inHead = new Set(head);
        /* Поставленное руками («следующим», «в очередь») и чужое — разовое:
         * в новый круг не идёт (как и в deckIndices). */
        const paths = player.order.map(i => player.queue[i]).filter(t => t && !isOutside(t)).map(t => t.path);
        for (let i = paths.length - 1; i > 0; i -= 1) {
            const j = Math.floor(Math.random() * (i + 1));
            [paths[i], paths[j]] = [paths[j], paths[i]];
        }
        /* deckIndices отбросит и повтор одного пути в подборке. */
        const rest = deckIndices(paths, inHead);
        const round = [...head, ...rest];
        player.nextRound = { order: player.order, length: player.order.length, round };
        return round;
    }
    const last = player.order[player.order.length - 1];
    const round = [...player.order];
    for (let i = round.length - 1; i > 0; i -= 1) {
        const j = Math.floor(Math.random() * (i + 1));
        [round[i], round[j]] = [round[j], round[i]];
    }
    /* Последний трек круга не открывает следующий: два раза подряд — это повтор. */
    if (round.length > 1 && round[0] === last) {
        const j = 1 + Math.floor(Math.random() * (round.length - 1));
        [round[0], round[j]] = [round[j], round[0]];
    }
    player.nextRound = { order: player.order, length: player.order.length, round };
    return round;
}

/* Как peekNext, только назад — без сдвига позиции (stepInOrder(-1) сдвигает). */
function peekPrev() {
    if (!player.order.length) return -1;
    let at = player.orderAt;
    if (at < 0 || player.order[at] !== player.index) at = player.order.indexOf(player.index);
    if (at - 1 >= 0) return player.order[at - 1];
    if (player.repeat === "all") return player.order[player.order.length - 1];
    return -1;
}

/* Хватит ли ссылки на весь трек: браузер дочитывает его кусками до конца. */
function linkLasts(stream, track) {
    /* Длина неизвестна — годна первую половину срока. До 02.12.2026 здесь
     * было «нужно 8 минут» при сроке 10: ссылка «устаревала» через минуту, и
     * плеер просил новую каждые 20 с (ревью 02.12). */
    const length = Number(track.duration);
    const needed = length > 0 ? length * 1000 + STREAM_MARGIN_MS
        : stream.ttl > 0 ? stream.ttl * 500 : 300 * 1000;
    return stream.expires * 1000 - Date.now() >= needed;
}

/* Зовётся из timeupdate: очередь собирается иногда уже после того, как трек
 * заиграл, и её меняют на ходу, поэтому следующий трек каждый раз
 * определяется заново. */
let prefetching = null;   // путь, за ссылкой на который уже пошли
let lastPrefetch = { path: null, at: 0 };  // когда за ним ходили в последний раз

function prefetchNextStream() {
    const track = player.queue[peekNext()];
    /* Трек не из фонотеки тоже: ссылка, взятая заранее, нужна айфону с
     * погашенным экраном (см. выше), а пока он качается — 404, и повтор не
     * чаще раза в PREFETCH_RETRY_MS (рецензия этапа 6). */
    if (!track || track.path === prefetching) return;
    if (nextStream && nextStream.path === track.path && linkLasts(nextStream, track)) {
        prefetchLaterStreams();
        return;
    }
    const later = laterStreams.get(track.path);
    laterStreams.delete(track.path);
    if (later && linkLasts(later, track)) { nextStream = later; return; }
    /* Не чаще раза в PREFETCH_RETRY_MS за тем же треком — и после неудачи, и
     * после удачи: сервер мог дать ссылку короче, чем думает телефон (часы
     * врут, длина неизвестна), и тогда каждый timeupdate просил бы новую. */
    if (lastPrefetch.path === track.path && Date.now() - lastPrefetch.at < PREFETCH_RETRY_MS) return;
    lastPrefetch = { path: track.path, at: Date.now() };
    prefetching = track.path;
    streamUrlFor(track.path)
        .then(stream => {
            // Пока шёл запрос, следующим мог стать другой трек.
            const now = player.queue[peekNext()];
            if (now && now.path === track.path) nextStream = { path: track.path, ...stream };
        })
        .catch(() => { /* не страшно: возьмём, когда дойдём */ })
        .finally(() => { if (prefetching === track.path) prefetching = null; });
}

/* По одной и только когда ссылка на следующий уже есть: он важнее. Чужие не
 * просим: они ещё качаются, и ответом было бы 404. */
let lastLaterAt = 0;
function prefetchLaterStreams() {
    if (prefetching || Date.now() - lastLaterAt < 1000) return;
    const at = player.order.indexOf(player.index);
    if (at < 0) return;
    const ahead = player.order.slice(at + 2, at + 2 + STREAMS_AHEAD).map(i => player.queue[i])
        .filter(t => t && !isOutside(t));
    for (const path of laterStreams.keys()) {
        if (!ahead.some(t => t.path === path)) laterStreams.delete(path);
    }
    /* Нет ссылки — или та, что есть, уже не покроет трек (долгий трек, пауза).
     * За той же — не чаще PREFETCH_RETRY_MS: сервер может давать короткие. */
    const track = ahead.find(t => {
        const have = laterStreams.get(t.path);
        return !have || (!linkLasts(have, t) && Date.now() - have.asked > PREFETCH_RETRY_MS);
    });
    if (!track) return;
    lastLaterAt = Date.now();
    prefetching = track.path;
    streamUrlFor(track.path)
        .then(stream => {
            // Скачанное удалили, пока ответ шёл: ссылку на копию сервер не примет.
            if (String(stream.url).includes("sig=offline") && !offline.paths.has(track.path)) return;
            laterStreams.set(track.path, { path: track.path, asked: Date.now(), ...stream });
        })
        .catch(() => { lastLaterAt = Date.now() + PREFETCH_RETRY_MS; })
        .finally(() => { if (prefetching === track.path) prefetching = null; });
}

function takePrefetched(track) {
    if (!nextStream || nextStream.path !== track.path) {
        const later = laterStreams.get(track.path);
        laterStreams.delete(track.path);
        return later && linkLasts(later, track) ? later : null;
    }
    const ready = nextStream;
    nextStream = null;
    return linkLasts(ready, track) ? ready : null;
}

/* `direction` — куда листают: пропуск недоступного трека идёт туда же, иначе
 * «назад» упиралось бы в него и возвращало на тот же трек.
 *
 * Возвращает true, если трек заиграл и это включение всё ещё последнее. */
/* options.startAt — с какого места (с), options.paused — не запускать: так
 * переход «как диджей», прерванный кнопкой, оставляет следующий трек там, куда
 * дошёл (mix.js). */
/* Сколько треков подряд «нет в фонотеке» пропускать, прежде чем сдаться. */
const GONE_SKIPS_MAX = 20;

/* Почему включается трек — для журнала: кнопка, конец трека, выбор в списке.
 * Ставит тот, кто зовёт playAt (nextTrack, prevTrack, «ended»), playAt снимает. */
let playWhy = "";
/* Сколько ждать, пока новый трек начнёт грузиться, прежде чем счесть
 * элемент застрявшим (freshDeck). Метаданные приходят за доли секунды, даже
 * по LTE через Tailscale — секунды; восемь — с запасом. */
const LOAD_WATCH_MS = 8000;
const LOAD_WATCH_OUTSIDE_MS = 30000;

async function playAt(position, skipped = 0, direction = 1, options = {}) {
    if (position < 0 || position >= player.queue.length) return false;
    const why = playWhy || options.why || "";
    playWhy = "";
    if (typeof journal === "function") {
        const before = player.queue[player.index];
        journal("player:play", {
            why, pos: position, skipped, dir: direction,
            from: before ? before.path : "",
            fromAt: Number.isFinite(player.audio.currentTime) ? +player.audio.currentTime.toFixed(1) : null,
            mode: player.queueMode, shuffle: player.shuffle || "",
            startAt: options.startAt || 0, paused: Boolean(options.paused),
            mix: typeof mix === "object" && mix.run ? mix.run.phase : "",
        }, player.queue[position] ? player.queue[position].path : "");
    }
    if (typeof mixCancel === "function") mixCancel(null, false);
    reportPlay(false);

    /* Номер включения. Пока ждём ссылку или play(), человек мог нажать
     * «дальше» ещё раз — тогда этот запуск устарел и не должен ни играть,
     * ни пропускать, ни рисовать. */
    const generation = ++player.generation;
    if (options.held) player.heldFor = generation;  // «играть» её по-прежнему снимает
    /* Место, с которого просили, — до успеха: не пришла ссылка (туннель ещё
     * спит) — «Повторить» и сохранённая очередь не начнут трек с начала. */
    player.resumeAt = options.startAt || 0;
    player.index = position;
    player.switching = true;
    player.reported = false;
    player.started = false;
    player.mixAdopted = false;
    const track = player.queue[position];
    labelPlaying(track);
    /* Название и строка в списках — сразу, а не когда трек загрузится. Тест на айфоне 24.10:
     * ссылка шла около секунды, всё это время в мини-плеере висел прежний
     * трек, и второй свайп «назад» увёл ещё на один трек — человек видел,
     * что его перескочило. */
    renderPlayer();
    movePlayingRow();
    /* Граф звука просыпается не сразу: будим, пока идёт ссылка, — тогда трек
     * с первой ноты звучит через него (поправка под наушники, eq.js). */
    if (!options.paused && typeof mixContext === "function") mixContext();
    /* Прежний трек замолкает сразу, а не когда придёт ссылка на новый: иначе
     * при медленном ответе он играл под новым названием. Громкостью, не
     * паузой — пауза на айфоне с погашенным экраном отнимает право на play()
     * (см. prefetchNextStream). fadeTick держит тишину, пока switching. */
    if (player.volumeAdjustable && player.fadeLevel !== 0) {
        player.fadeLevel = 0;
        applyVolume();
    }

    let url;
    let gain;
    const asked = performance.now();
    const askedAt = Date.now();
    let prefetched = false;
    try {
        const ready = takePrefetched(track);
        prefetched = Boolean(ready);
        const stream = ready || await streamUrlFor(track.path).finally(() => {
            // Дольше своего предела — страница спала в кармане: трек готов, но не звучит.
            if (generation === player.generation && Date.now() - askedAt > LINK_LATE_MS) player.heldFor = generation;
        });
        url = stream.url;
        gain = stream.gain;
    } catch (e) {
        if (typeof journal === "function") {
            journal("player:url-failed", { message: e.message, status: e.status || 0, unreachable: Boolean(e.unreachable),
                ms: Math.round(performance.now() - asked), stale: generation !== player.generation }, track.path);
        }
        if (generation !== player.generation) return false;
        /* Трек заменили, пока он ждал в очереди (сохранённой на телефоне — хоть
         * неделю назад): тот же трек под новым путём во всей очереди, и играем
         * его, а не пропускаем как пропавший. */
        if (e.replacedBy && e.replacedBy !== track.path) {
            const old = track.path;
            for (const entry of player.queue) if (entry.path === old) entry.path = e.replacedBy;
            saveQueueSoon();
            return playAt(position, skipped, direction, { ...options, ...heldOptions(generation, options) });
        }
        /* Трек со стороны не успел или не смог скачаться. Тишина вместо
         * музыки хуже, чем пропуск: играем соседний, а этот просим докачать
         * — вдруг к нему ещё вернутся. Счётчик не даёт кружить по очереди,
         * в которой не скачалось ничего. */
        /* Без сети то же с нескачанным треком: играем следующий скачанный.
         * «Без сети» — это и сервер, до которого не достучаться при живой
         * связи (Tailscale выключен, компьютер спит): navigator.onLine тогда
         * true, а на айфоне ему и вовсе нельзя верить. */
        const offlineMiss = (!navigator.onLine || e.unreachable) && !isDownloaded(track.path);
        /* Файла больше нет (удалён или заменён на ноутбуке, пока трек ждал в
         * очереди) — тоже пропуск: раньше на нём вставала вся очередь. */
        const gone = e.status === 404;
        /* 404 трека со стороны — «ещё не скачан», а не «пропал»: раньше плеер
         * перебирал так всю «Подборку недели» за секунды и вставал (24.12). */
        if (gone && isOutside(track)) return skipToReady(track, generation, skipped, direction, options);
        /* Нет ничего подряд — значит, нет фонотеки (диск не подключён), а не
         * треков: не перебирать всю подборку по одному запросу. */
        const tooManyGone = gone && skipped >= GONE_SKIPS_MAX;
        if ((isOutside(track) || offlineMiss || gone) && !tooManyGone && skipped < player.queue.length) {
            if (isOutside(track)) requestOutside([outsideKey(track)]);
            const next = stepInOrder(direction);
            if (next >= 0 && next !== position) {
                const played = await playAt(next, skipped + 1, direction, heldOptions(generation, options));
                if (played) {
                    const name = trackNames(track).title;
                    setPlayerNote(offlineMiss ? `Нет сети: «${name}» не скачан — пропущен`
                        : gone ? `«${name}» нет в фонотеке — пропущен`
                            : `«${name}» пока недоступен — пропущен`);
                }
                return played;
            }
        }
        stopOnFailed(options);
        if (tooManyGone) setPlayerNote(`Подряд ${tracksWord(skipped + 1)} нет в фонотеке — остановлено`);
        else setPlayerNoteAction(humanError(e), "Повторить", () => { if (generation === player.generation) togglePlay(); });
        return false;
    }
    if (generation !== player.generation) return false;
    /* Пока ждали ссылку, нажали «пауза» — трек готов, но не звучит. */
    if (player.heldFor === generation) options = { ...options, paused: true };
    // Only now: an older, slower call must not leave its gain on this track.
    player.trackGain = gain;
    player.boost = boostAt(track.path, options.startAt || 0);
    try {
        /* Новый трек начинается с нуля: если есть переход — из тишины. Ставим
         * это до src: смену трека браузер отмечает timeupdate сам, но только
         * если позиция была не нулевой, — первое включение прозвучало бы на
         * прежней громкости до первого timeupdate. */
        const midway = options.startAt > 0;
        player.fadeLevel = player.fadeSeconds > 0 && !midway ? 0 : 1;
        player.mixAdopted = midway;  // начало уже прозвучало — выход из тишины не нужен
        /* «Как диджей»: элемент — в граф Web Audio до того, как зазвучит. */
        if (typeof mixAttach === "function" && graphEnabled()) mixAttach(player.audio);
        applyVolume();
        player.audio.src = url;
        player.switching = false;
        if (midway) player.audio.currentTime = options.startAt;
        if (typeof journal === "function") {
            journal("player:src", { url: Math.round(performance.now() - asked), prefetched,
                offline: url.includes("sig=offline"), el: player.audio.dataset.journal || "" }, track.path);
        }
        if (!options.paused) watchLoad(generation, track, url, options);
        if (!options.paused) await player.audio.play();
    } catch (e) {
        player.switching = false;  // и на сбое до src: иначе флаг застрял бы навсегда
        if (generation !== player.generation) return false;
        /* AbortError — это не сбой трека: play() прервала пауза, нажатая, пока
         * трек грузился. Трек всё равно текущий — очередь должна это знать. */
        if (e.name === "AbortError") {
            movePlayingRow();
            renderQueuePanel();
            prefetchOutside();
            return false;
        }
        /* Айфон отказал в play() (NotAllowedError: от нажатия до запуска прошло
         * слишком много — умное перемешивание, радио). Трек уже текущий, и
         * полоса плеера с кнопкой «играть» должна появиться — иначе записка
         * пишется в скрытый плеер, и не видно ничего. */
        renderPlayer();
        movePlayingRow();
        renderQueuePanel();
        setPlayerNote(e.name === "NotAllowedError" ? "Нажмите «играть» — телефон не дал включить само" : humanError(e));
        return false;
    }
    if (generation !== player.generation) return false;
    trackStarted();
    return true;
}

/* Сторож загрузки: трек выбран, ссылка поставлена, а элемент за LOAD_WATCH_MS
 * не получил ни кадра — значит, он застрял (см. freshDeck). Тогда — свежий
 * элемент и ссылка мимо service worker (fresh=1 sw.js пропускает): застревал,
 * судя по журналу службы, сам запрос звука — до сервера он не доходил.
 * Скачанный трек (sig=offline) играет только через worker — ему без обхода.
 *
 * Страница скрыта (айфон в кармане) — свежий элемент нельзя: iOS не даёт
 * включить в фоне элемент, который ещё не играл (12.12.2026 трижды
 * NotAllowedError — музыка стояла до разблокировки). Тогда ссылка ставится
 * заново тому же элементу, а свежий — когда страницу откроют, если трек так и
 * не пошёл. */
function watchLoad(generation, track, url, options) {
    const el = player.audio;
    /* Новое со стороны сервер сначала скачивает (до ~20 с) — ему дольше. */
    const wait = isOutside(track) ? LOAD_WATCH_OUTSIDE_MS : LOAD_WATCH_MS;
    const retryUrl = url.includes("sig=offline") ? url : url + "&fresh=1";
    /* Всё ещё ждём именно этот трек на этом элементе, и он не пошёл. */
    const stuck = (on) => generation === player.generation && player.audio === on
        && on.readyState < 2 && !on.paused && !player.started;
    const report = (e, same) => {
        /* Повтор в фоне сменился свежим элементом — его play() прерван нами. */
        if (same && e.name === "AbortError" && player.audio !== el) return;
        if (typeof journal === "function") {
            journal("player:load-retry-failed", { name: e.name, message: e.message, same }, track.path);
        }
        renderPlayer();
    };
    const fresh = () => {
        const next = freshDeck(el);
        if (typeof mixAttach === "function" && graphEnabled()) mixAttach(next);
        applyVolume();
        next.src = retryUrl;
        if (options.startAt > 0) next.currentTime = options.startAt;
        healedAt = Date.now();
        next.play().then(() => {
            if (generation === player.generation && player.audio === next) trackStarted();
        }).catch((e) => report(e, false));
    };
    const setAt = Date.now();
    setTimeout(() => {
        /* На паузе — человек сам остановил; уже играл — это не «не пошёл», а
         * подвисание посреди трека, его ведёт watchForStall (ревью 02.12.2026:
         * иначе сторож включал музыку после паузы и начинал трек с нуля). */
        if (!stuck(el) || overslept(wait + SILENT_OPEN_MS, setAt)) return;
        const hidden = document.hidden;
        const state = typeof journalAudioState === "function" ? journalAudioState(el) : {};
        if (typeof journal === "function") journal("player:load-stuck", { ...state, hidden }, track.path);
        playerEvent("load-stuck", `rs=${el.readyState} ns=${el.networkState}${hidden ? " (фон)" : ""}`);
        if (!hidden) { fresh(); return; }
        el.src = retryUrl;
        if (options.startAt > 0) el.currentTime = options.startAt;
        healedAt = Date.now();
        el.play().then(() => {
            if (generation === player.generation && player.audio === el) trackStarted();
        }).catch((e) => report(e, true));
        const onShow = () => {
            if (document.hidden) return;
            document.removeEventListener("visibilitychange", onShow);
            if (stuck(el)) fresh();
        };
        document.addEventListener("visibilitychange", onShow);
    }, wait);
}

/* Всё, что следует за сменой трека, — и после playAt, и после перехода «как
 * диджей», где следующий трек уже играет (mix.js). */
function trackStarted() {
    loadLevels();
    renderPlayer();
    movePlayingRow();
    renderQueuePanel();
    prefetchOutside();
    extendSmartQueue();
    extendRadio();
    prefetchNextStream();
    prefetchNextArtwork();
}

/* Чем помечать прослушивание включённого трека: какой была очередь — иначе
 * переключение режима посреди трека приписывало его не той. Добавленное руками —
 * «manual» в любой: такое пропускают реже, и оно приукрасило бы умную или
 * обычную. И сверка с колодой, если пора. Зовут playAt и mixAdopt. */
function labelPlaying(track) {
    player.playingMode = track && track.queued ? "manual" : player.queueMode;
    player.playingDeck = player.deck && player.deck.key && track && !track.queued
        ? { key: player.deck.key, round: player.deck.round } : null;
    if (player.playingDeck) deckTick();
}

/* «Пауза», нажатая, пока трек грузился, держится и на том, что встал вместо него. */
function heldOptions(generation, options) {
    return { paused: options.paused, held: player.heldFor === generation };
}

/* Включённый трек со стороны ещё не скачан: сразу к ближайшему по маршруту,
 * который можно играть, — свой или уже скачанный. Нет такого — остановиться и
 * сказать об этом: перебор остальных только жёг просьбы скачать. */
async function skipToReady(track, generation, skipped, direction, options) {
    requestOutside([outsideKey(track)]);
    const step = direction < 0 ? -1 : 1;
    const ahead = [];
    for (let at = player.order.indexOf(player.index) + step; at >= 0 && at < player.order.length; at += step) {
        ahead.push(at);
    }
    const entry = at => player.queue[player.order[at]];
    const own = outsideKey(track);
    // Сервер отвечает не больше чем о пятидесяти за раз.
    const keys = [own, ...ahead.map(entry).filter(isOutside).slice(0, 49).map(outsideKey)];
    let states = {};
    const askedAt = Date.now();
    try {
        const r = await fetchWithin("/api/outside/status?keys=" + keys.join(","), { headers: headers() }, STREAM_URL_TIMEOUT_MS);
        if (r.ok) states = (await r.json()).status || {};
    } catch (e) { /* не узнать — остаются свои треки */ }
    if (generation !== player.generation) return false;
    if (Date.now() - askedAt > LINK_LATE_MS) player.heldFor = generation;  // страница спала
    const name = trackNames(track).title;
    const missing = states[own] === "failed";
    const why = missing ? "не нашёлся на YouTube"
        : states[own] === "later" ? "скачается позже: на этот час хватит" : "ещё скачивается";
    const found = ahead.find(at => entry(at) && (!isOutside(entry(at)) || states[outsideKey(entry(at))] === "ready"));
    if (found !== undefined && skipped < player.queue.length) {
        player.orderAt = found;
        const played = await playAt(player.order[found], skipped + 1, direction, heldOptions(generation, options));
        if (played) setPlayerNote(`«${name}» ${why} — пропущен`);
        return played;
    }
    stopOnFailed(options);
    if (missing) setPlayerNote(`«${name}» ${why}`);  // повтор не поможет
    else setPlayerNoteAction(`«${name}» ${why}`, "Повторить", () => { if (generation === player.generation) togglePlay(); });
    return false;
}

/* Трек не включился: прежний не должен звучать под новым названием — нажатие
 * «играть» включило бы его снова. Без источника togglePlay пробует этот трек. */
function stopOnFailed(options) {
    player.switching = false;
    player.resumeAt = options.startAt || 0;
    pauseWithoutSource("смена трека");
}

/* ---------------- Треки со стороны ----------------
 *
 * В умной очереди примерно каждый третий трек — не из фонотеки: его путь
 * начинается с «outside:», а файл сервер качает с YouTube во временный кэш.
 * Качать надо заранее — это секунд двадцать, — поэтому после каждого
 * включения плеер просит следующие два таких трека, пока играет текущий.
 */
const OUTSIDE_AHEAD = 2;

function isOutside(track) {
    return !!track && typeof track.path === "string" && track.path.startsWith("outside:");
}

/* Название и исполнитель — порознь, как их показывают: название крупно,
 * исполнитель под ним. Подборки до 20.10 отдавали одну строку «Артист -
 * Название» без артиста, и она же хранится в скачанном на телефоне и в
 * отложенных правках — её делим по первому « - ». */
function trackNames(track) {
    const title = (track && (track.title || track.path)) || "";
    const artist = (track && track.artist) || "";
    if (artist) return { title, artist };
    const dash = title.indexOf(" - ");
    return dash > 0 ? { title: title.slice(dash + 3), artist: title.slice(0, dash) } : { title, artist: "" };
}

function outsideKey(track) {
    return track.path.slice("outside:".length);
}

function requestOutside(keys) {
    if (!keys.length) return;
    fetch("/api/outside/prefetch", {
        method: "POST",
        headers: { ...headers(), "Content-Type": "application/json" },
        body: JSON.stringify({ keys }),
    }).catch(() => { /* не скачается — плеер его пропустит */ });
}

function prefetchOutside() {
    const route = player.order.length ? player.order : player.queue.map((_, i) => i);
    const keys = [];
    for (let i = route.indexOf(player.index) + 1; i < route.length && keys.length < OUTSIDE_AHEAD; i += 1) {
        const track = player.queue[route[i]];
        if (isOutside(track)) keys.push(outsideKey(track));
    }
    requestOutside(keys);
}

/* «В фонотеку»: скачанный трек уходит в обычный импорт — с тегами и обложкой.
 * До этого он живёт во временном кэше и через месяц без
 * прослушиваний исчезнет сам. Состояние помнит сама строка очереди. */
async function keepOutside(track) {
    if (!isOutside(track) || track.kept) return;
    track.kept = "saving";
    renderKeepButton();
    try {
        const r = await fetch(`/api/outside/${outsideKey(track)}/keep`, {
            method: "POST",
            headers: headers(),
        });
        const data = await r.json().catch(() => ({}));
        if (r.status === 409) {
            /* Не скачан. Сервер уже попросил его скачать; «не нашёлся» —
             * другое дело, его на YouTube нет, и ждать нечего. */
            track.kept = undefined;
            setPlayerNote(data.status === "failed"
                ? `«${track.title}» не нашёлся на YouTube — добавить нельзя`
                : data.status === "unknown"
                    ? `«${track.title}» уже убран из кэша — перемешай заново`
                    : "Трек ещё качается — нажми «+» через полминуты");
        } else if (!r.ok) {
            throw new Error(data.detail || ("Ошибка " + r.status));
        } else {
            track.kept = data.why === "have" ? "have" : "queued";
            setPlayerNote(track.kept === "have" ? `«${track.title}» уже в фонотеке` : `«${track.title}» добавляется в фонотеку`);
            if (track.kept === "queued") watchKeep(data.task, track);
        }
    } catch (e) {
        track.kept = undefined;
        setPlayerNote(humanError(e));
    }
    renderKeepButton();
    renderQueuePanel();
}

/* «Добавляется» — пока это правда: чем кончилось, говорит задача. */
async function watchKeep(tid, track) {
    const task = tid ? await finishedTask(tid) : null;
    track.kept = task && task.status === "done" ? "have" : undefined;  // не дождались — спросят снова
    if (task) setPlayerNote(task.status === "done" ? `«${track.title}» — в фонотеке`
        : `«${track.title}» не добавился: ${humanError(task.error || "ошибка загрузки")}`);
    renderKeepButton();
    renderQueuePanel();
    saveQueueSoon();
}

function keepLabel(track) {
    return { have: "Уже в фонотеке", queued: "Добавляется в фонотеку", saving: "Добавляю…" }[track.kept] || "♥ В фонотеку";
}

/* Кнопки в панели плеера — только пока играет трек со стороны. */
function renderKeepButton() {
    const button = document.getElementById("playerKeep");
    const ban = document.getElementById("playerBan");
    if (!button) return;
    const track = player.queue[player.index];
    button.hidden = !isOutside(track);
    if (ban) ban.hidden = button.hidden;
    const tag = document.getElementById("playerOutsideTag");
    if (tag) tag.hidden = button.hidden;
    if (button.hidden) return;
    const done = track.kept === "queued" || track.kept === "have";
    button.classList.toggle("is-on", done);
    button.disabled = Boolean(track.kept);
    button.textContent = keepLabel(track);
    if (ban) ban.disabled = track.banned === true || done;
}

function keepCurrent() {
    keepOutside(player.queue[player.index]);
}

/* «Не предлагать»: сервер запоминает трек и больше его не подмешивает
 * (ни в умное, ни в радио), а сейчас играет следующий. */
async function banCurrent() {
    const track = player.queue[player.index];
    if (!isOutside(track) || track.banned) return;
    track.banned = true;
    renderKeepButton();
    try {
        const r = await fetch(`/api/outside/${outsideKey(track)}/ban`, { method: "POST", headers: headers() });
        if (!r.ok) throw new Error("Ошибка " + r.status);
    } catch (e) {
        track.banned = false;
        renderKeepButton();
        setPlayerNote("Не запомнилось — нет связи со службой");
        return;
    }
    /* Копии того же трека дальше в очереди — тоже прочь. */
    const key = outsideKey(track);
    const copy = (i) => i !== player.index && isOutside(player.queue[i]) && outsideKey(player.queue[i]) === key;
    /* В dropped — иначе новый круг или «Перемешать заново» вернули бы их. */
    player.queue.forEach((t, i) => { if (copy(i)) player.dropped.add(i); });
    player.order = player.order.filter(i => !copy(i));
    player.orderAt = player.order.indexOf(player.index);
    saveQueueSoon();
    if (player.queue[player.index] === track) nextTrack("ban");
    renderQueuePanel();
    setPlayerNote(`«${trackNames(track).title}» больше не будет предлагаться`);
}

/* ---------------- Порядок обхода, перемешивание и повтор ---------------- */

/* Очередь заменили целиком: маршрут, убранное и номер — про прежнюю. */
function newQueue(queue) {
    player.queue = queue;
    player.order = [];
    player.orderAt = -1;
    player.dropped = new Set();
    player.queueEpoch += 1;
    /* Записка про умную очередь («33 ваших + 17 новых») — про ту очередь;
     * включили другое — она стирается (аудит 19.11, п. 3). */
    if (shuffleNoteFor && shuffleNoteFor.epoch !== player.queueEpoch) {
        if (shuffleNoteFor.el.textContent === shuffleNoteFor.text) shuffleNoteFor.el.textContent = "";
        shuffleNoteFor = null;
    }
}

/* Записка под кнопкой «Перемешать»: где и для какой очереди. */
let shuffleNoteFor = null;

/* Что в умной очереди, словами (аудит 19.11, п. 3): сколько своих, сколько
 * не из фонотеки и каким движком собрано. Было «Артистов 30, новых 17» —
 * что значит «новых» и из скольки, не говорилось. */
function smartSummary(data) {
    const queue = Array.isArray(data.queue) ? data.queue : [];
    const fresh = queue.filter(t => isOutside(t)).length;
    const near = queue.filter(t => !isOutside(t) && t.outside).length;
    const engine = data.engine === "sonic" ? " по звуку" : data.engine === "classic" ? " по темпу" : "";
    let text = `Умная очередь${engine}: ${queue.length - fresh} ваших`;
    if (near) text += ` (${near} не из этой подборки)`;
    if (fresh) text += ` + ${fresh} не из фонотеки. Понравится — «в фонотеку» у трека`;
    return text;
}

/* Добавленные руками («Играть следующим», «В очередь»), ещё не сыгранные, —
 * в том порядке, в каком стоят в маршруте. */
function queuedAhead() {
    const at = player.order.indexOf(player.index);
    if (at < 0) return [];
    return player.order.slice(at + 1).filter(i => player.queue[i] && player.queue[i].queued);
}

/* Маршрут заново. Убранное руками в него не возвращается, добавленное
 * руками и ещё не сыгранное идёт сразу за играющим — включить или выключить
 * перемешивание не значит отменить свои правки очереди. */
function buildOrder(startIndex) {
    player.nextRound = null;
    const n = player.queue.length;
    const ahead = queuedAhead().filter(i => i !== startIndex);
    const aside = new Set(ahead);
    /* Подмешанное колодой (mixed) — только пока играет колода: выключили
     * перемешивание — после подборки не идут десятки треков не из неё. */
    const straight = Array.from({ length: n }, (_, i) => i)
        .filter(i => i === startIndex || (!player.dropped.has(i) && !aside.has(i)
            && !(player.queue[i] && player.queue[i].mixed && !player.deck)));
    /* Умное перемешивание переставляет саму очередь (на сервере), а маршрут
     * по ней прямой; тасуется маршрут только при обычном. */
    if (player.shuffle !== "plain") {
        const at = straight.indexOf(startIndex);
        player.order = at >= 0 ? [...straight.slice(0, at + 1), ...ahead, ...straight.slice(at + 1)] : [...ahead, ...straight];
        player.orderAt = at >= 0 ? at : -1;
        return;
    }
    /* Колода: порядок дал сервер (несыгранное этого круга), играющий —
     * первым. Чего в колоде нет (сыграно в этом круге или занято другим
     * устройством), в маршрут не идёт. */
    if (player.deck && Array.isArray(player.deck.order)) {
        const skip = new Set([startIndex, ...ahead, ...deckHeldBack(player.deck)]);
        const rest = deckIndices(player.deck.order, skip);
        player.order = startIndex >= 0 ? [startIndex, ...ahead, ...rest] : [...ahead, ...rest];
        player.orderAt = startIndex >= 0 ? 0 : -1;
        return;
    }
    /* Играющий трек остаётся первым: включать перемешивание не значит
     * перебивать то, что сейчас звучит. Остальные тасуются по Фишеру—Йетсу. */
    const rest = straight.filter(i => i !== startIndex);
    for (let i = rest.length - 1; i > 0; i -= 1) {
        const j = Math.floor(Math.random() * (i + 1));
        [rest[i], rest[j]] = [rest[j], rest[i]];
    }
    player.order = startIndex >= 0 ? [startIndex, ...ahead, ...rest] : [...ahead, ...rest];
    player.orderAt = startIndex >= 0 ? 0 : -1;
}

function stepInOrder(delta) {
    if (!player.order.length) return -1;
    let at = player.orderAt;
    /* Позиция могла разъехаться, если очередь меняли снаружи. */
    if (at < 0 || player.order[at] !== player.index) {
        at = player.order.indexOf(player.index);
    }
    const next = at + delta;
    if (next >= 0 && next < player.order.length) {
        player.orderAt = next;
        return player.order[next];
    }
    if (delta > 0 && deckContinues()) {
        /* Новый круг колоды — без «Повтора»: колода и есть бесконечный круг. */
        player.order = nextRound();
        player.nextRound = null;
        player.deck.round += 1;
        player.deck.order = player.order.map(i => player.queue[i].path);
        player.deck.next = null;
        player.deck.passed = new Set();
        player.deck.skippedOnce = new Set();
        player.deck.moved = new Set();
        player.deck.left = null;  // узнаем на сверке — она на следующем треке
        player.deck.sinceSync = DECK_SYNC_EVERY;
        player.orderAt = 0;
        saveQueueSoon();
        return player.order[0];
    }
    if (player.repeat === "all" && player.order.length) {
        if (delta > 0 && player.shuffle === "plain") {
            player.order = nextRound();
            player.nextRound = null;
            saveQueueSoon();
        }
        player.orderAt = delta > 0 ? 0 : player.order.length - 1;
        return player.order[player.orderAt];
    }
    return -1;
}

/* Кнопка перемешивания. Выключено — нажатие спрашивает, какое: обычное
 * (тот же список вперемешку) или умное (похожее рядом; новое — по выключателю
 * «Подмешивать новое»). Включено — нажатие выключает. */
function toggleShuffle() {
    const button = document.getElementById("playerShuffle");
    if (player.shuffle) {
        closeTrackMenu();
        setShuffle(false);
        return;
    }
    if (player.queueMode === "smart") {
        closeTrackMenu();
        smartQueueToOrder();
        return;
    }
    openShuffleMenu(button);
}

/* Умная очередь, собранная сервером, — обратно по порядку: исходный набор
 * (подборка, фонотека, альбом), если он известен, иначе та же очередь
 * прямо. Играющий трек не прерывается. */
function smartQueueToOrder() {
    player.smartTicket += 1;
    const saved = player.beforeSmart;
    restoreBeforeSmart();
    if (!saved && shuffleNoteFor) {
        /* newQueue не звали — записку про умную очередь стереть самим. */
        if (shuffleNoteFor.el.textContent === shuffleNoteFor.text) shuffleNoteFor.el.textContent = "";
        shuffleNoteFor = null;
    }
    renderPlayerModes();
    renderQueuePanel();
    setPlayerNote("По порядку");
}

function openShuffleMenu(button) {
    const wasMine = openMenu && openMenu.button === button;
    closeTrackMenu();
    if (wasMine || !button) return;

    const menu = document.createElement("div");
    menu.className = "row-menu more-menu shuffle-menu";
    menu.setAttribute("role", "menu");
    const item = (label, hint, mode) => {
        const b = document.createElement("button");
        b.className = "row-menu-item";
        b.setAttribute("role", "menuitem");
        const name = document.createElement("span");
        name.textContent = label;
        const small = document.createElement("small");
        small.textContent = hint;
        b.append(name, small);
        b.onclick = () => { closeTrackMenu(); setShuffle(mode); };
        return b;
    };
    menu.append(
        item("Обычное", "тот же список вперемешку", "plain"),
        item("Умное", smartHint(), "smart"),
    );
    appendMixChoice(menu);
    document.body.appendChild(menu);

    /* Панель плеера внизу — меню встаёт над кнопкой и не вылезает за край. */
    const box = button.getBoundingClientRect();
    const width = menu.offsetWidth;
    menu.style.left = Math.round(Math.max(8, Math.min(box.left, window.innerWidth - width - 8))) + "px";
    /* top сбрасывается: у .row-menu он задан для меню строки и перебил бы низ. */
    menu.style.top = "auto";
    menu.style.bottom = Math.round(window.innerHeight - box.top + 6) + "px";
    /* Не выше места над кнопкой: в окне ноутбука (603 точки) меню с пятью
     * переключателями уходило верхом за край, и «Обычное» было не нажать.
     * Не помещается — листается внутри (overflow у .more-menu). */
    menu.style.maxHeight = Math.max(box.top - 6 - menuCeiling(), 160) + "px";

    button.setAttribute("aria-expanded", "true");
    openMenu = { menu, button };
    document.addEventListener("keydown", menuKeydown, true);
    document.addEventListener("pointerdown", menuPointerDown, true);
    menu.querySelector(".row-menu-item").focus();
}

/* «Подмешивать новое» в умное перемешивание и радио: выкл, мало (≈1/6),
 * треть (как было до 19.11.2026). Настройка хранится на сервере — общая для
 * ноутбука и телефона; меню перемешивания её показывает и меняет. */
const MIX_LEVELS = [["off", "выкл"], ["few", "мало"], ["on", "треть"]];
let outsideMix = "off";

function smartHint() {
    return outsideMix === "on" ? "похожее рядом, примерно треть — не из фонотеки"
        : outsideMix === "few" ? "похожее рядом, немного не из фонотеки"
            : "похожее рядом, только своё";
}

/* Какое умное играет: по звучанию (с 19.11.2026) или старое, по темпу.
 * Тоже на сервере; меню показывает рядом с «Подмешивать новое». */
const ENGINE_CHOICES = [["sonic", "по звуку"], ["classic", "по темпу"]];
let smartEngine = "sonic";

/* Похожее из фонотеки в обычном перемешивании подборки: каждый пятый трек
 * (adder/deck.py, library_mix; по умолчанию вкл). Тоже на сервере. */
const LIBRARY_MIX_CHOICES = [["off", "выкл"], ["on", "вкл"]];
let libraryMix = "on";

/* Новое и давно не звучавшее — раньше в круге (adder/taste.py, fresh_boost).
 * Действует, когда круг собирается: «Новый круг» или следующий. */
let freshBoost = "on";

/* Порядок «как диджей» (adder/djorder.py, dj_order): соседи в круге — с лучшим
 * переходом. Как и freshBoost, действует, когда круг собирается. */
let djOrder = "on";

function renderMixChoice(menu) {
    for (const b of menu.querySelectorAll(".mix-choice-option[data-level]")) {
        b.setAttribute("aria-pressed", String(b.dataset.level === outsideMix));
    }
    for (const b of menu.querySelectorAll(".mix-choice-option[data-engine]")) {
        b.setAttribute("aria-pressed", String(b.dataset.engine === smartEngine));
    }
    for (const b of menu.querySelectorAll(".mix-choice-option[data-library]")) {
        b.setAttribute("aria-pressed", String(b.dataset.library === libraryMix));
    }
    for (const b of menu.querySelectorAll(".mix-choice-option[data-fresh]")) {
        b.setAttribute("aria-pressed", String(b.dataset.fresh === freshBoost));
    }
    for (const b of menu.querySelectorAll(".mix-choice-option[data-dj]")) {
        b.setAttribute("aria-pressed", String(b.dataset.dj === djOrder));
    }
    const hint = menu.querySelector(".smart-hint");
    if (hint) hint.textContent = smartHint();
}

function appendMixChoice(menu) {
    menu.appendChild(choiceRow("Похожее из фонотеки", LIBRARY_MIX_CHOICES, "library", (value) => setLibraryMix(value, menu)));
    menu.appendChild(choiceRow("Новое и давнее раньше", LIBRARY_MIX_CHOICES, "fresh", (value) => setFreshBoost(value, menu)));
    menu.appendChild(choiceRow("Порядок как диджей", LIBRARY_MIX_CHOICES, "dj", (value) => setDjOrder(value, menu)));
    menu.appendChild(choiceRow("Подмешивать новое", MIX_LEVELS, "level", (level) => setOutsideMix(level, menu)));
    menu.appendChild(choiceRow("Умное", ENGINE_CHOICES, "engine", (engine) => setSmartEngine(engine, menu)));
    /* Подпись «Умное» — та, что про подмес. */
    const smart = [...menu.querySelectorAll(".row-menu-item")].find(b => b.firstChild && b.firstChild.textContent === "Умное");
    const small = smart && smart.querySelector("small");
    if (small) small.classList.add("smart-hint");
    renderMixChoice(menu);
    /* Сохранённое на сервере могло смениться на другом устройстве. */
    loadOutsideMix().then(() => { if (menu.isConnected) renderMixChoice(menu); });
}

function choiceRow(title, choices, field, onPick) {
    const row = document.createElement("div");
    /* Два варианта («вкл/выкл», «по звуку/по темпу») — в одну строку с подписью. */
    row.className = choices.length === 2 ? "mix-choice is-pair" : "mix-choice";
    row.setAttribute("role", "group");
    row.setAttribute("aria-label", title);
    const label = document.createElement("span");
    label.className = "mix-choice-label";
    label.textContent = title;
    const options = document.createElement("div");
    options.className = "mix-choice-options";
    for (const [value, name] of choices) {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "mix-choice-option";
        b.dataset[field] = value;
        b.textContent = name;
        b.onclick = () => onPick(value);
        options.appendChild(b);
    }
    row.append(label, options);
    return row;
}

async function loadOutsideMix() {
    try {
        const r = await fetch("/api/settings", { headers: headers() });
        if (!r.ok) return;
        const data = await r.json();
        if (MIX_LEVELS.some(([level]) => level === data.outside_mix)) outsideMix = data.outside_mix;
        if (ENGINE_CHOICES.some(([engine]) => engine === data.smart_engine)) smartEngine = data.smart_engine;
        if (typeof data.library_mix === "boolean") libraryMix = data.library_mix ? "on" : "off";
        if (typeof data.fresh_boost === "boolean") freshBoost = data.fresh_boost ? "on" : "off";
        if (typeof data.dj_order === "boolean") djOrder = data.dj_order ? "on" : "off";
    } catch (e) { /* без сети — как было */ }
}

/* Настройки, которые действуют, когда круг собирается: «Новое и давнее
 * раньше» и «Порядок как диджей». Сам круг при переключении не трогается —
 * «Перемешать заново» при маленьком остатке начала бы новый. */
const deckChoiceCalls = {};
/* Последнее значение, которое сервер принял: откат — к нему, а не к
 * непринятому выбору предыдущего клика (ревью 12.12.2026). */
const deckChoiceSaved = {};

async function saveDeckChoice(field, label, value, was, apply, menu) {
    const call = (deckChoiceCalls[field] || 0) + 1;
    deckChoiceCalls[field] = call;
    if (!(field in deckChoiceSaved)) deckChoiceSaved[field] = was;
    apply(value);
    renderMixChoice(menu);
    try {
        const r = await fetch("/api/settings", {
            method: "PUT",
            headers: { ...headers(), "Content-Type": "application/json" },
            body: JSON.stringify({ [field]: value === "on" }),
        });
        if (!r.ok) throw new Error("Ошибка " + r.status);
        deckChoiceSaved[field] = value;
        if (call === deckChoiceCalls[field] && player.deck) {
            setPlayerNote(`«${label}» ${value === "on" ? "включится" : "выключится"} с «Перемешать заново» или нового круга`);
        }
    } catch (e) {
        if (call !== deckChoiceCalls[field]) return;
        apply(deckChoiceSaved[field]);
        if (menu.isConnected) renderMixChoice(menu);
        setPlayerNote(`Не сохранилось «${label}» — нет связи со службой`);
    }
}

function setFreshBoost(value, menu) {
    return saveDeckChoice("fresh_boost", "Новое и давнее раньше", value, freshBoost, v => { freshBoost = v; }, menu);
}

function setDjOrder(value, menu) {
    return saveDeckChoice("dj_order", "Порядок как диджей", value, djOrder, v => { djOrder = v; }, menu);
}

let libraryMixCall = 0;

async function setLibraryMix(value, menu) {
    const was = libraryMix;
    const call = ++libraryMixCall;
    libraryMix = value;
    renderMixChoice(menu);
    try {
        const r = await fetch("/api/settings", {
            method: "PUT",
            headers: { ...headers(), "Content-Type": "application/json" },
            body: JSON.stringify({ library_mix: value === "on" }),
        });
        if (!r.ok) throw new Error("Ошибка " + r.status);
        /* Играющая колода — сразу с подмесом или без. */
        if (call === libraryMixCall && player.deck) syncDeck();
    } catch (e) {
        if (call !== libraryMixCall) return;
        libraryMix = was;
        if (menu.isConnected) renderMixChoice(menu);
        setPlayerNote("Не сохранилось «Похожее из фонотеки» — нет связи со службой");
    }
}

let smartEngineCall = 0;

async function setSmartEngine(engine, menu) {
    const was = smartEngine;
    const call = ++smartEngineCall;
    smartEngine = engine;
    renderMixChoice(menu);
    try {
        const r = await fetch("/api/settings", {
            method: "PUT",
            headers: { ...headers(), "Content-Type": "application/json" },
            body: JSON.stringify({ smart_engine: engine }),
        });
        if (!r.ok) throw new Error("Ошибка " + r.status);
    } catch (e) {
        if (call !== smartEngineCall) return;
        smartEngine = was;
        if (menu.isConnected) renderMixChoice(menu);
        setPlayerNote("Не сохранилось, какое умное играет — нет связи со службой");
    }
}

let outsideMixCall = 0;

async function setOutsideMix(level, menu) {
    const was = outsideMix;
    const call = ++outsideMixCall;
    outsideMix = level;
    renderMixChoice(menu);
    try {
        const r = await fetch("/api/settings", {
            method: "PUT",
            headers: { ...headers(), "Content-Type": "application/json" },
            body: JSON.stringify({ outside_mix: level }),
        });
        if (!r.ok) throw new Error("Ошибка " + r.status);
    } catch (e) {
        if (call !== outsideMixCall) return;  // уже выбрали другое — не откатывать его
        outsideMix = was;
        if (menu.isConnected) renderMixChoice(menu);
        setPlayerNote("Не сохранилось «Подмешивать новое» — нет связи со службой");
    }
}

async function setShuffle(mode) {
    const was = player.shuffle;
    if (mode === "smart") {
        player.shuffle = "smart";
        player.deck = null;
        renderPlayerModes();
        const ok = await smartifyQueue();
        /* null — эту сборку уже сменила другая просьба: состояние не наше. */
        if (ok === false) player.shuffle = was;
    } else if (mode === "plain" && player.queueMode === "radio") {
        /* Радио идёт по порядку, который выбрал сервер, и не повторяет
         * последние пятьдесят — перемешанный маршрут вернул бы сыгранное. */
        setPlayerNote("Радио само выбирает порядок — перемешивать нечего");
        return;
    } else {
        /* Сборка, которая ещё идёт, больше не нужна. */
        player.smartTicket += 1;
        if (/^(Собираю|Умная очередь)/.test(document.getElementById("playerNote").textContent)) {
            setPlayerNote("");
        }
        player.shuffle = mode || false;
        player.deck = null;
        if (was === "smart" && !mode) restoreBeforeSmart();
        else buildOrder(player.index);
        /* Обычное у подборки или фонотеки — по колоде: пока сервер отвечает,
         * играет своё перемешивание, ответ поставит порядок колоды. */
        /* Не после умного: в умной очереди есть подмешанное не из набора, а
         * колода знает только набор — подмешанное выпало бы из маршрута. */
        if (mode === "plain" && was !== "smart" && deckable(player.queueSource)) startDeck(player.queueSource, true);
    }
    renderPlayerModes();
    renderQueuePanel();
}

/* Умно перемешать то, что сейчас в очереди: её треки из фонотеки — костяк,
 * между ними похожее, примерно треть — новое. Играющий трек не прерывается:
 * он становится первым в новой очереди. Прежняя очередь запоминается, чтобы
 * выключение вернуло её.
 *
 * Возвращает true — готово, false — не вышло (и режим надо вернуть), null —
 * пока ждали сервер, попросили другое, и этот ответ уже никому не нужен. */
async function smartifyQueue(base = null) {
    const ticket = ++player.smartTicket;
    const queueAtStart = base || player.queue;
    const epoch = player.queueEpoch;
    const own = queueAtStart.filter((t, i) => !isOutside(t) && !t.queued && !t.mixed && (base || !player.dropped.has(i)));
    const paths = [...new Set(own.map(t => t.path))];
    if (!paths.length) {
        setPlayerNote("В очереди нет треков из фонотеки — перемешивать нечего");
        return false;
    }
    setPlayerNote("Собираю умную очередь…");
    let data;
    try {
        data = await fetchSmartQueue(paths);
    } catch (e) {
        if (ticket !== player.smartTicket) return null;
        if (unreachableError(e)) return smartifyFromDownloads(ticket, epoch, paths);
        setPlayerNote("Умная очередь не собралась: " + humanError(e));
        return false;
    }
    /* Пока ждали, могли выключить, выбрать другое или включить другую
     * подборку. Нажатый «дальше» — не повод: берём то, что играет теперь. */
    const stillSmart = player.shuffle === "smart" || (!player.shuffle && player.queueMode === "smart");
    if (ticket !== player.smartTicket || !stillSmart || player.queueEpoch !== epoch) {
        return null;
    }
    const current = player.queue[player.index];
    const queued = queuedAhead().map(i => player.queue[i]);
    rememberBeforeSmart();
    const rest = (data.queue || []).filter(t => !current || t.path !== current.path);
    newQueue(current ? [current, ...rest] : rest);
    player.index = current ? 0 : -1;
    player.queueMode = "smart";
    /* Источник остаётся прежним: умная очередь — это та же подборка плюс
     * подмешанное. Свои треки «показать, откуда играет» ищет в подборке,
     * подмешанные из фонотеки (у них есть пометка outside) — в фонотеке. */
    buildOrder(player.index);
    insertQueued(queued, "queue");
    markPlayingRow();
    renderQueuePanel();
    prefetchOutside();
    setPlayerNote(smartSummary(data));
    return true;
}

/* Сервер не ответил: нет сети (TypeError), прокси без компьютера (502–504)
 * или ответа нет дольше SHUFFLE_TIMEOUT_MS (туннель к спящему компьютеру
 * может молчать). Тогда перемешивается скачанное. */
let SHUFFLE_TIMEOUT_MS = 30000;

function unreachableError(e) {
    return e instanceof TypeError || Boolean(e && e.unreachable) || (e && e.name === "AbortError");
}

async function fetchSmartQueue(paths) {
    const r = await fetchWithin("/api/shuffle/smart", {
        method: "POST",
        headers: { ...headers(), "Content-Type": "application/json" },
        body: JSON.stringify({
            paths,
            size: Math.min(200, Math.max(30, Math.round(paths.length * 1.5))),
        }),
    }, SHUFFLE_TIMEOUT_MS);
    const data = await r.json().catch(() => ({}));
    if (!r.ok) {
        const error = new Error(data.detail || ("Ошибка " + r.status));
        error.unreachable = unreachableStatus(r.status);
        throw error;
    }
    return data;
}

function shuffled(list) {
    for (let i = list.length - 1; i > 0; i -= 1) {
        const j = Math.floor(Math.random() * (i + 1));
        [list[i], list[j]] = [list[j], list[i]];
    }
    return list;
}

/* Без сети сервер не соберёт умную очередь, а подмешать новое неоткуда.
 * Тогда очередь — скачанное из неё вперемешку, и записка говорит это прямо.
 * Режим очереди «manual»: статистика сравнивает пропуски умного и обычного
 * перемешивания, а набор, выбранный руками (скачанное), пропускают реже — он
 * приукрасил бы любое из них. Выключение ✦ возвращает прежнюю очередь. */
async function smartifyFromDownloads(ticket, epoch, paths) {
    let tracks;
    try {
        tracks = await downloadedTracks(new Set(paths));
    } catch (e) {
        tracks = [];
    }
    if (ticket !== player.smartTicket || !(player.shuffle === "smart" || (!player.shuffle && player.queueMode === "smart"))
        || player.queueEpoch !== epoch) {
        return null;
    }
    if (!tracks.length) {
        setPlayerNote("Без сети, а из очереди ничего не скачано — перемешать нечего");
        return false;
    }
    const current = player.queue[player.index];
    const queued = queuedAhead().map(i => player.queue[i]);
    rememberBeforeSmart();
    const rest = shuffled(tracks.filter(t => !current || t.path !== current.path));
    newQueue(current ? [current, ...rest] : rest);
    player.index = current ? 0 : -1;
    player.queueMode = "manual";
    buildOrder(player.index);
    insertQueued(queued, "queue");
    markPlayingRow();
    renderQueuePanel();
    setPlayerNote(`Без сети — перемешал скачанное из очереди: ${player.queue.length}, новых нет`);
    return true;
}

/* То же для «Перемешать» на главной, у подборки, у альбома: без сети —
 * скачанное из этого набора. Состав подборки worker помнит. */
/* `ticket` — номер, взятый, когда просили перемешать: пока ждали сервер или
 * читали скачанное, могли включить другое — тогда не перебивать. */
async function shuffleDownloads(playlist, paths, say, ticket, askedAt) {
    let only = paths ? new Set(paths) : null;
    if (playlist) {
        try {
            const r = await fetch("/api/playlists/" + encodeURIComponent(playlist) + "/tracks", { headers: headers() });
            if (r.ok) only = new Set((withPendingEdit(await r.json()).entries || []).map(e => e.path));
        } catch (e) { /* состав не запомнен */ }
        if (!only) { say("Без сети, а состав подборки здесь не запомнен — перемешать нечего."); return; }
    }
    let tracks;
    try {
        tracks = shuffled(await downloadedTracks(only));
    } catch (e) {
        say("Без сети, а скачанное прочитать не вышло.");
        return;
    }
    if (ticket !== player.smartTicket) { say(""); return; }
    if (!tracks.length) { say("Без сети, а скачанного отсюда нет — играть нечего."); return; }
    /* «manual»: скачанное — набор, выбранный руками, его пропускают реже, и
     * сравнение пропусков умного с обычным он бы приукрасил. */
    playShuffled(tracks, playlist ? { kind: "playlist", name: playlist } : null, null, "manual", askedAt);
    say(`Без сети — перемешал скачанное: ${tracks.length}, новых нет`);
}

/* Обычное перемешивание — одно на все кнопки «Перемешать» (подборка,
 * фонотека, альбом, артист, настроение, скачанное без сети): набор целиком
 * в очередь, маршрут по нему тасует плеер, значок перемешивания горит и
 * выключается им же. Раньше подборка и фонотека брали очередь с сервера —
 * 50 треков из тысячи, и они крутились по кругу (разбор 19.11.2026).
 * Повторы строк подборки — один трек. Без сети — только скачанное. */
function playShuffled(tracks, source = null, say = null, mode = "plain", askedAt = Date.now()) {
    const seen = new Set();
    let list = (tracks || []).filter(t => t && t.path && !isOutside(t) && !seen.has(t.path) && seen.add(t.path));
    const cut = !navigator.onLine && offline.supported;
    if (cut) list = list.filter(t => isDownloaded(t.path));
    if (!list.length) {
        if (say) say(cut ? "Без сети, а скачанного отсюда нет — играть нечего." : "Нечего играть.");
        return false;
    }
    /* Подборка и фонотека — по общей колоде (adder/deck.py): продолжить с
     * того места, где остановились, на любом устройстве. Сервер не ответил —
     * тасует плеер, как раньше. Значок загорится с новой очередью. */
    if (!cut && mode === "plain" && deckable(source)) {
        playFromDeck(list, source, say, askedAt);
        return true;
    }
    player.shuffle = "plain";
    /* mode «plain» — как и прежнее перемешивание с сервера: по нему
     * /api/plays/stats сравнивает пропуски обычного и умного. */
    playQueue(list, Math.floor(Math.random() * list.length), mode, source, { askedAt });
    renderPlayerModes();
    if (say) say(cut ? `Без сети — перемешал скачанное: ${list.length}` : "");
    return true;
}

/* ---------------- Колода (adder/deck.py) ----------------
 *
 * Перестановка набора и курсор живут на сервере. Курсор двигают
 * прослушивания (reportPlay шлёт метку колоды и круга), не выдача; плеер
 * раз в несколько треков сверяет маршрут с колодой — так второе устройство
 * и прослушивания без сети не дают повторов. */
const DECK_SYNC_EVERY = 8;
/* Сколько недавно сыгранных не пускать вперёд, когда круг сменился. */
const DECK_RECENT = 50;
const DECK_SYNC_MS = 20 * 60 * 1000;
const DECK_TIMEOUT_MS = 8000;
/* Первый ответ ждём недолго: всё это время ничего не играет. Спящий
 * компьютер (Tailscale, navigator.onLine — true) — перемешивает плеер. */
const DECK_START_TIMEOUT_MS = 3000;

function deckable(source) {
    return Boolean(source && (source.kind === "library" || (source.kind === "playlist" && source.name)));
}

/* Номер этого браузера: два устройства не берут одни и те же ближайшие треки. */
let deckDeviceId = "";
function deckDevice() {
    if (deckDeviceId) return deckDeviceId;
    try { deckDeviceId = localStorage.getItem("deckDevice") || ""; } catch (e) { /* закрыто */ }
    if (!deckDeviceId) {
        deckDeviceId = Math.random().toString(36).slice(2, 12) + Date.now().toString(36);
        try { localStorage.setItem("deckDevice", deckDeviceId); } catch (e) { /* без памяти — на сессию */ }
    }
    return deckDeviceId;
}

/* Пути колоды → места в очереди. Добавленное руками и убранное — мимо. */
function deckIndices(paths, skip) {
    const at = new Map();
    player.queue.forEach((t, i) => {
        if (t && !t.queued && !player.dropped.has(i) && !at.has(t.path)) at.set(t.path, i);
    });
    const out = [];
    const seen = new Set(skip);
    for (const path of paths || []) {
        const i = at.get(path);
        if (i === undefined || seen.has(i)) continue;
        seen.add(i);
        out.push(i);
    }
    return out;
}

/* Места в очереди, которым не место в маршруте впереди: сыгранное здесь,
 * пропущенное в начале, пока сервер не подтвердил, что переставил его, и всё,
 * что ещё в отложенных (offline.js): сервер о нём не знает, и место трека в
 * его ответе — прежнее. */
function deckHeldBack(deck) {
    const waiting = [...deck.skippedOnce].filter(p => !deck.moved.has(p));
    return deckIndices([...deck.passed, ...waiting, ...pendingDeckPaths(deck.key, deck.round)], new Set());
}

/* Маршрут дошёл до конца круга, а следующий круг уже выдан сервером. */
function deckContinues() {
    const deck = player.deck;
    if (!(player.shuffle === "plain" && deck && Array.isArray(deck.next) && deck.next.length)) return false;
    /* Ни одного трека следующего круга в очереди (убраны) — дальше как без колоды. */
    return deckIndices(deck.next, new Set()).length > 0;
}

async function fetchDeck(action, deck, ms = DECK_TIMEOUT_MS) {
    const body = { playlist: deck.playlist, device: deckDevice() };
    if (deck.only) {
        body.paths = [...new Set(player.queue.filter(t => t && !t.queued && !t.mixed && !isOutside(t)).map(t => t.path))];
    }
    const r = await fetchWithin("/api/deck/" + action, {
        method: "POST",
        headers: { ...headers(), "Content-Type": "application/json" },
        body: JSON.stringify(body),
    }, ms);
    if (!r.ok) throw new Error("Колода: ошибка " + r.status);
    return r.json();
}

function newDeck(source, only) {
    return {
        key: "", playlist: source.kind === "playlist" ? source.name : "", only,
        round: 0, order: null, next: null, passed: new Set(), skippedOnce: new Set(), moved: new Set(),
        sinceSync: 0, syncedAt: 0,
    };
}

function takeDeckAnswer(deck, data) {
    deck.key = data.key;
    deck.round = data.round;
    deck.order = Array.isArray(data.order) ? data.order : [];
    deck.next = Array.isArray(data.next) && data.next.length ? data.next : null;
    /* Ранние пропуски, которые сервер уже переставил дальше по кругу. */
    deck.moved = new Set(Array.isArray(data.moved) ? data.moved : []);
    /* Похожее из фонотеки, подмешанное в ответ (adder/deck.py, library_mix). */
    deck.extra = Array.isArray(data.extra) ? data.extra.filter(e => e && typeof e.path === "string") : [];
    deck.left = Number.isInteger(data.left) ? data.left : null;
    deck.total = Number.isInteger(data.total) ? data.total : null;
    /* «Перемешать заново» сейчас начнёт новый круг: несыгранного мало. */
    deck.freshOnReshuffle = Boolean(data.fresh_on_reshuffle);
    deck.sinceSync = 0;
    deck.syncedAt = Date.now();
}

/* Подмешанные треки — в конец очереди (их место задаёт маршрут). Пометка
 * outside — как у умного: «не из подборки», «откуда играет» — фонотека. */
function deckExtraTracks(deck, have) {
    return (deck.extra || []).filter(e => !have.has(e.path)).map(e => ({ ...e, outside: true, mixed: true }));
}

function addDeckExtras(deck) {
    const add = deckExtraTracks(deck, new Set(player.queue.map(t => t && t.path)));
    if (add.length) player.queue = [...player.queue, ...add];
}

/* «Перемешать» у подборки или фонотеки: начать с курсора колоды. */
async function playFromDeck(list, source, say, askedAt = Date.now()) {
    const ticket = player.smartTicket;
    const deck = newDeck(source, false);
    if (say) say("Перемешиваю…");
    let data = null;
    try { data = await fetchDeck("take", deck, DECK_START_TIMEOUT_MS); } catch (e) { data = null; }
    if (ticket !== player.smartTicket) return;  // пока ждали, включили другое
    const tracks = list.map(t => t.path);
    const have = new Set(tracks);
    const waiting = new Set(data ? pendingDeckPaths(data.key, data.round) : []);
    const ready = data ? (data.order || []).filter(p => have.has(p)) : [];
    const first = ready.find(p => !waiting.has(p)) || ready[0];
    player.shuffle = "plain";
    if (!first) {
        playQueue(list, Math.floor(Math.random() * list.length), "plain", source, { askedAt });
        renderPlayerModes();
        if (say) say("");
        return;
    }
    takeDeckAnswer(deck, data);
    playQueue([...list, ...deckExtraTracks(deck, have)], tracks.indexOf(first), "plain", source, { deck, askedAt });
    renderPlayerModes();
    if (say) say("");
}

/* Кнопка перемешивания в плеере над подборкой или фонотекой: колода по
 * трекам очереди (only). */
async function startDeck(source, only) {
    const deck = newDeck(source, only);
    player.deck = deck;
    await syncDeck();
}

/* Сверить маршрут с колодой: сыгранное здесь и на других устройствах —
 * мимо, остальное — в порядке колоды. Играющий и добавленное руками стоят. */
async function syncDeck(action = "take") {
    const deck = player.deck;
    if (!deck) return false;
    const epoch = player.queueEpoch;
    deck.syncedAt = Date.now();
    let data;
    try { data = await fetchDeck(action, deck); } catch (e) { return false; }
    if (player.deck !== deck || player.queueEpoch !== epoch || player.shuffle !== "plain") return false;
    /* Плеер уже в новом круге, а сервер ещё не получил ни одного его
     * прослушивания: ответ про прошлый круг вернул бы сыгранное. */
    if (data.round === deck.round - 1) return false;
    /* Круг сменился без этого плеера (доиграло другое устройство, очередь
     * вернулась через дни, сервер закрыл круг досрочно или «Новый круг»):
     * сыгранное здесь в прошлом круге в новом — законно. */
    const newRound = data.round > deck.round;
    if (newRound) {
        deck.passed = new Set();
        deck.skippedOnce = new Set();
    }
    takeDeckAnswer(deck, data);
    addDeckExtras(deck);
    let at = player.orderAt;
    if (at < 0 || player.order[at] !== player.index) at = player.order.indexOf(player.index);
    const current = at >= 0 ? player.order[at] : -1;
    const head = at >= 0 ? player.order.slice(0, at + 1) : [];
    const ahead = queuedAhead();
    /* Пройденное здесь не возвращается — кроме раз пропущенного в начале:
     * его сервер поставил дальше, туда он и переезжает. Но только когда
     * сервер это подтвердил (deck.moved): пропуск и сверка уходят разом, и
     * ответ, собранный раньше пропуска, ставил трек на старое место — сразу
     * за играющим (журнал 12.12.2026). */
    const again = new Set(deckIndices([...deck.skippedOnce].filter(p => deck.moved.has(p)), new Set()));
    const skip = new Set([current, ...ahead, ...deckHeldBack(deck)]);
    /* В новом круге не держим всё пройденное — его могли быть тысячи, и
     * впереди остался бы хвост старого круга (ревью 12.12.2026); только
     * недавнее, чтобы оно не повторилось сразу. */
    const held = newRound ? head.slice(-DECK_RECENT) : head;
    for (const i of held) if (!again.has(i)) skip.add(i);
    const rest = deckIndices(deck.order, skip);
    const moved = new Set(rest);
    const kept = head.filter(i => i === current || !moved.has(i));
    player.order = [...kept, ...ahead, ...rest];
    player.orderAt = at >= 0 ? kept.length - 1 : -1;
    player.nextRound = null;
    /* Пропущено подряд — сервер поставил вперёд другое звучание (adder/deck.py). */
    if (data.steered) {
        setPlayerNote("Другое звучание — три пропуска подряд");
        if (typeof journal === "function") journal("deck:steered", { key: deck.key, round: deck.round });
    }
    saveQueueSoon();
    renderQueuePanel();
    return true;
}

/* Перед каждым треком из колоды: пора ли сверяться. */
function deckTick() {
    const deck = player.deck;
    if (!deck) return;
    deck.sinceSync += 1;
    const left = player.order.length - 1 - Math.max(player.orderAt, 0);
    if (deck.sinceSync >= DECK_SYNC_EVERY || Date.now() - deck.syncedAt > DECK_SYNC_MS || (left < 5 && !deck.next)) {
        deck.sinceSync = 0;
        syncDeck();
    }
}

/* Сервер отвечает? Только когда есть скачанное — иначе и выбирать не из
 * чего. navigator.onLine при спящем компьютере (Tailscale) — true. */
async function serverReachable() {
    try {
        const r = await fetchWithin("/health", {}, 4000);
        return !unreachableStatus(r.status);
    } catch (e) {
        return false;
    }
}

/* «Перемешать → Обычное» у подборки и фонотеки: весь набор, а сервер
 * недоступен или набора не узнать — скачанное, как раньше (shuffleDownloads). */
async function shuffleWhole(getTracks, playlist, say) {
    const ticket = player.smartTicket;
    const askedAt = Date.now();
    if (say) say("Перемешиваю…");
    const downloads = offline.supported && offline.paths.size > 0;
    const toDownloads = () => shuffleDownloads(playlist, null, say || (() => {}), ticket, askedAt);
    /* Сначала — отвечает ли сервер (4 с): список фонотеки без предела времени
     * висел бы минутами, пока компьютер спит. */
    const unreachable = !navigator.onLine || (downloads && !(await serverReachable()));
    if (ticket !== player.smartTicket) { if (say) say(""); return; }  // включили другое
    if (unreachable && downloads) { await toDownloads(); return; }
    let tracks = [];
    try {
        tracks = (await Promise.race([getTracks(), new Promise(ok => setTimeout(() => ok([]), 20000))])) || [];
    } catch (e) { tracks = []; }
    if (ticket !== player.smartTicket) { if (say) say(""); return; }
    if (!tracks.length && downloads) { await toDownloads(); return; }
    playShuffled(tracks, playlist ? { kind: "playlist", name: playlist } : { kind: "library" }, say, "plain", askedAt);
}

/* Умная очередь длиной не больше двухсот. Подборка бывает на тысячу — тогда,
 * подходя к концу, очередь дополняется новой порцией из той же подборки,
 * без треков, которые в ней уже есть. */
let extendingSmart = false;

async function extendSmartQueue() {
    const saved = player.beforeSmart;
    /* Очередь из скачанного (без сети) не умная — дополнять её умным незачем. */
    if (player.shuffle !== "smart" || player.queueMode !== "smart" || !saved || extendingSmart) return;
    const at = player.order.indexOf(player.index);
    if (at < 0 || player.order.length - at > 3) return;
    const have = new Set(player.queue.map(t => t.path));
    const paths = [...new Set(saved.queue.filter(t => !isOutside(t) && !have.has(t.path)).map(t => t.path))];
    if (!paths.length) return;
    const ticket = player.smartTicket;
    const epoch = player.queueEpoch;
    extendingSmart = true;
    try {
        const data = await fetchSmartQueue(paths);
        if (ticket !== player.smartTicket || player.queueEpoch !== epoch) return;
        const more = (data.queue || []).filter(t => !have.has(t.path));
        if (!more.length) return;
        /* В конец маршрута, а не buildOrder: тот стёр бы убранное и
         * переставленное руками. */
        const first = player.queue.length;
        player.queue = [...player.queue, ...more];
        player.order.push(...more.map((_, i) => first + i));
        renderQueuePanel();
        prefetchOutside();
        prefetchNextArtwork();  // следующий мог смениться, а trackStarted уже был
    } catch (e) {
        /* Не вышло — очередь просто кончится, как без дополнения. */
    } finally {
        extendingSmart = false;
    }
}

/* Выключили умное — вернуть очередь, какой она была, и с того места, где
 * были. Играющий трек не прерывается: был в прежней очереди — продолжаем с
 * него; это новый или подмешанный — он встаёт туда, где мы были, а после
 * него очередь идёт дальше. */
/* Очередь до умной сборки — без добавленного руками: оно переезжает
 * отдельно (insertQueued) и иначе вернулось бы дважды. */
function rememberBeforeSmart() {
    if (player.beforeSmart) return;
    const current = player.queue[player.index];
    const queue = player.queue.filter((t, i) => i === player.index || (!t.queued && !player.dropped.has(i)));
    player.beforeSmart = {
        queue,
        index: queue.indexOf(current),
        mode: player.queueMode,
        source: player.queueSource,
    };
}

function restoreBeforeSmart() {
    const saved = player.beforeSmart;
    player.beforeSmart = null;
    if (!saved) {
        /* Порядок неизвестен — очередь та же, но уже не «умная»: иначе ✦
         * горел бы по queueMode и после выключения. */
        if (player.queueMode === "smart") player.queueMode = "manual";
        buildOrder(player.index);
        return;
    }
    const current = player.queue[player.index];
    const queued = queuedAhead().map(i => player.queue[i]);
    let queue = saved.queue;
    let index = saved.index;
    if (current) {
        const same = queue[index] && queue[index].path === current.path;
        if (!same) {
            /* Ближайшая к прежнему месту копия: один файл бывает в подборке дважды. */
            let best = -1;
            queue.forEach((t, i) => {
                if (t.path === current.path && (best < 0 || Math.abs(i - saved.index) < Math.abs(best - saved.index))) best = i;
            });
            index = best;
        }
        if (index < 0) {
            queue = queue.slice();
            index = Math.max(saved.index, -1) + 1;
            queue.splice(index, 0, current);
        }
    }
    newQueue(queue);
    player.index = index;
    player.queueMode = saved.mode;
    player.queueSource = saved.source;
    buildOrder(index);
    insertQueued(queued, "queue");
    markPlayingRow();
    renderQueuePanel();
}

/* ---------------- Радио ----------------
 *
 * Очередь без конца от трека или артиста (adder/radio.py): сервер отдаёт
 * порцию по двадцать — сам артист, похожие на него и примерно каждый третий
 * трек со стороны, — а плеер просит следующую, когда в нынешней остаётся
 * меньше RADIO_AHEAD. С собой посылаются последние RADIO_RECENT треков: их в
 * порции не будет, а за последним из них порция продолжит по темпу.
 *
 * Источник очереди — {kind: "radio", seed}, где seed — {path} или {artist}:
 * с ним же просится каждая следующая порция.
 */
const RADIO_AHEAD = 5;
const RADIO_RECENT = 50;
/* Чья просьба о порции сейчас в пути: вторая, пока идёт первая, не нужна.
 * Не флаг, а метка — запуск нового радио не должен снимать чужую. */
let radioLoading = null;
/* Подпись говорит, что радио не собралось, — до первой пришедшей порции. */
let radioNoteFailed = false;

async function fetchRadio(seed, recent) {
    const r = await fetchWithin("/api/radio", {
        method: "POST",
        headers: { ...headers(), "Content-Type": "application/json" },
        body: JSON.stringify({ ...seed, recent: recent.slice(-RADIO_RECENT) }),
    }, SHUFFLE_TIMEOUT_MS);
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.detail || ("Ошибка " + r.status));
    return data;
}

/* `track` — радио от трека: он играет сразу, а порция встаёт за ним, когда
 * придёт. От артиста играть нечего, пока не придёт порция. */
async function startRadio(seed, track = null) {
    const source = { kind: "radio", seed };
    /* Порядок радио задаёт сервер — перемешивание поверх его бы ломало. Но
     * выключаем его только вместе с новой очередью: не собралось радио
     * артиста — прежняя очередь играет, как играла. */
    if (track) {
        offShuffleForRadio();
        playQueue([track], 0, "radio", source);
    } else {
        player.smartTicket += 1;
    }
    const ticket = player.smartTicket;
    const askedAt = Date.now();
    setPlayerNote("Собираю радио…");
    radioNoteFailed = false;
    const mine = {};
    radioLoading = mine;
    try {
        const data = await fetchRadio(seed, track ? [track.path] : []);
        if (ticket !== player.smartTicket) return;
        const queue = data.queue || [];
        if (!queue.length) {
            setPlayerNote("Для радио ничего не нашлось");
            return;
        }
        if (track) {
            player.queue = [...player.queue, ...queue];
            buildOrder(player.index);
            renderQueuePanel();
            prefetchOutside();
        } else {
            offShuffleForRadio();
            playQueue(queue, 0, "radio", source, { askedAt });
        }
        setPlayerNote(`Радио «${data.artist || seed.artist || ""}»`
            + (data.external ? `, новых ${data.external}` : ""));
    } catch (e) {
        if (ticket !== player.smartTicket) return;
        setPlayerNote(unreachableError(e) ? "Радио не собралось: нет связи с сервером" : humanError(e));
        radioNoteFailed = true;
    } finally {
        if (radioLoading === mine) radioLoading = null;
        /* Радио от трека: пока шла первая порция, его трек уже играл, и
         * просьба о продолжении со старта трека ждала её. Не пришла — просим
         * снова сейчас, иначе радио кончилось бы на одном треке. */
        if (radioLoading === null) extendRadio();
    }
}

function offShuffleForRadio() {
    if (player.shuffle === "smart") player.beforeSmart = null;
    player.shuffle = false;
    renderPlayerModes();
}

async function extendRadio() {
    const source = player.queueSource;
    if (player.queueMode !== "radio" || !source || source.kind !== "radio" || radioLoading) return;
    const route = player.order.length ? player.order : player.queue.map((_, i) => i);
    const at = route.indexOf(player.index);
    if (at < 0 || route.length - at - 1 >= RADIO_AHEAD) return;
    const ticket = player.smartTicket;
    const epoch = player.queueEpoch;
    const mine = {};
    radioLoading = mine;
    try {
        const data = await fetchRadio(source.seed, route.map(i => player.queue[i].path));
        if (ticket !== player.smartTicket || player.queueEpoch !== epoch) return;
        const more = data.queue || [];
        if (!more.length) return;
        /* В конец маршрута, а не buildOrder: тот стёр бы убранное и
         * переставленное руками. */
        const first = player.queue.length;
        player.queue = [...player.queue, ...more];
        player.order.push(...more.map((_, i) => first + i));
        renderQueuePanel();
        prefetchOutside();
        prefetchNextArtwork();  // следующий мог смениться, а trackStarted уже был
        /* Первая порция не пришла, а повтор пришёл — подпись о неудаче уже неправда. */
        if (radioNoteFailed) setPlayerNote(`Радио «${data.artist || ""}»`);
        radioNoteFailed = false;
    } catch (e) {
        /* Не вышло — попробуем на следующем треке; очередь пока доигрывает своё. */
    } finally {
        if (radioLoading === mine) radioLoading = null;
    }
}

function cycleRepeat() {
    player.repeat = player.repeat === "off" ? "all" : player.repeat === "all" ? "one" : "off";
    renderPlayerModes();
    saveQueueSoon();
}

function renderPlayerModes() {
    const shuffle = document.getElementById("playerShuffle");
    /* Очередь, перемешанную сервером («Перемешать → Умное» со страницы), тоже
     * видно: значок горит со ✦, нажатие возвращает порядок. Раньше флаг был
     * выключен, и очередь выглядела неперемешанной (аудит 19.11, п. 2). */
    const smartOn = player.shuffle === "smart" || (!player.shuffle && player.queueMode === "smart");
    const on = !!player.shuffle || smartOn;
    if (shuffle) {
        shuffle.classList.toggle("is-on", on);
        shuffle.setAttribute("aria-pressed", String(on));
        shuffle.title = smartOn ? "Умная очередь — нажмите, чтобы вернуть порядок"
            : player.shuffle ? "Обычное перемешивание включено" : "Перемешать";
        shuffle.setAttribute("aria-label", shuffle.title);
    }
    const smart = document.getElementById("playerShuffleSmart");
    if (smart) smart.hidden = !smartOn;
    /* Меню — только когда нажатие его открывает; включённое просто выключается. */
    if (shuffle) {
        if (on) {
            shuffle.removeAttribute("aria-haspopup");
            shuffle.removeAttribute("aria-expanded");
        } else {
            shuffle.setAttribute("aria-haspopup", "menu");
        }
    }
    const repeat = document.getElementById("playerRepeat");
    const one = document.getElementById("playerRepeatOne");
    if (repeat) {
        repeat.classList.toggle("is-on", player.repeat !== "off");
        repeat.title = player.repeat === "one" ? "Повтор одного трека"
            : player.repeat === "all" ? "Повтор всей очереди" : "Повтор выключен";
        // Диктор читает подпись, а не title: без этого слышно только «Повтор».
        repeat.setAttribute("aria-label", repeat.title);
    }
    if (one) one.hidden = player.repeat !== "one";
}

/* ---------------- Панель очереди ---------------- */

/* Долгое нажатие пальцем на строке списка — не нажатие. Тест на айфоне
 * 24.10: палец задержался на строке очереди, вылезли лупа и «Скопировать», а
 * по отпусканию заиграл трек. Один сторож на все строки (.track): в фонотеке
 * и подборках строка так же включает трек по отпусканию.
 *
 * Только палец и перо: медленный щелчок мышью — всё ещё щелчок. Щелчок от
 * Enter (row.click()) и от VoiceOver отпускания пальца не имеет — его не
 * трогаем. */
const LONG_PRESS_MS = 500;
const pressedAt = new Map();  // pointerId → когда коснулись
let lastPress = { up: -Infinity, held: 0 };

document.addEventListener("pointerdown", (event) => {
    if (event.pointerType === "touch" || event.pointerType === "pen") pressedAt.set(event.pointerId, event.timeStamp);
}, true);
document.addEventListener("pointerup", (event) => {
    if (!pressedAt.has(event.pointerId)) return;
    lastPress = { up: event.timeStamp, held: event.timeStamp - pressedAt.get(event.pointerId) };
    pressedAt.delete(event.pointerId);
}, true);
document.addEventListener("pointercancel", (event) => { pressedAt.delete(event.pointerId); }, true);

function wasLongPress(event) {
    return event.timeStamp - lastPress.up < 400 && lastPress.held > LONG_PRESS_MS;
}

document.addEventListener("click", (event) => {
    const target = event.target;
    if (!(target instanceof Element) || !target.closest(".track") || target.closest("input, textarea")) return;
    if (!wasLongPress(event) && performance.now() - rowGestureAt > 600) return;
    event.preventDefault();
    event.stopPropagation();
}, true);

/* ---------------- Жесты строк (волна 4, п. 12) ----------------
 *
 * Палец задержался на строке — то же меню, что у «⋯»; повёл вправо — «Играть
 * следующим». Не в очереди: там свайп влево убирает, а ручка тащит. Мышь не
 * трогаем: у неё щелчок, наведение и перетаскивание строк подборки. */
const ROW_SWIPE_PX = 84;
let rowGestureAt = -Infinity;   // жест состоялся: щелчок следом — не нажатие
let rowTouch = null;

function rowTouchEnd() {
    if (!rowTouch) return;
    const { row, timer } = rowTouch;
    clearTimeout(timer);
    rowTouch = null;
    row.classList.remove("is-nexting", "is-armed");
    row.style.removeProperty("--swipe");
}

document.addEventListener("pointerdown", (event) => {
    if (event.isPrimary) rowGestureAt = -Infinity;  // новое нажатие — прежний жест ни при чём
    if (event.pointerType !== "touch" || !event.isPrimary) { rowTouchEnd(); return; }
    const target = event.target;
    if (!(target instanceof Element) || target.closest("button, a, input, textarea, form, .row-menu")) return;
    const row = target.closest(".track:not(.queue-row)");
    if (!row || !row.track) return;
    rowTouchEnd();
    const more = row.querySelector(':scope > button[aria-haspopup="menu"]');
    rowTouch = {
        row, id: event.pointerId, x: event.clientX, y: event.clientY, swiping: false,
        timer: setTimeout(() => {
            if (!rowTouch || rowTouch.swiping || !more) return;
            rowTouchEnd();
            more.click();
            rowGestureAt = Infinity;  // до отпускания: сколько держат — неизвестно
        }, LONG_PRESS_MS),
    };
}, { passive: true });

document.addEventListener("pointermove", (event) => {
    if (!rowTouch || event.pointerId !== rowTouch.id) return;
    const dx = event.clientX - rowTouch.x, dy = event.clientY - rowTouch.y;
    if (!rowTouch.swiping) {
        if (Math.abs(dy) > 10 || dx < -10) { rowTouchEnd(); return; }
        if (dx < 12 || dx < Math.abs(dy) * 1.5) return;
        rowTouch.swiping = true;
        clearTimeout(rowTouch.timer);
        rowTouch.row.classList.add("is-nexting");
    }
    /* За порогом строка идёт втрое туже: видно, что дальше тянуть незачем. */
    const way = Math.max(0, dx);
    const shown = way <= ROW_SWIPE_PX ? way : ROW_SWIPE_PX + (way - ROW_SWIPE_PX) / 3;
    rowTouch.row.style.setProperty("--swipe", shown.toFixed(1) + "px");
    rowTouch.row.classList.toggle("is-armed", way >= ROW_SWIPE_PX);
}, { passive: true });

document.addEventListener("pointerup", (event) => {
    if (rowGestureAt === Infinity) rowGestureAt = performance.now();
    if (!rowTouch || event.pointerId !== rowTouch.id) return;
    const { row, swiping, x } = rowTouch;
    rowTouchEnd();
    if (!swiping) return;
    rowGestureAt = performance.now();
    if (event.clientX - x >= ROW_SWIPE_PX) enqueue([row.track], "next");
}, true);
document.addEventListener("pointercancel", () => {
    if (rowGestureAt === Infinity) rowGestureAt = performance.now();
    rowTouchEnd();
}, true);
/* Android на долгое нажатие открывает своё меню поверх нашего. */
document.addEventListener("contextmenu", (event) => {
    if (rowGestureAt === Infinity && event.target instanceof Element && event.target.closest(".track")) event.preventDefault();
});

function toggleQueuePanel() {
    const panel = document.getElementById("playQueue");
    if (!panel) return;
    panel.hidden = !panel.hidden;
    /* На широком экране очередь занимает правую колонку — ту, где обложка.
     * Всплывающим окном она перекрывала список, ради которого её и открывают,
     * а на узком экране колонок нет вовсе, и там окно остаётся окном. */
    const app = document.querySelector(".app");
    if (app) app.classList.toggle("queue-open", !panel.hidden);
    const button = document.getElementById("playerQueueButton");
    if (button) {
        button.classList.toggle("is-on", !panel.hidden);
        button.setAttribute("aria-pressed", String(!panel.hidden));
    }
    if (!panel.hidden) renderQueuePanel();
}

const QUEUE_PANEL_ROWS = 60;

/* Обложка строки очереди — как в списках: по ней трек узнаётся быстрее, чем
 * по названию. У трека со стороны файла в фонотеке нет — картинка из Deezer,
 * а без неё буква, как у находок на главной. */
function queueCover(track) {
    const cover = document.createElement("div");
    cover.className = "cover";
    if (!isOutside(track)) {
        loadTrackCover(cover, track.path);
        return cover;
    }
    const who = trackNames(track).artist || trackNames(track).title || "?";
    cover.textContent = who.slice(0, 1).toUpperCase();
    if (track.cover) {
        findCover(track.cover).then((url) => {
            if (!url) return;
            const img = document.createElement("img");
            img.alt = "";
            img.src = url;
            cover.replaceChildren(img);
        }).catch(() => { /* остаётся буква */ });
    }
    return cover;
}

function renderQueuePanel() {
    saveQueueSoon();  // сюда приходит каждая перемена очереди
    const panel = document.getElementById("playQueue");
    if (!panel || panel.hidden) return;
    const box = document.getElementById("playQueueRows");
    const count = document.getElementById("playQueueCount");
    box.replaceChildren();

    /* Показываем в том порядке, в каком оно будет играть, а не в том,
     * в каком лежит: при перемешивании это разные вещи, и человек
     * открывает очередь именно чтобы увидеть, что будет дальше. */
    const route = player.order.length ? player.order : player.queue.map((_, i) => i);
    const at = route.indexOf(player.index);
    if (count) {
        const left = at >= 0 ? route.length - at - 1 : route.length;
        count.textContent = left === 1 ? "дальше 1 трек" : `дальше ${left}`;
    }
    renderQueueRound();

    /* Очередь начинается с того, что играет, а не с начала маршрута. Сыгранное
     * показывать незачем: панель открывают с вопросом «что дальше», а
     * отыгранные строки отодвигали ответ вниз — при длинной подборке до него
     * приходилось прокручивать. */
    const from = at >= 0 ? at : 0;

    /* Строк — не больше QUEUE_PANEL_ROWS. Панель пересобирается на каждое
     * переключение трека, и в «Monday» это была тысяча строк заново каждый
     * раз; дальше шестидесятой всё равно никто не листает. */
    const shown = route.slice(from, from + QUEUE_PANEL_ROWS);
    shown.forEach((queueIndex, offset) => {
        const position = from + offset;
        const track = player.queue[queueIndex];
        if (!track) return;
        /* Строка — не <button>: внутри неё живёт своя кнопка «откуда играет», а
         * кнопка в кнопке — недопустимая разметка. Роль и tabindex сохраняют
         * доступ с клавиатуры; Enter включает трек, а пробел остаётся за
         * воспроизведением, как и везде на странице. */
        const row = document.createElement("div");
        row.className = "track queue-row";
        row.setAttribute("role", "button");
        row.tabIndex = 0;
        row.onkeydown = (event) => {
            if (event.key !== "Enter") return;
            event.preventDefault();
            row.click();
        };
        if (queueIndex === player.index) row.classList.add("is-playing");
        row.dataset.position = String(position);
        row.onclick = () => {
            if (row.swipedAt && performance.now() - row.swipedAt < 600) return;  // это был свайп
            errorSkips = 0;
            player.orderAt = position; playAt(queueIndex); renderQueuePanel();
        };

        /* «Откуда это» — в очереди все треки на одно лицо, а списком их видно
         * в родном окружении: в своей подборке или в фонотеке рядом с соседями. */
        const reveal = document.createElement("button");
        reveal.className = "icon-button small queue-reveal";
        reveal.textContent = "↗";
        reveal.title = "Показать, откуда играет";
        reveal.setAttribute("aria-label", "Показать, откуда играет");
        reveal.onclick = (event) => { event.stopPropagation(); revealTrack(track); };

        row.appendChild(queueCover(track));
        const names = trackNames(track);
        const info = document.createElement("div");
        info.className = "track-info";
        const title = document.createElement("div");
        title.className = "track-title";
        title.textContent = names.title;
        info.appendChild(title);
        if (names.artist) {
            const artist = document.createElement("div");
            artist.className = "track-artist";
            fillArtistLinks(artist, names.artist, track.path);
            info.appendChild(artist);
        }
        row.appendChild(info);
        /* Трек со стороны показать «откуда играет» нельзя — его нет ни в
         * подборке, ни в фонотеке. Вместо этого у него кнопка «в фонотеку». */
        if (isOutside(track)) {
            const keep = document.createElement("button");
            keep.className = "queue-keep";
            /* Словами, а не «+» (аудит 19.11, п. 3): подсказка при наведении на
             * телефоне не видна. */
            /* На телефоне подпись отнимала место у названия («Делай Как …»):
             * там кнопка — кругом «+», а «не в фонотеке» словами стоит под
             * названием, в строке артиста. */
            const kept = { have: "✓ в фонотеке", queued: "✓ добавляется" }[track.kept];
            keep.textContent = COARSE_POINTER.matches ? (kept ? "✓" : "+") : (kept || "+ в фонотеку");
            keep.classList.toggle("is-round", COARSE_POINTER.matches);
            keep.title = keepLabel(track);
            keep.setAttribute("aria-label", `${keepLabel(track)}: «${track.title}»`);
            keep.disabled = Boolean(track.kept);
            keep.onclick = (event) => { event.stopPropagation(); keepOutside(track); };
            row.appendChild(keep);
        } else {
            row.appendChild(reveal);
        }
        /* Убрать и перетащить — всё, кроме играющего: он не «дальше». */
        if (queueIndex !== player.index) row.append(...queueRowTools(row, position, track));
        /* Видно, что трек пришёл со стороны, а не из подборки. Иначе
         * непонятно, откуда он взялся, и это выглядит ошибкой. */
        let mark = null;
        if (isOutside(track)) {
            mark = document.createElement("span");
            mark.className = "queue-outside is-new";
            mark.textContent = "не в фонотеке";
            mark.title = "Этого трека нет в фонотеке — подобран к похожим артистам";
        } else if (track.outside) {
            mark = document.createElement("span");
            mark.className = "queue-outside";
            mark.textContent = "не из подборки";
            mark.title = "Трек из фонотеки, но не из этой подборки — подобран к соседям";
        }
        if (mark && COARSE_POINTER.matches) {
            /* Палец: метка — словами в строке артиста, название остаётся целым. */
            let line = info.querySelector(".track-artist");
            if (!line) {
                line = document.createElement("div");
                line.className = "track-artist";
                info.appendChild(line);
            }
            line.prepend(mark);
        } else if (mark) {
            title.prepend(mark);
        }
        /* Палец: «×» в каждой строке съедал место названия (аудит 19.11, п. 4) —
         * на сенсорном экране строка убирается свайпом влево. */
        if (queueIndex !== player.index) swipeToRemove(row, position);
        box.appendChild(row);
    });
    const rest = route.length - from - shown.length;
    if (rest > 0) {
        const more = document.createElement("p");
        more.className = "muted queue-more";
        more.textContent = `ещё ${rest}`;
        box.appendChild(more);
    }
}

/* Где колода в круге: «осталось 79 из 1120». Без этого непонятно, почему
 * под конец круга звучат одни и те же треки (12.12.2026). Текст меняется на
 * каждом треке — без aria-live, его читают, когда до него дойдут. */
function renderQueueRound() {
    const line = document.getElementById("playQueueRound");
    const again = document.getElementById("playQueueReshuffle");
    const deck = player.shuffle === "plain" ? player.deck : null;
    const known = deck && !deck.only && Number.isInteger(deck.total) && deck.total > 0 && Number.isInteger(deck.left);
    if (line) {
        line.hidden = !known;
        if (known) {
            const where = deck.playlist ? `«${playlistLabel(deck.playlist)}»` : "фонотеки";
            line.textContent = `Круг ${where}: осталось ${deck.left} из ${deck.total}`;
        }
    }
    if (again) {
        const fresh = Boolean(deck && deck.freshOnReshuffle);
        again.textContent = fresh ? "Новый круг" : "Перемешать заново";
        again.title = fresh ? "Несыгранного мало — начать круг заново, со всеми треками"
            : "Тот же список в новом порядке; играющий трек не прерывается";
    }
}

/* ---------------- Своя очередь ----------------
 *
 * «Играть следующим» и «В очередь» из меню трека, «убрать» и «перетащить» в
 * панели очереди, «перемешать заново». Правится маршрут (player.order), а
 * не сама очередь: номера треков в ней не сдвигаются, и всё, что их помнит
 * (играющий трек, умная сборка, отложенные ссылки), остаётся верным. */

/* Копия, а не тот же объект: очередь подборки — это её список, и пометка
 * «добавлен» иначе появилась бы в самой подборке. */
function queueCopy(track, queued) {
    const copy = { ...track };
    if (queued) copy.queued = true; else delete copy.queued;
    return copy;
}

/* where: "next" — сразу за играющим, «В очередь» — за уже добавленными, как
 * очередь в Spotify: первым добавлен — первым и заиграет. */
function enqueue(tracks, where) {
    const list = tracks.filter(t => t && t.path).map(t => queueCopy(t, true));
    if (!list.length) return;
    if (!player.queue.length || player.index < 0) {
        playQueue(list.map(t => queueCopy(t, false)), 0, "manual");
        return;
    }
    const before = player.queue.length;
    const epoch = player.queueEpoch;
    insertQueued(list, where);
    const name = list.length === 1 ? `«${trackNames(list[0]).title}»` : `${tracksWord(list.length)}`;
    setPlayerNoteAction(where === "next" ? `${name} — следующим` : `${name} — в очереди`, "Отменить",
        () => undoEnqueue(before, list.length, epoch));
}

/* Номера добавленных в очереди известны: она только дописывается в конец.
 * Уже играет или сыгран — не трогаем; включили другое — отменять нечего. */
function undoEnqueue(first, count, epoch) {
    if (epoch !== player.queueEpoch) return;
    const at = player.order.indexOf(player.index);
    if (!player.order.slice(at + 1).some(i => i >= first && i < first + count)) {
        setPlayerNote("Уже играет — отменять нечего");
        return;
    }
    player.order = player.order.filter((i, place) => i < first || i >= first + count || place <= at);
    /* В dropped — иначе новый круг или «Перемешать заново» вернули бы их. */
    for (let i = first; i < first + count; i += 1) if (!player.order.includes(i)) player.dropped.add(i);
    player.orderAt = player.order.indexOf(player.index);
    saveQueueSoon();
    renderQueuePanel();
}

/* То же без пояснения: добавленное руками переезжает в новую очередь
 * (умная сборка, возврат прежней). */
function insertQueued(list, where) {
    if (!list.length) return;
    if (typeof journal === "function") journal("player:queue-add", { where, n: list.length, paths: list.slice(0, 20).map(t => t.path) });
    const first = player.queue.length;
    player.queue = [...player.queue, ...list];
    const added = list.map((_, i) => first + i);
    let at = player.order.indexOf(player.index);
    if (at < 0) { buildOrder(player.index); at = player.order.indexOf(player.index); }
    let place = at + 1;
    if (where !== "next") {
        while (place < player.order.length && player.queue[player.order[place]].queued) place += 1;
    }
    player.order.splice(place, 0, ...added);
    renderQueuePanel();
}

function removeFromQueue(position) {
    if (position < 0 || position >= player.order.length || player.order[position] === player.index) return;
    const [gone] = player.order.splice(position, 1);
    const goneTrack = player.queue[gone];
    if (goneTrack) {
        if (typeof journal === "function") journal("player:queue-remove", { pos: position, mode: player.queueMode }, goneTrack.path);
        tellFeedback(goneTrack, "removed");
    }
    player.dropped.add(gone);
    if (position < player.orderAt) player.orderAt -= 1;
    forgetBeforeSmart(player.queue[gone]);
    renderQueuePanel();
}

/* Убрали из очереди — штраф треку (adder/taste.py): реже в перемешиваниях,
 * а в колоде обычного — в конец круга. Добавленное руками — нет: убрать
 * своё же «в очередь» — передумать, а не «не нравится». Без сети — не
 * страшно: событие есть в журнале, а штраф — не прослушивание. */
function tellFeedback(track, kind) {
    if (!track || !track.path || track.queued) return;
    const body = {
        path: track.path,
        kind,
        mode: String(player.queueMode || "").slice(0, 20),
        deck: player.deck && player.deck.key ? player.deck.key : "",
    };
    fetch("/api/feedback", {
        method: "POST",
        headers: { ...headers(), "Content-Type": "application/json" },
        body: JSON.stringify(body),
        keepalive: true,
    }).catch(() => { /* без сети — только журнал */ });
}

/* Убранное из умной очереди убрать и из исходной: «Перемешать заново» и
 * выключенное ✦ собирают очередь из неё, и трек вернулся бы. */
function forgetBeforeSmart(track) {
    const saved = player.beforeSmart;
    if (!saved || !track || track.queued) return;
    const at = saved.queue.findIndex((t, i) => i !== saved.index && t && t.path === track.path);
    if (at < 0) return;
    saved.queue = saved.queue.slice();
    saved.queue.splice(at, 1);
    if (at < saved.index) saved.index -= 1;
}

/* Только то, что после играющего: сыгранное в панели не видно, и двигать
 * его туда незачем. */
function moveInQueue(from, to) {
    const at = player.order.indexOf(player.index);
    if (from <= at || to <= at || from >= player.order.length) return;
    const [item] = player.order.splice(from, 1);
    if (typeof journal === "function" && player.queue[item]) journal("player:queue-move", { from, to }, player.queue[item].path);
    player.order.splice(Math.min(to, player.order.length), 0, item);
    renderQueuePanel();
}

/* «Перемешать заново»: тот же источник, новый порядок. Играющий трек не
 * прерывается, добавленное руками остаётся сразу за ним. Умное собирается
 * заново из исходной подборки, обычное тасуется ещё раз, выключенное —
 * включается обычным. */
function reshuffleQueue() {
    if (!player.queue.length) return;
    if (player.queueMode === "radio") {
        setPlayerNote("Радио само выбирает порядок — перемешивать нечего");
        return;
    }
    /* Умная со страницы («Перемешать → Умное» у подборки) — тоже умная:
     * раньше тут включалась колода поверх неё, а ✦ потом загорался снова. */
    if (player.shuffle === "smart" || (!player.shuffle && player.queueMode === "smart")) {
        /* Собирается из исходной подборки, а нынешняя очередь стоит, пока
         * новая не пришла: не собралась — играет прежняя умная, ✦ горит по
         * праву. Добавленное руками переезжает в новую (smartifyQueue). */
        smartifyQueue(player.beforeSmart ? player.beforeSmart.queue : null);
        return;
    }
    if (player.shuffle !== "plain") {
        setShuffle("plain");
        return;
    }
    /* Колода: новый порядок несыгранной части круга (решение 19.11.2026),
     * сыгранное до конца круга не вернётся. */
    if (player.deck) {
        /* Несыгранного мало — сервер начинает новый круг (12.12.2026: кнопка
         * тасовала одни и те же 67 треков). */
        const round = player.deck.round;
        syncDeck("reshuffle").then(ok => setPlayerNote(!ok ? "Не перемешалось — нет связи со службой"
            : player.deck && player.deck.round > round ? "Новый круг — перемешано всё заново" : "Перемешано заново"));
        return;
    }
    buildOrder(player.index);
    renderQueuePanel();
    setPlayerNote("Перемешано заново");
}

/* Свайп влево по строке очереди — убрать её. Только палец: мышью есть «×».
 * Вертикальное движение — прокрутка списка, его не трогаем (touch-action
 * pan-y в style.css). */
const QUEUE_SWIPE_PX = 90;

function swipeToRemove(row, position) {
    let start = null;
    row.addEventListener("pointerdown", (event) => {
        if (event.pointerType !== "touch" || event.target.closest("button")) return;
        start = { x: event.clientX, y: event.clientY, id: event.pointerId, moved: false };
    });
    row.addEventListener("pointermove", (event) => {
        if (!start || event.pointerId !== start.id) return;
        const dx = event.clientX - start.x, dy = event.clientY - start.y;
        if (!start.moved && Math.abs(dy) > Math.abs(dx)) { start = null; row.style.transform = ""; row.classList.remove("is-swiping"); return; }
        if (dx < -8 && !start.moved) { start.moved = true; row.classList.add("is-swiping"); }
        if (start.moved) row.style.transform = `translateX(${Math.min(0, dx)}px)`;
    });
    const end = (event) => {
        if (!start || event.pointerId !== start.id) return;
        const dx = event.clientX - start.x;
        const moved = start.moved;
        start = null;
        row.classList.remove("is-swiping");
        row.style.transform = "";
        if (!moved) return;
        /* Щелчок, который придёт следом, не включает трек (row.onclick). */
        row.swipedAt = performance.now();
        if (event.type === "pointerup" && dx <= -QUEUE_SWIPE_PX) removeFromQueue(position);
    };
    row.addEventListener("pointerup", end);
    row.addEventListener("pointercancel", end);
}

/* Кнопки строки очереди: убрать и ручка, за которую тащат. Ручка работает и
 * пальцем, и мышью (pointer-события, touch-action: none — иначе телефон
 * отдал бы жест прокрутке), а стрелками с клавиатуры — на строку. */
function queueRowTools(row, position, track) {
    const remove = document.createElement("button");
    remove.className = "icon-button small queue-remove";
    remove.textContent = "×";
    remove.title = "Убрать из очереди";
    remove.setAttribute("aria-label", `Убрать из очереди: «${trackNames(track).title}»`);
    remove.onclick = (event) => { event.stopPropagation(); removeFromQueue(position); };

    const handle = document.createElement("button");
    handle.className = "icon-button small queue-handle";
    handle.textContent = "≡";
    handle.title = "Перетащить";
    handle.setAttribute("aria-label", `Переставить «${trackNames(track).title}»: стрелки вверх и вниз`);
    handle.onclick = (event) => event.stopPropagation();
    handle.onkeydown = (event) => {
        const step = { ArrowUp: -1, ArrowDown: 1 }[event.key];
        if (!step) return;
        event.preventDefault();
        event.stopPropagation();
        moveInQueue(position, position + step);
        /* Список перерисован: фокус — на ручку того же трека, а у края, где
         * двигать некуда, — на ту же строку; иначе он терялся. */
        const find = (at) => document.querySelector(`#playQueueRows .queue-row[data-position="${at}"] .queue-handle`);
        const moved = find(position + step) || find(position);
        if (moved) moved.focus();
    };
    handle.addEventListener("pointerdown", (event) => dragQueueRow(event, row, handle, position));
    return [remove, handle];
}

function dragQueueRow(event, row, handle, from) {
    if (event.button !== 0) return;
    event.preventDefault();
    event.stopPropagation();
    const box = row.parentElement;
    handle.setPointerCapture(event.pointerId);
    row.classList.add("is-dragging");
    const startY = event.clientY;
    const rows = () => [...box.querySelectorAll(".queue-row")];
    let target = from;
    const move = (e) => {
        row.style.transform = `translateY(${e.clientY - startY}px)`;
        /* Куда встанет: первая строка (кроме играющей), чья середина ниже пальца. */
        target = from;
        for (const other of rows()) {
            if (other === row || other.classList.contains("is-playing")) continue;
            const rect = other.getBoundingClientRect();
            const p = Number(other.dataset.position);
            if (p > from && e.clientY > rect.top + rect.height / 2) target = Math.max(target, p);
            if (p < from && e.clientY < rect.top + rect.height / 2) target = Math.min(target, p);
        }
        for (const other of rows()) other.classList.toggle("is-drop", other !== row && Number(other.dataset.position) === target);
    };
    const up = () => {
        handle.removeEventListener("pointermove", move);
        handle.removeEventListener("pointerup", up);
        handle.removeEventListener("pointercancel", up);
        row.classList.remove("is-dragging");
        row.style.transform = "";
        if (target !== from) moveInQueue(from, target);
        else renderQueuePanel();
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", up);
    handle.addEventListener("pointercancel", up);
}

/* ---------------- Очередь между запусками ----------------
 *
 * Айфон выгружает ярлык из памяти, стоит ему постоять в фоне, — и очередь,
 * трек и место пропадали. Теперь они в localStorage: открыл — всё на месте,
 * на паузе, «играть» продолжает с того же места. Месяц, потом забывается. */
const QUEUE_KEY = "playerQueue";
/* Место в треке — отдельной маленькой записью: оно меняется каждые
 * несколько секунд, а очередь (бывает вся фонотека, полмегабайта) — только
 * когда её правят или сменился трек. */
const QUEUE_AT_KEY = "playerQueueAt";
const QUEUE_KEEP_MS = 30 * 24 * 3600 * 1000;
let queueSaveTimer = 0;
let queueSavedAt = 0;
let queueChanged = true;
let queueStamp = 0;

/* changed: false — сдвинулось только место в треке. */
function saveQueueSoon(changed = true) {
    if (changed) queueChanged = true;
    clearTimeout(queueSaveTimer);
    queueSaveTimer = setTimeout(saveQueue, 800);
}

function forgetSavedQueue() {
    clearTimeout(queueSaveTimer);
    try {
        localStorage.removeItem(QUEUE_KEY);
        localStorage.removeItem(QUEUE_AT_KEY);
    } catch (e) { /* хранилище закрыто — и помнить нечего */ }
}

function saveQueue() {
    clearTimeout(queueSaveTimer);
    queueSavedAt = Date.now();
    /* Вышли — без ключа очереди на устройстве не место, даже доигрывающей. */
    if (!token() || !player.queue.length || player.index < 0) { forgetSavedQueue(); return; }
    const time = player.audio.getAttribute("src") && !player.switching && Number.isFinite(player.audio.currentTime)
        ? player.audio.currentTime : (player.resumeAt || 0);
    try {
        if (queueChanged) {
            queueStamp = Date.now();
            localStorage.setItem(QUEUE_KEY, JSON.stringify({
                v: 1,
                stamp: queueStamp,
                savedAt: Date.now(),
                queue: player.queue,
                index: player.index,
                order: player.order,
                dropped: [...player.dropped],
                at: time,
                shuffle: player.shuffle,
                repeat: player.repeat,
                queueMode: player.queueMode,
                queueSource: player.queueSource,
                beforeSmart: player.beforeSmart,
                /* Без order/next — это размер фонотеки; маршрут сохранён и так, а
                 * колоду после возврата плеер сверит с сервером. */
                deck: player.deck
                    ? {
                        ...player.deck, order: null, next: null, moved: null,
                        passed: [...player.deck.passed], skippedOnce: [...player.deck.skippedOnce],
                    }
                    : null,
            }));
            queueChanged = false;
        }
        localStorage.setItem(QUEUE_AT_KEY, JSON.stringify({
            stamp: queueStamp, index: player.index, at: time, savedAt: Date.now(),
        }));
    } catch (e) {
        /* Места нет или хранилище закрыто. Старую очередь — стереть: иначе
         * следующий запуск вернул бы её вместо нынешней; при следующем
         * сохранении — записать всю заново. */
        forgetSavedQueue();
        queueChanged = true;
    }
}

function restoreQueue() {
    if (player.queue.length) return;
    let saved = null;
    let at = null;
    try {
        saved = JSON.parse(localStorage.getItem(QUEUE_KEY) || "null");
        at = JSON.parse(localStorage.getItem(QUEUE_AT_KEY) || "null");
    } catch (e) { return; }
    if (!saved || saved.v !== 1 || !Array.isArray(saved.queue) || !saved.queue.length) return;
    const n = saved.queue.length;
    /* Свежее место — из маленькой записи, если она про эту же очередь. */
    if (at && at.stamp === saved.stamp && Number.isInteger(at.index) && at.index >= 0 && at.index < n) {
        saved.index = at.index;
        saved.at = at.at;
        saved.savedAt = Math.max(saved.savedAt || 0, at.savedAt || 0);
    }
    if (!(Date.now() - saved.savedAt < QUEUE_KEEP_MS)) return;
    if (applySavedQueue(saved)) queueStamp = saved.stamp || 0;
}

/* Поставить очередь, сохранённую saveQueue: своей после перезапуска
 * (restoreQueue) или чужой — с другого устройства (handoff.js). Место —
 * saved.at, играть не начинает. false — запись негодная, ничего не тронуто. */
function applySavedQueue(saved) {
    if (!saved || !Array.isArray(saved.queue) || !saved.queue.length) return false;
    const n = saved.queue.length;
    if (!(Number.isInteger(saved.index) && saved.index >= 0 && saved.index < n)) return false;
    /* «Добавляю в фонотеку», прерванное закрытием, уже не идёт: кнопка
     * осталась бы выключенной навсегда. */
    // «Добавляется» после перезапуска никто не проследит — спросят заново.
    for (const t of saved.queue) if (t && t.kept && t.kept !== "have") delete t.kept;
    newQueue(saved.queue);
    player.index = saved.index;
    player.started = false;  // ещё не звучал: иначе playAt записал бы ему пропуск на 0,0 с
    player.shuffle = ["plain", "smart"].includes(saved.shuffle) ? saved.shuffle : false;
    player.repeat = ["all", "one"].includes(saved.repeat) ? saved.repeat : "off";
    player.queueMode = saved.queueMode || "manual";
    player.queueSource = saved.queueSource || null;
    player.beforeSmart = saved.beforeSmart && Array.isArray(saved.beforeSmart.queue) ? saved.beforeSmart : null;
    const d = saved.deck;
    player.deck = player.shuffle === "plain" && d && typeof d.key === "string" && Number.isInteger(d.round)
        ? {
            ...d,
            passed: new Set(Array.isArray(d.passed) ? d.passed : []),
            skippedOnce: new Set(Array.isArray(d.skippedOnce) ? d.skippedOnce : []),
            moved: new Set(),
            sinceSync: DECK_SYNC_EVERY,
        }
        : null;
    const valid = i => Number.isInteger(i) && i >= 0 && i < n;
    const order = Array.isArray(saved.order) ? saved.order : [];
    const orderValid = order.includes(saved.index) && order.every(valid);
    if (Array.isArray(saved.dropped)) {
        player.dropped = new Set(saved.dropped.filter(valid));
    } else if (orderValid) {
        /* Сохранено до того, как убранное стало помниться: убрано то, чего
         * нет в маршруте. */
        player.dropped = new Set(saved.queue.map((t, i) => i).filter(i => !order.includes(i)));
    }
    if (orderValid) {
        player.order = order;
        player.orderAt = order.indexOf(saved.index);
    } else {
        buildOrder(saved.index);
    }
    player.resumeAt = Number.isFinite(saved.at) && saved.at > 0 ? saved.at : 0;
    renderPlayerModes();
    renderPlayer();
    markPlayingRow();
    renderQueuePanel();
    return true;
}

onAudio("timeupdate", () => { if (Date.now() - queueSavedAt > 5000) saveQueueSoon(false); });
onAudio("pause", () => saveQueueSoon(false));
window.addEventListener("pagehide", saveQueue);
document.addEventListener("visibilitychange", () => { if (document.hidden) saveQueue(); });
document.addEventListener("DOMContentLoaded", restoreQueue);

/* `source` — откуда эта очередь: подборка с именем или фонотека. Нужен для
 * кнопки «показать, откуда играет»: из самой очереди этого не видно, треки в
 * ней одинаковые независимо от происхождения. */
/* Показать трек там, откуда он играет.
 *
 * Очередь помнит своё происхождение, но точного места в списке не знает: трек
 * мог попасть в неё и из подборки, и подмешиванием. Поэтому подборка
 * открывается целиком, а нужная строка подсвечивается и подъезжает к глазам;
 * для фонотеки то же делает поиск по названию — двести строк за раз она всё
 * равно не покажет.
 */
async function revealTrack(track) {
    if (!track) return;
    const source = player.queueSource;
    /* На телефоне очередь открыта внутри большого плеера — он закрывает
     * список, к которому мы ведём (look.js). */
    if (typeof collapsePlayer === "function") collapsePlayer();

    /* Трек из подборки — в ней, на своей строке. Подмешанный умным
     * перемешиванием (outside) или уже убранный из подборки — в фонотеке. */
    if (source && source.kind === "playlist" && !track.outside) {
        await openPlaylist(source.name);
        if (flashTrackRow(track.path, track.index)) return;
    }

    await revealInLibrary(track);
}

/* Фонотека: подставляем название в поиск — иначе трек может лежать за
 * двухсотой строкой и на экране его не будет вовсе. */
async function revealInLibrary(track) {
    if (!track) return;
    switchView("viewLibrary");
    const field = document.getElementById("librarySearch");
    /* По названию: строка «Артист - Название» из старой подборки не находила
     * в фонотеке ничего. */
    const words = track.title ? trackNames(track).title : track.artist || "";
    if (field) field.value = words;
    await library();
    flashTrackRow(track.path);
}

/* true — строка нашлась и показана. Искать надо в открытом разделе: тот же
 * трек может лежать строкой и в скрытой фонотеке, и подсвечивать его там —
 * значит не показать ничего. */
function flashTrackRow(path, index) {
    const view = document.getElementById(activeView);
    const scope = view || document;
    /* Один файл бывает в подборке несколько раз (в Monday один — 34 раза).
     * Очередь по порядку помнит номер строки — берём именно её; перемешанная
     * сервером номера не знает, и тогда годится любая копия. */
    const byPath = `[data-track-path="${CSS.escape(path)}"]`;
    const exact = Number.isInteger(index) ? scope.querySelector(`[data-index="${index}"]${byPath}`) : null;
    const selector = exact ? `[data-index="${index}"]${byPath}` : byPath;
    let row = exact || scope.querySelector(byPath);
    /* «Только скачанное» спрятало строку — показать трек важнее вида. */
    if (row && row.classList.contains("is-filtered-out") && typeof toggleOnlyDownloaded === "function") {
        toggleOnlyDownloaded();
        row = scope.querySelector(selector);
    }
    /* Поиск по подборке мог спрятать эту строку — сбрасываем его. */
    if (row && row.hidden) {
        const field = document.getElementById("librarySearch");
        if (field && field.value) {
            field.value = "";
            if (typeof filterOpenPlaylist === "function") filterOpenPlaylist();
        }
        row = scope.querySelector(selector);
    }
    if (!row || row.hidden || row.classList.contains("is-filtered-out")) return false;
    /* Строки вне экрана браузер не раскладывает (content-visibility) и
     * считает их высоту на глаз; в подборке на тысячу треков прыжок к
     * четырёхсотой мимо цели на тысячи точек. Поэтому подводим несколько
     * раз подряд: с каждым кадром строки по пути получают настоящую высоту. */
    let tries = 0;
    const settle = () => {
        row.scrollIntoView({ block: "center" });
        if (++tries < 6) requestAnimationFrame(settle);
    };
    settle();
    row.classList.add("is-found");
    setTimeout(() => row.classList.remove("is-found"), 2000);
    return true;
}

function playQueue(tracks, startAt = 0, mode = "manual", source = null, options = {}) {
    if (typeof journal === "function") {
        journal("player:queue", { mode, n: tracks.length, startAt, source: source && source.name ? source.name : (source || ""),
            first: tracks.slice(0, 30).map(t => t && t.path) });
    }
    /* Недоигранный трек — в журнал до смены очереди: playAt записал бы его
     * под путём трека новой очереди с тем же номером (и колода отметила бы
     * сыгранным не тот трек). */
    reportPlay(false);
    errorSkips = 0;  // новая очередь, включённая руками, — сбои прежней не в счёт
    newQueue(tracks);
    player.queueMode = mode;
    player.queueSource = source;
    player.beforeSmart = null;
    player.deck = options.deck || null;
    /* Прежняя сборка умной очереди — про прежнюю очередь. */
    player.smartTicket += 1;
    buildOrder(startAt);
    /* options.askedAt — когда нажали, если до очереди ждали ответа. */
    playAt(startAt, 0, 1, options.askedAt && pressedLongAgo(options.askedAt) ? { ...options, held: true } : options);
    /* Умное перемешивание включено — новая подборка или альбом тоже идут
     * умно, как в Spotify. Не дожидаясь первого трека: он мог не начаться
     * (пауза, сбой ссылки, «дальше»), а ✦ без умной очереди — обман.
     * Очередь, уже собранная сервером, не трогается. */
    if (player.shuffle === "smart" && mode === "manual") {
        smartifyQueue().then(ok => {
            /* Не собралась — ✦ не должен гореть над обычным порядком. */
            if (ok === false) { player.shuffle = false; renderPlayerModes(); }
        });
    }
    /* Обычное включено — тоже по колоде, а не случайно: иначе «Слушать» и
     * нажатый трек играли уже сыгранное в этом круге (повторы 14 % против 1 %). */
    if (player.shuffle === "plain" && mode === "manual" && !player.deck && deckable(source)) startDeck(source, true);
}

/* ---------------- Shuffling ---------------- */

/* `paths` — перемешать любой набор треков (альбом, выдачу) умно: он станет
 * костяком очереди так же, как подборка. */
async function loadShuffle(mode, playlist = "", noteId = "shuffleNote", paths = null, ordered = null) {
    const note = document.getElementById(noteId);
    if (note) note.textContent = "Собираю очередь…";
    const say = text => { if (note) note.textContent = text; };
    /* Ответ может прийти не скоро (до SHUFFLE_TIMEOUT_MS): включили за это время
     * другое — не перебивать. */
    const ticket = player.smartTicket;
    const askedAt = Date.now();
    try {
        const url = `/api/shuffle?size=50&mode=${mode}`
            + (playlist ? `&playlist=${encodeURIComponent(playlist)}` : "");
        let r = null;
        try {
            r = paths
                ? await fetchWithin("/api/shuffle/smart", {
                    method: "POST",
                    headers: { ...headers(), "Content-Type": "application/json" },
                    body: JSON.stringify({ paths, size: 50 }),
                }, SHUFFLE_TIMEOUT_MS)
                : await fetchWithin(url, { headers: headers() }, SHUFFLE_TIMEOUT_MS);
        } catch (e) { /* нет сети или нет ответа — ниже */ }
        if (ticket !== player.smartTicket) { say(""); return; }
        if (!r || unreachableStatus(r.status)) { await shuffleDownloads(playlist, paths, say, ticket, askedAt); return; }
        const data = await r.json().catch(() => ({}));
        if (ticket !== player.smartTicket) { say(""); return; }
        if (!r.ok) { say(humanError(data.detail || ("Ошибка " + r.status))); return; }
        if (!data.queue.length) { say("Нечего играть."); return; }

        /* Эту очередь перемешал сервер — маршрут по ней прямой, и кнопка в
         * плеере выключается: тасовать поверх незачем, а оставленный включённым
         * режим перемешивал бы и всё, что включат потом. */
        player.shuffle = false;
        player.smartTicket += 1;
        renderPlayerModes();
        /* Подборку перемешали — очередь всё равно из неё: «показать, откуда
         * играет» должно вести в подборку, а не в фонотеку. */
        playQueue(data.queue, 0, mode, playlist ? { kind: "playlist", name: playlist } : null, { askedAt });
        /* «Вернуть порядок» значком перемешивания — к исходному набору (он
         * бывает и обещанием: фонотека ещё грузится). */
        if (mode === "smart" && ordered) {
            const epoch = player.queueEpoch;
            const ticket = player.smartTicket;
            Promise.resolve(ordered).then(list => {
                /* Пока фонотека грузилась, могли уже вернуть порядок (✦) —
                 * билет сменился, очередь та же: не цеплять к ней чужое. */
                if (player.queueEpoch !== epoch || player.smartTicket !== ticket || player.queueMode !== "smart"
                    || player.beforeSmart || !Array.isArray(list) || !list.length) return;
                /* Только нужное плееру: очередь сохраняется в localStorage, а
                 * строки фонотеки несут ещё десяток полей. */
                const queue = list.filter(t => t && t.path).map(t => ({
                    path: t.path, title: t.title, artist: t.artist, album: t.album, duration: t.duration,
                }));
                player.beforeSmart = { queue, index: -1, mode: "manual", source: player.queueSource };
                saveQueueSoon();
            }).catch(() => { /* порядок неизвестен — значок вернёт эту же очередь прямо */ });
        }

        if (mode !== "smart") { say(""); return; }
        renderPlayerModes();
        const summary = smartSummary(data);
        setPlayerNote(summary);
        if (note) shuffleNoteFor = { el: note, text: summary, epoch: player.queueEpoch };
        if (data.engine === "classic" && !playlist && !paths && data.analysed < data.total) {
            /* Старое умное (по темпу) без замеров ставит треки как попало —
             * это стоит сказать. */
            say(`${summary}. Измерено ${data.analysed} из ${data.total}`);
            if (shuffleNoteFor) shuffleNoteFor.text = note.textContent;
            return;
        }
        say(summary);
    } catch (e) {
        say(humanError(e));
    }
}

/* «По порядку» после умной очереди фонотеки — в порядке списка, как
 * выбран («По имени»), а не всегда «свежие сверху» (просьба 20.11). */
function playSmartShuffle() {
    loadShuffle("smart", "", "shuffleNote", null, typeof labIndex === "function" ? labIndex(true).then(libraryInListOrder) : null);
}
function playPlainShuffle() {
    const note = document.getElementById("shuffleNote");
    return shuffleWhole(() => labIndex(), "", text => { if (note) note.textContent = text; });
}

/* Умно перемешать альбом (или любой другой набор треков). */
function shuffleTracks(tracks, noteId) {
    const paths = (tracks || []).map(t => t.path).filter(Boolean);
    if (paths.length) loadShuffle("smart", "", noteId, paths, tracks);
}

function togglePlay() {
    if (!player.queue.length) return;
    if (typeof mixForgetCut === "function") mixForgetCut();
    if (typeof journal === "function") {
        const now = player.queue[player.index];
        journal("player:toggle", { paused: player.audio.paused, src: Boolean(player.audio.getAttribute("src")) }, now ? now.path : "");
    }
    errorSkips = 0;  // «играть» руками — снова можно пропускать неиграющие
    /* Звучит связка «как диджей», а уходящий трек уже доиграл: «пауза» —
     * остановиться на следующем, там, куда дошёл переход. */
    if (player.audio.paused && typeof mixSounding === "function" && mixSounding()) {
        mixPauseOnNext();
        return;
    }
    if (player.audio.paused && !player.audio.getAttribute("src") && player.index >= 0) {
        /* Источника нет: сброшен неудачной загрузкой — ещё попытка — или очередь
         * вернулась после перезапуска (restoreQueue) — с того же места. */
        const startAt = player.resumeAt || 0;
        player.resumeAt = 0;
        if (startAt > 0) player.started = false;  // то же прослушивание продолжается, а не кончилось
        playAt(player.index, 0, 1, startAt > 0 ? { startAt } : {});
        return;
    }
    if (player.audio.paused) {
        player.heldFor = 0;
        if (typeof mixAttach === "function" && graphEnabled()) mixAttach(player.audio);
        /* play() отказывает вслух — трек не грузится, браузер не разрешил. Без
         * catch это была немая ошибка в консоли и кнопка, которая «не жмётся». */
        player.audio.play().catch(e => {
            if (e.name !== "AbortError") setPlayerNote(humanError(e));
            renderPlayer();
        });
    } else {
        player.pauseReason = player.pauseReason || "кнопка в плеере";
        if (player.switching) player.heldFor = player.generation;
        player.audio.pause();
    }
    renderPlayer();
}

/* «Вперёд», «назад» и выбор трека — руками: счётчик сбоев звука с нуля.
 * Иначе после остановки «подряд 4 не играют» каждый следующий выбранный
 * трек, не заигравший с первого раза, останавливал всё снова, без попытки
 * пропустить (рецензия этапа 8). */
function nextTrack(why = "next") {
    if (typeof why !== "string") why = "next";  // из onclick приходит событие
    errorSkips = 0;
    const next = stepInOrder(1);
    if (typeof journal === "function") journal("player:next", { why, to: next });
    if (typeof mixNoteSkip === "function") mixNoteSkip(why);
    playWhy = why;
    if (next >= 0) playAt(next);
    else playWhy = "";
}
function prevTrack() {
    errorSkips = 0;
    /* Restart the track first, like every other player: pressing back three
     * seconds in means "from the top", not "the previous song". */
    /* Пока новый трек грузится, время — прежнего: «назад» тогда значит
     * «предыдущий», как если бы новый только начался. */
    if (!player.switching && player.audio.currentTime > 3) {
        if (typeof journal === "function") journal("player:restart", { at: +player.audio.currentTime.toFixed(1) });
        player.audio.currentTime = 0;
        return;
    }
    const back = stepInOrder(-1);
    if (typeof journal === "function") journal("player:prev", { to: back });
    playWhy = "prev";
    if (back >= 0) playAt(back, 0, -1);
    else playWhy = "";
}

onAudio("ended", () => {
    /* Доиграл прежний трек, а новый уже выбран и грузится — дальше не листать. */
    if (player.switching) return;
    /* Переход «как диджей» сам подведёт следующий трек (mix.js). */
    if (typeof mixOwnsEnd === "function" && mixOwnsEnd()) return;
    reportPlay(true);
    if (player.repeat === "one") {
        /* Тот же трек с начала: позиция в маршруте не двигается. Это новое
         * прослушивание — и в журнал оно пишется отдельно. */
        player.reported = false;
        player.audio.currentTime = 0;
        player.audio.play().catch(() => renderPlayer());
        return;
    }
    const next = stepInOrder(1);
    playWhy = "ended";
    if (next >= 0) playAt(next);
    else { playWhy = ""; renderPlayer(); }
});
onAudio("timeupdate", renderProgress);
onAudio("timeupdate", fadeTick);
onAudio("timeupdate", () => levelTick());
onAudio("timeupdate", prefetchNextStream);
onAudio("timeupdate", () => { if (!player.switching) highlightLyric(false); });
onAudio("seeked", () => highlightLyric(true));
onAudio("play", renderPlayer);
onAudio("pause", renderPlayer);

/* A signed link outlives its track and then some, but a long pause can still
 * outlast it. Fetch a fresh one and carry on from the same spot rather than
 * dropping the user back to silence.
 *
 * Но только раз и только когда это похоже на истёкшую ссылку: сбой сети или
 * трек уже поиграл. Файл, который браузер не может разобрать, ошибается снова
 * сразу после новой ссылки — и прежний обработчик крутился бесконечно, 57
 * запросов за пять секунд. Такой трек пропускаем. */
let errorRetry = -1;   // включение, для которого новая ссылка уже бралась
let errorSkips = 0;    // сколько подряд пропущено — чтобы не кружить по битой очереди
/* Подряд не играет больше трёх — дело не в файлах, а в звуке (сбой декодера,
 * отнятый айфоном звук): разбор 19.11 нашёл 17 пропусков за 3 секунды, когда
 * пределом была вся очередь. Тогда остановиться и сказать, а не листать. */
const ERROR_SKIPS_MAX = 3;

/* Попытка — одна на включение трека, и «playing» её не возвращает: файл,
 * битый в середине, после новой ссылки снова начинал играть с того же места,
 * снова падал — и так по кругу. */
onAudio("playing", () => {
    errorSkips = 0;
    player.started = true;
    const track = player.queue[player.index];
    if (isOutside(track) && announced === track && !announcedArt) announceTrack(track);
});

/* ---------------- Журнал плеера и сторож застревания ----------------
 *
 * 30.09.2026 в 00:31 музыка на странице молча остановилась, а сервер был
 * жив — и нигде не осталось следа почему. Теперь пауза (с причиной: своя
 * кнопка или «не из плеера» — наушники, браузер, смена устройства вывода),
 * ошибка и застревание пишутся строкой в журнал службы:
 *   journalctl --user -u music-adder | grep Player:
 * А трек, который ждёт данных дольше STALL_MS, сам берёт свежую ссылку и
 * продолжает с того же места — до STALL_RETRIES раз за включение.
 */
const STALL_MS = 12000;
const STALL_RETRIES = 3;
let stallTimer = null;
let stallTries = 0;

function playerEvent(event, detail = "") {
    const track = player.queue[player.index];
    fetch("/api/player-event", {
        method: "POST",
        headers: { ...headers(), "Content-Type": "application/json" },
        body: JSON.stringify({
            event,
            path: track ? track.path : "",
            at: Number.isFinite(player.audio.currentTime) ? Math.min(player.audio.currentTime, 86400) : null,
            detail: String(detail).slice(0, 300),
        }),
        keepalive: true,
    }).catch(() => { /* журнал — не повод мешать музыке */ });
}

function watchForStall() {
    clearTimeout(stallTimer);
    const setAt = Date.now();
    stallTimer = setTimeout(() => {
        const a = player.audio;
        if (a.paused || a.ended || a.readyState >= 3 || player.switching) return;
        if (overslept(STALL_MS + SILENT_OPEN_MS, setAt)) return;
        if (stallTries >= STALL_RETRIES) { playerEvent("stall-giveup", `попыток ${stallTries}`); return; }
        stallTries += 1;
        playerEvent("stall-reload", `попытка ${stallTries}`);
        const generation = player.generation;
        reloadCurrentSource().then((outcome) => {
            if (outcome !== "unreachable" || generation !== player.generation) return;
            // Пока ждали ответа, человек поставил паузу — следующий не включать.
            if (player.audio.paused) return;
            leaveStalledTrack();
        });
    }, STALL_MS);
}

/* Сеть пропала посреди трека, которого нет на устройстве. Safari при этом
 * молча ждёт данных и ошибки не даёт, а новую ссылку взять негде — и плеер
 * молчал до бесконечности. Дальше — как в playAt без сети: следующий
 * скачанный. Скачанный трек сеть не держит: для него ждём ещё круг. */
function leaveStalledTrack() {
    const track = player.queue[player.index];
    if (!track || (typeof isDownloaded === "function" && isDownloaded(track.path))) { watchForStall(); return; }
    const position = player.index;
    const next = stepInOrder(1);
    const name = trackNames(track).title;
    if (next < 0 || next === position) { setPlayerNote(`Нет сети: «${name}» не скачан`); return; }
    playAt(next, 1, 1).then((played) => {
        if (played) setPlayerNote(`Нет сети: «${name}» не скачан — пропущен`);
    });
}

for (const name of ["waiting", "stalled"]) onAudio(name, watchForStall);
/* Попытки обнуляет только настоящее воспроизведение. Не «emptied»: его
 * вызывает сама новая ссылка (reloadCurrentSource), и счётчик обнулялся бы
 * на каждой попытке — сторож дёргал бы сервер раз в 12 с без конца. */
onAudio("playing", () => { clearTimeout(stallTimer); stallTries = 0; });
onAudio("ended", () => clearTimeout(stallTimer));
onAudio("emptied", () => clearTimeout(stallTimer));
onAudio("pause", () => {
    clearTimeout(stallTimer);
    const reason = player.pauseReason;
    player.pauseReason = "";
    if (player.audio.ended || reason === "смена трека") return;
    playerEvent("pause", reason || "не из плеера: наушники, браузер или смена устройства вывода");
});
if (navigator.mediaDevices && navigator.mediaDevices.addEventListener) {
    navigator.mediaDevices.addEventListener("devicechange", () => {
        if (!player.audio.paused) playerEvent("device", "сменилось устройство вывода звука");
    });
}

onAudio("error", async () => {
    /* Сбой прежнего трека, когда новый уже выбран: новый и так включится, а
     * «та же ссылка с того же места» поставила бы новый трек с середины. */
    if (player.switching) return;
    const track = player.queue[player.index];
    const error = player.audio.error;
    if (error) playerEvent("error", `код ${error.code}${error.message ? ": " + error.message : ""}`);
    if (!track || !error || error.code === MediaError.MEDIA_ERR_ABORTED) return;
    const generation = player.generation;
    const at = player.audio.currentTime;
    /* Стояла пауза — музыка сама включаться не должна: место запомнить, а
     * свежую ссылку возьмёт «играть» (togglePlay без src). */
    if (audioPaused()) {
        player.resumeAt = at;
        player.audio.removeAttribute("src");
        player.audio.load();
        renderPlayer();
        return;
    }
    if (overslept(2 * 60 * 1000, heardAt)) return;  // оборвалось, пока страница спала
    const askedAt = Date.now();
    let slept = () => overslept(LINK_LATE_MS, askedAt);
    const expired = error.code === MediaError.MEDIA_ERR_NETWORK || at > 1;

    // «Пауза», нажатая, пока ищем замену сбойному звуку, держится.
    const wasPlaying = !player.audio.paused;
    const held = () => wasPlaying && player.audio.paused;

    if (expired && errorRetry !== generation) {
        errorRetry = generation;
        try {
            const { url } = await streamUrlFor(track.path);
            if (generation !== player.generation || slept()) return;
            slept = () => overslept(2 * 60 * 1000, heardAt);  // дальше ждём звук, а сеть бывает медленной
            const quiet = held();
            player.audio.src = url;
            player.audio.currentTime = at;
            if (quiet) return;
            healedAt = Date.now();
            await player.audio.play().catch((e) => {
                if (e.name !== "AbortError") throw e;  // прервала «пауза» — ссылка годная
            });
            return;
        } catch (e) {
            if (generation !== player.generation) return;
            /* Новая ссылка не помогла — дальше как с битым файлом. */
        }
    }

    if (generation !== player.generation || slept()) return;
    const title = track.title || track.path;
    errorSkips += 1;
    if (errorSkips > ERROR_SKIPS_MAX) {
        /* Счётчик не сбрасывается: следующие сбои того же звука тоже не
         * листают. Сбрасывают его заигравший трек, «играть», «вперёд»,
         * «назад» и трек, выбранный руками. */
        if (errorSkips === ERROR_SKIPS_MAX + 1) playerEvent("error", `подряд ${errorSkips} не играют — остановлено`);
        /* Без источника: иначе «играть» звало бы play() у элемента с ошибкой,
         * а тот сразу отказывает. Без src togglePlay берёт свежую ссылку
         * через playAt — как остановка в playAt. */
        pauseWithoutSource("сбой звука");
        setPlayerNote(`Подряд ${tracksWord(errorSkips)} не играют — остановлено. Нажмите «играть», чтобы попробовать снова`);
        return;
    }
    const next = errorSkips <= player.queue.length ? stepInOrder(1) : -1;
    if (next < 0 || next === player.index) {
        setPlayerNote(`«${title}» не играет`);
        renderPlayer();
        return;
    }
    const played = await playAt(next, 0, 1, { held: held() });
    if (played) setPlayerNote(`«${title}» не играет — пропущен`);
});

/* Тот же трек по новой ссылке и с того же места — когда прежняя ссылка
 * перестала годиться: скачанную копию удалили посреди трека, и ссылка на неё
 * (sig=offline) сервер не пустит. */
async function reloadCurrentSource(from = null) {
    const track = player.queue[player.index];
    if (!track) return;
    const generation = player.generation;
    const at = from === null ? player.audio.currentTime : from;
    let askedAt = Date.now();
    try {
        const { url, gain } = await streamUrlFor(track.path, true);
        if (generation !== player.generation || overslept(LINK_LATE_MS, askedAt)) return "stale";
        askedAt = 0;  // ссылка пришла вовремя; медленный звук — не сон
        const wasPlaying = !player.audio.paused;  // сейчас, а не до ожидания: могли нажать «пауза»
        /* Громкость — от того файла, что теперь лежит по пути: после замены
         * играющего трека оставалась поправка старого (ревью 20.12, п. 14). */
        player.trackGain = gain;
        player.boost = boostAt(track.path, at);
        applyVolume();
        player.audio.src = url;
        player.audio.currentTime = at;
        if (wasPlaying) {
            healedAt = Date.now();
            await player.audio.play();
        }
        return "reloaded";
    } catch (e) {
        /* Дальше — обработчик error; сторож застревания смотрит, не пропала
         * ли сеть (leaveStalledTrack). */
        if (generation === player.generation && overslept(LINK_LATE_MS, askedAt)) return "stale";
        return e && e.unreachable ? "unreachable" : "failed";
    }
}

/* ---------------- Player bar ---------------- */

function setPlayerNote(text) {
    showToast(text);
}

/* Сообщение с кнопкой («Убрано из «Monday». Вернуть»). Сменился трек —
 * стирается, как обычное. */
function setPlayerNoteAction(text, label, action) {
    showToast(text, { action: { label, run: action } });
}

function formatTime(seconds) {
    if (!isFinite(seconds) || seconds < 0) return "0:00";
    const m = Math.floor(seconds / 60);
    const s = Math.floor(seconds % 60);
    return `${m}:${String(s).padStart(2, "0")}`;
}

/* Какой трек был на экране при прошлой отрисовке. Пояснение под названием
 * («пропущен», «добавляется») стирается при смене трека, а не при каждой
 * паузе: раньше нажатие «пауза» стирало его, не дав прочитать. */
let renderedTrack = null;

function renderPlayer() {
    /* «Продолжить» на открытой главной — с тем, что играет сейчас. */
    if (activeView === "viewHome" && typeof refreshContinue === "function") refreshContinue();
    const bar = document.getElementById("player");
    const track = player.queue[player.index];
    bar.hidden = !track;
    document.getElementById("nowPanel").hidden = !track;
    /* Вкладка и окно на рабочем столе — с тем, что играет. */
    const named = track ? trackNames(track) : null;
    document.title = named ? [named.title, named.artist].filter(Boolean).join(" — ") : "local-Spotify";
    if (!track) {
        /* Очередь опустела — обложки нет, и цвет оформления уходит вместе с
         * ней (look.js слушает nowcover). */
        if (nowRequested !== null) { nowRequested = null; announceCover(null); }
        return;
    }

    renderNowPanel(track);
    renderKeepButton();
    renderFavourite();

    const names = trackNames(track);
    document.getElementById("playerTitle").textContent = names.title;
    fillArtistLinks(document.getElementById("playerArtist"), names.artist, track.path);
    document.getElementById("playerToggle").setAttribute(
        "aria-label", audioPaused() ? "Играть" : "Пауза");
    document.getElementById("playerToggleIcon").setAttribute(
        "d", audioPaused() ? "M8 5v14l11-7z" : "M7 5h4v14H7zM13 5h4v14h-4z");
    if (track !== renderedTrack) {
        renderedTrack = track;
        setPlayerNote("");
        announceTrack(track);
        if (typeof offerCleanVersion === "function") offerCleanVersion(track);
    }
    if ("mediaSession" in navigator) {
        navigator.mediaSession.playbackState = audioPaused() ? "paused" : "playing";
    }
    renderProgress();
}

/* ---------------- Экран блокировки и наушники ----------------
 *
 * Media Session — то, что телефон показывает на экране блокировки и в центре
 * управления: название, обложка, кнопки «назад / пауза / дальше», ползунок.
 * Туда же приходят кнопки наушников и руля машины. Без этого на айфоне
 * «дальше» с экрана блокировки не работало, а там был только адрес страницы.
 *
 * Обложка — data: URL, а не ссылка: /api/cover требует токен, а системный
 * плеер картинку качает сам и заголовков не шлёт.
 */
let announced = null;
let announcedArt = false;   // обложку для него уже просили

/* Обложки для экрана блокировки, готовые к показу, — по пути трека. Тест на
 * айфоне 24.10: после быстрого «дальше» экран блокировки несколько секунд
 * показывал ноту вместо обложки — её качали и перегоняли в data: URL только
 * при смене трека, да ещё ждали все три размера. Теперь следующий трек
 * готовит обложку заранее (trackStarted), а показывается первый готовый
 * размер. Держим немного: текущий, следующий и пару прошлых — для «назад». */
const ARTWORK_KEEP = 4;
const artworkCache = new Map();  // path → {sizes: Promise[], all: Promise, ready: artwork[] | null}

function artworkFor(path) {
    const known = artworkCache.get(path);
    if (known) {
        artworkCache.delete(path);  // в конец: недавние не вытесняются
        artworkCache.set(path, known);
        return known;
    }
    // Три размера, как их хранит скачанное (offline.js): система берёт подходящий.
    const one = (size) => fetch("/api/cover?path=" + encodeURIComponent(path) + "&size=" + size, { headers: headers() })
        .then(r => (r.ok ? r.blob() : null))
        .then(blob => new Promise(resolve => {
            if (!blob) { resolve(null); return; }
            const reader = new FileReader();
            reader.onload = () => resolve({ src: reader.result, sizes: `${size}x${size}`, type: blob.type || "image/jpeg" });
            reader.onerror = () => resolve(null);
            reader.readAsDataURL(blob);
        }))
        .catch(() => null);
    const sizes = COVER_SIZES.map(one);
    const entry = { sizes, all: null, ready: null };
    entry.all = Promise.all(sizes).then(found => {
        const artwork = found.filter(Boolean);
        if (artwork.length) entry.ready = artwork;
        // Не вышло (нет сети) — не помнить пустоту: в следующий раз спросить снова.
        else if (artworkCache.get(path) === entry) artworkCache.delete(path);
        return artwork;
    });
    artworkCache.set(path, entry);
    while (artworkCache.size > ARTWORK_KEEP) artworkCache.delete(artworkCache.keys().next().value);
    return entry;
}

/* Обложку трека поменяли (app.js refreshTrackCover): забыть готовую, а если
 * он сейчас на экране блокировки — показать новую. */
function forgetArtwork(path) {
    artworkCache.delete(path);
    if (announced && !isOutside(announced) && announced.path === path) announceTrack(announced);
}

function prefetchNextArtwork() {
    if (!("mediaSession" in navigator) || !window.MediaMetadata) return;
    const track = player.queue[peekNext()];
    if (track && !isOutside(track)) artworkFor(track.path);
}

/* Теги трека поправили (app.js): плеер, очередь и экран блокировки — сразу с
 * новыми, а не со следующего включения. */
function retagQueue(updated) {
    const before = player.beforeSmart ? player.beforeSmart.queue : [];
    const same = [...player.queue, ...before].filter(t => t && t.path === updated.path);
    if (!same.length) return;
    for (const track of same) Object.assign(track, { title: updated.title, artist: updated.artist, album: updated.album });
    renderPlayer();
    renderQueuePanel();  // и сохранит очередь
    const now = player.queue[player.index];
    if (now && now.path === updated.path) announceTrack(now);
}

function announceTrack(track) {
    if (!("mediaSession" in navigator) || !window.MediaMetadata) return;
    announced = track;
    const meta = { ...trackNames(track), album: track.album || "" };
    /* Чужой трек — пока его файл не скачан, обложки у сервера нет (404):
     * просим, только когда он зазвучал (обработчик «playing» позовёт снова). */
    const entry = isOutside(track) && !player.started ? null : artworkFor(track.path);
    announcedArt = entry !== null;
    /* Готова заранее — название и обложка приходят одним разом. */
    navigator.mediaSession.metadata = new MediaMetadata(entry && entry.ready ? { ...meta, artwork: entry.ready } : meta);
    if (!entry || entry.ready) return;
    let shown = 0;
    const show = (artwork) => {
        // Пока грузилась обложка, могли переключить трек; меньше уже показанного — не надо.
        if (announced !== track || artwork.length <= shown) return;
        shown = artwork.length;
        navigator.mediaSession.metadata = new MediaMetadata({ ...meta, artwork });
    };
    for (const size of entry.sizes) size.then(found => { if (found && !shown) show([found]); });
    entry.all.then(show);
}

function sharePosition() {
    if (!("mediaSession" in navigator) || !navigator.mediaSession.setPositionState) return;
    const a = player.audio;
    if (!Number.isFinite(a.duration) || a.duration <= 0) return;
    try {
        navigator.mediaSession.setPositionState({
            duration: a.duration,
            playbackRate: a.playbackRate || 1,
            position: Math.min(a.currentTime, a.duration),
        });
    } catch (e) { /* позиция за пределами — пропускаем */ }
}

const SEEK_STEP_S = 10;
const mediaHandlers = {};  // что отдано системе: по имени действия

function seekBy(seconds) {
    const a = player.audio;
    if (!Number.isFinite(a.duration)) return;
    a.currentTime = Math.min(Math.max(0, a.currentTime + seconds), Math.max(0, a.duration - 0.25));
    sharePosition();
}

(function initMediaSession() {
    if (!("mediaSession" in navigator)) return;
    const on = (action, handler) => {
        mediaHandlers[action] = handler;
        try { navigator.mediaSession.setActionHandler(action, handler); } catch (e) { /* не поддерживается */ }
    };
    on("play", () => {
        if (audioPaused()) { togglePlay(); return; }
        /* «Играть» при играющей музыке: у системы нарисована не та кнопка
         * (жалоба 30.12.2026, см. restDeck) — или это наушники, надетые снова.
         * В журнал: по нему видно, не вернулось ли. */
        if (typeof journal === "function") journal("player:system-play-while-playing", { hidden: document.hidden });
    });
    on("pause", () => {
        if (audioPaused()) {
            // Прежний трек доиграл, ссылка на новый ещё едет — новый не включать.
            if (player.switching) player.heldFor = player.generation;
            return;
        }
        player.pauseReason = "кнопка наушников или системы";
        togglePlay();
    });
    on("nexttrack", () => nextTrack("system"));
    on("previoustrack", () => prevTrack());
    on("seekto", (d) => {
        if (typeof d.seekTime === "number") player.audio.currentTime = d.seekTime;
        sharePosition();
    });
    /* «±10 с» — только где есть мышь (ноутбук). iOS и Android показывают на
     * экране блокировки, в наушниках и в машине либо ±10 с, либо «назад/дальше»
     * по трекам, а не оба: с этой парой трек с замкнутого телефона было не
     * переключить. Пользователь выбрал треки (09.10); перемотка — ползунком. */
    if (window.matchMedia && matchMedia("(pointer: fine)").matches) {
        on("seekbackward", (d) => seekBy(-((d && d.seekOffset) || SEEK_STEP_S)));
        on("seekforward", (d) => seekBy((d && d.seekOffset) || SEEK_STEP_S));
    }
    onAudio("loadedmetadata", sharePosition);
    onAudio("seeked", sharePosition);
    onAudio("play", sharePosition);
    onAudio("playing", offerMediaActions);
})();

/* Айфон забывает кнопки. Safari передаёт их системе через «пульт», а пульт
 * создаётся, только когда страница начала грузить звук, и пересоздаётся пустым
 * после сбоя загрузки (WebKit: NowPlayingManager::addSupportedCommand молча
 * пропускает кнопку, пока пульта нет). Пустой пульт — кнопки по умолчанию,
 * ±10/15 с вместо «назад/дальше» (20.10, IMG_1356). Поэтому те же кнопки
 * отдаются заново на каждом старте трека: пульт к этому времени точно есть. */
function offerMediaActions() {
    if (!("mediaSession" in navigator)) return;
    for (const [action, handler] of Object.entries(mediaHandlers)) {
        try { navigator.mediaSession.setActionHandler(action, handler); } catch (e) { /* не поддерживается */ }
    }
}

/* The right-hand panel. Everything here also exists somewhere else -- the bar
 * has the title, the list has the artist -- except the three measured numbers,
 * which have had nowhere to live until now. It is only ever on screen at the
 * width that has room for it, so the duplication costs nothing.
 *
 * The details arrive from their own request rather than from the queue row,
 * because tempo and key are not in the queue: a playlist is a list of files,
 * and nothing has measured them at the point the list is built. */
let nowRequested = null;
let nowCoverUrl = null;

function renderNowPanel(track) {
    const panel = document.getElementById("nowPanel");
    if (!panel || panel.hidden) return;

    const names = trackNames(track);
    document.getElementById("nowTitle").textContent = names.title;
    fillArtistLinks(document.getElementById("nowArtist"), names.artist, track.path);

    if (nowRequested === track.path) return;
    nowRequested = track.path;
    document.getElementById("nowAlbum").textContent = "";
    document.getElementById("nowFacts").replaceChildren();
    loadNowCover(track);
    loadLyrics(track);

    fetch("/api/track?path=" + encodeURIComponent(track.path), { headers: headers() })
        .then(r => r.ok ? r.json() : null)
        .then(data => {
            // A slow answer for a track that is no longer playing must not
            // overwrite the one that is.
            if (!data || nowRequested !== track.path) return;
            document.getElementById("nowAlbum").textContent = data.album || "";

            const f = data.features || {};
            const key = f.music_key ? f.music_key + (f.mode ? " " + f.mode : "") : null;
            const facts = [
                [f.tempo ? Math.round(f.tempo) : null, "BPM"],
                [key, "тональность"],
                [energyWord(f.energy), "энергия"],
            ];
            /* Трек ещё не измеряли — три прочерка в ряд ничего не говорят. */
            renderFacts(facts.some(([value]) => value !== null) ? facts : []);
        })
        .catch(() => { /* the panel simply stays without numbers */ });
}

/* The picture cannot be an <img src>: /api/cover wants a bearer token and a
 * src attribute carries no headers. The same wall the audio element ran into,
 * with a cheaper way round it -- one fetch, one object URL, released as soon
 * as the next track claims the panel. Signing this URL as well would widen the
 * unauthenticated surface for a thumbnail. */
function loadNowCover(track) {
    const cover = document.getElementById("nowCover");
    const wanted = track.path;

    const release = () => {
        if (nowCoverUrl) URL.revokeObjectURL(nowCoverUrl);
        nowCoverUrl = null;
    };

    fetch("/api/cover?path=" + encodeURIComponent(wanted) + "&size=600", { headers: headers() })
        .then(r => r.ok ? r.blob() : null)
        .then(blob => {
            if (nowRequested !== wanted) return;
            release();
            if (!blob) { cover.style.backgroundImage = "none"; announceCover(null); return; }
            nowCoverUrl = URL.createObjectURL(blob);
            cover.style.backgroundImage = `url("${nowCoverUrl}")`;
            announceCover(nowCoverUrl);
        })
        .catch(() => {
            if (nowRequested !== wanted) return;
            cover.style.backgroundImage = "none";
            announceCover(null);
        });
}

/* Обложку играющего трека ждут и другие: мини-плеер, большой плеер и цвет
 * оформления (look.js). Одна загрузка, одна ссылка — и событие о ней. */
function announceCover(url) {
    document.dispatchEvent(new CustomEvent("nowcover", { detail: { url } }));
}

/* Текст песни.
 *
 * Запрашивается один раз на трек — сервер сам держит кэш на диске, так что
 * повторное включение того же трека стоит двенадцать миллисекунд.
 *
 * Подсветка строки идёт от времени воспроизведения. Индекс текущей строки
 * помнится между вызовами: перебирать полсотни строк тридцать раз в секунду
 * незачем, когда почти всегда нужна следующая по счёту.
 */
const lyrics = { path: null, lines: [], index: -1, box: null, follow: true, ticket: 0 };

function loadLyrics(track, force = false) {
    const box = document.getElementById("lyricsBody");
    if (!box) return;
    /* Открыт выбор текста с начатым своим текстом — смена трека его не
     * стирает. Закроет его «Отмена» или «Сохранить». */
    const draft = box.querySelector(".lyrics-finder textarea");
    if (!force && draft && draft.value.trim()) return;
    lyrics.follow = true;
    updateSyncButton();
    showRemoveLyrics(false);
    lyrics.box = box;
    lyrics.path = track.path;
    lyrics.lines = [];
    lyrics.index = -1;
    box.replaceChildren();
    box.classList.remove("has-lyrics", "is-synced", "is-empty");
    markLyricsTop(box);

    /* Номер запроса, а не путь: два запроса одного трека подряд (сохранили
     * свой текст) дописывали строки дважды. */
    const ticket = ++lyrics.ticket;
    const stale = () => ticket !== lyrics.ticket || !!box.querySelector(".lyrics-finder");
    fetch("/api/lyrics?path=" + encodeURIComponent(track.path), { headers: headers() })
        .then(r => (r.ok ? r.json() : { found: false, reason: "Не удалось получить текст" }))
        .then(data => {
            /* Медленный ответ для трека, который уже не играет, не должен
             * затирать тот, что играет сейчас, — как и открытый «Найти текст». */
            if (stale()) return;
            if (!data.found) {
                if (data.removed) renderNoLyrics(box, "", REMOVED_LYRICS);
                else renderNoLyrics(box, data.reason);
                return;
            }
            showRemoveLyrics(true);

            if (data.synced && data.synced.length) {
                lyrics.lines = data.synced;
                box.classList.add("has-lyrics", "is-synced");
                for (const item of data.synced) {
                    const line = document.createElement("p");
                    line.className = "lyric";
                    line.textContent = item.line || "♪";
                    /* Нажал на строку — песня с этой строки, как в Spotify. */
                    line.onclick = () => {
                        if (notLoadedYet()) { player.resumeAt = item.at; togglePlay(); }
                        else player.audio.currentTime = item.at;
                        if (player.audio.paused && player.audio.getAttribute("src")) player.audio.play().catch(() => {});
                        lyrics.follow = true;
                        updateSyncButton();
                        highlightLyric(true);
                    };
                    box.appendChild(line);
                }
                highlightLyric(true);
            } else if (data.plain) {
                box.classList.add("has-lyrics");
                for (const raw of data.plain.split("\n")) {
                    const line = document.createElement("p");
                    line.className = "lyric plain";
                    line.textContent = raw;
                    box.appendChild(line);
                }
            } else {
                renderNoLyrics(box, "");
            }
        })
        .catch(() => { if (!stale()) renderNoLyrics(box, "Не удалось получить текст"); });
}

/* Текста нет — крупно, на месте самого текста: мелкая серая строчка
 * терялась на экране (02.10.2026). Сбой — по-прежнему мелким пояснением:
 * это не «текста нет», а «не дозвались». */
const REMOVED_LYRICS = "Текст убран";

function renderNoLyrics(box, reason, heading = "Извините, но тут буквально ничего") {
    const hint = document.createElement("p");
    hint.className = "lyric-note";
    if (reason) {
        hint.textContent = reason + " — кнопка «Найти текст» покажет варианты или даст вставить свой.";
        box.replaceChildren(hint);
        return;
    }
    box.classList.add("is-empty");
    const title = document.createElement("p");
    title.className = "lyric-empty";
    title.textContent = heading;
    hint.textContent = "«Найти текст» покажет варианты или даст вставить свой.";
    box.replaceChildren(title, hint);
}

/* Выбор текста руками.
 *
 * Для трека, которого нет в каталоге под его тегами, — или которому нашёлся
 * чужой текст. Варианты ищутся мягче, чем автоматически, поэтому выбирает
 * человек; подходящие по артисту, названию и длине стоят первыми. Строку
 * поиска можно поправить: с кривыми тегами («NYSTORY MUSIC — Markul ft
 * Oxxxymiron …») по ним не найти ничего. Выбранное обход фонотеки не трогает.
 */
function openLyricsFinder() {
    const track = player.queue[player.index];
    const box = document.getElementById("lyricsBody");
    if (!track || !box) return;
    /* Ответ на ещё идущую загрузку текста не должен заменить это окно. */
    showRemoveLyrics(false);
    lyrics.path = null;
    lyrics.lines = [];
    lyrics.index = -1;
    box.classList.remove("has-lyrics", "is-synced", "is-empty");
    updateSyncButton();

    const panel = document.createElement("div");
    panel.className = "lyrics-finder";

    const search = document.createElement("div");
    search.className = "row";
    const field = document.createElement("input");
    field.type = "search";
    field.className = "grow";
    field.value = `${track.artist || ""} ${track.title || ""}`.trim();
    field.setAttribute("aria-label", "Что искать");
    const go = document.createElement("button");
    go.className = "primary";
    go.textContent = "Искать";
    search.append(field, go);

    const note = document.createElement("p");
    note.className = "lyric-note";
    const list = document.createElement("div");
    list.className = "rows";

    const own = document.createElement("textarea");
    own.placeholder = "Или вставь свой текст. Строки с метками [01:23.45] будут с таймингами.";
    const ownRow = document.createElement("div");
    ownRow.className = "row";
    const save = document.createElement("button");
    save.className = "ghost grow";
    save.textContent = "Сохранить свой текст";
    const cancel = document.createElement("button");
    cancel.className = "ghost";
    cancel.textContent = "Отмена";
    /* Закрыть — показать текст того, что играет сейчас: трек мог смениться. */
    const close = () => loadLyrics(player.queue[player.index] || track, true);
    cancel.onclick = close;
    ownRow.append(save, cancel);

    panel.append(search, note, list, own, ownRow);
    box.replaceChildren(panel);
    markLyricsTop(box);

    const post = async (url, body) => {
        const r = await fetch(url, {
            method: "POST",
            headers: { ...headers(), "Content-Type": "application/json" },
            body: JSON.stringify(body),
        });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(data.detail || ("Ошибка " + r.status));
        return data;
    };

    /* Пустой запрос — сервер ищет по тегам трека; иначе — ровно то, что ввели.
     * Рисует только последний поиск: первый (по тегам) идёт дольше, и его
     * ответ приходил поверх поправленного запроса. */
    let runTicket = 0;
    const run = async (query) => {
        const ticket = ++runTicket;
        note.textContent = "Ищу…";
        list.replaceChildren();
        try {
            const url = "/api/lyrics/candidates?path=" + encodeURIComponent(track.path)
                + (query ? "&q=" + encodeURIComponent(query) : "");
            const r = await fetch(url, { headers: headers() });
            const data = await r.json().catch(() => ({}));
            if (ticket !== runTicket) return;
            if (!r.ok) throw new Error(data.detail || ("Ошибка " + r.status));
            const found = data.candidates || [];
            note.textContent = found.length
                ? "Выбери подходящий — длина рядом с названием"
                : "В каталоге ничего нет. Поправь запрос или вставь свой текст ниже.";
            for (const item of found) list.appendChild(choiceRow(item));
        } catch (e) {
            if (ticket === runTicket) note.textContent = humanError(e);
        }
    };

    const choiceRow = (item) => {
        const row = document.createElement("button");
        row.className = "track lyrics-choice" + (item.fits ? " fits" : "");
        const info = document.createElement("div");
        info.className = "track-info";
        const title = document.createElement("div");
        title.className = "track-title";
        title.textContent = `${item.artist} — ${item.title}`;
        const meta = document.createElement("div");
        meta.className = "track-artist";
        meta.textContent = [
            item.duration ? formatTime(item.duration) : "",
            item.synced ? "с таймингами" : "без таймингов",
            item.preview,
        ].filter(Boolean).join(" · ");
        info.append(title, meta);
        row.appendChild(info);
        row.onclick = async () => {
            note.textContent = "Беру этот…";
            try {
                await post("/api/lyrics/choose", { path: track.path, id: item.id });
                close();
            } catch (e) {
                note.textContent = humanError(e);
            }
        };
        return row;
    };

    go.onclick = () => run(field.value.trim());
    field.onkeydown = (event) => { if (event.key === "Enter") go.click(); };
    save.onclick = async () => {
        if (!own.value.trim()) { note.textContent = "Сначала вставь текст"; return; }
        try {
            await post("/api/lyrics/custom", { path: track.path, text: own.value });
            close();
        } catch (e) {
            note.textContent = humanError(e);
        }
    };
    run("");
}

function highlightLyric(force) {
    if (!lyrics.lines.length || !lyrics.box) return;
    const at = typeof mixHeardTime === "function" ? mixHeardTime(player.audio) : player.audio.currentTime || 0;

    let i = lyrics.index;
    /* Перемотали назад — начинаем счёт заново. */
    if (i >= 0 && lyrics.lines[i] && lyrics.lines[i].at > at) i = -1;
    while (i + 1 < lyrics.lines.length && lyrics.lines[i + 1].at <= at) i += 1;
    if (i === lyrics.index && !force) return;
    lyrics.index = i;

    const rows = lyrics.box.querySelectorAll(".lyric");
    /* «is-now», а не «now»: .now — это правая панель, и в широкой раскладке её
     * фон с рамкой ложились на звучащую строку. */
    rows.forEach((row, n) => row.classList.toggle("is-now", n === i));
    /* Пролистал сам — не выдёргиваем обратно: человек читает не ту строку, что
     * звучит, и это его право. Вернуть слежение можно кнопкой. */
    if (!lyrics.follow) return;
    if (i >= 0 && rows[i]) {
        const row = rows[i];
        const wanted = row.offsetTop - lyrics.box.clientHeight / 2 + row.clientHeight / 2;
        /* Прыжок дальше экрана — сразу, соседняя строка — плавно. */
        const far = Math.abs(lyrics.box.scrollTop - wanted) > lyrics.box.clientHeight;
        lyrics.box.scrollTo({ top: Math.max(0, wanted), behavior: far ? "instant" : "smooth" });
    }
}

/* ---------------- Текст: кнопка и слежение ---------------- */

const REMOVE_LYRICS_LABEL = "Удалить текст";
let removeLyricsArmed = null;  // таймер второго нажатия

function disarmRemoveLyrics() {
    clearTimeout(removeLyricsArmed);
    removeLyricsArmed = null;
    const button = document.getElementById("lyricsRemove");
    if (button) button.textContent = REMOVE_LYRICS_LABEL;
}

function showRemoveLyrics(on) {
    disarmRemoveLyrics();
    const button = document.getElementById("lyricsRemove");
    if (button) button.hidden = true;
    const find = document.getElementById("lyricsFind");
    if (find) find.hidden = on;
    const wrong = document.getElementById("lyricsWrong");
    if (wrong) wrong.hidden = !on;
}

/* «Текст неверный?» — показать «Найти текст» и «Удалить текст». */
function showLyricsFix() {
    const wrong = document.getElementById("lyricsWrong");
    if (wrong) wrong.hidden = true;
    const find = document.getElementById("lyricsFind");
    if (find) find.hidden = false;
    const button = document.getElementById("lyricsRemove");
    if (button) { button.hidden = false; button.focus({ preventScroll: true }); }
}

/* «Удалить текст»: найденный не тот — убрать. Сервер запоминает это как
 * выбор, так что обход фонотеки его не вернёт; «Найти текст» остаётся. */
async function removeLyrics() {
    const track = player.queue[player.index];
    const box = document.getElementById("lyricsBody");
    if (!track || !box) return;
    const button = document.getElementById("lyricsRemove");
    /* Второе нажатие: текст мог быть вставлен руками, и вернуть его нечем. */
    if (button && !removeLyricsArmed) {
        button.textContent = "Точно удалить?";
        removeLyricsArmed = setTimeout(disarmRemoveLyrics, 4000);
        return;
    }
    disarmRemoveLyrics();
    if (button) button.disabled = true;
    try {
        const r = await fetch("/api/lyrics/remove", {
            method: "POST",
            headers: { ...headers(), "Content-Type": "application/json" },
            body: JSON.stringify({ path: track.path }),
        });
        if (!r.ok) {
            const data = await r.json().catch(() => ({}));
            throw new Error(data.detail || ("ошибка " + r.status));
        }
        /* Скачанный трек хранит свою копию текста — иначе без сети он вернётся. */
        if (typeof isDownloaded === "function" && isDownloaded(track.path) && typeof saveExtras === "function") {
            saveExtras(track.path).catch(() => {});
        }
        loadLyrics(player.queue[player.index] || track, true);
    } catch (e) {
        setPlayerNote("Текст не убран: " + humanError(e));
    } finally {
        if (button) button.disabled = false;
    }
}

function updateSyncButton() {
    const button = document.getElementById("lyricsSync");
    if (button) button.hidden = lyrics.follow || !lyrics.lines.length;
}

function resyncLyrics() {
    lyrics.follow = true;
    updateSyncButton();
    highlightLyric(true);
}

/* Откуда пришли в текст. Закрывая его, возвращаемся туда же: раньше выход
 * всегда вёл в фонотеку — читал текст, закрыл, и ты не там, где был. */
/* Ручную прокрутку узнаём по самому действию человека — колесо, палец,
 * клавиши, перетаскивание полосы, — а не по событию scroll. Своя плавная
 * прокрутка к строке тоже шлёт scroll, и отличать её по времени (700 мс)
 * перестало работать, когда строки стали крупнее: далёкий прыжок длится
 * дольше, и слежение выключалось само. */
/* Верхний край текста тает, только когда есть что прятать (style.css,
 * .is-at-top). Отскок айфона даёт scrollTop меньше нуля — это тоже верх. */
function markLyricsTop(box) {
    box.classList.toggle("is-at-top", box.scrollTop <= 1);
}

function watchLyricsScroll() {
    const box = document.getElementById("lyricsBody");
    if (!box) return;
    markLyricsTop(box);
    box.addEventListener("scroll", () => markLyricsTop(box), { passive: true });
    const byHand = () => {
        if (!lyrics.follow || !lyrics.lines.length) return;
        lyrics.follow = false;
        updateSyncButton();
    };
    box.addEventListener("wheel", byHand, { passive: true });
    box.addEventListener("touchmove", byHand, { passive: true });
    box.addEventListener("keydown", (event) => {
        if (["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End"].includes(event.key)) byHand();
    });
    /* Полоса прокрутки: нажатие по самому блоку, но не по строке. */
    box.addEventListener("pointerdown", (event) => {
        /* Только полоса: пустые поля и промежутки между строками — тоже сам
         * блок, и касание мимо строки выключало слежение. */
        if (event.target === box && event.offsetX >= box.clientWidth) byHand();
    });
}

watchLyricsScroll();

/* Энергия словом, а не числом (аудит 19.11, п. 17): «0.53 энергия»
 * слушателю ничего не говорит. Пороги — трети фонотеки 20.11.2026
 * (audio_features: 0,39 и 0,475), так каждое слово встречается одинаково
 * часто. */
const ENERGY_CALM = 0.39;
const ENERGY_LIVELY = 0.475;
function energyWord(energy) {
    if (typeof energy !== "number" || !Number.isFinite(energy)) return null;
    return energy < ENERGY_CALM ? "спокойная" : energy < ENERGY_LIVELY ? "средняя" : "бодрая";
}

function renderFacts(facts) {
    const box = document.getElementById("nowFacts");
    box.replaceChildren();
    for (const [value, label] of facts) {
        const cell = document.createElement("div");
        cell.className = "now-fact" + (value === null ? " is-unknown" : "");
        const big = document.createElement("b");
        // Not measured yet. A dash says that; a zero would say the track has
        // no tempo, which is a different and wrong claim.
        big.textContent = value === null ? "—" : String(value);
        const small = document.createElement("small");
        small.textContent = label;
        cell.append(big, small);
        box.appendChild(cell);
    }
}

/* Перемотка — ползунок в секундах. Пока его тянут, воспроизведение его не
 * дёргает обратно: тянешь к третьей минуте, а timeupdate возвращает бегунок
 * туда, где играет. Сама перемотка — по отпусканию (change), а не на каждое
 * движение: иначе каждый пиксель пути был бы отдельным запросом к файлу. */
let seekDragging = false;
/* Застревание (04.11.2026, скриншоты в задачах): перемотали на 1:19, звук
 * пошёл оттуда, а время и бегунок встали — плеер так и считал, что ползунок
 * тянут. Признак снимали только change и pointerup/blur самого ползунка, а
 * отпускание может прийти мимо него. Теперь кнопка отслеживается по всему окну,
 * а без нажатой кнопки и без движения дольше секунды тянуть нечему. */
let seekPointerDown = false;
let seekInputAt = 0;
const SEEK_IDLE_MS = 1000;

function seekStillDragging() {
    if (seekDragging && !seekPointerDown && Date.now() - seekInputAt > SEEK_IDLE_MS) seekDragging = false;
    return seekDragging;
}

function paintSeek(done, total) {
    const slider = document.getElementById("playerSeek");
    if (!slider) return;
    slider.max = String(Math.max(0, Math.floor(total)));
    if (!seekDragging) slider.value = String(Math.floor(done));
    const shown = seekDragging ? Number(slider.value) : done;
    slider.style.setProperty("--seek", total ? String(Math.min(1, shown / total)) : "0");
    slider.setAttribute("aria-valuetext", `${formatTime(shown)} из ${formatTime(total)}`);
}

function renderProgress() {
    seekStillDragging();
    /* Очередь вернулась после перезапуска, звука ещё нет: показать место, с
     * которого «играть» продолжит, а не 0:00. */
    const waiting = !player.audio.getAttribute("src") && player.resumeAt > 0;
    const track = player.queue[player.index];
    /* Трек сменили, звук ещё прежний: показывать начало нового, а не время старого. */
    const switching = player.switching;
    const done = switching ? 0 : waiting ? player.resumeAt : (player.audio.currentTime || 0);
    /* Длина бывает Infinity (поток без заголовка длины) — перематывать нечего. */
    const total = !switching && Number.isFinite(player.audio.duration) ? player.audio.duration
        : ((waiting || switching) && track && track.duration > 0 ? track.duration : 0);
    paintSeek(done, total);
    if (!seekDragging) document.getElementById("playerElapsed").textContent = formatTime(done);
    document.getElementById("playerTotal").textContent = formatTime(total);
}

/* Очередь вернулась после перезапуска, звука ещё нет: место и длина — из
 * памяти, и перемотка меняет место, с которого «играть» начнёт. */
function notLoadedYet() {
    return !player.switching && !player.audio.getAttribute("src") && Boolean(player.queue[player.index]);
}

function seekTotal() {
    const total = notLoadedYet() ? player.queue[player.index].duration : player.audio.duration;
    return Number.isFinite(total) && total > 0 ? total : 0;
}

function seekPosition() {
    return (notLoadedYet() ? player.resumeAt : player.audio.currentTime) || 0;
}

function previewSeek(value) {
    seekDragging = true;
    seekInputAt = Date.now();
    const total = seekTotal();
    paintSeek(Number(value), total);
    document.getElementById("playerElapsed").textContent = formatTime(Number(value));
}

function commitSeek(value) {
    seekDragging = false;
    const total = seekTotal();
    if (typeof journal === "function") journal("player:seek", { from: +seekPosition().toFixed(1), to: Number(value) || 0 });
    const to = Math.min(total, Math.max(0, Number(value) || 0));
    if (total && notLoadedYet()) player.resumeAt = to;
    else if (total) player.audio.currentTime = to;
    renderProgress();
}

/* Отпустили ползунок там же, где взяли: input был, а change — нет, и
 * ползунок с временем застывали до следующей перемотки. change приходит сразу
 * после отпускания; если за 300 мс его не было — перемотки не было. */
(function releaseSeekWithoutChange() {
    const slider = document.getElementById("playerSeek");
    if (!slider) return;
    const release = () => setTimeout(() => {
        /* За 300 мс успели взять ползунок снова — это уже новое движение. */
        if (!seekDragging || seekPointerDown) return;
        seekDragging = false;
        renderProgress();
    }, 300);
    slider.addEventListener("pointerdown", () => { seekPointerDown = true; });
    slider.addEventListener("blur", release);
    /* Отпустить кнопку можно где угодно — над ползунком, рядом, за окном. */
    const up = () => {
        if (!seekPointerDown) return;
        seekPointerDown = false;
        release();
    };
    for (const name of ["pointerup", "pointercancel"]) window.addEventListener(name, up, true);
    window.addEventListener("blur", up);
})();

/* Стрелки — на пять секунд, а не на одну, как у ползунка по умолчанию:
 * секунда на слух не отличается от «ничего не произошло». */
function seekByKey(event) {
    const step = { ArrowLeft: -5, ArrowDown: -5, ArrowRight: 5, ArrowUp: 5 }[event.key];
    if (!step || !seekTotal()) return;
    event.preventDefault();
    commitSeek(seekPosition() + step);
}

/* Сменился только играющий трек, списки те же: снять отметку с прежних строк и
 * поставить новым. Обход всех строк (в «Monday» их 1100, дважды на смену трека)
 * с проверкой скачанного — для перерисованных списков, ниже. */
function movePlayingRow() {
    const current = player.queue[player.index];
    const now = new Set(current
        ? document.querySelectorAll(`[data-track-path="${CSS.escape(current.path)}"]`) : []);
    for (const row of document.querySelectorAll(".is-playing[data-track-path]")) {
        if (!now.has(row)) row.classList.remove("is-playing");
    }
    for (const row of now) row.classList.add("is-playing");
}

function markPlayingRow() {
    const current = player.queue[player.index];
    for (const row of document.querySelectorAll("[data-track-path]")) {
        row.classList.toggle("is-playing", !!current && row.dataset.trackPath === current.path);
        row.classList.toggle("is-offline", isDownloaded(row.dataset.trackPath));
    }
}

/* ---------------- Playlists ---------------- */

/* Последний ответ /api/playlists: из него строятся рельса слева и, на
 * телефоне, список в меню «Ещё». Своей страницы у подборок нет с 30.09.2026. */
let knownPlaylists = [];
/* Чем кончился последний запрос: пустой список без ответа — это «не
 * загрузилось», а не «подборок нет». null — ответа ещё не было. */
let playlistsLoaded = null;

async function playlists() {
    try {
        const r = await fetch("/api/playlists", { headers: headers() });
        if (!r.ok) throw new Error("Ошибка " + r.status);
        knownPlaylists = favouritesFirst(await r.json());
        playlistsLoaded = true;
        renderRail(knownPlaylists);
        favouritesListed(knownPlaylists);
    } catch (e) {
        /* the next poll retries */
        if (playlistsLoaded) return;
        playlistsLoaded = false;
        renderRail(knownPlaylists);
    }
}

/* Те же подборки строками в рельсе — с обложкой.
 *
 * Раньше здесь были только название и счётчик: считалось, что в 232 пикселя
 * обложка не влезет. Влезает: 34 пикселя слева, текст рядом. Подборку узнаёшь
 * по картинке быстрее, чем читаешь название. */
let railSignature = "";

/* Какая подборка подсвечена в рельсе: открытая сейчас, а не последняя
 * открытая — player.playlist остаётся и после ухода на другой экран. */
function railOpenPlaylist() {
    return activeView === "viewPlaylist" && player.playlist ? player.playlist.name : null;
}

function renderRail(data) {
    const rail = document.getElementById("railPlaylists");
    if (!rail) return;
    const open = railOpenPlaylist();
    /* Опрос раз в 30 с пересобирал рельсу целиком, и фокус клавиатуры с
     * подборки улетал на страницу. Ничего не поменялось — не трогаем. */
    const signature = JSON.stringify([open, data.map(p => [p.name, p.tracks])]);
    if (signature === railSignature && rail.childElementCount === data.length) return;
    railSignature = signature;
    rail.replaceChildren();
    for (const p of data) {
        const item = document.createElement("button");
        item.className = "rail-item" + (p.name === open ? " is-active" : "");
        item.onclick = () => openPlaylist(p.name);
        /* В узкой рельсе видна только обложка или буква — имя в подсказке. */
        const label = playlistLabel(p.name);
        item.title = label;
        item.setAttribute("aria-label", label);

        const art = document.createElement("span");
        art.className = "rail-art";
        art.textContent = p.name === FAVOURITES ? "♥" : p.name.slice(0, 1).toUpperCase();
        loadPlaylistCover(art, p.name);

        const text = document.createElement("span");
        text.className = "rail-text";
        const name = document.createElement("b");
        name.textContent = playlistTitle(p.name);
        markFavouriteTitle(name, p.name);
        const count = document.createElement("small");
        count.textContent = playlistSubtitle(p.name, p.tracks);
        text.append(name, count);

        item.append(art, text);
        rail.appendChild(item);
    }
}

/* Обложка подборки — тоже не <img src>.
 *
 * Правило то же, что абзацем выше про обложку играющего трека: /api/…/cover
 * требует токен, а атрибут src заголовков не несёт. Здесь это правило забыли
 * применить, и обе обложки подборок молча получали 401: сначала срабатывал
 * onerror, потом вместо картинки показывалась первая буква названия. Снаружи
 * это выглядело как «обложка не ставится», хотя на сервере она лежала целая.
 *
 * Ссылка на объект освобождается сразу после отрисовки: картинка к этому
 * моменту уже декодирована, держать ссылку дальше незачем.
 */
/* Первый трек подборки — для её обложки, когда своей нет. Подборка в рельсе
 * и в сетке не загружена; спрашиваем её список один раз за сеанс. */
const firstTrackOf = new Map();

function playlistFirstTrack(name) {
    if (player.playlist && player.playlist.name === name && player.playlist.entries.length) {
        return Promise.resolve(player.playlist.entries[0].path);
    }
    /* Первый трек есть в списке подборок — без запроса всего списка треков. */
    const known = knownPlaylists.find((p) => p.name === name);
    if (known && "first" in known) return Promise.resolve(known.first);
    if (!firstTrackOf.has(name)) {
        /* Сбой (нет сети, ноутбук спит) не запоминается: иначе буква вместо
         * обложки стояла до перезагрузки, хотя сеть давно вернулась. */
        const failed = () => { firstTrackOf.delete(name); return null; };
        firstTrackOf.set(name, fetch("/api/playlists/" + encodeURIComponent(name) + "/tracks", { headers: headers() })
            .then(r => (r.ok ? r.json().then(data => (data && data.entries && data.entries[0] ? data.entries[0].path : null))
                : failed()))
            .catch(failed));
    }
    return firstTrackOf.get(name);
}

function loadPlaylistCover(host, name) {
    /* Шапка одна на все подборки: поздний ответ прежней её не трогает. */
    const ticket = host._playlistCover = {};
    const mine = () => host._playlistCover === ticket;
    /* Первая буква или цифра, а не первый знак: у умных подборок это «★». */
    const letter = () => {
        if (!mine()) return;
        host.classList.remove("is-heart"); host.replaceChildren();
        /* «Любимое» без обложки — сердце, а не «M» от имени файла Monday. */
        /* Сердце на обложке — у названия рядом ♥ не нужен (.fav-title). */
        host.classList.toggle("is-heart", name === FAVOURITES);
        host.textContent = name === FAVOURITES ? "♥" : (name.match(/[\p{L}\p{N}]/u) || [name])[0].slice(0, 1).toUpperCase();
    };
    /* Что известно из списка подборок: есть ли своя обложка и первый трек. */
    const known = knownPlaylists.find((p) => p.name === name);
    /* Своей обложки нет — обложка первого трека, как в «Обложке»; нет и её —
     * буква. */
    /* Список подборки берём, только когда её обложка на экране: в рельсе на
     * телефоне её не видно вовсе, а «Monday» — это 150 КБ. */
    const fallback = () => whenCoverVisible(host, fallbackNow);
    /* Шапка подборки — в цвет своей обложки (look.js). */
    const tint = (url) => { if (host.id === "playlistCover") setPageTint("viewPlaylist", url); };
    tint(null);
    const fallbackNow = (signal) => playlistFirstTrack(name).then(path => {
        if (!path) { letter(); return; }
        return coverUrl(`track:${THUMB_LARGE}:${path}`, "/api/cover?path=" + encodeURIComponent(path) + "&size=" + THUMB_LARGE, signal)
            .then(url => {
                if (!url) { letter(); return; }
                if (!mine()) return;
                const img = document.createElement("img");
                img.alt = "";
                img.onerror = letter;
                img.src = url;
                host.classList.remove("is-heart"); host.replaceChildren(img);
                tint(url);
            })
            .catch((error) => {
                if (error && error.name === "AbortError") return false;  // ушла с экрана
                letter();
                return true;
            });
    });
    /* Пока грузится — пустой цветной квадрат, а не буква: буква на долю
     * секунды и потом обложка читалась как мигание. Буква — только когда
     * обложки нет совсем. */
    host.classList.remove("is-heart"); host.replaceChildren();
    /* Своей обложки нет — и спрашивать её незачем (был 404 на каждый показ). */
    if (known && known.cover === false) { fallback(); return; }
    /* Через общий кэш обложек: рельс перерисовывается каждым опросом, и без
     * него обложка подборки мигала бы на букву несколько раз в минуту. */
    coverUrl("playlist:" + name, "/api/playlists/" + encodeURIComponent(name) + "/cover")
        .then(url => {
            if (!mine()) return;
            if (!url) { fallback(); return; }
            const img = document.createElement("img");
            img.alt = "";
            img.onerror = letter;
            img.src = url;
            host.classList.remove("is-heart"); host.replaceChildren(img);
            tint(url);
        })
        .catch(letter);
}

/* Возвращает true, если подборка открылась. Пока она грузилась, человек мог
 * уйти в другой раздел или открыть другую подборку — тогда этот ответ уже
 * не нужен, и возвращать его на экран подборки нельзя. */
async function openPlaylist(name) {
    const mine = ++navigation;
    const fail = (text) => {
        if (mine !== navigation) return false;
        showToast(text, { owner: "playlist", action: { label: "Повторить", run: () => openPlaylist(name) } });
        return false;
    };
    let data;
    try {
        const r = await fetch("/api/playlists/" + encodeURIComponent(name) + "/tracks", { headers: headers() });
        if (!r.ok) return fail("Не удалось открыть подборку");
        data = await r.json();
    } catch (e) {
        return fail("Не удалось открыть подборку: " + humanError(e));
    }
    if (mine !== navigation) return false;
    player.playlist = withPendingEdit(data);
    /* Пояснение («Убрано: … Вернуть») — про прежнюю подборку, здесь ему не место. */
    setPlaylistNote("");
    togglePlaylistEdit(false);
    switchView("viewPlaylist");
    /* Заголовок — имя подборки, и перезагрузка вернёт в неё же. */
    setViewTitle(player.playlist.name);
    try { localStorage.setItem(PLAYLIST_KEY, player.playlist.name); } catch (e) { /* приватное окно */ }
    renderPlaylist();
    const edit = pendingEdit(name);
    if (edit && edit.conflict) showEditConflict(name);
    else if (edit) setPlaylistNote("Есть правка без сети — уйдёт, когда сеть вернётся.");
    return true;
}

/* Переименовать и удалить — под шапкой подборки по кнопке «Изменить».
 * Раньше это стояло после всех треков: в «Monday» — за тысячей строк. */
function togglePlaylistEdit(force) {
    const card = document.getElementById("playlistEdit");
    const button = document.getElementById("playlistEditToggle");
    if (!card) return;
    card.hidden = force === undefined ? !card.hidden : !force;
    /* «Любимое ♥» — это файл Monday: переименуешь — сердце молча отвяжется
     * (от имени зависит и скачанная на айфон копия). Ни переименовать, ни удалить. */
    if (player.playlist && player.playlist.name === FAVOURITES) card.hidden = true;
    if (card.hidden) resetPlaylistDelete();
    if (button) button.setAttribute("aria-expanded", String(!card.hidden));
    if (!card.hidden) {
        const field = document.getElementById("playlistRename");
        if (field && player.playlist) field.value = player.playlist.name;
    }
}

function renderPlaylist() {
    const pl = player.playlist;
    if (!pl) return;
    /* Меню строки лежит в body и пережило бы пересборку строк, сохранив
     * старый номер трека. */
    if (openMenu && document.getElementById("playlistTracks").contains(openMenu.button)) closeTrackMenu();
    // Monday открыта и, может, поправлена в ней же — сердце в плеере с ней заодно.
    if (pl.name === FAVOURITES) syncFavourites(pl);

    markFavouriteTitle(document.getElementById("playlistName"), pl.name).textContent = playlistTitle(pl.name);
    const editToggle = document.getElementById("playlistEditToggle");
    if (editToggle) editToggle.hidden = pl.name === FAVOURITES;
    const seconds = pl.entries.reduce((sum, e) => sum + (e.duration > 0 ? e.duration : 0), 0);
    document.getElementById("playlistCount").textContent =
        tracksWord(pl.entries.length) + (seconds ? ", " + humanLength(seconds) : "")
        + (isAutoPlaylist(pl.name) ? " · " + AUTO_PLAYLIST_NOTE : "");

    // Играть нечего — кнопки не обещают.
    for (const play of document.querySelectorAll("#viewPlaylist .playlist-meta .o-capsule")) play.disabled = !pl.entries.length;

    const art = document.getElementById("playlistCover");
    art.replaceChildren();
    art.textContent = pl.name === FAVOURITES ? "♥" : pl.name.slice(0, 1).toUpperCase();
    loadPlaylistCover(art, pl.name);

    const box = document.getElementById("playlistTracks");
    box.replaceChildren();
    pl.entries.forEach((entry, position) => box.appendChild(playlistTrackRow(entry, position)));
    /* Пустая — сказать, как наполнить: «0 треков» и пустота под поиском
     * выглядели поломкой (тест на айфоне 24.10). */
    if (!pl.entries.length) {
        const hint = document.createElement("div");
        hint.className = "empty playlist-empty";
        const text = document.createElement("p");
        text.textContent = "Пусто. Трек добавляется так: «⋯» у трека → «В подборку…».";
        const go = document.createElement("button");
        go.className = "ghost";
        go.type = "button";
        go.textContent = "В фонотеку";
        go.onclick = () => switchView("viewLibrary");
        hint.append(text, go);
        box.appendChild(hint);
    }
    applyPlaylistView();
    filterOpenPlaylist();
    markPlayingRow();
    renderPlaylistOffline();
    renderClipsNote();
    if (typeof renderPlaylistSimilar === "function") renderPlaylistSimilar(pl);
    markAppReady();
}

const DRAG_TYPE = "application/x-ls-index";

/* The row carries its index, not its path: nineteen tracks in Monday.m3u
 * appear twice, so a path does not identify a line. */
function playlistTrackRow(entry, position) {
    const row = document.createElement("div");
    row.className = "track playlist-track";
    /* Пальцем перетаскивание начиналось бы с долгого нажатия — там теперь меню
     * (в нём «Выше» и «Ниже»). */
    row.draggable = !window.matchMedia("(hover: none) and (pointer: coarse)").matches;
    row.dataset.index = String(position);
    row.dataset.trackPath = entry.path;
    row.track = entry;

    /* Свой тип данных, а не text/plain: брошенный на строку текст, ссылка
     * или файл давали Number("") = 0, и первый трек подборки уезжал на место
     * строки. Чужое перетаскивание строка теперь просто не принимает. */
    row.addEventListener("dragstart", e => {
        e.dataTransfer.setData(DRAG_TYPE, String(position));
        e.dataTransfer.effectAllowed = "move";
        row.classList.add("is-dragging");
    });
    row.addEventListener("dragend", () => row.classList.remove("is-dragging"));
    row.addEventListener("dragover", e => {
        if (!Array.from(e.dataTransfer.types).includes(DRAG_TYPE)) return;
        e.preventDefault();
        row.classList.add("is-over");
    });
    row.addEventListener("dragleave", () => row.classList.remove("is-over"));
    row.addEventListener("drop", e => {
        row.classList.remove("is-over");
        const raw = e.dataTransfer.getData(DRAG_TYPE);
        if (!/^\d+$/.test(raw)) return;
        e.preventDefault();
        moveTrack(Number(raw), position);
    });

    /* С клавиатуры и для экранного диктора строка — кнопка «играть», как в
     * очереди: Enter включает трек. Пробел остаётся за паузой. */
    row.setAttribute("role", "button");
    row.tabIndex = 0;
    row.onkeydown = (event) => {
        if (event.key !== "Enter" || event.target !== row) return;
        event.preventDefault();
        info.click();
    };

    // Обложка — как во всех остальных списках.
    const cover = document.createElement("div");
    cover.className = "cover";
    loadTrackCover(cover, entry.path);

    const info = document.createElement("div");
    info.className = "track-info";
    info.onclick = () => playFromPlaylist(position);
    /* Обложка — тоже строка (аудит 19.11, п. 1); меню строки — нет. */
    cover.onclick = () => playFromPlaylist(position);
    // Как в фонотеке: название, под ним артист, длительность справа.
    const names = trackNames(entry);
    const title = document.createElement("div");
    title.className = "track-title";
    title.textContent = names.title;
    if (player.playlist && player.playlist.name !== FAVOURITES) loveMark(title, entry.path);
    info.appendChild(title);
    if (names.artist) {
        const who = document.createElement("div");
        who.className = "track-artist";
        fillArtistLinks(who, names.artist, entry.path);
        info.appendChild(who);
    }
    if (entry.duration > 0) {
        const meta = document.createElement("div");
        meta.className = "track-artist track-duration";
        meta.textContent = formatTime(entry.duration);
        info.appendChild(meta);
    }

    /* Пять кнопок подряд у каждой строки — это пять кнопок, умноженные на
     * тысячу треков: ряд значков, в котором нечего читать. Всё то же самое
     * теперь живёт за одной кнопкой, и там у действий есть названия словами.
     * Перетаскивание никуда не делось — оно быстрее любого меню, когда
     * двигать надо на строку-другую. */
    const more = smallButton("⋯", "Что сделать с треком", (event) => {
        event.stopPropagation();
        openTrackMenu(more, position);
    });
    more.setAttribute("aria-haspopup", "menu");
    more.setAttribute("aria-expanded", "false");

    /* Точек-ручки слева больше нет (30.09.2026): тащится вся строка —
     * зажать и вести мышью. */
    row.append(cover, info, more);
    return row;
}

/* ---------------- Меню строки ----------------
 *
 * Открытое меню одно на весь список: два раскрытых меню — это вопрос «какое
 * из них про этот трек».
 */
let openMenu = null;

function closeTrackMenu() {
    if (!openMenu) return;
    const { menu, button } = openMenu;
    menu.remove();
    button.setAttribute("aria-expanded", "false");
    openMenu = null;
    document.removeEventListener("keydown", menuKeydown, true);
    document.removeEventListener("pointerdown", menuPointerDown, true);
    document.removeEventListener("scroll", menuScrolled, true);
    /* Поле ушло вместе с окошком, а focusout у удалённого не бывает. */
    if (typeof refreshKeyboardState === "function") refreshKeyboardState();
}

/* Меню с role=menu ждут стрелок: вверх/вниз по пунктам, Home/End — к краям.
 * Tab уводит фокус из меню — тогда меню закрывается, а не висит брошенным. */
function menuKeydown(event) {
    if (openMenu && ["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
        const items = [...openMenu.menu.querySelectorAll(".row-menu-item:not([disabled])")];
        if (!items.length || openMenu.menu.querySelector("input:focus")) return;
        event.preventDefault();
        const at = items.indexOf(document.activeElement);
        const next = event.key === "Home" ? 0
            : event.key === "End" ? items.length - 1
            : event.key === "ArrowDown" ? (at + 1) % items.length
            : (at - 1 + items.length) % items.length;
        items[next].focus();
        return;
    }
    if (event.key === "Tab" && openMenu) {
        const { menu, button } = openMenu;
        /* Меню лежит в конце страницы: Tab с последнего пункта уходил в
         * адресную строку, Shift+Tab с первого — в конец страницы. С края —
         * назад к «⋯», откуда открыли; внутри формы Tab ходит как обычно. */
        /* Фокус не в меню (открыли мышью и ушли) — Tab идёт как обычно. */
        if (!menu.contains(document.activeElement)) { closeTrackMenu(); return; }
        const stops = [...menu.querySelectorAll(
            "button:not([disabled]), input:not([type=hidden]):not([disabled]), select:not([disabled]), textarea:not([disabled]), a[href]")];
        const edge = event.shiftKey ? stops[0] : stops[stops.length - 1];
        if (!stops.length || document.activeElement === edge) {
            event.preventDefault();
            closeTrackMenu();
            if (button.isConnected) button.focus();
            return;
        }
        setTimeout(() => { if (openMenu && openMenu.menu === menu && !menu.contains(document.activeElement)) closeTrackMenu(); });
        return;
    }
    if (event.key !== "Escape") return;
    const button = openMenu && openMenu.button;
    closeTrackMenu();
    /* Возвращаем указатель туда, откуда меню открыли: иначе после Esc фокус
     * оказывается в начале страницы. */
    if (button) button.focus();
}

function menuPointerDown(event) {
    /* contains, а не равенство: нажатие приходит на значок внутри кнопки, и
     * меню закрывалось, а кнопка тут же открывала его снова. */
    if (openMenu && !openMenu.menu.contains(event.target) && !openMenu.button.contains(event.target)) {
        /* Окошко с полем («Новая подборка», «Заменить по ссылке») нажатие
         * мимо только закрывает. Тест 24.10: закрыть «Новую подборку» было
         * нечем, нажатие рядом закрыло её и тут же открыло карточку под
         * пальцем. Обычное меню по-прежнему пропускает нажатие дальше. */
        if (openMenu.menu.tagName === "FORM") swallowClickOf(event.pointerId);
        closeTrackMenu();
    }
}

/* Съесть щелчок именно этого касания — не «следующий за ним по времени»:
 * долгое нажатие иначе пропускало щелчок, а быстрое после прокрутки терялось. */
function swallowClickOf(pointerId) {
    let timer = 0;
    const done = () => {
        clearTimeout(timer);
        document.removeEventListener("click", eat, true);
        document.removeEventListener("pointerup", up, true);
        document.removeEventListener("pointercancel", cancel, true);
    };
    const eat = (event) => { event.preventDefault(); event.stopPropagation(); done(); };
    /* Щелчок приходит сразу за отпусканием; не пришёл — касания он не касается. */
    const up = (event) => {
        if (event.pointerId !== pointerId) return;
        clearTimeout(timer);
        timer = setTimeout(done, 300);
    };
    /* Касание стало прокруткой — щелчка не будет. */
    const cancel = (event) => { if (event.pointerId === pointerId) done(); };
    timer = setTimeout(done, 5000);  // отпускания не дождались (окно ушло в фон)
    document.addEventListener("click", eat, true);
    document.addEventListener("pointerup", up, true);
    document.addEventListener("pointercancel", cancel, true);
}

/* «Отмена» в окошке с полем: на телефоне ни Esc, ни очевидного «мимо». */
function cancelItem(button) {
    const cancel = document.createElement("button");
    cancel.type = "button";
    cancel.className = "row-menu-item row-menu-cancel";
    cancel.textContent = "Отмена";
    cancel.onclick = () => { closeTrackMenu(); button.focus({ preventScroll: true }); };
    return cancel;
}

/* Ошибка в окошке — заметно, а не мелким серым, как подпись над полем. */
function showFormError(note, text) {
    note.setAttribute("role", "alert");  // диктор прочтёт сразу
    note.textContent = text;
    note.classList.toggle("is-error", Boolean(text));
    /* Строка ошибки удлинила окошко — проверить, что оно не ушло под плеер. */
    const form = note.closest("form");
    if (form && !form.classList.contains("more-menu")) keepMenuOnScreen(form);
}

/* Низ — верх того, что прижато к низу окна: полосы плеера и, на телефоне,
 * вкладок. Меряем сами элементы: --tabbar — это calc() с отступом под
 * «чёлку», числом его не прочесть. Большой плеер на весь экран начинается
 * сверху — он не «низ». */
function menuFloor() {
    let floor = window.innerHeight;
    for (const node of document.querySelectorAll("#player, .tabbar")) {
        const rect = node.getBoundingClientRect();
        if (rect.height && rect.top > window.innerHeight / 2) floor = Math.min(floor, rect.top);
    }
    return floor;
}

/* Меню «⋯» строки — поверх страницы, у своей строки. Сначала так было только
 * в полосе «Похоже на любимое» (внутри полосы меню уходило под мини-плеер, а
 * вверх его срезал край полосы). С 20.11 — у всех строк: в меню стало 10–14
 * пунктов, и у строки на телефоне оно вылезало за верх экрана или низом под
 * плеер и вкладки (у строки, наполовину скрытой плеером, — всегда).
 * Под строкой, если до плеера помещается, иначе над ней, иначе — сколько
 * влезет над плеером; не влезает и так — прокручивается внутри себя. */
/* На телефоне пункт меню — 44 точки, и 17 пунктов строки подборки не влезают
 * между «чёлкой» и плеером (прокрутка внутри меню прятала нижние пункты).
 * Длинные группы там — вложенным списком с «‹ Назад». */
function fingerMenus() {
    return window.matchMedia("(pointer: coarse)").matches;
}

function menuGroup(menu, button, label, children) {
    const b = document.createElement("button");
    b.className = "row-menu-item";
    b.textContent = label;
    b.setAttribute("role", "menuitem");
    b.setAttribute("aria-haspopup", "menu");
    b.onclick = () => {
        const before = [...menu.childNodes];
        const back = document.createElement("button");
        back.className = "row-menu-item";
        back.textContent = "‹ Назад";
        back.setAttribute("role", "menuitem");
        back.onclick = () => { menu.replaceChildren(...before); placeMenuBy(menu, button); b.focus(); };
        menu.replaceChildren(back, ...children);
        placeMenuBy(menu, button);
        (children.find((c) => !c.disabled) || back).focus();
    };
    return b;
}

function placeMenuBy(menu, button) {
    menu.classList.add("more-menu");
    document.body.appendChild(menu);
    // По высоте — от строки (меню не закрывает её саму), вбок — от кнопки.
    const box = (button.closest(".track") || button).getBoundingClientRect();
    const own = button.getBoundingClientRect();
    const floor = menuFloor() - 8;
    const ceiling = menuCeiling();
    /* Предел .more-menu (520 точек) рассчитан на длинные списки; меню строки
     * пусть занимает всё место между «чёлкой» и плеером — 14 пунктов на
     * телефоне видны целиком, без прокрутки внутри. */
    menu.style.maxHeight = Math.max(floor - ceiling, 120) + "px";
    const height = menu.offsetHeight;
    // Строка, наполовину скрытая плеером: «над ней» — это над плеером.
    const below = Math.max(box.bottom + 6, ceiling);
    const above = Math.min(box.top - 6, floor);
    let top;
    if (below + height <= floor) top = below;
    else if (above - height >= ceiling) top = above - height;
    // Ни под строкой, ни над ней не помещается — целиком, поверх строки:
    // прокрутка внутри меню на телефоне прятала нижние пункты («Удалить»).
    else top = floor - height;
    top = Math.max(ceiling, Math.min(top, floor - height));
    /* Меню появляется из scale(.96) — пусть растёт от строки: над ней —
     * снизу вверх, иначе первый кадр отрывал его от строки. */
    menu.style.transformOrigin = top + height <= box.top ? "bottom right" : "top right";
    menu.style.left = Math.round(Math.max(8, Math.min(own.right - menu.offsetWidth, window.innerWidth - menu.offsetWidth - 8))) + "px";
    menu.style.top = Math.round(top) + "px";
    /* Колесо мыши прокручивает страницу без pointerdown — меню осталось бы
     * висеть над чужими строками. Прокрутка внутри самого меню — не повод.
     * И событие прокрутки, сделанной ещё до открытия (докатилась инерция,
     * строку подвинули к глазам), — тоже: оно приходит позже нажатия, и меню
     * пропадало, едва открывшись. Закрывает только сдвиг того, что держит
     * строку, с минуты открытия. */
    menu._scrolledFrom = scrollPositions(button);
    document.addEventListener("scroll", menuScrolled, true);
}

function scrollPositions(node) {
    const at = new Map([[document, [window.scrollX, window.scrollY]]]);
    for (let n = node.parentElement; n; n = n.parentElement) at.set(n, [n.scrollLeft, n.scrollTop]);
    return at;
}

function menuScrolled(event) {
    if (!openMenu || openMenu.menu.contains(event.target)) return;
    const from = openMenu.menu._scrolledFrom;
    if (from) {
        const target = event.target === document.documentElement ? document : event.target;
        const was = from.get(target);
        if (!was) return;  // прокрутилось то, в чём строки нет
        const now = target === document ? [window.scrollX, window.scrollY] : [target.scrollLeft, target.scrollTop];
        if (Math.abs(now[0] - was[0]) < 2 && Math.abs(now[1] - was[1]) < 2) return;
    }
    closeTrackMenu();
}

/* Меню, поставленное над кнопкой или под ней, не должно уходить за край:
 * в большом плеере на ноутбуке (окно 603 точки) меню из 14 пунктов уходило
 * верхом на 78 точек, и «Убрать из любимого» было не достать (ревью 20.12).
 * Не помещается — встаёт к краю и листается внутри. Низ — край окна, а не
 * полоса плеера: меню над ней и раньше ложилось поверх, и сдвигать его было
 * незачем (рецензия 20.12). */
function keepMenuInView(menu) {
    const ceiling = menuCeiling();
    const floor = window.innerHeight - 8;
    const room = Math.max(floor - ceiling, 120);
    if (menu.offsetHeight > room) {
        menu.style.maxHeight = room + "px";
        menu.style.overflowY = "auto";
    }
    // По заданным top/bottom, а не по getBoundingClientRect: меню ещё растёт из scale(.96).
    const top = menu.style.top && menu.style.top !== "auto"
        ? parseFloat(menu.style.top)
        : window.innerHeight - parseFloat(menu.style.bottom || "0") - menu.offsetHeight;
    if (top < ceiling) {
        menu.style.bottom = "auto";
        menu.style.top = Math.round(ceiling) + "px";
    } else if (top + menu.offsetHeight > floor) {
        menu.style.top = "auto";
        menu.style.bottom = Math.round(window.innerHeight - floor) + "px";
    }
}

/* Верх, выше которого меню не встаёт: под «чёлкой» и часами пункты не нажать. */
function menuCeiling() {
    const probe = document.createElement("div");
    probe.style.cssText = "position:fixed;top:env(safe-area-inset-top,0px);visibility:hidden";
    document.body.appendChild(probe);
    const top = probe.getBoundingClientRect().top;
    probe.remove();
    return top + 8;
}

/* Меню у нижней строки уходило за край экрана: открываем его вверх, если
 * снизу не помещается. Только для меню, стоящих у своей строки (absolute).
 *
 * Под полосой плеера и вкладками меню не видно — низ там, а не у края окна.
 * Не помещается ни снизу, ни сверху (низкое окно, браузер в масштабе 150 %) —
 * туда, где места больше, а меню прокручивается внутри себя. Раньше страница
 * прокручивалась сама (scrollIntoView), но меню, чей низ под плеером, браузер
 * считает видимым и не двигает.
 *
 * Высота — по разметке (offsetHeight), а не по рамке: меню появляется из
 * scale(.96), и замер на первом кадре давал его на 4 % ниже настоящего —
 * «помещается», а потом низ уходил под плеер. Верх анимация не двигает
 * (transform-origin: top). */
function keepMenuOnScreen(menu) {
    const box = menu.getBoundingClientRect();
    const height = menu.offsetHeight;
    const below = menuFloor() - 8 - box.top;
    if (height <= below) return;
    const anchor = (menu.offsetParent || menu.parentElement).getBoundingClientRect();
    // Вверх меню встаёт низом на 6 точек ниже верха строки (calc(100% - 6px)).
    // Строка сама под мини-плеером — меню поднимается ещё, до его края.
    const lift = Math.max(0, anchor.top + 6 - (menuFloor() - 8));
    const above = anchor.top + 6 - lift - menuCeiling();
    if (height <= above || above > below) {
        menu.style.top = "auto";
        menu.style.bottom = `calc(100% - 6px + ${Math.round(lift)}px)`;
    }
    const room = Math.max(above, below);
    if (height > room) {
        menu.style.maxHeight = Math.max(room, 120) + "px";
        menu.style.overflowY = "auto";
    }
}

function openTrackMenu(button, position) {
    const wasMine = openMenu && openMenu.button === button;
    closeTrackMenu();
    if (wasMine) return;  // повторное нажатие закрывает

    const total = player.playlist.entries.length;
    const menu = document.createElement("div");
    menu.className = "row-menu";
    menu.setAttribute("role", "menu");

    const item = (label, title, onClick, disabled) => {
        const b = document.createElement("button");
        b.className = "row-menu-item";
        b.textContent = label;
        b.setAttribute("role", "menuitem");
        if (title) b.title = title;
        b.disabled = Boolean(disabled);
        /* Строку пересобрали, пока меню было открыто, — номер в нём уже
         * чужой: «Убрать» убрало бы не тот трек. Тогда только закрыть. */
        b.onclick = () => { const live = button.isConnected; closeTrackMenu(); if (live) onClick(); };
        return b;
    };
    const coarse = fingerMenus();
    const group = (label, children) => menuGroup(menu, button, label, children);

    /* В чужом порядке «выше на один» двигало бы не туда, куда видно, —
     * перемещения только в своём порядке подборки. */
    const view = playlistView(player.playlist.name);
    if (view.sort === "own" && !view.reverse) {
        const moves = [
            item("В начало подборки", "", () => moveTrack(position, 0), position === 0),
            item("Выше на один", "", () => moveTrack(position, position - 1), position === 0),
            item("Ниже на один", "", () => moveTrack(position, position + 1), position === total - 1),
            item("В конец подборки", "", () => moveTrack(position, total - 1), position === total - 1),
            /* Прыжок на номер: в подборке на тысячу треков «выше на один» бесполезно,
             * а тащить мышью через весь список — тем более. */
            item("Переместить на место…", "", () => askForPosition(button, position, total)),
        ];
        if (coarse) menu.appendChild(group("Переместить…", moves));
        else menu.append(...moves);
        const separator = document.createElement("div");
        separator.className = "row-menu-line";
        menu.appendChild(separator);
    }
    const entry = player.playlist.entries[position];
    if (entry) {
        menu.appendChild(item("Играть следующим", "", () => enqueue([entry], "next")));
        menu.appendChild(item("В очередь", "", () => enqueue([entry], "queue")));
        if (favouritePaths && !isOutside(entry) && player.playlist.name !== FAVOURITES) {
            menu.appendChild(item(isFavourite(entry) ? "Убрать из любимого" : "В любимое", "",
                () => toggleFavourite(entry)));
        }
    }
    if (entry && !isOutside(entry)) {
        menu.appendChild(item("Радио", "", () => startRadio({ path: entry.path }, entry)));
        const artists = splitArtists(trackNames(entry).artist).slice(0, 3)
            .map((name) => item(`К артисту «${name}»`, "", () => goToArtist(name)));
        if (coarse && artists.length > 1) menu.appendChild(group("К артисту…", artists));
        else menu.append(...artists);
        menu.appendChild(item("К альбому", "", () => goToAlbumOf(entry)));
        /* Просьба 22.11.2026: из подборки (обычно «Любимое») добавить трек в
         * другую и найти его в фонотеке — раньше только через поиск руками. */
        const card = button.closest(".track");
        if (card) menu.appendChild(item("В подборку…", "", () => askAddToPlaylist(card, entry)));
        menu.appendChild(item("Показать в фонотеке", "", () => revealInLibrary(entry)));
    }
    menu.appendChild(item("Заменить по ссылке…", "", () => askForReplacement(button, position)));
    if (canUndoReplacement(entry)) menu.appendChild(item("Откатить замену", "", () => askUndoReplacement(entry)));
    if (entry && !isOutside(entry)) menu.appendChild(item("Запикано — найти чистую", "", () => askCleanVersion(entry)));
    if (offline.supported && entry && !isOutside(entry)) {
        menu.appendChild(item(isDownloaded(entry.path) ? "Убрать с телефона" : "Скачать на телефон", "",
            () => toggleTrackDownload(entry)));
    }
    menu.appendChild(item("Убрать из подборки", "", () => removeAt(position)));
    menu.lastChild.classList.add("is-danger");

    placeMenuBy(menu, button);
    button.setAttribute("aria-expanded", "true");
    openMenu = { menu, button };
    document.addEventListener("keydown", menuKeydown, true);
    document.addEventListener("pointerdown", menuPointerDown, true);
    const first = menu.querySelector(".row-menu-item:not([disabled])");
    if (first) first.focus();
}

/* «⋯» в шапке подборки: всё, кроме «Слушать» и «Перемешать». Кнопки, которые
 * здесь заменены пунктами, лежат в странице скрытыми (#playlistActions):
 * подпись и действие «На телефон» по-прежнему ведёт offline.js. */
function openPlaylistMenu(button) {
    const wasMine = openMenu && openMenu.button === button;
    closeTrackMenu();
    if (wasMine || !player.playlist) return;

    const menu = document.createElement("div");
    menu.className = "row-menu more-menu";
    menu.setAttribute("role", "menu");
    const item = (label, onClick) => {
        const b = document.createElement("button");
        b.className = "row-menu-item";
        b.setAttribute("role", "menuitem");
        b.textContent = label;
        b.onclick = () => { closeTrackMenu(); onClick(); };
        menu.appendChild(b);
        return b;
    };
    item("Обложка…", () => document.getElementById("playlistCoverInput").click());
    const offlineButton = document.getElementById("playlistOffline");
    if (offlineButton && !offlineButton.hidden) {
        item(offlineButton.textContent, () => offlineButton.click()).disabled = offlineButton.disabled;
    }
    /* «Любимое ♥» (Monday) не переименовывается и не удаляется — пунктов нет. */
    const editable = !(player.playlist && player.playlist.name === FAVOURITES);
    if (editable) item("Переименовать…", () => {
        togglePlaylistEdit(true);
        const field = document.getElementById("playlistRename");
        if (field) { field.focus(); field.select(); }
    });
    item("Назад", () => leavePlaylist());
    if (editable) {
        const line = document.createElement("div");
        line.className = "row-menu-line";
        menu.appendChild(line);
        item("Удалить подборку…", () => {
            togglePlaylistEdit(true);
            const del = document.getElementById("playlistDelete");
            if (del && del.isConnected) {
                askDeletePlaylist(del);
                document.getElementById("playlistEdit").scrollIntoView({ block: "nearest" });
            }
        }).classList.add("is-danger");
    }

    document.body.appendChild(menu);
    const box = button.getBoundingClientRect();
    menu.style.left = Math.round(Math.max(8, Math.min(box.left, window.innerWidth - menu.offsetWidth - 8))) + "px";
    if (window.innerHeight - box.bottom > menu.offsetHeight + 12) {
        menu.style.top = Math.round(box.bottom + 6) + "px";
    } else {
        menu.style.top = "auto";
        menu.style.bottom = Math.round(window.innerHeight - box.top + 6) + "px";
    }
    keepMenuInView(menu);
    button.setAttribute("aria-expanded", "true");
    openMenu = { menu, button };
    document.addEventListener("keydown", menuKeydown, true);
    document.addEventListener("pointerdown", menuPointerDown, true);
    menu.querySelector(".row-menu-item:not([disabled])").focus();
}

/* Спрашиваем номер прямо в списке, а не браузерным окном: тем же правилом
 * живёт подтверждение удаления в app.js — родное окно на телефоне слишком
 * легко смахнуть мимоходом, и оно ничего не объясняет. */
/* Замена трека: скачалась не та версия — концертник вместо студийной, дорожка
 * из клипа вместо трека. Даём два пути: ссылка на YouTube или файл с диска.
 * Трек не исчезает и не уезжает в конец — новая версия встаёт на его место,
 * а старая уходит в корзину. Всё после загрузки, на сервере: страницу можно
 * закрыть. */
/* ``options.entry`` — трек не из подборки (играющий, «⋯» большого плеера),
 * ``options.host`` — окошко, куда встаёт форма вместо места под строкой. */
function askForReplacement(button, position, options = {}) {
    const entry = options.entry || (player.playlist ? player.playlist.entries[position] : null);
    closeTrackMenu();
    if (!entry) { if (options.host) options.host.remove(); return; }

    const form = document.createElement("form");
    form.className = "row-menu row-menu-form";

    const label = document.createElement("label");
    label.className = "row-menu-label";
    label.textContent = "Правильная версия: ссылка на YouTube";

    const field = document.createElement("input");
    field.type = "url";
    field.placeholder = "https://youtu.be/…";
    field.className = "row-menu-input";

    const go = document.createElement("button");
    go.type = "submit";
    go.className = "row-menu-item";
    go.textContent = "Заменить по ссылке";

    const or = document.createElement("label");
    or.className = "row-menu-item";
    or.textContent = "…или выбрать файл";
    const picker = document.createElement("input");
    picker.type = "file";
    picker.accept = ".mp3,.m4a,.flac,.opus,.ogg";
    picker.hidden = true;
    picker.onchange = () => {
        if (picker.files && picker.files[0]) sendReplacement(entry.path, null, picker.files[0], {}, entry);
        closeTrackMenu();
    };
    or.appendChild(picker);

    const note = document.createElement("span");
    note.className = "row-menu-label";

    form.onsubmit = async (event) => {
        event.preventDefault();
        const url = field.value.trim();
        /* Пустое молча закрывало окошко — выглядело как «кнопка не работает». */
        if (!url) { showFormError(note, "Вставь ссылку — или выбери файл ниже."); field.focus(); return; }
        /* Сначала — что по ссылке (разбор 19.11.2026): 18.11 замена ссылкой на
         * альбом целиком выглядела как «ничего не произошло». */
        go.disabled = true;
        showFormError(note, "");
        note.textContent = "Смотрю, что по ссылке…";
        let preview;
        try {
            preview = await fetchReplacePreview(entry.path, url);
        } catch (e) {
            go.disabled = false;
            if (form.isConnected) showFormError(note, humanError(e));
            return;
        }
        if (!form.isConnected) return;  // окошко закрыли, пока ждали
        showReplaceChoice(form, button, entry, url, preview);
    };

    form.append(label, field, note, go, or, cancelItem(button));
    if (options.host) {
        options.host.appendChild(form);
    } else {
        button.insertAdjacentElement("afterend", form);
        /* Как и меню: у нижней строки форма уходила под мини-плеер. */
        keepMenuOnScreen(form);
    }
    button.setAttribute("aria-expanded", "true");
    openMenu = { menu: form, button };
    document.addEventListener("keydown", menuKeydown, true);
    document.addEventListener("pointerdown", menuPointerDown, true);
    field.focus();
}

async function fetchReplacePreview(path, url) {
    const r = await fetch("/api/replace/preview?path=" + encodeURIComponent(path) + "&url=" + encodeURIComponent(url),
        { headers: headers() });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.detail || ("Ошибка " + r.status));
    return data;
}

const VIDEO_KINDS = { album: "альбом целиком", clip: "клип", studio: "студийная запись", upload: "загрузка" };

function lengthText(seconds) {
    return seconds > 0 ? formatTime(seconds) : "?";
}

/* Что будет скачано, и выбор: своя ссылка (с главой альбома, если нашлась)
 * или найденная студийная. Свою ссылку молча не подменяем (разбор 19.11.2026). */
function showReplaceChoice(form, button, entry, url, p) {
    const line = (text) => {
        const span = document.createElement("span");
        span.className = "row-menu-label";
        span.textContent = text;
        return span;
    };
    const v = p.video || {};
    const parts = [line(`По ссылке: «${v.title || "?"}» — ${lengthText(v.duration)}, ${VIDEO_KINDS[v.kind] || "ролик"}`
        + (v.chapters ? `, глав ${v.chapters}` : ""))];
    const chapter = p.chapter;
    if (chapter) {
        parts.push(line(`Будет взята глава «${chapter.title}» — ${lengthText(chapter.end - chapter.start)}`
            + (p.at !== null && p.at !== undefined ? ` (по отметке ${formatTime(p.at)})` : " (по названию трека)")));
    } else if (v.chapters) {
        parts.push(line(p.at !== null && p.at !== undefined
            ? "Отметка времени не попала ни в одну главу — скачается весь ролик."
            : "Глава с названием трека не нашлась — скачается весь ролик. Вставь ссылку с отметкой времени нужного трека."));
    }
    if (p.track && p.track.duration) parts.push(line(`Сейчас в фонотеке: ${lengthText(p.track.duration)}`));
    if (p.long) {
        const warn = line(`Это ${lengthText(p.seconds)} — длиннее 10 минут. Точно один трек?`);
        warn.classList.add("is-error");
        parts.push(warn);
    }
    const choose = (label, hint, opts) => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "row-menu-item replace-choice";
        const name = document.createElement("span");
        name.textContent = label;
        const small = document.createElement("small");
        small.textContent = hint;
        b.append(name, small);
        b.onclick = () => {
            closeTrackMenu();
            sendReplacement(entry.path, url, null, opts, entry);
        };
        return b;
    };
    const mine = choose(p.long ? "Да, взять мою ссылку" : "Взять мою ссылку",
        chapter ? `глава «${chapter.title}», ${lengthText(chapter.end - chapter.start)}` : lengthText(p.seconds),
        chapter ? { choice: "link", start: chapter.start, end: chapter.end, title: chapter.title } : { choice: "link" });
    parts.push(mine);
    if (p.studio) {
        parts.push(choose("Взять студийную",
            `«${p.studio.title}» — ${lengthText(p.studio.duration)}${p.studio.explicit ? ", 18+" : ""} (YouTube Music)`,
            { choice: "studio", studio_url: p.studio.url }));
    }
    parts.push(cancelItem(button));
    form.onsubmit = (event) => event.preventDefault();
    form.replaceChildren(...parts);
    keepMenuOnScreen(form);
    mine.focus();
}

/* Заметная записка, которая сама не исчезает: «Заменено: было 31:28 → стало
 * 1:35». Под плеером записка стирается при смене трека, и 18.11 итог замены
 * мелькнул и пропал. Закрывается крестиком или следующей запиской о замене. */
function showNotice(text) {
    showToast(text, { owner: "replace", stay: Infinity });
}

/* Замена доехала: у всего, что звучит или ждёт в очереди под старым путём, —
 * новый путь и длина, а играющий трек берёт новый звук с того же места
 * (18.11 после замены продолжал играть старый 31-минутный файл). */
async function applyReplacement(oldPath, newPath) {
    let row = null;
    try {
        if (typeof labIndex === "function") {
            labTracks = null;  // список фонотеки — свежий, с новой длиной
            row = (await labIndex()).find(r => r.path === newPath) || null;
        }
    } catch (e) { /* длина останется прежней до перезагрузки */ }
    const current = player.queue[player.index];
    const playing = Boolean(current && current.path === oldPath);
    /* Длина другая — с начала: минута 10 старого 31-минутного файла лежит за
     * концом новой версии на 1:35, и она сразу «доиграла» бы. */
    const newLength = row ? row.duration || 0 : 0;
    const oldLength = (current && current.duration) || player.audio.duration || 0;
    const fromStart = playing && row && (player.audio.currentTime > newLength - 2 || Math.abs(newLength - oldLength) > 2);
    for (const entry of player.queue) {
        if (entry.path !== oldPath) continue;
        entry.path = newPath;
        if (row) {
            entry.duration = row.duration;
            if (row.title) entry.title = row.title;
        }
    }
    if (nextStream && nextStream.path === oldPath) nextStream = null;
    laterStreams.delete(oldPath);
    if (typeof loadUndoable === "function") loadUndoable();
    saveQueueSoon();
    renderPlayer();
    renderQueuePanel();
    if (playing) await reloadCurrentSource(fromStart ? 0 : null);
    return row;
}

/* Ход замены. Идёт долго, и за это время трек успевает смениться — своё
 * имя, чтобы смена трека итог не стёрла. */
function tellReplacement(text) {
    showToast("", { owner: "replace" });  // прежний шаг больше не закреплён
    showToast(text, { owner: "replace" });
}

/* Фонотека на экране — перерисовать: в строке старый путь и длина. */
async function refreshLibraryAfterReplacement() {
    if (activeView === "viewLibrary" && typeof library === "function") await library();
}

/* Новая версия качается в фоне — дождаться задачи и сказать, чем кончилось. */
const REPLACE_POLL_MS = 4000;
const REPLACE_POLL_LIMIT = 150; /* десять минут */

/* Кончившаяся задача (done или error); null — её больше нет, undefined — не дождались. */
async function finishedTask(tid) {
    for (let i = 0; i < REPLACE_POLL_LIMIT; i++) {
        await new Promise(resolve => setTimeout(resolve, REPLACE_POLL_MS));
        try {
            const r = await fetch(`/api/tasks/${tid}`, { headers: headers() });
            if (r.status === 404) return null;
            if (!r.ok) continue;
            const task = await r.json();
            if (task.status === "error" || task.status === "done") return task;
        } catch (e) { /* связи нет — спросим ещё */ }
    }
    return undefined;
}

async function watchReplacement(tid, name, entry = null) {
    const task = await finishedTask(tid);
    if (task === null) tellReplacement("Чем кончилась замена — видно в «Добавить».");
    if (!task) return;
    if (task.status === "error") {
        showNotice("Замена не удалась: " + (task.error ? humanError(task.error) : "ошибка загрузки"));
        return;
    }
    const what = task.title ? `«${task.title}»` : "новая версия";
    /* replace_outcome: 1 — встал на место, 0 — старый остался (почему — в warning). */
    if (task.replace_outcome === 0) {
        showNotice(`Не заменено: ${task.warning || "старый трек остался"}`);
        return;
    }
    const before = entry && entry.duration;
    const row = entry && task.result_path ? await applyReplacement(entry.path, task.result_path) : null;
    const lengths = before && row && row.duration
        ? ` — было ${lengthText(before)} → стало ${lengthText(row.duration)}` : "";
    showNotice(`Заменено: ${what}${lengths}` + (task.warning ? `. ${task.warning}` : ""));
    if (task.result_path) watchEar(task.result_path, what.charAt(0).toUpperCase() + what.slice(1));
    if (name && playlistOnScreen(name)) await openPlaylist(name);
    await refreshLibraryAfterReplacement();
}

async function sendReplacement(path, url, file, choice = {}, entry = null) {
    const name = player.playlist ? player.playlist.name : null;
    /* Копия: строку подборки перерисуют, а длину «было» надо помнить. */
    const was = entry ? { path: entry.path, duration: entry.duration } : { path, duration: null };
    tellReplacement("Ставлю в очередь замену…");
    try {
        let r;
        if (file) {
            const body = new FormData();
            body.append("file", file);
            r = await fetch("/api/replace-file?path=" + encodeURIComponent(path), {
                method: "POST",
                headers: headers(),
                body,
            });
        } else {
            r = await fetch("/api/replace", {
                method: "POST",
                headers: { ...headers(), "Content-Type": "application/json" },
                body: JSON.stringify({ path, url, ...choice }),
            });
        }
        const data = await r.json().catch(() => ({}));
        if (!r.ok) { showNotice(humanError(data.detail || "Не удалось заменить")); return; }
        if (data.replaced_with) {
            /* Трек по ссылке уже был в фонотеке — он встал на место сразу. */
            await applyReplacement(was.path, data.replaced_with);
            showNotice("Этот трек уже был в фонотеке — он встал на место старого.");
            watchEar(data.replaced_with, "Новая запись");
            if (name && playlistOnScreen(name)) await openPlaylist(name);
            await refreshLibraryAfterReplacement();
            return;
        }
        tellReplacement("Версия качается. Когда доедет — встанет на это же место.");
        if (typeof data.task === "number") watchReplacement(data.task, name, was);
    } catch (e) {
        showNotice("Не удалось заменить: " + humanError(e));
    }
}

function askForPosition(button, from, total) {
    closeTrackMenu();

    const form = document.createElement("form");
    form.className = "row-menu row-menu-form";

    const label = document.createElement("label");
    label.className = "row-menu-label";
    label.textContent = `На какое место? 1 — ${total}`;

    const field = document.createElement("input");
    field.type = "number";
    field.min = "1";
    field.max = String(total);
    field.value = String(from + 1);
    field.className = "row-menu-input";

    const go = document.createElement("button");
    go.type = "submit";
    go.className = "row-menu-item";
    go.textContent = "Переместить";

    form.onsubmit = (event) => {
        event.preventDefault();
        const wanted = parseInt(field.value, 10);
        closeTrackMenu();
        if (!Number.isFinite(wanted)) return;
        /* Человек считает с единицы, список — с нуля. */
        moveTrack(from, Math.min(total - 1, Math.max(0, wanted - 1)));
    };

    form.append(label, field, go, cancelItem(button));
    button.insertAdjacentElement("afterend", form);
    keepMenuOnScreen(form);
    button.setAttribute("aria-expanded", "true");
    openMenu = { menu: form, button };
    document.addEventListener("keydown", menuKeydown, true);
    document.addEventListener("pointerdown", menuPointerDown, true);
    field.focus();
    field.select();
}

function smallButton(label, title, onClick) {
    const b = document.createElement("button");
    b.className = "icon-button small row-more";
    b.textContent = label;
    b.title = title;
    b.setAttribute("aria-label", title);
    b.onclick = onClick;
    return b;
}

function moveTrack(from, to) {
    const pl = player.playlist;
    if (!pl || from === to || to < 0 || to >= pl.entries.length) return;
    const paths = pl.entries.map(e => e.path);
    const [moved] = paths.splice(from, 1);
    paths.splice(to, 0, moved);
    savePlaylist(paths);
}

/* Убрать трек — действие без вопроса, но с возвратом: вопрос на каждое «убрать»
 * утомляет, а вот отменить промах надо уметь. Кнопка «Вернуть» живёт полминуты
 * и ставит трек на то же место, откуда он ушёл. */
async function removeAt(position) {
    const removed = player.playlist.entries[position];
    const name = player.playlist.name;
    const paths = player.playlist.entries.map(e => e.path);
    paths.splice(position, 1);
    /* «Вернуть» — только если убралось: иначе возвращать нечего. */
    if (await savePlaylist(paths) && removed) offerUndoRemoval(removed, position, name);
}

/* «Вернуть» помнит, из какой подборки убрано. Открыта уже другая (или эту
 * переименовали) — не трогаем ничего: раньше трек возвращался в ту, что на
 * экране в момент нажатия. */
function offerUndoRemoval(removed, position, name) {
    const text = `Убрано: ${removed.title || removed.path}.`
        + (pendingEdit(name) ? " Без сети — уйдёт, когда сеть вернётся." : "");
    const undo = async () => {
        if (!player.playlist || player.playlist.name !== name) {
            setPlaylistNote(`Открыта другая подборка — вернуть в «${playlistLabel(name)}» отсюда нельзя.`);
            return;
        }
        const paths = player.playlist.entries.map(e => e.path);
        /* На то же место: «вернуть» в конец списка — это не возврат. */
        paths.splice(Math.min(position, paths.length), 0, removed.path);
        if (await savePlaylist(paths, [removed])) setPlaylistNote("Вернули на место.");
    };

    showToast(text, { owner: "playlist", action: { label: "Вернуть", run: undo }, stay: 30000 });
}

/* Сохранение идёт одно за раз. Каждое несёт номер версии, и три быстрых
 * «выше на один» уходили с одним и тем же, ещё не обновлённым номером:
 * второе и третье сервер честно отвергал как «изменили с другого
 * устройства». Пока идёт запись, правки строк не принимаются (и кнопки
 * приглушены), а следующая берёт версию из ответа на предыдущую.
 *
 * Возвращает true, если записалось. */
let playlistSaving = false;

/* ---------------- Правки подборок без сети ----------------
 *
 * Без сети (или когда компьютер спит и Tailscale отвечает 502–504) правка
 * не теряется: подборка запоминается здесь целиком, вместе с версией, на
 * которой её правили, и уходит, когда сеть вернётся. Сервер сверит версию:
 * если подборку тем временем меняли на другом устройстве, он ответит 409, и
 * человек выбирает, чья версия остаётся, — молча не затирается ни одна. */
const PENDING_EDITS_KEY = "pendingPlaylistEdits";

/* Имя подборки — ключ, и оно может совпасть со свойством любого объекта
 * («constructor», «__proto__»): поэтому объект без прототипа и только свои
 * ключи. */
function readPendingEdits() {
    const edits = Object.create(null);
    try {
        Object.assign(edits, JSON.parse(localStorage.getItem(PENDING_EDITS_KEY) || "{}"));
    } catch (e) { /* испорчено или приватное окно — нечего отправлять */ }
    return edits;
}

function pendingEdit(name) {
    const edits = readPendingEdits();
    return Object.prototype.hasOwnProperty.call(edits, name) ? edits[name] : null;
}

function writePendingEdits(edits) {
    try { localStorage.setItem(PENDING_EDITS_KEY, JSON.stringify(edits)); return true; } catch (e) { return false; }
}

/* `seq` — какую именно правку убрать: пока отправка была в пути, могла
 * появиться следующая, и её терять нельзя. Без `seq` — убрать любую (выбор
 * человека, удалённая подборка). */
function dropPendingEdit(name, seq = null) {
    const edits = readPendingEdits();
    if (!Object.prototype.hasOwnProperty.call(edits, name)) return;
    if (seq !== null && edits[name].seq !== seq) return;
    delete edits[name];
    writePendingEdits(edits);
}

function movePendingEdit(from, to) {
    const edits = readPendingEdits();
    if (!Object.prototype.hasOwnProperty.call(edits, from)) return;
    edits[to] = edits[from];
    delete edits[from];
    writePendingEdits(edits);
}

let pendingSeq = 0;
function nextPendingSeq() { return Date.now().toString(36) + "-" + (pendingSeq += 1); }

function unreachableStatus(status) { return status === 502 || status === 503 || status === 504; }

/* Отложить правку: следующая правка той же подборки заменяет список, а
 * версию оставляет первую — с ней сервер и сверит. */
function queuePlaylistEdit(pl, paths, extra = []) {
    const known = new Map(pl.entries.concat(extra).map(e => [e.path, e]));
    const entries = paths.map(path => {
        const e = known.get(path) || { path };
        return { path, title: e.title || "", artist: e.artist || "", album: e.album || "", duration: e.duration || null };
    });
    const edits = readPendingEdits();
    const before = Object.prototype.hasOwnProperty.call(edits, pl.name) ? edits[pl.name] : null;
    edits[pl.name] = {
        revision: before ? before.revision : pl.revision,
        entries,
        conflict: Boolean(before && before.conflict),
        seq: nextPendingSeq(),
    };
    if (!writePendingEdits(edits)) return null;
    return entries;
}

/* Подборка с сервера (или из копии sw.js) и неотправленная правка поверх:
 * показывается своя правка, а версия — та, на которой её сделали, чтобы
 * следующая запись не перешагнула чужую правку. */
function withPendingEdit(data) {
    const edit = pendingEdit(data.name);
    return edit ? { ...data, revision: edit.revision, entries: edit.entries } : data;
}

/* Запись ждёт ответа не дольше EDIT_TIMEOUT_MS: когда компьютер спит, туннель
 * может не ответить вовсе, и «Сохраняю…» висело бы, держа все правки. Обрыв —
 * то же, что нет сети: правка откладывается. */
let EDIT_TIMEOUT_MS = 10000;

function fetchWithin(url, options, ms) {
    const control = new AbortController();
    const timer = setTimeout(() => control.abort(), ms);
    return fetch(url, { ...options, signal: control.signal }).finally(() => clearTimeout(timer));
}

function putPlaylistTracks(name, paths, revision) {
    return fetchWithin("/api/playlists/" + encodeURIComponent(name) + "/tracks", {
        method: "PUT",
        headers: { ...headers(), "Content-Type": "application/json" },
        body: JSON.stringify({ paths, revision }),
    }, EDIT_TIMEOUT_MS);
}

/* Копия подборки, которую sw.js отдаст без сети, после записи устарела бы:
 * без сети телефон показал бы подборку без своей же правки, а её старая
 * версия при следующей правке дала бы ложное «изменили на другом
 * устройстве». Ответ на запись — та же подборка, что и на чтение. */
const writtenRevisions = new Map();  // имя → версия из последнего ответа сервера

async function rememberPlaylist(data) {
    if (data && data.name === FAVOURITES && Array.isArray(data.entries)) syncFavourites(data);
    if (data && data.name && data.revision) writtenRevisions.set(data.name, data.revision);
    if (!data || !data.name || typeof caches === "undefined") return;
    try {
        const url = "/api/playlists/" + encodeURIComponent(data.name) + "/tracks";
        await (await caches.open(API_CACHE)).put(url, new Response(JSON.stringify(data), {
            headers: { "Content-Type": "application/json" },
        }));
    } catch (e) { /* без копии: худшее — лишний вопрос о версии */ }
}

/* 409 на отложенную правку — ещё не конфликт. Подборку могли удалить (сервер
 * отвечает на запись в несуществующую тоже 409), или правка уже дошла, а
 * потерялся ответ. Свежая версия с сервера решает. Возвращает
 * { outcome, now }: outcome "gone" — подборки нет, "same" — там уже эта
 * правка (now — свежая версия, поверх неё можно писать), "clash" — выбор за
 * человеком, null — сервер сейчас не ответил. Сверяется отложенная правка
 * как она есть: новую, ради которой пришёл 409, кладут поверх потом. */
async function settleClash(name) {
    let r;
    try {
        r = await fetchWithin("/api/playlists/" + encodeURIComponent(name) + "/tracks?fresh=1",
            { headers: headers(), cache: "no-store" }, EDIT_TIMEOUT_MS);
    } catch (e) {
        return { outcome: null };
    }
    const edit = pendingEdit(name);
    if (r.status === 404) {
        if (edit) dropPendingEdit(name);
        setPlayerNoteOrPlaylist(name, `Подборки «${playlistLabel(name)}» больше нет — правку без сети некуда записать.`);
        return { outcome: "gone" };
    }
    if (!r.ok) return { outcome: null };
    const now = await r.json().catch(() => null);
    if (!now) return { outcome: null };
    /* matched — отложенная правка была и совпала. Без неё (её убрали выбором
     * «Оставить ту», пока шёл запрос) писать поверх свежей версии нельзя. */
    const matched = Boolean(edit) && now.entries.map(e => e.path).join("\n") === edit.entries.map(e => e.path).join("\n");
    if (!edit || matched) {
        if (edit) dropPendingEdit(name, edit.seq);
        rememberPlaylist(now);
        /* Открытая подборка — на версию сервера, иначе следующая правка уйдёт
         * со старой и будет принята за чужую. */
        if (playlistIsOpen(name)) {
            player.playlist = now;
            renderPlaylist();
        }
        return { outcome: "same", now, matched };
    }
    const edits = readPendingEdits();
    if (Object.prototype.hasOwnProperty.call(edits, name)) {
        edits[name].conflict = true;
        writePendingEdits(edits);
    }
    showEditConflict(name);
    return { outcome: "clash" };
}

function playlistIsOpen(name) { return Boolean(player.playlist && player.playlist.name === name); }

/* player.playlist остаётся и после ухода с экрана подборки — «открыта» не
 * значит «видна». */
function playlistOnScreen(name) { return activeView === "viewPlaylist" && playlistIsOpen(name); }

/* Подборку поправили не из неё самой (♥, «В подборку…»): на экране —
 * показать новой, не уводя человека с места. Не на экране — ничего:
 * открытие и «назад» читают её заново. saved — ответ сервера; без него —
 * своя отложенная правка поверх прежней. */
function showWrittenPlaylist(name, saved) {
    if (!playlistOnScreen(name)) return;
    player.playlist = withPendingEdit(saved && Array.isArray(saved.entries) ? saved : player.playlist);
    renderPlaylist();
}

/* Повтор по таймеру, а не только по «online»: компьютер спит — туннель
 * отвечает 502, а события «online» не будет. Как у прослушиваний: минута,
 * вдвое дольше после каждой неудачи, до 16 минут. Без сети таймер не нужен —
 * придёт «online»; отказ в доступе ждёт входа (saveToken). */
let EDIT_RETRY_MS = 60 * 1000;
let editRetryTimer = null;
let editRetryFailures = 0;

function retryEditsLater(response) {
    clearTimeout(editRetryTimer);
    editRetryTimer = null;
    if (!response && navigator.onLine === false) return;
    const delay = EDIT_RETRY_MS * 2 ** Math.min(editRetryFailures, 4);
    editRetryFailures += 1;
    editRetryTimer = setTimeout(() => { editRetryTimer = null; flushPlaylistEdits(); }, delay);
}

/* Отложена новая правка: таймер нужен, но это не новая неудача — пять правок
 * подряд не должны отодвигать отправку до 16 минут. */
function scheduleEditFlush() {
    if (editRetryTimer || navigator.onLine === false) return;
    const delay = EDIT_RETRY_MS * 2 ** Math.min(editRetryFailures, 4);
    editRetryTimer = setTimeout(() => { editRetryTimer = null; flushPlaylistEdits(); }, delay);
}

/* О конфликте в подборке, которая не открыта, строка под плеером говорит
 * один раз, а не при каждом возвращении в приложение. */
const announcedConflicts = new Set();

/* Дождаться отправки отложенного, если она идёт (не дольше трёх таймаутов). */
async function flushSettled() {
    for (let waited = 0; flushingEdits && waited < 3 * EDIT_TIMEOUT_MS; waited += 100) {
        await new Promise(resolve => setTimeout(resolve, 100));
    }
}

function hasPendingEdits() { return Object.keys(readPendingEdits()).length > 0; }

let flushingEdits = false;
let flushAgain = false;

async function flushPlaylistEdits() {
    if (!token() || !hasPendingEdits()) return;
    /* Одна отправка за раз, и не поперёк сохранения: просьба во время
     * отправки не теряется, а повторяется после. */
    if (flushingEdits || playlistSaving) { flushAgain = true; return; }
    flushingEdits = true;
    flushAgain = false;
    let sent = false;
    try {
        for (const name of Object.keys(readPendingEdits())) {
            const edit = pendingEdit(name);
            if (!edit) continue;
            if (edit.conflict) {
                const onScreen = activeView === "viewPlaylist" && playlistIsOpen(name);
                if (onScreen || !announcedConflicts.has(name)) showEditConflict(name);
                continue;
            }
            let r;
            try {
                r = await putPlaylistTracks(name, edit.entries.map(e => e.path), edit.revision);
            } catch (e) {
                retryEditsLater(null);  // сети всё ещё нет
                return;
            }
            if (unreachableStatus(r.status) || r.status === 429 || r.status >= 500) {
                retryEditsLater(r);
                return;
            }
            if (r.status === 401 || r.status === 403) return;  // ждёт входа с новым токеном
            if (r.status === 409) {
                if ((await settleClash(name)).outcome === null) { retryEditsLater(null); return; }
                continue;
            }
            if (!r.ok) {
                // Правку сервер не примет никогда (400, 404, 422) — сказать, а не повторять вечно.
                dropPendingEdit(name, edit.seq);
                setPlayerNoteOrPlaylist(name, `Правку подборки «${playlistLabel(name)}» без сети сохранить не вышло (${r.status}).`);
                continue;
            }
            sent = true;
            editRetryFailures = 0;
            const data = await r.json().catch(() => null);
            rememberPlaylist(data);
            const later = pendingEdit(name);
            if (later && later.seq !== edit.seq) {
                /* Пока запись шла, подборку снова правили — поверх отправленного.
                 * Её версия теперь та, что вернул сервер, иначе это вышел бы
                 * конфликт с самим собой. */
                if (data && data.revision) {
                    const edits = readPendingEdits();
                    edits[name].revision = data.revision;
                    writePendingEdits(edits);
                }
                flushAgain = true;  // и отправить её сразу, а не по таймеру
                continue;
            }
            dropPendingEdit(name, edit.seq);
            if (data && player.playlist && player.playlist.name === name) {
                player.playlist = data;
                renderPlaylist();
                setPlaylistNote("Правка без сети сохранена.");
            }
        }
        if (sent) playlists();
    } finally {
        flushingEdits = false;
        if (flushAgain) { flushAgain = false; flushPlaylistEdits(); }
    }
}

function setPlayerNoteOrPlaylist(name, text) {
    showToast(text, { owner: "playlist" });
}

/* Выбор при конфликте — в заметке открытой подборки; если открыта другая,
 * строка под плеером зовёт её открыть. */
function showEditConflict(name) {
    if (!(activeView === "viewPlaylist" && playlistIsOpen(name))) {
        announcedConflicts.add(name);
        setPlayerNoteOrPlaylist(name, `Подборку «${playlistLabel(name)}» изменили на другом устройстве, пока не было сети — открой её и выбери версию.`);
        return;
    }
    const note = document.getElementById("playlistNote");
    if (!note) return;
    note.textContent = "";
    const text = document.createElement("span");
    text.textContent = `Пока не было сети, «${playlistLabel(name)}» изменили на другом устройстве. Чью версию оставить? `;
    const mine = document.createElement("button");
    mine.className = "ghost small-inline";
    mine.textContent = "Оставить мою";
    mine.onclick = () => resolveEditConflict(name, true);
    const theirs = document.createElement("button");
    theirs.className = "ghost small-inline";
    theirs.textContent = "Оставить ту";
    theirs.onclick = () => resolveEditConflict(name, false);
    note.append(text, mine, document.createTextNode(" · "), theirs);
}

async function resolveEditConflict(name, keepMine) {
    const edit = pendingEdit(name);
    const note = document.getElementById("playlistNote");
    if (!edit) {
        // Уже решено (вторым нажатием или отправкой) — кнопки больше не нужны.
        if (note) note.replaceChildren();
        return;
    }
    if (note) for (const b of note.querySelectorAll("button")) b.disabled = true;
    if (keepMine) {
        try {
            const got = await fetchWithin("/api/playlists/" + encodeURIComponent(name) + "/tracks?fresh=1",
                { headers: headers(), cache: "no-store" }, EDIT_TIMEOUT_MS);
            if (got.status === 404) {
                dropPendingEdit(name, edit.seq);
                setPlaylistNote(`Подборки «${playlistLabel(name)}» больше нет — правку некуда записать.`);
                return;
            }
            if (!got.ok) throw new Error("Ошибка " + got.status);
            const now = await got.json();
            const r = await putPlaylistTracks(name, edit.entries.map(e => e.path), now.revision);
            if (!r.ok) throw new Error(r.status === 409 ? "подборку снова изменили — попробуй ещё раз" : "Ошибка " + r.status);
            rememberPlaylist(await r.json().catch(() => null));
        } catch (e) {
            // Выбор остаётся, а почему не вышло — рядом с ним.
            showEditConflict(name);
            if (note) {
                const why = document.createElement("span");
                why.textContent = " Не сохранилось: " + humanError(e);
                note.append(why);
            }
            return;
        }
    }
    dropPendingEdit(name, edit.seq);
    announcedConflicts.delete(name);
    if (await openPlaylist(name)) setPlaylistNote(keepMine ? "Оставлена твоя версия." : "Оставлена версия с другого устройства.");
    playlists();
}

window.addEventListener("online", () => flushPlaylistEdits());
/* Айфон, вернувшийся к приложению из фона, «online» не присылает. */
document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") flushPlaylistEdits();
});
// Отложенное с прошлого раза — как только страница готова (activeView и прочее из app.js уже есть).
window.addEventListener("load", () => flushPlaylistEdits());

async function savePlaylist(paths, extra = []) {
    /* Подборка — та, из которой взяты paths, а не та, что откроют, пока ждём. */
    const pl = player.playlist;
    if (!pl || playlistSaving) return false;
    playlistSaving = true;
    const box = document.getElementById("playlistTracks");
    if (box) box.setAttribute("aria-busy", "true");
    setPlaylistNote("Сохраняю…");
    /* Отправка отложенного в пути — дождаться её: иначе эта запись и она
     * обгоняют друг друга, и одна из них получает ложный 409. Если она
     * записала эту подборку, версия — из её ответа. */
    const writtenBefore = writtenRevisions.get(pl.name);
    await flushSettled();
    const writtenNow = writtenRevisions.get(pl.name);
    /* Без сети — отложить: правка видна сразу и уйдёт, когда сеть вернётся. */
    const later = () => {
        const entries = queuePlaylistEdit(pl, paths, extra);
        if (!entries) {
            setPlaylistNote("Без сети, и отложить правку негде (хранилище браузера недоступно).");
            return false;
        }
        scheduleEditFlush();
        if (playlistIsOpen(pl.name)) {
            player.playlist = { ...player.playlist, entries };
            renderPlaylist();
        }
        setPlaylistNote("Без сети — правка сохранится здесь и уйдёт, когда сеть вернётся.");
        return true;
    };
    /* Есть отложенная правка — эта ложится поверх неё, и версия та, на
     * которой правили отложенную (у открытой подборки она могла устареть). */
    const waiting = pendingEdit(pl.name);
    try {
        let r;
        try {
            const base = waiting ? waiting.revision
                : writtenNow !== writtenBefore ? writtenNow : pl.revision;
            r = await putPlaylistTracks(pl.name, paths, base);
        } catch (e) {
            return later();
        }
        if (unreachableStatus(r.status)) return later();
        if (r.status === 409 && pendingEdit(pl.name)) {
            /* Правка без сети ещё ждёт, а сервер говорит «изменили»: перечитывание
             * наложило бы отложенное снова. Свежая версия решает: отложенная
             * уже дошла — эта идёт поверх; конфликт — эта ложится к отложенной
             * и ждёт выбора; подборки нет — писать некуда. */
            const { outcome, now, matched } = await settleClash(pl.name);
            if (outcome === "gone") return false;
            if (outcome === null) return later();
            if (outcome === "clash") {
                const entries = queuePlaylistEdit(pl, paths, extra);
                if (entries && playlistIsOpen(pl.name)) {
                    player.playlist = { ...player.playlist, entries };
                    renderPlaylist();
                }
                showEditConflict(pl.name);
                return false;
            }
            if (matched) {
                try {
                    r = await putPlaylistTracks(pl.name, paths, now.revision);
                } catch (e) {
                    return later();
                }
                if (unreachableStatus(r.status)) return later();
            }
            /* Не совпало (отложенную убрали тем временем) — дальше как обычный 409. */
        }
        const data = await r.json().catch(() => ({}));
        if (r.status === 409) {
            /* Someone edited from the other device while this view was open.
             * Reload rather than overwrite: their edit is as real as this one. */
            setPlaylistNote("Подборку изменили с другого устройства — перечитываю");
            if (await openPlaylist(pl.name)) {
                setPlaylistNote("Подборку изменили с другого устройства — показана свежая версия, повтори правку");
            }
            return false;
        }
        if (!r.ok) { setPlaylistNote(humanError(data.detail || ("Ошибка " + r.status))); return false; }
        // Записана версия, где отложенное уже учтено; правка, отложенная тем временем, остаётся.
        if (waiting) dropPendingEdit(pl.name, waiting.seq);
        rememberPlaylist(data);
        editRetryFailures = 0;
        if (hasPendingEdits()) flushAgain = true;  // сервер отвечает — отправить и прочие
        playlists();  // число треков в рельсе — сразу
        /* Ответ мог прийти, когда открыта уже другая подборка. */
        if (playlistIsOpen(pl.name)) {
            player.playlist = data;
            renderPlaylist();
        }
        setPlaylistNote("");
        return true;
    } catch (e) {
        setPlaylistNote(humanError(e));
        return false;
    } finally {
        playlistSaving = false;
        if (box) box.removeAttribute("aria-busy");
        if (flushAgain) { flushAgain = false; flushPlaylistEdits(); }
    }
}

/* Сообщение о подборке — той же плашкой. В самой странице (#playlistNote)
 * остаётся то, что ждёт решения: чью версию оставить. Оно уже неактуально,
 * раз пришло новое слово. */
function setPlaylistNote(text) {
    document.getElementById("playlistNote").textContent = "";
    showToast(text, { owner: "playlist" });
}

function playPlaylist() {
    if (player.playlist && player.playlist.entries.length) playFromPlaylist(null);
}

/* ---------------- Вид подборки: порядок и «только скачанное» ----------------
 *
 * Это вид, а не правка: файл подборки не меняется. Строки переставляются и
 * прячутся, а не пересобираются — номер строки в подборке (data-index) на
 * месте, на нём держатся перемещения и меню. Играет то, что видно, и в том
 * порядке, как видно. Выбор помнится для каждой подборки на этом устройстве.
 */
const PLAYLIST_VIEW_KEY = "playlistView";
const PLAYLIST_SORTS = {
    title: e => trackNames(e).title,
    artist: e => trackNames(e).artist,
    album: e => e.album || "",
    duration: e => (e.duration > 0 ? e.duration : 0),
};
/* Что даёт ⇅ при каждом порядке — подсказка на кнопке. */
const REVERSE_HINTS = {
    own: "с конца подборки",
    title: "Я → А",
    artist: "Я → А",
    album: "Я → А",
    duration: "длинные сначала",
};
const sortCollator = new Intl.Collator("ru", { sensitivity: "base", numeric: true });

function readPlaylistViews() {
    try {
        const all = JSON.parse(localStorage.getItem(PLAYLIST_VIEW_KEY) || "{}");
        return all && typeof all === "object" ? all : {};
    } catch (e) {
        return {};
    }
}

function playlistView(name) {
    const saved = readPlaylistViews()[name] || {};
    return {
        sort: Object.prototype.hasOwnProperty.call(PLAYLIST_SORTS, saved.sort) ? saved.sort : "own",
        only: saved.only === true,
        reverse: saved.reverse === true,
    };
}

/* Переименовали — вид едет следом; удалили (to = null) — забывается, иначе
 * новая подборка с тем же именем унаследовала бы чужой порядок. */
function moveViewSettings(from, to) {
    const all = readPlaylistViews();
    if (!Object.prototype.hasOwnProperty.call(all, from)) return;
    if (to) all[to] = all[from];
    delete all[from];
    try { localStorage.setItem(PLAYLIST_VIEW_KEY, JSON.stringify(all)); } catch (e) { /* до перезагрузки */ }
}

function savePlaylistView(name, view) {
    const all = readPlaylistViews();
    if (view.sort === "own" && !view.only && !view.reverse) delete all[name];
    else all[name] = { sort: view.sort, only: view.only, reverse: view.reverse };
    try { localStorage.setItem(PLAYLIST_VIEW_KEY, JSON.stringify(all)); } catch (e) { /* до перезагрузки не вспомнит */ }
}

/* «Только скачанное» включено и что-то скачано — иначе фильтр спрятал бы
 * всё, а кнопки для него нет. */
function onlyDownloadedActive(pl, view) {
    return view.only && offline.supported && pl.entries.some(e => isDownloaded(e.path));
}

/* Номера строк подборки в порядке вида; hidden — без спрятанных фильтром. */
function playlistViewPositions(hidden = false) {
    const pl = player.playlist;
    if (!pl) return [];
    const view = playlistView(pl.name);
    let positions = pl.entries.map((_, i) => i);
    if (!hidden && onlyDownloadedActive(pl, view)) positions = positions.filter(i => isDownloaded(pl.entries[i].path));
    const key = PLAYLIST_SORTS[view.sort];
    if (key) {
        positions.sort((a, b) => {
            const x = key(pl.entries[a]), y = key(pl.entries[b]);
            const order = typeof x === "number" ? x - y : sortCollator.compare(x, y);
            return order || a - b;
        });
    }
    if (view.reverse) positions.reverse();
    return positions;
}

function applyPlaylistView() {
    const pl = player.playlist;
    if (!pl) return;
    const view = playlistView(pl.name);
    // Свой порядок задом наперёд — тоже чужой: «выше» на экране было бы ниже в файле.
    const sorted = view.sort !== "own" || view.reverse;
    const only = onlyDownloadedActive(pl, view);
    const box = document.getElementById("playlistTracks");
    const rows = new Map();
    for (const row of box.querySelectorAll(".playlist-track")) rows.set(Number(row.dataset.index), row);
    const order = playlistViewPositions(true);
    // Переставлять только если порядок и правда другой: строк бывает тысяча.
    const current = [...rows.keys()];
    if (order.some((position, i) => current[i] !== position)) {
        box.append(...order.map(position => rows.get(position)).filter(Boolean));
    }
    for (const [position, row] of rows) {
        // В чужом порядке тащить строку некуда: её место — в своём порядке.
        row.draggable = !sorted;
        row.classList.toggle("is-filtered-out", only && !isDownloaded(pl.entries[position].path));
    }
    box.classList.toggle("is-sorted", sorted);

    const select = document.getElementById("playlistSort");
    if (select) select.value = view.sort;
    const reverse = document.getElementById("playlistReverse");
    if (reverse) {
        reverse.classList.toggle("is-on", view.reverse);
        reverse.setAttribute("aria-pressed", String(view.reverse));
        reverse.title = "Обратный порядок: " + REVERSE_HINTS[view.sort];
    }
    const button = document.getElementById("playlistOnlyDownloaded");
    if (button) {
        button.hidden = !offline.supported || !pl.entries.some(e => isDownloaded(e.path));
        button.classList.toggle("is-on", only);
        button.setAttribute("aria-pressed", String(only));
    }
}

function setPlaylistSort(sort) {
    const pl = player.playlist;
    if (!pl) return;
    savePlaylistView(pl.name, { ...playlistView(pl.name), sort });
    applyPlaylistView();
    filterOpenPlaylist();
}

function togglePlaylistReverse() {
    const pl = player.playlist;
    if (!pl) return;
    const view = playlistView(pl.name);
    savePlaylistView(pl.name, { ...view, reverse: !view.reverse });
    applyPlaylistView();
    filterOpenPlaylist();
}

function toggleOnlyDownloaded() {
    const pl = player.playlist;
    if (!pl) return;
    const view = playlistView(pl.name);
    savePlaylistView(pl.name, { ...view, only: !view.only });
    applyPlaylistView();
    filterOpenPlaylist();
}

/* position — строка, с которой начать; null — с первой видимой. Нажатая
 * строка спрятана фильтром (так не бывает, но вдруг) — играет вся подборка. */
function playFromPlaylist(position) {
    const pl = player.playlist;
    if (!pl || !pl.entries.length) return;
    let positions = playlistViewPositions();
    if (!positions.length || (position !== null && !positions.includes(position))) positions = playlistViewPositions(true);
    const at = position === null ? 0 : Math.max(0, positions.indexOf(position));
    playQueue(positions.map(i => pl.entries[i]), at, "manual", { kind: "playlist", name: pl.name });
}

/* Новая подборка: «+» у заголовка рельсы или пункт в меню «Ещё» на телефоне.
 * Поле появляется прямо у кнопки — тем же правилом, что номер места и замена
 * трека: родное окно браузера на телефоне легко смахнуть и оно ничего не
 * объясняет. После создания подборка сразу открывается. */
function askNewPlaylist(button) {
    const wasMine = openMenu && openMenu.button === button;
    closeTrackMenu();
    if (wasMine) return;

    const form = document.createElement("form");
    form.className = "row-menu row-menu-form more-menu";
    form.setAttribute("role", "dialog");
    form.setAttribute("aria-label", "Новая подборка");
    const label = document.createElement("span");
    label.className = "row-menu-label";
    label.textContent = "Название новой подборки";
    const field = document.createElement("input");
    field.type = "text";
    field.className = "row-menu-input";
    field.placeholder = "Ночь, зал, за работой";
    field.autocomplete = "off";
    const note = document.createElement("span");
    note.className = "row-menu-label";
    const go = document.createElement("button");
    go.type = "submit";
    go.className = "row-menu-item";
    go.textContent = "Создать";
    form.onsubmit = async (event) => {
        event.preventDefault();
        const name = field.value.trim();
        /* Молчание на пустое поле читается как поломка кнопки. */
        if (!name) { showFormError(note, "Впиши название."); field.focus(); return; }
        go.disabled = true;
        const error = await createPlaylist(name);
        go.disabled = false;
        if (error) { showFormError(note, error); field.focus(); return; }
        closeTrackMenu();
        playlists();
        openPlaylist(name);
    };
    form.append(label, field, note, go, cancelItem(button));
    document.body.appendChild(form);

    /* По месту кнопки: у рельсы — под ней, у нижней панели телефона — над ней. */
    const box = button.getBoundingClientRect();
    form.style.left = Math.round(Math.max(8, Math.min(box.left, window.innerWidth - form.offsetWidth - 8))) + "px";
    if (window.innerHeight - box.bottom > 200) {
        form.style.top = Math.round(box.bottom + 6) + "px";
    } else {
        form.style.top = "auto";
        form.style.bottom = Math.round(window.innerHeight - box.top + 6) + "px";
    }

    button.setAttribute("aria-expanded", "true");
    openMenu = { menu: form, button };
    document.addEventListener("keydown", menuKeydown, true);
    document.addEventListener("pointerdown", menuPointerDown, true);
    field.focus();
}

/* Создать подборку. Возвращает текст ошибки или "" при успехе. */
async function createPlaylist(name) {
    try {
        const r = await fetch("/api/playlists", {
            method: "POST",
            headers: { ...headers(), "Content-Type": "application/json" },
            body: JSON.stringify({ name, paths: [] }),
        });
        const data = await r.json().catch(() => ({}));
        if (r.status === 409 || /already exists/i.test(String(data.detail || ""))) {
            return "Подборка с таким названием уже есть.";
        }
        if (!r.ok) return humanError(data.detail || "Не удалось создать");
    } catch (e) {
        return "Не удалось создать: " + humanError(e);
    }
    return "";
}

async function renamePlaylist() {
    const pl = player.playlist;
    const next = document.getElementById("playlistRename").value.trim();
    if (!pl || !next || next === pl.name) return;
    try {
        const r = await fetch("/api/playlists/" + encodeURIComponent(pl.name), {
            method: "PATCH",
            headers: { ...headers(), "Content-Type": "application/json" },
            body: JSON.stringify({ name: next }),
        });
        if (r.status === 409) { setPlaylistNote("Подборка с таким названием уже есть."); return; }
        if (!r.ok) { setPlaylistNote("Не удалось переименовать"); return; }
        movePendingEdit(pl.name, next);
        /* Играет эта подборка колодой — колода (на сервере уже под новым
         * именем) и «откуда играет» идут за ней, иначе круг начался бы заново. */
        if (player.deck && player.deck.playlist === pl.name) {
            player.deck.playlist = next;
            if (player.deck.key === "playlist:" + pl.name) player.deck.key = "playlist:" + next;
        }
        if (player.queueSource && player.queueSource.kind === "playlist" && player.queueSource.name === pl.name) {
            player.queueSource = { ...player.queueSource, name: next };
        }
        saveQueueSoon();
        moveViewSettings(pl.name, next);
        moveOfflinePlaylist(pl.name, next);
        player.playlist = withPendingEdit(await r.json());
    } catch (e) {
        setPlaylistNote("Не удалось переименовать: " + humanError(e));
        return;
    }
    document.getElementById("playlistRename").value = "";
    setViewTitle(player.playlist.name);
    try { localStorage.setItem(PLAYLIST_KEY, player.playlist.name); } catch (e) { /* приватное окно */ }
    togglePlaylistEdit(false);
    renderPlaylist();
    playlists();  // рельса — с новым именем сразу, а не через полминуты
}

/* Удаление подборки спрашивает — одним неловким нажатием пропадала «Monday» на
 * тысячу треков. Спрашиваем на месте, а не браузерным окном: то же правило, что
 * и у удаления трека в app.js. Кнопка сама превращается в вопрос, поэтому
 * промахнуться по «Удалить» второй раз подряд нужно уже осознанно. */
function askDeletePlaylist(button) {
    const pl = player.playlist;
    if (!pl) return;

    const box = document.createElement("div");
    box.className = "confirm";
    /* Вопрос помнит, про какую подборку он задан: удаляется именно она, а не
     * та, что открыта к моменту нажатия. */
    const name = pl.name;
    resetPlaylistDelete = () => { if (box.isConnected) box.replaceWith(button); };

    const head = document.createElement("h3");
    head.textContent = `Удалить подборку «${playlistLabel(name)}»?`;

    const note = document.createElement("p");
    note.textContent = pl.entries.length === 1
        ? "Файл подборки уедет в корзину. Сам трек останется в фонотеке."
        : `Файл подборки уедет в корзину. Все ${pl.entries.length} треков останутся в фонотеке.`;

    const row = document.createElement("div");
    row.className = "row";

    const cancel = document.createElement("button");
    cancel.className = "ghost grow";
    cancel.textContent = "Отмена";
    cancel.onclick = () => box.replaceWith(button);

    const confirm = document.createElement("button");
    confirm.className = "danger grow";
    confirm.textContent = "Удалить";
    confirm.onclick = async () => {
        confirm.disabled = true;
        cancel.disabled = true;
        confirm.textContent = "Удаляю…";
        await deletePlaylist(name);
        /* Вернуть кнопку на место обязательно: иначе следующая открытая
         * подборка встретит человека чужим вопросом «удалить?». */
        box.replaceWith(button);
    };

    row.append(cancel, confirm);
    box.append(head, note, row);
    button.replaceWith(box);
}

/* Открытый вопрос «удалить?» — вернуть кнопку, когда уходим в другую подборку. */
let resetPlaylistDelete = () => {};

async function deletePlaylist(name) {
    const pl = player.playlist;
    if (!pl || !name || pl.name !== name) return;
    try {
        const r = await fetch("/api/playlists/" + encodeURIComponent(name), {
            method: "DELETE", headers: headers(),
        });
        if (!r.ok) { setPlaylistNote("Не удалось удалить"); return; }
    } catch (e) {
        setPlaylistNote("Не удалось удалить: " + humanError(e));
        return;
    }
    dropPendingEdit(name);
    moveViewSettings(name, null);
    player.playlist = null;
    leavePlaylist();
    playlists();
}

/* The phone is where covers get chosen: the photo is already in the gallery
 * there. It shows immediately from the local copy rather than waiting for
 * the server round-trip. */
async function uploadCover(input) {
    const file = input.files && input.files[0];
    /* Сразу, а не после ответа: иначе после сбоя тот же файл второй раз не
     * выбирался — поле считало, что ничего не изменилось. */
    input.value = "";
    if (!file || !player.playlist) return;
    const name = player.playlist.name;
    setPlaylistNote("Загружаю обложку…");
    const body = new FormData();
    body.append("image", file);
    try {
        const r = await fetch("/api/playlists/" + encodeURIComponent(name) + "/cover", {
            method: "POST", headers: headers(), body,
        });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) { setPlaylistNote(humanError(data.detail || "Не удалось загрузить обложку")); return; }
    } catch (e) {
        setPlaylistNote("Не удалось загрузить обложку: " + humanError(e));
        return;
    }
    // Старую из кэша выкинуть, иначе новая не появится до перезагрузки.
    forgetCover("playlist:" + name);
    // И список подборок до следующего опроса должен знать, что она есть.
    const known = knownPlaylists.find((p) => p.name === name);
    if (known) known.cover = true;
    setPlaylistNote("");
    renderPlaylist();
    playlists();
}

/* Playing a track straight from the library screen queues what is on screen,
 * so "next" continues down the list instead of stopping. */
/* Добавить трек из фонотеки в подборку.
 *
 * Строка фонотеки заменяется на выбор подборки — тем же приёмом, что и
 * подтверждение удаления, чтобы не заводить модальных окон. Список подборок
 * читается в момент открытия: он короткий, а держать его свежим между
 * устройствами всё равно пришлось бы перечитыванием.
 *
 * Запись идёт тем же путём, что и перестановка треков: читаем текущий список
 * вместе с номером версии, дописываем путь в конец и отправляем целиком. Если
 * подборку успели изменить с телефона, сервер ответит 409 и мы честно скажем
 * об этом, а не затрём чужую правку.
 */
async function askAddToPlaylist(card, track) {
    const box = document.createElement("div");
    box.className = "confirm";

    const head = document.createElement("h3");
    head.textContent = "В какую подборку?";

    const note = document.createElement("p");
    note.textContent = "Читаю список…";

    const list = document.createElement("div");
    list.className = "rows";

    const row = document.createElement("div");
    row.className = "row";
    const cancel = document.createElement("button");
    cancel.className = "ghost grow";
    cancel.textContent = "Отмена";
    cancel.onclick = () => box.replaceWith(card);
    row.appendChild(cancel);

    box.append(head, note, list, row);
    card.replaceWith(box);

    let all;
    try {
        const r = await fetch("/api/playlists", { headers: headers() });
        if (!r.ok) throw new Error("Ошибка " + r.status);
        all = await r.json();
    } catch (e) {
        note.textContent = humanError(e);
        return;
    }

    if (!all.length) {
        note.textContent = "Пока ни одной подборки. Создай её в разделе с подборками.";
        return;
    }

    note.textContent = track.title;
    for (const p of favouritesFirst(all)) {
        const b = document.createElement("button");
        b.className = "ghost";
        b.textContent = playlistLabel(p.name) + " · " + p.tracks;
        b.onclick = () => addToPlaylist(box, card, note, cancel, p.name, track);
        list.appendChild(b);
    }
}

async function addToPlaylist(box, card, note, cancel, name, track) {
    for (const b of box.querySelectorAll("button")) b.disabled = true;
    note.textContent = "Добавляю…";
    try {
        await flushSettled();  // иначе её запись и эта обгоняют друг друга
        const url = "/api/playlists/" + encodeURIComponent(name) + "/tracks";
        const got = await fetch(url, { headers: { ...headers(), "X-Fresh": "1" } });  // свежая ревизия, см. editFavourites
        if (!got.ok) throw new Error("Ошибка " + got.status);
        const pl = withPendingEdit(await got.json());

        const paths = pl.entries.map(e => e.path);
        if (paths.includes(track.path)) {
            note.textContent = "Уже в «" + playlistLabel(name) + "»";
            cancel.disabled = false;
            cancel.textContent = "Закрыть";
            return;
        }
        /* В начало, а не в конец: только что добавленное — это то, что
         * хочется услышать сейчас, а не через тысячу треков. */
        paths.unshift(track.path);

        const result = await writePlaylistPaths(pl, paths, [track]);
        if (result.later) {
            note.textContent = "Без сети — добавлю в «" + playlistLabel(name) + "», когда сеть вернётся";
            showWrittenPlaylist(name);
            setTimeout(() => box.replaceWith(card), 1600);
            return;
        }
        if (result.problem) {
            note.textContent = result.problem;
            cancel.disabled = false;
            cancel.textContent = "Закрыть";
            if (result.reopen && playlistOnScreen(name)) await openPlaylist(name);
            return;
        }
        note.textContent = "Добавлено в «" + playlistLabel(name) + "»";
        showWrittenPlaylist(name, result.saved);
        playlists();
        setTimeout(() => box.replaceWith(card), 1200);
    } catch (e) {
        note.textContent = humanError(e);
        for (const b of box.querySelectorAll("button")) b.disabled = false;
        cancel.textContent = "Закрыть";
    }
}

/* Записать новый список подборки так же бережно, как «В подборку…»: нет сети
 * или туннель молчит — правка откладывается до сети; 409 — сверка со свежей
 * версией (settleClash). Ответ: { done, saved } — записано; { later } —
 * отложено; { problem, reopen, queued } — не записано, problem — что сказать
 * человеку, reopen — открытую подборку стоит перечитать, queued — правка
 * отложена до выбора версии. Отложить негде или
 * сервер отказал — исключение. extra — записи добавляемых треков: без сети
 * подборка показывается из них. */
async function writePlaylistPaths(pl, paths, extra = []) {
    const name = pl.name;
    const waiting = pendingEdit(name);
    const keepForLater = () => {
        if (!queuePlaylistEdit(pl, paths, extra)) throw new Error("Нет сети, и отложить правку негде");
        scheduleEditFlush();
        return { later: true };
    };
    const elsewhere = "Подборку изменили с другого устройства. Открой ещё раз.";
    let put;
    try {
        put = await putPlaylistTracks(name, paths, pl.revision);
    } catch (e) {
        put = null;
    }
    if (!put || unreachableStatus(put.status)) return keepForLater();
    if (put.status === 409 && pendingEdit(name)) {
        /* Как в savePlaylist: при отложенной правке «открой ещё раз»
         * наложило бы её снова, и 409 повторялось бы без конца. */
        const { outcome, now, matched } = await settleClash(name);
        if (outcome === null) return keepForLater();
        if (outcome === "same" && !matched) return { problem: elsewhere };
        if (outcome !== "same") {
            if (outcome === "clash") queuePlaylistEdit(pl, paths, extra);
            return {
                problem: outcome === "clash"
                    ? "Подборку изменили с другого устройства — открой её и выбери версию."
                    : "Подборки «" + name + "» больше нет.",
                reopen: true,
                // При выборе «Оставить мою» правка ещё дойдёт.
                queued: outcome === "clash",
            };
        }
        // Отложенная уже дошла — правка ложится поверх неё.
        try {
            put = await putPlaylistTracks(name, paths, now.revision);
        } catch (e) {
            put = null;
        }
        if (!put || unreachableStatus(put.status)) return keepForLater();
    }
    if (put.status === 409) return { problem: elsewhere };
    if (!put.ok) {
        const data = await put.json().catch(() => ({}));
        throw new Error(data.detail || ("Ошибка " + put.status));
    }
    if (waiting) dropPendingEdit(name, waiting.seq);
    const saved = await put.json().catch(() => null);
    rememberPlaylist(saved);
    editRetryFailures = 0;
    return { done: true, saved };
}

/* ---------------- ♥ Любимое ----------------
 *
 * «Любимое» — это подборка Monday (решение 20.10.2026): сердце в плеере
 * кладёт играющий трек в её начало или убирает оттуда. Отдельного списка
 * нет — Monday видит и скачанная копия на телефоне (раньше — Navidrome и Amperfy).
 * Подборки нет — сердца нет.
 */
const FAVOURITES = "Monday";
/* Как подборка называется на экране (решение 20.11.2026): файл остаётся
 * Monday.m3u — от имени зависит скачанное на айфоне (и зависели Navidrome с Amperfy), —
 * а в плеере она «Любимое ♥» и стоит первой. */
const FAVOURITES_LABEL = "Любимое ♥";

function playlistLabel(name) {
    return name === FAVOURITES ? FAVOURITES_LABEL : name;
}

/* Имя рядом с обложкой: там ♥ уже нарисовано (обложка «Любимого» без своей
 * картинки — сердце), и «Любимое ♥» давало два сердца подряд. В тексте без
 * обложки (меню, записки) — playlistLabel, с сердцем. */
function playlistTitle(name) {
    return name === FAVOURITES ? "Любимое" : name;
}
/* У «Любимого» ♥ у названия дорисовывает CSS (.fav-title::after) и прячет,
 * пока на обложке нарисовано сердце (.is-heart): при своей картинке сердце
 * остаётся, при сердце-обложке не двоится. */
function markFavouriteTitle(node, name) {
    if (node) node.classList.toggle("fav-title", name === FAVOURITES);
    return node;
}

/* «★ …» собирает служба каждую ночь (shelves) — звёздочку нигде не
 * объясняли (аудит 19.11, п. 13). Пояснение — под названием. */
const AUTO_PLAYLIST_NOTE = "обновляется сама каждую ночь";
function isAutoPlaylist(name) {
    return typeof name === "string" && name.startsWith("★");
}
/* Под карточкой места на одну короткую строку: у «★» число треков всегда
 * одно и то же, важнее сказать, что она собирается сама. */
function playlistSubtitle(name, tracks) {
    return isAutoPlaylist(name) ? "обновляется сама" : tracksWord(tracks);
}

function favouritesFirst(list) {
    if (!Array.isArray(list)) return [];
    const at = list.findIndex(p => p && p.name === FAVOURITES);
    return at > 0 ? [list[at], ...list.slice(0, at), ...list.slice(at + 1)] : list;
}

let favouritePaths = null;  // Set путей Monday; null — ещё не знаем или её нет
let favouritesRevision = null;  // версия, с которой они прочитаны
let favouriteBusy = false;

/* Одно чтение за раз: при запуске его просили и DOMContentLoaded, и список
 * подборок (favouritesListed — версии ещё нет), и Monday (~1100 записей)
 * качалась дважды, мешая первому экрану. */
/* again === true — прочесть заново, даже если чтение уже идёт (вход с новым
 * ключом: идущее чтение было без него). Из DOMContentLoaded сюда приходит
 * событие — оно не «заново». */
let favouritesLoading = null;
let favouritesAgain = false;
function loadFavourites(again) {
    if (favouritesLoading) {
        if (again === true) favouritesAgain = true;
        return favouritesLoading;
    }
    favouritesLoading = readFavourites().finally(() => {
        favouritesLoading = null;
        if (favouritesAgain) {
            favouritesAgain = false;
            loadFavourites();
        }
    });
    return favouritesLoading;
}

async function readFavourites() {
    if (favouriteBusy) return;  // запись сама скажет, что вышло
    try {
        const r = await fetch("/api/playlists/" + encodeURIComponent(FAVOURITES) + "/tracks", { headers: headers() });
        if (favouriteBusy) return;
        if (r.status === 404) {
            favouritePaths = null;
        } else if (r.ok) {
            const data = await r.json();
            favouritesRevision = data.revision || null;
            favouritePaths = new Set(withPendingEdit(data).entries.map(e => e.path));
        }
    } catch (e) { /* без сети и без копии — сердце подождёт */ }
    renderFavourite();
}

/* Список подборок обновился (опрос, возврат в приложение): Monday
 * перечитывается, только если её версия другая, — на каждое
 * разблокирование айфона все её строки не качаются. */
function favouritesListed(list) {
    const monday = list.find(p => p.name === FAVOURITES);
    if (!monday) {
        if (favouritePaths) { favouritePaths = null; renderFavourite(); }
        return;
    }
    if (monday.revision !== favouritesRevision || !favouritePaths) loadFavourites();
}

function syncFavourites(pl) {
    if (favouriteBusy) return;
    favouritePaths = new Set(pl.entries.map(e => e.path));
    renderFavourite();
}

function isFavourite(track) {
    return Boolean(track && favouritePaths && favouritePaths.has(track.path));
}

/* Маленькое ♥ у названия трека в списках, если он в любимом (решение
 * 20.11.2026): раньше это было видно только у играющего. */
function loveMark(title, path) {
    if (!title) return;
    const on = Boolean(favouritePaths && favouritePaths.has(path));
    let mark = title.querySelector(".track-love");
    if (on && !mark) {
        mark = document.createElement("span");
        mark.className = "track-love";
        mark.textContent = "♥";
        mark.title = "В любимом";
        /* Диктору — словами: у простого span aria-label не читается, и он
         * произносил «чёрное сердце» посреди названия. */
        mark.setAttribute("role", "img");
        mark.setAttribute("aria-label", "в любимом");
        /* В начале: длинное название обрезается многоточием с конца. */
        title.prepend(mark);
    } else if (!on && mark) {
        mark.remove();
    }
}

function markFavouriteRows() {
    const inFavourites = player.playlist && player.playlist.name === FAVOURITES;
    for (const row of document.querySelectorAll(".track[data-track-path]")) {
        /* В самом «Любимом» сердце у каждой строки ничего не говорит. */
        const skip = inFavourites && row.closest("#playlistTracks");
        loveMark(row.querySelector(".track-title"), skip ? null : row.dataset.trackPath);
    }
}

function renderFavourite() {
    markFavouriteRows();
    const button = document.getElementById("playerLove");
    if (!button) return;
    const track = player.queue[player.index];
    button.hidden = !track || !favouritePaths || isOutside(track);
    const on = isFavourite(track);
    button.classList.toggle("is-on", on);
    // Состояние — в aria-pressed, подпись постоянная: иначе диктор говорит его дважды.
    button.setAttribute("aria-pressed", String(on));
    button.setAttribute("aria-label", "Любимое");
    button.title = on ? "Убрать из любимого" : "В любимое";
}

/* Сказать, что вышло. undo — кнопка «Вернуть». */
function sayFavourite(text, undo) {
    if (undo) setPlayerNoteAction(text, "Вернуть", undo);
    else setPlayerNote(text);
}

/* Прочитать Monday, поправить список change(paths) → новый список и
 * записать. Сердце меняется сразу, не дожидаясь сервера; отказ вернёт как
 * было. Возвращает { result, before } или null, если Monday нет. */
async function editFavourites(track, change) {
    await flushSettled();  // иначе отложенная правка и эта обгоняют друг друга
    /* X-Fresh: sw.js тогда ждёт сеть полный срок, а не отдаёт копию через
     * 2,5 с — правке нужна свежая ревизия. */
    const got = await fetch("/api/playlists/" + encodeURIComponent(FAVOURITES) + "/tracks",
        { headers: { ...headers(), "X-Fresh": "1" } });
    if (got.status === 404) { favouritePaths = null; return null; }
    if (!got.ok) throw new Error("Ошибка " + got.status);
    const pl = withPendingEdit(await got.json());
    const paths = pl.entries.map(e => e.path);
    const next = change(paths);
    favouritePaths = new Set(next);
    renderFavourite();
    const result = await writePlaylistPaths(pl, next, [track]);
    if (result.problem && !result.queued) favouritePaths = new Set(paths);
    if (result.saved) favouritesRevision = result.saved.revision || favouritesRevision;
    if (result.later || result.done) showWrittenPlaylist(FAVOURITES, result.saved);
    else if (result.reopen && playlistOnScreen(FAVOURITES)) await openPlaylist(FAVOURITES);
    return { result, paths };
}

function favouriteFailed(e) {
    // Обрыв связи fetch сообщает по-английски («Failed to fetch»).
    sayFavourite(e instanceof TypeError ? "Нет связи с сервером, а копии любимого здесь нет — попробуйте позже"
        : humanError(e));
}

async function toggleFavourite(track = player.queue[player.index]) {
    if (!track || isOutside(track) || favouriteBusy) return;
    favouriteBusy = true;
    const before = favouritePaths;
    let removedAt = [];
    let liked = false;
    try {
        const edit = await editFavourites(track, paths => {
            liked = paths.includes(track.path);
            if (!liked) return [track.path, ...paths];
            /* Убираются все копии строки — иначе сердце осталось бы залитым;
             * где они стояли — для «Вернуть». */
            removedAt = paths.flatMap((p, i) => (p === track.path ? [i] : []));
            return paths.filter(p => p !== track.path);
        });
        if (!edit) return;
        const { result } = edit;
        if (result.problem) { sayFavourite(result.problem); return; }
        const undo = liked ? () => restoreFavourite(track, removedAt) : null;
        if (result.later) {
            sayFavourite(liked ? "Без сети — уберу из любимого, когда сеть вернётся"
                : "Без сети — добавлю в любимое, когда сеть вернётся", undo);
        } else {
            sayFavourite(liked ? "Убрано из любимого." : "Добавлено в любимое", undo);
        }
        playlists();
    } catch (e) {
        favouritePaths = before;
        favouriteFailed(e);
    } finally {
        favouriteBusy = false;
        renderFavourite();
    }
}

/* «Вернуть» после снятого сердца: на те же места, что были, — в свежую
 * версию Monday, а не поверх неё старым списком. */
async function restoreFavourite(track, positions) {
    if (favouriteBusy) {
        sayFavourite("Ещё сохраняю — нажмите «Вернуть» ещё раз", () => restoreFavourite(track, positions));
        return;
    }
    favouriteBusy = true;
    try {
        const edit = await editFavourites(track, paths => {
            if (paths.includes(track.path)) return paths;
            const next = paths.slice();
            for (const at of positions) next.splice(Math.min(at, next.length), 0, track.path);
            return next;
        });
        if (!edit) return;
        const { result } = edit;
        if (result.problem) sayFavourite(result.problem);
        else sayFavourite(result.later ? "Без сети — верну, когда сеть вернётся" : "Вернули в любимое");
        playlists();
    } catch (e) {
        favouriteFailed(e);
    } finally {
        favouriteBusy = false;
        renderFavourite();
    }
}

document.addEventListener("DOMContentLoaded", loadFavourites);

function playFromLibrary(track, rows) {
    playQueue(rows, rows.findIndex(r => r.path === track.path), "manual", { kind: "library" });
}

/* ---------------- Desktop shell bridge ---------------- */

/* The GTK shell registers a "mpris" message handler and mirrors whatever
 * arrives here onto the session bus, which is what makes the laptop's media
 * keys work. In a plain browser tab window.webkit is absent and every call
 * below is a no-op, so the page behaves identically either way. */
function notifyShell() {
    const handler = window.webkit && window.webkit.messageHandlers
        && window.webkit.messageHandlers.mpris;
    if (!handler) return;
    const track = player.queue[player.index];
    handler.postMessage(JSON.stringify({
        status: !track ? "stopped" : (audioPaused() ? "paused" : "playing"),
        path: track ? track.path : "",
        title: track ? (track.title || track.path) : "",
        artist: track ? (track.artist || "") : "",
        album: track ? (track.album || "") : "",
        outside: Boolean(track && isOutside(track)),
        position: player.audio.currentTime || 0,
        duration: player.audio.duration || (track ? track.duration : 0) || 0,
    }));
}

for (const event of ["play", "pause", "ended", "loadedmetadata"]) {
    onAudio(event, notifyShell);
}

/* Кнопки должны показывать своё состояние сразу, а не после первого нажатия. */
renderPlayerModes();

/* ---------------- Громкость ----------------
 *
 * Своя громкость нужна там, где страница — не единственное, что звучит: на
 * ноутбуке системный ползунок тянет за собой всё сразу.
 *
 * На iOS её не будет, и это не недоделка. Apple отдаёт громкость физическим
 * кнопкам: `audio.volume` там только для чтения и всегда возвращает 1,
 * слушается один `muted`. Обойти это можно было бы через Web Audio, но там
 * звук замолкает, стоит странице уйти в фон, — плеер потерял бы фоновое
 * воспроизведение ради ползунка. Поэтому блок просто не показывается, и
 * проверяется это опытом, а не разбором названия браузера: подставляем
 * значение и смотрим, осталось ли оно.
 */

const VOLUME_KEY = "playerVolume";

/* ReplayGain: трек, измеренный громче опорных −18 LUFS, звучит тише на свою
 * поправку. Только вниз — громкость <audio> выше 1 не бывает, а поднимать
 * тихие треки через Web Audio значит потерять фоновое воспроизведение (см.
 * выше). Треки громче опорного — почти всё с YouTube — выравниваются. */
function gainFactor(gain = player.trackGain, boost = 0) {
    if (typeof gain !== "number") return 1;
    return Math.min(1, Math.pow(10, (gain + boost) / 20));
}

/* glide — вести к новой громкости плавно (подъём тихих мест), а не сразу. */
function applyVolume(glide = false) {
    if (!player.volumeAdjustable) return;
    const level = player.userVolume * gainFactor(player.trackGain, player.boost) * player.fadeLevel;
    /* Элемент в графе Web Audio («как диджей», mix.js): громкость ведёт узел. */
    if (typeof mixVolume === "function" && mixVolume(player.audio, level, glide)) return;
    player.audio.volume = level;
    player.audio.muted = player.muted;  // свежий элемент (freshDeck) мог прийти из графа, где muted снят
}

/* ---------------- Ровная громкость ----------------
 *
 * ReplayGain уравнивает треки целиком, а начала у них разные — от −31 до −17
 * LUFS (замер 18.12.2026): листаешь, и один «тихий», другой «громкий». Служба
 * посчитала для каждого трека, на какой секунде сколько дБ прибавить
 * (adder/leveling.py): строка, знак на секунду, значение — посреди секунды.
 * Громче, чем записано в файле, не бывает (gainFactor ≤ 1). Нет кривой — как
 * раньше: только ReplayGain. */
const LEVEL_KEY = "quietLift";
const LEVELS_EVERY_MS = 60 * 60 * 1000;
const LEVEL_LOOK = 0.25;   // с: громкость ставится чуть вперёд — timeupdate редкий
const levels = { step: 0.5, curves: {}, at: 0, busy: false };

function quietLiftEnabled() {
    try { return localStorage.getItem(LEVEL_KEY) !== "0"; } catch (e) { return true; }
}
levels.on = quietLiftEnabled();

function boostAt(path, t) {
    const curve = levels.on && Object.hasOwn(levels.curves, path) ? levels.curves[path] : "";
    if (typeof curve !== "string" || !curve || !(t >= 0)) return 0;
    const value = (k) => (parseInt(curve[Math.max(0, k)] || "0", 36) || 0) * levels.step;
    const x = t - 0.5;
    const k = Math.floor(x);
    return value(k) + (value(k + 1) - value(k)) * (x - k);
}

function levelTick() {
    const track = player.queue[player.index];
    if (!track || player.switching) return;
    const at = typeof mixHeardTime === "function" ? mixHeardTime(player.audio) : player.audio.currentTime;
    const boost = boostAt(track.path, at + LEVEL_LOOK);
    if (Math.abs(boost - player.boost) < 0.05) return;
    player.boost = boost;
    applyVolume(true);
}

/* Кривые всей фонотеки — одним ответом, раз в час: сервер ответит 304, если
 * ничего не изменилось; без сети отвечает копия service worker'а. */
async function loadLevels() {
    if (levels.busy || !player.volumeAdjustable || (levels.at && Date.now() - levels.at < LEVELS_EVERY_MS)) return;
    levels.busy = true;
    try {
        const r = await fetchWithin("/api/levels", { headers: headers() }, 20000);
        if (r.status === 404) levels.at = Date.now();  // служба старее страницы
        if (!r.ok) return;
        const data = await r.json();
        if (!data || typeof data.curves !== "object" || !(data.step > 0)) return;
        levels.step = data.step;
        levels.curves = data.curves || {};
        levels.at = Date.now();
    } catch (e) {
        /* нет сети — до следующего трека играет как раньше */
    } finally {
        levels.busy = false;
    }
}

function setQuietLift(on) {
    levels.on = on;
    try { localStorage.setItem(LEVEL_KEY, on ? "1" : "0"); } catch (e) { /* приватное окно */ }
    levelTick();
}

/* Пауза для кнопок и экрана. Пока звучит переход «как диджей», уходящий трек
 * может уже доиграть без звука — но музыка играет. */
function audioPaused() {
    return player.audio.paused && !(typeof mixSounding === "function" && mixSounding());
}

function volumeIsAdjustable() {
    const before = player.audio.volume;
    try {
        player.audio.volume = 0.42;
        return Math.abs(player.audio.volume - 0.42) < 0.01;
    } finally {
        player.audio.volume = before;
    }
}

/* Заполнение ползунка: WebKit не красит пройденную часть сам, поэтому доля
 * уходит в CSS переменной, а рисует её style.css. Рядом — то же число в
 * процентах: по полоске не скажешь, 60 там или 70. */
function paintVolume(level) {
    const slider = document.getElementById("playerVolumeRange");
    const value = document.getElementById("playerVolumeValue");
    const percent = Math.round(level * 100) + "%";
    if (slider) {
        slider.style.setProperty("--vol", String(level));
        slider.setAttribute("aria-valuetext", percent);
    }
    if (value) value.textContent = percent;
}

function updateVolumeIcon() {
    const icon = document.getElementById("playerVolumeIcon");
    const button = document.getElementById("playerMute");
    if (!icon || !button) return;

    const silent = player.muted || player.userVolume === 0;
    icon.setAttribute("d", silent
        ? "M4 9v6h4l5 4V5L8 9zM17 9l4 6M21 9l-4 6"
        : "M4 9v6h4l5 4V5L8 9zM16 9a4 4 0 0 1 0 6");
    button.setAttribute("aria-label", silent ? "Включить звук" : "Выключить звук");
    button.setAttribute("title", silent ? "Включить звук" : "Выключить звук");
    /* Без звука ползунок остаётся на месте — к нему вернётся громкость, — но
     * гаснет вместе с числом, чтобы 60% не читались как «играет на 60». */
    const box = document.getElementById("playerVolume");
    if (box) box.classList.toggle("is-muted", player.muted);
    const slider = document.getElementById("playerVolumeRange");
    if (slider) {
        const percent = Math.round(player.userVolume * 100) + "%";
        slider.setAttribute("aria-valuetext",
            player.muted ? percent + ", звук выключен" : percent);
    }
}

function setVolumeFromSlider(value) {
    const level = Math.min(100, Math.max(0, Number(value) || 0)) / 100;
    player.muted = false;
    player.audio.muted = false;
    player.userVolume = level;
    applyVolume();
    paintVolume(level);
    try { localStorage.setItem(VOLUME_KEY, String(level)); } catch (e) { /* приватное окно */ }
    updateVolumeIcon();
}

function toggleMute() {
    player.muted = !player.muted;
    player.audio.muted = player.muted;
    applyVolume();  // в графе Web Audio «без звука» — это узел, muted снимется (mix.js)
    /* Нажал «без звука» на нуле — это просьба вернуть звук, а не поставить
     * беззвучное воспроизведение: поднимаем ползунок до половины. */
    if (!player.muted && player.userVolume === 0) setVolumeFromSlider(50);
    const slider = document.getElementById("playerVolumeRange");
    if (slider) slider.value = String(Math.round(player.userVolume * 100));
    updateVolumeIcon();
}

function initVolume() {
    const box = document.getElementById("playerVolume");
    const slider = document.getElementById("playerVolumeRange");
    if (!box || !slider || !volumeIsAdjustable()) return;

    let saved = 1;
    try {
        const stored = parseFloat(localStorage.getItem(VOLUME_KEY));
        if (Number.isFinite(stored) && stored >= 0 && stored <= 1) saved = stored;
    } catch (e) { /* приватное окно — играем на полной */ }

    player.volumeAdjustable = true;
    /* Переходы держатся на громкости страницы — кнопка там, где она слушается. */
    const fade = document.getElementById("playerFadeWrap");
    if (fade) fade.hidden = false;
    player.userVolume = saved;
    applyVolume();
    slider.value = String(Math.round(saved * 100));
    paintVolume(saved);
    box.hidden = false;
    updateVolumeIcon();
}

initVolume();
{
    const box = document.getElementById("quietLiftSwitch");
    if (box) box.checked = levels.on;
}

/* Высота панели плеера — в --player. Её ждут отступ под списком и очередь,
 * которая встаёт над панелью, а сама панель бывает в одну, две и три строки
 * в зависимости от ширины. Скрытая панель высоты не имеет — тогда остаётся
 * последнее известное значение. */
function trackPlayerHeight() {
    const bar = document.getElementById("player");
    if (!bar || typeof ResizeObserver === "undefined") return;
    new ResizeObserver(() => {
        /* Раскрытый на весь экран плеер — не полоса: его высота раздула бы
         * отступ страницы и высоту текста песни под ним (look.js). */
        if (bar.hidden || !bar.offsetHeight || document.querySelector(".app.player-open")) return;
        document.documentElement.style.setProperty("--player", bar.offsetHeight + "px");
    }).observe(bar);
}

trackPlayerHeight();

/* Чем в последний раз двигали фокус. Обновляется на перехвате, до чужих
 * обработчиков, чтобы к моменту нажатия значение было уже верным. */
let focusCameFromPointer = false;
document.addEventListener("pointerdown", () => { focusCameFromPointer = true; }, true);
document.addEventListener("keydown", (event) => {
    if (event.key === "Tab") focusCameFromPointer = false;
}, true);

// Пробел — играть/пауза, но только когда не печатаешь.
//
// Раньше это жило в оболочке GTK (desktop/local-spotify.py) и было сломано:
// обработчик на окне срабатывает РАНЬШЕ, чем WebKit отдаёт событие странице,
// поэтому пробел уходил в паузу даже посреди набора в поиске. Здесь, в самой
// странице, видно document.activeElement — и решение принимается верно.
// Заодно пробел появился и в браузерной версии, где его не было вовсе.
document.addEventListener("keydown", (event) => {
    if (event.code !== "Space" && event.key !== " ") return;
    if (event.ctrlKey || event.altKey || event.metaKey) return;

    const el = document.activeElement;
    if (el) {
        const tag = el.tagName;
        // В поле ввода пробел — это пробел. Ползунок громкости — исключение:
        // это тоже <input>, но печатать в нём нечего, а отнимать у него пробел
        // значит ломать «пробел всегда играет/ставит на паузу».
        const isSlider = tag === "INPUT" && el.type === "range";
        if (!isSlider && (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT")) return;
        if (el.isContentEditable) return;
        // В меню пробел выбирает пункт, как и положено.
        if (el.closest && el.closest('[role="menu"]')) return;
        /* Кнопка под фокусом — самый частый случай в жизни: нажал «Добавить»
         * или выбрал подборку, фокус остался там, и пробел снова жал ту же
         * кнопку вместо паузы.
         *
         * Отличаем по тому, как на кнопку попали. Ходить по странице табом —
         * значит управлять клавиатурой, и там пробел обязан нажимать кнопку.
         * Пришли мышью — пробел про воспроизведение.
         *
         * :focus-visible для этого не годится, хотя и выглядит созданным ровно
         * для такого случая: браузер включает его в момент самого нажатия, и
         * внутри обработчика он истинный всегда — проверено. */
        const isButton = tag === "BUTTON" || el.getAttribute("role") === "button";
        if (isButton && !focusCameFromPointer) return;
    }

    event.preventDefault();  // иначе страница ещё и прокрутится
    /* Зажатый пробел шлёт повторы — и плеер мигал пауза-игра-пауза. */
    if (event.repeat) return;
    togglePlay();
});


/* ---------------- Горячие клавиши (ноутбук) ----------------
 *
 * По коду клавиши (event.code), а не по букве: в русской раскладке L — это
 * «д», M — «ь», а работать должно одинаково. Не мешают печатать: в поле
 * ввода, в меню и на ползунке клавиши остаются их. Пробел — выше, отдельно. */
const HOTKEYS = [
    ["Пробел", "играть / пауза"],
    ["← / →", "назад / вперёд на 5 секунд"],
    ["Shift + ← / →", "прошлый / следующий трек"],
    ["L", "♥ — в «Любимое» или убрать"],
    ["M", "без звука / со звуком"],
    ["B", "отметить: звучит плохо (переход или трек)"],
    ["/", "поиск"],
    ["?", "эта подсказка"],
];

function hotkeyBlocked(el) {
    if (!el) return false;
    const tag = el.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || el.isContentEditable) return true;
    /* Открыто окно («Итоги», подсказка клавиш) — стрелки листают его, а не трек. */
    return Boolean(el.closest && el.closest('dialog[open], [role="menu"], [role="listbox"], [role="radiogroup"], [role="tablist"]'));
}

function focusSearch() {
    if (typeof switchView === "function") switchView("viewSearch");
    const side = document.getElementById("sideSearch");
    const field = side && side.offsetParent ? side : document.getElementById("searchEverywhere");
    if (field) { field.focus(); field.select(); }
}

function showHotkeys() {
    const dialog = document.getElementById("keysDialog");
    if (!dialog) return;
    const list = document.getElementById("keysList");
    if (!list.childElementCount) {
        for (const [key, what] of HOTKEYS) {
            const k = document.createElement("dt");
            for (const [i, part] of key.split(" + ").entries()) {
                if (i) k.append(" + ");
                const kbd = document.createElement("kbd");
                kbd.textContent = part;
                k.appendChild(kbd);
            }
            const d = document.createElement("dd");
            d.textContent = what;
            list.append(k, d);
        }
    }
    if (!dialog.open) dialog.showModal();
}

document.addEventListener("keydown", (event) => {
    if (event.defaultPrevented || event.ctrlKey || event.altKey || event.metaKey) return;
    if (openMenu) return;
    const dialogOpen = document.querySelector("dialog[open]");
    /* «?» и «/» — и по клавише, и по знаку: в русской раскладке на этой
     * клавише «.» и «,», а знак «?» стоит на Shift+7. */
    const help = (event.code === "Slash" && event.shiftKey) || event.key === "?";
    if (help) {
        if (dialogOpen && dialogOpen.id !== "keysDialog") return;
        if (hotkeyBlocked(document.activeElement)) return;
        event.preventDefault();
        const dialog = document.getElementById("keysDialog");
        if (dialog && dialog.open) dialog.close(); else showHotkeys();
        return;
    }
    if (dialogOpen || hotkeyBlocked(document.activeElement)) return;
    const current = player.queue[player.index];
    switch (event.code) {
    case "ArrowLeft":
    case "ArrowRight": {
        if (!current) return;
        event.preventDefault();
        const forward = event.code === "ArrowRight";
        if (event.shiftKey) {
            if (event.repeat) return;
            if (forward) nextTrack("key"); else prevTrack();
        } else if (seekTotal()) {
            commitSeek(seekPosition() + (forward ? 5 : -5));
        }
        return;
    }
    case "KeyL":
        if (!current || event.shiftKey || event.repeat) return;
        event.preventDefault();
        toggleFavourite();
        return;
    case "KeyM":
        if (event.shiftKey || event.repeat) return;
        event.preventDefault();
        toggleMute();
        return;
    case "KeyB":
        if (!current || event.shiftKey || event.repeat || typeof markBadSound !== "function") return;
        event.preventDefault();
        markBadSound("key");
        return;
    case "Slash":
        event.preventDefault();
        focusSearch();
        return;
    default:
        if (event.key === "/") { event.preventDefault(); focusSearch(); }
        return;
    }
});


/* ---------------- Fades ----------------
 *
 * Плавный переход — затухание, а не наложение двух треков: настоящий
 * кроссфейд требует второго <audio>, а на iPhone ещё и Web Audio, который
 * обрывает фоновое воспроизведение. Конец трека уходит в тишину, начало
 * следующего из неё выходит; считается по позиции в треке, поэтому перемотка
 * и повтор не сбивают. Там, где громкость странице не подчиняется (iOS),
 * переход не предлагается — кнопки нет. Таймер сна был здесь же; убран
 * 15.11.2026 по просьбе.
 */

const FADE_KEY = "playerFade";

/* Пока новый трек грузится, длительность у него ещё не известна (NaN).
 * Раньше это значило «без перехода» — громкость 1, и первую секунду трек
 * звучал в полную силу, а потом, когда длительность приходила, резко
 * проваливался в тишину и только тогда выходил из неё. Теперь начало трека
 * выходит из тишины всегда; длительность нужна лишь для конца трека и для
 * правила «слишком короткий — без перехода». */
function fadeTick() {
    const a = player.audio;
    let level = 1;
    /* Новый трек выбран, а ссылка ещё не пришла — прежний молчит (playAt). */
    if (player.switching && player.volumeAdjustable) {
        level = 0;
    } else if (player.fadeSeconds > 0) {
        const known = Number.isFinite(a.duration);
        if (!known || a.duration > player.fadeSeconds * 2) {
            if (a.currentTime < player.fadeSeconds && !player.mixAdopted) level = a.currentTime / player.fadeSeconds;
            /* Конец трека уведёт переход «как диджей» — без затухания. */
            const mixing = typeof mixHoldsEnd === "function" && mixHoldsEnd();
            if (known && !mixing) {
                const left = a.duration - a.currentTime;
                if (left < player.fadeSeconds) level = Math.min(level, Math.max(0, left / player.fadeSeconds));
            }
        }
    }
    if (level !== player.fadeLevel) {
        player.fadeLevel = level;
        applyVolume();
    }
    smoothFade(player.volumeAdjustable && level < 1 && !audioPaused());
}

/* timeupdate приходит раза четыре в секунду — громкость менялась ступеньками,
 * заметными на слух в тихом месте. Пока идёт переход, её ведёт ещё и частый
 * таймер. setInterval, а не requestAnimationFrame: тот в фоновой вкладке
 * стоит совсем. Таймер там тоже могут замедлить (почти тихую вкладку браузер
 * звучащей не считает) — тогда остаётся timeupdate, как было раньше. */
let fadeTimer = null;
function smoothFade(on) {
    if (on && !fadeTimer) fadeTimer = setInterval(fadeTick, 40);
    if (!on && fadeTimer) { clearInterval(fadeTimer); fadeTimer = null; }
}

/* seconds — 0, 3, 6 или "dj": переход «как диджей» (mix.js), а где он не
 * выйдет (айфон не в счёт — там кнопки нет), — затухание 3 с. */
function setFade(seconds) {
    closeFadeMenu();
    player.djMode = seconds === "dj";
    player.fadeSeconds = player.djMode ? 3 : seconds;
    try { localStorage.setItem(FADE_KEY, String(seconds)); } catch (e) { /* приватное окно */ }
    if (player.djMode && typeof mixEnable === "function") mixEnable();
    renderFadeChoice();
    fadeTick();
}

function renderFadeChoice() {
    const chosen = player.djMode ? "dj" : String(player.fadeSeconds);
    for (const button of document.querySelectorAll("#playerFadeMenu [data-fade]")) {
        button.setAttribute("aria-checked", String(button.dataset.fade === chosen));
    }
    /* Выбранный режим — подписью под значком. */
    const label = document.getElementById("playerFadeLabel");
    if (label) {
        label.textContent = chosen === "dj" ? "DJ" : chosen === "0" ? "" : chosen + " с";
        label.hidden = !label.textContent;
    }
}

function closeFadeMenu() {
    const menu = document.getElementById("playerFadeMenu");
    if (menu) menu.hidden = true;
}

function toggleFadeMenu() {
    const menu = document.getElementById("playerFadeMenu");
    if (menu) menu.hidden = !menu.hidden;
}

document.addEventListener("click", (event) => {
    const menu = document.getElementById("playerFadeMenu");
    if (menu && !menu.hidden && !event.target.closest(".fade-wrap")) menu.hidden = true;
});

(function initFade() {
    try {
        const stored = localStorage.getItem(FADE_KEY);
        const saved = parseInt(stored, 10);
        if (saved === 3 || saved === 6) player.fadeSeconds = saved;
        if (stored === "dj") { player.djMode = true; player.fadeSeconds = 3; }
    } catch (e) { /* приватное окно — без перехода */ }
    renderFadeChoice();
})();
