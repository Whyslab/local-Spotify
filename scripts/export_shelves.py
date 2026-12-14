#!/usr/bin/env python3
"""Выгрузить полки главной страницы в подборки `.m3u`.

Полки («В машину», «Разогнаться», «На работу», «Поярче», «Может понравиться»)
считаются на лету, и вне панели их нет: внешний плеер видит только файлы в
фонотеке, а подборка там — это файл `.m3u`. Скрипт пересобирает те же пять
полок в файлы `★ ....m3u` в корне фонотеки, и тогда их можно слушать без
панели. (Делалось для Amperfy; он удалён 24.11.2026, и по умолчанию выгрузка
выключена.)

Запускать ночью таймером (deploy/music-shelves.timer.template), и позже
ночного разбора звука: полки строятся из `audio_features`, поэтому запуск до
анализа собрал бы их по вчерашним измерениям.

Заодно — новые релизы артистов фонотеки (adder/releases.py): полка
«Новые релизы» на главной и уведомление о впервые увиденном. И раз в неделю —
подборка недели (adder/weekly.py).

Файлы перезаписываются целиком. Своя правка внутри `★ ...` не живёт — прежнее
содержимое уходит в adder/playlist-history, но постоянной подборке лучше дать
своё имя, без звезды.
"""

import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))


def main() -> int:
    # adder.config намеренно не импортируется без токена: сервис слушает в сети
    # и пустой токен должен падать, а не тихо открывать доступ. Здесь наружу
    # ничего не слушается, поэтому значение любое.
    os.environ.setdefault("API_TOKEN", "shelves")
    try:
        from adder import config, library, releases, shelves, thumbs, weekly
    except ModuleNotFoundError as exc:
        # Всё нужное стоит в виртуальном окружении проекта, а в системном
        # python этого нет. Трассировка про fastapi об этом не скажет —
        # скажет интерпретатор, которым запустили.
        raise SystemExit(
            f"{exc.name} не установлен для {sys.executable}.\n"
            f"Запускать интерпретатором проекта:\n"
            f"    {REPO / '.venv/bin/python'} "
            f"{Path(__file__).resolve().relative_to(REPO)}\n"
            f"См. scripts/README.md."
        ) from exc

    if not shelves.export_enabled():
        # Выключено в «Настройках» (по умолчанию с 24.11.2026). Остальное —
        # миниатюры, релизы, подборка недели — нужно и без «★»-подборок.
        print("Подборки «★» выключены в «Настройках» — не пишутся", flush=True)
        print(f"Миниатюры: просмотрено треков {thumbs.prepare_library(config.LIBRARY)}", flush=True)
        new_releases(library, releases)
        weekly_selection(library, weekly)
        warm_similar(library)
        return 0

    report = shelves.export()
    if not report:
        print(
            "Ни одной полки не вышло: нечего выгружать. "
            "Похоже, треки ещё не измерены — сперва scripts/analyze_audio.py.",
            flush=True,
        )
        return 1

    written = 0
    for item in report:
        mark = "✓" if item["written"] else "•"
        print(f"  {mark} {item['name']}: {item['reason']}", flush=True)
        written += 1 if item["written"] else 0

    print(f"Итог: записано подборок {written}, пропущено {len(report) - written}", flush=True)
    # Миниатюры строк и плиток — для всего, что ещё без них (добавленное мимо
    # службы, кэш, который почистили): первый показ их уже не ждёт.
    print(f"Миниатюры: просмотрено треков {thumbs.prepare_library(config.LIBRARY)}", flush=True)
    new_releases(library, releases)
    weekly_selection(library, weekly)
    warm_similar(library)
    # Ни одной записанной полки — это уже неисправность, а не «просто нечего
    # показывать»: таймер должен пожаловаться в журнал, иначе подборки будут
    # молча стареть.
    # Все полки удалены руками — это выбор, а не неисправность.
    return 0 if written or all(item.get("dropped") for item in report) else 1


def new_releases(library, releases) -> None:
    """Новые релизы артистов фонотеки — полка на главной (adder/releases.py).

    Сбой здесь не должен ронять выгрузку полок: она уже сделана, а релизы
    просто останутся вчерашними.
    """
    try:
        report = releases.check(library.library_index())
        releases.tell(report["new"])
        sent = releases.queue_downloads()
    except Exception as exc:  # noqa: BLE001 — сеть, диск, ответ Deezer
        print(f"Новые релизы: не вышло ({exc})", flush=True)
        return
    print(
        f"Новые релизы: спрошено артистов {report['asked']}, неузнанных {report['unknown']}, "
        f"новых {len(report['new'])}"
        + (f", отдано в скачивание {sent}" if sent else "")
        + ("" if report["complete"] else " — Deezer перестал отвечать, проход неполный"),
        flush=True,
    )


def warm_similar(library) -> None:
    """Похожие артисты и их популярные треки — в кэш заранее (outside.warm_cache):
    умное перемешивание тогда не ждёт Deezer днём. Последним: релизы и подборка
    недели важнее, а прогрев доделает следующая ночь."""
    from adder import outside

    try:
        report = outside.warm_cache(library.library_index())
    except Exception as exc:  # noqa: BLE001 — сеть, диск
        print(f"Похожие артисты: не вышло ({exc})", flush=True)
        return
    print(
        f"Похожие артисты: спрошено {report['asked']}, без ответа {report['failed']}"
        + ("" if report["complete"] else " — не всё, доделаю следующей ночью"),
        flush=True,
    )


def weekly_selection(library, weekly) -> None:
    """Подборка недели (adder/weekly.py) — когда наступила новая неделя.

    Как и релизы, полки не роняет: не собралась — останется прошлая.
    """
    if not weekly.due():
        return
    try:
        report = weekly.build(library.library_index())
    except Exception as exc:  # noqa: BLE001 — сеть, диск
        print(f"Подборка недели: не вышло ({exc})", flush=True)
        return
    if report["built"]:
        print(f"Подборка недели {report['week']}: треков {report['count']}", flush=True)
    else:
        print(
            f"Подборка недели: Deezer дал мало ({report.get('found', 0)}), осталась прошлая",
            flush=True,
        )


if __name__ == "__main__":
    sys.exit(main())
