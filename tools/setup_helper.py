"""Помощник установки и запуска для install.bat / start.bat / unlock.bat / check.bat.

Запускается из корня проекта интерпретатором из .venv:

  python tools\\setup_helper.py verify-imports   — все нужные пакеты импортируются
  python tools\\setup_helper.py setup            — создать .env и config\\config.yaml (диалог в консоли)
  python tools\\setup_helper.py mark-installed   — пометка «установка завершена»
  python tools\\setup_helper.py guard-demo       — код 0 только для DEMO; LIVE — отказ с объяснением
  python tools\\setup_helper.py bot-running      — код 0, если бот сейчас работает (по heartbeat)
  python tools\\setup_helper.py explain-check N  — объяснить код выхода `bot.cli check` простыми словами

Торговую логику не трогает: только файлы .env и config\\config.yaml при первой установке
(существующие файлы не перезаписываются). Токен Telegram не печатается и не пишется в логи.
"""
from __future__ import annotations

import getpass
import os
import random
import re
import secrets
import sys
import time
from typing import Callable, List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAIN_PC_MAGIC = 20261019                   # magic бота на основном компьютере
MAGIC_MIN, MAGIC_MAX = 100_000, 2_000_000_000
INSTALLED_MARK = os.path.join(".venv", "metatraider_installed.txt")
TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{20,}$")
HEARTBEAT_FRESH_SEC = 15

Ask = Callable[[str], str]


def _say(text: str = "") -> None:
    print(text, flush=True)


# ======================================================================
# verify-imports
# ======================================================================

def required_modules() -> List[str]:
    mods = ["yaml", "requests", "matplotlib", "matplotlib.backends.backend_agg", "fastapi", "uvicorn",
            "httpx", "pytest"]
    if os.name == "nt":
        mods.insert(0, "MetaTrader5")      # пакет есть только для Windows
    return mods


def verify_imports(mods: Optional[List[str]] = None) -> int:
    import importlib
    bad = []
    for m in mods or required_modules():
        try:
            importlib.import_module(m)
            _say(f"  OK   {m}")
        except Exception as e:
            bad.append(m)
            _say(f"  НЕТ  {m}: {type(e).__name__}: {e}")
    if bad:
        _say("Не все пакеты установились: " + ", ".join(bad))
        return 1
    _say("Все пакеты на месте.")
    return 0


# ======================================================================
# .env
# ======================================================================

def _set_env_value(lines: List[str], key: str, value: str) -> List[str]:
    out, done = [], False
    for line in lines:
        if re.match(rf"^\s*{re.escape(key)}\s*=", line):
            out.append(f"{key}={value}")
            done = True
        else:
            out.append(line)
    if not done:
        out.append(f"{key}={value}")
    return out


def ensure_env(root: str = ROOT, ask_secret: Ask = getpass.getpass, ask: Ask = input) -> bool:
    """Создать .env из .env.example. Существующий .env не трогается. True — файл создан."""
    path = os.path.join(root, ".env")
    if os.path.exists(path):
        _say("Файл .env уже есть — оставляю как есть (токены не меняю).")
        return False
    with open(os.path.join(root, ".env.example"), encoding="utf-8") as f:
        lines = f.read().splitlines()
    lines = _set_env_value(lines, "UI_CONTROL_TOKEN", secrets.token_urlsafe(24))
    _say("")
    _say("Telegram (можно пропустить, нажав Enter; тогда сообщения будут только в журнале).")
    _say("Токен вводится скрыто: символы на экране не появляются — это нормально.")
    token = (ask_secret("  Токен Telegram-бота от @BotFather: ") or "").strip()
    chat = ""
    if token:
        if not TOKEN_RE.match(token):
            _say("  Внимание: токен не похож на токен Telegram (цифры:буквы). Сохраняю как ввели; "
                 "проверьте потом через telegram-test.bat.")
        chat = (ask("  chat_id (число, можно с минусом): ") or "").strip()
        if chat and not re.match(r"^-?\d+$", chat):
            _say("  Внимание: chat_id обычно состоит только из цифр (и, возможно, минуса). Сохраняю как ввели.")
    lines = _set_env_value(lines, "TELEGRAM_BOT_TOKEN", token)
    lines = _set_env_value(lines, "TELEGRAM_CHAT_ID", chat)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    if token and chat:
        _say("  Токен и chat_id сохранены в файл .env (на экран не выводятся).")
    else:
        _say("  Telegram не настроен — бот будет работать, сообщения только в журнале. "
             "Настроить позже: впишите значения в файл .env и запустите telegram-test.bat.")
    _say("  Для кнопок дашборда создан случайный UI_CONTROL_TOKEN (он в файле .env).")
    return True


# ======================================================================
# config\config.yaml
# ======================================================================

def random_magic(rng: Optional[random.Random] = None) -> int:
    rng = rng or random.SystemRandom()
    while True:
        m = rng.randint(MAGIC_MIN, MAGIC_MAX)
        if m != MAIN_PC_MAGIC:
            return m


def ask_magic(ask: Ask = input, rng: Optional[random.Random] = None) -> int:
    _say("")
    _say("Magic number — метка, по которой бот узнаёт СВОИ сделки на счёте.")
    _say("ВАЖНО: на одном демо-счёте нельзя запускать двух ботов (например, этот и на другом компьютере):")
    _say("они будут мешать друг другу — лимиты, серия стопов и kill-switch станут неверными.")
    _say("Для этого компьютера нужен ОТДЕЛЬНЫЙ демо-счёт.")
    for _ in range(5):
        raw = (ask("  Magic number (Enter — случайный): ") or "").strip()
        if not raw:
            m = random_magic(rng)
            _say(f"  Выбран случайный magic: {m}")
            return m
        if not raw.isdigit() or not (1 <= int(raw) <= 2_147_483_647):
            _say("  Нужно целое положительное число. Попробуйте ещё раз или нажмите Enter.")
            continue
        if int(raw) == MAIN_PC_MAGIC:
            _say(f"  {MAIN_PC_MAGIC} — magic бота на основном компьютере. Выберите другой или нажмите Enter.")
            continue
        return int(raw)
    m = random_magic(rng)
    _say(f"  Выбран случайный magic: {m}")
    return m


def make_config_text(example: str, magic: int) -> str:
    """Копия примера: mode: DEMO, live_enabled: false, свой magic. Комментарии сохраняются."""
    text, n1 = re.subn(r"(?m)^mode:[ \t]*\S+", "mode: DEMO", example, count=1)
    text, n2 = re.subn(r"(?m)^live_enabled:[ \t]*\S+", "live_enabled: false", text, count=1)
    text, n3 = re.subn(r"(?m)^([ \t]+magic:[ \t]*)\d+", lambda mm: f"{mm.group(1)}{magic}", text, count=1)
    if (n1, n2, n3) != (1, 1, 1):
        raise ValueError("в config.example.yaml не найдены строки mode / live_enabled / runtime.magic")
    return text


def ensure_config(root: str = ROOT, ask: Ask = input, rng: Optional[random.Random] = None) -> bool:
    """Создать config\\config.yaml из примера. Существующий не трогается. True — файл создан."""
    sys.path.insert(0, root)
    from bot.config import load_config
    path = os.path.join(root, "config", "config.yaml")
    if os.path.exists(path):
        cfg = load_config(path)
        _say(f"Файл config\\config.yaml уже есть — оставляю как есть (режим {cfg.mode}, magic {cfg.runtime.magic}).")
        return False
    with open(os.path.join(root, "config", "config.example.yaml"), encoding="utf-8") as f:
        example = f.read()
    text = make_config_text(example, ask_magic(ask, rng))
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    cfg = load_config(tmp)                 # проверка до того, как файл займёт своё место
    if cfg.mode != "DEMO" or cfg.live_enabled:
        os.remove(tmp)
        raise ValueError("config.yaml должен получиться в режиме DEMO")
    os.replace(tmp, path)
    _say(f"Создан config\\config.yaml: режим DEMO, magic {cfg.runtime.magic}.")
    _say("Если у вашего брокера другие имена символов, поправьте broker_symbol в config\\config.yaml "
         "и запустите check.bat.")
    return True


# ======================================================================
# guard-demo / bot-running / explain-check
# ======================================================================

def guard_demo(root: str = ROOT) -> int:
    sys.path.insert(0, root)
    from bot.config import ConfigError, load_config
    try:
        cfg = load_config(os.path.join(root, "config", "config.yaml"))
    except FileNotFoundError:
        _say("Нет файла config\\config.yaml — запустите install.bat.")
        return 1
    except (ConfigError, Exception) as e:
        _say(f"Ошибка в config\\config.yaml: {e}")
        _say("Исправьте файл или удалите его и запустите install.bat — он создаст новый.")
        return 1
    if cfg.mode == "LIVE" or cfg.live_enabled:
        _say("ОТКАЗ: в config\\config.yaml включён режим LIVE (реальный счёт).")
        _say("Этот пакет запускает бота только на ДЕМО-счёте, без реальных денег.")
        _say("Поставьте в config\\config.yaml:  mode: DEMO  и  live_enabled: false  — и запустите снова.")
        return 3
    if cfg.mode != "DEMO":
        _say(f"ОТКАЗ: режим {cfg.mode}. Для запуска нужен mode: DEMO.")
        return 3
    _say(f"Режим: DEMO (демо-счёт). magic {cfg.runtime.magic}.")
    return 0


def bot_running(root: str = ROOT, now: Callable[[], float] = time.time) -> bool:
    sys.path.insert(0, root)
    from bot.config import load_config
    from bot.main import read_heartbeat
    try:
        cfg = load_config(os.path.join(root, "config", "config.yaml"))
        state_file = cfg.runtime.state_file
        if not os.path.isabs(state_file):
            state_file = os.path.join(root, state_file)
        hb = read_heartbeat(state_file)
    except Exception:
        return False
    return bool(hb and hb.get("status") != "stopped" and now() - float(hb.get("ts", 0)) < HEARTBEAT_FRESH_SEC)


CHECK_TEXT = {
    0: ["ИТОГ: проверка пройдена.",
        "Терминал подключён, счёт и символы в порядке. Можно запускать бота: start.bat."],
    1: ["ИТОГ: проверка НЕ пройдена — бот в таком состоянии не запустится.",
        "Что проверить (подробности — в строках «НЕ ПРОЙДЕНЫ» и «!» выше):",
        "  1. MetaTrader 5 запущен, и вы вошли в ДЕМО-счёт (внизу справа нет «Нет соединения»).",
        "  2. Кнопка «Algo Trading» на панели MT5 включена (зелёная).",
        "  3. Все восемь символов есть в окне «Обзор рынка» (Ctrl+M). Если у брокера другие имена,",
        "     исправьте broker_symbol в config\\config.yaml и запустите check.bat снова.",
        "  4. Валюта счёта — USD, тип счёта — хеджинг (Hedge).",
        "  5. Часы Windows синхронизированы (Параметры — Время и язык — Синхронизировать)."],
}


def explain_check(code: int) -> List[str]:
    return CHECK_TEXT.get(code, [f"ИТОГ: проверка завершилась с ошибкой (код {code}). Текст ошибки — выше.",
                                 "Частая причина — MetaTrader 5 не запущен или в нём не выполнен вход в счёт."])


def mark_installed(root: str = ROOT) -> None:
    path = os.path.join(root, INSTALLED_MARK)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"установлено {time.strftime('%Y-%m-%d %H:%M:%S')}, Python {sys.version.split()[0]}\n")


# ======================================================================

def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass
    cmd = argv[0] if argv else ""
    if cmd == "verify-imports":
        return verify_imports()
    if cmd == "setup":
        try:
            ensure_env()
            ensure_config()
        except (KeyboardInterrupt, EOFError):
            _say("\nУстановка прервана.")
            return 1
        except Exception as e:
            _say(f"Ошибка настройки: {type(e).__name__}: {e}")
            return 1
        return 0
    if cmd == "mark-installed":
        mark_installed()
        return 0
    if cmd == "guard-demo":
        return guard_demo()
    if cmd == "bot-running":
        running = bot_running()
        if running:
            _say("Бот уже запущен (есть свежий сигнал «я работаю» от окна бота).")
        return 0 if running else 1
    if cmd == "explain-check":
        code = int(argv[1]) if len(argv) > 1 and argv[1].lstrip("-").isdigit() else -1
        _say("")
        for line in explain_check(code):
            _say(line)
        return 0
    _say(__doc__ or "")
    return 2


if __name__ == "__main__":
    sys.exit(main())
