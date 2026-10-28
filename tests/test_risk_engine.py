"""Risk Engine: каждая проверка, порядок, общие лимиты, корреляция, бюджет дня."""
import json
import math
from dataclasses import replace

import pytest

from fakes import (BAR_TIME, SERVER_NOW, FakeGateway, buy_signal, deal, make_cfg, position,
                   sell_signal, spec)
from bot import mt5const as C
from bot.risk_engine import (ACTION_BLOCK_DAY_LOSS, CHECK_ORDER, apply_actions, block_symbol_for_spread,
                             build_snapshot, evaluate, idempotency_key, position_risk_usd, round_price,
                             spread_points, spread_spike, stop_streak_exceeded, update_stop_streak)
from bot.state import BotState
from bot.types import BrokerResult, Signal, SignalReason, SignalResult, TickInfo

DAY = "2026-10-19"


def enable_all(raw):
    for s in raw["symbols"].values():
        s["enabled"] = True


@pytest.fixture
def cfg():
    return make_cfg(enable_all)


@pytest.fixture
def gw():
    return FakeGateway()


@pytest.fixture
def st():
    return BotState()


def run(cfg, gw, st, sig=None, symbol="EURUSD", allow_key=None):
    snap = build_snapshot(gw, cfg, symbol)
    return evaluate(sig or buy_signal(), snap, st, cfg, gw, allow_key=allow_key)


def failed(d):
    return d.failed_check


# ---------------------------------------------------------------- happy paths

def test_buy_approved_all_checks_in_order(cfg, gw, st):
    d = run(cfg, gw, st)
    assert d.approved, d.reason
    assert [c.name for c in d.checks] == list(CHECK_ORDER)
    assert all(c.status == "pass" for c in d.checks)
    p = d.plan
    assert (p.direction, p.price, p.sl, p.tp, p.volume) == (Signal.BUY, 1.08010, 1.07880, 1.08660, 0.07)
    assert p.key == f"EURUSD|{BAR_TIME}|B" and p.filling == C.ORDER_FILLING_IOC
    assert p.risk_usd == pytest.approx(9.10)


def test_sell_approved(cfg, gw, st):
    d = run(cfg, gw, st, sell_signal())
    assert d.approved
    p = d.plan
    assert (p.price, p.sl, p.tp, p.volume) == (1.08000, 1.08120, 1.07400, 0.08)


def test_usdjpy_buy_uses_jpy_points(cfg, gw, st):
    sig = buy_signal(symbol_low=149.830, high=150.020)
    d = run(cfg, gw, st, sig, symbol="USDJPY")
    assert d.approved, d.reason
    # буфер 20 п. * 0.001 = 0.020 -> SL 149.810
    assert d.plan.sl == 149.810
    assert d.sizing.method == "order_calc_profit"


def test_index_buy(cfg, gw, st):
    sig = buy_signal(symbol_low=20992.00, high=21001.00)
    gw.ticks["NAS100"] = replace(gw.ticks["NAS100"], time=SERVER_NOW + 7 * 3600)  # 17:00, в сессии индекса
    gw.margin_per_lot["NAS100"] = 300.0
    d = run(cfg, gw, st, sig, symbol="Nasdaq100")
    assert d.approved, d.reason
    assert d.plan.sl == 20989.00         # 300 п. * 0.01 = 3.00
    assert d.sizing.method == "tick_value"


def test_to_dict_json_and_skipped_marked(cfg, gw, st):
    st.global_.paused = True
    d = run(cfg, gw, st)
    assert d.checks[0].status == "fail"
    assert all(c.status == "skip" for c in d.checks[1:])
    json.dumps(d.to_dict())
    json.dumps(run(cfg, gw, BotState()).to_dict())


# ---------------------------------------------------------------- 0 bot_state

def test_kill_switch_blocks(cfg, gw, st):
    st.global_.kill_switch.active = True
    st.global_.kill_switch.reason = "x"
    assert failed(run(cfg, gw, st)) == "bot_state"


def test_paused_blocks(cfg, gw, st):
    st.global_.paused = True
    assert failed(run(cfg, gw, st)) == "bot_state"


def test_disabled_symbol_blocks(gw, st):
    cfg = make_cfg(lambda r: r["symbols"]["USDJPY"].update(enabled=False))
    assert failed(run(cfg, gw, st, buy_signal(149.83, 150.02), symbol="USDJPY")) == "bot_state"


def test_no_signal_blocks(cfg, gw, st):
    sig = SignalResult(Signal.NONE, SignalReason.RSI_OUT_OF_ZONE, "")
    d = run(cfg, gw, st, sig)
    assert failed(d) == "bot_state" and d.key == ""


# ---------------------------------------------------------------- 1 terminal_session

@pytest.mark.parametrize("mutate,text", [
    (lambda g: setattr(g, "connected", False), "не подключён"),
    (lambda g: setattr(g, "algo_allowed", False), "алготорговля"),
    (lambda g: setattr(g, "acc", replace(g.acc, trade_expert=False)), "запрещена"),
    (lambda g: setattr(g, "acc", None), "запрещена"),
    (lambda g: g.specs.pop("EURUSD"), "symbol_info"),
    (lambda g: g.specs.__setitem__("EURUSD", spec("EURUSD", "EURUSD", trade_mode=3)), "trade_mode"),
    (lambda g: g.ticks.pop("EURUSD"), "время сервера"),
])
def test_terminal_session_failures(cfg, st, mutate, text):
    g = FakeGateway()
    mutate(g)
    d = run(cfg, g, st)
    assert failed(d) == "terminal_session"
    assert text in d.reason


def test_outside_session(cfg, gw, st):
    gw.ticks["EURUSD"] = replace(gw.ticks["EURUSD"], time=SERVER_NOW + 11 * 3600)  # 21:00
    d = run(cfg, gw, st)
    assert failed(d) == "terminal_session" and "вне окна торговли" in d.reason
    assert d.reason_code == "outside_window"


def test_session_end_is_exclusive(cfg, gw, st):
    gw.ticks["EURUSD"] = replace(gw.ticks["EURUSD"], time=SERVER_NOW + 10 * 3600 - 1, age_sec=0)  # 19:59:59
    assert run(cfg, gw, st).approved
    gw.ticks["EURUSD"] = replace(gw.ticks["EURUSD"], time=SERVER_NOW + 10 * 3600)  # 20:00
    assert failed(run(cfg, gw, st)) == "terminal_session"


# ---------------------------------------------------------------- 2 data_fresh

def test_stale_tick(cfg, gw, st):
    gw.ticks["EURUSD"] = replace(gw.ticks["EURUSD"], age_sec=31)
    assert failed(run(cfg, gw, st)) == "data_fresh"


def test_unknown_tick_age(cfg, gw, st):
    gw.ticks["EURUSD"] = replace(gw.ticks["EURUSD"], age_sec=math.inf)
    d = run(cfg, gw, st)
    assert failed(d) == "data_fresh"
    assert d.checks[2].values["tick_age_sec"] is None


# ---------------------------------------------------------------- 3 spread

def test_spread_at_limit_passes(cfg, gw, st):
    gw.ticks["EURUSD"] = TickInfo(1.08000, 1.08020, SERVER_NOW, 1.0)  # 20 п. == лимит
    assert run(cfg, gw, st).approved


def test_spread_above_limit(cfg, gw, st):
    gw.ticks["EURUSD"] = TickInfo(1.08000, 1.08021, SERVER_NOW, 1.0)
    assert failed(run(cfg, gw, st)) == "spread"


def test_spread_blocked_today(cfg, gw, st):
    st.sym("EURUSD").spread_blocked_day = DAY
    d = run(cfg, gw, st)
    assert failed(d) == "spread" and "заблокирован" in d.reason


def test_spread_block_expires_next_day(cfg, gw, st):
    st.sym("EURUSD").spread_blocked_day = "2026-10-18"
    assert run(cfg, gw, st).approved


# ---------------------------------------------------------------- 4 limits

def test_global_max_positions(cfg, gw, st):
    gw.pos = [position("GBPUSD", ticket=1), position("USDJPY", price_open=150, sl=149.8, tp=151, ticket=2)]
    d = run(cfg, gw, st)
    assert failed(d) == "limits" and "открыто позиций" in d.reason


def test_per_symbol_max_positions(cfg, gw, st):
    gw.pos = [position("EURUSD", price_open=1.08, sl=1.079, tp=1.085)]
    d = run(cfg, gw, st)
    assert failed(d) == "limits" and "по символу" in d.reason


def test_correlation_group_limit(cfg, gw, st):
    gw.pos = [position("NAS100", price_open=21000, sl=20990, tp=21050, volume=0.5)]
    gw.ticks["US30"] = replace(gw.ticks["US30"], time=SERVER_NOW + 7 * 3600)
    d = run(cfg, gw, st, buy_signal(44990.0, 45003.0), symbol="DJI")
    assert failed(d) == "limits" and "us_indices" in d.reason


def test_correlation_group_does_not_affect_forex(cfg, gw, st):
    gw.pos = [position("NAS100", price_open=21000, sl=20990, tp=21050, volume=0.5)]
    assert run(cfg, gw, st).approved


def test_global_trades_per_day(cfg, gw, st):
    st.global_.trades_today = 6
    d = run(cfg, gw, st)
    assert failed(d) == "limits" and "сделок за день" in d.reason


def test_symbol_trades_per_day(cfg, gw, st):
    st.sym("EURUSD").trades_today = 3
    d = run(cfg, gw, st)
    assert failed(d) == "limits" and "по символу за день" in d.reason


# ---------------------------------------------------------------- 5 daily_loss

def test_daily_loss_reached_blocks_and_requests_day_block(cfg, gw, st):
    gw.deal_list = [deal(1, C.DEAL_ENTRY_OUT, C.DEAL_REASON_SL, profit=-30.0)]
    gw.pos = [position("GBPUSD", profit=-10.0)]
    d = run(cfg, gw, st)
    assert failed(d) == "daily_loss"
    assert ACTION_BLOCK_DAY_LOSS in d.actions
    apply_actions(d, st, DAY)
    assert st.global_.daily_loss_blocked_day == DAY
    gw.pos = []
    gw.deal_list = []
    d2 = run(cfg, gw, st)
    assert failed(d2) == "daily_loss" and "заблокированы" in d2.reason


def test_daily_loss_block_expires_next_day(cfg, gw, st):
    st.global_.daily_loss_blocked_day = "2026-10-18"
    assert run(cfg, gw, st).approved


def test_yesterday_deals_not_counted(cfg, gw, st):
    gw.deal_list = [deal(1, C.DEAL_ENTRY_OUT, profit=-100.0, time=SERVER_NOW - 11 * 3600)]  # вчера
    assert run(cfg, gw, st).approved


def test_apply_actions_noop_without_action(cfg, gw, st):
    d = run(cfg, gw, st)
    apply_actions(d, st, DAY)
    assert st.global_.daily_loss_blocked_day is None


# ---------------------------------------------------------------- 6 sizing

def test_price_already_below_sl_buy(cfg, gw, st):
    sig = buy_signal(symbol_low=1.08100, high=1.08300)  # SL 1.08080 выше ask
    d = run(cfg, gw, st, sig)
    assert failed(d) == "sizing" and "ниже SL" in d.reason


def test_price_already_above_sl_sell(cfg, gw, st):
    sig = sell_signal(low=1.07800, high=1.07900)
    d = run(cfg, gw, st, sig)
    assert failed(d) == "sizing" and "выше SL" in d.reason


def test_min_lot_too_risky(cfg, gw, st):
    gw.specs["EURUSD"] = spec("EURUSD", "EURUSD", volume_min=1.0, volume_step=1.0)
    d = run(cfg, gw, st)
    assert failed(d) == "sizing" and "min лот" in d.reason


# ---------------------------------------------------------------- 7 daily_budget

def test_daily_budget_exceeded(cfg, gw, st):
    gw.deal_list = [deal(1, C.DEAL_ENTRY_OUT, C.DEAL_REASON_SL, profit=-20.0)]
    # открытая GBPUSD: 150 п. * 0.1 лота * $1 = $15 риска
    gw.pos = [position("GBPUSD")]
    d = run(cfg, gw, st)
    assert failed(d) == "daily_budget"
    v = d.checks[7].values
    assert v["loss_today"] == 20.0 and v["open_risk"] == 15.0 and v["new_risk"] == 9.1


def test_daily_budget_exact_limit_passes(cfg, gw, st):
    # 15.9 убытка + 15 риска открытой + 9.1 новой = 40.0
    gw.deal_list = [deal(1, C.DEAL_ENTRY_OUT, profit=-15.9)]
    gw.pos = [position("GBPUSD")]
    d = run(cfg, gw, st)
    assert d.approved, d.reason


def test_daily_budget_profit_does_not_expand(cfg, gw, st):
    gw.deal_list = [deal(1, C.DEAL_ENTRY_OUT, C.DEAL_REASON_TP, profit=+100.0)]
    gw.pos = [position("GBPUSD", volume=0.21)]  # риск $31.5
    d = run(cfg, gw, st)
    assert failed(d) == "daily_budget"          # 0 + 31.5 + 9.1 = 40.6 > 40 (прибыль +100 не засчитана)


def test_daily_budget_counts_commissions(cfg, gw, st):
    gw.deal_list = [deal(1, C.DEAL_ENTRY_IN, commission=-16.0)]
    gw.pos = [position("GBPUSD")]
    assert failed(run(cfg, gw, st)) == "daily_budget"   # 16 + 15 + 9.1 = 40.1


def test_daily_budget_unknown_position_risk(cfg, gw, st):
    gw.pos = [position("GBPUSD", sl=0.0)]
    d = run(cfg, gw, st)
    assert failed(d) == "daily_budget" and "неизвестен" in d.reason


# ---------------------------------------------------------------- 8 stops

def test_stops_level_too_close(cfg, gw, st):
    gw.specs["EURUSD"] = spec("EURUSD", "EURUSD", stops_level=200)
    assert failed(run(cfg, gw, st)) == "stops"


def test_stops_level_at_boundary_passes(cfg, gw, st):
    # bid 1.08000 - SL 1.07880 = 120 п.
    gw.specs["EURUSD"] = spec("EURUSD", "EURUSD", stops_level=120)
    assert run(cfg, gw, st).approved


def test_sell_stops_level(cfg, gw, st):
    gw.specs["EURUSD"] = spec("EURUSD", "EURUSD", stops_level=200)
    assert failed(run(cfg, gw, st, sell_signal())) == "stops"


def test_stops_require_sl_tp(cfg, gw, st, monkeypatch):
    import bot.risk_engine as re_mod
    orig = re_mod.round_price
    monkeypatch.setattr(re_mod, "round_price",
                        lambda p, t, d, m: 0.0 if m == "nearest" else orig(p, t, d, m))
    d = run(cfg, gw, st)
    assert failed(d) == "stops" and "обязательны" in d.reason


# ---------------------------------------------------------------- 9 margin

def test_margin_none(cfg, gw, st):
    gw.margin_per_lot["EURUSD"] = None
    assert failed(run(cfg, gw, st)) == "margin"


def test_margin_insufficient_with_buffer(cfg, gw, st):
    # 0.07 лота * 12000 = 840, *1.2 = 1008 > 1000
    gw.margin_per_lot["EURUSD"] = 12000.0
    d = run(cfg, gw, st)
    assert failed(d) == "margin"
    gw.margin_per_lot["EURUSD"] = 11900.0   # 833 * 1.2 = 999.6
    assert run(cfg, gw, BotState()).approved


# ---------------------------------------------------------------- 10 order_check

def test_order_check_failure(cfg, gw, st):
    gw.check_result = BrokerResult(10019, "No money")
    d = run(cfg, gw, st)
    assert failed(d) == "order_check" and "10019" in d.reason


def test_order_check_request_shape(cfg, gw, st):
    run(cfg, gw, st)
    req = gw.checked[-1]
    assert req["sl"] > 0 and req["tp"] > 0 and req["comment"] == f"EURUSD|{BAR_TIME}|B"
    assert req["type"] == C.ORDER_TYPE_BUY and req["deviation"] == 10


# ---------------------------------------------------------------- 11 idempotency

def test_duplicate_key_in_state(cfg, gw, st):
    st.add_key("EURUSD", f"EURUSD|{BAR_TIME}|B")
    assert failed(run(cfg, gw, st)) == "idempotency"


def test_duplicate_key_allowed_for_retry(cfg, gw, st):
    key = f"EURUSD|{BAR_TIME}|B"
    st.add_key("EURUSD", key)
    assert run(cfg, gw, st, allow_key=key).approved


def test_duplicate_key_in_terminal_even_with_allow(cfg, gw, st):
    key = f"EURUSD|{BAR_TIME}|B"
    gw.deal_list = [deal(1, C.DEAL_ENTRY_IN, comment=key)]
    assert failed(run(cfg, gw, st, allow_key=key)) == "idempotency"


def test_opposite_direction_same_bar_is_other_key(cfg, gw, st):
    st.add_key("EURUSD", f"EURUSD|{BAR_TIME}|B")
    assert run(cfg, gw, st, sell_signal()).approved


# ---------------------------------------------------------------- helpers

def test_idempotency_key_length():
    k = idempotency_key("AVeryLongSymbolNameXYZ", 1792400400, Signal.SELL)
    assert len(k) <= 31 and k.endswith("|S")


def test_round_price_modes():
    assert round_price(1.078805, 1e-5, 5, "down") == 1.07880
    assert round_price(1.078801, 1e-5, 5, "up") == 1.07881
    assert round_price(6000.126, 0.25, 2, "nearest") == 6000.25


def test_spread_points_none_without_tick(cfg, gw):
    gw.ticks.pop("EURUSD")
    assert spread_points(build_snapshot(gw, cfg, "EURUSD")) is None


def test_spread_spike_only_in_session(cfg, gw):
    sc = cfg.symbols["EURUSD"]
    gw.ticks["EURUSD"] = TickInfo(1.08000, 1.08061, SERVER_NOW, 1.0)   # 61 > 3*20
    assert spread_spike(build_snapshot(gw, cfg, "EURUSD"), sc, 3.0) == 61
    gw.ticks["EURUSD"] = TickInfo(1.08000, 1.08060, SERVER_NOW, 1.0)   # 60 == 3*20 -> нет
    assert spread_spike(build_snapshot(gw, cfg, "EURUSD"), sc, 3.0) is None
    gw.ticks["EURUSD"] = TickInfo(1.08000, 1.08300, SERVER_NOW - 10 * 3600, 1.0)  # 00:00, вне сессии
    assert spread_spike(build_snapshot(gw, cfg, "EURUSD"), sc, 3.0) is None


def test_block_symbol_for_spread(st):
    assert block_symbol_for_spread(st, "EURUSD", DAY) is True
    assert block_symbol_for_spread(st, "EURUSD", DAY) is False
    assert st.is_spread_blocked("EURUSD", DAY) and not st.is_spread_blocked("GBPUSD", DAY)


def test_position_risk_usd(gw):
    s = gw.specs["GBPUSD"]
    assert position_risk_usd(position("GBPUSD"), s, "USD", gw.calc_profit) == pytest.approx(15.0)
    assert position_risk_usd(position("GBPUSD", sl=0.0), s, "USD", gw.calc_profit) is None
    assert position_risk_usd(position("GBPUSD"), None, "USD", gw.calc_profit) is None
    # SL перенесён в плюс -> риск 0
    assert position_risk_usd(position("GBPUSD", sl=1.30100), s, "USD", gw.calc_profit) == 0.0
    sell = position("GBPUSD", Signal.SELL, sl=1.29900, tp=1.29)
    assert position_risk_usd(sell, s, "USD", gw.calc_profit) == 0.0
    assert position_risk_usd(position("GBPUSD", sl=1.3), s, "USD", gw.calc_profit) is None  # SL == entry


def test_build_snapshot_contents(cfg, gw):
    gw.pos = [position("GBPUSD", profit=-3.0, comment="GBPUSD|1|B"),
              position("UNKNOWN", ticket=9, sl=1.0)]
    gw.specs["UNKNOWN"] = spec("X", "EURUSD")
    gw.deal_list = [deal(1, C.DEAL_ENTRY_IN, commission=-0.5, comment="EURUSD|2|S"),
                    deal(2, C.DEAL_ENTRY_OUT, profit=-5.0)]
    snap = build_snapshot(gw, cfg, "EURUSD")
    assert snap.realized_pnl_today == pytest.approx(-5.5)
    assert snap.floating_pnl == pytest.approx(-3.0)
    assert set(snap.terminal_keys) == {"GBPUSD|1|B", "EURUSD|2|S"}
    assert snap.positions[0].risk_usd == pytest.approx(15.0)
    assert snap.server_now == SERVER_NOW + 1


def test_build_snapshot_without_tick(cfg, gw):
    gw.ticks.pop("EURUSD")
    gw.deal_list = [deal(1, C.DEAL_ENTRY_OUT, profit=-5.0)]
    snap = build_snapshot(gw, cfg, "EURUSD")
    assert snap.realized_pnl_today == 0.0 and snap.server_now is None


# ---------------------------------------------------------------- stop streak

def test_stop_streak_counts_and_resets(cfg):
    st = BotState()
    deals = [deal(1, C.DEAL_ENTRY_IN), deal(2, C.DEAL_ENTRY_OUT, C.DEAL_REASON_SL, -9),
             deal(3, C.DEAL_ENTRY_OUT, C.DEAL_REASON_SL, -9)]
    closed = update_stop_streak(deals, st)
    assert [d.ticket for d in closed] == [2, 3]
    assert st.global_.consecutive_sl == 2 and not stop_streak_exceeded(st, cfg)
    update_stop_streak(deals, st)                    # повторная обработка ничего не меняет
    assert st.global_.consecutive_sl == 2
    update_stop_streak([deal(4, C.DEAL_ENTRY_OUT, C.DEAL_REASON_SL, -9)], st)
    assert stop_streak_exceeded(st, cfg)
    update_stop_streak([deal(5, C.DEAL_ENTRY_OUT, C.DEAL_REASON_TP, 45)], st)
    assert st.global_.consecutive_sl == 0 and st.global_.last_deal_ticket == 5
