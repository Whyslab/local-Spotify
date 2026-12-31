/* Экран «Без цензуры» — одно место на всё (adder/clean.py): что можно
 * исправить, что послушать и решить, что не нашлось и что ищется; ниже —
 * сделанные замены и треки, чьи слова ещё не сверены. Сюда ведут главная,
 * «Настройки», «Клипы», плашка плеера и «Запикано — найти чистую».
 * Файл меняет только кнопка (или выключатель «Исправлять самому»).
 * Тексты — только через textContent (данные приходят из YouTube). */

const CLIPS_PLAYLIST = "Клипы";
const CLEAN_POLL_MS = 15000;      // пока что-то ищется, а экран открыт
const CLEAN_FIXING_POLL_MS = 3000; // пока идёт «Исправить всё»
const CLEAN_ANSWER_MS = 20000;    // туннель молчит — показать «Повторить», а не ждать вечно
const CLEAN_GROUPS = [
    ["ready", "Можно исправить"],
    ["choose", "Послушай и реши"],
    ["none", "Не нашлось"],
    ["search", "Ищу"],
];

let clean = null;            // ответ /api/clean; null — ещё не приходил
let cleanLoading = null;
let cleanStale = false;      // пока ехал ответ, что-то решили — он уже не тот
let cleanFixing = false;     // видели «Исправить всё» в работе — сказать, чем кончилось
let cleanFailed = false;
let cleanTimer = 0;
let cleanDrawn = "";
let cleanFocus = "";         // трек, на который пришли по ссылке

const cleanItems = (state) => ((clean && clean.items) || []).filter(i => !state || i.state === state);
const cleanRunning = () => Boolean(clean && clean.all && clean.all.running);

/* Заголовок строки и трек подряд: «Артист — Название». */
const cleanName = (item) => (item.artist ? item.artist + " — " : "") + item.title;

function loadClean() {
    if (cleanLoading) { cleanStale = true; return cleanLoading; }
    cleanLoading = (async () => { do { cleanStale = false; await fetchClean(); } while (cleanStale); })()
        .finally(() => { cleanLoading = null; });
    return cleanLoading.then(() => {
        drawCleanEverywhere();
        if (cleanFixing && clean && !cleanRunning()) { cleanFixing = false; finishedFixing(); }
        clearTimeout(cleanTimer);
        const wait = cleanRunning() ? CLEAN_FIXING_POLL_MS
            : activeView === "viewClean" && cleanItems("search").length ? CLEAN_POLL_MS : 0;
        if (wait) cleanTimer = setTimeout(loadClean, wait);
    });
}

async function fetchClean() {
    try {
        const r = await fetchWithin("/api/clean", { headers: headers(), cache: "no-store" }, CLEAN_ANSWER_MS);
        if (!r.ok) throw new Error("Ошибка " + r.status);
        clean = await r.json();
        cleanFixing = cleanFixing || cleanRunning();
        cleanFailed = false;
        serviceLoaded("loadClean");
    } catch (e) {
        cleanFailed = true;  // что было, то и показано
        serviceLoadFailed("loadClean");
    }
}

function drawCleanEverywhere() {
    drawCleanLine();
    refreshHomeClean();
    if (activeView === "viewClean") drawClean();
}

function finishedFixing() {
    const failed = clean.all.failed.length;
    setPlayerNote(`Без цензуры: исправлено ${clean.all.done - failed}`
        + (failed ? `, не вышло ${failed} — они остались в списке.` : ". Вернуть можно там же, в «Заменено»."));
    loadUndoable();
}

/* Список нужен и плашке плеера; первому экрану — нет. */
document.addEventListener("DOMContentLoaded", () => { setTimeout(loadClean, 4000); });

/* ---------------- Что сказать одной фразой ---------------- */

function cleanSummary() {
    if (cleanRunning()) return `Исправляю: ${clean.all.done} из ${clean.all.total}. Каждый можно вернуть.`;
    const parts = [];
    const [ready, choose, search] = ["ready", "choose", "search"].map(s => cleanItems(s).length);
    if (ready) parts.push(plural(ready, "трек можно исправить", "трека можно исправить", "треков можно исправить"));
    if (choose) parts.push(plural(choose, "ждёт твоего решения", "ждут твоего решения", "ждут твоего решения"));
    if (search) parts.push(`${search} в поиске`);
    return parts.join(", ") + (parts.length ? "." : "");
}

/* Строка в «Настройках»: ждёт решения — наверху, иначе — в «Фонотеке», чтобы
 * до «Заменено» и выключателя можно было дойти всегда. */
function drawCleanLine() {
    const line = document.getElementById("serviceClean");
    if (!line || !clean) return;
    const waits = cleanItems("ready").length + cleanItems("choose").length > 0 || cleanRunning();
    const home = document.getElementById(waits ? "serviceWaiting" : "serviceLibraryRows");
    if (line.parentElement !== home) home.prepend(line);
    line.hidden = false;
    line.querySelector("span").textContent = "Без цензуры: " + (cleanSummary() || "заглушённых слов не нашлось.");
}

/* ---------------- Экран ---------------- */

function openClean(path = "") {
    cleanFocus = path;
    switchView("viewClean");
}

function showCleanView() {
    cleanDrawn = "";
    drawClean();
    loadClean();
}

/* Опрос не должен стирать то, чем человек занят: открытое окошко ссылки,
 * нажатую кнопку, вопрос «Точно?». Пересобираем, только когда данные другие. */
function drawClean() {
    const box = document.getElementById("cleanBody");
    if (!box) return;
    if (!clean) {
        cleanDrawn = "";
        put(box, cleanFailed
            ? el("div", "o-empty", "", el("p", "", "Список не загрузился — нет связи с сервером."),
                button("o-capsule", loadClean, el("span", "", "Повторить")))
            : el("p", "o-section-note", "Загружаю…"));
        return;
    }
    const now = JSON.stringify([clean, [...undoablePaths].length]);
    if (now === cleanDrawn || (openMenu && box.contains(openMenu.button))) return;
    const active = document.activeElement;
    const row = active && box.contains(active) ? active.closest("[data-clean-path]") : null;
    const opened = [...box.querySelectorAll("details[open]")].map(d => d.id);
    cleanDrawn = now;

    const parts = [cleanHead()];
    for (const [state, title] of CLEAN_GROUPS) {
        const items = cleanItems(state);
        if (!items.length) continue;
        const list = el("ul", "clean-list");
        list.append(...items.map(cleanRow));
        parts.push(el("section", "o-section", "", el("div", "o-section-head", "", el("h2", "", title)), list));
    }
    parts.push(cleanRest());
    put(box, ...parts);
    for (const id of opened) { const d = document.getElementById(id); if (d) d.open = true; }

    const target = cleanFocus || (row && row.dataset.cleanPath);
    const again = target && [...box.querySelectorAll("[data-clean-path]")].find(n => n.dataset.cleanPath === target);
    if (again) {
        again.focus({ preventScroll: true });
        if (cleanFocus) again.scrollIntoView({ block: "center" });
        cleanFocus = "";
    }
}

function cleanHead() {
    const ready = cleanItems("ready").length;
    const running = cleanRunning();
    const head = el("div", "clean-head");
    const text = cleanSummary();
    head.append(el("p", "clean-summary", text || "Заглушённых слов не нашлось."));
    if (!cleanItems().length) {
        head.append(el("p", "clean-hint",
            "Новые треки проверяю на слух ночью. Услышал запиканное сам — в меню трека есть «Запикано — найти чистую»."));
    }
    if (ready || running) {
        const all = button("o-capsule clean-all", fixAllClean,
            el("span", "", running ? "Исправляю…" : ready > 1 ? `Исправить всё (${ready})` : "Исправить"));
        all.disabled = running;
        head.append(all);
    }
    if (running) {
        const bar = document.createElement("progress");
        bar.max = clean.all.total;
        bar.value = clean.all.done;
        bar.setAttribute("aria-label", "Исправлено треков");
        head.append(bar);
    }
    head.append(el("p", "clean-hint", cleanLastCheck()));
    return head;
}

const cleanDay = (at) => new Date(at * 1000).toLocaleDateString("ru-RU", { day: "numeric", month: "long" });

function cleanLastCheck() {
    const run = clean.last_check;
    if (!run) return "";
    return `Последняя проверка на слух — ${cleanDay(run.at)}: ${plural(run.checked, "трек", "трека", "треков")}`
        + (run.left_over ? `, ещё ${run.left_over} в очереди.` : ".");
}

function cleanRow(item) {
    const li = el("li", "clean-row");
    li.dataset.cleanPath = item.path;
    li.tabIndex = -1;
    const text = el("div", "clean-text", "",
        el("b", "", item.title), el("span", "clean-artist", item.artist),
        el("p", "", item.text), el("p", "clean-offer", item.offer));
    const note = el("p", "clean-note");
    note.setAttribute("role", "status");
    const main = el("div", "clean-main");
    const more = el("div", "clean-more");

    const listen = cleanListen(item, note);
    if (listen) main.append(listen);
    if (item.state === "ready" || item.state === "choose") {
        main.append(repairButton(item.old ? "Вернуть клип" : "Исправить", "clean-fix",
            () => decideClean("replace", item, li, note), "", "r"));
    }
    if (item.retry) main.append(repairButton("Искать снова", "clean-fix", () => decideClean("retry", item, li, note)));
    if (item.heard) {
        more.append(repairButton("Слышно", "", () => decideClean("heard", item, li, note),
            "Слышно: проверка ошиблась, слово на месте"));
    }
    const link = repairButton("Ссылка", "", () => askForReplacement(link, -1, { entry: item }),
        "Ссылка: поставить свою версию");
    link.setAttribute("aria-haspopup", "dialog");
    more.append(link, repairButton("Оставить", "", () => decideClean("keep", item, li, note),
        "Оставить как есть", "k"));

    li.addEventListener("keydown", (event) => cleanKeys(event, li));
    const acts = el("div", "clean-acts", "", main.childElementCount ? main : null, more);
    li.append(labCover(item.path, THUMB_SMALL), text, acts, note);
    return li;
}

/* Сравнить — главное действие строки: пара «Сейчас | Станет» на одном месте
 * песни. У копий сверки отрывок один на обе версии: сейчас, пауза, новая. */
function cleanListen(item, note) {
    const at = (which) => `/api/clean/listen?path=${encodeURIComponent(item.path)}&which=${which}`;
    if (item.listen.length) {
        const pair = item.listen[0] === "current";
        const group = el("div", "clean-listen");
        group.setAttribute("role", "group");
        group.setAttribute("aria-label", "Послушать: " + item.title);
        item.listen.forEach((which, n) => {
            const label = pair ? (which === "current" ? "Сейчас" : "Станет")
                : item.listen.length > 1 ? `Место ${n + 1}` : "Сравнить";
            const b = repairButton(label, "clean-play", () => playExcerpt(at(which), b, note),
                pair ? "" : `${label}: сначала как сейчас, пауза, потом новая версия`);
            b.prepend(labIcon("play"));
            b.setAttribute("aria-pressed", "false");
            group.append(b);
        });
        return group;
    }
    if (item.at === null) return null;
    const b = repairButton("Место", "clean-play", () => playQueue([item], 0, "manual", null,
        { startAt: Math.max(0, item.at - 3) }), `Место: слушать с ${lengthText(Math.max(0, item.at - 3))}`);
    b.prepend(labIcon("play"));
    return el("div", "clean-listen", "", b);
}

/* Разбор без мыши: R — исправить, K — оставить, N — дальше, пробел — послушать
 * (сперва «сейчас», ещё раз — «станет»). Буквы — и та же клавиша в русской
 * раскладке. Удержанная клавиша не решает за следующий трек. */
function cleanKeys(event, li) {
    if (event.ctrlKey || event.metaKey || event.altKey || event.target.closest("form")) return;
    const key = event.key.toLowerCase();
    const press = (node) => { if (node && !node.disabled) { cleanByKey = true; node.click(); cleanByKey = false; } };
    let run = null;
    if (key === "r" || key === "к") run = () => press(li.querySelector("[aria-keyshortcuts='R']"));
    else if (key === "k" || key === "л") run = () => press(li.querySelector("[aria-keyshortcuts='K']"));
    else if (key === "n" || key === "т") run = () => nextCleanRow(li);
    else if (key === " " && event.target === li) {
        run = () => {
            const plays = [...li.querySelectorAll(".clean-play")];
            const last = plays.findIndex(b => b.dataset.last === "1");
            press(plays[(last + 1) % plays.length]);
        };
    }
    if (!run) return;
    event.preventDefault();
    event.stopPropagation();  // пробел здесь — отрывок, а не пауза плеера
    if (!event.repeat) run();
}

function nextCleanRow(li) {
    const rows = [...document.querySelectorAll("#cleanBody .clean-row")];
    const next = rows[(rows.indexOf(li) + 1) % rows.length];
    if (next) next.focus();
}

/* ---------------- Отрывок ---------------- */

let excerpt = null;  // {sound, button}
let excerptTurn = 0;

function stopExcerpt() {
    excerptTurn += 1;
    if (!excerpt) return;
    excerpt.sound.muted = true;  // иначе iOS рисует на экране блокировки его паузу (restDeck)
    excerpt.sound.pause();
    URL.revokeObjectURL(excerpt.sound.src);
    excerpt.button.setAttribute("aria-pressed", "false");
    excerpt = null;
}

async function playExcerpt(url, button, note) {
    const again = excerpt && excerpt.button === button;
    stopExcerpt();
    if (again) return;  // второе нажатие на звучащий — остановить
    note.textContent = "";
    const turn = excerptTurn;
    const askedAt = Date.now();
    for (const b of button.parentElement.children) delete b.dataset.last;
    button.dataset.last = "1";
    try {
        const r = await fetch(url, { headers: headers(), cache: "no-store" });
        if (!r.ok) throw new Error("Отрывок не загрузился");
        const blob = await r.blob();
        if (turn !== excerptTurn) return;  // нажали другой — звучит последний
        if (pressedLongAgo(askedAt)) return;
        /* Плеер — на паузу: два звука сразу не сравнить. */
        if (!player.audio.paused) player.audio.pause();
        excerpt = { sound: new Audio(URL.createObjectURL(blob)), button };
        button.setAttribute("aria-pressed", "true");
        excerpt.sound.onended = stopExcerpt;
        await excerpt.sound.play();
    } catch (e) {
        if (turn !== excerptTurn) return;
        stopExcerpt();
        note.textContent = humanError(e);
    }
}

/* ---------------- Решения ---------------- */

let cleanByKey = false;  // решение пришло с клавиатуры

async function decideClean(what, item, li, note) {
    const byKey = cleanByKey;
    stopExcerpt();
    for (const b of li.querySelectorAll("button")) b.disabled = true;
    note.textContent = what === "replace" ? "Исправляю — несколько секунд…" : "";
    let answer;
    try {
        answer = await postDecision("/api/clean/" + what, item.path);
    } catch (e) {
        for (const b of li.querySelectorAll("button")) b.disabled = false;
        note.textContent = humanError(e);
        await loadClean();
        // Отказ сам изменил список («ищу заново») — строки с причиной уже нет.
        if (!note.isConnected) setPlayerNote(`«${item.title}»: ${humanError(e)}`);
        return;
    }
    if (li.contains(document.activeElement) || document.activeElement === document.body) {
        const rows = [...document.querySelectorAll("#cleanBody .clean-row")];
        const next = rows[rows.indexOf(li) + 1] || rows[rows.indexOf(li) - 1];
        cleanFocus = what === "retry" ? item.path : next ? next.dataset.cleanPath : "";
    }
    if (what === "replace") {
        await cleanFixed(item, answer);
    } else if (what === "keep") {
        setPlayerNoteAction(`«${item.title}» остаётся как есть`, "Отменить", async () => {
            try { await postDecision("/api/clean/again", item.path); } catch (e) { setPlayerNote(humanError(e)); }
            await loadClean();
        });
    } else if (what === "heard") {
        setPlayerNote(`Запомнил: в «${item.title}» слово слышно.`);
    }
    await loadClean();
    /* Разбор подряд с клавиатуры: следующий звучит сам, без лишнего нажатия. */
    const next = document.activeElement;
    if (byKey && what !== "retry" && activeView === "viewClean" && next && next.matches(".clean-row")) {
        const play = next.querySelector(".clean-play");
        if (play) play.click();
    }
}

/* Файл уже новый: сказать, дать вернуть, обновить играющее. */
async function cleanFixed(item, answer) {
    undoablePaths.add(item.path);
    const note = (answer.note || "Исправлено").replace(/^./, c => c.toLowerCase());
    setPlayerNoteAction(`«${item.title}»: ${note}`, "Вернуть", () => undoReplacement(item.path, item.title));
    await applyReplacement(item.path, item.path);
}

async function fixAllClean() {
    try {
        clean.all = await postDecision("/api/clean/replace-all", "");
        cleanFixing = true;
    } catch (e) { setPlayerNote(humanError(e)); }
    drawCleanEverywhere();
    await loadClean();
}

async function setCleanByItself(box) {
    box.disabled = true;
    try {
        const r = await fetch("/api/settings", {
            method: "PUT",
            headers: { ...headers(), "Content-Type": "application/json" },
            body: JSON.stringify({ clean_by_itself: box.checked }),
        });
        if (!r.ok) throw new Error("Не сохранилось");
        clean.auto = (await r.json()).clean_by_itself;
    } catch (e) { setPlayerNote(humanError(e)); }
    box.checked = clean.auto;
    box.disabled = false;
    await loadClean();
}

/* ---------------- Низ экрана: выключатель, заменено, не сверено ---------------- */

function cleanRest() {
    const box = el("section", "o-section clean-rest");
    const auto = document.createElement("input");
    auto.type = "checkbox";
    auto.className = "switch";
    auto.id = "cleanAuto";
    auto.setAttribute("role", "switch");
    auto.checked = clean.auto;
    auto.onchange = () => setCleanByItself(auto);
    box.append(el("label", "switch-row", "",
        el("span", "", "", el("b", "", "Исправлять самому"),
            el("small", "", "Найденное и сверенное меняется без кнопки. Сомнительное всё равно спрошу, вернуть можно любое.")),
        auto));

    const { items, bytes } = clean.replaced;
    if (items.length) {
        const list = el("ul", "clean-plain");
        list.append(...items.map(item => cleanPlainRow(item, "заменён " + cleanDay(item.at),
            repairButton("Вернуть", "ghost", async () => {
                await undoReplacement(item.path, item.title);
                await loadClean();
            }, "Вернуть прежний звук: " + item.title))));
        const drop = repairButton(`Стереть старый звук (${megabytes(bytes)})`, "ghost clean-drop", () => askDropOldSound(drop, bytes));
        box.append(cleanFold("cleanReplaced", `Заменено: ${plural(items.length, "трек", "трека", "треков")}`,
            el("p", "clean-hint", "Каждый можно вернуть, пока старый звук не стёрт."), list, drop));
    }
    if (clean.unchecked.length) {
        const list = el("ul", "clean-plain");
        list.append(...clean.unchecked.map(item => cleanPlainRow(item,
            item.why + (item.next_at ? " · снова " + cleanDay(item.next_at) : ""),
            repairButton("Запикано", "ghost", () => askCleanVersion(item), "Запикано — найти чистую: " + item.title),
            /* Инструментал или текста не будет — не ждать вечно. */
            repairButton("Не нужно", "ghost", async () => {
                try { await postDecision("/api/clean/keep", item.path); } catch (e) { setPlayerNote(humanError(e)); }
                await loadClean();
            }, "Не нужно сверять: " + item.title))));
        box.append(cleanFold("cleanUnchecked", `Слова не сверены: ${plural(clean.unchecked.length, "трек", "трека", "треков")}`,
            el("p", "clean-hint", "Ещё нет текста по времени. Появится — сверю сам."), list));
    }
    return box;
}

function cleanFold(id, title, ...body) {
    const fold = el("details", "clean-fold", "", el("summary", "", title), ...body);
    fold.id = id;
    return fold;
}

function cleanPlainRow(item, about, ...buttons) {
    return el("li", "", "", el("div", "", cleanName(item), el("small", "", about)), ...buttons);
}

function megabytes(bytes) {
    return `${Math.max(1, Math.round(bytes / 1048576))} МБ`;
}

/* Второе нажатие — в течение 8 секунд; без confirm(): он останавливает страницу. */
function askDropOldSound(button, bytes) {
    if (button.dataset.sure === "1") { dropOldSound(button); return; }
    button.dataset.sure = "1";
    button.classList.add("danger");
    button.textContent = "Точно? Вернуть будет нельзя — стереть";
    setTimeout(() => {
        if (!button.isConnected || button.disabled) return;
        delete button.dataset.sure;
        button.classList.remove("danger");
        button.textContent = `Стереть старый звук (${megabytes(bytes)})`;
    }, 8000);
}

async function dropOldSound(button) {
    button.disabled = true;
    try {
        const { freed } = await postDecision("/api/clean/drop-old-sound", "");
        undoablePaths = new Set();
        setPlayerNote(`Старый звук стёрт: освободилось ${megabytes(freed)}.`);
    } catch (e) {
        button.disabled = false;
        setPlayerNote(humanError(e));
    }
    await loadClean();
}

/* ---------------- Главная и «Клипы» ---------------- */

/* На главной — только когда есть что решить или идёт замена. */
function homeCleanSection(counts) {
    const running = Boolean(counts.all && counts.all.running);
    if (!clean && !counts.ready && !counts.choose && !running) return null;
    if (clean && !cleanItems("ready").length && !cleanItems("choose").length && !cleanRunning()) return null;
    if (!clean) loadClean();
    const note = el("p", "o-section-note", clean ? cleanSummary() : homeCleanCounts(counts));
    note.id = "homeCleanNote";
    return labSection("Без цензуры", { label: "Открыть", run: () => openClean() }, note);
}

function homeCleanCounts({ ready, choose }) {
    const n = ready + choose;
    return n ? `${plural(n, "трек ждёт", "трека ждут", "треков ждут")} решения.` : "Исправляю…";
}

function refreshHomeClean() {
    const note = document.getElementById("homeCleanNote");
    if (note && clean) note.textContent = cleanSummary() || "Всё исправлено.";
}

/* «Клипы» — очередь этого экрана: сюда же кладут трек руками, чтобы служба
 * поискала ему чистую версию. Зовётся из renderPlaylist. */
function renderClipsNote() {
    const box = document.getElementById("playlistRepair");
    if (!box) return;
    const mine = activeView === "viewPlaylist" && player.playlist && player.playlist.name === CLIPS_PLAYLIST;
    box.hidden = !mine;
    if (!mine) { box.replaceChildren(); return; }
    put(box, el("span", "", "Каждому треку отсюда ищу версию без цензуры. Исправленный уходит из подборки сам."),
        button("ghost", () => openClean(), document.createTextNode("Без цензуры")));
}

/* ---------------- Плашка в плеере и «Запикано» ---------------- */

/* Играет трек, которому чистая версия уже есть, — сказать и дать «Исправить».
 * Раз за загрузку на трек, только сверенные: не надоедать. */
const offeredClean = new Set();

function offerCleanVersion(track) {
    const item = track && cleanItems("ready").find(i => i.path === track.path);
    if (!item || offeredClean.has(item.path) || cleanRunning()) return;
    offeredClean.add(item.path);
    const at = /\d+:\d\d/.exec(item.text);
    setPlayerNoteAction(`Здесь заглушено слово${at ? " на " + at[0] : ""} — есть чистая версия`, "Исправить",
        () => fixFromPlayer(item));
}

async function fixFromPlayer(item) {
    setPlayerNote("Исправляю — несколько секунд…");
    try {
        await cleanFixed(item, await postDecision("/api/clean/replace", item.path));
    } catch (e) { setPlayerNote(humanError(e)); }
    await loadClean();
}

async function askCleanVersion(track) {
    const { title } = trackNames(track);
    /* Уже на экране — показать его строку: послушать и решить. */
    if (cleanItems().some(i => i.path === track.path)) { openClean(track.path); return; }
    try {
        await postDecision("/api/clean/search", track.path);
        setPlayerNoteAction(`Ищу чистую версию «${title}»`, "Открыть", () => openClean(track.path));
        await loadClean();
    } catch (e) { setPlayerNote(humanError(e)); }
}
