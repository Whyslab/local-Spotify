"""README.md и README.ru.md — построчные переводы: структура должна совпадать.

Сверяется «форма» каждой строки (пустая или нет, уровень заголовка, внутри
блока кода или снаружи, строка-ограда, строка таблицы, элемент списка).
Содержимое блоков кода должно быть одинаковым, кроме переведённого:
комментарии после « #» и строки схем, где в русском варианте есть кириллица.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CYRILLIC = re.compile(r"[а-яА-ЯёЁ]")


def _lines(name: str) -> list[str]:
    return (ROOT / name).read_text(encoding="utf-8").splitlines()


def _shapes(lines: list[str]) -> list[tuple]:
    out: list[tuple] = []
    in_fence = False
    for line in lines:
        s = line.strip()
        if s.startswith("```"):
            in_fence = not in_fence
            out.append(("fence",))
            continue
        if in_fence:
            out.append(("code",))
            continue
        heading = re.match(r"(#+)\s", line)
        out.append(
            (
                bool(s),
                len(heading.group(1)) if heading else 0,
                s.startswith("|"),
                bool(re.match(r"\s*([-*+]|\d+\.)\s", line)),
            )
        )
    return out


def _code_core(line: str) -> str:
    """Код без комментария и без различий в пробелах."""
    return re.sub(r"\s+", " ", re.split(r"(?:^|\s)#", line, maxsplit=1)[0]).strip()


def _fmt(i: int, en: list[str], ru: list[str]) -> str:
    return (
        f"первое расхождение в строке {i + 1}:\n"
        f"  README.md:    {en[i] if i < len(en) else '<нет строки>'!r}\n"
        f"  README.ru.md: {ru[i] if i < len(ru) else '<нет строки>'!r}"
    )


def test_same_line_count():
    en, ru = _lines("README.md"), _lines("README.ru.md")
    if len(en) != len(ru):
        i = min(len(en), len(ru))
        # Покажем первую строку, где форма разошлась, а не хвост.
        se, sr = _shapes(en), _shapes(ru)
        for k, (a, b) in enumerate(zip(se, sr, strict=False)):
            if a != b:
                i = k
                break
        raise AssertionError(f"строк: {len(en)} против {len(ru)}; " + _fmt(i, en, ru))


def test_same_shape_per_line():
    en, ru = _lines("README.md"), _lines("README.ru.md")
    for i, (a, b) in enumerate(zip(_shapes(en), _shapes(ru), strict=False)):
        assert a == b, f"форма строки {a} против {b}; " + _fmt(i, en, ru)


def test_code_blocks_identical_except_translated_text():
    en, ru = _lines("README.md"), _lines("README.ru.md")
    for i, (a, b, shape) in enumerate(zip(en, ru, _shapes(en), strict=False)):
        if shape != ("code",) or a == b:
            continue
        if _code_core(a) == _code_core(b):
            continue  # переведён только комментарий
        if CYRILLIC.search(b) and "│" in a:
            continue  # подпись внутри схемы
        raise AssertionError("код в блоке разошёлся; " + _fmt(i, en, ru))
