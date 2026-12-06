# -*- coding: utf-8 -*-
"""源码钉：模型下载「状态可见性」专项 P0（v1.4.81-ux）。

主人反馈（2026-11-13）：台词模型区下载/选择挤一行、状态只写在 <option> 里；
配音安装「等了 3 分钟，进度也不知道，速度也不知道，就干等，到时来个错误又重下」。

本文件钉住四条判据：状态可见 / 进度可感知 / 结果可信 / 失败可恢复。
尤其钉住「不假装成功」：没有校验证据时必须显示「待校验」，不能凭目录存在
就写「完整无误」。
"""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS = os.path.join(ROOT, 'static', 'desktop', 'desktop.js')
HTML = os.path.join(ROOT, 'static', 'desktop', 'index.html')
CSS = os.path.join(ROOT, 'static', 'desktop', 'desktop.css')


def _text(path):
    with open(path, encoding='utf-8') as f:
        return f.read()


def test_whisper_section_is_two_separate_cards():
    """下载格与选择格必须各自独立，且保留原有 id 不破坏事件绑定。"""
    h = _text(HTML)
    assert 'wsp-grid' in h and h.count('wsp-card"') >= 2, '台词模型区要拆成两个独立格子'
    for el_id in ('wspDlBadge', 'wspDlModel', 'btnWhisperDl', 'whisperPullWrap',
                  'setWhisperModel', 'wspVerifyBadge', 'btnWhisperVerify',
                  'whisperDlStatus', 'whisperLangHint'):
        assert 'id="%s"' % el_id in h, '缺少必需 DOM 节点：' + el_id
    # 下拉后面直接跟完整性徽标（用户要求「在后面提示」）
    assert h.index('id="setWhisperModel"') < h.index('id="wspVerifyBadge"')
    assert '.wsp-grid' in _text(CSS) and 'grid-template-columns' in _text(CSS)


def test_integrity_badge_never_claims_ok_without_evidence():
    """结果可信：完整无误必须有校验证据；无证据降级为待校验；坏模型弹窗。"""
    s = _text(JS)
    assert 'framecut_wsp_verify' in s, '校验结论要持久化，重启后仍可信'
    assert 'rec && rec.ok === true' in s, '「完整无误」必须来自成功校验记录'
    assert '完整无误' in s and '模型有误' in s and '待校验' in s
    assert '校验中…' in s, '新一轮下载/校验开始后必须撤掉上一次的结论，不能挂着旧的「完整无误」'
    assert '_wspSaveVerify(model, false' in s, '失败也要落证据，不能下次又显示已下载'
    assert "st.ready === true && st.selected === m" in s, '仅当前生效模型可用后端就绪检查作为正面证据'
    assert 'asr_model_broken' in s and '_fcRenderModelIssueNotice' in s, '坏模型必须有弹窗'
    assert '去下载中心续传' in s, '弹窗只引导到下载中心，不能直接隐式下载'
    assert '点「保存设置」才会生效' in s, '下载 ≠ 设为生效模型，必须说清楚'
    # 不许再出现「有目录就算完整」的写法
    assert '凭目录存在就写「完整无误」' in s  # 约束写进注释，防止后来人改回去


def test_progress_meta_has_numbers_and_eta():
    """进度可感知：% / 已下·总量 / 速度 / 预计剩余 / 已耗时，缺一不可。"""
    s = _text(JS)
    for key in ('_progressMeta', '_fmtDur', '_speedMB', '_fmtMB',
                '预计剩余', '已耗时', 'dl_speed', 'speed_mb_s'):
        assert key in s, '进度数字缺少：' + key
    assert '阶段进度（按耗时估算）' in s, '安装阶段没有字节进度，不许冒充'
    assert '_progressMeta(s2.download_pct' in s, 'Whisper 也要用统一数字行'
    assert '_progressMeta(pct,' in s, '配音也要用统一数字行'


def test_failure_is_resumable_and_never_says_redo():
    """失败可恢复：明确已下部分保留 + 续传按钮 + 不会从头重下。"""
    s = _text(JS)
    assert '_tts2Failed' in s and '▶ 继续（断点续传）' in s, '失败后按钮要改成续传'
    assert '不会从头重下' in s
    assert '继续下载（续传）' in s
    assert '已下部分保留' in s


def test_whisper_dropdown_is_curated_with_recommendation():
    """选择框只列已下载；下载框只列常用缺失项，并保留推荐标注。"""
    s = _text(JS)
    h = _text(HTML)
    assert '_WSP_POPULAR' in s, '必须有常用清单，不能把后端全表甩给用户'
    assert "Object.keys(valid).map(" not in s, '下拉不许再按后端全表无脑全渲染'
    assert '清单外未下载的' in s and '不再列出' in s, '精简意图要写进注释防回退'
    for tag in ('★推荐 · 中文可用', '仅英文 · 英文片首选'):
        assert tag in s, '下拉要带推荐标注：' + tag
    assert 'wspPickHint' in h and '中文视频选 small' in h, '常驻选型提示要存在'
    assert 'id="downloadWhisperPick"' in h, '缺失模型必须有独立下载下拉'
    assert '!downloaded.includes(cur)' in s, '当前生效且已下载的清单外模型要保留'
    assert 'valid[k] && !valid[k].downloaded' in s, '下载下拉只能从未下载集合生成'


def test_cache_bump_is_paired():
    """改了 JS + CSS + HTML，缓存戳必须成对 bump，且不能留旧版本。"""
    h = _text(HTML)
    m = re.findall(r'desktop\.(?:css|js)\?v=(\d+)', h)
    assert len(m) == 2 and len(set(m)) == 1, 'css/js 缓存戳必须成对且一致'
    assert int(m[0]) >= 59, '本轮必须 bump 到 v59 或更高'


def test_desktop_shows_align_rate_and_reason():
    """v1.4.100 对齐率可见：桌面版必须显示「多少句对上了」；没有数字时必须给原因。

    以前桌面版整份 desktop.js 搜不到 align_summary —— 网页版有、产品主线没有，
    主人只能凭肉眼看成片，也就永远觉得「怎么改都不如意」。
    """
    s = _text(JS)
    h = _text(HTML)
    assert 'id="exAlign"' in h, '导出视图要有对齐率容器'
    assert '.ex-align' in _text(CSS)
    assert 'function renderAlign(' in s, '缺少对齐率渲染函数'
    assert "/api/align_detail?run=" in s, '必须读后端逐句报告，不能凭任务状态猜'
    # 出片入口必须触发（否则只有手动点开才有）
    i = s.index('function openExport(')
    assert 'renderAlign(' in s[i:i + 600], 'openExport 必须调用 renderAlign'
    # 没有数字 → 必须给一句人话原因，不许留空
    j = s.index('function renderAlign(')
    seg = s[j:j + 2600]
    assert 'd.reason' in seg, '未校验时必须显示后端给的原因'
    assert '对齐校验：' in seg, '空状态要有明确文案'
    assert "st === 'error'" in seg, '出错与跳过要有不同口气'


def test_dub_stage_is_cancellable_and_has_eta():
    """v1.4.100 ② 配音：必须能取消、必须给已用/预计剩余，且不许无条件解锁③。

    主人原话：「等了好久，进度也不知道，速度也不知道，就干等」。
    ② 是新链路，若不接统一进度框架，就等于把同一个坑又挖一遍。
    """
    s = _text(JS)
    i = s.index('async function dubAll(')
    seg = s[i:i + 4200]
    assert '预计剩余' in seg, '必须给剩余时间，不能只给 n/N'
    assert '_dubCancel' in seg, '循环必须能被取消标志打断'
    assert 'genMask' in seg and 'gmCancel' in s, '要复用带取消按钮的遮罩'
    # 解锁条件必须是「真有音频」，不能是「跑完循环」
    assert 'hasAudio' in seg and "tbCompose').disabled = !hasAudio" in seg
    assert "tbCompose').disabled = false" not in seg, '无条件解锁会合出没声音的片子'
    # 取消入口要认得出「正在配音」
    j = s.index("$('gmCancel').addEventListener")
    assert '_dubRunning' in s[j:j + 900], '取消按钮必须能中断配音循环'


def test_env_whisper_row_follows_selected_model():
    """v1.4.100 环境检查不许再写死 large-v3 / 2.9GB。

    下拉推荐 small（约500MB），环境检查却写 large-v3 与 2.9GB —— 同一屏两套说法，
    主人没法判断哪个可信。模型名与体积都必须跟着当前生效/下载中的模型走。
    """
    s = _text(JS)
    i = s.index('// ④ Whisper 台词识别')
    seg = s[i:i + 1400]
    assert '_wspSize(' in seg, '体积要按模型给'
    assert "|| 'large-v3'" not in seg, '兜底不许再写死 large-v3'
    assert '2.9GB' not in seg, '固定体积文案会与下拉推荐打架'
    assert '已就绪' in seg, '已下载不应该还写「一次下载」'
    # 体积表必须在 renderEnv 之前定义，避免 TDZ
    assert "'small': '约500MB'" in s
    assert s.index("'small': '约500MB'") < s.index('function renderEnv(')
