"""Группа us_indices без ограничения «1 позиция»: Nasdaq100, SP500 и DJI могут быть открыты одновременно.

Значения переопределяются внутри тестов (max_positions группы = 3, max_open_positions = 3),
поэтому тесты не зависят от того, что лежит в config.example.yaml. Механизм correlation_groups
не меняется: при max_positions=1 он по-прежнему ограничивает позиции (последний тест).
"""
import json
from dataclasses import replace

import pytest

from fakes import BAR_TIME, SERVER_NOW, buy_signal, deal, make_cfg, position
from bot import mt5const as C
from bot.cli import run_report
from bot.risk_engine import build_snapshot, evaluate
from bot.state import BotState
from test_exness import exness_gw

# сигналы BUY по трём индексам: риск каждой сделки ~10 $ (risk_usd = 10)
SIGNALS = {
    "Nasdaq100": buy_signal(symbol_low=20950.0, high=21002.0),
    "SP500": buy_signal(symbol_low=5990.0, high=6001.0),
    "DJI": buy_signal(symbol_low=44960.0, high=45010.0),
}


def cfg_with(group_max=3, open_max=3):
    def m(raw):
        raw["correlation_groups"]["us_indices"]["max_positions"] = group_max
        raw["risk"]["max_open_positions"] = open_max
    return make_cfg(m, exness=True)


def gw_cheap_margin():
    gw = exness_gw()
    for b in ("USTECm", "US500m", "US30m", "EURUSDm"):
        gw.margin_per_lot[b] = 50.0          # маржа не мешает проверять лимиты
    return gw


def check(d, name):
    return next(c for c in d.checks if c.name == name)


def open_from_plan(gw, d, ticket):
    p = d.plan
    gw.pos.append(position(p.broker_symbol, direction=p.direction, volume=p.volume, price_open=p.price,
                           sl=p.sl, tp=p.tp, comment=p.key, ticket=ticket))


def run(cfg, gw, name, sig, st=None):
    return evaluate(sig, build_snapshot(gw, cfg, name), st or BotState(), cfg, gw)


def test_three_indices_in_a_row_pass_limits():
    cfg, gw = cfg_with(), gw_cheap_margin()
    for i, name in enumerate(("Nasdaq100", "SP500", "DJI")):
        d = run(cfg, gw, name, SIGNALS[name])
        assert check(d, "limits").status == "pass", (name, d.reason)
        assert d.approved, (name, d.failed_check, d.reason)
        assert d.reason_code != "correlation_group"
        open_from_plan(gw, d, ticket=100 + i)
    assert len(gw.pos) == 3


def test_fourth_symbol_rejected_by_total_limit():
    cfg, gw = cfg_with(), gw_cheap_margin()
    for i, name in enumerate(("Nasdaq100", "SP500", "DJI")):
        open_from_plan(gw, run(cfg, gw, name, SIGNALS[name]), ticket=200 + i)
    d = run(cfg, gw, "EURUSD", buy_signal())
    assert not d.approved and d.failed_check == "limits" and d.reason_code == "max_positions"
    assert "открыто позиций 3 >= 3" in d.reason


def test_daily_budget_still_rejects_third_entry():
    cfg, gw = cfg_with(), gw_cheap_margin()
    # убыток за день 15 $ + риск двух открытых (~19.5 $) + новая (~9.9 $) > 40 $
    gw.deal_list = [deal(1, C.DEAL_ENTRY_OUT, C.DEAL_REASON_SL, -15.0, time=SERVER_NOW - 3600, symbol="EURUSDm")]
    for i, name in enumerate(("Nasdaq100", "SP500")):
        d = run(cfg, gw, name, SIGNALS[name])
        assert d.approved, (name, d.reason)
        open_from_plan(gw, d, ticket=300 + i)
    d = run(cfg, gw, "DJI", SIGNALS["DJI"])
    assert check(d, "limits").status == "pass"                    # группа и общий лимит пропускают
    assert not d.approved and d.failed_check == "daily_budget" and d.reason_code == "daily_budget"
    v = check(d, "daily_budget").values
    assert v["loss_today"] == 15.0 and v["total"] > v["limit"] == 40.0


def test_group_mechanism_still_limits_when_set_to_one():
    cfg, gw = cfg_with(group_max=1, open_max=3), gw_cheap_margin()
    open_from_plan(gw, run(cfg, gw, "Nasdaq100", SIGNALS["Nasdaq100"]), ticket=400)
    d = run(cfg, gw, "SP500", SIGNALS["SP500"])
    assert not d.approved and d.reason_code == "correlation_group" and "us_indices" in d.reason


def test_example_config_values():
    cfg = make_cfg(exness=True)
    g = {x.name: x for x in cfg.correlation_groups}
    assert g["us_indices"].max_positions == 3 and g["us_indices"].symbols == ("Nasdaq100", "SP500", "DJI")
    assert g["metals"].max_positions == 1                          # металлы не менялись
    assert cfg.risk.max_open_positions == 3 and cfg.risk.max_positions_per_symbol == 1
    assert cfg.risk.max_trades_per_day == 6 and cfg.risk.daily_loss_limit_usd == 40
    assert (cfg.risk.risk_usd, cfg.risk.risk_usd_min, cfg.risk.risk_usd_max) == (10, 10, 20)


def test_report_still_counts_group_rejections(tmp_path):
    log = tmp_path / "bot.jsonl"
    cfg = make_cfg(lambda r: r["runtime"].update(log_file=str(log)), exness=True)
    recs = [{"ts": "2026-11-04T04:00:01.000+00:00", "type": "signal", "symbol": "SP500", "signal": "BUY"},
            {"ts": "2026-11-04T04:00:01.000+00:00", "type": "risk_decision", "symbol": "SP500",
             "approved": False, "reason_code": "correlation_group", "failed_check": "limits"}]
    log.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in recs) + "\n", encoding="utf-8")
    out = []
    run_report(cfg, 7, out.append, now=lambda: 1793836800.0)          # 2026-11-05 00:00 UTC
    text = "\n".join(out)
    assert "лимит группы" in text and "correlation_group" in text
