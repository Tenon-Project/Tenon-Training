from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost


def environment():
    from backend.model_definitions import DATABASE_MODELS_BY_NAME
    from backend.repositories.managed_repositories import ManagedRepositoryRepository

    host = FakeHost(plugin_id='training-core')
    host.gateway.fixed_time = int(datetime.now(timezone.utc).timestamp())
    for name in ('Project', 'ProjectDeletionIntent', 'ProjectMember', 'ManagedCodeRepositoryOperation', 'CodeRepository', 'JobOutboxEvent', 'TrainingJob', 'Dataset'):
        model = DATABASE_MODELS_BY_NAME[name]
        access = model['access']
        host.declare_model(name, fields={key: value['type'] for key, value in model['fields'].items()},
            operations=tuple(access['operations']), readable_fields=tuple(access['readable_fields']),
            writable_fields=tuple(access['writable_fields']), filters={key: tuple(value) for key, value in access['filters'].items()},
            ordering=tuple(access['ordering']), version_field=access['concurrency']['version_field'], idempotency_field=access['concurrency']['idempotency_field'],
            defaults={key: {} if value['default'] == '{}' else value['default'] for key, value in model['fields'].items() if 'default' in value},
            auto_now_fields=tuple(key for key, value in model['fields'].items() if value.get('auto_now')),
            auto_now_add_fields=tuple(key for key, value in model['fields'].items() if value.get('auto_now_add')))
    project = host.context().data.repository('Project').create(CreateRecord({'name': 'Classifier',
        'owner_user_id': 7, 'budget_source_user_id': 7, 'created_by_id': 7}), idempotency_key='project')
    return host, ManagedRepositoryRepository(host.context().data), project.key.id


def test_managed_operation_keeps_its_explicit_least_privilege_data_grant():
    """显式模型授权不会被空默认覆盖，也不开放删除操作。"""
    from backend.model_definitions import DATABASE_MODELS_BY_NAME
    from src.plugin_sdk.data import RecordKey
    from src.plugin_sdk.errors import PluginPermissionError

    access = DATABASE_MODELS_BY_NAME['ManagedCodeRepositoryOperation']['access']
    assert set(access['operations']) == {'get', 'list', 'create', 'update'}
    assert access['scope'] == {'kind': 'plugin'}
    assert access['concurrency'] == {'version_field': 'version', 'idempotency_field': 'idempotency_key'}
    host, repository, project_id = environment()
    created, _ = repository.request(request(project_id))
    with pytest.raises(PluginPermissionError):
        host.context().data.repository('ManagedCodeRepositoryOperation').delete(RecordKey(created.id), expected_version=created.version)
    assert repository.get(created.id) == created


def request(project_id, **changes):
    from backend.managed_repository_contracts import ManagedRepositoryCreate

    return ManagedRepositoryCreate.parse({'name': changes.pop('name', 'classifier'), 'description': 'Image classification'},
        project_id=project_id, user_id=7, idempotency_key=changes.pop('key', 'repository-create'))


def remote(operation, **changes):
    from backend.managed_repository_contracts import ManagedRepositoryRemote

    return ManagedRepositoryRemote.parse({'project_id': operation.project_id, 'repository_id': operation.repository_id,
        'url': 'ssh://git@git.example.test/team/classifier.git', 'web_url': 'https://git.example.test/team/classifier',
        'default_branch': 'main', **changes})


def test_request_replay_is_same_operation_and_same_audit_fact():
    host, repository, project_id = environment()
    created, is_new = repository.request(request(project_id))
    repeated, replay_new = repository.request(request(project_id))
    assert is_new and not replay_new
    assert repeated == created
    assert created.generation == 1
    assert len(host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows) == 1
    assert len(host.gateway.declared_v3_models['JobOutboxEvent'].rows) == 1
    assert not host.gateway.declared_v3_models['CodeRepository'].rows


def test_unfinished_requests_are_project_scoped_paginated_and_exclude_completed():
    host, repository, project_id = environment()
    other = host.context().data.repository('Project').create(CreateRecord({'name': 'Other',
        'owner_user_id': 7, 'budget_source_user_id': 7, 'created_by_id': 7}), idempotency_key='other-project')
    other_operation, _ = repository.request(request(other.key.id))
    for index in range(21):
        repository.request(request(project_id, name=f'classifier-{index}', key=f'request-{index}'))
    complete, _ = repository.request(request(project_id, name='completed', key='completed'))
    claim = repository.claim(complete.id, generation=1, now=datetime.now(timezone.utc))
    receipt = repository.record_remote(claim, remote(claim))
    repository.complete(receipt, membership_version=1)
    first, total = repository.list(project_id, page=1)
    second, second_total = repository.list(project_id, page=2)
    empty, empty_total = repository.list(project_id, page=3)
    assert total == second_total == empty_total == 21
    assert len(first) == 20 and len(second) == 1 and empty == ()
    assert len({row.id for row in (*first, *second)}) == 21
    assert complete.id not in {row.id for row in (*first, *second)}
    assert other_operation.id not in {row.id for row in (*first, *second)}


@pytest.mark.parametrize('page', [True, 0, -1, '1', 10_001])
def test_operation_list_rejects_untyped_or_unbounded_pages(page):
    from backend.exceptions import ValidationError

    _, repository, project_id = environment()
    with pytest.raises(ValidationError):
        repository.list(project_id, page=page)


def test_concurrent_idempotency_conflict_recovers_already_running_intent(monkeypatch):
    from src.plugin_sdk.errors import PluginConflictError

    host, repository, project_id = environment()
    created, _ = repository.request(request(project_id))
    running = repository.claim(created.id, generation=1, now=datetime.now(timezone.utc))

    def conflicted(_request):
        raise PluginConflictError('concurrent request')

    monkeypatch.setattr(repository, '_request_atomic', conflicted)
    recovered, is_new = repository.request(request(project_id))
    assert recovered == running and not is_new
    assert len(host.gateway.declared_v3_models['JobOutboxEvent'].rows) == 1


def test_idempotency_conflict_and_case_insensitive_native_name_collision_are_rejected():
    from backend.exceptions import Conflict

    _, repository, project_id = environment()
    repository.request(request(project_id))
    with pytest.raises(Conflict) as changed:
        repository.request(request(project_id, name='other'))
    assert changed.value.code == 'training.repository.idempotency_conflict'
    with pytest.raises(Conflict) as duplicate:
        repository.request(request(project_id, name='Classifier', key='second-key'))
    assert duplicate.value.code == 'training.repository.name_conflict'


def test_outbox_failure_rolls_back_creation(monkeypatch):
    host, repository, project_id = environment()
    original = host.gateway.call_data

    def broken(model, operation, payload):
        if model == 'JobOutboxEvent' and operation == 'create':
            raise RuntimeError('audit storage unavailable')
        return original(model, operation, payload)

    monkeypatch.setattr(host.gateway, 'call_data', broken)
    with pytest.raises(RuntimeError, match='audit storage unavailable'):
        repository.request(request(project_id))
    assert not host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows


def test_remote_receipt_and_final_activation_are_atomic_and_keep_pending_unusable(monkeypatch):
    host, repository, project_id = environment()
    created, _ = repository.request(request(project_id))
    claim = repository.claim(created.id, generation=1, now=datetime.now(timezone.utc))
    syncing = repository.record_remote(claim, remote(claim))
    assert syncing.state == 'syncing'
    assert host.gateway.declared_v3_models['CodeRepository'].rows[0]['status'] == 'provisioning'
    assert repository.record_remote(syncing, remote(syncing)) == syncing
    original = host.gateway.call_data

    def broken(model, operation, payload):
        if model == 'ManagedCodeRepositoryOperation' and operation == 'update':
            raise RuntimeError('operation receipt unavailable')
        return original(model, operation, payload)

    monkeypatch.setattr(host.gateway, 'call_data', broken)
    with pytest.raises(RuntimeError):
        repository.complete(syncing, membership_version=1)
    assert host.gateway.declared_v3_models['CodeRepository'].rows[0]['status'] == 'provisioning'
    monkeypatch.setattr(host.gateway, 'call_data', original)
    completed = repository.complete(syncing, membership_version=1)
    assert completed.state == 'completed'
    assert repository.complete(completed, membership_version=1) == completed
    assert host.gateway.declared_v3_models['CodeRepository'].rows[0]['status'] == 'active'
    assert len(host.gateway.declared_v3_models['JobOutboxEvent'].rows) == 3


def test_claim_recovery_and_retry_generation_fence_out_old_workers():
    from backend.exceptions import Conflict

    host, repository, project_id = environment()
    created, _ = repository.request(request(project_id))
    now = datetime.now(timezone.utc)
    first = repository.claim(created.id, generation=1, now=now)
    assert repository.claim(created.id, generation=1, now=now) is None
    host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows[0]['updated_at'] = now - timedelta(minutes=10)
    second = repository.claim(created.id, generation=1, now=now)
    with pytest.raises(Conflict):
        repository.record_remote(first, remote(first))
    failed = repository.fail(second, code='provider_unavailable')
    retry = repository.retry(created.id, user_id=8, expected_version=failed.version)
    assert retry.requested_by_user_id == 7 and retry.execution_user_id == 8 and retry.generation == 2
    assert repository.claim(created.id, generation=1, now=now) is None
    assert repository.claim(created.id, generation=2, now=now) is not None


@pytest.mark.parametrize('payload', [None, [], {}, {'name': 'classifier', 'actor_user_id': 1}, {'name': '../classifier'}, {'name': True}])
def test_request_rejects_expanded_or_invalid_fields(payload):
    from backend.exceptions import ValidationError
    from backend.managed_repository_contracts import ManagedRepositoryCreate

    with pytest.raises(ValidationError):
        ManagedRepositoryCreate.parse(payload, project_id=str(uuid4()), user_id=7, idempotency_key='request')


@pytest.mark.parametrize('changes', [{'project_id': str(uuid4())}, {'repository_id': str(uuid4())}])
def test_remote_receipt_cannot_be_rebound_to_another_resource(changes):
    from backend.exceptions import ValidationError

    host, repository, project_id = environment()
    created, _ = repository.request(request(project_id))
    claim = repository.claim(created.id, generation=1, now=datetime.now(timezone.utc))
    with pytest.raises(ValidationError):
        repository.record_remote(claim, remote(claim, **changes))
    assert not host.gateway.declared_v3_models['CodeRepository'].rows
