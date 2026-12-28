"""实验应用服务：完全基于声明式 SDK 数据访问的实验管理。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Mapping, Optional

from src.plugin_sdk.errors import PluginConflictError, PluginValidationError

from ..dtos import ActorContext, ExperimentDTO
from .. import _get_plugin
from ..exceptions import ApprovalRejected, IDORError, NotFound, ValidationError
from ..repositories.experiments import (
    AnalysisJobRecord,
    ExperimentDraft,
    ExperimentPage,
    ExperimentRecord,
    ExperimentRepository,
)
from ..repositories.project_access import ProjectAccessRepository
from ..repositories.project_authorization import ProjectAuthorizationRepository
from ..uuid_identifiers import canonical_uuid_text


MAX_COMPARE_JOBS = 12
DEFAULT_COMPARE_JOBS = 8
DEFAULT_MAX_POINTS_PER_SERIES = 200
MAX_POINTS_PER_SERIES = 1000


def _require_actor(actor: ActorContext) -> None:
    """校验调用身份非匿名。"""
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError("未授权")


def _data(value=None):
    """返回给定数据源或插件默认数据客户端。"""
    if value is not None:
        return value
    from .. import _get_plugin

    return _get_plugin().ctx.data


def _dto(record: ExperimentRecord) -> ExperimentDTO:
    """把实验持久记录转换为 DTO。"""
    return ExperimentDTO(
        id=record.id, project_id=record.project_id, name=record.name,
        description=record.description, created_by_id=record.created_by_id,
        git_repo=record.git_repo, git_commit_sha=record.git_commit_sha,
        created_at=record.created_at, updated_at=record.updated_at,
    )


def _require_member(data, actor: ActorContext, project_id: str) -> None:
    """校验调用者是项目成员；超管放行。"""
    if actor.is_superuser:
        return
    try:
        ProjectAccessRepository(data).require_member(project_id, user_id=actor.user_id)
    except PermissionError as exc:
        raise IDORError("不是项目成员") from exc


def _require_admin(data, actor: ActorContext, project_id: str) -> None:
    """校验调用者是项目管理员；超管放行。"""
    if actor.is_superuser:
        return
    try:
        ProjectAuthorizationRepository(data).require_admin(project_id, user_id=actor.user_id)
    except PermissionError as exc:
        raise IDORError("需要项目管理员权限") from exc


def _public_data_error(error: Exception) -> None:
    """把 SDK 数据层冲突/校验异常映射为插件 ValidationError 后重抛。"""
    if isinstance(error, PluginConflictError):
        raise ValidationError(str(error)) from error
    if isinstance(error, PluginValidationError):
        raise ValidationError(str(error)) from error
    raise error


def create_experiment(
    actor: ActorContext,
    *,
    project_id: str,
    name: str,
    idempotency_key: str,
    description: str = "",
    git_repo: str = "",
    git_commit_sha: str = "",
    data=None,
) -> ExperimentDTO:
    """创建实验并按幂等键收敛重复请求。

    Args:
        actor: 调用身份，须为项目成员。
        project_id: 项目标识符。
        name: 实验名称。
        idempotency_key: 幂等键。
        description: 可选描述。
        git_repo: 可选关联仓库地址。
        git_commit_sha: 可选关联提交 SHA。
        data: 可选数据源。

    Returns:
        实验 DTO；重复请求返回同一实验。

    Raises:
        ValidationError: 名称、幂等键非法或幂等键被不同请求使用。
        NotFound: 项目不存在。
        IDORError: 非项目成员。
    """
    _require_actor(actor)
    normalized_name = str(name or "").strip()
    if not normalized_name:
        raise ValidationError("name 不能为空")
    normalized_key = str(idempotency_key or "").strip()
    if not normalized_key:
        raise ValidationError("缺少 Idempotency-Key")
    client = _data(data)
    if not ProjectAccessRepository(client).exists(project_id):
        raise NotFound("项目不存在")
    _require_member(client, actor, project_id)
    draft = ExperimentDraft(
        project_id=str(project_id), name=normalized_name, description=str(description or ""),
        created_by_id=actor.user_id, git_repo=str(git_repo or ""),
        git_commit_sha=str(git_commit_sha or "") or None,
    )
    try:
        record = ExperimentRepository(client).create(draft, idempotency_key=normalized_key)
    except Exception as error:
        _public_data_error(error)
    if not record.created and (
        record.project_id != draft.project_id
        or record.name != draft.name
        or record.description != draft.description
        or record.created_by_id != draft.created_by_id
        or record.git_repo != draft.git_repo
        or record.git_commit_sha != (draft.git_commit_sha or "")
    ):
        raise ValidationError("Idempotency-Key 已被不同实验请求使用")
    return _dto(record)


def list_experiments(
    actor: ActorContext,
    project_id: str,
    *,
    page: int = 1,
    page_size: int = 50,
    sort_by: str = 'created_at',
    descending: bool = True,
    include_running_jobs: bool = False,
    data=None,
) -> ExperimentPage:
    """分页列出项目实验；可选附带每个实验的运行中任务数。"""
    _require_actor(actor)
    client = _data(data)
    _require_member(client, actor, project_id)
    if sort_by not in {'name', 'description', 'created_by_id', 'created_at'} or type(descending) is not bool:
        raise ValidationError('实验排序参数无效')
    try:
        repository = ExperimentRepository(client)
        result = repository.list_for_project(
            str(project_id), page=int(page), page_size=int(page_size), sort_by=sort_by, descending=descending,
        )
        if include_running_jobs:
            counts = repository.running_job_counts_by_experiment(
                str(project_id), tuple(row.id for row in result.records),
            )
            result = ExperimentPage(
                records=result.records, total=result.total, page=result.page,
                page_size=result.page_size, running_job_counts=counts,
            )
        return result
    except (TypeError, ValueError) as exc:
        raise ValidationError(str(exc)) from exc


def _get_record(actor: ActorContext, experiment_id: str, *, data=None) -> ExperimentRecord:
    """解析实验记录并校验项目成员身份。"""
    _require_actor(actor)
    client = _data(data)
    record = ExperimentRepository(client).get(str(experiment_id))
    if record is None:
        raise NotFound("实验不存在")
    _require_member(client, actor, record.project_id)
    return record


def get_experiment(actor: ActorContext, experiment_id: str, *, data=None) -> ExperimentDTO:
    """按 ID 读取实验并返回 DTO。"""
    return _dto(_get_record(actor, experiment_id, data=data))


@dataclass(frozen=True, slots=True)
class TrackingExperimentContext:
    """Tracking 侧使用的最小实验上下文（ID、项目与名称）。"""

    id: str
    project_id: str
    name: str


def get_tracking_context(actor: ActorContext, experiment_id: str, *, data=None) -> TrackingExperimentContext:
    """读取实验的 Tracking 上下文并写审计。"""
    record = _get_record(actor, experiment_id, data=data)
    context = TrackingExperimentContext(str(record.id), str(record.project_id), record.name)
    _get_plugin().write_audit(
        int(actor.user_id), 'training.tracking.context.read', 'TrainingTracking',
        f'project_id={context.project_id}; experiment_id={context.id}',
    )
    return context


def _bounded_points(value: int | None) -> int:
    """校验每序列最大采样点数在 10 到上限之间。"""
    try:
        points = int(value or DEFAULT_MAX_POINTS_PER_SERIES)
    except (TypeError, ValueError) as exc:
        raise ValidationError("max_points_per_series 必须是整数") from exc
    if points < 10 or points > MAX_POINTS_PER_SERIES:
        raise ValidationError(f"max_points_per_series 必须在 10 到 {MAX_POINTS_PER_SERIES} 之间")
    return points


def _decimal_or_none(value) -> Optional[Decimal]:
    """把值解析为 Decimal；无法解析时返回 None。"""
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _seconds_between(start, end) -> Optional[int]:
    """计算两个时间点之间的秒数；任一端缺失时返回 None。"""
    if not start or not end:
        return None
    return max(0, int((end - start).total_seconds()))


def _downsample(points: list[dict], max_points: int) -> list[dict]:
    """等间隔降采样指标序列到指定点数，保留首尾与去重索引。"""
    if len(points) <= max_points:
        return points
    last_index = len(points) - 1
    selected = []
    seen = set()
    for index in range(max_points):
        raw = round(index * last_index / (max_points - 1))
        if raw not in seen:
            seen.add(raw)
            selected.append(points[raw])
    return selected


def _metric_direction(name: str) -> str:
    """按指标名推断优化方向：损失/错误类为 minimize，其余为 maximize。"""
    key = str(name or "").lower()
    if any(token in key for token in ("loss", "error", "wer", "cer", "perplexity", "ppl")):
        return "minimize"
    return "maximize"


def _latest_metric_values(metrics_by_job: dict[str, dict[str, list[dict]]]) -> dict[str, dict[str, str]]:
    """取每个任务每个指标序列的最后一个点作为最新值。"""
    return {
        job_id: {name: str(points[-1]["value"]) for name, points in by_name.items() if points}
        for job_id, by_name in metrics_by_job.items()
    }


def _rankings(latest_metrics: dict[str, dict[str, str]], jobs: list[AnalysisJobRecord]) -> dict:
    """按各指标最新值生成排名，并附 GPU 时长升序榜。"""
    metric_names = sorted({name for values in latest_metrics.values() for name in values})
    by_metric = {}
    for name in metric_names:
        direction = _metric_direction(name)
        rows = []
        for job in jobs:
            value = _decimal_or_none(latest_metrics.get(job.id, {}).get(name))
            if value is not None:
                rows.append({"job_id": job.id, "value": str(value)})
        rows.sort(key=lambda item: Decimal(item["value"]), reverse=direction == "maximize")
        by_metric[name] = {
            "direction": direction, "items": rows[:10],
            "best_job_id": rows[0]["job_id"] if rows else None,
        }
    by_gpu_hours = sorted(({
        "job_id": job.id, "actual_gpu_hours": str(job.actual_gpu_hours or Decimal("0")),
    } for job in jobs), key=lambda item: Decimal(item["actual_gpu_hours"]))
    return {"by_metric": by_metric, "by_gpu_hours": by_gpu_hours}


def _diffs(
    jobs: list[AnalysisJobRecord],
    *,
    params_by_job: Mapping[str, Mapping[str, str]] | None = None,
) -> list[dict]:
    """对比任务间配置与超参差异，只返回取值不一致的字段。"""
    fields = (
        ("entrypoint", lambda job: job.entrypoint),
        ("args", lambda job: list(job.args)),
        ("gpu_request", lambda job: dict(job.gpu_request)),
        ("env_preset_version_id", lambda job: job.env_preset_version_id),
        ("dataset_version_ids", lambda job: list(job.dataset_version_ids)),
        ("git_commit_sha", lambda job: job.repro_bundle.get("git_commit_sha", "")),
        ("image_digest", lambda job: job.repro_bundle.get("image_digest_at_submit") or job.repro_bundle.get("image_digest", "")),
        ("runner_kind", lambda job: job.runner_kind),
        ("max_runtime_seconds", lambda job: job.max_runtime_seconds),
    )
    result = []
    for name, getter in fields:
        values = {job.id: getter(job) for job in jobs}
        if len({json.dumps(value, ensure_ascii=False, sort_keys=True, default=str) for value in values.values()}) > 1:
            result.append({"field": name, "values": values})
    if params_by_job:
        param_keys = sorted({
            key
            for job in jobs
            for key in (params_by_job.get(job.id) or ())
        })
        for key in param_keys:
            values = {job.id: (params_by_job.get(job.id) or {}).get(key) for job in jobs}
            if len({json.dumps(value, ensure_ascii=False, sort_keys=True, default=str) for value in values.values()}) > 1:
                result.append({"field": f"param.{key}", "values": values})
    return result


def experiment_analysis(
    actor: ActorContext,
    experiment_id: str,
    *,
    job_ids: Optional[list[str]] = None,
    metric_names: Optional[list[str]] = None,
    max_points_per_series: int = DEFAULT_MAX_POINTS_PER_SERIES,
    data=None,
) -> dict:
    """聚合实验对比分析：任务摘要、指标序列、差异、排名与检查点推荐。

    Args:
        actor: 调用身份，须为项目成员。
        experiment_id: 实验 ID。
        job_ids: 可选的对比任务 ID 列表（最多 MAX_COMPARE_JOBS 个）。
        metric_names: 可选的指标名过滤。
        max_points_per_series: 每序列最大采样点数。
        data: 可选数据源。

    Returns:
        含实验信息、任务摘要、指标序列、差异、排名、检查点推荐与
        异常列表的分析字典。

    Raises:
        IDORError: 请求的任务不属于该实验。
        ValidationError: 任务数或采样点数超限。
    """
    exp = _get_record(actor, experiment_id, data=data)
    client = _data(data)
    max_points = _bounded_points(max_points_per_series)
    requested_ids = tuple(canonical_uuid_text(str(item)) for item in (job_ids or ()) if str(item))
    if len(requested_ids) > MAX_COMPARE_JOBS:
        raise ValidationError(f"一次最多对比 {MAX_COMPARE_JOBS} 个任务")
    repository = ExperimentRepository(client)
    jobs = list(repository.list_jobs(
        exp.id, requested_ids=requested_ids,
        limit=DEFAULT_COMPARE_JOBS,
    ))
    found_ids = {job.id for job in jobs}
    if set(requested_ids) - found_ids:
        raise IDORError("任务不属于该实验或不可见")
    if requested_ids:
        order = {job_id: index for index, job_id in enumerate(requested_ids)}
        jobs.sort(key=lambda job: order[job.id])

    selected_job_ids = tuple(job.id for job in jobs)
    metrics_by_job: dict[str, dict[str, list[dict]]] = {job_id: {} for job_id in selected_job_ids}
    if selected_job_ids:
        for metric in repository.list_metrics(selected_job_ids, metric_names=tuple(metric_names or ())):
            metrics_by_job.setdefault(metric.job_id, {}).setdefault(metric.name, []).append({
                "step": metric.step, "value": str(metric.value),
                "recorded_at": metric.recorded_at.isoformat() if metric.recorded_at else None,
            })
    metric_series = [{
        "job_id": job.id, "name": name, "direction": _metric_direction(name),
        "points": _downsample(points, max_points), "raw_points": len(points),
        "downsampled": len(points) > max_points,
    } for job in jobs for name, points in sorted(metrics_by_job.get(job.id, {}).items())]
    latest_metrics = _latest_metric_values(metrics_by_job)
    checkpoint_rows = repository.checkpoint_recommendations(selected_job_ids)
    params_by_job = repository.list_tracking_params(selected_job_ids, project_id=exp.project_id)
    checkpoints = {
        job_id: {
            "checkpoint_id": checkpoint.id, "artifact_id": checkpoint.artifact_id,
            "step": checkpoint.step, "metric_name": checkpoint.metric_name,
            "metric_value": str(checkpoint.metric_value) if checkpoint.metric_value is not None else None,
            "is_best": checkpoint.is_best, "is_latest": checkpoint.is_latest,
            "object_key": artifact.object_key,
            "name": artifact.name,
            "logical_path": artifact.logical_path,
        }
        for job_id, (checkpoint, artifact) in checkpoint_rows.items()
    }
    summaries = []
    anomalies = []
    for job in jobs:
        if not metrics_by_job.get(job.id):
            anomalies.append({"job_id": job.id, "type": "no_metrics", "severity": "warning"})
        if job.state == "failed":
            anomalies.append({"job_id": job.id, "type": "failed_job", "severity": "error", "exit_code": job.exit_code})
        summaries.append({
            "id": job.id, "state": job.state,
            "submitted_by_user_id": job.submitted_by_user_id, "entrypoint": job.entrypoint,
            "gpu_request": dict(job.gpu_request), "env_preset_version_id": job.env_preset_version_id,
            "dataset_version_ids": list(job.dataset_version_ids), "repro_bundle": dict(job.repro_bundle),
            "estimated_gpu_hours": str(job.estimated_gpu_hours),
            "reserved_gpu_hours": str(job.reserved_gpu_hours),
            "actual_gpu_hours": str(job.actual_gpu_hours or Decimal("0")),
            "duration_seconds": _seconds_between(job.started_at, job.finished_at),
            "submitted_at": job.submitted_at.isoformat() if job.submitted_at else None,
            "started_at": job.started_at.isoformat() if job.started_at else None,
            "finished_at": job.finished_at.isoformat() if job.finished_at else None,
            "exit_code": job.exit_code, "final_metrics": latest_metrics.get(job.id, {}),
            "recommended_checkpoint": checkpoints.get(job.id),
        })
    return {
        "experiment": {"id": exp.id, "project_id": exp.project_id, "name": exp.name},
        "selected_job_ids": list(selected_job_ids), "job_summaries": summaries,
        "metric_series": metric_series, "diffs": _diffs(jobs, params_by_job=params_by_job),
        "rankings": _rankings(latest_metrics, jobs),
        "checkpoint_recommendations": checkpoints, "anomalies": anomalies,
        "limits": {"max_jobs": MAX_COMPARE_JOBS, "max_points_per_series": max_points},
    }


def delete_experiment(
    actor: ActorContext,
    experiment_id: str,
    *,
    approval_token: str = "",
    data=None,
) -> dict:
    """经审批门删除实验。

    Args:
        actor: 调用身份，须为项目管理员。
        experiment_id: 实验 ID。
        approval_token: 可选的审批幂等令牌。
        data: 可选数据源。

    Returns:
        含 ``deleted``、``state`` 与 ``approval_id`` 的结果字典。

    Raises:
        NotFound: 实验不存在。
        IDORError: 非项目管理员。
        ApprovalRejected: 删除请求被审批拒绝。
    """
    exp = _get_record(actor, experiment_id, data=data)
    client = _data(data)
    _require_admin(client, actor, exp.project_id)

    from .approval_gate import STATUS_PENDING, request_approval

    decision = request_approval(
        operation="training.delete.experiment", resource_id=str(experiment_id),
        requester_user_id=actor.user_id, reason=f"删除实验 {exp.name}", urgency="high",
        idempotency_token=approval_token or f"delete-experiment:{experiment_id}",
        pending_context={
            "experiment_id": str(experiment_id),
            "resource_name": exp.name,
            "project_id": exp.project_id,
            "actor_is_superuser": actor.is_superuser,
        },
    )
    if decision.unavailable:
        return {"deleted": False, "state": "pending_approval_unavailable", "approval_id": decision.approval_id, "reason": decision.reason}
    if decision.denied:
        raise ApprovalRejected(decision.reason or "删除请求被审批拒绝")
    if decision.status == STATUS_PENDING:
        return {"deleted": False, "state": "pending_approval", "approval_id": decision.approval_id}
    if not decision.approved:
        return {"deleted": False, "state": decision.status, "approval_id": decision.approval_id}
    ExperimentRepository(client).delete(
        exp, approval_id=decision.approval_id, actor_user_id=actor.user_id,
    )
    return {
        "deleted": True, "state": "deleted", "approval_id": decision.approval_id,
        "experiment_id": str(experiment_id),
        "project_id": str(exp.project_id),
    }


__all__ = (
    "create_experiment", "list_experiments", "get_experiment", "delete_experiment",
    "experiment_analysis",
)
