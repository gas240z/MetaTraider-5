"""Единый формат времени: время сервера, время ПК в скобках, оба подписаны.

Пример: «2026-10-28 15:00:01 сервер (19:00:01 Баку)».

- MT5 отдаёт время сервера как epoch «как будто UTC» (server epoch).
- Смещение сервера от GMT бот определяет по свежим тикам каждый цикл
  (см. main.Bot._track_gmt_offset) и сообщает сюда через set_offset().
- Время ПК — локальное время компьютера, на котором работает бот.
  Подпись берётся из config (runtime.pc_time_label, по умолчанию «ПК»).
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Optional, Tuple

_state = {"offset_min": None, "label": "ПК", "pc_tz": None}


def configure(label: Optional[str] = None, pc_tz: Optional[tzinfo] = None) -> None:
    if label:
        _state["label"] = label
    _state["pc_tz"] = pc_tz


def set_offset(offset_min: Optional[int]) -> None:
    _state["offset_min"] = offset_min


def offset() -> Optional[int]:
    return _state["offset_min"]


def label() -> str:
    return _state["label"]


def _pc_dt(utc_ts: float) -> datetime:
    tz = _state["pc_tz"]
    dt = datetime.fromtimestamp(utc_ts, tz=timezone.utc)
    return dt.astimezone(tz) if tz is not None else dt.astimezone()


def _srv_dt(server_ts: float) -> datetime:
    return datetime.fromtimestamp(server_ts, tz=timezone.utc)


def pc_offset_min(utc_ts: Optional[float] = None) -> int:
    dt = _pc_dt(time.time() if utc_ts is None else utc_ts)
    return int(dt.utcoffset().total_seconds() // 60)


def utc_to_server(utc_ts: float) -> Optional[float]:
    off = _state["offset_min"]
    return None if off is None else utc_ts + off * 60


def server_to_utc(server_ts: float) -> Optional[float]:
    off = _state["offset_min"]
    return None if off is None else server_ts - off * 60


def pair_from_utc(utc_ts: float, fmt: str = "%Y-%m-%d %H:%M:%S") -> Tuple[Optional[str], str]:
    """(время сервера или None, время ПК) для момента в UTC."""
    srv = utc_to_server(utc_ts)
    pc = _pc_dt(utc_ts).strftime(fmt)
    return (None if srv is None else _srv_dt(srv).strftime(fmt)), pc


def both_from_utc(utc_ts: Optional[float] = None, fmt: str = "%Y-%m-%d %H:%M:%S",
                  pc_fmt: str = "%H:%M:%S") -> str:
    utc_ts = time.time() if utc_ts is None else utc_ts
    srv, _ = pair_from_utc(utc_ts, fmt)
    pc = _pc_dt(utc_ts).strftime(pc_fmt)
    if srv is None:
        return f"сервер ? ({label()} {_pc_dt(utc_ts).strftime(fmt)})"
    return f"{srv} сервер ({label()} {pc})"


def both_from_server(server_ts: int, fmt: str = "%Y-%m-%d %H:%M", pc_fmt: str = "%H:%M") -> str:
    """Для времени свечи/сделки, которое MT5 отдаёт во времени сервера."""
    srv = _srv_dt(server_ts).strftime(fmt)
    utc = server_to_utc(server_ts)
    if utc is None:
        return f"{srv} сервер ({label()} ?)"
    pc_dt = _pc_dt(utc)
    pc = pc_dt.strftime(pc_fmt)
    if pc_dt.date() != _srv_dt(server_ts).date() and pc_fmt == "%H:%M":
        pc = pc_dt.strftime("%d.%m %H:%M")
    return f"{srv} сервер ({label()} {pc})"


def fmt_offset(off: Optional[int]) -> str:
    if off is None:
        return "GMT ?"
    sign = "+" if off >= 0 else "-"
    a = abs(off)
    return f"GMT{sign}{a // 60:02d}:{a % 60:02d}"


def minutes_to_hhmm(m: int) -> str:
    if m == 1440:
        return "24:00"
    m %= 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def shift_range(start: int, end: int, delta: int) -> str:
    """Интервал минут суток [start, end) со сдвигом delta минут, текстом «ЧЧ:ММ–ЧЧ:ММ»."""
    a = (start + delta) % 1440
    b = (end + delta) % 1440
    if b == 0:
        b = 1440
    return f"{minutes_to_hhmm(a)}–{minutes_to_hhmm(b)}"
