"""Находки аудита: проверки фиксируют ТЕКУЩЕЕ поведение, которое стоит знать (код не меняется)."""
import pytest

from env import AuditEnv
from fakes import position
from bot.mt5_gateway import MT5Gateway


class MT5NoAnswer:
    """MetaTrader5.positions_get() возвращает None при ошибке связи с терминалом (IPC)."""

    def positions_get(self):
        return None


def test_finding_gateway_maps_none_positions_to_empty_list():
    gw = MT5Gateway.__new__(MT5Gateway)
    gw.mt5 = MT5NoAnswer()
    assert gw.positions(20261019) == []          # «не удалось прочитать» неотличимо от «позиций нет»


def test_finding_kill_switch_marks_closed_when_positions_unreadable(tmp_path):
    """Если в момент kill-switch терминал не отдаёт список позиций (None -> []), бот считает,
    что позиций нет: positions_closed=True, повторной попытки закрыть не будет.
    Позиции у брокера остаются со своими SL/TP."""
    e = AuditEnv(tmp_path)
    e.bot.start()
    real = [position("GBPUSDm", ticket=1)]
    e.gw.pos = real
    e.gw.positions = lambda magic: []             # как MT5Gateway при positions_get() == None
    e.bot.kill.trigger("проверка")
    ks = e.bot.state.global_.kill_switch
    assert ks.active and ks.positions_closed is True
    assert real                                   # позиция на самом деле не закрыта
