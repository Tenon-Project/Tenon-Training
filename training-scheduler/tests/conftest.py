"""Shared fixtures and sys.path setup for training-scheduler tests."""
from __future__ import annotations

import os
import sys
import warnings
from importlib import import_module
from pathlib import Path
from types import ModuleType

import pytest
from django.apps import apps as django_apps

# Plugin dirs use hyphens, so they aren't importable as `plugins.training-scheduler`.
# Inject the plugin root onto sys.path for plugin-local service imports.
PLUGIN_ROOT = Path(__file__).resolve().parents[1]
plugin_root_str = str(PLUGIN_ROOT)
if plugin_root_str not in sys.path:
    sys.path.insert(0, plugin_root_str)
TEST_ROOT = Path(__file__).resolve().parent
test_root_str = str(TEST_ROOT)
if test_root_str not in sys.path:
    sys.path.insert(0, test_root_str)

# 依赖插件可能声明 sensitive cache namespace。必须在 session 夹具和惰性
# 加载运行前提供宿主拥有的测试主密钥，不能依赖其他测试留下的进程环境。
os.environ.setdefault('PLUGIN_SECRET_MASTER_KEY', 'test-training-scheduler-cache-key')

_ORIGINAL_GET_MODEL = django_apps.get_model


def _get_model_alias(app_label, model_name=None, require_ready=True):
    if app_label == 'training_scheduler':
        if not model_name:
            raise LookupError("No model name provided for training_scheduler alias")
        from src.apps.plugin.core.database import PluginModelRegistry

        model = PluginModelRegistry.get('training-scheduler', model_name)
        if model is None:
            raise LookupError(f"training_scheduler model not registered: {model_name}")
        return model
    return _ORIGINAL_GET_MODEL(app_label, model_name, require_ready=require_ready)


django_apps.get_model = _get_model_alias


def _manifest() -> dict:
    from src.apps.plugin.core.loader import PluginLoader
    from src.apps.plugin.permissions import get_manifest_permission_names
    from src.plugin_sdk.hook_registry import HookRegistry

    loader = PluginLoader()
    loaded = loader.get_loaded_plugin('training-scheduler')
    if loaded is not None:
        return loaded['manifest']
    raw = loader.load_manifest(str(PLUGIN_ROOT))
    plugin_class = loader._find_plugin_class(
        'training-scheduler',
        str(PLUGIN_ROOT / 'backend'),
        raw,
        sandbox_disabled=False,
        permissions=get_manifest_permission_names(raw),
    )
    hook_defs = plugin_class._hook_definitions
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', DeprecationWarning)
        return HookRegistry.merge_with_yaml(hook_defs, raw, 'training-scheduler')


def runtime_plugin_apis() -> ModuleType:
    """返回宿主已加载的 training-scheduler 运行时 API 模块。

    测试目录为便于直测服务会把插件根目录加入 ``sys.path``，这会产生与
    宿主 loader 不同的 ``backend`` 模块实例。真实 HTTP 路由必须配置宿主
    已加载实例，避免测试替换点落到未参与请求的副本上。
    """
    from src.apps.plugin.core.manager import plugin_manager

    adapter = plugin_manager.registry.get_plugin('training-scheduler')
    if adapter is None:
        raise RuntimeError('training-scheduler runtime is not loaded')
    scheduler_api = import_module(f'{type(adapter.sdk_service).__module__}.api.scheduler')
    return scheduler_api.plugin_apis


def _seed_plugin_row(manifest) -> None:
    from src.apps.plugin.models import Plugin as PluginModel
    from src.apps.plugin.permissions import get_manifest_approval_ids

    permissions = get_manifest_approval_ids(manifest)
    PluginModel.objects.update_or_create(
        name='training-scheduler',
        defaults={
            'version': manifest.get('version', '0.1.0'),
            'status': 'enabled',
            'manifest': _json_safe_manifest(manifest),
            'approved_permissions': permissions,
            'sandbox_disabled': False,
            'sandbox_confirmed': False,
        },
    )


def _core_manifest() -> dict:
    from src.apps.plugin.core.loader import PluginLoader
    from src.apps.plugin.permissions import get_manifest_permission_names
    from src.plugin_sdk.hook_registry import HookRegistry

    core_root = PLUGIN_ROOT.parent / 'training-core'
    loader = PluginLoader()
    loaded = loader.get_loaded_plugin('training-core')
    if loaded is not None:
        return loaded['manifest']
    raw = loader.load_manifest(str(core_root))
    plugin_class = loader._find_plugin_class(
        'training-core',
        str(core_root / 'backend'),
        raw,
        sandbox_disabled=False,
        permissions=get_manifest_permission_names(raw),
    )
    return HookRegistry.merge_with_yaml(
        plugin_class._hook_definitions, raw, 'training-core'
    )


def _seed_core_plugin_row() -> None:
    from src.apps.plugin.models import Plugin as PluginModel
    from src.apps.plugin.permissions import get_manifest_approval_ids

    manifest = _core_manifest()
    PluginModel.objects.update_or_create(
        name='training-core',
        defaults={
            'version': manifest.get('version', '0.1.0'),
            'status': 'enabled',
            'manifest': _json_safe_manifest(manifest),
            'approved_permissions': get_manifest_approval_ids(manifest),
            'sandbox_disabled': False,
            'sandbox_confirmed': False,
        },
    )


def _json_safe_manifest(value):
    """将有效 manifest 转为可写入 JSONField 的测试快照。"""
    if callable(value):
        return None
    if isinstance(value, dict):
        return {
            str(key): converted
            for key, item in value.items()
            if (converted := _json_safe_manifest(item)) is not None
        }
    if isinstance(value, (list, tuple)):
        return [
            converted
            for item in value
            if (converted := _json_safe_manifest(item)) is not None
        ]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _ensure_training_scheduler_tables(manifest) -> None:
    """Materialize training-scheduler dynamic models + tables once per session."""
    from src.apps.plugin.core.manager import plugin_manager

    _seed_core_plugin_row()

    # A registry-only removal loses the runtime instance without running its
    # cleanup stack.  That leaks worker handlers and scheduler jobs into later
    # plugin reloads in the same process, which is precisely the lifecycle
    # behavior these integration fixtures must preserve.
    plugin_manager._unload_runtime_plugin('training-scheduler')
    plugin_manager._unload_runtime_plugin('training-core')
    plugin_manager._loading_plugins.discard('training-core')
    plugin_manager.load_plugin('training-core')

    plugin_manager._loading_plugins.discard('training-scheduler')
    plugin_manager.load_plugin('training-scheduler')
    if plugin_manager.registry.get_plugin('training-scheduler') is None:
        raise RuntimeError('training-scheduler runtime failed to load')


@pytest.fixture(scope='session')
def django_db_setup(django_db_setup, django_db_blocker):
    manifest = _manifest()
    with django_db_blocker.unblock():
        try:
            _seed_plugin_row(manifest)
            _ensure_training_scheduler_tables(manifest)
        finally:
            # 插件加载会在连接上留下未结束的事务/游标；session 级 fixture 若
            # 直接返回，后续 transaction=True 测试写宿主表（如 node_base_info）
            # 会撞上 "database table is locked"。这里显式归还连接。
            from django.db import connections

            for alias in list(connections):
                connections[alias].close()


@pytest.fixture(autouse=True)
def _ensure_training_scheduler_plugin_row(request):
    """Refresh plugin row and clean scheduler tables around each DB test."""
    # API V3 的 FakeHost 契约不需要也不应初始化 Django；本机缺少与项目匹配的
    # Django 5.2 运行时时，仍可运行这种纯 SDK 单元测试。
    if request.node.get_closest_marker("unit") is not None:
        yield
        return
    request.getfixturevalue("transactional_db")
    manifest = _manifest()
    _seed_plugin_row(manifest)
    _seed_core_plugin_row()
    _delete_training_scheduler_rows(manifest)
    yield
    _delete_training_scheduler_rows(manifest)
    try:
        runtime_plugin_apis().reset_plugin_apis()
    except Exception:
        pass


def _delete_training_scheduler_rows(manifest):
    from django.db import connection

    from src.apps.plugin.core.database import (
        PluginModelRegistry,
        normalize_database_models,
        normalize_plugin_table_name,
    )
    with connection.constraint_checks_disabled():
        with connection.cursor() as cursor:
            # gang 执行记录由 scheduler 写入 training-core 的模型表，handle 上有
            # 唯一约束；scheduler 套件不清这张表会让后续用例插入固定 handle 时
            # 撞 UNIQUE constraint。
            gang_model = PluginModelRegistry.get('training-core', 'TrainingGangExecution')
            if gang_model is not None:
                cursor.execute(
                    f'DELETE FROM {connection.ops.quote_name(gang_model._meta.db_table)}'
                )
            for model_def in reversed(normalize_database_models(manifest.get('database_models') or [])):
                table_name = normalize_plugin_table_name('training-scheduler', model_def['table'])
                cursor.execute(f'DELETE FROM {connection.ops.quote_name(table_name)}')

    for model_def in reversed(manifest.get('database_models') or []):
        name = model_def.get('name')
        if not name:
            continue
        model = PluginModelRegistry.get('training-scheduler', name)
        if model is None:
            continue
        model.objects.all().delete()
