/* Починка звука: «Откатить замену», «Проверка звука» в Настройках и ответ
 * «на слух» после замены по ссылке. Заглушённые слова — в clean.js.
 * Тексты — только через textContent (данные приходят из YouTube). */

function repairButton(label, cls, onclick, full = "", key = "") {
    const b = document.createElement("button");
    b.type = "button";
    b.className = cls;
    b.textContent = label;
    /* Полное имя начинается с того, что на кнопке: голосом зовут по надписи. */
    if (full) { b.title = full; b.setAttribute("aria-label", full); }
    if (key) {
        b.title = `${full || label} (${key.toUpperCase()})`;
        b.setAttribute("aria-keyshortcuts", key.toUpperCase());
    }
    b.onclick = onclick;
    return b;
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

/* ---------------- Проверка звука ----------------
 * Служба меряет каждый новый файл и плохому ищет ту же запись получше
 * (adder/soundcheck.py). Здесь — что осталось плохим и что она заменила. */

let soundChecks = { checked: 0, total: 0, bad: [], fixed: [] };

async function loadSoundChecks() {
    if (!document.getElementById("serviceSound")) return;
    try {
        const r = await fetch("/api/sound", { headers: headers(), cache: "no-store" });
        if (!r.ok) { serviceLoadFailed("loadSoundChecks"); return; }
        soundChecks = await r.json();
    } catch (e) { serviceLoadFailed("loadSoundChecks"); return; /* без сети — что было, то и показано */ }
    drawSoundChecks();
    serviceLoaded("loadSoundChecks");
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
