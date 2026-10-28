"""FakeGateway: имитация терминала MT5 для тестов (без пакета MetaTrader5)."""
from __future__ import annotations

import copy
import math
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Union

import yaml

from bot import mt5const as C
from bot.config import Config, parse_config
from bot.types import (AccountInfo, BrokerResult, Candle, DealInfo, PositionInfo, Signal,
                       SignalReason, SignalResult, SymbolSpec, TerminalStatus, TickInfo)

import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXAMPLE = os.path.join(ROOT, "tests", "config.test.yaml")          # стабильный конфиг для тестов
EXNESS_EXAMPLE = os.path.join(ROOT, "config", "config.example.yaml")  # рабочий пример (Exness, суффикс m)

# 2026-10-19 10:00:00 «время сервера» как epoch
SERVER_NOW = int(datetime(2026, 10, 19, 10, 0, tzinfo=timezone.utc).timestamp())
BAR_TIME = SERVER_NOW - 3600
SERVER_GMT_OFFSET_MIN = 180                    # сервер GMT+3
UTC_NOW = SERVER_NOW - SERVER_GMT_OFFSET_MIN * 60


def raw_example() -> Dict[str, Any]:
    with open(EXAMPLE, encoding="utf-8") as f:
        return yaml.safe_load(f)


def raw_exness() -> Dict[str, Any]:
    with open(EXNESS_EXAMPLE, encoding="utf-8") as f:
        return yaml.safe_load(f)


def make_cfg(mutate: Optional[Callable[[Dict[str, Any]], None]] = None, exness: bool = False) -> Config:
    raw = raw_exness() if exness else raw_example()
    if mutate:
        mutate(raw)
    return parse_config(raw)


def spec(name: str, broker: str, **kw) -> SymbolSpec:
    presets = {
        "EURUSD": dict(point=1e-5, digits=5, tick_size=1e-5, tick_value=1.0, contract_size=100000,
                       currency_profit="USD", currency_margin="EUR"),
        "GBPUSD": dict(point=1e-5, digits=5, tick_size=1e-5, tick_value=1.0, contract_size=100000,
                       currency_profit="USD", currency_margin="GBP"),
        "USDJPY": dict(point=1e-3, digits=3, tick_size=1e-3, tick_value=0.6667, contract_size=100000,
                       currency_profit="JPY", currency_margin="USD"),
        "US500": dict(point=0.01, digits=2, tick_size=0.01, tick_value=0.01, contract_size=1,
                      currency_profit="USD", currency_margin="USD"),
        "NAS100": dict(point=0.01, digits=2, tick_size=0.01, tick_value=0.01, contract_size=1,
                       currency_profit="USD", currency_margin="USD"),
        "US30": dict(point=0.01, digits=2, tick_size=0.01, tick_value=0.01, contract_size=1,
                     currency_profit="USD", currency_margin="USD"),
        "GER40": dict(point=0.01, digits=2, tick_size=0.01, tick_value=0.0108, contract_size=1,
                      currency_profit="EUR", currency_margin="EUR"),
        # Exness (суффикс m) — оценочные спецификации; реальные значения показывает check
        "EURUSDm": dict(point=1e-5, digits=5, tick_size=1e-5, tick_value=1.0, contract_size=100000,
                        currency_profit="USD", currency_margin="EUR"),
        "GBPUSDm": dict(point=1e-5, digits=5, tick_size=1e-5, tick_value=1.0, contract_size=100000,
                        currency_profit="USD", currency_margin="GBP"),
        "USDJPYm": dict(point=1e-3, digits=3, tick_size=1e-3, tick_value=0.6667, contract_size=100000,
                        currency_profit="JPY", currency_margin="USD"),
        "USTECm": dict(point=0.01, digits=2, tick_size=0.01, tick_value=0.01, contract_size=1,
                       currency_profit="USD", currency_margin="USD"),
        "US500m": dict(point=0.01, digits=2, tick_size=0.01, tick_value=0.01, contract_size=1,
                       currency_profit="USD", currency_margin="USD"),
        "US30m": dict(point=0.1, digits=1, tick_size=0.1, tick_value=0.1, contract_size=1,
                      currency_profit="USD", currency_margin="USD"),
        "XAUUSDm": dict(point=0.001, digits=3, tick_size=0.001, tick_value=0.1, contract_size=100,
                        currency_profit="USD", currency_margin="USD"),
        "XAGUSDm": dict(point=0.001, digits=3, tick_size=0.001, tick_value=5.0, contract_size=5000,
                        currency_profit="USD", currency_margin="USD"),
    }
    base = dict(volume_min=0.01, volume_step=0.01, volume_max=100.0, stops_level=0, freeze_level=0,
                trade_mode=C.SYMBOL_TRADE_MODE_FULL, filling_mode=C.SYMBOL_FILLING_IOC, visible=True)
    base.update(presets[broker])
    base.update(kw)
    return SymbolSpec(name=name, broker_symbol=broker, **base)


# USD за 1 единицу валюты прибыли
FX_TO_USD = {"USD": 1.0, "JPY": 1 / 150.0, "EUR": 1.08}


class FakeGateway:
    def __init__(self) -> None:
        self.connected = True
        self.algo_allowed = True
        self.acc: Optional[AccountInfo] = AccountInfo(
            login=123, currency="USD", balance=1000.0, equity=1000.0, margin_free=1000.0,
            trade_allowed=True, trade_expert=True, trade_mode=C.ACCOUNT_TRADE_MODE_DEMO)
        self.specs: Dict[str, SymbolSpec] = {
            "EURUSD": spec("EURUSD", "EURUSD"),
            "GBPUSD": spec("GBPUSD", "GBPUSD"),
            "USDJPY": spec("USDJPY", "USDJPY"),
            "US500": spec("SP500", "US500"),
            "NAS100": spec("Nasdaq100", "NAS100"),
            "US30": spec("DJI", "US30"),
            "GER40": spec("DAX", "GER40"),
        }
        self.ticks: Dict[str, TickInfo] = {
            "EURUSD": TickInfo(1.08000, 1.08010, SERVER_NOW, 1.0),
            "GBPUSD": TickInfo(1.30000, 1.30015, SERVER_NOW, 1.0),
            "USDJPY": TickInfo(150.000, 150.010, SERVER_NOW, 1.0),
            "US500": TickInfo(6000.00, 6000.50, SERVER_NOW, 1.0),
            "NAS100": TickInfo(21000.00, 21001.00, SERVER_NOW, 1.0),
            "US30": TickInfo(45000.00, 45002.00, SERVER_NOW, 1.0),
        }
        self.candles: Dict[str, List[Candle]] = {}
        self.pos: List[PositionInfo] = []
        self.deal_list: List[DealInfo] = []
        self.margin_per_lot: Dict[str, Optional[float]] = {}
        self.check_result = BrokerResult(0, "Done")
        # очередь ответов order_send; пустая -> DONE
        self.send_queue: List[Union[BrokerResult, Callable[[Dict[str, Any]], BrokerResult]]] = []
        self.position_tweak: Optional[Callable[[PositionInfo], Optional[PositionInfo]]] = None
        self.sent: List[Dict[str, Any]] = []
        self.checked: List[Dict[str, Any]] = []
        self.calc_profit_none = False
        self.next_ticket = 1000
        self.raise_on_positions = False
        self.rate_spread: Dict[str, int] = {}
        self.data_path: Optional[str] = None                 # папка данных терминала
        self.forming: Dict[str, Candle] = {}                 # текущая незакрытая свеча (дашборд)
        self.day_change: Dict[str, float] = {}               # изменение за день, % (дашборд)
        self.raise_on_live = False
        self.m1_times: Dict[str, List[int]] = {}             # времена M1-баров (расписание из истории)

    # ------------------------------------------------------------ protocol
    def terminal_status(self) -> TerminalStatus:
        return TerminalStatus(self.connected, self.algo_allowed)

    def account(self) -> Optional[AccountInfo]:
        return self.acc

    def symbol_spec(self, name: str, broker_symbol: str) -> Optional[SymbolSpec]:
        s = self.specs.get(broker_symbol)
        return None if s is None else replace(s, name=name)

    def tick(self, broker_symbol: str) -> Optional[TickInfo]:
        return self.ticks.get(broker_symbol)

    def closed_candles(self, broker_symbol: str, timeframe: str, count: int) -> List[Candle]:
        return list(self.candles.get(broker_symbol, []))[-count:]

    def closed_rates(self, broker_symbol: str, timeframe: str, count: int):
        spread = self.rate_spread.get(broker_symbol, 10)
        return [(c, spread) for c in self.closed_candles(broker_symbol, timeframe, count)]

    def forming_candle(self, broker_symbol: str, timeframe: str) -> Optional[Candle]:
        if self.raise_on_live:
            raise RuntimeError("live quote failure")
        return self.forming.get(broker_symbol)

    def price_change_pct(self, broker_symbol: str, bid: float) -> Optional[float]:
        return self.day_change.get(broker_symbol)

    def terminal_data_path(self) -> Optional[str]:
        return self.data_path

    def m1_bar_times(self, broker_symbol: str, count: int) -> List[int]:
        return list(self.m1_times.get(broker_symbol, []))[-count:]

    def positions(self, magic: int) -> List[PositionInfo]:
        if self.raise_on_positions:
            raise ConnectionError("нет связи")
        return [p for p in self.pos if p.magic == magic]

    def deals(self, from_server_ts: int, magic: int) -> List[DealInfo]:
        return [d for d in self.deal_list if d.magic == magic and d.time >= from_server_ts]

    def calc_profit(self, direction: Signal, broker_symbol: str, volume: float,
                    price_open: float, price_close: float) -> Optional[float]:
        if self.calc_profit_none:
            return None
        s = self.specs[broker_symbol]
        sign = 1 if direction is Signal.BUY else -1
        raw = (price_close - price_open) * s.contract_size * volume * sign
        if s.currency_profit == "JPY":
            return raw / price_close          # JPY -> USD по курсу USDJPY
        return raw * FX_TO_USD[s.currency_profit]

    def calc_margin(self, direction: Signal, broker_symbol: str, volume: float,
                    price: float) -> Optional[float]:
        per_lot = self.margin_per_lot.get(broker_symbol, 1000.0)
        return None if per_lot is None else per_lot * volume

    def order_check(self, request: Dict[str, Any]) -> BrokerResult:
        self.checked.append(copy.deepcopy(request))
        return self.check_result

    def order_send(self, request: Dict[str, Any]) -> BrokerResult:
        self.sent.append(copy.deepcopy(request))
        r: BrokerResult
        if not self.connected:
            return BrokerResult(10031, "No connection")
        if self.send_queue:
            item = self.send_queue.pop(0)
            r = item(request) if callable(item) else item
        else:
            r = BrokerResult(C.TRADE_RETCODE_DONE, "Request executed")
        if r.retcode in (C.TRADE_RETCODE_DONE, C.TRADE_RETCODE_DONE_PARTIAL, C.TRADE_RETCODE_PLACED):
            if "position" in request:          # закрытие
                self.pos = [p for p in self.pos if p.ticket != request["position"]]
                return r
            self.next_ticket += 1
            p = PositionInfo(
                ticket=self.next_ticket, symbol=request["symbol"],
                direction=Signal.BUY if request["type"] == C.ORDER_TYPE_BUY else Signal.SELL,
                volume=request["volume"], price_open=request["price"], sl=request["sl"],
                tp=request["tp"], profit=0.0, magic=request["magic"], comment=request["comment"],
                time=SERVER_NOW)
            if self.position_tweak:
                p = self.position_tweak(p)
            if p is not None:
                self.pos.append(p)
            return replace(r, order=self.next_ticket, price=request["price"], volume=request["volume"])
        return r

    def last_error(self) -> str:
        return "1: fake error"


def buy_signal(symbol_low: float = 1.07900, high: float = 1.08020, bar_time: int = BAR_TIME,
               rsi: float = 25.0) -> SignalResult:
    c = Candle(bar_time, high - (high - symbol_low) * 0.1, high, symbol_low, high)
    return SignalResult(Signal.BUY, SignalReason.SIGNAL_BUY, "test", bar_time=bar_time, rsi=rsi,
                        rsi_zone="BUY", candle=c)


def sell_signal(low: float = 1.07990, high: float = 1.08100, bar_time: int = BAR_TIME,
                rsi: float = 75.0) -> SignalResult:
    c = Candle(bar_time, low + (high - low) * 0.1, high, low, low)
    return SignalResult(Signal.SELL, SignalReason.SIGNAL_SELL, "test", bar_time=bar_time, rsi=rsi,
                        rsi_zone="SELL", candle=c)


def position(symbol: str = "GBPUSD", direction: Signal = Signal.BUY, volume: float = 0.1,
             price_open: float = 1.30000, sl: float = 1.29850, tp: float = 1.30750,
             profit: float = 0.0, magic: int = 20261019, comment: str = "", ticket: int = 1) -> PositionInfo:
    return PositionInfo(ticket, symbol, direction, volume, price_open, sl, tp, profit, magic, comment, SERVER_NOW)


def deal(ticket: int, entry: int, reason: int = 0, profit: float = 0.0, commission: float = 0.0,
         time: int = SERVER_NOW - 600, magic: int = 20261019, comment: str = "",
         symbol: str = "EURUSD") -> DealInfo:
    return DealInfo(ticket, ticket, symbol, time, entry, reason, 0.1, 1.08, profit, commission, 0.0, magic, comment)
