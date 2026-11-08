"""Пункт 4. Риск ~10 $, лот вниз по шагу; min лот с риском > 20 $ — отказ.

Сравнение с независимым точным расчётом (Fraction) на сетке расстояний до SL для
EURUSD, USDJPY (валюта прибыли JPY -> order_calc_profit), индекса US30 (point 0.1), золота.
Спецификации — как у демо Exness (из check), значения tick_value/contract совпадают с терминалом.
"""
import pytest

from env import user_cfg
from fakes import FakeGateway, spec
from reference import loss_per_lot_jpy, loss_per_lot_usd_profit, lot_ref, q
from bot.sizing import size_position
from bot.types import Signal

CASES = {
    #           broker,     entry,      point,  vmin, step,  vmax
    "EURUSD": ("EURUSDm", 1.08010, 0.00001, 0.01, 0.01, 200.0),
    "USDJPY": ("USDJPYm", 150.010, 0.001, 0.01, 0.01, 300.0),
    "DJI": ("US30m", 45002.0, 0.1, 0.05, 0.01, 500.0),
    "XAUUSD": ("XAUUSDm", 2650.200, 0.001, 0.01, 0.01, 200.0),
}


def _spec(name):
    broker, entry, point, vmin, step, vmax = CASES[name]
    return spec(name, broker, volume_min=vmin, volume_step=step, volume_max=vmax), entry, point


def _expected(s, entry, sl):
    if s.currency_profit == "USD":
        loss = loss_per_lot_usd_profit(entry, sl, s.tick_size, s.tick_value)
    else:
        loss = loss_per_lot_jpy(entry, sl, s.contract_size)
    return lot_ref(loss, s.volume_step, s.volume_min, s.volume_max)


@pytest.mark.parametrize("name", list(CASES))
def test_lot_equals_exact_reference_on_grid(name):
    s, entry, point = _spec(name)
    gw = FakeGateway()
    gw.specs[s.broker_symbol] = s
    mismatches = []
    for pts in list(range(5, 3000, 7)) + [10, 100, 333, 1000, 2500, 10000, 20000, 50000]:
        sl = round(entry - pts * point, 6)
        if sl <= 0:
            continue
        got = size_position(s, Signal.BUY, entry, sl, 10, 20, "USD", gw.calc_profit)
        vol, risk, code = _expected(s, entry, sl)
        if vol is None:
            if got.ok or got.code != "min_lot_risk":
                mismatches.append((pts, "ожидался отказ min_lot_risk", got))
            continue
        if not got.ok or q(got.volume) != vol:
            mismatches.append((pts, float(vol), got.volume, got.reason))
            continue
        assert abs(got.risk_usd - float(risk)) < 1e-6
        # «около 10 $»: не больше 10, если лот не поднят до минимального; иначе не больше 20
        if vol > q(s.volume_min):
            assert got.risk_usd <= 10 + 1e-9
            assert float(risk + _expected_loss(s, entry, sl) * q(s.volume_step)) > 10   # следующий шаг > 10 $
        else:
            assert got.risk_usd <= 20 + 1e-9
    assert not mismatches, mismatches[:5]


def _expected_loss(s, entry, sl):
    if s.currency_profit == "USD":
        return loss_per_lot_usd_profit(entry, sl, s.tick_size, s.tick_value)
    return loss_per_lot_jpy(entry, sl, s.contract_size)


@pytest.mark.parametrize("name,sl_pts,vol", [
    ("EURUSD", 330, 0.03),        # 33 п. = 3.30 $/0.01 -> 0.03 лота = 9.90 $
    ("USDJPY", 200, 0.07),        # 0.200 JPY -> ~133.5 $/лот -> 0.07
    ("DJI", 450, 0.22),           # 45 пунктов индекса × 0.1 $ = 45 $/лот -> 0.22
    ("XAUUSD", 10000, 0.01),      # 10 $ хода = 1000 $/лот -> 0.01 = 10 $
])
def test_known_examples(name, sl_pts, vol):
    s, entry, point = _spec(name)
    gw = FakeGateway()
    gw.specs[s.broker_symbol] = s
    r = size_position(s, Signal.BUY, entry, round(entry - sl_pts * point, 6), 10, 20, "USD", gw.calc_profit)
    assert r.ok and r.volume == vol


def test_min_lot_over_20_usd_rejected_and_between_10_and_20_accepted():
    s, entry, point = _spec("XAUUSD")
    over = size_position(s, Signal.BUY, entry, round(entry - 25.0, 3), 10, 20, "USD", None)    # 0.01 лота = 25 $
    assert not over.ok and over.code == "min_lot_risk" and abs(over.risk_usd - 25) < 1e-9
    edge = size_position(s, Signal.BUY, entry, round(entry - 20.0, 3), 10, 20, "USD", None)    # ровно 20 $
    assert edge.ok and edge.volume == 0.01 and abs(edge.risk_usd - 20) < 1e-9
    mid = size_position(s, Signal.BUY, entry, round(entry - 15.0, 3), 10, 20, "USD", None)     # 15 $ — берём min
    assert mid.ok and mid.volume == 0.01


def test_index_min_lot_005_respected():
    s, entry, point = _spec("DJI")
    r = size_position(s, Signal.BUY, entry, round(entry - 3000 * point, 1), 10, 20, "USD", None)   # 300 $/лот
    assert r.ok and r.volume == 0.05 and abs(r.risk_usd - 15.0) < 1e-9                           # 0.033 -> min 0.05


def test_user_config_risk_values(tmp_path):
    cfg = user_cfg(tmp_path)
    assert (cfg.risk.risk_usd, cfg.risk.risk_usd_min, cfg.risk.risk_usd_max) == (10, 10, 20)
