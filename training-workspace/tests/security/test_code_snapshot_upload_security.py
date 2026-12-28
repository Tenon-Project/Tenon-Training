"""校验代码快照上传的安全边界：预签名 URL 协议限制与存储超限前置拦截。

验证外部 HTTP 预签名地址被拒绝、仅回环 HTTP 为本地 E2E 放行，且工作区存储
超限时在调用上游之前就以冲突错误失败。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from test_v3_lifecycle import _host
from test_v3_runtime_events import _event, _seed


pytestmark = [pytest.mark.security, pytest.mark.unit]


def _service(host, workspace_id, lease_id, prepare):
    """构造绑定固定活动租约的运行时事件服务，并注入代码上传准备回调。

    Args:
        host: 提供数据上下文的测试宿主。
        workspace_id: 工作区标识。
        lease_id: 租约标识。
        prepare: 代码上传准备回调，用于观察或替换上游行为。

    Returns:
        服务实例与固定当前时间的二元组。
    """
    from backend.repositories import WorkspaceRuntimeEventRepository
    from backend.services.runtime_events import WorkspaceRuntimeEventService

    now = datetime(2026, 7, 17, 1, tzinfo=timezone.utc)
    return WorkspaceRuntimeEventService(
        WorkspaceRuntimeEventRepository(host.context().data),
        resolve_runtime_lease=lambda _workspace: {
            "workspace_id": workspace_id, "lease_id": lease_id, "fencing_epoch": 2,
            "placement_version": 3, "active": True,
            "expires_at": (now + timedelta(hours=1)).isoformat(),
        },
        resolve_runtime_usage_lease=lambda _workspace, _lease: pytest.fail(
            "snapshot actions must not resolve a volume-usage lease"
        ),
        prepare_code_upload=prepare,
        clock=lambda: now,
    ), now


def _prepare_event(workspace_id, lease_id, now, *, size_bytes):
    """构造一条 prepare_snapshot_upload 动作事件，指定待上传字节数。"""
    return _event(
        workspace_id, lease_id, now, event_type="action",
        payload={
            "name": "prepare_snapshot_upload",
            "input": {
                "source_filename": "workspace-code.tar.gz",
                "size_bytes": size_bytes,
                "content_hash": "b" * 64,
            },
        },
    )


def _set_storage_state(host, now, *, status="within_limit"):
    """把工作区行的存储用量代次、测量时间与超限状态写入指定状态。"""
    row = host.gateway.declared_v3_models["Workspace"].rows[0]
    row.update({
        "storage_usage_generation": 1,
        "storage_measured_at": now,
        "storage_status": status,
        "storage_over_limit_since": now if status == "over_limit" else None,
    })


def test_v3_dirty_snapshot_upload_rejects_external_http_presigned_url() -> None:
    """验证外部 HTTP 预签名上传地址被拒绝，不会把不透明签名交给客户端。"""
    from backend.exceptions import WorkspaceProtocolError

    host = _host()
    workspace_id, project_id, lease_id = _seed(host)
    upload_id = str(uuid4())
    service, now = _service(
        host, workspace_id, lease_id,
        lambda _actor, request: {
            "id": upload_id, "upload_id": upload_id, "project_id": project_id,
            "object_key": "code-uploads/private/source.tar_gz",
            "content_hash": request["content_hash"], "size_bytes": request["size_bytes"],
            "source_filename": request["source_filename"], "archive_format": "tar.gz",
            "status": "pending_upload",
            "presigned_put_url": "http://s3.test/upload?signature=opaque",
        },
    )
    _set_storage_state(host, now)

    with pytest.raises(WorkspaceProtocolError, match="URL"):
        service.handle(_prepare_event(workspace_id, lease_id, now, size_bytes=1000))


def test_v3_dirty_snapshot_upload_accepts_exact_loopback_http_for_local_e2e() -> None:
    """验证仅精确回环主机的 HTTP 预签名地址为本地 E2E 放行并原样返回。"""
    host = _host()
    workspace_id, project_id, lease_id = _seed(host)
    upload_id = str(uuid4())
    service, now = _service(
        host,
        workspace_id,
        lease_id,
        lambda _actor, request: {
            "id": upload_id,
            "upload_id": upload_id,
            "project_id": project_id,
            "object_key": "code-uploads/private/source.tar_gz",
            "content_hash": request["content_hash"],
            "size_bytes": request["size_bytes"],
            "source_filename": request["source_filename"],
            "archive_format": "tar.gz",
            "status": "pending_upload",
                "presigned_put_url": "http://localhost/upload?signature=opaque",
        },
    )
    _set_storage_state(host, now)

    result = service.handle(
        _prepare_event(workspace_id, lease_id, now, size_bytes=1000)
    )

    assert result["presigned_put_url"] == (
        "http://localhost/upload?signature=opaque"
    )


def test_v3_snapshot_upload_over_limit_workspace_fails_before_upstream() -> None:
    """验证工作区存储超限时在调用上游上传准备之前就以冲突错误失败。"""
    from backend.exceptions import WorkspaceConflictError

    host = _host()
    workspace_id, _project_id, lease_id = _seed(host)
    calls: list[object] = []
    service, now = _service(host, workspace_id, lease_id, calls.append)
    _set_storage_state(host, now, status="over_limit")

    with pytest.raises(WorkspaceConflictError, match="storage limit"):
        service.handle(_prepare_event(workspace_id, lease_id, now, size_bytes=4000))

    assert calls == []
