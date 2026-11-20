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
import time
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
    last_deal_time: int = 0                    # время сервера последней обработанной сделки
    cursor_initialized: bool = False           # курсор сделок выставлен при первом запуске
    gmt_offset_min: Optional[int] = None       # последнее известное смещение сервера от GMT
    last_summary_day: Optional[str] = None     # за какой день уже отправлен дневной итог
    sl_events: Optional[Dict[str, Any]] = None  # стоп-события по группам (bot/sl_events.py); None — не пишется
    last_sl: Optional[Dict[str, int]] = None     # время последнего SL по символу (bot/reentry.py); None — не пишется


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
            "global": {k: v for k, v in asdict(self.global_).items()
                       if k not in ("sl_events", "last_sl") or v is not None},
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


class StateCorrupted(RuntimeError):
    pass


def _parse(text: str) -> BotState:
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("global", {}), dict) \
            or not isinstance(data.get("symbols", {}), dict):
        raise ValueError("неверная структура state")
    return BotState.from_dict(data)


class StateStore:
    """state.json + копия state.json.bak (пишется после каждого успешного сохранения).

    Загрузка:
    - state.json цел — используется он;
    - state.json повреждён или удалён, а .bak цел — восстановление из .bak
      (повреждённый файл переименовывается в state.json.broken-<время>);
    - state.json повреждён и .bak нет/повреждён — StateCorrupted с понятной инструкцией;
    - нет ни одного файла — чистое состояние (счётчики сделок бот берёт из истории терминала).
    """

    def __init__(self, path: str):
        self.path = path
        self.bak_path = path + ".bak"
        self.load_note = ""          # "" | "restored_from_bak" | "fresh"

    @staticmethod
    def _read(path: str) -> BotState:
        with open(path, "r", encoding="utf-8") as f:
            return _parse(f.read())

    def load(self) -> BotState:
        self.load_note = ""
        main_error: Optional[str] = None
        if os.path.exists(self.path):
            try:
                return self._read(self.path)
            except (OSError, ValueError, TypeError, KeyError) as e:
                main_error = f"{type(e).__name__}: {e}"
        if os.path.exists(self.bak_path):
            try:
                state = self._read(self.bak_path)
            except (OSError, ValueError, TypeError, KeyError):
                state = None
            if state is not None:
                if main_error is not None:
                    stamp = time.strftime("%Y%m%d-%H%M%S")
                    try:
                        os.replace(self.path, f"{self.path}.broken-{stamp}")
                    except OSError:
                        pass
                self.load_note = "restored_from_bak"
                self.load_error = main_error or "state.json не найден"
                return state
        if main_error is not None:
            raise StateCorrupted(
                f"Файл состояния {self.path} повреждён ({main_error}), а копии {self.bak_path} нет "
                f"или она тоже повреждена. Бот не запущен, чтобы не потерять блокировки и счётчики. "
                f"Что сделать: переименуйте {self.path} (например, в state.json.old) и запустите бота "
                f"снова — он начнёт с чистого состояния, а сделки за день возьмёт из истории терминала. "
                f"Если перед этим срабатывал kill-switch, сначала проверьте позиции в терминале.")
        self.load_note = "fresh"
        return BotState()

    def save(self, state: BotState) -> None:
        data = state.to_dict()
        atomic_write_json(self.path, data, fsync=True, indent=2, prefix=".state-")
        try:
            atomic_write_json(self.bak_path, data, indent=2, prefix=".state-bak-")
        except OSError:
            pass   # копия не критична; основной файл уже сохранён
