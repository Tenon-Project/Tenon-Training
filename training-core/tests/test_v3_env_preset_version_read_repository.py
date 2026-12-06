from __future__ import annotations

from types import MappingProxyType

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost


def _env_version_host() -> FakeHost:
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
