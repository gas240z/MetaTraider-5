"""Атомарная запись файлов, устойчивая к блокировкам Windows.

В Windows os.replace() падает с PermissionError (WinError 5 / 32), если целевой
файл в этот момент открыт другим процессом: дашбордом, антивирусом,
индексатором IDE. Блокировка длится миллисекунды, поэтому замену повторяем
несколько раз с короткой паузой. Если файл занят дольше — исключение
пробрасывается, временный файл удаляется.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from typing import Any, Callable

REPLACE_ATTEMPTS = 20
REPLACE_DELAY_SEC = 0.05


def replace_with_retry(src: str, dst: str, *, attempts: int = REPLACE_ATTEMPTS,
                       delay: float = REPLACE_DELAY_SEC,
                       sleep: Callable[[float], None] = time.sleep) -> None:
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            sleep(delay)


def atomic_write_text(path: str, text: str, *, fsync: bool = False, prefix: str = ".tmp-",
                      sleep: Callable[[float], None] = time.sleep) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            if fsync:
                f.flush()
                os.fsync(f.fileno())
        replace_with_retry(tmp, path, sleep=sleep)
    except BaseException:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path: str, data: Any, *, fsync: bool = False, indent: Any = None,
                      prefix: str = ".tmp-") -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=indent), fsync=fsync, prefix=prefix)
