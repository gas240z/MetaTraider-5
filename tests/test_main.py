"""Торговый цикл: полный путь сигнал -> риск -> ордер, изоляция символов, kill-switch, итоги."""
import json
from dataclasses import replace

import pytest

from builders import eurusd_buy_series, eurusd_flat_series
from fakes import BAR_TIME, SERVER_NOW, UTC_NOW, FakeGateway, deal, make_cfg, position
from bot import mt5const as C
from bot.logger import JsonLogger
from bot.main import (EXIT_KILL_SWITCH, EXIT_OK, Bot, BotBlocked, check_python, read_heartbeat,
                      write_heartbeat)
from bot.state import StateStore
from bot.symbols import StartupError
from bot.types import BrokerResult, TickInfo


class RecNotifier:
    def __init__(self):
        self.events = []
        self.local = []

    def notify(self, event, payload, throttle_key=None, telegram=True):
        self.events.append((event, payload, throttle_key))
        if not telegram:
            self.local.append(event)

    def names(self):
        return [e for e, _, _ in self.events]


class Env:
    def __init__(self, tmp_path, mutate=None):
        def m(raw):
            raw["runtime"]["state_file"] = str(tmp_path / "state" / "state.json")
            raw["runtime"]["log_file"] = str(tmp_path / "logs" / "bot.jsonl")
            if mutate:
                mutate(raw)
        self.cfg = make_cfg(m)
        self.gw = FakeGateway()
        self.gw.candles["EURUSD"] = eurusd_buy_series(BAR_TIME)
        self.store = StateStore(self.cfg.runtime.state_file)
        self.log = JsonLogger(self.cfg.runtime.log_file)
        self.n = RecNotifier()
        self.t = [0.0]
        self.bot = Bot(self.cfg, self.gw, self.store, self.log, self.n, sleep=lambda s: None,
                       clock=lambda: self.t[0], executor_sleep=lambda s: None,
                       utc_clock=lambda: UTC_NOW + self.t[0])

    def records(self, type_=None):
        try:
            recs = [json.loads(l) for l in open(self.cfg.runtime.log_file, encoding="utf-8")]
        except FileNotFoundError:
            return []
        return [r for r in recs if type_ is None or r["type"] == type_]

    def orders(self):
        return [r for r in self.gw.sent if "position" not in r]


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    e.bot.start()
    return e


# ---------------------------------------------------------------- startup

def test_start_blocked_by_kill_switch(tmp_path):
    e = Env(tmp_path)
    e.bot.state.global_.kill_switch.active = True
    e.bot.state.global_.kill_switch.reason = "3 стопа подряд"
    with pytest.raises(BotBlocked) as ex:
        e.bot.start()
    assert "unlock" in str(ex.value)


def test_start_runs_startup_checks(tmp_path):
    e = Env(tmp_path)
    e.gw.acc = replace(e.gw.acc, currency="EUR")
    with pytest.raises(StartupError) as ex:
        e.bot.start()
    assert "валюта счёта EUR, в конфиге USD" in ex.value.failures[0]


def test_first_start_ignores_old_deals(tmp_path):
    e = Env(tmp_path)
    e.gw.deal_list = [deal(i, C.DEAL_ENTRY_OUT, C.DEAL_REASON_SL, -10) for i in (5, 6, 7)]
    e.bot.start()
    assert e.bot.state.global_.last_deal_ticket == 7
    e.bot.run_cycle()
    assert e.bot.state.global_.consecutive_sl == 0 and not e.bot.kill.active
    assert "bot_started" in e.n.names()


# ---------------------------------------------------------------- happy path

def test_signal_to_open_position(env):
    assert env.bot.run_cycle() is True
    orders = env.orders()
    assert len(orders) == 1
    o = orders[0]
    assert o["symbol"] == "EURUSD" and o["type"] == C.ORDER_TYPE_BUY
    assert o["sl"] == 1.07680 and o["volume"] == 0.03 and o["comment"] == f"EURUSD|{BAR_TIME}|B"
    names = env.n.names()
    assert names.index("signal_found") < names.index("position_opened")
    dec = env.records("risk_decision")[0]
    assert dec["approved"] is True and [c["status"] for c in dec["checks"]] == ["pass"] * 12
    sig = [r for r in env.records("signal") if r["symbol"] == "EURUSD"][0]
    assert sig["signal"] == "BUY" and sig["pinbar"]["bullish"] is True
    st = env.store.load()
    assert st.global_.trades_today == 1 and st.sym("EURUSD").last_processed_bar_time == BAR_TIME


def test_same_bar_processed_once(env):
    env.bot.run_cycle()
    env.gw.pos = []                       # даже если позиция закрылась
    env.bot.run_cycle()
    env.bot.run_cycle()
    assert len(env.orders()) == 1


def test_no_signal_no_order(tmp_path):
    e = Env(tmp_path)
    e.gw.candles["EURUSD"] = eurusd_flat_series(BAR_TIME)
    e.bot.start()
    e.bot.run_cycle()
    assert e.orders() == [] and "signal_found" not in e.n.names()
    assert [r for r in e.records("signal") if r["symbol"] == "EURUSD"][0]["signal"] == "NONE"


def test_late_bar_skipped(env):
    for k in list(env.gw.ticks):
        env.gw.ticks[k] = replace(env.gw.ticks[k], time=SERVER_NOW + 120)   # прошло 121 с > 60
    env.bot.run_cycle()
    assert env.orders() == []
    skipped = [r for r in env.records("signal") if r.get("skipped")]
    assert skipped and "entry_window_sec" in skipped[0]["reason"]


def test_risk_rejection_notifies(env):
    env.gw.ticks["EURUSD"] = TickInfo(1.08000, 1.08030, SERVER_NOW, 1.0)    # спред 30 > 20
    env.bot.run_cycle()
    assert env.orders() == []
    ev = [p for e, p, _ in env.n.events if e == "order_rejected"][0]
    assert ev["check"] == "spread" and ev["symbol"] == "EURUSD"


def test_daily_loss_block_notified_once(env):
    env.gw.deal_list = [deal(100, C.DEAL_ENTRY_OUT, C.DEAL_REASON_TP, profit=-45.0)]
    env.bot.run_cycle()
    assert env.n.names().count("daily_loss_block") == 1
    assert env.bot.state.global_.daily_loss_blocked_day == "2026-10-19"
    assert env.orders() == []


# ---------------------------------------------------------------- isolation per symbol

def test_symbol_without_data_does_not_stop_others(env):
    # GBPUSD и USDJPY без свечей, EURUSD торгуется
    env.bot.run_cycle()
    assert len(env.orders()) == 1
    issues = [(p, k) for e, p, k in env.n.events if e == "symbol_issue"]
    assert {p["symbol"] for p, _ in issues} == {"GBPUSD", "USDJPY"}
    assert all(k for _, k in issues)       # с ключом троттлинга


def test_symbol_without_tick(env):
    env.gw.ticks.pop("GBPUSD")
    env.bot.run_cycle()
    assert any(e == "symbol_issue" and "тика" in p["reason"] for e, p, _ in env.n.events)
    assert len(env.orders()) == 1


def test_spread_spike_blocks_symbol_without_closing(env):
    env.gw.pos = [position("EURUSD", price_open=1.08, sl=1.079, tp=1.085)]
    env.gw.ticks["EURUSD"] = TickInfo(1.08000, 1.08070, SERVER_NOW, 1.0)   # 70 > 3*20
    env.bot.run_cycle()
    env.bot.run_cycle()
    assert env.n.names().count("spread_block") == 1
    assert env.bot.state.sym("EURUSD").spread_blocked_day == "2026-10-19"
    assert env.gw.sent == []               # позиция не закрывалась, ордеров нет
    assert not env.bot.kill.active


# ---------------------------------------------------------------- closed trades / kill-switch

def test_trade_closed_and_stop_streak_kill(env):
    env.gw.candles["EURUSD"] = eurusd_flat_series(BAR_TIME)
    env.gw.pos = [position("GBPUSD")]
    env.gw.deal_list = [deal(201, C.DEAL_ENTRY_OUT, C.DEAL_REASON_SL, -9.9),
                        deal(202, C.DEAL_ENTRY_OUT, C.DEAL_REASON_SL, -9.9)]
    assert env.bot.run_cycle() is True
    assert env.n.names().count("trade_closed") == 2 and not env.bot.kill.active
    env.gw.deal_list.append(deal(203, C.DEAL_ENTRY_OUT, C.DEAL_REASON_SL, -9.9))
    assert env.bot.run_cycle() is True
    assert env.bot.kill.active and "3 стопа подряд" in env.bot.state.global_.kill_switch.reason
    assert env.gw.pos == []                # позиции бота закрыты
    assert env.bot.run_cycle() is False    # бот завершает работу


def test_daily_summary_on_day_change(env):
    env.bot.state.global_.day = "2026-10-18"
    env.gw.deal_list = [
        deal(301, C.DEAL_ENTRY_IN, commission=-0.5, time=SERVER_NOW - 12 * 3600),
        deal(302, C.DEAL_ENTRY_OUT, C.DEAL_REASON_TP, 49.5, time=SERVER_NOW - 11 * 3600),
    ]
    env.bot.state.global_.last_deal_ticket = 302
    env.bot.run_cycle()
    p = [p for e, p, _ in env.n.events if e == "daily_summary"][0]
    assert p["day"] == "2026-10-18 (сервер)" and p["opened"] == 1 and p["closed"] == 1 and p["wins"] == 1
    assert p["profit"] == 49.0 and p["by_symbol"] == {"EURUSD": 49.0}
    assert env.bot.state.global_.day == "2026-10-19"


def test_connection_loss_kill_switch(env):
    env.gw.pos = [position("GBPUSD")]
    env.gw.connected = False
    env.t[0] = 0.0
    assert env.bot.run_cycle() is True and not env.bot.kill.active
    env.t[0] = 61.0
    assert env.bot.run_cycle() is True
    assert env.bot.kill.active and "нет связи" in env.bot.state.global_.kill_switch.reason
    env.gw.raise_on_positions = True               # без связи закрыть нельзя
    env.bot.run_cycle()
    assert env.bot.state.global_.kill_switch.positions_closed is False
    env.gw.raise_on_positions = False
    env.gw.connected = True
    assert env.bot.run_cycle() is False            # закрыл и останавливается
    assert env.gw.pos == []


def test_short_disconnect_skips_cycle(env):
    env.gw.connected = False
    env.t[0] = 10.0
    assert env.bot.run_cycle() is True
    assert env.orders() == [] and not env.bot.kill.active


def test_position_mismatch_halts(env):
    env.gw.position_tweak = lambda p: replace(p, volume=0.05)     # больше плана
    env.bot.run_cycle()
    assert env.bot.kill.active and "position_mismatch" in env.n.names()
    assert env.bot.run_cycle() is False


# ---------------------------------------------------------------- run loop

def test_run_unhandled_exception_triggers_kill_and_exits(tmp_path):
    e = Env(tmp_path)

    def boom(*a, **k):
        raise RuntimeError("неожиданно")

    e.gw.closed_candles = boom
    code = e.bot.run(max_cycles=5)
    assert code == EXIT_KILL_SWITCH
    assert e.bot.kill.active and "необработанная ошибка" in e.bot.state.global_.kill_switch.reason
    assert any(r.get("event") == "unhandled_exception" and "Traceback" in r["traceback"]
               for r in e.records("error"))
    assert "error" in e.n.names() and "bot_stopped" in e.n.names()
    assert read_heartbeat(e.cfg.runtime.state_file)["status"] == "stopped"


def test_run_normal_cycles(tmp_path):
    e = Env(tmp_path)
    code = e.bot.run(max_cycles=3)
    assert code == EXIT_OK and len(e.orders()) == 1
    assert read_heartbeat(e.cfg.runtime.state_file)["status"] == "stopped"


def test_run_keyboard_interrupt(tmp_path):
    e = Env(tmp_path)

    def stop(_):
        raise KeyboardInterrupt

    e.bot.sleep = stop
    assert e.bot.run() == EXIT_OK
    assert any(r.get("event") == "stopped_by_user" for r in e.records("event"))


def test_heartbeat_roundtrip(tmp_path):
    p = str(tmp_path / "s" / "state.json")
    assert read_heartbeat(p) is None
    write_heartbeat(p, "running")
    hb = read_heartbeat(p)
    assert hb["status"] == "running" and hb["pid"] > 0


def test_check_python_ok():
    check_python()



# ---------------------------------------------------------------- подробный журнал проверок

def test_bar_check_journal_signal_detail(env):
    env.bot.run_cycle()
    p = [p for e, p, _ in env.n.events if e == "bar_check" and p["symbol"] == "EURUSD"][0]
    assert "bar_check" in env.n.local                     # только журнал, не Telegram
    assert p["результат"] == "СИГНАЛ BUY" and p["причина"] == "все условия BUY выполнены"
    assert p["RSI(14)"].startswith("23.64 — в зоне BUY 20–30")
    assert " сервер (ПК " in p["свеча"] and p["OHLC"].startswith("O 1.07990")
    assert p["нижняя тень"].startswith("97% (для BUY нужно ≥ 66%: да")
    assert p["бычий pinbar"] == "да" and p["медвежий pinbar"] == "нет"
    assert p["ATR-фильтр"] == "выключен"


def test_bar_check_journal_no_signal_and_atr_on(tmp_path):
    e = Env(tmp_path, mutate=lambda r: r["strategy"].update(atr_filter_enabled=True))
    e.gw.candles["EURUSD"] = eurusd_flat_series(BAR_TIME)
    e.bot.start()
    e.bot.run_cycle()
    p = [p for ev, p, _ in e.n.events if ev == "bar_check" and p["symbol"] == "EURUSD"][0]
    assert p["результат"] == "сигнала нет" and "RSI вне зон" in p["причина"]
    assert "вне зон (20–30 / 70–80)" in p["RSI(14)"]
    assert p["ATR-фильтр"].startswith("ATR(14)") and "размах ≥ 1×ATR" in p["ATR-фильтр"]


def test_bar_check_journal_skipped_bar(env):
    for k in list(env.gw.ticks):
        env.gw.ticks[k] = replace(env.gw.ticks[k], time=SERVER_NOW + 120)
    env.bot.run_cycle()
    p = [p for e, p, _ in env.n.events if e == "bar_check" and p["symbol"] == "EURUSD"][0]
    assert p["результат"] == "пропущена" and "закрылась" in p["причина"]


def test_bar_check_payload_insufficient_data():
    from bot.main import bar_check_payload
    from bot.signal_engine import evaluate
    from builders import params
    r = evaluate(eurusd_flat_series(BAR_TIME)[:3], params())
    p = bar_check_payload("EURUSD", r, params(), 5)
    assert p["причина"] == "мало истории для расчёта" and "детали" in p
