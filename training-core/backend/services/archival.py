"""基于声明式数据的实验归档 worker 入口。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Optional

from src.plugin_sdk.events import PluginEvent

from ..exceptions import NotFound, ValidationError
from .archival_v3 import ARCHIVE_TASK_TYPE, enqueue_archive_on_settled
from .workers_live_v3 import archive_job_handler_v3


ARCHIVE_KEY_PREFIX = "archives"


def _resolve_plugin():
    """惰性获取 training-core 插件实例，插件未加载时返回 None。"""
    from .. import _get_plugin

    return _get_plugin()


def _sdk_storage(plugin):
    """取得插件上下文暴露的对象存储客户端。

    Args:
        plugin: training-core 插件实例。

    Returns:
        SDK 对象存储客户端。

    Raises:
        RuntimeError: 插件上下文缺失或未暴露 object_storage。
    """
    context = plugin.ctx
    storage = context.object_storage if context is not None else None
    if storage is None:
        raise RuntimeError("training-core plugin context does not expose object_storage")
    return storage


def _retention_days() -> Optional[int]:
    """从插件 manifest 读取归档保留天数，未配置时返回 None。"""
    from .. import get_manifest_storage_retention_days

    return get_manifest_storage_retention_days(default=None)


def archive_job(
    *,
    job_id: str,
    experiment_id: Optional[str] = None,
    project_id: Optional[str] = None,
) -> dict[str, object]:
    """归档单个训练任务，把不可恢复的失败降级为可诊断结果。

    Args:
        job_id: 待归档的训练任务 ID。
        experiment_id: 可选的实验 ID，用于辅助定位归档范围。
        project_id: 可选的项目 ID，用于辅助定位归档范围。

    Returns:
        结果字典，含 archived 标志；失败时附 reason，可重试时附 retryable。
    """
    plugin = _resolve_plugin()
    if plugin is None:
        return {
            "archived": False,
            "reason": "plugin_unavailable",
            "job_id": str(job_id or ""),
            "retryable": True,
        }
    try:
        return archive_job_handler_v3(plugin, {
            "job_id": str(job_id or ""),
            "experiment_id": str(experiment_id or ""),
            "project_id": str(project_id or ""),
        })
    except NotFound:
        return {
            "archived": False,
            "reason": "job_not_found",
            "job_id": str(job_id or ""),
        }
    except ValidationError as exc:
        return {
            "archived": False,
            "reason": exc.code,
            "job_id": str(job_id or ""),
            "error_message": str(exc),
        }


def archive_job_handler(payload: Mapping[str, object]) -> dict[str, object]:
    """worker 任务入口：校验载荷字段后委派给 archive_job。

    Args:
        payload: 归档任务载荷，允许 job_id、experiment_id、project_id 三个键。

    Returns:
        归档结果字典；载荷非法时返回带 reason 的失败结果而不抛异常。
    """
    if not isinstance(payload, Mapping):
        return {"archived": False, "reason": "invalid_payload"}
    values = dict(payload)
    unknown = set(values) - {"job_id", "experiment_id", "project_id"}
    if unknown:
        return {
            "archived": False,
            "reason": "unknown_fields",
            "fields": sorted(unknown),
        }
    job_id = str(values.get("job_id") or "").strip()
    if not job_id:
        return {"archived": False, "reason": "missing_job_id"}
    return archive_job(
        job_id=job_id,
        experiment_id=str(values.get("experiment_id") or "") or None,
        project_id=str(values.get("project_id") or "") or None,
    )


def on_job_settled(event_data: object) -> None:
    """任务结算事件回调：把归档意图投递到宿主任务队列。

    Args:
        event_data: 事件载荷，可为映射对象或携带映射数据的 PluginEvent。

    Raises:
        RuntimeError: training-core 插件实例不可用。
    """
    if isinstance(event_data, Mapping):
        payload = dict(event_data)
    elif type(event_data) is PluginEvent and isinstance(event_data.data, Mapping):
        payload = dict(event_data.data)
    else:
        return
    plugin = _resolve_plugin()
    if plugin is None:
        raise RuntimeError("训练归档服务不可用")
    enqueue_archive_on_settled(payload, plugin.host_enqueue_task)


__all__ = (
    "ARCHIVE_KEY_PREFIX",
    "ARCHIVE_TASK_TYPE",
    "archive_job",
    "archive_job_handler",
    "on_job_settled",
)
