"""НЕЗАВИСИМЫЕ эталонные расчёты (не импортируют bot/). Точная арифметика на Fraction.

Источник правил — ТЗ пользователя:
- RSI(14) по Close, сглаживание Уайлдера (первое среднее — SMA 14 изменений);
- pinbar: тень >= 66% размаха И тело целиком в противоположной трети;
- ATR(14): среднее True Range за 14 баров, включая анализируемую свечу;
- лот: risk_usd / убыток_на_лот, вниз по шагу; min лот с риском > 20 $ — отказ.
"""
from fractions import Fraction as F
from typing import List, Optional, Sequence, Tuple


def q(x) -> F:
    """Число из десятичной записи (как в терминале) — точно."""
    return F(str(x))


def rsi_ref(closes: Sequence[float], period: int = 14) -> Optional[F]:
    c = [q(x) for x in closes]
    if len(c) < period + 1:
        return None
    diffs = [c[i] - c[i - 1] for i in range(1, len(c))]
    up = [max(d, F(0)) for d in diffs]
    dn = [max(-d, F(0)) for d in diffs]
    ag = sum(up[:period]) / period
    al = sum(dn[:period]) / period
    for i in range(period, len(diffs)):
        ag = (ag * (period - 1) + up[i]) / period
        al = (al * (period - 1) + dn[i]) / period
    if al == 0:
        return F(100) if ag > 0 else F(50)
    return 100 - F(100) / (1 + ag / al)


def zone_ref(rsi: float) -> Optional[str]:
    r = q(rsi)
    if F(20) <= r <= F(30):
        return "BUY"
    if F(70) <= r <= F(80):
        return "SELL"
    return None


def pinbar_ref(o, h, lo, c, wick=0.66) -> Tuple[bool, bool]:
    """(бычий, медвежий) строго по формулировке ТЗ, в долях размаха."""
    o, h, lo, c = q(o), q(h), q(lo), q(c)
    rng = h - lo
    if rng <= 0:
        return False, False
    body_lo, body_hi = min(o, c), max(o, c)
    lower, upper = body_lo - lo, h - body_hi
    bull = lower / rng >= q(wick) and body_lo >= lo + rng * F(2, 3)      # тело в верхней трети
    bear = upper / rng >= q(wick) and body_hi <= lo + rng * F(1, 3)      # тело в нижней трети
    return bull, bear


def atr_ref(candles, period: int = 14) -> Optional[F]:
    if len(candles) < period + 1:
        return None
    trs = []
    for i in range(1, len(candles)):
        h, lo, pc = q(candles[i].high), q(candles[i].low), q(candles[i - 1].close)
        trs.append(max(h - lo, abs(h - pc), abs(lo - pc)))
    return sum(trs[-period:]) / period


def lot_ref(loss_per_lot: F, step, vmin, vmax, risk=10, risk_max=20) -> Tuple[Optional[F], F, str]:
    """(лот или None, риск, код). Лот = floor(risk/loss/step)*step, ограничение vmax/vmin."""
    step, vmin, vmax = q(step), q(vmin), q(vmax)
    raw = q(risk) / loss_per_lot
    vol = (raw / step).__floor__() * step
    if vol > vmax:
        vol = (vmax / step).__floor__() * step
    if vol < vmin:
        risk_min = loss_per_lot * vmin
        if risk_min > q(risk_max):
            return None, risk_min, "min_lot_risk"
        vol = vmin
    return vol, loss_per_lot * vol, "ok"


def loss_per_lot_usd_profit(entry, sl, tick_size, tick_value) -> F:
    return abs(q(entry) - q(sl)) / q(tick_size) * q(tick_value)


def loss_per_lot_jpy(entry, sl, contract=100000) -> F:
    """USDJPY: убыток в JPY = |entry - sl| * contract, перевод в USD по цене закрытия (SL)."""
    return abs(q(entry) - q(sl)) * contract / q(sl)


# Пример Уайлдера/StockCharts (RSI 14): цены закрытия и опубликованные значения RSI
STOCKCHARTS_CLOSES = [44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84, 46.08, 45.89, 46.03,
                      45.61, 46.28, 46.28, 46.00, 46.03, 46.41, 46.22, 45.64, 46.21, 46.25, 45.71, 46.45,
                      45.78, 45.35, 44.03, 44.18, 44.22, 44.57, 43.42, 42.66, 43.13]
STOCKCHARTS_RSI = [70.53, 66.32, 66.55, 69.41, 66.36, 57.97, 62.93, 63.26, 56.06, 62.38, 54.71, 50.42,
                   39.99, 41.46, 41.87, 45.46, 37.30, 33.08, 37.77]
