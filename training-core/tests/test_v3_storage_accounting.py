from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID

import pytest

from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, UpdateRecord
from src.plugin_sdk.testing import FakeHost
from src.plugin_sdk.testing.fake_host import FakeHostGateway


pytestmark = pytest.mark.unit


_MODELS = (
    "Project",
    "ProjectDeletionIntent",
    "ProjectMember",
    "UserResourcePool",
    "StorageQuotaScope",
    "StorageReservation",
    "StorageAllocation",
    "StorageUsageCurrent",
    "StorageUsageLedger",
)


def _default_value(definition: dict) -> object:
    value = definition.get("default")
    if definition.get("type") in {"int", "bigint"} and isinstance(value, str):
        return int(value)
    return value


def _host(gateway: FakeHostGateway | None = None) -> FakeHost:
    from backend.model_definitions import DATABASE_MODELS_BY_NAME

    host = FakeHost(plugin_id="training-core", gateway=gateway)
    for name in _MODELS:
        definition = DATABASE_MODELS_BY_NAME[name]
        access = definition["access"]
        fields = {
            field: str(spec["type"])
            for field, spec in definition["fields"].items()
        }
        fields.setdefault("id", "uuid")
        defaults = {
            field: _default_value(spec)
            for field, spec in definition["fields"].items()
            if "default" in spec
        }
        host.declare_model(
            name,
            fields=fields,
            operations=tuple(access["operations"]),
            readable_fields=tuple(access["readable_fields"]),
            writable_fields=tuple(access["writable_fields"]),
            filters={key: tuple(value) for key, value in access["filters"].items()},
            ordering=tuple(access["ordering"]),
            version_field=access["concurrency"]["version_field"],
            idempotency_field=access["concurrency"]["idempotency_field"],
            defaults=defaults,
            auto_now_add_fields=tuple(
                field for field, spec in definition["fields"].items()
                if spec.get("auto_now_add")
            ),
            auto_now_fields=tuple(
                field for field, spec in definition["fields"].items()
                if spec.get("auto_now")
            ),
        )
    return host


def _facts(host: FakeHost, *, storage_gb: str = "1", other_project: bool = False) -> tuple[str, str]:
    data = host.context().data
    pools = data.repository("UserResourcePool")
    pools.create(CreateRecord({
        "user_id": 7,
        "total_gpu_hours_per_month": "10",
        "cpu_cores_limit": 4,
        "cpu_model": "x86",
        "memory_gb_limit": "8",
        "storage_gb_limit": storage_gb,
        "runner_kind_limit": "docker",
        "used_this_cycle": "0",
        "reserved_this_cycle": "0",
    }), idempotency_key="pool-user-7")
    project = data.repository("Project").create(CreateRecord({
        "name": "storage-project",
        "slug": "storage-project",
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
    }), idempotency_key="storage-project-7")
    if other_project:
        data.repository("Project").create(CreateRecord({
            "name": "other-project",
            "slug": "other-project",
            "description": "",
            "owner_user_id": 9,
            "group_id": None,
            "budget_source_user_id": 7,
            "pool_total_gpu_hours": "10",
            "pool_used_gpu_hours": "0",
            "pool_reserved_gpu_hours": "0",
            "agent_auto_approve_threshold_gpu_hours": None,
            "archived": False,
            "over_committed": False,
            "default_image": "",
            "created_by_id": 9,
        }), idempotency_key="storage-project-9")
    return str(project.key.id), str(host.gateway.next_uuid("workspace-test"))


def _identity(project_id: str, workspace_id: str, *, user_id: int = 7, owner: str = "training-workspace"):
    from backend.repositories.storage_accounting import StorageIdentity

    return StorageIdentity(
        owner_plugin_id=owner,
        project_id=project_id,
        user_id=user_id,
        workspace_id=workspace_id,
        resource_kind="workspace_volume",
    )


def _amount(logical_bytes: int, inodes: int = 100):
    from backend.repositories.storage_accounting import StorageAmount

    return StorageAmount(logical_bytes=logical_bytes, inodes=inodes)


def _scope_rows(host: FakeHost) -> dict[str, dict]:
    rows = host.gateway.declared_v3_models["StorageQuotaScope"].rows
    return {str(row["scope_key"]): row for row in rows}


def test_storage_reserve_commit_publish_summary_release_is_transactional_and_idempotent() -> None:
    from backend.repositories.storage_accounting import StorageAccountingRepository, UsageMeasurement

    host = _host()
    project_id, workspace_id = _facts(host)
    identity = _identity(project_id, workspace_id)
    repository = StorageAccountingRepository(
        host.context().data,
        now=lambda: datetime(2026, 7, 20, 1, 0, tzinfo=timezone.utc),
    )

    first = repository.reserve(identity, _amount(1000), idempotency_key="reserve-workspace-a")
    replay = repository.reserve(identity, _amount(1000), idempotency_key="reserve-workspace-a")
    assert replay["reservation_id"] == first["reservation_id"]
    assert replay["replayed"] is True

    committed = repository.commit(
        identity,
        first["reservation_id"],
        _amount(1000),
        idempotency_key="commit-workspace-a",
    )
    assert committed["state"] == "active"
    assert repository.commit(
        identity,
        first["reservation_id"],
        _amount(1000),
        idempotency_key="commit-workspace-a",
    )["replayed"] is True

    published = repository.publish(
        identity,
        UsageMeasurement(
            generation=1,
            logical_bytes=800,
            physical_bytes=900,
            inodes=80,
            accounting_complete=True,
            measured_at=datetime(2026, 7, 20, 0, 59, 30, tzinfo=timezone.utc),
            allocation_id=committed["allocation_id"],
        ),
        idempotency_key="publish-workspace-a-1",
    )
    assert published == {
        "accepted": True,
        "stale": False,
        "generation": 1,
        "quota_state": "within_limit",
        "replayed": False,
    }

    summary = repository.summary(identity)
    assert summary["consistency"] == "transactional"
    assert summary["freshness"]["state"] == "fresh"
    assert summary["current_usage"]["logical_bytes"] == 800
    for key in ("user_scope", "project_scope"):
        assert summary[key]["billable_logical_bytes"] == 800
        assert summary[key]["allocated_logical_bytes"] == 0
        assert summary[key]["unallocated_logical_bytes"] == 800
    assert summary["user_scope"]["physical_bytes"] == 900

    released = repository.release(
        identity,
        first["reservation_id"],
        idempotency_key="release-workspace-a",
    )
    assert released["allocation_id"] == committed["allocation_id"]
    assert released["state"] == "released"
    assert repository.release(
        identity,
        first["reservation_id"],
        idempotency_key="release-workspace-a",
    )["replayed"] is True
    after_release = repository.summary(identity)
    assert after_release["user_scope"]["allocated_logical_bytes"] == 0
    assert after_release["user_scope"]["unallocated_logical_bytes"] == 800
    assert len(host.gateway.declared_v3_models["StorageUsageLedger"].rows) == 8


def test_storage_resize_replaces_allocation_without_double_charging() -> None:
    from backend.repositories.storage_accounting import StorageAccountingRepository

    host = _host()
    project_id, workspace_id = _facts(host)
    identity = _identity(project_id, workspace_id)
    repository = StorageAccountingRepository(host.context().data)

    initial = repository.reserve(identity, _amount(1000), idempotency_key="reserve-initial")
    old = repository.commit(
        identity, initial["reservation_id"], _amount(1000), idempotency_key="commit-initial",
    )
    resized = repository.reserve(identity, _amount(1500), idempotency_key="reserve-resize")
    scopes = _scope_rows(host)
    assert scopes["user:7"]["reserved_logical_bytes"] == 0
    replacement = repository.commit(
        identity, resized["reservation_id"], _amount(1500), idempotency_key="commit-resize",
    )
    assert replacement["allocation_id"] != old["allocation_id"]
    summary = repository.summary(identity)
    assert summary["user_scope"]["billable_logical_bytes"] == 0
    assert summary["user_scope"]["reserved_logical_bytes"] == 0

    old_release = repository.release(
        identity, initial["reservation_id"], idempotency_key="release-old-resize",
    )
    assert old_release["state"] == "released"
    assert repository.summary(identity)["user_scope"]["billable_logical_bytes"] == 0


def test_storage_commit_hashes_long_caller_idempotency_key_for_ledger_entries() -> None:
    from backend.repositories.storage_accounting import StorageAccountingRepository

    host = _host()
    project_id, workspace_id = _facts(host)
    identity = _identity(project_id, workspace_id)
    repository = StorageAccountingRepository(host.context().data)
    reservation = repository.reserve(
        identity,
        _amount(1000),
        idempotency_key="reserve-long-caller-key",
    )
    caller_key = "storage:commit:training-workspace:" + ("x" * 96)

    committed = repository.commit(
        identity,
        reservation["reservation_id"],
        _amount(1000),
        idempotency_key=caller_key,
    )
    assert committed["state"] == "active"
    ledger_rows = host.gateway.declared_v3_models["StorageUsageLedger"].rows
    ledger_keys = [str(row["idempotency_key"]) for row in ledger_rows]
    assert len(ledger_keys) == 4
    assert all(len(key) <= 128 for key in ledger_keys)
    assert len(set(ledger_keys[-2:])) == 2
    assert all(key.startswith("storage-ledger:") for key in ledger_keys[-2:])


def test_storage_generation_conflict_stale_and_incomplete_fail_closed() -> None:
    from backend.exceptions import Conflict, UpstreamUnavailable
    from backend.repositories.storage_accounting import StorageAccountingRepository, UsageMeasurement

    host = _host()
    project_id, workspace_id = _facts(host)
    identity = _identity(project_id, workspace_id)
    repository = StorageAccountingRepository(host.context().data)
    measured_at = datetime.now(timezone.utc)
    measurement = UsageMeasurement(
        generation=2,
        logical_bytes=100,
        physical_bytes=120,
        inodes=3,
        accounting_complete=False,
        measured_at=measured_at,
    )
    repository.publish(identity, measurement, idempotency_key="publish-incomplete-2")
    assert repository.summary(identity)["freshness"]["state"] == "incomplete"

    stale = repository.publish(
        identity,
        UsageMeasurement(
            generation=1,
            logical_bytes=1,
            physical_bytes=1,
            inodes=1,
            accounting_complete=True,
            measured_at=measured_at,
        ),
        idempotency_key="publish-stale-1",
    )
    assert stale["accepted"] is False
    assert stale["generation"] == 2
    with pytest.raises(Conflict, match="同一 generation"):
        repository.publish(
            identity,
            UsageMeasurement(
                generation=2,
                logical_bytes=101,
                physical_bytes=120,
                inodes=3,
                accounting_complete=False,
                measured_at=measured_at,
            ),
            idempotency_key="publish-conflict-2",
        )
    with pytest.raises(UpstreamUnavailable, match="核算不完整"):
        repository.reserve(identity, _amount(10), idempotency_key="reserve-while-incomplete")


def _metered_usage(repo, identity, capacity, used, label):
    from backend.repositories.storage_accounting import UsageMeasurement

    reserved = repo.reserve(identity, _amount(capacity), idempotency_key=f"metered-reserve-{label}")
    allocation = repo.commit(identity, reserved["reservation_id"], _amount(capacity),
                             idempotency_key=f"metered-commit-{label}")
    repo.publish(identity, UsageMeasurement(
        generation=1, logical_bytes=used, physical_bytes=used, inodes=5,
        accounting_complete=True, measured_at=datetime.now(timezone.utc),
        allocation_id=allocation["allocation_id"],
    ), idempotency_key=f"metered-publish-{label}")
    return allocation["allocation_id"]


def test_workspace_capacity_is_not_billable_and_usage_can_decrease():
    from backend.repositories.storage_accounting import GIB, StorageAccountingRepository, UsageMeasurement

    host = _host()
    project_id, workspace_id = _facts(host, storage_gb="1")
    identity = _identity(project_id, workspace_id)
    repo = StorageAccountingRepository(host.context().data)
    aid = _metered_usage(repo, identity, 20 * GIB, 125, "primary")
    other = _identity(project_id, str(host.gateway.next_uuid("workspace-other")))
    _metered_usage(repo, other, 20 * GIB, 100, "other")
    for key in ("user_scope", "project_scope"):
        assert repo.summary(identity)[key]["billable_logical_bytes"] == 225
    repo.publish(identity, UsageMeasurement(
        generation=2, logical_bytes=25, physical_bytes=4096, inodes=2,
        accounting_complete=True, measured_at=datetime.now(timezone.utc), allocation_id=aid,
    ), idempotency_key="metered-primary-shrink")
    for key in ("user_scope", "project_scope"):
        assert repo.summary(identity)[key]["remaining_logical_bytes"] == GIB - 125


@pytest.mark.parametrize("used", [None, 125, 1200])
def test_meter_legacy_volume_releases_only_unused_capacity(used):
    from backend.repositories.storage_accounting import StorageAccountingRepository

    host = _host()
    identity = _identity(*_facts(host))
    repo = StorageAccountingRepository(host.context().data)
    if used is None:
        reservation = repo.reserve(identity, _amount(1000), idempotency_key="legacy-create")
        repo.commit(identity, reservation["reservation_id"], _amount(1000), idempotency_key="legacy-commit")
    else:
        _metered_usage(repo, identity, 1000, used, "legacy")
    rows = host.gateway.declared_v3_models
    rows["StorageAllocation"].rows[0].update(logical_bytes=1000, inodes=100)
    if used is not None:
        rows["StorageUsageCurrent"].rows[0].update(charged_logical_bytes=max(0, used-1000), charged_inodes=0)
    for scope in rows["StorageQuotaScope"].rows:
        scope.update(allocated_logical_bytes=1000, allocated_inodes=100,
                     unallocated_logical_bytes=max(0, (used or 0)-1000), unallocated_inodes=0)
    assert repo.migrate_workspace_allocations({}) == {"migrated": int(used is not None)}
    assert repo.migrate_workspace_allocations({}) == {"migrated": 0}
    for name in ("user_scope", "project_scope"):
        scope = repo.summary(identity)[name]
        assert scope["billable_logical_bytes"] == (1000 if used is None else used)
        assert scope["used_inodes"] == (100 if used is None else 5)
    if used is None:
        from backend.repositories.storage_accounting import UsageMeasurement
        resize = repo.reserve(identity, _amount(1200), idempotency_key="legacy-resize")
        resized = repo.commit(identity, resize["reservation_id"], _amount(1200),
                              idempotency_key="legacy-resize-commit")
        aid = resized["allocation_id"]
        assert repo.summary(identity)["user_scope"]["billable_logical_bytes"] == 1000
        repo.publish(identity, UsageMeasurement(
            generation=1, logical_bytes=25, physical_bytes=4096, inodes=2,
            accounting_complete=False, measured_at=datetime.now(timezone.utc), allocation_id=aid,
        ), idempotency_key="legacy-incomplete")
        assert repo.migrate_workspace_allocations({}) == {"migrated": 0}
        assert repo.summary(identity)["user_scope"]["billable_logical_bytes"] == 1000
        repo.publish(identity, UsageMeasurement(
            generation=2, logical_bytes=25, physical_bytes=4096, inodes=2,
            accounting_complete=True, measured_at=datetime.now(timezone.utc), allocation_id=aid,
        ), idempotency_key="legacy-complete")
        assert repo.summary(identity)["user_scope"]["billable_logical_bytes"] == 25


def test_legacy_conflict_does_not_block_other_workspaces():
    from uuid import uuid4

    from backend.exceptions import Conflict
    from backend.repositories.storage_accounting import StorageAccountingRepository

    host = _host()
    project_id, workspace_id = _facts(host)
    repo = StorageAccountingRepository(host.context().data)
    for key in (workspace_id, str(uuid4())):
        _metered_usage(repo, _identity(project_id, key), 1000, 10, key)
    models = host.gateway.declared_v3_models
    allocations = models["StorageAllocation"].rows
    for row in allocations:
        row.update(logical_bytes=1000, inodes=100)
    for scope in models["StorageQuotaScope"].rows:
        scope.update(allocated_logical_bytes=2000, allocated_inodes=200)
    first = min(str(row["id"]) for row in allocations)
    usage = next(row for row in models["StorageUsageCurrent"].rows if str(row["allocation_id"]) == first)
    usage["allocation_id"] = str(uuid4())
    with pytest.raises(Conflict, match="用量与分配不匹配"):
        repo.migrate_workspace_allocations({})
    for row in host.gateway.declared_v3_models["StorageAllocation"].rows:
        assert row["logical_bytes"] == (1000 if str(row["id"]) == first else 0)


def test_storage_quota_exact_limit_allowed_but_next_reservation_rejected() -> None:
    from backend.exceptions import InsufficientUserQuota
    from backend.repositories.storage_accounting import GIB, StorageAccountingRepository
    from backend.services.plugin_api_errors import call_storage_plugin_api
    from src.plugin_sdk.errors import PluginQuotaError

    host = _host()
    project_id, workspace_id = _facts(host, storage_gb="1")
    repository = StorageAccountingRepository(host.context().data)
    first_identity = _identity(project_id, workspace_id)
    _metered_usage(repository, first_identity, 20 * GIB, GIB, "exact-limit")
    assert repository.summary(first_identity)["user_scope"]["quota_state"] == "over_limit"
    second_identity = _identity(project_id, str(host.gateway.next_uuid("workspace-second")))
    with pytest.raises(InsufficientUserQuota) as rejected:
        repository.reserve(second_identity, _amount(1), idempotency_key="reserve-over-limit")
    assert rejected.value.requested == 1 and rejected.value.remaining == 0
    with pytest.raises(PluginQuotaError, match="training storage reserve exceeds quota"):
        call_storage_plugin_api("reserve", lambda: repository.reserve(
            second_identity, _amount(1), idempotency_key="reserve-over-limit-api",
        ))


def test_project_status_recomputes_quota_state_after_pool_limit_decreases() -> None:
    from backend.repositories.storage_accounting import GIB, StorageAccountingRepository

    host = _host()
    project_id, workspace_id = _facts(host, storage_gb="1")
    repository = StorageAccountingRepository(host.context().data)
    _metered_usage(repository, _identity(project_id, workspace_id), GIB, GIB // 2, "decrease")
    pools = host.context().data.repository("UserResourcePool")
    pool = pools.list(DataQuery(
        filters=(DataFilter("user_id", "eq", 7),),
        page_size=1,
    )).records[0]
    pools.update(
        pool.key,
        UpdateRecord({"storage_gb_limit": "0.25"}),
        expected_version=pool.version,
    )

    status = repository.project_status(project_id)
    assert status["user_quota_state"] == "over_limit"
    assert status["project_quota_state"] == "over_limit"
    assert status["writable"] is False


def test_storage_rejects_cross_project_user_and_idempotency_rebinding() -> None:
    from backend.exceptions import Conflict, IDORError
    from backend.repositories.storage_accounting import StorageAccountingRepository

    host = _host()
    project_id, workspace_id = _facts(host, other_project=True)
    repository = StorageAccountingRepository(host.context().data)
    identity = _identity(project_id, workspace_id)
    repository.reserve(identity, _amount(100), idempotency_key="reserve-stable-key")
    with pytest.raises(Conflict, match="幂等键"):
        repository.reserve(identity, _amount(101), idempotency_key="reserve-stable-key")

    projects = host.gateway.declared_v3_models["Project"].rows
    other_project_id = str(next(row["id"] for row in projects if row["owner_user_id"] == 9))
    with pytest.raises(IDORError, match="不属于目标项目"):
        repository.reserve(
            _identity(other_project_id, workspace_id, user_id=7),
            _amount(1),
            idempotency_key="reserve-cross-project",
        )


def test_internal_workspace_publish_still_requires_project_physical_dimensions() -> None:
    from backend.exceptions import ValidationError
    from backend.repositories.storage_accounting import (
        StorageAccountingRepository,
        UsageMeasurement,
    )

    host = _host()
    project_id, workspace_id = _facts(host)
    repository = StorageAccountingRepository(host.context().data)
    with pytest.raises(ValidationError, match="必须包含"):
        repository.publish(
            _identity(project_id, workspace_id),
            UsageMeasurement(
                generation=1,
                logical_bytes=10,
                physical_bytes=None,
                inodes=None,
                accounting_complete=True,
                measured_at=datetime.now(timezone.utc),
            ),
            idempotency_key="internal-physical-required",
        )
    assert host.gateway.declared_v3_models["StorageUsageCurrent"].rows == []


class _FailingLedgerGateway(FakeHostGateway):
    fail_ledger = False

    def call_data(self, repository: str, operation: str, request: object):
        if self.fail_ledger and repository == "StorageUsageLedger" and operation == "create":
            raise RuntimeError("injected ledger failure")
        return super().call_data(repository, operation, request)


def test_storage_ledger_failure_rolls_back_scopes_and_reservation() -> None:
    from backend.repositories.storage_accounting import StorageAccountingRepository

    gateway = _FailingLedgerGateway(plugin_id="training-core")
    host = _host(gateway)
    project_id, workspace_id = _facts(host)
    gateway.fail_ledger = True
    with pytest.raises(RuntimeError, match="injected ledger failure"):
        StorageAccountingRepository(host.context().data).reserve(
            _identity(project_id, workspace_id),
            _amount(100),
            idempotency_key="reserve-ledger-failure",
        )
    assert host.gateway.declared_v3_models["StorageQuotaScope"].rows == []
    assert host.gateway.declared_v3_models["StorageReservation"].rows == []
    assert host.gateway.declared_v3_models["StorageUsageLedger"].rows == []


def test_storage_plugin_api_hooks_forward_exactly_one_payload(monkeypatch) -> None:
    from backend import hooks
    from backend.services import storage_accounting as service

    payload = {"marker": "storage-payload"}
    calls: list[tuple[str, object]] = []

    def record(name: str):
        def handler(value: object) -> dict[str, object]:
            calls.append((name, value))
            return {"operation": name}

        return handler

    for name in ("reserve", "commit", "release", "publish", "summary"):
        monkeypatch.setattr(service, f"api_storage_{name}", record(name))

    assert hooks._api_storage_reserve(payload) == {"operation": "reserve"}
    assert hooks._api_storage_commit(payload) == {"operation": "commit"}
    assert hooks._api_storage_release(payload) == {"operation": "release"}
    assert hooks._api_storage_publish(payload) == {"operation": "publish"}
    assert hooks._api_storage_summary(payload) == {"operation": "summary"}
    assert calls == [
        ("reserve", payload),
        ("commit", payload),
        ("release", payload),
        ("publish", payload),
        ("summary", payload),
    ]


def test_storage_plugin_api_hook_translates_unavailable_without_leaking_detail(
    monkeypatch,
) -> None:
    from backend import hooks
    from backend.exceptions import UpstreamUnavailable
    from backend.services import storage_accounting as service
    from src.plugin_sdk.errors import PluginUnavailableError

    def unavailable(_payload):
        raise UpstreamUnavailable("sensitive storage configuration detail")

    monkeypatch.setattr(service, "api_storage_reserve", unavailable)
    with pytest.raises(PluginUnavailableError) as captured:
        hooks._api_storage_reserve({"marker": "payload"})
    assert captured.value.retryable is True
    assert "sensitive storage configuration detail" not in str(captured.value)


def test_storage_plugin_api_strict_owner_actor_and_unknown_field(monkeypatch) -> None:
    from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context
    from backend.exceptions import IDORError, UnknownFieldError
    from backend.services import storage_accounting as service

    host = _host()
    project_id, workspace_id = _facts(host)
    monkeypatch.setattr(
        service,
        "_require_plugin",
        lambda: SimpleNamespace(
            ctx=SimpleNamespace(
                data=host.context().data,
                users=host.context().users,
            )
        ),
    )
    payload = {
        "owner_plugin_id": "training-workspace",
        "project_id": project_id,
        "user_id": 7,
        "workspace_id": workspace_id,
        "resource_kind": "workspace_volume",
        "logical_bytes": 100,
        "inodes": 10,
        "idempotency_key": "api-reserve-1",
    }
    invocation = create_invocation_context(
        caller_plugin_id="training-workspace",
        target_plugin_id="training-core",
        capability="plugin.api",
        callable_name="training.storage.reserve",
        actor_user_id=7,
    )
    with InvocationContextManager(invocation):
        result = service.api_storage_reserve(payload)
        UUID(result["reservation_id"])
        with pytest.raises(UnknownFieldError):
            service.api_storage_reserve({**payload, "admin": True})
        with pytest.raises(IDORError, match="真实调用方"):
            service.api_storage_reserve({
                **payload,
                "owner_plugin_id": "storage-provider-fixture",
            })

    forged = create_invocation_context(
        caller_plugin_id="training-workspace",
        target_plugin_id="training-core",
        capability="plugin.api",
        callable_name="training.storage.reserve",
        actor_user_id=8,
    )
    with InvocationContextManager(forged):
        with pytest.raises(IDORError, match="最终用户"):
            service.api_storage_reserve({**payload, "idempotency_key": "api-reserve-2"})

    host.context().data.repository("ProjectMember").create(CreateRecord({
        "project_id": project_id,
        "user_id": 9,
        "role": "admin",
    }), idempotency_key="storage-project-admin-9")
    delegated = create_invocation_context(
        caller_plugin_id="training-workspace",
        target_plugin_id="training-core",
        capability="plugin.api",
        callable_name="training.storage.reserve",
        actor_user_id=9,
    )
    delegated_workspace_id = str(host.gateway.next_uuid("workspace-admin-resize"))
    with InvocationContextManager(delegated):
        result = service.api_storage_reserve({
            **payload,
            "workspace_id": delegated_workspace_id,
            "delegated_by_user_id": 9,
            "idempotency_key": "api-reserve-admin",
        })
        UUID(result["reservation_id"])

    non_admin = create_invocation_context(
        caller_plugin_id="training-workspace",
        target_plugin_id="training-core",
        capability="plugin.api",
        callable_name="training.storage.reserve",
        actor_user_id=8,
    )
    with InvocationContextManager(non_admin):
        with pytest.raises(IDORError, match="不是目标项目管理员"):
            service.api_storage_reserve({
                **payload,
                "workspace_id": delegated_workspace_id,
                "delegated_by_user_id": 8,
                "idempotency_key": "api-reserve-non-admin",
            })

    host.gateway.current_user = {
        "id": 10,
        "username": "system-admin",
        "is_superuser": True,
    }
    superuser = create_invocation_context(
        caller_plugin_id="training-workspace",
        target_plugin_id="training-core",
        capability="plugin.api",
        callable_name="training.storage.reserve",
        actor_user_id=10,
    )
    with InvocationContextManager(superuser):
        result = service.api_storage_reserve({
            **payload,
            "workspace_id": str(host.gateway.next_uuid("workspace-superuser-resize")),
            "delegated_by_user_id": 10,
            "idempotency_key": "api-reserve-superuser",
        })
        UUID(result["reservation_id"])



def test_storage_plugin_api_rejects_nonminimal_or_wrong_project_delegation(
    monkeypatch,
) -> None:
    from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context
    from backend.exceptions import IDORError
    from backend.services import storage_accounting as service

    host = _host()
    project_id, workspace_id = _facts(host)
    monkeypatch.setattr(
        service,
        "_require_plugin",
        lambda: SimpleNamespace(ctx=SimpleNamespace(data=host.context().data)),
    )
    other_project = str(host.gateway.next_uuid("another-project"))
    for index, project_ids in enumerate(
        ((), (other_project,), (project_id, other_project)),
    ):
        invocation = create_invocation_context(
            caller_plugin_id="training-workspace",
            target_plugin_id="training-core",
            capability="plugin.api",
            callable_name="training.storage.summary",
            actor_user_id=7,
            project_ids=project_ids,
            delegation_id=f"delegation-{index}",
        )
        with InvocationContextManager(invocation):
            with pytest.raises(IDORError, match="未覆盖目标项目"):
                service.api_storage_summary({
                    "owner_plugin_id": "training-workspace",
                    "project_id": project_id,
                    "user_id": 7,
                    "workspace_id": workspace_id,
                    "resource_kind": "workspace_volume",
                })


def test_background_workspace_publish_without_allocation_remains_rejected(
    monkeypatch,
) -> None:
    from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context
    from backend.exceptions import IDORError
    from backend.services import storage_accounting as service

    host = _host()
    project_id, workspace_id = _facts(host)
    monkeypatch.setattr(
        service,
        "_require_plugin",
        lambda: SimpleNamespace(ctx=SimpleNamespace(data=host.context().data)),
    )
    invocation = create_invocation_context(
        caller_plugin_id="training-workspace",
        target_plugin_id="training-core",
        capability="plugin.api",
        callable_name="training.storage.publish",
    )
    with InvocationContextManager(invocation):
        with pytest.raises(IDORError, match="必须绑定 allocation_id"):
            service.api_storage_publish({
                "owner_plugin_id": "training-workspace",
                "project_id": project_id,
                "user_id": 7,
                "workspace_id": workspace_id,
                "resource_kind": "workspace_volume",
                "generation": 1,
                "logical_bytes": 1,
                "physical_bytes": 1,
                "inodes": 1,
                "accounting_complete": True,
                "measured_at": datetime.now(timezone.utc).isoformat(),
                "idempotency_key": "background-publish-no-allocation",
            })


@pytest.mark.django_db(transaction=True)
def test_storage_live_plugin_database_rolls_back_all_rows_when_ledger_fails(monkeypatch) -> None:
    import backend
    from backend.repositories.storage_accounting import StorageAccountingRepository

    data = backend._get_plugin().ctx.data
    data.repository("UserResourcePool").create(CreateRecord({
        "user_id": 7,
        "total_gpu_hours_per_month": "10",
        "cpu_cores_limit": 4,
        "cpu_model": "x86",
        "memory_gb_limit": "8",
        "storage_gb_limit": "1",
        "runner_kind_limit": "docker",
        "used_this_cycle": "0",
        "reserved_this_cycle": "0",
    }), idempotency_key="live-storage-pool-7")
    project = data.repository("Project").create(CreateRecord({
        "name": "live-storage-project",
        "slug": "live-storage-project",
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
    }), idempotency_key="live-storage-project-7")
    identity = _identity(
        str(project.key.id),
        "00000000-0000-4000-8000-000000000007",
    )

    def fail_ledger(*args, **kwargs):
        raise RuntimeError("live ledger failure")

    monkeypatch.setattr(StorageAccountingRepository, "_write_ledgers", fail_ledger)
    with pytest.raises(RuntimeError, match="live ledger failure"):
        StorageAccountingRepository(data).reserve(
            identity,
            _amount(1024),
            idempotency_key="live-storage-reserve-failure",
        )
    assert data.repository("StorageQuotaScope").list(DataQuery(page_size=10)).total == 0
    assert data.repository("StorageReservation").list(DataQuery(page_size=10)).total == 0
    assert data.repository("StorageUsageLedger").list(DataQuery(page_size=10)).total == 0


@pytest.mark.django_db(transaction=True)
def test_storage_live_database_serializes_competing_user_and_project_reservations() -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from uuid import uuid4

    import backend
    from django.db import close_old_connections

    from src.apps.core.plugin_services.contracts import PluginInvocationIdentity
    from src.apps.plugin.core.manifest_v2 import normalize_api_v2_data_contract
    from src.apps.plugin.core.plugin_data import PluginDataGateway
    from backend.exceptions import Conflict
    from backend.repositories.storage_accounting import GIB, StorageAccountingRepository
    from src.plugin_sdk.data import DataClient
    from training_core_manifest_utils import effective_manifest

    data = backend._get_plugin().ctx.data
    data.repository("UserResourcePool").create(CreateRecord({
        "user_id": 7,
        "total_gpu_hours_per_month": "10",
        "cpu_cores_limit": 4,
        "cpu_model": "x86",
        "memory_gb_limit": "8",
        "storage_gb_limit": "1",
        "runner_kind_limit": "docker",
        "used_this_cycle": "0",
        "reserved_this_cycle": "0",
    }), idempotency_key="live-concurrent-pool-7")
    project = data.repository("Project").create(CreateRecord({
        "name": "live-concurrent-project",
        "slug": "live-concurrent-project",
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
    }), idempotency_key="live-concurrent-project-7")
    project_id = str(project.key.id)
    contract = normalize_api_v2_data_contract({
        "api_version": 2,
        "database_models": effective_manifest()["database_models"],
    })
    barrier = Barrier(2)

    def competing_reserve(index: int) -> str:
        close_old_connections()
        identity = PluginInvocationIdentity(
            caller_plugin_id="training-core",
            final_user_id=7,
            project_ids=(project_id,),
            invocation_id=str(uuid4()),
            source="worker",
        )
        gateway = PluginDataGateway(
            plugin_id="training-core",
            identity=identity,
            grants=contract.plugin_models,
        )

        class _Gateway:
            def call_data(self, repository, operation, request):
                return gateway.call(repository, operation, request)

        repository = StorageAccountingRepository(DataClient(_Gateway()))
        barrier.wait(timeout=5)
        try:
            repository.reserve(
                _identity(
                    project_id,
                    f"00000000-0000-4000-8000-{index:012d}",
                    owner="training-core",
                ),
                _amount(700 * 1024 * 1024),
                idempotency_key=f"live-competing-reserve-{index}",
            )
        except Conflict:
            return "rejected"
        finally:
            close_old_connections()
        return "accepted"

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = sorted(executor.map(competing_reserve, (1, 2)))
    assert results == ["accepted", "rejected"]
    scopes = data.repository("StorageQuotaScope").list(DataQuery(
        filters=(DataFilter("scope_key", "eq", "user:7"),),
        page_size=1,
    ))
    assert scopes.total == 1
    row = scopes.records[0]
    assert int(row.fields["reserved_logical_bytes"]) == 700 * 1024 * 1024
    assert int(row.fields["reserved_logical_bytes"]) <= GIB


def _summary_live_pool(data, user_id, limit):
    return data.repository("UserResourcePool").create(CreateRecord({
        "user_id": user_id, "storage_gb_limit": str(limit), "total_gpu_hours_per_month": "10",
        "cpu_cores_limit": 4, "cpu_model": "x86", "memory_gb_limit": "8",
        "runner_kind_limit": "docker", "used_this_cycle": "0", "reserved_this_cycle": "0",
    }), idempotency_key=f"summary-live-pool-{user_id}")


def _summary_live_project(data, owner, budget_source, label):
    return data.repository("Project").create(CreateRecord({
        "name": label, "slug": label, "description": "", "owner_user_id": owner,
        "group_id": None, "budget_source_user_id": budget_source, "pool_total_gpu_hours": "10",
        "pool_used_gpu_hours": "0", "pool_reserved_gpu_hours": "0", "archived": False,
        "over_committed": False, "default_image": "", "created_by_id": owner,
    }), idempotency_key=f"summary-live-project-{label}")


def _ledger_snapshot(data):
    return {name: data.repository(name).list(DataQuery(ordering=(), page_size=10)).records for name in (
        "StorageQuotaScope", "StorageReservation", "StorageAllocation", "StorageUsageCurrent", "StorageUsageLedger")}


@pytest.mark.django_db(transaction=True)
def test_live_summary_uses_current_user_pool_and_project_budget_without_ledger_writes():
    import backend
    from backend.exceptions import UpstreamUnavailable, IDORError
    from backend.repositories.storage_accounting import GIB, StorageAccountingRepository, UsageMeasurement
    from backend.repositories.project_management import ProjectManagementRepository

    data = backend._get_plugin().ctx.data
    assert StorageAccountingRepository(data).migrate_workspace_allocations({}) == {"migrated": 0}
    _summary_live_pool(data, 3, 40)
    _summary_live_pool(data, 7, 50)
    member_project = _summary_live_project(data, 7, 3, "member-storage")
    admin_project = _summary_live_project(data, 7, 7, "admin-storage")
    member_project_id = str(member_project.key.id)
    data.repository("ProjectMember").create(CreateRecord({"project_id": member_project_id, "user_id": 3, "role": "member"}),
        idempotency_key="summary-live-member-3")
    member = _identity(member_project_id, "00000000-0000-4000-8000-000000000003", user_id=3)
    admin = _identity(str(admin_project.key.id), "00000000-0000-4000-8000-000000000007", user_id=7)
    repo = StorageAccountingRepository(data)
    pools = ProjectManagementRepository(data)
    assert repo.summary(member)["user_scope"] is None and repo.summary(admin)["project_scope"] is None
    assert not _ledger_snapshot(data)["StorageQuotaScope"]
    for identity, amount, label in ((member, 40*GIB, "member"), (admin, 50*GIB, "admin")):
        _metered_usage(repo, identity, amount, amount, label)
    before = _ledger_snapshot(data)
    for identity in (member, admin):
        assert repo.summary(identity)["user_scope"]["quota_state"] == "over_limit"
    previous, current = pools.update_user_pool(user_id=3, changes={"storage_gb_limit": "41"}, actor_user_id=7)
    assert current.version == previous.version + 1
    previous, current = pools.update_user_pool(user_id=7, changes={"storage_gb_limit": "100"}, actor_user_id=7)
    assert current.version == previous.version + 1
    assert repo.summary(member)["user_scope"]["logical_bytes_limit"] == 41*GIB
    assert repo.summary(member)["project_scope"]["logical_bytes_limit"] == 41*GIB
    assert repo.summary(admin)["user_scope"]["logical_bytes_limit"] == 100*GIB
    assert repo.summary(admin)["project_scope"]["logical_bytes_limit"] == 100*GIB
    assert repo.summary(member)["user_scope"]["remaining_logical_bytes"] == GIB
    assert repo.summary(admin)["project_scope"]["remaining_logical_bytes"] == 50*GIB
    assert repo.summary(member)["user_scope"]["quota_state"] == "within_limit"
    assert repo.summary(admin)["project_scope"]["quota_state"] == "within_limit"
    project = data.repository("Project").get(key=member_project.key)
    data.repository("Project").update(project.key, UpdateRecord({"budget_source_user_id": 7}), expected_version=project.version)
    split = repo.summary(member)
    assert split["user_scope"]["logical_bytes_limit"] == 41*GIB
    assert split["project_scope"]["logical_bytes_limit"] == 100*GIB
    with pytest.raises(IDORError):
        repo.summary(_identity(member_project_id, member.workspace_id, user_id=3, owner="external-owner"))
    with pytest.raises(IDORError):
        repo.summary(_identity(member_project_id, member.workspace_id, user_id=9))
    pools.update_user_pool(user_id=3, changes={"storage_gb_limit": "39"}, actor_user_id=7)
    reduced = repo.summary(member)
    assert reduced["user_scope"]["quota_state"] == "over_limit" and reduced["user_scope"]["remaining_logical_bytes"] == 0
    assert reduced["project_scope"]["quota_state"] == "within_limit"
    pools.update_user_pool(user_id=3, changes={"storage_gb_limit": "0"}, actor_user_id=7)
    with pytest.raises(UpstreamUnavailable):
        repo.summary(member)
    assert _ledger_snapshot(data) == before
    pools.update_user_pool(user_id=3, changes={"storage_gb_limit": "41"}, actor_user_id=7)
    repo.publish(member, UsageMeasurement(generation=2, logical_bytes=1, physical_bytes=1, inodes=1,
        accounting_complete=False, measured_at=datetime.now(timezone.utc)), idempotency_key="canonical-incomplete")
    incomplete_before = _ledger_snapshot(data)
    pools.update_user_pool(user_id=3, changes={"storage_gb_limit": "60"}, actor_user_id=7)
    summary = repo.summary(member)
    assert summary["user_scope"]["quota_state"] == "accounting_incomplete"
    assert summary["project_scope"]["quota_state"] == "accounting_incomplete"
    assert summary["freshness"]["state"] == "incomplete"
    assert _ledger_snapshot(data) == incomplete_before


def test_summary_detects_version_change_between_snapshots_and_retries(monkeypatch):
    from backend.repositories.storage_accounting import StorageAccountingRepository
    from backend.exceptions import Conflict

    host = _host()
    project_id, workspace_id = _facts(host)
    repo = StorageAccountingRepository(host.context().data)
    identity = _identity(project_id, workspace_id)
    original = StorageAccountingRepository._summary_snapshot
    count = []
    def once_changed(self, transaction, target):
        result = original(self, transaction, target)
        count.append(len(count)+1)
        if len(count) == 2:
            project, users, projects, user_scope, project_scope, usage = result
            return project, (users[0], users[1], users[2] + 1), projects, user_scope, project_scope, usage
        return result
    monkeypatch.setattr(StorageAccountingRepository, "_summary_snapshot", once_changed)
    assert repo.summary(identity)["user_scope"] is None
    assert len(count) == 4
    assert not _scope_rows(host)
    count.clear()
    def always_changed(self, transaction, target):
        result = original(self, transaction, target)
        count.append(1)
        project, users, projects, user_scope, project_scope, usage = result
        return project, (users[0], users[1], users[2] + len(count)), projects, user_scope, project_scope, usage
    monkeypatch.setattr(StorageAccountingRepository, "_summary_snapshot", always_changed)
    with pytest.raises(Conflict, match="并发冲突"):
        repo.summary(identity)
    assert len(count) == 6 and not _scope_rows(host)


@pytest.mark.django_db(transaction=True)
def test_live_summary_remains_consistent_during_concurrent_canonical_update(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from uuid import uuid4
    from django.db import close_old_connections
    import backend
    from backend.repositories.storage_accounting import GIB, StorageAccountingRepository
    from backend.repositories.project_management import ProjectManagementRepository
    from src.apps.core.plugin_services.contracts import PluginInvocationIdentity
    from src.apps.plugin.core.manifest_v2 import normalize_api_v2_data_contract
    from src.apps.plugin.core.plugin_data import PluginDataGateway
    from src.plugin_sdk.data import DataClient
    from training_core_manifest_utils import effective_manifest

    data = backend._get_plugin().ctx.data
    _summary_live_pool(data, 7, 40)
    project = _summary_live_project(data, 7, 7, "summary-concurrent-project")
    project_id = str(project.key.id)
    identity = _identity(project_id, "00000000-0000-4000-8000-000000000009")
    _metered_usage(StorageAccountingRepository(data), identity, 40*GIB, 40*GIB, "concurrent")
    before = _ledger_snapshot(data)
    contract = normalize_api_v2_data_contract({"api_version": 2, "database_models": effective_manifest()["database_models"]})
    snapshot_read = Event()
    update_attempted = Event()
    updated = Event()
    original = StorageAccountingRepository._summary_snapshot
    counter = []
    def coordinate(self, transaction, target):
        result = original(self, transaction, target)
        counter.append(1)
        if len(counter) == 1:
            snapshot_read.set()
            assert update_attempted.wait(5)
        return result
    monkeypatch.setattr(StorageAccountingRepository, "_summary_snapshot", coordinate)
    def client():
        gateway = PluginDataGateway(plugin_id="training-core", identity=PluginInvocationIdentity(
            caller_plugin_id="training-core", final_user_id=7, project_ids=(project_id,),
            invocation_id=str(uuid4()), source="worker"), grants=contract.plugin_models)
        class Gateway:
            def call_data(self, repository, operation, request):
                return gateway.call(repository, operation, request)
        return DataClient(Gateway())
    def reader():
        close_old_connections()
        try:
            repo = StorageAccountingRepository(client())
            first = repo.summary(identity)
            assert updated.wait(10)
            second = repo.summary(identity)
            return first, second
        finally:
            close_old_connections()
    def writer():
        close_old_connections()
        try:
            assert snapshot_read.wait(5)
            repo = ProjectManagementRepository(client())
            update_attempted.set()
            repo.update_user_pool(user_id=7, changes={"storage_gb_limit": "41"}, actor_user_id=7)
            updated.set()
        finally:
            close_old_connections()
    with ThreadPoolExecutor(max_workers=2) as executor:
        read = executor.submit(reader)
        write = executor.submit(writer)
        first, second = read.result(timeout=20)
        write.result(timeout=20)
    assert first["user_scope"]["logical_bytes_limit"] == first["project_scope"]["logical_bytes_limit"]
    assert first["user_scope"]["logical_bytes_limit"] in {40*GIB, 41*GIB}
    assert second["user_scope"]["logical_bytes_limit"] == second["project_scope"]["logical_bytes_limit"] == 41*GIB
    assert second["user_scope"]["remaining_logical_bytes"] == GIB
    assert _ledger_snapshot(data) == before


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('legacy_released', [False, True])
def test_workspace_destroyed_zero_keeps_unrelated_usage_and_fences_late_reports(legacy_released):
    import backend
    from backend.repositories.storage_accounting import StorageAccountingRepository, UsageMeasurement
    from backend.exceptions import Conflict, IDORError
    from uuid import uuid4
    data = backend._get_plugin().ctx.data
    _summary_live_pool(data, 7, 40)
    project = _summary_live_project(data, 7, 7, 'terminal-zero-project')
    pid = str(project.key.id)
    target = _identity(pid, str(uuid4()))
    control = _identity(pid, str(uuid4()))
    repo = StorageAccountingRepository(data)
    def seed(identity, label, logical, physical):
        reserved = repo.reserve(identity, _amount(1000), idempotency_key='terminal-reserve-' + label)
        committed = repo.commit(identity, reserved['reservation_id'], _amount(1000), idempotency_key='terminal-commit-' + label)
        aid = committed['allocation_id']
        repo.publish(identity, UsageMeasurement(generation=1, logical_bytes=logical, physical_bytes=physical, inodes=5,
            accounting_complete=True, measured_at=datetime.now(timezone.utc), allocation_id=aid), idempotency_key='terminal-publish-' + label)
        return reserved['reservation_id'], aid
    rid, aid = seed(target, 'target', 50, 80)
    _, other = seed(control, 'control', 25, 40)
    _summary_live_pool(data, 9, 40)
    unrelated_project = _summary_live_project(data, 9, 9, 'terminal-unrelated-project')
    unrelated = _identity(str(unrelated_project.key.id), str(uuid4()), user_id=9)
    seed(unrelated, 'unrelated', 17, 31)
    unrelated_before = repo.summary(unrelated)
    if legacy_released:
        repo.release(target, rid, idempotency_key='terminal-release-target')
        assert repo.summary(target)['user_scope']['unallocated_logical_bytes'] == 75
    zero = UsageMeasurement(generation=2, logical_bytes=0, physical_bytes=0, inodes=0,
        accounting_complete=True, measured_at=datetime.now(timezone.utc), allocation_id=aid)
    with pytest.raises(IDORError):
        repo.publish_workspace_destroyed(target, zero, reservation_id=rid, allocation_id=other, idempotency_key='terminal-wrong-allocation')
    result = repo.publish_workspace_destroyed(target, zero, reservation_id=rid, allocation_id=aid, idempotency_key='terminal-delete-target')
    assert result['accepted'] and not result['stale']
    if not legacy_released:
        repo.release(target, rid, idempotency_key='terminal-release-target')
    replay = repo.publish_workspace_destroyed(target, zero, reservation_id=rid, allocation_id=aid, idempotency_key='terminal-delete-target')
    assert replay['replayed'] and replay['accepted']
    scopes = repo.summary(target)
    for name in ('user_scope','project_scope'):
        assert scopes[name]['allocated_logical_bytes'] == 0
        assert scopes[name]['unallocated_logical_bytes'] == 25
        assert scopes[name]['billable_logical_bytes'] == 25
        assert scopes[name]['physical_bytes'] == 40
    usage = data.repository('StorageUsageCurrent').list(DataQuery(filters=(DataFilter('workspace_id','eq',target.workspace_id),), page_size=1)).records[0]
    assert usage.fields['allocation_id'] is None and usage.fields['generation'] == 2
    assert all(usage.fields[k] == 0 for k in ('logical_bytes','physical_bytes','inodes','charged_logical_bytes','charged_inodes'))
    late = repo.publish(target, UsageMeasurement(generation=1, logical_bytes=50, physical_bytes=80, inodes=5,
        accounting_complete=True, measured_at=datetime.now(timezone.utc), allocation_id=aid), idempotency_key='terminal-late-old')
    assert late['stale'] and not late['accepted']
    with pytest.raises(Conflict):
        repo.publish(target, UsageMeasurement(generation=3, logical_bytes=50, physical_bytes=80, inodes=5,
            accounting_complete=True, measured_at=datetime.now(timezone.utc), allocation_id=aid), idempotency_key='terminal-late-future')
    assert repo.summary(target)['user_scope']['unallocated_logical_bytes'] == 25
    unrelated_after = repo.summary(unrelated)
    for scope in ('user_scope', 'project_scope'):
        for field in ('allocated_logical_bytes', 'unallocated_logical_bytes', 'billable_logical_bytes', 'physical_bytes'):
            assert unrelated_before[scope][field] == unrelated_after[scope][field]
    other_usage = data.repository('StorageUsageCurrent').list(DataQuery(
        filters=(DataFilter('workspace_id','eq',unrelated.workspace_id),), page_size=1)).records[0]
    assert other_usage.fields['logical_bytes'] == 17 and other_usage.fields['physical_bytes'] == 31


def test_workspace_destroyed_api_requires_background_caller_and_exact_retained_receipt(monkeypatch):
    from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context
    from backend.services import storage_accounting as service
    from backend.repositories.storage_accounting import StorageAccountingRepository
    from backend.exceptions import IDORError
    from uuid import uuid4
    host = _host()
    pid, wid = _facts(host)
    data = host.context().data
    repo = StorageAccountingRepository(data)
    identity = _identity(pid, wid)
    reserved = repo.reserve(identity, _amount(1000), idempotency_key='receipt-reserve')
    committed = repo.commit(identity,reserved['reservation_id'],_amount(1000),idempotency_key='receipt-commit')
    rid, aid = reserved['reservation_id'], committed['allocation_id']
    oid = str(uuid4())
    payload = {'owner_plugin_id':'training-workspace','project_id':pid,'user_id':7,'workspace_id':wid,
        'resource_kind':'workspace_volume','allocation_id':aid,'generation':1,'logical_bytes':0,'physical_bytes':0,'inodes':0,
        'accounting_complete':True,'measured_at':datetime.now(timezone.utc).isoformat(),
        'idempotency_key':f'workspace-storage-destroyed:{oid}',
        'deletion_receipt':{'operation_id':oid,'reservation_id':rid,'volume_ref':f'workspace-volume://{wid}'}}
    state = {'approved':False}
    def call(plugin, api, request):
        assert (plugin,api) == ('training-workspace','workspace.storage.deletion_receipt')
        assert request == {key:payload[key] for key in ('workspace_id','project_id','user_id','allocation_id','generation','measured_at')} | payload['deletion_receipt']
        return {**request,'confirmed':state['approved']}
    monkeypatch.setattr(service,'_require_plugin',lambda: SimpleNamespace(ctx=SimpleNamespace(data=data),call_plugin_api=call))
    def context(actor=None):
        return InvocationContextManager(create_invocation_context(caller_plugin_id='training-workspace',target_plugin_id='training-core',capability='plugin.api',callable_name='training.storage.publish',actor_user_id=actor))
    with context(7):
        with pytest.raises(IDORError): service.api_storage_publish(payload)
    with InvocationContextManager(create_invocation_context(caller_plugin_id='training-core',
            target_plugin_id='training-core', capability='plugin.api', callable_name='training.storage.publish')):
        with pytest.raises(IDORError):
            service.api_storage_publish(payload)
    with context():
        with pytest.raises(IDORError): service.api_storage_publish(payload)
        state['approved'] = True
        with pytest.raises(IDORError): service.api_storage_publish({**payload,'logical_bytes':1})
        assert service.api_storage_publish(payload)['accepted'] is True
        assert service.api_storage_publish(payload)['replayed'] is True


@pytest.mark.parametrize("value", [None, "0", "-1"])
def test_storage_unconfigured_fails_closed_with_stable_safe_code(value):
    from backend.repositories.storage_accounting import _quota_bytes
    from backend.services.plugin_api_errors import call_storage_plugin_api
    from src.plugin_sdk.errors import PluginUnavailableError

    with pytest.raises(PluginUnavailableError) as captured:
        call_storage_plugin_api("reserve", lambda: _quota_bytes(value))
    assert captured.value.code == "PLUGIN_QUOTA_UNCONFIGURED"
    assert captured.value.retryable is False
    assert captured.value.details == {}
