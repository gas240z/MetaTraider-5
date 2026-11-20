"""Служебные команды.

  python -m bot.cli check   [--config ...]   — только чтение: терминал, счёт, символы,
                                               последние свечи, RSI/ATR/pinbar, пробный
                                               расчёт лота и order_check. Ордера НЕ отправляются.
  python -m bot.cli report --days 7          — отчёт по логам: свечи, сигналы, отказы по причинам,
                                               сделки, результат, блокировки по спреду.
  python -m bot.cli unlock --confirm         — снять блокировку kill-switch (бот должен быть остановлен).
  python -m bot.cli telegram-test            — отправить тестовое сообщение через notifier бота
                                               и тестовую картинку-график (тем же кодом, что у бота).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

from . import mt5const as C
from . import timefmt
from . import execution_log
from .config import Config, load_config, load_env_file
from .logger import JsonLogger
from .mt5_gateway import Gateway, gmt_offset_minutes
from .risk_engine import round_price
from .sessions import MAX_FILE_AGE_DAYS, default_file_path, describe_conflicts, load_broker_sessions
from .signal_engine import atr_pts, classify_pinbar, evaluate, to_points
from .sizing import size_position
from .state import StateStore
from .symbols import NETTING_WARNING, StartupError, startup_checks
from .tables import kv, table
from .types import OrderPlan, Signal, tick_server_now

Out = Callable[[str], None]
HEARTBEAT_FRESH_SEC = 15

ACCOUNT_TYPES = {C.ACCOUNT_TRADE_MODE_DEMO: "DEMO", C.ACCOUNT_TRADE_MODE_CONTEST: "CONTEST",
                 C.ACCOUNT_TRADE_MODE_REAL: "REAL"}
MARGIN_MODES = {C.ACCOUNT_MARGIN_MODE_RETAIL_NETTING: "неттинг (NETTING)",
                C.ACCOUNT_MARGIN_MODE_EXCHANGE: "биржевой (EXCHANGE)",
                C.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING: "хеджинг (HEDGING)"}
FILLING_NAMES = {C.ORDER_FILLING_FOK: "FOK", C.ORDER_FILLING_IOC: "IOC", C.ORDER_FILLING_RETURN: "RETURN"}


def _filling_bits(mode: int) -> str:
    parts = [n for bit, n in ((C.SYMBOL_FILLING_FOK, "FOK"), (C.SYMBOL_FILLING_IOC, "IOC")) if mode & bit]
    return "+".join(parts) or "RETURN"


# ======================================================================
# check
# ======================================================================

def _pct(v: Optional[float], limit: float) -> str:
    if v is None or not limit:
        return "—"
    return f"{v / limit:.0%}"


def run_check(gw: Gateway, cfg: Config, out: Out = print,
              utc_now: Callable[[], float] = time.time) -> int:
    out("=== MetaTraider: проверка (только чтение, ордера не отправляются) ===\n")
    timefmt.configure(label=cfg.runtime.pc_time_label)
    lbl = timefmt.label()
    warnings: List[str] = []

    # ---------------- терминал и счёт
    term = gw.terminal_status()
    acc = gw.account()
    acc_type = ACCOUNT_TYPES.get(acc.trade_mode, str(acc.trade_mode)) if acc else "—"
    margin_mode = MARGIN_MODES.get(acc.margin_mode, str(acc.margin_mode)) if acc else "—"
    if acc is not None and acc.margin_mode == C.ACCOUNT_MARGIN_MODE_RETAIL_NETTING:
        warnings.append(NETTING_WARNING)
    pairs = [
        ["Терминал подключён", term.connected],
        ["Алготорговля в терминале", term.trade_allowed],
        ["Режим в config", f"{cfg.mode} (live_enabled={cfg.live_enabled})"],
        ["Счёт / сервер", f"{acc.login} / {acc.server or '—'}" if acc else "недоступен"],
        ["Тип счёта / учёт позиций", f"{acc_type} / {margin_mode}"],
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
    newest = max((tick_server_now(t) for t in ticks.values()), default=None)
    now = utc_now()
    off = gmt_offset_minutes(newest, now) if newest is not None else None
    timefmt.set_offset(off)
    pc_off = timefmt.pc_offset_min(now)
    delta = None if off is None else pc_off - off          # сервер -> ПК, минут
    pairs += [
        ["Время сейчас", timefmt.both_from_utc(now)],
        ["Смещение сервера от GMT",
         "не определено (нет свежих тиков)" if off is None else timefmt.fmt_offset(off)],
        [f"Смещение {lbl} от GMT", timefmt.fmt_offset(pc_off)],
    ]
    out(kv(pairs))

    # ---------------- символы
    out("\n--- Символы ---")
    rows, specs = [], {}
    for name, sc in cfg.symbols.items():
        spec = gw.symbol_spec(name, sc.broker_symbol)
        specs[name] = spec
        t = ticks.get(name)
        if spec is None:
            rows.append([name, sc.broker_symbol, sc.enabled, "НЕ НАЙДЕН"] + [""] * 11)
            continue
        spread = round((t.ask - t.bid) / spec.point) if t else None
        method = "tick_value" if spec.currency_profit.upper() == cfg.account_currency else "order_calc_profit"
        rows.append([
            name, sc.broker_symbol, sc.enabled,
            ("ok" if spec.visible and spec.trade_mode == C.SYMBOL_TRADE_MODE_FULL else
             f"visible={spec.visible} trade_mode={spec.trade_mode}"),
            spec.point, spec.digits, f"{spec.contract_size:g}", spec.tick_size, spec.tick_value,
            f"{spec.volume_min}/{spec.volume_step}/{spec.volume_max}", spec.stops_level,
            f"{_filling_bits(spec.filling_mode)} -> {FILLING_NAMES.get(C.filling_for(spec.filling_mode))}",
            "—" if spread is None else f"{spread} / {sc.max_spread_points} ({_pct(spread, sc.max_spread_points)})",
            spec.currency_profit, method,
        ])
    out(table(["Символ", "У брокера", "enabled", "Статус", "point", "digits", "contract", "tick_size",
               "tick_value", "vol min/step/max", "stops", "filling", "спред п. / лимит (%)", "валюта P/L",
               "расчёт лота"], rows))

    # ---------------- риск минимального лота при SL = 1 × ATR(14) H1
    out(f"\n--- Риск минимального лота при SL = 1 × ATR({cfg.strategy.atr_period}) H1 "
        f"(risk_usd={cfg.risk.risk_usd:g}, предел {cfg.risk.risk_usd_max:g} $) ---")
    mrows = []
    for name, sc in cfg.symbols.items():
        spec, t = specs[name], ticks.get(name)
        if spec is None or t is None:
            mrows.append([name, "—", "—", spec.volume_min if spec else "—", "—", "—", "нет символа или тика"])
            continue
        h1 = gw.closed_candles(sc.broker_symbol, "H1", cfg.strategy.history_bars)
        atr = atr_pts(h1, spec.point, cfg.strategy.atr_period) if h1 else None
        if atr is None or atr <= 0:
            mrows.append([name, "—", "—", spec.volume_min, "—", "—", "мало истории H1 для ATR"])
            continue
        atr_points = int(round(float(atr)))
        sl = t.ask - atr_points * spec.point
        sz = size_position(spec, Signal.BUY, t.ask, sl, cfg.risk.risk_usd, cfg.risk.risk_usd_max,
                           cfg.account_currency, gw.calc_profit)
        risk_min = sz.loss_per_lot * spec.volume_min if sz.loss_per_lot else None
        if sz.ok:
            verdict = "торгуем"
        elif sz.code == "min_lot_risk":
            verdict = "отклоняется по min_lot_risk"
        else:
            verdict = f"расчёт невозможен: {sz.reason}"
        mrows.append([name, atr_points, f"{atr_points * spec.point:.{spec.digits}f}", spec.volume_min,
                      "—" if risk_min is None else f"{risk_min:.2f}", sz.volume if sz.ok else "—", verdict])
    out(table(["Символ", "ATR п.", "ATR в цене", "min лот", "Риск min лота $", "Лот при risk_usd", "Итог"],
              mrows))
    out("  Оценка по последней закрытой свече H1; реальный SL — за экстремум сигнальной свечи ± буфер.")

    # ---------------- торговые сессии
    path = cfg.runtime.sessions_file or default_file_path(_data_path(gw))
    sess = load_broker_sessions(gw, [sc.broker_symbol for sc in cfg.symbols.values()], path, now)
    out(f"\n--- Торговые сессии (время сервера и {lbl}) ---")
    if sess.file_found:
        age = "возраст неизвестен" if sess.file_age_days is None else f"возраст {sess.file_age_days:.1f} дн."
        out(f"  Файл скрипта: {path} ({age})")
    else:
        out(f"  Файл скрипта не найден: {path or 'папка данных терминала неизвестна'} — "
            "используется история M1 за 3 недели (см. README, «Скрипт расписания сессий»)")
    if sess.file_error:
        warnings.append(f"файл сессий не прочитан: {sess.file_error}")
    if sess.file_stale:
        warnings.append(f"файл сессий старше {MAX_FILE_AGE_DAYS} дн. — запустите скрипт MetaTraiderSessions "
                        "заново (бот работает)")
    srows = []
    for name, sc in cfg.symbols.items():
        sched = sess.get(sc.broker_symbol)
        if sc.session.end_min - sc.session.start_min == 1440:
            win_pc = "круглосуточно"
        else:
            win_pc = "?" if delta is None else timefmt.shift_range(sc.session.start_min, sc.session.end_min, delta)
        if sched is None:
            srows.append([name, sc.session.text, win_pc, "нет данных", "—", sess.source_text(sc.broker_symbol), "—"])
            continue
        conflicts = sched.window_conflicts(sc.session)
        note = "ок"
        if conflicts:
            note = "окно включает неторговые часы: " + describe_conflicts(conflicts)
            warnings.append(f"{name}: окно {sc.session.text} включает неторговые часы брокера "
                            f"({describe_conflicts(conflicts)}, время сервера) — там будет штатный отказ «рынок закрыт»")
        pc_desc = "?" if delta is None else sched.shifted(delta).describe()
        srows.append([name, sc.session.text, win_pc, sched.describe(), pc_desc,
                      sess.source_text(sc.broker_symbol), note])
    out(table(["Символ", "Окно config (сервер)", f"Окно config ({lbl})", "Брокер (сервер)",
               f"Брокер ({lbl})", "Источник", "Проверка"], srows))

    # ---------------- свечи, индикаторы, пробный лот
    for name, sc in cfg.symbols.items():
        spec = specs[name]
        if spec is None:
            continue
        out(f"\n--- {name} ({sc.broker_symbol}, {sc.timeframe}, окно {sc.session.text} сервер, "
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
                timefmt.both_from_server(c.time), px(c.open), px(c.high), px(c.low), px(c.close),
                "—" if r.rsi is None else f"{r.rsi:.2f}",
                "—" if r.atr is None else f"{r.atr / spec.point:.1f}",
                pin.range_pts, f"{pin.lower_wick_ratio:.1%}", f"{pin.upper_wick_ratio:.1%}", kind,
                ("выкл" if not params.atr_filter else ("—" if r.range_ok is None else r.range_ok)),
                r.signal.value, r.reason.value,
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
        prow = []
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
                prow.append([direction.value, px(entry), px(sl), "—", "—", "—", "—", "—", "—", "—", "цена уже за SL"])
                continue
            # та же сторона/дистанция, что в проверке 9 (stops): BUY — от bid, SELL — от ask
            min_dist = spec.stops_level * spec.point
            if direction is Signal.BUY:
                stops_ok = sl < t.bid and tp > t.bid and t.bid - sl >= min_dist and tp - t.bid >= min_dist
            else:
                stops_ok = sl > t.ask and tp < t.ask and sl - t.ask >= min_dist and t.ask - tp >= min_dist
            if not stops_ok:
                side = "bid" if direction is Signal.BUY else "ask"
                prow.append([direction.value, px(entry), px(sl), px(tp), "—", "—", "—", "—", "—", "—",
                             f"SL/TP с неверной стороны от {side} или ближе stops level — бот откажет (проверка stops)"])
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
                if res.retcode == C.TRADE_RETCODE_MARKET_CLOSED:
                    check_txt += " (рынок закрыт — штатный отказ)"
            prow.append([direction.value, px(entry), px(sl), px(tp),
                         abs(to_points(entry, spec.point) - to_points(sl, spec.point)),
                         f"{sz.loss_per_lot:.2f}", sz.volume if sz.ok else "—", f"{sz.risk_usd:.2f}",
                         sz.method, margin_txt, check_txt if sz.ok else f"отказ: {sz.reason}"])
        out(f"  Пробный вход по текущей цене, SL за экстремум последней свечи ± {sc.sl_buffer_points} п., "
            f"risk_usd={cfg.risk.risk_usd:g}:")
        out(table(["Напр.", "Вход", "SL", "TP", "До SL п.", "Убыток/лот $", "Лот", "Риск $", "Метод",
                   "Маржа", "order_check"], prow))

    # ---------------- предупреждения (бот работает)
    if warnings:
        out("\n--- Предупреждения (бот при этом запускается) ---")
        for w in warnings:
            out(f"  ! {w}")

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


def _data_path(gw: Gateway) -> Optional[str]:
    try:
        return gw.terminal_data_path()
    except Exception:
        return None


# ======================================================================
# report
# ======================================================================

REASON_TEXT = {
    "market_closed": "рынок закрыт", "stale_tick": "старый тик (рынок не котируется)",
    "outside_window": "вне окна config", "no_tick": "нет тика",
    "spread": "спред выше лимита", "spread_blocked": "символ в спред-блоке",
    "max_positions": "лимит позиций", "max_symbol_positions": "лимит позиций по символу",
    "correlation_group": "лимит группы", "max_trades_day": "лимит сделок за день",
    "reentry_cooldown": "пауза после стопа",
    "max_symbol_trades_day": "лимит сделок по символу", "daily_loss": "дневной убыток",
    "daily_budget": "бюджет дня", "min_lot_risk": "min_lot_risk (min лот дороже предела)",
    "sizing": "расчёт лота", "price_beyond_sl": "цена уже за SL", "stops": "стопы (stops_level)",
    "margin": "маржа", "order_check": "order_check", "duplicate": "дубль",
    "soft_pause": "мягкая пауза (связь)", "paused": "пауза", "kill_switch": "kill-switch",
    "disabled": "символ выключен", "disconnected": "нет связи", "algo_off": "алготорговля выкл",
    "account": "счёт", "no_symbol": "нет символа",
}


def log_files(path: str, backups: int = 9) -> List[str]:
    files = [f"{path}.{i}" for i in range(backups, 0, -1)] + [path]
    return [f for f in files if os.path.exists(f)]


def read_records(path: str, since_utc: float) -> List[dict]:
    out = []
    for fp in log_files(path):
        try:
            with open(fp, encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                        ts = datetime.fromisoformat(r["ts"]).timestamp()
                    except (ValueError, KeyError, TypeError):
                        continue
                    if ts >= since_utc:
                        out.append(r)
        except OSError:
            continue
    return out


def _when(r: dict) -> str:
    srv = r.get("server_time") or "?"
    return f"{srv} сервер ({r.get('pc_label', 'ПК')} {str(r.get('pc_time') or '?')[11:16]})"


def run_report(cfg: Config, days: int = 7, out: Out = print, now: Callable[[], float] = time.time) -> int:
    since = now() - days * 86400
    recs = read_records(cfg.runtime.log_file, since)
    names = list(cfg.symbols)
    stats: Dict[str, Dict] = {n: {"bars": 0, "skipped": 0, "signals": 0, "rejected": 0, "opened": 0,
                                  "partial": 0, "closed": 0, "wins": 0, "profit": 0.0,
                                  "reasons": Counter()} for n in names}
    spread_blocks: List[dict] = []
    for r in recs:
        sym = r.get("symbol")
        if sym not in stats:
            if r.get("type") == "event" and r.get("event") == "spread_block" and sym:
                spread_blocks.append(r)
            continue
        s = stats[sym]
        typ, ev = r.get("type"), r.get("event")
        if typ == "signal":
            if r.get("skipped"):
                s["skipped"] += 1
            else:
                s["bars"] += 1
                if r.get("signal") in ("BUY", "SELL"):
                    s["signals"] += 1
        elif typ == "risk_decision" and not r.get("retry"):
            if not r.get("approved"):
                s["rejected"] += 1
                s["reasons"][r.get("reason_code") or r.get("failed_check") or "?"] += 1
        elif typ == "event" and ev == "execution":
            st = str(r.get("status", ""))
            if st.startswith("opened"):
                s["opened"] += 1
                if st == "opened_partial":
                    s["partial"] += 1
            else:
                s["reasons"][f"исполнение: {st}"] += 1
        elif typ == "event" and ev == "trade_closed":
            s["closed"] += 1
            p = float(r.get("profit") or 0.0)
            s["profit"] += p
            s["wins"] += p > 0
        elif typ == "event" and ev == "spread_block":
            spread_blocks.append(r)

    first = recs[0]["ts"][:10] if recs else "—"
    out(f"=== MetaTraider: отчёт за {days} дн. (записей в логе: {len(recs)}, с {first} UTC) ===\n")
    rows = []
    tot = Counter()
    for n in names:
        s = stats[n]
        rows.append([n, cfg.symbols[n].broker_symbol, s["bars"], s["skipped"], s["signals"], s["rejected"],
                     s["opened"] if not s["partial"] else f"{s['opened']} (част. {s['partial']})",
                     s["closed"], f"{s['wins']}/{s['closed'] - s['wins']}", f"{s['profit']:.2f}"])
        for k in ("bars", "skipped", "signals", "rejected", "opened", "closed", "wins"):
            tot[k] += s[k]
        tot["profit"] += s["profit"]
    rows.append(["ИТОГО", "", tot["bars"], tot["skipped"], tot["signals"], tot["rejected"], tot["opened"],
                 tot["closed"], f"{tot['wins']}/{tot['closed'] - tot['wins']}", f"{tot['profit']:.2f}"])
    out(table(["Символ", "У брокера", "Свечей проверено", "Пропущено", "Сигналов", "Отклонено", "Открыто",
               "Закрыто", "+/−", "Результат $"], rows))

    out("\n--- Отклонения по причинам ---")
    rrows = []
    for n in names:
        for code, cnt in sorted(stats[n]["reasons"].items(), key=lambda x: (-x[1], x[0])):
            rrows.append([n, REASON_TEXT.get(code, code), code, cnt])
    out(table(["Символ", "Причина", "Код", "Сколько"], rrows) if rrows else "  отклонений нет")

    mlr = {n: stats[n]["reasons"].get("min_lot_risk", 0) for n in names if stats[n]["reasons"].get("min_lot_risk")}
    out("\nОтказы min_lot_risk: " + (", ".join(f"{n} {c}" for n, c in mlr.items()) + f" (всего {sum(mlr.values())})"
                                    if mlr else "нет"))
    if spread_blocks:
        per = Counter(r.get("symbol") for r in spread_blocks)
        out(f"Блокировки по спреду: {len(spread_blocks)} — " + ", ".join(f"{k} {v}" for k, v in per.items()))
        for r in spread_blocks:
            out(f"  {r.get('symbol')}: {_when(r)}, спред {r.get('spread_points')} п. при лимите {r.get('limit')} п.")
    else:
        out("Блокировки по спреду: нет")
    out("\nРезультат прошлых периодов не означает такого же результата в будущем.")
    try:
        execution_log.print_report(cfg, days, out, now)
    except Exception as e:  # таблица «Исполнение» не должна ломать основной отчёт
        out(f"\n--- Исполнение ---\n  нет данных: ошибка построения таблицы ({type(e).__name__}: {e})")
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

def run_telegram_test(notifier, mode: str, out: Out = print,
                      chart: Optional[Callable[[], tuple]] = None) -> int:
    from .notifier import format_message
    text = format_message("telegram_test", {
        "mode": mode, "time_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "note": "проверка связи MetaTraider, ордеров нет"}, mode)
    ok, err = notifier.send_now(text)
    if ok:
        out("Telegram: доставлено.")
    else:
        out(f"Telegram: НЕ доставлено — {err}")
    if chart is not None:   # тестовая картинка-график (bot/telegram_chart_test.py)
        c_ok, c_err = chart()
        out("Картинка-график: доставлено." if c_ok else f"Картинка-график: НЕ доставлено — {c_err}")
        ok = ok and c_ok
    return 0 if ok else 1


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
    p_rep = sub.add_parser("report", help="отчёт по логам за N дней")
    p_rep.add_argument("--config", default="config/config.yaml")
    p_rep.add_argument("--days", type=int, default=7)
    p_tg = sub.add_parser("telegram-test", help="тестовое сообщение и картинка-график в Telegram")
    p_tg.add_argument("--config", default="config/config.yaml")
    args = ap.parse_args(argv)
    load_env_file(".env")
    cfg = load_config(args.config)

    if args.cmd == "report":
        return run_report(cfg, max(1, args.days))

    if args.cmd == "telegram-test":
        from .notifier import TelegramNotifier
        from .telegram_chart_test import send_test_chart
        return run_telegram_test(TelegramNotifier(JsonLogger(cfg.runtime.log_file), cfg.mode), cfg.mode,
                                 chart=lambda: send_test_chart(cfg))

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
