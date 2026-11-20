"""tools/build_package.py: что попадает в переносимый ZIP и сканер секретов."""
import os
import sys
import zipfile
from datetime import date

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import build_package as bp  # noqa: E402

REAL_TOKEN = "7712345678:AAF" + "x" * 32          # формат настоящего токена (собирается, а не хранится целиком)
UI_TOKEN = "ui-control-token-value-123456"


def write(root, rel, text="x"):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture
def proj(tmp_path):
    root = tmp_path / "metatraider"
    for rel in ("bot/main.py", "bot/__init__.py", "README-START.txt", "start.bat", "install.bat", "requirements.txt",
                "config/config.example.yaml", "tools/build_package.py", "mql5/MetaTraiderSessions.mq5"):
        write(root, rel)
    write(root, ".env.example", "TELEGRAM_BOT_TOKEN=\nTELEGRAM_CHAT_ID=\nUI_CONTROL_TOKEN=\n")
    # личное и рабочее — в архив не должно попасть
    write(root, ".env", f"TELEGRAM_BOT_TOKEN={REAL_TOKEN}\nTELEGRAM_CHAT_ID=-1009876543\nUI_CONTROL_TOKEN={UI_TOKEN}\n")
    for rel in ("config/config.yaml", "config/config.yaml.bak-2026-11-20", ".venv/Scripts/python.exe",
                "state/state.json", "logs/bot.jsonl", "reports/charts/a.png", "reports/execution.jsonl",
                "metatraider_backup_2026-11-20/bot/main.py", ".git/HEAD", "bot/__pycache__/main.cpython-312.pyc",
                ".coverage", ".idea/misc.xml", "state_old_2026-10-28/state.json", "check.txt", "dist/old.zip",
                ".pytest_cache/v/x", ".env.local"):
        write(root, rel, "private")
    return root


def names(path):
    with zipfile.ZipFile(path) as z:
        return sorted(z.namelist())


def test_package_contains_only_project_files(proj, tmp_path):
    path, files = bp.build(str(proj), str(tmp_path / "out"), today=date(2026, 11, 20), environ={})
    assert os.path.basename(path) == "MetaTraider-portable-2026-11-20.zip"
    assert names(path) == sorted("MetaTraider/" + f for f in (
        ".env.example", "README-START.txt", "bot/__init__.py", "bot/main.py", "config/config.example.yaml",
        "install.bat", "mql5/MetaTraiderSessions.mq5", "requirements.txt", "start.bat", "tools/build_package.py"))


def test_secret_value_from_env_stops_build(proj, tmp_path):
    write(proj, "bot/main.py", f"TOKEN = '{UI_TOKEN}'\n")
    with pytest.raises(bp.SecretFound) as e:
        bp.build(str(proj), str(tmp_path / "out"), environ={})
    assert "MetaTraider/bot/main.py" in str(e.value) and UI_TOKEN not in str(e.value)
    assert os.listdir(tmp_path / "out") == []                 # ни архива, ни .part


def test_telegram_token_pattern_stops_build(proj, tmp_path):
    os.remove(proj / ".env")                                  # даже без .env токен узнаётся по виду
    write(proj, "README-START.txt", f"пример: {REAL_TOKEN}\n")
    with pytest.raises(bp.SecretFound) as e:
        bp.build(str(proj), str(tmp_path / "out"), environ={})
    assert "похоже на токен Telegram-бота" in str(e.value) and REAL_TOKEN not in str(e.value)


def test_filled_assignment_stops_build_empty_is_fine(proj, tmp_path):
    os.remove(proj / ".env")
    write(proj, "config/config.example.yaml", "UI_CONTROL_TOKEN=abcdefgh12345\n")
    with pytest.raises(bp.SecretFound, match="UI_CONTROL_TOKEN"):
        bp.build(str(proj), str(tmp_path / "out"), environ={})
    write(proj, "config/config.example.yaml", "UI_CONTROL_TOKEN=\n# UI_CONTROL_TOKEN= задаётся в .env\n")
    bp.build(str(proj), str(tmp_path / "out"), environ={})


def test_secret_from_environment_variable(proj, tmp_path):
    os.remove(proj / ".env")
    write(proj, "bot/main.py", "chat = 'secret-from-env-777'\n")
    with pytest.raises(bp.SecretFound):
        bp.build(str(proj), str(tmp_path / "out"), environ={"TELEGRAM_BOT_TOKEN": "secret-from-env-777"})


def test_short_values_are_not_treated_as_secrets(proj):
    write(proj, ".env", "TELEGRAM_CHAT_ID=1\nUI_CONTROL_TOKEN=\n")
    assert bp.secret_values(str(proj), environ={}) == []


def test_missing_readme_start_stops(proj, tmp_path):
    os.remove(proj / "README-START.txt")
    with pytest.raises(FileNotFoundError, match="README-START.txt"):
        bp.build(str(proj), str(tmp_path / "out"), environ={})


def test_real_project_selection_has_no_private_files():
    files = [f.replace(os.sep, "/") for f in bp.collect_files(ROOT)]
    assert "README-START.txt" in files and "start.bat" in files and "bot/main.py" in files
    for f in files:
        top = f.split("/")[0]
        assert f not in (".env", "config/config.yaml", "check.txt") and ".bak" not in f
        assert top not in (".venv", "state", "logs", "reports", ".git", ".idea", "dist")
        assert not top.startswith(("metatraider_backup_", "state_old_")) and "__pycache__" not in f


def test_real_project_package_passes_secret_scan(tmp_path):
    path, files = bp.build(ROOT, str(tmp_path), environ={})
    assert bp.scan_zip(path, []) == [] and len(names(path)) == len(files)
