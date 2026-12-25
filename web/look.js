/* Оформление «Обложка» (с 01.10.2026): то, чего нет в CSS.
 *
 * 1. Цвет из обложки. Акцент и фон большого плеера берутся из обложки того,
 *    что играет. Выключается в «Настройки → Вид и звук» и в «⋯» плеера; без него
 *    тема прежняя, чёрно-белая. Выбор живёт в этом браузере.
 * 2. Большой плеер на телефоне. Панель #player внизу — мини-плеер; нажатие
 *    раскрывает её во весь экран, жест вниз или «назад» сворачивают. Текст
 *    песни и очередь на это время переезжают внутрь неё: те же узлы, что и в
 *    середине страницы, поэтому player.js продолжает вести их по своим id.
 *
 * Всё, что приходит из тегов, сюда не попадает: здесь только цвета, классы
 * и перестановка уже готовых узлов.
 */

/* ---------------- Цвет из обложки ---------------- */

const TINT_KEY = "coverTint";
let tintRgb = null;
let tintFor = null;

function tintEnabled() {
    try { return localStorage.getItem(TINT_KEY) !== "0"; } catch (e) { return true; }
}

function toHsl([r, g, b]) {
    r /= 255; g /= 255; b /= 255;
    const max = Math.max(r, g, b), min = Math.min(r, g, b);
    const l = (max + min) / 2;
    let h = 0, s = 0;
    if (max !== min) {
        const d = max - min;
        s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
        h = max === r ? (g - b) / d + (g < b ? 6 : 0) : max === g ? (b - r) / d + 2 : (r - g) / d + 4;
        h *= 60;
    }
    return [Math.round(h), Math.round(s * 100), Math.round(l * 100)];
}

/* Акцент — это и текст на серых плашках (#1c1c1e, материал вкладок), не
 * только на чёрном: светлота 74% держит от 4,5 : 1 и там при любом оттенке
 * (68% хватало только на чёрном). Фон большого плеера — тёмный под белым. */
function applyTint() {
    const app = document.querySelector(".app");
    if (!app) return;
    for (const box of document.querySelectorAll("#coverTintSwitch")) box.checked = tintEnabled();
    if (!tintEnabled()) {
        app.classList.remove("is-tinted");
        for (const name of ["--tint", "--tint-deep", "--tint-mid"]) app.style.removeProperty(name);
        document.documentElement.style.removeProperty("--glow");
        return;
    }
    /* Ничего не играет или обложка почти серая (насыщенность ниже 15%) —
     * малиновый «Обложки», как в варианте: серый акцент был тусклее белого
     * текста, и играющая строка терялась. */
    let h = 350, sat = 92, real = false;
    if (tintRgb && toHsl(tintRgb)[1] >= 15) {
        const [hue, s] = toHsl(tintRgb);
        h = hue;
        sat = Math.max(55, Math.min(90, s + 20));
        real = true;
    }
    app.style.setProperty("--tint", `hsl(${h} ${sat}% 72%)`);
    app.style.setProperty("--tint-deep", `hsl(${h} ${Math.min(sat, 55)}% 14%)`);
    app.style.setProperty("--tint-mid", `hsl(${(h + 18) % 360} ${Math.min(sat, 60)}% 28%)`);
    /* Подсветка за шапкой — у body, вне .app: ей цвет отдаётся отдельно.
     * Только от настоящей обложки: без неё в «Обложке» подсветки нет. */
    if (real) document.documentElement.style.setProperty("--glow", `hsl(${h} ${sat}% 60%)`);
    else document.documentElement.style.removeProperty("--glow");
    app.classList.add("is-tinted");
}

function setCoverTint(on) {
    try { localStorage.setItem(TINT_KEY, on ? "1" : "0"); } catch (e) { /* приватное окно */ }
    applyTint();
    paintPageTint();
}

/* Средний цвет по насыщенным точкам уменьшенной копии: фон обложки обычно
 * тёмный или белый, и простое среднее давало грязно-серый почти всегда. */
function colorOf(url) {
    return new Promise((resolve) => {
        const img = new Image();
        img.onload = () => {
            try {
                const c = document.createElement("canvas");
                c.width = c.height = 24;
                const g = c.getContext("2d", { willReadFrequently: true });
                g.drawImage(img, 0, 0, 24, 24);
                const px = g.getImageData(0, 0, 24, 24).data;
                let r = 0, gg = 0, b = 0, w = 0, ar = 0, ag = 0, ab = 0;
                for (let i = 0; i < px.length; i += 4) {
                    const R = px[i], G = px[i + 1], B = px[i + 2];
                    const max = Math.max(R, G, B), min = Math.min(R, G, B);
                    const sat = max ? (max - min) / max : 0;
                    const weight = sat * sat * (max / 255) + 0.0001;
                    r += R * weight; gg += G * weight; b += B * weight; w += weight;
                    ar += R; ag += G; ab += B;
                }
                const n = px.length / 4;
                resolve(w > 0.5 ? [r / w, gg / w, b / w].map(Math.round)
                    : [ar / n, ag / n, ab / n].map(Math.round));
            } catch (e) { resolve(null); }
        };
        img.onerror = () => resolve(null);
        img.src = url;
    });
}

/* player.js сообщает, что обложка играющего трека загрузилась (или что её нет). */
let nowArtUrl = null;            // обложка играющего трека (600 px), для «крупно»
let nowArtPath = null;           // …и чья она: nowRequested меняется раньше, чем приходит картинка

/* Чёткая обложка раскрытого плеера. 600 точек на экране айфона (345 pt × 3)
 * растягивались почти вдвое. Сразу видна прежняя, а 1200 встаёт на её место,
 * когда уже раскодирована. Нужна не всем экранам — спрашиваем по размеру. */
let sharpArt = null;             // {path, url}

function dropSharpArt() {
    if (!sharpArt) return;
    const { url } = sharpArt;
    sharpArt = null;
    setTimeout(() => URL.revokeObjectURL(url), 400);
}

function sharpenArt() {
    const art = document.getElementById("playerArt");
    const path = nowArtPath;
    if (!art || !path || !nowArtUrl || (sharpArt && sharpArt.path === path)) return;
    if (art.clientWidth * (window.devicePixelRatio || 1) < 700) return;
    fetch("/api/cover?path=" + encodeURIComponent(path) + "&size=1200", { headers: headers(), cache: "no-cache" })
        .then((r) => (r.ok ? r.blob() : null))
        .then(async (blob) => {
            if (!blob || nowArtPath !== path) return;
            const url = URL.createObjectURL(blob);
            const probe = new Image();
            probe.src = url;
            try { await probe.decode(); } catch (e) { URL.revokeObjectURL(url); return; }
            if (nowArtPath !== path || sharpArt) { URL.revokeObjectURL(url); return; }
            sharpArt = { path, url };
            art.style.backgroundImage = `url("${url}")`;
        })
        .catch(() => { /* нет сети — остаётся прежняя */ });
}

document.addEventListener("nowcover", (event) => {
    const url = event.detail && event.detail.url;
    nowArtUrl = url || null;
    /* player.js шлёт событие, только когда картинка пришла для nowRequested. */
    nowArtPath = url && typeof nowRequested === "string" ? nowRequested : null;
    /* Окно открыто с обложки плеера, а трек сменился — показать новую. */
    if (coverZoomFromPlayer) {
        if (url) zoomNowCover();
        else closeCoverZoom();
    }
    const art = document.getElementById("playerArt");
    if (art) {
        art.style.backgroundImage = url ? `url("${url}")` : "";
        art.classList.toggle("is-empty", !url);
    }
    dropSharpArt();
    if (sheetOpen()) sharpenArt();
    const bg = document.getElementById("player");
    if (bg) bg.style.setProperty("--art", url ? `url("${url}")` : "none");
    tintFor = url;
    if (!url) { tintRgb = null; applyTint(); return; }
    colorOf(url).then((rgb) => {
        if (tintFor !== url) return;   // трек уже сменился
        tintRgb = rgb;
        applyTint();
    });
});

/* ---------------- Шапка страницы — в цвет своей обложки ----------------
 *
 * У подборки, альбома и артиста — цвет их обложки, а не того, что играет
 * (тот — в акценте). Красит #views::before в style.css; выключили «Цвет из
 * обложки» — шапка чёрная, как раньше. */
const pageTints = new Map();     // раздел → [r, g, b] | null
const pageTintAsked = new Map(); // раздел → номер запроса: поздний ответ не в счёт

function paintPageTint() {
    const views = document.getElementById("views");
    const rgb = tintEnabled() ? pageTints.get(activeView) : null;
    views.classList.toggle("has-page-tint", Boolean(rgb));
    if (!rgb) return;
    const [h, s] = toHsl(rgb);
    /* Почти серая обложка так и остаётся серой, а не получает чужой цвет. */
    const sat = s < 12 ? s : Math.max(35, Math.min(70, s));
    views.style.setProperty("--page-tint", `hsl(${h} ${sat}% 26%)`);
    views.style.setProperty("--page-deep", `hsl(${h} ${Math.min(sat, 40)}% 12%)`);
}

function setPageTint(view, url) {
    const ask = (pageTintAsked.get(view) || 0) + 1;
    pageTintAsked.set(view, ask);
    if (!url) {
        pageTints.delete(view);
        paintPageTint();
        return;
    }
    colorOf(url).then((rgb) => {
        if (pageTintAsked.get(view) !== ask) return;
        pageTints.set(view, rgb);
        paintPageTint();
    });
}

/* Картинка в обложке появляется, когда доедет: сказать один раз. */
function whenArt(box, then) {
    const ready = () => {
        const img = box.querySelector("img");
        if (img) then(img);
        return Boolean(img);
    };
    if (ready()) return;
    const seen = new MutationObserver(() => { if (ready()) seen.disconnect(); });
    seen.observe(box, { childList: true });
}

/* ---------------- Тонкая шапка при прокрутке ----------------
 *
 * Крупный заголовок уехал вверх — его текст остаётся сверху в тонкой полосе,
 * как в приложениях iOS. Диктору она не нужна: заголовок на странице есть. */
const TITLE_OF = { viewPlaylist: "#playlistName", viewAlbum: ".o-col-title", viewMood: ".o-col-title", viewArtist: ".o-hero-text h1" };
let titleSeen = null;

/* Сдвинули страницу — у «‹ Назад» появляется подложка. */
document.addEventListener("scroll", (event) => {
    const views = document.getElementById("views");
    if (event.target === document) views.classList.toggle("is-scrolled", document.scrollingElement.scrollTop > 8);
    else if (event.target === views) views.classList.toggle("is-scrolled", views.scrollTop > 8);
}, { capture: true, passive: true });

function followTitle() {
    if (titleSeen) titleSeen.disconnect();
    titleSeen = null;
    const bar = document.getElementById("stickyTitle");
    if (!bar) return;
    bar.classList.remove("is-on");
    // В поиске сверху прилипает само поле, у текста песни — своя прокрутка.
    if (activeView === "viewSearch" || activeView === "viewLyrics") return;
    const own = TITLE_OF[activeView];
    const title = own ? document.querySelector(`#${activeView} ${own}`) : document.getElementById("viewTitle");
    if (!title) return;
    titleSeen = new IntersectionObserver(([entry]) => {
        bar.firstElementChild.textContent = title.textContent;
        bar.classList.toggle("is-on", title.isConnected && !entry.isIntersecting
            && entry.boundingClientRect.height > 0 && entry.boundingClientRect.bottom < 100);
    }, { rootMargin: "-24px 0px 0px 0px" });
    titleSeen.observe(title);
}

/* ---------------- Большой плеер на телефоне ---------------- */

const WIDE = window.matchMedia("(min-width: 1100px)");
let sheetPanel = null;          // "lyrics" | "queue" | null
const homes = new Map();        // узел → {parent, next}: куда вернуть

function sheetOpen() {
    const app = document.querySelector(".app");
    return Boolean(app && app.classList.contains("player-open"));
}

/* ---------------- Перелёт обложки ----------------
 *
 * Раскрыли — обложка из мини-плеера долетает до своего места в большом;
 * свернули — лист уезжает вниз, а она возвращается. Летит копия, а сам плеер
 * меняется сразу: кнопки и «назад» не ждут конца движения. */
const FLY_MS = 420;
const FLY_EASE = "cubic-bezier(.22, .9, .24, 1)";
let sheetDrop = 0;      // докуда лист утянули пальцем, когда отпустили
let flying = [];

const calmMotion = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;

function stopFlying() {
    for (const node of flying) node.remove();
    flying = [];
    document.getElementById("playerArt").style.visibility = "";
}

function artBox(art) {
    const { left, top, width } = art.getBoundingClientRect();
    return { left, top, width };
}

/* В раскрытом плеере — по раскладке, а не getBoundingClientRect: лист сам ещё
 * едет. На паузе обложка меньше (style.css, .is-paused). */
function sheetArtBox(art) {
    const width = art.offsetWidth * (document.getElementById("player").classList.contains("is-paused") ? 0.82 : 1);
    const inset = (art.offsetWidth - width) / 2;
    return { left: art.offsetLeft + inset, top: art.offsetTop + inset, width };
}

function flyArt(from, to) {
    const art = document.getElementById("playerArt");
    const picture = getComputedStyle(art).backgroundImage;
    if (!from.width || !to.width || picture === "none") return;
    const copy = document.createElement("div");
    copy.className = "art-fly";
    copy.style.cssText = `left:${to.left}px;top:${to.top}px;width:${to.width}px;height:${to.width}px`;
    copy.style.backgroundImage = picture;
    document.body.append(copy);
    flying.push(copy);
    art.style.visibility = "hidden";
    const scale = from.width / to.width;
    copy.animate([
        { transform: `translate(${from.left - to.left}px, ${from.top - to.top}px) scale(${scale})`, borderRadius: `${8 / scale}px` },
        { transform: "none", borderRadius: "10px" },
    ], { duration: FLY_MS, easing: FLY_EASE }).finished.then(() => {
        if (flying.includes(copy)) stopFlying();
    }, () => { /* прервали — убрано в stopFlying */ });
}

function dropSheet(from) {
    const sheet = document.createElement("div");
    sheet.className = "sheet-fall";
    const bar = document.getElementById("player");
    const look = getComputedStyle(bar);
    sheet.style.background = `linear-gradient(180deg, color-mix(in srgb, ${look.getPropertyValue("--sheet-mid")} 45%, #141414), `
        + `color-mix(in srgb, ${look.getPropertyValue("--sheet-deep")} 45%, #0a0a0a) 55%, #060606)`;
    document.body.append(sheet);
    flying.push(sheet);
    sheet.animate([{ transform: `translateY(${from}px)` }, { transform: "translateY(100%)" }],
        { duration: 300, easing: "cubic-bezier(.4, 0, .7, .4)", fill: "forwards" })
        .finished.then(() => sheet.remove(), () => { /* уже убран */ });
}

function expandPlayer(from) {
    /* На компьютере название в полосе выделяют мышью — раскрывает только
     * обложка (и кнопки текста и очереди). */
    if (WIDE.matches && from === "track") return;
    const app = document.querySelector(".app");
    /* Плеер уже раскрыт: обложка в нём открывает себя крупно. */
    if (app && sheetOpen() && from === "art") { zoomNowCover(); return; }
    if (!app || sheetOpen() || document.getElementById("player").hidden) return;
    stopFlying();
    const art = document.getElementById("playerArt");
    const small = artBox(art);
    app.classList.add("player-open");
    document.documentElement.classList.add("sheet-lock");
    setModal(true);
    const facts = document.getElementById("nowFacts");
    if (facts) borrow(facts, document.getElementById("playerFacts"));
    /* Своя запись в истории: «назад» на телефоне сворачивает плеер, а не
     * уводит со страницы. */
    history.pushState({ playerOpen: true }, "");
    requestAnimationFrame(sharpenArt);  // размер обложки известен после раскладки
    document.getElementById("playerGrab").focus({ preventScroll: true, focusVisible: false });
    /* На компьютере справа место под текст — открываем сразу его, как в
     * варианте; на телефоне — большая обложка. */
    if (WIDE.matches && !sheetPanel) showInSheet("lyrics");
    if (!calmMotion()) {
        flyArt(small, sheetArtBox(art));
    }
}

/* Раскрытый плеер — окно поверх страницы: диктор называет его диалогом, а
 * Tab не уходит в разделы под ним (inert на всём, кроме плеера). */
function setModal(on) {
    const app = document.querySelector(".app");
    const bar = document.getElementById("player");
    const art = document.getElementById("playerArt");
    for (const child of app.children) {
        if (child !== bar) child.inert = on;
    }
    /* Плашка сообщений — внутрь плеера: вокруг него всё отключено, и «×» с
     * «Отменить» не нажимались бы. */
    const toast = document.getElementById("toast");
    toast.inert = false;
    (on ? bar : app).append(toast);
    if (on) {
        bar.setAttribute("role", "dialog");
        bar.setAttribute("aria-modal", "true");
        bar.setAttribute("aria-label", "Сейчас играет");
        /* Обложка в раскрытом плеере открывает себя крупно. */
        art.setAttribute("aria-label", "Обложка крупно");
        art.title = "Обложка крупно";
    } else {
        bar.removeAttribute("role");
        bar.removeAttribute("aria-modal");
        bar.removeAttribute("aria-label");
        art.setAttribute("aria-label", "Открыть плеер");
        art.title = "Открыть плеер";
    }
}

/* ---------------- Обложка крупно ----------------
 *
 * Сразу показываем то, что уже есть на экране (миниатюра 600 px), и тут же
 * просим у службы картинку из файла как есть (size=0): она чётче, а пока
 * идёт, окно не пустое. Нет её (трек не из фонотеки, сбой, нет сети) —
 * остаётся миниатюра. Свою ссылку на полную картинку отпускаем, когда она
 * больше не показана; чужие (миниатюры player.js и app.js) не трогаем. */
let coverZoomTicket = 0;
let coverZoomBlob = null;        // своя ссылка на полную картинку
let coverZoomFetch = null;       // AbortController загрузки полной
let coverZoomFromPlayer = false; // открыто с обложки плеера: следует за треком
let coverZoomOpenedAt = 0;

function dropCoverZoomBlob(img) {
    if (!coverZoomBlob) return;
    const url = coverZoomBlob;
    coverZoomBlob = null;
    /* Отпускаем после того, как картинка ушла с экрана. */
    setTimeout(() => {
        if (img.getAttribute("src") === url) img.removeAttribute("src");
        URL.revokeObjectURL(url);
    }, 400);
}

function showCoverZoom(previewUrl, path, label) {
    const dialog = document.getElementById("coverDialog");
    const img = document.getElementById("coverDialogImg");
    const ticket = ++coverZoomTicket;
    if (coverZoomFetch) coverZoomFetch.abort();
    coverZoomFetch = null;
    const old = coverZoomBlob;
    img.src = previewUrl;
    if (old) { coverZoomBlob = old; dropCoverZoomBlob(img); }
    img.alt = label ? "Обложка: " + label : "Обложка";
    dialog.setAttribute("aria-label", img.alt);
    if (!path) return;
    const controller = new AbortController();
    coverZoomFetch = controller;
    fetch("/api/cover?path=" + encodeURIComponent(path) + "&size=0",
        { headers: headers(), signal: controller.signal })
        .then((r) => (r.ok ? r.blob() : null))
        .then((blob) => {
            if (!blob || ticket !== coverZoomTicket || !dialog.open) return;
            const url = URL.createObjectURL(blob);
            /* Подменяем, только когда полная уже декодирована: иначе мигнёт. */
            const probe = new Image();
            probe.onload = () => {
                if (ticket !== coverZoomTicket || !dialog.open) { URL.revokeObjectURL(url); return; }
                img.src = url;
                coverZoomBlob = url;
            };
            probe.onerror = () => URL.revokeObjectURL(url);
            probe.src = url;
        })
        .catch(() => { /* отменили или сбой — остаётся миниатюра */ });
}

function openCoverZoom(previewUrl, path, label, fromPlayer = false) {
    const dialog = document.getElementById("coverDialog");
    if (!dialog || !previewUrl) return;
    coverZoomFromPlayer = fromPlayer;
    if (!dialog.open) {
        dialog.removeAttribute("data-closing");
        coverZoomOpenedAt = performance.now();
        dialog.showModal();
    }
    showCoverZoom(previewUrl, path, label);
}

function zoomNowCover() {
    const art = document.getElementById("playerArt");
    if (!nowArtUrl || (art && art.classList.contains("is-empty"))) return;
    const title = document.getElementById("playerTitle");
    openCoverZoom(nowArtUrl, nowArtPath, title ? title.textContent.trim() : "", true);
}

/* Плавный уход там, где браузер не умеет анимировать выход из верхнего слоя
 * (Firefox, Safari): сначала data-closing и переход, потом close(). */
let coverDisplayTransition;
function canTransitionDisplay() {
    if (coverDisplayTransition !== undefined) return coverDisplayTransition;
    if (!window.CSS || !CSS.supports || !CSS.supports("transition-behavior", "allow-discrete") || !document.body) {
        coverDisplayTransition = false;
        return false;
    }
    const probe = document.createElement("div");
    probe.style.cssText = "transition: display 1s allow-discrete !important; display: block;";
    document.body.appendChild(probe);
    getComputedStyle(probe).display;
    probe.style.display = "none";
    coverDisplayTransition = getComputedStyle(probe).display === "block";
    probe.remove();
    return coverDisplayTransition;
}

async function closeCoverZoom() {
    const dialog = document.getElementById("coverDialog");
    if (!dialog || !dialog.open) return;
    coverZoomFromPlayer = false;
    if (!(CSS.supports("overlay", "auto") && canTransitionDisplay())) {
        if (dialog.hasAttribute("data-closing")) return;
        dialog.setAttribute("data-closing", "");
        const animations = dialog.getAnimations({ subtree: true });
        if (animations.length) {
            await Promise.race([
                Promise.allSettled(animations.map((a) => a.finished)),
                new Promise((r) => setTimeout(r, 600)),
            ]);
        }
        if (!dialog.hasAttribute("data-closing")) return;
        dialog.removeAttribute("data-closing");
    }
    dialog.close();
}

(function coverDialog() {
    const dialog = document.getElementById("coverDialog");
    if (!dialog) return;
    /* Нажатие куда угодно — и мимо, и по самой картинке — закрывает. Так
     * и в Safari, где closedby="any" не понимают. Второе нажатие двойного
     * (первое открыло окно) — не закрытие. */
    dialog.addEventListener("click", (e) => {
        e.preventDefault();
        if (performance.now() - coverZoomOpenedAt < 350) return;
        closeCoverZoom();
    });
    /* Esc и «назад» — через тот же плавный уход. */
    dialog.addEventListener("cancel", (e) => { e.preventDefault(); closeCoverZoom(); });
    dialog.addEventListener("close", () => {
        coverZoomTicket += 1;
        coverZoomFromPlayer = false;
        if (coverZoomFetch) coverZoomFetch.abort();
        coverZoomFetch = null;
        dropCoverZoomBlob(document.getElementById("coverDialogImg"));
    });
})();

function collapsePlayer(fromHistory) {
    const app = document.querySelector(".app");
    if (!app || !sheetOpen()) return;
    const bar = document.getElementById("player");
    const hadFocus = bar.contains(document.activeElement) || document.activeElement === document.body;
    stopFlying();
    const art = document.getElementById("playerArt");
    const drop = sheetDrop;
    const big = sheetArtBox(art);
    big.top += drop;
    sheetDrop = 0;
    if (!calmMotion()) dropSheet(drop);
    showInSheet(null);
    const facts = document.getElementById("nowFacts");
    if (facts) giveBack(facts);
    app.classList.remove("player-open");
    document.documentElement.classList.remove("sheet-lock");
    setModal(false);
    if (!calmMotion() && !bar.hidden) flyArt(big, artBox(art));
    /* Фокус — туда, откуда плеер открывали, а не в начало страницы. */
    if (hadFocus && !bar.hidden) document.getElementById("playerArt").focus({ preventScroll: true, focusVisible: false });
    if (!fromHistory && history.state && history.state.playerOpen) {
        /* Переход сразу после сворачивания (к артисту, в подборку) должен
         * дождаться этого возврата — views.js смотрит на флаг. */
        window.sheetBackPending = true;
        history.back();
    }
}

window.addEventListener("popstate", () => {
    if (sheetOpen() && !(history.state && history.state.playerOpen)) {
        window.sheetClosedByBack = true;  // views.js: место в списке не трогать
        collapsePlayer(true);
    }
});

/* Узел переезжает в большой плеер и возвращается на своё место ровно туда,
 * откуда взят: соседний узел запоминается, чтобы порядок в странице не плыл. */
function borrow(node, into) {
    if (!homes.has(node)) homes.set(node, { parent: node.parentNode, next: node.nextSibling });
    into.appendChild(node);
    /* Очередь лежит прямо в .app, и раскрытие плеера отключило её (inert)
     * вместе со всей страницей. Внутри плеера она снова нужна. */
    node.inert = false;
}

function giveBack(node) {
    const home = homes.get(node);
    if (!home) return;
    home.parent.insertBefore(node, home.next && home.next.parentNode === home.parent ? home.next : null);
    homes.delete(node);
    /* Вернулся прямым ребёнком .app, а плеер ещё раскрыт — снова под inert. */
    if (sheetOpen() && home.parent === document.querySelector(".app")) node.inert = true;
}

function showInSheet(kind) {
    const panel = document.getElementById("playerPanel");
    const lyricsView = document.getElementById("viewLyrics");
    const queue = document.getElementById("playQueue");
    const bar = document.getElementById("player");
    const lyricsButton = document.getElementById("playerLyricsButton");
    const queueButton = document.getElementById("playerQueueButton");

    if (sheetPanel === "lyrics" && kind !== "lyrics") {
        giveBack(lyricsView);
        lyricsView.hidden = activeView !== "viewLyrics";
    }
    if (sheetPanel === "queue" && kind !== "queue") {
        giveBack(queue);
        if (!queue.hidden) toggleQueuePanel();
    }

    if (kind === "lyrics" && sheetPanel !== "lyrics") {
        borrow(lyricsView, panel);
        lyricsView.hidden = false;
        const track = player.queue[player.index];
        if (track) loadLyrics(track);
    }
    if (kind === "queue" && sheetPanel !== "queue") {
        borrow(queue, panel);
        if (queue.hidden) toggleQueuePanel();
    }

    sheetPanel = kind;
    bar.classList.toggle("is-lyrics", kind === "lyrics");
    bar.classList.toggle("is-queue", kind === "queue");
    if (lyricsButton) {
        const on = kind === "lyrics" || (!sheetOpen() && activeView === "viewLyrics");
        lyricsButton.classList.toggle("is-on", on);
        lyricsButton.setAttribute("aria-pressed", String(on));
    }
    if (queueButton && kind !== "queue" && sheetOpen()) {
        queueButton.classList.remove("is-on");
        queueButton.setAttribute("aria-pressed", "false");
    }
}

/* Кнопки текста и очереди в плеере: на компьютере — прежнее поведение
 * (текст в середине, очередь в правой колонке), на телефоне — внутри
 * большого плеера. */
function playerLyrics() {
    const wasOpen = sheetOpen();
    if (!wasOpen) expandPlayer();
    if (!wasOpen && sheetPanel === "lyrics") return;
    /* На компьютере правая половина пустой не остаётся: «выключить текст»
     * там значит закрыть большой плеер. */
    if (sheetPanel === "lyrics") { if (WIDE.matches) collapsePlayer(); else showInSheet(null); return; }
    showInSheet("lyrics");
}

function playerQueue() {
    const wasOpen = sheetOpen();
    if (!wasOpen) expandPlayer();
    if (sheetPanel === "queue") { if (WIDE.matches) showInSheet("lyrics"); else showInSheet(null); return; }
    showInSheet("queue");
}

/* Сменилась раскладка, пока плеер раскрыт: на компьютере справа должен
 * быть текст или очередь, на телефоне пустая панель не мешает. */
WIDE.addEventListener("change", () => {
    if (sheetOpen() && WIDE.matches && !sheetPanel) showInSheet("lyrics");
});

/* Очередь опустела — сворачивать нечего показывать. */
new MutationObserver(() => {
    if (document.getElementById("player").hidden) collapsePlayer();
}).observe(document.getElementById("player"), { attributes: true, attributeFilter: ["hidden"] });

/* Жест: тянуть вниз за верх плеера (ручка, обложка, название). Лист идёт за
 * пальцем один к одному; отпустили ниже 140 точек или с размаху — свернулся,
 * иначе вернулся на место. */
(function swipeToCollapse() {
    const bar = document.getElementById("player");
    let startY = 0, lastY = 0, lastT = 0, velocity = 0, dragging = false, swallowClick = false;
    let lastWall = 0;
    bar.addEventListener("pointerdown", (e) => {
        if (!sheetOpen() || e.button !== 0) return;
        if (!e.target.closest(".player-grab, .player-art, .player-track")) return;
        dragging = true;
        startY = lastY = e.clientY;
        lastT = e.timeStamp;
        velocity = 0;
    });
    bar.addEventListener("pointermove", (e) => {
        if (!dragging) return;
        const dy = Math.max(0, e.clientY - startY);
        if (dy > 6 && !bar.classList.contains("is-dragging")) {
            bar.classList.add("is-dragging");
            bar.setPointerCapture(e.pointerId);
        }
        velocity = (e.clientY - lastY) / Math.max(1, e.timeStamp - lastT);
        lastY = e.clientY;
        lastT = e.timeStamp;
        lastWall = performance.now();
        if (bar.classList.contains("is-dragging")) bar.style.transform = `translateY(${dy}px)`;
    });
    const release = () => {
        if (!dragging) return;
        dragging = false;
        const dragged = bar.classList.contains("is-dragging");
        bar.classList.remove("is-dragging");
        bar.style.transform = "";
        if (!dragged) return;
        /* Отпускание после перетаскивания браузер считает ещё и нажатием —
         * его гасим, но только это одно: click приходит в той же череде
         * событий, а таймер снимает запрет сразу после. */
        swallowClick = true;
        setTimeout(() => { swallowClick = false; }, 0);
        /* Размах — только если палец ещё двигался: задержали перед
         * отпусканием — значит не бросок. */
        const fling = performance.now() - lastWall < 80 && velocity > 0.6;
        if (lastY - startY > 140 || fling) {
            sheetDrop = Math.max(0, lastY - startY);
            collapsePlayer();
        }
    };
    bar.addEventListener("pointerup", release);
    bar.addEventListener("pointercancel", release);
    /* Тянули — не нажатие: иначе отпускание на обложке открывало бы текст. */
    bar.addEventListener("click", (e) => {
        if (!swallowClick) return;
        swallowClick = false;
        e.stopPropagation();
        e.preventDefault();
    }, true);
})();

/* Мини-плеер на телефоне: провёл по нему влево — следующий трек, вправо —
 * предыдущий, как в Spotify. Название едет за пальцем; отпустил дальше
 * SKIP_SWIPE_PX — уезжает, а следующее въезжает с другой стороны. Жест
 * вертикальный или короткий — это не он: нажатие раскрывает плеер, как и
 * раньше. */
const SKIP_SWIPE_PX = 70;

(function swipeToSkip() {
    const bar = document.getElementById("player");
    const info = bar && bar.querySelector(".player-track");
    if (!bar || !info) return;
    let startX = 0, startY = 0, dx = 0, active = false, horizontal = null, swallowClick = false;
    const calm = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const reset = () => { info.style.transform = ""; info.style.opacity = ""; info.style.clipPath = ""; };
    /* Название едет, а видно его только на своём месте: иначе оно
     * наезжало на ♥ и ▶ (тест на айфоне 24.10). Сдвинуто на x — окно
     * сдвигаем обратно; сверху и снизу запас под выносные буквы. */
    const lane = (x) => `inset(-20px ${x}px -20px ${-x}px)`;
    /* Листать некуда — так и сказать, а не делать вид, что переключил.
     * «Назад» после трёх секунд — с начала трека, это есть всегда. */
    const canSkip = (way) => (way < 0
        ? peekNext() >= 0
        : (!player.switching && player.audio.currentTime > 3) || peekPrev() >= 0);
    const sayNothing = (text) => showToast(text, { owner: "nothing", stay: 2500 });
    bar.addEventListener("pointerdown", (e) => {
        if (sheetOpen() || WIDE.matches || e.button !== 0) return;
        /* Вся полоса, кроме кнопок: название, пока въезжает после прошлого
         * свайпа, стоит не на месте, и быстрый второй свайп мимо него
         * терялся бы. */
        /* Имя исполнителя — тоже кнопка, но с него свайп начинается так же:
         * это треть полосы. Нажатие без сдвига по-прежнему открывает артиста. */
        if (e.target.closest("button:not(.player-art):not(.artist-link), input, a")) return;
        active = true;
        horizontal = null;
        startX = e.clientX;
        startY = e.clientY;
        dx = 0;
    });
    bar.addEventListener("pointermove", (e) => {
        if (!active) return;
        const mx = e.clientX - startX, my = e.clientY - startY;
        if (horizontal === null) {
            if (Math.abs(mx) < 8 && Math.abs(my) < 8) return;
            horizontal = Math.abs(mx) > Math.abs(my);
            if (!horizontal) { active = false; return; }
            bar.setPointerCapture(e.pointerId);
            bar.classList.add("is-swiping");
        }
        dx = mx;
        info.style.transform = `translateX(${dx}px)`;
        info.style.clipPath = lane(dx);
        info.style.opacity = String(1 - Math.min(Math.abs(dx) / 240, 0.6));
    });
    const release = () => {
        if (!active) return;
        active = false;
        if (!horizontal) return;
        bar.classList.remove("is-swiping");
        swallowClick = true;
        setTimeout(() => { swallowClick = false; }, 0);
        const way = Math.abs(dx) > SKIP_SWIPE_PX ? Math.sign(dx) : 0;
        if (!way) { reset(); return; }
        if (!canSkip(way)) {
            sayNothing(way < 0 ? "Дальше ничего нет" : "Раньше ничего нет");
            const from = { transform: `translateX(${dx}px)`, opacity: info.style.opacity || 1, clipPath: lane(dx) };
            reset();
            if (!calm() && info.animate) {
                info.animate([from, { transform: "translateX(0px)", opacity: 1, clipPath: lane(0) }],
                    { duration: 220, easing: "ease-out" });
            }
            return;
        }
        const skip = () => { if (way < 0) nextTrack("swipe"); else prevTrack(); };
        /* «Назад» дальше трёх секунд — тот же трек с начала: улетать и
         * влетать обратно названию незачем. */
        const restart = way > 0 && !player.switching && player.audio.currentTime > 3;
        if (calm() || !info.animate || restart) { reset(); skip(); return; }
        const width = info.offsetWidth || 300;
        info.animate(
            [{ transform: `translateX(${dx}px)`, opacity: info.style.opacity || 1, clipPath: lane(dx) },
                { transform: `translateX(${way * width}px)`, opacity: 0, clipPath: lane(way * width) }],
            { duration: 150, easing: "ease-in" },
        ).finished.then(() => {
            reset();
            skip();
            info.animate(
                [{ transform: `translateX(${-way * width * 0.5}px)`, opacity: 0, clipPath: lane(-way * width * 0.5) },
                    { transform: "translateX(0px)", opacity: 1, clipPath: lane(0) }],
                { duration: 220, easing: "ease-out" },
            );
        }).catch(() => { reset(); skip(); });
    };
    bar.addEventListener("pointerup", release);
    bar.addEventListener("pointercancel", () => { if (active && horizontal) { active = false; reset(); bar.classList.remove("is-swiping"); } active = false; });
    // Провёл — не нажатие: иначе отпускание раскрывало бы большой плеер.
    bar.addEventListener("click", (e) => {
        if (!swallowClick) return;
        swallowClick = false;
        e.stopPropagation();
        e.preventDefault();
    }, true);
})();

/* Esc сворачивает плеер, только если закрывать больше нечего. Слушаем на
 * перехвате и раньше меню (их обработчики добавляются позже): иначе меню
 * успевало закрыться само, и тот же Esc сворачивал ещё и плеер. */
document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || !sheetOpen()) return;
    if (openMenu) return;
    /* Открыт <dialog> (горячие клавиши) — Esc закрывает его, а не плеер. */
    if (document.querySelector("dialog[open]")) return;
    const fade = document.getElementById("playerFadeMenu");
    if (fade && !fade.hidden) {
        /* Меню перехода — не из общих меню, Esc его само не закрывало. */
        e.preventDefault();
        closeFadeMenu();
        document.getElementById("playerFade").focus({ preventScroll: true });
        return;
    }
    const el = document.activeElement;
    if (el && (el.tagName === "TEXTAREA" || (el.tagName === "INPUT" && el.type !== "range"))) return;
    collapsePlayer();
}, true);

/* ---------------- «⋯» плеера ---------------- */

function placePlayerMenu(menu, button) {
    /* Мерить с чистого листа: место первого шага сжало бы второй. */
    Object.assign(menu.style, { left: "0px", top: "", bottom: "", maxHeight: "", overflowY: "" });
    const box = button.getBoundingClientRect();
    const width = menu.offsetWidth;
    menu.style.left = Math.round(Math.max(8, Math.min(box.right - width, window.innerWidth - width - 8))) + "px";
    /* Внизу экрана меню встаёт над кнопкой, вверху — под ней, и берёт всё место
     * до края: предел 520 точек из .more-menu прятал нижние пункты. */
    const above = box.top > window.innerHeight / 2;
    const room = above ? box.top - 6 - menuCeiling() : window.innerHeight - 8 - box.bottom - 6;
    menu.style.maxHeight = Math.max(room, 120) + "px";
    if (above) {
        menu.style.top = "auto";
        menu.style.bottom = Math.round(window.innerHeight - box.top + 6) + "px";
    } else {
        menu.style.top = Math.round(box.bottom + 6) + "px";
    }
    keepMenuInView(menu);
}

/* Второй шаг меню плеера: чем слушаю. Меню то же, меняются пункты — и место:
 * длинное упиралось на телефоне в верх экрана, короткое должно быть у кнопки. */
function headphoneMenu(menu, button) {
    const items = Object.entries(EQ_LABELS).map(([key, label]) => {
        const b = document.createElement("button");
        b.className = "row-menu-item";
        b.setAttribute("role", "menuitemradio");
        b.setAttribute("aria-checked", String(key === eq.choice));
        b.textContent = label;
        b.onclick = () => {
            closeTrackMenu();
            setHeadphoneEq(key);
            renderHeadphoneEq();
            setPlayerNote(key === "off" ? "Поправка под наушники выключена" : `Звук поправлен под ${label}`);
        };
        return b;
    });
    const title = document.createElement("div");
    title.className = "row-menu-label row-menu-title";
    title.textContent = "Под какие наушники поправить звук";
    menu.replaceChildren(title, ...items);
    menu.setAttribute("aria-label", title.textContent);
    placePlayerMenu(menu, button);
    (items.find((b) => b.getAttribute("aria-checked") === "true") || items[0]).focus({ preventScroll: true });
}

function openPlayerMore(button) {
    const wasMine = openMenu && openMenu.button === button;
    closeTrackMenu();
    if (wasMine) return;
    const track = player.queue[player.index];

    const menu = document.createElement("div");
    menu.className = "row-menu more-menu player-more-menu";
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
    /* Тот же набор, что у строки трека (аудит 19.11.2026, п. 5): раньше здесь
     * были только «откуда играет» и цвет обложки, а «В подборку», «Радио»,
     * «К артисту» из плеера были недоступны. Цвет обложки — настройка, она в
     * «Службе». */
    /* «Звучит плохо» — в журнал (mix.js, markBadSound): по нему разбираются
     * переходы и звук, которых замер не ловит. */
    const markItem = () => { if (typeof markBadSound === "function") item(soundMarkLabel(), () => markBadSound("menu")); };
    /* Поправка под наушники — здесь, а не в глубине «Настроек» (ревью 20.12,
     * п. 23): наушники меняют посреди песни. Выбор открывается на месте меню. */
    const headphonesItem = () => {
        if (typeof eqAvailable !== "function" || !eqAvailable()) return;
        const pick = item(`Наушники: ${EQ_LABELS[eq.choice]}…`, () => {});
        pick.setAttribute("aria-haspopup", "menu");
        pick.onclick = () => headphoneMenu(menu, button);
    };
    if (track && isOutside(track)) {
        item(keepLabel(track), () => keepOutside(track)).disabled = track.kept === "saving" || track.kept === "queued";
        item("Не предлагать", () => banCurrent()).disabled = track.banned === true || track.kept === "queued";
        headphonesItem();
        markItem();
    } else if (track) {
        if (favouritePaths) item(isFavourite(track) ? "Убрать из любимого" : "В любимое", () => toggleFavourite(track));
        item("В подборку…", () => askAddToPlaylistFloating(track));
        item("Радио", () => startRadio({ path: track.path }, track));
        for (const name of splitArtists(trackNames(track).artist).slice(0, 3)) {
            item(`К артисту «${name}»`, () => goToArtist(name));
        }
        if (track.album) item("К альбому", () => goToAlbumOf(track));
        item("Показать, откуда играет", () => { collapsePlayer(); revealTrack(track); });
        if (offline.supported) {
            item(isDownloaded(track.path) ? "Убрать с телефона" : "Скачать на телефон", () => toggleTrackDownload(track));
        }
        /* Неверную версию замечают, пока она играет (рецензия этапа 6). */
        item("Заменить по ссылке…", () => {
            const host = floatingHost("Заменить по ссылке");
            askForReplacement(button, -1, { entry: track, host });
        });
        if (canUndoReplacement(track)) item("Откатить замену", () => askUndoReplacement(track));
        item("Запикано — найти чистую", () => askCleanVersion(track));
        item("Изменить теги…", () => {
            const slot = floatingSlot("Теги трека");
            askEdit(slot, track, []);
        });
        headphonesItem();
        markItem();
        const line = document.createElement("div");
        line.className = "row-menu-line";
        menu.appendChild(line);
        item("Удалить…", () => askRemove(floatingSlot("Удалить трек"), track)).classList.add("is-danger");
    }
    if (!menu.childElementCount) return;
    document.body.appendChild(menu);

    placePlayerMenu(menu, button);
    button.setAttribute("aria-expanded", "true");
    openMenu = { menu, button };
    document.addEventListener("keydown", menuKeydown, true);
    document.addEventListener("pointerdown", menuPointerDown, true);
    menu.querySelector(".row-menu-item").focus();
}

/* «В подборку…» из плеера: у плеера нет строки, на месте которой встаёт
 * выбор подборки (askAddToPlaylist меняет строку на окошко). Строкой служит
 * пустое место в окошке поверх плеера; окошко вернуло его — убираем окошко. */
function askAddToPlaylistFloating(track) {
    askAddToPlaylist(floatingSlot("В какую подборку?"), track);
}

/* Окошко поверх плеера. Закрывается само, когда опустело (удаление, меню
 * закрыли), когда в него вернулась пустая строка-место («Отмена») или встала
 * строка трека (теги сохранены). Esc и нажатие мимо — как «Отмена». Второе
 * окошко прежнее убирает: раньше они ложились одно на другое. */
function floatingHost(label) {
    document.querySelectorAll(".floating-ask").forEach(old => old.remove());
    const host = document.createElement("div");
    host.className = "floating-ask";
    host.setAttribute("role", "dialog");
    host.setAttribute("aria-label", label);
    document.body.appendChild(host);
    const back = document.getElementById("playerMore");
    const close = () => {
        watch.disconnect();
        document.removeEventListener("pointerdown", outside, true);
        /* До удаления: после него фокус уже на body. Ушёл из окошка —
         * человек сам переставил фокус, не перехватывать. */
        const had = host.contains(document.activeElement) || document.activeElement === document.body;
        host.remove();
        if (had && back && back.isConnected) back.focus({ preventScroll: true });
    };
    const watch = new MutationObserver(() => {
        const first = host.firstElementChild;
        if (!first || first.matches(".floating-slot, .track")) close();
    });
    watch.observe(host, { childList: true });
    host.addEventListener("keydown", (event) => {
        if (event.key !== "Escape") return;
        event.stopPropagation();
        event.preventDefault();
        if (typeof closeTrackMenu === "function") closeTrackMenu();
        close();
    });
    const outside = (event) => {
        if (!host.isConnected) { document.removeEventListener("pointerdown", outside, true); return; }
        if (host.contains(event.target) || event.target.closest(".row-menu")) return;
        close();
    };
    /* Не тем же нажатием, что открыло окошко. */
    setTimeout(() => document.addEventListener("pointerdown", outside, true), 0);
    /* Фокус — внутрь, когда содержимое встанет. */
    setTimeout(() => {
        const target = host.querySelector("input, button, select, textarea");
        if (target) target.focus();
    }, 0);
    return host;
}

function floatingSlot(label) {
    const host = floatingHost(label);
    const slot = document.createElement("div");
    slot.className = "floating-slot";
    host.appendChild(slot);
    return slot;
}

/* ---------------- Левая панель на компьютере ---------------- */

/* Кнопка «сузить / развернуть». Ширину и её запоминание ведёт app.js
 * (applyRailWidth, saveRailWidth) — здесь только переключение между краями. */
function toggleRailSlim() {
    const app = document.querySelector(".app");
    if (!app) return;
    const now = parseInt(getComputedStyle(app).getPropertyValue("--rail-w"), 10) || RAIL_DEFAULT;
    /* Разворачиваем до той ширины, что была до сужения, — её могли
     * подобрать мышью. */
    let wide = RAIL_DEFAULT;
    try { wide = parseInt(localStorage.getItem("railWideWidth"), 10) || RAIL_DEFAULT; } catch (e) { /* по умолчанию */ }
    if (now >= RAIL_SLIM_AT) {
        try { localStorage.setItem("railWideWidth", String(now)); } catch (e) { /* приватное окно */ }
        saveRailWidth(applyRailWidth(RAIL_MIN));
    } else {
        saveRailWidth(applyRailWidth(wide));
    }
    syncRailToggle();
}

function syncRailToggle() {
    const app = document.querySelector(".app");
    const button = document.getElementById("railToggle");
    if (!app || !button) return;
    const slim = app.classList.contains("rail-slim");
    const label = slim ? "Развернуть панель" : "Сузить панель";
    button.setAttribute("aria-label", label);
    button.title = label;
}

/* Ширину меняют и мышью за край — подпись кнопки должна это знать. */
new MutationObserver(syncRailToggle).observe(document.querySelector(".app"), { attributes: true, attributeFilter: ["class"] });
syncRailToggle();

/* Пауза видна и по обложке большого плеера: она отступает. */
(function followPause() {
    const bar = document.getElementById("player");
    const sync = () => bar.classList.toggle("is-paused", audioPaused());
    onAudio("play", sync);
    onAudio("pause", sync);
    sync();
})();

applyTint();
