# -*- coding: utf-8 -*-
"""逐句人工选画面：确定性候选、选择持久化与合成前校验。

这里不调用模型，也不改变自动对齐算法。候选只是让人看到若干不同的源片窗口；
人工选择才是最终依据。所有时间均为源片坐标（秒）。
"""
import json
import math
import os
import re
import threading
import time


SELECTIONS_FILE = 'manual_selections.json'
_LOCK = threading.RLock()
_STOP_TERMS = {
    '一个', '一些', '一种', '自己', '什么', '怎么', '为什么', '就是', '不是',
    '没有', '知道', '已经', '这个', '那个', '他们', '我们', '你们', '可以',
    '时候', '地方', '事情', '东西', '还是', '但是', '所以', '因为', '如果',
    '之后', '之前', '现在', '最后', '开始', '似乎', '可能', '画面', '镜头',
    '男子', '男人', '女人', '人物', '一名', '两人', '进行', '正在', '看向',
}
_BAD_EVENT_TERMS = {
    '画面全黑': 8.0,
    '无可见人物': 5.0,
    '无清晰人物': 1.5,
    '画面显示文字': 4.0,
    '制作人员名单': 4.0,
}


class SelectionError(ValueError):
    """人工选择文件或请求不合法。"""


def _atomic_json_dump(path, data):
    tmp = '%s.tmp.%d.%d' % (path, os.getpid(), threading.get_ident())
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def load_selections(run_dir):
    """读取人工选择；不存在时返回空表，损坏时明确报错，绝不静默覆盖。"""
    path = os.path.join(run_dir, SELECTIONS_FILE)
    if not os.path.isfile(path):
        return {'version': 1, 'items': {}}
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except Exception as exc:
        raise SelectionError('人工选择文件损坏，请修复或移走 %s：%s' % (SELECTIONS_FILE, exc))
    if not isinstance(data, dict) or not isinstance(data.get('items'), dict):
        raise SelectionError('人工选择文件格式不正确')
    items = {}
    for key, value in data['items'].items():
        try:
            idx = int(key)
        except (TypeError, ValueError):
            continue
        if idx < 0 or not isinstance(value, dict):
            continue
        status = value.get('status')
        if status not in ('selected', 'rejected', 'accepted'):
            continue
        row = {'status': status, 'updated_at': value.get('updated_at') or 0}
        if status == 'selected':
            try:
                vs = float(value['src_start'])
                ve = float(value['src_end'])
            except (KeyError, TypeError, ValueError):
                continue
            if vs < 0 or ve <= vs:
                continue
            row.update({
                'candidate_id': str(value.get('candidate_id') or ''),
                'src_start': vs,
                'src_end': ve,
            })
        items[str(idx)] = row
    return {'version': 1, 'items': items}


def build_custom_candidate(src_start, src_end, required_duration, video_duration):
    """构造自由选段；不信任浏览器坐标，服务端重新检查时长与源片边界。"""
    try:
        vs = float(src_start)
        ve = float(src_end)
        required = max(0.5, float(required_duration))
        duration = float(video_duration)
    except (TypeError, ValueError):
        raise SelectionError('自由选段的时间格式不正确')
    if not all(math.isfinite(v) for v in (vs, ve, required, duration)):
        raise SelectionError('自由选段的时间必须是有限数值')
    if duration <= 0:
        raise SelectionError('无法读取源片时长，暂时不能自由选段')
    if vs < 0 or ve > duration + 0.05:
        raise SelectionError('选段超出源片范围（源片共 %.1f 秒）' % duration)
    ve = min(ve, duration)
    if ve <= vs:
        raise SelectionError('出点必须晚于入点')
    if ve - vs + 0.001 < required:
        raise SelectionError('选段至少 %.2f 秒，才能容纳当前配音和 0.35 秒余量' % required)
    vs, ve = round(vs, 3), round(ve, 3)
    return {
        'id': 'free-%d-%d' % (round(vs * 1000), round(ve * 1000)),
        'scene_index': -1, 'src_start': vs, 'src_end': ve,
        'duration': round(ve - vs, 3), 'preview_at': round((vs + ve) / 2.0, 3),
        'location': '', 'characters': '', 'event': '源片自由选段',
        'event_chain': '', 'asr': '', 'is_current': False,
        'is_custom': True, 'score': 0, 'match_terms': [],
    }


def save_selection(run_dir, index, action, candidate=None):
    """原子保存一句的选择；auto 只撤销状态，accept 表示确认自动窗口。"""
    idx = int(index)
    if idx < 0 or action not in ('select', 'custom', 'reject', 'accept', 'auto'):
        raise SelectionError('无效的句号或操作')
    with _LOCK:
        data = load_selections(run_dir)
        key = str(idx)
        if action == 'auto':
            data['items'].pop(key, None)
            entry = None
        elif action in ('reject', 'accept'):
            entry = {'status': 'rejected' if action == 'reject' else 'accepted',
                     'updated_at': time.time()}
            data['items'][key] = entry
        else:
            if not isinstance(candidate, dict):
                raise SelectionError('请选择候选画面')
            try:
                vs = float(candidate['src_start'])
                ve = float(candidate['src_end'])
            except (KeyError, TypeError, ValueError):
                raise SelectionError('候选窗口不完整')
            cid = str(candidate.get('id') or '').strip()
            if not cid or vs < 0 or ve <= vs:
                raise SelectionError('候选窗口不合法')
            if action == 'custom' and not candidate.get('is_custom'):
                raise SelectionError('自由选段缺少服务端校验标记')
            entry = {
                'status': 'selected', 'candidate_id': cid,
                'src_start': round(vs, 3), 'src_end': round(ve, 3),
                'updated_at': time.time(),
            }
            data['items'][key] = entry
        _atomic_json_dump(os.path.join(run_dir, SELECTIONS_FILE), data)
        return entry


def selection_progress(selections, total):
    selected = rejected = accepted = 0
    for row in (selections.get('items') or {}).values():
        if row.get('status') == 'selected':
            selected += 1
        elif row.get('status') == 'rejected':
            rejected += 1
        elif row.get('status') == 'accepted':
            accepted += 1
    return {
        'selected': selected, 'rejected': rejected, 'accepted': accepted,
        'done': selected + rejected + accepted, 'total': max(0, int(total)),
    }


def apply_saved_locks(items, selections):
    """合成前用磁盘选择覆盖前端数值；未显式锁定的普通编辑保持原行为。"""
    saved = selections.get('items') or {}
    locked = 0
    for item in items or []:
        if not item.get('manual_lock'):
            continue
        key = str(item.get('index', -1))
        row = saved.get(key)
        if not row or row.get('status') != 'selected':
            raise SelectionError('第 %d 句的人工选择已失效，请重新选画面' % (item.get('index', 0) + 1))
        item['video_start'] = float(row['src_start'])
        item['video_end'] = float(row['src_end'])
        item['manual_candidate_id'] = row.get('candidate_id') or ''
        locked += 1
    return locked


def _terms(text):
    text = str(text or '').lower()
    out = set(re.findall(r'[a-z][a-z0-9]+', text))
    for run in re.findall(r'[\u3400-\u9fff]+', text):
        for size in (2, 3):
            for i in range(max(0, len(run) - size + 1)):
                token = run[i:i + size]
                if token not in _STOP_TERMS:
                    out.add(token)
    return out


def _overlap(a0, a1, b0, b1):
    return max(0.0, min(a1, b1) - max(a0, b0))


def _fit_window(start, end, needed, video_duration, fraction=0.15):
    start = max(0.0, float(start))
    end = max(start + 0.1, float(end))
    needed = max(0.5, float(needed))
    if video_duration > 0:
        end = min(end, video_duration)
    length = end - start
    if length >= needed:
        latest = end - needed
        vs = start + (latest - start) * max(0.0, min(1.0, fraction))
        ve = vs + needed
    else:
        # 场景短于配音时允许越过场景尾，但绝不越过源片尾。
        vs = start
        ve = vs + needed
        if video_duration > 0 and ve > video_duration:
            ve = video_duration
            vs = max(0.0, ve - needed)
    return round(vs, 3), round(ve, 3)


def _same_window(a, b):
    return abs(a['src_start'] - b['src_start']) < 0.15 and abs(a['src_end'] - b['src_end']) < 0.15


def _candidate_row(scene_index, scene, span, current=False, score=0.0, terms=None):
    vs, ve = span
    event = str(scene.get('event') or scene.get('summary') or '无场景描述')
    chain = str(scene.get('event_chain') or '')
    return {
        'id': 'current' if current else 's%d-%d-%d' % (scene_index, round(vs * 1000), round(ve * 1000)),
        'scene_index': scene_index,
        'src_start': round(float(vs), 3), 'src_end': round(float(ve), 3),
        'duration': round(float(ve - vs), 3),
        'preview_at': round(float(vs + (ve - vs) * 0.42), 3),
        'location': str(scene.get('location') or ''),
        'characters': str(scene.get('characters') or ''),
        'event': event[:500],
        'event_chain': chain[:700],
        'asr': str(scene.get('asr_text') or '')[:500],
        'is_current': bool(current),
        'score': round(float(score), 4),
        'match_terms': list(terms or [])[:5],
    }


def build_candidates(state, scenes, index, audio_duration, current_span=None,
                     video_duration=0.0, limit=6, scene_story=None, asr=None):
    """返回当前窗口 + 不同场景窗口；不足时再给同场景的不同时间位置。

    排序使用可解释的字符词组重合、原对齐场景与无效画面惩罚，不输出“置信度”。
    """
    idx = int(index)
    narr = state.get('narr') or []
    if idx < 0 or idx >= len(narr):
        raise SelectionError('句号越界')
    limit = max(1, min(12, int(limit or 6)))
    needed = max(0.5, float(audio_duration or 0.0) + 0.35)
    rows = []
    if current_span:
        try:
            c0, c1 = float(current_span[0]), float(current_span[1])
            if c0 >= 0 and c1 > c0:
                rows.append(_candidate_row(-1, {}, _fit_window(c0, c1, max(needed, c1 - c0),
                                                               video_duration), current=True))
        except (TypeError, ValueError):
            pass

    prepared = []
    docs = []
    for k, scene in enumerate(scenes or []):
        try:
            s0, s1 = float(scene.get('start', 0) or 0), float(scene.get('end', 0) or 0)
        except (TypeError, ValueError):
            continue
        if s0 < 0 or s1 <= s0:
            continue
        story = (scene_story or {}).get(str(k)) or {}
        merged = dict(scene)
        merged['event_chain'] = str(story.get('event_chain') or scene.get('event_chain') or '')
        merged['asr_text'] = ' '.join(
            str(a.get('text') or '') for a in (asr if asr is not None else state.get('asr') or [])
            if _overlap(s0, s1, float(a.get('start', 0) or 0), float(a.get('end', 0) or 0)) > 0
        )
        text = ' '.join(str(merged.get(key) or '') for key in
                        ('event', 'summary', 'location', 'characters', 'event_chain', 'dialogue', 'asr_text'))
        doc = _terms(text)
        docs.append(doc)
        prepared.append((k, merged, s0, s1, doc, text))
    if not prepared:
        return rows

    narr_terms = _terms(narr[idx])
    df = {}
    for doc in docs:
        for term in doc:
            df[term] = df.get(term, 0) + 1
    aligned = set()
    raw_aligned = (state.get('scene_alignment') or {}).get(str(idx)) or []
    for value in raw_aligned:
        try:
            aligned.add(int(value))
        except (TypeError, ValueError):
            pass

    ranked = []
    for k, scene, s0, s1, doc, text in prepared:
        common = narr_terms & doc
        weighted = {t: (1.0 + math.log((len(prepared) + 1.0) / (df.get(t, 0) + 1.0))) for t in common}
        score = sum(weighted.values()) / max(3.0, math.sqrt(max(1, len(narr_terms))))
        location = str(scene.get('location') or '')
        if location and location != '未知' and location in str(narr[idx]):
            score += 2.5
        if k in aligned:
            score += 1.25
        for marker, penalty in _BAD_EVENT_TERMS.items():
            if marker in text:
                score -= penalty
        terms = sorted(common, key=lambda t: (-weighted[t], -len(t), t))
        ranked.append((score, k, scene, s0, s1, terms))
    ranked.sort(key=lambda row: (-row[0], row[1]))

    def add_row(row, fraction):
        score, k, scene, s0, s1, terms = row
        span = _fit_window(s0, s1, needed, video_duration, fraction)
        if video_duration > 0 and span[1] - span[0] + 0.01 < needed:
            return
        cand = _candidate_row(k, scene, span, score=score, terms=terms)
        if any(_same_window(cand, old) for old in rows):
            return
        rows.append(cand)

    # 第一轮严格一个场景一个候选，优先保证“不同画面”而不是同镜头微调。
    for row in ranked:
        if len(rows) >= limit:
            break
        add_row(row, 0.15)
    # 场景数不足时才补同场景的不同窗口，仍按起终点去重。
    for fraction in (0.65, 0.4, 0.9):
        for row in ranked:
            if len(rows) >= limit:
                break
            add_row(row, fraction)
        if len(rows) >= limit:
            break
    return rows[:limit]


def review_priority(candidates, aligned_count=0, has_scene_index=True):
    """返回确定性的复核顺序提示，不把它伪装成模型置信度。

    分值只用于排序：候选越少、文字命中越弱、前两名越接近，越值得先看。
    用户仍可逐句访问；这个函数绝不替用户接受或排除画面。
    """
    if not has_scene_index:
        return 100, ['没有场景索引，只能核对当前窗口']
    if not candidates:
        return 100, ['没有可用候选']
    ranked = [c for c in candidates if not c.get('is_current') and not c.get('saved_only')]
    if not ranked:
        return 90, ['只有当前自动窗口，缺少可替代画面']

    value = 10
    reasons = []
    best = max(float(c.get('score', 0) or 0) for c in ranked)
    hits = max(len(c.get('match_terms') or []) for c in ranked)
    if best <= 0 or hits == 0:
        value += 45
        reasons.append('候选与解说的文字命中较弱')
    elif best < 1.25:
        value += 25
        reasons.append('候选的文字关联度偏低')
    if not aligned_count:
        value += 20
        reasons.append('自动对齐没有关联场景')
    if len(ranked) < 3:
        value += 10
        reasons.append('可替代画面偏少')
    if len(ranked) > 1:
        scores = sorted((float(c.get('score', 0) or 0) for c in ranked), reverse=True)
        if abs(scores[0] - scores[1]) < 0.35:
            value += 12
            reasons.append('前两个候选区分度较低')
    if not reasons:
        reasons.append('未发现明显候选风险，可快速确认')
    return min(100, value), reasons
