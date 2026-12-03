# GLM 5.3 Flash 执行手册 — FrameCut 收尾任务

> **一次只发一条**（T0 → T1 → T2 → …）。每条自包含，不需要它读长文档、不需要它做选择。
> 做完按「回报格式」回话，你核对「完成信号」再发下一条。

---

## 通用铁律（每条提示词都已内嵌，此处供你核对）

```
项目根：C:\Users\19891\Desktop\FrameCut-dev
解释器：C:\Users\19891\AppData\Local\Programs\Python\Python313\python.exe

1. 只做本条写明的事。发现别的问题 → 写进「发现」，不要顺手改。
2. 禁止 git stash / checkout / reset / rebase，只允许 add / commit / push / tag。
3. 禁止提交 .mp4 .wav .mp3 .log 及 webui_output/ 下任何文件。
4. 测试不绿不许 commit；测试红了不许改断言让它变绿。
5. 不许新增第三方依赖。
6. 拿不准就停下问，不许猜。
```

---

# T0 · 修配音卡死（最急，主人正卡在这里）

```
【证据】
C:\Users\19891\AppData\Local\FrameCut\tts2\indextts2.log 里：
  2 次推理、2 次 Errno 22 —— 每一句配音都在推理完成后崩掉，一句没成功。

  File "...\tts2\indextts2\repo\indextts\infer_v2.py", line 679, in infer_generator
      print(wav.shape)
  OSError: [Errno 22] Invalid argument
  File "...\tts2\bin\indextts2_worker.py", line 79, in main
      print(json.dumps({'ok': False, 'error': str(e)[:500]}), flush=True)
  OSError: [Errno 22] Invalid argument

【根因链】
1. IndexTTS2 上游库 infer_v2.py:679 有句裸 print(wav.shape)，写的是 worker 的 stdout
2. worker 的 stdout 是父进程的 PIPE，是 JSON 协议通道
3. 父进程在一个没人读的管道上留下 worker（孤儿），管道一断，这句 print 就抛 Errno 22
4. 异常发生在推理最后一步 → 整句结果丢失 → 父进程重启 worker → 每句白算 1.5 分钟

【第一步：worker 的 stdout 加保护】
打开 qwen3tts_worker.py 与 indextts2_worker.py 两个文件，在 import 区之后、main 之前，
插入同一段（两个文件都要）：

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

不要动其它逻辑，尤其不要改协议输出的写法。

【第二步：父进程不许留下孤儿 worker】
打开 tts2_engines.py，找到 class _Serve 的 ask() 方法。
里面有两处把 self.proc 置空（收到 _eos 时、异常分支）。

在 _Serve 里新增一个方法：

    def _reap(self, p):
        """判定这一轮结束/失败时回收进程。
        以前只写 self.proc = None，进程还活着却没人读它的管道 ——
        它算完往 stdout 写结果时抛 Errno 22，整句配音白算。
        """
        try:
            if p and p.poll() is None:
                p.kill()
        except Exception:
            pass
        try:
            if p and p.stdin:
                p.stdin.close()
        except Exception:
            pass

然后在每个 self.proc = None 之前加 self._reap(p)（p 为当前进程对象，没有就用 self.proc）。

**只在这两处回收**：正常拿到结果的路径不要杀进程（worker 要常驻复用，杀了每次都重载模型）。

【第三步：验证】
1. 语法：python -c "import ast;ast.parse(open('qwen3tts_worker.py',encoding='utf-8').read())"
         python -c "import ast;ast.parse(open('indextts2_worker.py',encoding='utf-8').read())"
2. 全量：pytest tests -q   → 必须 1046 passed / 12 skipped / 0 failed
3. 请主人再跑一次配音，观察是否还卡；再看 indextts2.log 里有没有新的 Errno 22

【禁止】
- 不许删/注释上游的 print（第三方 vendored 代码，升级会覆盖）
- 不许把 worker 的 stdout 整体重定向到 stderr（协议会废）
- 不许改模型加载逻辑

【回报格式】
T0 完成，两个 worker 已加 stdout 保护，ask 已补回收，全量 1046 passed
```

---

# T1 · 修配音阶段闪 cmd 窗口

```
【上下文】
主人原话：「进入生成配音的时候又反复跳cmd窗口，闪跳，跳了又退」。
项目自己的代码已全部加 CREATE_NO_WINDOW（47 处扫过），但 TTS worker 是独立 venv 的
python.exe，它内部 import 的第三方库会 shell 调外部程序。

证据：qwen3tts.log 里有 cmd.exe 的中文报错
  'sox' 不是内部或外部命令，也不是可运行的程序

为什么 CREATE_NO_WINDOW 挡不住：它只让 worker 自己不显示窗口，代价是 worker 没有控制台。
worker 再调 os.system(...) 时，Windows 必须新建一个控制台 —— 这个新建的是**显示的**。

【要做的：给 worker 一个隐藏的控制台】
打开 tts2_engines.py 的 _Serve._start_inner，找到 subprocess.Popen(...) 那一行，
改成：

    si = None
    if os.name == 'nt':
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = subprocess.SW_HIDE
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=self._errf,
                         text=True, encoding='utf-8', errors='replace',
                         bufsize=1, env=env, startupinfo=si,
                         creationflags=getattr(subprocess, 'CREATE_NEW_CONSOLE', 0))

要点：
- 把原来的 creationflags=_NO_WIN 换成 CREATE_NEW_CONSOLE（两者语义相反，不能并存）
- 必须同时传 startupinfo，否则新控制台会显示出来
- stdout 仍然是 PIPE，协议通信不受影响，不要动

【验证】
1. pytest tests -q → 1046 passed / 0 failed
2. 请主人实测配音时是否还闪窗，且配音能正常出声

【禁止】
- 不许把 stderr 改成 DEVNULL（会把 worker 报错全吞掉，历史踩过）
- 不许改 worker 的 stdout 协议

【回报格式】
T1 完成，worker 改为隐藏控制台启动，全量 1046 passed，请主人实测
```

---

# T2 · 补命令行阶段日志

```
【上下文】
主人实测：页面进度条在动，命令行一片安静，只有全部结束才蹦一句
  [23:16:42] [DIAG] 剧情留/剪: 目标1200s 实际保留210s(18%) 保留43/剪除0段
原因：几乎所有阶段进度只写进 progress 字典（给前端），不打日志。

【要做的：只在关键节点补，不要刷屏】
打开 movie_narrator.py：

1) 抽样完成后（搜 '台词吸附抽样' 附近），补：
   _log.info('[DIAG] 画面索引开始: %d个抽样点 → %d个关键帧（复用省%d帧）'
             % (len(sample_times), len(_key_frames), _vlm_saved))

2) 逐批推理（搜 'vlm_count += 1'），每 5 批打一次：
   if vlm_count % 5 == 1:
       _log.info('[DIAG] 场景理解 %d/%d 批（已完成%d帧）'
                 % (vlm_count, _est_batches, len(_analyzed)))
   （_est_batches 用 (len(_pending_frames)+batch_size-1)//batch_size 现算，
    算完记得在用之前定义，别引用未定义变量）

3) 逐段配音（在 TTS 循环里），每 10 句打一次：
   _log.info('[DIAG] 配音 %d/%d 句（最近一句 %.1fs）' % (i+1, total, cost))

【硬性要求】
- 不许改任何 progress 字典内容（前端在用）
- 不许在循环里每句/每批都打
- 前缀统一用 '[DIAG] '，与既有风格一致

【验证】
pytest tests -q → 1046 passed / 0 failed

【回报格式】
T2 完成，新增 3 处阶段日志，全量 1046 passed
```

---

# T3 · 收尾两处未提交改动

```
【上下文】
上一轮改了两个文件，全量测试跑到一半被打断，改动还在工作区。

【第一步：看清现状】
  git status --short
  git diff -- webui_server.py tests/test_subprocess_no_console.py

应该且只应该看到：
- webui_server.py：ensure_deps() 的 subprocess.check_call(...) 多了 creationflags=_NO_WIN
- tests/test_subprocess_no_console.py：正则补了 check_call，并加了注释

多于这两处 → 停下回报，不要继续。

【第二步：跑全量】
  pytest tests -q
期望 1046 passed / 12 skipped / 0 failed。
若 failed > 0：立刻停止，报失败测试名 + 报错前 30 行，不许改断言。

【第三步：提交】
  git add webui_server.py tests/test_subprocess_no_console.py
  git commit -m "fix(console): ensure_deps 的 pip install 补 CREATE_NO_WINDOW（测试正则漏了 check_call）"

【回报格式】
T3 完成，commit <hash>，全量 1046 passed / 12 skipped / 0 failed
```

---

# T4 · 发版 v1.4.28

```
【前置】T3 必须已完成。

【第一步：确认状态】
  git log --oneline -1
  git log --oneline origin/main..HEAD | wc -l     （应 ≥ 17）
  grep -n "APP_VERSION" app_version.py            （应为 '1.4.27'）

【第二步：改版本号】
app_version.py 第 9 行：APP_VERSION = '1.4.27' → '1.4.28'
只改这一行，不要动 VERSION_LABEL。

【第三步：收口 changelog】
AI_CHANGELOG.md 两处：
(a) 第四节里所有 "- **2026-11-10 待发版（" 改成 "- **v1.4.28（"，只改前缀，正文不动
(b) 第二节「当前状态」的版本号同步成 v1.4.28

【第四步：提交推送】
  git add app_version.py AI_CHANGELOG.md
  git commit -m "chore(release): v1.4.28"
  git push origin main
若被拒绝（non-fast-forward）：立刻停止回报，绝对不许 --force。

【第五步：打 tag】
  git tag -a v1.4.28 -m "v1.4.28"
  git push origin v1.4.28

【第六步：核实】
  git ls-remote --tags origin          （能看到 refs/tags/v1.4.28）
  git ls-remote origin main            （hash 与本地 git rev-parse HEAD 一致）

【禁止】不许动已有的 v1.4.27 tag；不许改第五节「已拍板不改清单」一个字。

【回报格式】
T4 完成，v1.4.28 已推送，远程 main=<hash> 本地 HEAD=<hash>，tag 已确认
```

---

# T5 · 重新打包桌面 EXE

```
【前置】T4 已完成。
【风险】这条会改动主人桌面上的程序目录，按顺序做，不许跳步。

【第一步：源码必须干净】
  git status --short     （只允许 ?? 未跟踪文件）

【第二步：确认打包环境】
  dir .venv_build\Scripts\python.exe
不存在 → 停下回报「.venv_build 不存在」，不要自己去 pip install。

【第三步：构建】
  .venv_build\Scripts\python.exe -m PyInstaller FrameCut.spec --noconfirm
耗时 5~15 分钟，不要中断。成功后应有 dist\FrameCut\FrameCut.exe

【第四步：自检】
  dist\FrameCut\FrameCut.exe --selftest
失败 → 停下回报完整报错，不许替换主人目录。

【第五步：备份旧版本（关键）】
把 C:\Users\19891\Desktop\FrameCut 重命名为 FrameCut_old。
若 FrameCut_old 已存在，先改名 FrameCut_old_20261110，再执行。
绝对不许删除任何备份目录。

【第六步：复制新版本】
dist\FrameCut 整个文件夹 → C:\Users\19891\Desktop\FrameCut

【第七步：核实】
  findstr /C:"desktop.js?v=" "C:\Users\19891\Desktop\FrameCut\_internal\static\desktop\index.html"
必须含 desktop.js?v=16（或更高）；还是 v=12 说明复制错目录，停下回报。
  dir "C:\Users\19891\Desktop\FrameCut\FrameCut.exe"
日期必须是今天。

【禁止】不许删 FrameCut_old；不许提交 dist/ 与 build/。

【回报格式】
T5 完成，EXE 已更新（时间戳 <日期>），前端 v=16，旧版备份在 FrameCut_old。请主人重启桌面版。
```

---

# T6 · VLM 16K 上下文边界验证

```
【上下文】
今晚把 VLM 上下文从 Ollama 默认 32768 固定成 16384（ai_providers._VLM_NUM_CTX）。
实测只覆盖了 640x360 的 4 帧；720px×4 与 448px×8 没测过。
本任务只测不改代码（除非确认截断）。

【第一步：造图】
用 PIL 造 4 张 720x720、8 张 448x448 的纯色块图，存系统临时目录。不要下载任何东西。

【第二步：720x4】
  import ai_providers as A
  out = A.vlm_chat_multi([四张720图], '请对每张帧分别用JSON描述，帧之间用---分隔。字段：event。只输出JSON和---分隔符。',
                         timeout=300, keep_alive='30m', max_tokens=880)
判定：'---' 出现 3 次（4 段），最后一段以 } 结尾不截断。

【第三步：448x8】
同理 8 张，max_tokens=800，'---' 应出现 7 次。

【第四步：记录】
  读 http://127.0.0.1:11434/api/ps，记 qwen3-vl:8b 的 size 与 context_length
  nvidia-smi --query-gpu=memory.used,memory.total --format=csv,noheader

【第五步：结论】
都完整 → 结论「16K 够用」，不改代码。
有截断 → 把 _VLM_NUM_CTX 改 20480，并确认 webui_server.py 的 vlm_chat 用的是
同一个变量（搜 "'num_ctx': _VLM_NUM_CTX"，两处都必须是变量，不许写死数字），改完重测。

【回报格式】
T6 完成
- 720x4：<耗时>s，<N>段，<完整/截断>
- 448x8：<耗时>s，<N>段，<完整/截断>
- 驻留 <X>GB，ctx=<N>，显存 <used>/<total> MiB
- 结论：16K 够用 / 提到 20480（已改/未改）
```

---

# T7 · 预热与正式任务重复抽样

```
【上下文】
实测日志：
  22:55:44 台词吸附抽样: 100个时间点（预热）
  22:55:50 预热超时(15.0s)，让位给正式任务
  22:55:50 台词吸附抽样: 150个时间点（正式任务重抽一遍）
  22:55:54 VLM断点续跑: 预热让位，已保留0个场景进度
预热那部分成果全部作废。

【第一步：只诊断，不许改代码】
回答四个问题，每个都要给文件路径 + 行号：
Q1 预热与正式任务分别从哪个函数发起 VLM 抽样？
Q2 为什么点数不同（100 vs 150）？是档位不同，还是 interval 依赖了某个预热时还没定下来的值？
Q3 两边读的是同一个 vlm_progress.json 吗？fingerprint 各用什么算的？
Q4 cancel_check 谁传进来的、什么条件返回 True？

参考位置（自己 grep 确认，别只信这里）：
- 搜 'WARMUP'、'预热超时' → 预热主控（大概率 handler.py）
- movie_narrator.py 的 _vlm_sample_timeline，看 3348-3352 的 cancel_check 分支
- 搜 'vlm_progress.json'

【第二步：给结论】
A 参数不同 → 统一参数即可
B 参数同但指纹不同 → 统一指纹即可
C 预热本就不该跑 VLM → 关掉预热里的 VLM 部分
D 分析不出来（如实说，不要编）

【第三步：等我确认再改】
在我说"可以改"之前不许动代码。

【禁止】不许取消 ASR 预热（主人依赖"选片时已准备好"的体感）。

【回报格式】
T7 诊断完成，结论 <A/B/C/D>
Q1~Q4 各附 文件:行号
建议：<一句话>　等待你确认后再改代码
```

---

# T8 · 清理临时文件

```
【要做的】
1. 列出项目根的 _diag_*.py（约 15 个）
2. grep 确认没有产品代码 import 它们
3. 没有引用 → 逐个删（不要用通配符一次删）

【绝对不要删】
TRUETEST_30S.md、PLAN_LIVE_CLIP.md、.dsh_tools/ 整个目录、任何 .md 文件

【回报格式】
T8 完成，删除 <N> 个 _diag_*.py，保留 .dsh_tools/ 与所有 .md
```

---

# T9 · 真机验收（**只能主人做，AI 不许代做**）

| # | 验什么 | 怎么验 | 通过标准 |
|---|---|---|---|
| 9.1 | 配音不再卡死 | 跑一次 20 分钟片 | 逐段配音 4~5 分钟内完成；`indextts2.log` 无 `Errno 22` |
| 9.2 | 配音不闪窗 | 配音全程盯着屏幕 | 0 个 cmd 窗口闪现 |
| 9.3 | 命令行有进度 | 看命令行 | 能看到 `[DIAG] 场景理解 N/M 批`、`[DIAG] 配音 N/M 句` |
| 9.4 | 黑框 | 完整出片一次 | 0 个命令行窗口闪现（设置页短暂出现 1 个不算） |
| 9.5 | VLM 显存 | `nvidia-smi -l 1` | 峰值 8.5~9.5GB，不顶到 11.9GB，进度条不冻住 |
| 9.6 | 剧情稿留存 | 贴稿 → 关窗 → 重开 | 稿子原样还在 |
| 9.7 | 剪辑是否真对上 | 看成片 + 日志 | 声画不系统性错位；`[DIAG] 画面索引: N个时间点` 的 N 应接近关键帧数，不能是 0 |

> 9.7 是「剪辑没成功但配音成功了」的最终判据。N 为 0 或个位数 = 画面索引没建起来，
> 要回查 vlm_enabled / vlm_ping / ai_config.json 的 vlm 段。

---

## 暂缓：直播切片

计划在 `PLAN_LIVE_CLIP.md`。主人 19:22 拍板「先收尾，暂不开工」。
开工前必须拿到他对第 0 节 4 个边界的答复（A/B/C 方案、高光判据、要不要配音、输入形态）。
**不许猜**，缺一个就输出「需拍板项」清单并停下。

---

## 执行顺序

```
T0 → T1 → T2 → T3 → T4 → T5 → T6 → T7 → T8 → 交主人做 T9
```

> T0 与 T1 都改 `tts2_engines.py` 的 worker 生命周期，**同一个 AI 连着做完再验**，分开改会互相覆盖。
> T6 / T7 会占显卡，主人正在出片时不要跑。

---

## 验收对照表

| 轮次 | 它该回什么 | 你核什么 |
|---|---|---|
| T0 | `全量 1046 passed` | 再跑配音，还卡不卡；日志有没有新 `Errno 22` |
| T1 | `worker 改为隐藏控制台启动` | 配音还闪不闪窗；有声音 |
| T2 | `新增 3 处阶段日志` | 命令行能看到进度 |
| T3 | `commit <hash>，1046 passed` | `git log --oneline -1` |
| T4 | `远程 main=<hash> 本地 HEAD=<hash>` | 两个 hash 一样 |
| T5 | `EXE 已更新，前端 v=16` | 桌面 exe 时间戳是今天 |
| T6 | 两种组合段数 + 驻留 GB | 数字 7~9GB |
| T7 | `结论 <A/B/C/D>` + 四个行号 | 它**没有**改代码 |
| T8 | `删除 N 个` | `_diag_*.py` 没了 |

**只要它回报里出现「我发现另一个问题顺手改了」，立刻停下来看 diff。**
