# -*- coding: utf-8 -*-
"""v1.4.100 对齐验证「必留痕」回归钉。

背景（BASELINE.md 陷阱①）：`_auto_verify_alignment` 以前在 VLM 未启用 /
片段为空 / 线程异常时**静默 return**，run 目录里连 align_report.json 都没有，
主人分不清「没这功能」与「这轮跳过了」。v1.4.100 起任何结局都落盘
{status: ok|skipped|off|error, reason}，并把原因写进 progress['align_note']。

另：`/api/align_detail` 以前直接 (rep or {}).get('report')，碰到旧版纯数组报告
（基线 run-1-20261114 就是）会 AttributeError → 500。这里钉住三形态兼容。
"""

import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import webui_server as S  # noqa: E402,F401
import movie_narrator as M  # noqa: E402


def _capture(monkeypatch):
    saved = {}
    monkeypatch.setattr(
        M, '_atomic_json_dump',
        lambda p, d: saved.__setitem__(os.path.basename(p), d))
    return saved


def test_vlm_off_writes_skipped_reason(monkeypatch, tmp_path):
    """VLM 未启用：不再静默，报告里必须有 status=skipped + 人话原因。"""
    monkeypatch.setattr(S, 'vlm_enabled', lambda: False)
    saved = _capture(monkeypatch)
    prog = {}
    M._auto_verify_alignment(str(tmp_path), 'no.mp4', progress=prog, params={})
    rep = saved['align_report.json']
    assert rep['status'] == 'skipped'
    assert rep['reason'], '必须给出为什么没校验'
    assert prog['align_status'] == 'skipped'
    assert prog['align_note'] == rep['reason'], '原因要能被前端读到'


def test_off_switch_records_off_without_running(monkeypatch, tmp_path):
    """autoVerify=false：不跑判官，但仍写 status=off，避免看起来像没这功能。"""
    monkeypatch.setattr(S, 'vlm_enabled', lambda: True)
    called = {'n': 0}

    def boom(*a, **k):
        called['n'] += 1
        raise AssertionError('关闭时不应调用判官')
    monkeypatch.setattr(M, '_verify_final_alignment', boom)
    saved = _capture(monkeypatch)
    M._auto_verify_alignment(str(tmp_path), 'no.mp4', params={'autoVerify': False})
    assert called['n'] == 0
    assert saved['align_report.json']['status'] == 'off'


def test_empty_segments_writes_skipped(monkeypatch, tmp_path):
    """composed_plan 没有片段：也要留痕，而不是留个空目录。"""
    monkeypatch.setattr(S, 'vlm_enabled', lambda: True)
    with open(os.path.join(str(tmp_path), 'composed_plan.json'), 'w', encoding='utf-8') as f:
        json.dump({'segments': []}, f)
    saved = _capture(monkeypatch)
    M._auto_verify_alignment(str(tmp_path), 'no.mp4', params={})
    for _ in range(60):
        if 'align_report.json' in saved:
            break
        time.sleep(0.05)
    assert saved['align_report.json']['status'] == 'skipped'
    assert '片段' in saved['align_report.json']['reason']


def test_judge_exception_writes_error(monkeypatch, tmp_path):
    """判官抛异常：报告写 status=error，成片不受影响（线程不冒泡）。"""
    monkeypatch.setattr(S, 'vlm_enabled', lambda: True)

    def boom(*a, **k):
        raise RuntimeError('模拟 VLM 挂了')
    monkeypatch.setattr(M, '_verify_final_alignment', boom)
    with open(os.path.join(str(tmp_path), 'composed_plan.json'), 'w', encoding='utf-8') as f:
        json.dump({'segments': [{'index': 0}]}, f)
    saved = _capture(monkeypatch)
    M._auto_verify_alignment(str(tmp_path), 'no.mp4', params={})
    for _ in range(60):
        if 'align_report.json' in saved:
            break
        time.sleep(0.05)
    assert saved['align_report.json']['status'] == 'error'
    assert '模拟 VLM 挂了' in saved['align_report.json']['reason']


def test_success_keeps_summary_and_adds_status(monkeypatch, tmp_path):
    """成功路径：老字段 summary/report 不能丢（网页版与对比工具都依赖）。"""
    monkeypatch.setattr(S, 'vlm_enabled', lambda: True)
    monkeypatch.setattr(
        M, '_verify_final_alignment',
        lambda fp, segs, progress=None: ([{'index': 0, 'verdict': 'match'}],
                                         {'match': 1, 'related': 0, 'wrong': 0, 'total': 1}))
    with open(os.path.join(str(tmp_path), 'composed_plan.json'), 'w', encoding='utf-8') as f:
        json.dump({'segments': [{'index': 0}]}, f)
    saved = _capture(monkeypatch)
    M._auto_verify_alignment(str(tmp_path), 'no.mp4', params={})
    for _ in range(60):
        if 'align_report.json' in saved:
            break
        time.sleep(0.05)
    rep = saved['align_report.json']
    assert rep['status'] == 'ok'
    assert rep['summary']['match'] == 1
    assert rep['report'][0]['verdict'] == 'match'


def test_align_detail_normalizes_legacy_list():
    """源码钉：/api/align_detail 必须兼容旧纯数组，且把 status/reason 传出去。"""
    src = open(os.path.join(ROOT, 'handler.py'), encoding='utf-8').read()
    i = src.index('def _get_align_detail')
    seg = src[i:i + 4000]
    assert 'isinstance(rep_raw, list)' in seg, '旧纯数组报告会让 .get 崩'
    assert "'status': rep.get('status')" in seg
    assert "'reason': rep.get('reason')" in seg
    assert "(rep or {}).get('report')" not in seg, '三形态兼容后不该再出现这段'


def test_align_detail_is_reachable_by_get():
    """路由钉：前端用 GET 取逐句对齐，必须登记在 GET_EXACT。

    v1.4.92 只登记在 POST_EXACT，前端 fetch 默认 GET → 面板恒 404，
    「逐句对齐/换画面」整条闭环从上线起就没通过。
    """
    src = open(os.path.join(ROOT, 'handler.py'), encoding='utf-8').read()
    i = src.index('GET_EXACT = {')
    j = src.index('POST_EXACT = {')
    assert "'/api/align_detail'" in src[i:j], 'GET 路由表里必须能查到 align_detail'


def test_handler_does_not_call_missing_self_safe_dir():
    """源码钉：Handler 没有 _safe_dir 方法，写成 self._safe_dir 会静默变成「非法 run」。"""
    src = open(os.path.join(ROOT, 'handler.py'), encoding='utf-8').read()
    assert 'self._safe_dir(' not in src, '模块级函数必须用 _w._safe_dir(...)'
