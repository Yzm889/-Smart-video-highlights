# -*- coding: utf-8 -*-
"""人工锁定必须越过 fit/snap，且覆盖一句的全部自动子片段。"""
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import webui_server as S  # noqa: E402,F401  先导宿主，避免项目既有循环导入
import movie_narrator as mn  # noqa: E402


def _mk_run(tmp_path):
    run = tmp_path / 'run-lock'
    run.mkdir()
    (run / 'src.mp4').write_bytes(b'')
    clips = []
    for i in range(3):
        p = run / ('narr%d.wav' % i)
        p.write_bytes(b'')
        clips.append(str(p))
    state = {
        'video_path': str(run / 'src.mp4'),
        'segs': [[0, 2], [2, 4], [4, 6], [6, 8]],
        'narr': ['甲句', '乙句', '丙句'], 'narr_map': [0, 0, 1, 2],
        'params': {'autoCut': True, 'snapShots': True},
        'tts_results': [[i, clips[i]] for i in range(3)],
    }
    (run / 'tts_state.json').write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
    return run, clips


def _items(clips, span=(20, 24)):
    return [
        {'index': 0, 'text': '甲句', 'audio': clips[0], 'video_start': span[0],
         'video_end': span[1], 'manual_lock': True, 'manual_candidate_id': 'chosen'},
        {'index': 1, 'text': '乙句', 'audio': clips[1], 'video_start': 4, 'video_end': 6},
        {'index': 2, 'text': '丙句', 'audio': clips[2], 'video_start': 6, 'video_end': 8},
    ]


def _stub(monkeypatch, run, captured):
    monkeypatch.setattr(mn, 'probe_audio_len',
                        lambda p: 100.0 if str(p).endswith('src.mp4') else 3.0)
    # 故意把自动窗口移走：人工锁若在 fit 前应用，这个测试就会失败。
    monkeypatch.setattr(mn, '_fit_spans_to_voice',
                        lambda spans, *a, **kw: ([(s + 10, e + 10) for s, e in spans],
                                                 {'grew': 1, 'added': 20.0, 'overflow': 0.0}))
    import continuity
    monkeypatch.setattr(continuity, 'load_shots', lambda rd: [(0, 100)])
    monkeypatch.setattr(continuity, 'snap_safe',
                        lambda spans, *a, **kw: ([(s + 20, e + 20) for s, e in spans],
                                                 {'snapped': len(spans), 'moved_s': 20.0, 'starved': 0}))
    def cut(vp, spans, rd, prog, **kw):
        captured['pre_cut'] = list(spans)
        return 'cut.mp4', [(s + 100, e + 100) for s, e in spans], 5.0
    monkeypatch.setattr(mn, '_cut_video_by_spans', cut)
    monkeypatch.setattr(mn, '_compose_narration_video', lambda *a, **kw: str(run / 'final.mp4'))
    monkeypatch.setattr(mn, '_auto_verify_alignment', lambda *a, **kw: None)


def test_manual_lock_wins_after_fit_and_snap_and_collapses_group(tmp_path, monkeypatch):
    run, clips = _mk_run(tmp_path)
    captured = {}
    _stub(monkeypatch, run, captured)
    final = mn.compose_movie_from_tts(str(run), progress={}, adjusted_items=_items(clips))
    assert final.endswith('final.mp4')
    # 自动处理曾把每段 +30；人工窗仍逐秒保持 20–24，且原两个子段只出现一次。
    assert captured['pre_cut'][0] == (20.0, 24.0)
    assert len(captured['pre_cut']) == 3
    assert captured['pre_cut'][0] != (50.0, 54.0)
    plan = json.load(open(run / 'composed_plan.json', encoding='utf-8'))
    assert len(plan['segments']) == 3
    assert plan['segments'][0]['src_start'] == 20
    assert plan['segments'][0]['src_end'] == 24
    assert plan['segments'][0]['manual_lock'] is True
    assert plan['segments'][0]['manual_candidate_id'] == 'chosen'
    assert plan['segments'][1]['manual_lock'] is False


def test_manual_lock_shorter_than_voice_fails_visibly(tmp_path, monkeypatch):
    run, clips = _mk_run(tmp_path)
    _stub(monkeypatch, run, {})
    with pytest.raises(RuntimeError, match='短于当前配音'):
        mn.compose_movie_from_tts(str(run), progress={}, adjusted_items=_items(clips, span=(20, 21)))


def test_group_mapping_preserves_unselected_multisegment_beats():
    segs = [(0, 2), (2, 4), (10, 12), (12, 14), (20, 22)]
    out, mapping, applied = mn._apply_manual_locks(segs, [0, 0, 1, 1, 2], {1: (30, 35)}, 3)
    assert out == [(0, 2), (2, 4), (30.0, 35.0), (20, 22)]
    assert mapping == [0, 0, 1, 2]
    assert applied == [1]


def test_frontend_submits_explicit_manual_lock():
    js = open(os.path.join(ROOT, 'static', 'desktop', 'desktop.js'), encoding='utf-8').read()
    assert 'manual_lock: !!it.manual_lock' in js
    assert "action === 'select' ? cand.id" in js
    assert "it._manualStatus = action === 'reject' ? 'rejected' : (action === 'accept' ? 'accepted' : '')" in js
