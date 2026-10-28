"""Telegram: формат, асинхронность, таймаут, ограниченные повторы, секреты, троттлинг."""
import json
import threading
import time

import pytest

from bot.logger import JsonLogger
from bot.notifier import EVENTS, TelegramNotifier, format_message, requests_transport


def read(path):
    try:
        return [json.loads(l) for l in open(path, encoding="utf-8")]
    except FileNotFoundError:
        return []


class Transport:
    def __init__(self, responses=None, delay=0.0):
        self.responses = list(responses or [])
        self.calls = []
        self.delay = delay

    def __call__(self, url, data, timeout):
        self.calls.append((url, data, timeout))
        if self.delay:
            time.sleep(self.delay)
        r = self.responses.pop(0) if self.responses else (200, {"ok": True})
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture
def log(tmp_path):
    return JsonLogger(str(tmp_path / "bot.jsonl"))


def make(log, transport, **kw):
    n = TelegramNotifier(log, "DEMO", token="123:SECRETTOKEN", chat_id="777", transport=transport,
                         sleep=lambda s: None, **kw)
    n.start()
    return n


def test_format_single_header_and_fields():
    text = format_message("position_opened", {"symbol": "EURUSD", "direction": "BUY", "volume": 0.07,
                                              "price": 1.0801, "sl": 1.0788, "tp": 1.0866, "rsi": 23.64,
                                              "zzz": [1, 2], "d": {"a": 1}, "big": 6000.123}, "DEMO")
    lines = text.split("\n")
    assert lines[0] == "[DEMO] ПОЗИЦИЯ ОТКРЫТА · EURUSD BUY"
    assert lines[1].startswith("время: ") and " сервер" in lines[1]
    assert lines[2] == "volume: 0.07" and "sl: 1.0788" in lines and "rsi: 23.64" in lines
    assert "zzz: 1, 2" in lines and "d: a=1" in lines and "big: 6000.12" in lines
    assert format_message("kill_switch", {"reason": "x"}, "LIVE").startswith("[LIVE] KILL-SWITCH\nвремя: ") and "\nreason: x" in format_message("kill_switch", {"reason": "x"}, "LIVE")
    assert format_message("unknown_evt", {"symbol": "SP500", "e": []}, "DEMO") .endswith("\ne: —")


def test_all_spec_events_have_titles():
    for e in ("signal_found", "position_opened", "order_rejected", "trade_closed", "kill_switch", "error",
              "daily_summary"):
        assert e in EVENTS


def test_notify_is_async_and_sends(log):
    t = Transport(delay=0.3)
    n = make(log, t)
    start = time.monotonic()
    n.notify("signal_found", {"symbol": "EURUSD", "direction": "BUY"})
    assert time.monotonic() - start < 0.1          # не ждёт сети
    assert n.flush(3)
    url, data, timeout = t.calls[0]
    assert timeout == 3.0 and data["chat_id"] == "777" and "СИГНАЛ" in data["text"]
    assert n.sent == 1
    n.stop()


def test_retries_then_success(log):
    t = Transport([ConnectionError("x"), (502, {}), (200, {})])
    n = make(log, t)
    n.notify("error", {"reason": "r"})
    n.flush(3)
    assert len(t.calls) == 3 and n.sent == 1 and n.failed == 0
    n.stop()


def test_retries_limited(log):
    t = Transport([(500, {})] * 10)
    n = make(log, t, max_attempts=3)
    n.notify("error", {"reason": "r"})
    n.flush(3)
    assert len(t.calls) == 3 and n.failed == 1
    assert any(r.get("event") == "telegram_send_failed" for r in read(log.path))
    n.stop()


def test_client_error_not_retried(log):
    t = Transport([(401, {"ok": False})])
    n = make(log, t)
    n.notify("error", {"reason": "r"})
    n.flush(3)
    assert len(t.calls) == 1 and n.failed == 1
    n.stop()


def test_429_respects_retry_after_capped(log):
    slept = []
    t = Transport([(429, {"parameters": {"retry_after": 60}}), (200, {})])
    n = TelegramNotifier(log, "DEMO", token="1:S", chat_id="2", transport=t, sleep=slept.append)
    n.start()
    n.notify("error", {"reason": "r"})
    n.flush(3)
    assert slept == [10.0] and n.sent == 1
    n.stop()


def test_token_never_in_logs(log, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:SECRETTOKEN")
    t = Transport([Exception("https://api.telegram.org/bot123:SECRETTOKEN/sendMessage failed")] * 3)
    n = make(log, t)
    n.notify("error", {"reason": "boom"})
    n.flush(3)
    n.stop()
    raw = open(log.path, encoding="utf-8").read()
    assert "SECRETTOKEN" not in raw and "777" not in raw


def test_disabled_without_env_logs_only(log, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    t = Transport()
    n = TelegramNotifier(log, "DEMO", transport=t)
    n.start()
    assert not n.enabled
    n.notify("signal_found", {"symbol": "EURUSD"})
    n.stop()
    recs = read(log.path)
    assert any(r.get("event") == "telegram_disabled" for r in recs)
    assert any(r["type"] == "alert" and r["event"] == "signal_found" for r in recs)
    assert t.calls == []


def test_reads_token_from_env(log, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "9:ENV")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "55")
    t = Transport()
    n = TelegramNotifier(log, "DEMO", transport=t)
    n.start()
    n.notify("error", {"reason": "x"})
    n.flush(3)
    n.stop()
    assert "bot9:ENV" in t.calls[0][0] and t.calls[0][1]["chat_id"] == "55"


def test_throttle(log):
    now = [0.0]
    t = Transport()
    n = TelegramNotifier(log, "DEMO", token="1:S", chat_id="2", transport=t, repeat_min=15,
                         clock=lambda: now[0], sleep=lambda s: None)
    n.start()
    n.notify("symbol_issue", {"symbol": "GBPUSD"}, throttle_key="GBPUSD:x")
    n.notify("symbol_issue", {"symbol": "GBPUSD"}, throttle_key="GBPUSD:x")
    now[0] = 15 * 60 + 1
    n.notify("symbol_issue", {"symbol": "GBPUSD"}, throttle_key="GBPUSD:x")
    n.flush(3)
    n.stop()
    assert len(t.calls) == 2 and n.suppressed == 1


def test_queue_full_drops_without_blocking(log):
    gate = threading.Event()

    def slow(url, data, timeout):
        gate.wait(2)
        return 200, {}

    n = TelegramNotifier(log, "DEMO", token="1:S", chat_id="2", transport=slow, queue_size=1)
    n.start()
    for _ in range(5):
        n.notify("error", {"reason": "x"})
    assert n.dropped >= 3
    gate.set()
    n.flush(3)
    n.stop()


def test_notify_never_raises(log):
    class BadLog:
        def log(self, *a, **k):
            raise RuntimeError("disk full")

    n = TelegramNotifier(BadLog(), "DEMO", token="1:S", chat_id="2", transport=Transport())
    n.notify("error", {"reason": "x"})   # не бросает


def test_stop_without_start_and_flush_empty(log):
    n = TelegramNotifier(log, "DEMO", token="1:S", chat_id="2", transport=Transport())
    n.stop()
    assert n.flush(0.1)


def test_requests_transport(monkeypatch):
    import requests

    class Resp:
        status_code = 200

        def json(self):
            return {"ok": True}

    class BadResp(Resp):
        def json(self):
            raise ValueError

    seen = {}

    def post(url, json=None, timeout=None):
        seen.update(url=url, timeout=timeout)
        return Resp()

    monkeypatch.setattr(requests, "post", post)
    assert requests_transport("u", {"a": 1}, 3.0) == (200, {"ok": True}) and seen["timeout"] == 3.0
    monkeypatch.setattr(requests, "post", lambda *a, **k: BadResp())
    assert requests_transport("u", {}, 3.0) == (200, {})


# ---------------------------------------------------------------- telegram-test

from bot.cli import run_telegram_test


def _tg(log, transport, token="123:SECRETTOKEN", chat="777"):
    return TelegramNotifier(log, "DEMO", token=token, chat_id=chat, transport=transport, sleep=lambda s: None)


def test_telegram_test_delivered(log):
    t = Transport([(200, {"ok": True})])
    out = []
    assert run_telegram_test(_tg(log, t), "DEMO", out.append) == 0
    assert out == ["Telegram: доставлено."]
    assert t.calls[0][1]["text"].startswith("[DEMO] ТЕСТОВОЕ СООБЩЕНИЕ")
    assert t.calls[0][2] == 3.0


def test_telegram_test_not_configured(log):
    out = []
    n = TelegramNotifier(log, "DEMO", token="", chat_id="", transport=Transport())
    assert run_telegram_test(n, "DEMO", out.append) == 1
    assert "не заданы" in out[0]


def test_telegram_test_bad_token_reason_without_secret(log):
    t = Transport([(401, {"ok": False, "description": "Unauthorized"})])
    out = []
    assert run_telegram_test(_tg(log, t), "DEMO", out.append) == 1
    assert "HTTP 401 (Unauthorized)" in out[0] and "неверный TELEGRAM_BOT_TOKEN" in out[0]
    assert "SECRETTOKEN" not in out[0] and "api.telegram.org" not in out[0]
    assert len(t.calls) == 1


def test_telegram_test_chat_not_found(log):
    t = Transport([(400, {"ok": False, "description": "Bad Request: chat not found"})])
    out = []
    run_telegram_test(_tg(log, t), "DEMO", out.append)
    assert "chat not found" in out[0] and "TELEGRAM_CHAT_ID" in out[0]


def test_telegram_test_network_error_hides_url(log, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:SECRETTOKEN")
    t = Transport([ConnectionError("https://api.telegram.org/bot123:SECRETTOKEN/sendMessage")] * 3)
    out = []
    assert run_telegram_test(_tg(log, t), "DEMO", out.append) == 1
    assert "ConnectionError" in out[0] and "попыток: 3" in out[0]
    assert "SECRETTOKEN" not in out[0] and "api.telegram.org" not in out[0]



def test_journal_only_event_not_sent_to_telegram(log):
    t = Transport()
    n = make(log, t)
    n.notify("bar_check", {"symbol": "EURUSD", "результат": "сигнала нет", "RSI(14)": "56.36"}, telegram=False)
    n.notify("error", {"reason": "x"})
    n.flush(3)
    n.stop()
    assert len(t.calls) == 1 and "ОШИБКА" in t.calls[0][1]["text"]
    rec = [r for r in read(log.path) if r.get("event") == "bar_check"][0]
    assert rec["telegram"] is False
    lines = rec["text"].split("\n")
    assert lines[0] == "[DEMO] ПРОВЕРКА СВЕЧИ · EURUSD" and lines[1].startswith("время: ")
    assert lines[2:4] == ["результат: сигнала нет", "RSI(14): 56.36"]
