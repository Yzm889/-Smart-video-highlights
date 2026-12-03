# -*- coding: utf-8 -*-
"""CosyVoice2-0.5B 推理脚本（venv子进程）。

两种用法：
  常驻模式（推荐）： cosyvoice_worker.py serve <model_dir>
      模型只加载一次；从 stdin 逐行读 JSON 请求：
        {"txt": "要合成的文本", "out": "输出wav路径", "ref": "参考音频路径"}
      每个请求回写一行 JSON：
        {"ok": true, "out": "..."} 或 {"ok": false, "error": "..."}
      收到 "QUIT" 或 EOF 退出。文本单行（解说稿已按句切分，天然满足）。
  单发模式（调试兼容）： cosyvoice_worker.py <txt_file> <out_wav> <model_dir> <ref_wav>

为什么需要常驻模式：CosyVoice2-0.5B 模型加载约 100s，逐句起新进程会让一条
30 句的解说在 TTS 上耗近一小时（2026-11-06 实测）；常驻后仅首句付加载成本。
"""
import json
import os
import sys
import time
import traceback

_here = os.path.dirname(os.path.abspath(__file__))
repo_dir = os.path.join(_here, 'CosyVoice')
matcha = os.path.join(repo_dir, 'third_party', 'Matcha-TTS')
if os.path.isdir(matcha):
    sys.path.insert(0, matcha)
if os.path.isdir(repo_dir):
    sys.path.insert(0, repo_dir)

# 【v1.4.102 修 worker 启动即崩】CosyVoice 的 frontend.py 无条件 `import whisper`
# 与 `import pyworld`，但推理链根本不用它们（whisper 只用来算参考音 mel 前端，
# pyworld 只在训练期提 F0）。本机 openai-whisper 装不上，缺这俩会让 worker 一
# 启动就 ModuleNotFoundError → 命令行闪一下就没了、试听永远「合成中」。
# 项目自带 cosyvoice_stub 提供这两个模块的最小实现（whisper 用 torchaudio 复刻
# mel 前端，与官方一致），这里在 import cosyvoice 之前注入路径。
# 桩目录随 FrameCut.spec 一起打包，源码模式/EXE 都能用。
_stub_dir = os.path.join(_here, 'cosyvoice_stub')
if os.path.isdir(_stub_dir):
    sys.path.insert(0, _stub_dir)

try:  # Windows 管道默认跟随本地编码（中文系统是 GBK），显式切 UTF-8
    sys.stdin.reconfigure(encoding='utf-8')
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass


def _load_model(model_dir):
    """加载 CosyVoice：优先 CosyVoice3（AutoModel），回退 CosyVoice2。

    【2026-12-02 升到 CosyVoice3】官方现在主推 Fun-CosyVoice3-0.5B-2512，
    入口类是 `AutoModel(model_dir=...)`（关键字参数），并且 zero-shot 的
    prompt_text 需要 `You are a helpful assistant.<|endofprompt|>` 前缀；
    CosyVoice2 用的是 `CosyVoice2(dir, ...)` 位置参数、无前缀。
    两种都试，谁先可用用谁——旧权重不删也能继续跑。
    """
    _cls3 = None
    try:
        from cosyvoice.cli.cosyvoice import AutoModel as _cls3  # v3 官方入口
    except Exception:
        pass
    if _cls3 is not None:
        try:
            print('[worker] 使用 AutoModel（CosyVoice3）', flush=True)
            # fp16 必传：v3 默认 fp32，整模型约 9GB，12GB 卡上只要 ollama 驻留
            # 就必然 CUDA OOM（2026-12-02 实测）。fp16 约 2~3GB，音质无损可辨。
            return _cls3(model_dir=model_dir, fp16=True), 'v3'
        except Exception as _e:
            print('[worker] AutoModel 加载失败，回退：%s' % _e, flush=True)
    try:
        from cosyvoice.cli.cosyvoice import CosyVoice3 as _C
        print('[worker] 使用 CosyVoice3 类', flush=True)
        # CosyVoice3.__init__ 没有 load_jit 参数（CosyVoice2 才有）
        return _C(model_dir, fp16=True), 'v3'
    except Exception as _e:
        print('[worker] CosyVoice3 类加载失败，回退 CosyVoice2：%s' % _e, flush=True)
    from cosyvoice.cli.cosyvoice import CosyVoice2
    # fp16：显存砍半（~2GB），留给同机的 Ollama 文字模型（实测它常驻占 9GB+，
    # fp32 会把 CosyVoice 挤到共享内存，每句慢 10 倍以上）；音质损失可忽略。
    return CosyVoice2(model_dir, load_jit=False, load_trt=False, fp16=True), 'v2'


def _ref_prompt_text(ref_wav, explicit=None):
    """参考音频的文字稿：显式传入优先，否则找 ref 同名 .txt 侧车文件。
    zero-shot 克隆必须「音频+文字稿」成对（官方 example.py 即如此），
    缺文字稿会合成乱码音节（2026-11-06 实测）。"""
    if explicit:
        return explicit
    sidecar = os.path.splitext(ref_wav)[0] + '.txt'
    if os.path.exists(sidecar):
        try:
            with open(sidecar, encoding='utf-8') as f:
                return f.read().strip()
        except Exception:
            pass
    return ''


def _synth(model, text, ref_wav, out_path, prompt_text='', ver='v2', instruct=''):
    """声音克隆合成，成功返回 True。

    两条路（2026-12-02 影视解说情感固化）：
      · instruct 非空 → inference_instruct2(text, instruct, ref_wav)
        指令只引导这一句的情感/语气，音色仍来自参考音（音色/情感解耦）。
        CosyVoice3 的 instruct 必须带 `You are a helpful assistant.<|endofprompt|>`。
      · instruct 空 → inference_zero_shot(text, prompt_text, ref_wav) 传统克隆。
        ver='v3' 时参考文字稿同样补官方前缀，缺了会把参考稿当正文念。

    【关键修复】流式合成 yield 多个 chunk，必须全部 torch.cat 拼接再存。
    旧版只存第一个 chunk，长句被截断（实测 262 字只出 17s）。
    """
    import torch
    import torchaudio
    d = os.path.dirname(os.path.abspath(out_path))
    if d:
        os.makedirs(d, exist_ok=True)
    if instruct:
        if '<|endofprompt|>' not in instruct:
            instruct = ('You are a helpful assistant.' + instruct + '<|endofprompt|>')
        gen = model.inference_instruct2(text, instruct, ref_wav,
                                        zero_shot_spk_id='', stream=False)
    else:
        if ver == 'v3' and prompt_text and '<|endofprompt|>' not in prompt_text:
            prompt_text = 'You are a helpful assistant.<|endofprompt|>' + prompt_text
        gen = model.inference_zero_shot(text, prompt_text or '', ref_wav,
                                        zero_shot_spk_id='', stream=False)
    chunks = [j['tts_speech'] for j in gen]
    if not chunks:
        return False
    audio = chunks[0] if len(chunks) == 1 else torch.cat(chunks, dim=-1)
    torchaudio.save(out_path, audio, model.sample_rate)
    return os.path.exists(out_path) and os.path.getsize(out_path) > 1000


def serve(model_dir):
    if not os.path.isdir(model_dir):
        print(json.dumps({'ok': False, 'error': 'model dir not found: %s' % model_dir}, ensure_ascii=False), flush=True)
        sys.exit(1)
    t0 = time.time()
    print(json.dumps({'ok': True, 'event': 'loading'}, ensure_ascii=False), flush=True)
    try:
        model, _ver = _load_model(model_dir)
    except Exception as e:
        print(json.dumps({'ok': False, 'error': 'load failed: %s' % e, 'traceback': traceback.format_exc()[-400:]}, ensure_ascii=False), flush=True)
        sys.exit(1)
    print(json.dumps({'ok': True, 'event': 'ready', 'load_sec': round(time.time() - t0, 1)}, ensure_ascii=False), flush=True)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        if line == 'QUIT':
            break
        try:
            req = json.loads(line)
            txt = (req.get('txt') or '').strip()
            out = req.get('out') or ''
            ref = req.get('ref') or ''
            instruct = (req.get('instruct') or '').strip()
            if not txt or not out or not os.path.exists(ref):
                print(json.dumps({'ok': False, 'error': 'bad request: txt/out/ref required, ref must exist'}, ensure_ascii=False), flush=True)
                continue
            pt = ''
            # zero-shot 才必须参考音文字稿；instruct2 用指令代替 prompt_text，不需要
            if not instruct:
                pt = _ref_prompt_text(ref, req.get('prompt_text'))
                if not pt:
                    print(json.dumps({'ok': False, 'error': '参考音频缺文字稿（zero-shot 必须），请放置 %s' % (os.path.splitext(ref)[0] + '.txt')}, ensure_ascii=False), flush=True)
                    continue
            t1 = time.time()
            ok = _synth(model, txt, ref, out, pt, ver=_ver, instruct=instruct)
            print(json.dumps({'ok': bool(ok), 'out': out, 'sec': round(time.time() - t1, 1)}, ensure_ascii=False), flush=True)
        except Exception as e:
            print(json.dumps({'ok': False, 'error': str(e)[:300], 'traceback': traceback.format_exc()[-300:]}, ensure_ascii=False), flush=True)


def one_shot(txt_file, out_path, model_dir, ref_wav):
    """单发模式：兼容旧调用与手动调试。"""
    with open(txt_file, encoding='utf-8') as f:
        text = f.read().strip()
    if not text:
        print('FAIL: empty text')
        sys.exit(1)
    if not os.path.exists(ref_wav):
        print(f'FAIL: ref audio not found: {ref_wav}')
        sys.exit(1)
    if not os.path.isdir(model_dir):
        print(f'FAIL: model dir not found: {model_dir}')
        sys.exit(1)
    print('[CosyVoice] loading model...', flush=True)
    model, _ver = _load_model(model_dir)
    print('[CosyVoice] synthesizing...', flush=True)
    pt = _ref_prompt_text(ref_wav)
    if not pt:
        print('FAIL: ref transcript missing: %s' % (os.path.splitext(ref_wav)[0] + '.txt'))
        sys.exit(1)
    ok = _synth(model, text, ref_wav, out_path, pt, ver=_ver)
    print('OK' if ok else 'FAIL: output too small or missing')
    sys.exit(0 if ok else 1)


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == 'serve':
        serve(sys.argv[2])
    elif len(sys.argv) >= 5:
        one_shot(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4])
    else:
        print('Usage: cosyvoice_worker.py serve <model_dir>')
        print('       cosyvoice_worker.py <txt_file> <out_wav> <model_dir> <ref_wav>')
        sys.exit(1)


if __name__ == '__main__':
    main()
