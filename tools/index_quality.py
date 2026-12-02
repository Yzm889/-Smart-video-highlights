# -*- coding: utf-8 -*-
"""画面索引质量体检（离线、纯 CPU）：回答「索引有没有区分度」。

用法：
    python tools/index_quality.py <run_dir>            # 读 scene_descs.json (+ tts_state.json)
    python tools/index_quality.py <run_dir> --json

为什么要有它：对齐不准的第一嫌疑不是打分，是**索引自己分不出镜头**。
run-1-20261122 实测：239 个镜头里 45% 描述完全重复、48% 的句子最高分被
≥3 个镜头并列、最高相似度只有 0.24 —— 这种索引上再怎么调打分都是抽签。

指标（都是越低/越高越好，括号内为 11-22 基线 → 目标）：
    dup_ratio        描述完全相同的镜头占比               （45% → <15%）
    empty            空描述镜头数                          （4 → 0）
    event_len        event 平均字数                        （21 → ≥25）
    tie_ratio        最高分被 ≥3 个镜头并列的句子占比      （48% → <20%）
    top1_median/max  每句最高相似度的中位数/最大值         （0.24 max → 更高）

说明：相似度用字符级 SequenceMatcher 近似管线的 bigram 打分，只用于横向
对比「同一部片、前后两版索引」，不代表最终对齐率。
"""

import argparse
import json
import os
import re
import sys
from collections import Counter
from difflib import SequenceMatcher


def _norm(s):
    return re.sub(r'[^\u4e00-\u9fff]', '', str(s or ''))


def index_stats(scene_descs):
    """只看索引本身：重复率 / 空描述 / event 长度 / 台词覆盖。"""
    rows = list(scene_descs or [])
    n = len(rows)
    if not n:
        return {'n': 0}
    keys = ['|'.join(str(r.get(k) or '').strip() for k in ('location', 'characters', 'event'))
            for r in rows]
    cnt = Counter(keys)
    dup = sum(v for v in cnt.values() if v > 1)
    # 【2026-12-02 新增】跨场景重复：同一描述出现在**不相邻**的位置。
    # 相邻重复可能是真长镜头（连续画面描述本就一样，可接受）；隔了几十帧
    # 又冒出同一句描述，才是最伤召回的「复用串味」（实测曾有 21 帧跨度
    # 168 秒全同一句）。两个数一起看才能判断是别的问题还是复用问题。
    far_dup = 0
    pos = {}
    for i, k in enumerate(keys):
        pos.setdefault(k, []).append(i)
    for k, idxs in pos.items():
        if len(idxs) < 2:
            continue
        # 该描述的所有出现里，只要有不与上一处相邻的，就算一次跨场景重复
        non_adjacent = sum(1 for a, b in zip(idxs, idxs[1:]) if b - a > 1)
        far_dup += non_adjacent
    ev = [str(r.get('event') or '').strip() for r in rows]
    dlg = [str(r.get('dialogue') or '').strip() for r in rows]
    return {
        'n': n,
        'dup_ratio': round(100.0 * dup / n, 1),
        'far_dup_ratio': round(100.0 * far_dup / n, 1),
        'max_dup_group': cnt.most_common(1)[0][1] if cnt else 0,
        'top_dup_sample': (cnt.most_common(1)[0][0][:40] if cnt else ''),
        'empty': sum(1 for e in ev if len(e) < 2),
        'event_len': round(sum(len(e) for e in ev) / float(n), 1),
        'dialogue_cov': round(100.0 * sum(1 for d in dlg if d) / n, 1),
    }


def match_stats(scene_descs, narr):
    """解说句 × 索引的最高相似度与并列情况（需要 tts_state.json 的 narr）。"""
    rows = list(scene_descs or [])
    sents = [_norm(t) for t in (narr or []) if str(t or '').strip()]
    if not rows or not sents:
        return {}
    evs = [_norm(' '.join([str(r.get('summary') or ''), str(r.get('event') or ''),
                           str(r.get('dialogue') or '')])) for r in rows]
    tops, ties = [], 0
    for s in sents:
        sc = [SequenceMatcher(None, s, e).ratio() for e in evs]
        mx = max(sc) if sc else 0.0
        tops.append(mx)
        if sum(1 for x in sc if x >= mx - 0.02) >= 3:
            ties += 1
    tops.sort()
    return {
        'sentences': len(sents),
        'tie_ratio': round(100.0 * ties / len(sents), 1),
        'top1_median': round(tops[len(tops) // 2], 3),
        'top1_max': round(tops[-1], 3),
    }


def _load(run_dir, name):
    p = os.path.join(run_dir, name)
    if not os.path.isfile(p):
        return None
    try:
        with open(p, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


def report(run_dir):
    sc = _load(run_dir, 'scene_descs.json')
    if not isinstance(sc, list) or not sc:
        raise SystemExit('找不到可用的 scene_descs.json：%s' % run_dir)
    st = _load(run_dir, 'tts_state.json') or {}
    out = {'run': os.path.basename(os.path.normpath(run_dir)),
           'index': index_stats(sc),
           'match': match_stats(sc, st.get('narr') or [])}
    return out


def text(r):
    i, m = r['index'], r.get('match') or {}
    lines = ['%s：%d 个镜头' % (r['run'], i['n']),
             '  描述完全重复：%d 个镜头（%.0f%%，最大一组 %d 个）  目标 <15%%'
             % (round(i['dup_ratio'] * i['n'] / 100.0), i['dup_ratio'], i['max_dup_group']),
             '  其中跨场景重复：%.0f%%（相邻重复可能是真长镜头，这个数才是复用串味）'
             % i.get('far_dup_ratio', 0),
             '  最高频重复：%s' % (i['top_dup_sample'] or '无'),
             '  空描述 %d 个；event 平均 %.1f 字；台词覆盖 %.0f%%'
             % (i['empty'], i['event_len'], i['dialogue_cov'])]
    if m:
        lines.append('  %d 句解说：最高分被 ≥3 镜头并列 %.0f%%（目标 <20%%）；'
                     '最高相似度 中位 %.2f / 最大 %.2f'
                     % (m['sentences'], m['tie_ratio'], m['top1_median'], m['top1_max']))
    else:
        lines.append('  （没有 tts_state.json 的 narr，未算并列率）')
    return '\n'.join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('run_dir')
    ap.add_argument('--json', action='store_true')
    a = ap.parse_args(argv)
    r = report(a.run_dir)
    print(json.dumps(r, ensure_ascii=False, indent=2) if a.json else text(r))
    return 0


if __name__ == '__main__':
    sys.exit(main())
