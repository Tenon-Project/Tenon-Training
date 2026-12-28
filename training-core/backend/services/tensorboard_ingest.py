"""声明式数据 TensorBoard event 文件摄取入口。"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone

from src.plugin_sdk.time import system_now

from .tensorboard_ingest_v3 import TENSORBOARD_EVENT_PARSE_TASK_TYPE
from .workers_live_v3 import tensorboard_ingest_service_v3


def _plugin():
    """获取 training-core 插件实例，不可用时抛出 RuntimeError。"""
    from .. import _get_plugin

    value = _get_plugin()
    if value is None:
        raise RuntimeError("training-core 插件实例不可用")
    return value


def _wall_time_to_aware(wall_time: float) -> datetime:
    """把秒级时间戳转换为 UTC aware datetime。"""
    return datetime.fromtimestamp(float(wall_time), tz=timezone.utc)


def _now() -> datetime:
    """返回系统当前时间。"""
    return system_now()


def parse_event_file(event_file_id: str) -> dict[str, object]:
    """解析单个 event 文件并返回摄取结果摘要。

    Args:
        event_file_id: event 文件记录 id。

    Returns:
        含解析状态与摄取计数的字典。
    """
    return tensorboard_ingest_service_v3(_plugin()).parse_file(
        str(event_file_id),
        now=system_now(),
    )


def scan_pending_event_files(
    payload: Mapping[str, object] | None = None,
) -> dict[str, int]:
    """扫描并解析待处理的 event 文件队列。

    Args:
        payload: 可选扫描参数（limit）。

    Returns:
        各项扫描计数结果字典。
    """
    return tensorboard_ingest_service_v3(_plugin()).scan(
        dict(payload or {}),
        now=system_now(),
    )


def tensorboard_event_parse_handler(payload: Mapping[str, object]) -> dict[str, int]:
    """后台任务处理器：扫描待解析的 event 文件。"""
    return scan_pending_event_files(payload)


def register_event_file(
    *,
    job_id: str,
    project_id: str,
    object_key: str,
    run_id: str | None = None,
    attempt_id: str | None = None,
    node_uuid: str = "",
    rank: int = 0,
    size_bytes: int = 0,
    sha256: str = "",
    uploaded_at: datetime | None = None,
) -> dict[str, object]:
    """登记 TensorBoard event 文件元数据（幂等）。

    Args:
        job_id: 关联任务 id。
        project_id: 项目 id。
        object_key: 对象存储键。
        run_id: 可选的 run id。
        attempt_id: 可选的尝试 id。
        node_uuid: 节点 uuid。
        rank: 分布式 rank。
        size_bytes: 文件大小。
        sha256: 内容摘要。
        uploaded_at: 上传时间。

    Returns:
        含 event_file_id 与 created 标志的字典。
    """
    return tensorboard_ingest_service_v3(_plugin()).register(
        job_id=str(job_id),
        project_id=str(project_id),
        object_key=str(object_key),
        run_id=str(run_id) if run_id else None,
        attempt_id=str(attempt_id) if attempt_id else None,
        node_uuid=str(node_uuid),
        rank=rank,
        size_bytes=size_bytes,
        sha256=str(sha256),
        uploaded_at=uploaded_at,
        now=system_now(),
    )


__all__ = (
    "TENSORBOARD_EVENT_PARSE_TASK_TYPE",
    "parse_event_file",
    "register_event_file",
    "scan_pending_event_files",
    "tensorboard_event_parse_handler",
)
