"""Картинка-график в Telegram (bot/chart_image.py): рисование, подписи, очередь, сбои, флаг.

Без сети и без настоящего Telegram: отправка подменяется функцией-заглушкой.
"""
import json
import os
import threading
import time

import pytest

from builders import eurusd_buy_series
from fakes import BAR_TIME, SERVER_NOW, UTC_NOW, FakeGateway, deal, make_cfg
from bot import chart_image as ci
from bot import mt5const as C
from bot.config import ConfigError
from bot.logger import JsonLogger
from bot.main import Bot
from bot.state import StateStore
from test_main import RecNotifier

TOKEN = "123456:SECRET-TOKEN-xyz"
CHAT = "-100777"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read_log(path):
    try:
        return [json.loads(l) for l in open(path, encoding="utf-8")]
    except FileNotFoundError:
        return []


def chart_events(path):
    return [r for r in read_log(path) if str(r.get("event", "")).startswith("chart_image")]


def candles(n=80):
    return eurusd_buy_series(BAR_TIME)[-n:]


def signal_job(**kw):
    cs = candles()
    job = dict(kind="signal", symbol="EURUSD", mode="DEMO", direction="BUY", bar_time=cs[-1].time, rsi=24.5,
               candles=cs, digits=5, timeframe="H1", rsi_period=14, bar_str="2026-10-19 09:00 сервер (Баку 10:00)",
               opened=True, status="opened", entry=1.08010, sl=1.07880, tp=1.08660, volume=0.1, risk_usd=9.7,
               ticket=1000)
    job.update(kw)
    return job


# ---------------------------------------------------------------- конфиг-флаг

def test_flag_absent_means_disabled():
    assert make_cfg().telegram_charts_enabled is False


@pytest.mark.parametrize("value", [True, False])
def test_flag_parsed(value):
    assert make_cfg(lambda r: r.__setitem__("telegram_charts_enabled", value)).telegram_charts_enabled is value


def test_flag_must_be_bool():
    with pytest.raises(ConfigError, match="telegram_charts_enabled"):
        make_cfg(lambda r: r.__setitem__("telegram_charts_enabled", "yes"))


def test_example_config_enables_flag():
    assert make_cfg(exness=True).telegram_charts_enabled is True       # config/config.example.yaml


# ---------------------------------------------------------------- подписи

def test_caption_opened_has_all_fields():
    text = ci.caption(signal_job())
    assert text.splitlines()[0] == "[DEMO] EURUSD BUY · СИГНАЛ · ПОЗИЦИЯ ОТКРЫТА"
    for part in ("свеча: 2026-10-19 09:00 сервер (Баку 10:00)", "RSI(14): 24.50", "лот 0.1", "риск 9.70 $",
                 "вход 1.08010", "SL 1.07880", "TP 1.08660", "ticket: 1000"):
        assert part in text


def test_caption_rejected_has_reason():
    text = ci.caption(signal_job(opened=False, status="rejected_by_risk", check="sizing",
                                 reason="min_lot_risk: min лот 0.01 даёт риск 22.75 > 20.00",
                                 volume=0.01, risk_usd=22.75, entry=None, sl=None, tp=None, ticket=None))
    assert "ОРДЕР ОТКЛОНЁН RISK ENGINE" in text.splitlines()[0]
    assert "причина: sizing: min_lot_risk: min лот 0.01 даёт риск 22.75 > 20.00" in text
    assert "лот 0.01 · риск 22.75 $" in text and "вход" not in text


def test_caption_close_has_result():
    job = dict(kind="close", symbol="XAUUSD", mode="DEMO", direction="BUY", result="SL", profit=-9.6,
               exit=3764.028, entry=3772.748, volume=0.01, risk_usd=9.9, rsi=22.33, ticket=55, digits=3,
               close_str="2026-11-18 08:13 сервер (Баку 12:13)")
    text = ci.caption(job)
    assert text.splitlines()[0] == "[DEMO] XAUUSD BUY · СДЕЛКА ЗАКРЫТА · SL"
    for part in ("закрыта: 2026-11-18 08:13 сервер (Баку 12:13)", "результат: -9.60 $", "лот 0.01",
                 "риск 9.90 $", "вход 3772.748", "выход 3764.028", "RSI(14) на входе: 22.33", "ticket: 55"):
        assert part in text


def test_caption_is_limited_for_telegram():
    assert len(ci.caption(signal_job(opened=False, status="rejected_by_risk", reason="x" * 3000))) <= ci.CAPTION_MAX


# ---------------------------------------------------------------- рисование

def _png_size(path):
    with open(path, "rb") as f:
        head = f.read(24)
    assert head[:8] == b"\x89PNG\r\n\x1a\n"
    return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")


@pytest.mark.parametrize("job", [
    signal_job(),
    signal_job(opened=False, status="rejected_by_risk", check="limits", reason="по символу открыто 1 >= 1",
               entry=None, sl=None, tp=None, ticket=None),
    dict(signal_job(), kind="close", result="TP", profit=48.32, exit=1.0866, close_str="—"),
    dict(signal_job(), kind="close", result="SL", profit=-9.7, exit=1.0788, entry=None, sl=None, tp=None,
         bar_time=None, close_str="—"),              # после перезапуска: уровней входа нет
], ids=["opened", "rejected", "close_tp", "close_no_entry"])
def test_render_png(tmp_path, job):
    path = str(tmp_path / "x.png")
    assert ci.render_png(job, path) == path
    w, h = _png_size(path)
    assert w > 800 and h > 600 and os.path.getsize(path) > 10_000
    assert not os.path.exists(path + ".tmp")


def test_only_last_60_closed_candles_drawn():
    cs = candles(80)
    shown = ci.visible(cs)
    assert len(shown) == ci.CANDLES_ON_CHART == 60 and shown[-1] is cs[-1] and shown[0] is cs[20]


def test_render_without_candles_fails_cleanly(tmp_path):
    with pytest.raises(ValueError):
        ci.render_png(signal_job(candles=[]), str(tmp_path / "x.png"))


def test_prune_keeps_last_n(tmp_path):
    for i in range(12):
        (tmp_path / f"2026{i:04d}_X_signal.png").write_bytes(b"x")
    (tmp_path / "keep.txt").write_text("x")
    assert ci.prune(str(tmp_path), keep=5) == 7
    left = sorted(p.name for p in tmp_path.iterdir())
    assert left == [f"2026{i:04d}_X_signal.png" for i in range(7, 12)] + ["keep.txt"]


# ---------------------------------------------------------------- отправка и сбои

class Transport:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, url, data, files, timeout):
        self.calls.append((url, data, files))
        a = self.answers.pop(0) if self.answers else (200, {"ok": True})
        if isinstance(a, Exception):
            raise a
        return a


def notifier(tmp_path, transport=None, **kw):
    log = JsonLogger(str(tmp_path / "logs" / "bot.jsonl"))
    base = dict(enabled=True, mode="DEMO", log_file=log.path, token=TOKEN, chat_id=CHAT,
                transport=transport or Transport(), sleep=lambda s: None)
    base.update(kw)
    return ci.ChartNotifier(log, **base), log


def test_process_saves_and_sends_photo(tmp_path):
    tr = Transport()
    n, log = notifier(tmp_path, tr)
    path = n.process(dict(signal_job(), queued_utc=UTC_NOW))
    assert os.path.dirname(path) == str(tmp_path / "reports" / "charts") and os.path.exists(path)
    url, data, files = tr.calls[0]
    assert url.endswith("/sendPhoto") and data["chat_id"] == CHAT
    assert data["caption"] == ci.caption(signal_job())
    assert files["photo"][2] == "image/png" and files["photo"][1][:4] == b"\x89PNG"
    ev = chart_events(log.path)
    assert ev[-1]["event"] == "chart_image" and ev[-1]["telegram"] is True
    assert TOKEN not in open(log.path, encoding="utf-8").read()


def test_network_error_only_logged_token_hidden(tmp_path):
    tr = Transport(ConnectionError(f"https://api.telegram.org/bot{TOKEN}/sendPhoto failed"),
                   ConnectionError(f"bot{TOKEN}"))
    n, log = notifier(tmp_path, tr)
    path = n.process(dict(signal_job(), queued_utc=UTC_NOW))
    assert os.path.exists(path)                        # картинка сохранена, хоть и не отправлена
    assert n.failed == 1 and len(tr.calls) == 2
    fails = [e for e in chart_events(log.path) if e["event"] == "chart_image_failed"]
    assert fails and fails[0]["stage"] == "telegram" and "ConnectionError" in fails[0]["error"]
    assert TOKEN not in open(log.path, encoding="utf-8").read()


def test_http_400_not_retried_429_retried(tmp_path):
    tr = Transport((400, {"description": "chat not found"}))
    n, log = notifier(tmp_path, tr)
    n.process(dict(signal_job(), queued_utc=UTC_NOW))
    assert len(tr.calls) == 1 and "HTTP 400 (chat not found)" in chart_events(log.path)[0]["error"]
    tr2 = Transport((429, {"parameters": {"retry_after": 1}}), (200, {}))
    n2, _ = notifier(tmp_path / "b", tr2)
    n2.process(dict(signal_job(), queued_utc=UTC_NOW))
    assert len(tr2.calls) == 2 and n2.sent == 1


def test_render_error_only_logged(tmp_path):
    def boom(job, path):
        raise RuntimeError("matplotlib сломался")
    n, log = notifier(tmp_path, render=boom)
    assert n.process(dict(signal_job(), queued_utc=UTC_NOW)) is None
    ev = chart_events(log.path)
    assert ev[-1]["event"] == "chart_image_failed" and ev[-1]["stage"] == "render"


def test_without_telegram_env_only_saves(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    tr = Transport()
    log = JsonLogger(str(tmp_path / "logs" / "bot.jsonl"))
    n = ci.ChartNotifier(log, enabled=True, log_file=log.path, transport=tr)
    path = n.process(dict(signal_job(), queued_utc=UTC_NOW))
    assert os.path.exists(path) and tr.calls == []
    assert [e["event"] for e in chart_events(log.path)] == ["chart_image_no_telegram", "chart_image"]


def test_token_and_chat_id_come_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", CHAT)
    tr = Transport()
    log = JsonLogger(str(tmp_path / "logs" / "bot.jsonl"))
    n = ci.ChartNotifier(log, enabled=True, log_file=log.path, transport=tr)
    n.process(dict(signal_job(), queued_utc=UTC_NOW))
    assert TOKEN in tr.calls[0][0] and tr.calls[0][1]["chat_id"] == CHAT
    assert TOKEN not in open(log.path, encoding="utf-8").read()


# ---------------------------------------------------------------- очередь

def test_bounded_queue_never_blocks_trading(tmp_path):
    gate = threading.Event()
    started = threading.Event()

    def slow_render(job, path):
        started.set()
        gate.wait(5)
        return path
    n, log = notifier(tmp_path, render=slow_render, queue_size=2)
    t0 = time.monotonic()
    for _ in range(6):
        n._enqueue(signal_job())
        started.wait(1)
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0                               # вызовы из цикла не ждут рисования
    assert n.dropped == 3                              # 1 в работе + 2 в очереди, остальные отброшены
    assert [e["event"] for e in chart_events(log.path)].count("chart_image_dropped") == 3
    gate.set()
    assert n.flush(5)
    assert n.saved == 3


def test_worker_survives_errors_and_keeps_going(tmp_path):
    calls = []

    def flaky(job, path):
        calls.append(job["symbol"])
        if job["symbol"] == "BAD":
            raise OSError("диск")
        return path
    n, log = notifier(tmp_path, render=flaky)
    n._enqueue(signal_job(symbol="BAD"))
    n._enqueue(signal_job(symbol="GOOD"))
    assert n.flush(5)
    assert calls == ["BAD", "GOOD"] and n.saved == 1


# ---------------------------------------------------------------- выключено

def test_disabled_does_nothing(tmp_path):
    log = JsonLogger(str(tmp_path / "logs" / "bot.jsonl"))
    n = ci.ChartNotifier(log, enabled=False, log_file=log.path, token=TOKEN, chat_id=CHAT)
    n.remember("EURUSD", candles(), 5)
    n.signal("EURUSD", object(), object(), None)        # даже мусор не ломает и не пишет
    n.closed("EURUSD", object(), "SL")
    assert n._thread is None and n._q.qsize() == 0 and read_log(log.path) == []
    assert not os.path.exists(tmp_path / "reports")


def test_from_config_never_raises():
    class Broken:
        telegram_charts_enabled = True     # нет runtime/symbols -> исключение внутри -> выключенный
    n = ci.ChartNotifier.from_config(Broken(), log=None)
    assert n.enabled is False


def test_hooks_never_raise_on_bad_input(tmp_path):
    n, log = notifier(tmp_path)
    n.signal("EURUSD", object(), object(), None)
    n.closed("EURUSD", object(), "SL")                   # свечей в памяти нет -> пропуск
    n.remember("EURUSD", candles(), 5)
    n.closed("EURUSD", object(), "SL")                   # мусорная сделка -> только лог
    events = [e["event"] for e in chart_events(log.path)]
    assert "chart_image_skipped" in events and events.count("chart_image_failed") == 2


# ---------------------------------------------------------------- в торговом цикле

class Env:
    def __init__(self, tmp_path, enabled=True):
        def m(raw):
            raw["runtime"]["state_file"] = str(tmp_path / "state" / "state.json")
            raw["runtime"]["log_file"] = str(tmp_path / "logs" / "bot.jsonl")
            if enabled is not None:
                raw["telegram_charts_enabled"] = enabled
        self.cfg = make_cfg(m)
        self.gw = FakeGateway()
        self.gw.candles["EURUSD"] = eurusd_buy_series(BAR_TIME)
        self.log = JsonLogger(self.cfg.runtime.log_file)
        self.n = RecNotifier()
        self.bot = Bot(self.cfg, self.gw, StateStore(self.cfg.runtime.state_file), self.log, self.n,
                       sleep=lambda s: None, clock=lambda: 0.0, executor_sleep=lambda s: None,
                       utc_clock=lambda: UTC_NOW)
        self.jobs = []
        self.bot.charts._enqueue = self.jobs.append           # без потока: смотрим, что ушло бы в очередь


def test_bot_signal_opened_job(tmp_path):
    e = Env(tmp_path)
    calls_before = len(e.gw.sent)
    e.bot.start()
    assert e.bot.run_cycle() is True
    job = [j for j in e.jobs if j["kind"] == "signal"][0]
    pos = [p for p in e.gw.pos if p.symbol == "EURUSD"][0]
    assert job["opened"] is True and job["symbol"] == "EURUSD" and job["direction"] == "BUY"
    assert (job["entry"], job["sl"], job["tp"], job["volume"], job["ticket"]) == (
        pos.price_open, pos.sl, pos.tp, pos.volume, pos.ticket)
    assert job["bar_time"] == BAR_TIME and job["candles"][-1].time == BAR_TIME   # только закрытые свечи
    assert job["risk_usd"] is not None and "сервер" in job["bar_str"]
    assert len(e.gw.sent) == calls_before + 1


def test_bot_signal_rejected_job(tmp_path):
    e = Env(tmp_path)
    e.bot.start()
    e.bot.state.global_.paused = True                 # Risk Engine отклонит (bot_state)
    e.bot.run_cycle()
    job = [j for j in e.jobs if j["kind"] == "signal"][0]
    assert job["opened"] is False and job["status"] == "rejected_by_risk"
    assert job["check"] == "bot_state" and job["reason"]
    assert "ОРДЕР ОТКЛОНЁН RISK ENGINE" in ci.caption(job)


def test_bot_close_job_uses_entry_from_open(tmp_path):
    e = Env(tmp_path)
    e.bot.start()
    e.bot.run_cycle()
    pos = [p for p in e.gw.pos if p.symbol == "EURUSD"][0]
    d = deal(pos.ticket, C.DEAL_ENTRY_OUT, C.DEAL_REASON_TP, 48.0, time=SERVER_NOW + 60)
    e.gw.deal_list = [d]
    e.bot.run_cycle()
    job = [j for j in e.jobs if j["kind"] == "close"][0]
    assert job["result"] == "TP" and job["profit"] == 48.0 and job["ticket"] == pos.ticket
    assert job["entry"] == pos.price_open and job["sl"] == pos.sl and job["tp"] == pos.tp
    assert job["candles"] and job["exit"] == d.price


def test_bot_flag_on_does_not_add_terminal_calls(tmp_path, monkeypatch):
    """С флагом и без — одни и те же обращения к терминалу и те же ордера/алерты."""
    def run(sub, enabled):
        e = Env(tmp_path / sub, enabled)
        calls = []
        for name in ("closed_candles", "tick", "positions", "deals", "symbol_spec", "account", "order_send",
                     "order_check", "terminal_status", "forming_candle", "calc_profit", "calc_margin"):
            orig = getattr(e.gw, name)
            setattr(e.gw, name, (lambda o, nm: lambda *a, **k: (calls.append(nm), o(*a, **k))[1])(orig, name))
        e.bot.start()
        e.bot.run_cycle()
        e.gw.deal_list = [deal(1000, C.DEAL_ENTRY_OUT, C.DEAL_REASON_SL, -9.7, time=SERVER_NOW + 60)]
        e.bot.run_cycle()
        return calls, e.gw.sent, e.n.events
    off = run("off", None)
    on = run("on", True)
    assert on == off


def _characterization(monkeypatch, value):
    import characterization
    import fakes
    base = fakes.raw_example

    def raw():
        r = base()
        if value is not None:
            r["telegram_charts_enabled"] = value
        return r
    monkeypatch.setattr(fakes, "raw_example", raw)
    return characterization.run_all(ROOT)


@pytest.mark.parametrize("value", [None, False])
def test_characterization_identical_with_flag_absent_or_false(value, monkeypatch):
    now = json.dumps(_characterization(monkeypatch, value), ensure_ascii=False, indent=1, sort_keys=True)
    with open(os.path.join(ROOT, "tests", "data", "characterization_baseline.json"), encoding="utf-8") as f:
        assert now == f.read()


def test_characterization_with_flag_on_trading_identical(monkeypatch):
    """Флаг включён: вызовы терминала, ордера, решения, state и тексты Telegram — как в эталоне;
    в логе добавляются только записи chart_image*."""
    jobs = []
    monkeypatch.setattr(ci.ChartNotifier, "_enqueue", lambda self, job: jobs.append(job))
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    now = _characterization(monkeypatch, True)
    with open(os.path.join(ROOT, "tests", "data", "characterization_baseline.json"), encoding="utf-8") as f:
        base = json.load(f)
    assert now.keys() == base.keys()
    for name in base:
        a, b = now[name], base[name]
        for key in b:
            if key == "log_records":
                assert [r for r in a[key] if not str(r.get("event", "")).startswith("chart_image")] == b[key]
            else:
                assert a[key] == b[key], (name, key)
    assert jobs and all(j["kind"] == "signal" for j in jobs)
