"""Торговые сессии брокера: когда рынок по символу реально открыт.

В Python API MetaTrader5 нет функции для торговых сессий, поэтому источников два:

1. **Скрипт** `mql5/MetaTraiderSessions.mq5` (запускается в терминале вручную) вызывает
   SymbolInfoSessionTrade и сохраняет недельное расписание в
   `<папка данных терминала>\\MQL5\\Files\\metatraider_sessions.json`. Точно, но
   это расписание без праздников. Если файл старше 30 дней — предупреждение,
   бот работает.
2. **История M1 за 3 недели** (запасной путь, если файла нет или в нём нет символа):
   минуты, в которые был хоть один бар хотя бы в одну из недель, считаются
   торговыми; разрывы до 15 минут склеиваются. Точность ±15 минут.

Праздники и внезапные закрытия в любом варианте ловятся по факту: старый тик
(проверка 2 Risk Engine) и отказ order_check «market closed» — это штатные отказы.

Всё время здесь — время сервера. Дни недели: 0 = пн … 6 = вс.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

SESSIONS_FILE = "metatraider_sessions.json"
MAX_FILE_AGE_DAYS = 30
HISTORY_DAYS = 21
HISTORY_GAP_MERGE_MIN = 15
DAY_RU = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
_MQL_DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}

Interval = Tuple[int, int]          # [start, end) минут от начала суток, end <= 1440


def _hhmm(text: str) -> int:
    h, m = text.strip().split(":")
    v = int(h) * 60 + int(m)
    if not 0 <= v <= 1440:
        raise ValueError(f"время {text!r} вне суток")
    return v


def _mm(v: int) -> str:
    return "24:00" if v == 1440 else f"{v // 60:02d}:{v % 60:02d}"


def _minute_mask(intervals: Iterable[Interval]) -> List[bool]:
    mask = [False] * 1440
    for a, b in intervals:
        for m in range(max(0, a), min(1440, b)):
            mask[m] = True
    return mask


def _mask_to_intervals(mask: Sequence[bool]) -> List[Interval]:
    out: List[Interval] = []
    start = None
    for m, v in enumerate(mask):
        if v and start is None:
            start = m
        elif not v and start is not None:
            out.append((start, m))
            start = None
    if start is not None:
        out.append((start, 1440))
    return out


@dataclass
class SymbolSchedule:
    broker_symbol: str
    days: Dict[int, List[Interval]]                 # день недели -> интервалы
    source: str                                     # "script" | "history"

    def is_open(self, server_ts: int) -> bool:
        dt = datetime.fromtimestamp(int(server_ts), tz=timezone.utc)
        m = dt.hour * 60 + dt.minute
        return any(a <= m < b for a, b in self.days.get(dt.weekday(), []))

    def next_open(self, server_ts: int) -> Optional[int]:
        """Ближайшая минута открытия (server epoch) в пределах 8 суток, или None."""
        t = int(server_ts) - int(server_ts) % 60
        for _ in range(8 * 1440):
            t += 60
            if self.is_open(t):
                return t
        return None

    def describe(self) -> str:
        """«пн–чт 00:05–21:00, 22:05–24:00; пт 00:05–20:55; сб, вс закрыто»."""
        groups: List[Tuple[List[int], Tuple[Interval, ...]]] = []
        for d in range(7):
            key = tuple(self.days.get(d, []))
            if groups and groups[-1][1] == key and groups[-1][0][-1] == d - 1:
                groups[-1][0].append(d)
            else:
                groups.append(([d], key))
        parts = []
        for ds, iv in groups:
            if len(ds) == 1:
                name = DAY_RU[ds[0]]
            elif len(ds) == 2:
                name = f"{DAY_RU[ds[0]]}, {DAY_RU[ds[1]]}"
            else:
                name = f"{DAY_RU[ds[0]]}–{DAY_RU[ds[-1]]}"
            text = ", ".join(f"{_mm(a)}–{_mm(b)}" for a, b in iv) if iv else "закрыто"
            parts.append(f"{name} {text}")
        return "; ".join(parts)

    def shifted(self, delta_min: int) -> "SymbolSchedule":
        """То же расписание в другом часовом поясе (сдвиг на delta_min минут, с переносом через сутки)."""
        week = [False] * (7 * 1440)
        for d, ivs in self.days.items():
            for a, b in ivs:
                for m in range(a, b):
                    week[(d * 1440 + m + delta_min) % (7 * 1440)] = True
        days = {d: _mask_to_intervals(week[d * 1440:(d + 1) * 1440]) for d in range(7)}
        return SymbolSchedule(self.broker_symbol, {d: iv for d, iv in days.items() if iv}, self.source)

    def window_conflicts(self, window) -> List[Tuple[int, Interval]]:
        """Где окно из config открыто, а брокер не торгует (только по дням, когда брокер торгует)."""
        win = [window.contains(m) for m in range(1440)]
        out: List[Tuple[int, Interval]] = []
        for d in range(7):
            ivs = self.days.get(d, [])
            if not ivs:
                continue                    # выходной у брокера — ожидаемо, не конфликт
            open_mask = _minute_mask(ivs)
            bad = [win[m] and not open_mask[m] for m in range(1440)]
            for iv in _mask_to_intervals(bad):
                out.append((d, iv))
        return out


def describe_conflicts(conflicts: List[Tuple[int, Interval]]) -> str:
    by_iv: Dict[Interval, List[int]] = {}
    for d, iv in conflicts:
        by_iv.setdefault(iv, []).append(d)
    parts = []
    for iv, ds in sorted(by_iv.items(), key=lambda x: (x[1][0], x[0])):
        parts.append(f"{','.join(DAY_RU[d] for d in ds)} {_mm(iv[0])}–{_mm(iv[1])}")
    return "; ".join(parts)


@dataclass
class BrokerSessions:
    symbols: Dict[str, SymbolSchedule] = field(default_factory=dict)
    file_path: Optional[str] = None
    file_found: bool = False
    file_generated_gmt: Optional[datetime] = None
    file_age_days: Optional[float] = None
    file_error: Optional[str] = None

    @property
    def file_stale(self) -> bool:
        return self.file_age_days is not None and self.file_age_days > MAX_FILE_AGE_DAYS

    def get(self, broker_symbol: str) -> Optional[SymbolSchedule]:
        return self.symbols.get(broker_symbol)

    def is_open(self, broker_symbol: str, server_ts: Optional[int]) -> Optional[bool]:
        s = self.get(broker_symbol)
        if s is None or server_ts is None:
            return None
        return s.is_open(server_ts)

    def source_text(self, broker_symbol: str) -> str:
        s = self.get(broker_symbol)
        if s is None:
            return "нет данных"
        if s.source == "script":
            age = "" if self.file_age_days is None else f", файлу {self.file_age_days:.0f} дн."
            return f"скрипт{age}" + (" — УСТАРЕЛ (>30 дн.)" if self.file_stale else "")
        return "история M1 за 3 недели (±15 мин)"


# ---------------------------------------------------------------- источник 1: файл скрипта

def parse_script_file(text: str) -> Tuple[Dict[str, SymbolSchedule], Optional[datetime]]:
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("symbols"), dict):
        raise ValueError("нет секции symbols")
    generated = None
    g = data.get("generated_gmt")
    if isinstance(g, str) and g.strip():
        generated = datetime.strptime(g.strip().replace(".", "-"), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    out: Dict[str, SymbolSchedule] = {}
    for sym, days in data["symbols"].items():
        if not isinstance(days, dict):
            continue
        sched: Dict[int, List[Interval]] = {}
        for dname, ivs in days.items():
            d = _MQL_DAYS.get(str(dname).lower())
            if d is None:
                continue
            lst = []
            for pair in ivs or []:
                a, b = _hhmm(pair[0]), _hhmm(pair[1])
                if b == 0 and a > 0:
                    b = 1440
                if b > a:
                    lst.append((a, b))
            sched[d] = _mask_to_intervals(_minute_mask(lst))
        out[str(sym)] = SymbolSchedule(str(sym), sched, "script")
    return out, generated


# ---------------------------------------------------------------- источник 2: история M1

def from_history(broker_symbol: str, bar_times: Sequence[int],
                 gap_merge_min: int = HISTORY_GAP_MERGE_MIN, min_days: int = 5) -> Optional[SymbolSchedule]:
    """Расписание по временам открытия M1-баров (время сервера)."""
    if not bar_times:
        return None
    masks: Dict[int, List[bool]] = {}
    dates = set()
    for t in bar_times:
        dt = datetime.fromtimestamp(int(t), tz=timezone.utc)
        dates.add(dt.date())
        masks.setdefault(dt.weekday(), [False] * 1440)[dt.hour * 60 + dt.minute] = True
    if len(dates) < min_days:
        return None
    days: Dict[int, List[Interval]] = {}
    for d, mask in masks.items():
        ivs = _mask_to_intervals(mask)
        merged: List[Interval] = []
        for a, b in ivs:
            if merged and a - merged[-1][1] <= gap_merge_min:
                merged[-1] = (merged[-1][0], b)
            else:
                merged.append((a, b))
        if merged and merged[0][0] <= gap_merge_min:
            merged[0] = (0, merged[0][1])
        if merged and merged[-1][1] >= 1440 - gap_merge_min:
            merged[-1] = (merged[-1][0], 1440)
        days[d] = merged
    return SymbolSchedule(broker_symbol, days, "history")


# ---------------------------------------------------------------- загрузка

def default_file_path(data_path: Optional[str]) -> Optional[str]:
    if not data_path:
        return None
    return os.path.join(data_path, "MQL5", "Files", SESSIONS_FILE)


def load_broker_sessions(gw, broker_symbols: Iterable[str], file_path: Optional[str],
                         utc_now: float) -> BrokerSessions:
    res = BrokerSessions(file_path=file_path)
    script: Dict[str, SymbolSchedule] = {}
    if file_path:
        try:
            with open(file_path, encoding="utf-8-sig") as f:
                text = f.read()
            res.file_found = True
            script, gen = parse_script_file(text)
            res.file_generated_gmt = gen
            if gen is not None:
                res.file_age_days = max(0.0, (utc_now - gen.timestamp()) / 86400)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, IndexError, TypeError) as e:
            res.file_error = f"{type(e).__name__}: {e}"
    for sym in broker_symbols:
        if sym in script:
            res.symbols[sym] = script[sym]
            continue
        try:
            times = gw.m1_bar_times(sym, HISTORY_DAYS * 1440)
        except Exception:
            times = []
        sched = from_history(sym, times)
        if sched is not None:
            res.symbols[sym] = sched
    return res
