# -*- coding: utf-8 -*-
"""v1.4.100 桌面壳端口选择：必须尊重 PORT，占用时回落。

以前固定 8765/8766/8767，PORT 被忽略——验收时想「另起一份干净实例」就会和
主实例抢端口；webui_server 本身认 PORT，是桌面壳没接上。
"""

import os
import socket
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import desktop as D  # noqa: E402


def _free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    p = s.getsockname()[1]
    s.close()
    return p


def test_pick_port_honours_env(monkeypatch):
    want = _free_port()
    monkeypatch.setenv('PORT', str(want))
    assert D._pick_port() == want, 'PORT 指定了空闲端口就必须用它'


def test_pick_port_falls_back_when_env_busy(monkeypatch):
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    s.listen(1)
    busy = s.getsockname()[1]
    try:
        monkeypatch.setenv('PORT', str(busy))
        got = D._pick_port()
        assert got != busy, '指定端口被占用时不能硬上，必须回落'
        assert got > 0
    finally:
        s.close()


def test_pick_port_ignores_garbage(monkeypatch):
    monkeypatch.setenv('PORT', 'not-a-port')
    assert D._pick_port() > 0, '非法 PORT 不能让启动崩掉'
