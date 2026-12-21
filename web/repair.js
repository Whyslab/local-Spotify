/* «Починка» — карточки над треками «Клипов» (adder/repair.py, этап 3 плана
 * 19.11.2026). Трек положили в «Клипы» — служба в фоне ищет другие версии
 * той же песни, сравнивает их с файлом и пишет, что не так и какая версия
 * лучше. Здесь это видно и решается: «послушать место» у обеих версий,
 * «Заменить», «Вставить ссылку», «Оставить как есть».
 * Тексты — только через textContent (данные приходят из YouTube). */

const REPAIR_PLAYLIST = "Клипы";
const REPAIR_POLL_MS = 15000;
const REPAIR_KINDS = { studio: "студийная", clip: "официальный клип", upload: "чужая загрузка" };

let repairItems = [];
let repairTimer = null;
let repairLoading = null;
let repairSound = null;

function repairOnScreen() {
    return activeView === "viewPlaylist" && player.playlist && player.playlist.name === REPAIR_PLAYLIST;
}

async function loadRepairs() {
    if (repairLoading) return repairLoading;
    repairLoading = (async () => {
        try {
            const r = await fetch("/api/repairs", { headers: headers(), cache: "no-store" });
            if (!r.ok) return;
            const data = await r.json();
            repairItems = data.items || [];
        } catch (e) {
            /* без сети — покажем, что было */
        }
    })().finally(() => { repairLoading = null; });
    return repairLoading;
}

/* Зовётся из renderPlaylist: у «Клипов» — карточки, у остальных — ничего. */
async function renderRepairs() {
    const box = document.getElementById("playlistRepair");
    if (!box) return;
    clearTimeout(repairTimer);
    if (!repairOnScreen()) {
        box.hidden = true;
        box.replaceChildren();
        return;
    }
    await loadRepairs();
    if (!repairOnScreen()) return;
    drawRepairs(box);
    if (repairItems.some(i => i.status === "queued" || i.status === "working")) {
        repairTimer = setTimeout(renderRepairs, REPAIR_POLL_MS);
    }
}

function drawRepairs(box) {
    box.hidden = !repairItems.length;
    if (!repairItems.length) { box.replaceChildren(); return; }
    const head = document.createElement("div");
    head.className = "repair-head";
    const title = document.createElement("h3");
    title.textContent = "Починка";
    const hint = document.createElement("p");
    hint.textContent = "Служба ищет другие версии каждого трека отсюда и сравнивает их со звуком в фонотеке. "
        + "После замены трек сам уходит из «Клипов».";
    head.append(title, hint);
    box.replaceChildren(head, ...repairItems.map(repairCard));
}

function repairEntry(path) {
    const entries = (player.playlist && player.playlist.entries) || [];
    return entries.find(e => e.path === path) || { path, title: path };
}

function repairLine(cls, text) {
    const p = document.createElement("p");
    p.className = cls;
    p.textContent = text;
    return p;
}

function repairButton(label, cls, onclick, full = "") {
    const b = document.createElement("button");
    b.type = "button";
    b.className = cls;
    b.textContent = label;
    /* Полное имя начинается с того, что на кнопке: голосом зовут по надписи. */
    if (full) { b.title = full; b.setAttribute("aria-label", full); }
    b.onclick = onclick;
    return b;
}

function repairCard(item) {
    const card = document.createElement("div");
    card.className = "confirm repair-card";
    card.dataset.repairPath = item.path;
    const names = trackNames(repairEntry(item.path));
    const name = document.createElement("div");
    name.className = "track-title";
    name.textContent = names.title;
    const who = document.createElement("div");
    who.className = "track-artist";
    who.textContent = names.artist || "";
    card.append(name, who);

    const note = repairLine("repair-note", "");
    const row = document.createElement("div");
    row.className = "row wrap repair-actions";

    if (item.auto && item.reason) card.appendChild(repairLine("repair-why", "Положила служба: " + item.reason));

    if (item.status === "queued" || item.status === "working") {
        card.appendChild(repairLine("repair-status",
            item.status === "working" ? "Ищу и сравниваю версии…"
                : (item.error ? "Жду: " + item.error : "В очереди — версии ищутся в фоне, по одной, без спешки.")));
    } else if (item.status === "failed") {
        card.appendChild(repairLine("repair-status", "Не вышло: " + (item.error || "неизвестная ошибка")));
        row.appendChild(repairButton("Повторить", "ghost", () => repairAction("retry", item, card, note)));
    } else if (item.status === "ready") {
        const problems = item.problems || [];
        if (problems.length) {
            const list = document.createElement("ul");
            list.className = "repair-problems";
            for (const p of problems) {
                const li = document.createElement("li");
                li.textContent = p.text;
                list.appendChild(li);
            }
            card.appendChild(list);
        } else if (item.compared) {
            card.appendChild(repairLine("repair-status", "Явных проблем не нашлось."));
        }
        if (item.lyrics_note) card.appendChild(repairLine("repair-why", "Текст: " + item.lyrics_note));
        const best = (item.candidates || []).find(c => c.video_id === item.best);
        if (best) {
            const kind = REPAIR_KINDS[best.kind] || best.kind;
            const length = best.duration ? " · " + formatTime(best.duration) : "";
            card.appendChild(repairLine("repair-best",
                (item.better ? "Лучшая версия: " : "Другая версия: ") + kind + " «" + (best.title || "") + "»" + length));
            if (!item.better) card.appendChild(repairLine("repair-why", "Не очевидно, что она лучше, — решай на слух."));
            const listen = item.listen || {};
            const at = item.place ? " (" + formatTime(item.place.at) + ")" : "";
            if (listen.current) row.appendChild(repairButton("▶ Сейчас", "ghost", () => repairListen(item.path, "current", note), "▶ Сейчас" + at));
            /* Не совпала по звуку — её «то же место» посчитано по случайному
             * сдвигу: кусок кандидата был бы не про то. */
            const matched = best.same !== false;
            if (listen.candidate && matched) row.appendChild(repairButton("▶ Кандидат", "ghost", () => repairListen(item.path, "candidate", note)));
            row.appendChild(repairButton("Заменить", item.better ? "ghost repair-main" : "ghost", () => repairAction("replace", item, card, note)));
        } else {
            card.appendChild(repairLine("repair-status", "Других версий не нашлось — вставь ссылку сам."));
        }
    }
    /* Коротко (ревью 20.12, п. 21): «Вставить ссылку» и «Оставить как есть»
     * на айфоне занимали по строке каждая, и 13 треков — 6 экранов. Полные
     * слова — в подсказке и для экранного диктора. */
    row.appendChild(repairButton("Ссылка", "ghost", () => repairPasteLink(item.path, note), "Ссылка: вставить другую версию"));
    row.appendChild(repairButton("Оставить", "ghost", () => repairAction("keep", item, card, note), "Оставить как есть"));
    card.append(row, note);
    return card;
}

function repairListen(path, which, note) {
    return playExcerpt("/api/repairs/listen?path=" + encodeURIComponent(path) + "&which=" + which, note);
}

let excerptTurn = 0;

async function playExcerpt(url, note) {
    note.textContent = "";
    const turn = ++excerptTurn;  // нажал два раза подряд — звучит последний
    try {
        const r = await fetch(url, { headers: headers(), cache: "no-store" });
        if (!r.ok) throw new Error("Кусок не загрузился");
        const sound = URL.createObjectURL(await r.blob());
        if (turn !== excerptTurn) { URL.revokeObjectURL(sound); return; }
        if (repairSound) { repairSound.pause(); URL.revokeObjectURL(repairSound.src); }
        /* Плеер — на паузу: два звука сразу не сравнить. */
        if (!player.audio.paused) player.audio.pause();
        repairSound = new Audio(sound);
        await repairSound.play();
    } catch (e) {
        note.textContent = humanError(e);
    }
}

async function repairAction(what, item, card, note) {
    for (const b of card.querySelectorAll("button")) b.disabled = true;
    note.textContent = what === "replace" ? "Заменяю…" : "";
    try {
        const r = await fetch("/api/repairs/" + what, {
            method: "POST",
            headers: { ...headers(), "Content-Type": "application/json" },
            body: JSON.stringify({ path: item.path, video_id: item.best || "" }),
        });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(data.detail || "Не вышло");
        /* Играет или стоит в очереди — звук и длина новые (как после
         * «Заменить по ссылке»). */
        if (what === "replace" && typeof applyReplacement === "function") await applyReplacement(item.path, item.path);
        /* Записка — после перезагрузки: openPlaylist её стирает. */
        await openPlaylist(REPAIR_PLAYLIST);
        if (what === "replace") setPlaylistNote((data.note || "Заменено") + ". Трек убран из «Клипов».");
        else if (what === "keep") setPlaylistNote("Оставлен как есть и убран из «Клипов».");
    } catch (e) {
        for (const b of card.querySelectorAll("button")) b.disabled = false;
        note.textContent = humanError(e);
    }
}

/* «Вставить ссылку» — тот же «Заменить по ссылке», что в «⋯» строки. */
function repairPasteLink(path, note) {
    const rows = document.querySelectorAll("#playlistTracks .playlist-track");
    const row = Array.from(rows).find(r => r.dataset.trackPath === path);
    const more = row && row.querySelector("button[aria-haspopup='menu']");
    if (!row || !more) { note.textContent = "Строки трека не видно — сбрось поиск по подборке."; return; }
    row.scrollIntoView({ block: "center" });
    askForReplacement(more, Number(row.dataset.index));
}

/* ---------------- Откатить замену ----------------
 * Пункт «⋯» у треков, чью замену помнит служба: оригинал лежит рядом. Список
 * спрашивается раз за загрузку и после каждой замены. */

let undoablePaths = new Set();

async function loadUndoable() {
    try {
        const r = await fetch("/api/repairs/undoable", { headers: headers(), cache: "no-store" });
        if (r.ok) undoablePaths = new Set((await r.json()).paths);
    } catch (e) { /* без сети — пункта просто нет */ }
}

/* Не сразу: первому экрану список не нужен. */
document.addEventListener("DOMContentLoaded", () => { setTimeout(loadUndoable, 3000); });

const canUndoReplacement = (track) => Boolean(track && undoablePaths.has(track.path));

function askUndoReplacement(track) {
    const { title } = trackNames(track);
    setPlayerNoteAction(`Вернуть «${title}», какой она была до замены?`, "Вернуть", () => undoReplacement(track.path, title));
}

async function undoReplacement(path, title) {
    setPlayerNote("Возвращаю…");
    try {
        await postDecision("/api/repairs/undo", path);
        undoablePaths.delete(path);
        await applyReplacement(path, path);
        setPlayerNote(`«${title}» — снова прежняя версия`);
    } catch (e) {
        setPlayerNote(humanError(e));
    }
}

async function postDecision(url, path) {
    const r = await fetch(url, {
        method: "POST",
        headers: { ...headers(), "Content-Type": "application/json" },
        body: JSON.stringify({ path }),
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.detail || "Не вышло");
    return data;
}

/* ---------------- Без цензуры ----------------
 * Треки с заглушёнными словами, для которых есть чистая копия
 * (adder/uncensored.py): «Настройки» → «Фонотека». По одному: послушал отрывок
 * — решил — следующий. Файл меняется только кнопкой «Заменить». */

let uncensoredItems = [];
let uncensoredAt = 0;
let uncensoredAll = { running: false };

/* Чем трек попал в список (ревью 20.12, п. 9): «готово» меняется и кнопкой
 * «Заменить все», остальное — только послушав. */
const UNCENSORED_KIND = {
    ready: "Слово заглушено, чистая версия сверена.",
    edit: "Запись перемонтирована: сверено, но лучше послушать.",
    listen: "Сверка не уверена — решает ухо.",
};
const uncensoredReady = () => uncensoredItems.filter(i => i.kind === "ready");

async function loadUncensored() {
    const line = document.getElementById("serviceUncensored");
    if (!line) return;
    try {
        const r = await fetch("/api/uncensored", { headers: headers(), cache: "no-store" });
        if (!r.ok) { serviceLoadFailed("loadUncensored"); return; }
        serviceLoaded("loadUncensored");
        const data = await r.json();
        uncensoredItems = data.items;
        uncensoredAll = data.all || { running: false };
        if (uncensoredAll.running) watchReplaceAll();
    } catch (e) { serviceLoadFailed("loadUncensored"); return; /* без сети — что было, то и показано */ }
    uncensoredAt = Math.min(uncensoredAt, Math.max(uncensoredItems.length - 1, 0));
    drawUncensored();
}

function toggleUncensored() {
    const box = document.getElementById("uncensoredCard");
    box.hidden = !box.hidden;
    if (box.hidden && repairSound) repairSound.pause();
    drawUncensored();
}

function drawUncensored() {
    const line = document.getElementById("serviceUncensored");
    const box = document.getElementById("uncensoredCard");
    const left = uncensoredItems.length;
    const open = !box.hidden;
    line.hidden = !left && !open;
    const word = plural(left, "трек", "трека", "треков");
    const ready = uncensoredReady().length;
    line.querySelector("span").textContent = uncensoredAll.running
        ? `Заменяю без цензуры: ${uncensoredAll.done} из ${uncensoredAll.total}…`
        : left ? `${word} с заглушёнными словами — есть версии без цензуры`
            + (ready && ready < left ? `, ${ready} готовы к замене.` : ".")
        : "Все треки без цензуры разобраны.";
    drawReplaceAll(line, ready);
    const toggle = line.querySelector("button[aria-controls]");
    toggle.textContent = open ? "Свернуть" : "Послушать";
    toggle.setAttribute("aria-expanded", String(open));
    /* Кнопка видна всегда, когда есть что разбирать: «Отменить» у последнего
     * трека возвращает его в список при свёрнутой карточке, и прежнее
     * «спрятать» оставалось (ревью 20.12, п. 16). */
    toggle.hidden = false;
    if (!open) { box.replaceChildren(); return; }
    if (!left) { box.replaceChildren(); box.hidden = true; toggle.hidden = true; return; }
    toggle.hidden = false;
    box.replaceChildren(uncensoredCard(uncensoredItems[uncensoredAt], uncensoredAt + 1, left));
}

function uncensoredCard(item, number, total) {
    const card = document.createElement("div");
    card.className = "confirm repair-card";
    card.tabIndex = -1;
    const name = document.createElement("div");
    name.className = "track-title";
    name.textContent = item.title;
    const who = document.createElement("div");
    who.className = "track-artist";
    who.textContent = item.artist;
    const note = repairLine("repair-note", "");
    note.setAttribute("role", "status");
    const listen = document.createElement("div");
    listen.className = "row wrap";
    for (let n = 0; n < item.clips; n += 1) {
        const query = `path=${encodeURIComponent(item.path)}&n=${n}`;
        listen.appendChild(repairButton(item.clips > 1 ? `▶ Отрывок ${n + 1}` : "▶ Отрывок", "ghost uncensored-clip",
            () => playExcerpt("/api/uncensored/listen?" + query, note)));
    }
    const decide = document.createElement("div");
    decide.className = "row wrap";
    decide.append(
        item.old_clip
            ? repairButton("Вернуть клип", "ghost repair-main", () => decideUncensored("replace", item, card, note))
            : repairButton("Заменить", "ghost repair-main", () => decideUncensored("replace", item, card, note)),
        repairButton(item.old_clip ? "Оставить как есть" : "Оставить мою", "ghost", () => decideUncensored("keep", item, card, note)));
    if (total > 1) {
        decide.append(repairButton("Следующий", "ghost", () => {
            uncensoredAt = (uncensoredAt + 1) % uncensoredItems.length;
            drawUncensored();
            focusUncensored();
        }));
    }
    /* Ревью 20.12, п. 11: решение одной клавишей, без мыши. Буквы — и
     * латиница, и та же клавиша в русской раскладке. Enter не решает:
     * удержанный, он решал бы и за следующий трек. */
    card.addEventListener("keydown", (event) => {
        if (event.ctrlKey || event.metaKey || event.altKey) return;
        const key = event.key.toLowerCase();
        if (!["r", "к", "k", "л", "n", "т", " "].includes(key) && !/^[1-9]$/.test(key)) return;
        /* Пробел здесь — отрывок, а не «играть/пауза» плеера (рецензия 21.12). */
        event.stopPropagation();
        if (event.repeat) { event.preventDefault(); return; }
        const press = (label) => {
            const b = [...card.querySelectorAll("button")].find(x => x.textContent.startsWith(label));
            if (b && !b.disabled) { event.preventDefault(); b.click(); }
        };
        if (key === "r" || key === "к") press(item.old_clip ? "Вернуть" : "Заменить");
        else if (key === "k" || key === "л") press("Оставить");
        else if (key === "n" || key === "т") press("Следующий");
        else if (key === " " || /^[1-9]$/.test(key)) {
            const n = key === " " ? 0 : Number(key) - 1;
            const clips = card.querySelectorAll(".uncensored-clip");
            if (clips[n]) { event.preventDefault(); clips[n].click(); }
        }
    });
    for (const [label, key] of [[item.old_clip ? "Вернуть" : "Заменить", "R"], ["Оставить", "K"], ["Следующий", "N"]]) {
        const b = [...decide.querySelectorAll("button")].find(x => x.textContent.startsWith(label));
        if (b) { b.title = `${b.textContent} (${key})`; b.setAttribute("aria-keyshortcuts", key); }
    }
    card.append(repairLine("repair-why", [`${number} из ${total}`, UNCENSORED_KIND[item.kind]].filter(Boolean).join(" · ")), name, who,
        repairLine("repair-status", item.why.charAt(0).toUpperCase() + item.why.slice(1)),
        repairLine("repair-why", (item.old_clip
            ? "В отрывке сначала то, что играет сейчас, пауза, потом твой прежний клип."
            : "В отрывке сначала ваша версия, пауза, потом без цензуры.") + " С клавиатуры: R, K, N и пробел — подсказка на кнопках."),
        listen, decide, note);
    return card;
}

/* «Заменить все» — только «готовые»; каждый можно вернуть из «Заменено»
 * (решение владельца 20.12: только по кнопке, но можно все разом). */
function drawReplaceAll(line, ready) {
    let all = line.querySelector(".uncensored-all");
    if (!all) {
        all = repairButton("", "ghost uncensored-all", replaceAllUncensored);
        line.querySelector("button[aria-controls]").before(all);
    }
    all.hidden = !ready && !uncensoredAll.running;
    all.disabled = uncensoredAll.running;
    all.textContent = uncensoredAll.running ? "Заменяю…" : `Заменить все готовые (${ready})`;
}

let uncensoredPoll = 0;
let uncensoredPolling = false;

async function replaceAllUncensored() {
    try {
        uncensoredAll = await postDecision("/api/uncensored/replace-all", "");
    } catch (e) { setPlayerNote(humanError(e)); return; }
    drawUncensored();
    if (typeof refreshHomeUncensored === "function") refreshHomeUncensored();
    watchReplaceAll();
}

/* Ход «Заменить все» виден и после перезагрузки, и на другом устройстве:
 * опрос заводит любая загрузка списка, где замена идёт (рецензия 21.12). */
function watchReplaceAll() {
    if (uncensoredPoll) return;
    uncensoredPoll = setInterval(async () => {
        if (uncensoredPolling) return;
        uncensoredPolling = true;
        try { await loadUncensored(); } finally { uncensoredPolling = false; }
        if (typeof refreshHomeUncensored === "function") refreshHomeUncensored();
        if (uncensoredAll.running) return;
        clearInterval(uncensoredPoll);
        uncensoredPoll = 0;
        const failed = (uncensoredAll.failed || []).length;
        setPlayerNote(`Без цензуры: заменено ${uncensoredAll.done - failed}`
            + (failed ? `, не вышло ${failed} — они остались в списке.` : ". Вернуть — в «Настройках» → «Заменено»."));
        await loadUndoable();
        await loadReplaced();
    }, 3000);
}

/* Карточку пересобрали — фокус клавиатуры на ней самой: на кнопке удержанный
 * Enter решил бы и за следующий трек. */
function focusUncensored(play = true) {
    const card = document.querySelector("#uncensoredCard .repair-card");
    if (!card) return;
    card.focus({ preventScroll: true });
    /* Разбор подряд (ревью 20.12, п. 11): следующий трек сразу звучит —
     * первым отрывком, без лишнего нажатия. */
    const first = card.querySelector(".uncensored-clip");
    const onScreen = activeView === "viewService" && !document.getElementById("uncensoredCard").hidden;
    if (play && first && onScreen) first.click();
}

async function decideUncensored(what, item, card, note) {
    for (const b of card.querySelectorAll("button")) b.disabled = true;
    if (repairSound) repairSound.pause();
    note.textContent = what === "replace" ? "Заменяю — несколько секунд…" : "";
    try {
        await postDecision("/api/uncensored/" + what, item.path);
    } catch (e) {
        for (const b of card.querySelectorAll("button")) b.disabled = false;
        note.textContent = humanError(e);
        return;
    }
    uncensoredItems = uncensoredItems.filter(i => i.path !== item.path);
    if (uncensoredAt >= uncensoredItems.length) uncensoredAt = 0;
    drawUncensored();
    focusUncensored();
    if (what === "replace") {
        undoablePaths.add(item.path);
        setPlayerNoteAction(`«${item.title}» — теперь без цензуры`, "Вернуть", () => undoReplacement(item.path, item.title));
        await applyReplacement(item.path, item.path);
    } else {
        setPlayerNoteAction(`«${item.title}» остаётся как есть`, "Отменить", async () => {
            try {
                await postDecision("/api/uncensored/again", item.path);
                await loadUncensored();
            } catch (e) { setPlayerNote(humanError(e)); }
        });
    }
}

/* ---------------- Проверка звука ----------------
 * Служба меряет каждый новый файл и плохому ищет ту же запись получше
 * (adder/soundcheck.py). Здесь — что осталось плохим и что она заменила. */

let soundChecks = { checked: 0, total: 0, bad: [], fixed: [] };

async function loadSoundChecks() {
    if (!document.getElementById("serviceSound")) return;
    try {
        const r = await fetch("/api/sound", { headers: headers(), cache: "no-store" });
        if (!r.ok) { serviceLoadFailed("loadSoundChecks"); return; }
        serviceLoaded("loadSoundChecks");
        soundChecks = await r.json();
    } catch (e) { serviceLoadFailed("loadSoundChecks"); return; /* без сети — что было, то и показано */ }
    drawSoundChecks();
}

function toggleSoundChecks() {
    const box = document.getElementById("soundChecks");
    box.hidden = !box.hidden;
    drawSoundChecks();
}

function soundCheckNext(item) {
    if (item.state === "own") return "файл не с YouTube — замену не ищу";
    if (item.state === "kept") return "прежняя версия возвращена тобой";
    if (item.state === "old") return "замену ещё не искал";
    if (item.state === "search") return "ищу ту же запись получше";
    if (item.state === "replaced") return "заменён, лучше не нашлось";
    const day = new Date(item.next_at * 1000).toLocaleDateString("ru-RU", { day: "numeric", month: "long" });
    return "лучше не нашлось, поищу снова " + day;
}

function soundCheckRow(item, about, button) {
    const li = document.createElement("li");
    const text = document.createElement("div");
    text.textContent = item.artist ? item.artist + " — " + item.title : item.title;
    const small = document.createElement("small");
    small.textContent = about;
    text.appendChild(small);
    li.appendChild(text);
    if (button) li.appendChild(button);
    return li;
}

function soundUndoButton(item) {
    const b = repairButton("Вернуть", "ghost", () => undoSoundCheck(item));
    b.setAttribute("aria-label", "Вернуть прежний звук: " + item.title);
    return b;
}

function soundCheckList(title, rows) {
    const head = document.createElement("h3");
    head.textContent = title;
    const list = document.createElement("ul");
    list.append(...rows);
    return [head, list];
}

function drawSoundChecks() {
    const { checked, total, bad, fixed } = soundChecks;
    const line = document.getElementById("serviceSound");
    const box = document.getElementById("soundChecks");
    const toggle = line.querySelector("button");
    const some = bad.length + fixed.length > 0;
    line.hidden = !checked;
    /* Плохой звук ждёт решения, хороший — просто сведение (ревью 20.12, п. 22). */
    const home = document.getElementById(bad.length ? "serviceWaiting" : "serviceLibraryRows");
    if (line.parentElement !== home) home.append(line, box);
    const parts = [bad.length
        ? `Звук испорчен у источника: ${plural(bad.length, "трек", "трека", "треков")}.`
        : "Звук проверен: плохих треков нет."];
    if (fixed.length) parts.push(`Заменено той же записью получше: ${fixed.length}.`);
    if (checked < total) parts.push(`Проверено ${checked} из ${total}.`);
    line.querySelector("span").textContent = parts.join(" ");
    if (!some) box.hidden = true;
    toggle.hidden = !some;
    toggle.textContent = box.hidden ? "Показать" : "Свернуть";
    toggle.setAttribute("aria-expanded", String(!box.hidden));
    if (box.hidden) { box.replaceChildren(); return; }
    const content = [];
    if (fixed.length) {
        content.push(...soundCheckList("Заменено", fixed.map(item => soundCheckRow(item, "было: " + item.was.join(", "),
            soundUndoButton(item)))));
    }
    if (bad.length) {
        const [head, list] = soundCheckList("Звук испорчен",
            bad.map(item => soundCheckRow(item, item.problems.join(", ") + " · " + soundCheckNext(item))));
        content.push(head);
        if (bad.some(item => item.state === "old")) {
            content.push(repairButton("Поискать замену", "ghost", searchOldSound));
        }
        content.push(list);
    }
    box.replaceChildren(...content);
}

async function searchOldSound() {
    try {
        const { queued } = await postDecision("/api/sound/search", "");
        setPlayerNote(`Ищу замену: ${plural(queued, "трек", "трека", "треков")}. Это идёт в фоне, по одному.`);
    } catch (e) { setPlayerNote(humanError(e)); }
    await loadSoundChecks();
}

async function undoSoundCheck(item) {
    await undoReplacement(item.path, item.title);
    await loadSoundChecks();
}

/* ---------------- Заменено ----------------
 * Ревью 20.12, п. 15: «Вернуть» в записке жило 12 секунд, потом откат был
 * только в меню трека — надо было помнить, какой менял. Здесь все замены,
 * которые можно вернуть. П. 40: старый звук держит место, по сроку его не
 * чистить (на нём держится «Вернуть») — только этой кнопкой, в два нажатия. */

let replacedState = { items: [], bytes: 0 };

async function loadReplaced() {
    if (!document.getElementById("serviceReplaced")) return;
    try {
        const r = await fetch("/api/repairs/replaced", { headers: headers(), cache: "no-store" });
        if (!r.ok) { serviceLoadFailed("loadReplaced"); return; }
        serviceLoaded("loadReplaced");
        replacedState = await r.json();
    } catch (e) { serviceLoadFailed("loadReplaced"); return; }
    drawReplaced();
}

function toggleReplaced() {
    const box = document.getElementById("replacedList");
    box.hidden = !box.hidden;
    drawReplaced();
}

function megabytes(bytes) {
    return `${Math.max(1, Math.round(bytes / 1048576))} МБ`;
}

function drawReplaced() {
    const { items, bytes } = replacedState;
    const line = document.getElementById("serviceReplaced");
    const box = document.getElementById("replacedList");
    const toggle = line.querySelector("button[aria-controls]");
    line.hidden = !items.length;
    line.querySelector("span").textContent =
        `Заменено: ${plural(items.length, "трек", "трека", "треков")} — каждый можно вернуть.`;
    if (!items.length) box.hidden = true;
    toggle.textContent = box.hidden ? "Показать" : "Свернуть";
    toggle.setAttribute("aria-expanded", String(!box.hidden));
    if (box.hidden) { box.replaceChildren(); return; }
    const day = (at) => new Date(at * 1000).toLocaleDateString("ru-RU", { day: "numeric", month: "long" });
    const list = document.createElement("ul");
    list.append(...items.map(item => {
        const back = repairButton("Вернуть", "ghost", async () => {
            await undoReplacement(item.path, item.title);
            await loadReplaced();
            await loadSoundChecks();
        });
        back.setAttribute("aria-label", "Вернуть прежний звук: " + item.title);
        return soundCheckRow(item, "заменён " + day(item.at), back);
    }));
    const drop = repairButton(`Старый звук не нужен — стереть (${megabytes(bytes)})`, "ghost", () => askDropOldSound(drop));
    box.replaceChildren(list, drop);
}

/* Второе нажатие — в течение 8 секунд; без confirm(): он останавливает страницу. */
function askDropOldSound(button) {
    if (button.dataset.sure === "1") { dropOldSound(button); return; }
    button.dataset.sure = "1";
    button.classList.add("danger");
    button.textContent = "Точно? Вернуть будет нельзя — стереть";
    setTimeout(() => {
        if (!button.isConnected || button.disabled) return;
        delete button.dataset.sure;
        button.classList.remove("danger");
        button.textContent = `Старый звук не нужен — стереть (${megabytes(replacedState.bytes)})`;
    }, 8000);
}

async function dropOldSound(button) {
    button.disabled = true;
    try {
        const { freed } = await postDecision("/api/repairs/drop-old-sound", "");
        undoablePaths = new Set();
        setPlayerNote(`Старый звук стёрт: освободилось ${megabytes(freed)}.`);
    } catch (e) {
        button.disabled = false;
        setPlayerNote(humanError(e));
    }
    await loadReplaced();
    await loadSoundChecks();
}

/* ---------------- Плашка в плеере ----------------
 * Ревью 20.12, п. 4: играет трек, для которого чистая версия уже есть, —
 * сразу видно и рядом «Заменить». Один раз за загрузку на трек: не надоедать.
 * Только «готовые»: «послушать самому» — их ~130, плашка звучала бы на каждом. */

const offeredClean = new Set();

function offerCleanVersion(track) {
    const item = track && uncensoredItems.find(i => i.path === track.path);
    if (!item || item.kind !== "ready" || offeredClean.has(item.path) || uncensoredAll.running) return;
    offeredClean.add(item.path);
    const at = (/тише: ([\d:, ]+)/.exec(item.why) || [])[1];
    const where = at ? ` на ${at.trim().replace(/,\s*$/, "")}` : "";
    if (item.kind === "ready") {
        setPlayerNoteAction(`Здесь заглушено слово${where} — есть версия без цензуры`, "Заменить",
            () => replaceFromPlayer(item));
    } else {
        setPlayerNoteAction(`Возможно, здесь заглушено слово — есть версия без цензуры`, "Сравнить", () => {
            uncensoredAt = Math.max(0, uncensoredItems.indexOf(item));
            openUncensoredInSettings();
        });
    }
}

async function replaceFromPlayer(item) {
    setPlayerNote("Заменяю — несколько секунд…");
    try {
        await postDecision("/api/uncensored/replace", item.path);
    } catch (e) { setPlayerNote(humanError(e)); return; }
    uncensoredItems = uncensoredItems.filter(i => i.path !== item.path);
    undoablePaths.add(item.path);
    drawUncensored();
    setPlayerNoteAction(`«${item.title}» — теперь без цензуры`, "Вернуть", () => undoReplacement(item.path, item.title));
    await applyReplacement(item.path, item.path);
}

/* Список нужен плашке и без «Настроек»: не сразу — первому экрану он не нужен. */
document.addEventListener("DOMContentLoaded", () => { setTimeout(loadUncensored, 4000); });

/* «Запикано — найти чистую» (ревью 20.12, п. 3): было пять-шесть нажатий и
 * ссылка, найденная самому. Чистая уже скачана — меняется сразу, как плашкой;
 * нет — трек уходит в «Клипы», служба ищет сама. */
async function askCleanVersion(track) {
    const { title } = trackNames(track);
    /* Чистая копия уже есть — показать её карточку: послушать и решить, а не
     * менять молча за пунктом «найти» (рецензия 21.12). */
    const known = uncensoredItems.indexOf(uncensoredItems.find(i => i.path === track.path));
    if (known >= 0) { uncensoredAt = known; openUncensoredInSettings(); return; }
    try {
        const { playlist, already } = await postDecision("/api/repairs/queue", track.path);
        setPlayerNote(already ? `«${title}» уже в «${playlist}» — чистая версия ищется.`
            : `Ищу чистую версию «${title}» — найденное появится в «${playlist}».`);
    } catch (e) { setPlayerNote(humanError(e)); }
}

/* ---------------- Слова не сверены ----------------
 * Ревью 20.12, п. 6: YouTube Music не ответил или у песни нет текста по
 * времени — трек ложился без сверки, и предупреждение жило только в карточке
 * загрузки. Здесь он виден, пока служба сама не сверит. */

let uncheckedItems = [];

async function loadUnchecked() {
    if (!document.getElementById("serviceUnchecked")) return;
    try {
        const r = await fetch("/api/repairs/unchecked", { headers: headers(), cache: "no-store" });
        if (!r.ok) { serviceLoadFailed("loadUnchecked"); return; }
        serviceLoaded("loadUnchecked");
        uncheckedItems = (await r.json()).items;
    } catch (e) { serviceLoadFailed("loadUnchecked"); return; }
    drawUnchecked();
}

function toggleUnchecked() {
    const box = document.getElementById("uncheckedList");
    box.hidden = !box.hidden;
    drawUnchecked();
}

function drawUnchecked() {
    const line = document.getElementById("serviceUnchecked");
    const box = document.getElementById("uncheckedList");
    const toggle = line.querySelector("button[aria-controls]");
    line.hidden = !uncheckedItems.length;
    line.querySelector("span").textContent =
        `Слова не сверены: ${plural(uncheckedItems.length, "трек", "трека", "треков")} — проверю снова сам.`;
    if (!uncheckedItems.length) box.hidden = true;
    toggle.textContent = box.hidden ? "Показать" : "Свернуть";
    toggle.setAttribute("aria-expanded", String(!box.hidden));
    if (box.hidden) { box.replaceChildren(); return; }
    const day = (at) => new Date(at * 1000).toLocaleDateString("ru-RU", { day: "numeric", month: "long" });
    const list = document.createElement("ul");
    list.append(...uncheckedItems.map(item => {
        const search = repairButton("Запикано", "ghost", () => askCleanVersion(item));
        search.setAttribute("aria-label", "Запикано — найти чистую: " + item.title);
        /* Инструментал или текста не будет — не ждать вечно (рецензия 21.12). */
        const drop = repairButton("Не нужно", "ghost", async () => {
            try { await postDecision("/api/repairs/keep", item.path); } catch (e) { setPlayerNote(humanError(e)); }
            await loadUnchecked();
        });
        drop.setAttribute("aria-label", "Не сверять: " + item.title);
        const when = item.next_at ? " · снова " + day(item.next_at) : "";
        const row = soundCheckRow(item, item.why + when, search);
        row.appendChild(drop);
        return row;
    }));
    box.replaceChildren(list);
}


/* «Послушай» (ревью 20.12, п. 2): ночью модель не услышала слово там, где
 * оно стоит в тексте, а соседние слова услышала. Сама проверка ничего не
 * меняет: «Запикано» — служба ищет чистую версию, «Слышно» — проверка
 * ошиблась (это тоже запоминается — по таким ответам правят пороги). */
let earItems = [];

async function loadEar() {
    if (!document.getElementById("serviceEar")) return;
    try {
        const r = await fetch("/api/ear", { headers: headers(), cache: "no-store" });
        if (!r.ok) { serviceLoadFailed("loadEar"); return; }
        serviceLoaded("loadEar");
        earItems = (await r.json()).items;
    } catch (e) { serviceLoadFailed("loadEar"); return; }
    drawEar();
}

function toggleEar() {
    const box = document.getElementById("earList");
    box.hidden = !box.hidden;
    drawEar();
}

function drawEar() {
    const line = document.getElementById("serviceEar");
    const box = document.getElementById("earList");
    const toggle = line.querySelector("button[aria-controls]");
    line.hidden = !earItems.length;
    line.querySelector("span").textContent =
        `Послушай: ${plural(earItems.length, "трек", "трека", "треков")} — похоже, слово заглушено.`;
    if (!earItems.length) box.hidden = true;
    toggle.textContent = box.hidden ? "Показать" : "Свернуть";
    toggle.setAttribute("aria-expanded", String(!box.hidden));
    if (box.hidden) { box.replaceChildren(); return; }
    const list = document.createElement("ul");
    list.append(...earItems.map(item => {
        const word = item.words[0];
        const more = item.words.length > 1 ? ` (и ещё ${item.words.length - 1})` : "";
        const about = `«${word.word}» на ${lengthText(word.at)}${more}: ${word.line}`;
        const listen = repairButton("Слушать", "ghost", () => listenToWord(item, word.at));
        listen.setAttribute("aria-label", `Слушать с ${lengthText(Math.max(0, word.at - 3))}: ${item.title}`);
        const muted = repairButton("Запикано", "ghost", () => decideEar(item, "muted"));
        muted.setAttribute("aria-label", "Запикано — найти чистую: " + item.title);
        const heard = repairButton("Слышно", "ghost", () => decideEar(item, "heard"));
        heard.setAttribute("aria-label", "Слово слышно, проверка ошиблась: " + item.title);
        const row = soundCheckRow(item, about, listen);
        row.append(muted, heard);
        return row;
    }));
    box.replaceChildren(list);
}

function listenToWord(item, at) {
    /* За три секунды до слова: успеть услышать, что вокруг. */
    playQueue([{ path: item.path, title: item.title, artist: item.artist }], 0, "manual", null,
        { startAt: Math.max(0, at - 3) });
}

let earDeciding = false;

async function decideEar(item, verdict) {
    if (earDeciding) return;  // двойное нажатие — одно решение
    earDeciding = true;
    try {
        const r = await fetch("/api/ear/decide", {
            method: "POST",
            headers: { ...headers(), "Content-Type": "application/json" },
            body: JSON.stringify({ path: item.path, verdict }),
        });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(data.detail || "Не записалось");
        setPlayerNote(verdict === "muted"
            ? `Ищу чистую версию «${item.title}» — найденное появится в «Клипах».`
            : `Запомнил: в «${item.title}» слово слышно.`);
    } catch (e) { setPlayerNote(humanError(e)); }
    finally { earDeciding = false; }
    await loadEar();
}

/* Новая запись по ссылке — сразу на слух (ревью 20.12, п. 29): служба
 * проверяет, слышно ли слово, которое глушат, и ответ приходит следом за
 * «Заменено». Нечего проверять (нет текста по времени, нет таких слов) —
 * молчим. До четырёх минут: модель грузится, а ночная проверка держит очередь. */
const EAR_POLL_MS = 10000;
const EAR_POLL_LIMIT = 24;

async function watchEar(path, what) {
    for (let i = 0; i < EAR_POLL_LIMIT; i++) {
        await new Promise(resolve => setTimeout(resolve, EAR_POLL_MS));
        let found;
        try {
            const r = await fetch("/api/ear/track?path=" + encodeURIComponent(path), { headers: headers(), cache: "no-store" });
            if (!r.ok) return;
            found = await r.json();
        } catch (e) { continue; }
        if (!found.state) return;
        if (found.state === "asked" || found.state === "checking") continue;
        if (found.state !== "clean" && found.state !== "flagged") {
            /* failed, skipped: ночь этот же файл не перепроверит — не обещать. */
            showNotice(`${what}: на слух проверить не вышло.`);
            return;
        }
        if (found.muted.length) {
            const w = found.muted[0];
            showNotice(`${what}: похоже, и здесь заглушено «${w.word}» на ${lengthText(w.at)}. Откатить — в меню трека.`);
        } else if (found.heard.length) {
            showNotice(`${what}: слово «${found.heard[0]}» слышно.`);
        }
        return;
    }
    showNotice(`${what}: на слух проверю ночью.`);
}
