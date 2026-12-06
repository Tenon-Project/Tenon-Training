"""按文件路径加载同插件内的夹具测试模块。

插件目录名带连字符（``training-runner-venv``），不能作为常规包路径导入；
重组后 ``plugins.<dir>`` 形式的历史导入全部失效。这里用
``importlib.util.spec_from_file_location`` 直接按文件加载，避免依赖目录名
是否合法标识符，也避免跨插件同名 ``tests`` 包互相覆盖。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

_MODULE_PREFIX = 'training_runner_venv_fixture_'
_LOADED: dict[str, ModuleType] = {}


def load_test_module(name: str) -> ModuleType:
    """加载 ``tests/<name>.py`` 并缓存，重复调用返回同一模块对象。

    Args:
        name: 不含 ``.py`` 的模块文件名，例如 ``test_dispatch_v3``。

    Returns:
        已执行的测试模块对象。

    Raises:
        FileNotFoundError: 目标文件不存在。
    """
    cached = _LOADED.get(name)
    if cached is not None:
        return cached
    path = Path(__file__).resolve().parent / f'{name}.py'
    if not path.is_file():
        raise FileNotFoundError(f'fixture test module not found: {path}')
    module_name = f'{_MODULE_PREFIX}{name}'
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f'cannot load fixture test module: {path}')
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    _LOADED[name] = module
    return module


__all__ = ['load_test_module']
