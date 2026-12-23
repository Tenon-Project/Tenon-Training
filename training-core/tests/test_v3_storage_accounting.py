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
    assert summary["user_scope"]["allocated_logical_bytes"] == 1000
    assert summary["user_scope"]["unallocated_logical_bytes"] == 0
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
    assert scopes["user:7"]["reserved_logical_bytes"] == 500
    replacement = repository.commit(
        identity, resized["reservation_id"], _amount(1500), idempotency_key="commit-resize",
    )
    assert replacement["allocation_id"] != old["allocation_id"]
    summary = repository.summary(identity)
    assert summary["user_scope"]["allocated_logical_bytes"] == 1500
    assert summary["user_scope"]["reserved_logical_bytes"] == 0

    old_release = repository.release(
        identity, initial["reservation_id"], idempotency_key="release-old-resize",
    )
    assert old_release["state"] == "released"
    assert repository.summary(identity)["user_scope"]["allocated_logical_bytes"] == 1500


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


def test_storage_quota_exact_limit_allowed_but_next_reservation_rejected() -> None:
    from backend.exceptions import InsufficientUserQuota
    from backend.repositories.storage_accounting import GIB, StorageAccountingRepository
    from backend.services.plugin_api_errors import call_storage_plugin_api
    from src.plugin_sdk.errors import PluginQuotaError

    host = _host()
    project_id, workspace_id = _facts(host, storage_gb="1")
    repository = StorageAccountingRepository(host.context().data)
    first_identity = _identity(project_id, workspace_id)
    repository.reserve(first_identity, _amount(GIB), idempotency_key="reserve-exact-limit")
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
    repository.reserve(
        _identity(project_id, workspace_id),
        _amount(GIB // 2),
        idempotency_key="reserve-before-limit-decrease",
    )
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
