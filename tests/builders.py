"""Построители тестовых свечных рядов (point = 1, цены в «пунктах»)."""
from __future__ import annotations

from typing import List, Sequence

from bot.types import Candle, SignalParams

H1 = 3600
T0 = 1_760_000_400  # кратно часу


def params(**kw) -> SignalParams:
    base = dict(point=1.0)
    base.update(kw)
    return SignalParams(**base)


def series_from_steps(steps: Sequence[float], start: float = 1000.0, pad: float = 1.0) -> List[Candle]:
    """Обычные свечи: open = prev close, close = open + step, тени по pad."""
    out: List[Candle] = []
    price = start
    t = T0
    out.append(Candle(t, price, price + pad, price - pad, price))
    for s in steps:
        t += H1
        o, c = price, price + s
        out.append(Candle(t, o, max(o, c) + pad, min(o, c) - pad, c))
        price = c
    return out


def downtrend(n: int = 120) -> List[Candle]:
    """RSI около 25: шаги -3, +1 по очереди; заканчивается шагом +1."""
    steps = [-3.0 if i % 2 == 0 else 1.0 for i in range(n)]
    if steps[-1] != 1.0:
        steps.append(1.0)
    return series_from_steps(steps)


def uptrend(n: int = 120) -> List[Candle]:
    """RSI около 75: шаги +3, -1 по очереди; заканчивается шагом -1."""
    steps = [3.0 if i % 2 == 0 else -1.0 for i in range(n)]
    if steps[-1] != -1.0:
        steps.append(-1.0)
    return series_from_steps(steps)


def append(candles: List[Candle], o: float, h: float, lo: float, c: float) -> List[Candle]:
    return candles + [Candle(candles[-1].time + H1, o, h, lo, c)]


def bullish_pin_after(candles: List[Candle], rng: float = 30.0) -> List[Candle]:
    """Бычий pinbar: close = prev close - 3 (продолжение снижения), тело вверху."""
    pc = candles[-1].close
    c = pc - 3
    o = c - 1
    return append(candles, o, c, c - rng, c)


def bearish_pin_after(candles: List[Candle], rng: float = 30.0) -> List[Candle]:
    pc = candles[-1].close
    c = pc + 3
    o = c + 1
    return append(candles, o, c + rng, c, c)


def to_market(candles: List[Candle], base: float, unit: float, last_time: int, digits: int = 5) -> List[Candle]:
    """Переводит ряд из «пунктов» в цены рынка: close последней свечи = base, время последней = last_time."""
    ref = candles[-1].close
    shift = last_time - candles[-1].time
    f = lambda p: round(base + (p - ref) * unit, digits)
    return [Candle(c.time + shift, f(c.open), f(c.high), f(c.low), f(c.close)) for c in candles]


def eurusd_buy_series(last_time: int, base: float = 1.08000) -> List[Candle]:
    return to_market(bullish_pin_after(downtrend()), base, 0.0001, last_time)


def eurusd_sell_series(last_time: int, base: float = 1.08000) -> List[Candle]:
    return to_market(bearish_pin_after(uptrend()), base, 0.0001, last_time)


def eurusd_flat_series(last_time: int, base: float = 1.08000) -> List[Candle]:
    return to_market(series_from_steps([1.0, -1.0] * 60), base, 0.0001, last_time)
