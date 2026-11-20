"""Модуль 2. Risk Engine.

Перед каждым ордером выполняются ВСЕ проверки строго по порядку. Первая
неудача останавливает цепочку: ордер не отправляется, решение с результатом
каждой проверки уходит в лог и Telegram.

Порядок:
  0  bot_state        пауза / kill-switch / символ выключен / нет сигнала
  1  terminal_session терминал подключён, торговля разрешена, символ торгуется, время в сессии
  2  data_fresh       последний тик не старше tick_max_age_sec
  3  spread           символ не заблокирован по спреду сегодня, спред <= лимита
  4  limits           позиции: всего / на символ / группа корреляции; сделки за день: всего / на символ
  5  daily_loss       закрытые + плавающие за день > -лимита (иначе блок до след. дня)
  6  sizing           SL/TP от pinbar, лот от risk_usd (см. sizing.py)
  7  daily_budget     max(0, -закрытые) + риск открытых до SL + риск новой <= лимита
  8  stops            SL и TP заданы, на правильной стороне, не ближе stops level
  9  margin           order_calc_margin * (1 + запас) <= свободной маржи
  10 order_check      order_check успешен
  11 idempotency      ключ (символ|время бара|направление) ещё не использован

Модуль не содержит функций пополнения, вывода и платежей.
"""
from __future__ import annotations

from dataclasses import replace
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Callable, Dict, List, Optional, Tuple

from . import mt5const as C
from . import timefmt
from .config import TF_SECONDS, Config, SymbolCfg
from .mt5_gateway import Gateway, minute_of_day, server_day, server_day_start
from .sizing import loss_per_lot, size_position
from .state import BotState
from . import reentry
from .types import (CheckResult, DealInfo, MarketSnapshot, OrderPlan, PositionInfo, RiskDecision,
                    Signal, SignalResult, SizingResult, SymbolSpec, tick_server_now)

CHECK_ORDER: Tuple[str, ...] = (
    "bot_state", "terminal_session", "data_fresh", "spread", "limits", "daily_loss",
    "sizing", "daily_budget", "stops", "margin", "order_check", "idempotency",
)

ACTION_BLOCK_DAY_LOSS = "BLOCK_DAY_LOSS"
EPS = 1e-9


# ---------------------------------------------------------------- helpers

def idempotency_key(symbol: str, bar_time: int, direction: Signal) -> str:
    key = f"{symbol[:18]}|{int(bar_time)}|{'B' if direction is Signal.BUY else 'S'}"
    return key[:31]  # лимит comment в MT5


def round_price(price: float, tick_size: float, digits: int, mode: str) -> float:
    rounding = {"down": ROUND_FLOOR, "up": ROUND_CEILING, "nearest": ROUND_HALF_UP}[mode]
    tick = Decimal(str(tick_size))
    steps = (Decimal(str(price)) / tick).to_integral_value(rounding=rounding)
    return round(float(steps * tick), digits)


def spread_points(snap: MarketSnapshot) -> Optional[int]:
    if snap.tick is None or snap.spec is None or snap.spec.point <= 0:
        return None
    return int(round((snap.tick.ask - snap.tick.bid) / snap.spec.point))


def in_session(snap: MarketSnapshot, sc: SymbolCfg) -> bool:
    now = snap.server_now
    return now is not None and sc.session.contains(minute_of_day(now))


def spread_spike(snap: MarketSnapshot, sc: SymbolCfg, multiplier: float) -> Optional[int]:
    """Спред > multiplier × лимита ВНУТРИ окна торговли символа -> вернуть спред (п.), иначе None.

    Вне окна и когда рынок закрыт по расписанию брокера (перерыв, выходные)
    котировки не идут или «замёрзли» — такие спреды не считаются: входов там нет.
    """
    sp = spread_points(snap)
    if sp is None or not in_session(snap, sc) or snap.market_open is False:
        return None
    return sp if sp > multiplier * sc.max_spread_points else None


def position_risk_usd(pos: PositionInfo, spec: Optional[SymbolSpec], account_currency: str,
                      calc_profit: Callable) -> Optional[float]:
    """Убыток позиции при срабатывании её SL. None — риск неизвестен (нет SL / нет данных)."""
    if spec is None or pos.sl <= 0:
        return None
    loss, _, _ = loss_per_lot(spec, pos.direction, pos.price_open, pos.sl, account_currency, calc_profit)
    if loss is None:
        return None
    signed = -1 if (pos.direction is Signal.BUY and pos.sl > pos.price_open) or \
                   (pos.direction is Signal.SELL and pos.sl < pos.price_open) else 1
    return max(0.0, signed * loss * pos.volume)


def build_snapshot(gw: Gateway, cfg: Config, symbol: str, sessions=None,
                   cycle_now: Optional[int] = None, soft_pause: str = "") -> MarketSnapshot:
    """Собирает свежие данные терминала для решения по символу.

    sessions — BrokerSessions (расписание брокера), cycle_now — одно время сервера
    на весь цикл, soft_pause — причина мягкой паузы (бот сам снимет её)."""
    sc = cfg.symbols[symbol]
    spec = gw.symbol_spec(symbol, sc.broker_symbol)
    tick = gw.tick(sc.broker_symbol)
    terminal = gw.terminal_status()
    account = gw.account()
    raw_positions = gw.positions(cfg.runtime.magic)

    broker_to_name = {s.broker_symbol: n for n, s in cfg.symbols.items()}
    spec_cache: Dict[str, Optional[SymbolSpec]] = {sc.broker_symbol: spec}
    positions: List[PositionInfo] = []
    for p in raw_positions:
        if p.symbol not in spec_cache:
            spec_cache[p.symbol] = gw.symbol_spec(broker_to_name.get(p.symbol, p.symbol), p.symbol)
        risk = position_risk_usd(p, spec_cache[p.symbol], cfg.account_currency, gw.calc_profit)
        positions.append(replace(p, risk_usd=risk))

    realized = 0.0
    keys: List[str] = [p.comment for p in raw_positions if p.comment]
    entries: List[Tuple[str, str, int]] = []
    now = cycle_now if cycle_now is not None else tick_server_now(tick)
    if now is not None:
        day_start = server_day_start(now)
        for d in gw.deals(day_start, cfg.runtime.magic):
            realized += d.net
            if d.comment:
                keys.append(d.comment)
            if d.entry == C.DEAL_ENTRY_IN:
                side = "BUY" if d.deal_type == 0 else ("SELL" if d.deal_type == 1 else "")
                entries.append((d.symbol, side, d.time))
    market_open, note = None, ""
    if sessions is not None and now is not None:
        sched = sessions.get(sc.broker_symbol)
        if sched is not None:
            market_open = sched.is_open(now)
            if not market_open:
                nxt = sched.next_open(now)
                src = "скрипт" if sched.source == "script" else "история M1"
                note = f"источник: {src}" + (f", откроется {timefmt.both_from_server(nxt)}" if nxt else "")
    return MarketSnapshot(symbol, spec, tick, terminal, account, tuple(positions), realized, tuple(keys),
                          entries_today=tuple(entries), market_open=market_open, market_note=note,
                          cycle_now=cycle_now, soft_pause=soft_pause)


# ---------------------------------------------------------------- main entry

def evaluate(sig: SignalResult, snap: MarketSnapshot, state: BotState, cfg: Config,
             broker: Gateway, allow_key: Optional[str] = None) -> RiskDecision:
    """Прогоняет проверки 0..11. allow_key — ключ текущей попытки (для повтора при requote)."""
    symbol = snap.symbol
    sc = cfg.symbols[symbol]
    direction = sig.signal
    key = idempotency_key(symbol, sig.bar_time or 0, direction) if direction is not Signal.NONE else ""
    results: List[CheckResult] = []
    actions: List[str] = []
    ctx: Dict[str, object] = {}

    def finish(failed: Optional[CheckResult]) -> RiskDecision:
        done = {r.name for r in results}
        for name in CHECK_ORDER:
            if name not in done:
                results.append(CheckResult(name, False, "не выполнялась", skipped=True))
        if failed is None:
            return RiskDecision(True, symbol, direction, key, tuple(results),
                                plan=ctx.get("plan"), sizing=ctx.get("sizing"), actions=tuple(actions))
        return RiskDecision(False, symbol, direction, key, tuple(results), failed_check=failed.name,
                            reason=failed.detail, plan=ctx.get("plan"), sizing=ctx.get("sizing"),
                            actions=tuple(actions), reason_code=failed.code or failed.name)

    for name in CHECK_ORDER:
        res = _CHECKS[name](sig, snap, state, cfg, sc, broker, ctx, actions, key, allow_key)
        results.append(res)
        if not res.ok:
            return finish(res)
    return finish(None)


# ---------------------------------------------------------------- checks

def _bot_state(sig, snap, state, cfg, sc, broker, ctx, actions, key, allow_key):
    ks = state.global_.kill_switch
    if ks.active:
        return CheckResult("bot_state", False, f"kill-switch активен: {ks.reason}", code="kill_switch")
    if state.global_.paused:
        return CheckResult("bot_state", False, "бот на паузе", code="paused")
    if snap.soft_pause:
        return CheckResult("bot_state", False, f"мягкая пауза: {snap.soft_pause}", code="soft_pause")
    if not sc.enabled:
        return CheckResult("bot_state", False, "символ выключен в конфиге", code="disabled")
    if sig.signal not in (Signal.BUY, Signal.SELL) or sig.bar_time is None or sig.candle is None:
        return CheckResult("bot_state", False, "нет сигнала", code="no_signal")
    return CheckResult("bot_state", True)


def _terminal_session(sig, snap, state, cfg, sc, broker, ctx, actions, key, allow_key):
    t, a, spec = snap.terminal, snap.account, snap.spec
    name = "terminal_session"
    if not t.connected:
        return CheckResult(name, False, "терминал не подключён", code="disconnected")
    if not t.trade_allowed:
        return CheckResult(name, False, "алготорговля в терминале выключена", code="algo_off")
    if a is None or not a.trade_allowed or not a.trade_expert:
        return CheckResult(name, False, "торговля по счёту запрещена", code="account")
    if spec is None:
        return CheckResult(name, False, "symbol_info недоступен", code="no_symbol")
    if spec.trade_mode != C.SYMBOL_TRADE_MODE_FULL:
        return CheckResult(name, False, f"рынок закрыт/торговля ограничена (trade_mode={spec.trade_mode})",
                           code="market_closed")
    now = snap.server_now
    if now is None:
        return CheckResult(name, False, "нет тика — время сервера неизвестно", code="no_tick")
    mod = minute_of_day(now)
    vals = {"server_time_min": mod, "session": sc.session.text, "broker_open": snap.market_open}
    if not sc.session.contains(mod):
        return CheckResult(name, False, f"вне окна торговли {sc.session.text} (время сервера)", vals,
                           code="outside_window")
    if snap.market_open is False:
        note = f" ({snap.market_note})" if snap.market_note else ""
        return CheckResult(name, False, f"рынок закрыт по расписанию брокера{note}", vals, code="market_closed")
    ctx["day"] = server_day(now)
    return CheckResult(name, True, values=vals)


def _data_fresh(sig, snap, state, cfg, sc, broker, ctx, actions, key, allow_key):
    age = snap.tick.age_sec
    vals = {"tick_age_sec": age if age != float("inf") else None, "max": cfg.risk.tick_max_age_sec}
    if not age <= cfg.risk.tick_max_age_sec:
        return CheckResult("data_fresh", False,
                           "последний тик устарел или возраст неизвестен (рынок закрыт, праздник или нет связи)",
                           vals, code="stale_tick")
    return CheckResult("data_fresh", True, values=vals)


def _spread(sig, snap, state, cfg, sc, broker, ctx, actions, key, allow_key):
    if state.is_spread_blocked(snap.symbol, ctx["day"]):
        return CheckResult("spread", False, "символ заблокирован по спреду до следующего дня", code="spread_blocked")
    sp = spread_points(snap)
    vals = {"spread_points": sp, "max_spread_points": sc.max_spread_points}
    if sp is None or sp > sc.max_spread_points:
        return CheckResult("spread", False, f"спред {sp} п. > {sc.max_spread_points} п.", vals, code="spread")
    return CheckResult("spread", True, values=vals)


def _limits(sig, snap, state, cfg, sc, broker, ctx, actions, key, allow_key):
    r = cfg.risk
    total = len(snap.positions)
    on_symbol = sum(1 for p in snap.positions if p.symbol == sc.broker_symbol)
    broker_to_name = {s.broker_symbol: n for n, s in cfg.symbols.items()}
    # Сделки за день: источник — история терминала, state — кэш (берём большее,
    # чтобы не превысить лимит ни при потере state, ни при задержке истории).
    trades_total = max(state.global_.trades_today, snap.trades_today())
    trades_sym = max(state.sym(snap.symbol).trades_today, snap.trades_today(sc.broker_symbol))
    vals = {"open_total": total, "open_symbol": on_symbol,
            "trades_today": trades_total, "symbol_trades_today": trades_sym,
            "trades_today_terminal": snap.trades_today(), "trades_today_state": state.global_.trades_today}
    if total >= r.max_open_positions:
        return CheckResult("limits", False, f"открыто позиций {total} >= {r.max_open_positions}", vals,
                           code="max_positions")
    if on_symbol >= r.max_positions_per_symbol:
        return CheckResult("limits", False, f"по символу открыто {on_symbol} >= {r.max_positions_per_symbol}",
                           vals, code="max_symbol_positions")
    for g in cfg.groups_of(snap.symbol):
        n = sum(1 for p in snap.positions if broker_to_name.get(p.symbol) in g.symbols)
        vals[f"group_{g.name}"] = n
        if n >= g.max_positions:
            return CheckResult("limits", False, f"группа {g.name}: открыто {n} >= {g.max_positions}", vals,
                               code="correlation_group")
    if trades_total >= r.max_trades_per_day:
        return CheckResult("limits", False, f"сделок за день {trades_total} >= {r.max_trades_per_day}", vals,
                           code="max_trades_day")
    if trades_sym >= sc.max_trades_per_day:
        return CheckResult("limits", False, f"сделок по символу за день {trades_sym} >= {sc.max_trades_per_day}",
                           vals, code="max_symbol_trades_day")
    cooldown = reentry.blocked(state, cfg, snap.symbol, snap.server_now)   # пауза после стопа по символу
    if cooldown is not None:
        return CheckResult("limits", False, cooldown, vals, code="reentry_cooldown")
    return CheckResult("limits", True, values=vals)


def _daily_loss(sig, snap, state, cfg, sc, broker, ctx, actions, key, allow_key):
    limit = cfg.risk.daily_loss_limit_usd
    day_pnl = snap.realized_pnl_today + snap.floating_pnl
    vals = {"realized": round(snap.realized_pnl_today, 2), "floating": round(snap.floating_pnl, 2),
            "day_pnl": round(day_pnl, 2), "limit": limit}
    if state.is_daily_loss_blocked(ctx["day"]):
        return CheckResult("daily_loss", False, "новые входы заблокированы до следующего дня (дневной убыток)",
                           vals, code="daily_loss")
    if day_pnl <= -limit + EPS:
        actions.append(ACTION_BLOCK_DAY_LOSS)
        return CheckResult("daily_loss", False, f"дневной убыток {day_pnl:.2f} достиг лимита {limit:.2f}", vals,
                           code="daily_loss")
    return CheckResult("daily_loss", True, values=vals)


def _sizing(sig, snap, state, cfg, sc, broker, ctx, actions, key, allow_key):
    spec, tick, candle = snap.spec, snap.tick, sig.candle
    buffer = sc.sl_buffer_points * spec.point
    if sig.signal is Signal.BUY:
        entry = tick.ask
        sl = round_price(candle.low - buffer, spec.tick_size, spec.digits, "down")
        if sl >= entry:
            return CheckResult("sizing", False, f"цена {entry} уже ниже SL {sl}", code="price_beyond_sl")
        tp = round_price(entry + cfg.strategy.rr * (entry - sl), spec.tick_size, spec.digits, "nearest")
    else:
        entry = tick.bid
        sl = round_price(candle.high + buffer, spec.tick_size, spec.digits, "up")
        if sl <= entry:
            return CheckResult("sizing", False, f"цена {entry} уже выше SL {sl}", code="price_beyond_sl")
        tp = round_price(entry - cfg.strategy.rr * (sl - entry), spec.tick_size, spec.digits, "nearest")
    sz: SizingResult = size_position(spec, sig.signal, entry, sl, cfg.risk.risk_usd, cfg.risk.risk_usd_max,
                                     cfg.account_currency, broker.calc_profit)
    ctx["sizing"] = sz
    vals = {"entry": entry, "sl": sl, "tp": tp, "volume": sz.volume, "risk_usd": round(sz.risk_usd, 2),
            "loss_per_lot": round(sz.loss_per_lot, 4), "method": sz.method}
    if not sz.ok:
        return CheckResult("sizing", False, sz.reason, vals, code=sz.code or "sizing")
    ctx["plan"] = OrderPlan(
        symbol=snap.symbol, broker_symbol=sc.broker_symbol, direction=sig.signal, volume=sz.volume,
        price=entry, sl=sl, tp=tp, deviation=sc.deviation_points, magic=cfg.runtime.magic, key=key,
        filling=C.filling_for(spec.filling_mode), risk_usd=sz.risk_usd,
    )
    return CheckResult("sizing", True, values=vals)


def _daily_budget(sig, snap, state, cfg, sc, broker, ctx, actions, key, allow_key):
    limit = cfg.risk.daily_loss_limit_usd
    loss_today = max(0.0, -snap.realized_pnl_today)
    unknown = [p.ticket for p in snap.positions if p.risk_usd is None]
    if unknown:
        return CheckResult("daily_budget", False, f"риск открытых позиций неизвестен (нет SL?): {unknown}",
                           code="daily_budget")
    open_risk = sum(p.risk_usd for p in snap.positions)
    new_risk = ctx["sizing"].risk_usd
    total = loss_today + open_risk + new_risk
    vals = {"loss_today": round(loss_today, 2), "open_risk": round(open_risk, 2),
            "new_risk": round(new_risk, 2), "total": round(total, 2), "limit": limit}
    if total > limit + EPS:
        return CheckResult("daily_budget", False, f"худший случай дня {total:.2f} > {limit:.2f}", vals,
                           code="daily_budget")
    return CheckResult("daily_budget", True, values=vals)


def _stops(sig, snap, state, cfg, sc, broker, ctx, actions, key, allow_key):
    plan: OrderPlan = ctx["plan"]
    spec, tick = snap.spec, snap.tick
    if plan.sl <= 0 or plan.tp <= 0:
        return CheckResult("stops", False, "SL и TP обязательны", code="stops")
    min_dist = spec.stops_level * spec.point
    vals = {"sl": plan.sl, "tp": plan.tp, "stops_level_points": spec.stops_level,
            "bid": tick.bid, "ask": tick.ask}
    if plan.direction is Signal.BUY:
        ok = plan.sl < tick.bid and plan.tp > tick.bid and \
            tick.bid - plan.sl >= min_dist - EPS and plan.tp - tick.bid >= min_dist - EPS
    else:
        ok = plan.sl > tick.ask and plan.tp < tick.ask and \
            plan.sl - tick.ask >= min_dist - EPS and tick.ask - plan.tp >= min_dist - EPS
    if not ok:
        return CheckResult("stops", False, "SL/TP на неверной стороне или ближе stops level", vals, code="stops")
    return CheckResult("stops", True, values=vals)


def _margin(sig, snap, state, cfg, sc, broker, ctx, actions, key, allow_key):
    plan: OrderPlan = ctx["plan"]
    m = broker.calc_margin(plan.direction, plan.broker_symbol, plan.volume, plan.price)
    if m is None:
        return CheckResult("margin", False, f"order_calc_margin вернул None: {broker.last_error()}", code="margin")
    need = m * (1 + cfg.risk.margin_buffer_pct / 100.0)
    free = snap.account.margin_free
    vals = {"margin": round(m, 2), "need_with_buffer": round(need, 2), "margin_free": round(free, 2)}
    if need > free + EPS:
        return CheckResult("margin", False, f"нужно {need:.2f} с запасом, свободно {free:.2f}", vals, code="margin")
    return CheckResult("margin", True, values=vals)


def _order_check(sig, snap, state, cfg, sc, broker, ctx, actions, key, allow_key):
    plan: OrderPlan = ctx["plan"]
    req = plan.to_request(C.TRADE_ACTION_DEAL, C.ORDER_TYPE_BUY, C.ORDER_TYPE_SELL, C.ORDER_TIME_GTC)
    r = broker.order_check(req)
    vals = {"retcode": r.retcode, "comment": r.comment}
    if r.retcode not in C.ORDER_CHECK_OK:
        if r.retcode == C.TRADE_RETCODE_MARKET_CLOSED:
            return CheckResult("order_check", False, f"рынок закрыт (order_check {r.retcode} {r.comment})", vals,
                               code="market_closed")
        return CheckResult("order_check", False, f"order_check: {r.retcode} {r.comment}", vals, code="order_check")
    return CheckResult("order_check", True, values=vals)


def _idempotency(sig, snap, state, cfg, sc, broker, ctx, actions, key, allow_key):
    if key in snap.terminal_keys:
        return CheckResult("idempotency", False, f"ордер с ключом {key} уже есть в терминале", code="duplicate")
    if state.has_key(snap.symbol, key) and key != allow_key:
        return CheckResult("idempotency", False, f"ключ {key} уже использован", code="duplicate")
    # Доп. сверка (если брокер затёр comment, а state потерян): вход по тому же символу и
    # направлению, открытый после закрытия сигнальной свечи, считается этим же сигналом.
    bar_close = int(sig.bar_time) + TF_SECONDS.get(sc.timeframe, 0)
    entries = list(snap.entries_today) + [(p.symbol, p.direction.value, p.time) for p in snap.positions]
    for sym, direction, t in entries:
        if sym == sc.broker_symbol and direction == sig.signal.value and t >= bar_close:
            return CheckResult("idempotency", False,
                               f"уже есть вход {direction} по {sym} после закрытия сигнальной свечи", code="duplicate")
    return CheckResult("idempotency", True, values={"key": key})


_CHECKS = {
    "bot_state": _bot_state,
    "terminal_session": _terminal_session,
    "data_fresh": _data_fresh,
    "spread": _spread,
    "limits": _limits,
    "daily_loss": _daily_loss,
    "sizing": _sizing,
    "daily_budget": _daily_budget,
    "stops": _stops,
    "margin": _margin,
    "order_check": _order_check,
    "idempotency": _idempotency,
}


# ---------------------------------------------------------------- state updates (вызывает main)

def apply_actions(decision: RiskDecision, state: BotState, day: str) -> None:
    """Применяет действия, которые Risk Engine вернул в решении."""
    if ACTION_BLOCK_DAY_LOSS in decision.actions:
        state.global_.daily_loss_blocked_day = day


def block_symbol_for_spread(state: BotState, symbol: str, day: str) -> bool:
    """Запрет новых входов по символу до следующего дня. True, если блок новый."""
    s = state.sym(symbol)
    if s.spread_blocked_day == day:
        return False
    s.spread_blocked_day = day
    return True


def update_stop_streak(deals: List[DealInfo], state: BotState) -> List[DealInfo]:
    """Обрабатывает новые сделки бота (ticket > last_deal_ticket).

    Закрывающая сделка с причиной SL увеличивает серию стопов, любое другое
    закрытие обнуляет её. Возвращает закрывающие сделки для уведомлений.
    """
    closed: List[DealInfo] = []
    for d in sorted(deals, key=lambda x: x.ticket):
        if d.ticket <= state.global_.last_deal_ticket:
            continue
        state.global_.last_deal_ticket = d.ticket
        if d.entry in (C.DEAL_ENTRY_OUT, C.DEAL_ENTRY_OUT_BY, C.DEAL_ENTRY_INOUT):
            closed.append(d)
            if d.reason == C.DEAL_REASON_SL:
                state.global_.consecutive_sl += 1
            else:
                state.global_.consecutive_sl = 0
    return closed


def stop_streak_exceeded(state: BotState, cfg: Config) -> bool:
    return state.global_.consecutive_sl >= cfg.kill_switch.max_consecutive_sl
