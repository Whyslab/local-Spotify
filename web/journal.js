/* ---------------- Журнал всех действий (adder/journal.py) ----------------
 *
 * Каждое действие на странице — строкой в журнал службы: нажатия (любая
 * кнопка, ссылка, строка трека), изменения полей, горячие клавиши, переходы
 * между экранами, события звука, ошибки страницы и подвисания. Плеер
 * дописывает смысловые события сам: journal("player:next", {...}).
 *
 * Пишется пачками раз в JOURNAL_FLUSH_MS и при уходе со страницы; без сети
 * копится в localStorage (до JOURNAL_KEEP) и уходит потом. Журнал никогда не
 * мешает работе: любой его сбой молча глотается.
 *
 * Читать: на сервере `scripts/journal.py --since "сегодня 20:00"`.
 *
 * Файл грузится первым: остальные скрипты зовут journal() с самого начала.
 */

const JOURNAL_FLUSH_MS = 4000;
const JOURNAL_BATCH = 200;          // столько за один запрос (сервер берёт до 500)
const JOURNAL_KEEP = 3000;          // столько хранить без сети
const JOURNAL_STORE_KEY = "journalPending";
const JOURNAL_DEVICE_KEY = "handoffDevice";  // тот же id, что у «Продолжить» (handoff.js)

const journalState = {
    buffer: [],
    sending: false,
    device: "",
    lastKey: "",
    lastKeyAt: 0,
    /* Номер события: начало — свой на каждую загрузку страницы, дальше счётчик.
     * Сохранённое и досланное после перезагрузки сервер узнаёт и не пишет
     * второй раз (ревью 02.12.2026). */
    run: Date.now().toString(36) + Math.random().toString(36).slice(2, 6),
    seq: 0,
};

function journalDevice() {
    if (journalState.device) return journalState.device;
    let id = "";
    try { id = localStorage.getItem(JOURNAL_DEVICE_KEY) || ""; } catch (e) { /* закрыто */ }
    if (id.length < 8) {
        id = (crypto.randomUUID ? crypto.randomUUID() : String(Math.random()).slice(2) + Date.now());
        try { localStorage.setItem(JOURNAL_DEVICE_KEY, id); } catch (e) { /* свой на сеанс */ }
    }
    journalState.device = id;
    return id;
}

/* Одно событие. action — короткое имя («click», «player:next»), detail —
 * объект или текст, path — трек, если событие о нём. */
function journal(action, detail = null, path = "") {
    try {
        const event = { t: Date.now(), a: String(action).slice(0, 200), i: journalState.run + "." + (++journalState.seq).toString(36) };
        if (path) event.p = String(path).slice(0, 4096);
        if (detail !== null && detail !== undefined && detail !== "") event.d = detail;
        journalState.buffer.push(event);
        if (journalState.buffer.length > JOURNAL_KEEP) journalState.buffer.splice(0, journalState.buffer.length - JOURNAL_KEEP);
        if (journalState.buffer.length >= JOURNAL_BATCH) journalFlush();
    } catch (e) { /* журнал не мешает */ }
}

function journalToken() {
    try { return localStorage.getItem("token") || ""; } catch (e) { return ""; }
}

async function journalFlush(leaving = false) {
    if (journalState.sending || !journalState.buffer.length) return;
    const token = journalToken();
    if (!token) return;  // не вошли — подождёт
    journalState.sending = true;
    try {
        while (journalState.buffer.length) {
            /* keepalive-запрос при уходе со страницы ограничен 64 КБ — пачки меньше. */
            const size = leaving ? 60 : JOURNAL_BATCH;
            let batch = journalState.buffer.slice(0, size);
            let body = JSON.stringify({ events: batch });
            /* Крупная пачка не влезла бы: уходит 10, остальные ждут в буфере. */
            if (leaving && body.length > 60000) {
                batch = batch.slice(0, 10);
                body = JSON.stringify({ events: batch });
            }
            const response = await fetch("/api/events", {
                method: "POST",
                headers: {
                    "Authorization": "Bearer " + token,
                    "Content-Type": "application/json",
                    "X-Device": journalDevice(),
                },
                body,
                keepalive: leaving,
                /* Спящий туннель молчит минутами, и «отправляю» не снялось бы. */
                signal: AbortSignal.timeout(20000),
            });
            /* 422 — пачка с чем-то негодным: выбросить, а не слать вечно. */
            if (!response.ok && response.status !== 422) break;
            journalState.buffer.splice(0, batch.length);
            if (leaving) break;
        }
    } catch (e) {
        /* нет сети — отправится потом */
    } finally {
        journalState.sending = false;
    }
}

/* Копия неотправленного — до 3000 событий, сотни килобайт без сети, и запись
 * в localStorage держит страницу. Уход в фон — худший миг для большой записи:
 * айфон в кармане как раз решает, жить ли странице. Поэтому много накопленного
 * пишется заранее, пока страница на виду (не чаще раза в JOURNAL_SAVE_MS), а
 * при уходе сразу — только если его немного: убитая в фоне страница таймера не
 * дождётся, а её последние события — самые нужные. */
const JOURNAL_SAVE_MS = 5000;
const JOURNAL_SMALL = 200;          // столько событий пишется за миг
let journalSavedAt = 0;
let journalSaveTimer = null;
let journalStored = false;          // в localStorage лежит копия

function journalSaveSoon() {
    if (journalSaveTimer !== null) return;
    const wait = Math.max(250, journalSavedAt + JOURNAL_SAVE_MS - Date.now());
    journalSaveTimer = setTimeout(journalSave, wait);
}

function journalSave() {
    clearTimeout(journalSaveTimer);
    journalSaveTimer = null;
    journalSavedAt = Date.now();
    try {
        journalStored = journalState.buffer.length > 0;
        if (journalStored) localStorage.setItem(JOURNAL_STORE_KEY, JSON.stringify(journalState.buffer.slice(-JOURNAL_KEEP)));
        else localStorage.removeItem(JOURNAL_STORE_KEY);
    } catch (e) { /* хранилище полно — без копии */ }
}

(function journalRestore() {
    try {
        const saved = JSON.parse(localStorage.getItem(JOURNAL_STORE_KEY) || "[]");
        if (Array.isArray(saved) && saved.length) journalState.buffer.push(...saved.slice(-JOURNAL_KEEP));
        localStorage.removeItem(JOURNAL_STORE_KEY);
    } catch (e) { /* испорченная копия — без неё */ }
})();

setInterval(() => journalFlush().then(() => {
    if (journalState.buffer.length || journalStored) journalSaveSoon();
}), JOURNAL_FLUSH_MS);

/* ---------------- Что записывается само ---------------- */

/* Кратко, какой это элемент: его подпись, id и классы, а у строки трека — путь. */
function journalDescribe(el) {
    const info = {};
    if (!el || !el.tagName) return info;
    info.el = el.tagName.toLowerCase();
    if (el.id) info.id = el.id;
    const cls = typeof el.className === "string" ? el.className.trim().split(/\s+/).slice(0, 4).join(" ") : "";
    if (cls) info.cls = cls;
    const label = el.getAttribute("aria-label") || el.getAttribute("title") || (el.textContent || "").trim();
    if (label) info.label = label.replace(/\s+/g, " ").slice(0, 80);
    for (const [key, value] of Object.entries(el.dataset || {})) {
        if (Object.keys(info).length > 12) break;
        info["data-" + key] = String(value).slice(0, 200);
    }
    const row = el.closest("[data-track-path]");
    if (row && row.dataset.trackPath) info.track = row.dataset.trackPath;
    return info;
}

function journalView() {
    try { return typeof activeView === "string" ? activeView : ""; } catch (e) { return ""; }
}

const JOURNAL_CLICKABLE = "button, a, [role=button], [role=menuitem], [role=menuitemradio], [role=tab], [role=option], "
    + "summary, label, input[type=checkbox], input[type=radio], [data-track-path], .card, [onclick]";

document.addEventListener("click", (event) => {
    try {
        const target = event.target && event.target.closest ? event.target.closest(JOURNAL_CLICKABLE) || event.target : event.target;
        const info = journalDescribe(target);
        info.view = journalView();
        journal("click", info, info.track || "");
    } catch (e) { /* журнал не мешает */ }
}, true);

/* Поля: что выбрали или ввели. Ключ API не пишется никогда. */
function journalFieldValue(el) {
    if (!el) return null;
    if (el.type === "password" || el.id === "tokenInput" || /token|key|pass/i.test(el.name || el.id || "")) return "…";
    if (el.type === "checkbox" || el.type === "radio") return el.checked;
    if (el.type === "file") return el.files ? Array.from(el.files).map(f => `${f.name} (${f.size} Б)`).slice(0, 20) : null;
    return String(el.value).slice(0, 300);
}

document.addEventListener("change", (event) => {
    try {
        const el = event.target;
        const info = journalDescribe(el);
        delete info.label;
        info.value = journalFieldValue(el);
        info.view = journalView();
        journal("change", info);
    } catch (e) { /* журнал не мешает */ }
}, true);

/* Ввод в поиск — не каждую букву, а то, на чём остановились (пауза 1 с). */
let journalTypingTimer = null;
document.addEventListener("input", (event) => {
    const el = event.target;
    if (!el || !(el.matches && el.matches("input[type=search], input[type=text], input:not([type]), textarea"))) return;
    clearTimeout(journalTypingTimer);
    journalTypingTimer = setTimeout(() => {
        try { journal("input", { id: el.id || "", value: journalFieldValue(el), view: journalView() }); } catch (e) { /* — */ }
    }, 1000);
}, true);

/* Клавиши: в полях ввода — только Enter и Escape, иначе — все (горячие). */
document.addEventListener("keydown", (event) => {
    try {
        const el = event.target;
        const typing = el && (el.isContentEditable || /^(input|textarea|select)$/i.test(el.tagName || ""));
        if (typing && event.key !== "Enter" && event.key !== "Escape") return;
        if (event.repeat) return;
        const key = (event.ctrlKey ? "Ctrl+" : "") + (event.altKey ? "Alt+" : "") + (event.metaKey ? "Meta+" : "")
            + (event.shiftKey ? "Shift+" : "") + (event.code || event.key);
        journal("key", { key, in: typing ? (el.id || el.tagName.toLowerCase()) : "", view: journalView() });
    } catch (e) { /* журнал не мешает */ }
}, true);

/* Переходы между экранами: views.js двигает историю сам. */
for (const name of ["pushState", "replaceState"]) {
    const original = history[name];
    history[name] = function (...args) {
        const result = original.apply(this, args);
        try {
            if (name === "pushState") journal("nav", { how: "push", url: String(args[2] || location.href).slice(0, 300), view: journalView() });
        } catch (e) { /* — */ }
        return result;
    };
}
window.addEventListener("popstate", () => journal("nav", { how: "back/forward", url: location.href.slice(0, 300), view: journalView() }));

document.addEventListener("visibilitychange", () => {
    journal("page:" + document.visibilityState);
    if (document.visibilityState === "hidden") {
        journalFlush(true);
        if (journalState.buffer.length <= JOURNAL_SMALL) journalSave();
        else journalSaveSoon();
    }
});
window.addEventListener("pagehide", () => { journal("page:leave"); journalFlush(true); journalSave(); });
window.addEventListener("online", () => { journal("net:online"); journalFlush(); });
window.addEventListener("offline", () => journal("net:offline"));

window.addEventListener("error", (event) => {
    journal("page:error", {
        message: String(event.message || "").slice(0, 500),
        at: `${event.filename || ""}:${event.lineno || 0}:${event.colno || 0}`.slice(-200),
        stack: event.error && event.error.stack ? String(event.error.stack).slice(0, 1500) : "",
    });
});
window.addEventListener("unhandledrejection", (event) => {
    const reason = event.reason;
    journal("page:rejection", {
        message: String(reason && reason.message ? reason.message : reason).slice(0, 500),
        name: reason && reason.name ? reason.name : "",
        stack: reason && reason.stack ? String(reason.stack).slice(0, 1500) : "",
    });
});

/* Подвисания страницы: таймер раз в секунду, опоздал больше чем на 400 мс —
 * значит, страница (или весь компьютер) стояла. В скрытой вкладке таймеры
 * замедляет сам браузер — там не считается. */
(function journalJank() {
    let last = performance.now();
    let timer = null;
    const tick = () => {
        const now = performance.now();
        const late = now - last - 1000;
        last = now;
        if (late > 400) journal("page:jank", { ms: Math.round(late) });
    };
    /* Скрытой странице таймер не нужен: в кармане он только будил телефон. */
    const watch = () => {
        clearInterval(timer);
        last = performance.now();
        timer = document.visibilityState === "visible" ? setInterval(tick, 1000) : null;
    };
    document.addEventListener("visibilitychange", watch);
    watch();
})();

/* ---------------- Звук ----------------
 *
 * События элемента <audio> — с его состоянием: что загружено, грузится ли
 * сеть, сколько буфера впереди. Плеер зовёт journalWatchAudio для каждого
 * своего элемента (их два: текущий и тот, что готовится к переходу).
 */
const JOURNAL_AUDIO_EVENTS = ["loadstart", "loadedmetadata", "canplay", "playing", "pause", "waiting", "stalled",
    "suspend", "abort", "emptied", "ended", "error", "seeking", "seeked", "ratechange"];

function journalAudioState(el) {
    const state = {
        t: Number.isFinite(el.currentTime) ? +el.currentTime.toFixed(2) : null,
        dur: Number.isFinite(el.duration) ? +el.duration.toFixed(1) : null,
        rs: el.readyState,
        ns: el.networkState,
        paused: el.paused,
    };
    try {
        const b = el.buffered;
        for (let i = 0; i < b.length; i++) {
            if (b.start(i) <= el.currentTime + 0.5 && b.end(i) >= el.currentTime) {
                state.ahead = +(b.end(i) - el.currentTime).toFixed(1);
                break;
            }
        }
    } catch (e) { /* — */ }
    if (el.error) state.err = `${el.error.code}${el.error.message ? ": " + el.error.message : ""}`;
    if (el.playbackRate !== 1) state.rate = el.playbackRate;
    return state;
}

function journalAudioPath(el) {
    const src = el.currentSrc || el.getAttribute("src") || "";
    if (!src) return "";
    try { return new URL(src, location.href).searchParams.get("path") || src.slice(0, 200); } catch (e) { return ""; }
}

const journalWatched = new WeakSet();
function journalWatchAudio(el, label) {
    if (!el || journalWatched.has(el)) return;
    journalWatched.add(el);
    el.dataset.journal = label;
    for (const name of JOURNAL_AUDIO_EVENTS) {
        el.addEventListener(name, () => {
            try {
                const state = journalAudioState(el);
                state.el = el.dataset.journal;
                /* Чей элемент: текущий трек плеера или запасной (переход). */
                if (typeof player === "object" && player && player.audio) state.current = player.audio === el;
                journal("audio:" + name, state, journalAudioPath(el));
            } catch (e) { /* — */ }
        });
    }
}

journal("page:open", {
    ua: navigator.userAgent.slice(0, 200),
    w: window.innerWidth,
    h: window.innerHeight,
    dpr: window.devicePixelRatio,
    standalone: Boolean(window.matchMedia && window.matchMedia("(display-mode: standalone)").matches),
    sw: Boolean(navigator.serviceWorker && navigator.serviceWorker.controller),
});
