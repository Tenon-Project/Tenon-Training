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
        "RunSavedView",
        fields={
            "id": "uuid",
            "project_id": "str",
            "experiment_id": "str",
            "name": "str",
            "query_json": "json",
            "columns_json": "json",
            "chart_config_json": "json",
            "owner_user_id": "int",
            "is_shared": "bool",
            "created_at": "datetime",
            "updated_at": "datetime",
            "version": "int",
            "idempotency_key": "str",
        },
        operations=("list", "create", "update", "delete"),
        readable_fields=(
            "project_id",
            "experiment_id",
            "name",
            "query_json",
            "columns_json",
            "chart_config_json",
            "owner_user_id",
            "is_shared",
            "created_at",
            "updated_at",
            "version",
            "idempotency_key",
        ),
        writable_fields=(
            "project_id",
            "experiment_id",
            "name",
            "query_json",
            "columns_json",
            "chart_config_json",
            "owner_user_id",
            "is_shared",
        ),
        filters={
            "id": ("eq",),
            "project_id": ("eq",),
            "owner_user_id": ("eq",),
            "is_shared": ("eq",),
            "name": ("eq",),
        },
        ordering=("updated_at", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
        named_queries=(
            {
                "name": "saved_views_by_project_count",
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


def _draft(project_id: str, *, owner_user_id: int, name: str = "view"):
    from backend.repositories.saved_views import SavedViewDraft

    return SavedViewDraft(
        project_id=project_id,
        owner_user_id=owner_user_id,
        name=name,
        query={"query": "loss"},
        columns=("state",),
        chart_config={},
    )


def test_v3_saved_view_service_requires_member_and_actor_owned_draft():
    from backend.services.v3_saved_views import SavedViewV3Service

    host = _host()
    project_id = _project(host, owner_user_id=7)
    service = SavedViewV3Service(host.context().data)

    created = service.create(actor_user_id=7, draft=_draft(project_id, owner_user_id=7), idempotency_key="view-a")

    assert created.owner_user_id == 7
    with pytest.raises(ValueError, match="actor_user_id"):
        service.create(actor_user_id=True, draft=_draft(project_id, owner_user_id=7), idempotency_key="invalid-actor")
    with pytest.raises(PermissionError, match="owner_user_id"):
        service.create(actor_user_id=7, draft=_draft(project_id, owner_user_id=8), idempotency_key="forged-owner")
    with pytest.raises(PermissionError, match="不是项目成员"):
        service.create(actor_user_id=8, draft=_draft(project_id, owner_user_id=8), idempotency_key="not-member")


def test_v3_saved_view_service_scopes_reads_and_owner_mutations_to_project():
    from backend.repositories.saved_views import SavedViewUpdate
    from backend.services.v3_saved_views import SavedViewV3Service

    host = _host()
    project_a = _project(host, owner_user_id=7)
    project_b = _project(host, owner_user_id=8)
    host.context().data.repository("ProjectMember").create(
        CreateRecord({"project_id": project_a, "user_id": 8, "role": "developer"}),
        idempotency_key="member-a-8",
    )
    service = SavedViewV3Service(host.context().data)
    private = service.create(
        actor_user_id=7,
        draft=_draft(project_a, owner_user_id=7, name="private"),
        idempotency_key="private-a",
    )
    shared = service.create(
        actor_user_id=7,
        draft=_draft(project_a, owner_user_id=7, name="shared"),
        idempotency_key="shared-a",
    )
    service.update(
        actor_user_id=7,
        project_id=project_a,
        view_id=shared.id,
        update=SavedViewUpdate(is_shared=True),
    )

    visible = service.list_visible(actor_user_id=8, project_id=project_a)

    assert tuple(record.id for record in visible.records) == (shared.id,)
    assert service.get_visible(actor_user_id=8, project_id=project_a, view_id=private.id) is None
    with pytest.raises(PermissionError, match="保存视图不存在或无权修改"):
        service.update(
            actor_user_id=8,
            project_id=project_a,
            view_id=shared.id,
            update=SavedViewUpdate(name="not-allowed"),
        )
    assert service.delete(actor_user_id=8, project_id=project_a, view_id=shared.id) is False
    with pytest.raises(PermissionError, match="不是项目成员"):
        service.get_visible(actor_user_id=7, project_id=project_b, view_id=private.id)


def test_v3_saved_view_live_facade_and_superuser_paths_preserve_json_contract():
    from backend.dtos import ActorContext
    from backend.services.run_views import (
        create_saved_view,
        delete_saved_view,
        get_saved_view,
        list_saved_views,
        update_saved_view,
    )

    host = _host()
    project_id = _project(host, owner_user_id=7)
    data = host.context().data
    created = create_saved_view(
        data,
        ActorContext(user_id=7),
        project_id,
        idempotency_key="live-view",
        name="view",
        query_json={"query": "loss"},
        columns_json=["status"],
    )

    assert created["query"] == {"query": "loss"}
    assert get_saved_view(data, ActorContext(user_id=7), project_id, created["id"])["columns"] == ["status"]
    assert [item["id"] for item in list_saved_views(
        data, ActorContext(user_id=99, is_superuser=True), project_id,
    )] == [created["id"]]
    updated = update_saved_view(
        data,
        ActorContext(user_id=99, is_superuser=True),
        project_id,
        created["id"],
        name="admin-updated",
    )
    assert updated["name"] == "admin-updated"
    delete_saved_view(
        data, ActorContext(user_id=99, is_superuser=True), project_id, created["id"],
    )
    assert list_saved_views(data, ActorContext(user_id=7), project_id) == []
