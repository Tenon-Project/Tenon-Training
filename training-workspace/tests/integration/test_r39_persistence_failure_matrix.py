from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.test import RequestFactory

from src.apps.core.plugin_services.contracts import PluginInvocationIdentity
from src.apps.plugin.core.manifest_v2 import normalize_api_v2_data_contract
from src.apps.plugin.core.plugin_data import PluginDataGateway
from src.plugin_sdk.data import CreateRecord, DataClient
from src.plugin_sdk.errors import PluginUnavailableError
from workspace_test_manifest import load_test_manifest


pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


NOW = datetime(2026, 7, 20, 8, tzinfo=timezone.utc)


@dataclass
class _FailureRule:
    repository: str
    operation: str
    skip: int
    remaining: int


class _Gateway:
    def __init__(self, plugin_id: str, *, database_models=None) -> None:
        if database_models is None:
            manifest = load_test_manifest(plugin_id)
        else:
            manifest = {"api_version": 2, "database_models": database_models}
        identity = PluginInvocationIdentity(
            caller_plugin_id=plugin_id,
            final_user_id=7,
            project_ids=(),
            invocation_id=str(uuid4()),
            source="worker",
        )
        self._gateway = PluginDataGateway(
            plugin_id=plugin_id,
            identity=identity,
            grants=normalize_api_v2_data_contract(manifest).plugin_models,
        )
        self._rules: list[_FailureRule] = []
        self.calls: list[tuple[str, str]] = []

    def fail_on(
        self,
        repository: str,
        operation: str,
        *,
        occurrence: int = 1,
        times: int = 1,
    ) -> None:
        self._rules.append(
            _FailureRule(
                repository=repository,
                operation=operation,
                skip=occurrence - 1,
                remaining=times,
            )
        )

    def call_data(self, repository: str, operation: str, request: object) -> object:
        self.calls.append((repository, operation))
        for rule in self._rules:
            if (
                rule.repository == repository
                and rule.operation == operation
                and rule.remaining > 0
            ):
                if rule.skip > 0:
                    rule.skip -= 1
                    break
                rule.remaining -= 1
                raise PluginUnavailableError(
                    f"injected {repository}.{operation} persistence outage"
                )
        return self._gateway.call(repository, operation, request)


class _IdempotentDispatcher:
    def __init__(self) -> None:
        self.failures_remaining = 0
        self.attempts = 0
        self.accepted: dict[str, dict[str, object]] = {}

    def __call__(self, payload: dict[str, object]) -> None:
        self.attempts += 1
        if self.failures_remaining:
            self.failures_remaining -= 1
            raise PluginUnavailableError("operation queue is unavailable")
        self.accepted.setdefault(str(payload["operation_id"]), dict(payload))


class _AuditRecorder:
    def __init__(self) -> None:
        self.records: list[tuple[object, ...]] = []

    def write_audit(self, *args) -> None:
        self.records.append(args)


def _json_value(value: object) -> object:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    return value


class _StorageBridge:
    def __init__(self, repository, module) -> None:
        self.repository = repository
        self.module = module

    def _identity(self, payload):
        return self.module.StorageIdentity(
            owner_plugin_id=str(payload["owner_plugin_id"]),
            project_id=str(payload["project_id"]),
            user_id=int(payload["user_id"]),
            workspace_id=str(payload["workspace_id"]),
            resource_kind=str(payload["resource_kind"]),
        )

    def reserve(self, _actor, payload):
        return _json_value(
            self.repository.reserve(
                self._identity(payload),
                self.module.StorageAmount(
                    logical_bytes=int(payload["logical_bytes"]),
                    inodes=int(payload["inodes"]),
                ),
                idempotency_key=str(payload["idempotency_key"]),
            )
        )

    def commit(self, _actor, payload):
        return _json_value(
            self.repository.commit(
                self._identity(payload),
                str(payload["reservation_id"]),
                self.module.StorageAmount(
                    logical_bytes=int(payload["logical_bytes"]),
                    inodes=int(payload["inodes"]),
                ),
                idempotency_key=str(payload["idempotency_key"]),
            )
        )

    def release(self, _actor, payload):
        return _json_value(
            self.repository.release(
                self._identity(payload),
                str(payload["reservation_id"]),
                idempotency_key=str(payload["idempotency_key"]),
            )
        )

    def summary(self, _actor, payload):
        return _json_value(self.repository.summary(self._identity(payload)))

    def publish(self, _actor, payload):
        measured_at = payload.get("measured_at")
        if type(measured_at) is not str:
            raise AssertionError("usage measured_at must be RFC3339")
        return _json_value(
            self.repository.publish(
                self._identity(payload),
                self.module.UsageMeasurement(
                    generation=int(payload["generation"]),
                    logical_bytes=int(payload["logical_bytes"]),
                    physical_bytes=int(payload["physical_bytes"]),
                    inodes=int(payload["inodes"]),
                    accounting_complete=bool(payload["accounting_complete"]),
                    measured_at=datetime.fromisoformat(
                        measured_at.replace("Z", "+00:00")
                    ),
                    allocation_id=str(payload["allocation_id"]),
                ),
                idempotency_key=str(payload["idempotency_key"]),
            )
        )


def _request(data: dict[str, object], *, user_id: int = 7):
    request = RequestFactory().post(
        "/training-workspace",
        data=json.dumps(data),
        content_type="application/json",
    )
    request.data = data
    request.context = SimpleNamespace(principal=None)
    request.jwt_payload = SimpleNamespace(
        user_id=user_id,
        username=f"user-{user_id}",
        is_superuser=False,
    )
    return request


def _response(response) -> dict[str, object]:
    return json.loads(response.content)


def _seed_core(core_data: DataClient) -> str:
    core_data.repository("UserResourcePool").create(
        CreateRecord(
            {
                "user_id": 7,
                "total_gpu_hours_per_month": "10",
                "cpu_cores_limit": 4,
                "cpu_model": "x86",
                "memory_gb_limit": "8",
                "storage_gb_limit": "1",
                "runner_kind_limit": "docker",
                "used_this_cycle": "0",
                "reserved_this_cycle": "0",
            }
        ),
        idempotency_key="r39-core-pool",
    )
    project = core_data.repository("Project").create(
        CreateRecord(
            {
                "name": "R39 persistence matrix",
                "slug": "r39-persistence-matrix",
                "description": "",
                "owner_user_id": 7,
                "group_id": None,
                "budget_source_user_id": 7,
                "pool_total_gpu_hours": "10",
                "pool_used_gpu_hours": "0",
                "pool_reserved_gpu_hours": "0",
                "agent_auto_approve_threshold_gpu_hours": None,
                "archived": False,
                "over_committed": False,
                "default_image": "",
                "created_by_id": 7,
            }
        ),
        idempotency_key="r39-core-project",
    )
    return str(project.key.id)


def _build_stack(core_training_runtime, workspace_database):
    from backend.repositories import (
        WorkspaceAccessRepository,
        WorkspaceLifecycleRepository,
        WorkspaceStorageAccountingRepository,
    )
    from backend.services.access import WorkspaceAccessService
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.storage_accounting import WorkspaceStorageAccountingService

    core_gateway = _Gateway(
        "training-core",
        database_models=core_training_runtime.model_definitions.DATABASE_MODELS,
    )
    core_data = DataClient(core_gateway)
    project_id = _seed_core(core_data)
    core_repository = core_training_runtime.storage_accounting.StorageAccountingRepository(
        core_data,
        now=lambda: NOW,
    )
    bridge = _StorageBridge(
        core_repository,
        core_training_runtime.storage_accounting,
    )
    workspace_gateway = _Gateway("training-workspace")
    workspace_data = DataClient(workspace_gateway)
    accounting = WorkspaceStorageAccountingService(
        WorkspaceStorageAccountingRepository(workspace_data),
        reserve=bridge.reserve,
        commit=bridge.commit,
        release=bridge.release,
        publish=bridge.publish,
        summary=bridge.summary,
        clock=lambda: NOW,
    )
    dispatcher = _IdempotentDispatcher()
    pool_id = str(uuid4())
    lifecycle = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(workspace_data),
        dispatcher,
        clock=lambda: NOW,
        storage_accounting=accounting,
    )
    access = WorkspaceAccessService(
        WorkspaceAccessRepository(workspace_data),
        lifecycle=lifecycle,
        resolve_project_role=lambda _actor, _project_id: "admin",
        list_runtime_pools=lambda _actor: [
            {
                "id": pool_id,
                "name": "r39-runtime",
                "target_kind": "panel_local",
                "storage_mode": "node_local",
                "architectures": ["x86_64"],
                "health": "healthy",
                "draining": False,
                "available": True,
            }
        ],
        clock=lambda: NOW,
        storage_accounting=accounting,
        require_code_access=lambda _project, _user: 1,
    )
    return SimpleNamespace(
        access=access,
        accounting=accounting,
        bridge=bridge,
        core_gateway=core_gateway,
        core_models=core_training_runtime.models,
        dispatcher=dispatcher,
        pool_id=pool_id,
        project_id=project_id,
        workspace_data=workspace_data,
        workspace_database=workspace_database,
        workspace_gateway=workspace_gateway,
    )


def _seed_template(stack) -> str:
    template_id = str(uuid4())
    stack.workspace_database["WorkspaceRuntimeTemplateVersion"].objects.create(
        id=template_id,
        name="r39-code-server",
        version=1,
        image_digest="sha256:" + "a" * 64,
        extension_digest="sha256:" + "b" * 64,
        architectures_json=["x86_64"],
        runtime_defaults_json={"inodes_logical_limit": 4096},
        config_schema_version=1,
        volume_schema_version=1,
        signature_ref="resource-release://r39/code-server",
        sbom_ref="minio-object://workspace-sbom/r39.json",
        release_key_id="r39-release-key",
        attestation_hash="c" * 64,
        verified_at=NOW,
        vulnerability_state="clean",
        rollout_state="active",
        published_at=NOW,
        idempotency_key="r39-template",
    )
    return template_id


def _create_body(stack) -> dict[str, object]:
    return {
        "name": "r39-workspace",
        "runtime_pool_id": stack.pool_id,
        "repository_name": "r39-workspace",
        "idempotency_key": "r39-create-idempotency",
    }


def _seed_stopped_workspace(stack) -> tuple[str, str, str]:
    actor = {"user_id": 7, "username": "user-7", "is_superuser": False}
    workspace_id = str(uuid4())
    reservation = stack.accounting.reserve(
        actor=actor,
        project_id=stack.project_id,
        user_id=7,
        workspace_id=workspace_id,
        logical_bytes=4096,
        inodes=100,
        idempotency_key="r39-seed-accounting",
    )
    allocation_id = stack.accounting.commit(
        actor=actor,
        project_id=stack.project_id,
        user_id=7,
        workspace_id=workspace_id,
        reservation_id=reservation.reservation_id,
        logical_bytes=4096,
        inodes=100,
        idempotency_key="r39-seed-accounting",
    )
    stack.workspace_database["Workspace"].objects.create(
        id=workspace_id,
        project_id=stack.project_id,
        owner_user_id=7,
        name="r39-existing",
        state="stopped",
        desired_state="stopped",
        runtime_pool_id=stack.pool_id,
        runtime_template_version_id=str(uuid4()),
        resource_class="cpu-small",
        volume_ref=f"workspace-volume://{workspace_id}",
        storage_logical_bytes=0,
        storage_physical_bytes=0,
        storage_inodes=0,
        storage_usage_generation=0,
        storage_measured_at=None,
        storage_status="unknown",
        storage_over_limit_since=None,
        stopped_at=NOW,
        last_started_at=NOW,
        idempotency_key="r39-existing-workspace",
    )
    stack.workspace_database["WorkspaceReservation"].objects.create(
        id=uuid4(),
        workspace_id=workspace_id,
        pool_id=stack.pool_id,
        operation_id=uuid4(),
        state="reserved",
        cpu_millicores=1000,
        memory_bytes=1024,
        disk_bytes=4096,
        disk_inodes=100,
        storage_reservation_id=reservation.reservation_id,
        storage_allocation_id=allocation_id,
        expires_at=NOW,
        released_at=None,
        idempotency_key="r39-existing-reservation",
    )
    stack.workspace_database["WorkspaceGitBinding"].objects.create(
        id=uuid4(), workspace_id=workspace_id, project_id=stack.project_id,
        code_repository_id=uuid4(), repository_version=1, state="active",
        interactive_grant_id=uuid4(), snapshot_grant_id=uuid4(),
        deploy_key_state="verified", ssh_clone_url="ssh://git@example.test/project/repository.git",
        default_branch="main", interactive_private_key_secret_ref=f"workspace-git/{workspace_id}-interactive",
        ssh_known_hosts_secret_ref=f"workspace-git/{workspace_id}-known-hosts",
        idempotency_key="r39-existing-git-binding",
    )
    return workspace_id, reservation.reservation_id, allocation_id


def _active_allocations(stack):
    return stack.core_models["StorageAllocation"].objects.filter(state="active")


def _active_storage_reservations(stack):
    return stack.core_models["StorageReservation"].objects.filter(state="active")


def _publish_canonical_usage(stack, workspace_id: str, allocation_id: str) -> None:
    from backend.repositories import (
        WorkspaceRuntimeEventRepository,
        WorkspaceStorageAccountingRepository,
    )
    from backend.services.storage_accounting import (
        WorkspaceStorageAccountingOutboxService,
    )

    lease_id = str(uuid4())
    placement_id = str(uuid4())
    stack.workspace_database["WorkspaceRuntimeBinding"].objects.create(
        id=uuid4(),
        workspace_id=workspace_id,
        pool_id=stack.pool_id,
        placement_id=placement_id,
        lease_id=lease_id,
        runtime_operation_id=uuid4(),
        pool_name="r39-runtime",
        pool_target_kind="panel_local",
        pool_storage_mode="node_local",
        placement_version=3,
        runtime_state="active",
        sync_version=1,
        synced_at=NOW,
        idempotency_key=f"r39-runtime-binding:{workspace_id}",
    )
    event = {
        "workspace_id": workspace_id,
        "lease_id": lease_id,
        "placement_version": 3,
    }
    events = WorkspaceRuntimeEventRepository(stack.workspace_data)

    first = events.record_volume_usage(
        event=event,
        logical_bytes=100,
        physical_bytes=120,
        inodes=2,
        generation=1,
        measured_at=NOW,
    )
    replayed = events.record_volume_usage(
        event=event,
        logical_bytes=100,
        physical_bytes=120,
        inodes=2,
        generation=1,
        measured_at=NOW,
    )

    assert first["replayed"] is False
    assert replayed["replayed"] is True
    outbox = stack.workspace_database["WorkspaceStorageAccountingOutbox"].objects.get()
    assert str(outbox.workspace_id) == workspace_id
    assert outbox.payload_json["workspace_id"] == workspace_id
    assert outbox.payload_json["allocation_id"] == allocation_id
    worker = WorkspaceStorageAccountingOutboxService(
        WorkspaceStorageAccountingRepository(stack.workspace_data),
        stack.accounting,
        clock=lambda: NOW,
    )
    assert worker.run(maximum=2) == {"delivered": 1, "failed": 0}
    outbox.refresh_from_db()
    assert outbox.state == "delivered"
    assert outbox.attempts == 1
    current = stack.core_models["StorageUsageCurrent"].objects.get(
        workspace_id=workspace_id,
        resource_kind="workspace_volume",
    )
    assert str(current.workspace_id) == workspace_id
    assert str(current.allocation_id) == allocation_id
    assert current.generation == 1


def _patch_api(monkeypatch, stack, audit):
    from backend.api import _helpers as H

    monkeypatch.setattr(H, "access_service", lambda: stack.access)
    monkeypatch.setattr(H, "plugin_service", lambda: audit)


@pytest.mark.parametrize(
    "phase", ("reserve", "bind", "commit", "finalize")
)
def test_r39_create_persistence_failure_is_terminal_and_releases(
    monkeypatch,
    core_training_runtime,
    workspace_database,
    phase,
) -> None:
    """创建阶段存储持久化失败必须终态失败并释放中心预留,不留 provisioning 残留。"""
    from backend.api.workspaces import create_workspace

    stack = _build_stack(core_training_runtime, workspace_database)
    _seed_template(stack)
    audit = _AuditRecorder()
    _patch_api(monkeypatch, stack, audit)
    if phase == "reserve":
        stack.core_gateway.fail_on("StorageUsageLedger", "create")
    elif phase == "bind":
        stack.workspace_gateway.fail_on("WorkspaceReservation", "update")
    elif phase == "commit":
        stack.core_gateway.fail_on("StorageAllocation", "create")
    else:
        stack.workspace_gateway.fail_on("WorkspaceOperation", "update")
    body = _create_body(stack)

    failed = create_workspace(_request(body), stack.project_id)

    assert failed.status_code == 503
    assert _response(failed)["code"] == "training_workspace.dependency_unavailable"
    assert workspace_database["Workspace"].objects.count() == 1
    assert workspace_database["WorkspaceOperation"].objects.count() == 1
    assert workspace_database["WorkspaceRuntimeBinding"].objects.count() == 0
    assert len(stack.dispatcher.accepted) == 0
    assert audit.records == []
    workspace = workspace_database["Workspace"].objects.get()
    operation = workspace_database["WorkspaceOperation"].objects.get()
    local_reservation = workspace_database["WorkspaceReservation"].objects.get()
    workspace_id = str(workspace.pk)
    assert workspace.state == "failed"
    assert workspace.desired_state == "deleted"
    assert operation.state == "failed"
    assert operation.error_code == "storage_accounting_failed"
    assert str(operation.workspace_id) == workspace_id
    assert str(local_reservation.workspace_id) == workspace_id
    central_reservations = list(
        _active_storage_reservations(stack)
    )
    assert len(central_reservations) == (
        1 if phase in {"bind", "commit"} else 0
    )
    assert _active_allocations(stack).count() == (
        1 if phase == "finalize" else 0
    )
    if phase in {"reserve", "bind"}:
        assert local_reservation.storage_reservation_id is None
        assert local_reservation.storage_allocation_id is None
    else:
        assert local_reservation.storage_reservation_id is not None
        assert local_reservation.storage_allocation_id is None
    if phase == "reserve":
        # 中心预留从未创建,无需释放
        assert (
            workspace_database["WorkspaceStorageAccountingOutbox"].objects.count()
            == 0
        )
    else:
        # 中心预留已创建,失败即写入幂等释放 outbox(即使 local 绑定未完成)
        release = (
            workspace_database["WorkspaceStorageAccountingOutbox"].objects.get()
        )
        assert release.event_kind == "reservation_release"
        assert release.state == "pending"
        expected_reservation_id = (
            str(central_reservations[0].id)
            if central_reservations
            else str(local_reservation.storage_reservation_id)
        )
        assert (
            release.payload_json["reservation_id"]
            == expected_reservation_id
        )
        assert str(release.workspace_id) == workspace_id

    # 同幂等键重试不再恢复(已终态失败),返回 409 且不产生新资源
    replayed = create_workspace(_request(body), stack.project_id)
    assert replayed.status_code == 409
    assert workspace_database["Workspace"].objects.count() == 1
    assert workspace_database["WorkspaceOperation"].objects.count() == 1
    assert workspace_database["WorkspaceRuntimeBinding"].objects.count() == 0
    assert len(stack.dispatcher.accepted) == 0
    assert audit.records == []
    assert len(_active_storage_reservations(stack)) == len(central_reservations)


def test_r39_create_dispatch_failure_recovers_without_duplicate_allocation(
    monkeypatch,
    core_training_runtime,
    workspace_database,
) -> None:
    """创建成功后仅派发失败时,Workspace 保持 provisioning 可恢复,不重复分配。"""
    from backend.api.workspaces import create_workspace

    stack = _build_stack(core_training_runtime, workspace_database)
    _seed_template(stack)
    audit = _AuditRecorder()
    _patch_api(monkeypatch, stack, audit)
    stack.dispatcher.failures_remaining = 1
    body = _create_body(stack)

    failed = create_workspace(_request(body), stack.project_id)

    assert failed.status_code == 503
    assert _response(failed)["code"] == "training_workspace.dependency_unavailable"
    assert workspace_database["Workspace"].objects.count() == 1
    assert workspace_database["WorkspaceOperation"].objects.count() == 1
    assert workspace_database["WorkspaceRuntimeBinding"].objects.count() == 0
    assert len(stack.dispatcher.accepted) == 0
    assert audit.records == []
    workspace = workspace_database["Workspace"].objects.get()
    operation = workspace_database["WorkspaceOperation"].objects.get()
    local_reservation = workspace_database["WorkspaceReservation"].objects.get()
    workspace_id = str(workspace.pk)
    assert workspace.state == "provisioning"
    assert operation.state == "pending"
    assert _active_storage_reservations(stack).count() == 0
    assert _active_allocations(stack).count() == 1
    assert local_reservation.storage_reservation_id is not None
    assert local_reservation.storage_allocation_id is not None

    recovered = create_workspace(_request(body), stack.project_id)
    replayed = create_workspace(_request(body), stack.project_id)

    assert recovered.status_code == 201, _response(recovered)
    assert replayed.status_code == 201
    workspace_id = str(workspace_database["Workspace"].objects.get().pk)
    local_reservation = workspace_database["WorkspaceReservation"].objects.get()
    active = list(_active_allocations(stack))
    assert len(active) == 1
    assert active[0].logical_bytes == 0 and active[0].inodes == 0
    assert str(active[0].workspace_id) == workspace_id
    assert str(active[0].id) == str(local_reservation.storage_allocation_id)
    assert str(active[0].reservation_id) == str(
        local_reservation.storage_reservation_id
    )
    assert workspace_database["Workspace"].objects.count() == 1
    assert workspace_database["WorkspaceOperation"].objects.count() == 1
    assert workspace_database["WorkspaceReservation"].objects.count() == 1
    assert workspace_database["WorkspaceRuntimeBinding"].objects.count() == 0
    assert len(stack.dispatcher.accepted) == 1
    assert audit.records == []
    assert _active_storage_reservations(stack).count() == 0
    central_reservations = list(stack.core_models["StorageReservation"].objects.all())
    assert len(central_reservations) == 1
    assert str(central_reservations[0].workspace_id) == workspace_id
    assert central_reservations[0].state == "committed"

    conflicting = {**body, "name": "different-workspace"}
    conflict = create_workspace(_request(conflicting), stack.project_id)
    assert conflict.status_code == 409
    assert len(_active_allocations(stack)) == 1
    assert len(stack.dispatcher.accepted) == 1
    _publish_canonical_usage(stack, workspace_id, str(active[0].id))


@pytest.mark.parametrize(
    "phase", ("quota_summary", "workspace_transaction", "dispatch")
)
def test_r39_start_fails_closed_and_retries_without_runtime_or_lease(
    monkeypatch,
    core_training_runtime,
    workspace_database,
    phase,
) -> None:
    from backend.api.workspaces import start_workspace

    stack = _build_stack(core_training_runtime, workspace_database)
    workspace_id, _reservation_id, allocation_id = _seed_stopped_workspace(stack)
    audit = _AuditRecorder()
    _patch_api(monkeypatch, stack, audit)
    if phase == "quota_summary":
        stack.core_gateway.fail_on("StorageQuotaScope", "list")
    elif phase == "workspace_transaction":
        stack.workspace_gateway.fail_on("WorkspaceOperation", "create")
    else:
        stack.dispatcher.failures_remaining = 1
    body = {
        "expected_version": 1,
        "operation_id": str(uuid4()),
        "idempotency_key": "r39-start-idempotency",
    }

    failed = start_workspace(
        _request(body),
        stack.project_id,
        workspace_id,
    )

    workspace = workspace_database["Workspace"].objects.get(pk=workspace_id)
    assert failed.status_code == 503
    assert workspace.state == ("queued" if phase == "dispatch" else "stopped")
    assert workspace_database["WorkspaceOperation"].objects.count() == (
        1 if phase == "dispatch" else 0
    )
    assert workspace_database["WorkspaceRuntimeBinding"].objects.count() == 0
    assert len(stack.dispatcher.accepted) == 0
    assert [str(row.id) for row in _active_allocations(stack)] == [allocation_id]
    assert audit.records == []

    recovered = start_workspace(
        _request(body),
        stack.project_id,
        workspace_id,
    )
    replayed = start_workspace(
        _request(body),
        stack.project_id,
        workspace_id,
    )

    assert recovered.status_code == 202
    assert replayed.status_code == 202
    assert workspace_database["WorkspaceOperation"].objects.count() == 1
    assert workspace_database["WorkspaceRuntimeBinding"].objects.count() == 0
    assert len(stack.dispatcher.accepted) == 1
    assert len(_active_allocations(stack)) == 1
    assert audit.records == []
    assert _active_storage_reservations(stack).count() == 0
    workspace.refresh_from_db()
    assert workspace.state == "queued"
    assert workspace.desired_state == "running"


@pytest.mark.parametrize("phase", ("reserve", "workspace_transaction", "commit", "finalize"))
def test_r39_resize_recovers_without_orphan_allocation_or_false_audit(
    monkeypatch,
    core_training_runtime,
    workspace_database,
    phase,
) -> None:
    from backend.api.workspaces import resize_workspace, start_workspace

    stack = _build_stack(core_training_runtime, workspace_database)
    workspace_id, _old_reservation_id, old_allocation_id = _seed_stopped_workspace(
        stack
    )
    audit = _AuditRecorder()
    _patch_api(monkeypatch, stack, audit)
    if phase == "reserve":
        stack.core_gateway.fail_on("StorageUsageLedger", "create")
    elif phase == "workspace_transaction":
        stack.workspace_gateway.fail_on("WorkspaceOperation", "create")
    elif phase == "commit":
        stack.core_gateway.fail_on("StorageAllocation", "create")
    else:
        stack.workspace_gateway.fail_on("WorkspaceOperation", "update")
    body = {
        "expected_version": 1,
        "idempotency_key": "r39-resize-idempotency",
        "disk_bytes": 8192,
        "disk_inodes": 200,
        "reason": "capacity",
    }

    failed = resize_workspace(
        _request(body, user_id=9),
        stack.project_id,
        workspace_id,
    )

    assert failed.status_code == 503
    assert workspace_database["WorkspaceRuntimeBinding"].objects.count() == 0
    assert len(stack.dispatcher.accepted) == 0
    assert audit.records == []
    assert len(_active_allocations(stack)) == 1
    assert _active_storage_reservations(stack).count() == (
        1 if phase in {"workspace_transaction", "commit"} else 0
    )
    if phase in {"reserve", "workspace_transaction", "commit"}:
        assert str(_active_allocations(stack).get().id) == old_allocation_id
    if phase in {"commit", "finalize"}:
        pending = workspace_database["WorkspaceOperation"].objects.get()
        assert pending.kind == "resize"
        assert pending.state == "pending"
        start_body = {
            "expected_version": 2,
            "operation_id": str(uuid4()),
            "idempotency_key": f"r39-start-while-resize-{phase}",
        }
        blocked = start_workspace(
            _request(start_body),
            stack.project_id,
            workspace_id,
        )
        assert blocked.status_code == 409
        assert len(stack.dispatcher.accepted) == 0

    recovered = resize_workspace(
        _request(body, user_id=9),
        stack.project_id,
        workspace_id,
    )
    replayed = resize_workspace(
        _request(body, user_id=9),
        stack.project_id,
        workspace_id,
    )

    assert recovered.status_code == 200
    assert replayed.status_code == 200
    reservation = workspace_database["WorkspaceReservation"].objects.get(
        workspace_id=workspace_id
    )
    operation = workspace_database["WorkspaceOperation"].objects.get(
        kind="resize"
    )
    active = list(_active_allocations(stack))
    assert operation.state == "succeeded"
    assert reservation.disk_bytes == 8192
    assert reservation.disk_inodes == 200
    assert len(active) == 1
    assert str(active[0].workspace_id) == workspace_id
    assert str(active[0].id) == str(reservation.storage_allocation_id)
    assert str(active[0].reservation_id) == str(reservation.storage_reservation_id)
    assert workspace_database["WorkspaceRuntimeBinding"].objects.count() == 0
    assert len(stack.dispatcher.accepted) == 0
    assert len(audit.records) == 1
    assert audit.records[0][1] == "training.workspace.resized"
    assert _active_storage_reservations(stack).count() == 0
