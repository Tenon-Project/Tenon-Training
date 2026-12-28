"""V3 环境预设版本读取仓储测试。

验证 get_for_project 详情与 list_for_preset 列表均限定项目作用域，
spec_json 以冻结映射返回，跨项目访问不可见。
"""
from __future__ import annotations

from types import MappingProxyType

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost


def _env_version_host() -> FakeHost:
    """构造声明 EnvPresetVersion 读取模型的 FakeHost。

    Returns:
        已声明 EnvPresetVersion 模型（按 version 排序）的 FakeHost。
    """
    return FakeHost(plugin_id="training-core").declare_model(
        "EnvPresetVersion",
        fields={
            "id": "uuid",
            "preset_id": "str",
            "project_id": "str",
            "version": "int",
            "kind": "str",
            "spec_json": "json",
            "created_by_id": "int",
            "created_at": "datetime",
        },
        operations=("list", "create"),
        readable_fields=(
            "preset_id",
            "project_id",
            "version",
            "kind",
            "spec_json",
            "created_by_id",
            "created_at",
        ),
        writable_fields=(
            "preset_id",
            "project_id",
            "version",
            "kind",
            "spec_json",
            "created_by_id",
        ),
        filters={"id": ("eq",), "preset_id": ("eq",), "project_id": ("eq",)},
        ordering=("version", "id"),
        version_field="",
    )


def _create_env_version(host: FakeHost, *, project_id: str, preset_id: str, version: int, key: str):
    """创建指定项目与预设的环境版本记录。

    Args:
        host: FakeHost 实例。
        project_id: 所属项目 ID。
        preset_id: 所属预设 ID。
        version: 预设版本号。
        key: 幂等键。

    Returns:
        创建出的 EnvPresetVersion 记录对象。
    """
    return host.context().data.repository("EnvPresetVersion").create(
        CreateRecord({
            "preset_id": preset_id,
            "project_id": project_id,
            "version": version,
            "kind": "docker",
            "spec_json": {"docker_image": "pytorch:latest"},
            "created_by_id": 7,
        }),
        idempotency_key=key,
    )


def test_v3_env_preset_version_read_repository_scopes_detail_to_project():
    """验证环境版本详情读取限定项目作用域且 spec_json 返回冻结映射。"""
    from backend.repositories import EnvPresetVersionReadRepository

    host = _env_version_host()
    owned = _create_env_version(
        host,
        project_id="project-a",
        preset_id="preset-a",
        version=1,
        key="env-a",
    )
    repository = EnvPresetVersionReadRepository(host.context().data)

    record = repository.get_for_project("project-a", owned.key.id)

    assert record.id == str(owned.key.id)
    assert record.spec_json == MappingProxyType({"docker_image": "pytorch:latest"})
    assert repository.get_for_project("project-b", owned.key.id) is None


def test_v3_env_preset_version_read_repository_scopes_preset_version_list():
    """验证预设版本列表限定项目作用域，仅含本项目版本且按版本号排序。"""
    from backend.repositories.env_preset_version_reads import EnvPresetVersionReadRepository

    host = _env_version_host()
    _create_env_version(
        host,
        project_id="project-a",
        preset_id="preset-a",
        version=1,
        key="env-a-1",
    )
    _create_env_version(
        host,
        project_id="project-a",
        preset_id="preset-a",
        version=2,
        key="env-a-2",
    )
    _create_env_version(
        host,
        project_id="project-b",
        preset_id="preset-a",
        version=1,
        key="env-b-1",
    )
    repository = EnvPresetVersionReadRepository(host.context().data)

    page = repository.list_for_preset("project-a", "preset-a")

    assert page.total == 2
    assert [record.version for record in page.records] == [1, 2]
