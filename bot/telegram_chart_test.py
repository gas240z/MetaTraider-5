"""Тестовая картинка-график для `python -m bot.cli telegram-test`.

Рисует и отправляет картинку тем же кодом, что и бот (bot/chart_image.ChartNotifier):
те же render_png, caption и отправка sendPhoto. Ордеров нет, к терминалу MT5 не обращается.

Свечи для картинки: сохранённые ботом закрытые свечи первого включённого символа
(state/candles/<символ>.json, их пишет дашбордная часть бота). Если бот ещё ни разу не
работал на этом компьютере — простой учебный ряд свечей с пометкой «учебные свечи».
"""
from __future__ import annotations

import json
import math
import os
import time
from typing import Any, Dict, List, Optional, Tuple

from . import chart_image
from .logger import JsonLogger
from .snapshot import candles_path
from .types import Candle

NOT_CONFIGURED = "TELEGRAM_BOT_TOKEN и/или TELEGRAM_CHAT_ID не заданы в .env"


def _saved_candles(cfg) -> Tuple[Optional[str], List[Candle], Optional[str]]:
    """(символ, закрытые свечи из файла бота, таймфрейм) или (символ, [], ...) если файла нет."""
    names = [n for n, s in cfg.symbols.items() if s.enabled] or list(cfg.symbols)
    for name in names:
        try:
            with open(candles_path(cfg.runtime.state_file, name), encoding="utf-8") as f:
                data = json.load(f)
            cs = [Candle(int(c["time"]), float(c["open"]), float(c["high"]), float(c["low"]), float(c["close"]))
                  for c in data.get("candles", [])]
            if len(cs) >= 20:
                return name, cs, data.get("timeframe") or cfg.symbols[name].timeframe
        except (OSError, ValueError, KeyError, TypeError):
            continue
    name = names[0] if names else "TEST"
    return name, [], cfg.symbols[name].timeframe if name in cfg.symbols else "H1"


def _demo_candles(n: int = 120, start: int = 1_767_225_600) -> List[Candle]:
    """Учебный ряд H1 (детерминированный): плавная волна, чтобы было видно свечи и RSI."""
    out, price = [], 100.0
    for i in range(n):
        o = price
        c = o + math.sin(i / 7.0) * 0.6 + math.sin(i / 2.3) * 0.25
        out.append(Candle(start + i * 3600, round(o, 3), round(max(o, c) + 0.3, 3), round(min(o, c) - 0.3, 3),
                          round(c, 3)))
        price = c
    return out


def build_job(cfg) -> Dict[str, Any]:
    name, candles, tf = _saved_candles(cfg)
    note = "свечи из файла бота" if candles else "учебные свечи (бот ещё не работал на этом компьютере)"
    if not candles:
        candles = _demo_candles()
    last = candles[-1]
    from .signal_engine import rsi
    value = rsi([c.close for c in candles], cfg.strategy.rsi_period)
    return {
        "kind": "signal", "symbol": name, "mode": f"{cfg.mode} · ТЕСТ", "direction": "BUY",
        "bar_time": last.time, "rsi": value, "candles": candles, "digits": None, "timeframe": tf,
        "rsi_period": cfg.strategy.rsi_period, "bar_str": f"последняя закрытая свеча · {note}",
        "opened": False, "status": "тест", "reason": "проверка картинки-графика, ордеров нет",
        "queued_utc": time.time(),
    }


def send_test_chart(cfg, *, token: Optional[str] = None, chat_id: Optional[str] = None,
                    transport=None) -> Tuple[bool, str]:
    """(доставлено, причина). Причина никогда не содержит токен. Никогда не бросает."""
    token = token if token is not None else os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = chat_id if chat_id is not None else os.environ.get("TELEGRAM_CHAT_ID", "")
    if not (token and chat_id):
        return False, NOT_CONFIGURED
    try:
        notifier = chart_image.ChartNotifier(JsonLogger(cfg.runtime.log_file), enabled=True, mode=cfg.mode,
                                             log_file=cfg.runtime.log_file, token=token, chat_id=chat_id,
                                             transport=transport, sleep=time.sleep)
        job = build_job(cfg)
        path = os.path.join(notifier.dir, time.strftime("%Y%m%d_%H%M%S") + f"_{job['symbol']}_telegram-test.png")
        notifier.render(job, path)
        chart_image.prune(notifier.dir, notifier.keep_files)
        return notifier._send(path, chart_image.caption(job))
    except Exception as e:
        from .logger import redact
        return False, f"не удалось нарисовать или отправить картинку: {redact(f'{type(e).__name__}: {e}')}"[:300]
