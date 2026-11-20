"""Загрузка и валидация конфигурации.

- Все параметры стратегии и риска — только из YAML.
- Секреты — только из переменных окружения (необязательный .env грузится
  без перезаписи уже заданных переменных).
- Неизвестные ключи — ошибка (опечатка в конфиге не должна молча игнорироваться).
- Поля в пунктах (sl_buffer_points, max_spread_points, deviation_points)
  задаются у каждого символа явно, значений по умолчанию у них нет.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Tuple

import yaml

from .types import SignalParams

MODES = ("BACKTEST", "DEMO", "LIVE")
TIMEFRAMES = ("M1", "M5", "M15", "M30", "H1", "H4", "D1")
TF_SECONDS = {"M1": 60, "M5": 300, "M15": 900, "M30": 1800, "H1": 3600, "H4": 14400, "D1": 86400}
_SESSION_RE = re.compile(r"^(\d{2}):(\d{2})-(\d{2}):(\d{2})$")


class ConfigError(ValueError):
    pass


# ---------------------------------------------------------------- dataclasses

@dataclass(frozen=True)
class Session:
    """Интервал времени сервера [start, end). Может переходить через полночь."""

    start_min: int
    end_min: int
    text: str

    @classmethod
    def parse(cls, text: str) -> "Session":
        m = _SESSION_RE.match(str(text).strip())
        if not m:
            raise ConfigError(f"сессия '{text}': ожидается формат ЧЧ:ММ-ЧЧ:ММ")
        h1, m1, h2, m2 = (int(x) for x in m.groups())
        if not (0 <= h1 <= 23 and 0 <= h2 <= 24 and 0 <= m1 <= 59 and 0 <= m2 <= 59):
            raise ConfigError(f"сессия '{text}': некорректное время")
        start, end = h1 * 60 + m1, h2 * 60 + m2
        if end > 24 * 60 or start == end:
            raise ConfigError(f"сессия '{text}': пустой или некорректный интервал")
        return cls(start, end, str(text).strip())

    def contains(self, minute_of_day: int) -> bool:
        if self.start_min < self.end_min:
            return self.start_min <= minute_of_day < self.end_min
        return minute_of_day >= self.start_min or minute_of_day < self.end_min


@dataclass(frozen=True)
class RuntimeCfg:
    magic: int
    loop_interval_sec: float
    state_file: str
    log_file: str
    alert_repeat_min: int
    entry_window_sec: float
    pc_time_label: str = "ПК"          # подпись времени ПК в логах/Telegram/дашборде
    sessions_file: str = ""            # путь к файлу сессий скрипта; "" — папка данных терминала


@dataclass(frozen=True)
class StrategyCfg:
    rsi_period: int
    rsi_price: str
    rsi_buy_zone: Tuple[float, float]
    rsi_sell_zone: Tuple[float, float]
    atr_period: int
    pinbar_wick_min_ratio: float
    rr: float
    history_bars: int
    atr_filter_enabled: bool = True


@dataclass(frozen=True)
class RiskCfg:
    risk_usd: float
    risk_usd_min: float
    risk_usd_max: float
    daily_loss_limit_usd: float
    max_open_positions: int
    max_positions_per_symbol: int
    max_trades_per_day: int
    margin_buffer_pct: float
    tick_max_age_sec: float
    order_retries: int
    reentry_cooldown_hours: float = 0.0   # пауза после SL по символу (bot/reentry.py); 0 — выкл.


@dataclass(frozen=True)
class KillSwitchCfg:
    connection_lost_sec: float
    max_consecutive_sl: int
    spread_multiplier: float
    sl_cluster_enabled: bool = False        # стопы одной группы в окне = одно стоп-событие (bot/sl_events.py)
    sl_cluster_window_min: float = 60.0


@dataclass(frozen=True)
class CorrelationGroup:
    name: str
    symbols: Tuple[str, ...]
    max_positions: int


@dataclass(frozen=True)
class SymbolCfg:
    name: str
    broker_symbol: str
    enabled: bool
    timeframe: str
    session: Session
    atr_mult: float
    max_trades_per_day: int
    sl_buffer_points: int
    max_spread_points: int
    deviation_points: int


@dataclass(frozen=True)
class Config:
    mode: str
    live_enabled: bool
    account_currency: str
    runtime: RuntimeCfg
    strategy: StrategyCfg
    risk: RiskCfg
    kill_switch: KillSwitchCfg
    correlation_groups: Tuple[CorrelationGroup, ...]
    symbols: Dict[str, SymbolCfg]
    telegram_charts_enabled: bool = False   # картинки-графики в Telegram (bot/chart_image.py)

    def enabled_symbols(self) -> Dict[str, SymbolCfg]:
        return {k: v for k, v in self.symbols.items() if v.enabled}

    def groups_of(self, symbol: str) -> Tuple[CorrelationGroup, ...]:
        return tuple(g for g in self.correlation_groups if symbol in g.symbols)

    def signal_params(self, symbol: str, point: float) -> SignalParams:
        s = self.strategy
        return SignalParams(
            point=point,
            rsi_period=s.rsi_period,
            rsi_buy_zone=s.rsi_buy_zone,
            rsi_sell_zone=s.rsi_sell_zone,
            atr_period=s.atr_period,
            wick_min_ratio=s.pinbar_wick_min_ratio,
            atr_mult=self.symbols[symbol].atr_mult,
            atr_filter=s.atr_filter_enabled,
        )


# ---------------------------------------------------------------- parsing helpers

def _section(raw: Mapping[str, Any], key: str, allowed: Tuple[str, ...], where: str = "") -> Dict[str, Any]:
    val = raw.get(key)
    if not isinstance(val, Mapping):
        raise ConfigError(f"{where}{key}: ожидается секция")
    unknown = set(val) - set(allowed)
    if unknown:
        raise ConfigError(f"{where}{key}: неизвестные ключи {sorted(unknown)}")
    missing = [a for a in allowed if a not in val]
    if missing:
        raise ConfigError(f"{where}{key}: не заданы {missing}")
    return dict(val)


def _num(v: Any, name: str, *, gt: Optional[float] = None, ge: Optional[float] = None,
         integer: bool = False) -> Any:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ConfigError(f"{name}: ожидается число, получено {v!r}")
    if integer and int(v) != v:
        raise ConfigError(f"{name}: ожидается целое, получено {v!r}")
    if gt is not None and not v > gt:
        raise ConfigError(f"{name}: должно быть > {gt}")
    if ge is not None and not v >= ge:
        raise ConfigError(f"{name}: должно быть >= {ge}")
    return int(v) if integer else float(v)


def _zone(v: Any, name: str) -> Tuple[float, float]:
    if not isinstance(v, (list, tuple)) or len(v) != 2:
        raise ConfigError(f"{name}: ожидается [нижняя, верхняя]")
    lo, hi = _num(v[0], name), _num(v[1], name)
    if not (0 <= lo <= hi <= 100):
        raise ConfigError(f"{name}: границы должны быть 0 <= нижняя <= верхняя <= 100")
    return lo, hi


# ---------------------------------------------------------------- main loader

_TOP = ("mode", "live_enabled", "account_currency", "runtime", "strategy", "risk",
        "kill_switch", "correlation_groups", "defaults", "symbols", "telegram_charts_enabled")
_SYMBOL_KEYS = ("broker_symbol", "enabled", "timeframe", "session", "atr_mult",
                "max_trades_per_day", "sl_buffer_points", "max_spread_points", "deviation_points")
_SYMBOL_REQUIRED = ("broker_symbol", "sl_buffer_points", "max_spread_points", "deviation_points")
_DEFAULT_KEYS = ("timeframe", "session", "atr_mult", "max_trades_per_day")


def parse_config(raw: Mapping[str, Any]) -> Config:
    if not isinstance(raw, Mapping):
        raise ConfigError("корень конфига должен быть словарём")
    unknown = set(raw) - set(_TOP)
    if unknown:
        raise ConfigError(f"неизвестные ключи верхнего уровня {sorted(unknown)}")

    mode = str(raw.get("mode", "DEMO")).upper()
    if mode not in MODES:
        raise ConfigError(f"mode: допустимо {MODES}")
    live_enabled = raw.get("live_enabled", False)
    if not isinstance(live_enabled, bool):
        raise ConfigError("live_enabled: ожидается true/false")
    if mode == "LIVE" and not live_enabled:
        raise ConfigError("mode: LIVE требует live_enabled: true")
    currency = str(raw.get("account_currency", "USD")).upper()

    runtime_raw = raw.get("runtime")
    if isinstance(runtime_raw, Mapping):
        runtime_raw = {"pc_time_label": "ПК", "sessions_file": "", **runtime_raw}
    r = _section({"runtime": runtime_raw}, "runtime",
                 ("magic", "loop_interval_sec", "state_file", "log_file", "alert_repeat_min",
                  "entry_window_sec", "pc_time_label", "sessions_file"))
    runtime = RuntimeCfg(
        magic=_num(r["magic"], "runtime.magic", gt=0, integer=True),
        loop_interval_sec=_num(r["loop_interval_sec"], "runtime.loop_interval_sec", gt=0),
        state_file=str(r["state_file"]),
        log_file=str(r["log_file"]),
        alert_repeat_min=_num(r["alert_repeat_min"], "runtime.alert_repeat_min", ge=0, integer=True),
        entry_window_sec=_num(r["entry_window_sec"], "runtime.entry_window_sec", gt=0),
        pc_time_label=str(r["pc_time_label"] or "ПК").strip()[:20] or "ПК",
        sessions_file=str(r["sessions_file"] or ""),
    )

    strategy_raw = raw.get("strategy")
    if isinstance(strategy_raw, Mapping) and "atr_filter_enabled" not in strategy_raw:
        strategy_raw = {**strategy_raw, "atr_filter_enabled": True}   # по умолчанию ATR включён
    s = _section({"strategy": strategy_raw}, "strategy",
                 ("rsi_period", "rsi_price", "rsi_buy_zone", "rsi_sell_zone", "atr_period",
                  "pinbar_wick_min_ratio", "rr", "history_bars", "atr_filter_enabled"))
    if not isinstance(s["atr_filter_enabled"], bool):
        raise ConfigError("strategy.atr_filter_enabled: ожидается true/false")
    if str(s["rsi_price"]).lower() != "close":
        raise ConfigError("strategy.rsi_price: поддерживается только close")
    strategy = StrategyCfg(
        rsi_period=_num(s["rsi_period"], "strategy.rsi_period", gt=0, integer=True),
        rsi_price="close",
        rsi_buy_zone=_zone(s["rsi_buy_zone"], "strategy.rsi_buy_zone"),
        rsi_sell_zone=_zone(s["rsi_sell_zone"], "strategy.rsi_sell_zone"),
        atr_period=_num(s["atr_period"], "strategy.atr_period", gt=0, integer=True),
        pinbar_wick_min_ratio=_num(s["pinbar_wick_min_ratio"], "strategy.pinbar_wick_min_ratio", gt=0),
        rr=_num(s["rr"], "strategy.rr", gt=0),
        history_bars=_num(s["history_bars"], "strategy.history_bars", gt=0, integer=True),
        atr_filter_enabled=s["atr_filter_enabled"],
    )
    if strategy.pinbar_wick_min_ratio >= 1:
        raise ConfigError("strategy.pinbar_wick_min_ratio: должно быть < 1")
    if strategy.history_bars < max(strategy.rsi_period, strategy.atr_period) + 1:
        raise ConfigError("strategy.history_bars: меньше минимально нужного для RSI/ATR")
    if strategy.rsi_buy_zone[1] >= strategy.rsi_sell_zone[0]:
        raise ConfigError("strategy: зоны RSI пересекаются")

    if isinstance(raw.get("risk"), Mapping):   # необязательный параметр: нет — пауза после стопа выключена
        raw = {**raw, "risk": {"reentry_cooldown_hours": 0, **raw["risk"]}}
    k = _section(raw, "risk", ("risk_usd", "risk_usd_min", "risk_usd_max", "daily_loss_limit_usd",
                               "max_open_positions", "max_positions_per_symbol", "max_trades_per_day",
                               "margin_buffer_pct", "tick_max_age_sec", "order_retries", "reentry_cooldown_hours"))
    risk = RiskCfg(
        risk_usd=_num(k["risk_usd"], "risk.risk_usd", gt=0),
        risk_usd_min=_num(k["risk_usd_min"], "risk.risk_usd_min", gt=0),
        risk_usd_max=_num(k["risk_usd_max"], "risk.risk_usd_max", gt=0),
        daily_loss_limit_usd=_num(k["daily_loss_limit_usd"], "risk.daily_loss_limit_usd", gt=0),
        max_open_positions=_num(k["max_open_positions"], "risk.max_open_positions", gt=0, integer=True),
        max_positions_per_symbol=_num(k["max_positions_per_symbol"], "risk.max_positions_per_symbol", gt=0, integer=True),
        max_trades_per_day=_num(k["max_trades_per_day"], "risk.max_trades_per_day", gt=0, integer=True),
        margin_buffer_pct=_num(k["margin_buffer_pct"], "risk.margin_buffer_pct", ge=0),
        tick_max_age_sec=_num(k["tick_max_age_sec"], "risk.tick_max_age_sec", gt=0),
        order_retries=_num(k["order_retries"], "risk.order_retries", ge=0, integer=True),
        reentry_cooldown_hours=_num(k["reentry_cooldown_hours"], "risk.reentry_cooldown_hours", ge=0),
    )
    if not (risk.risk_usd_min <= risk.risk_usd <= risk.risk_usd_max):
        raise ConfigError("risk.risk_usd: должно быть в [risk_usd_min, risk_usd_max]")
    if risk.order_retries > 2:
        raise ConfigError("risk.order_retries: не более 2 по ТЗ")

    if isinstance(raw.get("kill_switch"), Mapping):   # необязательные параметры кластера стопов
        raw = {**raw, "kill_switch": {"sl_cluster_enabled": False, "sl_cluster_window_min": 60, **raw["kill_switch"]}}
    ks = _section(raw, "kill_switch", ("connection_lost_sec", "max_consecutive_sl", "spread_multiplier", "sl_cluster_enabled", "sl_cluster_window_min"))
    if not isinstance(ks["sl_cluster_enabled"], bool): raise ConfigError("kill_switch.sl_cluster_enabled: ожидается true/false")
    kill = KillSwitchCfg(
        connection_lost_sec=_num(ks["connection_lost_sec"], "kill_switch.connection_lost_sec", gt=0),
        max_consecutive_sl=_num(ks["max_consecutive_sl"], "kill_switch.max_consecutive_sl", gt=0, integer=True),
        spread_multiplier=_num(ks["spread_multiplier"], "kill_switch.spread_multiplier", gt=1),
        sl_cluster_enabled=ks["sl_cluster_enabled"],
        sl_cluster_window_min=_num(ks["sl_cluster_window_min"], "kill_switch.sl_cluster_window_min", gt=0),
    )

    d = raw.get("defaults") or {}
    if not isinstance(d, Mapping):
        raise ConfigError("defaults: ожидается секция")
    unknown = set(d) - set(_DEFAULT_KEYS)
    if unknown:
        raise ConfigError(f"defaults: неизвестные ключи {sorted(unknown)} "
                          "(поля в пунктах задаются только у символа)")

    syms_raw = raw.get("symbols")
    if not isinstance(syms_raw, Mapping) or not syms_raw:
        raise ConfigError("symbols: нужен хотя бы один символ")
    symbols: Dict[str, SymbolCfg] = {}
    brokers_seen: Dict[str, str] = {}
    for name, sr in syms_raw.items():
        where = f"symbols.{name}"
        if not isinstance(sr, Mapping):
            raise ConfigError(f"{where}: ожидается секция")
        unknown = set(sr) - set(_SYMBOL_KEYS)
        if unknown:
            raise ConfigError(f"{where}: неизвестные ключи {sorted(unknown)}")
        missing = [x for x in _SYMBOL_REQUIRED if x not in sr]
        if missing:
            raise ConfigError(f"{where}: не заданы {missing}")
        merged = {**d, **sr}
        for x in _DEFAULT_KEYS:
            if x not in merged:
                raise ConfigError(f"{where}.{x}: не задан ни у символа, ни в defaults")
        tf = str(merged["timeframe"]).upper()
        if tf not in TIMEFRAMES:
            raise ConfigError(f"{where}.timeframe: допустимо {TIMEFRAMES}")
        enabled = merged.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigError(f"{where}.enabled: ожидается true/false")
        broker = str(merged["broker_symbol"]).strip()
        if not broker:
            raise ConfigError(f"{where}.broker_symbol: пусто")
        if broker in brokers_seen:
            raise ConfigError(f"{where}.broker_symbol '{broker}' уже используется в {brokers_seen[broker]}")
        brokers_seen[broker] = str(name)
        symbols[str(name)] = SymbolCfg(
            name=str(name),
            broker_symbol=broker,
            enabled=enabled,
            timeframe=tf,
            session=Session.parse(merged["session"]),
            atr_mult=_num(merged["atr_mult"], f"{where}.atr_mult", gt=0),
            max_trades_per_day=_num(merged["max_trades_per_day"], f"{where}.max_trades_per_day", gt=0, integer=True),
            sl_buffer_points=_num(merged["sl_buffer_points"], f"{where}.sl_buffer_points", ge=0, integer=True),
            max_spread_points=_num(merged["max_spread_points"], f"{where}.max_spread_points", gt=0, integer=True),
            deviation_points=_num(merged["deviation_points"], f"{where}.deviation_points", ge=0, integer=True),
        )
    if not any(s.enabled for s in symbols.values()):
        raise ConfigError("symbols: нет ни одного символа с enabled: true")

    groups = []
    cg = raw.get("correlation_groups") or {}
    if not isinstance(cg, Mapping):
        raise ConfigError("correlation_groups: ожидается секция")
    for gname, g in cg.items():
        gg = _section(cg, gname, ("symbols", "max_positions"), "correlation_groups.")
        members = tuple(str(x) for x in gg["symbols"])
        for m in members:
            if m not in symbols:
                raise ConfigError(f"correlation_groups.{gname}: символ '{m}' не описан в symbols")
        groups.append(CorrelationGroup(
            str(gname), members,
            _num(gg["max_positions"], f"correlation_groups.{gname}.max_positions", gt=0, integer=True),
        ))

    charts = raw.get("telegram_charts_enabled", False)   # нет параметра — функция выключена
    if not isinstance(charts, bool): raise ConfigError("telegram_charts_enabled: ожидается true/false")
    return Config(mode, live_enabled, currency, runtime, strategy, risk, kill, tuple(groups), symbols, charts)


def load_config(path: str) -> Config:
    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    return parse_config(raw)


def load_env_file(path: str = ".env") -> None:
    """Минимальный загрузчик .env: KEY=VALUE, не перезаписывает заданные переменные."""
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key, val = key.strip(), val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
