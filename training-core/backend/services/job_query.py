"""只读查询服务 + ``training.job.update_state`` plugin_api。

所有 ``api_*`` 可调用对象都在 manifest 中注册为 ``plugin_apis``。
``api_job_update_state`` 通过可信调用上下文（调度器或 runner-*）
强制校验 ``caller_plugin_id``。

统一认证入口：``api_*`` 函数使用 ``@actor_required()`` 装饰器，
自动完成 actor_context → ActorContext 转换和认证检查。
新增 plugin_api 必须使用 ``@actor_required()`` 或 ``@caller_required()``，
否则运行时静态检查将报告缺失。
"""
from __future__ import annotations

import re
import uuid as uuid_mod
import dataclasses
from dataclasses import asdict
from datetime import datetime, timezone as datetime_timezone
from typing import Iterable, List, Optional, Sequence, Tuple

from src.plugin_sdk.data import DataFilter, DataPredicate, DataQuery, DataSort, DataTransaction
from src.plugin_sdk.telemetry import TelemetryFilter, TelemetryTimeRange

from ..dtos import (
    ActorContext,
    BudgetSnapshotDTO,
    DatasetVersionDTO,
    EnvPresetVersionDTO,
    ExperimentDTO,
    ProjectDTO,
    TrainingJobDTO,
    is_runner_caller,
    is_scheduler_caller,
)
from ..exceptions import (
    Conflict,
    CrossPluginAuthzError,
    IDORError,
    InvalidStateTransition,
    NotFound,
    OptimisticLockConflict,
    ValidationError,
)
from ..models import JobState
from ..repositories.job_observability import JobObservabilityRepository
from ..repositories.job_queries import JobQueryRepository
from ..repositories.code_snapshot_reads import CodeSnapshotReadRepository
from ..repositories.datasets import DatasetRepository
from ..repositories.env_presets import EnvPresetRepository
from ..repositories.experiments import ExperimentRepository
from ..repositories.project_secrets import ProjectSecretRepository
from ..repositories.project_access import ProjectAccessRepository
from ..repositories.project_authorization import ProjectAuthorizationRepository
from ..uuid_identifiers import canonical_uuid_text
from .submission import JobSpec, SubmissionService
from ._auth import (
    actor_required,
    caller_required,
    _assert_actor_authorized,
    _is_authorized_service_actor,
    _current_caller_plugin_id,
    effective_service_caller,
    is_scheduler_service_call,
)


def _utcnow() -> datetime:
    """返回当前 UTC 时间。"""
    return datetime.now(datetime_timezone.utc)


def _canonical_uuid_text(value: object) -> str:
    """将值转为规范 UUID 文本（非 UUID 原样返回），委托插件统一实现，避免规则分叉。"""
    return canonical_uuid_text(str(value).strip())


def job_gpu_allocation_summaries(dto, *, data=None) -> list[dict[str, object]]:
    """任务粒度的 GPU 展示元数据（按设备 ID 批量预取，避免 N+1 查询）；调用方必须先完成任务授权。"""
    from src.plugin_sdk.data import DataFilter, DataQuery
    from ..scheduler.repositories import SchedulerDataRepository

    client = _data(data)
    repository = SchedulerDataRepository(client)
    assigned = set(dto.assigned_gpu_alloc_ids)
    gpu_allocations = []
    if assigned or dto.state in {'allocating', 'dispatching', 'running'}:
        selected = [
            allocation
            for allocation in repository.list_job_gpu_allocations(str(dto.id))
            if allocation.id in assigned or allocation.state in {'active', 'reserved'}
        ]
        device_ids = tuple(dict.fromkeys(str(a.gpu_device_id) for a in selected if a.gpu_device_id))
        devices_by_id = {}
        if device_ids:
            try:
                page = client.repository('GpuDevice').list(
                    DataQuery(
                        filters=(DataFilter('id', 'in', device_ids),),
                        page=1,
                        page_size=max(len(device_ids), 1),
                    )
                )
                for row in page.records:
                    devices_by_id[str(row.key.id)] = row.fields
            except Exception:
                devices_by_id = {}
        for allocation in selected:
            fields = devices_by_id.get(str(allocation.gpu_device_id))
            if fields is not None:
                gpu_allocations.append({
                    'vendor': fields.get('vendor'),
                    'model': fields.get('model'),
                    'memory_bytes': fields.get('total_memory_bytes'),
                    'state': allocation.state,
                    'mig_profile': fields.get('mig_profile') or '',
                })
                continue
            device = repository.get_gpu_device(allocation.gpu_device_id)
            if device is None:
                continue
            gpu_allocations.append({
                'vendor': device.vendor, 'model': device.model,
                'memory_bytes': device.total_memory_bytes, 'state': allocation.state,
                'mig_profile': device.mig_profile or '',
            })
    return gpu_allocations


def _data(value=None):
    """返回显式传入的数据网关，缺省取当前插件上下文。"""
    if value is not None:
        return value
    from .. import _get_plugin
    return _get_plugin().ctx.data


def get_project(actor: ActorContext, project_id: str) -> ProjectDTO:
    """按 ID 读取项目（带成员授权校验）。"""
    from .project import get_project_for_user
    return get_project_for_user(actor, project_id)


def get_experiment(actor: ActorContext, experiment_id: str) -> ExperimentDTO:
    """按 ID 读取实验（带授权校验）。"""
    from .experiment import get_experiment as _get
    return _get(actor, experiment_id)



def get_job(actor: ActorContext, job_id: str, *, data=None) -> TrainingJobDTO:
    """按 ID 读取任务；服务调用方直通，普通用户校验项目成员身份。"""
    is_service = _assert_actor_authorized(actor)
    client = _data(data)
    job = JobQueryRepository(client).get(job_id)
    if job is None:
        raise NotFound('训练任务不存在')
    if is_service:
        return job
    if not actor.is_superuser:
        try:
            ProjectAccessRepository(client).require_member(job.project_id, user_id=actor.user_id)
        except PermissionError as exc:
            raise IDORError('不是项目成员') from exc
    return job


def list_jobs(
    actor: ActorContext,
    *,
    project_id: Optional[str] = None,
    experiment_id: Optional[str] = None,
    state: Optional[str] = None,
    node_uuid: Optional[str] = None,
    active: bool = False,
    include_archived: bool = False,
    page: int = 1,
    page_size: int = 50,
    sort_by: str = 'submitted_at',
    descending: bool = True,
    data=None,
) -> Tuple[List[TrainingJobDTO], int]:
    """按项目/实验/状态/节点等过滤条件分页查询任务；普通用户限定在成员项目内。"""
    is_service = _assert_actor_authorized(actor)
    if not isinstance(actor, ActorContext) or (actor.is_anonymous and not is_service):
        raise IDORError('未授权')
    client = _data(data)
    repository = JobQueryRepository(client)
    member_project_ids = ()
    if not (actor.is_superuser or is_service):
        member_project_ids = repository.member_project_ids(actor.user_id)
        if not member_project_ids:
            return [], 0
    if state is not None:
        if state not in JobState.ALL:
            raise ValidationError(f'state 必须是 {sorted(JobState.ALL)} 之一')
    page = max(int(page), 1)
    page_size = max(min(int(page_size), 200), 1)
    # name 可排序：任务名是用户区分同项目多个任务的主要手段。
    if sort_by not in {'entrypoint', 'state', 'submitted_at', 'name'} or type(descending) is not bool:
        raise ValidationError('任务排序参数无效')
    if node_uuid:
        # node_uuid 过滤依赖 JSON 字段，DB 层无法跨后端统一表达。加载阶段封顶 1000 行，
        # 防止历史任务堆积时把节点过滤变成全表扫描；如果调用方需要更深的历史，应当
        # 显式指定 state/project_id 把候选集合先压小。
        _NODE_FILTER_SCAN_CAP = 1000
        candidates = repository.list(
            project_ids=tuple(member_project_ids), project_id=project_id,
            experiment_id=experiment_id, state=state,
            active_terminal_states=tuple(JobState.TERMINAL) if active else (),
            include_archived=include_archived, scan_cap=_NODE_FILTER_SCAN_CAP,
            sort_by=sort_by, descending=descending,
        ).records
        rows_filtered = []
        for row in candidates:
            if node_uuid in row.assigned_node_uuids:
                rows_filtered.append(row)
        total = len(rows_filtered)
        start = (page - 1) * page_size
        rows = rows_filtered[start:start + page_size]
    else:
        result = repository.list(
            project_ids=tuple(member_project_ids), project_id=project_id,
            experiment_id=experiment_id, state=state,
            active_terminal_states=tuple(JobState.TERMINAL) if active else (),
            include_archived=include_archived, page=page, page_size=page_size,
            sort_by=sort_by, descending=descending,
        )
        rows, total = list(result.records), result.total
    return list(rows), total


def job_experiment_names(jobs: Iterable[TrainingJobDTO], *, data=None) -> dict[str, str | None]:
    """按所属项目批量解析任务关联实验名称。

    仅返回与任务同项目且实际存在的实验名称；缺失或跨项目关联返回 None，
    由前端呈现中性占位，不把内部实验 ID 当作显示文案。
    """
    items = tuple(jobs)
    result: dict[str, str | None] = {str(job.id): None for job in items}
    unique_ids: dict[str, None] = {}
    for job in items:
        try:
            identifier = str(uuid_mod.UUID(str(job.experiment_id).strip()))
        except ValueError:
            continue
        unique_ids[identifier] = None
    experiment_ids = tuple(unique_ids)
    if not experiment_ids:
        return result
    repository = ExperimentRepository(_data(data))
    resolved: dict[str, tuple[str, str]] = {}
    for start in range(0, len(experiment_ids), 200):
        for key, record in repository.get_many(experiment_ids[start:start + 200]).items():
            resolved[key] = (_canonical_uuid_text(record.project_id), record.name)
    for job in items:
        entry = resolved.get(_canonical_uuid_text(job.experiment_id))
        if entry is not None and entry[0] == _canonical_uuid_text(job.project_id):
            result[str(job.id)] = entry[1]
    return result


def job_archive_permissions(actor: ActorContext, jobs: Iterable[TrainingJobDTO], *, data=None) -> dict[str, bool]:
    """批量计算任务归档权限（终态、未归档、成员/管理员/提交人）。"""
    _assert_actor_authorized(actor)
    client = _data(data)
    access = ProjectAccessRepository(client)
    authorization = ProjectAuthorizationRepository(client)
    roles: dict[str, tuple[bool, bool]] = {}
    result: dict[str, bool] = {}
    for job in jobs:
        eligible = job.state in JobState.TERMINAL and job.archived_at is None
        if actor.is_superuser:
            result[job.id] = eligible
            continue
        if job.project_id not in roles:
            member = access.is_member(job.project_id, user_id=actor.user_id)
            roles[job.project_id] = (member, member and authorization.is_admin(job.project_id, user_id=actor.user_id))
        member, admin = roles[job.project_id]
        result[job.id] = eligible and member and (admin or job.submitted_by_user_id == actor.user_id)
    return result


def archive_job(actor: ActorContext, job_id: str, *, data=None) -> TrainingJobDTO:
    """软归档一个终态任务，保留详情、指标、产物和审计链。"""
    _assert_actor_authorized(actor)
    client = _data(data)
    repository = JobQueryRepository(client)
    job = repository.get(job_id)
    if job is None:
        raise NotFound('训练任务不存在')
    if not actor.is_superuser:
        try:
            ProjectAccessRepository(client).require_member(job.project_id, user_id=actor.user_id)
        except PermissionError as exc:
            raise IDORError('不是项目成员') from exc
    is_admin = actor.is_superuser or ProjectAuthorizationRepository(client).is_admin(
        job.project_id, user_id=actor.user_id,
    )
    if not (is_admin or job.submitted_by_user_id == actor.user_id):
        raise IDORError('只能归档自己提交的任务或由项目管理员归档')
    if job.state not in JobState.TERMINAL:
        raise Conflict('只能归档已结束的任务')
    if job.archived_at is not None:
        return job
    return repository.archive(job, actor_user_id=actor.user_id, now=_utcnow())


_ALLOWED_TRANSITIONS = {
    JobState.QUEUED: {JobState.ALLOCATING, JobState.PENDING_APPROVAL, JobState.PENDING_APPROVAL_UNAVAILABLE, JobState.BLOCKED_NO_RUNNER, JobState.CANCELLED, JobState.FAILED},
    JobState.ALLOCATING: {JobState.DISPATCHING, JobState.BLOCKED_NO_RUNNER, JobState.QUEUED, JobState.FAILED, JobState.CANCELLED},
    JobState.DISPATCHING: {JobState.RUNNING, JobState.QUEUED, JobState.FAILED, JobState.CANCELLED},
    JobState.RUNNING: {JobState.COMPLETED, JobState.FAILED, JobState.CANCELLED, JobState.PREEMPTED},
    JobState.PENDING_APPROVAL: {JobState.QUEUED, JobState.CANCELLED, JobState.FAILED},
    JobState.PENDING_APPROVAL_UNAVAILABLE: {JobState.QUEUED, JobState.PENDING_APPROVAL, JobState.CANCELLED, JobState.FAILED},
    JobState.BLOCKED_NO_RUNNER: {JobState.QUEUED, JobState.CANCELLED, JobState.FAILED},
}


def _is_valid_transition(current: str, new: str) -> bool:
    """判断状态迁移是否在允许的状态机边内。"""
    if current == new:
        return True
    if current in JobState.TERMINAL:
        return False
    allowed = _ALLOWED_TRANSITIONS.get(current, set())
    return new in allowed


def _runner_timestamp(value: object, field_name: str) -> Optional[datetime]:
    """把 Runner 上报的秒级 Unix 时间戳校验并转为 UTC datetime。"""
    if value in (None, '', 0):
        return None
    if isinstance(value, bool):
        raise ValidationError(f'{field_name} 必须是秒级 Unix 时间戳')
    try:
        timestamp = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f'{field_name} 必须是秒级 Unix 时间戳') from exc
    if str(timestamp) != str(value).strip() and not isinstance(value, int):
        raise ValidationError(f'{field_name} 必须是整数秒级 Unix 时间戳')
    maximum_timestamp = int(_utcnow().timestamp()) + 86400
    if timestamp < 946684800 or timestamp > maximum_timestamp:
        raise ValidationError(f'{field_name} 超出允许范围')
    try:
        return datetime.fromtimestamp(timestamp, tz=datetime_timezone.utc)
    except (OverflowError, OSError, ValueError) as exc:
        raise ValidationError(f'{field_name} 超出允许范围') from exc


def _attempt_lifecycle_changes(
    *,
    new_state: str,
    failure_type: Optional[str] = None,
    failure_reason: Optional[str] = None,
    exit_code: Optional[int] = None,
    started_at: Optional[object] = None,
    finished_at: Optional[object] = None,
    assigned_node_uuids: Optional[Iterable[str]] = None,
    assigned_gpu_alloc_ids: Optional[Iterable[str]] = None,
) -> dict[str, object]:
    """构建随 Job 迁移一并提交的最晚 Attempt 补丁。"""
    changes: dict[str, object] = {}
    if assigned_node_uuids is not None:
        changes['assigned_node_uuids_json'] = list(assigned_node_uuids)
    if assigned_gpu_alloc_ids is not None:
        changes['assigned_gpu_alloc_ids_json'] = list(assigned_gpu_alloc_ids)
    if new_state == JobState.RUNNING:
        if started_at is not None:
            changes['started_at'] = started_at
        changes['state'] = 'running'
    if new_state in JobState.TERMINAL:
        if started_at is not None:
            changes['started_at'] = started_at
        if finished_at is not None:
            changes['finished_at'] = finished_at
        if exit_code is not None:
            changes['exit_code'] = int(exit_code)
        if failure_type is not None:
            changes['failure_type'] = str(failure_type or '')[:40]
        if failure_reason is not None:
            changes['failure_reason'] = str(failure_reason or '')[:4000]
        attempt_state_map = {
            JobState.COMPLETED: 'completed',
            JobState.FAILED: 'failed',
            JobState.CANCELLED: 'cancelled',
            JobState.PREEMPTED: 'preempted',
        }
        mapped = attempt_state_map.get(new_state)
        if mapped:
            changes['state'] = mapped
    return changes


def update_state(
    *,
    caller_plugin_id: str,
    job_id: str,
    new_state: str,
    runner_exec_handle: Optional[str] = None,
    runner_kind: Optional[str] = None,
    container_ids: Optional[Iterable[str]] = None,
    assigned_node_uuids: Optional[Iterable[str]] = None,
    assigned_gpu_alloc_ids: Optional[Iterable[str]] = None,
    version_expected: Optional[int] = None,
    failure_type: Optional[str] = None,
    failure_reason: Optional[str] = None,
    exit_code: Optional[int] = None,
    started_at_ts: object = None,
    finished_at_ts: object = None,
    transaction: DataTransaction | None = None,
) -> TrainingJobDTO:
    """执行任务状态迁移：校验调用方、执行句柄、取消栅栏与状态机后落库。"""
    if not is_scheduler_caller(caller_plugin_id) and not is_runner_caller(caller_plugin_id):
        raise CrossPluginAuthzError(
            caller_plugin_id=caller_plugin_id,
            required='training-scheduler or training-runner-*',
        )
    if new_state not in JobState.ALL:
        raise ValidationError(f'new_state 非法: {new_state}')
    if is_runner_caller(caller_plugin_id) and (
            type(runner_exec_handle) is not str or not runner_exec_handle
            or runner_kind != {'training-runner-docker': 'docker', 'training-runner-venv': 'venv'}[caller_plugin_id]):
        raise ValidationError('Runner 回执必须声明当前执行句柄和类型')

    started_at = _runner_timestamp(started_at_ts, 'started_at_ts')
    finished_at = _runner_timestamp(finished_at_ts, 'finished_at_ts')
    normalized_node_uuids = (
        None if assigned_node_uuids is None
        else [str(node_uuid) for node_uuid in assigned_node_uuids]
    )
    normalized_gpu_alloc_ids = (
        None if assigned_gpu_alloc_ids is None
        else [str(allocation_id) for allocation_id in assigned_gpu_alloc_ids]
    )

    from ..repositories.cancellation_fence import pending_fence, require_cleanup
    cancel_data = _data() if transaction is None else transaction
    if pending_fence(cancel_data, str(job_id)) is not None:
        # No state regression/requeue or premature terminal projection after a
        # cancellation fence. The validated receipt permits only cancellation.
        if new_state != JobState.CANCELLED:
            raise ValidationError("任务正在停止，拒绝迟到的运行状态")
        require_cleanup(cancel_data, str(job_id))
    repository = JobQueryRepository(_data() if transaction is None else transaction)
    job = repository.get(job_id)
    if job is None:
        raise NotFound('训练任务不存在')
    resets_execution = (is_scheduler_caller(caller_plugin_id) and new_state == JobState.QUEUED
        and runner_exec_handle == '' and runner_kind == '')
    binds_execution = (is_scheduler_caller(caller_plugin_id) and new_state == JobState.ALLOCATING
        and not job.runner_exec_handle and bool(runner_exec_handle) and runner_kind in {'docker', 'venv'})
    if not (resets_execution or binds_execution) and runner_exec_handle is not None and runner_exec_handle != (job.runner_exec_handle or ''):
        raise ValidationError('执行回执不属于当前任务执行')
    if not resets_execution and job.runner_kind and runner_kind is not None and runner_kind != job.runner_kind:
        raise ValidationError('执行回执的 Runner 类型不匹配')
    if version_expected is not None and int(version_expected) != job.version:
        raise OptimisticLockConflict(expected=int(version_expected), actual=job.version)
    if not _is_valid_transition(job.state, new_state):
        raise InvalidStateTransition(current=job.state, requested=new_state)
    now = _utcnow()
    changes: dict[str, object] = {'state': new_state, 'state_changed_at': now}
    if runner_exec_handle is not None:
        changes['runner_exec_handle'] = runner_exec_handle
    if runner_kind is not None:
        changes['runner_kind'] = runner_kind
    if normalized_node_uuids is not None:
        changes['assigned_node_uuids_json'] = normalized_node_uuids
    if normalized_gpu_alloc_ids is not None:
        changes['assigned_gpu_alloc_ids_json'] = normalized_gpu_alloc_ids
    transition_started_at = None
    transition_finished_at = None
    if not job.started_at and new_state == JobState.RUNNING:
        transition_started_at = started_at or now
        changes['started_at'] = transition_started_at
    elif not job.started_at and new_state in JobState.TERMINAL and is_runner_caller(caller_plugin_id) and started_at is not None:
        # A fast terminal runner receipt may include the actual start timestamp.
        # Scheduler-side preparation failures must never manufacture a start.
        transition_started_at = started_at
        changes['started_at'] = transition_started_at
    if new_state in JobState.TERMINAL and not job.finished_at:
        transition_finished_at = finished_at or now
        changes['finished_at'] = transition_finished_at
    if new_state in JobState.TERMINAL and exit_code is not None:
        changes['exit_code'] = int(exit_code)
    if new_state in (JobState.FAILED, JobState.PREEMPTED, JobState.CANCELLED):
        if failure_type is not None:
            changes['failure_type'] = str(failure_type or '')[:40]
        if failure_reason is not None:
            changes['failure_reason'] = str(failure_reason or '')[:4000]
    attempt_changes = _attempt_lifecycle_changes(
        new_state=new_state, failure_type=failure_type, failure_reason=failure_reason,
        exit_code=exit_code, started_at=transition_started_at,
        finished_at=transition_finished_at, assigned_node_uuids=normalized_node_uuids,
        assigned_gpu_alloc_ids=normalized_gpu_alloc_ids,
    )
    effective_runner_kind = str(changes.get('runner_kind', job.runner_kind or ''))
    effective_failure_type = str(changes.get('failure_type', job.failure_type or ''))
    effective_failure_reason = str(changes.get('failure_reason', job.failure_reason or ''))
    effective_exit_code = changes.get('exit_code', job.exit_code)
    return repository.transition(
        job, changes=changes, attempt_changes=attempt_changes,
        transaction=transaction,
        event_payload={
            'job_id': job.id, 'project_id': job.project_id, 'old_state': job.state,
            'new_state': new_state, 'runner_kind': effective_runner_kind,
            'failure_type': effective_failure_type, 'failure_reason': effective_failure_reason,
            'exit_code': effective_exit_code, 'caller_plugin_id': caller_plugin_id,
        },
    )


def resolve_dataset_version(actor: ActorContext, version_id: str) -> DatasetVersionDTO:
    """解析数据集版本（带授权校验）。"""
    from .dataset import resolve_version
    return resolve_version(actor, version_id)


def resolve_env_version(actor: ActorContext, version_id: str) -> EnvPresetVersionDTO:
    """解析环境预置版本（面向 Runner 的授权校验）。"""
    from .envpreset import resolve_version_for_runner
    return resolve_version_for_runner(actor, version_id)


def budget_snapshot(actor: ActorContext, project_id: str, *, data=None) -> BudgetSnapshotDTO:
    """获取项目预算快照，使用统一的 _assert_actor_authorized 认证模式。"""
    is_service = _assert_actor_authorized(actor)
    client = _data(data)
    snapshot = JobQueryRepository(client).budget_snapshot(project_id)
    if snapshot is None:
        raise NotFound('项目不存在')
    if not is_service and not actor.is_superuser:
        try:
            ProjectAccessRepository(client).require_member(project_id, user_id=actor.user_id)
        except PermissionError as exc:
            raise IDORError('不是项目成员') from exc
    return snapshot


@actor_required()
def api_project_get(actor, project_id):
    """plugin_api：按 ID 获取项目详情。"""
    return _to_plain(get_project(actor, project_id))


@actor_required()
def api_project_access(actor, project_id):
    """返回调用者的归一化角色，不暴露成员行。"""
    project = get_project(actor, project_id)
    if actor.is_superuser:
        role = 'admin'
    elif int(project.owner_user_id) == int(actor.user_id):
        role = 'owner'
    else:
        membership = _data().repository('ProjectMember').list(DataQuery(
            filters=(
                DataFilter('project_id', 'eq', project.id),
                DataFilter('user_id', 'eq', actor.user_id),
            ), page_size=1, select=('role',),
        ))
        if not membership.records:
            raise IDORError('不是项目成员')
        member_role = str(membership.records[0].fields['role'])
        role = 'admin' if member_role in {'admin', 'owner'} else 'member'
    return {'project_id': str(project.id), 'role': role}


@actor_required()
def api_project_list(actor, *, include_role=False):
    """列出调用者是成员的项目；include_role 时附带角色。"""
    if type(include_role) is not bool:
        raise ValidationError('include_role 必须是布尔值')
    repository = JobQueryRepository(_data())
    if include_role:
        if actor.is_anonymous or actor.is_service_actor:
            raise IDORError('未授权')
        from ..invocation_scope import require_project_scope
        projects_and_roles = repository.projects_with_roles_for_user(
            user_id=actor.user_id, is_superuser=actor.is_superuser,
        )
        result = []
        for project, role in projects_and_roles:
            # Preserve the same delegation check as training.project.access.
            require_project_scope(project.id)
            result.append({'id': project.id, 'name': project.name, 'archived': project.archived, 'role': role})
        return result
    projects = repository.projects_for_user(
        user_id=actor.user_id, is_superuser=actor.is_superuser,
    )
    return [_to_plain(project) for project in projects]


@actor_required()
def api_experiment_get(actor, experiment_id):
    """plugin_api：按 ID 获取实验详情。"""
    return _to_plain(get_experiment(actor, experiment_id))


@actor_required(allow_observer=False)
def api_dataset_list(actor, project_id, page, page_size):
    from .dataset import list_dataset_summary_page

    rows, total = list_dataset_summary_page(actor, project_id, page=page, page_size=page_size)
    return {
        "datasets": [{
            "id": str(row.id), "project_id": str(row.project_id), "name": row.name,
            "archived": row.archived, "version_count": row.version_count,
            "latest_version_id": str(row.latest_version_id) if row.latest_version_id else None,
            "latest_version": row.latest_version, "referenced_job_count": row.referenced_job_count,
        } for row in rows],
        "total": total, "page": page, "page_size": page_size,
    }


@actor_required(allow_observer=False)
def api_dataset_versions(actor, project_id, dataset_id, page, page_size):
    from .dataset import list_dataset_version_page

    result = list_dataset_version_page(
        actor, dataset_id, expected_project_id=project_id, page=page, page_size=page_size,
    )
    return {
        "versions": [{
            "id": str(row.id), "dataset_id": str(row.dataset_id), "project_id": str(row.project_id),
            "version": row.version, "file_count": row.file_count, "sample_count": row.sample_count,
            "total_size_bytes": row.total_size_bytes,
        } for row in result.records],
        "total": result.total, "page": page, "page_size": page_size,
    }


@actor_required()
def api_experiment_list(actor, project_id):
    """列出调用者可见项目中的实验。"""
    from .experiment import list_experiments
    experiments = list_experiments(actor, project_id)
    return [_to_plain(e) for e in experiments.records]


@actor_required(allow_observer=False)
def api_queue_metadata(actor, job_states):
    from .queue_metadata import queue_metadata

    return queue_metadata(_data(), actor, job_states)


@actor_required(allow_observer=False)
def api_queue_projects(actor, job_ids):
    if not is_scheduler_service_call(actor) or not 1 <= len(job_ids) <= 100:
        raise IDORError("需要调度服务身份及有效任务范围")
    rows = JobQueryRepository(_data()).selected_jobs(job_ids, ("project_id",))
    return {_canonical_uuid_text(row.key.id): str(row.fields["project_id"]) for row in rows}


@actor_required()
def api_job_get(actor, job_id, *, include_dataset_refs=True, require_ready_archives=False):
    """plugin_api：获取任务详情；按调用方形态投影名称、引用与调度器字段。"""
    if type(include_dataset_refs) is not bool or type(require_ready_archives) is not bool:
        raise ValidationError('include_dataset_refs 和 require_ready_archives 必须是布尔值')
    if require_ready_archives and not is_scheduler_service_call(actor):
        raise IDORError('仅调度服务可请求归档准备')
    try:
        dto = get_job(actor, job_id)
    except NotFound:
        if is_scheduler_service_call(actor):
            return None
        raise
    payload = _to_plain(dto)
    from ..repositories.cancellation_fence import pending_fence
    cancel_fence = pending_fence(_data(), str(dto.id)) if dto.runner_kind == "venv" and dto.state not in JobState.TERMINAL else None
    payload["cancel_requested"] = cancel_fence is not None
    if cancel_fence:
        payload.update(cancel_attempt_id=cancel_fence["exec_handle"],
                       cancel_attempt_generation=cancel_fence["queue_entry_version"],
                       cancel_node_uuid=cancel_fence["node_uuid"])
    if not actor.is_service_actor:
        # 队列等管理读模型已经通过 training.job.get 读取任务本身；把同一权限
        # 边界内的项目/实验名称一并投影，避免调度器跨插件逐条补读并触发额外
        # 的权限声明。不会返回成员、Secret 明文或其他项目元数据。
        project = get_project(actor, dto.project_id)
        payload['project_name'] = project.name
        if dto.experiment_id:
            experiment = get_experiment(actor, dto.experiment_id)
            payload['experiment_name'] = experiment.name
        reference_labels = _job_reference_labels(dto, include_dataset_metadata=False)
        reference_labels.pop('dataset_version_refs', None)
        payload.update(reference_labels)
        from .execution_phase import execution_phase_projection
        phase = execution_phase_projection(dto, data=_data())
        payload.update(phase)
        from .lifecycle_timestamps import lifecycle_timestamps
        payload['lifecycle_timestamps'] = lifecycle_timestamps(dto, data=_data(), phase=phase['execution_phase'])
    if is_scheduler_service_call(actor):
        from .dataset import build_runner_dataset_refs
        from ..repositories.project_management import ProjectManagementRepository

        project_repository = ProjectManagementRepository(_data())
        project = project_repository.project(dto.project_id)
        if project is None:
            raise NotFound('项目不存在')
        payload['default_resource_pool_slug'] = project.default_resource_pool_slug
        payload['default_resource_pool_slugs'] = list(project.resource_pool_slugs)
        pool = project_repository.user_pool(project.budget_source_user_id)
        payload['compute_pool_limits'] = None if pool is None else {
            'cpu_cores_limit': pool.cpu_cores_limit,
            'storage_gib_limit': str(pool.storage_gb_limit) if pool.storage_gb_limit is not None else None,
            'memory_gib_limit': str(pool.memory_gb_limit) if pool.memory_gb_limit is not None else None,
            'cpu_model': pool.cpu_model,
        }
        from .dataset_command import bind_dataset_command, has_dataset_reference
        if include_dataset_refs and has_dataset_reference(dto.entrypoint, dto.args):
            from ..repositories.dataset_version_reads import DatasetVersionReadRepository
            selected = (
                DatasetVersionReadRepository(_data()).require_for_project(
                    dto.project_id, list(dto.dataset_version_ids),
                ) if dto.dataset_version_ids else ()
            )
            # Scheduler-facing display/read consumers still see the saved
            # literal command; only the dispatch adapter picks bound fields.
            payload['runner_entrypoint'], bound_args = bind_dataset_command(dto.entrypoint, dto.args, selected)
            payload['runner_args'] = list(bound_args)
        if include_dataset_refs:
            if require_ready_archives:
                from .dataset_runner_archive import DatasetArchivePending, build_ready_refs
                try:
                    payload['dataset_version_refs'] = build_ready_refs(
                        actor, dto.dataset_version_ids, project_id=dto.project_id,
                    )
                except DatasetArchivePending:
                    payload['dataset_archive_pending'] = True
                    payload['dataset_version_refs'] = []
            else:
                payload['dataset_version_refs'] = build_runner_dataset_refs(
                    actor, dto.dataset_version_ids, project_id=dto.project_id,
                )
        payload['code_repo_ref'] = {}
        payload['code_snapshot_pending'] = False
        if dto.code_snapshot_id:
            snapshot = CodeSnapshotReadRepository(_data()).get_ready_for_project(dto.project_id, dto.code_snapshot_id)
            if snapshot is None:
                # 镜像仍在物化时不得判任务失败：提交页允许「选分支+提交」后
                # 自动建镜像，镜像准备与派发是两条并行链路。这里显式告知
                # 调度器本轮跳过，待镜像就绪事件到达后重试。
                pending = CodeSnapshotReadRepository(_data()).is_pending_for_project(
                    dto.project_id, dto.code_snapshot_id,
                )
                if pending:
                    payload['code_snapshot_pending'] = True
                else:
                    raise NotFound('可用代码镜像不存在')
            else:
                payload['code_repo_ref'] = {'snapshot_id': snapshot.id}
    return payload


_DIAGNOSIS_SEVERITY_RANK = {'error': 3, 'warning': 2, 'info': 1}


def job_waiting_reasons(items: Iterable[TrainingJobDTO], *, data=None) -> dict[str, str]:
    """批量解析排队任务的等待原因（容量类）。"""
    reasons = {}
    waiting = tuple(str(job.id) for job in items if job.state == JobState.QUEUED)
    for start in range(0, len(waiting), 20):
        ids = waiting[start:start + 20]
        page = _data(data).repository("QueueEntry").list(DataQuery(
            filters=(DataFilter("state", "eq", "waiting"),),
            predicate=DataPredicate.any_of(*(DataFilter("job_id", "eq", key) for key in ids)),
            page_size=len(ids),
        ))
        for row in page.records:
            job_id = str(row.fields["job_id"])
            reason = str(row.fields.get("last_error") or "")
            if job_id in ids and reason.startswith("capacity:"):
                reasons[job_id] = reason.removeprefix("capacity:")
    return reasons


def job_diagnosis_summaries(jobs: Iterable[TrainingJobDTO], *, data=None) -> dict[str, dict[str, object]]:
    """批量汇总任务的诊断计数、最高严重级与等待原因。"""
    items = tuple(jobs)
    summaries = {str(job.id): {
        'diagnosis_available': False, 'diagnosis_count': 0, 'diagnosis_severity': None,
    } for job in items}
    for job_id, reason in job_waiting_reasons(items, data=data).items():
        summaries[job_id]["waiting_reason"] = reason
    terminal = {str(job.id): job for job in items if job.state in JobState.TERMINAL}
    if not terminal:
        return summaries
    repository = JobObservabilityRepository(_data(data))
    ids = tuple(terminal)
    for start in range(0, len(ids), 100):
        for record in repository.diagnosis_counts(ids[start:start + 100]):
            job = terminal.get(record.job_id)
            if job is None or record.project_id != str(job.project_id):
                continue
            summary = summaries[record.job_id]
            summary['diagnosis_count'] = int(summary['diagnosis_count']) + record.count
            summary['diagnosis_available'] = summary['diagnosis_count'] > 0
            previous = str(summary['diagnosis_severity'] or '')
            if _DIAGNOSIS_SEVERITY_RANK.get(record.severity, 0) > _DIAGNOSIS_SEVERITY_RANK.get(previous, 0):
                summary['diagnosis_severity'] = record.severity
    return summaries


_SHORT_HASH_RE = re.compile(r'^[0-9a-f]{12}$')


def _format_dataset_version_label(
    dataset_name: str,
    version_name: str,
    *,
    tags: Sequence[str] = (),
    branch_name: str = '',
) -> tuple[str, bool]:
    """生成面向用户的可读数据集版本标签，区分语义版本号与 12 位内容哈希快照。"""
    normalized_version = str(version_name or '').strip()
    is_content_hash = bool(_SHORT_HASH_RE.fullmatch(normalized_version))
    if tags:
        return f'{dataset_name}:{tags[0]}', is_content_hash
    if is_content_hash:
        if branch_name:
            return f'{dataset_name} ({branch_name} · #{normalized_version[:8]})', True
        return f'{dataset_name} · #{normalized_version}', True
    if normalized_version:
        return f'{dataset_name}:{normalized_version}', False
    return dataset_name, False


def _job_reference_labels(
    dto: TrainingJobDTO,
    *,
    include_dataset_metadata: bool = True,
) -> dict[str, object]:
    """为任务详情投影项目内的只读引用标签，不把内部 ID 当作用户文案。

    任务提交时保存的是不可变版本/Secret 引用。详情页仍需要展示可辨识的
    名称，但不能让前端为了拼标签而跨插件补读，也不能把 Secret 明文或宿主
    Secret 引用返回给浏览器。因此所有解析都限定在任务自己的 project_id，
    且解析失败时返回空标签，由前端给出本地化的中性占位。
    """
    client = _data()
    project_id = _canonical_uuid_text(dto.project_id)
    result: dict[str, object] = {
        'env_preset_version_label': None,
        'env_preset_id': None,
        'dataset_version_labels': [],
        'dataset_version_refs': [],
        'secret_ref_labels': [],
    }

    try:
        env_version = EnvPresetRepository(client).get_version(dto.env_preset_version_id)
        if env_version is not None and _canonical_uuid_text(env_version.project_id) == project_id:
            preset = EnvPresetRepository(client).get_preset(env_version.preset_id)
            if preset is not None and _canonical_uuid_text(preset.project_id) == project_id:
                result['env_preset_version_label'] = f'{preset.name} v{env_version.version}'
                result['env_preset_id'] = str(preset.id)
    except (TypeError, ValueError, KeyError, NotFound):
        pass

    dataset_labels: list[str | None] = []
    dataset_refs: list[dict[str, object]] = []
    dataset_repository = DatasetRepository(client)
    # 批量预取 DatasetVersion / Dataset / DatasetTag / DatasetBranch，消除循环 N+1 查询
    versions_by_id: dict[str, object] = {}
    datasets_by_id: dict[str, object] = {}
    tags_by_version: dict[str, list[str]] = {}
    branches_by_id: dict[str, object] = {}
    if dto.dataset_version_ids:
        unique_vids = tuple(dict.fromkeys(str(v) for v in dto.dataset_version_ids if v))
        try:
            ver_rows = dataset_repository.top(
                'DatasetVersion',
                (DataFilter('id', 'in', unique_vids), DataFilter('project_id', 'eq', project_id)),
                limit=max(len(unique_vids), 1),
            )
            for item in ver_rows:
                versions_by_id[str(item.id)] = item
            ds_ids = tuple(dict.fromkeys(str(item.dataset_id) for item in ver_rows if item.dataset_id))
            if ds_ids:
                for ds in dataset_repository.top(
                    'Dataset',
                    (DataFilter('id', 'in', ds_ids), DataFilter('project_id', 'eq', project_id)),
                    limit=max(len(ds_ids), 1),
                ):
                    datasets_by_id[str(ds.id)] = ds
            if include_dataset_metadata and versions_by_id:
                for tag in dataset_repository.top(
                    'DatasetTag',
                    (DataFilter('version_id', 'in', tuple(versions_by_id.keys())),),
                    ordering=(DataSort('created_at', 'desc'), DataSort('name')),
                    limit=max(len(versions_by_id) * 10, 10),
                ):
                    vid = str(tag.version_id)
                    name = str(tag.name or '').strip()
                    if name and len(tags_by_version.setdefault(vid, [])) < 10:
                        tags_by_version[vid].append(name)
                branch_ids = tuple(dict.fromkeys(str(item.branch_id) for item in ver_rows if item.branch_id))
                if branch_ids:
                    for br in dataset_repository.top(
                        'DatasetBranch',
                        (DataFilter('id', 'in', branch_ids),),
                        limit=max(len(branch_ids), 1),
                    ):
                        branches_by_id[str(br.id)] = br
        except (TypeError, ValueError, KeyError, NotFound):
            pass

    for version_id in dto.dataset_version_ids:
        label: str | None = None
        ref: dict[str, object] = {
            'version_id': str(version_id),
            'dataset_id': None,
            'dataset_name': None,
            'version': None,
            'label': None,
            'tags': [],
            'branch_name': None,
            'is_content_hash': False,
            'archived': False,
        }
        try:
            version = versions_by_id.get(str(version_id)) or dataset_repository.get('DatasetVersion', version_id)
            if version is not None and _canonical_uuid_text(version.project_id) == project_id:
                dataset = datasets_by_id.get(str(version.dataset_id)) or dataset_repository.get('Dataset', version.dataset_id)
                if dataset is not None and _canonical_uuid_text(dataset.project_id) == project_id:
                    tag_names: list[str] = []
                    branch_name = ''
                    if include_dataset_metadata:
                        tag_names = list(tags_by_version.get(str(version.id), ()))
                        if version.branch_id:
                            branch = branches_by_id.get(str(version.branch_id)) or dataset_repository.get('DatasetBranch', version.branch_id)
                            if branch is not None and _canonical_uuid_text(branch.dataset_id) == _canonical_uuid_text(dataset.id):
                                branch_name = str(branch.name or '').strip()
                    label, is_content_hash = _format_dataset_version_label(
                        dataset.name,
                        version.version_name,
                        tags=tag_names,
                        branch_name=branch_name,
                    )
                    ref = {
                        'version_id': str(version.id),
                        'dataset_id': str(dataset.id),
                        'dataset_name': dataset.name,
                        'version': version.version_name,
                        'label': label,
                        'tags': tag_names,
                        'branch_name': branch_name or None,
                        'is_content_hash': is_content_hash,
                        'archived': bool(dataset.archived),
                    }
        except (TypeError, ValueError, KeyError, NotFound):
            label = None
        dataset_labels.append(label)
        dataset_refs.append(ref)
    result['dataset_version_labels'] = dataset_labels
    result['dataset_version_refs'] = dataset_refs

    secret_labels: list[str | None] = []
    secret_repository = ProjectSecretRepository(client)
    secrets_by_id: dict[str, object] = {}
    secrets_by_name: dict[str, object] = {}
    if dto.secret_refs:
        try:
            for item in secret_repository.list_for_project(project_id):
                if getattr(item, 'revoked_at', None):
                    continue
                secrets_by_id[str(item.id)] = item
                secrets_by_name[str(item.name)] = item
        except Exception:
            pass
    for secret_ref in dto.secret_refs:
        label: str | None = None
        try:
            secret = secrets_by_id.get(str(secret_ref)) or secrets_by_name.get(str(secret_ref))
            if secret is None:
                secret = (
                    secret_repository.get_for_project(project_id, secret_ref)
                    if _is_uuid_reference(secret_ref)
                    else secret_repository.get_by_name(project_id, secret_ref)
                )
            if secret is None and _is_uuid_reference(secret_ref):
                secret = secret_repository.get_by_name(project_id, secret_ref)
            if secret is not None and _canonical_uuid_text(secret.project_id) == project_id and not secret.revoked_at:
                label = secret.name
        except (TypeError, ValueError, KeyError, NotFound):
            label = None
        secret_labels.append(label)
    result['secret_ref_labels'] = secret_labels
    return result


def _is_uuid_reference(value: object) -> bool:
    """判断字符串是否为 UUID 形态。"""
    try:
        uuid_mod.UUID(str(value).strip())
    except (TypeError, ValueError, AttributeError):
        return False
    return True


@actor_required()
def api_job_list(actor, filters=None):
    """plugin_api：按过滤条件列出任务。"""
    filters = filters or {}
    items, _total = list_jobs(
        actor,
        project_id=filters.get('project_id'),
        experiment_id=filters.get('experiment_id'),
        state=filters.get('state'),
        node_uuid=filters.get('node_uuid'),
        active=bool(filters.get('active', False)),
        page=int(filters.get('page', 1)),
        page_size=int(filters.get('pageSize', 50)),
    )
    return [_to_plain(item) for item in items]


@caller_required('training-scheduler', 'training-runner-docker', 'training-runner-venv')
def api_job_update_state(
    job_id,
    new_state,
    actor_context=None,
    runner_exec_handle=None,
    runner_kind=None,
    container_ids=None,
    assigned_node_uuids=None,
    assigned_gpu_alloc_ids=None,
    version_expected=None,
    failure_type=None,
    failure_reason=None,
    exit_code=None,
    started_at_ts=None,
    finished_at_ts=None,
    transaction=None,
):
    """plugin_api：调度器/Runner 提交任务状态迁移。"""
    caller = effective_service_caller(actor_context)
    result = update_state(
        caller_plugin_id=caller,
        job_id=job_id,
        new_state=new_state,
        runner_exec_handle=runner_exec_handle,
        runner_kind=runner_kind,
        container_ids=container_ids,
        assigned_node_uuids=assigned_node_uuids,
        assigned_gpu_alloc_ids=assigned_gpu_alloc_ids,
        version_expected=version_expected,
        failure_type=failure_type,
        failure_reason=failure_reason,
        exit_code=exit_code,
        started_at_ts=started_at_ts,
        finished_at_ts=finished_at_ts,
        transaction=transaction,
    )
    return _to_plain(result)


@actor_required()
def api_dataset_resolve(actor, dataset_version_id):
    """plugin_api：解析数据集版本。"""
    return _to_plain(resolve_dataset_version(actor, dataset_version_id))


@actor_required()
def api_env_resolve(actor, env_preset_version_id):
    """plugin_api：解析环境预置版本。"""
    return _to_plain(resolve_env_version(actor, env_preset_version_id))


@actor_required()
def api_budget_snapshot(actor, project_id):
    """plugin_api：获取项目预算快照。"""
    return _to_plain(budget_snapshot(actor, project_id))


@caller_required('training-runner-docker', 'training-runner-venv')
def api_resolve_job_secrets_for_runner(job_id):
    """plugin_api：Runner 解析任务 Secret 引用（仅 runner-* 调用方）。"""
    from .secrets import resolve_job_secrets_for_runner

    return resolve_job_secrets_for_runner(
        str(job_id),
        caller_plugin_id=_current_caller_plugin_id(),
    )


@actor_required(allow_anonymous=True)
def api_filter_visible_jobs(actor, job_ids):
    """Return subset of job_ids visible to the actor (project membership check).

    安全语义：
    - actor 为 service-actor 时，沿用 plugin_api 的可信调用上下文校验；
    - 普通用户：仅返回当前 actor 是项目成员的 job_id；
    - 不存在的 job_id 一律视为不可见，避免 IDOR 探测；
    - id 比较先归一化为 str，避免 UUID(DB) vs str(input) 的字典键不命中。
    - 匿名用户返回空列表（allow_anonymous=True）。
    """
    if not job_ids:
        return []
    # 输入归一化为 str，防止上游传 UUID 对象与下游比较时 hash 不一致。
    requested = [str(j) for j in job_ids if j is not None]
    if not requested:
        return []
    if len(requested) > 5000:
        raise ValidationError('job_ids 最多允许 5000 项')
    repository = JobQueryRepository(_data())
    existing = repository.selected_jobs(tuple(requested), ("project_id",))
    existing_ids = {_canonical_uuid_text(row.key.id) for row in existing}
    if actor.is_superuser or _is_authorized_service_actor(actor):
        return [j for j in requested if _canonical_uuid_text(j) in existing_ids]
    if actor.is_anonymous:
        return []
    job_project_map = {
        _canonical_uuid_text(row.key.id): _canonical_uuid_text(row.fields["project_id"])
        for row in existing
    }
    if not job_project_map:
        return []
    member_project_ids = {
        _canonical_uuid_text(project_id)
        for project_id in repository.member_project_ids(actor.user_id)
    }
    visible = []
    for jid in requested:
        pid = job_project_map.get(_canonical_uuid_text(jid))
        if pid is not None and pid in member_project_ids:
            visible.append(jid)
    return visible


def gpu_series(
    actor: ActorContext,
    job_id: str,
    start_ts: Optional[int] = None,
    end_ts: Optional[int] = None,
    interval: str = '1m',
    data=None,
) -> list[dict]:
    """查询训练任务 GPU 使用时序数据。

    与任务详情共享真实开始/结束时间窗口与 assigned_gpu_alloc_ids 范围。
    优先读取任务进程 GPU 采样；仅缺失时使用已分配设备总量，并标记 precision。

    Args:
        actor: 调用方身份（项目成员校验）
        job_id: 训练任务 ID
        start_ts: 起始时间（毫秒时间戳），默认为任务 started_at
        end_ts: 结束时间（毫秒时间戳），默认为 now
        interval: 聚合间隔（TDengine interval 语法，如 '1m', '5m', '1h'）
    """
    # Share the same exact allocation, actor and actual-run time-window checks
    # as the job detail resource endpoint. The legacy list is grouped by time.
    from .resource_series import resource_series as scoped_series

    scoped = scoped_series(actor, job_id, start_ts, end_ts, interval, data=data)
    points = scoped['accelerator_series']
    buckets: dict[int, list[dict]] = {}
    for point in points:
        buckets.setdefault(point['ts'], []).append(point)
    fields = ('gpu_util', 'memory_used', 'memory_total', 'memory_usage', 'temperature', 'power_usage')
    return [
        {'timestamp': _ms_to_datetime(ts), 'ts': ts,
         **{field: _average_field(buckets[ts], field) for field in fields},
         'precision': scoped['precision']['accelerator']}
        for ts in sorted(buckets)
    ]


def _coerce_to_ms(value) -> int:
    """把多种时间表达统一为毫秒时间戳。

    接受：
    - int/float（秒级 < 1e12，毫秒级 >= 1e12）
    - 数字字符串（同上）
    - ISO 8601 字符串（含/不含时区）
    """
    from datetime import datetime
    from src.plugin_sdk.time import ensure_aware_datetime
    if isinstance(value, (int, float)):
        v = int(value)
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValidationError('时间戳不能为空字符串')
        # 数字字符串
        try:
            v = int(float(s))
        except ValueError:
            iso = s.replace('Z', '+00:00') if s.endswith('Z') else s
            try:
                dt = datetime.fromisoformat(iso)
            except ValueError as exc:
                raise ValidationError(f'非法时间格式: {value!r}') from exc
            if dt.tzinfo is None:
                dt = ensure_aware_datetime(dt)
            return int(dt.timestamp() * 1000)
    else:
        raise ValidationError(f'非法时间类型: {type(value).__name__}')
    # 秒级阈值：>= 1e12 视为毫秒，否则按秒补齐为毫秒
    if v < 0:
        raise ValidationError('时间戳必须为非负整数')
    return v if v >= 1_000_000_000_000 else v * 1000


def _query_gpu_series_from_tdengine(
    node_uuids: list[str],
    start_ts: int,
    end_ts: int,
    interval: str,
    *,
    actor: ActorContext | None = None,
) -> list[dict]:
    """通过受控 telemetry port 查询 GPU 时序数据。

    安全约束：start_ts/end_ts 必须为 int，interval 必须匹配 ^\\d+[smhd]$。
    telemetry port 负责 supertable allowlist、scope 和 SQL 值转义。
    """
    # 纵深防御：强制类型断言，防止未校验的输入拼入 SQL
    if not isinstance(start_ts, int) or not isinstance(end_ts, int):
        raise ValidationError('start_ts/end_ts 必须为整数时间戳')
    import re as _re
    if not _re.match(r'^\d+[smhd]$', interval):
        raise ValidationError(f'interval 格式非法: {interval}')

    safe_uuids = []
    for uid in node_uuids:
        try:
            safe_uuids.append(str(uuid_mod.UUID(str(uid))))
        except (TypeError, ValueError):
            continue
    if not safe_uuids:
        return []

    try:
        from .. import _require_plugin
        rows = _require_plugin().host_query_telemetry(
            {
                'user_id': int(actor.user_id or 0),
                'is_superuser': bool(actor.is_superuser),
                'service_caller_plugin_id': 'training-core',
            },
            'st_node_accelerator',
            filters=(TelemetryFilter('node_uuid', 'in', tuple(safe_uuids)),),
            time_range=TelemetryTimeRange(
                start_ts=start_ts // 1000,
                end_ts=max(start_ts // 1000, (end_ts + 999) // 1000),
            ),
        )
    except Exception:
        return []

    interval_ms = _interval_to_ms(interval)
    buckets: dict[int, list[dict]] = {}
    for row in rows:
        item = _telemetry_row_to_dict(row)
        ts = _coerce_row_ts_to_ms(item.get('ts'))
        if ts < start_ts or ts > end_ts:
            continue
        bucket = start_ts + ((ts - start_ts) // interval_ms) * interval_ms
        buckets.setdefault(bucket, []).append(item)
    result = []
    for bucket_ts in sorted(buckets):
        items = buckets[bucket_ts]
        result.append({
            'timestamp': _ms_to_datetime(bucket_ts),
            'ts': bucket_ts,
            'gpu_util': _average_field(items, 'usage'),
            'memory_used': _average_field(items, 'memory_used'),
            'memory_total': _average_field(items, 'memory_total'),
            'memory_usage': _average_field(items, 'memory_usage'),
            'temperature': _average_field(items, 'temperature'),
            'power_usage': _average_field(items, 'power'),
        })
    return result


def _interval_to_ms(interval: str) -> int:
    """把聚合间隔（如 '5m'）换算为毫秒。"""
    unit = interval[-1]
    value = int(interval[:-1])
    multipliers = {'s': 1000, 'm': 60_000, 'h': 3_600_000, 'd': 86_400_000}
    return value * multipliers[unit]


def _telemetry_row_to_dict(row) -> dict:
    """把遥测行（dict 或对象）展平为 ts+tags+values 字典。"""
    if isinstance(row, dict):
        return dict(row)
    data = {'ts': row.ts}
    data.update(dict(row.tags or ()))
    data.update(dict(row.values or ()))
    return data


def _coerce_row_ts_to_ms(value) -> int:
    """把遥测行的时间值归一为毫秒时间戳。"""
    if isinstance(value, (int, float)):
        raw = int(value)
    elif isinstance(value, str) and value.strip():
        try:
            raw = int(float(value))
        except ValueError:
            return _coerce_to_ms(value)
    else:
        return 0
    return raw if raw >= 1_000_000_000_000 else raw * 1000


def _average_field(rows: list[dict], field: str):
    """对一组行的某字段取平均；无有效值返回 None。"""
    values = []
    for row in rows:
        try:
            raw = row.get(field)
            if raw is None:
                continue
            values.append(float(raw))
        except (TypeError, ValueError):
            continue
    if not values:
        return None
    return sum(values) / len(values)


def _ms_to_datetime(ms: int) -> str:
    """把毫秒时间戳转为 ISO 8601 文本；无效返回空串。"""
    if not ms:
        return ''
    try:
        return datetime.fromtimestamp(
            int(ms) / 1000, tz=datetime_timezone.utc
        ).isoformat()
    except Exception:
        return ''


@actor_required()
def api_gpu_series(actor, job_id, start_ts=None, end_ts=None, interval='1m'):
    """plugin_api：查询任务 GPU 使用时序数据。"""
    return gpu_series(actor, job_id, start_ts=start_ts, end_ts=end_ts, interval=interval)


def job_metrics(
    actor: ActorContext,
    job_id: str,
    metric_name: Optional[str] = None,
    last_n: Optional[int] = None,
    data=None,
) -> list[dict]:
    """查询训练任务的指标数据（loss、accuracy 等）。

    从 TrainingJobMetric 表读取，按 recorded_at 排序。支持按 metric_name
    过滤和 last_n 限制返回条数。

    Args:
        actor: 调用方身份（项目成员校验）
        job_id: 训练任务 ID
        metric_name: 指标名称过滤（可选）
        last_n: 返回最近 N 条记录（可选）
    """
    is_service = _assert_actor_authorized(actor)
    client = _data(data)
    repository = JobQueryRepository(client)
    job = repository.get(job_id)
    if job is None:
        raise NotFound('训练任务不存在')
    if not is_service and not actor.is_superuser:
        try:
            ProjectAccessRepository(client).require_member(job.project_id, user_id=actor.user_id)
        except PermissionError as exc:
            raise IDORError('不是项目成员') from exc
    bounded = int(last_n) if last_n and int(last_n) > 0 else None
    rows = list(repository.metrics(job_id, name=metric_name, last_n=bounded))
    # Historical tasks may have actual framework console records predating
    # automatic metric ingestion. A read-only bounded fallback surfaces them
    # immediately without inventing timestamps or mutating settled jobs.
    if (not rows and job.runner_exec_handle and job.state in {"completed", "failed", "cancelled", "preempted"}
            and data is None):
        from .. import _get_plugin
        from .workers_live_v3 import log_ingest_service_v3
        plugin = _get_plugin()
        if plugin is not None:
            observed = log_ingest_service_v3(plugin).preview_framework_metrics(
                actor, job_id, exec_handle_id=job.runner_exec_handle,
            )
            seen = set()
            for metric in observed:
                if metric_name and metric.name != metric_name:
                    continue
                identity = (metric.step, metric.name, metric.value)
                if identity in seen:
                    continue
                seen.add(identity)
                rows.append({"step": metric.step, "name": metric.name,
                             "value": str(metric.value), "recorded_at": None})
    return rows[-int(last_n):] if last_n and int(last_n) > 0 else rows


@actor_required()
def api_job_metrics(actor, job_id, metric_name=None, last_n=None):
    """plugin_api 入口：查询训练任务指标序列。"""
    return job_metrics(actor, str(job_id), metric_name=metric_name, last_n=last_n)


@actor_required(allow_observer=False)
def api_job_submit(
    actor,
    *,
    project_id,
    workspace_id=None,
    experiment_id=None,
    name='',
    config=None,
    estimated_gpu_hours=None,
    priority=0,
    tags=None,
    submitted_via='agent',
    submitted_by_user_id=None,
):
    """通过 plugin_api 提交训练任务（training-agent-optimizer 使用）。

    把 agent-optimizer 的简化字段映射到 SubmissionService.JobSpec。
    """
    from ..models import SubmittedVia
    from ..serializers import parse_optional_uuid, parse_retry_policy
    from ..exceptions import ValidationError

    if not experiment_id:
        raise ValidationError('experiment_id 必填')
    if not project_id:
        raise ValidationError('project_id 必填')
    from .workspace_continuation import require_workspace_continuation
    require_workspace_continuation(actor, str(project_id), write=True)
    if submitted_via not in SubmittedVia.ALL:
        submitted_via = SubmittedVia.AGENT
    cfg = config or {}
    if (workspace_id or 'code_snapshot_id' in cfg) and (
        not workspace_id or _current_caller_plugin_id() != 'training-workspace'
    ):
        raise CrossPluginAuthzError(
            caller_plugin_id=_current_caller_plugin_id(),
            required='workspace_id 仅允许 training-workspace 设置',
        )

    # gpu_count: 显式传入0保留（CPU-only任务），缺省为1
    raw_gpu_count = cfg.get('gpu_count')
    gpu_count = int(raw_gpu_count) if raw_gpu_count is not None else 1
    max_runtime = int(cfg.get('max_runtime_seconds', 3600) or 3600)
    retry_policy = parse_retry_policy(cfg.get('retry_policy'))

    spec = JobSpec(
        project_id=str(project_id),
        experiment_id=str(experiment_id) if experiment_id else '',
        name=str(name or '').strip()[:200],
        env_preset_version_id=str(cfg.get('env_preset_version_id', '')),
        dataset_version_ids=tuple(cfg.get('dataset_version_ids', [])),
        entrypoint=str(cfg.get('entrypoint', name or 'train')),
        args=tuple(cfg.get('args', [])),
        env_vars=cfg.get('env_vars', {}),
        secret_refs=tuple(cfg.get('secret_refs', [])),
        working_dir=str(cfg.get('working_dir', '/')),
        gpu_request=cfg.get('gpu_request', (
            {'count': 1, 'kind': 'cpu', 'vendor': 'cpu', 'min_memory_gb': 0}
            if gpu_count == 0 and type(raw_gpu_count) in {str, int}
            else {'count': gpu_count, 'kind': 'gpu'}
        )),
        node_constraint=cfg.get('node_constraint', {}),
        priority=int(priority or 0),
        timeout_seconds=int(cfg.get('timeout_seconds', 0) or 0),
        max_runtime_seconds=max_runtime,
        repro_bundle_input=cfg.get('repro_bundle', {'git_commit_sha': '', 'image_digest': '', 'seed': 0}),
        idempotency_key=cfg.get('idempotency_key'),
        submitted_via=submitted_via,
        agent_session_id=cfg.get('agent_session_id'),
        auto_retry_enabled=retry_policy['enabled'],
        auto_retry_max_attempts=retry_policy['max_attempts'],
        auto_retry_backoff_seconds=retry_policy['backoff_seconds'],
        auto_retry_failure_types=tuple(retry_policy['failure_types']),
        dataset_consumption_profile_id=cfg.get('dataset_consumption_profile_id'),
        code_snapshot_id=parse_optional_uuid(
            cfg.get('code_snapshot_id'),
            'code_snapshot_id',
        ),
        source_workspace_id=parse_optional_uuid(
            workspace_id,
            'workspace_id',
        ),
    )
    result = SubmissionService.submit(actor, spec)
    return {
        'job_id': result.job_id,
        'state': result.state,
        'reserved_gpu_hours': str(result.reserved_gpu_hours),
        'estimated_gpu_hours': str(result.estimated_gpu_hours),
    }


@actor_required(allow_observer=False)
def api_job_cancel(actor, job_id, *, transaction=None):
    """通过 plugin_api 取消训练任务（training-agent-optimizer 使用）。

    委托 cancel_job 校验调用者是提交人或项目管理员——与 HTTP 取消
    端点相同的规则。
    """
    from .submission import cancel_job
    dto = cancel_job(actor, str(job_id), transaction=transaction)
    return _to_plain(dto)


def _to_plain(value):
    """递归把 DTO/dataclass 转为 JSON 可序列化的纯值。"""
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        return [_to_plain(item) for item in value]
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        out = {}
        for k, v in asdict(value).items():
            out[k] = _to_plain(v)
        return out
    # Decimal / datetime are not JSON-serializable — convert at the leaf.
    from decimal import Decimal
    from datetime import datetime as _dt, date as _date
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (_dt, _date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _to_plain(v) for k, v in value.items()}
    return value


__all__ = (
    'get_project',
    'get_experiment',
    'get_job',
    'list_jobs',
    'job_diagnosis_summaries',
    'update_state',
    'resolve_dataset_version',
    'resolve_env_version',
    'budget_snapshot',
    'gpu_series',
    'api_project_get',
    'api_project_access',
    'api_project_list',
    'api_experiment_get',
    'api_experiment_list',
    'api_job_get',
    'api_job_list',
    'api_job_update_state',
    'api_dataset_resolve',
    'api_env_resolve',
    'api_budget_snapshot',
    'api_resolve_job_secrets_for_runner',
    'api_gpu_series',
    'api_job_submit',
    'api_job_cancel',
    'api_filter_visible_jobs',
    'api_job_metrics',
    'job_metrics',
)
