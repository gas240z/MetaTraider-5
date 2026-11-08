"""Пункт 1. RSI(14) по Close, зоны 20–30 / 70–80 включительно, pinbar 66% + тело в противоположной трети."""
import random
from fractions import Fraction as F

import pytest

from reference import (STOCKCHARTS_CLOSES, STOCKCHARTS_RSI, atr_ref, pinbar_ref, q, rsi_ref, zone_ref)
from bot.signal_engine import atr_pts, classify_pinbar, evaluate, rsi, rsi_zone
from bot.types import Candle, Signal, SignalParams, SignalReason

P = SignalParams(point=1.0)          # цены в пунктах


# ---------------------------------------------------------------- RSI

def test_rsi_matches_published_wilder_example_within_rounding():
    for i, expected in enumerate(STOCKCHARTS_RSI):
        got = rsi(STOCKCHARTS_CLOSES[:15 + i], 14)
        assert abs(got - expected) < 0.1          # таблица StockCharts округляет промежуточные средние
        assert abs(got - float(rsi_ref(STOCKCHARTS_CLOSES[:15 + i]))) < 1e-9


def test_rsi_equals_independent_exact_reference_random():
    rnd = random.Random(7)
    for _ in range(300):
        n = rnd.randint(15, 300)
        price, closes = 1.1, []
        for _ in range(n):
            price = round(price + rnd.choice([-1, 1]) * rnd.randint(0, 40) * 1e-5, 5)
            closes.append(price)
        assert abs(rsi(closes, 14) - float(rsi_ref(closes))) < 1e-9


def test_rsi_uses_close_only():
    closes = [100 + (i % 3) for i in range(40)]
    a = [Candle(i * 3600, c, c + 5, c - 5, c) for i, c in enumerate(closes)]
    b = [Candle(i * 3600, c - 1, c + 50, c - 50, c) for i, c in enumerate(closes)]   # другие O/H/L
    assert evaluate(a, P).rsi == evaluate(b, P).rsi


# ---------------------------------------------------------------- зоны (граничные значения)

@pytest.mark.parametrize("value,expected", [
    (19.99, None), (20.0, "BUY"), (25.0, "BUY"), (30.0, "BUY"), (30.01, None),
    (69.99, None), (70.0, "SELL"), (80.0, "SELL"), (80.01, None), (50.0, None),
])
def test_zone_boundaries(value, expected):
    z = rsi_zone(value, P)
    assert (z.value if z else None) == expected == zone_ref(value)


def _series_with_rsi(up_n, up_size, dn_n, dn_size):
    """15 закрытий = 14 изменений: up_n шагов +up_size и dn_n шагов -dn_size.
    RSI = 100 * сумма_роста / (сумма_роста + сумма_падения) — точно задаётся граница."""
    closes, p = [1000.0], 1000.0
    for s in [up_size] * up_n + [-dn_size] * dn_n:
        p = round(p + s, 6)
        closes.append(p)
    return closes


@pytest.mark.parametrize("up_n,up,dn_n,dn,exact", [
    (4, 0.5, 10, 0.8, 20), (6, 0.5, 8, 0.875, 30), (8, 0.875, 6, 0.5, 70), (10, 0.8, 4, 0.5, 80)])
def test_exact_integer_boundaries_end_to_end(up_n, up, dn_n, dn, exact):
    closes = _series_with_rsi(up_n, up, dn_n, dn)
    assert rsi_ref(closes) == exact
    value = rsi(closes, 14)
    z = rsi_zone(value, P)
    # граница включительно: точное значение 20/30/70/80 должно попасть в зону
    assert z is not None, f"RSI ровно {exact}: проект получил {value!r} и не считает это зоной"


# ---------------------------------------------------------------- pinbar

def _bull(wick_pct: float, rng=10000):
    """Свеча: low=0, high=rng, нижняя тень = wick_pct% размаха, тело 1 п. сразу над тенью."""
    body_lo = round(rng * wick_pct / 100)
    return Candle(0, body_lo, rng, 0, min(body_lo + 1, rng))


@pytest.mark.parametrize("wick,expected", [
    (65.0, False),     # мало
    (66.0, False),     # тень 66% есть, НО тело не целиком в верхней трети (нижний край тела на 66% < 66.67%)
    (66.66, False),
    (66.67, True),     # тело целиком в верхней трети
    (80.0, True),
])
def test_bullish_pinbar_wick_boundaries(wick, expected):
    c = _bull(wick)
    pin = classify_pinbar(c, 1.0, 0.66)
    assert pin.bullish is expected
    assert pinbar_ref(c.open, c.high, c.low, c.close)[0] is expected


@pytest.mark.parametrize("wick,expected", [(65.0, False), (66.0, False), (66.67, True)])
def test_bearish_pinbar_wick_boundaries(wick, expected):
    rng = 10000
    body_hi = rng - round(rng * wick / 100)
    c = Candle(0, body_hi, rng, 0, max(body_hi - 1, 0))
    assert classify_pinbar(c, 1.0, 0.66).bearish is expected
    assert pinbar_ref(c.open, c.high, c.low, c.close)[1] is expected


def test_wick_66_condition_alone_is_reported_as_ok():
    """Сама проверка тени (>=66%) срабатывает на 66%, отказ даёт условие «тело в трети»."""
    pin = classify_pinbar(_bull(66.0), 1.0, 0.66)
    assert pin.bull_wick_ok is True and pin.bull_body_ok is False
    pin65 = classify_pinbar(_bull(65.0), 1.0, 0.66)
    assert pin65.bull_wick_ok is False


def test_pinbar_matches_reference_random():
    rnd = random.Random(11)
    for _ in range(20000):
        lo = rnd.randint(0, 50)
        h = lo + rnd.randint(0, 60)
        o, c = rnd.randint(lo, h), rnd.randint(lo, h)
        pin = classify_pinbar(Candle(0, o, h, lo, c), 1.0, 0.66)
        assert (pin.bullish, pin.bearish) == pinbar_ref(o, h, lo, c), (o, h, lo, c)


def test_pinbar_real_prices_eurusd_point():
    # реальные цены: размах 30 п., нижняя тень 20 п. (66.67%), тело 1 п. наверху
    c = Candle(0, 1.08020, 1.08030, 1.08000, 1.08029)
    assert classify_pinbar(c, 1e-5, 0.66).bullish is True
    assert pinbar_ref(c.open, c.high, c.low, c.close)[0] is True


# ---------------------------------------------------------------- ATR

def test_atr_matches_reference_random():
    rnd = random.Random(3)
    for _ in range(200):
        price, cs = 1000, []
        for i in range(rnd.randint(15, 80)):
            o = price
            c = o + rnd.randint(-30, 30)
            h = max(o, c) + rnd.randint(0, 20)
            lo = min(o, c) - rnd.randint(0, 20)
            cs.append(Candle(i * 3600, o, h, lo, c))
            price = c + rnd.randint(-10, 10)          # гэпы: TR учитывает prev close
        assert atr_pts(cs, 1.0, 14) == atr_ref(cs, 14)


# ---------------------------------------------------------------- сигнал целиком

def test_buy_needs_both_rsi_zone_and_bullish_pin():
    from builders import bullish_pin_after, downtrend, bearish_pin_after, uptrend, append
    s = bullish_pin_after(downtrend())
    r = evaluate(s, P)
    assert r.signal is Signal.BUY and zone_ref(r.rsi) == "BUY"
    last = s[-1]
    assert pinbar_ref(last.open, last.high, last.low, last.close)[0]
    # та же зона, но без pinbar
    plain = append(downtrend(), 997, 998, 990, 991)
    assert evaluate(plain, P).signal is Signal.NONE
    # pinbar есть, но RSI вне зоны -> нет сигнала
    s2 = bearish_pin_after(uptrend())
    assert evaluate(s2, P).signal is Signal.SELL
    flat = bullish_pin_after([Candle(i * 3600, 1000 + (i % 2), 1001 + (i % 2), 999, 1000 + (i % 2)) for i in range(60)])
    assert evaluate(flat, P).signal is Signal.NONE


def test_rsi_on_500_bar_window_equals_full_history():
    """Бот считает RSI по history_bars=500 закрытым свечам; терминал — по всей истории.
    Сглаживание Уайлдера «забывает» начало за (13/14)^486 ~ 1e-16, разница пренебрежима."""
    rnd = random.Random(5)
    price, closes = 1.1, []
    for _ in range(5000):
        price = round(price + rnd.choice([-1, 1]) * rnd.randint(0, 30) * 1e-5, 5)
        closes.append(price)
    full = float(rsi_ref(closes))
    assert abs(rsi(closes[-500:], 14) - full) < 1e-9
