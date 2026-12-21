#!/usr/bin/env bash
# Выкладка с проверкой и возвратом (ревью 20.12, п. 30).
#
#   deploy/deploy.sh [ветка]        — по умолчанию work; ждёт, пока музыка стихнет
#   deploy/deploy.sh --now [ветка]  — не ждать
#
# 1. Ждёт паузы в музыке (до WAIT_MINUTES, 30): перезапуск обрывает поток.
# 2. Перематывает живую папку на ветку (только вперёд) и ставит службу через
#    install.sh — он снимает копию базы и ждёт ответа /health.
# 3. Не ответила — возвращает прежний код и ставит его тем же install.sh.
# Обрыв связи выкладку не прерывает; вывод последней — adder/snapshots/deploy.log.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NOW=0
if [[ "${1:-}" == "--now" ]]; then NOW=1; shift; fi
BRANCH="${1:-work}"

STATE="$REPO/adder/snapshots"   # не в git
LOG="$STATE/deploy.log"
RESTARTED="$STATE/deploy.restarted"

# Всё тело — в функции: перемотка меняет и этот файл, а bash читает его по ходу.
main() {
  cd "$REPO"
  mkdir -p "$STATE"
  exec 9> "$STATE/deploy.lock"
  if ! flock -n 9; then
    echo "ERROR: выкладка уже идёт." >&2
    exit 1
  fi
  check_tree
  [[ "$NOW" == 1 ]] || wait_for_silence
  # Пока ждали, папку могли поправить или сдвинуть: возвращать надо то, что в
  # ней сейчас (рецензия 21.12).
  check_tree

  # Дальше не прерывать: обрыв ssh или Ctrl-C посреди выкладки оставил бы новый
  # код без проверки и возврата. Вывод идёт в файл, а на экран его читает tail:
  # запись в оборванную связь остановила бы скрипт не хуже сигнала.
  trap '' HUP INT TERM PIPE
  : > "$LOG"
  # tail живёт, пока жив первый процесс; тот снимается на выходе — и tail
  # дочитывает файл до конца. (--pid=$$ не годится: скрипт, которого ещё не
  # дождались, для tail «жив», а ждут как раз закрытия вывода.)
  tail -f /dev/null 9>&- &
  local alive=$!
  tail -n +1 -f --pid="$alive" "$LOG" 2> /dev/null 9>&- &
  # shellcheck disable=SC2064
  trap "{ kill -KILL $alive || :; wait $alive || :; wait $! || :; } 2> /dev/null" EXIT
  exec >> "$LOG" 2>&1

  git merge -q --ff-only "$NEW"
  echo "Выкладываю $(git log -1 --format='%h %s')"
  if install; then
    echo "OK: выложено $(git rev-parse --short HEAD)"
    return 0
  fi

  if [[ "$OLD" == "$NEW" ]]; then
    echo "ERROR: установка не прошла, а код тот же, что и был, — возвращать нечего." >&2
    exit 1
  fi
  echo "Новая версия не встала — возвращаю ${OLD:0:7}" >&2
  git reset -q --keep "$OLD"
  if [[ ! -e "$RESTARTED" ]]; then
    # До перезапуска не дошло: служба всё это время работала на прежнем коде.
    echo "ERROR: ${NEW:0:7} не выложена (причина выше); прежняя ${OLD:0:7} работает, её не трогали." >&2
  elif install; then
    echo "ERROR: ${NEW:0:7} не выложена; работает прежняя ${OLD:0:7}." >&2
  else
    echo "ERROR: ${NEW:0:7} не поднялась, и прежняя ${OLD:0:7} тоже — нужна починка руками." >&2
    echo "Если прежней мешает новая база: systemctl --user stop music-adder, затем первую" >&2
    echo "копию этой выкладки из $STATE/deploy скопировать на место $REPO/adder/adder.db" >&2
  fi
  exit 1
}

install() {
  rm -f "$RESTARTED"
  RESTART_MARK="$RESTARTED" "$REPO/deploy/install.sh" 9>&-
}

# OLD — что выложено, NEW — что выкладывать; правки и чужая ветка — отказ.
check_tree() {
  # Незакоммиченная правка: возврат кода задел бы её.
  if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
    echo "ERROR: в $REPO есть незакоммиченные правки — сначала разобраться с ними:" >&2
    git status --short --untracked-files=no >&2
    exit 1
  fi
  OLD="$(git rev-parse HEAD)"
  NEW="$(git rev-parse --verify "$BRANCH^{commit}")"
  if ! git merge-base --is-ancestor "$OLD" "$NEW"; then
    echo "ERROR: $BRANCH не продолжает то, что сейчас выложено — перемотать нельзя." >&2
    exit 1
  fi
}

# Играет ли музыка: 0 — да, 1 — нет, другое — не узнать. Плеер отчитывается о
# себе в базу (adder/handoff.py), пока играет, — не реже раза в полминуты.
playing() {
  "$REPO/.venv/bin/python" -P - "$REPO/adder/adder.db" <<'PY'
import json
import sqlite3
import sys
import time

try:
    con = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True, timeout=10)
    row = con.execute("SELECT value FROM settings WHERE key = 'handoff_now'").fetchone()
except sqlite3.Error as exc:
    print(f"не прочитал, играет ли музыка: {exc}", file=sys.stderr)
    sys.exit(3)
state = json.loads(row[0]) if row else {}
fresh = time.time() - float(state.get("updated") or 0) < 60
sys.exit(0 if state.get("playing") and fresh else 1)
PY
}

wait_for_silence() {
  local waited=0 limit=$(( ${WAIT_MINUTES:-30} * 60 )) code
  while :; do
    code=0
    playing || code=$?
    case "$code" in
      1) return 0 ;;
      0) ;;
      *) echo "ERROR: ничего не выложено. Без проверки — deploy/deploy.sh --now" >&2; exit 1 ;;
    esac
    if (( waited >= limit )); then
      echo "Музыка всё ещё играет — ничего не выложено. Сразу — deploy/deploy.sh --now" >&2
      exit 2
    fi
    (( waited )) || echo "Играет музыка — жду паузы (до $(( limit / 60 )) мин)."
    sleep 15
    waited=$(( waited + 15 ))
  done
}

main
exit $?
