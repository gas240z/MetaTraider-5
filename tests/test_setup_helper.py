"""tools/setup_helper.py: .env и config.yaml при установке, только DEMO, бот уже запущен, объяснение check."""
import json
import os
import random
import shutil
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import setup_helper as sh  # noqa: E402

from bot.config import load_config  # noqa: E402

TOKEN = "1234567890:AAH-fake-test-token-01"   # короче настоящего: сканер сборки его не считает секретом


@pytest.fixture
def proj(tmp_path):
    (tmp_path / "config").mkdir()
    shutil.copy(os.path.join(ROOT, ".env.example"), tmp_path / ".env.example")
    shutil.copy(os.path.join(ROOT, "config", "config.example.yaml"), tmp_path / "config" / "config.example.yaml")
    return tmp_path


def answers(*items):
    it = iter(items)
    return lambda prompt="": next(it)


def env_values(path):
    out = {}
    for line in open(path, encoding="utf-8"):
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.rstrip("\n").split("=", 1)
            out[k.strip()] = v
    return out


# ---------------------------------------------------------------- .env

def test_env_created_with_token_and_random_ui_token(proj, capsys):
    assert sh.ensure_env(str(proj), ask_secret=answers(TOKEN), ask=answers("-100123")) is True
    v = env_values(proj / ".env")
    assert v["TELEGRAM_BOT_TOKEN"] == TOKEN and v["TELEGRAM_CHAT_ID"] == "-100123"
    assert len(v["UI_CONTROL_TOKEN"]) >= 24
    assert TOKEN not in capsys.readouterr().out                     # токен на экран не выводится


def test_env_skip_telegram_with_enter(proj):
    sh.ensure_env(str(proj), ask_secret=answers(""), ask=answers())
    v = env_values(proj / ".env")
    assert v["TELEGRAM_BOT_TOKEN"] == "" and v["TELEGRAM_CHAT_ID"] == "" and v["UI_CONTROL_TOKEN"]


def test_ui_tokens_differ_between_installs(proj, tmp_path_factory):
    other = tmp_path_factory.mktemp("other")
    shutil.copy(proj / ".env.example", other / ".env.example")
    sh.ensure_env(str(proj), ask_secret=answers(""), ask=answers())
    sh.ensure_env(str(other), ask_secret=answers(""), ask=answers())
    assert env_values(proj / ".env")["UI_CONTROL_TOKEN"] != env_values(other / ".env")["UI_CONTROL_TOKEN"]


def test_existing_env_is_never_overwritten(proj):
    (proj / ".env").write_text("TELEGRAM_BOT_TOKEN=keep\n", encoding="utf-8")
    assert sh.ensure_env(str(proj), ask_secret=answers(TOKEN), ask=answers("1")) is False
    assert (proj / ".env").read_text(encoding="utf-8") == "TELEGRAM_BOT_TOKEN=keep\n"


# ---------------------------------------------------------------- config.yaml

def test_config_created_demo_with_random_magic(proj):
    assert sh.ensure_config(str(proj), ask=answers(""), rng=random.Random(1)) is True
    cfg = load_config(str(proj / "config" / "config.yaml"))
    assert cfg.mode == "DEMO" and cfg.live_enabled is False
    assert cfg.runtime.magic != sh.MAIN_PC_MAGIC and sh.MAGIC_MIN <= cfg.runtime.magic <= sh.MAGIC_MAX
    example = load_config(str(proj / "config" / "config.example.yaml"))
    assert cfg.symbols == example.symbols and cfg.risk == example.risk and cfg.strategy == example.strategy


def test_config_forces_demo_even_if_example_says_live(proj):
    p = proj / "config" / "config.example.yaml"
    text = p.read_text(encoding="utf-8").replace("mode: DEMO", "mode: LIVE", 1).replace(
        "live_enabled: false", "live_enabled: true", 1)
    p.write_text(text, encoding="utf-8")
    sh.ensure_config(str(proj), ask=answers("555555"))
    cfg = load_config(str(proj / "config" / "config.yaml"))
    assert (cfg.mode, cfg.live_enabled, cfg.runtime.magic) == ("DEMO", False, 555555)


def test_magic_of_main_pc_and_garbage_rejected(proj, capsys):
    m = sh.ask_magic(answers(str(sh.MAIN_PC_MAGIC), "abc", "-5", "777777"))
    assert m == 777777
    assert "magic бота на основном компьютере" in capsys.readouterr().out


def test_random_magic_never_main_pc():
    class Rng:
        vals = iter([sh.MAIN_PC_MAGIC, sh.MAIN_PC_MAGIC, 424242])

        def randint(self, a, b):
            return next(self.vals)
    assert sh.random_magic(Rng()) == 424242


def test_two_bots_warning_shown(capsys):
    sh.ask_magic(answers(""))
    assert "нельзя запускать двух ботов" in capsys.readouterr().out


def test_existing_config_is_never_overwritten(proj):
    sh.ensure_config(str(proj), ask=answers("123456"))
    before = (proj / "config" / "config.yaml").read_bytes()
    assert sh.ensure_config(str(proj), ask=answers("999999")) is False
    assert (proj / "config" / "config.yaml").read_bytes() == before


# ---------------------------------------------------------------- guard-demo

def test_guard_demo_ok_and_live_refused(proj, capsys):
    sh.ensure_config(str(proj), ask=answers("123456"))
    assert sh.guard_demo(str(proj)) == 0
    p = proj / "config" / "config.yaml"
    p.write_text(p.read_text(encoding="utf-8").replace("mode: DEMO", "mode: LIVE", 1).replace(
        "live_enabled: false", "live_enabled: true", 1), encoding="utf-8")
    assert sh.guard_demo(str(proj)) == 3
    assert "ОТКАЗ" in capsys.readouterr().out


def test_guard_demo_without_config(proj):
    assert sh.guard_demo(str(proj)) == 1


# ---------------------------------------------------------------- bot-running

def _heartbeat(proj, status, age):
    cfg = load_config(str(proj / "config" / "config.yaml"))
    path = os.path.join(str(proj), os.path.dirname(cfg.runtime.state_file), "heartbeat.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"pid": 1, "status": status, "ts": time.time() - age, "written_at": "x"}, f)


def test_bot_running_by_fresh_heartbeat(proj, monkeypatch):
    sh.ensure_config(str(proj), ask=answers("123456"))
    monkeypatch.chdir(proj)
    assert sh.bot_running(str(proj)) is False
    _heartbeat(proj, "running", 2)
    assert sh.bot_running(str(proj)) is True
    _heartbeat(proj, "running", 120)
    assert sh.bot_running(str(proj)) is False
    _heartbeat(proj, "stopped", 1)
    assert sh.bot_running(str(proj)) is False


# ---------------------------------------------------------------- прочее

def test_explain_check_plain_words():
    assert "пройдена" in sh.explain_check(0)[0]
    assert any("Algo Trading" in line for line in sh.explain_check(1))
    assert "код 7" in sh.explain_check(7)[0]


def test_required_modules_cover_bot_dependencies():
    mods = sh.required_modules()
    for m in ("matplotlib", "fastapi", "uvicorn", "yaml", "requests"):
        assert m in mods
    assert ("MetaTrader5" in mods) == (os.name == "nt")


def test_verify_imports_reports_missing():
    assert sh.verify_imports(["json"]) == 0
    assert sh.verify_imports(["json", "no_such_module_xyz"]) == 1
