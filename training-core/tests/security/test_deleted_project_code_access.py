from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.plugin_sdk.data import CreateRecord, DataQuery
from src.plugin_sdk.testing import FakeHost
from training_core_manifest_utils import declare_fake_guard


@pytest.fixture
def source(monkeypatch):
    from backend.services import _auth, scm_membership

    host = declare_fake_guard(FakeHost(plugin_id='training-core'), "ProjectDeletionIntent")
    host.declare_model('Project', fields={'id': 'uuid', 'owner_user_id': 'int', 'membership_version': 'bigint'},
        operations=('get', 'create'), readable_fields=('id', 'owner_user_id', 'membership_version'),
        writable_fields=('owner_user_id', 'membership_version'), filters={}, ordering=('id',))
    host.declare_model('JobOutboxEvent', fields={'id': 'uuid', 'project_id': 'uuid', 'event_type': 'str', 'payload_json': 'json'},
        operations=('list', 'create'), readable_fields=('id', 'project_id', 'event_type', 'payload_json'),
        writable_fields=('project_id', 'event_type', 'payload_json'), filters={'project_id': ('eq',), 'event_type': ('eq',)}, ordering=('id',))
    data = host.context().data
    monkeypatch.setattr(scm_membership, '_get_plugin', lambda: SimpleNamespace(ctx=SimpleNamespace(data=data)))
    monkeypatch.setattr(_auth, '_current_caller_plugin_id', lambda: 'training-workspace')
    return scm_membership, data


def deletion(data, identity, **changes):
    data.repository('JobOutboxEvent').create(CreateRecord({
        'project_id': identity, 'event_type': 'training.project.deleted',
        'payload_json': {'project_id': identity, 'name': 'Deleted project', 'approval_id': 'approval-1', 'actor_user_id': 7, **changes},
    }), idempotency_key='deleted:' + identity)


def test_durable_deletion_fact_returns_terminal_revocation_without_recreating_any_resource(source):
    module, data = source
    project_id = str(uuid4())
    deletion(data, project_id)
    payload = {'project_id': project_id, 'user_id': 42}
    before = data.repository('JobOutboxEvent').list(DataQuery()).total
    for _ in range(2):
        assert module.scm_membership_snapshot(payload) == {
            **payload, 'desired_role': 'removed', 'membership_version': 2**63 - 1}
        assert module.scm_membership_user_ids({'project_id': project_id}) == {
            'project_id': project_id, 'membership_version': 2**63 - 1, 'user_ids': []}
        assert module.project_code_access(payload)['can_edit'] is False
    assert data.repository('JobOutboxEvent').list(DataQuery()).total == before


def test_unknown_or_foreign_project_does_not_inherit_another_projects_deletion(source):
    from backend.exceptions import NotFound

    module, data = source
    deletion(data, str(uuid4()))
    unknown = str(uuid4())
    with pytest.raises(NotFound):
        module.scm_membership_snapshot({'project_id': unknown, 'user_id': 42})
    with pytest.raises(NotFound):
        module.scm_membership_user_ids({'project_id': unknown})


@pytest.mark.parametrize('changes', [{'project_id': str(uuid4())}, {'actor_user_id': True}, {'actor_user_id': 0}, {'name': None}, {'approval_id': None}, {'unexpected': True}])
def test_malformed_persistent_deletion_evidence_is_rejected(source, changes):
    from backend.exceptions import ValidationError

    module, data = source
    project_id = str(uuid4())
    deletion(data, project_id, **changes)
    with pytest.raises(ValidationError):
        module.scm_membership_snapshot({'project_id': project_id, 'user_id': 42})


def test_deletion_lookup_keeps_trusted_caller_and_project_scope_checks(source, monkeypatch):
    from backend.exceptions import CrossPluginAuthzError, IDORError
    from backend.services import _auth

    module, data = source
    project_id = str(uuid4())
    deletion(data, project_id)
    monkeypatch.setattr(module, 'get_invocation_project_ids', lambda: (str(uuid4()),))
    with pytest.raises(IDORError):
        module.scm_membership_snapshot({'project_id': project_id, 'user_id': 42})
    monkeypatch.setattr(module, 'get_invocation_project_ids', lambda: ())
    monkeypatch.setattr(_auth, '_current_caller_plugin_id', lambda: 'another-plugin')
    with pytest.raises(CrossPluginAuthzError):
        module.scm_membership_snapshot({'project_id': project_id, 'user_id': 42})


def test_active_membership_cannot_use_the_reserved_terminal_version(source):
    from backend.exceptions import ValidationError
    from backend.repositories.project_management import ProjectManagementRepository

    module, data = source
    row = data.repository('Project').create(CreateRecord({'owner_user_id': 7, 'membership_version': 2**63 - 1}), idempotency_key='invalid-project')
    with pytest.raises(ValidationError):
        module.project_code_access({'project_id': str(row.key.id), 'user_id': 7})
    last = data.repository('Project').create(CreateRecord({'owner_user_id': 7, 'membership_version': 2**63 - 2}), idempotency_key='last-project')
    with data.transaction() as transaction:
        with pytest.raises(ValueError):
            ProjectManagementRepository._advance_membership_version(transaction, str(last.key.id))
