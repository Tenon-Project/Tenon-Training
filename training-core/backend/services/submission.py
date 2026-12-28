"""声明式数据训练任务提交与取消的兼容门面。"""

from __future__ import annotations

import uuid
from typing import Optional, Tuple

from src.plugin_sdk import Log
from src.plugin_sdk.time import system_now

from ..dtos import ActorContext, SubmissionResult, TrainingJobDTO
from .submission_contracts import JobSpec
from .workers_live_v3 import (
    cancellation_service_v3,
    resubmission_service_v3,
    submission_service_v3,
)


_PUBLISH_CALLBACKS: list = []
_URGENT_OUTBOX_DISPATCHERS: list = []


def register_submit_publisher(callback) -> None:
    """注册任务提交事件发布回调（去重后追加）。"""
    if callable(callback) and callback not in _PUBLISH_CALLBACKS:
        _PUBLISH_CALLBACKS.append(callback)


def clear_submit_publishers() -> None:
    """清空已注册的任务提交事件发布回调。"""
    _PUBLISH_CALLBACKS.clear()


def register_urgent_outbox_dispatcher(callback) -> None:
    """注册紧急 outbox 事件分发器（去重后追加）。"""
    if callable(callback) and callback not in _URGENT_OUTBOX_DISPATCHERS:
        _URGENT_OUTBOX_DISPATCHERS.append(callback)


def clear_urgent_outbox_dispatchers() -> None:
    """清空已注册的紧急 outbox 事件分发器。"""
    _URGENT_OUTBOX_DISPATCHERS.clear()


def _fire_publishers(payload: dict[str, object]) -> None:
    """依次触发提交事件发布回调，单个回调失败仅记录告警。"""
    for callback in tuple(_PUBLISH_CALLBACKS):
        try:
            callback(dict(payload))
        except Exception as exc:
            Log.warning(
                f"[training-core] submit publisher callback failed: {type(exc).__name__}"
            )


def _publish_urgent_outbox_event(event_id: object) -> None:
    """分发紧急 outbox 事件；分发器不可用或失败时仅记录告警。"""
    if not _URGENT_OUTBOX_DISPATCHERS:
        Log.warning(f"[training-core] urgent outbox dispatcher unavailable event_id={event_id}")
        return
    for dispatcher in tuple(_URGENT_OUTBOX_DISPATCHERS):
        try:
            dispatcher(str(event_id))
        except Exception as exc:
            Log.warning(
                f"[training-core] urgent outbox enqueue error event_id={event_id} "
                f"error={type(exc).__name__}"
            )


def _plugin():
    """获取 training-core 插件实例（可能为 None，由调用方处理）。"""
    from .. import _get_plugin

    return _get_plugin()


def submission_service():
    """构造绑定提交事件发布回调的 SDK V3 提交服务。"""
    return submission_service_v3(_plugin(), publish=_fire_publishers)


class SubmissionService:
    """声明式数据任务提交服务入口。"""

    @staticmethod
    def submit(actor: ActorContext, spec: JobSpec) -> SubmissionResult:
        """提交一个训练任务。

        Args:
            actor: 操作者上下文。
            spec: 任务提交规格。

        Returns:
            提交结果。
        """
        return submission_service().submit(actor, spec)


def _overrides(**values: object) -> dict[str, object]:
    """过滤掉值为 None 的覆盖项，仅保留显式设置的字段。"""
    return {name: value for name, value in values.items() if value is not None}


def retry_job(
    actor: ActorContext,
    job_id: str,
    *,
    idempotency_key: Optional[str] = None,
    priority: Optional[int] = None,
    max_runtime_seconds: Optional[int] = None,
    timeout_seconds: Optional[int] = None,
    resume_checkpoint_id: Optional[str] = None,
) -> SubmissionResult:
    """重试一个历史任务，可覆盖优先级、运行时长等字段。

    Args:
        actor: 操作者上下文。
        job_id: 源任务 id。
        idempotency_key: 幂等键，缺省时自动生成 UUID。
        priority: 覆盖优先级。
        max_runtime_seconds: 覆盖最大运行时长（秒）。
        timeout_seconds: 覆盖超时（秒）。
        resume_checkpoint_id: 从指定检查点恢复。

    Returns:
        新任务提交结果。
    """
    key = str(idempotency_key or uuid.uuid4())
    return resubmission_service_v3(_plugin(), publish=_fire_publishers).retry(
        actor,
        str(job_id),
        idempotency_key=key,
        **_overrides(
            priority=priority,
            max_runtime_seconds=max_runtime_seconds,
            timeout_seconds=timeout_seconds,
            resume_checkpoint_id=resume_checkpoint_id,
        ),
    )


def clone_job(
    actor: ActorContext,
    job_id: str,
    *,
    idempotency_key: Optional[str] = None,
    priority: Optional[int] = None,
    max_runtime_seconds: Optional[int] = None,
    timeout_seconds: Optional[int] = None,
    resume_checkpoint_id: Optional[str] = None,
    entrypoint: Optional[str] = None,
    args: Optional[Tuple[str, ...]] = None,
    env_vars: Optional[dict] = None,
    secret_refs: Optional[Tuple[str, ...]] = None,
    working_dir: Optional[str] = None,
    gpu_request: Optional[dict] = None,
    node_constraint: Optional[dict] = None,
    dataset_version_ids: Optional[Tuple[str, ...]] = None,
    env_preset_version_id: Optional[str] = None,
    code_snapshot_id: Optional[str] = None,
) -> SubmissionResult:
    """克隆一个历史任务，可覆盖入口、参数、资源等字段。

    Args:
        actor: 操作者上下文。
        job_id: 源任务 id。
        idempotency_key: 幂等键，缺省时自动生成 UUID。
        priority: 覆盖优先级。
        max_runtime_seconds: 覆盖最大运行时长（秒）。
        timeout_seconds: 覆盖超时（秒）。
        resume_checkpoint_id: 从指定检查点恢复。
        entrypoint: 覆盖入口脚本。
        args: 覆盖启动参数。
        env_vars: 覆盖环境变量。
        secret_refs: 覆盖密钥引用。
        working_dir: 覆盖工作目录。
        gpu_request: 覆盖 GPU 申请。
        node_constraint: 覆盖节点约束。
        dataset_version_ids: 覆盖数据集版本。
        env_preset_version_id: 覆盖环境预设版本。
        code_snapshot_id: 覆盖代码快照。

    Returns:
        新任务提交结果。
    """
    key = str(idempotency_key or uuid.uuid4())
    return resubmission_service_v3(_plugin(), publish=_fire_publishers).clone(
        actor,
        str(job_id),
        idempotency_key=key,
        **_overrides(
            priority=priority,
            max_runtime_seconds=max_runtime_seconds,
            timeout_seconds=timeout_seconds,
            resume_checkpoint_id=resume_checkpoint_id,
            entrypoint=entrypoint,
            args=args,
            env_vars=env_vars,
            secret_refs=secret_refs,
            working_dir=working_dir,
            gpu_request=gpu_request,
            node_constraint=node_constraint,
            dataset_version_ids=dataset_version_ids,
            env_preset_version_id=env_preset_version_id,
            code_snapshot_id=code_snapshot_id,
        ),
    )


def cancel_job(actor: ActorContext, job_id: str, *, transaction=None) -> TrainingJobDTO:
    """取消一个训练任务并返回取消后的任务视图。

    Args:
        actor: 操作者上下文。
        job_id: 任务 id。
        transaction: 可选的外部事务（用于事务内取消）。

    Returns:
        取消后的任务 DTO。
    """
    cancellation_service_v3(_plugin(), publish=_publish_urgent_outbox_event).cancel(
        actor, str(job_id), now=system_now(), transaction=transaction,
    )
    from .job_query import get_job

    return get_job(actor, str(job_id), data=transaction)


__all__ = (
    "JobSpec",
    "SubmissionService",
    "cancel_job",
    "retry_job",
    "clone_job",
    "register_submit_publisher",
    "clear_submit_publishers",
    "register_urgent_outbox_dispatcher",
    "clear_urgent_outbox_dispatchers",
)
