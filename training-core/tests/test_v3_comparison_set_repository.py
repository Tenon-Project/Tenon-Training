from __future__ import annotations

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost
from training_core_manifest_utils import declare_fake_guard


def _comparison_host() -> FakeHost:
    host = declare_fake_guard(FakeHost(plugin_id="training-core"), "ProjectDeletionIntent").declare_model(
        "Project", fields={"id":"str","membership_version":"int"},
        operations=("get","update"), readable_fields=("membership_version",), writable_fields=("membership_version",),
    ).declare_model(
        "Experiment", fields={"id":"str","project_id":"str"},
        operations=("get",), readable_fields=("project_id",), writable_fields=(),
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
        writable_fields=(
            "project_id",
            "name",
            "run_ids_json",
            "metric_names_json",
            "param_keys_json",
            "owner_user_id",
        ),
        filters={
            "id": ("eq",),
            "project_id": ("eq",),
            "owner_user_id": ("eq",),
            "name": ("eq",),
        },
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
    host.gateway.declared_v3_models["Project"].rows.extend({"id":p,"membership_version":1} for p in ("project-a","project-b"))
    host.gateway.declared_v3_models["Experiment"].rows.append({"id":"experiment-a","project_id":"project-a"})
    return host


def _seed_run(host: FakeHost, *, project_id: str, name: str, key: str) -> str:
    return str(host.context().data.repository("TrackingRun").create(
        CreateRecord({"project_id": project_id, "name": name}),
        idempotency_key=key,
    ).key.id)


def test_v3_comparison_set_repository_rejects_cross_project_runs_and_owner_writes():
    from backend.repositories.comparison_sets import (
        ComparisonSetDraft,
        ComparisonSetRepository,
        ComparisonSetUpdate,
    )

    host = _comparison_host()
    owned_run = _seed_run(host, project_id="project-a", name="owned", key="run-a")
    foreign_run = _seed_run(host, project_id="project-b", name="foreign", key="run-b")
    repository = ComparisonSetRepository(host.context().data)
    created = repository.create(
        ComparisonSetDraft(
            project_id="project-a",
            owner_user_id=7,
            name="baseline",
            run_ids=(owned_run,),
            metric_names=("loss",),
            param_keys=("lr",),
        ),
        idempotency_key="comparison-a",
    )

    with pytest.raises(PermissionError):
        repository.create(
            ComparisonSetDraft(
                project_id="project-a",
                owner_user_id=7,
                name="invalid",
                run_ids=(foreign_run,),
            ),
            idempotency_key="comparison-b",
        )
    with pytest.raises(PermissionError):
        repository.update_owned(
            "project-a",
            owner_user_id=7,
            set_id=created.id,
            update=ComparisonSetUpdate(run_ids=(foreign_run,)),
        )
    updated = repository.update_owned(
        "project-a",
        owner_user_id=7,
        set_id=created.id,
        update=ComparisonSetUpdate(name="renamed", metric_names=("accuracy",)),
    )
    assert updated.name == "renamed"
    assert updated.metric_names == ("accuracy",)
    assert repository.delete_owned("project-a", owner_user_id=8, set_id=created.id) is False
    assert repository.delete_owned("project-a", owner_user_id=7, set_id=created.id) is True


def test_v3_comparison_set_repository_uses_fixed_project_count_and_owner_name_lookup():
    from backend.repositories.comparison_sets import ComparisonSetDraft, ComparisonSetRepository

    host = _comparison_host()
    run_id = _seed_run(host, project_id="project-a", name="owned", key="run-a")
    repository = ComparisonSetRepository(host.context().data)
    created = repository.create(
        ComparisonSetDraft(
            project_id="project-a",
            owner_user_id=7,
            name="baseline",
            run_ids=(run_id,),
        ),
        idempotency_key="comparison-a",
    )

    assert repository.count_for_project("project-a") == 1
    assert repository.get_owned_by_name("project-a", owner_user_id=7, name="baseline").id == created.id


def test_v3_comparison_set_repository_rolls_back_201st_record_and_allows_replay():
    from backend.repositories.comparison_sets import ComparisonSetDraft, ComparisonSetRepository

    host = _comparison_host()
    run_id = _seed_run(host, project_id="project-a", name="owned", key="capacity-run")
    repository = ComparisonSetRepository(host.context().data)
    first = None
    for index in range(200):
        record = repository.create(
            ComparisonSetDraft(
                project_id="project-a", owner_user_id=7,
                name=f"set-{index}", run_ids=(run_id,),
            ),
            idempotency_key=f"set-{index}",
        )
        first = first or record
    replay = repository.create(
        ComparisonSetDraft(
            project_id="project-a", owner_user_id=7,
            name="set-0", run_ids=(run_id,),
        ),
        idempotency_key="set-0",
    )
    with pytest.raises(ValueError, match="数量已达上限"):
        repository.create(
            ComparisonSetDraft(
                project_id="project-a", owner_user_id=7,
                name="overflow", run_ids=(run_id,),
            ),
            idempotency_key="set-overflow",
        )

    assert replay.id == first.id
    assert repository.count_for_project("project-a") == 200


def test_v3_comparison_set_repository_accepts_run_id_uuid_format_variants():
    from backend.repositories.comparison_sets import ComparisonSetDraft, ComparisonSetRepository

    host = _comparison_host()
    owned_run = _seed_run(host, project_id="project-a", name="owned", key="run-a")
    foreign_run = _seed_run(host, project_id="project-b", name="foreign", key="run-b")
    repository = ComparisonSetRepository(host.context().data)

    # 无连字符 + 大写变体应等价于规范形，且落库为规范形
    variant = str(owned_run).replace("-", "").upper()
    created = repository.create(
        ComparisonSetDraft(
            project_id="project-a", owner_user_id=7, name="variants", run_ids=(variant,),
        ),
        idempotency_key="comparison-variant",
    )
    assert created.run_ids == (owned_run,)

    # 变体与规范形同时提交时按规范形去重，不产生重复 run_id
    deduped = repository.create(
        ComparisonSetDraft(
            project_id="project-a", owner_user_id=7, name="dedup",
            run_ids=(variant, owned_run),
        ),
        idempotency_key="comparison-dedup",
    )
    assert deduped.run_ids == (owned_run,)

    # 外部项目的变体 id 仍被拒绝（归一化不放宽项目边界）
    with pytest.raises(PermissionError):
        repository.create(
            ComparisonSetDraft(
                project_id="project-a", owner_user_id=7, name="foreign-variant",
                run_ids=(str(foreign_run).replace("-", ""),),
            ),
            idempotency_key="comparison-foreign-variant",
        )
