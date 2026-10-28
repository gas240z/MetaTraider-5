"""Качество исполнения (bot/execution_log.py): запись, расчёт, report и ДОКАЗАТЕЛЬСТВА НЕИЗМЕННОСТИ.

1. Характеризация: сценарии сигнал → Risk Engine → ордер → сверка дают побайтно тот же
   результат, что эталон, снятый на коде ДО правки (tests/data/characterization_baseline.json).
2. Сбой внутри execution_log (запись, расчёт, диск, очередь) не меняет торговлю.
3. Новых обращений к шлюзу нет: журнал вызовов одинаков с записью и без неё.
"""
import json
import os
import queue
from dataclasses import replace
from types import SimpleNamespace

import pytest

import characterization
from fakes import BAR_TIME, SERVER_NOW, UTC_NOW, make_cfg, position, spec
from bot import execution_log as X
from bot import mt5const as C
from bot.cli import run_report
from bot.types import BrokerResult, CheckResult, OrderPlan, Signal
from test_main import Env

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASELINE = os.path.join(ROOT, "tests", "data", "characterization_baseline.json")


def records(path, type_):
    try:
        return [json.loads(l) for l in open(path, encoding="utf-8") if json.loads(l).get("type") == type_]
    except FileNotFoundError:
        return []


def exec_lines(cfg):
    p = X.reports_path(cfg.runtime.log_file)
    return [json.loads(l) for l in open(p, encoding="utf-8")] if os.path.exists(p) else []


# ======================================================================
# Доказательства неизменности
# ======================================================================

def test_characterization_matches_baseline_byte_for_byte():
    now = json.dumps(characterization.run_all(ROOT), ensure_ascii=False, indent=1, sort_keys=True)
    with open(BASELINE, encoding="utf-8") as f:
        assert now == f.read()


def test_characterization_scenarios_cover_trading_paths():
    base = json.load(open(BASELINE, encoding="utf-8"))
    status = {k: [r.get("status") for r in v["log_records"] if r.get("event") == "execution"]
              for k, v in base.items()}
    assert status == {"happy": ["opened"], "requote_then_fill": ["opened"], "partial": ["opened_partial"],
                      "unclear_found": ["opened"], "slipped_fill": ["opened"], "mismatch_kill": ["mismatch"],
                      "broker_reject": ["broker_error"]}
    assert base["requote_then_fill"]["order_send_requests"].__len__() == 2
    assert base["mismatch_kill"]["state"]["global"]["kill_switch"]["active"] is True


def _run_scenario(name, tmp_path):
    return characterization._scenario(name, str(tmp_path), characterization._tweaks()[name])


@pytest.mark.parametrize("name", ["happy", "slipped_fill", "requote_then_fill", "partial"])
def test_no_new_gateway_calls(name, tmp_path, monkeypatch):
    with_log = _run_scenario(name, tmp_path / "a")
    monkeypatch.setattr(X, "record_execution", lambda *a, **k: None)       # запись выключена
    without = _run_scenario(name, tmp_path / "b")
    assert with_log["gateway_calls"] == without["gateway_calls"]
    assert with_log["gateway_call_count"] == without["gateway_call_count"]
    base = json.load(open(BASELINE, encoding="utf-8"))[name]
    assert with_log["gateway_call_count"] == base["gateway_call_count"]


def _trading_view(e):
    st = json.load(open(e.cfg.runtime.state_file, encoding="utf-8"))
    st["global"]["kill_switch"].pop("at", None)
    return {"sent": e.gw.sent, "checked": e.gw.checked, "events": [(a, b, c) for a, b, c in e.n.events],
            "state": st, "kill": e.bot.kill.active}


def _cycle(tmp_path, sub):
    e = Env(tmp_path / sub)
    e.bot.start()
    results = [e.bot.run_cycle(), e.bot.run_cycle()]
    X.flush()
    return e, results


def test_failure_in_record_call_does_not_affect_trading(tmp_path, monkeypatch):
    ok, r_ok = _cycle(tmp_path, "ok")

    def boom(*a, **k):
        raise RuntimeError("record boom")
    monkeypatch.setattr(X, "record_execution", boom)
    bad, r_bad = _cycle(tmp_path, "bad")
    assert r_ok == r_bad == [True, True]
    assert _trading_view(ok) == _trading_view(bad)
    assert any(r.get("event") == "execution_log_failed" and "record boom" in r["error"]
               for r in records(bad.cfg.runtime.log_file, "event"))


def test_failure_in_compute_does_not_affect_trading(tmp_path, monkeypatch):
    ok, _ = _cycle(tmp_path, "ok")
    monkeypatch.setattr(X, "compute", lambda *a, **k: 1 / 0)
    bad, res = _cycle(tmp_path, "bad")
    assert res == [True, True] and _trading_view(ok) == _trading_view(bad)
    assert records(bad.cfg.runtime.log_file, "execution") == []
    assert any(r.get("event") == "execution_log_failed" and "ZeroDivisionError" in r["error"]
               for r in records(bad.cfg.runtime.log_file, "event"))


def test_disk_failure_does_not_affect_trading(tmp_path, monkeypatch):
    ok, _ = _cycle(tmp_path, "ok")
    blocker = tmp_path / "file_not_dir"
    blocker.write_text("x")
    monkeypatch.setattr(X, "reports_path", lambda log_file: str(blocker / "reports" / "execution.jsonl"))
    bad, res = _cycle(tmp_path, "bad")
    assert res == [True, True] and _trading_view(ok) == _trading_view(bad)
    assert len(records(bad.cfg.runtime.log_file, "execution")) == 1          # запись в лог прошла
    assert any(r.get("event") == "execution_log_failed" for r in records(bad.cfg.runtime.log_file, "event"))


def test_queue_full_is_logged_not_raised(tmp_path, monkeypatch):
    class Full:
        def put_nowait(self, job):
            raise queue.Full()
    monkeypatch.setattr(X, "_queue", Full())
    monkeypatch.setattr(X, "_ensure_worker", lambda: None)
    e = Env(tmp_path)
    e.bot.start()
    assert e.bot.run_cycle() is True and len(e.orders()) == 1 and not e.bot.kill.active
    assert any(r.get("event") == "execution_log_failed" for r in records(e.cfg.runtime.log_file, "event"))


def test_log_failure_never_raises():
    class BadLog:
        def log(self, *a, **k):
            raise OSError("disk full")
    X.log_failure(BadLog(), RuntimeError("x"))
    X.log_failure(None, RuntimeError("x"))


def test_failure_while_writing_bot_log_still_writes_report_line(tmp_path):
    calls = []

    class FlakyLog:
        path = None

        def log(self, type_, **f):
            calls.append(type_)
            if type_ == "execution":
                raise OSError("bot.jsonl locked")
    cfg = make_cfg(lambda r: r["runtime"].update(log_file=str(tmp_path / "logs" / "bot.jsonl")))
    rec = X.process(dict(_job(cfg), log=FlakyLog()))
    assert rec is not None and calls == ["execution", "event"]
    assert len(exec_lines(cfg)) == 1


# ======================================================================
# Запись по реальному циклу бота
# ======================================================================

def test_record_written_after_open(tmp_path):
    e, _ = _cycle(tmp_path, "run")
    recs = records(e.cfg.runtime.log_file, "execution")
    assert len(recs) == 1
    r = recs[0]
    assert (r["symbol"], r["direction"], r["status"], r["mode"]) == ("EURUSD", "BUY", "opened", "DEMO")
    assert r["expected_price"] == 1.0801 and r["fill_price"] == 1.0801 and r["fill_source"] == "order_send"
    assert r["slippage_points"] == 0.0 and r["sl_distance_points"] == 330.0 and r["slippage_sl_pct"] == 0.0
    assert r["spread_points"] == 10 and r["deviation_points"] == 10
    assert r["planned_risk_usd"] == 9.9 and r["actual_risk_usd"] == 9.9 and r["risk_method"] == "tick_value"
    assert r["signal_close_server"] == "2026-10-19 10:00:00"
    assert r["order_send_start_server"] and r["order_send_end_server"]
    assert r["latency_source"].startswith("order_result")
    line = exec_lines(e.cfg)
    assert len(line) == 1 and line[0]["key"] == f"EURUSD|{BAR_TIME}|B"


def test_partial_fill_actual_risk_uses_filled_volume(tmp_path):
    e = Env(tmp_path)
    e.gw.position_tweak = lambda p: replace(p, volume=0.01)
    e.bot.start()
    e.bot.run_cycle()
    X.flush()
    r = records(e.cfg.runtime.log_file, "execution")[0]
    assert r["status"] == "opened_partial" and r["filled_volume"] == 0.01 and r["planned_volume"] == 0.03
    assert r["actual_risk_usd"] == 3.3 and r["planned_risk_usd"] == 9.9


@pytest.mark.parametrize("tweak", [
    lambda g: setattr(g, "send_queue", [BrokerResult(C.TRADE_RETCODE_NO_MONEY, "No money")]),
    lambda g: setattr(g, "position_tweak", lambda p: replace(p, volume=0.05)),
    lambda g: setattr(g, "send_queue", [BrokerResult(10012, "Request timeout")]),
])
def test_no_record_when_not_opened(tmp_path, tweak):
    e = Env(tmp_path)
    tweak(e.gw)
    e.bot.start()
    e.bot.run_cycle()
    X.flush()
    assert records(e.cfg.runtime.log_file, "execution") == [] and exec_lines(e.cfg) == []


def test_record_execution_ignores_none_and_bad_objects():
    class Log:
        def __init__(self):
            self.recs = []

        def log(self, *a, **k):
            self.recs.append((a, k))
    log = Log()
    X.record_execution(log, None, None, None, None)
    X.record_execution(log, None, None, SimpleNamespace(status="opened", plan=object(), position=object(),
                                                         broker=None, attempts=1, decisions=[]), None)
    assert any(k.get("event") == "execution_log_failed" for _, k in log.recs)


# ======================================================================
# Расчёт
# ======================================================================

def _plan(direction=Signal.BUY, price=1.08010, sl=1.07680, volume=0.03, symbol="EURUSD", broker="EURUSD",
          risk=9.9, deviation=10):
    return OrderPlan(symbol, broker, direction, volume, price, sl, 1.0966, deviation, 20261019,
                     f"{symbol}|{BAR_TIME}|{direction.value[0]}", C.ORDER_FILLING_IOC, risk)


def _job(cfg, plan=None, pos=None, broker=None, spread=10, offset=180, sp=None, bar_time=BAR_TIME, status="opened"):
    plan = plan or _plan()
    pos = pos or position(plan.broker_symbol, direction=plan.direction, volume=plan.volume,
                          price_open=plan.price, sl=plan.sl, tp=plan.tp, comment=plan.key)
    dec = SimpleNamespace(checks=(CheckResult("spread", True, values={"spread_points": spread}),)
                          if spread is not None else ())
    return {"log": None, "cfg": cfg, "plan": plan, "position": pos, "broker": broker, "status": status,
            "attempts": 1, "decision": dec, "bar_time": bar_time,
            "spec": sp or spec(plan.symbol, plan.broker_symbol), "offset_min": offset, "recorded_utc": UTC_NOW}


def test_slippage_buy_worse_is_positive_and_broker_price_preferred():
    cfg = make_cfg()
    br = BrokerResult(C.TRADE_RETCODE_DONE, "ok", price=1.08013)
    r = X.compute(_job(cfg, broker=br, pos=position("EURUSD", price_open=1.08012, sl=1.0768, volume=0.03)))
    assert r["fill_price"] == 1.08013 and r["fill_source"] == "order_send"
    assert r["slippage_points"] == 3.0 and r["slippage_sl_pct"] == pytest.approx(0.91)


def test_slippage_sell_worse_is_positive_better_negative():
    cfg = make_cfg()
    p = _plan(Signal.SELL, price=1.08000, sl=1.08100)
    worse = X.compute(_job(cfg, plan=p, broker=BrokerResult(10009, "", price=1.07996)))
    better = X.compute(_job(cfg, plan=p, broker=BrokerResult(10009, "", price=1.08002)))
    assert worse["slippage_points"] == 4.0 and better["slippage_points"] == -2.0
    assert worse["sl_distance_points"] == 100.0 and worse["slippage_sl_pct"] == 4.0


def test_actual_risk_by_actual_entry_tick_value():
    cfg = make_cfg()
    r = X.compute(_job(cfg, broker=BrokerResult(10009, "", price=1.08020)))
    assert r["actual_risk_usd"] == pytest.approx(10.2)                 # 340 п. × 1 $ × 0.03
    assert r["planned_risk_usd"] == 9.9


def test_actual_risk_not_computed_without_terminal_call():
    cfg = make_cfg()
    p = _plan(price=150.010, sl=149.810, symbol="USDJPY", broker="USDJPY", volume=0.07)
    r = X.compute(_job(cfg, plan=p))
    assert r["actual_risk_usd"] is None and r["risk_method"] == "order_calc_profit"
    assert any("order_calc_profit" in m for m in r["missing"])


def test_latency_from_log_times_and_fallback_to_position_time():
    cfg = make_cfg()
    close_utc_ms = (BAR_TIME + 3600 - 180 * 60) * 1000
    r = X.compute(_job(cfg), (close_utc_ms + 400, close_utc_ms + 650))
    assert r["latency_ms"] == 650 and r["latency_source"].startswith("order_result")
    assert r["order_send_start_server"] == "2026-10-19 10:00:00.400"
    assert r["order_send_end_server"] == "2026-10-19 10:00:00.650"
    pos = position("EURUSD", price_open=1.0801, sl=1.0768, volume=0.03)
    pos = replace(pos, time=SERVER_NOW + 2)
    r2 = X.compute(_job(cfg, pos=pos))
    assert r2["latency_ms"] == 2000 and "точность 1 с" in r2["latency_source"]
    assert any("order_send" in m for m in r2["missing"])


def test_missing_offset_spread_and_point():
    cfg = make_cfg()
    r = X.compute(_job(cfg, offset=None, spread=None, sp=spec("EURUSD", "EURUSD", point=0.0),
                       pos=replace(position("EURUSD"), time=0)), (1, 2))
    assert r["slippage_points"] is None and r["spread_points"] is None and r["latency_ms"] is None
    joined = " | ".join(r["missing"])
    assert "смещение" in joined and "спред" in joined and "point" in joined and "задержка" in joined


def test_missing_fill_price():
    cfg = make_cfg()
    r = X.compute(_job(cfg, pos=position("EURUSD", price_open=0.0)))
    assert r["fill_price"] is None and "фактическая цена исполнения" in r["missing"]


def test_send_times_from_existing_log_records(tmp_path):
    p = tmp_path / "bot.jsonl"
    key = f"EURUSD|{BAR_TIME}|B"
    lines = [
        {"ts": "2026-10-19T07:00:00.100+00:00", "type": "order", "event": "order_send", "attempt": 1,
         "symbol": "EURUSD", "request": {"comment": key}},
        {"ts": "2026-10-19T07:00:00.300+00:00", "type": "order", "event": "order_result", "attempt": 1,
         "symbol": "EURUSD"},
        {"ts": "2026-10-19T07:00:01.000+00:00", "type": "order", "event": "order_send", "attempt": 2,
         "symbol": "EURUSD", "request": {"comment": key}},
        {"ts": "2026-10-19T07:00:01.250+00:00", "type": "order", "event": "order_result", "attempt": 2,
         "symbol": "EURUSD"},
    ]
    p.write_text("\n".join(json.dumps(l) for l in lines) + "\nnot json\n", encoding="utf-8")
    job = dict(_job(make_cfg()), attempts=2)
    start, end = X._send_times(str(p), job)
    assert end - start == 250
    assert X._send_times(None, job) == (None, None)
    assert X._send_times(str(tmp_path / "nope"), job) == (None, None)


def test_send_times_reads_only_tail_of_big_log(tmp_path, monkeypatch):
    p = tmp_path / "bot.jsonl"
    key = f"EURUSD|{BAR_TIME}|B"
    tail = [json.dumps({"ts": "2026-10-19T07:00:00.000+00:00", "type": "order", "event": "order_send",
                        "attempt": 1, "symbol": "EURUSD", "request": {"comment": key}}),
            json.dumps({"ts": "2026-10-19T07:00:00.120+00:00", "type": "order", "event": "order_result",
                        "attempt": 1, "symbol": "EURUSD"})]
    p.write_text("x" * 5000 + "\n" + "\n".join(tail) + "\n", encoding="utf-8")
    monkeypatch.setattr(X, "LOG_TAIL_BYTES", 1000)
    s, e = X._send_times(str(p), _job(make_cfg()))
    assert e - s == 120


def test_reports_path_next_to_logs():
    assert X.reports_path(os.path.join("a", "logs", "bot.jsonl")).endswith(os.path.join("a", "reports", "execution.jsonl"))


def test_flush_returns_true_when_idle():
    assert X.flush(0.5) is True


# ======================================================================
# report
# ======================================================================

def _report_env(tmp_path, recs, opened=None, mode_cfg=None):
    log = tmp_path / "logs" / "bot.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    cfg = make_cfg(lambda r: r["runtime"].update(log_file=str(log)) or (mode_cfg and mode_cfg(r)))
    ev = [{"ts": "2026-10-28T10:00:00.000+00:00", "type": "event", "event": "execution", "symbol": s,
           "status": "opened"} for s in (opened or [])]
    ev.append({"ts": "2026-10-28T10:00:00.000+00:00", "type": "event", "event": "execution",
               "symbol": "EURUSD", "status": "broker_error"})
    log.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in ev) + "\n", encoding="utf-8")
    rp = X.reports_path(str(log))
    os.makedirs(os.path.dirname(rp), exist_ok=True)
    with open(rp, "w", encoding="utf-8") as f:
        for r in recs:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
        f.write("garbage\n")
    return cfg


def _rec(symbol="EURUSD", slip=1.0, dev=10, spread=10, lat=500, act=10.0, plan=9.9, mode="DEMO",
         recorded="2026-10-28T10:00:00.500+00:00"):
    return {"version": 1, "recorded_utc": recorded, "mode": mode, "symbol": symbol, "slippage_points": slip,
            "deviation_points": dev, "spread_points": spread, "latency_ms": lat, "actual_risk_usd": act,
            "planned_risk_usd": plan, "missing": []}


NOW = lambda: 1793181600.0          # 2026-10-28 12:00 UTC


def _table_rows(text):
    rows = {}
    for l in text.split("--- Исполнение")[1].splitlines():
        cells = [c.strip() for c in l.split("|")[1:-1]]
        if len(cells) == 11 and cells[0] != "Символ":
            rows[cells[0]] = cells
    return rows


def test_report_execution_table_stats(tmp_path):
    recs = [_rec(slip=-1.0, lat=300, act=9.8), _rec(slip=2.0, lat=500, act=10.1), _rec(slip=15.0, lat=1300, act=11.0),
            _rec("GBPUSD", slip=None, spread=None, lat=None, act=None, plan=9.0)]
    recs[3]["missing"] = ["задержка"]
    cfg = _report_env(tmp_path, recs, opened=["EURUSD"] * 4 + ["GBPUSD"])
    out = []
    run_report(cfg, 7, out.append, now=NOW)
    text = "\n".join(out)
    assert "--- Исполнение (режим DEMO;" in text
    rows = _table_rows(text)
    e = rows["EURUSD"]
    assert e[1:3] == ["4", "3"]
    assert e[3] == "5.3 / 2.0 / 15.0" and e[4] == "67%" and e[5] == "33%"
    assert e[6] == "10.0" and e[7] == "700 / 1300" and e[8] == "10.30 / 11.00" and e[9] == "9.90 / 9.90"
    g = rows["GBPUSD"]
    assert g[3] == "нет данных" and g[7] == "нет данных" and g[8] == "нет данных" and g[9] == "9.00 / 9.00"
    assert rows["ИТОГО"][1:3] == ["5", "4"] and rows["ИТОГО"][10] == "DEMO"
    assert "Сделок без данных исполнения: 1" in text
    assert "Чего не хватило" in text and "задержка: 1" in text


def test_report_existing_output_unchanged_char_for_char(tmp_path, monkeypatch):
    cfg = _report_env(tmp_path, [_rec()], opened=["EURUSD"])
    with_table = []
    run_report(cfg, 7, with_table.append, now=NOW)
    monkeypatch.setattr(X, "print_report", lambda *a, **k: None)
    without = []
    run_report(cfg, 7, without.append, now=NOW)
    assert with_table[:len(without)] == without
    assert with_table[len(without)].startswith("\n--- Исполнение")


def test_report_execution_no_data(tmp_path):
    cfg = _report_env(tmp_path, [], opened=[])
    out = []
    run_report(cfg, 7, out.append, now=NOW)
    assert "нет данных: за период нет открытых ботом сделок с записью исполнения" in "\n".join(out)


def test_report_old_trades_without_data(tmp_path):
    cfg = _report_env(tmp_path, [], opened=["EURUSD", "EURUSD"])
    out = []
    run_report(cfg, 7, out.append, now=NOW)
    text = "\n".join(out)
    assert _table_rows(text)["EURUSD"][1:4] == ["2", "0", "нет данных"]
    assert "Сделок без данных исполнения: 2" in text


def test_report_period_filter_and_live_mode_header(tmp_path):
    recs = [_rec(mode="LIVE"), _rec(recorded="2026-10-01T10:00:00+00:00")]
    cfg = _report_env(tmp_path, recs, opened=["EURUSD"])
    out = []
    run_report(cfg, 7, out.append, now=NOW)
    text = "\n".join(out)
    assert "режим LIVE" in text and _table_rows(text)["EURUSD"][2] == "1"


def test_report_table_failure_does_not_break_report(tmp_path, monkeypatch):
    cfg = _report_env(tmp_path, [_rec()], opened=["EURUSD"])

    def boom(*a, **k):
        raise ValueError("bad file")
    monkeypatch.setattr(X, "print_report", boom)
    out = []
    assert run_report(cfg, 7, out.append, now=NOW) == 0
    assert "ошибка построения таблицы (ValueError: bad file)" in out[-1]
    assert any("Результат прошлых периодов" in l for l in out)
