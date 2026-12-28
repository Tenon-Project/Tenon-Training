"""V3 数据集消费档案服务测试。

验证消费档案按 (数据集版本, 提供方插件, 模板) 幂等 upsert 并带
CAS 版本推进、伪造提供方与跨项目 IDOR 在写入前拒绝、解析档案时
强制校验当前项目与已选数据集版本、列表超过声明上限与宿主畸形
payload 的 fail-closed 行为。
"""
from __future__ import annotations

from uuid import uuid4

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


def _host() -> FakeHost:
    """构造声明数据集消费相关 v3 模型的 FakeHost。

    Returns:
        已声明 Project、ProjectMember、DatasetVersion 与
        DatasetConsumptionProfile 的 FakeHost。
    """
    return FakeHost(plugin_id="training-core").declare_model(
        "Project",
        fields={"id": "uuid", "owner_user_id": "int", "name": "str"},
        operations=("list", "create"),
        readable_fields=("owner_user_id", "name"),
        writable_fields=("owner_user_id", "name"),
        filters={"id": ("eq",), "owner_user_id": ("eq",)},
        ordering=("id",),
    ).declare_model(
        "ProjectMember",
        fields={"id": "uuid", "project_id": "uuid", "user_id": "int", "role": "str"},
        operations=("list", "create"),
        readable_fields=("project_id", "user_id", "role"),
        writable_fields=("project_id", "user_id", "role"),
        filters={"project_id": ("eq",), "user_id": ("eq",)},
        ordering=("id",),
    ).declare_model(
        "DatasetVersion",
        fields={
            "id": "uuid", "dataset_id": "uuid", "project_id": "uuid", "version": "str",
            "content_hash": "str", "manifest_object_key": "str", "total_size_bytes": "int",
            "source_uri": "str", "branch_id": "str", "parent_version_id": "str",
            "created_by_id": "int", "created_at": "datetime",
        },
        operations=("list", "create"),
        readable_fields=(
            "dataset_id", "project_id", "version", "content_hash", "manifest_object_key",
            "total_size_bytes", "source_uri", "branch_id", "parent_version_id",
            "created_by_id", "created_at",
        ),
        writable_fields=(
            "dataset_id", "project_id", "version", "content_hash", "manifest_object_key",
            "total_size_bytes", "source_uri", "branch_id", "parent_version_id", "created_by_id",
        ),
        filters={"id": ("eq",), "project_id": ("eq",)},
        ordering=("id",),
        version_field="",
        auto_now_add_fields=("created_at",),
    ).declare_model(
        "DatasetConsumptionProfile",
        fields={
            "id": "uuid", "version": "int", "idempotency_key": "str",
            "project_id": "uuid", "dataset_version_id": "uuid",
            "provider_plugin_id": "str", "template_id": "str", "display_name": "str",
            "data_entry_path": "str", "entrypoint": "str", "args_json": "json",
            "environment_requirement": "str", "validation_json": "json",
            "created_at": "datetime",
        },
        operations=("list", "create", "update"),
        readable_fields=(
            "project_id", "dataset_version_id", "provider_plugin_id", "template_id",
            "display_name", "data_entry_path", "entrypoint", "args_json",
            "environment_requirement", "validation_json", "created_at", "version",
        ),
        writable_fields=(
            "project_id", "dataset_version_id", "provider_plugin_id", "template_id",
            "display_name", "data_entry_path", "entrypoint", "args_json",
            "environment_requirement", "validation_json",
        ),
        filters={
            "id": ("eq",), "dataset_version_id": ("eq",),
            "provider_plugin_id": ("eq",), "template_id": ("eq",),
        },
        ordering=("provider_plugin_id", "template_id", "id"),
        idempotency_field="idempotency_key",
        auto_now_add_fields=("created_at",),
    )


def _project(host: FakeHost, *, owner_user_id: int = 7) -> str:
    """创建项目并返回其 ID 字符串。

    Args:
        host: FakeHost 实例。
        owner_user_id: 项目所有者用户 ID，缺省 7。

    Returns:
        项目 ID 字符串。
    """
    record = host.context().data.repository("Project").create(
        CreateRecord({"owner_user_id": owner_user_id, "name": "project"}),
        idempotency_key=f"project-{owner_user_id}-{uuid4()}",
    )
    return str(record.key.id)


def _version(host: FakeHost, project_id: str, *, creator: int = 7) -> str:
    """在指定项目下创建数据集版本并返回其 ID。

    Args:
        host: FakeHost 实例。
        project_id: 所属项目 ID。
        creator: 创建者用户 ID，缺省 7。

    Returns:
        数据集版本 ID 字符串。
    """
    record = host.context().data.repository("DatasetVersion").create(
        CreateRecord({
            "dataset_id": str(uuid4()), "project_id": project_id, "version": "v1",
            "content_hash": "a" * 64, "manifest_object_key": "datasets/manifest.json",
            "total_size_bytes": 42, "source_uri": "", "branch_id": "",
            "parent_version_id": "", "created_by_id": creator,
        }),
        idempotency_key=f"dataset-version-{uuid4()}",
    )
    return str(record.key.id)


def _payload(version_id: str, **overrides: object) -> dict[str, object]:
    """构造消费档案注册 payload，可用 overrides 覆盖字段。

    Args:
        version_id: 数据集版本 ID。
        **overrides: 需要覆盖的字段键值。

    Returns:
        含提供方、模板与入口配置的 payload 字典。
    """
    payload: dict[str, object] = {
        "dataset_version_id": version_id,
        "provider_plugin_id": "dataset-provider",
        "template_id": "object-detection-v1",
        "display_name": "Object detection",
        "data_entry_path": "./data.yaml",
        "entrypoint": "yolo",
        "args": ["detect", "train", "data=/datasets/v1/data.yaml"],
        "environment_requirement": "ultralytics",
        "validation_summary": {"valid": True},
    }
    payload.update(overrides)
    return payload


def test_v3_consumption_register_upserts_with_cas_and_lists_stably(monkeypatch) -> None:
    """验证消费档案注册幂等 upsert：同键复用行且 CAS 版本推进、列表稳定。"""
    from backend.dtos import ActorContext
    from backend.services import dataset_consumption as service

    host = _host()
    project_id = _project(host)
    version_id = _version(host, project_id)
    data = host.context().data
    monkeypatch.setattr(service, "_current_caller_plugin_id", lambda: "dataset-provider")

    first = service.register_consumption_profile(data, ActorContext(user_id=7), _payload(version_id))
    second = service.register_consumption_profile(
        data,
        ActorContext(user_id=7),
        _payload(version_id, display_name="Updated", entrypoint="python", args=["train.py"]),
    )

    assert second.id == first.id
    assert second.display_name == "Updated"
    assert second.entrypoint == "python"
    assert second.args == ("train.py",)
    assert [item.id for item in service.list_consumption_profiles(
        data, ActorContext(user_id=7), version_id,
    )] == [first.id]
    row = host.gateway.declared_v3_models["DatasetConsumptionProfile"].rows[0]
    assert row["version"] == 2
    assert row["idempotency_key"] == f"consumption:{version_id}:dataset-provider:object-detection-v1"


def test_v3_consumption_rejects_forged_provider_and_project_idor_before_write(monkeypatch) -> None:
    """验证伪造提供方插件与跨项目 IDOR 均在写入前拒绝，不落任何档案行。"""
    from backend.dtos import ActorContext
    from backend.exceptions import CrossPluginAuthzError, IDORError
    from backend.services import dataset_consumption as service

    host = _host()
    project_id = _project(host)
    version_id = _version(host, project_id)
    data = host.context().data
    monkeypatch.setattr(service, "_current_caller_plugin_id", lambda: "other-plugin")

    with pytest.raises(CrossPluginAuthzError):
        service.register_consumption_profile(data, ActorContext(user_id=7), _payload(version_id))
    monkeypatch.setattr(service, "_current_caller_plugin_id", lambda: "dataset-provider")
    with pytest.raises(IDORError):
        service.register_consumption_profile(data, ActorContext(user_id=8), _payload(version_id))

    assert host.gateway.declared_v3_models["DatasetConsumptionProfile"].rows == []


def test_v3_consumption_resolve_requires_project_and_selected_version(monkeypatch) -> None:
    """验证解析消费档案强制校验当前项目归属与已选数据集版本。"""
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError
    from backend.services import dataset_consumption as service

    host = _host()
    project_id = _project(host)
    version_id = _version(host, project_id)
    data = host.context().data
    monkeypatch.setattr(service, "_current_caller_plugin_id", lambda: "dataset-provider")
    profile = service.register_consumption_profile(data, ActorContext(user_id=7), _payload(version_id))

    resolved = service.resolve_consumption_profile(
        data,
        ActorContext(user_id=7),
        profile.id,
        project_id=project_id,
        dataset_version_ids=(version_id,),
    )

    assert resolved.id == profile.id
    with pytest.raises(IDORError, match="当前项目"):
        service.resolve_consumption_profile(
            data, ActorContext(user_id=7), profile.id,
            project_id=str(uuid4()), dataset_version_ids=(version_id,),
        )
    with pytest.raises(IDORError, match="已选数据集版本"):
        service.resolve_consumption_profile(
            data, ActorContext(user_id=7), profile.id,
            project_id=project_id, dataset_version_ids=(str(uuid4()),),
        )


def test_v3_consumption_list_fails_closed_above_declared_limit() -> None:
    """验证版本消费档案数量超过声明上限时列表 fail-closed 抛错。"""
    from backend.repositories.dataset_consumption import DatasetConsumptionRepository

    host = _host()
    version_id = str(uuid4())
    repository = host.context().data.repository("DatasetConsumptionProfile")
    for index in range(201):
        repository.create(
            CreateRecord({
                "project_id": str(uuid4()), "dataset_version_id": version_id,
                "provider_plugin_id": f"provider-{index:03d}", "template_id": "template",
                "display_name": "profile", "data_entry_path": "data.yaml",
                "entrypoint": "train", "args_json": [],
                "environment_requirement": "", "validation_json": {},
            }),
            idempotency_key=f"profile-{index}",
        )

    with pytest.raises(ValueError, match="数量超过上限"):
        DatasetConsumptionRepository(host.context().data).list_for_version(version_id)


def test_v3_consumption_rejects_malformed_host_payload() -> None:
    """验证宿主返回畸形 payload（args 非数组）时列表拒绝。"""
    from backend.repositories.dataset_consumption import DatasetConsumptionRepository

    host = _host()
    version_id = str(uuid4())
    host.gateway.declared_v3_models["DatasetConsumptionProfile"].rows.append({
        "id": str(uuid4()), "version": 1, "idempotency_key": "malformed",
        "project_id": str(uuid4()), "dataset_version_id": version_id,
        "provider_plugin_id": "provider", "template_id": "template",
        "display_name": "profile", "data_entry_path": "data.yaml",
        "entrypoint": "train", "args_json": "not-an-array",
        "environment_requirement": "", "validation_json": {},
        "created_at": "2026-07-17T00:00:00+00:00",
    })

    with pytest.raises(ValueError, match="args 无效"):
        DatasetConsumptionRepository(host.context().data).list_for_version(version_id)
