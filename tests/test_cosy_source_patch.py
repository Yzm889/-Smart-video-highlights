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


def test_ensure_worker_does_not_write_stale_script(monkeypatch):
    """worker 缺失时必须报缺失，绝不能静默写一份过时脚本。

    旧版会写 34 行脚本（无 serve/instruct2/chunk 拼接），装出来的环境逐句
    重载 9GB 模型且长句被截断，用户完全看不出原因。
    """
    tmp = tempfile.mkdtemp(prefix='cosy_worker_test_')
    try:
        monkeypatch.setattr(S, 'HERE', tmp)
        ok = S._ensure_cosyvoice_worker()
        assert ok is False, '缺失时应返回 False'
        assert not os.path.exists(os.path.join(tmp, 'cosyvoice_worker.py')), (
            '不得凭空写出一份过时 worker')
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_ensure_worker_accepts_real_file(monkeypatch):
    """真实 worker（>2000 字节）存在时返回 True。"""
    tmp = tempfile.mkdtemp(prefix='cosy_worker_test_')
    try:
        src = os.path.join(ROOT, 'cosyvoice_worker.py')
        shutil.copyfile(src, os.path.join(tmp, 'cosyvoice_worker.py'))
        monkeypatch.setattr(S, 'HERE', tmp)
        assert S._ensure_cosyvoice_worker() is True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_spec_packages_cosyvoice_worker():
    """spec 必须把 cosyvoice_worker.py 打进包（否则打包版 /api 装完也没脚本）。"""
    spec = open(os.path.join(ROOT, 'FrameCut.spec'), encoding='utf-8').read()
    assert "'cosyvoice_worker.py'" in spec, 'spec datas 漏了 cosyvoice_worker.py'
    assert 'cosyvoice_worker.py' in spec


def test_worker_injects_cosyvoice_stubs():
    """worker 必须在 import cosyvoice 前注入桩目录，否则启动即崩。

    2026-12-03 主人实测：选 CosyVoice3 点试听，命令行闪几下就没了、永远「合成中」。
    根因是 CosyVoice frontend.py 无条件 import whisper/pyworld/pyarrow，而 venv 里
    没装 → worker 一启动就 ModuleNotFoundError。测试时靠 PYTHONPATH 注入桩才跑通，
    产品启动没注入。现在 worker 自己注入随包分发的 cosyvoice_stub。
    """
    src = open(os.path.join(ROOT, 'cosyvoice_worker.py'), encoding='utf-8').read()
    assert 'cosyvoice_stub' in src, 'worker 必须注入桩目录'
    assert "sys.path.insert(0, _stub_dir)" in src, '必须在 import cosyvoice 前插入路径'
    # 桩文件必须真实存在（whisper 是目录包，pyarrow 也是目录）
    for rel in ('cosyvoice_stub/whisper/__init__.py',
                'cosyvoice_stub/whisper/tokenizer/__init__.py',
                'cosyvoice_stub/pyarrow/__init__.py',
                'cosyvoice_stub/pyarrow/parquet.py',
                'cosyvoice_stub/pyworld.py'):
        assert os.path.exists(os.path.join(ROOT, rel)), '缺桩文件: %s' % rel


def test_spec_packages_cosyvoice_stub():
    spec = open(os.path.join(ROOT, 'FrameCut.spec'), encoding='utf-8').read()
    assert "('cosyvoice_stub', 'cosyvoice_stub')" in spec, 'spec 必须打包桩目录'


def test_worker_captures_stderr():
    """stderr 不再丢 DEVNULL——崩溃时要有 traceback 可查（闪窗问题可诊断）。"""
    src = open(os.path.join(ROOT, 'tts_engines.py'), encoding='utf-8').read()
    assert 'stderr=subprocess.STDOUT' in src, 'worker stderr 必须被捕获'
    assert "'tail': []" in src, '需要 stderr 环形缓冲'


def test_start_failure_code_is_not_asset():
    """权限/占用类启动失败必须归 start，不能再算 asset（排障会走错方向）。

    2026-12-03 实测：IndexTTS2 报 `[Errno 13] Permission denied: indextts2.log`，
    旧实现却分类成 asset（=venv/权重缺失），排障顺着字面找资产，方向全错。
    """
    src = open(os.path.join(ROOT, 'tts2_engines.py'), encoding='utf-8').read()
    assert "code = 'start'" in src, '必须有 start 分类（权限/占用/IO）'
    assert 'Errno 13' in src and 'Permission' in src, '权限错误必须被识别'
    # asset 仍保留给真正的资产缺失
    assert "code = 'asset'" in src, 'asset 分类保留'


def test_vlm_down_pushes_ui_warning():
    """VLM 不可用必须进 UI 警告，不能只打日志（静默降级用户无感）。"""
    src = open(os.path.join(ROOT, 'vlm_index.py'), encoding='utf-8').read()
    assert '_warn_vlm_down' in src, '必须有 VLM 不可用警告函数'
    assert "progress['warnings']" in src, '必须写进 progress warnings（前端 uiWarnings 会显示）'
    assert 'Ollama' in src, '必须识别 ollama 未启动这个最常见原因'


def test_script_prompt_requires_sentence_punct():
    """写稿 prompt 必须要求句间标点——8B 会把两句连写，念出来像卡带。"""
    src = open(os.path.join(ROOT, 'movie_narrator.py'), encoding='utf-8').read()
    assert '【标点】' in src, 'prompt 必须有标点要求'
    assert '两句之间绝不能连着写' in src, '必须明确禁止连写'
    # 粘连检测必须只统计不改文本（规则修复会误伤「吧台」）
    assert '写稿标点疑似粘连' in src, '必须有粘连检测日志'


def test_start_failure_code_is_not_asset():
    """权限/占用类启动失败必须归 start，不能再算 asset（排障会走错方向）。

    2026-12-03 实测：IndexTTS2 报 `[Errno 13] Permission denied: indextts2.log`，
    旧实现却分类成 asset（=venv/权重缺失），排障顺着字面找资产，方向全错。
    """
    src = open(os.path.join(ROOT, 'tts2_engines.py'), encoding='utf-8').read()
    assert "code = 'start'" in src, '必须有 start 分类（权限/占用/IO）'
    assert 'Errno 13' in src and 'Permission' in src, '权限错误必须被识别'
    # asset 仍保留给真正的资产缺失
    assert "code = 'asset'" in src, 'asset 分类保留'


def test_vlm_down_pushes_ui_warning():
    """VLM 不可用必须进 UI 警告，不能只打日志（静默降级用户无感）。"""
    src = open(os.path.join(ROOT, 'vlm_index.py'), encoding='utf-8').read()
    assert '_warn_vlm_down' in src, '必须有 VLM 不可用警告函数'
    assert "progress['warnings']" in src, '必须写进 progress warnings（前端 uiWarnings 会显示）'
    assert 'Ollama' in src, '必须识别 ollama 未启动这个最常见原因'


def test_script_prompt_requires_sentence_punct():
    """写稿 prompt 必须要求句间标点——8B 会把两句连写，念出来像卡带。"""
    src = open(os.path.join(ROOT, 'movie_narrator.py'), encoding='utf-8').read()
    assert '【标点】' in src, 'prompt 必须有标点要求'
    assert '两句之间绝不能连着写' in src, '必须明确禁止连写'
    # 粘连检测必须只统计不改文本（规则修复会误伤「吧台」）
    assert '写稿标点疑似粘连' in src, '必须有粘连检测日志'
