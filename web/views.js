/* Экраны «Обложки» (с 01.10.2026): главная, артисты, альбомы, артист,
 * альбом, настроение, все подборки, поиск — и навигация между ними.
 *
 * Вид взят из варианта «Обложка» (лаборатория web/design/, удалена 08.10.2026),
 * а работа — прежняя: треки играет player.js (playQueue), строки трека —
 * libraryRow из app.js со своим «⋯», обложки — loadTrackCover и
 * loadPlaylistCover. Здесь только раскладка и переходы.
 *
 * Всё из тегов и названий — через textContent: ключ доступа лежит в
 * localStorage этой же страницы.
 */

/* ---------------- Мелочи ---------------- */

const SVG_NS = "http://www.w3.org/2000/svg";
const LAB_ICONS = {
    play: [["path", { d: "M7 4.5v15l12.5-7.5z", fill: "currentColor", stroke: "none" }]],
    shuffle: [["path", { d: "M16 3h5v5M4 20 21 3M21 16v5h-5M15 15l6 6M4 4l5 5" }]],
    back: [["path", { d: "m14.5 5-7 7 7 7" }]],
    chevron: [["path", { d: "m9.5 5 7 7-7 7" }]],
    add: [["path", { d: "M12 5v14M5 12h14" }]],
    search: [["circle", { cx: "11", cy: "11", r: "6.5" }], ["path", { d: "m16 16 4.5 4.5" }]],
};

function labIcon(name) {
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("class", "icon");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("aria-hidden", "true");
    for (const [tag, attrs] of LAB_ICONS[name] || []) {
        const node = document.createElementNS(SVG_NS, tag);
        for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
        svg.appendChild(node);
    }
    return svg;
}

/* el("div", "class", "текст", дети…) — текст всегда текстом. */
function el(tag, cls, text, ...kids) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null && text !== "") node.textContent = text;
    for (const kid of kids) if (kid) node.appendChild(kid);
    return node;
}

function button(cls, onclick, ...kids) {
    const b = el("button", cls, "", ...kids);
    b.type = "button";
    b.onclick = onclick;
    return b;
}

/* replaceChildren без пустых мест: null в списке детей становится текстом
 * «null» прямо на странице. */
function put(box, ...parts) {
    box.replaceChildren(...parts.filter(Boolean));
    return box;
}

function hueOf(text) {
    let x = 0;
    for (let i = 0; i < text.length; i++) x = (x * 31 + text.charCodeAt(i)) >>> 0;
    return x % 360;
}

/* Квадрат обложки. Пока картинки нет — цветная заглушка по имени артиста,
 * чтобы сетка не мигала серым. */
function labCover(path, size, seed, round) {
    const box = el("div", "o-cover" + (round ? " is-round" : ""));
    box.style.setProperty("--ph-hue", String(hueOf(seed || path || "?")));
    if (path) loadTrackCover(box, path, size || THUMB_LARGE);
    return box;
}

function labPlaylistCover(name) {
    const box = el("div", "o-cover o-cover-letter");
    box.style.setProperty("--ph-hue", String(hueOf(name)));
    loadPlaylistCover(box, name);
    return box;
}

/* Фото артиста (своё или из Deezer, /api/artist-photo), а нет его — обложка
 * трека, как было. Просим, только когда картинка подъезжает к экрану: в
 * списке артистов их три сотни, и первый раз служба спрашивает Deezer. */
function labArtistCover(name, fallbackPath, size, round) {
    const box = el("div", "o-cover" + (round ? " is-round" : ""));
    box.style.setProperty("--ph-hue", String(hueOf(name || fallbackPath || "?")));
    const job = (signal) => artistPhotoQueue(box, () => artistPhotoUrl(name, size, signal), signal).then((url) => {
        // Ушла с экрана, или отменили общий с другой копией запрос — попросит снова.
        if ((signal && signal.aborted) || url === ARTIST_PHOTO_ABORTED) return false;
        if (!box.isConnected) return true;
        if (url) {
            const img = document.createElement("img");
            img.alt = "";
            img.src = url;
            box.replaceChildren(img);
        } else if (fallbackPath) {
            return fetchTrackCover(box, fallbackPath, size || THUMB_LARGE, signal);
        }
        return true;
    });
    whenCoverVisible(box, job);
    return box;
}

/* Не больше двух фото за раз. Браузер держит к службе шесть соединений, а
 * первый показ фото — это вопрос к Deezer (не чаще раза в 0,15 с): быстро
 * пролистанный список из трёх сотен артистов занял бы все шесть, и звук
 * ждал бы в очереди за картинками. Ушедшую со страницы картинку не просим,
 * а ушедшую с экрана (signal) — отменяем, и в очереди, и в пути: иначе она
 * держала место до ответа Deezer, а видимые строки ждали за ней. */
const artistPhotoWaiting = [];
/* Ответ очереди «запрос отменён» — не «фото нет»: две копии одного артиста
 * делят запрос, и ушедшая с экрана отменяет его у оставшейся. */
const ARTIST_PHOTO_ABORTED = {};
let artistPhotoBusy = 0;

function artistPhotoQueue(box, ask, signal) {
    return new Promise((resolve) => {
        const entry = { box, ask, resolve, signal };
        artistPhotoWaiting.push(entry);
        if (signal) signal.addEventListener("abort", () => {
            const at = artistPhotoWaiting.indexOf(entry);
            if (at >= 0) { artistPhotoWaiting.splice(at, 1); resolve(null); }
        }, { once: true });
        nextArtistPhoto();
    });
}

function nextArtistPhoto() {
    while (artistPhotoBusy < 2 && artistPhotoWaiting.length) {
        const { box, ask, resolve, signal } = artistPhotoWaiting.shift();
        if (!box.isConnected || (signal && signal.aborted)) { resolve(null); continue; }
        artistPhotoBusy += 1;
        ask().catch((error) => (error && error.name === "AbortError" ? ARTIST_PHOTO_ABORTED : null)).then((url) => {
            artistPhotoBusy -= 1;
            resolve(url);
            nextArtistPhoto();
        });
    }
}

function artistPhotoUrl(name, size, signal) {
    return coverUrl(`artist:${name}:${size || 0}`,
        "/api/artist-photo?name=" + encodeURIComponent(name) + "&size=" + (size || 0), signal);
}

/* Шапку поменяли — все размеры её фото в памяти страницы устарели. */
function forgetArtistPhoto(name) {
    for (const key of [...coverUrls.keys()]) {
        if (key.startsWith(`artist:${name}:`)) forgetCover(key);
    }
}

function tracksWord(n) { return plural(n, "трек", "трека", "треков"); }

function mainArtist(t) {
    return ((t.albumartist || t.artist || "").split(" • ")[0] || "").trim() || "Без артиста";
}

/* ---------------- Вся фонотека ----------------
 *
 * Главной, артистам и поиску нужна фонотека целиком (1134 строки — 300 КБ),
 * а не первые двести строк списка треков. Берём раз в минуту. */
let labTracks = null;
let labTracksAt = 0;
let labTracksPromise = null;

/* stale: индекс старше минуты отдать сразу, а свежий качать в фоне. Так —
 * только поиску: после минуты простоя первая буква ждала всю фонотеку
 * (384 КБ). Остальным — свежий: страница артиста сразу после скачивания
 * иначе показала бы его без нового трека. */
function labIndex(stale = false) {
    if (labTracks && Date.now() - labTracksAt < 60000) return Promise.resolve(labTracks);
    if (labTracksPromise) return stale && labTracks ? Promise.resolve(labTracks) : labTracksPromise;
    labTracksPromise = fetch("/api/library?limit=100000&sort=new", { headers: headers() })
        .then((r) => (r.ok ? r.json() : labTracks || []))
        .then((rows) => {
            labTracks = rows;
            labTracksAt = Date.now();
            return rows;
        })
        .catch(() => labTracks || [])
        .finally(() => { labTracksPromise = null; });
    return stale && labTracks ? Promise.resolve(labTracks) : labTracksPromise;
}

function groupArtists(rows) {
    const map = new Map();
    for (const t of rows) {
        const name = mainArtist(t);
        let a = map.get(name);
        if (!a) map.set(name, (a = { name, tracks: [], cover: t.path }));
        a.tracks.push(t);
    }
    return [...map.values()].sort((x, y) => RU_ORDER_BASE.compare(x.name, y.name));
}

/* Артисты и альбомы выборки — один раз на выборку: поиск пересобирал их на
 * каждую букву, с сортировкой всей фонотеки (B5). Только для чтения. */
const labGroupsOf = new WeakMap();

function labGroups(rows) {
    let groups = labGroupsOf.get(rows);
    if (!groups) {
        groups = { artists: groupArtists(rows), albums: groupIntoAlbums(rows) };
        labGroupsOf.set(rows, groups);
    }
    return groups;
}

function libraryTotalNote() {
    if (labTracks) return tracksWord(labTracks.length);
    /* Фонотеку целиком ещё не брали (сразу после перезагрузки) — возьмём и
     * допишем число, когда придёт. */
    labIndex().then((rows) => {
        const note = document.getElementById("libraryModeNote");
        if (note && libraryMode === "tracks" && !searchText()) note.textContent = tracksWord(rows.length);
    });
    return "";
}

/* ---------------- Переходы и «назад» ----------------
 *
 * Страницы артиста, альбома, настроения и подборки — шаг в истории браузера:
 * «назад» на телефоне (жест, кнопка) ведёт туда, откуда пришли, а не уводит
 * со страницы. Разделы верхнего уровня (вкладки) историю не копят. */
const LAB_PAGES = ["viewArtist", "viewAlbum", "viewMood", "viewPlaylist"];
let pendingPush = null;
let restoringScroll = null;

/* Прокручивается окно (телефон) или середина (компьютер). */
function scroller() {
    return window.matchMedia("(min-width: 1100px)").matches
        ? document.getElementById("views")
        : (document.scrollingElement || document.documentElement);
}

function samePage(a, b) {
    return !!a && !!b && a.view === b.view && a.name === b.name && a.key === b.key
        && a.artist === b.artist && a.album === b.album;
}

/* Раздел верхнего уровня (вкладка, пункт панели) — тоже запись истории, но
 * не новая: текущая переписывается тем, где мы теперь. Иначе «назад» после
 * смены вкладки возвращал в раздел, из которого ушли давным-давно. */
function recordTop() {
    const st = history.state;
    if (st && st.playerOpen) return;
    if (LAB_PAGES.includes(activeView)) return;
    const here = { lab: true, depth: depthOf(st), view: activeView, mode: libraryMode };
    try { history.replaceState(here, ""); } catch (e) { /* без истории */ }
}

/* Глубина записи: 0 — та, с которой приложение открылось. «Назад» на странице
 * идёт по истории, только если под записью есть наша; иначе history.back()
 * уводил из приложения, а iOS показывала снимок пустой стартовой страницы —
 * белый экран. */
function depthOf(st) {
    return st && typeof st.depth === "number" ? st.depth : 0;
}

function deeper(state) {
    return Object.assign({ lab: true, depth: depthOf(history.state) + 1 }, state);
}

function pushPage(state) {
    /* Большой плеер только что попросил history.back(): запись сейчас
     * затёрлась бы его возвратом. Запишем, когда возврат случится. */
    if (window.sheetBackPending) { pendingPush = state; return; }
    const st = history.state;
    /* Та же страница (двойное нажатие, перезагрузка) — новой записи нет. */
    if (st && st.lab && samePage(st, state)) return;
    try {
        /* Где были и докуда прокрутили — в текущую запись, чтобы «назад»
         * вернул туда же. */
        if (!(st && st.playerOpen)) {
            const here = st && st.lab ? st : { lab: true, depth: 0, view: activeView, mode: libraryMode };
            history.replaceState(Object.assign({}, here, { scroll: scroller().scrollTop }), "");
        }
        history.pushState(deeper(state), "");
    } catch (e) { /* без истории */ }
    /* Новая страница — с начала, а не с места, докуда листали прежнюю. */
    restoringScroll = 0;
}

/* Где остановились в каждом разделе — до перезагрузки страницы. */
const tabScroll = new Map();
const tabKey = (id) => (id === "viewLibrary" ? id + ":" + libraryMode : id);

function rememberScroll() {
    if (LAB_PAGES.includes(activeView) || ["viewSearch", "viewAdd", "viewLyrics"].includes(activeView)) return;
    tabScroll.set(tabKey(activeView), scroller().scrollTop);
}

/* Нажали вкладку раздела, в котором и стоим, — плавно наверх, как в iOS. Уже
 * наверху — обычное нажатие (главная обновит находки). */
document.addEventListener("click", (event) => {
    const tab = event.target instanceof Element && event.target.closest(".tabbar .tab, .side-item[data-nav]");
    if (!tab || event.defaultPrevented) return;
    const [view, mode] = tab.dataset.nav.split(" ")[0].split(":");
    if (view !== activeView || (mode && mode !== libraryMode) || scroller().scrollTop < 8) return;
    event.preventDefault();
    event.stopPropagation();
    const smooth = window.matchMedia("(prefers-reduced-motion: no-preference)").matches;
    scroller().scrollTo({ top: 0, behavior: smooth ? "smooth" : "auto" });
}, true);

/* «Треки», «Артисты», «Альбомы» — каждый на своём месте. */
async function restoreTabScroll(drawn) {
    const key = tabKey(activeView);
    await drawn;
    if (tabKey(activeView) !== key) return;
    restoringScroll = tabScroll.get(tabKey(activeView)) || 0;
    applyScroll();
}

/* Прокрутку ставим, когда страница уже нарисована. */
function applyScroll() {
    if (restoringScroll === null) return;
    const y = restoringScroll;
    restoringScroll = null;
    requestAnimationFrame(() => { scroller().scrollTop = y; });
}

function goBack(fallback) {
    const st = history.state;
    if (st && st.lab && depthOf(st) > 0) history.back();
    else switchView(fallback || "viewHome");
}

window.addEventListener("popstate", () => {
    /* «Назад» закрыл раскрытый плеер (look.js): страница под ним не менялась,
     * и место в списке остаётся. */
    if (window.sheetClosedByBack) {
        window.sheetClosedByBack = false;
        recordTop();
        return;
    }
    if (window.sheetBackPending) {
        window.sheetBackPending = false;
        if (pendingPush) {
            const state = pendingPush;
            pendingPush = null;
            try { history.pushState(deeper(state), ""); } catch (e) { /* без истории */ }
        } else {
            /* Пока плеер сворачивался, успели сменить раздел («показать,
             * откуда играет») — запись должна знать, где мы теперь. */
            recordTop();
        }
        return;
    }
    labTicket += 1;
    const st = history.state;
    if (st && st.playerOpen) return;
    if (st && st.lab) {
        restoringScroll = typeof st.scroll === "number" ? st.scroll : 0;
        showPage(st);
        return;
    }
    if (LAB_PAGES.includes(activeView)) switchView(lastBrowseView || "viewHome");
});

function showPage(st) {
    if (!LAB_PAGES.includes(st.view)) {
        if (st.view === "viewLibrary" && st.mode && st.mode !== libraryMode) setLibraryMode(st.mode);
        if (activeView !== st.view) switchView(st.view);
        else applyScroll();
        return;
    }
    if (st.view === "viewArtist") renderArtistPage(st.name);
    else if (st.view === "viewAlbum") renderAlbumPage(st.artist, st.album);
    else if (st.view === "viewMood") renderMoodPage(st.key);
    else if (st.view === "viewPlaylist") {
        if (activeView === "viewPlaylist" && player.playlist && player.playlist.name === st.name) applyScroll();
        else openPlaylistPlain(st.name).then(applyScroll);
    }
}

/* Подборка — тоже страница: оборачиваем player.js-овский openPlaylist. */
const openPlaylistPlain = openPlaylist;
openPlaylist = function (name, ...rest) {
    const same = activeView === "viewPlaylist" && player.playlist && player.playlist.name === name;
    if (!same) pushPage({ view: "viewPlaylist", name });
    return openPlaylistPlain(name, ...rest).then((ok) => { applyScroll(); return ok; });
};

/* Подборка, открытая при запуске, — не шаг вглубь, а то, с чего начали:
 * запись та же, стартовая. Новая запись поверх пустой ещё страницы и давала
 * белый экран на жест «назад». */
function openPlaylistAtBoot(name) {
    try { history.replaceState({ lab: true, depth: 0, view: "viewPlaylist", name }, ""); } catch (e) { /* без истории */ }
    return openPlaylistPlain(name).then((ok) => {
        /* Подборки уже нет — запись о ней не оставляем: «назад» вёл бы в никуда. */
        if (!ok) recordTop();
        applyScroll();
        return ok;
    });
}

/* Переименовали открытую подборку — запись истории под новым именем, иначе
 * «назад» к ней искал бы старое. */
const renamePlaylistPlain = renamePlaylist;
renamePlaylist = async function (...args) {
    const before = player.playlist && player.playlist.name;
    const result = await renamePlaylistPlain(...args);
    const after = player.playlist && player.playlist.name;
    const st = history.state;
    if (before && after && before !== after && st && st.view === "viewPlaylist" && st.name === before) {
        try { history.replaceState(Object.assign({}, st, { name: after }), ""); } catch (e) { /* без истории */ }
    }
    return result;
};

function openLibrary(mode) {
    if (libraryMode !== mode) setLibraryMode(mode);
    if (activeView !== "viewLibrary") switchView("viewLibrary");
    else { syncNav(); recordTop(); }
}

/* «+» в заголовке: в «Подборках» — новая подборка, иначе — добавить музыку. */
function topAddClick(anchor) {
    if (activeView === "viewPlaylists") askNewPlaylist(anchor);
    else switchView("viewAdd");
}

/* Подсветка разделов: в data-nav — список экранов, «viewLibrary:artists» —
 * фонотека в режиме артистов. */
function syncNav() {
    /* Кнопки «Слушать / Перемешать» фонотеки — только у треков, как в варианте. */
    const lib = document.getElementById("viewLibrary");
    if (lib) lib.dataset.mode = libraryMode;
    const add = document.getElementById("topAdd");
    if (add) {
        const label = activeView === "viewPlaylists" ? "Новая подборка" : "Добавить музыку";
        add.setAttribute("aria-label", label);
        add.title = label;
    }
    for (const node of document.querySelectorAll("[data-nav]")) {
        const on = node.dataset.nav.split(" ").some((token) => {
            const [view, mode] = token.split(":");
            return view === activeView && (!mode || mode === libraryMode);
        });
        node.classList.toggle("is-active", on);
        if (on) node.setAttribute("aria-current", "page"); else node.removeAttribute("aria-current");
    }
    /* Подборка в левой панели подсвечена, только пока открыта её страница:
     * раньше подсветка оставалась на последней открытой и горела рядом с
     * «Главной» или «Артистами», как будто под мышью. */
    const open = railOpenPlaylist();
    for (const item of document.querySelectorAll(".rail-item")) {
        const on = item.getAttribute("aria-label") === open;
        item.classList.toggle("is-active", on);
        if (on) item.setAttribute("aria-current", "page"); else item.removeAttribute("aria-current");
    }
}

/* Поле фильтра одно (#librarySearch): в фонотеке оно под заголовком, в
 * подборке — под её шапкой, где заголовка раздела нет. */
function placeFilter(id) {
    const field = document.querySelector(".search");
    if (!field) return;
    if (id === "viewPlaylist") {
        const head = document.querySelector("#viewPlaylist .playlist-head");
        if (head && field.previousElementSibling !== head) head.after(field);
    } else if (!field.closest(".topbar")) {
        document.querySelector(".topbar").appendChild(field);
    }
}

function onViewShown(id) {
    placeFilter(id);
    paintPageTint();
    followTitle();
    /* Каждый заход на главную — новые находки. */
    if (id === "viewHome") showFinds(true);
    if (id === "viewPlaylists") renderPlaylistsGrid(true);
    if (id === "viewSearch") renderSearch(true);
    if (id === "viewStats") renderStats();
    if (!LAB_PAGES.includes(id)) {
        /* Ушли в раздел — недогруженная страница артиста не вернёт сюда. */
        labTicket += 1;
        recordTop();
        /* Раздел открывается там, где его оставили; при возврате «назад» —
         * с места из записи истории (restoringScroll ставит popstate). Поиск и
         * «Добавить» — с начала: там важнее поле сверху. */
        if (restoringScroll === null) restoringScroll = tabScroll.get(tabKey(id)) || 0;
        applyScroll();
    } else {
        applyScroll();
    }
}

/* ---------------- Общие куски ---------------- */

function labSection(title, action, ...body) {
    const head = el("div", "o-section-head", "", el("h2", "", title));
    if (action) head.appendChild(button("o-link", action.run, document.createTextNode(action.label)));
    return el("section", "o-section", "", head, ...body);
}

function labShelf(items, cls) {
    const shelf = el("div", "o-shelf " + (cls || ""));
    for (const item of items) shelf.appendChild(item);
    return shelf;
}

function labCard(coverEl, title, sub, onclick, cls) {
    const card = button("o-card " + (cls || ""), onclick, coverEl, el("span", "o-card-title", title));
    if (sub) card.appendChild(el("span", "o-card-sub", sub));
    return card;
}

function capsule(label, iconName, onclick, id) {
    const b = button("o-capsule", onclick, labIcon(iconName), el("span", "", label));
    if (id) b.id = id;
    return b;
}

/* Строки трека — те же, что в фонотеке (с «⋯»), номер — для альбома. */
function labRows(tracks, numbered, ownArtist) {
    const list = el("div", "rows o-rows" + (numbered ? " is-numbered" : ""));
    tracks.forEach((t, i) => {
        const row = libraryRow(t, tracks);
        /* На странице артиста его имя под каждым треком — лишнее; фиты
         * («A • B») остаются. */
        if (ownArtist && t.artist === ownArtist) row.querySelector(".track-artist")?.remove();
        if (numbered) row.insertBefore(el("div", "album-track-number", String(i + 1)), row.firstChild);
        list.appendChild(row);
    });
    return list;
}

function backBar(label, fallback) {
    return el("div", "o-backbar", "", button("o-back", () => goBack(fallback), labIcon("back"), el("span", "", label || "Назад")));
}

/* «Перемешать» везде с выбором: обычное — тот же список вперемешку,
 * умное — похожее рядом, часть новых. */
function openShuffleChoice(anchor, plain, smart) {
    const wasMine = openMenu && openMenu.button === anchor;
    closeTrackMenu();
    if (wasMine) return;
    const menu = el("div", "row-menu more-menu shuffle-menu");
    menu.setAttribute("role", "menu");
    const item = (label, hint, run) => {
        const b = button("row-menu-item", () => { closeTrackMenu(); run(); }, el("span", "", label), el("small", "", hint));
        b.setAttribute("role", "menuitem");
        menu.appendChild(b);
    };
    item("Обычное", "тот же список вперемешку", plain);
    item("Умное", smartHint(), smart);
    appendMixChoice(menu);
    document.body.appendChild(menu);
    const box = anchor.getBoundingClientRect();
    menu.style.left = Math.round(Math.max(8, Math.min(box.left, window.innerWidth - menu.offsetWidth - 8))) + "px";
    if (window.innerHeight - box.bottom > menu.offsetHeight + 16) {
        menu.style.top = Math.round(box.bottom + 6) + "px";
    } else {
        menu.style.top = "auto";
        menu.style.bottom = Math.round(window.innerHeight - box.top + 6) + "px";
    }
    keepMenuInView(menu);
    anchor.setAttribute("aria-expanded", "true");
    openMenu = { menu, button: anchor };
    document.addEventListener("keydown", menuKeydown, true);
    document.addEventListener("pointerdown", menuPointerDown, true);
    menu.querySelector(".row-menu-item").focus();
}

/* Обычное перемешивание набора — playShuffled в player.js, одна на все кнопки. */

/* ---------------- Главная ---------------- */

let homeDataForMoods = null;

/* Строка «Продолжить»: что стоит в плеере и откуда. Нажатие — играть с того
 * же места (или раскрыть плеер, если уже играет). Пустая очередь — нет строки. */
function continueSection() {
    const track = player.queue[player.index];
    if (!track) return null;
    const names = trackNames(track);
    const src = player.queueSource;
    const from = src && src.kind === "playlist" ? "из «" + playlistLabel(src.name) + "»"
        : player.queueMode === "radio" ? "радио"
            : player.queueMode === "smart" ? "умная очередь" : "";
    const at = player.audio && player.audio.getAttribute("src") ? player.audio.currentTime : player.resumeAt;
    const sub = [at > 5 ? "с " + formatTime(at) : "", from].filter(Boolean).join(" · ");
    const cover = labCover(isOutside(track) ? null : track.path, THUMB_SMALL, names.artist || names.title);
    const row = button("o-continue", () => {
        if (audioPaused()) togglePlay();
        else expandPlayer();
    }, cover, el("span", "o-continue-text", "", el("span", "o-continue-title", names.title),
        el("span", "o-continue-sub", [names.artist, sub].filter(Boolean).join(" — "))),
        /* Играет — нажатие открывает плеер, а не «играть»: значок стрелкой. */
        el("span", "o-continue-play", "", labIcon(audioPaused() ? "play" : "chevron")));
    row.setAttribute("aria-label", (audioPaused() ? "Продолжить «" : "Открыть плеер: «") + names.title + "»");
    const section = labSection(audioPaused() ? "Продолжить" : "Сейчас играет", null, row);
    section.classList.add("is-continue");
    return section;
}

/* Главная показана из кэша — строка «Продолжить» всё равно про сейчас. */
function refreshContinue() {
    const box = document.getElementById("homeBody");
    if (!box) return;
    const old = box.querySelector(".o-section.is-continue");
    /* Зовётся и из renderPlayer: перерисовать только когда сменился трек или
     * «играет/пауза» — иначе кнопка теряла бы фокус на каждом обновлении. */
    const track = player.queue[player.index];
    const key = track ? `${track.path}|${audioPaused()}` : "";
    if (old && old.dataset.key === key) return;
    const now = continueSection();
    if (now) now.dataset.key = key;
    if (old && now) old.replaceWith(now);
    else if (old) old.remove();
    else if (now) box.prepend(now);
}

/* «Ваши подборки»: «Любимое» и пять последних изменённых (аудит просил
 * последние, а не первые по алфавиту). Подпись — чтобы заменять полку, только
 * когда состав сменился. */
function homePlaylists() {
    if (typeof knownPlaylists === "undefined" || !knownPlaylists.length) return [];
    const fav = knownPlaylists.filter(p => p.name === FAVOURITES);
    /* «★ …» пересобираются каждую ночь — по дате они всегда «свежие» и
     * вытесняли свои подборки. Свои — первыми, «★» — после. */
    const auto = (p) => (p.name.startsWith("★") ? 1 : 0);
    const rest = knownPlaylists.filter(p => p.name !== FAVOURITES)
        .sort((a, b) => auto(a) - auto(b) || (b.updated_at || 0) - (a.updated_at || 0));
    return [...fav, ...rest].slice(0, 6);
}

function yourPlaylistsSection() {
    const lists = homePlaylists();
    if (!lists.length) return null;
    const section = labSection("Ваши подборки", { label: "Все", run: () => switchView("viewPlaylists") },
        el("div", "o-quick-grid", "", ...lists.map((p) => {
            const tile = button("o-quick", () => openPlaylist(p.name), labPlaylistCover(p.name), markFavouriteTitle(el("span", "o-quick-name", playlistTitle(p.name)), p.name));
            tile.setAttribute("aria-label", playlistLabel(p.name));
            return tile;
        })));
    section.classList.add("is-yours");
    section.dataset.sig = lists.map(p => p.name).join("\n");
    return section;
}

/* Плитки настроений: на главной и под своими подборками (ревью 20.12, п. 25:
 * две подборки, а ниже — пустой экран). */
function moodSection(moods) {
    return labSection("Под настроение", null, el("div", "o-mood-grid", "", ...moods.map((m) => {
        const first = m.tracks[0];
        const open = button("o-mood-open", () => openMoodPage(m.key),
            labCover(first && first.path, THUMB_LARGE, m.name),
            el("span", "o-mood-shade"),
            el("span", "o-mood-text", "", el("span", "o-mood-name", m.name), el("span", "o-mood-hint", m.hint)));
        open.setAttribute("aria-label", m.name);
        const play = button("o-mood-play", () => playQueue(m.tracks, 0, "manual"), labIcon("play"));
        play.setAttribute("aria-label", "Слушать «" + m.name + "»");
        return el("div", "o-mood", "", open, play);
    })));
}

function homeUncensoredSection(unc) {
    const note = el("p", "o-section-note");
    note.id = "homeUncensoredNote";
    const all = button("o-capsule is-accent", () => replaceAllUncensored(), el("span", "", ""));
    all.id = "homeUncensoredAll";
    const section = labSection("Без цензуры", { label: "Послушать", run: openUncensoredInSettings },
        note, el("div", "row wrap o-section-actions", "", all));
    homeUncensored = { ready: unc.ready, running: Boolean(unc.all && unc.all.running),
        done: (unc.all || {}).done || 0, total: (unc.all || {}).total || 0 };
    queueMicrotask(refreshHomeUncensored);
    return section;
}

let homeUncensored = { ready: 0, running: false, done: 0, total: 0 };

function refreshHomeUncensored() {
    const note = document.getElementById("homeUncensoredNote");
    const all = document.getElementById("homeUncensoredAll");
    if (!note || !all) return;
    if (typeof uncensoredAll !== "undefined" && uncensoredAll.total) {
        homeUncensored = { ready: uncensoredReady().length, running: uncensoredAll.running,
            done: uncensoredAll.done, total: uncensoredAll.total };
    }
    const { ready, running, done, total } = homeUncensored;
    note.textContent = running
        ? `Заменяю: ${done} из ${total}. Каждый можно вернуть.`
        : ready ? `У ${plural(ready, "трека", "треков", "треков")} слово заглушено, а чистая версия уже скачана и сверена.`
        : "Готовые заменены. Вернуть — в «Настройках» → «Заменено».";
    all.disabled = running || !ready;
    all.querySelector("span").textContent = running ? "Заменяю…" : `Заменить все (${ready})`;
}

function openUncensoredInSettings() {
    switchView("viewService");
    const box = document.getElementById("uncensoredCard");
    if (box && box.hidden) toggleUncensored(); else drawUncensored();
    document.getElementById("serviceUncensored").scrollIntoView({ block: "start" });
}

function renderLabHome(data) {
    const box = document.getElementById("homeBody");
    if (!box) return;
    /* Меню полосы висит на body, а строка, к которой оно, сейчас исчезнет —
     * его пункты правили бы строку, которой на странице уже нет. */
    if (openMenu && box.contains(openMenu.button)) closeTrackMenu();
    homeDataForMoods = data;
    const moods = (data.moods || []).filter((m) => (m.tracks || []).length);
    const disc = (data.discover && data.discover.tracks) || [];
    const based = (data.discover && data.discover.based_on) || [];

    const parts = [];

    /* «Продолжить» — первой строкой (аудит 19.11, идея 1): очередь и место в
     * треке сохраняются (restoreQueue), а до них было не добраться без
     * прокрутки. Рядом — свои подборки, «Любимое» первым. */
    /* Декабрь и начало января — итоги года первыми (решение 24.11.2026). */
    const banner = wrappedBanner();
    if (banner) parts.push(banner);
    const going = continueSection();
    if (going) parts.push(going);
    const yours = yourPlaylistsSection();
    if (yours) parts.push(yours);

    showServiceDuplicates(data.duplicates);

    /* «Клипы» — очередь на починку (с 19.11.2026): разобранное ждёт решения. */
    const repairs = data.repairs || {};
    if (repairs.ready > 0 || repairs.working > 0) {
        const n = repairs.ready;
        const text = n > 0
            ? `«${repairs.playlist}»: ${plural(n, "трек разобран", "трека разобраны", "треков разобрано")} — можно послушать и заменить.`
            : `«${repairs.playlist}»: ищутся другие версии, ${plural(repairs.working, "трек", "трека", "треков")}.`;
        parts.push(labSection("Починка", { label: "Открыть", run: () => openPlaylist(repairs.playlist) },
            el("p", "o-section-note", text)));
    }

    /* Заглушённые треки с готовой чистой версией (ревью 20.12, п. 1): экран
     * лежал внизу «Настроек», и его не открывали. */
    const unc = data.uncensored || {};
    if (unc.ready > 0 || (unc.all && unc.all.running)) parts.push(homeUncensoredSection(unc));

    if (moods.length) {
        /* Плитками, а не полкой во весь экран (аудит 19.11, п. 8): одна
         * карточка занимала на телефоне 750 точек из 852. */
        parts.push(moodSection(moods));
    }

    /* Недавно слушали — из журнала прослушиваний (adder/stats.py): что
     * звучало, а не что пропустили. Нажатие играет с этой карточки дальше
     * по полке. Отсюда же «Статистика» — на телефоне другого пути к ней нет. */
    const heard = data.heard || [];
    if (heard.length) {
        parts.push(labSection("Недавно слушали", { label: "Статистика", run: () => switchView("viewStats") },
            labShelf(heard.map((t, i) => labCard(labCover(t.path, THUMB_LARGE, mainArtist(t)), t.title || t.path, t.artist,
                () => playQueue(heard, i, "manual"))))));
    }

    /* Новые релизы артистов фонотеки — ночной проход (adder/releases.py).
     * Нажатие открывает дискографию артиста с галочками: что из релиза
     * брать, решает человек. */
    const fresh = data.releases || [];
    if (fresh.length) {
        parts.push(labSection("Новые релизы", null,
            el("p", "o-section-note", "Вышло у артистов фонотеки — нажмите, чтобы выбрать и скачать"),
            labShelf(fresh.slice(0, 16).map((r) =>
                labCard(findCoverBox(r), r.title || "", releaseLine(r), () => downloadArtistFromLibrary(r.artist))))));
    }

    /* Подборка недели (adder/weekly.py) — сплошь треки со стороны, и каждый
     * качается на сервер по просьбе. «Слушать» начинает с уже скачанного. */
    const week = (data.weekly && data.weekly.tracks) || [];
    if (week.length) {
        const note = el("p", "o-section-note",
            "Новое по тому, что вы слушаете, — обновляется по понедельникам. Понравилось — «В фонотеку» в плеере");
        parts.push(labSection("Подборка недели", { label: "Слушать", run: () => playWeekly(week, 0, note) },
            note,
            labShelf(week.map((t, i) => labCard(findCoverBox(t), t.title || "", t.artist || "",
                () => playWeekly(week, i, note))))));
    }

    if (disc.length) {
        const picks = el("div", "o-picks");
        disc.slice(0, 16).forEach((t, i) => {
            const row = libraryRow(t, disc);
            row.play = () => playQueue(disc, i, "manual");
            picks.appendChild(row);
        });
        parts.push(labSection("Похоже на любимое", null,
            based.length ? el("p", "o-section-note", "По тем, кого вы слушаете: " + based.slice(0, 3).join(", ")) : null,
            picks));
    }

    /* Недавние и артисты — из всей фонотеки: место под них держим сразу,
     * чтобы полки не прыгали, когда фонотека приедет. */
    const recentSlot = el("div");
    const albumsSlot = el("div");
    const artistsSlot = el("div");
    const findsSlot = el("div");
    parts.push(recentSlot, albumsSlot, artistsSlot, findsSlot);
    /* Метка «главная собрана здесь»: полку подборок followPlaylists вставляет
     * только сюда, а не в чужое содержимое #homeBody. */
    recentSlot.classList.add("o-lab-mark");
    put(box, ...parts);

    labIndex().then((rows) => {
        if (!recentSlot.isConnected) return;
        const recent = rows.slice(0, 18);
        if (recent.length) {
            recentSlot.replaceChildren(labSection("Недавно добавлено", { label: "Все", run: () => openLibrary("tracks") },
                labShelf(recent.map((t, i) => labCard(labCover(t.path, THUMB_LARGE, mainArtist(t)), t.title, t.artist,
                    () => playQueue(recent, i, "manual"))))));
        }
        const albums = (data.albums || []);
        if (albums.length) {
            const groups = groupIntoAlbums(rows);
            albumsSlot.replaceChildren(labSection("Альбомы", { label: "Все", run: () => openLibrary("albums") },
                labShelf(albums.map((a) => labCard(labCover(a.cover, THUMB_LARGE, a.artist), a.album, a.artist, () => {
                    const group = groups.find((g) => g.artist === a.artist && g.album === a.album);
                    if (group) openAlbumPage(group);
                })))));
        }
        const top = groupArtists(rows).sort((x, y) => y.tracks.length - x.tracks.length).slice(0, 14);
        if (top.length) {
            artistsSlot.replaceChildren(labSection("Чаще всего в фонотеке", { label: "Все", run: () => openLibrary("artists") },
                labShelf(top.map((a) => labCard(labArtistCover(a.name, a.cover, THUMB_SMALL * 2, true), a.name, tracksWord(a.tracks.length),
                    () => openArtistPage(a.name), "is-artist")), "is-artists")));
        }
    });

    findsBox = findsSlot;
    showFinds(false);

    if (!parts.length) homeNote(box, "Пока нечего показать — фонотека ещё не измерена.");
}

/* «Новое для вас» — то, чего в фонотеке нет, но что слушают похожие
 * артисты. Нажатие — поиск на YouTube с готовым запросом: какую загрузку
 * брать, решает человек.
 *
 * Набор меняется на каждый заход на главную (onViewShown), но не от
 * перерисовки главной и не от фонового опроса: под рукой полка не прыгает. */
let findsBox = null;
let findsShown = null;
/* Быстро ушли и вернулись — ответы приходят по очереди, и полка сменилась бы
 * несколько раз подряд. Рисуем только ответ на последний заход. */
let findsTicket = 0;

function showFinds(fresh) {
    const slot = findsBox;
    if (!slot) return;
    const ticket = ++findsTicket;
    const got = !fresh && findsShown ? Promise.resolve(findsShown) : externalFinds();
    got.then((finds) => {
        if (ticket !== findsTicket || slot !== findsBox || !slot.isConnected) return;
        findsShown = finds;
        if (!finds.length) { slot.replaceChildren(); return; }
        slot.replaceChildren(labSection("Новое для вас", null,
            el("p", "o-section-note", "Этого нет в фонотеке — нажмите, чтобы найти и скачать"),
            labShelf(finds.slice(0, 12).map((f) =>
                labCard(findCoverBox(f), f.title || "", f.artist || "", () => searchForFind(f))))));
    });
}

/* С нажатого трека, а если он ещё не скачан — с ближайшего скачанного
 * после него. Состояние спрашивается сейчас: главную могли открыть давно. */
async function playWeekly(tracks, from, note) {
    const keys = tracks.map((t) => outsideKey(t));
    try {
        const r = await fetch("/api/outside/status?keys=" + keys.join(","), { headers: headers() });
        if (r.ok) {
            const states = (await r.json()).status || {};
            tracks.forEach((t, i) => { if (states[keys[i]]) t.state = states[keys[i]]; });
        }
    } catch (e) { /* без ответа — по тому, что знала главная */ }
    const order = [...tracks.keys()].slice(from).concat([...tracks.keys()].slice(0, from));
    const start = order.find((i) => tracks[i].state === "ready");
    if (start === undefined) {
        requestOutside(order.slice(0, 3).map((i) => keys[i]));
        note.textContent = "Подборка ещё скачивается — попробуйте через минуту";
        return;
    }
    playQueue(tracks, start, "manual", { kind: "weekly" });
}

const RELEASE_KINDS = { album: "альбом", ep: "EP", single: "сингл" };

/* «Артист · сингл, 04.10» — дата из Deezer, ГГГГ-ММ-ДД. */
function releaseLine(r) {
    const date = /^\d{4}-\d{2}-\d{2}$/.test(r.date || "") ? `, ${r.date.slice(8, 10)}.${r.date.slice(5, 7)}` : "";
    return `${r.artist || ""} · ${RELEASE_KINDS[r.kind] || "релиз"}${date}`;
}

/* Обложка находки: буква на цвете, пока картинка не пришла (или её нет). */
function findCoverBox(f) {
    const cover = el("div", "o-cover o-cover-letter is-find", (f.artist || f.title || "?").slice(0, 1).toUpperCase());
    cover.style.setProperty("--ph-hue", String(hueOf(f.artist || f.title || "")));
    if (f.cover) {
        findCover(f.cover).then((url) => {
            if (!url) return;
            const img = document.createElement("img");
            img.alt = "";
            img.src = url;
            cover.replaceChildren(img);
        });
    }
    return cover;
}

/* ---------------- Статистика ----------------
 *
 * Из журнала прослушиваний (GET /api/stats): время, первые десять артистов и
 * треков, столбики по дням или месяцам. Считается только то, что не
 * пропущено. Период помнится до перезагрузки. */
const STATS_PERIODS = [["month", "Месяц"], ["year", "Год"], ["all", "Всё время"]];
const MONTHS_SHORT = ["янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"];
let statsPeriod = "month";
/* Быстро переключали период — рисуем только ответ на последний. */
let statsTicket = 0;

function listenTime(seconds) {
    const minutes = Math.round((seconds || 0) / 60);
    const h = Math.floor(minutes / 60), m = minutes % 60;
    if (!h) return `${m} мин`;
    return m ? `${h} ч ${m} мин` : `${h} ч`;
}

function timesWord(n) { return plural(n, "раз", "раза", "раз"); }

/* «20 окт» для дня; для месяца «окт», «окт ’25» (подпись) или «окт 2025».
 * Просто «окт 25» читалось как 25 октября. */
function statsDate(key, unit, year) {
    const month = MONTHS_SHORT[Number(key.slice(5, 7)) - 1] || "";
    if (unit === "day") return `${Number(key.slice(8, 10))} ${month}`;
    if (year === "full") return `${month} ${key.slice(0, 4)}`;
    return year === "short" ? `${month} ’${key.slice(2, 4)}` : month;
}

function renderStats() {
    const body = document.getElementById("statsBody");
    if (!body) return;
    const ticket = ++statsTicket;
    const seg = el("div", "o-seg");
    seg.setAttribute("role", "tablist");
    seg.setAttribute("aria-label", "За какое время");
    for (const [key, label] of STATS_PERIODS) {
        const item = button("o-seg-item" + (key === statsPeriod ? " is-on" : ""), () => {
            if (statsPeriod === key) return;
            statsPeriod = key;
            renderStats();
        }, document.createTextNode(label));
        item.setAttribute("role", "tab");
        item.setAttribute("aria-selected", String(key === statsPeriod));
        item.tabIndex = key === statsPeriod ? 0 : -1;
        seg.appendChild(item);
    }
    /* Вкладки листаются стрелками, как положено tablist. */
    seg.addEventListener("keydown", (event) => {
        const step = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
        if (!step) return;
        event.preventDefault();
        const at = STATS_PERIODS.findIndex(([key]) => key === statsPeriod);
        statsPeriod = STATS_PERIODS[(at + step + STATS_PERIODS.length) % STATS_PERIODS.length][0];
        renderStats();
        const on = document.querySelector("#statsBody .o-seg-item.is-on");
        if (on) on.focus();
    });
    /* Пока считается новый период, прежние цифры стоят: экран не мигает. */
    const shown = body.querySelector(".stats-content") || el("div", "stats-content", "", skeleton("rows"));
    const entry = body.querySelector(".wrapped-entry") || wrappedEntry();
    put(body, entry, seg, shown);
    fetch("/api/stats?period=" + statsPeriod, { headers: headers() })
        .then((r) => (r.ok ? r.json() : null))
        .catch(() => null)
        .then((data) => {
            if (ticket !== statsTicket || !body.isConnected) return;
            put(body, entry, seg, data ? statsContent(data) : statsFailed());
            if (typeof markPlayingRow === "function") markPlayingRow();
        });
}

function statsFailed() {
    const box = el("div", "stats-content");
    homeNote(box, "Статистика не загрузилась.", () => {
        box.replaceChildren(skeleton("rows"));
        renderStats();
    });
    return box;
}

function statsContent(data) {
    const box = el("div", "stats-content");
    if (!data.plays) {
        box.appendChild(el("div", "o-empty", "", el("p", "", "За это время ничего не слушали. Здесь будет то, что играет в этом плеере.")));
        return box;
    }
    box.appendChild(el("div", "stats-total", "",
        el("span", "stats-num", listenTime(data.seconds)),
        el("span", "stats-sub", plural(data.plays, "прослушивание", "прослушивания", "прослушиваний"))));
    box.appendChild(statsRepeats(data.repeats));
    box.appendChild(statsSmartSkips(data.smart_skips));
    box.appendChild(statsChart(data.chart));

    const artists = data.artists || [];
    if (artists.length) {
        const list = el("div", "o-list");
        for (const a of artists) {
            list.appendChild(button("o-artist-row", () => openArtistPage(a.name),
                labArtistCover(a.name, a.cover, THUMB_SMALL, true),
                el("span", "o-row-text", "", el("span", "o-row-title", a.name),
                    el("span", "o-row-sub", `${timesWord(a.plays)} · ${listenTime(a.seconds)}`)),
                labIcon("chevron")));
        }
        box.appendChild(labSection("Артисты", null, list));
    }

    /* Строки трека — как в фонотеке; справа вместо длительности — сколько раз.
     * Нажатие играет с этого трека дальше по списку первых. */
    const tracks = data.tracks || [];
    if (tracks.length) {
        const list = el("div", "rows o-rows stats-tracks");
        for (const t of tracks) {
            const row = libraryRow(t, tracks);
            row.querySelector(".track-time").textContent = timesWord(t.plays);
            list.appendChild(row);
        }
        box.appendChild(labSection("Треки", null, list));
    }
    return box;
}

/* «Повторов за 3 дня» — мерило колоды обычного перемешивания: сколько раз
 * колода вернула трек, уже звучавший из неё за эти дни (перемешивание
 * артиста и альбома в плеере — без колоды, не в счёт). Окно своё, от
 * выбранного периода не зависит. */
function statsRepeats(r) {
    const days = (r && r.days) || 3;
    const text = !r || !r.plays
        ? `За ${days} дня обычного перемешивания не было`
        : `Повторов за ${days} дня: ${r.repeats} из ${r.plays} в обычном перемешивании`;
    return el("p", "o-section-note stats-repeats", text);
}

/* Пропуски в умном и радио — вместе с чужими треками: без них доля выглядит
 * лучше, чем звучит очередь. Окно своё, 14 дней. */
function statsSmartSkips(r) {
    const days = (r && r.days) || 14;
    const text = !r || !r.plays
        ? `За ${days} дней умного по звуку не было`
        : `Пропущено в умном по звуку за ${days} дней: ${r.skips} из ${r.plays} (${Math.round(r.share * 100)} %)`
            + (r.outside_plays ? `, из них чужих треков сыграно ${r.outside_plays}` : "")
            + (r.plain_share != null ? `; в обычном — ${Math.round(r.plain_share * 100)} %` : "");
    return el("p", "o-section-note stats-smart-skips", text);
}

/* Столбики — блоками с высотой в процентах: цвет из токенов, ширина по
 * экрану. Подписи — не под каждым: тридцать дат на телефоне не влезут. */
function statsChart(chart) {
    const bars = (chart && chart.bars) || [];
    const unit = chart && chart.unit === "day" ? "day" : "month";
    const max = Math.max(0, ...bars.map((b) => b.seconds || 0));
    const tickYear = unit === "month" && bars.length > 12 ? "short" : "";
    const ticks = unit === "day" ? 7 : Math.max(1, Math.ceil(bars.length / 6));
    const grid = el("div", "stats-chart");
    grid.style.setProperty("--n", String(Math.max(1, bars.length)));
    let top = null;
    bars.forEach((b, i) => {
        const col = el("div", "stats-col");
        const bar = el("div", "stats-bar" + (b.seconds ? "" : " is-zero"));
        if (b.seconds) bar.style.height = Math.max(2, (b.seconds / max) * 100) + "%";
        col.appendChild(bar);
        col.title = `${statsDate(b.key, unit, "full")} — ${listenTime(b.seconds)}`;
        /* Подписи — от сегодняшнего столбика назад, через равный шаг. */
        if ((bars.length - 1 - i) % ticks === 0) col.appendChild(el("span", "stats-tick", statsDate(b.key, unit, tickYear)));
        if (!top || b.seconds > top.seconds) top = b;
        grid.appendChild(col);
    });
    const most = top && top.seconds ? `Больше всего — ${statsDate(top.key, unit, "full")}, ${listenTime(top.seconds)}` : "";
    grid.setAttribute("role", "img");
    grid.setAttribute("aria-label", (unit === "day" ? "Время по дням. " : "Время по месяцам. ") + most);
    return labSection(unit === "day" ? "По дням" : "По месяцам", null,
        most ? el("p", "o-section-note", most) : null, grid);
}

/* ---------------- Фонотека: артисты и альбомы ---------------- */

function renderArtistList(box, rows) {
    const artists = groupArtists(rows);
    const list = el("div", "o-list");
    for (const a of artists) {
        list.appendChild(button("o-artist-row", () => openArtistPage(a.name),
            labArtistCover(a.name, a.cover, THUMB_SMALL, true),
            el("span", "o-row-text", "", el("span", "o-row-title", a.name), el("span", "o-row-sub", tracksWord(a.tracks.length))),
            labIcon("chevron")));
    }
    box.appendChild(list);
    return artists.length;
}

function renderAlbumGrid(box, groups) {
    const albums = groups.filter((g) => g.tracks.length > 1);
    const grid = el("div", "o-grid");
    for (const g of albums) {
        grid.appendChild(labCard(labCover(g.tracks[0].path, THUMB_LARGE, g.artist), g.album, g.artist, () => openAlbumPage(g)));
    }
    box.appendChild(grid);
    return albums.length;
}

/* Фонотека в порядке списка на экране: «Свежие сверху» — как пришла
 * (sort=new), «По имени» — по артисту и названию. */
function libraryInListOrder(rows) {
    if (!Array.isArray(rows)) return [];
    return librarySort === "name"
        ? [...rows].sort((a, b) => RU_ORDER.compare(a.artist || "", b.artist || "") || RU_ORDER.compare(a.title || "", b.title || ""))
        : rows;
}

/* «Слушать» в фонотеке — вся фонотека по порядку списка. */
function playWholeLibrary() {
    labIndex().then((rows) => {
        const list = libraryInListOrder(rows);
        if (list.length) playQueue(list, 0, "manual", { kind: "library" });
    });
}

function openLibraryShuffle(anchor) {
    openShuffleChoice(anchor, () => playPlainShuffle(), () => playSmartShuffle());
}

/* ---------------- Коллекция: альбом, настроение ---------------- */

function collectionHead({ coverEl, title, subtitle, onSubtitle, meta, tracks, plain, smart, noteId, onCover }) {
    const sub = subtitle ? button("o-col-sub", onSubtitle || null, document.createTextNode(subtitle)) : null;
    if (sub && !onSubtitle) sub.disabled = true;
    const shuffle = capsule("Перемешать", "shuffle", () => openShuffleChoice(shuffle, plain, smart));
    shuffle.setAttribute("aria-haspopup", "menu");
    const play = capsule("Слушать", "play", () => playQueue(tracks, 0, "manual"));
    play.classList.add("is-play");
    const note = el("p", "note");
    if (noteId) note.id = noteId;
    return el("header", "o-col-head", "",
        onCover ? zoomableArt(coverEl, onCover) : el("div", "o-col-art", "", coverEl),
        el("h1", "o-col-title", title),
        sub,
        el("p", "o-col-meta", meta),
        el("div", "o-actions is-center", "", play, shuffle),
        note);
}

/* Обложка, которую можно открыть крупно (страница альбома и сингла). */
function zoomableArt(coverEl, onCover) {
    const b = button("o-col-art is-zoomable", onCover, coverEl);
    b.setAttribute("aria-label", "Обложка крупно");
    b.title = "Обложка крупно";
    return b;
}

/* Картинка уже в окне — её и показываем сразу; полную просит openCoverZoom.
 * Обложки нет (буква-заглушка) — открывать нечего. */
function zoomAlbumCover(coverEl, path, label) {
    const img = coverEl.querySelector("img");
    if (!img || !img.src || typeof openCoverZoom !== "function") return;
    openCoverZoom(img.src, path, label);
}

function totalMeta(tracks) {
    const seconds = tracks.reduce((s, t) => s + (t.duration || 0), 0);
    return tracksWord(tracks.length) + (seconds ? ", " + humanLength(seconds) : "");
}

function openAlbumPage(group) {
    pushPage({ view: "viewAlbum", artist: group.artist, album: group.album });
    showAlbum(group);
}

/* «К альбому» из меню трека: у строки очереди или подборки альбома может не
 * быть — берём его из фонотеки по пути. Альбом из одного трека (сингл) тоже
 * открывается: это честный ответ «откуда трек». */
async function goToAlbumOf(track) {
    if (!track || !track.path) return;
    const rows = await labIndex();
    const row = rows.find((t) => t.path === track.path);
    if (!row) { if (typeof setPlayerNote === "function") setPlayerNote("Этого трека в фонотеке уже нет"); return; }
    const group = groupIntoAlbums(rows).find((g) => g.tracks.some((t) => t.path === track.path));
    if (!group) return;
    if (typeof closeTrackMenu === "function") closeTrackMenu();
    if (typeof sheetOpen === "function" && sheetOpen()) collapsePlayer();
    openAlbumPage(group);
}

async function renderAlbumPage(artist, album) {
    const ticket = ++labTicket;
    const rows = await labIndex();
    if (ticket !== labTicket) return;
    const group = groupIntoAlbums(rows).find((g) => g.artist === artist && g.album === album);
    if (group) showAlbum(group);
    else { switchView("viewAlbum"); document.getElementById("albumBody").replaceChildren(backBar("Назад", "viewLibrary"), el("p", "empty", "Этого альбома в фонотеке уже нет.")); }
}

/* Страница, открытая последней: долгий ответ для прежней не возвращает на неё. */
let labTicket = 0;
document.addEventListener("click", (e) => {
    if (e.target.closest(".tab, .side-item, .rail-item")) labTicket += 1;
}, true);

function showAlbum(group) {
    const body = document.getElementById("albumBody");
    const coverEl = labCover(group.tracks[0].path, 600, group.artist);
    put(body,
        backBar("Назад", "viewLibrary"),
        collectionHead({
            coverEl,
            onCover: () => zoomAlbumCover(coverEl, group.tracks[0].path, group.album),
            title: group.album,
            subtitle: group.artist,
            onSubtitle: () => openArtistPage(mainArtist({ albumartist: group.artist })),
            meta: totalMeta(group.tracks),
            tracks: group.tracks,
            plain: () => playShuffled(group.tracks),
            smart: () => shuffleTracks(group.tracks, "albumNote"),
            noteId: "albumNote",
        }),
        labRows(group.tracks, true));
    setPageTint("viewAlbum", null);
    whenArt(coverEl, (img) => { if (coverEl.isConnected) setPageTint("viewAlbum", img.src); });
    switchView("viewAlbum");
    setViewTitle(group.album);
    markPlayingRow();
}

function openMoodPage(key) {
    pushPage({ view: "viewMood", key });
    renderMoodPage(key);
}

async function renderMoodPage(key) {
    const data = homeDataForMoods || homeCache;
    const mood = data && (data.moods || []).find((m) => m.key === key);
    const body = document.getElementById("moodBody");
    if (!mood) {
        body.replaceChildren(backBar("Главная", "viewHome"), el("p", "empty", "Подборка по настроению обновилась — откройте главную."));
        switchView("viewMood");
        return;
    }
    const ticket = ++labTicket;
    const rows = await labIndex();
    if (ticket !== labTicket) return;
    const byPath = new Map(rows.map((t) => [t.path, t]));
    const tracks = mood.tracks.map((t) => byPath.get(t.path) || t);
    put(body,
        backBar("Главная", "viewHome"),
        collectionHead({
            coverEl: labCover(tracks[0] && tracks[0].path, 600, mood.name),
            title: mood.name,
            subtitle: mood.hint,
            meta: totalMeta(tracks),
            tracks,
            plain: () => playShuffled(tracks),
            smart: () => shuffleTracks(tracks, "moodNote"),
            noteId: "moodNote",
        }),
        labRows(tracks, false));
    switchView("viewMood");
    setViewTitle(mood.name);
    markPlayingRow();
}

/* ---------------- Артист ---------------- */

/* Шапка — фото в полном размере (1000 точек): в шапку шириной в окно
 * миниатюра 600 растягивалась и мылилась. */
function artistHero(name, fallbackPath) {
    const cover = labArtistCover(name, fallbackPath, 0);
    cover.classList.add("is-hero");
    setPageTint("viewArtist", null);
    whenArt(cover, (img) => {
        if (!cover.isConnected) return;
        setPageTint("viewArtist", img.src);
        /* На ноутбуке квадратное фото растягивалось в полосу и резалось по
         * глазам: теперь оно квадратом, а фоном — оно же, размытое. Своя
         * широкая шапка для полосы и сделана — её не трогаем. */
        const hero = cover.parentElement;
        const blur = document.createElement("img");
        blur.className = "o-hero-blur";
        blur.alt = "";
        blur.src = img.src;
        hero.querySelector(".o-hero-blur")?.remove();
        hero.prepend(blur);
        img.decode().catch(() => {}).then(() => {
            hero.classList.toggle("is-wide", img.naturalWidth > img.naturalHeight * 1.5);
        });
    });
    return cover;
}

/* «⋯» артиста: радио от него; скачать недостающее из его дискографии;
 * своя шапка вместо фото из Deezer — и обратно. */
/* Номер последнего открытия: пока ждём ответ о фото, могли нажать ещё раз
 * или открыть другое меню — тогда это открытие устарело. Иначе выходило два
 * меню, и первое не закрывалось ничем. */
let artistMenuTicket = 0;

async function openArtistMenu(anchor, name) {
    const wasMine = openMenu && openMenu.button === anchor;
    closeTrackMenu();
    const ticket = ++artistMenuTicket;
    if (wasMine) return;
    let own = false;
    try {
        const r = await fetch("/api/artist-photo/info?name=" + encodeURIComponent(name), { headers: headers() });
        if (r.ok) own = !!(await r.json()).own;
    } catch (e) { /* не знаем — покажем только «Своя шапка…» */ }
    if (!anchor.isConnected || ticket !== artistMenuTicket) return;
    closeTrackMenu();  // открытое за время ожидания

    const menu = el("div", "row-menu more-menu");
    menu.setAttribute("role", "menu");
    const item = (label, run) => {
        const b = button("row-menu-item", () => { closeTrackMenu(); run(); }, document.createTextNode(label));
        b.setAttribute("role", "menuitem");
        menu.appendChild(b);
        return b;
    };
    item("Радио", () => startRadio({ artist: name }));
    item("Скачать недостающее…", () => downloadArtistFromLibrary(name));
    item(own ? "Другая шапка…" : "Своя шапка…", () => pickArtistPhoto(name));
    if (own) item("Вернуть фото из Deezer", () => dropArtistPhoto(name));
    document.body.appendChild(menu);

    const box = anchor.getBoundingClientRect();
    menu.style.left = Math.round(Math.max(8, Math.min(box.left, window.innerWidth - menu.offsetWidth - 8))) + "px";
    if (window.innerHeight - box.bottom > menu.offsetHeight + 12) {
        menu.style.top = Math.round(box.bottom + 6) + "px";
    } else {
        menu.style.top = "auto";
        menu.style.bottom = Math.round(window.innerHeight - box.top + 6) + "px";
    }
    keepMenuInView(menu);
    anchor.setAttribute("aria-expanded", "true");
    openMenu = { menu, button: anchor };
    document.addEventListener("keydown", menuKeydown, true);
    document.addEventListener("pointerdown", menuPointerDown, true);
    menu.querySelector(".row-menu-item").focus();
}

function artistNote(text) {
    showToast(text, { owner: "artist" });
}

function pickArtistPhoto(name) {
    const picker = document.createElement("input");
    picker.type = "file";
    picker.accept = "image/jpeg,image/png,image/webp";
    picker.onchange = async () => {
        const file = picker.files && picker.files[0];
        if (!file) return;
        artistNote("Загружаю шапку…");
        const form = new FormData();
        form.append("image", file);
        try {
            const r = await fetch("/api/artist-photo?name=" + encodeURIComponent(name), {
                method: "POST", headers: headers(), body: form,
            });
            const data = await r.json().catch(() => ({}));
            if (!r.ok) { artistNote(data.detail || "Не удалось загрузить шапку"); return; }
        } catch (e) {
            artistNote("Не удалось загрузить шапку: " + humanError(e));
            return;
        }
        artistNote("");
        artistPhotoChanged(name);
    };
    picker.click();
}

async function dropArtistPhoto(name) {
    try {
        const r = await fetch("/api/artist-photo?name=" + encodeURIComponent(name), { method: "DELETE", headers: headers() });
        if (!r.ok) { artistNote("Не удалось убрать шапку"); return; }
    } catch (e) {
        artistNote("Не удалось убрать шапку: " + humanError(e));
        return;
    }
    artistPhotoChanged(name);
}

/* Новая шапка — на странице артиста сразу; кружки артиста на главной и в
 * списке подхватят её при следующей отрисовке. */
function artistPhotoChanged(name) {
    forgetArtistPhoto(name);
    if (activeView !== "viewArtist") return;
    const hero = document.querySelector("#artistBody .o-hero > .o-cover");
    const artist = groupArtists(labTracks || []).find((a) => a.name === name);
    if (hero) hero.replaceWith(artistHero(name, artist && artist.cover));
}

/* Одинаковые песни — в «Настройках» (с главной убраны 14.12.2026): сказать и
 * отвести туда, где выбирают, что оставить. Число приходит с главной. */
function showServiceDuplicates(n) {
    const box = document.getElementById("serviceDuplicates");
    if (!box) return;
    box.hidden = !(n > 0);
    if (n > 0) {
        box.firstElementChild.textContent = `${n % 10 === 1 && n % 100 !== 11 ? "Нашлась" : "Нашлось"} `
            + `${plural(n, "песня", "песни", "песен")} в нескольких экземплярах — можно оставить по одному.`;
    }
}

/* Настройки открыли раньше главной — числа ещё нет. */
async function loadServiceDuplicates() {
    if (homeCache) { showServiceDuplicates(homeCache.duplicates); serviceLoaded("loadServiceDuplicates"); return; }
    try {
        const r = await fetch("/api/duplicates/library", { headers: headers() });
        if (!r.ok) { serviceLoadFailed("loadServiceDuplicates"); return; }
        showServiceDuplicates((await r.json()).length);
        serviceLoaded("loadServiceDuplicates");
    } catch (e) { serviceLoadFailed("loadServiceDuplicates"); /* без сети — строки просто нет */ }
}

function openLibraryDuplicates() {
    switchView("viewAdd");
    const head = document.getElementById("libraryDuplicatesHead");
    /* Список приходит запросом — прокрутить, когда он нарисован. */
    libraryDuplicates().then(() => {
        if (head && !head.hidden) head.scrollIntoView({ block: "start", behavior: "smooth" });
    });
}

function openArtistPage(name) {
    pushPage({ view: "viewArtist", name });
    renderArtistPage(name);
}

async function renderArtistPage(name) {
    const ticket = ++labTicket;
    const rows = await labIndex();
    if (ticket !== labTicket) return;
    let artist = groupArtists(rows).find((a) => a.name === name);
    /* Соавтор без своих треков («A • B», B нигде не первый): страница из
     * треков, где он есть. Раньше его страницы не было вовсе. */
    if (!artist) {
        const featured = rows.filter((t) => splitArtists(t.artist).includes(name));
        if (featured.length) artist = { name, tracks: featured, cover: featured[0].path };
    }
    const body = document.getElementById("artistBody");
    if (!artist) {
        body.replaceChildren(backBar("Назад", "viewLibrary"), el("p", "empty", "Такого артиста в фонотеке нет."));
        switchView("viewArtist");
        return;
    }
    const albums = groupIntoAlbums(rows).filter((g) => mainArtist({ albumartist: g.artist }) === name && g.tracks.length > 1);
    const back = button("o-back o-back-float", () => goBack("viewLibrary"), labIcon("back"));
    back.setAttribute("aria-label", "Назад");
    const playAll = button("o-play-round", () => playQueue(artist.tracks, 0, "manual"), labIcon("play"));
    playAll.setAttribute("aria-label", "Слушать " + name);
    const shuffle = capsule("Перемешать", "shuffle", () => openShuffleChoice(shuffle,
        () => playShuffled(artist.tracks), () => shuffleTracks(artist.tracks, "artistNote")));
    shuffle.setAttribute("aria-haspopup", "menu");
    const note = el("p", "note");
    note.id = "artistNote";
    const more = button("o-more-round", () => openArtistMenu(more, name), document.createTextNode("⋯"));
    more.setAttribute("aria-haspopup", "menu");
    more.setAttribute("aria-expanded", "false");
    more.setAttribute("aria-label", "Ещё об артисте");
    more.title = "Скачать недостающее, своя шапка";

    put(body,
        el("header", "o-hero", "",
            artistHero(name, artist.cover),
            el("div", "o-hero-shade"),
            back,
            el("div", "o-hero-text", "", el("h1", "", name), playAll)),
        el("div", "o-actions", "", shuffle, el("span", "o-muted", tracksWord(artist.tracks.length)), more),
        note,
        labSection("Треки", null, labRows(artist.tracks, false, name)),
        albums.length ? labSection("Альбомы", null, labShelf(albums.map((g) =>
            labCard(labCover(g.tracks[0].path, THUMB_LARGE, name), g.album, tracksWord(g.tracks.length), () => openAlbumPage(g))))) : null);
    switchView("viewArtist");
    setViewTitle(name);
    markPlayingRow();
}

/* ---------------- Все подборки ---------------- */

let playlistsGridSignature = "";

function renderPlaylistsGrid(force) {
    const body = document.getElementById("playlistsBody");
    if (!body) return;
    const list = typeof knownPlaylists !== "undefined" ? knownPlaylists : [];
    /* Опрос раз в 30 с с теми же подборками не пересобирает сетку: иначе
     * фокус клавиатуры с карточки улетал на страницу. */
    const moods = ((homeDataForMoods || homeCache || {}).moods || []).filter((m) => (m.tracks || []).length);
    const signature = JSON.stringify([list.map((p) => [p.name, p.tracks]), moods.map((m) => [m.key, m.tracks[0].path])]);
    if (!force && signature === playlistsGridSignature && body.childElementCount) return;
    playlistsGridSignature = signature;
    const below = moods.length ? [moodSection(moods)] : [];
    if (!list.length) {
        body.replaceChildren(el("div", "o-empty", "",
            el("p", "", "Подборок пока нет. Соберите первую из треков фонотеки."),
            capsule("Новая подборка", "add", function () { askNewPlaylist(this); })), ...below);
        return;
    }
    const grid = el("div", "o-grid");
    for (const p of list) {
        const card = labCard(labPlaylistCover(p.name), playlistTitle(p.name), playlistSubtitle(p.name, p.tracks), () => openPlaylist(p.name));
        markFavouriteTitle(card.querySelector(".o-card-title"), p.name);
        grid.appendChild(card);
    }
    body.replaceChildren(grid, ...below);
}

/* Подборки пришли или изменились — сетка следует за ними. */
(function followPlaylists() {
    const original = renderRail;
    renderRail = function (data) {
        original(data);
        if (activeView === "viewPlaylists") renderPlaylistsGrid();
        /* Подборки пришли позже главной — полка «Ваши подборки» появится. */
        /* Подборки пришли позже главной, переименовали, удалили, создали —
         * вставить или заменить только эту полку: перерисовка всей главной
         * сбрасывала прокрутку и открытые меню. */
        const box = document.getElementById("homeBody");
        if (!homeDataForMoods || !box || !box.querySelector(".o-lab-mark")) return;
        const old = box.querySelector(".o-section.is-yours");
        const now = yourPlaylistsSection();
        if (old && !now) old.remove();
        else if (old && now.dataset.sig !== old.dataset.sig) old.replaceWith(now);
        else if (!old && now) {
            const going = box.querySelector(".o-section.is-continue");
            if (going) going.after(now);
            else box.prepend(now);
        }
    };
})();

/* ---------------- Поиск ---------------- */

let searchQueryText = "";
let searchTimer = 0;

function renderSearch(focus) {
    const input = document.getElementById("searchEverywhere");
    if (!input) return;
    if (input.value !== searchQueryText) input.value = searchQueryText;
    if (focus && !searchQueryText) setTimeout(() => input.focus({ preventScroll: true }), 30);
    fillSearch();
}

/* Название, артист и альбом трека так, как их сравнивает поиск, — один раз на
 * строку индекса, а не на каждую набранную букву. Ключ — сама строка: новый
 * индекс приходит новыми объектами, и старые сравнения уходят вместе с ним. */
const FOLDED_TRACKS = new WeakMap();
function foldedTrack(t) {
    let folded = FOLDED_TRACKS.get(t);
    if (folded === undefined) {
        /* Разделитель, которого нет в наборе: иначе «Moon» + «Light» находились бы по «nl». */
        folded = [t.title, t.artist, t.album].map(foldText).join("\n");
        FOLDED_TRACKS.set(t, folded);
    }
    return folded;
}

/* Недавние запросы под пустым полем (аудит 19.11, п. 14). Запрос
 * запоминается, когда им воспользовались: Enter или нажатие на найденное, —
 * а не на каждую букву, иначе список забивали бы «Ска», «Скр», «Скри». */
const RECENT_SEARCHES_KEY = "recentSearches";
const RECENT_SEARCHES_MAX = 5;

function recentSearches() {
    try {
        const list = JSON.parse(localStorage.getItem(RECENT_SEARCHES_KEY) || "[]");
        return Array.isArray(list) ? list.filter((q) => typeof q === "string" && q.trim()).slice(0, RECENT_SEARCHES_MAX) : [];
    } catch (e) {
        return [];
    }
}

function rememberSearch(text) {
    const q = String(text || "").trim();
    if (q.length < 2) return;
    const key = foldText(q);
    const list = [q, ...recentSearches().filter((old) => foldText(old) !== key)].slice(0, RECENT_SEARCHES_MAX);
    try { localStorage.setItem(RECENT_SEARCHES_KEY, JSON.stringify(list)); } catch (e) { /* приватное окно */ }
}

function forgetSearches() {
    try { localStorage.removeItem(RECENT_SEARCHES_KEY); } catch (e) { /* приватное окно */ }
    fillSearch();
}

function searchFor(text) {
    searchQueryText = text;
    const input = document.getElementById("searchEverywhere");
    if (input) input.value = text;
    const side = document.getElementById("sideSearch");
    if (side) side.value = text;
    fillSearch();
}

function recentSearchesSection() {
    const list = recentSearches();
    if (!list.length) return null;
    return labSection("Недавние запросы", { label: "Очистить", run: forgetSearches },
        el("div", "o-recent", "", ...list.map((q) => button("o-recent-item", () => searchFor(q), labIcon("search"), el("span", "", q)))));
}

async function fillSearch() {
    const body = document.getElementById("searchBody");
    const q = foldText(searchQueryText.trim());
    if (!q) {
        const moods = (homeDataForMoods || homeCache || {}).moods || [];
        put(body, recentSearchesSection(), moods.length ? labSection("Под настроение", null, el("div", "o-browse-grid", "",
            ...moods.filter((m) => m.tracks.length).map((m) =>
                button("o-browse", () => openMoodPage(m.key), labCover(m.tracks[0].path, THUMB_LARGE, m.name), el("span", "", m.name))))) : null);
        return;
    }
    const rows = await labIndex(true);
    if (foldText(searchQueryText.trim()) !== q) return;  // набрали дальше
    /* Ответили старым индексом — когда придёт свежий, выдача перерисуется. */
    if (labTracksPromise) {
        labTracksPromise.then((fresh) => {
            if (fresh !== rows && foldText(searchQueryText.trim()) === q) fillSearch();
        });
    }
    const hit = (s) => foldText(s).includes(q);
    const tracks = rows.filter((t) => foldedTrack(t).includes(q)).slice(0, 60);
    const groups = labGroups(rows);
    const artists = groups.artists.filter((a) => hit(a.name)).slice(0, 12);
    const albums = groups.albums.filter((g) => g.tracks.length > 1 && (hit(g.album) || hit(g.artist))).slice(0, 12);
    const youtube = button("o-yt-ask", () => {
        switchView("viewAdd");
        const field = document.getElementById("searchQuery");
        if (field) field.value = searchQueryText.trim();
        runSearch();
    }, labIcon("search"), el("span", "", "Найти «" + searchQueryText.trim() + "» на YouTube и скачать"));
    const parts = [];
    if (artists.length) {
        parts.push(labSection("Артисты", null, labShelf(artists.map((a) =>
            labCard(labCover(a.cover, THUMB_SMALL * 2, a.name, true), a.name, null, () => openArtistPage(a.name), "is-artist")), "is-artists")));
    }
    if (albums.length) {
        parts.push(labSection("Альбомы", null, labShelf(albums.map((g) =>
            labCard(labCover(g.tracks[0].path, THUMB_LARGE, g.artist), g.album, g.artist, () => openAlbumPage(g))))));
    }
    if (tracks.length) parts.push(labSection("Треки", null, labRows(tracks, false)));
    const nothing = !parts.length;
    if (nothing) parts.push(el("div", "o-empty", "", el("p", "", "В фонотеке ничего не нашлось по «" + searchQueryText.trim() + "».")));
    const yt = el("div", "o-yt", "", youtube);
    parts.push(yt);
    put(body, ...parts);
    markPlayingRow();
    /* Строчки песен — следом: ответ сервера приходит после названий. */
    const asked = searchQueryText;
    const lyricData = withoutShown(await lyricHits(asked), new Set(tracks.map((t) => t.path)));
    if (searchQueryText !== asked || !lyricData.hits.length || !body.contains(yt)) return;
    if (nothing) body.querySelector(".o-empty")?.remove();
    body.insertBefore(lyricHitsSection(lyricData, asked.trim()), yt);
    markPlayingRow();
}

(function wireSearch() {
    const input = document.getElementById("searchEverywhere");
    const side = document.getElementById("sideSearch");
    if (input) {
        input.addEventListener("input", () => {
            clearTimeout(searchTimer);
            searchTimer = setTimeout(() => {
                searchQueryText = input.value;
                if (side && side.value !== input.value) side.value = input.value;
                fillSearch();
            }, SEARCH_DEBOUNCE_MS);
        });
        input.addEventListener("keydown", (e) => { if (e.key === "Enter") rememberSearch(input.value); });
    }
    /* Нажали на найденное — запрос пригодился. Пустое поле — это нажатие на
     * недавний запрос или настроение, их не запоминаем. */
    const results = document.getElementById("searchBody");
    if (results) {
        results.addEventListener("click", (e) => {
            if (searchQueryText.trim() && e.target instanceof Element && e.target.closest("button, .track, a")
                && !e.target.closest("[aria-haspopup]")) rememberSearch(searchQueryText);  // «⋯» — ещё не выбор
        }, true);
    }
    if (side) {
        /* Поле в левой панели — тот же поиск: набор сразу открывает его. */
        side.addEventListener("input", () => {
            searchQueryText = side.value;
            if (activeView !== "viewSearch") switchView("viewSearch");
            else renderSearch(false);
        });
        side.addEventListener("keydown", (e) => {
            if (e.key === "Enter") { searchQueryText = side.value; rememberSearch(side.value); switchView("viewSearch"); }
        });
    }
})();

/* Перемешать подборку — тоже с выбором (умное или простое). */
function openPlaylistShuffle(anchor) {
    const name = player.playlist && player.playlist.name;
    if (!name) return;
    openShuffleChoice(anchor,
        () => {
            const note = document.getElementById("playlistNote");
            const entries = player.playlist.entries;
            shuffleWhole(() => entries, name, (text) => { if (note) note.textContent = text; });
        },
        () => loadShuffle("smart", name, "playlistNote", null, player.playlist.entries.slice()));
}

syncNav();

/* ---------------- Похожие треки под подборкой ----------------
 *
 * Как у Spotify под плейлистом: что из фонотеки звучит похоже, а ниже —
 * два-три трека не из неё (adder/playlist_similar.py). Две части приходят
 * отдельно: новое ждёт Deezer и не держит своё.
 *
 * Набор — на открытие подборки (navigation): перерисовка той же подборки
 * (отметка играющего, опрос, правка, «+») не перезапрашивает и не дёргает
 * список; заново — когда подборку открыли снова. Нажатие
 * на строку — играть похожие с неё; «+» — добавить трек в эту подборку. */
const SIMILAR_HIDDEN = new Set([typeof REPAIR_PLAYLIST === "string" ? REPAIR_PLAYLIST : "Клипы"]);
/* Ответы — на подборку на 10 минут: туда-обратно со страницы артиста не
 * должно снова звать Deezer (новое ждёт его до 6 с на слабом сервере). */
const SIMILAR_TTL_MS = 10 * 60 * 1000;
const similarCache = new Map();
let similarFor = "";

function similarFetch(name, part) {
    const key = name + "|" + part;
    const hit = similarCache.get(key);
    if (hit && Date.now() - hit.at < SIMILAR_TTL_MS) return hit.data;
    const base = "/api/playlists/" + encodeURIComponent(name) + "/similar" + (part === "new" ? "?part=new" : "");
    const data = fetch(base, { headers: headers() })
        .then((r) => (r.ok ? r.json() : null))
        .catch(() => null);
    similarCache.set(key, { at: Date.now(), data });
    /* Неудачу не помнить: в следующий раз — спросить снова. */
    data.then((d) => { if (!d) similarCache.delete(key); });
    return data;
}

function renderPlaylistSimilar(pl) {
    const box = document.getElementById("playlistSimilar");
    if (!box) return;
    const key = pl.name + "|" + navigation;
    if (key === similarFor) return;
    similarFor = key;
    box.hidden = true;
    document.getElementById("playlistSimilarRows").replaceChildren();
    document.getElementById("playlistSimilarNew").replaceChildren();
    document.getElementById("playlistSimilarNewBox").hidden = true;
    if (SIMILAR_HIDDEN.has(pl.name) || !pl.entries.length) return;
    const still = () => similarFor === key && player.playlist && player.playlist.name === pl.name;
    /* Уже добавленное в подборку (с прошлого показа) — не предлагать. */
    const inside = () => new Set((player.playlist ? player.playlist.entries : []).map((e) => e.path));
    similarFetch(pl.name, "library")
        .then((data) => {
            if (!data || !still()) return;
            const have = inside();
            const tracks = (Array.isArray(data.tracks) ? data.tracks : []).filter((t) => !have.has(t.path));
            if (!tracks.length) return;
            document.getElementById("playlistSimilarNote").textContent = data.by === "sound"
                ? "Из фонотеки, по звучанию. «+» — добавить в подборку"
                : "Из фонотеки, у тех же артистов. «+» — добавить в подборку";
            const rows = document.getElementById("playlistSimilarRows");
            rows.replaceChildren(...tracks.map((t, i) => similarRow(pl.name, t, tracks, i)));
            box.hidden = false;
        })
        .catch(() => { /* дополнение: без него так без него */ });
    similarFetch(pl.name, "new")
        .then((data) => {
            if (!data || !still()) return;
            const tracks = Array.isArray(data.tracks) ? data.tracks : [];
            if (!tracks.length) return;
            const note = document.getElementById("playlistSimilarNewNote");
            const rows = document.getElementById("playlistSimilarNew");
            rows.replaceChildren(...tracks.map((t, i) => similarNewRow(t, tracks, i, note)));
            document.getElementById("playlistSimilarNewBox").hidden = false;
            box.hidden = false;
        })
        .catch(() => { /* сеть молчит — нового нет */ });
}

function similarRow(name, t, tracks, i) {
    const row = libraryRow(t, tracks);
    row.classList.add("similar-track");
    row.play = () => playQueue(tracks, i, "manual");
    const add = document.createElement("button");
    add.type = "button";
    add.className = "ghost similar-add";
    add.textContent = "+";
    add.setAttribute("aria-label", `Добавить «${t.title}» в подборку`);
    add.title = "В эту подборку";
    add.onclick = (event) => {
        event.stopPropagation();
        addSimilarToPlaylist(name, t, row, add);
    };
    row.insertBefore(add, row.querySelector(".row-menu, .track-time"));
    return row;
}

async function addSimilarToPlaylist(name, t, row, add) {
    add.disabled = true;
    try {
        await flushSettled();
        const got = await fetch("/api/playlists/" + encodeURIComponent(name) + "/tracks", { headers: headers() });
        if (!got.ok) throw new Error("Ошибка " + got.status);
        const pl = withPendingEdit(await got.json());
        const paths = pl.entries.map((e) => e.path);
        if (!paths.includes(t.path)) {
            /* В начало — как «В подборку…»: только что добавленное хочется слышать сейчас. */
            paths.unshift(t.path);
            const result = await writePlaylistPaths(pl, paths, [t]);
            if (result.problem) throw new Error(result.problem);
            showWrittenPlaylist(name, result.saved);
        }
        /* Строка уходит из «Похожих»: трек уже в подборке. Новый набор — при
         * следующем открытии, а пока список не прыгает. */
        row.remove();
        setPlaylistNote("Добавлено: " + (t.title || "трек"));
    } catch (e) {
        add.disabled = false;
        setPlaylistNote("Не добавилось: " + humanError(e));
    }
}

function similarNewRow(t, tracks, i, note) {
    const row = el("div", "track similar-track is-new");
    row.dataset.trackPath = t.path;
    const cover = findCoverBox(t);
    cover.classList.add("cover");
    const info = el("div", "track-info", "",
        el("div", "track-title", t.title || ""), el("div", "track-artist", t.artist || ""));
    const time = el("span", "track-time", t.duration ? formatSeconds(t.duration) : "");
    row.append(cover, info, time);
    row.tabIndex = 0;
    row.setAttribute("role", "button");
    row.setAttribute("aria-label", `Слушать «${t.title || ""}» — ${t.artist || ""}`);
    const play = () => playWeekly(tracks, i, note);
    row.onclick = play;
    row.onkeydown = (event) => {
        if (event.key === "Enter" || event.key === " ") { event.preventDefault(); play(); }
    };
    return row;
}

/* ---------------- Итоги года ----------------
 *
 * Как Spotify Wrapped: слайды по горизонтали в окне на весь экран (GET
 * /api/stats/wrapped). Вход — в «Статистике» всегда, а на главной — баннер с
 * 1 декабря по 15 января (до 15 января — итоги прошлого года).
 *
 * Карусель — родная прокрутка со scroll-snap; кнопки «назад/вперёд» и точки
 * только просят прокрутку, а номер слайда, точки и объявление для чтения с
 * экрана считаются из того, где прокрутка остановилась (scrollend, без него —
 * пауза после scroll). Листать по кругу не нужно: это рассказ с концом. */
const MONTHS_OF = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
    "сентября", "октября", "ноября", "декабря"];
const WRAPPED_BANNER_KEY = "wrappedBannerHidden";
let wrappedData = null;
let wrappedTarget = null;   // куда сейчас листают кнопкой или точкой
let wrappedSettled = 0;
let wrappedTargetAt = 0;
let wrappedTargetTimer = 0;
let wrappedTicket = 0;

function wrappedYearNow(now = new Date()) {
    return now.getMonth() === 0 && now.getDate() <= 15 ? now.getFullYear() - 1 : now.getFullYear();
}

function wrappedSeason(now = new Date()) {
    return now.getMonth() === 11 || (now.getMonth() === 0 && now.getDate() <= 15);
}

function dayWords(key) {
    const [, m, d] = String(key || "").split("-").map(Number);
    return m && d ? `${d} ${MONTHS_OF[m - 1]}` : "";
}

function hoursWord(seconds) {
    const h = Math.round((seconds || 0) / 3600);
    return h >= 1 ? plural(h, "час", "часа", "часов") : listenTime(seconds);
}

/* Баннер на главной: только в сезон и пока его не закрыли в этом сезоне. */
function wrappedBanner() {
    if (!wrappedSeason()) return null;
    const year = wrappedYearNow();
    try { if (localStorage.getItem(WRAPPED_BANNER_KEY) === String(year)) return null; } catch (e) { /* нет */ }
    const close = button("icon-button wrapped-banner-close", () => {
        try { localStorage.setItem(WRAPPED_BANNER_KEY, String(year)); } catch (e) { /* нет */ }
        banner.remove();
    }, document.createTextNode("×"));
    close.setAttribute("aria-label", "Скрыть баннер итогов");
    const banner = el("section", "o-section wrapped-banner", "",
        el("div", "wrapped-banner-text", "",
            el("strong", "", `Ваши итоги ${year}`),
            el("span", "", "Сколько слушали, кого и что чаще всего")),
        button("wrapped-banner-open", () => openWrapped(year), document.createTextNode("Смотреть")),
        close);
    return banner;
}

/* Вход в «Статистике» — всегда. */
function wrappedEntry() {
    const year = wrappedYearNow();
    return button("wrapped-entry", () => openWrapped(year),
        el("span", "wrapped-entry-title", `Итоги ${year}`),
        el("span", "wrapped-entry-sub", "Артист и песня года, когда слушали"),
        labIcon("chevron"));
}

async function openWrapped(year) {
    const dialog = document.getElementById("wrappedDialog");
    if (!dialog) return;
    document.getElementById("wrappedTitle").textContent = `Итоги ${year}`;
    const track = document.getElementById("wrappedTrack");
    track.replaceChildren(el("div", "wrapped-slide is-loading", "", el("p", "wrapped-small", "Считаю…")));
    document.getElementById("wrappedMarkers").replaceChildren();
    if (!dialog.open) dialog.showModal();
    /* Закрыли и открыли снова — поздний ответ первого раза не рисуем. */
    const ticket = ++wrappedTicket;
    let data = null;
    try {
        const r = await fetch("/api/stats/wrapped?year=" + encodeURIComponent(year), { headers: headers() });
        if (r.ok) data = await r.json();
    } catch (e) { /* ниже — «не собралось» */ }
    if (!dialog.open || ticket !== wrappedTicket) return;
    wrappedData = data;
    const slides = data ? wrappedSlides(data) : [];
    if (!slides.length) {
        track.replaceChildren(el("div", "wrapped-slide", "",
            el("p", "wrapped-big", data ? "Пока пусто" : "Не собралось"),
            el("p", "wrapped-small", data
                ? `В ${year} году в этом плеере ещё ничего не слушали.`
                : "Не удалось посчитать итоги — попробуйте ещё раз.")));
        return;
    }
    slides.forEach((slide, i) => {
        slide.setAttribute("role", "group");
        slide.setAttribute("aria-roledescription", "слайд");
        slide.setAttribute("aria-label", `${i + 1} из ${slides.length}`);
    });
    track.replaceChildren(...slides);
    track.scrollLeft = 0;
    const markers = document.getElementById("wrappedMarkers");
    markers.replaceChildren(...slides.map((_, i) => {
        const dot = button("wrapped-dot", () => wrappedGo(i));
        dot.setAttribute("aria-label", `Слайд ${i + 1}`);
        return dot;
    }));
    wrappedSettled = 0;
    wrappedMark(0);
    wrappedButtons(0);
}

function wrappedSlides(d) {
    if (!d.plays) return [];
    const slides = [];
    const since = d.first && d.first > `${d.year}-01-01`
        ? `С ${dayWords(d.first)} — с тех пор, как плеер ведёт журнал` : "";
    slides.push(el("div", "wrapped-slide is-intro", "",
        el("p", "wrapped-small", `Ваш ${d.year}`),
        el("p", "wrapped-big", hoursWord(d.seconds)),
        el("p", "wrapped-mid", "музыки"),
        el("p", "wrapped-small", [
            plural(d.plays, "прослушивание", "прослушивания", "прослушиваний"),
            plural(d.tracks_count, "трек", "трека", "треков"),
            plural(d.artists_count || 0, "артист", "артиста", "артистов"),
        ].join(" · ")),
        since ? el("p", "wrapped-note", since) : null));

    const artists = d.top_artists || [];
    if (artists.length) {
        const a = artists[0];
        slides.push(el("div", "wrapped-slide is-artist", "",
            el("p", "wrapped-small", "Артист года"),
            labArtistCover(a.name, a.cover, THUMB_LARGE, true),
            el("p", "wrapped-big is-name", a.name),
            el("p", "wrapped-small", `${listenTime(a.seconds)} · ${timesWord(a.plays)} · ${plural(a.tracks, "трек", "трека", "треков")}`),
            button("wrapped-action", () => { document.getElementById("wrappedDialog").close(); openArtistPage(a.name); },
                document.createTextNode("Открыть артиста"))));
        const list = el("ol", "wrapped-list");
        for (const x of artists) {
            list.appendChild(el("li", "", "",
                labArtistCover(x.name, x.cover, THUMB_SMALL, true),
                el("span", "wrapped-list-text", "", el("span", "wrapped-list-title", x.name),
                    el("span", "wrapped-list-sub", listenTime(x.seconds)))));
        }
        slides.push(el("div", "wrapped-slide", "", el("p", "wrapped-mid", "Чаще всего"), list));
    }

    const tracks = d.top_tracks || [];
    if (tracks.length) {
        const t = tracks[0];
        const cover = el("div", "o-cover wrapped-cover");
        loadTrackCover(cover, t.path, THUMB_LARGE);
        const list = el("ol", "wrapped-list");
        for (const x of tracks.slice(1)) {
            list.appendChild(el("li", "", "",
                el("span", "wrapped-list-text", "", el("span", "wrapped-list-title", x.title || ""),
                    el("span", "wrapped-list-sub", `${x.artist || ""} · ${timesWord(x.plays)}`))));
        }
        slides.push(el("div", "wrapped-slide is-track", "",
            el("p", "wrapped-small", "Песня года"),
            cover,
            el("p", "wrapped-big is-name", t.title || ""),
            el("p", "wrapped-small", `${t.artist || ""} · ${timesWord(t.plays)}`),
            list.childElementCount ? list : null));
    }

    const parts = d.parts_of_day || [];
    const when = el("div", "wrapped-slide is-when", "", el("p", "wrapped-small", "Когда слушали"),
        el("p", "wrapped-big", d.top_part || ""));
    if (parts.length) {
        const bars = el("div", "wrapped-parts");
        for (const p of parts) {
            const bar = el("div", "wrapped-part" + (p.name === d.top_part ? " is-top" : ""));
            bar.style.setProperty("--share", String(p.share || 0));
            bar.append(el("span", "wrapped-part-name", `${p.name} · ${Math.round((p.share || 0) * 100)} %`), el("span", "wrapped-part-fill"));
            bars.appendChild(bar);
        }
        when.appendChild(bars);
    }
    if (d.top_day) when.appendChild(el("p", "wrapped-small", `Самый музыкальный день — ${dayWords(d.top_day.date)}: ${listenTime(d.top_day.seconds)}`));
    if (d.streak && d.streak.days > 1) {
        when.appendChild(el("p", "wrapped-small",
            `Без перерыва — ${plural(d.streak.days, "день", "дня", "дней")} подряд, с ${dayWords(d.streak.from)} по ${dayWords(d.streak.to)}`));
    }
    if (d.on_repeat) {
        when.appendChild(el("p", "wrapped-small",
            `На повторе: «${d.on_repeat.title || ""}» — ${timesWord(d.on_repeat.plays)} за один день, ${dayWords(d.on_repeat.date)}`));
    }
    slides.push(when);

    const playlist = d.playlist || [];
    const finale = el("div", "wrapped-slide is-finale", "",
        el("p", "wrapped-small", `${d.year} — ${hoursWord(d.seconds)}`),
        el("p", "wrapped-big", "Спасибо, что слушали"),
        d.complete ? null : el("p", "wrapped-note", "Год ещё идёт — итоги дополняются каждый день"));
    if (playlist.length) {
        finale.appendChild(button("wrapped-action is-primary", () => {
            document.getElementById("wrappedDialog").close();
            playQueue(playlist, 0, "manual");
        }, document.createTextNode(`Слушать лучшее ${d.year}`)));
        finale.appendChild(el("p", "wrapped-note", `${plural(playlist.length, "трек", "трека", "треков")}, которые вы слушали чаще всего`));
    }
    slides.push(finale);
    return slides;
}

/* Номер слайда — по тому, чей центр ближе к центру дорожки. */
function wrappedCurrent() {
    const track = document.getElementById("wrappedTrack");
    const mid = track.scrollLeft + track.clientWidth / 2;
    let best = 0, gap = Infinity;
    [...track.children].forEach((slide, i) => {
        const d = Math.abs(slide.offsetLeft + slide.offsetWidth / 2 - mid);
        if (d < gap) { gap = d; best = i; }
    });
    return best;
}

function wrappedGo(i) {
    const track = document.getElementById("wrappedTrack");
    const slide = track.children[i];
    if (!slide) return;
    /* Уже здесь — прокрутки не будет, и scrollend не придёт: цель не ставить,
     * иначе она так и висела бы (рецензия 24.11). */
    if (i === wrappedCurrent()) { wrappedTarget = null; wrappedSettle(); return; }
    wrappedTarget = i;
    wrappedTargetAt = Date.now();
    clearTimeout(wrappedTargetTimer);
    /* Страховка: прокрутка оборвалась без scrollend — цель снимается сама. */
    wrappedTargetTimer = setTimeout(() => { wrappedTarget = null; wrappedSettle(); }, 1200);
    wrappedMark(i);
    const smooth = window.matchMedia("(prefers-reduced-motion: no-preference)").matches;
    /* scrollBy по дорожке, не scrollIntoView: тот прокрутил бы и страницу. */
    track.scrollBy({
        left: slide.offsetLeft + slide.offsetWidth / 2 - (track.scrollLeft + track.clientWidth / 2),
        behavior: smooth ? "smooth" : "auto",
    });
}

function wrappedStep(step) {
    const from = wrappedTarget !== null ? wrappedTarget : wrappedCurrent();
    const count = document.getElementById("wrappedTrack").childElementCount;
    wrappedGo(Math.max(0, Math.min(count - 1, from + step)));
}

function wrappedMark(i) {
    document.querySelectorAll("#wrappedMarkers .wrapped-dot").forEach((dot, n) => {
        if (n === i) dot.setAttribute("aria-current", "true");
        else dot.removeAttribute("aria-current");
    });
}

function wrappedButtons(i) {
    const count = document.getElementById("wrappedTrack").childElementCount;
    const prev = document.querySelector(".wrapped-prev");
    const next = document.querySelector(".wrapped-next");
    const focused = document.activeElement;
    prev.disabled = i <= 0;
    next.disabled = i >= count - 1;
    /* Кнопка с фокусом стала недоступной — фокус на соседнюю, а не в никуда. */
    if (focused === prev && prev.disabled && !next.disabled) next.focus();
    else if (focused === next && next.disabled && !prev.disabled) prev.focus();
}

function wrappedSettle() {
    const track = document.getElementById("wrappedTrack");
    if (!track || !track.childElementCount) return;
    const i = wrappedCurrent();
    /* Остановилась прежняя прокрутка, а до цели ещё едем — ждём следующей. */
    if (wrappedTarget !== null && wrappedTarget !== i && Date.now() - wrappedTargetAt < 150) return;
    wrappedTarget = null;
    clearTimeout(wrappedTargetTimer);
    wrappedMark(i);
    wrappedButtons(i);
    if (i !== wrappedSettled) {
        wrappedSettled = i;
        document.getElementById("wrappedStatus").textContent = `Слайд ${i + 1} из ${track.childElementCount}`;
    }
}

document.addEventListener("DOMContentLoaded", () => {
    const track = document.getElementById("wrappedTrack");
    if (!track) return;
    document.querySelector(".wrapped-prev").addEventListener("click", () => wrappedStep(-1));
    document.querySelector(".wrapped-next").addEventListener("click", () => wrappedStep(1));
    /* Палец или колесо перехватили прокрутку кнопкой — цель больше не наша. */
    for (const type of ["pointerdown", "touchstart", "wheel"]) {
        track.addEventListener(type, () => { wrappedTarget = null; }, { passive: true });
    }
    let frame = 0;
    track.addEventListener("scroll", () => {
        if (wrappedTarget !== null || frame) return;
        frame = requestAnimationFrame(() => { frame = 0; wrappedMark(wrappedCurrent()); });
    }, { passive: true });
    if ("onscrollend" in window) {
        track.addEventListener("scrollend", wrappedSettle);
    } else {
        let timer = 0;
        track.addEventListener("scroll", () => { clearTimeout(timer); timer = setTimeout(wrappedSettle, 120); }, { passive: true });
    }
    document.getElementById("wrappedDialog").addEventListener("close", () => {
        wrappedTarget = null;
        document.getElementById("wrappedStatus").textContent = "";
    });
});
