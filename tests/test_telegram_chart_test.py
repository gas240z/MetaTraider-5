"""`python -m bot.cli telegram-test`: тестовая картинка-график тем же кодом, что у бота. Без сети."""
import json
import os

from builders import eurusd_buy_series
from fakes import BAR_TIME, make_cfg
from bot import chart_image
from bot.cli import run_telegram_test
from bot.notifier import TelegramNotifier
from bot.logger import JsonLogger
from bot.snapshot import candles_path
from bot.telegram_chart_test import NOT_CONFIGURED, build_job, send_test_chart

TOKEN = "987654:CHART-SECRET-abc"
CHAT = "-100555"


class PhotoTransport:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, url, data, files, timeout):
        self.calls.append((url, data, files))
        a = self.answers.pop(0) if self.answers else (200, {"ok": True})
        if isinstance(a, Exception):
            raise a
        return a


class TextTransport:
    def __init__(self, status=200):
        self.status = status
        self.calls = []

    def __call__(self, url, data, timeout):
        self.calls.append((url, data))
        return self.status, {"ok": self.status == 200}


def cfg_in(tmp_path):
    def m(raw):
        raw["runtime"]["state_file"] = str(tmp_path / "state" / "state.json")
        raw["runtime"]["log_file"] = str(tmp_path / "logs" / "bot.jsonl")
    return make_cfg(m)


def charts(tmp_path):
    d = tmp_path / "reports" / "charts"
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def test_sends_png_with_same_code_as_bot(tmp_path):
    cfg = cfg_in(tmp_path)
    t = PhotoTransport()
    ok, err = send_test_chart(cfg, token=TOKEN, chat_id=CHAT, transport=t)
    assert ok is True and err == ""
    url, data, files = t.calls[0]
    assert url == chart_image.PHOTO_URL.format(token=TOKEN) and data["chat_id"] == CHAT
    assert files["photo"][1][:8] == b"\x89PNG\r\n\x1a\n" and files["photo"][2] == "image/png"
    assert data["caption"].startswith("[DEMO · ТЕСТ]") and "ордеров нет" in data["caption"]
    assert len(charts(tmp_path)) == 1 and charts(tmp_path)[0].endswith("_telegram-test.png")


def test_uses_saved_bot_candles_when_present(tmp_path):
    cfg = cfg_in(tmp_path)
    name = next(n for n, s in cfg.symbols.items() if s.enabled)
    cs = eurusd_buy_series(BAR_TIME)
    path = candles_path(cfg.runtime.state_file, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"timeframe": "H1", "candles": [c.__dict__ for c in cs]}, f)
    job = build_job(cfg)
    assert job["symbol"] == name and job["candles"][-1].time == cs[-1].time
    assert "свечи из файла бота" in job["bar_str"] and job["rsi"] is not None


def test_demo_candles_when_bot_never_ran(tmp_path):
    job = build_job(cfg_in(tmp_path))
    assert "учебные свечи" in job["bar_str"] and len(job["candles"]) >= 60


def test_not_configured_no_network(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    t = PhotoTransport()
    assert send_test_chart(cfg_in(tmp_path), transport=t) == (False, NOT_CONFIGURED)
    assert t.calls == []


def test_network_error_reason_without_token(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    t = PhotoTransport(ConnectionError(f"https://api.telegram.org/bot{TOKEN}/sendPhoto"),
                       ConnectionError(f"bot{TOKEN}"))
    ok, err = send_test_chart(cfg_in(tmp_path), token=TOKEN, chat_id=CHAT, transport=t)
    assert ok is False and "ConnectionError" in err and TOKEN not in err and "api.telegram.org" not in err


def test_render_failure_is_reported_not_raised(tmp_path, monkeypatch):
    def boom(job, path):
        raise RuntimeError("нет matplotlib")
    monkeypatch.setattr(chart_image, "render_png", boom)
    ok, err = send_test_chart(cfg_in(tmp_path), token=TOKEN, chat_id=CHAT, transport=PhotoTransport())
    assert ok is False and "нет matplotlib" in err


def test_cli_prints_text_and_chart_result(tmp_path):
    log = JsonLogger(str(tmp_path / "logs" / "bot.jsonl"))
    n = TelegramNotifier(log, "DEMO", token=TOKEN, chat_id=CHAT, transport=TextTransport(), sleep=lambda s: None)
    out = []
    assert run_telegram_test(n, "DEMO", out.append, chart=lambda: (True, "")) == 0
    assert out == ["Telegram: доставлено.", "Картинка-график: доставлено."]
    out = []
    assert run_telegram_test(n, "DEMO", out.append, chart=lambda: (False, "HTTP 400 (chat not found)")) == 1
    assert out[1] == "Картинка-график: НЕ доставлено — HTTP 400 (chat not found)"


def test_cli_end_to_end_without_network(tmp_path):
    cfg = cfg_in(tmp_path)
    log = JsonLogger(cfg.runtime.log_file)
    n = TelegramNotifier(log, "DEMO", token=TOKEN, chat_id=CHAT, transport=TextTransport(), sleep=lambda s: None)
    photo = PhotoTransport((400, {"description": "Bad Request: chat not found"}))
    out = []
    code = run_telegram_test(n, cfg.mode, out.append,
                             chart=lambda: send_test_chart(cfg, token=TOKEN, chat_id=CHAT, transport=photo))
    assert code == 1 and out[0] == "Telegram: доставлено."
    assert out[1].startswith("Картинка-график: НЕ доставлено — HTTP 400 (Bad Request: chat not found)")
    assert all(TOKEN not in line for line in out)
    assert TOKEN not in open(cfg.runtime.log_file, encoding="utf-8").read() if os.path.exists(cfg.runtime.log_file) else True
