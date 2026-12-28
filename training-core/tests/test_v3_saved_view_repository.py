from __future__ import annotations

import pytest

from src.plugin_sdk.testing import FakeHost
from training_core_manifest_utils import declare_fake_guard


def _saved_view_host() -> FakeHost:
    host = declare_fake_guard(FakeHost(plugin_id="training-core"), "ProjectDeletionIntent").declare_model(
        "Project", fields={"id":"str","membership_version":"int"},
        operations=("get","update"), readable_fields=("membership_version",), writable_fields=("membership_version",),
    ).declare_model(
        "Experiment", fields={"id":"str","project_id":"str"},
        operations=("get",), readable_fields=("project_id",), writable_fields=(),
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
    host.gateway.declared_v3_models["Project"].rows.extend({"id":p,"membership_version":1} for p in ("project-a","project-b"))
    host.gateway.declared_v3_models["Experiment"].rows.append({"id":"experiment-a","project_id":"project-a"})
    return host


def test_v3_saved_view_repository_scopes_visibility_and_owner_mutations():
    from backend.repositories.saved_views import SavedViewDraft, SavedViewRepository, SavedViewUpdate

    repository = SavedViewRepository(_saved_view_host().context().data)
    owned = repository.create(
        SavedViewDraft(
            project_id="project-a",
            owner_user_id=7,
            name="mine",
            query={"query": "loss"},
            columns=("state",),
            chart_config={},
        ),
        idempotency_key="view-a",
    )
    shared = repository.create(
        SavedViewDraft(
            project_id="project-a",
            owner_user_id=8,
            name="shared",
            query={},
            columns=(),
            chart_config={},
            is_shared=True,
        ),
        idempotency_key="view-b",
    )
    private = repository.create(
        SavedViewDraft(
            project_id="project-a",
            owner_user_id=8,
            name="private",
            query={},
            columns=(),
            chart_config={},
        ),
        idempotency_key="view-c",
    )

    visible = repository.list_visible("project-a", viewer_user_id=7)
    shared_only = repository.list_visible("project-a", viewer_user_id=7, shared_only=True)

    assert {record.id for record in visible.records} == {owned.id, shared.id}
    assert tuple(record.id for record in shared_only.records) == (shared.id,)
    assert repository.get_visible("project-a", viewer_user_id=7, view_id=private.id) is None
    updated = repository.update_owned(
        "project-a",
        owner_user_id=7,
        view_id=owned.id,
        update=SavedViewUpdate(name="renamed", is_shared=True),
    )
    assert updated.name == "renamed"
    assert updated.version == owned.version + 1
    assert repository.delete_owned("project-a", owner_user_id=8, view_id=owned.id) is False
    assert repository.delete_owned("project-a", owner_user_id=7, view_id=owned.id) is True
    assert repository.get_visible("project-a", viewer_user_id=7, view_id=owned.id) is None


def test_v3_saved_view_repository_uses_fixed_project_count_and_owner_name_query():
    from backend.repositories.saved_views import SavedViewDraft, SavedViewRepository

    host = _saved_view_host()
    repository = SavedViewRepository(host.context().data)
    created = repository.create(
        SavedViewDraft(
            project_id="project-a",
            owner_user_id=7,
            name="mine",
            query={},
            columns=(),
            chart_config={},
        ),
        idempotency_key="view-a",
    )

    assert repository.count_for_project("project-a") == 1
    assert repository.get_owned_by_name("project-a", owner_user_id=7, name="mine").id == created.id
    operation, (request,), _kwargs = host.gateway.calls[-2]
    assert operation == "data:RunSavedView:query_named"
    assert request.name == "saved_views_by_project_count"


def test_v3_saved_view_repository_rolls_back_201st_record_and_allows_replay():
    from backend.repositories.saved_views import SavedViewDraft, SavedViewRepository

    repository = SavedViewRepository(_saved_view_host().context().data)
    first = None
    for index in range(200):
        record = repository.create(
            SavedViewDraft(
                project_id="project-a", owner_user_id=7, name=f"view-{index}",
                query={}, columns=(), chart_config={},
            ),
            idempotency_key=f"view-{index}",
        )
        first = first or record
    replay = repository.create(
        SavedViewDraft(
            project_id="project-a", owner_user_id=7, name="view-0",
            query={}, columns=(), chart_config={},
        ),
        idempotency_key="view-0",
    )
    with pytest.raises(ValueError, match="数量已达上限"):
        repository.create(
            SavedViewDraft(
                project_id="project-a", owner_user_id=7, name="overflow",
                query={}, columns=(), chart_config={},
            ),
            idempotency_key="view-overflow",
        )

    assert replay.id == first.id
    assert repository.count_for_project("project-a") == 200
