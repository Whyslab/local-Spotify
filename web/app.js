/* local-Spotify control panel.
 *
 * One rule runs through this file: values coming back from the API are put on
 * the page with textContent and DOM calls, never by assigning innerHTML. Track
 * titles and artist names come from YouTube and from third-party metadata, so
 * they are untrusted strings that happen to be displayed. A test enforces this.
 */

/* Опрос сервера. Часто — только загрузки на «Добавить», пока их видно: там
 * смотрят, как идёт скачивание. Остальное меняется редко, и опрос раз в три
 * секунды писал в журнал службы ~29 тысяч строк в сутки, а в режиме
 * «Альбомы» каждый раз заново качал всю фонотеку. Во вкладке, которую не
 * видно, не опрашивается ничего. */
const POLL_MS = 3000;
const POLL_SLOW_MS = 30000;
/* Пауза после буквы перед поиском. Было 300 (а в «Поиске» 120): весь бюджет
 * ответа в 150 мс уходил на ожидание, ещё до работы. Теперь 30 — в «Поиске»,
 * где выдача считается на месте. Фонотека спрашивает сервер сразу: пауза
 * почти ничего не экономила (запрос и так уходил почти на каждую букву,
 * рисуется только ответ на последний — libraryTicket), а «телефону» с сетью
 * 60 мс стоила цели: 144–152 мс при 150 (замер 08.10.2026). Открытая подборка
 * фильтруется тоже сразу — там это работа на месте и недорогая. */
const SEARCH_DEBOUNCE_MS = 30;
/* Сравнение по-русски — один раз собранное: localeCompare(…, "ru") собирает
 * правила заново на каждое сравнение, а сортировка фонотеки — это тысячи их. */
const RU_ORDER = new Intl.Collator("ru");
const RU_ORDER_BASE = new Intl.Collator("ru", { sensitivity: "base" });

let activeView = "viewHome";
let librarySearchTimer = null;
/* Номер последнего перехода. Медленный ответ (подборка грузилась, а человек
 * тем временем ушёл в фонотеку) не должен возвращать его обратно. */
let navigation = 0;

/* Первый экран нарисован тем, что пришло с сервера (или копией списка фонотеки с
 * телефона — её видно так же), — точка «готово», до которой
 * меряется скорость открытия (scripts/measure_ui.py). Один раз
 * за жизнь страницы: дальше — переходы, а не открытие. Метка ставится в кадре
 * после отрисовки, а не в момент вставки узлов. */
let appReady = false;
function markAppReady() {
    if (appReady) return;
    appReady = true;
    askWorkerNotes();
    requestAnimationFrame(() => {
        performance.mark("app-ready");
        probeMark("ready");
    });
}

/* Замер открытия фонотеки — одна строка в журнале службы на открытие.
 * 24.10.2026 на айфоне строки фонотеки появились секунд через пять после
 * открытия, а на ноутбуке с тем же сервером — за доли секунды; служба
 * отвечала за 0,02 с. Где теряется время, отсюда не видно — эта строка и
 * должна показать: когда ушёл запрос, пришёл ответ, встали и отрисовались
 * строки, и почему отрисовка пропускалась. Замер — с загрузки страницы и с
 * каждого возврата к ней (айфон чаще будит старую страницу, чем грузит
 * новую). Ушла страница в фон — замер кончается: иначе время в кармане
 * читалось бы как медленное открытие. Строк не больше BOOT_PROBE_LINES за
 * жизнь страницы; возвраты без фонотеки их не тратят. */
const BOOT_PROBE_LINES = 20;
const BOOT_PROBE_WAIT_MS = 30000;
let bootProbe = null;
let bootProbeLines = 0;

function startBootProbe(kind) {
    if (bootProbe || bootProbeLines >= BOOT_PROBE_LINES) return;
    const t0 = kind === "load" ? 0 : performance.now();
    bootProbe = { kind, t0, marks: [], skips: {}, calls: 0, view: "", mode: "", rows: "", age: "", cv: "", h: "" };
    bootProbe.timer = setTimeout(() => sendBootProbe("timeout"), BOOT_PROBE_WAIT_MS);
}

/* again — метка последнего из запросов внахлёст: она заменяет прежнюю. */
function probeMark(name, again = false) {
    if (!bootProbe) return;
    const at = bootProbe.marks.findIndex((m) => m.startsWith(name + "@"));
    if (at >= 0 && !again) return;
    const mark = name + "@" + Math.round(performance.now() - bootProbe.t0);
    if (at >= 0) bootProbe.marks[at] = mark;
    else bootProbe.marks.push(mark);
}

function probeSkip(why) {
    if (bootProbe) bootProbe.skips[why] = (bootProbe.skips[why] || 0) + 1;
}

/* Строки встали — через два кадра они на экране; заодно: не пропустил ли
 * браузер первую пачку как невидимую (content-visibility, style.css). Спрашивать
 * надо строку внутри пачки: сама пачка для checkVisibility видна всегда. */
function probeRowsPainted(box) {
    if (!bootProbe) return;
    probeMark("rows");
    const probe = bootProbe;
    requestAnimationFrame(() => requestAnimationFrame(() => {
        if (probe !== bootProbe) return;
        probeMark("paint");
        const first = box.querySelector(".row-chunk > *");
        if (first && first.checkVisibility) {
            probe.cv = first.checkVisibility({ contentVisibilityAuto: true }) ? "1" : "0";
        }
        probe.h = String(Math.round(box.getBoundingClientRect().height));
        sendBootProbe("paint");
    }));
}

function sendBootProbe(end) {
    const probe = bootProbe;
    if (!probe) return;
    bootProbe = null;
    clearTimeout(probe.timer);
    /* Возврат без фонотеки — мерить нечего. Загрузку шлём всегда: 25.10.2026
     * фонотека встала за 0,07 с после нажатия, а между выдачей страницы
     * сервером и первым запросом её скриптов прошло 2,7 с. net= — путь самой
     * страницы: worker, запрос, первый и последний байт, разбор (мс от
     * открытия); js= — то же для app.js. Ожидание здесь при быстром сервере —
     * это service worker (sw.js), а не сеть. */
    if (!probe.calls && probe.kind !== "load") return;
    bootProbeLines += 1;
    let nav = "";
    let net = "";
    let js = "";
    let css = "";
    try {
        const entry = performance.getEntriesByType("navigation")[0];
        nav = entry?.type || "";
        if (probe.kind === "load" && entry) {
            net = [entry.workerStart, entry.fetchStart, entry.requestStart, entry.responseStart,
                entry.responseEnd, entry.domInteractive].map(Math.round).join(",");
            const files = performance.getEntriesByType("resource");
            const script = files.find((e) => e.name.includes("/static/app.js"));
            if (script) js = [script.startTime, script.responseStart, script.responseEnd].map(Math.round).join(",");
            /* style.css стоит в начале страницы, app.js — в конце: спрошены
             * в одно время — значит, браузер взялся читать страницу поздно. */
            const style = files.find((e) => e.name.includes("/static/style.css"));
            if (style) css = [style.startTime, style.responseEnd].map(Math.round).join(",");
        }
    } catch (e) { /* старый браузер */ }
    const standalone = navigator.standalone === true
        || (window.matchMedia && matchMedia("(display-mode: standalone)").matches);
    const skips = Object.entries(probe.skips).map(([k, n]) => k + n).join(",");
    /* Важное — вперёд: длиннее 300 знаков строку обрежут с конца. age — сколько
     * секунд ответу: большое число — это сохранённая копия из sw.js, а не сервер. */
    const detail = [
        probe.kind, end, net && "net=" + net, css && "css=" + css, js && "js=" + js,
        storageMb && "mb=" + storageMb, swNotes && "sw=" + swNotes, ...probe.marks, skips && "skip=" + skips,
        probe.age && "age=" + probe.age, probe.cv && "cv=" + probe.cv, "n=" + probe.calls,
        probe.mode && "m=" + probe.mode, probe.rows && "k=" + probe.rows,
        "v=" + (probe.view || activeView).replace(/^view/, ""),
        /* f= — i: айфон или айпад, a: открыт с экрана «Домой», w: страницей
         * правит service worker, h: страница уже в фоне. */
        "f=" + [
            /iP(hone|ad)/.test(navigator.userAgent) || navigator.maxTouchPoints > 1 ? "i" : "",
            standalone ? "a" : "", navigator.serviceWorker?.controller ? "w" : "", document.hidden ? "h" : "",
        ].join(""),
        "nav=" + nav, probe.h && "h=" + probe.h,
    ].filter(Boolean).join(" ");
    if (typeof playerEvent === "function") playerEvent("startup", detail);
}

/* Сколько места занято под скачанное: при холодном запуске браузер
 * открывает это хранилище, и подозрение на паузу — на него. */
let storageMb = "";
try {
    navigator.storage?.estimate?.().then((e) => { storageMb = String(Math.round((e.usage || 0) / 1e6)); })
        .catch(() => { /* не скажет — и ладно */ });
} catch (e) { /* старый браузер */ }

/* Как service worker ответил на первые запросы (sw.js, note): page:net40 —
 * страница по сети за 40 мс, home:copy2500 — главная копией после ожидания.
 * Спрашиваем, когда первый экран готов (и на всякий случай через 8 с: при
 * «timeout» готовности нет), ответ ложится в строку замера. */
let swNotes = "";
function askWorkerNotes() {
    try {
        const worker = navigator.serviceWorker?.controller;
        if (!worker || typeof MessageChannel === "undefined") return;
        const channel = new MessageChannel();
        channel.port1.onmessage = (e) => { swNotes = String(e.data || "").slice(0, 110); };
        worker.postMessage("sw-notes", [channel.port2]);
    } catch (e) { /* старый браузер */ }
}
setTimeout(askWorkerNotes, 8000);

startBootProbe("load");
document.addEventListener("visibilitychange", () => {
    if (document.hidden) sendBootProbe("hidden");
    else startBootProbe("resume");
});
window.addEventListener("pageshow", (e) => {
    if (e.persisted) startBootProbe("restore");
});

/* ---------------- Token ---------------- */

/* Ключ — в памяти тоже: Safari с запретом данных сайтов бросает исключение
 * на любом обращении к localStorage, и страница падала при запуске. */
let tokenInMemory = "";

function token() {
    try {
        return localStorage.getItem("token") || tokenInMemory;
    } catch (e) {
        return tokenInMemory;
    }
}

/* Ссылка из тега файла — чужая строка: загруженный файл приносит свои теги.
 * В href попадает только http(s), не javascript: и не data:. */
function isWebLink(text) {
    if (!text) return false;
    try {
        const url = new URL(text);
        return url.protocol === "https:" || url.protocol === "http:";
    } catch (e) {
        return false;
    }
}

function headers() {
    /* X-Device — для журнала действий: чьи это запросы (journal.js). */
    const h = { "Authorization": "Bearer " + token() };
    if (typeof journalDevice === "function") h["X-Device"] = journalDevice();
    return h;
}

/* Ключ уходит в заголовок, а там только Latin-1: с кириллицей fetch падал до
 * отправки, и шапка писала «нет связи» вместо «ключ не тот». */
function keyCanBeSent(value) {
    return !/[^\x20-\x7e]/.test(value);
}

function loginNote(text) {
    document.getElementById("loginNote").textContent = text;
}

function saveToken() {
    /* Невидимые пробелы приходят с ключом, вставленным из мессенджера или
     * заметок, и trim() их не снимает. */
    const value = document.getElementById("tokenInput").value.replace(/[\u200b-\u200d\ufeff]/g, "").trim();
    if (!value) return loginNote("Вставьте ключ — значение API_TOKEN.");
    if (/[а-яё]/i.test(value)) {
        return loginNote("В ключе только латиница, цифры и знаки — похоже, включена русская раскладка.");
    }
    if (!keyCanBeSent(value)) return loginNote("В ключе лишние символы — скопируйте его заново из adder/.env.");
    loginNote("");
    tokenInMemory = value;
    try { localStorage.setItem("token", value); } catch (e) { /* только до перезагрузки */ }
    document.getElementById("tokenInput").value = "";
    applyLoginState();
    /* С пометкой «сейчас»: после отказа в ключе опрос только что был, и
     * обычный refresh() ждал бы полминуты — страница стояла «Не собралось». */
    refresh(true);
    flushPendingPlays();  /* прослушивания, отвергнутые со старым токеном */
    flushPlaylistEdits();  /* правки подборок — тоже */
    loadUndoable();
    loadFavourites(true);  /* без токена Monday было не прочесть — сердце пряталось */
}

function logout() {
    tokenInMemory = "";
    try { localStorage.removeItem("token"); } catch (e) { /* нечего стирать */ }
    /* Очередь и вид подборок — названия и пути треков; без ключа им на
     * устройстве не место, как и спискам в api-v1. */
    forgetSavedQueue();
    try { localStorage.removeItem(PLAYLIST_VIEW_KEY); } catch (e) { /* нечего стирать */ }
    /* Списки, сохранённые на случай без сети (фонотека, подборки, тексты), —
     * тоже: без ключа их на устройстве быть не должно. Скачанные треки —
     * отдельное хранилище, они остаются. */
    if (window.caches) caches.delete("api-v1").catch(() => {});
    applyLoginState();
    switchView("viewAdd");
}

/* Сервер ключ не принял (сменили API_TOKEN, опечатка) — снова поле ключа и
 * почему. Раньше шапка писала «онлайн», списки молча получали 401, а
 * вернуться к полю можно было только через «Службу». Очередь и скачанное не
 * трогаем, как logout(): ключ поправят — всё на месте. */
function keyRejected() {
    tokenInMemory = "";
    try { localStorage.removeItem("token"); } catch (e) { /* нечего стирать */ }
    /* Большой плеер закрывает всё остальное (inert) — поле ключа под ним не нажать. */
    if (typeof sheetOpen === "function" && sheetOpen()) collapsePlayer();
    applyLoginState();
    loginNote("Ключ не подошёл — сверьте с API_TOKEN в adder/.env.");
}

/* The token prompt is a one-time step, so it only takes up the screen while
 * there is no token. With one stored, the panel starts on its actual work. */
function applyLoginState() {
    const signedIn = Boolean(token());
    document.getElementById("loginBox").hidden = signedIn;
    document.getElementById("views").hidden = !signedIn;
    document.querySelector(".tabbar").hidden = !signedIn;
    document.querySelector(".rail").hidden = !signedIn;
    // Nothing to search until there is a key; the wide header shows the field
    // unconditionally otherwise.
    document.querySelector(".topbar .search").hidden = !signedIn;
}

/* ---------------- Views ---------------- */

/* Заголовок экрана. Раньше на всех было «Фонотека». */
const VIEW_TITLES = {
    viewHome: "Главная",
    viewLibrary: "Фонотека",
    viewPlaylist: "Подборка",
    viewPlaylists: "Подборки",
    viewArtist: "Артист",
    viewAlbum: "Альбом",
    viewMood: "Настроение",
    viewSearch: "Поиск",
    viewAdd: "Добавить",
    viewService: "Настройки",
    viewStats: "Статистика",
    viewClean: "Без цензуры",
    viewLyrics: "Текст песни",
};
const VIEW_KEY = "lastView";
const PLAYLIST_KEY = "lastPlaylist";

/* ---------------- Сообщения ----------------
 *
 * Ошибка — словами для человека. Браузер говорит по-английски («Load failed»,
 * «Failed to fetch»), часть ответов сервера — тоже; такое не показываем.
 * Русский текст (наш или сервера) проходит как есть. */
const SERVER_WORDS = {
    "Invalid or missing API token": "Ключ доступа не подошёл",
    "Library is not readable right now": "Фонотека сейчас не читается — попробуй чуть позже",
    "Only library tracks can be edited": "Менять можно только треки фонотеки",
    "Queue full": "Очередь загрузок полна — подожди, пока часть скачается",
    "Track is not downloaded yet": "Трек ещё качается",
    "Playlist already exists": "Подборка с таким названием уже есть",
    "A playlist with that name already exists": "Подборка с таким названием уже есть",
    "Playlist name is empty": "Нужно название подборки",
    "Playlist name is too long": "Название подборки слишком длинное",
    "Playlist name contains illegal characters": "В названии подборки есть недопустимые знаки",
    "Playlist not found": "Такой подборки уже нет",
    "Cover must be a JPEG, PNG or WebP image (detected from the file itself)": "Обложка — только JPEG, PNG или WebP",
    "Stream link is invalid or has expired": "Ссылка на звук устарела — нажми «играть» ещё раз",
    "Track not found": "Этого трека в фонотеке нет",
    "Upload is too large": "Файл слишком большой",
    "Too long": "Слишком длинно",
    "Not enough tracks to compare": "Для сравнения мало треков",
    "Task not found": "Этой загрузки уже нет",
    "This track has no artwork": "У трека нет обложки",
};
/* То же, но с подробностью в конце фразы («…: адрес», «Maximum 50»). */
const BROKEN_FILE = "Файл битый, или это не музыка";
const SERVER_STARTS = [
    ["Queue full", "Очередь загрузок полна — подожди, пока часть скачается"],
    ["Invalid YouTube URL", "Это не ссылка на видео YouTube"],
    ["Too many links", "Слишком много ссылок сразу — раздели на части"],
    ["Too many files", "Слишком много файлов сразу — раздели на части"],
    ["Could not parse the file", BROKEN_FILE],
    ["Not an audio file", BROKEN_FILE],
    ["No valid audio stream", BROKEN_FILE],
    ["M4A validation failed", BROKEN_FILE],
    ["ffmpeg refused the file", BROKEN_FILE],
    ["File looks truncated", "Файл обрывается раньше конца — нужен целый"],
    ["File is empty", "Файл пустой"],
    ["empty file", "Файл пустой"],
    ["Uploaded file is no longer", "Файла уже нет на сервере — отправь его ещё раз"],
    ["unsupported format", "Такой формат не подходит"],
    ["file is larger than", "Файл слишком большой"],
    ["already in the library or queued", "Уже в фонотеке или в очереди"],
    ["Insufficient disk space", "На сервере кончилось место"],
    ["Unsupported video", "Прямой эфир или слишком длинное видео — такое не качается"],
];

function humanError(e) {
    const text = String((e && e.message) || (typeof e === "string" ? e : "") || "");
    if (/\bErrno 28\b|No space left/i.test(text)) return "На сервере кончилось место";
    if (/confirm your age|age.restricted/i.test(text)) return "YouTube просит подтвердить возраст — это видео так не скачать";
    if (/not a bot/i.test(text)) return "YouTube принял нас за робота — попробуй позже";
    if (/^ERROR:/.test(text) && /members.only|sign in to/i.test(text)) return "YouTube просит вход — это видео так не скачать";
    const passing = /HTTP Error (429|5\d\d)|try again later|rate.?limit|requested format/i.test(text);
    if (/^ERROR:/.test(text) && !passing && /private|unavailable|not available|does not exist|removed/i.test(text)) return "На YouTube это закрыто или удалено";
    // Сырое от yt-dlp; русским в нём бывает только системное «Имя неизвестно».
    if (/^ERROR:|unable to (download|connect)/i.test(text)) return "YouTube не ответил — попробуй позже";
    // «Deezer не ответил: <urlopen error [Errno 111]…>» — без технического хвоста.
    if (/\bErrno\b/.test(text)) return text.match(/^[^:<[]*[а-яё][^:<[]*(?=:)/i)?.[0] || "Сервис не ответил — попробуй позже";
    if (/[а-яё]/i.test(text)) return text;
    if (SERVER_WORDS[text]) return SERVER_WORDS[text];
    const start = SERVER_STARTS.find(([words]) => text.startsWith(words));
    if (start) return start[1];
    const name = (e && e.name) || "";
    if (name === "NotSupportedError") return "Файл не открылся";
    if (name === "QuotaExceededError") return "На устройстве кончилось место";
    if (navigator.onLine === false) return "Нет сети";
    if (name === "TypeError" || name === "AbortError" || name === "TimeoutError" || name === "NetworkError"
        || /load failed|failed to fetch|network|abort/i.test(text)) return "Нет связи с сервером";
    return "Не получилось — попробуй ещё раз";
}

/* Одна плашка на все сообщения — над плеером, поверх любой страницы. Не в
 * верхнем слое браузера (popover): открытое меню строки должно быть выше её.
 *
 * owner — чьё сообщение: стереть своё («») не должно стирать чужое.
 * «Собираю…» (кончается на «…») появляется, только если ждать приходится, и
 * висит до ответа; остальное уходит само. Время идёт, пока страницу видно:
 * «пропущен — нет сети» с погашенным экраном иначе прошло бы незамеченным. */
const TOAST_MS = 7000;
const CAN_HOVER = window.matchMedia("(hover: hover)");  // у пальца :hover залипает
const TOAST_ACTION_MS = 12000;
const TOAST_WAIT_MS = 400;
let toastOwner = "";
let toastLeft = 0;
let toastShowTimer = null;
/* Итог замены ждёт, пока его закроют (18.11 он мелькнул и пропал): другое
 * сообщение его только заслоняет. */
let toastPinned = null;

function showToast(text, { owner = "player", action = null, stay = 0 } = {}) {
    const box = document.getElementById("toast");
    const note = document.getElementById("playerNote");
    if (!text) {
        if (toastPinned && toastPinned.owner === owner) toastPinned = null;
        if (toastOwner === owner) hideToast();
        return;
    }
    clearTimeout(toastShowTimer);
    if (stay === Infinity) toastPinned = { text, owner };
    const words = /[а-яё]/i.test(text) ? text : humanError(text);
    const parts = [document.createTextNode(words)];
    if (action) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "toast-action";
        button.textContent = action.label;
        button.onclick = () => {
            button.disabled = true;
            hideToast();
            action.run();
        };
        parts.push(document.createTextNode(" "), button);
    }
    note.replaceChildren(...parts);
    toastOwner = owner;
    const waiting = words.endsWith("…");
    toastLeft = waiting ? Infinity : stay || (action ? TOAST_ACTION_MS : TOAST_MS);
    if (!waiting || box.classList.contains("is-on")) box.classList.add("is-on");
    else toastShowTimer = setTimeout(() => box.classList.add("is-on"), TOAST_WAIT_MS);
}

/* Крестик — прочитано: закреплённое тоже уходит. */
function closeToast() {
    if (toastPinned && toastOwner === toastPinned.owner) toastPinned = null;
    hideToast();
}

function hideToast() {
    clearTimeout(toastShowTimer);
    const box = document.getElementById("toast");
    const hadFocus = box.contains(document.activeElement);
    box.classList.remove("is-on");
    document.getElementById("playerNote").textContent = "";
    toastOwner = "";
    if (hadFocus && toastReturn && toastReturn.isConnected) toastReturn.focus({ preventScroll: true });
    if (toastPinned) showToast(toastPinned.text, { owner: toastPinned.owner, stay: Infinity });
}

/* Закрыли с клавиатуры — фокус туда, откуда пришёл. */
let toastReturn = null;
document.addEventListener("focusin", (event) => {
    const box = document.getElementById("toast");
    if (box && box.contains(event.target) && !box.contains(event.relatedTarget)) toastReturn = event.relatedTarget;
});

document.addEventListener("keydown", (event) => {
    const box = document.getElementById("toast");
    if (event.key !== "Escape" || !box || !box.contains(event.target)) return;
    event.stopPropagation();  // закрывается плашка, а не плеер под ней
    closeToast();
}, true);

setInterval(() => {
    const box = document.getElementById("toast");
    if (!box || !box.classList.contains("is-on") || document.hidden) return;
    if (box.contains(document.activeElement) || (CAN_HOVER.matches && box.matches(":hover"))) return;  // читают или тянутся к кнопке
    toastLeft -= 500;
    if (toastLeft <= 0) hideToast();
}, 500);

function setViewTitle(text) {
    const title = document.getElementById("viewTitle");
    if (title) title.textContent = text;
}

/* Куда вести «Назад» из подборки, если истории нет (открыли по ссылке,
 * перезагрузили): туда, где был до неё. */
let lastBrowseView = (() => {
    try { return localStorage.getItem("lastBrowseView") || "viewHome"; } catch (e) { return "viewHome"; }
})();

function leavePlaylist() {
    if (typeof goBack === "function") goBack(lastBrowseView);
    else switchView(lastBrowseView);
}

function switchView(id) {
    navigation += 1;
    if (typeof rememberScroll === "function") rememberScroll();
    /* Меню «⋯» лежит поверх страницы (в body) и иначе пережило бы уход с неё. */
    if (typeof closeTrackMenu === "function") closeTrackMenu();
    if (id === "viewLibrary") probeMark("tolib");
    activeView = id;
    updateSearchPlaceholder(id);
    keepSearchFor(id);
    /* В подборке — её имя: и при входе, и при возврате из текста песни. */
    setViewTitle(id === "viewPlaylist" && player.playlist ? player.playlist.name
        : (VIEW_TITLES[id] || "Фонотека"));
    /* Перезагрузка страницы возвращает туда же, а не на главную. */
    try { localStorage.setItem(VIEW_KEY, id); } catch (e) { /* приватное окно */ }
    /* The rail layout keys off this: on a phone the search band belongs to the
     * library and appears with it, on a desktop it is always the top band. */
    document.querySelector(".app").dataset.view = id;
    for (const section of document.querySelectorAll(".view")) {
        section.hidden = section.id !== id;
    }
    if (id === "viewService") loadServiceLists();
    /* Поиск по всей фонотеке — при входе в раздел, а не на каждом опросе. */
    if (id === "viewAdd") libraryDuplicates();
    /* Вкладки и пункты левой панели подсвечивает views.js (syncNav): у
     * пункта «Артисты» это и фонотека в режиме артистов, и страница артиста. */
    if (typeof syncNav === "function") syncNav();
    /* Куда вернёт «Назад» из подборки: туда, откуда в неё пришли. */
    /* Страницы артиста, альбома, настроения — шаги вглубь, а не «где был». */
    if (!["viewPlaylist", "viewLyrics", "viewArtist", "viewAlbum", "viewMood"].includes(id)) {
        lastBrowseView = id;
        try { localStorage.setItem("lastBrowseView", id); } catch (e) { /* приватное окно */ }
    }
    /* Кнопка текста в плеере горит, пока открыт текст, — как бы из него ни
     * ушли: вкладкой, из рельсы или той же кнопкой. */
    const lyricsButton = document.getElementById("playerLyricsButton");
    if (lyricsButton) {
        lyricsButton.classList.toggle("is-on", id === "viewLyrics");
        lyricsButton.setAttribute("aria-pressed", String(id === "viewLyrics"));
    }
    if (typeof onViewShown === "function") onViewShown(id);
    refresh(true, true);
}

/* Где ищет поле: фонотека, список подборок или одна подборка. Поле одно на
 * все разделы, и слово, набранное в фонотеке, молча фильтровало следующую
 * открытую подборку — до нуля строк, будто она пустая. Поэтому при переходе
 * в другое место поиска поле очищается; в разделах без поиска (главная,
 * текст, сервис) оно просто ждёт, и возврат туда же набранное сохраняет. */
let searchScope = null;

function scopeOf(view) {
    if (view === "viewLibrary") return view;
    if (view === "viewPlaylist") return "playlist:" + (player.playlist ? player.playlist.name : "");
    return null;
}

function keepSearchFor(view) {
    const scope = scopeOf(view);
    if (!scope || scope === searchScope) return;
    searchScope = scope;
    const field = document.getElementById("librarySearch");
    if (field && field.value) {
        field.value = "";
        libraryLimit = LIBRARY_PAGE;
    }
    const hits = document.getElementById("libraryLyricHits");
    if (hits) hits.replaceChildren();
    /* Число найденного — от прежнего места поиска, в новом оно врало бы. */
    const found = document.getElementById("libraryCount");
    if (found) found.textContent = "";
}

/* Поле одно, а ищет оно в разном — пусть само говорит, где именно. */
function updateSearchPlaceholder(view) {
    const field = document.getElementById("librarySearch");
    if (!field) return;
    field.placeholder = view === "viewPlaylist" ? "Поиск в этой подборке"
        : "Артист, трек или альбом";
}

let lastSlowRefresh = 0;
/* Есть ли загрузки в работе — по последнему ответу /health. */
let downloadsActive = false;

/* `now` — не ждать очереди: сменили экран или вернулись во вкладку. */
/* Состояние службы и подборки от вкладки не зависят: при переходе между
 * вкладками спрашивать их заново незачем, если спрашивали только что. */
const SWITCH_FRESH_MS = 5000;
let lastCommonRefresh = 0;

function refresh(now = false, switching = false) {
    if (!token()) return;
    if (document.hidden && !now) return;
    if (activeView === "viewAdd") {
        tasks();
        artistImportStatus();
        /* Загрузки идут — их число в рельсе и состояние сервиса видны сразу. */
        if (downloadsActive) health();
    }
    if (!now && Date.now() - lastSlowRefresh < POLL_SLOW_MS) return;
    lastSlowRefresh = Date.now();
    if (!switching || Date.now() - lastCommonRefresh >= SWITCH_FRESH_MS) {
        lastCommonRefresh = Date.now();
        refreshCommon();
    }
    if (activeView === "viewLibrary") library();
    if (activeView === "viewHome") home();
}

function refreshCommon() {
    health();
    /* The playlists are in the rail now, which is on screen whatever section
     * you are in -- so they cannot be fetched only while their own tab is
     * open. On a phone the rail is not rendered and this is one small request
     * that costs a list nobody sees; it is the same request the tab made. */
    playlists();
}

document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refresh(true);
});

/* ---------------- Adding ---------------- */

function clearInput() {
    document.getElementById("links").value = "";
    document.getElementById("addResult").textContent = "";
}

/* A playlist link is not a track link: it names many, and Spotify names them
 * without giving anything downloadable at all. Both go to their own endpoint. */
function isPlaylistLink(link) {
    return /open\.spotify\.com\/playlist\//.test(link) || /[?&]list=/.test(link)
        || /deezer\.com\/(?:[a-z]{2}(?:-[a-z]{2})?\/)?album\/\d+/.test(link);
}

let addingLinks = false;  // второе нажатие, пока идёт первое, ответило бы «Уже качается»

async function addTracks() {
    if (addingLinks) return;
    const field = document.getElementById("links");
    const links = field.value.split("\n").map(x => x.trim()).filter(Boolean);
    const result = document.getElementById("addResult");

    if (!links.length) {
        result.textContent = "Вставь хотя бы одну ссылку.";
        return;
    }

    const playlists = links.filter(isPlaylistLink);
    if (playlists.length) {
        await importPlaylists(playlists, result);
        const rest = links.filter(l => !isPlaylistLink(l));
        if (!rest.length) { field.value = ""; tasks(); return; }
        field.value = rest.join("\n");
        return;
    }

    result.textContent = "Отправляю…";
    addingLinks = true;
    try {
        const r = await fetch("/api/add", {
            method: "POST",
            headers: { ...headers(), "Content-Type": "application/json" },
            body: JSON.stringify({ links }),
        });
        const data = await r.json().catch(() => ({}));

        if (!r.ok) {
            result.textContent = humanError(data.detail || ("Ошибка " + r.status));
            return;
        }

        result.textContent = addedText(data);
        field.value = "";
        tasks();
        health();  // новая загрузка — в рельсе сразу, не через полминуты
    } catch (e) {
        result.textContent = humanError(e);
    } finally {
        addingLinks = false;
    }
}

/* Что стало со ссылками — и с теми, что не поставлены: почему. */
function addedText(data) {
    const added = (data.added || []).length;
    const skipped = data.skipped || [];
    const have = skipped.filter((s) => s.why === "have");
    const active = skipped.length - have.length;
    const names = have.filter((s) => s.track).slice(0, 3).map((s) => `«${s.track.title}»`);
    const more = have.length - names.length;
    const parts = [];
    if (added) parts.push(`В очереди: ${added}`);
    if (have.length) {
        parts.push("Уже в фонотеке: " + (names.length ? names.join(", ") + (more ? ` и ещё ${more}` : "") : have.length));
    }
    if (active) parts.push(active === 1 ? "Уже качается" : `Уже качаются: ${active}`);
    return (parts.join(". ") || "Ничего не добавлено") + ".";
}

/* ---------------- Queue ---------------- */

const STATUS_LABEL = {
    queued: "в очереди",
    downloading: "качаю",
    tagging: "теги",
    done: "готово",
    error: "ошибка",
    gone: "удалён",
    replaced: "заменён",
};

/* Что действительно ждёт работы. Готовое сюда не входит: /api/tasks отдаёт и
 * его (последние пятьдесят), и раньше всё это попадало в «Очередь» — трек
 * «висел в очереди», хотя уже лежал в фонотеке.
 *
 * Ошибка остаётся здесь намеренно: это незаконченная работа, о ней надо знать. */
const QUEUE_STATUSES = new Set(["queued", "downloading", "tagging", "error"]);

/* Сколько последних готовых показывать. Достаточно, чтобы убедиться «трек
 * доехал», и мало, чтобы список не превращался в журнал. */
const RECENT_DONE_LIMIT = 5;

/* Название задачи. Пока YouTube не ответил, названия нет — голая ссылка
 * на всю строку выглядела поломкой (тест на айфоне 24.10). Сбой без
 * названия — ссылкой: иначе не понять, что именно не скачалось. */
function taskTitle(t) {
    if (t.title) return t.title;
    /* Служебная часть ссылки замены («#replace:…» — глава, «моя ссылка») — не для глаз. */
    if (t.status === "error" || !QUEUE_STATUSES.has(t.status)) return (t.url || "").split("#replace:")[0] || "—";
    return "Узнаю название…";
}

async function tasks() {
    const box = document.getElementById("tasks");
    const empty = document.getElementById("tasksEmpty");
    const count = document.getElementById("queueCount");
    const recentBox = document.getElementById("recentTasks");
    const recentHead = document.getElementById("recentHead");

    try {
        const r = await fetch("/api/tasks", { headers: headers() });
        if (!r.ok) return;
        const data = await r.json();

        const queue = data.filter(t => QUEUE_STATUSES.has(t.status));
        const recent = data.filter(t => t.status === "done").slice(0, RECENT_DONE_LIMIT);

        count.textContent = queue.length ? `${queue.length}` : "";
        const retry = document.getElementById("retryFailed");
        if (retry) retry.hidden = !queue.some(t => t.retry);

        /* Список пар перечитывается, только когда меняется число
         * предупреждений, а не на каждом опросе. */
        const warned = data.filter(t => t.warning).map(t => t.id).join(",");
        if (warned !== lastWarned) {
            lastWarned = warned;
            duplicates();
        }
        /* Песня добавилась — поиск и «Слушать» её видят, а не через минуту. */
        const done = recent.map(t => t.id).join(",");
        if (done !== lastDone) {
            if (lastDone !== null) labChanged();
            lastDone = done;
        }
        empty.hidden = queue.length > 0;
        paintSearchTasks(data);
        box.replaceChildren();

        for (const t of queue) {
            box.appendChild(trackRow({
                title: taskTitle(t),
                artist: t.artist || "",
                status: t.status,
                error: t.error,
                warning: t.warning,
            }));
        }

        if (recentBox && recentHead) {
            recentHead.hidden = recent.length === 0;
            recentBox.replaceChildren();
            for (const t of recent) {
                recentBox.appendChild(trackRow({
                    title: taskTitle(t),
                    artist: t.artist || "",
                    status: t.replaced ? "replaced" : t.gone ? "gone" : t.status,
                    error: t.error,
                    warning: t.warning,
                }));
            }
        }
    } catch (e) {
        // Polling loop - a transient network hiccup shouldn't throw to console.
    }
}

/* ---------------- Похожие треки ---------------- */

let lastWarned = null;
let lastDone = null;  // последние готовые задачи — по ним видно, что фонотека выросла

function formatBytes(size) {
    return size >= 1048576 ? (size / 1048576).toFixed(1) + " МБ" : Math.round(size / 1024) + " КБ";
}

function formatSeconds(total) {
    if (typeof total !== "number") return "—";
    const s = Math.round(total);
    return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0");
}

/* Одна сторона пары: всё, по чему выбирают, — длина, качество, откуда. */
function duplicateSide(label, t) {
    const side = document.createElement("div");
    side.className = "dup-side";
    const head = document.createElement("div");
    head.className = "track-artist";
    head.textContent = label;
    const title = document.createElement("div");
    title.className = "track-title";
    title.textContent = t.title;
    const artist = document.createElement("div");
    artist.className = "track-artist";
    artist.textContent = t.artist;
    const facts = document.createElement("div");
    facts.className = "track-album";
    facts.textContent = [
        t.album,
        formatSeconds(t.duration),
        t.bitrate ? t.bitrate + " кбит/с" : null,
        t.codec,
        formatBytes(t.size),
    ].filter(Boolean).join(" · ");
    const path = document.createElement("div");
    path.className = "track-album";
    path.textContent = t.path;
    side.append(head, title, artist, facts, path);
    if (isWebLink(t.source)) {
        const link = document.createElement("a");
        link.href = t.source;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.className = "track-album";
        link.textContent = "Источник";
        side.appendChild(link);
    }
    return side;
}

async function resolveDuplicate(task, keep, box) {
    for (const b of box.querySelectorAll("button")) b.disabled = true;
    try {
        const r = await fetch("/api/duplicates/resolve", {
            method: "POST",
            headers: { ...headers(), "Content-Type": "application/json" },
            body: JSON.stringify({ task, keep }),
        });
        if (!r.ok) throw new Error();
        box.remove();
        lastWarned = null;
        labChanged();
        await tasks();
    } catch (e) {
        for (const b of box.querySelectorAll("button")) b.disabled = false;
    }
}

async function duplicates() {
    const box = document.getElementById("duplicates");
    const head = document.getElementById("duplicatesHead");
    const count = document.getElementById("duplicatesCount");
    if (!box || !head) return;
    try {
        const r = await fetch("/api/duplicates", { headers: headers() });
        if (!r.ok) return;
        const found = await r.json();
        head.hidden = found.length === 0;
        count.textContent = found.length ? String(found.length) : "";
        box.replaceChildren();
        for (const pair of found) {
            const card = document.createElement("div");
            card.className = "confirm duplicate";
            const sides = document.createElement("div");
            sides.className = "dup-sides";
            sides.append(duplicateSide("Новый", pair.new), duplicateSide("Был в фонотеке", pair.existing));
            const row = document.createElement("div");
            row.className = "row";
            const choices = [
                ["Оставить новый", "new", "ghost grow"],
                ["Оставить прежний", "existing", "ghost grow"],
                ["Оставить оба", "both", "ghost grow"],
            ];
            for (const [label, keep, cls] of choices) {
                const b = document.createElement("button");
                b.className = cls;
                b.textContent = label;
                b.onclick = () => resolveDuplicate(pair.task, keep, card);
                row.appendChild(b);
            }
            const note = document.createElement("p");
            note.textContent = "Лишний уедет в корзину; в подборках его место займёт оставленный.";
            card.append(sides, note, row);
            box.appendChild(card);
        }
    } catch (e) {
        // Как и tasks(): следующий опрос повторит.
    }
}

/* Одинаковые песни во всей фонотеке: группа из двух и больше, у каждого
 * экземпляра — «оставить этот»; «оставить все» больше её не покажет. */
/* Один запрос за раз: «Посмотреть» на главной и сам раздел просят список
 * одновременно. epoch растёт с каждым решением — ответ, начатый до него,
 * не рисует обратно только что решённую группу. */
let libraryDuplicatesLoad = null;
let libraryDuplicatesEpoch = 0;

function libraryDuplicates() {
    if (!libraryDuplicatesLoad) {
        libraryDuplicatesLoad = loadLibraryDuplicates().finally(() => { libraryDuplicatesLoad = null; });
    }
    return libraryDuplicatesLoad;
}

async function loadLibraryDuplicates() {
    const box = document.getElementById("libraryDuplicates");
    const head = document.getElementById("libraryDuplicatesHead");
    const count = document.getElementById("libraryDuplicatesCount");
    if (!box || !head) return;
    const epoch = libraryDuplicatesEpoch;
    try {
        const r = await fetch("/api/duplicates/library", { headers: headers() });
        if (!r.ok) return;
        const found = await r.json();
        if (epoch !== libraryDuplicatesEpoch) return;
        head.hidden = found.length === 0;
        count.textContent = found.length ? String(found.length) : "";
        box.replaceChildren();
        for (const group of found) box.appendChild(libraryDuplicateCard(group.tracks));
    } catch (e) {
        // Откроют раздел ещё раз — спросим снова.
    }
}

function libraryDuplicateCard(tracks) {
    const card = document.createElement("div");
    card.className = "confirm duplicate";
    const sides = document.createElement("div");
    sides.className = "dup-sides";
    const paths = tracks.map((t) => t.path);
    tracks.forEach((t, i) => {
        const side = duplicateSide(`Экземпляр ${i + 1}`, t);
        const play = document.createElement("button");
        play.className = "ghost";
        play.textContent = "Послушать";
        play.onclick = () => playQueue([t], 0, "manual");
        const keep = document.createElement("button");
        keep.className = "ghost";
        keep.textContent = "Оставить этот";
        keep.onclick = () => resolveLibraryDuplicate(paths, t.path, card);
        const row = document.createElement("div");
        row.className = "row";
        row.append(play, keep);
        side.appendChild(row);
        sides.appendChild(side);
    });
    const all = document.createElement("button");
    all.className = "ghost grow";
    all.textContent = tracks.length > 2 ? "Оставить все" : "Оставить оба";
    all.onclick = () => resolveLibraryDuplicate(paths, null, card);
    const row = document.createElement("div");
    row.className = "row";
    row.appendChild(all);
    const note = document.createElement("p");
    note.textContent = "Лишние уедут в корзину; в подборках их место займёт оставленный.";
    card.append(sides, note, row);
    return card;
}

async function resolveLibraryDuplicate(paths, keep, card) {
    for (const b of card.querySelectorAll("button")) b.disabled = true;
    libraryDuplicatesEpoch++;
    try {
        const r = await fetch("/api/duplicates/library/resolve", {
            method: "POST",
            headers: { ...headers(), "Content-Type": "application/json" },
            body: JSON.stringify({ paths, keep }),
        });
        if (r.status === 404) {
            /* Группа уже не та (файл переименовали, пришёл третий экземпляр) —
             * показать, какая она теперь. Запрос, начатый до решения, epoch
             * отбросит: дождаться его и спросить заново. */
            if (libraryDuplicatesLoad) await libraryDuplicatesLoad.catch(() => {});
            await libraryDuplicates();
            if (card.isConnected) throw new Error("список изменился — открой раздел ещё раз");
            return;
        }
        if (!r.ok) {
            const data = await r.json().catch(() => ({}));
            throw new Error(data.detail || "ошибка " + r.status);
        }
        card.remove();
        const left = document.querySelectorAll("#libraryDuplicates .duplicate").length;
        document.getElementById("libraryDuplicatesHead").hidden = left === 0;
        document.getElementById("libraryDuplicatesCount").textContent = left ? String(left) : "";
        labChanged();
    } catch (e) {
        for (const b of card.querySelectorAll("button")) b.disabled = false;
        const note = card.querySelector("p");
        if (note) note.textContent = "Не вышло: " + humanError(e);
    }
}

async function retryFailed() {
    const button = document.getElementById("retryFailed");
    button.disabled = true;
    try {
        const r = await fetch("/api/tasks/retry-failed", { method: "POST", headers: headers() });
        if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || "Ошибка " + r.status);
        await tasks();
    } catch (e) {
        showToast(humanError(e));
    } finally {
        button.disabled = false;
    }
}

function trackRow({ title, artist, status, error, warning }) {
    const card = document.createElement("div");
    card.className = "track";

    /* У задачи обложки нет и быть не может: файла ещё нет на диске. Пустой
     * серый квадрат в каждой из пятидесяти строк выглядел как ненагрузившаяся
     * картинка, поэтому его тут просто нет. */
    const info = document.createElement("div");
    info.className = "track-info";

    const titleEl = document.createElement("div");
    titleEl.className = "track-title";
    titleEl.textContent = title;
    info.appendChild(titleEl);

    if (artist) {
        const artistEl = document.createElement("div");
        artistEl.className = "track-artist";
        artistEl.textContent = artist;
        info.appendChild(artistEl);
    }

    if (status === "error" && error) {
        const errEl = document.createElement("div");
        errEl.className = "track-album track-why";
        errEl.textContent = humanError(error);
        errEl.title = error;  // слова самого yt-dlp — для разбора
        info.appendChild(errEl);
    }

    /* Трек сохранён, но похож на уже имеющийся: оставить оба или удалить
     * лишний — решает человек, поэтому это предупреждение, а не ошибка. */
    if (warning) {
        const warnEl = document.createElement("div");
        warnEl.className = "track-album track-warning";
        warnEl.textContent = "⚠ " + warning;
        info.appendChild(warnEl);
    }

    const badge = document.createElement("div");
    badge.className = "track-status";
    if (status) badge.classList.add(status);
    badge.textContent = STATUS_LABEL[status] || status || "";

    card.append(info, badge);
    return card;
}

/* ---------------- Service ---------------- */

/* Слова /health — по-человечески; незнакомое показываем как есть. */
const SERVICE_WORDS = { ok: "в порядке", missing: "не найден", "token rejected": "ключ не подошёл" };

function serviceWord(value) {
    return value === undefined || value === null ? "—" : (SERVICE_WORDS[value] || String(value));
}

async function health() {
    const box = document.getElementById("health");
    const pill = document.getElementById("statusPill");
    const text = document.getElementById("statusText");
    const stats = document.getElementById("libraryStats");

    const sent = token();
    if (sent && !keyCanBeSent(sent)) return keyRejected();
    try {
        /* Подробности сервер отдаёт только с ключом; без него — одно состояние. */
        const r = await fetch("/health", { headers: headers() });
        const data = await r.json();
        const ok = data.status === "healthy";

        pill.className = "pill " + (ok ? "pill-ok" : "pill-error");
        text.textContent = ok ? "онлайн" : "проблема";
        setServerDown(false);
        /* Короткий ответ — ровно {status} — значит, ключ не принят. Сверяем
         * именно форму, а не одно поле: переименуют поле в полном ответе —
         * верный ключ не сотрётся. Ключ, введённый, пока шёл запрос, этот
         * ответ не судит. */
        const short = typeof data.status === "string" && Object.keys(data).length === 1;
        if (sent && sent === token() && short) {
            return keyRejected();
        }

        if (typeof data.tracks === "number") {
            const albums = typeof data.albums === "number" ? ` · ${plural(data.albums, "альбом", "альбома", "альбомов")}` : "";
            stats.textContent = plural(data.tracks, "трек", "трека", "треков") + albums;
        }

        /* The living numbers, which move while you watch: what is downloading
         * and what is waiting to reach the phone. Kept apart from the counts
         * above, which change about once a day. */
        renderRailQueue(data.active_tasks);
        downloadsActive = (data.active_tasks || []).length > 0 || (data.queue_size || 0) > 0;

        box.replaceChildren();
        const brief = document.getElementById("serviceBrief");
        brief.textContent = ok ? "работает" : "проблема";
        brief.classList.toggle("is-bad", !ok);
        const rows = [
            ["Сервис", ok ? "работает" : data.status, !ok],
            ["База", serviceWord(data.database), data.database !== undefined && data.database !== "ok"],
            ["Папка с музыкой", serviceWord(data.library), data.library !== undefined && data.library !== "ok"],
            ["Обработка звука (ffmpeg)", serviceWord(data.ffmpeg), data.ffmpeg === "missing"],
            ["Скачивание (Deno)", serviceWord(data.js_runtime), data.js_runtime === "missing"],
            ["ListenBrainz", data.listenbrainz === "off" ? "выключен" : serviceWord(data.listenbrainz),
                data.listenbrainz === "token rejected"],
            ["В очереди", String(data.queue_size ?? "—"), false],
            ["Качает одновременно", String(data.workers ?? "—"), false],
            ["Путь", data.library_path || "—", false],
        ];
        for (const [label, value, bad] of rows) {
            box.appendChild(fact(label, value, bad));
        }
        libraryHealth();
    } catch (e) {
        pill.className = "pill pill-error";
        text.textContent = "нет связи";
        const brief = document.getElementById("serviceBrief");
        brief.textContent = "нет связи";
        brief.classList.add("is-bad");
        setServerDown(true);
    }
}

/* ---------------- Состояние фонотеки ---------------- */

const LIBRARY_PROBLEMS = [
    ["no_cover", "Без обложки", "covers", "Найти обложки"],
    ["no_loudness", "Без выравнивания громкости", "loudness", "Измерить громкость"],
    ["fallback_single", "Альбом не найден (записан как сингл)", null, null],
    ["no_album", "Без альбома", null, null],
    ["unreadable", "Файл не читается", null, null],
];

let libraryHealthRunning = false;

/* Настройки: списки грузятся порознь, и без связи каждый молча оставался
 * пустым (ревью 20.12, п. 17). Сбой любого — одна строка с «Повторить». */
const serviceFailed = new Set();

function loadServiceLists() {
    libraryHealth(); blindScore(); loadShelfPlaylists(); loadServiceDuplicates(); loadClean(); loadSoundChecks();
}

/* Строка видна, пока хоть один список не загрузился в последний раз: опрос
 * «Фонотеки» или «Повторить» её снимают сами (рецензия 20.12). */
function serviceLoadFailed(name) {
    serviceFailed.add(name);
    serviceKnown.delete(name);
    drawServiceOffline();
}

function serviceLoaded(name) {
    serviceKnown.add(name);
    serviceFailed.delete(name);
    drawServiceOffline();
}

/* «Всё разобрано» — только когда все списки, где бывают решения, пришли: пока
 * грузятся или не загрузились, это была бы неправда (рецензия 21.12). */
const serviceKnown = new Set();
const SERVICE_DECISIONS = ["loadClean", "loadServiceDuplicates", "loadSoundChecks"];

function drawServiceOffline() {
    const note = document.getElementById("serviceOffline");
    if (note) note.hidden = serviceFailed.size === 0;
    document.getElementById("serviceWaiting").classList.toggle("is-known", SERVICE_DECISIONS.every((n) => serviceKnown.has(n)));
}

async function libraryHealth() {
    const box = document.getElementById("libraryHealth");
    const jobNote = document.getElementById("libraryHealthJob");
    const view = document.getElementById("viewService");
    if (!box || !view || view.hidden) return;
    try {
        const r = await fetch("/api/library/health", { headers: headers() });
        if (!r.ok) { serviceLoadFailed("libraryHealth"); return; }
        serviceLoaded("libraryHealth");
        const data = await r.json();
        const job = data.job || {};
        libraryHealthRunning = Boolean(job.running);
        box.replaceChildren(fact("Треков", String(data.tracks), false));

        for (const [key, label, fix, fixLabel] of LIBRARY_PROBLEMS) {
            const problem = data.problems[key];
            if (!problem) continue;
            const row = fact(label, String(problem.count), problem.count > 0);
            if (problem.count > 0) {
                /* Примеры — под строкой, свёрнутыми: полный список не нужен,
                 * а понять, о каких файлах речь, нужно. */
                const details = document.createElement("details");
                details.className = "health-examples";
                const summary = document.createElement("summary");
                summary.textContent = "примеры";
                details.appendChild(summary);
                for (const path of problem.examples) {
                    const line = document.createElement("div");
                    line.className = "track-album";
                    line.textContent = path;
                    details.appendChild(line);
                }
                row.appendChild(details);
                if (fix) {
                    const button = document.createElement("button");
                    button.className = "ghost small";
                    button.textContent = fixLabel;
                    button.disabled = libraryHealthRunning;
                    button.onclick = () => startLibraryFix(fix);
                    row.appendChild(button);
                }
            }
            box.appendChild(row);
        }

        if (job.running) {
            jobNote.textContent = (job.what === "covers" ? "Ищу обложки" : "Измеряю громкость") + "… Это может занять долго.";
        } else if (job.result) {
            const res = job.result;
            jobNote.textContent = res.error ? "Не удалось: " + res.error
                : job.what === "covers" ? `Обложек добавлено: ${res.added}, не найдено: ${res.not_found}`
                : `Измерено: ${res.measured}, не удалось: ${res.failed}`;
        } else {
            jobNote.textContent = "";
        }
    } catch (e) {
        serviceLoadFailed("libraryHealth");  // следующий опрос повторит
    }
}

async function startLibraryFix(what) {
    let r;
    try {
        r = await fetch("/api/library/health/fix", {
            method: "POST",
            headers: { ...headers(), "Content-Type": "application/json" },
            body: JSON.stringify({ what }),
        });
    } catch (e) {
        // Без сети кнопка молчала: ошибка уходила в никуда.
        document.getElementById("libraryHealthJob").textContent = "Сервер недоступен";
        return;
    }
    if (!r.ok) {
        const err = await r.json().catch(() => ({}));
        document.getElementById("libraryHealthJob").textContent = err.detail || "Не удалось запустить";
        return;
    }
    await libraryHealth();
}

/* ---------------- Слепое сравнение перемешиваний ---------------- */

/* Начатое сравнение переживает перезагрузку страницы: обе очереди слушают
 * долго, и потерять их на середине обидно. Какая умная — здесь не знают. */
const BLIND_KEY = "blindTrial";

function blindTrial() {
    try { return JSON.parse(localStorage.getItem(BLIND_KEY) || "null"); } catch (e) { return null; }
}

function keepBlindTrial(trial) {
    try {
        if (trial) localStorage.setItem(BLIND_KEY, JSON.stringify(trial));
        else localStorage.removeItem(BLIND_KEY);
    } catch (e) { /* приватное окно: сравнение живёт до перезагрузки */ }
    blindView(trial);
}

let blindInMemory = null;
/* Пока идёт запрос, кнопки карточки не нажимаются: второй щелчок по
 * «Лучше A» получал 409 и затирал «Записано» словами «уже закрыто». */
let blindBusy = false;
/* «Начать заново» выбрасывает недослушанное сравнение — только со второго
 * нажатия, пока не истекло это время. */
let blindRestartUntil = 0;
const BLIND_RESTART_MS = 5000;

function blindView(trial) {
    blindInMemory = trial;
    document.getElementById("blindTrialRow").hidden = !trial;
    document.getElementById("blindStart").textContent = trial ? "Начать заново" : "Начать сравнение";
    for (const button of document.querySelectorAll("#blindCard button")) button.disabled = blindBusy;
}

function blindDetail(data, status) {
    /* У 422 detail — список ошибок, а не строка. */
    return typeof data.detail === "string" ? humanError(data.detail) : ("Ошибка " + status);
}

async function blindRequest(work) {
    if (blindBusy) return;
    blindBusy = true;
    blindView(blindTrial() || blindInMemory);
    try {
        await work();
    } finally {
        blindBusy = false;
        blindView(blindTrial() || blindInMemory);
    }
}

async function blindScore() {
    blindView(blindTrial() || blindInMemory);
    const box = document.getElementById("blindScore");
    try {
        const r = await fetch("/api/shuffle/blind/results", { headers: headers() });
        if (!r.ok) { serviceLoadFailed("blindScore"); return; }
        serviceLoaded("blindScore");
        const data = await r.json();
        document.getElementById("blindBrief").textContent = data.decided ? `${data.decided} из 10` : "";
        box.textContent = data.decided
            ? `Сравнений: ${data.decided}, новую выбрали ${data.smart_chosen}`
                + (data.decided >= 10 ? (data.passes ? " — новая лучше." : " — пока не лучше.") : ".")
            : "Сравнений пока не было.";
    } catch (e) { serviceLoadFailed("blindScore"); /* без сети счёт подождёт */ }
}

async function startBlind() {
    const note = document.getElementById("blindNote");
    if ((blindTrial() || blindInMemory) && Date.now() > blindRestartUntil) {
        blindRestartUntil = Date.now() + BLIND_RESTART_MS;
        note.textContent = "Начатое сравнение пропадёт без ответа. Нажмите «Начать заново» ещё раз.";
        return;
    }
    blindRestartUntil = 0;
    await blindRequest(async () => {
        note.textContent = "Собираю две очереди…";
        try {
            const r = await fetch("/api/shuffle/blind", { method: "POST", headers: headers() });
            const data = await r.json().catch(() => ({}));
            if (!r.ok) { note.textContent = blindDetail(data, r.status); return; }
            keepBlindTrial({ trial: data.trial, A: data.A || [], B: data.B || [] });
            note.textContent = "Готово. Послушайте A и B, потом выберите.";
        } catch (e) {
            note.textContent = "Нет связи с сервером";
        }
    });
}

function playBlind(side) {
    const trial = blindTrial() || blindInMemory;
    if (!trial || !(trial[side] || []).length) return;
    /* Порядок очереди и есть то, что сравнивают: перемешивание поверх него
     * испортило бы сравнение. */
    offShuffleForRadio();
    playQueue(trial[side].map(t => ({ ...t })), 0, "blind", { kind: "blind", side });
    document.getElementById("blindNote").textContent = `Играет очередь ${side}`;
}

async function chooseBlind(side) {
    const trial = blindTrial() || blindInMemory;
    if (!trial) return;
    await blindRequest(() => sendBlindChoice(trial, side));
}

async function sendBlindChoice(trial, side) {
    const note = document.getElementById("blindNote");
    try {
        const r = await fetch("/api/shuffle/blind/" + encodeURIComponent(trial.trial), {
            method: "POST",
            headers: { ...headers(), "Content-Type": "application/json" },
            body: JSON.stringify({ choice: side }),
        });
        const data = await r.json().catch(() => ({}));
        /* 409 — ответ уже записан (с другого устройства или второй щелчок). */
        if (!r.ok && r.status !== 409 && r.status !== 404) {
            note.textContent = blindDetail(data, r.status);
            return;
        }
        keepBlindTrial(null);
        note.textContent = r.ok ? `Записано: лучше ${side}` : "Это сравнение уже закрыто";
        blindScore();
    } catch (e) {
        note.textContent = "Нет связи с сервером — выбор не записан";
    }
}

function fact(label, value, bad) {
    const row = document.createElement("div");
    row.className = "fact";

    const l = document.createElement("span");
    l.className = "fact-label";
    l.textContent = label;

    const v = document.createElement("span");
    v.className = "fact-value" + (bad ? " bad" : "");
    v.textContent = value;

    row.append(l, v);
    return row;
}

/* Что качается — в нижней части рельсы.
 *
 * Здесь раньше жил второй, крошечный плеер: название, полоска, время. Он
 * повторял то, что и так есть в плеере внизу экрана, а главное — рос снизу и
 * отжимал список подборок, из-за чего при играющем треке до нижней подборки
 * было не дотянуться. Теперь тут только то, чего больше нигде не видно:
 * на каком этапе каждая загрузка.
 *
 * Данные приходят вместе с /health, который и так опрашивается: отдельный
 * запрос каждые три секунды ради этой строчки был бы лишним шумом и в сети,
 * и в журнале службы.
 */
const TASK_STAGE = {
    queued: "ждёт очереди",
    downloading: "качается",
    tagging: "проставляю теги",
    error: "ошибка",
    /* Готовые держатся пару минут — ровно чтобы увидеть, что трек доехал.
       Дальше они живут в «Недавно добавлены» на странице добавления. */
    done: "готово",
};

function renderRailQueue(tasks) {
    const box = document.getElementById("railWork");
    if (!box) return;
    box.replaceChildren();

    const rows = Array.isArray(tasks) ? tasks : [];
    for (const task of rows) {
        const row = document.createElement("div");
        row.className = "rail-job" + (task.status === "error" ? " is-error" : "");

        const what = document.createElement("b");
        what.textContent = [task.artist, task.title].filter(Boolean).join(" — ") || taskTitle(task);

        const stage = document.createElement("small");
        stage.textContent = TASK_STAGE[task.status] || task.status;

        row.append(what, stage);
        box.appendChild(row);
    }

}

/* «1 ч 12 мин» вместо 4327 секунд: у альбома спрашивают, сколько он идёт,
 * а не сколько в нём секунд. */
function humanLength(seconds) {
    const total = Math.round(seconds / 60);
    const hours = Math.floor(total / 60);
    const minutes = total % 60;
    if (!hours) return `${minutes} мин`;
    return minutes ? `${hours} ч ${minutes} мин` : `${hours} ч`;
}

function plural(n, one, few, many) {
    const mod10 = n % 10, mod100 = n % 100;
    let word = many;
    if (mod10 === 1 && mod100 !== 11) word = one;
    else if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) word = few;
    return `${n} ${word}`;
}

/* ---------------- Library ---------------- */

/* Поиск сверху ищет там, где стоишь. Раньше он умел только фонотеку: в
 * подборках и внутри подборки поле было, а толку от него не было никакого.
 *
 * Фонотеку спрашиваем у сервера — двести строк из тысячи ста, — а подборки и
 * треки открытой подборки фильтруем на месте: они уже на странице, и ходить
 * за ними второй раз незачем. */
function searchText() {
    const field = document.getElementById("librarySearch");
    return field ? foldText(field.value.trim()) : "";
}

/* Как сравнивает поиск: без регистра, и «ё» — это «е». По-русски чаще пишут
 * без «ё»: «темный» не находил «тёмный принц». NFC — потому что тег с Mac
 * может хранить «ё» как «е» и отдельную точку сверху. Сервер сравнивает так
 * же (library.fold). */
function foldText(text) {
    return (text || "").normalize("NFC").toLowerCase().replace(/ё/g, "е");
}

/* Найдено ли набранное (обе строки — через foldText): подряд, как набрано; или
 * все слова в любом порядке — «Гной темный принц» это «тёмный принц — гной»,
 * каждое началом слова; или слитно — «Бла бла бла» это «БлаБлаБла». Слитно —
 * только длинное: у короткого нашёлся бы стык чужих слов. Сервер сравнивает
 * так же (library.matches). */
const SEARCH_TIGHT_MIN = 5;
const wordFormsKnown = new Map();

function wordForms(folded) {
    let forms = wordFormsKnown.get(folded);
    if (!forms) {
        const words = (folded.match(/[\p{L}\p{N}]+/gu) || []).map((word) => " " + word).join("");
        forms = { words, tight: words.replaceAll(" ", "") };
        if (wordFormsKnown.size > 32768) wordFormsKnown.clear();
        wordFormsKnown.set(folded, forms);
    }
    return forms;
}

function matchesText(folded, needle) {
    if (folded.includes(needle)) return true;
    const want = wordForms(needle);
    if (!want.words) return false;
    const has = wordForms(folded);
    if (want.words.trim().split(" ").every((word) => has.words.includes(" " + word))) return true;
    return want.tight.length >= SEARCH_TIGHT_MIN && has.tight.includes(want.tight);
}

const LIBRARY_PAGE = 200;
let libraryLimit = LIBRARY_PAGE;
let librarySignature = "";
/* Список нарисован копией с телефона: отпечатки её файлов. Пути те же, а теги
 * переписаны — копия со старыми названиями осталась бы до следующего трека. */
let libraryCopyStamps = null;
/* Номер запроса, ответ сети на который уже разобран: копия, опоздавшая к нему,
 * не рисуется — даже если сеть принесла пустой список. */
let libraryAnsweredTicket = 0;
/* Номер последнего запроса фонотеки. Ответы приходят не по порядку: опрос
 * без фильтра, ушедший раньше, мог вернуться после поиска и заменить его
 * выдачу. Рисует только последний. */
let libraryTicket = 0;

function scheduleLibrarySearch() {
    libraryLimit = LIBRARY_PAGE;
    /* Набранное относится к тому месту, где будет искать, — с главной это
     * фонотека. Иначе переход туда по первой букве тут же стёр бы поле. */
    searchScope = scopeOf(activeView) || "viewLibrary";
    clearTimeout(librarySearchTimer);
    librarySearchTimer = setTimeout(runSearchHere, 0);  // вставка — одно событие на всё
}

function runSearchHere() {
    if (activeView === "viewPlaylist") { filterOpenPlaylist(); return; }
    /* Из главной и остальных разделов искать всё равно логично по фонотеке —
     * там лежит всё, что можно найти. */
    if (activeView !== "viewLibrary" && searchText()) switchView("viewLibrary");
    fillLibraryLyricHits(library());
}

/* Фильтр спрятал всё — сказать словами и дать сбросить одним нажатием. */
function showFilterEmpty(box, needle) {
    const text = document.createElement("span");
    /* Как набрано, а не как сравнивается: «Тёмный», а не «темный». */
    const field = document.getElementById("librarySearch");
    text.textContent = `Ничего не нашлось по «${(field && field.value.trim()) || needle}». `;
    const reset = document.createElement("button");
    reset.className = "ghost small-inline";
    reset.textContent = "Сбросить поиск";
    reset.onclick = () => {
        const field = document.getElementById("librarySearch");
        if (field) field.value = "";
        runSearchHere();
    };
    box.replaceChildren(text, reset);
    box.hidden = false;
}

/* ---------------- Поиск по строчкам текста ----------------
 *
 * С 15.11.2026: набранное ищется и в текстах песен — в общем поиске, в
 * фонотеке и в подборке. Сервер ищет только в уже скачанных текстах
 * (adder/lyrics.search), без каталога; ответ на одну фразу помнится. */
const LYRIC_SEARCH_MIN = 3;
const lyricHitsCache = new Map();

function lyricHits(query) {
    const q = foldText((query || "").trim());
    if (q.replace(/[^\p{L}\p{N}]/gu, "").length < LYRIC_SEARCH_MIN) return Promise.resolve({ hits: [], more: false });
    if (!lyricHitsCache.has(q)) {
        const asked = fetch("/api/lyrics/search?q=" + encodeURIComponent(q), { headers: headers() })
            .then((r) => (r.ok ? r.json() : { hits: [], more: false }))
            .catch(() => ({ hits: [], more: false }));
        lyricHitsCache.set(q, asked);
        if (lyricHitsCache.size > 30) lyricHitsCache.delete(lyricHitsCache.keys().next().value);
        /* Ответ «ничего» (или сбой) не держим: текст мог появиться через минуту. */
        asked.then((data) => { if (!data.hits.length) lyricHitsCache.delete(q); });
    }
    return lyricHitsCache.get(q);
}

/* Строка «нашлось в тексте»: трек и сама строчка. Нажатие играет найденное
 * по порядку, начиная с этого трека — с той строки, если у текста тайминги. */
function lyricHitRow(hit, hits) {
    const card = libraryRow(hit, hits);
    card.classList.add("lyric-hit");
    const info = card.querySelector(".track-info");
    info.appendChild(lyricQuote(hit.line));
    card.play = () => playQueue(hits, hits.indexOf(hit), "manual", null,
        hit.at > 0 ? { startAt: Math.max(0, hit.at - 1) } : {});
    return card;
}

function lyricQuote(line) {
    const quote = document.createElement("div");
    quote.className = "lyric-quote";
    quote.textContent = "«" + line + "»";
    return quote;
}

/* Найденное по названию уже стоит выше — второй раз его не показываем. */
function withoutShown(data, shownPaths) {
    const hits = data.hits.filter((hit) => !shownPaths.has(hit.path));
    return { hits, more: data.more };
}

function lyricHitsSection(data, query) {
    const box = document.createElement("div");
    box.className = "lyric-hits";
    const head = document.createElement("div");
    head.className = "list-head";
    const title = document.createElement("span");
    title.textContent = "Есть в тексте песни";
    const count = document.createElement("span");
    count.className = "muted";
    count.textContent = String(data.hits.length) + (data.more ? "+" : "");
    head.append(title, count);
    const list = document.createElement("div");
    list.className = "rows";
    const shown = data.hits.slice(0, 60);
    for (const hit of shown) list.appendChild(lyricHitRow(hit, shown));
    box.append(head, list);
    box.dataset.query = query;
    return box;
}

/* Фонотека: под найденным по названию — найденное в текстах. */
async function fillLibraryLyricHits(drawn = null) {
    const box = document.getElementById("libraryLyricHits");
    if (!box) return;
    const field = document.getElementById("librarySearch");
    const query = field ? field.value.trim() : "";
    if (activeView !== "viewLibrary" || libraryMode !== "tracks" || !query) { box.replaceChildren(); return; }
    const found = await lyricHits(query);
    /* Сравнивать с уже нарисованной выдачей фонотеки, а не с прежней. */
    if (drawn) await Promise.resolve(drawn).catch(() => {});
    if ((field ? field.value.trim() : "") !== query) return;  // набрали дальше
    const shown = new Set([...document.querySelectorAll("#library [data-track-path]")].map((r) => r.dataset.trackPath));
    const data = withoutShown(found, shown);
    box.replaceChildren(...(data.hits.length ? [lyricHitsSection(data, query)] : []));
    markPlayingRow();
}

/* Подборка: строка, у которой фраза есть в тексте, остаётся видна — и под ней
 * строчка, где фраза нашлась. */
let playlistLyricTicket = 0;
const LYRIC_HITS_PAUSE_MS = 200;
async function markPlaylistLyricHits(needle) {
    const ticket = ++playlistLyricTicket;
    for (const quote of document.querySelectorAll("#playlistTracks .lyric-quote")) quote.remove();
    if (!needle) return;
    /* Запрос по текстам — когда перестали печатать: строки фильтруются на
     * каждую букву, а сервер спрашивался на каждую букву тоже. */
    await new Promise((resolve) => setTimeout(resolve, LYRIC_HITS_PAUSE_MS));
    if (ticket !== playlistLyricTicket) return;
    const field = document.getElementById("librarySearch");
    const data = await lyricHits(field ? field.value : needle);
    if (ticket !== playlistLyricTicket || !data.hits.length) return;
    const lines = new Map(data.hits.map((hit) => [hit.path, hit.line]));
    let added = 0;
    for (const row of document.querySelectorAll("#playlistTracks .playlist-track")) {
        const line = lines.get(row.dataset.trackPath);
        if (!line || row.classList.contains("is-filtered-out")) continue;
        row.hidden = false;
        row.querySelector(".track-info")?.appendChild(lyricQuote(line));
        added += 1;
    }
    const empty = document.getElementById("playlistFilterEmpty");
    if (added && empty) empty.hidden = true;
}

/* По самому треку, а не по тексту строки: там название и артист склеены
 * («Гнойтёмный принц0:05»), и «тёмный принц гной» в подборке не находился. */
function rowMatches(row, needle) {
    return !needle || matchesText(foldedTrack(row.track), needle);
}

/* Строки прячем, а не пересобираем список: у каждой строки записан её номер в
 * подборке, и на нём держатся перемещения. Пересобери мы отфильтрованный
 * список — «выше на один» двигал бы трек не туда. */
function filterOpenPlaylist() {
    const needle = searchText();
    let shown = 0, total = 0;
    for (const row of document.querySelectorAll("#playlistTracks .playlist-track")) {
        row.hidden = !rowMatches(row, needle);
        if (row.classList.contains("is-filtered-out")) continue;  // «только скачанное»
        total += 1;
        if (!row.hidden) shown += 1;
    }
    const empty = document.getElementById("playlistFilterEmpty");
    if (empty) {
        if (total && !shown) showFilterEmpty(empty, needle);
        else empty.hidden = true;
    }
    markPlaylistLyricHits(needle);
    /* Ищут внутри подборки — «Похожие» под строками только мешали бы. */
    const similarBox = document.getElementById("playlistSimilar");
    if (similarBox) similarBox.classList.toggle("is-searching", Boolean(needle));
}

/* ---------------- Главная ----------------
 *
 * Всё на этой странице считается из того, что уже лежит на диске. Единственный
 * выход наружу — список похожих артистов, и он кэшируется навсегда: соседство
 * артистов меняется годами, а не днями.
 *
 * Подборки по настроению берут границы от самой фонотеки, а не из воздуха:
 * «спокойное» при абсолютном пороге дало бы здесь восемнадцать треков из
 * тысячи с лишним. Самая спокойная четверть есть у любого собрания музыки.
 */
/* ---------------- Находки извне ----------------
 *
 * Треки, которых в фонотеке нет вовсе. С 02.10.2026 — новый набор на каждый
 * заход на главную: одни и те же двенадцать переставали быть находками.
 * Следующий набор готовится заранее, сразу с обложками, — заход на главную,
 * и он уже на месте. Обложки лежат у службы на диске (/api/web-cover) и в
 * памяти страницы (coverUrl), сами треки не качаются.
 *
 * Ничего не скачивается: находка — повод открыть поиск и выбрать версию руками.
 */
let findsNext = null;

/* Картинка находки — служба за ней ходит в Deezer, до секунды. Двенадцать
 * находок и заготовка следующих просили двадцать четыре разом и держали все
 * соединения к службе: обложки и ссылка на звук ждали за ними. Теперь — в
 * общей очереди обложек, после видимых строк. */
function findCover(url) {
    const key = "find:" + url;
    const address = "/api/web-cover?url=" + encodeURIComponent(url) + "&size=" + THUMB_LARGE;
    /* Мимо очереди — только готовая или уже идущая; истёкшее «нет» — снова в очередь. */
    const have = coverUrls.get(key);
    if (typeof have === "string" || have instanceof Promise) return coverUrl(key, address);
    return whenCoverIdle((signal) => coverUrl(key, address, signal));
}

function fetchFinds() {
    return fetch("/api/discover-external?limit=12", { headers: headers() })
        .then(r => (r.ok ? r.json() : { tracks: [] }))
        .then(data => {
            const finds = Array.isArray(data.tracks) ? data.tracks : [];
            for (const f of finds) if (f.cover) findCover(f.cover);
            return finds;
        })
        /* Находки — дополнение, а не часть страницы: без них так без них. */
        .catch(() => []);
}

/* Набор для показа, и сразу за ним — заготовка следующего. */
function externalFinds() {
    const ready = findsNext || fetchFinds();
    findsNext = ready.then(() => fetchFinds());
    return ready;
}

/* «+» ничего не качает: открывает поиск с готовым запросом. Две загрузки одной
 * песни различаются длиной и каналом, и выбор остаётся за человеком — то же
 * правило, по которому /api/search сам ничего не выбирает. */
function searchForFind(find) {
    const query = find.artist ? `${find.artist} — ${find.title}` : find.title;
    switchView("viewAdd");
    const field = document.getElementById("searchQuery");
    if (field) field.value = query;
    runSearch();
}

let homeCache = null;
/* Когда главную взяли с сервера. Ярлык на айфоне живёт днями без
 * перезагрузки, и «обновляется по понедельникам» не обновлялось никогда, а
 * главная, открытая без сети, так и оставалась прошлой копией. */
let homeCacheAt = 0;
const HOME_FRESH_MS = 30 * 60 * 1000;
const HOME_RETRY_MS = 3000;  // главная из копии — перечитать через столько
/* Из каких данных собран экран. Главная перерисовывалась каждые три секунды
 * фоновым опросом — при одних и тех же данных, — и каждая перерисовка сбрасывала
 * листание полок вбок: пролистал ряд обложек, через пару секунд он снова в
 * начале. Данные те же — экран не трогаем. */
let homeRendered = null;

/* Строка-заглушка тоже строится узлами. В этом файле присваивание innerHTML
 * однажды уже стоило утечки токена из хранилища через подставленное название
 * трека, и тест на это правило стоит именно потому, что тогда оно уплыло
 * незаметно. Исключений нет даже для строки без данных. */
function homeNote(box, text, again = null) {
    const note = document.createElement("div");
    note.className = "empty";
    const words = document.createElement("p");
    words.setAttribute("role", "status");
    words.textContent = text;
    note.append(words);
    if (again) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "ghost";
        button.textContent = "Повторить";
        button.onclick = again;
        note.append(button);
    }
    box.replaceChildren(note);
}

/* Пока грузится — силуэты на местах будущего: «shelves» — полки главной,
 * «rows» — строки. Ничего не прыгает, когда данные пришли. Диктору — одна
 * фраза вместо десятка пустых блоков. */
function skeleton(kind) {
    const box = document.createElement("div");
    box.className = "skeleton is-" + kind;
    const words = document.createElement("p");
    words.className = "visually-hidden";
    words.setAttribute("role", "status");
    words.textContent = "Загружается";
    const shapes = document.createElement("div");
    shapes.setAttribute("aria-hidden", "true");
    const shape = (cls, ...inside) => {
        const node = document.createElement("div");
        node.className = cls;
        node.append(...inside);
        return node;
    };
    const times = (n, make) => Array.from({ length: n }, make);
    shapes.append(...(kind === "rows"
        ? times(8, () => shape("sk-row", shape("sk sk-cover"),
            shape("sk-lines", shape("sk sk-line"), shape("sk sk-line is-short"))))
        : times(3, () => [shape("sk sk-head"), shape("sk-shelf", ...times(8, () => shape("sk sk-card")))]).flat()));
    box.append(words, shapes);
    return box;
}

/* Главная не собралась: что случилось и «Повторить». */
function homeFailed(box, error) {
    homeNote(box, "Главная не загрузилась. " + humanError(error) + ".", () => {
        box.replaceChildren(skeleton("shelves"));
        home();
    });
}

/* Запрос главной в пути. Ушли в фонотеку и вернулись, пока он шёл, — второй
 * такой же запрос перерисовал бы всю главную ещё раз: полки вернулись бы в
 * начало, а полка находок пропустила бы набор. Ждём тот же. */
let homeLoading = null;

function home() {
    const box = document.getElementById("homeBody");
    if (!box) return Promise.resolve();
    if (homeCache) {
        if (homeRendered !== homeCache) {
            renderHome(homeCache);
            homeRendered = homeCache;
        } else if (typeof refreshContinue === "function") {
            refreshContinue();
        }
        markAppReady();
        /* Устарела — перерисуется, когда придёт новая, если она другая. */
        if (Date.now() - homeCacheAt > HOME_FRESH_MS && !homeLoading) {
            homeLoading = loadHome(box, true).finally(() => { homeLoading = null; });
        }
        return Promise.resolve();
    }
    if (!homeLoading) homeLoading = loadHome(box).finally(() => { homeLoading = null; });
    return homeLoading;
}

/* Первый кадр — из последнего сохранённого, не дожидаясь сети (как у
 * фонотеки, drawSavedLibrary): запуск с иконки иначе стоит с «Собираю…», пока
 * просыпается туннель. Ответ сети перерисует, только если он другой. */
async function drawSavedHome() {
    let data = null;
    try {
        if (typeof caches === "undefined") return;
        const saved = await (await caches.open(API_CACHE)).match("/api/home", { ignoreVary: true });
        if (saved) data = await saved.json();
    } catch (e) { return; }
    // Сеть успела раньше или вышли из входа — копия не нужна.
    if (!data || homeCache || !token()) return;
    try {
        renderHome(data);
    } catch (e) { return; }  // копия прежней версии страницы — дождёмся сети
    homeCache = homeRendered = data;
    homeCacheAt = 0;
    markAppReady();
}

/* again — обновление уже показанной: сбой оставляет прежнюю на месте. */
async function loadHome(box, again = false) {
    if (!again) drawSavedHome();
    try {
        const r = await fetch("/api/home", { headers: headers() });
        if (!r.ok) { if (!homeCache) homeFailed(box, "Сервер ответил ошибкой " + r.status); return; }
        const data = await r.json();
        /* Из копии (sw.js не дождался сети) — не свежая: перечитать, когда
         * сеть проснётся, а не через полчаса. */
        const saved = r.headers.get("X-Saved-Copy") === "1";
        homeCacheAt = saved ? 0 : Date.now();
        if (saved && !again) {
            setTimeout(() => {
                if (!homeLoading) homeLoading = loadHome(box, true).finally(() => { homeLoading = null; });
            }, HOME_RETRY_MS);
        }
        if (homeCache && JSON.stringify(data) === JSON.stringify(homeCache)) return;
        homeCache = data;
        // Уже показанное меняем, когда его не трогают: нажатие попало бы мимо.
        if (homeRendered) await homeLeftAlone();
        if (homeRendered === homeCache) return;  // нарисовали, пока ждали
        if (again && activeView !== "viewHome") return;  // нарисуется при заходе
        renderHome(homeCache);
        homeRendered = homeCache;
        markAppReady();
    } catch (e) {
        if (!homeCache) homeFailed(box, e);
    }
}

/* Главная «Обложки» (настроения, «Похоже на любимое», недавние, альбомы,
 * артисты) — в views.js. */
function renderHome(data) {
    const box = document.getElementById("homeBody");
    // Полки строятся заново — вернуть их туда, куда их долистали.
    const key = (shelf, i) => {
        const head = shelf.closest(".o-section")?.querySelector("h2");
        return head ? head.textContent : "#" + i;
    };
    const places = new Map();
    box?.querySelectorAll(".o-shelf").forEach((shelf, i) => {
        if (shelf.scrollLeft > 0) places.set(key(shelf, i), shelf.scrollLeft);
    });
    renderLabHome(data);
    if (!places.size) return;
    box.querySelectorAll(".o-shelf").forEach((shelf, i) => {
        const left = places.get(key(shelf, i));
        if (left) shelf.scrollLeft = left;
    });
}

/* Палец на главной или она ещё едет. Ответ сети, пришедший в этот миг, менял
 * карточки под рукой: нажатие терялось или попадало на соседнюю (рецензия
 * 16.12.2026). Не дольше HOME_HANDS_MAX_MS: отпускания можно и не дождаться. */
const HOME_HANDS_MS = 600;
const HOME_HANDS_MAX_MS = 15000;
let homeHeld = false;
let homeTouchedAt = -Infinity;

async function homeLeftAlone() {
    const since = performance.now();
    while (performance.now() - since < HOME_HANDS_MAX_MS
        && (homeHeld || performance.now() - homeTouchedAt < HOME_HANDS_MS)) {
        await new Promise((done) => setTimeout(done, 100));
    }
}

for (const [type, held] of [["pointerdown", true], ["pointerup", false], ["pointercancel", false], ["scroll", null]]) {
    document.addEventListener(type, (event) => {
        if (held === false) homeHeld = false;
        /* Страница целиком едет без элемента под событием (document), на
         * ноутбуке — её колонка. */
        else if (!(event.target instanceof Element ? event.target.closest("#homeBody") || event.target.id === "views"
            : activeView === "viewHome")) return;
        else if (held) homeHeld = true;
        homeTouchedAt = performance.now();
    }, { capture: true, passive: true });
}

/* ---------------- Альбомы и синглы ----------------
 *
 * Группировать приходится по тегам, а не по папкам: в этой фонотеке все
 * 1111 файлов лежат в «Артист/Singles/», то есть по дереву каталогов всё
 * выглядит синглами. Теги же знают 873 издания, из которых сотня — настоящие
 * альбомы от двух до семнадцати треков, а остальные действительно одиночные.
 *
 * Альбом опознаётся по паре «артист альбома + название альбома». Артист
 * берётся из albumartist, а не из artist: у трека с фитом artist — это
 * «A • B», и один альбом рассыпался бы на несколько.
 */
let libraryMode = "tracks";

/* Порядок списка треков. Запоминается: это привычка, а не разовый выбор. */
const LIBRARY_SORT_KEY = "librarySort";
let librarySort = "new";

function applyLibrarySortButton() {
    const b = document.getElementById("librarySort");
    if (!b) return;
    const fresh = librarySort === "new";
    b.classList.toggle("is-on", fresh);
    b.textContent = fresh ? "Свежие сверху" : "По алфавиту";
    b.title = fresh ? "Сначала недавно добавленные" : "По артисту, как на диске";
    /* Артисты и альбомы всегда по алфавиту — кнопка там врала «Свежие
     * сверху» (аудит 19.11, п. 7). */
    b.hidden = libraryMode !== "tracks";
}

function toggleLibrarySort() {
    librarySort = librarySort === "new" ? "name" : "new";
    try { localStorage.setItem(LIBRARY_SORT_KEY, librarySort); } catch (e) { /* приватное окно */ }
    applyLibrarySortButton();
    library();
}

function initLibrarySort() {
    try {
        const stored = localStorage.getItem(LIBRARY_SORT_KEY);
        if (stored === "new" || stored === "name") librarySort = stored;
    } catch (e) { /* приватное окно — свежие сверху */ }
    applyLibrarySortButton();
}

initLibrarySort();

/* Сколько строк было раскрыто: без них сохранённое место не достать. */
const libraryLimits = new Map();

function setLibraryMode(mode) {
    if (activeView === "viewLibrary" && typeof rememberScroll === "function") rememberScroll();
    const same = libraryMode === mode;
    libraryLimits.set(libraryMode, libraryLimit);
    libraryMode = mode;
    libraryLimit = (!same && libraryLimits.get(mode)) || LIBRARY_PAGE;
    for (const [name, id] of [["tracks", "modeTracks"], ["artists", "modeArtists"], ["albums", "modeAlbums"]]) {
        const b = document.getElementById(id);
        if (!b) continue;
        b.classList.toggle("is-on", name === mode);
        b.setAttribute("aria-selected", String(name === mode));
    }
    applyLibrarySortButton();
    if (typeof syncNav === "function") syncNav();
    /* Режим — часть того, куда вернёт «назад». */
    if (typeof recordTop === "function") recordTop();
    const drawn = library();
    fillLibraryLyricHits(drawn);
    if (!same && activeView === "viewLibrary" && typeof restoreTabScroll === "function") restoreTabScroll(drawn);
}

function groupIntoAlbums(rows) {
    const albums = new Map();
    for (const t of rows) {
        const who = (t.albumartist || t.artist || "").trim() || "Без артиста";
        const name = (t.album || "").trim() || "Без альбома";
        const key = who + "\u0000" + name;
        if (!albums.has(key)) albums.set(key, { artist: who, album: name, tracks: [] });
        albums.get(key).tracks.push(t);
    }
    for (const group of albums.values()) {
        /* По номеру трека, а не по названию: альбом — это порядок. */
        group.tracks.sort((a, b) => (a.track || 0) - (b.track || 0)
            || RU_ORDER.compare(a.title || "", b.title || ""));
    }
    return [...albums.values()].sort((a, b) =>
        RU_ORDER.compare(a.artist, b.artist) || RU_ORDER.compare(a.album, b.album));
}

/* ---------------- Обложки ----------------
 *
 * Обложка никогда не <img src>: /api/cover требует токен, а атрибут src
 * заголовков не несёт. Поэтому fetch, blob и ссылка на объект.
 *
 * И поэтому же — кэш. Список перерисовывается фоновым опросом раз в несколько
 * секунд; без кэша это 121 запрос за обложками каждый раз, картинки успевают
 * мигнуть на букву-заглушку, и выглядит это поломкой.
 *
 * Но не бесконечный: фонотека в тысячу строк держала бы тысячу картинок в
 * памяти. Держим последние COVER_CACHE_MAX, самую давнюю выселяем и
 * освобождаем — уже нарисованная картинка от этого не пропадает.
 *
 * «Обложки нет» (404) тоже помнится, но недолго: её могли поставить минуту
 * спустя, а навсегда запомненный промах показывал букву до перезагрузки.
 * Сбой сети не помнится вовсе — следующая перерисовка спросит снова.
 *
 * Значение в кэше — ссылка (строка), запрос в пути (Promise) или время, до
 * которого считаем, что обложки нет (число).
 */
const coverUrls = new Map();
const COVER_CACHE_MAX = 300;
const COVER_MISS_MS = 10 * 60 * 1000;

/* Размер миниатюры для сервера. Строке в списке хватает 96 точек; плитке в
 * 140–200 точек на экране с двойной плотностью — 300. Без него фонотека в
 * двести строк качала 81 МБ полноразмерных обложек. */
const THUMB_SMALL = 96;
const THUMB_LARGE = 300;

function coverUrl(key, url, signal) {
    const have = coverUrls.get(key);
    if (typeof have === "number") {
        if (Date.now() < have) return Promise.resolve(null);
        coverUrls.delete(key);
    } else if (have !== undefined) {
        // Недавно нужная — в конец очереди на выселение.
        coverUrls.delete(key);
        coverUrls.set(key, have);
        /* Ждать пачку, где эта обложка уже есть, — не повод держать место:
         * такие строки занимали все, и остальные ждали. После пачки обложка
         * трека ничего не спрашивает. Чужое фото артиста — повод: при 404
         * задача пойдёт за обложкой трека, и место её ограничивает. */
        if (have.batched) coverSlotFree(signal);
        return Promise.resolve(have);
    }
    const pending = fetch(url, { headers: headers(), signal })
        .then(r => {
            /* Только картинка: после «нет» задача может спросить другую
             * (фото артиста → обложка трека), и та шла бы без места. */
            /* 204 — «картинки нет», как 404 (фото артиста отвечает так, чтобы
             * в консоли не было ошибок): пустой blob был бы битой картинкой. */
            if (r.status === 404 || r.status === 204) return Date.now() + COVER_MISS_MS;
            if (r.ok) {
                coverSlotFree(signal);
                return r.blob();
            }
            return null;
        })
        .then(got => {
            const made = got instanceof Blob ? URL.createObjectURL(got) : null;
            /* Пока шёл запрос, обложку могли сбросить (новая загружена) —
             * тогда устаревший ответ в кэш не кладём. */
            if (coverUrls.get(key) === pending) {
                // Удалить и вставить заново — чтобы пришедшая встала в конец
                // очереди на выселение, а не на место, где стоял запрос.
                coverUrls.delete(key);
                if (made) coverUrls.set(key, made);
                else if (typeof got === "number") coverUrls.set(key, got);
            }
            trimCovers();
            return made;
        })
        .catch((error) => {
            if (coverUrls.get(key) === pending) coverUrls.delete(key);
            /* Отменённый — не «обложки нет»: строка ушла с экрана и попросит
             * снова, когда вернётся. */
            if (error && error.name === "AbortError") throw error;
            return null;
        });
    // Запрос кладём в кэш сразу, а не по возвращении: сетка рисует сто
    // плиток подряд, и иначе одна обложка запрашивалась бы дважды.
    coverUrls.set(key, pending);
    return pending;
}

function trimCovers() {
    for (const [key, value] of coverUrls) {
        if (coverUrls.size <= COVER_CACHE_MAX) return;
        if (value instanceof Promise) continue;  // ещё в пути — не трогаем
        /* Освобождаем не сразу: картинка с этой ссылкой могла только что
         * получить src и ещё не прочитаться — отзыв сейчас оставил бы дыру. */
        if (typeof value === "string") setTimeout(() => URL.revokeObjectURL(value), 10000);
        coverUrls.delete(key);
    }
}

/* Ответ сервера как JSON. Когда ноутбук спит, Tailscale отвечает 502
 * страницей HTML, и человек читал «JSON.parse: unexpected character». */
async function jsonOf(r) {
    try {
        return await r.json();
    } catch (e) {
        throw new Error(r.ok ? "Сервер ответил непонятно" : "Ошибка " + r.status);
    }
}

function forgetCover(key) {
    const old = coverUrls.get(key);
    if (typeof old === "string") URL.revokeObjectURL(old);
    coverUrls.delete(key);
}

/* Обложку трека поменяли (теги → «Найти обложку заново»). Сервер отдаёт
 * обложки с кэшем на сутки, и без этого старая картинка держалась и в
 * памяти страницы, и в кэше браузера до завтра. cache: "reload" идёт на
 * сервер мимо кэша и кладёт в него новую. */
async function refreshTrackCover(path) {
    await Promise.all([96, 300, 600].map(async (size) => {
        await fetch("/api/cover?path=" + encodeURIComponent(path) + "&size=" + size,
            { headers: headers(), cache: "reload" }).catch(() => null);
        forgetCover(`track:${size}:${path}`);
    }));
    forgetArtwork(path);
}

/* Обложку строки просим, только когда строка на экране.
 * Раньше подборка Monday на 1124 трека запрашивала 1124 обложки разом:
 * открытие шло 4–9 с на ноутбуке и ~17 с на телефоне, а ссылка на трек
 * по «играть» ждала в очереди за картинками (замер 30.09.2026).
 *
 * И только когда прокрутка стоит (COVER_QUIET_MS): пролистанный список
 * просил обложку каждой строки, мимо которой проехал. Первыми — строки,
 * которые видны сейчас, за ними запас чуть ниже и выше экрана; среди равных —
 * последние в очереди. Не больше COVER_PARALLEL сразу —
 * браузер держит к службе шесть соединений, и двум надо остаться звуку.
 * Строка, ушедшая с экрана, свой запрос отменяет.
 *
 * Место в очереди освобождают заголовки ответа, а не готовая картинка: тело
 * миниатюры уже пришло, а чтение его и вставка ждали основной поток ещё
 * 20–35 мс на каждый запрос (замер 08.10.2026).
 *
 * whenCoverVisible(host, job): job(signal) — обещание; false из него значит
 * «не сделано» (отменили), и строка попросит снова, вернувшись на экран.
 * whenCoverIdle(job) — картинка без строки (заготовка): в те же места, но
 * после всех видимых и не больше двух сразу — каждая идёт до секунды, и
 * строкам, пришедшим позже, должно остаться где пройти. Обещание с ответом job.
 *
 * Обложки треков (loadTrackCover) идут не по одной, а пачкой на одно место:
 * всё, что ждёт, видимые первыми, — один запрос /api/covers. По одной на
 * телефоне десять строк экрана шли тремя кругами по сети, и цель 0.3 с не
 * выполнялась (384 мс, замер 08.10.2026). Пачка не вышла (нет сети, ошибка) —
 * обложки идут по одной, старым путём, через копию service worker'а;
 * миниатюру, которую ещё делать ffmpeg, строка тоже просит одна. Обложки,
 * пришедшие пачкой, service worker на случай без сети не запоминает.
 *
 * Шесть соединений — предел HTTP/1.1. Телефон получает страницу через
 * Tailscale по HTTP/2, все запросы одним соединением: там мест восемь
 * (обложки по одной: 306 мс против 374, замер 08.10.2026). Браузер не
 * назвал протокол — считаем, что HTTP/1.1. */
const PAGE_PROTOCOL = performance.getEntriesByType?.("navigation")[0]?.nextHopProtocol || "";
const COVER_PARALLEL = /^h[23]$/.test(PAGE_PROTOCOL) ? 8 : 4;
const COVER_QUIET_MS = 50;
const COVER_IDLE_PARALLEL = 2;
const COVERS_MAX = 64;  // обложек в одной пачке — как на сервере (тест сверяет)
const coverWaiting = [];
const coverIdle = [];
let coverIdleBusy = 0;
let coverBusy = 0;
let coverTimer = 0;
let lastScrollAt = 0;
const coverSlots = new WeakMap();  // signal запроса → освободить его место

function coverSlotFree(signal) {
    const free = signal && coverSlots.get(signal);
    if (free) free();
}

document.addEventListener("scroll", () => {
    lastScrollAt = performance.now();
}, { capture: true, passive: true });

const COVER_MARGIN_PX = 200;

/* На экране ли строка — по тому, что принёс первый наблюдатель: его окно
 * (rootBounds) — экран, расширенный на COVER_MARGIN_PX сверху и снизу, так что
 * экран — это rootBounds без отступа. Второй наблюдатель скажет точнее, но
 * позже: опоздав (CI, 10.10), он оставлял строки экрана без отметки, и четыре
 * первые шли по одной вместо пачки. Не узнать (нет rootBounds — только у
 * чужого фрейма) — undefined: отметку не трогать, её поставит второй. */
function seenOnScreen(entry) {
    const root = entry.rootBounds;
    if (!root) return undefined;
    const r = entry.intersectionRect;
    return r.height > 0 && r.bottom > root.top + COVER_MARGIN_PX && r.top < root.bottom - COVER_MARGIN_PX;
}

const coverObserver = "IntersectionObserver" in window
    ? new IntersectionObserver((entries) => {
        for (const entry of entries) {
            const host = entry.target;
            if (entry.isIntersecting) {
                const seen = seenOnScreen(entry);
                if (seen !== undefined) {
                    host._coverOnScreen = seen;
                    host._coverSeenAt = entry.time;
                }
                /* Отменённый запрос (строка уходила с экрана) места не держит:
                 * вернувшись, строка встаёт в очередь сразу, не дожидаясь его
                 * конца — пачка, в которой он был, может ещё идти. */
                const busy = host._coverAbort && !host._coverAbort.signal.aborted;
                if (host._coverJob && !host._coverQueued && !busy) {
                    host._coverQueued = true;
                    coverWaiting.push(host);
                }
                continue;
            }
            if (host._coverQueued) {
                host._coverQueued = false;
                const at = coverWaiting.indexOf(host);
                if (at >= 0) coverWaiting.splice(at, 1);
            }
            if (host._coverAbort) host._coverAbort.abort();
        }
        /* Не сразу: второй наблюдатель отмечает видимые строки в той же
         * задаче, но позже, — без отметок первыми шли строки из запаса. */
        clearTimeout(coverTimer);
        coverTimer = setTimeout(pumpCovers, 0);
    }, { rootMargin: `${COVER_MARGIN_PX}px 0px` })
    : null;

/* Видна ли строка сейчас, без запаса, — его отмечает второй наблюдатель.
 * Опоздал и говорит о времени до отметки первого — не слушать: «ещё не видна»
 * стирало её, и строки экрана шли по одной вместо пачки (30.12.2026).
 * Спрашивать положение у самой строки нельзя: после каждой вставленной
 * картинки это пересчитывало раскладку страницы (на телефоне — десятки мс). */
const coverOnScreen = coverObserver
    ? new IntersectionObserver((entries) => {
        for (const entry of entries) {
            const host = entry.target;
            if (entry.time >= (host._coverSeenAt || 0)) host._coverOnScreen = entry.isIntersecting;
        }
    })
    : null;

/* batch — {path, size}: обложка трека, её можно спросить в пачке. */
function whenCoverVisible(host, job, batch = null) {
    if (!coverObserver) { job(); return; }
    host._coverJob = job;
    host._coverBatch = batch;
    host._coverSingle = false;
    /* Тот же элемент с новой задачей (шапка подборки — одна на все): старая,
     * если идёт, отменяется, и по её концу элемент встанет в очередь заново;
     * стоит в очереди — возьмётся уже новая. */
    if (host._coverAbort) host._coverAbort.abort();
    else if (!host._coverQueued) coverObserver.unobserve(host);
    coverObserver.observe(host);
    coverOnScreen.observe(host);
}

function whenCoverIdle(job) {
    return new Promise((resolve) => {
        coverIdle.push({ job, resolve });
        pumpCovers();
    });
}

/* Занять место; вернуть «освободить» — его зовут заголовки ответа или конец. */
function takeCoverSlot(signal) {
    coverBusy += 1;
    let held = true;
    const free = () => {
        if (!held) return;
        held = false;
        coverBusy -= 1;
        pumpCovers();
    };
    coverSlots.set(signal, free);
    return free;
}

function pumpCovers() {
    clearTimeout(coverTimer);
    const quiet = performance.now() - lastScrollAt;
    if (quiet < COVER_QUIET_MS) {
        coverTimer = setTimeout(pumpCovers, COVER_QUIET_MS - quiet);
        return;
    }
    while (coverBusy < COVER_PARALLEL && coverWaiting.length) {
        const host = coverWaiting.splice(nextCoverIndex(), 1)[0];
        host._coverQueued = false;
        const job = host._coverJob;
        if (!job || !host.isConnected) continue;
        if (batchable(host)) sendCoverBatch([host, ...takeBatchable(COVERS_MAX - 1)]);
        else runCoverJob(host, job, true);
    }
    while (coverBusy < COVER_PARALLEL && coverIdleBusy < COVER_IDLE_PARALLEL && coverIdle.length) {
        const { job, resolve } = coverIdle.shift();
        const signal = new AbortController().signal;
        coverIdleBusy += 1;
        const slot = takeCoverSlot(signal);
        let held = true;
        const free = () => {
            if (held) { held = false; coverIdleBusy -= 1; }
            slot();
        };
        coverSlots.set(signal, free);
        const done = Promise.resolve().then(() => job(signal));
        done.then(free, free);
        resolve(done);
    }
}

/* holdSlot — держать место, пока задача идёт; без него — картинка уже в
 * coverUrls (пришла пачкой), сети задача не трогает. */
function runCoverJob(host, job, holdSlot) {
    const controller = new AbortController();
    host._coverAbort = controller;
    const free = holdSlot ? takeCoverSlot(controller.signal) : () => {};
    Promise.resolve()
        .then(() => job(controller.signal))
        .catch(() => !controller.signal.aborted)
        .then((done) => {
            // Строка могла вернуться и начать новую задачу, пока шла отменённая.
            if (host._coverAbort === controller) host._coverAbort = null;
            if (done !== false && !controller.signal.aborted && host._coverJob === job) {
                delete host._coverJob;
                coverObserver.unobserve(host);
                coverOnScreen.unobserve(host);
            } else if (host.isConnected) {
                /* Снова наблюдать — наблюдатель сам скажет, на экране ли она. */
                coverObserver.unobserve(host);
                coverObserver.observe(host);
            }
            free();
        });
}

function batchKey(host) {
    return `track:${host._coverBatch.size}:${host._coverBatch.path}`;
}

/* В пачку — обложка трека на экране (не из запаса: быстрый бросок на
 * медленном телефоне иначе слал десятки обложек, которые уже не нужны),
 * которой ещё нет в coverUrls (есть — задача возьмёт её оттуда сама) и
 * которую не велено спрашивать одну. */
function batchable(host) {
    if (!host._coverBatch || host._coverSingle || !host._coverJob || !host._coverOnScreen) return false;
    const have = coverUrls.get(batchKey(host));
    return have === undefined || (typeof have === "number" && Date.now() >= have);
}

/* До n строк экрана из очереди для пачки. */
function takeBatchable(n) {
    const taken = [];
    for (let i = coverWaiting.length - 1; i >= 0 && taken.length < n; i--) {
        const host = coverWaiting[i];
        if (!batchable(host) || !host.isConnected) continue;
        coverWaiting.splice(i, 1);
        host._coverQueued = false;
        taken.push(host);
    }
    return taken;
}

/* Одна пачка — одно место, до заголовков ответа, как одиночный запрос. Пока
 * она в пути, в coverUrls у каждой обложки — обещание: другой элемент с тем
 * же треком подождёт его, а не пойдёт за ней сам; та же обложка дважды в
 * пачке спрашивается один раз.
 *
 * Строки ушли с экрана все — пачка отменяется и место освобождает. Висит
 * дольше COVERS_TIMEOUT_MS (сеть пропала, компьютер уснул за Tailscale) —
 * тоже отменяется, и обложки идут по одной, через копию service worker'а:
 * сама пачка — POST, его service worker не трогает. */
const COVERS_TIMEOUT_MS = 6000;

function sendCoverBatch(hosts) {
    const batch = new AbortController();
    const free = takeCoverSlot(batch.signal);
    const timer = setTimeout(() => batch.abort(), COVERS_TIMEOUT_MS);
    const first = new Map();  // ключ → первая строка с этой обложкой
    const members = [];
    for (const host of hosts) {
        const controller = new AbortController();
        host._coverAbort = controller;
        const member = { host, job: host._coverJob, controller, key: batchKey(host), ...host._coverBatch };
        if (!first.has(member.key)) {
            first.set(member.key, member);
            member.pending = new Promise((resolve, reject) => {
                member.settle = resolve;
                member.fail = reject;
            });
            member.pending.catch(() => {});  // ждут его не всегда
            member.pending.batched = true;  // см. coverUrl
            coverUrls.set(member.key, member.pending);
        }
        controller.signal.addEventListener("abort", () => {
            if (members.every((m) => m.controller.signal.aborted)) batch.abort();
        });
        members.push(member);
    }
    const asked = [...first.values()];
    fetch("/api/covers", {
        method: "POST",
        headers: { ...headers(), "Content-Type": "application/json" },
        body: JSON.stringify({ items: asked.map(({ path, size }) => ({ path, size })) }),
        signal: batch.signal,
    })
        .then((r) => {
            free();
            if (!r.ok) throw new Error(`covers ${r.status}`);
            return r.arrayBuffer();
        })
        .then(unpackCovers)
        .catch(() => {
            const gone = members.every((m) => m.controller.signal.aborted);
            return asked.map(() => (gone ? "gone" : "later"));
        })
        .then((answers) => {
            clearTimeout(timer);
            free();
            const answer = new Map(asked.map((m, i) => [m.key, answers[i] || "later"]));
            for (const m of asked) settleBatched(m, answer.get(m.key));
            for (const m of members) finishBatched(m, answer.get(m.key));
            trimCovers();
        });
}

/* Тип картинки из заголовка — только один из этих: Blob с text/html или SVG,
 * открытый когда-нибудь ссылкой, выполнился бы как страница этого сайта. */
const COVER_TYPES = new Set(["image/jpeg", "image/png", "image/webp", "image/gif"]);

/* Ответ /api/covers: 4 байта длины заголовка, заголовок JSON, картинки подряд.
 * Каждая картинка — своя копия байтов, не срез общего Blob: срез держал бы в
 * памяти всю пачку, пока жива хоть одна её обложка. Длины сверяются с тем,
 * что пришло: обрезанный ответ давал обрезанные картинки, и строка до конца
 * сеанса показывала битую обложку. Не сходится — ошибка, пачка «позже». */
function unpackCovers(bytes) {
    const size = new DataView(bytes).getUint32(0);
    const { items } = JSON.parse(new TextDecoder().decode(bytes.slice(4, 4 + size)));
    let at = 4 + size;
    const answers = items.map((item) => {
        if (item.later) return "later";
        if (!item.length) return "missing";
        if (at + item.length > bytes.byteLength) throw new Error("covers: answer cut off");
        const type = COVER_TYPES.has(item.type) ? item.type : "image/jpeg";
        const picture = new Blob([bytes.slice(at, at + item.length)], { type });
        at += item.length;
        return picture;
    });
    if (at !== bytes.byteLength) throw new Error("covers: answer does not add up");
    return answers;
}

/* Ответ пачки — в coverUrls и тем, кто ждал обещание. «Позже», сбой или
 * отмена — для ждавших «не сделано» (AbortError): они спросят снова, а не
 * останутся с буквой. */
function settleBatched(member, answer) {
    const { key, pending } = member;
    let url = null;
    /* Пока шла пачка, обложку могли сбросить (новая загружена) — тогда
     * устаревший ответ в кэш не кладём, как и у одиночного запроса. */
    if (coverUrls.get(key) === pending) {
        coverUrls.delete(key);
        if (answer instanceof Blob) {
            url = URL.createObjectURL(answer);
            coverUrls.set(key, url);
        } else if (answer === "missing") {
            coverUrls.set(key, Date.now() + COVER_MISS_MS);
        }
    }
    if (answer instanceof Blob || answer === "missing") member.settle(url);
    else member.fail(new DOMException("covers: ask again", "AbortError"));
}

function finishBatched(member, answer) {
    const { host, job, controller } = member;
    if (host._coverAbort === controller) host._coverAbort = null;
    const later = answer === "later";
    if (later) host._coverSingle = true;
    if (later || answer === "gone" || controller.signal.aborted || host._coverJob !== job || !host.isConnected) {
        /* Не сделано: наблюдатель вернёт строку в очередь, если она на экране, —
         * «позже» уже по одной. */
        if (host.isConnected) {
            coverObserver.unobserve(host);
            coverObserver.observe(host);
        }
        return;
    }
    runCoverJob(host, job, false);
}

/* Индекс той, что видна на экране, — с конца очереди; видимых нет — последняя. */
function nextCoverIndex() {
    for (let i = coverWaiting.length - 1; i >= 0; i--) {
        if (coverWaiting[i]._coverOnScreen) return i;
    }
    return coverWaiting.length - 1;
}

/* В пачку — только размеры, что заготовлены заранее (thumbs.PREPARED): 600
 * почти всегда «позже», и пачка стоила бы ему лишнего круга. */
function loadTrackCover(host, path, size = THUMB_SMALL) {
    const batch = size <= THUMB_LARGE ? { path, size } : null;
    whenCoverVisible(host, (signal) => fetchTrackCover(host, path, size, signal), batch);
}

function fetchTrackCover(host, path, size, signal) {
    return coverUrl(`track:${size}:${path}`, "/api/cover?path=" + encodeURIComponent(path) + "&size=" + size, signal)
        .then(url => {
            if (!url) return true;
            const img = document.createElement("img");
            img.alt = "";
            img.decoding = "async";
            img.src = url;
            host.replaceChildren(img);
            return true;
        })
        .catch((error) => !(error && error.name === "AbortError"));  /* сбой — остаётся буква */
}

/* Фоновый опрос не должен стирать то, что человек только что открыл.
 *
 * Список перерисовывается целиком раз в несколько секунд. Если в этот момент
 * на экране развёрнут выбор подборки или подтверждение удаления, он просто
 * исчезал — со стороны это выглядит как «меню закрывается от любого вздоха,
 * от скролла, от движения мышки», хотя дело было не в мышке, а в таймере.
 */
function hasOpenChoice(id) {
    const box = document.getElementById(id);
    /* .row-menu — открытое «⋯»: перерисовка снесла бы его из-под руки. */
    /* Меню строки с 20.11 лежит в body — его ищем по кнопке, открывшей его. */
    return !!box && (!!box.querySelector(".confirm, .row-menu")
        || (typeof openMenu !== "undefined" && !!openMenu && box.contains(openMenu.button)));
}

async function library() {
    if (bootProbe) {
        bootProbe.calls += 1;
        probeMark("lib", true);
    }
    /* Открыт один альбом — фоновый опрос не должен смахивать его обратно в
     * сетку под руками. Выход из него — только кнопкой «Назад». */
    if (hasOpenChoice("library")) return probeSkip("open");
    const box = document.getElementById("library");
    const q = document.getElementById("librarySearch").value.trim();

    /* Списком треков хватает первых двухсот: дальше всё равно ищут поиском.
     * Альбомы так собрать нельзя — издание может начинаться на любой букве,
     * поэтому для группировки берём фонотеку целиком.
     *
     * Режим запоминается до запроса и сверяется после. Иначе так: фоновый
     * опрос уходит за двумя сотнями треков, пока открыт список; человек
     * жмёт «Альбомы»; ответ возвращается — и двести треков раскладываются
     * в альбомы вместо всей фонотеки. Получалось 25 изданий вместо 121, и
     * зависело это от того, попал ли клик между опросами. */
    const mode = libraryMode;
    const limit = mode === "tracks" ? libraryLimit : 5000;
    const ticket = ++libraryTicket;

    const url = "/api/library?limit=" + limit + "&sort=" + librarySort + "&q=" + encodeURIComponent(q);

    try {
        const asked = fetch(url, { headers: headers() });
        /* Список пуст — страница только открылась: пока идёт сеть, рисуем копию
         * с телефона, ответ сервера потом сверится с ней и заменит, если другой. */
        if (!box.childElementCount && !q) drawSavedLibrary(url, ticket, mode, limit);
        const r = await asked;
        /* Два запроса внахлёст (смена режима, потом переход) — время берём
         * у последнего: старый ответ всё равно выбросят. */
        const latest = () => bootProbe && ticket === libraryTicket;
        if (latest()) {
            probeMark("resp", true);
            const sent = Date.parse(r.headers.get("date") || "");
            if (sent) bootProbe.age = String(Math.max(0, Math.round((Date.now() - sent) / 1000)));
        }
        if (!r.ok) { libraryFailed(ticket, "Ошибка " + r.status); return probeSkip("http" + r.status); }
        const data = await r.json();
        if (latest()) {
            probeMark("json", true);
            Object.assign(bootProbe, { view: activeView, mode, rows: String(data.length) });
        }
        if (ticket !== libraryTicket || mode !== libraryMode) return probeSkip("stale");
        /* Пока ответ шёл, под строкой могли открыть вопрос («удалить?», «в
         * какую подборку?») — проверка в начале этого уже не видела. */
        if (hasOpenChoice("library")) return probeSkip("open");
        /* Опрос принёс то же самое — список не трогаем: перерисовка сбивала
         * прокрутку и открытые под строкой вопросы. */
        libraryAnsweredTicket = ticket;
        const signature = librarySignatureOf(data, mode, limit, q);
        const copyStamps = libraryCopyStamps;
        libraryCopyStamps = null;
        if (signature === librarySignature && box.childElementCount
            && (copyStamps === null || copyStamps === stampsOf(data))) {
            probeSkip(copyStamps === null ? "same" : "copy");
            return probeRowsPainted(box);
        }
        librarySignature = signature;
        drawLibrary(data, mode, limit, q);
    } catch (e) {
        // Same reasoning as tasks(): the next keystroke or poll retries.
        libraryFailed(ticket, e);
        probeSkip("err");
    }
}

/* Показать нечего, а ответа нет: пустой экран читался как «фонотека пуста».
 * Есть что показывать (прежний список, копия с телефона) — молчим. */
function libraryFailed(ticket, error) {
    const box = document.getElementById("library");
    if (ticket !== libraryTicket || box.childElementCount) return;
    const empty = document.getElementById("libraryEmpty");
    const again = document.createElement("button");
    again.type = "button";
    again.className = "ghost small-inline";
    again.textContent = "Повторить";
    again.onclick = () => library();
    empty.replaceChildren(`Фонотека не загрузилась. ${humanError(error)}. `, again);
    empty.hidden = false;
}

function librarySignatureOf(data, mode, limit, q) {
    return [mode, limit, q, data.length, ...data.map(t => t.path)].join("\n");
}

function stampsOf(data) {
    return data.map((t) => t.stamp || "").join("\n");
}

/* Копию последнего ответа хранит service worker (sw.js, хранилище API).
 * 25.10.2026 на айфоне строки ждали сеть ещё 1,2 с после открытия страницы,
 * а при плохой сети worker ждёт её до шести секунд и только потом отдаёт ту
 * же копию. Опоздала копия — сеть уже нарисовала своё — её выбрасываем.
 * Сеть ответила ошибкой — копия остаётся: без сети показать её и нужно. */

async function drawSavedLibrary(url, ticket, mode, limit) {
    let data = null;
    try {
        if (typeof caches === "undefined") return;
        const saved = await (await caches.open(API_CACHE)).match(url, { ignoreVary: true });
        if (saved) data = await saved.json();
    } catch (e) { return; }
    const box = document.getElementById("library");
    if (!Array.isArray(data) || !data.length) return;
    if (ticket !== libraryTicket || ticket === libraryAnsweredTicket || mode !== libraryMode
        || box.childElementCount || hasOpenChoice("library")) return;
    probeMark("saved");
    librarySignature = librarySignatureOf(data, mode, limit, "");
    libraryCopyStamps = stampsOf(data);
    try {
        drawLibrary(data, mode, limit, "", true);
    } catch (e) {
        librarySignature = "";  // ответ сети нарисует заново
        libraryCopyStamps = null;
    }
}

/* copy — рисуется копия с телефона: замер открытия (bootProbe) ждёт ответа
 * сети, он и закончит замер. */
function drawLibrary(data, mode, limit, q, copy = false) {
    const box = document.getElementById("library");
    const empty = document.getElementById("libraryEmpty");
    const count = document.getElementById("libraryCount");
    const note = document.getElementById("libraryModeNote");
    box.replaceChildren();
    empty.textContent = "Ничего не нашлось.";

    if (mode === "tracks") {
        if (note) note.textContent = q ? "" : libraryTotalNote();
        /* Число в поле — только при поиске: «200+» в пустом поле читалось
         * как «нашлось двести». */
        count.textContent = q && data.length ? String(data.length) + (data.length === limit ? "+" : "") : "";
        empty.hidden = data.length > 0;
        if (!data.length && q) showFilterEmpty(empty, q);
        /* Keep the rendered list around: playing one row queues the rest, so
         * "next" carries on down the screen instead of stopping at one track. */
        appendInChunks(box, data.map((t) => libraryRow(t, data)));
        /* Раньше список молча обрывался на двухсотом треке из тысячи с
         * лишним, и до остальных можно было добраться только поиском. */
        if (data.length === limit) {
            const more = document.createElement("button");
            more.className = "ghost block library-more";
            more.textContent = "Показать ещё " + LIBRARY_PAGE;
            more.onclick = async () => {
                libraryLimit += LIBRARY_PAGE;
                more.disabled = true;
                more.textContent = "Загружаю…";
                await library();
                /* Не перерисовалось (вопрос под строкой, сбой сети) — кнопка
                 * не должна застрять в «Загружаю…». */
                if (more.isConnected) {
                    more.disabled = false;
                    more.textContent = "Показать ещё " + LIBRARY_PAGE;
                }
            };
            box.appendChild(more);
        }
        markPlayingRow();
        markAppReady();
        if (!copy) probeRowsPainted(box);
        return;
    }

    /* Артисты — строками с круглой обложкой, альбомы — сеткой карточек
     * (views.js). Весь список нужен целиком: издание или артист могут
     * начинаться на любую букву. */
    if (mode === "artists") {
        const artists = renderArtistList(box, data);
        count.textContent = q && artists ? String(artists) : "";
        empty.hidden = artists > 0;
        if (note) note.textContent = plural(artists, "артист", "артиста", "артистов");
    } else {
        const albums = renderAlbumGrid(box, groupIntoAlbums(data));
        count.textContent = q && albums ? String(albums) : "";
        empty.hidden = albums > 0;
        if (note) note.textContent = plural(albums, "альбом", "альбома", "альбомов");
    }
    markPlayingRow();
    markAppReady();
    if (!copy) probeRowsPainted(box);
}

/* Строки фонотеки — пачками по пятьдесят. Пропускать раскладку и отрисовку
 * того, что за экраном (content-visibility), браузер умеет и построчно, но на
 * 1417 строках каждый кадр прокрутки на «телефоне» раскладывал въезжающие
 * строки по одной и следил за всеми: 250 задач дольше 50 мс на прокрутку всей
 * фонотеки. Пачками — 29 (замер 08.10.2026). Вид тот же: style.css, .row-chunk. */
const ROW_CHUNK = 50;

function appendInChunks(box, rows) {
    for (let i = 0; i < rows.length; i += ROW_CHUNK) {
        const chunk = document.createElement("div");
        chunk.className = "row-chunk";
        chunk.append(...rows.slice(i, i + ROW_CHUNK));
        box.appendChild(chunk);
    }
}

/* Имя исполнителя — ссылкой на его страницу (с 15.11.2026). Соавторов теги
 * склеивают через « • », и каждое имя ведёт на свою страницу. У трека со
 * стороны (его нет в фонотеке) страницы нет — там просто текст. Нажатие не
 * доходит до строки: она бы включила трек, а полоса плеера — раскрылась. */
function splitArtists(artist) {
    return String(artist || "").split(" • ").map((name) => name.trim()).filter(Boolean);
}

/* Палец (UX-аудит 19.11.2026, п. 1): имя — кнопка высотой 17 точек и в
 * треть строки, промах по строке уводил к артисту. На сенсорном экране имена
 * — простой текст: нажатие по строке включает трек, нажатие по мини-плееру
 * раскрывает его, а «К артисту» — в «⋯». */
const COARSE_POINTER = window.matchMedia("(pointer: coarse)");

function fillArtistLinks(box, artist, path) {
    box.replaceChildren();
    const names = splitArtists(artist);
    if (!names.length) return;
    if ((typeof path === "string" && path.startsWith("outside:")) || COARSE_POINTER.matches) {
        box.textContent = names.join(" • ");
        return;
    }
    names.forEach((name, i) => {
        if (i) box.appendChild(document.createTextNode(" • "));
        const link = document.createElement("button");
        link.type = "button";
        link.className = "artist-link";
        link.textContent = name;
        link.title = `Открыть исполнителя «${name}»`;
        link.onclick = (event) => {
            event.stopPropagation();
            goToArtist(name);
        };
        box.appendChild(link);
    });
}

function goToArtist(name) {
    if (typeof closeTrackMenu === "function") closeTrackMenu();
    if (typeof sheetOpen === "function" && sheetOpen()) collapsePlayer();
    openArtistPage(name);
}

function libraryRow(t, rows) {
    const card = document.createElement("div");
    card.className = "track";
    card.dataset.trackPath = t.path;
    card.track = t;

    const cover = document.createElement("div");
    cover.className = "cover";
    if (t.track) cover.textContent = String(t.track);
    /* Обложка была только у альбомов и подборок, а в списках стоял пустой
     * серый квадрат — шесть подряд на главной выглядели как незагрузившаяся
     * страница. Запрос дешёвый: обложки кэшируются на весь сеанс. */
    loadTrackCover(cover, t.path);

    const info = document.createElement("div");
    info.className = "track-info";

    const titleEl = document.createElement("div");
    titleEl.className = "track-title";
    titleEl.textContent = t.title;
    if (typeof loveMark === "function") loveMark(titleEl, t.path);
    info.appendChild(titleEl);

    if (t.artist) {
        const artistEl = document.createElement("div");
        artistEl.className = "track-artist";
        fillArtistLinks(artistEl, t.artist, t.path);
        info.appendChild(artistEl);
    }

    /* Вся строка, а не только текст: обложка и длительность тоже её часть
     * (аудит 19.11, п. 1). Меню строки стоит внутри неё — его нажатия не в счёт. */
    /* Что играет нажатие — card.play: полки на главной и строки поиска по
     * тексту ставят свою очередь, подменяя её (а не onclick у текста — тогда
     * сработали бы оба). */
    card.play = () => playFromLibrary(t, rows);
    card.onclick = (event) => {
        if (event.target instanceof Element && event.target.closest(".row-menu, button, input, a, form")) return;
        card.play();
    };
    /* С клавиатуры — как строки подборки и очереди: Enter включает. */
    card.setAttribute("role", "button");
    card.tabIndex = 0;
    card.onkeydown = (event) => {
        if (event.key !== "Enter" || event.target !== card) return;
        event.preventDefault();
        card.play();
    };

    /* Длительность — справа, как в списках Apple Music; на телефоне её
     * прячет CSS: там место — названию. */
    const time = document.createElement("span");
    time.className = "track-time";
    time.textContent = t.duration ? formatSeconds(t.duration) : "";

    /* Четыре значка подряд (играть, в подборку, теги, удалить) у каждой
     * строки — это ряд кнопок, умноженный на тысячу треков. Всё за одной «⋯»,
     * и у действий там названия словами — как у строк подборки. Играть можно
     * и нажатием на саму строку. */
    const more = smallButton("⋯", `Что сделать с треком «${t.title}»`, (event) => {
        event.stopPropagation();
        openLibraryMenu(more, card, t, rows);
    });
    more.setAttribute("aria-haspopup", "menu");
    more.setAttribute("aria-expanded", "false");

    card.append(cover, info, time, more);
    return card;
}

/* Меню строки фонотеки. Открытое меню одно на всю страницу — то же, что у
 * строк подборки (openMenu, closeTrackMenu в player.js). */
function openLibraryMenu(button, card, t, rows) {
    const wasMine = openMenu && openMenu.button === button;
    closeTrackMenu();
    if (wasMine) return;  // повторное нажатие закрывает

    const menu = document.createElement("div");
    menu.className = "row-menu";
    menu.setAttribute("role", "menu");
    const item = (label, onClick) => {
        const b = document.createElement("button");
        b.className = "row-menu-item";
        b.setAttribute("role", "menuitem");
        b.textContent = label;
        /* Строку пересобрали, пока меню было открыто: форма встала бы в
         * оторванную от страницы строку, невидимо. Тогда только закрыть. */
        b.onclick = () => { const live = card.isConnected; closeTrackMenu(); if (live) onClick(); };
        menu.appendChild(b);
        return b;
    };
    item("Играть", () => (card.play ? card.play() : playFromLibrary(t, rows)));
    item("Играть следующим", () => enqueue([t], "next"));
    item("В очередь", () => enqueue([t], "queue"));
    if (favouritePaths) item(isFavourite(t) ? "Убрать из любимого" : "В любимое", () => toggleFavourite(t));
    item("Радио", () => startRadio({ path: t.path }, t));
    item("В подборку…", () => askAddToPlaylist(card, t));
    const names = splitArtists(t.artist).slice(0, 3);
    if (fingerMenus() && names.length > 1) {
        const artists = names.map((name) => item(`К артисту «${name}»`, () => goToArtist(name)));
        artists.forEach((b) => b.remove());
        menu.appendChild(menuGroup(menu, button, "К артисту…", artists));
    } else names.forEach((name) => item(`К артисту «${name}»`, () => goToArtist(name)));
    if (t.album) item("К альбому", () => goToAlbumOf(t));
    item("Изменить теги…", () => askEdit(card, t, rows));
    /* Не только из подборки и плеера (просьба 22.11.2026). */
    item("Заменить по ссылке…", () => askForReplacement(button, -1, { entry: t }));
    if (canUndoReplacement(t)) item("Откатить замену", () => askUndoReplacement(t));
    item("Запикано — найти чистую", () => askCleanVersion(t));
    const line = document.createElement("div");
    line.className = "row-menu-line";
    menu.appendChild(line);
    item("Удалить…", () => askRemove(card, t)).classList.add("is-danger");

    placeMenuBy(menu, button);
    button.setAttribute("aria-expanded", "true");
    openMenu = { menu, button };
    document.addEventListener("keydown", menuKeydown, true);
    document.addEventListener("pointerdown", menuPointerDown, true);
    menu.querySelector(".row-menu-item").focus();
}

/* Правка тегов — на месте строки, как и удаление. Исполнители через «;»:
 * запятая встречается в самих именах («Tyler, The Creator»). Файл не
 * переезжает: альбомы собираются по тегам, а не по папкам. */
function askEdit(card, t, rows) {
    const form = document.createElement("form");
    form.className = "confirm edit-tags";

    const head = document.createElement("h3");
    head.textContent = "Теги трека";

    const field = (label, value) => {
        const wrap = document.createElement("label");
        wrap.className = "field";
        const caption = document.createElement("span");
        caption.textContent = label;
        const input = document.createElement("input");
        input.value = value || "";
        input.spellcheck = false;
        wrap.append(caption, input);
        return { wrap, input };
    };
    const title = field("Название", t.title);
    const artists = field("Исполнители (через ;)", (t.artist || "").split(" \u2022 ").join("; "));
    const album = field("Альбом", t.album);

    const refetch = document.createElement("label");
    refetch.className = "check";
    const refetchBox = document.createElement("input");
    refetchBox.type = "checkbox";
    refetch.append(refetchBox, document.createTextNode(" Найти обложку заново"));

    const note = document.createElement("p");
    note.className = "muted";
    if (isWebLink(t.source)) {
        const link = document.createElement("a");
        link.href = t.source;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.textContent = "Открыть источник";
        note.appendChild(link);
    }

    const row = document.createElement("div");
    row.className = "row";
    const cancel = document.createElement("button");
    cancel.type = "button";
    cancel.className = "ghost grow";
    cancel.textContent = "Отмена";
    cancel.onclick = () => form.replaceWith(card);
    const save = document.createElement("button");
    save.type = "submit";
    save.className = "primary grow";
    save.textContent = "Сохранить";
    row.append(cancel, save);

    form.onsubmit = async (event) => {
        event.preventDefault();
        save.disabled = cancel.disabled = true;
        save.textContent = "Сохраняю…";
        const body = {
            path: t.path,
            title: title.input.value,
            artists: artists.input.value.split(";").map(s => s.trim()).filter(Boolean),
            album: album.input.value,
            refetch_cover: refetchBox.checked,
        };
        try {
            const r = await fetch("/api/track", {
                method: "PATCH",
                headers: { ...headers(), "Content-Type": "application/json" },
                body: JSON.stringify(body),
            });
            const data = await r.json().catch(() => ({}));
            if (!r.ok) throw new Error(data.detail || ("Не удалось сохранить: " + r.status));
            if (body.refetch_cover && data.cover !== "not found") await refreshTrackCover(t.path);
            const updated = { ...t, ...data };
            retagQueue(updated);
            labChanged(t.path, updated);
            const index = rows.indexOf(t);
            if (index >= 0) rows[index] = updated;
            form.replaceWith(card.again ? card.again(updated) : libraryRow(updated, rows));
            if (data.cover === "not found" && typeof setPlayerNote === "function") {
                setPlayerNote("Новая обложка не нашлась — оставлена прежняя");
            }
        } catch (e) {
            note.textContent = humanError(e);
            save.disabled = cancel.disabled = false;
            save.textContent = "Сохранить";
        }
    };

    form.append(head, title.wrap, artists.wrap, album.wrap, refetch, note, row);
    card.replaceWith(form);
    title.input.focus();
}

/* Deleting is the one destructive thing this panel does, so it confirms in
 * place rather than through a browser dialog - a native confirm() on iOS is
 * easy to dismiss by accident and says nothing about where the file goes. */
function askRemove(card, t) {
    const box = document.createElement("div");
    box.className = "confirm";

    const head = document.createElement("h3");
    head.textContent = "Удалить «" + t.title + "»?";

    const note = document.createElement("p");
    note.textContent = "Файл переедет в корзину на ноутбуке, а не сотрётся. Кнопки «вернуть» нет: достать можно только из папки trash.";

    const row = document.createElement("div");
    row.className = "row";

    const cancel = document.createElement("button");
    cancel.className = "ghost grow";
    cancel.textContent = "Отмена";
    cancel.onclick = () => box.replaceWith(card);

    const confirm = document.createElement("button");
    confirm.className = "danger grow";
    confirm.textContent = "Удалить";
    confirm.onclick = async () => {
        confirm.disabled = true;
        cancel.disabled = true;
        confirm.textContent = "Удаляю…";
        const failure = await removeTrack(t);
        if (failure) {
            note.textContent = failure;
            confirm.disabled = false;
            cancel.disabled = false;
            confirm.textContent = "Повторить";
            return;
        }
        box.remove();
    };

    row.append(cancel, confirm);
    box.append(head, note, row);
    card.replaceWith(box);
}

/** Returns null on success, or a message to show in the confirm box. */
async function removeTrack(t) {
    try {
        const r = await fetch("/api/library", {
            method: "DELETE",
            headers: { ...headers(), "Content-Type": "application/json" },
            body: JSON.stringify({ path: t.path }),
        });
        if (r.ok) { labChanged(t.path); return null; }
        const err = await r.json().catch(() => ({}));
        return err.detail || ("Не удалось удалить: " + r.status);
    } catch (e) {
        return "Не удалось удалить: " + humanError(e);
    }
}

/* Свой крестик «Стереть» в полях поиска. Системный айфон показывает, только
 * пока открыта клавиатура: закрыл её — и стереть набранное нечем, кроме как
 * снова открыть и держать «удалить» (тест 24.10). Виден, пока в поле есть
 * текст (style.css, :placeholder-shown). Стирает так же, как набор, —
 * событием input, и поиск обновляется сам. */
document.addEventListener("click", (event) => {
    const clear = event.target instanceof Element && event.target.closest(".search-clear");
    if (!clear) return;
    const field = clear.parentElement && clear.parentElement.querySelector("input");
    if (!field) return;
    field.value = "";
    field.dispatchEvent(new Event("input", { bubbles: true }));
    /* Стёрли с клавиатуры (Enter, detail 0) — фокус в поле, а не в пустоту:
     * кнопка после этого прячется. Пальцем — нет: открылась бы клавиатура. */
    if (event.detail === 0) field.focus();
});

/* ---------------- Клавиатура телефона ----------------
 *
 * Айфон поднимает над клавиатурой всё, что прижато к низу окна: мини-плеер и
 * вкладки всплывали посреди списка и закрывали поле в окошке «Заменить по
 * ссылке» (тест 24.10). В родных приложениях клавиатура их просто накрывает —
 * здесь их прячем, пока она открыта. Открыта — значит, видимая часть окна
 * заметно ниже самого окна, страница не увеличена щипком (он тоже уменьшает
 * видимую часть) и фокус в поле ввода. */
const KEYBOARD_MIN_PX = 120;

function isTextField(node) {
    if (!node) return false;
    if (node.tagName === "TEXTAREA" || node.isContentEditable) return true;
    return node.tagName === "INPUT"
        && !["button", "checkbox", "radio", "range", "file", "submit", "reset", "color"].includes(node.type);
}

function keyboardOpen(viewportHeight, windowHeight, focused, scale = 1) {
    return Math.abs(scale - 1) < 0.01 && windowHeight - viewportHeight > KEYBOARD_MIN_PX && isTextField(focused);
}

function refreshKeyboardState() {
    const view = window.visualViewport;
    if (!view) return;
    document.documentElement.classList.toggle("keyboard-open",
        keyboardOpen(view.height, window.innerHeight, document.activeElement, view.scale || 1));
}

function watchKeyboard() {
    const view = window.visualViewport;
    if (!view) return;
    view.addEventListener("resize", refreshKeyboardState);
    document.addEventListener("focusin", refreshKeyboardState);
    /* После focusout фокус ещё на старом поле — смотреть на следующем шаге. */
    document.addEventListener("focusout", () => setTimeout(refreshKeyboardState, 0));
}

/* ---------------- Boot ---------------- */

/* Both scripts are at the end of the body, so this fires once player.js has
 * run. It has to: refresh() reaches into playlists(), which lives there, and
 * calling it a moment too early throws before the polling timer is ever set --
 * leaving a page that renders once and then never updates again. */
document.addEventListener("DOMContentLoaded", () => {
    probeMark("dom");
    document.querySelector(".app").dataset.view = activeView;
    applyLoginState();
    watchKeyboard();
    /* restoreView сам переключает экран, а переключение само обновляет. */
    if (!restoreView()) refresh(true);
    setInterval(refresh, POLL_MS);
});

/* Экран, открытый до перезагрузки. Подборка — по имени: её могли удалить или
 * переименовать, тогда просто остаёмся на главной. Текст песни без музыки
 * пуст — туда не возвращаем. */
function restoreView() {
    let view = null;
    let playlist = null;
    try {
        view = localStorage.getItem(VIEW_KEY);
        playlist = localStorage.getItem(PLAYLIST_KEY);
    } catch (e) { return false; }
    /* Страница артиста, альбома, настроения после перезагрузки не знает,
     * чья она, — открываем фонотеку (в том же режиме) или главную. */
    if (view === "viewArtist" || view === "viewAlbum") view = "viewLibrary";
    if (view === "viewMood") view = "viewHome";
    if (!view || !VIEW_TITLES[view] || view === "viewLyrics" || view === activeView) return false;
    if (view === "viewPlaylist") {
        if (!playlist || !token()) return false;
        if (typeof openPlaylistAtBoot === "function") openPlaylistAtBoot(playlist);
        else openPlaylist(playlist);
        return false;  // пока подборка грузится, остальное обновим как обычно
    }
    switchView(view);
    return true;
}


/* ---------------- Playlist links ---------------- */

/* Текст итога или хода импорта; один для опроса и для старого синхронного
 * ответа (альбом Deezer приходит сразу готовым). */
function playlistImportText(data) {
    const parts = [];
    if (data.state === "running") {
        parts.push(data.stage === "reading" ? "Читаю плейлист…"
            : `Обработано ${data.done} из ${data.read}, в очередь ${data.queued}`);
    } else {
        parts.push(`Прочитано ${data.read}, в очередь ${data.queued}`);
    }
    if (data.already) parts.push(`уже было ${data.already}`);
    if (data.unmatched && data.unmatched.length) {
        /* Not silently dropped: a track that could not be matched is
         * named, because the alternative is discovering the gap months
         * later with no way to tell what is missing. */
        parts.push(`не нашлось ${data.unmatched.length}: ` +
            data.unmatched.slice(0, 3).map(t => `${t.artist} — ${t.title}`).join("; ") +
            (data.unmatched.length > 3 ? " и другие" : ""));
    }
    if (data.state === "error") parts.push("не вышло: " + (data.error ? humanError(data.error).replace(/^[А-ЯЁ]/, c => c.toLowerCase()) : "ошибка"));
    if (data.note) parts.push(data.note);
    return parts.join(". ");
}

/* Импорт идёт на сервере в фоне: ответ POST — номер задания, ход и итог
 * спрашиваем по нему. 404 — служба перезапускалась и задание потеряла;
 * что успело встать в очередь, осталось в ней. */
async function followPlaylistImport(job, result) {
    let failures = 0;
    for (;;) {
        await new Promise(resolve => setTimeout(resolve, 1500));
        try {
            const r = await fetch("/api/import-playlist/" + encodeURIComponent(job), { headers: headers() });
            const data = await r.json().catch(() => ({}));
            if (r.status === 404) { result.textContent = humanError(data.detail || "Импорт прерван"); return; }
            if (!r.ok) throw new Error(data.detail || ("Ошибка " + r.status));
            failures = 0;
            result.textContent = playlistImportText(data);
            tasks();
            if (data.state !== "running") return;
        } catch (e) {
            /* Связь могла моргнуть; импорт на сервере идёт и без страницы. */
            if (++failures >= 5) {
                result.textContent = "Нет связи со службой: " + humanError(e) + ". Импорт на сервере продолжается.";
                return;
            }
        }
    }
}

async function importPlaylists(links, result) {
    for (const url of links) {
        result.textContent = "Читаю плейлист…";
        try {
            const r = await fetch("/api/import-playlist", {
                method: "POST",
                headers: { ...headers(), "Content-Type": "application/json" },
                body: JSON.stringify({ url }),
            });
            const data = await r.json().catch(() => ({}));
            if (!r.ok) { result.textContent = humanError(data.detail || ("Ошибка " + r.status)); continue; }
            if (data.job) await followPlaylistImport(data.job, result);
            else result.textContent = playlistImportText(data);
        } catch (e) {
            result.textContent = humanError(e);
        }
    }
    tasks();
}

/* ---------------- Albums ---------------- */

/* Альбом по названию: список найденного в Deezer, скачивается выбранный.
 * Сразу качать первый найденный опасно — у альбома бывают переиздания,
 * концертные версии и одноимённые синглы. */
async function runAlbumSearch() {
    const query = document.getElementById("searchQuery").value.trim();
    const note = document.getElementById("searchNote");
    const box = document.getElementById("searchResults");
    const ticket = ++searchTicket;
    box.replaceChildren();
    if (!query) { note.textContent = "Введи исполнителя и альбом"; return; }
    note.textContent = "Ищу альбомы…";
    try {
        const r = await fetch("/api/albums/search?q=" + encodeURIComponent(query), { headers: headers() });
        const albums = await jsonOf(r);
        if (ticket !== searchTicket) return;
        if (!r.ok) { note.textContent = humanError(albums.detail || ("Ошибка " + r.status)); return; }
        note.textContent = albums.length ? "" : "Альбомов не нашлось";
        for (const album of albums) box.appendChild(albumRow(album, note));
    } catch (e) {
        if (ticket === searchTicket) note.textContent = humanError(e);
    }
}

const RELEASE_KINDS = { album: "альбом", ep: "EP", single: "сингл", compile: "сборник" };

function albumRow(album, note) {
    const card = document.createElement("div");
    card.className = "track";
    const cover = document.createElement("div");
    cover.className = "cover";
    if (album.cover) {
        const img = document.createElement("img");
        img.src = album.cover;  // Deezer CDN, публичная картинка
        img.alt = "";
        img.loading = "lazy";
        cover.appendChild(img);
    }
    const info = document.createElement("div");
    info.className = "track-info";
    const title = document.createElement("div");
    title.className = "track-title";
    title.textContent = album.title;
    const artist = document.createElement("div");
    artist.className = "track-artist";
    artist.textContent = album.artist;
    const facts = document.createElement("div");
    facts.className = "track-album";
    facts.textContent = [RELEASE_KINDS[album.type] || album.type, album.tracks ? plural(album.tracks, "трек", "трека", "треков") : null].filter(Boolean).join(" · ");
    info.append(title, artist, facts);
    const take = document.createElement("button");
    take.className = "ghost";
    take.textContent = "Скачать альбом";
    take.onclick = async () => {
        take.disabled = true;
        note.textContent = `Ищу треки «${album.title}» на YouTube…`;
        try {
            const r = await fetch("/api/import-album", {
                method: "POST",
                headers: { ...headers(), "Content-Type": "application/json" },
                body: JSON.stringify({ id: album.id }),
            });
            const data = await r.json().catch(() => ({}));
            if (!r.ok) throw new Error(data.detail || ("Ошибка " + r.status));
            await followPlaylistImport(data.job, note);
        } catch (e) {
            note.textContent = humanError(e);
            take.disabled = false;
        }
    };
    card.append(cover, info, take);
    return card;
}

/* ---------------- Артист целиком ----------------
 *
 * Найти артиста в Deezer (с фото — не спутать с тёзкой), открыть его
 * альбомы, EP и синглы списком с галочками и скачать отмеченное. Версии
 * (ремиксы, sped up, концертные) служба в список не кладёт, что уже есть в
 * фонотеке — помечено и не отмечается. Поиск каждого трека на YouTube идёт
 * на сервере в фоне, по одному: страницу можно закрыть. */
let artistTicket = 0;

function artistBox() { return document.getElementById("artistResults"); }
function artistSay(text) { document.getElementById("artistNote").textContent = text; }

async function runArtistSearch() {
    const query = document.getElementById("artistQuery").value.trim();
    const ticket = ++artistTicket;
    artistBox().replaceChildren();
    if (!query) { artistSay("Введи имя артиста"); return; }
    artistSay("Ищу артиста…");
    try {
        const r = await fetch("/api/artists/search?q=" + encodeURIComponent(query), { headers: headers() });
        const found = await jsonOf(r);
        if (ticket !== artistTicket) return;
        if (!r.ok) { artistSay(humanError(found.detail || ("Ошибка " + r.status))); return; }
        artistSay(found.length ? "Какой из них?" : "Такого артиста Deezer не знает");
        for (const artist of found) artistBox().appendChild(artistChoiceRow(artist));
    } catch (e) {
        if (ticket === artistTicket) artistSay(humanError(e));
    }
}

function artistChoiceRow(artist) {
    const row = document.createElement("button");
    row.type = "button";
    row.className = "disco-choice";
    const pic = document.createElement("span");
    pic.className = "disco-pic";
    if (artist.picture) {
        const img = document.createElement("img");
        img.src = artist.picture;  // Deezer CDN, публичная картинка
        img.alt = "";
        img.loading = "lazy";
        pic.appendChild(img);
    }
    const text = document.createElement("span");
    text.className = "disco-choice-text";
    const name = document.createElement("b");
    name.textContent = artist.name;
    const facts = document.createElement("small");
    facts.textContent = [plural(artist.fans || 0, "слушатель", "слушателя", "слушателей"),
        artist.albums ? plural(artist.albums, "релиз", "релиза", "релизов") : null].filter(Boolean).join(" · ");
    text.append(name, facts);
    row.append(pic, text);
    row.onclick = () => openDiscography(artist.id, artist.name);
    return row;
}

/* С чужой страницы (артист фонотеки → «Скачать недостающее»): сразу его
 * дискография, если Deezer знает его под тем же именем; иначе — выбор. */
async function downloadArtistFromLibrary(name) {
    switchView("viewAdd");
    document.getElementById("artistQuery").value = name;
    document.getElementById("artistImport").scrollIntoView({ block: "start" });
    const ticket = ++artistTicket;
    artistBox().replaceChildren();
    artistSay("Ищу артиста…");
    try {
        const r = await fetch("/api/artists/find?name=" + encodeURIComponent(name), { headers: headers() });
        const data = await jsonOf(r);
        if (ticket !== artistTicket) return;
        if (r.ok && data.artist) { openDiscography(data.artist.id, data.artist.name); return; }
    } catch (e) { /* дальше — обычный поиск */ }
    if (ticket === artistTicket) runArtistSearch();
}

async function openDiscography(id, name) {
    const ticket = ++artistTicket;
    artistBox().replaceChildren();
    artistSay(`Собираю дискографию «${name}»… У плодовитых это до полуминуты.`);
    let data;
    try {
        const r = await fetch("/api/artists/" + encodeURIComponent(id) + "/discography", { headers: headers() });
        data = await jsonOf(r);
        if (ticket !== artistTicket) return;
        if (!r.ok) { artistSay(humanError(data.detail || ("Ошибка " + r.status))); return; }
    } catch (e) {
        if (ticket === artistTicket) artistSay(humanError(e));
        return;
    }
    renderDiscography(data);
}

function renderDiscography(data) {
    const box = artistBox();
    const all = [];
    const list = document.createElement("div");
    list.className = "disco";
    const footer = document.createElement("div");
    footer.className = "disco-actions";
    const take = document.createElement("button");
    take.className = "primary grow";
    const update = () => {
        const n = all.filter(x => x.box.checked).length;
        take.textContent = n ? `Скачать ${plural(n, "трек", "трека", "треков")}` : "Отметь, что скачать";
        take.disabled = !n;
        for (const sync of releaseSyncs) sync();
    };
    const releaseSyncs = [];

    for (const release of data.releases) {
        const section = document.createElement("section");
        section.className = "disco-release";
        const head = document.createElement("label");
        head.className = "disco-release-head";
        const whole = document.createElement("input");
        whole.type = "checkbox";
        const cover = document.createElement("span");
        cover.className = "disco-pic is-square";
        if (release.cover) {
            const img = document.createElement("img");
            img.src = release.cover;  // Deezer CDN
            img.alt = "";
            img.loading = "lazy";
            cover.appendChild(img);
        }
        const text = document.createElement("span");
        text.className = "disco-choice-text";
        const title = document.createElement("b");
        title.textContent = release.title;
        const facts = document.createElement("small");
        facts.textContent = [RELEASE_KINDS[release.kind] || release.kind, release.year]
            .filter(Boolean).join(" · ");
        text.append(title, facts);
        head.append(whole, cover, text);
        section.appendChild(head);

        const mine = [];
        for (const track of release.tracks) {
            const line = document.createElement("label");
            line.className = "disco-track" + (track.have ? " is-have" : "");
            const tick = document.createElement("input");
            tick.type = "checkbox";
            tick.disabled = track.have;
            const name = document.createElement("span");
            name.className = "disco-track-title";
            name.textContent = track.title;
            line.append(tick, name);
            /* Трек с его релиза, но другого артиста — подписать, кто это. */
            if (track.artist && track.artist !== data.artist.name) {
                const who = document.createElement("small");
                who.className = "disco-track-artist";
                who.textContent = track.artist;
                line.appendChild(who);
            }
            if (track.have) {
                const mark = document.createElement("small");
                mark.textContent = "есть";
                line.appendChild(mark);
            } else {
                const item = { box: tick, track: { ...track, album: release.id } };
                all.push(item);
                mine.push(item);
                tick.onchange = update;
            }
            section.appendChild(line);
        }
        whole.disabled = !mine.length;
        whole.onchange = () => { for (const x of mine) x.box.checked = whole.checked; update(); };
        releaseSyncs.push(() => {
            const on = mine.filter(x => x.box.checked).length;
            whole.checked = mine.length > 0 && on === mine.length;
            whole.indeterminate = on > 0 && on < mine.length;
        });
        list.appendChild(section);
    }

    const tracks = data.releases.reduce((n, r) => n + r.tracks.length, 0);
    const have = tracks - all.length;
    const parts = [`${data.artist.name}: ${plural(tracks, "трек", "трека", "треков")}`];
    if (have) parts.push(`${have} уже есть`);
    if (data.hidden) parts.push(`скрыто версий и повторов: ${data.hidden}`);
    if (data.hidden_releases) parts.push(`релизов-версий: ${data.hidden_releases}`);
    /* Ноль треков — скорее всего, нашёлся не тот артист (опечатка: «Михал
     * круг» → «Mikhail Krug: 0 треков», тест на айфоне 24.10). */
    if (!tracks && !data.hidden && !data.hidden_releases) artistSay(`Не нашёл треков: в Deezer у «${data.artist.name}» их нет. Проверь, так ли написано имя.`);
    else artistSay(parts.join(", ") + (all.length ? "" : ". Скачивать нечего."));

    const pickAll = document.createElement("button");
    pickAll.className = "ghost";
    pickAll.textContent = "Отметить все";
    pickAll.onclick = () => { for (const x of all) x.box.checked = true; update(); };
    const pickNone = document.createElement("button");
    pickNone.className = "ghost";
    pickNone.textContent = "Снять все";
    pickNone.onclick = () => { for (const x of all) x.box.checked = false; update(); };
    const picks = document.createElement("div");
    picks.className = "row";
    picks.append(pickAll, pickNone);

    take.onclick = async () => {
        const chosen = all.filter(x => x.box.checked).map(x => x.track);
        take.disabled = true;
        const ticket = artistTicket;
        try {
            const r = await fetch("/api/artists/import", {
                method: "POST",
                headers: { ...headers(), "Content-Type": "application/json" },
                body: JSON.stringify({ tracks: chosen }),
            });
            const body = await r.json().catch(() => ({}));
            if (!r.ok) throw new Error(typeof body.detail === "string" ? body.detail : ("Ошибка " + r.status));
            showArtistImport(body);
            /* Пока шёл ответ, могли начать новый поиск — его не стираем. */
            if (ticket !== artistTicket) return;
            artistBox().replaceChildren();
            artistSay(`${plural(chosen.length, "трек", "трека", "треков")} ждут поиска на YouTube — по одному, в фоне. Страницу можно закрыть.`);
        } catch (e) {
            artistSay(humanError(e));
            take.disabled = false;
        }
    };
    footer.appendChild(take);
    if (all.length) box.append(picks, list, footer); else box.append(list);
    update();
}

/* Ход фоновой загрузки — пока на экране «Добавить» и есть что показать. */
async function artistImportStatus() {
    try {
        const r = await fetch("/api/artists/import", { headers: headers() });
        if (r.ok) showArtistImport(await r.json());
    } catch (e) { /* покажем в следующий раз */ }
}

let artistImportShown = "";

function showArtistImport(st) {
    const box = document.getElementById("artistImportStatus");
    if (!box) return;
    /* Опрос раз в несколько секунд: без перемен не перерисовываем — иначе
     * нажатие на кнопку здесь могло пропасть в момент перерисовки. */
    const signature = JSON.stringify(st);
    if (signature === artistImportShown) return;
    artistImportShown = signature;
    box.hidden = !st.total;
    if (!st.total) { box.replaceChildren(); return; }
    const done = st.total - st.wait;
    const line = document.createElement("p");
    line.className = "disco-status-line";
    line.textContent = (st.wait ? `Ищу на YouTube: ${done} из ${st.total}` : `Готово: ${st.total}`)
        + ` · поставлено в загрузку ${st.queued}` + (st.had ? ` · уже были ${st.had}` : "")
        + (st.missed ? ` · не нашлось ${st.missed}` : "");
    const parts = [line];
    if (st.failing) {
        const failing = document.createElement("p");
        failing.className = "note";
        failing.textContent = `Поиск не удался у ${st.failing} — повторю через несколько минут`
            + (st.last_error ? ` (${st.last_error})` : "") + ".";
        parts.push(failing);
    }
    if (st.missed_tracks && st.missed_tracks.length) {
        const missed = document.createElement("p");
        missed.className = "note";
        missed.textContent = "Не нашлось той же записи: "
            + st.missed_tracks.slice(0, 8).map(t => t.title).join("; ")
            + (st.missed_tracks.length > 8 ? ` и ещё ${st.missed_tracks.length - 8}` : "")
            + ". Их можно поискать по названию выше.";
        parts.push(missed);
    }
    const action = (label, query) => {
        const b = document.createElement("button");
        b.className = "ghost small";
        b.textContent = label;
        b.onclick = async () => {
            b.disabled = true;
            try {
                const r = await fetch("/api/artists/import" + query, { method: "DELETE", headers: headers() });
                if (r.ok) showArtistImport(await r.json());
            } catch (e) {
                b.disabled = false;
            }
        };
        return b;
    };
    const row = document.createElement("div");
    row.className = "row";
    if (st.wait) row.appendChild(action("Отменить оставшиеся", "?waiting=true"));
    if (done) row.appendChild(action("Убрать итог", ""));
    parts.push(row);
    box.replaceChildren(...parts);
}

/* ---------------- Search ---------------- */

/* Как у фонотеки: второй поиск, начатый раньше ответа на первый, не должен
 * быть перезаписан этим первым ответом. */
let searchTicket = 0;

async function runSearch() {
    const query = document.getElementById("searchQuery").value.trim();
    const note = document.getElementById("searchNote");
    const box = document.getElementById("searchResults");
    const ticket = ++searchTicket;
    box.replaceChildren();
    if (!query) { note.textContent = ""; return; }

    note.textContent = "Ищу…";
    try {
        const r = await fetch("/api/search?q=" + encodeURIComponent(query), { headers: headers() });
        const data = await jsonOf(r);
        if (ticket !== searchTicket) return;
        if (!r.ok) { note.textContent = humanError(data.detail || ("Ошибка " + r.status)); return; }
        note.textContent = data.results.length ? "" : "Ничего не нашлось.";
        for (const item of data.results) box.appendChild(searchRow(item));
    } catch (e) {
        if (ticket === searchTicket) note.textContent = humanError(e);
    }
}

/* The choice is deliberately the user's: two uploads of one song differ in
 * length and in channel, and picking automatically is what filled the library
 * with live versions the last time. */
function searchRow(item) {
    if (item.have && item.have.path) return ownedRow(item.have, item);
    const row = document.createElement("div");
    row.className = "track";

    const info = document.createElement("div");
    info.className = "track-info";
    const title = document.createElement("div");
    title.className = "track-title";
    title.textContent = item.title;
    const meta = document.createElement("div");
    meta.className = "result-meta";
    meta.textContent = [item.channel, item.duration ? formatTime(item.duration) : null]
        .filter(Boolean).join(" · ");
    const why = document.createElement("div");
    why.className = "track-album track-why";
    why.setAttribute("role", "status");
    info.append(title, meta, why);

    const add = document.createElement("button");
    add.className = "ghost";
    const show = (label, disabled, reason = "") => {
        add.textContent = label;
        add.disabled = disabled;
        if (why.textContent !== reason) why.textContent = reason;  // вслух — один раз
    };
    row.watched = Boolean(item.active);  // следить за загрузкой (paintSearchTasks)
    if (item.have) show("Уже есть", true);  // файл есть, а строки фонотеки нет
    else if (item.active) show("Качается", true);
    else show("Добавить", false);
    add.onclick = async () => {
        const focused = document.activeElement === add;
        show("…", true);
        try {
            const r = await fetch("/api/add", {
                method: "POST",
                headers: { ...headers(), "Content-Type": "application/json" },
                body: JSON.stringify({ links: [item.url] }),
            });
            const data = await r.json().catch(() => ({}));
            if (!r.ok) throw new Error(data.detail || ("Ошибка " + r.status));
            /* «В очереди» — только если правда поставлено. До 30.12.2026 так
             * отвечала любая: «Бла бла бла» нажимали четыре раза за три дня, а
             * трек давно лежал в фонотеке, и в загрузках не появлялось ничего. */
            const skipped = (data.skipped || [])[0];
            row.watched = !skipped || skipped.why === "active";
            if (!skipped) show("В очереди", true);
            else if (skipped.why === "active") show("Качается", true);
            else if (skipped.track) {
                const here = ownedRow(skipped.track, item);
                row.replaceWith(here);
                if (focused) here.focus();
            } else show("Уже есть", true);
        } catch (e) {
            /* Не вышло — пусть можно нажать ещё раз, а не застрять. */
            show("Ещё раз", false, humanError(e));
        }
        tasks();
    };
    row.dataset.url = item.url;
    row.paintTask = (task) => {
        if (task.status === "error") show("Ещё раз", false, humanError(task.error || "Не скачалось"));
        else if (task.status === "done" && !task.gone) {
            show("Готово", true);
            showAdded(row, task, item);
        } else if (task.status === "done") show("Добавить", false);
        else show(SEARCH_TASK_LABEL[task.status] || "В очереди", true);
    };

    row.append(info, add);
    return row;
}

const SEARCH_TASK_LABEL = { queued: "В очереди", downloading: "Качаю…", tagging: "Теги…" };

/* Найденное, что уже лежит в фонотеке: сама её строка — играет по нажатию, а в
 * «⋯» есть «В подборку». Своего названия у ролика нет — оно в подписи. */
function ownedRow(track, item, words = "Уже в фонотеке") {
    const row = libraryRow(track, [track]);
    /* Очередь — что на экране сейчас и в том же порядке: одно докачалось, пока
     * смотрели, другое удалили. */
    row.play = () => {
        const here = new Map();
        for (const found of document.querySelectorAll("#searchResults > .track")) {
            if (found.track && !here.has(found.track.path)) here.set(found.track.path, found.track);
        }
        playFromLibrary(track, [...here.values()]);
    };
    row.again = (updated) => ownedRow(updated, item, words);  // после правки тегов
    const note = document.createElement("div");
    note.className = "result-meta owned-note";
    note.textContent = words + (item.title && item.title !== track.title ? ` · на YouTube «${item.title}»` : "");
    row.querySelector(".track-info").appendChild(note);
    return row;
}

/* Скачалось — на месте найденного встаёт сам трек: послушать можно сразу. */
async function showAdded(row, task, item) {
    if (row.added || !task.result_path) return;
    row.added = true;
    try {
        const r = await fetch("/api/track?path=" + encodeURIComponent(task.result_path), { headers: headers() });
        if (!r.ok) throw new Error(String(r.status));
        const track = await r.json();
        const words = (task.warning || "").startsWith("Уже был") ? "Уже был в фонотеке" : "Добавлено в фонотеку";
        if (row.isConnected) row.replaceWith(ownedRow(track, item, words));
    } catch (e) { row.added = false; /* «Готово» и так стоит; следующий опрос повторит */ }
}

/* Загрузка видна там же, где нажали: список загрузок на телефоне — далеко
 * внизу. Нажатое сейчас («…») не трогаем: ответ на него ещё идёт. */
function paintSearchTasks(list) {
    const byUrl = new Map(list.map((task) => [task.url, task]));
    for (const row of document.querySelectorAll("#searchResults [data-url]")) {
        const task = byUrl.get(row.dataset.url);
        if (task && row.watched && row.querySelector("button").textContent !== "…") row.paintTask(task);
    }
}

/* ---------------- Files from disk ---------------- */

async function importFiles(fileList) {
    const note = document.getElementById("importNote");
    const files = Array.from(fileList || []);
    if (!files.length) return;

    note.textContent = `Отправляю ${files.length}…`;
    const body = new FormData();
    for (const file of files) body.append("files", file);

    try {
        const r = await fetch("/api/import", { method: "POST", headers: headers(), body });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) { note.textContent = humanError(data.detail || ("Ошибка " + r.status)); return; }

        const parts = [`Принято: ${data.accepted.length}`];
        if (data.skipped.length) {
            parts.push("пропущено: " + data.skipped
                .map(s => `${s.file} (${humanError(s.reason)})`).slice(0, 3).join("; "));
        }
        note.textContent = parts.join(", ");
        tasks();
    } catch (e) {
        note.textContent = humanError(e);
    }
}

document.addEventListener("DOMContentLoaded", () => {
    const zone = document.getElementById("dropZone");
    if (!zone) return;
    for (const event of ["dragenter", "dragover"]) {
        zone.addEventListener(event, e => {
            e.preventDefault();
            zone.classList.add("is-over");
        });
    }
    for (const event of ["dragleave", "drop"]) {
        zone.addEventListener(event, () => zone.classList.remove("is-over"));
    }
    zone.addEventListener("drop", e => {
        e.preventDefault();
        importFiles(e.dataTransfer.files);
    });

    /* Файл, брошенный мимо этого поля, браузер открывает вместо страницы, а
     * в окне на ноутбуке уйти со страницы — значит потерять плеер. Мимо поля
     * файлы просто не принимаются; текст в поля ввода бросать можно. */
    for (const type of ["dragover", "drop"]) {
        document.addEventListener(type, e => {
            const files = e.dataTransfer && Array.from(e.dataTransfer.types || []).includes("Files");
            if (!files || e.defaultPrevented) return;
            if (e.target.closest && e.target.closest("#dropZone")) return;
            e.preventDefault();
            e.dataTransfer.dropEffect = "none";
        });
    }
});

/* ---------------- Ширина панелей ----------------
 *
 * Широкая раскладка — три колонки, и обе боковые нужны не всегда: списку бывает
 * тесно, а на главной правая панель и вовсе повторяет то, что уже в плеере.
 *
 * Левая тянется за край, как в файловых менеджерах, и сворачивается до значков;
 * правая убирается кнопкой в плеере. Оба состояния запоминаются в браузере:
 * ширина панели — не то, что хочется настраивать заново после каждой вкладки.
 *
 * На телефоне ничего этого нет: там .rail раскладывается в display: contents,
 * колонок нет вовсе, а переменная ширины просто не на что влиять.
 */

const RAIL_KEY = "railWidth";
const RAIL_MIN = 72;      // ровно под значок с полями
const RAIL_MAX = 360;
const RAIL_SLIM_AT = 150; // уже этого подписи не помещаются
const RAIL_DEFAULT = 232;

function applyRailWidth(width) {
    const app = document.querySelector(".app");
    if (!app) return;
    const clamped = Math.min(RAIL_MAX, Math.max(RAIL_MIN, Math.round(width)));
    app.style.setProperty("--rail-w", clamped + "px");
    app.classList.toggle("rail-slim", clamped < RAIL_SLIM_AT);
    return clamped;
}

function saveRailWidth(width) {
    try { localStorage.setItem(RAIL_KEY, String(width)); } catch (e) { /* приватное окно */ }
}

function initPanels() {
    const app = document.querySelector(".app");
    const grip = document.getElementById("railGrip");
    if (!app) return;

    let width = RAIL_DEFAULT;
    try {
        const stored = parseInt(localStorage.getItem(RAIL_KEY), 10);
        if (Number.isFinite(stored)) width = stored;
    } catch (e) { /* приватное окно — ширина по умолчанию */ }
    applyRailWidth(width);

    if (!grip) return;

    grip.addEventListener("pointerdown", (event) => {
        event.preventDefault();
        grip.setPointerCapture(event.pointerId);
        grip.classList.add("is-dragging");

        const move = (e) => {
            /* Ширина — это расстояние от левого края окна до курсора: панель
               начинается там же, так что пересчитывать нечего. */
            applyRailWidth(e.clientX);
        };
        /* pointercancel — то же отпускание: без него рамка оставалась
         * «тянущейся», а обработчики копились к следующему разу. */
        const up = (e) => {
            grip.classList.remove("is-dragging");
            if (grip.hasPointerCapture(event.pointerId)) grip.releasePointerCapture(event.pointerId);
            grip.removeEventListener("pointermove", move);
            grip.removeEventListener("pointerup", up);
            grip.removeEventListener("pointercancel", up);
            saveRailWidth(applyRailWidth(e.clientX));
        };
        grip.addEventListener("pointermove", move);
        grip.addEventListener("pointerup", up);
        grip.addEventListener("pointercancel", up);
    });

    /* Двойной щелчок по краю — свернуть или вернуть. Тянуть до упора мышью
       ради «спрятать подписи» каждый раз утомительно. */
    grip.addEventListener("dblclick", () => {
        const now = parseInt(getComputedStyle(app).getPropertyValue("--rail-w"), 10) || RAIL_DEFAULT;
        saveRailWidth(applyRailWidth(now < RAIL_SLIM_AT ? RAIL_DEFAULT : RAIL_MIN));
    });
}

initPanels();

/* ---------------- «★»-подборки ---------------- */

/* Ночная выгрузка полок в подборки «★ …» (adder/shelves.py). Настройка общая
 * для всех устройств — хранится на сервере. Выключение убирает и уже
 * лежащие «★» (в корзину службы, как обычное удаление). */
async function loadShelfPlaylists() {
    const box = document.getElementById("shelfPlaylistsSwitch");
    if (!box) return;
    try {
        const r = await fetch("/api/settings", { headers: headers() });
        if (!r.ok) { serviceLoadFailed("loadShelfPlaylists"); return; }
        serviceLoaded("loadShelfPlaylists");
        box.checked = Boolean((await r.json()).shelf_playlists);
    } catch (e) { serviceLoadFailed("loadShelfPlaylists"); /* без сети — как было */ }
}

async function setShelfPlaylists(on) {
    const box = document.getElementById("shelfPlaylistsSwitch");
    const note = document.getElementById("shelfPlaylistsNote");
    box.disabled = true;
    try {
        const r = await fetch("/api/settings", {
            method: "PUT",
            headers: { ...headers(), "Content-Type": "application/json" },
            body: JSON.stringify({ shelf_playlists: on }),
        });
        if (!r.ok) throw new Error("Ошибка " + r.status);
        box.checked = Boolean((await r.json()).shelf_playlists);
        note.textContent = on
            ? "Включено: подборки «★» появятся этой ночью."
            : "Выключено: «★» убраны и больше не появятся.";
        if (typeof playlists === "function") playlists();
    } catch (e) {
        box.checked = !on;
        note.textContent = "Не сохранилось — нет связи со службой.";
    } finally {
        box.disabled = false;
    }
}
