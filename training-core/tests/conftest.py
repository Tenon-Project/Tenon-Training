"""Shared fixtures and sys.path setup for training-core tests."""
import sys
from pathlib import Path

import pytest
from src.apps.plugin.core.venv_manager import plugin_venv_manager

# Plugin dirs use hyphens, so they aren't importable as `plugins.training-core`.
# Inject the plugin root onto sys.path so `from backend.models import ...` works.
PLUGIN_ROOT = Path(__file__).resolve().parents[1]
TESTS_ROOT = Path(__file__).resolve().parent
plugin_root_str = str(PLUGIN_ROOT)
if plugin_root_str not in sys.path:
    sys.path.insert(0, plugin_root_str)
sdk_src = PLUGIN_ROOT / 'sdk' / 'src'
sdk_src_str = str(sdk_src)
if sdk_src_str not in sys.path:
    sys.path.insert(0, sdk_src_str)
plugin_site_packages = plugin_venv_manager.site_packages_dir(str(PLUGIN_ROOT))
if Path(plugin_site_packages).is_dir() and plugin_site_packages not in sys.path:
    sys.path.insert(0, plugin_site_packages)
tests_root_str = str(TESTS_ROOT)
if tests_root_str not in sys.path:
    sys.path.insert(0, tests_root_str)

from training_core_manifest_utils import effective_manifest  # noqa: E402


def _manifest() -> dict:
    return effective_manifest()


def _seed_plugin_row(manifest) -> None:
    """Insert/refresh the Plugin DB row so the loader considers training-core enabled."""
    from src.apps.plugin.models import Plugin as PluginModel
    from src.apps.plugin.permissions import get_manifest_approval_ids

    all_perms = get_manifest_approval_ids(manifest)
    db_plugin, created = PluginModel.objects.get_or_create(
        name='training-core',
        defaults={
            'status': 'enabled',
            'approved_permissions': all_perms,
            'sandbox_disabled': False,
            'sandbox_confirmed': False,
        },
    )
    if not created:
        if set(all_perms) - set(db_plugin.approved_permissions or []):
            db_plugin.approved_permissions = all_perms
        db_plugin.status = 'enabled'
        db_plugin.sandbox_disabled = False
        db_plugin.sandbox_confirmed = False
        db_plugin.save(update_fields=[
            'approved_permissions', 'status', 'sandbox_disabled', 'sandbox_confirmed',
        ])
    from src.apps.plugin.core.definitions import (
        invalidate_manifest_sync_cache,
        is_registered_audit_action,
        sync_manifest_definitions,
    )

    if not is_registered_audit_action(
        'training-core', 'core.outbox.replayed', 'TrainingCore',
    ):
        invalidate_manifest_sync_cache('training-core')
        sync_manifest_definitions('training-core', manifest)


def _ensure_training_core_tables(manifest) -> None:
    """Materialize training-core dynamic models + their tables on the live DB.

    Runs once during ``django_db_setup`` (outside any per-test transaction) so
    the schema persists for the whole session. The loader's own
    ``register_models`` does the same thing, but we also force it here so tests
    are robust to a plugin that fails partway through host load.
    """
    from src.apps.plugin.core.manager import plugin_manager

    plugin_manager._unload_runtime_plugin('training-core')
    plugin_manager._loading_plugins.discard('training-core')
    plugin_manager.load_plugin('training-core')


@pytest.fixture
def ensure_training_core_runtime():
    return _ensure_training_core_runtime


def _ensure_training_core_runtime(manifest) -> None:
    """在前序测试重置宿主注册表后恢复插件实例与声明式路由。"""
    from src.apps.plugin.core.manager import plugin_manager
    from src.apps.plugin.core.manifest_v2 import normalize_api_v2_data_contract

    plugin = plugin_manager.registry.get_plugin('training-core')
    loaded = plugin_manager._loader.get_loaded_plugin('training-core')
    if plugin is not None and loaded is not None and loaded.get('instance') is plugin:
        expected_models = {
            grant.name
            for grant in normalize_api_v2_data_contract(manifest).plugin_models
            if grant.operations
        }
        capability_set = plugin.context.capability_set
        actual_models = {
            grant.name for grant in (capability_set.plugin_models or ())
        }
        service_module = sys.modules.get(type(plugin.sdk_service).__module__)
        try:
            module_plugin = service_module._get_plugin() if service_module is not None else None
        except AttributeError:
            module_plugin = None
        if expected_models <= actual_models and module_plugin is plugin.sdk_service:
            from src.apps.agent.models import AgentOperationModule

            if not AgentOperationModule.objects.filter(module_id='training-core').exists():
                plugin_manager._sync_plugin_to_db(plugin, sandbox_disabled=False)
                plugin_manager._loader._register_agent_tool_modules(plugin, loaded['manifest'])
            # 用例间的工具注册表清理（见 _ensure_training_core_plugin_row 的
            # finally 命名空间移除）会移除本插件投影进宿主 Agent 工具注册表的
            # 条目；sync 幂等（已注册的跳过、缺失的补注册），这里自愈补回，
            # 保证本用例内 LLM 可见工具集合完整。
            from src.apps.agent.tools.plugin_tools import sync_plugin_agent_tools

            sync_plugin_agent_tools()
            return
    plugin_manager._unload_runtime_plugin('training-core')
    plugin_manager._loading_plugins.discard('training-core')
    plugin_manager.load_plugin('training-core')


def _bind_test_backend_to_loaded_plugin():
    """Bind collection-time ``backend`` imports to the host-loaded instance.

    The plugin directory contains a hyphen, so the host loads the package as
    ``plugins.training-core.backend`` while these tests import ``backend`` from
    ``PLUGIN_ROOT``.  Keep the test module's instance reference and SDK context
    aligned with the real host-loaded plugin for the duration of each DB test.
    """
    import backend
    from src.apps.plugin.core.manager import plugin_manager
    from src.plugin_sdk.runtime import bind_context

    # pipeline 模块族存在循环引用（pipeline_operations ⇄ pipeline），必须
    # 在绑定宿主插件实例之前先导入一次，确保 facade 模块加载期导入
    # pipeline_operations 时模块已完整初始化（否则后续 import 可能拿到
    # 部分初始化的模块对象）。
    import backend.services.pipeline  # noqa: F401
    import backend.services.pipeline_operations  # noqa: F401

    plugin = plugin_manager.registry.get_plugin('training-core')
    if plugin is None:
        raise RuntimeError('training-core plugin failed to load for tests')
    sdk_service = plugin.sdk_service
    # 前序测试若在真实 SDK service 上残留 _context_override（单元测试脚手架），
    # 会遮蔽真实宿主上下文并破坏后续宿主路径（如用户摘要），每测前必须清理。
    if getattr(sdk_service, '_context_override', None) is not None:
        sdk_service._context_override = None
    sdk_context = plugin._bound_sdk_context()
    previous = backend._get_plugin()
    backend._plugin_instance = sdk_service
    return backend, previous, bind_context(sdk_context)


def _session_requires_database(items) -> bool:
    """本测试树存在非 unit 用例时视为需要数据库（非 unit 用例夹具会读写插件行）。"""
    return any(item.get_closest_marker('unit') is None for item in items)


@pytest.fixture(scope='session', autouse=True)
def _training_core_db_provisioning(request, django_db_blocker):
    """在会话开始时（任何测试事务之前）建库/迁移并补齐 training-core 动态表。

    不能直接覆写 ``django_db_setup``：同名 fixture 在本级无法再取到
    pytest-django 的原始实现（参数会被解析成 ``None``），单独运行本目录测试
    时迁移不会执行。也不能等首个用例惰性触发：那时 transaction 已开启，
    SQLite 拒绝在事务内改 schema。因此用会话级 autouse 夹具，先显式
    request 原始 ``django_db_setup`` 完成建库/迁移，再物化动态表。
    """
    if not _session_requires_database(request.session.items):
        yield
        return
    request.getfixturevalue('django_db_setup')
    manifest = _manifest()
    owned_database = None
    with django_db_blocker.unblock():
        from django.db import connection

        if 'plugin' not in set(connection.introspection.table_names()):
            # pytest-django 只按 session.items 里的 django_db 标记/fixture 名
            # 决定建库；本树存在仅经夹具 getfixturevalue 用库的非 unit 用例，
            # 此时 aliases 为空、迁移不会执行。这里按同一套已生效的测试库配置
            # 自行建库，并由本夹具在会话结束时销毁。
            from django.test.utils import setup_databases

            owned_database = setup_databases(verbosity=0, interactive=False, keepdb=False)
        _seed_plugin_row(manifest)
        _ensure_training_core_tables(manifest)
    # 插件加载会在连接上留下未结束的事务/游标；显式归还连接，避免后续
    # transaction=True 测试写宿主表时撞 "database table is locked"。
    from django.db import connections

    for alias in list(connections):
        connections[alias].close()
    yield
    if owned_database is not None:
        from django.test.utils import teardown_databases

        with django_db_blocker.unblock():
            teardown_databases(owned_database, verbosity=0)


def _unregister_training_core_agent_tools() -> None:
    """移除 training-core 投影进宿主 Agent 工具注册表的条目。

    注册表（src.apps.agent.tools.registry._TOOLS）是进程级全局字典：本目录
    的用例会经 plugin_manager.load_plugin / sync_plugin_agent_tools 把
    training.* 工具注册进去，若不逐用例清理，全量顺序下本目录之后的宿主
    用例（如工具卡覆盖度护栏）会把残留的插件工具名误判为「缺卡」——典型的
    顺序依赖污染。宿主侧工具目录是注册表驱动的（select_tools →
    all_tool_specs），而本目录每个需要这些工具的 django_db 用例都会在
    用例前经 _ensure_training_core_runtime 的快速路径（或 load_plugin）
    幂等重新 sync，因此用例后按命名空间清理是安全且无副作用的。
    """
    from src.apps.agent.tools.plugin_tools import unregister_plugin_agent_tools

    unregister_plugin_agent_tools('training-core')


@pytest.fixture(autouse=True)
def _ensure_training_core_plugin_row(request):
    """Re-insert PluginModel row before every DB test.

    `transaction=True` tests truncate all app tables (including `plugin`).
    The session-scoped table creation in ``django_db_setup`` only runs once at
    session start, so without this function-scoped fixture later tests would
    see an empty `plugin` table and `_get_enabled_plugin` would 404.
    """
    if request.node.get_closest_marker('django_db') is None:
        yield
        _unregister_training_core_agent_tools()
        return
    # 注意：这里不能改用例前快照 / 用例后还原——会话级夹具
    # （_training_core_db_provisioning）在函数级夹具之前实例化，首个
    # django_db 用例的快照拿到的已是 load_plugin 注册后的状态，还原不了。
    # 改用例后的确定性命名空间清理（见 _unregister_training_core_agent_tools）。
    request.getfixturevalue('_training_core_db_provisioning')
    manifest = _manifest()
    # Django transaction=True flush removes independently reviewed host grants.
    # Install exact isolated fixture policy through the actual host import entry point.
    from src.apps.plugin.tests.host_grant_policy_support import install_test_policy
    from src.apps.plugin.models import PluginRouteExecutionGrant, PluginSourceMutationGrant
    if not PluginSourceMutationGrant.objects.exists():
        install_test_policy(source=[{"owner_plugin_id": "training-core", "operation": op} for op in ("edit_text", "add_files")])
    if not PluginRouteExecutionGrant.objects.exists():
        install_test_policy(route=[{"owner_plugin_id": "training-core", "route_path": "jobs/<uuid:job_id>/logs/export", "permission": "plugin.training-core.job.read"}])
    _seed_plugin_row(manifest)
    from src.apps.plugin.core.manager import plugin_manager as host_manager
    current_routes = host_manager.registry.get_all_api_routes().get("training-core", [])
    if current_routes and any(route.get("path") == "jobs/<uuid:job_id>/logs/export"
                              and not route.get("_execution_grant") for route in current_routes):
        # This only repairs the cached registration of a previous test
        # loaded after a flush; real loader determines the allocation.
        host_manager._unload_runtime_plugin("training-core")
    _ensure_training_core_runtime(manifest)
    from src.apps.plugin.core.manager import plugin_manager as _pm
    from src.apps.plugin.permissions import get_manifest_approval_ids

    context = _pm.registry.get_context('training-core')
    if context is not None:
        # 确保已存储清单与当前声明一致（plugin.yaml 变更后 DB manifest 可能
        # 滞后）：sync_runtime_permissions 从 DB manifest 重算运行时权限，
        # 存储过期时会把新权限从 capability_set 中剔除。
        from src.apps.plugin.core.manager import _json_safe_manifest
        from src.apps.plugin.models import Plugin as _PluginModel
        _db_plugin = _PluginModel.objects.filter(name='training-core').first()
        if _db_plugin is not None:
            _db_plugin.manifest = _json_safe_manifest(manifest)
            _db_plugin.save(update_fields=['manifest'])
        # 补齐本会话新增声明的运行时权限审批白名单（如 plugin.yaml
        # 新增 approval.review 后，approved_permissions 需要覆盖
        # get_manifest_approval_ids 全集），sync_runtime_permissions
        # 据此重建 capability_set，使运行时门控与声明保持一致。
        if set(get_manifest_approval_ids(manifest)) - set(context.permissions):
            _pm.sync_runtime_permissions('training-core')
    from src.apps.plugin.core.database import PluginModelRegistry

    if PluginModelRegistry.get('training-core', 'Project') is None:
        _register_training_core_models_from_manifest(manifest)
    backend, previous_plugin, context_binding = _bind_test_backend_to_loaded_plugin()
    try:
        with context_binding:
            yield
    finally:
        backend._plugin_instance = previous_plugin
        _unregister_training_core_agent_tools()


@pytest.fixture(autouse=True)
def _isolate_training_core_db(request):
    """Wipe training-core tables before/after each DB test (transaction=True isolation)."""
    if request.node.get_closest_marker('django_db') is None:
        yield
        return
    _delete_training_core_rows()
    yield
    _delete_training_core_rows()


def _delete_training_core_rows():
    """通过插件实例的 SDK 数据库接口清理模型数据，避免直接导入内部模块。"""
    from src.apps.plugin.core.database import PluginModelRegistry

    model_names = [
        # gang 执行记录由 scheduler 写入 core 表，handle 上有唯一约束；残留会让
        # 后续用例在插入固定 handle 时撞 UNIQUE constraint。
        'TrainingGangExecution',
        'StorageUsageLedger', 'StorageUsageCurrent', 'StorageAllocation',
        'StorageReservation', 'StorageQuotaScope',
        'CodeSnapshot', 'CodeUploadPackage', 'CodeUploadAdmissionGate', 'CodeRepository',
        'CodeCommit', 'CodeBranch',
        'GitAccessToken', 'GitSshKey',
        'DatasetSplit', 'DatasetConfig', 'DatasetCard', 'DatasetImportJob',
        'TrainingProjectSecret',
        'TrainingAlertState',
        'TrainingWebhookSubscription', 'TrainingNotificationPreference',
        'ModelPromotionRequest', 'ModelCard', 'ModelSignature', 'ModelAlias',
        'RegisteredModelVersion', 'RegisteredModel', 'ModelRegistryAdmissionGate',
        'EvaluationResult', 'ModelVersion', 'Checkpoint', 'TrainingArtifact',
        'TrackingIngestBatch', 'TrackingTokenGrant', 'TrackingInputDataset',
        'TrackingArtifactRef', 'TrackingMetricAgg', 'TrackingMetricSample', 'TrackingTag',
        'TrackingParam', 'TrackingRun', 'TrainingJobAttempt',
        'TrainingFailureDiagnosis', 'TrainingJobTimelineEvent',
        'TrainingJobMetric', 'TrainingJobLogChunk', 'TrainingReliableOutputReceipt',
        'TrainingReliableOutputCursor', 'ExperimentArchive',
        'TrainingJob', 'DatasetFile', 'DatasetConsumptionProfile', 'DatasetExternalImportLease',
        'DatasetBlobReference', 'DatasetVersion', 'EnvWheelhouseBuild', 'EnvPresetVersion',
        'HpoControllerTick', 'HpoSearcherSnapshot', 'HpoTrial', 'HpoStudy',
        'HpoProjectAdmissionGate',
        'Dataset', 'EnvPreset', 'Experiment',
        'ProjectCreationIntent', 'ProjectDeletionIntent', 'ProjectMember', 'Project', 'UserPoolResetRecord', 'UserResourcePool', 'JobOutboxEvent',
        'PipelineStepRun', 'PipelineRun', 'PipelineConditional', 'PipelineEdge', 'PipelineStepContract', 'PipelineStep', 'PipelineCacheEntry', 'Pipeline',
        'TensorBoardProxyGrant', 'TensorBoardSession',
        # 以下模型在迁移中注册但此前未进清理列表：残留数据会跨测试累积，
        # 一旦表上有唯一约束就会让后续用例失败（TrainingGangExecution 已实锤）。
        'DatasetBranch', 'DatasetProfile', 'DatasetQualityResult', 'DatasetQualityRule',
        'DatasetSchema', 'DatasetSlice', 'DatasetTag',
        'ExperimentArchiveClaim', 'ExperimentReport',
        'ProfilerTraceSummary', 'RunComparisonSet', 'RunSavedView',
        'TensorBoardEventFile', 'TrainingLineageEdge',
        'TrainingNotificationDeliveryClaim', 'TrainingUnifiedTimelineEvent',
        'DatasetBlobGrant', 'DatasetUploadOperation',
        'ManagedCodeRepositoryOperation', 'ManagedSnapshotSource',
        # 数据卡/配置/切分/外部导入作业与代码分支提交投影：都带唯一约束，
        # 残留会让后续用例直接撞 Conflict。
        'DatasetCard', 'DatasetConfig', 'DatasetSplit', 'DatasetImportJob',
        'CodeBranch', 'CodeCommit',
        'GitAccessToken', 'GitSshKey',
        # 调度器子包（原 training-scheduler，2026-12 并入）：子表先删，避免外键
        # 残留让后续用例撞 QueueEntry.job_id / GpuDevice(node_uuid, accelerator_id)
        # 等唯一约束。
        'QueueEntry', 'GangMemberStateFact', 'GangMemberDispatchPlan',
        'GangRendezvousSecretBinding', 'GangRendezvousPortLease',
        'GpuAllocation', 'GangSet', 'GpuResourcePoolNode', 'GpuResourcePoolDevice',
        'GpuDevice', 'GpuResourcePool', 'MaintenanceDrainLease',
        'JobAllocationGuard', 'NodeComputeGuard', 'NodeComputeReservation',
    ]
    for name in model_names:
        model = PluginModelRegistry.get('training-core', name)
        if model is None:
            continue
        model.objects.all().delete()


def _register_training_core_models_from_manifest(manifest):
    from src.apps.plugin.core.database import register_api_v2_models

    register_api_v2_models('training-core', manifest.get('database_models') or [])


@pytest.fixture
def enabled_env_preset_runners(monkeypatch):
    """Existing environment-preset contracts run with both supported runners available."""
    from importlib import import_module

    for name in ("backend.services.envpreset", "plugins.training-core.backend.services.envpreset"):
        module = import_module(name)
        monkeypatch.setattr(module, "available_runner_kinds", lambda: ["docker", "venv"])
