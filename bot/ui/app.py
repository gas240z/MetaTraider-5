"""Модуль 4. Локальный дашборд мониторинга (FastAPI).

- Не входит в торговый путь: только читает state.json, snapshot.json, файлы
  свечей и хвост JSON-лога. К MetaTrader5 не обращается.
- Единственная запись — команда в state/control.json (pause / resume /
  kill_switch). Только с заголовком X-Control-Token, равным UI_CONTROL_TOKEN.
  Без UI_CONTROL_TOKEN дашборд работает только на чтение.
- Принимает запросы только с Host 127.0.0.1 / localhost. CORS выключен.
"""
from __future__ import annotations

import hmac
import os
import re
import time
from typing import Any, Callable, Dict, Optional

from fastapi import Body, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from ..control import COMMANDS, control_path, read_command, write_command
from ..logger import redact
from ..snapshot import candles_path, snapshot_path
from . import readers

ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost"})
STALE_SEC = 10.0
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
_SYMBOL_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,40}$")

CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")


def _hostname(host_header: str) -> str:
    host = host_header.strip().lower()
    if host.startswith("["):              # IPv6 — не разрешаем
        return host
    return host.rsplit(":", 1)[0] if ":" in host else host


def create_app(state_file: str, log_file: str, control_token: Optional[str] = None, *,
               clock: Callable[[], float] = time.time, stale_sec: float = STALE_SEC) -> FastAPI:
    app = FastAPI(title="MetaTraider", docs_url=None, redoc_url=None, openapi_url=None)
    token = control_token or None
    ctl_path = control_path(state_file)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if _hostname(request.headers.get("host", "")) not in ALLOWED_HOSTS:
            return PlainTextResponse("Host not allowed", status_code=400)
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def snapshot() -> Dict[str, Any]:
        snap = readers.read_json(snapshot_path(state_file))
        if not isinstance(snap, dict):
            return {"_age": None, "_stale": True}
        ts = snap.get("written_ts")
        age = (clock() - float(ts)) if isinstance(ts, (int, float)) else None
        snap["_age"] = age
        snap["_stale"] = age is None or age > stale_sec
        return snap

    def records():
        return readers.tail_records(log_file)

    # ------------------------------------------------------------ pages
    @app.get("/")
    def index():
        return FileResponse(os.path.join(STATIC_DIR, "index.html"))

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    # ------------------------------------------------------------ API
    @app.get("/api/status")
    def status():
        snap = snapshot()
        st = readers.read_json(state_file) or {}
        g = st.get("global") or {}
        ks = g.get("kill_switch") or snap.get("kill_switch") or {}
        if snap.get("written_ts") is None:
            bot_status = "no_data"
        elif snap["_stale"]:
            bot_status = "not_responding"
        else:
            bot_status = snap.get("bot_status", "running")
        cmd = read_command(ctl_path)
        pending = None
        if cmd and cmd.get("id") != g.get("last_command_id"):
            pending = {"id": cmd.get("id"), "command": cmd.get("command"), "created_at": cmd.get("created_at")}
        data = {
            "bot_status": bot_status,
            "stale": snap["_stale"],
            "snapshot_age_sec": None if snap["_age"] is None else round(snap["_age"], 1),
            "written_at": snap.get("written_at"),
            "mode": snap.get("mode"),
            "live_enabled": snap.get("live_enabled"),
            "server_time": snap.get("server_time"),
            "gmt_offset_minutes": snap.get("gmt_offset_minutes"),
            "pc_time_label": snap.get("pc_time_label") or "ПК",
            "pc_offset_minutes": snap.get("pc_offset_minutes"),
            "soft_pause": snap.get("soft_pause") or "",
            "account": snap.get("account"),
            "day": snap.get("day"),
            "consecutive_sl": g.get("consecutive_sl", snap.get("consecutive_sl")),
            "max_consecutive_sl": snap.get("max_consecutive_sl"),
            "trades_today": g.get("trades_today", snap.get("trades_today")),
            "max_trades_today": snap.get("max_trades_today"),
            "paused": bool(g.get("paused", snap.get("paused", False))),
            "kill_switch": {"active": bool(ks.get("active")), "reason": ks.get("reason"), "at": ks.get("at"),
                            "positions_closed": ks.get("positions_closed")},
            "last_command_id": g.get("last_command_id"),
            "pending_command": pending,
            "control_enabled": token is not None,
        }
        return redact(data)

    @app.get("/api/symbols")
    def symbols():
        snap = snapshot()
        return redact({"symbols": snap.get("symbols") or [], "stale": snap["_stale"]})

    @app.get("/api/positions")
    def positions():
        snap = snapshot()
        return redact({"positions": snap.get("positions") or [], "stale": snap["_stale"]})

    @app.get("/api/trades")
    def trades():
        snap = snapshot()
        return redact({"trades": snap.get("trades") or [], "stale": snap["_stale"]})

    @app.get("/api/decisions")
    def decisions(limit: int = 50):
        return {"decisions": readers.decisions(records(), limit=max(1, min(limit, 50)))}

    @app.get("/api/events")
    def events(level: Optional[str] = None, limit: int = 100):
        return {"events": readers.events(records(), limit=max(1, min(limit, 100)), min_level=level)}

    @app.get("/api/candles/{symbol}")
    def candles(symbol: str):
        if not _SYMBOL_RE.match(symbol):
            raise HTTPException(404, "unknown symbol")
        data = readers.read_json(candles_path(state_file, symbol))
        if not isinstance(data, dict):
            raise HTTPException(404, "нет данных по символу (бот ещё не записал свечи)")
        return redact(data)

    @app.post("/api/control")
    def control(payload: Dict[str, Any] = Body(...),
                x_control_token: Optional[str] = Header(default=None)):
        if token is None:
            raise HTTPException(403, "управление выключено: UI_CONTROL_TOKEN не задан")
        if not x_control_token:
            raise HTTPException(401, "нужен заголовок X-Control-Token")
        if not hmac.compare_digest(x_control_token.encode("utf-8"), token.encode("utf-8")):
            raise HTTPException(403, "неверный токен управления")
        command = payload.get("command")
        if command not in COMMANDS:
            raise HTTPException(400, f"допустимые команды: {', '.join(COMMANDS)}")
        if command == "kill_switch" and payload.get("confirm") != "KILL":
            raise HTTPException(400, "kill_switch требует подтверждения (confirm: KILL)")
        cmd = write_command(ctl_path, command, source="ui")
        return JSONResponse({"id": cmd["id"], "command": cmd["command"], "created_at": cmd["created_at"]})

    return app
