"""Проверка «слышно ли слово» — пункт 2 ревью 20.12.2026.

Ночной скрипт scripts/ear_check.py берёт из синхронного текста песни слова
про наркотики и спрашивает модель распознавания речи, слышно ли каждое там,
где оно должно звучать. Не слышно, а соседние слова слышно — трек попадает в
поиск чистой записи (repair.queue_flagged) и виден на экране «Без цензуры». Сама
проверка ничего не меняет: файл — только по кнопке (правило 20.12).

Здесь всё, кроме модели: какие треки ждут проверки, что считать
«заглушено», запись итогов и список. Модель живёт только в скрипте: служба
не держит 1,2 ГБ памяти, а тесты идут без неё.

Почему только слова про наркотики и только русские строки: на 20 треках с
известным ответом нашлись 12 из 12 заглушённых слов про наркотики при 2
ложных из 38, а мат — 2 из 5; английские песни модель, слушающая по-русски,
путает.
"""

from __future__ import annotations

import difflib
import json
import re
import time
from pathlib import Path

from . import config, db, library, lyrics
from .censor_words import drug_hits

# Пороги подобраны 20.12 на тех же 20 треках (поэтому в жизни будет хуже).
P_LIMIT = -3.4  # средняя log-вероятность слова в записи
GAP_LIMIT = 1.0  # насколько слово «вероятнее», чем то же слово на тишине
CONTEXT_MIN = 0.5  # доля соседних слов строки, услышанных свободным распознаванием
HEARD_MAX = 0.6  # сходство самого слова с лучшим из услышанных
# Окно модели — 30 с: строки собираются в куски не длиннее этого.
GROUP_SECONDS = 26.0
LONG_LINE = 12.0
# Текст размечен по записи другой длины — времена строк уедут мимо слов.
DURATION_SLACK = 3.0
# Последней строке времени конца нет — берём столько.
LAST_LINE = 6.0

# Состояния ear_checks.state
CLEAN = "clean"
FLAGGED = "flagged"
FAILED = "failed"
ASKED = "asked"  # служба просит проверить вне очереди (новая замена)
CHECKING = "checking"  # идёт сейчас; осталось после убитого процесса — до смены файла
INTERRUPTED = "проверка дважды оборвалась на этом файле"
SKIPPED = "skipped"  # ни один кусок не удалось проверить (длинный, короткий) — до смены файла
# Решения человека ear_checks.decided
HEARD = "heard"  # «слышно» — проверка ошиблась
SENT = "sent"  # решать нечего: трек ушёл в поиск чистой записи (repair.queue_flagged)


def _letters(line: str) -> tuple[int, int]:
    low = line.lower()
    return len(re.findall("[а-яё]", low)), len(re.findall("[a-z]", low))


def russian(line: str) -> bool:
    cyr, lat = _letters(line)
    return cyr > lat


def clean_word(word: str) -> str:
    # Первое слово целиком: у «кодеине（町の» скобка японская, strip её не знал.
    found = re.search(r"\w[\w'’*-]*", word)
    return found[0].rstrip("-'’") if found else ""


def suspect_words(line: str) -> list[str]:
    """Слова строки, которые проверяем: про наркотики, строка — русская."""
    if not russian(line):
        return []
    return [w for w in re.findall(r"\S+", line) if drug_hits(clean_word(w))]


def suspects_in(item: dict) -> list[str]:
    """То же для строки из кэша. Время, угаданное между соседями
    (lyrics_timing), — не опора: слова там может не быть и без заглушки."""
    return [] if item.get("guess") else suspect_words(item["line"])


def line_end(synced: list[dict], k: int) -> float:
    return float(synced[k + 1]["at"]) if k + 1 < len(synced) else float(synced[k]["at"]) + LAST_LINE


def groups(synced: list[dict]) -> list[list[int]]:
    """Номера строк кусками на один проход модели — только куски, где есть что проверять."""
    out: list[list[int]] = []
    i = 0
    while i < len(synced):
        j = i
        start = float(synced[i]["at"])
        while (
            j + 1 < len(synced)
            and line_end(synced, j + 1) - start <= GROUP_SECONDS
            and line_end(synced, j) - float(synced[j]["at"]) < LONG_LINE
        ):
            j += 1
        group = list(range(i, j + 1))
        i = j + 1
        if any(suspects_in(synced[k]) for k in group):
            out.append(group)
    return out


def synced_for(rel: str, duration: float | None) -> list[dict]:
    """Синхронный текст из кэша, без сети; [] — проверять нечем."""
    try:
        cached = json.loads(lyrics._key(rel).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(cached, dict) or not cached.get("found"):
        return []
    lines = [
        item
        for item in cached.get("synced") or []
        if isinstance(item, dict) and str(item.get("line", "")).strip()
    ]
    matched = (cached.get("matched") or {}).get("duration")
    if lines and matched and duration and abs(float(matched) - float(duration)) > DURATION_SLACK:
        return []
    return lines


def muted(word: dict) -> bool:
    """Первый проход: модель не слышит слово там, где оно должно быть."""
    return word["p"] < P_LIMIT and word["p"] - word["lm"] < GAP_LIMIT


def strongly_muted(word: dict) -> bool:
    """Второй проход подтвердил: соседние слова слышно, само слово — нет."""
    return (
        muted(word)
        and word.get("context", 0.0) >= CONTEXT_MIN
        and word.get("heard", 1.0) < HEARD_MAX
    )


def _tokens(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower().replace("ё", "е"))


def context_and_heard(line: str, word: str, heard_text: str) -> dict:
    """Сколько соседних слов строки услышано и насколько похоже само слово."""
    heard = _tokens(heard_text)
    target = _tokens(word)
    others = [w for w in _tokens(line) if w not in target and len(w) > 2]

    def near(w: str) -> float:
        return max((difflib.SequenceMatcher(None, w, h).ratio() for h in heard), default=0.0)

    context = sum(near(w) > 0.7 for w in others) / max(1, len(others))
    return {
        "context": round(context, 2),
        "heard": round(max((near(w) for w in target), default=0.0), 2),
    }


def stamp(path: Path) -> str:
    st = path.stat()
    return f"{st.st_size}:{int(st.st_mtime)}"


def due(first: set[str] | None = None) -> list[dict]:
    """Треки, которые ждут проверки, — первыми то, что просила служба.

    ``first=set()`` — только просьбы службы (запуск после замены по ссылке).

    Без записи в ear_checks: файл, которому нечего проверять, сегодня и завтра
    одинаково дёшево пропустить (чтение кэша текстов).
    """
    known = {r["path"]: r for r in db.db_query("SELECT path, stamp, state, error FROM ear_checks")}
    only_asked = first is not None and not first
    asked: list[dict] = []
    later: list[dict] = []
    for row in library.library_index():
        rel = row["path"]
        try:
            now = stamp(config.LIBRARY / rel)
        except OSError:
            continue
        seen = known.get(rel)
        # Прерванную проверку (перезагрузка, предел службы) — ещё раз, но один:
        # второй обрыв на том же файле — это он виноват (рецензия 21.12).
        once_more = seen and seen["state"] == CHECKING and not seen["error"]
        if seen and seen["stamp"] == now and seen["state"] != ASKED and not once_more:
            continue
        synced = synced_for(rel, row.get("duration"))
        if not groups(synced):
            if seen and seen["state"] == ASKED:
                # Просили, а проверять нечем: текст новой записи ещё едет (поток
                # текстов стартует после замены). Без строки — ночь спросит снова.
                db.db_exec("DELETE FROM ear_checks WHERE path = ? AND state = ?", (rel, ASKED))
            continue
        job = {
            "path": rel,
            "file": str(config.LIBRARY / rel),
            "synced": synced,
            "stamp": now,
            "title": row.get("title") or "",
            "artist": row.get("artist") or "",
        }
        if seen and seen["state"] == ASKED:
            asked.append(job)
        elif not only_asked:
            later.append(job)
    return asked + later


def ask(rel: str) -> None:
    """Проверить вне очереди: файл только что заменили по ссылке (п. 29)."""
    db.db_exec(
        "INSERT INTO ear_checks(path, stamp, checked_at, state) VALUES(?, '', ?, ?) "
        "ON CONFLICT(path) DO UPDATE SET stamp = '', state = excluded.state, words = NULL, "
        "decided = NULL, decided_at = NULL",
        (rel, time.time(), ASKED),
    )


def _flag_keys(words: list[dict]) -> set[tuple[str, str]]:
    return {(clean_word(w["w"]).lower(), w["line"]) for w in words if strongly_muted(w)}


def record(
    rel: str, file_stamp: str, words: list[dict], error: str = "", scored: bool = True
) -> bool:
    """Записать итог проверки; True — трек попал в «Послушай» (и человек ещё не решал).

    Решение человека переживает новый файл, если не услышаны те же слова тех же
    строк: правка тегов меняет размер файла, а не звук (рецензия 21.12).
    """
    flagged = any(strongly_muted(w) for w in words)
    state = FAILED if error else SKIPPED if not scored else FLAGGED if flagged else CLEAN
    before = db.db_query(
        "SELECT state, words, decided, decided_at FROM ear_checks WHERE path = ?", (rel,)
    )
    decided, decided_at = None, None
    if (
        flagged
        and before
        and before[0]["decided"]
        and _flag_keys(json.loads(before[0]["words"] or "[]")) == _flag_keys(words)
    ):
        decided, decided_at = before[0]["decided"], before[0]["decided_at"]
    db.db_exec(
        "INSERT INTO ear_checks(path, stamp, checked_at, state, words, error) "
        "VALUES(?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(path) DO UPDATE SET stamp = excluded.stamp, checked_at = excluded.checked_at, "
        "state = excluded.state, words = excluded.words, error = excluded.error, "
        "decided = ?, decided_at = ?",
        (
            rel,
            file_stamp,
            time.time(),
            state,
            json.dumps(words, ensure_ascii=False),
            error or None,
            decided,
            decided_at,
        ),
    )
    return flagged and decided is None


def mark_started(rel: str, file_stamp: str) -> None:
    """«Проверяется»: слова и решение прежние, пока не придёт итог."""
    db.db_exec(
        "INSERT INTO ear_checks(path, stamp, checked_at, state) VALUES(?, ?, ?, ?) "
        "ON CONFLICT(path) DO UPDATE SET stamp = excluded.stamp, state = excluded.state, "
        "error = CASE WHEN ear_checks.state = ? AND ear_checks.stamp = excluded.stamp "
        "THEN ? ELSE NULL END",
        (rel, file_stamp, time.time(), CHECKING, CHECKING, INTERRUPTED),
    )


def before_check(rel: str) -> dict | None:
    """Строка трека до проверки — чтобы вернуть её, если сломана сама проверка."""
    rows = db.db_query("SELECT * FROM ear_checks WHERE path = ?", (rel,))
    return dict(rows[0]) if rows else None


def forgive(rel: str, before: dict | None) -> None:
    """Сбоит не трек, а прослушивание (модель, ffmpeg): вернуть как было. Иначе
    после одного неудачного обновления треки выбывали бы из проверки навсегда,
    а прежние слова и решение человека стирались."""
    if before is None:
        db.db_exec("DELETE FROM ear_checks WHERE path = ?", (rel,))
        return
    names = [name for name in before if name != "path"]
    db.db_exec(
        f"UPDATE ear_checks SET {', '.join(f'{name} = ?' for name in names)} WHERE path = ?",
        (*(before[name] for name in names), rel),
    )


def record_run(checked: int, flagged: int, left: int) -> None:
    db.db_exec(
        "INSERT INTO ear_runs(at, checked, flagged, left_over) VALUES(?, ?, ?, ?)",
        (time.time(), checked, flagged, left),
    )


def last_run() -> dict | None:
    rows = db.db_query(
        "SELECT at, checked, flagged, left_over FROM ear_runs ORDER BY at DESC LIMIT 1"
    )
    return dict(rows[0]) if rows else None


def unsent() -> list[str]:
    """Похоже, заглушено, а в поиск ещё не ушло и человек не решал."""
    rows = db.db_query(
        "SELECT path FROM ear_checks WHERE state = ? AND decided IS NULL ORDER BY checked_at",
        (FLAGGED,),
    )
    return [r["path"] for r in rows]


def sent(rel: str) -> None:
    db.db_exec(
        "UPDATE ear_checks SET decided = ?, decided_at = ? WHERE path = ? AND decided IS NULL",
        (SENT, time.time(), rel),
    )


def known(rel: str) -> bool:
    """Трек уже проверяли на слух."""
    return bool(db.db_query("SELECT 1 FROM ear_checks WHERE path = ?", (rel,)))


def _words_of_this_file(rel: str) -> tuple[list[dict], bool]:
    """(слова последней проверки, человек сказал «слышно») — если проверяли этот
    самый файл."""
    rows = db.db_query("SELECT * FROM ear_checks WHERE path = ?", (rel,))
    if not rows:
        return [], False
    try:
        if rows[0]["stamp"] != stamp(config.LIBRARY / rel):
            return [], False
    except OSError:
        return [], False
    return json.loads(rows[0]["words"] or "[]"), rows[0]["decided"] == HEARD


def _muted_words(rel: str) -> list[dict]:
    """Слова, которых не слышно, — если человек не сказал «слышно»."""
    words, heard_by_man = _words_of_this_file(rel)
    return [] if heard_by_man else [w for w in words if strongly_muted(w)]


def muted_at(rel: str) -> list[float]:
    """Где в файле не слышно слов, с."""
    return [float(w["at"]) for w in _muted_words(rel)]


def doubted_at(rel: str) -> list[float]:
    """Где слово показалось заглушённым, а второй проход этого не подтвердил, с."""
    words, _ = _words_of_this_file(rel)
    return [float(w["at"]) for w in words if muted(w) and not strongly_muted(w)]


def muted_word(rel: str) -> dict | None:
    """Первое такое слово. Для «Клипов» (ревью 20.12, п. 8): сравнение версий
    молчит, когда слово заглушено во всех одинаково."""
    words = _muted_words(rel)
    if not words:
        return None
    first = words[0]
    return {"word": clean_word(first["w"]), "at": first["at"], "line": first["line"]}


def status(rel: str) -> dict:
    """Итог для одного трека — его ждёт страница после замены по ссылке."""
    rows = db.db_query("SELECT state, stamp, words FROM ear_checks WHERE path = ?", (rel,))
    if not rows:
        return {"path": rel, "state": None}
    row = rows[0]
    try:
        current = stamp(config.LIBRARY / rel)
    except OSError:
        current = ""
    if row["state"] != ASKED and row["stamp"] != current:
        # Итог — про прежний файл на этом пути: про новый ещё ничего не известно.
        return {"path": rel, "state": None}
    words = json.loads(row["words"] or "[]")
    return {
        "path": rel,
        "state": row["state"],
        "muted": [{"word": clean_word(w["w"]), "at": w["at"]} for w in words if strongly_muted(w)],
        "heard": sorted({clean_word(w["w"]) for w in words if not muted(w)}),
    }


class Refused(Exception):
    pass


def heard(rel: str) -> dict:
    """«Слово слышно»: проверка ошиблась — запомнить и больше не искать."""
    rows = db.db_query("SELECT state, decided FROM ear_checks WHERE path = ?", (rel,))
    if not rows or rows[0]["state"] != FLAGGED or rows[0]["decided"] == HEARD:
        raise Refused("Этого трека в списке уже нет")
    from . import repair

    db.db_exec(
        "UPDATE ear_checks SET decided = ?, decided_at = ? WHERE path = ?",
        (HEARD, time.time(), rel),
    )
    if (repair._row(rel) or {}).get("status") in repair.ACTIVE:
        repair.keep(rel)
    return {"path": rel, "decided": HEARD}
