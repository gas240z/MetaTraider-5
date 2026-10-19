"""Служебные команды.

  python -m bot.cli check   [--config ...]   — только чтение: терминал, счёт, символы,
                                               последние свечи, RSI/ATR/pinbar, пробный
                                               расчёт лота и order_check. Ордера НЕ отправляются.
  python -m bot.cli unlock --confirm         — снять блокировку kill-switch (бот должен быть остановлен).
  python -m bot.cli telegram-test            — отправить тестовое сообщение через notifier бота.
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timezone
from typing import Callable, List, Optional

from . import mt5const as C
from .config import Config, load_config, load_env_file
from .logger import JsonLogger
from .mt5_gateway import Gateway, gmt_offset_minutes
from .risk_engine import round_price
from .signal_engine import classify_pinbar, evaluate, to_points
from .sizing import size_position
from .state import StateStore
from .symbols import StartupError, startup_checks
from .tables import kv, table
from .types import OrderPlan, Signal

Out = Callable[[str], None]
HEARTBEAT_FRESH_SEC = 15

ACCOUNT_TYPES = {C.ACCOUNT_TRADE_MODE_DEMO: "DEMO", C.ACCOUNT_TRADE_MODE_CONTEST: "CONTEST",
                 C.ACCOUNT_TRADE_MODE_REAL: "REAL"}
FILLING_NAMES = {C.ORDER_FILLING_FOK: "FOK", C.ORDER_FILLING_IOC: "IOC", C.ORDER_FILLING_RETURN: "RETURN"}


def _t(ts: Optional[int]) -> str:
    if ts is None:
        return "—"
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def _filling_bits(mode: int) -> str:
    parts = [n for bit, n in ((C.SYMBOL_FILLING_FOK, "FOK"), (C.SYMBOL_FILLING_IOC, "IOC")) if mode & bit]
    return "+".join(parts) or "RETURN"


# ======================================================================
# check
# ======================================================================

def run_check(gw: Gateway, cfg: Config, out: Out = print,
              utc_now: Callable[[], float] = time.time) -> int:
    out("=== MetaTraider: проверка (только чтение, ордера не отправляются) ===\n")

    # ---------------- терминал и счёт
    term = gw.terminal_status()
    acc = gw.account()
    acc_type = ACCOUNT_TYPES.get(acc.trade_mode, str(acc.trade_mode)) if acc else "—"
    pairs = [
        ["Терминал подключён", term.connected],
        ["Алготорговля в терминале", term.trade_allowed],
        ["Режим в config", f"{cfg.mode} (live_enabled={cfg.live_enabled})"],
        ["Счёт", acc.login if acc else "недоступен"],
        ["Тип счёта", acc_type],
        ["Валюта счёта / в config", f"{acc.currency if acc else '—'} / {cfg.account_currency}"],
        ["Баланс / Equity / Своб. маржа",
         f"{acc.balance:.2f} / {acc.equity:.2f} / {acc.margin_free:.2f}" if acc else "—"],
        ["Торговля по счёту / экспертами",
         f"{'да' if acc.trade_allowed else 'нет'} / {'да' if acc.trade_expert else 'нет'}" if acc else "—"],
    ]
    # ---------------- время сервера
    ticks = {}
    for name, sc in cfg.symbols.items():
        t = gw.tick(sc.broker_symbol)
        if t is not None:
            ticks[name] = t
    newest = max((t.time for t in ticks.values()), default=None)
    now = utc_now()
    off = gmt_offset_minutes(newest, now) if newest is not None else None
    pairs += [
        ["Время сервера (посл. тик)", _t(newest)],
        ["UTC сейчас", _t(int(now))],
        ["Смещение сервера от GMT",
         "не определено (нет свежих тиков)" if off is None else
         f"GMT{'+' if off >= 0 else '-'}{abs(off) // 60:02d}:{abs(off) % 60:02d}"],
    ]
    out(kv(pairs))

    # ---------------- символы
    out("\n--- Символы (сессии — время сервера) ---")
    rows, specs = [], {}
    for name, sc in cfg.symbols.items():
        spec = gw.symbol_spec(name, sc.broker_symbol)
        specs[name] = spec
        t = ticks.get(name)
        if spec is None:
            rows.append([name, sc.broker_symbol, sc.enabled, "НЕ НАЙДЕН"] + [""] * 10)
            continue
        spread = round((t.ask - t.bid) / spec.point) if t else None
        method = "tick_value" if spec.currency_profit.upper() == cfg.account_currency else "order_calc_profit"
        rows.append([
            name, sc.broker_symbol, sc.enabled,
            ("ok" if spec.visible and spec.trade_mode == C.SYMBOL_TRADE_MODE_FULL else
             f"visible={spec.visible} trade_mode={spec.trade_mode}"),
            spec.point, spec.digits, spec.tick_size, spec.tick_value,
            f"{spec.volume_min}/{spec.volume_step}/{spec.volume_max}", spec.stops_level,
            f"{_filling_bits(spec.filling_mode)} -> {FILLING_NAMES.get(C.filling_for(spec.filling_mode))}",
            f"{spread}/{sc.max_spread_points}", spec.currency_profit, method,
        ])
    out(table(["Символ", "У брокера", "enabled", "Статус", "point", "digits", "tick_size", "tick_value",
               "vol min/step/max", "stops", "filling", "спред/лимит", "валюта P/L", "расчёт лота"], rows))

    # ---------------- свечи, индикаторы, пробный лот
    for name, sc in cfg.symbols.items():
        spec = specs[name]
        if spec is None:
            continue
        out(f"\n--- {name} ({sc.broker_symbol}, {sc.timeframe}, сессия {sc.session.text}, "
            f"enabled={'да' if sc.enabled else 'нет'}) ---")
        candles = gw.closed_candles(sc.broker_symbol, sc.timeframe, cfg.strategy.history_bars)
        if not candles:
            out("  нет закрытых свечей")
            continue
        params = cfg.signal_params(name, spec.point)
        px = lambda v: f"{v:.{spec.digits}f}"
        brow = []
        for k in (2, 1, 0):
            if len(candles) - k <= 0:
                continue
            window = candles[: len(candles) - k]
            c = window[-1]
            r = evaluate(window, params)
            pin = classify_pinbar(c, spec.point, params.wick_min_ratio)
            kind = "БЫЧИЙ" if pin.bullish else ("МЕДВЕЖИЙ" if pin.bearish else "—")
            brow.append([
                _t(c.time), px(c.open), px(c.high), px(c.low), px(c.close),
                "—" if r.rsi is None else f"{r.rsi:.2f}",
                "—" if r.atr is None else f"{r.atr / spec.point:.1f}",
                pin.range_pts, f"{pin.lower_wick_ratio:.1%}", f"{pin.upper_wick_ratio:.1%}", kind,
                "—" if r.range_ok is None else r.range_ok, r.signal.value, r.reason.value,
            ])
        out(table(["Бар (открытие)", "Open", "High", "Low", "Close", "RSI(14)", "ATR(14) п.", "Диапазон п.",
                   "Ниж. тень", "Верх. тень", "Pinbar", "Диапазон>=ATR×k", "Сигнал", "Причина"], brow))
        out("  Последняя строка — последняя закрытая свеча (индекс 1). Сверьте с графиком в терминале.")

        t = ticks.get(name)
        if t is None:
            out("  нет тика — пробный расчёт лота пропущен")
            continue
        last = candles[-1]
        buffer = sc.sl_buffer_points * spec.point
        srows = []
        for direction in (Signal.BUY, Signal.SELL):
            if direction is Signal.BUY:
                entry = t.ask
                sl = round_price(last.low - buffer, spec.tick_size, spec.digits, "down")
                bad = sl >= entry
                tp = round_price(entry + cfg.strategy.rr * (entry - sl), spec.tick_size, spec.digits, "nearest")
            else:
                entry = t.bid
                sl = round_price(last.high + buffer, spec.tick_size, spec.digits, "up")
                bad = sl <= entry
                tp = round_price(entry - cfg.strategy.rr * (sl - entry), spec.tick_size, spec.digits, "nearest")
            if bad:
                srows.append([direction.value, px(entry), px(sl), "—", "—", "—", "—", "—", "—", "—", "цена уже за SL"])
                continue
            sz = size_position(spec, direction, entry, sl, cfg.risk.risk_usd, cfg.risk.risk_usd_max,
                               cfg.account_currency, gw.calc_profit)
            check_txt, margin_txt = "—", "—"
            if sz.ok:
                margin = gw.calc_margin(direction, sc.broker_symbol, sz.volume, entry)
                margin_txt = "—" if margin is None else f"{margin:.2f}"
                plan = OrderPlan(name, sc.broker_symbol, direction, sz.volume, entry, sl, tp,
                                 sc.deviation_points, cfg.runtime.magic, f"{name[:18]}|check",
                                 C.filling_for(spec.filling_mode), sz.risk_usd)
                res = gw.order_check(plan.to_request(C.TRADE_ACTION_DEAL, C.ORDER_TYPE_BUY,
                                                     C.ORDER_TYPE_SELL, C.ORDER_TIME_GTC))
                check_txt = f"{'OK' if res.retcode in C.ORDER_CHECK_OK else 'ОШИБКА'} {res.retcode} {res.comment}"
            srows.append([direction.value, px(entry), px(sl), px(tp), abs(to_points(entry, spec.point) - to_points(sl, spec.point)),
                          f"{sz.loss_per_lot:.2f}", sz.volume if sz.ok else "—", f"{sz.risk_usd:.2f}",
                          sz.method, margin_txt, check_txt if sz.ok else f"отказ: {sz.reason}"])
        out(f"  Пробный вход по текущей цене, SL за экстремум последней свечи ± {sc.sl_buffer_points} п., "
            f"risk_usd={cfg.risk.risk_usd:g}:")
        out(table(["Напр.", "Вход", "SL", "TP", "До SL п.", "Убыток/лот $", "Лот", "Риск $", "Метод",
                   "Маржа", "order_check"], srows))

    # ---------------- итог проверок старта
    out("\n--- Проверки при старте ---")
    try:
        startup_checks(gw, cfg, JsonLogger(None), utc_now=utc_now)
    except StartupError as e:
        out("НЕ ПРОЙДЕНЫ — бот не запустится:")
        for f in e.failures:
            out(f"  - {f}")
        return 1
    out("Пройдены. Бот может быть запущен в режиме " + cfg.mode + ".")
    return 0


# ======================================================================
# unlock
# ======================================================================

def run_unlock(cfg: Config, confirm: bool, out: Out = print, log: Optional[JsonLogger] = None,
               notify: Optional[Callable[[str, dict], None]] = None,
               now: Callable[[], float] = time.time) -> int:
    from .main import read_heartbeat
    hb = read_heartbeat(cfg.runtime.state_file)
    if hb and hb.get("status") != "stopped" and now() - float(hb.get("ts", 0)) < HEARTBEAT_FRESH_SEC:
        out(f"Бот, похоже, запущен (heartbeat {hb.get('written_at')}, pid {hb.get('pid')}). "
            "Остановите его и повторите.")
        return 2
    store = StateStore(cfg.runtime.state_file)
    state = store.load()
    ks = state.global_.kill_switch
    if not ks.active:
        out("Блокировки kill-switch нет.")
        return 0
    out(f"Kill-switch активен с {ks.at}\n  причина: {ks.reason}\n"
        f"  позиции закрыты: {'да' if ks.positions_closed else 'НЕТ — проверьте терминал'}\n"
        f"  серия стопов: {state.global_.consecutive_sl}")
    if not confirm:
        out("Чтобы снять блокировку, повторите с флагом --confirm")
        return 1
    reason = ks.reason
    ks.active = False
    ks.reason = ""
    ks.at = None
    ks.positions_closed = False
    state.global_.consecutive_sl = 0
    store.save(state)
    if log:
        log.log("event", level="WARNING", event="kill_switch_unlocked", previous_reason=reason)
    if notify:
        notify("kill_switch_unlocked", {"reason": f"было: {reason}", "consecutive_sl": "сброшена в 0"})
    out("Блокировка снята, серия стопов сброшена. Бот можно запускать.")
    return 0


# ======================================================================
# telegram-test
# ======================================================================

def run_telegram_test(notifier, mode: str, out: Out = print) -> int:
    from .notifier import format_message
    text = format_message("telegram_test", {
        "mode": mode, "time_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "note": "проверка связи MetaTraider, ордеров нет"}, mode)
    ok, err = notifier.send_now(text)
    if ok:
        out("Telegram: доставлено.")
        return 0
    out(f"Telegram: НЕ доставлено — {err}")
    return 1


# ======================================================================
# entry point
# ======================================================================

def main(argv: Optional[List[str]] = None) -> int:  # pragma: no cover - нужен терминал
    from .main import check_python
    check_python()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass
    ap = argparse.ArgumentParser(prog="python -m bot.cli")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_check = sub.add_parser("check", help="проверка терминала и символов (только чтение)")
    p_check.add_argument("--config", default="config/config.yaml")
    p_unlock = sub.add_parser("unlock", help="снять блокировку kill-switch")
    p_unlock.add_argument("--config", default="config/config.yaml")
    p_unlock.add_argument("--confirm", action="store_true")
    p_tg = sub.add_parser("telegram-test", help="тестовое сообщение в Telegram")
    p_tg.add_argument("--config", default="config/config.yaml")
    args = ap.parse_args(argv)
    load_env_file(".env")
    cfg = load_config(args.config)

    if args.cmd == "telegram-test":
        from .notifier import TelegramNotifier
        return run_telegram_test(TelegramNotifier(JsonLogger(cfg.runtime.log_file), cfg.mode), cfg.mode)

    if args.cmd == "unlock":
        from .notifier import TelegramNotifier
        log = JsonLogger(cfg.runtime.log_file)
        n = TelegramNotifier(log, cfg.mode)
        n.start()
        try:
            return run_unlock(cfg, args.confirm, log=log, notify=n.notify)
        finally:
            n.flush(5)
            n.stop()

    from .mt5_gateway import MT5Gateway
    gw = MT5Gateway()
    if not gw.connect():
        print(f"Не удалось подключиться к терминалу: {gw.last_error()}")
        return 1
    try:
        return run_check(gw, cfg)
    finally:
        gw.shutdown()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
