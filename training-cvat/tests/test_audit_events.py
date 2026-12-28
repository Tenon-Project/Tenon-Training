"""导入事件与审计的字段白名单及脱敏测试。

覆盖事件字段严格受限、契约 schema 禁止敏感字段，以及关闭/忽略保留底层失败信息。
"""

from __future__ import annotations

import json
from pathlib import Path

import training_cvat_test_factories as F
from import_fakes import FakeImportPlugin
from test_import_runs import _command, _connection


def test_import_event_and_audit_use_whitelisted_summary_only():
    """验证导入事件与审计只携带白名单字段，不含令牌与结果地址。"""
    from backend.repositories import CvatDataRepository
    from backend.services.audit_events import emit_import_audit, emit_import_event
    from backend.services.import_runs import create_import_run, fail_import_run

    plugin = FakeImportPlugin(member_user_ids=(111,))
    project_id = '00000000-0000-0000-0000-000000000111'
    connection = _connection(plugin, 111, project_id)
    run = create_import_run(F.actor(111), _command(project_id, connection.id), plugin_service=plugin)
    fail_import_run(run.id, code='download_failed', summary='Token abc https://cvat/export?sig=private')
    row = CvatDataRepository().get_import_run(run.id)
    assert row is not None

    event = emit_import_event(plugin, 'training.cvat.import.failed', row)
    audit = emit_import_audit(plugin, 'training.cvat.import.failed', 111, row)
    encoded = json.dumps({'event': event, 'audit': audit, 'host': plugin.audits}, ensure_ascii=False)

    assert set(event) == {
        'import_run_id', 'project_id', 'connection_id', 'source_kind', 'source_id',
        'template_id', 'dataset_version_id', 'consumption_profile_id', 'status',
        'progress', 'error_code',
    }
    assert event['error_code'] == 'download_failed'
    assert 'abc' not in encoded
    assert 'sig=private' not in encoded
    assert 'token' not in encoded.lower()


def test_event_contract_forbids_sensitive_fields():
    """验证事件契约 schema 关闭额外属性且不声明敏感字段。"""
    contract = json.loads(
        (Path(F.__file__).resolve().parents[1] / 'contracts/events/training-cvat.schema.json').read_text(encoding='utf-8')
    )
    schema = contract['$defs']['import_event']
    assert schema['additionalProperties'] is False
    forbidden = {'token', 'authorization', 'secret_ref', 'result_url', 'error_summary'}
    assert forbidden.isdisjoint(schema['properties'])


def test_close_and_dismiss_audits_preserve_underlying_failure():
    """验证关闭与忽略操作的审计仍保留原始失败状态与原因。"""
    from backend.repositories import CvatDataRepository
    from backend.services.audit_events import emit_import_audit
    from backend.services.import_runs import cancel_import_run, create_import_run, dismiss_import_run, fail_import_run
    plugin = FakeImportPlugin(member_user_ids=(112,))
    project_id = '00000000-0000-0000-0000-000000000112'
    actor = F.actor(112)
    connection = _connection(plugin, 112, project_id)
    run = create_import_run(actor, _command(project_id, connection.id), plugin_service=plugin)
    fail_import_run(run.id, code='download_failed', summary='original failure')
    cancel_import_run(actor, project_id=project_id, import_run_id=run.id, plugin_service=plugin)
    row = CvatDataRepository().get_import_run(run.id)
    closed = emit_import_audit(plugin, 'training.cvat.import.closed', 112, row)
    dismiss_import_run(actor, project_id=project_id, import_run_id=run.id, plugin_service=plugin)
    row = CvatDataRepository().get_import_run(run.id)
    dismissed = emit_import_audit(plugin, 'training.cvat.import.dismissed', 112, row)
    assert closed['status'] == dismissed['status'] == 'failed'
    assert closed['error_code'] == dismissed['error_code'] == 'download_failed'
    assert row.dismissed and row.card_cancelled and row.error_summary == 'original failure'
