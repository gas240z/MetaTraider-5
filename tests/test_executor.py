"""Исполнение: успех, повторы только при requote/off quotes, сверка, kill-switch, сторож связи."""
import pytest

from fakes import FakeGateway, buy_signal, make_cfg, position
from bot import mt5const as C
from bot.executor import ConnectionWatchdog, Executor, KillSwitch
from bot.logger import JsonLogger
from bot.risk_engine import build_snapshot, evaluate
from bot.state import BotState, StateStore
from bot.types import BrokerResult, Signal


class Env:
    def __init__(self, tmp_path):
        self.cfg = make_cfg()
        self.gw = FakeGateway()
        self.state = BotState()
        self.store = StateStore(str(tmp_path / "state.json"))
        self.log = JsonLogger(str(tmp_path / "bot.jsonl"))
        self.events = []
        notify = lambda e, p, **kw: self.events.append((e, p))
        self.kill = KillSwitch(self.gw, self.cfg, self.store, self.state, self.log, notify)
        self.ex = Executor(self.gw, self.cfg, self.store, self.state, self.log, self.kill, notify,
                           sleep=lambda s: None)
        self.sig = buy_signal()
        self.reevals = 0

    def decide(self, allow_key=None):
        return evaluate(self.sig, build_snapshot(self.gw, self.cfg, "EURUSD"), self.state, self.cfg,
                        self.gw, allow_key=allow_key)

    def reevaluate(self, key):
        self.reevals += 1
        return self.decide(allow_key=key)

    def run(self):
        d = self.decide()
        assert d.approved, d.reason
        return self.ex.execute(self.sig, d, self.reevaluate)

    def event_names(self):
        return [e for e, _ in self.events]


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def test_open_success(env):
    r = env.run()
    assert r.status == "opened" and r.attempts == 1
    assert env.state.global_.trades_today == 1 and env.state.sym("EURUSD").trades_today == 1
    assert env.state.sym("EURUSD").last_signal_dir == "BUY"
    assert env.state.has_key("EURUSD", r.plan.key)
    assert "position_opened" in env.event_names()
    saved = env.store.load()
    assert saved.global_.trades_today == 1


def test_key_saved_before_send(env):
    seen = {}

    def capture(req):
        seen["key_saved"] = env.store.load().has_key("EURUSD", req["comment"])
        return BrokerResult(10006, "Rejected")

    env.gw.send_queue = [capture]
    env.run()
    assert seen["key_saved"] is True


def test_execute_requires_approved(env):
    env.state.global_.paused = True
    d = env.decide()
    with pytest.raises(ValueError):
        env.ex.execute(env.sig, d, env.reevaluate)


def test_requote_then_success_rechecks_risk(env):
    env.gw.send_queue = [BrokerResult(C.TRADE_RETCODE_REQUOTE, "Requote")]
    r = env.run()
    assert r.status == "opened" and r.attempts == 2
    assert env.reevals == 1 and len(r.decisions) == 2


def test_off_quotes_retries_limited(env):
    env.gw.send_queue = [BrokerResult(C.TRADE_RETCODE_PRICE_OFF, "Off quotes")] * 3
    r = env.run()
    assert r.status == "broker_error"
    assert r.attempts == 3                 # 1 + 2 повтора
    assert len(env.gw.sent) == 3


def test_non_retryable_error_no_retry(env):
    env.gw.send_queue = [BrokerResult(10019, "No money")]
    r = env.run()
    assert r.status == "broker_error" and r.attempts == 1 and env.reevals == 0
    assert "order_failed" in env.event_names()


def test_retry_rejected_by_risk(env):
    def requote_and_widen_spread(req):
        env.gw.ticks["EURUSD"] = env.gw.ticks["EURUSD"].__class__(1.08000, 1.08050, env.gw.ticks["EURUSD"].time, 1.0)
        return BrokerResult(C.TRADE_RETCODE_REQUOTE, "Requote")

    env.gw.send_queue = [requote_and_widen_spread]
    r = env.run()
    assert r.status == "rejected" and "spread" in r.detail
    assert len(env.gw.sent) == 1


def test_requote_but_actually_filled_is_detected(env):
    def filled_but_requote(req):
        env.gw.pos.append(position("EURUSD", volume=req["volume"], price_open=req["price"], sl=req["sl"],
                                   tp=req["tp"], comment=req["comment"], ticket=555))
        return BrokerResult(C.TRADE_RETCODE_REQUOTE, "Requote")

    env.gw.send_queue = [filled_but_requote]
    r = env.run()
    assert r.status == "opened" and r.position.ticket == 555
    assert len(env.gw.sent) == 1


def test_partial_fill_accepted_with_alert(env):
    from dataclasses import replace
    env.gw.position_tweak = lambda p: replace(p, volume=0.01)        # план 0.03, SL/TP верные
    r = env.run()
    assert r.status == "opened_partial" and r.position.volume == 0.01
    assert not env.state.global_.kill_switch.active
    assert "position_partial" in env.event_names() and "position_opened" in env.event_names()


def test_mismatch_volume_triggers_kill_switch(env):
    from dataclasses import replace
    env.gw.position_tweak = lambda p: replace(p, volume=p.volume * 2)  # больше плана
    r = env.run()
    assert r.status == "mismatch" and "объём" in r.detail
    ks = env.state.global_.kill_switch
    assert ks.active and "расхождение" in ks.reason
    assert ks.positions_closed is True and env.gw.pos == []
    assert "kill_switch" in env.event_names()


def test_mismatch_missing_sl(env):
    from dataclasses import replace
    env.gw.position_tweak = lambda p: replace(p, sl=0.0)
    assert env.run().status == "mismatch"


def test_mismatch_wrong_tp_and_direction(env):
    from dataclasses import replace
    env.gw.position_tweak = lambda p: replace(p, tp=p.tp + 0.001, direction=Signal.SELL)
    r = env.run()
    assert "TP" in r.detail and "направление" in r.detail


def test_mismatch_missing_tp_and_wrong_sl_symbol(env):
    from dataclasses import replace
    env.gw.position_tweak = lambda p: replace(p, tp=0.0, sl=p.sl - 0.001, symbol="GBPUSD")
    r = env.run()
    assert "нет TP" in r.detail and "SL" in r.detail and "символ" in r.detail


def test_position_not_found_triggers_kill(env):
    env.gw.position_tweak = lambda p: None
    r = env.run()
    assert r.status == "mismatch" and "не найдена" in r.detail
    assert env.state.global_.kill_switch.active


def test_kill_switch_trigger_once(env):
    env.gw.pos = [position("GBPUSD", magic=env.cfg.runtime.magic), position("EURUSD", ticket=2, price_open=1.08,
                                                                             sl=1.079, tp=1.085)]
    env.kill.trigger("тест")
    assert env.gw.pos == []
    assert len(env.gw.sent) == 2
    assert all("position" in r for r in env.gw.sent)
    assert env.gw.sent[0]["type"] == C.ORDER_TYPE_SELL      # закрытие BUY
    env.kill.trigger("повтор")
    assert env.state.global_.kill_switch.reason == "тест"
    assert env.store.load().global_.kill_switch.active


def test_kill_switch_closes_sell_with_buy(env):
    env.gw.pos = [position("GBPUSD", Signal.SELL, sl=1.302, tp=1.29)]
    env.kill.trigger("x")
    assert env.gw.sent[0]["type"] == C.ORDER_TYPE_BUY and env.gw.sent[0]["price"] == 1.30015


def test_kill_switch_close_failure_and_retry(env):
    env.gw.pos = [position("GBPUSD")]
    env.gw.send_queue = [BrokerResult(10018, "Market closed")]
    env.kill.trigger("x")
    assert env.state.global_.kill_switch.positions_closed is False
    env.gw.connected = False
    env.kill.retry_close_if_needed()          # нет связи -> не пытается
    assert len(env.gw.sent) == 1
    env.gw.connected = True
    env.kill.retry_close_if_needed()
    assert env.state.global_.kill_switch.positions_closed is True and env.gw.pos == []
    env.kill.retry_close_if_needed()          # уже закрыто -> ничего
    assert len(env.gw.sent) == 2


def test_kill_switch_no_connection(env):
    env.gw.raise_on_positions = True
    env.kill.trigger("связь")
    assert env.state.global_.kill_switch.positions_closed is False


def test_kill_switch_missing_symbol_data(env):
    env.gw.pos = [position("XAUUSD")]
    env.kill.trigger("x")
    assert env.state.global_.kill_switch.positions_closed is False


def test_watchdog():
    t = [0.0]
    w = ConnectionWatchdog(60, clock=lambda: t[0])
    assert w.update(True) is False and w.lost_for == 0.0
    assert w.update(False) is False
    t[0] = 60.0
    assert w.update(False) is False
    t[0] = 60.5
    assert w.update(False) is True and w.lost_for == 60.5
    assert w.update(True) is False
