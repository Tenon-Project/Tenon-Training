"""训练通知偏好、Webhook 与事件扇出：告警生成、投递与扫描任务入口。"""
from __future__ import annotations

import uuid as uuid_mod
import json
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import datetime, time, timedelta, timezone
from typing import Mapping, Optional

from src.plugin_sdk.errors import PluginConflictError

from ..exceptions import NotFound, ValidationError
from . import _common as _C
from . import notification_operations as _operations


WEBHOOK_TASK_TYPE = 'training_core.deliver_webhook'
BUDGET_ALERT_SCAN_TASK_TYPE = 'training_core.scan_budget_alerts'
JOB_STALL_ALERT_SCAN_TASK_TYPE = 'training_core.scan_job_stall_alerts'
RETRY_EXHAUSTION_ALERT_SCAN_TASK_TYPE = 'training_core.scan_retry_exhaustion_alerts'
ALERT_TYPES = {
    'job.submitted',
    'job.started',
    'job.completed',
    'job.failed',
    'job.cancelled',
    'job.settled',
    'job.diagnosis.updated',
    'job.no_logs',
    'job.metrics_stalled',
    'queue.wait_overdue',
    'gang.scheduling_failed',
    'gpu.low_utilization',
    'node.offline',
    'node.drained',
    'retry.exhausted',
    'budget.project_near_exhausted',
    'budget.project_over_committed',
    'budget.user_near_exhausted',
    'budget.user_over_quota',
}
CHANNELS = {'site', 'webhook'}
RECOVERABLE_ALERT_TYPES = {'gpu.low_utilization'}
ONE_SHOT_ALERT_TYPES = {'retry.exhausted', 'queue.wait_overdue', 'job.failed', 'node.offline'}
NEAR_EXHAUST_RATIO = Decimal('0.1')


def _utcnow() -> datetime:
    """返回当前 UTC 时间。"""
    return datetime.now(timezone.utc)


def _normalize_channels(channels) -> list[str]:
    """归一化通知渠道列表：去重、保序、缺省 site。"""
    values = ['site'] if channels in (None, '') else list(channels)
    out = []
    for item in values:
        channel = str(item or '').strip()
        if channel not in CHANNELS:
            raise ValidationError(f'不支持的通知渠道: {channel}')
        if channel not in out:
            out.append(channel)
    return out or ['site']


def _normalize_alert_types(alert_types) -> list[str]:
    """归一化告警类型列表：校验白名单并去重保序。"""
    if alert_types in (None, ''):
        return []
    out = []
    for item in list(alert_types):
        alert = str(item or '').strip()
        if alert not in ALERT_TYPES:
            raise ValidationError(f'不支持的告警类型: {alert}')
        if alert not in out:
            out.append(alert)
    return out


def _validate_webhook_url(url: str) -> str:
    """经宿主能力校验 Webhook URL；不可用或非法时抛 ValidationError。"""
    value = str(url or '').strip()
    plugin = _resolve_plugin()
    if plugin is None:
        raise ValidationError('Webhook 宿主能力不可用')
    try:
        return str(plugin.host_validate_webhook_url(value))
    except Exception as exc:
        raise ValidationError(f'webhook url 非法: {exc}') from exc


def _preference_to_response(row) -> dict:
    """把通知偏好行转换为 API 响应字典。"""
    return {
        'id': _C.to_uuid_str(row.id),
        'project_id': _C.to_uuid_str(row.project_id),
        'user_id': int(row.user_id),
        'enabled': bool(row.enabled),
        'channels': _json_list(row.channels_json, default=['site']),
        'alert_types': _json_list(row.alert_types_json),
        'quiet_hours': _json_dict(row.quiet_hours_json),
        'muted_until': row.muted_until.isoformat() if row.muted_until else None,
        'rate_limit_seconds': int(row.rate_limit_seconds or 300),
    }


def _webhook_to_response(row) -> dict:
    """把 Webhook 行转换为 API 响应字典。"""
    return {
        'id': _C.to_uuid_str(row.id),
        'project_id': _C.to_uuid_str(row.project_id),
        'name': row.name,
        'url': row.url,
        'events': _json_list(row.events_json),
        'enabled': bool(row.enabled),
        'created_by_id': int(row.created_by_id),
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'updated_at': row.updated_at.isoformat() if row.updated_at else None,
        'last_delivered_at': row.last_delivered_at.isoformat() if row.last_delivered_at else None,
        'last_error': row.last_error or '',
        'failure_count': int(row.failure_count or 0),
        'dlq_at': row.dlq_at.isoformat() if row.dlq_at else None,
    }


def _alert_to_response(row) -> dict:
    """把告警行转换为 API 响应字典。"""
    return {
        'id': _C.to_uuid_str(row.id),
        'project_id': _C.to_uuid_str(row.project_id),
        'job_id': _C.to_uuid_str(row.job_id) if row.job_id else None,
        'alert_type': str(row.alert_type or ''),
        'entity_id': str(row.entity_id or ''),
        'status': str(row.status or 'active'),
        'title': str(row.title or ''),
        'content': str(row.content or ''),
        'level': str(row.level or 'warning'),
        'payload': _json_dict(row.payload_json),
        'first_seen_at': row.first_seen_at.isoformat() if row.first_seen_at else None,
        'last_seen_at': row.last_seen_at.isoformat() if row.last_seen_at else None,
        'resolved_at': row.resolved_at.isoformat() if row.resolved_at else None,
    }


list_alert_projects = _operations.list_alert_projects
list_alerts = _operations.list_alerts
summarize_alerts = _operations.summarize_alerts
resolve_alert = _operations.resolve_alert
get_my_preferences = _operations.get_my_preferences
update_my_preferences = _operations.update_my_preferences


def _validate_quiet_hours(value: dict) -> None:
    """校验免打扰时段字段：仅允许 start/end 且为 HH:MM 格式。"""
    if not isinstance(value, dict):
        raise ValidationError('quiet_hours 必须是 JSON 对象')
    allowed = {'start', 'end'}
    unknown = set(value.keys()) - allowed
    if unknown:
        raise ValidationError(f'quiet_hours 包含未知字段: {sorted(unknown)}')
    for key in ('start', 'end'):
        raw = value.get(key)
        if raw in (None, ''):
            continue
        _parse_hhmm(str(raw), f'quiet_hours.{key}')


list_webhooks = _operations.list_webhooks
create_webhook = _operations.create_webhook
update_webhook = _operations.update_webhook
delete_webhook = _operations.delete_webhook


def notify_node_offline(node_uuid: str) -> None:
    """节点离线时为节点上每个活跃任务生成 GPU 设备状态变更告警。"""
    for project_id, job_id, name in _operations.repo().active_jobs_on_node(node_uuid):
        on_training_event('training.scheduler.gpu_device.state_changed', {
            'project_id': project_id, 'job_id': job_id, 'job_name': name,
            'node_uuid': node_uuid, 'state': 'offline', 'scope': 'node',
        })


def on_training_event(event_type: str, event_data) -> dict:
    """训练域事件入口：把事件映射为告警后按偏好分发。

    Args:
        event_type: 事件类型。
        event_data: 事件载荷。

    Returns:
        含 notified / webhooks_enqueued / skipped 的计数结果。
    """
    payload = _hydrate_job_display_name(_event_payload(event_data))
    alert = _alert_from_event(event_type, payload)
    if alert is None:
        return {'notified': 0, 'webhooks_enqueued': 0, 'skipped': True}
    return _dispatch_alert(
        alert,
        entity_id=str(alert.get('entity_id') or alert.get('job_id') or alert['project_id']),
        resolved=bool(alert.get('resolved')),
    )


def _dispatch_alert(alert: dict, *, entity_id: str, resolved: bool = False) -> dict:
    """分发单条告警：按类型决定去重/恢复语义，再走站内与 Webhook 通道。

    Args:
        alert: 告警字典。
        entity_id: 告警实体键（去重维度）。
        resolved: 是否为恢复事件。

    Returns:
        含 notified / webhooks_enqueued / skipped / resolved 的计数结果。
    """
    if resolved:
        if not _resolve_alert_state(alert, entity_id=entity_id):
            return {'notified': 0, 'webhooks_enqueued': 0, 'skipped': True, 'resolved': False}
    elif alert['alert_type'] in ONE_SHOT_ALERT_TYPES:
        if not _record_alert_once(alert, entity_id=entity_id):
            return {'notified': 0, 'webhooks_enqueued': 0, 'skipped': True, 'resolved': False}
    elif alert['alert_type'] in RECOVERABLE_ALERT_TYPES:
        _record_alert_active(alert, entity_id=entity_id)
    notified = _send_site_notifications(alert, entity_id=entity_id)
    enqueued = _enqueue_webhooks(alert, entity_id=entity_id)
    return {
        'notified': notified,
        'webhooks_enqueued': enqueued,
        'skipped': False,
        'resolved': bool(resolved),
    }


def _record_alert_once(alert: dict, *, entity_id: str) -> bool:
    """持久化不可变的单次告警事实；返回是否为新记录。"""
    repository = _operations.repo()
    current = repository.alert_fact(
        str(alert['project_id']), str(alert['alert_type']), str(entity_id),
    )
    if current is not None:
        return False
    values = {
        'project_id': alert['project_id'],
        'job_id': _uuid_or_none(alert.get('job_id')),
        'alert_type': str(alert['alert_type']), 'entity_id': str(entity_id),
        'status': 'active',
        'title': str(alert.get('title') or '')[:200],
        'content': str(alert.get('content') or ''),
        'level': str(alert.get('level') or 'warning')[:16],
        'payload_json': dict(alert.get('payload') or {}) if alert['alert_type'] == 'retry.exhausted' else {
            key: value for key, value in (alert.get('payload') or {}).items()
            if key in {'project_id', 'job_id', 'node_uuid', 'accelerator_id', 'state', 'new_state',
                       'wait_seconds', 'threshold_seconds', 'retry_attempt', 'max_retry_attempts'}
        },
        'resolved_at': None,
    }
    try:
        repository.create_alert(
            values,
            idempotency_key=f"alert:{uuid_mod.uuid5(uuid_mod.NAMESPACE_URL, ':'.join((str(alert['project_id']), str(alert['alert_type']), str(entity_id))))}",
        )
    except PluginConflictError:
        return False
    return True


def _record_alert_active(alert: dict, *, entity_id: str) -> None:
    """记录可恢复告警：不存在则创建，存在则刷新 last_seen_at。"""
    repository = _operations.repo()
    now = _utcnow()
    values = {
        'project_id': alert['project_id'],
        'job_id': _uuid_or_none(alert.get('job_id')),
        'alert_type': str(alert['alert_type']), 'entity_id': str(entity_id),
        'status': 'active',
        'title': str(alert.get('title') or '')[:200],
        'content': str(alert.get('content') or ''),
        'level': str(alert.get('level') or 'warning')[:16],
        'payload_json': dict(alert.get('payload') or {}),
        'resolved_at': None,
    }
    current = repository.alert_fact(
        str(alert['project_id']), str(alert['alert_type']), str(entity_id),
    )
    try:
        if current is None:
            repository.create_alert(
                values,
                idempotency_key=f"alert:{uuid_mod.uuid5(uuid_mod.NAMESPACE_URL, ':'.join((str(alert['project_id']), str(alert['alert_type']), str(entity_id))))}",
            )
        else:
            values.pop('project_id')
            values.pop('alert_type')
            values.pop('entity_id')
            values['last_seen_at'] = now
            repository.update_alert(current, values)
    except PluginConflictError:
        current = repository.alert_fact(
            str(alert['project_id']), str(alert['alert_type']), str(entity_id),
        )
        if current is None:
            raise


def _resolve_alert_state(alert: dict, *, entity_id: str) -> bool:
    """把活跃告警置为已解决；返回是否实际发生状态变更。"""
    repository = _operations.repo()
    now = _utcnow()
    current = repository.alert_fact(
        str(alert['project_id']), str(alert['alert_type']), str(entity_id),
    )
    if current is None or current.status != 'active':
        return False
    repository.update_alert(current, {
        'job_id': _uuid_or_none(alert.get('job_id')), 'status': 'resolved',
        'title': str(alert.get('title') or '')[:200],
        'content': str(alert.get('content') or ''),
        'level': str(alert.get('level') or 'info')[:16],
        'payload_json': dict(alert.get('payload') or {}),
        'resolved_at': now, 'last_seen_at': now,
    })
    return True


def _uuid_or_none(value):
    """尽力解析 UUID；空或非法时返回 None。"""
    text = str(value or '').strip()
    if not text:
        return None
    try:
        return uuid_mod.UUID(text)
    except (TypeError, ValueError):
        return None


def _budget_source_user_id(project: object) -> Optional[int]:
    """安全读取项目预算源用户 ID，兼容历史脏数据。"""
    try:
        return int(project.budget_source_user_id)
    except (TypeError, ValueError):
        return None


def scan_budget_alerts(*, limit: int = 500) -> dict:
    """扫描项目/用户预算事实并扇出阈值告警。

    设计为在 worker/scheduler 任务中运行：只读扫描数据库，投递走
    与任务生命周期事件相同的项目通知偏好 / Webhook 通道。

    Args:
        limit: 单轮扫描的项目数上限。

    Returns:
        含 scanned_projects / alerts_emitted / notified /
        webhooks_enqueued / repaired_user_pool_fields 的计数结果。
    """
    repaired_user_pool_fields = 0
    repository = _operations.repo()
    projects = repository.projects_for_budget_scan(max(1, int(limit)))
    alerts = []
    for project in projects:
        alert = _budget_project_alert(project)
        if alert is not None:
            alerts.append((alert, alert['project_id']))

    budget_user_ids = sorted({
        user_id
        for project in projects
        for user_id in [_budget_source_user_id(project)]
        if user_id is not None
    })
    user_pools = repository.user_pools(tuple(budget_user_ids))
    for project in projects:
        budget_source_user_id = _budget_source_user_id(project)
        if budget_source_user_id is None:
            continue
        user_pool = user_pools.get(budget_source_user_id)
        alert = _budget_user_alert(project, user_pool)
        if alert is not None:
            alerts.append((alert, f"{alert['budget_source_user_id']}:{alert['alert_type']}"))

    notified = 0
    enqueued = 0
    emitted = 0
    for alert, entity_id in alerts:
        result = _dispatch_alert(alert, entity_id=str(entity_id))
        if not result.get('skipped'):
            emitted += 1
        notified += int(result.get('notified') or 0)
        enqueued += int(result.get('webhooks_enqueued') or 0)
    return {
        'scanned_projects': len(projects),
        'alerts_emitted': emitted,
        'notified': notified,
        'webhooks_enqueued': enqueued,
        'repaired_user_pool_fields': repaired_user_pool_fields,
    }


def scan_budget_alerts_handler(payload: Mapping[str, object]) -> dict:
    """调度任务入口：解析 limit（夹在 1..2000）后执行预算扫描。"""
    try:
        limit = int(dict(payload or {}).get('limit') or 500)
    except (TypeError, ValueError):
        limit = 500
    return scan_budget_alerts(limit=max(1, min(limit, 2000)))


def scan_job_stall_alerts(
    *,
    limit: int = 500,
    no_log_seconds: int = 900,
    metric_stall_seconds: int = 1800,
    min_runtime_seconds: int = 300,
) -> dict:
    """扫描运行中任务的可观测性停滞并扇出告警。

    扫描只读；投递、偏好过滤、Webhook 扇出与限速全部走既有
    通知通道。

    Args:
        limit: 单轮扫描的任务数上限。
        no_log_seconds: 判定无日志的秒数阈值。
        metric_stall_seconds: 判定指标停滞的秒数阈值。
        min_runtime_seconds: 只检查运行超过该秒数的任务。

    Returns:
        含 scanned_jobs / alerts_emitted / notified /
        webhooks_enqueued 的计数结果。
    """
    now = _utcnow()
    min_started_before = now - timedelta(seconds=max(60, int(min_runtime_seconds)))
    repository = _operations.repo()
    jobs = repository.running_jobs(
        started_before=min_started_before, limit=max(1, int(limit)),
    )
    job_ids = tuple(job.id for job in jobs)
    latest_logs = repository.latest_job_observations(
        job_ids, model='TrainingJobLogChunk',
    )
    latest_metrics = repository.latest_job_observations(
        job_ids, model='TrainingJobMetric',
    )

    alerts = []
    no_log_cutoff = now - timedelta(seconds=max(60, int(no_log_seconds)))
    metric_cutoff = now - timedelta(seconds=max(60, int(metric_stall_seconds)))
    for job in jobs:
        latest_log_at = latest_logs.get(job.id)
        latest_metric_at = latest_metrics.get(job.id)
        if latest_log_at is None or latest_log_at <= no_log_cutoff:
            alerts.append((_job_no_logs_alert(job, now=now, latest_log_at=latest_log_at), str(job.id)))
        if latest_metric_at is None or latest_metric_at <= metric_cutoff:
            alerts.append((_job_metrics_stalled_alert(job, now=now, latest_metric_at=latest_metric_at), str(job.id)))

    notified = 0
    enqueued = 0
    emitted = 0
    for alert, entity_id in alerts:
        result = _dispatch_alert(alert, entity_id=entity_id)
        if not result.get('skipped'):
            emitted += 1
        notified += int(result.get('notified') or 0)
        enqueued += int(result.get('webhooks_enqueued') or 0)
    return {
        'scanned_jobs': len(jobs),
        'alerts_emitted': emitted,
        'notified': notified,
        'webhooks_enqueued': enqueued,
    }


def scan_job_stall_alerts_handler(payload: Mapping[str, object]) -> dict:
    """调度任务入口：解析并夹取扫描阈值后执行任务停滞扫描。"""
    raw = dict(payload or {})
    def _bounded_int(key: str, default: int, minimum: int, maximum: int) -> int:
        """解析整数参数并夹取到 [minimum, maximum] 区间。"""
        try:
            value = int(raw.get(key) or default)
        except (TypeError, ValueError):
            value = default
        return max(minimum, min(value, maximum))

    return scan_job_stall_alerts(
        limit=_bounded_int('limit', 500, 1, 2000),
        no_log_seconds=_bounded_int('no_log_seconds', 900, 60, 86400),
        metric_stall_seconds=_bounded_int('metric_stall_seconds', 1800, 60, 86400),
        min_runtime_seconds=_bounded_int('min_runtime_seconds', 300, 60, 86400),
    )


def scan_retry_exhaustion_alerts(
    *,
    limit: int = 500,
    max_retry_attempts: int = 3,
    terminal_states: tuple[str, ...] = ('failed', 'cancelled', 'preempted'),
) -> dict:
    """扫描重试链已达上限的终态任务并扇出重试耗尽告警。"""
    threshold = max(1, int(max_retry_attempts))
    states = tuple(str(s) for s in terminal_states if str(s or '').strip())
    jobs = _operations.repo().retry_exhausted_jobs(
        threshold=threshold, states=states, limit=max(1, int(limit)),
    )

    notified = 0
    enqueued = 0
    emitted = 0
    for job in jobs:
        result = _dispatch_alert(_retry_exhausted_alert(job, max_retry_attempts=threshold), entity_id=str(job.id))
        if not result.get('skipped'):
            emitted += 1
        notified += int(result.get('notified') or 0)
        enqueued += int(result.get('webhooks_enqueued') or 0)
    return {
        'scanned_jobs': len(jobs),
        'alerts_emitted': emitted,
        'notified': notified,
        'webhooks_enqueued': enqueued,
    }


def scan_retry_exhaustion_alerts_handler(payload: Mapping[str, object]) -> dict:
    """调度任务入口：解析并夹取扫描参数后执行重试耗尽扫描。"""
    raw = dict(payload or {})

    def _bounded_int(key: str, default: int, minimum: int, maximum: int) -> int:
        """解析整数参数并夹取到 [minimum, maximum] 区间。"""
        try:
            value = int(raw.get(key) or default)
        except (TypeError, ValueError):
            value = default
        return max(minimum, min(value, maximum))

    return scan_retry_exhaustion_alerts(
        limit=_bounded_int('limit', 500, 1, 2000),
        max_retry_attempts=_bounded_int('max_retry_attempts', 3, 1, 100),
    )


def _budget_project_alert(project) -> Optional[dict]:
    """按项目预算池用量构造超额或即将耗尽告警；未触发返回 None。"""
    total = _C.to_decimal(project.pool_total_gpu_hours)
    used = _C.to_decimal(project.pool_used_gpu_hours)
    reserved = _C.to_decimal(project.pool_reserved_gpu_hours)
    committed = used + reserved
    remaining = total - committed
    if bool(project.over_committed) or remaining < 0:
        alert_type = 'budget.project_over_committed'
        title = '训练项目预算已超额'
        level = 'error'
        content = (
            f"训练项目 {project.name} 当前预算 {total} GPU·小时，"
            f"已使用 {used}、已预留 {reserved}，超出 {abs(remaining)}。"
        )
    elif total > 0 and remaining < (total * NEAR_EXHAUST_RATIO):
        alert_type = 'budget.project_near_exhausted'
        title = '训练项目预算即将耗尽'
        level = 'warning'
        content = (
            f"训练项目 {project.name} 剩余预算 {remaining} GPU·小时，"
            f"总额度 {total}，已使用 {used}、已预留 {reserved}。"
        )
    else:
        return None
    return {
        'alert_type': alert_type,
        'title': title,
        'content': content,
        'level': level,
        'project_id': _C.to_uuid_str(project.id),
        'job_id': '',
        'payload': {
            'project_id': _C.to_uuid_str(project.id),
            'project_name': project.name,
            'pool_total_gpu_hours': str(total),
            'pool_used_gpu_hours': str(used),
            'pool_reserved_gpu_hours': str(reserved),
            'remaining_gpu_hours': str(remaining),
            'over_committed': bool(project.over_committed),
        },
    }


def _seconds_since(now, value) -> Optional[int]:
    """计算距基准时间的非负秒数；输入缺失或不可解析时返回 None。"""
    if not value:
        return None
    try:
        return max(0, int((now - value).total_seconds()))
    except Exception:
        return None


def _job_no_logs_alert(job, *, now, latest_log_at) -> dict:
    """构造任务长时间无日志的告警字典。"""
    since = _seconds_since(now, latest_log_at or job.started_at)
    content = f"训练任务 {job.id} 已运行 {since or 0} 秒，未检测到新的日志分片。"
    return {
        'alert_type': 'job.no_logs',
        'title': '训练任务长时间无日志',
        'content': content,
        'level': 'warning',
        'project_id': _C.to_uuid_str(job.project_id),
        'job_id': _C.to_uuid_str(job.id),
        'payload': {
            'project_id': _C.to_uuid_str(job.project_id),
            'job_id': _C.to_uuid_str(job.id),
            'state': job.state,
            'started_at': job.started_at.isoformat() if job.started_at else None,
            'last_log_at': latest_log_at.isoformat() if latest_log_at else None,
            'seconds_since_log': since,
            'runner_kind': job.runner_kind or '',
            'runner_exec_handle': job.runner_exec_handle or '',
        },
    }


def _job_metrics_stalled_alert(job, *, now, latest_metric_at) -> dict:
    """构造任务训练指标长期未变化的告警字典。"""
    since = _seconds_since(now, latest_metric_at or job.started_at)
    content = f"训练任务 {job.id} 已运行 {since or 0} 秒，未检测到新的训练指标。"
    return {
        'alert_type': 'job.metrics_stalled',
        'title': '训练任务指标长期未变化',
        'content': content,
        'level': 'warning',
        'project_id': _C.to_uuid_str(job.project_id),
        'job_id': _C.to_uuid_str(job.id),
        'payload': {
            'project_id': _C.to_uuid_str(job.project_id),
            'job_id': _C.to_uuid_str(job.id),
            'state': job.state,
            'started_at': job.started_at.isoformat() if job.started_at else None,
            'last_metric_at': latest_metric_at.isoformat() if latest_metric_at else None,
            'seconds_since_metric': since,
            'runner_kind': job.runner_kind or '',
            'runner_exec_handle': job.runner_exec_handle or '',
        },
    }


def _retry_exhausted_alert(job, *, max_retry_attempts: int) -> dict:
    """构造任务重试耗尽的告警字典。"""
    content = (
        f"训练任务 {job.id} 已达到重试上限 {max_retry_attempts} 次，"
        f"当前状态为 {job.state}。"
    )
    return {
        'alert_type': 'retry.exhausted',
        'title': '训练任务重试已耗尽',
        'content': content,
        'level': 'error',
        'project_id': _C.to_uuid_str(job.project_id),
        'job_id': _C.to_uuid_str(job.id),
        'payload': {
            'project_id': _C.to_uuid_str(job.project_id),
            'job_id': _C.to_uuid_str(job.id),
            'parent_job_id': _C.to_uuid_str(job.parent_job_id) if job.parent_job_id else '',
            'derived_from_job_id': _C.to_uuid_str(job.derived_from_job_id) if job.derived_from_job_id else '',
            'state': job.state,
            'retry_attempt': int(job.retry_attempt or 0),
            'max_retry_attempts': int(max_retry_attempts),
            'state_changed_at': job.state_changed_at.isoformat() if job.state_changed_at else None,
            'runner_kind': job.runner_kind or '',
            'exit_code': job.exit_code,
        },
    }


def _budget_user_alert(project, user_pool) -> Optional[dict]:
    """按预算源用户的月度额度构造超额或即将耗尽告警；未触发返回 None。"""
    budget_source_user_id = _budget_source_user_id(project)
    if budget_source_user_id is None:
        return None
    if user_pool is None or user_pool.total_gpu_hours_per_month is None:
        return None
    total = _C.to_decimal(user_pool.total_gpu_hours_per_month)
    used = _C.to_decimal(user_pool.used_this_cycle)
    reserved = _C.to_decimal(user_pool.reserved_this_cycle)
    committed = used + reserved
    remaining = total - committed
    if remaining < 0:
        alert_type = 'budget.user_over_quota'
        title = '预算源用户额度已超额'
        level = 'error'
        content = (
            f"项目 {project.name} 的预算源用户 {budget_source_user_id} "
            f"月度额度 {total} GPU·小时，已使用 {used}、已预留 {reserved}，超出 {abs(remaining)}。"
        )
    elif total > 0 and remaining < (total * NEAR_EXHAUST_RATIO):
        alert_type = 'budget.user_near_exhausted'
        title = '预算源用户额度即将耗尽'
        level = 'warning'
        content = (
            f"项目 {project.name} 的预算源用户 {budget_source_user_id} "
            f"剩余额度 {remaining} GPU·小时，月度总额度 {total}。"
        )
    else:
        return None
    return {
        'alert_type': alert_type,
        'title': title,
        'content': content,
        'level': level,
        'project_id': _C.to_uuid_str(project.id),
        'job_id': '',
        'budget_source_user_id': budget_source_user_id,
        'payload': {
            'project_id': _C.to_uuid_str(project.id),
            'project_name': project.name,
            'budget_source_user_id': budget_source_user_id,
            'total_gpu_hours_per_month': str(total),
            'used_this_cycle': str(used),
            'reserved_this_cycle': str(reserved),
            'remaining_gpu_hours': str(remaining),
        },
    }


def _event_payload(event_data) -> dict:
    """把事件载荷归一化为字典；兼容 Mapping 与携带 data 属性的事件对象。"""
    if isinstance(event_data, Mapping):
        return dict(event_data)
    payload = event_data.data
    if isinstance(payload, Mapping):
        return dict(payload)
    return {}


def _hydrate_job_display_name(payload: Mapping[str, object]) -> dict:
    """补全任务显示名：优先载荷内 job_name，其次 entrypoint，最后回查仓库。"""
    enriched = dict(payload)
    if str(enriched.get('job_name') or '').strip():
        return enriched
    entrypoint = str(enriched.get('entrypoint') or '').strip()
    if entrypoint:
        enriched['job_name'] = entrypoint
        return enriched
    job_id = str(enriched.get('job_id') or '').strip()
    try:
        uuid_mod.UUID(job_id)
    except (TypeError, ValueError, AttributeError):
        return enriched
    entrypoint = _operations.repo().job_entrypoint(job_id)
    if entrypoint:
        enriched['job_name'] = entrypoint.strip() or '未命名任务'
    return enriched


def _format_gpu_hours(value: object, *, default: str = '?') -> str:
    """把 GPU·小时数值格式化为去掉尾零的定点文本；非法时返回默认值。"""
    if value in (None, ''):
        return default
    try:
        number = Decimal(str(value)).quantize(Decimal('0.000001'), rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        return default
    text = format(number, 'f').rstrip('0').rstrip('.')
    return text or '0'


def _job_display_reference(payload: Mapping[str, object]) -> str:
    """生成任务显示引用：名称加 UUID；缺名时用「未命名任务」。"""
    job_name = str(payload.get('job_name') or '').strip() or '未命名任务'
    job_id = str(payload.get('job_id') or '').strip()
    return f'{job_name}（UUID：{job_id}）' if job_id else job_name


def _alert_from_event(event_type: str, payload: Mapping[str, object]) -> Optional[dict]:
    """把训练域事件映射为告警字典；不识别或信息不全时返回 None。

    Args:
        event_type: 事件类型。
        payload: 事件载荷。

    Returns:
        告警字典（含 alert_type/title/content/level/payload），
        或 None 表示无需通知。
    """
    project_id = str(payload.get('project_id') or '')
    job_id = str(payload.get('job_id') or '')
    if not project_id or not job_id:
        return None
    if event_type == 'training.job.submitted':
        alert_type = 'job.submitted'
        title = '训练任务已提交'
        level = 'info'
    elif event_type == 'training.job.cancelled':
        alert_type = 'job.cancelled'
        title = '训练任务已取消'
        level = 'warning'
    elif event_type == 'training.job.settled':
        alert_type = 'job.settled'
        title = '训练任务已结算'
        level = 'info'
    elif event_type == 'training.job.diagnosis.updated':
        alert_type = 'job.diagnosis.updated'
        title = '训练任务诊断已更新'
        level = _diagnosis_alert_level(payload)
    elif event_type == 'training.job.state_changed':
        new_state = str(payload.get('new_state') or '')
        if new_state == 'running':
            alert_type, title, level = 'job.started', '训练任务已开始', 'info'
        elif new_state == 'completed':
            alert_type, title, level = 'job.completed', '训练任务已完成', 'success'
        elif new_state == 'failed':
            alert_type, title, level = 'job.failed', '训练任务失败', 'error'
        elif new_state in ('cancelled', 'preempted'):
            alert_type, title, level = 'job.cancelled', '训练任务已停止', 'warning'
        else:
            return None
    elif event_type == 'training.scheduler.queue.wait_overdue':
        alert_type = 'queue.wait_overdue'
        title = '训练任务排队时间过长'
        level = 'warning'
    elif event_type == 'training.scheduler.gang.scheduling_failed':
        alert_type = 'gang.scheduling_failed'
        title = 'Gang 调度失败'
        level = 'error'
    elif event_type == 'training.scheduler.gpu.low_utilization':
        alert_type = 'gpu.low_utilization'
        title = 'GPU 长时间低利用率'
        level = 'warning'
    elif event_type == 'training.scheduler.gpu.low_utilization_recovered':
        alert_type = 'gpu.low_utilization'
        title = 'GPU 利用率已恢复'
        level = 'info'
        payload = dict(payload)
        payload['resolved'] = True
    elif event_type == 'training.scheduler.gpu_device.state_changed':
        state = str(payload.get('state') or '')
        if state == 'offline':
            alert_type = 'node.offline'
            title = '训练节点或 GPU 离线'
            level = 'error'
        elif state == 'drain':
            alert_type = 'node.drained'
            title = '训练节点或 GPU 已排空'
            level = 'warning'
        else:
            return None
    elif event_type == 'training.job.auto_retry_exhausted':
        alert_type = 'retry.exhausted'
        title = '训练任务重试已耗尽'
        level = 'error'
    else:
        return None
    content = _alert_content(alert_type, payload)
    alert = {
        'alert_type': alert_type,
        'title': title,
        'content': content,
        'level': level,
        'project_id': project_id,
        'job_id': job_id,
        'payload': dict(payload),
    }
    if alert_type == 'node.offline' and payload.get('node_uuid'):
        alert['entity_id'] = f"{job_id}:{payload['node_uuid']}"
    if alert_type == 'gpu.low_utilization':
        alert['entity_id'] = str(payload.get('allocation_id') or job_id)
    if bool(payload.get('resolved')):
        alert['resolved'] = True
    return alert


def _alert_content(alert_type: str, payload: Mapping[str, object]) -> str:
    """按告警类型从载荷拼装中文告警正文。"""
    parts = [f'训练任务 {_job_display_reference(payload)}']
    if alert_type == 'job.submitted':
        parts.append(f"已提交，预估 {_format_gpu_hours(payload.get('estimated_gpu_hours'))} GPU·小时。")
    elif alert_type == 'job.started':
        parts.append('已进入运行状态。')
    elif alert_type == 'job.completed':
        parts.append('已完成。')
    elif alert_type == 'job.failed':
        parts.append('运行失败，请查看任务诊断和日志。')
    elif alert_type == 'job.cancelled':
        parts.append('已取消或停止。')
    elif alert_type == 'job.settled':
        parts.append(
            f"已结算，实际消耗 {_format_gpu_hours(payload.get('actual_gpu_hours'))} GPU·小时，"
            f"退还 {_format_gpu_hours(payload.get('refund_amount'), default='0')} GPU·小时。"
        )
    elif alert_type == 'job.diagnosis.updated':
        codes = payload.get('codes') if isinstance(payload.get('codes'), list) else []
        parts.append(
            f"诊断已更新，新增 {payload.get('created_count') or 0} 条、"
            f"更新 {payload.get('updated_count') or 0} 条、"
            f"解决 {payload.get('resolved_count') or 0} 条。"
        )
        if codes:
            parts.append(f" 当前诊断：{', '.join(str(code) for code in codes[:5])}。")
    elif alert_type == 'queue.wait_overdue':
        parts.append(
            f"排队等待 {payload.get('wait_seconds') or 0} 秒，"
            f"已超过阈值 {payload.get('threshold_seconds') or '?'} 秒。"
        )
    elif alert_type == 'gang.scheduling_failed':
        parts.append(
            f"Gang 调度失败，原因：{payload.get('reason') or 'unknown'}；"
            f"{payload.get('error') or ''}"
        )
    elif alert_type == 'gpu.low_utilization':
        if payload.get('resolved'):
            parts.append(
                f"关联设备 {payload.get('node_uuid') or '?'}"
                f"/{payload.get('accelerator_id') or '?'} 在最近 "
                f"{payload.get('window_seconds') or '?'} 秒平均利用率 "
                f"{payload.get('average_utilization') or 0}%，"
                f"已恢复到阈值 {payload.get('threshold') or '?'}% 以上。"
            )
        else:
            parts.append(
                f"关联设备 {payload.get('node_uuid') or '?'}"
                f"/{payload.get('accelerator_id') or '?'} 在最近 "
                f"{payload.get('window_seconds') or '?'} 秒平均利用率 "
                f"{payload.get('average_utilization') or 0}%，"
                f"低于阈值 {payload.get('threshold') or '?'}%。"
            )
    elif alert_type == 'node.offline' and payload.get('scope') == 'node':
        parts.append(f"所在节点 {payload.get('node_uuid')} 已离线。")
    elif alert_type in ('node.offline', 'node.drained'):
        parts.append(
            f"关联设备 {payload.get('node_uuid') or '?'}"
            f"/{payload.get('accelerator_id') or '?'} 状态变为 "
            f"{payload.get('state') or '?'}。"
        )
    elif alert_type == 'retry.exhausted':
        parts.append(
            f"已达到重试上限 {payload.get('max_retry_attempts') or '?'} 次，"
            f"当前状态为 {payload.get('state') or '?'}。"
        )
    return ''.join(parts)


def _diagnosis_alert_level(payload: Mapping[str, object]) -> str:
    """将诊断最高严重级别映射为站内通知级别。"""
    severity = str(payload.get('severity') or '').strip()
    if severity in ('critical', 'error'):
        return 'error'
    if severity == 'warning':
        return 'warning'
    return 'info'


# 站内通知跳转：按告警归属实体给出训练中心内的直接入口
_ALERT_JOB_TYPES = frozenset({
    'job.submitted', 'job.started', 'job.completed', 'job.failed', 'job.cancelled',
    'job.settled', 'job.diagnosis.updated', 'job.no_logs', 'job.metrics_stalled',
    'retry.exhausted', 'queue.wait_overdue', 'gang.scheduling_failed',
    'gpu.low_utilization',
})
# 节点工作台的真实前端路由（UUID 走 query，见 resolveNodeControlNodeUuid）
_NODE_CONTROL_ROUTE = '/node_manager/node?uuid='


def _alert_link_url(alert: Mapping[str, object]) -> str:
    """按告警类型生成站内跳转地址，无法定位实体时返回空串。

    按钮文案由前端按收件人语言渲染，发送端不固化任何语言文本。
    """
    alert_type = str(alert.get('alert_type') or '')
    payload = alert.get('payload') if isinstance(alert.get('payload'), Mapping) else {}
    job_id = str(alert.get('job_id') or payload.get('job_id') or '').strip()
    if alert_type in _ALERT_JOB_TYPES and job_id:
        return f'/plugins/training-core/jobs/{job_id}'
    node_uuid = str(payload.get('node_uuid') or '').strip()
    if node_uuid:
        return f'{_NODE_CONTROL_ROUTE}{node_uuid}'
    project_id = str(alert.get('project_id') or '').strip()
    if project_id:
        return f'/plugins/training-core/projects/{project_id}'
    return ''


def _send_site_notifications(alert: dict, *, entity_id: str) -> int:
    """向项目成员按偏好发送站内通知；返回实际送达人数。"""
    plugin = _resolve_plugin()
    if plugin is None:
        return 0
    from ..repositories.project_management import ProjectManagementRepository
    project_repository = ProjectManagementRepository(_operations._data())
    project = project_repository.project(str(alert['project_id']))
    if project is None:
        return 0
    member_ids = {member.user_id for member in project_repository.members(project.id)}
    member_ids.add(project.owner_user_id)
    if not member_ids:
        return 0
    prefs = {
        int(row.user_id): row
        for row in _operations.repo().preferences(str(alert['project_id']))
        if row.user_id in member_ids
    }
    sent = 0
    for user_id in sorted(member_ids):
        pref = prefs.get(user_id)
        if not _preference_allows(pref, alert['alert_type'], 'site'):
            continue
        rate_limit = int(pref.rate_limit_seconds or 300) if pref is not None else 300
        if not _rate_limit_acquire('site', alert['project_id'], user_id, alert['alert_type'], entity_id, rate_limit):
            continue
        try:
            message_fingerprint = uuid_mod.uuid5(
                uuid_mod.NAMESPACE_URL,
                '|'.join((
                    str(alert['project_id']),
                    str(user_id),
                    str(alert['alert_type']),
                    str(entity_id),
                    str(alert['title']),
                    str(alert['content']),
                    str(alert['level']),
                )),
            )
            result = plugin.host_send_notification(
                [user_id],
                alert['title'],
                alert['content'],
                alert['level'],
                idempotency_key=f"training-site:{message_fingerprint}",
                link_url=_alert_link_url(alert),
            )
            delivered = (
                int(result.delivered_count)
                if not isinstance(result, dict)
                else int(result.get('delivered_count') or 0)
            )
            if delivered > 0:
                sent += 1
        except Exception:
            continue
    return sent


def _preference_allows(pref, alert_type: str, channel: str) -> bool:
    """判断偏好是否允许该告警走指定渠道；pref 为 None 时仅放行 site。"""
    if pref is None:
        return channel == 'site'
    if not bool(pref.enabled):
        return False
    channels = set(_json_list(pref.channels_json, default=['site']))
    if channel not in channels:
        return False
    alert_types = set(_json_list(pref.alert_types_json))
    if alert_types and alert_type not in alert_types:
        return False
    if pref.muted_until and pref.muted_until > _utcnow():
        return False
    if _within_quiet_hours(_json_dict(pref.quiet_hours_json)):
        return False
    return True


def _parse_hhmm(value: str, field_name: str) -> time:
    """解析 HH:MM 文本为 time 对象；非法时抛 ValidationError。"""
    try:
        hour_s, minute_s = value.split(':', 1)
        hour = int(hour_s)
        minute = int(minute_s)
    except Exception as exc:
        raise ValidationError(f'{field_name} 必须是 HH:MM') from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValidationError(f'{field_name} 必须是 HH:MM')
    return time(hour=hour, minute=minute)


def _within_quiet_hours(value: Mapping[str, object]) -> bool:
    """判断本地当前时间是否处于免打扰时段（支持跨午夜区间）。"""
    start_raw = value.get('start') if isinstance(value, Mapping) else None
    end_raw = value.get('end') if isinstance(value, Mapping) else None
    if not start_raw or not end_raw:
        return False
    start = _parse_hhmm(str(start_raw), 'quiet_hours.start')
    end = _parse_hhmm(str(end_raw), 'quiet_hours.end')
    now_time = datetime.now().astimezone().time()
    if start <= end:
        return start <= now_time <= end
    return now_time >= start or now_time <= end


def _rate_limit_acquire(channel: str, project_id: str, user_id: int | str, alert_type: str, entity_id: str, ttl: int) -> bool:
    """按渠道/项目/收件人/告警/实体维度做 TTL 限速；缓存不可用时放行。"""
    from src.plugin_sdk.cache_namespace import CacheKey
    from src.plugin_sdk.runtime import get_context

    timeout = max(60, min(int(ttl), 86400))
    try:
        plugin = _resolve_plugin()
        try:
            context = plugin.context
        except (AttributeError, RuntimeError):
            context = get_context()
        return context.cache.namespace('notification_rate_limit').add(
            key=CacheKey({
                'channel': str(channel),
                'project_id': str(project_id),
                'recipient_id': str(user_id),
                'alert_type': str(alert_type),
                'entity_id': str(entity_id),
            }),
            value='1',
            ttl_seconds=timeout,
        )
    except (AttributeError, RuntimeError, TypeError, ValueError):
        pass
    return True


def _enqueue_webhooks(alert: dict, *, entity_id: str) -> int:
    """把告警入队到项目全部启用的 Webhook；返回入队数。"""
    webhooks = _operations.repo().webhooks(str(alert['project_id']), enabled=True)
    if not webhooks:
        return 0
    plugin = _resolve_plugin()
    if plugin is None:
        return 0
    enqueued = 0
    for webhook in webhooks:
        events = set(_json_list(webhook.events_json))
        if events and alert['alert_type'] not in events:
            continue
        if not _rate_limit_acquire('webhook', alert['project_id'], str(webhook.id), alert['alert_type'], entity_id, 300):
            continue
        payload = {
            'webhook_id': _C.to_uuid_str(webhook.id),
            'project_id': alert['project_id'],
            'alert_type': alert['alert_type'],
            'title': alert['title'],
            'content': alert['content'],
            'level': alert['level'],
            'job_id': alert.get('job_id') or '',
            'event_payload': alert.get('payload') or {},
        }
        try:
            plugin.host_enqueue_task(
                'default',
                WEBHOOK_TASK_TYPE,
                payload,
                idempotency_key=f"training-webhook:{webhook.id}:{alert['alert_type']}:{entity_id}",
            )
            enqueued += 1
        except Exception:
            continue
    return enqueued


def deliver_webhook_handler(payload: Mapping[str, object]) -> dict:
    """Webhook 投递任务入口：经宿主能力发送，失败时记录并安排重试。

    Args:
        payload: 含 webhook_id / project_id / 告警字段的投递载荷。

    Returns:
        含 delivered / status 等键的结果；跳过时含 skipped。
    """
    webhook_id = str(payload.get('webhook_id') or '')
    project_id = str(payload.get('project_id') or '')
    attempt = _bounded_attempt(payload.get('attempt'), default=1)
    max_attempts = _bounded_attempt(payload.get('max_attempts'), default=3)
    repository = _operations.repo()
    webhook = repository.webhook(project_id, webhook_id)
    if webhook is None or not webhook.enabled:
        return {'delivered': False, 'skipped': True}
    body = {
        'alert_type': payload.get('alert_type') or '',
        'title': payload.get('title') or '',
        'content': payload.get('content') or '',
        'level': payload.get('level') or 'info',
        'project_id': payload.get('project_id') or '',
        'job_id': payload.get('job_id') or '',
        'event_payload': payload.get('event_payload') or {},
    }
    plugin = _resolve_plugin()
    if plugin is None:
        return {'delivered': False, 'error': 'Webhook 宿主能力不可用'}
    try:
        result = plugin.host_deliver_webhook(
            webhook.url,
            body,
            headers={'X-Tenon-Plugin': 'training-core'},
            timeout_seconds=5.0,
        )
        delivered = bool(result.delivered if not isinstance(result, dict) else result.get('delivered'))
        status = int(result.status_code if not isinstance(result, dict) else result.get('status_code') or 0)
        error = str(result.error if not isinstance(result, dict) else result.get('error') or '')
        if delivered:
            repository.record_webhook_delivery(webhook, {
                'last_delivered_at': _utcnow(), 'last_error': '',
                'failure_count': 0, 'dlq_at': None,
            })
            return {'delivered': True, 'status': status, 'attempt': attempt}
        return _record_webhook_delivery_failure(
            webhook,
            payload,
            status=status,
            error=(error or f'HTTP {status}')[:500],
            attempt=attempt,
            max_attempts=max_attempts,
        )
    except Exception as exc:
        return _record_webhook_delivery_failure(
            webhook,
            payload,
            status=0,
            error=str(exc)[:500],
            attempt=attempt,
            max_attempts=max_attempts,
        )


def _record_webhook_delivery_failure(webhook, payload: Mapping[str, object], *, status: int, error: str, attempt: int, max_attempts: int) -> dict:
    """记录 Webhook 投递失败；未耗尽则重新入队重试，耗尽则写入 DLQ。"""
    next_attempt = attempt + 1
    exhausted = attempt >= max_attempts
    update = {
        'last_error': (f'DLQ: {error}' if exhausted else error)[:500],
        'failure_count': attempt,
    }
    if exhausted:
        update['dlq_at'] = _utcnow()
    repository = _operations.repo()
    webhook = repository.record_webhook_delivery(webhook, update)
    if exhausted:
        return {
            'delivered': False,
            'status': status,
            'error': update['last_error'],
            'attempt': attempt,
            'max_attempts': max_attempts,
            'dlq': True,
        }
    plugin = _resolve_plugin()
    if plugin is None:
        return {
            'delivered': False,
            'status': status,
            'error': error,
            'attempt': attempt,
            'max_attempts': max_attempts,
            'retry_enqueued': False,
        }
    retry_payload = dict(payload or {})
    retry_payload['attempt'] = next_attempt
    retry_payload['max_attempts'] = max_attempts
    retry_entity = str(retry_payload.get('job_id') or '')
    event_payload = retry_payload.get('event_payload')
    if retry_payload.get('alert_type') == 'node.offline' and isinstance(event_payload, Mapping) and event_payload.get('node_uuid'):
        retry_entity = f"{retry_entity}:{event_payload['node_uuid']}"
    try:
        plugin.host_enqueue_task(
            'default',
            WEBHOOK_TASK_TYPE,
            retry_payload,
            idempotency_key=f"training-webhook-retry:{webhook.id}:{retry_payload.get('alert_type') or ''}:{retry_entity}:{next_attempt}",
        )
    except Exception as exc:
        enqueue_error = str(exc)[:500]
        repository.record_webhook_delivery(
            webhook,
            {'last_error': f'{error}; retry enqueue failed: {enqueue_error}'[:500]},
        )
        return {
            'delivered': False,
            'status': status,
            'error': error,
            'attempt': attempt,
            'max_attempts': max_attempts,
            'retry_enqueued': False,
            'next_attempt': next_attempt,
            'enqueue_error': enqueue_error,
        }
    return {
        'delivered': False,
        'status': status,
        'error': error,
        'attempt': attempt,
        'max_attempts': max_attempts,
        'retry_enqueued': True,
        'next_attempt': next_attempt,
    }


def _bounded_attempt(value, *, default: int) -> int:
    """解析投递尝试次数并夹取到 1..10；非法时取默认值。"""
    try:
        raw = int(value or default)
    except (TypeError, ValueError):
        raw = default
    return max(1, min(raw, 10))


def _resolve_plugin():
    """尽力获取当前插件实例；不可用时返回 None。"""
    try:
        from .. import _get_plugin
        return _get_plugin()
    except Exception:
        return None


def _json_list(value, *, default=None) -> list:
    """把 JSON 字符串或集合解析为列表；非法或空时返回默认值。"""
    if value in (None, ''):
        return list(default or [])
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return list(default or [])
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return list(default or [])


def _json_dict(value, *, default=None) -> dict:
    """把 JSON 字符串或 Mapping 解析为字典；非法或空时返回默认值。"""
    if value in (None, ''):
        return dict(default or {})
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return dict(default or {})
    if isinstance(value, Mapping):
        return dict(value)
    return dict(default or {})


__all__ = (
    'ALERT_TYPES',
    'BUDGET_ALERT_SCAN_TASK_TYPE',
    'JOB_STALL_ALERT_SCAN_TASK_TYPE',
    'RETRY_EXHAUSTION_ALERT_SCAN_TASK_TYPE',
    'CHANNELS',
    'WEBHOOK_TASK_TYPE',
    'NotFound',
    'get_my_preferences',
    'update_my_preferences',
    'list_webhooks',
    'create_webhook',
    'update_webhook',
    'delete_webhook',
    'list_alerts',
    'summarize_alerts',
    'resolve_alert',
    'on_training_event',
    'scan_budget_alerts',
    'scan_budget_alerts_handler',
    'scan_job_stall_alerts',
    'scan_job_stall_alerts_handler',
    'scan_retry_exhaustion_alerts',
    'scan_retry_exhaustion_alerts_handler',
    'deliver_webhook_handler',
)
