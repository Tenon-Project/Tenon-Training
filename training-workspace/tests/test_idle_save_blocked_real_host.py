"""自动空闲停止在真实宿主上的重试流程，涵盖 ORM/data SDK 与 Worker 操作链路"""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

from src.plugin_sdk.data import RecordKey, UpdateRecord
from src.plugin_sdk.time import parse_datetime_value
from test_stop_intent_real_host import _intent_setup

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


def _scenario(workspace_database, monkeypatch):
    """构建空闲保存阻塞的测试场景，配置维护、生命周期和操作服务"""
    from backend.repositories import (
        WorkspaceAccessRepository, WorkspaceImageRolloutRepository,
        WorkspaceLifecycleRepository, WorkspaceMaintenanceRepository,
        WorkspaceRuntimeEventRepository, WorkspaceRuntimeOperationRepository,
    )
    from backend.repositories.runtime_start_cleanup import WorkspaceRuntimeStartCleanupRepository
    from backend.services.image_rollout import WorkspaceImageRolloutService
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.maintenance import WorkspaceMaintenanceService
    from backend.services.runtime_operations import WorkspaceRuntimeOperationService
    from src.apps.core.runtime_control.models import RuntimeLease
    from src.apps.core.runtime_control.services import RuntimeLeaseService

    data, tasks, _, _, now, wid, pid, lease, _, resolve, usage = _intent_setup(workspace_database, monkeypatch)
    tasks.clear()
    notices, stops, revoked = [], [], []
    allow = [False]
    workspaces = data.repository("Workspace")
    repository = WorkspaceMaintenanceRepository(data)
    lifecycle = WorkspaceLifecycleService(WorkspaceLifecycleRepository(data), tasks.append, clock=lambda: now[0])
    maintenance = WorkspaceMaintenanceService(repository, lifecycle=lifecycle, dispatch_stop_notice=notices.append)

    def row():
        return workspaces.get(key=RecordKey(wid))

    def edit(changes):
        current = row()
        return workspaces.update(current.key, UpdateRecord(changes), expected_version=current.version)

    def absence(resource):
        assert resource == wid
        return {"workspace_id": wid, "absent": not RuntimeLease.objects.filter(resource_id=wid).exclude(state="released").exists()}

    def stop(request):
        assert request["workspace_id"] == wid and request["lease_id"] == str(lease.id)
        assert request["fencing_epoch"] == lease.fencing_epoch
        assert request["placement_version"] == lease.placement_version
        stops.append(request)
        summary = {"workspace_id": wid, "placement_id": str(lease.placement_id),
            "lease_id": str(lease.id), "placement_version": lease.placement_version,
            "fencing_epoch": lease.fencing_epoch, "expires_at": lease.expires_at.isoformat()}
        if request["reason"] == "idle_timeout" and not allow[0]:
            return {**summary, "state": "running", "forced_with_unsaved_risk": False,
                "error_code": "runtime_stop_save_blocked"}
        risk = request["reason"] == "max_runtime"
        RuntimeLeaseService().release(lease_id=str(lease.id), fencing_epoch=lease.fencing_epoch,
            placement_version=lease.placement_version, reason=request["reason"], forced_with_unsaved_risk=risk)
        return {**summary, "state": "stopped", "forced_with_unsaved_risk": risk}

    def forbidden(*args, **kwargs):
        pytest.fail("Idle stop must not start runtime, resolve secrets or delete user volume")

    worker = WorkspaceRuntimeOperationService(WorkspaceRuntimeOperationRepository(data),
        lifecycle=lifecycle, image_rollout=WorkspaceImageRolloutService(WorkspaceImageRolloutRepository(data)),
        list_runtime_pools=forbidden, resolve_runtime_lease=resolve, resolve_runtime_absence=absence,
        prepare_runtime=forbidden, start_runtime=forbidden, stop_runtime=stop, cancel_runtime_start=forbidden,
        capability_service=SimpleNamespace(revoke_workspace=lambda *args, **kw: revoked.append((args, kw))),
        start_cleanup_repository=WorkspaceRuntimeStartCleanupRepository(data), now=lambda: now[0])

    def run(at):
        now[0] = at
        return maintenance.run(now=at)

    base = now[0]
    edit({"state": "running", "desired_state": "running", "last_activity_at": base - timedelta(minutes=31),
        "idle_timeout_seconds": 1800, "idle_deadline": base - timedelta(seconds=1),
        "max_run_deadline": base + timedelta(hours=4), "stop_notice_sent_at": None})
    return SimpleNamespace(data=data, rows=row, edit=edit, now=now, base=base, wid=wid, pid=pid,
        lease=lease, resolve=resolve, run=run, worker=worker, tasks=tasks, notices=notices, stops=stops,
        revoked=revoked, allow=allow, maintenance=maintenance, repository=repository,
        access=WorkspaceAccessRepository(data), events=WorkspaceRuntimeEventRepository(data))


def _block_once(f):
    """执行一次空闲阻塞流程，验证重试调度和操作失败处理"""
    assert f.run(f.base)["idle_marked"] == 1
    grace_deadline = parse_datetime_value(f.rows().fields["idle_deadline"])
    assert grace_deadline == f.base + timedelta(seconds=300)
    assert f.run(grace_deadline - timedelta(seconds=120))["stop_notices_sent"] == 1
    notice = f.rows().fields["stop_notice_sent_at"]
    assert notice is not None
    assert f.run(grace_deadline)["stop_requested"] == 1
    task = f.tasks[-1]
    maximum, activity = f.rows().fields["max_run_deadline"], f.rows().fields["last_activity_at"]
    result = f.worker.process(task)
    assert result["workspace"]["state"] == "idle"
    assert result["workspace"]["desired_state"] == "running"
    assert result["operation"]["state"] == "failed"
    assert result["operation"]["error_code"] == "runtime_stop_save_blocked"
    fields = f.rows().fields
    retry = parse_datetime_value(fields["idle_deadline"])
    assert retry == grace_deadline + timedelta(minutes=5)
    assert fields["stop_notice_sent_at"] == notice
    assert fields["max_run_deadline"] == maximum and fields["last_activity_at"] == activity
    assert result["operation"]["result_json"]["automatic_stop_retry"] == {
        "reason": "idle_timeout", "retry_at": retry.isoformat(), "retry_seconds": 300,
    }
    assert result["operation"]["result_json"]["runtime_stop_binding"]["lease_id"] == str(f.lease.id)
    # 面向用户操作 API 暴露安全重试投影，不暴露宿主不透明的运行时绑定检查点
    import json
    from test_http_api import _request
    from backend.api.workspaces import list_workspace_operations
    response = list_workspace_operations(_request("GET", user_id=7), f.pid, f.wid)
    assert response.status_code == 200
    projected = next(item for item in json.loads(response.content)["data"]["items"]
        if item["id"] == result["operation"]["id"])
    assert projected["result"] == {"automatic_stop_retry": result["operation"]["result_json"]["automatic_stop_retry"]}
    assert f.resolve(f.wid)["active"] is True and not f.revoked
    assert f.worker.process(task)["operation"]["id"] == result["operation"]["id"]
    assert len(f.stops) == 1
    return retry


def test_idle_save_blocked_worker_retries_no_notice_spam_and_releases_after_clean(workspace_database, monkeypatch):
    """验证空闲保存阻塞时 Worker 重试不刷屏通知且在清理后释放"""
    f = _scenario(workspace_database, monkeypatch)
    retry = _block_once(f)
    assert f.run(retry - timedelta(seconds=120))["stop_notices_sent"] == 0
    assert f.run(retry - timedelta(seconds=1))["stop_requested"] == 0
    assert f.run(retry)["stop_requested"] == 1
    assert f.tasks[-1]["operation_id"] != f.tasks[-2]["operation_id"]
    still_blocked = f.worker.process(f.tasks[-1])
    assert still_blocked["workspace"]["state"] == "idle"
    second_retry = parse_datetime_value(f.rows().fields["idle_deadline"])
    assert second_retry == retry + timedelta(minutes=5)
    assert f.run(second_retry - timedelta(seconds=1))["stop_requested"] == 0
    f.allow[0] = True
    assert f.run(second_retry)["stop_requested"] == 1
    result = f.worker.process(f.tasks[-1])
    assert result["workspace"]["state"] == "stopped"
    assert result["operation"]["result_json"]["forced_with_unsaved_risk"] is False
    assert [item["reason"] for item in f.stops] == ["idle_timeout", "idle_timeout", "idle_timeout"]
    assert len(f.notices) == 1 and len(f.revoked) == 1
    assert f.resolve(f.wid)["active"] is False


@pytest.mark.parametrize("source", ["owner", "runtime"])
def test_real_activity_cancels_idle_retry_and_restores_full_timeout(workspace_database, monkeypatch, source):
    """验证真实活动取消空闲重试并恢复完整超时"""
    f = _scenario(workspace_database, monkeypatch)
    retry = _block_once(f)
    active = retry - timedelta(seconds=60)
    maximum = f.rows().fields["max_run_deadline"]
    if source == "owner":
        f.access.report_activity(workspace_id=f.wid, project_id=f.pid, owner_user_id=7, now=active)
    else:
        f.events.record_activity(event={"workspace_id": f.wid, "lease_id": str(f.lease.id),
            "fencing_epoch": f.lease.fencing_epoch, "placement_version": f.lease.placement_version},
            occurred_at=active, status=None)
    fields = f.rows().fields
    assert fields["state"] == "running" and parse_datetime_value(fields["last_activity_at"]) == active
    assert parse_datetime_value(fields["idle_deadline"]) == active + timedelta(minutes=30)
    assert fields["max_run_deadline"] == maximum
    assert fields["stop_notice_sent_at"] is None
    assert f.run(retry)["stop_requested"] == 0
    assert len(f.stops) == 1 and f.resolve(f.wid)["active"]


def test_max_runtime_still_forced_audited_before_idle_retry(workspace_database, monkeypatch):
    """验证最大运行时间到达时仍强制停止并审计，在空闲重试前"""
    from backend import _audit_forced_stop_risk
    f = _scenario(workspace_database, monkeypatch)
    f.edit({"max_run_deadline": f.base + timedelta(minutes=7)})
    retry = _block_once(f)
    maximum = parse_datetime_value(f.rows().fields["max_run_deadline"])
    assert maximum < retry
    assert f.run(maximum)["stop_requested"] == 1
    result = f.worker.process(f.tasks[-1])
    assert f.stops[-1]["reason"] == "max_runtime"
    assert result["workspace"]["state"] == "stopped"
    assert result["operation"]["result_json"]["forced_with_unsaved_risk"] is True
    audit = []
    _audit_forced_stop_risk(SimpleNamespace(host_get_system_audit_user_id=lambda: 1,
        write_audit=lambda *args: audit.append(args)), result)
    assert len(audit) == 1 and "forced_with_unsaved_risk" in audit[0][3]
    assert f.lease.__class__.objects.get(pk=f.lease.id).forced_with_unsaved_risk is True


def test_idle_scan_rechecks_activity_before_marking_idle(workspace_database, monkeypatch):
    """验证空闲扫描在标记前重新检查活动状态"""
    import backend.repositories.maintenance as module
    f = _scenario(workspace_database, monkeypatch)
    old = module._bounded_list
    def racing(*args, **kwargs):
        rows = old(*args, **kwargs)
        f.access.report_activity(workspace_id=f.wid, project_id=f.pid, owner_user_id=7, now=f.base)
        return rows
    monkeypatch.setattr(module, "_bounded_list", racing)
    assert f.repository.mark_idle(now=f.base, grace_seconds=300, limit=100) == 0
    assert f.rows().fields["state"] == "running"
    assert parse_datetime_value(f.rows().fields["idle_deadline"]) == f.base + timedelta(minutes=30)


def test_overdue_dispatch_rejects_candidate_made_stale_by_activity(workspace_database, monkeypatch):
    """验证逾期派发拒绝因活动而过期的候选项"""
    from backend.repositories.maintenance import WorkspaceMaintenanceRepository
    f = _scenario(workspace_database, monkeypatch)
    f.edit({"state": "idle", "idle_deadline": f.base})
    original = WorkspaceMaintenanceRepository.overdue_stop_candidates
    def racing(repository, **kwargs):
        result = original(repository, **kwargs)
        f.access.report_activity(workspace_id=f.wid, project_id=f.pid, owner_user_id=7, now=f.base)
        return result
    monkeypatch.setattr(WorkspaceMaintenanceRepository, "overdue_stop_candidates", racing)
    assert f.maintenance._request_overdue_stops(now=f.base, limit=100) == 0
    assert f.rows().fields["state"] == "running" and not f.tasks

def test_notice_rejects_naive_invalid_expired_and_outside_window(workspace_database, monkeypatch):
    """验证通知拒绝无时区、无效、过期和窗口外时间"""
    from backend.repositories.maintenance import WorkspaceMaintenanceRepository
    f = _scenario(workspace_database, monkeypatch)
    f.edit({"state": "idle", "idle_deadline": f.base + timedelta(seconds=120)})
    current = f.rows()
    fields = {**current.fields, "id": f.wid, "version": current.version}
    invalid = [
        "broken-iso", "2026-01-01",
        (f.base + timedelta(seconds=30)).replace(tzinfo=None).isoformat(),
        (f.base - timedelta(seconds=1)).isoformat(), f.base.isoformat(),
        (f.base + timedelta(seconds=121)).isoformat(),
    ]
    original = WorkspaceMaintenanceRepository.imminent_stop_candidates
    for value in invalid:
        monkeypatch.setattr(WorkspaceMaintenanceRepository, "imminent_stop_candidates",
            lambda *a, **kw: ({"workspace": {**fields, "idle_deadline": value}, "reason": "idle_timeout"},))
        assert f.maintenance._request_imminent_stop_notices(now=f.base, limit=100) == 0
        assert not f.notices
    # 真实序列化日期，显式偏移并处于 120 秒边界
    monkeypatch.setattr(WorkspaceMaintenanceRepository, "imminent_stop_candidates", original)
    assert isinstance(f.rows().fields["idle_deadline"], str)
    assert f.maintenance._request_imminent_stop_notices(now=f.base, limit=100) == 1


def test_idle_mark_cas_conflict_does_not_abort_maintenance(workspace_database, monkeypatch):
    """验证空闲标记 CAS 冲突不会中止维护流程"""
    import backend.repositories.maintenance as module
    from backend.state import transition_workspace
    f = _scenario(workspace_database, monkeypatch)
    assert transition_workspace("stopping", "idle") == "idle"
    real_version = module._version
    # 生成真实宿主 CAS 拒绝，不依赖 SQLite 线程调度。此分支表示重读后的写入。
    monkeypatch.setattr(module, "_version", lambda value, kind, **kw:
        real_version(value, kind, **kw) - 1 if kind == "workspace" else real_version(value, kind, **kw))
    assert f.repository.mark_idle(now=f.base, grace_seconds=300, limit=100) == 0
    assert f.rows().fields["state"] == "running"


def test_actual_worker_handler_save_blocked_returns_idle_retry(workspace_database, monkeypatch):
    """验证实际 Worker 处理器在保存阻塞时返回空闲重试"""
    import backend
    from backend.api import _helpers
    f = _scenario(workspace_database, monkeypatch)
    f.edit({"state": "idle", "idle_deadline": f.base - timedelta(seconds=1)})
    assert f.run(f.base)["stop_requested"] == 1
    task = f.tasks[-1]
    audit = []
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=f.data),
        host_get_system_audit_user_id=lambda: 1, write_audit=lambda *args: audit.append(args))
    host = SimpleNamespace(list_pools=f.worker._list_pools, resolve_runtime_lease=f.worker._resolve_lease,
        resolve_runtime_placement=lambda _: {}, choose_runtime_target=lambda _: {},
        resolve_runtime_absence=f.worker._resolve_absence, prepare_runtime=f.worker._prepare_runtime,
        start_runtime=f.worker._start_runtime, stop_runtime=f.worker._stop_runtime,
        cancel_runtime_start=f.worker._cancel_runtime_start, delete_volume=lambda _: pytest.fail("No user-volume deletion"))
    monkeypatch.setattr(backend, "get_plugin", lambda _: plugin)
    monkeypatch.setattr(backend, "workspace_runtime_host", lambda _: host)
    monkeypatch.setattr(backend, "_storage_accounting_service", lambda _: None)
    monkeypatch.setattr(_helpers, "capability_service", lambda: f.worker._capabilities)
    result = backend.operation_worker_handler(task)
    assert result["workspace"]["state"] == "idle"
    assert result["operation"]["error_code"] == "runtime_stop_save_blocked"
    assert result["operation"]["result_json"]["automatic_stop_retry"]["retry_seconds"] == 300
    assert f.resolve(f.wid)["active"] is True and not f.revoked and not audit

def test_operation_retry_projection_rejects_extra_fields_wrong_reason_and_naive_time():
    """验证操作重试投影拒绝额外字段、错误原因和无时区时间"""
    from backend.services.access import _operation_record
    marker = {"reason": "idle_timeout", "retry_at": "2026-07-17T16:05:00+00:00", "retry_seconds": 300}
    value = {"kind": "stop", "state": "failed", "error_code": "runtime_stop_save_blocked"}
    for bad in ({**marker, "secret": "never expose"}, {**marker, "retry_seconds": 60},
                {**marker, "reason": "max_runtime"}, {**marker, "retry_at": "2026-07-17T16:05:00"},
                {**marker, "retry_at": "invalid"}):
        assert _operation_record({**value, "result_json": {"automatic_stop_retry": bad}})["result"] == {}
    assert _operation_record({**value, "state": "succeeded", "result_json": {"automatic_stop_retry": marker}})["result"] == {}
    result = _operation_record({**value, "result_json": {"automatic_stop_retry": marker, "runtime_stop_binding": {"secret": "hidden"}}})["result"]
    assert result == {"automatic_stop_retry": marker}
