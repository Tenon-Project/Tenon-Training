"""流水线运行新增定义快照列的迁移兼容性与幂等性校验。"""

from src.tests.plugin_modules import plugin_paths_for
import ast
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

import pytest
from django.apps import apps
from django.db import connection

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]


def test_adding_snapshot_column_preserves_old_runs_and_marks_definition_unknown():
    """新增快照列后旧运行行完整保留，definition_snapshot 为空且不重复建表。"""
    from src.apps.plugin.core.database import _create_dynamic_model, ensure_model_table, normalize_database_models
    from backend.model_definitions import DATABASE_MODELS

    path = plugin_paths_for(__file__).root / 'backend/plugin_migrations/0056_auto_20261027_213224.py'
    previous = next(ast.literal_eval(node.value) for node in ast.parse(path.read_text()).body
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name)
            and target.id == 'PLUGIN_MODEL_STATE' for target in node.targets))
    old = deepcopy(next(model for model in previous if model['name'] == 'PipelineRun'))
    current = deepcopy(next(model for model in DATABASE_MODELS if model['name'] == 'PipelineRun'))
    owner = 'snapshot_migration_' + uuid4().hex[:8]
    models = []
    for definition, name in ((old, 'BeforeRun'), (current, 'AfterRun')):
        definition.update(name=name, indexes=[])
        models.append(_create_dynamic_model(owner, normalize_database_models([definition])[0]))
    before, after = models
    row_id, pipeline_id, project_id, experiment_id = (uuid4() for _ in range(4))
    try:
        ensure_model_table(before)
        before.objects.create(id=row_id, pipeline_id=pipeline_id, project_id=project_id,
            experiment_id=experiment_id, row_version=7, idempotency_key='retained-run',
            triggered_by_user_id=131, state='running', error_message='existing error')
        ensure_model_table(after)
        migrated = after.objects.get(pk=row_id)
        assert after.objects.count() == 1
        assert migrated.pipeline_id == pipeline_id and migrated.project_id == project_id
        assert migrated.experiment_id == experiment_id
        assert migrated.row_version == 7 and migrated.idempotency_key == 'retained-run'
        assert migrated.state == 'running' and migrated.error_message == 'existing error'
        assert migrated.definition_snapshot is None
        ensure_model_table(after)
        assert after.objects.count() == 1 and after.objects.get(pk=row_id).definition_snapshot is None
    finally:
        if before._meta.db_table in connection.introspection.table_names():
            with connection.schema_editor() as editor:
                editor.delete_model(after)
        apps.all_models.pop(owner, None)
        apps.clear_cache()
