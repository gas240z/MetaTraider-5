"""Пауза после стопа (bot/reentry.py, risk.reentry_cooldown_hours): после SL по символу
новый вход по нему запрещён N часов; другие символы и закрытия не по SL паузу не включают."""
import json
import os

import pytest

from builders import eurusd_buy_series
from fakes import BAR_TIME, SERVER_NOW, UTC_NOW, FakeGateway, deal, make_cfg
from bot import mt5const as C
from bot import reentry
from bot.config import ConfigError
from bot.logger import JsonLogger
from bot.main import Bot
from bot.state import BotState, StateStore
from test_main import RecNotifier

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
H = 3600


def cfg_with(hours, tmp_path=None):
    def m(raw):
        if hours is not None:
            raw["risk"]["reentry_cooldown_hours"] = hours
        if tmp_path is not None:
            raw["runtime"]["state_file"] = str(tmp_path / "state" / "state.json")
            raw["runtime"]["log_file"] = str(tmp_path / "logs" / "bot.jsonl")
    return make_cfg(m)


# ---------------------------------------------------------------- конфиг

def test_absent_means_off():
    cfg = cfg_with(None)
    assert cfg.risk.reentry_cooldown_hours == 0 and reentry.enabled(cfg) is False


def test_parsed_and_validated():
    assert cfg_with(1).risk.reentry_cooldown_hours == 1
    assert cfg_with(0.5).risk.reentry_cooldown_hours == 0.5
    with pytest.raises(ConfigError, match="reentry_cooldown_hours"):
        cfg_with(-1)


# ---------------------------------------------------------------- record / blocked

def sl(symbol="EURUSD", t=SERVER_NOW - 600, reason=C.DEAL_REASON_SL, ticket=900):
    d = deal(ticket, C.DEAL_ENTRY_OUT, reason, -9.7, time=t)
    return d.__class__(**{**d.__dict__, "symbol": symbol})


NAMES = {"EURUSD": "EURUSD", "GBPUSD": "GBPUSD", "US500": "SP500"}


def test_sl_blocks_same_symbol_for_one_hour():
    cfg, st = cfg_with(1), BotState()
    t = SERVER_NOW - 13 * 60                                    # стоп 13 минут назад (как золото 18.11)
    reentry.record([sl(t=t)], st, cfg, NAMES)
    assert st.global_.last_sl == {"EURUSD": t}
    why = reentry.blocked(st, cfg, "EURUSD", t + 47 * 60)       # следующий сигнал через 47 мин
    assert why and "пауза после стопа" in why and "(1 ч)" in why
    assert reentry.blocked(st, cfg, "EURUSD", t + H - 1) is not None
    assert reentry.blocked(st, cfg, "EURUSD", t + H) is None     # ровно через час — можно


def test_only_same_symbol():
    cfg, st = cfg_with(1), BotState()
    reentry.record([sl("US500")], st, cfg, NAMES)               # имя у брокера -> логическое
    assert set(st.global_.last_sl) == {"SP500"}
    assert reentry.blocked(st, cfg, "EURUSD", SERVER_NOW) is None
    assert reentry.blocked(st, cfg, "SP500", SERVER_NOW) is not None


@pytest.mark.parametrize("reason", [C.DEAL_REASON_TP, 3, 0])     # TP, закрыл бот/kill-switch, вручную
def test_non_sl_close_does_not_block(reason):
    cfg, st = cfg_with(1), BotState()
    reentry.record([sl(reason=reason)], st, cfg, NAMES)
    assert st.global_.last_sl is None and reentry.blocked(st, cfg, "EURUSD", SERVER_NOW) is None


def test_off_writes_nothing_and_never_blocks():
    cfg, st = cfg_with(0), BotState()
    reentry.record([sl()], st, cfg, NAMES)
    assert st.global_.last_sl is None
    st.global_.last_sl = {"EURUSD": SERVER_NOW}
    assert reentry.blocked(st, cfg, "EURUSD", SERVER_NOW + 1) is None


def test_latest_sl_wins_and_old_entries_pruned():
    cfg, st = cfg_with(1), BotState()
    reentry.record([sl(t=SERVER_NOW - 5 * H, ticket=1), sl(t=SERVER_NOW - 600, ticket=2)], st, cfg, NAMES)
    assert st.global_.last_sl == {"EURUSD": SERVER_NOW - 600}
    reentry.record([sl(t=SERVER_NOW - 2 * H, ticket=3)], st, cfg, NAMES)          # старее — не перезаписывает
    assert st.global_.last_sl == {"EURUSD": SERVER_NOW - 600}
    st.global_.last_sl["GBPUSD"] = SERVER_NOW - 30 * 86400
    reentry.record([sl(t=SERVER_NOW, ticket=4)], st, cfg, NAMES)
    assert "GBPUSD" not in st.global_.last_sl


def test_corrupted_state_is_ignored():
    cfg, st = cfg_with(1), BotState()
    st.global_.last_sl = {"EURUSD": "мусор", "X": None}
    assert reentry.blocked(st, cfg, "EURUSD", SERVER_NOW) is None
    st.global_.last_sl = "не словарь"
    reentry.record([sl()], st, cfg, NAMES)
    assert st.global_.last_sl == {"EURUSD": SERVER_NOW - 600}


# ---------------------------------------------------------------- state.json

def test_state_roundtrip_and_absent_field_not_written(tmp_path):
    st = BotState()
    assert "last_sl" not in st.to_dict()["global"]
    st.global_.last_sl = {"EURUSD": 123}
    assert BotState.from_dict(json.loads(json.dumps(st.to_dict()))).global_.last_sl == {"EURUSD": 123}
    assert BotState.from_dict({"global": {"trades_today": 1}}).global_.last_sl is None   # старый state.json


# ---------------------------------------------------------------- в торговом цикле

class Env:
    def __init__(self, tmp_path, hours, deals=()):
        self.cfg = cfg_with(hours, tmp_path)
        self.gw = FakeGateway()
        self.gw.candles["EURUSD"] = eurusd_buy_series(BAR_TIME)        # сигнал BUY на свече BAR_TIME
        self.gw.deal_list = list(deals)
        self.n = RecNotifier()
        self.bot = Bot(self.cfg, self.gw, StateStore(self.cfg.runtime.state_file), JsonLogger(self.cfg.runtime.log_file),
                       self.n, sleep=lambda s: None, clock=lambda: 0.0, executor_sleep=lambda s: None,
                       utc_clock=lambda: UTC_NOW)

    def orders(self):
        return [r for r in self.gw.sent if "position" not in r]

    def rejected(self):
        return [p for e, p, _ in self.n.events if e == "order_rejected"]


def test_signal_after_recent_sl_is_rejected(tmp_path):
    e = Env(tmp_path, 1, [sl(t=SERVER_NOW - 13 * 60)])
    e.bot.run_cycle()
    assert e.orders() == []
    rej = e.rejected()[0]
    assert rej["symbol"] == "EURUSD" and rej["check"] == "limits" and rej["code"] == "reentry_cooldown"
    assert "пауза после стопа" in rej["reason"]
    saved = json.load(open(e.cfg.runtime.state_file, encoding="utf-8"))
    assert saved["global"]["last_sl"] == {"EURUSD": SERVER_NOW - 13 * 60}


def test_signal_after_old_sl_trades_normally(tmp_path):
    e = Env(tmp_path, 1, [sl(t=SERVER_NOW - 2 * H)])
    e.bot.run_cycle()
    assert len(e.orders()) == 1 and e.rejected() == []


def test_sl_on_other_symbol_does_not_block(tmp_path):
    e = Env(tmp_path, 1, [sl("GBPUSD", t=SERVER_NOW - 600)])
    e.bot.run_cycle()
    assert len(e.orders()) == 1


def test_pause_survives_restart(tmp_path):
    first = Env(tmp_path, 1, [sl(t=SERVER_NOW - 600)])
    first.gw.candles = {}                                         # в первом запуске сигнала нет
    first.bot.run_cycle()
    again = Env(tmp_path, 1)                                      # перезапуск: сделок в истории уже нет
    again.bot.run_cycle()
    assert again.orders() == [] and again.rejected()[0]["code"] == "reentry_cooldown"


def test_off_same_as_before(tmp_path):
    e = Env(tmp_path, None, [sl(t=SERVER_NOW - 600)])
    e.bot.run_cycle()
    assert len(e.orders()) == 1
    assert "last_sl" not in json.load(open(e.cfg.runtime.state_file, encoding="utf-8"))["global"]


@pytest.mark.parametrize("value", [None, 0])
def test_characterization_identical_when_absent_or_zero(value, monkeypatch):
    import characterization
    import fakes
    base = fakes.raw_example

    def raw():
        r = base()
        if value is not None:
            r["risk"]["reentry_cooldown_hours"] = value
        return r
    monkeypatch.setattr(fakes, "raw_example", raw)
    now = json.dumps(characterization.run_all(ROOT), ensure_ascii=False, indent=1, sort_keys=True)
    with open(os.path.join(ROOT, "tests", "data", "characterization_baseline.json"), encoding="utf-8") as f:
        assert now == f.read()
