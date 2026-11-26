# -*- coding: utf-8 -*-
"""一帧成片 · 桌面版启动器（PyInstaller 打包入口）。

双击 EXE 后的行为：
  1. 起本地服务（127.0.0.1，优先 8765，被占用则自动换空闲端口）
  2. 等服务就绪
  3. 用 Edge 的 --app 模式打开无边框应用窗口（Win10/11 自带 Edge，无需浏览器
     操作；检测不到 Edge 时回退默认浏览器）
  4. 主线程守着服务直到窗口关闭/进程退出

另提供 --selftest：验证打包环境里重依赖（faster-whisper/ctranslate2/sherpa-onnx
等）能否导入，供构建流水线做冒烟检查，不启动服务。
"""
import os
import sys
import socket
import secrets
import threading
import time
import webbrowser

_TOKEN = secrets.token_urlsafe(16)   # 每次启动重新生成：本地路径形态的会话凭证


def _selftest():
    """构建冒烟：确认重依赖能导入、ffmpeg 可执行、桌面窗口组件可用。"""
    import faster_whisper  # noqa: F401
    import ctranslate2  # noqa: F401
    import sherpa_onnx  # noqa: F401
    import soundfile  # noqa: F401
    import numpy  # noqa: F401
    import webview  # noqa: F401  桌面窗口组件（缺了会静默回退网页版）
    import imageio_ffmpeg
    exe = imageio_ffmpeg.get_ffmpeg_exe()
    assert os.path.exists(exe), 'ffmpeg 缺失: ' + exe
    print('SELFTEST OK | ffmpeg =', exe)
    sys.exit(0)


def _port_free(port):
    s = socket.socket()
    try:
        s.bind(('127.0.0.1', port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _pick_port():
    """优先 PORT 环境变量，其次 8765（与网页版一致），被占用则找空闲端口。

    v1.4.100：以前固定 8765/8766/8767，PORT 被忽略——验收时想「另起一份干净
    实例跑一遍」就会和主实例抢端口。webui_server 本来就认 PORT，桌面壳没接上。"""
    try:
        want = int(os.environ.get('PORT') or 0)
    except Exception:
        want = 0
    if want > 0:
        if _port_free(want):
            return want
        print('[启动] PORT=%d 已被占用，回落到自动挑选' % want, flush=True)
    for port in (8765, 8766, 8767):
        if _port_free(port):
            return port
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _wait_ready(port, timeout=60):
    """轮询服务就绪（超时也不放弃启动窗口——加载慢总比白屏好）。"""
    import urllib.request
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen('http://127.0.0.1:%d/' % port, timeout=3) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.5)
    return False


class DesktopApi:
    """暴露给界面 JS 的桌面能力（window.pywebview.api.*）。
    桌面版专属：原生文件对话框、本地路径直连凭证——浏览器里没有这些。"""

    def get_desktop_info(self):
        from app_version import VERSION_LABEL
        return {'token': _TOKEN, 'version': '桌面版 ' + VERSION_LABEL}

    def pick_video(self):
        import webview
        res = webview.windows[0].create_file_dialog(
            webview.OPEN_DIALOG,
            allow_multiple=False,
            file_types=('视频文件 (*.mp4;*.mkv;*.avi;*.mov;*.flv;*.wmv;*.webm;*.m4v;*.ts)',
                        '所有文件 (*.*)'))
        if not res:
            return {}
        path = res[0]
        return {'path': path, 'name': os.path.basename(path)}

    def open_folder(self, rel):
        """在资源管理器中打开并选中成片文件（rel 为 OUTDIR 相对路径）。"""
        import subprocess
        # 【v1.4.7 修的真缺陷】这里原来直接用 webui_server.OUTDIR，但本函数没有
        # import webui_server（main 里那句是 main 的局部变量，不是模块全局），
        # 于是每次调用都抛 NameError；前端 open_folder(...).catch(()=>{}) 又把它
        # 吞了，主人看到的就是「点『打开文件夹』没反应」。改成函数内惰性导入，
        # 与 has_config / migrate_from 保持同一写法（不把 webui_server 提到模块
        # 顶层，否则 --selftest 和冷启动都会被引擎初始化拖慢）。
        import webui_server
        target = os.path.join(webui_server.OUTDIR, str(rel).replace('/', os.sep))
        if os.path.exists(target):
            subprocess.Popen(['explorer', '/select,', target])
        else:
            subprocess.Popen(['explorer', os.path.dirname(target) or webui_server.OUTDIR])
        return {'ok': True}

    def pick_srt(self):
        import webview
        res = webview.windows[0].create_file_dialog(
            webview.OPEN_DIALOG,
            allow_multiple=False,
            file_types=('字幕文件 (*.srt)', '所有文件 (*.*)'))
        if not res:
            return {}
        path = res[0]
        return {'path': path, 'name': os.path.basename(path)}

    def read_text_file(self, path, max_mb=8):
        """读取本地文本文件（桌面版专属：SRT 导入等）。路径须为绝对路径且存在。

        【v1.4.49 编码自适应】字幕站点下载的 srt 大量是 GBK/GB2312/GB18030，
        旧实现固定 utf-8 errors=replace → 官方中文字幕直接乱码（信息在读的那
        一步就丢了，后端解析无法恢复 → 静默退回 ASR 白跑三分钟）。解码顺序
        与 ai_providers.parse_subtitle_file 保持一致：BOM(uft-16) → utf-8 严格
        （utf-8-sig 兼容带/不带 BOM）→ gb18030（GBK/GB2312 的超集）→ 兜底替换。
        """
        path = str(path or '')
        if not os.path.isabs(path) or not os.path.isfile(path):
            return {'ok': False, 'error': '文件不存在'}
        if os.path.getsize(path) > max_mb * 1024 * 1024:
            return {'ok': False, 'error': '文件过大（>' + str(max_mb) + 'MB）'}
        with open(path, 'rb') as f:
            raw = f.read()
        text = None
        if raw[:2] in (b'\xff\xfe', b'\xfe\xff'):
            try:
                text = raw.decode('utf-16')
            except Exception:
                text = None
        for enc in ('utf-8-sig', 'gb18030'):
            if text is None:
                try:
                    text = raw.decode(enc)
                except Exception:
                    text = None
        if text is None:
            text = raw.decode('utf-8', errors='replace')
        return {'ok': True, 'text': text}

    def read_file_b64(self, path, max_mb=24):
        """读取本地二进制文件并 base64 编码（桌面版专属：声音克隆上传参考音频）。"""
        import base64
        path = str(path or '')
        if not os.path.isabs(path) or not os.path.isfile(path):
            return {'ok': False, 'error': '文件不存在'}
        if os.path.getsize(path) > max_mb * 1024 * 1024:
            return {'ok': False, 'error': '文件过大（>' + str(max_mb) + 'MB）'}
        with open(path, 'rb') as f:
            return {'ok': True, 'b64': base64.b64encode(f.read()).decode('ascii')}

    def pick_music(self):
        import webview
        res = webview.windows[0].create_file_dialog(
            webview.OPEN_DIALOG,
            allow_multiple=False,
            file_types=('音频文件 (*.mp3;*.wav;*.m4a;*.flac;*.ogg)', '所有文件 (*.*)'))
        if not res:
            return {}
        path = res[0]
        return {'path': path, 'name': os.path.basename(path)}

    def pick_folder(self):
        """目录选择对话框（升级迁移：选旧版本安装目录）。"""
        import webview
        res = webview.windows[0].create_file_dialog(webview.FOLDER_DIALOG)
        if not res:
            return {}
        return {'path': res[0]}

    def has_config(self):
        """新包是否已有配置（首次启动的旧版本导入横幅据此显示）。

        v1.4.80：配置已随数据目录外置，判据改为**数据根**（打包态
        %LOCALAPPDATA%\\FrameCut），不再是程序目录。"""
        try:
            import webui_server
            return {'ok': True,
                    'has': os.path.isfile(os.path.join(webui_server.DATA_ROOT,
                                                       'ai_config.json'))}
        except Exception as e:
            return {'ok': False, 'error': str(e)[:120]}

    def migrate_from(self, old_root):
        """从旧版本安装目录导入：配置 / 历史 / 成片 / 工作区 / 素材与音乐库，
        models 按情况重建 junction（旧侧是指向别处的 junction）或整体移动（实体目录）。
        在 EXE 里由「升级导入横幅」触发，运行于服务已就绪之后。返回摘要 dict。

        v1.4.80：目标从「程序目录」改为**数据根**（打包态 %LOCALAPPDATA%\\FrameCut），
        与数据外置一致——迁进来的数据此后跟着用户目录走，换 exe 不再丢。"""
        import shutil, subprocess as _sp, json
        import webui_server
        new_here = webui_server.DATA_ROOT
        old_root = str(old_root or '').strip()
        old_int = os.path.join(old_root, '_internal')
        if not os.path.isdir(old_int):
            if os.path.basename(os.path.normpath(old_root)) == '_internal' and os.path.isdir(old_root):
                old_int = old_root
            elif os.path.isfile(os.path.join(old_root, 'FrameCut.exe')):
                old_int = old_root      # 用户直接选了外置后的新式目录（数据就在这层）
            else:
                return {'ok': False, 'error': '所选目录下没有 _internal——请选择旧版 FrameCut 安装目录（含 FrameCut.exe 的那层）'}
        moved, notes = [], []
        os.makedirs(new_here, exist_ok=True)
        # 1) 配置覆盖导入；历史**合并**（2026-11-07 教训：测试时覆盖过真实 history.json
        #    导致索引全丢——历史索引按 file 键去重合并，两侧成片都在时一条不丢）
        src_cfg = os.path.join(old_int, 'ai_config.json')
        if os.path.isfile(src_cfg):
            shutil.copy2(src_cfg, os.path.join(new_here, 'ai_config.json'))
            moved.append('ai_config.json')
        src_hist = os.path.join(old_int, 'history.json')
        if os.path.isfile(src_hist):
            dst_hist = os.path.join(new_here, 'history.json')
            old_items, new_items = [], []
            try:
                old_items = json.load(open(src_hist, encoding='utf-8')) or []
            except Exception:
                old_items = []
            try:
                new_items = json.load(open(dst_hist, encoding='utf-8')) or []
            except Exception:
                new_items = []
            seen = {it.get('file') for it in new_items if isinstance(it, dict)}
            for it in old_items:
                if isinstance(it, dict) and it.get('file') and it['file'] not in seen:
                    new_items.append(it)
                    seen.add(it['file'])
            new_items.sort(key=lambda x: x.get('time', ''), reverse=True)
            json.dump(new_items, open(dst_hist, 'w', encoding='utf-8'), ensure_ascii=False)
            moved.append('history.json（合并 %d+%d）' % (len(old_items), len(new_items)))
        # 2) 数据目录：新侧已有则递归并入（不覆盖同名），没有则整体复制
        def _merge_tree(src, dst):
            cnt = 0
            for root, _dirs, files in os.walk(src):
                rel = os.path.relpath(root, src)
                droot = dst if rel == '.' else os.path.join(dst, rel)
                os.makedirs(droot, exist_ok=True)
                for f in files:
                    s2, d2 = os.path.join(root, f), os.path.join(droot, f)
                    if os.path.exists(d2):
                        continue
                    shutil.copy2(s2, d2)
                    cnt += 1
            return cnt

        for dn in ('webui_output', 'webui_workspace', 'material_library', 'music_library'):
            src = os.path.join(old_int, dn)
            if not os.path.isdir(src):
                continue
            dst = os.path.join(new_here, dn)
            if os.path.isdir(dst):
                cnt = _merge_tree(src, dst)
                if cnt:
                    moved.append('%s（并入 %d 项）' % (dn, cnt))
            else:
                shutil.copytree(src, dst)
                moved.append(dn)
        # 3) models：junction → 重建；实体目录 → 移动/复制（大，同卷改名瞬间完成）
        # v1.4.80 修已知缺口：旧逻辑「新侧 models 已存在就整段跳过」——用户先点过
        # 一次模型下载就会生成 dst_models，此后 models 永不再迁（GB 级权重白丢）。
        # 改为：新侧不存在→移动/junction（快）；已存在→按文件合并（只补缺不覆盖）。
        src_models = os.path.join(old_int, 'models')
        dst_models = os.path.join(new_here, 'models')
        if os.path.isdir(src_models):
            if os.path.exists(dst_models):
                cnt = _merge_tree(src_models, dst_models)
                if cnt:
                    moved.append('models（并入 %d 项，未覆盖同名）' % cnt)
            else:
                target = None
                try:
                    target = os.readlink(src_models)   # junction 可读；实体目录抛 OSError
                except OSError:
                    target = None
                if target:
                    _sp.run(['cmd', '/c', 'mklink', '/J', dst_models, target],
                            capture_output=True, text=True)
                    if os.path.isdir(dst_models):
                        moved.append('models（junction → %s）' % target)
                    else:
                        notes.append('models junction 重建失败，请手动 mklink /J')
                else:
                    try:
                        os.rename(src_models, dst_models)
                        moved.append('models（整体移动）')
                        notes.append('旧版目录的 models 已移至新版；旧版再打开需重新下载模型')
                    except OSError:
                        shutil.copytree(src_models, dst_models)
                        moved.append('models（跨盘复制，GB 级需等待）')
        return {'ok': True, 'moved': moved, 'notes': notes}


def _launch_app_window(url):
    """优先 Edge --app 模式（无地址栏的独立应用窗口）；回退默认浏览器。"""
    # 【v1.4.7 修】本函数用了 subprocess 却没导入（模块顶层没导入它），
    # NameError 被下面的 except Exception 吃掉，于是 --app 窗口永远不生效、
    # 静默退回默认浏览器（带地址栏，不像应用）。补函数内导入，保持懒加载风格。
    import subprocess
    candidates = []
    pf86 = os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)')
    pf = os.environ.get('ProgramFiles', r'C:\Program Files')
    candidates.append(os.path.join(pf86, 'Microsoft', 'Edge', 'Application', 'msedge.exe'))
    candidates.append(os.path.join(pf, 'Microsoft', 'Edge', 'Application', 'msedge.exe'))
    local = os.environ.get('LOCALAPPDATA')
    if local:
        candidates.append(os.path.join(local, 'Google', 'Chrome', 'Application', 'chrome.exe'))
    for exe in candidates:
        if os.path.exists(exe):
            try:
                subprocess.Popen([exe, '--app=' + url, '--window-size=1440,900'],
                                 close_fds=True)
                return 'app-window'
            except Exception:
                pass
    webbrowser.open(url)
    return 'browser'


def _calc_window_geometry(screen_w, screen_h, screen_x=0, screen_y=0):
    """按主屏分辨率算桌面窗口的 (width, height, x, y)：自适应比例 + 工作区居中。

    【为什么不能写死 1440×900 且不给 x/y】主人实报「窗口不在正中间、不自适应
    本机分辨率和比例」：旧代码不传 x/y 时 Windows 上按系统默认位置摆（偏右下
    的级联位，不居中）；尺寸写死则在 2K/4K 屏上偏小、1080p 笔记本上 900 高
    被任务栏顶出可视区。规则：
      · 尺寸 = 主屏的 85%（宽高同比例缩，2K/4K/1080p 观感一致）；
      · 高度上限 = 屏高 − 80（任务栏余量），宽度上限 = 屏宽 − 40；
      · 下限 = 1100×700（正常桌面都放得下）；极小屏放不下 min 就贴屏上限，
        绝不让窗口超出屏幕；
      · x/y = 主屏起点 + 工作区（屏高减任务栏）居中偏移。
    拿不到屏幕信息（screen_w/h 非正数）返回 None，调用方退回系统默认摆放。
    """
    sw, sh = int(screen_w or 0), int(screen_h or 0)
    if sw <= 0 or sh <= 0:
        return None
    avail_w, avail_h = max(1, sw - 40), max(1, sh - 80)
    width = min(max(int(sw * 0.85), 1100), avail_w)
    height = min(max(int(sh * 0.85), 700), avail_h)
    width, height = min(width, avail_w), min(height, avail_h)
    x = int(screen_x or 0) + max(0, (sw - width) // 2)
    y = int(screen_y or 0) + max(0, (avail_h - height) // 2)
    return width, height, x, y


def _fix_webview2_runtime():
    """v1.4.81：WebView2 目录自愈——注册表版本与本机实际目录不符时自动纠正。

    【为什么需要】2026-11-13 真机实测：注册表 `EdgeUpdate\\Clients\\{F3017226…}` 的
    `pv` 写 156.0.4314.50，但 Application 目录下只有 157.0.4341.42（156 已被清掉）。
    WebView2 加载器按注册表找 156 → 「Couldn't find a compatible Webview2 Runtime」→
    窗口起不来（**但服务线程照常跑、8765 照样监听，所以看起来像"启动成功"**）。
    这类错配常由清理软件/更新中断造成，改注册表要管理员权限、用户不一定给。

    【修法】pywebview 支持 `WEBVIEW2_BROWSER_EXECUTABLE_FOLDER` 环境变量直接指定
    运行时目录（已实测能绕过注册表错配让窗口正常起）。这里在**当前进程内**探测
    Application 下实际存在的最高版本目录并设置该变量——不改系统、不要权限。
    取不到目录（WebView2 真没装）就什么都不做，让 pywebview 走它自己的错误路径。
    """
    if os.environ.get('WEBVIEW2_BROWSER_EXECUTABLE_FOLDER'):
        return ''                     # 用户/上层已指定，尊重
    roots = [
        os.path.join(os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)'),
                     'Microsoft', 'EdgeWebView', 'Application'),
        os.path.join(os.environ.get('ProgramFiles', r'C:\Program Files'),
                     'Microsoft', 'EdgeWebView', 'Application'),
    ]
    best, best_key = '', None
    for root in roots:
        try:
            names = os.listdir(root)
        except OSError:
            continue
        for n in names:
            # 只认「纯数字点分」版本目录，且必须真有 msedgewebview2.exe
            parts = n.split('.')
            if len(parts) < 3 or not all(p.isdigit() for p in parts[:3]):
                continue
            exe = os.path.join(root, n, 'msedgewebview2.exe')
            if not os.path.isfile(exe):
                continue
            try:
                key = tuple(int(p) for p in parts[:4])
            except ValueError:
                continue
            if best_key is None or key > best_key:
                best, best_key = os.path.join(root, n), key
    if best:
        os.environ['WEBVIEW2_BROWSER_EXECUTABLE_FOLDER'] = best
        print('[WebView2] 使用运行时目录：%s' % best, flush=True)
    else:
        # 找不到也如实说（排障时需要知道探测扫了哪些根、有没有目录）
        print('[WebView2] 未找到可用运行时（搜索根：%s）' % ' | '.join(roots), flush=True)
    return best


def _run_desktop_window(url):
    """原生桌面窗口（pywebview，Windows 用 Edge WebView2 渲染）。
    关闭窗口 = 退出程序。返回 True=正常走完；False=环境不支持，调用方回退。"""
    try:
        import webview
    except Exception as e:
        print('pywebview 不可用（%s），回退浏览器。' % e)
        return False
    # v1.4.81：WebView2 运行时目录已在 main() 入口统一设好（覆盖所有启动路径），
    # 此处不再重复调用。
    # 【曾犯的错】这里曾写死网页版根地址 '/'——EXE 打开的是网页版而非桌面 UI
    # （主人实测抓到）。必须加载调用方传入的桌面 UI 地址。
    # 【必须挂 js_api】DesktopApi 从 1c2ed6b 引入那天起就只定义了类、从未挂到窗口，
    # 于是 window.pywebview 有对象但 window.pywebview.api.get_desktop_info 永远不存在：
    # 状态栏恒显示「● 桥连接中…」，原生选片/打开文件夹/会话令牌全部失效（选 20 分钟片
    # 会退化成上传 5GB）。这里必须实例化，不能只 import 类。
    # 【v1.4.43 居中+自适应】按主屏分辨率算窗口几何（85% 比例 + 工作区居中），
    # 不再写死 1440×900、不再让系统随机摆位。screens 取不到/异常时退回旧行为。
    _w, _h, _x, _y = 1440, 900, None, None
    _min = (1100, 700)
    try:
        _scr = (getattr(webview, 'screens', None) or [None])[0]
        _geom = _calc_window_geometry(getattr(_scr, 'width', 0), getattr(_scr, 'height', 0),
                                      getattr(_scr, 'x', 0), getattr(_scr, 'y', 0))
        if _geom:
            _w, _h, _x, _y = _geom
            # 极小屏：min_size 不许比窗口还大，否则 winforms 会把窗口顶出屏幕
            _min = (min(1100, _w), min(700, _h))
    except Exception:
        pass
    webview.create_window('一帧成片', url, width=_w, height=_h, x=_x, y=_y,
                          min_size=_min, js_api=DesktopApi())
    # 【必须关掉 private_mode，否则 localStorage 不跨重启】pywebview 默认
    # private_mode=True，winforms.init_storage() 只在 `not private_mode or storage_path`
    # 时才用持久目录 %APPDATA%\pywebview，否则 cache_dir = tempfile.TemporaryDirectory().name
    # ——每次启动一个全新随机临时目录，且 edgechromium 在关窗时 rmtree 它。
    # 结果是 localStorage（剧情稿草稿 framecut_desktop_draft_v1、参数记忆
    # framecut_desktop_adv_v1、参数预设 framecut_param_presets）**全部不跨重启**，
    # 用户下次开窗一切归零。磁盘旁证：%APPDATA%\pywebview 与 %LOCALAPPDATA%\pywebview
    # 都不存在，而 %LOCALAPPDATA%\Temp 下有 6 个 tmp*/EBWebView 临时 profile
    # （BrowserMetrics 里含字面量 FrameCut.exe），每个 leveldb 都是「Creating DB since
    # it was missing.」的空库 → 从未以保留存储模式跑过。
    # 这里没有安全损失：数据只落在本机 %APPDATA%，服务只监听 127.0.0.1，且会话令牌
    # （_TOKEN）每次启动重新生成、经 js_api 下发，并不依赖 localStorage。
    webview.start(private_mode=False)   # 阻塞直到窗口关闭
    return True


def main():
    if '--selftest' in sys.argv:
        _selftest()
    # 【v1.4.81】WebView2 运行时目录统一在入口设置，覆盖所有启动路径（含浏览器回退）。
    # os.environ 在进程内对 ucrtbase 的 getenv 立即生效，无需外部预先 export。
    # 注意：pythonnet 的 CLR 加载失败与本变量无关，其根因见 AI_CHANGELOG v1.4.80-b
    # （打包依赖 librosa 拖入 numba/llvmlite 原生 DLL、CI 3.11 收集不全）。
    try:
        _fix_webview2_runtime()
    except Exception as _e:
        print('[WebView2] 运行时探测跳过：%s' % str(_e)[:120], flush=True)
    import webui_server as S   # 打包入口：导入即初始化全部引擎层
    S.set_desktop_token(_TOKEN)   # 本地路径直连的会话凭证（网页模式无此令牌）

    port = _pick_port()
    url = 'http://127.0.0.1:%d/static/desktop/index.html' % port
    t = threading.Thread(target=S.start_server, args=(port, False), daemon=True)
    t.start()
    ready = _wait_ready(port)
    print('一帧成片已启动: %s (%s, 就绪=%s)' % (url, '8765' if port == 8765 else '端口%d' % port, ready))
    if _run_desktop_window(url):
        return
    # 兜底路径（浏览器打开）没有 js_api：令牌不生效，本地路径形态被拒（安全设计）
    # 回退：Edge --app 独立窗口 → 再不行默认浏览器
    _launch_app_window(url)
    try:
        t.join()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    # v1.4.78 模型中心·配音权重下载：打包版用 EXE 自举一个下载子进程
    # （进程内 huggingface_hub 已随包，不用另外找 Python）；取消 = 杀进程，
    # snapshot_download 自带断点续传。守卫必须在 main() 之前——子进程
    # 不开窗口、不起服务，只下载完就退出。
    if len(sys.argv) >= 3 and sys.argv[1] == '--tts2-dl-worker':
        import tts2_models as _t2m
        sys.exit(_t2m.dl_worker_main(sys.argv[2]))
    main()
