"""Пункт 2 (только закрытая свеча H1) и пункт 3 (вход в первые 60 с, SL/TP)."""
from dataclasses import replace
from fractions import Fraction as F

import pytest

from builders import eurusd_buy_series, eurusd_flat_series, eurusd_sell_series
from env import AuditEnv, user_cfg, gateway
from fakes import BAR_TIME, SERVER_NOW, buy_signal, sell_signal
from reference import q
from bot.mt5_gateway import MT5Gateway
from bot.risk_engine import build_snapshot, evaluate as risk_evaluate
from bot.state import BotState
from bot.types import Candle, Signal


# ================================================================ пункт 2

class FakeMT5:
    TIMEFRAME_H1 = 16385

    def __init__(self):
        self.calls = []

    def copy_rates_from_pos(self, symbol, tf, start, count):
        self.calls.append((symbol, tf, start, count))
        return [{"time": 3600 * i, "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.0, "spread": 1}
                for i in range(count)]


def test_gateway_requests_history_from_position_1():
    gw = MT5Gateway.__new__(MT5Gateway)
    gw.mt5 = FakeMT5()
    gw.closed_candles("EURUSDm", "H1", 500)
    gw.closed_rates("EURUSDm", "H1", 500)
    assert [c[2] for c in gw.mt5.calls] == [1, 1]            # позиция 0 (незакрытая) не запрашивается


def test_forming_candle_never_reaches_signal(tmp_path):
    e = AuditEnv(tmp_path)
    e.gw.candles["EURUSDm"] = eurusd_flat_series(BAR_TIME)    # закрытые свечи: сигнала нет
    # незакрытая свеча — идеальный бычий pinbar при низком RSI: если бы попала в расчёт, был бы сигнал
    e.gw.forming["EURUSDm"] = Candle(SERVER_NOW, 1.07990, 1.08000, 1.07700, 1.07995)
    e.bot.start()
    e.bot.run_cycle()
    sigs = [r for r in e.records("signal") if r.get("symbol") == "EURUSD" and not r.get("skipped")]
    assert sigs and sigs[-1]["bar_time"] == BAR_TIME and sigs[-1]["signal"] == "NONE"
    assert e.orders() == []


def test_signal_bar_is_last_closed_and_processed_once(tmp_path):
    e = AuditEnv(tmp_path)
    e.gw.candles["EURUSDm"] = eurusd_buy_series(BAR_TIME)
    e.bot.start()
    e.bot.run_cycle()
    e.bot.run_cycle()
    e.bot.run_cycle()
    sig = [r for r in e.records("signal") if r.get("symbol") == "EURUSD"]
    assert len(sig) == 1 and sig[0]["bar_time"] == BAR_TIME and sig[0]["signal"] == "BUY"
    assert len(e.orders()) == 1


# ================================================================ пункт 3: окно 60 с

@pytest.mark.parametrize("delay,opened", [(1, True), (60, True), (61, False), (3600, False)])
def test_entry_only_in_first_60_seconds(tmp_path, delay, opened):
    e = AuditEnv(tmp_path)
    e.gw.candles["EURUSDm"] = eurusd_buy_series(BAR_TIME)
    for b, t in list(e.gw.ticks.items()):
        e.gw.ticks[b] = replace(t, time=SERVER_NOW + delay, age_sec=0.0)
    e.bot.start()
    e.bot.run_cycle()
    assert (len(e.orders()) == 1) is opened
    if not opened:
        assert any(r.get("skipped") for r in e.records("signal") if r.get("symbol") == "EURUSD")


def test_order_is_market_order_with_sl_tp(tmp_path):
    e = AuditEnv(tmp_path)
    e.gw.candles["EURUSDm"] = eurusd_buy_series(BAR_TIME)
    e.bot.start()
    e.bot.run_cycle()
    req = e.orders()[0]
    from bot import mt5const as C
    assert req["action"] == C.TRADE_ACTION_DEAL and req["type"] == C.ORDER_TYPE_BUY
    assert req["price"] == e.gw.ticks["EURUSDm"].ask
    assert req["sl"] > 0 and req["tp"] > 0


# ================================================================ пункт 3: SL за экстремумом + буфер, TP = 5 × SL

def _plan(tmp_path, sig, sym="EURUSD"):
    cfg = user_cfg(tmp_path)
    gw = gateway(cfg)
    d = risk_evaluate(sig, build_snapshot(gw, cfg, sym), BotState(), cfg, gw)
    return cfg, gw, d


def test_buy_sl_below_pin_low_plus_buffer_tp_5x(tmp_path):
    cfg, gw, d = _plan(tmp_path, buy_signal(symbol_low=1.07900, high=1.08020))
    assert d.approved, d.reason
    p, sc = d.plan, cfg.symbols["EURUSD"]
    assert q(p.sl) == q("1.07900") - sc.sl_buffer_points * q("0.00001")       # low − буфер
    assert q(p.price) == q(gw.ticks["EURUSDm"].ask)
    assert q(p.tp) - q(p.price) == 5 * (q(p.price) - q(p.sl))                 # TP ровно в 5 раз дальше


def test_sell_sl_above_pin_high_plus_buffer_tp_5x(tmp_path):
    cfg, gw, d = _plan(tmp_path, sell_signal(low=1.07990, high=1.08100))
    assert d.approved, d.reason
    p, sc = d.plan, cfg.symbols["EURUSD"]
    assert q(p.sl) == q("1.08100") + sc.sl_buffer_points * q("0.00001")
    assert q(p.price) == q(gw.ticks["EURUSDm"].bid)
    assert q(p.price) - q(p.tp) == 5 * (q(p.sl) - q(p.price))


def test_tp_rounding_within_one_tick_for_gold(tmp_path):
    from fakes import buy_signal as bs
    cfg, gw, d = _plan(tmp_path, bs(symbol_low=2645.123, high=2651.0), "XAUUSD")
    assert d.approved, d.reason
    p = d.plan
    assert abs((q(p.tp) - q(p.price)) - 5 * (q(p.price) - q(p.sl))) <= q("0.001")


def test_no_order_without_sl_or_tp(tmp_path):
    """Проверка 8 отклоняет план без SL/TP; исполнитель без одобренного плана не вызывается."""
    from bot.risk_engine import _stops
    cfg, gw, d = _plan(tmp_path, buy_signal())
    snap = build_snapshot(gw, cfg, "EURUSD")
    for bad in (replace(d.plan, sl=0.0), replace(d.plan, tp=0.0)):
        r = _stops(None, snap, BotState(), cfg, cfg.symbols["EURUSD"], gw, {"plan": bad}, [], d.key, None)
        assert not r.ok and r.code == "stops"
    from bot.executor import Executor
    with pytest.raises(ValueError):
        Executor(gw, cfg, None, BotState(), None, None).execute(buy_signal(), replace(d, approved=False), None)


def test_all_sent_orders_in_scenarios_have_sl_tp(tmp_path):
    for i, series in enumerate((eurusd_buy_series, eurusd_sell_series)):
        e = AuditEnv(tmp_path / str(i))
        e.gw.candles["EURUSDm"] = series(BAR_TIME)
        e.bot.start()
        e.bot.run_cycle()
        assert e.orders() and all(o["sl"] > 0 and o["tp"] > 0 for o in e.orders())
