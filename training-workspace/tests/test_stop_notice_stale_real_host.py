"""排队中的警告不得重新指向已变更的工作区或租约"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.plugin_sdk.data import RecordKey, UpdateRecord
from test_stop_intent_real_host import _intent_setup

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


def test_actual_notice_worker_checks_current_version_deadline_and_lease(workspace_database, monkeypatch):
    """验证实际通知 Worker 检查当前版本、截止时间和租约"""
    import backend
    from backend.repositories import WorkspaceAccessRepository, WorkspaceMaintenanceRepository

    data, _, _, _, _, wid, pid, lease, binding, resolve, _ = _intent_setup(workspace_database, monkeypatch)
    notices, audits = [], []
    resolved = [None]
    host = SimpleNamespace(
        resolve_runtime_lease=lambda workspace: resolved[0] if resolved[0] is not None else resolve(workspace),
        notify_stop_imminent=lambda request: notices.append(request) or {"notified": True},
    )
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=data), host_get_system_audit_user_id=lambda: 1,
        write_audit=lambda *args: audits.append(args))
    monkeypatch.setattr(backend, "get_plugin", lambda _: plugin)
    monkeypatch.setattr(backend, "workspace_runtime_host", lambda _: host)
    now = datetime.now(timezone.utc)
    workspaces = data.repository("Workspace")

    def edit(changes):
        row = workspaces.get(key=RecordKey(wid))
        return workspaces.update(row.key, UpdateRecord(changes), expected_version=row.version)

    def body(version, **overrides):
        return {"workspace_id": wid, "project_id": pid, "expected_version": version,
            "reason": "idle_timeout", "countdown_seconds": 120,
            "idempotency_key": f"workspace-stop-notice:{wid}:{version}",
            "request_id": str(uuid4()), **overrides}

    row = edit({"state":"idle", "desired_state":"running", "idle_deadline":now+timedelta(seconds=95),
        "max_run_deadline":now+timedelta(hours=2), "stop_notice_sent_at":None})
    original = body(row.version)
    # Worker 在通知标记 CAS 前运行：精确原始版本有效
    assert backend.stop_notice_worker_handler(original)["notified"] is True
    assert notices[-1]["lease_id"] == str(lease.id)
    assert notices[-1]["fencing_epoch"] == lease.fencing_epoch
    assert notices[-1]["placement_version"] == lease.placement_version
    # Worker 在恰好一次标记更新后运行：同一租约/截止时间仍有效
    assert WorkspaceMaintenanceRepository(data).mark_stop_notice_sent(
        workspace_id=wid, expected_version=row.version, now=datetime.now(timezone.utc))
    assert backend.stop_notice_worker_handler(original)["notified"] is True
    n = len(notices)
    # 不同项目和外部边界返回的伪造租约
    assert backend.stop_notice_worker_handler({**original,"project_id":str(uuid4())})["notified"] is False
    resolved[0] = {**resolve(wid), "lease_id":str(uuid4())}
    assert backend.stop_notice_worker_handler(original)["notified"] is False
    resolved[0] = None
    assert len(notices) == n
    # 真实活动改变版本/状态/截止时间；无过期通知指向活动租约
    WorkspaceAccessRepository(data).report_activity(workspace_id=wid, project_id=pid, owner_user_id=7,
        now=datetime.now(timezone.utc))
    assert backend.stop_notice_worker_handler(original)["notified"] is False
    assert len(notices) == n
    # 即使精确版本也不足：截止时间已过期或在真实未来 120 秒警告窗口外
    for deadline in (now-timedelta(seconds=1), now+timedelta(seconds=600)):
        row = edit({"state":"idle", "idle_deadline":deadline, "stop_notice_sent_at":None})
        assert backend.stop_notice_worker_handler(body(row.version))["notified"] is False
    assert len(notices) == n
    # 运行中工作区的当前最大运行时警告仍然有效
    row = edit({"state":"running","max_run_deadline":datetime.now(timezone.utc)+timedelta(seconds=95),
        "stop_notice_sent_at":None})
    assert backend.stop_notice_worker_handler(body(row.version,reason="max_runtime"))["notified"] is True
    assert notices[-1]["reason"] == "max_runtime"
    assert any("stale_notice" in audit[3] for audit in audits)
