"""Модуль 3. Telegram-алерты.

- Токен и chat_id только из переменных окружения (TELEGRAM_BOT_TOKEN,
  TELEGRAM_CHAT_ID). В код и логи не попадают: в лог пишется только текст
  сообщения и код ответа, URL запроса не логируется, всё дополнительно
  проходит через маскировку секретов.
- Отправка асинхронная: notify() кладёт сообщение в очередь и сразу
  возвращается, отправляет фоновый поток. Таймаут 3 с, ограниченные повторы.
  Любой сбой Telegram пишется в лог и не влияет на торговлю.
- Каждое уведомление пишется в JSON-лог (type="alert") — это журнал событий
  для UI, в том числе если Telegram не настроен.
- Единый формат: одна строка заголовка + ключевые поля «ключ: значение».
"""
from __future__ import annotations

import os
import queue
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

from . import timefmt
from .logger import JsonLogger

API_URL = "https://api.telegram.org/bot{token}/sendMessage"

# событие -> (уровень, заголовок)
EVENTS: Dict[str, Tuple[str, str]] = {
    "bot_started": ("INFO", "БОТ ЗАПУЩЕН"),
    "bot_stopped": ("INFO", "БОТ ОСТАНОВЛЕН"),
    "signal_found": ("INFO", "СИГНАЛ"),
    "position_opened": ("INFO", "ПОЗИЦИЯ ОТКРЫТА"),
    "order_rejected": ("WARNING", "ОРДЕР ОТКЛОНЁН RISK ENGINE"),
    "order_failed": ("ERROR", "ОРДЕР ОТКЛОНЁН БРОКЕРОМ"),
    "trade_closed": ("INFO", "СДЕЛКА ЗАКРЫТА"),
    "spread_block": ("WARNING", "СИМВОЛ ЗАБЛОКИРОВАН ПО СПРЕДУ"),
    "daily_loss_block": ("WARNING", "ДНЕВНОЙ ЛИМИТ УБЫТКА — ВХОДЫ ЗАБЛОКИРОВАНЫ"),
    "symbol_issue": ("WARNING", "ПРОБЛЕМА ПО СИМВОЛУ"),
    "position_mismatch": ("CRITICAL", "РАСХОЖДЕНИЕ ПОЗИЦИИ"),
    "kill_switch": ("CRITICAL", "KILL-SWITCH"),
    "kill_switch_close": ("CRITICAL", "KILL-SWITCH: ЗАКРЫТИЕ ПОЗИЦИЙ"),
    "kill_switch_unlocked": ("WARNING", "KILL-SWITCH СНЯТ ВРУЧНУЮ"),
    "error": ("ERROR", "ОШИБКА"),
    "daily_summary": ("INFO", "ДНЕВНОЙ ИТОГ"),
    "telegram_test": ("INFO", "ТЕСТОВОЕ СООБЩЕНИЕ"),
    "ui_command": ("WARNING", "КОМАНДА ИЗ ДАШБОРДА"),
    "bar_check": ("INFO", "ПРОВЕРКА СВЕЧИ"),
    "order_unknown": ("CRITICAL", "СТАТУС ОРДЕРА НЕИЗВЕСТЕН"),
    "position_partial": ("WARNING", "ЧАСТИЧНОЕ ИСПОЛНЕНИЕ"),
    "connection_lost": ("WARNING", "НЕТ СВЯЗИ С СЕРВЕРОМ"),
    "connection_restored": ("INFO", "СВЯЗЬ ВОССТАНОВЛЕНА"),
    "gmt_offset_changed": ("WARNING", "СМЕНИЛОСЬ ВРЕМЯ СЕРВЕРА"),
    "state_restored": ("WARNING", "СОСТОЯНИЕ ВОССТАНОВЛЕНО"),
    "offline_trades": ("WARNING", "СДЕЛКИ, ЗАКРЫТЫЕ ПОКА БОТ НЕ РАБОТАЛ"),
    "netting_account": ("WARNING", "НЕТТИНГ-СЧЁТ"),
    "sessions_info": ("WARNING", "РАСПИСАНИЕ СЕССИЙ БРОКЕРА"),
}

HTTP_HINTS = {401: "неверный TELEGRAM_BOT_TOKEN", 400: "проверьте TELEGRAM_CHAT_ID",
              403: "бот заблокирован пользователем или не добавлен в чат", 404: "неверный TELEGRAM_BOT_TOKEN"}

FIELD_ORDER = ("symbol", "direction", "volume", "price", "sl", "tp", "rsi", "risk_usd", "ticket",
               "check", "reason", "result", "profit", "retcode", "comment", "attempts")

Transport = Callable[[str, Dict[str, Any], float], Tuple[int, Dict[str, Any]]]


def _fmt(v: Any) -> str:
    if isinstance(v, float):
        return f"{v:.5f}".rstrip("0").rstrip(".") if abs(v) < 1000 else f"{v:.2f}"
    if isinstance(v, (list, tuple)):
        return ", ".join(_fmt(x) for x in v) if v else "—"
    if isinstance(v, dict):
        return ", ".join(f"{k}={_fmt(x)}" for k, x in v.items()) if v else "—"
    return str(v)


def format_message(event: str, payload: Dict[str, Any], mode: str, when: Optional[str] = None) -> str:
    """Заголовок, затем «время: <сервер> (<ПК>)», затем поля «ключ: значение»."""
    level, title = EVENTS.get(event, ("INFO", event.upper()))
    head = f"[{mode}] {title}"
    if "symbol" in payload and "direction" in payload:
        head += f" · {payload['symbol']} {payload['direction']}"
    elif "symbol" in payload:
        head += f" · {payload['symbol']}"
    lines = [head, f"время: {when if when is not None else timefmt.both_from_utc()}"]
    keys = [k for k in FIELD_ORDER if k in payload] + [k for k in payload if k not in FIELD_ORDER]
    for k in keys:
        if k in ("symbol",) or (k == "direction" and "symbol" in payload):
            continue
        lines.append(f"{k}: {_fmt(payload[k])}")
    return "\n".join(lines)


def requests_transport(url: str, data: Dict[str, Any], timeout: float) -> Tuple[int, Dict[str, Any]]:
    import requests  # локальный импорт: тестам не нужен
    r = requests.post(url, json=data, timeout=timeout)
    try:
        body = r.json()
    except ValueError:
        body = {}
    return r.status_code, body


class TelegramNotifier:
    def __init__(self, log: JsonLogger, mode: str, *, token: Optional[str] = None,
                 chat_id: Optional[str] = None, transport: Transport = requests_transport,
                 timeout: float = 3.0, max_attempts: int = 3, repeat_min: float = 15,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 queue_size: int = 1000):
        self.log = log
        self.mode = mode
        self._token = token if token is not None else os.environ.get("TELEGRAM_BOT_TOKEN", "")
        self._chat_id = chat_id if chat_id is not None else os.environ.get("TELEGRAM_CHAT_ID", "")
        self.enabled = bool(self._token and self._chat_id)
        self.transport = transport
        self.timeout = timeout
        self.max_attempts = max(1, max_attempts)
        self.repeat_sec = repeat_min * 60
        self.clock = clock
        self.sleep = sleep
        self._q: "queue.Queue[Optional[str]]" = queue.Queue(maxsize=queue_size)
        self._last_sent: Dict[str, float] = {}
        self._thread: Optional[threading.Thread] = None
        self.sent = 0
        self.failed = 0
        self.dropped = 0
        self.suppressed = 0
        if not self.enabled:
            self.log.log("event", level="WARNING", event="telegram_disabled",
                         message="TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID не заданы — алерты только в лог")

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self.enabled and self._thread is None:
            self._thread = threading.Thread(target=self._worker, name="telegram", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        if self._thread is not None:
            try:
                self._q.put(None, timeout=timeout)
            except queue.Full:
                pass
            self._thread.join(timeout)
            self._thread = None

    def flush(self, timeout: float = 5.0) -> bool:
        """Дождаться отправки очереди (для тестов и остановки)."""
        end = time.monotonic() + timeout
        while self._q.unfinished_tasks and time.monotonic() < end:
            time.sleep(0.01)
        return self._q.unfinished_tasks == 0

    # ------------------------------------------------------------ API
    def notify(self, event: str, payload: Dict[str, Any], throttle_key: Optional[str] = None,
               telegram: bool = True) -> None:
        """Никогда не бросает исключений и не блокирует торговый цикл."""
        try:
            level = EVENTS.get(event, ("INFO", ""))[0]
            text = format_message(event, payload, self.mode)
            if throttle_key is not None:
                now = self.clock()
                last = self._last_sent.get(throttle_key)
                if last is not None and now - last < self.repeat_sec:
                    self.suppressed += 1
                    return
                self._last_sent[throttle_key] = now
            self.log.log("alert", level=level, event=event, text=text, payload=payload,
                         telegram=telegram and self.enabled)
            if not telegram or not self.enabled:   # telegram=False — только журнал событий
                return
            try:
                self._q.put_nowait(text)
            except queue.Full:
                self.dropped += 1
                self.log.log("event", level="ERROR", event="telegram_queue_full", dropped=self.dropped)
        except Exception as e:  # уведомления не должны ломать бота
            try:
                self.log.log("event", level="ERROR", event="notify_failed", error=type(e).__name__)
            except Exception:
                pass

    # ------------------------------------------------------------ worker
    def _worker(self) -> None:
        while True:
            text = self._q.get()
            try:
                if text is None:
                    return
                self._send(text)
            except Exception as e:  # pragma: no cover - страховка потока
                self.log.log("event", level="ERROR", event="telegram_worker_error", error=type(e).__name__)
            finally:
                self._q.task_done()

    def send_now(self, text: str) -> Tuple[bool, str]:
        """Синхронная отправка (для telegram-test). Возвращает (доставлено, причина ошибки).

        Причина никогда не содержит токен или URL запроса."""
        if not self.enabled:
            return False, "TELEGRAM_BOT_TOKEN и/или TELEGRAM_CHAT_ID не заданы в .env"
        ok, err = self._deliver(text)
        if ok:
            self.sent += 1
        else:
            self.failed += 1
        return ok, err

    def _send(self, text: str) -> bool:
        ok, err = self._deliver(text)
        if ok:
            self.sent += 1
            return True
        self.failed += 1
        self.log.log("event", level="ERROR", event="telegram_send_failed", error=err)
        return False

    def _deliver(self, text: str) -> Tuple[bool, str]:
        url = API_URL.format(token=self._token)
        data = {"chat_id": self._chat_id, "text": text, "disable_web_page_preview": True}
        last_error = ""
        for attempt in range(1, self.max_attempts + 1):
            try:
                status, body = self.transport(url, data, self.timeout)
            except Exception as e:
                # текст исключения может содержать URL с токеном — пишем только тип
                last_error = type(e).__name__
                status, body = None, {}
            if status == 200:
                return True, ""
            if status is not None:
                desc = str(body.get("description", ""))[:200] if isinstance(body, dict) else ""
                hint = HTTP_HINTS.get(status, "")
                last_error = f"HTTP {status}" + (f" ({desc})" if desc else "") + (f" — {hint}" if hint else "")
                if status == 429:
                    retry_after = float((body.get("parameters") or {}).get("retry_after", 1))
                    self.sleep(min(retry_after, 10.0))
                    continue
                if 400 <= status < 500:
                    break   # неверный токен/chat_id — повтор не поможет
            if attempt < self.max_attempts:
                self.sleep(float(attempt))
        from .logger import redact
        return False, f"{redact(last_error)} (попыток: {attempt})"
