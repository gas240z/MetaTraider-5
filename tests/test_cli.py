"""CLI: check (только чтение, без order_send) и unlock."""
import json
import time
from dataclasses import replace

import pytest

from builders import eurusd_buy_series, to_market, bearish_pin_after, uptrend
from fakes import BAR_TIME, SERVER_NOW, FakeGateway, make_cfg, spec
from bot.cli import run_check, run_unlock
from bot.logger import JsonLogger
from bot.main import write_heartbeat
from bot.state import BotState, StateStore
from bot.tables import kv, table
from bot.types import BrokerResult


def capture():
    lines = []
    return lines, lambda s: lines.append(s)


def gw_with_data():
    gw = FakeGateway()
    gw.candles["EURUSD"] = eurusd_buy_series(BAR_TIME)
    gw.candles["NAS100"] = to_market(bearish_pin_after(uptrend()), 21000.0, 0.25, BAR_TIME, 2)
    return gw


def test_check_full_report_read_only():
    gw = gw_with_data()
    lines, out = capture()
    code = run_check(gw, make_cfg(), out, utc_now=lambda: SERVER_NOW - 3 * 3600)
    text = "\n".join(lines)
    assert code == 0
    assert gw.sent == []                                   # ни одного order_send
    assert len(gw.checked) >= 2                            # пробные order_check
    for needle in ("Тип счёта", "DEMO", "USD / USD", "GMT+03:00", "IOC -> IOC", "10 / 20 (50%)",
                   "order_calc_profit", "SIGNAL_BUY", "SIGNAL_SELL", "БЫЧИЙ", "МЕДВЕЖИЙ",
                   "1.07680", "OK 0 Done", "Пройдены"):
        assert needle in text, needle
    assert "нет закрытых свечей" in text                    # GBPUSD без данных


def test_check_reports_failures_and_mismatch():
    gw = gw_with_data()
    gw.acc = replace(gw.acc, currency="EUR", trade_mode=2)
    gw.specs.pop("NAS100")
    lines, out = capture()
    code = run_check(gw, make_cfg(), out, utc_now=lambda: SERVER_NOW + 99999)
    text = "\n".join(lines)
    assert code == 1
    assert "EUR / USD" in text and "REAL" in text and "НЕ НАЙДЕН" in text
    assert "валюта счёта EUR, в конфиге USD" in text and "не демо" in text
    assert "не определено" in text


def test_check_edge_rows():
    gw = gw_with_data()
    gw.ticks.pop("NAS100")                                        # нет тика
    gw.ticks["EURUSD"] = replace(gw.ticks["EURUSD"], bid=1.07500, ask=1.07510)   # BUY: цена за SL
    gw.check_result = BrokerResult(10019, "No money")
    gw.specs["EURUSD"] = spec("EURUSD", "EURUSD", visible=False)
    lines, out = capture()
    run_check(gw, make_cfg(), out)
    text = "\n".join(lines)
    assert "цена уже за SL" in text and "нет тика" in text and "ОШИБКА 10019" in text
    assert "visible=False" in text


def test_check_sizing_refusal_and_no_account():
    gw = gw_with_data()
    gw.specs["EURUSD"] = spec("EURUSD", "EURUSD", volume_min=5.0, volume_step=1.0)
    gw.margin_per_lot["EURUSD"] = None
    gw.acc = None
    gw.ticks = {"EURUSD": gw.ticks["EURUSD"]}
    lines, out = capture()
    assert run_check(gw, make_cfg(), out) == 1
    text = "\n".join(lines)
    assert "отказ: min_lot_risk: min лот" in text and "недоступен" in text


# ---------------------------------------------------------------- unlock

@pytest.fixture
def cfg(tmp_path):
    return make_cfg(lambda r: r["runtime"].update(state_file=str(tmp_path / "state" / "state.json"),
                                                  log_file=str(tmp_path / "logs" / "bot.jsonl")))


def locked(cfg):
    store = StateStore(cfg.runtime.state_file)
    st = BotState()
    st.global_.kill_switch.active = True
    st.global_.kill_switch.reason = "3 стопа подряд"
    st.global_.kill_switch.positions_closed = True
    st.global_.consecutive_sl = 3
    store.save(st)
    return store


def test_unlock_nothing(cfg):
    lines, out = capture()
    assert run_unlock(cfg, True, out) == 0 and "нет" in lines[0]


def test_unlock_requires_confirm(cfg):
    store = locked(cfg)
    lines, out = capture()
    assert run_unlock(cfg, False, out) == 1
    assert store.load().global_.kill_switch.active
    assert "--confirm" in lines[-1] and "3 стопа подряд" in lines[0]


def test_unlock_confirmed(cfg):
    store = locked(cfg)
    log = JsonLogger(cfg.runtime.log_file)
    events = []
    lines, out = capture()
    assert run_unlock(cfg, True, out, log=log, notify=lambda e, p: events.append(e)) == 0
    st = store.load()
    assert not st.global_.kill_switch.active and st.global_.consecutive_sl == 0
    assert events == ["kill_switch_unlocked"]
    rec = [json.loads(l) for l in open(cfg.runtime.log_file, encoding="utf-8")][-1]
    assert rec["event"] == "kill_switch_unlocked" and rec["previous_reason"] == "3 стопа подряд"


def test_unlock_refused_while_bot_running(cfg):
    store = locked(cfg)
    write_heartbeat(cfg.runtime.state_file, "kill_switch")
    lines, out = capture()
    assert run_unlock(cfg, True, out) == 2
    assert store.load().global_.kill_switch.active
    # устаревший heartbeat не мешает
    assert run_unlock(cfg, True, out, now=lambda: time.time() + 60) == 0


def test_tables():
    t = table(["a", "bb"], [[1, None], [True, "xyz"]])
    assert "| да | xyz |" in t and "—" in t
    assert "Параметр" in kv([["k", "v"]])


# ---------------------------------------------------------------- check: Exness, сессии, min лот

def _exness_check(tmp_path, sessions_json=None, generated="2026.10.18 12:00:00", netting=False):
    from test_exness import exness_gw
    from bot import mt5const as C
    gw = exness_gw()
    for b in ("EURUSDm", "XAUUSDm", "US30m"):
        base = {"EURUSDm": 1.08, "XAUUSDm": 2650.0, "US30m": 45000.0}[b]
        unit = {"EURUSDm": 0.00002, "XAUUSDm": 6.0, "US30m": 10.0}[b]
        gw.candles[b] = to_market(uptrend(), base, unit, BAR_TIME, {"EURUSDm": 5, "XAUUSDm": 3, "US30m": 1}[b])
    if netting:
        gw.acc = replace(gw.acc, margin_mode=C.ACCOUNT_MARGIN_MODE_RETAIL_NETTING)
    if sessions_json is not None:
        f = tmp_path / "MQL5" / "Files" / "metatraider_sessions.json"
        f.parent.mkdir(parents=True)
        f.write_text(json.dumps({"format": 1, "generated_gmt": generated, "symbols": sessions_json}), encoding="utf-8")
        gw.data_path = str(tmp_path)
    cfg = make_cfg(exness=True)
    lines, out = capture()
    run_check(gw, cfg, out, utc_now=lambda: SERVER_NOW - 3 * 3600)
    return "\n".join(lines)


WEEK = ("mon", "tue", "wed", "thu", "fri")


def test_check_exness_contract_volume_min_and_min_lot_verdict(tmp_path):
    text = _exness_check(tmp_path)
    assert "contract" in text and "5000" in text                       # contract_size XAG
    assert "Риск минимального лота при SL = 1 × ATR(14) H1" in text
    assert "торгуем" in text and "отклоняется по min_lot_risk" in text  # XAU с большим ATR
    assert "200 / 700 (29%)" in text                                     # спред XAU в пунктах и %
    assert "Файл скрипта не найден" in text


def test_check_sessions_table_from_script_with_conflict_and_baku(tmp_path):
    sess = {"EURUSDm": {d: [["00:00", "24:00"]] for d in WEEK},
            "XAUUSDm": {d: [["01:05", "24:00"]] for d in WEEK}}
    text = _exness_check(tmp_path, sess)
    assert "Окно config (сервер)" in text and "Брокер (Баку)" in text
    assert "пн–пт 00:00–24:00; сб, вс закрыто" in text
    assert "скрипт, файлу 0 дн." in text or "скрипт, файлу 1 дн." in text
    assert "окно включает неторговые часы: пн,вт,ср,чт,пт 01:00–01:05" in text
    assert "Предупреждения" in text and "XAUUSD: окно 01:00-24:00 включает неторговые часы" in text


def test_check_stale_sessions_file_and_netting_warning(tmp_path):
    sess = {"EURUSDm": {d: [["00:00", "24:00"]] for d in WEEK}}
    text = _exness_check(tmp_path, sess, generated="2026.08.01 00:00:00", netting=True)
    assert "старше 30 дн." in text and "УСТАРЕЛ" in text
    assert "неттинг (NETTING)" in text and "неттинг" in text.split("Предупреждения")[1].lower()


def test_check_24h_window_and_stops_side_row(tmp_path):
    from test_exness import exness_gw
    gw = exness_gw()
    # BUY: свеча с low чуть ниже ask, но SL окажется выше bid из-за широкого спреда
    from builders import to_market, uptrend
    gw.candles["XAGUSDm"] = to_market(uptrend(), 31.0, 0.0001, BAR_TIME, 3)
    last = gw.candles["XAGUSDm"][-1]
    gw.ticks["XAGUSDm"] = replace(gw.ticks["XAGUSDm"], bid=round(last.low - 0.080, 3), ask=round(last.low + 0.100, 3))   # SL = low − 0.060
    lines, out = capture()
    run_check(gw, make_cfg(exness=True), out, utc_now=lambda: SERVER_NOW - 3 * 3600)
    text = "\n".join(lines)
    assert "круглосуточно" in text and "04:00–04:00" not in text
    assert "с неверной стороны от bid" in text
