"""Отчёт о звуке по журналу (adder/journal.db): переходы «как диджей» и звук треков.

Только читает. Собирает в одно то, что пишут плеер (web/mix.js) и служба
(adder/transitions.py):

- оценка каждой сведённой связки — служба, мерки аудита переходов
  («Transition … problems: …»);
- как переход прозвучал у плеера (mix:heard: провал, всплеск, скачок на
  замене, щелчки, тишина, перегруз) и чем кончился (встал, не встал, отменён);
- тихие отказы: связки нет (mix:none, mix:prep-error), окно прошло
  (mix:missed), трек без графа Web Audio (mix:no-graph), пары нет (mix:no-pair);
- отметки «звучит плохо» (sound:bad, меню «⋯» плеера или клавиша B) и
  «дальше» вскоре после перехода (mix:skipped-after);
- звук треков: тишина и перегруз посреди трека (sound:silence, sound:clip),
  ожидание данных посреди трека (audio:waiting), трек не грузился
  (player:load-stuck).

    .venv/bin/python scripts/sound_report.py --last 1d
    .venv/bin/python scripts/sound_report.py --since "2026-12-14 20:00" --all
    .venv/bin/python scripts/sound_report.py --last 7d --json > /tmp/sound.json

Связку плохого перехода можно свести заново и разобрать на стенде переходов
(пара — пути A и B из отчёта): сведение повторяемо, пока файлы не менялись.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "adder" / "journal.db"
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}

UI_ACTIONS = (
    "mix:start",
    "mix:adopt",
    "mix:cancel",
    "mix:heard",
    "mix:none",
    "mix:prep-error",
    "mix:missed",
    "mix:no-graph",
    "mix:no-pair",
    "mix:no-worklet",
    "mix:attach-failed",
    "mix:skipped-after",
    "sound:bad",
    "sound:silence",
    "sound:silence-end",
    "sound:clip",
    "sound:meter-failed",
    "audio:waiting",
    "audio:stalled",
    "player:load-stuck",
)
_RENDERED = re.compile(
    r"Transition (?P<a>.+?) → (?P<b>.+?): (?P<case>\S+) in [\d.]+ s; "
    r"(?:problems: (?P<flags>[^(]+?)|clean|not measured[^(]*) \((?P<numbers>[^)]*)\)"
    r" key (?P<key>[0-9a-f]{12})"
)
_NOT_MADE = re.compile(r"Transition not made: (?P<why>.+)")


def _moment(text: str) -> float:
    text = text.strip()
    if re.fullmatch(r"\d+(\.\d+)?", text):
        return float(text)
    return datetime.fromisoformat(text.replace("T", " ")).timestamp()


def _span(text: str) -> float:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd])", text.strip())
    if not match:
        raise argparse.ArgumentTypeError("например 30m, 2h, 1d")
    return float(match[1]) * _UNITS[match[2]]


def _detail(row: dict) -> dict:
    raw = row.get("detail")
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {"text": raw}
    return value if isinstance(value, dict) else {"value": value}


def _name(path: str | None) -> str:
    if not path:
        return "?"
    return Path(path).stem


def load(db: Path, since: float | None, until: float | None) -> list[dict]:
    marks = ",".join("?" * len(UI_ACTIONS))
    where = [
        f"((src = 'ui' AND action IN ({marks})) OR (src = 'log' AND action = 'adder.transitions'))"
    ]
    params: list = list(UI_ACTIONS)
    if since is not None:
        where.append("ts >= ?")
        params.append(since)
    if until is not None:
        where.append("ts <= ?")
        params.append(until)
    sql = "SELECT * FROM events WHERE " + " AND ".join(where) + " ORDER BY ts, id"
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, params).fetchall()]
    finally:
        con.close()


def collect(rows: list[dict]) -> dict:
    """Строки журнала → переходы (с тем, что о каждом известно), отказы и звук треков."""
    transitions: list[dict] = []
    rendered: dict[str, dict] = {}  # ключ связки (12 знаков) → оценка службы
    rendered_by_pair: dict[tuple[str, str], dict] = {}
    refusals: Counter = Counter()
    not_made: Counter = Counter()
    marks: list[dict] = []
    tracks: dict[str, Counter] = {}
    silences: list[dict] = []

    def find(
        frm: str | None = None,
        to: str | None = None,
        *,
        running: bool = False,
        unheard: bool = False,
    ) -> dict | None:
        """Последний переход с такой парой (running — ещё не кончился)."""
        for t in reversed(transitions):
            if frm is not None and t["from"] != frm:
                continue
            if to is not None and t["to"] != to:
                continue
            if running and t["outcome"] != "не кончился":
                continue
            if unheard and "heard" in t:
                continue
            return t
        return None

    for row in rows:
        action, path, d = row["action"], row.get("track") or "", _detail(row)
        if row["src"] == "log":
            text = row.get("detail") or ""
            m = _RENDERED.search(text)
            if m:
                q = {
                    "case": m["case"],
                    "flags": (m["flags"] or "").split(),
                    "numbers": m["numbers"],
                    "level": row.get("level"),
                }
                rendered[m["key"]] = q
                rendered_by_pair[(m["a"], m["b"])] = q
            elif (n := _NOT_MADE.search(text)) is not None:
                not_made[n["why"][:80]] += 1
            continue
        if action == "mix:start":
            transitions.append(
                {
                    "ts": row["ts"],
                    "from": path,
                    "to": d.get("to", ""),
                    "case": d.get("case"),
                    "outcome": "не кончился",
                    "device": row.get("device"),
                }
            )
        elif action == "mix:adopt":
            t = find(to=path, running=True)
            if t:
                t["outcome"] = "встал" if d.get("docked") else "встал не точно"
                if d.get("delta") is not None:
                    t["delta_ms"] = round(float(d["delta"]) * 1000, 2)
        elif action == "mix:cancel":
            t = find(frm=path, running=True)
            if t:
                t["outcome"] = "отменён: " + str(d.get("reason", "?"))
        elif action == "mix:heard":
            t = find(d.get("from"), path, unheard=True)
            if t:
                t["heard"] = d.get("heard") or {}
                t["heard_flags"] = d.get("flags") or []
                t["interrupted"] = bool(d.get("interrupted"))
                t["why"] = d.get("why") or "причина не записана"
                t["key"] = d.get("key") or ""
                if d.get("predicted"):
                    t["predicted_flags"] = d["predicted"].get("flags") or []
        elif action == "mix:skipped-after":
            t = find(d.get("from"), path)
            if t:
                t["skipped_after_s"] = d.get("after_s")
        elif action == "sound:bad":
            mark = {
                "ts": row["ts"],
                "kind": d.get("kind"),
                "track": path,
                "at": d.get("at"),
                "how": d.get("how"),
                "dj": d.get("dj"),
            }
            if d.get("kind") == "transition":
                t = find(d.get("from"), d.get("to"))
                if t:
                    t["marked_bad"] = True
                mark["from"], mark["to"] = d.get("from"), d.get("to")
            marks.append(mark)
        elif action in (
            "mix:none",
            "mix:prep-error",
            "mix:missed",
            "mix:no-graph",
            "mix:no-pair",
            "mix:no-worklet",
            "mix:attach-failed",
            "sound:meter-failed",
        ):
            why = d.get("reason") or d.get("why") or d.get("message") or ""
            refusals[f"{action} {why}".strip()] += 1
        elif action in ("sound:silence", "sound:clip", "player:load-stuck", "audio:stalled"):
            tracks.setdefault(path, Counter())[action] += 1
            if action == "sound:silence":
                silences.append(
                    {"ts": row["ts"], "track": path, "at": d.get("at"), "waiting": d.get("waiting")}
                )
        elif action == "sound:silence-end":
            for s in reversed(silences):
                if s["track"] == path and s["at"] == d.get("at") and "ms" not in s:
                    s["ms"] = d.get("ms")
                    break
        elif (
            action == "audio:waiting"
            and d.get("current")
            and isinstance(d.get("t"), (int, float))
            and d["t"] > 1.0
        ):
            # Ожидание данных посреди трека (не в начале, не у запасного элемента).
            tracks.setdefault(path, Counter())["audio:waiting"] += 1

    for t in transitions:
        made = rendered.get(t.get("key", "")) or rendered_by_pair.get(
            (Path(t["from"]).name, Path(t["to"]).name)
        )
        if made:
            t["rendered_flags"] = made["flags"]
            t["rendered_numbers"] = made["numbers"]
        reasons = []
        # Строка сведения бывает старше окна отчёта (связка из кэша) — тогда
        # оценка службы та, что плеер записал рядом со своим замером.
        said = t.get("rendered_flags") or t.get("predicted_flags")
        if said:
            reasons.append("служба: " + " ".join(said))
        if t.get("heard_flags"):
            reasons.append("слышно: " + " ".join(t["heard_flags"]))
        if t["outcome"] not in ("встал",):
            reasons.append(t["outcome"])
        if t.get("marked_bad"):
            reasons.append("отмечен «плохо»")
        if t.get("skipped_after_s") is not None:
            reasons.append(f"«дальше» через {t['skipped_after_s']} с")
        t["problems"] = reasons
    return {
        "transitions": transitions,
        "refusals": refusals,
        "not_made": not_made,
        "marks": marks,
        "tracks": tracks,
        "silences": silences,
    }


def _stamp(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M:%S")


def render(report: dict, show_all: bool = False) -> str:
    out: list[str] = []
    ts = report["transitions"]
    bad = [t for t in ts if t["problems"]]
    heard = [t for t in ts if "heard" in t and not t.get("interrupted")]
    outcomes = Counter(t["outcome"].split(":")[0] for t in ts)
    how = ", ".join(f"{k} {v}" for k, v in outcomes.items()) or "—"
    out.append(f"Переходов «как диджей»: {len(ts)} ({how})")
    out.append(f"  с замером звука: {len(heard)}; с проблемой (любой): {len(bad)}")
    unmeasured = Counter(t["why"] for t in ts if t.get("interrupted"))
    if unmeasured:
        out.append("  замер прерван: " + ", ".join(f"{k} {v}" for k, v in unmeasured.most_common()))
    flags = Counter(f for t in ts for f in t.get("heard_flags", []))
    if flags:
        out.append("  слышно у плеера: " + ", ".join(f"{k} {v}" for k, v in flags.most_common()))
    rflags = Counter(f for t in ts for f in t.get("rendered_flags", []))
    if rflags:
        out.append(
            "  служба при сведении: " + ", ".join(f"{k} {v}" for k, v in rflags.most_common())
        )
    if report["not_made"]:
        out.append(
            "  связка не сведена: "
            + ", ".join(f"{k} ×{v}" for k, v in report["not_made"].most_common(5))
        )
    if report["refusals"]:
        out.append("Тихие отказы (переход стал затуханием или не мерился):")
        for k, v in report["refusals"].most_common(20):
            out.append(f"  {v:5d}  {k}")
    shown = ts if show_all else bad
    if shown:
        out.append("")
        out.append("Переходы" + (" (все):" if show_all else " с проблемой:"))
    for t in shown:
        out.append(
            f"{_stamp(t['ts'])}  {_name(t['from'])} → {_name(t['to'])}"
            + f"  [{t.get('case')}]  {t['outcome']}"
            + (f", стык {t['delta_ms']} мс" if t.get("delta_ms") is not None else "")
        )
        if t["problems"]:
            out.append("    " + "; ".join(t["problems"]))
        h = t.get("heard")
        if h and not t.get("interrupted"):
            out.append(
                "    слышно: провал {dip} дБ, всплеск {bump} дБ, громкость A→B {jump} дБ,"
                " скачок на B {step} дБ, щелчки {clickA}/{clickB} дБ,"
                " тишина {silence_ms} мс, перегруз {clip}".format(
                    **{
                        k: h.get(k)
                        for k in (
                            "dip",
                            "bump",
                            "jump",
                            "step",
                            "clickA",
                            "clickB",
                            "silence_ms",
                            "clip",
                        )
                    }
                )
            )
        if t.get("rendered_numbers"):
            out.append(f"    служба: {t['rendered_numbers']}")
        if t["problems"]:
            out.append(f"    A: {t['from']}")
            out.append(f"    B: {t['to']}")
    marks = [m for m in report["marks"] if m["kind"] != "transition"]
    if marks:
        out.append("")
        out.append("Отмечено «звук плохой» (трек):")
        for m in marks:
            where = f"{_name(m['track'])} на {m['at']} с  ({m['how']}, диджей: {m['dj']})"
            out.append(f"{_stamp(m['ts'])}  {where}  {m['track']}")
    if report["silences"]:
        out.append("")
        out.append("Тишина посреди трека:")
        for s in report["silences"]:
            ms = f"{s['ms']} мс" if s.get("ms") is not None else "до конца замера"
            out.append(
                f"{_stamp(s['ts'])}  {_name(s['track'])} на {s['at']} с, {ms}"
                + (" (ждал данных)" if s.get("waiting") else "")
            )
    noisy = sorted(report["tracks"].items(), key=lambda kv: -sum(kv[1].values()))
    if noisy:
        out.append("")
        out.append("Треки со сбоями звука (тишина, перегруз, ожидание данных, не грузился):")
        for path, c in noisy[:20]:
            out.append(f"  {', '.join(f'{k} {v}' for k, v in c.items())}  {path}")
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--since", type=_moment, help="с какого времени (ГГГГ-ММ-ДД ЧЧ:ММ)")
    parser.add_argument("--until", type=_moment, help="до какого времени")
    parser.add_argument("--last", type=_span, help="за последние 30m / 2h / 1d (по умолчанию 1d)")
    parser.add_argument("--all", action="store_true", help="все переходы, не только с проблемой")
    parser.add_argument("--json", action="store_true", help="всё собранное — JSON")
    args = parser.parse_args()
    if not args.db.exists():
        print(f"Журнала нет: {args.db}", file=sys.stderr)
        return 1
    since = args.since
    if args.last or since is None:
        since = time.time() - (args.last or 86400)
    report = collect(load(args.db, since, args.until))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1, default=dict))
    else:
        print(render(report, args.all))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
