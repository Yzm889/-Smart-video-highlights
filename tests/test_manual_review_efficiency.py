# -*- coding: utf-8 -*-
"""人工校准效率版：鼠标队列、持久进度与手动候选扩展接线。"""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_manual_review_controls_and_progress_exist():
    html = open(os.path.join(ROOT, 'static', 'desktop', 'index.html'), encoding='utf-8').read()
    for element_id in (
            'manualReviewSummary', 'manualProgressBreakdown', 'manualProgressFill',
            'manualPriority', 'manualNextReview', 'manualExpand', 'manualUndo'):
        assert 'id="%s"' % element_id in html
    assert 'id="manualAuto">确认自动并继续</button>' in html


def test_manual_mouse_flow_uses_pending_queue_not_blind_increment():
    js = open(os.path.join(ROOT, 'static', 'desktop', 'desktop.js'), encoding='utf-8').read()
    assert "fetch('/api/manual_review_summary?run_dir='" in js
    assert 'const next = _nextReviewPos();' in js
    assert 'await loadManualSegment(next, 6);' in js
    assert "it._manualStatus = action === 'reject' ? 'rejected' : (action === 'accept' ? 'accepted' : '')" in js
    assert "$('manualAuto').addEventListener('click', () => _saveManual('accept'));" in js
    assert "$('manualUndo').addEventListener('click', () => _saveManual('auto'));" in js
    assert "$('manualExpand').addEventListener('click', () => loadManualSegment(_manualPos, 12));" in js
    assert 'candidate_id:action === \'select\' ? cand.id : \'\', candidate_limit:_manualLimit' in js


def test_reject_enters_free_select_and_custom_save_targets_only_current_sentence():
    js = open(os.path.join(ROOT, 'static', 'desktop', 'desktop.js'), encoding='utf-8').read()
    assert "$('manualReject').addEventListener('click', _openManualCustom);" in js
    assert "$('manualRejectConfirm').addEventListener('click', () => _saveManual('reject'));" in js
    assert "_saveManual(_manualMode === 'custom' ? 'custom' : 'select')" in js
    assert "if(action === 'custom'){ request.src_start = cand.src_start; request.src_end = cand.src_end; }" in js
    assert "if(action === 'select' || action === 'custom'){" in js
    assert "it.video_start = cand.src_start; it.video_end = cand.src_end;" in js
    assert "$('manualMarkIn').addEventListener('click', () => _manualMarkPoint('start'));" in js
    assert "$('manualMarkOut').addEventListener('click', () => _manualMarkPoint('end'));" in js
    assert "document.querySelectorAll('[data-manual-trim]')" in js
