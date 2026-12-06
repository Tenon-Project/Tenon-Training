from __future__ import annotations

import json

import training_cvat_test_factories as F
from import_fakes import FakeImportPlugin
from test_import_runs import _command, _connection


def test_import_failure_audit_never_contains_token_or_result_url_query():
    from backend.repositories import CvatDataRepository
    from backend.services.audit_events import emit_import_audit
    from backend.services.import_runs import create_import_run, fail_import_run

    plugin = FakeImportPlugin(member_user_ids=(112,))
    project_id = '00000000-0000-0000-0000-000000000112'
    connection = _connection(plugin, 112, project_id)
    run = create_import_run(F.actor(112), _command(project_id, connection.id), plugin_service=plugin)
    fail_import_run(run.id, code='download_failed', summary='Token abc; https://cvat/export?sig=private')
    row = CvatDataRepository().get_import_run(run.id)
    assert row is not None

    payload = emit_import_audit(plugin, 'training.cvat.import.failed', 112, row)
    encoded = json.dumps({'payload': payload, 'audit': plugin.audits}, ensure_ascii=False)

    assert 'abc' not in encoded
    assert 'sig=private' not in encoded
    assert payload['error_code'] == 'download_failed'
