"""Состояние бота: глобальный блок + блок на каждый символ.

Хранится в JSON, запись атомарная (временный файл + замена с повтором, см. fsutil).
Пишет в state.json только бот. UI пишет команды в отдельный control.json
(модуль 4), бот применяет их и фиксирует здесь.

Дневные счётчики сбрасываются при смене дня по времени сервера.
Блокировка kill-switch дневным сбросом НЕ снимается — только вручную (CLI).
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

from .fsutil import atomic_write_json

MAX_KEYS_PER_SYMBOL = 500


@dataclass
class KillSwitchState:
    active: bool = False
    reason: str = ""
    at: Optional[str] = None
    positions_closed: bool = False


@dataclass
class GlobalState:
    day: Optional[str] = None                 # YYYY-MM-DD, время сервера
    trades_today: int = 0
    consecutive_sl: int = 0
    daily_loss_blocked_day: Optional[str] = None
    paused: bool = False
    kill_switch: KillSwitchState = field(default_factory=KillSwitchState)
    last_command_id: Optional[str] = None
    last_deal_ticket: int = 0


@dataclass
class SymbolState:
    last_processed_bar_time: Optional[int] = None
    last_signal_bar_time: Optional[int] = None
    last_signal_dir: Optional[str] = None
    trades_today: int = 0
    spread_blocked_day: Optional[str] = None
    idempotency_keys: List[str] = field(default_factory=list)


@dataclass
class BotState:
    version: int = 1
    global_: GlobalState = field(default_factory=GlobalState)
    symbols: Dict[str, SymbolState] = field(default_factory=dict)

    # ------------------------------------------------------------ helpers
    def sym(self, name: str) -> SymbolState:
        if name not in self.symbols:
            self.symbols[name] = SymbolState()
        return self.symbols[name]

    def roll_day(self, server_day: str) -> bool:
        """Сброс дневных счётчиков при смене дня сервера. True, если день сменился."""
        if self.global_.day == server_day:
            return False
        self.global_.day = server_day
        self.global_.trades_today = 0
        for s in self.symbols.values():
            s.trades_today = 0
        return True

    def is_daily_loss_blocked(self, server_day: str) -> bool:
        return self.global_.daily_loss_blocked_day == server_day

    def is_spread_blocked(self, symbol: str, server_day: str) -> bool:
        return self.sym(symbol).spread_blocked_day == server_day

    def has_key(self, symbol: str, key: str) -> bool:
        return key in self.sym(symbol).idempotency_keys

    def add_key(self, symbol: str, key: str) -> None:
        keys = self.sym(symbol).idempotency_keys
        if key not in keys:
            keys.append(key)
            del keys[:-MAX_KEYS_PER_SYMBOL]

    def record_trade(self, symbol: str) -> None:
        self.global_.trades_today += 1
        self.sym(symbol).trades_today += 1

    # ------------------------------------------------------------ (de)serialization
    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "global": asdict(self.global_),
            "symbols": {k: asdict(v) for k, v in self.symbols.items()},
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "BotState":
        g = dict(d.get("global") or {})
        ks = KillSwitchState(**(g.pop("kill_switch", None) or {}))
        gs = GlobalState(**{k: v for k, v in g.items() if k in GlobalState.__dataclass_fields__})
        gs.kill_switch = ks
        syms = {}
        for name, sd in (d.get("symbols") or {}).items():
            syms[name] = SymbolState(**{k: v for k, v in sd.items() if k in SymbolState.__dataclass_fields__})
        return cls(version=int(d.get("version", 1)), global_=gs, symbols=syms)


class StateStore:
    def __init__(self, path: str):
        self.path = path

    def load(self) -> BotState:
        if not os.path.exists(self.path):
            return BotState()
        with open(self.path, "r", encoding="utf-8") as f:
            return BotState.from_dict(json.load(f))

    def save(self, state: BotState) -> None:
        atomic_write_json(self.path, state.to_dict(), fsync=True, indent=2, prefix=".state-")
