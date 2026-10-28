"""Общие типы и интерфейсы между модулями.

Все структуры неизменяемые (frozen dataclass), чтобы модули не могли
случайно менять данные друг друга.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Dict, Optional, Tuple


class Signal(str, Enum):
    NONE = "NONE"
    BUY = "BUY"
    SELL = "SELL"


class SignalReason(str, Enum):
    SIGNAL_BUY = "SIGNAL_BUY"
    SIGNAL_SELL = "SIGNAL_SELL"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"
    INVALID_DATA = "INVALID_DATA"
    ZERO_RANGE = "ZERO_RANGE"
    RSI_OUT_OF_ZONE = "RSI_OUT_OF_ZONE"
    NOT_BULLISH_PINBAR = "NOT_BULLISH_PINBAR"
    NOT_BEARISH_PINBAR = "NOT_BEARISH_PINBAR"
    RANGE_BELOW_ATR = "RANGE_BELOW_ATR"


@dataclass(frozen=True)
class Candle:
    """Закрытая свеча. time — время открытия бара (epoch, время сервера)."""

    time: int
    open: float
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class SignalParams:
    """Параметры движка сигналов для одного символа."""

    point: float                                   # symbol_info.point
    rsi_period: int = 14
    rsi_buy_zone: Tuple[float, float] = (20.0, 30.0)   # включительно
    rsi_sell_zone: Tuple[float, float] = (70.0, 80.0)  # включительно
    atr_period: int = 14
    wick_min_ratio: float = 0.66
    atr_mult: float = 1.0
    atr_filter: bool = True      # False — ATR не считается и не участвует в решении


@dataclass(frozen=True)
class PinbarInfo:
    """Пропорции свечи (в пунктах символа) и результат каждого условия pinbar."""

    range_pts: int
    body_pts: int
    upper_wick_pts: int
    lower_wick_pts: int
    upper_wick_ratio: float
    lower_wick_ratio: float
    bull_wick_ok: bool      # нижняя тень >= wick_min_ratio * диапазон
    bull_body_ok: bool      # тело целиком в верхней трети (граница включительно)
    bear_wick_ok: bool      # верхняя тень >= wick_min_ratio * диапазон
    bear_body_ok: bool      # тело целиком в нижней трети (граница включительно)

    @property
    def zero_range(self) -> bool:
        return self.range_pts <= 0

    @property
    def bullish(self) -> bool:
        return not self.zero_range and self.bull_wick_ok and self.bull_body_ok

    @property
    def bearish(self) -> bool:
        return not self.zero_range and self.bear_wick_ok and self.bear_body_ok


@dataclass(frozen=True)
class SignalResult:
    signal: Signal
    reason: SignalReason
    detail: str
    bar_time: Optional[int] = None
    rsi: Optional[float] = None
    rsi_zone: Optional[str] = None          # "BUY" | "SELL" | None
    atr: Optional[float] = None             # в цене
    range_ok: Optional[bool] = None         # диапазон >= atr_mult * ATR
    candle: Optional[Candle] = None
    pinbar: Optional[PinbarInfo] = None
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """Плоский словарь для JSON-лога."""
        d = asdict(self)
        d["signal"] = self.signal.value
        d["reason"] = self.reason.value
        if self.pinbar is not None:
            d["pinbar"]["bullish"] = self.pinbar.bullish
            d["pinbar"]["bearish"] = self.pinbar.bearish
        return d


# ======================================================================
# Модуль 2: данные терминала, sizing, решения Risk Engine, исполнение
# ======================================================================

@dataclass(frozen=True)
class SymbolSpec:
    """Свойства символа из symbol_info (свежие на момент запроса)."""

    name: str                 # логическое имя из конфига (EURUSD, SP500, ...)
    broker_symbol: str        # имя у брокера (US500, ...)
    point: float
    digits: int
    tick_size: float
    tick_value: float         # в валюте счёта за 1 тик на 1 лот
    contract_size: float
    volume_min: float
    volume_step: float
    volume_max: float
    stops_level: int          # в пунктах
    freeze_level: int         # в пунктах
    currency_profit: str
    currency_margin: str
    trade_mode: int
    filling_mode: int         # битовая маска SYMBOL_FILLING_*
    visible: bool


@dataclass(frozen=True)
class TickInfo:
    bid: float
    ask: float
    time: int                 # epoch времени сервера (как отдаёт MT5)
    age_sec: float            # сколько секунд назад пришёл последний новый тик


def tick_server_now(tick: Optional[TickInfo]) -> Optional[int]:
    """Оценка текущего времени сервера: время последнего тика + его возраст."""
    if tick is None:
        return None
    age = tick.age_sec
    if age != age or age == float("inf"):   # NaN / неизвестный возраст
        return int(tick.time)
    return int(tick.time + age)


@dataclass(frozen=True)
class AccountInfo:
    login: int
    currency: str
    balance: float
    equity: float
    margin_free: float
    trade_allowed: bool
    trade_expert: bool
    trade_mode: int           # 0 demo, 1 contest, 2 real
    margin_mode: int = 2      # 0 неттинг, 1 биржевой, 2 хеджинг
    server: str = ""


@dataclass(frozen=True)
class TerminalStatus:
    connected: bool
    trade_allowed: bool


@dataclass(frozen=True)
class PositionInfo:
    ticket: int
    symbol: str               # broker_symbol
    direction: Signal         # BUY / SELL
    volume: float
    price_open: float
    sl: float
    tp: float
    profit: float
    magic: int
    comment: str
    time: int
    risk_usd: Optional[float] = None   # убыток при срабатывании SL (заполняет snapshot)


@dataclass(frozen=True)
class DealInfo:
    ticket: int
    position_id: int
    symbol: str
    time: int
    entry: int                # 0 IN, 1 OUT, 2 INOUT, 3 OUT_BY
    reason: int               # 4 SL, 5 TP, ...
    volume: float
    price: float
    profit: float
    commission: float
    swap: float
    magic: int
    comment: str
    deal_type: int = -1       # 0 BUY, 1 SELL (DEAL_TYPE_*)

    @property
    def net(self) -> float:
        return self.profit + self.commission + self.swap


@dataclass(frozen=True)
class SizingResult:
    ok: bool
    volume: float = 0.0
    risk_usd: float = 0.0
    loss_per_lot: float = 0.0
    method: str = ""          # "tick_value" | "order_calc_profit"
    reason: str = ""
    code: str = ""            # машинный код отказа: min_lot_risk, ...


@dataclass(frozen=True)
class MarketSnapshot:
    """Всё, что Risk Engine знает о рынке и счёте в момент решения."""

    symbol: str
    spec: Optional[SymbolSpec]
    tick: Optional[TickInfo]
    terminal: TerminalStatus
    account: Optional[AccountInfo]
    positions: Tuple[PositionInfo, ...]       # все позиции бота (по magic), все символы
    realized_pnl_today: float                 # закрытые сделки бота за день сервера
    terminal_keys: Tuple[str, ...] = ()       # ключи из comment позиций и сделок бота за день
    # входы бота за день по истории терминала: (broker_symbol, направление, время сервера)
    entries_today: Tuple[Tuple[str, str, int], ...] = ()
    market_open: Optional[bool] = None        # по расписанию брокера; None — расписание неизвестно
    market_note: str = ""
    cycle_now: Optional[int] = None           # одно время сервера на весь цикл
    soft_pause: str = ""                      # причина мягкой паузы (например, после обрыва связи)

    @property
    def server_now(self) -> Optional[int]:
        if self.cycle_now is not None:
            return self.cycle_now
        return tick_server_now(self.tick)

    def trades_today(self, broker_symbol: Optional[str] = None) -> int:
        """Сколько входов бот сделал за день сервера (по истории терминала)."""
        return sum(1 for s, _, _ in self.entries_today if broker_symbol is None or s == broker_symbol)

    @property
    def floating_pnl(self) -> float:
        return sum(p.profit for p in self.positions)


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    detail: str = ""
    values: Dict[str, Any] = field(default_factory=dict)
    skipped: bool = False     # проверка не выполнялась, т.к. раньше была неудача
    code: str = ""            # машинный код отказа (market_closed, spread, min_lot_risk, ...)

    @property
    def status(self) -> str:
        return "skip" if self.skipped else ("pass" if self.ok else "fail")


@dataclass(frozen=True)
class OrderPlan:
    symbol: str               # логическое
    broker_symbol: str
    direction: Signal
    volume: float
    price: float
    sl: float
    tp: float
    deviation: int
    magic: int
    key: str                  # идемпотентный ключ, он же comment
    filling: int
    risk_usd: float

    def to_request(self, action_deal: int, type_buy: int, type_sell: int, time_gtc: int) -> Dict[str, Any]:
        return {
            "action": action_deal,
            "symbol": self.broker_symbol,
            "volume": self.volume,
            "type": type_buy if self.direction is Signal.BUY else type_sell,
            "price": self.price,
            "sl": self.sl,
            "tp": self.tp,
            "deviation": self.deviation,
            "magic": self.magic,
            "comment": self.key,
            "type_time": time_gtc,
            "type_filling": self.filling,
        }


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    symbol: str
    signal: Signal
    key: str
    checks: Tuple[CheckResult, ...]
    failed_check: Optional[str] = None
    reason: str = ""
    plan: Optional[OrderPlan] = None
    sizing: Optional[SizingResult] = None
    actions: Tuple[str, ...] = ()              # BLOCK_DAY_LOSS и т.п. — применяет вызывающий
    reason_code: str = ""                      # код отказа для отчётов (report)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["signal"] = self.signal.value
        for c, src in zip(d["checks"], self.checks):
            c["status"] = src.status
        if self.plan is not None:
            d["plan"]["direction"] = self.plan.direction.value
        return d


@dataclass(frozen=True)
class BrokerResult:
    """Ответ order_check / order_send в нейтральном виде."""

    retcode: int
    comment: str = ""
    order: int = 0
    deal: int = 0
    price: float = 0.0
    volume: float = 0.0
