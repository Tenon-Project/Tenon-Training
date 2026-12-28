"""V3 数据集版本读取仓储测试。

验证 require_for_project / get_for_project 的项目作用域隔离
（跨项目版本拒绝、详情返回 None）、UUID 格式变体归一化等价且不
放宽项目边界。
"""
from __future__ import annotations

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost


def _dataset_version_host() -> FakeHost:
    """构造声明 DatasetVersion 读取模型的 FakeHost。

    Returns:
        已声明 DatasetVersion 模型（支持 id 的 eq/in 过滤）的 FakeHost。
    """
    return FakeHost(plugin_id="training-core").declare_model(
        "DatasetVersion",
        fields={
            "id": "uuid",
            "dataset_id": "str",
            "project_id": "str",
            "version": "str",
            "content_hash": "str",
            "manifest_object_key": "str",
            "total_size_bytes": "int",
            "source_uri": "str",
            "branch_id": "str",
            "parent_version_id": "str",
            "created_by_id": "int",
            "created_at": "datetime",
        },
        operations=("list", "create"),
        readable_fields=(
            "dataset_id",
            "project_id",
            "version",
            "content_hash",
            "manifest_object_key",
            "total_size_bytes",
            "source_uri",
            "branch_id",
            "parent_version_id",
            "created_by_id",
            "created_at",
        ),
        writable_fields=(
            "dataset_id",
            "project_id",
            "version",
            "content_hash",
            "manifest_object_key",
            "total_size_bytes",
            "source_uri",
            "branch_id",
            "parent_version_id",
            "created_by_id",
        ),
        filters={"id": ("eq", "in"), "project_id": ("eq",)},
        ordering=("id",),
        version_field="",
    )


def _create_version(host: FakeHost, *, project_id: str, key: str):
    """在指定项目下创建数据集版本记录。

    Args:
        host: FakeHost 实例。
        project_id: 所属项目 ID。
        key: 幂等键。

    Returns:
        创建出的 DatasetVersion 记录对象。
    """
    return host.context().data.repository("DatasetVersion").create(
        CreateRecord({
            "dataset_id": f"dataset-{project_id}",
            "project_id": project_id,
            "version": "v1",
            "content_hash": f"hash-{project_id}",
            "manifest_object_key": f"datasets/{project_id}/manifest.json",
            "total_size_bytes": 1024,
            "source_uri": "",
            "branch_id": "main",
            "parent_version_id": "",
            "created_by_id": 7,
        }),
        idempotency_key=key,
    )


def test_v3_dataset_version_read_repository_rejects_cross_project_input_versions():
    """验证批量读取要求版本属于当前项目，跨项目版本抛 PermissionError。"""
    from backend.repositories import DatasetVersionReadRepository

    host = _dataset_version_host()
    owned = _create_version(host, project_id="project-a", key="dataset-a")
    foreign = _create_version(host, project_id="project-b", key="dataset-b")
    repository = DatasetVersionReadRepository(host.context().data)

    records = repository.require_for_project("project-a", (owned.key.id,))

    assert records[0].content_hash == "hash-project-a"
    with pytest.raises(PermissionError, match="不属于当前项目"):
        repository.require_for_project("project-a", (foreign.key.id,))


def test_v3_dataset_version_read_repository_scopes_detail_to_project():
    """验证单条详情读取限定项目作用域，跨项目返回 None。"""
    from backend.repositories.dataset_version_reads import DatasetVersionReadRepository

    host = _dataset_version_host()
    owned = _create_version(host, project_id="project-a", key="dataset-a")
    repository = DatasetVersionReadRepository(host.context().data)

    record = repository.get_for_project("project-a", owned.key.id)

    assert record.id == str(owned.key.id)
    assert record.manifest_object_key == "datasets/project-a/manifest.json"
    assert repository.get_for_project("project-b", owned.key.id) is None


def test_v3_dataset_version_read_repository_accepts_uuid_format_variants():
    """验证 UUID 格式变体与规范形等价，且不放宽项目边界。"""
    from backend.repositories.dataset_version_reads import DatasetVersionReadRepository

    host = _dataset_version_host()
    owned = _create_version(host, project_id="project-a", key="dataset-a")
    foreign = _create_version(host, project_id="project-b", key="dataset-b")
    repository = DatasetVersionReadRepository(host.context().data)

    # 无连字符或大写 UUID 应与规范形式等价。
    variant = str(owned.key.id).replace("-", "").upper()
    records = repository.require_for_project("project-a", (variant,))
    assert records[0].id == str(owned.key.id)
    detail = repository.get_for_project("project-a", str(owned.key.id).replace("-", ""))
    assert detail is not None and detail.id == str(owned.key.id)

    # 外部项目的变体 id 仍被拒绝（归一化不放宽项目边界）
    with pytest.raises(PermissionError, match="不属于当前项目"):
        repository.require_for_project("project-a", (str(foreign.key.id).replace("-", ""),))
    assert repository.get_for_project("project-b", variant) is None
