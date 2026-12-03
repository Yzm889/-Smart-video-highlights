# -*- coding: utf-8 -*-
"""v1.4.20 回归钉：整片必须用同一把嗓子。

事故（2026-11-09 实跑惩罚者前二十分钟）：用户听完 37 段配音说
「每句的音色、语气都很割裂，没有同一感」。

实测根因：auto 链首选 qwen3tts，而 VoiceDesign 是**按文字描述现场造音色**，
每条请求都重新采样一个发音人。同一段 instruct、三句不同文本：

    逐句采样（do_sample=True, T=0.9）   F0 105.7 / 96.8 / 89.4 Hz   离散 16.8%
    批量一次生成（text=[...]）           F0 100.4 / 91.6 /111.1 Hz   离散 19.3%
    贪心解码（do_sample=False）          F0 101.9 /100.8 / 85.1 Hz   离散 17.5%

也就是说：调采样参数、批量、贪心都救不了 —— 引擎选错了模式。
换成 IndexTTS2 拿固定参考音零样本克隆，同样三句 100.2 / 98.9 / 99.3 Hz，离散 1.4%。

本文件钉住三件事：
  1. auto 链首选克隆路线（indextts2）；
  2. 参考音只复用**一条**（带 instruct 指纹缓存）；【2026-12-02】Qwen3-TTS 已摘除，
     不再现造样本——没有历史缓存就返回 None，由 IndexTTS2 用自带示例音；
  3. 逐句合成必须把同一个 spk 传给引擎，不许让它退回自带默认音。
"""
import hashlib
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import webui_server as S  # noqa: E402,F401
import tts_engines as T  # noqa: E402
import tts2_engines as T2  # noqa: E402


def _cfg(instruct=''):
    return {'engine': 'auto', 'voice': None, 'rate': '+0%', 'instruct': instruct}


def test_auto_prefers_clone_over_per_sentence_design():
    order = T._auto_order()
    assert order[0] == 'indextts2', '逐句 VoiceDesign 会每句换一个人，不能再排第一'
    # 【v1.4.91 变更】Qwen3 移出 auto 兜底（主人实测「每句都像喊出来」，模型层
    # 问题修不掉）——音色样本仍由 Qwen3 的 voice_ref 造一次并缓存（T2.voice_ref），
    # 但合成链不再经过它。
    assert 'qwen3tts' not in order


def test_explicitly_chosen_qwen3_also_clones(tmp_path, monkeypatch):
    """手动把引擎选成「Qwen3-TTS」时，也必须走克隆，不能逐句现场造人。

    v1.4.20 只改了 _auto_order()（auto 档），而「显式选中引擎」在
    local_tts_speak 里走的是另一条分支（if eng_set == 'qwen3tts': order = [...]），
    绕过了 _auto_order()。主人配置恰好是 engine='qwen3tts'，于是他遇到的是：
    自动档已修好、他手里的档没修 —— 「音色不稳定，昨天修过又出现」。
    实测他 2026-11-10 那次 run 的 tts_log：52/52 段全是 qwen3tts。
    """
    monkeypatch.setattr(T, 'tts_local_cfg',
                        lambda: {'engine': 'qwen3tts', 'rate': '+0%', 'instruct': ''})
    monkeypatch.setattr(T2, 'indextts2_ready', lambda: True)
    monkeypatch.setattr(T2, 'qwen3tts_ready', lambda: True)
    monkeypatch.setattr(T2, 'voice_ref', lambda instruct=None: r'C:\ref\voice.wav')
    seen = []

    def fake_idx(text, out, spk=None, **kw):
        seen.append(spk)
        open(out, 'wb').write(b'0' * 4096)
        return True

    def fake_qwen(*a, **k):
        raise AssertionError('显式选 Qwen3 时不该逐句 VoiceDesign 造音色')

    monkeypatch.setattr(T2, 'indextts2_speak', fake_idx)
    monkeypatch.setattr(T2, 'qwen3tts_speak', fake_qwen)
    ok, eng, _ = T.local_tts_speak('第1句话测试', str(tmp_path / 'a.wav'))
    assert ok and eng == 'indextts2', (ok, eng)
    assert seen == [r'C:\ref\voice.wav']
    # 钉住「两条分支必须一致」，防止有人只改一处又让它分叉
    assert T._engine_order_for('qwen3tts')[0] == T._auto_order()[0] == 'indextts2'


def test_voice_ref_reuses_cached_sample(tmp_path, monkeypatch):
    """有历史样本就直接复用（跨集同一把嗓子），且绝不再调 Qwen3 重造。"""
    monkeypatch.setattr(T2, 'BIN_DIR', str(tmp_path))

    def boom(*a, **k):
        raise AssertionError('Qwen3-TTS 已摘除，不许再造参考音')

    monkeypatch.setattr(T2, 'qwen3tts_speak', boom)
    key = hashlib.md5('沉稳男声'.encode('utf-8')).hexdigest()[:10]
    sample = tmp_path / ('voice_ref_%s.wav' % key)
    sample.write_bytes(b'0' * 40000)
    assert T2.voice_ref('沉稳男声') == str(sample)
    assert T2.voice_ref('沉稳男声') == str(sample)


def test_voice_ref_does_not_mint_after_qwen_removal(tmp_path, monkeypatch):
    """【v1.4.101】不再用 Qwen3 现造样本：无历史缓存 → None，且不该为它腾显存。

    旧行为（v1.4.20）是「造一条样本 → 释放 Qwen3 → IndexTTS2 克隆」。
    2026-12-02 主人定摘除 Qwen3-TTS，样本来源改为安装器从 IndexTTS2 参考音复制，
    本函数因此反向钉住：路径里不许再出现「为了造样本去调 qwen3」。
    """
    monkeypatch.setattr(T2, 'BIN_DIR', str(tmp_path))
    called, stopped = [], []
    monkeypatch.setattr(T2, 'qwen3tts_speak',
                        lambda *a, **k: called.append(1) or True)
    monkeypatch.setattr(T2, '_stop_engine', lambda srv: stopped.append(srv))
    assert T2.voice_ref('沉稳男声') is None
    assert not called, '摘除后不许再为造样本启动 Qwen3'
    assert not stopped, '没造样本就不该腾显存'


def test_voice_ref_key_follows_instruct(tmp_path, monkeypatch):
    """用户改音色描述 → 命中另一条样本（缓存键带 instruct 指纹），不能沿用旧嗓子。"""
    monkeypatch.setattr(T2, 'BIN_DIR', str(tmp_path))
    a = tmp_path / ('voice_ref_%s.wav'
                    % hashlib.md5('沉稳男声'.encode('utf-8')).hexdigest()[:10])
    b = tmp_path / ('voice_ref_%s.wav'
                    % hashlib.md5('清亮女声'.encode('utf-8')).hexdigest()[:10])
    a.write_bytes(b'0' * 40000)
    b.write_bytes(b'0' * 40000)
    assert T2.voice_ref('沉稳男声') == str(a)
    assert T2.voice_ref('清亮女声') == str(b)
    assert str(a) != str(b)


def test_voice_ref_none_when_qwen_missing(tmp_path, monkeypatch):
    """无历史样本 → 返回 None，由调用方退回引擎自带示例音（仍是一个固定的人）。"""
    monkeypatch.setattr(T2, 'BIN_DIR', str(tmp_path))
    monkeypatch.setattr(T2, 'qwen3tts_ready', lambda: False)
    assert T2.voice_ref('沉稳男声') is None


def test_speak_passes_same_ref_every_sentence(tmp_path, monkeypatch):
    """逐句合成必须带上同一个参考音；否则 IndexTTS2 用自带默认音，换了音色。"""
    monkeypatch.setattr(T, 'tts_local_cfg', lambda: _cfg())
    monkeypatch.setattr(T2, 'indextts2_ready', lambda: True)
    monkeypatch.setattr(T2, 'voice_ref', lambda instruct=None: r'C:\ref\voice.wav')
    seen = []

    def fake(text, out, **kw):
        seen.append(kw.get('spk'))
        open(out, 'wb').write(b'0' * 4096)
        return True

    monkeypatch.setattr(T2, 'indextts2_speak', fake)
    for i in range(3):
        ok, eng, _ = T.local_tts_speak('第%d句话测试' % i, str(tmp_path / ('n%d.wav' % i)))
        assert ok and eng == 'indextts2'
    assert seen == [r'C:\ref\voice.wav'] * 3


def test_preview_uses_same_voice_as_final(tmp_path, monkeypatch):
    """试听必须用成片那把嗓子（克隆），不能退回 Qwen3 逐句造音色。

    事故（2026-11-09 打包验证）：点试听返回「Qwen3-TTS · VoiceDesign」，
    8 秒才出 32 字，而成片走的是 IndexTTS2 克隆——两条路不一致，
    用户拿试听判断音色会被误导。
    """
    import webui_server as W
    monkeypatch.setattr(W, 'OUTDIR', str(tmp_path))
    monkeypatch.setattr(W, 'tts_local_cfg',
                        lambda: {'engine': 'auto', 'rate': '+0%', 'instruct': ''})
    monkeypatch.setattr(T2, 'indextts2_ready', lambda: True)
    monkeypatch.setattr(T2, 'qwen3tts_ready', lambda: True)
    monkeypatch.setattr(T2, 'voice_ref', lambda instruct=None: r'C://ref.wav')
    monkeypatch.setattr(T2, 'rate_to_speed', lambda r: 1.12)
    seen = {}

    def fake_idx(text, out, spk=None, diag=None):
        seen['spk'] = spk
        open(out, 'wb').write(b'RIFF' + b'0' * 4000)
        return True

    def fake_qwen(*a, **k):
        seen['qwen'] = True
        return False

    monkeypatch.setattr(T2, 'indextts2_speak', fake_idx)
    monkeypatch.setattr(T2, 'qwen3tts_speak', fake_qwen)
    ok, msg, eng, rel = W.tts_test_speak('试听一句话')
    assert ok and eng == 'indextts2', (ok, msg, eng)
    assert seen.get('spk') == r'C://ref.wav'
    assert not seen.get('qwen'), '试听不该走 Qwen3'
