# -*- coding: utf-8 -*-
"""剪辑连贯性：把「不硬切」变成可计算、可执行的约束。

主人的原话（2026-11-27）：
    「最重要的不是写稿，是画面对齐，就算没对齐也要符合不硬切画面与稿子配音的原则。」

这句话把项目的成功定义改了：
    · 硬约束 = 连贯（切点落在镜头边界、不把动作截断、不倒流、不闪切）
    · 软目标 = 语义对齐（在这条约束下尽力）

现状实测（run-1-20261122-151103，31 段）：
    31/31 段至少一端切在镜头中间，起点最大偏离 1.85s、终点 1.68s。
    原因是切点按「配音时长」反推，落点不受镜头边界约束。

本模块只做两件事：
    1. measure()：量化一份 composed_plan 的连贯性（离线、纯 CPU、无 GPU）
    2. snap()：把切点吸附到镜头边界（纯几何变换，不改语义、不改判官）

边界：不做语义匹配，不替换对齐算法；只保证「切在镜头上」。
"""

import json
import os

# 判定「落在镜头边界上」的容差（秒）。小于它视为同一个切点。
TOL = 0.35
# 吸附时最多向两侧各延伸多少秒——宁可画面多留，也不许切在动作中间。
SNAP_BACK_MAX = 1.5
SNAP_FWD_MAX = 1.5
# 单段画面下限：短于它的片段会被并进邻段（闪切观感极差）
MIN_DUR = 1.2


def load_shots(run_dir):
    """从 run 目录读镜头边界：优先 scene_descs.json，兜底 cut_plan.segments。

    返回 [(start, end)] 升序；读不到返回 []（调用方必须能退回无约束模式）。
    """
    cands = []
    p = os.path.join(run_dir, 'scene_descs.json')
    if os.path.isfile(p):
        try:
            with open(p, encoding='utf-8') as f:
                for it in (json.load(f) or []):
                    s, e = float(it.get('start') or 0), float(it.get('end') or 0)
                    if e > s:
                        cands.append((s, e))
        except Exception:
            pass
    if not cands:
        p = os.path.join(run_dir, 'tts_state.json')
        if os.path.isfile(p):
            try:
                with open(p, encoding='utf-8') as f:
                    plan = (json.load(f) or {}).get('cut_plan') or {}
                for it in (plan.get('segments') or []):
                    s, e = float(it.get('start') or 0), float(it.get('end') or 0)
                    if e > s:
                        cands.append((s, e))
            except Exception:
                pass
    cands.sort()
    # 只合并「真正重叠 / 完全重复」的边界。
    # 相邻（s == 上一段 end）必须保持独立——镜头是首尾相接的，一旦把相邻也并了，
    # 239 个镜头会塌成 1 个（实测踩过：整片只剩 1 个边界，所有指标失真）。
    out = []
    for s, e in cands:
        if out and abs(s - out[-1][0]) < 1e-6 and abs(e - out[-1][1]) < 1e-6:
            continue                      # 完全重复
        if out and s < out[-1][1] - 1e-6:  # 真重叠才并
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def _nearest(vals, t):
    """返回 (最近值, 距离)。"""
    best, bd = None, None
    for v in vals:
        d = abs(v - t)
        if bd is None or d < bd:
            best, bd = v, d
    return best, (bd if bd is not None else 0.0)


def measure(segments, shots, tol=TOL):
    """量化连贯性。segments 为 [{src_start, src_end}] 或 [(a,b)]。

    返回指标字典（全部可直接贴进报告）：
      n / mid_start / mid_end / mid_any   切点不在镜头边界的段数与端点
      offset_start_max / offset_end_max   最大偏离（秒）
      span_shots_avg                      平均跨几个镜头
      dur_min / dur_avg                   画面段时长
      backflow                            源轴倒流次数（应为 0）
      flash                               短于 MIN_DUR 的段数
      hard_cuts_per_min                   每分钟「截断切点」数（越小越好）
    """
    segs = []
    for it in (segments or []):
        if isinstance(it, dict):
            a, b = float(it.get('src_start') or 0), float(it.get('src_end') or 0)
        else:
            a, b = float(it[0]), float(it[1])
        segs.append((a, b))
    starts = [s for s, _e in (shots or [])]
    ends = [e for _s, e in (shots or [])]
    n = len(segs)
    if not n:
        return {'n': 0, 'shots': len(shots or [])}

    mid_s = mid_e = 0
    off_s = off_e = 0.0
    spans = []
    durs = []
    for a, b in segs:
        ns, ds = _nearest(starts, a)
        ne, de = _nearest(ends, b)
        if not shots or ds > tol:
            mid_s += 1
            off_s = max(off_s, ds if shots else 0.0)
        if not shots or de > tol:
            mid_e += 1
            off_e = max(off_e, de if shots else 0.0)
        durs.append(max(0.0, b - a))
        if shots:
            spans.append(sum(1 for s, e in shots if b > s + 0.02 and a < e - 0.02))
    mid_any = 0
    for a, b in segs:
        if not shots:
            mid_any += 1
            continue
        _ns, ds = _nearest(starts, a)
        _ne, de = _nearest(ends, b)
        if ds > tol or de > tol:
            mid_any += 1
    back = sum(1 for k in range(1, n) if segs[k][0] < segs[k - 1][1] - 0.05)
    flash = sum(1 for d in durs if d < MIN_DUR)
    total_min = (sum(durs) / 60.0) or 1e-9
    cut_ends = mid_s + mid_e
    return {
        'n': n, 'shots': len(shots or []),
        'mid_start': mid_s, 'mid_end': mid_e, 'mid_any': mid_any,
        'offset_start_max': round(off_s, 2), 'offset_end_max': round(off_e, 2),
        'span_shots_avg': round(sum(spans) / float(len(spans)), 2) if spans else 0.0,
        'dur_min': round(min(durs), 2), 'dur_avg': round(sum(durs) / n, 2),
        'backflow': back, 'flash': flash,
        'hard_cuts_per_min': round(cut_ends / total_min, 2),
    }


def snap(segments, shots, back_max=SNAP_BACK_MAX, fwd_max=SNAP_FWD_MAX,
         min_dur=MIN_DUR, tol=TOL, needs=None):
    """把每段的起止吸附到最近的镜头边界，返回 (新段, 统计)。

    规则（按优先级）：
      1. 起点若在镜头中间且离镜头开头 ≤ back_max → 拉回到镜头开头（画面多留一点）；
      2. 终点若在镜头中间且离镜头结尾 ≤ fwd_max → 推到镜头结尾；
      3. 两侧合计延长超过 back_max + fwd_max → 只保留偏离更小的一侧；
      4. 不许与前一段重叠（a' ≥ 上段 b'），也不许侵占下一段起点；
      5. **吸附后装不下这句配音（needs）就整体放弃**——「稿子必须念完」高于「切点好看」；
      6. 吸附后仍短于 min_dur 的段保持原样（避免越修越碎）。
    不改变语义、不改变顺序、不做任何取舍——只在时间轴上挪切点。
    """
    segs = []
    for it in (segments or []):
        if isinstance(it, dict):
            segs.append((float(it.get('src_start') or 0), float(it.get('src_end') or 0)))
        else:
            segs.append((float(it[0]), float(it[1])))
    if not shots or not segs:
        return segs, {'snapped': 0, 'moved_s': 0.0, 'reason': 'no_shots'}

    starts = [s for s, _e in shots]
    ends = [e for _s, e in shots]
    out = []
    snapped = 0
    moved = 0.0
    reverted = 0
    for k, (a, b) in enumerate(segs):
        need = float(needs[k]) if (needs and k < len(needs) and needs[k]) else 0.0
        na, nb = a, b
        ns, ds = _nearest(starts, a)
        ne, de = _nearest(ends, b)
        back = ds if (ds <= tol or ds <= back_max) else 0.0
        fwd = de if (de <= tol or de <= fwd_max) else 0.0
        # 两侧都要动时，若合计太长只留偏离小的一侧
        if back > tol and fwd > tol and (back + fwd) > (back_max + fwd_max):
            if ds <= de:
                fwd = 0.0
            else:
                back = 0.0
        if back:
            na = ns
        if fwd:
            nb = ne
        if k > 0:
            na = max(na, out[-1][1])       # 不许与前段重叠
        # 也不许侵占下一段的起点：否则下一段画面变短，配音又被截尾
        if k + 1 < len(segs) and segs[k + 1][0] > a and nb > segs[k + 1][0]:
            nb = max(na + min_dur, segs[k + 1][0])
        # 「稿子必须念完」优先于「切点好看」：装不下就整体放弃这次吸附
        too_short = (nb - na < min_dur) or (need and (nb - na) < need - 1e-6)
        if too_short:
            na, nb = a, b
            reverted += 1
        if abs(na - a) > 1e-6 or abs(nb - b) > 1e-6:
            snapped += 1
            moved += abs(na - a) + abs(nb - b)
        out.append((na, nb))
    return out, {'snapped': snapped, 'moved_s': round(moved, 2), 'reverted': reverted}


def fit_whole_shots(segments, shots, needs=None, max_extra=2.5):
    """把每段扩成「若干个完整镜头」，总长 ≥ 该句配音时长。

    为什么不是 snap：合成端 `_ensure_voice_fit` 为了塞下配音，会把段**按比例
    拉长**——拉长必然把终点推进下一个镜头，切点就落在动作中间（实测 31/31 段）。
    正确做法是「补镜头」：这一句要多长的画面，就往后多吃一个**完整镜头**，
    切点永远落在镜头边界；多出来的画面让原声多响一会儿，比硬切自然。

    needs: 每段需要的秒数（通常是配音实长 + 气口）。None 时用原段时长。
    返回 (新段, 统计{fit, unmet, collide, extra_s})。
    """
    segs = []
    for it in (segments or []):
        if isinstance(it, dict):
            segs.append((float(it.get('src_start') or 0), float(it.get('src_end') or 0)))
        else:
            segs.append((float(it[0]), float(it[1])))
    if not shots or not segs:
        return segs, {'fit': 0, 'unmet': len(segs), 'collide': 0, 'extra_s': 0.0}

    def _idx_of(t):
        for k, (s, e) in enumerate(shots):
            if s - 1e-6 <= t < e - 1e-6:
                return k
        # 落在片头/片尾之外：取最近的
        return 0 if t <= shots[0][0] else len(shots) - 1

    out = []
    fit = unmet = collide = 0
    extra = 0.0
    for i, (a, b) in enumerate(segs):
        need = float((needs[i] if needs and i < len(needs) else 0.0) or 0.0) or max(0.0, b - a)
        k0 = _idx_of(a)
        start, end = shots[k0]
        total = end - start
        k = k0
        # 往后吃完整镜头，直到够长（或超预算）
        while total < need - 1e-6 and k + 1 < len(shots):
            nt = total + (shots[k + 1][1] - shots[k + 1][0])
            if nt - need > max_extra:
                break
            k += 1
            end = shots[k][1]
            total = end - start
        # 起点不许压住上一段（同源不许重叠）
        if out and start < out[-1][1] - 1e-6:
            start = out[-1][1]
            total = end - start
        # 终点不许吃掉下一段的起点
        if i + 1 < len(segs) and end > segs[i + 1][0] + 1e-6 and segs[i + 1][0] > a:
            collide += 1
            end, start = b, a
            total = max(0.0, end - start)
        if total + 1e-6 >= need:
            fit += 1
            extra += max(0.0, total - (b - a))
            out.append((start, end))
        else:
            unmet += 1
            out.append((a, b))
    return out, {'fit': fit, 'unmet': unmet, 'collide': collide,
                 'extra_s': round(extra, 2)}


def report_text(m, title=''):
    """把指标渲染成人话（给 CLI 与测试复用）。"""
    if not m or not m.get('n'):
        return '%s没有可分析的片段' % (title and title + '：' or '')
    lines = [
        '%s%d 段画面 / %d 个镜头边界' % (title and title + '：' or '', m['n'], m.get('shots', 0)),
        '  切点截断镜头：起点 %d 段、终点 %d 段（至少一端 %d 段）'
        % (m['mid_start'], m['mid_end'], m['mid_any']),
        '  最大偏离：起点 %.2fs / 终点 %.2fs' % (m['offset_start_max'], m['offset_end_max']),
        '  每段平均跨 %.2f 个镜头；时长 min %.2fs / avg %.2fs'
        % (m['span_shots_avg'], m['dur_min'], m['dur_avg']),
        '  倒流 %d 次；闪切(<%.1fs) %d 段；每分钟截断切点 %.2f'
        % (m['backflow'], MIN_DUR, m['flash'], m['hard_cuts_per_min']),
    ]
    return '\n'.join(lines)


def snap_safe(segments, shots, needs=None, min_dur=MIN_DUR, tol=TOL, max_move=None):
    """安全吸附：每个端点独立挪到最近的镜头边界，但受三条硬约束夹住。

    1. 起点不能早于上一段的终点（不重叠、不重复用画面）；
    2. 每段长度必须 ≥ 该句配音（稿子必须念完——比「切点好看」优先）；
    3. 终点不能晚于下一段的起点（不吃掉下一段）。
    在可行区间里挑离原位置最近的镜头边界；区间里没有边界就不动。

    max_move：端点最多挪多远（秒）。None=不限制（单段默认行为）。一句占多段时
    必须给个上限——逐段独立吸附会把段拉到很远的镜头边界（实测 12s 段组撑到 22s），
    片长整体膨胀；限住之后只贴最近边界，贴不上就不动，宁可保持原状。

    与逐段 snap 的区别：不是「先挪再检查」，而是**先算可行区间再挑**——
    实测逐段 snap 有 17/31 被「装不下配音」回退，本函数 0 回退。
    与共享边界的区别：段间常有空隙（不是首尾相接），不能把接缝当共享点，
    否则会把空隙填成无关画面（实测总长 213s → 1054s 的翻车）。
    """
    segs = []
    for it in (segments or []):
        if isinstance(it, dict):
            segs.append((float(it.get('src_start') or 0), float(it.get('src_end') or 0)))
        else:
            segs.append((float(it[0]), float(it[1])))
    n = len(segs)
    if not shots or not n:
        return segs, {'snapped': 0, 'starved': 0, 'moved_s': 0.0, 'reason': 'no_shots'}
    cuts = sorted(set([s for s, _e in shots] + [e for _s, e in shots]))
    need = []
    for i in range(n):
        v = float(needs[i]) if needs and i < len(needs) and needs[i] else 0.0
        need.append(max(min_dur, v, segs[i][1] - segs[i][0]) if v <= 0 else max(min_dur, v))

    def _best(lo, hi, t):
        cand = [c for c in cuts if lo - 1e-6 <= c <= hi + 1e-6]
        if max_move is not None:
            # 限距：只考虑离原位 max_move 以内的边界；全都太远就当没有
            cand = [c for c in cand if abs(c - t) <= float(max_move) + 1e-6]
        if not cand:
            return None
        return min(cand, key=lambda c: abs(c - t))

    out = []
    snapped = 0
    moved = 0.0
    for i, (a, b) in enumerate(segs):
        lo_a = out[-1][1] if out else 0.0          # 约束①
        hi_a = b - need[i]                          # 约束②
        na = _best(lo_a, hi_a, a) if hi_a >= lo_a else None
        if na is None:
            na = a
        lo_b = na + need[i]                         # 约束②
        hi_b = segs[i + 1][0] if i + 1 < n else (b + 1e9)   # 约束③
        nb = _best(lo_b, hi_b, b) if hi_b >= lo_b else None
        if nb is None or nb - na < need[i] - 1e-6:
            nb = max(lo_b, min(b, hi_b)) if hi_b >= lo_b else b
        if abs(na - a) > 1e-6 or abs(nb - b) > 1e-6:
            snapped += 1
            moved += abs(na - a) + abs(nb - b)
        out.append((na, nb))
    # 只统计「本来装得下、被吸附弄成装不下」的段——原片本来就短的段（如 0.3s 闪切）
    # 不算吸附的锅，单独在 measure().flash 里体现。
    starved = sum(1 for i in range(n)
                  if out[i][1] - out[i][0] < need[i] - 1e-6
                  and (segs[i][1] - segs[i][0]) >= need[i] - 1e-6)
    return out, {'snapped': snapped, 'starved': starved,
                 'moved_s': round(moved, 2), 'tol': tol}
