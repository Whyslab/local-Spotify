/* ---------------- Переход «как диджей» (только ноутбук) ----------------
 *
 * Треки по-прежнему играет <audio>. На стыке звук ненадолго берёт связка —
 * короткий кусок, сведённый службой (scripts/render_transition.py): чистый
 * конец трека A, сам переход, чистое начало трека B. Порядок:
 *
 *   1. Пока A играет, плеер просит у службы связку A → B и расшифровывает её.
 *   2. Когда A доходит до начала связки, плеер «слушает» A секунду и ищет
 *      услышанное в начале связки (взаимная корреляция). Так он знает, какой
 *      отсчёт связки звучит в какой кадр часов AudioContext, — до отсчёта.
 *   3. Связка запускается на этих часах точно в такт с A и за 30 мс сменяет
 *      его (A продолжает играть без звука — по нему идёт полоска времени).
 *   4. Ближе к концу связки элемент колоды с треком B пускается без звука,
 *      плеер слушает его и подводит под конец связки (перемоткой и скоростью),
 *      пока расхождение не станет меньше половины миллисекунды.
 *   5. Связка за 30 мс уступает элементу B, и он становится текущим треком.
 *
 * Почему по звуку, а не по currentTime: в окне (WebKitGTK) currentTime
 * элемента, подключённого к Web Audio, врёт на секунду (проверено 09.10);
 * звук же сверяется с образцом до отсчёта в обоих движках.
 *
 * Всё это — через Web Audio, поэтому только там, где странице подчиняется
 * громкость (volumeAdjustable: ноутбук и iPhone с iOS 26; на старых iOS Web
 * Audio обрывает фоновое воспроизведение, и граф даже не создаётся). Где перехода не вышло — обычное затухание 3 с.
 * Громкость в графе ведут узлы: окно не слушает volume и muted элемента,
 * подключённого к Web Audio (проверено 09.10), а Chromium, наоборот, при muted
 * отдаёт в граф тишину — и переход бы ничего не услышал. Поэтому у такого
 * элемента muted всегда снят, а «без звука» (player.muted) — тоже узлом.
 */

const MIX_LISTEN = 1.2;      // с: столько слушать A (две половины — для сверки)
const MIX_SWAP = 0.03;       // с: длина замены одного на другое (звук тот же)
const MIX_MATCH = 0.8;       // нижняя граница сходства услышанного с образцом
const MIX_REFUSAL_MS = 400;  // столько ждать отказа play() у B до замены
const MIX_DOCK_TOLERANCE = 0.0005;  // с: B «встал», если расходится меньше
const MIX_SEEK_ABOVE = 0.012;  // с: дальше — перемотать B, ближе — подогнать связку
const MIX_SLEW = 0.005;        // доля скорости связки при подгонке
/* Перемотка на айфоне ложится мимо на десятки миллисекунд (журнал 22.11: стык
 * не встал, 46 и 934 мс) — повторная перемотка снова мимо. Тогда B, пока он
 * без звука, догоняет или ждёт связку скоростью: её рывков не слышно. */
const MIX_NUDGE_MAX = 0.4;     // с: ближе — после первой перемотки подгонять скоростью B
const MIX_NUDGE_RATE = 0.04;   // доля скорости B при такой подгонке
/* Журнал 23–24.11.2026: 6 стыков из 133 не встали — после второй перемотки B
 * мимо на 0,3 с, а 0,3 с при 4 % — это 7,5 с подгонки, больше, чем оставалось.
 * Переход сдавался сразу. Теперь скорость — под оставшееся время (B без звука,
 * её не слышно), не быстрее MIX_NUDGE_RATE_MAX; не успеть и так — ещё одна
 * перемотка с поправкой на промах, но не больше MIX_SEEKS_MAX. */
const MIX_NUDGE_RATE_MAX = 0.15;
const MIX_SEEKS_MAX = 4;

/* Audio Session API (Safari 16.4+): страница играет музыку. С типом «auto»
 * iOS прерывает Web Audio, когда гаснет экран, — а элемент в графе звучит
 * только через него (12.12.2026). С «playback» контекст живёт в фоне.
 * Другие браузеры API не знают — строка для них ничего не делает. */
if (navigator.audioSession) {
    try { navigator.audioSession.type = "playback"; } catch (e) { /* только чтение */ }
}

const mix = {
    ctx: null,
    ready: null,       // Promise<boolean>: слух (mix-tap.js) загружен
    silent: null,      // общий узел-заглушка, через который слух тянет звук
    nodes: new WeakMap(),  // <audio> → {source, gain, tap, held}
    prep: null,        // связка для текущей пары: {from, to, status, plan, buffer, ref}
    run: null,         // идущий переход
    last: null,        // как прошёл последний (для журнала и тестов)
    cut: null,         // звук прервала система: {el, at, generation, when, held}
    history: [],       // последние переходы: пара, ключ связки, что предсказано и что прозвучало
    noted: "",         // какой тихий отказ уже записан у этого трека
};

class MixError extends Error {}

function mixEnabled() {
    return Boolean(player.djMode && player.volumeAdjustable
        && typeof AudioContext === "function" && typeof AudioWorkletNode === "function");
}

/* Контекст создаётся только из действий человека (кнопка, включение трека):
 * без этого браузер его не запустит. */
function mixContext() {
    if (!mixEnabled()) return null;
    if (!mix.ctx) {
        try {
            mix.ctx = new AudioContext({ latencyHint: "playback" });
        } catch (e) {
            return null;
        }
        mix.ready = mix.ctx.audioWorklet.addModule("/static/mix-tap.js").then(() => true, (e) => {
            if (typeof journal === "function") journal("mix:no-worklet", { message: String(e && e.message || e).slice(0, 200) });
            return false;
        });
        mix.silent = mix.ctx.createGain();
        mix.silent.gain.value = 0;
        mix.silent.connect(mix.ctx.destination);
        mix.ctx.addEventListener("statechange", mixStateChanged);
        mix.ready.then((ok) => { if (ok) meterStart(); });
    }
    if (mix.ctx.state === "suspended") mix.ctx.resume().catch(() => {});
    return mix.ctx;
}

/* Подключённый элемент звучит только через контекст: остановился контекст —
 * замолчала музыка, а элемент идёт дальше. Пробуем поднять. Не поднялся за
 * MIX_CUT_GRACE_MS (айфон в кармане: iOS прерывает звук, resume() в фоне не
 * проходит) — трек встаёт туда, где пропал звук: 12.12.2026 «Maestro» доиграл
 * до конца в тишину. Звук вернулся сам (кончился звонок, экран включили) —
 * играть дальше, если человек тем временем ничего не трогал. */
const MIX_CUT_GRACE_MS = 1500;
const MIX_CUT_RESUME_MS = 15 * 60 * 1000;  // дольше — не включать само

function mixStateChanged() {
    const state = mix.ctx.state;
    if (state === "running") { mixAfterCut(); return; }
    if (state === "closed" || !mix.nodes.has(player.audio) || audioPaused()) return;
    mix.ctx.resume().catch(() => {});
    const el = player.audio;
    /* Второй сигнал того же обрыва (interrupted → suspended) точку не
     * сдвигает: звук пропал при первом (рецензия 13.12.2026). */
    const prev = mix.cut;
    if (prev && prev.el === el && prev.generation === player.generation) return;
    playerEvent("mix-fail", "звук Web Audio остановлен: " + state);
    const cut = { el, at: el.currentTime, generation: player.generation, when: Date.now(),
        held: false, pausing: false };
    mix.cut = cut;
    setTimeout(() => {
        if (mix.cut !== cut || mix.ctx.state === "running") return;
        const same = player.audio === el && player.generation === cut.generation;
        /* Уходящий доиграл, звучал хвост перехода: встать на следующем там,
         * куда дошёл переход, — как «пауза» в эту минуту. Само не включаем:
         * точку обрыва внутри перехода не вернуть. */
        if (same && mixSounding()) {
            mix.cut = null;
            mixPauseOnNext();
            return;
        }
        /* Сменился трек или паузу уже поставил кто-то другой (другое
         * устройство, починка, сбой звука) — возвращать нечего. */
        if (!same || el.paused) { mix.cut = null; return; }
        if (mix.run) mixCancel(new MixError("звук прерван системой"), false);
        cut.pausing = true;
        player.pauseReason = "звук прерван системой";
        el.pause();
        if (Number.isFinite(cut.at)) el.currentTime = cut.at;
        cut.held = true;
        renderPlayer();
    }, MIX_CUT_GRACE_MS);
}

function mixAfterCut() {
    const cut = mix.cut;
    mix.cut = null;
    if (!cut || !cut.held) return;
    if (player.audio !== cut.el || player.generation !== cut.generation || !cut.el.paused) return;
    if (Date.now() - cut.when > MIX_CUT_RESUME_MS) return;
    cut.el.play().catch((e) => {
        if (typeof journal === "function") journal("mix:resume-refused", { name: e.name, message: e.message });
        renderPlayer();
    });
}

/* Человек сам взялся за плеер (или за страницу), музыку забрало другое
 * устройство — его решение главнее: прерванное само не включать. */
function mixForgetCut() {
    mix.cut = null;
}
for (const name of ["pointerdown", "keydown"]) document.addEventListener(name, mixForgetCut, true);

/* Подключить элемент к графу — до того, как он заиграет: на ходу подключение
 * дало бы щелчок. Обратно не отключить: подключённый звучит только так. */
function mixAttach(el) {
    if (mix.nodes.has(el)) return true;
    const ctx = mixContext();
    if (!ctx || ctx.state !== "running") return false;
    try {
        const source = ctx.createMediaElementSource(el);
        const gain = ctx.createGain();
        source.connect(gain).connect(ctx.destination);
        meterHook(gain);
        mix.nodes.set(el, { source, gain, tap: null, held: false });
        el.volume = 1;
        el.muted = false;
        return true;
    } catch (e) {
        if (typeof journal === "function") journal("mix:attach-failed", { name: e.name, message: String(e.message).slice(0, 200), el: el.dataset.journal || "" });
        return false;
    }
}

/* iOS даёт включать звук без нажатия только элементу, который трогали в самом
 * нажатии. Запасной элемент (трек B) впервые звучит посреди перехода — без
 * нажатия, и 14.12.2026 айфон отказал ему четыре раза подряд. load() внутри
 * нажатия снимает запрет и ничего не играет (элемент пуст). */
const mixOpened = new WeakSet();
function mixOpenSpare() {
    if (mix.run || !mixEnabled()) return;
    const spare = spareDeck();
    if (mixOpened.has(spare) || spare.getAttribute("src")) return;
    mixOpened.add(spare);
    spare.load();
}
document.addEventListener("click", mixOpenSpare, true);

/* Включили «как диджей» кнопкой: подключить то, что играет сейчас. */
function mixEnable() {
    mixOpenSpare();
    if (mixAttach(player.audio)) applyVolume();
}

function bridgeLevel() {
    return player.muted ? 0 : player.userVolume;
}

/* Громкость подключённого элемента — его узлом (см. начало файла). Пока идёт
 * замена, узлы ведёт переход (held). */
function mixVolume(el, level) {
    const n = mix.nodes.get(el);
    if (!n) return false;
    el.volume = 1;
    el.muted = false;
    const now = mix.ctx.currentTime;
    if (!n.held) n.gain.gain.setValueAtTime(player.muted ? 0 : level, now);
    const run = mix.run;
    if (run && run.bridgeGain && !run.bridgeHeld) run.bridgeGain.gain.setValueAtTime(bridgeLevel(), now);
    return true;
}

/* ---------------- Подготовка: какая пара и её связка ---------------- */

/* Пара для перехода {from, to} или почему её нет {why}. */
function mixPairOrWhy() {
    const current = player.queue[player.index];
    const at = peekNext();
    const next = at >= 0 ? player.queue[at] : null;
    if (!current) return { why: "нет трека" };
    if (!next || at === player.index) return { why: "нет следующего" };
    if (isOutside(current) || isOutside(next)) return { why: "трек со стороны" };
    if (player.repeat === "one") return { why: "повтор одного" };
    return { from: current.path, to: next.path };
}

/* Тихие отказы — в журнал, по разу на трек: раньше переход молча
 * становился обычным затуханием, и узнать об этом было неоткуда. */
function mixNoteOnce(what, detail, path) {
    const mark = what + ":" + player.generation;
    if (mix.noted === mark) return;
    mix.noted = mark;
    if (typeof journal === "function") journal(what, detail, path);
}

function mixWindow(plan) {
    // Слушать A можно, пока до конца чистого A в связке хватает времени на всё.
    return { from: plan.a_from + 0.3, to: plan.a_from + plan.lead - 2.4 };
}

/* Зовётся из timeupdate текущего трека. */
function mixTick() {
    /* Время — прежнего трека, а номер в очереди — уже нового (player.switching). */
    if (player.switching) return;
    if (!mixEnabled() || !mix.ctx || mix.ctx.state !== "running" || mix.run) return;
    const a = player.audio;
    const now = player.queue[player.index];
    if (!mix.nodes.has(a)) {  // трек начался без графа — этот стык обычный
        mixNoteOnce("mix:no-graph", { ctx: mix.ctx.state }, now ? now.path : "");
        return;
    }
    const pair = mixPairOrWhy();
    if (pair.why) { mix.prep = null; return; }
    let prep = mix.prep;
    if (!prep || prep.from !== pair.from || prep.to !== pair.to) {
        prep = mix.prep = { ...pair, status: "new", retryAt: 0, errors: 0 };
    }
    if ((prep.status === "new" || prep.status === "pending") && !prep.busy && Date.now() >= prep.retryAt) {
        mixAsk(prep);
    }
    /* Связка не успела к концу окна — переход станет затуханием. */
    if ((prep.status === "new" || prep.status === "pending") && !prep.late
            && Number.isFinite(a.duration) && a.duration > 60 && a.duration - a.currentTime < 8) {
        prep.late = true;
        if (typeof journal === "function") {
            journal("mix:missed", { why: "связка не готова", status: prep.status, reason: prep.reason || "", errors: prep.errors, to: prep.to }, prep.from);
        }
    }
    if (prep.status !== "ready" || a.paused || a.seeking) return;
    const w = mixWindow(prep.plan);
    if (a.currentTime >= w.from && a.currentTime <= w.to) mixStart(prep);
    else if (a.currentTime > w.to && !prep.late && mix.seekedIn !== player.generation) {
        prep.late = true;
        if (typeof journal === "function") {
            journal("mix:missed", { why: "окно перехода прошло", at: +a.currentTime.toFixed(2), to: +w.to.toFixed(2), next: prep.to }, prep.from);
        }
    }
}

async function mixAsk(prep) {
    prep.busy = true;
    try {
        const r = await fetch("/api/transitions", {
            method: "POST",
            headers: { ...headers(), "Content-Type": "application/json" },
            body: JSON.stringify({ from: prep.from, to: prep.to }),
        });
        if (!r.ok) throw new Error("HTTP " + r.status);
        const answer = await r.json();
        if (mix.prep !== prep) return;
        if (answer.status === "pending") {
            prep.status = "pending";
            prep.retryAt = Date.now() + 4000;
            return;
        }
        if (answer.status !== "ready") {
            prep.status = "none";
            prep.reason = answer.reason || "";
            /* «album» — соседи по альбому, переход задуман самим альбомом:
             * не отказ; короткий трек и трек со стороны — тоже по правилу.
             * Остальное (сбой сведения, нет пакетов) — в журнал: иначе вместо перехода тихо звучит затухание. */
            if (!["album", "short", "outside"].includes(prep.reason) && typeof journal === "function") {
                journal("mix:none", { reason: prep.reason, to: prep.to }, prep.from);
            }
            return;
        }
        prep.key = answer.key;
        const audio = await fetch(`/api/transitions/${answer.key}.flac`, { headers: headers() });
        if (!audio.ok) throw new Error("HTTP " + audio.status);
        const buffer = await mix.ctx.decodeAudioData(await audio.arrayBuffer());
        if (mix.prep !== prep) return;
        prep.plan = answer.plan;
        prep.buffer = buffer;
        prep.ref = monoOf(buffer);
        prep.status = "ready";
    } catch (e) {
        if (mix.prep !== prep) return;
        prep.errors += 1;
        prep.status = prep.errors >= 3 ? "none" : "pending";
        prep.retryAt = Date.now() + 15000;
        if (typeof journal === "function") {
            journal("mix:prep-error", { message: String(e && e.message || e).slice(0, 200), name: e && e.name || "",
                errors: prep.errors, gaveUp: prep.status === "none", to: prep.to }, prep.from);
        }
    } finally {
        prep.busy = false;
    }
}

function monoOf(buffer) {
    const out = new Float32Array(buffer.length);
    for (let c = 0; c < buffer.numberOfChannels; c++) {
        const data = buffer.getChannelData(c);
        for (let i = 0; i < out.length; i++) out[i] += data[i] / buffer.numberOfChannels;
    }
    return out;
}

/* Конец трека — забота перехода: обычное затухание не нужно, пока переход
 * идёт или ещё успеет начаться. */
function mixHoldsEnd() {
    if (mix.run) return true;
    const prep = mix.prep;
    const current = player.queue[player.index];
    if (!prep || prep.status !== "ready" || !current || prep.from !== current.path) return false;
    return player.audio.currentTime <= mixWindow(prep.plan).to;
}

/* Звучит связка, а A, доиграв без звука, уже «на паузе» — для кнопок и
 * экрана это всё ещё игра. Пока A не доиграл, его пауза — настоящая пауза. */
function mixSounding() {
    const run = mix.run;
    // a.ended — уже на «паузе», которая у браузера приходит раньше «конца» (тогда и рисуют).
    return Boolean(run && run.phase !== "listen" && (run.aEnded || run.a.ended));
}

/* Конец A во время перехода — не повод листать очередь: следующий трек
 * подведёт сам переход. Кроме «до конца трека» и «повтора одного», выбранных
 * уже посреди перехода: тогда переход отменяется, и конец A — обычный.
 * Не просто вопрос: отменяет и отмечает конец A — зовётся только из ended. */
function mixOwnsEnd() {
    const run = mix.run;
    if (!run) return false;
    if (player.repeat === "one") {
        mixCancel(null, false);
        return false;
    }
    run.aEnded = true;
    return true;
}

/* ---------------- Слух ---------------- */

async function mixTap(n) {
    if (n.tap) return n.tap;
    if (!(await mix.ready)) throw new MixError("нет слуха (AudioWorklet)");
    const tap = new AudioWorkletNode(mix.ctx, "mix-tap");
    n.source.connect(tap);
    tap.connect(mix.silent);
    n.tap = tap;
    return tap;
}

/* Записать seconds того, что идёт через tap; {frame — кадр первого отсчёта, data}. */
function record(tap, seconds) {
    const need = Math.round(seconds * mix.ctx.sampleRate);
    return new Promise((resolve, reject) => {
        const out = new Float32Array(need);
        let got = 0;
        let first = null;
        let expect = null;
        const stop = () => { tap.port.onmessage = null; tap.port.postMessage(false); };
        const timer = setTimeout(() => { stop(); reject(new MixError("слух молчит")); }, (seconds + 3) * 1000);
        tap.port.onmessage = (event) => {
            const { frame, data } = event.data;
            if (expect !== null && frame !== expect) { got = 0; first = null; }  // пропуск — заново
            if (first === null) first = frame;
            expect = frame + data.length;
            const take = Math.min(data.length, need - got);
            out.set(data.subarray(0, take), got);
            got += take;
            if (got >= need) {
                clearTimeout(timer);
                stop();
                resolve({ frame: first, data: out });
            }
        };
        tap.port.postMessage(true);
    });
}

function fft(re, im, inverse) {
    const n = re.length;
    for (let i = 1, j = 0; i < n; i++) {
        let bit = n >> 1;
        for (; j & bit; bit >>= 1) j ^= bit;
        j ^= bit;
        if (i < j) {
            let t = re[i]; re[i] = re[j]; re[j] = t;
            t = im[i]; im[i] = im[j]; im[j] = t;
        }
    }
    for (let len = 2; len <= n; len <<= 1) {
        const angle = (2 * Math.PI / len) * (inverse ? 1 : -1);
        const wr = Math.cos(angle);
        const wi = Math.sin(angle);
        const half = len >> 1;
        for (let i = 0; i < n; i += len) {
            let cr = 1;
            let ci = 0;
            for (let k = 0; k < half; k++) {
                const a = i + k;
                const b = a + half;
                const tr = re[b] * cr - im[b] * ci;
                const ti = re[b] * ci + im[b] * cr;
                re[b] = re[a] - tr;
                im[b] = im[a] - ti;
                re[a] += tr;
                im[a] += ti;
                const nr = cr * wr - ci * wi;
                ci = cr * wi + ci * wr;
                cr = nr;
            }
        }
    }
}

/* Где в ref лучше всего лежит rec: {at — индекс начала, score — сходство 0…1}. */
function locate(rec, ref) {
    if (ref.length < rec.length) return { at: 0, score: 0 };
    let n = 1;
    while (n < ref.length + rec.length) n <<= 1;
    const ar = new Float64Array(n);
    const ai = new Float64Array(n);
    const br = new Float64Array(n);
    const bi = new Float64Array(n);
    ar.set(ref);
    br.set(rec);
    fft(ar, ai, false);
    fft(br, bi, false);
    for (let i = 0; i < n; i++) {
        const r = ar[i] * br[i] + ai[i] * bi[i];
        const m = ai[i] * br[i] - ar[i] * bi[i];
        ar[i] = r;
        ai[i] = m;
    }
    fft(ar, ai, true);
    // Лучшее место — по форме, а не по громкости: делить на энергию куска ref
    // (суммы с накоплением). Иначе громкий повтор той же музыки перебил бы
    // тихое место, где запись на самом деле лежит.
    const m = rec.length;
    const energy = new Float64Array(ref.length + 1);
    for (let i = 0; i < ref.length; i++) energy[i + 1] = energy[i] + ref[i] * ref[i];
    let at = 0;
    let best = -Infinity;
    for (let k = 0; k <= ref.length - m; k++) {
        const e = energy[k + m] - energy[k];
        if (e <= 1e-12) continue;
        const value = ar[k] / Math.sqrt(e);
        if (value > best) { best = value; at = k; }
    }
    let dot = 0, er = 0, ef = 0;
    for (let i = 0; i < rec.length; i++) {
        dot += rec[i] * ref[at + i];
        er += rec[i] * rec[i];
        ef += ref[at + i] * ref[at + i];
    }
    return { at, score: er > 0 && ef > 0 ? dot / Math.sqrt(er * ef) : 0 };
}

/* Подождать, пока часы контекста дойдут до t. */
async function ctxWait(t) {
    while (mix.ctx.currentTime < t) {
        // Часы стоят — ждать нечего (иначе переход висел бы без конца).
        if (mix.ctx.state !== "running") throw new MixError("звук Web Audio остановлен: " + mix.ctx.state);
        await new Promise(r => setTimeout(r, Math.max(10, Math.min(250, (t - mix.ctx.currentTime) * 1000))));
    }
}

function check(run) {
    if (mix.run !== run || run.cancelled) throw new MixError("отменён");
}

/* Уровень элемента с таким усилением трека — по кнопкам плеера. */
function levelOf(gain) {
    return player.muted ? 0 : player.userVolume * gainFactor(gain);
}

/* ---------------- Переход ---------------- */

async function mixStart(prep) {
    const ctx = mix.ctx;
    const sr = ctx.sampleRate;
    const plan = prep.plan;
    const a = player.audio;
    const run = mix.run = { prep, a, phase: "listen", cancelled: false };
    if (typeof journal === "function") {
        journal("mix:start", { case: plan.case, to: prep.to, at: +a.currentTime.toFixed(2), length: plan.length }, prep.from);
    }
    try {
        const nA = mix.nodes.get(a);
        const tap = await mixTap(nA);
        // 0. Пустить B без звука уже сейчас. Отказ («нельзя без нажатия», айфон в
        // кармане) виден сразу — тогда переход не начинается, и стык обычный.
        // Раньше B пускался под конец связки: он уже звучал из неё, приходил
        // отказ, и музыка прыгала назад в хвост A (14.12.2026, четыре раза).
        const opened = mixOpenNext(run);
        opened.catch(() => {});  // ждут его ниже; отмена раньше — не «необработанная»
        // 1. Где сейчас A в начале связки: по двум половинам — и сверить их.
        // Слушать по кругу: currentTime говорит, где A у декодера, а не что звучит.
        // В WebKit звук доходит до графа на секунду позже — первый круг бывает до связки.
        const half = Math.round(MIX_LISTEN / 2 * sr);
        const lead = prep.ref.subarray(0, Math.round(plan.lead * sr));
        let rec, one, two, said, saidAt;
        for (;;) {
            said = a.currentTime;
            saidAt = ctx.currentTime;
            rec = await record(tap, MIX_LISTEN);
            check(run);
            one = locate(rec.data.subarray(0, half), lead);
            two = locate(rec.data.subarray(half), lead);
            if (one.score >= MIX_MATCH && two.score >= MIX_MATCH) break;
            if (a.currentTime >= plan.a_from + plan.lead) {
                throw new MixError(`A не узнан (${one.score.toFixed(2)}/${two.score.toFixed(2)})`);
            }
        }
        // Кадр часов, в который прозвучал бы нулевой отсчёт связки.
        const zeroOne = rec.frame - one.at;
        const zeroTwo = rec.frame + half - two.at;
        if (Math.abs(zeroOne - zeroTwo) > sr * 0.001) {
            throw new MixError(`A плывёт: ${((zeroOne - zeroTwo) / sr * 1000).toFixed(1)} мс`);
        }
        run.zero = zeroTwo / sr;
        // На сколько currentTime опережает звук: у B будет так же.
        run.lag = Math.min(3, Math.max(0, said - saidAt - plan.a_from + run.zero));
        check(run);

        // B пущен (или ещё грузится — тогда ждёт mixDock), а не отвергнут.
        await opened;
        check(run);

        // 2. Связка — в такт с A, сначала без звука; потом замена.
        const when = ctx.currentTime + 0.12;
        const swap = when + 0.05;
        if (swap - run.zero > plan.lead - 0.3) throw new MixError("не успели до начала перехода");
        const src = ctx.createBufferSource();
        src.buffer = prep.buffer;
        const gain = ctx.createGain();
        gain.gain.value = 0;
        src.connect(gain).connect(ctx.destination);
        meterHook(gain);
        src.start(when, when - run.zero);
        run.src = src;
        run.bridgeGain = gain;
        run.bridgeHeld = true;
        run.swapA = swap;
        // Сторож по настенным часам: если B завис (поток, play(), часы контекста),
        // связка кончится в тишину — через секунду после её конца переход
        // отменяется, и следующий трек включается обычным путём.
        run.watchdog = setTimeout(() => {
            if (mix.run === run) mixCancel(new MixError("переход завис"));
        }, Math.max(1, run.zero + plan.length + 1 - ctx.currentTime) * 1000);
        nA.held = true;
        nA.gain.gain.cancelScheduledValues(0);
        nA.gain.gain.setValueAtTime(levelOf(player.trackGain), swap);
        nA.gain.gain.linearRampToValueAtTime(0, swap + MIX_SWAP);
        gain.gain.setValueAtTime(0, swap);
        gain.gain.linearRampToValueAtTime(bridgeLevel(), swap + MIX_SWAP);
        run.phase = "bridge";
        await ctxWait(swap + MIX_SWAP + 0.01);
        check(run);
        run.bridgeHeld = false;
        gain.gain.setValueAtTime(bridgeLevel(), ctx.currentTime);

        // 3. Трек B под конец связки.
        await mixDock(run);
    } catch (e) {
        if (mix.run === run) mixCancel(e);
    }
}

/* Элемент B: источник, граф (без звука) и play(). Ждёт отказа play() не дольше
 * MIX_REFUSAL_MS — отказ приходит сразу, а медленная загрузка переходу не мешает:
 * run.playing дождётся mixDock. */
async function mixOpenNext(run) {
    const ctx = mix.ctx;
    const { prep } = run;
    // Следующий — по пути: номера в очереди могли сдвинуться, трек тот же.
    const track = player.queue[peekNext()];
    if (!track || track.path !== prep.to) throw new MixError("очередь изменилась");
    const stream = takePrefetched(track) || await streamUrlFor(track.path);
    check(run);
    const b = spareDeck();
    run.b = b;
    run.stream = stream;
    // Свои события B до замены плеер не слышит (они не текущего элемента).
    const onError = () => { if (mix.run === run) mixCancel(new MixError("ошибка трека B")); };
    b.addEventListener("error", onError);
    run.unhook = () => b.removeEventListener("error", onError);
    // В граф до play: иначе B прозвучит мимо связки.
    if (!mixAttach(b)) throw new MixError("B не подключить");
    const nB = mix.nodes.get(b);
    nB.held = true;
    nB.gain.gain.cancelScheduledValues(0);
    nB.gain.gain.setValueAtTime(0, ctx.currentTime);
    b.src = stream.url;
    b.playbackRate = 1;
    run.playing = b.play();
    /* Отказ бывает и позже MIX_REFUSAL_MS (медленная загрузка). Узнать сразу, а не
     * в mixDock под конец связки: до середины перехода возврат к A не слышен. */
    run.playing.catch((e) => {
        // Элемент так и не разрешён — открыть его при следующем нажатии заново.
        if (e && e.name === "NotAllowedError") mixOpened.delete(b);
        if (mix.run === run) mixCancel(e);
    });
    await Promise.race([run.playing, new Promise(r => setTimeout(r, MIX_REFUSAL_MS))]);
}

async function mixDock(run) {
    const ctx = mix.ctx;
    const sr = ctx.sampleRate;
    const { prep, b, stream } = run;
    const plan = prep.plan;
    const nB = mix.nodes.get(b);
    const track = player.queue[peekNext()];
    if (!track || track.path !== prep.to) throw new MixError("очередь изменилась");

    // Поставить B заранее — на время, где связка уже чистый B (с поправкой на запуск).
    await ctxWait(run.zero + plan.b_solo_at - 1.0);
    check(run);
    // Где B должен быть сейчас по часам; lead — поправка на запуск и перемотку,
    // её уточняет каждый замер. Опоздание звука у A (run.lag) сюда не входит:
    // после перемотки WebKit отдаёт звук сразу, отстаёт только currentTime.
    let lead = 0;
    const seekB = () => { b.currentTime = Math.max(0, plan.b_from + (ctx.currentTime - run.zero - plan.b_solo_at) + lead); };
    seekB();
    await run.playing;
    if (b.paused) await b.play();  // короткий B успел кончиться, или его остановила система
    check(run);
    const tap = await mixTap(nB);
    await ctxWait(run.zero + plan.b_solo_at + 0.1);
    check(run);

    const regionStart = Math.round((plan.b_solo_at + 0.03) * sr);  // первые 30 мс — шов
    // Сколько ещё можно стыковать: под конец связки нужна замена (до 0,35 с) с запасом.
    const left = () => run.zero + plan.length - 0.5 - ctx.currentTime;
    let delta = null;
    let seeks = 0;
    // Запись 0,5 с и поиск по ней (на медленном ноутбуке — до 0,3 с).
    while (left() > 0.8) {
        const rec = await record(tap, 0.5);
        check(run);
        // Связка в кадр rec.frame — на отсчёте (rec.frame - zero); ищем B рядом (±1,5 с).
        const expected = rec.frame - Math.round(run.zero * sr);
        const lo = Math.max(regionStart, expected - Math.round(1.5 * sr));
        const hi = Math.min(prep.ref.length, expected + rec.data.length + Math.round(1.5 * sr));
        const found = locate(rec.data, prep.ref.subarray(lo, hi));
        if (found.score < MIX_MATCH) {
            // Не узнали — B мог ещё не выйти на место: подтянуть грубо и снова.
            if (left() < 0.9) break;
            seekB();
            await ctxWait(ctx.currentTime + 0.3);
            continue;
        }
        delta = lo + found.at - expected;  // > 0: B впереди связки, отсчёты
        (run.trace = run.trace || []).push([+(delta / sr * 1000).toFixed(2), +found.score.toFixed(3)]);
        if (Math.abs(delta) <= sr * MIX_DOCK_TOLERANCE) break;
        const shift = delta / sr;  // > 0: B впереди — связке догонять
        if (Math.abs(shift) > MIX_SEEK_ABOVE && (seeks === 0 || Math.abs(shift) > MIX_NUDGE_MAX)) {
            // Крупно — перемоткой B (звука у B пока нет, её не слышно). Мимо она
            // бывает и после: в Chromium на кусок буфера (21 мс), в WebKit до ±15 мс,
            // на айфоне — на десятки.
            if (left() < 0.9) break;
            lead -= shift;
            seeks += 1;
            seekB();
            await ctxWait(ctx.currentTime + 0.3);
        } else if (Math.abs(shift) > MIX_SEEK_ABOVE) {
            // Перемотка уже была и снова мимо — подогнать скоростью самого B.
            // Высоту не держать: B без звука, а простая смена скорости точнее.
            // Не больше трёх раз: в WebKit смена скорости сама может перемотать
            // мимо, и подгонка ходила бы по кругу до конца связки.
            // Не дольше секунды и трети оставшегося: после подгонки нужен ещё
            // замер и мелкая доводка связкой (до 2 с), а под нагрузкой замер сам
            // идёт полсекунды. 4 % на 85 мс — это 2,1 с, и доводке не хватало.
            const room = left() - 0.9;
            const rate = Math.min(MIX_NUDGE_RATE_MAX,
                Math.max(MIX_NUDGE_RATE, Math.abs(shift) / Math.max(0.1, Math.min(1.0, room / 3))));
            const span = Math.abs(shift) / rate;
            if (span > room || (run.nudges || 0) >= 3) {
                // Скоростью не успеть — ещё раз перемоткой, с поправкой на промах.
                if (seeks >= MIX_SEEKS_MAX || left() < 0.9) break;
                lead -= shift;
                seeks += 1;
                seekB();
                await ctxWait(ctx.currentTime + 0.3);
                check(run);
                continue;
            }
            b.preservesPitch = false;
            b.playbackRate = shift > 0 ? 1 - rate : 1 + rate;
            try {
                await ctxWait(ctx.currentTime + span);
            } finally {
                b.playbackRate = 1;
                b.preservesPitch = true;
            }
            run.nudges = (run.nudges || 0) + 1;
            await ctxWait(ctx.currentTime + 0.3);
        } else {
            // Мелко — подогнать связку: её скорость Web Audio держит до отсчёта, а у
            // элемента — нет (Chromium меняет её рывками, с задержкой в полсекунды).
            // Не быстрее MIX_SLEW: 0,5 % — меньше девяти центов, на слух незаметно.
            const span = Math.max(0.3, Math.abs(shift) / MIX_SLEW);
            if (span + 0.05 > left()) break;
            const t0 = ctx.currentTime + 0.02;
            run.src.playbackRate.setValueAtTime(1 + shift / span, t0);
            run.src.playbackRate.setValueAtTime(1, t0 + span);
            await ctxWait(t0 + span + 0.02);
            run.zero -= shift;  // связка ушла вперёд на shift
        }
        check(run);
    }
    check(run);
    const docked = delta !== null && Math.abs(delta) <= sr * MIX_DOCK_TOLERANCE;
    // Не встал — всё равно отдать звук B: тишина хуже. Мимо на десятки
    // миллисекунд — замена короткая: длинная смешала бы два сдвинутых звука в
    // «эхо» (так звучал стык 46 мс на айфоне). Мимо сильнее или неизвестно на
    // сколько — длиннее, чтобы сгладить скачок.
    const near = delta !== null && Math.abs(delta) <= sr * 0.08;
    const swapLength = docked ? MIX_SWAP : near ? 0.05 : 0.3;
    const at = ctx.currentTime + 0.03;
    run.swapB = at;
    run.swapLength = swapLength;
    run.bridgeHeld = true;
    run.bridgeGain.gain.cancelScheduledValues(0);
    run.bridgeGain.gain.setValueAtTime(bridgeLevel(), at);
    run.bridgeGain.gain.linearRampToValueAtTime(0, at + swapLength);
    nB.gain.gain.setValueAtTime(0, at);
    nB.gain.gain.linearRampToValueAtTime(levelOf(stream.gain), at + swapLength);
    await ctxWait(at + swapLength + 0.01);
    check(run);
    run.seeks = seeks;
    mixAdopt(run, docked, delta === null ? null : delta / sr);
}

/* B становится текущим — как после playAt, только без нового источника. */
function mixAdopt(run, docked, delta) {
    const { prep, a, b, stream } = run;
    reportPlay(true);
    const next = stepInOrder(1);
    mixRelease(run);
    if (next < 0 || !player.queue[next] || player.queue[next].path !== prep.to) {
        // Очередь поменяли посреди перехода: честнее включить то, что теперь следующее.
        b.pause();
        b.removeAttribute("src");
        b.load();
        if (next >= 0) playAt(next);
        else renderPlayer();
        return;
    }
    if (typeof journal === "function") journal("mix:adopt", { docked, delta, case: prep.plan.case }, prep.to);
    swapDeck(b);
    a.pause();
    a.removeAttribute("src");
    a.load();
    player.generation += 1;
    player.index = next;
    player.reported = false;
    player.started = true;
    player.playingMode = player.queue[next] && player.queue[next].queued ? "manual" : player.queueMode;
    player.trackGain = stream.gain;
    player.fadeLevel = 1;
    player.mixAdopted = true;
    applyVolume();
    trackStarted();
    for (const name of ["loadedmetadata", "durationchange", "play", "playing", "timeupdate"]) {
        b.dispatchEvent(new Event(name));
    }
    const ms = delta === null ? "?" : (delta * 1000).toFixed(2);
    mix.last = {
        case: prep.plan.case, docked, delta, lag: run.lag, trace: run.trace || [],
        nudges: run.nudges || 0, seeks: run.seeks || 0,
    };
    /* Не встал — в журнал и как шёл: замеры (мс), перемотки, подгонки. Без
     * этого шесть неудач 23.11 пришлось разгадывать по одной цифре. */
    const how = docked ? "" : `; замеры ${(run.trace || []).slice(-5).map(([m]) => m).join(" ")};`
        + ` перемоток ${run.seeks || 0}, подгонок ${run.nudges || 0}`;
    playerEvent(docked ? "mix" : "mix-fail", `${prep.plan.case}, стык ${ms} мс${how}`);
    /* Что прозвучало — через несколько секунд, когда B отыграет один. */
    const rec = {
        from: prep.from, to: prep.to, key: prep.key || "", case: prep.plan.case, when: Date.now(),
        docked, delta, predicted: prep.plan.quality || null, heard: null,
        startAt: run.zero + prep.plan.lead, soloAt: run.zero + prep.plan.b_solo_at,
        swapA: run.swapA, swapB: run.swapB, swapLength: run.swapLength,
        zero: run.zero, ref: prep.ref, generation: player.generation, touched: false,
        volume: player.userVolume, muted: player.muted,
    };
    mix.history.push(rec);
    if (mix.history.length > 5) mix.history.shift();
    setTimeout(() => mixHeard(rec), (HEARD_AFTER + 0.3) * 1000);
}

/* Убрать связку и отпустить узлы (переход кончился или отменён). */
function mixRelease(run) {
    run.cancelled = true;
    if (mix.run === run) mix.run = null;
    // Эта пара больше не пробуется: после отмены — обычное затухание.
    run.prep.status = "done";
    clearTimeout(run.watchdog);
    if (run.unhook) run.unhook();
    if (run.src) {
        try { run.src.stop(); } catch (e) { /* уже стоит */ }
        run.src.disconnect();
    }
    /* Узел связки держит и измеритель: без этого с каждым переходом их там
     * копилось бы на один больше. */
    if (run.bridgeGain) run.bridgeGain.disconnect();
    for (const el of [run.a, run.b]) {
        const n = el && mix.nodes.get(el);
        if (n) { n.held = false; n.gain.gain.cancelScheduledValues(0); }
    }
}

/* Отмена: человек что-то нажал, или переход не вышел. До замены и пока A ещё
 * играет — назад к A (он шёл без звука на своём месте). A уже доиграл — к B,
 * туда, куда дошёл переход (follow; playAt зовёт без него — он сам включает
 * другой трек). Переход не вышел сам (не кнопка), а в связке уже главный B, —
 * тоже к B: назад в хвост A — это прыжок посреди музыки. */
function mixCancel(reason, follow = true) {
    const run = mix.run;
    if (!run) return;
    if (typeof journal === "function") {
        journal("mix:cancel", { reason: reason instanceof Error ? reason.message : String(reason || "кнопка"),
            phase: run.phase, follow, aEnded: Boolean(run.aEnded), hasB: Boolean(run.b) }, run.prep.from);
    }
    const at = run.zero === undefined ? 0 : mixPositionOfNext(run);
    const { plan, to } = run.prep;
    /* Только если B всё ещё следующий и звук идёт: прерванный системой звук
     * ведёт mixStateChanged, иначе B играл бы в тишину. */
    const ahead = player.queue[peekNext()];
    const broken = reason instanceof Error && run.phase === "bridge" && mix.ctx.state === "running"
        && mix.ctx.currentTime > run.zero + (plan.lead + plan.b_solo_at) / 2
        && player.repeat !== "one" && Boolean(ahead) && ahead.path === to;
    mixRelease(run);
    if (run.b) {
        run.b.pause();
        run.b.removeAttribute("src");
        run.b.load();
        const n = mix.nodes.get(run.b);
        if (n) n.gain.gain.setValueAtTime(0, mix.ctx.currentTime);
    }
    if (reason instanceof Error && reason.message !== "отменён") {
        playerEvent("mix-fail", reason.message || String(reason));
    }
    if (run.a !== player.audio) return;
    applyVolume();
    if (follow && (run.aEnded || broken)) {
        mixToNext(at, false, to);
        return;
    }
    // Кнопка и система рисовались, пока переход ещё шёл, — перерисовать.
    renderPlayer();
    notifyShell();
}

/* Где сейчас трек B по ходу связки (с): до чистого B — чуть раньше его начала. */
function mixPositionOfNext(run) {
    const plan = run.prep.plan;
    const t = mix.ctx.currentTime - run.zero;
    return Math.max(0, plan.b_from + (t - plan.b_solo_at));
}

/* at — место в треке path; следующим стал другой (очередь поменяли) — с начала. */
function mixToNext(at, paused, path) {
    reportPlay(true);
    const next = stepInOrder(1);
    const same = next >= 0 && player.queue[next] && player.queue[next].path === path;
    if (next >= 0) playAt(next, 0, 1, { startAt: same ? at : 0, paused });
    else renderPlayer();
}

/* «Пауза», пока звучит связка, а A уже доиграл: встать на B и не играть. */
function mixPauseOnNext() {
    const run = mix.run;
    if (!run) return;
    const at = mixPositionOfNext(run);
    mixCancel(null, false);
    mixToNext(at, true, run.prep.to);
}

/* Подписки: шаг перехода — на каждом timeupdate; пауза, перемотка или сбой
 * уходящего трека — отмена (назад к нему). Пауза в самом конце трека — это
 * его конец, а не кнопка. */
onAudio("timeupdate", mixTick);
onAudio("pause", () => {
    mixTouchLast();
    if (mix.run && !player.audio.ended) mixCancel(null);
    /* Пауза не от обрыва (наша ставит pausing) — обрыв больше не возвращать. */
    const cut = mix.cut;
    if (cut && cut.pausing) cut.pausing = false;
    else if (cut) mix.cut = null;
});
onAudio("seeking", () => {
    mixTouchLast();
    mix.seekedIn = player.generation;  // перемотал сам — «окно прошло» не отказ
    const run = mix.run;
    if (!run) return;
    // A уже доиграл, и его перемотали (полоска, «назад», система) — играть A оттуда.
    const resume = run.aEnded;
    mixCancel(null, false);
    if (resume) player.audio.play().catch(() => renderPlayer());
});
// Подключённый элемент звучит только через контекст: включили — поднять его.
onAudio("play", () => {
    if (mix.ctx && mix.ctx.state !== "running" && mix.nodes.has(player.audio)) mix.ctx.resume().catch(() => {});
});
onAudio("error", () => { if (mix.run) mixCancel(new MixError("ошибка уходящего трека")); });

/* ---------------- Что прозвучало ----------------
 *
 * Механику перехода журнал видел и раньше (встал ли стык, на сколько мс), а
 * как он прозвучал — нет: «стык 0,3 мс» и «каша, провал» вполне совместимы.
 * Измеритель (sound-meter в mix-tap.js) слушает сумму всего, что звучит, —
 * то же, что уходит в динамик, — и плеер пишет в журнал:
 *   mix:heard         — каждый переход: провал и всплеск громкости, скачок
 *                       на замене связки треком B, щелчки на обеих заменах,
 *                       тишина, перегруз; рядом — оценка службы (plan.quality);
 *   sound:silence     — тишина посреди играющего трека;
 *   sound:clip        — перегруз (пик у предела) за трек;
 *   sound:bad         — человек отметил «звучит плохо» (меню «⋯», клавиша B):
 *                       последний переход или трек и громкость за 30 с;
 *   mix:skipped-after — «дальше» вскоре после перехода.
 * Читать: scripts/sound_report.py. Только там, где есть граф Web Audio
 * (включён «как диджей»): без него плеер звук не трогает и не слышит.
 * Громкость здесь — дБ полной шкалы без взвешивания K (служба меряет LUFS),
 * поэтому сравниваются разности — провал, скачок, — а не сами уровни.
 * Измеритель стоит после ползунка, поэтому замеры делятся на его уровень:
 * числа — «как на полной громкости» при любом ползунке. До 16.12.2026 всё тише
 * 5 % отбрасывалось, а слушают и на 4 %: 119 замеров из 121 пропали.
 * Пороги щелчка и скачка на замене пока не сверены с живой музыкой: в
 * журнал идут и сами числа, по ним пороги и подправить.
 */
const METER_KEEP = 60;          // с истории замеров
const HEARD_AFTER = 4.0;        // с после замены на B: столько B меряется один
const SILENT_POWER = 1e-7;      // мощность ниже — тишина (−70 дБ полной шкалы)
const SILENCE_REPORT = 1.5;     // с: тишина посреди трека дольше — в журнал
const CLIP_PEAK = 0.999;
const CLIP_WINDOWS = 3;         // окон по 5 мс у предела — перегруз; один пик декодера — нет
const QUIET_VOLUME = 0.005;     // ползунок ниже (то есть 0) — на выходе нечего мерить
const HEARD_DIP = 6;            // дБ: провал в наложении (порог службы и аудита)
const HEARD_BUMP = 3;           // дБ: всплеск в наложении
const HEARD_STEP = 2;           // дБ: скачок громкости на замене связки треком B
const HEARD_CLICK = 12;         // дБ: верх на замене громче, чем в самой связке там же
const HEARD_SILENCE = 0.25;     // с: тишина в переходе
const MARK_RECENT_MS = 60000;   // «плохо» в течение минуты после перехода — о нём

const meter = { node: null, waiting: [], chunks: [], silent: null, clip: null };

/* Подключить звучащий узел к измерителю (сбоку: на звук это не влияет). */
function meterHook(node) {
    if (meter.failed) return;
    if (!meter.node) { meter.waiting.push(node); return; }
    try { node.connect(meter.node); } catch (e) { /* узел уже не живой */ }
}

function meterStart() {
    if (meter.node || !mix.ctx) return;
    try {
        const node = new AudioWorkletNode(mix.ctx, "sound-meter");
        node.connect(mix.silent);
        node.port.onmessage = (event) => meterTake(event.data);
        meter.node = node;
    } catch (e) {
        if (typeof journal === "function") journal("sound:meter-failed", { name: e.name, message: String(e.message).slice(0, 200) });
        meter.failed = true;
        meter.waiting = [];
        return;
    }
    for (const n of meter.waiting.splice(0)) meterHook(n);
}

function meterTake(chunk) {
    if (!mix.ctx) return;
    const sr = mix.ctx.sampleRate;
    const level = bridgeLevel();
    if (level >= QUIET_VOLUME) {
        const k = 1 / (level * level);
        for (let j = 0; j < chunk.p.length; j++) { chunk.p[j] *= k; chunk.h[j] *= k; }
    }
    meter.chunks.push(chunk);
    const oldest = chunk.frame - METER_KEEP * sr;
    while (meter.chunks.length && meter.chunks[0].frame < oldest) meter.chunks.shift();
    try { meterWatch(chunk, sr); } catch (e) { /* журнал не мешает музыке */ }
}

/* Окна по 5 мс в [t0, t1] (секунды часов контекста): t, p, h, pk. */
function meterWindows(t0, t1) {
    const sr = mix.ctx.sampleRate;
    const out = { t: [], p: [], h: [], pk: [] };
    for (const c of meter.chunks) {
        const start = c.frame / sr;
        const step = c.win / sr;
        if (start + c.p.length * step < t0 || start > t1) continue;
        for (let j = 0; j < c.p.length; j++) {
            const t = start + j * step;
            if (t < t0 || t > t1) continue;
            out.t.push(t);
            out.p.push(c.p[j]);
            out.h.push(c.h[j]);
            out.pk.push(c.pk[j]);
        }
    }
    return out;
}

/* Громкость (дБ) по окнам span с шагом step от t0: кадр i — [t0 + i·step,
 * t0 + i·step + span), как у службы (power_curve). Нет замеров — null. */
function meterLevels(w, t0, t1, step = 0.1, span = 0.4) {
    const out = [];
    let lo = 0;
    let hi = 0;
    let sum = 0;
    for (let i = 0; t0 + i * step + span <= t1 + 1e-9; i++) {
        const s = t0 + i * step;
        while (hi < w.t.length && w.t[hi] < s + span) { sum += w.p[hi]; hi++; }
        while (lo < hi && w.t[lo] < s) { sum -= w.p[lo]; lo++; }
        const n = hi - lo;
        out.push(n ? 10 * Math.log10(Math.max(sum, 0) / n + 1e-12) : null);
    }
    return out;
}

function meterMedian(values) {
    const v = values.filter(x => x !== null && Number.isFinite(x)).sort((a, b) => a - b);
    if (!v.length) return null;
    const m = v.length >> 1;
    return v.length % 2 ? v[m] : (v[m - 1] + v[m]) / 2;
}

/* Скользящее среднее по k кадрам (по центру), пропуски не в счёт. */
function meterSmooth(values, k) {
    const half = k >> 1;
    return values.map((_, i) => {
        let sum = 0;
        let n = 0;
        for (let j = i - half; j < i - half + k; j++) {
            const v = values[j];
            if (v !== null && v !== undefined) { sum += v; n++; }
        }
        return n ? sum / n : null;
    });
}

/* Резкость на шве t: верх (мощность разности отсчётов) в ±10 мс против
 * медианы ±200 мс, дБ. times/hs — окна по 5 мс. */
function meterSharpness(times, hs, t) {
    const near = [];
    let local = 0;
    for (let i = 0; i < times.length; i++) {
        const d = times[i] - t;
        if (d < -0.2 || d > 0.2) continue;
        near.push(hs[i]);
        if (d >= -0.01 && d <= 0.01 && hs[i] > local) local = hs[i];
    }
    const ref = meterMedian(near);
    if (near.length < 20 || !(ref > 1e-12) || !(local > 0)) return null;
    return 10 * Math.log10(local / ref);
}

/* То же по самой связке (что должно было прозвучать): удар барабана на шве
 * резок и там — щелчком считается только резкость сверх неё. */
function bridgeSharpness(ref, sr, offset) {
    const win = Math.max(1, Math.round(sr * 0.005));
    const times = [];
    const hs = [];
    const first = Math.max(1, Math.round((offset - 0.21) * sr));
    const last = Math.min(ref.length, Math.round((offset + 0.21) * sr));
    for (let s = first; s + win <= last; s += win) {
        let h = 0;
        for (let i = s; i < s + win; i++) { const d = ref[i] - ref[i - 1]; h += d * d; }
        times.push(s / sr);
        hs.push(h / win);
    }
    return meterSharpness(times, hs, offset);
}

function meterRound(x, digits = 1) {
    return x === null || !Number.isFinite(x) ? null : +x.toFixed(digits);
}

/* Переход отзвучал (B отыграл один HEARD_AFTER с) — записать, как он прозвучал. */
function mixHeard(rec, waited = false) {
    if (!meter.node || !mix.ctx || !Number.isFinite(rec.swapB)) { rec.ref = null; return; }
    const ctx = mix.ctx;
    const end = rec.swapB + rec.swapLength + HEARD_AFTER;
    /* Часы контекста стояли (звук прерывала система) — подождать ещё раз. */
    if (ctx.currentTime < end && !waited) { setTimeout(() => mixHeard(rec, true), 2500); return; }
    const ref = rec.ref;
    rec.ref = null;
    const base = { case: rec.case, key: rec.key.slice(0, 12), docked: rec.docked,
        delta_ms: rec.delta === null ? null : meterRound(rec.delta * 1000, 2),
        predicted: rec.predicted ? { flags: rec.predicted.flags || [], dip: rec.predicted.dip, bump: rec.predicted.bump } : null,
        from: rec.from };
    /* Человек вмешался (пауза, «дальше», перемотка) — громкость уже не о переходе. */
    const b = player.audio;
    /* Почему не измерено — в журнал: без причины 119 пропавших замеров
     * (15.12.2026) выглядели как обычные нажатия. */
    const why = player.generation !== rec.generation ? "другой трек"
        : rec.touched ? "пауза или перемотка"
        : b.paused ? "на паузе"
        : player.muted || rec.muted ? "без звука"
        : player.userVolume !== rec.volume ? "крутили громкость"
        : rec.volume < QUIET_VOLUME ? "громкость 0" : "";
    if (why) {
        rec.heard = { interrupted: true, why };
        if (typeof journal === "function") journal("mix:heard", { ...base, interrupted: true, why, flags: [] }, rec.to);
        return;
    }
    const from = rec.startAt - 3.2;
    const w = meterWindows(from, end + 0.05);
    if (w.t.length < 200) return;  // замеров нет (контекст стоял) — нечего сказать
    const lv = meterLevels(w, from, end);
    const at = (t) => Math.max(0, Math.round((t - from) / 0.1));
    const sm = meterSmooth(lv, 10);
    const pre = meterMedian(lv.slice(at(rec.startAt - 3), at(rec.startAt)));
    const mixPart = sm.slice(at(rec.startAt), at(rec.soloAt) + 1).filter(v => v !== null);
    const bFrom = rec.swapB + rec.swapLength + 0.3;
    const post = meterMedian(lv.slice(at(bFrom), at(bFrom + 3)));
    const before = meterMedian(lv.slice(at(rec.swapB - 0.9), at(rec.swapB - 0.4)));
    const after = meterMedian(lv.slice(at(rec.swapB + rec.swapLength + 0.05), at(rec.swapB + rec.swapLength + 0.55)));
    const heard = { pre: meterRound(pre), post: meterRound(post), jump: null, dip: null, bump: null,
        step: before !== null && after !== null ? meterRound(after - before) : null };
    if (pre !== null && post !== null) {
        heard.jump = meterRound(post - pre);
        if (mixPart.length) {
            heard.dip = meterRound(Math.min(pre, post) - Math.min(...mixPart));
            heard.bump = meterRound(Math.max(...mixPart) - Math.max(pre, post));
        }
    }
    /* Щелчки на заменах A → связка и связка → B: резкость сверх той, что в
     * самой связке на том же месте. */
    const sr = ctx.sampleRate;
    const seam = (t) => {
        const got = meterSharpness(w.t, w.h, t);
        if (got === null) return null;
        /* Не с чем сравнить — не судить: удар на шве сам по себе резок. */
        const own = ref ? bridgeSharpness(ref, sr, t - rec.zero) : null;
        return own === null ? null : meterRound(got - Math.max(0, own));
    };
    heard.clickA = Number.isFinite(rec.swapA) ? seam(rec.swapA + MIX_SWAP / 2) : null;
    heard.clickB = seam(rec.swapB + rec.swapLength / 2);
    /* Тишина (самый длинный кусок) и перегруз — с секунды до перехода до конца замера. */
    let run = 0;
    let longest = 0;
    let clip = 0;
    for (let i = 0; i < w.t.length; i++) {
        if (w.t[i] < rec.startAt - 1) continue;
        if (w.p[i] < SILENT_POWER) { run += 1; longest = Math.max(longest, run); } else run = 0;
        if (w.pk[i] >= CLIP_PEAK) clip += 1;
    }
    heard.silence_ms = Math.round(longest * 5);
    heard.clip = clip;
    const flags = [];
    if (heard.dip !== null && heard.dip > HEARD_DIP) flags.push("dip");
    if (heard.bump !== null && heard.bump > HEARD_BUMP) flags.push("bump");
    if (heard.step !== null && Math.abs(heard.step) > HEARD_STEP) flags.push("swap-step");
    if (Math.max(heard.clickA || 0, heard.clickB || 0) > HEARD_CLICK) flags.push("click");
    if (heard.silence_ms >= HEARD_SILENCE * 1000) flags.push("silence");
    if (clip >= CLIP_WINDOWS) flags.push("clip");
    rec.heard = { ...heard, flags };
    if (typeof journal === "function") journal("mix:heard", { ...base, flags, heard }, rec.to);
    if (flags.length) {
        playerEvent("mix-bad", `${rec.case}: ${flags.join(" ")}; провал ${heard.dip} дБ, всплеск ${heard.bump} дБ,`
            + ` скачок на B ${heard.step} дБ, щелчки ${heard.clickA}/${heard.clickB} дБ, тишина ${heard.silence_ms} мс`);
    }
}

/* Пока трек играет: тишина посреди него и перегруз. Края трека (первые и
 * последние 2 с) не в счёт — там тихо по самой записи; переход меряет mixHeard. */
function meterWatch(chunk, sr) {
    const a = player.audio;
    const track = player.queue[player.index];
    /* Измеритель слышит звук после ползунка: без звука или почти на нуле
     * тишина на выходе — не сбой. */
    const audible = !player.muted && player.userVolume >= QUIET_VOLUME;
    const playing = track && audible && mix.nodes.has(a) && !a.paused && !a.seeking && !player.switching && !mix.run;
    const clip = meter.clip;
    if (clip && clip.generation !== player.generation) {
        if (clip.n >= CLIP_WINDOWS && typeof journal === "function") journal("sound:clip", { windows: clip.n, first_at: clip.at }, clip.path);
        meter.clip = null;
    }
    if (!playing) { meter.silent = null; return; }
    const t = a.currentTime;
    const edge = t < 2 || (Number.isFinite(a.duration) && a.duration - t < 2);
    let loud = false;
    let peaks = 0;
    for (let j = 0; j < chunk.p.length; j++) {
        if (chunk.p[j] >= SILENT_POWER) loud = true;
        if (chunk.pk[j] >= CLIP_PEAK) peaks += 1;
    }
    if (peaks) {
        if (!meter.clip) meter.clip = { generation: player.generation, path: track.path, n: 0, at: +t.toFixed(1) };
        meter.clip.n += peaks;
    }
    const s = meter.silent;
    if (!loud && !edge) {
        if (!s || s.generation !== player.generation) {
            meter.silent = { generation: player.generation, from: chunk.frame, at: +t.toFixed(1), path: track.path, waiting: a.readyState < 3, told: false };
        } else {
            if (a.readyState < 3) s.waiting = true;
            const long = (chunk.frame - s.from) / sr;
            if (long >= SILENCE_REPORT && !s.told) {
                s.told = true;
                if (typeof journal === "function") journal("sound:silence", { at: s.at, waiting: s.waiting, ctx: mix.ctx.state }, s.path);
            }
        }
    } else if (s) {
        if (s.told && typeof journal === "function") {
            journal("sound:silence-end", { at: s.at, ms: Math.round((chunk.frame - s.from) / sr * 1000), waiting: s.waiting }, s.path);
        }
        meter.silent = null;
    }
}

/* Пауза или перемотка, пока переход ещё меряется: громкость после этого — уже
 * не о переходе (mixHeard запишет «прервано»). */
function mixTouchLast() {
    const last = mix.history[mix.history.length - 1];
    if (last && !last.heard && Date.now() - last.when < (HEARD_AFTER + 8) * 1000) last.touched = true;
}

/* Пропуск вскоре после перехода — косвенный знак, что переход не понравился. */
function mixNoteSkip(why) {
    const last = mix.history[mix.history.length - 1];
    const track = player.queue[player.index];
    if (!last || !track || track.path !== last.to || Date.now() - last.when > 20000 || last.skipped) return;
    last.skipped = true;
    last.touched = true;
    if (typeof journal === "function") {
        journal("mix:skipped-after", { after_s: +((Date.now() - last.when) / 1000).toFixed(1), why, case: last.case, key: last.key.slice(0, 12), from: last.from }, last.to);
    }
}

/* Был ли переход «как диджей» только что и о нём ли «плохо». */
function recentTransition() {
    const last = mix.history[mix.history.length - 1];
    const track = player.queue[player.index];
    if (!last || Date.now() - last.when > MARK_RECENT_MS) return null;
    return track && track.path === last.to ? last : null;
}

function soundMarkLabel() {
    return recentTransition() ? "Переход звучал плохо" : "Звук плохой — отметить";
}

/* Громкость на выходе за последние seconds с (дБ, целые, шаг 0,25 с). */
function meterRecent(seconds) {
    if (!meter.node || !mix.ctx || !meter.chunks.length) return null;
    const last = meter.chunks[meter.chunks.length - 1];
    const sr = mix.ctx.sampleRate;
    const end = (last.frame + last.win * last.p.length) / sr;
    const w = meterWindows(end - seconds, end);
    return meterLevels(w, end - seconds, end, 0.25, 0.25).map(v => v === null ? null : Math.round(v));
}

/* «Звучит плохо»: отметка человека — главная мерка того, что замер не
 * ловит («каша», «не в такт»). Переход в течение минуты — о нём, иначе о
 * треке и месте в нём. Сразу в журнал, без ожидания пачки. */
function markBadSound(how = "menu") {
    const track = player.queue[player.index];
    if (!track) return;
    const last = recentTransition();
    const at = +(player.audio.currentTime || 0).toFixed(1);
    const detail = { how, kind: last ? "transition" : "track", at, dj: Boolean(player.djMode),
        fade: player.fadeSeconds, meter: Boolean(meter.node) };
    if (last) {
        last.touched = true;
        Object.assign(detail, { from: last.from, to: last.to, key: last.key, case: last.case,
            ago_s: +((Date.now() - last.when) / 1000).toFixed(1), docked: last.docked,
            delta_ms: last.delta === null ? null : meterRound(last.delta * 1000, 2),
            predicted: last.predicted ? last.predicted.flags || [] : null, heard: last.heard });
    }
    const levels = meterRecent(30);
    if (levels) detail.levels = levels;
    if (typeof journal === "function") { journal("sound:bad", detail, track.path); journalFlush(); }
    const name = (path) => (path.split("/").pop() || path).replace(/\.[^.]+$/, "");
    playerEvent("sound-bad", last ? `переход ${name(last.from)} → ${name(last.to)}` : `трек, ${at} с`);
    setPlayerNote(last ? "Отмечено: переход звучал плохо — записано в журнал"
        : "Отмечено: звук плохой — записано в журнал");
}
