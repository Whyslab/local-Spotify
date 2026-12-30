"""SQLite access for the task table.

Connections are opened per call rather than pooled: the workload is a handful
of short statements per track, and a shared connection would have to be guarded
across threads anyway.
"""

import os
import sqlite3
import time
from contextlib import suppress

from . import runtime

# Звучание треков: эмбеддинг Essentia EffNet (float32, единичной длины),
# 400 стилей Discogs (float16), головы настроения, возбуждение и валентность
# (DEAM, шкала 1–9). Пишет scripts/embed_audio.py, читает adder/sonic.py.
SONIC_SCHEMA = """CREATE TABLE IF NOT EXISTS sonic(
    path TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL,
    version TEXT NOT NULL,
    embedding BLOB NOT NULL,
    styles BLOB NOT NULL,
    happy REAL, sad REAL, aggressive REAL, relaxed REAL, party REAL,
    danceable REAL, voice REAL, arousal REAL, valence REAL,
    analyzed_at TEXT DEFAULT (datetime('now','localtime')))"""

# Края треков для порядка «как диджей» (scripts/boundaries.py, adder/djorder.py):
# stamp — размер и время изменения файла, data — JSON концовки и начала.
BOUNDARIES_SCHEMA = """CREATE TABLE IF NOT EXISTS boundaries(
    path TEXT PRIMARY KEY,
    stamp TEXT NOT NULL,
    data TEXT NOT NULL,
    analyzed_at TEXT DEFAULT (datetime('now','localtime')))"""

# Кривая подъёма тихих мест (adder/leveling.py): stamp — отпечаток файла из
# индекса фонотеки, curve — знак на секунду; «» — поднимать нечего.
LEVELS_SCHEMA = """CREATE TABLE IF NOT EXISTS levels(
    path TEXT PRIMARY KEY,
    stamp TEXT NOT NULL,
    version INTEGER NOT NULL,
    curve TEXT NOT NULL)"""

logger = __import__("logging").getLogger(__name__)


_WAL_DONE: set[str] = set()


def connect() -> sqlite3.Connection:
    """Open a connection with the journal mode this service needs.

    WAL matters here because three writers now share the file: the API, the
    play journal, and the audio analysis queue. Under the default rollback
    journal a long analysis transaction blocks readers outright, and the panel
    starts answering 500 while it runs.
    """
    con = sqlite3.connect(runtime.DB_PATH, timeout=30)
    # Режим WAL хранится в самом файле: включать его на каждом соединении —
    # лишняя запись (ревью 02.12.2026). Раз на путь за жизнь процесса.
    key = str(runtime.DB_PATH)
    if key not in _WAL_DONE:
        con.execute("PRAGMA journal_mode=WAL")
        _WAL_DONE.add(key)
    con.execute("PRAGMA busy_timeout=30000")
    # В WAL NORMAL не теряет согласованности базы, а fsync на каждый commit не
    # нужен: при потере питания пропадает самое последнее, не вся база. Это
    # свойство соединения, а не файла — ставится на каждом.
    con.execute("PRAGMA synchronous=NORMAL")
    return con


# Число прослушиваний для /health, который страница опрашивает раз в три секунды:
# COUNT(*) по журналу на 400 дней каждый раз — лишняя работа. Ответ помнится,
# пока файл базы и его WAL не изменились (любая запись — службой или руками —
# меняет mtime или размер одного из них).
_PLAYS_CACHE: tuple[tuple, int] | None = None
# Отпечаток моложе этого не доверяем: запись в ту же долю секунды при том же
# размере оставила бы тот же mtime (грубые часы файловой системы).
_RACY_NS = 2_000_000_000


def _db_stamp() -> tuple:
    stamp: list = [str(runtime.DB_PATH)]
    for suffix in ("", "-wal"):
        try:
            st = os.stat(f"{runtime.DB_PATH}{suffix}")
        except OSError:
            stamp.append(None)
        else:
            stamp.append((st.st_mtime_ns, st.st_size, st.st_ino))
    return tuple(stamp)


def plays_logged() -> int:
    """COUNT(*) FROM plays, пересчитанный только после изменения базы."""
    global _PLAYS_CACHE
    # Отпечаток — до запроса: запись посреди запроса даст отпечаток старше
    # ответа, и следующий вызов пересчитает, а не поверит устаревшему.
    stamp = _db_stamp()
    cached = _PLAYS_CACHE
    if cached is not None and cached[0] == stamp:
        return cached[1]
    count = db_query("SELECT COUNT(*) AS n FROM plays")[0]["n"]
    newest = max((part[0] for part in stamp[1:] if part), default=0)
    _PLAYS_CACHE = (stamp, count) if time.time_ns() - newest > _RACY_NS else None
    return count


def db_exec(sql: str, params=()):
    con = connect()
    try:
        cur = con.execute(sql, params)
        con.commit()
        return cur
    finally:
        con.close()


def db_query(sql: str, params=()):
    con = connect()
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, params).fetchall()]
    finally:
        con.close()


def db_init():
    db_exec("""CREATE TABLE IF NOT EXISTS tasks(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        url TEXT, status TEXT, artist TEXT, title TEXT, error TEXT,
        error_type TEXT, retry_count INTEGER DEFAULT 0,
        updated_at TEXT DEFAULT (datetime('now','localtime')))""")
    # The unique index is what makes a resubmitted link idempotent. Local file
    # imports have no URL, so they are keyed by a synthetic "file:<sha256>"
    # source key that fits the same column and the same uniqueness rule.
    # Small key/value store for things that must outlive a restart but do not
    # deserve a table of their own -- e.g. "the reconciliation sweep has run
    # once, it may now delete rather than only report".
    # Замена трека: какой файл эта задача должна вытеснить и чем она кончилась.
    # Без пути результата подмену пришлось бы искать по артисту и названию —
    # то есть угадывать, а угадывать тут нельзя: не тот файл уедет в корзину.
    with suppress(sqlite3.OperationalError):
        db_exec("ALTER TABLE tasks ADD COLUMN replace_of TEXT")
    with suppress(sqlite3.OperationalError):
        db_exec("ALTER TABLE tasks ADD COLUMN result_path TEXT")
    # Трек сохранён, но в фонотеке уже есть очень похожий — панель об этом
    # предупреждает, а решать, какой оставить, человеку.
    with suppress(sqlite3.OperationalError):
        db_exec("ALTER TABLE tasks ADD COLUMN warning TEXT")
    # Путь того трека, на который похож новый, — для экрана дубликатов.
    with suppress(sqlite3.OperationalError):
        db_exec("ALTER TABLE tasks ADD COLUMN similar_to TEXT")
    # Deezer id альбома, если задача — трек из импорта альбома целиком: теги
    # берутся именно с этого релиза.
    with suppress(sqlite3.OperationalError):
        db_exec("ALTER TABLE tasks ADD COLUMN album_hint TEXT")
    # Сколько раз задачу, упавшую из-за ограничения YouTube, поставили заново
    # сами, без человека: больше трёх — значит, дело не в паузе.
    with suppress(sqlite3.OperationalError):
        db_exec("ALTER TABLE tasks ADD COLUMN auto_requeues INTEGER DEFAULT 0")
    # Чем кончилась замена: 1 — новый трек на месте старого, 0 — старый
    # остался (NULL — не замена или задача старше этой колонки). Без этого
    # плеер по «готово» писал «Заменено», когда замены не было.
    with suppress(sqlite3.OperationalError):
        db_exec("ALTER TABLE tasks ADD COLUMN replace_outcome INTEGER")
    # Замены без своей задачи (трек по ссылке уже был в фонотеке): куда ушёл
    # старый путь — для library.replaced_by, как у замен через задачу.
    db_exec("""CREATE TABLE IF NOT EXISTS swaps(
        old_path TEXT PRIMARY KEY, new_path TEXT NOT NULL,
        at TEXT DEFAULT (datetime('now','localtime')))""")

    db_exec("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")

    # Старая таблица navidrome_ops больше не создаётся (код удалён 02.12.2026);
    # в старой базе она остаётся пустым хвостом — никто её не читает.

    # The play journal. A bare play count and last-played date is not a log, so
    # "what was playing on Wednesday evenings" cannot be answered from one;
    # the service records its own.
    # Прослушивания, которые ждут отправки в ListenBrainz — см. listenbrainz.py.
    db_exec("""CREATE TABLE IF NOT EXISTS listens(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        listened_at INTEGER NOT NULL,
        artist TEXT NOT NULL,
        title TEXT NOT NULL,
        album TEXT,
        duration REAL,
        origin_url TEXT,
        sent INTEGER DEFAULT 0,
        attempts INTEGER DEFAULT 0)""")
    db_exec("""CREATE TABLE IF NOT EXISTS plays(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        path TEXT NOT NULL,
        played_at TEXT NOT NULL,
        played_seconds REAL,
        duration REAL,
        skipped INTEGER DEFAULT 0,
        source TEXT,
        mode TEXT DEFAULT 'manual')""")
    # Older databases predate the column; adding it here keeps an upgrade from
    # needing a migration step anyone has to remember to run.
    with suppress(sqlite3.OperationalError):
        db_exec("ALTER TABLE plays ADD COLUMN mode TEXT DEFAULT 'manual'")
    # When the device says listening started; a resend of the same play repeats it.
    with suppress(sqlite3.OperationalError):
        db_exec("ALTER TABLE plays ADD COLUMN heard_at REAL")
    # Порядок был перемешан (плеером или сервером), а не сыгран подряд: «manual»
    # само по себе не отличает тасовку в плеере от игры подборки по порядку.
    with suppress(sqlite3.OperationalError):
        db_exec("ALTER TABLE plays ADD COLUMN shuffled INTEGER DEFAULT 0")
    # Из какой колоды обычного перемешивания взят трек (ключ adder/deck.py).
    # Без неё «Повторов за 3 дня» смешивало колоду с перемешиванием артиста
    # и альбома в плеере — те тасуют без колоды (разбор 20.11.2026).
    with suppress(sqlite3.OperationalError):
        db_exec("ALTER TABLE plays ADD COLUMN deck TEXT")
    db_exec(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_plays_heard "
        "ON plays(path, heard_at, played_seconds) WHERE heard_at IS NOT NULL"
    )
    db_exec("CREATE INDEX IF NOT EXISTS idx_plays_played_at ON plays(played_at)")

    # Прослушивания треков со стороны («outside:», не из фонотеки) — отдельно
    # от plays (разбор 19.11.2026). Раньше они не писались вовсе, и доля
    # пропусков умного перемешивания была лучше настоящей. Отдельная таблица —
    # чтобы чужое не попало туда, где ему не место. Кто читает plays и видит ли
    # он чужие:
    #   stats.summary («Статистика»)                 — нет, это про фонотеку;
    #   listenbrainz.queue_listen (record_play)      — нет: решение 19.11.2026;
    #   shuffle: вкус и давность (_shuffle_tracks)   — нет, чужих в фонотеке нет;
    #   «Недавно слушали» (shelves)                  — нет;
    #   бэктест (scripts/backtest_shuffle.py)        — нет, пока не накопятся;
    #   /api/plays/stats                             — да, блок «outside».
    db_exec("""CREATE TABLE IF NOT EXISTS outside_plays(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        key TEXT NOT NULL,
        artist TEXT,
        title TEXT,
        played_at TEXT NOT NULL,
        played_seconds REAL,
        duration REAL,
        skipped INTEGER DEFAULT 0,
        mode TEXT,
        heard_at REAL,
        shuffled INTEGER DEFAULT 0)""")
    db_exec(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_outside_plays_heard "
        "ON outside_plays(key, heard_at, played_seconds) WHERE heard_at IS NOT NULL"
    )
    # Каким движком собрана умная очередь или радио («sonic»/«classic»); NULL —
    # до этапа 5 или не умное. Без метки пропуски нового и старого смешались бы.
    for table in ("plays", "outside_plays"):
        with suppress(sqlite3.OperationalError):
            db_exec(f"ALTER TABLE {table} ADD COLUMN engine TEXT")
    # «Не предлагать»: чужой трек, который больше не подмешивать.
    db_exec("""CREATE TABLE IF NOT EXISTS outside_banned(
        key TEXT PRIMARY KEY,
        artist TEXT,
        title TEXT,
        at REAL NOT NULL)""")
    # Убранное из очереди (штраф, adder/taste.py) и показанное новое со
    # стороны (каждый раз свежее, adder/outside.py).
    db_exec("""CREATE TABLE IF NOT EXISTS queue_removals(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        path TEXT NOT NULL,
        at REAL NOT NULL,
        mode TEXT)""")
    db_exec("CREATE INDEX IF NOT EXISTS idx_queue_removals_at ON queue_removals(at)")
    db_exec("""CREATE TABLE IF NOT EXISTS outside_shown(
        key TEXT PRIMARY KEY,
        first_at REAL NOT NULL,
        last_at REAL NOT NULL,
        times INTEGER NOT NULL DEFAULT 1)""")

    # Measured by scripts/analyze_audio.py. Kept in the same database as the
    # journal so a queue can be built from one connection.
    db_exec("""CREATE TABLE IF NOT EXISTS audio_features(
        path TEXT PRIMARY KEY,
        sha256 TEXT NOT NULL,
        tempo REAL, energy REAL, brightness REAL,
        music_key TEXT, mode TEXT,
        analyzed_at TEXT DEFAULT (datetime('now','localtime')))""")

    # Blind comparisons: two queues, one of each kind, and which one was
    # preferred without knowing which was which.
    db_exec("""CREATE TABLE IF NOT EXISTS blind_trials(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT DEFAULT (datetime('now','localtime')),
        smart_side TEXT NOT NULL,
        choice TEXT,
        decided_at TEXT)""")
    # Что сравнивали. NULL — до 19.11.2026: старое умное против обычного.
    # «sonic» — новое умное (по звучанию) против старого; smart_side — сторона
    # нового.
    with suppress(sqlite3.OperationalError):
        db_exec("ALTER TABLE blind_trials ADD COLUMN kind TEXT")

    # Звучание треков (scripts/embed_audio.py, adder/sonic.py): служба читает
    # таблицу и до первого расчёта.
    db_exec(SONIC_SCHEMA)
    db_exec(BOUNDARIES_SCHEMA)
    db_exec(LEVELS_SCHEMA)
    # MAX(analyzed_at) — подпись «когда считали» (sonic, djorder, /api/...): без
    # индекса каждый вызов читал таблицу целиком, вместе с блобами эмбеддингов.
    db_exec("CREATE INDEX IF NOT EXISTS idx_sonic_analyzed_at ON sonic(analyzed_at)")
    db_exec("CREATE INDEX IF NOT EXISTS idx_boundaries_analyzed_at ON boundaries(analyzed_at)")

    # «Клипы» — очередь на починку (adder/repair.py). status: probe (служба
    # смотрит текст, класть ли в «Клипы»), queued, working, ready, failed,
    # done (заменён), kept (оставлен как есть). result — JSON разбора.
    # Проверка «слышно ли слово» (adder/ear.py, п. 2 ревью 20.12.2026).
    db_exec("""CREATE TABLE IF NOT EXISTS ear_checks(
        path TEXT PRIMARY KEY,
        stamp TEXT NOT NULL,
        checked_at REAL NOT NULL,
        state TEXT NOT NULL,
        words TEXT,
        error TEXT,
        decided TEXT,
        decided_at REAL)""")
    db_exec("""CREATE TABLE IF NOT EXISTS ear_runs(
        at REAL PRIMARY KEY,
        checked INTEGER,
        flagged INTEGER,
        left_over INTEGER)""")
    db_exec("""CREATE TABLE IF NOT EXISTS repairs(
        path TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        auto INTEGER DEFAULT 0,
        reason TEXT,
        result TEXT,
        error TEXT,
        attempts INTEGER DEFAULT 0,
        next_at REAL DEFAULT 0,
        updated_at REAL)""")
    # Чьи записи уже ставились на место (id роликов): слово и после них не
    # слышно — второй раз ту же не предлагать.
    with suppress(sqlite3.OperationalError):
        db_exec("ALTER TABLE repairs ADD COLUMN tried TEXT")
    # Файлы, заменённые на том же пути: телефон перекачивает их без общего
    # предела (offline.js MAX_REFRESHES), остальное — как раньше.
    db_exec("""CREATE TABLE IF NOT EXISTS replaced_in_place(
        path TEXT PRIMARY KEY,
        at REAL NOT NULL)""")
    # Замены звука на том же пути (adder/repair.py): copy — где в repair-backup
    # лежит снятый звук, sound — отпечаток поставленного, undoes — какую
    # замену откатывает эта. state: begun, done, undone, gone (файл сменили
    # другим путём).
    db_exec("""CREATE TABLE IF NOT EXISTS repair_swaps(
        id INTEGER PRIMARY KEY,
        path TEXT NOT NULL,
        copy TEXT NOT NULL,
        sound TEXT NOT NULL,
        undoes INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL,
        at REAL NOT NULL)""")
    # «Без цензуры» (adder/uncensored.py): решение по треку и каким был файл.
    db_exec("""CREATE TABLE IF NOT EXISTS uncensored_decisions(
        path TEXT PRIMARY KEY,
        mark TEXT NOT NULL,
        decision TEXT NOT NULL,
        at REAL NOT NULL)""")
    # Проверка звука (adder/soundcheck.py): изъяны файла и поиск замены.
    db_exec("""CREATE TABLE IF NOT EXISTS sound_checks(
        path TEXT PRIMARY KEY,
        stamp TEXT NOT NULL DEFAULT '',
        version INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT '',
        problems TEXT NOT NULL DEFAULT '[]',
        numbers TEXT NOT NULL DEFAULT '{}',
        tried TEXT NOT NULL DEFAULT '[]',
        hint TEXT NOT NULL DEFAULT '',
        notes TEXT NOT NULL DEFAULT '[]',
        was TEXT NOT NULL DEFAULT '[]',
        was_numbers TEXT NOT NULL DEFAULT '{}',
        error TEXT NOT NULL DEFAULT '',
        next_at REAL NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0,
        unread_until REAL NOT NULL DEFAULT 0,
        replaced_at REAL,
        updated_at REAL NOT NULL DEFAULT 0)""")
    # Колоды обычного перемешивания (adder/deck.py): ключ — «library» или
    # «playlist:<имя>», state — JSON с перестановкой, сыгранным и номером круга.
    db_exec("""CREATE TABLE IF NOT EXISTS decks(
        key TEXT PRIMARY KEY,
        state TEXT NOT NULL,
        updated_at REAL)""")

    try:
        db_exec("CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_url ON tasks(url)")
    except sqlite3.Error as e:
        logger.warning(
            f"Could not create task URL unique index: {e}",
            extra={"task_id": "system"},
        )


def task_update(tid: int, *, touch: bool = True, **fields):
    """``touch=False`` — поправка к давно готовой задаче: время не трогать, иначе
    старый трек встаёт первым в «Недавно добавлены»."""
    sets = ", ".join(f"{k} = ?" for k in fields)
    if touch:
        sets += ", updated_at = datetime('now','localtime')"
    db_exec(f"UPDATE tasks SET {sets} WHERE id = ?", (*fields.values(), tid))


def prune_play_history(days: int) -> int:
    """Drop journal entries older than ``days``. Returns how many went."""
    cur = db_exec(
        "DELETE FROM plays WHERE played_at < datetime('now', 'localtime', ?)",
        (f"-{int(days)} days",),
    )
    db_exec(
        "DELETE FROM outside_plays WHERE played_at < datetime('now', 'localtime', ?)",
        (f"-{int(days)} days",),
    )
    # Отправленное в ListenBrainz копилось навсегда; неотправленное ждёт сети.
    db_exec(
        "DELETE FROM listens WHERE sent = 1"
        " AND listened_at < CAST(strftime('%s', 'now', ?) AS INTEGER)",
        (f"-{int(days)} days",),
    )
    # Убранное из очереди и показанное со стороны смотрят недавнее
    # (taste.WINDOW_DAYS, outside.SHOWN_REST) — старше журнала не нужно.
    old = time.time() - int(days) * 86400
    db_exec("DELETE FROM queue_removals WHERE at < ?", (old,))
    db_exec("DELETE FROM outside_shown WHERE last_at < ?", (old,))
    # Колоды (adder/deck.py) удалённых и переименованных подборок.
    from . import deck

    deck.prune(max(int(days), 90))
    return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
