"""统一训练时间线服务。

将来自不同来源的训练事件聚合到 ``TrainingUnifiedTimelineEvent``：
- ``sdk`` — TrackingRun 生命周期、参数/指标批次、artifact 上传
- ``tensorboard`` — event 文件上传、HParams 解析、Profiler 摘要
- ``runner`` — prepare/launch/log chunk/state changed/artifact ready
- ``scheduler`` — queued/allocated/dispatched/released
- ``telemetry`` — GPU/CPU/内存/IO 异常摘要
- ``checkpoint`` — checkpoint created/latest/best

设计要点：
- 所有事件使用 ``source_key`` 幂等去重，重复提交不产生重复行。
- 查询支持按 ``source`` 过滤、按 ``wall_time`` 排序、按 step 对齐。
- 写入不依赖外部 IO，仅做 DB 插入；事务边界为单次写入。
- 物化 worker 从 ``JobOutboxEvent`` 投影到统一事件，便于跨作业视图。
"""
from __future__ import annotations

from datetime import datetime, timezone as dt_tz
from typing import Mapping
from uuid import UUID

from src.plugin_sdk import Log

from ..dtos import ActorContext
from ..exceptions import IDORError, ValidationError
from ..repositories.project_access import ProjectAccessRepository
from ..repositories.unified_timeline import UnifiedTimelineRecord, UnifiedTimelineRepository
from ._auth import _assert_actor_authorized


UNIFIED_TIMELINE_SOURCES = frozenset({
    'sdk', 'tensorboard', 'runner', 'scheduler', 'telemetry', 'checkpoint',
})
UNIFIED_TIMELINE_STATUSES = frozenset({'info', 'success', 'warning', 'error', 'critical'})

DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 500


_EVENT_TYPE_TO_SOURCE: dict[tuple[str, str], str] = {}

_PREFIX_TO_SOURCE = (
    ('runner.', 'runner'),
    ('scheduler.', 'scheduler'),
    ('training.observed.scheduler.', 'scheduler'),
    ('training.observed.runner.', 'runner'),
    ('training.observed.telemetry.', 'telemetry'),
    ('training.tensorboard.', 'tensorboard'),
    ('training.tracking.', 'sdk'),
    ('training.checkpoint.', 'checkpoint'),
)


def _resolve_source(event_type: str, default: str = 'sdk') -> str:
    """根据 event_type 前缀解析来源。"""
    text = str(event_type or '').strip().lower()
    if not text:
        return default
    for prefix, source in _PREFIX_TO_SOURCE:
        if text.startswith(prefix):
            return source
    return default


def _now() -> datetime:
    """返回当前 UTC-aware 时间。"""
    return datetime.now(dt_tz.utc)


def _uuid(value: object) -> str:
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError, AttributeError):
        return ""


def _repository() -> UnifiedTimelineRepository:
    from .. import _get_plugin

    return UnifiedTimelineRepository(_get_plugin().ctx.data)


def _normalize_wall_time(value: object) -> datetime | None:
    """解析 wall_time，返回可安全入库的 aware datetime。"""
    if value is None or value == '':
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=dt_tz.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=dt_tz.utc)
    if isinstance(value, str):
        text = value.replace('Z', '+00:00')
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=dt_tz.utc)
    return None


def record_unified_event(
    *,
    project_id: str,
    run_id: str | None = None,
    job_id: str | None = None,
    experiment_id: str | None = None,
    source: str,
    event_type: str,
    label: str = '',
    status: str = 'info',
    step: int | None = None,
    node_uuid: str = '',
    rank: int | None = None,
    wall_time: object | None = None,
    actor_name: str = '',
    summary: str = '',
    payload: Mapping[str, object] | None = None,
    source_key: str | None = None,
) -> dict[str, object]:
    """幂等记录统一时间线事件。

    若 ``source_key`` 已存在，则不重复写入。
    Returns: ``{'event_id': str, 'created': bool}``。
    """
    project_uuid = _uuid(project_id)
    if not project_uuid:
        raise ValidationError('project_id 不能为空')
    if source not in UNIFIED_TIMELINE_SOURCES:
        raise ValidationError(f'非法 source: {source}')
    if status not in UNIFIED_TIMELINE_STATUSES:
        raise ValidationError(f'非法 status: {status}')
    if not event_type or len(event_type) > 100:
        raise ValidationError('event_type 必填且长度不能超过 100')
    safe_node_uuid = str(node_uuid or '').strip()
    if len(safe_node_uuid) > 64:
        raise ValidationError('node_uuid 长度不能超过 64')
    if rank is not None and (isinstance(rank, bool) or int(rank) < 0):
        raise ValidationError('rank 必须是非负整数')
    safe_rank = int(rank) if rank is not None else None

    run_uuid = _uuid(run_id) if run_id else None
    job_uuid = _uuid(job_id) if job_id else None
    exp_uuid = _uuid(experiment_id) if experiment_id else None

    if not run_uuid and not job_uuid:
        raise ValidationError('run_id 与 job_id 至少提供一个')

    final_wall_time = _normalize_wall_time(wall_time) or _now()
    final_source_key = str(source_key or '').strip()
    if not final_source_key:
        scope = run_uuid or job_uuid
        final_source_key = (
            f'{source}:{event_type}:{scope}:{int(step or 0)}:'
            f'{safe_node_uuid}:{safe_rank if safe_rank is not None else ""}:{final_wall_time.isoformat()}'
        )
    if len(final_source_key) > 200:
        final_source_key = final_source_key[:200]

    payload_json = dict(payload or {}) if isinstance(payload, Mapping) else {}

    row = _repository().create({
        'run_id': run_uuid,
        'job_id': job_uuid,
        'project_id': project_uuid, 'experiment_id': exp_uuid, 'source': source,
        'event_type': event_type[:100], 'label': str(label or '')[:200], 'status': status,
        'step': int(step) if step is not None else None, 'node_uuid': safe_node_uuid,
        'rank': safe_rank, 'wall_time': final_wall_time, 'actor': str(actor_name or '')[:120],
        'summary': str(summary or ''), 'payload_json': payload_json,
    }, source_key=final_source_key)
    return {'event_id': row.id, 'created': row.created}


def _authorize_project(actor: ActorContext, project_id: object) -> None:
    """校验 actor 对项目的访问权。"""
    is_service = _assert_actor_authorized(actor)
    if is_service or actor.is_superuser:
        return
    try:
        from .. import _get_plugin

        ProjectAccessRepository(_get_plugin().ctx.data).require_member(
            str(project_id), user_id=actor.user_id,
        )
    except PermissionError as exc:
        raise IDORError('不是项目成员') from exc


def _event_to_response(row: UnifiedTimelineRecord) -> dict[str, object]:
    """序列化统一事件行为响应字典。"""
    wall_time = row.wall_time
    return {
        'id': row.id, 'run_id': row.run_id, 'job_id': row.job_id,
        'project_id': row.project_id, 'experiment_id': row.experiment_id,
        'source': str(row.source or ''),
        'event_type': str(row.event_type or ''),
        'label': str(row.label or ''),
        'status': str(row.status or ''),
        'step': row.step,
        'node_uuid': str(row.node_uuid or ''),
        'rank': row.rank,
        'wall_time': wall_time.isoformat() if wall_time else None,
        'actor': str(row.actor or ''),
        'summary': str(row.summary or ''),
        'payload': dict(row.payload),
        'created_at': row.created_at.isoformat() if row.created_at else None,
    }


def list_unified_timeline(
    actor: ActorContext,
    *,
    project_id: str,
    run_id: str | None = None,
    job_id: str | None = None,
    experiment_id: str | None = None,
    source: str | None = None,
    event_type: str | None = None,
    status: str | None = None,
    node_uuid: str | None = None,
    rank: int | None = None,
    limit: int = DEFAULT_PAGE_SIZE,
    cursor_wall_time: str | None = None,
) -> dict[str, object]:
    """查询统一时间线。

    支持按 source/event_type/status 过滤，按 wall_time 升序分页。
    Returns: ``{'events': list, 'next_cursor': str | None, 'total': int}``。
    """
    project_uuid = _uuid(project_id)
    if not project_uuid:
        raise ValidationError('project_id 不能为空')
    _authorize_project(actor, project_uuid)

    if source and source not in UNIFIED_TIMELINE_SOURCES:
        raise ValidationError(f'非法 source: {source}')
    if status and status not in UNIFIED_TIMELINE_STATUSES:
        raise ValidationError(f'非法 status: {status}')
    if node_uuid is not None and len(str(node_uuid)) > 64:
        raise ValidationError('node_uuid 长度不能超过 64')
    if rank is not None and (isinstance(rank, bool) or int(rank) < 0):
        raise ValidationError('rank 必须是非负整数')

    page_size = max(1, min(int(limit or DEFAULT_PAGE_SIZE), MAX_PAGE_SIZE))

    repository = _repository()
    filters = repository.filters(
        project_uuid, run_id=_uuid(run_id) if run_id else None,
        job_id=_uuid(job_id) if job_id else None,
        experiment_id=_uuid(experiment_id) if experiment_id else None,
        source=source, event_type=event_type, status=status,
        node_uuid=str(node_uuid) if node_uuid else None, rank=rank,
        cursor_wall_time=_normalize_wall_time(cursor_wall_time) if cursor_wall_time else None,
    )
    page = repository.list(filters, limit=page_size)
    rows = page.records
    next_cursor = None
    if page.total > len(rows) and rows:
        next_cursor = rows[-1].wall_time.isoformat() if rows[-1].wall_time else None

    return {
        'events': [_event_to_response(row) for row in rows],
        'next_cursor': next_cursor,
        'total': page.total,
    }


def get_unified_timeline_summary(
    actor: ActorContext,
    *,
    project_id: str,
    run_id: str | None = None,
    job_id: str | None = None,
    node_uuid: str | None = None,
    rank: int | None = None,
) -> dict[str, object]:
    """返回时间线来源分布、状态分布与时间范围摘要。"""
    project_uuid = _uuid(project_id)
    if not project_uuid:
        raise ValidationError('project_id 不能为空')
    _authorize_project(actor, project_uuid)

    repository = _repository()
    summary = repository.summary(repository.filters(
        project_uuid, run_id=_uuid(run_id) if run_id else None,
        job_id=_uuid(job_id) if job_id else None,
        node_uuid=str(node_uuid) if node_uuid else None, rank=rank,
    ))

    return {
        'total': summary.total, 'by_source': dict(summary.by_source),
        'by_status': dict(summary.by_status), 'node_uuids': list(summary.node_uuids),
        'ranks': list(summary.ranks),
        'first_wall_time': summary.first_wall_time.isoformat() if summary.first_wall_time else None,
        'last_wall_time': summary.last_wall_time.isoformat() if summary.last_wall_time else None,
    }


# 这些事件类型已在 materialize_job_observability 中作为 timeline item 被处理，
# 不再重复投影到统一时间线（避免双写）。
_DUPLICATED_EVENT_TYPES = frozenset({
    'training.job.timeline.recorded',
    'training.job.diagnosis.updated',
    'training.job.diagnosis.resolved',
})

_OUTBOX_STATE_LABELS: dict[str, str] = {
    'queued': '排队中',
    'pending_approval': '等待审批',
    'pending_approval_unavailable': '审批暂不可用',
    'blocked_no_runner': '等待可用运行环境',
    'allocating': '分配资源中',
    'scheduled': '已调度',
    'dispatching': '派发中',
    'running': '运行中',
    'completed': '已完成',
    'failed': '失败',
    'cancelled': '已取消',
    'preempted': '被抢占',
    'deleted': '已删除',
}


def _default_outbox_label(event_type: str, payload: Mapping[str, object]) -> str:
    """为 Outbox 投影事件生成可读中文标题，避免直接展示点分内部事件名。"""
    explicit = str(payload.get('label') or '').strip()
    if explicit:
        return explicit[:200]
    if event_type == 'training.job.submitted':
        return '任务已提交'
    if event_type == 'training.job.dispatch_committed.v3':
        return '已提交派发'
    if event_type == 'training.job.state_changed':
        new_state = str(payload.get('new_state') or '').strip()
        if new_state:
            return f'任务状态更新为{_OUTBOX_STATE_LABELS.get(new_state, new_state)}'
        return '任务状态已变更'
    if event_type == 'training.job.cancelled':
        return '任务已取消'
    if event_type == 'training.job.settled':
        return '资源用量核算完成'
    if event_type == 'training.archive.completed':
        return '归档清理完成'
    if event_type == 'training.archive.pending':
        return '等待归档清理'
    if event_type.startswith('training.observed.scheduler.gpu.allocated'):
        return '已分配计算资源'
    if event_type.startswith('training.observed.scheduler.job.dispatched'):
        return '已派发至运行节点'
    if event_type.startswith('training.observed.runner.exec.state_changed'):
        runner_state = str(payload.get('new_state') or payload.get('state') or '').strip()
        if runner_state:
            return f'运行环境状态更新：{_OUTBOX_STATE_LABELS.get(runner_state, runner_state)}'
        return '运行环境状态变更'
    if event_type == 'training.observed.runner.cleanup.completed':
        return '运行环境清理完成'
    if event_type == 'training.observed.runner.cleanup.failed':
        return '运行环境清理失败'
    if event_type == 'training.job.cleanup.replay.requested':
        return '已请求重新清理运行环境'
    return event_type[:200]


def _default_outbox_status(event_type: str, payload: Mapping[str, object]) -> str:
    """根据事件类型与载荷推断统一时间线状态级别。"""
    if event_type.endswith('.failed') or event_type == 'training.job.failed':
        return 'error'
    next_state = str(payload.get('new_state') or payload.get('state') or '').strip()
    if next_state == 'failed':
        return 'error'
    if event_type == 'training.job.cancelled' or next_state in ('cancelled', 'preempted'):
        return 'warning'
    if event_type in ('training.job.settled', 'training.observed.runner.cleanup.completed') or next_state == 'completed':
        return 'success'
    return 'info'


def materialize_unified_timeline_from_outbox(
    *,
    job_id: str,
    project_id: str,
    event_id: str | None = None,
    limit: int = 500,
) -> dict[str, object]:
    """从 ``JobOutboxEvent`` 投影统一时间线事件。

    ``event_id`` 存在时仅投影指定事件，供 Outbox 发布后增量消费；未提供时
    保留批量重建能力。幂等键 ``source_key`` 保证重复投影不产生重复行。
    """
    job_uuid = _uuid(job_id)
    project_uuid = _uuid(project_id)
    if not job_uuid or not project_uuid:
        return {'projected': 0, 'reason': 'missing_ids'}
    event_uuid = _uuid(event_id) if event_id is not None else ''
    if event_id is not None and not event_uuid:
        return {'projected': 0, 'reason': 'invalid_event_id'}

    events = _repository().list_outbox(
        job_id=job_uuid, project_id=project_uuid, event_id=event_uuid or None,
        limit=max(1, min(int(limit or 500), 500)),
        excluded_event_types=tuple(sorted(_DUPLICATED_EVENT_TYPES)),
    )

    created = 0
    skipped = 0
    for event in events:
        payload = dict(event.payload)

        event_type = event.event_type
        source = _resolve_source(event_type)
        wall_time = event.created_at
        source_key = f'outbox:{job_uuid}:{event_type}:{event.id}'

        raw_rank = payload.get('rank')
        rank = int(raw_rank) if isinstance(raw_rank, int) and not isinstance(raw_rank, bool) else None
        result = record_unified_event(
            project_id=project_uuid,
            job_id=job_uuid,
            source=source,
            event_type=event_type or 'unknown',
            label=_default_outbox_label(event_type or 'unknown', payload),
            status=_default_outbox_status(event_type or 'unknown', payload),
            node_uuid=str(payload.get('node_uuid') or ''),
            rank=rank,
            wall_time=wall_time,
            summary=str(
                payload.get('summary')
                or payload.get('error_summary')
                or payload.get('error_message')
                or (payload.get('failure_reason') if payload.get('new_state') == 'failed' else '')
                or ''
            )[:1000],
            payload=payload,
            source_key=source_key,
        )
        if result['created']:
            created += 1
        else:
            skipped += 1

    Log.debug(
        f'[training-core/unified-timeline] projected job={job_uuid} '
        f'created={created} skipped={skipped}'
    )
    return {'projected': created, 'skipped': skipped}


def materialize_unified_timeline_handler(payload: Mapping[str, object]) -> dict[str, object]:
    """worker handler：task_type=``training_core.materialize_unified_timeline``。"""
    data = dict(payload or {})
    job_id = str(data.get('job_id') or '').strip()
    project_id = str(data.get('project_id') or '').strip()
    if not job_id or not project_id:
        return {'projected': 0, 'reason': 'missing_ids'}
    return materialize_unified_timeline_from_outbox(
        job_id=job_id,
        project_id=project_id,
        limit=int(data.get('limit') or 500),
    )


__all__ = [
    'UNIFIED_TIMELINE_SOURCES',
    'UNIFIED_TIMELINE_STATUSES',
    'record_unified_event',
    'list_unified_timeline',
    'get_unified_timeline_summary',
    'materialize_unified_timeline_from_outbox',
    'materialize_unified_timeline_handler',
]
