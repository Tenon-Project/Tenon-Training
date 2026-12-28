"""基于声明式 TrainingJob 快照的重试（retry）与克隆（clone）准备服务。"""

from __future__ import annotations

from typing import Callable

from src.plugin_sdk.data import DataClient

from ..artifact_delivery import parse_artifact_outputs, parse_resolved_artifact_inputs
from ..dtos import ActorContext, SubmissionResult
from ..exceptions import IDORError, InvalidStateTransition, NotFound
from ..models import JobState, SubmittedVia
from ..repositories.project_access import ProjectAccessRepository
from ..repositories.resubmission import ResubmissionRepository, ResubmissionSource
from .submission_contracts import JobSpec


_RETRYABLE_STATES = frozenset({JobState.FAILED, JobState.CANCELLED, JobState.PREEMPTED})


def _source_spec(
    source: ResubmissionSource,
    *,
    lineage_kind: str,
    idempotency_key: str,
    overrides: dict[str, object],
) -> JobSpec:
    """由源任务快照构造新的 JobSpec：应用字段覆盖项并写入血缘（lineage）与幂等键。

    Args:
        source: 源任务快照。
        lineage_kind: 血缘类型（retry / clone / original）。
        idempotency_key: 新任务的幂等键。
        overrides: 字段覆盖字典，仅覆盖其中出现的键。

    Returns:
        可直接提交的新任务规格。
    """
    source_id = source.id
    parent_id = source.parent_job_id or source_id
    return JobSpec(
        project_id=source.project_id,
        experiment_id=source.experiment_id,
        env_preset_version_id=str(overrides.get("env_preset_version_id") or source.env_preset_version_id),
        code_snapshot_id=(
            overrides["code_snapshot_id"]
            if "code_snapshot_id" in overrides else source.code_snapshot_id
        ),
        dataset_version_ids=tuple(overrides.get("dataset_version_ids", source.dataset_version_ids)),
        entrypoint=str(overrides.get("entrypoint", source.entrypoint)),
        args=tuple(overrides.get("args", source.args)),
        env_vars=dict(overrides.get("env_vars", source.env_vars)),
        secret_refs=tuple(overrides.get("secret_refs", source.secret_refs)),
        secret_bindings=tuple(dict(item) for item in source.secret_bindings),
        service_endpoints=tuple(dict(item) for item in source.service_endpoints),
        working_dir=str(overrides.get("working_dir", source.working_dir)),
        gpu_request=dict(overrides.get("gpu_request", source.gpu_request)),
        node_constraint=dict(overrides.get("node_constraint", source.node_constraint)),
        priority=int(overrides.get("priority", source.priority)),
        timeout_seconds=int(overrides.get("timeout_seconds", source.timeout_seconds)),
        max_runtime_seconds=int(overrides.get("max_runtime_seconds", source.max_runtime_seconds)),
        repro_bundle_input={
            "git_commit_sha": str(source.repro_bundle.get("git_commit_sha") or ""),
            "image_digest": str(source.repro_bundle.get("image_digest_at_submit") or ""),
            "seed": int(source.repro_bundle.get("seed") or 0),
        },
        idempotency_key=idempotency_key,
        submitted_via=SubmittedVia.HUMAN,
        agent_session_id=None,
        parent_job_id=parent_id,
        derived_from_job_id=source_id,
        clone_source_job_id=source_id if lineage_kind == "clone" else None,
        retry_attempt=source.retry_attempt + 1 if lineage_kind == "retry" else 0,
        lineage_kind=lineage_kind,
        auto_retry_enabled=source.auto_retry_enabled,
        auto_retry_max_attempts=source.auto_retry_max_attempts,
        auto_retry_backoff_seconds=source.auto_retry_backoff_seconds,
        auto_retry_failure_types=source.auto_retry_failure_types,
        resume_checkpoint_id=overrides.get("resume_checkpoint_id"),
        source_workspace_id=source.source_workspace_id,
        outputs=parse_artifact_outputs(source.repro_bundle.get("artifact_outputs", [])),
        inputs=parse_resolved_artifact_inputs(source.repro_bundle.get("artifact_inputs", [])),
    )


class ResubmissionV3Service:
    """SDK V3 重试/克隆服务：从源任务快照派生新任务并提交。"""

    __slots__ = ("__data", "__submit")

    def __init__(
        self, data: DataClient, submit: Callable[[ActorContext, JobSpec], SubmissionResult],
    ) -> None:
        """初始化重试/克隆服务。

        Args:
            data: 插件 SDK 数据客户端。
            submit: 提交新任务的可调用对象（ActorContext, JobSpec）-> SubmissionResult。

        Raises:
            TypeError: 依赖类型不满足要求时抛出。
        """
        if type(data) is not DataClient or not callable(submit):
            raise TypeError("ResubmissionV3Service 依赖无效")
        self.__data = data
        self.__submit = submit

    def _source(self, actor: ActorContext, job_id: str) -> ResubmissionSource:
        """校验操作者身份与项目访问权后读取源任务快照。

        Args:
            actor: 操作者上下文。
            job_id: 源任务 id。

        Returns:
            源任务快照。

        Raises:
            IDORError: 匿名操作者或非项目成员时抛出。
            NotFound: 任务不存在时抛出。
        """
        if type(actor) is not ActorContext or actor.is_anonymous:
            raise IDORError("未授权的重试或克隆操作")
        source = ResubmissionRepository(self.__data).get(job_id)
        if source is None:
            raise NotFound("训练任务不存在")
        if not actor.is_superuser:
            try:
                ProjectAccessRepository(self.__data).require_member(
                    source.project_id, user_id=actor.user_id,
                )
            except PermissionError as exc:
                raise IDORError("不是项目成员") from exc
        return source

    def retry(
        self, actor: ActorContext, job_id: str, *, idempotency_key: str, **overrides,
    ) -> SubmissionResult:
        """对处于可重试状态且已完成结算的任务发起重试。

        Args:
            actor: 操作者上下文。
            job_id: 源任务 id。
            idempotency_key: 新任务幂等键。
            **overrides: 提交字段覆盖项。

        Returns:
            新任务提交结果。

        Raises:
            InvalidStateTransition: 状态不可重试或结算未完成时抛出。
        """
        source = self._source(actor, job_id)
        if source.state not in _RETRYABLE_STATES:
            raise InvalidStateTransition(current=source.state, requested="retry")
        if source.actual_gpu_hours is None:
            raise InvalidStateTransition(current=source.state, requested="retry_wait_settlement")
        return self.__submit(actor, _source_spec(
            source, lineage_kind="retry", idempotency_key=idempotency_key, overrides=overrides,
        ))

    def clone(
        self, actor: ActorContext, job_id: str, *, idempotency_key: str, **overrides,
    ) -> SubmissionResult:
        """基于源任务快照克隆一个新任务并提交。

        Args:
            actor: 操作者上下文。
            job_id: 源任务 id。
            idempotency_key: 新任务幂等键。
            **overrides: 提交字段覆盖项。

        Returns:
            新任务提交结果。
        """
        source = self._source(actor, job_id)
        return self.__submit(actor, _source_spec(
            source, lineage_kind="clone", idempotency_key=idempotency_key, overrides=overrides,
        ))


__all__ = ("ResubmissionV3Service",)
