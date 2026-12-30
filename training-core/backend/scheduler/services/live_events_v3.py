"""宿主事件到声明式数据调度投影的适配器。"""
from __future__ import annotations

from collections.abc import Mapping

from src.plugin_sdk.events import PluginEvent

from ..repositories import SchedulerDataRepository
from .inventory_v3 import handle_accelerator_inventory_updated, handle_node_offline
from .submission_v3 import SubmittedTrainingJob, project_submitted_training_job


_SUBMISSION_FIELDS = frozenset({
    "job_id",
    "project_id",
    "experiment_id",
    # 任务名来源标记（auto/user）：training-core 在提交载荷里固定携带，
    # 用于「仅当仍是自动生成时才回写 LLM 生成的名称」。调度侧不消费它，
    # 但必须接受，否则整条提交事件被判非法、任务永远不入队。
    "name_source",
    "submitted_by_user_id",
    "submitted_via",
    "source_workspace_id",
    "parent_job_id",
    "derived_from_job_id",
    "clone_source_job_id",
    "retry_attempt",
    "lineage_kind",
    "auto_retry_enabled",
    "auto_retry_max_attempts",
    "auto_retry_backoff_seconds",
    "auto_retry_failure_types",
    "resume_checkpoint_id",
    "estimated_gpu_hours",
    "reserved_gpu_hours",
    "gpu_request",
    "secret_refs",
    "secret_bindings",
    "service_endpoints",
    "priority",
    "state",
})


def _repository() -> SchedulerDataRepository:
    """构造本模块使用的调度器声明式数据仓储。"""
    return SchedulerDataRepository()


def _event_data(value: object, *, event_name: str) -> dict[str, object]:
    """把事件载荷归一化为字典，并校验事件信封名称与类型。

    Args:
        value: 原始载荷，允许 PluginEvent 信封或精确 dict。
        event_name: 期望的事件名，用于拒绝错误信封。

    Returns:
        事件数据的独立字典副本。

    Raises:
        ValueError: PluginEvent 的事件名或 data 类型不符。
        TypeError: 载荷不是 PluginEvent 也不是精确 dict。
    """
    if type(value) is PluginEvent:
        if value.name != event_name or type(value.data) is not dict:
            raise ValueError(f"{event_name} 事件信封无效")
        return dict(value.data)
    if type(value) is not dict:
        raise TypeError(f"{event_name} payload 必须是精确 dict")
    return dict(value)


def handle_training_job_submitted(value: object) -> dict[str, object]:
    """处理训练任务提交事件，写入调度队列投影。

    Args:
        value: 原始事件载荷，允许 PluginEvent 信封或精确 dict。

    Returns:
        投影结果摘要；被忽略时含 created=False 与 reason，成功入队时含队列条目信息。

    Raises:
        ValueError: 事件包含未知字段、缺少必填字段或信封非法。
    """
    data = _event_data(value, event_name="training.job.submitted")
    unknown = sorted(set(data) - _SUBMISSION_FIELDS)
    if unknown:
        raise ValueError(f"training.job.submitted 包含未知字段: {', '.join(unknown)}")
    missing = sorted({"job_id", "priority", "state"} - set(data))
    if missing:
        raise ValueError(f"training.job.submitted 缺少字段: {', '.join(missing)}")
    result = project_submitted_training_job(
        _repository(),
        SubmittedTrainingJob(
            job_id=data["job_id"],
            priority=data["priority"],
            state=data["state"],
        ),
    )
    if result.entry is None:
        return {"created": False, "reason": result.ignored_reason}
    if result.created and result.entry.state == "waiting":
        from .scheduler_wakeup import wake_execution_cycle
        wake_execution_cycle()
    return {
        "created": result.created,
        "entry_id": result.entry.id,
        "job_id": result.entry.job_id,
        "state": result.entry.state,
    }


def handle_node_accelerator_inventory_updated(value: object) -> dict[str, object]:
    """处理节点加速器清单更新事件，返回清单同步摘要。

    Args:
        value: 原始事件载荷，由 inventory_v3 负责字段校验。

    Returns:
        含 node_uuid、device_count、created、updated、offlined 的结果字典。
    """
    result = handle_accelerator_inventory_updated(_repository(), value)
    return {
        "node_uuid": result.node_uuid,
        "device_count": result.device_count,
        "created": result.created,
        "updated": result.updated,
        "offlined": result.offlined,
    }


def handle_node_offline_event(value: object) -> dict[str, object]:
    """处理节点离线事件，把节点及其加速器标记为不可调度。

    Args:
        value: 原始事件载荷，由 inventory_v3 负责字段校验。

    Returns:
        含 node_uuid、name、offlined 的结果字典。
    """
    result = handle_node_offline(_repository(), value)
    return {
        "node_uuid": result.node_uuid,
        "name": result.name,
        "offlined": result.offlined,
    }


__all__ = (
    "handle_node_accelerator_inventory_updated",
    "handle_node_offline_event",
    "handle_training_job_submitted",
)
