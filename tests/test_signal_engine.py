"""Сигналы целиком: BUY/SELL, отказ по причинам, отсутствие look-ahead, чистота."""
import copy
import json

import pytest

from builders import (append, bearish_pin_after, bullish_pin_after, downtrend,
                      params, series_from_steps, uptrend)
from bot.signal_engine import atr_pts, evaluate, is_new_bar, min_bars, true_ranges_pts
from bot.types import Candle, Signal, SignalReason


def test_buy_signal():
    r = evaluate(bullish_pin_after(downtrend()), params())
    assert r.signal is Signal.BUY
    assert r.reason is SignalReason.SIGNAL_BUY
    assert 20 <= r.rsi <= 30
    assert r.range_ok is True and r.pinbar.bullish


def test_sell_signal():
    r = evaluate(bearish_pin_after(uptrend()), params())
    assert r.signal is Signal.SELL
    assert r.reason is SignalReason.SIGNAL_SELL
    assert 70 <= r.rsi <= 80


def test_bullish_pin_in_sell_zone_gives_none():
    u = uptrend()
    pc = u[-1].close
    candles = append(u, pc + 2, pc + 3, pc - 27, pc + 3)  # бычий pinbar, RSI в SELL
    r = evaluate(candles, params())
    assert r.rsi_zone == "SELL"
    assert r.signal is Signal.NONE
    assert r.reason is SignalReason.NOT_BEARISH_PINBAR


def test_bearish_pin_in_buy_zone_gives_none():
    d = downtrend()
    pc = d[-1].close
    candles = append(d, pc - 2, pc + 27, pc - 3, pc - 3)
    r = evaluate(candles, params())
    assert r.rsi_zone == "BUY"
    assert r.reason is SignalReason.NOT_BULLISH_PINBAR


def test_rsi_out_of_zone():
    flat = series_from_steps([1.0, -1.0] * 60)
    r = evaluate(bullish_pin_after(flat), params())
    assert r.reason is SignalReason.RSI_OUT_OF_ZONE
    assert r.signal is Signal.NONE


def test_range_below_atr():
    r = evaluate(bullish_pin_after(downtrend(), rng=30.0), params(atr_mult=10.0))
    assert r.reason is SignalReason.RANGE_BELOW_ATR


def test_range_equal_atr_mult_is_ok():
    d = bullish_pin_after(downtrend(), rng=30.0)
    assert atr_pts(d, 1.0, 14) == 6          # ATR = 6 п., диапазон = 30 п.
    assert evaluate(d, params(atr_mult=5.0)).range_ok is True      # 30 >= 5.0*6
    assert evaluate(d, params(atr_mult=5.0)).signal is Signal.BUY
    assert evaluate(d, params(atr_mult=5.01)).range_ok is False    # 30 < 30.06


def test_insufficient_data():
    r = evaluate(downtrend()[:14], params())
    assert r.reason is SignalReason.INSUFFICIENT_DATA
    assert min_bars(params()) == 15


def test_invalid_time_order():
    d = downtrend()
    d[-1], d[-2] = d[-2], d[-1]
    assert evaluate(d, params()).reason is SignalReason.INVALID_DATA


def test_invalid_ohlc():
    d = downtrend()
    last = d[-1]
    d[-1] = Candle(last.time, last.open, last.low - 5, last.low, last.close)
    assert evaluate(d, params()).reason is SignalReason.INVALID_DATA


def test_no_look_ahead_future_candles_do_not_change_past():
    base = bullish_pin_after(downtrend())
    r1 = evaluate(base, params())
    future = append(base, 10_000, 10_100, 9_000, 9_500)
    r2 = evaluate(future[: len(base)], params())
    assert r1 == r2


def test_result_depends_only_on_prefix():
    d = downtrend(200)
    for k in (50, 100, 150):
        a = evaluate(d[:k], params())
        mutated = d[:k] + [Candle(d[k].time, 1.0, 99999.0, 0.5, 2.0)]
        b = evaluate(mutated[:k], params())
        assert a == b


def test_pure_no_input_mutation_and_deterministic():
    d = tuple(bullish_pin_after(downtrend()))
    snapshot = copy.deepcopy(d)
    r1 = evaluate(d, params())
    r2 = evaluate(d, params())
    assert d == snapshot
    assert r1 == r2


def test_to_dict_is_json_serializable():
    r = evaluate(bullish_pin_after(downtrend()), params())
    d = r.to_dict()
    s = json.dumps(d)
    assert '"signal": "BUY"' in s
    assert d["pinbar"]["bullish"] is True
    r0 = evaluate(downtrend()[:3], params())
    assert json.loads(json.dumps(r0.to_dict()))["reason"] == "INSUFFICIENT_DATA"


def test_true_range_and_atr():
    c = [Candle(0, 10, 12, 9, 11), Candle(1, 11, 15, 10, 14), Candle(2, 14, 14, 8, 9)]
    assert true_ranges_pts(c, 1.0) == [5, 6]
    assert float(atr_pts(c, 1.0, 2)) == 5.5
    assert atr_pts(c, 1.0, 3) is None
    with pytest.raises(ValueError):
        atr_pts(c, 1.0, 0)


def test_atr_gap_uses_prev_close():
    c = [Candle(0, 10, 10, 10, 10), Candle(1, 20, 21, 19, 20)]
    assert true_ranges_pts(c, 1.0) == [11]  # гэп: max(21,10) - min(19,10)


def test_is_new_bar():
    assert is_new_bar(100, None) is True
    assert is_new_bar(200, 100) is True
    assert is_new_bar(100, 100) is False
    assert is_new_bar(50, 100) is False


# ---------------------------------------------------------------- ATR-фильтр выключен

def test_atr_filter_off_ignores_atr_completely():
    d = bullish_pin_after(downtrend(), rng=30.0)       # диапазон 30 п., ATR 6 п.
    assert evaluate(d, params(atr_mult=10.0)).reason is SignalReason.RANGE_BELOW_ATR   # фильтр вкл
    r = evaluate(d, params(atr_mult=10.0, atr_filter=False))
    assert r.signal is Signal.BUY and r.reason is SignalReason.SIGNAL_BUY
    assert r.atr is None and r.range_ok is None and r.extra == {"atr_filter": False}
    json.dumps(r.to_dict())


def test_atr_filter_off_small_pinbar_still_signals():
    d = bullish_pin_after(downtrend(), rng=3.0)        # крошечный pinbar, намного меньше ATR
    assert evaluate(d, params()).reason is SignalReason.RANGE_BELOW_ATR
    assert evaluate(d, params(atr_filter=False)).signal is Signal.BUY


def test_atr_filter_off_other_rules_unchanged():
    d = downtrend()
    pc = d[-1].close
    not_pin = append(d, pc - 2, pc + 27, pc - 3, pc - 3)         # медвежья свеча в зоне BUY
    assert evaluate(not_pin, params(atr_filter=False)).reason is SignalReason.NOT_BULLISH_PINBAR
    flat = series_from_steps([1.0, -1.0] * 60)
    assert evaluate(bullish_pin_after(flat), params(atr_filter=False)).reason is SignalReason.RSI_OUT_OF_ZONE


def test_atr_filter_off_min_bars():
    assert min_bars(params(atr_filter=False)) == 15
    assert min_bars(params(atr_filter=False, atr_period=50)) == 15
    assert min_bars(params(atr_period=50)) == 51
