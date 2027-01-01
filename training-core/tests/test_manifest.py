"""Manifest-level tests for training-core."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, ValidationError as JsonSchemaValidationError

from training_core_manifest_utils import effective_manifest, raw_manifest


PLUGIN_DIR = Path(__file__).resolve().parents[1]


def test_preheat_needs_no_plugin_workspace_access():
    permissions = {
        item['permission']
        for item in raw_manifest().get('permissions', [])
        if isinstance(item, dict) and isinstance(item.get('permission'), str)
    }

    assert 'package.install' in permissions
    assert not {'file.read', 'file.write'} & permissions


def test_managed_repository_contracts_match_registered_routes_and_reject_expanded_payloads():
    document = json.loads((PLUGIN_DIR / 'contracts/api/training-managed-repositories.schema.json').read_text(encoding='utf-8'))
    routes = {item['path']: item for item in effective_manifest()['api_routes']}
    assert len(document['routes']) == 4
    # 托管仓库创建是系统行为：契约与路由都不得再暴露手动 POST 入口。
    assert 'projects/<uuid:project_id>/managed-code-repositories' not in routes
    assert routes['code-repositories']['methods'] == ['GET']
    for contract in document['routes']:
        route = routes[contract['path']]
        assert set(route['methods']) == set(contract['methods'])
        assert route['required_permission'] == contract['required_permission']
        schema = {**contract['request_schema'], '$defs': document['$defs']}
        Draft202012Validator.check_schema(schema)
        with pytest.raises(JsonSchemaValidationError):
            Draft202012Validator(schema).validate({'actor_user_id': 1})
    retry = next(item for item in document['routes'] if item['handler'] == '_r_managed_repository_retry')
    validator = Draft202012Validator({**retry['request_schema'], '$defs': document['$defs']})
    validator.validate({'expected_version': 1})
    with pytest.raises(JsonSchemaValidationError):
        validator.validate({'expected_version': 1, 'is_superuser': True})
    jobs = {item['id']: item for item in effective_manifest()['scheduler_jobs']}
    assert jobs['managed-repository-reconciler']['task_type'] == 'training_core.managed_repository_reconcile'
    assert jobs['managed-repository-reconciler']['single_instance'] is True
    assert jobs['managed-repository-backfill']['schedule'] == {'interval_seconds': 300}
    assert jobs['managed-repository-backfill']['single_instance'] is True


def test_managed_repository_spec_contract_matches_current_boundary():
    document = json.loads((PLUGIN_DIR / 'contracts/plugin-api/training-managed-repositories.schema.json').read_text(encoding='utf-8'))
    assert document['allowed_callers'] == ['training-workspace']
    contract, = document['plugin_api']
    assert contract['name'] == 'training.code_repository.provisioning_spec'
    schema = {**contract['request_schema'], '$defs': document['$defs']}
    Draft202012Validator.check_schema(schema)
    value = {'operation_id': '11111111-1111-4111-8111-111111111111', 'generation': 1, 'claim_version': 2}
    Draft202012Validator(schema).validate(value)
    with pytest.raises(JsonSchemaValidationError):
        Draft202012Validator(schema).validate({**value, 'repository_name': 'forged'})


def _load_plugin_api_contract_records() -> dict[str, dict[str, object]]:
    """读取 plugin-api 契约记录，并按跨插件 API 名称建立索引。"""

    records: dict[str, dict[str, object]] = {}
    contract_dir = PLUGIN_DIR / 'contracts' / 'plugin-api'
    if not contract_dir.is_dir():
        return records
    for path in sorted(contract_dir.glob('*.schema.json')):
        payload = json.loads(path.read_text(encoding='utf-8'))
        assert isinstance(payload, dict), f'契约文件顶层必须是对象: {path}'
        items = payload.get('plugin_api')
        if items is None and payload.get('name'):
            items = [payload]
        assert isinstance(items, list), f'plugin-api 契约缺少 plugin_api 列表: {path}'
        for item in items:
            assert isinstance(item, dict), f'plugin-api 契约项必须是对象: {path}'
            name = item.get('name')
            assert isinstance(name, str) and name, f'plugin-api 契约项缺少 name: {path}'
            records[name] = dict(item)
    return records


def _load_event_contract_records() -> dict[str, dict[str, object]]:
    """读取事件契约记录，并按事件名称建立索引。"""

    records: dict[str, dict[str, object]] = {}
    contract_dir = PLUGIN_DIR / 'contracts' / 'events'
    if not contract_dir.is_dir():
        return records
    for path in sorted(contract_dir.glob('*.schema.json')):
        payload = json.loads(path.read_text(encoding='utf-8'))
        assert isinstance(payload, dict), f'事件契约文件顶层必须是对象: {path}'
        items = payload.get('events')
        if items is None and payload.get('name'):
            items = [payload]
        assert isinstance(items, list), f'事件契约缺少 events 列表: {path}'
        for item in items:
            assert isinstance(item, dict), f'事件契约项必须是对象: {path}'
            name = item.get('name')
            assert isinstance(name, str) and name, f'事件契约项缺少 name: {path}'
            records[name] = dict(item)
    return records


def _api_contract_key(item: dict[str, object]) -> tuple[str, tuple[str, ...]]:
    """生成 API 契约路由键。"""

    methods = item.get('methods') or item.get('method') or ['GET']
    if isinstance(methods, str):
        methods = [methods]
    assert isinstance(methods, list), 'API 契约 methods 必须是列表或字符串'
    method_tuple = tuple(sorted(str(method).upper() for method in methods))
    return str(item.get('path') or '').strip().strip('/'), method_tuple


def _load_api_contract_records() -> dict[tuple[str, tuple[str, ...]], dict[str, object]]:
    """读取 API 契约记录，并按 path/methods 建立索引。"""

    records: dict[tuple[str, tuple[str, ...]], dict[str, object]] = {}
    contract_dir = PLUGIN_DIR / 'contracts' / 'api'
    if not contract_dir.is_dir():
        return records
    for path in sorted(contract_dir.glob('*.schema.json')):
        payload = json.loads(path.read_text(encoding='utf-8'))
        assert isinstance(payload, dict), f'API 契约文件顶层必须是对象: {path}'
        items = payload.get('routes')
        if items is None and payload.get('path'):
            items = [payload]
        assert isinstance(items, list), f'API 契约缺少 routes 列表: {path}'
        for item in items:
            assert isinstance(item, dict), f'API 契约项必须是对象: {path}'
            records[_api_contract_key(item)] = dict(item)
    return records


def _tracking_contract_document() -> dict[str, object]:
    """读取 Tracking plugin-api 契约文档。"""

    payload = json.loads(
        (PLUGIN_DIR / 'contracts' / 'plugin-api' / 'training-tracking.schema.json')
        .read_text(encoding='utf-8')
    )
    assert isinstance(payload, dict), 'Tracking plugin-api 契约顶层必须是对象'
    return payload


def _tracking_api_contract_document() -> dict[str, object]:
    """读取 Tracking HTTP API 契约文档。"""

    payload = json.loads(
        (PLUGIN_DIR / 'contracts' / 'api' / 'training-tracking.schema.json')
        .read_text(encoding='utf-8')
    )
    assert isinstance(payload, dict), 'Tracking HTTP API 契约顶层必须是对象'
    return payload


def _model_registry_api_contract_document() -> dict[str, object]:
    """读取 Model Registry HTTP API 契约文档。"""

    payload = json.loads(
        (PLUGIN_DIR / 'contracts' / 'api' / 'training-model-registry.schema.json')
        .read_text(encoding='utf-8')
    )
    assert isinstance(payload, dict), 'Model Registry HTTP API 契约顶层必须是对象'
    return payload


def _hpo_api_contract_document() -> dict[str, object]:
    """读取 HPO HTTP API 契约文档。"""

    payload = json.loads(
        (PLUGIN_DIR / 'contracts' / 'api' / 'training-hpo.schema.json')
        .read_text(encoding='utf-8')
    )
    assert isinstance(payload, dict), 'HPO HTTP API 契约顶层必须是对象'
    return payload


def _schema_with_tracking_defs(schema: object) -> dict[str, object]:
    """给单个契约 schema 补入同文件的 $defs，便于独立校验样例。"""

    assert isinstance(schema, dict), '契约 schema 必须是对象'
    document = _tracking_contract_document()
    defs = document.get('$defs')
    assert isinstance(defs, dict), 'Tracking plugin-api 契约缺少 $defs'
    merged = dict(schema)
    merged['$defs'] = defs
    return merged


def _schema_with_tracking_api_defs(schema: object) -> dict[str, object]:
    """给单个 HTTP API 契约 schema 补入同文件的 $defs。"""

    assert isinstance(schema, dict), '契约 schema 必须是对象'
    document = _tracking_api_contract_document()
    defs = document.get('$defs')
    assert isinstance(defs, dict), 'Tracking HTTP API 契约缺少 $defs'
    merged = dict(schema)
    merged['$defs'] = defs
    return merged


def _schema_with_hpo_api_defs(schema: object) -> dict[str, object]:
    """给单个 HPO API 契约 schema 补入同文件的 $defs。"""

    assert isinstance(schema, dict), '契约 schema 必须是对象'
    document = _hpo_api_contract_document()
    defs = document.get('$defs')
    assert isinstance(defs, dict), 'HPO HTTP API 契约缺少 $defs'
    merged = dict(schema)
    merged['$defs'] = defs
    return merged


def _schema_with_model_registry_api_defs(schema: object) -> dict[str, object]:
    """给单个 Model Registry API 契约 schema 补入同文件的 $defs。"""

    assert isinstance(schema, dict), '契约 schema 必须是对象'
    document = _model_registry_api_contract_document()
    defs = document.get('$defs')
    assert isinstance(defs, dict), 'Model Registry HTTP API 契约缺少 $defs'
    merged = dict(schema)
    merged['$defs'] = defs
    return merged


@pytest.fixture(scope='module')
def manifest() -> dict:
    return effective_manifest()


@pytest.fixture
def normalized_manifest(manifest) -> dict:
    """Manifest validated and normalized through the real PluginLoader path.

    This guarantees we exercise the same path PluginManager uses at enable
    time; if the manifest is structurally invalid the loader raises here.
    """
    from src.apps.plugin.core.loader import PluginLoader

    loader = PluginLoader()
    loader._validate_manifest(manifest)
    return manifest


def test_manifest_loads_cleanly(manifest):
    assert manifest['id'] == 'training-core'
    assert manifest['name'] == 'Training Core'
    assert manifest['version'] == '0.3.2'
    import ast
    backend = ast.parse((PLUGIN_DIR / 'backend' / '__init__.py').read_text())
    cls = next(node for node in backend.body if isinstance(node, ast.ClassDef) and node.name == 'TrainingCore')
    version = next(ast.literal_eval(node.value) for node in cls.body if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'version' for t in node.targets))
    assert version == manifest['version']
    assert manifest.get('auto_enable') is False, (
        '训练核心默认不自动启用；管理员需显式启用'
    )
    assert manifest.get('test_placement') == 'plugin_only'


@pytest.mark.django_db(transaction=True)
def test_loader_rejects_unknown_test_placement(manifest):
    """领域测试归属策略只能启用插件目录强制模式。"""
    from src.apps.plugin.core.loader import PluginLoader

    invalid_manifest = dict(manifest)
    invalid_manifest['test_placement'] = 'host_tests'

    with pytest.raises(ValueError, match='test_placement'):
        PluginLoader()._validate_manifest(invalid_manifest)


def test_runtime_does_not_disable_sandbox(manifest):
    runtime = manifest.get('runtime') or {}
    assert runtime.get('profile') != 'trusted_builtin'
    assert manifest.get('disable_sandbox') is not True


@pytest.mark.django_db(transaction=True)
def test_validates_through_plugin_loader(normalized_manifest):
    # If we got here, _validate_manifest passed end-to-end.
    assert 'database_models' in normalized_manifest


def test_backend_passes_plugin_sandbox_code_scan(manifest):
    from src.apps.plugin.core.sandbox import PluginSandbox
    from src.apps.plugin.permissions import get_manifest_permission_names

    permissions = get_manifest_permission_names(manifest)
    warnings = PluginSandbox().validate_plugin_code(str(PLUGIN_DIR), permissions)
    assert warnings == []


def test_all_permissions_known(manifest):
    from src.apps.plugin.permissions import (
        get_manifest_permission_names,
        is_known_plugin_permission,
    )

    permissions = get_manifest_permission_names(manifest)
    assert permissions, 'manifest 必须声明权限'
    for perm in permissions:
        if perm == '*' or perm.endswith('.*'):
            continue
        assert is_known_plugin_permission(perm), f'未知权限码: {perm}'


def test_wheelhouse_package_install_permission_is_upgrade_nonblocking(manifest):
    perms = {
        item.get('permission'): item
        for item in manifest.get('permissions') or []
        if isinstance(item, dict)
    }
    package_install = perms.get('package.install')
    assert package_install is not None
    assert package_install.get('required') is False


@pytest.mark.django_db(transaction=True)
def test_workspace_storage_metering_registered(normalized_manifest):
    jobs = {job["id"]: job for job in normalized_manifest["scheduler_jobs"]}
    assert jobs["workspace-storage-metering"]["schedule"] == {"interval_seconds": 300}


@pytest.mark.django_db(transaction=True)
def test_scheduler_jobs_declared(normalized_manifest):
    jobs = normalized_manifest.get('scheduler_jobs') or []
    ids = {job['id'] for job in jobs}
    assert 'job-state-reconciler' in ids
    assert 'archive-pending-experiments' in ids
    assert 'artifact-retention-cleanup' in ids
    assert 'code-upload-cleanup' in ids
    assert 'budget-alert-scan' in ids
    assert 'job-stall-alert-scan' in ids
    assert 'retry-exhaustion-alert-scan' in ids
    assert 'auto-retry-scan' in ids
    assert 'tensorboard-event-scan' in ids
    assert 'tensorboard-event-parse' in ids
    assert 'approval-callback' not in ids
    guard_kinds = {item['id'] for item in (normalized_manifest.get('guard') or {}).get('kinds', [])}
    assert {'envpreset_delete', 'dataset_delete', 'project_delete', 'model_promotion'} <= guard_kinds
    # 调度器并入后的周期任务：tick 是 5s 快速循环，其余 60/300s；不参与
    # 「core 自有任务最小 30s」约束。
    scheduler_job_intervals = {
        'scheduling-tick': 5,
        'gpu-inventory-refresh': 60,
        'queue-wait-alert-scan': 300,
        'gpu-low-utilization-alert-scan': 300,
        'allocation-leak-scan': 300,
        'queue-orphan-scan': 300,
        'project-deletion-reconciler': 10,
        'pending-cancellation-reconcile': 15,
        'reliable-metric-reconciler': 30,
    }
    by_id = {job['id']: job for job in jobs}
    for job_id, interval in scheduler_job_intervals.items():
        assert job_id in by_id, f'缺少调度器周期任务: {job_id}'
        assert by_id[job_id]['schedule']['interval_seconds'] == interval
        if job_id in {'project-deletion-reconciler', 'pending-cancellation-reconcile', 'reliable-metric-reconciler'}:
            assert by_id[job_id].get('single_instance') is True
    for job in jobs:
        sched = job['schedule']
        # 目前只使用按间隔触发的任务，尚未启用 cron 表达式
        assert 'interval_seconds' in sched
        if job['id'] not in scheduler_job_intervals:
            assert sched['interval_seconds'] >= 30, '调度间隔不应小于 30s'
        assert job['task_type'].startswith('training_core.'), (
            f'task_type 必须以 training_core. 开头: {job["task_type"]}'
        )


def test_audit_actions_declared(manifest):
    actions = manifest.get('audit_actions') or []
    required = {
        'training.project.created',
        'training.project.deleted',
        'training.project.member.added',
        'training.project.member.removed',
        'training.experiment.created',
        'training.experiment.deleted',
        'training.envpreset.version.created',
        'training.dataset.version.created',
        'training.job.submitted',
        'training.job.cancelled',
        'training.job.state_changed',
        'training.archive.completed',
        'training.user_pool.updated',
        'training.project.pool.update',
    }
    declared = {a['action'] for a in actions}
    missing = required - declared
    assert not missing, f'缺少 audit_actions: {sorted(missing)}'


@pytest.mark.django_db(transaction=True)
def test_storage_quota_within_limits(normalized_manifest):
    storage = normalized_manifest.get('storage') or {}
    assert 'bucket_quota_bytes' not in storage
    assert storage['max_object_bytes'] == 4294967296
    assert storage['retention_days'] >= 1
    # Archives are gzipped tarballs by convention.
    assert 'application/gzip' in storage['allowed_content_types']
    # External dataset import materializes a rewritten data.yaml in training-core CAS.
    assert 'text/yaml' in storage['allowed_content_types']


def test_no_forbidden_dependencies(manifest):
    deps = manifest.get('dependencies') or []
    # SCM is optional: project-native repository capabilities are unavailable without it.
    # No mandatory plugin dependency may be introduced.
    assert deps == [{'id': 'scm-gitea', 'version': '>=0.1.0', 'optional': True}]


def test_frontend_menu_sections_match_training_center(manifest):
    """训练插件菜单必须统一聚合在训练中心分组。"""
    frontend = {
        item.get('name'): item
        for item in manifest.get('frontend') or []
    }

    operations_pages = {
        'TrainingProjectsList',
        'TrainingQueueView',
        'TrainingAlerts',
    }
    resource_pages = {'TrainingUserPools'}

    for name in operations_pages:
        item = frontend[name]
        assert item.get('menu_section') == 'training'
        assert item.get('menu_parent') == 'training-core'
        assert item.get('menu_parent_title') == '训练管理'
        assert item.get('menu_parent_title_key') == 'navigation.training.operations'

    for name in resource_pages:
        item = frontend[name]
        assert item.get('menu_section') == 'training'
        assert item.get('menu_parent') == 'training-core-resources'
        assert item.get('menu_parent_title') == '训练资源管理'
        assert item.get('menu_parent_title_key') == 'navigation.training.resources'

    assert frontend['TrainingProjectsList'].get('menu_title_key') == 'navigation.training.projects'
    assert frontend['TrainingQueueView'].get('menu_title_key') == 'navigation.training.queue'
    assert frontend['TrainingAlerts'].get('menu_title_key') == 'navigation.training.alerts'
    assert frontend['TrainingUserPools'].get('menu_title_key') == 'navigation.training.userQuota'
    assert frontend['TrainingUserPools'].get('required_permission') == 'plugin.manage'
    assert 'TrainingGpuResourcePools' not in frontend


def test_scheduler_facade_scoped_plugin_api_permissions_declared(manifest):
    """调度器并入后为进程内直调：不得再为自调声明 scoped plugin.api 授权。"""
    perms = {p['permission'] for p in manifest.get('permissions') or []}
    assert not {
        perm for perm in perms
        if perm.startswith('plugin.api:training-scheduler.')
        or perm.startswith('plugin.api:training-agent-optimizer.')
    }
    assert not {
        perm for perm in perms
        if perm.startswith('plugin.api:training-core.') and perm != 'plugin.api:training-core'
    }
    # runner 的清理回放仍是真正的跨插件调用，授权必须保留
    required = {
        'plugin.api:training-runner-docker.training.runner.cleanup.replay',
        'plugin.api:training-runner-venv.training.runner.cleanup.replay',
    }
    missing = required - perms
    assert not missing, f'缺少 scoped plugin_api 权限: {sorted(missing)}'


def test_scheduler_gpu_pool_routes_are_hook_facade_not_raw_yaml(manifest):
    raw = raw_manifest()
    raw_text = (PLUGIN_DIR / 'plugin.yaml').read_text(encoding='utf-8')
    expected_paths = {
        'gpu-pools',
        'gpu-pools/upsert',
        'gpu-pools/<slug:slug>/delete',
        'gpu-pools/capacity',
        'gpu-pools/<slug:slug>/capacity',
        'gpu-pools/<slug:slug>/allocations',
    }

    assert 'api_routes' not in raw
    assert 'gpu-pools' not in raw_text

    routes = {
        item['path']: item
        for item in manifest.get('api_routes') or []
        if item.get('path', '').startswith('gpu-pools')
    }
    missing = expected_paths - set(routes)
    assert not missing, f'缺少 training-core scheduler facade 路由: {sorted(missing)}'

    for path in expected_paths:
        handler = routes[path]['handler']
        assert handler.__module__.endswith('backend.hooks')
        assert any(name.endswith('scheduler_facade') for name in handler.__code__.co_names)
        assert 'gpu_pools' not in handler.__code__.co_names

    assert not (PLUGIN_DIR / 'backend' / 'api' / 'gpu_pools.py').exists()


def test_scheduler_facade_write_routes_require_scheduler_admin(manifest):
    """training-core 桥接 scheduler 写接口时必须使用调度管理员权限。"""
    routes = manifest.get('api_routes') or []

    def permission_for(path: str, method: str) -> str:
        for item in routes:
            if item.get('path') == path and method in tuple(item.get('methods') or ()):
                return str(item.get('required_permission') or '')
        raise AssertionError(f'缺少路由: {method} {path}')

    expected_admin = {
        ('gpu-pools', 'POST'),
        ('gpu-pools/upsert', 'POST'),
        ('gpu-pools/<slug:slug>/delete', 'POST'),
        ('gpu-devices/state', 'POST'),
        ('queue/<uuid:job_id>/priority', 'POST'),
        ('queue/<uuid:job_id>/requeue', 'POST'),
        ('queue/<uuid:job_id>/cancel', 'POST'),
    }
    for path, method in expected_admin:
        assert permission_for(path, method) == 'plugin.training-core.training.scheduler.admin'


def test_scheduler_gpu_pool_read_routes_require_scheduler_read(manifest):
    """GPU 资源池读接口是系统级调度资源视图，不能只用项目读权限。"""
    routes = manifest.get('api_routes') or []
    expected_read_paths = {
        'gpu-pools',
        'gpu-pools/capacity',
        'gpu-pools/<slug:slug>/capacity',
        'gpu-pools/<slug:slug>/allocations',
    }
    found = {
        item.get('path'): item
        for item in routes
        if item.get('path') in expected_read_paths and 'GET' in tuple(item.get('methods') or ())
    }
    assert expected_read_paths <= set(found)
    for path in expected_read_paths:
        assert found[path].get('required_permission') == 'plugin.training-core.training.scheduler.read'


def test_scheduler_queue_read_route_and_page_require_scheduler_read(manifest):
    """队列快照是调度侧系统视图：路由与页面入口都必须用调度读权限，不能只用项目读权限。

    只持有 `project.read` 的账号此前能看到「调度队列」菜单，但列表请求会被
    training-scheduler 的 `training.scheduler.read` 拒绝，页面恒定「加载失败」。
    """
    routes = manifest.get('api_routes') or []
    queue_route = next(
        item for item in routes
        if item.get('path') == 'queue' and 'GET' in tuple(item.get('methods') or ())
    )
    assert queue_route.get('required_permission') == 'plugin.training-core.training.scheduler.read'

    frontend = {item.get('name'): item for item in manifest.get('frontend') or []}
    assert frontend['TrainingQueueView'].get('required_permission') == 'plugin.training-core.training.scheduler.read'


def test_viewer_preset_keeps_training_queue_entry_available(manifest):
    """内置 viewer 预设必须含调度读权限，否则本轮收紧后的队列页入口会从观察者角色消失。

    同一份预设里 `operator` 只含 `capacity.read`、不含 `training.scheduler.read`：该类账号
    收紧前也**无法**加载队列（调度侧同样拒绝），故本轮不改变其能力，但意味着
    「operator 是否应看到调度队列」是需要产品决策的事项。需要同时覆盖读与写边界的角色，
    必须**按具体权限码**授权（`training.scheduler.read` + `training.scheduler.admin`），
    或在角色预设里用 `permission_prefixes` 让注册表展开成具体码——用户侧权限判定是精确
    匹配（`grantedCodes.includes` / `PermissionCode.code`），`.*` 通配只服务插件能力声明。
    """
    presets = {
        str(item.get('key')): {
            f'plugin.training-core.{permission}' for permission in item.get('permissions') or ()
        }
        for item in manifest.get('permission_presets') or []
    }
    assert 'plugin.training-core.training.scheduler.read' in presets['viewer']
    assert 'plugin.training-core.training.scheduler.read' not in presets['operator']


def test_cluster_capacity_route_uses_scoped_submitter_permission(manifest):
    """普通提交者读取容量时必须命中 Training Core 的命名空间权限。"""
    routes = manifest.get('api_routes') or []
    capacity = next(
        item for item in routes
        if item.get('path') == 'cluster-capacity' and 'GET' in tuple(item.get('methods') or ())
    )
    assert capacity.get('required_permission') == 'plugin.training-core.training.scheduler.capacity.read'


def test_permission_items_declared(manifest):
    items = manifest.get('permission_items') or []
    declared = {item['permission'] for item in items}
    expected = {
        'project.read', 'project.write', 'project.admin',
        'experiment.read', 'experiment.write',
        'job.read', 'job.submit', 'job.cancel',
        'tracking.read', 'tracking.write', 'tracking.admin',
        'dataset.read', 'dataset.write',
        'env.read', 'env.write',
        'archive.read',
        'artifact.read', 'artifact.write', 'artifact.delete',
        'model.read', 'model.write',
        'secret.read', 'secret.write',
        'outbox.admin',
    }
    missing = expected - declared
    assert not missing, f'缺少 permission_items: {sorted(missing)}'


def test_over_committed_field_present_on_project(manifest):
    project = next(m for m in manifest['database_models'] if m['name'] == 'Project')
    assert 'over_committed' in project['fields']
    field = project['fields']['over_committed']
    assert field['type'] == 'bool'
    assert field['default'] is False


def test_new_audit_actions_declared(manifest):
    actions = {item['action'] for item in manifest.get('audit_actions') or []}
    expected_new = {
        'training.project.over_committed',
        'training.project.over_commit_cleared',
        'training.job.settled',
        'training.job.auto_retry_created',
        'training.job.auto_retry_exhausted',
        'training.job.diagnosis.resolved',
        'training.job.cleanup.replay.requested',
        'training.tracking.run.started',
        'training.tracking.run.ended',
        'training.tracking.batch.ingested',
        'training.project.member.added',
        'training.project.member.removed',
        'training.project.member.role_changed',
        'training.artifact.registered',
        'training.artifact.deleted',
        'training.checkpoint.marked',
        'training.model.version.registered',
        'training.evaluation.registered',
        'training.secret.created',
        'training.secret.updated',
        'training.secret.rotated',
        'training.secret.deleted',
        'training.secret.used',
        'core.outbox.replayed',
    }
    missing = expected_new - actions
    assert not missing, f'缺少新增审计项: {sorted(missing)}'


def test_cross_plugin_permissions_present(manifest):
    perms = {p['permission'] for p in manifest.get('permissions') or []}
    required = {'api.route', 'plugin.api', 'plugin.hook', 'event.publish', 'event.subscribe'}
    missing = required - perms
    assert not missing, f'缺少跨插件权限声明: {sorted(missing)}'


def test_gpu_telemetry_access_declared(manifest):
    perms = {p['permission'] for p in manifest.get('permissions') or []}
    assert 'plugin.telemetry.read' in perms
    assert {
        'super_table': 'st_node_accelerator',
        'scope': 'all_nodes',
    } in (manifest.get('telemetry_access') or [])


def test_resource_telemetry_access_declared(manifest):
    """资源曲线需要节点整机用量与按进程加速器归因两张超级表。"""
    access = manifest.get('telemetry_access') or []
    for super_table in ('st_node_usage', 'st_node_accelerator_process'):
        assert {
            'super_table': super_table,
            'scope': 'all_nodes',
        } in access, f'缺少 {super_table} telemetry_access 声明'


def test_resource_telemetry_stream_declared(manifest):
    """runner 心跳上报的容器/进程资源样本需要独立的 resource 写入流。"""
    perms = {p['permission'] for p in manifest.get('permissions') or []}
    assert 'plugin.telemetry.write' in perms
    streams = {item['stream'] for item in manifest.get('telemetry_write') or []}
    assert 'resource' in streams
    assert 'metrics' in streams


def test_telemetry_super_tables_are_unique(manifest):
    """同一超级表不得重复声明，否则 loader 会拒绝加载。"""
    tables = [item['super_table'] for item in manifest.get('telemetry_access') or []]
    assert len(tables) == len(set(tables))


def test_plugin_apis_declared(manifest):
    api_names = {api['name'] for api in manifest.get('plugin_apis') or []}
    expected = {
        'training.project.get', 'training.experiment.get',
        'training.job.get', 'training.job.list',
        'training.job.update_state',
        'training.dataset.resolve', 'training.env.resolve',
        'training.dataset.consumption.register', 'training.dataset.consumption.list',
        'training.budget.snapshot', 'training.budget.settle',
        'training.storage.reserve', 'training.storage.commit',
        'training.storage.release', 'training.storage.publish',
        'training.storage.summary',
        'training.secrets.resolve_for_job',
        'training.code_snapshot.create',
        'training.code_snapshot.get',
        'training.tracking.start_run',
        'training.tracking.start_run_for_job',
        'training.tracking.update_attempt',
        'training.tracking.flush',
        'training.tracking.issue_token',
        'training.tracking.ingest',
        'training.logs.store_chunk',
    }
    missing = expected - api_names
    assert not missing, f'缺少 plugin_apis: {sorted(missing)}'


def test_tracking_plugin_api_contracts_cover_runner_sdk_boundary() -> None:
    """Tracking SDK 与 Runner 使用的跨插件入口必须拥有稳定 JSON 契约。"""

    from src.plugin_sdk.tools.devtools import validate_contracts

    expected_contracts = {
        'training.tracking.start_run',
        'training.tracking.start_run_for_job',
        'training.tracking.update_attempt',
        'training.tracking.flush',
        'training.tracking.issue_token',
        'training.tracking.ingest',
    }

    report = validate_contracts(PLUGIN_DIR)
    records = _load_plugin_api_contract_records()
    missing = expected_contracts - set(records)
    assert not missing, f'Tracking plugin_api 缺少契约: {sorted(missing)}'
    assert 'contracts/plugin-api/training-tracking.schema.json' in set(
        report.data['contracts']['plugin-api']
    )

    for api_name in sorted(expected_contracts):
        contract = records[api_name]
        assert 'request_schema' in contract or 'arguments_schema' in contract
        assert 'response_schema' in contract or 'return_schema' in contract

    plugin_api_contract_errors = [
        issue
        for issue in report.issues
        if issue.severity == 'error'
        and str(issue.path).startswith('contracts/plugin-api')
    ]
    assert plugin_api_contract_errors == []


def test_tracking_plugin_api_contracts_accept_minimal_payloads() -> None:
    """Tracking plugin-api request schema 必须接受真实调用所需的最小参数。"""

    records = _load_plugin_api_contract_records()
    sample_uuid = '00000000-0000-4000-8000-000000000001'
    payloads: dict[str, dict[str, object]] = {
        'training.tracking.start_run': {
            'actor': {'user_id': 1},
            'project_id': sample_uuid,
            'experiment_id': sample_uuid,
        },
        'training.tracking.start_run_for_job': {
            'job_id': sample_uuid,
        },
        'training.tracking.update_attempt': {
            'actor_context': {'user_id': 0, 'service_caller_plugin_id': 'training-scheduler'},
            'job_id': sample_uuid,
            'state': 'completed',
        },
        'training.tracking.flush': {
            'actor': {'user_id': 1},
            'run_id': sample_uuid,
            'batch_id': 'batch-1',
        },
        'training.tracking.issue_token': {
            'actor': {'user_id': 1},
            'run_id': sample_uuid,
        },
        'training.tracking.ingest': {
            'token': 'smt_00000000000000000000',
            'batch_id': 'batch-1',
        },
    }

    for api_name, payload in payloads.items():
        schema = _schema_with_tracking_defs(records[api_name]['request_schema'])
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema).validate(payload)


def test_tracking_outbox_event_contracts_cover_tracking_lifecycle() -> None:
    """Tracking outbox 生命周期事件必须拥有可机读 payload 契约。"""

    from src.plugin_sdk.tools.devtools import validate_contracts

    expected_events = {
        'training.tracking.run.started',
        'training.tracking.batch.ingested',
        'training.tracking.artifact.uploaded',
        'training.tracking.run.ended',
    }

    report = validate_contracts(PLUGIN_DIR)
    records = _load_event_contract_records()
    missing = expected_events - set(records)
    assert not missing, f'Tracking outbox 事件缺少契约: {sorted(missing)}'
    assert 'contracts/events/training-tracking.schema.json' in set(
        report.data['contracts']['events']
    )

    for event_name in sorted(expected_events):
        contract = records[event_name]
        assert contract.get('direction') == 'producer'
        assert 'payload_schema' in contract

    event_contract_errors = [
        issue
        for issue in report.issues
        if issue.severity == 'error'
        and str(issue.path).startswith('contracts/events')
    ]
    assert event_contract_errors == []


def test_tracking_http_api_contracts_cover_sdk_ingest_and_artifact_routes() -> None:
    """Tracking SDK 写入与 artifact HTTP 入口必须拥有可机读 API 契约。"""

    from src.plugin_sdk.tools.devtools import validate_contracts

    expected_routes = {
        ('tracking/ingest', ('POST',)): ('_r_tracking_ingest', 'allowAny'),
        ('tracking/artifacts/prepare-upload', ('POST',)): (
            '_r_tracking_artifact_prepare_upload',
            'allowAny',
        ),
        ('tracking/artifacts/complete-upload', ('POST',)): (
            '_r_tracking_artifact_complete_upload',
            'allowAny',
        ),
    }

    report = validate_contracts(PLUGIN_DIR)
    records = _load_api_contract_records()
    missing = set(expected_routes) - set(records)
    assert not missing, f'Tracking HTTP API 缺少契约: {sorted(missing)}'
    assert 'contracts/api/training-tracking.schema.json' in set(
        report.data['contracts']['api']
    )

    samples: dict[tuple[str, tuple[str, ...]], dict[str, object]] = {
        ('tracking/ingest', ('POST',)): {
            'token': 'smt_00000000000000000000',
            'batch_id': 'batch-1',
        },
        ('tracking/artifacts/prepare-upload', ('POST',)): {
            'token': 'smt_00000000000000000000',
            'file_name': 'model.pt',
        },
        ('tracking/artifacts/complete-upload', ('POST',)): {
            'token': 'smt_00000000000000000000',
            'object_key': 'training/jobs/job-1/model.pt',
            'artifact_type': 'model',
        },
    }
    for route_key, (handler, permission) in expected_routes.items():
        contract = records[route_key]
        assert contract.get('handler') == handler
        assert contract.get('required_permission') == permission
        assert 'request_schema' in contract
        assert 'response_schema' in contract
        schema = _schema_with_tracking_api_defs(contract['request_schema'])
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        validator.validate(samples[route_key])
        with pytest.raises(JsonSchemaValidationError):
            validator.validate({**samples[route_key], 'unexpected': True})

    api_contract_errors = [
        issue
        for issue in report.issues
        if issue.severity == 'error'
        and str(issue.path).startswith('contracts/api')
    ]
    assert api_contract_errors == []


def test_model_registry_http_api_contracts_cover_high_risk_write_routes() -> None:
    """模型晋级、别名、签名和模型卡写入口必须拥有 API 契约。"""

    from src.plugin_sdk.tools.devtools import validate_contracts

    expected_routes = {
        ('model-versions/<uuid:version_id>/transition-stage', ('POST',)): (
            '_r_versions_transition',
            'plugin.training-core.model.write',
        ),
        ('models/<uuid:model_id>/aliases/set', ('POST',)): (
            '_r_aliases_set',
            'plugin.training-core.model.write',
        ),
        ('models/<uuid:model_id>/aliases/<slug:alias>/delete', ('POST',)): (
            '_r_aliases_delete',
            'plugin.training-core.model.admin',
        ),
        ('model-versions/<uuid:version_id>/signature', ('POST',)): (
            '_r_signature_set',
            'plugin.training-core.model.write',
        ),
        ('model-versions/<uuid:version_id>/card', ('POST',)): (
            '_r_card_set',
            'plugin.training-core.model.write',
        ),
        ('promotion-requests/<uuid:request_id>/approve', ('POST',)): (
            '_r_promotions_approve',
            'plugin.training-core.model.admin',
        ),
        ('promotion-requests/<uuid:request_id>/reject', ('POST',)): (
            '_r_promotions_reject',
            'plugin.training-core.model.admin',
        ),
    }

    sample_uuid = '00000000-0000-4000-8000-000000000001'
    samples: dict[tuple[str, tuple[str, ...]], dict[str, object]] = {
        ('model-versions/<uuid:version_id>/transition-stage', ('POST',)): {
            'to_stage': 'prod',
            'reason': '验证通过',
            'approval_token': 'approval-1',
        },
        ('models/<uuid:model_id>/aliases/set', ('POST',)): {
            'alias': 'champion',
            'version_id': sample_uuid,
        },
        ('models/<uuid:model_id>/aliases/<slug:alias>/delete', ('POST',)): {},
        ('model-versions/<uuid:version_id>/signature', ('POST',)): {
            'inputs': [{'name': 'image', 'dtype': 'float32', 'shape': [1, 3, 224, 224]}],
            'outputs': [{'name': 'class', 'dtype': 'int64', 'shape': [1]}],
            'params': {'threshold': '0.5'},
        },
        ('model-versions/<uuid:version_id>/card', ('POST',)): {
            'body_md': '# Model Card',
            'risks': [{'name': 'bias', 'mitigation': 'review'}],
            'intended_use': {'primary': 'classification'},
            'limitations': [{'name': 'low-light'}],
        },
        ('promotion-requests/<uuid:request_id>/approve', ('POST',)): {
            'approval_token': 'approval-1',
        },
        ('promotion-requests/<uuid:request_id>/reject', ('POST',)): {
            'reason': '指标未达标',
        },
    }

    report = validate_contracts(PLUGIN_DIR)
    records = _load_api_contract_records()
    missing = set(expected_routes) - set(records)
    assert not missing, f'Model Registry 高风险 API 缺少契约: {sorted(missing)}'
    assert 'contracts/api/training-model-registry.schema.json' in set(
        report.data['contracts']['api']
    )

    for route_key, (handler, permission) in expected_routes.items():
        contract = records[route_key]
        assert contract.get('handler') == handler
        assert contract.get('required_permission') == permission
        assert 'request_schema' in contract
        assert 'response_schema' in contract
        schema = _schema_with_model_registry_api_defs(contract['request_schema'])
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        validator.validate(samples[route_key])
        with pytest.raises(JsonSchemaValidationError):
            validator.validate({**samples[route_key], 'unexpected': True})

    api_contract_errors = [
        issue
        for issue in report.issues
        if issue.severity == 'error'
        and str(issue.path).startswith('contracts/api')
    ]
    assert api_contract_errors == []


def test_hpo_http_api_contracts_cover_study_lifecycle_and_trials() -> None:
    """HPO Study 生命周期和 Trial 查询入口必须拥有 API 契约。"""

    from src.plugin_sdk.tools.devtools import validate_contracts

    expected_routes = {
        ('projects/<uuid:project_id>/hpo-studies/create', ('POST',)): (
            '_r_hpo_studies_create',
            'plugin.training-core.hpo.write',
        ),
        ('projects/<uuid:project_id>/hpo-studies/<uuid:study_id>/start', ('POST',)): (
            '_r_hpo_studies_start',
            'plugin.training-core.hpo.write',
        ),
        ('projects/<uuid:project_id>/hpo-studies/<uuid:study_id>/pause', ('POST',)): (
            '_r_hpo_studies_pause',
            'plugin.training-core.hpo.write',
        ),
        ('projects/<uuid:project_id>/hpo-studies/<uuid:study_id>/cancel', ('POST',)): (
            '_r_hpo_studies_cancel',
            'plugin.training-core.hpo.write',
        ),
        ('projects/<uuid:project_id>/hpo-studies/<uuid:study_id>/trials', ('GET',)): (
            '_r_hpo_trials_list',
            'plugin.training-core.hpo.read',
        ),
    }

    sample_uuid = '00000000-0000-4000-8000-000000000001'
    samples: dict[tuple[str, tuple[str, ...]], dict[str, object]] = {
        ('projects/<uuid:project_id>/hpo-studies/create', ('POST',)): {
            'experiment_id': sample_uuid,
            'name': 'learning-rate-sweep',
            'strategy': 'asha',
            'objective_metric': 'val_loss',
            'direction': 'minimize',
            'max_trials': 12,
            'max_concurrent_trials': 2,
            'max_total_gpu_hours': '24',
            'search_space': {
                'lr': {'type': 'log', 'minval': -5, 'maxval': -1, 'base': 10},
                'batch_size': {'type': 'categorical', 'vals': [16, 32]},
            },
            'job_template': {
                'env_preset_version_id': sample_uuid,
                'dataset_version_ids': [sample_uuid],
                'entrypoint': 'train.py',
                'args': ['--epochs', '5'],
                'gpu_request': {'count': 1, 'kind': 'gpu'},
            },
            'asha_num_rungs': 3,
            'asha_divisor': 4,
            'asha_rung_interval': 100,
        },
        ('projects/<uuid:project_id>/hpo-studies/<uuid:study_id>/start', ('POST',)): {},
        ('projects/<uuid:project_id>/hpo-studies/<uuid:study_id>/pause', ('POST',)): {},
        ('projects/<uuid:project_id>/hpo-studies/<uuid:study_id>/cancel', ('POST',)): {},
        ('projects/<uuid:project_id>/hpo-studies/<uuid:study_id>/trials', ('GET',)): {},
    }

    report = validate_contracts(PLUGIN_DIR)
    records = _load_api_contract_records()
    missing = set(expected_routes) - set(records)
    assert not missing, f'HPO API 缺少契约: {sorted(missing)}'
    assert 'contracts/api/training-hpo.schema.json' in set(
        report.data['contracts']['api']
    )

    for route_key, (handler, permission) in expected_routes.items():
        contract = records[route_key]
        assert contract.get('handler') == handler
        assert contract.get('required_permission') == permission
        assert 'request_schema' in contract
        assert 'response_schema' in contract
        schema = _schema_with_hpo_api_defs(contract['request_schema'])
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        validator.validate(samples[route_key])
        with pytest.raises(JsonSchemaValidationError):
            validator.validate({**samples[route_key], 'unexpected': True})

    api_contract_errors = [
        issue
        for issue in report.issues
        if issue.severity == 'error'
        and str(issue.path).startswith('contracts/api')
    ]
    assert api_contract_errors == []


def test_legacy_workspace_http_api_contracts_are_removed() -> None:
    """Workspace 已迁入 training-workspace，不保留 Core 兼容 API 或契约。"""

    from src.plugin_sdk.tools.devtools import validate_contracts

    report = validate_contracts(PLUGIN_DIR)
    legacy_paths = {
        'projects/<uuid:project_id>/workspaces',
        'projects/<uuid:project_id>/workspaces/create',
        'workspaces/<uuid:workspace_id>',
        'workspaces/<uuid:workspace_id>/stop',
        'workspaces/<uuid:workspace_id>/touch',
        'workspaces/<uuid:workspace_id>/extend',
        'workspaces/<uuid:workspace_id>/token',
        'workspaces/<uuid:workspace_id>/runtime-credential',
        'workspaces/<uuid:workspace_id>/proxy-ticket',
        'workspaces/<uuid:workspace_id>/revoke-tokens',
        'workspaces/<uuid:workspace_id>/audit-events',
        'workspaces/<uuid:workspace_id>/proxy-info',
    }
    records = _load_api_contract_records()
    assert legacy_paths.isdisjoint({path for path, _methods in records})
    assert not (PLUGIN_DIR / 'backend' / 'api' / 'workspace.py').exists()
    assert not (PLUGIN_DIR / 'contracts' / 'api' / 'training-workspace.schema.json').exists()
    assert 'contracts/api/training-workspace.schema.json' not in set(
        report.data['contracts']['api']
    )


def test_tracking_routes_declared(manifest):
    routes = {
        (item['path'], tuple(item.get('methods') or ()), item.get('required_permission'))
        for item in manifest.get('api_routes') or []
        if 'tracking' in item.get('path', '')
    }
    expected = {
        ('projects/<uuid:project_id>/tracking/runs', ('GET',), 'plugin.training-core.tracking.read'),
        ('projects/<uuid:project_id>/tracking/runs/start', ('POST',), 'plugin.training-core.tracking.write'),
        ('tracking/runs/<uuid:run_id>', ('GET',), 'plugin.training-core.tracking.read'),
        ('tracking/runs/<uuid:run_id>/flush', ('POST',), 'plugin.training-core.tracking.write'),
        ('tracking/runs/<uuid:run_id>/end', ('POST',), 'plugin.training-core.tracking.write'),
        ('tracking/runs/<uuid:run_id>/tokens/issue', ('POST',), 'plugin.training-core.tracking.write'),
        ('tracking/ingest', ('POST',), 'allowAny'),
        ('tracking/artifacts/prepare-upload', ('POST',), 'allowAny'),
        ('tracking/artifacts/complete-upload', ('POST',), 'allowAny'),
        ('tracking/runs/<uuid:run_id>/detail', ('GET',), 'plugin.training-core.tracking.read'),
        ('tracking/runs/<uuid:run_id>/metrics', ('GET',), 'plugin.training-core.tracking.read'),
        ('tracking/runs/<uuid:run_id>/metric-names', ('GET',), 'plugin.training-core.tracking.read'),
        ('projects/<uuid:project_id>/tracking/sdk-guide', ('GET',), 'plugin.training-core.tracking.read'),
    }
    missing = expected - routes
    assert not missing, f'缺少 tracking routes: {sorted(missing)}'


def test_phase_b_routes_declared(manifest):
    """必须声明 tensorboard-sessions 与 unified-timeline 路由。"""
    all_routes = {
        (item.get('path', ''), tuple(item.get('methods') or ()), item.get('required_permission') or '')
        for item in manifest.get('api_routes') or []
    }
    expected_tb = {
        ('projects/<uuid:project_id>/tensorboard-sessions', ('GET',), 'plugin.training-core.tensorboard.read'),
        ('projects/<uuid:project_id>/tensorboard-sessions/create', ('POST',), 'plugin.training-core.tensorboard.admin'),
        ('tensorboard-sessions/<uuid:session_id>', ('GET',), 'plugin.training-core.tensorboard.read'),
        ('tensorboard-sessions/<uuid:session_id>/proxy-info', ('GET',), 'plugin.training-core.tensorboard.read'),
        ('tensorboard-sessions/<uuid:session_id>/touch', ('POST',), 'plugin.training-core.tensorboard.read'),
        ('tensorboard-sessions/<uuid:session_id>/stop', ('POST',), 'plugin.training-core.tensorboard.admin'),
        ('tensorboard-sessions/<uuid:session_id>/extend', ('POST',), 'plugin.training-core.tensorboard.admin'),
    }
    expected_timeline = {
        ('projects/<uuid:project_id>/unified-timeline', ('GET',), 'plugin.training-core.tracking.read'),
        ('projects/<uuid:project_id>/unified-timeline/summary', ('GET',), 'plugin.training-core.tracking.read'),
    }
    missing_tb = expected_tb - all_routes
    assert not missing_tb, f'缺少 tensorboard session routes: {sorted(missing_tb)}'
    missing_timeline = expected_timeline - all_routes
    assert not missing_timeline, f'缺少 unified timeline routes: {sorted(missing_timeline)}'


def test_phase_b_permissions_declared(manifest):
    """必须声明 tensorboard.read / tensorboard.admin 权限。"""
    items = manifest.get('permission_items') or []
    permissions = {item['permission'] for item in items}
    assert 'tensorboard.read' in permissions, '缺少 tensorboard.read 权限'
    assert 'tensorboard.admin' in permissions, '缺少 tensorboard.admin 权限'


def test_phase_b_audit_actions_declared(manifest):
    """必须声明 tensorboard session 审计动作。"""
    actions = {a['action'] for a in (manifest.get('audit_actions') or [])}
    for required in (
        'training.tensorboard.session.created',
        'training.tensorboard.session.stopped',
        'training.tensorboard.session.accessed',
        'training.tensorboard.session.extended',
    ):
        assert required in actions, f'缺少审计动作: {required}'


def test_phase_c_routes_declared(manifest):
    """必须声明搜索/对比/保存视图/对比集/报告路由。"""
    all_routes = {
        (item.get('path', ''), tuple(item.get('methods') or ()), item.get('required_permission') or '')
        for item in manifest.get('api_routes') or []
    }
    expected = {
        ('projects/<uuid:project_id>/runs/search', ('GET', 'POST'), 'plugin.training-core.tracking.read'),
        ('projects/<uuid:project_id>/runs/count', ('GET',), 'plugin.training-core.tracking.read'),
        ('projects/<uuid:project_id>/runs/compare', ('POST',), 'plugin.training-core.tracking.read'),
        ('projects/<uuid:project_id>/saved-views', ('GET',), 'plugin.training-core.tracking.read'),
        ('projects/<uuid:project_id>/saved-views/create', ('POST',), 'plugin.training-core.tracking.read'),
        ('saved-views/<uuid:view_id>', ('GET',), 'plugin.training-core.tracking.read'),
        ('saved-views/<uuid:view_id>/update', ('POST',), 'plugin.training-core.tracking.read'),
        ('saved-views/<uuid:view_id>/delete', ('POST',), 'plugin.training-core.tracking.read'),
        ('projects/<uuid:project_id>/comparison-sets', ('GET',), 'plugin.training-core.tracking.read'),
        ('projects/<uuid:project_id>/comparison-sets/create', ('POST',), 'plugin.training-core.tracking.read'),
        ('comparison-sets/<uuid:set_id>', ('GET',), 'plugin.training-core.tracking.read'),
        ('comparison-sets/<uuid:set_id>/update', ('POST',), 'plugin.training-core.tracking.read'),
        ('comparison-sets/<uuid:set_id>/delete', ('POST',), 'plugin.training-core.tracking.read'),
        ('projects/<uuid:project_id>/reports/generate', ('POST',), 'plugin.training-core.report.write'),
        ('projects/<uuid:project_id>/reports', ('GET',), 'plugin.training-core.report.read'),
        ('projects/<uuid:project_id>/reports/<uuid:report_id>', ('GET',), 'plugin.training-core.report.read'),
        ('projects/<uuid:project_id>/reports/<uuid:report_id>/delete', ('POST',), 'plugin.training-core.report.write'),
    }
    missing = expected - all_routes
    assert not missing, f'缺少搜索/对比路由: {sorted(missing)}'


def test_phase_c_permissions_declared(manifest):
    """必须声明 report.read / report.write 权限。"""
    items = manifest.get('permission_items') or []
    permissions = {item['permission'] for item in items}
    assert 'report.read' in permissions, '缺少 report.read 权限'
    assert 'report.write' in permissions, '缺少 report.write 权限'


def test_phase_c_models_declared(manifest):
    """必须声明 RunSavedView / RunComparisonSet / ExperimentReport 模型。"""
    model_names = {m['name'] for m in manifest.get('database_models') or []}
    for required in ('RunSavedView', 'RunComparisonSet', 'ExperimentReport'):
        assert required in model_names, f'缺少搜索/报告模型: {required}'


def test_phase_c_audit_actions_declared(manifest):
    """必须声明报告与搜索审计动作。"""
    actions = {a['action'] for a in (manifest.get('audit_actions') or [])}
    for required in (
        'training.report.generated',
        'training.report.deleted',
        'training.run.saved_view.created',
        'training.run.saved_view.updated',
        'training.run.saved_view.deleted',
        'training.run.comparison_set.created',
        'training.run.comparison_set.updated',
        'training.run.comparison_set.deleted',
    ):
        assert required in actions, f'缺少搜索/报告审计动作: {required}'


def test_phase_d_routes_declared(manifest):
    """必须声明模型注册表路由。"""
    all_routes = {
        (item.get('path', ''), tuple(item.get('methods') or ()), item.get('required_permission') or '')
        for item in manifest.get('api_routes') or []
    }
    expected = {
        ('projects/<uuid:project_id>/models', ('GET',), 'plugin.training-core.model.read'),
        ('projects/<uuid:project_id>/models/create', ('POST',), 'plugin.training-core.model.write'),
        ('models/<uuid:model_id>', ('GET',), 'plugin.training-core.model.read'),
        ('models/<uuid:model_id>/update', ('POST',), 'plugin.training-core.model.write'),
        ('models/<uuid:model_id>/delete', ('POST',), 'plugin.training-core.model.admin'),
        ('models/<uuid:model_id>/versions', ('GET',), 'plugin.training-core.model.read'),
        ('models/<uuid:model_id>/versions/create', ('POST',), 'plugin.training-core.model.write'),
        ('model-versions/<uuid:version_id>', ('GET',), 'plugin.training-core.model.read'),
        ('model-versions/<uuid:version_id>/transition-stage', ('POST',), 'plugin.training-core.model.write'),
        ('models/<uuid:model_id>/aliases', ('GET',), 'plugin.training-core.model.read'),
        ('models/<uuid:model_id>/aliases/set', ('POST',), 'plugin.training-core.model.write'),
        ('models/<uuid:model_id>/aliases/<slug:alias>/delete', ('POST',), 'plugin.training-core.model.admin'),
        ('model-versions/<uuid:version_id>/signature', ('GET',), 'plugin.training-core.model.read'),
        ('model-versions/<uuid:version_id>/card', ('GET',), 'plugin.training-core.model.read'),
        ('projects/<uuid:project_id>/promotion-requests', ('GET',), 'plugin.training-core.model.read'),
        ('promotion-requests/<uuid:request_id>', ('GET',), 'plugin.training-core.model.read'),
        ('promotion-requests/<uuid:request_id>/approve', ('POST',), 'plugin.training-core.model.admin'),
        ('promotion-requests/<uuid:request_id>/reject', ('POST',), 'plugin.training-core.model.admin'),
    }
    missing = expected - all_routes
    assert not missing, f'缺少模型注册表 routes: {sorted(missing)}'


def test_phase_d_permissions_declared(manifest):
    """必须声明 model.admin 权限。"""
    items = manifest.get('permission_items') or []
    permissions = {item['permission'] for item in items}
    assert 'model.admin' in permissions, '缺少 model.admin 权限'


def test_phase_d_models_declared(manifest):
    """必须声明 RegisteredModel 等 6 个模型。"""
    model_names = {m['name'] for m in manifest.get('database_models') or []}
    for required in ('RegisteredModel', 'RegisteredModelVersion', 'ModelAlias',
                     'ModelSignature', 'ModelCard', 'ModelPromotionRequest'):
        assert required in model_names, f'缺少模型注册表模型: {required}'


def test_phase_d_audit_actions_declared(manifest):
    """必须声明模型注册表审计动作。"""
    actions = {a['action'] for a in (manifest.get('audit_actions') or [])}
    for required in (
        'training.model.registered_model.created',
        'training.model.registered_model.updated',
        'training.model.registered_model.deleted',
        'training.model.version.created',
        'training.model.version.stage_transitioned',
        'training.model.alias.set',
        'training.model.alias.deleted',
        'training.model.signature.set',
        'training.model.card.set',
        'training.model.promotion.approved',
        'training.model.promotion.rejected',
    ):
        assert required in actions, f'缺少模型注册表审计动作: {required}'


def test_phase_e_routes_declared(manifest):
    """必须声明 HPO 路由。"""
    all_routes = {
        (item.get('path', ''), tuple(item.get('methods') or ()), item.get('required_permission') or '')
        for item in manifest.get('api_routes') or []
    }
    expected = {
        ('projects/<uuid:project_id>/hpo-studies', ('GET',), 'plugin.training-core.hpo.read'),
        ('projects/<uuid:project_id>/hpo-studies/create', ('POST',), 'plugin.training-core.hpo.write'),
        ('projects/<uuid:project_id>/hpo-studies/<uuid:study_id>', ('GET',), 'plugin.training-core.hpo.read'),
        ('projects/<uuid:project_id>/hpo-studies/<uuid:study_id>/start', ('POST',), 'plugin.training-core.hpo.write'),
        ('projects/<uuid:project_id>/hpo-studies/<uuid:study_id>/pause', ('POST',), 'plugin.training-core.hpo.write'),
        ('projects/<uuid:project_id>/hpo-studies/<uuid:study_id>/cancel', ('POST',), 'plugin.training-core.hpo.write'),
        ('projects/<uuid:project_id>/hpo-studies/<uuid:study_id>/trials', ('GET',), 'plugin.training-core.hpo.read'),
    }
    missing = expected - all_routes
    assert not missing, f'缺少 HPO routes: {sorted(missing)}'


def test_phase_e_permissions_declared(manifest):
    """必须声明 hpo.read / hpo.write 权限。"""
    items = manifest.get('permission_items') or []
    permissions = {item['permission'] for item in items}
    assert 'hpo.read' in permissions, '缺少 hpo.read 权限'
    assert 'hpo.write' in permissions, '缺少 hpo.write 权限'


def test_phase_e_models_declared(manifest):
    """必须声明 HpoStudy 等 4 个模型。"""
    model_names = {m['name'] for m in manifest.get('database_models') or []}
    for required in ('HpoStudy', 'HpoTrial', 'HpoSearcherSnapshot', 'HpoControllerTick'):
        assert required in model_names, f'缺少 HPO 模型: {required}'


def test_phase_e_audit_actions_declared(manifest):
    """必须声明 HPO 审计动作。"""
    actions = {a['action'] for a in (manifest.get('audit_actions') or [])}
    for required in (
        'training.hpo.study.created',
        'training.hpo.study.started',
        'training.hpo.study.paused',
        'training.hpo.study.cancelled',
        'training.hpo.study.completed',
    ):
        assert required in actions, f'缺少 HPO 审计动作: {required}'


def test_phase_e_scheduler_job_declared(manifest):
    """必须声明 hpo-controller-tick 调度任务。"""
    jobs = manifest.get('scheduler_jobs') or []
    job_ids = {j.get('id') for j in jobs}
    assert 'hpo-controller-tick' in job_ids, '缺少 hpo-controller-tick 调度任务'


def test_phase_g_routes_declared(manifest):
    """必须声明数据治理与血缘路由。"""
    all_routes = {
        (item.get('path', ''), tuple(item.get('methods') or ()), item.get('required_permission') or '')
        for item in manifest.get('api_routes') or []
    }
    expected = {
        ('datasets/<uuid:dataset_id>/versions/<uuid:version_id>/profile', ('GET',), 'plugin.training-core.dataset.governance.read'),
        ('datasets/<uuid:dataset_id>/versions/<uuid:version_id>/profile/build', ('POST',), 'plugin.training-core.dataset.governance.write'),
        ('datasets/<uuid:dataset_id>/versions/<uuid:version_id>/schema', ('GET',), 'plugin.training-core.dataset.governance.read'),
        ('datasets/<uuid:dataset_id>/versions/<uuid:version_id>/schema/infer', ('POST',), 'plugin.training-core.dataset.governance.write'),
        ('datasets/<uuid:dataset_id>/versions/<uuid:version_id>/schema/set', ('POST',), 'plugin.training-core.dataset.governance.write'),
        ('datasets/<uuid:dataset_id>/quality-rules', ('GET',), 'plugin.training-core.dataset.governance.read'),
        ('datasets/<uuid:dataset_id>/quality-rules/create', ('POST',), 'plugin.training-core.dataset.governance.write'),
        ('datasets/<uuid:dataset_id>/versions/<uuid:version_id>/slices', ('GET',), 'plugin.training-core.dataset.governance.read'),
        ('datasets/<uuid:dataset_id>/versions/<uuid:version_id>/slices/create', ('POST',), 'plugin.training-core.dataset.governance.write'),
        ('projects/<uuid:project_id>/lineage/graph', ('GET',), 'plugin.training-core.dataset.governance.read'),
        ('lineage/dataset-versions/<uuid:dataset_version_id>', ('GET',), 'plugin.training-core.dataset.governance.read'),
        ('lineage/model-versions/<uuid:model_version_id>', ('GET',), 'plugin.training-core.dataset.governance.read'),
    }
    missing = expected - all_routes
    assert not missing, f'缺少数据治理 routes: {sorted(missing)}'


def test_phase_g_permissions_declared(manifest):
    """必须声明 dataset.governance.read / write 权限。"""
    items = manifest.get('permission_items') or []
    permissions = {item['permission'] for item in items}
    assert 'dataset.governance.read' in permissions, '缺少 dataset.governance.read 权限'
    assert 'dataset.governance.write' in permissions, '缺少 dataset.governance.write 权限'


def test_phase_g_models_declared(manifest):
    """必须声明 6 个数据治理模型。"""
    model_names = {m['name'] for m in manifest.get('database_models') or []}
    for required in ('DatasetProfile', 'DatasetSchema', 'DatasetQualityRule',
                     'DatasetQualityResult', 'DatasetSlice', 'TrainingLineageEdge'):
        assert required in model_names, f'缺少数据治理模型: {required}'


def test_phase_g_audit_actions_declared(manifest):
    """必须声明数据治理审计动作。"""
    actions = {a['action'] for a in (manifest.get('audit_actions') or [])}
    for required in (
        'training.dataset.profile.built',
        'training.dataset.schema.inferred',
        'training.dataset.schema.set',
        'training.dataset.quality_rule.created',
        'training.dataset.quality_rule.deleted',
        'training.dataset.quality.checked',
    ):
        assert required in actions, f'缺少数据治理审计动作: {required}'


def test_phase_g_scheduler_job_declared(manifest):
    """必须声明 lineage-materialize 调度任务。"""
    jobs = manifest.get('scheduler_jobs') or []
    job_ids = {j.get('id') for j in jobs}
    assert 'lineage-materialize' in job_ids, '缺少 lineage-materialize 调度任务'


def test_legacy_workspace_routes_are_removed_from_training_core(manifest):
    """Workspace 路由完全归 training-workspace，Core 不留兼容层。"""
    all_routes = {
        (item.get('path', ''), tuple(item.get('methods') or ()), item.get('required_permission') or '')
        for item in manifest.get('api_routes') or []
    }
    legacy_paths = {
        'projects/<uuid:project_id>/workspaces',
        'projects/<uuid:project_id>/workspaces/create',
        'workspaces/<uuid:workspace_id>',
        'workspaces/<uuid:workspace_id>/stop',
        'workspaces/<uuid:workspace_id>/touch',
        'workspaces/<uuid:workspace_id>/extend',
        'workspaces/<uuid:workspace_id>/token',
        'workspaces/<uuid:workspace_id>/revoke-tokens',
        'workspaces/<uuid:workspace_id>/runtime-credential',
        'workspaces/<uuid:workspace_id>/proxy-ticket',
        'workspaces/<uuid:workspace_id>/audit-events',
        'workspaces/<uuid:workspace_id>/proxy-info',
    }
    assert legacy_paths.isdisjoint({path for path, _methods, _permission in all_routes})
    assert not any(path.startswith('ws/workspaces/') for path, _methods, _permission in all_routes)


def test_legacy_workspace_permissions_are_removed(manifest):
    items = manifest.get('permission_items') or []
    permissions = {item['permission'] for item in items}
    assert {'workspace.read', 'workspace.write', 'workspace.ssh'}.isdisjoint(permissions)


def test_legacy_workspace_models_are_logically_retired(manifest):
    model_names = {m['name'] for m in manifest.get('database_models') or []}
    assert {
        'TrainingWorkspaceSession',
        'TrainingWorkspaceTokenGrant',
        'TrainingWorkspaceAuditEvent',
    }.isdisjoint(model_names)


def test_legacy_workspace_audit_actions_are_unregistered(manifest):
    actions = {a['action'] for a in (manifest.get('audit_actions') or [])}
    assert not any(action.startswith('training.workspace.') for action in actions)


def test_legacy_workspace_scheduler_job_is_unregistered(manifest):
    jobs = manifest.get('scheduler_jobs') or []
    job_ids = {j.get('id') for j in jobs}
    assert 'workspace-sweep' not in job_ids


def test_legacy_workspace_frontend_components_are_unregistered(manifest):
    components = manifest.get('frontend') or []
    names = {c.get('name') for c in components}
    assert 'TrainingWorkspaceList' not in names
    assert 'TrainingWorkspaceDetail' not in names


def test_plugin_hooks_declared(manifest):
    """插件 Hook 声明必须只包含当前有发布者的事件名。"""
    hook_names = {hook['name'] for hook in manifest.get('plugin_hooks') or []}
    required = {
        'training.scheduler.gpu.allocated', 'training.scheduler.job.dispatched',
        'training.scheduler.job.cancel_requested',
        'runner.exec.state_changed',
        'runner.cleanup.completed', 'runner.cleanup.failed',
        'approval.decision',
    }
    missing = required - hook_names
    assert not missing, f'缺少 plugin_hooks 订阅声明: {sorted(missing)}'
    # Runner 发布的是事件，必须走事件订阅；只有 @plugin_hook 收不到心跳。
    event_names = {item['name'] for item in manifest.get('events') or []}
    terminal_events = {'training.scheduler.job.completed', 'training.scheduler.job.failed'}
    assert terminal_events <= event_names
    assert 'runner.exec.heartbeat' in event_names
    assert 'runner.exec.heartbeat' not in hook_names, (
        'runner.exec.heartbeat 必须是事件订阅，双注册会导致重复投递'
    )
    assert not terminal_events & hook_names
    orphan_hooks = {'scheduler.job.cancelled', 'scheduler.job.preempted'}
    assert not (hook_names & orphan_hooks), f'不得声明无发布者 Hook: {sorted(hook_names & orphan_hooks)}'


def test_runner_artifact_ready_event_declared(manifest):
    events = {item['name']: item.get('handler') for item in manifest.get('events') or []}
    handler = events.get('runner.exec.artifact_ready')
    assert handler is not None
    assert getattr(handler, '__name__', handler) in {
        'on_runner_artifact_ready',
        '_event_runner_artifact_ready',
        '_evt_artifact_ready',
    }


def test_runner_log_chunk_event_declared(manifest):
    events = {item['name']: item.get('handler') for item in manifest.get('events') or []}
    handler = events.get('runner.exec.log_chunk')
    assert handler is not None
    assert getattr(handler, '__name__', handler) in {
        'on_runner_log_chunk',
        '_evt_log_chunk',
    }


def test_critical_http_api_routes_declared(manifest):
    paths = {route['path'] for route in manifest.get('api_routes') or []}
    critical = {
        'projects', 'projects/create',
        'experiments/<uuid:experiment_id>/jobs/submit',
        'experiments/<uuid:experiment_id>/analysis',
        'jobs/<uuid:job_id>',
        'jobs/<uuid:job_id>/timeline',
        'jobs/<uuid:job_id>/logs',
        'jobs/<uuid:job_id>/diagnostics/<slug:diagnosis_code>/resolve',
        'jobs/<uuid:job_id>/diagnostics/<slug:diagnosis_code>/cleanup-replay',
        'jobs/<uuid:job_id>/retry',
        'jobs/<uuid:job_id>/clone',
        'jobs/<uuid:job_id>/cancel',
        'artifacts/<uuid:artifact_id>/download-url',
        'outbox/<uuid:event_id>/replay',
        'projects/<uuid:project_id>/notifications/preferences',
        'projects/<uuid:project_id>/notifications/webhooks/create',
        'projects/<uuid:project_id>/alerts/summary',
        'projects/<uuid:project_id>/secrets',
        'projects/<uuid:project_id>/secrets/create',
        'projects/<uuid:project_id>/pool/update',
        'env-presets/<uuid:preset_id>/versions/create',
        'datasets/<uuid:dataset_id>/versions/create',
    }
    missing = critical - paths
    assert not missing, f'缺少关键 HTTP API 路由声明: {sorted(missing)}'


def test_personal_quota_is_optional_dashboard_module_and_profile_slot():
    manifest = effective_manifest()
    assert 'frontend.dashboard' in {item['permission'] for item in manifest['permissions'] if isinstance(item, dict)}
    entry, = [item for item in manifest['frontend'] if item.get('name') == 'PersonalQuotaCard']
    assert entry['type'] == 'dashboard'
    assert entry['entry'] == 'HostSlots/PersonalQuotaCard.vue'
    assert entry['required_permission'] == 'plugin.training-core.project.read'
    assert entry['props'] == {'embedded': True}
    assert entry['dashboard']['moduleType'] == 'plugin.training-core.personal-quota'
    assert entry['dashboard']['minW'] == 4 and entry['dashboard']['minH'] == 4
    assert entry['dashboard']['defaultW'] == 6 and entry['dashboard']['defaultH'] == 4
    quota_slots = [item for item in manifest['host_slots'] if item.get('name') == 'PersonalQuotaCard']
    assert [slot['slot_id'] for slot in quota_slots] == ['user.profile.tabs']


def test_personal_quota_dashboard_registry_accepts_only_opt_in_layout():
    from unittest.mock import patch
    from src.apps.dashboard.modules.registry import DashboardModuleRegistry
    from src.apps.dashboard.modules.service import _default_layout_from_definitions, _sync_plugin_dashboard_modules
    from src.apps.dashboard.modules.validation import DashboardValidationError, sanitize_layout
    from src.apps.plugin.core.manager import plugin_manager

    entry, = [item for item in effective_manifest()['frontend'] if item.get('name') == 'PersonalQuotaCard']
    registry = plugin_manager.registry
    dashboard_registry = DashboardModuleRegistry()
    with patch.object(registry, '_frontend_components', {}), patch.object(registry, '_dashboard_modules', {}):
        registry.register_frontend_component(
            'training-core', entry['name'], entry['type'], entry['entry'], title=entry['title'],
            icon=entry['icon'], props=entry['props'], dashboard=entry['dashboard'],
            required_permission=entry['required_permission'],
        )
        with patch.object(registry, 'get_dashboard_modules', return_value=list(registry._dashboard_modules.values())):
            _sync_plugin_dashboard_modules(dashboard_registry)
    definition, = dashboard_registry.list_modules()
    assert definition['component'] == 'plugin'
    assert definition['requiredPermission'] == 'plugin.training-core.project.read'
    assert definition['props'] == {'embedded': True}
    assert _default_layout_from_definitions([definition], [])['modules'] == []
    item = {'id': 'quota-1', 'moduleType': definition['moduleType'], 'x': 2, 'y': 1, 'w': 6, 'h': 4,
            'displayMode': 'card', 'hidden': True, 'dataConfig': {}, 'displayConfig': {}}
    saved, = sanitize_layout({'modules': [item]}, [definition], [], allow_missing=False, strict=True)['modules']
    assert (saved['x'], saved['y'], saved['w'], saved['h'], saved['hidden']) == (2, 1, 6, 4, True)
    with pytest.raises(DashboardValidationError):
        sanitize_layout({'modules': [item]}, [], [], allow_missing=False, strict=True)


def test_single_object_transfer_bound_matches_training_manifest():
    """代码与SDK产物签发上限不得大于宿主声明。"""
    from backend.services.storage_limits import MAX_SIGNED_SINGLE_OBJECT_BYTES

    assert raw_manifest()["storage"]["max_object_bytes"] == MAX_SIGNED_SINGLE_OBJECT_BYTES
