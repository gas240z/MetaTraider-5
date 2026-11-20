"""Картинка-график в Telegram: на каждый найденный сигнал и на закрытие сделки.

Включается параметром конфига ``telegram_charts_enabled: true`` (нет параметра или false —
функция выключена, бот работает как раньше: ни записей в лог, ни потоков, ни файлов).

Модуль ТОЛЬКО ДОБАВЛЯЕТ уведомление и ничего не меняет в торговле:

- вызывается из main.Bot в трёх местах: remember() — после получения закрытых свечей,
  signal() — после решения Risk Engine (отказ или исполнение), closed() — после
  алерта trade_closed. Все три метода не бросают исключений и не ждут: они копируют
  уже имеющиеся в памяти значения и ставят задачу в ограниченную очередь;
- новых обращений к терминалу MT5 нет: свечи — те, что бот уже получил в цикле
  (только закрытые), уровни — из плана/позиции после исполнения, закрытие — из сделки,
  которую бот уже прочитал для алерта trade_closed;
- рисование (matplotlib, Agg, без окон) и отправка (Telegram sendPhoto через requests)
  идут в отдельном фоновом потоке. Любой сбой — запись в лог (chart_image_failed),
  торговля, ордера, kill-switch и существующие алерты не затрагиваются;
- токен и chat_id — только из переменных окружения TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID
  (.env); в лог и в файлы не пишутся, URL запроса не логируется;
- картинки сохраняются в reports/charts/ рядом с папкой логов, хранятся последние 200.
"""
from __future__ import annotations

import atexit
import os
import queue
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import timefmt

CANDLES_ON_CHART = 60
KEEP_FILES = 200
QUEUE_SIZE = 20
RSI_LINES = (20, 30, 70, 80)
CAPTION_MAX = 1024
PHOTO_URL = "https://api.telegram.org/bot{token}/sendPhoto"
REASONS = {4: "SL", 5: "TP"}            # DEAL_REASON_SL / DEAL_REASON_TP

# transport(url, data, files, timeout) -> (HTTP-статус, тело ответа)
PhotoTransport = Callable[[str, Dict[str, Any], Dict[str, Any], float], Tuple[int, Dict[str, Any]]]


def requests_photo_transport(url: str, data: Dict[str, Any], files: Dict[str, Any],
                             timeout: float) -> Tuple[int, Dict[str, Any]]:
    import requests  # локальный импорт: при выключенной функции не нужен
    r = requests.post(url, data=data, files=files, timeout=timeout)
    try:
        body = r.json()
    except ValueError:
        body = {}
    return r.status_code, body


def charts_dir(log_file: str) -> str:
    """reports/charts рядом с папкой логов (logs/bot.jsonl -> reports/charts)."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(log_file)))
    return os.path.join(root, "reports", "charts")


# ======================================================================
# Подписи (чистые функции — проверяются тестами без matplotlib)
# ======================================================================

def fmt_price(v: Optional[float], digits: Optional[int]) -> str:
    if v is None:
        return "—"
    if digits is None:
        return f"{v:.5f}".rstrip("0").rstrip(".")
    return f"{v:.{max(0, int(digits))}f}"


def fmt_money(v: Optional[float]) -> str:
    if v is None:
        return "—"
    return f"{v:+.2f} $"


def title_lines(job: Dict[str, Any]) -> List[str]:
    """Строки подписи: первая — заголовок, остальные — детали. То же уходит в caption."""
    d = job.get("digits")
    head = f"[{job.get('mode', '')}] {job['symbol']} {job.get('direction') or ''}".strip()
    lines: List[str] = []
    if job["kind"] == "signal":
        status = job.get("status")
        if job.get("opened"):
            what = "ПОЗИЦИЯ ОТКРЫТА"
        elif status in (None, "rejected_by_risk"):
            what = "ОРДЕР ОТКЛОНЁН RISK ENGINE"
        else:
            what = f"НЕ ОТКРЫТО ({status})"
        lines.append(f"{head} · СИГНАЛ · {what}")
        lines.append(f"свеча: {job.get('bar_str', '—')}")
        rsi = job.get("rsi")
        lines.append(f"RSI(14): {rsi:.2f}" if rsi is not None else "RSI(14): —")
        if job.get("opened"):
            lines.append(f"лот {job.get('volume')} · риск {job['risk_usd']:.2f} $"
                         if job.get("risk_usd") is not None else f"лот {job.get('volume')}")
            lines.append(f"вход {fmt_price(job.get('entry'), d)} · SL {fmt_price(job.get('sl'), d)}"
                         f" · TP {fmt_price(job.get('tp'), d)}")
            if job.get("ticket") is not None:
                lines.append(f"ticket: {job['ticket']}")
        else:
            reason = job.get("reason") or "—"
            check = job.get("check")
            lines.append(f"причина: {check}: {reason}" if check else f"причина: {reason}")
            if job.get("volume") or job.get("risk_usd") is not None:
                parts = []
                if job.get("volume"):
                    parts.append(f"лот {job['volume']}")
                if job.get("risk_usd") is not None:
                    parts.append(f"риск {job['risk_usd']:.2f} $")
                lines.append(" · ".join(parts))
    else:
        lines.append(f"{head} · СДЕЛКА ЗАКРЫТА · {job.get('result', '—')}")
        lines.append(f"закрыта: {job.get('close_str', '—')}")
        lines.append(f"результат: {fmt_money(job.get('profit'))}")
        parts = [f"лот {job['volume']}"] if job.get("volume") else []
        if job.get("risk_usd") is not None:
            parts.append(f"риск {job['risk_usd']:.2f} $")
        if job.get("entry") is not None:
            parts.append(f"вход {fmt_price(job['entry'], d)}")
        parts.append(f"выход {fmt_price(job.get('exit'), d)}")
        lines.append(" · ".join(parts))
        if job.get("rsi") is not None:
            lines.append(f"RSI(14) на входе: {job['rsi']:.2f}")
        lines.append(f"ticket: {job.get('ticket')}")
        if job.get("offline"):
            lines.append("закрыта, пока бот не работал")
    return lines


def caption(job: Dict[str, Any]) -> str:
    text = "\n".join(title_lines(job))
    return text if len(text) <= CAPTION_MAX else text[:CAPTION_MAX - 1] + "…"


# ======================================================================
# Рисование
# ======================================================================

def visible(candles: Sequence[Any]) -> List[Any]:
    """Свечи на картинке: последние CANDLES_ON_CHART из уже закрытых (незакрытую бот не получает)."""
    return list(candles)[-CANDLES_ON_CHART:]


def _rsi_values(closes: Sequence[float], period: int) -> List[Optional[float]]:
    from .signal_engine import rsi_series
    return rsi_series(closes, period)


def render_png(job: Dict[str, Any], path: str) -> str:
    """Рисует картинку в файл path. Только закрытые свечи из job['candles']."""
    from matplotlib.backends.backend_agg import FigureCanvasAgg   # Agg напрямую: без окон и без pyplot
    from matplotlib.figure import Figure

    candles = list(job["candles"])
    if not candles:
        raise ValueError("нет закрытых свечей")
    rsis = _rsi_values([c.close for c in candles], job.get("rsi_period", 14))
    show = visible(candles)
    rsis = rsis[-len(show):]
    n = len(show)
    xs = list(range(n))

    lines = title_lines(job)
    fig = Figure(figsize=(10, 7), dpi=110)
    FigureCanvasAgg(fig)
    top = 0.915 - 0.031 * (len(lines) - 1)
    gs = fig.add_gridspec(2, 1, height_ratios=[3, 1.1], hspace=0.06, top=top, bottom=0.075, left=0.07, right=0.87)
    ax = fig.add_subplot(gs[0])
    ax_r = fig.add_subplot(gs[1], sharex=ax)

    up_c, dn_c = "#26a69a", "#ef5350"
    for x, c in zip(xs, show):
        col = up_c if c.close >= c.open else dn_c
        ax.vlines(x, c.low, c.high, color=col, linewidth=1)
        body = abs(c.close - c.open) or (c.high - c.low) * 0.02 or 1e-9
        ax.bar(x, body, bottom=min(c.open, c.close), width=0.62, color=col, edgecolor=col, linewidth=0.5)

    # сигнальная свеча
    sig_x = None
    if job.get("bar_time") is not None:
        for x, c in zip(xs, show):
            if c.time == job["bar_time"]:
                sig_x = x
    if sig_x is not None:
        for a in (ax, ax_r):
            a.axvspan(sig_x - 0.5, sig_x + 0.5, color="#ffd54f", alpha=0.35, zorder=0)
        right = sig_x > n * 0.85
        ax.text(sig_x - 0.6 if right else sig_x, 0.985, "сигнал", transform=ax.get_xaxis_transform(),
                ha="right" if right else "center", va="top", fontsize=8, color="#6d4c00")

    # уровни: линии + подписи справа; совпадающие уровни — одна подпись, близкие — раздвинуты
    levels = [(job.get("entry"), "вход", "#1e88e5", "-"), (job.get("sl"), "SL", "#e53935", "--"),
              (job.get("tp"), "TP", "#43a047", "--")]
    if job["kind"] == "close":
        levels.append((job.get("exit"), "выход", "#8e24aa", ":"))
    levels = [lv for lv in levels if lv[0] is not None]
    for v, _, color, style in levels:
        ax.axhline(v, color=color, linestyle=style, linewidth=1.1)
    labels: List[List[Any]] = []          # [значение, текст, цвет]
    for v, name, color, _ in sorted(levels, key=lambda lv: lv[0]):
        if labels and abs(labels[-1][0] - v) <= abs(v) * 1e-9:
            labels[-1][1] = labels[-1][1].replace(" ", f" = {name} ", 1)
            continue
        labels.append([v, f"{name} {fmt_price(v, job.get('digits'))}", color])

    lows = [c.low for c in show] + [lv[0] for lv in levels]
    highs = [c.high for c in show] + [lv[0] for lv in levels]
    pad = (max(highs) - min(lows)) * 0.04 or 1e-6
    lo_y, hi_y = min(lows) - pad, max(highs) + pad
    ax.set_ylim(lo_y, hi_y)
    gap = (hi_y - lo_y) * 0.045
    ys: List[float] = []
    for value, _, _ in labels:                            # близкие подписи раздвигаются вверх
        ys.append(value if not ys else max(value, ys[-1] + gap))
    for (value, text, color), ty in zip(labels, ys):
        ax.annotate(text, xy=(1.0, value), xycoords=("axes fraction", "data"), xytext=(1.01, ty),
                    textcoords=("axes fraction", "data"), va="center", ha="left", fontsize=8, color=color,
                    annotation_clip=False)
    ax.grid(True, color="#eeeeee", linewidth=0.6)
    ax.tick_params(labelbottom=False, labelsize=8)

    # RSI
    rx = [x for x, v in zip(xs, rsis) if v is not None]
    rv = [v for v in rsis if v is not None]
    ax_r.plot(rx, rv, color="#5c6bc0", linewidth=1.2)
    for lv in RSI_LINES:
        ax_r.axhline(lv, color="#9e9e9e", linestyle="--", linewidth=0.7)
    ax_r.set_ylim(0, 100)
    ax_r.set_yticks(list(RSI_LINES))
    ax_r.tick_params(labelsize=8)
    ax_r.set_ylabel("RSI(14)", fontsize=8)
    ax_r.grid(False)

    step = max(1, n // 8)
    ticks = xs[::step]
    ax_r.set_xticks(ticks)
    ax_r.set_xticklabels([datetime.fromtimestamp(show[i].time, tz=timezone.utc).strftime("%d.%m %H:%M")
                          for i in ticks], fontsize=7)
    ax_r.set_xlim(-0.8, n - 0.2)
    ax_r.set_xlabel(f"время сервера · {job.get('timeframe', '')} · только закрытые свечи", fontsize=7, color="#666666")

    fig.text(0.07, 0.975, lines[0], fontsize=12, fontweight="bold", va="top")
    fig.text(0.07, 0.94, "\n".join(lines[1:]), fontsize=8.5, va="top", linespacing=1.45, color="#333333")

    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    fig.savefig(tmp, format="png")
    os.replace(tmp, path)
    return path


def prune(directory: str, keep: int = KEEP_FILES) -> int:
    """Оставить последние keep картинок (по имени: оно начинается с времени). Возвращает число удалённых."""
    try:
        files = sorted(f for f in os.listdir(directory) if f.endswith(".png"))
    except FileNotFoundError:
        return 0
    removed = 0
    for f in files[:-keep] if keep > 0 else files:
        try:
            os.remove(os.path.join(directory, f))
            removed += 1
        except OSError:
            pass
    return removed


# ======================================================================
# Уведомитель с фоновым потоком
# ======================================================================

class ChartNotifier:
    """Выключенный (enabled=False) — пустышка: методы сразу возвращаются, ничего не пишут."""

    def __init__(self, log, *, enabled: bool, mode: str = "", log_file: str = "logs/bot.jsonl",
                 timeframe_of: Optional[Dict[str, str]] = None, rsi_period: int = 14,
                 token: Optional[str] = None, chat_id: Optional[str] = None,
                 transport: Optional[PhotoTransport] = None, render: Optional[Callable] = None,
                 timeout: float = 15.0, max_attempts: int = 2, queue_size: int = QUEUE_SIZE,
                 keep_files: int = KEEP_FILES, sleep: Callable[[float], None] = time.sleep):
        self.log = log
        self.enabled = bool(enabled)
        self.mode = mode
        self.dir = charts_dir(log_file)
        self.timeframe_of = dict(timeframe_of or {})
        self.rsi_period = rsi_period
        self._token = token if token is not None else os.environ.get("TELEGRAM_BOT_TOKEN", "")
        self._chat_id = chat_id if chat_id is not None else os.environ.get("TELEGRAM_CHAT_ID", "")
        self.transport = transport or requests_photo_transport
        self.render = render or render_png
        self.timeout = timeout
        self.max_attempts = max(1, max_attempts)
        self.keep_files = keep_files
        self.sleep = sleep
        self._q: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue(maxsize=queue_size)
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._candles: Dict[str, Tuple[Sequence[Any], Optional[int]]] = {}
        self._entries: Dict[int, Dict[str, Any]] = {}
        self.sent = self.failed = self.dropped = self.saved = 0
        if self.enabled and not (self._token and self._chat_id):
            self._log("WARNING", "chart_image_no_telegram",
                      message="TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID не заданы — картинки только в reports/charts")

    @classmethod
    def from_config(cls, cfg, log, **kw) -> "ChartNotifier":
        """Никогда не бросает: при любой ошибке возвращает выключенный уведомитель."""
        try:
            return cls(log, enabled=bool(getattr(cfg, "telegram_charts_enabled", False)), mode=cfg.mode,
                       log_file=cfg.runtime.log_file,
                       timeframe_of={n: s.timeframe for n, s in cfg.symbols.items()},
                       rsi_period=cfg.strategy.rsi_period, **kw)
        except Exception:
            return cls(log, enabled=False)

    # ------------------------------------------------------------ вызовы из торгового цикла
    def remember(self, name: str, candles: Sequence[Any], digits: Optional[int] = None) -> None:
        """Последние закрытые свечи символа (уже полученные ботом) — для картинки при закрытии."""
        if not self.enabled:
            return
        try:
            self._candles[name] = (candles, digits)
        except Exception:
            pass

    def signal(self, name: str, sig, decision, res=None) -> None:
        """После решения Risk Engine (res=None — отказ) или после исполнения (res — ExecutionResult)."""
        if not self.enabled:
            return
        try:
            candles, digits = self._candles.get(name, ((), None))
            if sig.candle is not None and (not candles or candles[-1].time != sig.bar_time):
                candles = [sig.candle]
            job: Dict[str, Any] = {
                "kind": "signal", "symbol": name, "mode": self.mode, "direction": sig.signal.value,
                "bar_time": sig.bar_time, "rsi": sig.rsi, "candles": candles, "digits": digits,
                "timeframe": self.timeframe_of.get(name, ""), "rsi_period": self.rsi_period,
                "bar_str": timefmt.both_from_server(sig.bar_time) if sig.bar_time is not None else "—",
            }
            sizing = getattr(decision, "sizing", None)
            plan = getattr(res, "plan", None) or getattr(decision, "plan", None)
            if sizing is not None and getattr(sizing, "volume", 0):
                job["volume"], job["risk_usd"] = sizing.volume, sizing.risk_usd
            if plan is not None:
                job["volume"], job["risk_usd"] = plan.volume, plan.risk_usd
            status = getattr(res, "status", None) if res is not None else None
            job["status"] = status if res is not None else "rejected_by_risk"
            if res is None or not str(status).startswith("opened"):
                job["opened"] = False
                if res is None:
                    job["check"], job["reason"] = decision.failed_check, decision.reason
                else:
                    job["reason"] = getattr(res, "detail", "") or status
            else:
                pos = res.position
                job["opened"] = True
                job["entry"] = pos.price_open if pos is not None else plan.price
                job["sl"] = pos.sl if pos is not None else plan.sl
                job["tp"] = pos.tp if pos is not None else plan.tp
                if pos is not None:
                    job["volume"], job["ticket"] = pos.volume, pos.ticket
                    if pos.risk_usd is not None:
                        job["risk_usd"] = pos.risk_usd
                    with self._lock:
                        self._entries[int(pos.ticket)] = {
                            "direction": job["direction"], "entry": job["entry"], "sl": job["sl"], "tp": job["tp"],
                            "volume": job["volume"], "risk_usd": job.get("risk_usd"), "rsi": sig.rsi,
                            "bar_time": sig.bar_time}
                        while len(self._entries) > 500:
                            self._entries.pop(next(iter(self._entries)))
            self._enqueue(job)
        except Exception as e:
            self._fail("prepare", e, name)

    def closed(self, name: str, deal, result: str, offline: bool = False) -> None:
        """После алерта trade_closed. Свечи — последние, уже полученные ботом в цикле."""
        if not self.enabled:
            return
        try:
            candles, digits = self._candles.get(name, ((), None))
            if not candles:
                self._log("INFO", "chart_image_skipped", symbol=name, ticket=getattr(deal, "position_id", None),
                          reason="нет свечей символа в памяти (бот ещё не получил их в этом запуске)")
                return
            with self._lock:
                entry = dict(self._entries.get(int(deal.position_id), {}))
            direction = entry.get("direction") or {1: "BUY", 0: "SELL"}.get(getattr(deal, "deal_type", -1))
            job = {
                "kind": "close", "symbol": name, "mode": self.mode, "direction": direction,
                "candles": candles, "digits": digits, "timeframe": self.timeframe_of.get(name, ""),
                "rsi_period": self.rsi_period, "result": result, "profit": round(deal.net, 2),
                "exit": deal.price, "volume": entry.get("volume") or deal.volume, "ticket": deal.position_id,
                "close_str": timefmt.both_from_server(deal.time), "offline": offline,
                "entry": entry.get("entry"), "sl": entry.get("sl"), "tp": entry.get("tp"),
                "risk_usd": entry.get("risk_usd"), "rsi": entry.get("rsi"), "bar_time": entry.get("bar_time"),
            }
            self._enqueue(job)
        except Exception as e:
            self._fail("prepare", e, name)

    # ------------------------------------------------------------ очередь и поток
    def _enqueue(self, job: Dict[str, Any]) -> None:
        job["queued_utc"] = time.time()
        self._ensure_worker()
        try:
            self._q.put_nowait(job)
        except queue.Full:
            self.dropped += 1
            self._log("WARNING", "chart_image_dropped", symbol=job.get("symbol"), dropped=self.dropped,
                      reason="очередь картинок переполнена")

    def _ensure_worker(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="telegram-charts", daemon=True)
                self._thread.start()
                atexit.register(self.flush, 3.0)

    def flush(self, timeout: float = 5.0) -> bool:
        """Дождаться обработки очереди (тесты и выход)."""
        end = time.monotonic() + timeout
        while self._q.unfinished_tasks and time.monotonic() < end:
            time.sleep(0.01)
        return self._q.unfinished_tasks == 0

    def _run(self) -> None:
        while True:
            job = self._q.get()
            try:
                if job is None:
                    return
                self.process(job)
            except Exception as e:  # pragma: no cover - process сам ловит всё
                self._fail("worker", e, None)
            finally:
                self._q.task_done()

    def process(self, job: Dict[str, Any]) -> Optional[str]:
        """Нарисовать, сохранить, отправить. Любой сбой — только в лог."""
        name = job.get("symbol")
        stamp = datetime.fromtimestamp(job.get("queued_utc", time.time()), tz=timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
        suffix = f"_{job['ticket']}" if job.get("ticket") is not None else ""
        path = os.path.join(self.dir, f"{stamp}_{name}_{job['kind']}{suffix}.png")
        try:
            self.render(job, path)
            self.saved += 1
        except Exception as e:
            self._fail("render", e, name)
            return None
        try:
            prune(self.dir, self.keep_files)
        except Exception as e:  # pragma: no cover
            self._fail("prune", e, name)
        sent, err = False, ""
        if self._token and self._chat_id:
            sent, err = self._send(path, caption(job))
            if sent:
                self.sent += 1
            else:
                self.failed += 1
                self._log("WARNING", "chart_image_failed", stage="telegram", symbol=name, error=err)
        self._log("INFO", "chart_image", kind=job["kind"], symbol=name, file=os.path.basename(path), telegram=sent)
        return path

    def _send(self, path: str, text: str) -> Tuple[bool, str]:
        url = PHOTO_URL.format(token=self._token)
        last = ""
        for attempt in range(1, self.max_attempts + 1):
            try:
                with open(path, "rb") as f:
                    status, body = self.transport(url, {"chat_id": self._chat_id, "caption": text},
                                                  {"photo": (os.path.basename(path), f.read(), "image/png")},
                                                  self.timeout)
            except Exception as e:
                last, status, body = type(e).__name__, None, {}   # текст исключения может содержать URL с токеном
            if status == 200:
                return True, ""
            if status is not None:
                desc = str(body.get("description", ""))[:200] if isinstance(body, dict) else ""
                last = f"HTTP {status}" + (f" ({desc})" if desc else "")
                if status == 429:
                    self.sleep(min(float((body.get("parameters") or {}).get("retry_after", 1)), 10.0))
                    continue
                if 400 <= status < 500:
                    break
            if attempt < self.max_attempts:
                self.sleep(float(attempt))
        from .logger import redact
        return False, f"{redact(last)} (попыток: {attempt})"

    # ------------------------------------------------------------ лог
    def _log(self, level: str, event: str, **fields: Any) -> None:
        try:
            self.log.log("event", level=level, event=event, **fields)
        except Exception:
            pass

    def _fail(self, stage: str, exc: BaseException, name: Optional[str]) -> None:
        from .logger import redact
        self._log("WARNING", "chart_image_failed", stage=stage, symbol=name,
                  error=redact(f"{type(exc).__name__}: {exc}")[:300])
