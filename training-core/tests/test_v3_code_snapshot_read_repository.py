from __future__ import annotations

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost


def _snapshot_host() -> FakeHost:
    return FakeHost(plugin_id="training-core").declare_model(
        "CodeSnapshot",
        fields={
            "id": "uuid",
            "project_id": "str",
            "repository_id": "str",
            "upload_package_id": "str",
            "source_kind": "str",
            "commit_sha": "str",
            "content_hash": "str",
            "object_key": "str",
            "size_bytes": "int",
            "branch": "str",
            "ref": "str",
            "archive_format": "str",
            "status": "str",
            "created_by_id": "int",
            "created_at": "datetime",
            "updated_at": "datetime",
        },
        operations=("list", "create"),
        readable_fields=(
            "project_id",
            "repository_id",
            "upload_package_id",
            "source_kind",
            "commit_sha",
            "content_hash",
            "object_key",
            "size_bytes",
            "branch",
            "ref",
            "archive_format",
            "status",
            "created_by_id",
            "created_at",
            "updated_at",
        ),
        writable_fields=(
            "project_id",
            "repository_id",
            "upload_package_id",
            "source_kind",
            "commit_sha",
            "content_hash",
            "object_key",
            "size_bytes",
            "branch",
            "ref",
            "archive_format",
            "status",
            "created_by_id",
        ),
        filters={"id": ("eq",), "project_id": ("eq",), "status": ("eq",)},
        ordering=("created_at", "id"),
    )


def _create_snapshot(host: FakeHost, *, project_id: str, status: str, key: str):
    return host.context().data.repository("CodeSnapshot").create(
        CreateRecord({
            "project_id": project_id,
            "repository_id": "",
            "upload_package_id": "",
            "source_kind": "git",
            "commit_sha": "abc123",
            "content_hash": "hash-abc123",
            "object_key": f"snapshots/{project_id}/abc123.tar.gz",
            "size_bytes": 1024,
            "branch": "main",
            "ref": "main",
            "archive_format": "tar.gz",
            "status": status,
            "created_by_id": 7,
        }),
        idempotency_key=key,
    )


def test_v3_code_snapshot_read_repository_returns_only_ready_project_snapshot():
    from backend.repositories import CodeSnapshotReadRepository

    host = _snapshot_host()
    ready = _create_snapshot(host, project_id="project-a", status="ready", key="ready")
    pending = _create_snapshot(host, project_id="project-a", status="pending", key="pending")
    foreign = _create_snapshot(host, project_id="project-b", status="ready", key="foreign")
    repository = CodeSnapshotReadRepository(host.context().data)

    record = repository.get_ready_for_project("project-a", ready.key.id)

    assert record.content_hash == "hash-abc123"
    assert repository.get_ready_for_project("project-a", pending.key.id) is None
    assert repository.get_ready_for_project("project-a", foreign.key.id) is None
