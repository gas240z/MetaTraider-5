"""Пункт 6 (kill-switch), пункт 7 (перезапуск) и сценарии на заглушке терминала."""
import json
import os
from dataclasses import replace

import pytest

from builders import bullish_pin_after, downtrend, eurusd_buy_series, to_market
from env import AuditEnv
from fakes import BAR_TIME, SERVER_NOW, deal, position
from bot import mt5const as C
from bot.main import BotBlocked
from bot.sessions import BrokerSessions, SymbolSchedule
from bot.types import BrokerResult

T0 = SERVER_NOW - 5 * 3600


def sl_deal(t, sym, at):
    return deal(t, C.DEAL_ENTRY_OUT, C.DEAL_REASON_SL, -10.0, time=at, symbol=sym)


def started(tmp_path, **kw):
    e = AuditEnv(tmp_path, **kw)
    e.bot.start()
    return e


# ================================================================ пункт 6: kill-switch

def test_6_connection_loss_with_positions_triggers_after_configured_time(tmp_path):
    e = started(tmp_path)
    limit = e.cfg.kill_switch.connection_lost_sec
    e.gw.pos = [position("GBPUSDm", ticket=1)]
    e.gw.connected = False
    e.bot.run_cycle()
    e.t[0] = limit - 1
    e.bot.run_cycle()
    assert not e.bot.kill.active                        # ещё в пределах лимита
    e.t[0] = limit + 1
    e.bot.run_cycle()
    assert e.bot.kill.active and "нет связи" in e.bot.state.global_.kill_switch.reason
    assert not e.bot.state.global_.kill_switch.positions_closed     # закрыть нельзя, пока нет связи
    e.gw.connected = True
    e.bot.run_cycle()                                   # связь вернулась -> позиции закрываются
    assert e.gw.pos == [] and e.bot.state.global_.kill_switch.positions_closed


def test_6_connection_loss_without_positions_is_soft_pause_not_kill(tmp_path):
    e = started(tmp_path)
    e.gw.connected = False
    e.bot.run_cycle()
    e.t[0] = e.cfg.kill_switch.connection_lost_sec + 1
    e.bot.run_cycle()
    assert not e.bot.kill.active and "connection_lost" in e.n.names()


def test_6_three_separate_stop_events_trigger(tmp_path):
    e = started(tmp_path)
    e.gw.pos = [position("GBPUSDm", ticket=1)]
    e.gw.deal_list = [sl_deal(11, "EURUSDm", T0), sl_deal(12, "USTECm", T0 + 61 * 60),
                      sl_deal(13, "XAUUSDm", T0 + 122 * 60)]
    e.bot.run_cycle()
    assert e.bot.kill.active and e.bot.state.global_.consecutive_sl == 3 and e.gw.pos == []


def test_6_three_indices_in_one_move_are_one_event(tmp_path):
    e = started(tmp_path)
    assert e.cfg.kill_switch.sl_cluster_enabled and e.cfg.kill_switch.sl_cluster_window_min == 60
    e.gw.deal_list = [sl_deal(21, "USTECm", T0), sl_deal(22, "US500m", T0 + 120), sl_deal(23, "US30m", T0 + 300)]
    e.bot.run_cycle()
    assert e.bot.state.global_.consecutive_sl == 1 and not e.bot.kill.active


def test_6_cluster_plus_two_other_events_trigger(tmp_path):
    e = started(tmp_path)
    e.gw.deal_list = [sl_deal(31, "USTECm", T0), sl_deal(32, "US500m", T0 + 60), sl_deal(33, "EURUSDm", T0 + 90),
                      sl_deal(34, "XAUUSDm", T0 + 120)]
    e.bot.run_cycle()
    assert e.bot.state.global_.consecutive_sl == 3 and e.bot.kill.active


def test_6_position_mismatch_triggers(tmp_path):
    e = started(tmp_path)
    e.gw.candles["EURUSDm"] = eurusd_buy_series(BAR_TIME)
    e.gw.position_tweak = lambda p: replace(p, sl=0.0)          # брокер открыл без SL
    e.bot.run_cycle()
    assert e.bot.kill.active and "расхождение позиции" in e.bot.state.global_.kill_switch.reason
    assert e.gw.pos == []                                        # позиция закрыта kill-switch


def test_6_unexpected_error_triggers(tmp_path):
    e = AuditEnv(tmp_path)

    def boom(*a, **k):
        raise RuntimeError("непредвиденная ошибка")
    e.gw.closed_candles = boom
    e.bot.run(max_cycles=2)
    assert e.bot.kill.active and "необработанная ошибка" in e.bot.state.global_.kill_switch.reason


def test_6_block_survives_restart(tmp_path):
    e = started(tmp_path)
    e.bot.kill.trigger("проверка")
    bot2 = e.new_bot()
    with pytest.raises(BotBlocked):
        bot2.start()
    bot3 = e.new_bot()                                          # и после ещё одного перезапуска
    with pytest.raises(BotBlocked):
        bot3.start()


def test_6_restart_closes_leftover_positions_but_stays_blocked(tmp_path):
    e = started(tmp_path)
    e.gw.connected = False
    e.gw.pos = [position("GBPUSDm", ticket=1)]
    e.bot.kill.trigger("проверка без связи")
    assert e.gw.pos                                             # без связи не закрылась
    e.gw.connected = True
    with pytest.raises(BotBlocked):
        e.new_bot().start()
    assert e.gw.pos == []


# ================================================================ пункт 7: перезапуск

def test_7_restart_does_not_duplicate_same_bar(tmp_path):
    e = started(tmp_path)
    e.gw.candles["EURUSDm"] = eurusd_buy_series(BAR_TIME)
    e.bot.run_cycle()
    assert len(e.orders()) == 1
    bot2 = e.new_bot()
    bot2.start()
    bot2.run_cycle()
    assert len(e.orders()) == 1


def test_7_restart_with_lost_state_still_no_duplicate(tmp_path):
    e = started(tmp_path)
    e.gw.candles["EURUSDm"] = eurusd_buy_series(BAR_TIME)
    e.bot.run_cycle()
    for f in os.listdir(os.path.dirname(e.cfg.runtime.state_file)):
        if f.startswith("state.json"):
            os.remove(os.path.join(os.path.dirname(e.cfg.runtime.state_file), f))
    bot2 = e.new_bot()
    bot2.start()
    bot2.run_cycle()
    assert len(e.orders()) == 1
    dec = e.decisions()[-1]
    assert not dec["approved"] and dec["reason_code"] in ("max_symbol_positions", "duplicate")


def test_7_restart_keeps_open_position_untouched_and_counted(tmp_path):
    e = started(tmp_path)
    e.gw.candles["EURUSDm"] = eurusd_buy_series(BAR_TIME)
    e.bot.run_cycle()
    pos_before = list(e.gw.pos)
    bot2 = e.new_bot()
    bot2.start()
    bot2.run_cycle()
    assert e.gw.pos == pos_before                               # позиция на месте, SL/TP не тронуты
    sent_after = e.gw.sent[1:]
    assert all(r.get("position") is None for r in sent_after)   # закрывающих ордеров не было
    snap = json.load(open(os.path.join(os.path.dirname(e.cfg.runtime.state_file), "snapshot.json")))
    assert [p["ticket"] for p in snap["positions"]] == [pos_before[0].ticket]


def test_7_crash_between_key_save_and_result(tmp_path):
    """Процесс упал сразу после order_send (ответ не получен), позиция у брокера открылась."""
    e = started(tmp_path)
    e.gw.candles["EURUSDm"] = eurusd_buy_series(BAR_TIME)

    def crash(req):
        e.gw.next_ticket += 1
        e.gw.pos.append(position("EURUSDm", price_open=req["price"], sl=req["sl"], tp=req["tp"],
                                 volume=req["volume"], comment=req["comment"], ticket=e.gw.next_ticket))
        raise KeyboardInterrupt                                # процесс прерван
    e.gw.send_queue = [crash]
    with pytest.raises(KeyboardInterrupt):
        e.bot.run_cycle()
    bot2 = e.new_bot()
    bot2.start()
    bot2.run_cycle()
    assert len(e.gw.pos) == 1 and len(e.orders()) == 1


# ================================================================ сценарии на заглушке

def test_s_connection_drop_during_send_filled(tmp_path):
    e = started(tmp_path)
    e.gw.candles["EURUSDm"] = eurusd_buy_series(BAR_TIME)

    def lost_but_filled(req):
        e.gw.next_ticket += 1
        e.gw.pos.append(position("EURUSDm", price_open=req["price"], sl=req["sl"], tp=req["tp"],
                                 volume=req["volume"], comment=req["comment"], ticket=e.gw.next_ticket))
        return BrokerResult(-1, "order_send None: (-10004, 'No IPC connection')")
    e.gw.send_queue = [lost_but_filled]
    e.bot.run_cycle()
    ex = [r for r in e.records("event") if r.get("event") == "execution"][-1]
    assert ex["status"] == "opened" and len(e.orders()) == 1 and not e.bot.kill.active


def test_s_connection_drop_during_send_not_filled(tmp_path):
    e = started(tmp_path)
    e.gw.candles["EURUSDm"] = eurusd_buy_series(BAR_TIME)
    e.gw.send_queue = [BrokerResult(-1, "order_send None")]
    e.bot.run_cycle()
    e.bot.run_cycle()
    ex = [r for r in e.records("event") if r.get("event") == "execution"][-1]
    assert ex["status"] == "unknown" and len(e.orders()) == 1     # повторной отправки нет
    assert "order_unknown" in e.n.names() and not e.bot.kill.active


def test_s_requote_retry_one_position(tmp_path):
    e = started(tmp_path)
    e.gw.candles["EURUSDm"] = eurusd_buy_series(BAR_TIME)
    e.gw.send_queue = [BrokerResult(C.TRADE_RETCODE_REQUOTE, "Requote")]
    e.bot.run_cycle()
    assert len(e.orders()) == 2 and len(e.gw.pos) == 1
    assert len(e.decisions()) >= 2                                # повтор — с полным прогоном Risk Engine


def test_s_requote_limit_respected(tmp_path):
    e = started(tmp_path)
    e.gw.candles["EURUSDm"] = eurusd_buy_series(BAR_TIME)
    e.gw.send_queue = [BrokerResult(C.TRADE_RETCODE_REQUOTE, "Requote")] * 5
    e.bot.run_cycle()
    assert len(e.orders()) == 1 + e.cfg.risk.order_retries and e.gw.pos == []


def test_s_partial_fill_accepted_with_alert(tmp_path):
    e = started(tmp_path)
    e.gw.candles["EURUSDm"] = eurusd_buy_series(BAR_TIME)
    e.gw.position_tweak = lambda p: replace(p, volume=0.01)
    e.bot.run_cycle()
    assert "position_partial" in e.n.names() and not e.bot.kill.active and len(e.gw.pos) == 1


@pytest.mark.parametrize("how", ["schedule", "order_check", "order_send"])
def test_s_closed_market_normal_refusal(tmp_path, how):
    e = started(tmp_path)
    e.gw.candles["EURUSDm"] = eurusd_buy_series(BAR_TIME)
    if how == "schedule":
        e.bot.sessions = BrokerSessions(symbols={"EURUSDm": SymbolSchedule("EURUSDm", {1: [(0, 1440)]}, "script")})
    elif how == "order_check":
        e.gw.check_result = BrokerResult(C.TRADE_RETCODE_MARKET_CLOSED, "Market closed")
    else:
        e.gw.send_queue = [BrokerResult(C.TRADE_RETCODE_MARKET_CLOSED, "Market closed")]
    e.bot.run_cycle()
    assert e.gw.pos == [] and not e.bot.kill.active
    if how != "order_send":
        assert e.decisions()[-1]["reason_code"] == "market_closed" and e.orders() == []


def test_s_three_indices_signal_at_once(tmp_path):
    e = started(tmp_path)
    for b, base, unit, digits in (("USTECm", 21000.0, 1.0, 2), ("US500m", 6000.0, 0.5, 2), ("US30m", 45000.0, 1.0, 1)):
        e.gw.candles[b] = to_market(bullish_pin_after(downtrend()), base, unit, BAR_TIME, digits)
    e.bot.run_cycle()
    opened = sorted(o["symbol"] for o in e.orders())
    assert opened == ["US30m", "US500m", "USTECm"], [d.get("reason") for d in e.decisions()]
    assert not any(d.get("reason_code") == "correlation_group" for d in e.decisions())
    total_risk = sum(json.loads(json.dumps(d))["checks"][6]["values"]["risk_usd"] for d in e.decisions())
    assert total_risk <= e.cfg.risk.daily_loss_limit_usd
