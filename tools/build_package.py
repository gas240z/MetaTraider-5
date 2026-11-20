"""Сборка переносимого пакета MetaTraider-portable-<дата>.zip для другого компьютера с Windows.

    python tools\\build_package.py [--out ПАПКА] [--list]

В архив попадают файлы проекта, кроме личных и рабочих:
.env (кроме .env.example), config\\config.yaml и его копии *.bak*, .venv, state, logs, reports,
metatraider_backup_*, state_old_*, .git, .idea, __pycache__, .pytest_cache, .coverage*, dist,
*.zip, check.txt.

Перед тем как отдать архив, скрипт открывает его и ищет секреты: значения TELEGRAM_BOT_TOKEN,
TELEGRAM_CHAT_ID, UI_CONTROL_TOKEN, MT5_PASSWORD из .env и переменных окружения, строки вида
«TELEGRAM_BOT_TOKEN=<значение>» и всё, что похоже на токен Telegram-бота. Найдено хоть
что-то — архив удаляется, скрипт завершается с ошибкой и называет файл (само значение не печатает).
"""
from __future__ import annotations

import argparse
import fnmatch
import os
import re
import sys
import zipfile
from datetime import date
from typing import Dict, Iterable, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOP = "MetaTraider"                                       # папка внутри архива

SKIP_DIRS = {".git", ".venv", "venv", "state", "logs", "reports", "__pycache__", ".pytest_cache",
             ".idea", ".vscode", "dist", "node_modules"}
SKIP_DIR_GLOBS = ("metatraider_backup_*", "state_old_*")
SKIP_FILES = {".env", os.path.join("config", "config.yaml"), "check.txt"}
SKIP_FILE_GLOBS = ("*.pyc", ".coverage*", "*.zip", "*.tmp", ".env.*", "*.bak*")
KEEP_FILES = {".env.example"}
REQUIRED = ("README-START.txt", "start.bat", "install.bat", "requirements.txt",
            os.path.join("config", "config.example.yaml"), os.path.join("bot", "main.py"))

SECRET_KEYS = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "UI_CONTROL_TOKEN", "MT5_PASSWORD")
TOKEN_RE = re.compile(rb"\b\d{6,12}:[A-Za-z0-9_-]{30,}")                 # токен Telegram-бота
ASSIGN_RE = re.compile(rb"(?im)^[ \t]*(TELEGRAM_BOT_TOKEN|UI_CONTROL_TOKEN|MT5_PASSWORD)[ \t]*=[ \t]*[^\s#]{8,}")


class SecretFound(RuntimeError):
    pass


# ---------------------------------------------------------------- отбор файлов

def _skipped_dir(name: str) -> bool:
    return name in SKIP_DIRS or any(fnmatch.fnmatch(name, g) for g in SKIP_DIR_GLOBS)


def _skipped_file(rel: str) -> bool:
    name = os.path.basename(rel)
    if rel in KEEP_FILES:
        return False
    return rel in SKIP_FILES or any(fnmatch.fnmatch(name, g) for g in SKIP_FILE_GLOBS)


def collect_files(root: str = ROOT) -> List[str]:
    """Относительные пути файлов для архива (разделитель — os.sep), отсортированы."""
    out = []
    for d, dirs, files in os.walk(root):
        dirs[:] = sorted(x for x in dirs if not _skipped_dir(x))
        for f in sorted(files):
            rel = os.path.relpath(os.path.join(d, f), root)
            if not _skipped_file(rel):
                out.append(rel)
    return sorted(out)


# ---------------------------------------------------------------- секреты

def secret_values(root: str = ROOT, environ: Optional[Dict[str, str]] = None) -> List[bytes]:
    """Значения секретов из .env и окружения (короче 5 символов не учитываются — слишком общие)."""
    vals = set()
    env_path = os.path.join(root, ".env")
    if os.path.exists(env_path):
        with open(env_path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    if k.strip() in SECRET_KEYS:
                        vals.add(v.strip().strip('"').strip("'"))
    for k in SECRET_KEYS:
        vals.add(((environ if environ is not None else os.environ).get(k) or "").strip())
    return sorted(v.encode("utf-8") for v in vals if len(v) >= 5)


def scan_bytes(data: bytes, values: Iterable[bytes]) -> List[str]:
    """Причины (без самих значений), по которым содержимое похоже на секрет."""
    why = []
    for v in values:
        if v and v in data:
            why.append("значение секрета из .env")
            break
    if TOKEN_RE.search(data):
        why.append("похоже на токен Telegram-бота")
    m = ASSIGN_RE.search(data)
    if m:
        why.append(f"заполненный {m.group(1).decode()}=")
    return why


def scan_zip(path: str, values: Iterable[bytes]) -> List[Tuple[str, List[str]]]:
    values = list(values)
    hits = []
    with zipfile.ZipFile(path) as z:
        for info in z.infolist():
            why = scan_bytes(z.read(info), values)
            if why:
                hits.append((info.filename, why))
    return hits


# ---------------------------------------------------------------- сборка

def build(root: str = ROOT, out_dir: Optional[str] = None, today: Optional[date] = None,
          environ: Optional[Dict[str, str]] = None) -> Tuple[str, List[str]]:
    missing = [r for r in REQUIRED if not os.path.exists(os.path.join(root, r))]
    if missing:
        raise FileNotFoundError("нет обязательных файлов: " + ", ".join(missing))
    out_dir = out_dir or os.path.join(root, "dist")
    os.makedirs(out_dir, exist_ok=True)
    name = f"MetaTraider-portable-{(today or date.today()).isoformat()}.zip"
    final = os.path.join(out_dir, name)
    tmp = final + ".part"
    files = collect_files(root)
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as z:
            for rel in files:
                z.write(os.path.join(root, rel), f"{TOP}/{rel.replace(os.sep, '/')}")
        hits = scan_zip(tmp, secret_values(root, environ))
        if hits:
            raise SecretFound("; ".join(f"{f}: {', '.join(w)}" for f, w in hits))
        os.replace(tmp, final)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return final, files


def main(argv: Optional[List[str]] = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass
    ap = argparse.ArgumentParser(prog="python tools/build_package.py")
    ap.add_argument("--out", default=None, help="куда положить ZIP (по умолчанию папка dist в проекте)")
    ap.add_argument("--list", action="store_true", help="напечатать список файлов архива")
    args = ap.parse_args(argv)
    try:
        path, files = build(ROOT, args.out)
    except SecretFound as e:
        print("ОСТАНОВЛЕНО: в архив попали секреты, архив удалён.")
        print("Где найдено: " + str(e))
        print("Уберите секрет из этих файлов (значения храните только в .env) и соберите снова.")
        return 1
    except FileNotFoundError as e:
        print(f"ОСТАНОВЛЕНО: {e}")
        return 1
    if args.list:
        for f in files:
            print("  " + f.replace(os.sep, "/"))
    size = os.path.getsize(path)
    print(f"Готово: {path}")
    print(f"Файлов: {len(files)}, размер: {size / 1024:.0f} КБ. Проверка на секреты пройдена.")
    print("Без .env, config\\config.yaml, state, logs, reports, .venv и резервных копий.")
    print("На другом компьютере: распаковать, открыть README-START.txt, дважды кликнуть start.bat.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
