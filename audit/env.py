"""Окружение сценариев: ВАШ config/config.yaml (если есть, иначе пример) + заглушка терминала.

Пути state/logs перенаправлены во временную папку; секреты не читаются (Telegram — запись в список).
"""
import copy
import json
import os
from dataclasses import replace

import yaml

from fakes import BAR_TIME, SERVER_NOW, UTC_NOW, FakeGateway, spec
from bot.config import parse_config
from bot.logger import JsonLogger
from bot.main import Bot
from bot.state import StateStore
from bot.types import TickInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
USER_CFG = os.path.join(ROOT, "config", "config.yaml")
EXAMPLE_CFG = os.path.join(ROOT, "config", "config.example.yaml")
CFG_PATH = USER_CFG if os.path.exists(USER_CFG) else EXAMPLE_CFG

TICKS = {
    "EURUSDm": TickInfo(1.08000, 1.08010, SERVER_NOW, 1.0),
    "GBPUSDm": TickInfo(1.30000, 1.30015, SERVER_NOW, 1.0),
    "USDJPYm": TickInfo(150.000, 150.010, SERVER_NOW, 1.0),
    "USTECm": TickInfo(21000.00, 21001.00, SERVER_NOW, 1.0),
    "US500m": TickInfo(6000.00, 6000.50, SERVER_NOW, 1.0),
    "US30m": TickInfo(45000.0, 45002.0, SERVER_NOW, 1.0),
    "XAUUSDm": TickInfo(2650.000, 2650.200, SERVER_NOW, 1.0),
    "XAGUSDm": TickInfo(31.000, 31.020, SERVER_NOW, 1.0),
}


def raw_user_cfg():
    with open(CFG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def user_cfg(tmp, mutate=None):
    raw = copy.deepcopy(raw_user_cfg())
    raw["mode"] = "DEMO"
    raw["runtime"]["state_file"] = os.path.join(str(tmp), "state", "state.json")
    raw["runtime"]["log_file"] = os.path.join(str(tmp), "logs", "bot.jsonl")
    raw["runtime"]["sessions_file"] = os.path.join(str(tmp), "no_sessions.json")
    if mutate:
        mutate(raw)
    return parse_config(raw)


def gateway(cfg):
    gw = FakeGateway()
    gw.specs = {sc.broker_symbol: spec(n, sc.broker_symbol) for n, sc in cfg.symbols.items()}
    gw.ticks = {b: t for b, t in TICKS.items() if b in gw.specs}
    for b in gw.specs:
        gw.margin_per_lot[b] = 50.0
    return gw


class Rec:
    def __init__(self):
        self.events = []

    def notify(self, event, payload, throttle_key=None, telegram=True):
        self.events.append((event, payload))

    def names(self):
        return [e for e, _ in self.events]


class AuditEnv:
    def __init__(self, tmp, mutate=None, gw=None):
        self.tmp = tmp
        self.cfg = user_cfg(tmp, mutate)
        self.gw = gw or gateway(self.cfg)
        self.n = Rec()
        self.t = [0.0]
        self.store = StateStore(self.cfg.runtime.state_file)
        self.log = JsonLogger(self.cfg.runtime.log_file)
        self.bot = self.new_bot()

    def new_bot(self):
        return Bot(self.cfg, self.gw, StateStore(self.cfg.runtime.state_file), self.log, self.n,
                   sleep=lambda s: None, clock=lambda: self.t[0], executor_sleep=lambda s: None,
                   utc_clock=lambda: UTC_NOW + self.t[0])

    def records(self, type_=None):
        try:
            rs = [json.loads(l) for l in open(self.cfg.runtime.log_file, encoding="utf-8")]
        except FileNotFoundError:
            return []
        return [r for r in rs if type_ is None or r.get("type") == type_]

    def orders(self):
        return [r for r in self.gw.sent if r.get("comment") != "kill-switch"]

    def decisions(self):
        return self.records("risk_decision")
