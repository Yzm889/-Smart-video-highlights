# 真机实验 — 主人操作卡（**只剩最后一步**）

> **🖱️ 双击哪个（2026-11-10 22:21 新增，主人问「dev 里的 bat 连到浏览器旧方式去了」）：**
> **双击 `C:\Users\19891\Desktop\FrameCut-dev\启动桌面版.bat`** —— 它起 `desktop.py` → 原生桌面窗口 →
> 加载 `/static/desktop/index.html`（`?v=16`，最新代码）。只有这个入口带 `private_mode=False`
> 和本轮全部修复（含今晚的黑框/显存两个修复）。
>
> ⚠️ **别双击 `启动视频工坊.bat`**：它跑 `webui_server.py`，自动开的是**浏览器根路径的旧网页版 UI**，
> 不是桌面窗口，验不了 private_mode / 草稿层。
> ⚠️ **也别用 `Desktop\FrameCut\FrameCut.exe`**：11-09 14:45 的旧包，`?v=12`，近期修复一个都没有。
> 命令行等价写法见下文（CMD / Git Bash 两版路径别混用）。

> 目的：验 `08e255c`（`webview.start(private_mode=False)`）在**真实 WebView2 窗口**里确实让 localStorage 跨重启。
> 这是发版 v1.4.28 的**唯一前置条件**。
>
> **2026-11-10 19:45 更新**：施工方核实磁盘后发现 —— **「写入」那一半你 16:24 已经做完了，证据就在 `%APPDATA%\pywebview` 里**（详见下面「好消息」一节）。
> **现在只剩「重开窗口看字回不回得来」这一下，约 30 秒。**

---

## ⚠️ 先别用桌面上那个 EXE 试

`C:\Users\19891\Desktop\FrameCut\FrameCut.exe` 是 **11-09 14:45** 构建的，里面：

| 项 | EXE 里的值 | 源码现值 |
|---|---|---|
| `static/desktop/index.html` | `?v=12` | `?v=16` |
| `desktop.js` / `desktop.css` | 11-09 版 | 11-10 版（含草稿层 + 配音状态栏修复） |
| `desktop.py`（主脚本，打进 PYZ） | **裸 `webview.start()`** | `private_mode=False` |

`desktop.py` 是 `FrameCut.spec` 的 `Analysis(['desktop.py'])` 主脚本，**不能像静态资源那样覆盖热更新**。用旧 EXE 试，结果必然是「字没了」——但那是**假阴性**，只证明旧 EXE 没修，不证明修复无效。

要试旧 EXE 也行，但必须先重新打包（见文末「如果一定要用 EXE」）。

---

## ⭐ 好消息：写入那一半，你已经做完了（2026-11-10 19:45 由施工方核实）

**不用从零做。** 磁盘上已经躺着你那次实验的证据 —— 你在修复提交之后（`08e255c` 是 15:43:35）确实跑过一次源码态 `desktop.py`：

| 时间 | 发生的事 | 怎么核实的 |
|---|---|---|
| 16:24:23 | `%APPDATA%\pywebview` **被创建** | 目录 CreationTime；`private_mode=True` 时根本不会用这个目录 |
| 16:36:12 | 草稿层写入 leveldb（4585 B） | `Default\Local Storage\leveldb\000003.log` |
| 16:36:59 | 日志「使用用户稿子: 52 句 / 1629 字」 | `webui_workspace/framecut.log:17160` |
| 17:07:22 | 关窗（最后一次写盘） | profile 内最晚写入时间 |

**leveldb 里真的有你的数据**（我把值解出来了）：

- `framecut_desktop_draft_v1` = `{"npPlot":"注意看，这个男人叫弗兰克，他正在给仇人收尾。\n\n阿拉巴马乡下……"` ← **就是你那篇《惩罚者》稿子全文**
- `framecut_desktop_adv_v1` = `{"advTarget":"0","advRes":"original","advColor":"native",…}` ← 参数记忆一整套
- `framecut_set_tab` = `voice`

**对照「修复前」**（11-09 那 6 次启动）：6 个 `tmp*/EBWebView` 临时 profile，leveldb 384~403 B，**framecut 键一个都没有**。

**这说明什么**：① 持久目录被用上了（不再走 `tempfile.TemporaryDirectory()`）；② **关窗后目录与内容都还在** —— 如果还是 `private_mode=True`，`clear_user_data()` 会在 17:07 把它 `rmtree` 掉，那个 4585 B 的文件根本不会存在。

**所以只剩最后一步**：重开一次窗口，看稿子回不回得来。

### ⚠️ 但有个坑必须先避开：**端口必须还是 8765**

localStorage 是按 **origin（协议+主机+端口）** 分桶的。我查了 leveldb，里面**只出现过 `http://127.0.0.1:8765` 这一个 origin**：

```
leveldb 里出现过的 origin: ['http://127.0.0.1:8765']
```

而 `desktop.py:51 _pick_port()` 是**优先 8765，被占用就退到 8766/8767**。所以：

> **如果重开时 8765 被别的实例占着，窗口会开到 `8766` → origin 变了 → 读的是另一个空桶 → 稿子必然不在。**
> 那是**假阴性**，不证明修复失败。

**开窗前先确认 8765 空着**（任选其一）：

```cmd
netstat -ano | findstr ":8765 " | findstr LISTENING
```

或让窗口起来后看终端那行 `一帧成片已启动: http://127.0.0.1:8765/...` —— **必须是 8765**；如果是 `端口8766`，先关掉占用 8765 的那个东西再重试。

（我 19:40 核对过：当前 8765/8766/8767 **都空闲**，所以现在直接开就是 8765。）

---

## ✅ 推荐：源码态起窗口（30 秒，不打包）

已核实依赖齐全：`pywebview 6.2.1` + `pythonnet 3.2.1`（系统 Python313），源码静态资源已是 `?v=16`（2026-11-10 19:40 复核：两处相等、8765/8766/8767 均空闲、`desktop.py` 与那个 python.exe 都存在）。

**1. 打开一个普通终端（不要用受限沙箱的终端）**，按你用的终端选**对应那一版**——两版路径写法不同，混用会报「系统找不到指定的路径」。

> 如果你平时就是双击 `C:\Users\19891\Desktop\FrameCut-dev` 里某个 bat / 或直接用 `desktop.py` 起窗口，**那就用你平时那条命令**，不必照抄下面。下面两版只是给「不知道用哪个终端」的情况。

### ✅ CMD（命令提示符，`C:\Users\19891>` 这种提示符）— 用这版

```cmd
cd /d C:\Users\19891\Desktop\FrameCut-dev
"C:\Users\19891\AppData\Local\Programs\Python\Python313\python.exe" desktop.py
```

### Git Bash（`$` 提示符）— 用这版

```bash
cd /c/Users/19891/Desktop/FrameCut-dev
"/c/Users/19891/AppData/Local/Programs/Python/Python313/python.exe" desktop.py
```

> ⚠️ CMD **不认** `/c/...` 这种路径；Git Bash **不认** `C:\...`（反斜杠会被当转义）。
> 2026-11-10 实际踩过：在 CMD 里粘了 Bash 版，两条都报「系统找不到指定的路径」。
> 已验证：`python.exe` 与 `desktop.py` 两条路径真实存在，且该 Python 能 `import webview` / `clr`。

会起一个 FrameCut 桌面窗口 + 8765 服务（端口当前 free；`_pick_port()` 会优先 8765，占用时自动换 8766/8767，不会抢别的实例）。

**2. 第一次开窗，做两件事**（都在「新建项目」页 / 设置页）：

> 由于 **16:24 那次的写入已经在了**，这一步现在只需要**确认还在**，不必重新输入。

- ① 点回**「新建项目」页**（重开时可能停在配音设置页），看**剧情框里有没有字**
- ② 顺手看设置页的**画面理解档位**是否还是你上次选的（不是默认 `balanced`）

**3. 直接关掉窗口**（关窗 = 退出程序），等进程完全退出。

**4. 再跑一次同一条命令，重开窗口。**

**5. 看结果**（同下表）。

| 观察 | 判定 |
|---|---|
| 剧情框里「注意看，这个男人叫弗兰克…」**还在** | ✅ 草稿层 + private_mode 都生效 → **可以发版** |
| 参数预设/档位没回默认 | ✅ v1.4.4 起失效的参数预设/记忆**真的修好了** |
| 剧情框空了 / 预设没了 | ❌ 先排掉两个假阴性（端口是否 8765、是否点回「新建项目」页），都排掉才是**真失败**：别发版，回来查 `storage_path` 与 WebView2 运行时 |
| 窗口根本没起来，终端报 `pythonnet / Win32Exception: 拒绝访问` | ⚠️ 环境限制（与施工方沙箱同款），换一个非受限终端重试；仍是这个错就告诉我，我们换验证路径 |

> **提示**：`%APPDATA%\pywebview` 现在已经存在（13.4 MB，含你的稿子）。所以「重开后有字」这一步是**真正在验读取**，不是碰运气。
> 若**没字**，先按顺序排掉两个假阴性：① **端口不是 8765**（见上一节，最常见）；② 重开时停在配音设置页 —— `framecut_set_tab` 记的是 `voice`，**先点回「新建项目」再看剧情框**。两个都排掉还没字，才是真失败。

**6. 试完把窗口和终端都关掉**，确认 8765 释放（不影响你平时的实例）。

---

## 试完之后

- ✅ **通过** → 告诉我一声，我按终审文档第 5 节给发版动作清单（bump `1.4.28`、changelog 五条转正、独立 release commit、`push.sh` 推 main + tag、`git ls-remote` 核实）。**这些是主人权限，我不会擅自动**。
- ❌ **不通过** → 先别发版，把终端输出贴给我；优先查 `webview.start(private_mode=False)` 是否真的被调用、`storage_path` 是否被覆盖、WebView2 Runtime 版本。
- 无论哪种结果，建议把结论补一句进 `AI_CHANGELOG.md` 首条（「真机已验 / 未验」+ 日期），避免发版后被当成既成事实读。

---

## 其他还需要做什么吗？

**没有别的阻塞项了。** 终审已通过：974/13/0、flake8 0、node 0、上轮意见全闭环、五 commit 与 changelog 齐备。除这条真机实验外，剩下的都是「等你一句话」的发版动作和文档入库决定（我建议三份文档保持 untracked，不入库）。

---

## 附：如果一定要用 EXE 试

需要先重新打包（源码改的是主脚本，无法热更新）：

```cmd
cd /d C:\Users\19891\Desktop\FrameCut-dev
.venv_build\Scripts\python.exe -m PyInstaller FrameCut.spec --noconfirm
```

⚠️ 我查到 `.venv_build` **当前不存在**，所以这条路要先建构建环境，成本明显高于源码态那 30 秒。产物在 `dist/FrameCut/`（~381MB），验证完记得别把 `dist/` 提交进 git。
