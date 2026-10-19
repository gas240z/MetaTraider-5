"""Бэктест: вход на open следующей свечи, SL/TP, пессимизм, фильтры, сводка по символу."""
import pytest

from builders import H1, eurusd_buy_series, eurusd_flat_series, eurusd_sell_series
from fakes import BAR_TIME, FakeGateway, make_cfg, spec
from bot.backtest import Summary, Trade, _fill_summary, format_summary_table, pnl_usd, simulate
from bot.types import Candle, Signal

GW = FakeGateway()
CFG = make_cfg()
SC = CFG.symbols["EURUSD"]
SPEC = spec("EURUSD", "EURUSD")


def rates(candles, spread=10, overrides=None):
    overrides = overrides or {}
    return [(c, overrides.get(i, spread)) for i, c in enumerate(candles)]


def bar(t, o, h, lo, c):
    return Candle(t, o, h, lo, c)


def buy_case(*future):
    """BUY-сигнал на свече 09:00, вход 10:00 по 1.08000 + спред 10 п. = 1.08010, SL 1.07680, TP 1.09660."""
    base = eurusd_buy_series(BAR_TIME)
    t = BAR_TIME + H1
    bars = []
    for i, (o, h, lo, c) in enumerate(future):
        bars.append(bar(t + i * H1, o, h, lo, c))
    return base + bars


def run(candles, cfg=CFG, sc=SC, spec_=SPEC, **kw):
    return simulate(rates(candles, **kw), "EURUSD", sc, cfg, spec_, GW.calc_profit)


def test_buy_take_profit():
    s, trades = run(buy_case((1.0800, 1.0810, 1.0795, 1.0805), (1.0805, 1.0970, 1.0800, 1.0960)))
    assert len(trades) == 1
    t = trades[0]
    assert (t.direction, t.entry, t.sl, t.tp, t.volume) == ("BUY", 1.0801, 1.0768, 1.0966, 0.03)
    assert t.result == "TP" and t.exit == 1.0966
    assert t.pnl_usd == pytest.approx(49.5) and t.r == pytest.approx(5.0)
    assert s.trades == 1 and s.wins == 1 and s.winrate == 100.0 and s.profit_factor is None
    assert s.signals >= 1 and s.period.startswith("2026-")


def test_buy_stop_loss():
    s, trades = run(buy_case((1.0800, 1.0805, 1.0760, 1.0765)))
    assert trades[0].result == "SL" and trades[0].exit == 1.0768
    assert trades[0].r == pytest.approx(-1.0) and s.losses == 1 and s.max_consecutive_losses == 1


def test_both_levels_in_one_bar_counts_sl():
    _, trades = run(buy_case((1.0800, 1.0980, 1.0750, 1.0900)))
    assert trades[0].result == "SL"


def test_gap_through_sl_exits_at_open():
    _, trades = run(buy_case((1.0800, 1.0805, 1.0795, 1.0800), (1.0750, 1.0760, 1.0740, 1.0755)))
    t = trades[0]
    assert t.result == "SL" and t.exit == 1.0750 and t.r < -1.0


def test_open_at_end_closed_by_last_close():
    _, trades = run(buy_case((1.0800, 1.0810, 1.0795, 1.0805)))
    assert trades[0].result == "END" and trades[0].exit == 1.0805


def test_sell_take_profit_and_sl_with_spread():
    base = eurusd_sell_series(BAR_TIME)   # pinbar high 1.0830 -> SL 1.08320, entry bid 1.08000
    t = BAR_TIME + H1
    tp_case = base + [bar(t, 1.0800, 1.0805, 1.0790, 1.0795), bar(t + H1, 1.0795, 1.0798, 1.0630, 1.0640)]
    _, trades = run(tp_case)
    tr = trades[0]
    assert (tr.direction, tr.entry, tr.sl) == ("SELL", 1.0800, 1.0832)
    assert tr.tp == 1.0640 and tr.result == "TP" and tr.r == pytest.approx(5.0)
    # SL по ask: high 1.08311 + спред 10 п. = 1.08321 >= 1.08320
    sl_case = base + [bar(t, 1.0800, 1.08311, 1.0795, 1.0800)]
    _, trades = run(sl_case)
    assert trades[0].result == "SL" and trades[0].exit == 1.0832
    gap_case = base + [bar(t, 1.0800, 1.0805, 1.0795, 1.0800), bar(t + H1, 1.0840, 1.0850, 1.0835, 1.0845)]
    _, trades = run(gap_case)
    assert trades[0].exit == pytest.approx(1.0841)


def test_session_filter():
    cfg = make_cfg(lambda r: r["symbols"]["EURUSD"].update(session="12:00-20:00"))
    s, trades = run(buy_case((1.0800, 1.0810, 1.0795, 1.0805)), cfg=cfg, sc=cfg.symbols["EURUSD"])
    assert trades == [] and s.skipped == {"вне сессии": 1}


def test_spread_filter():
    candles = buy_case((1.0800, 1.0810, 1.0795, 1.0805))
    s, trades = run(candles, overrides={len(candles) - 1: 25})
    assert trades == [] and s.skipped == {"спред": 1}


def test_sizing_fail_skipped():
    s, trades = run(buy_case((1.0800, 1.0810, 1.0795, 1.0805)),
                    spec_=spec("EURUSD", "EURUSD", volume_min=1.0, volume_step=1.0))
    assert trades == [] and s.skipped == {"sizing": 1}


def test_price_beyond_sl_skipped():
    s, trades = run(buy_case((1.0760, 1.0770, 1.0750, 1.0765)))
    assert trades == [] and s.skipped == {"цена за SL": 1}


def test_signal_while_position_open_is_skipped():
    # бар 10:00 — снова бычий pinbar в зоне RSI, но позиция с 10:00 уже открыта
    s, trades = run(buy_case((1.0796, 1.0797, 1.0787, 1.0797), (1.0797, 1.0800, 1.0795, 1.0798)))
    assert s.signals == 2 and s.skipped == {"позиция уже открыта": 1}
    assert len(trades) == 1 and trades[0].result == "END"


def test_symbol_trades_per_day_limit():
    # первая сделка закрывается по SL на баре 10:00, этот же бар даёт второй сигнал -> лимит 1 в день
    cfg = make_cfg(lambda r: r["symbols"]["EURUSD"].update(max_trades_per_day=1))
    s, trades = run(buy_case((1.0796, 1.0797, 1.0760, 1.0797), (1.0797, 1.0800, 1.0795, 1.0798)),
                    cfg=cfg, sc=cfg.symbols["EURUSD"])
    assert len(trades) == 1 and trades[0].result == "SL"
    assert s.skipped == {"лимит сделок за день": 1}


def test_daily_loss_limit_reached_skips():
    cfg = make_cfg(lambda r: r["risk"].update(daily_loss_limit_usd=8.7))   # первая сделка теряет ровно 8.70
    s, trades = run(buy_case((1.0796, 1.0797, 1.0760, 1.0797), (1.0797, 1.0800, 1.0795, 1.0798)),
                    cfg=cfg, sc=cfg.symbols["EURUSD"])
    assert len(trades) == 1 and s.skipped == {"дневной убыток": 1}


def test_daily_loss_and_budget_filters():
    cfg = make_cfg(lambda r: r["risk"].update(daily_loss_limit_usd=9.0, risk_usd_min=5, risk_usd=10))
    s, trades = run(buy_case((1.0800, 1.0810, 1.0795, 1.0805)), cfg=cfg, sc=cfg.symbols["EURUSD"])
    assert trades == [] and s.skipped == {"бюджет дня": 1}


def test_flat_market_no_trades():
    s, trades = run(eurusd_flat_series(BAR_TIME))
    assert trades == [] and s.signals == 0 and s.trades == 0 and s.avg_r == 0.0


def test_empty_rates():
    s, trades = simulate([], "EURUSD", SC, CFG, SPEC, GW.calc_profit)
    assert s.bars == 0 and trades == [] and s.period == ""


def test_fill_summary_stats():
    def tr(p):
        t = Trade("X", "BUY", 0, 0, 1, 0.9, 1.5, 1, 10.0)
        t.pnl_usd, t.r = p, p / 10
        return t
    s = Summary("X", 0)
    _fill_summary(s, [tr(-10), tr(-10), tr(50), tr(-10)])
    assert s.trades == 4 and s.wins == 1 and s.net_usd == 20 and s.profit_factor == pytest.approx(50 / 30, abs=0.01)
    assert s.max_drawdown_usd == 20 and s.max_consecutive_losses == 2 and s.winrate == 25.0


def test_pnl_usd_paths():
    assert pnl_usd(SPEC, Signal.BUY, 0.1, 1.08, 1.0810, "USD", GW.calc_profit) == pytest.approx(10.0)
    assert pnl_usd(SPEC, Signal.SELL, 0.1, 1.08, 1.0810, "USD", GW.calc_profit) == pytest.approx(-10.0)
    jpy = spec("USDJPY", "USDJPY")
    assert pnl_usd(jpy, Signal.BUY, 0.1, 150.0, 150.1, "USD", GW.calc_profit) == pytest.approx(1000 / 150.1)
    assert pnl_usd(SPEC, Signal.BUY, 0.1, 1.08, 1.08, "USD", GW.calc_profit) == 0.0
    assert pnl_usd(spec("EURUSD", "EURUSD", tick_value=0), Signal.BUY, 0.1, 1.08, 1.09, "USD", GW.calc_profit) == 0.0


def test_summary_table_format():
    s, _ = run(buy_case((1.0800, 1.0810, 1.0795, 1.0805), (1.0805, 1.0970, 1.0800, 1.0960)))
    s2 = Summary("SP500", 10, skipped={"спред": 2})
    text = format_summary_table([s, s2])
    assert "EURUSD" in text and "SP500" in text and "спред 2" in text and "Net R" in text
