from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from src.apps.core.plugin_services.contracts import PluginInvocationIdentity
from src.apps.plugin.core.manifest_v2 import normalize_api_v2_data_contract
from src.apps.plugin.core.plugin_data import PluginDataGateway
from src.plugin_sdk.data import DataClient

from test_v3_lifecycle import _create_payload
from workspace_test_manifest import load_test_manifest


pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


class _Gateway:
    def __init__(self, *, fail_repository: str = "") -> None:
        manifest = load_test_manifest()
        identity = PluginInvocationIdentity(
            caller_plugin_id="training-workspace",
            final_user_id=7,
            project_ids=(),
            invocation_id=str(uuid4()),
            source="worker",
        )
        self._gateway = PluginDataGateway(
            plugin_id="training-workspace",
            identity=identity,
            grants=normalize_api_v2_data_contract(manifest).plugin_models,
        )
        self._fail_repository = fail_repository

    def call_data(self, repository: str, operation: str, request: object) -> object:
        if repository == self._fail_repository and operation == "create":
            raise RuntimeError("injected repository failure")
        return self._gateway.call(repository, operation, request)


def _counts(workspace_database) -> dict[str, int]:
    names = (
        "Workspace",
        "WorkspaceOperation",
        "WorkspaceImageBinding",
        "WorkspaceGitBinding",
        "WorkspaceReservation",
        "WorkspaceQuotaLock",
    )
    return {
        name: workspace_database[name].objects.count()
        for name in names
    }


def test_v3_lifecycle_real_host_commits_once_and_replays_idempotently(
    workspace_database,
) -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceLifecycleService

    payload = _create_payload(datetime.now(timezone.utc))
    dispatched: list[dict[str, object]] = []
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(DataClient(_Gateway())),
        dispatched.append,
    )

    created = service.create(payload)
    replayed = service.create(payload)

    assert replayed == created
    assert created["workspace"]["id"] != payload["volume_id"]
    assert created["operation"]["id"] != payload["operation_id"]
    assert _counts(workspace_database) == {
        "Workspace": 1,
        "WorkspaceOperation": 1,
        "WorkspaceImageBinding": 1,
        "WorkspaceGitBinding": 1,
        "WorkspaceReservation": 1,
        "WorkspaceQuotaLock": 1,
    }
    assert len(dispatched) == 1


def test_v3_lifecycle_real_host_rolls_back_every_fact_on_mid_transaction_failure(
    workspace_database,
) -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceLifecycleService

    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(
            DataClient(_Gateway(fail_repository="WorkspaceGitBinding"))
        )
    )

    with pytest.raises(RuntimeError, match="injected repository failure"):
        service.create(_create_payload(datetime.now(timezone.utc)))

    assert _counts(workspace_database) == {
        "Workspace": 0,
        "WorkspaceOperation": 0,
        "WorkspaceImageBinding": 0,
        "WorkspaceGitBinding": 0,
        "WorkspaceReservation": 0,
        "WorkspaceQuotaLock": 0,
    }


def _live_stop_setup(workspace_database):
    from src.plugin_sdk.data import CreateRecord, RecordKey
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceLifecycleService

    data = DataClient(_Gateway())
    payload = _create_payload(datetime.now(timezone.utc))
    dispatch = []
    service = WorkspaceLifecycleService(WorkspaceLifecycleRepository(data), dispatch.append)
    created = service.create(payload)
    wid = created['workspace']['id']
    project_id = created['workspace']['project_id']
    provisioned = service.complete_create(operation_id=created['operation']['id'], workspace_id=wid,
        expected_version=created['workspace']['version'], result={'provisioned': True})
    start = service.request_start(workspace_id=wid, project_id=project_id, actor_user_id=7,
        expected_version=provisioned['workspace']['version'], operation_id=str(uuid4()), idempotency_key='real-stop-start')
    starting = service.begin_operation(operation_id=start['operation']['id'], workspace_id=wid,
        expected_version=start['workspace']['version'])
    running = service.complete_start(operation_id=start['operation']['id'], workspace_id=wid,
        expected_version=starting['workspace']['version'], result={'runtime_ready': True})
    binding = data.repository('WorkspaceRuntimeBinding').create(CreateRecord({
        'workspace_id': wid, 'pool_id': running['workspace']['runtime_pool_id'],
        'placement_id': str(uuid4()), 'lease_id': str(uuid4()), 'runtime_operation_id': start['operation']['id'],
        'pool_name': 'isolated', 'pool_target_kind': 'local', 'pool_storage_mode': 'local',
        'placement_version': 1, 'runtime_state': 'active',
    }), idempotency_key='real-stop-binding')
    # Model the actual production request at v8 and the stop ticket at v9.
    workspace_database['Workspace'].objects.filter(pk=wid).update(version=8)
    stopped = service.request_stop(workspace_id=wid, project_id=project_id, actor_user_id=7,
        expected_version=8, operation_id=str(uuid4()), idempotency_key='real-stop-command')
    assert dispatch[-1]['workspace_version'] == 9
    assert stopped['operation']['request_json']['stop_fence']['schema'] == 1
    event = {'workspace_id': wid, 'lease_id': binding.fields['lease_id'], 'placement_version': 1}
    return service, data, stopped, binding, event, dispatch


def _storage_report(event, generation):
    from django.db import close_old_connections
    from backend.repositories.runtime_events import WorkspaceRuntimeEventRepository
    close_old_connections()
    try:
        WorkspaceRuntimeEventRepository(DataClient(_Gateway())).record_volume_usage(event=event,
            logical_bytes=12, physical_bytes=12, inodes=1, generation=generation, measured_at=datetime.now(timezone.utc))
    finally:
        close_old_connections()


def test_real_active_stop_survives_live_storage_report_and_scheduler_retry(workspace_database):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta
    from backend.repositories.maintenance import WorkspaceMaintenanceRepository
    from src.plugin_sdk.data import RecordKey

    service, data, stop, binding, event, dispatch = _live_stop_setup(workspace_database)
    op = stop['operation']['id']; wid = stop['workspace']['id']
    # Different database connection emits authentic storage telemetry after the accepted stop.
    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(_storage_report, event, 1).result(timeout=10)
    assert data.repository('Workspace').get(key=RecordKey(wid)).version == 10
    from backend.repositories.runtime_events import WorkspaceRuntimeEventRepository
    with pytest.raises(ValueError, match='does not accept activity'):
        WorkspaceRuntimeEventRepository(data).record_activity(event=event, occurred_at=datetime.now(timezone.utc), status=None)
    assert data.repository('Workspace').get(key=RecordKey(wid)).version == 10
    tasks = WorkspaceMaintenanceRepository(data).retry_runtime_tasks(now=datetime.now(timezone.utc)+timedelta(minutes=1), limit=10)
    assert len(tasks) == 1 and tasks[0]['workspace_version'] == 9 and tasks[0]['operation_id'] == op
    # The API idempotent dispatch must also retain ticket v9, not telemetry version v10.
    service.request_stop(workspace_id=wid, project_id=stop['workspace']['project_id'], actor_user_id=7,
        expected_version=8, operation_id=op, idempotency_key='real-stop-command')
    assert dispatch[-1]['workspace_version'] == 9
    result = service.begin_operation(operation_id=op, workspace_id=wid, expected_version=9)
    assert result['operation']['state'] == 'running' and result['workspace']['state'] == 'stopping'
    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(_storage_report, event, 2).result(timeout=10)
    replay = service.begin_operation(operation_id=op, workspace_id=wid, expected_version=9)
    assert replay['operation']['attempts'] == result['operation']['attempts']
    assert replay['workspace']['storage_usage_generation'] == 2
    assert replay['workspace']['version'] > 10
    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(_storage_report, event, 3).result(timeout=10)
    # A storage report between runtime proof/facts and completion must not lose the stop.
    completed = service.complete_stop(operation_id=op, workspace_id=wid,
        expected_version=replay['workspace']['version'], result={'runtime_absent': True, 'forced_with_unsaved_risk': False})
    assert completed['workspace']['state'] == 'stopped' and completed['operation']['state'] == 'succeeded'
    assert not completed['operation']['result_json']['forced_with_unsaved_risk']
    assert completed['workspace']['storage_usage_generation'] == 3


@pytest.mark.parametrize('mutation', ('lease', 'state', 'desired', 'owner', 'project', 'config', 'resource', 'newer', 'failed', 'wrong_ticket', 'legacy'))
def test_real_stop_drift_rejects_other_lifecycle_or_resource_facts(workspace_database, mutation):
    from backend.services.lifecycle import WorkspaceConflict
    from src.plugin_sdk.data import CreateRecord, RecordKey, UpdateRecord

    service, data, stop, binding, event, dispatch = _live_stop_setup(workspace_database)
    op = stop['operation']['id']; wid = stop['workspace']['id']
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(_storage_report, event, 1).result(timeout=10)
    if mutation == 'lease':
        data.repository('WorkspaceRuntimeBinding').update(binding.key, UpdateRecord({'lease_id': str(uuid4())}), expected_version=binding.version)
    elif mutation == 'state':
        workspace_database['Workspace'].objects.filter(pk=wid).update(state='running', desired_state='running')
    elif mutation == 'desired':
        workspace_database['Workspace'].objects.filter(pk=wid).update(desired_state='running')
    elif mutation == 'project':
        workspace_database['Workspace'].objects.filter(pk=wid).update(project_id=str(uuid4()))
    elif mutation == 'config':
        current = data.repository('Workspace').get(key=RecordKey(wid))
        data.repository('Workspace').update(current.key, UpdateRecord({'idle_timeout_seconds': current.fields['idle_timeout_seconds'] + 1}), expected_version=current.version)
    elif mutation == 'legacy':
        workspace_database['WorkspaceOperation'].objects.filter(pk=op).update(request_json={'workspace_version': 8})
    elif mutation == 'owner':
        workspace_database['Workspace'].objects.filter(pk=wid).update(owner_user_id=8)
    elif mutation == 'resource':
        workspace_database['WorkspaceReservation'].objects.filter(workspace_id=wid).update(disk_bytes=8192)
    elif mutation == 'newer':
        data.repository('WorkspaceOperation').create(CreateRecord({'workspace_id': wid, 'actor_user_id': 7,
            'kind': 'delete', 'state': 'pending', 'expected_workspace_version': 10}), idempotency_key='newer-conflict')
    elif mutation == 'failed':
        workspace_database['WorkspaceOperation'].objects.filter(pk=op).update(state='failed')
    with pytest.raises(WorkspaceConflict):
        service.begin_operation(operation_id=op, workspace_id=wid, expected_version=10 if mutation == 'wrong_ticket' else 9)
    assert data.repository('WorkspaceOperation').get(key=RecordKey(op)).fields['state'] == ('failed' if mutation == 'failed' else 'pending')


def _runtime_stop_service(data, lifecycle, *, resolve, stop, revoke, cancel):
    from backend.repositories import WorkspaceRuntimeOperationRepository, WorkspaceImageRolloutRepository
    from backend.repositories.runtime_start_cleanup import WorkspaceRuntimeStartCleanupRepository
    from backend.services.image_rollout import WorkspaceImageRolloutService
    from backend.services.runtime_operations import WorkspaceRuntimeOperationService
    from types import SimpleNamespace
    return WorkspaceRuntimeOperationService(WorkspaceRuntimeOperationRepository(data), lifecycle=lifecycle,
        image_rollout=WorkspaceImageRolloutService(WorkspaceImageRolloutRepository(data)),
        list_runtime_pools=lambda actor: [], resolve_runtime_lease=resolve,
        resolve_runtime_absence=lambda wid: {'workspace_id': wid, 'absent': True},
        prepare_runtime=lambda command: {}, start_runtime=lambda command: {}, stop_runtime=stop,
        cancel_runtime_start=cancel, capability_service=SimpleNamespace(revoke_workspace=revoke),
        start_cleanup_repository=WorkspaceRuntimeStartCleanupRepository(data))


@pytest.mark.parametrize('mutation', (None, 'binding', 'placement'))
def test_real_checkpoint_replay_matches_same_old_lease_and_revokes_once(workspace_database, mutation):
    from backend.services.lifecycle import WorkspaceConflict
    from src.plugin_sdk.data import DataQuery, RecordKey, UpdateRecord
    service, data, stop, binding, event, dispatch = _live_stop_setup(workspace_database)
    wid = stop['workspace']['id']; lease_id = event['lease_id']; op = stop['operation']['id']
    active = True
    calls = []; revoked = []
    def resolve(candidate):
        return {'workspace_id': candidate, 'lease_id': lease_id if active else None,
            'placement_version': 1 if active else 0, 'fencing_epoch': 1 if active else 0,
            'active': active, 'expires_at': datetime.now(timezone.utc).isoformat() if active else None}
    def stop_call(command):
        nonlocal active
        calls.append(command)
        if len(calls) == 1:
            active = False
            current = data.repository('WorkspaceRuntimeBinding').list(DataQuery(page_size=1)).records[0]
            if mutation == 'binding':
                # Simulate a different binding row replacing the old one; must not authorize replay.
                workspace_database['WorkspaceRuntimeBinding'].objects.filter(pk=current.key.id).update(placement_id=str(uuid4()))
            data.repository('WorkspaceRuntimeBinding').update(current.key, UpdateRecord({'lease_id': None,
                'runtime_operation_id': None, 'runtime_state': 'released',
                **({'placement_version': 2} if mutation == 'placement' else {})}), expected_version=current.version)
            raise RuntimeError('isolated lost response')
        assert command == calls[0]
        return {'workspace_id': wid, 'placement_id': binding.fields['placement_id'], 'lease_id': lease_id,
            'fencing_epoch': 1, 'placement_version': 1, 'state': 'stopped', 'expires_at': datetime.now(timezone.utc).isoformat(),
            'forced_with_unsaved_risk': False}
    runtime = _runtime_stop_service(data, service, resolve=resolve, stop=stop_call,
        revoke=lambda *args, **kwargs: revoked.append((args, kwargs)),
        cancel=lambda command: pytest.fail('checkpoint must replay the original stop, not cancel a start'))
    task = dispatch[-1]
    with pytest.raises(RuntimeError, match='isolated lost response'):
        runtime.process(task)
    assert not revoked and len(calls) == 1
    if mutation:
        with pytest.raises(WorkspaceConflict, match='resource binding differs'):
            runtime.process(task)
        assert not revoked and len(calls) == 1
        return
    stopped = runtime.process(task)
    assert stopped['workspace']['state'] == 'stopped' and stopped['operation']['state'] == 'succeeded'
    assert runtime.process(task) == stopped
    assert len(calls) == 2 and len(revoked) == 1
    assert revoked[0][1]['lease_id'] == lease_id


def test_real_stop_rejects_new_control_lease_before_dispatch(workspace_database):
    from backend.exceptions import WorkspaceConflictError
    service, data, stop, binding, event, dispatch = _live_stop_setup(workspace_database)
    def resolve(candidate):
        return {'workspace_id': candidate, 'lease_id': str(uuid4()), 'placement_version': 1,
            'fencing_epoch': 1, 'active': True, 'expires_at': datetime.now(timezone.utc).isoformat()}
    runtime = _runtime_stop_service(data, service, resolve=resolve,
        stop=lambda command: pytest.fail('must never stop a new lease'),
        revoke=lambda *args, **kwargs: pytest.fail('must never revoke a new lease'),
        cancel=lambda command: pytest.fail('must never cancel unrelated lease'))
    with pytest.raises(WorkspaceConflictError, match='Runtime lease differs'):
        runtime.process(dispatch[-1])


def test_real_private_editor_same_generation_concurrent_ensure_deduplicates(workspace_database, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Lock
    from django.db import close_old_connections
    from backend.dtos import ActorContext, RuntimePoolPolicy
    from backend.repositories import WorkspaceAccessRepository, WorkspaceLifecycleRepository
    from backend.services.access import WorkspaceAccessService
    from backend.services.editor_repository import EditorRepository
    from backend.services.lifecycle import WorkspaceLifecycleService

    project, pool, template, repository = (str(uuid4()) for _ in range(4))
    now = datetime.now(timezone.utc)
    workspace_database["WorkspaceRuntimeTemplateVersion"].objects.create(
        id=template, name="lineage-template", version=1, repository_version=1,
        image_digest="sha256:" + "a" * 64, extension_digest="", architectures_json=["x86_64"],
        runtime_defaults_json={"inodes_logical_limit": 4096}, config_schema_version=1,
        volume_schema_version=1, attestation_hash="c" * 64,
        signature_ref="resource-release://release-key/code-server",
        sbom_ref="minio-object://workspace-sbom/code-server.json", verified_at=now,
        vulnerability_state="clean", rollout_state="active")
    selected = EditorRepository.parse({
        "project_id": project, "repository_id": repository, "user_id": 7, "membership_version": 1,
        "name": "classifier", "url": "ssh://git@git.example.test/team/classifier.git",
        "web_url": "https://git.example.test/team/classifier", "default_branch": "main",
    }, project_id=project, user_id=7)
    pools = [{"id": pool, "name": "default", "target_kind": "fixed_node", "storage_mode": "node_local",
              "architectures": ["x86_64"], "health": "healthy", "draining": False, "available": True}]
    simultaneous = Barrier(2)
    lock = Lock()
    submitted = []
    original = WorkspaceAccessService.create_workspace

    def concurrent_create(self, actor, **kwargs):
        with lock:
            submitted.append(kwargs["value"]["idempotency_key"])
        simultaneous.wait(timeout=10)
        return original(self, actor, **kwargs)

    monkeypatch.setattr(WorkspaceAccessService, "create_workspace", concurrent_create)

    def ensure():
        close_old_connections()
        try:
            data = DataClient(_Gateway())
            service = WorkspaceAccessService(
                WorkspaceAccessRepository(data),
                lifecycle=WorkspaceLifecycleService(WorkspaceLifecycleRepository(data)),
                resolve_project_role=lambda _actor, _project: "admin",
                resolve_editor_repository=lambda _project, _user, _selected: selected,
                list_runtime_pools=lambda _actor: pools,
                runtime_pool_policy=RuntimePoolPolicy(allowed_target_kinds=frozenset({"fixed_node"}),
                    default_pool_id=pool, allow_project_pool_selection=False),
                require_code_access=lambda _project, _user: 1)
            return service.ensure_private_editor(ActorContext(user_id=7, username="user-7", is_superuser=False),
                project_id=project, repository_id=repository)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(ensure) for _ in range(2)]
        results = [future.result(timeout=20) for future in futures]
    assert len(submitted) == 2 and submitted[0] == submitted[1]
    assert results[0]["workspace"]["id"] == results[1]["workspace"]["id"]
    assert workspace_database["Workspace"].objects.count() == 1
    assert workspace_database["WorkspaceOperation"].objects.filter(kind="create").count() == 1
    assert workspace_database["WorkspaceReservation"].objects.count() == 1
    assert workspace_database["WorkspaceGitBinding"].objects.count() == 1
