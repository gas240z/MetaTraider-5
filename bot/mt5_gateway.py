"""Шлюз к терминалу MetaTrader 5.

Единственный модуль, который импортирует пакет MetaTrader5. Остальной код
работает с протоколом Gateway, поэтому тестируется с FakeGateway без терминала.
Свечи запрашиваются с позиции 1: незакрытая свеча (индекс 0) никогда не
попадает в движок сигналов.
"""
from __future__ import annotations

import math
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Protocol, Tuple

from . import mt5const as C
from .types import (AccountInfo, BrokerResult, Candle, DealInfo, PositionInfo, Signal,
                    SymbolSpec, TerminalStatus, TickInfo)


class Gateway(Protocol):
    def terminal_status(self) -> TerminalStatus: ...
    def account(self) -> Optional[AccountInfo]: ...
    def symbol_spec(self, name: str, broker_symbol: str) -> Optional[SymbolSpec]: ...
    def tick(self, broker_symbol: str) -> Optional[TickInfo]: ...
    def closed_candles(self, broker_symbol: str, timeframe: str, count: int) -> List[Candle]: ...
    def closed_rates(self, broker_symbol: str, timeframe: str, count: int) -> List[Tuple[Candle, int]]: ...
    def positions(self, magic: int) -> List[PositionInfo]: ...
    def positions_or_unknown(self, magic: int) -> Optional[List[PositionInfo]]: ...
    def deals(self, from_server_ts: int, magic: int) -> List[DealInfo]: ...
    def calc_profit(self, direction: Signal, broker_symbol: str, volume: float,
                    price_open: float, price_close: float) -> Optional[float]: ...
    def calc_margin(self, direction: Signal, broker_symbol: str, volume: float,
                    price: float) -> Optional[float]: ...
    def order_check(self, request: Dict[str, Any]) -> BrokerResult: ...
    def order_send(self, request: Dict[str, Any]) -> BrokerResult: ...
    def last_error(self) -> str: ...
    def terminal_data_path(self) -> Optional[str]: ...
    def m1_bar_times(self, broker_symbol: str, count: int) -> List[int]: ...
    # только для дашборда (в торговых решениях не используются)
    def forming_candle(self, broker_symbol: str, timeframe: str) -> Optional[Candle]: ...
    def price_change_pct(self, broker_symbol: str, bid: float) -> Optional[float]: ...


def order_type(direction: Signal) -> int:
    return C.ORDER_TYPE_BUY if direction is Signal.BUY else C.ORDER_TYPE_SELL


def server_day(server_ts: int) -> str:
    """Дата сервера: MT5 отдаёт время сервера как epoch, поэтому берём UTC-дату."""
    return datetime.fromtimestamp(int(server_ts), tz=timezone.utc).strftime("%Y-%m-%d")


def server_day_start(server_ts: int) -> int:
    return int(server_ts) - int(server_ts) % 86400


def minute_of_day(server_ts: int) -> int:
    return (int(server_ts) % 86400) // 60


def gmt_offset_minutes(tick_server_ts: int, utc_now: float, max_tick_age_sec: float = 600) -> Optional[int]:
    """Смещение сервера от GMT, округлённое до 30 минут. None, если тик старый.

    Если тик свежий, tick_server_ts ~= utc_now + offset.
    """
    diff = tick_server_ts - utc_now
    rounded = int(round(diff / 1800.0)) * 30
    if abs(diff - rounded * 60) > max_tick_age_sec:
        return None
    if not -12 * 60 <= rounded <= 14 * 60:      # реальные часовые пояса: от GMT-12 до GMT+14
        return None
    return rounded


class MT5Gateway:  # pragma: no cover - требует Windows и терминал MT5
    TIMEFRAMES = ("M1", "M5", "M15", "M30", "H1", "H4", "D1")

    def __init__(self) -> None:
        import MetaTrader5 as mt5  # type: ignore
        self.mt5 = mt5
        self._tick_seen: Dict[str, Tuple[int, float]] = {}  # sym -> (time_msc, monotonic)

    # ------------------------------------------------------------ connection
    def connect(self) -> bool:
        kwargs: Dict[str, Any] = {}
        if os.environ.get("MT5_PATH"):
            kwargs["path"] = os.environ["MT5_PATH"]
        if os.environ.get("MT5_LOGIN"):
            kwargs["login"] = int(os.environ["MT5_LOGIN"])
            kwargs["password"] = os.environ.get("MT5_PASSWORD", "")
            kwargs["server"] = os.environ.get("MT5_SERVER", "")
        return bool(self.mt5.initialize(**kwargs))

    def shutdown(self) -> None:
        self.mt5.shutdown()

    def last_error(self) -> str:
        try:
            code, desc = self.mt5.last_error()
            return f"{code}: {desc}"
        except Exception as e:
            return str(e)

    # ------------------------------------------------------------ info
    def terminal_status(self) -> TerminalStatus:
        ti = self.mt5.terminal_info()
        if ti is None:
            return TerminalStatus(False, False)
        return TerminalStatus(bool(ti.connected), bool(ti.trade_allowed))

    def account(self) -> Optional[AccountInfo]:
        a = self.mt5.account_info()
        if a is None:
            return None
        return AccountInfo(int(a.login), str(a.currency), float(a.balance), float(a.equity),
                           float(a.margin_free), bool(a.trade_allowed), bool(a.trade_expert),
                           int(a.trade_mode), int(getattr(a, "margin_mode", C.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING)),
                           str(getattr(a, "server", "")))

    def terminal_data_path(self) -> Optional[str]:
        ti = self.mt5.terminal_info()
        return None if ti is None else str(ti.data_path)

    def m1_bar_times(self, broker_symbol: str, count: int) -> List[int]:
        """Время открытия M1-баров (время сервера) — для расписания сессий по истории."""
        rates = self.mt5.copy_rates_from_pos(broker_symbol, self.mt5.TIMEFRAME_M1, 0, int(count))
        if rates is None:
            return []
        return [int(r["time"]) for r in rates]

    def forming_candle(self, broker_symbol: str, timeframe: str) -> Optional[Candle]:
        """Текущая НЕзакрытая свеча (индекс 0) — только для графика в дашборде."""
        tf = getattr(self.mt5, f"TIMEFRAME_{timeframe}")
        rates = self.mt5.copy_rates_from_pos(broker_symbol, tf, 0, 1)
        if rates is None or len(rates) == 0:
            return None
        r = rates[-1]
        return Candle(int(r["time"]), float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]))

    def price_change_pct(self, broker_symbol: str, bid: float) -> Optional[float]:
        """Изменение за день в %, как колонка «Дневн.» в MT5 (SYMBOL_PRICE_CHANGE).

        Если терминал это поле не отдаёт — от закрытия прошлой дневной свечи."""
        s = self.mt5.symbol_info(broker_symbol)
        v = getattr(s, "price_change", None) if s is not None else None
        if v is not None:
            return float(v)
        d1 = self.closed_candles(broker_symbol, "D1", 1)
        if not d1 or d1[-1].close == 0:
            return None
        return (bid - d1[-1].close) / d1[-1].close * 100.0

    def symbol_spec(self, name: str, broker_symbol: str) -> Optional[SymbolSpec]:
        s = self.mt5.symbol_info(broker_symbol)
        if s is None:
            return None
        return SymbolSpec(
            name=name, broker_symbol=broker_symbol, point=float(s.point), digits=int(s.digits),
            tick_size=float(s.trade_tick_size), tick_value=float(s.trade_tick_value),
            contract_size=float(s.trade_contract_size), volume_min=float(s.volume_min),
            volume_step=float(s.volume_step), volume_max=float(s.volume_max),
            stops_level=int(s.trade_stops_level), freeze_level=int(s.trade_freeze_level),
            currency_profit=str(s.currency_profit), currency_margin=str(s.currency_margin),
            trade_mode=int(s.trade_mode), filling_mode=int(s.filling_mode), visible=bool(s.visible),
        )

    def tick(self, broker_symbol: str) -> Optional[TickInfo]:
        t = self.mt5.symbol_info_tick(broker_symbol)
        if t is None:
            return None
        now = time.monotonic()
        msc = int(t.time_msc)
        prev = self._tick_seen.get(broker_symbol)
        if prev is None:
            # Первое наблюдение: возраст неизвестен -> считаем тик несвежим,
            # пока не увидим новый тик.
            self._tick_seen[broker_symbol] = (msc, math.inf)
            age = math.inf
        elif prev[0] != msc:
            self._tick_seen[broker_symbol] = (msc, now)
            age = 0.0
        else:
            age = math.inf if prev[1] == math.inf else now - prev[1]
        return TickInfo(float(t.bid), float(t.ask), int(t.time), age)

    def closed_candles(self, broker_symbol: str, timeframe: str, count: int) -> List[Candle]:
        tf = getattr(self.mt5, f"TIMEFRAME_{timeframe}")
        rates = self.mt5.copy_rates_from_pos(broker_symbol, tf, 1, int(count))  # с 1: только закрытые
        if rates is None:
            return []
        return [Candle(int(r["time"]), float(r["open"]), float(r["high"]), float(r["low"]),
                       float(r["close"])) for r in rates]

    def closed_rates(self, broker_symbol: str, timeframe: str, count: int) -> List[Tuple[Candle, int]]:
        """Закрытые свечи + спред бара в пунктах (для бэктеста)."""
        tf = getattr(self.mt5, f"TIMEFRAME_{timeframe}")
        rates = self.mt5.copy_rates_from_pos(broker_symbol, tf, 1, int(count))
        if rates is None:
            return []
        return [(Candle(int(r["time"]), float(r["open"]), float(r["high"]), float(r["low"]),
                        float(r["close"])), int(r["spread"])) for r in rates]

    def positions(self, magic: int) -> List[PositionInfo]:
        ps = self.mt5.positions_get()
        out: List[PositionInfo] = []
        for p in ps or ():
            if int(p.magic) != magic:
                continue
            out.append(PositionInfo(
                ticket=int(p.ticket), symbol=str(p.symbol),
                direction=Signal.BUY if int(p.type) == C.POSITION_TYPE_BUY else Signal.SELL,
                volume=float(p.volume), price_open=float(p.price_open), sl=float(p.sl), tp=float(p.tp),
                profit=float(p.profit), magic=int(p.magic), comment=str(p.comment), time=int(p.time),
            ))
        return out

    def positions_or_unknown(self, magic: int) -> Optional[List[PositionInfo]]:  # kill-switch: None — неизвестно, [] — нет
        ps = self.mt5.positions_get()
        if ps is None:
            return None
        if not any(int(p.magic) == magic for p in ps):
            return []
        return self.positions(magic) or None   # повторный запрос пуст при живых позициях -> неизвестно

    def deals(self, from_server_ts: int, magic: int) -> List[DealInfo]:
        # Время сделок — время сервера. Берём окно с запасом и фильтруем по deal.time.
        frm = datetime.fromtimestamp(from_server_ts - 86400, tz=timezone.utc)
        to = datetime.now(tz=timezone.utc) + timedelta(days=2)
        ds = self.mt5.history_deals_get(frm, to)
        out: List[DealInfo] = []
        for d in ds or ():
            if int(d.magic) != magic or int(d.time) < from_server_ts:
                continue
            out.append(DealInfo(
                ticket=int(d.ticket), position_id=int(d.position_id), symbol=str(d.symbol),
                time=int(d.time), entry=int(d.entry), reason=int(d.reason), volume=float(d.volume),
                price=float(d.price), profit=float(d.profit),
                commission=float(d.commission) + float(getattr(d, "fee", 0.0)),
                swap=float(d.swap), magic=int(d.magic), comment=str(d.comment), deal_type=int(d.type),
            ))
        out.sort(key=lambda x: x.ticket)
        return out

    # ------------------------------------------------------------ calc / trade
    def calc_profit(self, direction: Signal, broker_symbol: str, volume: float,
                    price_open: float, price_close: float) -> Optional[float]:
        v = self.mt5.order_calc_profit(order_type(direction), broker_symbol, volume, price_open, price_close)
        return None if v is None else float(v)

    def calc_margin(self, direction: Signal, broker_symbol: str, volume: float,
                    price: float) -> Optional[float]:
        v = self.mt5.order_calc_margin(order_type(direction), broker_symbol, volume, price)
        return None if v is None else float(v)

    def order_check(self, request: Dict[str, Any]) -> BrokerResult:
        r = self.mt5.order_check(request)
        if r is None:
            return BrokerResult(-1, f"order_check None: {self.last_error()}")
        return BrokerResult(int(r.retcode), str(r.comment))

    def order_send(self, request: Dict[str, Any]) -> BrokerResult:
        r = self.mt5.order_send(request)
        if r is None:
            return BrokerResult(-1, f"order_send None: {self.last_error()}")
        return BrokerResult(int(r.retcode), str(r.comment), int(r.order), int(r.deal),
                            float(r.price), float(r.volume))
