# -*- coding: utf-8 -*-
"""片段剪切失败必须先 CPU 兜底重试，不能直接回退成未剪辑原片。

实测 2026-12-07：nvenc 探测通过但片段 0 实际编码失败
（`vendor_id : [0][0][0][0]`），旧实现直接 raise → 外层 except 静默回退原片，
成片变成未剪辑的 20 分钟原片 = 精剪完全没做。
"""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_piece_failure_tries_cpu_before_raising():
    src = open(os.path.join(ROOT, 'video_render.py'), encoding='utf-8').read()
    assert 'CPU 编码兜底重试' in src, '必须有片段级 CPU 兜底'
    assert 'CPU 兜底仍失败' in src, '兜底失败才允许 raise'
    # 必须在 raise 之前尝试 libx264 路径
    i_retry = src.find('CPU 编码兜底重试')
    i_raise = src.find("raise RuntimeError('片段 %d 剪切失败（CPU 兜底仍失败）")
    assert 0 < i_retry < i_raise, '兜底重试必须发生在最终 raise 之前'


def test_nvenc_marked_unusable_after_failure():
    src = open(os.path.join(ROOT, 'video_render.py'), encoding='utf-8').read()
    # 失败后必须把 nvenc 标记为不可用，避免后续片段重复失败；
    # 走宿主公共方法，不直接访问私有 _ENC_CACHE 封装。
    assert 'mark_nvenc_unavailable()' in src, '失败后必须调用 mark_nvenc_unavailable()'
    assert '_ENC_CACHE' not in src, 'video_render 不得直接访问宿主私有 _ENC_CACHE'


def test_enc_span_recorded_for_exact_replacement():
    src = open(os.path.join(ROOT, 'video_render.py'), encoding='utf-8').read()
    assert '_enc_start' in src and '_enc_end' in src, '必须记录编码参数区间才能精确替换'
    assert 'cmd[:_enc_start] + _cpu + cmd[_enc_end:]' in src, '替换必须只动编码参数段'
