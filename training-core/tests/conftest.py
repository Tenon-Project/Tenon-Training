"""Shared fixtures and sys.path setup for training-core tests."""
import sys
from pathlib import Path

import pytest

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
for plugin_site_packages in sorted((PLUGIN_ROOT / 'venv' / 'lib').glob('python*/site-packages')):
    plugin_site_packages_str = str(plugin_site_packages)
    if plugin_site_packages_str not in sys.path:
        sys.path.insert(0, plugin_site_packages_str)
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


@pytest.fixture(scope='session')
def django_db_setup(django_db_setup, django_db_blocker):
    """Create training-core's dynamic tables once, outside any test transaction.

    pytest-django runs ``django_db_setup`` as the single session-level database
    setup step that persists across the whole session (unlike a session-scoped
    ``django_db`` fixture, whose DDL gets rolled back by per-test transactions).
    """
    manifest = _manifest()
    with django_db_blocker.unblock():
        _seed_plugin_row(manifest)
        _ensure_training_core_tables(manifest)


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
        return
    manifest = _manifest()
    _seed_plugin_row(manifest)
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
        'TrainingJobMetric', 'TrainingJobLogChunk', 'ExperimentArchive',
        'TrainingJob', 'DatasetFile', 'DatasetConsumptionProfile', 'DatasetExternalImportLease',
        'DatasetBlobReference', 'DatasetVersion', 'EnvWheelhouseBuild', 'EnvPresetVersion',
        'HpoControllerTick', 'HpoSearcherSnapshot', 'HpoTrial', 'HpoStudy',
        'HpoProjectAdmissionGate',
        'Dataset', 'EnvPreset', 'Experiment',
        'ProjectCreationIntent', 'ProjectMember', 'Project', 'UserPoolResetRecord', 'UserResourcePool', 'JobOutboxEvent',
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
