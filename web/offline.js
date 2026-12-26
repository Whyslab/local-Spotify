/* Скачанное на этом устройстве: слушать без сети.
 *
 * Трек скачивается целиком и кладётся в хранилище браузера (Cache API);
 * отдаёт его оттуда sw.js — и без сети, и с ней. Страница здесь только
 * качает, удаляет и показывает, что скачано.
 *
 * Работает там, где страница открыта по HTTPS (через Tailscale) или с этого
 * же компьютера: service worker браузеры пускают только туда. По адресу
 * вида http://192.168.x.x:8787 кнопок скачивания нет.
 *
 * На айфоне держать плеер на экране «Домой»: у открытого просто в Safari
 * сайта iOS стирает хранилище, если им не пользовались неделю. Пометку
 * «надёжно» iOS может не дать и там — при нехватке места скачанное может
 * пропасть, поэтому вся фонотека без неё не качается.
 */

const OFFLINE_AUDIO = "offline-audio-v1";
const OFFLINE_META = "offline-meta-v1";
const API_CACHE = "api-v1";  // списки, которые sw.js помнит для работы без сети
// Обложки и тексты скачанных треков: отдельно от общей памяти sw.js, которую
// та ограничивает по размеру, — иначе они вытеснялись бы вместе с прочим.
const OFFLINE_EXTRAS = "offline-covers-v1";
const COVER_SIZES = [96, 300, 600];  // те, что просят список, плеер и экран блокировки
const RECHECK_MS = 6 * 3600 * 1000;
const RECONCILED_KEY = "offlineReconciled";      // когда сверка прошла целиком
const LIBRARY_COUNT_KEY = "offlineLibraryCount"; // сколько треков было в фонотеке тогда
const OLD_CHECKED_KEY = "offlineChecked";        // отметки по трекам прежней сверки: стереть
const PENDING_PLAYS_KEY = "pendingPlays";
const PENDING_PLAYS_MAX = 500;

const offline = {
    supported: "caches" in window && "serviceWorker" in navigator && window.isSecureContext,
    paths: new Set(),     // что скачано
    known: false,         // paths прочитан: до этого «пусто» не значит «не скачано»
    running: null,        // {name, done, total, stop} — идущее скачивание подборки или фонотеки
    epoch: 0,             // растёт при «удалить всё»: начатые до него скачивания не сохраняются
};

function offlineAudioKey(path) { return "/offline/audio?path=" + encodeURIComponent(path); }
function offlineMetaKey(path) { return "/offline/meta?path=" + encodeURIComponent(path); }
function coverKey(path, size) { return "/api/cover?path=" + encodeURIComponent(path) + "&size=" + size; }
function lyricsKey(path) { return "/api/lyrics?path=" + encodeURIComponent(path); }

function isDownloaded(path) { return offline.paths.has(path); }

async function loadOfflineIndex() {
    if (!offline.supported) return;
    try {
        const keys = await (await caches.open(OFFLINE_META)).keys();
        offline.paths = new Set(keys.map(r => new URL(r.url).searchParams.get("path")).filter(Boolean));
        offline.known = true;
    } catch (e) {
        offline.paths = new Set();
    }
    refreshOfflineMarks();
}

/* Строки со скачанным треком помечаются — тем же проходом, что и играющая.
 * Проход по всем строкам дорог: при скачивании многих треков — раз на
 * MARKS_EVERY треков, а между ними обновляется только счётчик. */
const MARKS_EVERY = 10;
const SAMPLE_MAX_MS = 120000;  // потолок одного трека в «ещё ~N мин»

function refreshOfflineMarks() {
    for (const row of document.querySelectorAll("[data-track-path]")) {
        row.classList.toggle("is-offline", offline.paths.has(row.dataset.trackPath));
    }
    if (typeof applyPlaylistView === "function") applyPlaylistView();
    renderPlaylistOffline();
    renderOfflineCard();
}

/* Без сети нескачанные строки бледнеют: видно, что сыграет, а что нет.
 * Сигнала два: браузер знает про сеть, health() — про сервер (Tailscale
 * выключен, компьютер спит, а сеть у телефона есть). */
let serverDown = false;

function setServerDown(down) {
    serverDown = down;
    renderNetworkState();
}

function renderNetworkState() {
    const down = navigator.onLine === false || serverDown;
    document.documentElement.classList.toggle("no-network", down && offline.supported);
}

window.addEventListener("online", renderNetworkState);
window.addEventListener("offline", renderNetworkState);

/* Сколько ждать начала ответа: спящий туннель молчит, и без предела «уже идёт»
 * не снималось бы до перезагрузки страницы. */
const ANSWER_MS = 30000;
const TRACK_MS = 5 * 60 * 1000;  // весь файл: связь, замолчавшая посреди, держала бы очередь вечно

/* Один трек. Сначала звук, потом запись о нём: запись — признак того, что
 * трек скачан целиком. Удаление — в обратном порядке. */
async function downloadTrack(track, force = false) {
    if (!offline.supported || !track || isOutside(track)) return;
    if (isDownloaded(track.path) && !force) return;
    const epoch = offline.epoch;
    const stream = await streamUrlFor(track.path, true);
    // fresh=1 и здесь: при перекачке sw.js иначе отдал бы прежнюю копию.
    const control = new AbortController();
    let timer = setTimeout(() => control.abort(), ANSWER_MS);
    let response;
    let blob;
    try {
        response = await fetch(stream.url + "&fresh=1", { cache: "no-store", signal: control.signal });
        if (!response.ok) throw new Error(`не скачался (${response.status})`);
        clearTimeout(timer);
        timer = setTimeout(() => control.abort(), TRACK_MS);
        blob = await response.blob();
    } finally {
        clearTimeout(timer);
    }
    const expected = Number(response.headers.get("Content-Length"));
    if (expected && blob.size !== expected) throw new Error("скачался не целиком");
    // Пока качалось, скачанное могли удалить целиком — тогда не возвращать.
    if (epoch !== offline.epoch) return;
    const type = response.headers.get("Content-Type") || "audio/mp4";
    const audio = await caches.open(OFFLINE_AUDIO);
    await audio.put(offlineAudioKey(track.path), new Response(blob, {
        // X-Stored-At: по нему sw.js отличает перекачанный трек от прежнего.
        headers: { "Content-Type": type, "Content-Length": String(blob.size), "X-Stored-At": String(Date.now()) },
    }));
    const meta = {
        path: track.path,
        title: track.title || "",
        artist: track.artist || "",
        album: track.album || "",
        duration: track.duration || null,
        gain: stream.gain,
        size: blob.size,
        // Отпечаток файла из строки фонотеки: по нему сверка видит замену и
        // перетегирование того же размера. У трека из подборки его нет —
        // тогда первая сверка сравнит размер и запишет отпечаток.
        stamp: track.stamp || "",
        at: Date.now(),
    };
    try {
        if (epoch !== offline.epoch) throw new Error("removed meanwhile");
        await (await caches.open(OFFLINE_META)).put(offlineMetaKey(track.path), new Response(JSON.stringify(meta), {
            headers: { "Content-Type": "application/json" },
        }));
    } catch (e) {
        if (force) {
            // Прежний звук уже заменён новым: прежняя запись без него лгала бы.
            await removeDownloaded(track.path);
        } else {
            await audio.delete(offlineAudioKey(track.path));  // без записи звук — сирота
        }
        throw e;
    }
    if (epoch !== offline.epoch) {
        // «Удалить всё» пришлось ровно между проверкой и записью.
        await (await caches.open(OFFLINE_META)).delete(offlineMetaKey(track.path));
        await audio.delete(offlineAudioKey(track.path));
        return;
    }
    offline.paths.add(track.path);
    await saveExtras(track.path);
}

/* Обложки и текст — чтобы без сети была картинка, а не буква, и слова. */
async function saveExtras(path) {
    const extras = await caches.open(OFFLINE_EXTRAS);
    const urls = COVER_SIZES.map(size => coverKey(path, size)).concat([lyricsKey(path)]);
    for (const url of urls) {
        try {
            const r = await fetchWithin(url, { headers: headers(), cache: "no-store" }, ANSWER_MS);
            if (r.ok) await extras.put(url, r);
        } catch (e) { /* без неё */ }
    }
}

/* Скачанные треки строками очереди — для перемешивания без сети. `only` —
 * множество путей, из которых брать (очередь, подборка); без него — всё. */
async function downloadedTracks(only = null) {
    if (!offline.supported) return [];
    const metas = await caches.open(OFFLINE_META);
    const paths = [...offline.paths].filter(path => !only || only.has(path));
    // Разом, а не по одному: при скачанной фонотеке это тысячи ожиданий на айфоне.
    const found = await Promise.all(paths.map(async path => {
        const r = await metas.match(offlineMetaKey(path));
        const meta = r ? await r.json().catch(() => null) : null;
        return meta && { path, title: meta.title, artist: meta.artist, album: meta.album, duration: meta.duration };
    }));
    return found.filter(Boolean);
}

async function removeDownloaded(path) {
    if (!offline.supported) return;
    await (await caches.open(OFFLINE_META)).delete(offlineMetaKey(path));
    await (await caches.open(OFFLINE_AUDIO)).delete(offlineAudioKey(path));
    const extras = await caches.open(OFFLINE_EXTRAS);
    for (const url of COVER_SIZES.map(size => coverKey(path, size)).concat([lyricsKey(path)])) {
        await extras.delete(url);
    }
    offline.paths.delete(path);
    forgetOfflineLinks(path);
}

/* Ссылки на удалённую копию (sig=offline) сервер не пустит: приготовленная
 * для следующего трека выбрасывается, а играющий трек переходит на ссылку
 * сервера с того же места. */
function forgetOfflineLinks(path) {
    if (nextStream && (path === null || nextStream.path === path)) nextStream = null;
    if (path === null) laterStreams.clear();
    else laterStreams.delete(path);
    const current = player.queue[player.index];
    const src = player.audio.getAttribute("src") || "";
    if (current && (path === null || current.path === path) && src.includes("sig=offline")) {
        reloadCurrentSource();
    }
}

/* Скачанное сверяется с фонотекой одним запросом её списка (не чаще раза в
 * RECHECK_MS): трек удалили — копия уходит; заменили файл (другая версия,
 * перевод в Opus) или переписали теги — копия перекачивается. Замену видно по
 * отпечатку файла `stamp` в строке списка.
 *
 * Удаление — осторожно: трек пропадает из списка и когда фонотека недоступна
 * целиком или частично (диск не подключён, папку переименовывают), и одна
 * такая сверка стёрла бы с телефона всё. Поэтому: сервер сам должен сказать,
 * что фонотека в порядке; в ответе не меньше 90 % прошлого числа треков
 * (первая сверка только запоминает число и не удаляет ничего); трек должен
 * пропадать дольше MISSING_GRACE_MS (две сверки в разное время); сервер,
 * спрошенный об этом самом файле мимо копии, отвечает «нет такого» (в списке
 * нет и файлов с нечитаемыми тегами — их сервер всё равно отдаёт); и не больше
 * MAX_REMOVALS за проход.
 *
 * Фонотека, которая правда уменьшилась (чистка), — после MISSING_GRACE_MS
 * меньших ответов подряд новое число принимается, иначе удаления встали бы
 * навсегда.
 *
 * Перекачка — не больше MAX_REFRESHES за проход: восстановление из бэкапа или
 * переезд на другой диск меняют отпечаток у всех файлов разом, и телефон
 * тянул бы всю фонотеку молча, сразу после открытия. */
const MISSING_KEY = "offlineMissing";
const LOWER_SINCE_KEY = "offlineLibraryLowerSince";
const MISSING_GRACE_MS = 20 * 3600 * 1000;
const MAX_REMOVALS = 10;
const MAX_REFRESHES = 20;
const FULL_ANSWER = 0.9;

function readMap(key) {
    try { return JSON.parse(localStorage.getItem(key) || "{}"); } catch (e) { return {}; }
}

function writeMap(key, map) {
    try { localStorage.setItem(key, JSON.stringify(map)); } catch (e) { /* без памяти — проверим ещё раз */ }
}

function readNumber(key) {
    try { return Number(localStorage.getItem(key)) || 0; } catch (e) { return 0; }
}

async function libraryTrackCount() {
    try {
        const r = await fetchWithin("/health", { headers: headers(), cache: "no-store" }, ANSWER_MS);
        if (!r.ok) return 0;
        const health = await r.json();
        return health.library === "ok" ? Number(health.tracks) || 0 : 0;
    } catch (e) {
        return 0;
    }
}

/* Вся фонотека одним ответом, мимо копии sw.js. null — не вышло. */
async function fetchLibraryRows() {
    try {
        const r = await fetchWithin("/api/library?limit=100000&sort=name&fresh=1",
            { headers: headers(), cache: "no-store" }, ANSWER_MS);
        return r.ok ? await r.json() : null;
    } catch (e) {
        return null;
    }
}

/* Пути, которые сервер сам назвал заменёнными на месте («Без цензуры», замена
 * по ссылке на тот же путь): их копия перекачивается без MAX_REFRESHES —
 * предел защищает от перекачки всего после восстановления из бэкапа, а не от
 * замены, о которой сервер знает. Пусто — не вышло спросить. */
async function fetchReplacedPaths() {
    try {
        const r = await fetchWithin("/api/library/replaced", { headers: headers(), cache: "no-store" }, ANSWER_MS);
        if (!r.ok) return new Set();
        const data = await r.json();
        return new Set((data.replaced || []).map(item => item.path));
    } catch (e) {
        return new Set();
    }
}

async function hasExtras(path) {
    const extras = await caches.open(OFFLINE_EXTRAS);
    return Boolean(await extras.match(coverKey(path, 600)) || await extras.match(lyricsKey(path)));
}

/* Есть ли файл на сервере — спросить его самого, мимо скачанной копии:
 * true — есть, false — нет (404), null — сейчас не узнать. */
async function serverHasFile(path) {
    try {
        await streamUrlFor(path, true);
        return true;
    } catch (e) {
        return e.status === 404 ? false : null;
    }
}

let reconciling = false;

async function reconcileDownloads(force = false) {
    if (!offline.supported || reconciling || !token()) return;
    if (!force && Date.now() - readNumber(RECONCILED_KEY) < RECHECK_MS) return;
    reconciling = true;
    const missing = readMap(MISSING_KEY);
    let removed = 0;
    let finished = false;
    let baseline = null;    // число треков, которое запомнить
    let lowerSince = null;  // с каких пор ответы меньше запомненного
    try {
        const healthy = await libraryTrackCount();
        if (!healthy) return;  // не сейчас: вывод «трека нет» был бы ложным
        const rows = await fetchLibraryRows();
        if (!rows) return;
        const byPath = new Map(rows.map(row => [row.path, row]));
        // Неполный ответ — не повод удалять: фонотека может быть видна частично.
        const previous = readNumber(LIBRARY_COUNT_KEY);
        const full = rows.length >= FULL_ANSWER * Math.max(healthy, previous);
        const mayRemove = full && previous > 0;
        if (!previous || full) {
            baseline = rows.length;
        } else {
            lowerSince = readNumber(LOWER_SINCE_KEY) || Date.now();
            if (Date.now() - lowerSince >= MISSING_GRACE_MS) baseline = rows.length;
        }
        const metas = await caches.open(OFFLINE_META);
        const replacedHere = await fetchReplacedPaths();
        let refreshed = 0;
        for (const path of [...offline.paths]) {
            if (offline.running) return;  // не мешать скачиванию
            const row = byPath.get(path);
            if (!row) {
                if (!mayRemove) continue;
                missing[path] = missing[path] || Date.now();
                if (Date.now() - missing[path] >= MISSING_GRACE_MS && removed < MAX_REMOVALS) {
                    const there = await serverHasFile(path);
                    if (there === false) {
                        await removeDownloaded(path);
                        removed += 1;
                    }
                    if (there !== null) delete missing[path];  // есть на диске — не пропавший
                }
                continue;
            }
            delete missing[path];
            let meta = {};
            try { meta = await (await metas.match(offlineMetaKey(path))).json(); } catch (e) { /* пусто */ }
            // Копия до отпечатков: сравнить размер; совпал — запомнить отпечаток.
            const changed = meta.stamp ? meta.stamp !== row.stamp : Boolean(meta.size && row.size !== meta.size);
            if (changed) {
                const named = replacedHere.has(path);
                if (!named && refreshed >= MAX_REFRESHES) continue;  // остальное — в следующий раз
                // Трек в плеере (и на паузе) — не трогать: его звук читается из этой копии.
                const current = player.queue[player.index];
                if (current && current.path === path) continue;
                if (!named) refreshed += 1;
                await yieldToPlayer({ stop: false });
                try {
                    await downloadTrack({ ...meta, ...row }, true);
                } catch (e) { /* в другой раз */ }
            } else if (!meta.stamp && row.stamp && offline.paths.has(path)) {
                await metas.put(offlineMetaKey(path), new Response(JSON.stringify({ ...meta, stamp: row.stamp }), {
                    headers: { "Content-Type": "application/json" },
                }));
            } else if (!await hasExtras(path)) {
                await saveExtras(path);  // скачанное до обложек и текстов
            }
        }
        finished = true;
        try {
            localStorage.setItem(RECONCILED_KEY, String(Date.now()));
            if (baseline !== null) localStorage.setItem(LIBRARY_COUNT_KEY, String(baseline));
            const keptSince = readNumber(LOWER_SINCE_KEY);
            if (baseline !== null && keptSince) localStorage.removeItem(LOWER_SINCE_KEY);
            else if (baseline === null && lowerSince !== keptSince) {
                localStorage.setItem(LOWER_SINCE_KEY, String(lowerSince));
            }
        } catch (e) { /* без памяти — сверим ещё раз */ }
    } finally {
        reconciling = false;
        // Отметки о треках, которых на устройстве больше нет, не копятся;
        // всё — одной записью за проход.
        for (const path of Object.keys(missing)) if (!offline.paths.has(path)) delete missing[path];
        writeMap(MISSING_KEY, missing);
        if (finished) {
            try { localStorage.removeItem(OLD_CHECKED_KEY); } catch (e) { /* не важно */ }
        }
        refreshOfflineMarks();
    }
}

async function askToKeepStorage() {
    try {
        if (navigator.storage && navigator.storage.persist) await navigator.storage.persist();
    } catch (e) { /* не дали — работает и так, но iOS может стереть */ }
}

function isQuotaError(e) {
    return e && (e.name === "QuotaExceededError" || /quota/i.test(String(e.message)));
}

/* Подборка целиком, по одному треку: так прогресс честный, а прерванное
 * скачивание продолжается с места — скачанные пропускаются. */
async function downloadPlaylist() {
    const pl = player.playlist;
    if (!offline.supported || !pl || offline.running) return;
    await askToKeepStorage();
    if (!offline.paths.size) await listEarlierDownloads();
    await downloadEntries(pl, false);
}

/* topUp — новое само (topUpPlaylists): уступает музыке и молчит о сбоях,
 * попробует в другой раз. */
async function downloadEntries(pl, topUp) {
    if (offline.running) return;
    const held = topUp ? readMap(HELD_KEY) : {};
    const tracks = uniqueTracks(pl.entries).filter(t => !isOutside(t) && !held["track:" + t.path]);
    /* waiting, spent, fetched — для «ещё ~N мин». Время — только удачно
     * скачанных: сбой приходит быстро и занизил бы среднее. */
    const missing = tracks.filter(t => !isDownloaded(t.path));
    const waiting = new Set(missing.map(t => t.path));
    const job = { name: pl.name, done: tracks.length - missing.length, total: tracks.length, failed: 0, stop: false, waiting, spent: 0, fetched: 0 };
    offline.running = job;
    if (!topUp) {
        rememberOfflinePlaylist(pl.name, true);
        hold(["playlist:" + pl.name, ...tracks.map(t => "track:" + t.path)], false);
    }
    renderPlaylistOffline();
    try {
        for (const track of missing) {
            if (job.stop) break;
            if (!isDownloaded(track.path)) {
                if (topUp) await yieldToPlayer(job);
                if (job.stop) break;
                const began = Date.now();
                try {
                    await downloadTrack(track);
                    /* Айфон усыпил страницу посреди трека — эти минуты не
                     * скорость сети; больше двух минут на трек не считаем. */
                    job.spent += Math.min(Date.now() - began, SAMPLE_MAX_MS);
                    job.fetched += 1;
                } catch (e) {
                    if (isQuotaError(e)) {
                        setOfflineNote("На устройстве кончилось место — скачано не всё.");
                        hold(["playlist:" + pl.name], true);
                        break;
                    }
                    job.failed += 1;
                }
            }
            job.waiting.delete(track.path);  // и скачанный тем временем в другом месте
            job.done += 1;
            if (job.done % MARKS_EVERY === 0) refreshOfflineMarks();
            else renderPlaylistOffline();
        }
    } finally {
        offline.running = null;
        refreshOfflineMarks();
    }
    if (topUp) return;
    if (job.failed) setOfflineNote(`Не скачалось: ${job.failed}. Нажми ещё раз — докачает.`);
    else if (!job.stop) setOfflineNote("");
}

/* Новое в скачанных подборках — на телефон само: ♥ ставит трек в начало
 * «Любимого», и без сети не играл именно он (25.12: 1125 из 1149). Нажали
 * «Стоп» или кончилось место — подборка ждёт кнопки; убранный с телефона
 * руками трек тоже сам не возвращается. */
const HELD_KEY = "offlineHeld";
const TOP_UP_EVERY_MS = 10 * 60 * 1000;
let toppedUpAt = 0;

function hold(keys, on) {
    const held = readMap(HELD_KEY);
    for (const key of keys) {
        if (on) held[key] = 1;
        else delete held[key];
    }
    writeMap(HELD_KEY, held);
}

async function topUpPlaylists() {
    if (!offline.supported || !offline.known || !token() || reconciling || offline.running) return;
    if (Date.now() - toppedUpAt < TOP_UP_EVERY_MS) return;
    toppedUpAt = Date.now();
    await listEarlierDownloads();
    const playlists = await otherOfflinePlaylists();
    if (!playlists.length) toppedUpAt = 0;  // нет связи — не ждать десять минут
    for (const pl of playlists) {
        const held = readMap(HELD_KEY);
        // Пока качалась прежняя, эту могли убрать с телефона.
        if (held["playlist:" + pl.name] || !offlinePlaylists().includes(pl.name)) continue;
        const fresh = pl.entries.some(t => !isOutside(t) && !isDownloaded(t.path) && !held["track:" + t.path]);
        if (fresh) await downloadEntries(pl, true);
    }
}

function stopDownloading() {
    if (offline.running) {
        offline.running.stop = true;
        if (!offline.running.library) hold(["playlist:" + offline.running.name], true);
    }
    renderPlaylistOffline();
}

async function removePlaylistDownloads() {
    const pl = player.playlist;
    if (!pl) return;
    if (offline.running && offline.running.name === pl.name) stopDownloading();
    await listEarlierDownloads();
    rememberOfflinePlaylist(pl.name, false);
    /* Трек бывает в двух скачанных подборках: из второй он пропадать не должен. */
    const others = await otherOfflinePlaylists();
    const holders = new Set();
    let kept = 0;
    for (const track of uniqueTracks(pl.entries)) {
        const holder = others.find(other => other.paths.has(track.path));
        if (holder) { kept += 1; holders.add(holder.name); }
        else await removeDownloaded(track.path);
    }
    refreshOfflineMarks();
    if (kept) setOfflineNote(`Убрано, но ${tracksWord(kept)} на телефоне: есть и в «${[...holders].join("», «")}»`);
}

/* Подборки, которые человек сам скачал на это устройство. */
const OFFLINE_PLAYLISTS_KEY = "offlinePlaylists";

function offlinePlaylists() {
    try {
        const names = JSON.parse(localStorage.getItem(OFFLINE_PLAYLISTS_KEY) || "[]");
        return Array.isArray(names) ? names.filter(n => typeof n === "string") : [];
    } catch (e) { return []; }
}

function rememberOfflinePlaylist(name, on) {
    const names = offlinePlaylists().filter(n => n !== name);
    if (on) names.push(name);
    try { localStorage.setItem(OFFLINE_PLAYLISTS_KEY, JSON.stringify(names)); } catch (e) { /* закрыто */ }
}

function moveOfflinePlaylist(from, to) {
    if (!offlinePlaylists().includes(from)) return;
    rememberOfflinePlaylist(from, false);
    rememberOfflinePlaylist(to, true);
    if (readMap(HELD_KEY)["playlist:" + from]) {
        hold(["playlist:" + from], false);
        hold(["playlist:" + to], true);
    }
}

/* До 25.12 скачанные подборки не записывались: «убрать» у другой стёрло бы их
 * общие треки. Один раз занести те, что лежат на телефоне почти целиком. */
const LISTED_KEY = "offlineListed";

async function listEarlierDownloads() {
    if (!offline.known || readNumber(LISTED_KEY)) return;
    try {
        if (!offline.paths.size) { localStorage.setItem(LISTED_KEY, "1"); return; }  // до 25.12 не качали
        const r = await fetchWithin("/api/playlists", { headers: headers() }, ANSWER_MS);
        if (!r.ok) return;
        for (const { name } of await r.json()) {
            if (offlinePlaylists().includes(name)) continue;
            const t = await fetchWithin("/api/playlists/" + encodeURIComponent(name) + "/tracks", { headers: headers() }, ANSWER_MS);
            if (!t.ok) return;
            const own = ((await t.json()).entries || []).filter(e => !isOutside(e));
            const have = own.filter(e => isDownloaded(e.path)).length;
            if (own.length && have >= own.length * 0.9) rememberOfflinePlaylist(name, true);
        }
        localStorage.setItem(LISTED_KEY, "1");
    } catch (e) { /* не узнать — в другой раз */ }
}

/* Остальные скачанные подборки: [{name, entries, paths}] (без сети состав отдаёт sw.js). */
async function otherOfflinePlaylists() {
    const others = [];
    for (const name of offlinePlaylists()) {
        try {
            const r = await fetchWithin("/api/playlists/" + encodeURIComponent(name) + "/tracks",
                { headers: headers() }, ANSWER_MS);
            if (r.status === 404) { rememberOfflinePlaylist(name, false); continue; }
            if (!r.ok) continue;
            const entries = (await r.json()).entries || [];
            others.push({ name, entries, paths: new Set(entries.map(e => e.path)) });
        } catch (e) { /* состав не узнать */ }
    }
    return others;
}

async function removeAllDownloads() {
    if (!offline.supported) return;
    offline.epoch += 1;  // начатые скачивания не сохранят своё
    stopDownloading();
    offline.paths = new Set();
    await caches.delete(OFFLINE_META);
    await caches.delete(OFFLINE_AUDIO);
    await caches.delete(OFFLINE_EXTRAS);
    try { localStorage.removeItem(OFFLINE_PLAYLISTS_KEY); } catch (e) { /* закрыто */ }
    forgetOfflineLinks(null);
    refreshOfflineMarks();
}

async function toggleTrackDownload(track) {
    try {
        const had = isDownloaded(track.path);
        hold(["track:" + track.path], had);
        if (had) await removeDownloaded(track.path);
        else { await askToKeepStorage(); await downloadTrack(track); }
    } catch (e) {
        setOfflineNote(isQuotaError(e) ? "На устройстве кончилось место." : `«${track.title}»: ${humanError(e)}`);
    }
    refreshOfflineMarks();
}

/* ---------------- Вся фонотека на телефон ----------------
 *
 * По одному треку, как подборка: прерванное продолжается с места. Перед
 * стартом — две проверки, без которых на айфоне скачанное пропадёт или не
 * влезет: хранилище «надёжное» (persisted) и места хватает с запасом. */
const ROOM_MARGIN = 1.1;
const YIELD_MS = 500;
const YIELD_MAX_MS = 30000;

function setLibraryNote(text) {
    const note = document.getElementById("offlineLibraryNote");
    if (note) note.textContent = text;
}

/* Открыт ли плеер на айфоне с экрана «Домой» (не во вкладке Safari). Там iOS не
 * стирает скачанное за неделю без открытия, но пометку «надёжно» (persist) может
 * и не дать — в WebKit она почти всегда «нет» (bug 271401). navigator.standalone
 * есть только у iOS: приложение, установленное в Chrome на ноутбуке или Android,
 * тоже «standalone», но ни экрана «Домой», ни правил iOS там нет. */
function openedFromHomeScreen() {
    return navigator.standalone === true;
}

async function storageKept() {
    try {
        if (!navigator.storage || !navigator.storage.persisted) return true;  // не узнать — не мешать
        return await navigator.storage.persisted();
    } catch (e) {
        return true;
    }
}

/* Сколько ещё можно положить, байт; null — браузер не говорит. */
async function freeRoom() {
    try {
        if (!navigator.storage || !navigator.storage.estimate) return null;
        const { quota, usage } = await navigator.storage.estimate();
        return quota ? quota - (usage || 0) : null;
    } catch (e) {
        return null;
    }
}

function gigabytes(bytes) { return (bytes / 1e9).toFixed(2) + " ГБ"; }

/* «Осталось ~N мин» по скорости уже скачанного; пусто, пока мерить не по чему. */
function libraryTimeLeft(job) {
    const elapsed = Date.now() - job.started;
    if (!job.bytes || elapsed <= 0) return "";
    const minutes = Math.max(1, Math.round((job.need - job.bytes) / (job.bytes / elapsed) / 60000));
    return `осталось ~${minutes} мин; держи приложение открытым — iOS в фоне не качает`;
}

/* Скачивание не отнимает сеть у играющего трека: пока тот ждёт данных, ждёт и оно. */
async function yieldToPlayer(job) {
    const until = Date.now() + YIELD_MAX_MS;
    while (!job.stop && Date.now() < until) {
        const a = player.audio;
        const src = a.getAttribute("src") || "";
        if (a.paused || a.readyState >= 3 || src.includes("sig=offline")) return;
        await new Promise(resolve => setTimeout(resolve, YIELD_MS));
    }
}

async function keepScreenOn(job) {
    try {
        if (!navigator.wakeLock || job.stop) return;
        const lock = await navigator.wakeLock.request("screen");
        // Пока ждали, скачивание могло кончиться — тогда экран не держать.
        if (job.stop || offline.running !== job) { await lock.release(); return; }
        job.lock = lock;
    } catch (e) { /* нет — качаем и так */ }
}

/* Экран, погасший и включённый снова, отпускает блокировку — взять заново. */
document.addEventListener("visibilitychange", () => {
    const job = offline.running;
    if (job && job.library && document.visibilityState === "visible") keepScreenOn(job);
});

async function downloadLibrary(fitOnly = false) {
    if (!offline.supported || offline.running) return;
    const partial = document.getElementById("offlineLibraryPartial");
    if (partial) partial.hidden = true;
    await askToKeepStorage();
    if (!await storageKept()) {
        setLibraryNote(openedFromHomeScreen()
            ? "Браузер не обещает хранить скачанное, поэтому всю фонотеку не качаю: при нехватке места пропадёт "
                + "всё разом. Качай подборками — их, если что, перекачать быстро."
            : "Браузер может стереть скачанное, поэтому всю фонотеку не качаю. На айфоне: «Поделиться» → "
                + "«На экран «Домой»», открыть плеер оттуда и нажать ещё раз.");
        return;
    }
    const rows = await fetchLibraryRows();
    if (!rows) { setLibraryNote("Сервер не ответил — попробуй позже."); return; }
    let tracks = rows.filter(row => !isDownloaded(row.path));
    let left = 0;  // треков, которым не хватило места
    let need = tracks.reduce((sum, row) => sum + (row.size || 0), 0);
    const room = await freeRoom();
    if (room !== null && room < need * ROOM_MARGIN) {
        // Сначала спросить: молча скачать половину и упереться — хуже.
        let budget = room / ROOM_MARGIN;
        const fit = [];
        for (const row of tracks) {
            if ((row.size || 0) > budget) continue;
            budget -= row.size || 0;
            fit.push(row);
        }
        if (!fitOnly) {
            setLibraryNote(`Всё не влезет: нужно ${gigabytes(need * ROOM_MARGIN)}, свободно ${gigabytes(room)}. `
                + `Влезет треков: ${fit.length} из ${tracks.length}.`);
            if (partial) partial.hidden = fit.length === 0;
            return;
        }
        left = tracks.length - fit.length;
        tracks = fit;
        need = fit.reduce((sum, row) => sum + (row.size || 0), 0);
    }
    if (!tracks.length) {
        setLibraryNote(left ? "Места не хватает ни на один трек." : "Вся фонотека уже на телефоне.");
        return;
    }

    const job = { name: "", library: true, done: 0, total: tracks.length, failed: 0, stop: false,
        bytes: 0, need, started: Date.now(), lock: null };
    offline.running = job;
    setLibraryNote("");
    await keepScreenOn(job);
    renderOfflineCard();
    let full = false;
    try {
        for (const row of tracks) {
            if (job.stop) break;
            await yieldToPlayer(job);
            if (job.stop) break;
            try {
                await downloadTrack(row);
                job.bytes += row.size || 0;
            } catch (e) {
                if (isQuotaError(e)) { full = true; break; }
                job.failed += 1;
            }
            job.done += 1;
            if (job.done % MARKS_EVERY === 0) refreshOfflineMarks();
            else renderLibraryProgress(job);
        }
    } finally {
        offline.running = null;
        try { if (job.lock) await job.lock.release(); } catch (e) { /* уже отпущена */ }
        refreshOfflineMarks();
    }
    if (full) setLibraryNote("На телефоне кончилось место — скачано не всё, ничего не удалено.");
    else if (job.failed) setLibraryNote(`Не скачалось: ${job.failed}. Нажми ещё раз — докачает.`);
    else if (job.stop) setLibraryNote("");
    else if (left) setLibraryNote(`Готово: скачано ${job.done}, ещё ${left} не влезло.`);
    else setLibraryNote("Готово: вся фонотека на телефоне.");
}

function renderLibraryProgress(job) {
    const button = document.getElementById("offlineLibrary");
    if (!button) return;
    /* Карточка в «Настройках» бывает свёрнута — ход виден и в её строке. */
    document.getElementById("offlineBrief").textContent = `${job.done} из ${job.total}`;
    button.textContent = `Скачиваю ${job.done} из ${job.total} · стоп`;
    button.onclick = stopDownloading;
    button.disabled = false;
    setLibraryNote(libraryTimeLeft(job));
}

function uniqueTracks(entries) {
    const seen = new Set();
    const out = [];
    for (const entry of entries) {
        if (!entry || !entry.path || seen.has(entry.path)) continue;
        seen.add(entry.path);
        out.push(entry);
    }
    return out;
}

function setOfflineNote(text) {
    showToast(text, { owner: "offline" });
}

/* Кнопка в шапке подборки: сколько скачано и что можно сделать. */
function renderPlaylistOffline() {
    renderPlaylistProgress();
    const button = document.getElementById("playlistOffline");
    if (!button) return;
    const pl = player.playlist;
    button.hidden = !offline.supported || !pl;
    if (button.hidden) return;
    const tracks = uniqueTracks(pl.entries).filter(t => !isOutside(t));
    const have = tracks.filter(t => isDownloaded(t.path)).length;
    const job = offline.running;
    if (job && job.name === pl.name && !job.library) {
        button.textContent = `Скачиваю ${job.done} из ${job.total} · стоп`;
        button.onclick = stopDownloading;
    } else if (tracks.length && have === tracks.length) {
        button.textContent = "На телефоне ✓ · убрать";
        button.onclick = removePlaylistDownloads;
    } else {
        button.textContent = have ? `На телефон (${have} из ${tracks.length})` : "На телефон";
        button.onclick = downloadPlaylist;
        button.disabled = Boolean(job);
    }
    if (!job || (job.name === pl.name && !job.library)) button.disabled = false;
}

/* «· ещё ~N мин» по средней скорости уже скачанных; по первым двум
 * трекам цифра скачет — молчим. */
function timeLeft(job) {
    if (job.fetched < 3 || !job.waiting.size) return "";
    const minutes = (job.waiting.size * job.spent) / job.fetched / 60000;
    if (minutes < 1) return " · меньше минуты";
    if (minutes < 90) return ` · ещё ~${Math.round(minutes)} мин`;
    return ` · ещё ~${Math.round(minutes / 60)} ч`;
}

/* Строка хода под шапкой открытой подборки — пока качается именно она. */
function renderPlaylistProgress() {
    const box = document.getElementById("playlistProgress");
    if (!box) return;
    const job = offline.running;
    const pl = player.playlist;
    box.hidden = !(job && pl && job.name === pl.name && !job.library);
    if (box.hidden) return;
    box.querySelector(".playlist-progress-text").textContent = job.stop
        ? "Останавливаю…"
        : `Скачиваю: ${job.done} из ${job.total}${timeLeft(job)}`;
    box.querySelector(".playlist-progress-stop").disabled = job.stop;
    const bar = box.querySelector(".playlist-progress-bar");
    bar.setAttribute("aria-valuemax", String(job.total));
    bar.setAttribute("aria-valuenow", String(job.done));
    bar.firstElementChild.style.width = (job.total ? (100 * job.done) / job.total : 0) + "%";
}

/* Карточка в «Сервисе»: сколько скачано и сколько это места. */
async function renderOfflineCard() {
    const card = document.getElementById("offlineCard");
    if (!card) return;
    card.hidden = !offline.supported;
    if (!offline.supported) return;
    const facts = document.getElementById("offlineFacts");
    let used = "";
    try {
        const estimate = navigator.storage && navigator.storage.estimate ? await navigator.storage.estimate() : null;
        /* Меньше 0,01 ГБ — «занято 0.00 ГБ» выглядело поломкой (аудит 19.11, п. 17). */
        if (estimate && estimate.usage >= 0.005e9) used = ` · занято ${(estimate.usage / 1e9).toFixed(2)} ГБ`;
    } catch (e) { /* без цифр */ }
    const brief = document.getElementById("offlineBrief");
    if (brief) brief.textContent = offline.paths.size ? plural(offline.paths.size, "трек", "трека", "треков") : "";
    facts.textContent = offline.paths.size ? `Скачано треков: ${offline.paths.size}${used}` : "Пока ничего не скачано";
    // Надёжно ли хранится — всегда на виду: на айфоне от этого зависит, доживёт ли скачанное до завтра.
    let kept = null;
    try {
        if (navigator.storage && navigator.storage.persisted) kept = await navigator.storage.persisted();
    } catch (e) { /* не узнать */ }
    document.getElementById("offlineKept").textContent = kept === true
        ? "Хранится надёжно: браузер не сотрёт скачанное сам."
        /* Коротко: длинное объяснение про iOS читалось с трудом (тест на
         * айфоне 24.10). */
        : kept === false && openedFromHomeScreen()
            ? "Плеер открыт с экрана «Домой»: скачанное сотрётся, только если на телефоне кончится место."
            : kept === false
                ? "Браузер может стереть скачанное. Надёжнее открыть плеер с экрана «Домой»."
                : "Браузер не говорит, надёжно ли хранится скачанное.";
    document.getElementById("offlineRemoveAll").disabled = offline.paths.size === 0;
    const job = offline.running;
    const button = document.getElementById("offlineLibrary");
    if (job && job.library) {
        renderLibraryProgress(job);
    } else {
        button.textContent = "Вся фонотека на телефон";
        button.onclick = () => downloadLibrary();
        button.disabled = Boolean(job);  // идёт подборка
    }
}

/* ---------------- Прослушивания без сети ----------------
 *
 * Журнал прослушиваний без сети не отправить, а терять его жалко: по нему
 * умное перемешивание решает, что давно не звучало. Неотправленное копится
 * здесь и уходит, когда сеть вернётся. */
function queuePlay(body, response) {
    try {
        const pending = JSON.parse(localStorage.getItem(PENDING_PLAYS_KEY) || "[]");
        pending.push(body);
        localStorage.setItem(PENDING_PLAYS_KEY, JSON.stringify(pending.slice(-PENDING_PLAYS_MAX)));
    } catch (e) { return; /* приватное окно — без журнала */ }
    retryPendingPlaysLater(response);
}

/* Повтор по таймеру, а не только по «online»: сервер мог не принять при живой
 * сети (предел 60 прослушиваний в минуту — 429, компьютер спит — 502), и
 * события «online» тогда не будет. Один таймер на всё; Retry-After сервера,
 * если он есть, — иначе минута, и вдвое дольше после каждой новой неудачи
 * (до 16 минут). Без сети таймер не нужен — придёт «online»; отказ в доступе
 * (сменили токен) таймером не лечится — отправка ждёт входа (saveToken). */
let PLAY_RETRY_MS = 60 * 1000;
let playRetryTimer = null;
let playRetryFailures = 0;

function retryPendingPlaysLater(response) {
    clearTimeout(playRetryTimer);
    playRetryTimer = null;
    if (response && (response.status === 401 || response.status === 403)) return;
    /* Ответ сервера — уже доказательство связи, что бы ни говорил onLine. */
    if (!response && navigator.onLine === false) return;
    const after = response ? Number(response.headers.get("Retry-After")) : NaN;
    const backoff = PLAY_RETRY_MS * 2 ** Math.min(playRetryFailures, 4);
    playRetryFailures += 1;
    const delay = after > 0 ? Math.min(after * 1000, 10 * PLAY_RETRY_MS) : backoff;
    playRetryTimer = setTimeout(() => { playRetryTimer = null; flushPendingPlays(); }, delay);
}

/* Живое прослушивание дошло: сервер снова отвечает, накопленное уходит
 * сразу, а не по таймеру, который мог отодвинуться до 16 минут. */
function playAccepted() {
    playRetryFailures = 0;
    try { if (readPendingPlays().length) flushPendingPlays(); } catch (e) { /* без хранилища */ }
}

function readPendingPlays() {
    return JSON.parse(localStorage.getItem(PENDING_PLAYS_KEY) || "[]");
}

/* Двигает ли прослушивание колоды — как решает сервер (adder/deck.py, heard):
 * дослушанное — всегда, ранний пропуск — только при обычном перемешивании. */
function movesDecks(play) { return Boolean(play && (play.deck || !play.skipped)); }

/* Пути, чьё место в колоде изменится, когда отложенное дойдёт. Прослушивание
 * отмечает трек во всех колодах, поэтому и чужое — по пути; мимо только другой
 * круг этой же колоды. */
function pendingDeckPaths(key, round) {
    try {
        return readPendingPlays()
            .filter(p => movesDecks(p) && !(p.deck && p.deck.key === key && p.deck.round !== round))
            .map(p => p.path);
    } catch (e) { return []; /* без хранилища отложенных нет */ }
}

let flushingPlays = false;

async function flushPendingPlays() {
    if (flushingPlays || !token()) return;
    let pending;
    try { pending = readPendingPlays(); } catch (e) { return; }
    if (!pending.length) return;
    flushingPlays = true;
    let moved = false;
    try {
        while (pending.length) {
            const item = pending[0];
            const r = await fetchWithin("/api/plays", {
                method: "POST",
                headers: { ...headers(), "Content-Type": "application/json" },
                body: JSON.stringify(item),
            }, ANSWER_MS);
            /* Сервер не принял — повтор позже; 422 — битая запись, выбросить. */
            if (!r.ok && r.status !== 422) { retryPendingPlaysLater(r); break; }
            playRetryFailures = 0;
            if (r.ok && movesDecks(item)) moved = true;
            /* Перечитать: пока шёл запрос, queuePlay мог дописать новое. */
            pending = readPendingPlays();
            if (pending.length && JSON.stringify(pending[0]) === JSON.stringify(item)) pending.shift();
            localStorage.setItem(PENDING_PLAYS_KEY, JSON.stringify(pending));
        }
    } catch (e) {
        retryPendingPlaysLater();  /* сети всё ещё нет */
    } finally {
        flushingPlays = false;
    }
    /* Отложенное дошло — сервер отметил трек во всех колодах: сверка ставит
     * пропущенный на новое место, как после обычного пропуска (reportPlay).
     * Раньше он оставался вне очереди до следующей сверки. */
    if (moved) syncDeck();
}

window.addEventListener("online", () => { toppedUpAt = 0; flushPendingPlays(); reconcileDownloads().then(topUpPlaylists); });
document.addEventListener("visibilitychange", () => { if (!document.hidden) topUpPlaylists(); });

(function initOffline() {
    if (offline.supported) {
        navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => { offline.supported = false; });
        loadOfflineIndex().then(() => setTimeout(() => reconcileDownloads().then(topUpPlaylists), 15000));
    }
    flushPendingPlays();
})();
