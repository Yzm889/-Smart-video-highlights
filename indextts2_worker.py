# -*- coding: utf-8 -*-
"""IndexTTS2 常驻 worker（8 维情感向量 + 时长控制，模型只加载一次）。

由 tts_engines.py 用 index-tts 仓库自己的 uv venv 启动，走 stdin/stdout 单行 JSON：
  启动成功  -> {"event":"ready"}
  每请求    <- {"text":..., "out":..., "spk":..., "emo_vector":[8], "emo_text":...,
                "emo_alpha":0.6, "duration_factor":1.0}
  每应答    -> {"ok":true,"path":...} / {"ok":false,"error":...}

默认音色用仓库自带 examples/voice_01.wav —— 用户不录音也能出声，
这是和旧 CosyVoice「必须手动放参考音」最大的区别。
"""
import json
import os

# v1.4.16：模型已完整落在本地目录，禁止 huggingface_hub 再联网做 HEAD 探测。
# huggingface.co 直连不通时会 5xN 次重试把常驻 worker 卡死（实测 240s 无 ready）。
# 只把 endpoint 换成国内可达的镜像；不要设 HF_HUB_OFFLINE —— qwen_tts
# 的 AutoProcessor 还要补一个小 config，强制离线反而会直接报缺文件。
os.environ.setdefault('HF_ENDPOINT', 'https://hf-mirror.com')
import os
import sys
import time

import sys as _sys

class _StdoutGuard:
    """第三方库会往 stdout 裸 print（如 IndexTTS2 的 print(wav.shape)），
    而 stdout 是本进程与父进程的 JSON 协议通道。管道一断，那句 print 会抛
    OSError 22，把整句配音一起毁掉。包一层：写失败就丢弃，绝不让一句
    调试输出毁掉一次推理。"""
    def __init__(self, real):
        self._real = real
    def write(self, s):
        try:
            return self._real.write(s)
        except Exception:
            return len(s) if s else 0
    def flush(self):
        try:
            self._real.flush()
        except Exception:
            pass
    def __getattr__(self, name):
        return getattr(self._real, name)

_sys.stdout = _StdoutGuard(_sys.stdout)


def _find_default_spk(repo_dir):
    """找默认参考音 examples/voice_01.wav，找不到就在兄弟版本目录里找。

    【2026-12-03 修】IndexTTS-2.5 的仓库**不带 examples/voice_01.wav**（实测
    `%LOCALAPPDATA%\\FrameCut\\tts2\\indextts25\\repo\\examples\\` 里只有
    batch/cases.jsonl），而 2.0 的仓库有。代码却硬编码只认当前 repo 的那一个，
    于是装 2.5 的用户每次合成都会失败在「No such file or directory:
    ...indextts25\\repo\\examples\\voice_01.wav」——表现为「配音全失败但进度条照走」。
    这里跨版本兜底：本 repo → 同级的 indextts*/repo/examples/voice_01.wav。
    """
    cand = os.path.join(repo_dir, 'examples', 'voice_01.wav')
    if os.path.isfile(cand):
        return cand
    # repo_dir 形如 .../tts2/<engine>/repo，往上一级就是 .../tts2
    try:
        base = os.path.dirname(os.path.dirname(os.path.abspath(repo_dir)))
        for name in sorted(os.listdir(base)):
            p = os.path.join(base, name, 'repo', 'examples', 'voice_01.wav')
            if os.path.isfile(p):
                return p
    except Exception:
        pass
    return None


def main():
    if len(sys.argv) < 3:
        print(json.dumps({'event': 'error',
                          'error': 'usage: serve <repo_dir> <checkpoints_dir>'}))
        return 1
    repo_dir, ckpt_dir = sys.argv[-2], sys.argv[-1]   # <worker> serve <repo> <ckpt>
    sys.path.insert(0, repo_dir)
    t0 = time.time()
    try:
        # 【v1.4.93 IndexTTS-2.5】入口三层：v2_5（2.5 正式）→ v2（2.0）→ infer（最老）
        _IS_V25 = False
        try:
            from indextts.infer_v2_5 import IndexTTS2
            _IS_V25 = True
        except ImportError:
            try:
                from indextts.infer_v2 import IndexTTS2
            except ImportError:
                from indextts.infer import IndexTTS as IndexTTS2
        if _IS_V25:
            tts = IndexTTS2(
                cfg_path=os.path.join(ckpt_dir, 'config.yaml'),
                model_dir=ckpt_dir,
                use_bf16=True,       # 2.5 只认 bf16（3060 半精度）
                use_cuda_kernel=False,
                use_deepspeed=False,
            )
        else:
            tts = IndexTTS2(
                cfg_path=os.path.join(ckpt_dir, 'config.yaml'),
                model_dir=ckpt_dir,
                use_fp16=True,       # 3060 12GB 必须半精度，否则显存踩线
                use_cuda_kernel=False,
                use_deepspeed=False,
            )
    except Exception as e:
        import traceback
        traceback.print_exc(file=sys.stderr)
        print(json.dumps({'event': 'error', 'error': str(e)[:500]}), flush=True)
        return 1

    default_spk = _find_default_spk(repo_dir)
    if default_spk:
        print(json.dumps({'event': 'ready', 'load_sec': round(time.time() - t0, 1),
                          'spk': os.path.basename(default_spk)}), flush=True)
    else:
        # 没有示例音不代表不能跑：调用方传了 spk 就能合成。只是「不传 spk」的请求会失败，
        # 这里提前把原因说清楚，别让上层只看到一句「合成失败」。
        print(json.dumps({'event': 'ready', 'load_sec': round(time.time() - t0, 1),
                          'spk': '', 'warn': '示例音缺失，需显式指定参考音'}),
              flush=True)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            text = (req.get('text') or '').strip()
            out = req.get('out') or ''
            if not text or not out:
                raise ValueError('缺 text / out')
            spk = req.get('spk') or default_spk
            kw = dict(spk_audio_prompt=spk, text=text,
                      output_path=out, use_random=False, verbose=False)
            if _IS_V25:
                kw['lang'] = (req.get('lang') or 'ZH')   # 2.5 必填（语言→BPE 前缀）
                kw['duration_factor'] = float(req.get('duration_factor') or 1.0)
            if req.get('emo_vector'):
                kw['emo_vector'] = [float(x) for x in req['emo_vector']]
            if req.get('emo_text'):
                kw['use_emo_text'] = True
                kw['emo_text'] = req['emo_text']
                kw['emo_alpha'] = float(req.get('emo_alpha') or 0.6)
            if req.get('interval_silence'):
                # v1.4.76：句间气口毫秒（infer_v2 默认 200）
                kw['interval_silence'] = int(req['interval_silence'])
            if req.get('duration_factor'):
                kw['duration_factor'] = float(req['duration_factor'])
            tts.infer(**kw)
            ok = os.path.exists(out) and os.path.getsize(out) > 1000
            print(json.dumps({'ok': ok, 'path': out,
                              'error': '' if ok else 'no audio output'}), flush=True)
        except Exception as e:
            print(json.dumps({'ok': False, 'error': str(e)[:500]}), flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
