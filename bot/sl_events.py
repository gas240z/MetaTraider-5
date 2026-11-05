"""Серия стопов по стоп-СОБЫТИЯМ: стопы одной группы корреляции в окне времени = одно событие.

Включается параметром kill_switch.sl_cluster_enabled (по умолчанию выключено — тогда бот
вызывает прежнюю risk_engine.update_stop_streak и ведёт себя побайтно как раньше).

Правило:
1. Стоп = закрытие сделки бота по SL (deal.reason == DEAL_REASON_SL), как и раньше.
2. «Группа» символа — его группа из correlation_groups (us_indices, metals); символ вне групп —
   отдельная группа из одного символа.
3. Стоп присоединяется к текущему событию своей группы, если время его закрытия отличается
   от предыдущего стопа ТОЙ ЖЕ группы не больше чем на sl_cluster_window_min минут (включительно).
   Иначе — новое событие: consecutive_sl += 1. Стопы разных групп — всегда разные события.
4. Любое закрытие не по SL обнуляет consecutive_sl (как раньше) и забывает события групп.
   Если consecutive_sl уже 0 (например, после cli unlock), память событий тоже считается сброшенной.
5. Обработка идёт по сделкам в порядке ticket и опирается только на время сделок (время сервера),
   поэтому работа в реальном времени и догрузка истории после перезапуска дают одинаковый результат.
   Память событий хранится в state.json (необязательное поле global.sl_events).

Порог kill-switch не меняется: stop_streak_exceeded() сравнивает consecutive_sl с max_consecutive_sl.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from . import mt5const as C
from .types import DealInfo

CLOSE_ENTRIES = (C.DEAL_ENTRY_OUT, C.DEAL_ENTRY_OUT_BY, C.DEAL_ENTRY_INOUT)


def enabled(cfg) -> bool:
    return bool(getattr(cfg.kill_switch, "sl_cluster_enabled", False))


def group_key(cfg, broker_symbol: str) -> str:
    """Имя группы корреляции символа или «symbol:<имя>» для символа вне групп."""
    name = next((n for n, s in cfg.symbols.items() if s.broker_symbol == broker_symbol), broker_symbol)
    groups = cfg.groups_of(name)
    return groups[0].name if groups else f"symbol:{name}"


def _name(cfg, broker_symbol: str) -> str:
    return next((n for n, s in cfg.symbols.items() if s.broker_symbol == broker_symbol), broker_symbol)


def update_stop_streak(deals: List[DealInfo], state, cfg, log=None,
                       notify: Optional[Callable[..., None]] = None) -> List[DealInfo]:
    """То же, что risk_engine.update_stop_streak, но серия считается по стоп-событиям.

    Как и прежняя функция: обрабатывает только сделки с ticket > last_deal_ticket, сдвигает
    last_deal_ticket и возвращает закрывающие сделки (для уведомлений trade_closed).
    """
    g = state.global_
    window = float(getattr(cfg.kill_switch, "sl_cluster_window_min", 60)) * 60
    mem: Dict[str, Dict[str, Any]] = dict(g.sl_events or {}) if g.consecutive_sl > 0 else {}
    # повреждённые записи (ручная правка state.json) отбрасываем — такой стоп считается новым событием
    mem = {k: v for k, v in mem.items() if isinstance(v, dict) and isinstance(v.get("last_time"), int)
           and isinstance(v.get("count"), int) and isinstance(v.get("event_no"), int)}
    closed: List[DealInfo] = []
    grown: Dict[str, Dict[str, Any]] = {}
    for d in sorted(deals, key=lambda x: x.ticket):
        if d.ticket <= g.last_deal_ticket:
            continue
        g.last_deal_ticket = d.ticket
        if d.entry not in CLOSE_ENTRIES:
            continue
        closed.append(d)
        if d.reason != C.DEAL_REASON_SL:
            g.consecutive_sl = 0
            mem = {}
            continue
        key = group_key(cfg, d.symbol)
        ev = mem.get(key)
        if ev is not None and abs(int(d.time) - int(ev["last_time"])) <= window:
            ev = dict(ev, last_time=int(d.time), count=int(ev["count"]) + 1,
                      symbols=sorted(set(ev["symbols"]) | {_name(cfg, d.symbol)}),
                      tickets=list(ev["tickets"]) + [d.position_id])
            mem[key] = ev
            grown[key] = ev
        else:
            g.consecutive_sl += 1
            mem[key] = {"first_time": int(d.time), "last_time": int(d.time), "count": 1,
                        "symbols": [_name(cfg, d.symbol)], "tickets": [d.position_id],
                        "event_no": g.consecutive_sl, "notified": False}
    g.sl_events = mem
    for key, ev in grown.items():
        cur = mem.get(key)
        same = cur is not None and cur.get("first_time") == ev.get("first_time")
        try:   # событие могло уже закончиться в этой же пачке (TP-сброс или новое событие группы)
            _report_cluster(key, cur if same else ev, state, cfg, log, notify)
        except Exception:
            pass
    return closed


def _report_cluster(key: str, ev: Dict[str, Any], state, cfg, log, notify) -> None:
    """Лог на каждое присоединение; одно сообщение в Telegram на событие (с ограничением частоты)."""
    n_max = cfg.kill_switch.max_consecutive_sl
    group = key.split(":", 1)[1] if key.startswith("symbol:") else key
    text = (f"стопы по группе {group} ({ev['count']} шт.) считаются одним событием, "
            f"серия: {ev['event_no']} из {n_max}")
    try:
        if log is not None:
            log.log("event", level="WARNING", event="sl_cluster", group=group, count=ev["count"],
                    symbols=ev["symbols"], tickets=ev["tickets"], event_no=ev["event_no"],
                    consecutive_sl=state.global_.consecutive_sl, first_time=ev["first_time"],
                    last_time=ev["last_time"])
    except Exception:
        pass
    if notify is None or ev.get("notified"):
        return
    ev["notified"] = True
    try:
        notify("sl_cluster", {"reason": text, "symbols": ", ".join(ev["symbols"])},
               throttle_key=f"sl_cluster:{group}:{ev['first_time']}")
    except Exception:
        pass
