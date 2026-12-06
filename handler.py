# -*- coding: utf-8 -*-
"""HTTP 服务层（batch4-3.3 由 webui_server.py 拆出，符号与拆分前等价）。

约定（与 workflows.py 相同）：
- 宿主（webui_server）的模块级符号（dispatch_* 调度 / PROGRESS / 目录常量 /
  上传与历史等）一律经 `_w.<符号>` 在调用时解析——测试对 `webui_server.<符号>`
  的 monkeypatch、conftest 的 OUTDIR/HISTORY_PATH 隔离改写因此继续生效；
- 本层公共符号在文件末尾注入回宿主命名空间，`webui_server.Handler` /
  `webui_server.start_server` 等旧入口不变。
"""
import threading as _threading
import atexit
import base64
import json
import os
import random
import re
import shutil
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_HERE = os.path.dirname(os.path.abspath(__file__))
_HOST_FILE = os.path.join(_HERE, 'webui_server.py')


def _host():
    """宿主模块引用：正常导入时宿主已在 sys.modules（本层只在调用时取属性，
    部分初始化也安全）；`python webui_server.py` 直启时宿主注册名是 __main__，
    按文件路径匹配；standalone 导入本模块时完整导入宿主。"""
    m = sys.modules.get('webui_server')
    if m is not None:
        return m
    m = sys.modules.get('__main__')
    if m is not None and os.path.abspath(getattr(m, '__file__', '')) == _HOST_FILE:
        return m
    import webui_server
    return webui_server


_w = _host()




# ---------------------------------------------------------------------------
# 错误体验 (P0-first) — 统一分类 + 翻译：[P0 toast 升级]
# ---------------------------------------------------------------------------
# 后端所有 self._send(5xx, {'ok':False,'error':str(e)}) 这类调用，全部改走 _send_err(...)
# 前端 ERR_RULES 在收到 error_kind 后渲染「人话 + 修复指引」toast，不再 alert 乱码。
_ERROR_KIND_RULES = [
    # (regex, kind) — 命中第一个匹配的；kind 必须与前端 ERR_RULES 一致
    (re.compile(r'\berrno 2\b|no such file|找不到|系统找不到指定的路径|file not found', re.I), 'path'),
    (re.compile(r'\berrno 28\b|no space|disk full|磁盘|空间不足', re.I), 'disk'),
    (re.compile(r'timed out|timeout|超时', re.I), 'timeout'),
    (re.compile(r'connection refused|connectionerror|unauthorized|api[_-]?key|401|403|429|ssl|proxy|网络连接|certificate|远程拒绝|网络断开', re.I), 'net'),
    (re.compile(r'permission|access is denied|\berrno 13\b|拒绝访问', re.I), 'perm'),
    (re.compile(r'显存|cuda out of memory|oom|cublas', re.I), 'oom'),
    (re.compile(r'model not found|no such model|whisper|ollama|qwen|未下载|未部署|未就绪', re.I), 'model'),
    (re.compile(r'ffmpeg|exit code|invalid data|no such filter|moov atom', re.I), 'frame'),
    (re.compile(r'字体|font|cjk|glyph|豆腐', re.I), 'font'),
    (re.compile(r'并发上限|已达上限|queue is full|too many|已有任务', re.I), 'busy'),
]


def _classify_exception(e, fallback='other'):
    """把任意异常字符串化后归到 ERR_RULES 的 kind。

    用法：
        kind, message = _classify_exception(e)
        self._send_err(500, kind, message, stage='配音', detail=str(e))
    """
    raw = str(e) if e is not None else ''
    msg = raw[:300] if raw else '未知错误'
    for r, k in _ERROR_KIND_RULES:
        if r.search(raw):
            return k, msg
    return fallback, msg


def _http_status_for_kind(kind):
    """根据错误种类映射 HTTP 状态码（前端已分类，不需要翻译的 200 也行，
    但 5xx 让反向代理 / 监控更清晰）。"""
    return 400 if kind in ('path', 'disk', 'perm', 'model', 'busy') else 500


# ---------------------------------------------------------------------------
# 本地 HTTP 服务 + 图形化前端
# ---------------------------------------------------------------------------
MIME = {
    '.html': 'text/html; charset=utf-8', '.js': 'application/javascript; charset=utf-8',
    '.css': 'text/css; charset=utf-8', '.png': 'image/png', '.mp4': 'video/mp4',
    '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
    # 音频：配音试听（/media/_tts_test/sample.mp3）与配音片段走 /media 时
    # 缺 MIME 会退化成 application/octet-stream，<audio> 在部分浏览器上拒绝播放
    '.mp3': 'audio/mpeg', '.wav': 'audio/wav', '.m4a': 'audio/mp4',
    '.mp4': 'video/mp4', '.srt': 'text/plain; charset=utf-8', '.webm': 'video/webm',
}


# ---------------------------------------------------------------------------
# CSP（内容安全策略）：收紧前端 innerHTML 手拼带来的 XSS 面（task #21）
#
# 前端历史包袱是大量 inline onclick / inline style，故 script-src / style-src 必须
# 放行 'unsafe-inline'（改成 nonce/hash 需全量重写事件绑定，属于待专项重构项）。
# 真正的收益在：
#   · connect-src 'self' —— app.js 全部请求都是同源 /api、/media（已核实无任何外部
#     fetch/XHR/WebSocket），因此堵住「注入脚本把数据外传到外网」这类最实质的危害；
#   · object-src 'none' / frame-src 'self' / base-uri 'self' / frame-ancestors 'self'
#     —— 封杀 <object> 插件执行、外部框架嵌套与 base 劫持。
# style-src / font-src 放行 Google Fonts：index.html 直接引用 fonts.googleapis.com
# 的样式表与 fonts.gstatic.com 字体文件，收紧会导致字体加载失败（UI 降级）。
# img/media 放行 data:/blob:：封面预览与本地文件预览用 data URI / ObjectURL。
# ---------------------------------------------------------------------------
CSP_POLICY = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src 'self' data: https://fonts.gstatic.com; "
    "img-src 'self' data: blob:; "
    "media-src 'self' data: blob:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "frame-src 'self'; "
    "frame-ancestors 'self'; "
    "base-uri 'self'"
)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, content, ctype='text/plain; charset=utf-8', extra=None):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(content)))
        # 页面与静态资源禁止缓存：前端更新后浏览器必须拉最新版，
        # 否则旧缓存的 index.html/app.js 会与新后端接口错位（本机单用户场景无性能顾虑）。
        # v1.4.68：JSON 接口用 no-store——no-cache 只要求「复用前校验」，而没有
        # ETag/Last-Modified 时浏览器会启发式复用，于是 /api/storage 会返回上一次
        # 的磁盘扫描结果（实测：配置刚从关改成开，面板仍显示旧值）。
        self.send_header('Cache-Control',
                         'no-store' if ctype.startswith('application/json') else 'no-cache')
        # 禁止 MIME 嗅探：否则上传的 .html 素材被当成 text/html 在同源下执行（存储型 XSS）
        self.send_header('X-Content-Type-Options', 'nosniff')
        # CSP：收紧 XSS 面（详见上方 CSP_POLICY 说明）。对 /media、JSON 等非文档响应
        # 浏览器会忽略该头，故统一发送既简洁又无害；生效策略由 HTML 文档响应携带。
        self.send_header('Content-Security-Policy', CSP_POLICY)
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(content)
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
            pass  # 客户端已断开（刷新页面/取消请求），正常情况，不报错

    def _send_err(self, code, kind, msg, *, stage=None, detail=None, jump=None, hint=None):
        """统一错误响应（前端 ERR_RULES 按 kind 命中并渲染「人话 + 修复建议」toast）。

        同时保留顶级 `error` 键以兼容尚未升级的前端调用方。
        """
        body = {'ok': False, 'error': msg, 'error_kind': kind}
        if stage:  body['error_stage']  = stage
        if detail: body['error_detail'] = detail
        if jump:   body['jump']         = jump
        if hint:   body['hint']         = hint
        self._send(code, json.dumps(body, ensure_ascii=False).encode('utf-8'), 'application/json')

    def _send_file(self, full, ctype, attachment=False):
        """流式发送文件，支持 HTTP Range（视频跳转/拖拽进度必须）。

        旧实现不支持 Range：浏览器 video.currentTime 跳转时发 Range 请求，
        服务器返回完整 200，浏览器无法 seek，视频只能从头播放。"""
        size = os.path.getsize(full)
        range_header = self.headers.get('Range')
        if range_header and range_header.startswith('bytes='):
            # 解析 Range: bytes=start-end
            try:
                rng = range_header[6:].split('-')
                start = int(rng[0]) if rng[0] else 0
                end = int(rng[1]) if len(rng) > 1 and rng[1] else size - 1
                if start >= size:
                    self.send_response(416)
                    self.send_header('Content-Range', 'bytes */%d' % size)
                    self.end_headers()
                    return
                end = min(end, size - 1)
                length = end - start + 1
                self.send_response(206)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(length))
                self.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, size))
                self.send_header('Accept-Ranges', 'bytes')
                self.send_header('Cache-Control', 'no-cache')
                self.send_header('X-Content-Type-Options', 'nosniff')
                # CSP 必须挂在真正承载文档的响应上：首页 index.html 走 _send_file 而非 _send，
                # 只在 _send 里加则策略根本不会生效（浏览器只认文档响应的 CSP）。
                # 【2026-11-07】Range 路径同样必须带 no-cache：曾漏掉导致浏览器缓存旧版
                # index.html——代码更新后用户界面不更新（按钮/新功能消失，真机实测）。
                self.send_header('Cache-Control', 'no-cache')
                self.send_header('Content-Security-Policy', CSP_POLICY)
                if attachment:
                    self.send_header('Content-Disposition',
                                     _content_disposition(os.path.basename(full)))
                self.end_headers()
                with open(full, 'rb') as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(1 << 20, remaining))
                        if not chunk:
                            break
                        try:
                            self.wfile.write(chunk)
                        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
                            break  # 客户端断开，停止发送
                        remaining -= len(chunk)
                return
            except Exception:
                pass  # Range解析失败，回退完整发送
        # 无 Range 或解析失败：完整发送
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(size))
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('X-Content-Type-Options', 'nosniff')
        # 同上：HTML 文档由 _send_file 发出，CSP 必须在这里也带一份
        self.send_header('Content-Security-Policy', CSP_POLICY)
        if attachment:
            self.send_header('Content-Disposition',
                             _content_disposition(os.path.basename(full)))
        self.end_headers()
        with open(full, 'rb') as f:
            shutil.copyfileobj(f, self.wfile, 1 << 20)

    def _read_json(self, length, max_len=300 * 1024 * 1024):
        """按 Content-Length 分块读取并解析 JSON 请求体。
        超过 max_len 时也必须把请求体读完（排空）再返回 None——提前关连接的话，
        客户端还在发送会收到 WinError 10053 连接中断，看不到友好的「请求过大」。
        用 list 收集 + b''.join 一次拼接：旧写法 raw += chunk 是 O(n²) 拷贝，大文件上传显著变慢。"""
        if length <= 0:
            return {}
        if length > max_len:
            remaining = length
            try:
                while remaining > 0:
                    chunk = self.rfile.read(min(4 * 1024 * 1024, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            except Exception:
                pass
            return None
        parts = []
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            parts.append(chunk)
            remaining -= len(chunk)
        raw = b''.join(parts)
        return json.loads(raw.decode('utf-8'))



    def _spawn(self, fn, req):
        """登记一个后台任务并启动线程，返回 runid 供前端轮询。
        每个任务拥有独立的 run_dir（OUTDIR/runid-时间戳），产物互不干扰；并把 runid 绑定到
        任务线程的 TLS，使 ffmpeg_run 能注册进程并响应「取消」。
        并发上限见 _TASK_SEM：拿不到名额直接拒绝（do_POST 会把这句原样显示给用户）。"""
        # 用户明确要求：出稿及其他后台启动按钮都自动唤起 Ollama。
        # 这里只启动服务，绝不安装程序或拉模型；后台发起避免拖住 HTTP 响应。
        try:
            _w.ensure_ollama_service_async()
        except Exception:
            pass
        # 非阻塞取名额：满了就加入排队队列，前面的跑完自动开始下一个
        if not _w._TASK_SEM.acquire(blocking=False):
            # 加入排队队列
            runid = 'run-%d' % next(_w._RUN_CTR)
            run_dir = os.path.join(_w.OUTDIR, '%s-%s' % (runid, time.strftime('%Y%m%d-%H%M%S')))
            os.makedirs(run_dir, exist_ok=True)
            queue_pos = len(_w._TASK_QUEUE) + 1
            prog = {'phase': '排队中（前面还有%d个任务）' % queue_pos, 'pct': 0, 'done': False,
                    'runid': runid, 'run_dir': run_dir, 'queued': True,
                    'queued_at': time.strftime('%Y-%m-%dT%H:%M:%S')}
            _w.PROGRESS[runid] = prog
            _evict_finished_progress(keep=100)
            with _w._TASK_QUEUE_LOCK:
                _w._TASK_QUEUE.append((fn, req, runid, run_dir, prog))
                _w._persist_queue_unlocked()
            print(f'[DIAG] 任务加入排队: {runid}，队列长度={len(_w._TASK_QUEUE)}')
            return runid
        try:
            runid = 'run-%d' % next(_w._RUN_CTR)
            # 目录名带时间戳：服务重启后 runid 从 1 重新计数会复用 run-N 名字，
            # 否则新任务会写进旧目录覆盖成片，历史记录（⑨记录）也随之指向错误文件
            run_dir = os.path.join(_w.OUTDIR, '%s-%s' % (runid, time.strftime('%Y%m%d-%H%M%S')))
            os.makedirs(run_dir, exist_ok=True)
            prog = {'phase': '排队', 'pct': 0, 'done': False, 'runid': runid, 'run_dir': run_dir}
            _w.PROGRESS[runid] = prog
            _evict_finished_progress(keep=100)

            def _runner():
                nonlocal prog
                _w._TLS.runid = runid
                _w._bump_task_running(1)   # 真实推理探针据此停手（见 webui_server 定义处）
                # 清掉上一次任务锁定的配音引擎：每个任务重新选，避免沿用旧音色
                try:
                    del _w._TLS.tts_engine
                except Exception:
                    pass
                # 保存活动任务状态（崩溃恢复用）
                _w._save_active_task(runid, phase=prog.get('phase',''), pct=prog.get('pct',0),
                                     run_dir=run_dir, task_type=getattr(fn, '__name__', 'unknown'))
                # 监听prog变化，实时更新活动任务状态
                class _ProgProxy(dict):
                    def __setitem__(self, k, v):
                        super().__setitem__(k, v)
                        if k in ('phase', 'pct'):
                            _w._save_active_task(runid, phase=self.get('phase',''), pct=self.get('pct',0),
                                                 run_dir=run_dir, task_type=getattr(fn, '__name__', 'unknown'))
                prog = _ProgProxy(prog)
                _w.PROGRESS[runid] = prog  # PROGRESS也指向proxy，前端轮询能看到更新
                try:
                    # 出稿点击后给服务一个就绪窗口，避免本地模型在 11434 尚未监听时
                    # 抢先请求。服务已运行或未安装都会立即返回，不触发安装/下载。
                    try:
                        _w.ensure_ollama_service(wait=True, timeout=30)
                    except Exception:
                        pass
                    fn(req, prog)
                    # 成功收尾才署名：失败的视频不会流出去，也就没有署名义务
                    # （各 dispatch_* 自己吞异常，失败态只能靠 prog['error'] 判断）
                    if not prog.get('error'):
                        _w._finish_task_credits(req, prog)
                except _w.AbortError:
                    prog['done'] = True
                    prog['aborted'] = True
                    prog['error'] = '已取消（用户中断）'
                except Exception as e:
                    _w.fail_task(prog, e)
                finally:
                    _w._bump_task_running(-1)
                    _w._clear_active_task()   # 任务结束，清除活动状态
                    _w._TASK_SEM.release()   # 无论成功/失败/取消都必须归还名额
                    # 失败/取消的任务：回收 run_dir 里的源片副本与中间物
                    # （实测 20 分钟视频的 src 副本 816MB，失败后没人回收 → 越攒越多）
                    if prog.get('error') or prog.get('aborted'):
                        try:
                            _w.cleanup_failed_run(run_dir)
                        except Exception:
                            pass
                    # 启动排队中的下一个任务
                    _w._start_next_queued()

            _threading.Thread(target=_runner, daemon=True).start()
        except Exception:
            _w._TASK_SEM.release()   # 建目录/登记失败时别把名额漏掉
            raise
        return runid

    # ==================== HTTP 路由处理器 ====================
# 每个方法体与拆分前 do_GET/do_POST 内对应分支逐字一致（仅缩进变化），
# 新增端点时：加一个 _get_/_post_ 方法 + 在下方路由表登记一行即可。

    def _get_index(self):
        idx = os.path.join(_w.STATIC_DIR, 'index.html')
        if os.path.exists(idx):
            self._send_file(idx, 'text/html; charset=utf-8')
        else:
            self._send(500, '前端文件缺失：请确保 static/ 目录存在'.encode('utf-8'), 'text/html; charset=utf-8')

    def _get_static_files(self):
        path = _w.urlparse(self.path).path
        name = path[len('/static/'):].split('?')[0]
        # 支持子目录（桌面版 UI 在 static/desktop/ 下），同时保留防穿越：
        # 规范化后必须仍在 static 目录内，否则 404（拒绝 ../ 等目录逃逸）
        name = name.replace(chr(92), '/').lstrip('/')
        full = os.path.normpath(os.path.join(_w.STATIC_DIR, name))
        if not full.startswith(os.path.normpath(_w.STATIC_DIR) + os.sep):
            self._send(404, b'not found')
            return
        if os.path.isfile(full):
            ext = os.path.splitext(full)[1].lower()
            self._send_file(full, MIME.get(ext, 'application/octet-stream'))
            return
        self._send(404, b'not found')

    def _get_media_files(self):
        path = _w.urlparse(self.path).path
        # v1.4.63：解码百分号编码，支持中文文件名（与 /material_lib 路由同款、仍在
        # _safe_join 防穿越内）；ASCII 文件名解码后不变，无回归。
        name = _w.unquote(path[len('/media/'):].split('?')[0])
        # 只服务 OUTDIR（成片/中间产物）。
        # 【安全修复】旧实现会回退到项目根 HERE —— /media/ai_config.json 可无鉴权
        # 读出明文 API Key，/media/webui_server.py 与 /media/.git/config 同样可读。
        # 实测确认可泄露，且 HOST=0.0.0.0（Docker）时局域网内任何人可拿。
        # 内置图片（img1~4.png）由后端按本地路径直接交给 ffmpeg，不经 /media/，删除回退无影响。
        full = _w._safe_join(_w.OUTDIR, name)
        if full:
            ext = os.path.splitext(full)[1].lower()
            self._send_file(full, MIME.get(ext, 'application/octet-stream'))
            return
        self._send(404, b'not found')

    def _get_music_lib_files(self):
        path = _w.urlparse(self.path).path
        name = path[len('/music_lib/'):].split('?')[0]
        full = _w._safe_join(_w.MUSIC_DIR, name)
        if full:
            self._send_file(full, MIME.get('.mp3', 'audio/mpeg'))
            return
        self._send(404, b'not found')

    def _get_music_search(self):
        q = _w.parse_qs(_w.urlparse(self.path).query).get('q', [''])[0]
        self._send(200, json.dumps({'ok': True, 'results': _w.search_catalog(q)}).encode('utf-8'),
                   'application/json')

    def _get_music_use(self):
        q = _w.parse_qs(_w.urlparse(self.path).query).get('id', [None])[0]
        if not q:
            self._send(200, json.dumps({'ok': False, 'error': '缺少 id'}).encode('utf-8'), 'application/json')
            return
        try:
            p = _w.download_catalog(q)
            self._send(200, json.dumps({'ok': True, 'file': os.path.basename(p),
                                        'url': '/music_lib/' + os.path.basename(p),
                                        'path': p}).encode('utf-8'),
                       'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _get_material_list(self):
        self._send(200, json.dumps({'ok': True, 'items': _w.material_list()}).encode('utf-8'),
                   'application/json')

    def _get_material_lib_files(self):
        path = _w.urlparse(self.path).path
        name = _w.unquote(path[len('/material_lib/'):].split('?')[0])
        full = _w._safe_join(_w.MATERIAL_DIR, name)
        if full:
            # 【安全修复】素材库接受任意扩展名上传，若按 MIME 返回 text/html，
            # 上传的 .html 会在 http://localhost:8765 同源下执行 —— 后端无鉴权，
            # 脚本可直接调 /api/ai/config、/api/history/clear（存储型 XSS）。
            # 统一以附件下载方式返回，浏览器不会把它当页面渲染。
            self._send_file(full, 'application/octet-stream', attachment=True)
            return
        self._send(404, b'not found')

    def _get_bili_search(self):
        kw = _w.parse_qs(_w.urlparse(self.path).query).get('kw', [''])[0].strip()
        if not kw:
            self._send(200, json.dumps({'ok': False, 'error': '缺少关键词'}).encode('utf-8'), 'application/json')
            return
        try:
            res = _w.bili_search(kw, 8)
            self._send(200, json.dumps({'ok': True, 'results': res}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)[:180]}).encode('utf-8'), 'application/json')

    def _get_bili_status(self):
        self._send(200, json.dumps({'ok': True, **_w.BILI_PULL}).encode('utf-8'), 'application/json')

    def _get_tts_reset(self):
        try:
            _w._EDGE_STATE.update(fails=0, dead_until=0.0, reason='')
            # 同时清除TLS引擎锁定，下次配音重新选择最优引擎
            try:
                if hasattr(_w._TLS, 'tts_engine'):
                    delattr(_w._TLS, 'tts_engine')
            except Exception:
                pass
            self._send(200, json.dumps({'ok': True, 'msg': '配音引擎已重置，edge-tts熔断已解除'}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _get_tts_recent(self):
        try:
            import glob as _glob
            # 先筛「含 tts_state.json 的任务目录」再按时间取前 20 —— 曾按目录
            # mtime 排序后取前 20 才筛：webui_output 里 progress_state.json（每次
            # 轮询都刷新 mtime）、上传暂存、试听缓存等杂物会把真正的任务目录
            # 挤出前 20，恢复列表永远为空（2026-11-06 主人实测「恢复不到」）。
            task_dirs = [d for d in _glob.glob(os.path.join(_w.OUTDIR, '*'))
                         if os.path.isdir(d) and os.path.exists(os.path.join(d, 'tts_state.json'))]
            task_dirs.sort(key=os.path.getmtime, reverse=True)
            recent = []
            for d in task_dirs[:20]:
                import json as _j
                try:
                    st = _j.load(open(os.path.join(d, 'tts_state.json'), encoding='utf-8'))
                    recent.append({
                        'run_dir': os.path.basename(d),
                        'movie': st.get('movie_name', ''),
                        'narr_count': len(st.get('narr', [])),
                        'tts_count': len(st.get('tts_results', [])),
                        'time': time.strftime('%Y-%m-%d %H:%M', time.localtime(os.path.getmtime(d)))
                    })
                except Exception:
                    pass
            self._send(200, json.dumps({'ok': True, 'list': recent}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _get_live_clip_draft(self):
        """v1.4.59：读直播切片阶段①草稿（候选/时长/默认画幅/源片名），
        历史列表「↻ 恢复候选」凭它重新进候选编辑器续调。"""
        try:
            qs = _w.parse_qs(_w.urlparse(self.path).query)
            run_dir_name = (qs.get('run_dir') or [''])[0]
            if not run_dir_name:
                self._send(200, json.dumps({'ok': False, 'error': '缺少run_dir'}).encode('utf-8'), 'application/json')
                return
            try:
                run_dir = _w._safe_dir(_w.OUTDIR, run_dir_name)
            except ValueError as _ve:
                self._send(200, json.dumps({'ok': False, 'error': '非法 run_dir：%s' % _ve}).encode('utf-8'), 'application/json')
                return
            import live_clip as _LC
            draft = _LC.load_draft(str(run_dir))
            if not draft or not draft.get('clips'):
                self._send(200, json.dumps({'ok': False, 'error': '该任务没有切片草稿（阶段①未完成或已被清理）'}).encode('utf-8'), 'application/json')
                return
            # 源片在 run_dir 里才能走 /media 试看（与 dispatch_live_clip 回填同一规则）
            video_file = ''
            vs = str(draft.get('video_src') or '')
            if vs and os.path.dirname(os.path.abspath(vs)) == os.path.abspath(str(run_dir)):
                video_file = os.path.basename(vs)
            self._send(200, json.dumps({
                'ok': True, 'run_dir': run_dir_name,
                'clips': draft.get('clips') or [],
                'vdur': draft.get('vdur') or 0,
                'aspect_default': draft.get('aspect_default') or 'blur',
                'video_file': video_file,
            }).encode('utf-8'), 'application/json')
        except Exception as e:
            kind, msg = _classify_exception(e)
            self._send_err(500, kind, msg, stage='读取直播切片草稿', detail=str(e))

    def _get_live_clip_timeline(self):
        """v1.4.64 精剪：读回全片高能点 / 热度曲线 / 全量台词，
        刷新页面或重启应用后凭 run_dir 直接恢复时间轴（不必重跑 Whisper）。"""
        try:
            qs = _w.parse_qs(_w.urlparse(self.path).query)
            run_dir_name = (qs.get('run_dir') or [''])[0]
            if not run_dir_name:
                self._send(200, json.dumps({'ok': False, 'error': '缺少run_dir'}).encode('utf-8'), 'application/json')
                return
            try:
                run_dir = _w._safe_dir(_w.OUTDIR, run_dir_name)
            except ValueError as _ve:
                self._send(200, json.dumps({'ok': False, 'error': '非法 run_dir：%s' % _ve}).encode('utf-8'), 'application/json')
                return
            import live_clip as _LC
            d = _LC.load_timeline_draft(str(run_dir))
            if not d or not d.get('points'):
                self._send(200, json.dumps({'ok': False, 'error': '该任务没有精剪草稿（高能点分析未完成或已被清理）'}).encode('utf-8'), 'application/json')
                return
            video_file = ''
            vs = str(d.get('video_src') or '')
            if vs and os.path.dirname(os.path.abspath(vs)) == os.path.abspath(str(run_dir)):
                video_file = os.path.basename(vs)
            self._send(200, json.dumps({
                'ok': True, 'run_dir': run_dir_name,
                'points': d.get('points') or [],
                'curve': d.get('curve') or [],
                'window': d.get('window') or 2.0,
                'vdur': d.get('vdur') or 0,
                'asr': d.get('asr') or [],
                'asr_used': bool(d.get('asr_used')),
                'danmaku_used': bool(d.get('danmaku_used')),
                'video_file': video_file,
            }, ensure_ascii=False).encode('utf-8'), 'application/json')
        except Exception as e:
            kind, msg = _classify_exception(e)
            self._send_err(500, kind, msg, stage='读取精剪草稿', detail=str(e))

    def _get_tts_state(self):
        try:
            qs = _w.parse_qs(_w.urlparse(self.path).query)
            run_dir_name = (qs.get('run_dir') or [''])[0]
            if not run_dir_name:
                self._send(200, json.dumps({'ok': False, 'error': '缺少run_dir'}).encode('utf-8'), 'application/json')
                return
            try:
                run_dir = _w._safe_dir(_w.OUTDIR, run_dir_name)
            except ValueError as _ve:
                self._send(200, json.dumps({'ok': False, 'error': '非法 run_dir：%s' % _ve}).encode('utf-8'), 'application/json')
                return
            state_path = os.path.join(run_dir, 'tts_state.json')
            if not os.path.exists(state_path):
                self._send(200, json.dumps({'ok': False, 'error': 'tts_state.json不存在'}).encode('utf-8'), 'application/json')
                return
            import json as _j
            state = _j.load(open(state_path, encoding='utf-8'))
            tts_list = []
            # 计算每段解说词对应的视频时间范围（聚合narr_map+segs）
            segs_state = [tuple(s) for s in state.get('segs', [])]
            narr_map_state = state.get('narr_map') or []
            video_spans = {}
            n_narr = len(state.get('narr', []))
            if narr_map_state and len(narr_map_state) == len(segs_state):
                groups = {}
                for k, bi in enumerate(narr_map_state):
                    if bi not in groups:
                        groups[bi] = (segs_state[k][0], segs_state[k][1])
                    else:
                        groups[bi] = (groups[bi][0], segs_state[k][1])
                for bi, (s, e) in groups.items():
                    video_spans[bi] = {'start': round(s, 2), 'end': round(e, 2)}
            video_dur = round(_w.probe_audio_len(state['video_path']) or 0, 1)
            # 回退：narr_map不对（全0或不匹配）时，按时长均匀分配默认位置
            _missing = [i for i in range(n_narr) if i not in video_spans]
            if _missing and video_dur > 0 and n_narr > 0:
                _step = video_dur / n_narr
                for i in _missing:
                    _s = round(i * _step, 2)
                    _e = round(min((i + 1) * _step, video_dur), 2)
                    video_spans[i] = {'start': _s, 'end': _e}
                print('[DIAG] narr_map不完整，%d段默认时间按均匀分配(每段%.0f秒)' % (len(_missing), _step))
            for i, p in state.get('tts_results', []):
                span = video_spans.get(i, {'start': 0, 'end': min(5.0, video_dur) if video_dur else 5.0})
                tts_list.append({
                    'index': i,
                    'text': state['narr'][i] if i < len(state.get('narr', [])) else '',
                    'audio': os.path.relpath(p, _w.OUTDIR).replace('\\', '/'),
                    'duration': round(_w.probe_audio_len(p) or 0, 1),
                    'video_start': span['start'],
                    'video_end': span['end']
                })
            resp = {'ok': True, 'run_dir': run_dir_name, 'tts_list': tts_list,
                    'video_duration': video_dur, 'video_path': os.path.basename(state['video_path']),
                    'tts_failures': state.get('tts_failures') or []}
            # 人工选画面随项目恢复：刷新或重开桌面后，锁定窗口继续进入下一次合成。
            try:
                import manual_candidates as _mc
                resp['manual_selections'] = _mc.load_selections(run_dir).get('items') or {}
            except Exception as _me:
                resp['manual_selections'] = {}
                resp['manual_selection_error'] = str(_me)[:160]
            # 【v1.4.45】成片时间轴：compose 落盘的 composed_plan.json（每段在成片上的
            # out_start/out_end + 源片 src_start/src_end + 配音时长）。没有就缺省——
            # 前端回落源片坐标演算（兼容旧任务）。
            _plan_path = os.path.join(run_dir, 'composed_plan.json')
            if os.path.isfile(_plan_path):
                try:
                    _plan = _j.load(open(_plan_path, encoding='utf-8'))
                    if isinstance(_plan, dict) and _plan.get('segments'):
                        resp['composed'] = _plan
                except Exception:
                    pass
            self._send(200, json.dumps(resp).encode('utf-8'), 'application/json')
        except Exception as e:
            kind, msg = _classify_exception(e)
            self._send_err(500, kind, msg, stage='读取 tts_state.json', detail=str(e))

    def _get_audio_peaks(self):
        """配音波形：返回某段音频的峰值包络（0~1），前端画进时间轴配音轨。"""
        try:
            qs = _w.parse_qs(_w.urlparse(self.path).query)
            run_dir = (qs.get('run_dir') or [''])[0]
            name = (qs.get('name') or [''])[0]
            try:
                points = int((qs.get('points') or ['180'])[0])
            except Exception:
                points = 180
            if not run_dir or not name:
                self._send(400, json.dumps({'ok': False, 'error': 'missing run_dir/name'}).encode('utf-8'),
                           'application/json; charset=utf-8')
                return
            try:
                rd = _w._safe_dir(_w.OUTDIR, run_dir)
            except ValueError:
                self._send(400, json.dumps({'ok': False, 'error': '非法 run_dir'}).encode('utf-8'),
                           'application/json; charset=utf-8')
                return
            if not rd:
                self._send(404, json.dumps({'ok': False, 'error': 'run_dir 不存在'}).encode('utf-8'),
                           'application/json; charset=utf-8')
                return
            fp = os.path.join(rd, os.path.basename(name))
            if not os.path.isfile(fp):
                self._send(404, json.dumps({'ok': False, 'error': '音频不存在'}).encode('utf-8'),
                           'application/json; charset=utf-8')
                return
            peaks, err = _w._audio_peaks(fp, points=points)
            if peaks is None:
                self._send(200, json.dumps({'ok': False, 'error': err or '计算失败'}).encode('utf-8'),
                           'application/json; charset=utf-8')
                return
            self._send(200, json.dumps({'ok': True, 'peaks': peaks, 'points': len(peaks)}).encode('utf-8'),
                       'application/json; charset=utf-8')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)[:120]}).encode('utf-8'),
                       'application/json; charset=utf-8')

    def _get_preview_proxy(self):
        """预览代理：确保 run_dir 有 720p 副本（没有就后台生成），返回是否就绪。
        前端拿到 ready=true 且 mode=proxy 后才把预览地址切到 /media/<run>/proxy.mp4。"""
        try:
            qs = _w.parse_qs(_w.urlparse(self.path).query)
            run_dir = (qs.get('run_dir') or [''])[0]
            name = (qs.get('name') or [''])[0]
            out = _w._ensure_preview_proxy(run_dir, name=name or None)
            self._send(200, json.dumps(out).encode('utf-8'), 'application/json; charset=utf-8')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)[:120]}).encode('utf-8'),
                       'application/json; charset=utf-8')

    def _get_video_frame(self):
        try:
            qs = _w.parse_qs(_w.urlparse(self.path).query)
            run_dir_name = (qs.get('run_dir') or [''])[0]
            t = float((qs.get('time') or ['0'])[0])
            if not run_dir_name:
                self._send(400, b'missing run_dir', 'text/plain')
                return
            # 防穿越：run_dir 必须落在 OUTDIR 内，拒绝绝对路径 / 盘符 / .. 
            # 旧实现 `os.path.join(OUTDIR, x) if not isabs(x) else x` 直接信任
            # 入参，HOST=0.0.0.0 时可被诱导到任意目录读取 state / 抽取任意视频帧。
            try:
                run_dir = _w._safe_dir(_w.OUTDIR, run_dir_name)
            except ValueError as _ve:
                self._send(400, ('非法 run_dir：%s' % _ve).encode('utf-8'), 'text/plain')
                return
            state_path = os.path.join(run_dir, 'tts_state.json')
            if not os.path.exists(state_path):
                self._send(404, b'state not found', 'text/plain')
                return
            import json as _j
            with open(state_path, encoding='utf-8') as _sf:
                state = _j.load(_sf)
            video_path = state['video_path']
            if not os.path.exists(video_path):
                self._send(404, b'video not found', 'text/plain')
                return
            # 帧缓存：同一时间点已抽过就直接复用，避免拖时间轴高频起 ffmpeg
            frame_path = os.path.join(run_dir, 'preview_%d.jpg' % int(t * 1000))
            if not os.path.exists(frame_path):
                import imageio_ffmpeg as _iff
                ff = _iff.get_ffmpeg_exe()
                import subprocess as _sp
                cmd = [ff, '-y', '-ss', str(max(0, t)), '-i', video_path, '-frames:v', '1', '-q:v', '3', frame_path]
                _sp.run(cmd, capture_output=True, timeout=30)
            if os.path.exists(frame_path):
                with open(frame_path, 'rb') as f:
                    data = f.read()
                self._send(200, data, 'image/jpeg')
            else:
                self._send(500, b'frame extract failed', 'text/plain')
        except Exception as e:
            self._send(500, str(e).encode('utf-8'), 'text/plain')

    def _get_progress(self):
        runid = _w.parse_qs(_w.urlparse(self.path).query).get('run', [None])[0]
        if not runid or runid not in _w.PROGRESS:
            self._send(404, json.dumps({'error': '未知 run'}).encode('utf-8'), 'application/json')
            return
        self._send(200, json.dumps(_w.PROGRESS[runid]).encode('utf-8'), 'application/json')

    def _get_logs_tail(self):
        """服务端日志尾部：夜间无人值守/真机卡死时远程自诊，不必登机器 grep。

        参数 lines（默认 200，钳制 1~2000）。日志由 start_server 的
        RotatingFileHandler 落到 WORKDIR/framecut.log；用 deque 只读尾部，
        不把 5MB 文件整个读进内存。文件不存在/不可读时返回 ok:false 与空
        lines —— 调试端点绝不把主请求打挂。服务只监听 127.0.0.1，日志不外发。
        """
        import collections
        qs = _w.parse_qs(_w.urlparse(self.path).query)
        try:
            n = int(qs.get('lines', [200])[0])
        except (TypeError, ValueError):
            n = 200
        n = max(1, min(2000, n))
        path = os.path.join(_w.WORKDIR, 'framecut.log')
        lines, ok = [], os.path.isfile(path)
        if ok:
            try:
                with open(path, 'r', encoding='utf-8', errors='replace') as f:
                    lines = [ln.rstrip('\r\n') for ln in collections.deque(f, maxlen=n)]
            except OSError:
                ok = False
        self._send(200, json.dumps({
            'ok': ok, 'path': path, 'count': len(lines), 'lines': lines
        }, ensure_ascii=False).encode('utf-8'), 'application/json')

    def _get_model_remove(self):
        try:
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))) or b'{}')
        except Exception:
            body = {}
        model = str(body.get('model', '')).strip()
        if not model:
            self._send_err(400, 'other', '缺少model参数', stage='参数校验',
                           hint='要删哪个本地模型？例如 qwen2.5:7b / llama3.1:8b。先到「🤖 AI 配置」确认名字。')
            return
        try:
            import subprocess as _sp
            r = _sp.run(['ollama', 'rm', model], capture_output=True, text=True, timeout=60)
            ok = (r.returncode == 0)
            msg = (r.stdout or r.stderr or '').strip()[:200]
            self._send(200, json.dumps({'ok': ok, 'msg': msg}).encode('utf-8'), 'application/json')
        except Exception as e:
            kind, m = _classify_exception(e)
            self._send_err(500, kind, m, stage='ollama rm 模型',
                           detail=str(e), hint='请确认：1) ollama 服务还在跑；2) 模型名拼写正确。')

    def _get_active_task(self):
        """检查是否有崩溃后未完成的活动任务。"""
        task = _w._get_active_task()
        if task:
            self._send(200, json.dumps({'ok': True, 'task': task}).encode('utf-8'), 'application/json')
        else:
            self._send(200, json.dumps({'ok': True, 'task': None}).encode('utf-8'), 'application/json')

    def _get_tasks(self):
        tasks = []
        # [P0-2] PROGRESS 在其他线程（runner 结束 + _evict_finished_progress）会被并发改。
        # list() 强制快照后迭代，避免「dictionary changed size during iteration」。
        # CPython 3.13/3.14 下 GIL 提供部分保护，但仍按 Python 规范处理。
        for rid, p in list(_w.PROGRESS.items()):
            if not isinstance(p, dict):
                continue
            tasks.append({
                'runid': rid,
                'phase': p.get('phase', ''),
                'pct': p.get('pct', 0),
                'done': p.get('done', False),
                'error': p.get('error', ''),
                'file': p.get('file', ''),
                'mode': p.get('mode', ''),
                'start_time': p.get('start_time', ''),
                'queued_at': p.get('queued_at', ''),
                'queued': bool(p.get('queued')),
                'tts_failures': p.get('tts_failures', []),   # [2.2] 失败段对前端可见
                'align_summary': p.get('align_summary') or None,   # [v1.4.90] 成片对齐率
                'align_status': p.get('align_status') or '',       # [v1.4.100] ok/skipped/off/error
                'align_note': p.get('align_note') or '',           # [v1.4.100] 没对齐率时的人话原因
            })
        # 运行中的排前面，然后按时间倒序
        tasks.sort(key=lambda t: (t['done'], t['runid']), reverse=False)
        self._send(200, json.dumps({'ok': True, 'tasks': tasks, 'running': sum(1 for t in tasks if not t['done'])})
                   .encode('utf-8'), 'application/json')

    def _post_regen_segment(self):
        try:
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))) or b'{}')
        except Exception:
            body = {}
        run_id = str(body.get('run_id', ''))
        seg_idx = int(body.get('seg_idx', -1))
        new_text = str(body.get('text', '')).strip()
        if not run_id or seg_idx < 0 or not new_text:
            self._send_err(400, 'other', '缺少run_id/seg_idx/text', stage='参数校验',
                           hint='请确保三个参数都填了（run_id、seg_idx 从 0 起、text 非空）。')
            return
        try:
            run_dir = _w._safe_dir(_w.OUTDIR, run_id)
        except ValueError as _ve:
            self._send_err(400, 'path', '非法 run_id（禁止绝对路径/.. 穿越）：%s' % _ve, stage='参数校验',
                           hint='run_id 应为本服务生成的任务目录名，不能包含 .. 或绝对路径。')
            return
        state_path = os.path.join(run_dir, 'state.json')
        if not os.path.exists(state_path):
            self._send_err(404, 'path', '该任务没有保存中间状态（可能是旧版本生成的）',
                           stage='定位 state.json',
                           hint='试着用 ▶ 重新触发一次解说（自动保存 state.json），或到「OUTDIR/run_id/」手动检查文件。')
            return
        try:
            st = json.load(open(state_path, encoding='utf-8'))
        except Exception as e:
            kind, msg = _classify_exception(e)
            self._send_err(500, kind, '状态读取失败', stage='解析 state.json',
                           detail=str(e), hint='state.json 可能写坏了。可以备份后删除让下次重跑重新生成。')
            return
        narr = st.get('narr', [])
        if seg_idx >= len(narr):
            self._send_err(400, 'other', f'段索引越界: {seg_idx}/{len(narr)}', stage='参数校验',
                           hint=f'该任务只有 {len(narr)} 段解说，可填 0~{max(0, len(narr)-1)}。')
            return
        # 更新解说词
        narr[seg_idx] = new_text
        st['narr'] = narr
        # 重生成该段TTS
        tts_paths = st.get('tts_paths', [])
        seg_span = st['segs'][seg_idx] if seg_idx < len(st['segs']) else [0.0, 10.0]
        _tcfg = _w.load_ai_config().get('tts') or {}
        use_mimo = bool(_tcfg.get('api_key')) and bool(_tcfg.get('model'))
        clip = None
        if use_mimo:
            np_ = os.path.join(run_dir, f'narr{seg_idx}_regen.mp3')
            if _w.ai_tts(new_text, np_):
                clip = np_
        if clip is None:
            ok, _eng, lp = _w.local_tts_speak(new_text, os.path.join(run_dir, f'narr{seg_idx}_regen.mp3'))
            if ok:
                clip = lp
        if clip is None:
            self._send_err(500, 'model', 'TTS生成失败', stage='配音',
                           hint='请检查：(1) 是否已选配音声音？(2) edge-tts 是否熔断？(3) 本地模型（sherpa-onnx/CosyVoice/ChatTTS）是否已部署？(4) API Key 是否有效？',
                           detail='所有 TTS 路径都返回了失败标记。')
            return
        # 更新tts_paths和voice_spans
        tts_paths = [list(t) for t in tts_paths]
        found = False
        for i, t in enumerate(tts_paths):
            # 按起始时间匹配同一段
            if abs(t[1] - seg_span[0]) < 0.5:
                tts_paths[i] = [clip, float(seg_span[0]), float(seg_span[1])]
                found = True
                break
        if not found:
            tts_paths.append([clip, float(seg_span[0]), float(seg_span[1])])
        st['tts_paths'] = tts_paths
        v_len = _w.probe_audio_len(clip) or max(0.5, seg_span[1] - seg_span[0])
        voice_spans = st.get('voice_spans', {})
        voice_spans[str(seg_idx)] = [float(seg_span[0]), min(float(seg_span[1]), float(seg_span[0]) + v_len + 0.35)]
        st['voice_spans'] = voice_spans
        # 重新合成
        segs = [tuple(s) for s in st['segs']]
        narr_srt = ['' if _w.is_white_line(t) else t for t in narr]
        tps = [(t[0], t[1], t[2]) for t in tts_paths]
        vs = {int(k): tuple(v) for k, v in voice_spans.items()}
        music_path = st.get('music_path')
        params = st.get('params', {})
        _ws = [(float(a), float(b)) for i, (a, b) in enumerate(segs)
               if i < len(narr) and _w.is_white_line(narr[i])]
        final = _w._compose_narration_video(st['src_video'], segs, narr_srt, tps, run_dir, params,
                                         music_path=music_path, voice_spans=vs, white_spans=_ws)
        st['final'] = os.path.abspath(final) if final else None
        # [P0-1] 状态原子写：与 webui_server._save_tts_state 同步
        _w._atomic_json_dump(state_path, st)
        # 更新历史记录
        if final:
            try:
                import time as _time
                _w.add_history({
                    'time': _time.strftime('%Y-%m-%d %H:%M:%S'),
                    'file': os.path.relpath(final, _w.OUTDIR).replace('\\', '/'),
                    'duration': round(_w.probe_audio_len(final) or 0, 1),
                    'music': None, 'voice': True, 'captions': narr,
                    'mode': 'regen', 'w': 0, 'h': 0, 'fps': 0,
                })
            except Exception:
                pass
        self._send(200, json.dumps({'ok': True, 'file': os.path.relpath(final, _w.OUTDIR).replace('\\', '/') if final else '',
                                    'narr': narr}).encode('utf-8'), 'application/json')

    def _post_recommend_segments(self):
        """AI候选片段推荐：根据解说词关键词在ASR台词中匹配，返回3个最佳画面片段。"""
        try:
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))) or b'{}')
        except Exception:
            body = {}
        run_id = str(body.get('run_id', ''))
        text = str(body.get('text', '')).strip()
        if not run_id or not text:
            self._send_err(400, 'other', '缺少run_id或text', stage='参数校验',
                           hint='run_id 在「⑨记录 → 已完成任务」有；text 是当前编辑框的解说词。')
            return
        try:
            run_dir = _w._safe_dir(_w.OUTDIR, run_id)
        except ValueError as _ve:
            self._send_err(400, 'path', '非法 run_id（禁止绝对路径/.. 穿越）：%s' % _ve, stage='参数校验',
                           hint='run_id 应为本服务生成的任务目录名，不能包含 .. 或绝对路径。')
            return
        state_path = os.path.join(run_dir, 'tts_state.json')
        if not os.path.exists(state_path):
            self._send_err(404, 'path', '未找到任务状态', stage='定位 tts_state.json',
                           hint='该 run_id 可能没跑过，或产物已被清理。在「⑨记录」选一个已完成的 run 重试。')
            return
        try:
            st = json.load(open(state_path, encoding='utf-8'))
            video_path = st.get('video_path', '')
        except Exception as e:
            kind, msg = _classify_exception(e)
            self._send_err(500, kind, '状态读取失败', stage='解析 tts_state.json',
                           detail=str(e), hint='tts_state.json 可能写坏了，建议删掉该 run 重新跑。')
            return
        if not video_path or not os.path.exists(video_path):
            self._send_err(404, 'path', '视频文件不存在', stage='检查源视频',
                           hint='视频路径记录在 tts_state.json，可能已被清理或改名。建议：1) 重新上传该视频；2) 从「素材库」把它加入；3) 重新发起剧情驱动剪辑。')
            return
        # 优先从tts_state.json读ASR（最可靠），fallback到全局缓存
        asr = st.get('asr') or []
        if not asr:
            whisper_model = _w.whisper_model_name()
            asr_cache_key = _w._video_cache_key(video_path, 'asr_%s' % whisper_model)
            asr = _w._cache_load(asr_cache_key) or []
        if not asr:
            self._send(200, json.dumps({'ok': True, 'candidates': [], 'note': '无ASR数据（视频未做台词识别，或任务太旧）'}).encode('utf-8'), 'application/json')
            return
        import re as _re
        keywords = set(_re.findall(r'[\u4e00-\u9fa5]{2,}|[a-zA-Z]{3,}', text))
        if not keywords:
            self._send(200, json.dumps({'ok': True, 'candidates': [], 'note': '无有效关键词'}).encode('utf-8'), 'application/json')
            return
        scored = []
        for seg in asr:
            try:
                t0 = float(seg.get('start', 0))
                t1 = float(seg.get('end', t0 + 1))
                seg_text = str(seg.get('text', ''))
                seg_words = set(_re.findall(r'[\u4e00-\u9fa5]{2,}|[a-zA-Z]{3,}', seg_text))
                overlap = len(keywords & seg_words)
                if overlap > 0:
                    scored.append({'start': round(t0, 1), 'end': round(t1, 1),
                                   'score': overlap, 'dialogue': seg_text[:60],
                                   'matched': list(keywords & seg_words)[:5]})
            except (ValueError, TypeError):
                continue
        # === 增强：加入VLM画面理解匹配（scene_descs）===
        scene_file = os.path.join(run_dir, 'scene_descs.json')
        scene_candidates = []
        if os.path.exists(scene_file):
            try:
                scenes = json.load(open(scene_file, encoding='utf-8'))
                vdur = scenes[-1].get('t', scenes[-1].get('time', 600)) or 600 if scenes else 600
                seg_idx = int(body.get('seg_idx', 0))
                for sc in scenes:
                    desc = (sc.get('event') or '') + ' ' + (sc.get('location') or '') + ' ' + (sc.get('people') or '') + ' ' + (sc.get('caption') or '')
                    sc_words = set(_re.findall(r'[\u4e00-\u9fa5]{2,}|[a-zA-Z]{3,}', desc))
                    overlap = len(keywords & sc_words)
                    if overlap > 0:
                        t = sc.get('t', sc.get('time', 0))
                        # 位置加权：解说词第seg_idx段倾向匹配视频中对应比例位置
                        expected_pos = (seg_idx / max(1, 12)) * vdur
                        pos_weight = max(0, 1 - abs(t - expected_pos) / (vdur * 0.5))
                        scene_candidates.append({
                            'start': round(max(0, t - 1), 1),
                            'end': round(t + 5, 1),
                            'score': overlap + pos_weight,
                            'dialogue': (sc.get('event') or sc.get('caption') or '')[:60],
                            'matched': list(keywords & sc_words)[:5],
                            'source': '画面'
                        })
            except Exception:
                pass
        # 合并ASR和画面匹配结果，去重后取前3
        all_candidates = scored + scene_candidates
        all_candidates.sort(key=lambda x: -x['score'])
        candidates = []
        used_ranges = []
        for c in all_candidates:
            overlap_existing = False
            for ur in used_ranges:
                ov = min(c['end'], ur[1]) - max(c['start'], ur[0])
                if ov > 0 and ov / max(0.1, c['end'] - c['start']) > 0.5:
                    overlap_existing = True
                    break
            if not overlap_existing:
                candidates.append(c)
                used_ranges.append((c['start'], c['end']))
            if len(candidates) >= 3:
                break
        self._send(200, json.dumps({'ok': True, 'candidates': candidates,
                                     'total_asr': len(asr),
                                     'total_scenes': len(scene_candidates),
                                     'keywords': list(keywords)[:10]}).encode('utf-8'), 'application/json')

    def _get_history(self):
        items = _w.load_history(50)
        # 逐条体检：成片文件已丢失的条目标记 missing（前端降级展示，不给下载/封面入口）；
        # 完好的条目附带 cover.jpg 封面（⑨记录里直接可预览/重生成）
        for h in items:
            rel = (h.get('file') or '').replace(chr(92), '/')
            if not rel:
                h['missing'] = True
                continue
            fp = os.path.join(_w.OUTDIR, os.path.dirname(rel.replace('/', os.sep)), os.path.basename(rel))
            if not os.path.isfile(fp):
                h['missing'] = True
                continue
            cover = os.path.join(os.path.dirname(fp), 'cover.jpg')
            if os.path.isfile(cover):
                h['cover'] = os.path.dirname(rel) + '/cover.jpg'
        self._send(200, json.dumps({'ok': True, 'history': items}).encode('utf-8'),
                   'application/json')

    def _get_ai_config(self):
        cfg = _w.load_ai_config()
        def mask(ch):
            ch = dict(ch or {})
            if ch.get('api_key'):
                ch['api_key'] = ('*' * 6) + ch['api_key'][-4:]
            return ch
        def mask_cloud(c):
            # cloud 节：主 key 与 roles.*.api_key 都打码（工具栏一键切换/云端页
            # 靠它读 enabled/api_key 存在性——漏了这节就是「存得进读不出」老坑重演）
            c = dict(c or {})
            if c.get('api_key'):
                c['api_key'] = ('*' * 6) + c['api_key'][-4:]
            roles = {}
            for rk, rv in (c.get('roles') or {}).items():
                rv = dict(rv or {})
                if rv.get('api_key'):
                    rv['api_key'] = ('*' * 6) + rv['api_key'][-4:]
                roles[rk] = rv
            c['roles'] = roles
            return c
        self._send(200, json.dumps({
            'ok': True,
            'config': {'vision': mask(cfg.get('vision')), 'tts': mask(cfg.get('tts')),
                       'local': mask(cfg.get('local')),
                       'whisper': dict(cfg.get('whisper') or {}),
                       'vlm': mask(cfg.get('vlm')),
                       'tts_local': dict(cfg.get('tts_local') or {}),
                       'mirror': dict(cfg.get('mirror') or {}),
                       'video': dict(cfg.get('video') or {}),
                       # v1.4.68：读接口是白名单，漏一个就「存进去了但界面读不到」——
                       # whisper.model 就是这么坑过一次，这里一并补上 storage
                       'storage': dict(cfg.get('storage') or {}),
                       'cloud': mask_cloud(cfg.get('cloud'))},
            'vision_available': _w._vision_available(),
            'tts_available': _w._tts_available(),
            'local_enabled': _w.local_llm_enabled(),
            'whisper_ready': _w.whisper_model_ready(),
            'vlm_enabled': _w.vlm_enabled(),
            'video_encoder': _w.video_encoder_label(),
        }).encode('utf-8'), 'application/json')

    def _get_version_check(self):
        """新版本自检：比对 GitHub Releases latest。

        硬约束：3 秒超时、异常一律静默返回 ok:false，绝不阻塞启动、绝不弹错。
        结果进程内缓存（每次启动只查一次），避免轮询反复打 GitHub。
        """
        self._send(200, json.dumps(_w.check_latest_version()).encode('utf-8'),
                   'application/json')

    def _get_ai_status(self):
        self._send(200, json.dumps(_w.ai_status()).encode('utf-8'), 'application/json')

    def _get_hardware(self):
        self._send(200, json.dumps(_w.detect_hardware()).encode('utf-8'), 'application/json')

    def _get_tts_voices(self):
        self._send(200, json.dumps({
            'ok': True,
            'voices': _w.EDGE_TTS_VOICES,
            'edge_installed': _w.edge_tts_available(),
            'edge_dead': _w.edge_tts_dead_reason(),
            'sherpa_installed': _w.sherpa_tts_available(),
            'sherpa_model_ready': _w.sherpa_tts_ready(),
            'sherpa_model': _w.sherpa_model_key(),
            'sherpa_models': [{'key': k, 'label': m['label'], 'ready': _w._sherpa_ready(k)}
                              for k, m in _w.SHERPA_TTS_MODELS.items()],
            'cosyvoice_installed': _w.cosyvoice_available(),
            'cosyvoice_voice': _w._COSYVOICE['voice'],
            'cfg': _w.tts_local_cfg(),
            'label': _w.local_tts_label(),
            # v1.4.76 情绪试听按钮的词表：与 EMO_VECTORS 同源，后端加词前端自动跟随
            'emo_words': list(__import__('tts2_engines').EMO_VECTORS.keys()),
            'setup': dict(_w.TTS_SETUP),
            # [task #22] 首选引擎失败后降级到备用引擎的提示（静默质量降级可见化）
            'degrade_msg': _w.tts_degrade_msg(),
            # v1.4.16：新一代引擎资产在独立数据目录，设置页要显示就绪状态
            'tts2': __import__('tts2_engines').engine_status(),
        }).encode('utf-8'), 'application/json')

    def _get_local_test(self):
        ok, msg = _w.local_llm_ping()
        self._send(200, json.dumps({'ok': True, 'test_ok': ok, 'message': msg}).encode('utf-8'),
                   'application/json')

    _INFER_PROBE_STATE = {'ts': 0.0, 'ok': True, 'msg': '', 'running': False}

    def _local_infer_probe_async(self):
        import time as _t, threading as _th
        st = self._INFER_PROBE_STATE
        now = _t.time()
        if st['running'] or now - st['ts'] < 60:
            return st
        # 【2026-11-11 显存拉锯战】生成任务/预热运行期间必须停掉真实推理探针：
        # 探针真打一次生成（把 qwen3:8b 重新灌进显存 5 分钟），还会先调
        # free_vram_for_llm 杀掉常驻的配音 worker 腾地方——而桌面 UI 每 15s
        # 轮询一次 /api/local/status（desktop.js refreshEnv），配音全程探针每 60s
        # 重演一遍「杀 worker + 灌模型」→ 换页卡死 + worker 反复重启闪黑窗 +
        # 「显存卸了又弹回」。探针是开跑前检查的事，任务跑着时看结果就知道。
        try:
            if _w.is_task_running():
                return st
        except Exception:
            pass
        st['running'] = True
        # [v1.4.100 诊断] 探针真跑一次就会把 qwen3:8b 灌回显存 5 分钟。配音期间若出现
        # 这一行，说明上面的 is_task_running() 守卫没拦住（换页/闪黑窗的元凶）。
        print('[DIAG] 本地推理探针执行（此刻无任务在跑）')
        def _job():
            try:
                ok, msg = _w.local_llm_infer_probe(force=True)
                st.update(ok=bool(ok), msg=str(msg)[:160], ts=_t.time())
            except Exception as e:
                st.update(ok=False, msg=str(e)[:160], ts=_t.time())
            finally:
                st['running'] = False
        _th.Thread(target=_job, daemon=True, name='infer-probe').start()
        return st

    def _get_local_status(self):
        _llm_cfg = _w.local_llm_cfg()
        ok, msg = (_w.local_llm_ping() if _w.local_llm_enabled() else (False, '本地模型未启用'))
        # 真实推理探针：/models 通 ≠ 能出字。模型起不来时这里会直接给出原因，
        # 用户在跑 20 分钟视频之前就能看到，不用等整程卡死才发现。
        # 【实测踩中】推理探针冷启动要先把权重灌进显存（可达 25s），同步等它
        # 会让 /api/local/status 超过前端 15s 超时 → 模型中心下拉全空。
        # 改为后台探测 + 状态缓存：本接口 0 等待，结果就绪后自然刷新。
        # 云端状态卡只探接口：首页每 15 秒轮询，不能再后台发起付费生成。
        if _llm_cfg.get('source') == 'cloud':
            infer_ok = bool(ok)
            infer_msg = '云端接口可达；状态巡检不触发推理' if ok else msg
        elif _w.LOCAL_PULL['running']:
            infer_ok, infer_msg = True, '拉取中，跳过推理探针'
        else:
            _st = self._local_infer_probe_async()
            infer_ok = bool(_st['ok'])
            infer_msg = (('探测中… ' if _st['running'] else '') + _st['msg'])[:160]
        _ost = _w.ollama_service_state()
        _oi = _w.OLLAMA_INSTALL
        self._send(200, json.dumps({'ok': True, 'enabled': _w.local_llm_enabled(), 'ready': bool(ok),
                                    'message': msg, 'model': _llm_cfg['model'],
                                    'source': _llm_cfg.get('source', 'local'),
                                    'infer_ok': bool(infer_ok), 'infer_msg': infer_msg,
                                    'installed': _w._installed_local_models(),
                                    'pulling': _w.LOCAL_PULL['running'], 'pull_model': _w.LOCAL_PULL['model'],
                                    'pull_ok': _w.LOCAL_PULL['ok'], 'pull_msg': _w.LOCAL_PULL['msg'],
                                    'pull_pct': _w.LOCAL_PULL.get('pct', 0),
                                    'pull_mb_done': _w.LOCAL_PULL.get('mb_done'), 'pull_mb_total': _w.LOCAL_PULL.get('mb_total'),
                                    'pull_speed': _w.LOCAL_PULL.get('speed', ''),
                                    # Ollama 服务真实状态（与配置解耦）+ 一键安装/启动进度
                                    'ollama_installed': _ost['installed'], 'ollama_running': _ost['running'],
                                    'ollama_installing': _oi['running'],
                                    'ollama_install_pct': _oi.get('pct', 0),
                                    'ollama_install_phase': _oi.get('phase', ''),
                                    'ollama_install_ok': _oi['ok'],
                                    'ollama_install_msg': _oi['msg']}).encode('utf-8'),
                       'application/json')

    def _get_ai_test(self):
        v_ok, v_msg = _w._test_vision()
        t_ok, t_msg = _w._test_tts()
        self._send(200, json.dumps({'ok': True,
                                    'vision': {'test_ok': v_ok, 'message': v_msg},
                                    'tts': {'test_ok': t_ok, 'message': t_msg},
                                    }).encode('utf-8'), 'application/json')

    def _get_whisper_status(self):
        _w.refresh_whisper_models()
        md = _w.whisper_models_dir()
        avail = sorted(d for d in os.listdir(md)) if os.path.isdir(md) else []
        # v1.4.65：给每个模型带上 en_only / 推荐替代，前端据此在设置页与运行期
        # 弹窗里直接告诉用户「这个只认英文，换成哪个」。判定逻辑只在
        # ai_providers.whisper_is_en_only 一处（distil-* 是英文专用蒸馏模型）。
        _valid = {}
        for _k, _v in (_w._WHISPER_MODELS or {}).items():
            _e = dict(_v or {})
            try:
                _e['en_only'] = bool(_w.whisper_is_en_only(_k))
            except Exception:
                _e['en_only'] = False
            _valid[_k] = _e
        _suggest = ''
        try:
            _suggest = _w.whisper_ml_fallback()
        except Exception:
            _suggest = 'base'
        self._send(200, json.dumps({
            'ok': True,
            'selected': _w.whisper_model_name(),
            'selected_en_only': bool(_w.whisper_is_en_only(_w.whisper_model_name())),
            'suggest_multilingual': _suggest,
            'models_dir': md,
            'ready': _w.whisper_model_ready(),
            'downloading': _w.WHISPER_DL['running'],
            'download_model': _w.WHISPER_DL['model'],
            'download_ok': _w.WHISPER_DL['ok'],
            'download_msg': _w.WHISPER_DL['msg'],
            'download_pct': _w.WHISPER_DL.get('pct', 0),
            'dl_mb_done': _w.WHISPER_DL.get('mb_done'), 'dl_mb_total': _w.WHISPER_DL.get('mb_total'),
            'dl_speed': _w.WHISPER_DL.get('speed', ''),
            'available': avail,
            'valid_models': _valid,
            # [B] 推理设备信息：前端据此展示「当前 GPU/CPU，CPU 时提示启用 GPU」
            'device': _w.whisper_device()[0],
            'compute_type': _w.whisper_device()[1],
        }).encode('utf-8'), 'application/json')

    def _get_vlm_status(self):
        ok, msg = (_w.vlm_ping() if _w.vlm_enabled() else (False, 'VLM 未启用'))
        _w.VLM_PULL['msg'] = re.sub(r'\x1b\[[0-9;]*[A-Za-z]', '', _w.VLM_PULL.get('msg',''))
        self._send(200, json.dumps({'ok': True, 'enabled': _w.vlm_enabled(), 'ready': bool(ok),
                                    'message': msg, 'model': _w.vlm_cfg()['model'],
                                    'installed': _w._installed_local_models(),
                                    'pulling': _w.VLM_PULL['running'], 'pull_model': _w.VLM_PULL['model'],
                                    'pull_ok': _w.VLM_PULL['ok'], 'pull_msg': _w.VLM_PULL['msg'],
                                    'pull_pct': _w.VLM_PULL.get('pct', 0),
                                    'pull_mb_done': _w.VLM_PULL.get('mb_done'), 'pull_mb_total': _w.VLM_PULL.get('mb_total'),
                                    'pull_speed': _w.VLM_PULL.get('speed', '')}).encode('utf-8'),
                       'application/json')

    def _storage_payload(self):
        """存储面板数据：磁盘扫描 + 自动清理配置。

        【为什么单独抽一个】桌面版走 GET、网页版走 POST，两处各写一遍就会漏
        （实测：只给 POST 加了 auto_clean，桌面面板拿不到、一直显示默认值）。
        """
        d = _w._storage_scan()
        try:
            d['auto_clean'] = _w.storage_cfg()
        except Exception:
            d['auto_clean'] = {'auto_clean': False, 'keep_days': 14, 'keep_max': 60}
        return d

    def _get_storage(self):
        try:
            self._send(200, json.dumps(self._storage_payload()).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)[:180]}).encode('utf-8'), 'application/json')

    def _post_build(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            req = self._read_json(length, max_len=220 * 1024 * 1024)
            if req is None:
                self._send(200, json.dumps({'ok': False, 'error': '请求过大(>220MB)或读取失败'}).encode('utf-8'), 'application/json')
                return
            runid = self._spawn(_w.dispatch_build, req)
            self._send(200, json.dumps({'ok': True, 'runid': runid}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_ai_config(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(length) if length else b'{}'
            data = json.loads(raw.decode('utf-8') or '{}')
            cfg = _w.load_ai_config()
            # incoming shape: { vision: {base_url,api_key,model}, tts:{base_url,api_key,model,voice}, local:{enabled,base_url,model,api_key} }
            for ch in ('vision', 'tts'):
                inc = data.get(ch)
                if not isinstance(inc, dict):
                    continue
                cur = dict(cfg.get(ch) or {})
                for k, v in inc.items():
                    if v is not None:
                        cur[k] = str(v).strip()
                    elif k in cur:
                        del cur[k]
                cfg[ch] = cur
            if isinstance(data.get('local'), dict):
                inc = data['local']
                cur = dict(cfg.get('local') or {})
                for k in ('base_url', 'model', 'api_key'):
                    if inc.get(k) is not None:
                        cur[k] = str(inc[k]).strip()
                    elif k in cur:
                        del cur[k]
                if 'enabled' in inc:
                    cur['enabled'] = bool(inc['enabled'])
                cfg['local'] = cur
            if isinstance(data.get('mirror'), dict):
                inc = data['mirror']
                cur = dict(cfg.get('mirror') or {})
                if inc.get('hf_endpoint') is not None:
                    cur['hf_endpoint'] = str(inc['hf_endpoint']).strip()
                if inc.get('ollama_proxy') is not None:
                    cur['ollama_proxy'] = str(inc['ollama_proxy']).strip()
                if 'use_hf_mirror' in inc:
                    cur['use_hf_mirror'] = bool(inc['use_hf_mirror'])
                cfg['mirror'] = cur
            if isinstance(data.get('whisper'), dict):
                inc = data['whisper']
                cur = dict(cfg.get('whisper') or {})
                if inc.get('model') is not None:
                    cur['model'] = str(inc['model']).strip()
                cfg['whisper'] = cur
            if isinstance(data.get('storage'), dict):
                # v1.4.68 自动清理开关：数值越界交给 web_storage.storage_cfg 钳制，
                # 这里只按类型收下，避免把 "abc" 写进配置后每次启动都抛异常。
                inc = data['storage']
                cur = dict(cfg.get('storage') or {})
                if inc.get('auto_clean') is not None:
                    cur['auto_clean'] = bool(inc['auto_clean'])
                for _k in ('keep_days', 'keep_max'):
                    if inc.get(_k) is not None:
                        try:
                            cur[_k] = int(inc[_k])
                        except (TypeError, ValueError):
                            pass
                cfg['storage'] = cur
            if isinstance(data.get('vlm'), dict):
                inc = data['vlm']
                cur = dict(cfg.get('vlm') or {})
                for k in ('base_url', 'model', 'api_key', 'mode'):
                    if inc.get(k) is not None:
                        cur[k] = str(inc[k]).strip()
                    elif k in cur:
                        del cur[k]
                if 'enabled' in inc:
                    cur['enabled'] = bool(inc['enabled'])
                cfg['vlm'] = cur
            if isinstance(data.get('cloud'), dict):
                # 【v1.4.98 云端路线】cloud 节：enabled/provider/base_url/api_key/voice
                # + models{llm,vlm,tts}。api_key 不回显，留空 = 不修改（同 vision 约定）。
                inc = data['cloud']
                cur = dict(cfg.get('cloud') or {})
                for k in ('provider', 'base_url', 'api_key', 'voice'):
                    if inc.get(k) is not None:
                        _v = str(inc[k]).strip()
                        # 【打码防护】前端拿到的回显 key 是 ****** 打码值——
                        # 原样写回会把真 key 覆盖成星号（401 根因），视为不修改
                        if k == 'api_key' and _v.startswith('******'):
                            continue
                        cur[k] = _v
                    elif k in cur:
                        del cur[k]
                if 'enabled' in inc:
                    cur['enabled'] = bool(inc['enabled'])
                _m = inc.get('models')
                if isinstance(_m, dict):
                    _cm = dict(cur.get('models') or {})
                    for k in ('llm', 'vlm', 'tts'):
                        if _m.get(k) is not None:
                            _cm[k] = str(_m[k]).strip()
                        elif k in _cm:
                            del _cm[k]
                    cur['models'] = _cm
                # 【v1.4.98 逐角色混搭】roles.{llm,vlm,tts} 独立覆盖
                # （{provider,base_url,api_key,model}；无 key/无 provider 的角色删除=跟随主配置）
                _r = inc.get('roles')
                if isinstance(_r, dict):
                    _cr = {}
                    for rk in ('llm', 'vlm', 'tts'):
                        rv = _r.get(rk)
                        if not isinstance(rv, dict):
                            continue
                        _rr = {}
                        for k in ('provider', 'base_url', 'api_key', 'model'):
                            _v = str(rv.get(k) or '').strip()
                            if k == 'api_key' and _v.startswith('******'):
                                _v = ((cur.get('roles') or {}).get(rk) or {}).get('api_key', '')
                            _rr[k] = _v
                        if _rr.get('api_key') and _rr.get('model'):
                            _cr[rk] = _rr
                    cur['roles'] = _cr
                cfg['cloud'] = cur
            if isinstance(data.get('tts_local'), dict):
                # 本地免费配音：engine(auto|qwen3tts|indextts2|edge|cosyvoice|chattts|sherpa|sapi)
                # + voice + cosy_voice + rate + instruct（音色描述）
                # 【2026-11-07】白名单原本漏了 cosyvoice/chattts、也不存 cosy_voice——
                # 界面上永远无法切换到克隆音色引擎（真机实测踩中），补齐。
                # 【2026-11-10】同一处坑又踩了一次：设置页下拉只有 auto/qwen3tts/indextts2，
                # 白名单却只认旧引擎 → 选 Qwen3-TTS / IndexTTS2 存不进去，刷新后又弹回 auto，
                # 用户看不出被丢（desktop.js 把旧值读回下拉）。同时 instruct 后端全链都读
                # （tts_engines.py:1099/:1111 与 webui_server.py 试听），但从来没存过 →
                # 自定义音色描述永远等于 DEFAULT_INSTRUCT。两处一起补齐。
                inc = data['tts_local']
                cur = dict(cfg.get('tts_local') or {})
                eng = str(inc.get('engine') or '').strip().lower()
                if eng in ('auto', 'qwen3tts', 'indextts2',
                           'edge', 'sherpa', 'sapi', 'cosyvoice', 'chattts'):
                    cur['engine'] = eng
                if inc.get('voice'):
                    cur['voice'] = str(inc['voice']).strip()
                cvv = str(inc.get('cosy_voice') or '').strip()
                if cvv:
                    cur['cosy_voice'] = cvv
                # 音色描述：允许清空（空 = 用 tts2_engines.DEFAULT_INSTRUCT），
                # 所以不能像 voice 那样「空值不写」。长度上限与前端 maxlength 一致，
                # 免得一段超长文本被塞进 VoiceDesign 的 instruct。
                if 'instruct' in inc:
                    cur['instruct'] = str(inc.get('instruct') or '').strip()[:200]
                mk = str(inc.get('sherpa_model') or '').strip()
                if mk in _w.SHERPA_TTS_MODELS:
                    cur['sherpa_model'] = mk
                rate = str(inc.get('rate') or '').strip()
                if rate:
                    if not rate.startswith(('+', '-')):
                        rate = '+' + rate.replace('%', '')
                    if not rate.endswith('%'):
                        rate += '%'
                    cur['rate'] = rate
                # v1.4.76 情感接线：模式收白名单，数值这里只按类型收下，
                # 范围钳制统一在 tts_engines.tts_local_cfg 读取时做
                emo = str(inc.get('emotion') or '').strip().lower()
                if emo in ('auto', 'vector', 'off'):
                    cur['emotion'] = emo
                if inc.get('emotion_alpha') is not None:
                    try:
                        cur['emotion_alpha'] = float(inc['emotion_alpha'])
                    except (TypeError, ValueError):
                        pass
                if inc.get('interval_silence') is not None:
                    try:
                        cur['interval_silence'] = int(float(inc['interval_silence']))
                    except (TypeError, ValueError):
                        pass
                # v1.4.101 CosyVoice3 影视解说：情感模式 + 归一化字速档
                cmode = str(inc.get('cosy_mode') or '').strip().lower()
                if cmode in ('plain', 'story'):
                    cur['cosy_mode'] = cmode
                if inc.get('cosy_rate') is not None:
                    try:
                        _cr = float(inc['cosy_rate'])
                        if 4.0 <= _cr <= 6.0:
                            cur['cosy_rate'] = _cr
                    except (TypeError, ValueError):
                        pass
                cfg['tts_local'] = cur
            if isinstance(data.get('video'), dict):
                # 编码策略：auto(默认·GPU可用则用) / cpu / gpu
                inc = data['video']
                cur = dict(cfg.get('video') or {})
                enc = str(inc.get('encoder') or '').strip().lower()
                if enc in ('auto', 'cpu', 'gpu'):
                    cur['encoder'] = enc
                cfg['video'] = cur
            _w.save_ai_config(cfg)
            self._send(200, json.dumps({'ok': True,
                                        'vision_available': _w._vision_available(),
                                        'tts_available': _w._tts_available(),
                                        'video_encoder': _w.video_encoder_label()}).encode('utf-8'),
                          'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_whisper_download(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(length) if length else b'{}'
            data = json.loads(raw.decode('utf-8') or '{}')
            ok, msg = _w.whisper_download_async(data.get('model'))
            self._send(200, json.dumps({'ok': ok, 'message': msg}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_vlm_pull(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(length) if length else b'{}'
            data = json.loads(raw.decode('utf-8') or '{}')
            ok, msg = _w.vlm_pull_async(data.get('model'))
            self._send(200, json.dumps({'ok': ok, 'message': msg}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_local_pull(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(length) if length else b'{}'
            data = json.loads(raw.decode('utf-8') or '{}')
            ok, msg = _w.local_pull_async(data.get('model'))
            self._send(200, json.dumps({'ok': ok, 'message': msg}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_mirror_scan(self):
        try:
            self._send(200, json.dumps({'ok': True, 'result': _w.scan_ollama_mirrors()}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_tts_install(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(length) if length else b'{}'
            data = json.loads(raw.decode('utf-8') or '{}')
            ok, msg = _w.tts_install_async(str(data.get('pkg') or 'edge-tts'))
            self._send(200, json.dumps({'ok': ok, 'message': msg}).encode('utf-8'),
                       'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'),
                       'application/json')

    def _post_tts_install_chattts(self):
        try:
            ok, msg = _w.tts_install_chattts_async()
            self._send(200, json.dumps({'ok': ok, 'message': msg}).encode('utf-8'),
                       'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'),
                       'application/json')

    def _post_tts_cosyvoice_install(self):
        try:
            ok, msg = _w.cosyvoice_install_async()
            self._send(200, json.dumps({'ok': ok, 'message': msg}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_tts_cosyvoice_voices(self):
        _vdir = os.path.join(_w.HERE, 'models', 'cosyvoice', 'voices')
        _voices = []
        if os.path.isdir(_vdir):
            for _f in sorted(os.listdir(_vdir)):
                if _f.endswith('.wav') or _f.endswith('.mp3'):
                    _name = os.path.splitext(_f)[0]
                    _voices.append({'name': _name, 'file': _f,
                                    'custom': _name not in ['中文女','中文男','英文女','英文男','粤语女','日语女']})
        self._send(200, json.dumps({'ok': True, 'voices': _voices}).encode('utf-8'), 'application/json')

    def _post_tts_cosyvoice_add_voice(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(length) if length else b'{}'
            data = json.loads(raw.decode('utf-8') or '{}')
            _name = (data.get('name') or '').strip()
            _audio_b64 = data.get('audio') or ''
            if not _name or not _audio_b64:
                self._send(200, json.dumps({'ok': False, 'error': '需要音色名称和音频'}).encode('utf-8'), 'application/json')
                return
            import base64, re
            # 放宽正则：支持 audio/m4a, audio/mp4, audio/x-m4a, audio/wav, audio/webm 等
            _audio_b64 = re.sub(r'^data:audio/[^;]+;base64,', '', _audio_b64)
            try:
                _audio_data = base64.b64decode(_audio_b64)
            except Exception as _e:
                self._send(200, json.dumps({'ok': False, 'error': '音频解码失败: ' + str(_e)[:100]}).encode('utf-8'), 'application/json')
                return
            if len(_audio_data) < 1000:
                self._send(200, json.dumps({'ok': False, 'error': '音频文件太小（<1KB），请上传3秒以上的清晰人声'}).encode('utf-8'), 'application/json')
                return
            _vdir = os.path.join(_w.HERE, 'models', 'cosyvoice', 'voices')
            os.makedirs(_vdir, exist_ok=True)
            # 用随机临时名避免中文/特殊字符问题
            import uuid as _uuid
            _tmp = os.path.join(_vdir, '_clone_' + _uuid.uuid4().hex[:8] + '.bin')
            _out = os.path.join(_vdir, _name + '.wav')
            with open(_tmp, 'wb') as f:
                f.write(_audio_data)
            _ff_err = ''
            try:
                import imageio_ffmpeg, subprocess as _sp
                _ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
                _r = _sp.run([_ffmpeg, '-y', '-i', _tmp, '-ar', '16000', '-ac', '1', _out],
                             capture_output=True, timeout=120)
                if _r.returncode != 0:
                    _ff_err = _r.stderr.decode('utf-8', errors='ignore')[-300:]
            except Exception as _e:
                _ff_err = str(_e)[:200]
            # 清理临时文件
            if os.path.exists(_tmp):
                try: os.unlink(_tmp)
                except OSError: pass
            if os.path.exists(_out) and os.path.getsize(_out) > 1000:
                # 文字稿（可选）：zero-shot 克隆必须「参考音频+文字稿」成对，缺失会合成
                # 乱码音节。用户没填也不拦——首次使用时主进程会用本地 whisper tiny 自动
                # 转写并缓存为同名 .txt（tts_engines._cosyvoice_prompt_text）。
                _transcript = (data.get('transcript') or '').strip()
                if _transcript:
                    try:
                        with open(os.path.join(_vdir, _name + '.txt'), 'w', encoding='utf-8') as _tf:
                            _tf.write(_transcript)
                    except OSError:
                        pass
                self._send(200, json.dumps({'ok': True, 'name': _name}).encode('utf-8'), 'application/json')
            else:
                _err = '音频转换失败'
                if _ff_err:
                    _err += ': ' + _ff_err[:150]
                self._send(200, json.dumps({'ok': False, 'error': _err}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)[:200]}).encode('utf-8'), 'application/json')

    def _post_tts_model_download(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(length) if length else b'{}'
            data = json.loads(raw.decode('utf-8') or '{}')
            ok, msg = _w.tts_model_download_async(data.get('model'))
            self._send(200, json.dumps({'ok': ok, 'message': msg}).encode('utf-8'),
                       'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'),
                       'application/json')

    def _post_tts_model_uninstall(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(length) if length else b'{}'
            data = json.loads(raw.decode('utf-8') or '{}')
            ok, msg = _w.tts_model_uninstall(str(data.get('model') or ''))
            self._send(200, json.dumps({'ok': ok, 'message': msg}).encode('utf-8'),
                       'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'),
                       'application/json')

    def _get_tts2_model_status(self):
        """模型中心·配音权重下载的实时状态（/api/tts2/model/status）。

        返回体里的 ok 是**下载任务**的状态（None=进行中/True/False），
        不是本端点的握手字段——前端 onDone 靠它判断成败。"""
        try:
            st = __import__('tts2_models').status()
            self._send(200, json.dumps(st).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'),
                       'application/json')

    def _post_tts2_model_download(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(length) if length else b'{}'
            data = json.loads(raw.decode('utf-8') or '{}')
            ok, msg = __import__('tts2_models').download_async(
                str(data.get('engine') or '').strip())
            self._send(200, json.dumps({'ok': ok, 'message': msg}).encode('utf-8'),
                       'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'),
                       'application/json')

    def _post_tts2_env_install(self):
        """v1.4.79 一键安装：权重缺先下载，再装 Qwen3-TTS 运行环境。"""
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(length) if length else b'{}'
            data = json.loads(raw.decode('utf-8') or '{}')
            ok, msg = __import__('tts2_models').install_async(
                str(data.get('engine') or '').strip())
            self._send(200, json.dumps({'ok': ok, 'message': msg}).encode('utf-8'),
                       'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'),
                       'application/json')

    def _post_tts2_model_cancel(self):
        try:
            ok, msg = __import__('tts2_models').cancel()
            self._send(200, json.dumps({'ok': ok, 'message': msg}).encode('utf-8'),
                       'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'),
                       'application/json')

    def _post_tts_test(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(length) if length else b'{}'
            data = json.loads(raw.decode('utf-8') or '{}')
            emo = str(data.get('emo_name') or '').strip()
            ok, msg, engine, rel = _w.tts_test_speak(
                str(data.get('text') or '这是一段中文配音试听。'), emo_name=emo)
            self._send(200, json.dumps({'ok': ok, 'message': msg, 'engine': engine,
                                        'file': rel}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'),
                       'application/json')

    def _post_clear_active_task(self):
        """用户确认后清除活动任务状态标记。"""
        _w._clear_active_task()
        self._send(200, json.dumps({'ok': True}).encode('utf-8'), 'application/json')

    def _post_cancel(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(length) if length else b'{}'
            data = json.loads(raw.decode('utf-8') or '{}')
            runid = data.get('runid')
            # [P0-3] 在「判断 PROGRESS 是否还在」与后续 abort 操作之间，runner 线程结束
            # → _evict_finished_progress → PROGRESS 字典的 pop 是**未加锁**的其他线程
            # 行为。check-then-act 之间存在竞态：上次 audit v2 标注。本轮最小改动：把
            # 「检查」这一段用 dict.get() 兜底，已经被淘汰的 runid 等价于「已收尾」，
            # 直接返回 ok（用户的「取消」意图已达成，因任务自然结束了），不再报「未知 run」。
            prog = _w.PROGRESS.get(runid) if runid else None
            if not runid or not prog:
                # 区分两种情况：从未存在 vs 已自然结束。已结束的 runid 按用户意图返回 ok。
                # 已知 PROGRESS 的 runid 全集目前只在 _spawn / _analyze_plan 等少数写入点
                # 加入，外部没法直接枚举；为避免「未存在」被误判为「已结束」，引入 `_RUN_CTR`
                # 已经过号的 runid 才视为「曾经存在」——但当前没有反向映射，留保守语义。
                self._send(200, json.dumps({'ok': False, 'error': '未知 run'}).encode('utf-8'), 'application/json')
                return
            # 先判定是否为「队里还没开跑」的任务：这类任务根本没有子进程，
            # 直接从队列里弹出 + 标 done 即可终止。绝不能再去 terminate 一个
            # 还没起的 PROC，否则会拿到 KeyError 把这里整个吞掉。
            removed = False
            with _w._TASK_QUEUE_LOCK:
                for i, (_f, _r, rid, _rd, p) in enumerate(_w._TASK_QUEUE):
                    if rid == runid:
                        _w._TASK_QUEUE.pop(i)
                        p['done'] = True
                        p['aborted'] = True
                        p['error'] = '已取消（队列中）'
                        p['phase'] = '已取消'
                        # 重排剩余项的「前面还有N个」显示
                        for j, (_, _, _, _, _p) in enumerate(_w._TASK_QUEUE):
                            _p['phase'] = '排队中（前面还有%d个任务）' % (j + 1)
                        removed = True
                        break
                # 任何队列变更都立刻落盘（取消后下一个候选出列前若崩溃，磁盘上
                # 仍反映「少了这条」）。锁内一气呵成更稳。
                _w._persist_queue_unlocked()
            if removed:
                self._send(200, json.dumps({'ok': True, 'cancelled': 'queued'}).encode('utf-8'), 'application/json')
                return
            # 已经在跑：终止子进程 + 设 abort 标志位
            # [P0-3] 同样用 .get() 兜底：此处 prog 可能已被 _evict 移除，按「已结束」返回 ok
            prog = _w.PROGRESS.get(runid)
            if prog is None:
                self._send(200, json.dumps({'ok': True, 'cancelled': 'already-done'}).encode('utf-8'), 'application/json')
                return
            prog['abort'] = True
            with _w._PROC_LOCK:
                proc = _w.RUN_PROCS.get(runid)
            if proc is not None:
                try:
                    proc.terminate()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            self._send(200, json.dumps({'ok': True, 'cancelled': 'running'}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_history_delete(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            raw = self.rfile.read(length) if length else b'{}'
            data = json.loads(raw.decode('utf-8') or '{}')
            ok = _w.delete_history(data.get('file'))
            self._send(200, json.dumps({'ok': ok}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_history_clear(self):
        try:
            _w.clear_history()
            self._send(200, json.dumps({'ok': True}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_cover(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data = self._read_json(length, max_len=64 * 1024) or {}
            fp = _w._safe_join(_w.OUTDIR, data.get('file') or '')
            if not fp:
                raise RuntimeError('视频不存在或不在产物目录内')
            run_dir = os.path.dirname(fp)
            rel = lambda p: os.path.relpath(p, _w.OUTDIR).replace('\\', '/')
            title = str(data.get('title') or '')[:80]
            sub = str(data.get('sub') or '')[:40]
            style = max(0, min(2, int(data.get('style') or 0)))
            cand_dir = os.path.join(run_dir, 'cover_cand')
            list_json = os.path.join(cand_dir, 'list.json')
            cands = []
            if os.path.isfile(list_json):
                try:
                    with open(list_json, 'r', encoding='utf-8') as f:
                        cands = json.load(f)
                except Exception:
                    cands = []
            ts = data.get('ts')
            if ts is None or not cands:
                cands = _w._cover_candidates(fp, run_dir)
                if not cands:
                    raise RuntimeError('候选帧抽取失败')
                ts = max(cands, key=lambda c: c['score'])['ts']
                try:
                    os.makedirs(cand_dir, exist_ok=True)
                    with open(list_json, 'w', encoding='utf-8') as f:
                        json.dump(cands, f, ensure_ascii=False)
                except Exception:
                    pass
            else:
                ts = round(float(ts), 2)
            cover = os.path.join(run_dir, 'cover.jpg')
            _w._cover_render(fp, ts, title, sub, style, cover)
            for c in cands:
                c['thumb'] = rel(os.path.join(cand_dir, os.path.basename(c['thumb'])))
            self._send(200, json.dumps({'ok': True, 'cover': rel(cover), 'ts': ts, 'title': title,
                                        'candidates': cands}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)[:180]}).encode('utf-8'), 'application/json')

    def _post_deepseek_plot(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data = self._read_json(length, max_len=4 * 1024) or {}
            title = str(data.get('title') or '').strip()
            which = str(data.get('which') or 'nar')
            if not title:
                raise RuntimeError('请先在片名/主题框填写片名，或直接在剧情框写一段描述再点「一键查剧情」')
            prompt = _w.build_plot_prompt(title, which)
            plot = _w.chat_text(prompt, system='你是影视剧情检索助手，只输出剧情内容本身，不要寒暄、不要解释你的检索方式。')
            self._send(200, json.dumps({'ok': True, 'plot': plot, 'title': title}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)[:300]}).encode('utf-8'), 'application/json')

    def _post_material_upload(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data = self._read_json(length, max_len=220 * 1024 * 1024) or {}
            name, err = _w.material_save_bytes(data.get('name') or '',
                                            base64.b64decode(data.get('data', '') or ''))
            self._send(200, json.dumps({'ok': bool(name), 'name': name, 'error': err}).encode('utf-8'),
                       'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_material_from_upload(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data = self._read_json(length, max_len=64 * 1024) or {}
            src = _w._upload_final_path(data.get('upload_id'), data.get('name'))
            if not src:
                raise RuntimeError('上传会话不存在或未完成')
            name = _w.material_save_file(src)
            try:
                d = _w._upload_dir_of(data.get('upload_id'))
                if d and os.path.isdir(d):
                    shutil.rmtree(d, ignore_errors=True)
            except OSError:
                pass
            self._send(200, json.dumps({'ok': True, 'name': name}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_material_save_from_media(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data = self._read_json(length, max_len=64 * 1024) or {}
            src = _w._safe_join(_w.OUTDIR, data.get('file') or '')
            if not src:
                raise RuntimeError('源文件不存在')
            name = _w.material_save_file(src)
            self._send(200, json.dumps({'ok': True, 'name': name}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_material_delete(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data = self._read_json(length, max_len=64 * 1024) or {}
            ok, err = _w.material_delete(data.get('name') or '')
            self._send(200, json.dumps({'ok': ok, 'error': err}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_material_meta(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data = self._read_json(length, max_len=64 * 1024) or {}
            name = data.get('name') or ''
            tags = data.get('tags')
            favorite = data.get('favorite')
            ok, err = _w.material_set_meta(name, tags=tags, favorite=favorite)
            self._send(200, json.dumps({'ok': ok, 'error': err}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _get_material_tags(self):
        try:
            tags = _w.material_all_tags()
            self._send(200, json.dumps({'ok': True, 'tags': tags}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'tags': [], 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_bili_download(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data = self._read_json(length, max_len=64 * 1024) or {}
            self._send(200, json.dumps(_w._bili_start_download((data.get('bvid') or '').strip())).encode('utf-8'),
                       'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_bili_cancel(self):
        try:
            _w.BILI_PULL['abort'] = True
            self._send(200, json.dumps({'ok': True}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_upload_init(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data = self._read_json(length, max_len=64 * 1024) or {}
            have = None
            uid = data.get('upload_id')
            if uid:
                d = _w._upload_dir_of(uid)
                if d is not None and os.path.isdir(d) and any(
                        fn.startswith('final__') for fn in os.listdir(d)):
                    uid = None   # 该会话已完成（成品待任务取走）→ 按新会话处理，避免重传覆盖
                else:
                    have = _w._upload_have_parts(uid)
                    if have is None:
                        uid = None   # 会话过期/非法 → 按新会话处理
            if uid is None:
                # 开新会话前先看磁盘：上限提到 8GB 之后，「文件多大」不再是有效护栏，
                # 真正会出事的是把盘写满（上传会话 + run_dir 副本 = 双份占用）。
                # 要求剩余空间至少是本次文件的 2.5 倍：分片本身 + 合并成品 + 任务目录拷贝。
                try:
                    _size = int(data.get('size') or 0)
                    # 文件大小上限按「文件本身」判。此前误用 need(=大小×2.5 的磁盘
                    # 占用预估) 对比 UPLOAD_TOTAL_MAX，实际上限被缩到 8/2.5=3.2GB，
                    # 5GB 电影被误拒「文件超过 8GB 上限」（2026-11-06 主人实测）。
                    if _size > _w.UPLOAD_TOTAL_MAX:
                        raise RuntimeError('文件超过 %s 上限' % _w.UPLOAD_TOTAL_MAX_HINT)
                    need = _size * 2.5
                    free = shutil.disk_usage(_w.WORKDIR).free
                    if need > 0 and free < need:
                        raise RuntimeError(
                            '磁盘空间不足：这个视频需要约 %.1fGB 可用空间（含上传暂存 + 任务副本），'
                            '当前只剩 %.1fGB。请先清理磁盘，或压缩视频后再试。'
                            % (need / 2**30, free / 2**30))
                except RuntimeError:
                    raise
                except Exception:
                    pass      # 探测失败不阻断上传（宁可能传，也不要因为统计异常拒绝用户）
                uid = 'up-%d-%s' % (int(time.time() * 1000), ''.join(random.choice('0123456789abcdef') for _ in range(6)))
                d = _w._upload_dir_of(uid)
                if d is None:
                    raise RuntimeError('会话 id 生成失败')
                os.makedirs(d, exist_ok=True)
                have = []
            # 清理放在会话创建之后：新会话也计入数量上限（否则长期停在 上限+1）
            _w._upload_prune()
            self._send(200, json.dumps({'ok': True, 'upload_id': uid, 'have': have}).encode('utf-8'),
                       'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_upload_chunk(self):
        try:
            ctype = self.headers.get('Content-Type', '')
            if 'multipart/form-data' in ctype:
                boundary = ctype.split('boundary=')[-1].strip().encode()
                length = int(self.headers.get('Content-Length', 0))
                raw = self.rfile.read(length) if length else b''
                fields = _w._parse_multipart(raw, boundary)
                ok, err = _w._upload_chunk_write(fields.get('upload_id'), fields.get('idx'),
                                              fields.get('chunk') or b'')
            else:
                length = int(self.headers.get('Content-Length', 0))
                data = self._read_json(length, max_len=16 * 1024 * 1024)
                if data is None:
                    raise RuntimeError('分片过大或读取失败')
                ok, err = _w._upload_chunk_write(data.get('upload_id'), data.get('idx'),
                                              base64.b64decode(data.get('data', '') or ''))
            self._send(200, json.dumps({'ok': ok, 'error': err}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_upload_done(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data = self._read_json(length, max_len=64 * 1024) or {}
            final, err = _w._upload_finalize(data.get('upload_id'), data.get('name'), data.get('chunks'))
            if final:
                _w._warmup_start(final)   # S1: 上传完成即后台预热 ASR（空闲期转写，点击解说时命中缓存；VLM 不再预热，见 workflows._warmup_worker）
            self._send(200, json.dumps({'ok': bool(final), 'error': err,
                                        'size': os.path.getsize(final) if final else 0}).encode('utf-8'),
                       'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_beatcut(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            req = self._read_json(length, max_len=300 * 1024 * 1024)
            if req is None:
                self._send(200, json.dumps({'ok': False, 'error': '请求过大(>300MB)或读取失败'}).encode('utf-8'), 'application/json')
                return
            runid = self._spawn(_w.dispatch_beatcut, req)
            self._send(200, json.dumps({'ok': True, 'runid': runid}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')


    def _post_analyze(self):
        """阶段①：上传/选择视频后触发自动分析（切分+ASR+缩略图+多版草稿+叙事建议）。"""
        try:
            length = int(self.headers.get('Content-Length', 0))
            # 小视频(≤8MB)走 base64 内联，膨胀约1.37倍≈11MB，故上限放到 32MB；大视频走分片(upload_id)，body 很小
            req = self._read_json(length, max_len=32 * 1024 * 1024)
            if req is None:
                self._send(200, json.dumps({'ok': False, 'error': '请求过大或读取失败'}).encode('utf-8'), 'application/json')
                return
            runid = self._spawn(_w.dispatch_analyze, req)
            self._send(200, json.dumps({'ok': True, 'task_id': runid}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_render(self):
        """阶段②：按用户在编辑台定稿的留剪/解说词/入点出点合成成片。"""
        try:
            length = int(self.headers.get('Content-Length', 0))
            req = self._read_json(length, max_len=10 * 1024 * 1024)
            if req is None:
                self._send(200, json.dumps({'ok': False, 'error': '请求过大或读取失败'}).encode('utf-8'), 'application/json')
                return
            runid = self._spawn(_w.dispatch_render, req)
            self._send(200, json.dumps({'ok': True, 'task_id': runid}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_ollama_install(self):
        """一键下载并静默安装 Ollama。"""
        try:
            runid = self._spawn(_w.dispatch_ollama_install, {})
            self._send(200, json.dumps({'ok': True, 'task_id': runid}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_ollama_cancel(self):
        """取消 Ollama 下载。"""
        _w.OLLAMA_INSTALL['cancel'] = True
        self._send(200, json.dumps({'ok': True}).encode('utf-8'), 'application/json')

    def _get_ollama_install(self):
        """查询 Ollama 安装进度。"""
        self._send(200, json.dumps(_w.OLLAMA_INSTALL).encode('utf-8'), 'application/json')

    def _get_analyze(self):
        """轮询阶段①进度；完成后返回结构化 segments 供编辑台加载。"""
        path = _w.urlparse(self.path).path
        tid = path[len('/api/analyze/'):].split('?')[0].strip('/')
        if not tid:
            self._send(400, json.dumps({'ok': False, 'error': 'missing task_id'}).encode('utf-8'), 'application/json')
            return
        prog = _w.PROGRESS.get(tid)
        if prog is None:
            self._send(404, json.dumps({'ok': False, 'error': '任务不存在或已过期: %s' % tid}).encode('utf-8'), 'application/json')
            return
        result = prog.get('analyze_result')
        out = {
            'task_id': tid,
            'status': 'analyzed' if (prog.get('done') and result) else ('failed' if prog.get('error') else 'analyzing'),
            'phase': prog.get('phase', ''),
            'pct': prog.get('pct', 0),
        }
        if result:
            out.update(result)
        if prog.get('error'):
            out['error'] = prog['error']
        self._send(200, json.dumps(out, ensure_ascii=False).encode('utf-8'), 'application/json')

    def _post_narrate(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            req = self._read_json(length, max_len=300 * 1024 * 1024)
            if req is None:
                self._send(200, json.dumps({'ok': False, 'error': '请求过大(>300MB)或读取失败'}).encode('utf-8'), 'application/json')
                return
            runid = self._spawn(_w.dispatch_narrate, req)
            self._send(200, json.dumps({'ok': True, 'runid': runid}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_narrate_movie(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            req = self._read_json(length, max_len=300 * 1024 * 1024)
            if req is None:
                self._send(200, json.dumps({'ok': False, 'error': '请求过大(>300MB)或读取失败'}).encode('utf-8'), 'application/json')
                return
            runid = self._spawn(_w.dispatch_movie, req)
            self._send(200, json.dumps({'ok': True, 'runid': runid}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _get_align_detail(self):
        """v1.4.92 句级画面修正闭环（1/2）：逐句验证结果+计划窗口+候选场景段。

        前端「逐句对齐」面板的数据源：每句解说 [判定徽标/文本/时间] +
        wrong/related 句可「换画面」（候选=scene_descs 的场景段，事件描述选段）。"""
        from urllib.parse import urlparse, parse_qs
        q = parse_qs(urlparse(self.path).query)
        run = (q.get('run') or [''])[0]
        if not run:
            self._send(200, json.dumps({'ok': False, 'error': '缺少 run'}).encode('utf-8'),
                       'application/json')
            return
        try:
            run_dir = _w._safe_dir(_w.OUTDIR, run)
        except Exception:
            self._send(200, json.dumps({'ok': False, 'error': '非法 run'}).encode('utf-8'),
                       'application/json')
            return

        def _load(name):
            fp = os.path.join(run_dir, name)
            if not os.path.isfile(fp):
                return None
            try:
                with open(fp, encoding='utf-8') as f:
                    return json.load(f)
            except Exception:
                return None

        rep_raw = _load('align_report.json')
        # [v1.4.100] 兼容三种落盘形态：
        #   ① 旧纯数组（v1.4.91 及以前，基线 run-1-20261114 就是这种）
        #   ② {summary, report}（v1.4.92~99）
        #   ③ {status, reason, summary, report}（v1.4.100 起，跳过/出错也留痕）
        # 以前这里把 report 一律当 dict 取键，碰到①的 list 会 AttributeError → 500。
        if isinstance(rep_raw, list):
            _cnt = {'match': 0, 'related': 0, 'wrong': 0, 'total': len(rep_raw)}
            for _it in rep_raw:
                _v = (_it or {}).get('verdict') if isinstance(_it, dict) else None
                if _v in _cnt:
                    _cnt[_v] += 1
            rep = {'status': 'legacy', 'reason': '旧格式报告（无 judge 版本，数字不可比）',
                   'summary': _cnt, 'report': rep_raw}
        elif isinstance(rep_raw, dict):
            rep = rep_raw
        else:
            rep = {'status': 'missing', 'reason': '这个任务没有产出对齐报告（旧任务或成片失败）',
                   'summary': None, 'report': []}
        plan = _load('composed_plan.json') or {}
        scenes = _load('scene_descs.json') or []
        segs = []
        for it in (plan.get('segments') or []):
            segs.append({'index': it.get('index'),
                         'out_start': it.get('out_start'), 'out_end': it.get('out_end'),
                         'src_start': it.get('src_start'), 'src_end': it.get('src_end'),
                         'text': str(it.get('text') or '')[:80],
                         'duration': it.get('duration')})
        cand = [{'i': k, 'start': round(float(sc.get('start', 0) or 0), 1),
                 'end': round(float(sc.get('end', 0) or 0), 1),
                 'loc': str(sc.get('location') or '')[:20],
                 'event': str(sc.get('event') or '')[:60]}
                for k, sc in enumerate(scenes)]
        self._send(200, json.dumps({'ok': True, 'run': run,
                                    'status': rep.get('status') or 'ok',
                                    'reason': rep.get('reason') or '',
                                    'judge': (rep.get('summary') or {}).get('judge') or '',
                                    'report': rep.get('report') or [],
                                    'summary': rep.get('summary'),
                                    'segments': segs, 'scenes': cand}).encode('utf-8'),
                   'application/json')

    def _manual_context(self, run_name):
        """一次读取人工校准所需状态；摘要与单句候选共用同一组时间事实。"""
        import manual_candidates as mc
        run_dir = _w._safe_dir(_w.OUTDIR, run_name)
        state_path = os.path.join(run_dir, 'tts_state.json')
        if not os.path.isfile(state_path):
            raise mc.SelectionError('tts_state.json 不存在')
        with open(state_path, encoding='utf-8') as f:
            state = json.load(f)
        narr = state.get('narr') or []

        def load(name, default):
            path = os.path.join(run_dir, name)
            if not os.path.isfile(path):
                return default
            try:
                with open(path, encoding='utf-8') as f:
                    return json.load(f)
            except Exception:
                return default

        plan = load('composed_plan.json', {}) or {}
        plan_rows = plan.get('segments') or []
        segs = state.get('segs') or []
        narr_map = state.get('narr_map') or []
        facts = []
        for index in range(len(narr)):
            plan_row = next((r for r in plan_rows if int(r.get('index', -1)) == index), None)
            current = None
            audio_duration = 0.0
            if plan_row:
                current = (float(plan_row.get('src_start', 0) or 0),
                           float(plan_row.get('src_end', 0) or 0))
                audio_duration = float(plan_row.get('duration', 0) or 0)
            if current is None and narr_map and len(narr_map) == len(segs):
                spans = [segs[k] for k, beat in enumerate(narr_map) if int(beat) == index]
                if spans:
                    current = (min(float(s[0]) for s in spans), max(float(s[1]) for s in spans))
            if current is None and index < len(segs):
                current = (float(segs[index][0]), float(segs[index][1]))
            if audio_duration <= 0:
                for raw_idx, clip in state.get('tts_results') or []:
                    if int(raw_idx) != index:
                        continue
                    path = str(clip or '')
                    if path and not os.path.isabs(path):
                        candidate = os.path.join(_w.OUTDIR, path)
                        path = candidate if os.path.isfile(candidate) else os.path.join(run_dir, os.path.basename(path))
                    audio_duration = float(_w.probe_audio_len(path) or 0.0)
                    break
            facts.append({'index': index, 'current': current, 'audio_duration': audio_duration})

        video_path = str(state.get('video_path') or '')
        return {
            'run_dir': run_dir, 'state': state, 'narr': narr, 'plan': plan,
            'scenes': load('scene_descs.json', []) or [],
            'scene_story': load('scene_story.json', {}) or state.get('scene_story') or {},
            'asr': state.get('asr') or [], 'facts': facts,
            'video_path': video_path,
            'video_duration': float(_w.probe_audio_len(video_path) or 0.0),
        }

    def _segment_candidate_payload(self, run_name, index, limit=6):
        """读取一句的当前窗口、配音长度和人工候选；不触发模型或重渲。"""
        import manual_candidates as mc
        from urllib.parse import quote
        ctx = self._manual_context(run_name)
        narr = ctx['narr']
        if index < 0 or index >= len(narr):
            raise mc.SelectionError('句号越界')
        fact = ctx['facts'][index]
        current = fact['current']
        audio_duration = fact['audio_duration']
        candidates = mc.build_candidates(
            ctx['state'], ctx['scenes'], index, audio_duration, current_span=current,
            video_duration=ctx['video_duration'], limit=limit,
            scene_story=ctx['scene_story'], asr=ctx['asr'])
        selections = mc.load_selections(ctx['run_dir'])
        saved = (selections.get('items') or {}).get(str(index))
        if saved and saved.get('status') == 'selected' and not any(
                c['id'] == saved.get('candidate_id') for c in candidates):
            is_custom = str(saved.get('candidate_id') or '').startswith('free-')
            saved_row = {
                'id': saved.get('candidate_id'), 'scene_index': -1,
                'src_start': saved['src_start'], 'src_end': saved['src_end'],
                'duration': round(saved['src_end'] - saved['src_start'], 3),
                'preview_at': round((saved['src_start'] + saved['src_end']) / 2.0, 3),
                'location': '', 'characters': '',
                'event': '已保存的源片自由选段' if is_custom else '已保存的人工选择',
                'event_chain': '', 'asr': '', 'is_current': False,
                'is_custom': is_custom, 'score': 0, 'match_terms': [], 'saved_only': True,
            }
            candidates = ([saved_row] + candidates)[:max(1, min(12, int(limit)))]
        for cand in candidates:
            cand['thumbnail'] = '/api/video_frame?run_dir=%s&time=%.3f' % (
                quote(run_name, safe=''), cand['preview_at'])
        return {
            'ok': True, 'run_dir': run_name, 'index': index,
            'text': narr[index], 'audio_duration': round(audio_duration, 3),
            'required_duration': round(max(0.5, audio_duration + 0.35), 3),
            'current_span': list(current) if current else None,
            'candidates': candidates, 'selection': saved, 'candidate_limit': limit,
            'progress': mc.selection_progress(selections, len(narr)),
            'video_url': '/media/%s/%s' % (quote(run_name, safe='/'), quote(os.path.basename(ctx['video_path']))),
            'video_duration': round(ctx['video_duration'], 3),
            'warning': '' if ctx['scenes'] else '这个任务没有场景索引，不能扩展预选；仍可使用源片自由选段。',
        }

    def _get_segment_candidates(self):
        try:
            q = _w.parse_qs(_w.urlparse(self.path).query)
            run = (q.get('run_dir') or [''])[0]
            index = int((q.get('index') or ['-1'])[0])
            limit = max(1, min(12, int((q.get('limit') or ['6'])[0])))
            if not run:
                raise ValueError('缺少 run_dir')
            payload = self._segment_candidate_payload(run, index, limit)
            self._send(200, json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                       'application/json; charset=utf-8')
        except Exception as exc:
            self._send(200, json.dumps({'ok': False, 'error': str(exc)[:240]},
                                       ensure_ascii=False).encode('utf-8'),
                       'application/json; charset=utf-8')

    def _manual_review_summary_payload(self, run_name):
        """只读生成校准队列；每次打开时重算，关闭后继续仍取磁盘最新状态。"""
        import manual_candidates as mc
        ctx = self._manual_context(run_name)
        selections = mc.load_selections(ctx['run_dir'])
        saved_items = selections.get('items') or {}
        rows = []
        for fact in ctx['facts']:
            index = fact['index']
            candidates = mc.build_candidates(
                ctx['state'], ctx['scenes'], index, fact['audio_duration'],
                current_span=fact['current'], video_duration=ctx['video_duration'], limit=4,
                scene_story=ctx['scene_story'], asr=ctx['asr'])
            aligned = (ctx['state'].get('scene_alignment') or {}).get(str(index)) or []
            priority, reasons = mc.review_priority(candidates, len(aligned), bool(ctx['scenes']))
            saved = saved_items.get(str(index))
            status = (saved or {}).get('status') or 'pending'
            rows.append({
                'index': index, 'status': status, 'priority': priority,
                'needs_review': status not in ('selected', 'rejected', 'accepted'),
                'reasons': reasons, 'candidate_count': len(candidates),
            })
        pending = sorted((r for r in rows if r['needs_review']),
                         key=lambda r: (-r['priority'], r['index']))
        return {
            'ok': True, 'run_dir': run_name, 'items': rows,
            'progress': mc.selection_progress(selections, len(ctx['narr'])),
            'next_index': pending[0]['index'] if pending else None,
            'notice': '复核顺序来自候选数量、文字命中和自动对齐线索，不是模型置信度。',
        }

    def _get_manual_review_summary(self):
        try:
            q = _w.parse_qs(_w.urlparse(self.path).query)
            run = (q.get('run_dir') or [''])[0]
            if not run:
                raise ValueError('缺少 run_dir')
            payload = self._manual_review_summary_payload(run)
            self._send(200, json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                       'application/json; charset=utf-8')
        except Exception as exc:
            self._send(200, json.dumps({'ok': False, 'error': str(exc)[:240]},
                                       ensure_ascii=False).encode('utf-8'),
                       'application/json; charset=utf-8')

    def _post_manual_selection(self):
        try:
            body = self._read_json(int(self.headers.get('Content-Length', 0)), max_len=64 * 1024) or {}
            run = str(body.get('run_dir') or '')
            index = int(body.get('index', -1))
            action = str(body.get('action') or '')
            if not run:
                raise ValueError('缺少 run_dir')
            run_dir = _w._safe_dir(_w.OUTDIR, run)
            import manual_candidates as mc
            with open(os.path.join(run_dir, 'tts_state.json'), encoding='utf-8') as f:
                state = json.load(f)
            narration_count = len(state.get('narr') or [])
            if not 0 <= index < narration_count:
                raise mc.SelectionError('句号超出当前解说范围')
            candidate = None
            if action == 'select':
                candidate_limit = max(6, min(12, int(body.get('candidate_limit', 6))))
                payload = self._segment_candidate_payload(run, index, candidate_limit)
                candidate = next((c for c in payload['candidates']
                                  if c['id'] == str(body.get('candidate_id') or '')), None)
                if candidate is None:
                    raise mc.SelectionError('候选已变化，请刷新后重新选择')
            elif action == 'custom':
                # 自由选段不依赖候选 ID 或场景索引；只使用服务端读到的真实时间事实。
                ctx = self._manual_context(run)
                fact = ctx['facts'][index]
                candidate = mc.build_custom_candidate(
                    body.get('src_start'), body.get('src_end'),
                    max(0.5, fact['audio_duration'] + 0.35), ctx['video_duration'])
            entry = mc.save_selection(run_dir, index, action, candidate)
            progress = mc.selection_progress(mc.load_selections(run_dir), narration_count)
            self._send(200, json.dumps({'ok': True, 'index': index, 'selection': entry,
                                        'progress': progress}, ensure_ascii=False).encode('utf-8'),
                       'application/json; charset=utf-8')
        except Exception as exc:
            self._send(200, json.dumps({'ok': False, 'error': str(exc)[:240]},
                                       ensure_ascii=False).encode('utf-8'),
                       'application/json; charset=utf-8')

    def _post_fix_segment(self):
        """v1.4.92 句级画面修正闭环（2/2）：用户为某句选定新画面 → 重渲。

        构造 adjusted_items（全部句的 text/audio，目标句覆盖 video_start/end），
        复用 dispatch_movie_compose 的现成重渲通道——不新增渲染代码。"""
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = json.loads(self.rfile.read(length).decode('utf-8') or '{}') if length else {}
            run = str(body.get('run') or '')
            idx = int(body.get('index', -1))
            vs = float(body.get('src_start', 0) or 0)
            ve = float(body.get('src_end', 0) or 0)
            if not run or idx < 0 or ve <= vs:
                self._send(200, json.dumps({'ok': False,
                                            'error': '缺少 run/index/src_start/src_end'}).encode('utf-8'),
                           'application/json')
                return
            run_dir = _w._safe_dir(_w.OUTDIR, run)
            st = json.load(open(os.path.join(run_dir, 'tts_state.json'), encoding='utf-8'))
            items, skip, err = _w._build_fix_items(st, idx, vs, ve)
            if err:
                self._send(200, json.dumps({'ok': False, 'error': err}).encode('utf-8'),
                           'application/json')
                return
            req = {'run_dir': run,
                   'items': items,
                   'skip': skip,
                   'params': st.get('params') or {}}
            runid = self._spawn(_w.dispatch_movie_compose, req)
            self._send(200, json.dumps({'ok': True, 'runid': runid}).encode('utf-8'),
                       'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)[:200]}).encode('utf-8'),
                       'application/json')

    def _post_cloud_models(self):
        """【v1.4.98 云端页】拉取服务商可用模型 id 列表（三角色下拉数据源）。"""
        try:
            length = int(self.headers.get('Content-Length', 0))
            req = self._read_json(length, max_len=64 * 1024) or {}
            ids, err = _w.cloud_models_list(req.get('cloud'))
            self._send(200, json.dumps({'ok': bool(ids), 'models': ids or [],
                                        'error': err or ''}).encode('utf-8'),
                       'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'models': [],
                                        'error': str(e)[:160]}).encode('utf-8'),
                       'application/json')

    def _post_cloud_test(self):
        """【v1.4.98 云端路线】单角色连通性测试：{role: llm|vlm|tts} → 真实请求一发。"""
        try:
            length = int(self.headers.get('Content-Length', 0))
            req = self._read_json(length, max_len=64 * 1024) or {}
            role = str(req.get('role') or '')
            ok, detail = _w.cloud_test_role(role, req.get('cloud'))
            self._send(200, json.dumps({'ok': bool(ok), 'detail': detail}).encode('utf-8'),
                       'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'detail': str(e)[:160]}).encode('utf-8'),
                       'application/json')

    def _post_movie_tts(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            req = self._read_json(length, max_len=300 * 1024 * 1024)
            if req is None:
                self._send(200, json.dumps({'ok': False, 'error': '请求过大或读取失败'}).encode('utf-8'), 'application/json')
                return
            runid = self._spawn(_w.dispatch_movie_tts, req)
            self._send(200, json.dumps({'ok': True, 'runid': runid}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_movie_compose(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            req = self._read_json(length) if length else {}
            if req is None:
                req = {}
            runid = self._spawn(_w.dispatch_movie_compose, req)
            self._send(200, json.dumps({'ok': True, 'runid': runid}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_live_clip(self):
        """直播切片：本地直播录像 → 自动高光 → N 条原声切片。"""
        try:
            length = int(self.headers.get('Content-Length', 0))
            # v1.4.61：弹幕 XML 随请求体直传，一场直播几万条轻松超过 64KB——
            # 上限放到 8MB（仍远低于 _read_json 的 300MB 默认上限），否则大弹幕
            # 会被判「请求过大」返回 None → 前端只看到「未收到直播录像」。
            req = self._read_json(length, max_len=8 * 1024 * 1024)
            if req is None:
                req = {}
            runid = self._spawn(_w.dispatch_live_clip, req)
            self._send(200, json.dumps({'ok': True, 'runid': runid}).encode('utf-8'),
                       'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'),
                       'application/json')

    def _post_live_clip_cover(self):
        """v1.4.60：换封面——按用户指定时刻从源片重抽一帧，按导出画幅裁切后
        覆盖该切片的封面文件。时刻是**源片时间轴**（与候选 start/end 同坐标系）。"""
        try:
            length = int(self.headers.get('Content-Length', 0))
            req = json.loads(self.rfile.read(length).decode('utf-8') or '{}') if length else {}
            try:
                run_dir = _w._safe_dir(_w.OUTDIR, str(req.get('run_dir') or ''))
            except ValueError as _ve:
                raise RuntimeError('非法 run_dir：%s' % _ve)
            import live_clip as _LC
            draft = _LC.load_draft(str(run_dir))
            if not draft:
                raise RuntimeError('该任务没有切片草稿')
            cover_base = os.path.basename(str(req.get('cover') or '').replace('\\', '/'))
            if not (cover_base.startswith('cover') and cover_base.endswith('.jpg')):
                raise RuntimeError('封面文件名不合法')
            out_path = os.path.join(str(run_dir), cover_base)
            if not os.path.isfile(out_path):
                raise RuntimeError('封面文件不存在')
            vdur = float(draft.get('vdur') or 0)
            t = float(req.get('t') or 0)
            if not (0 <= t < (vdur or 1e9)):
                raise RuntimeError('封面时刻越界（0 ~ %.0f 秒）' % vdur)
            vp = str(draft.get('video_src') or '')
            if not vp or not os.path.isfile(vp):
                raise RuntimeError('源片不可访问，无法重抽封面')
            aspect = str(req.get('aspect') or draft.get('aspect_default') or 'blur')
            # v1.4.62：换封面沿用导出时的水平焦点，否则 crop 成片与封面横向错位
            focus = _LC._clamp_focus(req.get('focus'))
            _LC.rebuild_cover(vp, t, aspect, out_path, focus=focus)
            self._send(200, json.dumps({
                'ok': True, 'cover': os.path.basename(str(run_dir)) + '/' + cover_base,
            }).encode('utf-8'), 'application/json')
        except Exception as e:
            kind, msg = _classify_exception(e)
            self._send_err(500, kind, msg, stage='重抽封面', detail=str(e))

    def _post_live_clip_timeline(self):
        """v1.4.64 精剪阶段①：分析全片高能点（不替用户定成片）。"""
        try:
            length = int(self.headers.get('Content-Length', 0))
            req = self._read_json(length, max_len=8 * 1024 * 1024)
            if req is None:
                req = {}
            runid = self._spawn(_w.dispatch_live_clip_timeline, req)
            self._send(200, json.dumps({'ok': True, 'runid': runid}).encode('utf-8'),
                       'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'),
                       'application/json')

    def _post_live_clip_timeline_export(self):
        """v1.4.64 精剪阶段②：按时间轴顺序 + 每段音量拼成一条成片。"""
        try:
            length = int(self.headers.get('Content-Length', 0))
            req = self._read_json(length, max_len=512 * 1024)
            if req is None:
                req = {}
            runid = self._spawn(_w.dispatch_live_clip_timeline_export, req)
            self._send(200, json.dumps({'ok': True, 'runid': runid}).encode('utf-8'),
                       'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'),
                       'application/json')

    def _post_live_clip_summary(self):
        """v1.4.64 精剪：按需给单个高能点做一句中文摘要（本地 qwen3:8b，离线免 Key）。

        为什么按需而不是分析时批量生成：30 个点 × 3~5 秒 = 2 分钟，用户还没开始剪
        就要干等；只对「选中/需要命名」的点跑，单次 3 秒内出结果。"""
        try:
            length = int(self.headers.get('Content-Length', 0))
            req = json.loads(self.rfile.read(length).decode('utf-8') or '{}') if length else {}
            lines = req.get('lines')
            text = str(req.get('text') or '')
            if not isinstance(lines, list):
                lines = [{'text': text}]
            if not any(str(x.get('text') or '').strip() for x in lines if isinstance(x, dict)):
                self._send(200, json.dumps({'ok': False, 'error': '这段没有台词可总结'}).encode('utf-8'),
                           'application/json')
                return
            import live_clip as _LC
            title = _LC.summarize_segment(lines, timeout=45)
            self._send(200, json.dumps({'ok': True, 'title': title or ''},
                                       ensure_ascii=False).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)},
                                       ensure_ascii=False).encode('utf-8'), 'application/json')

    def _post_live_clip_export(self):
        """直播切片·阶段②：按用户调整后的段落清单导出。"""
        try:
            length = int(self.headers.get('Content-Length', 0))
            req = self._read_json(length, max_len=256 * 1024)
            if req is None:
                req = {}
            runid = self._spawn(_w.dispatch_live_clip_export, req)
            self._send(200, json.dumps({'ok': True, 'runid': runid}).encode('utf-8'),
                       'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'),
                       'application/json')

    def _post_reveal(self):
        """[P1 输出可发现性] 在系统文件管理器中显示成片位置。

        安全：路径必须过 _safe_join(OUTDIR, ...)，拒绝穿越；仅 Windows 用
        explorer /select, 其他平台返回 ok=False + 提示（前端 toast 展示路径）。"""
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = json.loads(self.rfile.read(length) if length else b'{}')
        except Exception:
            body = {}
        rel = str(body.get('file', '')).strip()
        if not rel:
            self._send_err(400, 'param', '缺少 file 参数', stage='参数校验')
            return
        full = _w._safe_join(_w.OUTDIR, rel)
        if not full or not os.path.exists(full):
            self._send_err(404, 'path', '文件不存在或不在成片目录内', stage='定位文件',
                           hint='该文件可能已被清理或移动。刷新「最近生成」列表确认。')
            return
        if os.name == 'nt':
            try:
                import subprocess as _sp
                # explorer /select,<path>：选中文件而非打开。shell=False，数组传参防注入。
                _sp.Popen(['explorer', '/select,', os.path.normpath(full)])
                self._send(200, json.dumps({'ok': True}).encode('utf-8'), 'application/json')
            except Exception as e:
                kind, m = _classify_exception(e)
                self._send_err(500, kind, m, stage='打开文件管理器', detail=str(e))
        else:
            # 非 Windows：告诉前端路径，让用户自己复制
            self._send(200, json.dumps({'ok': False, 'error': '当前系统不支持自动打开文件管理器',
                                        'path': full}).encode('utf-8'), 'application/json')

    def _post_audio_split(self):
        """分割片段：把某段配音按 frac 比例切成两个 wav，返回新文件与时长。"""
        try:
            length = int(self.headers.get('Content-Length', 0))
            data = self._read_json(length) if length else {}
            if data is None:
                data = {}
            try:
                rd = _w._safe_dir(_w.OUTDIR, str(data.get('run_dir') or ''))
            except ValueError:
                rd = None
            name = os.path.basename(str(data.get('name') or ''))
            if not rd or not name:
                self._send(400, json.dumps({'ok': False, 'error': 'missing/非法 run_dir 或 name'}).encode('utf-8'),
                           'application/json; charset=utf-8')
                return
            fp = os.path.join(rd, name)
            if not os.path.isfile(fp):
                self._send(404, json.dumps({'ok': False, 'error': '音频不存在'}).encode('utf-8'),
                           'application/json; charset=utf-8')
                return
            p1, p2, d1, d2, err = _w._split_audio_file(fp, data.get('frac', 0.5))
            if p1 is None:
                self._send(200, json.dumps({'ok': False, 'error': err or '切割失败'}).encode('utf-8'),
                           'application/json; charset=utf-8')
                return
            out = {'ok': True, 'd1': d1, 'd2': d2}
            for key, p in (('a1', p1), ('a2', p2)):
                out[key] = os.path.relpath(p, _w.OUTDIR).replace('\\', '/')
            self._send(200, json.dumps(out).encode('utf-8'), 'application/json; charset=utf-8')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)[:120]}).encode('utf-8'),
                       'application/json; charset=utf-8')

    def _post_export_voice_track(self):
        """换音色重配音·独立导出：把当前手动调整的配音按成片时间轴铺成一条 wav。"""
        try:
            length = int(self.headers.get('Content-Length', 0))
            data = self._read_json(length) if length else {}
            if data is None:
                data = {}
            rel, dur, err = _w._export_voice_track(data.get('run_dir'), data.get('items') or [])
            if err:
                self._send(200, json.dumps({'ok': False, 'error': err}).encode('utf-8'),
                           'application/json; charset=utf-8')
                return
            self._send(200, json.dumps({'ok': True, 'file': rel, 'dur': round(dur, 1)}).encode('utf-8'),
                       'application/json; charset=utf-8')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)[:120]}).encode('utf-8'),
                       'application/json; charset=utf-8')

    def _post_tts_single(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            req = self._read_json(length) if length else {}
            if req is None:
                req = {}
            runid = self._spawn(_w.dispatch_tts_single, req)
            self._send(200, json.dumps({'ok': True, 'runid': runid}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_tts_regen_all(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            req = self._read_json(length) if length else {}
            if req is None:
                req = {}
            runid = self._spawn(_w.dispatch_tts_regen_all, req)
            self._send(200, json.dumps({'ok': True, 'runid': runid}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_plan(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            req = self._read_json(length, max_len=300 * 1024 * 1024)
            if req is None:
                self._send(200, json.dumps({'ok': False, 'error': '请求过大(>300MB)或读取失败'}).encode('utf-8'), 'application/json')
                return
            # 【流程收敛 2026-10-29】解说类任务必须带剧情，否则一律拒绝。
            # 过去的做法：plot 留空时退化成「AI 识别画面」模式——AI 不知道这片子讲什么，
            # 只能按模板把视频均匀切段，用户看到的就是「解说和画面对不上」的乱剪。
            # 现在唯一流程是「先写剧情 → AI 按剧情剪」，所以这里必须写剧情才放行。
            # 注意：卡点（beatcut）是音乐节奏驱动，本来就不依赖剧情，不受此限制。
            if (req.get('type') or 'beatcut') == 'narrate' and not (req.get('plot') or '').strip():
                self._send(200, json.dumps({
                    'ok': False,
                    'error': '请先提供剧情（plot）再开始剪辑。'
                             '不告诉 AI 这片子讲了什么，它只能靠猜画面，剪出来的必然对不上。'})
                    .encode('utf-8'), 'application/json')
                return
            runid = self._spawn(_w._analyze_plan_job, req)
            self._send(200, json.dumps({'ok': True, 'runid': runid}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_confirm(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            req = self._read_json(length) if length else {}
            if req is None:
                req = {}
            runid = req.get('runid')
            if not runid or runid not in _w.PROGRESS or runid not in _w.PLANS:
                self._send(200, json.dumps({'ok': False, 'error': '方案不存在或已过期，请重新分析'}).encode('utf-8'), 'application/json')
                return
            nrunid = self._spawn(_w._render_plan_job, req)
            self._send(200, json.dumps({'ok': True, 'runid': nrunid}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_narrate_align(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data = json.loads(self.rfile.read(length).decode('utf-8') or '{}') if length else {}
            runid = data.get('runid')
            plan = _w.PLANS.get(runid) if runid else None
            if not plan or plan.get('type') != 'narrate':
                self._send(200, json.dumps({'ok': False, 'error': '方案不存在/已过期或不是解说方案，请重新分析'}).encode('utf-8'), 'application/json')
                return
            lines = [str(x).strip() for x in (data.get('lines') or []) if str(x).strip()]
            if not lines:
                self._send(200, json.dumps({'ok': False, 'error': '解说词为空'}).encode('utf-8'), 'application/json')
                return
            shots = plan.get('shots') or plan.get('segs') or []
            use_model = (str(data.get('mode') or 'auto').lower() != 'algo')
            segs, src = _w._align_shots_to_lines(shots, lines, plan.get('asr'),
                                             plan.get('params'), use_model=use_model)
            if not segs:
                self._send(200, json.dumps({'ok': False, 'error': '分镜重匹配失败'}).encode('utf-8'), 'application/json')
                return
            # 回写方案：后续 /api/confirm 直接用新分镜渲染
            plan['segs'] = segs
            plan['narr'] = lines
            plan['align_source'] = src
            # 缩略图是增强项：抽不到图仍要正常出方案，但**必须留下痕迹**。
            # 旧实现 `except: pass` 让所有分镜图变空白而接口仍报 ok:True，
            # 用户只会以为「这个视频没图」。这里在响应里带 thumbs_ok / thumbs_warn
            # 标志，并把告警写入 plan['warnings']，让前端能显示占位图而不是一片空白。
            # 注意：本方法是同步对齐接口，没有 runid 对应的 prog，故不调用宿主侧
            # 的告警辅助方法（webui_server 当时未暴露对应符号），直接把告警落到响应与 plan 上。
            thumbs_ok = False
            thumbs_warn = ''
            try:
                plan['thumbs'] = _w._plan_thumbs(plan['video'], segs,
                                              plan.get('run_dir') or os.path.dirname(plan['video']))
                thumbs_ok = bool(plan['thumbs'])
            except Exception as _te:
                plan['thumbs'] = {}
                thumbs_warn = '分镜缩略图生成失败（不影响解说与合成）：%s' % str(_te)[:120]
                plan.setdefault('warnings', []).append(thumbs_warn)
            rel = lambda p: (os.path.relpath(p, _w.OUTDIR).replace('\\', '/') if p and os.path.exists(p) else '')
            self._send(200, json.dumps({
                'ok': True, 'source': src, 'shots': len(shots),
                'thumbs_ok': thumbs_ok, 'thumbs_warn': thumbs_warn,
                'msg': ('已按解说词语义重新匹配分镜' if src == 'model' else '模型不可用，已按解说词长度比例分配分镜'),
                'segs': [{'i': i, 'start': round(a, 3), 'end': round(b, 3), 'caption': c,
                          'thumb': rel(plan.get('thumbs', {}).get(i))}
                         for i, ((a, b), c) in enumerate(zip(segs, lines))],
            }).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_instruct(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            if length > 300 * 1024 * 1024:
                self._send(200, json.dumps({'ok': False, 'error': '请求过大'}).encode('utf-8'), 'application/json')
                return
            req = self._read_json(length) or {}
            runid = self._spawn(_w.dispatch_instruct, req)
            self._send(200, json.dumps({'ok': True, 'runid': runid}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)}).encode('utf-8'), 'application/json')

    def _post_storage(self):
        try:
            self._send(200, json.dumps(self._storage_payload()).encode('utf-8'),
                       'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)[:180]}).encode('utf-8'), 'application/json')

    def _post_storage_autoclean(self):
        """v1.4.68：按保留策略清理残留/临时文件。body: {dry_run: bool}

        dry_run=true 只报「会删哪些、能省多少」，不真删；前端先用它给用户看清单。
        永远不碰有历史记录的成片目录（见 web_storage._AUTOCLEAN_GROUPS）。"""
        try:
            length = int(self.headers.get('Content-Length', 0))
            req = self._read_json(length, max_len=64 * 1024) or {}
            r = _w.storage_autoclean(dry_run=bool(req.get('dry_run')))
            self._send(200, json.dumps(r, ensure_ascii=False).encode('utf-8'),
                       'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)[:180]},
                                       ensure_ascii=False).encode('utf-8'), 'application/json')

    def _post_storage_delete(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            data = self._read_json(length, max_len=64 * 1024) or {}
            rel = (data.get('path') or '').replace('\\', '/')
            full = _w._storage_resolve_deletable(rel)
            if not full:
                raise RuntimeError('该路径不在可清理范围内，或尝试越权删除（已拒绝）')
            # v1.4.36：删成片目录时同步清理 history 中指向该目录的记录，
            # 避免留下「⚠️ 成片文件已丢失」的悬挂条目。
            purged = 0
            if rel.startswith('webui_output/') and os.path.isdir(full):
                prefix = rel[len('webui_output/'):].rstrip('/')
                if prefix:
                    purged = _w._purge_history_prefix(prefix)
            if os.path.isdir(full):
                shutil.rmtree(full)
            else:
                os.remove(full)
            self._send(200, json.dumps({'ok': True, 'purged': purged, 'scan': _w._storage_scan()}).encode('utf-8'), 'application/json')
        except Exception as e:
            self._send(200, json.dumps({'ok': False, 'error': str(e)[:180]}).encode('utf-8'), 'application/json')

    def _post_model_remove(self):
        try:
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))) or b'{}')
        except Exception:
            body = {}
        model = str(body.get('model', '')).strip()
        if not model:
            self._send_err(400, 'other', '缺少model参数', stage='参数校验',
                           hint='要删哪个本地模型？例如 qwen2.5:7b / llama3.1:8b。先到「🤖 AI 配置」确认名字。')
            return
        try:
            import subprocess as _sp
            r = _sp.run(['ollama', 'rm', model], capture_output=True, text=True, timeout=60)
            ok = (r.returncode == 0)
            msg = (r.stdout or r.stderr or '').strip()[:200]
            self._send(200, json.dumps({'ok': ok, 'msg': msg, 'error': '' if ok else msg}).encode('utf-8'), 'application/json')
        except Exception as e:
            kind, m = _classify_exception(e)
            self._send_err(500, kind, m, stage='ollama rm 模型',
                           detail=str(e), hint='请确认：1) ollama 服务还在跑；2) 模型名拼写正确。')

    # ==================== 路由表（精确匹配优先，前缀其次，均未命中 → 404） ====================
    GET_EXACT = {
        '/': '_get_index',
        '/api/ai/config': '_get_ai_config',
        '/api/ai/test': '_get_ai_test',
        '/api/ai_status': '_get_ai_status',
        # [v1.4.100] 前端一直用 GET 请求这个接口，但路由只登记在 POST_EXACT →
        # 从 v1.4.92 起「逐句对齐」面板恒 404。两边都登记，GET 为主。
        '/api/align_detail': '_get_align_detail',
        '/api/bili/search': '_get_bili_search',
        '/api/bili/status': '_get_bili_status',
        '/api/hardware': '_get_hardware',
        '/api/history': '_get_history',
        '/api/live_clip_draft': '_get_live_clip_draft',
        '/api/live_clip_timeline': '_get_live_clip_timeline',
        '/api/local/status': '_get_local_status',
        '/api/local/test': '_get_local_test',
        '/api/logs/tail': '_get_logs_tail',
        '/api/material/list': '_get_material_list',
        '/api/material/tags': '_get_material_tags',
        '/api/music/search': '_get_music_search',
        '/api/music/use': '_get_music_use',
        '/api/segment_candidates': '_get_segment_candidates',
        '/api/manual_review_summary': '_get_manual_review_summary',
        '/api/progress': '_get_progress',
        '/api/storage': '_get_storage',
        '/api/tasks': '_get_tasks',
        '/api/active_task': '_get_active_task',
        '/api/tts/voices': '_get_tts_voices',
        '/api/tts_recent': '_get_tts_recent',
        '/api/tts_reset': '_get_tts_reset',
        '/api/tts_state': '_get_tts_state',
        '/api/audio_peaks': '_get_audio_peaks',
        '/api/preview_proxy': '_get_preview_proxy',
        '/api/video_frame': '_get_video_frame',
        '/api/vlm/status': '_get_vlm_status',
        '/api/version_check': '_get_version_check',
        '/api/tts2/model/status': '_get_tts2_model_status',
        '/api/whisper/status': '_get_whisper_status',
        '/api/ollama/install': '_get_ollama_install',
        '/index.html': '_get_index',
    }
    GET_PREFIX = [
        ('/static/', '_get_static_files'),
        ('/media/', '_get_media_files'),
        ('/music_lib/', '_get_music_lib_files'),
        ('/material_lib/', '_get_material_lib_files'),
        ('/api/analyze/', '_get_analyze'),
    ]
    POST_EXACT = {
        '/api/ai/config': '_post_ai_config',
        '/api/analyze': '_post_analyze',
        '/api/render': '_post_render',
        '/api/ollama/install': '_post_ollama_install',
        '/api/ollama/cancel': '_post_ollama_cancel',
        '/api/beatcut': '_post_beatcut',
        '/api/bili/cancel': '_post_bili_cancel',
        '/api/bili/download': '_post_bili_download',
        '/api/build': '_post_build',
        '/api/cancel': '_post_cancel',
        '/api/active_task/clear': '_post_clear_active_task',
        '/api/confirm': '_post_confirm',
        '/api/cover': '_post_cover',
        '/api/deepseek_plot': '_post_deepseek_plot',
        '/api/history/clear': '_post_history_clear',
        '/api/history/delete': '_post_history_delete',
        '/api/instruct': '_post_instruct',
        '/api/local/pull': '_post_local_pull',
        '/api/material/delete': '_post_material_delete',
        '/api/material/meta': '_post_material_meta',
        '/api/material/from_upload': '_post_material_from_upload',
        '/api/material/save_from_media': '_post_material_save_from_media',
        '/api/material/upload': '_post_material_upload',
        '/api/mirror/scan': '_post_mirror_scan',
        '/api/model/remove': '_post_model_remove',
        '/api/movie_compose': '_post_movie_compose',
        '/api/cloud/test': '_post_cloud_test',
        '/api/cloud/models': '_post_cloud_models',
        '/api/movie_tts': '_post_movie_tts',
        '/api/live_clip': '_post_live_clip',
        '/api/live_clip/export': '_post_live_clip_export',
        '/api/live_clip_cover': '_post_live_clip_cover',
        '/api/live_clip_timeline': '_post_live_clip_timeline',
        '/api/live_clip_timeline/export': '_post_live_clip_timeline_export',
        '/api/live_clip/summary': '_post_live_clip_summary',
        '/api/align_detail': '_get_align_detail',
        '/api/narrate': '_post_narrate',
        '/api/fix_segment': '_post_fix_segment',
        '/api/manual_selection': '_post_manual_selection',
        '/api/narrate/align': '_post_narrate_align',
        '/api/narrate_movie': '_post_narrate_movie',
        '/api/plan': '_post_plan',
        '/api/storage': '_post_storage',
        '/api/storage/delete': '_post_storage_delete',
        '/api/storage/autoclean': '_post_storage_autoclean',
        '/api/tts/cosyvoice/add_voice': '_post_tts_cosyvoice_add_voice',
        '/api/tts/cosyvoice/install': '_post_tts_cosyvoice_install',
        '/api/tts/cosyvoice/voices': '_post_tts_cosyvoice_voices',
        '/api/tts/install': '_post_tts_install',
        '/api/tts/install_chattts': '_post_tts_install_chattts',
        '/api/tts/model/download': '_post_tts_model_download',
        '/api/tts/model/uninstall': '_post_tts_model_uninstall',
        '/api/tts2/model/download': '_post_tts2_model_download',
        '/api/tts2/model/cancel': '_post_tts2_model_cancel',
        '/api/tts2/env/install': '_post_tts2_env_install',
        '/api/tts/test': '_post_tts_test',
        '/api/tts_regen_all': '_post_tts_regen_all',
        '/api/regen_segment': '_post_regen_segment',
        '/api/audio_split': '_post_audio_split',
        '/api/recommend_segments': '_post_recommend_segments',
        '/api/reveal': '_post_reveal',
        '/api/export_voice_track': '_post_export_voice_track',
        '/api/tts_single': '_post_tts_single',
        '/api/upload/chunk': '_post_upload_chunk',
        '/api/upload/done': '_post_upload_done',
        '/api/upload/init': '_post_upload_init',
        '/api/vlm/pull': '_post_vlm_pull',
        '/api/whisper/download': '_post_whisper_download',
    }

    def do_GET(self):
        path = _w.urlparse(self.path).path
        h = self.GET_EXACT.get(path)
        if h is None:
            for prefix, hname in self.GET_PREFIX:
                if path.startswith(prefix):
                    h = hname
                    break
        if h:
            getattr(self, h)()
        else:
            self._send(404, b'not found')

    def do_POST(self):
        path = _w.urlparse(self.path).path
        h = self.POST_EXACT.get(path)
        if h:
            getattr(self, h)()
        else:
            self._send(404, b'not found')



def _autoclean_on_boot(delay=8.0, log=None):
    """启动后台自清：按保留策略删残留/临时文件（默认关闭）。

    为什么延迟 8 秒：启动瞬间用户通常已经在点「分析」，这时候去 rmtree
    一批目录会抢磁盘 IO，反而让第一条任务变慢。"""
    import logging          # 本模块只在 start_server 里 import 过，这里单独取一次
    try:
        time.sleep(delay)
        cfg = _w.storage_cfg()
        if not cfg.get('auto_clean'):
            return
        r = _w.storage_autoclean(cfg=cfg)
        n = len(r.get('removed') or [])
        if n:
            _m = (r.get('freed') or 0) / 1048576.0
            (log or logging.getLogger('framecut.storage')).info(
                '[STORAGE] 自动清理 %d 项，释放 %.1f MB（保留 %d 天 / 最多 %d 个）',
                n, _m, cfg['keep_days'], cfg['keep_max'])
    except Exception as e:      # 自清失败绝不能影响启动
        (log or logging.getLogger('framecut.storage')).info('[STORAGE] 自动清理跳过: %s', e)


def start_server(port=8765, open_browser=True):
    # v1.4.80 数据目录外置：打包态首启时，若用户目录下还没有数据、而程序目录
    # 旁留着旧数据（老版本 _internal\webui_output 等），自动搬过去——此后升级
    # 只需换 exe。源码态是空操作（数据根=HERE）。必须在建目录之前跑，否则
    # makedirs 会先造出空数据根目录，导致「需要迁移」的判断失真。
    try:
        import paths as _paths
        _mv, _nt = _paths.auto_migrate_if_needed(_w.HERE)
        if _mv:
            print('[数据迁移] 已把旧数据搬到用户目录：%s' % '、'.join(_mv))
        for _n in _nt:
            print('[数据迁移] %s' % _n)
    except Exception as _e:
        print('[数据迁移] 跳过（不阻断启动）：%s' % str(_e)[:200])
    os.makedirs(_w.WORKDIR, exist_ok=True)
    os.makedirs(_w.OUTDIR, exist_ok=True)
    _w.ensure_default_images()
    # 日志配置：RotatingFileHandler 自动轮转，防止日志无限增长
    import logging
    from logging.handlers import RotatingFileHandler
    _log_file = os.path.join(_w.WORKDIR, 'framecut.log')
    _handler = RotatingFileHandler(_log_file, maxBytes=5*1024*1024, backupCount=3, encoding='utf-8')
    _handler.setFormatter(logging.Formatter('%(asctime)s [%(name)s] %(levelname)s: %(message)s'))
    logging.getLogger().addHandler(_handler)
    logging.getLogger().setLevel(logging.INFO)
    # 应用启动即后台唤起 Ollama；只启动服务，不自动安装或下载模型。
    try:
        _w.ensure_ollama_service_async()
    except Exception:
        pass
    # v1.4.68 启动自清：默认关闭，只在用户显式打开 storage.auto_clean 后才做。
    # 放后台线程 + 延迟，别和「用户打开就要点的分析」抢磁盘。
    threading.Thread(target=_autoclean_on_boot, name='storage-autoclean',
                     daemon=True).start()
    host = os.environ.get('HOST', '127.0.0.1')
    srv = ThreadingHTTPServer((host, port), Handler)
    url = f'http://{host}:{port}/'
    print('=' * 52)
    print('  [Spring Video Studio] started')
    print('  Open in browser:', url)
    print('  Press Ctrl+C to stop')
    _fok, _fmsg = _w.font_selfcheck()      # 启动自检：无中文字体时提前告警，别等成片全是方框
    if not _fok:
        print('  ' + _fmsg, flush=True)
    print('=' * 52, flush=True)
    if open_browser and host in ('127.0.0.1', 'localhost'):
        threading.Timer(0.7, lambda: webbrowser_open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        # 退出前收掉所有仍在跑的 ffmpeg：否则 Ctrl+C / 关掉命令行窗口后，
        # 子进程变孤儿继续占满 CPU 并往已失效的 run_dir 写文件。
        _kill_all_child_processes()


def _content_disposition(filename, disposition='attachment'):
    """构造 Content-Disposition 头（RFC 6266）。

    HTTP 头按标准只能带 latin-1 字符，直接把中文文件名拼进去会抛
    `UnicodeEncodeError: 'latin-1' codec can't encode characters` ——
    异常发生在 send_header 里，整个响应变成 500，前端请求一直挂着。
    这里给 ASCII 兜底名 + filename* 传 UTF-8（浏览器按 RFC 5987 取后者）。
    顺带剔除引号/换行，避免文件名把头部结构搞坏。"""
    import urllib.parse as _up
    safe_ascii = ''.join(ch if ord(ch) < 128 else '_' for ch in (filename or ''))
    for bad in ('\\', '"', '\r', '\n', '\t'):
        safe_ascii = safe_ascii.replace(bad, '_')
    safe_ascii = safe_ascii.strip() or 'download'
    utf8_part = _up.quote(filename or '', safe='')
    return "%s; filename=\"%s\"; filename*=UTF-8''%s" % (disposition, safe_ascii, utf8_part)


def _evict_finished_progress(keep=100):
    """淘汰 PROGRESS 里的旧条目，防止长驻进程内存无限增长。

    只能淘汰**已结束**的任务。旧条件只看 `k not in RUN_PROCS`，而 RUN_PROCS 仅在
    ffmpeg 真正执行的窗口内有条目——正在跑 Whisper / LLM / 配音的任务会被误淘汰：
    前端 /api/progress 查不到（一直轮询到超时才提示），取消按钮也失效
    （/api/cancel 判定「未知 run」），任务白跑完还占着并发名额。"""
    if len(_w.PROGRESS) <= keep:
        return
    with _w._PROC_LOCK:
        active = set(_w.RUN_PROCS.keys())
    for k in list(_w.PROGRESS.keys())[:-keep]:
        if k in active:
            continue
        if not _w.PROGRESS[k].get('done'):
            continue          # 仍在运行，绝不淘汰
        _w.PROGRESS.pop(k, None)


def _kill_all_child_processes():
    """终止 RUN_PROCS 中登记的全部子进程（进程退出与 /api/cancel 复用同一逻辑）。"""
    try:
        with _w._PROC_LOCK:
            procs = list(_w.RUN_PROCS.values())
            _w.RUN_PROCS.clear()
    except Exception:
        procs = []
    for p in procs:
        try:
            p.terminate()
        except Exception:
            pass
    for p in procs:
        try:
            p.wait(timeout=3)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass


atexit.register(_kill_all_child_processes)


def webbrowser_open(url):
    # Windows 下 webbrowser.open 经常静默失败（默认浏览器关联异常时不报错也不开），
    # os.startfile 走 ShellExecute，是 Windows 上最可靠的开 URL 方式。
    try:
        if sys.platform == 'win32':
            os.startfile(url)
        else:
            import webbrowser
            webbrowser.open(url)
    except Exception as e:
        print(f'  [warn] 自动打开浏览器失败: {e}，请手动访问 {url}', flush=True)


# ---------------------------------------------------------------------------
# 公共符号注入回宿主命名空间（保持 webui_server.X 旧入口；覆盖宿主文件末尾的
# None 占位绑定）。
# ---------------------------------------------------------------------------
for _name in (
    'Handler',
    'MIME',
    'start_server',
    '_content_disposition',
    '_evict_finished_progress',
    '_kill_all_child_processes',
    'webbrowser_open',
):
    setattr(_w, _name, globals()[_name])
