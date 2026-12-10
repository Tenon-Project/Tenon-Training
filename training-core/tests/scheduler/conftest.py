"""Shared fixtures and sys.path setup for the training-core scheduler suite.

本目录是原 training-scheduler 插件的测试套件（2026-12 并入 training-core）。
调度器子包的模型与 Hook 由宿主以 training-core 插件名义加载，这里只负责
保证插件行可用、每用例隔离调度器表数据，并把宿主服务实例的测试缝暴露给
HTTP 用例。
"""
from __future__ import annotations

import os
import sys
from importlib import import_module
from pathlib import Path
from types import ModuleType

import pytest

# 插件目录名带连字符，无法按包名导入。父级 conftest 已把插件根与 tests 根
# 注入 sys.path；本目录还需注入自身根，供 ``compute_test_helpers`` 等
# 套件内辅助模块导入。
TEST_ROOT = Path(__file__).resolve().parent
test_root_str = str(TEST_ROOT)
if test_root_str not in sys.path:
    sys.path.insert(0, test_root_str)

# 依赖插件可能声明 sensitive cache namespace。必须在 session 夹具和惰性
# 加载运行前提供宿主拥有的测试主密钥，不能依赖其他测试留下的进程环境。
os.environ.setdefault('PLUGIN_SECRET_MASTER_KEY', 'test-training-core-cache-key')

# 调度器子包并入后注册的模型（宿主按 training-core 登记）；TrainingGangExecution
# 是 core 的 gang 执行记录表，handle 上有唯一约束，残留会让后续用例插入固定
# handle 时撞 UNIQUE constraint。删除顺序子表先于父表（GpuAllocation 先于
# GpuDevice、QueueEntry 先于 GangSet），否则运行期建表的外键会在 COMMIT 时
# 因残留引用报 FOREIGN KEY constraint failed。
_SCHEDULER_MODEL_NAMES = (
    'QueueEntry', 'GangMemberStateFact', 'GangMemberDispatchPlan',
    'GangRendezvousSecretBinding', 'GangRendezvousPortLease',
    'GpuAllocation', 'GangSet', 'GpuResourcePoolNode', 'GpuResourcePoolDevice',
    'GpuDevice', 'GpuResourcePool', 'MaintenanceDrainLease',
    'JobAllocationGuard', 'NodeComputeGuard', 'NodeComputeReservation',
)


def _manifest() -> dict:
    from training_core_manifest_utils import effective_manifest

    return effective_manifest()


def _seed_core_plugin_row() -> None:
    """Insert/refresh the training-core Plugin row so the loader considers it enabled."""
    manifest = _manifest()
    from src.apps.plugin.models import Plugin as PluginModel
    from src.apps.plugin.permissions import get_manifest_approval_ids

    all_perms = get_manifest_approval_ids(manifest)
    db_plugin, _ = PluginModel.objects.get_or_create(
        name='training-core',
        defaults={
            'status': 'enabled',
            'approved_permissions': all_perms,
            'sandbox_disabled': False,
            'sandbox_confirmed': False,
        },
    )
    if set(all_perms) - set(db_plugin.approved_permissions or []):
        db_plugin.approved_permissions = all_perms
    db_plugin.status = 'enabled'
    db_plugin.sandbox_disabled = False
    db_plugin.sandbox_confirmed = False
    db_plugin.save(update_fields=[
        'approved_permissions', 'status', 'sandbox_disabled', 'sandbox_confirmed',
    ])


def _ensure_training_core_loaded() -> None:
    """Load the training-core plugin once per session (含调度器子包模型与 Hook)."""
    from src.apps.plugin.core.manager import plugin_manager

    # 仅从注册表移除会丢掉运行时实例却不走清理栈，把 worker handler 与
    # 调度任务泄漏到同进程的后续加载里；必须走完整的卸载流程。
    plugin_manager._unload_runtime_plugin('training-core')
    plugin_manager._loading_plugins.discard('training-core')
    plugin_manager.load_plugin('training-core')
    if plugin_manager.registry.get_plugin('training-core') is None:
        raise RuntimeError('training-core runtime failed to load')


def _scheduler_service_module() -> ModuleType:
    """返回宿主已加载的调度器服务模块实例。

    测试目录为便于直测服务会把插件根目录加入 ``sys.path``，这会产生与
    宿主 loader 不同的 ``backend`` 模块实例。``configure_plugin_apis``
    之类的测试缝必须落在实际参与请求的宿主实例上，否则替换点会落到
    未参与请求的副本上。
    """
    from src.apps.plugin.core.manager import plugin_manager

    adapter = plugin_manager.registry.get_plugin('training-core')
    if adapter is None:
        raise RuntimeError('training-core runtime is not loaded')
    return import_module(
        f'{type(adapter.sdk_service).__module__}.scheduler.services.plugin_apis_v3'
    )


@pytest.fixture(scope='session')
def django_db_setup(django_db_setup, django_db_blocker):
    with django_db_blocker.unblock():
        try:
            _seed_core_plugin_row()
            _ensure_training_core_loaded()
        finally:
            # 插件加载会在连接上留下未结束的事务/游标；session 级 fixture 若
            # 直接返回，后续 transaction=True 测试写宿主表（如 node_base_info）
            # 会撞上 "database table is locked"。这里显式归还连接。
            from django.db import connections

            for alias in list(connections):
                connections[alias].close()


@pytest.fixture(autouse=True)
def _ensure_scheduler_test_environment(request):
    """Refresh the plugin row and isolate scheduler tables around each DB test."""
    # API V3 的 FakeHost 契约不需要也不应初始化 Django；本机缺少与项目匹配的
    # Django 5.2 运行时时，仍可运行这种纯 SDK 单元测试。
    if request.node.get_closest_marker("unit") is not None:
        yield
        return
    request.getfixturevalue("transactional_db")
    _seed_core_plugin_row()
    _delete_scheduler_rows()
    yield
    _delete_scheduler_rows()
    try:
        _scheduler_service_module().reset_plugin_apis()
    except Exception:
        pass


def _delete_scheduler_rows() -> None:
    """Clear scheduler subpackage model data plus the core gang execution table."""
    from src.apps.plugin.core.database import PluginModelRegistry

    for name in ('TrainingGangExecution', *_SCHEDULER_MODEL_NAMES):
        model = PluginModelRegistry.get('training-core', name)
        if model is None:
            continue
        model.objects.all().delete()
