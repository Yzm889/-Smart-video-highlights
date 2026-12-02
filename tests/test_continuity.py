# -*- coding: utf-8 -*-
"""v1.4.100 剪辑连贯性（不硬切）回归钉。

主人 2026-11-27 定的原则：
    「最重要的不是写稿，是画面对齐，就算没对齐也要符合不硬切画面与稿子配音的原则。」
即：连贯是硬约束，语义对齐是软目标。

现状实测（run-1-20261122-151103，31 段 / 239 镜头）：
    起点 22 段、终点 29 段切在镜头中间；至少一端截断 31/31；每分钟截断切点 14.35。
根因：`_fit_spans_to_voice` 为塞下配音按比例拉长段，拉长必然把切点推进下一个镜头。
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import continuity as C  # noqa: E402


SHOTS = [(0.0, 5.0), (5.0, 10.0), (10.0, 15.0), (15.0, 20.0), (20.0, 25.0)]


def test_load_shots_keeps_adjacent_shots_separate(tmp_path):
    """相邻镜头必须各自保留——合并相邻会把 239 个镜头塌成 1 个（实测踩过）。"""
    import json
    p = tmp_path / 'scene_descs.json'
    p.write_text(json.dumps([{'start': 0, 'end': 5}, {'start': 5, 'end': 10},
                             {'start': 10, 'end': 14.5}, {'start': 5, 'end': 10}],
                            ensure_ascii=False), encoding='utf-8')
    got = C.load_shots(str(tmp_path))
    assert got == [(0.0, 5.0), (5.0, 10.0), (10.0, 14.5)], got


def test_load_shots_falls_back_to_cut_plan(tmp_path):
    import json
    (tmp_path / 'tts_state.json').write_text(json.dumps(
        {'cut_plan': {'segments': [{'start': 2, 'end': 6}, {'start': 6, 'end': 9}]}}),
        encoding='utf-8')
    assert C.load_shots(str(tmp_path)) == [(2.0, 6.0), (6.0, 9.0)]


def test_measure_flags_mid_shot_and_backflow():
    segs = [{'src_start': 1.2, 'src_end': 7.8},     # 两端都在镜头中间
            {'src_start': 6.0, 'src_end': 12.0}]     # 终点也在镜头中间 + 倒流（6.0 < 7.8）
    m = C.measure(segs, SHOTS)
    assert m['n'] == 2
    assert m['mid_start'] == 2 and m['mid_end'] == 2
    assert m['mid_any'] == 2
    assert m['backflow'] == 1
    assert m['span_shots_avg'] >= 2.0


def test_snap_lands_on_shot_boundaries():
    new, st = C.snap([(1.2, 7.8)], SHOTS, back_max=2.5, fwd_max=2.5)
    assert new == [(0.0, 10.0)], new
    assert st['snapped'] == 1
    m = C.measure([{'src_start': a, 'src_end': b} for a, b in new], SHOTS)
    assert m['mid_any'] == 0


def test_snap_never_overlaps_previous_segment():
    new, _st = C.snap([(0.4, 4.9), (5.1, 9.2)], SHOTS, back_max=2.5, fwd_max=2.5)
    for i in range(1, len(new)):
        assert new[i][0] >= new[i - 1][1] - 1e-6, new
    assert new[0] == (0.0, 5.0) and new[1] == (5.0, 10.0), new


def test_snap_is_noop_without_shots():
    segs = [(1.2, 7.8)]
    new, st = C.snap(segs, [])
    assert new == segs
    assert st.get('reason') == 'no_shots'


def test_snap_keeps_segment_count():
    """段数必须与输入严格一致：少一段会让后面所有解说词配错画面。"""
    segs = [(0.2, 4.1), (4.2, 9.9), (10.1, 14.9), (15.2, 19.8)]
    new, _ = C.snap(segs, SHOTS)
    assert len(new) == len(segs)


def test_fit_whole_shots_covers_voice_duration():
    """补完整镜头：总长必须 ≥ 该句配音，且两端落在边界上（镜头够长时）。"""
    new, st = C.fit_whole_shots([(5.2, 9.0)], SHOTS, needs=[9.5], max_extra=6.0)
    a, b = new[0]
    assert b - a >= 9.5 - 1e-6, new
    assert a in [s for s, _e in SHOTS] and b in [e for _s, e in SHOTS], new


def test_compose_wires_snap_with_rollback_switch():
    """源码钉：合成链路必须真的调用吸附，且留回滚开关。"""
    src = open(os.path.join(ROOT, 'movie_narrator.py'), encoding='utf-8').read()
    assert "params.get('snapShots', True)" in src, '必须有默认开启的回滚开关'
    i = src.index("params.get('snapShots', True)")
    seg = src[i:i + 900]
    assert '_CT.snap_safe(' in seg, '开关打开时必须真的吸附'
    assert 'load_shots(' in seg, '镜头边界从 run 目录读'


def test_snap_safe_does_not_fill_gaps():
    """回归：段间空隙不许被填成画面（错误实现曾把 213s 撑成 1054s）。"""
    shots = [(0, 5), (5, 10), (95, 100), (100, 105)]
    segs = [(1.0, 4.0), (101.0, 104.0)]
    new, st = C.snap_safe(segs, shots, needs=[3.0, 3.0])
    assert new[0][1] <= 5.01, new
    assert new[1][0] >= 94.99, new
    assert sum(b - a for a, b in new) < 20, new


def test_snap_safe_never_shorter_than_voice():
    """「稿子必须念完」高于「切点好看」：吸附后必须仍装得下配音。"""
    shots = [(0, 5), (5, 10), (10, 15)]
    segs = [(1.0, 8.0)]
    new, st = C.snap_safe(segs, shots, needs=[8.0])
    a, b = new[0]
    assert b - a >= 8.0 - 1e-6, new
    assert st['starved'] == 0


def test_snap_safe_is_noop_without_shots():
    segs = [(1.0, 8.0)]
    new, st = C.snap_safe(segs, [], needs=[8.0])
    assert new == segs and st.get('reason') == 'no_shots'


def test_snap_safe_multi_seg_zero_needs_never_shrinks():
    """一句多段（needs 全 0）：用当前段长兜底，吸附只许延长、绝不缩短。

    这是 v1.4.101 让多段也能吸附的前提——组内每段刚被 _fit_spans_to_voice 拉到
    「念得完」的长度，吸附若把它压短就等于吃掉配音。
    """
    shots = [(100, 105), (105, 109), (109, 112), (112, 118), (118, 121), (121, 126)]
    segs = [(100.0, 104.0), (110.0, 114.0), (120.0, 124.0)]
    new, st = C.snap_safe(segs, shots, needs=[0.0, 0.0, 0.0])
    for (a0, b0), (a1, b1) in zip(segs, new):
        assert (b1 - a1) >= (b0 - a0) - 1e-6, '多段吸附不得缩短任何段'
    assert st['starved'] == 0


def test_snap_safe_max_move_limits_inflation():
    """限距：不限制会把段拉到很远的边界（实测 +41.5%），限 2s 后膨胀可控。"""
    shots = [(0, 5), (5, 10), (10, 15), (15, 20), (20, 25), (25, 30)]
    segs = [(1.0, 4.0), (11.0, 14.0), (21.0, 24.0)]
    base = sum(b - a for a, b in segs)

    new_free, _ = C.snap_safe(segs, shots, needs=[0, 0, 0], max_move=None)
    new_lim, _ = C.snap_safe(segs, shots, needs=[0, 0, 0], max_move=1.0)
    free_grow = sum(b - a for a, b in new_free) - base
    lim_grow = sum(b - a for a, b in new_lim) - base
    assert lim_grow <= free_grow + 1e-6, '限距后膨胀必须不大于不限'


def test_snap_safe_max_move_still_reaches_nearby_cuts():
    """附近的边界仍要被贴上（限距不是禁用）。"""
    shots = [(0, 5), (5, 10)]
    segs = [(0.2, 4.6)]
    new, st = C.snap_safe(segs, shots, needs=[0.0], max_move=2.0)
    a, b = new[0]
    assert abs(a - 0.0) < 0.3 or abs(a - 5.0) < 0.3, new
