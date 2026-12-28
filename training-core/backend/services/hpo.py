"""HPO 控制器服务。

管理 HPO Study 的生命周期、Trial 提交和早期停止。

设计要点：
- Study 是 training-core 的领域事实，状态机为：
  draft -> pending_approval -> running -> completed/failed/cancelled
                                ↘ paused -> running
- Trial 必须转成普通 TrainingJob，通过 SubmissionService.submit() 进入调度器。
  不能绕过预算和资源池。
- 早期停止通过 cancel_job() 进入正常取消链路。
- 控制器通过周期任务 hpo_controller_tick 执行，每 60 秒触发一次。
- 搜索器状态通过 HpoSearcherSnapshot 持久化，支持崩溃恢复。
- Budget 控制：max_total_gpu_hours 预检，超预算时停止创建新 trial。
- 并发控制：max_concurrent_trials 限制活跃 trial 数量。
- 故障恢复：通过 HpoSearcherSnapshot + HpoControllerTick 幂等记录实现。
- Trial 失败分类：user_code / resource / runner / budget。
"""
from __future__ import annotations

import logging
import random as _random
from decimal import Decimal, InvalidOperation
from typing import Any

from src.plugin_sdk.errors import PluginConflictError

from .. import _get_plugin
from ..dtos import ActorContext
from ..exceptions import Conflict, HpoExecutorNotMember, IDORError, NotFound, UpstreamUnavailable, ValidationError
from ..repositories.hpo import HpoRepository, HpoStudyRecord, HpoTrialRecord
from ..schemas.hpo import parse_job_template
from ..repositories.env_preset_version_reads import EnvPresetVersionReadRepository
from ..repositories.code_snapshot_reads import CodeSnapshotReadRepository
from ..repositories.dataset_version_reads import DatasetVersionReadRepository
from ..repositories.project_access import ProjectAccessRepository
from . import _common as _C
from ._auth import _assert_actor_authorized
from .hpo_searchers import (
    BaseSearcher,
    CreateTrialAction,
    ShutdownAction,
    StopTrialAction,
    validate_search_space,
    DIRECTIONS,
    STRATEGIES,
)

logger = logging.getLogger(__name__)

HPO_CONTROLLER_TICK_TASK_TYPE = 'training_core.hpo_controller_tick'


def _repository() -> HpoRepository:
    """返回 HPO 声明式仓储。"""
    return HpoRepository(_get_plugin().ctx.data)


def _emit_hpo_audit(action: str, actor: ActorContext, content: str) -> None:
    """写入 HPO 操作审计日志。

    参数:
        action: 审计动作名称（已在 hooks.py 中通过 @audit_action 声明）
        actor: 操作者上下文
        content: 人类可读的审计内容摘要
    """
    try:
        from .. import _get_plugin
        plugin = _get_plugin()
        if plugin is not None:
            plugin.write_audit(int(actor.user_id), action, 'TrainingHpo', content)
    except Exception as exc:
        logger.warning(f'[training-core/hpo] 审计写入失败 action={action}: {exc}')

STUDY_STATES = frozenset({
    'draft', 'pending_approval', 'running', 'paused', 'completed', 'failed',
    'cancelled', 'budget_exhausted',
})
TRIAL_STATES = frozenset({
    'pending', 'submitted', 'running', 'completed', 'pruned', 'failed', 'cancelled',
})

# Trial 活跃状态（未终态）
ACTIVE_TRIAL_STATES = frozenset({'pending', 'submitted', 'running'})
# Trial 终态
TERMINAL_TRIAL_STATES = frozenset({'completed', 'pruned', 'failed', 'cancelled'})

# Trial 失败分类映射：job_state -> failure_type
_FAILURE_TYPE_MAP = {
    'failed': 'user_code',
    'error': 'user_code',
    'preempted': 'resource',
    'cancelled': 'resource',
    'timeout': 'resource',
    'killed': 'resource',
}


def _authorize_project(actor: ActorContext, project_id: object) -> bool:
    """校验 actor 对项目的访问权。"""
    is_service = _assert_actor_authorized(actor)
    if is_service or actor.is_superuser:
        return is_service
    if not _C.user_is_project_member(project_id, actor.user_id):
        raise IDORError('不是项目成员')
    return False


def _strict_int(value: object, field: str, *, minimum: int, maximum: int) -> int:
    """严格整数校验：类型必须是 int 且落在闭区间内。"""
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValidationError(f'{field} 必须在 {minimum} 到 {maximum} 之间')
    return value


def _study_requires_start_approval(study_row: object) -> bool:
    """判断 HPO Study 启动是否需要平台审批。

    项目的 ``agent_auto_approve_threshold_gpu_hours`` 为空时表示所有 HPO
    启动都需要审批；否则当 Study 声明的 GPU 小时预算超过阈值时需要审批。
    """
    threshold = _repository().project_approval_threshold(str(study_row.project_id))
    if threshold is None:
        return True
    return _C.to_decimal(study_row.max_total_gpu_hours) > _C.to_decimal(threshold)


def _request_study_start_approval(
    actor: ActorContext,
    study_row: object,
    approval_token: str,
) -> tuple[bool, str]:
    """请求 HPO Study 启动审批并返回是否允许继续。

    返回值:
        ``(allowed, approval_id)``，当 allowed 为 False 时调用方应保持
        ``pending_approval`` 状态并把 approval_id 返回给前端。
    """
    if not _study_requires_start_approval(study_row):
        return True, ''
    from .approval_gate import STATUS_PENDING, STATUS_UNAVAILABLE, request_approval
    decision = request_approval(
        operation='training.hpo.study.start',
        resource_id=str(study_row.id),
        requester_user_id=int(actor.user_id),
        reason=f'启动 HPO Study {study_row.id}',
        urgency='normal',
        idempotency_token=approval_token or f'hpo-start:{study_row.id}',
        pending_context={
            'project_id': str(study_row.project_id),
            'study_id': str(study_row.id),
            'max_total_gpu_hours': str(study_row.max_total_gpu_hours),
            'actor_is_superuser': bool(actor.is_superuser),
        },
    )
    if decision.denied:
        raise IDORError(decision.reason or 'HPO Study 启动审批被拒绝')
    if decision.status == STATUS_UNAVAILABLE:
        raise UpstreamUnavailable('审批服务暂不可用', code='training.hpo.approval_unavailable')
    if decision.status == STATUS_PENDING:
        return False, decision.approval_id
    if not decision.approved:
        raise Conflict('HPO Study 启动审批已失效', code='training.hpo.approval_expired')
    return True, decision.approval_id


def _study_trial_summary(row: object, repository: HpoRepository | None = None) -> dict[str, object]:
    """从真实 Trial 记录派生列表和详情需要的摘要。

    HPO 页面只能展示已持久化的 Trial 事实；不在前端猜测进度，也不把
    max_total_gpu_hours 转成费用或预算展示。
    """
    records = (repository or _repository()).trials(_C.to_uuid_str(row.id))
    completed_states = {'completed', 'pruned'}
    completed_count = sum(1 for trial in records if trial.state in TERMINAL_TRIAL_STATES)
    candidates = [
        trial for trial in records
        if trial.state in completed_states and trial.objective_value is not None
    ]
    best = None
    for trial in candidates:
        if best is None:
            best = trial
            continue
        if row.direction == 'maximize' and trial.objective_value > best.objective_value:
            best = trial
        elif row.direction != 'maximize' and trial.objective_value < best.objective_value:
            best = trial
    return {
        'trial_count': len(records),
        'completed_trial_count': completed_count,
        'best_objective_value': str(best.objective_value) if best is not None else None,
        'best_trial_no': int(best.trial_no) if best is not None else None,
    }


def _study_to_response(row: object, repository: HpoRepository | None = None) -> dict[str, object]:
    """序列化 HpoStudy 及真实 Trial 摘要。"""
    response = {
        'id': _C.to_uuid_str(row.id),
        'project_id': _C.to_uuid_str(row.project_id),
        'experiment_id': _C.to_uuid_str(row.experiment_id),
        'name': row.name or '',
        'strategy': row.strategy or 'random',
        'objective_metric': row.objective_metric or 'loss',
        'direction': row.direction or 'minimize',
        'max_trials': int(row.max_trials or 10),
        'max_concurrent_trials': int(row.max_concurrent_trials or 1),
        'max_total_gpu_hours': str(_C.maybe_decimal(row.max_total_gpu_hours) or Decimal('0')),
        'state': row.state or 'draft',
        **({'approval_id': row.approval_id} if row.state == 'pending_approval' and row.approval_id else {}),
        'search_space': _C._json_value(row.search_space_json, {}),
        'job_template': {key: value for key, value in _C._json_value(row.job_template_json, {}).items()
                         if key != 'code_snapshot_id'},
        'asha_num_rungs': int(row.asha_num_rungs or 1),
        'asha_divisor': int(row.asha_divisor or 4),
        'asha_rung_interval': int(row.asha_rung_interval or 100),
        'created_by_user_id': int(row.created_by_user_id or 0),
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'updated_at': row.updated_at.isoformat() if row.updated_at else None,
    }
    response.update(_study_trial_summary(row, repository))
    return response


def _trial_to_response(row: object) -> dict[str, object]:
    """序列化 HpoTrial。"""
    return {
        'id': _C.to_uuid_str(row.id),
        'study_id': _C.to_uuid_str(row.study_id),
        'project_id': _C.to_uuid_str(row.project_id),
        'trial_no': int(row.trial_no or 0),
        'params': _C._json_value(row.params_json, {}),
        'state': row.state or 'pending',
        'job_id': _C.to_uuid_str(row.job_id) if row.job_id else '',
        'objective_value': str(row.objective_value) if row.objective_value is not None else None,
        'rung': int(row.rung or 0),
        'pruned': bool(row.pruned),
        'failure_type': row.failure_type or '',
        'failure_code': row.failure_code or '',
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'updated_at': row.updated_at.isoformat() if row.updated_at else None,
    }


def _get_visible_study(actor: ActorContext, project_id: str, study_id: str):
    """获取 Study 并校验可见性。"""
    _authorize_project(actor, project_id)
    row = _repository().study(project_id, study_id)
    if row is None:
        raise NotFound('HPO Study 不存在')
    return row


def create_study(
    actor: ActorContext,
    project_id: str,
    *,
    experiment_id: str,
    name: str,
    strategy: str = 'random',
    objective_metric: str = 'loss',
    direction: str = 'minimize',
    max_trials: int = 10,
    max_concurrent_trials: int = 1,
    max_total_gpu_hours: str = '0',
    search_space: dict[str, Any] | None = None,
    job_template: dict[str, object] | None = None,
    asha_num_rungs: int = 3,
    asha_divisor: int = 4,
    asha_rung_interval: int = 100,
) -> dict[str, object]:
    """创建 HPO Study。

    Args:
        actor: 调用者上下文。
        project_id: 项目 ID。
        experiment_id: 实验 ID。
        name: Study 名称（项目内唯一）。
        strategy: 搜索策略（random/grid/asha）。
        objective_metric: 优化指标名。
        direction: 优化方向（minimize/maximize）。
        max_trials: 最大 trial 数。
        max_concurrent_trials: 最大并发 trial 数。
        max_total_gpu_hours: 最大 GPU 小时预算。
        search_space: 搜索空间。
        job_template: Trial job 模板（entrypoint, args, gpu_request 等）。
        asha_num_rungs: ASHA rung 数量。
        asha_divisor: ASHA 减半因子。
        asha_rung_interval: ASHA rung 间隔。

    Returns:
        HpoStudy 序列化结果。

    Raises:
        IDORError: actor 不是项目成员。
        ValidationError: 参数非法。
    """
    _authorize_project(actor, project_id)
    repository = _repository()
    if not repository.experiment_exists(project_id, experiment_id):
        raise NotFound('实验不存在')
    name_clean = str(name or '').strip()
    if not name_clean or len(name_clean) > 200:
        raise ValidationError('name 非法')
    if strategy not in STRATEGIES:
        raise ValidationError(f'非法策略: {strategy!r}')
    if direction not in DIRECTIONS:
        raise ValidationError(f'非法方向: {direction!r}')
    max_trials_i = _strict_int(max_trials, 'max_trials', minimum=1, maximum=500)
    max_concurrent_i = _strict_int(
        max_concurrent_trials, 'max_concurrent_trials', minimum=1, maximum=20,
    )
    if max_concurrent_i > max_trials_i:
        raise ValidationError('max_concurrent_trials 不能大于 max_trials')
    if search_space is None:
        raise ValidationError('search_space 不能为空')
    validate_search_space(search_space)
    if job_template is None:
        raise ValidationError('job_template 不能为空')
    parsed_template = _validate_template_references(actor, project_id, job_template)
    asha_rungs_i = _strict_int(asha_num_rungs, 'asha_num_rungs', minimum=1, maximum=20)
    asha_divisor_i = _strict_int(asha_divisor, 'asha_divisor', minimum=2, maximum=100)
    asha_interval_i = _strict_int(
        asha_rung_interval, 'asha_rung_interval', minimum=1, maximum=10_000_000,
    )
    try:
        budget = Decimal(str(max_total_gpu_hours))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValidationError('max_total_gpu_hours 必须是非负数') from exc
    if not budget.is_finite() or budget < 0:
        raise ValidationError('max_total_gpu_hours 必须是非负数')
    try:
        row = repository.create_study({
            'project_id': project_id, 'experiment_id': experiment_id, 'name': name_clean,
            'strategy': strategy, 'objective_metric': str(objective_metric or 'loss')[:160],
            'direction': direction, 'max_trials': max_trials_i,
            'max_concurrent_trials': max_concurrent_i,
            'max_total_gpu_hours': budget,
            'state': 'draft', 'search_space_json': dict(search_space),
            'job_template_json': parsed_template,
            'asha_num_rungs': asha_rungs_i,
            'asha_divisor': asha_divisor_i,
            'asha_rung_interval': asha_interval_i,
            'created_by_user_id': actor.user_id, 'controller_claim_id': '',
            'controller_claimed_at': None,
        })
    except (ValueError, PluginConflictError) as exc:
        raise ValidationError(str(exc)) from exc
    _emit_hpo_audit(
        'training.hpo.study.created', actor,
        f'study_id={row.id} project_id={project_id} name={name_clean} strategy={strategy}',
    )
    return _study_to_response(row)


def _validate_template_references(actor: ActorContext, project_id: str, value: object, *, require_environment: bool = False) -> dict[str, object]:
    """校验任务模板中的项目资源。"""
    template = parse_job_template(value)
    environment = str(template.get('env_preset_version_id') or '')
    if require_environment and not environment:
        raise ValidationError('启动前必须配置训练环境版本')
    data = _get_plugin().ctx.data
    if environment and EnvPresetVersionReadRepository(data).get_for_project(project_id, environment) is None:
        raise NotFound('项目内训练环境版本不存在')
    snapshot = str(template.get('code_snapshot_id') or '')
    if snapshot and CodeSnapshotReadRepository(data).get_ready_for_project(project_id, snapshot) is None:
        raise NotFound('项目代码不可用')
    if require_environment and not snapshot:
        code = CodeSnapshotReadRepository(data).project_code(project_id)
        if code is not None:
            if code.status in {'pending', 'running'}:
                raise ValidationError('项目代码正在准备，请稍后启动')
            if code.status != 'ready':
                raise ValidationError('项目代码暂不可用')
            template['code_snapshot_id'] = code.id
    datasets = template.get('dataset_version_ids')
    if isinstance(datasets, list) and datasets:
        try:
            DatasetVersionReadRepository(data).require_for_project(project_id, datasets)
        except PermissionError as exc:
            raise IDORError('数据集版本不存在或不属于当前项目') from exc
    refs = template.get('secret_refs')
    if isinstance(refs, list) and refs:
        from .secrets import validate_secret_refs
        validate_secret_refs(actor, project_id, refs)
    return template


def list_studies(actor: ActorContext, project_id: str) -> list[dict[str, object]]:
    """列出项目内 HPO Study。"""
    _authorize_project(actor, project_id)
    repository = _repository()
    rows = repository.studies(project_id)
    return [_study_to_response(row, repository) for row in rows]


def get_study(actor: ActorContext, project_id: str, study_id: str) -> dict[str, object]:
    """获取单个 HPO Study。"""
    row = _get_visible_study(actor, project_id, study_id)
    return _study_to_response(row)


def start_study(
    actor: ActorContext,
    project_id: str,
    study_id: str,
    *,
    approval_token: str = '',
) -> dict[str, object]:
    """启动 Study（从 draft/pending_approval 转为 running）。"""
    _authorize_project(actor, project_id)
    row = _repository().study(project_id, study_id)
    if row is None:
        raise NotFound('HPO Study 不存在')
    if row.state not in ('draft', 'pending_approval', 'paused'):
        raise Conflict(f'Study 状态为 {row.state}，无法启动')
    template = _validate_template_references(actor, project_id, row.job_template_json, require_environment=True)
    try:
        ProjectAccessRepository(_get_plugin().ctx.data).require_member(project_id, user_id=row.created_by_user_id)
    except PermissionError as exc:
        raise HpoExecutorNotMember(str(exc)) from exc
    allowed, approval_id = _request_study_start_approval(actor, row, approval_token)
    if not allowed:
        row = _repository().update_study_state(
            row, state='pending_approval', approval_id=approval_id, job_template=template,
        )
        response = _study_to_response(row)
        _emit_hpo_audit(
            'training.hpo.study.started', actor,
            f'study_id={row.id} project_id={project_id} state=pending_approval approval_id={approval_id}',
        )
        return response
    row = _repository().update_study_state(row, state='running', job_template=template)
    _emit_hpo_audit(
        'training.hpo.study.started', actor,
        f'study_id={row.id} project_id={project_id}',
    )
    return _study_to_response(row)


def pause_study(actor: ActorContext, project_id: str, study_id: str) -> dict[str, object]:
    """暂停 Study。"""
    _authorize_project(actor, project_id)
    row = _repository().study(project_id, study_id)
    if row is None:
        raise NotFound('HPO Study 不存在')
    if row.state != 'running':
        raise Conflict(f'Study 状态为 {row.state}，无法暂停')
    row = _repository().update_study_state(row, state='paused')
    _emit_hpo_audit(
        'training.hpo.study.paused', actor,
        f'study_id={row.id} project_id={project_id}',
    )
    return _study_to_response(row)


def cancel_study(actor: ActorContext, project_id: str, study_id: str) -> dict[str, object]:
    """取消 Study（同时取消所有活跃 trial）。"""
    _authorize_project(actor, project_id)
    repository = _repository()
    row = repository.study(project_id, study_id)
    if row is None:
        raise NotFound('HPO Study 不存在')
    if row.state in ('completed', 'cancelled', 'failed', 'budget_exhausted'):
        return _study_to_response(row)
    active_trials = repository.trials(study_id, states=('pending', 'submitted', 'running'))
    cancelled_trials: list[HpoTrialRecord] = []
    for trial in active_trials:
        if trial.job_id:
            from .submission import cancel_job
            try:
                cancel_job(actor, str(trial.job_id))
            except Exception as exc:
                logger.warning(f'HPO cancel trial {trial.id} job {trial.job_id} failed: {exc}')
                continue
        cancelled_trials.append(repository.update_trial(trial, state='cancelled'))
    if len(cancelled_trials) != len(active_trials):
        raise Conflict('部分 HPO Trial 取消失败，请重试')
    row = repository.update_study_state(row, state='cancelled')
    _emit_hpo_audit(
        'training.hpo.study.cancelled', actor,
        f'study_id={row.id} project_id={project_id} cancelled_trials={len(cancelled_trials)}',
    )
    return _study_to_response(row)


def list_trials(actor: ActorContext, project_id: str, study_id: str) -> list[dict[str, object]]:
    """列出 Study 下的 Trial。"""
    _get_visible_study(actor, project_id, study_id)
    rows = _repository().trials(study_id)
    return [_trial_to_response(row) for row in rows]


def _study_record(value: object) -> HpoStudyRecord:
    """把 Study 对象归一为 HpoStudyRecord；缺失时抛 NotFound。"""
    if isinstance(value, HpoStudyRecord):
        return value
    record = _repository().study_by_id(str(value.id))
    if record is None:
        raise NotFound('HPO Study 不存在')
    return record


def _trial_record(value: object) -> HpoTrialRecord:
    """把 Trial 对象归一为 HpoTrialRecord；缺失时抛 NotFound。"""
    if isinstance(value, HpoTrialRecord):
        return value
    record = _repository().trial(str(value.id))
    if record is None:
        raise NotFound('HPO Trial 不存在')
    return record


def hpo_controller_tick_handler(*args, **kwargs) -> dict[str, Any]:
    """worker 任务入口：驱动 HPO 控制器周期 tick。"""
    from . import hpo_controller as controller
    return controller.controller_tick(_process_study_tick)


def _process_study_tick(
    study: object, HpoTrial: type | None = None, HpoSearcherSnapshot: type | None = None,
) -> dict[str, Any]:
    """控制器回调：推进单个 Study 的一个 tick。"""
    from . import hpo_controller as controller
    return controller.process_study_tick(_study_record(study))


def _execute_actions(
    study: object, searcher: BaseSearcher,
    actions: list[CreateTrialAction | StopTrialAction | ShutdownAction],
    space: dict[str, object], rng: _random.Random, HpoTrial: type | None = None,
) -> None:
    """控制器回调：执行搜索器产出的动作序列。"""
    from . import hpo_controller as controller
    controller.execute_actions(_study_record(study), searcher, actions, space, rng)


def _create_trial_job(
    study: object, params: dict[str, Any], trial_no: int, HpoTrial: type | None = None,
) -> HpoTrialRecord | None:
    """控制器回调：按参数创建 Trial 任务记录（不提交）。"""
    from . import hpo_controller as controller
    return controller.create_trial_job(_study_record(study), params, trial_no)


def _create_and_submit_trial_job(
    study: object, params: dict[str, object], trial_no: int, HpoTrial: type | None = None,
) -> HpoTrialRecord | None:
    """控制器回调：创建并提交 Trial 任务记录。"""
    from . import hpo_controller as controller
    return controller.create_and_submit_trial_job(_study_record(study), params, trial_no)


def _submit_trial_job(
    study: object, trial: object, HpoTrial: type | None = None,
) -> None:
    """控制器回调：把 Trial 关联的任务提交进调度器。"""
    from . import hpo_controller as controller
    controller.submit_trial_job(_study_record(study), _trial_record(trial))


def _check_budget_exceeded(study: object, HpoTrial: type | None = None) -> bool:
    """控制器回调：检查 Study 是否已超出 GPU 小时预算。"""
    from . import hpo_controller as controller
    return controller.check_budget_exceeded(_study_record(study))


def _classify_trial_failure(job_state: str) -> str:
    """将 job 状态映射为 trial 失败分类。

    分类标准：
    - user_code: 训练代码错误（failed/error）
    - resource: 资源不足或被抢占（preempted/cancelled/timeout/killed）
    - runner: runner 执行错误（通常在 _submit_trial_job 中设置）
    - budget: 预算超限（在 budget 检查时设置）

    Args:
        job_state: TrainingJob 的终态。

    Returns:
        失败分类字符串。
    """
    return _FAILURE_TYPE_MAP.get(str(job_state), 'runner')


def _get_job_state(job_id: str) -> str | None:
    """查询 TrainingJob 的当前状态。"""
    from . import hpo_controller as controller
    return controller.get_job_state(job_id)


def _get_trial_metric(study: object, trial: object) -> Decimal | None:
    """从 TrackingMetricSample 读取 trial 的 objective metric 最新值。"""
    observation = _get_trial_observation(study, trial)
    return observation[0] if observation is not None else None


def _get_trial_observation(
    study: object,
    trial: object,
) -> tuple[Decimal, int] | None:
    """读取 Trial 目标指标的最新数值和 step。"""
    from . import hpo_controller as controller
    return controller.get_trial_observation(
        _study_record(study), _trial_record(trial),
    )


__all__ = [
    'create_study',
    'list_studies',
    'get_study',
    'start_study',
    'pause_study',
    'cancel_study',
    'list_trials',
    'hpo_controller_tick_handler',
    'HPO_CONTROLLER_TICK_TASK_TYPE',
    'STUDY_STATES',
    'TRIAL_STATES',
]
