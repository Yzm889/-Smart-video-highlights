# -*- coding: utf-8 -*-
"""v1.4.101 安装器 CosyVoice 源码补丁回归钉。

钉住：安装器对克隆下来的上游 CosyVoice 源码打的 3 个 Windows 兼容补丁
（llm meta-device / model.py map_location=cuda / onnxruntime CUDA provider）
必须能精确匹配上游原码、幂等、且不打错文件。
"""
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import webui_server as S  # noqa: E402


UPSTREAM_FILES = {
    os.path.join('cosyvoice', 'llm', 'llm.py'):
        '        self.model = Qwen2ForCausalLM.from_pretrained(pretrain_path)\n',
    os.path.join('cosyvoice', 'cli', 'model.py'):
        "        self.llm.load_state_dict(torch.load(llm_model, map_location=self.device, weights_only=True), strict=True)\n",
    os.path.join('cosyvoice', 'cli', 'frontend.py'):
        '        self.speech_tokenizer_session = onnxruntime.InferenceSession(speech_tokenizer_model, sess_options=option,\n'
        '                                                                     providers=["CUDAExecutionProvider" if torch.cuda.is_available() else\n'
        '                                                                                "CPUExecutionProvider"])\n',
}


def _make_fresh_repo(tmp):
    for rel, content in UPSTREAM_FILES.items():
        p = os.path.join(tmp, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'w', encoding='utf-8') as f:
            f.write(content)


def test_patch_fresh_repo(monkeypatch):
    """新鲜克隆：3 处全部打上。"""
    tmp = tempfile.mkdtemp(prefix='cosy_patch_test_')
    try:
        _make_fresh_repo(tmp)
        monkeypatch.setattr(S, 'COSYVOICE_REPO_DIR', tmp)
        n = S._patch_cosyvoice_source()
        assert n == 3, '新鲜仓库应打 3 处补丁，实际 %d' % n
        llm = open(os.path.join(tmp, 'cosyvoice', 'llm', 'llm.py'), encoding='utf-8').read()
        assert 'low_cpu_mem_usage=False' in llm and 'FC-PATCH-v101' in llm
        model = open(os.path.join(tmp, 'cosyvoice', 'cli', 'model.py'), encoding='utf-8').read()
        assert "map_location='cpu'" in model and 'mmap=True' in model
        fe = open(os.path.join(tmp, 'cosyvoice', 'cli', 'frontend.py'), encoding='utf-8').read()
        assert 'CUDAExecutionProvider' not in fe
        assert 'providers=["CPUExecutionProvider"]' in fe
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_patch_idempotent(monkeypatch):
    """已打补丁的仓库：重复调用应 0 处，不重复写。"""
    tmp = tempfile.mkdtemp(prefix='cosy_patch_test_')
    try:
        _make_fresh_repo(tmp)
        monkeypatch.setattr(S, 'COSYVOICE_REPO_DIR', tmp)
        assert S._patch_cosyvoice_source() == 3
        assert S._patch_cosyvoice_source() == 0, '第二次应为 0（幂等）'
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_patch_missing_repo(monkeypatch):
    """仓库不存在时安全返回 0。"""
    monkeypatch.setattr(S, 'COSYVOICE_REPO_DIR', os.path.join(ROOT, '__no_such_repo__'))
    assert S._patch_cosyvoice_source() == 0
