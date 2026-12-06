# -*- coding: utf-8 -*-
"""v1.4.112 模型中心 / 下载中心分离契约。

模型中心只列本机已安装模型；下载中心只列缺失模型。选择模型、硬件推荐和
故障提示都只能保存配置或跳转，不能隐式调用下载接口。前端筛选与进度数字
用 Node 真跑，避免只靠源码关键字钉住一个实际上不可用的界面。
"""

import json
import os
import subprocess


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DESKTOP = os.path.join(ROOT, 'static', 'desktop')
JS = os.path.join(DESKTOP, 'desktop.js')


def _load(name):
    with open(os.path.join(DESKTOP, name), encoding='utf-8') as f:
        return f.read()


def _between(src, start, end):
    return src[src.index(start):src.index(end, src.index(start))]


def test_two_centers_have_independent_panes_and_controls():
    html = _load('index.html')
    models = _between(html, 'data-set-pane="models"', 'data-set-pane="downloads"')
    downloads = _between(html, 'data-set-pane="downloads"', 'data-set-pane="advanced"')
    for el_id in ('setLocalPick', 'setVlmPick', 'setWhisperModel',
                  'tts2InstalledList', 'btnGoDownloads'):
        assert 'id="%s"' % el_id in models
    for el_id in ('downloadLocalPick', 'downloadVlmPick', 'downloadWhisperPick',
                  'btnPullLocal', 'btnPullVlm', 'btnWhisperDl', 'btnGoModels'):
        assert 'id="%s"' % el_id in downloads
    for progress_id in ('localPullWrap', 'localPullFill', 'localPullMeta',
                        'vlmPullWrap', 'vlmPullFill', 'vlmPullMeta'):
        assert 'id="%s"' % progress_id in downloads
    assert 'data-set-tab="downloads"' in html
    assert 'id="btnPullLocal"' not in models and 'id="btnPullVlm"' not in models


def test_model_and_download_lists_follow_opposite_install_predicates():
    js = _load('desktop.js')
    installed_fn = _between(js, 'function _fillModelPick', 'function _fillDownloadPick')
    download_fn = _between(js, 'function _fillDownloadPick', 'function _pullBar')
    assert 'if(!_modelInstalled(names, m.tag)) return;' in installed_fn
    assert '（未下载）' not in installed_fn
    assert '暂无已安装模型，请到下载中心下载' in installed_fn
    assert 'catalog.filter(m => !_modelInstalled(installed, m.tag)' in download_fn
    assert '全部已下载' in download_fn
    assert '_sameModel(n, tag)' in js, '必须按完整模型名判断，不能按 qwen3 家族前缀误判'


def test_only_explicit_download_buttons_can_call_pull_apis():
    js = _load('desktop.js')
    local_switch = _between(js, "$('setLocalPick').addEventListener", "$('setVlmPick').addEventListener")
    vlm_switch = _between(js, "$('setVlmPick').addEventListener", '/* ── 硬件一键配置')
    hardware = _between(js, "$('btnHwApply').addEventListener", '// 设置打开期间轮询')
    for block in (local_switch, vlm_switch, hardware):
        assert '/api/local/pull' not in block
        assert '/api/vlm/pull' not in block
        assert '/api/whisper/download' not in block
        assert ".click()" not in block
    assert '请在下载中心手动点击下载' in hardware
    local_btn = _between(js, "$('btnPullLocal').addEventListener", "$('btnPullVlm').addEventListener")
    vlm_btn = _between(js, "$('btnPullVlm').addEventListener", "$('btnGoDownloads').addEventListener")
    assert "$('downloadLocalPick').value" in local_btn
    assert "$('downloadVlmPick').value" in vlm_btn
    assert 'if(!m)' in local_btn and 'if(!m)' in vlm_btn


def test_download_progress_uses_shared_byte_formatter():
    js = _load('desktop.js')
    pull_bar = _between(js, 'function _pullBar', 'async function fillModelCenter')
    assert '_progressMeta(pct, done, total, speed' in pull_bar
    assert 'pull_mb_done' in js and 'pull_mb_total' in js and 'pull_speed' in js
    assert 'dl_mb_done' in js and 'dl_mb_total' in js and 'dl_speed' in js


_NODE_HARNESS = r'''
const fs = require('fs');
const raw = fs.readFileSync(process.env.FC_JS, 'utf8');
const lines = raw.split('\n');
function blockOf(prefix){
  const start = lines.findIndex(l => l.startsWith(prefix));
  if(start < 0) throw new Error('not found: ' + prefix);
  let depth = 0, started = false;
  for(let i = start; i < lines.length; i++){
    for(const ch of lines[i]){
      if(ch === '{'){ depth++; started = true; }
      else if(ch === '}'){ depth--; }
    }
    if(started && depth === 0) return lines.slice(start, i + 1).join('\n');
  }
  throw new Error('no end: ' + prefix);
}
function makeSel(){
  let html = '', value = '';
  return {
    dataset: {}, style: {}, disabled: false, options: [],
    set innerHTML(v){
      html = v;
      this.options = [...v.matchAll(/<option value="([^"]*)"[^>]*>(.*?)<\/option>/g)]
        .map(m => ({value:m[1], text:m[2]}));
      value = this.options.length ? this.options[0].value : '';
    },
    get innerHTML(){ return html; },
    set value(v){ value = v; }, get value(){ return value; }
  };
}
const els = {};
function $(id){ return els[id] || (els[id] = {style:{}, textContent:''}); }
function _esc(s){ return String(s == null ? '' : s).replace(/&/g, '&amp;'); }
const src = [
  blockOf('function _sameModel'),
  blockOf('function _modelInstalled'),
  blockOf('function _fillModelPick'),
  blockOf('function _fillDownloadPick'),
  blockOf('function _fmtDur'),
  blockOf('function _speedMB'),
  blockOf('function _fmtMB(mb)'),
  blockOf('function _progressMeta'),
  blockOf('function _pullBar'),
  'state.run = run;'
].join('\n');
const catalog = [
  {tag:'qwen3:8b', label:'qwen3:8b', size:'5GB'},
  {tag:'qwen3:14b-q4_K_M', label:'qwen3:14b', size:'9GB'},
  {tag:'qwen2.5:3b', label:'qwen2.5:3b', size:'2GB'}
];
const state = {};
new Function('$', '_esc', 'catalog', 'state', src + `
function run(){
  const installed = ['qwen3:8b', 'custom-local:latest'];
  const pick = makeSel(), dl = makeSel();
  _fillModelPick(pick, catalog, 'qwen3:8b', installed, false);
  _fillDownloadPick(dl, catalog, installed, false, '');
  const out = {
    installedValues: pick.options.map(o => o.value),
    installedTexts: pick.options.map(o => o.text),
    missingValues: dl.options.map(o => o.value),
    selected: pick.value,
    prefixCollision: _modelInstalled(installed, 'qwen3:14b-q4_K_M')
  };
  _fillDownloadPick(dl, catalog, ['qwen3:8b', 'qwen3:14b-q4_K_M', 'qwen2.5:3b'], false, '');
  out.allDownloaded = {disabled:dl.disabled, value:dl.value, text:dl.options[0].text};
  _fillModelPick(pick, catalog, '', [], false);
  out.noInstalled = {disabled:pick.disabled, value:pick.value, options:pick.options.map(o => o.value)};
  _pullBar('wrap', 'fill', 'meta', true, 42, 2867.2, 6800, '30 MB/s');
  out.progress = $('meta').textContent;
  out.width = $('fill').style.width;
  return out;
}`)($, _esc, catalog, state);
// $ 在页面里按 id 取元素；筛选下拉的元素不需要注册进进度条容器。
const out = state.run();
console.log(JSON.stringify(out));
'''


def test_frontend_filters_and_progress_actually_run():
    env = dict(os.environ)
    env['FC_JS'] = JS
    p = subprocess.run(['node', '-'], input=_NODE_HARNESS, capture_output=True,
                       text=True, encoding='utf-8', env=env, timeout=60, cwd=ROOT)
    assert p.returncode == 0, 'harness 失败 rc=%s err=%s' % (
        p.returncode, (p.stderr or '')[-1200:])
    out = json.loads(p.stdout.strip().splitlines()[-1])
    assert out['installedValues'] == ['qwen3:8b', 'custom-local:latest']
    assert all('已装' in text for text in out['installedTexts'])
    assert out['missingValues'] == ['qwen3:14b-q4_K_M', 'qwen2.5:3b']
    assert out['selected'] == 'qwen3:8b'
    assert out['prefixCollision'] is False
    assert out['allDownloaded'] == {
        'disabled': True, 'value': '', 'text': '全部已下载'}
    assert out['noInstalled']['disabled'] is True
    assert out['noInstalled']['value'] == ''
    assert out['noInstalled']['options'] == ['']
    assert out['width'] == '42%'
    for token in ('42%', '2.80 GB / 6.64 GB', '30 MB/s', '预计剩余'):
        assert token in out['progress']
