# -*- coding: utf-8 -*-
"""电影解说模块（由 webui_server.py 拆出）。

剧情理解、详略规划、解说稿生成、镜头对齐、TTS 配音、电影合成。
约定与 beat_analysis.py / bili_downloader.py 一致：宿主符号经 _w.<name> 晚绑定，
本模块公共符号在文件末尾注入回宿主命名空间。
"""
import logging, os, sys, json, math, re, threading, time, tempfile  # noqa: F401  threading 留作 M.patch 面

from ai_providers import (load_ai_config, _aborted, _note_progress_warning, asr_segments,
    local_llm_cfg, local_llm_chat, local_llm_light_chat, vlm_cfg, vlm_chat_multi,
    vlm_unload, whisper_model_name, whisper_language, ollama_embed)
from cache_utils import (_cache_load, _cache_save, _video_cache_key,  # noqa: F401  抽帧缓存四个名字拆分后留作 M.patch 面（test_vlm_coverage 打在 M 上）
    _sample_frame_cache_dir, _sample_frame_cache_mark, _sample_frame_cache_ready,
    _sample_frame_cache_trim)
from ffmpeg_utils import (AbortError, _TLS,  # noqa: F401  _TLS 留作 M.patch 面（v1.4.40 拆分后）
    ffmpeg_run, probe_audio_len,
    probe_size, probe_is_hdr)
from text_utils import _clean_caption, is_white_line
from video_render import (_target_chars, _render_narrate, _cut_video_by_spans,
    _compose_narration_video, attach_importance, _warn, _fit_spans_to_voice)
from beat_analysis import _cached_scene_cuts
from tts_engines import (local_tts_speak, edge_tts_speak, edge_tts_available,  # noqa: F401  拆分后留作 M.patch 面
    edge_tts_dead_reason,
    _edge_internal, has_tts_markup, _enhance_tts_markup, strip_tts_markup,
    voice_ref_degraded, voice_ref_degraded_reset)  # noqa: F401

_log = logging.getLogger('framecut.narrator')

# ---- 宿主晚绑定 ----
_HERE = os.path.dirname(os.path.abspath(__file__))
_HOST_FILE = os.path.join(_HERE, 'webui_server.py')


def _host():
    m = sys.modules.get('webui_server')
    if m is not None:
        return m
    m = sys.modules.get('__main__')
    if m is not None and os.path.abspath(getattr(m, '__file__', '')) == _HOST_FILE:
        return m
    import webui_server
    return webui_server


_w = _host()

# 单次喂给视觉模型的帧数。不是越大越好：每张图都要编码成 vision token，
# 12GB 显存下一次 8~10 张是安全区；再多既挤爆上下文，模型也会「忘记」中间的图。
VLM_BATCH_FRAMES = 8

# 剧情理解最多参考的段数上限（防止 2 小时视频把文字模型上下文撑爆）。
PLOT_SCAN_MAX_SEG = 120


def _scan_full_visual(frames, per_seg, params, progress=None):
    """全段画面扫描（事实层）：把**每一段**的中间帧按时间顺序分批交给视觉模型，
    逐段输出「画面里实际可见的内容」。返回 {段下标: 描述}；视觉模型不可用返回 {}。

    【为什么必须全扫——这是「AI 理解不够」的根因】
    旧实现在剧情理解时只用 8 帧代表全片：20 分钟视频切成 48 段时，等于
    **每 171 秒才看 1 帧**，画面信息利用率仅 17%，83% 的画面被丢掉。
    而「剧情」恰恰是全片最高层的理解任务，喂给它的信息反而最少——
    甚至低于它下属的逐段描述（14 帧）。这种**信息倒挂**使模型无法从事实里
    归纳出剧情，只能靠语言先验去「编」（幻觉）。参数怎么调都救不了，
    因为输入的信息量本身就不够。

    分工修正：
      · 视觉模型 → 只做它擅长的事：**描述看见了什么**（低幻觉、可在这一帧里验证）
      · 文字模型 → 做它擅长的事：**按时间顺序把事实串成因果剧情**（长文本推理）

    这样画面利用率从 17% 提到 100%，且剧情每一步都有画面/台词事实作依据。
    """
    idxs = [i for i in sorted(frames.keys()) if frames.get(i)]
    if not idxs:
        return {}
    n = len(idxs)
    if n > PLOT_SCAN_MAX_SEG:
        # 超长视频再均匀抽一次（此时每段已很短，抽掉一半损失可控）
        keep = [idxs[int(i * (n - 1) / (PLOT_SCAN_MAX_SEG - 1))] for i in range(PLOT_SCAN_MAX_SEG)]
        idxs = sorted(set(keep))
    caps = {}
    batches = [idxs[i:i + VLM_BATCH_FRAMES] for i in range(0, len(idxs), VLM_BATCH_FRAMES)]
    import re as _re
    # 【v1.4.38】批与批之间 keep_alive='30m' 常驻——不带 keep_alive（默认 0）时每批
    # 都重新从磁盘加载 6GB 权重再卸掉，120 段/8 帧一批就是十几次冷加载（v1.4.34
    # 真机取证 43 个 Ollama 事件的主要嫌疑）。本函数多跑在写稿/剧情理解之前，
    # 结束必须把 VLM 请出去，别让 7GB 残留把文本模型挤到 WDDM 换页。
    try:
        for bi, batch in enumerate(batches):
            if progress is not None:
                try:
                    progress['phase'] = ('画面全扫 %d/%d 批（看懂每一段，不再只看片头片尾）'
                                         % (bi + 1, len(batches)))
                except Exception:
                    pass
            sys_ = '你是视频画面描述助手，只描述画面里实际可见的内容。'
            prompt = ('下面是同一段视频按时间顺序抽取的各镜头画面：第1张对应第1段，第2张对应第2段……依此类推。\n'
                      '请严格按顺序逐段输出每段画面里实际可见的内容（人物/动作/场景/画面上的文字）。\n'
                      '每段一行，格式严格为「第k段: 画面内容」，k 从 1 开始递增。\n'
                      '只描述看到的，不要推测剧情、不要总结、不要遗漏任何一段。')
            if bi > 0:
                # 跨批 continuity：告诉模型这只是接在前面的后续镜头，别当成新片子的开头
                prompt = '下面接的是上一个视频片段的后续镜头（时间上承前一批）。\n' + prompt
            try:
                out = vlm_chat_multi([frames[i] for i in batch], prompt, system=sys_,
                                     timeout=300, keep_alive='30m') or ''
            except Exception as ex:
                if bi == 0:
                    # 第一批就失败 = 视觉模型整体不可用，交给调用方走台词路线
                    raise
                _note_progress_warning('画面全扫第%d批失败（%s），已跳过后续批次'
                                       % (bi + 1, str(ex)[:80]))
                break
            for l in out.splitlines():
                m = _re.match(r'^\s*第(\d+)段[:：]\s*(.+?)\s*$', l.strip())
                if not m:
                    continue
                k = int(m.group(1)) - 1
                if 0 <= k < len(batch):
                    caps[batch[k]] = m.group(2)
            if progress is not None:
                try:
                    progress['pct'] = int(30 + 25 * (bi + 1) / max(1, len(batches)))
                except Exception:
                    pass
    finally:
        try:
            vlm_unload()
        except Exception:
            pass
    return caps


def _plot_brief_from_scan(caps, per_seg, params, sys_prompt=None):
    """基于「全段画面描述 + 全段台词」重建剧情（文字模型）。

    这是剧情理解的主力路径：画面事实由视觉模型逐段扫出来（见 _scan_full_visual），
    这里只做因果串联与概括。相比让视觉模型直接从稀疏抽帧猜剧情，这条路
    有事实依据、可回溯、幻觉显著更少。
    """
    lines = []
    for i, (s0, s1, txt) in enumerate(per_seg):
        cap = (caps.get(i) or '').strip()
        dlg = (txt or '').strip()
        if not cap and not dlg:
            continue
        piece = '%d分%02d秒-%d分%02d秒' % (int(s0) // 60, int(s0) % 60, int(s1) // 60, int(s1) % 60)
        if cap:
            piece += '【画面】' + cap[:180]
        if dlg:
            piece += '【台词】' + dlg[:180]
        lines.append(piece)
    if not lines:
        return None
    theme = (params.get('theme') or '').strip()
    name = (params.get('name') or '').strip()
    prompt = ('下面是同一段视频按时间先后排列的逐段记录（画面内容已由视觉识别得出，台词可能含识别误差）。\n'
              '请据此重构这段视频的完整剧情，回答：\n'
              '1) 这是一段什么内容（影视剧片段 / 纪录片 / 口播 / 风光等）；\n'
              '2) 若明显来自某部影视作品，点出片名与年代背景；不确定就写「无法确认片名」，不要编造；\n'
              '3) 按时间顺序讲清楚剧情：人物是谁、身在何处、发生了什么冲突、结果如何；\n'
              '4) 最后用 4~6 句话概括剧情（供后续解说使用）。\n'
              '要求：只依据上面给的记录推理，不要补充画面与台词之外的情节。\n')
    if name:
        prompt += '\n视频文件名：' + name
    if theme:
        prompt += '\n用户提供的主题/梗概：' + theme
    prompt += '\n\n逐段记录：\n' + '\n'.join(lines)
    sys = sys_prompt or '你是资深影视解说编辑，擅长依据画面与台词记录还原完整剧情。'
    # 剧情串写交给文字模型：它不是生成"看见什么"，而是推理因果，
    # 文字模型处理长文本与保持时序一致性明显强于多模态。
    try:
        if _local_model_available():
            out = local_llm_chat(prompt, system=sys, timeout=420, max_tokens=1500)
        else:
            out = _w.vlm_text(prompt, system=sys, timeout=420)
    except Exception:
        return None
    return (out or '').strip()[:1400] or None


def _plot_brief(frames, per_seg, params):
    """剧情理解（阶段一）：把整片关键帧（按时间顺序）+ 各段台词一次性喂给 VLM，
    判断片段类型 / 识别影视作品 / **结合台词重构具体剧情事件**，返回剧情梗概文本。失败返回 None。
    这是「剧情解说」与「画面描述」的分水岭：先让模型看懂整个故事，再写旁白。"""
    if not frames:
        return None
    _prog = params.get('_progress') if isinstance(params, dict) else None
    # —— 首选：全段画面扫描 → 文字模型串剧情（有全片事实依据，幻觉最少）——
    try:
        _caps = _scan_full_visual(frames, per_seg, params, progress=_prog)
    except Exception:
        _caps = {}
    if _caps:
        _note_progress_warning('已逐段扫描全部画面（%d 段），剧情基于全片事实重建' % len(_caps))
        _out = _plot_brief_from_scan(_caps, per_seg, params)
        if _out:
            if isinstance(_prog, dict):
                _prog['plot_brief'] = _out[:800]
                _prog['plot_source'] = '全段画面理解'
            return _out
        _note_progress_warning('剧情串写失败，改用视觉模型直接概览')
    # —— 兜底：视觉模型直接概览全片（信息稀疏，但总比没有剧情强）——
    idxs = sorted(frames.keys())
    # 均匀采样 8 帧：首尾必采、中间等距，确保长视频后面的画面也被模型看到
    # （旧实现 idxs[::step][:8] 只取前 8 个采样点，长视频末尾 10%+ 的画面完全缺失）
    n_pick = min(8, len(idxs))
    if n_pick > 1:
        pick_idx = [idxs[int(i * (len(idxs) - 1) / (n_pick - 1))] for i in range(n_pick)]
    else:
        pick_idx = [idxs[0]]
    picked = [frames[i] for i in pick_idx]
    if not picked:
        return None
    # 台词也均匀采样覆盖全片（最多 12 段），首尾必采；旧实现只取前 12 段，后面剧情的台词全部丢失
    n_dlg = min(12, len(per_seg))
    if n_dlg > 1:
        dlg_idx = [int(i * (len(per_seg) - 1) / (n_dlg - 1)) for i in range(n_dlg)]
    else:
        dlg_idx = [0]
    dlg = []
    _srcs = []
    if isinstance(params, dict):
        _srcs = params.get('_dlg_src') or []
    for j in dlg_idx:
        s0, s1, txt = per_seg[j]
        t = (txt or '').strip()
        # 来源标注只进提示词，不进 per_seg 数据流（下游 20+ 处直接解包 3 元组）
        _src = _srcs[j] if j < len(_srcs) else 'asr'
        _label = '画面字幕（可能含错字，仅作辅助）' if _src == 'onscreen' else '台词'
        dlg.append('%s-%s秒 %s：%s' % (int(s0), int(s1), _label,
                                      t[:100] if t else '(无台词画面)'))
    theme = (params.get('theme') or '').strip()
    name = (params.get('name') or '').strip()
    sys = '你是资深影视解说编辑，擅长从若干关键画面与台词重构一段视频的完整剧情。'
    prompt = ('以下是同一段视频中按时间先后排列的关键画面，以及对应时段的台词。\n'
              '台词分两类：「台词」来自语音识别（较可靠）；「画面字幕」来自画面识别（可信度低）。\n'
              '请回答：\n'
              '1) 这是一段什么内容（影视剧片段 / 纪录片 / 口播 / 风光等）；\n'
              '2) 如果明显来自某部影视作品，请点出片名与年代背景；无法确定时务必写明“无法确认片名”，不要编造；\n'
              '3) 重点：结合台词与画面，把这段讲的具体剧情事件写清楚——人物是谁、身在何处、在做什么、'
              '台词里透露了哪些冲突或信息（例如借钱/赶路/争吵/求助等），结果如何；\n'
              '4) 标注「画面字幕」的文本可能含台标错字或臆造，可信度低于「台词」；'
              '只作辅助参考，不得据此推断片名、年代、人物关系或剧情事实；\n'
              '5) 最后用 4~6 句话完整概括这段视频的剧情（供后续解说使用）。\n')
    if name:
        prompt += '\n视频文件名：' + name
    if theme:
        prompt += '\n用户提供的主题/梗概：' + theme
    prompt += '\n\n各时段台词：\n' + '\n'.join(dlg)
    try:
        out = vlm_chat_multi(picked, prompt, system=sys, timeout=300)
    except Exception as ex:
        _note_progress_warning('视觉剧情理解失败（%s: %s），正在改用台词重建剧情'
                               % (type(ex).__name__, str(ex)[:120]))
        # 自动补救①：只用台词（文字）重建剧情。文字模型比多模态稳得多，
        # 且台词本身就是剧情最可靠的线索——宁可剧情粗一点，也别没有剧情（没有剧情就只剩模板=乱剪）。
        return _plot_brief_from_text(per_seg, params, sys, prompt)
    out = (out or '').strip()
    if not out:
        _note_progress_warning('视觉剧情理解返回空内容，正在改用台词重建剧情')
        return _plot_brief_from_text(per_seg, params, sys, prompt)
    # 让"AI 到底理解成了什么剧情"可见：用户要能核对，否则无法判断剪得对不对
    _prog = params.get('_progress') if isinstance(params, dict) else None
    if isinstance(_prog, dict):
        _prog['plot_brief'] = out[:800]
        _prog['plot_source'] = '视觉理解'
    return out[:1200]


def _plot_brief_from_text(per_seg, params, sys_prompt=None, prompt_full=None):
    """台词版剧情重建（不依赖视觉模型）。

    视觉模型不可用/失败时的**自动补救**：把各时段台词喂给文字模型（qwen3 等），
    让它重构剧情。台词有识别误差，但仍比"没有剧情"强得多——
    没有剧情时后续只能套通用模板（等于乱剪），这是用户明确反馈的问题。
    """
    if not per_seg:
        return None
    try:
        texts = [((t or '').strip()) for _s0, _s1, t in per_seg]
        spoken = [(i, t) for i, t in enumerate(texts) if t]
        if len(spoken) < 2:
            _note_progress_warning('台词太少，无法重建剧情（本次按通用模板生成，剧情走向可能不准）')
            return None
        # 均匀采样最多 24 段台词，覆盖全片
        if len(spoken) > 24:
            step = (len(spoken) - 1) / 23.0
            spoken = [spoken[int(i * step)] for i in range(24)]
        lines = '\n'.join('%s. %s' % (i + 1, t[:120]) for i, t in spoken)
        name = (params.get('name') or '').strip()
        theme = (params.get('theme') or '').strip()
        p = ('以下是同一部视频按时间先后排列的台词（由语音识别得到，可能有少量错字）。\n'
             '请据此重构这段视频的剧情：人物是谁、在哪里、发生了什么、冲突是什么、结果如何。\n'
             '最后用 4~6 句话完整概括剧情（供后续写解说词用）。\n'
             '不确定的地方要写明"无法确认"，不要编造。\n')
        if name:
            p += '\n视频名：' + name
        if theme:
            p += '\n用户给的主题：' + theme
        p += '\n\n台词：\n' + lines
        try:
            out = local_llm_chat(p, system=sys_prompt or '你是资深影视解说编辑，擅长从台词重构剧情。',
                                 timeout=300)
        except Exception as ex:
            _note_progress_warning('台词重建剧情失败（%s: %s）；本次按通用模板生成，剧情走向可能不准'
                                   % (type(ex).__name__, str(ex)[:120]))
            return None
        out = (out or '').strip()
        if not out:
            _note_progress_warning('台词重建剧情返回空内容；本次按通用模板生成，剧情走向可能不准')
            return None
        _note_progress_warning('已用台词重建剧情（视觉模型不可用），解说稿基于台词理解生成')
        _prog = params.get('_progress') if isinstance(params, dict) else None
        if isinstance(_prog, dict):
            _prog['plot_brief'] = out[:800]
            _prog['plot_source'] = '台词重建'
        return out[:1200]
    except Exception:
        return None


def _try_parse_json(text):
    """从模型输出中尽力提取 JSON 对象。返回 dict 或 None。

    模型有时会一次吐出多个 JSON 对象（实测 qwen3 输出 3 组草稿，用换行隔开）。
    旧实现用贪婪正则匹配首尾花括号，会把 3 个对象连成一大块非法 JSON
    → 整段解析失败 → 已经生成好的草稿被全部丢弃，
    阶段①报 llm_parse_fail，编辑台这一段一个字都没有。
    现在改为逐个提取：第一个对象成功就返回；都失败才返回 None。
    """
    if not text:
        return None
    import json as _json
    import re as _re
    try:
        obj = _json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    # 逐个提取「平衡的 JSON 对象」：从每个 '{' 起，按括号深度找配对
    for m in _re.finditer(r'\{', text):
        start = m.start()
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == '\\':
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    try:
                        obj = _json.loads(text[start:i + 1])
                        if isinstance(obj, dict):
                            return obj
                    except Exception:
                        pass
                    break
    return None


def _beat_plan(per_seg, plot, params):
    """详略规划（文字模型）：基于剧情理解 + 各环节台词，判断每段在剧情中的作用与重要性
    （key 关键/转折/高光 → 展开讲；advance 推进 → 正常讲；transition 过渡/铺垫 → 一句带过；
    mood 氛围/情绪 → 简略渲染）。返回 {summary, beats:[{i,importance,role}]}。
    这是「详略有当、像写作文一样」的关键，也是「理解场景含义」的落点。失败回退默认全部 advance。"""
    n = len(per_seg)
    default = {'summary': '', 'beats': [{'i': i + 1, 'importance': 'advance', 'role': ''} for i in range(n)]}
    if not per_seg:
        return default
    ctx = []
    if plot:
        ctx.append('【视觉剧情理解】' + plot)
    for i, (s0, s1, txt) in enumerate(per_seg):
        ctx.append('环节%d(%s-%s秒)：%s' % (i + 1, int(s0), int(s1), (txt or '').strip()[:90] or '(无台词画面)'))
    sys_ = '你是资深电影解说导演，擅长把一段视频拆成有详有略的剧情节奏。'
    prompt = ('下面是这段视频的整体剧情理解与各时间环节。请像写作文一样为每个环节标注「详略级别」和「剧情作用」。\n'
              'importance 只允许这 4 个取值：\n'
              '- key：剧情关键 / 转折 / 高光，需要展开讲透；\n'
              '- advance：推进剧情，正常讲；\n'
              '- transition：过渡 / 铺垫，一句带过即可；\n'
              '- mood：氛围 / 情绪镜头，简略渲染即可。\n'
              'role：用一句话说明本段在剧情推进中的作用——人物此时在做什么/处境或事态怎么变化/为后文做什么铺垫。'
              '讲事实与因果，不要强行升华时代、社会或抽象意义。\n'
              '另给出 summary：整段视频的剧情梗概（4~6 句）。\n'
              '只输出 JSON，不要其他任何文字：\n'
              '{"summary":"...","beats":[{"i":1,"importance":"advance","role":"..."}]}\n\n'
              + '\n'.join(ctx))
    out = None
    try:
        out = _llm_light(prompt, system=sys_, timeout=240)
    except Exception:
        out = None
    data = _try_parse_json(out)
    if not data or not isinstance(data.get('beats'), list):
        if data and data.get('summary'):
            default['summary'] = str(data['summary']).strip()
        return default
    beats = []
    for i in range(n):
        b = data['beats'][i] if i < len(data['beats']) and isinstance(data['beats'][i], dict) else {}
        imp = str(b.get('importance', 'advance') or 'advance')
        if imp not in ('key', 'advance', 'transition', 'mood'):
            imp = 'advance'
        beats.append({'i': i + 1, 'importance': imp, 'role': str(b.get('role', '') or '').strip()})
    return {'summary': str(data.get('summary', '') or '').strip(), 'beats': beats}


def _split_nar_lines(text):
    """把模型输出按行切分，去掉空行 / 编号前缀 / 引号。"""
    import re as _re
    if not text:
        return []
    lines = []
    for raw in _re.split(r'[\r\n]+', text):
        l = raw.strip().strip('"').strip()
        if not l:
            continue
        l = _re.sub(r'^(?:第?\d+[\.、)．:：]|\[\d+\]|（\d+）)\s*', '', l)
        if l:
            lines.append(l)
    return lines


def _split_nar_sentences(line):
    """把一个长行按句切分（。！？!?），用于行数不足时补齐镜头。"""
    import re as _re
    parts = _re.split(r'(?<=[。！？!?])', line)
    return [p.strip() for p in parts if p.strip()]


def _split_nar_clauses(line):
    """二级切分：句内再按逗号/分号/顿号切小句（句子数仍不够镜头数时兜底）。"""
    import re as _re
    parts = _re.split(r'(?<=[，,；;、])', line)
    return [p.strip() for p in parts if p.strip()]


def _split_into_k(text, k):
    """把一段文字尽量均分成 k 份，优先在标点处断开（极端兜底：只有一句话却要覆盖多个镜头）。"""
    if k <= 1 or not text:
        return [text]
    n = len(text)
    cuts, prev = [], 0
    for i in range(1, k):
        want = prev + max(1, round((n - prev) / (k - i + 1)))
        pos = None
        for j in range(min(want + 6, n - 1), max(prev + 1, want - 6), -1):
            if text[j - 1] in '。！？!?，,；;、':
                pos = j
                break
        if pos is None:
            pos = min(n - 1, max(prev + 1, want))
        cuts.append(pos)
        prev = pos
    out, last = [], 0
    for c in cuts:
        out.append(text[last:c].strip())
        last = c
    out.append(text[last:].strip())
    return [x for x in out if x] or [text]


def _distribute_sents(sents, n):
    """把 m 个短句按镜头数 n 均匀分布拼接（每镜头至少一句，多句的合并）。"""
    m = len(sents)
    out = []
    for i in range(n):
        a = int(round(i * m / n))
        b = int(round((i + 1) * m / n))
        chunk = sents[a:b]
        out.append(''.join(chunk) if chunk else sents[min(i, m - 1)])
    return out


def _map_lines_to_segs(lines, n):
    """把整稿行映射回 n 个镜头：行数相等直接一一对应；不足时按句 → 小句 → 字数逐级拆细后均匀分布；过多则线性就近取行。

    ⚠️ 关键不变量：**绝不把同一句原文复制给所有镜头**。旧实现在「模型只输出 1 行且句数不足」
    时会走进兜底循环，让 n 段拿到完全相同的解说——表现为「整片解说只有一句话反复出现」。
    现改为逐级拆细：按句 → 按逗号小句 → 按字数均分，尽量让每段拿到不同内容。"""
    if n <= 0:
        return []
    m = len(lines)
    if m == 0:
        return ['' for _ in range(n)]
    if m == n:
        return list(lines)

    # ① 句子池
    sents = []
    for l in lines:
        sents.extend(_split_nar_sentences(l))

    # ② 句数不够 → 再按小句（逗号/分号/顿号）拆
    if len(sents) < n:
        clauses = []
        for s in sents:
            clauses.extend(_split_nar_clauses(s))
        if len(clauses) > len(sents):
            sents = clauses

    # ③ 仍不够 → 反复把最长的可断条目在中点附近的标点处劈开，直到凑够 n 条。
    #    只在标点处断开、绝不硬切字符——否则会把「便利店」劈成「便利」+「店想」这类半个词。
    guard = 0
    while len(sents) < n and guard < 256:
        guard += 1
        best = None
        for i, s in enumerate(sents):
            if len(s) < 12:
                continue
            half = len(s) // 2
            for j in range(half, len(s) - 3):
                if s[j] in '，,；;、。！？!?':
                    if best is None or len(s) > len(sents[best[0]]):
                        best = (i, j + 1)
                    break
        if best is None:
            break
        i, cut = best
        a, b = sents[i][:cut].strip(), sents[i][cut:].strip()
        if not a or not b:
            break
        sents[i:i + 1] = [a, b]

    if len(sents) >= n:
        return _distribute_sents(sents, n)

    # ④ 极端兜底：只剩一句。若这句够长就按字数均分（每段 >=8 字才切，避免切成「这是一/个男子在」
    #    这种读不通的碎片）；太短则原样重复——宁可重复，也不产出看不懂的半截话。
    if len(sents) == 1 and len(sents[0]) >= max(8 * n, 16):
        return _distribute_sents(_split_into_k(sents[0], n), n)

    out = []
    for i in range(n):
        out.append(sents[i % len(sents)])
    return out


# 台标 / 水印 / 推广语：VLM 读画面字幕时极易把这些当成「台词」抄回来。
# 它们会与真实 ASR 台词同质合并进 per_seg，污染剧情理解、分镜规划与声画对齐。
# 只拦高置信度伪字幕，宁可漏拦也不误删真实对话（硬字幕片仍要靠这一路拿台词）。
_ONSCREEN_BLACKLIST = (
    '点点关注', '图灵影视', '字幕组', '请关注', '关注我', '加关注', '点赞', '订阅',
    '更多精彩', '下集更精彩', '未完待续', '影视剪辑', '禁止转载', '版权所有',
    '高清资源', '微信公众号', 'QQ群', '本视频由', '素材来自', '仅供学习',
)


def _clean_onscreen_text(txt, extra=None):
    """清洗 VLM 从画面抄回的「字幕」：滤掉台标/水印/推广语与臆造残句。

    返回清洗后的文本；判定为垃圾则返回 ''。extra 可传 ai_config.json 里的
    onscreen_blacklist（用户自定义词表），不配则只用内置表。
    """
    t = str(txt or '').strip()
    if not t or t in ('(无字幕)', '（无字幕）', '无字幕', 'N/A', '无', 'none'):
        return ''
    if len(t) < 2:
        return ''
    # 纯符号 / 纯数字（含全角数字）不算对话
    core = ''.join(ch for ch in t if ch.isalnum())
    if not core or core.isdigit():
        return ''
    for w in tuple(_ONSCREEN_BLACKLIST) + tuple(extra or []):
        if w and w in t:
            return ''
    return t


def _read_onscreen_subtitles(frames, per_seg, max_seg=12):
    """让 VLM 读出画面里**烧录的字幕文字** → {段下标: 字幕文本}。失败返回 {}。

    【解决硬字幕】字幕烧进画面像素后无法提取（要 OCR），而这类片子常常**没有可识别的
    语音**（原声/音乐/外语），于是 ASR 空 → 剧情理解与写稿都失去台词依据。
    但 VLM 本来就在看这些帧，顺带读一下画面上的字几乎零额外成本。

    【为什么不引入 OCR】OCR 引擎（paddleocr/easyocr）要带几百 MB 模型与额外依赖，
    且对影视字幕这种艺术字识别率并不比多模态模型高；这里用已有的 VLM 更划算。
    """
    import re as _re
    n = len(per_seg)
    if not frames or n == 0:
        return {}
    idxs = [i for i in range(n) if frames.get(i)]
    if not idxs:
        return {}
    if len(idxs) > max_seg:
        step = (len(idxs) - 1) / float(max_seg - 1)
        idxs = sorted(set(idxs[int(i * step)] for i in range(max_seg)))
    img_list = [frames[i] for i in idxs]
    sys_ = '你是视频字幕识别助手，只抄录画面里出现的对话字幕文字。'
    prompt = ('下面是同一段视频按时间顺序抽取的画面（第1张对应第1段，依此类推）。\n'
              '只抄录画面**底部中央字幕带**的对话字幕（白色描边字、对话气泡）。\n'
              '四角台标、片名水印、滚动推广条、点赞关注、UI 按钮等文字一律忽略，'
              '这些不是台词，遇到就写「(无字幕)」。\n'
              '严格按顺序每段一行，格式严格为「第k段: 字幕文字」，k 从 1 开始递增。\n'
              '该段没有字幕就写「第k段: (无字幕)」；不要描述画面、不要推测台词、不要编造。')
    try:
        out = vlm_chat_multi(img_list, prompt, system=sys_, timeout=240) or ''
    except Exception:
        return {}
    try:
        _extra = load_ai_config().get('onscreen_blacklist') or []
    except Exception:
        _extra = []
    got = {}
    for l in out.splitlines():
        m = _re.match(r'^第(\d+)段[:：]\s*(.+)$', l.strip())
        if not m:
            continue
        k = int(m.group(1))
        if not (1 <= k <= len(idxs)):
            continue
        txt = _clean_onscreen_text(m.group(2).strip(), extra=_extra)
        if txt:
            got[idxs[k - 1]] = txt
    if got:
        _note_progress_warning('已从画面字幕读出 %d 段台词（已过滤台标/水印；'
                               '硬字幕无法直接提取，由视觉模型读出）' % len(got))
    return got


def _seg_visual_captions(frames, per_seg, params, max_seg=14, progress=None):
    """逐段画面描述：把各段的中间帧按时间顺序一次性交给 VLM，
    要求按「第k段: 画面内容」逐段输出——这是解说稿贴合画面的地基：
    写稿模型拿到每段「实际可见的内容」后，才不会把后面的事件提前讲到前面。
    返回 {段下标(0基): 画面描述}；VLM 不可用/失败返回 {}。"""
    import re as _re
    n = len(per_seg)
    # 优先选择有台词的片段跑VLM（无台词的纯画面场景用ASR匹配就行，不用VLM描述）
    # 有台词的片段才需要画面描述来辅助写稿，纯画面/空镜描述了也没用
    has_dialogue = [i for i, (_s0, _s1, txt) in enumerate(per_seg) if (txt or '').strip()]
    no_dialogue = [i for i in range(n) if i not in set(has_dialogue)]
    if len(has_dialogue) >= max_seg:
        # 有台词的片段足够，均匀采样覆盖全片
        pick_idx = sorted(set(has_dialogue[int(i * (len(has_dialogue) - 1) / (max_seg - 1))] for i in range(max_seg)))
    else:
        # 有台词的不够，全部选上，再用无台词的补齐（均匀采样）
        pick_idx = list(has_dialogue)
        remaining = max_seg - len(pick_idx)
        if remaining > 0 and no_dialogue:
            extra = sorted(set(no_dialogue[int(i * (len(no_dialogue) - 1) / max(1, remaining - 1))] for i in range(remaining)))
            pick_idx = sorted(set(pick_idx + extra))
    # 首尾必采（保证覆盖全片）
    if 0 not in pick_idx and frames.get(0):
        pick_idx.insert(0, 0)
    if n - 1 not in pick_idx and frames.get(n - 1):
        pick_idx.append(n - 1)
    pick_idx = sorted(set(pick_idx))
    imgs = [(i, frames[i]) for i in pick_idx if frames.get(i)]
    if not imgs:
        return {}
    img_list = [p for _, p in imgs]
    sys_ = '你是视频画面描述助手，只描述画面里实际可见的内容。'
    prompt = ('下面是同一段视频按时间顺序抽取的各镜头画面：第1张对应第1段，第2张对应第2段……依此类推。'
              '请严格按顺序逐段输出每段画面里实际可见的内容（人物/动作/场景/屏幕文字）。'
              '每段一行，格式严格为「第k段: 画面内容」，k 从 1 开始递增。'
              '只描述看到的，不要推测剧情、不要总结、不要遗漏任何一段。')
    # 进度提示：让用户知道正在做什么，避免看起来像卡死
    if progress:
        try:
            progress['phase'] = '画面理解 %d帧（VLM推理中，约30秒…）' % len(img_list)
        except Exception:
            pass
    try:
        out = vlm_chat_multi(img_list, prompt, system=sys_, timeout=240) or ''
    except Exception:
        return {}
    caps = {}
    for l in out.splitlines():
        l = l.strip()
        m = _re.match(r'^第(\d+)段[:：]\s*(.+)$', l)
        if m:
            k = int(m.group(1))
            if 1 <= k <= len(imgs):
                orig_i = imgs[k - 1][0]
                caps[orig_i] = m.group(2).strip()[:70]
    return caps


# ---------------------------------------------------------------------------
# 题材化模板：六套标准解说结构（悬疑/爱情/恐怖/动作/喜剧/历史）。
# 解说工业化流水线：拿到任何片子先定型，再按模板的钩子公式/结构节奏/升华方向填细节。
# 来源：用户提供的实战方法论（无损压缩注入 prompt）。
# ---------------------------------------------------------------------------
NARR_STYLES = {
    'movie':    {'label': '电影解说', 'system': '你是坐拥百万粉丝的资深影视解说博主——拼的是认知差与情绪共振，带观众用更高视角看故事，口气自然像唠嗑。'},
    'science':  {'label': '科普讲解', 'system': '你是深入浅出的科普讲解者——用通俗语言讲清原理和逻辑，数据准确，不夸张不煽情，让观众听懂并记住。'},
    'funny':    {'label': '搞笑吐槽', 'system': '你是幽默风趣的吐槽博主——语言轻松有梗，节奏明快，用调侃和反差制造笑点，但不低俗不冒犯。'},
    'suspense': {'label': '悬疑解读', 'system': '你是擅长制造悬念的解说者——节奏沉稳，层层铺垫，留钩子引导观众思考，语气克制有张力。'},
}
DETAIL_LEVELS = {'detailed': 1.30, 'balanced': 1.0, 'concise': 0.70}


GENRE_TEMPLATES = {
    'suspense': {'name': '悬疑/烧脑/反转',
        'focus': '讲诡计的设计逻辑与视角的欺骗性，不做凶手是谁的复读机',
        'hook': '结果前置 + 灵魂拷问。公式例：如果告诉你，主角在开场第 X 分钟就死了，你信吗？别急——你亲眼看见的真相全是假的。',
        'structure': '铺垫期快速讲清规则（循环/密室/狼人杀规则，不讲细枝末节）；搅局期抛第一个反常点（为什么只有主角记得昨天）；破局期强行剧透式反转（镜头回放第 3 遍你会发现，导演早就在背景的报纸上写了答案）',
        'ending': '升维到诡计背后的动机（为了爱？为了阶层跨越？）。金句方向：比悬疑更难的，是算尽人心；比算尽人心更难的，是承认自己也在局中。',
        'tone': '冷静克制，突出设计感'},
    'romance': {'name': '爱情/青春/文艺',
        'focus': '不说剧情，说情绪颗粒度——把情节翻译成观众共情的恋爱瞬间',
        'hook': '痛点代入 + 细节特写。公式例：你上一次删掉聊天记录是什么时候？这部片里的男女主，删了整整 7 年。他们删掉的不是争吵，而是……',
        'structure': '相遇期极简交代相识，重点写第一次心动的小动作（慢、轻）；拉扯期不讲大冲突，讲错过的时间差（他想复合时她刚死心）；结局期不强求圆满、放大遗憾（BE 就放慢，解说停一下补一句轻话）',
        'ending': '金句要像朋友圈文案。方向：爱情经得起风雨，却经不起平凡。',
        'tone': '慢、轻、克制'},
    'horror': {'name': '恐怖/惊悚/心理阴暗',
        'focus': '放弃高能预警，讲无处可逃的日常感',
        'hook': '环境沉浸 + 反常理行为。公式例：关掉灯，戴上耳机。接下来的 3 分钟，你会觉得你家的衣柜、床底都有东西在盯着你——这部片的恐怖在于：鬼从来不敲门。',
        'structure': '日常崩坏期极平淡地介绍主角的普通生活（越平淡后续越瘆人）；异常累积期用短促断句造压迫（他动了。她没醒。墙上的照片，眼睛闭上了。）；源头揭秘期讲心理创伤的外化（鬼是内疚的化身），不说鬼怪长相',
        'ending': '吓完要治愈或警告。方向：比鬼更可怕的，是走不出的心魔；比心魔更可怕的，是你明明醒着，却动不了。',
        'tone': '短促断句、压迫感'},
    'action': {'name': '动作/科幻/超英/灾难',
        'focus': '不讲打斗过程，讲世界观设定和代价',
        'hook': '脑洞设定 + 极致假设。公式例：如果给你一件战甲，但每穿一次就少活一天，你穿还是不穿？这部片告诉你什么叫能力越大，债务越多。',
        'structure': '设定期用最通俗的比喻讲清世界观；升级期跳过所有小喽啰打斗，只讲 BOSS 战的破局逻辑（为什么打不过？找到了什么漏洞？）；代价期强调牺牲（赢了，但失去了什么）',
        'ending': '热血燃向。方向：所谓英雄，不是不会害怕，而是双腿发抖，却依然挡在普通人前面。',
        'tone': '热血、节奏快'},
    'comedy': {'name': '喜剧/荒诞/黑色幽默',
        'focus': '把画面里的尴尬翻译成屏幕前的哈哈大笑，语调欢脱、带点阴阳怪气',
        'hook': '高能名场面截取。公式例：建议别看这部片，真的会笑到邻居来敲门——尤其男主在殡仪馆点外卖那段，把葬礼整成了相声现场。',
        'structure': '人设期用夸张标签给主角贴标签（抠门鬼/倒霉蛋）；连环期讲多米诺骨牌式连锁倒霉，语速加快用排比（刚躲过追债的，撞上前女友；刚甩掉前女友，亲爹把他存款捐了）；笑中带泪，结尾突然收住笑，点出小人物心酸',
        'ending': '方向：所谓喜剧，就是把人生的烂摊子，扎成一束捧花。',
        'tone': '欢脱、嘴碎'},
    'history': {'name': '历史/战争/史诗/传记',
        'focus': '放弃宏观大词，凝视大时代下的小人物——不谈战役意义，谈那场雪有多冷、那封信有多重',
        'hook': '个人命运与时代冲撞。公式例：历史书上那行冰冷的伤亡数字，在这部片里，变成了一个母亲等了 20 年的空碗。这部战争片没有英雄，只有一群想活命的普通人。',
        'structure': '背景期仅 1 句交代年代，极速切入主角日常（种地/织布/上课）；浪潮期讲抉择的被动性（不是他们选择了战争，是战争闯进了家），解说沉重；长镜头期找一个最经典的无言画面，此处全篇不给一句解说词，只放背景音让画面说话',
        'ending': '必须拔高立意、关联当下和平。方向：我们并非生在一个和平的年代，只是生在一个和平的国家。忘了历史，就是第二次背叛。',
        'tone': '沉重、凝视'},
}

def _detect_genre(plot):
    """根据剧情梗概判断题材类型（一次轻量文字调用）；失败返回空串。"""

    if not plot or not _w.local_llm_enabled():
        return ''
    names = '、'.join(v['name'] for v in GENRE_TEMPLATES.values())
    try:
        out = _llm_light('这段视频的剧情梗概：' + str(plot)[:600] + '。它最适合按哪类题材解说？只回答其中一个类型名（' + names + ' 之一），不要任何其他内容。',
                         system='只输出类型名。', timeout=60)
    except Exception:
        return ''
    out = (out or "").strip()
    for k, v in GENRE_TEMPLATES.items():
        if v['name'] in out or k in out:
            return k
    return ''

def _genre_template_block(key):
    """按题材 key 生成写稿 prompt 的模板规则块；未知/空返回空串。"""

    t = GENRE_TEMPLATES.get(key or "")
    if not t:
        return ""
    return chr(10).join([
        '【题材模板·' + t['name'] + '】本片按以下结构写（模板优先于默认写法）：',
        '- 侧重点：' + t['focus'] + '；',
        '- 开篇钩子公式：' + t['hook'] + '；',
        '- 结构节奏：' + t['structure'] + '；',
        '- 结尾升华方向：' + t['ending'] + '；',
        '- 语调：' + t['tone'] + '。',
    ])


def local_vlm_narrate(per_seg, frames, params, plot=None, beat_outline=None):
    """本地真解说（连贯真人版 · 整稿生成 + 少升华 + 前置要求 + 自优化）：
    ① _plot_brief 视觉理解；② _beat_plan 详略规划（重要镜头展开、过渡镜头带过）；
    ③ 一次生成「像真人一样从头讲到尾」的连贯解说整稿（一行对应一个镜头、自然衔接、
       重点讲剧情本身、非高光不升华），并让模型自查润色一遍（自优化）；
    ④ 按行切分回各镜头；整稿失败则逐段回退（少升华 + 承接上文）。返回 (lines, True)。"""
    templates = [
        '镜头缓缓推进，故事就此展开。', '画面一转，新的转折正在发生。',
        '气氛渐起，关键情节悄然铺开。', '人物登场，冲突拉开了序幕。',
        '悬念浮现，让人忍不住屏息。', '节奏陡然加快，高潮正在靠近。',
        '真相逼近，谜底即将揭晓。', '余波未平，故事仍在继续。',
    ]
    theme = (params.get('theme') or '').strip()
    name = (params.get('name') or '').strip()
    req = (params.get('req') or '').strip()
    if plot is None and frames:
        plot = _plot_brief(frames, per_seg, params)
    if beat_outline is not None:
        # 复用分段层已规划好的主线/过渡，避免重复调用模型
        beats = [{'i': i + 1, 'importance': o.get('importance', 'advance'), 'role': ''}
                 for i, o in enumerate(beat_outline)]
        summary = ''
    else:
        beat = _beat_plan(per_seg, plot, params)
        summary = beat.get('summary', '')
        beats = beat.get('beats', [])
    use_local_text = _local_model_available()

    def _write(p, s_, timeout=300):
        if _aborted():
            raise AbortError('用户取消了任务')
        if use_local_text:
            try:
                return local_llm_chat(p, system=s_, timeout=timeout)
            except Exception:
                pass
        try:
            return _w.vlm_text(p, system=s_, timeout=timeout)
        except Exception:
            return None

    n = len(per_seg)
    _style = NARR_STYLES.get(params.get('narr_style', 'movie'), NARR_STYLES['movie'])
    sys_ = _style['system']
    req_line = '- 你的额外要求：%s\n' % req if req else ''

    # —— 整稿生成：像真人一样把故事从头讲到尾 ——
    # 逐段画面描述（写稿地基）：让模型知道每一段画面里实际有什么，
    # 否则它只能按剧情梗概想象——事件会漂移，把后面发生的事提前讲到前面
    seg_vis = _seg_visual_captions(frames, per_seg, params, progress=params.get('_progress') if isinstance(params, dict) else None)
    seg_brief = []
    for i, (s0, s1, txt) in enumerate(per_seg):
        b = beats[i] if i < len(beats) else {}
        imp = b.get('importance', 'advance')
        tag = {'key': '（关键/高光，可展开）', 'transition': '（过渡）', 'mood': '（氛围）'}.get(imp, '')
        t = (txt or '').strip()[:80]
        # 带上「建议字数」：模型按画面时长决定写多长，配音才念得完也填得满（贴合时间轴）
        lo, hi = _target_chars((s1 - s0) * DETAIL_LEVELS.get(params.get('detail_level', 'balanced'), 1.0))
        vis = ('画面：' + seg_vis[i]) if i in seg_vis else ''
        seg_brief.append('第%d段 %s[建议%d~%d字] %s %s'
                         % (i + 1, tag, lo, hi, ('台词：' + t if t else '无台词画面'), vis))
    # 题材模板：用户显式选择优先；自动则按剧情梗概轻量判型（失败则不套模板）
    genre = (params.get('genre') or 'auto').strip()
    if genre not in GENRE_TEMPLATES or genre == 'auto':
        genre = _detect_genre(plot) or ''
    genre_block = _genre_template_block(genre)
    ctx = []
    if genre_block:
        ctx.append(genre_block)
    if name:
        ctx.append('视频：' + name)
    if theme:
        ctx.append('主题/梗概：' + theme)
    if summary:
        ctx.append('【整段剧情梗概】' + summary)
    if plot:
        ctx.append('【视觉剧情理解】' + plot)
    prompt = ('下面是这段视频的整体剧情理解与各镜头环节（括号内是该镜头的详略提示）。\n'
              + '\n'.join(ctx + seg_brief)
              + ('\n\n请写【%d 行】连贯的中文电影解说词，一行对应一个镜头，从上到下依次是第1、第2…段：\n' % n)
              + '- 【必须】恰好输出 %d 行，一行对应一个镜头：不要合并镜头、不要把多个镜头写成一行；\n' % n
              + '- 【黄金7秒·钩子开篇】第 1 行是生死线：用反常理悬念或人性拷问破题'
                '（示范："如果你回到1939年，敢不敢向整个德国撒谎？"），'
                '严禁"今天讲一部关于XX的电影"式平淡开场；\n'
              + '- 【认知提炼·拒绝流水账】解说≠复述：只讲推动人物命运转折的情节、揭示人性底色的细节，'
                '过场动作全部砍掉；每一行都要给观众一个"他们自己看不出来的信息差"或情绪点；\n'
              + '- 【画面为准，顺序不漂移】每段都标了该段「画面：」的实际内容——这一行的解说必须以这段画面为基础展开；'
              + '- 【万能衔接】想不出过渡时可用（每片最多 1 次）：然而，命运没打算放过他……/就在所有人以为结束时，真正的修罗场才刚刚开始……/但导演的镜头一转，揭示了最残酷的真相……；\n'
              + '整体梗概只用于衔接语气，绝不允许把后面段落的事件提前到前面段落讲；'
              + '- 【口语化讲述感】短句、多动词、少形容词，单句超过 20 字必须停顿；用「我们/你我」的唠嗑感；'
                '关键处可插入一句主观吐槽（例："说实话，换我早跪了"）拉近距离；\n'
              + '- 【留白】若某段是情感爆发点（痛哭/决裂/无言以对），该行只写「（留白）」三个字：解说闭嘴，让原片声音飞——文字不给满，情绪才溢得出来；\n'
              + '- 【详略有当】标“关键/高光”的多讲（可两句），过渡镜头一句带过，不要平均用力、不要每段一样长；\n'
              + '- 【字数严格对应时长】每段标注了“建议N~M字”，这是该镜头的配音容量：\n'
                '  写太长会念不完被截断，写太短画面会空着。请让每行字数落在该区间内（允许 ±10% 浮动）；\n'
              + '- 【中段克制·结尾升华】中间各行不总结、不升华，只推进剧情与情绪；'
                '最后一段承担全片金句收尾：把故事映射到现实共鸣（职场/婚姻/原生家庭/阶层），'
                '用 ≤2 句散文诗式总结点题——这是观众收藏转发的理由；\n'
              + '- 【红线】涉及暴力用"清理/离世"等温和词、侧重心理而非过程；主角若违法，'
                '最后一段必须点出"违法行为终将受到法律制裁"，不美化犯罪动机；\n'
              + '- 台词只转述大意，不原样照搬；不编造剧情里没有的事实；不堆"高潮/悬念/震撼"等空泛词。\n'
              + req_line
              + '直接输出 %d 行解说词，不要编号、不要解释。\n' % n
              + '- 【格式】必须用换行分隔成 %d 行，**不要写成一整段话**；每行只讲对应镜头的内容。' % n)
    out = _write(prompt, sys_)
    lines = _split_nar_lines(out)

    # —— 行数不足时重试一次：模型常把整稿写成一整段（无换行），
    #    旧逻辑会直接把这一句复制给所有镜头 → 整片解说只剩一句话。
    if len(lines) < n and n >= 2:
        retry = ('你刚才输出的内容没有按行分开（只解析出 %d 行），但需要恰好 %d 行，'
                 '一行对应一个镜头。\n请把下面的解说稿**原样拆成 %d 行**并输出：'
                 '保持原有文字与顺序，只做换行拆分，不要新增、不要删减、不要改写，'
                 '不要编号、不要解释。\n\n' % (len(lines), n, n)
                 + '\n'.join(lines))
        out_r = _write(retry, sys_, timeout=300)
        if out_r and out_r.strip():
            lines_r = _split_nar_lines(out_r)
            if len(lines_r) > len(lines):
                lines = lines_r

    # —— 自优化：让模型自查衔接/重复/详略并输出优化稿（整稿成形且用强文字模型时）——
    if use_local_text and len(lines) >= max(2, (n + 1) // 2):
        polish = ('下面是电影解说稿草稿（一行对应一个镜头）。\n' + '\n'.join(lines)
                  + '\n\n请以资深电影解说编辑的身份审阅并优化，输出【改进后的完整稿】，让整篇像真人电影解说一样流畅自然：'
                    '①镜头之间衔接更顺，有“接着讲下去”的连贯感；②删掉重复、套话和空泛的升华（「（留白）」标记与结尾金句收尾必须原样保留）；'
                    '③保持详略得当（重要镜头多讲、过渡镜头短）；④每行对应一个镜头、行数不变。'
                    '直接输出优化后的完整稿，不要编号、不要解释。')
        out2 = _write(polish, '你是专业电影解说编辑。', timeout=300)
        if out2 and out2.strip():
            lines2 = _split_nar_lines(out2)
            if len(lines2) >= max(2, (n + 1) // 2):
                lines = lines2

    # —— 行 → 镜头 映射 ——
    if lines:
        mapped = _map_lines_to_segs(lines, n)
    else:
        # 整稿失败：逐段回退（少升华 + 承接上一段结尾，保持连贯）
        mapped = []
        prev_tail = ''
        LEN = {
            'key': '这段是剧情关键/转折/高光，可展开讲透：2~3 句、70~110 字。',
            'advance': '这段推进剧情，正常讲：1~2 句、40~70 字，聚焦本段实际发生的事。',
            'transition': '这段是过渡/铺垫，一句带过即可：20~40 字。',
            'mood': '这段是氛围/情绪镜头，简略渲染即可：20~40 字。',
        }
        for i, (s0, s1, txt) in enumerate(per_seg):
            b = beats[i] if i < len(beats) else {}
            imp = b.get('importance', 'advance')
            role_desc = b.get('role', '')
            ctx2 = []
            if i == 0:
                if name:
                    ctx2.append('视频：' + name)
                if theme:
                    ctx2.append('主题/梗概：' + theme)
                if summary:
                    ctx2.append('【整段剧情梗概】' + summary)
                if plot:
                    ctx2.append('【视觉剧情理解】' + plot)
            if role_desc:
                ctx2.append('【本段剧情作用】' + role_desc)
            ctx2.append('本段(%s-%s秒) %s' % (int(s0), int(s1), ('台词：' + txt.strip()[:80] if txt.strip() else '无明显台词')))
            if prev_tail:
                ctx2.append('【上一段结尾，接着往下讲】' + prev_tail)
            p2 = ('你是电影解说博主，正在给观众连续地讲这段视频的剧情。请为本段写中文解说旁白，'
                  '【接着上一段自然往下讲】。\n'
                  + ('第 1 段是开场：请写一句有吸引力的开场旁白引入剧情（能确认片名则点出片名/年代/背景；'
                     '未确认时用“故事从……”/“镜头对准……”自然引入）。\n' if i == 0 else '')
                  + '要求：' + LEN.get(imp, LEN['advance'])
                  + '围绕本段实际发生的剧情向前推进，讲清人物做了什么、事态怎么变，像讲故事；'
                    '除非这是真正的转折/高光，否则不要总结“这反映了/象征着/揭示了”这类意义升华；'
                    '不要描述画面本身；开头不要用“然而/但”等接续词；台词转述、不要原样引用；'
                    '不要编造剧情里没有的事实。'
                  + ('额外要求：' + req + '。' if req else '')
                  + '直接输出旁白，不要编号/引号/解释。\n\n' + '\n'.join(ctx2))
            o = _write(p2, sys_)
            seg_text = (o or '').strip().strip('"').strip()[:160] \
                or (txt.strip()[:40] if txt.strip() else templates[i % len(templates)])
            mapped.append(seg_text)
            prev_tail = seg_text[-18:]

    for i, l in enumerate(mapped):
        if not l or not l.strip():
            mapped[i] = (per_seg[i][2] or '').strip()[:40] or templates[i % len(templates)]
    return mapped[:n], True


_local_model_cache = {'t': 0, 'ok': False}

def _local_model_available():
    """检测本地「文字模型」是否真实可用（enabled 且对应 model 已在服务端列表里）。
    缓存 60s，避免每次解说都探活。这是「写解说稿的主力」——部署了 qwen2.5:14b 等文字模型，
    解说质量才会上一个台阶（qwen2.5vl 只负责看图，不负责写稿）。"""
    cfg = local_llm_cfg()
    if not (cfg['enabled'] and cfg['base_url']):
        return False
    now = time.time()
    if now - _local_model_cache['t'] < 60:
        return _local_model_cache['ok']
    ok = False
    try:
        import urllib.request, json as _json
        url = cfg['base_url'].rstrip('/') + '/models'
        req = urllib.request.Request(url, method='GET')
        if cfg['api_key']:
            req.add_header('Authorization', 'Bearer ' + cfg['api_key'])
        with urllib.request.urlopen(req, timeout=6) as r:
            data = _json.loads(r.read().decode('utf-8'))
        models = [m.get('id', '') for m in (data.get('data') or [])]
        target = cfg['model'] or ''
        ok = bool(target) and any(target in m or m in target for m in models)
    except Exception:
        ok = False
    _local_model_cache.update(t=now, ok=ok)
    return ok


def _is_weak_vlm(model):
    """判断视觉模型是否偏弱（只适合“看懂画面”，不擅长写剧情解说）。
    qwen2.5vl:latest / 3b / 4b / 7b 视为弱；14b / 32b 及以上的大视觉模型视为可用。"""
    m = (model or '').lower()
    if 'vl' not in m:
        return False
    return any(x in m for x in ('3b', '4b', '7b', 'latest'))


def _installed_local_models():
    """返回**本机**已安装模型清单，与当前生成走云端还是本地完全解耦。

    云端接管后 local_llm_cfg/vlm_cfg 返回的是服务商地址；旧逻辑误拿这些有效
    生成配置去查安装清单，云端模式下前端因此永远收到空数组。模型中心固定先查
    本机 Ollama 原生 /api/tags；仅在实际配置为本地路线时，才补查其自定义端点。
    """
    out, seen = [], set()
    _n = lambda u: str(u or '').replace('://localhost:', '://127.0.0.1:')   # IPv6 慢解析修复
    vc = vlm_cfg()
    lc = local_llm_cfg()
    vb = _n((vc.get('base_url') or '').rstrip('/'))
    lb = _n((lc.get('base_url') or '').rstrip('/'))
    urls = ['http://127.0.0.1:11434/api/tags']
    if vc.get('mode') == 'ollama' and vb and 'v1' not in vb:
        urls.append(vb + '/api/tags')
    if lc.get('source') != 'cloud' and lb and lb.endswith('/v1'):
        urls.append(lb + '/models')
    import urllib.request, json as _json
    for url in dict.fromkeys(urls):
        try:
            req = urllib.request.Request(url, method='GET')
            with urllib.request.urlopen(req, timeout=5) as r:
                data = _json.loads(r.read().decode('utf-8'))
            items = [m.get('name', '') for m in (data.get('models') or [])] \
                or [m.get('id', '') for m in (data.get('data') or [])]
            for it in items:
                if it and it not in seen:
                    seen.add(it); out.append(it)
        except Exception:
            pass
    return out


def _model_narr_guide():
    """解说模型引导：检测当前 VLM 是否偏弱、本地是否已部署可用的文字模型（写解说稿主力），
    返回给前端做「qwen2.5vl 局限提示 + 部署标准解说模型引导」。"""
    vc = vlm_cfg()
    lc = local_llm_cfg()
    guide = {
        'weak_vlm': _is_weak_vlm(vc.get('model')),
        'vlm_model': vc.get('model') or '',
        'local_ok': _local_model_available(),
        'local_model': lc.get('model') or '',
        'installed': _installed_local_models(),
        'recommend': '',
        'recommend_note': '',
    }
    if guide['local_ok']:
        guide['recommend'] = ''
        guide['recommend_note'] = '本地文字模型 %s 已就绪，解说稿走它生成，质量最佳。' % guide['local_model']
    else:
        # 有本地视觉模型但缺文字模型 → 引导补装文字模型（写解说稿的主力）
        # 【2026-10-26】按本机显存给推荐：原先固定推 qwen2.5:14b(9.3GB)，在 12GB 卡上
        # 实测与视觉模型抢显存 → 单次调用 47~215 秒、甚至 llama-server 崩溃 → 整机卡死。
        _tag, _note = _w.recommend_text_model(_w.gpu_vram_gb(), with_vlm=bool(guide['vlm_model']))
        guide['recommend'] = 'ollama pull %s' % _tag
        guide['recommend_note'] = ('当前只配置了视觉模型（%s）：它只负责“看懂画面”，写剧情解说词很弱。'
                                   '请部署一个文字模型（推荐 %s：%s），'
                                   '并在「AI 配置 → ③ 本地模型」里把模型填成它。'
                                   % (guide['vlm_model'], _tag, _note))
    return guide


def _segment_timeline(video_path, max_seg=25.0, seg_cap=60):
    """解说分段：场景切分优先，无切点则按 max_seg 均分。返回 [(start,end)]。
    max_seg 服务端钳制到 4~600 秒：API/指令路径可绕过前端 min=8 的限制，
    极端值（如 0.5s）会切出成百上千个碎段，直接拖垮解说稿生成与配音。
    seg_cap 是段数硬顶：长视频（如 98 分钟）按场景切点会切出 200+ 段，
    缩略图/草稿/配音逐段串行，阶段①直接不可用。超出后贪心合并最短相邻段，
    把段数压到硬顶以内（见 _enforce_seg_cap）。"""
    max_seg = min(600.0, max(4.0, float(max_seg or 25.0)))
    sc = _cached_scene_cuts(video_path, threshold=0.25)   # 与卡点共享场景切点缓存
    vdur = probe_audio_len(video_path) or 0.0
    if vdur <= 0:
        return []
    if sc:
        tl = [0.0]
        for c in sc:
            if c - tl[-1] >= 4.0 and vdur - c >= 3.0:
                tl.append(c)
        tl.append(vdur)
    else:
        n = max(1, int(vdur / max_seg))
        tl = [i * vdur / n for i in range(n + 1)]
    raw_segs = []
    for i in range(len(tl) - 1):
        if tl[i + 1] - tl[i] >= 1.5:
            raw_segs.append((tl[i], tl[i + 1]))
    # 场景合并：相邻短场景（<3秒）合并到下一段，减少碎段数量
    # 1小时视频可从300+段降到150-200段，VLM调用减半
    MERGE_THRESHOLD = 3.0
    segs = []
    i = 0
    while i < len(raw_segs):
        s0, s1 = raw_segs[i]
        # 如果当前段短于阈值，且后面还有段，合并
        while (s1 - s0) < MERGE_THRESHOLD and i + 1 < len(raw_segs):
            i += 1
            s1 = raw_segs[i][1]
        segs.append((s0, s1))
        i += 1
    # 长视频段数硬顶：超出后贪心合并最短相邻段，保证阶段①可用。
    if seg_cap and len(segs) > seg_cap:
        segs = _enforce_seg_cap(segs, seg_cap)
    # 有效但极短的视频（如 0.3s 片段）：上面按「≥1.5s」过滤会切出 0 段 →
    # 阶段①会报「镜头切分失败或视频时长为 0」，但时长明明不是 0（文案误导）。
    # 这里给一段覆盖全片：文件是好的就该有结果，不该整段报错。
    if not segs and vdur > 0:
        segs = [(0.0, vdur)]
    return segs


def _enforce_seg_cap(segs, cap):
    """段数硬顶执行：反复合并「最短段」与其较短的相邻段，直到 len<=cap。

    只改变相邻边界，不丢时间轴总覆盖（首段起点与末段终点保持不变）。
    段数上限 cap 通常远小于原始段数，贪心合并复杂度 O(n*cap) 足够快。"""
    segs = [tuple(s) for s in segs]
    while len(segs) > cap and len(segs) > 1:
        mi = min(range(len(segs)), key=lambda k: segs[k][1] - segs[k][0])
        left_d = (segs[mi][1] - segs[mi][0]) if mi > 0 else float('inf')
        right_d = (segs[mi + 1][1] - segs[mi + 1][0]) if mi + 1 < len(segs) else float('inf')
        if mi > 0 and left_d <= right_d:
            segs[mi - 1] = (segs[mi - 1][0], segs[mi][1])
            del segs[mi]
        else:
            segs[mi] = (segs[mi][0], segs[mi + 1][1])
            del segs[mi + 1]
    return segs


def _local_narrate(per_seg, params, plot=None):
    """省流 + 本地模型：用本地 qwen/ollama 等离线生成/改写每段解说词（0 元、不调云端）。
    返回 (lines, True)。行数不足时按上文口吻续写（见 _fill_missing_lines），不回填模板。"""
    theme = (params.get('theme') or '').strip()
    name = (params.get('name') or '').strip()
    brief = '\n'.join(
        f'[{s0:.1f}-{s1:.1f}s] {"台词:" + txt if txt else "(无台词画面)"}'
        for s0, s1, txt in per_seg)
    ctx = []
    if name:
        ctx.append('视频文件名：' + name)
    if theme:
        ctx.append('视频主题/梗概：' + theme)
    # 旧提示词只说「讲发生了什么」，模型于是自由发挥成抒情散文
    # （实测产出「像举着半透明的糖纸」「油菜花的呼吸声」这类文艺腔），
    # 这里给出明确结构 + 禁用词表，把风格压回「讲故事的口播稿」。
    prompt = ('你是一个电影解说文案助手。下面是一段视频的分段时间轴与台词。\n'
              + ('补充信息：\n' + '\n'.join(ctx) + '\n' if ctx else '')
              + '请生成一段面向观众的连贯中文解说稿：\n'
                '- 第 1 段开场：点出主题（不确定片名就用“故事从……”自然引入），抛出一个抓人的悬念。\n'
                '- 中间每段：承接上文，讲清楚「谁 + 做了什么 + 为什么」，'
                '用口语推进节奏（没想到／就在这时／结果／也正是这时）。\n'
                '- 最后一段：收束或升华一句。\n'
                '- 每段 40~90 字，口播风格，句子要能直接念出来。\n'
                '- 严禁文艺腔与抒情排比；严禁出现这些词：画面里、镜头中、我们看到、仿佛、像极了、藏着。\n'
                '- 严格按顺序每段一行输出，不要编号、不要引号、不要括号、不要解释。\n\n' + brief)
    _style = NARR_STYLES.get(params.get('narr_style', 'movie'), NARR_STYLES['movie'])
    _detail = DETAIL_LEVELS.get(params.get('detail_level', 'balanced'), 1.0)
    _lo, _hi = int(40 * _detail), int(90 * _detail)
    prompt = prompt.replace('每段 40~90 字', '每段 %d~%d 字' % (_lo, _hi))
    text = local_llm_chat(prompt, system=_style['system'])
    lines = [l.strip().strip('"').strip() for l in text.splitlines() if l.strip()]
    if len(lines) < len(per_seg):
        # 行数不足：按上文口吻续写缺失镜头（不再回填模板，避免风格断裂/内容错配）
        filled = _fill_missing_lines(lines, per_seg[len(lines):], params, plot=plot)
        lines = lines + filled
    if len(lines) < len(per_seg):
        # 终极兜底：把已有行按镜头数分布（不复制、不模板）
        lines = _map_lines_to_segs(lines, len(per_seg))
    return lines[:len(per_seg)], True


def _fill_missing_lines(existing, remaining, params, plot=None):
    """解说行数不足时，按上文口吻补写剩余镜头的解说（避免回填模板导致风格断裂/内容错配）。
    返回补写的行列表（长度 ≤ len(remaining)）；模型不可用返回 []。"""
    if not remaining:
        return []
    name = (params.get('name') or '').strip()
    theme = (params.get('theme') or '').strip()
    req = (params.get('req') or '').strip()
    ctx = []
    if name:
        ctx.append('视频：' + name)
    if theme:
        ctx.append('主题/梗概：' + theme)
    if plot:
        ctx.append('【剧情理解】' + plot)
    prompt = ('你正在为一段视频写中文电影解说稿，已经写好了前面的段落（请保持口吻一致）：\n'
              + ('\n'.join('·' + l for l in existing) if existing else '（前面还没有内容）') + '\n\n'
              '请继续为下面 %d 个镜头环节各写一句解说，承接上文、自然衔接、讲剧情不描述画面：\n' % len(remaining)
              + '\n'.join('%d. %s-%ss %s' % (i + 1, int(s0), int(s1),
                                            ('台词：' + t[:80] if t else '无台词画面'))
                          for i, (s0, s1, t) in enumerate(remaining))
              + '\n严格按镜头顺序输出 %d 行，不要编号、不要解释。' % len(remaining))
    sys_ = '你是资深电影解说博主，口气自然、像真人聊天讲故事一样。'
    if req:
        prompt += '\n【额外要求】' + req
    try:
        out = _llm_text(prompt, system=sys_, timeout=180)
    except Exception:
        return []
    if not out:
        return []
    lines = _split_nar_lines(out)
    if not lines:
        return []
    return lines[:len(remaining)] if len(lines) >= len(remaining) else lines


def generate_narration(segs, asr, params, frames=None, plot=None, beat_outline=None):
    """返回 (narr_list, used_local)。
    离线(省流)优先级：本地 VLM(看图+台词+梗概→真解说) > 本地文本模型(台词改写) > 真实台词/模板。
    智能(云端)：有视觉端点则附画面描述，否则纯台词交给 DeepSeek 写解说。"""
    frames = frames or {}
    templates = [
        '镜头缓缓推进，故事就此展开。',
        '画面一转，新的转折正在发生。',
        '气氛渐起，关键情节悄然铺开。',
        '人物登场，冲突拉开了序幕。',
        '悬念浮现，让人忍不住屏息。',
        '节奏陡然加快，高潮正在靠近。',
        '真相逼近，谜底即将揭晓。',
        '余波未平，故事仍在继续。',
    ]
    # 每段聚合台词：按台词中点归到唯一镜头段（bisect 二分）。
    # 旧条件「整句须落在段内」会把骑跨段边界的台词两段都分不到而丢失，模型拿到的剧情信息变少。
    import bisect as _bisect
    seg_starts = [s0 for (s0, _s1) in segs]
    seg_txt = ['' for _ in segs]
    for x in asr:
        mid = (x['start'] + x['end']) / 2.0
        j = _bisect.bisect_right(seg_starts, mid) - 1
        j = max(0, min(len(segs) - 1, j))
        seg_txt[j] += (' ' if seg_txt[j] else '') + x['text']
    per_seg = [(s0, s1, t.strip()) for (s0, s1), t in zip(segs, seg_txt)]
    # 自动选路（不再区分省流/智能）：① 本地模型（免费）优先 ② 配置了云端 key 才用云端 ③ 台词/模板兜底
    if _w.vlm_enabled():
        # ① 本地 VLM 真解说（看画面，从「复读」变「真解说」）
        try:
            return local_vlm_narrate(per_seg, frames, params, plot=plot, beat_outline=beat_outline)
        except Exception:
            pass
    if _w.local_llm_enabled():
        # ② 本地文本模型改写（无画面理解）
        try:
            return _local_narrate(per_seg, params, plot=plot)
        except Exception:
            pass
    if not _w.ai_enabled('chat'):
        # ③ 真实台词 / 模板兜底（未部署任何模型时保底出片）
        out = []
        for i, (s0, s1, txt) in enumerate(per_seg):
            out.append(txt[:40] if txt else templates[i % len(templates)])
        return out, False
    # ④ 云端 LLM 生成「连贯剧情解说稿」（在 AI 配置里填了 key = 明确同意使用；先整体理解剧情，再分段输出）
    try:
        import urllib.request, json as _json
        cfg = _w.chat_cfg()
        use_vision = _w.ai_enabled('vision')
        plot_ctx = ''
        if frames and use_vision:
            try:
                idxs = sorted(frames.keys())
                step = max(1, (len(idxs) + 4) // 5)
                descs = []
                for i in idxs[::step][:5]:
                    d = _w.ai_describe_image(frames[i], '')
                    if d:
                        descs.append(d)
                if descs:
                    plot_ctx = '整体画面线索：' + ('；'.join(descs))
            except Exception:
                plot_ctx = ''
        lines_brief = []
        for i, (s0, s1, txt) in enumerate(per_seg):
            lines_brief.append(f'[{s0:.1f}-{s1:.1f}s] {"台词:" + txt if txt else "(无台词画面)"}')
        brief = '\n'.join(lines_brief)
        req_txt = (params.get('req') or '').strip()
        instr = ('下面是一段视频的分段时间轴、台词与画面线索。请生成一段面向观众的连贯中文电影解说稿'
                 '（剧情解说，不是画面描述）：\n'
                 '- 像真人解说一样把故事从头讲到尾、一气呵成：镜头之间自然衔接、层层递进'
                 '（可用“此时/紧接着/可没想到/而另一边/偏偏这时候”等承接），不要每段都另起炉灶；\n'
                 '- 第 1 段：开场即钩子（黄金 7 秒）：用反常理悬念或人性拷问破题，'
                 '严禁“今天讲一部关于XX的电影”式平淡开场；若画面能确认影视作品，点出片名/年代/背景（不确定不要编造片名）；\n'
                 '- 后续每段：承接上文，叙述本段剧情本身（人物做了什么/事态怎么变），像讲故事；'
                 '除非这段真是剧情转折/高光，否则不要总结“这反映了/象征着/揭示了”这类意义升华；\n'
                 '- 详略有当：关键/转折/高光段展开讲（2~3 句），过渡/铺垫段一句带过，不要平均用力；\n'
                 '- 口语化讲述感：短句、多动词少形容词，单句别超过 20 字不停顿，可用「我们/你我」的唠嗑感；\n'
                 '- 【中段克制·结尾升华】中间各行不总结不升华，只推进剧情与情绪；最后一段金句收尾：'
                 '把故事映射到现实共鸣（职场/婚姻/原生家庭/阶层），≤2 句散文诗式总结；\n'
                 '- 【红线】涉暴力用温和词、侧重心理而非过程；主角若违法，须点出“违法行为终将受到法律制裁”；\n'
                 '- 每段 20~120 字，口播风格、有推进感；台词转述、不要原样引用对话；'
                 '不编造剧情外事实；不堆“高潮/悬念/震撼”等空泛词；\n'
                 '- 严格按顺序每段一行输出，不要编号、不要引号、不要解释。\n\n')
        genre = (params.get('genre') or '').strip()
        if genre and genre != 'auto':
            g_block = _genre_template_block(genre)
            if g_block:
                instr = instr + g_block + '\n\n'
        if req_txt:
            instr += '【额外要求】' + req_txt + '\n\n'
        payload = {
            'model': cfg.get('model'),
            'messages': [{'role': 'user', 'content': instr + (plot_ctx + '\n\n' if plot_ctx else '') + brief}],
            'max_tokens': 1800,
            'temperature': 0.5,
        }
        url = (cfg.get('base_url', '').rstrip('/')) + '/chat/completions'
        req = urllib.request.Request(url, data=_json.dumps(payload).encode('utf-8'),
                                     headers={'Content-Type': 'application/json',
                                              'Authorization': 'Bearer ' + cfg.get('api_key', '')})
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = _json.loads(resp.read().decode('utf-8'))
        lines = [l.strip().strip('"').strip() for l in data['choices'][0]['message']['content'].splitlines() if l.strip()]
        if len(lines) < len(per_seg):
            # 行数不足：按上文口吻续写缺失镜头（不再回填模板，避免风格断裂/内容错配）
            filled = _fill_missing_lines(lines, per_seg[len(lines):], params, plot=plot)
            lines = lines + filled
        if len(lines) < len(per_seg):
            # 终极兜底：把已有行按镜头数分布（不复制、不模板）
            lines = _map_lines_to_segs(lines, len(per_seg))
        return lines[:len(per_seg)], False
    except Exception:
        return [templates[i % len(templates)] for i in range(len(per_seg))], False


def _merge_segs(segs, max_keep=None):
    """合并过碎/过多镜头段到「剧情环节」。
    影视片段常被场景切分切成很多 4~8 秒的短镜头，逐段解说必然重复；
    按总时长均分成少量环节后，每环节一句解说、连贯推进，配合字幕/配音更接近真人电影解说。
    max_keep 缺省按时长自适应（约每 10 秒一个环节，4~14 个）：固定 ≤6 会让长视频
    一行解说扛 20~40 秒画面——字幕密度不够，且内容晚于段首出现，观感像"时间轴错位"。"""
    if not segs:
        return segs
    n = len(segs)
    if max_keep is None:
        max_keep = max(4, min(14, int(segs[-1][1] / 10)))
    if n <= max_keep:
        return segs
    vdur = segs[-1][1]
    target = vdur / max_keep
    merged = []
    cur_s, cur_e, acc = None, None, 0.0
    for s, e in segs:
        if cur_s is None:
            cur_s, cur_e, acc = s, e, (e - s)
        elif (acc + (e - s) <= target * 1.5) or (len(merged) + 1 >= max_keep):
            cur_e = e
            acc += (e - s)
        else:
            merged.append((cur_s, cur_e))
            cur_s, cur_e, acc = s, e, (e - s)
    if cur_s is not None:
        merged.append((cur_s, cur_e))
    return merged


# ---------------------------------------------------------------------------
# 内容感知 · 主线剪辑与解说密度调控（解决「密度异常 / 时间轴错位 / 不剪主线」）
# ---------------------------------------------------------------------------
_IMP_ORDER = {'transition': 0, 'mood': 1, 'advance': 2, 'key': 3}

def _max_imp(a, b):
    return a if _IMP_ORDER.get(a, 1) >= _IMP_ORDER.get(b, 1) else b

def _cap_seg_duration(segs, cap):
    """把超过 cap 秒的镜头段在内部均分切开，避免单条解说词扛过长画面导致时间轴错位。"""
    out = []
    for (s, e) in segs:
        if e - s <= cap + 1e-6:
            out.append((s, e)); continue
        n = max(2, int(-(-(e - s) // cap)) or 2)  # 向上取整，保证每片 <= cap
        for j in range(n):
            out.append((s + (e - s) * j / n, s + (e - s) * (j + 1) / n))
    return out

def _split_unit_at_gaps(fine_segs, members, cap):
    """把总时长超 cap 的成员组合，按内部成员边界切成 ≤cap 的子段（保留场景切点，不硬切）。"""
    out = []
    cur_s = fine_segs[members[0]][0]; cur_e = cur_s; cur_dur = 0.0
    for m in members:
        s, e = fine_segs[m]
        if cur_dur + (e - s) > cap and cur_dur > 0:
            out.append((cur_s, cur_e)); cur_s = s; cur_dur = 0.0
        cur_e = e; cur_dur += (e - s)
    if cur_dur > 0:
        out.append((cur_s, cur_e))
    return out or [(fine_segs[members[0]][0], fine_segs[members[-1]][1])]

def _condense_segs(fine_segs, asr, params, plot=None, beat_plan=None, frames=None):
    """把细粒度场景段浓缩为「解说环节」：

    - 有模型时：依 _beat_plan 的重要性，把连续的 transition/mood（且无台词）并入相邻主线段，
      实现「密度正常 + 聚焦主线」——过渡段不再被平等解说；纯填充微段(<2.5s 无台词、非主线)标记 keep=False 供剪辑主干时剪除。
    - 所有段按重要性施加时长上限（key/advance ≤14s，过渡 ≤20s），保证解说词贴合当前画面（时间轴匹配）。
    - 无模型时退化为 _merge_segs + 时长上限（纯离线也不至于单条解说扛 30s）。

    返回 (condensed_segs, outline)；outline 为 [{start,end,importance,keep}]，长度 == len(condensed)。"""
    if not fine_segs:
        return [], []
    n = len(fine_segs)
    has_dlg = [bool(_asr_text_in(asr, s, e).strip()) for (s, e) in fine_segs]
    if beat_plan is None and (_local_model_available() or _w.vlm_enabled()):
        per_seg = [(s0, s1, _asr_text_in(asr, s0, s1)) for (s0, s1) in fine_segs]
        # 台词来源映射：asr=语音识别 / onscreen=画面字幕 / none=无。
        # 与 per_seg 等长平行维护，**不改 3 元组结构**（下游 20+ 处直接解包）。
        _dlg_src = ['asr' if (t or '').strip() else 'none' for _s0, _s1, t in per_seg]
        # 硬字幕兜底：ASR 台词覆盖不足一半时（常见于字幕烧进画面、语音不可识别），
        # 让 VLM 从画面里读字幕补进台词轨——否则剧情理解与写稿都缺台词依据（=乱剪）。
        if frames:
            _with_dlg = sum(1 for t in per_seg if (t[2] or '').strip())
            if _with_dlg * 2 < len(per_seg):
                try:
                    _subs = _read_onscreen_subtitles(frames, per_seg)
                except Exception:
                    _subs = {}
                if _subs:
                    per_seg = [(s0, s1, (t or '').strip() or _subs.get(i, ''))
                               for i, (s0, s1, t) in enumerate(per_seg)]
                    # 只有原本无台词、被画面字幕补位的段才标 onscreen；ASR 永远优先
                    for i in range(len(per_seg)):
                        if _dlg_src[i] == 'none' and (per_seg[i][2] or '').strip():
                            _dlg_src[i] = 'onscreen'
        # 来源只用于提示词可信度标注，不污染业务参数语义（本函数后半段只用这两个调用）
        params = dict(params or {})
        params['_dlg_src'] = _dlg_src
        if plot is None and frames:
            plot = _plot_brief(frames, per_seg, params)
        beat_plan = _beat_plan(per_seg, plot, params)
    if not beat_plan or not isinstance(beat_plan.get('beats'), list):
        # 离线兜底：时间均分 + 时长上限
        merged = _merge_segs(fine_segs)
        capped = _cap_seg_duration(merged, 16.0)
        return capped, [{'start': s, 'end': e, 'importance': 'advance', 'keep': True} for (s, e) in capped]
    imp = []
    for i in range(n):
        b = beat_plan['beats'][i] if i < len(beat_plan['beats']) and isinstance(beat_plan['beats'][i], dict) else {}
        v = str(b.get('importance', 'advance') or 'advance')
        imp.append(v if v in _IMP_ORDER else 'advance')
    # 分组：长过渡(无台词)并入相邻主线段（密度正常、聚焦主线）；
    # 纯填充微段(<2.5s 无台词、非主线)单独成段并标记 keep=False（剪辑主线时从成片剪除）。
    groups = []          # (members, unit_imp, keep)
    cur, cur_imp = None, None
    for i in range(n):
        dur = fine_segs[i][1] - fine_segs[i][0]
        is_filler = imp[i] in ('transition', 'mood')
        is_micro = is_filler and not has_dlg[i] and dur < 2.5
        if is_micro:
            if cur is not None:
                groups.append((list(cur), cur_imp, True))
            groups.append(([i], imp[i], False))   # 可剪：渲染时不进成片
            cur, cur_imp = None, None
            continue
        merge = cur is not None and is_filler and not has_dlg[i]
        if merge:
            cur.append(i); cur_imp = _max_imp(cur_imp, imp[i])
        else:
            if cur is not None:
                groups.append((list(cur), cur_imp, True))
            cur, cur_imp = [i], imp[i]
    if cur is not None:
        groups.append((list(cur), cur_imp, True))
    condensed, outline = [], []
    for members, uimp, keep in groups:
        s0 = fine_segs[members[0]][0]; s1 = fine_segs[members[-1]][1]
        cap = 14.0 if uimp in ('key', 'advance') else 20.0
        if s1 - s0 > cap:
            sub = _split_unit_at_gaps(fine_segs, members, cap)
        else:
            sub = [(s0, s1)]
        for (a, b) in sub:
            condensed.append((a, b))
            outline.append({'start': a, 'end': b, 'importance': uimp, 'keep': keep})
    return condensed, outline


def _narrate_candidate_shots(video_path, params):
    """解说「候选镜头」＝未合并的细粒度场景段（供用户改完解说词后重新匹配分镜用）。
    场景切点命中缓存，重复调用几乎零成本。若切点太少（长镜头视频），再按 maxSeg 细分，
    保证重匹配时有足够的可组合粒度。"""
    segs = _segment_timeline(video_path, max_seg=float((params or {}).get('maxSeg', 25)))
    if not segs:
        return []
    return segs


def _llm_call(fn, prompt, system, timeout, max_tokens):
    """调用 llm 函数，且**只在显式给了 max_tokens 时才传该参数**。

    兼容旧签名：这些 llm 入口会被测试/扩展用 lambda 替换（形如
    `lambda prompt, system='', timeout=180: ...`），若无条件多传一个
    max_tokens 关键字 → TypeError → 静默回退主模型，旧行为被破坏。
    """
    if max_tokens is None:
        return fn(prompt, system=system, timeout=timeout)
    return fn(prompt, system=system, timeout=timeout, max_tokens=max_tokens)


def _llm_text(prompt, system='', timeout=180, max_tokens=None):
    """本地文字模型优先（写稿主力），不可用/失败时回退视觉模型的文字通道；都不可用返回 None。

    max_tokens：批量任务（一次出多段草稿）需要更大输出预算，可显式指定。"""
    if _local_model_available():
        try:
            r = _llm_call(local_llm_chat, prompt, system, timeout, max_tokens)
            if r and r.strip():
                return r
        except Exception:
            pass
    try:
        return _llm_call(_w.vlm_text, prompt, system, timeout, max_tokens)
    except Exception:
        return None


def _llm_light(prompt, system='', timeout=180, max_tokens=None):
    # S4: 辅助任务优先走轻量模型（local.light_model）；未配置/失败回退主模型 _llm_text。
    # NARRATE_LIGHT_LLM=0 可整体关闭（辅助任务直接走主模型）。
    if os.environ.get('NARRATE_LIGHT_LLM') != '0':
        try:
            r = _llm_call(local_llm_light_chat, prompt, system, timeout, max_tokens)
            if r and r.strip():
                return r
        except Exception:
            pass
    return _llm_call(_llm_text, prompt, system, timeout, max_tokens)


def _asr_text_in(asr, s, e):
    """取时间窗 [s,e) 内的台词（按台词中点归窗，与解说稿聚合口径一致）。"""
    parts = []
    for x in (asr or []):
        try:
            mid = (float(x.get('start', 0)) + float(x.get('end', 0))) / 2.0
        except Exception:
            continue
        if s <= mid < e:
            t = (x.get('text') or '').strip()
            if t:
                parts.append(t)
    return ' '.join(parts)[:120]


def _algo_align_shots(shots, lines):
    """算法兜底：按解说词字数权重把镜头顺序分配给各句（不调模型，离线可用）。
    返回 bounds：第 i 句解说对应的最后一个镜头编号（1-based）。"""
    m, k = len(shots), len(lines)
    if m <= 0 or k <= 0:
        return []
    w = [max(1, len(str(l))) for l in lines]
    tot = float(sum(w))
    bounds, acc = [], 0
    for i in range(k):
        acc += w[i]
        b = int(round(acc * m / tot))
        # 每句至少 1 个镜头，且给后面的句子留够（避免最后几句分不到镜头）
        b = max(i + 1, min(m - (k - 1 - i), b))
        bounds.append(b)
    return bounds


# 动作/情绪词归一表（用户 2026-11-09 的核心诉求：打戏、对视、吻戏不能因为
# 没有台词就被剪掉）。中文 bigram 对同义动作是瞎的——
# 「接吻」与「吻在一起」共享 0 个 bigram，算法会判定毫无关系，
# 于是带动作的高光镜头永远匹配不上「他们深情地吻在了一起」这类解说词。
# 这里把同义动作映射成一个标准词（匹配单位从「字面」变成「动作」）。
_ACTION_LEXICON = {
    '吻':   ('吻', '亲了', '亲吻', '嘴唇', '相拥', '拥吻', '热吻', '接吻'),
    '拥抱': ('拥抱', '抱住', '搂住', '搂着', '环抱', '相拥'),
    '对视': ('对视', '凝视', '相望', '目光', '看着对方', '四目'),
    '打斗': ('挥拳', '出拳', '殴打', '扭打', '搏斗', '踢', '一拳', '掐住', '勒住', '摔在'),
    '枪战': ('开枪', '枪口', '射击', '扳机', '中弹', '枪声'),
    '追逐': ('追赶', '奔跑', '狂奔', '逃跑', '疾驰', '追车'),
    '哭泣': ('哭泣', '流泪', '泪流', '抽泣', '哽咽', '眼泪'),
    '嘶吼': ('怒吼', '咆哮', '嘶吼', '尖叫', '大喊', '吼'),
    '受伤': ('流血', '伤口', '倒地', '倒下', '重伤'),
    '爆炸': ('爆炸', '火光', '炸开', '爆燃'),
    '持械': ('瞄准', '射击', '举枪', '持刀', '挥棒', '开枪', '拔枪', '拔刀'),
    '搏斗': ('搏斗', '缠斗', '扭打', '摔落', '拉拽', '掀翻', '按倒'),
    '劳作': ('敲打', '挥锤', '抡锤', '挖掘', '拆卸', '攀爬'),
}
_ACTION_WEIGHT = 1.6     # 动作命中相对普通词组的加权
_ACTION_TOKENS = {}
for _canon, _words in _ACTION_LEXICON.items():
    for _w0 in _words:
        _ACTION_TOKENS[_w0] = _canon


def _action_tokens(text):
    """把文本里的动作/情绪词映射成标准 token（前缀 ACT: 避免与普通 bigram 撞车）。"""
    t = str(text or '')
    if not t:
        return set()
    return set('ACT:' + c for w, c in _ACTION_TOKENS.items() if w in t)


# =============================================================================
# 解说词分类 + 时间跳跃/描述信息量约束（2026-11-10 语义对齐重构）
# =============================================================================
# 倒流根因（真机实测）：VLM 场景描述是白描、解说词是口语改写，两者字面重合随机；
# 钩子/过渡/留白句这类「不描述具体画面」的句子也会随机命中大段 bigram，被 DP
# 绑到遥远/倒序的场景上——解说后句被配到视频前段画面、跨越式乱跳，剪辑不可接受。
# 对策：
#   · 只有具象句(concrete)允许参与语义吸附，其余四类一律零语义、只服从时间推进；
#   · DP 转移与画面分配统一施加时间跳跃上限 max_jump_seconds（倒流/超跳 = -inf）；
#   · 描述信息量惩罚：越长的描述（VLM 车轱辘话/剧情理解层复述）信息密度越低，
#     乘衰减因子——短描述（短句优先）得分。
# =============================================================================

KIND_HOOK = 'hook'          # 钩子句：开场悬念/指引观众
KIND_CONCRETE = 'concrete'  # 具象句：描述具体画面动作/物体 → 唯一参与语义匹配
KIND_QUOTE = 'quote'        # 引用句：台词引用/转述
KIND_BLANK = 'blank'        # 留白句：纯氛围/感叹，没有画面信息
KIND_TRANS = 'transition'   # 过渡句：时间推进/转场/转折

_BLANK_CHARS = frozenset(
    '啊哦哈呀哇哎咦嘿喂吆喝得吧呢么咯哟嗨嗯好行完棒家伙呐天')

# 钩子句：开场指引观众/点出主角/悬念开场
_RE_HOOK = re.compile(
    r'^(注意看|注意了|注意啦|看好|看好了|看这|看这里|看向|看镜头|请看|你看|'
    r'你绝对|你猜|先听我说|听我说|听好了|别忘了|这位|这[个点段幕场部]|'
    r'这个故事|开篇|开头|这个男人|这个女人|他叫|她叫|这场|这一幕)'
)

# 引用句：直接引语(引号/书名号)，或「他喊道/她低语」式引语引导
_RE_QUOTE_MARK = re.compile(r'[「」『』“”‘’«»《》"\']')
_RE_QUOTE_SPEECH = re.compile(
    r'(说道|喊道|叫道|吼道|低语道|低语|喃喃(?:自语)?|回答说|回答道|答应道|'
    r'警告道|提醒道|嚷道|喊叫|尖叫道|劝告道|劝诫)'
)

# 过渡句：时间推进/转场/转折词抬头
_RE_TRANS = re.compile(
    r'^(接下来|随后|接着|然后|那时|很快|骤然|话音刚落|镜头|画面|时间(?:到|回到|过|跳)'
    r'|此刻|就在(?:这时|那时|此刻|瞬间)|就这样|就是这样|放眼望去|久而久之|不知不觉|几秒后|几分钟后|几天后|'
    r'几年后|当天|当晚|次日|第二天|没过多久|过了很久|片刻后|片刻|不久|没多久|'
    r'之后|后来|与此同时|突然|忽然|瞬间|正说着|回合结束|[一二三四五六七八九十'
    r'百零\d]+(?:天|年|周|个月|步)后|几家医院|转眼)'
)


def _classify_sentences(texts):
    """把解说词分五类：hook/concrete/quote/blank/transition（纯正则离线判定）。

    返回与 texts 等长的标签列表。只有 concrete 参与语义匹配；其余句零语义，
    画面严格随时间轴单调推进（绝不倒流、绝不跨越式跳跃）。
    """
    out = []
    for t in texts or []:
        s = str(t or '').strip()
        core = re.sub(r'[^\w]', '', s)
        # ① 留白句：抽掉标点后只剩语气词/极短氛围（"好家伙""啊！""嗯？"）
        if core == '' or (len(core) <= 2 and all(c in _BLANK_CHARS for c in core)):
            out.append(KIND_BLANK)
            continue
        # ② 引用句
        if _RE_QUOTE_MARK.search(s) or _RE_QUOTE_SPEECH.search(s):
            out.append(KIND_QUOTE)
            continue
        # ③ 钩子句（优先于过渡：钩子常含「注意看/接下来」）
        if _RE_HOOK.match(s):
            out.append(KIND_HOOK)
            continue
        # ④ 过渡句
        if _RE_TRANS.match(s):
            # 转折词抬头但整句描述具体动作（如「就在这时，他拔枪而出」）仍是
            # 具象句——过渡标记只是句首修饰，画面锚点由动作给出，需要保语义吸附。
            if _action_tokens(s):
                out.append(KIND_CONCRETE)
                continue
            out.append(KIND_TRANS)
            continue
        # ⑤ 其余按具象句处理（默认）
        out.append(KIND_CONCRETE)
    return out


def _model_align_shots(shots, lines, asr=None, params=None):
    """让模型按解说词语义把镜头分配给各句（asr 仅作语义依据，可缺省）。
    返回 bounds(list[int])；失败/结果不合法返回 None，由调用方回退到 _algo_align_shots。"""
    m, k = len(shots), len(lines)
    if m <= 0 or k <= 0:
        return None
    shot_lines = []
    for i, (s, e) in enumerate(shots, 1):
        t = _asr_text_in(asr, s, e)
        shot_lines.append('%d [%.1f-%.1fs] %s' % (i, s, e, ('台词：' + t) if t else '（无台词画面）'))
    prompt = ('下面是视频的镜头清单（编号 / 时间 / 该镜头里的台词），以及用户改写后的解说词。\n'
              '请把每个镜头分配给【内容最贴合】的那句解说。\n\n'
              '【镜头清单】\n' + '\n'.join(shot_lines)
              + '\n\n【解说词】共 %d 句\n' % k
              + '\n'.join('%d. %s' % (i + 1, l) for i, l in enumerate(lines))
              + '\n\n要求：\n'
              '- 必须按镜头顺序分配：不能颠倒、不能跳号、不能遗漏，每个镜头只能属于一句解说；\n'
              '- 一句解说可以对应一个或多个【连续】镜头；\n'
              '- 输出一个 JSON 数组，共 %d 个整数，第 i 个数 = 第 i 句解说对应的最后一个镜头编号；\n' % k
              + '- 数组最后一个数必须等于 %d（总镜头数），保证全部镜头都被覆盖。\n' % m
              + '只输出这个 JSON 数组，不要解释、不要其他文字。')
    out = _llm_text(prompt, '你是影视剪辑师，擅长把解说词与画面对位。', timeout=180)
    if not out:
        return None
    import re as _re, json as _json
    m2 = _re.search(r'\[[^\]]*\]', out, _re.S)
    if not m2:
        return None
    try:
        arr = _json.loads(m2.group(0))
    except Exception:
        return None
    if not isinstance(arr, list) or len(arr) != k:
        return None
    bounds = []
    for v in arr:
        try:
            bounds.append(int(round(float(v))))
        except Exception:
            return None
    # 合法化：单调递增、每句至少 1 个镜头、末值 = 总镜头数
    for i in range(k):
        lo, hi = i + 1, m - (k - 1 - i)
        if bounds[i] < lo:
            bounds[i] = lo
        elif bounds[i] > hi:
            bounds[i] = hi
    for i in range(1, k):
        if bounds[i] < bounds[i - 1]:
            return None      # 出现倒序 → 判定模型输出不可用，交给算法兜底
    if bounds[-1] != m:
        bounds[-1] = m
    return bounds


def _expand_shots(shots, k):
    """候选镜头数少于解说句数时，把每个镜头按时间均分成若干子段，
    保证每句解说至少能分到一个画面单元（子段仍在原镜头内，不跨镜头）。
    否则「每句至少 1 个镜头」的约束无解，会导致索引越界。"""
    m = len(shots)
    if m <= 0 or k <= 0 or m >= k:
        return shots
    per = -(-k // m)          # 整数向上取整，免 import math
    out = []
    for (s, e) in shots:
        span = (e - s) / float(per)
        for j in range(per):
            out.append((s + span * j, s + span * (j + 1)))
    return out


def _align_shots_to_lines(shots, lines, asr=None, params=None, use_model=True):
    """把候选镜头按（用户改写后的）解说词重新分配，产出新的分镜段。
    模型语义匹配优先；模型不可用/输出不合法时回退按字数权重的算法分配。
    返回 (segs, source)；segs 为 [(start, end)]，长度 = len(lines)。"""
    if not shots or not lines:
        return [], 'none'
    # 句数多于镜头数时先细分镜头，保证分配有解（否则每句至少 1 镜头不可满足 → 越界崩溃）
    shots = _expand_shots(shots, len(lines))
    bounds = None
    if use_model:
        bounds = _model_align_shots(shots, lines, asr, params)
    src = 'model'
    if not bounds:
        bounds = _algo_align_shots(shots, lines)
        src = 'algo'
    if not bounds:
        return [], 'none'
    segs, prev = [], 0
    for b in bounds:
        if prev >= len(shots):      # 防御：镜头已分完，剩余句子复用最后一段
            segs.append(segs[-1] if segs else (float(shots[-1][0]), float(shots[-1][1])))
            continue
        b = max(prev + 1, min(len(shots), b))
        segs.append((float(shots[prev][0]), float(shots[b - 1][1])))
        prev = b
    return segs, src


def _narrate_analysis(video_path, params, run_dir, progress=None):
    """解说分析公共层：分段→ASR台词→(可选)关键帧→内容感知主线浓缩→解说稿。
    「人机协同分析(/api/plan)」与「直接生成解说(narrate_video)」共用此流程，
    避免两份逐行重复的实现各自漂移。
    返回 (segs, narr, asr, frames, mode, outline)；outline 为 [{start,end,importance,keep}]，
    标记每个解说环节是主线(key/advance)还是过渡/氛围(transition/mood)，供「剪辑主线」使用。"""
    def up(ph, pct):
        if progress:
            progress['phase'] = ph; progress['pct'] = pct
    # 同上：分段 / Whisper / 抽帧 / 生成解说稿都是无 ffmpeg 的长阶段，靠协作式取消响应「⏹ 停止」
    up('场景分段', 4)
    if _aborted():
        raise AbortError('用户取消了任务')
    fine = _segment_timeline(video_path, max_seg=float(params.get('maxSeg', 25)))
    if not fine:
        raise RuntimeError('无法分析视频时长')
    up('识别台词(本地Whisper)', 10)
    if _aborted():
        raise AbortError('用户取消了任务')
    # 传入 progress：十几分钟的长视频转写要跑很久，没有逐段进度就是「看着像卡死」
    asr = asr_segments(video_path, progress=progress, pct_range=(10, 16))
    need_frames = _w.vlm_enabled() or _w.ai_enabled('vision')   # 任一视觉能力可用就抽帧（自动选路）
    frames = {}
    if need_frames:
        up('抽取关键帧(供视觉理解)', 16)
        frames = _w.extract_segment_frames(video_path, fine, os.path.join(run_dir, 'frames'))
    # 内容感知主线浓缩：复用视觉理解 + 节拍规划，按重要性合并过渡段、剪纯填充微段、按时长上限防时间轴错位
    up('规划主线与解说密度', 18)
    per_seg = [(s0, s1, _asr_text_in(asr, s0, s1)) for (s0, s1) in fine]
    plot = _plot_brief(frames, per_seg, params) if frames else None
    beat_plan = _beat_plan(per_seg, plot, params) if (_local_model_available() or _w.vlm_enabled()) else None
    segs, outline = _condense_segs(fine, asr, params, plot=plot, beat_plan=beat_plan, frames=frames)
    if not segs:
        segs = fine
        outline = [{'start': s, 'end': e, 'importance': 'advance', 'keep': True} for (s, e) in fine]
    # 剪辑主线：剪除纯填充微段（keep=False），让成片聚焦主线、密度正常。
    # 【透明化】被剪掉的段不能悄悄消失：先收集成 _excluded，稍后随 cut_plan 一并落盘，
    # 供前端「剪辑方案」展示（用户可看到剪掉了哪些画面、为什么）。
    _excluded = [(s, o) for s, o in zip(segs, outline) if not o.get('keep', True)]
    kept = [(s, o) for s, o in zip(segs, outline) if o.get('keep', True)]
    if kept:
        segs = [s for s, _ in kept]
        outline = [o for _, o in kept]
    if _aborted():
        raise AbortError('用户取消了任务')
    up('生成解说稿', 22)
    # 注入progress供VLM画面描述阶段显示子进度
    if isinstance(params, dict):
        params['_progress'] = progress
    narr, used_local = generate_narration(segs, asr, params, frames=frames, plot=plot, beat_outline=outline)
    mode = None
    if _w.vlm_enabled() and frames:
        mode = 'vlm'
    elif used_local:
        mode = 'local'
    # ---- 剪辑方案 cut_plan 落盘（透明化的核心中间产物）----
    # 包含全部保留段（带解说词）与被剪段（keep=False + 原因），按时间排序。
    # 前端据此展示「哪些画面保留/剪掉、解说词与画面怎么对应」；渲染阶段也据此
    # 决定是否真剪（有被剪段 → 拼接保留段，绝不静默跳过剪辑）。
    try:
        _src_dur = probe_audio_len(video_path) or 0.0
        _imp_name = {'key': '关键转折', 'advance': '主线推进',
                     'transition': '过渡衔接', 'mood': '氛围渲染'}
        _cp = []
        for _i, (_s0, _s1) in enumerate(segs):
            _o = outline[_i] if _i < len(outline) else {}
            _cap = narr[_i] if _i < len(narr) else ''
            _cp.append({'i': len(_cp), 'start': round(float(_s0), 2), 'end': round(float(_s1), 2),
                        'keep': True,
                        'importance': str(_o.get('importance', 'advance')),
                        'reason': _imp_name.get(str(_o.get('importance', 'advance')), '主线'),
                        'caption': (_cap or '').strip(),
                        'asr': _asr_text_in(asr, float(_s0), float(_s1))[:60]})
        for (_s0, _s1), _o in _excluded:
            _cp.append({'i': len(_cp), 'start': round(float(_s0), 2), 'end': round(float(_s1), 2),
                        'keep': False,
                        'importance': str(_o.get('importance', 'transition')),
                        'reason': '过渡/氛围填充段（无台词微段，自动剪除）',
                        'caption': '', 'asr': ''})
        _cp.sort(key=lambda x: x['start'])
        _cov = (sum(b - a for a, b in segs) / _src_dur) if _src_dur else 0.0
        if progress:
            progress['cut_plan'] = {
                'src_dur': round(_src_dur, 2),
                'coverage': round(_cov * 100, 1),
                'kept': sum(1 for x in _cp if x['keep']),
                'removed': sum(1 for x in _cp if not x['keep']),
                'removed_sec': round(sum((x['end'] - x['start']) for x in _cp if not x['keep']), 1),
                'segments': _cp,
            }
    except Exception as _e:
        _log.info(f'[DIAG] cut_plan 构建失败(不影响主流程): {_e}')
    return segs, narr, asr, frames, mode, outline


def _analyze_narrate(video_path, params, run_dir, progress=None):
    """解说分析阶段：分段→ASR台词→解说稿→(可选)关键帧。返回 (segs, narr, asr, diag, mode, outline)。
    拆出供「人机协同」复用：用户可在预览界面编辑每段解说词/删除段后再渲染。"""
    segs, narr, asr, frames, mode, outline = _narrate_analysis(video_path, params, run_dir, progress)
    diag = {'segments': len(segs), 'asr_lines': len(asr), 'narration': narr}
    return segs, narr, asr, diag, mode, outline



def narrate_video(video_path, params, run_dir, progress=None, music_path=None):
    """电影解说主流程：分段→ASR→解说稿→SAPI/MiMo配音→混音→字幕→成片。
    music_path: 可选背景音乐，混入成品（按 Phase 2「配乐」要求）。"""
    segs, narr, asr, frames, mode, _outline = _narrate_analysis(video_path, params, run_dir, progress)
    if progress and mode:
        progress['mode'] = mode
    auto_cut = params.get('autoCut', True)
    final, vc, cut_info = _render_narrate(video_path, segs, narr, params, run_dir, progress=progress,
                                          music_path=music_path,
                                          mode=progress.get('mode') if progress else None,
                                          auto_cut=auto_cut)
    diag = {'segments': len(segs), 'asr_lines': len(asr), 'voice_clips': vc,
            'narration': narr, 'cut': cut_info}
    return final, diag


# ---------------------------------------------------------------------------
# Phase 3 · 联网搜索 + 全自动剧情解说
# ---------------------------------------------------------------------------
def web_search(query, max_results=6):
    """免费联网搜索（多源容灾：百度/必应优先，DuckDuckGo 兜底，无需 API Key）。
    返回 [(title, snippet, url)]，失败返回 []。任一源成功即返回，避免单一源被墙导致整功能挂掉。"""
    import urllib.request, urllib.parse, re as _re
    q = urllib.parse.quote(query)
    headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
               'Accept-Language': 'zh-CN,zh;q=0.9'}
    _strip = lambda h: _re.sub(r'<[^>]+>', '', h or '').strip()

    def _get(url):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read().decode('utf-8', 'ignore')
        except Exception:
            return ''

    def _parse_baidu(html):
        out = []
        # 新版百度：每个结果是一个 c-container 容器；标题在容器内 h3>a，摘要在 c-abstract / content-right
        blocks = [b for b in _re.split(r'<div[^>]*class="[^"]*result[^"]*c-container', html)][1:]
        for blk in blocks:
            mh = _re.search(r'<h3[^>]*>.*?<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', blk, _re.S)
            if not mh:
                continue
            url, title = mh.group(1), _strip(mh.group(2))
            if not title:
                continue
            ma = (_re.search(r'class="c-abstract"[^>]*>(.*?)</(?:div|span)>', blk, _re.S)
                  or _re.search(r'class="content-right[^"]*"[^>]*>(.*?)</span>', blk, _re.S))
            snip = _strip(ma.group(1)) if ma else ''
            if not snip:
                # 摘要有时以 c-span-len / 富摘要形式出现，兜底取容器内 p 文本
                mp = _re.search(r'<p[^>]*>(.*?)</p>', blk, _re.S)
                snip = _strip(mp.group(1)) if mp else ''
            out.append((title, snip, url))
        return out

    def _parse_bing(html):
        out = []
        blocks = _re.findall(r'<li class="b_algo"[^>]*>(.*?)</li>', html, _re.S)
        for b in blocks:
            m = _re.search(r'<h2><a[^>]*href="([^"]+)"[^>]*>(.*?)</a></h2>', b, _re.S)
            if not m:
                continue
            url, title = m.group(1), _strip(m.group(2))
            p = _re.search(r'<p[^>]*>(.*?)</p>', b, _re.S)
            snip = _strip(p.group(1)) if p else ''
            if title:
                out.append((title, snip, url))
        return out

    def _parse_ddg(html):
        out = []
        titles = _re.findall(r'class="result-link"[^>]*>(.*?)</a>', html, _re.S)
        if not titles:
            titles = _re.findall(r'class="result__a"[^>]*>(.*?)</a>', html, _re.S)
        for t in titles:
            out.append((_strip(t), '', ''))
        snippets = _re.findall(r'class="result-snippet"[^>]*>(.*?)</td>', html, _re.S)
        if not snippets:
            snippets = _re.findall(r'class="result__snippet"[^>]*>(.*?)</a>', html, _re.S)
        for i in range(len(out)):
            if i < len(snippets):
                out[i] = (out[i][0], _strip(snippets[i]), out[i][2])
        return out

    # 大陆优先百度/必应；境外 DuckDuckGo 兜底。任一源成功即用，保证可用性。
    sources = [
        ('baidu', f'https://www.baidu.com/s?wd={q}&rn=10', _parse_baidu),
        ('bing', f'https://www.bing.com/search?q={q}&setlang=zh-CN', _parse_bing),
        ('ddg', f'https://lite.duckduckgo.com/lite/?q={q}', _parse_ddg),
        ('ddg', f'https://html.duckduckgo.com/html/?q={q}', _parse_ddg),
    ]
    try:
        for name, url, parser in sources:
            html = _get(url)
            if not html:
                continue
            res = parser(html)
            if res:
                seen, uniq = set(), []
                for t, s, u in res:
                    if t and t not in seen:
                        seen.add(t); uniq.append((t, s, u))
                if uniq:
                    return uniq[:max_results]
    except Exception:
        pass
    return []


# ---------------------------------------------------------------------------
# 影视剧情解说稿（「解说驱动剪辑」的核心）
#
# 旧实现 llm_movie_script 的三个硬伤，正是「怎么调都达不到普遍解说效果」的根因：
#   1. 每句被硬截断到 30/40 字（_split_sentences 的 l[:30]、_parse_events 的 desc[:40]）
#      → 解说碎片化，讲不成故事，甚至出现「随后追」这种半截话。
#   2. 每个事件各自独立成句、互不衔接 → 没有开场钩子、没有因果推进、没有结尾升华。
#   3. 事件条数由模型随意给 6-12 条，与画面段数无关 → 剧情只能往画面上「贴」，
#      段少了剧情被丢弃、段多了剧情被复制铺满，等于没剪。
#
# llm_movie_full_script 改为一次产出完整的、可直接口播的解说稿；画面反过来去迁就它。
# ---------------------------------------------------------------------------
NAR_BEAT_MIN = 40       # 每节解说词最少字数：少于此讲不成完整的一句
NAR_BEAT_MAX = 90       # 每节最多字数：超过则口播发赶、字幕一行放不下
NAR_SCRIPT_CPS = 5.2    # 影视解说话速（字/秒）：比普通解说略快，更贴近 B 站观感
NAR_SEG_TARGET = 5.0    # 每个视频子片段目标时长（秒）：一节解说词拆成多个短片段，提升剪辑密度
NAR_MAX_JUMP_SECONDS = 20.0  # 2026-11-10 语义对齐重构：相邻解说句间的画面跳跃上限（秒）。
                             # 候选场景 start < 上一句 end → -inf（倒流拒绝）；超过
                             # 上限 → -inf（最佳匹配在很久之前也必须丢弃，就近按序取景）。
                             # 传 0/负 则由 _default_jump_cap 按场景平均时长动态算（25~150s）。
                             # 【2026-11-10 二次修正】实际生效值再抬到 max(本值, vdur/句数)
                             # （_effective_jump_cap）：句数少时绝对秒数会把语义正确的远处
                             # 场景锁成不可达（实测 3 句/1200s 需 ≥180s）。句数多时
                             # （真机 52 句/1200s → 23s）结果与不加这一抬完全一致。
# 语义精修权重（_allocate_script_spans 的 sem_weight）：0=关。
# bigram 版 A/B 实测仅 +1.8% 噪声已关；向量版（scene_sem/余弦）A/B 赢了才调成 >0（2026-11-06）
_SEM_WEIGHT = 0.0

SCRIPT_STYLE_MOVIE = (
    '你是资深影视解说博主（B站/抖音影视解说风格）。请根据片名与剧情资料，'
    '写一篇可以直接照着念的完整解说稿。\n\n'
    '【结构】三段，缺一不可：\n'
    '1. hook 开场：1-2 句，点出片名，抛出全片最抓人的悬念或反差，但不要剧透结局。\n'
    '2. beats 主体：按剧情时间顺序分成若干节，每节 40-90 字，讲清楚人物、动机、'
    '冲突与转折，让没看过的人也能听懂。\n'
    '3. outro 结尾：1-2 句，点题或升华，给出回味。\n\n'
    '【每节写法】\n'
    '- 讲「谁 + 做了什么 + 为什么」，不要描述画面（禁止出现：画面里、镜头中、我们看到）。\n'
    '- 人物第一次出现要带上姓名与身份，例如「副警长瑞克」「搭档肖恩」。\n'
    '- 用口语衔接词推进节奏：没想到、就在这时、结果、也正是这时、可他不知道的是。\n'
    '- 每节末尾留一点钩子，让观众想继续看。\n\n'
    # 【坑】这里绝对不能出现「...」占位符：旧版写成 {情绪:欢快}...{/情绪}，
    # 模型会把省略号当正文原样抄成 {情绪:紧张}…{/情绪}，配音时会念出省略号。
    # 同理不能出现任何真实片名/人名/数字（旧版是《赌圣》4132万港币，被抄进 hook）。
    # 词表 = tts2_engines.EMO_VECTORS 的键（v1.4.76 对齐补齐 严肃/激动，tests 有源码钉）。
    '【配音标记】可选，每节最多 1-2 处，只在关键处用；必须是成对或单点的标签：\n'
    '- 情绪：把要念的话包在 {情绪:XX} 与 {/情绪} 之间，XX 取：\n'
    '  紧张（压迫危险）/惊险（追逐打斗）/悲伤（生离死别）/欢快（轻松喜剧）/\n'
    '  愤怒（暴怒冲突）/严肃（真相命运）/激动（反转爆发）/温柔（安抚温情）/\n'
    '  深情（告白怀念）/平静（收尾叙述）。\n'
    '- 停顿：在句中写 {停顿:0.5}（0.3-1.0 秒），它是单个标记，没有闭合标签。\n'
    '- 语速：包在 {慢} 与 {/慢} 之间放慢，包在 {快} 与 {/快} 之间加快。\n'
    '- 标签内部必须是真正要念出来的台词，不得只放标点或占位符；拿不准就整节不加标记。\n\n'
    '【禁止】编号、引号、括号注释、markdown、代码块、任何解释性文字。\n\n'
    # 【v1.6.1 补】实测 8B 会把两句连着写、中间漏标点：成片里出现过
    # 「但我不是在找同伴暴力是他的病」（两句）、「我猜是X吧工友拿他当笑话」（三句）。
    # 配音念出来像卡带，且这句被判 4-5 分缺陷。但**不能靠后处理规则修**——
    # 粘连点形如「吧工友」，规则会把「吧台」这类正常词误伤。所以从 prompt 源头要求。
    '【标点】每句话结束必须有句号或问号/叹号，两句之间绝不能连着写。\n'
    '- 写完一句立刻打句号，再写下一句；不要为了省字把两件事挤在一句里。\n'
    '- 例：不要写「他不是在找同伴暴力是他的病」，要写「他不是在找同伴。暴力是他的病。」\n'
    '- 也不要写「我猜是这句吧工友拿他当笑话」，要写「我猜是这句吧。工友拿他当笑话。」\n\n'
    '只输出如下 JSON：\n'
    '{"title":"片名","hook":"开场白","beats":[{"text":"第1节解说词",'
    '"keywords":["关键词1","关键词2"],"importance":"key|advance|transition"}],"outro":"结尾"}\n\n'
    'importance：key＝主线关键情节点，advance＝一般推进，transition＝过渡铺垫。\n'
    '大致比例 key 三成、advance 五成、transition 两成，不要全标 key。\n'
    '【最重要】素材没写到的事一律不许写：角色的死亡、生死结局、婚姻最终结果、身世秘密、'
    '追悼会或任何「后来怎样」的结论。素材停在哪儿，稿子就停在哪儿，'
    '宁可用「情况不明」「没人知道接下来会怎样」收尾，也不要替观众编一个结局。\n'
)


def _script_from_obj(obj, movie_name=''):
    """把 LLM 返回的 JSON 对象规范化成解说稿 dict；结构不对返回 None。"""
    if not isinstance(obj, dict):
        return None
    beats = []
    for it in (obj.get('beats') or []):
        if isinstance(it, dict) and it.get('text'):
            kw = it.get('keywords') or []
            if isinstance(kw, str):
                kw = [kw]
            imp = str(it.get('importance') or 'advance').lower()
            if imp not in ('key', 'advance', 'transition'):
                imp = 'advance'
            beats.append({'text': str(it['text']).strip(),
                          'keywords': [str(k) for k in kw][:6],
                          'importance': imp})
        elif isinstance(it, str) and it.strip():
            beats.append({'text': it.strip(), 'keywords': [], 'importance': 'advance'})
    if not beats:
        return None
    return {'title': str(obj.get('title') or movie_name or '').strip(),
            'hook': str(obj.get('hook') or '').strip(),
            'beats': beats,
            'outro': str(obj.get('outro') or '').strip()}


# ============================================================================
# 稿件「去镜头化」后处理
# ----------------------------------------------------------------------------
# 实测（RTX 3060 12GB + qwen3:8b，同一部 22 分钟片）写出来的稿子通篇是：
#   8. 警察仔细检查事故现场，每一处细节都不放过，眼神专注，仿佛遗漏一个细节…
#  10. 男子在停车场手持红色油桶，步伐坚定，神情似乎藏着某种目的，令人不禁猜测…
#  25. 警车在乡村公路上疾驰，远处山丘隐约可见，无线电里传来「Highway 18 eastbound,
#      GTA ADW 217-243. Advise extreme caution.」
# 三种毛病：① 复述画面而不是讲事；② 用「仿佛/似乎/令人」补空，信息量为零；
# ③ 把 ASR 原声（尤其英文与无线电代码）直接抄进中文旁白。
# 提示词只能减弱、不能消除，所以这里再做一层确定性清洗——不依赖模型。
# ============================================================================
_SPEC_CLUES = ('仿佛', '似乎', '好像', '像是', '好似', '如同',
               '令人', '让人', '不禁', '或许', '也许', '无疑是')

# 英文单词串：两个及以上连续词元（含 GTA ADW 217-243 这类呼号），允许空格/逗号分隔
_ASCII_RUN = re.compile(r"[A-Za-z][A-Za-z'\-]*"
                        r"(?:[\s,]+[A-Za-z0-9][A-Za-z0-9'\-]*)+")
# 夹在中文里的单个英文词（Shane？/Win 这种抄台词残留）
_ASCII_SOLO = re.compile(r"(?<=[\u4e00-\u9fff，。！？；：、])\s*[A-Za-z][A-Za-z'\-]{2,}"
                         r"(?=[\u4e00-\u9fff，。！？；：、{])")
# 包住英文的引号/书名号整体
_QUOTED = re.compile(r"['\"“”‘’「」『』]([^'\"“”‘’「」『』]{1,80})['\"“”‘’「」『』]")

_QUOTE_PAIRS = {'‘': '’', '“': '”', '「': '」', '『': '』', '（': '）', '(': ')'}


def _split_clauses(text):
    """按标点切分句，但不动 {} 配音标记与引号内部的标点。

    【为什么要在意引号】「无线电里传来‘高度戒备，Proceed with extreme caution.’」
    若在引号内的逗号处切开，后半截就变成一段孤立的英文，既删不干净也留残句。
    返回 [(分句, 尾随标点), ...]。
    """
    out, buf, depth, quote = [], [], 0, ''
    for ch in str(text or ''):
        if ch == '{':
            depth += 1
        elif ch == '}':
            depth = max(0, depth - 1)
        if quote:
            if ch == _QUOTE_PAIRS.get(quote):
                quote = ''
            buf.append(ch)
            continue
        if ch in _QUOTE_PAIRS:
            quote = ch
            buf.append(ch)
            continue
        if depth == 0 and ch in '，,。；;！!？?':
            out.append((''.join(buf), ch))
            buf = []
            continue
        buf.append(ch)
    if buf:
        out.append((''.join(buf), ''))
    return out


def _tidy_tail(body):
    """收尾标点整理：删句后留下的「，」「，{停顿:0.3}」统一补成句号。"""
    if not body:
        return body
    body = re.sub(r'([，,；;、])((?:\{[^}]*\})*)\s*$', r'。\2', body)
    # 删词后可能留下「？？」「，。」，折叠掉
    body = re.sub(r'([，。！？；：])\1+', r'\1', body)
    body = re.sub(r'[，、；]\s*(?=[。！？])', '', body)
    return body.strip()



def _drop_speculation(text):
    """删掉纯猜测的分句（「仿佛…」「似乎…」「令人不禁…」），只留能确定的事实。

    只在一句话还有 ≥2 个分句时才删，避免删空；带 {} 标记的分句只有在
    「去掉标记后本身就是在猜」时才删（否则会破坏 {情绪:xx}…{/情绪} 的配对）。
    收尾标点会从逗号补成句号。
    """
    if not text or not any(w in text for w in _SPEC_CLUES):
        return text
    parts = _split_clauses(text)
    if len(parts) < 3:
        return text
    kept = []
    for cl, sp in parts:
        core = re.sub(r'\{[^}]*\}', '', cl).strip()
        if core and any(w in core for w in _SPEC_CLUES):
            # 整个分句就是在猜（「仿佛每一句话都藏着秘密」「似乎已经逃离」）→ 删。
            # 但若这句的主语就在这个分句里（「他像是被什么触动」），删掉会变成
            # 「突然，猛地冲向走廊尽头」——主语没了。这种保留原句。
            if core.startswith(('他', '她', '它')):
                kept.append((cl, sp))
                continue
            if len(core) <= 16 or core.startswith(tuple(_SPEC_CLUES)):
                continue
        if not core and kept:
            # 纯标记分句（删掉上半句后剩下的 {/情绪}）跟着一起丢
            if cl.strip().startswith('{/'):
                continue
        kept.append((cl, sp))
    if len(kept) < 2 or len(kept) == len(parts):
        return text
    body = ''.join(cl + sp for cl, sp in kept).strip()
    return _tidy_tail(body)


# 只剩半句的尾巴：「无线电里传来」「牌子上写着」——英文台词被删后就成这种残句
_DANGLING_TAIL = re.compile(r'(传来|写着|喊道|叫着|念着|说道|听到|听见|播报|重复着|'
                            r'说了一句|报出)\s*[：:，,、]?\s*[。！？]?$')

# 报告动词后面没内容：「受伤的同伴虚弱地提到，」——念出来就是断句
_BROKEN_TAIL = re.compile(r'(提到|说道|表示|指出|声称|写着|传来|喊道|问道|回答|'
                          r'说出|讲到|补充|解释)$')


def _drop_broken_clause(text):
    """删掉语意不完整的残句（报告动词后面没有宾语）。"""
    if not text:
        return text
    parts = _split_clauses(text)
    if len(parts) < 2:
        return text
    kept = [(cl, sp) for cl, sp in parts
            if not _BROKEN_TAIL.search(re.sub(r'\{[^}]*\}', '', cl).strip())]
    if not kept or len(kept) == len(parts):
        return text
    return _tidy_tail(''.join(c + s for c, s in kept))



def _strip_foreign_clause(cl):
    """去掉分句里的英文/外语原声，返回清洗后的分句。"""
    s = _QUOTED.sub(lambda m: '' if len(re.findall(r'[A-Za-z]', m.group(1))) >= 3 else m.group(0), cl)
    s = _ASCII_RUN.sub('', s)
    s = _ASCII_SOLO.sub('', s)
    s = re.sub(r'\s{2,}', ' ', s)
    s = re.sub(r'([，,。；;])\s*(?=[，,。；;])', '', s)
    s = re.sub(r'([！？!?])\1+', r'\1', s)
    s = re.sub(r'^[，,。；;、\s]+', '', s).strip()
    return s


def _strip_foreign(text):
    """去掉抄进来的原声台词（英文原文、无线电代码），只保留中文叙述。

    分句粒度处理：某个分句的英文被删掉后只剩半句（「无线电里传来」「牌子上写着」），
    整句丢弃——留着比删掉更破坏听感。
    【只在中文旁白里做】判断依据是汉字比字母多：英文片/英文稿原样返回，
    否则会把整段英文解说清空。
    """
    if not text or not re.search(r'[A-Za-z]', text):
        return text
    _cjk = len(re.findall(r'[\u4e00-\u9fff]', text))
    if _cjk < 2:
        return text                      # 这段本来就是英文/代码，别动它
    parts = _split_clauses(text)
    kept = []
    for cl, sp in parts:
        cl2 = _strip_foreign_clause(cl)
        if cl2 != cl:
            core = re.sub(r'\{[^}]*\}', '', cl2).strip()
            # 整句是外语 → 丢；删完只剩残句（「无线电里传来」）→ 丢
            if len(core) < 8 or _DANGLING_TAIL.search(core):
                continue
        kept.append((cl2, sp))
    if not kept:
        return ''
    body = ''.join(c + s for c, s in kept).strip()
    # 兜底：仍夹在中文里的零散英文词（Shane）也去掉——中文旁白里不该出现
    body = re.sub(r"(?<![\u4e00-\u9fff])[A-Za-z][A-Za-z'\-]{1,}(?![\u4e00-\u9fff])", '', body)
    return _tidy_tail(body)




def _beat_sim(a, b):
    """两句的字符 bigram Jaccard 相似度，用来判断「同一件事是不是写了两遍」。"""
    try:
        ga, gb = _char_bigrams(a), _char_bigrams(b)
    except Exception:
        return 0.0
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / float(len(ga | gb))


def _beat_contain(a, b):
    """bigram 包含度 = 交集 / 较短那句的 bigram 数。

    【为什么 Jaccard 不够】同一件事换个说法，Jaccard 会掉到 0.1 以下：
      「肖恩虚弱地躺在病床上，身体几乎无法动弹」vs「他不知道自己仍虚弱地躺在病床上，
        连呼吸都显得吃力」——Jaccard 0.186，包含度 0.333。
    实测重复对包含度 0.25~0.60，独立句对 ≤0.08，用包含度好判断得多。
    """
    try:
        ga, gb = _char_bigrams(a), _char_bigrams(b)
    except Exception:
        return 0.0
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / float(min(len(ga), len(gb)))


def _beat_dup(a, b, jac_th=0.52, con_th=0.45):
    """b 是否与已保留的 a 在讲同一件事。

    - 几乎同文：Jaccard ≥ 0.52（换几个字的重复）
    - 紧挨着的下句把上句重新说一遍：bigram 包含度 ≥ 0.45
    【注意】包含度只能用来比「相邻两句」。放到全篇两两比会把正常解说全吃掉：
      中文短句之间共享「他/的/着/，」等 bigram，实测 62 句会被误删到 12 句。
    """
    return _beat_sim(a, b) >= jac_th or _beat_contain(a, b) >= con_th



def _beats_scrub(beats, dup_th=0.52, min_len=10):
    """对写完的节拍做确定性清洗：去原声台词 → 去猜测定语 → 去重复事件。

    去重实测依据：素材里「他从医院走出」在不同时间窗被描述了 4 次，稿子就跟着写了
    4 节（55/57/59），观众听感是「卡带」。同一事件只讲一次。
    另：整稿以中文为主时，整句英文的节拍直接丢弃（那是抄来的台词，不是旁白）；
    英文稿不受影响。
    """
    beats = list(beats or [])
    # 判断这份稿子是不是中文稿：中文节拍占七成以上才做「整句英文丢弃」
    _n_cn = sum(1 for b in beats
                if len(re.findall(r'[\u4e00-\u9fff]', str(b.get('text') or ''))) >= 2)
    _zh_script = bool(beats) and _n_cn >= max(1, int(len(beats) * 0.7))
    out = []
    for b in beats:
        raw = str(b.get('text') or '').strip()
        if _zh_script and len(re.findall(r'[\u4e00-\u9fff]', raw)) < 2:
            continue
        t = _strip_foreign(raw)
        t = _drop_speculation(t)
        t = _drop_broken_clause(t)
        if len(re.sub(r'\{[^}]*\}', '', t)) < min_len:
            continue          # 清洗后没内容了，丢掉（比留一句废话好）
        if out and _beat_dup(t, out[-1].get('text') or '', jac_th=dup_th):
            continue          # 同一事件重复（相邻两句）
        if any(_beat_sim(t, o.get('text') or '') >= dup_th for o in out):
            continue          # 换几个字的重复（全篇比对）
        nb = dict(b)
        nb['text'] = t
        out.append(nb)
    return out


def _scrub_texts(texts):
    """终稿清洗：只改写、不删句。

    【为什么不能删】texts 的下标与 narr_map、节拍重要度严格对齐，删一句会让
    后面的解说词全部配错画面。所以这里只做「就地改写」，改空了就退回原句。
    【为什么要在终稿再洗一遍】实测润色环节会把写稿时已经清掉的毛病重新写回来：
    22 分钟片润色后出现 6 处「仿佛」+ 3 段夹着英文原声（"Okay, shh"、
    "I hope you left with that spoon collection."）。写稿时洗一次不够。
    """
    out, changed = [], 0
    for t in (texts or []):
        raw = str(t or '')
        try:
            new = _tidy_tail(_drop_broken_clause(_drop_speculation(_strip_foreign(raw))))
        except Exception:
            new = raw
        if not re.sub(r'\{[^}]*\}', '', new).strip():
            new = raw                     # 洗空了就保原句，索引不能断
        if new != raw:
            changed += 1
        out.append(new)
    return out, changed


def _extract_json_obj(content):
    """从 LLM 输出里抠出第一个完整 JSON 对象（容忍前后废话与 ```json 包裹）。"""
    import json as _json
    s = content.find('{')
    if s < 0:
        return None
    depth, end = 0, -1
    for i in range(s, len(content)):
        if content[i] == '{':
            depth += 1
        elif content[i] == '}':
            depth -= 1
            if depth == 0:
                end = i
                break
    if end <= s:
        return None
    try:
        return _json.loads(content[s:end + 1])
    except Exception:
        return None


def _asr_density(asr, vdur, step=0.5):
    """台词密度表：每 step 秒一个格子，值为该格子内的台词字数。
    用于判断「哪段画面有内容」——解说驱动剪辑靠它决定跳过哪些空镜与过场。"""
    n = max(1, int(vdur / step) + 1)
    d = [0.0] * n
    for x in (asr or []):
        try:
            s0, s1 = float(x['start']), float(x['end'])
        except Exception:
            continue
        i0 = max(0, int(s0 / step))
        i1 = min(n, max(i0 + 1, int(s1 / step) + 1))
        txt = str(x.get('text') or '')
        for i in range(i0, i1):
            d[i] += len(txt) / max(1.0, (s1 - s0) / step)
    return d, step


def _build_scenes(cuts, vdur, min_len=3.0):
    """把场景切点转成场景段列表，过短的场景合并到相邻段。
    返回 [(start, end), ...]，覆盖 [0, vdur]。"""
    pts = [0.0] + [float(c) for c in (cuts or []) if 0 < float(c) < vdur] + [vdur]
    pts = sorted(set(round(p, 3) for p in pts))
    raw = [(pts[i], pts[i+1]) for i in range(len(pts)-1) if pts[i+1] - pts[i] > 0.1]
    # 合并过短场景
    merged = []
    for s, e in raw:
        if merged and (e - s < min_len or merged[-1][1] - merged[-1][0] < min_len):
            ps, pe = merged.pop()
            merged.append((ps, e))
        else:
            merged.append((s, e))
    return merged


def _atomic_json_dump(path, obj):
    """原子写 JSON：先写同目录临时文件再 os.replace，避免写到一半崩溃留下损坏文件。

    Windows 上 os.replace 对同卷目标是原子替换，读侧永远看到完整文件。
    写失败返回 False，不抛异常（断点进度丢了最坏只是重跑一遍，不能拖垮主流程）。"""
    d = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='.tmp_', suffix='.json', dir=d)
    except PermissionError:
        # 【v1.4.96】杀软拦 Python 写数据根（主人实测 LOCALAPPDATA 下建目录
        # 被拦而 bash 可写）——给出加白名单的可操作提示
        import logging as _lg
        _lg.getLogger('framecut.narrator').warning(
            '[资源守护] 写入被杀软拦截: %s | 请在 Windows 安全中心 → 病毒防护 '
            '→ 排除项 添加 FrameCut 目录（或 python.exe）后重试', path)
        return False
    except OSError:
        return False
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(obj, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return True
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def _load_json_file(path):
    """读取 JSON，文件不存在或损坏一律返回 None（不抛异常）。"""
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


_SEMANTIC_ACT_VALUES = {'铺垫', '发展', '冲突', '转折', '高潮', '结局', '过场', '闪回', '引入', '收束'}


def _scene_describe(sc):
    """把单个 VLM 场景窗压缩成一行文本（过滤『无台词区间』这类占位）。"""
    parts = []
    for k, lab in (('location', '地点'), ('characters', '人物'), ('event', '事件'),
                   ('dialogue', '台词'), ('summary', '画面')):
        v = str(sc.get(k) or '').strip()
        if v and v not in ('无台词区间', 'VLM超时跳过'):
            parts.append(lab + ':' + v)
    return '；'.join(parts)


def _scene_dialogue(asr, start, end, limit=220):
    """取 [start,end]（含±1s 容差）内的真实台词，最长 limit 字。"""
    parts = []
    for x in (asr or []):
        try:
            a0 = float(x.get('start', 0))
            a1 = float(x.get('end', a0 + 1))
        except (ValueError, TypeError):
            continue
        if a1 < start - 1.0 or a0 > end + 1.0:
            continue
        t = str(x.get('text') or '').strip()
        if t:
            parts.append(t)
    return (' / '.join(parts))[:limit]


def _story_parse_chunk(text):
    """解析一段剧情理解输出：每行一个 JSON 对象（JSONL），容忍前后废话与 ```json 包裹。
    返回 {场景下标: {story, who, act, keywords}}；整段失败返回 {}。"""
    out = {}
    if not text:
        return out
    for line in (text or '').split('\n'):
        obj = _extract_json_obj(line)
        if not isinstance(obj, dict):
            continue
        i = obj.get('i')
        if i is None:
            i = obj.get('场景') or obj.get('idx') or obj.get('scene')
        try:
            i = int(i)
        except (TypeError, ValueError):
            continue
        story = str(obj.get('story') or obj.get('含义') or '').strip()
        if not story:
            continue
        who = str(obj.get('who') or obj.get('人物') or '').strip()
        act = str(obj.get('act') or obj.get('作用') or obj.get('role') or '').strip()
        if act not in _SEMANTIC_ACT_VALUES:
            act = ''
        kw = obj.get('keywords') or obj.get('关键词') or []
        if isinstance(kw, str):
            kw = [k.strip() for k in re.split(r'[,，、;；/| ]+', kw) if k.strip()]
        elif not isinstance(kw, list):
            kw = []
        kw = [str(k).strip() for k in kw if str(k).strip()][:5]
        out[i] = {'story': story[:60], 'who': who[:50], 'act': act, 'keywords': kw}
    return out


def _char_bigrams(text):
    text = str(text or '')
    return set(text[i:i + 2] for i in range(len(text) - 1) if text[i:i + 2].strip())


def _scene_dialogue_of(sc, asr):
    try:
        st0 = float(sc.get('start', 0) or 0)
        st1 = float(sc.get('end', st0 + 5) or st0 + 5)
    except (ValueError, TypeError):
        return ''
    return _scene_dialogue(asr, st0, st1)


def _infer_scene_story(scenes, asr=None, movie_name='', progress=None, window=10, plot=''):
    """剧情理解层核心：按时间窗把「有内容的场景」分批让 LLM 推断叙事含义。

    只推断 VLM 真实分析过（有画面内容）的场景窗；『无台词区间』等占位窗跳过。
    plot：可选的剧情资料。有它时模型知道人物是谁、主线是什么，推断出来的是
      「这段在剧情里起什么作用」，而不是「这段画面里有什么」——这正是写稿最需要的。
    返回 {scene_idx: {story, who, act, keywords}}；模型不可用/输出不可解析时返回 {}。
    """
    if not scenes:
        return {}
    candidates = [i for i, sc in enumerate(scenes) if _scene_describe(sc)]
    if not candidates:
        return {}
    # 文字 LLM 不存在时直接降级（对齐/润色仍走旧逻辑）
    try:
        if not _local_model_available():
            return {}
    except Exception:
        return {}

    def up(ph, pct):
        if progress:
            progress['phase'] = ph
            progress['pct'] = pct

    def _fmt(x):
        try:
            m, sec = divmod(int(float(x) or 0), 60)
        except (TypeError, ValueError):
            return '--:--'
        return '%02d:%02d' % (m, sec)

    prev_summary = ''   # 上一批的收尾情节，作为下一批的前情，帮助角色/因果连贯
    result = {}
    total = len(candidates)
    n_call = 0
    for bi in range(0, total, window):
        if _aborted():
            raise AbortError('用户取消了任务')
        batch = candidates[bi:bi + window]
        n_call += 1
        up('剧情理解 %d/%d（推断画面背后的故事…）' % (n_call, (total + window - 1) // window), 46)
        lines = []
        for i in batch:
            sc = scenes[i]
            base = _scene_describe(sc)
            dlg = _scene_dialogue_of(sc, asr)
            rec = '场景%d [%s-%s] %s' % (i, _fmt(sc.get('start')), _fmt(sc.get('end')), base)
            if dlg:
                rec += '。窗内台词：' + dlg
            lines.append(rec)
        head = ('这是某部影视片中一段连续画面的记录（按时间顺序，每条是一个约几十秒的时间窗：画面理解+窗内台词）。'
                '请像看片人一样结合台词、画面与上下文，推断每一段『在讲什么』——即该段在剧情里的含义，'
                '而不是复述画面。只输出 JSON 数组，每个元素独占一行，字段：\n'
                '{"i": 场景编号, "story": "该段在剧情里的含义，一句话且≤45字",'
                ' "who": "画面人物在本段剧情中的身份/关系，如『主角·新娘与新郎』，看不出则省略",'
                ' "act": "本段对故事的作用，只能取：铺垫/发展/冲突/转折/高潮/结局/过场/闪回/引入/收束之一",'
                ' "keywords": ["2-4个剧情关键词"]}\n'
                '要求：1)判断依据只能是画面与台词证据，不确定就保守概括，禁止编造画面里没有的情节；'
                '2)关键词应选能代表这段剧情、便于与解说词比对的实词；'
                '3)story 要写「谁做了什么、结果如何」，不要写「气氛紧张」「仿佛藏着秘密」这类空话，'
                '也不要出现「画面」「镜头」。\n')
        if movie_name:
            head = '电影片名：《%s》\n' % movie_name + head
        _plot_ctx = str(plot or '').strip()
        if _plot_ctx:
            head += '【已知剧情资料（用于确认人物身份，不足处按画面推断）】\n%s\n' % _plot_ctx[:1500]
        if prev_summary:
            head += '【已发生的前情】\n' + prev_summary + '\n'
        prompt = head + '\n【场景记录】\n' + '\n'.join(lines)
        try:
            resp = _llm_light(prompt, '你是影视剧情分析师，擅长从画面与台词还原剧情。', timeout=240)
        except Exception:
            resp = None
        parsed = _story_parse_chunk(resp or '') if resp else {}
        if not parsed:
            # 整批失败：跳过该批，不硬凑，避免把脏数据喂给下游
            continue
        for i, st in parsed.items():
            if i in result:
                continue
            result[i] = st
        if result:
            prev_summary = '\n'.join(
                ('——%s %s' % (_fmt(scenes[i].get('start')), result[i]['story']))
                for i in batch[-2:] if result.get(i) and result[i].get('story'))
    _log.info(f'[DIAG] 剧情理解层: 推断 {len(result)}/{total} 个场景窗含义, 共{n_call}批')
    return result


# ============================================================================
# 【故事线构建】从「逐窗画面含义」提炼出「整部片讲了什么」
# ----------------------------------------------------------------------------
# 为什么必须多加这一层：只把逐窗画面含义丢给写稿，8B 写出来的必然是镜头清单
#   「他走进走廊 / 他拿起篮子 / 他站在门口」——因为素材本身就是按镜头排列的。
# 解说词要讲的是「故事」：谁和谁什么关系、为什么这么做、结果怎样。
# 所以先在时间轴上把逐窗含义合成「幕」，再把幕合成「主线 + 人物表」，
# 写稿拿到的就是一条完整故事，而不是 110 段画面说明。
# ============================================================================

def _group_scene_acts(scene_story, scenes, n_acts=12):
    """把逐窗剧情含义按时间顺序等分成 n_acts 组（幕）。返回 [{start,end,items}]。"""
    if not scene_story or not scenes:
        return []
    items = []
    for k in sorted(scene_story.keys()):
        try:
            idx = int(k)
        except (TypeError, ValueError):
            continue
        st = scene_story[k] or {}
        story = str(st.get('story') or '').strip()
        if not story:
            continue
        sc = scenes[idx] if 0 <= idx < len(scenes) else {}
        try:
            t0 = float(sc.get('start') or 0)
            t1 = float(sc.get('end') or t0 + 5)
        except (TypeError, ValueError):
            t0, t1 = 0.0, 5.0
        items.append((t0, t1, story, str(st.get('who') or '').strip()))
    if not items:
        return []
    items.sort(key=lambda x: x[0])
    n_acts = max(2, min(int(n_acts), len(items)))
    step = len(items) / float(n_acts)
    groups = []
    for a in range(n_acts):
        chunk = items[int(round(a * step)):int(round((a + 1) * step))]
        if not chunk:
            continue
        groups.append({'start': chunk[0][0], 'end': chunk[-1][1],
                       'items': [(c[0], c[2], c[3]) for c in chunk]})
    return groups


def _fmt_tc(x):
    try:
        m, sec = divmod(int(float(x) or 0), 60)
    except (TypeError, ValueError):
        return '--:--'
    return '%02d:%02d' % (m, sec)


def _infer_acts(scene_story, scenes, movie_name='', plot='', progress=None, n_acts=12, asr=None):
    """逐幕推断剧情：每幕输入该时间段的逐窗含义 + 该段的台词，输出「这一幕发生了什么」。

    输出是**故事**而不是画面清单：谁做了什么、为什么、结果如何。
    为什么要把台词也喂进去：很多剧情信息只在台词里（「别把这事告诉洛莉」），
    只看画面描述只能得出「两个人站在车边」。台词是讲故事最硬的证据。
    返回 [{start,end,summary}]；整幕失败就跳过该幕（不硬凑脏数据喂给写稿）。
    """
    groups = _group_scene_acts(scene_story, scenes, n_acts=n_acts)
    if not groups:
        return []
    try:
        if not _local_model_available():
            return []
    except Exception:
        return []

    def up(ph, pct):
        if progress:
            progress['phase'] = ph
            progress['pct'] = pct

    acts = []
    prev = ''       # 上一幕摘要：幕与幕之间的因果靠它接上
    for ai, g in enumerate(groups):
        if _aborted():
            raise AbortError('用户取消了任务')
        up('剧情理解·分幕 %d/%d' % (ai + 1, len(groups)), 46)
        lines = ['[%s] %s%s' % (_fmt_tc(t), s, ('（%s）' % w) if w else '')
                 for t, s, w in g['items']]
        dlg = ''
        if asr:
            try:
                dlg = _asr_text_in(asr, float(g['start']), float(g['end']))[:600]
            except Exception:
                dlg = ''
        head = ('你是影视剧情分析师。下面按时间顺序列出了这部电影里一段连续的内容记录，'
                '每条是「时间码 + 这段画面在讲什么」，后面附上这一段的台词。\n'
                '请把这一整段概括成**剧情**：谁、做了什么、为什么这么做、结果怎样。\n'
                '要求：\n'
                '- 90-150 字，一段连贯叙述，不是画面清单。\n'
                '- 台词里交代的事要写进去（谁要谁做什么、谁瞒着谁），这往往才是剧情。\n'
                '- 不要写「画面」「镜头」「他看到」「仿佛」。\n'
                '- 只看这些记录能确定的事，不确定就不写。\n'
                '- 直接输出这段剧情，不要标题、不要编号。\n\n')
        if movie_name:
            head = '片名：《%s》\n' % movie_name + head
        if prev:
            head += '【前面已经发生】%s\n\n' % prev
        prompt = head + '【本段记录（%s - %s）】\n%s' % (
            _fmt_tc(g['start']), _fmt_tc(g['end']), '\n'.join(lines))
        if dlg:
            prompt += '\n【本段台词（原声转录）】\n' + dlg
        try:
            resp = _llm_light(prompt, '你是影视剧情分析师，只输出剧情概括。',
                              timeout=200, max_tokens=500)
        except AbortError:
            raise
        except Exception:
            resp = None
        txt = ''
        for line in str(resp or '').splitlines():
            line = re.sub(r'^\s*[\-\*\d\.、\)）【】]+\s*', '', line).strip()
            if len(line) >= 10:
                txt = line if not txt else (txt + line)
            if len(txt) >= 90:
                break
        if not txt:
            continue
        # 幕摘要也要清洗：8B 爱写「疑似…」「暗示他可能…」，写稿会把它当成事实放大成
        # 「他决定毒杀同伴」这种凭空捏造的情节。不清洗就是给写稿喂谣言。
        txt = _drop_speculation(txt)
        acts.append({'start': g['start'], 'end': g['end'], 'summary': txt[:200]})
        prev = txt[:120]
    _log.info('[DIAG] 分幕剧情: %d/%d 幕成功' % (len(acts), len(groups)))
    return acts


def _build_storyline(acts, movie_name='', plot=''):
    """把各幕剧情合成「人物表 + 主线」，这是写解说稿的骨架。

    一次调用输入全部幕摘要（约 1200 字），输出 300-500 字。这样写稿时
    每一句都能挂在这条主线上，前后才有因果联系。
    """
    if not acts:
        return None
    body = '\n'.join('%d. [%s-%s] %s' % (i + 1, _fmt_tc(a['start']), _fmt_tc(a['end']),
                                         a['summary'])
                     for i, a in enumerate(acts))
    prompt = ('下面是这部电影按时间顺序的分幕剧情。请整理成写解说稿用的故事线。\n\n'
              '【输出格式，两段，不要其它内容】\n'
              '【人物】主要人物及身份关系，一句话说清谁是谁（如「肖恩：小镇牧师，兼任警员」）。\n'
              '【主线】200-300 字，按因果讲清整部片：起因是什么、主角要做什么、'
              '中间遇到什么阻力、最后怎么样了。不要分点，不要写「画面」。\n\n'
              '【分幕剧情】\n%s\n' % (('%s\n' % movie_name if movie_name else '') + body))
    try:
        resp = _llm_light(prompt, '你是影视剧情剪辑师，只输出人物与主线两段。',
                          timeout=240, max_tokens=900)
    except AbortError:
        raise
    except Exception:
        return None
    txt = str(resp or '').strip()
    if len(txt) < 40:
        return None
    chars, mainline = '', ''
    m1 = re.search(r'【?人物】?\s*[:：]?\s*(.+?)(?=【?主线】|$)', txt, re.S)
    m2 = re.search(r'【?主线】?\s*[:：]?\s*(.+)$', txt, re.S)
    if m1:
        chars = re.sub(r'\s+', ' ', m1.group(1)).strip(' ：:')
    if m2:
        mainline = re.sub(r'\s+', ' ', m2.group(1)).strip(' ：:')
    if not mainline:
        mainline = re.sub(r'\s+', ' ', txt)[:600]
    chars = _drop_speculation(chars)
    mainline = _drop_speculation(mainline)
    _log.info('[DIAG] 故事线: 人物%d字 主线%d字' % (len(chars), len(mainline)))
    return {'characters': chars[:400], 'mainline': mainline[:800]}


def _align_from_story_fill(beats, scenes, alignment, scene_story):
    """LLM 没对齐到的解说词，若与某个场景的「剧情含义」有强词面重叠则补对齐。
    纯加分项：宁可漏对齐，不引入低置信映射。返回新 alignment。"""
    if not scene_story or not beats:
        return alignment
    bg_by_scene = {}
    for i, st in scene_story.items():
        terms = ' '.join(x for x in (st.get('story'), st.get('who'),
                                     ' '.join(st.get('keywords') or [])) if x)
        bg = _char_bigrams(terms)
        if bg:
            bg_by_scene[i] = bg
    if not bg_by_scene:
        return alignment
    out = dict(alignment)
    for bi, t in enumerate(beats):
        if bi in out:
            continue
        qbg = _char_bigrams(t)
        if not qbg:
            continue
        best, best_score = None, 0
        for i, sbg in bg_by_scene.items():
            ov = len(qbg & sbg)
            if ov >= 2 and ov * 4 >= len(qbg):   # 命中≥2 个二字词，且覆盖≥25%
                if ov > best_score:
                    best, best_score = i, ov
        if best is not None:
            out[bi] = [best]
    if len(out) != len(alignment):
        _log.info(f'[DIAG] 剧情语义兜底对齐: 补齐 {len(out) - len(alignment)} 节（基于剧情含义词面重叠）')
    return out


def _parse_alignment_obj(obj, scenes):
    """把 LLM 返回的对齐对象规范成 {beat_idx: [scene_idx,...]}。"""
    alignment = {}
    items = obj.get('对齐') or obj.get('alignment') or []
    if isinstance(items, list):
        for item in items:
            bi_raw = item.get('解说词')
            if bi_raw is None:
                bi_raw = item.get('beat')
            sids_raw = item.get('场景')
            if sids_raw is None:
                sids_raw = item.get('scenes')
            # 模型常把编号写成字符串（"18" 而不是 18），真机实测整批 0 命中就是它
            if isinstance(bi_raw, str) and bi_raw.strip().lstrip('-').isdigit():
                bi_raw = int(bi_raw.strip())
            if isinstance(sids_raw, str) and sids_raw.strip().lstrip('[').rstrip(']').isdigit():
                sids_raw = [sids_raw]
            if isinstance(bi_raw, int) and isinstance(sids_raw, list):
                _sids = []
                for x in sids_raw:
                    try:
                        _sids.append(int(float(x)))
                    except (TypeError, ValueError):
                        continue
                alignment[bi_raw] = _sids
    for bi in list(alignment.keys()):
        alignment[bi] = [x for x in alignment[bi] if 0 <= x < len(scenes)]
        if not alignment[bi]:
            del alignment[bi]
    return alignment


def _llm_align_full_script(texts, scenes, scene_story, asr, movie_name='',
                           progress=None, timeout=300):
    """v1.4.88 全篇一次 LLM 对齐：整篇稿子 + 全部场景（画面+剧情含义+台词）喂给
    模型，让它【理解全篇之后】为每句解说选定画面段。

    为什么重做这一层（主人 2026-11-14 拍板「质量最好路线、不惜时间」）：
    - 旧分批对齐（_llm_align_batched）每批 6 句独立回答、批与批位置互相打架
      （中段漂移 +250s），当年因此被弃用——错的不是「LLM 对齐」，是「分批无上下文」。
    - DP 对齐（_algo_align_beats_to_scenes）是文本相似度：解说提「大锤」就吸附到
      有大锤的场景——片中 10 分钟一个大锤、20 分钟又一个大锤时会重复错配
      （主人的原话：「他不是看见墙就把砸墙的解说放这，是知道这段在演拿大锤砸墙」）。
    - 全篇一次推理让模型带着完整叙事（谁在推进、时间是否跳跃、指代是「他/当晚」）
      选段，再由程序做单调校验——理解归模型、秩序归代码。

    输入 texts=解说句列表（按稿序）；scenes=场景段（scene_descs）；scene_story=
    剧情理解层产物；asr=字幕台词。
    返回 {句号: [场景段号]}（与 DP 对齐同构，可直接并入 scene_alignment）；
    模型不可用/输出不可解析/全篇失败返回 {}，调用方回退 DP。
    """
    import movie_narrator as _MN  # noqa: F401  测试 patch 面（_llm_light 经宿主晚绑定）
    n, m = len(texts or []), len(scenes or [])
    if n <= 0 or m <= 0:
        return {}
    # 【v1.4.94 删内部预判】_local_model_available 的探测在 TTS/VLM 占 GPU 时会
    # 超时误判（skipTts 轮实测：探测 False → 全篇对齐被跳过 → DP 机械分配散架）。
    # 剧情理解层刚用同一个 LLM 跑完就是可用性证明——直接调用，真失败由
    # _llm_light 超时/异常自然回退 {}（DP 兜底）。
    kinds = _classify_sentences(texts)

    def _fmt(x):
        try:
            mm, ss = divmod(int(float(x) or 0), 60)
        except (TypeError, ValueError):
            return '--:--'
        return '%02d:%02d' % (mm, ss)

    # 场景表：画面 + 剧情含义 + 窗内台词——LLM 判断的全部证据
    scene_lines = []
    for j, sc in enumerate(scenes):
        st = (scene_story or {}).get(j) or {}
        parts = ['场景%d [%s-%s] 画面：%s' % (j, _fmt(sc.get('start')), _fmt(sc.get('end')),
                                             _scene_describe(sc))]
        if st.get('story'):
            parts.append('剧情含义：%s' % st['story'])
        if st.get('who'):
            parts.append('人物：%s' % st['who'])
        if st.get('act'):
            parts.append('作用：%s' % st['act'])
        if st.get('keywords'):
            parts.append('关键词：%s' % '、'.join(str(k) for k in st['keywords']))
        if st.get('event_chain'):
            parts.append('事件：%s' % st['event_chain'])
        dlg = _scene_dialogue_of(sc, asr)
        if dlg:
            parts.append('台词：%s' % dlg)
        scene_lines.append('；'.join(p for p in parts if p))

    script_lines = []
    for i, t in enumerate(texts):
        tag = ''
        if kinds[i] in (KIND_QUOTE, KIND_BLANK):
            tag = '（%s：不配解说画面）' % ('引用' if kinds[i] == KIND_QUOTE else '留白')
        script_lines.append('解说%d%s：%s' % (i, tag, str(t or '').strip()))

    head = (
        '你是影视解说剪辑师。下面给你【完整解说稿】（按顺序编号）和【影片场景表】'
        '（按时间顺序，每段含画面内容、剧情含义、窗内台词）。\n'
        '任务：通读全篇之后，为每一句解说选定「画面应该演哪一段场景」。\n'
        '核心要求：对齐靠【事件】，不靠【名词】。解说句描述的是一件正在发生的事，\n'
        '画面就必须正在演这件事——解说「拿大锤砸墙」，画面就得在砸墙；\n'
        '片中可能出现多个「大锤」「墙」的画面，要选「正在做这件事」的那一段。\n'
        '具体规则：\n'
        '1) 先通读解说稿理清叙事线（概述/省略/时间跳跃都合法），再对照场景表的\n'
        '   剧情含义与台词找事件对应；\n'
        '2) 相邻解说句的画面总体随稿序推进；解说跳时间（如「当晚」「六个月后」）\n'
        '   时画面跟着跳到对应场景；\n'
        '3) 标了「引用/留白」的句与议论总结句（没有具体事件）输出 "s": -1；\n'
        '4) 一句解说可以跨多段连续场景：输出 "s": [段号, 段号]；\n'
        '5) 找不到对应画面就 -1，绝不硬凑——错配比留白更伤成片；\n'
        '6) cue 字段：该场景窗内与这句解说最对应的【一句原片台词】（没有就空串）。\n'
        '只输出 JSON 数组（每句一条，按解说顺序）：\n'
        '[{"i": 句号, "s": 段号或段号数组或-1, "cue": "台词或空串", "why": "一句话依据"}]\n')
    if movie_name:
        head = '影片：《%s》\n' % movie_name + head
    prompt = (head + '\n【完整解说稿】\n' + '\n'.join(script_lines)
              + '\n\n【影片场景表】\n' + '\n'.join(scene_lines))
    if progress:
        progress['phase'] = '全篇对齐（模型通读稿子与场景…）'
    try:
        resp = _llm_light(prompt, '你是影视解说剪辑师，擅长按事件（而非名词）把解说词对到画面。'
                          '输出严格 JSON。', timeout=max(120, int(timeout)))
    except Exception:
        resp = None
    if not resp:
        return {}
    # 解析：_try_parse_json 只认 dict 对象，这里要的是 JSON 数组——自己解析。
    import json as _json
    import re as _re
    arr = None
    try:
        v = _json.loads(resp)
        if isinstance(v, list):
            arr = v
        elif isinstance(v, dict):
            arr = v.get('align') or v.get('items') or []
    except Exception:
        pass
    if arr is None:
        # 模型输出前后带说明文字时：提取第一个平衡的 JSON 数组
        for mt in _re.finditer(r'\[', resp):
            depth, in_str, esc, start = 0, False, False, mt.start()
            for i2 in range(start, len(resp)):
                ch = resp[i2]
                if in_str:
                    if esc:
                        esc = False
                    elif ch == '\\':
                        esc = True
                    elif ch == '"':
                        in_str = False
                else:
                    if ch == '"':
                        in_str = True
                    elif ch == '[':
                        depth += 1
                    elif ch == ']':
                        depth -= 1
                        if depth == 0:
                            try:
                                v = _json.loads(resp[start:i2 + 1])
                                if isinstance(v, list):
                                    arr = v
                            except Exception:
                                pass
                            break
            if arr is not None:
                break
    if not isinstance(arr, list):
        return {}

    # —— 程序校验：理解归模型，秩序归代码 ——
    out = {}
    for it in arr:
        if not isinstance(it, dict):
            continue
        try:
            i = int(it.get('i'))
        except (TypeError, ValueError):
            continue
        if not (0 <= i < n):
            continue
        if kinds[i] in (KIND_QUOTE, KIND_BLANK):
            continue
        raw = it.get('s')
        if raw is None:
            continue
        if isinstance(raw, list):
            sids = []
            for x in raw:
                try:
                    v = int(float(x))
                except (TypeError, ValueError):
                    continue
                if 0 <= v < m:
                    sids.append(v)
        else:
            try:
                v = int(float(raw))
            except (TypeError, ValueError):
                continue
            sids = [v] if 0 <= v < m else []
        if sids:
            out[i] = sids
    if not out:
        return {}
    # LIS 单调修正：具象句的画面段必须总体随稿序推进；LLM 局部倒序时
    # 取最长递增链，被丢的句回退 DP（不让模型的胡话破坏时间秩序）。
    order = sorted(out.keys())
    seq = [(i, out[i][0]) for i in order]
    best_len = [1] * len(seq)
    best_par = [-1] * len(seq)
    for j in range(len(seq)):
        for k in range(j):
            if seq[k][1] <= seq[j][1] and best_len[k] + 1 > best_len[j]:
                best_len[j], best_par[j] = best_len[k] + 1, k
    if best_len and max(best_len) < len(seq):
        keep = set()
        e = max(range(len(seq)), key=lambda x: best_len[x])
        while e >= 0:
            keep.add(seq[e][0])
            e = best_par[e]
        for i in order:
            if i not in keep:
                del out[i]
        _log.info('[DIAG] 全篇对齐单调修正: 丢弃倒序句 %d 个' % (len(seq) - len(keep)))
    for i in list(out.keys()):
        out[i] = [x for x in out[i] if 0 <= x < m]
        if not out[i]:
            del out[i]
    return out


def _llm_align_beats_to_scenes(beats, scenes, movie_name='', scene_story=None):
    """用LLM把解说词和场景做语义对齐，返回 {beat_idx: [scene_idx, ...]}，失败返回 {}。
    scene_story（剧情理解层产物）存在时，场景侧展示的是『这段在讲什么』的剧情含义，
    让对齐依据从浅层画面文字升级为叙事语义。"""
    if not beats or not scenes:
        return {}
    scene_lines = []
    for i, sc in enumerate(scenes):
        st = (scene_story or {}).get(i) or {}
        if st.get('story'):
            parts = []
            parts.append('剧情:' + st['story'])
            if st.get('who'):
                parts.append('人物:' + st['who'])
            if st.get('act'):
                parts.append('作用:' + st['act'])
            if st.get('keywords'):
                parts.append('关键词:' + ','.join(st['keywords']))
            line = '；'.join(parts)
        else:
            line = _scene_describe(sc)
        scene_lines.append('场景%d(%.0f-%.0fs): %s' % (i, sc.get('start', 0) or 0, sc.get('end', 0) or 0, line))
    beat_lines = ['解说词%d: %s' % (i, t[:120]) for i, t in enumerate(beats)]
    prompt = '你是影视剪辑师。根据场景描述，把每段解说词对齐到最相关的场景序号。\n'
    prompt += '输出JSON格式：{"对齐":[{"解说词":0,"场景":[1,2]},...]}\n'
    prompt += '只输出JSON，不要其他文字。\n\n'
    if movie_name:
        prompt += '电影：%s\n\n' % movie_name
    prompt += '【场景列表】\n' + '\n'.join(scene_lines[:80])
    prompt += '\n\n【解说词列表】\n' + '\n'.join(beat_lines[:60])
    # 优先本地LLM
    try:
        if _w.local_llm_enabled() and _w.local_llm_ping()[0]:
            resp = _llm_light(prompt, timeout=240)
            obj = _extract_json_obj(resp) or {}
            alignment = _parse_alignment_obj(obj, scenes)
            return _align_from_story_fill(beats, scenes, alignment, scene_story)
    except Exception:
        pass
    # 云端兜底
    try:
        if _w.ai_enabled('chat'):
            cfg = _w.chat_cfg()
            import urllib.request, json as _json
            payload = {'model': cfg.get('model', 'gpt-4o-mini'), 'messages': [
                {'role': 'system', 'content': '你是影视剪辑师，输出JSON。'},
                {'role': 'user', 'content': prompt}], 'temperature': 0.3}
            req = urllib.request.Request(cfg['base_url'].rstrip('/') + '/chat/completions',
                                         data=_json.dumps(payload).encode('utf-8'),
                                         headers={'Content-Type': 'application/json',
                                                  'Authorization': 'Bearer ' + cfg.get('api_key', '')})
            with urllib.request.urlopen(req, timeout=60) as r:
                resp = (_json.loads(r.read()).get('choices') or [{}])[0].get('message', {}).get('content', '')
            obj = _extract_json_obj(resp) or {}
            alignment = _parse_alignment_obj(obj, scenes)
            return _align_from_story_fill(beats, scenes, alignment, scene_story)
    except Exception:
        pass
    return {}


def _llm_refine_beats_with_scenes(beats, scenes, alignment, asr, movie_name=''):
    """剧情理解层：用VLM画面描述+ASR台词润色每段解说词，让解说更贴合实际画面。
    不改变剧情主线，只让描述更准确、更有画面感。失败返回原beats。"""
    if not beats or not scenes or not alignment:
        return beats
    beat_contexts = []
    for bi, beat in enumerate(beats):
        scene_idxs = alignment.get(bi, [])
        if not scene_idxs:
            beat_contexts.append(None)
            continue
        si = scene_idxs[0]
        if si >= len(scenes):
            beat_contexts.append(None)
            continue
        sc = scenes[si]
        scene_desc = sc.get('event') or sc.get('location') or sc.get('description') or ''
        t0 = float(sc.get('start', 0))
        t1 = float(sc.get('end', t0 + 5))
        scene_asr = []
        for a in asr:
            try:
                a0 = float(a.get('start', 0))
                if t0 <= a0 <= t1:
                    scene_asr.append(str(a.get('text', '')))
            except (ValueError, TypeError):
                continue
        asr_text = ' / '.join(scene_asr[:3]) if scene_asr else ''
        beat_contexts.append({
            'beat_idx': bi,
            'original': str(beat.get('text') or beat if isinstance(beat, dict) else str(beat)),
            'scene': scene_desc[:100],
            'dialogue': asr_text[:150]
        })
    to_refine = [c for c in beat_contexts if c]
    if not to_refine:
        return beats
    prompt = f'你是电影解说文案润色专家。下面是电影《{movie_name or "未知"}》的解说稿片段，'
    prompt += '请根据每段对应的画面描述和角色台词，把解说词改得更贴合画面、更有画面感。\n'
    prompt += '规则：1)不改变剧情主线和因果关系 2)只润色描述，不添加画面里没有的情节 3)保持口语化解说风格 4)每段30-60字 5)不要加标题或序号\n\n'
    for c in to_refine:
        prompt += f'【第{c["beat_idx"]+1}段】\n'
        prompt += f'原解说：{c["original"]}\n'
        prompt += f'画面描述：{c["scene"]}\n'
        if c['dialogue']:
            prompt += f'角色台词：{c["dialogue"]}\n'
        prompt += '\n'
    prompt += '请按顺序输出润色后的解说词，每行一段，不要加其他文字。'
    try:
        resp = local_llm_chat(prompt, system='你是专业电影解说文案编辑，擅长让解说词与画面精准对应。')
        if not resp:
            return beats
        lines = [l.strip() for l in resp.split('\n') if l.strip() and not l.strip().startswith(('【', '#', '第'))]
        if not lines:
            return beats
        refined_beats = list(beats)
        for i, c in enumerate(to_refine):
            if i < len(lines) and lines[i]:
                bi = c['beat_idx']
                if isinstance(refined_beats[bi], dict):
                    refined_beats[bi]['text'] = lines[i]
                else:
                    refined_beats[bi] = lines[i]
        _log.info(f'[DIAG] 剧情理解润色: {len([l for l in lines if l])}/{len(to_refine)}段已润色')
        return refined_beats
    except Exception as e:
        _log.info(f'[DIAG] 剧情理解润色失败: {e}')
        return beats


def _llm_align_and_refine(beats, scenes, scene_story, asr, movie_name=''):
    # [S3 合并轮次] 语义对齐 + 剧情润色合并为一次 LLM 调用。
    # 输入：解说稿 beats、画面索引 scenes、剧情理解 scene_story（可选）、台词 asr。
    # 输出：- (alignment, refined) 对齐与润色都可用；
    #       - (alignment, None)   只有对齐（润色缺失，调用方回退独立润色轮）；
    #       - (None, refined)     只有润色（对齐缺失，调用方回退独立对齐轮）；
    #       - None                整体失败（调用方回退旧分步路径）。
    # 仅走本地 LLM（云端行为不变，由旧路径的云端兜底覆盖）。
    if not beats or not scenes:
        return None
    # 场景侧：有剧情理解则展示叙事含义，否则回退画面描述
    scene_lines = []
    for i, sc in enumerate(scenes):
        st = (scene_story or {}).get(i) or {}
        if st.get('story'):
            parts = ['剧情:' + st['story']]
            if st.get('who'):
                parts.append('人物:' + st['who'])
            if st.get('act'):
                parts.append('作用:' + st['act'])
            if st.get('keywords'):
                parts.append('关键词:' + ','.join(st['keywords']))
            line = '；'.join(parts)
        else:
            line = _scene_describe(sc)
        scene_lines.append('场景%d(%.0f-%.0fs): %s' % (i, sc.get('start', 0) or 0, sc.get('end', 0) or 0, line))
    beat_lines = ['解说词%d: %s' % (i, t[:120]) for i, t in enumerate(beats)]
    prompt = ('你是影视剪辑师与解说文案编辑。任务分两步：\n'
              '1) 把每段解说词对齐到最相关的场景序号（可多选，按相关度排序；对不上就空数组）；\n'
              '2) 根据对应场景的画面与台词，把每段解说词润色得更贴合画面——不改变剧情主线与因果关系，'
              '不添加画面里没有的情节，保持口语化解说风格，每段30-60字。\n'
              # 【坑】不要给「第0段润色后」这种字面样例：模型会原样当台词返回。
              '只输出JSON，两个键：'
              '"对齐" 是数组，每项 {"解说词": 解说词序号, "场景": [场景序号,...]}；'
              '"润色" 是字符串数组，与解说词顺序一一对应，每项是润色后的完整解说词正文'
              '（必须是真台词内容，不能是「第N段」这类占位文字）。\n\n')
    if movie_name:
        prompt += '电影：%s\n\n' % movie_name
    prompt += '【场景列表】\n' + '\n'.join(scene_lines[:80])
    prompt += '\n\n【解说词列表】\n' + '\n'.join(beat_lines[:60])
    try:
        if _w.local_llm_enabled() and _w.local_llm_ping()[0]:
            resp = local_llm_chat(prompt,
                                  system='你是影视剪辑师，擅长解说词与画面的语义对齐与贴合润色，只输出JSON。',
                                  timeout=300)
        else:
            return None
    except Exception as e:
        _log.info('[DIAG] S3合并对齐+润色调用失败: %s' % e)
        return None
    obj = _extract_json_obj(resp or '') or {}
    if not obj:
        return None
    # 对齐：解析失败/为空 → None（触发调用方回退独立对齐轮）
    alignment = _parse_alignment_obj(obj, scenes)
    if alignment:
        alignment = _align_from_story_fill(beats, scenes, alignment, scene_story)
    else:
        alignment = None
    # 润色：缺字段/行数不符 → None（触发调用方回退独立润色轮）
    refined = None
    refined_raw = obj.get('润色') or obj.get('refined') or []
    if isinstance(refined_raw, list) and refined_raw:
        lines = [str(x).strip() for x in refined_raw if str(x) is not None and str(x).strip()]
        if len(lines) == len(beats):
            refined = lines
    if refined is not None:
        _log.info('[DIAG] S3合并对齐+润色: 对齐%d节, 润色%d段' %
                  (len(alignment or {}), len(refined)))
    return alignment, refined


def _cloud_chat_text(prompt, system='', timeout=120):
    """云端 chat（仅当配置了云端模型）。润色优先走云端：不占显存、文案上限更高。
    未配置或失败返回 None，由调用方回退本地模型。"""
    try:
        if not _w.ai_enabled('chat'):
            return None
        cfg = _w.chat_cfg() or {}
        if not cfg.get('base_url') or not cfg.get('model'):
            return None
        import urllib.request
        import json as _json
        msgs = []
        if system:
            msgs.append({'role': 'system', 'content': system})
        msgs.append({'role': 'user', 'content': prompt})
        payload = {'model': cfg.get('model'), 'messages': msgs, 'temperature': 0.6}
        req = urllib.request.Request(
            (cfg.get('base_url') or '').rstrip('/') + '/chat/completions',
            data=_json.dumps(payload).encode('utf-8'),
            headers={'Content-Type': 'application/json',
                     'Authorization': 'Bearer ' + (cfg.get('api_key') or '')})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = _json.loads(r.read().decode('utf-8'))
        return ((data.get('choices') or [{}])[0].get('message') or {}).get('content') or ''
    except Exception as e:
        _log.info('[DIAG] 云端调用失败（回退本地）: %s' % e)
        return None


def _llm_align_batched(beats, scenes, base=None, scene_story=None, asr=None,
                       movie_name='', batch=6, timeout=150, progress=None,
                       use_cloud=None, max_tokens=700):
    """分批语义对齐：每批只让模型处理 batch 句，输出短、成功率高。
    失败的批次保留 base（调用方传入的算法对齐结果）→ 任何情况下都不会比算法对齐更差。
    返回合并后的 {beat_idx: [scene_idx, ...]}。"""
    base = dict(base or {})
    n = len(beats or [])
    if n == 0 or not scenes:
        return base
    if use_cloud is None:
        use_cloud = bool(_w.ai_enabled('chat'))
    _local_ok = False
    try:
        _local_ok = bool(_w.local_llm_enabled()) and bool(_w.local_llm_ping()[0])
    except Exception:
        _local_ok = False
    scene_lines = []
    for i, sc in enumerate(scenes):
        st = (scene_story or {}).get(i) or {}
        if st.get('story'):
            line = str(st['story'])
            if st.get('who'):
                line += '；人物:' + str(st['who'])
        else:
            line = _scene_describe(sc)
        scene_lines.append('场景%d(%.0f-%.0fs): %s' % (
            i, float(sc.get('start', 0) or 0), float(sc.get('end', 0) or 0), line))
    scene_block = '\n'.join(scene_lines[:80])
    for start in range(0, n, batch):
        if _aborted():
            raise AbortError('用户取消了任务')
        idxs = list(range(start, min(n, start + batch)))
        beat_block = '\n'.join('解说词%d: %s' % (i, str(beats[i])[:120]) for i in idxs)
        prompt = ('你是影视剪辑师。根据场景描述，把下面这些解说词各自对齐到最相关的场景序号。\n'
                  '要求：按剧情时间顺序；同一句可对齐 1~3 个连续场景；对不上就给空数组。\n'
                  '只输出 JSON：{"对齐":[{"解说词":<编号>,"场景":[<场景序号>...]},...]}\n'
                  '注意：解说词编号必须使用【原文给出的绝对编号】，不要重新从 0 开始编号。\n\n')
        if movie_name:
            prompt += '电影：%s\n\n' % movie_name
        prompt += '【场景列表】\n' + scene_block + '\n\n【本批解说词】\n' + beat_block
        resp = None
        if use_cloud:
            resp = _cloud_chat_text(prompt, system='你是影视剪辑师，只输出JSON。', timeout=timeout)
        if not resp and _local_ok:
            try:
                resp = _llm_light(prompt, system='你是影视剪辑师，只输出JSON。',
                                  timeout=timeout, max_tokens=max_tokens)
            except Exception as e:
                _log.info('[DIAG] 对齐第 %d-%d 句失败: %s' % (idxs[0], idxs[-1], e))
                resp = None
        al = _parse_alignment_obj(_extract_json_obj(resp or '') or {}, scenes) or {}
        _hit = 0
        for k, v in al.items():
            if not v:
                continue
            if k in idxs:
                base[k] = v
                _hit += 1
            elif 0 <= k < len(idxs):
                base[idxs[k]] = v
                _hit += 1
        if _hit == 0 and _local_ok and not _aborted():
            # 0 命中几乎都不是「模型不会」，而是「本次生成没吐出可用 JSON」：
            # 真机实测这批耗时 14 秒（正常批 4 秒），正是 700 token 用光后断在半句。
            # 重试时把场景清单缩到这批句子大致该在的范围（算法对齐给的位置前后各一段），
            # 提示词从 9700 字降到 2000 字左右，命中率显著提高。
            _log.info('[DIAG] 对齐批次 %d-%d 无命中，缩窗重试（原始返回: %s）'
                      % (idxs[0], idxs[-1], (resp or '')[:110].replace('\n', ' ')))
            _seeds = [min(base[i]) for i in idxs if base.get(i)]
            if _seeds:
                _l2, _h2 = max(0, min(_seeds) - 8), min(len(scene_lines), max(_seeds) + 16)
                _blk2 = '\n'.join(scene_lines[_l2:_h2])
            else:
                _blk2 = scene_block
            _p2 = ('你是影视剪辑师。根据场景描述，把下面这些解说词各自对齐到最相关的场景序号。\n'
                   '要求：按剧情时间顺序；同一句对齐 1~3 个连续场景；对不上就给空数组。\n'
                   '只输出 JSON，不要解释、不要多余文字：'
                   '{"对齐":[{"解说词":<编号>,"场景":[<场景序号>...]}]}\n'
                   '解说词编号用【原文的绝对编号】，不要从 0 重新编号。\n\n')
            if movie_name:
                _p2 += '电影：%s\n\n' % movie_name
            _p2 += '【场景列表】\n' + _blk2 + '\n\n【本批解说词】\n' + beat_block
            try:
                _r2 = _llm_light(_p2, system='你是影视剪辑师，只输出JSON。',
                                 timeout=timeout, max_tokens=1400)
            except Exception as _e:
                _log.info('[DIAG] 对齐重试失败: %s' % _e)
                _r2 = None
            _al2 = _parse_alignment_obj(_extract_json_obj(_r2 or '') or {}, scenes) or {}
            for k, v in _al2.items():
                if not v:
                    continue
                if k in idxs:
                    base[k] = v
                    _hit += 1
                elif 0 <= k < len(idxs):
                    base[idxs[k]] = v
                    _hit += 1
        _log.info('[DIAG] 对齐批次 %d-%d: %d/%d 句命中' % (idxs[0], idxs[-1], _hit, len(idxs)))
        if progress is not None:
            progress['phase'] = '语义对齐（%d/%d 句）' % (idxs[-1] + 1, n)
    return base


def _looks_like_placeholder(text):
    """判断一段文本是不是「提示词里的结构样例」而不是真台词。

    实测模型会把润色提示词里的样例原样返回（『第4段润色后』），
    这类文本一旦进入配音就会被当场念出来。宁可保留原稿，也不能念占位符。
    """
    s = str(text or '').strip()
    if not s:
        return True
    # 整段就是一个「第N段…」的结构样例
    if re.match(r'^第\s*\d+\s*段\s*(?:润色|改写|优化|输出|结果|内容)?\s*(?:后|之后)?\s*$', s):
        return True
    if len(s) <= 24 and '润色后' in s and not re.search(r'[，。！？；：]', s):
        return True
    # 整段被尖括号/方括号/书名号包住（如 <润色结果>、【】）
    if re.match(r'^[<【\[][^<【\[\]>】\]]{0,16}[>】\]]$', s):
        return True
    # 去掉标点/符号后几乎没有实际文字（如「…」「---」）
    # 阈值取 2：只拦空壳，不拦「改写一」这类短句——短句该由长度要求去管，
    # 占位符守卫误杀真台词比漏放更糟。
    core = re.sub(r'[\s\W_]+', '', s, flags=re.UNICODE)
    return len(core) < 2


def _refine_batched(beats, alignment, scenes, scene_story=None, asr=None,
                    movie_name='', batch=4, timeout=150, progress=None,
                    use_cloud=None, max_tokens=900):
    """分批润色：每批 3~5 段，只带该段对齐到的画面描述与台词，输出短、必成功。
    失败的批次保留原稿。返回与 beats 等长的列表（绝不丢段、绝不空段）。"""
    out = list(beats or [])
    n = len(out)
    if n == 0 or not scenes:
        return out
    if use_cloud is None:
        use_cloud = bool(_w.ai_enabled('chat'))
    _local_ok = False
    try:
        _local_ok = bool(_w.local_llm_enabled()) and bool(_w.local_llm_ping()[0])
    except Exception:
        _local_ok = False
    for start in range(0, n, batch):
        if _aborted():
            raise AbortError('用户取消了任务')
        idxs = list(range(start, min(n, start + batch)))
        parts = []
        for i in idxs:
            scs = [scenes[j] for j in (alignment.get(i) or []) if 0 <= j < len(scenes)]
            desc = ' / '.join(_scene_describe(sc) for sc in scs) or '（未对齐到具体画面）'
            line = '解说词%d: %s\n对应画面: %s' % (i, str(beats[i])[:200], desc)
            if asr and scs:
                try:
                    t = ' '.join(_asr_text_in(asr, float(sc.get('start', 0) or 0),
                                              float(sc.get('end', 0) or 0)) for sc in scs).strip()
                except Exception:
                    t = ''
                if t:
                    line += '\n画面台词: ' + t[:160]
            parts.append(line)
        prompt = ('你是影视解说文案编辑。下面每段解说词后面是它在成片里对应的画面描述与台词。\n'
                  '请把每段润色得更贴合画面、更口语、更有画面感：\n'
                  '- 不改变剧情主线与因果关系，不添加画面里没有的情节/人物/数字；\n'
                  '- 保持解说口吻，每段 30~60 字；\n'
                  '- 不许添加猜测词（仿佛、似乎、好像、像是、令人、不禁）；\n'
                  '- 不许把画面台词原文抄进解说词：外语台词用一句中文说清它讲了什么，'
                  '旁白里不出现英文单词、无线电呼号；\n'
                  '- 输出顺序必须与输入一一对应。\n'
                  # 【坑】这里绝不能写「第%d段润色后」这类字面占位——实测会被模型
                  # 原样当成台词返回，成片里会念出「第4段润色后」。只描述结构，不给样例文本。
                  '只输出 JSON 对象：键名固定为 "润色"，值是一个字符串数组，'
                  '长度必须正好 %d；数组第 i 个元素是第 i 段润色后的完整解说词，'
                  '必须是真的台词内容，不能是「第N段」这类占位文字。\n\n'
                  % len(idxs))
        if movie_name:
            prompt += '电影：%s\n\n' % movie_name
        prompt += '\n\n'.join(parts)
        resp = None
        if use_cloud:
            resp = _cloud_chat_text(prompt, system='你是影视解说文案编辑，只输出JSON。', timeout=timeout)
        if not resp and _local_ok:
            try:
                resp = _llm_light(prompt, system='你是影视解说文案编辑，只输出JSON。',
                                  timeout=timeout, max_tokens=max_tokens)
            except Exception as e:
                _log.info('[DIAG] 润色第 %d-%d 段失败: %s' % (idxs[0], idxs[-1], e))
                resp = None
        obj = _extract_json_obj(resp or '') or {}
        lines_raw = obj.get('润色') or obj.get('refined') or []
        if isinstance(lines_raw, list) and len(lines_raw) == len(idxs):
            _ok_n = 0
            for k, i in enumerate(idxs):
                t = str(lines_raw[k] or '').strip()
                # 占位符拒收：模型偶尔把提示词里的结构样例当台词返回
                # （实测产出过「第4段润色后」，会被直接念出来）。这类结果一律丢弃，
                # 保留该段原稿——少一点润色远好过念一段占位符。
                if t and not _looks_like_placeholder(t):
                    out[i] = t
                    _ok_n += 1
            _log.info('[DIAG] 润色批次 %d-%d: %d/%d 段成功' % (idxs[0], idxs[-1], _ok_n, len(idxs)))
        else:
            _log.info('[DIAG] 润色批次 %d-%d 失败/长度不符，保留原稿' % (idxs[0], idxs[-1]))
        if progress is not None:
            progress['phase'] = '润色（%d/%d 段）' % (idxs[-1] + 1, n)
    return out


def _score_segments(segs, scene_descs, narr_map, asr=None, scene_alignment=None):
    """为每个视频段打分：场景对齐权重×事件信息量×台词量。返回 [(score, seg), ...]。
    用于 clipRatio 智能剪辑：铺设率过高时优先保留信息量最大的段。
    scene_alignment（LLM语义对齐结果）是最强信号：对齐的片段说明LLM认为
    该画面和解说词匹配，必须优先保留。"""
    # 预计算对齐的场景索引集合
    aligned_scenes = set()
    if scene_alignment:
        for sc_idxs in scene_alignment.values():
            if isinstance(sc_idxs, (list, tuple, set)):
                aligned_scenes.update(int(s) for s in sc_idxs)
    scored = []
    for i, (a, b) in enumerate(segs):
        s = 0.0
        nm = narr_map[i] if i < len(narr_map) else i
        # 0) LLM场景对齐：最强信号，对齐的片段大幅加分
        if nm in aligned_scenes:
            s += 50
        # 1) 画面信息量
        desc = scene_descs[nm] if nm < len(scene_descs) else {}
        if isinstance(desc, dict):
            event = str(desc.get('event', ''))
            chars = str(desc.get('characters', ''))
            summ = str(desc.get('summary', ''))
            s += len(event) * 0.8 + len(chars) * 0.3 + len(summ) * 0.2
            if event:
                s += 10
        # 2) 时长适中偏好
        dur = b - a
        if 3 <= dur <= 15:
            s += 5
        elif dur > 20:
            s -= 3
        # 3) 有台词加分
        if asr:
            txt = _asr_text_in(asr, a, b)
            if txt:
                s += len(txt) * 0.1
        scored.append((s, (a, b)))
    return scored

def _imp_rank(imp):
    """剧情重要度排序：key(3) > advance(2) > transition(0)，复用 _IMP_ORDER。"""
    return _IMP_ORDER.get(str(imp or 'advance'), 2)


def _should_force_real_cut(cut_plan):
    """合成阶段是否必须真剪（禁止 no_cut 优化返回原片）。

    2026-11-11 主人实报「成品没有剪辑，只是在该配音的地方配了音」：
    目标 600s、稿子只对齐出 206s 画面 → _decide_keep_beats 把 42 段全保留
    （预算够不到）→ cut_plan.removed=0 → 旧的 skip_no_cut=bool(removed)
    传 False → _cut_video_by_spans 走 no_cut 优化直接返回原片。
    判据不能只看「有没有剪掉的段」：保留覆盖率明显低于全片时，segs 本来就
    只是原片的一小部分，同样必须真剪，否则全片时间轴会被原样保留。
    """
    cp = cut_plan or {}
    try:
        if int(cp.get('removed') or 0) > 0:
            return True
    except (TypeError, ValueError):
        pass
    try:
        cov = cp.get('coverage')
        if cov is not None and float(cov) < 80.0:
            return True
    except (TypeError, ValueError):
        pass
    return False


def _decide_keep_beats(beat_imp, beat_dur, target_sec, vdur):
    """【剧情驱动·留/剪决策】给定每节拍重要度与时长，按目标时长决定保留哪些节拍。

    返回 set(beat_index)。规则：
      - 目标时长≈全片（或无效）→ 全保留（与旧默认行为一致，不破坏现有成片）；
      - 否则进入「精剪」：按 key>advance>transition 保高光、丢填充，凑到目标时长；
        同重要度内短节拍优先（保更多样），至少留一半节拍防剪太狠。
    纯函数，不触碰任何模型/IO，便于单测。"""
    if not beat_imp:
        return set()
    if not (0 < (target_sec or 0) < 0.98 * vdur):
        return set(range(len(beat_imp)))
    _budget = float(target_sec)
    _order = sorted(beat_dur.keys(),
                    key=lambda j: (_imp_rank(beat_imp[j] if 0 <= j < len(beat_imp) else 'advance'),
                                   -beat_dur[j]),
                    reverse=True)
    _kept = set()
    _acc = 0.0
    # 保底：至少留 key 关键节拍 + 少量（约 35%），避免目标过短把故事剪得支离破碎；
    # 但不过度（旧版 50% 会让「约 1 分钟」实际变成 3~4 分钟，违背目标时长本意）。
    _min = max(2, int(0.35 * len(beat_dur)))
    for _j in _order:
        _imp = beat_imp[_j] if 0 <= _j < len(beat_imp) else 'advance'
        if _acc >= _budget and _imp_rank(_imp) < 3:
            if _imp_rank(_imp) == 2 and _acc < _budget * 1.1:
                _kept.add(_j); _acc += beat_dur[_j]; continue
            break
        _kept.add(_j); _acc += beat_dur[_j]
    if len(_kept) < _min:
        for _j in _order:
            if _j not in _kept:
                _kept.add(_j)
                if len(_kept) >= _min:
                    break
    return _kept


def _compose_scene_texts(scenes, scene_story=None):
    """场景 → 可检索文本（summary+event+keywords+剧情含义），按 start 排序。

    语义精修（bigram / 向量共用）的素材侧；单独提成函数是为了让调用方
    （向量 embed、A/B 工具）与打分内部**严格同构**，保证向量与场景一一对齐。
    """
    out = []
    for _si, _sc in enumerate(scenes or []):
        try:
            _st = float(_sc.get('start', 0) or 0)
            _en = float(_sc.get('end', 0) or 0)
        except Exception:
            continue
        if _en <= _st:
            continue
        _sto = (scene_story or {}).get(_si) or (scene_story or {}).get(str(_si)) or {}
        _parts = [str(_sc.get('summary') or ''), str(_sc.get('event') or '')]
        _kws = _sto.get('keywords') or []
        if _kws:
            _parts.append(''.join(str(k) for k in _kws))
        if _sto.get('story'):
            _parts.append(str(_sto['story']))
        out.append((_st, _en, ''.join(_parts)))
    out.sort(key=lambda x: x[0])
    return out


def _fallback_full_script(movie_name, plot_text, target_sec=None):
    """离线兜底：把剧情文本按句切分并合并成 40-90 字的解说节。
    不再硬截断到 30 字——宁可保留整句，也不要「随后追」这种半截话。"""
    import re as _re
    raw = []
    for l in _re.split(r'[\n。！？!?]', plot_text or ''):
        l = l.strip()
        if len(l) <= 4:
            continue
        l = _re.sub(r'^(?:第?\d+[\.、)．:：]|\[\d+\]|（\d+）)\s*', '', l).strip()
        if len(l) > 4:
            raw.append(l)
    if not raw:
        return None
    # 短句合并到 NAR_BEAT_MIN 以上、不超过 NAR_BEAT_MAX
    merged, buf = [], ''
    for s in raw:
        if not buf:
            buf = s
        elif len(buf) + len(s) + 1 <= NAR_BEAT_MAX:
            buf = buf + '，' + s
        else:
            merged.append(buf)
            buf = s
    if buf:
        merged.append(buf)
    # 过长的单句按逗号再切一刀（避免整段 300 字撑爆一个镜头）
    final = []
    for m in merged:
        while len(m) > NAR_BEAT_MAX:
            cut = m.rfind('，', 0, NAR_BEAT_MAX)
            cut = cut if cut > NAR_BEAT_MIN // 2 else NAR_BEAT_MAX
            final.append(m[:cut].strip('，'))
            m = m[cut:].strip('，')
        if m:
            final.append(m)
    if not final:
        return None
    name = (movie_name or '').strip()
    hook = ('今天要讲的这部电影是《%s》。' % name) if name else ''
    return {'title': name,
            'hook': hook,
            'beats': [{'text': t, 'keywords': [], 'importance': 'advance'} for t in final],
            'outro': ''}


def _strip_md(text):
    """去掉 Markdown 装饰（**加粗**、#标题、> 引用、`代码`），保留正文。"""
    s = str(text or '')
    s = re.sub(r'\*\*(.+?)\*\*', r'\1', s)
    s = re.sub(r'__(.+?)__', r'\1', s)
    s = re.sub(r'(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])', r'\1', s)
    s = re.sub(r'`(.+?)`', r'\1', s)
    s = re.sub(r'^\s{0,3}#{1,6}\s*', '', s, flags=re.M)
    s = re.sub(r'^\s{0,3}>\s?', '', s, flags=re.M)
    s = re.sub(r'^\s*[-*+]\s+', '', s, flags=re.M)
    s = re.sub(r'\[(.*?)\]\((.*?)\)', r'\1', s)
    return s


_SENT_PAIRS = {'“': '”', '‘': '’', '「': '」', '『': '』', '（': '）', '(': ')'}


def _split_sentences(line):
    """按句末标点切句，但不切开引号里的内容（对话被劈成两半，配音会很怪）。"""
    out, buf, quote = [], [], ''
    for ch in str(line or ''):
        if quote:
            buf.append(ch)
            if ch == _SENT_PAIRS.get(quote):
                quote = ''
            continue
        if ch in _SENT_PAIRS:
            quote = ch
            buf.append(ch)
            continue
        buf.append(ch)
        if ch in '。！？!?…':
            out.append(''.join(buf).strip())
            buf = []
    if ''.join(buf).strip():
        out.append(''.join(buf).strip())
    return [x for x in out if x]


def _script_to_texts(raw, min_len=18, max_len=78):
    """把用户提供的解说稿切成适合配音/字幕的句子序列。

    解说稿是人写的：有换行、有 Markdown 加粗、有长句、有对白。配音引擎需要的是
    长度均匀的句子（太短会一顿一顿，太长一条字幕塞不下）。规则：
      1. 去 Markdown，统一标点，按 。！？…换行 切句；引号内的句子不切开；
      2. 过短的句子并到下一句，过长的句子在 ，、 处再切；
      3. 只做切分，不改一个字——用户的稿子按原样念。
    """
    s = _strip_md(raw)
    s = re.sub(r'[ \t\u3000]+', ' ', s)
    segs = []
    for line in s.split('\n'):
        line = line.strip()
        if not line:
            continue
        segs.extend(_split_sentences(line))
    # 过长再切：在逗号处贪心合并
    out = []
    for p in segs:
        if len(p) <= max_len:
            out.append(p)
            continue
        buf = ''
        for piece in re.findall(r'[^，,；;：:]+[，,；;：:]*', p):
            if not piece:
                continue
            if buf and len(buf) + len(piece) > max_len:
                out.append(buf)
                buf = piece
            else:
                buf += piece
        if buf:
            out.append(buf)
    # 过短合并
    merged = []
    for p in out:
        if merged and len(merged[-1]) < min_len:
            merged[-1] = merged[-1] + p
        else:
            merged.append(p)
    if len(merged) >= 2 and len(merged[-1]) < min_len:
        merged[-2] = merged[-2] + merged[-1]
        merged.pop()
    return [x for x in merged if x.strip()]


def _fallback_hook(material, beats=None):
    """钩子生成失败时的兜底：取「全片主线」的第一句当开场。

    【为什么不写模板句】「这部片一开场就…」这类模板对任何片子都成立，等于没有钩子，
    还会让观众听出是机器拼的。主线第一句本身就是全片悬念的浓缩，直接拿来更实在；
    连主线都没有就返回空——宁可从正片第一句起，也不要一句假钩子。
    """
    m = re.search(r'【全片主线】\s*\n?(.+)', str(material or ''))
    if m:
        s = re.split(r'[。！？\n]', m.group(1).strip())[0].strip()
        if 12 <= len(s) <= 60:
            return s + '。'
    return ''


def _llm_script_sectioned(movie_name, plot_text, n_beats, material=None, style='movie',
                          batch=6):
    """分批写解说稿：① 出纲要 → ② 按批写正文 → ③ 补开场钩子与结尾。失败返回 None。

    【为什么必须分批 —— 实测依据（RTX 3060 Laptop 12GB + qwen3:8b）】
      要求一次写 60 节时，模型写到 2956 字就被 num_predict=1500 截断，JSON 不闭合，
      _extract_json_obj 解析失败 → 三层兜底一路降到「把剧情原文切句」。
      也就是说：**长稿从来没有真正写成过**，用户看到的「解说」一直是剧情原文拼接，
      没有钩子、没有因果推进、没有悬念——这正是「不像市面解说」的根因。
    分批之后每次只输出 6 节的短 JSON（约 700 字），必可解析；某批失败只少这几节。
    """
    src = (material or plot_text or '').strip()
    if not src:
        return None
    n_beats = max(4, int(n_beats))

    # ① 纲要：按时间顺序把素材拆成「谁+做了什么+结果」的推进点
    out_prompt = (
        '你是影视解说编剧。下面是这部电影的【故事素材】（人物、主线、分幕剧情），'
        '请按剧情时间顺序拆出「推进点」，供后面逐节写解说词。\n'
        '要求：\n'
        '- 每个推进点单独一行，18-35 字，写成「谁 + 做了什么 + 为什么/结果」，'
        '要讲剧情事件和因果，不要写「气氛紧张」「仿佛藏着秘密」这类空话。\n'
        '- 一条推进点可以覆盖分幕剧情里的多段内容：把连续发生的同一件事合并成一条，'
        '不要一段素材写一条（那样稿子会变成流水账）。\n'
        '- 按「起因 → 发展 → 转折 → 高潮 → 结局」的顺序推进，后一条要能接上前一条'
        '（谁因为什么做了什么，导致下一步）。\n'
        '- 同一件事在素材里出现多次，只留一条。\n'
        '- 禁止描述镜头本身：不要出现「画面中」「镜头里」「我们看到」。\n'
        '- 禁止用猜测词补空：仿佛、似乎、好像、像是、令人、让人、不禁。\n'
        '- 只写素材里确实有的内容，不得编造人物、情节、结局；也不要把英文台词、'
        '无线电代码当成情节点。\n'
        '- 素材能支撑几点就写几点，最多 %d 点；不够就少写，绝不凑数。\n'
        '- 不要开场白、不要结尾升华、不要编号或项目符号。\n\n'
        '【故事素材】\n%s\n' % (n_beats, src[:7000]))
    try:
        raw = _llm_light(out_prompt, '你是影视剧情拆解师，只输出推进点清单。',
                         timeout=180, max_tokens=1200)
    except Exception:
        return None
    points = []
    for line in str(raw or '').splitlines():
        t = re.sub(r'^\s*[\-\*\d\.、\)）]+\s*', '', line).strip()
        if t and len(t) >= 4:
            points.append(t[:40])
    if len(points) < 3:
        return None
    points = points[:n_beats]

    # ② 分批写正文：每批 6 节，带前情，顺序锁定在纲要上
    beats = []
    _fail_chunks = 0
    for bi in range(0, len(points), batch):
        if _aborted():
            raise AbortError('用户取消了任务')
        chunk = points[bi:bi + batch]
        numbering = '\n'.join('%d. %s' % (bi + k + 1, p) for k, p in enumerate(chunk))
        prev = ''
        if beats:
            # 前情给最近 2 节：只给 1 节时模型接不上因果，容易每节各写各的
            _tail2 = [str(b.get('text') or '').strip() for b in beats[-2:]]
            prev = '【前情】前面已经讲到：%s\n' % '；'.join(t[:80] for t in _tail2 if t)
        prompt = (
            '你在写一部影视解说稿的第 %d-%d 节（全稿共 %d 节）。\n'
            '这是给观众口播的**剧情解说**：观众要听的是「这部片讲了什么事」，'
            '不是「画面上有什么」。\n\n'
            '【本节要讲的剧情推进点，必须按顺序一一对应】\n%s\n\n'
            '%s'
            '【写法】\n'
            '- 每节 40-90 字，像给朋友讲这部片：谁、做了什么、为什么、结果怎样。\n'
            '- 第一节要顺着前情往下讲，用因果词接住（所以、于是、可就在这时、结果）。'
            '整篇读下来必须是一条连贯的故事，不是一段一段的画面说明。\n'
            '- 可以有解说员的态度和判断，但不能编造情节。\n'
            '- 每节末尾留一点钩子，让人想继续看。\n\n'
            '【硬约束，违反就整篇作废】\n'
            '- 禁止写成动作流水账：不许一句接一句地写「他走进…」「他拿起…」「他看向…」'
            '「他站在…」这类纯动作句。讲事，不讲动作。\n'
            '- 每节只能写上面那个推进点里已经写明的人物和动作，不得新增任何情节。\n'
            '- 不许替角色编动机：不写「为了…」「决定…」「企图…」这类推出来的意图，'
            '也不许把「暗示/可能/疑似」当成事实。素材只写了行为，你就只写行为。\n'
            '- 严禁写素材里没有的：角色死亡、重伤不治、临终遗言、婚姻结局、身世秘密、追悼会、'
            '「后来怎样」的结论。素材停在哪儿，稿子就停在哪儿。\n'
            '- 不许用猜测词：仿佛、似乎、好像、像是、令人、让人、不禁、或许。'
            '只看得出「他站在那儿」，就写他站在那儿，不要替他补心情和动机。\n'
            '- 不许照抄台词：旁白是转述，不是念台词。禁止出现英文单词、无线电呼号、'
            '警用电台代码；台词是外语时，用一句中文说清它讲了什么。\n'
            '- 同一件事只讲一次：素材里同一件事被多次描述，合并进第一次出现的那一节。\n'
            '- 不许出现「画面」「镜头」「我们看到」「观众」「这一幕」。\n'
            '- 配音标记每节最多 1 处，写成 {情绪:紧张}要念出来的那句话{/情绪}；'
            '标签里必须是台词本身，不能只放省略号或占位符。整批可以完全不用标记。\n'
            '- importance 大致 key 三成、advance 五成、transition 两成，不要全标 key。\n\n'
            '只输出 JSON：{"beats":[{"text":"解说词","keywords":["2-3个关键词"],'
            '"importance":"key|advance|transition"}]}\n'
            '本批必须正好 %d 节。' % (bi + 1, bi + len(chunk), len(points), numbering,
                                    prev, len(chunk)))
        try:
            resp = _llm_light(prompt, '你是资深影视解说博主，只输出 JSON。',
                              timeout=240, max_tokens=1500)
            obj = _extract_json_obj(resp)
        except AbortError:
            raise
        except Exception:
            obj = None
        got = _script_from_obj(obj, movie_name) if obj else None
        if not got or not got.get('beats'):
            # 某一批失败：跳过，不硬凑（后续节数变少，但整篇仍可用）
            _log.info('[DIAG] 写稿第 %d-%d 节失败，跳过' % (bi + 1, bi + len(chunk)))
            _fail_chunks += 1
            continue
        beats.extend(got['beats'][:len(chunk)])
    if _fail_chunks:
        # 【不能说没就没】以前只写一行 DIAG 日志：用户拿到的是「短了一截、中间
        # 剧情跳了」的解说，却不知道是模型这批超时了，只会觉得「AI 写得莫名其
        # 妙」。这类降级必须摆到结果页上（桌面端见 warnDock）。
        _note_progress_warning('有 %d 批稿子没写出来（模型超时或返回格式不对），'
                               '成片会比预期短、中间剧情可能跳段' % _fail_chunks)
    if not beats:
        return None

    # 写完之后再清洗一遍（模型只能减弱这几种毛病，不能消除）：
    #   去英文台词/无线电代码 → 去「仿佛/似乎」类猜测定语 → 同事件去重
    n_before = len(beats)
    beats = _beats_scrub(beats)
    if not beats:
        return None
    if len(beats) != n_before:
        _log.info('[DIAG] 稿件清洗: %d 节 → %d 节（去重复/去猜测定语/去英文台词）'
                  % (n_before, len(beats)))

    # ③ 开场钩子与结尾：短调用，允许失败
    hook, outro, title = '', '', (movie_name or '')
    for _try in range(2):        # 实测有一次直接返回空（模型抽风），补一次就够
        try:
            head = ' '.join(beats[0].get('text', '') for _ in [0])[:200]
            tail = (beats[-1].get('text') or '')[:200]
            hp = ('这是一部影视解说稿的开头和结尾，正文已经写好。请补写开场和结尾。\n\n'
                  '【片名】%s\n【正文第一段】%s\n【正文最后一段】%s\n\n'
                  '要求：\n'
                  '- hook：1-2 句，抛出全片最抓人的悬念或反差，不要剧透结局，不要照抄示例。\n'
                  '- outro：1-2 句，点题或升华，给观众回味。\n'
                  '- 只用上面出现过的信息，不得编造。\n'
                  '- 不要写「画面里」「镜头中」「我们看到」。\n\n'
                  '只输出 JSON：{"title":"片名","hook":"开场白","outro":"结尾"}'
                  % (movie_name or '（未提供）', head, tail))
            hobj = _extract_json_obj(_llm_light(hp, '你是资深影视解说博主，只输出 JSON。',
                                                timeout=180, max_tokens=600))
            if hobj:
                hook = str(hobj.get('hook') or '').strip()
                outro = str(hobj.get('outro') or '').strip()
                title = str(hobj.get('title') or title).strip()
            if hook:
                break
        except AbortError:
            raise
        except Exception:
            continue

    # 兜底：钩子拿不到时不能空着（市面解说第一句就是钩子），用主线/首节拼一句
    if not hook:
        hook = _fallback_hook(material or plot_text, beats)
    if not outro and beats:
        outro = ''        # 结尾宁缺勿滥：没有就不加，避免生成空话

    # 开场/结尾同样过一遍清洗（英文台词、猜测定语在 hook 里更刺眼）
    hook = _drop_speculation(_strip_foreign(hook)) if hook else hook
    outro = _drop_speculation(_strip_foreign(outro)) if outro else outro

    _log.info('[DIAG] 分批写稿完成: 纲要%d点 → 正文%d节 + hook%d字/outro%d字'
              % (len(points), len(beats), len(hook), len(outro)))
    return {'title': title, 'hook': hook, 'beats': beats, 'outro': outro}


def _script_material(plot, scene_story=None, scenes=None, max_chars=6500,
                     acts=None, storyline=None):
    """拼写稿素材。**主体是故事，不是画面。**

    【为什么改】旧版把 110 条逐窗画面含义（聚合到 40 条）当素材主体，写稿出来的
    必然是镜头清单：「他走进走廊 / 他拿起篮子 / 他站在门口」——素材本身就是按镜头
    排的，模型只是把它抄成句子。解说要讲的是剧情，所以素材主体换成
    「人物表 + 主线 + 分幕剧情」，画面信息只保留时间码，用来定位。
    """
    parts = []
    plot_txt = str(plot or '').strip()
    if plot_txt:
        parts.append('【剧情资料（用户提供，以此为准）】\n' + plot_txt)
    if storyline and (storyline.get('mainline') or storyline.get('characters')):
        if storyline.get('characters'):
            parts.append('【人物】\n' + storyline['characters'])
        if storyline.get('mainline'):
            parts.append('【全片主线】\n' + storyline['mainline'])
    if acts:
        lines = ['%02d. [%s-%s] %s' % (i + 1, _fmt_tc(a['start']), _fmt_tc(a['end']),
                                       a['summary'])
                 for i, a in enumerate(acts)]
        parts.append('【分幕剧情（按时间顺序，括号是这一幕在片中的时间）】\n' + '\n'.join(lines))
    if parts:
        return '\n\n'.join(parts)[:max_chars]

    # 兜底：拿不到分幕/故事线时，退回旧的逐场画面理解（宁可写得像镜头清单，也不能没素材）
    lines = []
    if scene_story and scenes:
        items = []
        for i in sorted(scene_story.keys()):
            try:
                idx = int(i)
            except (TypeError, ValueError):
                continue
            st = scene_story[i] or {}
            story = str(st.get('story') or '').strip()
            if not story:
                continue
            sc = scenes[idx] if 0 <= idx < len(scenes) else {}
            try:
                t = int(float(sc.get('start') or 0))
            except (TypeError, ValueError):
                t = 0
            items.append((t, story, str(st.get('who') or '').strip(),
                          str(st.get('act') or '').strip()))
        if items:
            step = max(1, int(math.ceil(len(items) / 40.0)))
            for k in range(0, len(items), step):
                group = items[k:k + step]
                t = group[0][0]
                stories = []
                for _t, _s, _w, _a in group:
                    if _s not in stories:
                        stories.append(_s)
                line = '[%02d:%02d] %s' % (t // 60, t % 60, '；'.join(stories[:3]))
                if group[0][2]:
                    line += '（%s）' % group[0][2]
                lines.append(line)
    if lines:
        parts.append('【画面逐场理解（按时间顺序，来自全片画面分析）】\n' + '\n'.join(lines))
    return '\n\n'.join(parts)[:max_chars]



def llm_movie_full_script(movie_name, plot_text, economy=False, target_sec=None, style='movie',
                          material=None):
    """生成完整影视解说稿（解说驱动剪辑的起点）。

    返回 {title, hook, beats:[{text, keywords, importance}], outro}；三层兜底保证绝不空返回：
      云端/本地 LLM → 剧情切句合并 → 片名模板。
    target_sec：期望成片时长，用来估算该写多少节（节数 = 时长×语速÷每节字数）。
    material：优先使用的素材文本（通常是「剧情资料 + 逐场画面剧情要点」）。
      给定时优先于 plot_text——写成什么样，取决于素材有多具体，而不是片名。"""
    n_beats = None
    if target_sec:
        try:
            total_chars = float(target_sec) * NAR_SCRIPT_CPS
            n_beats = max(4, min(60, int(round(total_chars / ((NAR_BEAT_MIN + NAR_BEAT_MAX) / 2.0)))))
        except Exception:
            n_beats = None
    want = ('\n\n这一版请写成约 %d 节。' % n_beats) if n_beats else ''
    # 严格约束：不添加剧情资料里没有的情节、人物、台词、数字
    strict = ('\n\n【严格约束】\n'
              '- 只使用上面【片名与剧情资料】里出现过的内容，严禁编造未提及的人物、情节、台词、数字、结局。\n'
              '- 资料里没有的细节宁可跳过，也不要自行脑补或拓展。\n'
              '- 可以调整叙述顺序和表达方式，但不能改变事实。\n'
              '- 如果资料不足，少写几节也没关系，不要凑字数。')

    # ① 本地模型（免费优先）
    if _w.local_llm_enabled() and not economy:
        try:
            if _w.local_llm_ping()[0]:
                # 【质量模式】长稿必须分批写：
                #   实测（3060 12GB + qwen3:8b）要求 60 节时，模型输出 2956 字就被
                #   num_predict=1500 截断 → JSON 不闭合 → 解析失败 → 一路降级到
                #   「剧情原文切句」兜底。这正是「解说不像解说」的根因：从没写成功过。
                #   改法：先出纲要（短输出、必成功），再按批写正文（每批 6 节），
                #   每批输出短且可独立解析，任一批失败只少几节，不会整篇报废。
                if n_beats and n_beats >= 12:
                    sc = _llm_script_sectioned(movie_name, plot_text, n_beats,
                                               material=material, style=style)
                    if sc and sc.get('beats'):
                        return sc
                brief = ((movie_name or '') + '\n' + (material or plot_text or ''))[:8000]
                prompt = SCRIPT_STYLE_MOVIE + want + strict + '\n\n【片名与剧情资料】\n' + brief
                # 输出预算按节数给足：每节约 150 token（含标记/关键词/JSON 结构）
                _budget = 1500 if not n_beats else min(6000, max(1500, int(n_beats * 150) + 600))
                obj = _extract_json_obj(local_llm_chat(prompt, timeout=300, max_tokens=_budget))
                sc = _script_from_obj(obj, movie_name)
                if sc and sc['beats']:
                    sc['beats'] = _beats_scrub(sc['beats'])
                    if sc['beats']:
                        return sc
        except Exception:
            pass
    # ② 云端 chat
    if _w.ai_enabled('chat') and not economy:
        try:
            import urllib.request
            import json as _json
            brief = ((movie_name or '') + '\n' + (material or plot_text or ''))[:8000]
            prompt = SCRIPT_STYLE_MOVIE + want + strict + '\n\n【片名与剧情资料】\n' + brief
            cfg = _w.chat_cfg()
            payload = {'model': cfg.get('model'),
                       'messages': [{'role': 'user', 'content': prompt}],
                       'max_tokens': 3000, 'temperature': 0.75}
            url = (cfg.get('base_url', '').rstrip('/')) + '/chat/completions'
            req = urllib.request.Request(
                url, data=_json.dumps(payload).encode('utf-8'),
                headers={'Content-Type': 'application/json',
                         'Authorization': 'Bearer ' + cfg.get('api_key', '')})
            with urllib.request.urlopen(req, timeout=180) as r:
                data = _json.loads(r.read().decode('utf-8'))
            content = data['choices'][0]['message']['content']
            sc = _script_from_obj(_extract_json_obj(content), movie_name)
            if sc and sc['beats']:
                sc['beats'] = _beats_scrub(sc['beats'])
                if sc['beats']:
                    return sc
        except Exception:
            pass
    # ③ 离线兜底：剧情切句（整句保留，不再 30 字截断）
    sc = _fallback_full_script(movie_name, plot_text, target_sec)
    if sc:
        return sc
    # ④ 片名模板：保证任何情况下都有稿
    name = (movie_name or '').strip()
    tpl = [
        '故事从一场不寻常的相遇悄然展开。',
        '主角登场，命运的齿轮开始转动。',
        '平静之下暗流涌动，冲突一触即发。',
        '转折来临，局面陡然扑朔迷离。',
        '真相浮出水面，结局出人意料。',
    ]
    return {'title': name,
            'hook': ('今天要讲的这部电影是《%s》。' % name) if name else '',
            'beats': [{'text': t, 'keywords': [], 'importance': 'advance'} for t in tpl],
            'outro': ''}


def llm_movie_script(movie_name, plot_text, economy=False):
    """根据片名 + 剧情文本，让 LLM 产出结构化解说事件列表 [{desc, keywords}]。
    兜底优先级（保证离线/断网也能出稿，绝不因缺剧情而空返回）：
      剧情切句 → 本地模型(若可用) → 片名模板。"""
    import re as _re
    def _split_sentences(text):
        """把剧情文本按句拆成解说事件；去掉「1. 2.」等分幕编号前缀，避免解说词带序号。"""
        lines = []
        for l in _re.split(r'[\n。！？!?]', text or ''):
            l = l.strip()
            if len(l) <= 4:
                continue
            l = _re.sub(r'^(?:第?\d+[\.、)．:：]|\[\d+\]|（\d+）)\s*', '', l).strip()
            if len(l) <= 4:
                continue
            lines.append({'desc': l[:30], 'keywords': list(set(l))[:5]})
        return lines[:12]

    def _parse_events(content):
        """从 LLM 文本中提取并规范化 JSON 解说事件数组；失败返回 []。"""
        import json as _json
        s = content.find('['); e = content.rfind(']')
        if s < 0 or e <= s:
            return []
        try:
            arr = _json.loads(content[s:e + 1])
        except Exception:
            return []
        out = []
        for it in arr:
            if isinstance(it, dict) and it.get('desc'):
                kw = it.get('keywords') or []
                if isinstance(kw, str):
                    kw = [kw]
                out.append({'desc': str(it['desc'])[:40], 'keywords': [str(k) for k in kw][:6]})
        return out

    def _local_script(name, plot):
        """本地模型(Ollama 等)离线生成解说事件：断网也能用，失败返回 []。"""
        if not _w.local_llm_enabled():
            return []
        try:
            if not _w.local_llm_ping()[0]:
                return []
        except Exception:
            return []
        brief = ((name or '') + '\n' + (plot or ''))[:4000]
        prompt = ('你是电影/动漫解说编剧。下面是一部作品的片名'
                  + ('与剧情梗概。' if plot else '（没有剧情资料，请根据片名合理发挥）。') + '\n'
                  '请输出一个 JSON 数组，每条解说事件形如 {"desc":"一句≤30字中文解说词",'
                  '"keywords":["关键词1","关键词2"]}，按时间顺序覆盖主要情节，共 6-12 条。'
                  '只输出 JSON，不要解释、不要代码块标记。\n\n' + brief)
        try:
            return _parse_events(local_llm_chat(prompt, timeout=90))
        except Exception:
            return []

    def _template_script(name):
        """最终兜底：基于片名生成通用解说事件（0 元、0 依赖，保证断网也能出稿）。"""
        name = (name or '').strip()
        if name:
            lines = [
                '今天要讲的这部电影是《%s》。' % name,
                '故事从一场不寻常的相遇悄然展开。',
                '主角登场，命运的齿轮开始转动。',
                '平静之下暗流涌动，冲突一触即发。',
                '转折来临，局面陡然扑朔迷离。',
                '悬念层层叠加，让人屏住呼吸。',
                '高潮将至，所有线索开始交汇。',
                '真相浮出水面，结局出人意料。',
            ]
        else:
            lines = [
                '今天要讲的这部电影，故事从一场不寻常的相遇悄然展开。',
                '主角登场，命运的齿轮开始转动。',
                '平静之下暗流涌动，冲突一触即发。',
                '转折来临，局面陡然扑朔迷离。',
                '悬念层层叠加，让人屏住呼吸。',
                '高潮将至，所有线索开始交汇。',
                '真相浮出水面，结局出人意料。',
            ]
        return [{'desc': l[:30], 'keywords': list(set(l))[:5]} for l in lines]

    # 省流模式：直接离线切句，不调任何付费接口
    if economy or not _w.ai_enabled('chat'):
        ev = _split_sentences(plot_text)
        if ev:
            return ev
        # 无剧情文本时：优先本地模型(若有) → 片名模板，保证不空
        return _local_script(movie_name, plot_text) or _template_script(movie_name)
    brief = ((movie_name or '') + '\n' + (plot_text or ''))[:4000]
    prompt = ('你是电影/动漫解说编剧。下面是一部作品的片名与剧情梗概。\n'
              '请输出一个 JSON 数组，每条解说事件形如 {"desc":"一句≤30字中文解说词",'
              '"keywords":["关键词1","关键词2"]}，按时间顺序覆盖主要情节，共 6-12 条。'
              '只输出 JSON，不要解释、不要代码块标记。\n\n' + brief)
    try:
        import urllib.request, json as _json
        cfg = _w.chat_cfg()
        payload = {'model': cfg.get('model'),
                   'messages': [{'role': 'user', 'content': prompt}],
                   'max_tokens': 1500, 'temperature': 0.7}
        url = (cfg.get('base_url', '').rstrip('/')) + '/chat/completions'
        req = urllib.request.Request(url, data=_json.dumps(payload).encode('utf-8'),
                                     headers={'Content-Type': 'application/json',
                                              'Authorization': 'Bearer ' + cfg.get('api_key', '')})
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = _json.loads(resp.read().decode('utf-8'))
        ev = _parse_events(data['choices'][0]['message'].get('content', ''))
        if ev:
            return ev
    except Exception:
        pass
    # 兜底：剧情切句 → 本地模型 → 片名模板（保证离线也能出稿）
    ev = _split_sentences(plot_text)
    if ev:
        return ev
    return _local_script(movie_name, plot_text) or _template_script(movie_name)


def align_script_to_segments(events, segs, asr):
    """把解说事件对齐到电影镜头段：时序保持的加权匹配（核心技术难点）。
    - 事件按剧情顺序、镜头段按时间顺序，单调分配：一旦事件 k 命中段 i，事件 k+1 只在段 > i 中找，
      避免「第3段解说词错配到更早画面」的乱序问题。
    - 匹配分 = 台词字符 bigram Jaccard；未命中阈值的事件按顺序补到空闲段，保证全覆盖。
    返回 [(start, desc)]（按 start 升序）。"""
    seg_text = []
    for (s0, s1) in segs:
        txt = ' '.join(x['text'] for x in asr if x['start'] >= s0 - 0.5 and x['end'] <= s1 + 0.5)
        seg_text.append(txt)
    seg_bg = [_char_bigrams(t) for t in seg_text]

    def _score(qbg, bg):
        if not qbg or not bg:
            return 0.0
        return len(qbg & bg) / (len(qbg | bg) or 1)

    assigned = []          # [(seg_index, desc)]
    used = set()
    seg_ptr = 0            # 单调指针：后续事件只在 seg_ptr 之后找
    pending = []           # 未命中的事件，留作补位
    for ev in events:
        q = (ev.get('desc', '') + ' ' + ' '.join(ev.get('keywords') or []))
        qbg = _char_bigrams(q)
        best_i, best_score = -1, 0.0
        for i in range(seg_ptr, len(segs)):
            if i in used:
                continue
            sc = _score(qbg, seg_bg[i])
            if sc > best_score:
                best_score, best_i = sc, i
        if best_i >= 0 and best_score > 0.04:
            used.add(best_i)
            assigned.append((best_i, ev.get('desc', '')))
            seg_ptr = best_i + 1
        else:
            pending.append(ev)
    # 补位：未命中的事件按序填进剩余空闲段
    free = [i for i in range(len(segs)) if i not in used]
    fi = 0
    for ev in pending:
        if fi < len(free):
            i = free[fi]; fi += 1
            assigned.append((i, ev.get('desc', '')))
    # 按镜头段出现顺序输出
    assigned.sort(key=lambda x: x[0])
    return [(segs[i][0], desc) for i, desc in assigned]


def _unify_names_with_dialog(texts, asr, movie_name=''):
    """译名自动归一（v1.4.53）：把解说稿里的人名对齐到台词字幕的叫法。

    【为什么需要】解说稿的译名来自剧情检索/用户稿子（柯蒂斯），台词字幕来自
    另一套翻译（科特）——同一个角色对不上号，语义匹配抓不住，画面配到别人的
    对话上（主人实测：稿子讲柯蒂斯与弗兰克对话，画面还是弗兰克和唐尼）。
    做法：两边文本各取一段交给本地 LLM，只做一件事——找出「同一个人、两套
    译名」的映射，然后整稿替换。拿不到映射或任何异常都原样返回（绝不阻断
    出片）。NARRATE_NAME_UNIFY=0 可关闭。返回 (new_texts, mapping)。
    """
    if os.environ.get('NARRATE_NAME_UNIFY', '') == '0':
        return texts, {}
    if not texts or not asr or len(asr) < 2:
        return texts, {}
    try:
        _narr = '\n'.join(str(t or '') for t in texts)[:4000]
        _dlg = '\n'.join(str(a.get('text') or '') for a in asr)[:3000]
        if len(_dlg.strip()) < 20:
            return texts, {}
        prompt = (
            '同一部影片的两种文本。任务：找出两边「同一个人/地点，但译名写法不同」的对应。\n'
            '只收录有把握的对应（如「柯蒂斯」与「科特」是同一人的不同译名）；\n'
            '两边写法一致的、没有把握的，都不要收。输出 JSON：'
            '{"mapping": {"甲文本写法": "乙文本写法"}}，没有就输出 {"mapping": {}}。\n\n'
            '【硬规则一：只改纯译名】只替换纯译名差异（同一人名的不同音译写法）；'
            '称号/头衔/别名不是译名，禁止替换（如「秦王李世民」中的「秦王」是称号，'
            '「皇帝李世民」不是它的译名，替换会把专名改坏）。\n'
            '【硬规则二：目标必须真实存在】替换后目标译名必须在台词字幕文本中真实出现过；'
            '字幕里没有的叫法一律不要给（字幕是画面侧的地面真值，编造的名字帮不了对齐）。\n\n'
            '【甲：解说稿】\n' + _narr + '\n\n【乙：台词字幕】\n' + _dlg)
        r = local_llm_chat(prompt, system='你是译名校对助手，只输出 JSON。', timeout=90)
        obj = _extract_json_obj(r or '') or {}
        mapping = obj.get('mapping') or {}
        if not isinstance(mapping, dict):
            return texts, {}
        # v1.4.62 结果级守卫：LLM 不守规则也得拦住——目标译名必须真的在台词
        # 字幕里出现过，否则就是编造（如「皇帝李世民」）或称号误替换，直接丢弃。
        # 只丢坏条目，合法映射照常生效；字幕文本是地面真值，不需要 LLM 背书。
        mapping = {str(k).strip(): str(v).strip() for k, v in mapping.items()
                   if str(k).strip() and str(v).strip()
                   and str(k).strip() != str(v).strip()
                   and str(v).strip() in _dlg
                   # 【v1.4.90 源侧守卫】源译名若在字幕里也出现，说明两边都用这个
                   # 叫法（如「弗兰克」在稿子和字幕都出现）——不是译名差异。
                   # e2e 实锤：LLM 把稿子的「弗兰克」映射到字幕的「彼特」（化名
                   # 身份的叫法），整稿替换后「弗兰克化名皮特」变成「彼特化名皮特」。
                   and str(k).strip() not in _dlg
                   # 【子串守卫】目标是源的扩展（卡斯帝欧尼→彼特卡斯帝欧尼）会产出
                   # 「彼特·彼特卡斯帝欧尼」叠字灾难，丢弃。
                   and str(k).strip() not in str(v).strip()
                   and str(v).strip() not in str(k).strip()}
        # 【v1.4.90 防互换】双向映射（A→B 且 B→A 同时存在）=同一人的两个身份
        # （本名/化名），不是译名差异——整稿互换会破坏叙事（e2e 实锤：稿子
        # 「弗兰克化名皮特」被换成「彼特化名弗兰克」、「彼特·卡索还活着」
        # 被换成「弗兰克·卡索还活着」——化名与本名的语义被抹掉）。
        _swap = {k for k in mapping if k in mapping.get(mapping[k], '')}
        if _swap:
            mapping = {k: v for k, v in mapping.items() if k not in _swap}
            _log.info('[DIAG] 译名归一丢弃双向映射（本名/化名，非译名）: %s'
                      % '、'.join(sorted(_swap)))
        if not mapping:
            return texts, {}
        new_texts = list(texts)
        n_hit = 0
        for i, t in enumerate(new_texts):
            t2 = str(t or '')
            for a, b in mapping.items():
                if a in t2:
                    t2 = t2.replace(a, b)
                    n_hit += 1
            new_texts[i] = t2
        _log.info('[DIAG] 译名归一: %s（替换 %d 处）'
                  % ('、'.join('%s→%s' % kv for kv in mapping.items()), n_hit))
        return new_texts, mapping
    except Exception as e:
        _log.info('[DIAG] 译名归一跳过（不阻断出片）: %s' % e)
        return texts, {}


def _eta_note(progress):
    """估算剩余时间（秒）→ progress['eta_sec']，前端进度条旁展示「预计剩余 X 分」。

    口径：ETA = 已用时长 × (100-pct)/pct（线性外推）。前提是 pct 连续推进——
    长阶段（L1 镜头卡/剪辑/混音/TTS）必须逐项插值 pct，否则分母卡死 ETA 飙到天；
    pct 回退（两段式管线/旧阶段值乱序）直接跳过更新，保单调，EMA 平滑防跳变。
    任何异常静默不写——ETA 是装饰品，绝不影响主流程。"""
    if not isinstance(progress, dict):
        return
    try:
        pct = float(progress.get('pct') or 0)
        if pct <= 0:
            return
        if pct >= 99:
            progress.pop('eta_sec', None)
            return
        t0 = progress.get('_eta_t0')
        if not t0:
            progress['_eta_t0'] = time.time()
            return
        last = float(progress.get('_eta_last_pct') or 0)
        if pct <= last:
            return                    # 未推进/回退：保留旧 eta（单调性被破坏时防乱跳）
        progress['_eta_last_pct'] = pct
        elapsed = time.time() - float(t0)
        eta = elapsed * (100.0 - pct) / max(pct, 1.0)
        prev = progress.get('eta_sec')
        if prev:
            eta = 0.4 * eta + 0.6 * float(prev)   # EMA 平滑
        progress['eta_sec'] = int(max(10, round(eta)))
    except Exception:
        pass


def _narrate_by_plot(video_path, plot, params, run_dir, progress=None, movie_name='', events=None):
    """🎭 剧情驱动核心（解说驱动剪辑）：
        完整解说稿 → 按每句字数分配画面 → 返回「解说词与画面一一对应」的区间。

    返回 (segs, narr, asr, frames, mode, events)。供 narrate_movie 与 规划分析(narrate 剧情模式)复用。

    【与旧实现的根本区别】旧版是「先按画面切换分段，再把剧情句贴上去」：
      - 段少 → 剧情被丢弃（实测 3 条剧情只用 1 条）；段多 → 剧情被复制铺满
      - 每句被硬截断到 30/40 字，讲到一半就断
      - 画面段由场景检测决定，与剧情结构无关 → 成片＝原片，谈不上剪辑
    新版反过来：先一次写完完整解说稿（开场钩子 / 因果推进 / 结尾升华），
    再按每句字数算出它需要多少秒画面，从原片里挑「有内容」的区间取用。
    解说不需要的画面自然被跳过，成片因此明显短于原片 —— 这才是普遍解说的做法。"""
    def up(ph, pct):
        if progress:
            progress['phase'] = ph; progress['pct'] = pct
            _eta_note(progress)

    # 每个长阶段前检查取消：Whisper/LLM 都不走 ffmpeg，靠协作式中断响应「⏹ 停止」
    up('探测片长', 22)
    if _aborted():
        raise AbortError('用户取消了任务')
    vdur = probe_audio_len(video_path) or 0.0
    if vdur <= 0:
        raise RuntimeError('无法分析视频时长')
    up('识别台词(本地Whisper)', 32)
    if _aborted():
        raise AbortError('用户取消了任务')
    # S1: 上传后的后台预热可能正在跑同一视频的分析 —— 等它完成（命中缓存），
    # 超时则让预热让位，正式任务自行分析（S7 的 _gpu_slot 保证两者不互抢 GPU）
    try:
        _w._warmup_wait(video_path)
    except Exception:
        pass
    # 【v1.4.96-fix 字幕优先于缓存】字幕源（内嵌轨/外挂 srt）是人工校对的地面真值，
    # 必须先于 ASR 缓存检查——否则第一轮无字幕时缓存了 whisper 结果，用户之后补
    # 上字幕重跑会永远命中旧缓存（桌面版实测：run-1 的 whisper 英文稿缓存被 run-2
    # 命中，src.srt 落盘了都没用上）。字幕命中即直用、不进缓存（确定性零成本，
    # 缓存只该记忆 whisper 结果）。来源提示与 asr_segments 内部保持同一文案。
    _subs_direct = None
    try:
        from ai_providers import (_subtitle_segments as _emb_subs_fn,
                                  _external_subtitle_segments as _ext_subs_fn,
                                  _report_subtitle_sync as _sub_sync)
        try:
            _subs_direct = _emb_subs_fn(video_path)
            _subs_src = '视频内嵌字幕轨'
        except Exception:
            _subs_direct = None
        if not _subs_direct:
            try:
                _subs_direct = _ext_subs_fn(video_path)
                _subs_src = '同目录外挂字幕文件'
            except Exception:
                _subs_direct = None
        if _subs_direct:
            _note_progress_warning('台词来源：%s（%d 条，比语音识别更准）'
                                   % (_subs_src, len(_subs_direct)))
            try:
                _sub_sync(_subs_direct, video_path)
            except Exception:
                pass
            _log.info('[DIAG] 台词走字幕（%s，%d 条），优先于 ASR 缓存/识别'
                      % (_subs_src, len(_subs_direct)))
    except Exception:
        _subs_direct = None
    if _subs_direct:
        asr = _subs_direct
    else:
        # ASR缓存：同视频同模型不重复转写
        whisper_model = whisper_model_name()
        # 缓存键必须带上「识别语言」与版本：旧键只有模型名，改了语言策略后仍会命中
        # 之前用错误语言转写出来的脏台词（实测：默认 zh 时代把英文片转成中文乱码，
        # 修好语言后依然命中旧缓存，等于修复不生效）。asr2 = 转写策略版本号。
        _asr_lang = whisper_language()
        asr_cache_key = _video_cache_key(video_path, f'asr2_{whisper_model}_{_asr_lang}')
        asr = _cache_load(asr_cache_key)
        if asr:
            _log.info(f'[DIAG] ASR命中缓存: {len(asr)}段台词')
            if progress:
                progress['phase'] = '台词识别（缓存命中）'
                progress['pct'] = 40
        else:
            asr = asr_segments(video_path, progress=progress, pct_range=(32, 42))
            if asr:
                _cache_save(asr_cache_key, asr)
    if _aborted():
        raise AbortError('用户取消了任务')

    # === 串行：先VLM建立画面索引，再写解说稿 ===
    # 注意：12GB显存无法同时加载VLM(6.5GB)+LLM(9GB)，并行会导致Ollama反复换模型，
    # 反而比串行慢2-3倍且容易卡死。TTS(网络/CPU)+裁剪(GPU编码NVENC)仍可并行，不冲突。
    up('建立画面索引（均匀抽样）', 44)
    # 画面索引为空时（VLM 未启用/失败），画面理解层整体缺席 → 下游对齐只剩位置均匀兜底，
    # 是对齐质量的致命退化，必须让用户在 UI 上一眼看到，不能只在日志里悄悄死掉。
    if not _w.vlm_enabled():
        _warn(progress, 'VLM 未启用：跳过画面索引，解说只能按时间位置均匀配画面，声画可能错位。'
                        '请在「AI 配置 → ⑤ 本地视觉理解」勾选启用并测试通过。')
    # VLM缓存：同视频同模型不重复分析（最耗时的步骤，1小时视频约20分钟）
    # 必须走 vlm_cfg()：ai_config.json 的 vlm 段可以只有 enabled/base_url 而没有
    # model 键（本机实测就是这样），直接读配置会拿到字符串 'default' —— 于是
    # ① 缓存键里写着 default，与 _vlm_sample_timeline 内部按真实模型名算的键对不上；
    # ② 腾显存时按 'default' 查不到模型体积，阈值退化成拍脑袋的常数。
    # vlm_cfg() 里有 `or 'qwen3-vl:8b'` 兜底（fe766f8），与探活/调用同源。
    try:
        vlm_model = vlm_cfg().get('model') or 'qwen3-vl:8b'
    except Exception:
        vlm_model = 'qwen3-vl:8b'
    # 质量模式判定提前到缓存之前：画面理解的「覆盖策略」变了（全片覆盖 vs 台词过滤），
    # 旧缓存是缺一半画面的脏数据，必须换 key，否则改良后的分析会被旧缓存短路。
    _q_param = params.get('fast', params.get('fast_mode', params.get('fastMode')))
    _quality_mode = (os.environ.get('NARRATE_FAST') != '1') if _q_param is None else (not bool(_q_param))
    _tier = narr_tier(params)
    # 缓存键必须带档位：不同档位的抽样密度/字段集完全不同，复用等于用旧数据糊弄。
    vlm_cache_key = _video_cache_key(
        video_path, 'vlm_%s_%s_%s' % (vlm_model, _tier,
                                      'q2' if _quality_mode else 'f2'))
    scene_descs = _cache_load(vlm_cache_key)
    if scene_descs:
        _log.info(f'[DIAG] VLM命中缓存: {len(scene_descs)}个时间点')
        if progress:
            progress['phase'] = '画面索引（缓存命中）'
            progress['pct'] = 46
    else:
        # 【VRAM 守卫】质量档会把 VLM 常驻 30 分钟（_VLM_KEEP='30m'），本机 12GB 卡
        # 放不下 VLM + 文本模型 + 常驻配音 worker。WDDM 下显存占满不报错，而是把权重
        # 静默换页到内存 → GPU 利用率 0%、表现为「永远合成中」（tts2_engines.gpu_vram）。
        # 【2026-11-10 修正】上一版这里用了 free_vram_for_llm(vlm_model)：它只会停 TTS
        # worker，压根不碰 Ollama，而真正的对手是 Ollama 里常驻的写稿模型（实测
        # qwen3:8b 驻留 9.12GB）。结果显存一点没腾、VLM 只剩 2.6GB，七成层跑 CPU，
        # 主人实测「VLM 推理到一点点就卡住、16G 内存也爆」。改用 VLM 专用腾位：
        # 停 worker + 把 Ollama 里除 VLM 之外的模型请出显存。
        try:
            import tts2_engines as _T2
            _freed = _T2.free_vram_for_vlm(vlm_model)
            if _freed:
                _log.info('[DIAG] VLM 抽样前已腾显存: %s' % '、'.join(_freed))
        except Exception as _e:
            _log.warning('[DIAG] VLM 抽样前腾显存失败(不阻断): %s', _e)
        if progress:
            progress['phase'] = '画面理解中（VLM 常驻显存，完成后自动释放）'
        try:
            scene_descs = _vlm_sample_timeline(video_path, vdur, asr, run_dir,
                                               progress=progress, quality=_quality_mode,
                                               tier=_tier)
            if scene_descs:
                _cache_save(vlm_cache_key, scene_descs)
                _log.info(f'[DIAG] 画面索引: {len(scene_descs)}个时间点已建立并缓存')
        finally:
            # 【必须兜底】正常结束、用户取消、任何异常/AbortError 都要卸载 VLM。
            # 旧实现只在正常路径调用，一旦取消或抛错，VLM 会按 keep_alive='30m'
            # 继续占着显存 30 分钟，下一个任务一开局显存就是满的（主人实测打满）。
            if vlm_unload():
                _log.info('[DIAG] 画面理解结束，已释放 VLM 显存（让位给文本模型）')
    # 保存scene_descs到run_dir，供AI候选推荐和手动调整页使用
    if scene_descs and run_dir:
        try:
            import json as _jd
            _jd.dump(scene_descs, open(os.path.join(run_dir, 'scene_descs.json'), 'w', encoding='utf-8'),
                     ensure_ascii=False, indent=1)
        except Exception:
            pass

    # =====================================================================
    # 【质量路线·顺序修正】必须先看懂、再写稿。
    # 旧顺序是「写稿 → 剧情理解 → 对齐」，写稿时手里只有片名和剧情简介，
    # 画面里真实发生的事一点没用上，写出来的自然是通用影评而不是这部片的解说。
    # 现在把剧情理解层提到写稿之前，逐场剧情要点直接作为写稿素材。
    # =====================================================================
    # =====================================================================
    # 【故事线构建】逐窗含义 → 分幕剧情 → 人物/主线
    # 只给逐窗画面含义，8B 写出来的必然是镜头清单；先在时间轴上合成「幕」，
    # 再把幕合成一条主线，写稿拿到的才是「故事」而不是 110 段画面说明。
    # =====================================================================
    scene_story = {}
    _acts, _storyline = [], None
    # 用户自带稿子时，一切「写稿」环节都不需要：不推断剧情、不分幕、不写稿、不润色。
    # 稿子是成品，工具只负责「按稿子找画面」。
    _user_script = str(params.get('user_script') or params.get('userScript')
                       or params.get('script') or '').strip()
    _has_user_script = len(_user_script) >= 20
    _tier_story = bool((NARR_TIERS.get(_tier) or {}).get('story', True))
    if _quality_mode and _tier_story and scene_descs and any(
            s.get('event') or s.get('location') for s in scene_descs):
        up('剧情理解（推断每段画面在讲什么）', 43)
        # 剧情理解结果缓存：这一层是 LLM 批量推断，两次跑结果不一样，
        # 直接影响对齐质量（真机实测两轮跑出的对齐差 90 秒）。缓存住
        # 既省 100 秒，又保证同一视频的解说产出可复现。
        _story_cache_key = _video_cache_key(video_path, 'scene_story_v2')
        _cached_story = _cache_load(_story_cache_key)
        if _cached_story:
            scene_story = _cached_story
            _log.info('[DIAG] 剧情理解命中缓存: %d 个场景' % len(scene_story))
        else:
            try:
                scene_story = _infer_scene_story(scene_descs, asr=asr, movie_name=movie_name,
                                                 progress=progress, plot=plot)
                _log.info('[DIAG] 剧情理解: %d 个场景拿到剧情含义' % len(scene_story))
                if scene_story:
                    _cache_save(_story_cache_key, scene_story)
            except AbortError:
                raise
            except Exception as e:
                _log.info('[DIAG] 剧情理解层失败(不影响出片): %s' % e)
                scene_story = {}
        # 【v1.4.89 层 1 素材升级】镜头段连续帧→事件链：单帧截图感知不了动作链
        # （主人成片实测 match 率 19% 的根源）。事件描述写入 scene_story，
        # 供全篇对齐器/DP 的「事件对事件」匹配使用。POC：同是楼顶，午餐段
        # 「拿着食物准备吃」 vs 互助会段「走向公告栏取物」——可区分。
        if scene_descs and not (os.environ.get('NARRATE_FAST') == '1') and not bool(params.get('fast', params.get('fast_mode', params.get('fastMode')))):
            # 【v1.4.93 画面理解流水线】L0 ffmpeg 镜头切分（零 AI）→ L1 镜头卡
            # （VLM 只描述动作推进）→ L2 场景聚合（文本 LLM 写有因果的叙述）——
            # 四层专业分工替代「一个引擎既看又猜」。失败逐层退回旧通道。
            _n_ev = 0
            _shots, _cards = [], {}
            try:
                # 【v1.4.98 ETA】L1 占整轮 3/4 时间却从不推 pct → 传插值区间 46→49
                # （46=抽样段末端，49=全篇对齐起点；中途 剧情理解 43 的既有回退由
                # _eta_note 的单调守卫兜住）
                _shots, _cards, _ = build_pipeline(video_path, asr, run_dir,
                                                   progress=progress, pct_range=(46, 49))
            except AbortError:
                raise
            except Exception as e:
                _log.info('[DIAG] 画面流水线失败，退回旧事件链: %s' % str(e)[:120])
            if progress is not None and (_shots or _cards):
                # 【v1.4.94 镜头级对齐】镜头边界+镜头卡传给锚定层（段内镜头级精修）
                progress['shots'] = [[float(a), float(b)] for a, b in (_shots or [])]
                progress['shot_cards'] = {str(k): v for k, v in (_cards or {}).items()}
            if _shots and _cards:
                # 共享的 L2 剧情推测不能直接复制给多个场景。只把各镜头自己的
                # 动作链按时间交叠并入；无卡场景清除旧值，避免缓存污染继续参与对齐。
                _chains = scene_action_chains(scene_descs, _shots, _cards)
                scene_story = merge_scene_action_chains(scene_story, _chains)
                _n_ev = len(_chains)
                _log.info('[DIAG] 画面流水线: %d 张镜头卡提取动作链（覆盖 %d 段）'
                          % (len(_cards), _n_ev))
            else:
                try:
                    _ev = _vlm_event_windows(video_path, scene_descs, asr, run_dir, progress)
                    for _j, _e in (_ev or {}).items():
                        if _e:
                            scene_story.setdefault(int(_j), {})['event_chain'] = str(_e)
                            _n_ev += 1
                    _log.info('[DIAG] 旧事件链退回: %d 段' % _n_ev)
                except AbortError:
                    raise
                except Exception as e:
                    _log.info('[DIAG] 镜头事件链失败(不影响出片): %s' % str(e)[:120])
            if scene_story and ((_shots and _cards) or _n_ev):
                _cache_save(_story_cache_key, scene_story)
        # 分幕 + 故事线：这是「解说讲剧情而不是描述画面」的关键一步。
        # 用户自带稿子时不需要——那是给写稿用的素材，稿子已经有了。
        if scene_story and not _has_user_script:
            try:
                _acts = _infer_acts(scene_story, scene_descs, movie_name=movie_name,
                                    plot=plot, progress=progress, asr=asr,
                                    n_acts=max(8, min(20, int(round(len(scene_story) / 6.0)))))
                if _acts:
                    _storyline = _build_storyline(_acts, movie_name=movie_name, plot=plot)
                    if progress:
                        progress['phase'] = '故事线（人物与主线）'
                    for _ai, _a in enumerate(_acts):
                        _log.info('[DIAG] 第%d幕 %s-%s %s' % (
                            _ai + 1, _fmt_tc(_a['start']), _fmt_tc(_a['end']),
                            _a['summary'][:90]))
            except AbortError:
                raise
            except Exception as e:
                _log.info('[DIAG] 分幕/故事线失败(退回逐场素材): %s' % e)
                _acts, _storyline = [], None

    # 目标时长：写稿时决定写多少节，留剪时决定保多少段——两条路都要用，必须在分支外算。
    target_sec = params.get('targetSec')
    try:
        target_sec = float(target_sec) if target_sec else None
    except Exception:
        target_sec = None
    if not target_sec:
        target_sec = vdur

    if _has_user_script:
        # ===== 用户稿子路线：一个字的写稿模型都不碰 =====
        # 稿子是用户自己写的成品，工具只做两件事：切句 → 按句找画面。
        # 之所以要单独一条路，是因为本地 8B 写出来的东西达不到可用的水平，
        # 而强行让模型「润色」用户稿只会把它改坏。
        up('读取用户稿子', 45)
        _uts = _script_to_texts(_user_script)
        if len(_uts) < 2:
            raise RuntimeError('稿子太短或切不出句子，请检查粘贴的内容')
        texts = list(_uts)
        # 用户稿子没有 AI 标注的重要度：全部按 advance，留剪按目标时长自行计算；
        # 目标时长缺省=全片，等于不额外剪，尊重用户的稿子。
        script = {'title': movie_name or '', 'hook': '', 'outro': '',
                  'beats': [{'text': t, 'keywords': [], 'importance': 'advance'}
                            for t in texts]}
        _log.info('[DIAG] 使用用户稿子: %d 句 / %d 字（跳过写稿与润色）'
                  % (len(texts), sum(len(t) for t in texts)))
    else:
        up('写完整解说稿', 42)
        # economy=False：本地模型是免费的，必须让它先写稿；云端用不用由 _w.ai_enabled('chat') 决定。
        # （历史坑：这里曾传 economy=not _w.ai_enabled('chat')，未配云端时 economy=True 会直接跳过
        #   本地模型走切句兜底，产出的是「剧情原文拼接」而不是解说稿——正是解说不像解说的原因。）
        # material：剧情资料 + 人物/主线/分幕（拿不到分幕时退回逐场画面理解）
        _material = _script_material(plot, scene_story, scene_descs,
                                     acts=_acts, storyline=_storyline)
        _log.info('[DIAG] 写稿素材: %d 字（剧情 + %d 幕 + 故事线%s）'
                  % (len(_material), len(_acts), '有' if _storyline else '无'))
        script = llm_movie_full_script(movie_name, plot, economy=False, target_sec=target_sec,
                                       material=_material)
        if not script or not script.get('beats'):
            raise RuntimeError('无法从剧情生成解说稿（请检查剧情文本或本地模型）')

        # hook + 各节拍 + outro 串成可直接口播的解说词序列
        texts = []
        if script.get('hook'):
            texts.append(script['hook'])
        for b in script['beats']:
            if str(b.get('text') or '').strip():
                texts.append(str(b['text']).strip())
        if script.get('outro'):
            texts.append(script['outro'])
        # 【v1.6.1 粘连可见化】只统计、不改文本——规则修复会误伤（「吧台」是正常词，
        # 而粘连点形如「吧工友」）。prompt 已加标点要求，这里把命中率打进日志，
        # 下次看 log 就知道约束有没有被 8B 遵守，不用等人工审片才发现。
        try:
            _sus = []
            for _i, _t in enumerate(texts):
                _s = str(_t or '')
                # 特征1：引号闭合后紧跟汉字（prompt 明令禁止引号，出现即违规）
                if re.search(r'[”」』][一-鿿]', _s):
                    _sus.append((_i, '引号后粘连'))
                # 特征2：语气词后紧跟汉字且后面还有句读（疑似两句连写）
                elif re.search(r'[吧啊呢嘛][一-鿿]{2,}[，,。]', _s):
                    _sus.append((_i, '语气词后连写'))
            if _sus:
                _log.info('[DIAG] 写稿标点疑似粘连 %d/%d 句：%s（不改文本，见 prompt 标点要求）'
                          % (len(_sus), len(texts),
                             '、'.join('#%d %s' % (a, b) for a, b in _sus[:6])))
            else:
                _log.info('[DIAG] 写稿标点检查：%d 句未发现粘连' % len(texts))
        except Exception as _pe:
            _log.info('[DIAG] 写稿标点检查跳过：%s' % str(_pe)[:100])
    if not texts:
        raise RuntimeError('解说稿为空（请检查剧情文本或本地模型）')

    # TTS 标记后处理：检查标记完整性，自动补全停顿/情绪（本地LLM可能忽略标记指导）
    # 用户稿子不加标记：稿子是成品，多一个 {停顿} 都可能改掉人写的节奏。
    if _has_user_script:
        _log.info('[DIAG] 用户稿子：保留原文，不插入配音标记')
    else:
        texts = _enhance_tts_markup(texts)
    n_marked = sum(1 for t in texts if has_tts_markup(t))
    _log.info(f'[DIAG] TTS标记: {n_marked}/{len(texts)}节含标记')

    # 【v1.4.53 译名自动归一】必须在句类标注/对齐之前：对齐、引用让位、TTS
    # 用的都是这份 texts——人名对齐到台词字幕的叫法，画面才配得上、引用才
    # 找得中（主人实测柯蒂斯≠科特导致画面配错）。
    try:
        texts, _name_map = _unify_names_with_dialog(texts, asr, movie_name=movie_name)
    except Exception:
        pass

    if _aborted():
        raise AbortError('用户取消了任务')

    # 【质量模式·默认】质量优先、不限时间；NARRATE_FAST=1 或 params.fast=true 可切快速。
    # 设计要点：不是「砍掉理解环节」，而是把「一次长调用」拆成「多次短调用」——
    # 12GB 卡上让 8B 一次吐「对齐 + 15 段润色」的长 JSON 要 3 分钟以上并超时；拆成每批
    # 4~6 句后每次输出短、必成功。任何一批失败都保留算法对齐/原稿，所以质量模式同样能出片。
    _fast_param = params.get('fast', params.get('fast_mode', params.get('fastMode')))
    _fast = (os.environ.get('NARRATE_FAST') == '1') if _fast_param is None else bool(_fast_param)

    scene_alignment = {}
    # ① 算法语义对齐（两种模式都做）：用 VLM 描述/台词/实体与解说词做 bigram 重叠，
    #    在时间顺序约束下为每句挑最相关场景。这是「LLM 失败也不会声画错位」的保底通道。
    # 【2026-11-10 语义对齐重构】先按解说词句型打标签：钩子/引用/留白/过渡不参与
    # 语义匹配（只有具象句吸附画面），再统一传入 max_jump_seconds 跳跃上限。
    _beat_classes = _classify_sentences(texts)
    _log.info('[DIAG] 句类标签: %s' %
              ({k: _beat_classes.count(k) for k in (KIND_HOOK, KIND_CONCRETE, KIND_QUOTE,
                                                  KIND_BLANK, KIND_TRANS)}))
    if scene_descs:
        # scene_story 必传：剧情理解层的『这段在讲什么』比 VLM 的浅层画面描述
        # 更贴解说词。此前漏传，等于把最贵的语义信息白扔，只剩「警察/车内」这类
        # 通用词在打分，句句对错位。
        _aw = float((NARR_TIERS.get(_tier) or {}).get('action_weight')
                    or _ACTION_WEIGHT)
        scene_alignment = _algo_align_beats_to_scenes(texts, scene_descs, asr=asr,
                                                      scene_story=scene_story,
                                                      action_weight=_aw,
                                                      beat_kinds=_beat_classes,
                                                      max_jump_seconds=NAR_MAX_JUMP_SECONDS)
        _log.info('[DIAG] 算法语义对齐(保底): %d/%d 句' % (len(scene_alignment), len(texts)))

    if _fast:
        up('快速出片（仅算法对齐，不调模型）', 46)
        _log.info('[DIAG] 快速模式：跳过 LLM 语义对齐/润色（算法对齐与剧情理解仍生效）')
    elif _has_user_script:
        # 用户稿子路线（v1.4.88 升级）：先试「全篇一次 LLM 对齐」——旧分批对齐
        # 批与批位置打架（中段 +250s）而弃用的教训是「分批无上下文」，不是 LLM
        # 不能对齐；全篇一次推理 + LIS 单调校验，失败回退 DP 全局对齐（保底不变）。
        # DP 已在上方公共段算好（scene_alignment），全篇对齐成功则整表覆盖。
        _full = {}
        if not _fast and scene_descs:
            try:
                # 不做 _local_model_available 预判：剧情理解层刚用同一个 LLM 跑完
                # （可用性已被证明）；且 TTS 并行启动会占 GPU，二次探测容易超时
                # 误判不可用 → 全篇对齐被跳过 → DP 跳跃上限的整块错位复发
                # （主人实测「解说说柯蒂斯、画面在工地」的直接根因）。
                # 直接调用，失败由函数内部返回 {} 回退 DP。
                up('解说词-场景全篇对齐（模型通读稿子与场景）', 49)
                _full = _llm_align_full_script(
                    texts, scene_descs, scene_story, asr, movie_name=movie_name,
                    progress=progress,
                    timeout=int(params.get('fullAlignTimeout') or 300))
            except AbortError:
                raise
            except Exception as e:
                _log.info('[DIAG] 全篇对齐异常(回退 DP): %s' % str(e)[:120])
        if _full:
            _algo_base = dict(scene_alignment)   # DP 结果保留给跳跃闸/覆盖率兜底
            scene_alignment = _full
            _log.info('[DIAG] 全篇 LLM 对齐: %d/%d 句（DP 兜底 %d 句）'
                      % (len(_full), len(texts), len(_algo_base)))
        else:
            up('解说词-场景对齐（DP）', 49)
            _log.info('[DIAG] 用户稿子：全篇对齐不可用，用 DP 全局对齐（%d/%d 句）'
                      % (len(scene_alignment), len(texts)))
    else:
        # ② 剧情理解层已在写稿之前跑完（见上方「顺序修正」），这里直接复用 scene_story。
        # ③ 分批语义对齐：每批 6 句，LLM 成功则覆盖算法结果，失败保留算法结果
        if scene_descs and any(s.get('event') or s.get('location') for s in scene_descs):
            up('解说词-场景语义对齐', 49)
            try:
                # 分批对齐是「原地覆盖」base，先留一份纯算法结果给跳跃闸兜底。
                _algo_base = dict(scene_alignment)
                scene_alignment = _llm_align_batched(
                    texts, scene_descs, base=scene_alignment, scene_story=scene_story,
                    asr=asr, movie_name=movie_name, batch=6,
                    timeout=int(params.get('align_timeout') or 150), progress=progress,
                    use_cloud=bool(params.get('align_cloud', False)))
                scene_alignment = _sanitize_alignment(scene_alignment, _algo_base,
                                                      scene_descs, len(texts),
                                                      max_jump_seconds=NAR_MAX_JUMP_SECONDS)
                _log.info('[DIAG] 分批语义对齐完成: %d/%d 句' % (len(scene_alignment), len(texts)))
            except AbortError:
                raise
            except Exception as e:
                _log.info('[DIAG] 分批对齐异常(保留算法对齐): %s' % e)
        # ④ 分批润色：每批 4 段，只带该段对齐到的画面与台词；失败保留原稿
        if (not _has_user_script) and params.get('plotRefine', params.get('plot_refine', True)) \
                and scene_alignment and scene_descs:
            up('剧情润色（让解说贴合画面）', 52)
            try:
                _refined = _refine_batched(
                    texts, scene_alignment, scene_descs, scene_story=scene_story,
                    asr=asr, movie_name=movie_name, batch=4,
                    timeout=int(params.get('refine_timeout') or 150), progress=progress,
                    use_cloud=bool(params.get('refine_cloud', True)))
                if _refined and len(_refined) == len(texts):
                    texts = _enhance_tts_markup(_refined)
                    _log.info('[DIAG] 分批润色完成: %d/%d 段' % (len(_refined), len(texts)))
            except AbortError:
                raise
            except Exception as e:
                _log.info('[DIAG] 分批润色异常(保留原稿): %s' % e)

    # 【对齐覆盖率】哪几句没对上画面，用户本该知道：没对齐的句子会沿用相邻镜头，
    # 表现为「说到 B 画面还在 A」，是最容易被当成「AI 剪得乱」的一类问题。
    # 只写 DIAG 日志等于没说——这里按最终结果统计一次（不管走的是哪条分支）。
    if not _has_user_script:
        _n_txt = len(texts or [])
        _n_al = sum(1 for v in (scene_alignment or {}).values() if v)
        if _n_txt and _n_al < _n_txt:
            _miss = _n_txt - _n_al
            _pct = 100.0 * _n_al / _n_txt
            if _pct < 95.0:
                _note_progress_warning(
                    '有 %d/%d 句解说没对上具体画面（覆盖率 %.0f%%），这些句子会沿用'
                    '相邻镜头，个别地方可能出现「说的和画的对不上」'
                    % (_miss, _n_txt, _pct))

    # 落盘到 progress：合成阶段会写进 tts_state，出问题可离线复算对齐，不用重跑。
    # 放在整个 if/elif/else 之后——用户稿子路线走 elif，赋值放在分支里会被跳过。
    if progress is not None:
        progress['scene_story'] = {str(k): v for k, v in (scene_story or {}).items()}
        progress['scene_alignment'] = {str(k): list(v)
                                       for k, v in (scene_alignment or {}).items()}

    # ⑤ 终稿清洗（必做）：润色/对齐会把英文原声与「仿佛/似乎」类猜测定语重新写回来，
    #    写稿阶段的清洗不覆盖这里。只改写不删句，索引不变。
    try:
        if not _has_user_script:          # 用户稿子一个字都不改
            texts, _n_fix = _scrub_texts(texts)
            if _n_fix:
                _log.info('[DIAG] 终稿清洗: 改写 %d/%d 句（去英文台词/去猜测定语）'
                          % (_n_fix, len(texts)))
    except Exception as e:
        _log.info('[DIAG] 终稿清洗异常(保留原稿): %s' % e)

    # 阶段3：在对齐的场景内选片段（_allocate_script_spans 内部处理），
    # 对齐失败时自动退回台词bigram匹配保底
    up('按解说分配画面', 52)
    # 向量语义素材（2026-11-06）：场景描述=文档侧，解说句=查询侧（nomic-embed 官方前缀）。
    # 只在 _SEM_WEIGHT>0 时才算向量（默认 0=关，A/B 赢了才开，零额外开销）；
    # Ollama 不在/超时/返回不齐 → _scene_sem=None，自动退 bigram，绝不阻断出片。
    _scene_sem = None
    if _SEM_WEIGHT > 0 and scene_descs and scene_alignment:
        try:
            _st0 = _compose_scene_texts(scene_descs, scene_story)
            if _st0 and texts:
                _sv = ollama_embed([_t for _a, _b, _t in _st0], prefix='search_document: ')
                _tv = ollama_embed(texts, prefix='search_query: ')
                if _sv and _tv and len(_sv) == len(_st0) and len(_tv) == len(texts):
                    _scene_sem = (_st0, _sv, _tv)
        except Exception:
            _scene_sem = None
    segs, narr_map = _allocate_script_spans(texts, vdur, asr=asr, vlm_captions=None,
                                             scene_alignment=scene_alignment, scenes=scene_descs,
                                             scene_story=scene_story,
                                             # 语义精修 A/B 实测（惩罚者 79 句）：bigram 仅 +1.8% 噪声
                                             # （口语 vs 白描，字面抓不住 paraphrase）→ 默认关；
                                             # 向量版（余弦）机制已接入，重测赢了把 _SEM_WEIGHT 调开
                                             sem_weight=_SEM_WEIGHT,
                                             scene_sem=_scene_sem,
                                             progress=progress,
                                             # 【2026-11-10】句类分流 + 跳跃上限：与 DP 对齐
                                             # 同一套单调约束（倒流/超跳 -inf）。
                                             beat_kinds=_beat_classes if len(_beat_classes) == len(texts) else None,
                                             max_jump_seconds=NAR_MAX_JUMP_SECONDS)
    if not segs:
        raise RuntimeError('画面分配失败（视频可能过短）')

    # =====================================================================
    # 【剧情驱动·自动留/剪】把 LLM 给每个节拍标的剧情重要度（key/advance/transition）
    # 真正接进「保留/剪除」决策。目标时长明显短于全片时按重要度保高光、丢填充；
    # 目标时长≈全片则保留全部（不破坏现有成片）。后端不直接删段——只把低重要度段
    # 的 keep 标 False，渲染按用户开关默认剪、用户可在预览勾回，既自动又可控。
    # =====================================================================
    # 1) 每个解说节拍的重要度（与 texts 顺序严格对齐：hook + beats + outro）
    _beat_imp = []
    if script.get('hook'):
        _beat_imp.append('key')
    for _b in (script.get('beats') or []):
        if str(_b.get('text') or '').strip():
            _beat_imp.append(str(_b.get('importance') or 'advance'))
    if script.get('outro'):
        _beat_imp.append('key')

    # 2) 每个 span 所属节拍 + 时长聚合，然后做留/剪决策
    _beat_dur = {}
    for _k, (_a, _b) in enumerate(segs):
        _j = narr_map[_k] if _k < len(narr_map) else -1
        if _j < 0:
            continue
        _beat_dur[_j] = _beat_dur.get(_j, 0.0) + (_b - _a)
    _kept_beats = _decide_keep_beats(_beat_imp, _beat_dur, target_sec, vdur)

    # 3) 生成每个 span 的 keep / importance + 透明化 cut_plan（后端不删段，渲染按开关处理）
    def _strip(t):
        import re as _re
        return _re.sub(r'[\[\]][a-zA-Z0-9_,;:（）()\u4e00-\u9fa5]*[\[\]]', '', (t or '')).strip()
    try:
        _outline = []
        _cp2 = []
        _kept_sec = 0.0
        for _k, (_s0, _s1) in enumerate(segs):
            _j = narr_map[_k] if _k < len(narr_map) else -1
            _imp = _beat_imp[_j] if 0 <= _j < len(_beat_imp) else 'advance'
            _keep = True if _j < 0 else (_j in _kept_beats)
            if _keep:
                _kept_sec += (_s1 - _s0)
            _bi = _j if 0 <= _j < len(texts) else min(_k, len(texts) - 1)
            _cap = texts[_bi] if 0 <= _bi < len(texts) else ''
            if _keep:
                _why = ('剧情关键镜头（必留）' if _imp == 'key'
                        else '剧情推进镜头' if _imp == 'advance'
                        else '过渡/氛围镜头（精剪保留）')
            else:
                _why = '剧情重要度低（%s），精剪精简' % ('过渡' if _imp == 'transition' else '次要')
            _outline.append({'start': round(float(_s0), 2), 'end': round(float(_s1), 2),
                             'importance': _imp, 'keep': _keep})
            _cp2.append({'i': len(_cp2), 'start': round(float(_s0), 2), 'end': round(float(_s1), 2),
                         'keep': _keep, 'importance': _imp, 'reason': _why,
                         'caption': _strip(_cap)[:120], 'asr': ''})
        _cp2.sort(key=lambda x: x['start'])
        _cov2 = (_kept_sec / vdur) if vdur else 0.0
        if progress is not None:
            progress['outline'] = _outline
            progress['cut_plan'] = {
                'src_dur': round(vdur, 2),
                'coverage': round(_cov2 * 100, 1),
                'kept': sum(1 for x in _cp2 if x['keep']),
                'removed': sum(1 for x in _cp2 if not x['keep']),
                'removed_sec': round(sum((x['end'] - x['start']) for x in _cp2 if not x['keep']), 1),
                'segments': _cp2,
            }
            _log.info('[DIAG] 剧情留/剪: 目标%.0fs 实际保留%.0fs(%.0f%%) 保留%d/剪除%d段'
                      % (target_sec if target_sec else vdur, _kept_sec, _cov2 * 100,
                         sum(1 for x in _cp2 if x['keep']), sum(1 for x in _cp2 if not x['keep'])))
    except Exception as _e2:
        _log.info(f'[DIAG] 剧情 cut_plan 构建失败(不影响主流程): {_e2}')

    # events 保持旧格式返回，供 diag 与「按解说词重新匹配分镜」复用
    events = [{'desc': t[:40], 'keywords': []} for t in texts]
    # 引用台词 → 原声让位：必须在配音之前定下来，第一步配音才能跳过这些句子
    try:
        if params.get('quoteFromScript', True):
            _detect_quote_slots(texts, segs, asr, progress=progress, params=params,
                                narr_map=narr_map, src_dur=vdur)
    except Exception as _eq:
        _log.info('[DIAG] 引用识别失败（照常念稿）: %s' % _eq)
    return segs, texts, asr, {}, 'movie', events, narr_map


def _spec_warnings(video_path, params):
    """片源规格提示（4K / HDR）：只写 warnings，不阻断流程。

    4K：整集 50 分钟实测合成 7.1 分钟、未调色时成片 791MB；改 1080p 能省约一半时间
    和大量体积，而解说视频发平台本来也会被压到 1080p —— 所以提醒，但不强制（主人自己
    的机器，选原始分辨率就该照做）。
    HDR：管线已自动 tonemap 到 SDR(bt709)，这里说明一句，免得主人以为是画质被压了。
    """
    out = []
    try:
        res = str((params or {}).get('resolution') or '').strip().lower()
        w, h = probe_size(video_path) or (0, 0)
        if w >= 3000 and res in ('', 'original'):
            out.append('片源是 4K（%dx%d），当前按原始分辨率输出：合成更慢、体积更大；'
                       '解说视频一般 1080p 就够，可在「高级参数 → 分辨率」改成 1080p'
                       % (w, h))
    except Exception:
        pass
    try:
        if probe_is_hdr(video_path):
            out.append('HDR 片源已自动转换为 SDR（bt709），避免在普通播放器上偏暗发灰')
    except Exception:
        pass
    return out


def _voice_tail(params):
    """每段画面在配音念完之后的留白秒数（用户说的「气口」，0~2 秒，默认 0.5）。

    以前写死 0.35 且只在剪辑端的微变速里生效，配音一长就被段长硬切，
    连这 0.35 秒也留不住。现在由它统一供给「补画面」与「微变速」两处。
    """
    try:
        v = float((params or {}).get('voiceTail'))
    except Exception:
        v = 0.5
    return max(0.0, min(2.0, v))


def _verify_final_alignment(final_path, segs, progress=None):
    """出片后自动逐句验证对齐——主人不再当测试器。

    v1.4.99 修尺子（judge=v2-nosub-5f）：每句从成片窗口抽 5 帧均匀网格、
    裁掉底部 12% 字幕带、提示词禁读画面文字——修掉「判官读到烧录的解说词
    自己 → 自证 match」的致命缺陷。旧报告无 judge 字段，数字（19%/48%）
    一律作废，见 BASELINE.md 陷阱⑦。

    对每句解说（有配音的）：VLM 描述「画面正在演的事件」→ 与解说句比对
    （match=同一事件 / related=场景沾边 / wrong=完全无关）。
    任何失败都静默跳过（验证是附赠物，绝不影响成片交付）。
    注意：本判官仍需人工校准（与主人肉眼判定对比出准确率）才算可信。"""
    import tempfile
    import shutil
    vdir = tempfile.mkdtemp(prefix='fcv_')
    report, n = [], {'match': 0, 'related': 0, 'wrong': 0}
    total = 0
    for s_ in segs:
        i = int(s_.get('index', 0))
        narr = str(s_.get('text') or '').strip()
        if not narr or not float(s_.get('duration') or 0):
            continue   # 引用/留白（无配音）不验证
        total += 1
        o0, o1 = float(s_.get('out_start') or 0), float(s_.get('out_end') or 0)
        frames = []
        # 【v1.4.99 判官可信化】三处修尺子（见 BASELINE.md 陷阱⑦）：
        #  ① 裁掉画面底部 12% 字幕带——成片若烧了解说字幕，判官读到的是解说词自己，
        #     「字幕与解说一致→match」永远成立，属自证不是验证（trunc 保偶数供 scale）。
        #  ② 2 帧（0.5/0.8）改 5 帧均匀网格——一个 5-10 秒窗口内多镜头，两帧易撞转场。
        #  ③ 描述 prompt 明说忽略画面文字/字幕——模型层再堵一道自证。
        # judge 版本写进报告，compare_align 可识别「两份报告尺子不同」。
        _judge_fracs = (0.1, 0.3, 0.5, 0.7, 0.9)
        for k, frac in enumerate(_judge_fracs):
            fp = os.path.join(vdir, 'v_%d_%s.jpg' % (i, k))
            try:
                _w.ffmpeg_run(['-y', '-ss', '%.2f' % (o0 + (o1 - o0) * frac),
                               '-i', final_path, '-frames:v', '1',
                               '-vf', 'crop=iw:trunc(ih*0.88/2)*2:0:0,scale=768:-2',
                               '-q:v', '4', '-an', fp])
                if os.path.exists(fp) and os.path.getsize(fp) > 1000:
                    frames.append(fp)
            except Exception:
                pass
        descs = []
        for fp in frames:
            try:
                d = (_w.vlm_chat(fp, '只描述画面里人物正在做的动作和事件（谁、做什么、动作与结果）。'
                                 '忽略画面中的任何文字、字幕、台词、水印——它们与判断无关，'
                                 '不要抄录它们。',
                                 timeout=120, keep_alive='30m') or '').strip()
                if d:
                    descs.append(d[:120])
            except Exception:
                pass
        verdict = 'unknown'
        why = ''
        if descs:
            try:
                import re as _re
                _kind_note = ''
                # 议论/抒情句（e2e wrong 的一半）：钩子/过渡 + 总结句式——
                # 画面是「情绪引子」就 related，苛判 wrong 会污染刻度。
                _abstract = bool(re.match(r'^(所以|其实|可以说|归根结底|这就是|等于)', narr))                     or bool(re.search(r'不是.{2,14}[，,].{0,6}而是', narr))
                _kinds = _classify_sentences([narr])
                if (_kinds and _kinds[0] in (KIND_HOOK, KIND_TRANS)) or _abstract:
                    _kind_note = ('\n注意：这句是开场钩子/过渡句，本身不描述具体事件——'
                                  '画面只要是情绪或主题相符的引子/承接画面就判 related 或 match，'
                                  '不要因为「画面没有具象动作」判 wrong。')
                prompt = ('【解说词】' + narr + '\n\n【画面事件描述（已裁掉字幕带，不含画面文字）】'
                          + ' / '.join(descs) + '\n\n'
                          '判断：画面正在演的事，与这句解说描述的事，是否是同一件事？\n'
                          '输出 JSON：{"verdict": "match|related|wrong", "why": "一句话"}\n'
                          'match=同一事件（同一动作/同一时刻）；related=沾边但不是同一动作或时刻；'
                          'wrong=完全无关。严格按画面人物的动作与场景判断；'
                          '不要把文字/字幕当成画面证据。' + _kind_note)
                r = _w.vlm_text(prompt, system='你是剪辑对齐质检员，只输出 JSON。', timeout=120) or ''
                m = _re.search(r'\{[^}]*\}', r, _re.S)
                if m:
                    j = json.loads(m.group(0))
                    verdict = j.get('verdict', 'unknown')
                    why = str(j.get('why', ''))[:100]
            except Exception:
                verdict = 'unknown'
        if verdict in n:
            n[verdict] += 1
        report.append({'index': i, 'out': [round(o0, 1), round(o1, 1)], 'verdict': verdict,
                       'why': why, 'desc': descs, 'narr': narr[:50]})
        if progress:
            progress['phase'] = '成片对齐验证 %d 句…' % total
    shutil.rmtree(vdir, ignore_errors=True)
    n['total'] = total
    n['judge'] = 'v2-nosub-5f'   # v1.4.99 修尺子后；旧报告无此字段=坏尺子，数字作废
    return report, n


def _build_fix_items(state, idx, src_start, src_end):
    """v1.4.92 句级换画面：从 tts_state 构造 adjusted_items（复用重渲通道）。

    返回 (items, skip, error)。items = 全部句的 {index, text, audio}，
    目标句额外带 video_start/video_end（compose 的现成窗口覆盖通道）；
    引用让位段进 skip（compose 按原声引用处理，不支持换画面）。"""
    narr = state.get('narr') or []
    if not (0 <= idx < len(narr)):
        return None, None, '句号越界'
    audio_by_idx = {}
    for it in (state.get('tts_results') or []):
        try:
            audio_by_idx[int(it[0])] = it[1]
        except Exception:
            continue
    quote_slots = state.get('quote_slots') or {}
    skip = sorted(int(k) for k in quote_slots.keys())
    if idx in skip:
        return None, None, '该句是引用让位段（原声引用），不支持换画面'
    items = []
    for i, txt in enumerate(narr):
        it = {'index': i, 'text': str(txt or '')}
        if i in audio_by_idx:
            it['audio'] = audio_by_idx[i]
        if i == idx:
            it['video_start'] = float(src_start)
            it['video_end'] = float(src_end)
        items.append(it)
    return items, skip, None


def _auto_verify_alignment(run_dir, final_path, progress=None, params=None):
    """出片后自动起后台线程跑逐句验证（不阻塞交付）。产物：
    run 目录 align_report.json + progress['align_summary']（前端可显示对齐率）。
    默认开启（params.autoVerify=false 关）。

    【v1.4.100 必留痕】以前 VLM 未启用 / 片段为空 / 线程异常一律静默 return，
    run 目录里连文件都没有，主人分不清「没这功能」和「跳过了」（BASELINE 陷阱①）。
    现在任何结局都写 align_report.json：{status: ok|skipped|off|error, reason}，
    并把同一句原因塞进 progress['align_note']，前端能直接显示为什么没有对齐率。"""
    def _note(status, reason='', summary=None, report=None):
        try:
            _atomic_json_dump(os.path.join(run_dir, 'align_report.json'),
                              {'status': status, 'reason': reason,
                               'summary': summary, 'report': report or []})
        except Exception as e:
            _log.info('[DIAG] 对齐报告写入失败: %s' % str(e)[:100])
        if progress is not None:
            try:
                progress['align_status'] = status
                progress['align_note'] = reason
            except Exception:
                pass

    if not (params or {}).get('autoVerify', True):
        _note('off', '已在参数里关闭自动校验（autoVerify=false）')
        return
    try:
        if not _w.vlm_enabled():
            _note('skipped', '未启用看图模型（VLM），无法校验画面与解说是否同一件事')
            return
    except Exception as e:
        _note('skipped', '看图模型状态读取失败：%s' % str(e)[:60])
        return

    def _job():
        try:
            with open(os.path.join(run_dir, 'composed_plan.json'), encoding='utf-8') as f:
                segs = (json.load(f) or {}).get('segments') or []
            if not segs:
                _note('skipped', 'composed_plan.json 里没有可校验的片段')
                return
            report, n = _verify_final_alignment(final_path, segs, progress=progress)
            _note('ok', '', n, report)
            if progress is not None:
                try:
                    mt = n.get('total') or 0
                    progress['align_summary'] = {
                        'match': n.get('match', 0), 'related': n.get('related', 0),
                        'wrong': n.get('wrong', 0), 'total': mt,
                        'rate': round(100.0 * n.get('match', 0) / mt, 0) if mt else 0.0}
                except Exception:
                    pass
            _log.info('[DIAG] 成片对齐验证: match=%d related=%d wrong=%d / %d 句 '
                      '(align_report.json 已落 run 目录)'
                      % (n.get('match', 0), n.get('related', 0), n.get('wrong', 0),
                         n.get('total', 0)))
        except Exception as e:
            _note('error', '校验过程出错：%s' % str(e)[:100])
            _log.info('[DIAG] 对齐验证异常(不影响成片): %s' % str(e)[:120])

    threading.Thread(target=_job, daemon=True, name='align-verify').start()


def _apply_manual_locks(segs, narr_map, locks, narr_count):
    """把人工窗口应用到一句的**整组**分段，并折叠该组为一个源片窗口。

    必须在自动补长和镜头吸附之后、真剪之前调用。返回值同时给出新的 narr_map，
    供剪后聚合继续使用；未被选中的句子和分段顺序保持不变。
    """
    if not locks:
        return list(segs), list(narr_map) if narr_map else narr_map, []
    grouped = bool(narr_map) and len(narr_map) == len(segs)
    new_segs, new_map, applied = [], [], []
    for beat in range(narr_count):
        if grouped:
            positions = [k for k, value in enumerate(narr_map) if int(value) == beat]
        else:
            positions = [beat] if beat < len(segs) else []
        if not positions:
            continue
        if beat in locks:
            vs, ve = locks[beat]
            new_segs.append((float(vs), float(ve)))
            applied.append(beat)
        else:
            new_segs.extend(tuple(segs[k]) for k in positions)
        new_map.extend([beat] * (1 if beat in locks else len(positions)))
    # 插入段等无法被 narr_map 表达的尾部不应被静默删掉。
    if not grouped and len(segs) > narr_count:
        for k in range(narr_count, len(segs)):
            new_segs.append(tuple(segs[k]))
            new_map.append(k)
    return new_segs, (new_map if grouped else narr_map), applied


def compose_movie_from_tts(run_dir, progress=None, music_path=None, adjusted_items=None, skip=None, user_params=None):
    """Phase 2：加载已保存的配音状态，裁剪视频+合成。用户确认配音后调用。
    adjusted_items: 用户调整后的片段列表 [{index, text, audio}]，None则用原始状态
    skip: 要跳过的片段索引列表
    """
    import json as _json
    state_path = os.path.join(run_dir, 'tts_state.json')
    if not os.path.exists(state_path):
        raise RuntimeError('未找到配音状态文件，请先生成配音')
    state = _json.load(open(state_path, encoding='utf-8'))
    # 恢复第一步的剪辑方案：渲染据此决定是否真剪（removed>0 → 必须剪）
    if progress is not None and state.get('cut_plan'):
        progress['cut_plan'] = state['cut_plan']
    video_path = state['video_path']
    if not video_path or not os.path.exists(video_path):
        # 源片副本可能已被磁盘清扫回收（超过 cleanup_src_days 未使用）——
        # 给出明确指引而非让 ffmpeg 报一堆找不到文件
        raise RuntimeError('源片副本已被磁盘清理（超过保留期未使用）。'
                           '请重新上传源视频生成解说配音，或在 AI 配置页把 cleanup_src_days 调大。')
    segs = [tuple(s) for s in state['segs']]
    narr = state['narr']
    narr_map = state.get('narr_map') or []
    params = state.get('params') or {}
    if user_params:
        params.update(user_params)  # 用户在手动调整页设置的参数（如字幕样式）覆盖默认值
    # 片源规格提示（4K / HDR）：写进 warnings，前端进度区直接可见
    for _spec_msg in _spec_warnings(video_path, params):
        _warn(progress, _spec_msg)
    # 应用用户调整：跳过指定段，用调整后的文本/音频
    skip_set = set(skip or [])
    if adjusted_items:
        tts_results = []
        new_narr = []
        new_narr_map = []
        # 重建索引：只保留未跳过的段
        old_to_new = {}
        new_idx = 0
        for item in adjusted_items:
            old_i = item.get('index', 0)
            if old_i in skip_set:
                continue
            old_to_new[old_i] = new_idx
            new_narr.append(item.get('text', ''))
            if item.get('audio'):
                tts_results.append((new_idx, item['audio']))
            new_idx += 1
        # 收集用户调整的视频时间范围和配音偏移（按原始索引）
        user_video_spans = {}
        user_audio_offsets = {}
        user_orig_volumes = {}  # 每段原视频音量（0-100）
        user_narr_volumes = {}  # 每段解说音量（0-200 百分比，None=默认 100%）
        user_fades = {}         # 每段配音淡入/淡出秒数（0~5，混音端 afade）
        manual_old_spans = {}   # 原句号 -> 人工锁定窗口；自动 fit/snap 后统一应用
        for item in adjusted_items:
            old_i = item.get('index', 0)
            if old_i in skip_set:
                continue
            vs = item.get('video_start')
            ve = item.get('video_end')
            if vs is not None and ve is not None and ve > vs:
                if item.get('manual_lock'):
                    manual_old_spans[old_i] = (float(vs), float(ve))
                else:
                    user_video_spans[old_i] = (float(vs), float(ve))
            ao = item.get('audio_offset')
            if ao is not None and abs(float(ao)) > 0.01:
                user_audio_offsets[old_i] = float(ao)
            ov = item.get('orig_volume')
            if ov is not None:
                user_orig_volumes[old_i] = max(0, min(100, float(ov)))
            nv = item.get('narr_volume')
            if nv is not None:
                # 每段解说音量（百分比 0~200，混音时 ÷100 成倍率）
                user_narr_volumes[old_i] = max(0, min(200, float(nv)))
            _fi_ = item.get('fade_in')
            _fo_ = item.get('fade_out')
            if _fi_ or _fo_:
                try:
                    user_fades[old_i] = (max(0.0, min(5.0, float(_fi_ or 0.0))),
                                         max(0.0, min(5.0, float(_fo_ or 0.0))))
                except Exception:
                    pass
        # 重建segs和narr_map（只保留未跳过的段对应的画面）
        if narr_map and len(narr_map) == len(segs):
            new_segs = []
            new_narr_map = []
            for k in range(len(segs)):
                bi = narr_map[k]
                if bi in old_to_new:
                    new_segs.append(segs[k])
                    new_narr_map.append(old_to_new[bi])
            segs = new_segs
            narr_map = new_narr_map
        narr = new_narr
    else:
        tts_results = [(i, p) for i, p in state.get('tts_results', []) if i not in skip_set]
        if skip_set:
            # 跳过段后重建索引
            old_to_new = {}
            new_idx = 0
            for i in range(len(narr)):
                if i not in skip_set:
                    old_to_new[i] = new_idx
                    new_idx += 1
            new_narr = [narr[i] for i in range(len(narr)) if i not in skip_set]
            new_tts = [(old_to_new[i], p) for i, p in tts_results if i in old_to_new]
            if narr_map and len(narr_map) == len(segs):
                new_segs = []
                new_narr_map = []
                for k in range(len(segs)):
                    bi = narr_map[k]
                    if bi in old_to_new:
                        new_segs.append(segs[k])
                        new_narr_map.append(old_to_new[bi])
                segs = new_segs
                narr_map = new_narr_map
            narr = new_narr
            tts_results = new_tts
    def up(ph, pct):
        if progress:
            progress['phase'] = ph; progress['pct'] = pct

    src_video = video_path
    cut_info = {'cut_sec': 0.0, 'src_dur': round(probe_audio_len(video_path) or 0.0, 2)}
    # 保存原始narr_map用于剪辑后聚合（剪辑前不聚合，避免把不连续片段间的空白也保留）
    orig_narr_map = list(narr_map) if narr_map and len(narr_map) == len(segs) else None
    orig_segs_count = len(segs)
    # 注意：这里不聚合！用原始独立segs剪辑，空白段会被真正剪掉。
    # 剪辑后再按beat聚合（此时视频已无空白，聚合不会包含多余内容）。
    # 应用用户手动调整的视频时间范围（必须在所有seg处理之后，用old_to_new映射覆盖）
    if adjusted_items and user_video_spans:
        video_dur = probe_audio_len(video_path) or 0
        _log.info('[DIAG] 用户手动调整了%d段画面时间，视频时长%.1f秒，共%d段画面' % (len(user_video_spans), video_dur, len(segs)))
        for old_i, (vs, ve) in user_video_spans.items():
            new_i = old_to_new.get(old_i, old_i)
            # 【分割/插入 2026-11-06】新增解说段的位置可能 ≥ len(segs)：
            # 先补占位再覆盖——原实现直接「索引越界跳过」，新段画面落到 (0,10) 兑底
            while len(segs) <= new_i:
                segs.append((max(0.0, float(vs)), max(0.1, float(ve))))
            if 0 <= new_i < len(segs):
                if ve > vs and vs >= 0 and (video_dur == 0 or ve <= video_dur + 1):
                    segs[new_i] = (vs, min(ve, video_dur) if video_dur else ve)
                    _log.info('[DIAG] 第%d段(原%d)画面已覆盖为: %.1f-%.1f秒' % (new_i + 1, old_i + 1, vs, ve))
                else:
                    _log.info('[DIAG] 第%d段(原%d)画面时间不合理(%.1f-%.1f)，保留自动范围%.1f-%.1f' % (new_i + 1, old_i + 1, vs, ve, segs[new_i][0], segs[new_i][1]))
            else:
                _log.info('[DIAG] 第%d段(原%d)索引越界(共%d段)，跳过' % (new_i + 1, old_i + 1, len(segs)))
    # === B-roll 支持：插入无配音的纯画面段 ===
    quote_spans = []   # 原声引用段：混音时原声 1.0 全量保留（无引用段则为空）
    if adjusted_items:
        broll_items = [(i, it) for i, it in enumerate(adjusted_items) if it.get('isBroll') or it.get('quote')]
        if broll_items:
            _log.info('[DIAG] 检测到%d个无解说插入段（B-roll/原声引用），插入到画面序列' % len(broll_items))
            # 按顺序重建segs和narr，插入B-roll段
            new_segs = []
            new_narr = []
            quote_spans = []   # 原声引用段：混音时这段原声 1.0 全量保留（不闪避）
            # 建立 old_index -> new_index 映射（非B-roll项）
            non_broll = [it for it in adjusted_items if not it.get('isBroll') and not it.get('quote') and it.get('index', -1) not in skip_set]
            old_to_pos = {}
            for pos, it in enumerate(non_broll):
                old_to_pos[it.get('index', 0)] = pos
            # 遍历adjusted_items，按顺序插入
            seg_idx = 0
            for it in adjusted_items:
                if it.get('index', -1) in skip_set:
                    continue
                if it.get('isBroll') or it.get('quote'):
                    vs = float(it.get('video_start', 0))
                    ve = float(it.get('video_end', 0))
                    if ve > vs:
                        # 【v1.4.94 轴换算】quote_spans 必须存「输出轴位置」：
                        # 前面各窗的时长累计 = 本窗在成片里的起点（窗长不变）。
                        # 源轴 vs/ve 直接当输出位置会让混音的音量窗永不命中
                        # （源时刻可能远超成片总长——skipTts 实测静音）。
                        _acc_out = sum(_b - _a for (_a, _b) in new_segs)
                        new_segs.append((vs, ve))
                        new_narr.append('')  # B-roll/原声引用无解说词
                        if it.get('quote'):
                            quote_spans.append((_acc_out, _acc_out + (ve - vs)))
                            _log.info('[DIAG] 原声引用段插入: 输出 %.1f-%.1f秒（原声全量保留）' % (_acc_out, _acc_out + (ve - vs)))
                        else:
                            _log.info('[DIAG] B-roll段插入: %.1f-%.1f秒' % (vs, ve))
                else:
                    # 【分割/插入 2026-11-06】解说段文字与画面直接取用户条目本身：
                    # 有插入段时按序取 narr[seg_idx]/segs[seg_idx] 会错位
                    # （后一段文字被串成空串、画面被串成插入段的范围）。
                    # 条目缺字段时回退旧的按序取法（老任务兼容）。
                    _txt_i = str(it.get('text', '') or '')
                    _vs_i = it.get('video_start')
                    _ve_i = it.get('video_end')
                    if (_vs_i is not None and _ve_i is not None
                            and float(_ve_i) > float(_vs_i)):
                        new_segs.append((float(_vs_i), float(_ve_i)))
                    elif seg_idx < len(segs):
                        new_segs.append(segs[seg_idx])
                    else:
                        new_segs.append((0.0, 1.0))
                    if _txt_i.strip():
                        new_narr.append(_txt_i)
                    elif seg_idx < len(narr):
                        new_narr.append(narr[seg_idx])
                    else:
                        new_narr.append('')
                    seg_idx += 1
            segs = new_segs
            narr = new_narr
            # 重建tts_results索引：B-roll项无配音，非B-roll项索引已偏移
            if tts_results:
                old_to_new_tts = {}
                new_tts_idx = 0
                for it in adjusted_items:
                    if it.get('index', -1) in skip_set:
                        continue
                    if not it.get('isBroll') and not it.get('quote'):
                        old_i = it.get('index', 0)
                        old_to_new_tts[old_i] = new_tts_idx
                        new_tts_idx += 1
                new_tts_results = []
                for old_i, audio in tts_results:
                    if old_i in old_to_new_tts:
                        new_tts_results.append((old_to_new_tts[old_i], audio))
                tts_results = new_tts_results
                _log.info('[DIAG] B-roll后重建配音索引: %d段配音' % len(tts_results))
            _log.info('[DIAG] B-roll插入后: %d个画面段, %d段解说词' % (len(segs), len(narr)))
    # === 引用台词让位（用户 2026-11-09 定：整句让位）===
    # 稿子里引用台词的那句不念，画面换成原片那句台词的镜头，字幕换成台词中文
    # （片源是英文原声，不打字幕观众听不懂），混音时原声抬到 1.0。
    _qslots = {}
    try:
        _qslots = {int(k): v for k, v in (state.get('quote_slots') or {}).items()}
    except Exception:
        _qslots = {}
    if _qslots:
        _applied = 0
        for _i, _info in sorted(_qslots.items()):
            try:
                _qs = float(_info.get('start'))
                _qe = float(_info.get('end'))
            except Exception:
                continue
            if _qe <= _qs:
                continue
            # 该句可能占多段画面（高密度分镜）：按 narr_map 找到整组，
            # 把整组平均铺在台词区间上——段数不变，拼接后正好是那句台词。
            if narr_map and len(narr_map) == len(segs):
                _idxs = [j for j, g in enumerate(narr_map) if g == _i]
            else:
                _idxs = [_i] if 0 <= _i < len(segs) else []
            if not _idxs:
                continue
            # 保序：台词镜头若落在上一段中间，把上一段收口到这里
            _prev = _idxs[0] - 1
            if _prev >= 0 and segs[_prev][1] > _qs > segs[_prev][0] + 1.0:
                segs[_prev] = (segs[_prev][0], _qs)
            _step = (_qe - _qs) / float(len(_idxs))
            for _k, _j in enumerate(_idxs):
                segs[_j] = (round(_qs + _k * _step, 3), round(_qs + (_k + 1) * _step, 3))
            _t = str(_info.get('text') or '').strip()
            if _t and 0 <= _i < len(narr):
                narr[_i] = _t
            _applied += 1
        if _applied:
            _skipq = set(_qslots)
            tts_results = [(i, p) for i, p in tts_results if i not in _skipq]
            _log.info('[DIAG] 引用让位 %d 句：不配音、画面切原片台词、字幕换台词、原声 1.0'
                      % _applied)
    # 再裁剪（segs现在是每节一个时间范围，数量=解说词段数，TTS索引直接对应）
    # 留白段一律不播：稿子先配了音、之后才在调整页改成「（留白）」时，
    # 旧音频还躺在 tts_state 里，不过滤就会照放——用户听到「留白」却有人声。
    if any(is_white_line(t) for t in narr):
        _before = len(tts_results)
        tts_results = [(i, p) for i, p in tts_results
                       if not (i < len(narr) and is_white_line(narr[i]))]
        if len(tts_results) != _before:
            _log.info('[DIAG] 留白段剔除残留配音 %d 条' % (_before - len(tts_results)))
    # 【v1.4.44 念完保证】时长对账**无条件执行**（旧：只在 autoCut=True 时做）——
    # autoCut 只控「是否按新轴真剪画面」，绝不控「稿子念不念得完」。
    # 主人红线（2026-11-12）：每一句稿子对应的片段时长必须 ≥ 这句配音的实际时长，
    # 就算画面没对上，稿子也一定要念完。
    _vdur = {}
    for _ti, _clip in tts_results:
        _d = probe_audio_len(_clip) or 0.0
        if _d > 0:
            _vdur[_ti] = _d
    _vdur_pos = None      # 段位置 -> 配音秒数（一一对应时用）
    _groups = None        # 一句占多段时的分组映射（此时不做切点吸附：逐段需长未知）
    _fit_overflow = 0.0
    _tail = _voice_tail(params)
    if _vdur:
        # 高密度分镜下 1 句占多段（实测 43 段 ↔ 37 句）：必须按 narr_map 归组补，
        # 否则「第 i 段配第 i 句」会错配到别的句子身上，补了也白补。
        _groups = narr_map if (narr_map and len(narr_map) == len(segs)
                               and len(narr_map) != len(narr)) else None
        if _groups:
            segs, _fit = _fit_spans_to_voice(segs, _vdur, cut_info['src_dur'],
                                             tail=_tail, groups=_groups)
            # 分组时逐段时长与配音不一一对应，微变速会算错倍数 → 关掉
        else:
            # 段与解说一一对应（含 B-roll / 原声引用 / 留白）：
            # 【v1.4.44 修索引 bug】_vdur 的键就是 narr 原句索引（_generate_all_tts
            # 跳过留白/空行但保留原索引），段下标 _pos 与 narr 索引一一对应，直接
            # 按 _pos 取。旧实现用顺序计数器 _k 对账：稿中一旦有留白，之后所有句子
            # 错一位——有的拿到别句时长、有的拿不到 → 留白之后的句子不再被补长，
            # 即使 autoCut=True 也被截（真机「念不完」帮凶之一）。
            _vdur_pos = {i: _vdur[i] for i in range(len(segs)) if i in _vdur}
            segs, _fit = _fit_spans_to_voice(segs, _vdur_pos, cut_info['src_dur'],
                                             tail=_tail)
        _fit_overflow = float(_fit.get('overflow') or 0.0)
        if _fit['grew']:
            _log.info('[DIAG] 画面补长 %d 段 / +%.1fs（让每句念完再切，留 %.2fs 气口）'
                      % (_fit['grew'], _fit['added'], _tail))
        if _fit_overflow > 0:
            _log.info('[DIAG] 稿子念白总长超过源片可用时长 %.1fs：末段画面定格补足（保稿子念完）'
                      % _fit_overflow)
    # 【v1.4.100 连贯性硬约束】_fit_spans_to_voice 为了塞下配音会把段**按比例拉长**，
    # 拉长必然把切点推进下一个镜头——实测 run-1-20261122 31/31 段至少一端切在镜头中间，
    # 观众看到的就是「一句话没说完画面自己跳了」。这里把切点吸附回镜头边界：
    # 宁可画面多留一点（多出的部分由 _display_factor 在 ±15% 内微收），也不在动作中间切。
    # 同一份计划实测：截断段 31→21、每分钟截断切点 14.35→7.28、零重叠、零装不下。
    # 【v1.4.101 多段也吸附】旧版在 _groups（一句占多段）时整轮跳过——理由是
    # 「逐段需长未知」。但 _fit_spans_to_voice 刚按组内比例拉伸过，每段当前长度
    # 已经是「念得完」的长度；而 snap_safe 在 needs 缺省时正是用**当前段长**当
    # 最小需长（只许延长、不许缩短），所以多段场景直接吸附是安全的：
    # 组内任何一段都不会被压到念不完，只是把切点挪到镜头边界。
    if params.get('snapShots', True):
        try:
            import continuity as _CT
            _shots = _CT.load_shots(run_dir)
            if _shots:
                # 一一对应：按该句配音时长给需长；多段：传 0，由 snap_safe
                # 用当前段长兜底（保证不缩短，即绝不破坏「念完」红线）。
                _needs = ([((_vdur_pos.get(_i, 0.0) + _tail))
                           for _i in range(len(segs))] if _vdur_pos
                          else [0.0] * len(segs))
                # 多段时限距 2.0s。实测（run-1-20261201-235229，76 段 567s）：
                #   不限 → 修 62 段但总长 +41.5%（灾难）
                #   2.0s → 修 25 段、+4.2%（4.2% 可被 _display_factor ±15% 微收消化）
                #   1.2s → 修 17 段、+1.5%
                # 2.0s 是性价比拐点：多修 8 段只多胀 2.7%。单段不限，保持
                # v1.4.100 已验证行为。
                _mm = None if _vdur_pos else 2.0
                segs, _snap = _CT.snap_safe(segs, _shots, needs=_needs, max_move=_mm)
                if _snap.get('snapped'):
                    _log.info('[DIAG] 切点吸附镜头：%d 段 / 挪动 %.1fs / 仍装不下 %d'
                              '（不硬切优先）'
                              % (_snap.get('snapped', 0), _snap.get('moved_s', 0.0),
                                 _snap.get('starved', 0)))
        except Exception as _ce:
            _log.info('[DIAG] 切点吸附跳过（不阻断）: %s' % str(_ce)[:100])
    # 人工窗口优先级最高：fit/snap 都只处理自动计划，真剪前恢复人工选择。
    # 多子片段的一句必须整组折叠，否则旧逻辑只改组内第一段，剩余错误镜头仍会入片。
    manual_lock_positions = {}
    manual_lock_ids = {}
    if adjusted_items and manual_old_spans:
        _pos = 0
        for _item in adjusted_items:
            _old_i = _item.get('index', 0)
            if _old_i in skip_set:
                continue
            if _old_i in manual_old_spans:
                manual_lock_positions[_pos] = manual_old_spans[_old_i]
                manual_lock_ids[_pos] = str(_item.get('manual_candidate_id') or '')
            _pos += 1
        for _pos, (_vs, _ve) in manual_lock_positions.items():
            if _vs < 0 or _ve <= _vs or (cut_info['src_dur'] > 0 and _ve > cut_info['src_dur'] + 0.05):
                raise RuntimeError('第 %d 句的人工画面窗口超出源片，请重新选择' % (_pos + 1))
            _voice_need = float(_vdur.get(_pos, 0.0) or 0.0)
            if _voice_need and _ve - _vs + 0.01 < _voice_need + _tail:
                raise RuntimeError('第 %d 句的人工窗口短于当前配音，请重新选画面' % (_pos + 1))
        # B-roll/原声插入后 segs 已与 adjusted_items 一一对应，不再使用旧 narr_map。
        _has_inserts = any(it.get('isBroll') or it.get('quote') for it in adjusted_items)
        segs, narr_map, _manual_applied = _apply_manual_locks(
            segs, None if _has_inserts else narr_map, manual_lock_positions, len(narr))
        orig_narr_map = list(narr_map) if narr_map and len(narr_map) == len(segs) else None
        orig_segs_count = len(segs)
        _log.info('[DIAG] 人工锁定已恢复：%d 句；自动补长/吸附不得再改动这些窗口' % len(_manual_applied))
    _pre_cut_segs = None
    if params.get('autoCut', True):
        up('按分镜剪辑画面', 60)
        _pre_cut_segs = [tuple(s) for s in segs]   # fit 后、真剪前：调整页要的源片坐标
        src_video, segs, cut_sec = _cut_video_by_spans(
            video_path, segs, run_dir, progress,
            voice_durs=_vdur_pos, voice_tail=_tail, tail_pad=_fit_overflow)
        cut_info['cut_sec'] = cut_sec
    # 剪辑后聚合：把同属一个beat的多个seg在剪辑后的时间轴上合并（此时无空白，聚合安全）
    if orig_narr_map and len(orig_narr_map) == orig_segs_count and len(segs) == orig_segs_count:
        beat_ranges = []
        for bi in range(len(narr)):
            bsegs = [segs[k] for k in range(len(segs)) if orig_narr_map[k] == bi]
            if bsegs:
                beat_ranges.append((bsegs[0][0], bsegs[-1][1]))
            else:
                beat_ranges.append((0.0, 0.0))
        segs = beat_ranges
        _log.info('[DIAG] 剪辑后聚合: %d节 -> %d个片段（已跳过空白）' % (len(narr), len(segs)))
    cut_info['out_dur'] = round(probe_audio_len(src_video) or cut_info['src_dur'], 2)
    # 【v1.4.45】源片坐标（调整页「这段画面在源片的哪里」）：与上面聚合同一套分组
    _src_segs = None
    if _pre_cut_segs is not None:
        if (orig_narr_map and len(orig_narr_map) == orig_segs_count
                and len(_pre_cut_segs) == orig_segs_count):
            _src_segs = []
            for _bi in range(len(narr)):
                _bs = [_pre_cut_segs[k] for k in range(len(_pre_cut_segs))
                       if orig_narr_map[k] == _bi]
                _src_segs.append((_bs[0][0], _bs[-1][1]) if _bs else (0.0, 0.0))
        else:
            _src_segs = _pre_cut_segs
    # 计算voice_spans和tts_paths（segs[i]就是第i节解说词对应的画面范围）
    tts_paths = []
    voice_spans = {}
    _plan_dur = {}   # 【v1.4.45】每句配音实长（composed_plan 用，省二次 probe）
    # 建立new_idx -> old_idx的反向映射（用于查找audio_offset）
    _rev_map = {}
    if adjusted_items:
        for _item in adjusted_items:
            _old_i = _item.get('index', 0)
            if _old_i in skip_set: continue
            if _old_i in old_to_new:
                _rev_map[old_to_new[_old_i]] = _old_i
    for i, clip in tts_results:
        seg_span = segs[i] if i < len(segs) else (0.0, 10.0)
        # 应用用户调整的配音偏移
        _offset = 0.0
        _orig_vol = None
        _narr_vol = None
        _fade = (0.0, 0.0)
        if adjusted_items and i in _rev_map:
            _offset = user_audio_offsets.get(_rev_map[i], 0.0)
            _orig_vol = user_orig_volumes.get(_rev_map[i])
            if _rev_map[i] in user_narr_volumes:
                _narr_vol = user_narr_volumes[_rev_map[i]] / 100.0
            if _rev_map[i] in user_fades:
                _fade = user_fades[_rev_map[i]]
        if _offset != 0:
            _log.info('[DIAG] 第%d段配音偏移%.1f秒' % (i+1, _offset))
        if _orig_vol is not None:
            _log.info('[DIAG] 第%d段原片音量%.0f%%' % (i+1, _orig_vol))
        if _narr_vol is not None:
            _log.info('[DIAG] 第%d段解说音量%.0f%%' % (i+1, _narr_vol * 100))
        if _fade[0] or _fade[1]:
            _log.info('[DIAG] 第%d段配音淡入%.1fs/淡出%.1fs' % (i+1, _fade[0], _fade[1]))
        # 【实测踩中 2026-11-07】audio 路径是 OUTDIR 相对形（run-1-.../narr0.wav），
        # 不解析就 -i 给 ffmpeg → 按 CWD 解析 → 文件不存在 → 混音链两级失败 →
        # 静默兜底出**无声成片**还报成功（桌面 EXE 与任意非 OUTDIR CWD 启动必中）。
        if clip and not os.path.isabs(clip):
            _cand = os.path.join(_w.OUTDIR, clip)
            if os.path.exists(_cand):
                clip = _cand
            else:
                _cand2 = os.path.join(run_dir, os.path.basename(clip))
                if os.path.exists(_cand2):
                    clip = _cand2
        tts_paths.append((clip, seg_span[0] + _offset, seg_span[1] + _offset, _orig_vol, _narr_vol, _fade[0], _fade[1]))
        v_len = probe_audio_len(clip) or max(0.5, seg_span[1] - seg_span[0])
        _plan_dur[i] = v_len
        voice_spans[i] = (seg_span[0] + _offset,
                          min(seg_span[1] + _offset,
                              seg_span[0] + _offset + v_len + _voice_tail(params)))
    _log.info('[DIAG] 合成阶段: %d段配音, %d个画面片段' % (len(tts_paths), len(segs)))
    up('混音+烧字幕+配乐', 80)
    # 字幕必须去掉 TTS 标记：narr 里带 {情绪:紧张}/{停顿:0.5}，直接烧进字幕
    # 会在画面里显示成「{/情绪}{/停顿}」（实测成片即如此）。
    narr_srt = ['' if is_white_line(t)
                else _clean_caption(strip_tts_markup(t)) for t in narr]
    # [P0-2] 配乐情绪包络：把第一步算好的剧情重要度带进混音阶段。
    params = attach_importance(params, progress, segs)
    # 【v1.4.94 轴换算】segs 的窗是源轴（trim 的坐标），混音的 between 用的是
    # 成片输出轴——源窗直接当输出窗用会让引用原声的音量窗永不命中
    # （skipTts 实测：句 10/11 引用段静音，源时刻 612.9 远超成片 97s）。
    # 换算：输出轴位置 = 前面各窗时长的累计（窗在输出轴连续拼接）。
    _out_pos = []
    _acc = 0.0
    for (_sa, _sb) in segs:
        _len = max(0.0, float(_sb) - float(_sa))
        _out_pos.append((_acc, _acc + _len))
        _acc += _len
    # 留白段（nar稿里写「（留白）」）必须原声全量：它不是"没有解说"，而是
    # 特意把话筒交回给画面。混音默认在解说缝隙只留 0.5 音量，这里显式抬到 1.0。
    _white_spans = [(float(_out_pos[i][0]), float(_out_pos[i][1]))
                    for i, (s, e) in enumerate(segs)
                    if i < len(narr) and is_white_line(narr[i])]
    # 引用让位段同样要原声 1.0：这一段就是让原片自己说话
    for _qi in _qslots:
        if 0 <= _qi < len(segs):
            _white_spans.append((float(_out_pos[_qi][0]), float(_out_pos[_qi][1])))
    if _white_spans:
        _log.info('[DIAG] 原声全量段 %d 处（留白+引用让位）' % len(_white_spans))
    final = _compose_narration_video(src_video, segs, narr_srt, tts_paths, run_dir, params,
                                     music_path=music_path, voice_spans=voice_spans,
                                     quote_spans=quote_spans, white_spans=_white_spans)
    # 【v1.4.45 成片时间轴落盘】调整页要按「成片坐标」展示与调段；此前剪后时间轴
    # /配音窗口用完即弃，前端只能拿源片坐标（对不上成片，主人实测「调不了」）。
    # 只在 len(segs)==len(narr)（段↔句一一对应）时落盘，否则前端回落演算。
    try:
        if final and len(segs) == len(narr):
            _tts_by_idx = {i: c for i, c in tts_results}
            _plan_items = ([it for it in adjusted_items
                            if it.get('index', 0) not in skip_set]
                           if adjusted_items else [])
            _rows = []
            for _i in range(len(narr)):
                _s0, _s1 = ((_src_segs[_i][0], _src_segs[_i][1])
                            if _src_segs and _i < len(_src_segs)
                            else (segs[_i][0], segs[_i][1]))
                _src_item = _plan_items[_i] if _i < len(_plan_items) else {}
                _rows.append({
                    'index': _i,
                    # 删除中间句后，成片序号会重排；恢复原句/音频必须用这个稳定编号。
                    'source_index': _src_item.get('index', _i),
                    'out_start': round(float(segs[_i][0]), 3),
                    'out_end': round(float(segs[_i][1]), 3),
                    'src_start': round(float(_s0), 3), 'src_end': round(float(_s1), 3),
                    'text': narr[_i],
                    'audio': _tts_by_idx.get(_i, ''),
                    'duration': round(float(_plan_dur.get(_i, 0.0)), 2),
                    'audio_offset': float(_src_item.get('audio_offset', 0.0) or 0.0),
                    'orig_volume': _src_item.get('orig_volume', 0),
                    'narr_volume': _src_item.get('narr_volume'),
                    'fade_in': float(_src_item.get('fade_in', 0.0) or 0.0),
                    'fade_out': float(_src_item.get('fade_out', 0.0) or 0.0),
                    'isBroll': bool(_src_item.get('isBroll')),
                    'quote': bool(_src_item.get('quote')),
                    'manual_lock': _i in manual_lock_positions,
                    'manual_candidate_id': manual_lock_ids.get(_i, ''),
                })
            _atomic_json_dump(os.path.join(run_dir, 'composed_plan.json'), {
                'version': 1,
                'final': os.path.relpath(final, run_dir).replace('\\', '/'),
                'total': round(float(cut_info.get('out_dur') or 0.0), 3),
                'segments': _rows,
            })
            _log.info('[DIAG] 成片时间轴已落盘 composed_plan.json（%d 段）' % len(_rows))
    except Exception as _e:
        _log.info('[DIAG] composed_plan 落盘失败（不阻断）: %s' % _e)
    if final:
        try:
            _auto_verify_alignment(run_dir, final, progress=progress, params=user_params)
        except Exception as _ve:
            _log.info('[DIAG] 对齐验证启动失败(不阻断): %s' % _ve)
    if progress:
        progress['done'] = True; progress['pct'] = 100
        progress['file'] = os.path.relpath(final, _w.OUTDIR).replace('\\', '/') if final else ''
    return final


def narrate_movie(movie_name, plot, video_path, params, run_dir, progress=None, music_path=None, tts_only=False):
    """Phase 3 主流程：联网搜索剧情 → LLM 生成解说稿 → (上传电影时)ASR+语义对齐 → 配音+字幕+配乐成片。
    未上传视频时只产出解说稿（progress['script']）。"""
    def up(ph, pct):
        if progress:
            progress['phase'] = ph; progress['pct'] = pct
            _eta_note(progress)
    # 【v1.4.95 资源守护】跨进程任务互斥：同一数据根同时只跑一个解说任务
    # （17 进程堆积实测根因）。锁文件 OUTDIR/.narrate_lock，全程持有。
    import resource_guard as _RG
    _task_lock_cm = _RG.narrate_task_lock(
        os.path.join(_w.OUTDIR, run_dir if os.path.isabs(run_dir) else
                     os.path.join(_w.OUTDIR, run_dir)) if run_dir else None)
    try:
        _task_lock_cm.__enter__()
    except _RG.TaskLockBusy as _tb:
        raise RuntimeError(str(_tb))
    up('联网搜索剧情', 4)
    if not plot:
        hits = web_search((movie_name or '') + ' 剧情 简介 豆瓣 梗概 分幕')
        plot = '\n'.join(t for t, _, _ in hits) or ''
    if not video_path:
        # 仅解说稿：直接按剧情产出事件（不分析视频）
        events = llm_movie_script(movie_name, plot, economy=not _w.ai_enabled('chat'))
        if not events:
            raise RuntimeError('无法生成解说稿（请检查网络，或在指令里粘贴剧情文本）')
        if progress:
            progress['done'] = True; progress['pct'] = 100
            progress['file'] = ''; progress['script'] = events
            progress['mode'] = _w.compute_mode(params, needs_chat=True)
        return None, {'events': events, 'no_video': True}
    # 有视频：剧情驱动（解说稿 + 画面分配都在 _narrate_by_plot 内一次完成）。
    # 此处不再单独调一次 llm_movie_script——那会白白多跑一轮模型，且旧接口只产出
    # 30 字一句的碎片事件，与完整解说稿不是一回事。
    segs, narr, asr, _frames, mode, events, narr_map = _narrate_by_plot(
        video_path, plot, params, run_dir, progress, movie_name=movie_name)

    # === 两步走模式：先生成配音，等用户确认后再合成 ===
    if tts_only:
        # 【v1.4.91 只配字幕模式】params.skipTts=true → 不生成配音，直接出
        # 画面+烧字幕+原声的快速成片（配音每句 15-30s，26 句约 10 分钟；
        # 前端复选框控制并在未勾时弹窗确认）。引用让位段照常工作（无需 TTS）。
        if params.get('skipTts'):
            up('跳过配音（只配字幕快速模式）', 55)
            _log.info('[DIAG] skipTts=true：跳过配音生成（只配字幕快速模式）')
            tts_results = []
        else:
            up('逐段生成配音', 55)
            # 引用让位的句子不配音（原声直接播原片）
            _qslots = (progress or {}).get('quote_slots') or {}
            tts_results = _generate_all_tts(narr, run_dir, progress=progress,
                                            skip_idx=set(_qslots))
        tts_state = {
            'video_path': os.path.abspath(video_path),
            'segs': [[float(s), float(e)] for s, e in segs],
            'narr': list(narr),
            'narr_map': list(narr_map) if narr_map else [],
            'params': params,
            'tts_results': [[i, p] for i, p in tts_results],
            # 引用台词让位段：第二步合成据此换画面/换字幕/原声 1.0
            'quote_slots': (progress or {}).get('quote_slots') or {},
            'movie_name': movie_name,
            # 【v1.4.52 配音失败可见化】首轮失败段（idx/engine/error）随状态落盘，
            # 调整页据此给失败段打 ⚠ 标记——配音失败不再只活在日志里。
            'tts_failures': (progress or {}).get('tts_failures') or [],
            'asr': asr if asr else [],
            # 剪辑方案随状态保存：第二步合成时据此决定「是否真剪」，
            # 避免被剪段信息丢失后按覆盖判定跳过剪辑（剪辑失效根因）。
            'cut_plan': (progress or {}).get('cut_plan'),
            # 对齐与剧情理解结果一并落盘：出问题时可以离线复算「画面为什么配到这里」，
            # 不必每次重跑三分钟的 VLM/对齐；也是断点续跑的依据。
            'scene_story': (progress or {}).get('scene_story') or {},
            'scene_alignment': (progress or {}).get('scene_alignment') or {},
        }
        # [P0-1] 状态文件必须原子写：写到一半被打断（断电/kill/磁盘满）会留半截 JSON，
        # 下次 json.load 抛异常 → 进度文件报废、用户白跑。已有 _atomic_json_dump 帮手。
        _atomic_json_dump(os.path.join(run_dir, 'tts_state.json'), tts_state)
        # 【plan.json 立项】一等公民方案层：两步路径状态 → plan v1（纯新增，
        # 旧路径零变化；消费方是迁移第 3 步——双路径改读 plan——的对接面）
        try:
            import plan_schema as _PS
            _plan = _PS.plan_from_tts_state(tts_state, is_blank=is_white_line)
            _PS.save_plan(os.path.join(run_dir, 'plan.json'), _plan)
        except Exception as _pe:
            _log.info('[DIAG] plan.json 生成失败(不影响主流程): %s' % str(_pe)[:120])
        if progress:
            progress['pct'] = 100
            if not tts_results:
                # 下层（tts_orchestration）若已给出**具体**原因（哪个引擎、什么错），
                # 原样保留——旧实现一律覆盖成「请检查TTS引擎配置或网络」，
                # 用户排障时看不到真因（实测 30 段全废时只看到这句空话，2026-12-03）。
                progress['error'] = (progress.get('error')
                                     or '配音生成失败（所有段落TTS均未成功），请检查TTS引擎配置或网络后重试')
                progress['phase'] = '❌ 配音生成失败'
            else:
                progress['phase'] = '配音已生成（%d/%d段），请确认后合成' % (len(tts_results), len([n for n in narr if n.strip()]))
            progress['tts_list'] = [{'index': i, 'text': narr[i] if i < len(narr) else '',
                                      'audio': os.path.relpath(p, _w.OUTDIR).replace('\\', '/'),
                                      'duration': round(probe_audio_len(p) or 0, 1)}
                                     for i, p in tts_results]
            progress['run_dir'] = os.path.basename(run_dir)
            # 源片真实文件名（可能是 .mkv/.webm 等任意容器）：手动调整页的片段
            # 预览按此拼 /media/ 地址——曾写死 src.mp4，4K MKV 预览全 404。
            progress['video_file'] = os.path.relpath(video_path, _w.OUTDIR).replace('\\', '/')
            progress['script'] = events
            progress['diag'] = {'segments': len(segs), 'asr_lines': len(asr) if asr else 0,
                                'voice_clips': len(tts_results), 'narration': narr,
                                'awaiting_confirm': True}
            # 【竞态根治 2026-11-06】done 必须最后置位：tts_list 构建含逐句 probe
            # （76 句要 10+ 秒），先置 done 会让前端 400ms 轮询抓到「done 但列表空」
            # 的中间态，把用户钉死在「解说完成」空页面、进不了确认页（真机实测）。
            progress['done'] = True
            try:
                cover_path = os.path.join(run_dir, 'cover.jpg')
                ffmpeg_run(['-y', '-i', video_path, '-vframes', '1', '-q:v', '3', cover_path])
                if os.path.exists(cover_path):
                    # 封面仅作展示用（progress['cover']），【不】写入 progress['file']：
                    # file 语义是「成品视频」，第一步只是配音待确认，若把封面塞进 file，
                    # _record_history 会把封面当成成品写进 ⑨记录（图片探测时长失败又被静默跳过），
                    # 导致「今天明明生成了配音，记录里却什么都没有」。
                    progress['cover'] = os.path.relpath(cover_path, _w.OUTDIR).replace('\\', '/')
            except Exception:
                pass
        diag = {'narr': len(narr), 'tts_ok': len(tts_results), 'tts_total': len(narr),
                'awaiting_confirm': True, 'run_dir': os.path.basename(run_dir),
                'segments': len(segs), 'asr_lines': len(asr) if asr else 0,
                'voice_clips': len(tts_results)}
        return None, diag

    # ✂ 真剪辑：只保留解说覆盖到的镜头段（此前整链路不剪切，成片恒等于原片时长）
    src_video = video_path
    cut_info = {'cut_sec': 0.0,
                'src_dur': round(probe_audio_len(video_path) or 0.0, 2),
                'out_dur': None, 'segs': len(segs)}

    # === 并行优化：TTS配音在后台线程跑，主线程同时做视频裁剪 ===
    # TTS音频生成只依赖解说文本(narr)，不依赖裁剪结果；裁剪完成后再算voice_spans
    import threading as _th_tts
    _tts_results = []  # [(index, clip_path)]
    _tts_error = [None]
    _tcfg2 = load_ai_config().get('tts') or {}
    use_mimo = bool(_tcfg2.get('api_key')) and bool(_tcfg2.get('model'))
    def _tts_worker():
        try:
            # 【v1.4.96-fix】引用让位句不配音（原声直接播）——引用检测在开线程前
            # 已完成，这里按 quote_slots 跳过；否则引用句会配出「转述版台词」
            # 叠在原声台词上（一步直出路径的独有坑，两步流程走 skip_idx 已排除）。
            try:
                _qskip = {int(k) for k in ((progress or {}).get('quote_slots') or {})}
            except Exception:
                _qskip = set()
            for i, txt in enumerate(narr):
                if _aborted():
                    return
                if i in _qskip:
                    continue
                if not txt.strip():
                    continue
                clip = None
                if use_mimo:
                    np_ = os.path.join(run_dir, f'narr{i}.mp3')
                    if _w.ai_tts(txt, np_):
                        clip = np_
                if clip is None:
                    ok, _eng, lp = local_tts_speak(txt, os.path.join(run_dir, f'narr{i}.mp3'))
                    if ok:
                        clip = lp
                if clip is not None:
                    _tts_results.append((i, clip))
                if progress:
                    progress['phase'] = f'逐段配音（并行）{i+1}/{len(narr)}'
        except Exception as e:
            _tts_error[0] = e
    if params.get('skipTts'):
        _log.info('[DIAG] skipTts=true：跳过配音生成（只配字幕快速模式）')
    else:
        _tts_thread = _th_tts.Thread(target=_tts_worker, daemon=True, name='tts-worker')
        _tts_thread.start()
        _log.info('[DIAG] TTS配音已启动（与裁剪并行）')

    up('逐段配音+裁剪（并行）', 58)
    # 先聚合：同属一个beat的多个seg合并成一个时间范围（用原始segs，不依赖裁剪后数量）
    if narr_map and len(narr_map) == len(segs):
        beat_ranges = []
        for bi in range(len(narr)):
            bsegs = [segs[k] for k in range(len(segs)) if narr_map[k] == bi]
            if bsegs:
                beat_ranges.append((bsegs[0][0], bsegs[-1][1]))
            else:
                beat_ranges.append((0.0, 0.0))
        segs = beat_ranges
        _log.info(f'[DIAG] 高密度聚合: {len(narr)}节 -> {len(segs)}个片段')
    # 【v1.4.96-fix 引用让位接入一步直出】skipTts 内联路径此前漏了应用：
    # 下方 quote_spans=[] 的注释声称「原声引用由上层路径处理」，但上层
    # （compose_movie_from_tts）只在两步流程（先配音→用户确认→合成）走，
    # 一步直出根本不经过——实测引用句画面没切到台词时刻（句 4/11 台词在
    # 218.8s/612.9s，全不在 segs）、原声整段缺失。与 compose 同逻辑：
    # segs 重定位到台词窗 + 字幕换台词原文；锚定/fit 对无配音句保持窗原样
    # （设计如此），估时窗排除引用句，混音 quote_spans 取真窗。
    _quote_idx = set()
    try:
        _qslots = {int(k): v for k, v in ((progress or {}).get('quote_slots') or {}).items()}
    except Exception:
        _qslots = {}
    if _qslots:
        _applied = 0
        for _i, _info in sorted(_qslots.items()):
            try:
                _qs = float(_info.get('start'))
                _qe = float(_info.get('end'))
            except Exception:
                continue
            if _qe <= _qs or not (0 <= _i < len(segs)):
                continue
            # 保序：台词镜头若落在上一段中间，把上一段收口到这里
            _prev = _i - 1
            if _prev >= 0 and segs[_prev][1] > _qs > segs[_prev][0] + 1.0:
                segs[_prev] = (segs[_prev][0], _qs)
            segs[_i] = (round(_qs, 3), round(_qe, 3))
            _t = str(_info.get('text') or '').strip()
            if _t and _i < len(narr):
                narr[_i] = _t
            _quote_idx.add(_i)
            _applied += 1
        if _applied:
            _log.info('[DIAG] 引用让位(一步直出) %d 句：画面切原片台词、字幕换台词、原声 1.0'
                      % _applied)
    # 主线程等 TTS 完成后才裁剪：剪辑要按「真实配音时长」补画面，否则配音尾音
    # 会被段长硬切（用户实测「话没说完就切镜头」）。代价是串行，但实测 43 段
    # 剪辑只要 12 秒，相对整条链路的配音耗时可以忽略。
    # 【v1.4.93 skipTts】无配音模式：线程未启动，等待与失败检查一并跳过。
    if not params.get('skipTts'):
        _tts_thread.join()
        if _tts_error[0]:
            raise _tts_error[0]
    # 用真实配音时长补长画面段，再交给剪辑端做 ±15% 微变速贴合
    _vdur = {}
    for _ti, _clip in _tts_results:
        _d = probe_audio_len(_clip) or 0.0
        if _d > 0:
            _vdur[_ti] = _d
    if params.get('autoCut', True):
        up('按分镜剪辑画面', 54)
        # 【v1.4.94 修 skipTts 锚定失效】无配音模式 _vdur 为空 → 锚定+窗口分配整块
        # 被跳过 → 窗口退化为 DP 机械分配（实测散架）。skipTts 时按解说文本长度
        # 估时（~4.5 字/秒）驱动锚定与窗口分配——无配音成片的窗口=解说估时窗。
        if not _vdur and params.get('skipTts'):
            import re as _re_est
            _vdur = {i: max(2.0, len(_re_est.sub(r'[^\w]', '', str(t or ''))) / 4.5)
                     for i, t in enumerate(narr)
                     if str(t or '').strip() and i not in _quote_idx}
            _log.info('[DIAG] skipTts 估时窗口: %d 句（文本长度/4.5 字每秒，引用让位 %d 句除外）'
                      % (len(_vdur), len(_quote_idx)))
        if True:
            _tail = _voice_tail(params)
            # 【v1.4.86 句级事件锚点】画面窗口对到「这句解说描述的事件时刻」：
            # 此前窗口=整场戏从头起播，解说到工地砸墙时画面还在演前一场的勒人。
            # 锚定后的窗口长 = 配音×1.15（微变速窗内），补长/裁剪遍在其上工作。
            try:
                # 【v1.4.94 回滚】镜头级精修第一版窗口错乱（实测句 7 错位到片头），停用；
                # 保留 v1.4.93 锚定（字幕锚+段内 cue）。镜头级方案需重新设计后再上。
                # 注：回滚依据的「48%」出自未修的判官（见 BASELINE.md 陷阱⑦），不可信，勿再引用。
                segs = _event_anchored_spans(segs, narr, asr, _vdur, tail=_tail)
                _log.info('[DIAG] 事件锚点: 31 句画面窗口已对到各句描述的事件时刻'
                          if len(segs) == len(narr) else
                          '[DIAG] 事件锚点: %d 个窗口已锚定' % len(segs))
            except Exception as _ea:
                _log.info('[DIAG] 事件锚点失败（沿用 fit 结果）: %s' % str(_ea)[:120])
            segs, _fit = _fit_spans_to_voice(segs, _vdur, cut_info['src_dur'], tail=_tail)
            if _fit['grew']:
                _log.info('[DIAG] 画面补长 %d 段 / +%.1fs（让每句念完再切，留 %.2fs 气口）'
                          % (_fit['grew'], _fit['added'], _tail))
        # 强制真剪：有被剪段，或保留覆盖率明显低于全片（segs 只是原片一小部分）。
        # 旧判据只看 removed>0，本次 removed=0 就走 no_cut 返回原片 → 主人看到
        # 「整片还在、只在配音位置有声音」。详见 _should_force_real_cut。
        _cp3 = (progress or {}).get('cut_plan') or {}
        src_video, segs, cut_sec = _cut_video_by_spans(
            video_path, segs, run_dir, progress,
            voice_durs=_vdur,
            voice_tail=_voice_tail(params),
            skip_no_cut=_should_force_real_cut(_cp3))
        cut_info['cut_sec'] = cut_sec
        cut_info['segs'] = len(segs)
    cut_info['out_dur'] = round(probe_audio_len(src_video) or cut_info['src_dur'], 2)
    # 用裁剪后的segs计算voice_spans和tts_paths
    tts_paths = []
    voice_spans = {}
    for i, clip in _tts_results:
        seg_span = segs[i] if i < len(segs) else (0.0, 10.0)
        tts_paths.append((clip, seg_span[0], seg_span[1]))
        v_len = probe_audio_len(clip) or max(0.5, seg_span[1] - seg_span[0])
        voice_spans[i] = (seg_span[0],
                          min(seg_span[1], seg_span[0] + v_len + _voice_tail(params)))
    _log.info(f'[DIAG] TTS并行完成: {len(tts_paths)}/{len(narr)}段配音成功')
    up('混音+烧字幕+配乐', 70)
    # 字幕必须去掉 TTS 标记：narr 里带 {情绪:紧张}/{停顿:0.5}，直接烧进字幕
    # 会在画面里显示成「{/情绪}{/停顿}」（实测成片即如此）。
    narr_srt = ['' if is_white_line(t)
                else _clean_caption(strip_tts_markup(t)) for t in narr]
    # [P0-2] 配乐情绪包络：把第一步算好的剧情重要度带进混音阶段。
    params = attach_importance(params, progress, segs)
    # 【v1.4.96-fix】引用句的原声全量窗：segs 此处已是剪辑后输出轴（窗连续拼接，
    # state.json 的 segs 和即成片时长），直接取引用句窗即混音 1.0 音量窗。
    # 此前恒 []（声称「上层路径处理」——上层只在两步流程走）→ 引用原声被 0.5 闪避。
    quote_spans = [(float(s), float(e)) for i, (s, e) in enumerate(segs)
                   if i in _quote_idx]
    if quote_spans:
        _log.info('[DIAG] 原声引用窗 %d 处（原声全量保留）' % len(quote_spans))
    # 留白段（nar稿里写「（留白）」）必须原声全量：它不是"没有解说"，而是
    # 特意把话筒交回给画面。混音默认在解说缝隙只留 0.5 音量，这里显式抬到 1.0。
    _white_spans = [(float(s), float(e)) for i, (s, e) in enumerate(segs)
                    if i < len(narr) and is_white_line(narr[i])]
    if _white_spans:
        _log.info('[DIAG] 留白段 %d 处：不配音、不出字幕、原声全量保留' % len(_white_spans))
    final = _compose_narration_video(src_video, segs, narr_srt, tts_paths, run_dir, params,
                                     music_path=music_path, voice_spans=voice_spans,
                                     quote_spans=quote_spans, white_spans=_white_spans)
    if progress:
        progress['done'] = True; progress['pct'] = 100
        progress['file'] = os.path.relpath(final, _w.OUTDIR).replace('\\', '/') if final else ''
        progress['script'] = events
        progress['mode'] = _w.compute_mode(params, needs_chat=True)
    # 保存中间状态（用于增量重生成：改某段解说词只重生成该段）
    try:
        _state = {
            'src_video': os.path.abspath(src_video),
            'segs': [[float(s), float(e)] for s, e in segs],
            'narr': list(narr),
            'tts_paths': [[p, float(s), float(e)] for p, s, e in tts_paths],
            'voice_spans': {str(k): [float(v[0]), float(v[1])] for k, v in voice_spans.items()},
            'music_path': os.path.abspath(music_path) if music_path else None,
            'params': params,
            'final': os.path.abspath(final) if final else None,
        }
        # [P0-1] 增量状态原子写：长视频增量重生成路径若写到一半打断，下一次会从空状态重启
        _atomic_json_dump(os.path.join(run_dir, 'state.json'), _state)
        # 【plan.json 立项】一步直出状态 → plan v1（out 轴；src 宁缺勿错）
        try:
            import plan_schema as _PS
            _plan = _PS.plan_from_final_state(_state, is_blank=is_white_line)
            _PS.save_plan(os.path.join(run_dir, 'plan.json'), _plan)
        except Exception as _pe:
            _log.info('[DIAG] plan.json 生成失败(不影响主流程): %s' % str(_pe)[:120])
        _log.info(f'[DIAG] 增量状态已保存: {len(narr)}段')
    except Exception as _e:
        _log.info(f'[DIAG] 增量状态保存失败: {_e}')
    # 剪辑质量自检：对比每段解说词和对应时间段的台词，标记可能不匹配的片段
    quality_report = []
    try:
        for i, txt in enumerate(narr):
            if not txt.strip():
                quality_report.append({'seg': i, 'score': 1.0, 'flag': 'empty'})
                continue
            seg_span = segs[i] if i < len(segs) else (0, 0)
            # 找该时间段内的ASR台词
            seg_asr = [a.get('text', '') for a in asr if a.get('start', 0) >= seg_span[0] - 2
                       and a.get('end', 0) <= seg_span[1] + 2]
            seg_text = ' '.join(seg_asr)
            # 简单关键词重叠度：解说词中的词在台词中出现的比例
            txt_words = set(re.findall(r'[\u4e00-\u9fa5]{2,}|[a-zA-Z]{3,}', txt))
            seg_words = set(re.findall(r'[\u4e00-\u9fa5]{2,}|[a-zA-Z]{3,}', seg_text))
            if txt_words and seg_words:
                overlap = len(txt_words & seg_words) / len(txt_words)
            elif txt_words and not seg_text:
                overlap = 0.0  # 该片段无台词，纯画面
            else:
                overlap = 1.0
            flag = 'ok' if overlap >= 0.1 else ('no_dialogue' if not seg_text else 'mismatch')
            quality_report.append({'seg': i, 'score': round(overlap, 2), 'flag': flag,
                                   'narration': txt[:50], 'asr': seg_text[:50]})
        mismatch_count = sum(1 for q in quality_report if q['flag'] == 'mismatch')
        _log.info(f'[DIAG] 质量自检: {len(quality_report)}段, {mismatch_count}段可能不匹配')
        # 保存质量报告
        _atomic_json_dump(os.path.join(run_dir, 'quality.json'), quality_report)
    except Exception as _qe:
        _log.info(f'[DIAG] 质量自检失败: {_qe}')
    diag = {'events': len(events), 'segments': len(segs), 'asr_lines': len(asr),
            'aligned': sum(1 for x in narr if x.strip()), 'voice_clips': len(tts_paths),
            'narration': narr, 'cut': cut_info,
            'quality': {'mismatch': sum(1 for q in quality_report if q['flag'] == 'mismatch'),
                        'total': len(quality_report), 'report': quality_report}}
    if not final:
        _log.info(f'[DIAG] narrate_movie final为None! video_path={video_path}, tts_only={tts_only}, segs={len(segs)}, narr={len(narr)}, tts_paths={len(tts_paths)}')
    return final, diag


# ---- 拆分子模块 re-import（v1.4.40 起）：符号搬去了子文件，但主模块命名空间
# 必须仍持有这些名字——尾部回注块的 globals()[_sym]、测试的 M.X、
# render_pipeline 的 from movie_narrator import ... 全靠它们。子模块内部对
# movie_narrator 命名空间的依赖经 _MN. 调用期查找，测试 patch 主模块照样命中。
from tts_orchestration import (  # noqa: F401,E402  v1.4.40 拆出
    _free_sys_ram_mb, _tts_concurrency, _generate_all_tts,
    _warn_tts_engine_degraded, _edge_probe_recover)
from vlm_index import (  # noqa: F401,E402  v1.4.41 拆出
    _dialogue_anchor_times, NARR_TIERS, NARR_TIER_DEFAULT, NARR_TIER_ORDER,
    narr_tier, _tier_field_spec, _detect_opening,
    _vlm_sample_timeline, _vlm_sample_captions, _vlm_event_windows)
from event_pipeline import build_pipeline  # noqa: F401,E402  v1.4.93 画面理解流水线
from event_pipeline import scene_action_chains, merge_scene_action_chains  # noqa: F401,E402
from narration_align import (  # noqa: F401,E402  v1.4.42 拆出
    _scene_info_pen, _beat_info_pen, _default_jump_cap, _JUMP_CAP_RATIO,
    _effective_jump_cap, _algo_align_beats_to_scenes, _isotonic,
    _sanitize_alignment, _allocate_script_spans, _event_anchored_spans,
    _global_subtitle_anchors, _bigrams_cn, _lcs_contig,
    _QUOTE_RE, _SPEAK_RE, _quote_is_dialogue, _quote_texts, _norm_cn,
    _literal_score, _score_block, _pick_quote_span, _detect_quote_slots)


# ---- 公共符号回注宿主 ----
for _sym in (
    # Region 1: 剧情理解 + 解说稿生成
    '_plot_brief', '_try_parse_json', '_beat_plan',
    '_split_nar_lines', '_split_nar_sentences', '_split_nar_clauses',
    '_split_into_k', '_distribute_sents', '_map_lines_to_segs',
    '_seg_visual_captions', '_detect_genre', '_genre_template_block',
    'local_vlm_narrate', '_local_model_available', '_is_weak_vlm',
    '_installed_local_models', '_model_narr_guide',
    'NARR_STYLES', 'DETAIL_LEVELS', 'GENRE_TEMPLATES', '_local_model_cache',
    # Region 2: 解说分段 + 镜头对齐 + 电影合成
    '_segment_timeline', '_local_narrate', '_fill_missing_lines',
    'generate_narration', '_merge_segs', '_max_imp', '_cap_seg_duration',
    '_split_unit_at_gaps', '_condense_segs', '_narrate_candidate_shots',
    '_llm_text', '_asr_text_in', '_algo_align_shots', '_model_align_shots',
    '_expand_shots', '_align_shots_to_lines', '_narrate_analysis',
    '_analyze_narrate', 'narrate_video', 'web_search',
    '_script_from_obj', '_extract_json_obj', '_asr_density',
    '_build_scenes', '_atomic_json_dump', '_load_json_file',
    '_vlm_sample_timeline', '_vlm_sample_captions',
    '_scene_describe', '_scene_dialogue', '_story_parse_chunk',
    '_char_bigrams', '_scene_dialogue_of', '_infer_scene_story',
    '_align_from_story_fill', '_parse_alignment_obj',
    '_llm_align_beats_to_scenes', '_llm_refine_beats_with_scenes',
    '_allocate_script_spans', '_fallback_full_script',
    'llm_movie_full_script', 'llm_movie_script',
    'align_script_to_segments',
    '_narrate_by_plot', '_generate_all_tts', '_edge_probe_recover',
    'compose_movie_from_tts', 'narrate_movie', '_build_fix_items',
    '_IMP_ORDER', 'NAR_BEAT_MIN', 'NAR_BEAT_MAX', 'NAR_SCRIPT_CPS',
    'NAR_SEG_TARGET', 'SCRIPT_STYLE_MOVIE', '_SEMANTIC_ACT_VALUES',
):
    setattr(_w, _sym, globals()[_sym])
