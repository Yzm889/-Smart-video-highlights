# FrameCut 下一轮作战包：问题清单 + 分阶段计划 + 可直接转发的提示词

> 生成：2026-11-10 02:00｜基于对 `e76b4e8`（v1.4.27）**实地勘察**，不是照抄旧审计表
> 用途：把第 5 节的某个提示词整段复制给其他 Agent 独立执行。每个提示词都自包含，不依赖本对话上下文。

---

## 0. 怎么用这份文档

- **单任务派发**：复制第 1 节「公共前言」+ 第 5 节该任务的提示词，一起发给一个 Agent。
- **多任务并行**：S1 的 T1（`movie_narrator.py`）/T2（`static/desktop/*`）/T3（`workflows.py`+`handler.py`）互不改同一文件，可并行；**T4 与 T2 都会动 `static/desktop/desktop.js`，必须串行**，否则缓存版本号和改动会互相覆盖。T6 也要改 `movie_narrator.py`，与 T1 同文件 → 若同时派发必须串行或合并。T5 是「只出方案不写码」；T7 本轮**只出结论**（结论已给，见第 5 节 T7），不写码。
  > **【2026-11-10 更新】** T1 / T2 / T3 / T6 **均已落地**（commit `8b46dfa` / `81d9a99` / `e980e1c` / `6ffb908`），并附带两项计划外修复（R2 门禁漂移、桌面版 localStorage 不跨重启 `1b70fb4`）。**T2 已解锁 T4**，当前无并行冲突；下一轮可直接取 T4 或 T7。
- **铁律**：每个任务一个独立 git commit，`AI_CHANGELOG.md` 必须写条目（含实测依据），改前端必须 bump `desktop.js?v=XX` 与 `desktop.css?v=XX` 且两者相等。

---

## 0.1 角色分工（2026-11-10 14:00 主人拍板，固定不再变）

| 角色 | 由谁担任 | 边界 |
|---|---|---|
| **施工（写代码）** | 另一个 AI（下午做复核、写本包勘误的 Lead） | 写产品代码、写测试、写 changelog、独立 commit；**不做自己的验收判定** |
| **审方（二次断定 + 优化意见）** | WorkBuddy（我） | **只审、只给意见、不动产品代码**；跑非空转探针、全量门禁、真机往返，判定「成立 / 不成立 / 证据不足」 |

**为什么这么分（主人已确认）**：施工者天然想证明自己对，证据容易往结论上靠（我本轮三次「先有结论后补证据」就是反例）。审方必须是不写这批代码的人。

**审方工作协议（硬约束，防止我重犯旧错）**：
1. **判定标准施工前写死**：不因「结果看起来对」临时改验收口径。至少含门禁全绿、非空转探针、before/after 量化、回归风险四项。
2. **结论必须可复现**：每条判断附具体命令 / 探针路径 / 输出；「应该差不多」「看起来没问题」一律不算结论。
3. **审方不改代码**：发现问题只写「位置 + 触发条件 + 影响 + 建议修法 + 回归风险」，由施工方自己改。避免「边审边改 → 变成自己验自己」。
4. **并行写入期间不下终审结论**：施工方仍在写文件时，门禁结果会漂移（本轮实测：全量首跑 2 failed，单跑全过，重跑 1 failed，注入 1s 间隔后 A+B 全绿）。必须等施工方声明「停笔」后再跑最终门禁。
5. **不采信报告**：施工方给的「已修 / 已验证」一律自己重跑一遍，包括它给的探针。

---

## 1. 公共前言（每个提示词都要附上）

```
项目：FrameCut（一帧成片），本地 AI 影视剧情解说 / 剪辑工具，Windows 桌面端。
路径：C:\Users\19891\Desktop\FrameCut-dev
基线：git HEAD = e76b4e8，版本 v1.4.27 已发版（tag v1.4.27 已推送 origin）。
门禁基线：pytest 925 passed / 12 skipped / 0 failed；flake8 --select=F 0；node --check 0。

【环境坑，不照做会当场翻车】
1. 必须用系统 Python：
   C:\Users\19891\AppData\Local\Programs\Python\Python313\python.exe webui_server.py
   PATH 里的 python 是 WorkBuddy 自带解释器，没有 numpy，启动必炸。
2. 主人自己的实例在 8765；做验证请另起 8899 源码态实例，别占 8765。
3. Ollama 常开（11434），模型 qwen3-vl:8b；ai_config.json（gitignored）里 VLM 已启用。
4. ffmpeg 不在 PATH，用 ffmpeg_utils.ffmpeg_exe() 取路径。
5. TTS 资产在 %LOCALAPPDATA%\FrameCut\tts2\，在工作区沙箱外，受限 token 写不进去
   （报 Permission denied: indextts2.log）——这是沙箱限制，不是产品缺陷。
   验 instruct→音色链路请用模块级验证：tts_local_cfg() → voice_ref() 不同描述应得不同缓存键。
6. 若你的终端受 DSH 文件沙箱限制（禁命名管道），`flake8` 默认多进程会报
   `PermissionError: [WinError 5] ... _winapi.CreateFile` 而整体 exit 1（**看起来像代码有问题，
   其实是环境**）。加 `-j 1` 即可：`flake8 --select=F -j 1 webui_server.py tests/` → 0。
7. pytest 同理：裸跑 `python -m pytest` 会因沙箱 `mkdir(mode=0o700)` 丢 ACL 报
   `PermissionError: [WinError 5] 拒绝访问。`（几百个 error）。若仓库内有 `.dsh_tools/run_tests.py`
   就优先用它；否则参考该脚本打的两个补丁（Path.mkdir 强制 0o777、tempfile.mkdtemp 用 0o777）。

【硬约束，违反会造成事故】
- 严禁 git stash / git checkout <ref> / git reset / git rebase（.git 目录已两次损坏）。
  要比对历史版本，用 git show <ref>:<file> 导出成独立模块跑 A/B。
- 严格禁止 push / tag / bump 版本号，除非主人本轮明确授权。
- 严禁提交视频、配音 wav、中间产物；webui_output/ 下产物一律不入库。
- 不新增依赖、不做无关重构、不做大范围格式化；最小变更优先。
- 主人主线诉求原话「不要做更多的功能我要我的功能更好用」：
  打磨现有功能 UX/可用性 优先于 新增功能。
- 每个任务独立 git commit；必须写 AI_CHANGELOG.md 条目（含实测数据与 before/after）。
- 改前端必须同步 bump 缓存版本：static/desktop/index.html 里
  `desktop.js?v=N` / `desktop.css?v=N` 一起 +1，两者版本号必须相等。
  ⚠️ 现值已是 **13**（改前先 `git grep -n 'desktop\.\(js\|css\)?v='` 确认，别照抄）。
- 结论风格：按严重度排序的问题清单（文件/位置、触发条件、影响、根因、修复方案、
  回归风险），附实际测试运行作归因依据。验证探针必须先证明非空转，别拿苹果比橘子。
- 压缩/清理文件：先扫描出清单经主人确认再动手，不递归删个人目录。

【回归 SOP（改完必跑）】
1. 测试门禁 → 必须仍是 925 passed / 12 skipped / 0 failed
   沙箱下优先用仓库自带启动器：<系统Python313> .dsh_tools/run_tests.py tests -q
   （裸跑 python -m pytest 会因沙箱 mkdir(0o700) 丢 ACL 报几百个 WinError 5，那是环境不是代码）
2. <系统Python313> -m flake8 --select=F -j 1 webui_server.py tests/  → 0
   （必须带 -j 1：沙箱禁命名管道，flake8 默认多进程会 PermissionError 而 exit 1）
3. node --check static/desktop/desktop.js  → 0
4. 涉及对齐/分配：跑 check_monotonic.py <run_dir> 确认为 0 倒流；
   参考产物 webui_output/run-3-20261109-224833（52 句 / tts_state.json 有 scene_alignment）
5. 涉及 HTTP 接口：用 8899 真机 POST→GET 往返验证，不要只靠静态断言
6. 提交前 git status --short 确认没夹带中间产物
```

---

## 2. ⚠️ 先读：旧审计表已过时，别直接照着做

`docs/QUALITY_AUDIT_2026-11-09.md` 的状态列写于 11-09，**已与当前代码不符**。逐项核实结果：

| 审计项 | 表里写 | 真实状态（本次实地核实） | 证据 |
|---|---|---|---|
| A1 片头未被识别 | **未修** | ✅ **已修** | commit `d3d2665`；`movie_narrator.py:2968` `_detect_opening()`，L3453 写回 `progress['content_start']` |
| A2 无 VLM 退化提示未加 | 部分解决 | ✅ **提示已加** | `movie_narrator.py:3039` 明确 warning「VLM 未启用…将退化为纯位置均匀兜底」 |
| B2 DP 被「啰嗦描述」吸走 | **未修** | ✅ **已修** | `_scene_info_pen`(L1670) / `_beat_info_pen`(L1679)，打分 L1849 `got/den*sc_pen[j]*beat_pen[i]`（commit `3585294`） |
| B4 中文 bigram 同义动作失明 | 已修 v1.4.27 | ✅ 属实 | `_ACTION_LEXICON` 动作词归一 |
| B1 档位语义误导 | **未修** | ⚠️ **仍存在** | `static/desktop/desktop.js:503` TIER_TIP 的 ultra 仍写「最接近严丝合缝」，暗示越高越准 |
| B7 数据目录埋在 `_internal` | **未修** | ⚠️ **仍存在** | `webui_server.py:148` `OUTDIR = os.path.join(HERE, 'webui_output')` |
| C5 云端引用让位未验证 | **未修** | ❌ **已实测查明：不是「未验证」，是静默不可用** | `movie_narrator.py:5495 if not _local_model_available(): return None` —— 云端用户（未配本地文字模型）连语义分支都进不去。探针 `.dsh_tools/probe_quote_gate.py` 实测：`_local_model_available=False` 时 `_score_block` 调用 0 次、直接返回 `None`；而 `_llm_text`(L1490) 本可回退 `_w.vlm_text`。本机 `local_llm_cfg()['enabled']=False`、`vlm_enabled()=True` → run-3 的 `quote_slots={}` 空 |

**结论：不要按审计表的「阶段 1/2」重做片头识别、句子分型、DP 打分——那三块已完成且刚验证过（0 倒流）。**

---

## 3. 真实问题清单（按严重度）

| # | 严重度 | 问题 | 位置 | 影响 |
|---|---|---|---|---|
| P0-1 | 🔴 真缺陷 | `tts_log.json` 的 `summary.failed` 统计口径错位 | `movie_narrator.py:6202` | `failed = len(narr)-len(results)-skipped` 统计的是「最终仍缺失」，而 `failed_segments` 是首轮失败明细。`failed=0` 会掩盖首段 `all_engines_failed`（实测 3273ms 失败 → 重试 8004ms 成功）那次冷启动，故障排查时看不到真因 |
| P0-2 | 🔴 UX 主痛点 | 剧情稿 / 项目名**没有任何草稿持久化**，且「新建项目」会无差别清空剧情稿 | `static/desktop/desktop.js:1519` `$('npPlot').value=''`（在 `newProject()` 内，**不是** `closeProject()`——没有这个函数，原文档写错了）；localStorage 只有 4 个 key（`framecut_mig_dismissed` / `framecut_set_tab` / `ADV_KEY` / `PRESET_KEY`） | 主人反复重做同一影片 5+ 次、每次重填 30+ 字段。参数预设（`PRESET_KEY`）只覆盖 `ADV_ALL` 17 项，**不含 `npPlot`/`npName`/`npScript`**。刷新或关窗口 = 长篇剧情稿全部丢失；更糟的是 `newProject()` 无条件清空，而它的触发点里有 **Ctrl+N**（`desktop.js:1479`）——一次误按键就蒸发，无撤销 |
| P1-1 | 🟠 可用性 | 排队不动的**根因待重定位**（原「等待确认态占名额」归因已被实测证伪） | 候选位置 `workflows.py:1182` `_TASK_SEM.acquire(blocking=False)`、`_start_next_queued()`(L1171)；`handler.py:273/333/342` | ⚠️ **禁止按原假设直接改代码。**真实现象：任务显示卡在「配音已生成，请确认后合成」，新合成任务一直排队不动，清 `task_queue.json` + 重启后恢复（主人现场踩过）。**但 Lead 用真实信号量实测证伪了「该态持有名额」**（详见第 3.1 节）：Phase1 在 `movie_narrator.py:6797 return None, diag` 无条件早退 → `handler.py:331-333 finally` 必然 release → 实测信号量回到满值 2。**真因未定，T3 第一步必须是「起 8899 抓打点证据」**；照原方案改会引入重复 release / 并发上限失真 |
| P1-2 | 🟠 误导 | 档位文案暗示「越高越准」 | `static/desktop/desktop.js:503-509` TIER_TIP | 实测 quality/ultra 在个别具象句上比 balanced 更差；档位真实语义是「覆盖密度 / 耗时」，不是「准确率」。用户会为不存在的收益多等 8 分钟 |
| P1-3 | 🟠 UX | 参数记忆仍有缺口 | `static/desktop/desktop.js:517-527` `ADV_IDS`(15) + `ADV_CHECKS`(2)；HTML 共 39 个表单控件 | 未记忆的 22 个里，`setXxx` 走 `ai_config` 后端持久化、`cloneName`/`presetNameInput` 是模态输入框（这两类**不该**塞进 localStorage）；但 `npName`/`npPlot`/`npScript`/`coverTitle`/`coverSub`/`musicQ` 属于项目级输入，需甄别后决定是否纳入 |
| P2-1 | ⚪ 工程化 | 数据目录埋在 `_internal` | `webui_server.py:148` | 升级/换机时 `webui_output`/`models`/`history.json` 易丢。`desktop.py` 已有 `migrate_from()` 迁移机制，属部分缓解，改动面大 |
| P2-2 | ⚪ 覆盖缺口 → **实测已升级为真缺陷** | 云端模型的「引用让位」**静默不可用**（Lead 已实测证明，非「未验证」） | `movie_narrator.py:5495` | 判据是 `_local_model_available()`，**不是**「有没有可用的 chat 后端」。接 DeepSeek 的云端用户 + 只装了 VLM 的用户，语义让位**一次都不会跑**（探针实测 `_score_block` 调用 **0 次**），永远只吃字面档。详见 T6 与 `.dsh_tools/probe_quote_gate.py` |
| P2-3 | ⚪ 功能落差 | 桌面版无「成片质量自检」展示 —— **根因已查明：后端在桌面流程下根本没算** | 浏览器版 `static/app.js:3448-3453` 有 `quality.mismatch` 提示；`static/desktop/` 全文无 `mismatch` | **不是前端漏展示，是后端落差**（Lead 已核）：quality 唯一计算点 `movie_narrator.py:6930-6956` 位于 `movie_narrator.py:6797 return None, diag`（tts_only 早退）**之后**，而桌面版走两阶段 `/api/movie_tts`(tts_only=True) + `/api/movie_compose`（`compose_movie_from_tts` 6306-6703 **不含 quality**）。浏览器版走 `/api/narrate_movie`(tts_only=False) 才走到。→ 详见 T7（已附完整证据链），本轮只出结论不实现 |
| P2-4 | ⚪ 运维 | 产物目录清理有盲区（数字已订正） | `webui_output/` 写文档时 **21 个目录 + 21 个顶层文件 = 42 个顶层条目**（另 20 个是 `asr_*.wav`）/ 3.2GB；`webui_server.py:3621 sweep_run_artifacts()` 实际**有**保留策略 | ⚠️ **勘误**：原文「42 个目录」把顶层**条目**（目录+文件）当成了目录数；实际目录是 21 个（现为 19，本轮已清掉 14 个 0 文件空目录 + 探针新建的 5 个）。策略存在但**管不到**三类：① `webui_output/` **顶层文件**永远不被扫（`webui_server.py:3664` 要求 `e.is_dir()` 且名字以 `run-`/`_warmup_` 开头）——现存 20 个 `asr_*.wav` 是 11-08 的遗留（现行 `ai_providers.py:733` 已改写到 `webui_workspace/`，那边由存储页 `temp_group` 管、可删；这 20 个没人管）；② 空目录 sweep 也不管（只在 `dispatch_movie_compose` rmdir 掉预建的那一个）；③ 默认 `cleanup_src_days=3` 天内一律不动。**涉及删除文件，必须先列清单经主人确认** |

### 3.1 ⚠️ 勘误：P1-1 的归因已被实测证伪（T3 必须重写前提）

原文档（及 `TASKS_FOR_ANOTHER_AI.md` 的「队列坑」）把「任务卡在『请确认后合成』导致后续排队」归因为
**「『等待确认』态持有 `_TASK_SEM` 名额且无超时释放」**。Lead 用真实信号量实测**证伪**了这一归因：

```
探针 .dsh_tools/probe_sem_awaiting.py（真实 S.Handler._spawn + 真实 _TASK_SEM，MAX_CONCURRENT_TASKS=2）
场景 1：提交一个「配音完即 return」的 Phase1 任务（复刻 dispatch_movie_tts）
  → prog.done = True, phase = '配音已生成（52/52段），请确认后合成'
  → 信号量 = 2   ← 名额已归还，没有被占
场景 2：紧接着提交 3 个长任务
  → 信号量 = 0（两个在跑、一个正常排队 run-4），1.6s 后回到 1，队列自动清空
场景 3：_load_active_task() = None   ← 活动任务也没残留
```

**代码依据**：Phase1 走 `workflows.py:585 dispatch_movie_tts` → `narrate_movie(..., tts_only=True)`
→ `movie_narrator.py:6731 if tts_only:` 分支 → `movie_narrator.py:6797 return None, diag`（**无条件早退**）。
返回后回到 `handler.py:319-320 fn(req, prog)`，随即进 `handler.py:331 finally` →
`_w._TASK_SEM.release()`（`handler.py:333`）。**没有任何「等用户确认」的阻塞点**：
全仓搜 `while...confirm` / `Event().wait()` / 长 `sleep` 均无命中，任务线程不等待确认。

**所以「等待确认态占名额」不成立。**真因未定，现象却是真的（主人现场踩过）。可能方向（**未验证，T3 不得直接照改**）：
- 排队任务的 `_start_next_queued()` 只在**任务结束时**被调用（`handler.py:342`、`workflows.py:1222`）。
  若名额被**未结束**的旧任务长期持有（例如 TTS worker 卡死、`ffmpeg_run` 长跑），队列自然不动。
- `_load_queue_from_disk()` 只在启动时跑一次，把残留队列**标记为取消**（`webui_server.py:353-394`）；
  这解释了「重启后恢复」，但不解释原因。
- 事故当时可能根本是**另一个任务在跑满了 2 个名额**，而非「等待确认」。

**给接手方的硬要求**：T3 第 1 步必须是「起 8899、制造排队、`/api/tasks` + 打点打印 `_TASK_SEM._value`，
抓住真实持有点」，**在拿到证据前不许改任何并发代码**。原文档 T3 里「改造 Phase1 归还名额」的方案**方向错误**，
照做会引入重复 release / 并发上限失真。

**明确不要做**（主人已拍板 / 物理限制）：
- ❌ TTS 引擎在线补装（`/api/tts2/install`）：主人 2026-11-10 已拍板**不立项**。全仓无安装器，需先定义 tts2 资产 manifest 协议，且属新增功能，与「不要做更多的功能」相悖。changelog 已把假话改成实话，功能层无缺口。
- ❌ B8 配音硬成本不可并行：IndexTTS2 单实例 6.6GB / 12GB 显存放不下第二个，属物理限制，不要做「并行配音」的伪优化。
- ❌ A1 / A2 / B2 / B4：已修，见第 2 节勘误。
- ❌ P2 毕业设计（万山区幼儿园 5 层框架结构计算书）另开对话，勿动本项目代码。

---

## 4. 分阶段计划

| 阶段 | 任务 | 可并行 | 依赖 | 阶段验收 |
|---|---|---|---|---|
| **S1 · 修真缺陷**（先做） | T1 `summary.failed` 口径 | ✅ 与 T2/T3 并行 | 无 | ✅ **已完成**（commit `8b46dfa`）：新增 `first_failures`/`retried`，`failed` 语义不动；5 条测试已证非空转 |
| | T2 剧情稿草稿 | ✅ | 无 | ✅ **已完成**（commit `81d9a99`）：草稿层存 `npPlot`/`npName`/`npScript`；`newProject()` 有内容先 `uiConfirm`；26 条测试 |
| | T3 排队不动根因定位 | ✅ | 无 | ✅ **已完成**（commit `e980e1c`）：真因＝机制必然 + 排队路径 `t.start()` 真泄漏（已修）；6 条测试 |
| **S2 · UX 打磨**（S1 后） | T4 档位文案 + 参数记忆补口 | ❌ 与 T2 同改 desktop.js，**必须串行** | T2（已完成，可派） | 文案不再暗示「越高越准」；缓存版本成对 +1 且相等 |
| **S3 · 可选工程化**（主人点头再做） | T5 数据目录外置 | — | 需先出方案不写码 | 迁移路径不丢数据 |
| | T6 修语义让位入口判据（原「云端验证」已实测升级为真缺陷） | — | 无（**不再需要云端 key**，已受控注入证明） | ✅ **已完成**（commit `6ffb908`）：判据放宽 + `NARRATE_QUOTE_BUDGET` 预算闸（默认 100s）；10 条测试。**耗时量化已做，见下方 T6 提示词第 2 条的订正**；纯云端用户仍进不来（属另一任务） |
| | T7 质量自检落差核实 | — | 无 | **结论已给**（后端在桌面两阶段流程下没算），只剩是否实现 |

**另有两个不在本包计划内、但已随本轮落地的事项**（记在这里免得下一轮重复踩）：
- **R2 门禁漂移**（审查报告 R2）：`tests/test_task_queue_recovery.py::test_start_next_queued_no_slot_leak_on_normal_path` 全量跑时红，根因是**前一个用例**起了真线程却不 join，线程在**下一个用例**里对新 `Semaphore(2)` 多做一次 release。已修（join + `is_alive` 断言）。→ **教训：起真线程的测试必须 join，否则会污染下一个用例的全局状态。**
- **★桌面版所有 localStorage 一直不跨重启**（commit `1b70fb4`）：由草稿工作顺带挖出，**既存缺陷**。`desktop.py:305` 一直是裸 `webview.start()`，而 pywebview `private_mode` **默认 True** → 每次启动全新临时 profile、关窗 rmtree。后果：`framecut_param_presets`（v1.4.4 参数预设）与 `framecut_desktop_adv_v1`（参数记忆）**在打包版里一直是失效的**。已改 `private_mode=False` + 4 条钉子测试。**真机跨重启验收待主人 30 秒实验。** → **教训：「功能写了」不等于「功能生效」，一个默认参数能让上层所有持久化设计整体归零。**

**建议**：S1 三任务与 T6 已全部落地（四个独立 commit）。下一轮可从 **T4**（档位文案，T2 已解锁）或 **T7**（质量自检，只差是否实现）里挑，或先请主人做上面那两项真机验收。

---

## 5. 详细提示词（整段复制给其他 Agent）

### T1 · 修 `tts_log.json` 的 `summary.failed` 统计口径

```
【任务】修复配音诊断日志里 failed 字段的语义错位，让首轮引擎失败不再被掩盖。

【现状证据】movie_narrator.py:6202 附近写 tts_log.json：
  'failed': len(narr) - len(results) - skipped,     # 注释自称「兼容旧字段」
  'failed_segments': [ ... for e in _bad ]          # _bad = [e for e in _tts_diag if not e.get('ok')]
前者是「最终仍缺失的数量」，后者是「首轮失败明细」，两者口径不同却都叫 failed。
真机实测：首段曾 all_engines_failed（3273ms 失败 → 重试 8004ms 成功），
最终 summary.failed=0，但 failed_segments 里明明有记录 —— 排障时看不到冷启动失败。

【必做】
1. 先读 _generate_all_tts 的完整流程，确认重试/降级/跳过是怎么写 _tts_diag 的，
   搞清楚 len(results)/skipped/_bad 三者真实语义，不要凭猜改公式。
2. 保留现有 'failed' 字段语义不动（旧调用方兼容），新增一个明确命名的字段暴露
   「首轮失败次数」（例如 first_attempt_failures 或 retried_successes），
   并让它与 failed_segments 的长度/内容自洽。若 _tts_diag 里能区分「失败但最终成功」，
   把「失败后重试成功」也单独计数，这才是最有排障价值的信息。
3. progress['tts_failures'] 与前端展示若依赖旧字段，说明清楚哪些变了、哪些没变。
4. 新增测试：构造「首段失败→重试成功→最终齐全」的夹具，断言新字段 >0 而
   summary.failed == 0，且两者不矛盾；再断言「真正缺失」时 summary.failed >0。
   测试必须证明非空转（用 git show HEAD:movie_narrator.py 确认修复前会红）。
5. 写 AI_CHANGELOG.md 条目，附 before/after 的 tts_log.json 片段。

【禁止】改字段名或删旧字段（有旧调用方）、动 TTS 引擎调用链、顺手重构该函数、
把失败数改成「失败过就算失败」（会让主人误以为出片失败）。

【交付】独立 git commit + changelog + 测试；跑公共前言的回归 SOP 全部项。
【验收】pytest 925→仍 0 failed；新测试通过；真机/夹具日志里能一眼看出冷启动失败。
```

### T2 · 剧情稿与项目字段的草稿自动保存（对应主人主线痛点）

```
【任务】让「新建项目」页的剧情稿、片名、稿件模式在刷新/关窗口后不丢，
        并修掉关闭项目时无差别清空剧情稿的行为。

【背景】主人同一影片反复重做 5+ 次，每次要重填 30+ 字段。已有两套 localStorage：
  ADV_KEY = 'framecut_desktop_adv_v1'  → 只存 ADV_IDS(15)+ADV_CHECKS(2) 共 17 个高级参数
  PRESET_KEY = 'framecut_param_presets' → 命名预设，presetCurrent() 也只读 ADV_ALL
但 npPlot（7 行 textarea，长篇剧情稿）、npName、npScript 完全没有任何持久化。
更糟的是 static/desktop/desktop.js:1519 在 **newProject()** 里无条件 `$('npPlot').value = ''`
（⚠️ 原文档把它写成 `closeProject()`——**仓库里没有这个函数**，别去找）；
而 newProject() 的触发点包含 **Ctrl+N**（desktop.js:1479）与导出页「新建项目」按钮
（desktop.js:2430 绑定 `exNew`），一次误按就蒸发，且没有撤销。

【必做】
1. 纯前端 localStorage 方案，不新增依赖、不改任何后端接口。
2. 为项目级输入新建独立 key（例如 framecut_project_draft_v1），存
   npName / npPlot / npScript 三项（npScript 是 checkbox，必须走 .checked 而非 .value，
   否则会被存成 'on' —— ADV_CHECKS 的注释里已有这个坑的先例）。
3. 保存时机：input/change 事件做 debounce（300~500ms），避免长稿每敲一个字就写盘；
   恢复时机：页面初始化时（参照现有 advLoad() 的调用位置），恢复后要同步
   updateNewProj() 的按钮态与提示文字，别出现「值回来了但开始生成按钮还是灰的」。
4. 修 newProject()：区分「用户主动开新项目」与「只是关掉当前视图」。
   不要无差别清空剧情稿；若确实要清，给一个可见的「清空草稿」入口让用户自己决定。
   最小变更做法：newProject 不再写 $('npPlot').value=''，草稿由独立 key 管理。
   ⚠️ 注意它的触发点含 **Ctrl+N** 快捷键与导出页按钮，误触代价高——要么加确认，要么
   清空后可从草稿 key 恢复。
5. 考虑「换一部片」的场景：草稿是否按片名/视频文件分键？给出你的判断并写进 changelog，
   但不要为此引入复杂状态机 —— 主人要的是「别让我重打一遍」，不是草稿管理系统。
6. 不覆盖参数预设功能，不改 ADV_KEY / PRESET_KEY 的既有行为（有回归测试钉着）。
7. 新增测试：草稿写入→读回（含 checkbox 布尔值不被存成 'on'）、
   恢复后按钮态正确、newProject() 不清空、异常 JSON 静默降级不白屏。
8. 改前端必须 bump 缓存版本：`desktop.js?v=` 与 `desktop.css?v=` **同步 +1 且保持相等**。
   ⚠️ **当前值已是 `?v=13`**（本轮 `bff70f6` 刚 bump 过），所以要改成 **14**，不是 13。
   有测试断言两者版本号相等这个不变量（`tests/test_tts_vram_guard.py`），别只改一个。
   实现前请先 `git grep -n 'desktop\.\(js\|css\)?v='` 确认现值，不要照抄此处数字。

【禁止】新增后端接口、新增依赖、动 _advParams() 的数据形状、把剧情稿塞进 ADV_KEY
（会污染现有参数预设）、做「自动填剧情」之类的新功能。

【交付】独立 git commit + AI_CHANGELOG.md 条目 + 测试；跑公共前言回归 SOP 全部项。
【验收】刷新页面/重开窗口后 npPlot 内容、片名、npScript 勾选状态原样恢复；
        点关闭项目不再丢稿；925 passed 保持。
```

### T3 · 任务排队不动的根因定位与修复（⚠️ 原假设已被证伪，**本任务第一步是抓真因**）

```
【任务】定位并修复「任务一直排队不动」的真实根因。

【⚠️ 先看这条：原假设已被实测证伪，不要照原方案改】
原先的假设是「任务卡在『配音已生成，请确认后合成』态时占住 _TASK_SEM 名额不放」。
Lead 已用真实信号量实测证伪：
  探针 .dsh_tools/probe_sem_awaiting.py（真实 Handler._spawn + 真实 _TASK_SEM，上限 2）
  · 提交一个「配音完即 return」的 Phase1 任务（复刻 dispatch_movie_tts）
    → prog.done=True、phase='配音已生成（52/52段），请确认后合成'，但 **信号量 = 2（名额已归还）**
  · 紧接着提交 3 个长任务 → 信号量 0（2 跑 1 排队），结束后自动回到 1，队列清空
  · _load_active_task() = None（活动任务也没残留）
代码依据：Phase1 = workflows.py:585 dispatch_movie_tts → narrate_movie(tts_only=True)
  → movie_narrator.py:6731 if tts_only: → movie_narrator.py:6797 `return None, diag` 无条件早退
  → 回到 handler.py:319-320 fn(req, prog) → handler.py:331 finally →
  handler.py:333 `_w._TASK_SEM.release()`（成功/失败/取消三态都归还）。
全仓搜 while…confirm / Event().wait() / 长 sleep 均无命中：**没有「等确认」的阻塞点**。
→ 所以「改造 Phase1 归还名额」是错误方向，照做会引入重复 release、并发上限失真。

【现状证据（真实、可复现的部分）】
  webui_server.py:272-273  _MAX_CONCURRENT_TASKS（默认 2，MAX_CONCURRENT_TASKS 可覆盖）/ _TASK_SEM
  handler.py:267-288       _spawn：acquire(blocking=False) 失败则进 _TASK_QUEUE 排队
  handler.py:331-342       runner finally：release + _start_next_queued()
  workflows.py:1182/1221   排队任务路径的 acquire/release
  workflows.py:1171        _start_next_queued()，**只在任务结束时被调用**
  webui_server.py:353-394  _load_queue_from_disk()：仅启动时跑一次，把残留队列标记「已取消」
  handler.py:2123-2124/2156  /api/tasks、/api/active_task、/api/active_task/clear
  事故现象：任务显示卡在「配音已生成，请确认后合成」，新合成任务一直排队不动，
           清 task_queue.json + 重启后恢复。

【必做】
1. **先复现、再抓证据，不许先改代码。** 起 8899 源码态实例，制造排队场景
   （上限 2：提交 2 个长任务 + 第 3 个），在 /api/tasks、/api/progress、
   _active_task.json、task_queue.json 四处同时观察；最关键的是**打印真实持有点**：
   在 _spawn / _start_next_queued / runner finally 三处临时打点 `_TASK_SEM._value`
   与 thread ident（临时打点即可，不要留在提交里），抓住「谁说名额还没还」。
2. 完成上面的复现后，**判断真实根因属于哪一类**，并给出证据：
   a) 旧任务线程没结束（TTS worker 卡死 / ffmpeg_run 长时间不返回 / 死锁）——名额被合法持有；
   b) release 路径有漏（例如异常发生在 acquire 之后、try 之外，或排队任务重复 acquire）；
   c) 根本不是名额问题，而是 _start_next_queued() 没被触发 / 队列文件与实际状态不一致；
   d) 与「等待确认」无关的其他情形。
   **注意 handler.py:2282 的注释已记录过一类历史 bug**：_evict_finished_progress 曾误淘汰
   尚未结束的任务（RUN_PROCS 只在 ffmpeg 真执行时有条目）→ 前端轮询查不到、取消按钮失效、
   「任务白跑完还占着并发名额」。请核实这个已修逻辑是否还有残留路径。
3. 按真实根因做最小修复。若证据指向「进程内卡死」，方向是超时/看门狗而不是改信号量语义；
   若指向 3(c)，方向是补齐队列触发点。**不要为了「看起来像修好了」而给信号量加超时释放**——
   那会掩盖真因并可能让并发上限失真。
4. 前端要能看见：排队中显示「前面还有 N 个」已有；若新增任何释放/超时，必须在
   progress 的 phase/error 留痕，别静默吞掉。
5. 新增测试：模拟真实根因场景，断言新任务能开始（不无限排队）；若涉及信号量，
   断言不重复 release。
6. 写 changelog：必须含复现步骤、**真实根因（附打点证据）**、修复前后行为、回归风险。
   如最终证实原假设不成立，也要如实写明——避免下一个人再走一遍。

【禁止】删/重写整个队列调度、改 _active_task.json / task_queue.json 的持久化格式、
在 8765 上做实验、擅自清理 webui_output 下任何产物目录、
**在没抓到打点证据前改任何并发/信号量代码**。

【交付】独立 git commit + changelog + 测试；跑公共前言回归 SOP 全部项。
【验收】复现场景下新任务自动开始、无需手工删文件；925 passed 保持；
        给出了带打点证据的真实根因（而不是沿用被证伪的假设）。
```

### T4 · 档位文案去误导 + 参数记忆补口（必须与 T2 串行）

```
【任务】① 修掉档位文案暗示「越高越准」的误导；② 甄别并补齐真正该记忆的项目级输入。

【现状证据】
  static/desktop/desktop.js:503-509 TIER_TIP：
    ultra: '…最接近"解说与画面严丝合缝"…'  ← 暗示越高越准
  但 docs/QUALITY_AUDIT_2026-11-09.md B1 实测：quality/ultra 在个别具象句上
  比 balanced 更差；movie_narrator.py:2915 NARR_TIERS 的真实差异是
  interval / max_points / fields / sim / action_weight，即「覆盖密度与耗时」，不是准确率。
  static/desktop/desktop.js:517-527 ADV_IDS(15)+ADV_CHECKS(2)=17 项；
  HTML 共 39 个表单控件，未记忆 22 个。

【必做】
1. 改 TIER_TIP 与 index.html 里 npTierHint 的默认文案，把语义统一成
   「采样更密 / 覆盖更多 / 耗时更长」，明确写出「不代表对齐一定更准」，
   并保留各档现有实测耗时数字（1 分钟 / 3 分钟 / 8 分钟）——它们对用户有用。
   **Lead 已核实测**：全仓搜「越高越准 / 更准 / 越准 / 严丝合缝」，只剩 **1 处真残留** =
   `static/desktop/desktop.js:508` 的 ultra 文案（`最接近"解说与画面严丝合缝"`）；
   `README.md`/`README.en.md`/`index.html`/`HANDOFF` **均已无此表述**（另 1 处 `desktop.js:325`
   是「可选：AI 看图更准」讲的是换模型，不是档位，**不要改**）。
   另外 `docs/QUALITY_AUDIT_2026-11-09.md` B1 的实测结论是「越高覆盖越多，quality/ultra
   在个别具象句上比 balanced 更差」——可直接引用为改文案的依据。
2. 逐个甄别未记忆的 22 个控件，分三类写进 changelog：
   - 走 ai_config 后端持久化的 setXxx（不该进 localStorage）
   - 模态/一次性输入框 cloneName、presetNameInput、coverTitle、coverSub、musicQ 等
     （判断该不该记，给出理由）
   - 项目级输入 npName / npPlot / npScript（若 T2 已做草稿，这里不要重复实现，
     只需确认不冲突；若 T2 未做，在本任务里补上）
   不要为了「覆盖率好看」把 22 个全塞进 ADV_IDS —— 那是把两类持久化混为一谈。
3. 纯文案/前端改动，不新增依赖、不动 NARR_TIERS 的任何数值（数值刚校准过，
   改了会破坏实测依据）、不动 _advParams() 数据形状。
4. bump 缓存版本 `desktop.js?v=` / `desktop.css?v=` 同步 +1 且相等。
   ⚠️ 当前已是 `?v=13`，所以本轮改完应是 14（先 `git grep` 确认，别照抄数字）。
5. 新增测试：文案里不得出现「越准/更准/严丝合缝」这类暗示（用断言钉死），
   以及缓存版本一致性不变量。

【禁止】改档位参数、改对齐算法、重复实现 T2 的草稿功能、把 setXxx 塞进 localStorage。

【交付】独立 git commit + changelog + 测试；跑公共前言回归 SOP 全部项。
【验收】用户读完档位提示能明白「多等 8 分钟换的是密度不是准确率」；925 passed 保持。
```

### T5 · 数据目录外置（先出方案，不写码）

```
【任务】评估把 webui_output / models / material_library / history.json 从安装目录
        _internal 外置到 %LOCALAPPDATA% 的可行性，输出方案文档，本轮不写实现代码。

【现状证据】webui_server.py:148 OUTDIR = os.path.join(HERE, 'webui_output')，
HERE = os.path.dirname(os.path.abspath(__file__))，即全在 EXE 的 _internal 下。
但 desktop.py 已有 migrate_from()（changelog v1.4.x 提到：导入 ai_config.json /
history.json、递归并入 webui_output、models 是 junction 则重建），属部分缓解。
TTS 资产已经走 %LOCALAPPDATA%\FrameCut\tts2\ 这条正确路线，可作参考。

【必做】
1. 先读 desktop.migrate_from() 与 FrameCut.spec，列出所有会写到 _internal 的路径
   （OUTDIR / PROGRESS_FILE / HISTORY_PATH / UPLOAD_DIR / MATERIAL_DIR / STATIC_DIR 等，
   webui_server.py:132 附近有清单注释），以及测试里对 OUTDIR 的改写依赖
   （conftest 会改 OUTDIR，持久化文件路径设计上特意用了每次调用动态求值）。
2. 给出迁移方案：目标根目录、首次启动如何探测旧数据并迁移、如何保持源码态与
   打包态行为一致、如何不破坏「OUTDIR 可被测试改写」这个既有不变量、
   回滚开关（参照 FRAMECUT_PREDOWN=0 那种风格）。
3. 明确风险清单：老用户升级时数据丢失、history 里存的相对路径失效、
   _safe_dir 的路径白名单、多实例（8765 与 8899）指向同一目录的冲突。
4. 只输出方案 Markdown + 工作量评估，等主人拍板再实现。

【禁止】本轮改任何生产代码、动 OUTDIR 常量、迁移/删除任何现有数据目录。
【交付】方案文档（可放 docs/），不要求 commit 代码；如提交文档须独立 commit。
```

### T6 · 修复「引用让位」语义分支的入口判据过窄（云端/仅 VLM 下静默不可用）

```
【任务】修复「引用台词让位」的语义分支入口判据过窄导致的静默不可用
（云端用户 / 只装 VLM 的用户，这段功能一次都不会跑）。这不是「效果差」，是真缺陷。

【现状证据】movie_narrator.py:5464 _pick_quote_span(qtext, asr, near, window=240,
block_sec=60) 与 L5542 调用点；docs/QUALITY_AUDIT_2026-11-09.md C5 标注
「只在本机模型验证过；接云端模型未做」，B5 标注「部分解决（误配仍可能）」。
项目云端链路：movie_narrator.py:4119 _cloud_chat_text、L1227 自动选路
（本地模型优先 → 配了云端 key 才用云端 → 台词/模板兜底）。

【必做】
1. **Lead 已实测查明：这不再是「待核实」，而是已证明的功能静默不可用。**（`movie_narrator.py:5464-5496`）
   · 纯规则、与模型无关：候选构建（`5485-5487` 片内限制 + `near±window` 邻域）、
     字面匹配 `max(cands, key=_literal_score)`，`5493 if _literal_score(...) >= 0.55: return ... 'literal'`
     —— 这一档**完全不需要模型**，本地/云端走的是同一代码。探针实测：把
     `_local_model_available` 置 False 后字面命中**仍返回 `'literal'`**（确认是纯规则）。
   · **真缺陷所在**：仅当字面 <0.55 才往下走，而 `5495 if not _local_model_available(): return None`
     用「本地文字模型」把门 → 云端用户（配了 DeepSeek key、未装本地文字模型）**连语义分支的入口都进不去**。
   · **实测证据（`.dsh_tools/probe_quote_gate.py`，受控注入、不依赖真机模型）**：
     - 场景 A（`_local_model_available=True`）→ 返回 `'semantic'`，`_score_block` 被调用 **1 次**；
     - 场景 B（`_local_model_available=False`）→ 返回 **`None`**，`_score_block` 被调用 **0 次**。
   · **本机即命中该缺陷**：`ai_providers.py:845 local_llm_cfg()` 返回
     `{'enabled': False, ...}`（`enabled` 默认 False，注释「未显式开启本地模型时绝不尝试连
     localhost:11434」）→ `_local_model_available() = False`；而 `vlm_enabled() = True`、
     `S.vlm_text` 存在且可调用。`ai_config.json` 实测**只有 `tts_local.*` 与 `vlm.*`，没有 `local.*` 键**。
   · **真机印证**：`webui_output/run-3-20261109-224833/tts_state.json` 的 `quote_slots = {}`（空），
     而 narr 52 句、asr 145 条 → 语义让位从未生效，与判据完全一致。
   · **关键矛盾点（修复的立足处）**：`movie_narrator.py:1490 _llm_text` **本身已有兜底**——
     `1494 if _local_model_available():` 试 `local_llm_chat`，失则 `1502 return _llm_call(_w.vlm_text, ...)`
     （回退视觉模型的文字通道）。`_score_block`（`:5445 r = _llm_text(prompt, timeout=120)`）用的正是它。
     **即：`_llm_text` 本来就能在只有 VLM 的机器上工作，但 `_pick_quote_span:5495` 用一个更窄的
     判据把它提前拦掉了**——这不是「效果差」，而是**功能在云端/仅 VLM 配置下静默不可用**，属真缺陷。
2. **最小修复方向（已明确，请勿扩大）**：把 `5495` 的判据从「本地文字模型可用」换成
   「任一可用 chat 后端」（即与 `_llm_text` 的能力对齐，例如直接去掉这道前置闸、让
   `_score_block` 自己失败并返回 `[]`，或改为「`_local_model_available()` 或 `vlm_enabled()`」）。
   ⚠️ 去掉前置闸后**务必确认 `_score_block` 失败路径够快**：`_llm_text` 在两者都不可用时会返回
   `None`（`1504`），`_score_block` 对 `not r` 返回 `[]`（`5446-5447`），循环继续下一块——
   要确认这不会对 **52 句 × 最多 8 块 × 120s 超时** 造成不可接受的耗时（这是本任务的主要回归风险，
   必须量化，不能靠感觉）。

   > **【2026-11-10 订正 · 本条已由 Lead 完成，下面的旧要求不必再执行】** 实际耗时上界**远小于**上面的
   > 粗估：run-3 真实稿件里**含「引用」的句子只有 3 句**（不是 52 句），所以理论最坏是
   > `3 × 8 × 120s = 2880s`，而且只有在「模型可用但每次都超时」这种极端下才成立；**完全无可用后端时
   > `_llm_text` 快速返回 `None`、代价接近 0**。因此修复的回归风险远低于原先评估。
   > 但为稳妥仍加了一道**墙钟预算闸**：`NARRATE_QUOTE_BUDGET`（默认 **100s**，`=0` 可关闭回旧行为），
   > 超时即停、照常念稿。取值理由：单次调用最长烧 120s timeout，所以模型正常几秒就答时 100s 足够
   > 搜满 `max_blocks=8` 块（语义档不缩水）；模型挂住时第一次 120s 后就该放弃、不再罚 7 次。
   > 另修了审查报告 R3 的第二半：`vlm_enabled()` **只查配置不探活**，配了 VLM 但服务没起时会
   > 「配了却白等满 8 块」—— 现在 `_score_block` 把「后端这次完全没输出」（返回 `None`）与
   > 「问到了但一条都不像」（返回 `[]`）**严格分开**，调用方见 `None` 立刻放弃这一句并打 `[DIAG]` 日志。
   > 最终实现：commit `6ffb908`，`tests/test_quote_gate.py` **10 条**。
   > **诚实边界**：本轮只覆盖「仅装了（配置了）视觉模型」这一类，**纯云端用户仍进不来**
   > —— `_llm_text` 的两条后端是 `local_llm_chat` 与 `_w.vlm_text`，**不含** `_cloud_chat_text`
   > （`movie_narrator.py:4119`）。要让云端也支持是**另一个任务**。
3. 用 8899 实例构造含引用台词的稿子，分别在「本地模型」与「云端模型」两条路径
   跑，对比让位结果（哪几句命中了原声、有没有误配到片源之外的台词），
   给出量化 before/after，而不是「应该差不多」。
4. 新增钉住该行为的测试（例如「仅 VLM 可用时语义分支仍会尝试」），并跑全量门禁。
5. 不要为了接云端新增依赖或改 ai_providers 的配置形状。
   注意 B5（`_score_block` 的「12 条候选全不对也硬选 / 误配到片外」）属另一任务，
   本任务只解决入口判据过窄导致的静默不可用，**不要顺手重写匹配逻辑**。

【禁止】改本地模型的既有行为；把「12 条候选全不对也硬选」的逻辑改成大面积重写（那是 B5，属另一任务）；
不要为了「证明修好了」而去装一个本地文字模型（本任务**不需要**真机模型，受控注入即可证明）。

【交付】独立 git commit + changelog（含两条路径的实测对比表）+ 测试；回归 SOP 全部项。
```

### T7 · 桌面版「成片质量自检」落差核实（只给结论）

> **Lead 已预先核实，本轮只需复核 + 补结论**（原任务要问的第 1 问已有答案，别再从零查）

```
【任务】核实桌面版缺少「成片质量自检」展示是不是缺陷，输出结论，不要直接动手改。

【现状证据】浏览器版 static/app.js:3448-3453 有 quality.mismatch 提示
（「⚠️ 质量自检：N/总段解说词可能与画面台词不匹配，建议到手动调整页修正」）；
static/desktop/desktop.js 与 index.html 全文搜 mismatch 均 0 命中
（desktop.js 里 "diag" 也是 0 命中，"quality" 仅 2 处 = TIER_TIP 文案与 qualityTier 取值）。
桌面版有 switchView('adjust') 编辑器视图与手动调整能力。

【★Lead 已核实的答案：这是「后端落差」，不是「前端只是没展示」★】
quality 报告的唯一计算点在 movie_narrator.py:6930-6956（`quality_report` 循环 →
_log 打 DIAG → `_atomic_json_dump(run_dir/'quality.json')` → 塞进 6959-6963 的 `diag`
→ 由 workflows.py:538 `prog['diag'] = diag` 暴露给 /api/progress）。
但它位于 **movie_narrator.py:6797 `return None, diag`（tts_only 早退）之后**：
  · narrate_movie 定义偏移 263376 → tts_only 早退 268406 → quality_report 274340
  · 即 quality 只在 `tts_only=False`（一次性出片）路径上才算。
桌面版走**两阶段**流程：
  ① /api/movie_tts  → workflows.py:585 dispatch_movie_tts → narrate_movie(tts_only=True)
     → movie_narrator.py:6797 早退，**diag 里只有 narr/tts_ok/tts_total/awaiting_confirm/
       segments/asr_lines/voice_clips，没有 quality**
  ② /api/movie_compose → workflows.py:605 dispatch_movie_compose → movie_narrator.py:6306
     compose_movie_from_tts —— **整个函数（6306-6703）不含 quality 计算**，只 `return final`
所以桌面版**后端压根没算** quality，前端就算想显示也无数据可显示
（desktop.js 也从不读 prog['diag']）。浏览器版走 /api/narrate_movie → dispatch_movie →
narrate_movie(tts_only=False)，才能走到那段计算。

【必做】
1. 复核上面这条链路（行号可能随提交漂移，以实际为准），确认结论成立。
2. 判断是否该补：若补，最小改动是在 compose 阶段复用同一段 quality 逻辑
   （抽成独立函数，避免复制粘贴两份判定），并让 desktop 完成页展示；
   注意 quality 的判定用的是「解说词 vs 该段 ASR 台词的关键词重叠」，两阶段下
   segs/narr/asr 都在 tts_state.json 与 state 里，数据是齐的。
3. 给出结论 + 工作量 + 风险，本轮不实现（除非主人当场点头）。

【禁止】未核实就补 UI、动后端质量计算、把两套前端强行合并。
【交付】结论文档（含证据行号），不要求代码 commit。
```

---

## 6. 给派发者的一句话提醒

- **别把 `docs/QUALITY_AUDIT_2026-11-09.md` 直接甩给接手方**，它状态过时（第 2 节有勘误表，7 项逐条核过）。
- **T2 与 T4 都改 `static/desktop/desktop.js`，必须串行**，并行会互相覆盖缓存版本号（现值 `?v=13`）。
- **T5/T7 是「先出方案/结论不写码」**，别让接手方擅自大改。
- **T3 别按原假设动手**（「等待确认占名额」已被实测证伪），第一步必须是抓打点证据；见第 3.1 节。
- 每个 Agent 干完都要独立 commit + changelog 条目 + 门禁 925 绿；**不要 push / tag / bump 版本**，那是主人的权限。

---

## 附：本作战包的自我核实记录（给派发者的信心依据）

本包由 Lead 逐项实测，不是从旧文档抄的。已核实并**就地修正**的问题：

| 原文写的 | 实测发现 | 处理 |
|---|---|---|
| P0-2 位置 `closeProject()` | **仓库里没有 `closeProject` 这个函数**（全文件 0 命中）；清空发生在 `newProject()`（`desktop.js:1503`），触发点含 **Ctrl+N**（`:1479`）与导出页按钮（`:2430`） | 已改为 `newProject()`，并在 T2 提示词里点明误触代价 |
| T2/T4 说 bump 到 `?v=13` | 当前**已经**是 `?v=13`（上一轮 `bff70f6` 刚 bump），照抄会原地踏步 | 已改为「当前 13 → 应改 14」，并加「先 git grep 确认」 |
| P1-1/T3「等待确认态占 `_TASK_SEM`」 | **实测证伪**（探针 `.dsh_tools/probe_sem_awaiting.py`：Phase1 早退后信号量回满值 2） | 新增第 3.1 节 + 整段重写 T3，改为「先抓真因」 |
| P2-4「42 个目录」 | 42 是顶层**条目**数（21 目录 + 21 文件，其中 20 个 `asr_*.wav`）；目录实为 21（现 19） | 已订正并写明三类清扫盲区 |
| T7「查后端是否返回 quality」 | **Lead 已查明：桌面两阶段流程下后端根本没算**（quality 计算点 `movie_narrator.py:6930` 位于 `:6797 tts_only` 早退**之后**；`compose_movie_from_tts` 6306-6703 不含 quality） | T7 提示词补上完整证据链，接手方只需复核 |
| T6「先搞清楚哪一步依赖模型」 | **Lead 已实测查明并升级定性**：字面匹配是纯规则（置 `_local_model_available=False` 后仍返回 `'literal'`）；语义分支入口判据 `movie_narrator.py:5495 if not _local_model_available(): return None` → **云端/仅 VLM 配置下静默不可用**（`_score_block` 调用 **0 次**）。探针 `.dsh_tools/probe_quote_gate.py` **PASS**；本机 `local_llm_cfg()['enabled']=False` 而 `vlm_enabled()=True`，run-3 `quote_slots={}` 印证 | C5/P2-2 行升级为「已实测的真缺陷」；T6 标题改为「修复入口判据过窄」，给出最小修复方向 + 耗时回归风险点；S3 计划表去掉「需云端 key」 |
| T4「核对 README 是否还有越高越准残留」 | 实测只剩 `desktop.js:508` 一处（README/HTML 均已干净）；`desktop.js:325` 的「看图更准」是另一回事 | 已写明哪一处该改、哪一处别改 |

**其余 `movie_narrator.py` / `webui_server.py` / `handler.py` / `workflows.py` / `desktop.py` 的行号引用均已逐行打开核对，与文档描述一致。**
