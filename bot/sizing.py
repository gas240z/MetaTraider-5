"""Расчёт лота от фиксированного риска в валюте счёта.

Убыток на 1 лот при срабатывании SL:
- валюта прибыли символа == валюта счёта:  |entry - sl| / tick_size * tick_value
- иначе (USDJPY, индексы в чужой валюте):   |order_calc_profit(type, sym, 1.0, entry, sl)|

Лот = risk_usd / убыток_на_лот, округление ВНИЗ по volume_step (Decimal),
не больше volume_max. Если лот < volume_min: берём volume_min, только если
риск на volume_min <= risk_usd_max; иначе отказ.
"""
from __future__ import annotations

from decimal import ROUND_DOWN, Decimal
from typing import Callable, Optional, Tuple

from .types import Signal, SizingResult, SymbolSpec

# calc_profit(direction, broker_symbol, volume, price_open, price_close) -> profit в валюте счёта
CalcProfit = Callable[[Signal, str, float, float, float], Optional[float]]


def _d(x: float) -> Decimal:
    return Decimal(str(x))


def floor_to_step(volume: float, step: float) -> float:
    if step <= 0:
        raise ValueError("volume_step must be > 0")
    steps = (_d(volume) / _d(step)).to_integral_value(rounding=ROUND_DOWN)
    return float(steps * _d(step))


def loss_per_lot(spec: SymbolSpec, direction: Signal, entry: float, sl: float,
                 account_currency: str, calc_profit: CalcProfit) -> Tuple[Optional[float], str, str]:
    """(убыток на 1 лот в валюте счёта, метод, причина отказа)."""
    distance = abs(_d(entry) - _d(sl))
    if distance == 0:
        return None, "", "расстояние до SL равно нулю"
    if spec.currency_profit.upper() == account_currency.upper():
        if spec.tick_size <= 0 or spec.tick_value <= 0:
            return None, "tick_value", "tick_size/tick_value символа некорректны"
        loss = distance / _d(spec.tick_size) * _d(spec.tick_value)
        return float(loss), "tick_value", ""
    profit = calc_profit(direction, spec.broker_symbol, 1.0, entry, sl)
    if profit is None:
        return None, "order_calc_profit", "order_calc_profit вернул None"
    loss = abs(float(profit))
    if loss <= 0:
        return None, "order_calc_profit", "order_calc_profit вернул 0"
    return loss, "order_calc_profit", ""


def size_position(spec: SymbolSpec, direction: Signal, entry: float, sl: float,
                  risk_usd: float, risk_usd_max: float, account_currency: str,
                  calc_profit: CalcProfit) -> SizingResult:
    loss, method, err = loss_per_lot(spec, direction, entry, sl, account_currency, calc_profit)
    if loss is None:
        return SizingResult(False, method=method, reason=err, code="sizing")
    if spec.volume_step <= 0 or spec.volume_min <= 0 or spec.volume_max < spec.volume_min:
        return SizingResult(False, loss_per_lot=loss, method=method,
                            reason="volume_min/step/max символа некорректны", code="sizing")

    raw = risk_usd / loss
    volume = floor_to_step(raw, spec.volume_step)
    if volume > spec.volume_max:
        volume = floor_to_step(spec.volume_max, spec.volume_step)
    if volume < spec.volume_min:
        risk_at_min = loss * spec.volume_min
        if risk_at_min > risk_usd_max + 1e-9:
            return SizingResult(
                False, volume=spec.volume_min, risk_usd=risk_at_min, loss_per_lot=loss, method=method,
                reason=f"min_lot_risk: min лот {spec.volume_min} даёт риск {risk_at_min:.2f} > {risk_usd_max:.2f}",
                code="min_lot_risk",
            )
        volume = spec.volume_min
    risk = loss * volume
    return SizingResult(True, volume=volume, risk_usd=risk, loss_per_lot=loss, method=method)
