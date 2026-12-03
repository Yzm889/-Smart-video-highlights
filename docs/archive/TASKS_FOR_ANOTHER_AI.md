# FrameCut（一帧成片）交接文档 — 给接手 AI

> 最后更新：2026-11-10 01:45（独立复核后订正，旧版有三处过时说法已撤销，见 §五）
> 项目路径：`C:\Users\19891\Desktop\FrameCut-dev`
> 定位：本地 AI 影视剧情解说 / 剪辑工具，Windows 桌面端，http://127.0.0.1:8765

---

## 一、项目现状（最新，已独立复核）

| 项 | 状态 |
|---|---|
| git HEAD | `v1.4.27` 发版（chore(release)），见下方提交链 |
| 提交链（新→旧） | `8fba58c` 文档订正（288s 标签）→ `bff70f6` 设置页配音四处断链 + 参数记忆 → `3d9edc8` 跳跃上限随句数缩放 → `3585294` 语义对齐重构（单调约束） |
| 版本 | **v1.4.27 已发版**：`app_version.py:9 = 1.4.27` 未改动（该号早前 bump 过但从未发版，故本次不跳号）、changelog 三条转正、tag `v1.4.27` 已推送 |
| 全量门禁 | **925 passed / 12 skipped / 0 failed**（基线曾是 2 failed） |
| 核心链路 | VLM 抽帧描述（qwen3-vl:8b）→ 剧情理解 → DP 语义对齐 → 精剪（真剪画面）→ 本地 TTS → ffmpeg 合成（混音 + 烧字幕 + 配乐） |
| 最近回归 | run-3「惩罚者」前 20 分钟：52 句 / 52 段配音全成功、对齐层 **0 倒流**、最大相邻落差 25.7s；成片 `final.mp4` 5:24.10 / 1280×720 / 25fps / 58MB、0 error |

**已解决、勿重复改的关键问题**：
- **画面倒流**（后句解说被匹配到前段画面）→ `3585294` 修：五类句型闸门（只有「具象句」参与语义匹配）+ 描述信息量惩罚 + DP 强制单调约束（倒流/超跳给 -inf）+ 无约束 DP 全链兜底。
- **跳跃上限误用绝对秒数** → `3d9edc8` 修：`NAR_MAX_JUMP_SECONDS=20.0` 在「句数少」的片子上会把语义正确的远处场景变成不可达。现改为单一入口 `_effective_jump_cap(scenes, n_beats, max_jump_seconds) = max(base, vdur/n)`（`movie_narrator.py:1716`，`_JUMP_CAP_RATIO=1.0`），**只抬不降**。真机 run-3 是 52 句 / 899.9s → 17.3 < 20，生效上限仍是 20.00s，零影响。
- **设置页配音四处断链** → `bff70f6` 修：引擎白名单漏 `qwen3tts`/`indextts2`（选了保存被静默丢弃）、`instruct` 音色描述全链断裂、文案与代码相反（写「优先 Qwen3」实际是 IndexTTS2 优先）、删除无调用者的死代码；顺带补 `npTier`/`npCut`/`npBgm` 三个控件的参数记忆。

**关键代码位置**：`movie_narrator.py` — `_classify_sentences`(L1634)、`_effective_jump_cap`(L1716)、`_algo_align_beats_to_scenes`(L1759)、`_sanitize_alignment`、`_allocate_script_spans`；`handler.py:1182-1209` 配音配置白名单；`tts_engines.py:411` `_auto_order()`、:95/1105/1117 `instruct` 消费点。

## 二、环境要点（Windows）

1. **必须用系统 Python 启动服务/跑测试**：
   `C:\Users\19891\AppData\Local\Programs\Python\Python313\python.exe webui_server.py`
   ⚠️ PATH 里的 `python` 是 WorkBuddy 自带解释器，**没有 numpy**，启动直接报错。
2. Ollama 常开（11434），模型 `qwen3-vl:8b` 已装；`ai_config.json`（gitignored）里 VLM 已启用。
3. ffmpeg 不在 PATH，用 `ffmpeg_utils.ffmpeg_exe()` 取路径（imageio_ffmpeg 自带二进制）。
4. 回归脚本（根目录，untracked）：`run_test_submit.py`（提交任务）、`poll_run.py <runid>`（轮询）、`check_monotonic.py <run_dir>`（单调性检查）、`run_compose_auto.py`。
5. 产物在 `webui_output/run-*/`，含 `final.mp4`、`tts_state.json`（内含 `scene_alignment`）、`scene_descs.json`、`narr.srt`/`narr.ass`。
6. **TTS 资产在 `%LOCALAPPDATA%\FrameCut\tts2\`，不在工作区沙箱内**。受限 token 起的服务写不进去（报 `Permission denied: indextts2.log`），这是沙箱限制不是产品缺陷；主人自己的 8765 实例不受限。要验 instruct→音色链路，用模块级验证：`tts_local_cfg() → voice_ref()` 对不同描述应返回不同缓存键。
7. 可用 8899 端口起**源码态验证实例**做真机 POST→GET 往返，避免占用主人的 8765。

## 三、硬约束（违反会导致事故）

- ⛔ **禁止** `git stash` / `git checkout <ref>` / `git reset` / `git rebase`（.git 目录两次损坏的教训）。要比对历史版本，用 `git show <ref>:<file>` 导出成独立模块跑 A/B。
- ℹ️ 每个任务/功能**独立 git commit**；前端改动同步 bump 缓存版本（`app.js?v=XX` / `style.css?v=XX`，桌面版是 `desktop.js?v=13` / `desktop.css?v=13`，两者版本号必须相等）。
- ⛔ **严禁提交视频、配音 wav、其他中间产物**。
- 🎯 用户当前诉求：**打磨现有功能 UX/可用性 > 新增功能**（原话："不要做更多的功能我要我的功能更好用"）。拒绝无关重构、拒绝新增依赖。
- 📝 **每个任务必须写 `AI_CHANGELOG.md` 条目**（项目铁律），并附实测依据；changelog 里数字要与实测一致。
- 🔬 结论风格：按严重度排序的问题清单（文件/位置、触发条件、影响、根因、修复方案、回归风险），附实际测试运行作归因依据，必要时给 before/after。
- 🧹 压缩/清理文件操作：先扫描出清单经用户确认再动手；不递归删桌面/下载/文档等个人目录。
- ✅ **验证探针本身必须先证明非空转**：这次复核踩过三次——锚点间距算错（288 实为 300，且 DP 约束的是 `start[j]-end[k]` = 间距 − 场景时长 = 288s）、倒流递推写错、拿纯 DP 输出去比经过 LLM 对齐 + sanitize 的成品 `scene_alignment`（苹果比橘子）。

## 四、待办任务清单（按优先级）

### ✅ 已决策（2026-11-10，勿再重提）
- **发版**：主人拍板发 **v1.4.27**（不跳号）。远程最新 tag 原为 `v1.4.26`，而 `APP_VERSION` 早已是 `1.4.27` 却从未发版 → 本次**不动版本号**，`APP_VERSION` 与 tag 保持一致的约定被满足。changelog 三条「待发版」转正、`chore(release)` 独立 commit、push + 打 `v1.4.27` tag。
- **TTS 在线补装**：主人拍板 **不立项**。全仓 grep 确认后端**没有** Qwen3-TTS / IndexTTS2 的安装器（现有安装 API 只认旧 sherpa 模型），要做得先有 tts2 资产 manifest（URL/校验和/体积）再新增 `/api/tts2/install`；属新增功能，与「不要做更多的功能」相悖。**不要凭空发明这套协议**；`bff70f6` 已把「由安装脚本部署」这句假话改成实话，功能层无缺口。除非主人重新开口，别把这个当待办。

### ⚪ 真问题（未被本轮修复，可承接）
- **「引用台词让位」的语义分支在云端 / 仅装 VLM 的机器上静默不可用**（Lead 已实测证明，**属真缺陷不是「效果差」**）：`movie_narrator.py:5464 _pick_quote_span` 的字面档是纯规则（置 `_local_model_available=False` 后仍返回 `'literal'`），但语义档入口 `:5495 if not _local_model_available(): return None` 用「本地文字模型」把门 → 配了云端 key、只装了 VLM 的用户**连入口都进不去**。探针 `.dsh_tools/probe_quote_gate.py` 实测：判据为 False 时 `_score_block` 调用 **0 次**、直接返回 `None`。**本机即命中**：`local_llm_cfg()['enabled']=False`（`ai_providers.py:851` 默认 False）而 `vlm_enabled()=True`；`run-3` 的 `quote_slots = {}` 空。
  **矛盾点（修复立足处）**：`movie_narrator.py:1490 _llm_text` 本身有兜底——`:1494` 试本地文字模型，失败则 `:1502 return _llm_call(_w.vlm_text, ...)` 回退视觉模型文字通道；而 `_score_block`（`:5445`）用的正是 `_llm_text`。**即只有 VLM 的机器上 `_llm_text` 本可工作，却被 `:5495` 更窄的判据提前拦掉。** 修法很小（判据与 `_llm_text` 的能力对齐），**但必须量化**去掉前置闸后「52 句 × 最多 8 块 × 120s 超时」的最坏耗时——这是主要回归风险。详见 `NEXT_TASKS_PROMPTS.md` 的 T6。
- **`tts_log.json` 的 `summary.failed` 统计口径错位**：`movie_narrator.py:6202` 统计的是「最终仍缺失」数 = `len(narr) - len(results) - skipped`，而 `failed_segments`（`:6206`）是首轮失败明细。结果 `failed=0` 会掩盖首段 `all_engines_failed`（实测 3273ms 失败 → 重试 8004ms 成功）那次冷启动。**建议**：把首轮失败数单独暴露，别改现有字段语义（旧调用方兼容）。
- **两个常驻 worker 同时加载可能占满 12GB 显存**：正常 `auto` 只启动一个，仅异常降级路径有风险，可加 worker 互斥。

### ⚪ UX 打磨（用户主线）
同一影片反复重做 5+ 次、每次 30+ 字段。`bff70f6` 已补 `npTier`/`npCut`/`npBgm` 参数记忆（`ADV_CHECKS` 用 `.checked` 而非 `.value`），继续沿「减少重复输入 / 默认值合理」方向做，不要新增功能。

### 🟠 P2（非本项目）
毕业设计（万山区幼儿园教学楼 5 层框架结构计算书）另开对话，**勿动本项目代码**。磁盘清理已按主人勾选执行（删 72 项 / 释放 372.1 MB），未勾选的 `src.*` 副本原样保留，**不要再自作主张删**。

## 五、旧版交接文档的过时说法（已撤销，勿再据此排期）

1. ~~「TTS 走 edge-tts + sherpa-onnx 两条路线，UI 没有模型下载/配置入口」~~ → **过时**。引擎早已换代为 `IndexTTS2 + Qwen3-TTS`（v1.4.20「克隆优先」，`_auto_order()` 见 `tts_engines.py:411`）；旧版把 Qwen3 排第一导致逐句 VoiceDesign 现场采样发音人，实测组内基频离差 16.8%~19.3%，听感「一句一个人」；换 IndexTTS2 固定参考音克隆后 1.4%。设置页断链已由 `bff70f6` 修复。
2. ~~「把剧情↔片段映射接到剪辑执行层，做真正的画面剪切」~~ → **实测证伪**。精剪本来就在剪画面：run-3 的 64 个片段起止如 `[9.976,14.207] [62.4,68.554] … [894.11,899.88]`，段时长和 313.3s / 源 1200s / 成片 324.1s。`cut_plan.removed=0` 是真语义：`_decide_keep_beats` 在「目标时长≈全片」时返回全集，而候选段本身只有 313s。**不是「只烧字幕」**。
3. ~~「偶发 TTS 调用失败，需排查」~~ → 现象存在但根因不同，见 §四「真问题」。
4. ~~「剧情输入框旁接 DeepSeek 一键查询」~~ → **已存在**：`id="narDsBtn"` / `id="movieDsBtn"` / `fetchDeepSeekPlot`，且 `tests/test_ui_contract.py:111` 有 UI 契约断言钉死。别重复做。

## 六、回归验证 SOP

改完任何对齐/分配/合成逻辑后：
1. 起服务：`"<系统Python313>" webui_server.py`（可用 8899 另起实例）
2. `"<系统Python313>" run_test_submit.py` → 拿 RUNID
3. `"<系统Python313>" poll_run.py <RUNID>` 等到「配音已生成，请确认后合成」
4. 检查 `tts_state.json` 的 `scene_alignment`：句数齐、**0 倒流**（`check_monotonic.py`）
5. POST `/api/movie_compose {'run_dir': run_dir}` → 轮询到 `final.mp4`，确认 0 error
6. 全量门禁：期望 **925 passed / 12 skipped / 0 failed**；`node --check static/desktop/desktop.js`；flake8。
   ⚠️ **若你的终端受 DSH 文件沙箱限制**，直接 `python -m pytest` 会因 `tmp_path` 用 `os.mkdir(mode=0o700)` 建目录时**整段替换安全描述符、关掉 ACL 继承**而报几百个 `PermissionError: [WinError 5] 拒绝访问。` —— **这是环境不是代码**。裸跑会看到 `923 errors` 的假象。仓库内有现成启动器就用它：`<系统Python313> .dsh_tools/run_tests.py tests -q`（它打了两个补丁：`Path.mkdir` 强制 `0o777`、`tempfile.mkdtemp` 改 `os.mkdir(cand, 0o777)`）。
   ⚠️ 同理 `flake8` 默认多进程会撞**沙箱禁命名管道**：`PermissionError: [WinError 5] ... _winapi.CreateFile` 而整体 exit 1（也像代码问题）。**必须加 `-j 1`**：`flake8 --select=F -j 1 webui_server.py tests/` → 0。

> **队列坑（现象真实，但原归因已被实测证伪 —— 别按原假设改代码）**：主人现场踩过一次——任务卡在「配音已生成，请确认后合成」，新任务一直排队不动，清 `task_queue.json` + 重启后恢复。
>
> ⚠️ **证伪**：旧文档说「旧任务卡在该状态会一直占名额」。Lead 用**真实 `_TASK_SEM` + 真实 `Handler._spawn`** 实测（探针 `.dsh_tools/probe_sem_awaiting.py`）：Phase1 在 `movie_narrator.py:6797 return None, diag` **无条件早退** → `handler.py:331-333 finally` 必然执行 `_TASK_SEM.release()`（注释「无论成功/失败/取消都必须归还名额」）→ 实测提交该类任务后**信号量回到满值 2**，后续 3 个任务里 2 个正常跑、1 个正常排队并在 1.6s 后自动启动；`_load_active_task() = None`。全仓搜不到任何「等确认」的阻塞等待（`while…confirm` / `Event().wait()` / 长 `sleep` 均 0 命中）。
>
> **真因未定**。未验证的候选方向：① 名额被某个**未结束**的旧任务长期持有（TTS worker 卡死 / `ffmpeg_run` 长跑），而 `_start_next_queued()` 只在任务收尾时被调用（`handler.py:342`、`workflows.py:1222`）→ 队列自然不动；② `_load_queue_from_disk()`（`webui_server.py:353-394`）只在启动跑一次、把残留队列标记「已取消」并 `os.remove`（这只解释「重启后恢复」，不解释原因）；③ 事故当时可能根本是另一个任务占满 2 个名额。
>
> **要接手就照这个顺序**：先起 8899 复现、在 `_spawn`/`_start_next_queued`/runner 的 `finally` 三处打点打印 `_TASK_SEM._value` 与线程 ident，**拿到证据再改**。照原假设直接改并发代码会引入重复 release / 并发上限失真。详见 `NEXT_TASKS_PROMPTS.md` 第 3.1 节与 T3。
>
> 另：`handler.py:2276-2292 _evict_finished_progress()` 曾有一条**已修**的相关旧坑（旧淘汰条件只看 `k not in RUN_PROCS`，会误淘汰正在跑 Whisper/LLM/配音的任务 → 前端查不到进度、取消按钮失效、**任务白跑完还占着名额**），现已加 `if not _w.PROGRESS[k].get('done'): continue`；接手时值得顺带确认没有残留路径。
