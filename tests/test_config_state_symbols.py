"""Конфиг, state, проверки при старте, логгер."""
import json
import os

import pytest

from fakes import SERVER_NOW, FakeGateway, make_cfg, raw_example, spec
from bot import mt5const as C
from bot.config import ConfigError, Session, load_config, load_env_file, parse_config
from bot.logger import MASK, JsonLogger, redact
from bot.mt5_gateway import gmt_offset_minutes, minute_of_day, server_day
from bot.state import MAX_KEYS_PER_SYMBOL, BotState, StateStore
from bot.symbols import StartupError, startup_checks


# ---------------------------------------------------------------- config

def test_example_config_loads():
    cfg = make_cfg()
    assert cfg.mode == "DEMO" and cfg.live_enabled is False
    assert sorted(cfg.enabled_symbols()) == ["EURUSD", "GBPUSD", "USDJPY"]
    assert cfg.strategy.atr_filter_enabled is False
    assert cfg.signal_params("EURUSD", 1e-5).atr_filter is False
    assert "SP500" not in cfg.symbols
    sp = cfg.symbols["Nasdaq100"]
    assert sp.broker_symbol == "NAS100" and sp.session.text == "16:30-22:45"
    assert cfg.symbols["EURUSD"].session.text == "08:00-20:00"      # из defaults
    assert cfg.symbols["EURUSD"].max_trades_per_day == 3
    assert [g.name for g in cfg.groups_of("Nasdaq100")] == ["us_indices"]
    assert cfg.correlation_groups[0].symbols == ("Nasdaq100", "DJI")
    assert cfg.groups_of("EURUSD") == ()
    p = cfg.signal_params("Nasdaq100", 0.01)
    assert p.point == 0.01 and p.wick_min_ratio == 0.66 and p.rsi_buy_zone == (20, 30)


def test_load_config_from_file(tmp_path):
    import yaml
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump(raw_example()), encoding="utf-8")
    assert load_config(str(path)).account_currency == "USD"


def _bad(mutate, text):
    raw = raw_example()
    mutate(raw)
    with pytest.raises(ConfigError) as e:
        parse_config(raw)
    assert text in str(e.value)


@pytest.mark.parametrize("mutate,text", [
    (lambda r: r.update(mode="LIVE"), "live_enabled"),
    (lambda r: r.update(mode="PAPER"), "mode"),
    (lambda r: r.update(live_enabled="yes"), "live_enabled"),
    (lambda r: r.update(extra=1), "неизвестные"),
    (lambda r: r["risk"].update(risk_usd=25), "risk_usd"),
    (lambda r: r["risk"].update(order_retries=3), "order_retries"),
    (lambda r: r["risk"].pop("margin_buffer_pct"), "не заданы"),
    (lambda r: r["risk"].update(typo=1), "неизвестные"),
    (lambda r: r["risk"].update(max_open_positions=1.5), "целое"),
    (lambda r: r["risk"].update(daily_loss_limit_usd="40"), "число"),
    (lambda r: r["risk"].update(daily_loss_limit_usd=0), "> 0"),
    (lambda r: r["symbols"]["EURUSD"].pop("sl_buffer_points"), "sl_buffer_points"),
    (lambda r: r["defaults"].update(max_spread_points=20), "только у символа"),
    (lambda r: r["symbols"]["EURUSD"].update(session="8:00-20:00"), "ЧЧ:ММ"),
    (lambda r: r["symbols"]["EURUSD"].update(session="10:00-10:00"), "пустой"),
    (lambda r: r["symbols"]["EURUSD"].update(session="25:00-26:00"), "некорректное"),
    (lambda r: r["symbols"]["EURUSD"].update(timeframe="H2"), "timeframe"),
    (lambda r: r["symbols"]["EURUSD"].update(enabled="on"), "enabled"),
    (lambda r: r["symbols"]["EURUSD"].update(broker_symbol=" "), "пусто"),
    (lambda r: r["symbols"]["GBPUSD"].update(broker_symbol="EURUSD"), "уже используется"),
    (lambda r: r["symbols"]["EURUSD"].update(foo=1), "неизвестные"),
    (lambda r: r["symbols"].update(X="bad"), "секция"),
    (lambda r: r.update(symbols={}), "хотя бы один"),
    (lambda r: [s.update(enabled=False) for s in r["symbols"].values()], "enabled: true"),
    (lambda r: r["correlation_groups"]["us_indices"].update(symbols=["Nasdaq100", "DAX"]), "DAX"),
    (lambda r: r.update(correlation_groups=[1]), "correlation_groups"),
    (lambda r: r["strategy"].update(rsi_price="open"), "close"),
    (lambda r: r["strategy"].update(pinbar_wick_min_ratio=1.0), "< 1"),
    (lambda r: r["strategy"].update(history_bars=10), "history_bars"),
    (lambda r: r["strategy"].update(rsi_buy_zone=[20, 75]), "пересекаются"),
    (lambda r: r["strategy"].update(rsi_buy_zone=[30, 20]), "границы"),
    (lambda r: r["strategy"].update(rsi_buy_zone=20), "[нижняя"),
    (lambda r: r.update(defaults=[1]), "defaults"),
    (lambda r: r.update(runtime=None), "runtime"),
    (lambda r: [r["defaults"].pop("session"), r["symbols"]["EURUSD"].pop("session", None)], "session"),
    (lambda r: r["kill_switch"].update(spread_multiplier=1.0), "> 1"),
])
def test_config_validation(mutate, text):
    _bad(mutate, text)


def test_config_root_must_be_mapping():
    with pytest.raises(ConfigError):
        parse_config([1, 2])


def test_atr_filter_flag_default_and_validation():
    raw = raw_example()
    raw["strategy"].pop("atr_filter_enabled")
    assert parse_config(raw).strategy.atr_filter_enabled is True        # нет ключа -> ATR включён
    _bad(lambda r: r["strategy"].update(atr_filter_enabled="no"), "atr_filter_enabled")
    on = make_cfg(lambda r: r["strategy"].update(atr_filter_enabled=True))
    assert on.signal_params("EURUSD", 1e-5).atr_filter is True


def test_live_with_flag_ok():
    cfg = make_cfg(lambda r: r.update(mode="LIVE", live_enabled=True))
    assert cfg.mode == "LIVE"


def test_session_contains_and_wrap():
    s = Session.parse("08:00-20:00")
    assert s.contains(480) and s.contains(1199) and not s.contains(1200) and not s.contains(479)
    w = Session.parse("22:00-02:00")
    assert w.contains(23 * 60) and w.contains(60) and not w.contains(3 * 60)
    assert Session.parse("00:00-24:00").contains(1439)


def test_load_env_file(tmp_path, monkeypatch):
    p = tmp_path / ".env"
    p.write_text("# c\nFOO_TEST_X='abc'\nEXISTING_TEST_Y=new\nbadline\n\n", encoding="utf-8")
    monkeypatch.setenv("EXISTING_TEST_Y", "old")
    monkeypatch.delenv("FOO_TEST_X", raising=False)
    load_env_file(str(p))
    assert os.environ["FOO_TEST_X"] == "abc" and os.environ["EXISTING_TEST_Y"] == "old"
    load_env_file(str(tmp_path / "missing.env"))


# ---------------------------------------------------------------- state

def test_state_roundtrip_and_atomic(tmp_path):
    store = StateStore(str(tmp_path / "s" / "state.json"))
    assert store.load().global_.day is None
    st = BotState()
    st.global_.kill_switch.active = True
    st.add_key("EURUSD", "k1")
    st.sym("SP500").spread_blocked_day = "2026-10-19"
    store.save(st)
    assert [f for f in os.listdir(tmp_path / "s") if f.endswith(".tmp")] == []
    st2 = store.load()
    assert st2.global_.kill_switch.active and st2.has_key("EURUSD", "k1")
    assert st2.is_spread_blocked("SP500", "2026-10-19")
    data = json.loads((tmp_path / "s" / "state.json").read_text(encoding="utf-8"))
    assert set(data) == {"version", "global", "symbols"}


def test_state_save_failure_cleans_tmp(tmp_path, monkeypatch):
    store = StateStore(str(tmp_path / "state.json"))

    def boom(*a, **k):
        raise OSError("disk")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        store.save(BotState())
    assert os.listdir(tmp_path) == []


def test_roll_day_resets_counters_not_kill_switch():
    st = BotState()
    st.roll_day("2026-10-18")
    st.record_trade("EURUSD")
    st.global_.consecutive_sl = 2
    st.global_.kill_switch.active = True
    assert st.roll_day("2026-10-18") is False
    assert st.roll_day("2026-10-19") is True
    assert st.global_.trades_today == 0 and st.sym("EURUSD").trades_today == 0
    assert st.global_.consecutive_sl == 2 and st.global_.kill_switch.active


def test_keys_capped():
    st = BotState()
    for i in range(MAX_KEYS_PER_SYMBOL + 10):
        st.add_key("EURUSD", f"k{i}")
    st.add_key("EURUSD", f"k{MAX_KEYS_PER_SYMBOL + 9}")
    keys = st.sym("EURUSD").idempotency_keys
    assert len(keys) == MAX_KEYS_PER_SYMBOL and keys[-1] == f"k{MAX_KEYS_PER_SYMBOL + 9}"


def test_state_from_dict_ignores_unknown_fields():
    st = BotState.from_dict({"global": {"paused": True, "future_field": 1},
                             "symbols": {"EURUSD": {"trades_today": 2, "x": 1}}})
    assert st.global_.paused and st.sym("EURUSD").trades_today == 2


# ---------------------------------------------------------------- startup checks

def read_log(path):
    return [json.loads(l) for l in open(path, encoding="utf-8")]


@pytest.fixture
def log(tmp_path):
    return JsonLogger(str(tmp_path / "bot.jsonl"))


def test_startup_ok_logs_specs_and_server_time(log):
    cfg = make_cfg()
    gw = FakeGateway()
    specs = startup_checks(gw, cfg, log, utc_now=lambda: SERVER_NOW - 3 * 3600 - 1)
    assert sorted(specs) == ["EURUSD", "GBPUSD", "USDJPY"]
    recs = read_log(log.path)
    st = [r for r in recs if r["type"] == "startup_server_time"][0]
    assert st["gmt_offset_minutes"] == 180 and st["gmt_offset"] == "GMT+03:00"
    sym = [r for r in recs if r["type"] == "startup_symbol" and r["symbol"] == "EURUSD"][0]
    assert sym["spec"]["point"] == 1e-5 and sym["spread_points"] == 10
    assert sym["sl_buffer_price"] == pytest.approx(0.0002)


def test_startup_negative_offset_and_stale(log):
    assert gmt_offset_minutes(SERVER_NOW, SERVER_NOW + 5 * 3600) == -300
    assert gmt_offset_minutes(SERVER_NOW, SERVER_NOW + 5 * 3600 + 1000) is None
    cfg = make_cfg()
    startup_checks(FakeGateway(), cfg, log, utc_now=lambda: SERVER_NOW + 99999)
    st = [r for r in read_log(log.path) if r["type"] == "startup_server_time"][0]
    assert st["gmt_offset_minutes"] is None and "не определено" in st["note"]


def test_startup_no_ticks(log):
    gw = FakeGateway()
    gw.ticks = {}
    startup_checks(gw, make_cfg(), log)
    st = [r for r in read_log(log.path) if r["type"] == "startup_server_time"][0]
    assert "нет тиков" in st["note"]


@pytest.mark.parametrize("mutate,text", [
    (lambda g: setattr(g, "connected", False), "не подключён"),
    (lambda g: setattr(g, "algo_allowed", False), "Algo Trading"),
    (lambda g: setattr(g, "acc", None), "account_info"),
    (lambda g: setattr(g, "acc", g.acc.__class__(**{**g.acc.__dict__, "trade_allowed": False})), "брокером"),
    (lambda g: setattr(g, "acc", g.acc.__class__(**{**g.acc.__dict__, "trade_expert": False})), "экспертами"),
    (lambda g: setattr(g, "acc", g.acc.__class__(**{**g.acc.__dict__, "currency": "EUR"})), "валюта"),
    (lambda g: setattr(g, "acc", g.acc.__class__(**{**g.acc.__dict__, "trade_mode": 2})), "не демо"),
    (lambda g: g.specs.pop("GBPUSD"), "не найден"),
    (lambda g: g.specs.__setitem__("GBPUSD", spec("GBPUSD", "GBPUSD", visible=False)), "Market Watch"),
    (lambda g: g.specs.__setitem__("GBPUSD", spec("GBPUSD", "GBPUSD", trade_mode=3)), "trade_mode"),
    (lambda g: g.specs.__setitem__("GBPUSD", spec("GBPUSD", "GBPUSD", volume_step=0.0)), "volume"),
])
def test_startup_failures(log, mutate, text):
    gw = FakeGateway()
    mutate(gw)
    with pytest.raises(StartupError) as e:
        startup_checks(gw, make_cfg(), log)
    assert any(text in f for f in e.value.failures)
    assert any(r["type"] == "startup_failed" for r in read_log(log.path))


def test_live_on_demo_warns(log):
    cfg = make_cfg(lambda r: r.update(mode="LIVE", live_enabled=True))
    startup_checks(FakeGateway(), cfg, log)
    assert any(r.get("event") == "live_on_demo_account" for r in read_log(log.path))


# ---------------------------------------------------------------- time helpers & logger

def test_time_helpers():
    assert server_day(SERVER_NOW) == "2026-10-19"
    assert minute_of_day(SERVER_NOW) == 600


def test_logger_redacts_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:SECRET")
    log = JsonLogger(str(tmp_path / "l.jsonl"))
    log.log("event", message="url https://api/bot123:SECRET/send", chat_id="42", nested={"api_token": "x"})
    rec = read_log(log.path)[0]
    assert "SECRET" not in json.dumps(rec)
    assert rec["chat_id"] == MASK and rec["nested"]["api_token"] == MASK


def test_logger_serializes_dataclasses_enums_and_rotates(tmp_path):
    from bot.types import Signal
    log = JsonLogger(str(tmp_path / "l.jsonl"), max_bytes=200, backups=2)
    for i in range(10):
        log.log("event", s=Signal.BUY, spec=spec("EURUSD", "EURUSD"), t=(1, 2), nan=float("nan"), o=object())
    assert os.path.exists(str(tmp_path / "l.jsonl.1"))
    assert not os.path.exists(str(tmp_path / "l.jsonl.3"))
    rec = read_log(str(tmp_path / "l.jsonl"))[-1]
    assert rec["s"] == "BUY" and rec["spec"]["point"] == 1e-5 and rec["nan"] == "nan"


def test_redact_list_and_plain():
    assert redact(["a", {"password": "p"}], {"zzz"}) == ["a", {"password": MASK}]
    assert redact(5, set()) == 5
