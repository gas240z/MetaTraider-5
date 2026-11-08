"""Пункт 5. До 3 позиций, 1 на символ, 6 сделок в день, дневной убыток 40 $, бюджет дня; отказ — с причиной."""
import pytest

from builders import eurusd_buy_series
from env import AuditEnv, gateway, user_cfg
from fakes import BAR_TIME, SERVER_NOW, buy_signal, deal, position
from bot import mt5const as C
from bot.risk_engine import CHECK_ORDER, build_snapshot, evaluate
from bot.state import BotState


def test_user_config_limits(tmp_path):
    r = user_cfg(tmp_path).risk
    assert (r.max_open_positions, r.max_positions_per_symbol, r.max_trades_per_day, r.daily_loss_limit_usd) == \
        (3, 1, 6, 40)


def run(tmp_path, gw=None, st=None, sig=None, mutate=None):
    cfg = user_cfg(tmp_path, mutate)
    gw = gw or gateway(cfg)
    return evaluate(sig or buy_signal(), build_snapshot(gw, cfg, "EURUSD"), st or BotState(), cfg, gw)


def _pos(sym, t, risk_pts=150, price=1.3):
    return position(sym, price_open=price, sl=round(price - risk_pts * 1e-5, 5), tp=price + 0.01, ticket=t, volume=0.01)


def test_three_open_positions_block_fourth(tmp_path):
    cfg = user_cfg(tmp_path)
    gw = gateway(cfg)
    gw.pos = [_pos("GBPUSDm", 1), position("USTECm", price_open=21000, sl=20990, tp=21050, ticket=2, volume=0.1),
              position("XAUUSDm", price_open=2650, sl=2649, tp=2655, ticket=3, volume=0.01)]
    d = run(tmp_path, gw)
    assert not d.approved and d.reason_code == "max_positions" and "3 >= 3" in d.reason
    gw.pos = gw.pos[:2]
    assert run(tmp_path, gw).approved


def test_one_position_per_symbol(tmp_path):
    cfg = user_cfg(tmp_path)
    gw = gateway(cfg)
    gw.pos = [position("EURUSDm", price_open=1.08, sl=1.079, tp=1.085, ticket=5, volume=0.01)]
    d = run(tmp_path, gw)
    assert not d.approved and d.reason_code == "max_symbol_positions"


@pytest.mark.parametrize("n,ok", [(5, True), (6, False)])
def test_six_trades_per_day(tmp_path, n, ok):
    cfg = user_cfg(tmp_path)
    gw = gateway(cfg)
    syms = ["GBPUSDm", "USDJPYm", "USTECm", "US500m", "US30m", "XAUUSDm"]
    gw.deal_list = [deal(100 + i, C.DEAL_ENTRY_IN, time=SERVER_NOW - 3000 + i, symbol=syms[i]) for i in range(n)]
    d = run(tmp_path, gw)
    assert d.approved is ok
    if not ok:
        assert d.reason_code == "max_trades_day" and "6 >= 6" in d.reason


def test_trades_counter_also_from_state_after_history_loss(tmp_path):
    st = BotState()
    st.global_.trades_today = 6
    st.global_.day = "2026-10-19"
    d = run(tmp_path, st=st)
    assert not d.approved and d.reason_code == "max_trades_day"


@pytest.mark.parametrize("realized,floating,blocked", [(-39.99, 0, False), (-40.0, 0, True), (-30, -10, True)])
def test_daily_loss_40(tmp_path, realized, floating, blocked):
    cfg = user_cfg(tmp_path)
    gw = gateway(cfg)
    gw.deal_list = [deal(200, C.DEAL_ENTRY_OUT, C.DEAL_REASON_SL, realized, time=SERVER_NOW - 600, symbol="GBPUSDm")]
    if floating:
        gw.pos = [position("USTECm", price_open=21000, sl=20999, tp=21050, ticket=7, volume=0.01, profit=floating)]
    d = run(tmp_path, gw)
    if blocked:
        assert not d.approved and d.reason_code == "daily_loss" and "BLOCK_DAY_LOSS" in d.actions
    else:
        assert d.failed_check != "daily_loss"


def test_daily_budget_rejects_worst_case_over_40(tmp_path):
    cfg = user_cfg(tmp_path)
    gw = gateway(cfg)
    gw.deal_list = [deal(300, C.DEAL_ENTRY_OUT, C.DEAL_REASON_SL, -25.0, time=SERVER_NOW - 600, symbol="GBPUSDm")]
    gw.pos = [_pos("GBPUSDm", 9, risk_pts=990)]          # риск до SL 9.90 $
    d = run(tmp_path, gw)
    v = next(c for c in d.checks if c.name == "daily_budget").values
    assert not d.approved and d.reason_code == "daily_budget"
    assert v["loss_today"] == 25.0 and v["open_risk"] == 9.9 and v["total"] > 40


def test_daily_budget_position_without_sl_blocks(tmp_path):
    cfg = user_cfg(tmp_path)
    gw = gateway(cfg)
    gw.pos = [position("GBPUSDm", price_open=1.3, sl=0.0, tp=1.31, ticket=11, volume=0.01)]
    d = run(tmp_path, gw)
    assert not d.approved and d.reason_code == "daily_budget"


def test_every_rejection_is_logged_with_reason(tmp_path):
    e = AuditEnv(tmp_path)
    e.gw.candles["EURUSDm"] = eurusd_buy_series(BAR_TIME)
    e.gw.pos = [position("EURUSDm", price_open=1.08, sl=1.079, tp=1.085, ticket=5, volume=0.01)]
    e.bot.start()
    e.bot.run_cycle()
    dec = e.decisions()[-1]
    assert dec["approved"] is False and dec["failed_check"] == "limits"
    assert dec["reason"] and dec["reason_code"] == "max_symbol_positions"
    assert [c["name"] for c in dec["checks"]] == list(CHECK_ORDER)          # все 12 проверок со статусом
    assert ("order_rejected" in e.n.names()) and e.orders() == []
