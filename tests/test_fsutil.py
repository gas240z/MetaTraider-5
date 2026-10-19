"""Атомарная запись при блокировке файла другим процессом (Windows WinError 5/32)."""
import json
import os

import pytest

from bot import fsutil
from bot.fsutil import atomic_write_json, replace_with_retry
from bot.logger import JsonLogger
from bot.state import BotState, StateStore


class FlakyReplace:
    """os.replace, который первые n раз падает как в Windows при открытом файле."""

    def __init__(self, fails):
        self.fails = fails
        self.calls = 0
        self.real = os.replace

    def __call__(self, src, dst):
        self.calls += 1
        if self.calls <= self.fails:
            raise PermissionError(5, "Отказано в доступе")
        return self.real(src, dst)


def test_replace_retries_then_succeeds(tmp_path, monkeypatch):
    flaky = FlakyReplace(3)
    monkeypatch.setattr(fsutil.os, "replace", flaky)
    p = tmp_path / "a.json"
    atomic_write_json(str(p), {"x": 1})
    assert json.loads(p.read_text(encoding="utf-8")) == {"x": 1} and flaky.calls == 4


def test_replace_gives_up_and_cleans_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(fsutil.os, "replace", FlakyReplace(10_000))
    monkeypatch.setattr(fsutil, "REPLACE_DELAY_SEC", 0.0)
    with pytest.raises(PermissionError):
        atomic_write_json(str(tmp_path / "a.json"), {"x": 1})
    assert os.listdir(tmp_path) == []


def test_replace_with_retry_counts_sleeps(tmp_path, monkeypatch):
    src = tmp_path / "s"
    src.write_text("1")
    slept = []
    monkeypatch.setattr(fsutil.os, "replace", FlakyReplace(2))
    replace_with_retry(str(src), str(tmp_path / "d"), sleep=slept.append)
    assert len(slept) == 2 and (tmp_path / "d").read_text() == "1"


def test_state_save_survives_locked_file(tmp_path, monkeypatch):
    """Регрессия: дашборд читает state.json в момент записи -> раньше срабатывал kill-switch."""
    store = StateStore(str(tmp_path / "state" / "state.json"))
    store.save(BotState())
    monkeypatch.setattr(fsutil.os, "replace", FlakyReplace(5))
    st = BotState()
    st.global_.paused = True
    store.save(st)
    assert store.load().global_.paused is True


def test_bot_cycle_survives_locked_files(tmp_path, monkeypatch):
    from test_ui import UIEnv
    e = UIEnv(tmp_path)
    e.bot.start()
    flaky = FlakyReplace(4)
    monkeypatch.setattr(fsutil.os, "replace", flaky)
    for _ in range(3):
        assert e.bot.run_cycle() is True
    assert not e.bot.kill.active and len(e.orders()) == 1


def test_log_rotation_failure_does_not_raise(tmp_path, monkeypatch):
    log = JsonLogger(str(tmp_path / "l.jsonl"), max_bytes=10, backups=2)
    log.log("event", a=1)
    monkeypatch.setattr(fsutil.os, "replace", FlakyReplace(10_000))
    monkeypatch.setattr(fsutil, "REPLACE_DELAY_SEC", 0.0)
    log.log("event", a=2)          # повернуть не удалось — запись всё равно идёт
    lines = (tmp_path / "l.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
