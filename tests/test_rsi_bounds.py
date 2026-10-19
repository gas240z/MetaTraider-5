"""Границы зон RSI и корректность расчёта RSI."""
import math

import pytest

from builders import params
from bot.signal_engine import rsi, rsi_zone
from bot.types import Signal

P = params()


@pytest.mark.parametrize(
    "value,expected",
    [
        (19.99, None),
        (20.0, Signal.BUY),
        (25.0, Signal.BUY),
        (30.0, Signal.BUY),
        (30.01, None),
        (50.0, None),
        (69.99, None),
        (70.0, Signal.SELL),
        (80.0, Signal.SELL),
        (80.01, None),
    ],
)
def test_rsi_zone_bounds(value, expected):
    assert rsi_zone(value, P) == expected


def test_rsi_zone_none_value():
    assert rsi_zone(None, P) is None


def _reference_rsi(closes, n):
    """Независимая реализация (через списки) для сверки."""
    d = [b - a for a, b in zip(closes, closes[1:])]
    g = [max(x, 0) for x in d]
    lo = [max(-x, 0) for x in d]
    ag, al = sum(g[:n]) / n, sum(lo[:n]) / n
    for i in range(n, len(d)):
        ag = (ag * (n - 1) + g[i]) / n
        al = (al * (n - 1) + lo[i]) / n
    return 100 - 100 / (1 + ag / al)


def test_rsi_matches_reference():
    closes = [100 + 5 * math.sin(i / 3) + (i % 7) * 0.3 for i in range(200)]
    assert rsi(closes, 14) == pytest.approx(_reference_rsi(closes, 14), abs=1e-9)


def test_rsi_wilder_textbook_seed():
    # Только первые period изменений: RSI = 100 - 100 / (1 + avg_gain/avg_loss)
    closes = [10, 11, 10, 11, 10, 11, 10, 11, 10, 11, 10, 11, 10, 11, 12]
    # изменения: +1,-1 ×6, +1, +1 -> gains 8, losses 6 -> RS = 8/6
    assert rsi(closes, 14) == pytest.approx(100 - 100 / (1 + 8 / 6))


def test_rsi_all_up_is_100():
    assert rsi([float(i) for i in range(30)], 14) == 100.0


def test_rsi_all_down_is_0():
    assert rsi([float(30 - i) for i in range(30)], 14) == 0.0


def test_rsi_flat_is_50():
    assert rsi([5.0] * 30, 14) == 50.0


def test_rsi_insufficient_data():
    assert rsi([1.0] * 14, 14) is None


def test_rsi_bad_period():
    with pytest.raises(ValueError):
        rsi([1.0, 2.0], 0)


# ---------------------------------------------------------------- rsi_series (для графика)

from bot.signal_engine import rsi_series


def test_rsi_series_matches_rsi_at_every_bar():
    closes = [100 + 5 * math.sin(i / 3) + (i % 7) * 0.3 for i in range(120)]
    series = rsi_series(closes, 14)
    assert series[:14] == [None] * 14
    for i in range(14, 120):
        assert series[i] == pytest.approx(rsi(closes[: i + 1], 14), abs=1e-12)


def test_rsi_series_edge_cases():
    assert rsi_series([1.0] * 10, 14) == [None] * 10
    assert rsi_series([5.0] * 20, 14)[-1] == 50.0
    assert rsi_series([float(i) for i in range(20)], 14)[-1] == 100.0
    with pytest.raises(ValueError):
        rsi_series([1.0], 0)
