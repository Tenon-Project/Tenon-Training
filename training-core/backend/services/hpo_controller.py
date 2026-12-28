"""声明式数据 HPO 控制器与 Trial→TrainingJob 编排。"""

from __future__ import annotations

import logging
import random
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable

from src.plugin_sdk.errors import PluginConflictError

from .. import _get_plugin
from ..dtos import ActorContext
from ..exceptions import ValidationError
from ..models import SubmittedVia
from ..repositories.hpo import HpoRepository, HpoStudyRecord, HpoTrialRecord
from ..repositories.project_management import ProjectManagementRepository
from .hpo_searchers import (
    BaseSearcher, CreateTrialAction, ShutdownAction, StopTrialAction,
    create_searcher, hpo_param_env_name, restore_searcher, sample_all, validate_search_space,
)
from .submission import JobSpec, cancel_job, submission_service


logger = logging.getLogger(__name__)
ACTIVE_TRIAL_STATES = ("pending", "submitted", "running")
TERMINAL_TRIAL_STATES = frozenset({"completed", "pruned", "failed", "cancelled"})
TERMINAL_STUDY_STATES = frozenset({"completed", "failed", "cancelled", "budget_exhausted"})
CLAIM_TIMEOUT = timedelta(minutes=5)


def repository() -> HpoRepository:
    """构造 HPO 仓储实例。"""
    return HpoRepository(_get_plugin().ctx.data)


def controller_tick(
    processor: Callable[[HpoStudyRecord, object, object], dict[str, Any]],
) -> dict[str, Any]:
    """对每个运行中 study 执行一次控制器 tick。

    Args:
        processor: 处理单个 study 的回调，返回值需含 _snapshot/_study_state。

    Returns:
        含 processed 数量与逐 study 结果的统计字典。
    """
    repo = repository()
    results: list[dict[str, Any]] = []
    for candidate in repo.running_studies():
        tick_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc)
        claimed: HpoStudyRecord | None = None
        try:
            study = repo.claim_study(
                candidate.id, claim_id=tick_id, now=now, stale_before=now - CLAIM_TIMEOUT,
            )
            claimed = study
            if study is None:
                continue
            result = processor(study, None, None)
            snapshot = result.pop("_snapshot")
            state = str(result.pop("_study_state") or study.state)
            repo.finish_tick(
                study_id=study.id, claim_id=tick_id, tick_id=tick_id,
                result=result, snapshot=snapshot, state=state,
            )
            if state in ("completed", "budget_exhausted"):
                from .hpo import _emit_hpo_audit

                _emit_hpo_audit(
                    "training.hpo.study.completed",
                    ActorContext(
                        user_id=study.created_by_user_id,
                        service_caller_plugin_id="training-core", _is_service=True,
                    ),
                    f"study_id={study.id} project_id={study.project_id} reason=controller state={state}",
                )
            results.append({"study_id": study.id, "result": result})
        except Exception as exc:
            logger.error(
                "HPO controller tick failed study=%s error=%s",
                candidate.id, type(exc).__name__, exc_info=True,
            )
            error = str(exc)[:500] or type(exc).__name__
            try:
                repo.finish_tick(
                    study_id=candidate.id, claim_id=tick_id, tick_id=tick_id,
                    result={"error": error}, snapshot=None, state="failed",
                )
            except PluginConflictError:
                logger.warning("HPO controller failure claim was superseded study=%s", candidate.id)
                continue
            if claimed is not None:
                try:
                    settle_active_trials(claimed)
                except Exception:
                    logger.debug(
                        "HPO settle on tick failure skipped study=%s",
                        candidate.id, exc_info=True,
                    )
            results.append({"study_id": candidate.id, "error": error})
    return {"processed": len(results), "studies": results}


def process_study_tick(study: HpoStudyRecord) -> dict[str, Any]:
    """推进单个 study 的一次完整 tick。

    Args:
        study: 待推进的 HPO study 记录。

    Returns:
        含 searcher 状态、动作、预算与并发信息的 tick 结果
        （_snapshot/_study_state 供 controller_tick 落盘）。
    """
    repo = repository()
    space = validate_search_space(dict(study.search_space_json))
    rng = random.Random()
    latest_snapshot = repo.latest_snapshot(study.id)
    final_state = study.state

    if latest_snapshot is not None:
        searcher = restore_searcher(dict(latest_snapshot.snapshot_json))
    else:
        searcher = create_searcher(
            study.strategy, max_trials=study.max_trials,
            max_concurrent=study.max_concurrent_trials,
            num_rungs=study.asha_num_rungs, divisor=study.asha_divisor,
            rung_interval=study.asha_rung_interval, direction=study.direction,
            seed=int(uuid.UUID(study.id).int % (2 ** 31)),
        )
        final_state = execute_actions(
            study, searcher, searcher.initial_trials(space, rng), space, rng,
        ) or final_state

    for trial in repo.trials(study.id, states=("pending",)):
        if repo.budget_exceeded(study):
            break
        submit_trial_job(study, trial)

    actions_taken: list[str] = []
    for trial in repo.trials(study.id):
        if trial.state in TERMINAL_TRIAL_STATES or not trial.job_id:
            continue
        job_state = repo.job_state(trial.job_id)
        if job_state is None:
            continue
        actions = []
        if job_state == "completed":
            observation = repo.latest_observation(study, trial)
            if observation is not None:
                metric_value, metric_step = observation
                trial = repo.update_trial(
                    trial, objective_value=metric_value, state="completed",
                )
                actions = searcher.on_trial_completed(
                    trial.id, float(metric_value), step=metric_step,
                )
            else:
                trial = repo.update_trial(
                    trial,
                    state="failed",
                    failure_type="user_code",
                    failure_code="metric_missing",
                )
                actions = searcher.on_trial_failed(trial.id, "metric_missing")
        elif job_state in {"failed", "cancelled", "preempted", "killed", "error", "timeout"}:
            failure_type = classify_trial_failure(job_state)
            reason = repo.job_failure_type(trial.job_id) if job_state in {"failed", "error"} else ""
            if reason in {
                "infrastructure", "dispatch_prepare_failed", "dispatch_retry_exhausted",
                "disk_quota_unavailable", "disk_quota_conflict",
                "isolation_account_unavailable", "runner",
            }:
                failure_type = "runner"
            trial = repo.update_trial(
                trial,
                state="failed" if job_state in {"failed", "error"} else "cancelled",
                failure_type=failure_type,
                failure_code=(
                    reason if failure_type == "runner"
                    else ("timeout" if job_state == "timeout" else failure_type)
                ),
            )
            actions = searcher.on_trial_failed(trial.id, job_state)
        elif job_state == "running":
            if trial.state != "running":
                trial = repo.update_trial(trial, state="running")
            if trial.id not in searcher.trial_rungs:
                actions.extend(searcher.on_trial_created(trial.id))
            observation = repo.latest_observation(study, trial)
            if observation is not None:
                metric_value, metric_step = observation
                actions.extend(searcher.on_trial_result(trial.id, float(metric_value), metric_step))
        if actions:
            state = execute_actions(study, searcher, actions, space, rng)
            final_state = state or final_state
            actions_taken.extend(type(action).__name__ for action in actions)

    budget_exceeded = repo.budget_exceeded(study)
    active_count = len(repo.trials(study.id, states=ACTIVE_TRIAL_STATES))
    if budget_exceeded:
        # 提交前预算检查：停止提交新 trial，不强杀运行中 trial（等其自然结算，
        # 结算时 objective 指标可正常落库）；无活跃 trial 后收敛终态，
        # 有成功 trial 记 completed，否则记 budget_exhausted。
        # 预算门控期间不走 is_done 收敛（force_done 会使 is_done 恒真），
        # 终态决策仅由本分支做出。
        searcher.force_done = True
        actions_taken.append("budget_exceeded")
        if active_count == 0 and final_state == "running":
            has_success = any(trial.state == "completed" for trial in repo.trials(study.id))
            final_state = "completed" if has_success else "budget_exhausted"
    elif not active_count and final_state == "running":
        trials = repo.trials(study.id)
        if searcher.is_done() or (trials and all(t.state in TERMINAL_TRIAL_STATES for t in trials)):
            final_state = "completed" if any(t.state == "completed" for t in trials) else "failed"
    if final_state in TERMINAL_STUDY_STATES and final_state != study.state:
        settle_active_trials(study)

    snapshot = searcher.snapshot()
    return {
        "searcher_state": snapshot,
        "actions": actions_taken,
        "is_done": searcher.is_done(),
        "budget_exceeded": budget_exceeded,
        "active_count": active_count,
        "concurrency_available": active_count < study.max_concurrent_trials,
        "_snapshot": snapshot,
        "_study_state": final_state,
    }


def execute_actions(
    study: HpoStudyRecord,
    searcher: BaseSearcher,
    actions: list[CreateTrialAction | StopTrialAction | ShutdownAction],
    space: dict[str, object],
    rng: random.Random,
) -> str | None:
    """顺序执行 searcher 产出的动作列表。

    Args:
        study: 所属 HPO study。
        searcher: 搜索策略对象。
        actions: 待执行动作（创建/停止/关闭）。
        space: 搜索空间。
        rng: 采样随机源。

    Returns:
        收到 ShutdownAction 时的终态，否则为 None。
    """
    repo = repository()
    pending_actions = list(actions)
    final_state: str | None = None
    while pending_actions:
        action = pending_actions.pop(0)
        if isinstance(action, CreateTrialAction):
            # 提交前预算检查：预算已占用即拒绝新 trial 提交（不影响运行中 trial）
            if repo.budget_exceeded(study):
                continue
            params = action.params or sample_all(space, rng)
            trials = repo.trials(study.id)
            next_no = max((trial.trial_no for trial in trials), default=0) + 1
            trial = create_and_submit_trial_job(study, params, next_no)
            if trial is not None:
                searcher.on_trial_created(trial.id)
                if trial.state == "failed":
                    pending_actions.extend(searcher.on_trial_failed(trial.id, "submission_failed"))
        elif isinstance(action, StopTrialAction):
            trial = repo.trial(action.trial_id)
            if trial is None or trial.state not in ACTIVE_TRIAL_STATES:
                continue
            if trial.job_id:
                actor = ActorContext(
                    user_id=study.created_by_user_id, username="hpo-controller",
                    is_superuser=False,
                )
                try:
                    cancel_job(actor, trial.job_id)
                except Exception as exc:
                    logger.warning(
                        "HPO stop trial failed trial=%s error=%s",
                        trial.id, type(exc).__name__,
                    )
                    continue
            repo.update_trial(trial, state="pruned", pruned=True)
            pending_actions.extend(searcher.on_trial_pruned(trial.id))
        elif isinstance(action, ShutdownAction):
            final_state = "failed" if action.failure else "completed"
            searcher.force_done = True
    return final_state


def settle_active_trials(study: HpoStudyRecord) -> None:
    """Study 进入终态时同步终结活跃 trial，避免孤儿 running/submitted trial 及其 job。"""
    repo = repository()
    for trial in repo.trials(study.id, states=ACTIVE_TRIAL_STATES):
        if trial.job_id:
            actor = ActorContext(
                user_id=study.created_by_user_id, username="hpo-controller",
                is_superuser=False,
            )
            try:
                cancel_job(actor, trial.job_id)
            except Exception as exc:
                logger.warning(
                    "HPO study settle cancel trial job failed trial=%s error=%s",
                    trial.id, type(exc).__name__,
                )
        repo.update_trial(trial, state="cancelled", failure_type="resource")


def create_trial_job(
    study: HpoStudyRecord, params: dict[str, Any], trial_no: int,
) -> HpoTrialRecord | None:
    """创建 Trial 记录；未创建成功（已存在）时返回 None。"""
    trial, created = repository().create_trial(study, params, trial_no)
    return trial if created else None


def create_and_submit_trial_job(
    study: HpoStudyRecord, params: dict[str, object], trial_no: int,
) -> HpoTrialRecord | None:
    """创建 Trial 并提交任务；提交失败时回滚删除 pending trial。"""
    trial = create_trial_job(study, dict(params), trial_no)
    if trial is None:
        return None
    try:
        submit_trial_job(study, trial)
    except Exception:
        current = repository().trial(trial.id)
        if current is not None and current.state == "pending":
            repository().delete_trial(current)
        raise
    return repository().trial(trial.id)


class TrialPreparationError(ValidationError):
    """Trial 派发准备失败；携带机器可读失败码。"""

    def __init__(self, code: str, message: str):
        """保存失败码并透传用户消息。"""
        super().__init__(message)
        self.failure_code = code


def _complete_trial_gpu_request(gpu: dict[str, object], study: HpoStudyRecord) -> dict[str, object]:
    """HPO 模板缺省 vendor 时按项目作用域 GPU 设备摘要补全 vendor/model。

    UI 提交链的完整 gpu spec 由用户在提交页选择后带回；HPO 模板常只有
    {count, kind}，派发准备又强制要求 vendor，缺省会退化为派发层无限重试。
    设备清单与派发载荷同口径：按项目默认资源池收窄（job_query 注入
    ``default_resource_pool_slug`` 的同一数据源），池未配置时取调用者可见
    的项目作用域容量。唯一 (vendor, model) 时静默补全；多型号或无设备时
    显式 4xx 失败（fail fast），由 submit_trial_job 的失败分支把 trial 落
    failed（failure_type=runner）。
    """
    vendor = str(gpu.get("vendor") or "").strip()
    if vendor:
        return gpu
    if str(gpu.get("kind", "gpu")).strip().lower() != "gpu":
        return gpu
    from .scheduler_contract import list_gpu_device_specs

    actor = ActorContext(
        user_id=study.created_by_user_id, username="hpo-controller", is_superuser=False,
    )
    project = ProjectManagementRepository(_get_plugin().ctx.data).project(study.project_id)
    if project is None:
        raise TrialPreparationError("project_missing", "所属项目不存在")
    slugs = project.resource_pool_slugs
    options = list_gpu_device_specs(actor, project_pool_slugs=slugs) if len(slugs) > 1 else list_gpu_device_specs(actor, project_pool_slug=slugs[0] if slugs else '')
    model = str(gpu.get("model") or "").strip().casefold()
    minimum_gb = gpu.get("min_memory_gb")
    candidates = [
        option for option in options
        if (not model or option.model.casefold() == model)
        and not (type(minimum_gb) is int and option.memory_gb < minimum_gb)
    ]
    if not candidates:
        raise TrialPreparationError(
            "gpu_unavailable",
            'HPO 模板缺少可用 GPU 设备：请确认项目默认资源池、节点在线及显存要求',
        )
    distinct = {(option.vendor, option.model) for option in candidates}
    if len(distinct) != 1:
        raise TrialPreparationError("gpu_ambiguous", "项目内存在多种 GPU 型号，请在模板中指定厂商和型号")
    (filled_vendor, filled_model), = distinct
    return {**gpu, "vendor": filled_vendor, "model": filled_model}


def submit_trial_job(study: HpoStudyRecord, trial: HpoTrialRecord) -> None:
    """把 pending 状态的 trial 组装为 JobSpec 并提交训练任务。

    Args:
        study: 所属 HPO study（提供任务模板）。
        trial: 待提交的 trial 记录。

    失败时（模板缺失、准备异常）将 trial 落为 failed 并写入失败码。
    """
    repo = repository()
    current = repo.trial(trial.id)
    if current is None or current.study_id != study.id or current.state != "pending":
        return
    template = dict(study.job_template_json)
    if not template:
        repo.update_trial(current, state="failed", failure_type="runner", failure_code="template_missing")
        return
    try:
        env_vars = dict(template.get("env_vars") or {})
        for key, value in current.params_json.items():
            env_vars[hpo_param_env_name(str(key))] = str(value)
        spec = JobSpec(
            project_id=study.project_id, experiment_id=study.experiment_id,
            env_preset_version_id=str(template.get("env_preset_version_id", "")),
            code_snapshot_id=str(template["code_snapshot_id"]) if template.get("code_snapshot_id") else None,
            dataset_version_ids=tuple(str(value) for value in template.get("dataset_version_ids") or ()),
            entrypoint=str(template.get("entrypoint", "train.py")),
            args=tuple(template.get("args") or ()), env_vars=env_vars,
            secret_refs=tuple(str(value) for value in template.get("secret_refs") or ()),
            # working_dir 默认空串，由各 runner 归一化自身合法默认工作区
            # （venv 归一 workspace 相对路径、docker 用 /workspace），不在此硬编码
            # 对 venv runner 非法的 /workspace 默认值。
            working_dir=str(template.get("working_dir", "")),
            gpu_request=_complete_trial_gpu_request(dict(template.get("gpu_request") or {"count": 1, "kind": "gpu"}), study),
            node_constraint=dict(template.get("node_constraint") or {}),
            priority=int(template.get("priority", 0) or 0),
            timeout_seconds=int(template.get("timeout_seconds", 0) or 0),
            max_runtime_seconds=int(template.get("max_runtime_seconds", 3600) or 3600),
            repro_bundle_input=dict(template.get("repro_bundle_input") or {}),
            idempotency_key=f"hpo-trial-{current.id}", submitted_via=SubmittedVia.AGENT,
            agent_session_id=None, parent_job_id=None, derived_from_job_id=None,
            clone_source_job_id=None, retry_attempt=0, lineage_kind="original",
            auto_retry_enabled=False, auto_retry_max_attempts=0,
            auto_retry_backoff_seconds=300,
            auto_retry_failure_types=("infrastructure",), resume_checkpoint_id=None,
        )
        service = submission_service()
        prepared = service.prepare(ActorContext(
            user_id=study.created_by_user_id, username="hpo-controller", is_superuser=False,
        ), spec)
    except Exception as exc:
        logger.error(
            "HPO trial preparation failed trial=%s error=%s",
            current.id, type(exc).__name__, exc_info=True,
        )
        refreshed = repo.trial(current.id)
        if refreshed is not None and refreshed.state == "pending":
            if isinstance(exc, TrialPreparationError):
                code = exc.failure_code
            elif type(exc).__name__ in {"InsufficientProjectQuota", "InsufficientUserQuota"}:
                code = "budget"
            else:
                code = "prepare_failed"
            repo.update_trial(refreshed, state="failed", failure_type="runner", failure_code=code)
        return
    updated, submitted = repo.submit_and_link_trial(current, prepared)
    service.complete(prepared, submitted)
    logger.info("HPO trial submitted trial=%s job=%s", updated.id, submitted.id)


def check_budget_exceeded(study: HpoStudyRecord) -> bool:
    """查询 study 是否已超出预算。"""
    return repository().budget_exceeded(study)


def classify_trial_failure(job_state: str) -> str:
    """按 job 终态归类 trial 失败类型（user_code/resource/runner）。"""
    return {
        "failed": "user_code", "error": "user_code", "preempted": "resource",
        "cancelled": "resource", "timeout": "resource", "killed": "resource",
    }.get(str(job_state), "runner")


def get_job_state(job_id: str) -> str | None:
    """查询关联 job 的当前状态；不存在时返回 None。"""
    return repository().job_state(job_id)


def get_trial_observation(
    study: HpoStudyRecord, trial: HpoTrialRecord,
) -> tuple[Decimal, int] | None:
    """查询 trial 最新观测指标（值, 步数）；无观测时返回 None。"""
    return repository().latest_observation(study, trial)


__all__ = (
    "ACTIVE_TRIAL_STATES", "TERMINAL_STUDY_STATES", "TERMINAL_TRIAL_STATES",
    "check_budget_exceeded", "classify_trial_failure", "controller_tick",
    "create_and_submit_trial_job", "create_trial_job", "execute_actions",
    "get_job_state", "get_trial_observation", "process_study_tick", "settle_active_trials",
    "submit_trial_job",
)
