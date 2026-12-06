# -*- coding: utf-8 -*-
"""Studio 同模板四配色：入口、色板和持久化接线的静态回归钉。"""

import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DESKTOP = os.path.join(ROOT, 'static', 'desktop')
THEMES = {
    'teal': '#c8ef72',
    'indigo': '#91a7ff',
    'amber': '#f2b96c',
    'light': '#16796b',
}


def _load(name):
    with open(os.path.join(DESKTOP, name), encoding='utf-8') as f:
        return f.read()


def test_studio_has_four_distinct_complete_palettes():
    css = _load('studio.css')
    for theme, accent in THEMES.items():
        selector = ('html[data-pro-ui][data-theme=%s]' % theme)
        assert selector in css, 'Studio 覆盖层缺少主题：%s' % theme
        start = css.index(selector)
        block = css[start:css.index('}', start)]
        for token in ('--bg:', '--panel:', '--panel2:', '--card:', '--txt:',
                      '--muted:', '--line:', '--acc:', '--on-acc:'):
            assert token in block, '%s 缺少 %s' % (theme, token)
        assert '--acc:%s' % accent in block


def test_same_template_exposes_four_toolbar_choices_and_settings_select():
    html = _load('index.html')
    choices = re.findall(r'data-theme-choice="([^"]+)"', html)
    assert choices == list(THEMES), '主工具栏必须提供同模板四配色入口'
    assert 'id="themePicker"' in html
    for theme in THEMES:
        assert '<option value="%s">' % theme in html
    assert html.count('class="np-wrap"') == 1, '配色切换不得复制或更换 Studio 模板'


def test_theme_controls_sync_and_persist_with_busted_cache():
    html = _load('index.html')
    js = _load('desktop.js')
    assert html.count('?v=114') == 3
    assert "localStorage.setItem('fcTheme', t)" in js
    assert "localStorage.getItem('fcTheme')" in js
    assert "document.querySelectorAll('[data-theme-choice]')" in js
    assert "b.classList.toggle('on', on)" in js
    assert "b.setAttribute('aria-pressed'" in js
    assert "el.addEventListener('change', () => applyTheme(el.value))" in js
