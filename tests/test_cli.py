"""CLI: check (только чтение, без order_send) и unlock."""
import json
import time
from dataclasses import replace

import pytest

from builders import eurusd_buy_series, to_market, bearish_pin_after, uptrend
from fakes import BAR_TIME, SERVER_NOW, FakeGateway, make_cfg, spec
from bot.cli import run_check, run_unlock
from bot.logger import JsonLogger
from bot.main import write_heartbeat
from bot.state import BotState, StateStore
from bot.tables import kv, table
from bot.types import BrokerResult


def capture():
    lines = []
    return lines, lambda s: lines.append(s)


def gw_with_data():
    gw = FakeGateway()
    gw.candles["EURUSD"] = eurusd_buy_series(BAR_TIME)
    gw.candles["NAS100"] = to_market(bearish_pin_after(uptrend()), 21000.0, 0.25, BAR_TIME, 2)
    return gw


def test_check_full_report_read_only():
    gw = gw_with_data()
    lines, out = capture()
    code = run_check(gw, make_cfg(), out, utc_now=lambda: SERVER_NOW - 3 * 3600)
    text = "\n".join(lines)
    assert code == 0
    assert gw.sent == []                                   # ни одного order_send
    assert len(gw.checked) >= 2                            # пробные order_check
    for needle in ("Тип счёта", "DEMO", "USD / USD", "GMT+03:00", "IOC -> IOC", "10/20",
                   "order_calc_profit", "SIGNAL_BUY", "SIGNAL_SELL", "БЫЧИЙ", "МЕДВЕЖИЙ",
                   "1.07680", "OK 0 Done", "Пройдены"):
        assert needle in text, needle
    assert "нет закрытых свечей" in text                    # GBPUSD без данных


def test_check_reports_failures_and_mismatch():
    gw = gw_with_data()
    gw.acc = replace(gw.acc, currency="EUR", trade_mode=2)
    gw.specs.pop("NAS100")
    lines, out = capture()
    code = run_check(gw, make_cfg(), out, utc_now=lambda: SERVER_NOW + 99999)
    text = "\n".join(lines)
    assert code == 1
    assert "EUR / USD" in text and "REAL" in text and "НЕ НАЙДЕН" in text
    assert "валюта счёта EUR, в конфиге USD" in text and "не демо" in text
    assert "не определено" in text


def test_check_edge_rows():
    gw = gw_with_data()
    gw.ticks.pop("NAS100")                                        # нет тика
    gw.ticks["EURUSD"] = replace(gw.ticks["EURUSD"], bid=1.07500, ask=1.07510)   # BUY: цена за SL
    gw.check_result = BrokerResult(10019, "No money")
    gw.specs["EURUSD"] = spec("EURUSD", "EURUSD", visible=False)
    lines, out = capture()
    run_check(gw, make_cfg(), out)
    text = "\n".join(lines)
    assert "цена уже за SL" in text and "нет тика" in text and "ОШИБКА 10019" in text
    assert "visible=False" in text


def test_check_sizing_refusal_and_no_account():
    gw = gw_with_data()
    gw.specs["EURUSD"] = spec("EURUSD", "EURUSD", volume_min=5.0, volume_step=1.0)
    gw.margin_per_lot["EURUSD"] = None
    gw.acc = None
    gw.ticks = {"EURUSD": gw.ticks["EURUSD"]}
    lines, out = capture()
    assert run_check(gw, make_cfg(), out) == 1
    text = "\n".join(lines)
    assert "отказ: min лот" in text and "недоступен" in text


# ---------------------------------------------------------------- unlock

@pytest.fixture
def cfg(tmp_path):
    return make_cfg(lambda r: r["runtime"].update(state_file=str(tmp_path / "state" / "state.json"),
                                                  log_file=str(tmp_path / "logs" / "bot.jsonl")))


def locked(cfg):
    store = StateStore(cfg.runtime.state_file)
    st = BotState()
    st.global_.kill_switch.active = True
    st.global_.kill_switch.reason = "3 стопа подряд"
    st.global_.kill_switch.positions_closed = True
    st.global_.consecutive_sl = 3
    store.save(st)
    return store


def test_unlock_nothing(cfg):
    lines, out = capture()
    assert run_unlock(cfg, True, out) == 0 and "нет" in lines[0]


def test_unlock_requires_confirm(cfg):
    store = locked(cfg)
    lines, out = capture()
    assert run_unlock(cfg, False, out) == 1
    assert store.load().global_.kill_switch.active
    assert "--confirm" in lines[-1] and "3 стопа подряд" in lines[0]


def test_unlock_confirmed(cfg):
    store = locked(cfg)
    log = JsonLogger(cfg.runtime.log_file)
    events = []
    lines, out = capture()
    assert run_unlock(cfg, True, out, log=log, notify=lambda e, p: events.append(e)) == 0
    st = store.load()
    assert not st.global_.kill_switch.active and st.global_.consecutive_sl == 0
    assert events == ["kill_switch_unlocked"]
    rec = [json.loads(l) for l in open(cfg.runtime.log_file, encoding="utf-8")][-1]
    assert rec["event"] == "kill_switch_unlocked" and rec["previous_reason"] == "3 стопа подряд"


def test_unlock_refused_while_bot_running(cfg):
    store = locked(cfg)
    write_heartbeat(cfg.runtime.state_file, "kill_switch")
    lines, out = capture()
    assert run_unlock(cfg, True, out) == 2
    assert store.load().global_.kill_switch.active
    # устаревший heartbeat не мешает
    assert run_unlock(cfg, True, out, now=lambda: time.time() + 60) == 0


def test_tables():
    t = table(["a", "bb"], [[1, None], [True, "xyz"]])
    assert "| да | xyz |" in t and "—" in t
    assert "Параметр" in kv([["k", "v"]])
