"""导航菜单与响应式分页的回归用例。

覆盖两个真实缺陷：
  * 前端组件声明的 ``menu_title_key`` / ``menu_parent_title_key`` 在 i18n 中缺失，
    英文界面回退到硬编码中文。
  * 960–1279px 断点使用分页切片渲染项目列表，却没有翻页入口，第 11 条起不可达。
"""
from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import json
import re
from pathlib import Path

import pytest


PLUGIN_ROOT = plugin_paths_for(__file__).root
FRONTEND_DIR = PLUGIN_ROOT / 'frontend'
HOOKS_PATH = PLUGIN_ROOT / 'backend' / 'hooks.py'
LOCALES = ('zh-CN.json', 'en.json', 'en-US.json')

_NAV_KEY_RE = re.compile(r'menu(?:_parent)?_title_key="([^"]+)"')


def _locale(locale: str) -> dict[str, object]:
    return json.loads((FRONTEND_DIR / 'i18n' / locale).read_text(encoding='utf-8'))


def _lookup(messages: dict[str, object], dotted: str) -> object:
    """按点路径读取 i18n 值，缺失时返回 None。"""
    node: object = messages
    for part in dotted.split('.'):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _declared_navigation_keys() -> set[str]:
    """收集 manifest 声明的全部导航文案键。"""
    source = HOOKS_PATH.read_text(encoding='utf-8')
    return set(_NAV_KEY_RE.findall(source))


def test_every_declared_navigation_key_is_translated() -> None:
    """导航键必须存在于所有语言包，否则英文界面回退成中文。"""
    keys = _declared_navigation_keys()
    assert keys, 'hooks.py 应声明至少一个导航文案键'

    for locale in LOCALES:
        messages = _locale(locale)
        missing = sorted(key for key in keys if _lookup(messages, key) is None)
        assert not missing, f'{locale} 缺少导航文案键: {missing}'


def test_navigation_keys_are_localized_not_copied_from_chinese() -> None:
    """英文导航文案不得与中文完全相同，避免硬编码中文泄漏到英文界面。"""
    zh = _locale('zh-CN.json')
    en = _locale('en.json')
    same = [
        key for key in _declared_navigation_keys()
        if _lookup(zh, key) == _lookup(en, key)
    ]
    assert not same, f'英文导航文案与中文相同: {sorted(same)}'


def test_all_locales_declare_the_same_keys() -> None:
    """三个语言包必须保持键集一致，避免运行期缺键。"""
    key_sets = {}
    for locale in LOCALES:
        def walk(node: object, prefix: str = '') -> set[str]:
            if isinstance(node, dict):
                found: set[str] = set()
                for key, value in node.items():
                    found |= walk(value, f'{prefix}{key}.')
                return found
            return {prefix}
        key_sets[locale] = walk(_locale(locale))

    baseline = key_sets[LOCALES[0]]
    for locale in LOCALES[1:]:
        assert key_sets[locale] == baseline, f'{locale} 与 {LOCALES[0]} 键集不一致'


def test_compact_breakpoint_renders_pagination_controls() -> None:
    """Below md, the sliced mobile list has controls; tablet/desktop use one table paginator."""
    source = (FRONTEND_DIR / 'TrainingProjectsList.vue').read_text(encoding='utf-8')
    template = source.split('</template>', 1)[0] if source.count('</template>') == 1 else source.split('<script', 1)[0]
    mobile_at = template.index('class="d-md-none training-projects__mobile-list"')
    mobile = template[mobile_at:]
    assert 'v-for="item in pagedProjects"' in mobile
    assert 'v-if="mobilePages > 1" class="training-projects__mobile-pagination"' in mobile
    assert '@click="mobilePage -= 1"' in mobile
    assert '@click="mobilePage += 1"' in mobile
    assert ':disabled="mobilePage <= 1"' in mobile
    assert ':disabled="mobilePage >= mobilePages"' in mobile
    table = template[template.index('class="d-none d-md-block training-projects__table-surface"'):mobile_at]
    assert '<v-data-table' in table
    assert ':items="filteredProjects"' in table
    assert ':items-per-page-options="[10, 20, 50]"' in table
    assert 'training-projects__mobile-pagination' not in table
    assert 'training-projects__compact-pagination' not in template


@pytest.mark.parametrize(
    ('component', 'endpoint_marker'),
    (
        ('DatasetCompare.vue', 'datasets.detail'),
        ('TrackingSdkGuide.vue', 'tracking.sdkGuide'),
    ),
)
def test_reference_pages_report_load_failure(component: str, endpoint_marker: str) -> None:
    """静默请求失败的页面必须提供错误状态与重试，而不是渲染空白。"""
    source = (FRONTEND_DIR / component).read_text(encoding='utf-8')

    assert endpoint_marker in source, f'{component} 应调用 {endpoint_marker}'
    assert 'loadState' in source, f'{component} 缺少加载状态'
    assert "'error'" in source, f'{component} 缺少错误状态'
    assert 'try {' in source and re.search(r'\bcatch\s*(?:\([^)]*\)\s*)?\{', source), f'{component} 必须捕获请求失败'
    assert "loadState.value = 'error'" in source
