"""Запуск дашборда: python -m bot.ui [--config config/config.yaml] [--port 8765]

Сервер слушает только 127.0.0.1. Адрес изменить нельзя намеренно.
"""
from __future__ import annotations

import argparse
import os
import sys
from typing import List, Optional

HOST = "127.0.0.1"   # никогда не 0.0.0.0


def main(argv: Optional[List[str]] = None) -> int:  # pragma: no cover - запуск сервера
    from ..config import load_config, load_env_file
    from ..main import check_python
    check_python()
    ap = argparse.ArgumentParser(prog="python -m bot.ui")
    ap.add_argument("--config", default="config/config.yaml")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args(argv)
    load_env_file(".env")
    cfg = load_config(args.config)
    token = os.environ.get("UI_CONTROL_TOKEN") or None
    import uvicorn
    from .app import create_app
    app = create_app(cfg.runtime.state_file, cfg.runtime.log_file, token)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass
    print(f"Дашборд: http://{HOST}:{args.port}")
    if token is None:
        print("Режим: только чтение (UI_CONTROL_TOKEN не задан в .env)")
    else:
        print("Управление: включено (нужен UI_CONTROL_TOKEN в поле на странице)")
        if len(token) < 16:
            print("ВНИМАНИЕ: UI_CONTROL_TOKEN короче 16 символов — задайте длинный случайный токен")
    uvicorn.run(app, host=HOST, port=args.port, log_level="warning", access_log=False)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
