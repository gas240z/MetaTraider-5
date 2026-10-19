"""Команды из дашборда: state/control.json.

UI пишет сюда ОДНУ последнюю команду (атомарно). Бот читает файл каждый цикл,
применяет команду, если её id ещё не обрабатывался (global.last_command_id),
и сохраняет результат в state.json. Повторная обработка той же команды
невозможна. Битый или неполный файл игнорируется — торговый цикл не падает.

Допустимые команды: pause, resume, kill_switch.
Снятия блокировки kill-switch здесь нет и не будет — только CLI unlock.
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from .fsutil import atomic_write_json

COMMANDS = ("pause", "resume", "kill_switch")
CONTROL_FILE = "control.json"


def control_path(state_file: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(state_file)), CONTROL_FILE)


def write_command(path: str, command: str, source: str = "ui") -> Dict[str, Any]:
    if command not in COMMANDS:
        raise ValueError(f"unknown command {command!r}")
    data = {"id": uuid.uuid4().hex, "command": command, "source": source,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    atomic_write_json(path, data, prefix=".control-")
    return data


def read_command(path: str) -> Optional[Dict[str, Any]]:
    """Последняя команда или None (нет файла / битый JSON / неверный формат)."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("id"), str) or not data["id"]:
        return None
    return data
