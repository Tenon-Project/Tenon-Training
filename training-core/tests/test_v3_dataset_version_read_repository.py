from __future__ import annotations

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost


def _dataset_version_host() -> FakeHost:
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
    from backend.repositories.dataset_version_reads import DatasetVersionReadRepository

    host = _dataset_version_host()
    owned = _create_version(host, project_id="project-a", key="dataset-a")
    repository = DatasetVersionReadRepository(host.context().data)

    record = repository.get_for_project("project-a", owned.key.id)

    assert record.id == str(owned.key.id)
    assert record.manifest_object_key == "datasets/project-a/manifest.json"
    assert repository.get_for_project("project-b", owned.key.id) is None


def test_v3_dataset_version_read_repository_accepts_uuid_format_variants():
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
