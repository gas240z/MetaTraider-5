"""Модуль 4: API дашборда, безопасность, команды, независимость от торгового цикла."""
import json
import os
import subprocess
import sys
import time

import pytest
from fastapi.testclient import TestClient

from builders import eurusd_buy_series
from fakes import BAR_TIME, SERVER_NOW, UTC_NOW, FakeGateway, deal, make_cfg
from bot import mt5const as C
from bot.control import control_path, read_command, write_command
from bot.logger import JsonLogger
from bot.main import Bot
from bot.notifier import TelegramNotifier
from bot.snapshot import candles_path, snapshot_path
from bot.state import StateStore
from bot.ui import readers
from bot.ui.app import create_app

TOKEN = "ui-token-0123456789abcdef"


class UIEnv:
    def __init__(self, tmp_path):
        self.cfg = make_cfg(lambda r: r["runtime"].update(
            state_file=str(tmp_path / "state" / "state.json"), log_file=str(tmp_path / "logs" / "bot.jsonl")))
        self.gw = FakeGateway()
        self.gw.candles["EURUSD"] = eurusd_buy_series(BAR_TIME)
        self.log = JsonLogger(self.cfg.runtime.log_file)
        self.notifier = TelegramNotifier(self.log, "DEMO", token="", chat_id="")   # алерты только в лог
        self.store = StateStore(self.cfg.runtime.state_file)
        self.bot = Bot(self.cfg, self.gw, self.store, self.log, self.notifier, sleep=lambda s: None,
                       executor_sleep=lambda s: None)

    def client(self, token=None, clock=time.time, host="127.0.0.1:8765"):
        app = create_app(self.cfg.runtime.state_file, self.cfg.runtime.log_file, token, clock=clock)
        return TestClient(app, base_url=f"http://{host}")

    def orders(self):
        return [r for r in self.gw.sent if "position" not in r]


@pytest.fixture
def env(tmp_path):
    e = UIEnv(tmp_path)
    e.bot.start()
    e.bot.run_cycle()          # сигнал BUY -> позиция EURUSD, snapshot, свечи, лог
    return e


# ---------------------------------------------------------------- read endpoints

def test_status(env):
    s = env.client().get("/api/status").json()
    assert s["bot_status"] == "running" and s["stale"] is False
    assert s["mode"] == "DEMO" and s["live_enabled"] is False
    assert s["account"]["equity"] == 1000.0 and s["account"]["type"] == "DEMO"
    assert s["server_time"] == SERVER_NOW + 1          # время тика + его возраст
    d = s["day"]
    assert d["limit"] == 40.0 and d["open_risk"] == pytest.approx(9.9) and d["budget_used"] == pytest.approx(9.9)
    assert s["trades_today"] == 1 and s["consecutive_sl"] == 0 and s["max_consecutive_sl"] == 3
    assert s["control_enabled"] is False and s["pending_command"] is None
    assert s["kill_switch"]["active"] is False and s["paused"] is False


def test_symbols(env):
    syms = {s["symbol"]: s for s in env.client().get("/api/symbols").json()["symbols"]}
    e = syms["EURUSD"]
    assert e["rsi"] == pytest.approx(23.64, abs=0.01) and e["zone"] == "BUY"
    assert e["spread"] == 10 and e["max_spread"] == 20 and e["status"] == "active"
    assert e["last_signal"]["direction"] == "BUY" and e["last_signal"]["bar_time"] == BAR_TIME
    assert e["last_risk"]["approved"] is True and e["last_risk"]["execution"] == "opened"
    assert syms["GBPUSD"]["status"] == "no_data"
    assert syms["USDJPY"]["status"] == "no_data" and syms["USDJPY"]["enabled"] is True
    assert syms["DJI"]["status"] == "disabled" and syms["DJI"]["enabled"] is False


def test_symbol_spread_block_status(env):
    env.bot.state.sym("GBPUSD").spread_blocked_day = env.bot.state.global_.day
    env.bot.write_snapshot()
    syms = {s["symbol"]: s for s in env.client().get("/api/symbols").json()["symbols"]}
    assert syms["GBPUSD"]["status"] == "spread_blocked"


def test_positions_and_trades(env):
    env.gw.deal_list = [deal(11, C.DEAL_ENTRY_IN, comment="k"), deal(12, C.DEAL_ENTRY_OUT, C.DEAL_REASON_TP, 49.5)]
    env.bot.write_snapshot()
    c = env.client()
    pos = c.get("/api/positions").json()["positions"]
    assert len(pos) == 1
    p = pos[0]
    assert (p["symbol"], p["direction"], p["volume"], p["sl"]) == ("EURUSD", "BUY", 0.03, 1.0768)
    assert p["risk_usd"] == pytest.approx(9.9)
    trades = c.get("/api/trades").json()["trades"]
    assert [t["entry"] for t in trades] == ["IN", "OUT"] and trades[1]["reason"] == "TP"
    assert trades[1]["profit"] == 49.5


def test_decisions(env):
    d = env.client().get("/api/decisions").json()["decisions"]
    assert len(d) == 1 and d[0]["symbol"] == "EURUSD" and d[0]["approved"] is True
    assert [c["name"] for c in d[0]["checks"]][0] == "bot_state"
    assert [c["status"] for c in d[0]["checks"]] == ["pass"] * 12


def test_decisions_rejected_show_fail_and_skip(tmp_path):
    e = UIEnv(tmp_path)
    e.bot.state.global_.paused = True
    e.bot.start()
    e.bot.run_cycle()
    d = e.client().get("/api/decisions").json()["decisions"][0]
    assert d["approved"] is False and d["failed_check"] == "bot_state"
    assert d["checks"][0]["status"] == "fail" and {c["status"] for c in d["checks"][1:]} == {"skip"}
    assert e.orders() == []


def test_events_and_level_filter(env):
    c = env.client()
    ev = c.get("/api/events").json()["events"]
    names = [e["event"] for e in ev]
    assert "position_opened" in names and "bot_started" in names
    assert ev[0]["ts"] >= ev[-1]["ts"]                         # новые сверху
    opened = [e for e in ev if e["event"] == "position_opened"][0]
    assert opened["text"].startswith("[DEMO] ПОЗИЦИЯ ОТКРЫТА · EURUSD BUY")
    warn = c.get("/api/events?level=WARNING").json()["events"]
    assert warn and all(e["level"] in ("WARNING", "ERROR", "CRITICAL") for e in warn)
    assert "position_opened" not in [e["event"] for e in warn]


def test_candles(env):
    c = env.client()
    d = c.get("/api/candles/EURUSD").json()
    assert d["symbol"] == "EURUSD" and d["timeframe"] == "H1" and d["last_bar_time"] == BAR_TIME
    assert 0 < len(d["candles"]) <= 300 and d["candles"][-1]["time"] == BAR_TIME
    assert d["rsi"][-1]["value"] == pytest.approx(23.64, abs=0.01)
    assert {"time": BAR_TIME, "signal": "BUY", "rsi": pytest.approx(23.64, abs=0.01)} in d["markers"]
    assert d["zones"] == {"buy": [20.0, 30.0], "sell": [70.0, 80.0]}
    assert c.get("/api/candles/GBPUSD").status_code == 404
    assert c.get("/api/candles/..%2F..%2Fstate").status_code == 404
    assert c.get("/api/candles/a%20b").status_code == 404


def test_index_static_and_security_headers(env):
    c = env.client()
    r = c.get("/")
    assert r.status_code == 200 and "MetaTraider" in r.text
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"
    assert c.get("/static/vendor/lightweight-charts.standalone.production.js").status_code == 200
    assert c.get("/static/app.js").status_code == 200
    assert c.get("/api/status").headers["cache-control"] == "no-store"
    assert c.get("/docs").status_code == 404 and c.get("/openapi.json").status_code == 404


# ---------------------------------------------------------------- host / CORS

@pytest.mark.parametrize("host,code", [
    ("127.0.0.1:8765", 200), ("localhost:8765", 200), ("localhost", 200), ("LOCALHOST:1", 200),
    ("evil.com", 400), ("127.0.0.1.evil.com", 400), ("0.0.0.0:8765", 400), ("[::1]:8765", 400),
    ("192.168.1.5:8765", 400),
])
def test_host_header(env, host, code):
    assert env.client().get("/api/status", headers={"host": host}).status_code == code


def test_no_cors_headers(env):
    r = env.client().get("/api/status", headers={"Origin": "http://evil.com"})
    assert "access-control-allow-origin" not in r.headers
    pre = env.client().options("/api/control", headers={"Origin": "http://evil.com",
                                                        "Access-Control-Request-Method": "POST"})
    assert "access-control-allow-origin" not in pre.headers


# ---------------------------------------------------------------- control

def test_control_disabled_without_token(env):
    r = env.client().post("/api/control", json={"command": "pause"}, headers={"X-Control-Token": "x"})
    assert r.status_code == 403 and "UI_CONTROL_TOKEN" in r.json()["detail"]
    assert read_command(control_path(env.cfg.runtime.state_file)) is None


@pytest.mark.parametrize("headers,body,code", [
    ({}, {"command": "pause"}, 401),
    ({"X-Control-Token": "wrong"}, {"command": "pause"}, 403),
    ({"X-Control-Token": TOKEN + "x"}, {"command": "pause"}, 403),
    ({"X-Control-Token": TOKEN}, {"command": "unlock"}, 400),
    ({"X-Control-Token": TOKEN}, {"command": "open_buy"}, 400),
    ({"X-Control-Token": TOKEN}, {"command": "kill_switch"}, 400),
    ({"X-Control-Token": TOKEN}, {"command": "kill_switch", "confirm": "yes"}, 400),
])
def test_control_rejections(env, headers, body, code):
    r = env.client(token=TOKEN).post("/api/control", json=body, headers=headers)
    assert r.status_code == code
    assert read_command(control_path(env.cfg.runtime.state_file)) is None


def test_pause_resume_flow_and_no_reprocessing(env):
    c = env.client(token=TOKEN)
    r = c.post("/api/control", json={"command": "pause"}, headers={"X-Control-Token": TOKEN})
    assert r.status_code == 200
    cmd_id = r.json()["id"]
    s = c.get("/api/status").json()
    assert s["control_enabled"] is True and s["pending_command"]["command"] == "pause"

    env.bot.run_cycle()                                      # бот подхватывает команду
    st = env.store.load()
    assert st.global_.paused is True and st.global_.last_command_id == cmd_id
    s = c.get("/api/status").json()
    assert s["paused"] is True and s["pending_command"] is None and s["bot_status"] == "paused"
    assert env.gw.pos, "пауза не трогает открытые позиции"

    env.bot.state.global_.paused = False                    # та же команда повторно не применяется
    env.bot.run_cycle()
    assert env.bot.state.global_.paused is False
    env.bot.state.global_.paused = True

    r = c.post("/api/control", json={"command": "resume"}, headers={"X-Control-Token": TOKEN})
    env.bot.run_cycle()
    assert env.store.load().global_.paused is False
    events = [x["event"] for x in c.get("/api/events").json()["events"]]
    assert events.count("ui_command") == 2


def test_pause_blocks_new_entries(tmp_path):
    e = UIEnv(tmp_path)
    e.bot.start()
    write_command(control_path(e.cfg.runtime.state_file), "pause")
    e.bot.run_cycle()
    assert e.bot.state.global_.paused is True and e.orders() == []


def test_kill_switch_from_ui(env):
    c = env.client(token=TOKEN)
    r = c.post("/api/control", json={"command": "kill_switch", "confirm": "KILL"}, headers={"X-Control-Token": TOKEN})
    assert r.status_code == 200
    env.bot.run_cycle()
    assert env.bot.state.global_.kill_switch.active
    assert env.bot.state.global_.kill_switch.reason == "kill-switch из дашборда"
    assert env.gw.pos == []                                  # позиции бота закрыты
    s = c.get("/api/status").json()
    assert s["kill_switch"]["active"] is True and s["bot_status"] == "kill_switch"
    assert env.bot.run_cycle() is False                      # бот завершается


def test_unknown_command_in_file_ignored_once(env):
    path = control_path(env.cfg.runtime.state_file)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"id": "abc", "command": "unlock"}, f)
    env.bot.run_cycle()
    assert env.bot.state.global_.last_command_id == "abc"
    assert not env.bot.state.global_.paused and not env.bot.state.global_.kill_switch.active


def test_write_command_validates():
    with pytest.raises(ValueError):
        write_command("/tmp/x.json", "unlock")


# ---------------------------------------------------------------- stale / no data

def test_stale_snapshot_not_responding(env):
    c = env.client(clock=lambda: time.time() + 11)
    s = c.get("/api/status").json()
    assert s["bot_status"] == "not_responding" and s["stale"] is True and s["snapshot_age_sec"] >= 10.9
    assert env.client(clock=lambda: time.time() + 9).get("/api/status").json()["bot_status"] == "running"


def test_no_snapshot_no_data(tmp_path):
    e = UIEnv(tmp_path)
    c = e.client()
    s = c.get("/api/status").json()
    assert s["bot_status"] == "no_data" and s["stale"] is True
    assert c.get("/api/symbols").json()["symbols"] == []
    assert c.get("/api/decisions").json()["decisions"] == []
    assert c.get("/api/events").json()["events"] == []


def test_corrupted_snapshot_handled(env):
    with open(snapshot_path(env.cfg.runtime.state_file), "w", encoding="utf-8") as f:
        f.write("{broken")
    assert env.client().get("/api/status").json()["bot_status"] == "no_data"


# ---------------------------------------------------------------- secrets

def test_no_secrets_in_api(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "999:TGSECRET")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "55501234")
    monkeypatch.setenv("UI_CONTROL_TOKEN", TOKEN)
    e = UIEnv(tmp_path)
    e.bot.start()
    e.bot.run_cycle()
    e.log.log("event", level="INFO", event="x", text="token 999:TGSECRET chat 55501234")
    c = e.client(token=TOKEN)
    c.post("/api/control", json={"command": "pause"}, headers={"X-Control-Token": TOKEN})
    blobs = [c.get(u).text for u in ("/api/status", "/api/symbols", "/api/positions", "/api/trades",
                                     "/api/decisions", "/api/events", "/api/candles/EURUSD", "/")]
    for blob in blobs:
        for secret in ("TGSECRET", "55501234", TOKEN):
            assert secret not in blob
    for name in ("snapshot.json", "control.json", "state.json"):
        assert TOKEN not in open(os.path.join(os.path.dirname(e.cfg.runtime.state_file), name), encoding="utf-8").read()


# ---------------------------------------------------------------- independence from trading loop

def test_bot_does_not_import_ui():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out = subprocess.run([sys.executable, "-B", "-c",
                          "import sys, bot.main, bot.cli, bot.backtest; "
                          "print('bot.ui' in sys.modules, 'fastapi' in sys.modules, 'uvicorn' in sys.modules)"],
                         cwd=root, capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False False False"


def test_garbage_control_file_does_not_stop_trading(tmp_path):
    e = UIEnv(tmp_path)
    e.bot.start()
    path = control_path(e.cfg.runtime.state_file)
    with open(path, "w", encoding="utf-8") as f:
        f.write('{"id": "half-writ')                  # UI упал посреди записи
    assert e.bot.run_cycle() is True
    assert len(e.orders()) == 1 and not e.bot.kill.active


def test_snapshot_failure_does_not_stop_trading(tmp_path, monkeypatch):
    e = UIEnv(tmp_path)
    e.bot.start()
    import bot.main as main_mod

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(main_mod, "atomic_write_json", boom)
    assert e.bot.run_cycle() is True
    assert len(e.orders()) == 1 and not e.bot.kill.active
    recs = [json.loads(l) for l in open(e.cfg.runtime.log_file, encoding="utf-8")]
    events = {r.get("event") for r in recs}
    assert "snapshot_write_failed" in events and "candles_write_failed" in events
    assert e.bot.write_snapshot() is False                     # не бросает


def test_snapshot_gateway_error_does_not_stop_trading(tmp_path):
    e = UIEnv(tmp_path)
    e.bot.start()

    def bad_account():
        raise RuntimeError("terminal glitch")

    e.gw.account = bad_account
    assert e.bot.write_snapshot() is False and not e.bot.kill.active


def test_ui_server_crash_does_not_affect_bot(env):
    """Дашборд — отдельный процесс; бот продолжает циклы и пишет snapshot без него."""
    before = os.path.getmtime(snapshot_path(env.cfg.runtime.state_file))
    time.sleep(0.01)
    for _ in range(3):
        assert env.bot.run_cycle() is True
    assert os.path.getmtime(snapshot_path(env.cfg.runtime.state_file)) > before


# ---------------------------------------------------------------- readers

def test_tail_records_partial_and_garbage(tmp_path):
    p = tmp_path / "l.jsonl"
    lines = [json.dumps({"type": "alert", "level": "INFO", "event": f"e{i}", "text": "x" * 50}) for i in range(200)]
    p.write_text("\n".join(lines) + "\nnot json\n[1,2]\n", encoding="utf-8")
    recs = readers.tail_records(str(p), max_bytes=2000)
    assert 0 < len(recs) < 200 and recs[-1]["event"] == "e199"
    assert readers.tail_records(str(tmp_path / "missing.jsonl")) == []
    assert len(readers.events(recs, limit=5)) == 5


def test_decisions_legacy_checks_format():
    rows = readers.decisions([{"type": "risk_decision", "symbol": "X", "checks": [
        {"name": "a", "ok": True}, {"name": "b", "ok": False}, {"name": "c", "ok": False, "skipped": True}, "bad"]}])
    assert [c["status"] for c in rows[0]["checks"]] == ["pass", "fail", "skip"]


def test_ui_host_constant():
    from bot.ui.__main__ import HOST
    assert HOST == "127.0.0.1"


def test_market_closed_status_and_pc_time_fields(env):
    from bot.sessions import BrokerSessions, SymbolSchedule
    env.bot.sessions = BrokerSessions(symbols={"EURUSD": SymbolSchedule("EURUSD", {1: [(0, 1440)]}, "script")})
    env.bot.utc_clock = lambda: UTC_NOW                  # смещение сервера определяется -> server_time в логе
    env.bot.run_cycle()
    env.bot.write_snapshot(now=time.time())
    c = env.client()
    syms = {s["symbol"]: s for s in c.get("/api/symbols").json()["symbols"]}
    assert syms["EURUSD"]["status"] == "market_closed"
    s = c.get("/api/status").json()
    assert s["pc_time_label"] == "ПК" and isinstance(s["pc_offset_minutes"], int) and s["soft_pause"] == ""
    env.notifier.notify("error", {"reason": "проверка времени"})
    ev = c.get("/api/events").json()["events"][0]
    assert ev["event"] == "error" and ev["server_time"] and ev["pc_time"] and ev["pc_label"] == "ПК"
    dec = c.get("/api/decisions").json()["decisions"][0]
    assert "server_time" in dec and "reason_code" in dec


def test_theme_script_served_and_no_inline_script(env):
    c = env.client()
    html = c.get("/").text
    assert '<script src="/static/theme.js"></script>' in html and "<script>" not in html
    assert c.get("/static/theme.js").status_code == 200
    css = c.get("/static/style.css").text
    assert ':root[data-theme="light"]' in css and "prefers-color-scheme: light" in css


def test_live_quotes_and_forming_candle_in_symbols(env):
    from bot.types import Candle
    env.gw.forming["EURUSD"] = Candle(BAR_TIME + 3600, 1.08000, 1.08030, 1.07990, 1.08010)
    env.gw.day_change["EURUSD"] = 0.07
    env.bot.write_snapshot()
    syms = {s["symbol"]: s for s in env.client().get("/api/symbols").json()["symbols"]}
    q = syms["EURUSD"]["quote"]
    assert (q["bid"], q["ask"], q["digits"], q["change_pct"]) == (1.08, 1.0801, 5, 0.07)
    assert syms["EURUSD"]["forming"] == {"time": BAR_TIME + 3600, "open": 1.08, "high": 1.0803,
                                         "low": 1.0799, "close": 1.0801}
    assert syms["GBPUSD"]["quote"]["change_pct"] is None and syms["GBPUSD"]["forming"] is None
    assert syms["Nasdaq100"].get("quote") is None                     # выключенный символ — без котировок


def test_live_quote_failure_does_not_affect_trading_or_snapshot(tmp_path):
    e = UIEnv(tmp_path)
    e.gw.raise_on_live = True
    e.bot.start()
    assert e.bot.run_cycle() is True and len(e.orders()) == 1
    assert e.bot.write_snapshot() is True
    syms = {s["symbol"]: s for s in e.client().get("/api/symbols").json()["symbols"]}
    assert syms["EURUSD"]["quote"] is None and not e.bot.kill.active


def test_dashboard_has_quote_columns(env):
    html = env.client().get("/").text
    assert "<th class=\"num\">Bid</th>" in html and "Дневн." in html
