"""加载 training-cvat 插件清单与 hooks 的测试辅助工具。

插件目录名含连字符，无法作为合法包路径导入，因此按文件路径加载 hooks 模块，
再与 plugin.yaml 合并出有效清单供测试断言。
"""

from __future__ import annotations

import copy
from functools import lru_cache
import importlib.util
import sys
from pathlib import Path

import yaml


PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_MODULE_NAME = 'training_cvat_manifest_hooks'


def _load_hooks_module():
    """按文件路径加载训练 CVAT 插件的 hooks 模块。

    ``training-cvat`` 目录名带连字符，``plugins.training-cvat.backend.hooks``
    不是合法模块路径。宿主加载器同样用 ``spec_from_file_location`` 注册
    ``plugins.<id>.backend``；这里复刻该做法并缓存结果。

    Returns:
        已执行的 ``backend/hooks.py`` 模块对象。
    """
    cached = sys.modules.get(_MODULE_NAME)
    if cached is not None:
        return cached
    backend_root = PLUGIN_ROOT / 'backend'
    package_name = f'{_MODULE_NAME}_backend'
    if package_name not in sys.modules:
        package_spec = importlib.util.spec_from_file_location(
            package_name,
            backend_root / '__init__.py',
            submodule_search_locations=[str(backend_root)],
        )
        if package_spec is None or package_spec.loader is None:
            raise RuntimeError('无法加载 training-cvat backend 包')
        package = importlib.util.module_from_spec(package_spec)
        sys.modules[package_name] = package
        package_spec.loader.exec_module(package)
    spec = importlib.util.spec_from_file_location(
        _MODULE_NAME, backend_root / 'hooks.py'
    )
    if spec is None or spec.loader is None:
        raise RuntimeError('无法加载 training-cvat hooks 模块')
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


@lru_cache(maxsize=1)
def _cached_effective_manifest() -> dict:
    """合并 hooks 声明与 plugin.yaml，结果缓存复用。"""
    from src.plugin_sdk.hook_registry import HookRegistry

    hooks = _load_hooks_module()
    manifest = yaml.safe_load((PLUGIN_ROOT / 'plugin.yaml').read_text(encoding='utf-8')) or {}
    return HookRegistry.merge_with_yaml(HookRegistry.collect(hooks), manifest, 'training-cvat')


def effective_manifest() -> dict:
    """返回有效清单的深拷贝，避免调用方改动缓存对象。"""
    return copy.deepcopy(_cached_effective_manifest())
