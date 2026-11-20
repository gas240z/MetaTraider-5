"""Пауза после стопа: после закрытия по SL новый вход по ТОМУ ЖЕ символу запрещён N часов.

Параметр конфига: risk.reentry_cooldown_hours (нет параметра или 0 — правило выключено,
бот работает как раньше и ничего нового в state.json не пишет).

- Время стопа берётся из сделок, которые бот и так читает в цикле (DealInfo, причина SL);
  новых обращений к терминалу нет.
- Хранится в state.json: global.last_sl = {символ: время сервера последнего SL}, поэтому
  пауза переживает перезапуск бота.
- Проверяет Risk Engine в проверке limits (код отказа reentry_cooldown).
- Пауза только по символу: стоп по XAUUSD не мешает XAGUSD и другим символам.
- Закрытие по TP, вручную или kill-switch паузу не включает.
"""
from __future__ import annotations

from typing import Dict, Iterable, Mapping, Optional

from . import mt5const as C
from . import timefmt

KEEP_SEC = 7 * 86400          # старше недели — удаляется из state


def hours(cfg) -> float:
    try:
        return float(getattr(cfg.risk, "reentry_cooldown_hours", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def enabled(cfg) -> bool:
    return hours(cfg) > 0


def _table(state) -> Dict[str, int]:
    raw = getattr(state.global_, "last_sl", None)
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        try:
            out[str(k)] = int(v)
        except (TypeError, ValueError):
            continue                                 # повреждённая запись — пропускаем
    return out


def record(closed: Iterable, state, cfg, broker_to_name: Mapping[str, str]) -> None:
    """Запомнить время последнего SL по каждому символу. При выключенном правиле — ничего."""
    if not enabled(cfg):
        return
    table = _table(state)
    changed = False
    for d in closed:
        if getattr(d, "reason", None) != C.DEAL_REASON_SL:
            continue
        name = broker_to_name.get(d.symbol, d.symbol)
        t = int(d.time)
        if t > table.get(name, 0):
            table[name] = t
            changed = True
    if changed:
        newest = max(table.values())
        state.global_.last_sl = {k: v for k, v in table.items() if newest - v <= KEEP_SEC}


def blocked(state, cfg, symbol: str, server_now: Optional[int]) -> Optional[str]:
    """Текст причины отказа, если вход по символу ещё на паузе; иначе None."""
    h = hours(cfg)
    if h <= 0 or server_now is None:
        return None
    t = _table(state).get(symbol)
    if not t:
        return None
    until = t + int(round(h * 3600))
    if server_now >= until:
        return None
    return (f"пауза после стопа: SL по {symbol} в {timefmt.both_from_server(t)}, "
            f"новый вход не раньше {timefmt.both_from_server(until)} ({h:g} ч)")
