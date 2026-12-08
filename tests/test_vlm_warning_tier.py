# -*- coding: utf-8 -*-
"""VLM 降级警告两档分层（severe / mild）回归锁定。

背景：v1.6.1 主画面索引不可用会推 severe 警告；v1.6.2 补「融合评分 enrichment
退化」的 mild 档。主索引为空=severe（位置均匀兜底、系统性错位）；仅动作链/画面
匹配退化=mild（纯台词匹配，主索引已在）。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import webui_server as W  # noqa: E402  宿主晚绑定层
import vlm_index as V    # noqa: E402


def test_warn_severe_message():
    progress = {'warnings': []}
    V._warn_vlm_down(progress, '502 Bad Gateway', level='severe')
    assert len(progress['warnings']) == 1
    msg = progress['warnings'][0]
    assert '画面索引为空' in msg
    assert '系统性错位' in msg


def test_warn_mild_message():
    progress = {'warnings': []}
    V._warn_vlm_down(progress, 'Connection refused', level='mild')
    assert len(progress['warnings']) == 1
    msg = progress['warnings'][0]
    assert '融合评分退化' in msg
    assert '纯台词匹配' in msg
    assert '系统性错位' not in msg


def test_warn_none_progress_is_safe():
    # progress 为 None 时不得抛错
    V._warn_vlm_down(None, 'x', level='severe')
    V._warn_vlm_down(None, 'x', level='mild')


def test_event_windows_ping_failure_warns_mild(monkeypatch):
    scenes = [{'start': 0.0, 'end': 5.0}]
    monkeypatch.setattr(W, 'vlm_enabled', lambda: True)
    monkeypatch.setattr(W, 'vlm_ping', lambda: (False, '502 Bad Gateway'))
    progress = {'warnings': []}
    out = V._vlm_event_windows('fake.mp4', scenes, None, None, progress)
    assert out == {}
    assert len(progress['warnings']) == 1
    assert '融合评分退化' in progress['warnings'][0]


def test_event_windows_disabled_does_not_warn(monkeypatch):
    scenes = [{'start': 0.0, 'end': 5.0}]
    monkeypatch.setattr(W, 'vlm_enabled', lambda: False)
    progress = {'warnings': []}
    out = V._vlm_event_windows('fake.mp4', scenes, None, None, progress)
    assert out == {}
    assert progress['warnings'] == [], '用户主动关闭 VLM 不属于失败，不应报警'
