"""deploy/install.sh and deploy/rebuild-venv.sh, run for real in a temp copy of the repo.

systemctl, loginctl, curl, journalctl, sleep and python3 (the one that makes the
venv) are stubs first on PATH; each logs its call. The scripts, backup.sh, the
SQLite snapshot and the files on disk are the real ones.
"""

import fcntl
import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

STUB = """#!/bin/bash
echo "$(basename "$0") $*" >> "$STUB_LOG"
"""

STUBS = {
    # SYSTEMCTL_FAIL: the verb that fails, e.g. "start" (the unit's start limit).
    "systemctl": STUB
    + """[[ -n "${SYSTEMCTL_FAIL:-}" && " $* " == *" $SYSTEMCTL_FAIL "* ]] && exit 1
exit 0
""",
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
      cp "$STUB_DIR/venv-pip" "$3/bin/pip"
      printf '#!/bin/bash\\nexec "%s" "$@"\\n' "$REAL_PYTHON" > "$3/bin/python"
      chmod +x "$3/bin/python" ;;
esac
""",
    # What the new venv's pip does; PIP_FAIL=all or PIP_FAIL=constrained (only with -c).
    "venv-pip": STUB.replace('$(basename "$0")', "pip")
    + """[[ "${PIP_FAIL:-}" == all ]] && exit 1
[[ -n "${PIP_SIGNAL:-}" ]] && { kill -s "$PIP_SIGNAL" "$PPID"; exit 0; }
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
            "REAL_PYTHON": sys.executable,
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
            # Набор, запущенный через nohup, передал бы скрипту «HUP не слышать», а
            # такой сигнал bash уже не ловит: тест обрыва связи падал бы зря.
            preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL),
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
    snaps = list((sandbox.repo / "adder" / "snapshots" / "deploy").glob("adder_*.db"))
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


def test_install_stops_and_shows_the_journal_when_the_restart_fails(sandbox):
    proc, calls = sandbox("install.sh", SYSTEMCTL_FAIL="restart")
    assert proc.returncode != 0
    assert "could not restart" in proc.stderr and "JOURNAL-TAIL" in proc.stderr
    assert "systemctl --user reset-failed music-adder" in calls


def test_a_damaged_journal_does_not_stop_the_deploy_or_the_rest_of_the_backup(sandbox):
    (sandbox.repo / "adder" / "journal.db").write_bytes(b"this is not a database" * 100)
    proc, _ = sandbox("install.sh")
    assert proc.returncode == 0, proc.stderr
    assert "journal.db was NOT backed up" in proc.stderr
    folder = sandbox.repo / "adder" / "snapshots" / "deploy"
    kinds = sorted(p.name.split("_")[0] for p in folder.iterdir())
    assert kinds == ["adder", "env"]  # and no stump of the journal


def test_rebuild_asks_the_port_of_the_service(sandbox):
    proc, calls = sandbox("rebuild-venv.sh")
    assert proc.returncode == 0, proc.stderr
    asked = [c for c in calls if c.startswith("curl ")]
    assert asked and all("127.0.0.1:8799/health" in c for c in asked), asked


def test_rebuild_restores_old_venv_when_the_service_does_not_start(sandbox):
    """The start limit of the unit, used up by the crash loop, refuses a manual start."""
    proc, calls = sandbox("rebuild-venv.sh", SYSTEMCTL_FAIL="start")
    assert proc.returncode != 0
    assert "could not start" in proc.stderr and "did not start either" in proc.stderr
    assert (sandbox.repo / ".venv" / "OLD-MARKER").exists()
    start = calls.index("systemctl --user start music-adder")
    assert "systemctl --user reset-failed music-adder" in calls[:start]


@pytest.mark.parametrize("name", ["HUP", "TERM"])
def test_an_interrupted_rebuild_restores_the_old_venv(sandbox, name):
    """The ssh session dropped while pip was working."""
    proc, calls = sandbox("rebuild-venv.sh", PIP_SIGNAL=name)
    assert proc.returncode != 0 and "interrupted" in proc.stderr
    assert (sandbox.repo / ".venv" / "OLD-MARKER").exists()
    assert calls[-1] == "systemctl --user start music-adder"


@pytest.mark.parametrize("args", [[], ["--force"]])
def test_after_a_killed_rebuild_the_good_venv_is_not_lost(sandbox, args):
    """SIGKILL or a power cut: no trap runs, only the mark in the half-built venv is left."""
    proc, _ = sandbox("rebuild-venv.sh", PIP_SIGNAL="KILL")
    assert proc.returncode != 0
    assert (sandbox.repo / ".venv.old" / "OLD-MARKER").exists()
    proc, _ = sandbox("rebuild-venv.sh", *args)
    assert proc.returncode == 0, proc.stderr
    assert "nothing to do" not in proc.stdout
    assert (sandbox.repo / ".venv.old" / "OLD-MARKER").exists()


def test_a_restored_venv_whose_python_is_gone_is_reported(sandbox):
    """After an upgrade the old venv points at a Python that is no longer there."""
    (sandbox.repo / ".venv" / "bin" / "python").unlink()
    proc, _ = sandbox("rebuild-venv.sh", PIP_FAIL="all")
    assert proc.returncode != 0
    assert "does not start" in proc.stderr


def test_the_nightly_pass_measures_everything_the_player_relies_on():
    """16.12.2026: шаг boundaries.py добавили руками в установленный юнит, а не в
    шаблон, и первая же установка его стёрла бы молча — порядок «как диджей»
    перестал бы узнавать новые треки."""
    text = (REPO / "deploy" / "music-analysis.service.template").read_text()
    steps = re.findall(r"^ExecStart=.*/scripts/(\w+)\.py", text, re.M)
    assert steps == [
        "analyze_audio",
        "embed_audio",
        "boundaries",
        "ear_check",
        "time_lyrics",
        "replaygain",
    ]
    for step in steps:
        assert (REPO / "scripts" / f"{step}.py").is_file()
    # Без «-» сбой шага отменяет всё, что после него: так можно только последнему.
    stopping = re.findall(r'^ExecStart="[^"]*" "[^"]*/scripts/(\w+)\.py"', text, re.M)
    assert stopping == ["replaygain"]


# ---------------------------------------------------------------------------
# deploy.sh: ждёт тишины, выкладывает, возвращает прежнее (ревью 20.12, п. 30)


@pytest.fixture
def live(sandbox):
    """Живая папка — настоящий git: main выложен, work на одну правку впереди."""
    repo = sandbox.repo

    def git(*args):
        who = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        done = subprocess.run(
            ["git", "-C", str(repo), *who, *args], capture_output=True, text=True, check=True
        )
        return done.stdout.strip()

    (repo / ".gitignore").write_text(".venv\nadder/adder.db*\nadder/.env\nadder/snapshots\ntrash\n")
    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-qm", "старое")
    git("branch", "work")
    git("checkout", "-q", "work")
    (repo / "new.txt").write_text("новое\n")
    git("add", "-A")
    git("commit", "-qm", "новое")
    git("checkout", "-q", "main")

    def now_playing(playing, age=0.0):
        state = json.dumps({"playing": playing, "updated": time.time() - age})
        with sqlite3.connect(repo / "adder" / "adder.db") as con:
            con.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")
            con.execute("INSERT OR REPLACE INTO settings VALUES('handoff_now', ?)", (state,))

    now_playing(False)
    return types.SimpleNamespace(run=sandbox, repo=repo, git=git, now_playing=now_playing)


def test_deploy_moves_to_the_new_code_and_restarts_once(live):
    proc, calls = live.run("deploy.sh")
    assert proc.returncode == 0, proc.stderr
    assert (live.repo / "new.txt").exists()
    assert live.git("rev-parse", "main") == live.git("rev-parse", "work")
    assert calls.count("systemctl --user restart music-adder") == 1
    assert not (live.repo / "adder" / "snapshots" / "deploy.begun").exists()


def test_deploy_puts_the_old_code_back_when_the_new_one_does_not_answer(live):
    old = live.git("rev-parse", "main")
    # /health отвечает, только когда новой правки в папке нет.
    (live.repo.parent / "stubs" / "curl").write_text(
        STUB + f'[[ -e "{live.repo}/new.txt" ]] && printf 503 || printf 200\n'
    )
    proc, calls = live.run("deploy.sh")
    assert proc.returncode == 1
    assert f"работает прежняя {old[:7]}" in proc.stdout
    assert live.git("rev-parse", "HEAD") == old and not (live.repo / "new.txt").exists()
    assert live.git("rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert calls.count("systemctl --user restart music-adder") == 2


def test_deploy_installs_packages_only_when_their_list_changed(live):
    shutil.copy(live.repo.parent / "stubs" / "venv-pip", live.repo / ".venv" / "bin" / "pip")
    pip = "pip install -q -c requirements-lock.txt -r"
    proc, calls = live.run("deploy.sh")
    assert proc.returncode == 0 and not [c for c in calls if pip in c]

    live.git("checkout", "-q", "work")
    (live.repo / "adder" / "requirements.txt").write_text("fastapi\nновый-пакет\n")
    live.git("commit", "-qam", "пакет")
    live.git("checkout", "-q", "main")
    proc, calls = live.run("deploy.sh")
    assert proc.returncode == 0, proc.stdout
    asked = [i for i, c in enumerate(calls) if pip in c]
    restarted = [i for i, c in enumerate(calls) if "restart music-adder" in c]
    assert len(asked) == 1 and calls[asked[0]].endswith("adder/requirements.txt")
    assert asked[0] < restarted[-1]


def test_deploy_says_when_the_old_code_does_not_answer_either(live):
    proc, _ = live.run("deploy.sh", CURL_CODE="503")
    assert proc.returncode == 1 and "нужна починка руками" in proc.stdout


def test_deploy_does_not_cut_the_music(live):
    live.now_playing(True)
    proc, calls = live.run("deploy.sh", WAIT_MINUTES="1")
    assert proc.returncode == 2 and "ничего не выложено" in proc.stderr
    assert not (live.repo / "new.txt").exists()
    assert calls.count("sleep 15") == 4 and not [c for c in calls if "restart" in c]

    proc, _ = live.run("deploy.sh", "--now")
    assert proc.returncode == 0 and (live.repo / "new.txt").exists()


def test_a_player_silent_for_a_minute_does_not_hold_the_deploy(live):
    live.now_playing(True, age=90)
    proc, _ = live.run("deploy.sh")
    assert proc.returncode == 0, proc.stderr


def test_deploy_that_stops_before_the_restart_leaves_the_service_alone(live):
    old = live.git("rev-parse", "main")
    (live.repo / "adder" / ".env").write_text("API_TOKEN=\n")
    proc, calls = live.run("deploy.sh")
    assert proc.returncode == 1 and "её не трогали" in proc.stdout
    assert live.git("rev-parse", "HEAD") == old and not [c for c in calls if "restart" in c]


def test_units_written_before_the_failure_are_put_back(live):
    """install.sh записал новые юниты и упал до перезапуска: со старым кодом
    ночью пошли бы новые (рецензия 23.12)."""
    units = live.run.home / ".config" / "systemd" / "user"
    assert live.run("install.sh")[0].returncode == 0
    before = (units / "music-analysis.service").read_text()
    live.git("checkout", "-q", "work")
    with open(live.repo / "deploy" / "music-analysis.service.template", "a") as unit:
        unit.write("# новый юнит\n")
    live.git("commit", "-qam", "юнит")
    live.git("checkout", "-q", "main")
    (live.repo.parent / "stubs" / "systemctl").write_text(
        STUB + '[[ " $* " != *" enable music-adder "* ]]\n'
    )
    proc, _ = live.run("deploy.sh")
    assert proc.returncode == 1 and "её не трогали" in proc.stdout
    assert (units / "music-analysis.service").read_text() == before


def test_a_deploy_cut_by_a_reboot_still_knows_where_to_return(live):
    """Перемотали и пропало питание: код уже новый, а встал ли он — неизвестно."""
    old = live.git("rev-parse", "main")
    snapshots = live.repo / "adder" / "snapshots"
    snapshots.mkdir(exist_ok=True)
    (snapshots / "deploy.begun").write_text(old + "\n")
    live.git("merge", "-q", "--ff-only", "work")
    (live.repo.parent / "stubs" / "curl").write_text(
        STUB + f'[[ -e "{live.repo}/new.txt" ]] && printf 503 || printf 200\n'
    )
    proc, _ = live.run("deploy.sh")
    assert proc.returncode == 1 and f"работает прежняя {old[:7]}" in proc.stdout
    assert live.git("rev-parse", "HEAD") == old
    assert not (snapshots / "deploy.begun").exists()


def test_an_install_by_hand_settles_a_cut_deploy(live):
    """Оборванную выкладку доставили руками: метка увела бы следующий откат назад на две."""
    begun = live.repo / "adder" / "snapshots" / "deploy.begun"
    begun.parent.mkdir(exist_ok=True)
    begun.write_text(live.git("rev-parse", "main") + "\n")
    assert live.run("install.sh", CURL_CODE="503")[0].returncode == 1 and begun.exists()
    assert live.run("install.sh")[0].returncode == 0 and not begun.exists()


def test_a_dropped_connection_does_not_stop_the_deploy_halfway(live):
    """Связь рвётся в самом перезапуске: сигнал скрипту и закрытый вывод."""
    (live.repo.parent / "stubs" / "curl").write_text(
        STUB + f'[[ -e "{live.repo}/new.txt" ]] && printf 503 || printf 200\n'
    )
    (live.repo.parent / "stubs" / "systemctl").write_text(
        STUB
        + """if [[ " $* " == *" restart "* ]]; then
  main="$(ps -o ppid= -p "$PPID" | tr -d ' ')"
  kill -HUP "$main" "$PPID"; kill -TERM "$main" "$PPID"; kill -PIPE "$main" "$PPID"
fi
exit 0
"""
    )
    old = live.git("rev-parse", "main")
    proc, calls = live.run("deploy.sh")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert live.git("rev-parse", "HEAD") == old
    assert calls.count("systemctl --user restart music-adder") == 2
    log = (live.repo / "adder" / "snapshots" / "deploy.log").read_text()
    assert f"работает прежняя {old[:7]}" in log


def test_two_deploys_do_not_run_at_once(live):
    lock = live.repo / "adder" / "snapshots" / "deploy.lock"
    lock.parent.mkdir(exist_ok=True)
    with open(lock, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        proc, calls = live.run("deploy.sh")
    assert proc.returncode == 1 and "уже идёт" in proc.stderr and calls == []


def test_what_changed_while_waiting_is_noticed(live):
    """За полчаса ожидания папку поправили руками — возврат кода задел бы правку."""
    live.now_playing(True, age=57)
    (live.repo.parent / "stubs" / "sleep").write_text(
        STUB + f'echo "# руками" >> "{live.repo}/deploy/backup.sh"; exec /usr/bin/sleep 4\n'
    )
    proc, calls = live.run("deploy.sh")
    assert proc.returncode == 1 and "незакоммиченные" in proc.stderr
    assert not (live.repo / "new.txt").exists() and not [c for c in calls if "restart" in c]


def test_deploy_leaves_uncommitted_edits_alone(live):
    (live.repo / "deploy" / "backup.sh").write_text("# правка руками\n")
    proc, calls = live.run("deploy.sh")
    assert proc.returncode == 1 and "незакоммиченные" in proc.stderr
    assert (live.repo / "deploy" / "backup.sh").read_text() == "# правка руками\n"
    assert not [c for c in calls if "restart" in c]


def test_deploy_refuses_a_branch_that_went_another_way(live):
    (live.repo / "own.txt").write_text("x\n")
    live.git("add", "own.txt")
    live.git("commit", "-qm", "своё")
    proc, calls = live.run("deploy.sh")
    assert proc.returncode == 1 and not (live.repo / "new.txt").exists()
    assert not [c for c in calls if "restart" in c]
