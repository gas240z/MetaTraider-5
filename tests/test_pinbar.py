"""Pinbar: граничные значения 65%/66%, тело на границе трети, нулевой диапазон."""
from builders import T0, append, downtrend, params
from bot.signal_engine import classify_pinbar, evaluate
from bot.types import Candle, SignalReason


def C(o, h, lo, c, t=T0):
    return Candle(t, o, h, lo, c)


# 1. Нижняя тень 65% — условие тени не выполнено
def test_wick_65_percent_fails():
    p = classify_pinbar(C(65, 100, 0, 66), point=1)  # lower = 65 из 100
    assert p.lower_wick_pts == 65
    assert p.bull_wick_ok is False
    assert p.bullish is False


# 2. Нижняя тень ровно 66% — условие тени выполнено (граница включительно)
def test_wick_66_percent_passes_wick_condition():
    p = classify_pinbar(C(66, 100, 0, 100), point=1)
    assert p.lower_wick_pts == 66
    assert p.bull_wick_ok is True
    # Тело 66..100 выходит за верхнюю треть (порог 66.67) -> pinbar нет.
    assert p.bull_body_ok is False
    assert p.bullish is False


# 3. Тело ровно на границе верхней трети (low + 2/3 диапазона) — pinbar есть
def test_body_exactly_on_third_boundary_is_pinbar():
    p = classify_pinbar(C(200, 300, 0, 300), point=1)
    assert p.bull_body_ok is True
    assert p.bull_wick_ok is True
    assert p.bullish is True


# 4. Тело на 1 пункт ниже границы трети — pinbar нет
def test_body_one_point_below_third_boundary():
    p = classify_pinbar(C(199, 300, 0, 300), point=1)
    assert p.bull_body_ok is False
    assert p.bullish is False


# 5. Медвежий: тело ровно на границе нижней трети
def test_bearish_body_on_third_boundary():
    p = classify_pinbar(C(100, 300, 0, 0), point=1)
    assert p.bear_body_ok is True and p.bear_wick_ok is True
    assert p.bearish is True and p.bullish is False


# 6. Медвежий: верхняя тень 65% / 66%
def test_bearish_wick_65_and_66():
    assert classify_pinbar(C(35, 100, 0, 34), point=1).bear_wick_ok is False   # upper 65
    assert classify_pinbar(C(34, 100, 0, 0), point=1).bear_wick_ok is True     # upper 66


# 7. Нулевой диапазон
def test_zero_range():
    p = classify_pinbar(C(10, 10, 10, 10), point=1)
    assert p.zero_range is True
    assert p.bullish is False and p.bearish is False
    assert p.lower_wick_ratio == 0.0


# 8. Нулевой диапазон в evaluate -> причина ZERO_RANGE
def test_zero_range_in_evaluate():
    d = downtrend()
    pc = d[-1].close
    candles = append(d, pc, pc, pc, pc)
    r = evaluate(candles, params())
    assert r.reason is SignalReason.ZERO_RANGE


# 9. Доджи у максимума (open = close = high) — бычий pinbar
def test_doji_at_high_is_bullish():
    p = classify_pinbar(C(100, 100, 0, 100), point=1)
    assert p.bullish is True and p.body_pts == 0


# 10. Марубозу — не pinbar
def test_marubozu_is_not_pinbar():
    p = classify_pinbar(C(0, 100, 0, 100), point=1)
    assert p.bullish is False and p.bearish is False


# 11. Тело посередине, длинные тени с обеих сторон — не pinbar
def test_spinning_top_is_not_pinbar():
    p = classify_pinbar(C(45, 100, 0, 55), point=1)
    assert p.bullish is False and p.bearish is False


# 12. 67% тени и тело в верхней трети — pinbar
def test_wick_67_with_body_in_upper_third():
    p = classify_pinbar(C(67, 100, 0, 100), point=1)
    assert p.bullish is True


# 13. Реальные цены EURUSD (point 0.00001): float не ломает границу трети
def test_eurusd_prices_float_boundary():
    # диапазон 1.08000..1.08300 = 300 п., граница трети = 1.08200
    p = classify_pinbar(C(1.08200, 1.08300, 1.08000, 1.08300), point=0.00001)
    assert p.range_pts == 300
    assert p.bull_body_ok is True and p.bullish is True
    p2 = classify_pinbar(C(1.08199, 1.08300, 1.08000, 1.08300), point=0.00001)
    assert p2.bull_body_ok is False


# 14. USDJPY (point 0.001)
def test_usdjpy_prices():
    p = classify_pinbar(C(150.100, 150.150, 149.850, 150.150), point=0.001)
    assert p.range_pts == 300 and p.bullish is True


# 15. Иной порог тени из конфига сравнивается точно (0.7)
def test_custom_ratio_exact():
    assert classify_pinbar(C(70, 100, 0, 100), point=1, wick_min_ratio=0.7).bull_wick_ok is True
    assert classify_pinbar(C(69, 100, 0, 100), point=1, wick_min_ratio=0.7).bull_wick_ok is False
