"""report --days N: свечи, сигналы, отказы по причинам, сделки, min_lot_risk и блокировки по спреду."""
import json
import time
from datetime import datetime, timedelta, timezone

from fakes import make_cfg
from bot.cli import log_files, read_records, run_report


def rec(ts, type_, **kw):
    r = {"ts": ts.isoformat(timespec="milliseconds"), "server_time": "2026-10-27 10:00:00",
         "pc_time": "2026-10-27 11:00:00", "pc_label": "Баку", "type": type_}
    r.update(kw)
    return r


def write(path, recs):
    with open(path, "w", encoding="utf-8") as f:
        for r in recs:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
        f.write("not json\n")


def setup(tmp_path):
    log = tmp_path / "bot.jsonl"
    cfg = make_cfg(lambda raw: raw["runtime"].update(log_file=str(log)))
    now = datetime(2026, 10, 28, 12, tzinfo=timezone.utc)
    old = now - timedelta(days=10)
    recent = now - timedelta(days=1)
    write(str(log) + ".1", [
        rec(old, "signal", symbol="EURUSD", signal="BUY"),                     # вне окна отчёта
        rec(recent, "signal", symbol="EURUSD", signal="NONE"),
        rec(recent, "signal", symbol="EURUSD", signal="BUY"),
        rec(recent, "risk_decision", symbol="EURUSD", approved=True, reason_code=""),
        rec(recent, "event", event="execution", symbol="EURUSD", status="opened"),
    ])
    write(str(log), [
        rec(recent, "signal", symbol="GBPUSD", skipped=True),
        rec(recent, "signal", symbol="GBPUSD", signal="SELL"),
        rec(recent, "risk_decision", symbol="GBPUSD", approved=False, reason_code="market_closed"),
        rec(recent, "signal", symbol="USDJPY", signal="BUY"),
        rec(recent, "risk_decision", symbol="USDJPY", approved=False, reason_code="min_lot_risk"),
        rec(recent, "risk_decision", symbol="USDJPY", approved=False, failed_check="spread"),   # старый формат
        rec(recent, "risk_decision", symbol="USDJPY", approved=False, reason_code="x", retry=True),
        rec(recent, "event", event="trade_closed", symbol="EURUSD", profit=49.5),
        rec(recent, "event", event="spread_block", symbol="USDJPY", spread_points=90, limit=20),
        rec(recent, "event", event="execution", symbol="GBPUSD", status="broker_error"),
    ])
    return cfg, now.timestamp()


def test_report_counts_and_lines(tmp_path):
    cfg, now = setup(tmp_path)
    lines = []
    assert run_report(cfg, 7, lines.append, now=lambda: now) == 0
    text = "\n".join(lines)
    rows = {}
    for l in text.splitlines():
        cells = [c.strip() for c in l.split("|")[1:-1]]
        if l.startswith("| ") and len(cells) == 10 and cells[0] != "Символ":
            rows[cells[0]] = cells
    assert rows["EURUSD"][2:10] == ["2", "0", "1", "0", "1", "1", "1/0", "49.50"]
    assert rows["GBPUSD"][2:6] == ["1", "1", "1", "1"]
    assert rows["ИТОГО"][4] == "3"
    assert "рынок закрыт" in text and "market_closed" in text and "исполнение: broker_error" in text
    assert "спред выше лимита" in text                                         # из failed_check
    assert "Отказы min_lot_risk: USDJPY 1 (всего 1)" in text
    assert "Блокировки по спреду: 1 — USDJPY 1" in text and "90 п. при лимите 20 п." in text
    assert "сервер (Баку 11:00)" in text
    assert "не означает" in text                                               # без обещаний доходности


def test_report_empty(tmp_path):
    cfg = make_cfg(lambda raw: raw["runtime"].update(log_file=str(tmp_path / "none.jsonl")))
    lines = []
    run_report(cfg, 7, lines.append)
    text = "\n".join(lines)
    assert "отклонений нет" in text and "Блокировки по спреду: нет" in text and "min_lot_risk: нет" in text


def test_log_files_order(tmp_path):
    p = tmp_path / "bot.jsonl"
    for name in ("bot.jsonl", "bot.jsonl.1", "bot.jsonl.2"):
        (tmp_path / name).write_text("")
    assert [f[-7:] for f in log_files(str(p))] == ["jsonl.2", "jsonl.1", "t.jsonl"]
    assert read_records(str(p), 0) == []
