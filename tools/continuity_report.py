# -*- coding: utf-8 -*-
"""剪辑连贯性体检 / 吸附预演（离线，纯 CPU，不占 GPU）。

用法：
    python tools/continuity_report.py <run_dir>
    python tools/continuity_report.py <run_dir> --apply        # 预演吸附后的指标
    python tools/continuity_report.py <run_dir> --apply --write # 写回 continuity_report.json

判据（主人 2026-11-27 定的原则）：
    硬约束 = 切点落在镜头边界、不截断动作、不倒流、不闪切
    软目标 = 语义对齐
所以先看「至少一端截断」和「每分钟截断切点」，再看 match%。
"""

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import continuity as C  # noqa: E402


def _load_plan(run_dir):
    p = os.path.join(run_dir, 'composed_plan.json')
    if not os.path.isfile(p):
        raise SystemExit('找不到 composed_plan.json：%s' % p)
    with open(p, encoding='utf-8') as f:
        return json.load(f)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('run_dir')
    ap.add_argument('--apply', action='store_true', help='预演吸附到镜头边界后的指标')
    ap.add_argument('--fit', action='store_true', help='预演「补完整镜头」后的指标（推荐）')
    ap.add_argument('--write', action='store_true', help='把体检结果写入 run 目录')
    ap.add_argument('--json', action='store_true', help='只输出 JSON')
    args = ap.parse_args(argv)

    run_dir = args.run_dir
    plan = _load_plan(run_dir)
    segs = plan.get('segments') or []
    shots = C.load_shots(run_dir)
    before = C.measure(segs, shots)

    out = {'run': os.path.basename(os.path.normpath(run_dir)),
           'shots': len(shots), 'before': before}
    if args.fit:
        needs = [float(it.get('duration') or 0.0) + 0.3 for it in segs]
        new_segs, st = C.fit_whole_shots(segs, shots, needs=needs)
        after = C.measure([{'src_start': a, 'src_end': b} for a, b in new_segs], shots)
        out['fit'] = st
        out['after'] = after
    elif args.apply:
        needs = [float(it.get('duration') or 0.0) + 0.3 for it in segs]
        new_segs, st = C.snap_safe(segs, shots, needs=needs)
        after = C.measure([{'src_start': a, 'src_end': b} for a, b in new_segs], shots)
        out['snap'] = st
        out['after'] = after

    if args.write:
        p = os.path.join(run_dir, 'continuity_report.json')
        with open(p, 'w', encoding='utf-8') as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
        out['written'] = p

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    print(C.report_text(before, '现状'))
    if args.fit or args.apply:
        print(C.report_text(out['after'], '补完整镜头后' if args.fit else '吸附后'))
        st = out.get('fit') or out.get('snap') or {}
        if args.fit:
            print('  补镜头：达成 %d 段 / 未达成 %d 段 / 撞下一段 %d 段，画面净增 %.2fs'
                  % (st.get('fit', 0), st.get('unmet', 0), st.get('collide', 0),
                     st.get('extra_s', 0.0)))
        else:
            print('  安全吸附：改动 %d 段，累计挪动 %.2fs，装不下配音 %d 段%s'
                  % (st.get('snapped', 0), st.get('moved_s', 0.0), st.get('starved', 0),
                     '（无镜头边界，未处理）' if st.get('reason') == 'no_shots' else ''))
        b, a = before, out['after']
        if b.get('n') and a.get('n'):
            print('  改善：截断段 %d → %d；每分钟截断切点 %.2f → %.2f'
                  % (b['mid_any'], a['mid_any'], b['hard_cuts_per_min'], a['hard_cuts_per_min']))
    if out.get('written'):
        print('已写入：%s' % out['written'])
    return 0


if __name__ == '__main__':
    sys.exit(main())
