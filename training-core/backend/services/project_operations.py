"""项目门面（project facade）的声明式数据项目与成员操作实现。"""

from __future__ import annotations

import unicodedata
import uuid
from decimal import Decimal
from typing import Mapping

from src.plugin_sdk.errors import PluginConflictError
from src.plugin_sdk.time import system_now

from ..dtos import ActorContext
from ..resource_pool_bindings import normalize_pool_slug, normalize_pool_slugs
from ..exceptions import (
    ApprovalPending, ApprovalRejected, Conflict, Forbidden, IDORError, InsufficientUserQuota, NotFound, ValidationError,
)
from ..models import ProjectRole
from ..repositories.project_management import (
    ActiveProjectJobs, ProjectManagementRepository, UserPoolQuotaExceeded,
)
from . import project as facade
from .scheduler_contract import list_resource_pool_assignment_options


_UNSET = object()


def repo() -> ProjectManagementRepository:
    """构造项目管理声明式仓储（每次调用从插件上下文新建）。"""
    from .. import _get_plugin

    return ProjectManagementRepository(_get_plugin().ctx.data)


def _project(project_id: str):
    """读取项目记录；不存在时抛出 NotFound。"""
    value = repo().project(project_id)
    if value is None:
        raise NotFound('项目不存在')
    return value


def _member_role(repository, project, actor: ActorContext) -> str:
    """解析 actor 在项目中的角色：超管 > 所有者 > 成员记录；无角色返回空串。"""
    if actor.is_superuser:
        return 'superuser'
    if project.owner_user_id == actor.user_id:
        return ProjectRole.OWNER
    member = repository.member(project.id, actor.user_id)
    return '' if member is None else member.role


def _require_member(repository, project, actor: ActorContext) -> str:
    """要求 actor 是项目成员并返回角色；同时校验项目调用作用域。"""
    from ..invocation_scope import require_project_scope
    require_project_scope(project.id)
    role = _member_role(repository, project, actor)
    if not role:
        raise IDORError('不是项目成员')
    return role


def _require_admin(repository, project, actor: ActorContext) -> str:
    """要求 actor 具备项目管理权限（超管/所有者/管理员）并返回角色。"""
    from ..invocation_scope import require_project_scope
    require_project_scope(project.id)
    role = _member_role(repository, project, actor)
    if role not in {'superuser', ProjectRole.OWNER, ProjectRole.ADMIN}:
        raise IDORError('需要项目管理员权限')
    return role


def _require_system_quota_admin(actor: ActorContext) -> None:
    """项目管理员不等于系统管理员：非超管不得配置项目额度。"""
    if not actor.is_superuser:
        raise Forbidden('仅系统管理员可以配置项目额度')


def _require_assignable_member_role(project, user_id: int, current, role: str) -> None:
    """校验成员角色赋值合法性：所有者角色不可直接改动，也不能凭成员角色成为所有者。"""
    if (project.owner_user_id == user_id or current is not None and current.role == ProjectRole.OWNER) and role != ProjectRole.OWNER:
        raise Conflict('项目所有者角色不可直接修改')
    if role == ProjectRole.OWNER and project.owner_user_id != user_id:
        raise Conflict('不能通过成员角色设置项目所有者')


def _agent_threshold(value) -> Decimal | None:
    """校验并转换自动审批阈值；None 原样返回，非法值抛 ValidationError。"""
    if value is None:
        return None
    threshold = facade._C.to_decimal(value)
    if not threshold.is_finite() or threshold < 0 or threshold >= Decimal('1e12') or threshold.as_tuple().exponent < -6:
        raise ValidationError('自动审批阈值应为非负数，整数最多 12 位，小数最多 6 位')
    return threshold


def _validated_project_name(value: object) -> str:
    """校验并清理项目名，拒绝控制字符、格式字符与 HTML 标记符号。"""
    if not isinstance(value, str) or not value.strip():
        raise ValidationError('项目名不能为空')
    name = value.strip()
    if len(name) > 200:
        raise ValidationError('项目名长度不能超过 200')
    if any(unicodedata.category(char).startswith('C') or char in '<>' for char in name):
        raise ValidationError('项目名不能包含控制字符或 HTML 标签符号')
    return name


def create_project(
    actor: ActorContext, *, name: str, slug: str = '', description: str = '',
    pool_total_gpu_hours: Decimal = Decimal('0'),
    agent_auto_approve_threshold_gpu_hours: Decimal | None = None,
    default_image: str = '', group_id: int | None = None, idempotency_key: str = '',
):
    """创建项目：actor 成为所有者，可选配额需系统管理员；幂等键缺省随机生成。"""
    facade._require_actor(actor)
    clean_name = _validated_project_name(name)
    pool_total = facade._C.to_decimal(pool_total_gpu_hours)
    if not pool_total.is_finite() or pool_total < 0 or pool_total >= Decimal('1e12') or pool_total.as_tuple().exponent < -6:
        raise ValidationError('配额应为非负数，整数最多 12 位，小数最多 6 位')
    if pool_total != 0:
        _require_system_quota_admin(actor)
    threshold = _agent_threshold(agent_auto_approve_threshold_gpu_hours)
    write_key = str(idempotency_key or '').strip() or f'project-create:{uuid.uuid4()}'
    try:
        value = repo().create_project(
            actor_user_id=actor.user_id, enforce_quota=not actor.is_superuser and pool_total > 0,
            idempotency_key=write_key,
            values={
                'name': clean_name, 'slug': slug, 'description': description,
                'owner_user_id': actor.user_id, 'group_id': group_id,
                'budget_source_user_id': actor.user_id,
                'pool_total_gpu_hours': pool_total,
                'pool_used_gpu_hours': Decimal('0'),
                'pool_reserved_gpu_hours': Decimal('0'),
                'agent_auto_approve_threshold_gpu_hours': threshold,
                'archived': False, 'over_committed': False,
                'default_image': default_image, 'created_by_id': actor.user_id,
            },
        )
    except UserPoolQuotaExceeded as exc:
        raise InsufficientUserQuota(
            requested=exc.requested, remaining=exc.remaining,
        ) from exc
    except PluginConflictError as exc:
        raise Conflict(str(exc)) from exc
    return value.to_dto()


def update_project_meta(
    actor: ActorContext, project_id: str, *, name: str | None = None,
    description: str | None = None, default_image: str | None = None,
    agent_auto_approve_threshold_gpu_hours=_UNSET, expected_agent_threshold=_UNSET,
):
    """更新项目元信息（名称/描述/默认镜像/自动审批阈值）；阈值修改需原值比对。"""
    facade._require_actor(actor)
    repository = repo()
    project = repository.project(project_id)
    if project is None:
        raise NotFound('项目不存在')
    _require_admin(repository, project, actor)
    changes = {}
    if name is not None and name.strip():
        changes['name'] = _validated_project_name(name)
    if description is not None:
        changes['description'] = description
    if default_image is not None:
        changes['default_image'] = default_image
    field = 'agent_auto_approve_threshold_gpu_hours'
    if agent_auto_approve_threshold_gpu_hours is not _UNSET or expected_agent_threshold is not _UNSET:
        if agent_auto_approve_threshold_gpu_hours is _UNSET or expected_agent_threshold is _UNSET:
            raise ValidationError('修改自动审批阈值时需要同时提供原值和新值')
        if project.archived:
            raise Conflict('已归档项目不能修改自动审批阈值')
        threshold = _agent_threshold(agent_auto_approve_threshold_gpu_hours)
        previous = project.agent_auto_approve_threshold_gpu_hours
        if previous != threshold:
            if previous != _agent_threshold(expected_agent_threshold):
                raise Conflict('自动审批阈值已变更，请刷新后重试')
            changes[field] = str(threshold) if threshold is not None else None
    if changes:
        try:
            if field in changes:
                project = repository.update_project_with_event(
                    project, changes, event_type='training.project.agent_threshold.updated',
                    event_generation=project.version,
                    payload={'project_id': project.id, 'actor_user_id': actor.user_id,
                             'previous_threshold': str(previous) if previous is not None else None,
                             'threshold': changes[field]},
                )
            else:
                project = repository.update_project(project, changes)
        except PluginConflictError as exc:
            raise Conflict('项目已被其他请求修改，请重试') from exc
    return project.to_dto()


def project_resource_pool_options(actor: ActorContext, project_id: str):
    """列出当前项目管理员可绑定的 Scheduler 资源池摘要。"""

    facade._require_actor(actor)
    repository = repo()
    project = repository.project(project_id)
    if project is None:
        raise NotFound('项目不存在')
    _require_admin(repository, project, actor)
    return list_resource_pool_assignment_options(actor)


def update_project_resource_pool(
    actor: ActorContext, project_id: str, *, resource_pool_slug: str | None,
):
    """旧版单池入口；绝不静默替换多池绑定。"""
    facade._require_actor(actor)
    repository = repo()
    project = repository.project(project_id)
    if project is None:
        raise NotFound('项目不存在')
    _require_admin(repository, project, actor)
    if len(project.resource_pool_slugs) > 1:
        raise Conflict('项目已绑定多个资源池，请使用多选设置页面')
    return update_project_resource_settings(
        actor, project_id, resource_pool_slug=resource_pool_slug,
        expected_resource_pool_slug=project.default_resource_pool_slug or None,
    )


def update_project_pool(
    actor: ActorContext, project_id: str, *, new_pool_total_gpu_hours: Decimal,
):
    """调整项目 GPU 小时池总额：仅系统管理员可操作，不得低于已使用与已预留之和。"""
    facade._require_actor(actor)
    _require_system_quota_admin(actor)
    new_total = facade._C.to_decimal(new_pool_total_gpu_hours)
    if new_total < 0:
        raise ValidationError('pool_total_gpu_hours 不能为负')
    repository = repo()
    project = repository.project(project_id)
    if project is None:
        raise NotFound('项目不存在')
    _require_admin(repository, project, actor)
    committed = project.pool_used_gpu_hours + project.pool_reserved_gpu_hours
    if new_total < committed:
        raise Conflict(
            'pool_total_gpu_hours 不能低于已使用与已预留额度之和：'
            f'new_total={new_total} committed={committed}'
        )
    changes = {'pool_total_gpu_hours': new_total, 'over_committed': False}
    try:
        if project.over_committed:
            project = repository.update_project_with_event(
                project, changes, event_type='training.project.over_commit_cleared',
                event_generation=project.version,
                payload={
                    'project_id': project.id,
                    'pool_total_gpu_hours': str(new_total),
                },
            )
        else:
            project = repository.update_project(project, changes)
    except PluginConflictError as exc:
        raise Conflict('项目额度已被其他请求修改，请重试') from exc
    return project.to_dto()


def update_project_resource_settings(
    actor: ActorContext, project_id: str, *,
    resource_pool_slug=_UNSET, expected_resource_pool_slug=_UNSET,
    resource_pool_slugs=_UNSET, expected_resource_pool_slugs=_UNSET,
    agent_auto_approve_threshold_gpu_hours=_UNSET, expected_agent_threshold=_UNSET,
    new_pool_total_gpu_hours=_UNSET, expected_pool_total_gpu_hours=_UNSET,
):
    """先校验每项变更，再进入单个乐观事务提交。"""
    facade._require_actor(actor)
    repository = repo()
    project = repository.project(project_id)
    if project is None:
        raise NotFound('项目不存在')
    _require_admin(repository, project, actor)
    pairs = (
        (resource_pool_slug, expected_resource_pool_slug),
        (resource_pool_slugs, expected_resource_pool_slugs),
        (agent_auto_approve_threshold_gpu_hours, expected_agent_threshold),
        (new_pool_total_gpu_hours, expected_pool_total_gpu_hours),
    )
    if any((value is _UNSET) != (expected is _UNSET) for value, expected in pairs):
        raise ValidationError('每项配置都需要同时提供原值和新值')
    if all(value is _UNSET for value, _ in pairs):
        raise ValidationError('没有要保存的配置')
    if new_pool_total_gpu_hours is not _UNSET:
        _require_system_quota_admin(actor)
    if resource_pool_slug is not _UNSET and resource_pool_slugs is not _UNSET:
        raise ValidationError('不能同时提交单选和多选资源池配置')

    changes = {}
    events = []
    if resource_pool_slug is not _UNSET or resource_pool_slugs is not _UNSET:
        previous = project.resource_pool_slugs
        try:
            if resource_pool_slugs is not _UNSET:
                target = normalize_pool_slugs(resource_pool_slugs)
                expected = normalize_pool_slugs(expected_resource_pool_slugs)
            else:
                if len(previous) > 1:
                    raise Conflict('项目已绑定多个资源池，请使用多选设置页面')
                target = () if resource_pool_slug is None else (normalize_pool_slug(resource_pool_slug.strip()) if isinstance(resource_pool_slug, str) else normalize_pool_slug(resource_pool_slug),)
                expected = () if expected_resource_pool_slug is None else (normalize_pool_slug(expected_resource_pool_slug.strip()) if isinstance(expected_resource_pool_slug, str) else normalize_pool_slug(expected_resource_pool_slug),)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        if target != previous:
            if expected != previous:
                raise Conflict('项目资源池已变更，请刷新后重试')
            options = {} if not target else {item.slug: item for item in list_resource_pool_assignment_options(actor) if item.enabled}
            if any(slug not in options for slug in target):
                raise NotFound('资源池不存在、已停用或当前不可绑定')
            snapshots = [{'slug': slug, 'name': options[slug].name,
                          'cpu_architecture': options[slug].cpu_architecture,
                          'has_gpu_members': options[slug].has_gpu_members} for slug in target]
            changes.update(default_resource_pool_slug=target[0] if target else '',
                           default_resource_pool_name=snapshots[0]['name'] if snapshots else '',
                           default_resource_pools_json=snapshots, resource_pool_slugs=list(target))
            events.append(('training.project.resource_pool.updated', {
                'project_id': project.id, 'previous_resource_pool_slug': project.default_resource_pool_slug,
                'resource_pool_slug': changes['default_resource_pool_slug'],
                'resource_pool_name': changes['default_resource_pool_name'],
                'previous_resource_pool_slugs': list(previous),
                'resource_pool_slugs': list(target),
                'resource_pools': snapshots,
            }))

    if agent_auto_approve_threshold_gpu_hours is not _UNSET:
        if project.archived:
            raise Conflict('已归档项目不能修改自动审批阈值')
        threshold = _agent_threshold(agent_auto_approve_threshold_gpu_hours)
        expected = _agent_threshold(expected_agent_threshold)
        previous_threshold = project.agent_auto_approve_threshold_gpu_hours
        if threshold != previous_threshold:
            if expected != previous_threshold:
                raise Conflict('自动审批阈值已变更，请刷新后重试')
            changes['agent_auto_approve_threshold_gpu_hours'] = str(threshold) if threshold is not None else None
            events.append(('training.project.agent_threshold.updated', {
                'project_id': project.id, 'actor_user_id': actor.user_id,
                'previous_threshold': str(previous_threshold) if previous_threshold is not None else None,
                'threshold': changes['agent_auto_approve_threshold_gpu_hours'],
            }))

    if new_pool_total_gpu_hours is not _UNSET:
        def quota(value):
            """校验配额为非负有限 Decimal：整数最多 12 位，小数最多 6 位。"""
            amount = facade._C.to_decimal(value)
            if not amount.is_finite() or amount < 0 or amount >= Decimal('1e12') or amount.as_tuple().exponent < -6:
                raise ValidationError('配额应为非负数，整数最多 12 位，小数最多 6 位')
            return amount
        new_total = quota(new_pool_total_gpu_hours)
        expected = quota(expected_pool_total_gpu_hours)
        if new_total != project.pool_total_gpu_hours:
            if expected != project.pool_total_gpu_hours:
                raise Conflict('项目额度已变更，请刷新后重试')
            committed = project.pool_used_gpu_hours + project.pool_reserved_gpu_hours
            if new_total < committed:
                raise Conflict('pool_total_gpu_hours 不能低于已使用与已预留额度之和：'
                               f'new_total={new_total} committed={committed}')
            changes.update(pool_total_gpu_hours=new_total, over_committed=False)
            if project.over_committed:
                events.append(('training.project.over_commit_cleared', {
                    'project_id': project.id, 'pool_total_gpu_hours': str(new_total),
                }))

    if not changes:
        return project.to_dto()
    try:
        updated = repository.update_project_with_events(
            project, changes, events=tuple(events), event_generation=project.version,
        )
    except PluginConflictError as exc:
        raise Conflict('项目配置已被其他请求修改，请刷新后重试') from exc
    if 'default_resource_pool_slug' in changes:
        facade._emit_pool_audit('training.project.resource_pool.update', actor,
            f'project_id={updated.id}; previous_slugs={list(project.resource_pool_slugs)}; '
            f'slugs={list(updated.resource_pool_slugs)}')
    if 'pool_total_gpu_hours' in changes:
        facade._emit_pool_audit('training.project.pool.update', actor,
            f'project_id={updated.id}; previous_total={project.pool_total_gpu_hours}; '
            f'total={updated.pool_total_gpu_hours}')
    return updated.to_dto()


def preview_project_pool_update(
    actor: ActorContext, project_id: str, *, new_pool_total_gpu_hours: Decimal,
) -> dict:
    """预演项目额度调整：返回前后对比、超卖判定与预算源用户池余量，不落库。"""
    facade._require_actor(actor)
    _require_system_quota_admin(actor)
    new_total = facade._C.to_decimal(new_pool_total_gpu_hours)
    if new_total < 0:
        raise ValidationError('pool_total_gpu_hours 不能为负')
    repository = repo()
    project = repository.project(project_id)
    if project is None:
        raise NotFound('项目不存在')
    _require_admin(repository, project, actor)
    committed = project.pool_used_gpu_hours + project.pool_reserved_gpu_hours
    user_pool = repository.user_pool(project.budget_source_user_id)
    user_remaining = None
    user_unlimited = user_pool is not None and user_pool.total_gpu_hours_per_month is None
    if user_pool is not None and user_pool.total_gpu_hours_per_month is not None:
        user_unlimited = False
        user_remaining = (
            user_pool.total_gpu_hours_per_month - user_pool.used_this_cycle
            - user_pool.reserved_this_cycle
        )
    return {
        'project_id': project.id,
        'previous_pool_total_gpu_hours': str(project.pool_total_gpu_hours),
        'new_pool_total_gpu_hours': str(new_total),
        'pool_used_gpu_hours': str(project.pool_used_gpu_hours),
        'pool_reserved_gpu_hours': str(project.pool_reserved_gpu_hours),
        'pool_committed_gpu_hours': str(committed),
        'remaining_after_update': str(new_total - committed),
        'will_be_over_committed': new_total < committed,
        'budget_source_user_id': project.budget_source_user_id,
        'user_pool_configured': user_pool is not None,
        'user_pool_unlimited': user_unlimited,
        'user_pool_remaining_gpu_hours': (
            str(user_remaining) if user_remaining is not None else None
        ),
        'inflight_reserved_gpu_hours': str(project.pool_reserved_gpu_hours),
        'would_affect_inflight_budget_consistency': new_total < committed,
        'would_be_rejected': new_total < committed,
        'minimum_safe_pool_total_gpu_hours': str(committed),
    }


def transfer_budget_source(
    actor: ActorContext, project_id: str, *, new_user_id: int, approval_token: str = '',
):
    """转移项目预算源用户：经审批门控与用户池余量校验后落库。"""
    facade._require_actor(actor)
    if not new_user_id:
        raise ValidationError('new_user_id 必填')
    repository = repo()
    project = repository.project(project_id)
    if project is None:
        raise NotFound('项目不存在')
    _require_admin(repository, project, actor)
    if project.budget_source_user_id == int(new_user_id):
        if approval_token:
            # Guard 回放/幂等重试：目标已达成即视为成功（at-least-once 派发
            # 会重放执行器，业务写入必须幂等）；交互路径仍拒绝无意义操作。
            return project.to_dto()
        raise ValidationError('新预算源用户与当前相同')
    if repository.member(project_id, int(new_user_id)) is None:
        raise ValidationError('新预算源用户不是项目成员')
    from .approval_gate import STATUS_PENDING, request_approval
    decision = request_approval(
        operation='training.transfer_budget_source', resource_id=project_id,
        requester_user_id=actor.user_id,
        reason=(
            f'转移预算源用户从 {project.budget_source_user_id} 到 {int(new_user_id)}'
        ), urgency='high', idempotency_token=approval_token,
        pending_context={
            'project_id': str(project_id),
            'new_user_id': int(new_user_id),
            'actor_is_superuser': bool(actor.is_superuser),
        },
    )
    if decision.unavailable:
        raise ValidationError('审批服务不可用，请稍后重试')
    if decision.denied:
        raise ApprovalRejected(decision.reason or '预算源转移请求被审批拒绝')
    if decision.status == STATUS_PENDING:
        raise ApprovalPending(decision.approval_id)
    if not decision.approved:
        raise Conflict('审批已结束，请重新发起预算源转移', code='training.approval_expired')
    user_pool = repository.user_pool(int(new_user_id))
    if user_pool is None:
        raise ValidationError('新预算源用户没有用户资源池')
    if user_pool.total_gpu_hours_per_month is not None:
        remaining = (
            user_pool.total_gpu_hours_per_month - user_pool.used_this_cycle
            - user_pool.reserved_this_cycle
        )
        if project.pool_total_gpu_hours > remaining:
            raise InsufficientUserQuota(
                requested=project.pool_total_gpu_hours, remaining=remaining,
            )
    old_user_id = project.budget_source_user_id
    try:
        project = repository.update_project_with_event(
            project, {'budget_source_user_id': int(new_user_id)},
            event_type='training.project.budget_source_transferred',
            event_generation=project.version,
            payload={
                'project_id': project.id, 'old_budget_source_user_id': old_user_id,
                'new_budget_source_user_id': int(new_user_id),
                'transferred_by': actor.user_id,
            },
        )
    except PluginConflictError as exc:
        raise Conflict('项目预算源已被其他请求修改，请重试') from exc
    return project.to_dto()


def add_member(
    actor: ActorContext, project_id: str, *, user_id: int,
    role: str = ProjectRole.DEVELOPER,
) -> dict:
    """添加（或幂等更新）项目成员角色；需项目管理权限并校验角色可赋值性。"""
    facade._require_actor(actor)
    if role not in ProjectRole.ALL:
        raise ValidationError(f'role 只能是 {sorted(ProjectRole.ALL)}')
    if not user_id:
        raise ValidationError('user_id 必填')
    repository = repo()
    project = repository.project(project_id)
    if project is None:
        raise NotFound('项目不存在')
    _require_admin(repository, project, actor)
    _require_assignable_member_role(project, int(user_id), repository.member(project_id, int(user_id)), role)
    try:
        member, created, _previous = repository.set_member(
            project_id=project_id, user_id=int(user_id), role=role,
            actor_user_id=actor.user_id,
        )
    except PluginConflictError as exc:
        raise Conflict('成员写入发生并发冲突') from exc
    return {
        'project_id': project_id, 'user_id': member.user_id,
        'role': member.role, 'created': created,
    }


def list_members(actor: ActorContext, project_id: str) -> list[dict]:
    """列出项目成员（含用户名摘要、角色与加入时间）；需成员权限。"""
    facade._require_actor(actor)
    repository = repo()
    project = repository.project(project_id)
    if project is None:
        raise NotFound('项目不存在')
    _require_member(repository, project, actor)
    members = repository.members(project_id)
    from .identity import user_summary_map
    user_map = user_summary_map([member.user_id for member in members], include_contact=True)
    return [
        {
            'user_id': member.user_id,
            'username': str(user_map.get(member.user_id, {}).get('username') or ''),
            'user': user_map.get(member.user_id, {'id': member.user_id}),
            'role': member.role,
            'joined_at': member.created_at.isoformat() if member.created_at else None,
        }
        for member in members
    ]


def project_access_summary(actor: ActorContext, project_id: str) -> dict[str, object]:
    """汇总当前用户对项目的角色、管理权限与（限可见者）预算源配额状态。"""
    facade._require_actor(actor)
    repository = repo()
    project = repository.project(project_id)
    if project is None:
        raise NotFound('项目不存在')
    role = _member_role(repository, project, actor)
    from .project_deletion_saga import project_projections
    from .. import _get_plugin
    deletion = project_projections(_get_plugin().ctx.data, actor, (project_id,))
    summary = {
        'current_user_role': role,
        'can_manage_project': role in {'superuser', ProjectRole.OWNER, ProjectRole.ADMIN},
        'can_configure_project_quota': bool(actor.is_superuser and not project.archived),
        **deletion.get(project_id, {}),
    }
    # A project role does not grant visibility into another person's budget.
    # System administrators and the budget owner themselves may see its balance.
    if role and (actor.is_superuser or actor.user_id == project.budget_source_user_id):
        pool = repository.user_pool(project.budget_source_user_id)
        if pool is None:
            summary['budget_source_quota'] = {'state': 'unconfigured', 'remaining_gpu_hours': None}
        elif pool.total_gpu_hours_per_month is None:
            summary['budget_source_quota'] = {'state': 'unlimited', 'remaining_gpu_hours': None}
        else:
            remaining = pool.total_gpu_hours_per_month - pool.used_this_cycle - pool.reserved_this_cycle
            summary['budget_source_quota'] = {'state': 'limited', 'remaining_gpu_hours': str(remaining)}
    return summary


def list_member_candidates(
    actor: ActorContext, project_id: str, *, search: str = '', limit: int = 20,
) -> list[dict[str, object]]:
    """搜索可添加为项目成员的活跃用户（排除已有成员，支持用户名/姓名/邮箱模糊匹配）。"""
    facade._require_actor(actor)
    repository = repo()
    project = repository.project(project_id)
    if project is None:
        raise NotFound('项目不存在')
    _require_admin(repository, project, actor)
    from .identity import active_user_summaries
    existing_ids = {member.user_id for member in repository.members(project_id)}
    needle = str(search or '').strip().casefold()
    candidates = []
    for summary in active_user_summaries():
        user_id = int(summary['id'])
        if user_id in existing_ids:
            continue
        searchable = ' '.join(
            str(summary.get(field) or '')
            for field in ('username', 'real_name', 'display_name', 'email')
        ).casefold()
        if needle and needle not in searchable:
            continue
        candidates.append(summary)
    candidates.sort(
        key=lambda item: (str(item.get('display_name') or '').casefold(), int(item['id'])),
    )
    return candidates[:limit]


def update_member_role(
    actor: ActorContext, project_id: str, *, user_id: int, new_role: str,
) -> dict:
    """更新成员角色；角色未变化时直接返回 changed=False，不产生写入。"""
    facade._require_actor(actor)
    if new_role not in ProjectRole.ALL:
        raise ValidationError(f'role 只能是 {sorted(ProjectRole.ALL)}')
    repository = repo()
    project = repository.project(project_id)
    if project is None:
        raise NotFound('项目不存在')
    _require_admin(repository, project, actor)
    current = repository.member(project_id, int(user_id))
    if current is None:
        raise NotFound('成员不存在')
    _require_assignable_member_role(project, int(user_id), current, new_role)
    if current.role == new_role:
        return {
            'project_id': project_id, 'user_id': int(user_id),
            'role': new_role, 'changed': False,
        }
    try:
        member, _created, previous = repository.set_member(
            project_id=project_id, user_id=int(user_id), role=new_role,
            actor_user_id=actor.user_id,
        )
    except PluginConflictError as exc:
        raise Conflict('成员角色已被其他请求修改，请重试') from exc
    return {
        'project_id': project_id, 'user_id': member.user_id,
        'previous_role': previous, 'role': member.role, 'changed': True,
    }


def remove_member(actor: ActorContext, project_id: str, *, user_id: int) -> bool:
    """移除项目成员；所有者不可移除，成员不存在时返回 False。"""
    facade._require_actor(actor)
    if not user_id:
        raise ValidationError('user_id 必填')
    repository = repo()
    project = repository.project(project_id)
    if project is None:
        raise NotFound('项目不存在')
    _require_admin(repository, project, actor)
    if project.owner_user_id == int(user_id):
        raise Conflict('项目所有者不可移除')
    member = repository.member(project_id, int(user_id))
    if member is None:
        return False
    if member.role == ProjectRole.OWNER:
        raise Conflict('项目所有者不可移除')
    try:
        repository.remove_member(member, actor_user_id=actor.user_id)
    except PluginConflictError as exc:
        raise Conflict('成员已被其他请求修改，请重试') from exc
    return True


def list_projects_page(
    actor: ActorContext, *, page: int, page_size: int,
) -> tuple[tuple[object, ...], int]:
    """分页读取当前用户可见的项目列表（超管见全部）。"""
    facade._require_actor(actor)
    values, total = repo().project_page(
        user_id=actor.user_id, is_superuser=actor.is_superuser,
        page=page, page_size=page_size,
    )
    return tuple(value.to_dto() for value in values), total


def project_list_summaries(actor: ActorContext, dtos, *, include_activity_status: bool = True) -> dict[str, dict[str, object]]:
    """项目列表页逐行只读指标：成员/实验/运行中作业计数与当前用户管理权限。

    权限语义与 project_access_summary 完全一致：superuser / owner / admin 可管理。
    仅返回当前用户可见页内的项目，不做任何写操作。
    """
    facade._require_actor(actor)
    if not dtos:
        return {}
    repository = repo()
    project_ids = tuple(str(dto.id) for dto in dtos)
    stats = repository.project_list_stats(project_ids, include_activity_status=include_activity_status)
    from .project_deletion_saga import project_projections
    from .. import _get_plugin
    deletion = project_projections(_get_plugin().ctx.data, actor, project_ids)
    membership_project_ids = tuple(
        str(dto.id) for dto in dtos if dto.owner_user_id != actor.user_id
    )
    memberships = (
        {} if actor.is_superuser
        else repository.members_for_projects(membership_project_ids, actor.user_id)
    )
    result: dict[str, dict[str, object]] = {}
    for dto in dtos:
        project_id = str(dto.id)
        if actor.is_superuser:
            role = 'superuser'
        elif dto.owner_user_id == actor.user_id:
            role = ProjectRole.OWNER
        else:
            member = memberships.get(project_id)
            role = '' if member is None else member.role
        counts = stats.get(project_id) or {
            'member_count': 0, 'experiment_count': 0, 'running_job_count': 0,
            'total_job_count': 0,
            'job_status_counts': {
                'running': 0, 'queued': 0, 'completed': 0, 'error': 0,
            },
        }
        status_counts = counts.get('job_status_counts')
        if not isinstance(status_counts, dict):
            raise ValidationError('项目列表任务状态聚合无效')
        project_status = None
        if include_activity_status:
            latest_failure = counts.get('latest_failed_submission')
            latest_normal = counts.get('latest_nonfailed_submission')
            if int(status_counts.get('running', 0)) > 0 or int(status_counts.get('queued', 0)) > 0:
                project_status = 'running'
            elif latest_failure is not None and (latest_normal is None or latest_failure > latest_normal):
                project_status = 'error'
            else:
                project_status = 'idle'
        result[project_id] = {
            'member_count': int(counts.get('member_count', 0)),
            'experiment_count': int(counts.get('experiment_count', 0)),
            'running_job_count': int(counts.get('running_job_count', 0)),
            'total_job_count': int(counts.get('total_job_count', 0)),
            'project_status': project_status,
            'job_status_counts': {
                'running': int(status_counts.get('running', 0)),
                'queued': int(status_counts.get('queued', 0)),
                'completed': int(status_counts.get('completed', 0)),
                'error': int(status_counts.get('error', 0)),
            },
            'current_user_role': role,
            'can_manage_project': role in {'superuser', ProjectRole.OWNER, ProjectRole.ADMIN},
            'can_configure_project_quota': bool(actor.is_superuser and not dto.archived),
            **deletion.get(project_id, {}),
        }
    return result


def list_projects_for_user(actor: ActorContext):
    """读取当前用户可见的全部项目（上限 500，供下拉选择器使用）。"""
    values, _total = list_projects_page(actor, page=1, page_size=500)
    return values


def get_project_for_user(actor: ActorContext, project_id: str):
    """读取单个项目详情；需成员权限，不存在或无权时抛出。"""
    facade._require_actor(actor)
    repository = repo()
    project = repository.project(project_id)
    if project is None:
        raise NotFound('项目不存在')
    _require_member(repository, project, actor)
    return project.to_dto()


def project_delete_preview(actor: ActorContext, project_id: str) -> dict:
    """生成项目删除预演：影响范围计数与资源清单，供二次确认展示。"""
    facade._require_actor(actor)
    repository = repo()
    project = repository.project(project_id)
    if project is None:
        raise NotFound('项目不存在')
    _require_admin(repository, project, actor)
    from .project_delete_preview import preview
    return preview(actor, project, repository)


def delete_project(
    actor: ActorContext, project_id: str, *, approval_token: str = '', preview_token: str | None = None,
) -> dict:
    """删除项目：经审批门控派发回收 saga，无工作区/仓库/资产范围时直接删除树。

    已有删除意图时按状态返回续办或失败信息；审批通过后由派发器推进回收。
    """
    facade._require_actor(actor)
    repository = repo()
    project = repository.project(project_id)
    if project is None:
        raise NotFound('项目不存在')
    _require_admin(repository, project, actor)
    from .project_deletion_saga import (OPERATION, REPOSITORY_OPERATION, RESUME_OPERATION, PARTIAL, active_intent,
                                        inspect_workspace_scope, inspect_repository_scope)
    from .. import _get_plugin
    existing = active_intent(_get_plugin().ctx.data, project.id)
    supersedes = ''
    if existing is not None:
        if existing.fields["actor_user_id"] != actor.user_id:
            raise Conflict("该项目已有管理员发起的删除操作，须由原请求者继续")
        previous = str(existing.fields["approval_id"])
        if existing.fields["state"] in PARTIAL:
            retry = approval_token.removeprefix('retry-delete:') if approval_token.startswith('retry-delete:') else ''
            explicit_retry = retry == previous
            if retry and not explicit_retry:
                # A subsequent resume can itself be denied or expire; verify
                # its exact original requester/project/previous failed scope
                # before allowing a fresh reapproval rather than looping.
                try:
                    if str(uuid.UUID(retry)) == retry:
                        from .approval_gate import get_decision
                        raw = get_decision(retry).raw
                        explicit_retry = (raw is not None and raw.operation == RESUME_OPERATION
                            and raw.requester_user_id == actor.user_id and raw.resource_id == project.id
                            and raw.pending_context.get('supersedes_approval_id') == previous
                            and raw.source_status in {'failed', 'errored', 'rejected', 'denied',
                                                      'expired', 'cancelled', 'invalidated', 'withdrawn'})
                except ValueError:
                    pass
            if existing.fields["state"] == "partial_reported" and explicit_retry:
                supersedes = previous
            else:
                return {'deleted': False, 'state': 'failed', 'approval_id': previous,
                        'reason': existing.fields["reason"] or '部分资源已回收，请重新审批后继续删除'}
        else:
            return {'deleted': False, 'state': 'reclaiming', 'approval_id': previous}
    asset_digest = ''
    preview_counts = {}
    preview_quota_bytes = ''
    if preview_token is not None:
        from .project_delete_preview import resolve_preview
        scope, repository_scope, asset_digest, preview_counts, preview_quota_bytes = resolve_preview(actor, project, repository, preview_token, supersedes)
    else:
        scope = inspect_workspace_scope(project.id)
        repository_scope = inspect_repository_scope(project.id)
        repository.assert_project_delete_ready(project.id, approved_workspace_scope=scope)
    operation = RESUME_OPERATION if supersedes else REPOSITORY_OPERATION if repository_scope else OPERATION if scope else 'training.delete.project_assets'
    context = {
        'project_id': str(project_id), 'project_name': project.name,
        'resource_name': project.name, 'actor_is_superuser': actor.is_superuser,
    }
    reason = f'删除训练项目 {project.name} 及其运行记录、模型、报告和流水线'
    scope_token = ''
    if asset_digest:
        context['preview_asset_digest'] = asset_digest
        context['preview_project_version'] = project.version
        context['preview_counts'] = preview_counts
        context['preview_quota_bytes'] = preview_quota_bytes
    if scope or repository_scope or supersedes or asset_digest:
        import json
        import hashlib
        if scope or repository_scope or supersedes:
            context['workspace_scope'] = list(scope)
        if scope:
            reason += f'，回收 {len(scope)} 个已停止工作区及其恢复点、持久文件、未提交或可恢复的未保存内容（不可恢复）'
        if repository_scope or supersedes:
            context['repository_scope'] = list(repository_scope)
        if supersedes:
            context['supersedes_approval_id'] = supersedes
            reason += '（继续完成先前部分回收的项目删除）'
        if repository_scope:
            reason += f'，永久删除 {len(repository_scope)} 个项目专属托管 Gitea 仓库（含全部分支、标签和历史，外部及共享仓库保留）'
        scope_token = ':' + hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()
    from .approval_gate import STATUS_PENDING, request_approval
    decision = request_approval(
        operation=operation, resource_id=str(project_id),
        requester_user_id=actor.user_id, reason=reason,
        urgency='high',
        idempotency_token=f'delete-project-assets:{project_id}:{uuid.uuid5(uuid.NAMESPACE_URL, approval_token + scope_token)}',
        pending_context=context,
    )
    if decision.unavailable:
        return {
            'deleted': False, 'state': 'pending_approval_unavailable',
            'approval_id': decision.approval_id, 'reason': decision.reason,
        }
    if decision.denied:
        return {'deleted': False, 'state': 'denied', 'approval_id': decision.approval_id,
                'reason': decision.reason or '删除请求被审批拒绝'}
    if decision.status == STATUS_PENDING:
        if asset_digest and decision.approval_id:
            from .project_deletion_saga import record_review_intent
            record_review_intent(decision.approval_id, project.id, actor.user_id, scope, repository_scope,
                                 supersedes, asset_digest, project.version)
        return {
            'deleted': False, 'state': 'pending_approval',
            'approval_id': decision.approval_id, 'workspace_reclamation': bool(scope or repository_scope or supersedes or asset_digest),
        }
    if not decision.approved:
        return {
            'deleted': False, 'state': decision.status,
            'approval_id': decision.approval_id,
        }
    if scope or repository_scope or supersedes or asset_digest:
        # Approval dispatch owns the durable intent. The interactive endpoint
        # never advances an approved workspace scope itself.
        return {'deleted': False, 'state': 'reclaiming', 'approval_id': decision.approval_id}
    try:
        repository.delete_project_tree(
            project, approval_id=decision.approval_id, actor_user_id=actor.user_id,
            include_assets=True,
        )
    except ActiveProjectJobs as exc:
        raise Conflict('项目下仍有未结束任务，无法删除') from exc
    except PluginConflictError as exc:
        raise Conflict('项目删除发生并发冲突，请重试') from exc
    return {
        'deleted': True, 'state': 'deleted', 'approval_id': decision.approval_id,
        'project_id': str(project_id),
    }


def _pool_result(pool) -> dict[str, object]:
    """把用户资源池记录序列化为对外字典（含各项限额快照）。"""
    result = {
        'user_id': pool.user_id,
        'total_gpu_hours_per_month': (
            str(pool.total_gpu_hours_per_month)
            if pool.total_gpu_hours_per_month is not None else None
        ),
        'unlimited': pool.total_gpu_hours_per_month is None,
        'used_this_cycle': str(pool.used_this_cycle),
        'reserved_this_cycle': str(pool.reserved_this_cycle),
    }
    result.update(facade._serialize_user_pool_limits(pool))
    return result


def update_user_pool(
    actor: ActorContext, *, target_user_id: int,
    new_total_gpu_hours_per_month: Decimal | None | object = _UNSET,
    cpu_cores_limit: int | None | object = _UNSET,
    cpu_model: str | None | object = _UNSET,
    memory_gb_limit: Decimal | None | object = _UNSET,
    storage_gb_limit: Decimal | None | object = _UNSET,
    runner_kind_limit: str | None | object = _UNSET,
    gpu_cards_limit: int | None | object = _UNSET,
    runtime_instances_limit: int | None | object = _UNSET,
    training_concurrency_limit: int | None | object = _UNSET,
    workspace_concurrency_limit: int | None | object = _UNSET,
    gpu_quotas: object = _UNSET,
    runtime_instance_quotas: object = _UNSET,
    storage_quotas: object = _UNSET,
) -> dict:
    """更新指定用户的资源池限额（仅系统管理员）；GPU 小时不得低于已用量。"""
    facade._require_actor(actor)
    if not actor.is_superuser:
        raise IDORError('需要超级管理员权限')
    unchanged = _UNSET
    if new_total_gpu_hours_per_month is unchanged:
        new_total = unchanged
    elif new_total_gpu_hours_per_month is None:
        new_total = None
    else:
        new_total = facade._C.to_decimal(new_total_gpu_hours_per_month)
        if new_total < 0:
            raise ValidationError('total_gpu_hours_per_month 不能为负')
    normalized = {
        'cpu_cores_limit': (
            unchanged if cpu_cores_limit is unchanged
            else facade._normalize_optional_int_limit(cpu_cores_limit, 'cpu_cores_limit')
        ),
        'cpu_model': (
            unchanged if cpu_model is unchanged else facade._normalize_optional_text_limit(
                cpu_model, 'cpu_model', max_length=120,
            )
        ),
        'memory_gb_limit': (
            unchanged if memory_gb_limit is unchanged
            else facade._normalize_optional_decimal_limit(memory_gb_limit, 'memory_gb_limit')
        ),
        'storage_gb_limit': (
            unchanged if storage_gb_limit is unchanged
            else facade._normalize_optional_decimal_limit(storage_gb_limit, 'storage_gb_limit')
        ),
        'runner_kind_limit': (
            unchanged if runner_kind_limit is unchanged
            else facade._normalize_optional_text_limit(
                runner_kind_limit, 'runner_kind_limit', max_length=40,
            )
        ),
    }
    for field_name, value in (
        ('gpu_cards_limit', gpu_cards_limit),
        ('runtime_instances_limit', runtime_instances_limit),
        ('training_concurrency_limit', training_concurrency_limit),
        ('workspace_concurrency_limit', workspace_concurrency_limit),
    ):
        normalized[field_name] = (
            unchanged if value is unchanged
            else facade._normalize_optional_int_limit(value, field_name)
        )
    if gpu_quotas is not unchanged:
        from .user_quota import normalize_gpu_quotas
        normalized['gpu_quotas_json'] = normalize_gpu_quotas(gpu_quotas)
    if runtime_instance_quotas is not unchanged:
        from .user_quota import normalize_runtime_instance_quotas
        normalized['runtime_instance_quotas_json'] = normalize_runtime_instance_quotas(
            runtime_instance_quotas,
        )
    if storage_quotas is not unchanged:
        from .user_quota import normalize_storage_quotas
        normalized['storage_quotas_json'] = normalize_storage_quotas(storage_quotas)
    if (
        normalized['runner_kind_limit'] is not unchanged
        and str(normalized['runner_kind_limit']) not in facade._USER_POOL_RUNNER_KINDS
    ):
        raise ValidationError(
            f'runner_kind_limit 只能是 {sorted(facade._USER_POOL_RUNNER_KINDS)}'
        )
    repository = repo()
    current = repository.user_pool(int(target_user_id))
    if current is not None and new_total is not unchanged and new_total is not None:
        committed = current.used_this_cycle + current.reserved_this_cycle
        if new_total < committed:
            raise Conflict(
                'total_gpu_hours_per_month 不能低于用户已使用与已预留额度之和：'
                f'new_total={new_total} committed={committed}'
            )
    changes = {
        name: value for name, value in {
            'total_gpu_hours_per_month': new_total, **normalized,
        }.items() if value is not unchanged
    }
    try:
        _previous, updated = repository.update_user_pool(
            user_id=int(target_user_id), changes=changes, actor_user_id=actor.user_id,
        )
    except PluginConflictError as exc:
        raise Conflict('用户资源池已被其他请求修改，请重试') from exc
    return _pool_result(updated)


def list_user_pools(
    actor: ActorContext, *, page: int = 1, page_size: int = 50, search: str = '',
) -> dict:
    """分页列出用户资源池（仅系统管理员）；支持用户名/用户 ID 过滤与用量状态。"""
    facade._require_actor(actor)
    if not actor.is_superuser:
        raise IDORError('需要超级管理员权限')
    rows, total = repo().user_pool_page(page=page, page_size=page_size)
    usernames = facade._username_map(row.user_id for row in rows)
    items = []
    for row in rows:
        status = facade._pool_quota_status(
            row.total_gpu_hours_per_month, row.used_this_cycle, row.reserved_this_cycle,
        )
        item = _pool_result(row)
        item.update({
            'username': usernames.get(row.user_id, ''),
            'remaining_this_cycle': (
                str(status['remaining']) if status['remaining'] is not None else None
            ),
            'over_quota': status['over_quota'],
            'near_exhausted': status['near_exhausted'],
            'usage_ratio': status['usage_ratio'],
            'last_reset_at': row.last_reset_at.isoformat() if row.last_reset_at else None,
        })
        items.append(item)
    if search:
        needle = str(search).strip().lower()
        items = [
            item for item in items
            if needle in str(item['username']).lower() or needle in str(item['user_id'])
        ]
        total = len(items)
    return {'items': items, 'page': page, 'page_size': page_size, 'total': total}


def get_user_pool_status(actor: ActorContext, target_user_id: int) -> dict:
    """查看用户资源池状态：超管可看任意用户，普通用户仅限本人；未配置返回零值视图。"""
    facade._require_actor(actor)
    if not actor.is_superuser and int(target_user_id) != actor.user_id:
        raise IDORError('无权查看其他用户的资源池')
    pool = repo().user_pool(int(target_user_id))
    if pool is None:
        result = {
            'user_id': int(target_user_id), 'configured': False, 'total_gpu_hours_per_month': '0',
            'used_this_cycle': '0', 'reserved_this_cycle': '0',
            'remaining_this_cycle': '0', 'unlimited': False, 'over_quota': False,
            'near_exhausted': True, 'usage_ratio': '1.0000', 'last_reset_at': None,
        }
        result.update(facade._empty_user_pool_limits())
        return result
    status = facade._pool_quota_status(
        pool.total_gpu_hours_per_month, pool.used_this_cycle, pool.reserved_this_cycle,
    )
    result = _pool_result(pool)
    result.update({
        'configured': True,
        'username': facade._username_for_user_id(pool.user_id),
        'remaining_this_cycle': (
            str(status['remaining']) if status['remaining'] is not None else None
        ),
        'over_quota': status['over_quota'], 'near_exhausted': status['near_exhausted'],
        'usage_ratio': status['usage_ratio'],
        'last_reset_at': pool.last_reset_at.isoformat() if pool.last_reset_at else None,
    })
    return result


def reset_user_pool_cycle(actor: ActorContext, *, target_user_id: int) -> dict:
    """手动重置用户月度用量（仅系统管理员）：用量清零、预留保留并落审计。"""
    facade._require_actor(actor)
    if not actor.is_superuser:
        raise IDORError('需要超级管理员权限')
    repository = repo()
    pool = repository.user_pool(int(target_user_id))
    if pool is None:
        raise IDORError(f'用户 {target_user_id} 无资源池')
    reset_at = system_now()
    try:
        updated = repository.reset_user_pool(
            pool=pool, reset_at=reset_at, trigger='manual', actor_user_id=actor.user_id,
            cycle_start=None,
        )
    except PluginConflictError as exc:
        raise Conflict('用户资源池已被其他请求修改，请重试') from exc
    facade._emit_pool_audit(
        'training.user_pool.cycle_reset', actor,
        f'管理员 {actor.user_id} 手动重置用户 {int(target_user_id)} 月度用量：'
        f'used={pool.used_this_cycle} -> 0，reserved={pool.reserved_this_cycle} 保留',
    )
    result = _pool_result(updated)
    result['last_reset_at'] = (
        updated.last_reset_at.isoformat() if updated.last_reset_at else None
    )
    return result


def auto_reset_expired_user_pools(payload: Mapping[str, object] | None = None) -> dict:
    """Worker 任务：批量重置跨月过期用户池的月度用量，返回重置计数。"""
    if payload is not None:
        if not isinstance(payload, Mapping):
            raise ValidationError('worker payload 必须是对象')
        if payload:
            raise ValidationError(
                f'worker payload 包含未知字段: {", ".join(sorted(payload))}'
            )
    now = system_now()
    cycle_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    repository = repo()
    pools = repository.stale_user_pools(cycle_start)
    try:
        count = repository.reset_user_pools_batch(
            pools=pools, reset_at=now, cycle_start=cycle_start,
        )
    except PluginConflictError as exc:
        raise Conflict('用户资源池重置发生并发冲突，请重试') from exc
    return {'reset_count': count, 'cycle_start': cycle_start.isoformat()}


def list_user_pool_reset_records(
    actor: ActorContext, *, target_user_id: int | None = None,
    page: int = 1, page_size: int = 50,
) -> dict:
    """分页列出用户池重置记录：超管可查任意用户，普通用户仅本人。"""
    facade._require_actor(actor)
    if not actor.is_superuser:
        target_user_id = actor.user_id
    rows, total = repo().reset_records_page(
        user_id=target_user_id, page=page, page_size=page_size,
    )
    return {
        'items': [{
            'id': row.id, 'user_id': row.user_id, 'trigger': row.trigger,
            'reset_at': row.reset_at.isoformat() if row.reset_at else None,
            'cycle_start': row.cycle_start.isoformat() if row.cycle_start else None,
            'previous_used_this_cycle': str(row.previous_used_this_cycle),
            'previous_reserved_this_cycle': str(row.previous_reserved_this_cycle),
            'admin_user_id': row.admin_user_id,
        } for row in rows],
        'page': page, 'page_size': page_size, 'total': total,
    }


__all__ = (
    'add_member', 'auto_reset_expired_user_pools', 'create_project', 'delete_project',
    'get_project_for_user', 'get_user_pool_status', 'list_member_candidates',
    'list_members', 'list_projects_for_user', 'list_projects_page', 'list_user_pools',
    'list_user_pool_reset_records', 'preview_project_pool_update', 'project_access_summary',
    'remove_member', 'reset_user_pool_cycle', 'transfer_budget_source',
    'update_member_role', 'update_project_meta', 'update_project_pool', 'update_user_pool',
)
