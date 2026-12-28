"""实验归档公开入口契约：委托、字段校验、插件不可用降级与结算入队。"""

from __future__ import annotations

from types import SimpleNamespace

from src.plugin_sdk.events import PluginEvent


def test_archive_job_delegates_exact_payload(monkeypatch) -> None:
    """验证 archive_job 将精确的 payload 委托给 v3 归档处理器。"""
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
    """验证归档处理器拒绝缺失 job_id 与未知字段。"""
    from backend.services.archival import archive_job_handler

    assert archive_job_handler({}) == {"archived": False, "reason": "missing_job_id"}
    assert archive_job_handler({"job_id": "job-1", "extra": True}) == {
        "archived": False,
        "reason": "unknown_fields",
        "fields": ["extra"],
    }


def test_archive_job_reports_unavailable_plugin(monkeypatch) -> None:
    """验证插件不可用时归档返回 plugin_unavailable 且可重试。"""
    from backend.services import archival

    monkeypatch.setattr(archival, "_resolve_plugin", lambda: None)

    assert archival.archive_job(job_id="job-1") == {
        "archived": False,
        "reason": "plugin_unavailable",
        "job_id": "job-1",
        "retryable": True,
    }


def test_settled_enqueue_failure_reaches_outbox_for_retry(monkeypatch) -> None:
    """验证结算事件入队失败时异常上抛，交由 outbox 重试。"""
    import pytest
    from backend.services import archival

    def unavailable(*args, **kwargs):
        raise RuntimeError("queue unavailable")

    monkeypatch.setattr(archival, "_resolve_plugin", lambda: SimpleNamespace(host_enqueue_task=unavailable))
    with pytest.raises(RuntimeError, match="queue unavailable"):
        archival.on_job_settled({"job_id": "job-1"})


def test_on_job_settled_enqueues_exact_archive_task(monkeypatch) -> None:
    """验证作业结算事件以固定幂等键入队精确的归档任务。"""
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
