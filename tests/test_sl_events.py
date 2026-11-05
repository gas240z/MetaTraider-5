"""Серия стопов по стоп-событиям (bot/sl_events.py): кластер стопов одной группы = одно событие."""
import json
import os
from dataclasses import replace

import pytest

from fakes import SERVER_NOW, UTC_NOW, deal, make_cfg, position
from bot import mt5const as C
from bot import sl_events as S
from bot.config import ConfigError
from bot.logger import JsonLogger
from bot.main import Bot
from bot.risk_engine import update_stop_streak as old_update
from bot.state import BotState, StateStore
from test_exness import exness_gw
from test_main import Env, RecNotifier

MIN = 60
T0 = SERVER_NOW - 5 * 3600            # 05:00 сервера, тот же день


def cfg_ex(enabled=True, window=60, tmp=None):
    def m(raw):
        raw["kill_switch"]["sl_cluster_enabled"] = enabled
        raw["kill_switch"]["sl_cluster_window_min"] = window
        if tmp is not None:
            raw["runtime"]["state_file"] = str(tmp / "state" / "state.json")
            raw["runtime"]["log_file"] = str(tmp / "logs" / "bot.jsonl")
    return make_cfg(m, exness=True)


def sl(ticket, symbol, t, profit=-10.0):
    return deal(ticket, C.DEAL_ENTRY_OUT, C.DEAL_REASON_SL, profit, time=t, symbol=symbol)


def tp(ticket, symbol, t, profit=50.0):
    return deal(ticket, C.DEAL_ENTRY_OUT, C.DEAL_REASON_TP, profit, time=t, symbol=symbol)


def run(deals, cfg=None, state=None):
    st = state or BotState()
    S.update_stop_streak(deals, st, cfg or cfg_ex())
    return st


class ExEnv:
    """Бот на конфиге Exness (группа us_indices = Nasdaq100, SP500, DJI)."""

    def __init__(self, tmp, enabled=True, window=60):
        self.tmp = tmp
        self.cfg = cfg_ex(enabled, window, tmp)
        self.gw = exness_gw()
        self.n = RecNotifier()
        self.store = StateStore(self.cfg.runtime.state_file)
        self.log = JsonLogger(self.cfg.runtime.log_file)
        self.bot = self.new_bot()

    def new_bot(self):
        return Bot(self.cfg, self.gw, self.store, self.log, self.n, sleep=lambda s: None,
                   executor_sleep=lambda s: None, utc_clock=lambda: UTC_NOW)

    def events(self, name):
        return [p for e, p, _ in self.n.events if e == name]

    def records(self, event):
        try:
            return [json.loads(l) for l in open(self.cfg.runtime.log_file, encoding="utf-8")
                    if json.loads(l).get("event") == event]
        except FileNotFoundError:
            return []


# ======================================================================
# 1–4: кластеры и разные группы
# ======================================================================

def test_1_three_index_stops_in_10_min_are_one_event(tmp_path):
    e = ExEnv(tmp_path)
    e.bot.start()
    eur = position("EURUSDm", price_open=1.08, sl=1.07, tp=1.10, ticket=900, volume=0.1)
    e.gw.pos = [eur]
    e.gw.deal_list = [sl(11, "USTECm", T0), sl(12, "US500m", T0 + 4 * MIN), sl(13, "US30m", T0 + 10 * MIN)]
    assert e.bot.run_cycle() is True
    g = e.bot.state.global_
    assert g.consecutive_sl == 1 and not e.bot.kill.active
    assert e.gw.pos == [eur]                                   # позиции других символов не тронуты
    msgs = e.events("sl_cluster")
    assert len(msgs) == 1                                      # одно сообщение на событие
    assert msgs[0]["reason"] == "стопы по группе us_indices (3 шт.) считаются одним событием, серия: 1 из 3"
    assert [p for ev, p, k in e.n.events if ev == "sl_cluster"] and \
        [k for ev, _, k in e.n.events if ev == "sl_cluster"][0].startswith("sl_cluster:us_indices:")
    assert len(e.events("trade_closed")) == 3                  # прежние уведомления не изменились
    assert e.events("trade_closed")[-1]["consecutive_sl"] == "1/3"
    rec = e.records("sl_cluster")[-1]
    assert rec["group"] == "us_indices" and rec["count"] == 3 and rec["symbols"] == ["DJI", "Nasdaq100", "SP500"]
    assert json.load(open(e.cfg.runtime.state_file))["global"]["sl_events"]["us_indices"]["count"] == 3


def test_2_three_separate_events_trigger_kill_switch(tmp_path):
    e = ExEnv(tmp_path)
    e.bot.start()
    e.gw.pos = [position("EURUSDm", price_open=1.08, sl=1.07, tp=1.10, ticket=901)]
    e.gw.deal_list = [sl(21, "USTECm", T0), sl(22, "US500m", T0 + 61 * MIN), sl(23, "US30m", T0 + 122 * MIN)]
    e.bot.run_cycle()
    assert e.bot.state.global_.consecutive_sl == 3
    assert e.bot.kill.active and "3 стопа подряд" in e.bot.state.global_.kill_switch.reason
    assert e.gw.pos == [] and e.events("sl_cluster") == []


def test_3_different_groups_in_one_window_are_three_events(tmp_path):
    e = ExEnv(tmp_path)
    e.bot.start()
    e.gw.deal_list = [sl(31, "EURUSDm", T0), sl(32, "USTECm", T0 + MIN), sl(33, "XAUUSDm", T0 + 2 * MIN)]
    e.bot.run_cycle()
    assert e.bot.state.global_.consecutive_sl == 3 and e.bot.kill.active


def test_4_index_cluster_plus_eurusd_is_two():
    st = run([sl(41, "USTECm", T0), sl(42, "US500m", T0 + MIN), sl(43, "EURUSDm", T0 + 2 * MIN),
              sl(44, "US30m", T0 + 3 * MIN)])
    assert st.global_.consecutive_sl == 2
    assert set(st.global_.sl_events) == {"us_indices", "symbol:EURUSD"}


def test_metals_group_and_eurusd_alone():
    st = run([sl(45, "XAUUSDm", T0), sl(46, "XAGUSDm", T0 + MIN), sl(47, "EURUSDm", T0 + 2 * MIN),
              sl(48, "EURUSDm", T0 + 3 * MIN)])
    # металлы — одно событие; два стопа EURUSD в окне — тоже одно событие «группы» EURUSD
    assert st.global_.consecutive_sl == 2


# ======================================================================
# 5–6: сброс и граница окна
# ======================================================================

def test_5_profit_close_resets_counter_and_cluster_memory():
    st = run([sl(51, "USTECm", T0), sl(52, "EURUSDm", T0 + MIN), tp(53, "GBPUSDm", T0 + 2 * MIN)])
    assert st.global_.consecutive_sl == 0 and st.global_.sl_events == {}
    run([sl(54, "US500m", T0 + 3 * MIN)], state=st)          # в окне прежнего стопа индекса, но после сброса
    assert st.global_.consecutive_sl == 1


def test_any_non_sl_close_resets_like_before():
    loss_manual = deal(56, C.DEAL_ENTRY_OUT, 0, -5.0, time=T0 + MIN, symbol="EURUSDm")
    st = run([sl(55, "USTECm", T0), loss_manual])
    assert st.global_.consecutive_sl == 0


@pytest.mark.parametrize("delta,expected", [(60 * MIN, 1), (60 * MIN + 1, 2)])
def test_6_window_boundary(delta, expected):
    st = run([sl(61, "USTECm", T0), sl(62, "US500m", T0 + delta)])
    assert st.global_.consecutive_sl == expected


def test_window_is_measured_from_previous_stop_of_group():
    st = run([sl(63, "USTECm", T0), sl(64, "US500m", T0 + 50 * MIN), sl(65, "US30m", T0 + 100 * MIN)])
    assert st.global_.consecutive_sl == 1


def test_custom_window():
    st = run([sl(66, "USTECm", T0), sl(67, "US500m", T0 + 20 * MIN)], cfg=cfg_ex(window=15))
    assert st.global_.consecutive_sl == 2


def test_after_unlock_old_cluster_is_not_joined():
    st = run([sl(68, "USTECm", T0)])
    st.global_.consecutive_sl = 0                              # как после python -m bot.cli unlock
    run([sl(69, "US500m", T0 + MIN)], state=st)
    assert st.global_.consecutive_sl == 1


# ======================================================================
# 7: перезапуск посреди серии
# ======================================================================

SERIES = [sl(71, "USTECm", T0), sl(72, "US500m", T0 + 3 * MIN), sl(73, "EURUSDm", T0 + 4 * MIN),
          sl(74, "US30m", T0 + 30 * MIN), tp(75, "GBPUSDm", T0 + 70 * MIN), sl(76, "XAUUSDm", T0 + 80 * MIN),
          sl(77, "XAGUSDm", T0 + 85 * MIN)]


def test_7_batches_with_save_load_equal_single_pass(tmp_path):
    single = run(list(SERIES))
    store = StateStore(str(tmp_path / "state.json"))
    st = BotState()
    for i in range(len(SERIES)):                               # по одной сделке, с сохранением между
        S.update_stop_streak(SERIES[:i + 1], st, cfg_ex())
        store.save(st)
        st = store.load()
    assert st.global_.consecutive_sl == single.global_.consecutive_sl == 1
    strip = lambda m: {k: {kk: vv for kk, vv in v.items() if kk != "notified"} for k, v in m.items()}
    assert strip(st.global_.sl_events) == strip(single.global_.sl_events)


def test_7_bot_restart_and_catch_up_equal_realtime(tmp_path):
    first = [sl(81, "USTECm", T0), sl(82, "EURUSDm", T0 + MIN)]
    rest = [sl(83, "US500m", T0 + 5 * MIN), sl(84, "US30m", T0 + 8 * MIN)]
    live = ExEnv(tmp_path / "live")                            # всё в реальном времени
    live.bot.start()
    live.gw.deal_list = list(first)
    live.bot.run_cycle()
    live.gw.deal_list = first + rest
    live.bot.run_cycle()

    rs = ExEnv(tmp_path / "restart")                           # перезапуск посреди серии
    rs.bot.start()
    rs.gw.deal_list = list(first)
    rs.bot.run_cycle()
    rs.gw.deal_list = first + rest                             # закрылись, пока бот не работал
    bot2 = rs.new_bot()
    bot2.start()                                               # догрузка истории при старте
    assert bot2.state.global_.consecutive_sl == live.bot.state.global_.consecutive_sl == 2
    assert not bot2.kill.active and not live.bot.kill.active


# ======================================================================
# 8–9: флаг отката и старый state.json
# ======================================================================

def test_8_flag_false_old_behaviour_kill_switch(tmp_path):
    e = ExEnv(tmp_path, enabled=False)
    e.bot.start()
    e.gw.deal_list = [sl(91, "USTECm", T0), sl(92, "US500m", T0 + MIN), sl(93, "US30m", T0 + 2 * MIN)]
    e.bot.run_cycle()
    assert e.bot.state.global_.consecutive_sl == 3 and e.bot.kill.active
    assert "sl_events" not in json.load(open(e.cfg.runtime.state_file))["global"]
    assert e.events("sl_cluster") == []


def test_8_param_absent_old_behaviour(tmp_path):
    e = Env(tmp_path)                                          # tests/config.test.yaml: параметров нет
    assert e.cfg.kill_switch.sl_cluster_enabled is False and not S.enabled(e.cfg)
    e.bot.start()
    e.gw.deal_list = [sl(94, "NAS100", T0), sl(95, "US30", T0 + MIN), sl(96, "EURUSD", T0 + 2 * MIN)]
    e.bot.run_cycle()
    assert e.bot.state.global_.consecutive_sl == 3 and e.bot.kill.active


def test_8_disabled_path_matches_old_function():
    deals = [sl(97, "USTECm", T0), sl(98, "US500m", T0 + MIN), tp(99, "EURUSDm", T0 + 2 * MIN),
             sl(100, "XAUUSDm", T0 + 3 * MIN)]
    old = BotState()
    old_closed = old_update(list(deals), old)
    new = BotState()
    new_closed = S.update_stop_streak(list(deals), new, cfg_ex(window=0.0001))   # окно ~0: каждый стоп отдельно
    assert [d.ticket for d in old_closed] == [d.ticket for d in new_closed]
    assert old.global_.consecutive_sl == new.global_.consecutive_sl and \
        old.global_.last_deal_ticket == new.global_.last_deal_ticket


def test_9_old_state_json_without_new_fields_loads(tmp_path):
    p = tmp_path / "state.json"
    old = BotState()
    old.global_.consecutive_sl = 2
    d = old.to_dict()
    assert "sl_events" not in d["global"]                     # None не пишется — файл как раньше
    p.write_text(json.dumps(d), encoding="utf-8")
    st = StateStore(str(p)).load()
    assert st.global_.consecutive_sl == 2 and st.global_.sl_events is None
    run([sl(101, "USTECm", T0)], state=st)                     # дальше работает как обычно
    assert st.global_.consecutive_sl == 3


def test_new_state_field_round_trip(tmp_path):
    st = run([sl(102, "USTECm", T0), sl(103, "US500m", T0 + MIN)])
    store = StateStore(str(tmp_path / "s.json"))
    store.save(st)
    again = store.load()
    assert again.global_.sl_events == st.global_.sl_events and again.global_.consecutive_sl == 1


# ======================================================================
# 10: другие триггеры kill-switch и дневной лимит работают как раньше
# ======================================================================

def _enable(raw):
    raw["kill_switch"]["sl_cluster_enabled"] = True
    raw["kill_switch"]["sl_cluster_window_min"] = 60


def test_10_connection_loss_with_positions_still_kills(tmp_path):
    e = Env(tmp_path, mutate=_enable)
    e.bot.start()
    e.gw.pos = [position("GBPUSD")]
    e.gw.connected = False
    e.bot.run_cycle()
    e.t[0] = 61.0
    e.bot.run_cycle()
    assert e.bot.kill.active and "нет связи" in e.bot.state.global_.kill_switch.reason


def test_10_position_mismatch_still_kills(tmp_path):
    e = Env(tmp_path, mutate=_enable)
    e.bot.start()
    e.gw.position_tweak = lambda p: replace(p, volume=0.05)
    e.bot.run_cycle()
    assert e.bot.kill.active and "position_mismatch" in e.n.names()


def test_10_unhandled_error_still_kills(tmp_path):
    e = Env(tmp_path, mutate=_enable)

    def boom(*a, **k):
        raise RuntimeError("неожиданно")
    e.gw.closed_candles = boom
    e.bot.run(max_cycles=3)
    assert e.bot.kill.active and "необработанная ошибка" in e.bot.state.global_.kill_switch.reason


def test_10_daily_loss_limit_still_blocks(tmp_path):
    e = Env(tmp_path, mutate=_enable)
    e.bot.start()
    e.gw.deal_list = [deal(110, C.DEAL_ENTRY_OUT, 0, -45.0, time=SERVER_NOW - 600, symbol="GBPUSD")]
    e.bot.run_cycle()
    dec = [r for r in [json.loads(l) for l in open(e.cfg.runtime.log_file, encoding="utf-8")]
           if r.get("type") == "risk_decision"][0]
    assert not dec["approved"] and dec["reason_code"] == "daily_loss"
    assert e.orders() == [] and "daily_loss_block" in e.n.names()


# ======================================================================
# конфиг и устойчивость
# ======================================================================

@pytest.mark.parametrize("key,value,msg", [
    ("sl_cluster_enabled", "yes", "ожидается true/false"),
    ("sl_cluster_window_min", 0, "должно быть > 0"),
    ("sl_cluster_bogus", 1, "неизвестные ключи"),
])
def test_config_validation(key, value, msg):
    with pytest.raises(ConfigError) as ex:
        make_cfg(lambda r: r["kill_switch"].update({key: value}), exness=True)
    assert msg in str(ex.value)


def test_example_configs_enable_clusters():
    cfg = make_cfg(exness=True)
    assert cfg.kill_switch.sl_cluster_enabled is True and cfg.kill_switch.sl_cluster_window_min == 60
    assert cfg.kill_switch.max_consecutive_sl == 3


def test_report_failure_of_notify_or_log_does_not_break_counting():
    class BadLog:
        def log(self, *a, **k):
            raise OSError("disk")

    def bad_notify(*a, **k):
        raise RuntimeError("tg")
    st = BotState()
    S.update_stop_streak([sl(120, "USTECm", T0), sl(121, "US500m", T0 + MIN)], st, cfg_ex(), BadLog(), bad_notify)
    assert st.global_.consecutive_sl == 1


def test_notification_once_per_event_across_batches():
    sent = []
    st = BotState()
    cfg = cfg_ex()
    note = lambda e, p, throttle_key=None: sent.append((e, p["reason"], throttle_key))
    S.update_stop_streak([sl(130, "USTECm", T0)], st, cfg, None, note)
    S.update_stop_streak([sl(130, "USTECm", T0), sl(131, "US500m", T0 + MIN)], st, cfg, None, note)
    S.update_stop_streak([sl(130, "USTECm", T0), sl(131, "US500m", T0 + MIN), sl(132, "US30m", T0 + 2 * MIN)],
                         st, cfg, None, note)
    assert len(sent) == 1 and "(2 шт.)" in sent[0][1] and "серия: 1 из 3" in sent[0][1]
    assert st.global_.sl_events["us_indices"]["count"] == 3


def test_group_key_for_unknown_symbol():
    assert S.group_key(cfg_ex(), "BTCUSDm") == "symbol:BTCUSDm"
    assert S.group_key(cfg_ex(), "US500m") == "us_indices"


def test_cluster_then_reset_in_same_batch_is_reported_and_counted():
    sent = []
    st = BotState()
    note = lambda e, p, throttle_key=None: sent.append(p["reason"])
    S.update_stop_streak([sl(140, "USTECm", T0), sl(141, "US500m", T0 + MIN), tp(142, "EURUSDm", T0 + 2 * MIN),
                          sl(143, "US30m", T0 + 3 * MIN)], st, cfg_ex(), None, note)
    assert st.global_.consecutive_sl == 1 and st.global_.sl_events["us_indices"]["count"] == 1
    assert sent == ["стопы по группе us_indices (2 шт.) считаются одним событием, серия: 1 из 3"]


def test_corrupted_memory_in_state_is_ignored_not_fatal():
    st = BotState()
    st.global_.consecutive_sl = 1
    st.global_.sl_events = {"us_indices": {"last_time": "bad"}, "x": 5}
    run([sl(150, "US500m", T0)], state=st)
    assert st.global_.consecutive_sl == 2


@pytest.mark.parametrize("value", [None, False])
def test_characterization_identical_with_param_absent_or_false(value, monkeypatch):
    import characterization
    import fakes
    base = fakes.raw_example

    def raw():
        r = base()
        if value is not None:
            r["kill_switch"]["sl_cluster_enabled"] = value
            r["kill_switch"]["sl_cluster_window_min"] = 60
        return r
    monkeypatch.setattr(fakes, "raw_example", raw)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    now = json.dumps(characterization.run_all(root), ensure_ascii=False, indent=1, sort_keys=True)
    with open(os.path.join(root, "tests", "data", "characterization_baseline.json"), encoding="utf-8") as f:
        assert now == f.read()
