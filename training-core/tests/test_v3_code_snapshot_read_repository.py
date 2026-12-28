"""V3 代码快照读取仓储测试。

验证 get_ready_for_project 只返回指定项目下 ready 状态的快照，
pending 状态与跨项目快照一律不可见。
"""
from __future__ import annotations

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost


def _snapshot_host() -> FakeHost:
    """构造声明 CodeSnapshot 读取模型的 FakeHost。

    Returns:
        已声明 CodeSnapshot 模型（含 created_at 排序）的 FakeHost。
    """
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
    """创建指定项目与状态的代码快照记录。

    Args:
        host: FakeHost 实例。
        project_id: 所属项目 ID。
        status: 快照状态。
        key: 幂等键。

    Returns:
        创建出的 CodeSnapshot 记录对象。
    """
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
    """验证读取仓储只返回本项目 ready 快照，pending 与跨项目快照不可见。"""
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
