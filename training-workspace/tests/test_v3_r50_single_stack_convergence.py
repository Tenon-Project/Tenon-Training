"""R50 单栈长期收敛集成测试。

验证一个工作区在完整生命周期序列（create -> start -> lease 失效 ->
reconcile 回收 -> 重新 start -> 逾期自动 stop -> dormant -> expired ->
delete）后，数据库中不残留孤儿 reservation、runtime binding、credential /
capability grant 或僵尸 WorkspaceOperation；同一 maintenance.run() 重复
执行幂等，不会重复请求 stop 或重复释放已释放的事实。

该测试使用 test_v3_lifecycle._host() 构造的 FakeHost 单栈，覆盖设计 10
节“必须实现周期 reconcile”与验收 R50“孤儿容器/僵尸 Workspace/权限降级”
的代码可验证部分。真实容器/卷/Agent 收敛仍需目标 Linux Host，不在此测试
范围内。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from test_v3_lifecycle import _create_payload, _host


pytestmark = pytest.mark.unit


def _service(host, *, resolve_runtime_absence=None, dispatch_operation=None):
    """构造 maintenance + lifecycle 服务对，复用 test_v3_maintenance 的装配方式。"""
    from backend.repositories import (
        WorkspaceLifecycleRepository,
        WorkspaceMaintenanceRepository,
    )
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.maintenance import WorkspaceMaintenanceService

    dispatched: list[dict[str, object]] = []
    lifecycle = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data),
        dispatched.append,
        clock=lambda: datetime(2026, 7, 17, 10, tzinfo=timezone.utc),
    )
    callbacks: dict[str, object] = {}
    if resolve_runtime_absence is not None:
        callbacks["resolve_runtime_absence"] = resolve_runtime_absence
    if dispatch_operation is not None:
        callbacks["dispatch_operation"] = dispatch_operation
    service = WorkspaceMaintenanceService(
        WorkspaceMaintenanceRepository(host.context().data),
        lifecycle=lifecycle,
        **callbacks,
    )
    return service, lifecycle, dispatched


def _attach_runtime_facts(host, *, workspace_id: str, project_id: str, pool_id: str, lease_id: str, operation_id: str, now: datetime, user_id: int = 7) -> None:
    """为运行中工作区挂上 runtime binding 与两类 grant。

    WorkspaceReservation 由 lifecycle.create 创建，此处不再重复插入。
    """
    models = host.gateway.declared_v3_models
    models["WorkspaceRuntimeBinding"].rows.append({
        "id": str(uuid4()),
        "workspace_id": workspace_id,
        "pool_id": pool_id,
        "lease_id": lease_id,
        "runtime_operation_id": operation_id,
        "runtime_state": "active",
        "sync_version": 1,
        "synced_at": now,
    })
    for name, version in (("WorkspaceCredentialGrant", 1), ("WorkspaceCapabilityGrant", 0)):
        models[name].rows.append({
            "id": str(uuid4()),
            "workspace_id": workspace_id,
            "project_id": project_id,
            "user_id": user_id,
            "lease_id": lease_id,
            "revoked_at": None,
            "revoke_reason": "",
            "version": version,
        })


def _active_grants(host, workspace_id: str) -> dict[str, int]:
    """统计指定工作区仍处于 active 状态的 grant 数量。"""
    counts: dict[str, int] = {}
    for name in ("WorkspaceCredentialGrant", "WorkspaceCapabilityGrant"):
        rows = [
            row for row in host.gateway.declared_v3_models[name].rows
            if row["workspace_id"] == workspace_id and row["revoked_at"] is None
        ]
        counts[name] = len(rows)
    return counts


def _reservation_state(host, workspace_id: str) -> str | None:
    """查询工作区预订的当前状态"""
    rows = [
        row for row in host.gateway.declared_v3_models["WorkspaceReservation"].rows
        if row["workspace_id"] == workspace_id
    ]
    if not rows:
        return None
    return str(rows[-1]["state"])


def _binding_state(host, workspace_id: str) -> str | None:
    """查询工作区运行时绑定的当前状态"""
    rows = [
        row for row in host.gateway.declared_v3_models["WorkspaceRuntimeBinding"].rows
        if row["workspace_id"] == workspace_id
    ]
    if not rows:
        return None
    return str(rows[-1]["runtime_state"])


def _workspace_row(host, workspace_id: str) -> dict[str, object]:
    """查询工作区的行数据"""
    rows = host.gateway.declared_v3_models["Workspace"].rows
    return next(row for row in rows if row["id"] == workspace_id)


def test_v3_r50_single_stack_convergence_after_full_lifecycle() -> None:
    """R50：完整生命周期后单栈收敛，无孤儿事实与僵尸操作。

    序列：
    1. create + complete_create -> stopped；
    2. request_start + complete_start -> running，挂上 runtime binding /
       reservation / grant；
    3. maintenance.run() 在 lease 失效后 reconcile 回收 binding、reservation
       与 grant，工作区回到 stopped；
    4. 再次 request_start + complete_start -> running；
    5. maintenance.run() 在 max_run_deadline 到期后请求自动 stop；
    6. complete_stop -> stopped；
    7. maintenance.run() 推进 dormant -> expired；
    8. request_delete + complete_delete -> 彻底删除；
    9. 再次 maintenance.run() 幂等，不再产生 stop 请求或重复释放。
    """
    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)

    service, lifecycle, dispatched = _service(
        host,
        resolve_runtime_absence=lambda workspace_id: {
            "workspace_id": workspace_id,
            "absent": True,
        },
        dispatch_operation=lambda payload: dispatched.append(payload),
    )

    created = lifecycle.create(_create_payload(now))
    workspace_id = created["workspace"]["id"]
    project_id = created["workspace"]["project_id"]
    pool_id = created["workspace"]["runtime_pool_id"]
    stopped_after_create = lifecycle.complete_create(
        operation_id=created["operation"]["id"],
        workspace_id=workspace_id,
        expected_version=created["workspace"]["version"],
        result={"provisioned": True},
    )
    assert _workspace_row(host, workspace_id)["state"] == "stopped"

    started = lifecycle.request_start(
        workspace_id=workspace_id, project_id=project_id, actor_user_id=7,
        expected_version=stopped_after_create["workspace"]["version"],
        operation_id=str(uuid4()),
        idempotency_key="r50-start:1",
    )
    starting = lifecycle.begin_operation(
        operation_id=started["operation"]["id"], workspace_id=workspace_id,
        expected_version=started["workspace"]["version"],
    )
    running = lifecycle.complete_start(
        operation_id=started["operation"]["id"], workspace_id=workspace_id,
        expected_version=starting["workspace"]["version"],
        result={"runtime_ready": True},
    )
    lease_id = str(uuid4())
    _attach_runtime_facts(
        host,
        workspace_id=workspace_id, project_id=project_id, pool_id=pool_id,
        lease_id=lease_id, operation_id=started["operation"]["id"], now=now,
    )
    assert _workspace_row(host, workspace_id)["state"] == "running"
    assert _binding_state(host, workspace_id) == "active"
    assert _reservation_state(host, workspace_id) == "reserved"
    assert _active_grants(host, workspace_id) == {
        "WorkspaceCredentialGrant": 1,
        "WorkspaceCapabilityGrant": 1,
    }

    # 运行中工作区 lease 失效按设计 10 节转为 failed（容器不存在）。
    reconciled_now = now + timedelta(minutes=1)
    first = service.run(now=reconciled_now)
    assert first["runtime_bindings_reconciled"] == 1
    assert _workspace_row(host, workspace_id)["state"] == "failed"
    assert _binding_state(host, workspace_id) == "released"
    assert _reservation_state(host, workspace_id) == "released"
    assert _active_grants(host, workspace_id) == {
        "WorkspaceCredentialGrant": 0,
        "WorkspaceCapabilityGrant": 0,
    }

    # failed 工作区允许重新 start（failed -> queued -> starting -> running）；
    # restart 必须重置 stop_notice_sent_at，允许下一轮重新预警。
    notice_sent_at = now - timedelta(seconds=30)
    _workspace_row(host, workspace_id)["stop_notice_sent_at"] = notice_sent_at
    version_after_reconcile = _workspace_row(host, workspace_id)["version"]
    restarted = lifecycle.request_start(
        workspace_id=workspace_id, project_id=project_id, actor_user_id=7,
        expected_version=version_after_reconcile,
        operation_id=str(uuid4()),
        idempotency_key="r50-start:2",
    )
    rebegun = lifecycle.begin_operation(
        operation_id=restarted["operation"]["id"], workspace_id=workspace_id,
        expected_version=restarted["workspace"]["version"],
    )
    lifecycle.complete_start(
        operation_id=restarted["operation"]["id"], workspace_id=workspace_id,
        expected_version=rebegun["workspace"]["version"],
        result={"runtime_ready": True},
    )
    assert _workspace_row(host, workspace_id)["state"] == "running"
    assert _workspace_row(host, workspace_id)["stop_notice_sent_at"] is None

    host.gateway.declared_v3_models["Workspace"].rows[-1]["max_run_deadline"] = now - timedelta(seconds=1)
    overdue_now = now + timedelta(minutes=2)
    before_stop_requests = len(dispatched)
    second = service.run(now=overdue_now)
    assert second["stop_requested"] == 1
    stop_dispatches = dispatched[before_stop_requests:]
    assert any(item.get("kind") == "stop" for item in stop_dispatches)
    assert _workspace_row(host, workspace_id)["state"] == "stopping"

    stopping_op = next(
        row for row in host.gateway.declared_v3_models["WorkspaceOperation"].rows
        if row["workspace_id"] == workspace_id and row["kind"] == "stop"
        and row["state"] in {"pending", "running"}
    )
    lifecycle.complete_stop(
        operation_id=stopping_op["id"], workspace_id=workspace_id,
        expected_version=_workspace_row(host, workspace_id)["version"],
        result={"runtime_absent": True, "forced_with_unsaved_risk": False},
    )
    assert _workspace_row(host, workspace_id)["state"] == "stopped"

    # 手动把 stopped_at 调到足够久远，触发 dormant 与 expired 转换
    stopped_row = _workspace_row(host, workspace_id)
    stopped_row["stopped_at"] = now - timedelta(days=40)
    retention_now = now + timedelta(minutes=3)
    third = service.run(
        now=retention_now,
        dormant_after_seconds=7 * 86400,
        expire_after_seconds=30 * 86400,
    )
    assert third["dormant_marked"] == 1
    fourth = service.run(
        now=retention_now + timedelta(minutes=1),
        dormant_after_seconds=7 * 86400,
        expire_after_seconds=30 * 86400,
    )
    assert fourth["expired_marked"] == 1
    assert _workspace_row(host, workspace_id)["state"] == "expired"

    deleting = lifecycle.request_delete(
        workspace_id=workspace_id, project_id=project_id, actor_user_id=7,
        expected_version=_workspace_row(host, workspace_id)["version"],
        operation_id=str(uuid4()),
        idempotency_key="r50-delete",
    )
    lifecycle.complete_delete(
        operation_id=deleting["operation"]["id"], workspace_id=workspace_id,
        expected_version=deleting["workspace"]["version"],
        result={"volume_deleted": True},
    )
    assert _workspace_row(host, workspace_id)["deleted_at"] is not None

    before_final = len(dispatched)
    fifth = service.run(now=retention_now + timedelta(minutes=2))
    assert fifth["stop_requested"] == 0
    assert fifth["runtime_bindings_reconciled"] == 0
    assert fifth["dormant_marked"] == 0
    assert fifth["expired_marked"] == 0
    new_stops = [
        item for item in dispatched[before_final:]
        if item.get("kind") == "stop"
    ]
    assert new_stops == []

    # 收敛断言：最终不残留 active grant、reserved reservation 或 active binding
    assert _active_grants(host, workspace_id) == {
        "WorkspaceCredentialGrant": 0,
        "WorkspaceCapabilityGrant": 0,
    }
    assert _reservation_state(host, workspace_id) == "released"
    assert _binding_state(host, workspace_id) == "released"
    pending_ops = [
        row for row in host.gateway.declared_v3_models["WorkspaceOperation"].rows
        if row["workspace_id"] == workspace_id and row["state"] in {"pending", "running"}
    ]
    assert pending_ops == []


def test_v3_r50_reconcile_idempotent_when_lease_still_active() -> None:
    """R50：lease 仍 active 时 reconcile 不重复释放，重复 run() 幂等。"""
    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    active_lease = {
        "workspace_id": "",  # 在回调中按 workspace_id 填充
        "absent": False,
    }

    def resolve(workspace_id: str):
        lease = dict(active_lease)
        lease["workspace_id"] = workspace_id
        return lease

    service, lifecycle, _ = _service(host, resolve_runtime_absence=resolve)

    created = lifecycle.create(_create_payload(now))
    workspace_id = created["workspace"]["id"]
    project_id = created["workspace"]["project_id"]
    pool_id = created["workspace"]["runtime_pool_id"]
    stopped_after_create = lifecycle.complete_create(
        operation_id=created["operation"]["id"], workspace_id=workspace_id,
        expected_version=created["workspace"]["version"],
        result={"provisioned": True},
    )
    started = lifecycle.request_start(
        workspace_id=workspace_id, project_id=project_id, actor_user_id=7,
        expected_version=stopped_after_create["workspace"]["version"],
        operation_id=str(uuid4()),
        idempotency_key="r50-active:start",
    )
    beginning = lifecycle.begin_operation(
        operation_id=started["operation"]["id"], workspace_id=workspace_id,
        expected_version=started["workspace"]["version"],
    )
    lifecycle.complete_start(
        operation_id=started["operation"]["id"], workspace_id=workspace_id,
        expected_version=beginning["workspace"]["version"],
        result={"runtime_ready": True},
    )
    lease_id = str(uuid4())
    _attach_runtime_facts(
        host,
        workspace_id=workspace_id, project_id=project_id, pool_id=pool_id,
        lease_id=lease_id, operation_id=started["operation"]["id"], now=now,
    )

    # lease 仍 active 时 reconcile 不应释放任何事实
    first = service.run(now=now + timedelta(minutes=1))
    second = service.run(now=now + timedelta(minutes=2))
    assert first["runtime_bindings_reconciled"] == 0
    assert second["runtime_bindings_reconciled"] == 0
    assert _binding_state(host, workspace_id) == "active"
    assert _reservation_state(host, workspace_id) == "reserved"
    assert _active_grants(host, workspace_id) == {
        "WorkspaceCredentialGrant": 1,
        "WorkspaceCapabilityGrant": 1,
    }


def test_v3_r50_reconcile_ignores_resolve_lease_exceptions() -> None:
    """R50：resolve_runtime_absence 抛异常时 reconcile 跳过该项，不影响其他工作区。"""
    host = _host()
    now = datetime(2026, 7, 17, 10, tzinfo=timezone.utc)
    bad_workspace_id: list[str] = []

    def resolve(workspace_id: str):
        if workspace_id in bad_workspace_id:
            raise RuntimeError("runtime lease resolver unavailable")
        return {
            "workspace_id": workspace_id,
            "absent": True,
        }

    service, lifecycle, _ = _service(host, resolve_runtime_absence=resolve)

    # 工作区 A：resolver 抛异常
    created_a = lifecycle.create(_create_payload(now))
    workspace_a = created_a["workspace"]["id"]
    project_a = created_a["workspace"]["project_id"]
    pool_a = created_a["workspace"]["runtime_pool_id"]
    stopped_a = lifecycle.complete_create(
        operation_id=created_a["operation"]["id"], workspace_id=workspace_a,
        expected_version=created_a["workspace"]["version"],
        result={"provisioned": True},
    )
    started_a = lifecycle.request_start(
        workspace_id=workspace_a, project_id=project_a, actor_user_id=7,
        expected_version=stopped_a["workspace"]["version"],
        operation_id=str(uuid4()),
        idempotency_key="r50-bad:start",
    )
    beginning_a = lifecycle.begin_operation(
        operation_id=started_a["operation"]["id"], workspace_id=workspace_a,
        expected_version=started_a["workspace"]["version"],
    )
    lifecycle.complete_start(
        operation_id=started_a["operation"]["id"], workspace_id=workspace_a,
        expected_version=beginning_a["workspace"]["version"],
        result={"runtime_ready": True},
    )
    lease_a = str(uuid4())
    _attach_runtime_facts(
        host,
        workspace_id=workspace_a, project_id=project_a, pool_id=pool_a,
        lease_id=lease_a, operation_id=started_a["operation"]["id"], now=now,
    )
    bad_workspace_id.append(workspace_a)

    # 工作区 B：resolver 正常返回 inactive（使用不同 owner 绕过单用户运行上限）
    payload_b = _create_payload(now)
    payload_b["idempotency_key"] = "r50-good:create"
    payload_b["owner_user_id"] = 8
    payload_b["name"] = "good-workspace"
    created_b = lifecycle.create(payload_b)
    workspace_b = created_b["workspace"]["id"]
    project_b = created_b["workspace"]["project_id"]
    pool_b = created_b["workspace"]["runtime_pool_id"]
    stopped_b = lifecycle.complete_create(
        operation_id=created_b["operation"]["id"], workspace_id=workspace_b,
        expected_version=created_b["workspace"]["version"],
        result={"provisioned": True},
    )
    started_b = lifecycle.request_start(
        workspace_id=workspace_b, project_id=project_b, actor_user_id=8,
        expected_version=stopped_b["workspace"]["version"],
        operation_id=str(uuid4()),
        idempotency_key="r50-good:start",
    )
    beginning_b = lifecycle.begin_operation(
        operation_id=started_b["operation"]["id"], workspace_id=workspace_b,
        expected_version=started_b["workspace"]["version"],
    )
    lifecycle.complete_start(
        operation_id=started_b["operation"]["id"], workspace_id=workspace_b,
        expected_version=beginning_b["workspace"]["version"],
        result={"runtime_ready": True},
    )
    lease_b = str(uuid4())
    _attach_runtime_facts(
        host,
        workspace_id=workspace_b, project_id=project_b, pool_id=pool_b,
        lease_id=lease_b, operation_id=started_b["operation"]["id"], now=now,
        user_id=8,
    )

    result = service.run(now=now + timedelta(minutes=1))
    # 工作区 B 被正常 reconcile，工作区 A 被跳过
    assert result["runtime_bindings_reconciled"] == 1
    assert _binding_state(host, workspace_a) == "active"
    assert _binding_state(host, workspace_b) == "released"
    assert _workspace_row(host, workspace_b)["state"] == "failed"
