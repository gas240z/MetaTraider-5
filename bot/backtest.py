"""Бэктест по каждому символу отдельно.

Используются те же signal_engine (сигнал) и функции Risk Engine/sizing
(SL/TP, лот), что и в живой торговле.

Модель:
- сигнал на закрытой свече i, вход по open свечи i+1 (BUY по ask = open + спред
  бара, SELL по bid = open);
- фильтры: сессия символа на момент входа, спред бара <= max_spread_points,
  одна позиция на символ, лимит сделок в день на символ, дневной убыток и
  бюджет дня (только по этому символу);
- выход: SL/TP по high/low следующих баров (BUY закрывается по bid, SELL по
  ask = цена + спред). Если в одном баре задеты оба уровня — засчитывается SL.
  Гэп через SL — выход по open бара (хуже SL);
- позиция, открытая в конце истории, закрывается по последнему close.

Ограничения: общие лимиты на все символы и группы корреляции не моделируются
(прогоны независимы); tick_value и курсы для order_calc_profit — текущие,
поэтому сумма в $ для символов не в USD приблизительна, результат в R точен;
проскальзывание и комиссии не учитываются.

Запуск: python -m bot.backtest [--config config/config.yaml] [--bars 5000] [--symbols EURUSD,GBPUSD]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .config import Config, SymbolCfg
from .mt5_gateway import minute_of_day, server_day
from .risk_engine import round_price
from .signal_engine import evaluate, min_bars
from .sizing import CalcProfit, loss_per_lot, size_position
from .types import Candle, Signal, SymbolSpec


@dataclass
class Trade:
    symbol: str
    direction: str
    signal_bar: int
    entry_time: int
    entry: float
    sl: float
    tp: float
    volume: float
    risk_usd: float
    exit_time: int = 0
    exit: float = 0.0
    result: str = ""          # SL | TP | END
    pnl_usd: float = 0.0
    r: float = 0.0
    rsi: float = 0.0


@dataclass
class Summary:
    symbol: str
    bars: int
    signals: int = 0
    trades: int = 0
    wins: int = 0
    losses: int = 0
    winrate: float = 0.0
    net_usd: float = 0.0
    net_r: float = 0.0
    avg_r: float = 0.0
    profit_factor: Optional[float] = None
    max_drawdown_usd: float = 0.0
    max_consecutive_losses: int = 0
    skipped: Dict[str, int] = field(default_factory=dict)
    period: str = ""


def pnl_usd(spec: SymbolSpec, direction: Signal, volume: float, entry: float, exit_: float,
            account_currency: str, calc_profit: CalcProfit) -> float:
    if entry == exit_:
        return 0.0
    loss, _, _ = loss_per_lot(spec, direction, entry, exit_, account_currency, calc_profit)
    if loss is None:
        return 0.0
    favourable = (exit_ > entry) if direction is Signal.BUY else (exit_ < entry)
    return (1 if favourable else -1) * loss * volume


def _skip(s: Summary, reason: str) -> None:
    s.skipped[reason] = s.skipped.get(reason, 0) + 1


def simulate(rates: Sequence[Tuple[Candle, int]], name: str, sc: SymbolCfg, cfg: Config,
             spec: SymbolSpec, calc_profit: CalcProfit) -> Tuple[Summary, List[Trade]]:
    candles = [c for c, _ in rates]
    spreads = [sp for _, sp in rates]
    params = cfg.signal_params(name, spec.point)
    hist = cfg.strategy.history_bars
    summary = Summary(symbol=name, bars=len(candles))
    if candles:
        f = lambda t: datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
        summary.period = f"{f(candles[0].time)} — {f(candles[-1].time)}"
    trades: List[Trade] = []
    open_trade: Optional[Trade] = None
    day_trades: Dict[str, int] = {}
    day_realized: Dict[str, float] = {}

    def close(t: Trade, time_: int, price: float, result: str) -> None:
        t.exit_time, t.exit, t.result = time_, price, result
        t.pnl_usd = pnl_usd(spec, Signal(t.direction), t.volume, t.entry, price, cfg.account_currency, calc_profit)
        t.r = t.pnl_usd / t.risk_usd if t.risk_usd else 0.0
        d = server_day(time_)
        day_realized[d] = day_realized.get(d, 0.0) + t.pnl_usd
        trades.append(t)

    start = min_bars(params) - 1
    for i in range(len(candles)):
        bar = candles[i]
        sp_price = spreads[i] * spec.point

        # 1) сопровождение открытой позиции на баре i
        if open_trade is not None and bar.time >= open_trade.entry_time:
            t = open_trade
            if t.direction == "BUY":
                if bar.open <= t.sl:
                    close(t, bar.time, bar.open, "SL")
                elif bar.low <= t.sl:
                    close(t, bar.time, t.sl, "SL")
                elif bar.high >= t.tp:
                    close(t, bar.time, t.tp, "TP")
            else:
                if bar.open + sp_price >= t.sl:
                    close(t, bar.time, bar.open + sp_price, "SL")
                elif bar.high + sp_price >= t.sl:
                    close(t, bar.time, t.sl, "SL")
                elif bar.low + sp_price <= t.tp:
                    close(t, bar.time, t.tp, "TP")
            if t.result:
                open_trade = None

        # 2) сигнал на закрытой свече i -> вход на open i+1
        if i < start or i + 1 >= len(candles):
            continue
        sig = evaluate(candles[max(0, i - hist + 1): i + 1], params)
        if sig.signal is Signal.NONE:
            continue
        summary.signals += 1
        nxt = candles[i + 1]
        nxt_spread = spreads[i + 1]
        day = server_day(nxt.time)
        if open_trade is not None:
            _skip(summary, "позиция уже открыта"); continue
        if not sc.session.contains(minute_of_day(nxt.time)):
            _skip(summary, "вне сессии"); continue
        if nxt_spread > sc.max_spread_points:
            _skip(summary, "спред"); continue
        if day_trades.get(day, 0) >= min(sc.max_trades_per_day, cfg.risk.max_trades_per_day):
            _skip(summary, "лимит сделок за день"); continue
        realized = day_realized.get(day, 0.0)
        if realized <= -cfg.risk.daily_loss_limit_usd + 1e-9:
            _skip(summary, "дневной убыток"); continue

        buffer = sc.sl_buffer_points * spec.point
        if sig.signal is Signal.BUY:
            entry = nxt.open + nxt_spread * spec.point
            sl = round_price(sig.candle.low - buffer, spec.tick_size, spec.digits, "down")
            if sl >= entry:
                _skip(summary, "цена за SL"); continue
            tp = round_price(entry + cfg.strategy.rr * (entry - sl), spec.tick_size, spec.digits, "nearest")
        else:
            entry = nxt.open
            sl = round_price(sig.candle.high + buffer, spec.tick_size, spec.digits, "up")
            if sl <= entry:
                _skip(summary, "цена за SL"); continue
            tp = round_price(entry - cfg.strategy.rr * (sl - entry), spec.tick_size, spec.digits, "nearest")
        sz = size_position(spec, sig.signal, entry, sl, cfg.risk.risk_usd, cfg.risk.risk_usd_max,
                           cfg.account_currency, calc_profit)
        if not sz.ok:
            _skip(summary, "sizing"); continue
        if max(0.0, -realized) + sz.risk_usd > cfg.risk.daily_loss_limit_usd + 1e-9:
            _skip(summary, "бюджет дня"); continue
        day_trades[day] = day_trades.get(day, 0) + 1
        open_trade = Trade(name, sig.signal.value, bar.time, nxt.time, entry, sl, tp, sz.volume,
                           sz.risk_usd, rsi=round(sig.rsi or 0.0, 2))

    if open_trade is not None and candles:
        close(open_trade, candles[-1].time, candles[-1].close, "END")

    _fill_summary(summary, trades)
    return summary, trades


def _fill_summary(s: Summary, trades: List[Trade]) -> None:
    s.trades = len(trades)
    s.wins = sum(1 for t in trades if t.pnl_usd > 0)
    s.losses = s.trades - s.wins
    s.winrate = round(100.0 * s.wins / s.trades, 1) if s.trades else 0.0
    s.net_usd = round(sum(t.pnl_usd for t in trades), 2)
    s.net_r = round(sum(t.r for t in trades), 2)
    s.avg_r = round(s.net_r / s.trades, 3) if s.trades else 0.0
    gross_win = sum(t.pnl_usd for t in trades if t.pnl_usd > 0)
    gross_loss = -sum(t.pnl_usd for t in trades if t.pnl_usd < 0)
    s.profit_factor = round(gross_win / gross_loss, 2) if gross_loss > 0 else None
    equity = peak = dd = 0.0
    streak = best = 0
    for t in trades:
        equity += t.pnl_usd
        peak = max(peak, equity)
        dd = max(dd, peak - equity)
        streak = streak + 1 if t.pnl_usd <= 0 else 0
        best = max(best, streak)
    s.max_drawdown_usd = round(dd, 2)
    s.max_consecutive_losses = best


def format_summary_table(summaries: List[Summary]) -> str:
    from .tables import table
    rows = []
    for s in summaries:
        rows.append([s.symbol, s.bars, s.signals, s.trades, s.wins, s.losses, f"{s.winrate:.1f}%",
                     f"{s.net_usd:.2f}", f"{s.net_r:.2f}", "—" if s.profit_factor is None else f"{s.profit_factor:.2f}",
                     f"{s.max_drawdown_usd:.2f}", s.max_consecutive_losses])
    out = table(["Символ", "Баров", "Сигн.", "Сделок", "Win", "Loss", "Winrate", "Net $", "Net R", "PF",
                 "MaxDD $", "Макс. серия убытков"], rows)
    extra = []
    for s in summaries:
        extra.append(f"{s.symbol}: период {s.period or '—'}; пропущено: "
                     + (", ".join(f"{k} {v}" for k, v in sorted(s.skipped.items())) or "нет"))
    return out + "\n" + "\n".join(extra)


def main(argv: Optional[List[str]] = None) -> int:  # pragma: no cover - нужен терминал
    from .config import load_config, load_env_file
    from .main import check_python
    from .mt5_gateway import MT5Gateway
    check_python()
    ap = argparse.ArgumentParser(prog="python -m bot.backtest")
    ap.add_argument("--config", default="config/config.yaml")
    ap.add_argument("--bars", type=int, default=5000)
    ap.add_argument("--symbols", default="", help="через запятую; по умолчанию все enabled")
    ap.add_argument("--out", default="reports")
    args = ap.parse_args(argv)
    load_env_file(".env")
    cfg = load_config(args.config)
    names = [s.strip() for s in args.symbols.split(",") if s.strip()] or list(cfg.enabled_symbols())
    gw = MT5Gateway()
    if not gw.connect():
        print(f"mt5.initialize: {gw.last_error()}")
        return 1
    try:
        summaries, all_trades = [], {}
        for name in names:
            if name not in cfg.symbols:
                print(f"{name}: нет в config — пропущен")
                continue
            sc = cfg.symbols[name]
            spec = gw.symbol_spec(name, sc.broker_symbol)
            if spec is None:
                print(f"{name}: символ {sc.broker_symbol} не найден у брокера — пропущен")
                continue
            rates = gw.closed_rates(sc.broker_symbol, sc.timeframe, args.bars)
            s, trades = simulate(rates, name, sc, cfg, spec, gw.calc_profit)
            summaries.append(s)
            all_trades[name] = [asdict(t) for t in trades]
        print(format_summary_table(summaries))
        os.makedirs(args.out, exist_ok=True)
        path = os.path.join(args.out, f"backtest_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"summaries": [asdict(s) for s in summaries], "trades": all_trades}, f,
                      ensure_ascii=False, indent=2)
        print(f"\nОтчёт со всеми сделками: {path}")
        print("Результаты бэктеста не гарантируют будущей доходности.")
        return 0
    finally:
        gw.shutdown()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
