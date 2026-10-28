"""Единый structured-лог (JSON Lines).

Каждая строка — один JSON-объект: {"ts": ISO-UTC, "type": ..., ...}.
Типы: risk_decision, signal, event, order, startup_*, error и т.д.
Секреты маскируются: значения переменных окружения с токенами/паролями и
любые поля, имя которых похоже на секрет.
"""
from __future__ import annotations

import dataclasses
import enum
import json
import os
import sys
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Optional, TextIO

from . import timefmt

SECRET_ENV_VARS = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "UI_CONTROL_TOKEN", "MT5_PASSWORD")
_SECRET_KEY_PARTS = ("token", "password", "secret", "chat_id")
MASK = "***"


def _to_jsonable(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {k: _to_jsonable(v) for k, v in dataclasses.asdict(obj).items()}
    if isinstance(obj, enum.Enum):
        return obj.value
    if isinstance(obj, dict):
        return {str(k): _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_to_jsonable(v) for v in obj]
    if isinstance(obj, float) and (obj != obj or obj in (float("inf"), float("-inf"))):
        return str(obj)
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    return str(obj)


def redact(obj: Any, secrets: Optional[set] = None) -> Any:
    if secrets is None:
        secrets = {os.environ[v] for v in SECRET_ENV_VARS if os.environ.get(v)}
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if any(p in str(k).lower() for p in _SECRET_KEY_PARTS):
                out[k] = MASK
            else:
                out[k] = redact(v, secrets)
        return out
    if isinstance(obj, list):
        return [redact(v, secrets) for v in obj]
    if isinstance(obj, str) and secrets:
        for s in secrets:
            if s and s in obj:
                obj = obj.replace(s, MASK)
        return obj
    return obj


class JsonLogger:
    def __init__(self, path: Optional[str], *, echo: Optional[TextIO] = None,
                 max_bytes: int = 20 * 1024 * 1024, backups: int = 5):
        self.path = path
        self.echo = echo
        self.max_bytes = max_bytes
        self.backups = backups
        self._lock = threading.Lock()
        if path:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

    def log(self, type_: str, **fields: Any) -> Dict[str, Any]:
        now = datetime.now(timezone.utc)
        srv, pc = timefmt.pair_from_utc(now.timestamp())
        # ts — UTC (машинное поле); server_time/pc_time — для человека, оба подписаны
        rec = {"ts": now.isoformat(timespec="milliseconds"),
               "server_time": srv, "pc_time": pc, "pc_label": timefmt.label(), "type": type_}
        rec.update(fields)
        rec = redact(_to_jsonable(rec))
        line = json.dumps(rec, ensure_ascii=False)
        with self._lock:
            if self.path:
                self._rotate_if_needed()
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            if self.echo:
                try:
                    self.echo.write(line + "\n")
                    self.echo.flush()
                except Exception:  # консоль не должна ломать бота
                    pass
        return rec

    def _rotate_if_needed(self) -> None:
        try:
            if os.path.getsize(self.path) < self.max_bytes:
                return
        except OSError:
            return
        from .fsutil import replace_with_retry
        try:
            for i in range(self.backups - 1, 0, -1):
                src, dst = f"{self.path}.{i}", f"{self.path}.{i + 1}"
                if os.path.exists(src):
                    replace_with_retry(src, dst)
            replace_with_retry(self.path, f"{self.path}.1")
        except OSError:
            pass   # файл занят (например, дашбордом) — повернём лог в следующий раз


def console_logger(path: Optional[str]) -> JsonLogger:
    return JsonLogger(path, echo=sys.stdout)
