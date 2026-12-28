from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml


PLUGIN_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope='module')
def raw_manifest() -> dict:
    path = PLUGIN_ROOT / 'plugin.yaml'
    assert path.is_file(), 'training-cvat/plugin.yaml 尚未创建'
    return yaml.safe_load(path.read_text(encoding='utf-8')) or {}


@pytest.fixture(scope='module')
def manifest() -> dict:
    from training_cvat_manifest_utils import effective_manifest

    return effective_manifest()


def test_manifest_declares_only_scoped_training_core_apis(raw_manifest):
    permissions = {item['permission'] for item in raw_manifest['permissions']}
    expected = {
        'plugin.api:training-core.training.project.get',
        'plugin.api:training-core.training.dataset.external_tree_import.source',
        'plugin.api:training-core.training.dataset.external_tree_import.inspect',
        'plugin.api:training-core.training.dataset.external_tree_import.start',
        'plugin.api:training-core.training.dataset.external_tree_import.finalize',
        'plugin.api:training-core.training.dataset.external_tree_import.abort',
        'plugin.api:training-core.training.dataset.consumption.register',
        'plugin.api:training-core.training.dataset.consumption.list',
    }
    assert expected <= permissions
    assert not {
        permission for permission in permissions
        if permission.startswith('plugin.api:training-core.') and permission not in expected
    }
    assert raw_manifest['test_placement'] == 'plugin_only'
    assert raw_manifest['auto_enable'] is False


def test_manifest_declares_private_cvat_egress(raw_manifest):
    egress = {item['name']: item for item in raw_manifest['network']['egress']}
    cvat = egress['cvat_api']
    assert cvat['schemes'] == ['http', 'https']
    assert cvat['hosts'] == ['*']
    assert cvat['methods'] == ['GET', 'POST']
    assert cvat['allow_private_network'] is True
    # 导出归档随镜像增长（实测可达 50 GiB 级），egress 上限必须与 training-core lease 默认
    # max_archive_bytes（1 TiB 天花板）一致，否则大归档会在下载阶段被截断报 archive_download_size_exceeded。
    assert cvat['max_response_bytes'] == 1099511627776
    # 含镜像的大归档单次下载+导入远超沙箱默认 30s，必须显式放宽，否则 poll 任务超时进 DLQ 致 run 卡死 importing。
    assert raw_manifest['runtime']['execution_timeout_seconds'] == 3600


def test_manifest_declares_sanitized_catalog_cache_namespace(raw_manifest):
    grants = {item['name']: item for item in raw_manifest.get('cache_namespaces') or []}
    catalog = grants['catalog_page']
    assert set(catalog['operations']) == {'get', 'set'}
    assert catalog['default_ttl_seconds'] == 60
    assert catalog['max_ttl_seconds'] == 60
    assert catalog['loss_tolerance'] == 'acceptable'
    assert catalog['recovery'] == 'refetch_from_cvat'
    assert catalog['sensitive'] is False
    assert [item['name'] for item in catalog['key_fields']] == [
        'kind', 'project_id', 'connection_id', 'resource_id', 'page', 'page_size',
    ]


def test_effective_manifest_declares_cvat_models(manifest):
    models = {item['name']: item for item in manifest.get('database_models') or []}
    assert {'CvatConnection', 'CvatImportRun', 'CvatImportAuditSnapshot'} <= set(models)
    assert ['project_id', 'name'] in models['CvatConnection']['unique_together']
    assert models['CvatConnection']['fields']['version']['default'] == 1
    assert models['CvatConnection']['fields']['last_test_status']['default'] == 'never'
    assert models['CvatConnection']['fields']['last_tested_at']['null'] is True
    assert models['CvatConnection']['access']['concurrency'] == {
        'version_field': 'version', 'idempotency_field': 'idempotency_key',
    }
    assert models['CvatImportRun']['fields']['idempotency_key']['unique'] is True
    assert models['CvatImportRun']['fields']['format_name_snapshot']['blank'] is True
    assert ['import_run_id', 'resource_revision'] in models['CvatImportAuditSnapshot']['unique_together']
    assert models['CvatConnection']['relations'][0]['direction'] == 'reverse'
    assert models['CvatImportRun']['relations'][0]['direction'] == 'forward'


def test_connection_routes_split_read_and_write_permissions(manifest):
    routes = {
        (item['path'], tuple(item['methods'])): item
        for item in manifest.get('api_routes') or []
    }
    path = 'projects/<uuid:project_id>/connections'
    assert routes[(path, ('GET',))]['required_permission'] == 'plugin.training-cvat.connection.read'
    assert routes[(path, ('POST',))]['required_permission'] == 'plugin.training-cvat.connection.write'


def test_project_context_does_not_expose_sidebar_menu_entry(manifest):
    """CVAT 不再在侧边栏单独占一项。

    CVAT 导入入口统一收敛到训练核心「从外部导入数据集」弹窗，训练核心通过宿主
    的插件页面目录按权限加载 CvatImportWizard；CvatConnections 页面路由保留，
    供连接管理与导入步骤的「管理连接」入口跳转。
    """
    components = {
        item['name']: item
        for item in manifest.get('frontend') or []
    }
    assert 'menu_title' not in components['CvatConnections']
    assert 'menu_title' not in components['CvatImportRuns']
    assert components['CvatConnections']['route'] == '/plugins/training-cvat/projects/:projectId/connections'
    assert components['CvatConnections']['entry'] == 'CvatConnectionsRedirect.vue'
    assert components['CvatProjectSettings']['entry'] == 'CvatConnections.vue'
    assert components['CvatProjectSettings']['props']['training_project_settings_group'] == 'cvat-connections'
    assert components['CvatProjectSettings']['required_permission'] == 'plugin.training-cvat.connection.read'
    assert components['CvatImportRuns']['route'] == '/plugins/training-cvat/projects/:projectId/imports'
    assert components['CvatImportWizard']['route'] == '/plugins/training-cvat/projects/:projectId/imports/new'


def test_effective_manifest_authorizes_project_widgets(manifest):
    from src.apps.plugin.permissions import get_manifest_permission_names

    widgets = {
        item['name']: item for item in manifest.get('frontend') or []
        if item.get('type') == 'widget'
    }
    assert set(widgets) == {'CvatProjectSettings', 'CvatDatasetSourceProvider'}
    assert widgets['CvatProjectSettings']['required_permission'] == 'plugin.training-cvat.connection.read'
    assert widgets['CvatDatasetSourceProvider']['required_permission'] == 'plugin.training-cvat.import.read'
    assert widgets['CvatDatasetSourceProvider']['props']['dataset_detail_import_source'] == 'cvat'
    assert all(not widget.get('route') for widget in widgets.values())
    component_types = {item['type'] for item in manifest.get('frontend') or []}
    assert component_types == {'page', 'widget'}
    permissions = set(get_manifest_permission_names(manifest))
    assert {f'frontend.{kind}' for kind in component_types} <= permissions
    assert {perm for perm in permissions if perm.startswith('frontend.')} == {
        'frontend.page', 'frontend.widget',
    }


def test_import_wizard_declares_external_import_source_metadata(manifest):
    """CvatImportWizard 通过通用 external_import_provider 元数据被「从外部导入」弹窗发现。"""
    components = {
        item['name']: item
        for item in manifest.get('frontend') or []
    }
    assert components['CvatImportRuns']['props']['external_import_progress'] == 'cvat'
    assert components['CvatImportRuns']['required_permission'] == 'plugin.training-cvat.import.read'
    props = components['CvatImportWizard']['props']
    assert props['external_import_provider'] == 'cvat'
    assert props['external_import_label'] == 'CVAT'
    assert props['external_import_icon'] == 'mdi-vector-polygon'


def test_plugin_registers_only_training_cvat_worker_names(manifest):
    from backend import TrainingCvat

    plugin = TrainingCvat()
    worker_names = []
    plugin.host_register_worker_handler = lambda task_type, _handler: worker_names.append(task_type)
    plugin.on_load()
    assert worker_names == [
        'training_cvat.export',
        'training_cvat.poll',
        'training_cvat.import',
        'training_cvat.notify',
    ]


def test_contract_documents_are_valid_json_and_domain_scoped():
    api_contract = json.loads(
        (PLUGIN_ROOT / 'contracts' / 'api' / 'training-cvat.schema.json').read_text(encoding='utf-8')
    )
    event_contract = json.loads(
        (PLUGIN_ROOT / 'contracts' / 'events' / 'training-cvat.schema.json').read_text(encoding='utf-8')
    )
    assert all(str(item).startswith('training-cvat.') for item in api_contract['operations'])
    assert all(str(item).startswith('training.cvat.') for item in event_contract['operations'])


def test_contract_validator_reports_no_errors():
    from src.plugin_sdk.tools.devtools import validate_contracts

    report = validate_contracts(PLUGIN_ROOT)
    errors = [
        (issue.code, issue.message, issue.path)
        for issue in report.issues
        if issue.severity == 'error'
    ]
    assert errors == []


def test_plugin_service_declares_training_cvat_identity(manifest):
    from backend import TrainingCvat

    plugin = TrainingCvat()
    assert plugin.plugin_id == 'training-cvat'


def test_manifest_compiles_declared_data_contract(raw_manifest):
    from src.apps.plugin.core.manifest_v2 import normalize_api_v2_data_contract

    contract = normalize_api_v2_data_contract(raw_manifest)
    assert {model.name for model in contract.plugin_models} == {
        'CvatConnection', 'CvatImportRun', 'CvatImportAuditSnapshot',
    }
    assert contract.cache_namespaces[0].name == 'catalog_page'
