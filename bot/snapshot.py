"""Данные для дашборда. Пишет бот, читает UI.

- state/snapshot.json — каждый цикл: статус, счёт, день, символы, позиции, сделки за день.
- state/candles/<SYM>.json — на новом баре: последние 300 свечей, RSI и маркеры сигналов.

Запись атомарная. В файлы не попадают секреты: только торговые данные.
Сбой записи не влияет на торговлю (вызывающий код ловит исключения).
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from . import mt5const as C
from .fsutil import atomic_write_json as _atomic_write_json
from .signal_engine import evaluate, rsi_series
from .types import Candle, Signal, SignalParams

SNAPSHOT_FILE = "snapshot.json"
CANDLES_DIR = "candles"
CHART_BARS = 300


def state_dir(state_file: str) -> str:
    return os.path.dirname(os.path.abspath(state_file))


def snapshot_path(state_file: str) -> str:
    return os.path.join(state_dir(state_file), SNAPSHOT_FILE)


def candles_path(state_file: str, symbol: str) -> str:
    return os.path.join(state_dir(state_file), CANDLES_DIR, f"{symbol}.json")


def atomic_write_json(path: str, data: Any) -> None:
    _atomic_write_json(path, data, prefix=".snap-")


def _iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def candles_payload(symbol: str, timeframe: str, candles: Sequence[Candle], params: SignalParams,
                    history_bars: int, limit: int = CHART_BARS) -> Dict[str, Any]:
    """Свечи, RSI и маркеры сигналов стратегии (тот же signal_engine) для графика."""
    rsis = rsi_series([c.close for c in candles], params.rsi_period)
    start = max(0, len(candles) - limit)
    markers = []
    for i in range(start, len(candles)):
        res = evaluate(candles[max(0, i - history_bars + 1): i + 1], params)
        if res.signal is not Signal.NONE:
            markers.append({"time": candles[i].time, "signal": res.signal.value,
                            "rsi": round(res.rsi, 2) if res.rsi is not None else None})
    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "updated_at": _iso(time.time()),
        "last_bar_time": candles[-1].time if candles else None,
        "candles": [{"time": c.time, "open": c.open, "high": c.high, "low": c.low, "close": c.close}
                    for c in candles[start:]],
        "rsi": [{"time": candles[i].time, "value": round(rsis[i], 2)}
                for i in range(start, len(candles)) if rsis[i] is not None],
        "markers": markers,
        "zones": {"buy": list(params.rsi_buy_zone), "sell": list(params.rsi_sell_zone)},
    }


def deal_row(d, name: str) -> Dict[str, Any]:
    entry = {C.DEAL_ENTRY_IN: "IN", C.DEAL_ENTRY_OUT: "OUT", C.DEAL_ENTRY_INOUT: "INOUT",
             C.DEAL_ENTRY_OUT_BY: "OUT_BY"}.get(d.entry, str(d.entry))
    reason = {C.DEAL_REASON_SL: "SL", C.DEAL_REASON_TP: "TP"}.get(d.reason, "")
    side = {0: "BUY", 1: "SELL"}.get(d.deal_type, "")
    return {"ticket": d.ticket, "position_id": d.position_id, "symbol": name, "time": d.time,
            "entry": entry, "side": side, "reason": reason, "volume": d.volume, "price": d.price,
            "profit": round(d.net, 2)}


def build_snapshot(*, cfg, state, views: Dict[str, Dict[str, Any]], account, positions: List[Any],
                   deals_today: List[Any], server_time: Optional[int], gmt_offset: Optional[int],
                   bot_status: str, now: float) -> Dict[str, Any]:
    broker_to_name = {s.broker_symbol: n for n, s in cfg.symbols.items()}
    day = state.global_.day
    realized = round(sum(d.net for d in deals_today), 2)
    floating = round(sum(p.profit for p in positions), 2)
    unknown_risk = any(p.risk_usd is None for p in positions)
    open_risk = round(sum(p.risk_usd or 0.0 for p in positions), 2)
    loss_today = max(0.0, -realized)
    limit = cfg.risk.daily_loss_limit_usd
    day_loss = max(0.0, -(realized + floating))

    symbols = []
    for name, sc in cfg.symbols.items():
        v = views.get(name, {})
        ss = state.symbols.get(name)
        if not sc.enabled:
            status = "disabled"
        elif day and ss is not None and ss.spread_blocked_day == day:
            status = "spread_blocked"
        elif v.get("issue"):
            status = "no_data"
        elif v.get("market_open") is False:
            status = "market_closed"            # по расписанию брокера
        else:
            status = "active"
        last_signal = v.get("last_signal")
        if last_signal is None and ss is not None and ss.last_signal_bar_time:
            last_signal = {"direction": ss.last_signal_dir, "bar_time": ss.last_signal_bar_time}
        symbols.append({
            "symbol": name, "broker_symbol": sc.broker_symbol, "enabled": sc.enabled,
            "timeframe": sc.timeframe, "session": sc.session.text,
            "rsi": v.get("rsi"), "zone": v.get("zone"), "bar_time": v.get("bar_time"),
            "spread": v.get("spread"), "max_spread": sc.max_spread_points,
            "status": status, "issue": v.get("issue"),
            "trades_today": ss.trades_today if ss else 0, "max_trades_today": sc.max_trades_per_day,
            "last_signal": last_signal, "last_risk": v.get("last_risk"),
            "quote": v.get("quote"), "forming": v.get("forming"),       # только для отображения
        })

    acc = None
    if account is not None:
        acc = {"login": account.login, "currency": account.currency, "balance": round(account.balance, 2),
               "equity": round(account.equity, 2), "margin_free": round(account.margin_free, 2),
               "type": {C.ACCOUNT_TRADE_MODE_DEMO: "DEMO", C.ACCOUNT_TRADE_MODE_CONTEST: "CONTEST",
                        C.ACCOUNT_TRADE_MODE_REAL: "REAL"}.get(account.trade_mode, str(account.trade_mode))}

    ks = state.global_.kill_switch
    return {
        "written_at": _iso(now), "written_ts": now, "pid": os.getpid(),
        "mode": cfg.mode, "live_enabled": cfg.live_enabled,
        "bot_status": bot_status,
        "paused": state.global_.paused,
        "kill_switch": {"active": ks.active, "reason": ks.reason, "at": ks.at,
                        "positions_closed": ks.positions_closed},
        "last_command_id": state.global_.last_command_id,
        "server_time": server_time, "gmt_offset_minutes": gmt_offset,
        "account": acc,
        "day": {
            "date": day, "realized": realized, "floating": floating, "pnl": round(realized + floating, 2),
            "loss": round(day_loss, 2), "limit": limit,
            "loss_pct": round(min(100.0, 100.0 * day_loss / limit), 1),
            "budget_used": round(loss_today + open_risk, 2),
            "budget_pct": round(min(100.0, 100.0 * (loss_today + open_risk) / limit), 1),
            "open_risk": open_risk, "open_risk_unknown": unknown_risk,
            "blocked": state.global_.daily_loss_blocked_day == day if day else False,
        },
        "consecutive_sl": state.global_.consecutive_sl,
        "max_consecutive_sl": cfg.kill_switch.max_consecutive_sl,
        "trades_today": state.global_.trades_today,
        "max_trades_today": cfg.risk.max_trades_per_day,
        "symbols": symbols,
        "positions": [{
            "ticket": p.ticket, "symbol": broker_to_name.get(p.symbol, p.symbol), "broker_symbol": p.symbol,
            "direction": p.direction.value, "volume": p.volume, "price_open": p.price_open,
            "sl": p.sl, "tp": p.tp, "profit": round(p.profit, 2),
            "risk_usd": None if p.risk_usd is None else round(p.risk_usd, 2), "time": p.time,
        } for p in positions],
        "trades": [deal_row(d, broker_to_name.get(d.symbol, d.symbol)) for d in deals_today],
    }
