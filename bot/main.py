"""Торговый цикл.

Один цикл обходит все включённые символы. Ожидаемые проблемы по символу
(нет тика, нет свечей, спред, отказ Risk Engine или брокера) только
пропускают этот символ — остальные работают. Глобальный kill-switch:
потеря связи дольше лимита, N стопов подряд, расхождение позиции после
ордера, любая необработанная ошибка.

После kill-switch бот закрывает свои позиции (повторяя попытки, пока нет
связи) и завершает работу. При активной блокировке бот не запускается —
снять её можно только вручную: python -m bot.cli unlock --confirm

Запуск: python -m bot.main [--config config/config.yaml]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from dataclasses import replace
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

from . import mt5const as C
from . import timefmt
from . import execution_log
from . import sl_events
from . import chart_image
from . import reentry
from .config import TF_SECONDS, Config, load_config, load_env_file
from .control import COMMANDS, control_path, read_command
from .fsutil import atomic_write_json as fsutil_write_json
from .executor import ConnectionWatchdog, Executor, KillSwitch
from .logger import JsonLogger, console_logger
from .mt5_gateway import Gateway, gmt_offset_minutes, server_day, server_day_start
from .notifier import TelegramNotifier
from .risk_engine import (apply_actions, block_symbol_for_spread, build_snapshot, evaluate as risk_evaluate,
                          position_risk_usd, spread_points, spread_spike, stop_streak_exceeded,
                          update_stop_streak)
from .signal_engine import evaluate as signal_evaluate, is_new_bar, rsi, rsi_zone
from .snapshot import atomic_write_json, build_snapshot as build_ui_snapshot, candles_path, candles_payload, snapshot_path
from .sessions import (MAX_FILE_AGE_DAYS, BrokerSessions, default_file_path, describe_conflicts,
                       load_broker_sessions)
from .state import BotState, StateCorrupted, StateStore
from .symbols import NETTING_WARNING, startup_checks
from .types import Signal, tick_server_now

EXIT_OK = 0
EXIT_STARTUP_FAILED = 1
EXIT_KILL_SWITCH = 2
EXIT_BLOCKED = 3

MIN_PYTHON = (3, 10)
SOFT_PAUSE_AFTER_RECONNECT_SEC = 30      # после восстановления связи входы не сразу
MAX_HISTORY_CATCHUP_DAYS = 30            # догрузка истории сделок не глубже
# штатные отказы, алерт по которым ограничен по частоте (alert_repeat_min)
THROTTLED_REJECT_CODES = frozenset({"market_closed", "stale_tick", "outside_window", "soft_pause"})


class BotBlocked(RuntimeError):
    pass


def _server_str(ts: int) -> str:
    """Время свечи/сделки: «2026-10-28 15:00 сервер (19:00 Баку)»."""
    return timefmt.both_from_server(ts)


_REASON_TEXT = {
    "SIGNAL_BUY": "все условия BUY выполнены",
    "SIGNAL_SELL": "все условия SELL выполнены",
    "RSI_OUT_OF_ZONE": "RSI вне зон — pinbar не проверяется",
    "NOT_BULLISH_PINBAR": "RSI в зоне BUY, но свеча не бычий pinbar",
    "NOT_BEARISH_PINBAR": "RSI в зоне SELL, но свеча не медвежий pinbar",
    "RANGE_BELOW_ATR": "pinbar есть, но размах свечи меньше ATR × множитель",
    "ZERO_RANGE": "у свечи нулевой размах",
    "INSUFFICIENT_DATA": "мало истории для расчёта",
    "INVALID_DATA": "некорректные данные свечей",
}


def bar_check_payload(name: str, sig, params, digits: int) -> Dict[str, str]:
    """Подробный разбор проверки свечи для журнала событий дашборда (не для Telegram)."""
    yn = lambda b: "да" if b else "нет"
    pct = int(round(params.wick_min_ratio * 100))
    payload: Dict[str, str] = {"symbol": name}
    if sig.bar_time is not None:
        payload["свеча"] = _server_str(sig.bar_time)
    payload["результат"] = f"СИГНАЛ {sig.signal.value}" if sig.signal is not Signal.NONE else "сигнала нет"
    payload["причина"] = _REASON_TEXT.get(sig.reason.value, sig.reason.value)
    if sig.rsi is None or sig.candle is None or sig.pinbar is None:
        payload["детали"] = sig.detail
        return payload
    b, s = params.rsi_buy_zone, params.rsi_sell_zone
    zone = {"BUY": f"в зоне BUY {b[0]:g}–{b[1]:g}", "SELL": f"в зоне SELL {s[0]:g}–{s[1]:g}"}.get(
        sig.rsi_zone or "", f"вне зон ({b[0]:g}–{b[1]:g} / {s[0]:g}–{s[1]:g})")
    payload["RSI(14)"] = f"{sig.rsi:.2f} — {zone}"
    c, p = sig.candle, sig.pinbar
    px = lambda v: f"{v:.{digits}f}"
    payload["OHLC"] = f"O {px(c.open)}  H {px(c.high)}  L {px(c.low)}  C {px(c.close)}"
    payload["размах"] = f"{p.range_pts} п., тело {p.body_pts} п."
    payload["нижняя тень"] = f"{p.lower_wick_ratio:.0%} (для BUY нужно ≥ {pct}%: {yn(p.bull_wick_ok)})"
    payload["верхняя тень"] = f"{p.upper_wick_ratio:.0%} (для SELL нужно ≥ {pct}%: {yn(p.bear_wick_ok)})"
    payload["тело в верхней трети"] = f"{yn(p.bull_body_ok)} (для BUY)"
    payload["тело в нижней трети"] = f"{yn(p.bear_body_ok)} (для SELL)"
    payload["бычий pinbar"] = yn(p.bullish)
    payload["медвежий pinbar"] = yn(p.bearish)
    if params.atr_filter and sig.atr is not None:
        atr_pts = sig.extra.get("atr_pts", 0.0)
        payload["ATR-фильтр"] = (f"ATR(14) {atr_pts:.0f} п., размах ≥ {params.atr_mult:g}×ATR: "
                                 f"{yn(sig.range_ok)}")
    else:
        payload["ATR-фильтр"] = "выключен"
    return payload


def heartbeat_path(state_file: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(state_file)), "heartbeat.json")


def write_heartbeat(state_file: str, status: str) -> None:
    path = heartbeat_path(state_file)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = {"pid": os.getpid(), "status": status, "ts": time.time(),
            "written_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    fsutil_write_json(path, data, prefix=".hb-")


def read_heartbeat(state_file: str) -> Optional[dict]:
    try:
        with open(heartbeat_path(state_file), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


class Bot:
    def __init__(self, cfg: Config, gw: Gateway, store: StateStore, log: JsonLogger,
                 notifier: TelegramNotifier, *, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 executor_sleep: Callable[[float], None] = time.sleep,
                 utc_clock: Callable[[], float] = time.time):
        self.cfg, self.gw, self.store, self.log, self.notifier = cfg, gw, store, log, notifier
        self.sleep = sleep
        self.clock = clock
        self.utc_clock = utc_clock
        self.state: BotState = store.load()          # StateCorrupted — понятный отказ (см. main)
        notify = notifier.notify
        self.kill = KillSwitch(gw, cfg, store, self.state, log, notify)
        self.executor = Executor(gw, cfg, store, self.state, log, self.kill, notify, sleep=executor_sleep)
        self.charts = chart_image.ChartNotifier.from_config(cfg, log)   # картинки в Telegram; выкл. — пустышка
        self.watchdog = ConnectionWatchdog(cfg.kill_switch.connection_lost_sec, clock=clock)
        self.broker_to_name = {s.broker_symbol: n for n, s in cfg.symbols.items()}
        self.stop_requested = False
        self.started = False
        self.sessions: Optional[BrokerSessions] = None
        self.cycle_now: Optional[int] = None
        self._known_positions = 0
        self._lost_started: Optional[float] = None
        self._lost_alerted = False
        self._reconnected_at: Optional[float] = None
        self._started_server: Optional[int] = None
        # для дашборда (не влияет на торговые решения)
        self.views: Dict[str, Dict] = {}
        self._view_bar: Dict[str, int] = {}
        self.control_file = control_path(cfg.runtime.state_file)
        self._digits: Dict[str, int] = {}
        self._snapshot_error_at = 0.0
        timefmt.configure(label=cfg.runtime.pc_time_label)
        timefmt.set_offset(self.state.global_.gmt_offset_min)

    @property
    def gmt_offset(self) -> Optional[int]:
        return self.state.global_.gmt_offset_min

    # ------------------------------------------------------------ startup
    def start(self) -> None:
        ks = self.state.global_.kill_switch
        if ks.active:
            closed_note = ""
            if not ks.positions_closed:
                # Блокировка остаётся, но незакрытые позиции бота закрываем сразу при старте.
                ok = self.kill.close_positions()
                closed_note = (" Незакрытые позиции бота закрыты при старте." if ok else
                               " ВНИМАНИЕ: закрыть позиции бота не удалось — проверьте терминал.")
                self.log.log("event", level="CRITICAL", event="kill_switch_close_on_start", ok=ok)
            raise BotBlocked(f"kill-switch активен с {ks.at}: {ks.reason}.{closed_note} "
                             "Снять: python -m bot.cli unlock --confirm")
        self._report_state_load()
        startup_checks(self.gw, self.cfg, self.log)
        acc = self.gw.account()
        if acc is not None and acc.margin_mode == C.ACCOUNT_MARGIN_MODE_RETAIL_NETTING:
            self.notifier.notify("netting_account", {"reason": NETTING_WARNING})
        self._track_gmt_offset()
        self.sessions = self._load_sessions()
        self._init_deal_cursor()
        now = self._server_now()
        self._started_server = now
        if now is not None:
            self._missed_daily_summary(server_day(now))
            self._catch_up_deals(now)
            self._sync_trade_counters(now)
        self.store.save(self.state)
        self.started = True
        self.notifier.notify("bot_started", {
            "mode": self.cfg.mode, "symbols": sorted(self.cfg.enabled_symbols()),
            "atr_filter": "вкл" if self.cfg.strategy.atr_filter_enabled else "выкл",
            "server_gmt": timefmt.fmt_offset(self.gmt_offset)})

    def _report_state_load(self) -> None:
        note = self.store.load_note
        if note == "restored_from_bak":
            reason = getattr(self.store, "load_error", "")
            self.log.log("event", level="WARNING", event="state_restored", source="state.json.bak", reason=reason)
            self.notifier.notify("state_restored", {"reason": f"state.json: {reason}; состояние взято из state.json.bak"})
        elif note == "fresh":
            self.log.log("event", level="WARNING", event="state_fresh",
                         message="state.json не найден — чистое состояние; счётчики сделок за день "
                                 "берутся из истории терминала")

    def _load_sessions(self) -> BrokerSessions:
        path = self.cfg.runtime.sessions_file or default_file_path(self._data_path())
        brokers = [sc.broker_symbol for sc in self.cfg.enabled_symbols().values()]
        sess = load_broker_sessions(self.gw, brokers, path, self.utc_clock())
        problems = []
        for name, sc in self.cfg.enabled_symbols().items():
            sched = sess.get(sc.broker_symbol)
            info = {"symbol": name, "source": sess.source_text(sc.broker_symbol),
                    "schedule_server": sched.describe() if sched else None}
            if sched is not None:
                conflicts = sched.window_conflicts(sc.session)
                if conflicts:
                    info["window_conflicts"] = describe_conflicts(conflicts)
            else:
                problems.append(f"{name}: расписание неизвестно — проверка по брокеру пропускается")
            self.log.log("broker_sessions", **info)
        if sess.file_stale:
            problems.append(f"файл сессий старше {MAX_FILE_AGE_DAYS} дн. — запустите скрипт MetaTraiderSessions заново")
        if sess.file_error:
            problems.append(f"файл сессий не прочитан: {sess.file_error}")
        if not sess.file_found:
            problems.append("файл сессий от скрипта не найден — расписание взято из истории M1 (±15 мин)")
        self.log.log("event", level="WARNING" if problems else "INFO", event="sessions_loaded",
                     file=path, file_found=sess.file_found, file_age_days=sess.file_age_days, problems=problems)
        if problems:
            self.notifier.notify("sessions_info", {"reason": problems})
        return sess

    def _data_path(self) -> Optional[str]:
        try:
            return self.gw.terminal_data_path()
        except Exception:
            return None

    def _init_deal_cursor(self) -> None:
        """Первый запуск: старые сделки не обрабатываем как новые закрытия.

        Не зависит от тиков: окно берётся от текущего UTC с запасом на любой часовой пояс."""
        g = self.state.global_
        if g.cursor_initialized or g.last_deal_ticket:
            g.cursor_initialized = True
            return
        frm = int(self.utc_clock()) - 14 * 3600 - 3 * 86400
        try:
            deals = self.gw.deals(frm, self.cfg.runtime.magic)
        except Exception:
            return
        if deals:
            last = max(deals, key=lambda d: d.ticket)
            g.last_deal_ticket = last.ticket
            g.last_deal_time = last.time
        g.cursor_initialized = True

    # ------------------------------------------------------------ helpers
    def _server_now(self) -> Optional[int]:
        """Время сервера: самый свежий тик среди включённых символов (время тика + его возраст)."""
        best = None
        for sc in self.cfg.enabled_symbols().values():
            t = self.gw.tick(sc.broker_symbol)
            if t is not None:
                v = tick_server_now(t)
                best = v if best is None else max(best, v)
        return best

    def _track_gmt_offset(self) -> None:
        """Пересчёт смещения сервера от GMT по свежему тику; алерт при изменении (переход на зимнее время)."""
        best = None
        for sc in self.cfg.enabled_symbols().values():
            t = self.gw.tick(sc.broker_symbol)
            if t is not None and t.age_sec <= 60:
                v = tick_server_now(t)
                best = v if best is None else max(best, v)
        if best is None:
            return
        off = gmt_offset_minutes(best, self.utc_clock())
        if off is None:
            return
        old = self.state.global_.gmt_offset_min
        if off != old:
            self.state.global_.gmt_offset_min = off
            timefmt.set_offset(off)
            if old is not None:
                self.log.log("event", level="WARNING", event="gmt_offset_changed",
                             old=timefmt.fmt_offset(old), new=timefmt.fmt_offset(off))
                self.notifier.notify("gmt_offset_changed", {
                    "reason": f"{timefmt.fmt_offset(old)} → {timefmt.fmt_offset(off)}",
                    "note": "окна торговли в config заданы во времени сервера; проверьте их"})
            self.store.save(self.state)

    def _symbol_issue(self, name: str, issue: str) -> None:
        self.log.log("event", level="WARNING", event="symbol_issue", symbol=name, issue=issue)
        self.notifier.notify("symbol_issue", {"symbol": name, "reason": issue},
                             throttle_key=f"{name}:{issue}")

    def _soft_pause_reason(self) -> str:
        if self._lost_started is not None:
            return "нет связи с сервером"
        if self._reconnected_at is not None:
            left = SOFT_PAUSE_AFTER_RECONNECT_SEC - (self.clock() - self._reconnected_at)
            if left > 0:
                return f"связь восстановлена, ждём стабильности ещё {left:.0f} с"
            self._reconnected_at = None
        return ""

    def _count_positions(self) -> int:
        try:
            self._known_positions = len(self.gw.positions(self.cfg.runtime.magic))
        except Exception:
            pass
        return self._known_positions

    def _connection_watch(self, connected: bool) -> None:
        """Обрыв связи: мягкая пауза. Kill-switch — только если обрыв длинный И есть позиции бота."""
        too_long = self.watchdog.update(connected)
        if not connected:
            if self._lost_started is None:
                self._lost_started = self.clock()
                self.log.log("event", level="WARNING", event="connection_lost_start")
            if too_long and not self.kill.active:
                limit = self.cfg.kill_switch.connection_lost_sec
                if self._count_positions() > 0:
                    self.kill.trigger(f"нет связи с сервером дольше {limit:g} с при открытых позициях бота")
                elif not self._lost_alerted:
                    self._lost_alerted = True
                    self.log.log("event", level="WARNING", event="connection_lost", seconds=limit)
                    self.notifier.notify("connection_lost", {
                        "reason": f"нет связи дольше {limit:g} с; открытых позиций нет",
                        "action": "мягкая пауза: новых входов нет, бот ждёт связь и продолжит сам"})
            return
        if self._lost_started is not None:
            dur = self.clock() - self._lost_started
            self._lost_started = None
            self._lost_alerted = False
            self._reconnected_at = self.clock()
            self.log.log("event", level="INFO", event="connection_restored", offline_sec=round(dur, 1))
            if dur >= 5:
                self.notifier.notify("connection_restored", {
                    "reason": f"связи не было {dur / 60:.1f} мин",
                    "action": f"новые входы через {SOFT_PAUSE_AFTER_RECONNECT_SEC} с"})

    # ------------------------------------------------------------ cycle
    def run_cycle(self) -> bool:
        """Один проход. False — бот должен завершиться (kill-switch отработал).

        В конце (даже при исключении) пишется snapshot для дашборда; его сбой
        только логируется и на торговлю не влияет."""
        try:
            return self._cycle()
        finally:
            self.write_snapshot()

    def _apply_control(self) -> None:
        """Команда из дашборда (state/control.json). Каждая команда — ровно один раз."""
        cmd = read_command(self.control_file)
        if cmd is None or cmd["id"] == self.state.global_.last_command_id:
            return
        self.state.global_.last_command_id = cmd["id"]
        name = cmd.get("command")
        if name not in COMMANDS:
            self.store.save(self.state)
            self.log.log("event", level="WARNING", event="ui_command_unknown", command=str(name)[:50], id=cmd["id"])
            return
        if name == "pause":
            self.state.global_.paused = True
        elif name == "resume":
            self.state.global_.paused = False
        self.store.save(self.state)
        self.log.log("event", level="WARNING", event="ui_command", command=name, id=cmd["id"],
                     created_at=cmd.get("created_at"))
        self.notifier.notify("ui_command", {"command": name, "paused": self.state.global_.paused})
        if name == "kill_switch":
            self.kill.trigger("kill-switch из дашборда")

    def _cycle(self) -> bool:
        self._apply_control()
        term = self.gw.terminal_status()
        self._connection_watch(term.connected)

        if self.kill.active:
            self.kill.retry_close_if_needed()
            if self.state.global_.kill_switch.positions_closed:
                self.log.log("event", level="CRITICAL", event="bot_halted",
                             reason=self.state.global_.kill_switch.reason)
                return False
            return True

        if not term.connected:
            return True

        self._track_gmt_offset()
        now = self._server_now()
        self.cycle_now = now                     # одно время (и одна дата) сервера на весь цикл
        if now is not None:
            day = server_day(now)
            prev = self.state.global_.day
            if prev is not None and prev != day and self.state.global_.last_summary_day != prev:
                self._daily_summary(prev)
            self.state.roll_day(day)
            self._process_closed_deals(now)
            self._sync_trade_counters(now)
            if self.kill.active:
                return True

        self._count_positions()
        for name in self.cfg.enabled_symbols():
            self._process_symbol(name)

        self.store.save(self.state)
        return True

    def _deal_window_start(self, now: int) -> int:
        """Начало окна истории: вчера 00:00 сервера или последняя обработанная сделка (если раньше)."""
        frm = server_day_start(now) - 86400
        last = self.state.global_.last_deal_time
        if last:
            frm = min(frm, max(last - 60, now - MAX_HISTORY_CATCHUP_DAYS * 86400))
        return frm

    def _process_closed_deals(self, now: int, offline: bool = False) -> List:
        deals = self.gw.deals(self._deal_window_start(now), self.cfg.runtime.magic)
        closed = (sl_events.update_stop_streak(deals, self.state, self.cfg, self.log, self.notifier.notify)
                  if sl_events.enabled(self.cfg) else update_stop_streak(deals, self.state))
        reentry.record(closed, self.state, self.cfg, self.broker_to_name)   # пауза после стопа; выкл. — ничего
        if deals:
            newest = max(deals, key=lambda d: d.ticket)
            if newest.ticket >= self.state.global_.last_deal_ticket:
                self.state.global_.last_deal_time = max(self.state.global_.last_deal_time, newest.time)
        if offline and len(closed) > 3:
            total = round(sum(d.net for d in closed), 2)
            sl = sum(1 for d in closed if d.reason == C.DEAL_REASON_SL)
            self.log.log("event", level="WARNING", event="offline_trades", count=len(closed), profit=total)
            self.notifier.notify("offline_trades", {
                "reason": f"закрыто сделок: {len(closed)} (по SL: {sl})", "profit": total,
                "consecutive_sl": f"{self.state.global_.consecutive_sl}/{self.cfg.kill_switch.max_consecutive_sl}"})
        else:
            for d in closed:
                reason = {C.DEAL_REASON_SL: "SL", C.DEAL_REASON_TP: "TP"}.get(d.reason, f"reason={d.reason}")
                name = self.broker_to_name.get(d.symbol, d.symbol)
                self.log.log("event", level="INFO", event="trade_closed", symbol=name, ticket=d.position_id,
                             profit=round(d.net, 2), reason=reason, offline=offline,
                             consecutive_sl=self.state.global_.consecutive_sl)
                payload = {"symbol": name, "result": reason, "profit": round(d.net, 2), "ticket": d.position_id,
                           "закрыта": timefmt.both_from_server(d.time),
                           "consecutive_sl": f"{self.state.global_.consecutive_sl}/{self.cfg.kill_switch.max_consecutive_sl}"}
                if offline:
                    payload["note"] = "закрыта, пока бот не работал"
                self.notifier.notify("trade_closed", payload)
                self.charts.closed(name, d, reason, offline)
        if closed or deals:
            self.store.save(self.state)
        if stop_streak_exceeded(self.state, self.cfg):
            self.kill.trigger(f"{self.state.global_.consecutive_sl} стопа подряд")
        return closed

    def _catch_up_deals(self, now: int) -> None:
        """При старте: догрузить сделки, закрытые пока бот не работал (с последней обработанной)."""
        self._process_closed_deals(now, offline=True)

    def _sync_trade_counters(self, now: int) -> None:
        """Счётчики сделок за день — из истории терминала (state — кэш, берём большее)."""
        try:
            deals = self.gw.deals(server_day_start(now), self.cfg.runtime.magic)
        except Exception:
            return
        per: Dict[str, int] = {}
        for d in deals:
            if d.entry == C.DEAL_ENTRY_IN:
                per[d.symbol] = per.get(d.symbol, 0) + 1
        g = self.state.global_
        g.trades_today = max(g.trades_today, sum(per.values()))
        for broker, n in per.items():
            name = self.broker_to_name.get(broker)
            if name:
                st = self.state.sym(name)
                st.trades_today = max(st.trades_today, n)

    def _missed_daily_summary(self, today: str) -> None:
        """При старте: если бот не работал в момент смены дня — отправить итог за последний день работы."""
        g = self.state.global_
        if g.day and g.day != today and g.last_summary_day != g.day:
            self._daily_summary(g.day, missed=True)

    def _daily_summary(self, day: str, missed: bool = False) -> None:
        start = int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
        end = start + 86400
        deals = [d for d in self.gw.deals(start, self.cfg.runtime.magic) if d.time < end]
        closes = [d for d in deals if d.entry in (C.DEAL_ENTRY_OUT, C.DEAL_ENTRY_OUT_BY, C.DEAL_ENTRY_INOUT)]
        per_symbol: Dict[str, float] = {}
        for d in deals:
            n = self.broker_to_name.get(d.symbol, d.symbol)
            per_symbol[n] = round(per_symbol.get(n, 0.0) + d.net, 2)
        payload = {
            "day": f"{day} (сервер)",
            "opened": sum(1 for d in deals if d.entry == C.DEAL_ENTRY_IN),
            "closed": len(closes),
            "wins": sum(1 for d in closes if d.net > 0),
            "losses": sum(1 for d in closes if d.net <= 0),
            "profit": round(sum(d.net for d in deals), 2),
            "by_symbol": per_symbol,
            "consecutive_sl": self.state.global_.consecutive_sl,
        }
        if missed:
            payload["note"] = "итог отправлен при запуске: в момент смены дня бот не работал"
        self.state.global_.last_summary_day = day
        self.log.log("event", level="INFO", event="daily_summary", **payload)
        self.notifier.notify("daily_summary", payload)

    def _process_symbol(self, name: str) -> None:
        cfg, sc = self.cfg, self.cfg.symbols[name]
        snap = build_snapshot(self.gw, cfg, name, sessions=self.sessions, cycle_now=self.cycle_now,
                              soft_pause=self._soft_pause_reason())
        view = self.views.setdefault(name, {})
        view["market_open"] = snap.market_open
        if snap.spec is None or snap.tick is None:
            view["issue"] = "нет symbol_info или тика"
            self._symbol_issue(name, view["issue"])
            return
        view["issue"] = None
        view["spread"] = spread_points(snap)
        now = snap.server_now
        day = server_day(now)

        spike = spread_spike(snap, sc, cfg.kill_switch.spread_multiplier)
        if spike is not None and block_symbol_for_spread(self.state, name, day):
            self.store.save(self.state)
            self.log.log("event", level="WARNING", event="spread_block", symbol=name, spread_points=spike,
                         limit=sc.max_spread_points, until="следующий день сервера")
            self.notifier.notify("spread_block", {
                "symbol": name, "reason": f"спред {spike} п. > {cfg.kill_switch.spread_multiplier:g} × {sc.max_spread_points} п.",
                "positions": "не закрываются (SL/TP у брокера)"})

        candles = self.gw.closed_candles(sc.broker_symbol, sc.timeframe, cfg.strategy.history_bars)
        if not candles:
            view["issue"] = "нет закрытых свечей"
            self._symbol_issue(name, view["issue"])
            return
        last = candles[-1]
        self.charts.remember(name, candles, snap.spec.digits)
        params = cfg.signal_params(name, snap.spec.point)
        if self._view_bar.get(name) != last.time:
            self._update_view_bar(name, candles, params)
        st = self.state.sym(name)
        if not is_new_bar(last.time, st.last_processed_bar_time):
            return
        st.last_processed_bar_time = last.time        # одна свеча — одна обработка
        self.store.save(self.state)

        delay = now - (last.time + TF_SECONDS[sc.timeframe])
        if delay > cfg.runtime.entry_window_sec:
            self.log.log("signal", symbol=name, bar_time=last.time, skipped=True,
                         reason=f"свеча закрылась {delay} с назад > entry_window_sec")
            self.notifier.notify("bar_check", {
                "symbol": name, "свеча": _server_str(last.time),
                "результат": "пропущена",
                "причина": f"свеча закрылась {delay} с назад (вход только в первые "
                           f"{cfg.runtime.entry_window_sec:g} с) — обычно сразу после запуска бота",
            }, telegram=False)
            return

        sig = signal_evaluate(candles, params)
        self.log.log("signal", symbol=name, **sig.to_dict())
        self.notifier.notify("bar_check", bar_check_payload(name, sig, params, snap.spec.digits),
                             telegram=False)
        if sig.signal is Signal.NONE:
            return
        view["last_signal"] = {"direction": sig.signal.value, "bar_time": last.time,
                               "rsi": round(sig.rsi, 2) if sig.rsi is not None else None}
        self.notifier.notify("signal_found", {
            "symbol": name, "direction": sig.signal.value, "rsi": round(sig.rsi, 2),
            "bar": _server_str(last.time)})

        decision = risk_evaluate(sig, snap, self.state, cfg, self.gw)
        self.log.log("risk_decision", **decision.to_dict())
        view["last_risk"] = {"approved": decision.approved, "failed_check": decision.failed_check,
                             "reason": decision.reason, "reason_code": decision.reason_code,
                             "bar_time": last.time}
        was_blocked = self.state.is_daily_loss_blocked(day)
        apply_actions(decision, self.state, day)
        if not was_blocked and self.state.is_daily_loss_blocked(day):
            self.notifier.notify("daily_loss_block", {"reason": decision.reason, "until": "следующий день сервера"})
        if not decision.approved:
            throttle = (f"{name}:reject:{decision.reason_code}"
                        if decision.reason_code in THROTTLED_REJECT_CODES else None)
            self.notifier.notify("order_rejected", {"symbol": name, "direction": sig.signal.value,
                                                    "check": decision.failed_check, "code": decision.reason_code,
                                                    "reason": decision.reason}, throttle_key=throttle)
            self.charts.signal(name, sig, decision, None)
            self.store.save(self.state)
            return

        def reevaluate(key: str):
            d = risk_evaluate(sig, build_snapshot(self.gw, cfg, name, sessions=self.sessions,
                                                  soft_pause=self._soft_pause_reason()),
                              self.state, cfg, self.gw, allow_key=key)
            self.log.log("risk_decision", retry=True, **d.to_dict())
            return d

        res = self.executor.execute(sig, decision, reevaluate)
        view["last_risk"]["execution"] = res.status
        self.log.log("event", level="INFO" if res.status.startswith("opened") else "WARNING", event="execution",
                     symbol=name, status=res.status, attempts=res.attempts, detail=res.detail)
        self.store.save(self.state)
        try:
            execution_log.record_execution(self.log, cfg, sig, res, snap)
        except Exception as e:  # запись качества исполнения не влияет на торговлю
            execution_log.log_failure(self.log, e)
        self.charts.signal(name, sig, decision, res)

    # ------------------------------------------------------------ dashboard data
    def _update_view_bar(self, name: str, candles, params) -> None:
        """RSI и зона по последней закрытой свече + файл свечей для графика (на новом баре)."""
        last = candles[-1]
        value = rsi([c.close for c in candles], params.rsi_period)
        zone = rsi_zone(value, params)
        view = self.views.setdefault(name, {})
        view.update(rsi=None if value is None else round(value, 2), zone=zone.value if zone else None,
                    bar_time=last.time)
        self._view_bar[name] = last.time
        try:
            sc = self.cfg.symbols[name]
            atomic_write_json(candles_path(self.cfg.runtime.state_file, name),
                              candles_payload(name, sc.timeframe, candles, params, self.cfg.strategy.history_bars))
        except Exception as e:
            self.log.log("event", level="WARNING", event="candles_write_failed", symbol=name,
                         error=f"{type(e).__name__}: {e}")

    def _update_live_quotes(self) -> None:
        """Bid/Ask, изменение за день и текущая (незакрытая) свеча — только для дашборда.

        В торговых решениях не участвует; сбой по символу просто убирает его котировку."""
        for name, sc in self.cfg.enabled_symbols().items():
            view = self.views.setdefault(name, {})
            try:
                t = self.gw.tick(sc.broker_symbol)
                if t is None:
                    view["quote"], view["forming"] = None, None
                    continue
                digits = self._digits.get(name)
                if digits is None:
                    spec = self.gw.symbol_spec(name, sc.broker_symbol)
                    digits = self._digits[name] = spec.digits if spec is not None else 5
                change = self.gw.price_change_pct(sc.broker_symbol, t.bid)
                view["quote"] = {"bid": t.bid, "ask": t.ask, "time": t.time, "digits": digits,
                                 "change_pct": None if change is None else round(change, 2)}
                fc = self.gw.forming_candle(sc.broker_symbol, sc.timeframe)
                view["forming"] = None if fc is None else {"time": fc.time, "open": fc.open, "high": fc.high,
                                                           "low": fc.low, "close": fc.close}
            except Exception:
                view["quote"], view["forming"] = None, None

    def bot_status(self) -> str:
        if self.kill.active:
            return "kill_switch"
        if self.state.global_.paused:
            return "paused"
        return "soft_pause" if self._soft_pause_reason() else "running"

    def write_snapshot(self, now: Optional[float] = None) -> bool:
        """state/snapshot.json для дашборда. Никогда не бросает исключений."""
        try:
            now = self.utc_clock() if now is None else now
            server = self._server_now()
            account = self.gw.account()
            magic = self.cfg.runtime.magic
            positions = []
            specs: Dict[str, object] = {}
            for p in self.gw.positions(magic):
                if p.symbol not in specs:
                    specs[p.symbol] = self.gw.symbol_spec(self.broker_to_name.get(p.symbol, p.symbol), p.symbol)
                positions.append(replace(p, risk_usd=position_risk_usd(
                    p, specs[p.symbol], self.cfg.account_currency, self.gw.calc_profit)))
            deals = self.gw.deals(server_day_start(server), magic) if server is not None else []
            self._update_live_quotes()
            data = build_ui_snapshot(cfg=self.cfg, state=self.state, views=self.views, account=account,
                                     positions=positions, deals_today=deals, server_time=server,
                                     gmt_offset=self.gmt_offset, bot_status=self.bot_status(), now=now)
            data["soft_pause"] = self._soft_pause_reason()
            data["pc_time_label"] = timefmt.label()
            data["pc_offset_minutes"] = timefmt.pc_offset_min(now)
            atomic_write_json(snapshot_path(self.cfg.runtime.state_file), data)
            return True
        except Exception as e:
            t = time.monotonic()
            if t - self._snapshot_error_at > 60:
                self._snapshot_error_at = t
                try:
                    self.log.log("event", level="WARNING", event="snapshot_write_failed",
                                 error=f"{type(e).__name__}: {e}")
                except Exception:
                    pass
            return False

    # ------------------------------------------------------------ run
    def handle_unhandled(self, exc: BaseException) -> None:
        tb = traceback.format_exc()
        self.log.log("error", level="CRITICAL", event="unhandled_exception",
                     error=f"{type(exc).__name__}: {exc}", traceback=tb)
        self.notifier.notify("error", {"reason": f"{type(exc).__name__}: {exc}"})
        if not self.kill.active:
            try:
                self.kill.trigger(f"необработанная ошибка: {type(exc).__name__}: {exc}")
            except Exception as e2:  # pragma: no cover - последний рубеж
                self.log.log("error", level="CRITICAL", event="kill_switch_failed", error=repr(e2))

    def run(self, max_cycles: Optional[int] = None) -> int:
        self.start()
        cycles = 0
        code = EXIT_OK
        try:
            while not self.stop_requested:
                try:
                    if not self.run_cycle():
                        code = EXIT_KILL_SWITCH
                        break
                except Exception as e:
                    self.handle_unhandled(e)
                try:
                    write_heartbeat(self.cfg.runtime.state_file, self.bot_status())
                except OSError:
                    pass
                cycles += 1
                if max_cycles is not None and cycles >= max_cycles:
                    break
                self.sleep(self.cfg.runtime.loop_interval_sec)
        except KeyboardInterrupt:
            self.log.log("event", level="INFO", event="stopped_by_user")
        finally:
            self.store.save(self.state)
            self.notifier.notify("bot_stopped", {"reason": "kill-switch" if code == EXIT_KILL_SWITCH else "остановка"})
            try:
                write_heartbeat(self.cfg.runtime.state_file, "stopped")
            except OSError:
                pass
        return code


def check_python() -> None:
    if sys.version_info < MIN_PYTHON:
        raise SystemExit(f"Нужен Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+, сейчас {sys.version.split()[0]}")


def main(argv: Optional[List[str]] = None) -> int:  # pragma: no cover - запуск с терминалом
    check_python()
    ap = argparse.ArgumentParser(prog="python -m bot.main")
    ap.add_argument("--config", default="config/config.yaml")
    args = ap.parse_args(argv)
    load_env_file(".env")
    cfg = load_config(args.config)
    if cfg.mode == "BACKTEST":
        print("mode: BACKTEST — для бэктеста запустите: python -m bot.backtest")
        return EXIT_STARTUP_FAILED
    log = console_logger(cfg.runtime.log_file)
    from .mt5_gateway import MT5Gateway
    gw = MT5Gateway()
    if not gw.connect():
        log.log("startup_failed", level="CRITICAL", failures=[f"mt5.initialize: {gw.last_error()}"])
        return EXIT_STARTUP_FAILED
    timefmt.configure(label=cfg.runtime.pc_time_label)
    notifier = TelegramNotifier(log, cfg.mode, repeat_min=cfg.runtime.alert_repeat_min)
    notifier.start()
    try:
        bot = Bot(cfg, gw, StateStore(cfg.runtime.state_file), log, notifier)
    except StateCorrupted as e:
        log.log("startup_failed", level="CRITICAL", failures=[str(e)])
        print(f"Бот не запущен: {e}")
        notifier.notify("error", {"reason": "state.json повреждён, бот не запущен — см. окно терминала"})
        notifier.flush(5)
        notifier.stop()
        gw.shutdown()
        return EXIT_STARTUP_FAILED
    try:
        return bot.run()
    except BotBlocked as e:
        print(f"Бот заблокирован: {e}")
        return EXIT_BLOCKED
    except Exception as e:
        from .symbols import StartupError
        if isinstance(e, StartupError):
            print("Проверки при старте не пройдены:\n  - " + "\n  - ".join(e.failures))
            return EXIT_STARTUP_FAILED
        raise
    finally:
        notifier.flush(5)
        notifier.stop()
        gw.shutdown()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
