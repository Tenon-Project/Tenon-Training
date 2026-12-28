"""声明式数据层的训练日志入口：Runner 日志摄入、恢复偏移与读取导出。"""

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
    """返回当前插件实例；未绑定时抛 RuntimeError 由调用方降级。"""
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        raise RuntimeError("training-core 插件实例不可用")
    return plugin


def _event_payload(event_or_payload: object) -> dict[str, object]:
    """把事件对象或载荷字典归一为普通字典。"""
    if isinstance(event_or_payload, Mapping):
        return dict(event_or_payload)
    if type(event_or_payload) is PluginEvent and isinstance(event_or_payload.data, Mapping):
        return {"data": dict(event_or_payload.data)}
    return {}


def ingest_runner_log_chunk(event_or_payload: object) -> dict[str, object]:
    """摄入一条 Runner 日志块事件；委托 V3 服务。"""
    return log_ingest_service_v3(_plugin()).ingest_event(_event_payload(event_or_payload))


@caller_required("training-runner-docker", "training-runner-venv")
def api_runner_log_resume_offsets(job_id: str, *, exec_handle_id: str) -> dict[str, int]:
    """供 Runner 断点续传读取各日志流的恢复偏移。

    Args:
        job_id: 任务 ID。
        exec_handle_id: 执行 handle。

    Returns:
        ``{"stdout": 偏移, "stderr": 偏移}`` 字典。

    Raises:
        ValidationError: 任务或执行句柄非法。
    """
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
    """供 Runner 存储一条日志块；按调用方插件判定 runner 类型。"""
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
    """为有权用户签发任务日志 SSE 订阅票据。"""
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
    """分页读取任务日志历史；可按执行 handle 与序列边界过滤。"""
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
    """流式导出任务的完整授权日志。"""
    return log_ingest_service_v3(_plugin()).export_stream(
        actor,
        str(job_id),
        stream=stream,
        max_bytes=max_bytes,
    )


def on_runner_log_chunk(event_or_payload: object) -> dict[str, object]:
    """事件总线入口：摄入日志块；业务性失败降级为忽略，不让 worker 重试。"""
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
