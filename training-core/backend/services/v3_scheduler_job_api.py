"""Scheduler 派发状态机的严格 plugin API 适配器。"""

from __future__ import annotations

from datetime import timedelta
import time

from src.plugin_sdk.runtime import get_caller_plugin_id, get_context
from src.plugin_sdk.time import parse_datetime_value

from ..repositories.training_job_states import (
    SchedulerDispatchBinding,
    SchedulerJobDispatchResult,
    TrainingJobDispatchProjection,
)
from .v3_scheduler_job_state import SchedulerJobStateV3Service


_SCHEDULER_PLUGIN_ID = "training-scheduler"
_REQUEST_FIELDS = frozenset({
    "project_id",
    "job_id",
    "node_uuid",
    "expected_job_version",
    "dispatch_id",
    "runner_kind",
    "runner_plugin_id",
    "exec_handle_id",
    "allocation_ids",
    "transitioned_at",
})


def _request(value: object) -> SchedulerDispatchBinding:
    """严格校验派发请求字段并构造 SchedulerDispatchBinding。

    Args:
        value: 原始请求 dict（必须恰好包含固定字段集合）。

    Returns:
        类型化的派发绑定对象。

    Raises:
        TypeError: 字段集合、allocation_ids 或 transitioned_at 类型不符时抛出。
        ValueError: transitioned_at 不是规范 UTC ISO 字符串时抛出。
    """
    if type(value) is not dict or frozenset(value) != _REQUEST_FIELDS:
        raise TypeError("Scheduler dispatch 请求必须是精确固定字段 dict")
    allocation_ids = value["allocation_ids"]
    if type(allocation_ids) is not list:
        raise TypeError("allocation_ids 必须是精确 list")
    transitioned_at = value["transitioned_at"]
    if type(transitioned_at) is not str or not transitioned_at:
        raise TypeError("transitioned_at 必须是规范 UTC ISO 字符串")
    parsed = parse_datetime_value(transitioned_at)
    if (
        parsed is None
        or parsed.utcoffset() != timedelta(0)
        or parsed.isoformat() != transitioned_at
    ):
        raise ValueError("transitioned_at 必须是规范 UTC ISO 字符串")
    return SchedulerDispatchBinding(
        project_id=value["project_id"],
        job_id=value["job_id"],
        node_uuid=value["node_uuid"],
        expected_job_version=value["expected_job_version"],
        dispatch_id=value["dispatch_id"],
        runner_kind=value["runner_kind"],
        runner_plugin_id=value["runner_plugin_id"],
        exec_handle_id=value["exec_handle_id"],
        allocation_ids=tuple(allocation_ids),
        transitioned_at=parsed,
    )


def _response(value: object, *, delegation_reference: str = "") -> dict[str, object]:
    """严格校验派发结果 shape 并序列化为跨插件响应字典。

    Args:
        value: 派发结果对象。
        delegation_reference: 可选的委托凭证引用。

    Returns:
        含 phase、replayed、delegation_reference 与 job 投影的字典。

    Raises:
        TypeError: 结果或 job 类型不匹配时抛出。
        ValueError: 结果或 job 字段 shape 不符时抛出。
    """
    if type(value) is not SchedulerJobDispatchResult:
        raise TypeError("Scheduler dispatch 结果类型无效")
    raw = tuple(value)
    if len(raw) != 3 or (value.job, value.phase, value.replayed) != raw:
        raise ValueError("Scheduler dispatch 结果 shape 无效")
    job = value.job
    if type(job) is not TrainingJobDispatchProjection:
        raise TypeError("Scheduler dispatch job 类型无效")
    job_raw = tuple(job)
    if len(job_raw) != 13 or tuple(TrainingJobDispatchProjection(*job_raw)) != job_raw:
        raise ValueError("Scheduler dispatch job shape 无效")
    return {
        "phase": value.phase,
        "replayed": value.replayed,
        "delegation_reference": delegation_reference,
        "job": {
            "job_id": job.job_id,
            "project_id": job.project_id,
            "state": job.state,
            "version": job.version,
            "runner_kind": job.runner_kind,
            "runner_plugin_id": job.runner_plugin_id,
            "dispatch_id": job.dispatch_id,
            "exec_handle_id": job.exec_handle_id,
            "node_uuid": job.node_uuid,
            "allocation_ids": list(job.allocation_ids),
            "state_changed_at": job.state_changed_at.isoformat(),
        },
    }


def _dispatch(value: object, *, operation: str) -> dict[str, object]:
    """执行派发操作：校验 core 进程内调度器身份后走状态机并返回响应。

    Args:
        value: 原始派发请求。
        operation: 操作类型（ensure / commit）。

    Returns:
        序列化后的派发结果字典（ensure 附委托凭证引用）。

    Raises:
        PermissionError: 调用方非 core 进程内调度器或无法建立可信委托时抛出。
        ValueError: operation 非法时抛出。
    """
    from ..dtos import CORE_PLUGIN_ID, is_core_process_caller

    raw_caller = get_caller_plugin_id()
    if not is_core_process_caller(raw_caller):
        raise PermissionError(
            "Scheduler dispatch API 仅允许 core 进程内调度器调用"
        )
    # 状态机语义身份保持调度器（update_state 归因与内部校验）；委托凭证以
    # 宿主校验用的加载插件身份（training-core）签发——registry 的委托验证
    # 将 caller 与实际发起 call_plugin_api_delegated 的插件 ID 比对。
    request = _request(value)
    service = SchedulerJobStateV3Service(
        get_context().data,
        caller_plugin_id=_SCHEDULER_PLUGIN_ID,
    )
    if operation == "ensure":
        result = service.ensure_dispatch(request)
        from .. import _require_plugin
        if (
            result.job.project_id != request.project_id
            or result.job.submitted_by_user_id <= 0
        ):
            raise PermissionError("无法为派发任务建立可信最终用户委托")
        lease = _require_plugin().host_issue_invocation_delegation(
            caller_plugin_id=CORE_PLUGIN_ID,
            target_plugin_id=request.runner_plugin_id,
            api_name="training.runner.dispatch.v3",
            final_user_id=result.job.submitted_by_user_id,
            project_ids=(result.job.project_id,),
            purpose=f"training-dispatch:{request.dispatch_id}",
            expires_at=int(time.time()) + 300,
        )
        return _response(result, delegation_reference=lease.reference)
    if operation == "commit":
        return _response(service.commit_dispatch(request))
    raise ValueError("Scheduler dispatch operation 无效")


def ensure_dispatch_from_plugin_api(value: object) -> dict[str, object]:
    """plugin API 入口：确保派发并签发 runner 委托凭证。"""
    return _dispatch(value, operation="ensure")


def commit_dispatch_from_plugin_api(value: object) -> dict[str, object]:
    """plugin API 入口：提交派发并推进任务状态。"""
    return _dispatch(value, operation="commit")


__all__ = (
    "commit_dispatch_from_plugin_api",
    "ensure_dispatch_from_plugin_api",
)
