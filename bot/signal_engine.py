"""Модуль 1. Детерминированный движок сигналов.

Контракт:
- На вход подаются ТОЛЬКО закрытые свечи в хронологическом порядке
  (старые -> новые). Анализируется последний элемент — это свеча с индексом 1
  в терминах MT5. Незакрытая свеча (индекс 0) сюда не попадает никогда:
  шлюз запрашивает историю с позиции 1 (copy_rates_from_pos(..., 1, N)).
- Функции чистые: нет состояния, нет I/O, нет обращений к терминалу,
  входные данные не изменяются.
- Значение на свече i зависит только от свечей [0..i] — без look-ahead.

Конвенции расчёта (совпадают со встроенными индикаторами MT5):
- RSI: сглаживание Уайлдера, первое среднее — SMA за period изменений;
  avg_loss == 0 -> 100 (если были рост), 50 (если изменений не было).
- ATR: простое среднее True Range за period баров, включая анализируемую
  свечу (как значение iATR на баре 1).
- Pinbar считается в целых пунктах символа (round(price / point)) и
  сравнивается в точной рациональной арифметике — без ошибок float
  на границах 66% и трети.
"""
from __future__ import annotations

from decimal import Decimal
from fractions import Fraction
from typing import List, Optional, Sequence

from .types import Candle, PinbarInfo, Signal, SignalParams, SignalReason, SignalResult


# ---------------------------------------------------------------- helpers

def _exact(x: float) -> Fraction:
    """Точная дробь из десятичной записи числа из конфига (0.66 -> 33/50)."""
    return Fraction(Decimal(str(x)))


def to_points(price: float, point: float) -> int:
    """Цена -> целое число пунктов символа."""
    return int(round(price / point))


# ---------------------------------------------------------------- indicators

def rsi(closes: Sequence[float], period: int = 14) -> Optional[float]:
    """RSI по Уайлдеру на последнем элементе. None, если данных мало."""
    if period <= 0:
        raise ValueError("period must be > 0")
    if len(closes) < period + 1:
        return None
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        diff = closes[i] - closes[i - 1]
        if diff > 0:
            gains += diff
        else:
            losses -= diff
    avg_gain = gains / period
    avg_loss = losses / period
    for i in range(period + 1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gain = diff if diff > 0 else 0.0
        loss = -diff if diff < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    if avg_loss != 0.0:
        return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    if avg_gain != 0.0:
        return 100.0
    return 50.0


def rsi_series(closes: Sequence[float], period: int = 14) -> List[Optional[float]]:
    """RSI на каждом баре (то же сглаживание Уайлдера, что и rsi()). None до прогрева."""
    if period <= 0:
        raise ValueError("period must be > 0")
    out: List[Optional[float]] = [None] * len(closes)
    if len(closes) < period + 1:
        return out

    def value(ag: float, al: float) -> float:
        if al != 0.0:
            return 100.0 - 100.0 / (1.0 + ag / al)
        return 100.0 if ag != 0.0 else 50.0

    gains = losses = 0.0
    for i in range(1, period + 1):
        diff = closes[i] - closes[i - 1]
        if diff > 0:
            gains += diff
        else:
            losses -= diff
    ag, al = gains / period, losses / period
    out[period] = value(ag, al)
    for i in range(period + 1, len(closes)):
        diff = closes[i] - closes[i - 1]
        ag = (ag * (period - 1) + (diff if diff > 0 else 0.0)) / period
        al = (al * (period - 1) + (-diff if diff < 0 else 0.0)) / period
        out[i] = value(ag, al)
    return out


def true_ranges_pts(candles: Sequence[Candle], point: float) -> List[int]:
    """True Range в пунктах для свечей [1..n-1] (первой свече нужен prev close)."""
    out: List[int] = []
    for i in range(1, len(candles)):
        h = to_points(candles[i].high, point)
        lo = to_points(candles[i].low, point)
        pc = to_points(candles[i - 1].close, point)
        out.append(max(h, pc) - min(lo, pc))
    return out


def atr_pts(candles: Sequence[Candle], point: float, period: int = 14) -> Optional[Fraction]:
    """ATR (SMA от TR) на последней свече, точная дробь в пунктах."""
    if period <= 0:
        raise ValueError("period must be > 0")
    if len(candles) < period + 1:
        return None
    trs = true_ranges_pts(candles, point)
    return Fraction(sum(trs[-period:]), period)


# ---------------------------------------------------------------- pinbar

def classify_pinbar(candle: Candle, point: float, wick_min_ratio: float = 0.66) -> PinbarInfo:
    """Пропорции свечи и результат условий бычьего/медвежьего pinbar.

    Бычий: нижняя тень >= wick_min_ratio * диапазон И тело целиком в верхней
    трети (min(open, close) >= low + 2/3 диапазона). Медвежий — зеркально.
    Границы включительно. Нулевой диапазон — не pinbar.
    """
    o = to_points(candle.open, point)
    h = to_points(candle.high, point)
    lo = to_points(candle.low, point)
    c = to_points(candle.close, point)
    rng = h - lo
    body_low, body_high = min(o, c), max(o, c)
    lower = body_low - lo
    upper = h - body_high
    body = body_high - body_low

    if rng <= 0:
        return PinbarInfo(rng, body, upper, lower, 0.0, 0.0, False, False, False, False)

    ratio = _exact(wick_min_ratio)
    return PinbarInfo(
        range_pts=rng,
        body_pts=body,
        upper_wick_pts=upper,
        lower_wick_pts=lower,
        upper_wick_ratio=upper / rng,
        lower_wick_ratio=lower / rng,
        bull_wick_ok=Fraction(lower) >= ratio * rng,
        bull_body_ok=3 * (body_low - lo) >= 2 * rng,
        bear_wick_ok=Fraction(upper) >= ratio * rng,
        bear_body_ok=3 * (h - body_high) >= 2 * rng,
    )


# ---------------------------------------------------------------- RSI zone

def rsi_zone(value: Optional[float], params: SignalParams) -> Optional[Signal]:
    """BUY / SELL, если RSI в зоне (границы включительно), иначе None."""
    if value is None:
        return None
    lo, hi = params.rsi_buy_zone
    if lo <= value <= hi:
        return Signal.BUY
    lo, hi = params.rsi_sell_zone
    if lo <= value <= hi:
        return Signal.SELL
    return None


# ---------------------------------------------------------------- dedup helper

def is_new_bar(bar_time: int, last_processed_bar_time: Optional[int]) -> bool:
    """Свечу можно обрабатывать, только если она новее последней обработанной."""
    return last_processed_bar_time is None or bar_time > last_processed_bar_time


def min_bars(params: SignalParams) -> int:
    if not params.atr_filter:
        return params.rsi_period + 1
    return max(params.rsi_period, params.atr_period) + 1


# ---------------------------------------------------------------- validation

def _validate(candles: Sequence[Candle]) -> Optional[str]:
    prev_time = None
    for i, c in enumerate(candles):
        if prev_time is not None and c.time <= prev_time:
            return f"время свечей не возрастает строго (индекс {i})"
        if c.high < max(c.open, c.close) or c.low > min(c.open, c.close) or c.high < c.low:
            return f"некорректная свеча OHLC (индекс {i}, time={c.time})"
        prev_time = c.time
    return None


# ---------------------------------------------------------------- main entry

def evaluate(candles: Sequence[Candle], params: SignalParams) -> SignalResult:
    """Сигнал по последней закрытой свече. Чистая функция."""
    need = min_bars(params)
    if len(candles) < need:
        return SignalResult(
            Signal.NONE, SignalReason.INSUFFICIENT_DATA,
            f"нужно минимум {need} закрытых свечей, получено {len(candles)}",
        )
    err = _validate(candles)
    if err:
        return SignalResult(Signal.NONE, SignalReason.INVALID_DATA, err)

    last = candles[-1]
    rsi_value = rsi([c.close for c in candles], params.rsi_period)
    assert rsi_value is not None  # гарантировано min_bars
    pin = classify_pinbar(last, params.point, params.wick_min_ratio)
    if params.atr_filter:
        atr_value = atr_pts(candles, params.point, params.atr_period)
        assert atr_value is not None  # гарантировано min_bars
        range_ok: Optional[bool] = (not pin.zero_range) and \
            Fraction(pin.range_pts) >= _exact(params.atr_mult) * atr_value
        extra = {"atr_filter": True, "atr_pts": float(atr_value), "atr_mult": params.atr_mult}
    else:
        # ATR-фильтр выключен в конфиге: ATR не считается и не влияет на сигнал
        atr_value = None
        range_ok = None
        extra = {"atr_filter": False}
    zone = rsi_zone(rsi_value, params)

    common = dict(
        bar_time=last.time,
        rsi=rsi_value,
        rsi_zone=zone.value if zone else None,
        atr=None if atr_value is None else float(atr_value) * params.point,
        range_ok=range_ok,
        candle=last,
        pinbar=pin,
        extra=extra,
    )

    def none(reason: SignalReason, detail: str) -> SignalResult:
        return SignalResult(Signal.NONE, reason, detail, **common)

    if pin.zero_range:
        return none(SignalReason.ZERO_RANGE, "нулевой диапазон свечи")
    if zone is None:
        return none(SignalReason.RSI_OUT_OF_ZONE, f"RSI={rsi_value:.2f} вне зон")

    if zone is Signal.BUY:
        if not pin.bullish:
            return none(
                SignalReason.NOT_BULLISH_PINBAR,
                f"нижняя тень {pin.lower_wick_ratio:.2%} (ok={pin.bull_wick_ok}), "
                f"тело в верхней трети={pin.bull_body_ok}",
            )
    else:
        if not pin.bearish:
            return none(
                SignalReason.NOT_BEARISH_PINBAR,
                f"верхняя тень {pin.upper_wick_ratio:.2%} (ok={pin.bear_wick_ok}), "
                f"тело в нижней трети={pin.bear_body_ok}",
            )

    if params.atr_filter and not range_ok:
        return none(
            SignalReason.RANGE_BELOW_ATR,
            f"диапазон {pin.range_pts} п. < {params.atr_mult} × ATR {float(atr_value):.1f} п.",
        )

    reason = SignalReason.SIGNAL_BUY if zone is Signal.BUY else SignalReason.SIGNAL_SELL
    return SignalResult(zone, reason, f"RSI={rsi_value:.2f}, pinbar подтверждён", **common)
