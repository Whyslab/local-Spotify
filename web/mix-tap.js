/* «Слух» перехода «как диджей» (mix.js): узел Web Audio, который копирует
 * проходящий через него звук в главный поток — кусками по 1024 кадра, с
 * номером первого кадра на часах AudioContext. По этому номеру mix.js знает,
 * в какой момент прозвучал каждый отсчёт. Пока не попросили, молчит. */
class MixTap extends AudioWorkletProcessor {
    constructor() {
        super();
        this.on = false;
        this.buf = new Float32Array(1024);
        this.fill = 0;
        this.first = 0;
        this.port.onmessage = (event) => {
            this.on = event.data === true;
            this.fill = 0;
        };
    }

    process(inputs) {
        if (!this.on) return true;
        const input = inputs[0];
        const n = input.length ? input[0].length : 128;
        if (this.fill === 0) this.first = currentFrame;
        for (let i = 0; i < n; i++) {
            let sum = 0;
            for (let c = 0; c < input.length; c++) sum += input[c][i];
            this.buf[this.fill + i] = input.length ? sum / input.length : 0;
        }
        this.fill += n;
        if (this.fill >= this.buf.length) {
            this.port.postMessage({ frame: this.first, data: this.buf.slice(0, this.fill) });
            this.fill = 0;
        }
        return true;
    }
}

registerProcessor("mix-tap", MixTap);

/* «Уши на выходе» (mix.js, раздел «Что прозвучало»): к нему подключены все
 * звучащие узлы — элементы треков и связка, — то есть он слышит то же, что
 * уходит в динамик. Звук через него никуда не идёт (выход — в заглушку).
 * Каждые 5 мс: средняя мощность (по каналам), мощность разности соседних
 * отсчётов (верх спектра: по ней видны щелчки) и пик. Шлёт по 50 окон
 * (0,25 с) с кадром часов первого окна: четыре сообщения в секунду, чтобы
 * не будить страницу чаще (айфон в кармане). Работает, пока жив контекст. */
class SoundMeter extends AudioWorkletProcessor {
    constructor() {
        super();
        this.win = Math.max(1, Math.round(sampleRate * 0.005));
        this.per = 50;
        this.p = new Float32Array(this.per);
        this.h = new Float32Array(this.per);
        this.pk = new Float32Array(this.per);
        this.k = 0;          // окно в пачке
        this.n = 0;          // отсчётов в окне
        this.sp = 0;
        this.sh = 0;
        this.peak = 0;
        this.prev = 0;
        this.first = -1;     // кадр первого окна пачки
    }

    process(inputs) {
        const input = inputs[0];
        const ch = input.length;
        const len = ch ? input[0].length : 128;
        for (let i = 0; i < len; i++) {
            if (this.first < 0) this.first = currentFrame + i;
            let sum = 0;
            let power = 0;
            let peak = 0;
            for (let c = 0; c < ch; c++) {
                const v = input[c][i];
                sum += v;
                power += v * v;
                const a = v < 0 ? -v : v;
                if (a > peak) peak = a;
            }
            const mono = ch ? sum / ch : 0;
            const d = mono - this.prev;
            this.prev = mono;
            this.sp += ch ? power / ch : 0;
            this.sh += d * d;
            if (peak > this.peak) this.peak = peak;
            if (++this.n >= this.win) {
                this.p[this.k] = this.sp / this.n;
                this.h[this.k] = this.sh / this.n;
                this.pk[this.k] = this.peak;
                this.n = 0;
                this.sp = 0;
                this.sh = 0;
                this.peak = 0;
                if (++this.k >= this.per) {
                    this.port.postMessage({ frame: this.first, win: this.win, p: this.p.slice(), h: this.h.slice(), pk: this.pk.slice() });
                    this.k = 0;
                    this.first = -1;
                }
            }
        }
        return true;
    }
}

registerProcessor("sound-meter", SoundMeter);
