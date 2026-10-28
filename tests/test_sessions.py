"""Сессии брокера: файл скрипта, история M1 (24 ч, 23 ч, перерыв), конфликты окна, закрытый рынок."""
import json
import os
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from fakes import BAR_TIME, SERVER_NOW, UTC_NOW, FakeGateway, buy_signal, make_cfg
from bot import mt5const as C
from bot.config import Session
from bot.risk_engine import build_snapshot, evaluate, spread_spike
from bot.sessions import (BrokerSessions, SymbolSchedule, default_file_path, describe_conflicts,
                          from_history, load_broker_sessions, parse_script_file)
from bot.state import BotState
from bot.types import BrokerResult

MON = datetime(2026, 10, 19, tzinfo=timezone.utc)        # SERVER_NOW — понедельник 10:00
DAY = 86400


def ts(day_offset, hh, mm=0):
    return int(MON.timestamp()) + day_offset * DAY + hh * 3600 + mm * 60


def script_text(symbols, generated="2026.10.18 12:00:00"):
    return json.dumps({"format": 1, "generated_gmt": generated, "symbols": symbols})


def weekdays(ivs):
    return {d: ivs for d in ("mon", "tue", "wed", "thu", "fri")}


def m1_week_times(weeks, open_ranges, skip=lambda t: False):
    """Времена M1-баров пн–пт за N недель по интервалам [(час_с, час_по)]."""
    out = []
    start = int(MON.timestamp()) - weeks * 7 * DAY
    for w in range(weeks):
        for d in range(5):
            base = start + (w * 7 + d) * DAY
            for a, b in open_ranges:
                for m in range(int(a * 60), int(b * 60)):
                    t = base + m * 60
                    if not skip(t):
                        out.append(t)
    return out


# ---------------------------------------------------------------- файл скрипта

def test_parse_script_file_24h_and_weekend():
    scheds, gen = parse_script_file(script_text({"EURUSDm": {**weekdays([["00:00", "24:00"]]), "sat": [], "sun": []}}))
    s = scheds["EURUSDm"]
    assert gen == datetime(2026, 10, 18, 12, tzinfo=timezone.utc) and s.source == "script"
    assert s.is_open(ts(0, 0)) and s.is_open(ts(4, 23, 59))
    assert not s.is_open(ts(5, 10))                            # суббота
    assert s.next_open(ts(5, 10)) == ts(7, 0)                  # открытие в понедельник 00:00
    assert s.describe() == "пн–пт 00:00–24:00; сб, вс закрыто"


def test_parse_script_file_23h_with_break_and_end_zero():
    scheds, _ = parse_script_file(script_text({"XAUUSDm": weekdays([["01:00", "00:00"]])}))
    s = scheds["XAUUSDm"]                                       # "00:00" как конец = 24:00
    assert not s.is_open(ts(0, 0, 30)) and s.is_open(ts(0, 1)) and s.is_open(ts(0, 23, 59))
    scheds, _ = parse_script_file(script_text({"USTECm": weekdays([["01:00", "21:00"], ["21:05", "24:00"]])}))
    s = scheds["USTECm"]
    assert s.is_open(ts(1, 20, 59)) and not s.is_open(ts(1, 21, 2)) and s.is_open(ts(1, 21, 5))
    assert "01:00–21:00, 21:05–24:00" in s.describe()


@pytest.mark.parametrize("bad", ["not json", json.dumps({"x": 1}), json.dumps({"symbols": {"A": {"mon": [["25:00", "26:00"]]}}})])
def test_parse_script_file_errors(bad):
    with pytest.raises(Exception):
        parse_script_file(bad)


def test_load_from_script_file_age_and_stale(tmp_path):
    p = tmp_path / "metatraider_sessions.json"
    p.write_text(script_text({"EURUSDm": weekdays([["00:00", "24:00"]])}, "2026.10.18 12:00:00"), encoding="utf-8")
    gw = FakeGateway()
    now = datetime(2026, 10, 19, 12, tzinfo=timezone.utc).timestamp()
    s = load_broker_sessions(gw, ["EURUSDm"], str(p), now)
    assert s.file_found and s.file_age_days == pytest.approx(1.0) and not s.file_stale
    assert s.source_text("EURUSDm") == "скрипт, файлу 1 дн."
    s = load_broker_sessions(gw, ["EURUSDm"], str(p), now + 40 * DAY)
    assert s.file_stale and "УСТАРЕЛ" in s.source_text("EURUSDm")


def test_load_falls_back_to_history_and_reports_bad_file(tmp_path):
    p = tmp_path / "metatraider_sessions.json"
    p.write_text("{broken", encoding="utf-8")
    gw = FakeGateway()
    gw.m1_times["US30m"] = m1_week_times(3, [(1, 24)])
    s = load_broker_sessions(gw, ["US30m", "NOPE"], str(p), UTC_NOW)
    assert s.file_found and s.file_error and s.get("US30m").source == "history"
    assert s.get("NOPE") is None and s.source_text("NOPE") == "нет данных"
    assert "история M1" in s.source_text("US30m")
    missing = load_broker_sessions(gw, ["US30m"], str(tmp_path / "none.json"), UTC_NOW)
    assert not missing.file_found and missing.file_error is None


def test_default_file_path():
    assert default_file_path(None) is None
    assert default_file_path("C:/data").replace("\\", "/") == "C:/data/MQL5/Files/metatraider_sessions.json"


# ---------------------------------------------------------------- история M1

def test_history_24h_session():
    s = from_history("EURUSDm", m1_week_times(3, [(0, 24)]))
    assert s.describe() == "пн–пт 00:00–24:00; сб, вс закрыто"


def test_history_23h_session_and_small_gaps_merged():
    # 01:00–24:00, внутри дыры по 10 минут (нет тиков) — склеиваются
    times = m1_week_times(3, [(1, 24)], skip=lambda t: (t // 60) % 120 < 10 and (t // 3600) % 24 != 1)
    s = from_history("XAUUSDm", times)
    assert s.days[0] == [(60, 1440)]
    assert not s.is_open(ts(0, 0, 30)) and s.is_open(ts(0, 1, 0))


def test_history_break_detected():
    s = from_history("USTECm", m1_week_times(3, [(1, 22), (23, 24)]))
    assert s.days[2] == [(60, 1320), (1380, 1440)]
    assert not s.is_open(ts(2, 22, 30)) and s.is_open(ts(2, 23, 0))


def test_history_too_short_or_empty():
    assert from_history("X", []) is None
    assert from_history("X", [ts(0, 10), ts(1, 10)]) is None


# ---------------------------------------------------------------- окно config против брокера

def test_window_conflicts_only_on_trading_days():
    s = SymbolSchedule("XAUUSDm", {d: [(60, 1440)] for d in range(5)}, "script")
    conflicts = s.window_conflicts(Session.parse("00:00-24:00"))
    assert conflicts == [(d, (0, 60)) for d in range(5)]               # выходные не считаются
    assert describe_conflicts(conflicts) == "пн,вт,ср,чт,пт 00:00–01:00"
    assert s.window_conflicts(Session.parse("01:00-24:00")) == []


def test_shifted_to_pc_time_wraps_days():
    s = SymbolSchedule("X", {d: [(0, 1440)] for d in range(5)}, "script")
    baku = s.shifted(60)                                               # сервер GMT+3 -> Баку GMT+4
    assert baku.days[0] == [(60, 1440)] and baku.days[5] == [(0, 60)]
    assert s.shifted(0).days == s.days


# ---------------------------------------------------------------- Risk Engine: проверка 1 по брокеру

def sessions_for(broker, ivs_by_day):
    return BrokerSessions(symbols={broker: SymbolSchedule(broker, ivs_by_day, "script")})


def test_market_closed_by_broker_schedule_is_normal_refusal():
    cfg, gw = make_cfg(), FakeGateway()
    sess = sessions_for("EURUSD", {d: [(11 * 60, 20 * 60)] for d in range(5)})   # в 10:00 закрыто
    d = evaluate(buy_signal(), build_snapshot(gw, cfg, "EURUSD", sessions=sess), BotState(), cfg, gw)
    assert not d.approved and d.failed_check == "terminal_session" and d.reason_code == "market_closed"
    assert "рынок закрыт" in d.reason and "11:00 сервер" in d.reason


def test_market_open_by_schedule_approved_and_unknown_schedule_skips():
    cfg, gw = make_cfg(), FakeGateway()
    sess = sessions_for("EURUSD", {d: [(0, 1440)] for d in range(5)})
    assert evaluate(buy_signal(), build_snapshot(gw, cfg, "EURUSD", sessions=sess), BotState(), cfg, gw).approved
    assert evaluate(buy_signal(), build_snapshot(gw, cfg, "EURUSD", sessions=BrokerSessions()), BotState(),
                    cfg, gw).approved


def test_break_inside_day_is_market_closed():
    cfg, gw = make_cfg(), FakeGateway()
    sess = sessions_for("EURUSD", {0: [(0, 9 * 60 + 55), (10 * 60 + 5, 1440)]})     # перерыв 09:55–10:05
    d = evaluate(buy_signal(), build_snapshot(gw, cfg, "EURUSD", sessions=sess), BotState(), cfg, gw)
    assert d.reason_code == "market_closed" and "10:05 сервер" in d.reason


def test_order_check_market_closed_is_normal_refusal():
    cfg, gw = make_cfg(), FakeGateway()
    gw.check_result = BrokerResult(C.TRADE_RETCODE_MARKET_CLOSED, "Market closed")
    d = evaluate(buy_signal(), build_snapshot(gw, cfg, "EURUSD"), BotState(), cfg, gw)
    assert not d.approved and d.failed_check == "order_check" and d.reason_code == "market_closed"


def test_stale_tick_is_normal_refusal():
    cfg, gw = make_cfg(), FakeGateway()
    gw.ticks["EURUSD"] = replace(gw.ticks["EURUSD"], age_sec=600)
    d = evaluate(buy_signal(), build_snapshot(gw, cfg, "EURUSD"), BotState(), cfg, gw)
    assert not d.approved and d.reason_code == "stale_tick"


def test_spread_spike_ignored_when_market_closed():
    cfg, gw = make_cfg(), FakeGateway()
    gw.ticks["EURUSD"] = replace(gw.ticks["EURUSD"], ask=gw.ticks["EURUSD"].bid + 0.00100)   # 100 п.
    sc = cfg.symbols["EURUSD"]
    open_s = sessions_for("EURUSD", {0: [(0, 1440)]})
    closed_s = sessions_for("EURUSD", {1: [(0, 1440)]})
    assert spread_spike(build_snapshot(gw, cfg, "EURUSD", sessions=open_s), sc, 3.0) == 100
    assert spread_spike(build_snapshot(gw, cfg, "EURUSD", sessions=closed_s), sc, 3.0) is None
