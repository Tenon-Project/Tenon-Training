"""V3 数据路径禁用动态属性访问的静态边界测试。"""
from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

from pathlib import Path

import pytest


pytestmark = pytest.mark.unit


_PLUGIN_ROOT = plugin_paths_for(__file__).root
_V3_SOURCES = (
    _PLUGIN_ROOT / "backend" / "scheduler" / "repositories.py",
    _PLUGIN_ROOT / "backend" / "scheduler" / "rendezvous_cache.py",
    _PLUGIN_ROOT / "backend" / "scheduler" / "services" / "inventory_v3.py",
    _PLUGIN_ROOT / "backend" / "scheduler" / "services" / "allocation_v3.py",
    _PLUGIN_ROOT / "backend" / "scheduler" / "services" / "fair_share_v3.py",
    _PLUGIN_ROOT / "backend" / "scheduler" / "services" / "cancellation_v3.py",
    _PLUGIN_ROOT / "backend" / "scheduler" / "services" / "completion_v3.py",
    _PLUGIN_ROOT / "backend" / "scheduler" / "services" / "priority_aging_v3.py",
    _PLUGIN_ROOT / "backend" / "scheduler" / "services" / "queue_alerts_v3.py",
    _PLUGIN_ROOT / "backend" / "scheduler" / "services" / "gpu_alerts_v3.py",
    _PLUGIN_ROOT / "backend" / "scheduler" / "services" / "reconciliation_v3.py",
    _PLUGIN_ROOT / "backend" / "scheduler" / "services" / "submission_v3.py",
)
_FORBIDDEN_DYNAMIC_ATTRIBUTES = (
    "getattr(",
    "setattr(",
    "hasattr(",
    "__getattr__",
    "__setattr__",
)


@pytest.mark.parametrize("source_path", _V3_SOURCES, ids=lambda path: path.name)
def test_v3_data_paths_do_not_use_dynamic_attribute_access(source_path: Path) -> None:
    """V3 仓储与各服务源码中不得出现 getattr/setattr/hasattr 等动态属性访问。"""
    source = source_path.read_text(encoding="utf-8")

    assert not [
        token
        for token in _FORBIDDEN_DYNAMIC_ATTRIBUTES
        if token in source
    ], source_path
