"""tools/live_guard.py и start-live.bat: запуск на реальном счёте только при mode: LIVE и реальном счёте в MT5.
Без терминала: MetaTrader5 подменяется заглушкой."""
import os
import re
import shutil
import sys
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import live_guard as lg  # noqa: E402


# ---------------------------------------------------------------- config

@pytest.fixture
def proj(tmp_path):
    (tmp_path / "config").mkdir()
    shutil.copy(os.path.join(ROOT, "config", "config.example.yaml"), tmp_path / "config" / "config.yaml")
    return tmp_path


def set_mode(proj, mode, live):
    p = proj / "config" / "config.yaml"
    text = re.sub(r"(?m)^mode:[ \t]*\S+", f"mode: {mode}", p.read_text(encoding="utf-8"), count=1)
    text = re.sub(r"(?m)^live_enabled:[ \t]*\S+", f"live_enabled: {live}", text, count=1)
    p.write_text(text, encoding="utf-8")


def test_config_live_ok(proj, capsys):
    set_mode(proj, "LIVE", "true")
    assert lg.check_config(str(proj)) == 0
    assert "Режим в config: LIVE" in capsys.readouterr().out


def test_config_demo_refused(proj, capsys):
    set_mode(proj, "DEMO", "false")
    assert lg.check_config(str(proj)) == 3
    out = capsys.readouterr().out
    assert "для демо используйте start.bat" in out.lower() and "mode: LIVE" in out


def test_config_live_without_live_enabled_is_error(proj):
    set_mode(proj, "LIVE", "false")              # загрузчик конфига сам запрещает такую пару
    assert lg.check_config(str(proj)) == 1


def test_config_missing(tmp_path):
    assert lg.check_config(str(tmp_path)) == 1


# ---------------------------------------------------------------- счёт в MT5

class FakeMT5:
    def __init__(self, trade_mode=2, init_ok=True, account=True):
        self.trade_mode, self.init_ok, self.has_account = trade_mode, init_ok, account
        self.init_kwargs = None
        self.shutdown_called = False
        self.orders = []

    def initialize(self, **kw):
        self.init_kwargs = kw
        return self.init_ok

    def account_info(self):
        if not self.has_account:
            return None
        return SimpleNamespace(login=123456, server="Exness-MT5Real8", trade_mode=self.trade_mode,
                               currency="USD", balance=500.0)

    def order_send(self, *a, **k):                # проверка не должна отправлять ордера
        self.orders.append(a)

    def shutdown(self):
        self.shutdown_called = True


def run(mt5, monkeypatch, tmp_path, env=None):
    for k in ("MT5_PATH", "MT5_LOGIN", "MT5_PASSWORD", "MT5_SERVER"):
        monkeypatch.delenv(k, raising=False)
    for k, v in (env or {}).items():
        monkeypatch.setenv(k, v)
    return lg.check_account(mt5, root=str(tmp_path), load_env=lambda p: None)


def test_real_account_ok(monkeypatch, tmp_path, capsys):
    m = FakeMT5(trade_mode=2)
    assert run(m, monkeypatch, tmp_path) == 0
    out = capsys.readouterr().out
    assert "тип: РЕАЛЬНЫЙ" in out and "Exness-MT5Real8" in out
    assert m.shutdown_called and m.orders == []


@pytest.mark.parametrize("mode,name", [(0, "ДЕМО"), (1, "КОНКУРСНЫЙ")])
def test_demo_account_refused(monkeypatch, tmp_path, capsys, mode, name):
    m = FakeMT5(trade_mode=mode)
    assert run(m, monkeypatch, tmp_path) == 3
    out = capsys.readouterr().out
    assert f"тип: {name}" in out and "ОТКАЗ" in out and m.shutdown_called


def test_no_connection(monkeypatch, tmp_path, capsys):
    assert run(FakeMT5(init_ok=False), monkeypatch, tmp_path) == 1
    assert "Нет связи с MetaTrader 5" in capsys.readouterr().out


def test_not_logged_in(monkeypatch, tmp_path, capsys):
    assert run(FakeMT5(account=False), monkeypatch, tmp_path) == 1
    assert "вход в счёт не выполнен" in capsys.readouterr().out


def test_connects_like_the_bot(monkeypatch, tmp_path, capsys):
    m = FakeMT5()
    run(m, monkeypatch, tmp_path, {"MT5_PATH": r"C:\MT5\terminal64.exe", "MT5_LOGIN": "777",
                                   "MT5_PASSWORD": "pw-secret", "MT5_SERVER": "Exness-Real"})
    assert m.init_kwargs == {"path": r"C:\MT5\terminal64.exe", "login": 777, "password": "pw-secret",
                             "server": "Exness-Real"}
    assert "pw-secret" not in capsys.readouterr().out


def test_cli_unknown_command():
    assert lg.main(["что-то"]) == 2


# ---------------------------------------------------------------- start-live.bat

def bat():
    with open(os.path.join(ROOT, "start-live.bat"), encoding="utf-8") as f:
        return f.read()


def test_start_live_runs_guards_before_bot():
    t = bat()
    i_cfg = t.index("live_guard.py config")
    i_acc = t.index("live_guard.py account")
    i_ask = t.index("choice /C YN")
    i_bot = t.index("-m bot.main")
    assert i_cfg < i_acc < i_ask < i_bot
    assert "if errorlevel 2 goto cancelled" in t


def test_start_live_labels_exist():
    t = bat()
    labels = {m.lower() for m in re.findall(r"(?m)^:(\w+)", t)}
    refs = {m.lower() for m in re.findall(r"(?i)\bgoto\s+:?(\w+)", t)}
    assert refs <= labels


def test_start_bat_still_refuses_live():
    with open(os.path.join(ROOT, "start.bat"), encoding="utf-8") as f:
        assert "guard-demo" in f.read()
