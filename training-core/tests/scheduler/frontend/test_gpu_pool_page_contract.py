"""GPU 池调度页面的前端契约测试：归属、i18n 完整性与端点编码。"""
from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import json
import re
from pathlib import Path


PLUGIN_ROOT = plugin_paths_for(__file__).root
FRONTEND = PLUGIN_ROOT / 'frontend'


def _leaves(value: object, prefix: str = '') -> dict[str, str]:
    """把嵌套 i18n 字典展平为「点分键 → 文案」映射，非字符串叶子直接断言失败。"""
    if isinstance(value, dict):
        result: dict[str, str] = {}
        for key, child in value.items():
            result.update(_leaves(child, f'{prefix}.{key}' if prefix else key))
        return result
    assert isinstance(value, str), f'{prefix} must be a localized string'
    return {prefix: value}


def test_gpu_pool_page_is_owned_by_scheduler_and_uses_its_own_api_contract():
    """GPU 池页面归属调度器命名空间，使用专属端点且不含裸 any、UUID 手输与原始网络调用。"""
    source = (FRONTEND / 'SchedulerGpuPools.vue').read_text(encoding='utf-8')
    assert '<script setup lang="ts">' in source
    assert re.search(r'\bany\b', source) is None
    assert 'useSchedulerApi' in source
    assert 'useSchedulerI18n' in source
    assert 'schedulerEndpoints.gpuPools.list' in source
    assert 'schedulerEndpoints.gpuPools.catalog' in source
    assert 'schedulerEndpoints.gpuPools.upsert' in source
    assert 'schedulerEndpoints.gpuPools.setDeviceState' in source
    assert "hasPermission('plugin.training-core.training.scheduler.admin')" in source
    assert 'window.confirm' not in source
    assert 'Node UUID' not in source
    assert '节点 UUID' not in source
    assert 'v-text-field v-model.trim="deviceState.node_uuid"' not in source
    assert 'scheduler-gpu-pools__mobile-list' in source
    assert 'scheduler-gpu-pools__mobile-card' in source
    assert 'scheduler-gpu-pools__mobile-meta' in source
    assert '@container gpu-inventory (max-width: 599px)' in source
    assert 'container-type: inline-size' in source
    assert 'training_scheduler.gpuPools.labels.noMembers' in source
    # 并入后调度页面属于 training-core：不得残留旧插件身份，也不得引用其他插件命名空间。
    assert 'training-scheduler' not in source
    assert 'import axios' not in source
    assert 'new WebSocket' not in source


def test_scheduler_gpu_pool_locales_are_complete_and_non_empty():
    """中英文语言包的调度器键集合一致且文案非空。"""
    locales = {
        locale: _leaves(
            json.loads((FRONTEND / 'i18n' / f'{locale}.json').read_text(encoding='utf-8'))[
                'training_scheduler'
            ],
        )
        for locale in ('zh-CN', 'en')
    }
    assert locales['zh-CN'].keys() == locales['en'].keys()
    for entries in locales.values():
        assert all(value.strip() for value in entries.values())


def test_scheduler_endpoint_builder_encodes_pool_slug():
    """端点构造器对池 slug 做 URL 编码，并指向 training-core 的 GPU 池路径。"""
    source = (FRONTEND / 'composables' / 'schedulerEndpoints.ts').read_text(encoding='utf-8')
    assert 'encodeURIComponent' in source
    assert "'/api/plugins/training-core'" in source
    assert "path('gpu-pools', slug, 'delete')" in source
    assert "path('gpu-catalog')" in source
