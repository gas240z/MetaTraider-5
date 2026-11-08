"""Исполнение ордеров, сверка позиции, kill-switch, сторож связи.

Исполнение:
- рыночный ордер на открытии следующей свечи (бот вызывает его сразу после
  появления нового бара);
- ключ дубля сохраняется в state ДО отправки (защита при падении процесса);
- повтор не более order_retries раз и только при requote / off quotes;
  перед каждым повтором — полный прогон Risk Engine на свежих данных;
- после order_send позиция сверяется в терминале; расхождение -> kill-switch.

Kill-switch: закрыть позиции бота (по magic), заблокировать бота, алерт.
Если связи нет, закрытие повторяется при восстановлении связи.
Блокировка снимается только вручную.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from . import mt5const as C
from .config import Config
from .logger import JsonLogger
from .mt5_gateway import Gateway
from .state import BotState, StateStore
from .types import BrokerResult, OrderPlan, PositionInfo, RiskDecision, Signal, SignalResult

Notify = Callable[[str, Dict[str, Any]], None]

FILLED = frozenset({C.TRADE_RETCODE_DONE, C.TRADE_RETCODE_DONE_PARTIAL, C.TRADE_RETCODE_PLACED})


def _noop_notify(event: str, payload: Dict[str, Any]) -> None:
    pass


@dataclass
class ExecutionResult:
    status: str                       # opened | rejected | broker_error | mismatch | duplicate
    attempts: int = 0
    plan: Optional[OrderPlan] = None
    position: Optional[PositionInfo] = None
    broker: Optional[BrokerResult] = None
    detail: str = ""
    decisions: List[RiskDecision] = field(default_factory=list)


class KillSwitch:
    def __init__(self, gw: Gateway, cfg: Config, store: StateStore, state: BotState,
                 log: JsonLogger, notify: Notify = _noop_notify):
        self.gw, self.cfg, self.store, self.state, self.log, self.notify = gw, cfg, store, state, log, notify

    @property
    def active(self) -> bool:
        return self.state.global_.kill_switch.active

    def trigger(self, reason: str) -> None:
        ks = self.state.global_.kill_switch
        if ks.active:
            self.log.log("event", level="WARNING", event="kill_switch_repeat", reason=reason)
            return
        ks.active = True
        ks.reason = reason
        ks.at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        ks.positions_closed = False
        self.store.save(self.state)
        self.log.log("event", level="CRITICAL", event="kill_switch", reason=reason)
        self.notify("kill_switch", {"reason": reason})
        self.close_positions()

    def close_positions(self) -> bool:
        """Закрывает все позиции бота. True — позиций бота не осталось."""
        ks = self.state.global_.kill_switch
        failures: List[str] = []
        closed: List[int] = []
        try:
            get = getattr(self.gw, "positions_or_unknown", None) or self.gw.positions
            positions = get(self.cfg.runtime.magic)
        except Exception as e:  # нет связи
            positions = None
            failures.append(f"positions_get: {e}")
        if positions is None and not failures:   # терминал не ответил: статус позиций неизвестен
            ks.positions_closed = False
            self.store.save(self.state)
            if (now := time.monotonic()) - getattr(self, "_unknown_at", float("-inf")) >= self.cfg.runtime.alert_repeat_min * 60:
                self._unknown_at = now          # лог и сообщение — не чаще alert_repeat_min
                self.log.log("event", level="CRITICAL", event="kill_switch_positions_unknown")
                self.notify("kill_switch_positions_unknown", {"reason": "статус позиций неизвестен, закрытие не подтверждено"},
                            throttle_key="kill_switch:positions_unknown")
            return False
        if positions is None:
            positions = []
        broker_to_cfg = {s.broker_symbol: s for s in self.cfg.symbols.values()}
        for p in positions:
            sc = broker_to_cfg.get(p.symbol)
            spec = self.gw.symbol_spec(sc.name if sc else p.symbol, p.symbol)
            tick = self.gw.tick(p.symbol)
            if spec is None or tick is None:
                failures.append(f"{p.ticket}: нет данных по {p.symbol}")
                continue
            close_buy = p.direction is Signal.SELL
            req = {
                "action": C.TRADE_ACTION_DEAL,
                "symbol": p.symbol,
                "volume": p.volume,
                "type": C.ORDER_TYPE_BUY if close_buy else C.ORDER_TYPE_SELL,
                "position": p.ticket,
                "price": tick.ask if close_buy else tick.bid,
                "deviation": sc.deviation_points if sc else 50,
                "magic": self.cfg.runtime.magic,
                "comment": "kill-switch",
                "type_time": C.ORDER_TIME_GTC,
                "type_filling": C.filling_for(spec.filling_mode),
            }
            r = self.gw.order_send(req)
            if r.retcode in FILLED:
                closed.append(p.ticket)
            else:
                failures.append(f"{p.ticket}: {r.retcode} {r.comment}")
        ok = not failures
        ks.positions_closed = ok
        self.store.save(self.state)
        self.log.log("event", level="CRITICAL" if not ok else "WARNING", event="kill_switch_close",
                     closed=closed, failures=failures)
        self.notify("kill_switch_close", {"closed": closed, "failures": failures})
        return ok

    def retry_close_if_needed(self) -> None:
        ks = self.state.global_.kill_switch
        if ks.active and not ks.positions_closed and self.gw.terminal_status().connected:
            self.close_positions()


class ConnectionWatchdog:
    """Считает, сколько секунд терминал без связи."""

    def __init__(self, limit_sec: float, clock: Callable[[], float] = time.monotonic):
        self.limit = limit_sec
        self.clock = clock
        self.lost_since: Optional[float] = None

    def update(self, connected: bool) -> bool:
        """True — связь потеряна дольше лимита."""
        now = self.clock()
        if connected:
            self.lost_since = None
            return False
        if self.lost_since is None:
            self.lost_since = now
        return now - self.lost_since > self.limit

    @property
    def lost_for(self) -> float:
        return 0.0 if self.lost_since is None else self.clock() - self.lost_since


class Executor:
    def __init__(self, gw: Gateway, cfg: Config, store: StateStore, state: BotState,
                 log: JsonLogger, kill: KillSwitch, notify: Notify = _noop_notify,
                 sleep: Callable[[float], None] = time.sleep,
                 reconcile_attempts: int = 5, reconcile_delay: float = 0.4):
        self.gw, self.cfg, self.store, self.state, self.log = gw, cfg, store, state, log
        self.kill, self.notify, self.sleep = kill, notify, sleep
        self.reconcile_attempts, self.reconcile_delay = reconcile_attempts, reconcile_delay

    def execute(self, sig: SignalResult, decision: RiskDecision,
                reevaluate: Callable[[str], RiskDecision]) -> ExecutionResult:
        """decision — одобренное решение; reevaluate(allow_key) — полный повторный прогон риска."""
        if not decision.approved or decision.plan is None:
            raise ValueError("execute() вызывается только с одобренным решением")
        key = decision.key
        self.state.add_key(decision.symbol, key)       # до отправки
        self.store.save(self.state)

        result = ExecutionResult("broker_error", decisions=[decision])
        retries_left = self.cfg.risk.order_retries
        while True:
            plan = decision.plan
            result.plan = plan
            result.attempts += 1
            req = plan.to_request(C.TRADE_ACTION_DEAL, C.ORDER_TYPE_BUY, C.ORDER_TYPE_SELL, C.ORDER_TIME_GTC)
            self.log.log("order", event="order_send", attempt=result.attempts, symbol=plan.symbol,
                         request=req)
            r = self.gw.order_send(req)
            result.broker = r
            self.log.log("order", event="order_result", attempt=result.attempts, symbol=plan.symbol,
                         retcode=r.retcode, comment=r.comment, order=r.order, deal=r.deal,
                         price=r.price, volume=r.volume)
            if r.retcode in FILLED:
                return self._reconcile(plan, r, result, sig)
            if r.retcode in C.RETRYABLE_RETCODES and retries_left > 0:
                retries_left -= 1
                # ордер мог всё-таки исполниться — проверяем терминал по ключу
                existing = self._find_position(plan, r)
                if existing is not None:
                    return self._reconcile(plan, r, result, sig)
                decision = reevaluate(key)
                result.decisions.append(decision)
                if not decision.approved or decision.plan is None:
                    result.status = "rejected"
                    result.detail = f"повтор отклонён Risk Engine: {decision.failed_check}: {decision.reason}"
                    self.log.log("event", level="WARNING", event="retry_rejected", symbol=plan.symbol,
                                 detail=result.detail)
                    self.notify("order_rejected", {"symbol": plan.symbol, "check": decision.failed_check,
                                                   "reason": decision.reason})
                    return result
                continue
            if r.retcode not in C.EXPLICIT_REJECT_RETCODES and r.retcode not in C.RETRYABLE_RETCODES:
                # Ответ неясен (нет связи, таймаут, None): ордер мог исполниться у брокера.
                return self._resolve_unclear(plan, r, result, sig)
            result.status = "broker_error"
            result.detail = f"брокер отклонил ордер: {r.retcode} {r.comment}"
            closed = r.retcode == C.TRADE_RETCODE_MARKET_CLOSED
            self.log.log("event", level="WARNING" if closed else "ERROR", event="order_failed",
                         symbol=plan.symbol, detail=result.detail, attempts=result.attempts,
                         code="market_closed" if closed else "broker_reject")
            self.notify("order_failed", {"symbol": plan.symbol, "retcode": r.retcode,
                                         "comment": r.comment, "attempts": result.attempts},
                        **({"throttle_key": f"{plan.symbol}:order_failed:{r.retcode}"} if closed else {}))
            return result

    def _resolve_unclear(self, plan: OrderPlan, r: BrokerResult, result: ExecutionResult,
                         sig: SignalResult) -> ExecutionResult:
        """Неясный ответ order_send: ищем позицию по ключу несколько раз, затем решаем."""
        self.log.log("event", level="WARNING", event="order_unclear", symbol=plan.symbol,
                     retcode=r.retcode, comment=r.comment, key=plan.key)
        for i in range(self.reconcile_attempts):
            pos = self._find_position(plan, r)
            if pos is not None:
                self.log.log("event", level="WARNING", event="order_unclear_found", symbol=plan.symbol,
                             ticket=pos.ticket)
                return self._reconcile(plan, r, result, sig)
            if i < self.reconcile_attempts - 1:
                self.sleep(self.reconcile_delay)
        result.status = "unknown"
        result.detail = (f"ответ брокера неясен ({r.retcode} {r.comment}); позиция с ключом {plan.key} "
                         f"не найдена — проверьте терминал")
        self.log.log("event", level="CRITICAL", event="order_unknown", symbol=plan.symbol, detail=result.detail)
        self.notify("order_unknown", {"symbol": plan.symbol, "retcode": r.retcode, "comment": r.comment,
                                      "reason": "позиция не найдена; повторного входа по этой свече не будет"})
        return result

    # ------------------------------------------------------------ reconcile
    def _find_position(self, plan: OrderPlan, r: BrokerResult) -> Optional[PositionInfo]:
        try:
            positions = self.gw.positions(self.cfg.runtime.magic)
        except Exception:
            return None
        for p in positions:
            if (r.order and p.ticket == r.order) or p.comment == plan.key:
                return p
        return None

    def _reconcile(self, plan: OrderPlan, r: BrokerResult, result: ExecutionResult,
                   sig: SignalResult) -> ExecutionResult:
        pos = None
        for i in range(self.reconcile_attempts):
            pos = self._find_position(plan, r)
            if pos is not None:
                break
            if i < self.reconcile_attempts - 1:
                self.sleep(self.reconcile_delay)
        problems = self._compare(plan, pos)
        if problems:
            result.status = "mismatch"
            result.position = pos
            result.detail = "; ".join(problems)
            self.log.log("event", level="CRITICAL", event="position_mismatch", symbol=plan.symbol,
                         problems=problems, plan=plan, position=pos)
            self.notify("position_mismatch", {"symbol": plan.symbol, "problems": problems})
            self.kill.trigger(f"расхождение позиции {plan.symbol}: {result.detail}")
            return result

        partial = pos.volume < plan.volume - self._step(plan) / 2 - 1e-12
        if partial:
            # Частичное исполнение: объём меньше плана, SL/TP верные — риск только меньше.
            self.log.log("event", level="WARNING", event="position_partial", symbol=plan.symbol,
                         ticket=pos.ticket, volume=pos.volume, planned=plan.volume)
            self.notify("position_partial", {"symbol": plan.symbol, "direction": plan.direction.value,
                                             "volume": pos.volume, "reason": f"исполнено {pos.volume} из {plan.volume}",
                                             "ticket": pos.ticket})
        self.state.record_trade(plan.symbol)
        s = self.state.sym(plan.symbol)
        s.last_signal_bar_time = sig.bar_time
        s.last_signal_dir = plan.direction.value
        self.store.save(self.state)
        result.status = "opened_partial" if partial else "opened"
        result.position = pos
        self.log.log("event", level="INFO", event="position_opened", symbol=plan.symbol,
                     ticket=pos.ticket, direction=plan.direction.value, volume=pos.volume,
                     price=pos.price_open, sl=pos.sl, tp=pos.tp, risk_usd=round(plan.risk_usd, 2),
                     rsi=sig.rsi)
        actual_risk = plan.risk_usd * (pos.volume / plan.volume) if plan.volume else plan.risk_usd
        self.notify("position_opened", {
            "symbol": plan.symbol, "direction": plan.direction.value, "volume": pos.volume,
            "price": pos.price_open, "sl": pos.sl, "tp": pos.tp, "rsi": round(sig.rsi, 2) if sig.rsi else sig.rsi,
            "risk_usd": round(actual_risk, 2), "ticket": pos.ticket,
        })
        return result

    def _step(self, plan: OrderPlan) -> float:
        spec = self.gw.symbol_spec(plan.symbol, plan.broker_symbol)
        return spec.volume_step if spec else 0.0

    def _compare(self, plan: OrderPlan, pos: Optional[PositionInfo]) -> List[str]:
        if pos is None:
            return ["позиция не найдена в терминале после исполнения"]
        spec = self.gw.symbol_spec(plan.symbol, plan.broker_symbol)
        tick = spec.tick_size if spec else 0.0
        step = spec.volume_step if spec else 0.0
        problems = []
        if pos.symbol != plan.broker_symbol:
            problems.append(f"символ {pos.symbol} != {plan.broker_symbol}")
        if pos.direction is not plan.direction:
            problems.append(f"направление {pos.direction.value} != {plan.direction.value}")
        if pos.volume > plan.volume + step / 2 + 1e-12 or pos.volume <= 0:
            problems.append(f"объём {pos.volume} != {plan.volume}")
        if pos.sl <= 0:
            problems.append("у позиции нет SL")
        elif abs(pos.sl - plan.sl) > tick + 1e-12:
            problems.append(f"SL {pos.sl} != {plan.sl}")
        if pos.tp <= 0:
            problems.append("у позиции нет TP")
        elif abs(pos.tp - plan.tp) > tick + 1e-12:
            problems.append(f"TP {pos.tp} != {plan.tp}")
        return problems
