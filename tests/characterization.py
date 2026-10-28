"""Характеризационный прогон: один и тот же сценарий «сигнал → Risk Engine → ордер → сверка».

Запускается и на текущем коде, и на копии проекта ДО правок:

    python -B tests/characterization.py --root <папка проекта> --out result.json

Результат — JSON с тем, что должно совпасть побайтно:
- порядок и аргументы ВСЕХ вызовов шлюза (FakeGateway), их число;
- параметры order_check и order_send;
- решения Risk Engine со всеми проверками;
- итоговый state.json;
- тексты Telegram (format_message с фиксированным временем);
- записи logs/bot.jsonl без меток времени и без записей type="execution"
  (новый тип записи из bot/execution_log.py — единственное разрешённое отличие).

Файл не начинается с test_, pytest его как тест не собирает; его вызывает
tests/test_execution_log.py и сравнивает с эталоном tests/data/characterization_baseline.json.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from dataclasses import replace
from datetime import timezone
from typing import Any, Dict, List

FIXED_WHEN = "2026-10-19 10:00:00 сервер (ПК 10:00:00)"
VOLATILE = ("ts", "server_time", "pc_time", "utc_now")   # метки реального времени


def _setup_path(root: str) -> None:
    for p in (os.path.join(root, "tests"), root):
        if p in sys.path:
            sys.path.remove(p)
        sys.path.insert(0, p)


class RecordingGateway:
    """Прокси над FakeGateway: пишет каждый вызов метода (имя + аргументы)."""

    def __init__(self, inner):
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "calls", [])

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr
        calls = self.calls

        def wrapper(*a, **k):
            calls.append([name, repr(a), repr(sorted(k.items()))])
            return attr(*a, **k)
        return wrapper

    def __setattr__(self, name, value):
        setattr(self._inner, name, value)


class RecNotifier:
    def __init__(self):
        self.events: List[Any] = []

    def notify(self, event, payload, throttle_key=None, telegram=True):
        self.events.append((event, payload, throttle_key, telegram))


def _jsonable(x):
    return json.loads(json.dumps(x, ensure_ascii=False, default=repr))


def _scenario(name: str, tmp: str, tweak) -> Dict[str, Any]:
    from builders import eurusd_buy_series
    from fakes import BAR_TIME, UTC_NOW, FakeGateway, make_cfg
    from bot import timefmt
    from bot.logger import JsonLogger
    from bot.main import Bot
    from bot.notifier import format_message
    from bot.state import StateStore

    d = os.path.join(tmp, name)

    def m(raw):
        raw["runtime"]["state_file"] = os.path.join(d, "state", "state.json")
        raw["runtime"]["log_file"] = os.path.join(d, "logs", "bot.jsonl")
    cfg = make_cfg(m)
    inner = FakeGateway()
    inner.candles["EURUSD"] = eurusd_buy_series(BAR_TIME)
    tweak(inner)
    gw = RecordingGateway(inner)
    store = StateStore(cfg.runtime.state_file)
    log = JsonLogger(cfg.runtime.log_file)
    n = RecNotifier()
    t = [0.0]
    bot = Bot(cfg, gw, store, log, n, sleep=lambda s: None, clock=lambda: t[0],
              executor_sleep=lambda s: None, utc_clock=lambda: UTC_NOW + t[0])
    timefmt.configure(label="ПК", pc_tz=timezone.utc)     # детерминированное «время ПК»
    bot.start()
    results = [bot.run_cycle()]
    t[0] = 1.0
    results.append(bot.run_cycle())                      # та же свеча — повторно не обрабатывается
    try:                                                 # в коде ДО правки модуля нет
        from bot import execution_log
        execution_log.flush(5.0)
    except ImportError:
        pass
    timefmt.configure(label="ПК", pc_tz=None)

    state = json.load(open(cfg.runtime.state_file, encoding="utf-8"))
    state.get("global", {}).get("kill_switch", {}).pop("at", None)
    logs = []
    for line in open(cfg.runtime.log_file, encoding="utf-8"):
        r = json.loads(line)
        if r.get("type") == "execution":
            continue
        for k in VOLATILE:
            r.pop(k, None)
        logs.append(r)
    return _jsonable({
        "cycle_results": results,
        "gateway_calls": gw.calls,
        "gateway_call_count": len(gw.calls),
        "order_check_requests": inner.checked,
        "order_send_requests": inner.sent,
        "risk_decisions": [r for r in logs if r.get("type") == "risk_decision"],
        "state": state,
        "telegram_texts": [format_message(e, p, cfg.mode, when=FIXED_WHEN) for e, p, _, tg in n.events if tg],
        "notify_events": [[e, p, k, tg] for e, p, k, tg in n.events],
        "log_records": logs,
    })


def _tweaks():
    from fakes import position
    from bot import mt5const as C
    from bot.types import BrokerResult

    def happy(g):
        pass

    def requote_then_fill(g):
        g.send_queue = [BrokerResult(C.TRADE_RETCODE_REQUOTE, "Requote")]

    def partial(g):
        g.position_tweak = lambda p: replace(p, volume=0.01)

    def unclear_found(g):
        def timeout_but_filled(req):
            g.pos.append(position("EURUSD", volume=req["volume"], price_open=req["price"], sl=req["sl"],
                                  tp=req["tp"], comment=req["comment"], ticket=777))
            return BrokerResult(10012, "Request timeout")
        g.send_queue = [timeout_but_filled]

    def slipped_fill(g):
        # исполнение на 3 п. хуже: и в ответе order_send, и в позиции
        orig = g.order_send
        g.order_send = lambda req: replace(orig(req), price=round(req["price"] + 0.00003, 5))
        g.position_tweak = lambda p: replace(p, price_open=round(p.price_open + 0.00003, 5))

    def mismatch_kill(g):
        g.position_tweak = lambda p: replace(p, volume=0.05)

    def broker_reject(g):
        g.send_queue = [BrokerResult(C.TRADE_RETCODE_NO_MONEY, "No money")]

    return {"happy": happy, "requote_then_fill": requote_then_fill, "partial": partial,
            "unclear_found": unclear_found, "slipped_fill": slipped_fill,
            "mismatch_kill": mismatch_kill, "broker_reject": broker_reject}


def run_all(root: str) -> Dict[str, Any]:
    _setup_path(root)
    out = {}
    with tempfile.TemporaryDirectory() as tmp:
        for name, tweak in _tweaks().items():
            out[name] = _scenario(name, tmp, tweak)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    data = run_all(os.path.abspath(args.root))
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
