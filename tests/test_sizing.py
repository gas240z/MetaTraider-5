"""Расчёт лота: EURUSD (tick_value), USDJPY (order_calc_profit), индексы в USD и EUR."""
import pytest

from fakes import FakeGateway, spec
from bot.sizing import floor_to_step, loss_per_lot, size_position
from bot.types import Signal

GW = FakeGateway()
CALC = GW.calc_profit


def test_eurusd_tick_value_path():
    s = spec("EURUSD", "EURUSD")
    # entry 1.08010, SL 1.07880 -> 130 п. * $1 = $130 на лот -> 10/130 = 0.0769 -> 0.07
    r = size_position(s, Signal.BUY, 1.08010, 1.07880, 10, 20, "USD", CALC)
    assert r.ok and r.method == "tick_value"
    assert r.loss_per_lot == pytest.approx(130.0)
    assert r.volume == 0.07
    assert r.risk_usd == pytest.approx(9.10)


def test_usdjpy_uses_order_calc_profit():
    s = spec("USDJPY", "USDJPY")
    # BUY 150.010, SL 149.810 -> 0.200 * 100000 = 20000 JPY / 149.81 = $133.50 на лот
    r = size_position(s, Signal.BUY, 150.010, 149.810, 10, 20, "USD", CALC)
    assert r.ok and r.method == "order_calc_profit"
    assert r.loss_per_lot == pytest.approx(20000 / 149.81, rel=1e-9)
    assert r.volume == 0.07
    assert r.risk_usd <= 10


def test_usdjpy_does_not_use_static_tick_value():
    # даже если tick_value «странный», для JPY берётся order_calc_profit
    s = spec("USDJPY", "USDJPY", tick_value=999.0)
    r = size_position(s, Signal.SELL, 150.000, 150.200, 10, 20, "USD", CALC)
    assert r.method == "order_calc_profit"
    assert r.loss_per_lot == pytest.approx(20000 / 150.2, rel=1e-9)


def test_index_in_account_currency_tick_value():
    s = spec("SP500", "US500")
    # 6000.50 -> 5990.00: 1050 тиков * $0.01 = $10.50 на лот -> 10/10.5 = 0.952 -> 0.95
    r = size_position(s, Signal.BUY, 6000.50, 5990.00, 10, 20, "USD", CALC)
    assert r.ok and r.method == "tick_value"
    assert r.loss_per_lot == pytest.approx(10.50)
    assert r.volume == 0.95


def test_index_in_other_currency_uses_order_calc_profit():
    s = spec("DAX", "GER40")
    # 20 пунктов * 1 контракт * 1.08 USD/EUR = $21.6 на лот -> 0.46
    r = size_position(s, Signal.BUY, 19000.0, 18980.0, 10, 20, "USD", CALC)
    assert r.ok and r.method == "order_calc_profit"
    assert r.loss_per_lot == pytest.approx(21.6)
    assert r.volume == 0.46


def test_min_lot_accepted_when_risk_within_max():
    s = spec("SP500", "US500", volume_min=1.0, volume_step=1.0)
    # $15 на лот, risk 10 -> 0.67 < min 1.0, риск на min = 15 <= 20 -> берём 1.0
    r = size_position(s, Signal.BUY, 6015.0, 6000.0, 10, 20, "USD", CALC)
    assert r.ok and r.volume == 1.0 and r.risk_usd == pytest.approx(15.0)


def test_min_lot_rejected_when_risk_above_max():
    s = spec("SP500", "US500", volume_min=1.0, volume_step=1.0)
    r = size_position(s, Signal.BUY, 6025.0, 6000.0, 10, 20, "USD", CALC)  # $25 на min лот
    assert not r.ok
    assert "> 20.00" in r.reason


def test_volume_max_clamp():
    s = spec("EURUSD", "EURUSD", volume_max=0.05)
    r = size_position(s, Signal.BUY, 1.08010, 1.08000, 10, 20, "USD", CALC)  # 10 п. -> 1 лот
    assert r.ok and r.volume == 0.05


def test_calc_profit_none_rejects():
    gw = FakeGateway()
    gw.calc_profit_none = True
    r = size_position(spec("USDJPY", "USDJPY"), Signal.BUY, 150.0, 149.8, 10, 20, "USD", gw.calc_profit)
    assert not r.ok and "None" in r.reason


def test_calc_profit_zero_rejects():
    loss, method, err = loss_per_lot(spec("USDJPY", "USDJPY"), Signal.BUY, 150.0, 149.8, "USD",
                                     lambda *a: 0.0)
    assert loss is None and "0" in err


def test_zero_distance_rejects():
    r = size_position(spec("EURUSD", "EURUSD"), Signal.BUY, 1.08, 1.08, 10, 20, "USD", CALC)
    assert not r.ok and "нулю" in r.reason


def test_bad_tick_values_reject():
    r = size_position(spec("EURUSD", "EURUSD", tick_value=0.0), Signal.BUY, 1.081, 1.08, 10, 20, "USD", CALC)
    assert not r.ok


def test_bad_volume_spec_rejects():
    r = size_position(spec("EURUSD", "EURUSD", volume_step=0.0), Signal.BUY, 1.081, 1.08, 10, 20, "USD", CALC)
    assert not r.ok and "volume" in r.reason


def test_floor_to_step_decimal_exact():
    assert floor_to_step(0.07, 0.01) == 0.07          # float 0.07/0.01 = 7.000000000000001
    assert floor_to_step(0.0699999, 0.01) == 0.06
    assert floor_to_step(1.9, 0.5) == 1.5
    with pytest.raises(ValueError):
        floor_to_step(1.0, 0)
