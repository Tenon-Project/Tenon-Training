from __future__ import annotations

import pytest

from src.plugin_sdk.testing import FakeHost
from training_core_manifest_utils import declare_fake_guard


def _report_host() -> FakeHost:
    host = declare_fake_guard(FakeHost(plugin_id="training-core"), "ProjectDeletionIntent").declare_model(
        "Project", fields={"id":"str","membership_version":"int"},
        operations=("get","update"), readable_fields=("membership_version",), writable_fields=("membership_version",),
    ).declare_model(
        "Experiment", fields={"id":"str","project_id":"str"},
        operations=("get",), readable_fields=("project_id",), writable_fields=(),
    ).declare_model(
        "ExperimentReport",
        fields={
            "id": "uuid",
            "project_id": "str",
            "experiment_id": "str",
            "title": "str",
            "format": "str",
            "snapshot_json": "json",
            "object_key": "str",
            "size_bytes": "int",
            "created_by_user_id": "int",
            "created_at": "datetime",
            "updated_at": "datetime",
            "version": "int",
            "idempotency_key": "str",
        },
        operations=("list", "create", "delete"),
        readable_fields=(
            "project_id",
            "experiment_id",
            "title",
            "format",
            "snapshot_json",
            "object_key",
            "size_bytes",
            "created_by_user_id",
            "created_at",
            "updated_at",
            "version",
            "idempotency_key",
        ),
        writable_fields=(
            "project_id",
            "experiment_id",
            "title",
            "format",
            "snapshot_json",
            "object_key",
            "size_bytes",
            "created_by_user_id",
        ),
        filters={
            "id": ("eq",),
            "project_id": ("eq",),
            "experiment_id": ("eq",),
            "idempotency_key": ("eq",),
        },
        ordering=("created_at", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
        named_queries=(
            {
                "name": "reports_by_project_count",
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


def test_v3_experiment_report_repository_scopes_list_and_delete_to_project():
    from backend.repositories.experiment_reports import (
        ExperimentReportDraft,
        ExperimentReportRepository,
    )

    repository = ExperimentReportRepository(_report_host().context().data)
    first = repository.create(
        ExperimentReportDraft(
            project_id="project-a",
            experiment_id="experiment-a",
            title="first",
            snapshot={"markdown": "# first"},
            created_by_user_id=7,
        ),
        idempotency_key="report-a-1",
    )
    replayed = repository.create(
        ExperimentReportDraft(
            project_id="project-a",
            experiment_id="experiment-a",
            title="first",
            snapshot={"markdown": "# first"},
            created_by_user_id=7,
        ),
        idempotency_key="report-a-1",
    )
    second = repository.create(
        ExperimentReportDraft(
            project_id="project-b",
            title="second",
            snapshot={"markdown": "# second"},
            created_by_user_id=8,
        ),
        idempotency_key="report-b-1",
    )

    page = repository.list_for_project("project-a", experiment_id="experiment-a")

    assert page.total == 1
    assert page.records[0].id == first.id
    assert first.created is True
    assert replayed.id == first.id
    assert replayed.created is False
    assert repository.get_for_project("project-b", first.id) is None
    assert repository.delete_for_project("project-a", first.id) is True
    assert repository.get_for_project("project-a", first.id) is None
    assert repository.get_for_project("project-b", second.id).id == second.id


def test_v3_experiment_report_repository_declares_the_fixed_count_query_shape():
    from backend.repositories.experiment_reports import (
        ExperimentReportDraft,
        ExperimentReportRepository,
    )

    host = _report_host()
    repository = ExperimentReportRepository(host.context().data)
    for index in range(3):
        repository.create(
            ExperimentReportDraft(
                project_id="project-a" if index < 2 else "project-b",
                title=f"report-{index}",
                snapshot={"markdown": f"# report {index}"},
                created_by_user_id=7,
            ),
            idempotency_key=f"report-{index}",
        )

    assert repository.count_for_project("project-a") == 2
    operation, (request,), _kwargs = host.gateway.calls[-1]
    assert operation == "data:ExperimentReport:query_named"
    assert request.name == "reports_by_project_count"
    assert request.filters.children[0].field == "project_id"


def test_v3_experiment_report_repository_enforces_the_project_limit_atomically_without_blocking_replay():
    from backend.repositories.experiment_reports import (
        ExperimentReportDraft,
        ExperimentReportRepository,
    )

    repository = ExperimentReportRepository(_report_host().context().data)
    first_draft = ExperimentReportDraft(
        project_id="project-a",
        title="report-0",
        snapshot={"markdown": "# report 0"},
        created_by_user_id=7,
    )
    first = repository.create(first_draft, idempotency_key="report-0")
    for index in range(1, 500):
        repository.create(
            ExperimentReportDraft(
                project_id="project-a",
                title=f"report-{index}",
                snapshot={"markdown": f"# report {index}"},
                created_by_user_id=7,
            ),
            idempotency_key=f"report-{index}",
        )

    replayed = repository.create(first_draft, idempotency_key="report-0")
    with pytest.raises(ValueError, match="实验报告数量已达上限"):
        repository.create(
            ExperimentReportDraft(
                project_id="project-a",
                title="report-over-limit",
                snapshot={"markdown": "# over limit"},
                created_by_user_id=7,
            ),
            idempotency_key="report-over-limit",
        )

    assert first.created is True
    assert replayed.id == first.id
    assert replayed.created is False
    assert repository.count_for_project("project-a") == 500
    assert repository.list_for_project("project-a", page_size=200).total == 500


def test_v3_experiment_report_repository_sizes_only_the_markdown_and_rejects_invalid_markdown():
    from backend.repositories.experiment_reports import (
        ExperimentReportDraft,
        ExperimentReportRepository,
    )

    repository = ExperimentReportRepository(_report_host().context().data)
    markdown = "# 报告\n中文正文"
    created = repository.create(
        ExperimentReportDraft(
            project_id="project-a",
            title="report",
            snapshot={
                "markdown": markdown,
                "analysis": {"large_unrelated_payload": "x" * 4096},
            },
            created_by_user_id=7,
        ),
        idempotency_key="report-markdown-size",
    )

    assert created.size_bytes == len(markdown.encode("utf-8"))
    with pytest.raises(ValueError, match="snapshot.markdown"):
        ExperimentReportDraft(
            project_id="project-a",
            title="missing-markdown",
            snapshot={"analysis": {}},
            created_by_user_id=7,
        )
    with pytest.raises(ValueError, match="snapshot.markdown"):
        ExperimentReportDraft(
            project_id="project-a",
            title="invalid-markdown",
            snapshot={"markdown": 7},
            created_by_user_id=7,
        )
