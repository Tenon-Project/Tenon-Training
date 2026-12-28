"""training-cvat 测试的共享夹具与导入路径配置。"""

from __future__ import annotations
from src.tests.plugin_modules import REPOSITORY_ROOT

import sys
from pathlib import Path

import pytest
from src.plugin_sdk.runtime import bind_context


PLUGIN_ROOT = Path(__file__).resolve().parents[1]
TESTS_ROOT = Path(__file__).resolve().parent
for path in (PLUGIN_ROOT, TESTS_ROOT, REPOSITORY_ROOT):
    value = str(path)
    if value not in sys.path:
        sys.path.insert(0, value)

@pytest.fixture(autouse=True)
def _bind_declared_cvat_data_context():
    """每个测试隔离 V3 数据宿主，测试不得再建立动态 ORM 注册表。"""
    from v3_fixtures import declared_data_host

    with bind_context(declared_data_host().context()):
        yield
