"""Безопасное чтение данных бота для дашборда (только чтение файлов).

UI не обращается к MetaTrader5 и не пишет в state.json.
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

from ..logger import redact

LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}


def read_json(path: str) -> Optional[Any]:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def tail_records(path: str, max_bytes: int = 3_000_000) -> List[Dict[str, Any]]:
    """Последние записи JSON-лога (читается только хвост файла)."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                f.readline()            # отбрасываем неполную строку
            raw = f.read()
    except OSError:
        return []
    out = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def decisions(records: List[Dict[str, Any]], limit: int = 50) -> List[Dict[str, Any]]:
    rows = []
    for r in reversed(records):
        if r.get("type") != "risk_decision":
            continue
        rows.append(redact({
            "ts": r.get("ts"),
            "server_time": r.get("server_time"), "pc_time": r.get("pc_time"), "pc_label": r.get("pc_label"),
            "symbol": r.get("symbol"),
            "signal": r.get("signal"),
            "approved": r.get("approved"),
            "retry": bool(r.get("retry")),
            "failed_check": r.get("failed_check"),
            "reason_code": r.get("reason_code"),
            "reason": r.get("reason"),
            "checks": [{"name": c.get("name"),
                        "status": c.get("status") or ("skip" if c.get("skipped") else ("pass" if c.get("ok") else "fail")),
                        "detail": c.get("detail", "")}
                       for c in (r.get("checks") or []) if isinstance(c, dict)],
        }))
        if len(rows) >= limit:
            break
    return rows


def events(records: List[Dict[str, Any]], limit: int = 100, min_level: Optional[str] = None) -> List[Dict[str, Any]]:
    threshold = LEVELS.get((min_level or "").upper(), 0)
    rows = []
    for r in reversed(records):
        if r.get("type") != "alert":
            continue
        level = str(r.get("level", "INFO")).upper()
        if LEVELS.get(level, 20) < threshold:
            continue
        rows.append(redact({"ts": r.get("ts"), "server_time": r.get("server_time"), "pc_time": r.get("pc_time"),
                            "pc_label": r.get("pc_label"), "level": level, "event": r.get("event"), "text": r.get("text", "")}))
        if len(rows) >= limit:
            break
    return rows
