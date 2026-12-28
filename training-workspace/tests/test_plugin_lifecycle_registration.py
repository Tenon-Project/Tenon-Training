from __future__ import annotations

from types import SimpleNamespace

import pytest
from src.plugin_sdk.testing import FakeHost


def _ctx():
    host = FakeHost(plugin_id="training-workspace")
    host.declare_model(
        "Dummy",
        fields={"id": "uuid"},
        operations=("get",),
        readable_fields=("id",),
        writable_fields=(),
        filters={},
        ordering=(),
    )
    return SimpleNamespace(data=host.context().data)


def test_plugin_registers_bounded_maintenance_workers_and_runtime_event_handler(monkeypatch):
    import backend

    from backend import (
        TrainingWorkspace,
        deploy_key_migration_terminal_failure_handler,
        deploy_key_migration_worker_handler,
        extension_reconcile_worker_handler,
        image_migration_worker_handler,
        maintenance_worker_handler,
        operation_worker_handler,
        operation_worker_terminal_failure_handler,
        runtime_renewal_dispatch_worker_handler,
        runtime_renewal_worker_handler,
        runtime_event_handler,
        stop_notice_worker_handler,
        storage_accounting_worker_handler,
        storage_governance_worker_handler,
        storage_recovery_probe_worker_handler,
        storage_recovery_usage_worker_handler,
        traffic_usage_worker_handler,
        training_submission_terminal_failure_handler,
        training_submission_worker_handler,
    )

    plugin = TrainingWorkspace()
    handlers = []
    terminal_failure_handlers = []
    runtime_event_handlers = []
    timeouts = {}

    def register(task_type, handler, timeout_seconds=None):
        handlers.append((task_type, handler))
        timeouts[task_type] = timeout_seconds

    monkeypatch.setattr(
        plugin,
        "host_register_worker_handler",
        register,
    )
    monkeypatch.setattr(
        plugin,
        "host_register_worker_terminal_failure_handler",
        lambda task_type, handler: terminal_failure_handlers.append(
            (task_type, handler)
        ),
    )
    monkeypatch.setattr(
        backend,
        "workspace_runtime_host",
        lambda owner: SimpleNamespace(
            register_event_handler=runtime_event_handlers.append
        ),
    )

    plugin.on_load()

    expected_handlers = [
        ("training_workspace.maintenance", maintenance_worker_handler),
        ("training_workspace.operation", operation_worker_handler),
        (
            "training_workspace.deploy_key_migration",
            deploy_key_migration_worker_handler,
        ),
        (
            "training_workspace.runtime_renewal_dispatch",
            runtime_renewal_dispatch_worker_handler,
        ),
        ("training_workspace.runtime_renewal", runtime_renewal_worker_handler),
        ("training_workspace.image_migration", image_migration_worker_handler),
        (
            "training_workspace.stop_notice",
            stop_notice_worker_handler,
        ),
        (
            "training_workspace.training_submission",
            training_submission_worker_handler,
        ),
        ("training_workspace.traffic_usage", traffic_usage_worker_handler),
        (
            "training_workspace.storage_governance",
            storage_governance_worker_handler,
        ),
        (
            "training_workspace.storage_accounting",
            storage_accounting_worker_handler,
        ),
        ("training_workspace.storage_recovery_probe", storage_recovery_probe_worker_handler),
        ("training_workspace.storage_recovery_usage", storage_recovery_usage_worker_handler),
        (
            "training_workspace.extension.reconcile",
            extension_reconcile_worker_handler,
        ),
    ]
    registered = dict(handlers)
    extra_handlers = {
        'training_workspace.environment', 'training_workspace.environment_legacy',
        'training_workspace.environment_preview',
        'training_workspace.environment_preview_operation', 'training_workspace.environment_preview_renewal',
        'training_workspace.scm_membership', 'training_workspace.scm_project_membership',
        'training_workspace.scm_membership_reconcile', 'training_workspace.capability_cleanup',
        'training_workspace.capability_orphan_cleanup', 'training_workspace.runtime_start_cleanup',
    }
    assert len(handlers) == len(registered)
    assert set(registered) == set(dict(expected_handlers)) | extra_handlers
    for task, handler in expected_handlers:
        assert registered[task] is handler
    assert all(callable(registered[task]) for task in extra_handlers)
    assert timeouts["training_workspace.environment_preview"] is None
    assert timeouts["training_workspace.environment_preview_operation"] == 300
    assert timeouts["training_workspace.environment_preview_renewal"] == 60
    assert timeouts["training_workspace.operation"] == 300
    assert terminal_failure_handlers == [
        (
            "training_workspace.operation",
            operation_worker_terminal_failure_handler,
        ),
        (
            "training_workspace.deploy_key_migration",
            deploy_key_migration_terminal_failure_handler,
        ),
        (
            "training_workspace.training_submission",
            training_submission_terminal_failure_handler,
        ),
    ]
    assert runtime_event_handlers == [runtime_event_handler]


def test_training_submission_enqueue_freezes_worker_task_contract():
    import backend

    calls = []

    class Plugin:
        def host_enqueue_task(self, queue, task_type, payload, *, idempotency_key):
            calls.append((queue, task_type, payload, idempotency_key))

    backend._enqueue_training_submission(Plugin(), {
        "operation_id": "11111111-1111-4111-8111-111111111111",
        "workspace_id": "22222222-2222-4222-8222-222222222222",
        "attempt": 3,
        "state": "pending",
    })

    assert calls == [(
        "default",
        "training_workspace.training_submission",
        {
            "operation_id": "11111111-1111-4111-8111-111111111111",
            "workspace_id": "22222222-2222-4222-8222-222222222222",
            "attempt": 3,
        },
        "workspace-training-submission:11111111-1111-4111-8111-111111111111:3",
    )]


def test_maintenance_worker_uses_configured_recovery_retention_and_delete_port(
    monkeypatch,
):
    import backend
    from backend.services import maintenance

    calls = []

    class Plugin:
        ctx = _ctx()

        @staticmethod
        def host_call_scm_provider(operation, payload):
            return (operation, payload)

        @staticmethod
        def host_delete_secret(secret_ref):
            return secret_ref

        def host_get_system_audit_user_id(self):
            return 9001

        def delete_runtime_recovery_point(self, value):
            calls.append(("delete", value))
            return {
                "workspace_id": value["workspace_id"],
                "volume_ref": value["volume_ref"],
                "recovery_ref": value["recovery_ref"],
                "deleted": True,
            }

        def write_audit(self, user, action, module, content):
            calls.append(("audit", user, action, module, content))

        def get_setting(self, key, default=None):
            return {
                "recovery_retention_days": 45,
                "recovery_keep_versions": 5,
            }.get(key, default)

    class Service:
        def __init__(self, database, **kwargs):
            calls.append((database, kwargs))

        def run(self, **kwargs):
            calls.append(kwargs)
            calls[0][1]["delete_recovery_point"]({
                "workspace_id": "workspace",
                "volume_ref": "workspace-volume://workspace",
                "recovery_ref": "workspace-recovery://workspace/recovery",
            })
            return {"ok": True}

    plugin = Plugin()
    runtime_host = SimpleNamespace(
        resolve_runtime_lease=object(),
        resolve_runtime_absence=object(),
        delete_recovery_point=plugin.delete_runtime_recovery_point,
    )
    monkeypatch.setattr(backend, "get_plugin", lambda plugin_id: plugin)
    monkeypatch.setattr(backend, "workspace_runtime_host", lambda owner: runtime_host)
    monkeypatch.setattr(
        maintenance,
        "WorkspaceMaintenanceService",
        Service,
    )

    assert backend.maintenance_worker_handler({}) == {"ok": True}
    from backend.repositories import WorkspaceMaintenanceRepository

    assert type(calls[0][0]) is WorkspaceMaintenanceRepository
    assert calls[0][1]["resolve_runtime_absence"] is runtime_host.resolve_runtime_absence
    assert calls[1]["recovery_retention_seconds"] == 45 * 86400
    assert calls[1]["recovery_keep_versions"] == 5
    assert calls[2][0] == "delete"
    assert calls[3][0:4] == (
        "audit",
        9001,
        "training.workspace.recovery.deleted",
        "TrainingWorkspace",
    )


def test_stop_notice_worker_dispatches_active_lease_and_audits_delivery(
    monkeypatch,
):
    """活动 lease 被映射为完整 Runtime stop_notice 请求。"""
    import json

    import backend

    calls: list[tuple[object, ...]] = []
    workspace_id = "123e4567-e89b-12d3-a456-426614174020"
    lease_id = "123e4567-e89b-12d3-a456-426614174021"

    class Plugin:
        """记录 stop_notice 端口调用的测试插件。"""

        ctx = SimpleNamespace(data=None)

        def host_get_system_audit_user_id(self):
            """返回系统审计用户。"""
            return 9001

        def write_audit(self, user, action, module, content):
            """记录结构化审计。"""
            calls.append(("audit", user, action, module, json.loads(content)))

    import backend.repositories.stop_notice as notice_repository
    monkeypatch.setattr(notice_repository, "current_automatic_stop_notice", lambda *args, **kwargs: True)

    runtime_host = SimpleNamespace(
        resolve_runtime_lease=lambda candidate_workspace_id: {
            "workspace_id": workspace_id,
            "lease_id": lease_id,
            "fencing_epoch": 8,
            "placement_version": 3,
            "active": True,
            "expires_at": "2026-07-17T16:05:00+00:00",
        }
        if candidate_workspace_id == workspace_id
        else pytest.fail("unexpected workspace"),
        notify_stop_imminent=lambda request: calls.append(("notify", request))
        or {"notified": True},
    )
    monkeypatch.setattr(backend, "get_plugin", lambda plugin_id: Plugin())
    monkeypatch.setattr(backend, "workspace_runtime_host", lambda owner: runtime_host)
    payload = {
        "workspace_id": workspace_id,
        "project_id": "123e4567-e89b-12d3-a456-426614174022",
        "expected_version": 9,
        "reason": "max_runtime",
        "countdown_seconds": 120,
        "idempotency_key": f"workspace-stop-notice:{workspace_id}:9",
        "request_id": "123e4567-e89b-12d3-a456-426614174023",
    }

    assert backend.stop_notice_worker_handler(payload) == {
        "notified": True,
        "workspace_id": workspace_id,
    }
    assert calls[0] == (
        "notify",
        {
            "request_id": payload["request_id"],
            "idempotency_key": payload["idempotency_key"],
            "workspace_id": workspace_id,
            "lease_id": lease_id,
            "fencing_epoch": 8,
            "placement_version": 3,
            "reason": "max_runtime",
            "countdown_seconds": 120,
        },
    )
    assert calls[1] == (
        "audit",
        9001,
        "training.workspace.stop_notice_dispatched",
        "TrainingWorkspace",
        {
            "countdown_seconds": 120,
            "notified": True,
            "outcome": "delivered",
            "reason": "max_runtime",
            "workspace_id": workspace_id,
        },
    )


def test_stop_notice_worker_skips_inactive_lease_without_dispatch(monkeypatch):
    """失效 lease 不触发 Runtime 调用，且以 best-effort 结果结束。"""
    import json

    import backend

    audits: list[tuple[str, dict[str, object]]] = []

    class Plugin:
        """返回 inactive lease 的测试插件。"""

        def host_get_system_audit_user_id(self):
            """返回系统审计用户。"""
            return 9001

        def write_audit(self, user, action, module, content):
            """记录跳过审计。"""
            audits.append((action, json.loads(content)))

    runtime_host = SimpleNamespace(
        resolve_runtime_lease=lambda workspace_id: {
            "workspace_id": workspace_id,
            "lease_id": None,
            "fencing_epoch": 0,
            "placement_version": 0,
            "active": False,
            "expires_at": None,
        },
        notify_stop_imminent=lambda request: (_ for _ in ()).throw(
            AssertionError(f"unexpected request: {request}")
        ),
    )
    monkeypatch.setattr(backend, "get_plugin", lambda plugin_id: Plugin())
    monkeypatch.setattr(backend, "workspace_runtime_host", lambda owner: runtime_host)
    payload = {
        "workspace_id": "workspace",
        "project_id": "project",
        "expected_version": 1,
        "reason": "idle_timeout",
        "countdown_seconds": 120,
        "idempotency_key": "workspace-stop-notice:workspace:1",
        "request_id": "request",
    }

    assert backend.stop_notice_worker_handler(payload) == {
        "notified": False,
        "workspace_id": "workspace",
    }
    assert audits == [(
        "training.workspace.stop_notice_skipped",
        {
            "outcome": "lease_inactive",
            "reason": "idle_timeout",
            "workspace_id": "workspace",
        },
    )]


@pytest.mark.parametrize(
    ("field", "value"),
    (("reason", "lease_lost"), ("countdown_seconds", 119)),
)
def test_stop_notice_worker_rejects_payload_outside_contract(
    monkeypatch,
    field,
    value,
):
    """worker 在访问宿主前拒绝非法 reason 与倒计时。"""
    import backend

    payload = {
        "workspace_id": "workspace",
        "project_id": "project",
        "expected_version": 1,
        "reason": "max_runtime",
        "countdown_seconds": 120,
        "idempotency_key": "workspace-stop-notice:workspace:1",
        "request_id": "request",
    }
    payload[field] = value
    monkeypatch.setattr(
        backend,
        "get_plugin",
        lambda plugin_id: (_ for _ in ()).throw(
            AssertionError("invalid payload reached host")
        ),
    )

    with pytest.raises(ValueError, match=f"stop_notice {field} is invalid"):
        backend.stop_notice_worker_handler(payload)


def test_operation_worker_routes_start_and_stop_to_runtime_control_service(monkeypatch):
    import backend
    from backend.api import _helpers
    from backend.services import runtime_operations

    calls = []

    class Plugin:
        ctx = _ctx()

        @staticmethod
        def host_call_scm_provider(operation, payload):
            return (operation, payload)

        @staticmethod
        def host_delete_secret(secret_ref):
            return secret_ref

    class Service:
        def __init__(self, database, **kwargs):
            calls.append((database, kwargs))

        def process(self, payload):
            calls.append(payload)
            return {"processed": payload["kind"]}

    plugin = Plugin()
    runtime_host = SimpleNamespace(
        list_pools=object(),
        resolve_runtime_lease=object(),
        resolve_runtime_placement=object(),
        choose_runtime_target=object(),
        resolve_runtime_absence=object(),
        cancel_runtime_start=object(),
        prepare_runtime=object(),
        start_runtime=object(),
        renew_runtime=object(),
        stop_runtime=object(),
        delete_volume=object(),
    )
    capability = object()
    monkeypatch.setattr(backend, "get_plugin", lambda plugin_id: plugin)
    monkeypatch.setattr(backend, "workspace_runtime_host", lambda owner: runtime_host)
    monkeypatch.setattr(_helpers, "capability_service", lambda: capability)
    monkeypatch.setattr(runtime_operations, "WorkspaceRuntimeOperationService", Service)
    payload = {
        "operation_id": "ignored-by-routing-test",
        "workspace_id": "ignored-by-routing-test",
        "kind": "start",
        "workspace_version": 1,
    }

    assert backend.operation_worker_handler(payload) == {"processed": "start"}
    from backend.repositories import WorkspaceRuntimeOperationRepository

    assert type(calls[0][0]) is WorkspaceRuntimeOperationRepository
    assert calls[0][1]["capability_service"] is capability
    assert calls[1] == payload


def test_operation_worker_audits_forced_stop_unsaved_risk(monkeypatch):
    import json

    import backend
    from backend.api import _helpers
    from backend.services import runtime_operations

    audits = []

    class Plugin:
        ctx = _ctx()

        @staticmethod
        def host_call_scm_provider(operation, payload):
            return (operation, payload)

        @staticmethod
        def host_delete_secret(secret_ref):
            return secret_ref

        def host_get_system_audit_user_id(self):
            return 9001

        def write_audit(self, user, action, module, content):
            audits.append((user, action, module, json.loads(content)))

    class Service:
        def __init__(self, database, **kwargs):
            from backend.repositories import WorkspaceRuntimeOperationRepository

            assert type(database) is WorkspaceRuntimeOperationRepository

        def process(self, payload):
            return {
                "workspace": {
                    "id": payload["workspace_id"],
                    "project_id": "123e4567-e89b-12d3-a456-426614174010",
                },
                "operation": {
                    "id": payload["operation_id"],
                    "actor_user_id": 0,
                    "result_json": {
                        "runtime_absent": True,
                        "forced_with_unsaved_risk": True,
                    },
                },
            }

    runtime_host = SimpleNamespace(
        list_pools=object(),
        resolve_runtime_lease=object(),
        resolve_runtime_placement=object(),
        choose_runtime_target=object(),
        resolve_runtime_absence=object(),
        cancel_runtime_start=object(),
        prepare_runtime=object(),
        start_runtime=object(),
        stop_runtime=object(),
        delete_volume=object(),
    )
    monkeypatch.setattr(backend, "get_plugin", lambda plugin_id: Plugin())
    monkeypatch.setattr(backend, "workspace_runtime_host", lambda owner: runtime_host)
    monkeypatch.setattr(_helpers, "capability_service", lambda: object())
    monkeypatch.setattr(runtime_operations, "WorkspaceRuntimeOperationService", Service)
    payload = {
        "operation_id": "123e4567-e89b-12d3-a456-426614174020",
        "workspace_id": "123e4567-e89b-12d3-a456-426614174021",
        "kind": "stop",
        "workspace_version": 9,
    }

    result = backend.operation_worker_handler(payload)

    assert result["operation"]["result_json"]["forced_with_unsaved_risk"] is True
    assert audits == [(
        9001,
        "training.workspace.stopped",
        "TrainingWorkspace",
        {
            "operation_id": payload["operation_id"],
            "outcome": "forced_with_unsaved_risk",
            "project_id": "123e4567-e89b-12d3-a456-426614174010",
            "workspace_id": payload["workspace_id"],
        },
    )]


def test_operation_worker_create_scopes_initial_membership_sync_to_workspace(monkeypatch):
    """create 分支的成员初始同步键按工作区作用域（R11 回归）。

    私有编辑器工作区在同一托管仓库上跨代重建（上一代墓碑被硬删除后以同一
    确定性键重建）。初始同步若只用仓库级幂等键，上一代已消费的键会让
    新一代的优先成员任务被幂等跳过，新工作区的代码访问策略永不被应用，
    start 将永久等待收敛。本用例经真实 handler→lambda→enqueue 链路断言
    优先成员任务与项目任务的键都包含工作区标识。
    """
    from uuid import uuid4

    import backend
    from backend.services import provisioning as provisioning_module
    from backend.services.scm_membership import PROJECT_TASK_TYPE, TASK_TYPE

    workspace_id, operation_id, project_id, repository_id = (str(uuid4()) for _ in range(4))
    enqueued: list[tuple[str, str, dict[str, object], str]] = []
    captured: dict[str, object] = {}

    class ProvisioningService:
        def __init__(self, repository, **kwargs):
            captured["enqueue_membership"] = kwargs["enqueue_membership"]

        def process(self, payload):
            enqueue_membership = captured["enqueue_membership"]
            enqueue_membership(project_id, 7, repository_id, workspace_id)
            return {"completed": payload["operation_id"]}

    class Plugin:
        ctx = _ctx()

        @staticmethod
        def host_claim_secret(*_args, **_kwargs):
            return None

        @staticmethod
        def host_describe_secret(*_args, **_kwargs):
            return None

        @staticmethod
        def host_resolve_secret(*_args, **_kwargs):
            return None

        @staticmethod
        def host_call_scm_provider(_operation, _payload):
            return None

        @staticmethod
        def host_enqueue_task(queue, task_type, payload, idempotency_key=None):
            enqueued.append((queue, task_type, dict(payload), idempotency_key))

    monkeypatch.setattr(backend, "get_plugin", lambda _plugin_id: Plugin())
    monkeypatch.setattr(backend, "workspace_runtime_host", lambda _owner: object())
    monkeypatch.setattr(provisioning_module, "WorkspaceProvisioningService", ProvisioningService)

    result = backend.operation_worker_handler({
        "operation_id": operation_id, "workspace_id": workspace_id,
        "kind": "create", "workspace_version": 2,
    })

    assert result == {"completed": operation_id}
    assert enqueued == [
        ("default", TASK_TYPE,
         {"project_id": project_id, "user_id": 7, "actor_user_id": 7},
         f"scm-project-initial:{repository_id}:{workspace_id}:owner"),
        ("default", PROJECT_TASK_TYPE,
         {"project_id": project_id, "actor_user_id": 7},
         f"scm-project-initial:{repository_id}:{workspace_id}"),
    ]


def test_operation_terminal_failure_persists_only_bounded_domain_error(monkeypatch):
    import backend
    from backend.services import lifecycle as lifecycle_module
    from src.plugin_sdk.workers import WorkerTerminalFailure

    calls = []

    class Plugin:
        ctx = _ctx()

    class Service:
        def __init__(self, repository):
            from backend.repositories import WorkspaceLifecycleRepository

            assert type(repository) is WorkspaceLifecycleRepository

        def fail_operation(self, **kwargs):
            calls.append(kwargs)
            return {"operation": {"state": "failed"}}

    monkeypatch.setattr(backend, "get_plugin", lambda plugin_id: Plugin())
    monkeypatch.setattr(lifecycle_module, "WorkspaceLifecycleService", Service)
    payload = {
        "operation_id": "123e4567-e89b-12d3-a456-426614174020",
        "workspace_id": "123e4567-e89b-12d3-a456-426614174021",
        "kind": "create",
        "workspace_version": 1,
    }
    failure = WorkerTerminalFailure(
        task_id="123e4567-e89b-12d3-a456-426614174022",
        task_type="training_workspace.operation",
        attempts=3,
    )

    assert backend.operation_worker_terminal_failure_handler(payload, failure) == {
        "operation": {"state": "failed"}
    }
    assert calls == [{
        "operation_id": payload["operation_id"],
        "workspace_id": payload["workspace_id"],
        "error_code": "workspace_worker_retry_exhausted",
        "error_message": "Workspace operation exhausted Worker retries",
    }]

    detailed_failure = WorkerTerminalFailure(
        task_id=failure.task_id,
        task_type=failure.task_type,
        attempts=3,
        error_message="Runtime startup failed",
    )
    backend.operation_worker_terminal_failure_handler(payload, detailed_failure)
    assert calls[-1]["error_message"] == "Runtime startup failed"

    with pytest.raises(ValueError, match="payload is invalid"):
        backend.operation_worker_terminal_failure_handler(
            payload,
            WorkerTerminalFailure(
                task_id=failure.task_id,
                task_type="training_workspace.other",
                attempts=3,
            ),
        )


def test_training_submission_terminal_failure_marks_operation_failed(monkeypatch):
    import backend
    from backend import repositories as backend_repositories
    from src.plugin_sdk.workers import WorkerTerminalFailure

    calls = []

    class Plugin:
        ctx = _ctx()

    class Repository:
        def __init__(self, data):
            assert data is not None

        def fail(self, **kwargs):
            calls.append(kwargs)
            return {"operation": {"state": "failed"}}

    monkeypatch.setattr(backend, "get_plugin", lambda plugin_id: Plugin())
    monkeypatch.setattr(
        backend_repositories,
        "WorkspaceTrainingSubmissionRepository",
        Repository,
    )
    payload = {
        "operation_id": "123e4567-e89b-12d3-a456-426614174020",
        "workspace_id": "123e4567-e89b-12d3-a456-426614174021",
        "attempt": 3,
    }
    failure = WorkerTerminalFailure(
        task_id="123e4567-e89b-12d3-a456-426614174022",
        task_type="training_workspace.training_submission",
        attempts=3,
        error_message="训练环境预设版本 ID 无效",
    )

    assert backend.training_submission_terminal_failure_handler(
        payload, failure
    ) == {"operation": {"state": "failed"}}
    assert calls == [{
        "operation_id": payload["operation_id"],
        "code": "training_submission_retry_exhausted",
        "message": "训练环境预设版本 ID 无效",
        "completed_at": calls[0]["completed_at"],
    }]

    with pytest.raises(ValueError, match="payload is invalid"):
        backend.training_submission_terminal_failure_handler(
            payload,
            WorkerTerminalFailure(
                task_id=failure.task_id,
                task_type="training_workspace.operation",
                attempts=3,
            ),
        )


@pytest.mark.parametrize(
    "error_message",
    (
        "插件 training-workspace 执行错误: storage summary differs from workspace usage: generation",
        "插件 training-workspace 执行错误: storage summary is not fresh",
    ),
)
def test_training_submission_terminal_failure_defers_storage_summary_race(
    monkeypatch,
    error_message,
):
    import backend
    from src.plugin_sdk.workers import WorkerTerminalFailure

    monkeypatch.setattr(
        backend,
        "get_plugin",
        lambda plugin_id: pytest.fail("storage summary race must not persist failure"),
    )
    payload = {
        "operation_id": "123e4567-e89b-12d3-a456-426614174020",
        "workspace_id": "123e4567-e89b-12d3-a456-426614174021",
        "attempt": 3,
    }

    assert backend.training_submission_terminal_failure_handler(
        payload,
        WorkerTerminalFailure(
            task_id="123e4567-e89b-12d3-a456-426614174022",
            task_type="training_workspace.training_submission",
            attempts=1,
            error_message=error_message,
        ),
    ) == {"retry_scheduled": True}


def test_deploy_key_migration_worker_keeps_original_create_operation_terminal_state(
    monkeypatch,
):
    import backend

    payload = {
        "operation_id": "123e4567-e89b-12d3-a456-426614174020",
        "workspace_id": "123e4567-e89b-12d3-a456-426614174021",
        "kind": "create",
        "workspace_version": 9,
    }
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        backend,
        "operation_worker_handler",
        lambda value, *, deploy_key_migration: calls.append((value, deploy_key_migration)) or {"deploy_key_migrated": True},
    )

    assert backend.deploy_key_migration_worker_handler(payload) == {
        "deploy_key_migrated": True
    }
    assert calls == [(payload, True)]
    with pytest.raises(ValueError, match="migration payload"):
        backend.deploy_key_migration_worker_handler({**payload, "kind": "start"})


def test_deploy_key_migration_terminal_failure_bumps_binding_retry_version(
    monkeypatch,
):
    import backend
    from src.plugin_sdk.workers import WorkerTerminalFailure
    from test_v3_lifecycle import _host

    host = _host()
    workspace_id = "123e4567-e89b-12d3-a456-426614174021"
    operation_id = "123e4567-e89b-12d3-a456-426614174020"
    rows = host.gateway.declared_v3_models
    rows["Workspace"].rows.append({
        "id": workspace_id,
        "project_id": "123e4567-e89b-12d3-a456-426614174010",
        "owner_user_id": 7,
        "name": "legacy",
        "state": "stopped",
        "desired_state": "stopped",
        "deleted_at": None,
        "version": 9,
    })
    rows["WorkspaceOperation"].rows.append({
        "id": operation_id,
        "workspace_id": workspace_id,
        "kind": "create",
        "state": "succeeded",
        "version": 1,
    })
    rows["WorkspaceGitBinding"].rows.append({
        "id": "123e4567-e89b-12d3-a456-426614174022",
        "workspace_id": workspace_id,
        "deploy_key_state": "active",
        "ssh_clone_url": "",
        "repository_version": 3,
    })
    monkeypatch.setattr(
        backend,
        "get_plugin",
        lambda plugin_id: SimpleNamespace(ctx=host.context()),
    )
    payload = {
        "operation_id": operation_id,
        "workspace_id": workspace_id,
        "kind": "create",
        "workspace_version": 9,
    }
    failure = WorkerTerminalFailure(
        task_id="123e4567-e89b-12d3-a456-426614174023",
        task_type="training_workspace.deploy_key_migration",
        attempts=100,
    )

    assert backend.deploy_key_migration_terminal_failure_handler(
        payload, failure
    ) == {"retry_scheduled": True}
    assert rows["WorkspaceOperation"].rows[0]["state"] == "succeeded"
    assert rows["WorkspaceGitBinding"].rows[0]["repository_version"] == 4


def test_runtime_renewal_worker_routes_only_strict_payload_to_service(monkeypatch):
    import backend
    from backend.services import runtime_operations

    calls = []

    class Plugin:
        ctx = _ctx()

    class Service:
        def __init__(self, database, **kwargs):
            calls.append((database, kwargs))

        def process(self, payload):
            calls.append(payload)
            return {"state": "renewed"}

    plugin = Plugin()
    runtime_host = SimpleNamespace(
        resolve_runtime_lease=object(),
        renew_runtime=object(),
    )
    monkeypatch.setattr(backend, "get_plugin", lambda plugin_id: plugin)
    monkeypatch.setattr(backend, "workspace_runtime_host", lambda owner: runtime_host)
    monkeypatch.setattr(runtime_operations, "WorkspaceRuntimeRenewalService", Service)
    payload = {
        "workspace_id": "workspace",
        "lease_id": "lease",
        "placement_version": 3,
        "binding_version": 7,
    }

    assert backend.runtime_renewal_worker_handler(payload) == {"state": "renewed"}
    from backend.repositories import WorkspaceRuntimeOperationRepository

    assert type(calls[0][0]) is WorkspaceRuntimeOperationRepository
    assert calls[0][1] == {
            "resolve_runtime_lease": runtime_host.resolve_runtime_lease,
            "renew_runtime": runtime_host.renew_runtime,
        }
    assert calls[1] == payload


def test_image_migration_worker_routes_strict_payload_to_runtime_volume_ports(
    monkeypatch,
):
    import backend
    from backend.services import image_migration

    calls = []

    class Plugin:
        ctx = _ctx()

        def host_get_system_audit_user_id(self):
            return 9001

        def write_audit(self, user, action, module, content):
            calls.append(("audit", user, action, module, content))

    class Service:
        def __init__(self, database, **kwargs):
            calls.append((database, kwargs))

        def process(self, workspace_id, *, expected_binding_version):
            calls.append((workspace_id, expected_binding_version))
            return {
                "workspace": {"id": workspace_id, "project_id": "project"},
                "binding": {"state": "current"},
                "recovery_point": {"id": "recovery", "state": "applied"},
            }

    plugin = Plugin()
    runtime_host = SimpleNamespace(
        create_recovery_point=object(),
        migrate_volume=object(),
        restore_recovery_point=object(),
    )
    monkeypatch.setattr(backend, "get_plugin", lambda plugin_id: plugin)
    monkeypatch.setattr(backend, "workspace_runtime_host", lambda owner: runtime_host)
    monkeypatch.setattr(
        image_migration,
        "WorkspaceImageMigrationService",
        Service,
    )
    payload = {"workspace_id": "workspace", "binding_version": 7}

    result = backend.image_migration_worker_handler(payload)

    assert result["binding"]["state"] == "current"
    from backend.repositories import WorkspaceImageMigrationRepository

    assert type(calls[0][0]) is WorkspaceImageMigrationRepository
    assert calls[0][1] == {
            "create_recovery_point": runtime_host.create_recovery_point,
            "migrate_volume": runtime_host.migrate_volume,
            "restore_recovery_point": runtime_host.restore_recovery_point,
        }
    assert calls[1] == ("workspace", 7)
    assert calls[2][0:4] == (
        "audit",
        9001,
        "training.workspace.template.migrated",
        "TrainingWorkspace",
    )

def test_deploy_key_maintenance_coalesces_workspace_across_binding_versions():
    import backend
    calls = []
    plugin = SimpleNamespace(host_enqueue_task=lambda *args, **kwargs: calls.append((args, kwargs)))
    payload = {
        "operation_id": "123e4567-e89b-12d3-a456-426614174020",
        "workspace_id": "123e4567-e89b-12d3-a456-426614174021",
        "kind": "create", "workspace_version": 9, "binding_version": 3,
    }
    backend._enqueue_deploy_key_migration(plugin, payload)
    backend._enqueue_deploy_key_migration(plugin, {**payload, "binding_version": 4})
    assert calls[0][1]["coalesce_key"] == calls[1][1]["coalesce_key"]
    assert calls[0][1]["idempotency_key"] != calls[1][1]["idempotency_key"]
    assert set(calls[0][0][2]) == {"operation_id", "workspace_id", "kind", "workspace_version"}
