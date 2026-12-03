"""临时桩：让 CosyVoice 的 import 与 zero-shot 前端通过。

cosyvoice/cli/frontend.py 无条件 `import whisper`，且 zero-shot 提取参考音
speech token 时调用 `whisper.log_mel_spectrogram(speech, n_mels=128)`。
本机 openai-whisper 安装失败，这里用 torchaudio 复刻 whisper 的标准 mel 前端：
  - n_fft=400, hop_length=160, sample_rate=16000
  - 丢最后一帧（whisper 原版 stft[..., :-1]）
  - clamp 1e-10 → log10 → 相对最大值 -8dB → (x+4)/4 归一化
滤波器用 librosa/slaney 参数（与 whisper assets/mel_filters.npz 一致）。

注意：这只是导入+前端桩，不提供 whisper ASR 推理；CosyVoice3 zero-shot 不需要它。"""
from . import tokenizer  # noqa: F401

import torch
import torch.nn.functional as F
from torchaudio.functional import melscale_fbanks

_N_FFT = 400
_HOP_LENGTH = 160
_SAMPLE_RATE = 16000


def log_mel_spectrogram(audio, n_mels=128, padding=0):
    if padding > 0:
        audio = F.pad(audio, (0, padding))
    window = torch.hann_window(_N_FFT).to(audio.device)
    stft = torch.stft(audio, _N_FFT, _HOP_LENGTH, window=window, return_complex=True)
    magnitudes = stft[..., :-1].abs() ** 2
    filters = melscale_fbanks(
        n_freqs=_N_FFT // 2 + 1,
        f_min=0.0,
        f_max=_SAMPLE_RATE / 2,
        n_mels=n_mels,
        sample_rate=_SAMPLE_RATE,
        norm='slaney',
        mel_scale='slaney',
    ).T.to(audio.device)  # torchaudio 返回 (n_freqs, n_mels)，whisper 要 (n_mels, n_freqs)
    mel_spec = filters @ magnitudes
    log_spec = torch.clamp(mel_spec, min=1e-10).log10()
    log_spec = torch.maximum(log_spec, log_spec.max() - 8.0)
    log_spec = (log_spec + 4.0) / 4.0
    return log_spec


def load_model(*a, **k):
    raise RuntimeError('whisper 桩：本机未安装 openai-whisper')


def available_models():
    return []
