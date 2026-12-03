# FrameCut（一帧成片）交接文档 — 面向 GLM 5.3 Flash

> 生成时间：2026-11-12 23:10
> 交接版本：**v1.4.72 已提交发布**（commit `78cee87`），**v1.4.73 改动已完成待提交**
> 项目路径：`C:\Users\19891\Desktop\FrameCut-dev`
> 接手后第一件事：按「第二部分·快速上手清单」跑一遍测试，确认环境可用。

---

## 第一部分：项目全景

### 1.1 一句话定位

**本地运行的 AI 影视解说 / 直播切片 / 短视频剪辑工具**。Windows 桌面端（PyInstaller 打包 EXE），全程本地推理（Ollama + 本地 Whisper + 本地 TTS + ffmpeg），不花 API 费用、素材不上传、断网可用。

### 1.2 三条产品线

| 产品线 | 入口 | 说明 | 状态 |
|---|---|---|---|
| **影视解说（主线）** | 桌面版剧情输入 → 两阶段流水线 | 上传影片 + 剧情 → AI 写解说稿 → 本地 TTS 逐句配音 → 按台词剪画面 → 烧字幕 → 出片 | 成熟，持续打磨 UX |
| **直播切片** | 桌面版直播切片页 | 上传直播录像（+B站弹幕XML）→ 自动找高光 → 出竖屏候选片段 → **精剪时间轴工作台**（拖拽/分割/合并/逐段音量/撤销栈）→ 导出 | 成熟（v1.4.61~64 重建） |
| **短视频工具** | 桌面版各工具页 | 强卡点、素材库、B站下载、自动封面 | 稳定，非主线 |

**产品主线 = 桌面版**（`static/desktop/`）。**网页版已冻结**（`static/app.js`，只修 bug 不改功能）。

### 1.3 运行环境（硬事实，勿猜）

- **硬件**：16GB RAM + **RTX 3060 12GB**（所有 AI 模型推理都吃这张卡，显存是核心约束）
- **系统**：Windows，开发用系统 Python（`C:\Users\19891\AppData\Local\Programs\Python\Python313\python.exe`；PATH 里的 `python` 是 WorkBuddy 自带解释器，**没有 numpy，别用**）
- **打包 venv**：`.venv_build/`（Python 3.11，PyInstaller 打包用）
- **Ollama**：常开，端口 11434，已装 `qwen3-vl:8b` / `minicpm-v4.5`
- **端口约定**：`8765` = 主人的实例（**别占**）；`8899` = 验证实例（改代码后另起这个验证）
- **ffmpeg**：不在 PATH，代码里用 `ffmpeg_utils.ffmpeg_exe()` 取路径
- **TTS 资产**：在 `%LOCALAPPDATA%\FrameCut\tts2\`，不在工作区沙箱内
- **模型目录**：`models/`（Whisper 等，打包时排除，用户数据目录）

### 1.4 仓库结构（关键文件）

```
FrameCut-dev/
├── app_version.py          # 版本号单一事实来源（APP_VERSION）
├── webui_server.py         # HTTP 服务入口 + 存储管理（5481 行）
├── handler.py              # 所有 API 端点实现
├── workflows.py            # 业务编排（dispatch_movie_tts / dispatch_movie_compose / 直播切片）
├── movie_narrator.py       # 解说引擎核心：写稿/画面理解/语义对齐/精剪（5436 行，最大文件）
├── live_clip.py            # 直播切片：信号计算/高光检测/时间轴导出（1451 行）
├── ai_providers.py         # AI 供应商抽象：Ollama/DeepSeek/VLM/ASR 模型选择（1890 行）
├── tts_engines.py          # TTS 引擎：IndexTTS2(主力)/Qwen3-TTS/edge-tts/sherpa-onnx
├── tts2_engines.py         # TTS worker 进程管理 + 显存治理
├── video_render.py         # ffmpeg 合成/混音/烧字幕/裁剪
├── desktop.py              # pywebview 桌面窗口 + 原生对话框桥
├── font_setup.py           # 中文字体探测（v1.4.70 从 webui_server 拆出）
├── ffmpeg_utils.py         # ffmpeg 封装（禁闪窗 startupinfo）
├── cache_utils.py          # 缓存管理
├── analyze_pipeline.py / beat_analysis.py / render_pipeline.py / bili_downloader.py
├── chattts_worker.py / cosyvoice_worker.py / indextts2_worker.py / qwen3tts_worker.py
├── static/desktop/         # ★ 产品主线前端：index.html + desktop.js + desktop.css
├── static/                 # 网页版（已冻结）
├── tests/                  # 148 个测试文件，全量约 140 秒
├── .github/workflows/      # ci.yml（3.9/3.11 双 matrix pytest+flake8）、release.yml（tag→打包→Release）
├── FrameCut.spec           # PyInstaller 打包配置
├── AI_CHANGELOG.md         # ★ 每个 AI 每轮必读必更新（更新清单+已拍板决策+已知坑）
├── CLAUDE.md               # AI 工作守则（铁律，与本文档互补）
├── README.md               # 用户视角的功能说明（版本号滞后，以 app_version.py 为准）
└── HANDOVER_GLM53_2026-11-12.md   # 本文档
```

> 工作区里有一批**未跟踪的过程文档**（`DIAG_*.md`、`REVIEW*.md`、`TASKS_FOR_*.md`、`.dsh_tools/` 测试脚手架等），是前几轮 AI 的诊断/交接产物，**不进仓库、不要提交**，可当参考但以本文档为准。

### 1.5 测试基线（当前）

- `pytest tests -q`：**全绿、0 失败**，约 140 秒（退出码可能因宿主 safe-delete 守卫报 EPERM，看日志里的百分比与 FAILED 数为准）
- flake8 `--select=F` 全仓 0 错；`node --check static/desktop/desktop.js` 0 错
- 前端缓存戳当前：`desktop.js?v=51` / `desktop.css?v=51`（两者必须相等，有测试钉住）

---

## 第二部分：快速上手清单（新 AI 第一天必做）

按顺序执行，每一步确认通过再往下：

1. **读文档**（按优先级）：
   - `AI_CHANGELOG.md` —— 更新清单、已拍板决策、已知坑（**必读必更新**）
   - `CLAUDE.md` —— 工作守则铁律
   - 本文档 —— 全景与当前状态

2. **跑全量测试**，确认基线：
   ```bash
   cd C:\Users\19891\Desktop\FrameCut-dev
   .venv_build\Scripts\python.exe -m pytest tests -q
   ```
   应全绿（约 140 秒）。若红，先查是不是环境问题（见「已知坑」第 7 条），不要急着改测试。

3. **静态检查**：
   ```bash
   .venv_build\Scripts\python.exe -m flake8 --select=F -j 1 webui_server.py tests/
   node --check static/desktop/desktop.js
   ```

4. **起验证实例**（8899，别占 8765）：
   ```bash
   .venv_build\Scripts\python.exe -X utf8 webui_server.py   # PORT=8899
   ```
   浏览器开 `http://127.0.0.1:8899/static/desktop/index.html` 确认界面可用。

5. **理解核心链路**（改代码前必须读）：
   - `workflows.py`：`dispatch_movie_tts`（阶段1）、`dispatch_movie_compose`（阶段2）、直播切片两个端点
   - `movie_narrator.py`：`_algo_align_beats_to_scenes`（语义对齐 DP）、`_sanitize_alignment`、`_pick_quote_span`（引用台词让位）
   - `handler.py`：所有 `/api/*` 端点
   - `static/desktop/desktop.js`：前端主逻辑（约 2600 行，`pollRun` 是唯一的进度轮询入口）

---

## 第三部分：开发铁律（违反即事故，逐条遵守）

### 3.1 Git 铁律（最高优先级）

1. **绝对禁止**：`git stash` / `git checkout <ref>` / `git reset` / `git rebase`
   —— 主人的 .git 目录**因此损坏过两次**。需要回退用「新建 commit 修复」，不要动历史。
2. **每个任务/功能独立 commit**，commit message 带 `(vX.YZ)` 版本号。
3. **严禁提交**视频、配音 wav、字幕 srt、其他中间产物（gitignore 已挡，提交前 `git status` 自查）。
4. 发版流程：改 `app_version.py` → commit → 打 `vX.YZ` 附注标签 → push → 等 CI release.yml 出 Release 资产。**打 tag 和出 Release 等主人开口再做，不要自作主张发版。**

### 3.2 代码约定

1. **版本号**：`app_version.py` 的 `APP_VERSION` 是唯一事实来源。
2. **前端缓存戳**：改 `desktop.js` 或 `desktop.css` 必须同步 bump `index.html` 里的 `?v=N`，**js 和 css 版本号必须相等**（测试钉死）。
3. **AI_CHANGELOG.md**：每轮做完（哪怕只改一行），在「四、更新清单」**顶部**追加：`- 日期 v版本 (commit) 一句话改动；踩了什么坑`，随代码一起 commit。
4. **守卫式 DOM 访问**：前端所有 `$('id')` 必须 `const el = $('x'); if(el) {...}` 守卫，裸取不存在的 id 会让后续脚本静默死亡。
5. **最小变更优先**：不新增依赖、不做无关重构、不做大范围格式化。用户原话：**「不要做更多的功能我要我的功能更好用」** —— 主线是**打磨现有功能 UX/可用性**，不是堆新功能。
6. **降级必须可见**：后端把降级写进 `PROGRESS[run].warnings / notices`，前端必须经 `uiProgressHints(p)`（由 `pollRun` 统一调用）渲染出来。判断降级是否可见要沿「后端字段 → 前端读没读」整条链验证，不要只看日志。
7. **测试**：新增功能必须有测试；改后端逻辑必须同步更新相关测试；**不要写死版本号/时间戳这类「每版必变」的断言**（锁不变量，不锁具体值，否则每发版必红）。
8. **可测性写法**：前端纯逻辑（合并/排序等）写成纯函数，用 `tests/` 里的 node 抠块 harness 真跑（见 `tests/test_precise_timeline_ops.py` 的写法）。

### 3.3 证据说话

- 任何改动必须实测验证：`node --check` + 8899 验证实例 + 截图/断言，不接受「看着对」。
- UI 验证可用无头 Edge + CDP：`.dsh_tools/` 里有现成的脚本（`lcp_ui_test.js`、`export_review_ui_test.js` 等），可照抄模式。
- 性能改动必须**先测再改 + 等价性验证**（新旧实现同管道跑、逐信号比 max|Δ|），见 v1.4.71 帧分析的方法论。

---

## 第四部分：核心业务逻辑速查

### 4.1 影视解说两阶段流水线

```
阶段1 dispatch_movie_tts：
  上传视频 → 画面理解抽帧（四档：speed 20s / balanced 12s / quality 8s / ultra 5s）
           → AI 写解说稿（开场钩子/因果推进/结尾升华，一次成稿）
           → TTS 逐句配音（IndexTTS2 固定参考音克隆，整片同一把嗓子）
  产物：narr.srt、tts_state.json（含 scene_alignment）、各段配音 wav
  → TTS 完成后自动合成预览（「预览即成片」）

阶段2 dispatch_movie_compose：
  读 tts_state.json → 按解说稿剪画面（配音念完再切，每句 0.5s 气口可调）
           → 混音 → 烧字幕 → final.mp4
  产物：final.mp4、cut_plan.json
```

**关键能力**（均已实现，改动时勿破坏）：
- **剧情驱动剪辑**：只有「具象句」参与语义匹配，抽象句不干扰；画面理解档位决定「无台词精彩镜头」是否被保留。
- **语义对齐 DP**：`_algo_align_beats_to_scenes` 动态规划，单调约束（倒流/超跳给 -inf）、信息量惩罚、无约束兜底回退均匀分配。
- **引用台词让位**：`_pick_quote_span` 字面（SequenceMatcher）→ 语义（LLM 打分）两级匹配；引用句不念稿，直接切原片台词+原声+台词字幕。
- **留白标记**：稿中写「（留白）」的句不配音不出字幕，原声全量。
- **手动时间轴**：PR 式编辑器（拖拽/入出点/删除/B-roll/音量/撤销重做）。

### 4.2 直播切片

```
上传直播录像（+可选 B站弹幕 XML）
  → _compute_signals：四路融合信号
      ① 音量峰值  ② 画面运动  ③ 台词（本地 Whisper，多语言模型）  ④ 弹幕热度（W_DANMAKU=0.4，缺席匀权）
  → detect_points：局部极大 + 动态门槛 + 贪心去重 → 高能点
  → 候选片段（默认 5 条 × 60s）→ 试看
  → 精剪时间轴工作台（#lcPrecise）：
      左 9:16 预览 / 右高能注释列表 / 下序列时间轴+热度曲线 / 片段设置面板
      拖两端改起止、拖拽换序、分割、删除、撤销栈 40 步、每段音量 0~200%
      快捷键：M 合并下一段、整理按钮按时间重排、全部音量滑条+套用
      localStorage 按 run_dir 存档
  → export：逐段渲染（各段 -af volume=X）→ concat -c copy（失败回退重编码）→ 报告
```

**已知陷阱**：
- 弹幕 XML 直传会超 `/api/live_clip` 的 64KB 上限，已提到 8MB。
- **稀疏计数不能直接用 `pct_rank`**：弹幕曲线 95% 窗口为 0，并列零窗会被错开分位次（片尾零窗反成最高分）。已用 `pct_rank(x, ties=True)`（并列取平均名次），默认 False 保证旧三路不变。
- **上传预热(WARMUP)与正式分析抢 Whisper 单例模型**：`NARRATE_WARMUP=0` 可关预热；正式修复方向是给 warmup 与分析的 transcribe 加互斥锁/串行化（**未修，见待办**）。
- 台词模型：默认 `distil-large-v3` 是**英文专用**，中文会幻觉成英文 → 已加 `whisper_is_en_only / whisper_ml_fallback` 自动切多语言模型 + 前端弹窗提示（v1.4.65）。
- 台词缓存指纹含「模型+语言+清洗版本」（`_ASR_CACHE_VER=2`），换模型自动作废。

### 4.3 前端结构（desktop.js）

- 原生 JS 无框架。进度轮询**唯一入口是 `pollRun(runid,{onTick,onDone,onError,...})`**（setTimeout 链不重叠），所有 7 条流水线都走它；`uiProgressHints(p)` 只在这里调用。**不要再加新的 `setInterval + fetch(/api/progress)`。**
- 降级提示坞 `#warnDock`（左下，出现即展开可收起）；提示卡 `#fcNotice`（右下角常驻，非 toast）。
- 直播切片工作台在 `body.lcp-on` 时提示坞要抬到 bottom:212 避免遮挡时间轴。
- 草稿持久化 localStorage：`framecut_desktop_draft_v1`、`framecut_desktop_adv_v1`、`framecut_desktop_last_video_v1`、`framecut_desktop_last_srt_v1`。

### 4.4 存储与配置

- **存储保留策略**（v1.4.68）：默认关闭；「保留 N 天」∪「最多 M 个」取并集；**24 小时内一律不动**；只碰 `run_residual/asr_temp/music_temp/upload_leftover/analysis_cache`；**有历史记录的成片永不自动删**；每个路径过 `_storage_resolve_deletable` 白名单+越界检查。
- **配置通道坑**：`_get_ai_config` 是白名单，新增配置项（如 storage、whisper.model）必须同步加进白名单，否则存进去了界面读不到。
- **JSON 接口 Cache-Control 用 `no-store`**：`no-cache` 无 ETag 时浏览器启发式复用，表现为「改了配置显示旧值」。

---

## 第五部分：当前状态（交接时点）

### 5.1 版本状态

- **已提交发布**：v1.4.72（`78cee87`，精剪时间轴整理三件套：合并下一段 / 按时间重排 / 全部音量），已 push、CI 绿、Release 资产在。
- **已完成、未提交（v1.4.73）**：**导出前确认弹窗重做** ——
  - 弹窗藏掉「假进度条」（确认框不是进度框，避免误以为已导完），每次打开复原；
  - 弹窗内展示段数、成片时长、最长/最短段、音量范围、告警清单；
  - 按钮改为「确认导出 / 返回」；
  - 缓存戳升至 `v51`；补了 66 行测试（`tests/test_precise_timeline_ops.py`）。
  - **改动文件**：`app_version.py`、`static/desktop/desktop.js`、`static/desktop/desktop.css`、`static/desktop/index.html`、`tests/test_precise_timeline_ops.py`。
  - **验证状态**：全量回归全绿、无头 Edge UI 冒烟通过（弹窗无进度条、结构正确）。
  - **接手工嘱**：确认无误后提交即可（版本号、缓存戳、测试都已就位）。

### 5.2 近期版本主线（v1.4.59 → v1.4.72，均已提交，勿回退）

| 版本 | commit | 内容 |
|---|---|---|
| v1.4.59~60 | e4c4928 / 11e5c1c | 草稿恢复+历史体验修复；换封面指定时刻重抽帧 |
| v1.4.61 | bffde82 | 弹幕热度信号（第四路融合）+ 候选台词明细 |
| v1.4.62 | 53d7305 | 画幅水平焦点（crop）+ 解说译名守卫；已发 Release 并替换桌面副本 |
| v1.4.63~64 | 0c0586d / 392118f | 切片中文标题命名；**精剪时间轴工作台** + ASR 多语言模型纠偏 |
| v1.4.65 | 23905c2 | 台词模型「只认英文」弹窗提示；修设置页模型不落盘等 3 个真 bug |
| v1.4.66 | 1d88c6d | 修 8 红回归（`_line_weight` 噪音判定 + 陈旧版本断言） |
| v1.4.67 | c77d251 | **P0**：桌面版 warnings 从未渲染 → 降级提示坞 + 补齐静默降级 |
| v1.4.68 | 9a41651 | **P0**：输出目录保留策略 + 一键清理（成片永不自动删） |
| v1.4.69 | 61f7c5a | 进度轮询收敛 `pollRun` 单点（7 流水线统一） |
| v1.4.70 | 9d27ba9 | webui_server 拆出 font_setup.py（拆分模式见日志） |
| v1.4.71 | 37d6fc2 | 帧分析提速 2.6 倍（np.bincount + 灰度合并，等价性验证） |
| v1.4.72 | 78cee87 | 精剪时间轴整理：合并/重排/全部音量 |

完整踩坑记录在 `AI_CHANGELOG.md` 和 `.workbuddy/memory/2026-11-*.md` 日志里。

### 5.3 待办与已知遗留（按优先级）

**P0（真问题，未修）**
1. **上传预热与正式分析抢 Whisper 单例模型**：`handler.py` 上传完成即 `_warmup_start` 后台跑 ASR 写共享缓存，与正式 `asr_segments` 共用 `_WHISPER_MODELS` 单例；faster-whisper 非线程安全 → 死锁/串行（实测卡 5+ 分钟）。`NARRATE_WARMUP=0` 可绕。**修复方向**：warmup 与分析的 transcribe 加互斥锁/串行化，或分析前取消同视频预热。
2. **Ollama 反复加载模型**：`_ollama_native_chat` 每次调用前无条件 `free_vram_for_llm`，llama-server 反复重启（43 个 console 事件）。涉及显存治理、风险高，需单独一轮。
3. **画幅白名单漏 `hd`**：`workflows.dispatch_live_clip_export` 的画幅白名单仍为 `('orig','crop','blur')`，v1.4.56 新增的 `hd` 会被静默改成 `blur`——前端能选横屏 16:9 但实际输出竖屏虚化版。小修复，加进白名单即可。

**P1（UX 打磨，用户主线）**
4. 同一影片反复重做 5+ 次、每次 30+ 字段的重复参数调试：继续沿「减少重复输入 / 智能默认 / 一键恢复最近参数」方向做。
5. TTS 拟真度与情感表现不足、偶发调用失败：UI 尚未暴露模型下载/配置入口，可考虑补齐。

**P2（勿动）**
6. 主人的毕业设计（万山区幼儿园 5 层框架结构计算书）在另一对话，**与本项目无关，勿动本项目代码去处理**。

---

## 第六部分：方法论沉淀（前几轮验证有效的打法，照抄即可）

1. **先测再改**：性能/算法改动先量化（剖析耗时、比对信号 max|Δ|），再动手；用等价性验证代替「看输出差不多」。
2. **回归红灯先分类**：是自己的回归（改了逻辑没同步测试）还是陈旧断言（写死了每版必变的值）。陈旧断言一律改成锁不变量。
3. **降级可见性沿整链验证**：后端写字段 ≠ 前端读到。要沿「后端字段 → 前端读取点」走一遍，同名字段在 web/desktop 两套 UI 很容易只接了一半。
4. **拆分大文件的模式**（v1.4.70）：新模块 `_host()` 晚绑定 + `_cfg(name, default)`（宿主有就取宿主，没有用模块默认）；宿主保留常量并 re-export 符号，保证 `S.X` 与 monkeypatch 仍有效。**拆分有 catch-all 探测的函数后必须真机验正向用例**（不能只看测试绿，v1.4.70 曾因漏 import 被 `except: return False` 吞掉）。
5. **UI 冒烟用无头 Edge + CDP**：`.dsh_tools/` 有现成脚本（`--headless=new --remote-debugging-port=9444` + `Runtime.evaluate`），注意锁定目标页面端口（Edge profile 会恢复旧 8765 标签页，选错页面会读到旧服务数据）。
6. **安装类命令别静默+管道**：pip 用 `-i https://pypi.tuna.tsinghua.edu.cn/simple --progress-bar off`，别 `| tail` 把输出全缓冲。

---

## 附录：关键命令速查

```bash
cd C:\Users\19891\Desktop\FrameCut-dev

# 全量回归（约 140 秒，应全绿）
.venv_build\Scripts\python.exe -m pytest tests -q

# 静态检查
.venv_build\Scripts\python.exe -m flake8 --select=F -j 1 webui_server.py tests/
node --check static/desktop/desktop.js

# 起验证实例（8899）
PORT=8899 .venv_build\Scripts\python.exe -X utf8 webui_server.py

# 打包 EXE
.venv_build\Scripts\python.exe -m PyInstaller FrameCut.spec --noconfirm

# 冒烟自检
dist\FrameCut\FrameCut.exe --selftest
```

**最后叮嘱**：这个用户节奏快、反馈直接，期望**执行优于解释、最小变更、证据说话**。每轮聚焦一项任务，做完提交 + 更新 `AI_CHANGELOG.md`，不要一次开多个无关改动。
