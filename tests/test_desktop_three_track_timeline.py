# -*- coding: utf-8 -*-
"""桌面三轨时间轴：删除不复活、稳定原句编号、整轨开关进入真实导出。"""
import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding='utf-8') as f:
        return f.read()


def test_three_tracks_have_fixed_labels_and_independent_blocks():
    html = _read('static/desktop/index.html')
    js = _read('static/desktop/desktop.js')
    css = _read('static/desktop/desktop.css')
    for element_id in ('tlTrack', 'tlOrigTrack', 'tlNarrTrack'):
        assert 'id="%s"' % element_id in html
    for label in ('V1', 'A1', 'A2', '原片声音', '解说配音'):
        assert label in html
    assert "$('tlOrigTrack').innerHTML = origHtml" in js
    assert "$('tlNarrTrack').innerHTML = narrHtml" in js
    assert "data-kind=\"video\"" in js
    assert "data-kind=\"original\"" in js
    assert "data-kind=\"narration\"" in js
    assert '.tl-orig-track' in css and '.tl-narr-track' in css
    # 配音波形只能画进 A2，不再叠回视频块。
    assert "$('tlNarrTrack').querySelectorAll('canvas.tl-wave')" in js


def test_all_delete_entries_share_structural_refresh():
    js = _read('static/desktop/desktop.js')
    assert 'function _deleteItemAt(i)' in js
    assert 'function _refreshEditorStructure()' in js
    assert "b.addEventListener('click', () => _deleteItemAt(parseInt(b.dataset.del, 10)))" in js
    assert 'function delSelected(){\n  _deleteItemAt(_sel);\n}' in js
    assert '_items = _composed.segments.map(sg =>' in js, \
        '恢复时必须以删除后的成片清单为准，不能重新合并原始 tts_state'
    assert 'sg.source_index !== undefined' in js
    # 三轨的选中态必须按 data-i，而不是按全文档色块位置。
    assert "parseInt(b.dataset.i, 10) === i" in js


def test_track_mute_and_audio_offsets_reach_compose_payload():
    js = _read('static/desktop/desktop.js')
    vr = _read('video_render.py')
    assert 'composeParams.originalMuted = !_origOn' in js
    assert 'composeParams.narrationMuted = !_narrOn' in js
    assert 'audio_offset: (it.audio_offset || 0)' in js
    assert "(params or {}).get('originalMuted')" in vr
    assert "(params or {}).get('narrationMuted')" in vr
    assert 'vol = (_ovol / 100.0) if _ovol is not None else 0.08' in vr, \
        '每段原声音量 0 必须是真静音，不能回退到默认音量'


def test_composed_plan_preserves_source_ids_after_middle_delete(tmp_path, monkeypatch):
    import webui_server as _host  # noqa: F401  先加载宿主，解除循环导入
    import movie_narrator as mn

    run = tmp_path / 'run-delete'
    run.mkdir()
    src = run / 'src.mp4'
    src.write_bytes(b'')
    state = {
        'video_path': str(src),
        'segs': [[0, 2], [2, 4], [4, 6]],
        'narr': ['红', '绿', '蓝'],
        'narr_map': [0, 1, 2],
        'params': {'autoCut': True, 'snapShots': False},
        'tts_results': [[0, str(run / 'narr0.wav')],
                        [1, str(run / 'narr1.wav')],
                        [2, str(run / 'narr2.wav')]],
    }
    (run / 'tts_state.json').write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
    monkeypatch.setattr(mn, '_fit_spans_to_voice',
                        lambda sp, d, src=None, tail=0.35, **kw:
                            (list(sp), {'grew': 0, 'added': 0.0, 'overflow': 0.0}))
    monkeypatch.setattr(mn, '_cut_video_by_spans',
                        lambda vp, sp, rd, prog, **kw:
                            ('cut.mp4', [(0.0, 2.0), (2.0, 4.0)], 2.0))
    monkeypatch.setattr(mn, 'probe_audio_len', lambda p: 2.0)
    monkeypatch.setattr(mn, '_compose_narration_video',
                        lambda *a, **kw: str(run / 'final.mp4'))
    monkeypatch.setattr(mn, '_auto_verify_alignment', lambda *a, **kw: None)

    # 绿色 index=1 已被用户从 items 删除，不能进入成片或恢复清单。
    adjusted = [
        {'index': 0, 'text': '红', 'audio': str(run / 'narr0.wav'), 'orig_volume': 25},
        {'index': 2, 'text': '蓝', 'audio': str(run / 'narr2.wav'), 'orig_volume': 30},
    ]
    mn.compose_movie_from_tts(str(run), progress={}, adjusted_items=adjusted, skip=[])
    plan = json.loads((run / 'composed_plan.json').read_text(encoding='utf-8'))
    assert [r['text'] for r in plan['segments']] == ['红', '蓝']
    assert [r['source_index'] for r in plan['segments']] == [0, 2]
    assert [r['orig_volume'] for r in plan['segments']] == [25, 30]
    assert len(plan['segments']) == 2
