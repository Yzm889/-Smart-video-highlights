# -*- coding: utf-8 -*-
"""人工候选 HTTP 契约：按需读取、保存不重渲、路径不越界。"""
import io
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import webui_server as S  # noqa: E402


def _run(tmp_path, monkeypatch):
    run = tmp_path / 'run-manual'
    run.mkdir()
    (run / 'src.mp4').write_bytes(b'video')
    (run / 'narr0.wav').write_bytes(b'audio')
    state = {
        'video_path': str(run / 'src.mp4'),
        'segs': [[1, 6], [10, 15]], 'narr': ['第一句', '第二句'],
        'narr_map': [0, 1], 'tts_results': [[0, str(run / 'narr0.wav')]],
        'scene_alignment': {'0': [0]},
    }
    (run / 'tts_state.json').write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
    scenes = [
        {'start': 0, 'end': 20, 'location': '工地', 'event': '工人砸墙'},
        {'start': 20, 'end': 40, 'location': '天台', 'event': '两人交谈'},
        {'start': 40, 'end': 60, 'location': '卧室', 'event': '男人睡觉'},
        {'start': 60, 'end': 80, 'location': '街道', 'event': '汽车行驶'},
    ]
    (run / 'scene_descs.json').write_text(json.dumps(scenes, ensure_ascii=False), encoding='utf-8')
    (run / 'composed_plan.json').write_text(json.dumps({'segments': [
        {'index': 0, 'src_start': 1, 'src_end': 6, 'duration': 4},
        {'index': 1, 'src_start': 10, 'src_end': 15, 'duration': 4},
    ]}), encoding='utf-8')
    monkeypatch.setattr(S, 'OUTDIR', str(tmp_path))
    monkeypatch.setattr(S, 'probe_audio_len', lambda p: 100.0 if str(p).endswith('.mp4') else 4.0)
    return run


def _handler(path, body=None):
    h = object.__new__(S.Handler)
    h.path = path
    h.captured = {}
    h._send = lambda code, data, ct='': h.captured.update(
        code=code, data=data, body=json.loads(data.decode('utf-8')))
    if body is not None:
        raw = json.dumps(body).encode('utf-8')
        h.rfile = io.BytesIO(raw)
        h.headers = {'Content-Length': str(len(raw))}
    return h


def test_get_candidates_returns_media_urls_not_inline_media(tmp_path, monkeypatch):
    run = _run(tmp_path, monkeypatch)
    h = _handler('/api/segment_candidates?run_dir=run-manual&index=0&limit=6')
    h._get_segment_candidates()
    body = h.captured['body']
    assert h.captured['code'] == 200 and body['ok']
    assert body['text'] == '第一句' and body['required_duration'] == 4.35
    assert 4 <= len(body['candidates']) <= 6
    assert body['video_url'] == '/media/run-manual/src.mp4'
    assert body['candidates'][0]['thumbnail'].startswith('/api/video_frame?')
    assert str(run) not in h.captured['data'].decode('utf-8')
    assert 'base64' not in h.captured['data'].decode('utf-8')


def test_save_selection_persists_without_spawning_render(tmp_path, monkeypatch):
    _run(tmp_path, monkeypatch)
    h = _handler('/api/segment_candidates?run_dir=run-manual&index=0')
    h._get_segment_candidates()
    cand = h.captured['body']['candidates'][1]
    def forbidden(*a, **kw):
        raise AssertionError('保存选择不应启动重渲')
    monkeypatch.setattr(h, '_spawn', forbidden)
    post = _handler('/api/manual_selection', {
        'run_dir': 'run-manual', 'index': 0, 'action': 'select', 'candidate_id': cand['id']})
    post._post_manual_selection()
    assert post.captured['body']['ok'] is True
    saved = json.load(open(tmp_path / 'run-manual' / 'manual_selections.json', encoding='utf-8'))
    assert saved['items']['0']['src_start'] == cand['src_start']
    assert not (tmp_path / 'run-manual' / 'final.mp4').exists()

    get = _handler('/api/segment_candidates?run_dir=run-manual&index=0')
    get._get_segment_candidates()
    assert get.captured['body']['selection']['candidate_id'] == cand['id']
    assert get.captured['body']['progress']['selected'] == 1

    reject = _handler('/api/manual_selection', {'run_dir': 'run-manual', 'index': 0, 'action': 'reject'})
    reject._post_manual_selection()
    assert reject.captured['body']['selection']['status'] == 'rejected'
    auto = _handler('/api/manual_selection', {'run_dir': 'run-manual', 'index': 0, 'action': 'auto'})
    auto._post_manual_selection()
    assert auto.captured['body']['selection'] is None
    assert auto.captured['body']['progress']['done'] == 0


def test_unknown_candidate_and_traversal_are_rejected(tmp_path, monkeypatch):
    _run(tmp_path, monkeypatch)
    bad = _handler('/api/manual_selection', {
        'run_dir': 'run-manual', 'index': 0, 'action': 'select', 'candidate_id': 'forged'})
    bad._post_manual_selection()
    assert bad.captured['body']['ok'] is False
    assert not (tmp_path / 'run-manual' / 'manual_selections.json').exists()
    traversal = _handler('/api/manual_selection', {'run_dir': '..', 'index': 0, 'action': 'reject'})
    traversal._post_manual_selection()
    assert traversal.captured['body']['ok'] is False
    assert not (tmp_path / 'manual_selections.json').exists()
    for index, action in [(-1, 'reject'), (2, 'auto'), (2, 'reject')]:
        outside = _handler('/api/manual_selection', {
            'run_dir': 'run-manual', 'index': index, 'action': action})
        outside._post_manual_selection()
        assert outside.captured['body']['ok'] is False
        assert '句号超出' in outside.captured['body']['error']
        assert not (tmp_path / 'run-manual' / 'manual_selections.json').exists()


def test_routes_and_desktop_resources_registered():
    assert S.Handler.GET_EXACT['/api/segment_candidates'] == '_get_segment_candidates'
    assert S.Handler.GET_EXACT['/api/manual_review_summary'] == '_get_manual_review_summary'
    assert S.Handler.POST_EXACT['/api/manual_selection'] == '_post_manual_selection'
    html = open(os.path.join(ROOT, 'static', 'desktop', 'index.html'), encoding='utf-8').read()
    assert 'id="manualMask"' in html and 'id="manualVideo"' in html
    for element_id in ('manualFree', 'manualCustom', 'manualCustomStart', 'manualCustomEnd',
                       'manualCustomStartRange', 'manualCustomEndRange', 'manualMarkIn',
                       'manualMarkOut', 'manualBackCandidates', 'manualRejectConfirm'):
        assert 'id="%s"' % element_id in html
    assert 'desktop.js?v=114' in html and 'desktop.css?v=114' in html


def test_custom_selection_is_server_validated_and_restored_without_scenes(tmp_path, monkeypatch):
    run = _run(tmp_path, monkeypatch)
    post = _handler('/api/manual_selection', {
        'run_dir': 'run-manual', 'index': 0, 'action': 'custom',
        'src_start': 65.1, 'src_end': 70.2})
    monkeypatch.setattr(post, '_spawn', lambda *a, **kw: (_ for _ in ()).throw(
        AssertionError('自由选段保存不应启动重渲')))
    post._post_manual_selection()
    body = post.captured['body']
    assert body['ok'] is True
    assert body['selection']['candidate_id'] == 'free-65100-70200'
    assert body['selection']['src_start'] == 65.1 and body['selection']['src_end'] == 70.2
    assert body['progress']['selected'] == 1 and body['progress']['total'] == 2
    assert not (run / 'final.mp4').exists()

    # 没有场景索引也必须能恢复自由选段，而不是被迫重建索引。
    (run / 'scene_descs.json').write_text('[]', encoding='utf-8')
    get = _handler('/api/segment_candidates?run_dir=run-manual&index=0')
    get._get_segment_candidates()
    restored = get.captured['body']
    assert restored['ok'] and restored['video_duration'] == 100
    assert restored['selection']['candidate_id'] == 'free-65100-70200'
    assert restored['candidates'][0]['saved_only'] is True
    assert restored['candidates'][0]['is_custom'] is True
    assert '仍可使用源片自由选段' in restored['warning']


def test_custom_selection_rejects_bad_time_without_touching_project(tmp_path, monkeypatch):
    _run(tmp_path, monkeypatch)
    for start, end in [(-1, 8), (0, 101), (9, 8), (10, 12)]:
        post = _handler('/api/manual_selection', {
            'run_dir': 'run-manual', 'index': 0, 'action': 'custom',
            'src_start': start, 'src_end': end})
        post._post_manual_selection()
        assert post.captured['body']['ok'] is False
    assert not (tmp_path / 'run-manual' / 'manual_selections.json').exists()


def test_expanded_candidate_can_be_saved_with_same_limit(tmp_path, monkeypatch):
    _run(tmp_path, monkeypatch)
    get = _handler('/api/segment_candidates?run_dir=run-manual&index=0&limit=12')
    get._get_segment_candidates()
    candidates = get.captured['body']['candidates']
    assert len(candidates) > 6
    chosen = candidates[6]
    post = _handler('/api/manual_selection', {
        'run_dir': 'run-manual', 'index': 0, 'action': 'select',
        'candidate_id': chosen['id'], 'candidate_limit': 12})
    post._post_manual_selection()
    assert post.captured['body']['ok'] is True
    assert post.captured['body']['selection']['candidate_id'] == chosen['id']


def test_accept_auto_counts_as_done_and_undo_restores_pending(tmp_path, monkeypatch):
    _run(tmp_path, monkeypatch)
    accept = _handler('/api/manual_selection', {
        'run_dir': 'run-manual', 'index': 0, 'action': 'accept'})
    accept._post_manual_selection()
    body = accept.captured['body']
    assert body['ok'] and body['selection']['status'] == 'accepted'
    assert body['progress']['accepted'] == 1 and body['progress']['done'] == 1
    saved = json.load(open(tmp_path / 'run-manual' / 'manual_selections.json', encoding='utf-8'))
    assert saved['items']['0']['status'] == 'accepted'
    assert 'src_start' not in saved['items']['0']

    undo = _handler('/api/manual_selection', {
        'run_dir': 'run-manual', 'index': 0, 'action': 'auto'})
    undo._post_manual_selection()
    assert undo.captured['body']['selection'] is None
    assert undo.captured['body']['progress']['done'] == 0


def test_review_summary_orders_pending_and_resumes_after_accept(tmp_path, monkeypatch):
    _run(tmp_path, monkeypatch)
    first = _handler('/api/manual_review_summary?run_dir=run-manual')
    first._get_manual_review_summary()
    body = first.captured['body']
    assert body['ok'] and len(body['items']) == 2
    assert body['items'][1]['priority'] > body['items'][0]['priority']
    assert body['next_index'] == 1
    assert all(row['needs_review'] for row in body['items'])
    assert '不是模型置信度' in body['notice']

    accept = _handler('/api/manual_selection', {
        'run_dir': 'run-manual', 'index': 1, 'action': 'accept'})
    accept._post_manual_selection()
    second = _handler('/api/manual_review_summary?run_dir=run-manual')
    second._get_manual_review_summary()
    resumed = second.captured['body']
    assert resumed['next_index'] == 0
    assert resumed['items'][1]['status'] == 'accepted'
    assert resumed['items'][1]['needs_review'] is False
    assert resumed['progress']['done'] == 1
