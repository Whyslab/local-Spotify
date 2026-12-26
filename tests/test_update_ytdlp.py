"""The weekly yt-dlp update: upgrade, probe, roll back when the new one is broken."""

import importlib.util
import re
import subprocess
from pathlib import Path

import pytest
from packaging.requirements import Requirement

from adder import notify as notifications

spec = importlib.util.spec_from_file_location(
    "update_ytdlp", Path(__file__).resolve().parents[1] / "scripts" / "update_ytdlp.py"
)
update_ytdlp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(update_ytdlp)


class World:
    """Installed versions, what pip is asked to do, and which versions can read YouTube."""

    def __init__(self, installed, latest, working):
        self.installed = dict(installed)
        self.latest = latest
        self.working = set(working)
        self.pip_calls = []
        self.notes = []

    def versions(self):
        return dict(self.installed)

    def pip(self, *args):
        self.pip_calls.append(args)
        if args[0] == "--upgrade":
            self.installed.update(self.latest)
        else:
            for pin in args:
                name, version = pin.split("==")
                self.installed[name] = version

    def probe(self):
        ok = self.installed["yt-dlp"] in self.working
        return ok, "" if ok else "ERROR: [youtube] jNQXAC9IVRw: Sign in to confirm"

    def notify(self, summary, body, urgent=False):
        self.notes.append(summary)


@pytest.fixture()
def world(monkeypatch):
    def make(installed, latest, working):
        w = World(installed, latest, working)
        for name in ("versions", "pip", "probe", "notify"):
            monkeypatch.setattr(update_ytdlp, name, getattr(w, name))
        monkeypatch.setattr(update_ytdlp, "wait_for_network", lambda *a: True)
        return w

    return make


OLD = {"yt-dlp": "2026.8.19", "yt-dlp-ejs": "0.8.0"}
NEW = {"yt-dlp": "2026.9.20", "yt-dlp-ejs": "0.8.1"}


def test_nothing_new_means_no_probe(world):
    w = world(OLD, OLD, working=[])

    assert update_ytdlp.update() == 0
    assert w.installed == OLD
    assert w.notes == []


def test_a_working_new_version_is_kept(world):
    w = world(OLD, NEW, working=[NEW["yt-dlp"]])

    assert update_ytdlp.update() == 0
    assert w.installed == NEW


def test_a_broken_new_version_is_rolled_back(world):
    w = world(OLD, NEW, working=[OLD["yt-dlp"]])

    # Handled and reported once by its own notice: not also a unit failure.
    assert update_ytdlp.update() == 0
    assert w.installed == OLD
    assert w.pip_calls[-1] == ("yt-dlp==2026.8.19", "yt-dlp-ejs==0.8.0")
    # yt-dlp-ejs ставит сам yt-dlp: порознь она ушла бы вперёд, а чужую он не берёт.
    assert w.pip_calls[0] == ("--upgrade", "yt-dlp[default]")
    assert w.notes == ["yt-dlp: обновление откатено"]


def test_when_both_fail_youtube_is_blamed_not_the_update(world):
    w = world(OLD, NEW, working=[])

    assert update_ytdlp.update() == 0
    assert w.installed == OLD
    assert w.notes == ["yt-dlp: YouTube недоступен"]


def test_no_network_skips_the_week_quietly(world, monkeypatch):
    w = world(OLD, NEW, working=[NEW["yt-dlp"]])
    monkeypatch.setattr(update_ytdlp, "wait_for_network", lambda *a: False)

    assert update_ytdlp.update() == 0
    assert w.installed == OLD and w.pip_calls == [] and w.notes == []


def test_a_pip_failure_fails_the_unit_without_a_traceback(world, monkeypatch):
    world(OLD, NEW, working=[])

    def broken(*args):
        raise subprocess.CalledProcessError(1, ["pip"], stderr="ERROR: No matching distribution")

    monkeypatch.setattr(update_ytdlp, "pip", broken)
    assert update_ytdlp.update() == 1


def test_the_upgrade_keeps_to_the_pins_in_requirements(monkeypatch):
    seen = []
    monkeypatch.setattr(
        update_ytdlp.subprocess,
        "run",
        lambda cmd, **kw: seen.append(Path(cmd[cmd.index("-c") + 1]).read_text(encoding="utf-8")),
    )
    update_ytdlp.pip("--upgrade", "yt-dlp")
    pins = [Requirement(x) for x in (y.split("#")[0].strip() for y in seen[0].splitlines()) if x]
    ours = [x.split("#")[0].strip() for x in update_ytdlp.CONSTRAINTS.read_text().splitlines()]
    assert [str(p.specifier) for p in pins] == [str(Requirement(x).specifier) for x in ours if x]
    # Дополнения («[default]») в списке ограничений pip не принимает.
    assert not any(p.extras for p in pins)


def test_next_years_yt_dlp_is_allowed():
    """Версия yt-dlp — дата: «<2027» с января молча остановила бы обновления."""
    lines = [
        line.split("#")[0].strip() for line in update_ytdlp.CONSTRAINTS.read_text().splitlines()
    ]
    pin = next(Requirement(line) for line in lines if re.match(r"yt-dlp\b(?!-)", line))
    assert "2027.1.5" in pin.specifier and "2031.1.1" in pin.specifier
    assert "2025.1.1" not in pin.specifier


def test_the_note_is_out_before_the_script_ends(monkeypatch):
    """notify.send показывает из фонового потока: скрипт кончался раньше него."""
    shown = []
    monkeypatch.setattr(notifications, "night", lambda title, text: shown.append(title))
    monkeypatch.setattr(notifications, "send", lambda *a, **k: None)
    update_ytdlp.notify("Обновление откатено", "почему")
    assert shown == ["Обновление откатено"]


def test_the_unit_may_queue_the_note():
    """Без экрана sys-notify кладёт заметку в свою очередь: юнит без права
    записи туда терял «обновление откатено» молча."""
    unit = (update_ytdlp.REPO / "deploy" / "music-ytdlp-update.service.template").read_text()
    assert "\nReadWritePaths=-%h/.local/state/sys-checks\n" in unit
