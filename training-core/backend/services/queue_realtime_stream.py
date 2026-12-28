"""队列失效 SSE 流：仅授权用户可订阅；绝不透传任务/项目元数据。"""
from __future__ import annotations

from src.plugin_sdk import Log
from src.plugin_sdk.runtime import get_actor_user_id

from ..dtos import ActorContext
from ..exceptions import IDORError
from ..repositories.job_queries import JobQueryRepository
from ..repositories.project_management import ProjectManagementRepository
from ._auth import _assert_actor_authorized, _current_caller_plugin_id
from .view_realtime_stream import _canonical_uuid, _ensure_stream, _plugin

QUEUE_READ = 'plugin.training-core.training.scheduler.read'
ADMIN_STREAM = 'queue/admin-telemetry'
EVENT_TYPE = 'training.queue.updated'
QUEUE_DOMAIN_EVENTS = frozenset({
    'training.job.submitted', 'training.job.state_changed', 'training.job.settled',
    'training.job.cancel_requested', 'training.job.cancelled', 'training.job.archived',
    'training.job.reliable_exit.recorded', 'training.job.reliable_exit.compute_released',
})


def _user_stream(user_id: int) -> str:
    """构造普通用户专属的队列遥测流标识。"""
    return f'users/{int(user_id)}/queue-telemetry'


def issue_queue_telemetry_stream_ticket(actor: ActorContext) -> dict[str, object]:
    """为已授权调用方签发队列遥测 SSE 订阅票据。

    Args:
        actor: 调用方身份上下文。

    Returns:
        含 ``stream_id``、``url``、``expires_at`` 的票据字典。

    Raises:
        IDORError: 缺少有效用户身份或无队列读取权限。
    """
    _assert_actor_authorized(actor)
    if actor.user_id <= 0 or actor.is_service_actor:
        raise IDORError('缺少有效用户身份')
    plugin = _plugin()
    # The ticket issuer and live authorization both use the same route permission.
    if plugin.ctx.users.check_permission(user_id=actor.user_id, permissions=(QUEUE_READ,)).allowed is not True:
        raise IDORError('没有查看调度队列的权限')
    stream_id = ADMIN_STREAM if actor.is_superuser else _user_stream(actor.user_id)
    _ensure_stream(plugin, stream_id, owner_user_id=actor.user_id,
        metadata={'stream': 'queue'}, shared=bool(actor.is_superuser))
    ticket = plugin.host_issue_stream_subscription_ticket(stream_id, {'user_id': actor.user_id, 'is_superuser': bool(actor.is_superuser)})
    return {'stream_id': stream_id, 'url': str(ticket.url), 'expires_at': int(ticket.expires_at)}


def _authorize(*, user_id: int | None, admin: bool) -> dict[str, bool]:
    """校验当前调用方是否有权订阅用户队列流或管理员队列流。"""
    if _current_caller_plugin_id() != 'system':
        return {'allowed': False}
    current = get_actor_user_id(default=None)
    if type(current) is not int or current <= 0 or (not admin and (type(user_id) is not int or user_id != current)):
        return {'allowed': False}
    try:
        result = _plugin().ctx.users.check_permission(user_id=current, permissions=(QUEUE_READ,))
        allowed = result.allowed is True and (not admin or result.self_is_superuser is True)
        return {'allowed': allowed}
    except Exception:
        return {'allowed': False}


def authorize_queue_user_subscription(user_id: int) -> dict[str, bool]:
    """授权指定用户订阅其个人队列遥测流。"""
    return _authorize(user_id=user_id, admin=False)


def authorize_queue_admin_subscription() -> dict[str, bool]:
    """授权当前超管订阅管理员队列遥测流。"""
    return _authorize(user_id=None, admin=True)


def publish_queue_projects_update(project_ids, *, extra_user_ids=()) -> None:
    """仅向当前项目成员（及成员变更目标）推送失效事件。

    宿主对每批推送实时校验调度权限；管理员走独立流并要求当前
    超管授权。事件为不透明的失效通知而非队列增量，不维护订阅表
    写入竞争：只向既有流推送实际成员集合，忽略未注册流。

    Args:
        project_ids: 需要失效的项目 ID 集合。
        extra_user_ids: 额外推送的用户 ID（成员变更目标等）。
    """
    projects = {_canonical_uuid(project_id) for project_id in project_ids}
    projects.discard('')
    users = {uid for uid in extra_user_ids if type(uid) is int and uid > 0}
    if not projects and not users:
        return
    try:
        plugin = _plugin()
        repository = ProjectManagementRepository(plugin.ctx.data)
    except Exception:
        return
    for project in projects:
        try:
            # The management queue's visibility predicate is exact ProjectMember
            # membership, not owner inference or a previously cached admin role.
            users.update(member.user_id for member in repository.members(project))
        except Exception as exc:
            Log.debug(f'[training-core/queue-sse] membership lookup skipped: {type(exc).__name__}')
    for stream in (ADMIN_STREAM, *(_user_stream(uid) for uid in sorted(users))):
        try:
            plugin.host_push_realtime_event(stream, EVENT_TYPE, {'kind': 'queue'})
        except Exception:
            # A queue view has not opened this stream yet, or delivery is best effort.
            # Reconnect/initial-open always recover by pulling a fresh authorized snapshot.
            pass


def publish_queue_job_updates(job_ids) -> None:
    """按任务 ID 集合反查可见任务所属项目并推送队列失效事件。"""
    ids = tuple(sorted({_canonical_uuid(job_id) for job_id in job_ids} - {''}))
    if not ids:
        return
    try:
        jobs = JobQueryRepository(_plugin().ctx.data).visible_existing(ids)
        publish_queue_projects_update(job.project_id for job in jobs)
    except Exception as exc:
        Log.debug(f'[training-core/queue-sse] job invalidation skipped: {type(exc).__name__}')


def publish_queue_outbox_update(event_type: str, payload, *, project_id='', aggregate_id='') -> None:
    """按 outbox 事件类型路由到项目级、任务级或成员变更级失效推送。"""
    if event_type in QUEUE_DOMAIN_EVENTS:
        project = _canonical_uuid(payload.get('project_id') or project_id)
        if project:
            publish_queue_projects_update((project,))
        else:
            publish_queue_job_updates((payload.get('job_id') or aggregate_id,))
    elif event_type.startswith('training.project.member.'):
        project = _canonical_uuid(payload.get('project_id') or project_id or aggregate_id)
        target = payload.get('user_id')
        publish_queue_projects_update((project,), extra_user_ids=(target,))
    elif event_type.startswith(('training.project.deletion.', 'training.project.delete')):
        project = _canonical_uuid(payload.get('project_id') or project_id or aggregate_id)
        publish_queue_projects_update((project,), extra_user_ids=tuple(payload.get(k) for k in ('owner_user_id', 'requester_user_id', 'actor_user_id')))
