"""deploy/install.sh and deploy/rebuild-venv.sh, run for real in a temp copy of the repo.

systemctl, loginctl, curl, journalctl, sleep and python3 (the one that makes the
venv) are stubs first on PATH; each logs its call. The scripts, backup.sh, the
SQLite snapshot and the files on disk are the real ones.
"""

import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

STUB = """#!/bin/bash
echo "$(basename "$0") $*" >> "$STUB_LOG"
"""

STUBS = {
    "systemctl": STUB,
    "loginctl": STUB,
    "sleep": STUB,
    "journalctl": STUB + 'echo "JOURNAL-TAIL"\n',
    "curl": STUB + 'printf "%s" "${CURL_CODE:-200}"\n',
    # `python3 -c` reports a Python newer than the venv's; `python3 -m venv X`
    # makes X with a stub pip, like the real thing makes one with a real pip.
    "python3": STUB
    + """case "$1" in
  -c) echo 3.99 ;;
  -m) mkdir -p "$3/bin"
      printf 'version = 3.99.0\\n' > "$3/pyvenv.cfg"
      cp "$STUB_DIR/venv-pip" "$3/bin/pip" ;;
esac
""",
    # What the new venv's pip does; PIP_FAIL=all or PIP_FAIL=constrained (only with -c).
    "venv-pip": STUB.replace('$(basename "$0")', "pip")
    + """[[ "${PIP_FAIL:-}" == all ]] && exit 1
if [[ "${PIP_FAIL:-}" == constrained && " $* " == *" -c "* ]]; then exit 1; fi
exit 0
""",
}


@pytest.fixture
def sandbox(tmp_path):
    """A temp repo with the deploy scripts, a fake HOME and the stubs on PATH."""
    repo = tmp_path / "repo"
    shutil.copytree(REPO / "deploy", repo / "deploy")
    (repo / "adder").mkdir()
    (repo / "scripts").mkdir()
    (repo / "adder" / "requirements.txt").write_text("fastapi\n")
    (repo / "scripts" / "requirements-analysis.txt").write_text("numpy\n")
    (repo / "requirements-lock.txt").write_text("fastapi==1.0\n")
    lib = tmp_path / "lib"
    lib.mkdir()
    (repo / "adder" / ".env").write_text(f"API_TOKEN=test-token\nLIBRARY_PATH={lib}\nPORT=8799\n")
    (repo / "adder" / "adder.db").write_bytes(b"")
    with sqlite3.connect(repo / "adder" / "adder.db") as db:
        db.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO tasks DEFAULT VALUES")
    # The "live" venv: its python runs the real interpreter (install.sh reads .env
    # through python-dotenv); a marker file tells it apart from a rebuilt one.
    venv_bin = repo / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text(f'#!/bin/bash\nexec "{sys.executable}" "$@"\n')
    (venv_bin / "python").chmod(0o755)
    (repo / ".venv" / "pyvenv.cfg").write_text("version = 3.14.0\n")
    (repo / ".venv" / "OLD-MARKER").write_text("old\n")

    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, text in STUBS.items():
        path = stubs / name
        path.write_text(text)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    home = tmp_path / "home"
    home.mkdir()
    log = tmp_path / "stub.log"
    log.write_text("")

    def run(script, *args, **extra_env):
        env = {
            **os.environ,
            "HOME": str(home),
            "USER": "tester",
            "PATH": f"{stubs}:{os.environ['PATH']}",
            "STUB_LOG": str(log),
            "STUB_DIR": str(stubs),
            **extra_env,
        }
        env.pop("LIBRARY_PATH", None)
        proc = subprocess.run(
            ["bash", str(repo / "deploy" / script), *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        calls = log.read_text().splitlines()
        return proc, calls

    run.repo = repo
    run.home = home
    return run


def test_install_snapshots_restarts_and_checks_health(sandbox):
    proc, calls = sandbox("install.sh")
    assert proc.returncode == 0, proc.stderr
    # A real, readable snapshot of adder.db, taken by backup.sh.
    snaps = list((sandbox.repo / "adder" / "snapshots").glob("adder_*.db"))
    assert len(snaps) == 1
    with sqlite3.connect(snaps[0]) as db:
        assert db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
    # A running service must be restarted, after it is enabled.
    enable = calls.index("systemctl --user enable music-adder")
    restart = calls.index("systemctl --user restart music-adder")
    assert enable < restart
    assert any(c.startswith("curl ") and "127.0.0.1:8799/health" in c for c in calls)
    assert (sandbox.home / ".config/systemd/user/music-adder.service").exists()


def test_install_aborts_when_snapshot_fails(sandbox):
    (sandbox.repo / "adder" / "adder.db").write_bytes(b"this is not a database" * 100)
    proc, calls = sandbox("install.sh")
    assert proc.returncode != 0
    assert "snapshot failed" in proc.stderr
    assert not [c for c in calls if c.startswith("systemctl")], calls
    assert not (sandbox.home / ".config/systemd/user/music-adder.service").exists()


def test_install_fails_and_shows_journal_when_health_never_200(sandbox):
    proc, calls = sandbox("install.sh", CURL_CODE="503")
    assert proc.returncode != 0
    assert "journalctl --user -u music-adder -n 30 --no-pager" in calls
    assert "JOURNAL-TAIL" in proc.stderr
    assert len([c for c in calls if c.startswith("curl ")]) == 30


def test_rebuild_installs_with_lock_and_keeps_old_venv(sandbox):
    proc, calls = sandbox("rebuild-venv.sh")
    assert proc.returncode == 0, proc.stderr
    assert (sandbox.repo / ".venv.old" / "OLD-MARKER").exists()
    assert not (sandbox.repo / ".venv" / "OLD-MARKER").exists()
    assert "pip install -q -c requirements-lock.txt -r adder/requirements.txt" in calls
    assert "systemctl --user start music-adder" in calls
    assert "rm -rf" in proc.stdout and ".venv.old" in proc.stdout


def test_rebuild_removes_an_older_venv_old(sandbox):
    (sandbox.repo / ".venv.old").mkdir()
    (sandbox.repo / ".venv.old" / "ANCIENT").write_text("x")
    proc, _ = sandbox("rebuild-venv.sh")
    assert proc.returncode == 0, proc.stderr
    assert not (sandbox.repo / ".venv.old" / "ANCIENT").exists()


def test_rebuild_retries_without_lock_when_pins_do_not_install(sandbox):
    proc, calls = sandbox("rebuild-venv.sh", PIP_FAIL="constrained")
    assert proc.returncode == 0, proc.stderr
    assert "WARNING" in proc.stderr
    assert "pip install -q -r adder/requirements.txt" in calls


def test_rebuild_restores_old_venv_when_pip_fails(sandbox):
    proc, calls = sandbox("rebuild-venv.sh", PIP_FAIL="all")
    assert proc.returncode != 0
    assert (sandbox.repo / ".venv" / "OLD-MARKER").exists()
    assert not (sandbox.repo / ".venv.old").exists()
    assert calls[-1] == "systemctl --user start music-adder"


def test_rebuild_restores_old_venv_when_health_never_200(sandbox):
    proc, calls = sandbox("rebuild-venv.sh", CURL_CODE="000")
    assert proc.returncode != 0
    assert (sandbox.repo / ".venv" / "OLD-MARKER").exists()
    assert not (sandbox.repo / ".venv.old").exists()
    assert "journalctl --user -u music-adder -n 30 --no-pager" in calls
    assert calls[-1] == "systemctl --user start music-adder"


def test_unit_template_does_not_restart_in_a_tight_loop():
    text = (REPO / "deploy" / "music-adder.service.template").read_text()
    unit, service = text.split("[Service]", 1)
    assert "StartLimitIntervalSec=300" in unit
    assert "StartLimitBurst=10" in unit
    assert "RestartSec=5" in service
