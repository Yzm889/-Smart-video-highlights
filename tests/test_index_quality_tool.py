# -*- coding: utf-8 -*-
"""tools/index_quality.py 的回归钉：索引质量指标必须算得对。

背景（run-1-20261122-151103 基线，本工具输出）：
    239 个镜头，描述完全重复 107 个（45%），最大一组 7 个；
    31 句解说最高分被 ≥3 镜头并列 58%，最高相似度中位 0.13 / 最大 0.21。
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(ROOT, 'tools')
for p in (ROOT, TOOLS):
    if p not in sys.path:
        sys.path.insert(0, p)

import index_quality as Q  # noqa: E402


def _sc(i, ev, loc='室内', ch='男子'):
    return {'start': float(i * 5), 'end': float(i * 5 + 5),
            'location': loc, 'characters': ch, 'event': ev,
            'dialogue': '', 'summary': ''}


def test_dup_ratio_counts_only_repeated_rows():
    rows = [_sc(0, 'A'), _sc(1, 'A'), _sc(2, 'A'), _sc(3, 'B'), _sc(4, 'C')]
    s = Q.index_stats(rows)
    assert s['n'] == 5
    assert s['dup_ratio'] == 60.0, s          # 3/5 落在重复组里
    assert s['max_dup_group'] == 3


def test_dup_ignores_trailing_spaces_and_empty_index():
    rows = [_sc(0, 'A '), _sc(1, 'A')]
    assert Q.index_stats(rows)['dup_ratio'] == 100.0
    assert Q.index_stats([]) == {'n': 0}


def test_empty_and_event_len():
    rows = [_sc(0, ''), _sc(1, '男人举杯喝酒'), _sc(2, 'x')]
    s = Q.index_stats(rows)
    assert s['empty'] == 2                     # 空串与单字 'x' 都算没有有效描述
    assert s['event_len'] > 2


def test_match_stats_flags_ties():
    """三个镜头描述完全相同 → 该句最高分必然被 ≥3 个镜头并列。"""
    rows = [_sc(0, '男人在喝酒'), _sc(1, '男人在喝酒'), _sc(2, '男人在喝酒'),
            _sc(0, '汽车爆炸', loc='街道')]
    m = Q.match_stats(rows, ['他仰头灌酒'])
    assert m['sentences'] == 1
    assert m['tie_ratio'] == 100.0, m
    assert 0.0 < m['top1_max'] <= 1.0


def test_match_stats_empty_inputs():
    assert Q.match_stats([], ['x']) == {}
    assert Q.match_stats([_sc(0, 'A')], []) == {}
