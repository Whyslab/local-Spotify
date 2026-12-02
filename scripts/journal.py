"""Журнал всех действий (adder/journal.py) — читать по времени и по словам.

Только читает. Каждая строка: время, источник (ui — страница, http — запрос,
log — сообщение службы), устройство, действие, трек и подробности.

    .venv/bin/python scripts/journal.py --since "2026-12-01 20:00" --until "2026-12-01 23:00"
    .venv/bin/python scripts/journal.py --last 30m                 # последние полчаса
    .venv/bin/python scripts/journal.py --last 2h --src ui         # только нажатия и плеер
    .venv/bin/python scripts/journal.py --last 1d --grep player:   # смысловые события плеера
    .venv/bin/python scripts/journal.py --last 1d --track "SALUT"  # всё о треке
    .venv/bin/python scripts/journal.py --last 1d --slow 1000      # запросы дольше секунды
    .venv/bin/python scripts/journal.py --summary --last 1d        # сводка: что и сколько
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
# Управляющие символы (названия с YouTube бывают любыми) — не в терминал.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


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


def _short(detail: str | None, width: int) -> str:
    if not detail:
        return ""
    try:
        value = json.loads(detail)
        if isinstance(value, dict):
            detail = " ".join(f"{k}={v}" for k, v in value.items())
    except ValueError:
        pass
    detail = _CONTROL.sub("?", detail)
    return detail if len(detail) <= width else detail[: width - 1] + "…"


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--since", type=_moment, help="с какого времени (ГГГГ-ММ-ДД ЧЧ:ММ)")
    parser.add_argument("--until", type=_moment, help="до какого времени")
    parser.add_argument("--last", type=_span, help="за последние 30m / 2h / 1d")
    parser.add_argument("--src", default="", help="ui,http,log — через запятую")
    parser.add_argument("--grep", default="", help="слово в действии или подробностях")
    parser.add_argument("--track", default="", help="часть пути трека")
    parser.add_argument("--device", default="", help="начало id устройства")
    parser.add_argument("--slow", type=float, help="только запросы дольше стольких мс")
    parser.add_argument("--no-heartbeat", action="store_true", help="без PUT /api/now (раз в 10 с)")
    parser.add_argument("--limit", type=int, default=5000)
    parser.add_argument("--width", type=int, default=160, help="ширина подробностей")
    parser.add_argument("--summary", action="store_true", help="сводка вместо строк")
    args = parser.parse_args()

    if not args.db.exists():
        print(f"Журнала нет: {args.db}", file=sys.stderr)
        return 1
    since = args.since
    if args.last:
        since = time.time() - args.last
    where, params = [], []
    if since is not None:
        where.append("ts >= ?")
        params.append(since)
    if args.until is not None:
        where.append("ts <= ?")
        params.append(args.until)
    sources = [s for s in args.src.split(",") if s]
    if sources:
        where.append(f"src IN ({','.join('?' * len(sources))})")
        params.extend(sources)
    if args.grep:
        where.append("(action LIKE ? OR detail LIKE ?)")
        params.extend([f"%{args.grep}%"] * 2)
    if args.track:
        where.append("(track LIKE ? OR detail LIKE ?)")
        params.extend([f"%{args.track}%"] * 2)
    if args.device:
        where.append("device LIKE ?")
        params.append(args.device + "%")
    if args.slow is not None:
        where.append("src = 'http' AND ms >= ?")
        params.append(args.slow)
    if args.no_heartbeat:
        where.append("action != 'PUT /api/now'")
    sql = "SELECT * FROM events" + (" WHERE " + " AND ".join(where) if where else "")
    # Свежее важнее: при обрезке по --limit теряется самое старое.
    sql += " ORDER BY ts DESC, id DESC LIMIT ?"
    params.append(args.limit)

    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(sql, params).fetchall()[::-1]
    finally:
        con.close()
    if len(rows) >= args.limit:
        print(
            f"Показаны последние {args.limit} событий — раньше есть ещё (--limit)", file=sys.stderr
        )

    if args.summary:
        counts = Counter((r["src"], r["action"]) for r in rows)
        errors = sum(
            1
            for r in rows
            if (r["level"] or "") in ("WARNING", "ERROR") or (r["status"] or 0) >= 500
        )
        print(f"Событий: {len(rows)}, предупреждений и ошибок: {errors}")
        for (src, action), n in counts.most_common(60):
            print(f"{n:7d}  {src:4s}  {action}")
        return 0

    devices: dict[str, str] = {}
    for r in rows:
        stamp = datetime.fromtimestamp(r["ts"]).strftime("%m-%d %H:%M:%S.%f")[:-3]
        device = r["device"] or ""
        if device:
            devices.setdefault(device, f"d{len(devices) + 1}")
        extra = ""
        if r["src"] == "http":
            extra = f" {r['status']} {r['ms']:.0f}мс" if r["ms"] is not None else f" {r['status']}"
        elif r["level"]:
            extra = f" {r['level']}"
        track = f" [{_CONTROL.sub('?', r['track'])}]" if r["track"] else ""
        print(
            f"{stamp} {r['src']:4s} {devices.get(device, '--'):3s} {r['action']}{extra}{track}"
            f" {_short(r['detail'], args.width)}".rstrip()
        )
    if devices:
        print("Устройства: " + ", ".join(f"{v}={k}" for k, v in devices.items()), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
