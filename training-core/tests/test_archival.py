"""Experiment archive public entry-point contracts."""

from __future__ import annotations

from types import SimpleNamespace

from src.plugin_sdk.events import PluginEvent


def test_archive_job_delegates_exact_payload(monkeypatch) -> None:
    from backend.services import archival

    plugin = object()
    calls = []
    monkeypatch.setattr(archival, "_resolve_plugin", lambda: plugin)
    monkeypatch.setattr(
        archival,
        "archive_job_handler_v3",
        lambda current, payload: calls.append((current, payload)) or {"archived": True},
    )

    result = archival.archive_job(
        job_id="job-1",
        experiment_id="experiment-1",
        project_id="project-1",
    )

    assert result == {"archived": True}
    assert calls == [(plugin, {
        "job_id": "job-1",
        "experiment_id": "experiment-1",
        "project_id": "project-1",
    })]


def test_archive_job_handler_rejects_missing_and_unknown_fields() -> None:
    from backend.services.archival import archive_job_handler

    assert archive_job_handler({}) == {"archived": False, "reason": "missing_job_id"}
    assert archive_job_handler({"job_id": "job-1", "extra": True}) == {
        "archived": False,
        "reason": "unknown_fields",
        "fields": ["extra"],
    }


def test_archive_job_reports_unavailable_plugin(monkeypatch) -> None:
    from backend.services import archival

    monkeypatch.setattr(archival, "_resolve_plugin", lambda: None)

    assert archival.archive_job(job_id="job-1") == {
        "archived": False,
        "reason": "plugin_unavailable",
        "job_id": "job-1",
        "retryable": True,
    }


def test_settled_enqueue_failure_reaches_outbox_for_retry(monkeypatch) -> None:
    import pytest
    from backend.services import archival

    def unavailable(*args, **kwargs):
        raise RuntimeError("queue unavailable")

    monkeypatch.setattr(archival, "_resolve_plugin", lambda: SimpleNamespace(host_enqueue_task=unavailable))
    with pytest.raises(RuntimeError, match="queue unavailable"):
        archival.on_job_settled({"job_id": "job-1"})


def test_on_job_settled_enqueues_exact_archive_task(monkeypatch) -> None:
    from backend.services import archival

    enqueued = []
    plugin = SimpleNamespace(
        host_enqueue_task=lambda queue, task_type, payload, *, idempotency_key: enqueued.append(
            (queue, task_type, payload, idempotency_key),
        ),
    )
    monkeypatch.setattr(archival, "_resolve_plugin", lambda: plugin)
    event = PluginEvent(
        name="training.job.settled",
        source_plugin="training-core",
        data={"job_id": "job-1", "experiment_id": "experiment-1", "project_id": "project-1"},
    )

    archival.on_job_settled(event)

    assert enqueued == [(
        "default",
        archival.ARCHIVE_TASK_TYPE,
        {"job_id": "job-1", "experiment_id": "experiment-1", "project_id": "project-1"},
        "archive:job-1",
    )]
