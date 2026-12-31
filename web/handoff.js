/* «Продолжить на другом устройстве» (сервер — adder/handoff.py).
 *
 * Каждое устройство раз в HANDOFF_EVERY_MS, пока играет, и на паузе/уходе со
 * страницы сообщает службе трек и место. Открыл другое устройство — снизу
 * плашка «Играло на ноутбуке: трек, 1:23 · Продолжить». Нажатие ставит ту же
 * очередь с того же места, а первое устройство на следующем своём отчёте
 * получает «yield» и встаёт на паузу — как в Spotify.
 *
 * «Чьё сейчас» решает последнее нажатие «играть»: claim — play после паузы
 * дольше HANDOFF_CLAIM_GAP_MS (или первое за сеанс, или первое после ответа
 * «слушают в другом месте»). Переход к следующему
 * треку сам по себе не claim: иначе ноутбук, которому сказали остановиться,
 * успевал бы перейти к следующему треку и забрать музыку обратно.
 *
 * Очередь целиком (бывает вся фонотека) уходит, только когда сменился её
 * состав или порядок (queueSignature), а не метка queueStamp: метка новая на
 * каждом треке (saveQueue пишет и место), и очередь уходила бы каждые три
 * минуты (итоговая рецензия 24.11). Место без очереди отчёт шлёт с меткой
 * той очереди, что уже лежит на сервере.
 */

const HANDOFF_EVERY_MS = 10000;
const HANDOFF_CLAIM_GAP_MS = 1500;
/* Старше — уже не «продолжить», а история. */
const HANDOFF_FRESH_S = 12 * 3600;
const HANDOFF_DEVICE_KEY = "handoffDevice";
const HANDOFF_DISMISS_KEY = "handoffDismissed";

const handoff = {
    sentStamp: -1,     // метка очереди, отправленной целиком
    sentSig: "",       // её состав и порядок (queueSignature)
    refusedSig: "",    // такую сервер не взял (больше 2 МБ) — не слать снова
    lastSent: 0,
    lastPlayingAt: 0,  // когда последний раз видели «играет»
    pressedAt: 0,      // когда последний раз включили (не сам пошёл следующий трек)
    claimed: false,    // этот сеанс уже нажимал «играть»
    claimDue: false,   // «слушают здесь» ещё не дошло до службы
    again: false,      // пока шёл отчёт, понадобился ещё один
    offer: null,       // {now, saved}: что предлагает плашка
    busy: false,
    advancing: false,  // трек доиграл сам — следующий play не «нажали»
    device: "",
};

function handoffDevice() {
    if (handoff.device) return handoff.device;
    let id = "";
    try { id = localStorage.getItem(HANDOFF_DEVICE_KEY) || ""; } catch (e) { /* закрыто */ }
    if (id.length < 8) {
        id = (crypto.randomUUID ? crypto.randomUUID() : String(Math.random()).slice(2) + Date.now());
        try { localStorage.setItem(HANDOFF_DEVICE_KEY, id); } catch (e) { /* без памяти — свой на сеанс */ }
    }
    /* В памяти страницы: при закрытом хранилище (приватный режим Safari)
     * каждый отчёт иначе шёл бы от «нового устройства» и ставил бы паузу сам себе. */
    handoff.device = id;
    return id;
}

/* Где играет — в предложном падеже, для «Играло на …». */
function handoffLabel() {
    const ua = navigator.userAgent || "";
    if (/iPhone|iPod/.test(ua)) return "айфоне";
    if (/iPad/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1)) return "айпаде";
    if (/Android/.test(ua)) return "телефоне";
    return "ноутбуке";
}

/* Состав и порядок очереди одной строкой-хешем (FNV-1a): на тысячу треков —
 * доли миллисекунды, раз в 10 с. */
function queueSignature() {
    let h = 0x811c9dc5;
    const feed = (text) => {
        for (let i = 0; i < text.length; i++) { h ^= text.charCodeAt(i); h = Math.imul(h, 0x01000193); }
        h ^= 10; h = Math.imul(h, 0x01000193);
    };
    for (const t of player.queue) feed(t && t.path ? t.path : "");
    feed(String(player.shuffle) + ":" + (Array.isArray(player.order) ? player.order.join(",") : ""));
    return player.queue.length + ":" + (h >>> 0).toString(36);
}

function handoffPosition() {
    const a = player.audio;
    if (a.getAttribute("src") && !player.switching && Number.isFinite(a.currentTime)) return a.currentTime;
    return player.resumeAt || 0;
}

async function handoffReport() {
    if (!token()) return;
    /* Отчёт уже в пути — следующий сразу после него, а не никогда: потерянное
     * «слушают здесь» вернуло бы этому устройству паузу от службы. */
    if (handoff.busy) { handoff.again = true; return; }
    const track = player.queue[player.index];
    if (!track || !track.path) return;
    /* Свежая очередь в localStorage — она же уйдёт на сервер. */
    if (typeof saveQueue === "function") saveQueue();
    let queue;
    const sig = queueSignature();
    /* С заявкой «слушают здесь» — очередь всегда: на сервере могла остаться
     * очередь другого устройства, и без неё место не сохранить. */
    if ((sig !== handoff.sentSig || handoff.claimDue) && sig !== handoff.refusedSig) {
        try { queue = JSON.parse(localStorage.getItem(QUEUE_KEY) || "null") || undefined; } catch (e) { queue = undefined; }
        if (queue && queue.stamp !== queueStamp) queue = undefined;
    }
    const body = {
        device: handoffDevice(),
        label: handoffLabel(),
        track: {
            path: track.path,
            artist: String(track.artist || ""),
            title: String(track.title || ""),
            duration: Number.isFinite(player.audio.duration) && player.audio.duration > 0
                ? Math.min(86400, player.audio.duration) : null,
        },
        index: player.index,
        at: Math.max(0, Math.min(86400, handoffPosition())),
        playing: !audioPaused(),
        claim: handoff.claimDue,
        /* Без очереди — метка уже отправленной: состав тот же. */
        stamp: queue ? queueStamp : (handoff.sentStamp >= 0 ? handoff.sentStamp : queueStamp),
    };
    if (queue) body.queue = queue;
    const json = JSON.stringify(body);
    handoff.busy = true;
    const sentAt = handoff.lastSent = Date.now();
    try {
        const r = await fetch("/api/now", {
            method: "PUT",
            headers: { ...headers(), "Content-Type": "application/json" },
            body: json,
            /* Уходя со страницы — дослать. keepalive не берёт больше 64 КиБ,
             * а кириллица — два байта на букву: считать байты, не буквы. */
            keepalive: new TextEncoder().encode(json).length < 60000,
            /* Зависший запрос не должен держать отчёты навсегда (busy). */
            signal: AbortSignal.timeout ? AbortSignal.timeout(15000) : undefined,
        });
        if (!r.ok) {
            /* Очередь не взяли (больше 2 МБ или 20 000 треков) — не слать её
             * снова каждые 10 с по сотовой сети; продолжить её не выйдет. */
            if (queue && (r.status === 413 || r.status === 422)) {
                handoff.refusedSig = sig;
                handoff.claimDue = false;
            }
            return;
        }
        const answer = await r.json();
        if (queue) { handoff.sentStamp = body.stamp; handoff.sentSig = sig; }
        if (answer.need_queue) {
            if (sig !== handoff.refusedSig) { handoff.sentStamp = -1; handoff.sentSig = ""; }
            else handoff.claimDue = false;
        } else if (answer.yield || answer.to) {
            /* Слушают в другом месте. «Играть» нажали уже после этого отчёта —
             * заявить тут же; нет — заявкой будет следующее «играть», сколько бы
             * ни длилась пауза (HANDOFF_CLAIM_GAP_MS — когда об этом не знали). */
            handoff.claimDue = !audioPaused() && handoff.pressedAt >= sentAt;
            if (!handoff.claimDue) handoff.claimed = false;
            /* Включилась сама (watchSelfStart) — заявит чуть позже, как «play» ниже. */
            else if (ownStarts.has(player.audio)) handoff.again = true;
        } else if (body.claim) handoff.claimDue = false;
        if (answer.yield && !handoff.claimDue && typeof mixForgetCut === "function") mixForgetCut();
        if (answer.yield && !audioPaused() && !handoff.claimDue) {
            player.pauseReason = "продолжили на другом устройстве";
            /* Звучит хвост перехода, а уходящий уже доиграл — как кнопка «пауза». */
            if (player.audio.paused && typeof mixPauseOnNext === "function") mixPauseOnNext();
            else {
                if (player.switching) player.heldFor = player.generation;
                player.audio.pause();
            }
            setPlayerNote("Продолжили на " + (answer.to || "другом устройстве"));
        }
    } catch (e) { /* без сети — следующий отчёт (claimDue остаётся) */ } finally {
        handoff.busy = false;
        if (handoff.again) { handoff.again = false; handoffReport(); }
    }
}

onAudio("ended", () => {
    handoff.advancing = true;
    /* Следующий так и не заиграл (очередь кончилась, айфон не дал play) —
     * следующее «играть» нажмут руками, это уже заявка. */
    setTimeout(() => { if (audioPaused()) handoff.advancing = false; }, 8000);
});
onAudio("play", () => {
    const gap = Date.now() - handoff.lastPlayingAt;
    /* Трек доиграл и пошёл следующий — это не «нажали играть», даже если
     * следующий грузился дольше HANDOFF_CLAIM_GAP_MS. */
    const advanced = handoff.advancing;
    handoff.advancing = false;
    handoff.lastPlayingAt = Date.now();
    hideHandoffOffer();
    /* Сам пошёл следующий трек или плеер сам повторил загрузку — не «нажали». */
    if (advanced || Date.now() - healedAt < 1000) return;
    handoff.pressedAt = Date.now();
    const claim = !handoff.claimed || gap > HANDOFF_CLAIM_GAP_MS;
    handoff.claimed = true;
    if (!claim) return;
    handoff.claimDue = true;
    /* Включили не мы (watchSelfStart в player.js): может быть, это открывают
     * приложение, и через миг музыку остановят, — заявить чуть позже. */
    if (ownStarts.has(player.audio)) handoffReport();
    else handoff.lastSent = Date.now() - HANDOFF_EVERY_MS + 2 * SELF_START_EARLY_MS;
});
onAudio("timeupdate", () => {
    if (audioPaused()) return;
    handoff.lastPlayingAt = Date.now();
    /* На айфоне в фоне таймеры засыпают, а timeupdate идёт, пока играет звук:
     * отчёт и от него, иначе ноутбук решил бы, что телефон замолчал. */
    if (Date.now() - handoff.lastSent >= HANDOFF_EVERY_MS) handoffReport();
});
onAudio("pause", () => { handoffReport(); });
setInterval(() => {
    if (!audioPaused() && Date.now() - handoff.lastSent >= HANDOFF_EVERY_MS - 500) handoffReport();
}, HANDOFF_EVERY_MS);
document.addEventListener("visibilitychange", () => {
    if (document.hidden) handoffReport();
    else checkHandoffOffer();
});

/* ---------------- Плашка «Продолжить» ---------------- */

function handoffDismissKey(now) {
    return `${now.device}|${now.stamp}|${now.track && now.track.path}`;
}

async function checkHandoffOffer() {
    if (!token() || !audioPaused()) return;
    let now = null;
    try {
        const r = await fetch("/api/now", { headers: headers() });
        if (!r.ok) return;
        now = (await r.json()).now;
    } catch (e) { return; }
    if (!now || !now.track || now.device === handoffDevice()) { hideHandoffOffer(); return; }
    /* Возраст и место считает сервер — по своим часам (adder/handoff.py). */
    if (!(now.age >= 0 && now.age < HANDOFF_FRESH_S)) return;
    try { if (sessionStorage.getItem(HANDOFF_DISMISS_KEY) === handoffDismissKey(now)) return; } catch (e) { /* нет */ }
    const at = now.at || 0;
    /* Здесь уже то же самое и там же — продолжать нечего. */
    const mine = player.queue[player.index];
    if (mine && mine.path === now.track.path && Math.abs(handoffPosition() - at) < 15) return;
    /* Очередь — заранее: на айфоне play() разрешён только сразу после нажатия,
     * запрос по сети между нажатием и play() его бы съел. */
    let saved = null;
    try {
        const r = await fetch("/api/now/queue?stamp=" + encodeURIComponent(now.stamp), { headers: headers() });
        if (r.ok) saved = await r.json();
    } catch (e) { return; }
    if (!saved || !Array.isArray(saved.queue) || !saved.queue.length) return;
    if (!audioPaused()) return;  // пока спрашивали, включили своё
    handoff.offer = { now, saved, at };
    showHandoffOffer(now, at);
}

function showHandoffOffer(now, at) {
    const bar = document.getElementById("handoffBar");
    if (!bar) return;
    const names = trackNames(now.track);
    const where = now.label || "другом устройстве";
    document.getElementById("handoffWhere").textContent =
        (now.playing ? "Играет на " : "Играло на ") + where + (at > 5 ? " · " + formatTime(at) : "");
    document.getElementById("handoffTrack").textContent =
        [names.title, names.artist].filter(Boolean).join(" — ");
    bar.hidden = false;
}

function hideHandoffOffer() {
    const bar = document.getElementById("handoffBar");
    if (bar) bar.hidden = true;
    handoff.offer = null;
}

function dismissHandoffOffer() {
    const offer = handoff.offer;
    if (offer) {
        try { sessionStorage.setItem(HANDOFF_DISMISS_KEY, handoffDismissKey(offer.now)); } catch (e) { /* нет */ }
    }
    hideHandoffOffer();
}

function takeHandoff() {
    const offer = handoff.offer;
    if (!offer) return;
    hideHandoffOffer();
    const { now, saved, at } = offer;
    /* Место — из последнего отчёта: очередь могла уйти вперёд без перемены метки. */
    let index = Number.isInteger(now.index) ? now.index : saved.index;
    if (!saved.queue[index] || saved.queue[index].path !== now.track.path) {
        index = saved.queue.findIndex(t => t && t.path === now.track.path);
    }
    if (index < 0) return;
    /* Сразу, без ожидания: play() ниже должен остаться в том же нажатии. */
    fetch("/api/now/take", {
        method: "POST",
        headers: { ...headers(), "Content-Type": "application/json" },
        body: JSON.stringify({ device: handoffDevice(), label: handoffLabel() }),
    }).catch(() => {});
    reportPlay(false);  // что играло здесь — до того, как очередь сменится
    const a = player.audio;
    a.pause();
    a.removeAttribute("src");
    a.load();
    if (!applySavedQueue({ ...saved, index, at })) return;
    if (typeof saveQueueSoon === "function") saveQueueSoon(true);
    togglePlay();
}

document.addEventListener("DOMContentLoaded", () => { setTimeout(checkHandoffOffer, 1500); });
