#!/usr/bin/env bash
# Rebuild .venv after Arch moves Python to a new minor version (3.14 -> 3.15).
#
# A venv is tied to the Python it was made with: after such an upgrade every
# unit (music-adder and the timers) fails at the next start with
# ModuleNotFoundError. The failure notice says so; this puts it right.
#
# The old venv is kept as .venv.old. If pip fails or the service does not answer
# /health on the new one, it is put back and the service started again.
#
#   ./deploy/rebuild-venv.sh
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO"

# One rebuild at a time: a second one would take the half-built .venv for the old one.
exec 9> .venv-rebuild.lock
if ! flock -n 9; then
  echo "ERROR: another rebuild-venv.sh is running." >&2
  exit 1
fi

# A rebuild that was killed (power, SIGKILL) leaves this mark and the good venv in
# .venv.old. Put it back first: otherwise the next run would see the new Python in
# the half-built .venv, say "nothing to do", and --force would delete the good copy.
BUILDING=.venv/.rebuild-in-progress
if [[ -e "$BUILDING" ]]; then
  echo "The previous rebuild did not finish." >&2
  rm -rf .venv
  if [[ -e .venv.old ]]; then mv .venv.old .venv; fi
fi

have="$(sed -n 's/^version *= *\([0-9]*\.[0-9]*\).*/\1/p' .venv/pyvenv.cfg 2>/dev/null || true)"
now="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
if [[ "$have" == "$now" && "${1:-}" != "--force" ]]; then
  echo "The venv already runs Python $now; nothing to do (--force rebuilds anyway)."
  exit 0
fi

echo "Rebuilding .venv: Python ${have:-?} -> $now"
systemctl --user stop music-adder || true

# The new venv is built in place, not renamed into place: scripts in bin/ embed
# the absolute path of the venv they were made in.
rm -rf .venv.old
if [[ -e .venv ]]; then mv .venv .venv.old; fi

start_service() {
  # Crash loops use up the unit's start limit, and it blocks a manual start too.
  systemctl --user reset-failed music-adder 2> /dev/null || true
  systemctl --user start music-adder
}

rollback() {
  trap '' HUP INT TERM
  echo "ERROR: $1" >&2
  rm -rf .venv
  if [[ -e .venv.old ]]; then
    mv .venv.old .venv
    if .venv/bin/python -c pass 2> /dev/null; then
      echo "Restored the previous .venv." >&2
    else
      echo "Restored the previous .venv, but its Python does not start (removed by the upgrade):" >&2
      echo "the service will not run until a rebuild succeeds." >&2
    fi
  fi
  start_service || echo "ERROR: music-adder did not start either." >&2
  exit 1
}
trap 'rollback "interrupted"' HUP INT TERM

# Pinned by requirements-lock.txt where possible. A new Python minor may have no
# wheels for the pinned versions: then one retry without the pins.
pip_install() {
  if [[ -f requirements-lock.txt ]]; then
    if .venv/bin/pip install -q -c requirements-lock.txt "$@"; then
      return 0
    fi
    echo "WARNING: install with requirements-lock.txt failed; retrying WITHOUT pinned versions." >&2
  fi
  .venv/bin/pip install -q "$@"
}

mkdir .venv
touch "$BUILDING"
python3 -m venv .venv || rollback "could not create the new .venv"
pip_install -r adder/requirements.txt || rollback "pip install failed"
if [[ -f scripts/requirements-analysis.txt ]]; then
  pip_install -r scripts/requirements-analysis.txt || rollback "pip install (analysis set) failed"
fi
if [[ -f scripts/requirements-ear.txt ]]; then
  pip_install -r scripts/requirements-ear.txt || rollback "pip install (ear check) failed"
fi

# The port the service itself listens on (adder/.env), not the default: a wrong
# one here would throw away a good venv.
PORT="$(.venv/bin/python -P -c '
import sys
from dotenv import dotenv_values
print(dotenv_values(sys.argv[1]).get("PORT") or 8787, end="")
' adder/.env)" || rollback "could not read PORT from adder/.env"

start_service || rollback "systemctl could not start music-adder"
healthy=0
for ((attempt = 0; attempt < 30; attempt++)); do
  code="$(curl -s --max-time 2 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/health" || true)"
  if [[ "$code" == "200" ]]; then
    healthy=1
    break
  fi
  sleep 1
done
if [[ "$healthy" != 1 ]]; then
  systemctl --user stop music-adder || true
  journalctl --user -u music-adder -n 30 --no-pager >&2 || true
  rollback "music-adder did not answer /health on the new .venv"
fi
rm -f "$BUILDING"
trap - HUP INT TERM
echo "OK: music-adder answers /health on the new .venv."
echo "The previous venv is kept as $REPO/.venv.old; delete it when sure: rm -rf $REPO/.venv.old"
