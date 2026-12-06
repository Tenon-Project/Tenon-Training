from __future__ import annotations

from src.plugin_sdk.hooks import audit_action, frontend_component, route


@route(path='projects/<uuid:project_id>/connections', methods=['GET'], required_permission='plugin.training-cvat.connection.read')
def _r_connections_get(request, *args, **kwargs):
    from .api.connections import list_connections
    return list_connections(request, *args, **kwargs)


@route(path='projects/<uuid:project_id>/connections', methods=['POST'], required_permission='plugin.training-cvat.connection.write')
def _r_connections_post(request, *args, **kwargs):
    from .api.connections import create_connection
    return create_connection(request, *args, **kwargs)


@route(path='projects/<uuid:project_id>/connections/<uuid:connection_id>/test', methods=['POST'], required_permission='plugin.training-cvat.connection.write')
def _r_connection_test(request, *args, **kwargs):
    from .api.connections import test_connection
    return test_connection(request, *args, **kwargs)


@route(path='projects/<uuid:project_id>/connections/<uuid:connection_id>/rotate-token', methods=['POST'], required_permission='plugin.training-cvat.connection.admin')
def _r_connection_rotate(request, *args, **kwargs):
    from .api.connections import rotate_token
    return rotate_token(request, *args, **kwargs)


@route(path='projects/<uuid:project_id>/connections/<uuid:connection_id>/delete', methods=['POST'], required_permission='plugin.training-cvat.connection.admin')
def _r_connection_delete(request, *args, **kwargs):
    from .api.connections import delete_connection
    return delete_connection(request, *args, **kwargs)


@route(path='projects/<uuid:project_id>/connections/<uuid:connection_id>/projects', methods=['GET'], required_permission='plugin.training-cvat.connection.read')
def _r_catalog_projects(request, *args, **kwargs):
    from .api.catalog import list_projects
    return list_projects(request, *args, **kwargs)


@route(path='projects/<uuid:project_id>/connections/<uuid:connection_id>/projects/<int:cvat_project_id>/tasks', methods=['GET'], required_permission='plugin.training-cvat.connection.read')
def _r_catalog_tasks(request, *args, **kwargs):
    from .api.catalog import list_project_tasks
    return list_project_tasks(request, *args, **kwargs)


@route(path='projects/<uuid:project_id>/cvat-imports', methods=['GET'], required_permission='plugin.training-cvat.import.read')
def _r_import_list(request, *args, **kwargs):
    from .api.import_runs import list_imports
    return list_imports(request, *args, **kwargs)


@route(path='projects/<uuid:project_id>/cvat-imports', methods=['POST'], required_permission='plugin.training-cvat.import.write')
def _r_import_create(request, *args, **kwargs):
    from .api.import_runs import create_import
    return create_import(request, *args, **kwargs)


@route(path='projects/<uuid:project_id>/cvat-imports/<uuid:import_run_id>', methods=['GET'], required_permission='plugin.training-cvat.import.read')
def _r_import_detail(request, *args, **kwargs):
    from .api.import_runs import get_import
    return get_import(request, *args, **kwargs)


@route(path='projects/<uuid:project_id>/cvat-imports/<uuid:import_run_id>/cancel', methods=['POST'], required_permission='plugin.training-cvat.import.cancel')
def _r_import_cancel(request, *args, **kwargs):
    from .api.import_runs import cancel_import
    return cancel_import(request, *args, **kwargs)


@route(path='projects/<uuid:project_id>/cvat-imports/<uuid:import_run_id>/retry', methods=['POST'], required_permission='plugin.training-cvat.import.write')
def _r_import_retry(request, *args, **kwargs):
    from .api.import_runs import retry_import
    return retry_import(request, *args, **kwargs)


@audit_action('training.cvat.connection.created', module='TrainingCvat')
def _audit_connection_created():
    return None


@audit_action('training.cvat.connection.rotated', module='TrainingCvat')
def _audit_connection_rotated():
    return None


@audit_action('training.cvat.connection.deleted', module='TrainingCvat')
def _audit_connection_deleted():
    return None


@audit_action('training.cvat.connection.tested', module='TrainingCvat')
def _audit_connection_tested():
    return None


@audit_action('training.cvat.import.started', module='TrainingCvat')
def _audit_import_started():
    return None


@audit_action('training.cvat.import.retried', module='TrainingCvat')
def _audit_import_retried():
    return None


@audit_action('training.cvat.import.cancelled', module='TrainingCvat')
def _audit_import_cancelled():
    return None


@audit_action('training.cvat.import.failed', module='TrainingCvat')
def _audit_import_failed():
    return None


@audit_action('training.cvat.import.completed', module='TrainingCvat')
def _audit_import_completed():
    return None


@frontend_component(component_type='page', name='CvatConnections', entry='CvatConnections.vue', route='/plugins/training-cvat/projects/:projectId/connections', menu_title='CVAT 数据源', menu_title_key='training_cvat.menu.connections', menu_icon='mdi-vector-polygon', menu_order=76, required_permission='plugin.training-cvat.connection.read', frontend_dependencies=['vue-router'], menu_section='training', menu_parent='training-core', menu_parent_title='训练管理', menu_parent_title_key='navigation.training.operations', menu_parent_icon='mdi-rocket-launch', menu_parent_order=70)
def _fe_cvat_connections():
    return None


@frontend_component(component_type='page', name='CvatImportWizard', entry='CvatImportWizard.vue', route='/plugins/training-cvat/projects/:projectId/imports/new', title='导入 CVAT 数据集', icon='mdi-database-import', required_permission='plugin.training-cvat.import.write', frontend_dependencies=['vue-router'])
def _fe_cvat_import_wizard():
    return None


@frontend_component(component_type='page', name='CvatImportRuns', entry='CvatImportRuns.vue', route='/plugins/training-cvat/projects/:projectId/imports', title='CVAT 导入记录', icon='mdi-history', required_permission='plugin.training-cvat.import.read', frontend_dependencies=['vue-router'])
def _fe_cvat_import_runs():
    return None


@frontend_component(component_type='page', name='CvatImportDetail', entry='CvatImportDetail.vue', route='/plugins/training-cvat/projects/:projectId/imports/:importRunId', title='CVAT 导入详情', icon='mdi-file-tree', required_permission='plugin.training-cvat.import.read', frontend_dependencies=['vue-router'])
def _fe_cvat_import_detail():
    return None
