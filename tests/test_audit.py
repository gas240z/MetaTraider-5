"""Пункты аудита: неясный ответ order_send, старт с kill-switch, курсор без тиков, битый state,
счётчики из истории терминала, догрузка сделок, мягкая пауза по связи, смещение GMT,
пропущенный дневной итог, неттинг, частичное исполнение, одна дата сервера на цикл."""
import json
import os
from dataclasses import replace

import pytest

from fakes import BAR_TIME, SERVER_NOW, UTC_NOW, deal, position
from bot import mt5const as C
from bot.main import BotBlocked, SOFT_PAUSE_AFTER_RECONNECT_SEC
from bot.state import BotState, StateCorrupted, StateStore
from bot.types import BrokerResult
from test_executor import Env as ExEnv
from test_main import Env


# ---------------------------------------------------------------- ВЫСОКИЕ

def test_unclear_send_position_found_by_key(tmp_path):
    e = ExEnv(tmp_path)

    def timeout_but_filled(req):
        e.gw.pos.append(position("EURUSD", volume=req["volume"], price_open=req["price"], sl=req["sl"],
                                 tp=req["tp"], comment=req["comment"], ticket=777))
        return BrokerResult(10012, "Request timeout")

    e.gw.send_queue = [timeout_but_filled]
    r = e.run()
    assert r.status == "opened" and r.position.ticket == 777 and len(e.gw.sent) == 1


def test_unclear_send_position_not_found_is_unknown(tmp_path):
    e = ExEnv(tmp_path)
    e.gw.send_queue = [BrokerResult(10012, "Request timeout")]
    r = e.run()
    assert r.status == "unknown" and "order_unknown" in e.event_names()
    assert len(e.gw.sent) == 1 and not e.state.global_.kill_switch.active      # без повторной отправки


def test_explicit_market_closed_not_retried_not_kill(tmp_path):
    e = ExEnv(tmp_path)
    e.gw.send_queue = [BrokerResult(C.TRADE_RETCODE_MARKET_CLOSED, "Market closed")]
    r = e.run()
    assert r.status == "broker_error" and len(e.gw.sent) == 1 and not e.state.global_.kill_switch.active


def test_start_with_kill_switch_closes_leftover_positions(tmp_path):
    e = Env(tmp_path)
    ks = e.bot.state.global_.kill_switch
    ks.active, ks.reason, ks.positions_closed = True, "3 стопа подряд", False
    e.gw.pos = [position("GBPUSD")]
    with pytest.raises(BotBlocked) as ex:
        e.bot.start()
    assert e.gw.pos == [] and "закрыты при старте" in str(ex.value)
    assert e.bot.state.global_.kill_switch.active                      # блокировка остаётся


# ---------------------------------------------------------------- СРЕДНИЕ

def test_first_start_without_ticks_remembers_last_deal(tmp_path):
    e = Env(tmp_path)
    e.gw.ticks = {}
    e.gw.deal_list = [deal(i, C.DEAL_ENTRY_OUT, C.DEAL_REASON_SL, -10) for i in (11, 12, 13)]
    e.bot.start()
    assert e.bot.state.global_.last_deal_ticket == 13 and e.bot.state.global_.cursor_initialized
    assert e.bot.state.global_.consecutive_sl == 0


def _write_state(path, st):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    StateStore(path).save(st)


def test_broken_state_restored_from_bak(tmp_path):
    p = str(tmp_path / "state" / "state.json")
    st = BotState()
    st.global_.consecutive_sl = 2
    _write_state(p, st)
    open(p, "w").write("{broken")
    e = Env(tmp_path)
    assert e.bot.state.global_.consecutive_sl == 2 and e.store.load_note == "restored_from_bak"
    e.bot.start()
    assert "state_restored" in e.n.names()
    assert any(f.startswith("state.json.broken-") for f in os.listdir(tmp_path / "state"))


def test_broken_state_without_bak_refuses_clearly(tmp_path):
    p = tmp_path / "state" / "state.json"
    p.parent.mkdir(parents=True)
    p.write_text("{broken")
    with pytest.raises(StateCorrupted) as ex:
        Env(tmp_path)
    assert "state.json" in str(ex.value)


def test_trade_counters_restored_from_terminal_history(tmp_path):
    e = Env(tmp_path)
    e.gw.deal_list = [deal(21, C.DEAL_ENTRY_IN, time=SERVER_NOW - 3600, symbol="GBPUSD"),
                      deal(22, C.DEAL_ENTRY_IN, time=SERVER_NOW - 1800, symbol="GBPUSD")]
    e.bot.start()
    assert e.bot.state.global_.trades_today == 2 and e.bot.state.sym("GBPUSD").trades_today == 2


def test_catch_up_deals_closed_while_offline(tmp_path):
    e = Env(tmp_path)
    g = e.bot.state.global_
    g.cursor_initialized, g.last_deal_ticket, g.last_deal_time = True, 30, SERVER_NOW - 5 * 86400
    g.day = "2026-10-19"
    e.gw.deal_list = [deal(31, C.DEAL_ENTRY_OUT, C.DEAL_REASON_TP, 25.0, time=SERVER_NOW - 4 * 86400)]
    e.bot.start()
    closed = [p for ev, p, _ in e.n.events if ev == "trade_closed"]
    assert len(closed) == 1 and closed[0]["note"] == "закрыта, пока бот не работал"
    assert g.last_deal_ticket == 31


def test_catch_up_many_deals_summarised(tmp_path):
    e = Env(tmp_path)
    g = e.bot.state.global_
    g.cursor_initialized, g.last_deal_ticket, g.last_deal_time = True, 40, SERVER_NOW - 3 * 86400
    g.day = "2026-10-19"
    e.gw.deal_list = [deal(41 + i, C.DEAL_ENTRY_OUT, C.DEAL_REASON_SL, -5.0, time=SERVER_NOW - 86400 * 2 + i)
                      for i in range(4)]
    e.bot.start()
    names = e.n.names()
    assert "offline_trades" in names and "trade_closed" not in names
    assert g.consecutive_sl == 4


def test_connection_loss_without_positions_soft_pause(tmp_path):
    e = Env(tmp_path)
    e.bot.start()
    e.gw.connected = False
    e.t[0] = 0.0
    e.bot.run_cycle()
    e.t[0] = 61.0
    e.bot.run_cycle()
    e.t[0] = 120.0
    e.bot.run_cycle()
    assert not e.bot.kill.active
    assert e.n.names().count("connection_lost") == 1
    e.gw.connected = True
    e.t[0] = 130.0
    e.bot.run_cycle()                                                  # мягкая пауза после восстановления
    assert "connection_restored" in e.n.names() and e.orders() == []
    rej = [p for ev, p, _ in e.n.events if ev == "order_rejected"]
    assert rej and rej[-1]["code"] == "soft_pause"


def test_soft_pause_ends_after_reconnect_delay(tmp_path):
    e = Env(tmp_path)
    e.bot.start()
    e.gw.connected = False
    e.bot.run_cycle()
    e.gw.connected = True
    e.t[0] = 10.0
    e.bot.run_cycle()
    assert e.bot.bot_status() == "soft_pause"
    e.bot.state.sym("EURUSD").last_processed_bar_time = None
    e.t[0] = 10.0 + SOFT_PAUSE_AFTER_RECONNECT_SEC + 1
    e.bot.run_cycle()
    assert len(e.orders()) == 1 and e.bot.bot_status() == "running"


def test_connection_loss_with_positions_still_kill_switch(tmp_path):
    e = Env(tmp_path)
    e.bot.start()
    e.gw.pos = [position("GBPUSD")]
    e.gw.connected = False
    e.bot.run_cycle()
    e.t[0] = 61.0
    e.bot.run_cycle()
    assert e.bot.kill.active and "при открытых позициях" in e.bot.state.global_.kill_switch.reason


def test_gmt_offset_recomputed_with_alert(tmp_path):
    e = Env(tmp_path)
    e.bot.start()
    assert e.bot.gmt_offset == 180
    e.bot.utc_clock = lambda: UTC_NOW + 3600                       # сервер перешёл на GMT+2
    e.bot.run_cycle()
    assert e.bot.gmt_offset == 120 and "gmt_offset_changed" in e.n.names()
    assert e.store.load().global_.gmt_offset_min == 120


def test_partial_fill_in_cycle_not_kill(tmp_path):
    e = Env(tmp_path)
    e.bot.start()
    e.gw.position_tweak = lambda p: replace(p, volume=0.01)
    e.bot.run_cycle()
    assert not e.bot.kill.active and "position_partial" in e.n.names()


# ---------------------------------------------------------------- НИЗКИЕ

def test_missed_daily_summary_sent_on_start(tmp_path):
    e = Env(tmp_path)
    g = e.bot.state.global_
    g.day, g.cursor_initialized = "2026-10-16", True
    e.bot.start()
    p = [p for ev, p, _ in e.n.events if ev == "daily_summary"][0]
    assert p["day"] == "2026-10-16 (сервер)" and "не работал" in p["note"]
    assert g.last_summary_day == "2026-10-16"
    e.bot.run_cycle()
    assert e.n.names().count("daily_summary") == 1                     # не дублируется


def test_netting_account_warning_on_start(tmp_path):
    e = Env(tmp_path)
    e.gw.acc = replace(e.gw.acc, margin_mode=C.ACCOUNT_MARGIN_MODE_RETAIL_NETTING)
    e.bot.start()
    assert "netting_account" in e.n.names()


def test_one_server_time_per_cycle(tmp_path):
    e = Env(tmp_path)
    e.bot.start()
    e.gw.ticks["GBPUSD"] = replace(e.gw.ticks["GBPUSD"], time=SERVER_NOW + 5)
    e.bot.run_cycle()
    assert e.bot.cycle_now == SERVER_NOW + 6                           # самый свежий тик + возраст


def test_market_closed_rejection_alert_throttled(tmp_path):
    from bot.sessions import BrokerSessions, SymbolSchedule
    e = Env(tmp_path)
    e.bot.start()
    e.bot.sessions = BrokerSessions(symbols={"EURUSD": SymbolSchedule("EURUSD", {1: [(0, 1440)]}, "script")})
    e.bot.run_cycle()
    rej = [(p, k) for ev, p, k in e.n.events if ev == "order_rejected"]
    assert rej and rej[0][0]["code"] == "market_closed" and rej[0][1] == "EURUSD:reject:market_closed"
    assert not e.bot.kill.active


def test_sessions_loaded_at_start_with_info(tmp_path):
    e = Env(tmp_path)
    e.bot.start()
    assert e.bot.sessions is not None
    ev = [r for r in e.records("event") if r.get("event") == "sessions_loaded"][0]
    assert ev["file_found"] is False and ev["problems"]
    assert "sessions_info" in e.n.names()


def test_sessions_file_from_script_used(tmp_path):
    f = tmp_path / "s.json"
    f.write_text(json.dumps({"format": 1, "generated_gmt": "2026.10.19 06:00:00",
                             "symbols": {"EURUSD": {d: [["00:00", "24:00"]] for d in
                                                    ("mon", "tue", "wed", "thu", "fri")}}}), encoding="utf-8")
    e = Env(tmp_path, mutate=lambda raw: raw["runtime"].update(sessions_file=str(f)))
    e.bot.start()
    assert e.bot.sessions.get("EURUSD").source == "script"
    e.bot.run_cycle()
    assert len(e.orders()) == 1
