# -*- coding: utf-8 -*-
"""v1.4.101 CosyVoice3 影视解说回归钉。

钉住四件事：
  1. 配置白名单：cosy_mode(plain/story) + cosy_rate(4~6)，非法值回落默认；
  2. 情感指令：plain 全片一个基调，story 按情绪词映射，且指令里不含语速字样
     （节奏统一由 cosy_rate 的 atempo 归一化保证，不能让 instruct 改语速）；
  3. worker 协议：instruct 透传、v3 instruct 补官方前缀、chunk 全拼接；
  4. 前端设置：两个控件存在、保存与回填都接线。
"""
import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import tts_engines as T  # noqa: E402


# ---------------------------------------------------------------------------
# 1. 配置
# ---------------------------------------------------------------------------

def test_cosy_cfg_defaults():
    c = T.tts_local_cfg()
    assert c['cosy_mode'] in ('plain', 'story')
    assert 4.0 <= c['cosy_rate'] <= 6.0


def test_cosy_cfg_whitelist(monkeypatch):
    good = {'tts_local': {'cosy_mode': 'story', 'cosy_rate': 5.5}}
    monkeypatch.setattr(T, 'load_ai_config', lambda: good)
    c = T.tts_local_cfg()
    assert c['cosy_mode'] == 'story'
    assert c['cosy_rate'] == 5.5
    # 非法值回落
    bad = {'tts_local': {'cosy_mode': 'whatever', 'cosy_rate': 99}}
    monkeypatch.setattr(T, 'load_ai_config', lambda: bad)
    c = T.tts_local_cfg()
    assert c['cosy_mode'] == 'plain'
    assert c['cosy_rate'] == 6.0


# ---------------------------------------------------------------------------
# 2. 情感指令映射
# ---------------------------------------------------------------------------

def test_plain_mode_ignores_emotion():
    a = T.cosy_emotion_instruct('plain', '悲伤')
    b = T.cosy_emotion_instruct('plain', '紧张')
    assert a == b, '平淡模式下所有句子必须同一个基调'


def test_story_mode_maps_emotion():
    a = T.cosy_emotion_instruct('story', '紧张')
    b = T.cosy_emotion_instruct('story', '悲伤')
    assert a != b, '剧情模式下不同情绪必须不同指令'
    assert '紧张' in a
    assert '悲伤' in b


def test_story_unknown_falls_back_to_plain():
    unknown = T.cosy_emotion_instruct('story', '不存在的情绪')
    assert unknown == T.cosy_emotion_instruct('plain', '')


def test_instruct_has_no_rate_words():
    """节奏由 cosy_rate 控制，instruct 不能出现"语速/快慢"字样。"""
    for emo in ['紧张', '悲伤', '恐惧', '严肃', '激动', '未知']:
        ins = T.cosy_emotion_instruct('story', emo)
        assert '语速' not in ins and '快慢' not in ins and '加速' not in ins, (
            '情绪指令不得含语速控制词: %s' % ins)


# ---------------------------------------------------------------------------
# 3. worker 协议
# ---------------------------------------------------------------------------

def test_worker_synth_uses_instruct2(monkeypatch):
    """instruct 非空时必须走 inference_instruct2，且 chunk 全拼接。"""
    import cosyvoice_worker as W

    calls = []

    class FakeModel:
        # 用 numpy 模拟 chunk（_synth 里 torch.cat 会被 monkeypatch 成 np.concatenate）
        sample_rate = 24000
        def inference_instruct2(self, text, instruct, ref, **kw):
            calls.append(('instruct2', text, instruct))
            import numpy as np
            return iter([{'tts_speech': np.random.rand(1, 3000).astype('float32')},
                         {'tts_speech': np.random.rand(1, 4000).astype('float32')}])
        def inference_zero_shot(self, *a, **kw):
            calls.append(('zero_shot',))
            import numpy as np
            return iter([{'tts_speech': np.random.rand(1, 3000).astype('float32')}])

    import numpy as np
    import soundfile as sf
    # torch 只在 CosyVoice 自己的 venv 里（主环境/CI 都没有）：缺了就跳过，
    # 别让「没装 GPU 依赖」变成一条假红（2026-12-03 全量实测暴露）。
    torch = pytest.importorskip('torch')
    torchaudio = pytest.importorskip('torchaudio')

    # 测试环境无 torchcodec，用 numpy 拼 + soundfile 写替代 torchaudio 后端
    frames = {}
    def fake_cat(chunks, dim=-1):
        return np.concatenate(chunks, axis=dim)
    def fake_save(path, audio, sr):
        frames['data'] = audio
        sf.write(path, audio.T, sr)

    monkeypatch.setattr(torch, 'cat', fake_cat)
    monkeypatch.setattr(torchaudio, 'save', fake_save)

    out = os.path.join(ROOT, '.dsh_tools', '_test_cosy_instruct.wav')
    try:
        ok = W._synth(FakeModel(), '测试文本', '/fake/ref.wav', out,
                      instruct='压抑、紧张的语气')
        assert ok is True
        assert calls and calls[0][0] == 'instruct2'
        assert 'You are a helpful assistant.' in calls[0][2]
        assert '<|endofprompt|>' in calls[0][2]
        assert frames['data'].shape[-1] == 7000, '两个 chunk 必须拼接成 300 帧'
    finally:
        if os.path.exists(out):
            os.unlink(out)


def test_worker_synth_zero_shot_fallback(monkeypatch):
    """instruct 为空时走 zero-shot，仍只作为兜底。"""
    import cosyvoice_worker as W
    import numpy as np
    import soundfile as sf
    torch = pytest.importorskip('torch')
    torchaudio = pytest.importorskip('torchaudio')
    calls = []

    class FakeModel:
        sample_rate = 24000
        def inference_zero_shot(self, *a, **kw):
            calls.append('zero_shot')
            return iter([{'tts_speech': np.random.rand(1, 3000).astype('float32')}])

    monkeypatch.setattr(torch, 'cat', lambda chunks, dim=-1: np.concatenate(chunks, axis=dim))
    monkeypatch.setattr(torchaudio, 'save', lambda path, audio, sr: sf.write(path, audio.T, sr))

    out = os.path.join(ROOT, '.dsh_tools', '_test_cosy_zeroshot.wav')
    try:
        ok = W._synth(FakeModel(), '测试', '/fake/ref.wav', out, prompt_text='参考文本')
        assert ok is True
        assert calls == ['zero_shot']
    finally:
        if os.path.exists(out):
            os.unlink(out)


def test_worker_source_has_instruct_protocol():
    p = os.path.join(ROOT, 'cosyvoice_worker.py')
    src = open(p, encoding='utf-8').read()
    assert "req.get('instruct')" in src
    assert 'instruct=instruct' in src
    assert 'torch.cat(chunks' in src, 'chunk 拼接必须在 worker 里'


# ---------------------------------------------------------------------------
# 4. 前端
# ---------------------------------------------------------------------------

def test_frontend_has_cosy_controls():
    html = open(os.path.join(ROOT, 'static', 'desktop', 'index.html'), encoding='utf-8').read()
    assert 'id="setCosyMode"' in html
    assert 'id="setCosyRate"' in html
    # 5.0 必须是默认选中
    m = re.search(r'<option value="5\.0"\s+selected>', html)
    assert m, '5.0 字/秒必须是推荐默认档'


def test_frontend_wires_cosy_controls():
    js = open(os.path.join(ROOT, 'static', 'desktop', 'desktop.js'), encoding='utf-8').read()
    assert "cosy_mode: ($('setCosyMode') || {}).value || 'plain'" in js
    assert "cosy_rate: +($('setCosyRate') || {}).value || 5.0" in js
    assert "_cm.value = cfg.cosy_mode || 'plain'" in js
    assert "_cr.value = String(cfg.cosy_rate || 5.0)" in js


def test_default_ref_prefers_narration_voice(monkeypatch, tmp_path):
    """有解说男时，旧配置「中文女」必须自动切到解说男。"""
    vdir = tmp_path / 'models' / 'cosyvoice' / 'voices'
    vdir.mkdir(parents=True)
    (vdir / '解说男.wav').write_bytes(b'x' * 30000)
    (vdir / '中文女.wav').write_bytes(b'x' * 30000)

    import paths
    monkeypatch.setattr(paths, 'data_root', lambda h: str(tmp_path))
    monkeypatch.setattr(T, 'tts_local_cfg',
                        lambda: {'cosy_voice': '中文女'})
    p = T._cosyvoice_ref_wav()
    assert p and os.path.basename(p) == '解说男.wav', '应自动切到解说男'


def test_default_ref_falls_back_to_female(monkeypatch, tmp_path):
    """只有中文女时仍能用（不哑）。"""
    vdir = tmp_path / 'models' / 'cosyvoice' / 'voices'
    vdir.mkdir(parents=True)
    (vdir / '中文女.wav').write_bytes(b'x' * 30000)

    import paths
    monkeypatch.setattr(paths, 'data_root', lambda h: str(tmp_path))
    monkeypatch.setattr(T, 'tts_local_cfg',
                        lambda: {'cosy_voice': '中文女'})
    p = T._cosyvoice_ref_wav()
    assert p and os.path.basename(p) == '中文女.wav'


def test_narration_ref_built_from_indextts2(monkeypatch, tmp_path):
    """安装器优先从 IndexTTS2 已有参考音复制，而不是官方温柔示例音。"""
    import webui_server as S
    import tts2_engines as T2
    src_dir = tmp_path / 'bin'
    src_dir.mkdir()
    src = src_dir / 'voice_ref_aaa.wav'
    src.write_bytes(b'R' * 40000)
    monkeypatch.setattr(T2, 'BIN_DIR', str(src_dir))
    voices = tmp_path / 'voices'
    out = S._make_narration_ref(str(voices))
    assert out and os.path.basename(out) == '解说男.wav'
    assert (voices / '解说男.txt').exists()
    assert os.path.getsize(out) == 40000


def test_handler_whitelists_cosy_fields():
    hd = open(os.path.join(ROOT, 'handler.py'), encoding='utf-8').read()
    assert "cmode in ('plain', 'story')" in hd
    assert "cur['cosy_rate'] = _cr" in hd
