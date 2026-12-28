"""training-workspace 集成测试夹具：按隔离包名加载 training-core 后端。

提供按文件路径加载带连字符目录模块的辅助函数，以及在 training-workspace
之外注册 training-core 数据模型的会话级夹具与逐用例清场夹具。
"""
from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import importlib
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest


GROUP_ROOT = plugin_paths_for(__file__).root.parent
CORE_BACKEND_ROOT = GROUP_ROOT / "training-core" / "backend"
CORE_PACKAGE = "training_core_integration_backend"


def _load_core_module(module_name: str, relative_path: str):
    """按文件路径加载 training-core backend 模块。

    ``training-core`` 目录名带连字符，无法作为常规包路径导入；这里复刻宿主
    加载器的做法：先注册包对象，再用 ``spec_from_file_location`` 逐个加载。

    Args:
        module_name: 注册到 ``sys.modules`` 的完整模块名。
        relative_path: 相对 ``training-core/backend`` 的模块路径（不含 ``.py``，
            用 ``/`` 分隔子模块）。

    Returns:
        已执行的模块对象。
    """
    cached = sys.modules.get(module_name)
    if cached is not None:
        return cached
    target = CORE_BACKEND_ROOT / f"{relative_path}.py"
    if not target.is_file():
        raise FileNotFoundError(f"training-core 模块不存在: {target}")
    parent_name, _, leaf = module_name.rpartition(".")
    if parent_name and parent_name not in sys.modules:
        parent_dir = CORE_BACKEND_ROOT / relative_path.rsplit("/", 1)[0] if "/" in relative_path else CORE_BACKEND_ROOT
        parent_spec = importlib.util.spec_from_file_location(
            parent_name,
            parent_dir / "__init__.py",
            submodule_search_locations=[str(parent_dir)],
        )
        if parent_spec is None or parent_spec.loader is None:
            raise RuntimeError(f"无法加载 {parent_name} 包")
        parent_module = importlib.util.module_from_spec(parent_spec)
        sys.modules[parent_name] = parent_module
        parent_spec.loader.exec_module(parent_module)
    spec = importlib.util.spec_from_file_location(module_name, target)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 {module_name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def core_training_runtime(django_db_setup, django_db_blocker):
    """在 training-workspace 之外，以隔离包名加载 training-core。

    Args:
        django_db_setup: Django 会话级数据库初始化夹具。
        django_db_blocker: 用于临时放开数据库访问阻止的夹具。

    Returns:
        含模型映射、模型定义与各服务模块的命名空间对象。
    """
    from src.apps.plugin.core.database import PluginModelRegistry, register_api_v2_models

    package = sys.modules.get(CORE_PACKAGE)
    if package is None:
        package = types.ModuleType(CORE_PACKAGE)
        package.__package__ = CORE_PACKAGE
        package.__path__ = [str(CORE_BACKEND_ROOT)]
        sys.modules[CORE_PACKAGE] = package

    holder: dict[str, object] = {}
    package._get_plugin = lambda: holder.get("plugin")
    definitions = _load_core_module(f"{CORE_PACKAGE}.model_definitions", "model_definitions")
    scheduler_definitions = _load_core_module(
        f"{CORE_PACKAGE}.scheduler_model_definitions", "scheduler/model_definitions"
    )
    # 宿主 loader 按 effective manifest（core 100 + scheduler 子包 15 个
    # @model Hook 声明）物化 training-core 表。这里必须注册同一集合：只注册
    # core 侧会与同进程内经 manifest 注册的其它测试包指纹冲突
    # （PluginDatabaseError: API v2 插件模型声明已变化）。
    all_models = [
        *definitions.DATABASE_MODELS,
        *scheduler_definitions.SCHEDULER_DATABASE_MODELS,
    ]

    plugin = SimpleNamespace()
    holder["plugin"] = plugin
    with django_db_blocker.unblock():
        register_api_v2_models("training-core", all_models)

    models = {
        definition["name"]: PluginModelRegistry.get(
            "training-core", definition["name"]
        )
        for definition in all_models
    }

    return SimpleNamespace(
        models=models,
        model_definitions=definitions,
        dtos=_load_core_module(f"{CORE_PACKAGE}.dtos", "dtos"),
        code_delivery=_load_core_module(
            f"{CORE_PACKAGE}.services.code_delivery", "services/code_delivery"
        ),
        job_query=_load_core_module(
            f"{CORE_PACKAGE}.services.job_query", "services/job_query"
        ),
        submission=_load_core_module(
            f"{CORE_PACKAGE}.services.submission", "services/submission"
        ),
        settlement=_load_core_module(
            f"{CORE_PACKAGE}.services.settlement", "services/settlement"
        ),
        storage_accounting=_load_core_module(
            f"{CORE_PACKAGE}.repositories.storage_accounting",
            "repositories/storage_accounting",
        ),
    )


@pytest.fixture(scope="session", autouse=True)
def _prepare_core_training_models(request):
    """会话内存在 django_db 用例时预先注册 training-core 数据模型。"""
    test_root = Path(__file__).resolve().parent
    if any(item.path.is_relative_to(test_root) and item.get_closest_marker("django_db") is not None
           for item in request.session.items):
        request.getfixturevalue("core_training_runtime")


@pytest.fixture(autouse=True)
def _isolate_core_training_models(request):
    """在数据库用例前后清空 training-core 相关模型数据，保证用例互相隔离。"""
    if request.node.get_closest_marker("django_db") is None:
        yield
        return
    core_training_runtime = request.getfixturevalue("core_training_runtime")
    names = (
        "StorageUsageLedger",
        "StorageUsageCurrent",
        "StorageAllocation",
        "StorageReservation",
        "StorageQuotaScope",
        "JobOutboxEvent",
        "TrainingJobAttempt",
        "TrainingJob",
        "CodeSnapshot",
        "CodeUploadPackage",
        "CodeRepository",
        "EnvPresetVersion",
        "EnvPreset",
        "Experiment",
        "ProjectMember",
        "Project",
        "UserResourcePool",
    )
    for name in names:
        core_training_runtime.models[name].objects.all().delete()
    yield
    for name in names:
        core_training_runtime.models[name].objects.all().delete()
