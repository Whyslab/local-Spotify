/* ---------------- Поправка под наушники ----------------
 *
 * У каждых наушников свой неровный звук: одни частоты они играют громче, чем
 * записано, другие тише. Здесь — обратная кривая: десяток фильтров на выходе
 * графа Web Audio (mix.js), через который идут и треки, и связка «как диджей».
 * Файлы не меняются, выбор — у каждого устройства свой (localStorage).
 *
 * Откуда числа:
 *   g435     — Logitech G435 Lightspeed: AutoEq по замеру RTINGS (стенд HMS
 *              II.3), отклонение от целевой кривой 1,9 → 0,5 дБ.
 *   airpods5 — AirPods 5: замеры unheardlab (sai.squig.link, GRAS 43AG-4, пять
 *              режимов и посадок) против четырёх целевых кривых, 300 Гц–12 кГц:
 *              2,1 → 1,45 дБ, и ни в одном из двадцати сочетаний не хуже. Бас
 *              не тронут: замеры о нём спорят, а AirPods сами меняют его по
 *              громкости и посадке (Adaptive EQ).
 *
 * Запас. Обычно кривую целиком опускают на её высший подъём (у G435 — на 7 дБ),
 * и музыка становится заметно тише. Здесь этого нет: треки и так приглушены
 * ReplayGain. Замер 19.12.2026 — 400 случайных треков фонотеки вместе с «Ровной
 * громкостью»: за предел вышли два, на 0,9 дБ и меньше. Такие пики мягко
 * прижимает WaveShaper: ниже EQ_KNEE он не меняет ничего, задержки у него нет.
 */
const EQ_KEY = "headphoneEq";
const EQ_PROFILES = {
    g435: {
        name: "Logitech G435",
        filters: [
            ["lowshelf", 105, 10.1], ["peaking", 60, -8.8, 0.53], ["peaking", 686, 4.4, 2.14],
            ["peaking", 2988, -8.7, 2.04], ["peaking", 3994, 5.9, 1.27], ["highshelf", 10000, -1.2],
            ["peaking", 307, -0.6, 1.97], ["peaking", 1718, 1.2, 3.52], ["peaking", 2176, -1.1, 6],
            ["peaking", 161, 0.5, 2.91],
        ],
    },
    airpods5: {
        name: "AirPods 5",
        filters: [["peaking", 2450, 3, 0.9], ["highshelf", 10000, 2]],
    },
};
const EQ_KNEE = 0.9;     // доля полной шкалы, выше которой пики прижимаются
const EQ_RANGE = 4;      // во столько раз пик может превысить шкалу до прижатия
const EQ_SWITCH = 0.04;  // с: перекат со старой кривой на новую

/* Пока человек не выбрал сам: айфон — AirPods 5, компьютер — G435 (решение
 * владельца 19.12.2026). Остальные устройства — без поправки. */
function eqDefault(ua = navigator.userAgent) {
    if (/iPhone/.test(ua)) return "airpods5";
    if (/Android|iPad/.test(ua)) return "off";
    return /Linux|Windows/.test(ua) ? "g435" : "off";
}

function eqChoice() {
    let stored = null;
    try { stored = localStorage.getItem(EQ_KEY); } catch (e) { /* приватное окно */ }
    if (stored === "off" || Object.hasOwn(EQ_PROFILES, stored || "")) return stored;
    return eqDefault();
}

const eq = { choice: eqChoice(), branch: null, since: 0 };

function eqActive() {
    return eq.choice !== "off";
}

let eqCurve = null;
function eqLimitCurve() {
    if (eqCurve) return eqCurve;
    const n = 8193;
    eqCurve = new Float32Array(n);
    for (let i = 0; i < n; i++) {
        const x = (i / (n - 1) * 2 - 1) * EQ_RANGE;
        const over = Math.abs(x) - EQ_KNEE;
        const room = 1 - EQ_KNEE;
        eqCurve[i] = over <= 0 ? x : Math.sign(x) * (EQ_KNEE + room * Math.tanh(over / room));
    }
    return eqCurve;
}

/* Ветка от общего выхода графа до динамиков: {gain — вход, nodes}. */
function eqBranch(ctx, choice) {
    const gain = ctx.createGain();
    const nodes = [gain];
    const profile = EQ_PROFILES[choice];
    if (profile) {
        for (const [type, frequency, boost, q] of profile.filters) {
            const f = ctx.createBiquadFilter();
            f.type = type;
            f.frequency.value = frequency;
            f.gain.value = boost;
            if (q) f.Q.value = q;  // у полок Web Audio Q не слушает: там всегда 0,707
            nodes.push(f);
        }
        const pre = ctx.createGain();
        pre.gain.value = 1 / EQ_RANGE;  // вход кривой — от −1 до 1
        const limit = ctx.createWaveShaper();
        limit.curve = eqLimitCurve();
        nodes.push(pre, limit);
    }
    nodes.reduce((from, to) => from.connect(to)).connect(ctx.destination);
    return { gain, nodes, choice };
}

/* Поставить выбранную кривую на выход графа; звучит — без щелчка. */
function eqApply(ctx, out) {
    const old = eq.branch;
    if (old && old.choice === eq.choice) return;
    const fresh = eqBranch(ctx, eq.choice);
    const now = ctx.currentTime;
    if (old) {
        fresh.gain.gain.setValueAtTime(0, now);
        fresh.gain.gain.linearRampToValueAtTime(1, now + EQ_SWITCH);
        /* Прежняя ветка сама могла ещё нарастать: выбор листают стрелками. */
        const reached = eq.since ? Math.min(1, (now - eq.since) / EQ_SWITCH) : 1;
        old.gain.gain.cancelScheduledValues(now);
        old.gain.gain.setValueAtTime(reached, now);
        old.gain.gain.linearRampToValueAtTime(0, now + EQ_SWITCH);
        setTimeout(() => {
            try { out.disconnect(old.gain); } catch (e) { /* уже отключена */ }
            for (const node of old.nodes) node.disconnect();
        }, EQ_SWITCH * 1000 + 200);
    }
    out.connect(fresh.gain);
    eq.branch = fresh;
    eq.since = old ? now : 0;
}

function setHeadphoneEq(choice) {
    eq.choice = Object.hasOwn(EQ_PROFILES, choice) ? choice : "off";
    try { localStorage.setItem(EQ_KEY, eq.choice); } catch (e) { /* приватное окно */ }
    if (typeof journal === "function") journal("sound:eq", { eq: eq.choice });
    if (typeof mixEqChanged === "function") mixEqChanged();
}

/* Подписи выбора — в меню «⋯» плеера и в «Настройках» одни и те же. */
const EQ_LABELS = { off: "без поправки", g435: "G435", airpods5: "AirPods 5" };

/* Поправка возможна там, где странице подчиняется звук. */
function eqAvailable() {
    return Boolean(player.volumeAdjustable && typeof AudioContext === "function"
        && typeof AudioWorkletNode === "function");
}

/* Строка в «Настройки» → «Звук». */
function renderHeadphoneEq() {
    const row = document.getElementById("headphoneEqRow");
    const select = document.getElementById("headphoneEq");
    if (!row || !select) return;
    row.hidden = !eqAvailable();
    select.value = eq.choice;
}
renderHeadphoneEq();
