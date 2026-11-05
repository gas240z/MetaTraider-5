"""Символы Exness (суффикс m): конфиг, старт, sizing и Risk Engine для металла и индекса с point 0.1."""
import pytest

from fakes import BAR_TIME, SERVER_NOW, FakeGateway, buy_signal, make_cfg, position, sell_signal, spec
from bot import mt5const as C
from bot.logger import JsonLogger
from bot.risk_engine import build_snapshot, evaluate
from bot.sizing import size_position
from bot.state import BotState
from bot.symbols import NETTING_WARNING, startup_checks
from bot.types import Signal, TickInfo

EXNESS = {
    "EURUSD": ("EURUSDm", TickInfo(1.08000, 1.08010, SERVER_NOW, 1.0)),
    "GBPUSD": ("GBPUSDm", TickInfo(1.30000, 1.30015, SERVER_NOW, 1.0)),
    "USDJPY": ("USDJPYm", TickInfo(150.000, 150.010, SERVER_NOW, 1.0)),
    "Nasdaq100": ("USTECm", TickInfo(21000.00, 21001.00, SERVER_NOW, 1.0)),
    "SP500": ("US500m", TickInfo(6000.00, 6000.50, SERVER_NOW, 1.0)),
    "DJI": ("US30m", TickInfo(45000.0, 45002.0, SERVER_NOW, 1.0)),          # спред 20 п. (point 0.1)
    "XAUUSD": ("XAUUSDm", TickInfo(2650.000, 2650.200, SERVER_NOW, 1.0)),  # спред 200 п.
    "XAGUSD": ("XAGUSDm", TickInfo(31.000, 31.020, SERVER_NOW, 1.0)),      # спред 20 п.
}


def exness_gw():
    gw = FakeGateway()
    gw.specs = {b: spec(n, b) for n, (b, _) in EXNESS.items()}
    gw.ticks = {b: t for _, (b, t) in EXNESS.items()}
    return gw


@pytest.fixture
def cfg():
    return make_cfg(exness=True)


def test_example_config_has_all_exness_symbols_enabled(cfg):
    assert {n: s.broker_symbol for n, s in cfg.symbols.items()} == {n: b for n, (b, _) in EXNESS.items()}
    assert all(s.enabled for s in cfg.symbols.values())
    for n in ("EURUSD", "GBPUSD", "USDJPY"):
        assert cfg.symbols[n].session.text == "00:00-24:00"
    for n in ("Nasdaq100", "SP500", "DJI", "XAUUSD", "XAGUSD"):
        assert cfg.symbols[n].session.text == "01:00-24:00"
    groups = {g.name: (set(g.symbols), g.max_positions) for g in cfg.correlation_groups}
    assert groups == {"us_indices": ({"Nasdaq100", "SP500", "DJI"}, 3), "metals": ({"XAUUSD", "XAGUSD"}, 1)}
    assert (cfg.symbols["DJI"].sl_buffer_points, cfg.symbols["DJI"].max_spread_points,
            cfg.symbols["DJI"].deviation_points) == (30, 40, 20)
    assert (cfg.symbols["XAUUSD"].sl_buffer_points, cfg.symbols["XAUUSD"].max_spread_points) == (500, 700)
    assert cfg.runtime.pc_time_label == "Баку"
    assert cfg.risk.max_open_positions == 3 and cfg.risk.max_trades_per_day == 6     # общие лимиты прежние


def test_startup_checks_pass_with_exness_symbols(cfg):
    specs = startup_checks(exness_gw(), cfg, JsonLogger(None), utc_now=lambda: SERVER_NOW - 2 * 3600)
    assert specs["DJI"].point == 0.1 and specs["DJI"].digits == 1
    assert specs["XAUUSD"].digits == 3 and specs["XAGUSD"].contract_size == 5000


def test_startup_netting_warning_logged(cfg, tmp_path):
    from dataclasses import replace
    import json
    gw = exness_gw()
    gw.acc = replace(gw.acc, margin_mode=C.ACCOUNT_MARGIN_MODE_RETAIL_NETTING)
    log = JsonLogger(str(tmp_path / "l.jsonl"))
    startup_checks(gw, cfg, log, utc_now=lambda: SERVER_NOW - 2 * 3600)
    recs = [json.loads(l) for l in open(log.path, encoding="utf-8")]
    assert any(r.get("event") == "netting_account" and r["level"] == "WARNING" for r in recs)
    assert "неттинг" in NETTING_WARNING.lower()


# ---------------------------------------------------------------- sizing

def test_sizing_gold_tick_value():
    s = spec("XAUUSD", "XAUUSDm")
    r = size_position(s, Signal.BUY, 2650.200, 2640.200, 10, 20, "USD", None)    # SL 10 $ = 10000 п.
    assert r.ok and r.method == "tick_value" and r.loss_per_lot == pytest.approx(1000.0)
    assert r.volume == 0.01 and r.risk_usd == pytest.approx(10.0)


def test_sizing_gold_min_lot_risk_refusal():
    s = spec("XAUUSD", "XAUUSDm")
    r = size_position(s, Signal.BUY, 2650.200, 2625.200, 10, 20, "USD", None)    # SL 25 $ -> 25 $ при 0.01
    assert not r.ok and r.code == "min_lot_risk" and r.risk_usd == pytest.approx(25.0)


def test_sizing_silver_contract_5000():
    s = spec("XAGUSD", "XAGUSDm")
    r = size_position(s, Signal.SELL, 31.000, 31.100, 10, 20, "USD", None)       # 100 п. × 5 $ = 500 $/лот
    assert r.ok and r.loss_per_lot == pytest.approx(500.0) and r.volume == 0.02


def test_sizing_index_point_0_1():
    s = spec("DJI", "US30m")
    r = size_position(s, Signal.BUY, 45002.0, 44952.0, 10, 20, "USD", None)      # 500 п. × 0.1 $ = 50 $/лот
    assert r.ok and r.loss_per_lot == pytest.approx(50.0) and r.volume == 0.2
    assert r.risk_usd == pytest.approx(10.0)


def test_sizing_via_order_calc_profit_for_non_usd_profit():
    gw = exness_gw()
    s = spec("USDJPY", "USDJPYm")
    r = size_position(s, Signal.BUY, 150.010, 149.810, 10, 20, "USD", gw.calc_profit)
    assert r.ok and r.method == "order_calc_profit" and r.volume == 0.07


# ---------------------------------------------------------------- Risk Engine

def run(cfg, gw, name, sig, st=None):
    return evaluate(sig, build_snapshot(gw, cfg, name), st or BotState(), cfg, gw)


def test_risk_engine_us30_point_0_1(cfg):
    gw = exness_gw()
    d = run(cfg, gw, "DJI", buy_signal(symbol_low=44960.0, high=45010.0))
    assert d.approved, d.reason
    p = d.plan
    assert p.sl == pytest.approx(44957.0)                    # low − 30 п. × 0.1
    assert p.price == 45002.0 and p.deviation == 20 and p.volume == 0.22


def test_risk_engine_gold(cfg):
    gw = exness_gw()
    d = run(cfg, gw, "XAUUSD", sell_signal(low=2648.000, high=2655.000))
    assert d.approved, d.reason
    assert d.plan.sl == pytest.approx(2655.500) and d.plan.volume == 0.01  # high + 500 п. × 0.001


def test_risk_engine_gold_spread_limit(cfg):
    from dataclasses import replace
    gw = exness_gw()
    gw.ticks["XAUUSDm"] = replace(gw.ticks["XAUUSDm"], ask=2650.800)        # 800 п. > 700
    d = run(cfg, gw, "XAUUSD", buy_signal(symbol_low=2645.0, high=2651.0))
    assert not d.approved and d.reason_code == "spread"


def test_risk_engine_gold_min_lot_risk_reason_code(cfg):
    gw = exness_gw()
    d = run(cfg, gw, "XAUUSD", buy_signal(symbol_low=2620.000, high=2651.0))  # SL ~30.7 $ -> > 20 $
    assert not d.approved and d.failed_check == "sizing" and d.reason_code == "min_lot_risk"


def test_metals_group_limit(cfg):
    gw = exness_gw()
    gw.pos = [position("XAUUSDm", price_open=2650.0, sl=2640.0, tp=2700.0, volume=0.01)]
    d = run(cfg, gw, "XAGUSD", buy_signal(symbol_low=30.900, high=31.050))
    assert not d.approved and d.reason_code == "correlation_group" and "metals" in d.reason


def test_us_indices_group_includes_sp500(cfg):
    cfg = make_cfg(lambda r: r["correlation_groups"]["us_indices"].update(max_positions=1), exness=True)
    gw = exness_gw()
    gw.pos = [position("US500m", price_open=6000.0, sl=5990.0, tp=6050.0, volume=0.1)]
    d = run(cfg, gw, "DJI", buy_signal(symbol_low=44960.0, high=45010.0))
    assert not d.approved and d.reason_code == "correlation_group"


def test_index_outside_window_before_0100(cfg):
    from dataclasses import replace
    gw = exness_gw()
    gw.ticks["US30m"] = replace(gw.ticks["US30m"], time=SERVER_NOW - 9 * 3600 - 1800)   # 00:30 сервера
    d = run(cfg, gw, "DJI", buy_signal(symbol_low=44960.0, high=45010.0))
    assert not d.approved and d.reason_code == "outside_window"
    gw.ticks["EURUSDm"] = replace(gw.ticks["EURUSDm"], time=SERVER_NOW - 9 * 3600 - 1800)
    assert run(cfg, gw, "EURUSD", buy_signal()).approved                           # форекс 00:00-24:00
