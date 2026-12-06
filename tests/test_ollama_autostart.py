# -*- coding: utf-8 -*-
"""Ollama 自动启动：只拉起服务，不隐式安装或下载模型。"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import webui_server as S  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_autostart(monkeypatch):
    monkeypatch.setitem(S._OLLAMA_AUTO_STATE, 'last_attempt', 0.0)


def test_already_running_does_not_spawn(monkeypatch):
    monkeypatch.setattr(S, 'ollama_service_state',
                        lambda: {'installed': True, 'running': True, 'exe': 'ollama.exe'})
    monkeypatch.setattr(S, 'start_ollama_service',
                        lambda exe: pytest.fail('已运行时不得重复启动'))
    assert S.ensure_ollama_service(wait=False) is True


def test_installed_service_autostarts_without_model_pull(monkeypatch):
    calls = []
    monkeypatch.setattr(S, 'ollama_service_state',
                        lambda: {'installed': True, 'running': False, 'exe': r'C:\Ollama\ollama.exe'})
    monkeypatch.setattr(S, 'start_ollama_service', lambda exe: calls.append(exe) or True)
    monkeypatch.setattr(S, 'dispatch_ollama_install',
                        lambda *a: pytest.fail('自动启动不得进入安装/下载流程'))
    assert S.ensure_ollama_service(wait=False) is True
    assert calls == [r'C:\Ollama\ollama.exe']


def test_missing_ollama_returns_without_install(monkeypatch):
    monkeypatch.setattr(S, 'ollama_service_state',
                        lambda: {'installed': False, 'running': False, 'exe': ''})
    monkeypatch.setattr(S, 'start_ollama_service',
                        lambda exe: pytest.fail('未安装时不得启动空路径'))
    assert S.ensure_ollama_service(wait=False) is False


def test_task_wait_covers_service_startup(monkeypatch):
    states = iter([
        {'installed': True, 'running': False, 'exe': 'ollama.exe'},
        {'installed': True, 'running': True, 'exe': 'ollama.exe'},
    ])
    monkeypatch.setattr(S, 'ollama_service_state', lambda: next(states))
    monkeypatch.setattr(S, 'start_ollama_service', lambda exe: True)
    assert S.ensure_ollama_service(wait=True, timeout=1) is True


def test_concurrent_clicks_do_not_spawn_process_storm(monkeypatch):
    calls = []
    monkeypatch.setattr(S, 'ollama_service_state',
                        lambda: {'installed': True, 'running': False, 'exe': 'ollama.exe'})
    monkeypatch.setattr(S, 'start_ollama_service', lambda exe: calls.append(exe) or True)
    assert S.ensure_ollama_service(wait=False) is True
    assert S.ensure_ollama_service(wait=False) is True
    assert len(calls) == 1, '20 秒去重窗口内只能发出一次启动命令'


def test_boot_and_every_task_entry_are_wired():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, 'handler.py'), encoding='utf-8') as f:
        src = f.read()
    spawn = src[src.index('    def _spawn(self, fn, req):'):src.index('    # ==================== HTTP 路由处理器')]
    boot = src[src.index('def start_server('):]
    assert '_w.ensure_ollama_service_async()' in spawn
    assert '_w.ensure_ollama_service(wait=True, timeout=30)' in spawn
    assert '_w.ensure_ollama_service_async()' in boot
