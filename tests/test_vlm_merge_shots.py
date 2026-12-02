# -*- coding: utf-8 -*-
"""v1.4.101 索引同镜头合并回归钉。

根因（2026-12-02 实测 run-1-20261201-235229）：抽样间隔 8 秒，静止长镜头可持续
169 秒 → 同一画面被采样 21 次、生成 21 条相同索引；重复率 64%、打分并列率 74%。
修法：相邻且描述全同的镜头合并为一条，时间窗延长。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

def _vidx():
    """延迟导入：vlm_index 顶层 import webui_server → movie_narrator → vlm_index，
    直接模块级导入会触发循环导入，测试里按需取。"""
    import vlm_index
    return vlm_index


def _row(start, end, event='男人扶着栏杆', loc='走廊', chars='男人'):
    return {'start': start, 'end': end, 'location': loc,
            'characters': chars, 'event': event, 'dialogue': '', 'summary': ''}


def test_merges_contiguous_identical_shots():
    rows = [_row(0, 8), _row(8, 16), _row(16, 24)]
    out = _vidx()._merge_same_shots(rows, gap_max=6.0)
    assert len(out) == 1
    assert out[0]['start'] == 0
    assert out[0]['end'] == 24, '时间窗必须延到最后一条的 end'


def test_does_not_merge_different_descriptions():
    rows = [_row(0, 8, event='男人扶着栏杆'),
            _row(8, 16, event='男人转身走开')]
    out = _vidx()._merge_same_shots(rows, gap_max=6.0)
    assert len(out) == 2


def test_does_not_merge_across_gap():
    """时间不相接（中间隔了别的镜头）不合并——那是两个相似但不同的镜头。"""
    rows = [_row(0, 8), _row(30, 38)]   # gap = 22s > 6s
    out = _vidx()._merge_same_shots(rows, gap_max=6.0)
    assert len(out) == 2


def test_merge_reduces_dup_ratio_and_keeps_coverage():
    """合并后重复率降到 0，且总时间覆盖不变。"""
    rows = [_row(i * 8, (i + 1) * 8) for i in range(10)]
    rows.append(_row(80, 88, event='汽车爆炸', loc='街道'))
    out = _vidx()._merge_same_shots(rows, gap_max=6.0)
    assert len(out) == 2
    assert out[-1]['end'] == 88
    # 覆盖不变
    assert out[0]['start'] == 0 and out[-1]['end'] == rows[-1]['end']


def test_empty_and_single():
    assert _vidx()._merge_same_shots([]) == []
    one = [_row(0, 8)]
    assert _vidx()._merge_same_shots(one) == one


def test_does_not_mutate_input():
    rows = [_row(0, 8), _row(8, 16)]
    _vidx()._merge_same_shots(rows, gap_max=6.0)
    assert rows[0]['end'] == 8, '不得修改入参'


def test_source_wires_merge_into_pipeline():
    src = open(os.path.join(ROOT, 'vlm_index.py'), encoding='utf-8').read()
    assert '_merge_same_shots(results' in src, '合并必须接进主链路'
    assert '_REUSE_SPAN' in src, '复用必须限跨度'
