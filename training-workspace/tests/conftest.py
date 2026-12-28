"""training-workspace 测试夹具与导入路径准备。

把插件根目录、``python/`` 顶层包目录与 tests 根目录加入 ``sys.path``，
使 tests/runtime 下的用例能按独立顶层包名导入运行时网关、Agent 与推理
Broker；并提供插件数据模型的注册与逐用例清场夹具。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest


PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

# 运行时网关、Agent 与推理 Broker 以独立顶层包（workspace_runtime_gateway 等）
# 交付，实际源码位于插件内的 python/ 目录；tests/runtime 下的用例按该顶层
# 包名导入，未把 python/ 加入搜索路径时整批用例在收集阶段就失败。
PYTHON_ROOT = PLUGIN_ROOT / "python"
if str(PYTHON_ROOT) not in sys.path:
    sys.path.insert(0, str(PYTHON_ROOT))

TEST_ROOT = Path(__file__).resolve().parent
if str(TEST_ROOT) not in sys.path:
    sys.path.insert(0, str(TEST_ROOT))


def _load_model_definitions():
    """按文件路径加载插件模型定义。

    插件目录名带连字符（``training-workspace``），无法作为常规包路径导入。
    共享加载器会注册 ``plugins.<id>.backend`` 命名空间；这里要求执行
    ``backend/__init__.py``，因为模型定义依赖其建立的插件上下文。

    Returns:
        含 ``DATABASE_MODELS`` 的模型定义模块。
    """
    from src.tests.plugin_modules import load_plugin_module

    return load_plugin_module(
        'training-workspace', 'model_definitions', exec_package_init=True,
    )


@pytest.fixture(scope="session")
def workspace_database(django_db_setup, django_db_blocker):
    """注册插件 API v2 数据模型并返回按名称索引的模型映射。

    Args:
        django_db_setup: Django 会话级数据库初始化夹具。
        django_db_blocker: 用于临时放开数据库访问阻止的夹具。

    Returns:
        模型名称到已注册 ORM 模型类的字典。
    """
    from src.apps.plugin.core.database import PluginModelRegistry, register_api_v2_models

    database_models = _load_model_definitions().DATABASE_MODELS

    with django_db_blocker.unblock():
        register_api_v2_models("training-workspace", database_models)
    return {
        definition["name"]: PluginModelRegistry.get(
            "training-workspace", definition["name"]
        )
        for definition in database_models
    }


@pytest.fixture(scope="session", autouse=True)
def _prepare_workspace_models(request):
    """会话内存在 django_db 用例时预先注册插件数据模型。"""
    if any(item.path.is_relative_to(TEST_ROOT) and item.get_closest_marker("django_db") is not None
           for item in request.session.items):
        request.getfixturevalue("workspace_database")


@pytest.fixture(autouse=True)
def _isolate_workspace_models(request):
    """在数据库用例前后清空工作区相关模型数据，保证用例互相隔离。"""
    if request.node.get_closest_marker("django_db") is None:
        yield
        return
    workspace_database = request.getfixturevalue("workspace_database")
    names = (
        "WorkspaceEnvOutbox",
        "WorkspaceEnvRequest",
        "WorkspaceEnvPreview",
        "WorkspaceEnvAttempt",
        "WorkspaceEnvBuild",
        "WorkspaceEnvTarget",
        "WorkspaceEnvRevision",
        "WorkspaceEnvHead",
        "WorkspaceStorageAccountingOutbox",
        "WorkspaceStorageGovernanceTask",
        "WorkspaceStorageUsage",
        "WorkspaceTrafficUsage",
        "WorkspaceRuntimeTemplateVersion",
        "WorkspaceRecoveryPoint",
        "WorkspaceImageBinding",
        "WorkspaceCapabilityGrant",
        "WorkspaceCredentialGrant",
        "WorkspaceRuntimeBinding",
        "WorkspaceReservation",
        "WorkspaceOperation",
        "WorkspaceGitBinding",
        "Workspace",
        "WorkspaceQuotaLock",
        "WorkspaceUserAdmission",
    )
    for name in names:
        workspace_database[name].objects.all().delete()
    yield
    for name in names:
        workspace_database[name].objects.all().delete()
