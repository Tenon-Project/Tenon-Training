from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from src.plugin_sdk.errors import PluginPermissionError, PluginUnavailableError
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


_LIFECYCLE_MODELS = (
    "WorkspaceEnvHead", "WorkspaceEnvRevision", "WorkspaceEnvTarget", "WorkspaceEnvBuild", "WorkspaceEnvAttempt",
    "Workspace",
    "WorkspaceCodeAccessPolicy",
    "WorkspaceOperation",
    "WorkspaceImageBinding",
    "WorkspaceGitBinding",
    "WorkspaceReservation",
    "WorkspaceStorageUsage",
    "WorkspaceStorageAccountingOutbox",
    "WorkspaceStorageGovernanceTask",
    "WorkspaceQuotaLock",
    "WorkspaceRuntimeBinding",
    "WorkspaceCredentialGrant",
    "WorkspaceCapabilityGrant",
    "WorkspaceRuntimeTemplateVersion",
    "WorkspaceInferenceProvider",
    "WorkspaceTrafficUsage",
    "WorkspaceRecoveryPoint",
)


def _default(value: object) -> object:
    if isinstance(value, str) and value in {"[]", "{}"}:
        return json.loads(value)
    return value


def _host(*, git_writable: bool = True) -> FakeHost:
    from backend.model_definitions import DATABASE_MODELS_BY_NAME

    host = FakeHost(plugin_id="training-workspace")
    for name in _LIFECYCLE_MODELS:
        definition = DATABASE_MODELS_BY_NAME[name]
        access = definition["access"]
        concurrency = access.get("concurrency", {})
        writable = tuple(access["writable_fields"])
        if name == "WorkspaceGitBinding" and not git_writable:
            writable = tuple(field for field in writable if field != "workspace_id")
        host.declare_model(
            name,
            fields={key: value["type"] for key, value in definition["fields"].items()},
            operations=tuple(access["operations"]),
            readable_fields=tuple(access["readable_fields"]),
            writable_fields=writable,
            filters={key: tuple(value) for key, value in access.get("filters", {}).items()},
            ordering=tuple(access.get("ordering", ())),
            named_queries=tuple(access.get("named_queries", ())),
            version_field=concurrency.get("version_field", ""),
            idempotency_field=concurrency.get("idempotency_field", ""),
            defaults={
                key: _default(value["default"])
                for key, value in definition["fields"].items()
                if "default" in value
            },
            auto_now_add_fields=tuple(
                key for key, value in definition["fields"].items() if value.get("auto_now_add")
            ),
            auto_now_fields=tuple(
                key for key, value in definition["fields"].items() if value.get("auto_now")
            ),
        )
    return host


def _create_payload(now: datetime) -> dict[str, object]:
    return {
        "volume_id": str(uuid4()),
        "project_id": str(uuid4()),
        "owner_user_id": 7,
        "name": "workspace",
        "runtime_pool_id": str(uuid4()),
        "runtime_template_version_id": str(uuid4()),
        "runtime_config_schema_version": 1,
        "runtime_volume_schema_version": 1,
        "resource_class": "cpu-small",
        "code_repository_id": str(uuid4()),
        "repository_name": "workspace",
        "operation_id": str(uuid4()),
        "idempotency_key": "workspace-create:test",
        "reservation_expires_at": now + timedelta(minutes=5),
        "cpu_millicores": 1000,
        "memory_bytes": 1024,
        "disk_bytes": 4096,
        "disk_inodes": 4096,
    }


def test_v3_lifecycle_preserves_dependency_unavailable_for_the_api_boundary() -> None:
    from backend.services.lifecycle import WorkspaceLifecycleService

    failure = PluginUnavailableError("workspace persistence is unavailable")

    with pytest.raises(PluginUnavailableError) as exc_info:
        WorkspaceLifecycleService._translate(lambda: (_ for _ in ()).throw(failure))

    assert exc_info.value is failure


def test_v3_lifecycle_create_uses_host_ids_replays_and_dispatches_after_commit() -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceLifecycleService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    dispatched: list[dict[str, object]] = []
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        dispatched.append,
        clock=lambda: now,
    )
    payload = _create_payload(now)

    created = service.create(payload)
    replay = service.create(payload)

    workspace_id = created["workspace"]["id"]
    operation_id = created["operation"]["id"]
    assert workspace_id != payload["volume_id"]
    assert created["workspace"]["volume_ref"] == f"workspace-volume://{workspace_id}"
    assert operation_id != payload["operation_id"]
    assert replay == created
    assert len(host.gateway.declared_v3_models["Workspace"].rows) == 1
    assert len(host.gateway.declared_v3_models["WorkspaceOperation"].rows) == 1
    assert host.gateway.declared_v3_models["WorkspaceReservation"].rows[0]["workspace_id"] == workspace_id
    assert dispatched == [
        {
            "operation_id": operation_id,
            "workspace_id": workspace_id,
            "kind": "create",
            "workspace_version": 2,
        },
    ]


def test_v3_lifecycle_create_storage_commit_failure_is_terminal_and_enqueues_release() -> None:
    from backend.exceptions import WorkspaceProtocolError
    from backend.repositories import (
        WorkspaceLifecycleRepository,
        WorkspaceStorageAccountingRepository,
    )
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.storage_accounting import WorkspaceStorageAccountingService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    reservation_id = str(uuid4())
    accounting = WorkspaceStorageAccountingService(
        WorkspaceStorageAccountingRepository(host.context().data),
        reserve=lambda _actor, _payload: {
            "reservation_id": reservation_id,
            "expires_at": (now + timedelta(minutes=5)).isoformat(),
            "state": "active",
            "replayed": False,
        },
        commit=lambda _actor, _payload: (_ for _ in ()).throw(
            WorkspaceProtocolError("storage commit rejected")
        ),
        release=lambda _actor, _payload: {},
        publish=lambda _actor, _payload: {},
        summary=lambda _actor, _payload: {},
        clock=lambda: now,
    )
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        clock=lambda: now,
        storage_accounting=accounting,
    )

    with pytest.raises(WorkspaceProtocolError, match="storage commit rejected"):
        service.create(_create_payload(now))

    workspace = host.gateway.declared_v3_models["Workspace"].rows[0]
    operation = host.gateway.declared_v3_models["WorkspaceOperation"].rows[0]
    reservation = host.gateway.declared_v3_models["WorkspaceReservation"].rows[0]
    outbox = host.gateway.declared_v3_models["WorkspaceStorageAccountingOutbox"].rows[0]
    assert workspace["state"] == "failed"
    assert workspace["desired_state"] == "deleted"
    assert operation["state"] == "failed"
    assert operation["error_code"] == "storage_accounting_failed"
    assert reservation["storage_reservation_id"] == reservation_id
    assert outbox["event_kind"] == "reservation_release"
    assert outbox["payload_json"]["reservation_id"] == reservation_id


def test_v3_lifecycle_delete_completion_reuses_failed_create_release_outbox() -> None:
    """create 失败已登记释放行后，删除完成必须幂等跳过而不再建行。

    回归场景：create 失败时释放行已登记（available_at 为失败时刻）；
    删除完成若以更晚的 available_at 重建，幂等重放比对会冲突，删除被
    推进死信队列，工作区残留为半删除状态。
    """
    from backend.exceptions import WorkspaceProtocolError
    from backend.repositories import (
        WorkspaceLifecycleRepository,
        WorkspaceStorageAccountingRepository,
    )
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.storage_accounting import WorkspaceStorageAccountingService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    later = now + timedelta(minutes=2)
    reservation_id = str(uuid4())
    accounting = WorkspaceStorageAccountingService(
        WorkspaceStorageAccountingRepository(host.context().data),
        reserve=lambda _actor, _payload: {
            "reservation_id": reservation_id,
            "expires_at": (now + timedelta(minutes=5)).isoformat(),
            "state": "active",
            "replayed": False,
        },
        commit=lambda _actor, _payload: (_ for _ in ()).throw(
            WorkspaceProtocolError("storage commit rejected")
        ),
        release=lambda _actor, _payload: {},
        publish=lambda _actor, _payload: {},
        summary=lambda _actor, _payload: {},
        clock=lambda: now,
    )
    repo = WorkspaceLifecycleRepository(host.context().data)
    service = WorkspaceLifecycleService(repo, clock=lambda: now, storage_accounting=accounting)
    payload = _create_payload(now)

    with pytest.raises(WorkspaceProtocolError, match="storage commit rejected"):
        service.create(payload)

    models = host.gateway.declared_v3_models
    failed_workspace_id = str(models["Workspace"].rows[0]["id"])
    first_release = models["WorkspaceStorageAccountingOutbox"].rows[0]
    assert first_release["available_at"] == now

    deleting = service.request_delete(
        workspace_id=failed_workspace_id,
        project_id=str(payload["project_id"]),
        actor_user_id=7,
        expected_version=int(models["Workspace"].rows[0]["version"]),
        operation_id=str(uuid4()),
        idempotency_key="workspace-delete:release-skip",
    )
    _complete_delete_operation(
        repo,
        operation_id=str(deleting["operation"]["id"]),
        workspace_id=failed_workspace_id,
        expected_version=int(deleting["workspace"]["version"]),
        now=later,
    )
    models = host.gateway.declared_v3_models

    assert models["Workspace"].rows[0]["state"] == "deleted"
    assert models["WorkspaceOperation"].rows[-1]["state"] == "succeeded"
    releases = models["WorkspaceStorageAccountingOutbox"].rows
    assert len(releases) == 1
    assert releases[0] == first_release


def _storage_accounting_capture(
    host, now: datetime, keys: list[dict[str, str]],
) -> "object":
    """构造捕获台账幂等键的存储会计服务（reserve/commit 成功）。"""
    from backend.repositories import WorkspaceStorageAccountingRepository
    from backend.services.storage_accounting import WorkspaceStorageAccountingService

    reservation_id = str(uuid4())
    allocation_id = str(uuid4())

    def reserve(_actor, _payload):
        keys.append({"op": "reserve", "key": str(_payload["idempotency_key"])})
        return {
            "reservation_id": reservation_id,
            "expires_at": (now + timedelta(minutes=5)).isoformat(),
            "state": "active",
            "replayed": False,
        }

    def commit(_actor, _payload):
        keys.append({"op": "commit", "key": str(_payload["idempotency_key"])})
        return {"allocation_id": allocation_id, "state": "active", "replayed": False}

    return WorkspaceStorageAccountingService(
        WorkspaceStorageAccountingRepository(host.context().data),
        reserve=reserve,
        commit=commit,
        release=lambda _actor, _payload: {},
        publish=lambda _actor, _payload: {},
        summary=lambda _actor, _payload: {},
        clock=lambda: now,
    )


def test_v3_lifecycle_create_scopes_storage_ledger_key_to_workspace() -> None:
    """存储台账幂等键按工作区作用域，不复用 create 幂等键。"""
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.storage_accounting import _ledger_idempotency_key

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    keys: list[dict[str, str]] = []
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        clock=lambda: now,
        storage_accounting=_storage_accounting_capture(host, now, keys),
    )
    payload = _create_payload(now)
    created = service.create(payload)
    workspace_id = created["workspace"]["id"]

    reserve_keys = [item["key"] for item in keys if item["op"] == "reserve"]
    commit_keys = [item["key"] for item in keys if item["op"] == "commit"]
    # 键由工作区 uuid 派生：同一工作区重试仍命中台账重放（幂等语义不变）。
    assert reserve_keys == [
        _ledger_idempotency_key("reserve", f"workspace-create:{workspace_id}")
    ]
    assert commit_keys == [
        _ledger_idempotency_key("commit", f"workspace-create:{workspace_id}")
    ]
    # 且不得由 create 幂等键派生：代际键跨代复用时会在中央台账命中上一代
    # 同键已释放记录（同键不同工作区）而冲突。
    assert reserve_keys[0] != _ledger_idempotency_key("reserve", payload["idempotency_key"])
    assert commit_keys[0] != _ledger_idempotency_key("commit", payload["idempotency_key"])


def test_accounted_workspace_start_requires_successful_create_active_git_and_storage() -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceConflict, WorkspaceLifecycleService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data), clock=lambda: now,
        storage_accounting=_storage_accounting_capture(host, now, []),
    )
    payload = _create_payload(now)
    created = service.create(payload)
    workspace_id = created["workspace"]["id"]
    models = host.gateway.declared_v3_models

    def start(key: str):
        return service.request_start(
            workspace_id=workspace_id, project_id=str(payload["project_id"]),
            actor_user_id=7, expected_version=int(host.gateway.declared_v3_models["Workspace"].rows[0]["version"]),
            operation_id=str(uuid4()), idempotency_key=key,
        )

    with pytest.raises(WorkspaceConflict, match="creation has not completed successfully"):
        start("start-before-create")
    models = host.gateway.declared_v3_models
    service.complete_create(
        operation_id=created["operation"]["id"], workspace_id=workspace_id,
        expected_version=int(models["Workspace"].rows[0]["version"]),
        result={"provisioned": True},
    )
    with pytest.raises(WorkspaceConflict, match="Git binding is unavailable"):
        start("start-before-git")
    models = host.gateway.declared_v3_models
    models["WorkspaceGitBinding"].rows[0].update(
        state="active", deploy_key_state="verified", ssh_clone_url="ssh://git@example.test/repo.git",
        default_branch="main", interactive_private_key_secret_ref="secret-reference-only",
        ssh_known_hosts_secret_ref="known-hosts-reference-only",
    )
    reservation = models["WorkspaceReservation"].rows[0]
    allocation_id = reservation["storage_allocation_id"]
    reservation["storage_allocation_id"] = None
    with pytest.raises(WorkspaceConflict, match="storage allocation is unavailable"):
        start("start-before-allocation")
    models = host.gateway.declared_v3_models
    models["WorkspaceReservation"].rows[0]["storage_allocation_id"] = allocation_id
    assert [row["kind"] for row in models["WorkspaceOperation"].rows] == ["create"]
    # Previously provisioned workspace may retry a real runtime start failure.
    models["Workspace"].rows[0].update(state="failed", desired_state="running")
    queued = start("start-with-complete-facts")
    assert queued["workspace"]["state"] == "queued"
    assert [row["kind"] for row in models["WorkspaceOperation"].rows] == ["create", "start"]


def test_v3_lifecycle_create_reused_generation_key_gets_distinct_ledger_keys() -> None:
    """回归：私有编辑器代际幂等键跨 delete→recreate 周期复用时，两代台账键必须不同。

    R10：私有编辑器代际键按 (project, user) 工作区总数派生，上一代墓碑被
    本代创建硬丢弃后计数保持稳定、键被复用。若存储台账键由代际键派生，
    会在中央台账命中上一代已释放记录（同键不同工作区）而冲突（run13）。
    本用例驱动真实生产周期：failed create → 删除清理 → 墓碑 → 残留丢弃
    → 同键重建，断言两代 reserve/commit 台账键各按自身工作区派生。
    """
    from backend.repositories import WorkspaceLifecycleRepository, WorkspaceStorageAccountingRepository
    from backend.services.lifecycle import WorkspaceConflict, WorkspaceLifecycleService
    from backend.services.storage_accounting import _ledger_idempotency_key

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    keys: list[dict[str, str]] = []
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        clock=lambda: now,
        storage_accounting=_storage_accounting_capture(host, now, keys),
    )
    base = _create_payload(now)
    generation_key = str(base["idempotency_key"])
    # 私有编辑器形态：名称固定、资源类为私有编辑器专用
    base["name"] = "private-editor-7"
    base["resource_class"] = "private-editor-default"
    models = host.gateway.declared_v3_models

    # 第一代：create 成功（台账键按工作区捕获），worker 供给失败置终态
    created_first = service.create(dict(base))
    workspace_first = str(created_first["workspace"]["id"])
    operation_first = str(created_first["operation"]["id"])
    service.fail_operation(
        operation_id=operation_first,
        workspace_id=workspace_first,
        error_code="provisioning_failed",
        error_message="worker provisioning failed",
    )
    assert models["Workspace"].rows[0]["state"] == "failed"

    # failed 会话：ensure 发起删除清理（failed→deleting），worker 完成删除
    # （deleting→deleted 墓碑，本地预留行标记 released）
    service.request_delete(
        workspace_id=workspace_first,
        project_id=str(base["project_id"]),
        actor_user_id=7,
        expected_version=int(models["Workspace"].rows[0]["version"]),
        operation_id=str(uuid4()),
        idempotency_key=f"private-editor-cleanup:{workspace_first}",
    )
    assert models["Workspace"].rows[0]["state"] == "deleting"
    delete_op = next(
        row for row in models["WorkspaceOperation"].rows if row["kind"] == "delete"
    )
    service.complete_delete(
        operation_id=str(delete_op["id"]),
        workspace_id=workspace_first,
        expected_version=int(models["Workspace"].rows[0]["version"]),
        result={"volume_deleted": True},
    )
    assert models["Workspace"].rows[0]["state"] == "deleted"
    assert models["Workspace"].rows[0]["deleted_at"] is not None
    first_reservation = models["WorkspaceReservation"].rows[0]
    assert first_reservation["state"] == "released"
    assert first_reservation["released_at"] is not None

    # Local delete is terminal before the cross-plugin release is delivered.
    # Reusing the generation key must neither discard facts nor reserve again.
    with pytest.raises(WorkspaceConflict, match="storage release is pending"):
        service.create(dict(base))
    models = host.gateway.declared_v3_models
    assert models["Workspace"].rows[0]["id"] == workspace_first
    assert len([item for item in keys if item["op"] == "reserve"]) == 1
    outbox = WorkspaceStorageAccountingRepository(host.context().data)
    zero = outbox.claim(now=now)
    assert zero is not None and zero.event_kind == "usage_publish"
    assert zero.payload["logical_bytes"] == zero.payload["physical_bytes"] == zero.payload["inodes"] == 0
    assert zero.payload["deletion_receipt"]["operation_id"] == str(delete_op["id"])
    outbox.complete(zero, now=now)
    with pytest.raises(WorkspaceConflict, match="storage release is pending"):
        service.create(dict(base))
    claim = outbox.claim(now=now)
    assert claim is not None and claim.event_kind == "reservation_release"
    outbox.complete(claim, now=now)

    # 第二代：同一代际键复用（非单调代际判别的现状）；上一代墓碑残留被
    # 创建事务丢弃后落入 fresh 路径，同一键重建出新工作区
    created_second = service.create(dict(base))
    workspace_second = str(created_second["workspace"]["id"])
    assert workspace_first != workspace_second
    assert created_second["operation"]["idempotency_key"] == generation_key

    reserve_keys = [item["key"] for item in keys if item["op"] == "reserve"]
    assert len(reserve_keys) == 2
    # 每代按各自工作区派生台账键：跨代不复用，中央台账不会命中上一代
    # 已释放记录（run13 存储预留冲突的根因）。
    assert reserve_keys[0] == _ledger_idempotency_key(
        "reserve", f"workspace-create:{workspace_first}"
    )
    assert reserve_keys[1] == _ledger_idempotency_key(
        "reserve", f"workspace-create:{workspace_second}"
    )
    assert reserve_keys[0] != reserve_keys[1]


def test_v3_lifecycle_terminal_failure_uses_version_after_start_begins() -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceLifecycleService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        clock=lambda: now,
    )
    created = service.create(_create_payload(now))
    workspace_id = created["workspace"]["id"]
    provisioned = service.complete_create(
        operation_id=created["operation"]["id"],
        workspace_id=workspace_id,
        expected_version=created["workspace"]["version"],
        result={"provisioned": True},
    )
    queued = service.request_start(
        workspace_id=workspace_id,
        project_id=created["workspace"]["project_id"],
        actor_user_id=7,
        expected_version=provisioned["workspace"]["version"],
        operation_id=str(uuid4()),
        idempotency_key="workspace-start:terminal-failure",
    )
    operation_id = queued["operation"]["id"]
    begun = service.begin_operation(
        operation_id=operation_id,
        workspace_id=workspace_id,
        expected_version=queued["workspace"]["version"],
    )

    failed = service.fail_operation(
        operation_id=operation_id,
        workspace_id=workspace_id,
        error_code="workspace_worker_retry_exhausted",
        error_message="Workspace operation exhausted Worker retries",
    )

    assert begun["workspace"]["version"] < failed["workspace"]["version"]
    assert begun["workspace"]["state"] == "starting"
    assert failed["workspace"]["state"] == "failed"
    assert failed["workspace"]["desired_state"] == "running"
    assert failed["operation"]["state"] == "failed"


def test_v3_lifecycle_terminal_failure_before_start_begins_is_persisted() -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceLifecycleService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        clock=lambda: now,
    )
    created = service.create(_create_payload(now))
    workspace_id = created["workspace"]["id"]
    provisioned = service.complete_create(
        operation_id=created["operation"]["id"],
        workspace_id=workspace_id,
        expected_version=created["workspace"]["version"],
        result={"provisioned": True},
    )
    queued = service.request_start(
        workspace_id=workspace_id,
        project_id=created["workspace"]["project_id"],
        actor_user_id=7,
        expected_version=provisioned["workspace"]["version"],
        operation_id=str(uuid4()),
        idempotency_key="workspace-start:pre-begin-failure",
    )

    failed = service.fail_operation(
        operation_id=queued["operation"]["id"],
        workspace_id=workspace_id,
        error_code="workspace_worker_retry_exhausted",
        error_message="Workspace operation exhausted Worker retries",
    )

    assert failed["workspace"]["state"] == "failed"
    assert failed["workspace"]["desired_state"] == "running"
    assert failed["operation"]["state"] == "failed"


def test_v3_lifecycle_failed_stop_remains_retryable_without_releasing_runtime() -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceLifecycleService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        clock=lambda: now,
    )
    created = service.create(_create_payload(now))
    workspace_id = created["workspace"]["id"]
    stopped = service.complete_create(
        operation_id=created["operation"]["id"],
        workspace_id=workspace_id,
        expected_version=created["workspace"]["version"],
        result={"provisioned": True},
    )
    queued = service.request_start(
        workspace_id=workspace_id,
        project_id=created["workspace"]["project_id"],
        actor_user_id=7,
        expected_version=stopped["workspace"]["version"],
        operation_id=str(uuid4()),
        idempotency_key="workspace-start:before-stop-failure",
    )
    starting = service.begin_operation(
        operation_id=queued["operation"]["id"],
        workspace_id=workspace_id,
        expected_version=queued["workspace"]["version"],
    )
    running = service.complete_start(
        operation_id=queued["operation"]["id"],
        workspace_id=workspace_id,
        expected_version=starting["workspace"]["version"],
        result={"runtime_ready": True},
    )
    runtime_binding = host.gateway.declared_v3_models["WorkspaceRuntimeBinding"].rows
    runtime_binding.append({
        "id": str(uuid4()),
        "workspace_id": workspace_id,
        "pool_id": running["workspace"]["runtime_pool_id"],
        "lease_id": str(uuid4()),
        "runtime_state": "active",
        "sync_version": 1,
    })
    stopping = service.request_stop(
        workspace_id=workspace_id,
        project_id=created["workspace"]["project_id"],
        actor_user_id=7,
        expected_version=running["workspace"]["version"],
        operation_id=str(uuid4()),
        idempotency_key="workspace-stop:terminal-failure",
    )

    failed = service.fail_operation(
        operation_id=stopping["operation"]["id"],
        workspace_id=workspace_id,
        error_code="workspace_worker_retry_exhausted",
        error_message="Workspace operation exhausted Worker retries",
    )

    assert failed["workspace"]["state"] == "failed"
    assert failed["workspace"]["desired_state"] == "stopped"
    assert runtime_binding[0]["runtime_state"] == "active"
    assert runtime_binding[0]["lease_id"] is not None

    retried = service.request_stop(
        workspace_id=workspace_id,
        project_id=created["workspace"]["project_id"],
        actor_user_id=7,
        expected_version=failed["workspace"]["version"],
        operation_id=str(uuid4()),
        idempotency_key="workspace-stop:terminal-failure:retry",
    )
    assert retried["workspace"]["state"] == "stopping"


def test_v3_lifecycle_create_rolls_back_all_facts_and_does_not_dispatch() -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceConflict, WorkspaceLifecycleService

    host = _host(git_writable=False)
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    dispatched: list[dict[str, object]] = []
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        dispatched.append,
        clock=lambda: now,
    )

    with pytest.raises(WorkspaceConflict) as exc_info:
        service.create(_create_payload(now))

    assert isinstance(exc_info.value.__cause__, PluginPermissionError)
    assert dispatched == []
    assert all(
        not host.gateway.declared_v3_models[name].rows
        for name in (
            "Workspace", "WorkspaceOperation", "WorkspaceImageBinding",
            "WorkspaceGitBinding", "WorkspaceReservation", "WorkspaceQuotaLock",
        )
    )


def test_v3_lifecycle_start_flow_is_versioned_and_pending_replay_redispatches() -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceLifecycleService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    dispatched: list[dict[str, object]] = []
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        dispatched.append,
        clock=lambda: now,
    )
    created = service.create(_create_payload(now))
    workspace_id = created["workspace"]["id"]
    create_operation_id = created["operation"]["id"]
    stopped = service.complete_create(
        operation_id=create_operation_id,
        workspace_id=workspace_id,
        expected_version=created["workspace"]["version"],
        result={"provisioned": True},
    )
    project_id = stopped["workspace"]["project_id"]
    request = {
        "workspace_id": workspace_id,
        "project_id": project_id,
        "actor_user_id": 7,
        "expected_version": stopped["workspace"]["version"],
        "operation_id": str(uuid4()),
        "idempotency_key": "workspace-start:test",
    }

    queued = service.request_start(**request)
    replay = service.request_start(**request)
    start_operation_id = queued["operation"]["id"]
    starting = service.begin_operation(
        operation_id=start_operation_id,
        workspace_id=workspace_id,
        expected_version=queued["workspace"]["version"],
    )
    running = service.complete_start(
        operation_id=start_operation_id,
        workspace_id=workspace_id,
        expected_version=starting["workspace"]["version"],
        result={"runtime_ready": True},
    )

    assert queued == replay
    assert start_operation_id == request["operation_id"]
    assert queued["workspace"]["state"] == "queued"
    assert starting["workspace"]["state"] == "starting"
    assert running["workspace"]["state"] == "running"
    assert running["workspace"]["version"] == starting["workspace"]["version"] + 1
    assert [item["kind"] for item in dispatched] == ["create", "start", "start"]


def test_v3_lifecycle_rejects_cross_project_stale_version_and_storage_overage() -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceConflict, WorkspaceLifecycleService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    dispatched: list[dict[str, object]] = []
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        dispatched.append,
        clock=lambda: now,
    )
    created = service.create(_create_payload(now))
    workspace_id = created["workspace"]["id"]
    operation_id = created["operation"]["id"]
    stopped = service.complete_create(
        operation_id=operation_id,
        workspace_id=workspace_id,
        expected_version=created["workspace"]["version"],
        result={"provisioned": True},
    )
    request = {
        "workspace_id": workspace_id,
        "project_id": stopped["workspace"]["project_id"],
        "actor_user_id": 7,
        "expected_version": stopped["workspace"]["version"],
        "operation_id": str(uuid4()),
        "idempotency_key": "workspace-start:guard",
    }

    with pytest.raises(WorkspaceConflict, match="project"):
        service.request_start(**{**request, "project_id": str(uuid4())})
    with pytest.raises(WorkspaceConflict, match="version"):
        service.request_start(**{
            **request,
            "expected_version": stopped["workspace"]["version"] - 1,
        })

    host.gateway.declared_v3_models["Workspace"].rows[0]["storage_logical_bytes"] = 8192
    with pytest.raises(WorkspaceConflict, match="storage limit"):
        service.request_start(**request)

    assert len(host.gateway.declared_v3_models["WorkspaceOperation"].rows) == 1
    assert host.gateway.declared_v3_models["Workspace"].rows[0]["state"] == "stopped"
    assert [item["kind"] for item in dispatched] == ["create"]


def test_v3_lifecycle_enforces_retained_and_running_workspace_admission() -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceConflict, WorkspaceLifecycleService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        max_workspaces_per_user=1,
        max_running_workspaces_per_user=1,
        clock=lambda: now,
    )
    first_payload = _create_payload(now)
    first = service.create(first_payload)

    retained_payload = _create_payload(now)
    with pytest.raises(WorkspaceConflict, match="workspace limit"):
        service.create({
            **retained_payload,
            "owner_user_id": first_payload["owner_user_id"],
            "name": "second-workspace",
            "idempotency_key": "workspace-create:retained-limit",
        })

    first_stopped = service.complete_create(
        operation_id=first["operation"]["id"],
        workspace_id=first["workspace"]["id"],
        expected_version=first["workspace"]["version"],
        result={"provisioned": True},
    )
    service.request_start(
        workspace_id=first["workspace"]["id"],
        project_id=first_stopped["workspace"]["project_id"],
        actor_user_id=7,
        expected_version=first_stopped["workspace"]["version"],
        operation_id=str(uuid4()),
        idempotency_key="workspace-start:first",
    )

    second_payload = {
        **_create_payload(now),
        "owner_user_id": 8,
        "name": "other-owner-workspace",
        "idempotency_key": "workspace-create:other-owner",
    }
    second = service.create(second_payload)
    second_stopped = service.complete_create(
        operation_id=second["operation"]["id"],
        workspace_id=second["workspace"]["id"],
        expected_version=second["workspace"]["version"],
        result={"provisioned": True},
    )
    host.gateway.declared_v3_models["Workspace"].rows[-1]["owner_user_id"] = 7
    with pytest.raises(WorkspaceConflict, match="running workspace limit"):
        service.request_start(
            workspace_id=second["workspace"]["id"],
            project_id=second_stopped["workspace"]["project_id"],
            actor_user_id=7,
            expected_version=second_stopped["workspace"]["version"],
            operation_id=str(uuid4()),
            idempotency_key="workspace-start:second",
        )


def test_v3_lifecycle_stop_and_delete_release_runtime_facts_and_grants() -> None:
    from backend.repositories import WorkspaceLifecycleRepository
    from backend.services.lifecycle import WorkspaceLifecycleService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    service = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        clock=lambda: now,
    )
    created = service.create(_create_payload(now))
    workspace_id = created["workspace"]["id"]
    project_id = created["workspace"]["project_id"]
    stopped_after_create = service.complete_create(
        operation_id=created["operation"]["id"], workspace_id=workspace_id,
        expected_version=created["workspace"]["version"], result={"provisioned": True},
    )
    started = service.request_start(
        workspace_id=workspace_id, project_id=project_id, actor_user_id=7,
        expected_version=stopped_after_create["workspace"]["version"], operation_id=str(uuid4()),
        idempotency_key="workspace-start:release",
    )
    start_operation_id = started["operation"]["id"]
    starting = service.begin_operation(
        operation_id=start_operation_id, workspace_id=workspace_id,
        expected_version=started["workspace"]["version"],
    )
    running = service.complete_start(
        operation_id=start_operation_id, workspace_id=workspace_id,
        expected_version=starting["workspace"]["version"], result={"runtime_ready": True},
    )

    lease_id = str(uuid4())
    models = host.gateway.declared_v3_models
    models["WorkspaceRuntimeBinding"].rows.append({
        "id": str(uuid4()), "workspace_id": workspace_id,
        "pool_id": created["workspace"]["runtime_pool_id"],
        "lease_id": lease_id, "runtime_state": "active", "sync_version": 1,
    })
    for name, version in (("WorkspaceCredentialGrant", 1), ("WorkspaceCapabilityGrant", 0)):
        models[name].rows.append({
            "id": str(uuid4()), "workspace_id": workspace_id,
            "project_id": project_id, "user_id": 7, "lease_id": lease_id,
            "revoked_at": None, "revoke_reason": "", "version": version,
        })

    stopping = service.request_stop(
        workspace_id=workspace_id, project_id=project_id, actor_user_id=7,
        expected_version=running["workspace"]["version"], operation_id=str(uuid4()),
        idempotency_key="workspace-stop:release",
    )
    stopped = service.complete_stop(
        operation_id=stopping["operation"]["id"], workspace_id=workspace_id,
        expected_version=stopping["workspace"]["version"],
        result={"runtime_absent": True, "forced_with_unsaved_risk": False},
    )
    models["WorkspaceOperation"].rows.append({
        "id": str(uuid4()), "workspace_id": workspace_id, "kind": "submit_training",
        "state": "running", "version": 1, "idempotency_key": "runtime-submit:release",
    })
    with pytest.raises(ValueError, match="训练提交尚未完成"):
        service.request_delete(
            workspace_id=workspace_id, project_id=project_id, actor_user_id=7,
            expected_version=stopped["workspace"]["version"], operation_id=str(uuid4()),
            idempotency_key="workspace-delete:release",
        )
    models = host.gateway.declared_v3_models
    models["WorkspaceOperation"].rows[-1]["state"] = "succeeded"
    deleting = service.request_delete(
        workspace_id=workspace_id, project_id=project_id, actor_user_id=7,
        expected_version=stopped["workspace"]["version"], operation_id=str(uuid4()),
        idempotency_key="workspace-delete:release",
    )
    deleted = service.complete_delete(
        operation_id=deleting["operation"]["id"], workspace_id=workspace_id,
        expected_version=deleting["workspace"]["version"], result={"volume_deleted": True},
    )

    assert stopped["workspace"]["state"] == "stopped"
    assert deleted["workspace"]["state"] == "deleted"
    assert deleted["workspace"]["deleted_at"] is not None
    assert models["WorkspaceReservation"].rows[0]["state"] == "released"
    assert models["WorkspaceRuntimeBinding"].rows[0]["runtime_state"] == "released"
    assert models["WorkspaceRuntimeBinding"].rows[0]["lease_id"] is None
    assert all(
        models[name].rows[0]["revoked_at"] is not None
        for name in ("WorkspaceCredentialGrant", "WorkspaceCapabilityGrant")
    )


def _complete_delete_operation(
    repo,
    *,
    operation_id: str,
    workspace_id: str,
    expected_version: int,
    now: datetime,
) -> None:
    """模拟 worker 收尾：完成删除操作，工作区 deleting→deleted 落墓碑。"""
    with pytest.raises(ValueError, match="native volume deletion receipt is invalid"):
        repo.complete_operation(
            kind="delete", target_state="deleted", operation_id=operation_id,
            workspace_id=workspace_id, expected_version=expected_version, result={}, now=now,
        )
    repo.complete_operation(
        kind="delete",
        target_state="deleted",
        operation_id=operation_id,
        workspace_id=workspace_id,
        expected_version=expected_version,
        result={"volume_deleted": True},
        now=now,
    )


def test_v3_lifecycle_create_failed_is_terminal_until_delete_then_discards() -> None:
    """失败 create 同幂等键重放保持终态冲突；显式删除完成墓碑后可丢弃重建。"""
    from backend.repositories import (
        WorkspaceLifecycleRepository,
        WorkspaceStorageAccountingRepository,
    )
    from backend.services.lifecycle import WorkspaceConflict, WorkspaceLifecycleService
    from backend.services.storage_accounting import WorkspaceStorageAccountingService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    reservation_id = str(uuid4())
    allocation_id = str(uuid4())
    state = {"reserve_fails": True}

    def reserve(_actor, _payload):
        if state["reserve_fails"]:
            raise PluginUnavailableError("用户存储额度未配置")
        return {
            "reservation_id": reservation_id,
            "expires_at": (now + timedelta(minutes=5)).isoformat(),
            "state": "active",
            "replayed": False,
        }

    def commit(_actor, _payload):
        return {"allocation_id": allocation_id, "state": "active", "replayed": False}

    def no_op(_actor, _payload):
        return {}

    accounting = WorkspaceStorageAccountingService(
        WorkspaceStorageAccountingRepository(host.context().data),
        reserve=reserve,
        commit=commit,
        release=no_op,
        publish=no_op,
        summary=no_op,
        clock=lambda: now,
    )
    repo = WorkspaceLifecycleRepository(host.context().data)
    service = WorkspaceLifecycleService(repo, clock=lambda: now, storage_accounting=accounting)
    payload = _create_payload(now)

    with pytest.raises(PluginUnavailableError, match="用户存储额度未配置"):
        service.create(payload)

    models = host.gateway.declared_v3_models
    failed_workspace_id = str(models["Workspace"].rows[0]["id"])
    assert models["Workspace"].rows[0]["state"] == "failed"
    assert models["WorkspaceOperation"].rows[0]["state"] == "failed"
    assert models["WorkspaceReservation"].rows[0]["storage_reservation_id"] is None
    assert models["WorkspaceReservation"].rows[0]["storage_allocation_id"] is None

    # 终态契约：未显式删除前，同幂等键重放稳定返回原失败结果，不产生新资源
    with pytest.raises(WorkspaceConflict, match="storage accounting previously failed"):
        service.create(payload)
    assert len(models["Workspace"].rows) == 1
    assert str(models["Workspace"].rows[0]["id"]) == failed_workspace_id

    deleting = service.request_delete(
        workspace_id=failed_workspace_id,
        project_id=str(payload["project_id"]),
        actor_user_id=7,
        expected_version=int(models["Workspace"].rows[0]["version"]),
        operation_id=str(uuid4()),
        idempotency_key="workspace-delete:test",
    )
    _complete_delete_operation(
        repo,
        operation_id=str(deleting["operation"]["id"]),
        workspace_id=failed_workspace_id,
        expected_version=int(deleting["workspace"]["version"]),
        now=now,
    )
    models = host.gateway.declared_v3_models
    tombstone = models["Workspace"].rows[0]
    assert tombstone["state"] == "deleted"
    assert tombstone["deleted_at"] is not None

    state["reserve_fails"] = False
    recreated = service.create(payload)

    assert recreated["workspace"]["id"] != failed_workspace_id
    assert recreated["workspace"]["state"] == "provisioning"
    assert recreated["operation"]["state"] == "pending"
    assert models["Workspace"].rows[0]["id"] != failed_workspace_id
    assert len(models["Workspace"].rows) == 1
    # 失败 create 的 5 行残留全部丢弃；成功删除操作行保留为审计痕迹
    operation_rows = models["WorkspaceOperation"].rows
    assert len(operation_rows) == 2
    assert {row["state"] for row in operation_rows} == {"succeeded", "pending"}
    assert len(models["WorkspaceImageBinding"].rows) == 1
    assert len(models["WorkspaceGitBinding"].rows) == 1
    assert len(models["WorkspaceReservation"].rows) == 1
    assert models["WorkspaceReservation"].rows[0]["storage_reservation_id"] == reservation_id
    assert models["WorkspaceReservation"].rows[0]["storage_allocation_id"] == allocation_id


def test_v3_lifecycle_create_committed_reserve_keeps_conflict_even_after_delete() -> None:
    """已提交存储预留的失败 create 不可丢弃重建；显式删除完成后同键重放仍冲突。"""
    from backend.exceptions import WorkspaceProtocolError
    from backend.repositories import (
        WorkspaceLifecycleRepository,
        WorkspaceStorageAccountingRepository,
    )
    from backend.services.lifecycle import WorkspaceConflict, WorkspaceLifecycleService
    from backend.services.storage_accounting import WorkspaceStorageAccountingService

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    reservation_id = str(uuid4())

    def reserve(_actor, _payload):
        return {
            "reservation_id": reservation_id,
            "expires_at": (now + timedelta(minutes=5)).isoformat(),
            "state": "active",
            "replayed": False,
        }

    def commit(_actor, _payload):
        raise WorkspaceProtocolError("storage commit rejected")

    def no_op(_actor, _payload):
        return {}

    accounting = WorkspaceStorageAccountingService(
        WorkspaceStorageAccountingRepository(host.context().data),
        reserve=reserve,
        commit=commit,
        release=no_op,
        publish=no_op,
        summary=no_op,
        clock=lambda: now,
    )
    repo = WorkspaceLifecycleRepository(host.context().data)
    service = WorkspaceLifecycleService(repo, clock=lambda: now, storage_accounting=accounting)
    payload = _create_payload(now)

    with pytest.raises(WorkspaceProtocolError, match="storage commit rejected"):
        service.create(payload)

    models = host.gateway.declared_v3_models
    failed_workspace_id = str(models["Workspace"].rows[0]["id"])
    assert models["WorkspaceReservation"].rows[0]["storage_reservation_id"] == reservation_id

    with pytest.raises(WorkspaceConflict, match="storage accounting previously failed"):
        service.create(payload)

    deleting = service.request_delete(
        workspace_id=failed_workspace_id,
        project_id=str(payload["project_id"]),
        actor_user_id=7,
        expected_version=int(models["Workspace"].rows[0]["version"]),
        operation_id=str(uuid4()),
        idempotency_key="workspace-delete:test",
    )
    _complete_delete_operation(
        repo,
        operation_id=str(deleting["operation"]["id"]),
        workspace_id=failed_workspace_id,
        expected_version=int(deleting["workspace"]["version"]),
        now=now,
    )
    models = host.gateway.declared_v3_models
    assert models["Workspace"].rows[0]["state"] == "deleted"

    # 中央存储预留仍在账（本地行持有 reservation id），禁止丢弃重建，防止存储泄漏
    with pytest.raises(WorkspaceConflict, match="storage accounting previously failed"):
        service.create(payload)
    assert len(models["Workspace"].rows) == 1
    assert models["WorkspaceReservation"].rows[0]["storage_reservation_id"] == reservation_id


@pytest.mark.parametrize("unconfigured", (False, True))
def test_quota_create_failure_remains_terminal_no_dispatch_and_idempotent_replay(unconfigured):
    from backend.repositories import WorkspaceLifecycleRepository, WorkspaceStorageAccountingRepository
    from backend.exceptions import WorkspaceStorageQuotaExceeded, WorkspaceStorageQuotaUnconfigured
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.storage_accounting import WorkspaceStorageAccountingService
    from src.plugin_sdk.errors import PluginQuotaError, PluginQuotaUnconfiguredError

    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    calls = []
    def reject(*args):
        calls.append(args)
        raise (PluginQuotaUnconfiguredError if unconfigured else PluginQuotaError)("target plugin call failed: do not expose private trace")
    accounting = WorkspaceStorageAccountingService(WorkspaceStorageAccountingRepository(host.context().data),
        reserve=reject, commit=lambda *_: pytest.fail("must not commit"), release=lambda *_: {},
        publish=lambda *_: {}, summary=lambda *_: {}, clock=lambda: now)
    service = WorkspaceLifecycleService(WorkspaceLifecycleRepository(host.context().data),
        lambda *_: pytest.fail("must not dispatch failed workspace"), clock=lambda: now, storage_accounting=accounting)
    payload = _create_payload(now)
    for _ in range(2):
        with pytest.raises(WorkspaceStorageQuotaUnconfigured if unconfigured else WorkspaceStorageQuotaExceeded) as error:
            service.create(payload)
        assert error.value.details == {"requested_bytes": payload["disk_bytes"]}
    assert len(calls) == 1
    operation = host.gateway.declared_v3_models["WorkspaceOperation"].rows[0]
    workspace = host.gateway.declared_v3_models["Workspace"].rows[0]
    assert operation["state"] == "failed" and operation["error_code"] == ("storage_quota_unconfigured" if unconfigured else "storage_quota_exceeded")
    assert workspace["state"] == "failed" and workspace["desired_state"] == "deleted"
    assert "private trace" not in operation["error_message"]
    assert not host.gateway.declared_v3_models["WorkspaceStorageAccountingOutbox"].rows
