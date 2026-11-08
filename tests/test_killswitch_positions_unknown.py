"""Kill-switch: терминал не ответил на запрос позиций (positions_get -> None) = статус НЕИЗВЕСТЕН.

Закрытие при этом не подтверждается: блокировка остаётся, повтор идёт существующим механизмом
(retry_close_if_needed каждый цикл и close_positions при старте). Пустой список [] — позиций реально нет.
"""
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from builders import eurusd_buy_series
from fakes import BAR_TIME, UTC_NOW, FakeGateway, make_cfg, position
from bot import executor as executor_mod
from bot import mt5const as C
from bot.logger import JsonLogger
from bot.main import Bot, BotBlocked
from bot.mt5_gateway import MT5Gateway
from bot.state import StateStore
from bot.types import BrokerResult
from test_main import RecNotifier

MAGIC = 20261019
UNKNOWN_EVENT = "kill_switch_positions_unknown"


# ======================================================================
# Настоящий MT5Gateway с подставным объектом терминала
# ======================================================================

def _mt5_pos(ticket, magic, symbol="EURUSD"):
    return SimpleNamespace(ticket=ticket, symbol=symbol, type=C.POSITION_TYPE_BUY, volume=0.1, price_open=1.08,
                           sl=1.07, tp=1.10, profit=0.0, magic=magic, comment="k", time=1)


class FakeTerminal:
    """positions_get() отдаёт ответы по очереди (последний повторяется)."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = 0

    def positions_get(self):
        self.calls += 1
        return self.answers[min(self.calls, len(self.answers)) - 1]


def _gateway(*answers):
    gw = MT5Gateway.__new__(MT5Gateway)          # без подключения к настоящему терминалу
    gw.mt5 = FakeTerminal(*answers)
    return gw


def test_gateway_none_means_unknown():
    gw = _gateway(None)
    assert gw.positions_or_unknown(MAGIC) is None
    assert _gateway(None).positions(MAGIC) == []             # старый метод не изменился


def test_gateway_empty_tuple_means_no_positions():
    assert _gateway(()).positions_or_unknown(MAGIC) == []


def test_gateway_only_foreign_magic_means_no_positions():
    assert _gateway((_mt5_pos(1, 999), _mt5_pos(2, 777))).positions_or_unknown(MAGIC) == []


def test_gateway_bot_positions_returned():
    gw = _gateway((_mt5_pos(1, 999), _mt5_pos(5, MAGIC), _mt5_pos(6, MAGIC)))
    got = gw.positions_or_unknown(MAGIC)
    assert [p.ticket for p in got] == [5, 6] and gw.mt5.calls == 2


def test_gateway_bot_positions_but_repeat_request_empty_is_unknown():
    gw = _gateway((_mt5_pos(5, MAGIC),), None)               # второй запрос не ответил
    assert gw.positions_or_unknown(MAGIC) is None
    gw2 = _gateway((_mt5_pos(5, MAGIC),), ())                # или вернул пусто
    assert gw2.positions_or_unknown(MAGIC) is None


# ======================================================================
# Заглушка терминала с новым методом (подкласс, fakes.py не меняется)
# ======================================================================

class UnknownGateway(FakeGateway):
    """unknown=True: терминал не отдаёт список позиций (как MT5 при positions_get() == None):
    старый positions() тогда возвращает [] (как MT5Gateway), новый — None."""

    def __init__(self):
        super().__init__()
        self.unknown = False
        self.unknown_calls = 0

    def positions(self, magic):
        return [] if self.unknown else super().positions(magic)

    def positions_or_unknown(self, magic):
        self.unknown_calls += 1
        return None if self.unknown else super().positions(magic)


class KEnv:
    def __init__(self, tmp_path, gw=None):
        def m(raw):
            raw["runtime"]["state_file"] = str(tmp_path / "state" / "state.json")
            raw["runtime"]["log_file"] = str(tmp_path / "logs" / "bot.jsonl")
        self.cfg = make_cfg(m)
        self.gw = gw or UnknownGateway()
        self.gw.candles["EURUSD"] = eurusd_buy_series(BAR_TIME)
        self.n = RecNotifier()
        self.t = [0.0]
        self.bot = self.new_bot()

    def new_bot(self):
        return Bot(self.cfg, self.gw, StateStore(self.cfg.runtime.state_file), JsonLogger(self.cfg.runtime.log_file),
                   self.n, sleep=lambda s: None, clock=lambda: self.t[0], executor_sleep=lambda s: None,
                   utc_clock=lambda: UTC_NOW + self.t[0])

    def events(self, name):
        return [p for e, p, _ in self.n.events if e == name]

    def log_events(self, name):
        try:
            return [json.loads(l) for l in open(self.cfg.runtime.log_file, encoding="utf-8")
                    if json.loads(l).get("event") == name]
        except FileNotFoundError:
            return []

    def saved_ks(self):
        return json.load(open(self.cfg.runtime.state_file, encoding="utf-8"))["global"]["kill_switch"]


def _trigger_with_open_position(e):
    e.bot.start()
    e.gw.pos = [position("GBPUSD", ticket=77)]
    e.gw.unknown = True
    e.bot.kill.trigger("проверка")


# ---------------------------------------------------------------- ключевые сценарии

def test_none_on_trigger_not_confirmed_block_stays_one_alert_retry(tmp_path):
    e = KEnv(tmp_path)
    _trigger_with_open_position(e)
    ks = e.bot.state.global_.kill_switch
    assert ks.active and ks.positions_closed is False and e.saved_ks()["positions_closed"] is False
    assert e.gw.pos                                            # позиция не закрыта и не «забыта»
    assert len(e.events(UNKNOWN_EVENT)) == 1
    assert e.events(UNKNOWN_EVENT)[0]["reason"] == "статус позиций неизвестен, закрытие не подтверждено"
    assert e.events("kill_switch_close") == []                 # ложного «закрыто» нет
    calls = e.gw.unknown_calls
    assert e.bot.run_cycle() is True                           # бот не остановился
    assert e.gw.unknown_calls == calls + 1                     # повтор на следующем цикле
    assert len(e.events(UNKNOWN_EVENT)) == 1


def test_empty_list_on_trigger_completes_as_before(tmp_path):
    e = KEnv(tmp_path)
    e.bot.start()
    e.bot.kill.trigger("проверка")                             # позиций нет, терминал ответил []
    ks = e.bot.state.global_.kill_switch
    assert ks.positions_closed is True and e.events(UNKNOWN_EVENT) == []
    assert e.events("kill_switch_close") == [{"closed": [], "failures": []}]
    assert e.bot.run_cycle() is False                          # бот останавливается, как раньше


def test_none_at_start_with_active_block_retries(tmp_path):
    e = KEnv(tmp_path)
    _trigger_with_open_position(e)
    for _ in range(2):                                         # каждый запуск — новая попытка
        before = e.gw.unknown_calls
        with pytest.raises(BotBlocked) as ex:
            e.new_bot().start()
        assert e.gw.unknown_calls == before + 1
        assert "закрыть позиции бота не удалось" in str(ex.value)
        assert e.saved_ks()["positions_closed"] is False and e.gw.pos


def test_terminal_answers_again_positions_closed_confirmed(tmp_path):
    e = KEnv(tmp_path)
    _trigger_with_open_position(e)
    e.bot.run_cycle()
    e.gw.unknown = False                                       # связь восстановилась, список пришёл
    assert e.bot.run_cycle() is False                          # закрыто -> бот остановлен
    assert e.gw.pos == [] and e.saved_ks()["positions_closed"] is True
    assert e.events("kill_switch_close")[-1] == {"closed": [77], "failures": []}


def test_restart_after_terminal_answers_closes_and_stays_blocked(tmp_path):
    e = KEnv(tmp_path)
    _trigger_with_open_position(e)
    e.gw.unknown = False
    with pytest.raises(BotBlocked):
        e.new_bot().start()
    assert e.gw.pos == [] and e.saved_ks()["positions_closed"] is True and e.saved_ks()["active"] is True


def test_several_none_then_answer_exactly_one_message_per_period(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(executor_mod.time, "monotonic", lambda: clock[0])
    e = KEnv(tmp_path)
    _trigger_with_open_position(e)
    for _ in range(10):                                        # 10 циклов подряд без ответа
        clock[0] += 1
        e.bot.run_cycle()
    assert len(e.events(UNKNOWN_EVENT)) == 1
    assert len(e.log_events(UNKNOWN_EVENT)) == 1               # и в логе одна запись за период
    clock[0] += e.cfg.runtime.alert_repeat_min * 60            # период прошёл, всё ещё неизвестно
    e.bot.run_cycle()
    assert len(e.events(UNKNOWN_EVENT)) == 2 and len(e.log_events(UNKNOWN_EVENT)) == 2
    e.gw.unknown = False
    e.bot.run_cycle()
    assert len(e.events(UNKNOWN_EVENT)) == 2 and e.gw.pos == []


def test_positions_closed_on_first_attempt_as_before(tmp_path):
    e = KEnv(tmp_path)
    e.bot.start()
    e.gw.pos = [position("GBPUSD", ticket=78)]
    e.bot.kill.trigger("проверка")
    assert e.gw.pos == [] and e.bot.state.global_.kill_switch.positions_closed is True
    assert e.events("kill_switch_close") == [{"closed": [78], "failures": []}] and e.events(UNKNOWN_EVENT) == []


def test_exception_path_unchanged(tmp_path):
    e = KEnv(tmp_path)
    e.bot.start()

    def boom(magic):
        raise ConnectionError("нет связи")
    e.gw.positions_or_unknown = boom
    assert e.bot.kill.close_positions() is False
    assert e.events("kill_switch_close")[-1]["failures"] == ["positions_get: нет связи"]
    assert e.events(UNKNOWN_EVENT) == []


# ---------------------------------------------------------------- остальные пути не затронуты

def _run(tmp_path, gw_cls, tweak):
    gw = gw_cls()
    tweak(gw)
    e = KEnv(tmp_path, gw)
    e.bot.start()
    e.bot.run_cycle()
    e.bot.run_cycle()
    st = json.load(open(e.cfg.runtime.state_file, encoding="utf-8"))
    st["global"]["kill_switch"].pop("at", None)
    return {"sent": gw.sent, "checked": gw.checked, "events": [(a, b, c) for a, b, c in e.n.events],
            "state": st, "pos": [(p.symbol, p.volume) for p in gw.pos]}


@pytest.mark.parametrize("name,tweak", [
    ("normal", lambda g: None),
    ("requote", lambda g: setattr(g, "send_queue", [BrokerResult(C.TRADE_RETCODE_REQUOTE, "Requote")])),
    ("partial", lambda g: setattr(g, "position_tweak", lambda p: replace(p, volume=0.01))),
    ("mismatch", lambda g: setattr(g, "position_tweak", lambda p: replace(p, volume=0.05))),
])
def test_other_paths_identical_with_and_without_new_method(tmp_path, name, tweak):
    old = _run(tmp_path / "old", FakeGateway, tweak)              # заглушка без нового метода — прежний путь
    new = _run(tmp_path / "new", UnknownGateway, tweak)           # с новым методом, терминал отвечает
    assert old == new
    if name == "mismatch":
        assert new["state"]["global"]["kill_switch"]["active"] is True and new["pos"] == []
