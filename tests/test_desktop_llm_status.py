# -*- coding: utf-8 -*-
"""桌面环境卡：云端与本地文字模型必须按各自路线判定就绪。"""
import json
import os

import pytest

import webui_server as _host  # noqa: F401  先加载宿主，避免循环导入
import handler as H

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _local_status(monkeypatch, cfg, pull_running=True):
    """直接执行真实状态处理器，不发网络请求。"""
    instance = H.Handler.__new__(H.Handler)
    captured = {}
    instance._send = lambda code, body, kind: captured.update(
        code=code, payload=json.loads(body.decode('utf-8')))
    instance._local_infer_probe_async = lambda: {
        'ok': True, 'msg': '本地推理可用', 'running': False,
    }
    monkeypatch.setattr(H._w, 'local_llm_cfg', lambda: dict(cfg))
    monkeypatch.setattr(H._w, 'local_llm_enabled', lambda: True)
    monkeypatch.setattr(H._w, 'local_llm_ping', lambda: (True, '服务可达'))
    monkeypatch.setattr(H._w, '_installed_local_models', lambda: ['qwen3.5:9b'])
    monkeypatch.setattr(H._w, 'ollama_service_state', lambda: {'installed': True, 'running': False})
    monkeypatch.setattr(H._w, 'LOCAL_PULL', {
        'running': pull_running, 'model': '', 'ok': True, 'msg': '', 'pct': 0,
    })
    monkeypatch.setattr(H._w, 'OLLAMA_INSTALL', {'running': False, 'ok': True, 'msg': ''})
    instance._get_local_status()
    assert captured['code'] == 200
    return captured['payload']


@pytest.mark.parametrize('cfg,source', [
    ({'model': 'Qwen/Qwen3.5-9B', 'source': 'cloud'}, 'cloud'),
    ({'model': 'qwen3.5:9b', 'source': 'local'}, 'local'),
])
def test_status_reports_effective_llm_source(monkeypatch, cfg, source):
    data = _local_status(monkeypatch, cfg)
    assert data['source'] == source
    assert data['model'] == cfg['model']
    assert data['ready'] is True


def test_cloud_status_never_starts_paid_inference_probe(monkeypatch):
    instance = H.Handler.__new__(H.Handler)
    instance._local_infer_probe_async = lambda: pytest.fail('云端状态巡检不得启动真实推理')
    monkeypatch.setattr(H.Handler, '_local_infer_probe_async', instance._local_infer_probe_async)
    data = _local_status(
        monkeypatch, {'model': 'Qwen/Qwen3.5-9B', 'source': 'cloud'}, pull_running=False)
    assert data['infer_ok'] is True
    assert '不触发推理' in data['infer_msg']


def test_cloud_branch_uses_cloud_readiness_not_ollama_installation():
    with open(os.path.join(ROOT, 'static', 'desktop', 'desktop.js'), encoding='utf-8') as f:
        js = f.read()
    cloud = js.split('} else if(cloudLlm){', 1)[1].split('\n  } else {', 1)[0]
    assert 'txtOk = !!L.ready' in cloud
    assert 'L.installed' not in cloud, '云端模型名不得拿去匹配本机 Ollama 模型列表'
    assert '云端模型 · 接口可达，无需安装到 Ollama' in cloud
    assert "okB('云端就绪')" in cloud


def test_core_readiness_only_requires_ollama_for_local_llm():
    with open(os.path.join(ROOT, 'static', 'desktop', 'desktop.js'), encoding='utf-8') as f:
        js = f.read()
    assert 'const coreOk = (cloudLlm ? txtOk : (ollamaUp && txtOk)) && !!(W && W.ready);' in js
    local = js.split('\n  } else {\n    txtOk = (L.installed || [])', 1)[1].split('\n  }', 1)[0]
    assert "okB('本地就绪')" in local
