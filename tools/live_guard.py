"""Проверки перед запуском на РЕАЛЬНОМ счёте — для start-live.bat.

  python tools\\live_guard.py config    — в config\\config.yaml включён LIVE (mode: LIVE и live_enabled: true)
  python tools\\live_guard.py account   — MetaTrader 5 сейчас вошёл именно в РЕАЛЬНЫЙ счёт

Коды выхода: 0 — можно запускать; 3 — не тот режим или не тот счёт; 1 — ошибка (нет файла,
нет связи с терминалом). Проверка счёта только читает данные терминала: ордеров нет.
Ничего в существующих файлах не меняет; start.bat для демо работает как раньше.
"""
from __future__ import annotations

import os
import sys
from typing import Any, Callable, List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TRADE_MODE_NAMES = {0: "ДЕМО", 1: "КОНКУРСНЫЙ", 2: "РЕАЛЬНЫЙ"}
REAL = 2


def _say(text: str = "") -> None:
    print(text, flush=True)


def check_config(root: str = ROOT) -> int:
    sys.path.insert(0, root)
    from bot.config import ConfigError, load_config
    path = os.path.join(root, "config", "config.yaml")
    try:
        cfg = load_config(path)
    except FileNotFoundError:
        _say("Нет файла config\\config.yaml — сначала установка (install.bat).")
        return 1
    except (ConfigError, Exception) as e:
        _say(f"Ошибка в config\\config.yaml: {e}")
        return 1
    if cfg.mode != "LIVE" or not cfg.live_enabled:
        _say(f"В config\\config.yaml сейчас режим {cfg.mode} (live_enabled: {str(cfg.live_enabled).lower()}).")
        _say("start-live.bat запускает только реальный счёт. Для демо используйте start.bat.")
        _say("Для реального счёта поставьте в config\\config.yaml:  mode: LIVE  и  live_enabled: true")
        return 3
    _say(f"Режим в config: LIVE. magic {cfg.runtime.magic}.")
    return 0


def describe(acc: Any) -> List[str]:
    kind = TRADE_MODE_NAMES.get(int(acc.trade_mode), f"тип {acc.trade_mode}")
    return [f"Счёт в MT5: {acc.login}, сервер {getattr(acc, 'server', '') or '—'}, тип: {kind}",
            f"Валюта: {acc.currency}, баланс: {float(acc.balance):.2f}"]


def check_account(mt5: Optional[Any] = None, root: str = ROOT,
                  load_env: Optional[Callable[[str], None]] = None) -> int:
    """0 — MT5 вошёл в реальный счёт; 3 — в демо/конкурсный; 1 — не удалось подключиться."""
    if mt5 is None:
        try:
            import MetaTrader5 as mt5  # type: ignore
        except Exception as e:
            _say(f"Не удалось загрузить библиотеку MetaTrader5: {type(e).__name__}: {e}")
            return 1
    if load_env is None:
        sys.path.insert(0, root)
        from bot.config import load_env_file as load_env
    load_env(os.path.join(root, ".env"))
    kwargs = {}                                  # так же, как подключается сам бот (MT5Gateway.connect)
    if os.environ.get("MT5_PATH"):
        kwargs["path"] = os.environ["MT5_PATH"]
    if os.environ.get("MT5_LOGIN"):
        kwargs["login"] = int(os.environ["MT5_LOGIN"])
        kwargs["password"] = os.environ.get("MT5_PASSWORD", "")
        kwargs["server"] = os.environ.get("MT5_SERVER", "")
    try:
        ok = bool(mt5.initialize(**kwargs))
    except Exception as e:
        _say(f"Нет связи с MetaTrader 5: {type(e).__name__}: {e}")
        return 1
    if not ok:
        _say("Нет связи с MetaTrader 5. Проверьте, что терминал открыт и выполнен вход в счёт.")
        return 1
    try:
        acc = mt5.account_info()
        if acc is None:
            _say("MetaTrader 5 открыт, но вход в счёт не выполнен (Файл - Подключиться к торговому счёту).")
            return 1
        for line in describe(acc):
            _say(line)
        if int(acc.trade_mode) != REAL:
            _say("ОТКАЗ: в MetaTrader 5 открыт НЕ реальный счёт.")
            _say("Войдите в реальный счёт (Файл - Подключиться к торговому счёту) или для демо используйте start.bat.")
            return 3
        return 0
    finally:
        try:
            mt5.shutdown()
        except Exception:
            pass


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass
    cmd = argv[0] if argv else ""
    if cmd == "config":
        return check_config()
    if cmd == "account":
        return check_account()
    _say(__doc__ or "")
    return 2


if __name__ == "__main__":
    sys.exit(main())
