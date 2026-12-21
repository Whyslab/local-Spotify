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
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NOW=0
if [[ "${1:-}" == "--now" ]]; then NOW=1; shift; fi
BRANCH="${1:-work}"

# Всё тело — в функции: перемотка меняет и этот файл, а bash читает его по ходу.
main() {
  cd "$REPO"
  # Чужая незакоммиченная правка: возврат кода задел бы её.
  if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
    echo "ERROR: в $REPO есть незакоммиченные правки — сначала разобраться с ними:" >&2
    git status --short --untracked-files=no >&2
    exit 1
  fi
  local old new
  old="$(git rev-parse HEAD)"
  new="$(git rev-parse --verify "$BRANCH^{commit}")"
  if [[ "$old" != "$new" ]] && ! git merge-base --is-ancestor "$old" "$new"; then
    echo "ERROR: $BRANCH не продолжает то, что сейчас выложено — перемотать нельзя." >&2
    exit 1
  fi

  [[ "$NOW" == 1 ]] || wait_for_silence

  git merge -q --ff-only "$BRANCH"
  echo "Выкладываю $(git log -1 --format='%h %s')"
  if "$REPO/deploy/install.sh"; then
    echo "OK: выложено $(git rev-parse --short HEAD)"
    return 0
  fi

  if [[ "$old" == "$new" ]]; then
    echo "ERROR: служба не поднялась, а код тот же, что и был, — возвращать нечего." >&2
    exit 1
  fi
  echo "Новая версия не поднялась — возвращаю ${old:0:7}" >&2
  git reset -q --keep "$old"
  if "$REPO/deploy/install.sh"; then
    echo "ERROR: ${new:0:7} не выложена; работает прежняя ${old:0:7}." >&2
  else
    echo "ERROR: ${new:0:7} не поднялась, и прежняя ${old:0:7} тоже — нужна починка руками." >&2
    echo "Копия базы до выкладки: $REPO/adder/snapshots/deploy" >&2
  fi
  exit 1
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
