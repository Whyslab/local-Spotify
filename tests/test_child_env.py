"""Секреты службы не доходят до дочерних программ (yt-dlp, ffmpeg)."""

import ast
import sys
import threading
from pathlib import Path

from adder import ingest, runtime

SECRETS = {
    "API_TOKEN": "a",
    "LISTENBRAINZ_TOKEN": "b",
    "MY_SECRET": "c",
    "SOME_API_KEY": "d",
    "DB_PASSWORD": "e",
    "lower_token": "f",
}


def test_child_env_drops_secrets_and_keeps_the_rest(monkeypatch):
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy:3128")
    monkeypatch.setenv("LANG", "ru_RU.UTF-8")

    env = runtime.child_env({"EXTRA": "1"})

    assert not set(SECRETS) & set(env)
    assert env["HTTPS_PROXY"] == "http://proxy:3128"
    assert env["LANG"] == "ru_RU.UTF-8"
    assert env["EXTRA"] == "1"
    assert "PATH" in env


def test_yt_dlp_really_starts_without_the_secrets(monkeypatch):
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    # Флаг остановки — общий на процесс: тест раньше в прогоне мог оставить его
    # поднятым, и run_yt_dlp выходил бы с ShutdownRequested.
    monkeypatch.setattr(runtime, "shutdown_event", threading.Event())
    code = "import os; print(','.join(sorted(os.environ)))"

    done = ingest.run_yt_dlp([sys.executable, "-c", code], timeout=30)

    seen = set(done.stdout.strip().split(","))
    assert not set(SECRETS) & seen
    assert "PATH" in seen
    assert "XDG_CACHE_HOME" in seen


# Эти два запускают собственные скрипты службы: те импортируют adder.config,
# а он без API_TOKEN не стартует.
OWN_PYTHON_CHILDREN = {"analysis.py", "transitions.py"}


def test_every_external_program_is_started_with_the_filtered_environment():
    """Новый subprocess без env= вернул бы утечку: ловим его по тексту кода."""
    missing = []
    for source in sorted((Path(runtime.__file__).parent).glob("*.py")):
        if source.name in OWN_PYTHON_CHILDREN:
            continue
        spawns = [
            node
            for node in ast.walk(ast.parse(source.read_text()))
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("run", "Popen", "check_output", "call")
            and getattr(node.func.value, "id", "") == "subprocess"
        ]
        missing += [
            f"{source.name}:{node.lineno}"
            for node in spawns
            if not any(kw.arg == "env" for kw in node.keywords)
        ]
    assert not missing
