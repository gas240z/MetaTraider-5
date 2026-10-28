"""Качество исполнения: проскальзывание, спред на входе, задержка, фактический риск.

Модуль ТОЛЬКО ДОБАВЛЯЕТ данные и ничего не меняет в торговле:

- вызывается из main.Bot._process_symbol ПОСЛЕ Executor.execute (т.е. после сверки
  позиции и после алерта), внутри try/except;
- record_execution() не обращается к терминалу и не ждёт диск: копирует уже
  имеющиеся в памяти значения и ставит задачу в очередь фонового потока;
- расчёт и запись идут в фоновом потоке; любой сбой только пишется в лог
  событием execution_log_failed — торговлю, сверку, kill-switch и алерты не затрагивает;
- результат: запись type="execution" в logs/bot.jsonl и строка в reports/execution.jsonl.

Источники значений (всё уже есть в коде, новых вызовов терминала нет):
- ожидаемая цена — plan.price (по ней считались лот и order_check);
- фактическая цена — BrokerResult.price из order_send, иначе price_open позиции из сверки;
- спред на входе — значение проверки «spread» в решении Risk Engine, по которому ушёл ордер;
- время начала/конца order_send — метки уже существующих записей order_send / order_result
  в logs/bot.jsonl (часы ПК, мс); время сервера = UTC + смещение сервера;
- задержка — от закрытия сигнальной свечи до order_result; если записей нет —
  по времени открытия позиции (точность 1 с);
- фактический риск — sizing.loss_per_lot по фактической цене входа и SL позиции × фактический
  объём. Для символов, где валюта прибыли не равна валюте счёта, для этого нужен
  order_calc_profit (обращение к терминалу) — такой расчёт не делается, пишется «нет данных».
"""
from __future__ import annotations

import atexit
import json
import os
import queue
import statistics
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from . import timefmt
from .config import TF_SECONDS
from .sizing import loss_per_lot
from .types import Signal

VERSION = 1
FILE_NAME = "execution.jsonl"
LOG_TAIL_BYTES = 2_000_000
NO_DATA = "нет данных"

_queue: "queue.Queue" = queue.Queue(maxsize=1000)
_worker: Optional[threading.Thread] = None
_worker_lock = threading.Lock()
_file_lock = threading.Lock()


# ======================================================================
# запись
# ======================================================================

def reports_path(log_file: str) -> str:
    """reports/execution.jsonl рядом с папкой логов (logs/bot.jsonl -> reports/execution.jsonl)."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(log_file)))
    return os.path.join(root, "reports", FILE_NAME)


def log_failure(log, exc: BaseException) -> None:
    """Сбой записи/расчёта — только запись в лог. Никогда не бросает исключений."""
    try:
        log.log("event", level="WARNING", event="execution_log_failed",
                error=f"{type(exc).__name__}: {exc}")
    except Exception:
        pass


def record_execution(log, cfg, sig, res, snap) -> None:
    """Неблокирующая постановка в очередь. Только для открытых позиций; никогда не бросает."""
    try:
        status = str(getattr(res, "status", ""))
        if not status.startswith("opened") or res.plan is None or res.position is None:
            return
        job = {
            "log": log, "cfg": cfg, "plan": res.plan, "position": res.position, "broker": res.broker,
            "status": status, "attempts": res.attempts,
            "decision": res.decisions[-1] if res.decisions else None,
            "bar_time": sig.bar_time, "spec": snap.spec if snap is not None else None,
            "offset_min": timefmt.offset(), "recorded_utc": time.time(),
        }
        _ensure_worker()
        _queue.put_nowait(job)
    except Exception as e:
        log_failure(log, e)


def flush(timeout: float = 5.0) -> bool:
    """Дождаться записи всех поставленных задач (для тестов и при выходе)."""
    deadline = time.monotonic() + timeout
    while _queue.unfinished_tasks and time.monotonic() < deadline:
        time.sleep(0.005)
    return not _queue.unfinished_tasks


def _ensure_worker() -> None:
    global _worker
    if _worker is not None and _worker.is_alive():
        return
    with _worker_lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_run, name="execution-log", daemon=True)
            _worker.start()
            atexit.register(flush, 2.0)


def _run() -> None:
    while True:
        job = _queue.get()
        try:
            process(job)
        except Exception as e:  # pragma: no cover - process сам ловит всё
            log_failure(job.get("log"), e)
        finally:
            _queue.task_done()


def process(job: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Расчёт и запись одной сделки. Сбой — только в лог."""
    log = job["log"]
    try:
        rec = compute(job, _send_times(getattr(log, "path", None), job))
    except Exception as e:
        log_failure(log, e)
        return None
    try:
        log.log("execution", **rec)
    except Exception as e:
        log_failure(log, e)
    try:
        path = reports_path(job["cfg"].runtime.log_file)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        line = json.dumps(rec, ensure_ascii=False)
        with _file_lock:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception as e:
        log_failure(log, e)
    return rec


# ======================================================================
# расчёт
# ======================================================================

def _no_terminal(*_a, **_k):
    """Вместо order_calc_profit: новых обращений к терминалу модуль не делает."""
    return None


def _iso_ms(utc_ms: Optional[int], offset_min: Optional[int]) -> Optional[str]:
    if utc_ms is None or offset_min is None:
        return None
    dt = datetime.fromtimestamp((utc_ms + offset_min * 60_000) / 1000.0, tz=timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S.") + f"{dt.microsecond // 1000:03d}"


def _server_str(server_ts: Optional[int]) -> Optional[str]:
    if server_ts is None:
        return None
    return datetime.fromtimestamp(int(server_ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _spread_from_decision(decision) -> Optional[float]:
    if decision is None:
        return None
    for c in getattr(decision, "checks", ()) or ():
        if c.name == "spread" and c.values and c.values.get("spread_points") is not None:
            return c.values["spread_points"]
    return None


def _ts_ms(iso: str) -> Optional[int]:
    try:
        return int(round(datetime.fromisoformat(iso).timestamp() * 1000))
    except (TypeError, ValueError):
        return None


def _send_times(log_path: Optional[str], job: Dict[str, Any]) -> Tuple[Optional[int], Optional[int]]:
    """(UTC мс начала order_send, UTC мс конца) из уже существующих записей лога. Иначе (None, None)."""
    if not log_path:
        return None, None
    plan, attempt = job["plan"], job["attempts"]
    try:
        size = os.path.getsize(log_path)
        with open(log_path, "rb") as f:
            if size > LOG_TAIL_BYTES:
                f.seek(size - LOG_TAIL_BYTES)
                f.readline()
            raw = f.read().decode("utf-8", errors="replace")
    except OSError:
        return None, None
    start = end = None
    for line in raw.splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("type") != "order" or r.get("symbol") != plan.symbol or r.get("attempt") != attempt:
            continue
        if r.get("event") == "order_send" and (r.get("request") or {}).get("comment") == plan.key:
            start, end = _ts_ms(r.get("ts")), None
        elif r.get("event") == "order_result" and start is not None and end is None:
            end = _ts_ms(r.get("ts"))
    return start, end


def compute(job: Dict[str, Any], send_times: Tuple[Optional[int], Optional[int]] = (None, None)) -> Dict[str, Any]:
    cfg, plan, pos, br, spec = job["cfg"], job["plan"], job["position"], job["broker"], job["spec"]
    offset = job.get("offset_min")
    sc = cfg.symbols[plan.symbol]
    missing: List[str] = []
    buy = plan.direction is Signal.BUY
    sign = 1 if buy else -1

    close_server = job["bar_time"] + TF_SECONDS[sc.timeframe] if job.get("bar_time") is not None else None
    start_ms, end_ms = send_times
    if start_ms is None or end_ms is None:
        missing.append("время начала/конца order_send: нет записей order_send/order_result в логе")
    if offset is None:
        missing.append("смещение сервера от GMT неизвестно — время order_send во времени сервера не пересчитать")

    expected = plan.price
    if br is not None and getattr(br, "price", 0) and br.price > 0:
        fill, fill_source = br.price, "order_send"
    elif pos is not None and pos.price_open > 0:
        fill, fill_source = pos.price_open, "позиция (сверка)"
    else:
        fill, fill_source = None, None
        missing.append("фактическая цена исполнения")

    point = spec.point if spec is not None and spec.point > 0 else None
    if point is None:
        missing.append("point символа")
    slip = sl_dist = slip_pct = None
    if fill is not None and point is not None:
        slip = round((fill - expected) * sign / point, 1)
        sl_dist = round(abs(expected - plan.sl) / point, 1)
        slip_pct = round(slip / sl_dist * 100, 2) if sl_dist else None

    spread = _spread_from_decision(job.get("decision"))
    if spread is None:
        missing.append("спред на входе (нет проверки spread в решении)")

    actual_risk, risk_method = None, None
    if fill is not None and spec is not None and pos is not None:
        sl = pos.sl if pos.sl > 0 else plan.sl
        loss, risk_method, err = loss_per_lot(spec, plan.direction, fill, sl, cfg.account_currency, _no_terminal)
        if loss is not None:
            actual_risk = round(loss * pos.volume, 2)
        elif risk_method == "order_calc_profit":
            missing.append("фактический риск: валюта прибыли ≠ валюта счёта, нужен order_calc_profit "
                           "(новое обращение к терминалу запрещено)")
        else:
            missing.append(f"фактический риск: {err}")

    latency_ms, latency_source = None, None
    if close_server is not None and end_ms is not None and offset is not None:
        latency_ms = int(end_ms - (close_server - offset * 60) * 1000)
        latency_source = "order_result (часы ПК, мс)"
    elif close_server is not None and pos is not None and pos.time:
        latency_ms = int((pos.time - close_server) * 1000)
        latency_source = "время открытия позиции (точность 1 с)"
    else:
        missing.append("задержка")

    return {
        "version": VERSION,
        "recorded_utc": datetime.fromtimestamp(job.get("recorded_utc") or time.time(),
                                               tz=timezone.utc).isoformat(timespec="milliseconds"),
        "mode": cfg.mode,
        "symbol": plan.symbol, "broker_symbol": plan.broker_symbol, "direction": plan.direction.value,
        "ticket": pos.ticket if pos is not None else None, "key": plan.key,
        "status": job.get("status"), "attempts": job.get("attempts"),
        "signal_close_server": _server_str(close_server),
        "order_send_start_server": _iso_ms(start_ms, offset),
        "order_send_end_server": _iso_ms(end_ms, offset),
        "expected_price": expected, "fill_price": fill, "fill_source": fill_source,
        "point": point, "spread_points": spread,
        "slippage_points": slip, "sl_distance_points": sl_dist, "slippage_sl_pct": slip_pct,
        "deviation_points": plan.deviation,
        "planned_volume": plan.volume, "filled_volume": pos.volume if pos is not None else None,
        "planned_risk_usd": round(plan.risk_usd, 2), "actual_risk_usd": actual_risk, "risk_method": risk_method,
        "latency_ms": latency_ms, "latency_source": latency_source,
        "missing": missing,
    }


# ======================================================================
# чтение для report
# ======================================================================

def _read_jsonl(paths: Iterable[str]) -> List[Dict[str, Any]]:
    out = []
    for p in paths:
        try:
            with open(p, encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(r, dict):
                        out.append(r)
        except OSError:
            continue
    return out


def _utc(iso: Any) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(iso)).timestamp()
    except (TypeError, ValueError):
        return None


def _opened_counts(log_file: str, since: float) -> Dict[str, int]:
    """Открытые ботом сделки за период — из уже существующих записей event=execution."""
    paths = [f"{log_file}.{i}" for i in range(9, 0, -1)] + [log_file]
    counts: Dict[str, int] = {}
    for r in _read_jsonl(p for p in paths if os.path.exists(p)):
        if r.get("type") == "event" and r.get("event") == "execution" \
                and str(r.get("status", "")).startswith("opened"):
            ts = _utc(r.get("ts"))
            if ts is not None and ts >= since:
                counts[r.get("symbol")] = counts.get(r.get("symbol"), 0) + 1
    return counts


def _num(vals: List[Optional[float]]) -> List[float]:
    return [float(v) for v in vals if isinstance(v, (int, float))]


def _f(v: Optional[float], d: int = 1) -> str:
    return NO_DATA if v is None else f"{v:.{d}f}"


def summarize(records: List[Dict[str, Any]], opened: int) -> Dict[str, Any]:
    slips = _num([r.get("slippage_points") for r in records])
    dev_worse = [r for r in records if isinstance(r.get("slippage_points"), (int, float))
                 and isinstance(r.get("deviation_points"), (int, float))
                 and r["slippage_points"] > r["deviation_points"]]
    spreads = _num([r.get("spread_points") for r in records])
    lat = _num([r.get("latency_ms") for r in records])
    act = _num([r.get("actual_risk_usd") for r in records])
    plan = _num([r.get("planned_risk_usd") for r in records])
    return {
        "opened": max(opened, len(records)), "with_data": len(records),
        "slip_mean": statistics.mean(slips) if slips else None,
        "slip_median": statistics.median(slips) if slips else None,
        "slip_max": max(slips) if slips else None,
        "worse0_pct": (sum(1 for s in slips if s > 0) / len(slips) * 100) if slips else None,
        "worse_dev_pct": (len(dev_worse) / len(slips) * 100) if slips else None,
        "spread_mean": statistics.mean(spreads) if spreads else None,
        "lat_mean": statistics.mean(lat) if lat else None, "lat_max": max(lat) if lat else None,
        "act_mean": statistics.mean(act) if act else None, "act_max": max(act) if act else None,
        "plan_mean": statistics.mean(plan) if plan else None, "plan_max": max(plan) if plan else None,
    }


def _row(name: str, s: Dict[str, Any]) -> List[str]:
    pct = lambda v: NO_DATA if v is None else f"{v:.0f}%"
    pair = lambda a, b, d: NO_DATA if a is None else f"{_f(a, d)} / {_f(b, d)}"
    return [name, str(s["opened"]), str(s["with_data"]),
            NO_DATA if s["slip_mean"] is None else
            f"{_f(s['slip_mean'])} / {_f(s['slip_median'])} / {_f(s['slip_max'])}",
            pct(s["worse0_pct"]), pct(s["worse_dev_pct"]), _f(s["spread_mean"]),
            pair(s["lat_mean"], s["lat_max"], 0),
            pair(s["act_mean"], s["act_max"], 2), pair(s["plan_mean"], s["plan_max"], 2)]


def print_report(cfg, days: int, out: Callable[[str], None], now: Callable[[], float] = time.time) -> None:
    """Таблица «Исполнение» для python -m bot.cli report (выводится после основного отчёта)."""
    from .tables import table
    since = now() - days * 86400
    recs = [r for r in _read_jsonl([reports_path(cfg.runtime.log_file)])
            if r.get("version") == VERSION and (_utc(r.get("recorded_utc")) or 0) >= since]
    opened = _opened_counts(cfg.runtime.log_file, since)
    modes = sorted({str(r.get("mode")) for r in recs}) or [cfg.mode]
    out(f"\n--- Исполнение (режим {', '.join(modes)}; проскальзывание + = хуже ожидаемой цены) ---")
    names = [n for n in cfg.symbols if opened.get(n) or any(r.get("symbol") == n for r in recs)]
    if not names:
        out(f"  {NO_DATA}: за период нет открытых ботом сделок с записью исполнения "
            "(сделки, открытые до включения записи, не восстанавливаются)")
        return
    rows = [_row(n, summarize([r for r in recs if r.get("symbol") == n], opened.get(n, 0))) for n in names]
    rows.append(_row("ИТОГО", summarize(recs, sum(opened.get(n, 0) for n in names))))
    out(table(["Символ", "Сделок", "С данными", "Проск. п. ср/мед/макс", "Хуже 0", "Хуже deviation",
               "Спред на входе п. ср", "Задержка мс ср/макс", "Риск факт $ ср/макс", "Риск план $ ср/макс",
               "Режим"], [r + [", ".join(modes)] for r in rows]))
    without = sum(max(0, opened.get(n, 0) - sum(1 for r in recs if r.get("symbol") == n)) for n in names)
    if without:
        out(f"  Сделок без данных исполнения: {without} (открыты до включения записи или запись не удалась)")
    gaps: Dict[str, int] = {}
    for r in recs:
        for m in r.get("missing") or []:
            gaps[m] = gaps.get(m, 0) + 1
    if gaps:
        out("  Чего не хватило (сделок):")
        for m, c in sorted(gaps.items(), key=lambda x: -x[1]):
            out(f"    - {m}: {c}")
