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
from .state import BotState, StateStore
from .symbols import startup_checks
from .types import Signal

EXIT_OK = 0
EXIT_STARTUP_FAILED = 1
EXIT_KILL_SWITCH = 2
EXIT_BLOCKED = 3

MIN_PYTHON = (3, 10)


class BotBlocked(RuntimeError):
    pass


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
                 executor_sleep: Callable[[float], None] = time.sleep):
        self.cfg, self.gw, self.store, self.log, self.notifier = cfg, gw, store, log, notifier
        self.sleep = sleep
        self.state: BotState = store.load()
        notify = notifier.notify
        self.kill = KillSwitch(gw, cfg, store, self.state, log, notify)
        self.executor = Executor(gw, cfg, store, self.state, log, self.kill, notify, sleep=executor_sleep)
        self.watchdog = ConnectionWatchdog(cfg.kill_switch.connection_lost_sec, clock=clock)
        self.broker_to_name = {s.broker_symbol: n for n, s in cfg.symbols.items()}
        self.stop_requested = False
        self.started = False
        # для дашборда (не влияет на торговые решения)
        self.views: Dict[str, Dict] = {}
        self._view_bar: Dict[str, int] = {}
        self.gmt_offset: Optional[int] = None
        self.control_file = control_path(cfg.runtime.state_file)
        self._snapshot_error_at = 0.0

    # ------------------------------------------------------------ startup
    def start(self) -> None:
        ks = self.state.global_.kill_switch
        if ks.active:
            raise BotBlocked(f"kill-switch активен с {ks.at}: {ks.reason}. "
                             "Снять: python -m bot.cli unlock --confirm")
        startup_checks(self.gw, self.cfg, self.log)
        self._init_deal_cursor()
        self.store.save(self.state)
        self.started = True
        self.notifier.notify("bot_started", {"mode": self.cfg.mode,
                                             "symbols": sorted(self.cfg.enabled_symbols())})

    def _init_deal_cursor(self) -> None:
        """Первый запуск: старые сделки не обрабатываем как новые закрытия."""
        if self.state.global_.last_deal_ticket:
            return
        now = self._server_now()
        if now is None:
            return
        deals = self.gw.deals(server_day_start(now) - 86400, self.cfg.runtime.magic)
        if deals:
            self.state.global_.last_deal_ticket = max(d.ticket for d in deals)

    # ------------------------------------------------------------ helpers
    def _server_now(self) -> Optional[int]:
        best = None
        for sc in self.cfg.enabled_symbols().values():
            t = self.gw.tick(sc.broker_symbol)
            if t is not None:
                best = t.time if best is None else max(best, t.time)
        return best

    def _symbol_issue(self, name: str, issue: str) -> None:
        self.log.log("event", level="WARNING", event="symbol_issue", symbol=name, issue=issue)
        self.notifier.notify("symbol_issue", {"symbol": name, "reason": issue},
                             throttle_key=f"{name}:{issue}")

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
        if self.watchdog.update(term.connected) and not self.kill.active:
            self.kill.trigger(f"нет связи с сервером дольше {self.cfg.kill_switch.connection_lost_sec:g} с")

        if self.kill.active:
            self.kill.retry_close_if_needed()
            if self.state.global_.kill_switch.positions_closed:
                self.log.log("event", level="CRITICAL", event="bot_halted",
                             reason=self.state.global_.kill_switch.reason)
                return False
            return True

        if not term.connected:
            return True

        now = self._server_now()
        if now is not None:
            day = server_day(now)
            if self.state.global_.day is not None and self.state.global_.day != day:
                self._daily_summary(self.state.global_.day, now)
            self.state.roll_day(day)
            self._process_closed_deals(now)
            if self.kill.active:
                return True

        for name in self.cfg.enabled_symbols():
            self._process_symbol(name)

        self.store.save(self.state)
        return True

    def _process_closed_deals(self, now: int) -> None:
        deals = self.gw.deals(server_day_start(now) - 86400, self.cfg.runtime.magic)
        closed = update_stop_streak(deals, self.state)
        for d in closed:
            reason = {C.DEAL_REASON_SL: "SL", C.DEAL_REASON_TP: "TP"}.get(d.reason, f"reason={d.reason}")
            name = self.broker_to_name.get(d.symbol, d.symbol)
            self.log.log("event", level="INFO", event="trade_closed", symbol=name, ticket=d.position_id,
                         profit=round(d.net, 2), reason=reason, consecutive_sl=self.state.global_.consecutive_sl)
            self.notifier.notify("trade_closed", {
                "symbol": name, "result": reason, "profit": round(d.net, 2), "ticket": d.position_id,
                "consecutive_sl": f"{self.state.global_.consecutive_sl}/{self.cfg.kill_switch.max_consecutive_sl}",
            })
        if closed:
            self.store.save(self.state)
        if stop_streak_exceeded(self.state, self.cfg):
            self.kill.trigger(f"{self.state.global_.consecutive_sl} стопа подряд")

    def _daily_summary(self, day: str, now: int) -> None:
        start = server_day_start(now) - 86400
        end = server_day_start(now)
        deals = [d for d in self.gw.deals(start, self.cfg.runtime.magic) if d.time < end]
        closes = [d for d in deals if d.entry in (C.DEAL_ENTRY_OUT, C.DEAL_ENTRY_OUT_BY, C.DEAL_ENTRY_INOUT)]
        per_symbol: Dict[str, float] = {}
        for d in deals:
            n = self.broker_to_name.get(d.symbol, d.symbol)
            per_symbol[n] = round(per_symbol.get(n, 0.0) + d.net, 2)
        payload = {
            "day": day,
            "opened": sum(1 for d in deals if d.entry == C.DEAL_ENTRY_IN),
            "closed": len(closes),
            "wins": sum(1 for d in closes if d.net > 0),
            "losses": sum(1 for d in closes if d.net <= 0),
            "profit": round(sum(d.net for d in deals), 2),
            "by_symbol": per_symbol,
            "consecutive_sl": self.state.global_.consecutive_sl,
        }
        self.log.log("event", level="INFO", event="daily_summary", **payload)
        self.notifier.notify("daily_summary", payload)

    def _process_symbol(self, name: str) -> None:
        cfg, sc = self.cfg, self.cfg.symbols[name]
        snap = build_snapshot(self.gw, cfg, name)
        view = self.views.setdefault(name, {})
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
            return

        sig = signal_evaluate(candles, params)
        self.log.log("signal", symbol=name, **sig.to_dict())
        if sig.signal is Signal.NONE:
            return
        view["last_signal"] = {"direction": sig.signal.value, "bar_time": last.time,
                               "rsi": round(sig.rsi, 2) if sig.rsi is not None else None}
        self.notifier.notify("signal_found", {
            "symbol": name, "direction": sig.signal.value, "rsi": round(sig.rsi, 2),
            "bar": datetime.fromtimestamp(last.time, tz=timezone.utc).strftime("%Y-%m-%d %H:%M") + " (сервер)"})

        decision = risk_evaluate(sig, snap, self.state, cfg, self.gw)
        self.log.log("risk_decision", **decision.to_dict())
        view["last_risk"] = {"approved": decision.approved, "failed_check": decision.failed_check,
                             "reason": decision.reason, "bar_time": last.time}
        was_blocked = self.state.is_daily_loss_blocked(day)
        apply_actions(decision, self.state, day)
        if not was_blocked and self.state.is_daily_loss_blocked(day):
            self.notifier.notify("daily_loss_block", {"reason": decision.reason, "until": "следующий день сервера"})
        if not decision.approved:
            self.notifier.notify("order_rejected", {"symbol": name, "direction": sig.signal.value,
                                                    "check": decision.failed_check, "reason": decision.reason})
            self.store.save(self.state)
            return

        def reevaluate(key: str):
            d = risk_evaluate(sig, build_snapshot(self.gw, cfg, name), self.state, cfg, self.gw, allow_key=key)
            self.log.log("risk_decision", retry=True, **d.to_dict())
            return d

        res = self.executor.execute(sig, decision, reevaluate)
        view["last_risk"]["execution"] = res.status
        self.log.log("event", level="INFO" if res.status == "opened" else "WARNING", event="execution",
                     symbol=name, status=res.status, attempts=res.attempts, detail=res.detail)
        self.store.save(self.state)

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

    def bot_status(self) -> str:
        if self.kill.active:
            return "kill_switch"
        return "paused" if self.state.global_.paused else "running"

    def write_snapshot(self, now: Optional[float] = None) -> bool:
        """state/snapshot.json для дашборда. Никогда не бросает исключений."""
        try:
            now = time.time() if now is None else now
            server = self._server_now()
            if server is not None:
                off = gmt_offset_minutes(server, now)
                if off is not None:
                    self.gmt_offset = off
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
            data = build_ui_snapshot(cfg=self.cfg, state=self.state, views=self.views, account=account,
                                     positions=positions, deals_today=deals, server_time=server,
                                     gmt_offset=self.gmt_offset, bot_status=self.bot_status(), now=now)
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
                    write_heartbeat(self.cfg.runtime.state_file,
                                    "kill_switch" if self.kill.active else
                                    ("paused" if self.state.global_.paused else "running"))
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
    notifier = TelegramNotifier(log, cfg.mode, repeat_min=cfg.runtime.alert_repeat_min)
    notifier.start()
    bot = Bot(cfg, gw, StateStore(cfg.runtime.state_file), log, notifier)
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
