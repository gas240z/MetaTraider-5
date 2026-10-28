"""Проверки при старте: терминал, счёт, символы. Любая ошибка — бот не запускается.

Для каждого включённого символа:
- symbol_info найден;
- символ виден в Market Watch (бот сам его туда НЕ добавляет);
- торговля по символу разрешена полностью (trade_mode == FULL);
- point, volume_step, tick_size корректны.
Плюс: терминал подключён и разрешает торговлю, счёт разрешает торговлю
(включая экспертов), валюта счёта == account_currency, в режиме DEMO счёт демо.

В лог пишутся параметры каждого символа и время сервера со смещением от GMT.
"""
from __future__ import annotations

import time
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

from . import mt5const as C
from .config import Config
from .logger import JsonLogger
from .mt5_gateway import Gateway, gmt_offset_minutes
from .types import SymbolSpec


NETTING_WARNING = ("счёт с неттингом: по символу может быть только одна позиция, ручная сделка по тому же "
                   "символу сольётся с позицией бота. Рекомендуется счёт с хеджингом.")


class StartupError(RuntimeError):
    def __init__(self, failures: List[str]):
        super().__init__("; ".join(failures))
        self.failures = failures


def _fmt_ts(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def startup_checks(gw: Gateway, cfg: Config, log: JsonLogger,
                   utc_now: Callable[[], float] = time.time) -> Dict[str, SymbolSpec]:
    failures: List[str] = []

    term = gw.terminal_status()
    if not term.connected:
        failures.append("терминал не подключён к серверу брокера")
    if not term.trade_allowed:
        failures.append("в терминале выключена алготорговля (кнопка Algo Trading)")

    acc = gw.account()
    if acc is None:
        failures.append(f"account_info недоступен: {gw.last_error()}")
    else:
        if not acc.trade_allowed:
            failures.append("торговля по счёту запрещена брокером")
        if not acc.trade_expert:
            failures.append("торговля экспертами по счёту запрещена")
        if acc.currency.upper() != cfg.account_currency:
            failures.append(f"валюта счёта {acc.currency}, в конфиге {cfg.account_currency}")
        if cfg.mode == "DEMO" and acc.trade_mode != C.ACCOUNT_TRADE_MODE_DEMO:
            failures.append("mode: DEMO, но счёт не демо — запуск запрещён")
        if cfg.mode == "LIVE" and acc.trade_mode == C.ACCOUNT_TRADE_MODE_DEMO:
            log.log("event", level="WARNING", event="live_on_demo_account",
                    message="mode: LIVE на демо-счёте")
        log.log("startup_account", login=acc.login, currency=acc.currency, balance=acc.balance,
                equity=acc.equity, trade_mode=acc.trade_mode, mode=cfg.mode, margin_mode=acc.margin_mode,
                server=acc.server)
        if acc.margin_mode == C.ACCOUNT_MARGIN_MODE_RETAIL_NETTING:
            log.log("event", level="WARNING", event="netting_account", message=NETTING_WARNING)

    specs: Dict[str, SymbolSpec] = {}
    newest_tick: Optional[int] = None
    for name, sc in cfg.enabled_symbols().items():
        spec = gw.symbol_spec(name, sc.broker_symbol)
        if spec is None:
            failures.append(f"{name}: символ '{sc.broker_symbol}' не найден у брокера")
            continue
        problems = []
        if not spec.visible:
            problems.append("не виден в Market Watch (добавьте вручную)")
        if spec.trade_mode != C.SYMBOL_TRADE_MODE_FULL:
            problems.append(f"торговля не полностью разрешена (trade_mode={spec.trade_mode})")
        if spec.point <= 0 or spec.tick_size <= 0 or spec.volume_step <= 0 or spec.volume_min <= 0:
            problems.append("некорректные point/tick_size/volume_*")
        for p in problems:
            failures.append(f"{name} ({sc.broker_symbol}): {p}")

        tick = gw.tick(sc.broker_symbol)
        spread_pts = None
        if tick is not None:
            newest_tick = tick.time if newest_tick is None else max(newest_tick, tick.time)
            if spec.point > 0:
                spread_pts = round((tick.ask - tick.bid) / spec.point)
        log.log("startup_symbol", symbol=name, spec=asdict(spec), spread_points=spread_pts,
                config={"sl_buffer_points": sc.sl_buffer_points, "max_spread_points": sc.max_spread_points,
                        "deviation_points": sc.deviation_points, "session": sc.session.text,
                        "timeframe": sc.timeframe, "atr_mult": sc.atr_mult},
                sl_buffer_price=sc.sl_buffer_points * spec.point,
                max_spread_price=sc.max_spread_points * spec.point)
        if not problems:
            specs[name] = spec

    now = utc_now()
    if newest_tick is not None:
        off = gmt_offset_minutes(newest_tick, now)
        log.log("startup_server_time",
                last_tick_server_time=_fmt_ts(newest_tick),
                utc_now=_fmt_ts(int(now)),
                gmt_offset_minutes=off,
                gmt_offset=(None if off is None else f"GMT{'+' if off >= 0 else '-'}{abs(off) // 60:02d}:{abs(off) % 60:02d}"),
                note=("смещение не определено: последний тик старый (рынок закрыт?)" if off is None
                      else "сессии в конфиге заданы во времени сервера"))
    else:
        log.log("startup_server_time", gmt_offset_minutes=None,
                note="нет тиков ни по одному символу — смещение не определено")

    if failures:
        log.log("startup_failed", level="CRITICAL", failures=failures)
        raise StartupError(failures)
    log.log("startup_ok", symbols=sorted(specs))
    return specs
