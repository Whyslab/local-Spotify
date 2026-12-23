#!/usr/bin/env bash
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# Fail early instead of installing a systemd unit that cannot start.
if [[ ! -x "$REPO/.venv/bin/python" ]]; then
  echo "ERROR: Python virtual environment not found at $REPO/.venv" >&2
  echo "Run: python -m venv .venv && .venv/bin/pip install -r adder/requirements.txt" >&2
  exit 1
fi

if [[ ! -f "$REPO/adder/.env" ]]; then
  echo "ERROR: Missing $REPO/adder/.env" >&2
  echo "Copy .env.example to adder/.env and set API_TOKEN." >&2
  exit 1
fi

# One value from adder/.env, read by python-dotenv itself - the parser the
# service uses. A sed copy of its rules kept "export " and a trailing
# "# comment", and LIBRARY_PATH reached the unit as "/srv/music  # the disk".
env_value() {
  # -P: the current directory stays off sys.path, so no stray dotenv.py is imported.
  "$REPO/.venv/bin/python" -P -c '
import sys
from dotenv import dotenv_values
print(dotenv_values(sys.argv[1]).get(sys.argv[2]) or "", end="")
' "$REPO/adder/.env" "$1"
}

API_TOKEN_VALUE="$(env_value API_TOKEN)"
if [[ -z "$API_TOKEN_VALUE" || "$API_TOKEN_VALUE" == "CHANGE_ME_TO_A_LONG_RANDOM_SECRET" ]]; then
  echo "ERROR: API_TOKEN must be configured in adder/.env before deployment." >&2
  exit 1
fi

# A deploy restarts the service on new code, which may migrate adder.db. Take a
# consistent copy first (backup.sh uses the SQLite backup API and reads it back);
# no copy, no deploy. adder/snapshots/ is gitignored; a folder of its own, or ten
# deploys in a row would push the nightly copies out of the rotation.
if [[ -f "$REPO/adder/adder.db" ]]; then
  SNAPSHOTS="$REPO/adder/snapshots/deploy"
  echo "Snapshot of adder.db before deploy: $SNAPSHOTS"
  if ! BACKUP_DIR="$SNAPSHOTS" "$REPO/deploy/backup.sh"; then
    echo "ERROR: the database snapshot failed; nothing was changed." >&2
    exit 1
  fi
fi

mkdir -p "$HOME/.config/systemd/user"

# Keep systemd in sync with the library path the service itself uses. The
# service reads adder/.env, not this shell: a LIBRARY_PATH exported here but
# not in .env would open the unit's writable paths on a folder the service
# never uses, and close them on the one it does.
# The trailing "x" keeps a trailing newline, which $(...) would drop unseen;
# && keeps env_value's failure the substitution's, so set -e still stops here.
LIBRARY_PATH_VALUE="$(env_value LIBRARY_PATH && printf x)"
LIBRARY_PATH_VALUE="${LIBRARY_PATH_VALUE%x}"
# The path goes into unit files: a quote, a percent sign or a control character
# (dotenv turns "\n" into a newline) could add lines to them, and a backslash is
# an escape there.
if [[ "$LIBRARY_PATH_VALUE" =~ [[:cntrl:]\"%\\] ]]; then
  echo "ERROR: LIBRARY_PATH in adder/.env contains a quote, %, a backslash or a control character." >&2
  exit 1
fi
LIBRARY_PATH_VALUE="${LIBRARY_PATH_VALUE:-$HOME/Music/Normalized Library}"
if [[ -n "${LIBRARY_PATH:-}" && "$LIBRARY_PATH" != "$LIBRARY_PATH_VALUE" ]]; then
  echo "ERROR: LIBRARY_PATH in this shell ($LIBRARY_PATH) differs from adder/.env ($LIBRARY_PATH_VALUE)." >&2
  echo "Set it in adder/.env: that is what the service reads." >&2
  exit 1
fi

# Generate the systemd unit.
# Keep the library path quoted in the generated unit so paths containing
# spaces remain a single systemd argument.
UNIT_TEMPLATE="$(cat "$REPO/deploy/music-adder.service.template")"
# Quoted replacements: bash 5.2 otherwise expands "&" in them to the match,
# turning a library path like "Rock & Roll" into "Rock %LIBRARY% Roll".
UNIT_CONTENT="${UNIT_TEMPLATE//%REPO%/"$REPO"}"
UNIT_CONTENT="${UNIT_CONTENT//%LIBRARY%/"$LIBRARY_PATH_VALUE"}"
SHUTDOWN_TIMEOUT_VALUE="$(env_value SHUTDOWN_TIMEOUT)"
if [[ ! "$SHUTDOWN_TIMEOUT_VALUE" =~ ^[0-9]+$ ]]; then
  SHUTDOWN_TIMEOUT_VALUE=30
fi
UNIT_CONTENT="${UNIT_CONTENT//%STOP_TIMEOUT%/"$((SHUTDOWN_TIMEOUT_VALUE + 15))"}"

printf '%s\n' "$UNIT_CONTENT" \
    > "$HOME/.config/systemd/user/music-adder.service"

# Ночные таймеры: измерение темпа (без него умное перемешивание почти слепое)
# и выгрузка полок главной в подборки «★ …». Раньше их ставили руками, и
# новая установка оставалась без обоих.
render() {
  local text
  text="$(cat "$1")"
  # Quoted replacements, for the same "&" reason as the main unit above.
  text="${text//%REPO%/"$REPO"}"
  text="${text//%LIBRARY%/"$LIBRARY_PATH_VALUE"}"
  text="${text//%JOBS%/"${ANALYSIS_JOBS:-3}"}"
  printf '%s\n' "$text"
}
# music-ytdlp-update: weekly yt-dlp upgrade that rolls itself back if the new
# version cannot read YouTube.
# music-db-snapshot: a consistent adder.db copy ahead of the nightly borg backup.
for unit in music-analysis music-shelves music-ytdlp-update music-db-snapshot; do
  render "$REPO/deploy/$unit.service.template" > "$HOME/.config/systemd/user/$unit.service"
  render "$REPO/deploy/$unit.timer.template" > "$HOME/.config/systemd/user/$unit.timer"
done
# music-ear: проверка на слух после замены по ссылке, без таймера — её
# запускает служба (EAR_UNIT в music-adder.service).
render "$REPO/deploy/music-ear.service.template" > "$HOME/.config/systemd/user/music-ear.service"

# Every ReadWritePaths entry must exist, or systemd refuses to start the unit
# (226/NAMESPACE). trash/ is gitignored, so a fresh clone does not have it.
mkdir -p "$REPO/trash" "$LIBRARY_PATH_VALUE"

systemctl --user daemon-reload
# "enable --now" does not restart a service that is already running, so a re-run
# left the old code serving: enable, then restart.
systemctl --user enable music-adder
systemctl --user reset-failed music-adder 2> /dev/null || true  # a crash loop blocks a manual start too
[[ -z "${RESTART_MARK:-}" ]] || : > "$RESTART_MARK"  # для deploy.sh: дошло до перезапуска
if ! systemctl --user restart music-adder; then
  echo "ERROR: systemctl could not restart music-adder." >&2
  journalctl --user -u music-adder -n 30 --no-pager >&2 || true
  exit 1
fi
systemctl --user enable --now music-analysis.timer music-shelves.timer music-ytdlp-update.timer \
  music-db-snapshot.timer
loginctl enable-linger "$USER"

PORT_VALUE="$(env_value PORT)"
PORT_VALUE="${PORT_VALUE:-8787}"

# Wait for /health (about 30 s): a unit that started and then died must fail the deploy.
healthy=0
for ((attempt = 0; attempt < 30; attempt++)); do
  code="$(curl -s --max-time 2 -o /dev/null -w %{http_code} "http://127.0.0.1:$PORT_VALUE/health" || true)"
  if [[ "$code" == "200" ]]; then
    healthy=1
    break
  fi
  sleep 1
done
if [[ "$healthy" != 1 ]]; then
  echo "ERROR: music-adder did not answer http://127.0.0.1:$PORT_VALUE/health with 200 in 30 s." >&2
  echo "The database as it was before this deploy: $REPO/adder/snapshots/deploy" >&2
  journalctl --user -u music-adder -n 30 --no-pager >&2 || true
  exit 1
fi

# Служба встала: возвращаться к тому, что было до оборванной выкладки
# (deploy.sh), больше незачем — этот код проверен.
rm -f "$REPO/adder/snapshots/deploy.begun"

# Сеть: снаружи службу видно через Tailscale (телефон и ноутбук ходят на адрес
# tailnet и на tailscale serve :9443). Порт домашней сети установщик больше не
# открывает (решение 02.12.2026). Правило «Adder LAN» от прошлых установок
# убирается руками: sudo ufw status numbered, затем sudo ufw delete <номер>.
echo "OK: adder http://localhost:$PORT_VALUE"
