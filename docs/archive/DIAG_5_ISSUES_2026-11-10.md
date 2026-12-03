# 真机 5 个问题诊断（2026-11-10 17:02）

> 依据：`ai_config.json` 实读、Ollama `/api/tags` 实查、`webui_workspace/framecut.log` 真机日志、`webui_output/run-2-20261110-163656` 产物、源码逐行核对。
> 分工：**另一个 AI 写，我审 + 给优化意见，我不动产品代码**。本文只诊断。
> 一句话：**5 个问题里 4 个是同一条链上的，根因是 VLM 模型名没写进配置 → 画面索引为空 → 退化为按位置盲切。**

---

## 因果链（先看这个，能省很多解释）

```
ai_config.json 的 vlm 段缺 "model" 键
   ↓ ai_providers.py:1298 兜底成旧名 'qwen2.5vl:latest'
   ↓ vlm_ping() 拿这个名字去 Ollama /api/tags 查 → 查不到（实际装的是 qwen3-vl:8b）
   ↓ 报「未拉取 qwen2.5vl:latest，请执行 ollama pull ...」
   ↓ 你在应用里点「拉取」→ 拉的是 qwen3-vl:8b，永远补不上那个旧名 → 反复失败（问题③）
   ↓ 画面索引为空 → movie_narrator.py:3039/3475 跳过 VLM 抽样
   ↓ 对齐退化成「纯位置均匀兜底」→ 剧情↔画面对齐失效（问题⑤「没剪辑成功」的底层原因）
```

实测日志（16:36:57）：
```
[A1] VLM 探活失败（Ollama 可达，但未拉取 qwen2.5vl:latest（请执行 ollama pull qwen2.5vl:latest）），
画面索引为空，解说配画面将退化为纯位置均匀兜底。
```
Ollama 实际已装：`qwen3-vl:8b`、`minicpm-v4.5:latest`、`nomic-embed-text:latest`、`qwen3:8b`。

---

## 逐项诊断（按严重度）

### 🔴 P0-1 · VLM 模型名缺失（问题③，也是⑤的根因）

| 项 | 内容 |
|---|---|
| 位置 | `ai_config.json` 的 `vlm` 段 = `{enabled:true, mode:"ollama", base_url:"http://localhost:11434"}` —— **没有 `model`**；`ai_providers.py:1298` `'model': cfg.get('model') or 'qwen2.5vl:latest'` |
| 触发 | 任何启用 VLM 但没显式写 `model` 的配置 |
| 影响 | 探活永远查一个不存在也永远不会去拉的名字；画面索引为空；对齐退化；用户反复点「拉取」也修不好 |
| 根因 | 配置缺字段 + 兜底值停留在 2024 代模型名；且 `vlm_pull_async` 拉取的目标与 `vlm_ping` 检查的名字**不是同一个** |
| 修法（最小） | ① 给 `ai_config.json` 补 `"vlm": {"model": "qwen3-vl:8b"}`；② 把 `ai_providers.py:1298` 的兜底改成与「一键配置/硬件档位」一致的当前默认（`qwen3-vl:8b`，见 `webui_server.py:1895` 中端档）；③ 设置页回显时显示**实际生效的模型名**，不要留空 |
| 回归风险 | 低。但 `tests/test_core.py:305/317/319` 把 `qwen2.5vl:latest` 当断言钉死，改兜底值会红——需同步改测试，并新增「配置缺 model 时给出可见提示」的用例 |

> 补充：你「每次要手动启动 Ollama」是另一回事——`webui_server.py:753` 有自动拉起 Ollama 的逻辑（`CREATE_NO_WINDOW | DETACHED_PROCESS`），但只在检测到未运行时触发。若它没生效，需查 `ollama.exe` 路径探测（`:725`）与启动条件，这是独立子问题，建议一并验。

### 🔴 P0-2 · 命令行窗口不断闪跳（问题④）

| 项 | 内容 |
|---|---|
| 位置 | `ffmpeg_utils.py:80` 的 `subprocess.Popen([exe] + args, ...)` —— **没有 `creationflags`**；`tts2_engines.py:351` 常驻 worker 的 Popen 同样没带 |
| 触发 | 每次 ffmpeg 调用：VLM 抽帧、场景探测、单段剪辑、合成、HDR/分辨率探测。一次出片几十次 → 黑框连续闪 |
| 影响 | 体验极差，且会抢焦点 |
| 根因 | Windows 下 GUI 进程启动控制台子进程默认弹新控制台窗口。项目里**已经有正确写法**：`webui_server.py:753`、`tts2_engines.py:115` 用了 `CREATE_NO_WINDOW`，只是没覆盖到 ffmpeg 主路径 |
| 修法（最小） | 在 `ffmpeg_utils.py` 加 `_NO_WIN = getattr(subprocess, 'CREATE_NO_WINDOW', 0)`，给 `:80` 的 Popen 补 `creationflags=_NO_WIN`；`tts2_engines.py:351` 同样补。Linux/macOS 下该值为 0，无副作用 |
| 回归风险 | 低，但必须真机确认 ffmpeg 输出仍能正确捕获（`stdout/stderr=PIPE` 不变）。有测试覆盖 ffmpeg 调用链，跑全量门禁 |

### 🟠 P1-1 · 选了配音引擎仍提示「没有配置」（问题①）

| 项 | 内容 |
|---|---|
| 位置 | `tts_engines.py:1382` `'⚠ 未安装配音引擎：请在设置页装 Qwen3-TTS 或 IndexTTS2'` —— 由 `local_tts_label()` 在「所有引擎都不可用」时返回；`static/desktop/desktop.js:2112` 的 `ttsStateHint` 展示 |
| 触发 | 配置里 `engine='qwen3tts'` 已选，但 `engine_status()` / `_first_available_engine()` 判定两个新引擎**都未就绪**（资产在 `%LOCALAPPDATA%\FrameCut\tts2\`，端口/venv/权重任一缺失即 False） |
| 影响 | 用户「明明选了却说没配」，且提示文案说的是「安装」，与「选引擎」不是一回事 → 误导 |
| 根因 | **语义混淆**：配置值（已选）≠ 引擎就绪（可调用）。提示把两者混成一句「未配置/未安装」 |
| 修法（最小） | 把提示拆成两句可操作的话：①「已选 Qwen3-TTS，但该引擎未就绪」；② 给出**具体缺什么**（venv / 权重 / worker / 端口）与下一步动作。数据已从 `tts2_engines.engine_status()` 返回（`handler.py:1002`），不需要新增接口 |
| 回归风险 | 低，纯文案 + 前端展示。注意别改 `engine_status()` 的返回形状（有契约测试） |

### 🟠 P1-2 · 稿子不能拖入 txt/docx（问题②）

| 项 | 内容 |
|---|---|
| 位置 | `static/desktop/desktop.js:1691-1700` 全局 `drop` 只认 `['srt','ass','ssa','vtt']`，且要求当前在新建项目页；`npPlot`（`index.html:118`）是纯 textarea |
| 触发 | 拖 `.txt` / `.docx` / `.md` 到窗口 → 静默无反应（连 toast 都没有） |
| 影响 | 只能复制粘贴，长稿易丢；与「重做同一影片 5+ 次」主线直接冲突 |
| 根因 | 拖拽处理只覆盖字幕格式，且**没有 else 分支**给用户反馈 |
| 修法（最小） | 前端读 `.txt/.md` 纯文本直接回填 `npPlot`（用 `FileReader`，无需新增依赖）；`.docx` 若要做，后端已有 `python-docx` 依赖可直接复用（需先确认该依赖在打包清单里）；**至少**先给个 else 提示「仅支持字幕文件，文稿请拖 txt」。注意回填后要触发 `draftScheduleSave()` 与 `updateNewProj()`，否则草稿层不同步 |
| 回归风险 | 低，但别破坏现有字幕拖拽路径（`_loadSrtFile`），有 `test_ui_contract.py` 钉 DOM id |

### 🟠 P1-3 · 音色不稳定「昨天修过又出现」（问题⑤后半，用户最在意）

**结论：不是回归，是修复的适用范围没覆盖你的用法。**

| 项 | 内容 |
|---|---|
| 昨天修了什么 | v1.4.20 `_auto_order()` 改为 `['indextts2','qwen3tts']`（克隆优先）：旧版把 Qwen3 排第一，逐句 VoiceDesign 现场采样发音人，组内基频离散 16.8%~19.3%，听感「一句一个人」；换成 IndexTTS2 固定参考音克隆后 1.4% |
| 你现在的配置 | `tts_local.engine = 'qwen3tts'`（截图下拉第一项「Qwen3-TTS · VoiceDesign」） |
| 关键代码 | `tts_engines.py:982` `if eng_set == 'qwen3tts': order = ['qwen3tts','indextts2']` —— **显式选引擎走直达分支，完全绕过 `_auto_order()`** |
| 结果 | 仍是逐句 VoiceDesign 采样 → 老毛病复现。所以「修过」是真的，但只修了 `auto`，没修「用户显式选 qwen3tts」这条路径 |
| 修法（二选一） | ① **最小**：显式选 `qwen3tts` 时也让首句用 VoiceDesign 造**一条**参考音并缓存，后续句走 IndexTTS2 克隆（复用 `tts2_engines.voice_ref()` 已有缓存键机制）；② 或者 UI 上把「Qwen3-TTS」标注为「实验/单句造音色，整片可能音色不一致」，并默认引导选「自动」。①治本，②治标 |
| 回归风险 | 中。会动 TTS 调用链与缓存键，必须真机跑一段 10+ 句稿子量基频离散率，给 before/after；别只看单测绿 |

### ⚪ 附 · 「成果没剪辑成功，但配音成功了」

真机日志显示这次**只跑到两阶段流程的第一阶段**：
```
16:37:52 TTS开始: 52段
16:57:47 TTS最终完成: 52/52段
```
`webui_output/run-2-20261110-163656` 里有 52 个 `narr*_qwen3.wav` + `cover.jpg`，**没有 `final.mp4`**。这是设计上的「配音已生成，请确认后合成」中间态，**不是剪辑失败**——需要再点一次合成（POST `/api/movie_compose`）才会真剪。

但有个真问题：`cut_plan` 里 `removed: 0 / removed_sec: 0`，而 `coverage: 26.1`（保留 64 段共 313s / 源 1200s）。这是因为 VLM 索引为空时对齐退化，候选段本身就只有 313s，`_decide_keep_beats` 在「目标≈全片」时返回全集——所以 `removed=0` 是真语义，不是没剪。**把 P0-1 修好后画面索引恢复，这段才会真正按剧情选镜头**。

---

## 建议的修复顺序（派给施工方）

1. **P0-1 VLM 模型名** —— 先修，它是 ③⑤ 的根，且改动最小（一个配置 + 一个兜底值 + 回显 + 同步测试）。修完真机跑一次，确认日志里 `[DIAG] VLM均匀抽样` 出现、`scene_descs` 非空。
2. **P0-2 闪窗** —— 独立且零业务风险，改两处 `Popen` 即可，建议单独一个 commit。
3. **P1-1 提示语义** —— 纯文案，独立 commit。
4. **P1-2 文稿拖拽** —— 前端，独立 commit（注意与 T2 草稿层联动）。
5. **P1-3 音色** —— 最后做，风险最高，必须真机量化 before/after，单独 commit。

每项按铁律：独立 commit + `AI_CHANGELOG.md` 条目（含实测依据）+ 全量门禁 0 failed；改前端同步 bump `desktop.js?v` / `desktop.css?v` 且相等；**不 push / tag / bump 版本**（主人权限）。

---

## 现在不用做的事

- 不用重打包 EXE（这些是源码态/配置态问题，先用源码态验）。
- 不用点「拉取模型」——`qwen3-vl:8b` **已经在 Ollama 里了**，问题是配置没写它。
- 不用重跑整片配音（52 段已生成，`tts_state.json` 里 `cut_plan`/`scene_alignment` 都在，修完 VLM 后可直接从合成阶段继续，省 20 分钟）。

---

## 审方备注

本诊断未修改任何产品代码，只新增本文（转发用，建议保持 untracked）。
施工方改完后告诉我「停笔」，我按分工协议复跑终审（非空转探针 + 全量门禁 + 真机日志核对）。
