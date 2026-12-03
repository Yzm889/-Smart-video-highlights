# -*- coding: utf-8 -*-
"""v1.4.16 双新引擎契约：Qwen3-TTS VoiceDesign + IndexTTS2 接管默认链。

主人拍板「放弃以前的」：SAPI / edge / MeloTTS / ChatTTS / CosyVoice
全部退出 auto 与设置页下拉，代码保留作回滚。
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import webui_server as S  # noqa: E402,F401
import tts_engines as T  # noqa: E402
import tts2_engines as T2  # noqa: E402

JS = os.path.join(ROOT, 'static', 'desktop', 'desktop.js')
SPEC = os.path.join(ROOT, 'FrameCut.spec')


def test_auto_order_is_only_new_engines():
    # v1.4.20：克隆优先。qwen3tts 逐句 VoiceDesign 会每句换一个发音人
    # （F0 离散 16.8%），只留作“造一次音色样本”和克隆故障时的兜底。
    # 【v1.4.91 变更】主人实测 Qwen3 兜底「每句都像喊出来」且音色漂移是模型层
    # 问题——Qwen3 移出 auto 链（IndexTTS2 失败直接落 edge），显式选 qwen3tts 仍可用。
    assert T._auto_order() == ['indextts2', 'edge', 'chattts', 'sherpa', 'sapi']
    assert 'qwen3tts' not in T._auto_order(), 'Qwen3 不再作为 auto 兜底（喊叫+音色漂移）'


def test_prosody_marks_reach_new_engines():
    """旧引擎把 {情绪}/{停顿} 全剥掉；新引擎必须真的消费它们。"""
    hint, vec = T._tts2_style('注意看{情绪:紧张}，他突然停下{停顿:0.8}。')
    assert '紧张' in hint
    assert vec == T2.EMO_VECTORS['紧张'] and len(vec) == 8
    clean = T._tts2_clean('注意看{情绪:紧张}，他突然停下{停顿:0.8}。')
    assert '{' not in clean and '}' not in clean and '情绪' not in clean


def test_label_reports_new_engine(monkeypatch):
    # 两个引擎现在都真的装好了，必须同时钉住状态，否则断言依赖本机资产
    monkeypatch.setattr(T2, 'qwen3tts_ready', lambda: True)
    monkeypatch.setattr(T2, 'indextts2_ready', lambda: False)
    monkeypatch.setattr(T, 'load_ai_config',
                        lambda: {'tts_local': {'engine': 'auto'}})
    monkeypatch.setattr(T, '_cloud_tts_ready', lambda: False)
    # 【v1.4.91 变更】Qwen3 移出 auto 链——indextts2 不可用时落 edge-tts 兜底
    # 【CI 稳定】mock edge 可用（CI 无网络，edge 探测含服务端可达检查会 False）
    monkeypatch.setattr(T, 'edge_tts_available', lambda: True)
    assert 'edge-tts' in T.local_tts_label(),         'indextts2 不可用时 auto 应落 edge 兜底（Qwen3 已移出链）'
    monkeypatch.setattr(T2, 'qwen3tts_ready', lambda: False)
    monkeypatch.setattr(T, 'edge_tts_available', lambda: False)
    assert '未安装' in T.local_tts_label(), '全链不可用才报未安装'


def test_auto_dispatches_to_indextts2_with_fixed_ref(monkeypatch, tmp_path):
    """v1.4.20：auto 走克隆，且每句都带同一个参考音。

    以前这条断言的是「auto 交给 qwen3tts」——恰恰是音色割裂的根源：
    VoiceDesign 每条请求重新采样发音人。现在 Qwen3 只负责造参考音。
    """
    monkeypatch.delattr(T._TLS, 'tts_engine', raising=False)
    monkeypatch.setattr(T, 'load_ai_config',
                        lambda: {'tts_local': {'engine': 'auto'}})
    monkeypatch.setattr(T2, 'indextts2_ready', lambda: True)
    monkeypatch.setattr(T2, 'voice_ref', lambda instruct=None: r'C:\ref\voice.wav')
    called = []

    def _speak(text, out, **kw):
        called.append((text, kw))
        with open(out, 'wb') as f:
            f.write(b'RIFF' + b'0' * 100)
        return True
    monkeypatch.setattr(T2, 'indextts2_speak', _speak)
    ok, eng, path = T.local_tts_speak(
        '注意看{情绪:紧张}，这个男人叫弗兰克。', str(tmp_path / 'n.wav'))
    assert ok is True and eng == 'indextts2', (ok, eng)
    assert called[0][1].get('spk') == r'C:\ref\voice.wav', '必须传固定参考音'
    assert called[0][1].get('emo_vector') == T2.EMO_VECTORS['紧张'], '情绪词必须进向量'
    assert '{' not in called[0][0] and '情绪' not in called[0][0]
    assert os.path.isfile(path)


def test_no_engine_ready_fails_loudly(monkeypatch, tmp_path):
    """整条兜底链都不可用时必须明确返回失败，不许静默"成功"。

    【2026-12-03】auto 链是 ['indextts2','edge','chattts','sherpa','sapi']，
    Windows 上 sapi 恒可用——旧断言「没装两个新引擎就失败」在真机上恒假（CI Linux
    上才偶然通过）。这里把所有兜底显式关掉，钉的才是「全链失败要如实报错」。
    """
    monkeypatch.delattr(T._TLS, 'tts_engine', raising=False)
    monkeypatch.setattr(T, 'load_ai_config',
                        lambda: {'tts_local': {'engine': 'auto'}})
    monkeypatch.setattr(T2, 'qwen3tts_ready', lambda: False)
    monkeypatch.setattr(T2, 'indextts2_ready', lambda: False)
    for _n in ('edge_tts_available', 'chattts_available', 'sherpa_tts_available'):
        monkeypatch.setattr(T, _n, lambda: False)
    monkeypatch.setattr(T, 'sapi_tts', lambda *a, **k: False)
    ok, eng, _p = T.local_tts_speak('测试', str(tmp_path / 'n.wav'))
    assert ok is False and eng is None


def test_workers_are_registered_in_spec():
    """worker 是独立 venv 调用的脚本，不登记进 datas 打包版里两个引擎全废。"""
    spec = open(SPEC, encoding='utf-8').read()
    assert "('qwen3tts_worker.py', '.')" in spec
    assert "('indextts2_worker.py', '.')" in spec
    for name in ('qwen3tts_worker.py', 'indextts2_worker.py'):
        assert os.path.isfile(os.path.join(ROOT, name))
        assert "'qwen_tts'" not in open(os.path.join(ROOT, name), encoding='utf-8').read() \
            or name == 'qwen3tts_worker.py'


def test_frontend_dropdown_has_no_legacy_engines():
    js = open(JS, encoding='utf-8').read()
    start = js.index('const TTS_ENGINES')
    block = js[start:start + 400]
    assert 'qwen3tts' in block and 'indextts2' in block
    for legacy in ("'cosyvoice'", "'sherpa'", "'sapi'", "'chattts'"):
        assert legacy not in block, '下拉里仍有旧引擎 %s' % legacy


def test_qwen3tts_label_matches_its_real_behaviour():
    """选了 Qwen3 之后实际也是克隆，标签不能再说「逐句文字造音色」。

    修 P1-3 之前 qwen3tts 排在链首、逐句 VoiceDesign 现造人，标签写
    「文字造音色」是对的；修完之后它退到第二位、由 IndexTTS2 克隆，
    标签还写旧话就是在骗用户（与 P1-1「谎报未装引擎」同一类缺陷）。
    """
    js = open(JS, encoding='utf-8').read()
    start = js.index('const TTS_ENGINES')
    block = js[start:start + 400]
    line = [l for l in block.splitlines() if "'qwen3tts'" in l][0]
    assert '克隆' in line, 'qwen3tts 的实际行为是「造参考音 + 克隆」，标签要写出来：%s' % line
    assert '文字造音色，无需录音' not in line, \
        '旧标签暗示逐句现造人，与 _engine_order_for(\'qwen3tts\') 已不符：%s' % line


def test_qwen3tts_removed_from_explicit_order_too():
    """2026-12-02 主人定：Qwen3-TTS 不再参与逐句配音（连显式选中也不行）。

    它逐句 VoiceDesign 会每句重新造一个发音人（实测 F0 离散 16.8%~19.3%），
    只保留「按文字描述造一条参考音」的用途（voice_ref → IndexTTS 克隆）。
    旧配置 engine='qwen3tts' 仍要能跑：走与 auto 相同的链，不报错。
    """
    order = T._engine_order_for('qwen3tts')
    assert order == ['indextts2', 'edge', 'chattts', 'sherpa', 'sapi'], order
    assert 'qwen3tts' not in order


def test_frontend_no_longer_offers_qwen3tts_engine():
    """引擎下拉里不许再出现 qwen3tts；旧值要能落到 auto。"""
    s = open(JS, encoding='utf-8').read()
    i = s.index('const _engines = [')
    seg = s[i:i + 500]
    assert "'qwen3tts'" not in seg, '引擎下拉仍在提供 Qwen3-TTS'
    assert "indexOf(cfg.engine) >= 0 ? cfg.engine : 'auto'" in s, '旧配置值必须回落到 auto'


def test_cosyvoice3_is_preferred_and_installer_targets_v3():
    """2026-12-02：本地 CosyVoice 升到 3（Fun-CosyVoice3-0.5B-2512）。

    三处必须同时对上，否则会出现「界面写 3、装的是 2、加载走 2」的假升级：
      ① 目录优先级  Fun-CosyVoice3-0.5B > CosyVoice3-0.5B > CosyVoice2-0.5B
      ② 安装器仓库  FunAudioLLM/Fun-CosyVoice3-0.5B-2512
      ③ worker      AutoModel（v3 入口）/ <|endofprompt|> 前缀
    """
    eng = open(os.path.join(ROOT, 'tts_engines.py'), encoding='utf-8').read()
    i = eng.index('COSYVOICE_MODEL_DIRS = [')
    seg = eng[i:i + 400]
    assert seg.index('Fun-CosyVoice3-0.5B') < seg.index('CosyVoice2-0.5B'), seg
    assert "'cosyvoice': 'CosyVoice3（克隆音色）'" in eng

    srv = open(os.path.join(ROOT, 'webui_server.py'), encoding='utf-8').read()
    assert 'FunAudioLLM/Fun-CosyVoice3-0.5B-2512' in srv
    assert 'iic/CosyVoice2-0.5B' not in srv, '安装器还在下 CosyVoice2'
    assert srv.count('COSYVOICE3_MODEL_DIR') >= 3, '安装器必须固定装到 v3 目录'

    w = open(os.path.join(ROOT, 'cosyvoice_worker.py'), encoding='utf-8').read()
    assert 'AutoModel' in w, 'worker 必须优先用 v3 的 AutoModel 入口'
    assert '<|endofprompt|>' in w, 'v3 的参考稿必须带 <|endofprompt|> 前缀'


def test_qwen3_no_longer_creates_voice_ref():
    """Qwen3 摘除后，voice_ref 不得再调用它；缓存样本仍可复用。"""
    src = open(os.path.join(ROOT, 'tts2_engines.py'), encoding='utf-8').read()
    i = src.index('def voice_ref(')
    j = src.index('_MODEL_SIZE_CACHE', i)
    seg = src[i:j]
    assert 'qwen3tts_speak(' not in seg, 'voice_ref 仍在用 Qwen3 造参考音'
    assert 'return None' in seg
