# -*- coding: utf-8 -*-
"""逐句人工选画面：候选多样性、时长和持久化契约。"""
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import manual_candidates as mc  # noqa: E402


def _state():
    return {
        'narr': ['唐尼拿着三明治上天台，找皮特搭话。'],
        'scene_alignment': {'0': [4]},
        'asr': [{'start': 80, 'end': 88, 'text': 'sandwich'}],
    }


def _scenes():
    return [
        {'start': 0, 'end': 20, 'location': '工地', 'event': '工人操作混凝土搅拌机'},
        {'start': 20, 'end': 40, 'location': '卧室', 'event': '男人躺在床上睡觉'},
        {'start': 40, 'end': 60, 'location': '卫生间', 'event': '男人站在镜子前'},
        {'start': 60, 'end': 80, 'location': '街道', 'event': '男人站在红色汽车旁'},
        {'start': 80, 'end': 100, 'location': '天台', 'event': '唐尼拿着三明治递给皮特，两人交谈'},
        {'start': 100, 'end': 120, 'location': '走廊', 'event': '几名男人坐着交谈'},
        {'start': 120, 'end': 140, 'location': '草地', 'event': '女人在草地上大笑'},
    ]


def test_candidates_include_current_six_unique_and_relevant_scene():
    rows = mc.build_candidates(_state(), _scenes(), 0, 4.0, current_span=(2, 6.5),
                               video_duration=140, limit=6)
    assert len(rows) == 6
    assert rows[0]['is_current'] is True
    assert len({(r['src_start'], r['src_end']) for r in rows}) == len(rows)
    assert all(r['duration'] + 0.001 >= 4.35 for r in rows)
    # 第一轮必须优先不同场景，而不是六个相邻窗口。
    assert len({r['scene_index'] for r in rows[1:]}) == 5
    assert any(r['scene_index'] == 4 for r in rows[1:3]), '三明治/天台的具象匹配应排在前列'


def test_candidates_deduplicate_and_fill_from_other_offsets_when_scenes_few():
    scenes = [{'start': 10, 'end': 60, 'location': '天台', 'event': '两人拿着三明治交谈'}]
    rows = mc.build_candidates({'narr': ['三明治']}, scenes, 0, 4,
                               current_span=(10, 14.35), video_duration=60, limit=6)
    assert 2 <= len(rows) <= 6
    assert len({(r['src_start'], r['src_end']) for r in rows}) == len(rows)
    assert all(10 <= r['src_start'] < r['src_end'] <= 60 for r in rows)


def test_short_scene_is_extended_to_cover_voice_but_not_video_end():
    scenes = [{'start': 98, 'end': 100, 'location': '天台', 'event': '交谈'}]
    rows = mc.build_candidates({'narr': ['交谈']}, scenes, 0, 4,
                               current_span=None, video_duration=100, limit=6)
    assert rows[0]['src_start'] == pytest.approx(95.65)
    assert rows[0]['src_end'] == pytest.approx(100)
    assert rows[0]['duration'] == pytest.approx(4.35)


def test_empty_scene_index_returns_current_and_never_invents_candidates():
    rows = mc.build_candidates({'narr': ['一句话']}, [], 0, 4,
                               current_span=(7, 12), video_duration=100)
    assert len(rows) == 1 and rows[0]['is_current']
    assert (rows[0]['src_start'], rows[0]['src_end']) == (7, 12)


def test_invalid_index_is_rejected():
    with pytest.raises(mc.SelectionError):
        mc.build_candidates({'narr': []}, [], 0, 1)


def test_selection_round_trip_reject_auto_and_progress(tmp_path):
    run = str(tmp_path)
    assert mc.load_selections(run) == {'version': 1, 'items': {}}
    saved = mc.save_selection(run, 2, 'select', {
        'id': 's3-1000-6000', 'src_start': 1, 'src_end': 6})
    assert saved['status'] == 'selected'
    assert mc.load_selections(run)['items']['2']['src_end'] == 6
    assert json.load(open(tmp_path / mc.SELECTIONS_FILE, encoding='utf-8'))['items']['2']['candidate_id']
    mc.save_selection(run, 2, 'reject')
    assert mc.load_selections(run)['items']['2']['status'] == 'rejected'
    assert mc.selection_progress(mc.load_selections(run), 5) == {
        'selected': 0, 'rejected': 1, 'accepted': 0, 'done': 1, 'total': 5}
    assert mc.save_selection(run, 2, 'auto') is None
    assert mc.load_selections(run)['items'] == {}


def test_corrupt_selection_is_not_silently_overwritten(tmp_path):
    (tmp_path / mc.SELECTIONS_FILE).write_text('{broken', encoding='utf-8')
    with pytest.raises(mc.SelectionError):
        mc.load_selections(str(tmp_path))
    with pytest.raises(mc.SelectionError):
        mc.save_selection(str(tmp_path), 0, 'reject')
    assert (tmp_path / mc.SELECTIONS_FILE).read_text(encoding='utf-8') == '{broken'


def test_compose_hydrates_only_explicit_locks_from_disk():
    items = [
        {'index': 0, 'video_start': 999, 'video_end': 1000, 'manual_lock': True},
        {'index': 1, 'video_start': 8, 'video_end': 9},
    ]
    selections = {'items': {'0': {'status': 'selected', 'candidate_id': 'c', 'src_start': 2, 'src_end': 7}}}
    assert mc.apply_saved_locks(items, selections) == 1
    assert items[0]['video_start'] == 2 and items[0]['video_end'] == 7
    assert items[1]['video_start'] == 8
    items[0]['manual_lock'] = True
    with pytest.raises(mc.SelectionError):
        mc.apply_saved_locks(items, {'items': {}})


def test_accepted_selection_is_persistent_but_not_a_manual_lock(tmp_path):
    run = str(tmp_path)
    entry = mc.save_selection(run, 0, 'accept')
    assert entry['status'] == 'accepted'
    loaded = mc.load_selections(run)
    assert loaded['items']['0']['status'] == 'accepted'
    assert mc.selection_progress(loaded, 1) == {
        'selected': 0, 'rejected': 0, 'accepted': 1, 'done': 1, 'total': 1}
    items = [{'index': 0, 'video_start': 8, 'video_end': 9}]
    assert mc.apply_saved_locks(items, loaded) == 0
    assert items[0]['video_start'] == 8 and items[0]['video_end'] == 9


def test_manual_expansion_allows_twelve_unique_candidates():
    rows = mc.build_candidates(_state(), _scenes(), 0, 4.0, current_span=(2, 6.5),
                               video_duration=140, limit=12)
    assert len(rows) == 12
    assert len({(r['src_start'], r['src_end']) for r in rows}) == 12


def test_review_priority_is_explainable_not_a_fake_confidence():
    weak = [{'is_current': True}, {'score': 0, 'match_terms': []}]
    score, reasons = mc.review_priority(weak, aligned_count=0)
    assert score >= 40
    assert any('文字命中较弱' in r for r in reasons)
    assert any('没有关联场景' in r for r in reasons)
    strong = [{'score': 2.5, 'match_terms': ['天台']},
              {'score': 1.0, 'match_terms': ['交谈']},
              {'score': 0.5, 'match_terms': ['男人']}]
    strong_score, strong_reasons = mc.review_priority(strong, aligned_count=1)
    assert strong_score < score
    assert strong_reasons == ['未发现明显候选风险，可快速确认']


def test_custom_candidate_is_precise_persistent_and_only_locks_target(tmp_path):
    candidate = mc.build_custom_candidate(12.3456, 20.3456, 4.35, 100)
    assert candidate['id'] == 'free-12346-20346'
    assert candidate['is_custom'] is True
    assert candidate['duration'] == pytest.approx(8.0, abs=.002)
    saved = mc.save_selection(str(tmp_path), 0, 'custom', candidate)
    assert saved['candidate_id'] == candidate['id']
    loaded = mc.load_selections(str(tmp_path))
    items = [
        {'index': 0, 'video_start': 1, 'video_end': 6, 'manual_lock': True},
        {'index': 1, 'video_start': 10, 'video_end': 15},
    ]
    assert mc.apply_saved_locks(items, loaded) == 1
    assert (items[0]['video_start'], items[0]['video_end']) == (12.346, 20.346)
    assert (items[1]['video_start'], items[1]['video_end']) == (10, 15)


@pytest.mark.parametrize('start,end', [(-.1, 10), (0, 100.2), (8, 7), (10, 12)])
def test_custom_candidate_rejects_invalid_or_short_windows(start, end):
    with pytest.raises(mc.SelectionError):
        mc.build_custom_candidate(start, end, 4.35, 100)


def test_custom_candidate_rejects_non_finite_and_unknown_video_duration():
    for start, end, duration in [(float('nan'), 8, 100), (0, float('inf'), 100), (0, 8, 0)]:
        with pytest.raises(mc.SelectionError):
            mc.build_custom_candidate(start, end, 4.35, duration)
