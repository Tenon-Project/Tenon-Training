"""Declared-data training log entry points."""

from __future__ import annotations

from collections.abc import Mapping

from src.plugin_sdk import Log
from src.plugin_sdk.events import PluginEvent

from ..dtos import ActorContext
from ..exceptions import TrainingCoreError
from ..exceptions import IDORError, ValidationError
from ..repositories.log_ingest import LogIngestRepository
from ._auth import _current_caller_plugin_id
from .log_ingest_v3 import _offset
from ._auth import caller_required
from .log_ingest_v3 import (
    DEFAULT_LOG_HISTORY_BYTES,
    MAX_LOG_CHUNK_READ_BYTES,
    MAX_LOG_EXPORT_BYTES,
    MAX_LOG_HISTORY_BYTES,
    MAX_LOG_HISTORY_CHUNKS,
)
from .workers_live_v3 import log_ingest_service_v3


def _plugin():
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        raise RuntimeError("training-core 插件实例不可用")
    return plugin


def _event_payload(event_or_payload: object) -> dict[str, object]:
    if isinstance(event_or_payload, Mapping):
        return dict(event_or_payload)
    if type(event_or_payload) is PluginEvent and isinstance(event_or_payload.data, Mapping):
        return {"data": dict(event_or_payload.data)}
    return {}


def ingest_runner_log_chunk(event_or_payload: object) -> dict[str, object]:
    return log_ingest_service_v3(_plugin()).ingest_event(_event_payload(event_or_payload))


@caller_required("training-runner-docker", "training-runner-venv")
def api_runner_log_resume_offsets(job_id: str, *, exec_handle_id: str) -> dict[str, int]:
    if (type(job_id) is not str or not job_id.strip() or len(job_id) > 64
            or type(exec_handle_id) is not str or not exec_handle_id.strip() or len(exec_handle_id) > 200):
        raise ValidationError("日志恢复任务或执行句柄非法")
    data = _plugin().ctx.data
    expected_kind = {"training-runner-docker": "docker", "training-runner-venv": "venv"}[_current_caller_plugin_id()]
    repository = LogIngestRepository(data)
    repository.runner_identity(job_id, runner_kind=expected_kind, exec_handle_id=exec_handle_id)
    result = {}
    for stream in ("stdout", "stderr"):
        rows, _total = repository.history(job_id, level=stream, limit=1, exec_handle_id=exec_handle_id)
        result[stream] = _offset(rows[0].object_key, rows[0].seq) + rows[0].byte_size if rows else 0
    return result


@caller_required("training-runner-docker", "training-runner-venv")
def api_store_runner_log_chunk(
    job_id: str,
    *,
    stream: str,
    offset: int,
    data_base64: str,
    exec_handle_id: str,
    preparation: bool = False,
) -> dict[str, object]:
    return log_ingest_service_v3(_plugin()).store(
        str(job_id),
        stream=stream,
        offset=offset,
        data_base64=data_base64,
        exec_handle_id=exec_handle_id,
        preparation=preparation,
        runner_kind={"training-runner-docker": "docker", "training-runner-venv": "venv"}[_current_caller_plugin_id()],
    )


def issue_job_log_stream_ticket(actor: ActorContext, job_id: str, *, stream: str = 'stdout') -> dict[str, object]:
    return log_ingest_service_v3(_plugin()).ticket(actor, str(job_id), stream=stream)


def read_job_log_history(
    actor: ActorContext,
    job_id: str,
    *,
    stream: str = "stdout",
    limit: int = MAX_LOG_HISTORY_CHUNKS,
    max_bytes: int = DEFAULT_LOG_HISTORY_BYTES,
    exec_handle_id: str = "",
    before_seq: int | None = None,
    after_seq: int | None = None,
) -> dict[str, object]:
    return log_ingest_service_v3(_plugin()).history(
        actor,
        str(job_id),
        stream=stream,
        limit=limit,
        max_bytes=max_bytes,
        exec_handle_id=exec_handle_id,
        before_seq=before_seq,
        after_seq=after_seq,
    )


def export_job_logs_stream(
    actor: ActorContext,
    job_id: str,
    *,
    stream: str = "all",
    max_bytes: int = MAX_LOG_EXPORT_BYTES,
):
    return log_ingest_service_v3(_plugin()).export_stream(
        actor,
        str(job_id),
        stream=stream,
        max_bytes=max_bytes,
    )


def on_runner_log_chunk(event_or_payload: object) -> dict[str, object]:
    try:
        return ingest_runner_log_chunk(event_or_payload)
    except (TrainingCoreError, TypeError, ValueError) as exc:
        Log.debug(f"[training-core] runner log_chunk ignored: {exc}")
        return {"created": False, "metrics_created": 0, "reason": str(exc)}


__all__ = (
    "DEFAULT_LOG_HISTORY_BYTES",
    "MAX_LOG_CHUNK_READ_BYTES",
    "MAX_LOG_EXPORT_BYTES",
    "MAX_LOG_HISTORY_BYTES",
    "MAX_LOG_HISTORY_CHUNKS",
    "api_store_runner_log_chunk",
    "export_job_logs_stream",
    "ingest_runner_log_chunk",
    "issue_job_log_stream_ticket",
    "on_runner_log_chunk",
    "read_job_log_history",
)
