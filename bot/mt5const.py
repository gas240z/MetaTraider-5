"""Константы MetaTrader 5.

Если пакет MetaTrader5 установлен — значения берутся из него; иначе
используются документированные числовые значения (для тестов и бэктеста
на машине без терминала).
"""
from __future__ import annotations

try:  # pragma: no cover - зависит от платформы
    import MetaTrader5 as _mt5  # type: ignore
except Exception:  # pragma: no cover
    _mt5 = None


def _c(name: str, default: int) -> int:
    return int(getattr(_mt5, name, default)) if _mt5 is not None else default


TRADE_ACTION_DEAL = _c("TRADE_ACTION_DEAL", 1)
ORDER_TYPE_BUY = _c("ORDER_TYPE_BUY", 0)
ORDER_TYPE_SELL = _c("ORDER_TYPE_SELL", 1)
ORDER_TIME_GTC = _c("ORDER_TIME_GTC", 0)
ORDER_FILLING_FOK = _c("ORDER_FILLING_FOK", 0)
ORDER_FILLING_IOC = _c("ORDER_FILLING_IOC", 1)
ORDER_FILLING_RETURN = _c("ORDER_FILLING_RETURN", 2)

# битовая маска symbol_info.filling_mode
SYMBOL_FILLING_FOK = 1
SYMBOL_FILLING_IOC = 2

SYMBOL_TRADE_MODE_DISABLED = _c("SYMBOL_TRADE_MODE_DISABLED", 0)
SYMBOL_TRADE_MODE_FULL = _c("SYMBOL_TRADE_MODE_FULL", 4)

ACCOUNT_TRADE_MODE_DEMO = _c("ACCOUNT_TRADE_MODE_DEMO", 0)
ACCOUNT_TRADE_MODE_CONTEST = _c("ACCOUNT_TRADE_MODE_CONTEST", 1)
ACCOUNT_TRADE_MODE_REAL = _c("ACCOUNT_TRADE_MODE_REAL", 2)

POSITION_TYPE_BUY = _c("POSITION_TYPE_BUY", 0)
POSITION_TYPE_SELL = _c("POSITION_TYPE_SELL", 1)

DEAL_ENTRY_IN = _c("DEAL_ENTRY_IN", 0)
DEAL_ENTRY_OUT = _c("DEAL_ENTRY_OUT", 1)
DEAL_ENTRY_INOUT = _c("DEAL_ENTRY_INOUT", 2)
DEAL_ENTRY_OUT_BY = _c("DEAL_ENTRY_OUT_BY", 3)
DEAL_REASON_SL = _c("DEAL_REASON_SL", 4)
DEAL_REASON_TP = _c("DEAL_REASON_TP", 5)

TRADE_RETCODE_REQUOTE = _c("TRADE_RETCODE_REQUOTE", 10004)
TRADE_RETCODE_PLACED = _c("TRADE_RETCODE_PLACED", 10008)
TRADE_RETCODE_DONE = _c("TRADE_RETCODE_DONE", 10009)
TRADE_RETCODE_DONE_PARTIAL = _c("TRADE_RETCODE_DONE_PARTIAL", 10010)
TRADE_RETCODE_PRICE_OFF = _c("TRADE_RETCODE_PRICE_OFF", 10021)

RETRYABLE_RETCODES = frozenset({TRADE_RETCODE_REQUOTE, TRADE_RETCODE_PRICE_OFF})
ORDER_CHECK_OK = frozenset({0, TRADE_RETCODE_DONE})


def filling_for(symbol_filling_mode: int) -> int:
    """Тип исполнения, который разрешает символ."""
    if symbol_filling_mode & SYMBOL_FILLING_FOK:
        return ORDER_FILLING_FOK
    if symbol_filling_mode & SYMBOL_FILLING_IOC:
        return ORDER_FILLING_IOC
    return ORDER_FILLING_RETURN
