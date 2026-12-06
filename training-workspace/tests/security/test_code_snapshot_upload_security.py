from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from test_v3_lifecycle import _host
from test_v3_runtime_events import _event, _seed


pytestmark = [pytest.mark.security, pytest.mark.unit]


def _service(host, workspace_id, lease_id, prepare):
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
    row = host.gateway.declared_v3_models["Workspace"].rows[0]
    row.update({
        "storage_usage_generation": 1,
        "storage_measured_at": now,
        "storage_status": status,
        "storage_over_limit_since": now if status == "over_limit" else None,
    })


def test_v3_dirty_snapshot_upload_rejects_external_http_presigned_url() -> None:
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
    from backend.exceptions import WorkspaceConflictError

    host = _host()
    workspace_id, _project_id, lease_id = _seed(host)
    calls: list[object] = []
    service, now = _service(host, workspace_id, lease_id, calls.append)
    _set_storage_state(host, now, status="over_limit")

    with pytest.raises(WorkspaceConflictError, match="storage limit"):
        service.handle(_prepare_event(workspace_id, lease_id, now, size_bytes=4000))

    assert calls == []
