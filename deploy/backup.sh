#!/bin/bash
# Problem #20: Backup script for adder.db and configuration
# Safe backup policy - never deletes original database

set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
ADDER_DIR="$PROJECT_ROOT/adder"
BACKUP_DIR="${BACKUP_DIR:-$HOME/local-spotify-backups}"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)

echo "=== local-Spotify Backup ==="
echo "Timestamp: $TIMESTAMP"
echo "Backup directory: $BACKUP_DIR"

# Create backup directory
mkdir -p "$BACKUP_DIR"

PYTHON="$PROJECT_ROOT/.venv/bin/python"
[[ -x "$PYTHON" ]] || PYTHON=python3

# Backup SQLite databases (Problem #20): adder.db (tasks, measurements) and
# journal.db (the play journal). Both run in WAL mode, so the copy borg makes
# of the live files may miss what is still in -wal and not open (14.12.2026:
# journal.db had no snapshot at all).
snapshot_db() {
    local name="$1"
    # The online backup API copies a consistent snapshot even while the
    # service is writing -- a plain copy misses what is still in the -wal
    # file. Always through Python: the sqlite3 CLI's ".backup '$path'"
    # broke on a path with a quote in it. The copy is then read back in full:
    # a snapshot nobody has opened is not yet a backup.
    # Written under another name until it has passed: a bad copy must not pass
    # for a snapshot or take a place in the rotation. "|| return 1" by hand:
    # set -e is off inside a function called with "||".
    local part="$BACKUP_DIR/.${name}_$TIMESTAMP.partial"
    "$PYTHON" - "$ADDER_DIR/$name.db" "$part" <<'PY' || { rm -f -- "$part" "$part-wal" "$part-shm"; return 1; }
import sqlite3
import sys

source, target = sys.argv[1], sys.argv[2]
src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
dst = sqlite3.connect(target)
with dst:
    src.backup(dst)
src.close()
check = dst.execute("PRAGMA integrity_check").fetchone()[0]
tables = dst.execute("SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'").fetchone()[0]
has_tasks = dst.execute(
    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tasks'"
).fetchone()
tasks = dst.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] if has_tasks else None
dst.close()
if check != "ok":
    sys.exit(f"snapshot failed its integrity check: {check}")
if not tables:
    sys.exit("snapshot holds no tables")
print(f"  integrity ok, {tables} tables" + (f", {tasks} tasks" if tasks is not None else ""))
PY
    chmod 600 "$part" || return 1
    mv -- "$part" "$BACKUP_DIR/${name}_$TIMESTAMP.db" || return 1
    echo "✓ Database backed up: ${name}_$TIMESTAMP.db"
}

if [ -f "$ADDER_DIR/adder.db" ]; then
    snapshot_db adder
else
    echo "⚠ Database not found at $ADDER_DIR/adder.db"
fi
# The journal is not worth losing the rest for: a damaged one is reported, and the
# settings, covers and playlists below are still copied.
if [ -f "$ADDER_DIR/journal.db" ]; then
    snapshot_db journal || echo "⚠ journal.db was NOT backed up (see above); the rest goes on" >&2
fi

# Backup configuration
if [ -f "$ADDER_DIR/.env" ]; then
    cp "$ADDER_DIR/.env" "$BACKUP_DIR/env_$TIMESTAMP"
    echo "✓ Configuration backed up: env_$TIMESTAMP"
else
    echo "ℹ No .env file found"
fi

# Обложки подборок, прежние версии подборок и свои шапки артистов: источника у них нет,
# потерянное не восстановить из фонотеки.
PLAYLIST_STATE=()
for dir in playlist-covers playlist-history artist-photos; do
    [ -d "$ADDER_DIR/$dir" ] && PLAYLIST_STATE+=("$dir")
done
if [ ${#PLAYLIST_STATE[@]} -gt 0 ]; then
    tar -czf "$BACKUP_DIR/playlists_$TIMESTAMP.tar.gz" -C "$ADDER_DIR" "${PLAYLIST_STATE[@]}"
    echo "✓ Playlist covers, history and artist photos backed up: playlists_$TIMESTAMP.tar.gz"
fi

# Подборки — файлы .m3u в корне фонотеки. Служба правит их на месте, и
# свежая правка (порядок, удалённое) жила только в недельной копии borg
# (разбор 19.11.2026). Путь к фонотеке — из adder/.env, как читает служба.
LIBRARY_DIR="$("$PYTHON" - "$ADDER_DIR/.env" 2>/dev/null <<'PY' || true
import os
import re
import sys
from pathlib import Path

value = os.environ.get("LIBRARY_PATH") or ""  # как config.py: окружение первым
if not value and Path(sys.argv[1]).exists():
    try:
        from dotenv import dotenv_values

        value = dotenv_values(sys.argv[1]).get("LIBRARY_PATH") or ""
    except ImportError:  # системный python без python-dotenv — простое чтение
        for line in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
            m = re.match(r"\s*(?:export\s+)?LIBRARY_PATH\s*=\s*(.*)$", line)
            if m:
                raw = m.group(1).strip()
                q = re.match(r"""(["'])(.*?)\1""", raw)
                value = q.group(2) if q else raw.split(" #", 1)[0].strip()
print(value, end="")
PY
)"
LIBRARY_DIR="${LIBRARY_DIR:-$HOME/Music/Normalized Library}"
if [ -d "$LIBRARY_DIR" ] && find "$LIBRARY_DIR" -maxdepth 1 -type f -name '*.m3u' -print -quit | grep -q .; then
    find "$LIBRARY_DIR" -maxdepth 1 -type f -name '*.m3u' -printf '%f\0' \
        | tar -czf "$BACKUP_DIR/m3u_$TIMESTAMP.tar.gz" -C "$LIBRARY_DIR" --null -T -
    echo "✓ Playlists (.m3u) backed up: m3u_$TIMESTAMP.tar.gz"
else
    echo "ℹ No .m3u playlists found in $LIBRARY_DIR"
fi

# Keep only last 10 backups (cleanup old ones). With pipefail an `ls` that
# matched nothing (a first run, no .env) used to abort the script.
cd "$BACKUP_DIR"
# Only regular files of this script's own naming, newest first by mtime, and
# names passed NUL-separated: parsing ls split names on spaces and quotes.
for pattern in 'adder_[0-9]*.db' 'journal_[0-9]*.db' 'env_[0-9]*' 'playlists_[0-9]*.tar.gz' 'm3u_[0-9]*.tar.gz'; do
    find . -maxdepth 1 -type f -name "$pattern" -printf '%T@\t%p\0' \
        | sort -zrn | tail -zn +11 | cut -zf2- | xargs -0r rm --
done
# A snapshot opened in WAL mode leaves -wal/-shm beside it; they went on living
# after their database was rotated away.
for side in adder_*.db-wal adder_*.db-shm journal_*.db-wal journal_*.db-shm; do
    [ -e "$side" ] || continue
    [ -e "${side%-*}" ] || rm -- "$side"
done

echo ""
echo "=== Backup Summary ==="
echo "Music Library = primary data (backed up separately)"
echo "SQLite DBs = adder.db (tasks, audio measurements, blind trials) and journal.db (play journal), backed up above"
echo "Playlist covers and history, playlists (.m3u) = backed up above"
echo ".env = configuration/secrets (backed up above)"
echo ""
echo "Latest backups:"
ls -lt "$BACKUP_DIR" | head -6
