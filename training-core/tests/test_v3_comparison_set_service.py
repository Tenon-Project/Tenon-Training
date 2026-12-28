from __future__ import annotations

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost
from training_core_manifest_utils import declare_fake_guard


def _host() -> FakeHost:
    return declare_fake_guard(FakeHost(plugin_id="training-core"), "ProjectDeletionIntent").declare_model(
        "Project",
        fields={"id": "uuid", "owner_user_id": "int", "name": "str", "membership_version":"int"},
        operations=("list", "create", "get", "update"),
        readable_fields=("owner_user_id", "name", "membership_version"),
        writable_fields=("owner_user_id", "name", "membership_version"),
        filters={"id": ("eq",), "owner_user_id": ("eq",)},
        ordering=("id",),
    ).declare_model(
        "ProjectMember",
        fields={"id": "uuid", "project_id": "str", "user_id": "int", "role": "str"},
        operations=("list", "create"),
        readable_fields=("project_id", "user_id", "role"),
        writable_fields=("project_id", "user_id", "role"),
        filters={"project_id": ("eq",), "user_id": ("eq",)},
        ordering=("id",),
    ).declare_model(
        "TrackingRun",
        fields={"id": "uuid", "project_id": "str", "name": "str"},
        operations=("list", "create"),
        readable_fields=("project_id", "name"),
        writable_fields=("project_id", "name"),
        filters={"id": ("in",), "project_id": ("eq",)},
        ordering=("id",),
    ).declare_model(
        "RunComparisonSet",
        fields={
            "id": "uuid",
            "project_id": "str",
            "name": "str",
            "run_ids_json": "json",
            "metric_names_json": "json",
            "param_keys_json": "json",
            "owner_user_id": "int",
            "created_at": "datetime",
            "updated_at": "datetime",
            "version": "int",
            "idempotency_key": "str",
        },
        operations=("list", "create", "update", "delete"),
        readable_fields=(
            "project_id",
            "name",
            "run_ids_json",
            "metric_names_json",
            "param_keys_json",
            "owner_user_id",
            "created_at",
            "updated_at",
            "version",
            "idempotency_key",
        ),
        writable_fields=("project_id", "name", "run_ids_json", "metric_names_json", "param_keys_json", "owner_user_id"),
        filters={"id": ("eq",), "project_id": ("eq",), "owner_user_id": ("eq",), "name": ("eq",)},
        ordering=("updated_at", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
        named_queries=(
            {
                "name": "comparison_sets_by_project_count",
                "result": "scalar",
                "filters": {"project_id": ("eq",)},
                "aggregate": "count",
                "field": "id",
            },
        ),
    )


def _project(host: FakeHost, *, owner_user_id: int) -> str:
    record = host.context().data.repository("Project").create(
        CreateRecord({"owner_user_id": owner_user_id, "name": "project", "membership_version":1}),
        idempotency_key=f"project-{owner_user_id}",
    )
    return str(record.key.id)


def _run(host: FakeHost, *, project_id: str, key: str) -> str:
    record = host.context().data.repository("TrackingRun").create(
        CreateRecord({"project_id": project_id, "name": key}),
        idempotency_key=key,
    )
    return str(record.key.id)


def _draft(project_id: str, *, owner_user_id: int, run_id: str, name: str = "comparison"):
    from backend.repositories.comparison_sets import ComparisonSetDraft

    return ComparisonSetDraft(
        project_id=project_id,
        owner_user_id=owner_user_id,
        name=name,
        run_ids=(run_id,),
        metric_names=("loss",),
    )


def test_v3_comparison_set_service_requires_member_and_actor_owned_draft():
    from backend.services.v3_comparison_sets import ComparisonSetV3Service

    host = _host()
    project_id = _project(host, owner_user_id=7)
    run_id = _run(host, project_id=project_id, key="run-a")
    service = ComparisonSetV3Service(host.context().data)

    created = service.create(actor_user_id=7, draft=_draft(project_id, owner_user_id=7, run_id=run_id), idempotency_key="set-a")

    assert created.owner_user_id == 7
    with pytest.raises(PermissionError, match="owner_user_id"):
        service.create(actor_user_id=7, draft=_draft(project_id, owner_user_id=8, run_id=run_id), idempotency_key="forged-owner")
    with pytest.raises(PermissionError, match="不是项目成员"):
        service.create(actor_user_id=8, draft=_draft(project_id, owner_user_id=8, run_id=run_id), idempotency_key="not-member")


def test_v3_comparison_set_service_scopes_owner_operations_and_project_ids():
    from backend.repositories.comparison_sets import ComparisonSetUpdate
    from backend.services.v3_comparison_sets import ComparisonSetV3Service

    host = _host()
    project_a = _project(host, owner_user_id=7)
    project_b = _project(host, owner_user_id=9)
    run_id = _run(host, project_id=project_a, key="run-a")
    host.context().data.repository("ProjectMember").create(
        CreateRecord({"project_id": project_a, "user_id": 8, "role": "developer"}),
        idempotency_key="member-a-8",
    )
    service = ComparisonSetV3Service(host.context().data)
    created = service.create(
        actor_user_id=7,
        draft=_draft(project_a, owner_user_id=7, run_id=run_id),
        idempotency_key="set-a",
    )

    assert service.list_owned(actor_user_id=8, project_id=project_a).records == ()
    with pytest.raises(PermissionError, match="对比集不存在或无权修改"):
        service.update(
            actor_user_id=8,
            project_id=project_a,
            set_id=created.id,
            update=ComparisonSetUpdate(name="not-allowed"),
        )
    assert service.delete(actor_user_id=8, project_id=project_a, set_id=created.id) is False
    with pytest.raises(PermissionError, match="不是项目成员"):
        service.get_owned(actor_user_id=7, project_id=project_b, set_id=created.id)


def test_v3_comparison_set_live_facade_and_superuser_paths_preserve_json_contract():
    from backend.dtos import ActorContext
    from backend.services.run_views import (
        create_comparison_set,
        delete_comparison_set,
        get_comparison_set,
        list_comparison_sets,
        update_comparison_set,
    )

    host = _host()
    project_id = _project(host, owner_user_id=7)
    run_id = _run(host, project_id=project_id, key="live-run")
    data = host.context().data
    created = create_comparison_set(
        data,
        ActorContext(user_id=7),
        project_id,
        idempotency_key="live-set",
        name="set",
        run_ids=[run_id],
        metric_names=["loss"],
    )

    assert created["run_ids"] == [run_id]
    assert get_comparison_set(
        data, ActorContext(user_id=99, is_superuser=True), project_id, created["id"],
    )["metric_names"] == ["loss"]
    assert [item["id"] for item in list_comparison_sets(
        data, ActorContext(user_id=99, is_superuser=True), project_id,
    )] == [created["id"]]
    updated = update_comparison_set(
        data,
        ActorContext(user_id=99, is_superuser=True),
        project_id,
        created["id"],
        name="admin-updated",
    )
    assert updated["name"] == "admin-updated"
    delete_comparison_set(
        data, ActorContext(user_id=99, is_superuser=True), project_id, created["id"],
    )
    assert list_comparison_sets(data, ActorContext(user_id=7), project_id) == []
