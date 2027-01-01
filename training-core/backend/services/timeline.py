"""训练任务时间线与故障诊断读模型。

从任务事件流物化用户可读的生命周期阶段、诊断建议与故障条目，
并负责诊断的持久化、解决标记与 runner 清理重放的审批联动。
"""
from __future__ import annotations

import json
import hashlib
import re
import uuid as uuid_mod
from collections.abc import Sequence
from datetime import datetime, timezone as dt_tz
from typing import Mapping, Optional

from src.plugin_sdk import Log
from src.plugin_sdk.time import parse_datetime_value, system_now

from ..dtos import ActorContext
from ..exceptions import Conflict, IDORError, NotFound, ValidationError
from ..repositories.job_observability import JobObservabilityRepository, TimelineLogChunk
from ..repositories.project_access import ProjectAccessRepository
from ..repositories.project_authorization import ProjectAuthorizationRepository
from ..reliable_log_keys import is_guarded_key, parse_guarded_log_key
from ..timeline_visibility import TECHNICAL_EVENT_LABELS


# 诊断读取日志正文时每个分片的字节上限。故障原因在尾部，全量读取会把
# 对象存储 IO 放大到无谓的量级。
_LOG_TAIL_READ_BYTES = 4096

# 派发提交事件；dispatch_id 只在这里落库（TrainingJob 表不存该列）。
_DISPATCH_EVENT_TYPE = 'training.job.dispatch_committed.v3'


FAULT_PATTERNS: tuple[tuple[str, str, str, str, str], ...] = (
    (
        'cuda_oom',
        'GPU 显存不足',
        'error',
        'out of memory|cuda out of memory|cublas_status_alloc_failed',
        '训练过程中 GPU 显存耗尽（CUDA Out of Memory），导致进程中断。',
    ),
    (
        'nccl_timeout',
        '多卡通信超时',
        'error',
        'nccl.*timeout|watchdog caught collective operation timeout',
        '分布式训练节点或 GPU 之间的集合通信（NCCL）响应超时。',
    ),
    (
        'gpu_xid',
        'GPU 硬件或驱动异常',
        'error',
        'xid',
        '运行节点上报了 GPU 硬件或驱动错误（Xid）。',
    ),
    (
        'node_offline',
        '运行节点离线',
        'error',
        'node offline|node lost|节点离线|节点断开',
        '任务执行期间所在计算节点与控制面断开连接。',
    ),
    (
        'image_pull_failed',
        '容器镜像拉取失败',
        'error',
        'pull image|imagepull|manifest unknown|unauthorized.*registry|镜像拉取失败',
        '计算节点无法下载该任务所需的运行环境镜像。',
    ),
    (
        'pip_install_failed',
        'Python 依赖安装失败',
        'error',
        'pip install|could not find a version|no matching distribution|failed building wheel',
        '启动训练前安装 Python 依赖包时出错。',
    ),
    (
        'dataset_missing',
        '未找到数据集文件',
        'error',
        'dataset.*not found|数据集不存在|no such file.*dataset'
        '|filenotfounderror.*\\.(yaml|yml|json|jsonl|csv|txt|zip|tar|gz)'
        '|no such file or directory.*/(data|dataset|datasets)/',
        '训练环境内未能读取到指定的数据集目录或文件。',
    ),
    (
        'dataset_not_attached',
        '任务未绑定数据集',
        'error',
        'entries=\\[\\]|dataset_version_ids.*empty|no dataset version|未绑定数据集|数据集版本为空',
        '任务提交时没有选择数据集版本，训练脚本因此找不到任何输入数据。',
    ),
    (
        'code_not_attached',
        '任务未绑定代码快照',
        'error',
        "can't open file '//|no such file.*\\.py|未绑定代码镜像|代码快照不存在",
        '任务提交时没有可用的代码快照，训练脚本在容器内不存在。',
    ),
    (
        'disk_full',
        '节点磁盘空间不足',
        'error',
        'no space left|disk full|磁盘空间不足',
        '运行节点剩余存储空间不足，无法继续写入文件。',
    ),
    (
        'permission_denied',
        '文件或资源权限不足',
        'error',
        'permission denied|access denied|operation not permitted|权限不足',
        '训练进程访问工作目录、数据集或密钥时被拒绝。',
    ),
    (
        'container_exit',
        '运行容器或进程异常中断',
        'error',
        'container.*exit|process.*exit|non-zero exit|exited with code',
        '承载训练任务的容器或进程意外终止。',
    ),
)
MATERIALIZE_OBSERVABILITY_TASK_TYPE = 'training_core.materialize_job_observability'
OBSERVABILITY_EVENT_TYPES = frozenset({
    'training.job.timeline.recorded',
    'training.job.diagnosis.updated',
})
RUNNER_CLEANUP_REPLAY_PLUGINS = frozenset({
    'training-runner-docker',
    'training-runner-venv',
})


def _repository() -> JobObservabilityRepository:
    """构造任务可观测性仓储实例。"""
    from .. import _get_plugin

    return JobObservabilityRepository(_get_plugin().ctx.data)


def _visible_job(actor: ActorContext, job_id: str):
    """取操作者有权查看的任务（超管放行，其余须为项目成员）。"""
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    job = _repository().job(job_id)
    if job is None:
        raise NotFound('训练任务不存在')
    if not actor.is_superuser:
        try:
            from .. import _get_plugin
            ProjectAccessRepository(_get_plugin().ctx.data).require_member(
                job.project_id, user_id=actor.user_id,
            )
        except PermissionError as exc:
            raise IDORError('不是项目成员') from exc
    return job


def _require_project_admin(actor: ActorContext, project_id: object) -> None:
    """校验操作者是否具备当前训练项目的管理权限。"""
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    if actor.is_superuser:
        return
    from .. import _get_plugin
    if not ProjectAuthorizationRepository(_get_plugin().ctx.data).is_admin(
        str(project_id), user_id=actor.user_id,
    ):
        raise IDORError('需要项目管理员权限')


def _json_value(value, default):
    """安全解析 JSON 字段值；None/非法内容回退 default。"""
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str) and value:
        try:
            return json.loads(value)
        except Exception:
            return default
    return default


def _iso(value) -> Optional[str]:
    """datetime 转 ISO 字符串；空值返回 None。"""
    return value.isoformat() if value else None


def _duration_seconds(start, end) -> Optional[int]:
    """计算两个时间点的间隔秒数（非负）；任一侧非法返回 None。"""
    start_dt = _utc_dt(start)
    end_dt = _utc_dt(end)
    if start_dt is None or end_dt is None:
        return None
    try:
        return max(0, int((end_dt - start_dt).total_seconds()))
    except Exception:
        return None


def _user_actor_label(user_id: object) -> str:
    """把审计用户引用转换为可展示身份，禁止向 UI 暴露裸用户 ID。"""
    try:
        normalized_user_id = int(user_id)
    except (TypeError, ValueError):
        return '用户'
    try:
        from .identity import user_summary

        summary = user_summary(normalized_user_id)
    except Exception:
        return '用户'
    username = str(summary.get('username') or '').strip()
    display_name = str(summary.get('display_name') or '').strip()
    if display_name and display_name != str(normalized_user_id):
        if username and username not in display_name:
            return f'{display_name} (@{username})'
        return display_name
    if username:
        return f'@{username}'
    return '用户'


def _event_actor(payload: Mapping[str, object]) -> str:
    """从事件载荷推断操作者标签：优先插件标识，回退用户展示名。"""
    for key in ('caller_plugin_id', 'source_plugin', 'runner_plugin_id', 'actor', 'created_by_plugin'):
        value = payload.get(key)
        if value:
            return str(value)
    if payload.get('actor_user_id'):
        return _user_actor_label(payload.get('actor_user_id'))
    if payload.get('cancelled_by_user_id'):
        return _user_actor_label(payload.get('cancelled_by_user_id'))
    return ''


_JOB_STATE_LABELS: dict[str, str] = {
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


def _state_display_label(raw_state: object) -> str:
    """将内部任务状态枚举转换为面向用户的中文名称。"""
    key = str(raw_state or '').strip()
    if not key:
        return '未知状态'
    return _JOB_STATE_LABELS.get(key, key)


def _nonzero_exit_summary(exit_code: object) -> str:
    """根据进程退出码生成易读的异常原因说明。"""
    try:
        numeric = int(str(exit_code))
    except (TypeError, ValueError):
        return f'训练命令未正常完成，进程退出码为 {exit_code}。'
    if numeric == 137:
        return '训练进程被系统强制终止（退出码 137，通常因内存超限或收到 SIGKILL 信号）。'
    if numeric == 139:
        return '训练进程发生内存段错误并异常终止（退出码 139，SIGSEGV）。'
    if numeric == 143:
        return '训练进程收到终止信号后退出（退出码 143，SIGTERM）。'
    if numeric == 126:
        return '启动命令无执行权限（退出码 126，请检查脚本可执行权限）。'
    if numeric == 127:
        return '未找到启动命令或脚本（退出码 127，请检查入口命令路径）。'
    return f'训练命令未正常完成，进程退出码为 {numeric}。'


def _nonzero_exit_phase_note(exit_code: object) -> str:
    """生成阶段表格中简短可读的退出码说明。"""
    try:
        numeric = int(str(exit_code))
    except (TypeError, ValueError):
        return f'退出码 {exit_code}'
    if numeric == 137:
        return '退出码 137（进程被强制终止）'
    if numeric == 139:
        return '退出码 139（内存段错误）'
    if numeric == 143:
        return '退出码 143（收到终止信号）'
    if numeric == 126:
        return '退出码 126（无执行权限）'
    if numeric == 127:
        return '退出码 127（命令未找到）'
    return f'退出码 {numeric}'


def _event_error(payload: Mapping[str, object], *, is_error_event: bool = False) -> tuple[str, str]:
    """提取事件载荷中的错误信息，避免把正常状态值误当作错误码返回。"""
    raw_code = payload.get('error_code')
    if not raw_code and is_error_event:
        raw_code = payload.get('failure_type') or payload.get('reason') or payload.get('status')
    code = str(raw_code or '')
    summary = str(
        payload.get('error_summary')
        or payload.get('error_message')
        or (payload.get('failure_reason') if is_error_event else '')
        or (payload.get('message') if is_error_event else '')
        or payload.get('stderr_tail')
        or ''
    )
    return code[:100], summary[:1000]


def _event_to_timeline_item(event: object) -> dict[str, object]:
    """将任务观察事件转换为时间线条目字典。"""
    payload = _json_value(event.payload_json, {})
    status = _status_for_event(event.event_type, payload)
    is_error_event = status in ('error', 'failed', 'cancelled', 'preempted')
    error_code, error_summary = _event_error(
        payload if isinstance(payload, dict) else {},
        is_error_event=is_error_event,
    )
    if event.event_type in TECHNICAL_EVENT_LABELS:
        # 技术载荷可能含对象键与内部标识；用户时间线只使用
        # 有界的、结构化的投递事实。
        failures = int(event.failure_count or 0)
        dead = event.dead_lettered_at is not None
        if failures or dead:
            status = 'error' if dead or not event.published else 'completed'
            error_code = 'internal_event_delivery_failed'
            error_summary = f'内部记录投递曾失败 {failures} 次' if failures else '内部记录投递失败'
        else:
            state = payload.get('state') or payload.get('status') if isinstance(payload, dict) else None
            status = 'pending' if state == 'pending' else 'completed' if state == 'committed' or event.event_type.endswith('.committed') else 'recorded'
            error_code = error_summary = ''
    return {
        'phase': str(event.event_type),
        'label': _label_for_event(event.event_type, payload),
        'status': status,
        'started_at': _iso(event.created_at),
        'ended_at': _iso(event.created_at),
        'duration_seconds': 0,
        'actor': _event_actor(payload) if isinstance(payload, dict) and event.event_type not in TECHNICAL_EVENT_LABELS else '',
        'error_code': error_code,
        'error_summary': error_summary,
        'audit_event_id': str(event.id),
        'event_type': event.event_type,
    }


def _label_for_event(event_type: str, payload: object) -> str:
    """将领域事件类型映射为用户可读的阶段或事件名称。"""
    if event_type == 'training.job.submitted':
        return '任务提交'
    if event_type in TECHNICAL_EVENT_LABELS:
        return TECHNICAL_EVENT_LABELS[event_type]
    if event_type == 'training.job.reliable_exit.recorded':
        return '收尾中'
    if event_type == 'training.job.reliable_exit.compute_released':
        return '计算资源已释放'
    if event_type == 'training.job.dispatch_identity':
        return '确认派发身份'
    if event_type == 'training.job.dispatch_ledger.v1':
        phases = {'issued': '已发起派发', 'committed': '已提交派发', 'done': '派发完成',
                  'compensating': '正在回收派发资源', 'compensated': '派发资源已回收'}
        return phases.get(str(payload.get('phase') or '') if isinstance(payload, dict) else '', '派发记录')
    if event_type == _DISPATCH_EVENT_TYPE:
        return '任务派发完成'
    if event_type == 'training.job.auto_retry_created':
        return '已安排自动重试'
    if event_type == 'training.job.auto_retry_exhausted':
        return '自动重试次数已用尽'
    if event_type == 'training.job.cancel_requested':
        return '已请求取消任务'
    if event_type == 'training.job.cancel_cleanup_pending':
        return '等待确认取消后的资源清理'
    if event_type == 'training.job.cancel_cleanup_confirmed':
        return '已确认取消后的资源清理'
    if event_type == 'training.observed.scheduler.job.completed':
        return '调度任务结束'
    if event_type == 'training.observed.scheduler.job.failed':
        return '调度任务失败'
    if event_type == 'training.observed.scheduler.job.cancel_requested':
        return '调度收到取消请求'
    if event_type == 'training.job.archived':
        return '已从实验列表移除'
    if event_type == 'training.job.deleted':
        return '任务已删除'
    if event_type == 'training.job.state_changed':
        new_state = payload.get('new_state') if isinstance(payload, dict) else ''
        return f'状态更新：{_state_display_label(new_state)}'
    if event_type == 'training.job.cancelled':
        return '任务取消'
    if event_type == 'training.job.settled':
        return '资源核算'
    if event_type == 'training.archive.completed':
        return '归档清理'
    if event_type == 'training.archive.pending':
        return '等待归档'
    if event_type.startswith('training.observed.scheduler.gpu.allocated'):
        return '分配计算资源'
    if event_type.startswith('training.observed.scheduler.job.dispatched'):
        return '派发至节点'
    if event_type.startswith('training.observed.runner.exec.state_changed'):
        state = (payload.get('new_state') or payload.get('state')) if isinstance(payload, dict) else None
        names = {'preparing': '正在准备运行环境', 'ready': '运行环境就绪', 'launching': '正在启动进程',
                 'running': '训练进程运行中', 'completed': '训练进程结束', 'failed': '运行环境或进程失败',
                 'cancelled': '运行已取消', 'preempted': '运行被抢占', 'stopped': '运行已停止'}
        return names.get(str(state or ''), '运行环境状态变更')
    if event_type in ('training.observed.runner.cleanup.completed', 'training.observed.runner.cleanup.completed.verified'):
        return '环境清理完成'
    if event_type in ('training.observed.runner.cleanup.failed', 'training.observed.runner.cleanup.failed.verified'):
        return '清理失败'
    if event_type == 'training.job.diagnosis.resolved':
        return '诊断已处理'
    if event_type == 'training.job.cleanup.replay.requested':
        return '重新清理请求'
    return event_type


def _status_for_event(event_type: str, payload: object) -> str:
    """推断时间线事件的展示状态。"""
    if event_type.endswith('.failed') or event_type in ('training.job.failed', 'training.job.auto_retry_exhausted',
                                                        'training.observed.runner.cleanup.failed.verified'):
        return 'error'
    if event_type in ('training.job.cancel_requested', 'training.job.cancel_cleanup_pending',
                      'training.job.auto_retry_created', 'training.observed.scheduler.job.cancel_requested'):
        return 'pending'
    if event_type == 'training.job.cancelled':
        return 'cancelled'
    if event_type == 'training.job.settled':
        return 'completed'
    if isinstance(payload, dict):
        state = payload.get('new_state') or payload.get('state')
        if state in ('failed', 'cancelled', 'preempted'):
            return str(state)
        if (event_type == 'training.job.state_changed' or event_type.startswith('training.observed.runner.exec.state_changed')):
            if state in ('queued', 'pending_approval', 'scheduled'):
                return 'pending'
            if state in ('preparing', 'launching', 'allocating', 'dispatching', 'running'):
                return 'running'
    return 'completed'


_LOG_TAIL_FAULT_CODES = frozenset(code for code, *_ in FAULT_PATTERNS)


def _utc_dt(value: object) -> datetime | None:
    """将 datetime 或 ISO 时间统一归一化为 UTC-aware datetime（naive 统一按 UTC 解释，与 unified_timeline 一致）。"""
    if value is None or value == '':
        return None
    if isinstance(value, datetime):
        return value.astimezone(dt_tz.utc) if value.tzinfo is not None else value.replace(tzinfo=dt_tz.utc)
    if isinstance(value, str) and value.strip():
        text = value.strip().replace('Z', '+00:00')
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            parsed = parse_datetime_value(value)
        if isinstance(parsed, datetime):
            return parsed.astimezone(dt_tz.utc) if parsed.tzinfo is not None else parsed.replace(tzinfo=dt_tz.utc)
    return None


def _milestone_times_from_events(
    job: object,
    events: Sequence[object],
) -> tuple[datetime | None, datetime | None, datetime | None]:
    """从任务事件流提取当前周期的调度、环境初始化与结算时间。

    - 统一归一化为 UTC-aware datetime，避免 naive/aware 混用触发 TypeError；
    - 若任务发生过重新排队（requeue），仅采纳最近一次回到 ``queued`` 之后的调度与初始化事件，
      避免将二次排队等待误算入环境初始化耗时。
    """
    submitted = _utc_dt(job.submitted_at)
    started = _utc_dt(job.started_at)
    finished = _utc_dt(job.finished_at)
    upper = started or finished

    parsed_events: list[tuple[datetime, str, dict[str, object]]] = []
    for event in events:
        at = _utc_dt(event.created_at)
        if at is None:
            continue
        event_type = str(event.event_type or '')
        payload = _json_value(event.payload_json, {})
        if not isinstance(payload, dict):
            payload = {}
        parsed_events.append((at, event_type, payload))

    requeue_times = [
        at for at, event_type, payload in parsed_events
        if event_type == 'training.job.state_changed'
        and str(payload.get('new_state') or '') == 'queued'
        and str(payload.get('old_state') or '') != 'queued'
        and (submitted is None or at >= submitted)
        and (upper is None or at <= upper)
    ]
    cycle_lower = max(requeue_times) if requeue_times else submitted

    scheduling_candidates: list[datetime] = []
    initializing_candidates: list[datetime] = []
    settled_candidates: list[datetime] = []
    for at, event_type, payload in parsed_events:
        if event_type == 'training.job.settled' and (finished is None or at >= finished):
            settled_candidates.append(at)
        if cycle_lower is not None and at < cycle_lower:
            continue
        if upper is not None and at > upper:
            continue
        new_state = str(payload.get('new_state') or payload.get('state') or '')
        if (event_type == 'training.job.state_changed' and new_state == 'allocating') or event_type.startswith('training.observed.scheduler.gpu.allocated'):
            scheduling_candidates.append(at)
        elif (
            (event_type == 'training.job.state_changed' and new_state == 'dispatching')
            or event_type.startswith('training.observed.scheduler.job.dispatched')
            or (event_type.startswith('training.observed.runner.exec.state_changed') and new_state in ('preparing', 'ready', 'launching'))
        ):
            initializing_candidates.append(at)
    scheduling_at = min(scheduling_candidates) if scheduling_candidates else None
    initializing_at = min(initializing_candidates) if initializing_candidates else None
    settled_at = max(settled_candidates) if settled_candidates else None
    return scheduling_at, initializing_at, settled_at


def _base_phase_items(job: object, events: Sequence[object] = ()) -> list[dict[str, object]]:
    """根据训练任务主记录与里程碑事件构造核心生命周期阶段列表。"""
    scheduling_at, initializing_at, settled_at = _milestone_times_from_events(job, events)
    init_start = scheduling_at or initializing_at
    terminal_states = {'failed', 'cancelled', 'preempted', 'completed'}
    waiting_states = {'queued', 'pending_approval', 'pending_approval_unavailable', 'blocked_no_runner'}
    if scheduling_at or initializing_at or job.started_at:
        queue_end = scheduling_at or initializing_at or job.started_at
    elif job.state in terminal_states:
        queue_end = job.finished_at or job.state_changed_at
    elif job.state in waiting_states:
        queue_end = None
    else:
        queue_end = job.state_changed_at
    settle_end = settled_at or (job.finished_at if job.actual_gpu_hours is not None else None)
    phases: list[tuple[str, str, datetime | None, datetime | None]] = [
        ('submit', '任务提交', job.submitted_at, job.submitted_at),
        ('queue', '排队等待', job.submitted_at, queue_end),
    ]
    if init_start is not None:
        init_end = job.started_at or ((job.finished_at or job.state_changed_at) if job.state in terminal_states else None)
        phases.append(('initializing', '环境初始化', init_start, init_end))
    phases.extend([
        ('run', '训练运行', job.started_at, job.finished_at),
        ('settle', '资源核算', job.finished_at, settle_end),
    ])
    if job.state == 'failed':
        phases.append(('stop', '异常终止', job.finished_at or job.state_changed_at, job.finished_at or job.state_changed_at))
    out: list[dict[str, object]] = []
    for phase, label, start, end in phases:
        if not start:
            continue
        if end:
            status = 'completed'
        elif phase == 'settle' and job.state in terminal_states:
            status = 'pending'
        else:
            status = 'running'
        if phase == 'initializing' and not job.started_at and job.state == 'failed':
            status = 'error'
        elif phase == 'initializing' and not job.started_at and job.state in ('cancelled', 'preempted'):
            status = job.state
        elif phase == 'run' and job.state == 'failed':
            status = 'error'
        elif phase == 'run' and job.state in ('cancelled', 'preempted'):
            status = job.state
        elif phase == 'stop' and job.state == 'failed':
            status = 'failed'
        start_utc = _utc_dt(start)
        end_utc = _utc_dt(end)
        out.append({
            'phase': phase,
            'label': label,
            'status': status,
            'started_at': _iso(start_utc),
            'ended_at': _iso(end_utc),
            'duration_seconds': _duration_seconds(start_utc, end_utc),
            'actor': _user_actor_label(job.submitted_by_user_id) if phase == 'submit' else '',
            'error_code': '',
            'error_summary': _nonzero_exit_phase_note(job.exit_code) if phase == 'run' and job.state == 'failed' and job.exit_code is not None else '',
            'audit_event_id': '',
            'event_type': '',
        })
    return out


def _event_text(event: object) -> str:
    """提取用于故障特征匹配的事件文本。"""
    payload = _json_value(event.payload_json, {})
    if not isinstance(payload, dict):
        return str(payload)
    parts = [str(event.event_type)]
    for key in ('error_code', 'error_summary', 'error_message', 'message', 'reason', 'stderr_tail', 'stdout_tail', 'new_state'):
        value = payload.get(key)
        if value not in (None, ''):
            parts.append(str(value))
    return '\n'.join(parts)


def _dispatch_id_from_exec_handle(handle: object) -> str:
    """从 ``dispatch-<64hex>`` 执行句柄中提取 dispatch_id。"""
    text = str(handle or '').strip()
    if not text.startswith('dispatch-'):
        return ''
    candidate = text[len('dispatch-'):]
    if len(candidate) == 64 and all(ch in '0123456789abcdef' for ch in candidate):
        return candidate
    return ''


def _latest_dispatch_id(events: list[object], job: object | None = None) -> str:
    """从派发事件或任务执行句柄里取最近一次的 dispatch_id。

    ``training.job.dispatch_committed.v3`` 仅在 Runner 返回回执并提交后才落库；
    若派发在 Runner 侧进入 ``uncertain``，此时 ``ensure.v3`` 已将
    ``dispatch-<64hex>`` 写入 ``job.runner_exec_handle``，必须回退读取该句柄，
    否则管理面永远拿不到 dispatch_id，重置按钮不可达。
    """
    latest = ''
    for event in events:
        if str(event.event_type) != _DISPATCH_EVENT_TYPE:
            continue
        payload = _json_value(event.payload_json, {})
        if not isinstance(payload, dict):
            continue
        candidate = str(payload.get('dispatch_id') or '').strip()
        if len(candidate) == 64 and all(ch in '0123456789abcdef' for ch in candidate):
            latest = candidate
    if latest:
        return latest
    if job is not None:
        return _dispatch_id_from_exec_handle(job.runner_exec_handle)
    return ''


_DIAGNOSIS_REDACT_PATTERNS = (
    re.compile(r'(?i)\bBearer\s+\S+'),
    re.compile(r'(?i)\b(?:X-Amz-Signature|X-Amz-Credential|X-Amz-Security-Token)=[^&\s"\']+'),
    re.compile(r'(?i)\b(?:token|password|passwd|secret|apikey|api_key|sig|signature)=[^&\s"\']+'),
    re.compile(r'(https?://[^\s?"\']+)\?[^\s"\']+'),
)


def _redact_diagnostic_reason(reason: object) -> str:
    """对写入数据库诊断表的错误原因执行通用凭据与签名查询串脱敏。"""
    text = str(reason or '').strip()
    text = _DIAGNOSIS_REDACT_PATTERNS[0].sub('Bearer [REDACTED]', text)
    text = _DIAGNOSIS_REDACT_PATTERNS[1].sub('[REDACTED_QUERY]', text)
    text = _DIAGNOSIS_REDACT_PATTERNS[2].sub('[REDACTED_SECRET]', text)
    text = _DIAGNOSIS_REDACT_PATTERNS[3].sub(r'\1?[REDACTED]', text)
    return ''.join(
        ' ' if (ord(ch) < 32 or 127 <= ord(ch) <= 159) else ch
        for ch in text
    ).strip()[:400]


def record_dispatch_uncertain_diagnosis(
    *,
    job_id: str,
    project_id: str,
    dispatch_id: str,
    reason: str,
) -> None:
    """将 uncertain 派发原因持久化为故障诊断，便于在任务详情页展示与排障。"""
    cleaned = _redact_diagnostic_reason(reason)
    summary = (
        f'最近一次派发（{dispatch_id[:12]}）进入状态不确定：{cleaned}'
        if cleaned and dispatch_id
        else (f'最近一次派发进入状态不确定：{cleaned}' if cleaned else '最近一次派发结果不确定，系统已锁定自动重放。')
    )
    suggestion = '请确认目标节点无残留进程或容器后，使用任务详情页或管理接口的「重置派发并重新排队」功能恢复，或取消任务并修正配置后重新提交。'
    try:
        _repository().upsert_dispatch_uncertain_diagnosis(
            job_id=str(job_id),
            project_id=str(project_id),
            summary=summary,
            suggestion=suggestion,
        )
    except Exception as exc:
        Log.warning(f'[training-core/timeline] record dispatch_uncertain diagnosis failed job={job_id}: {exc}')


def clear_dispatch_uncertain_diagnosis(job_id: str) -> None:
    """在派发重置后关闭 uncertain 诊断项。"""
    try:
        _repository().resolve_dispatch_uncertain_diagnosis(str(job_id), now=system_now())
    except Exception as exc:
        Log.warning(f'[training-core/timeline] clear dispatch_uncertain diagnosis failed job={job_id}: {exc}')


def _read_log_chunk_tail_text(log_chunks: Sequence[TimelineLogChunk], *, max_chunks: int = 4) -> tuple[str, bool]:
    """读取最近若干日志分片的尾部正文，返回 ``(text, read_complete)``。

    当 ``log_chunks`` 非空但对象存储不可用或任一分片读取失败时，``read_complete``
    为 ``False``，调用方可据此保留已物化的日志尾部故障诊断，避免瞬时存储故障误关诊断。
    """
    if not log_chunks:
        return '', True
    try:
        from .archival import _resolve_plugin, _sdk_storage

        plugin = _resolve_plugin()
        if plugin is None:
            return '', False
        storage = _sdk_storage(plugin)
    except Exception as exc:
        Log.debug(f'[training-core/timeline] 日志尾部读取不可用: {type(exc).__name__}: {exc}')
        return '', False
    parts: list[str] = []
    read_complete = True
    for chunk in log_chunks[-max_chunks:]:
        key = str(chunk.object_key or '')
        if not key:
            continue
        chunk_size = int(chunk.byte_size or 0)
        read_limit = max(_LOG_TAIL_READ_BYTES, chunk_size) if chunk_size > 0 else _LOG_TAIL_READ_BYTES
        guarded = is_guarded_key(key)
        try:
            if key.startswith('business-log:'):
                info=plugin.ctx.business_logs.execution_read_frame(job_id=str(chunk.job_id),reference=key)
                raw=info.get('body')
                if (type(raw) is not bytes or len(raw)!=chunk_size or info.get('stream')!=chunk.level
                        or hashlib.sha256(raw).hexdigest()!=info.get('digest')):
                    raise ValueError("business log content mismatch")
            elif guarded:
                stored_job, _handle, _source, stored_stream, digest, _offset = parse_guarded_log_key(key)
                if stored_job != str(chunk.job_id) or stored_stream != chunk.level or chunk_size <= 0:
                    raise ValueError("guarded log scope mismatch")
                raw = storage.read_immutable(
                    key, expected_sha256=digest, expected_size=chunk_size,
                )
                if (type(raw) is not bytes or len(raw) != chunk_size
                        or hashlib.sha256(raw).hexdigest() != digest):
                    raise ValueError("guarded log content mismatch")
            else:
                raw = storage.read(key, max_bytes=read_limit)
        except Exception as exc:
            if guarded:
                Log.debug(f'[training-core/timeline] 受保护日志分片读取失败 seq={chunk.seq}: {type(exc).__name__}')
            else:
                Log.debug(f'[training-core/timeline] 日志分片读取失败 key={key}: {type(exc).__name__}')
            read_complete = False
            continue
        if isinstance(raw, bytes):
            parts.append(raw[-_LOG_TAIL_READ_BYTES:].decode('utf-8', errors='replace'))
        elif raw:
            parts.append(str(raw)[-_LOG_TAIL_READ_BYTES:])
    return '\n'.join(parts), read_complete


def _log_chunk_tail_text(log_chunks: Sequence[TimelineLogChunk], *, max_chunks: int = 4) -> str:
    """读取最近若干日志分片的尾部正文，供故障特征匹配。"""
    text, _ = _read_log_chunk_tail_text(log_chunks, max_chunks=max_chunks)
    return text


def _has_incomplete_logs(events: list[object]) -> bool:
    """判断任务事件里是否有 Runner 声明日志未完整落盘的终态事件。

    Args:
        events: 该任务的全部观察事件。

    Returns:
        存在带 ``logs_incomplete`` 标记的 Runner 终态事件时返回 True。
    """
    for event in events:
        if event.event_type != 'training.observed.runner.exec.state_changed':
            continue
        payload = _json_value(event.payload_json, {})
        if isinstance(payload, dict) and payload.get('logs_incomplete') is True:
            return True
    return False


def _diagnose(job: object, events: list[object], *, log_chunk_count: int,
              log_tail_text: str = '') -> list[dict[str, object]]:
    """根据任务状态、运行事件与日志情况生成用户可读的故障诊断建议。

    Args:
        job: 任务记录。
        events: 该任务的全部观察事件。
        log_chunk_count: 日志分片数量，用于「未采集到日志」判定。
        log_tail_text: 日志尾部正文。Runner 在主库未上报 ``stderr_tail`` 时由
            调用方补齐，使依赖日志关键词的规则（缺数据集、显存不足等）能命中。
    """
    import re
    diagnostics: list[dict[str, object]] = []
    corpus = '\n'.join(_event_text(event) for event in events).lower()
    if log_tail_text:
        corpus = f'{corpus}\n{log_tail_text.lower()}'
    for code, title, severity, pattern, default_summary in FAULT_PATTERNS:
        if re.search(pattern, corpus, re.IGNORECASE):
            diagnostics.append({
                'code': code,
                'title': title,
                'severity': severity,
                'summary': default_summary,
                'suggestion': _suggestion_for_code(code),
                'requires_approval': False,
            })
    for event in events:
        if event.event_type not in ('training.observed.runner.cleanup.failed', 'training.observed.runner.cleanup.failed.verified'):
            continue
        payload = _json_value(event.payload_json, {})
        if not isinstance(payload, dict):
            payload = {}
        error_code, error_summary = _event_error(payload, is_error_event=True)
        diagnostics.append({
            'code': 'runner_cleanup_failed',
            'title': '运行环境清理未完成',
            'severity': 'error',
            'summary': error_summary or error_code or '任务结束后未能彻底回收节点上的容器、进程或临时工作目录。',
            'suggestion': '请项目管理员确认节点容器与进程状态后，点击「重新清理」或手动回收残留资源。',
            'requires_approval': True,
        })
    if job.state == 'failed' and job.exit_code not in (None, 0):
        diagnostics.append({
            'code': 'nonzero_exit',
            'title': '训练进程异常退出',
            'severity': 'error',
            'summary': _nonzero_exit_summary(job.exit_code),
            'suggestion': '请打开「日志」查看报错详情，检查入口命令、代码逻辑与依赖环境后再重试。',
            'requires_approval': False,
        })
    if _has_incomplete_logs(events):
        diagnostics.append({
            'code': 'logs_incomplete',
            'title': '训练日志尾部未完整保存',
            'severity': 'warning',
            'summary': '任务结束时日志存储持续不可用，最后一段输出可能缺失；任务状态与资源结算不受影响。',
            'suggestion': '如排障需要完整输出，请确认对象存储已恢复后重新运行任务。',
            'requires_approval': False,
        })
    if log_chunk_count == 0 and job.state in ('running', 'failed', 'completed'):
        is_running = job.state == 'running'
        diagnostics.append({
            'code': 'no_logs',
            'title': '暂未收到训练日志' if is_running else '未采集到训练日志',
            'severity': 'warning',
            'summary': '任务正在运行，暂未收到标准输出日志。' if is_running else '任务结束时未收到任何标准输出或错误日志。',
            'suggestion': '若使用 Python 脚本训练，建议开启无缓冲输出（如 python -u），并检查启动命令是否有日志输出。',
            'requires_approval': False,
        })
    if job.started_at and job.finished_at and int(job.max_runtime_seconds or 0) > 0:
        duration = _duration_seconds(job.started_at, job.finished_at) or 0
        if duration >= int(job.max_runtime_seconds or 0):
            diagnostics.append({
                'code': 'timeout',
                'title': '达到最大运行时长限制',
                'severity': 'warning',
                'summary': f'任务已运行 {duration} 秒，达到设定的时长上限（{job.max_runtime_seconds} 秒）。',
                'suggestion': '如需延长训练时间，可在右上角「更多操作 → 克隆」中调大最大运行时长后重新提交。',
                'requires_approval': False,
            })
    return _dedupe_diagnostics(diagnostics)


def _dedupe_diagnostics(items: list[dict]) -> list[dict]:
    """按诊断编码去重，保留首次出现的条目。"""
    seen = set()
    out = []
    for item in items:
        code = item['code']
        if code in seen:
            continue
        seen.add(code)
        out.append(item)
    return out


def _datetime_from_item(value: object) -> datetime | None:
    """将 API 时间线条目的 ISO 时间转换为可落库 datetime。"""
    return parse_datetime_value(value)


def _optional_uuid(value: object) -> uuid_mod.UUID | None:
    """将空字符串安全转换为空 UUID 字段值。"""
    text = str(value or '').strip()
    if not text:
        return None
    return uuid_mod.UUID(text)


def _source_key_for_item(job_id: str, item: Mapping[str, object]) -> str:
    """为时间线条目生成稳定幂等键。"""
    explicit = str(item.get('source_key') or '').strip()
    if explicit:
        return explicit if len(explicit) <= 128 else 'timeline:' + hashlib.sha256(explicit.encode()).hexdigest()
    audit_event_id = str(item.get('audit_event_id') or '').strip()
    if audit_event_id:
        return f'{job_id}:outbox:{audit_event_id}'
    phase = str(item.get('phase') or 'unknown').strip()
    event_type = str(item.get('event_type') or '').strip()
    if event_type:
        return f'{job_id}:event:{event_type}:{phase}'
    return f'{job_id}:base:{phase}'


def _persist_timeline_items(job: object, items: list[dict[str, object]]) -> dict[str, int]:
    """幂等物化任务时间线条目，便于审计、恢复和后续查询。"""
    values = []
    for item in items:
        source_key = _source_key_for_item(str(job.id), item)
        started_at = _datetime_from_item(item.get('started_at'))
        ended_at = _datetime_from_item(item.get('ended_at'))
        duration_value = item.get('duration_seconds')
        duration_seconds = None if duration_value in (None, '') else int(duration_value)
        values.append({
            'source_key': source_key,
            'job_id': job.id,
            'project_id': job.project_id,
            'experiment_id': job.experiment_id,
            'phase': str(item.get('phase') or '')[:100],
            'label': str(item.get('label') or '')[:200],
            'status': str(item.get('status') or '')[:32],
            'started_at': started_at,
            'ended_at': ended_at,
            'duration_seconds': duration_seconds,
            'actor': str(item.get('actor') or '')[:120],
            'error_code': str(item.get('error_code') or '')[:100],
            'error_summary': str(item.get('error_summary') or ''),
            'audit_event_id': _optional_uuid(item.get('audit_event_id')),
            'event_type': str(item.get('event_type') or '')[:100],
            'source': 'materialized',
        })
    return _repository().persist_timeline(job, tuple(values))


def _persist_diagnostics(
    job: object,
    diagnostics: list[dict[str, object]],
    *,
    preserve_codes: frozenset[str] = frozenset(),
) -> dict[str, object]:
    """幂等物化故障诊断，并将本次未命中的旧诊断标记为已解决（preserve_codes 除外）。"""
    values = []
    for item in diagnostics:
        code = str(item.get('code') or '').strip()[:80]
        if not code:
            continue
        values.append({
            'job_id': job.id, 'code': code,
            'project_id': job.project_id,
            'title': str(item.get('title') or '')[:200],
            'severity': str(item.get('severity') or 'warning')[:20],
            'summary': str(item.get('summary') or ''),
            'suggestion': str(item.get('suggestion') or ''),
            'requires_approval': bool(item.get('requires_approval') or False),
            'source': 'timeline',
        })
    return _repository().persist_diagnostics(
        job, tuple(values), now=system_now(), preserve_codes=preserve_codes,
    )


def _diagnosis_to_response(row: object) -> dict[str, object]:
    """把持久化诊断行转换为 API 响应。"""
    return {
        'id': str(row.id),
        'job_id': str(row.job_id),
        'project_id': str(row.project_id),
        'code': str(row.code or ''),
        'title': str(row.title or ''),
        'severity': str(row.severity or 'warning'),
        'summary': str(row.summary or ''),
        'suggestion': str(row.suggestion or ''),
        'requires_approval': bool(row.requires_approval),
        'source': str(row.source or ''),
        'first_detected_at': row.first_detected_at.isoformat() if row.first_detected_at else None,
        'last_detected_at': row.last_detected_at.isoformat() if row.last_detected_at else None,
        'resolved_at': row.resolved_at.isoformat() if row.resolved_at else None,
    }


def _active_diagnostics_for_job(job: object) -> list[dict[str, object]]:
    """读取任务当前未解决的持久化诊断。"""
    rows = _repository().diagnoses(str(job.id))
    return [_diagnosis_to_response(row) for row in rows]


def _emit_timeline_audit(action: str, actor: ActorContext, content: str) -> None:
    """写入训练任务时间线/诊断审计；失败只记录日志。"""
    try:
        from .. import _get_plugin
        plugin = _get_plugin()
        if plugin is None:
            return
        plugin.write_audit(int(actor.user_id), action, 'TrainingJobs', content)
    except Exception as exc:  # pragma: no cover - 审计为旁路能力
        Log.warning(f'[training-core/timeline] audit write failed action={action}: {exc}')


def resolve_job_diagnosis(
    actor: ActorContext,
    job_id: str,
    code: str,
    *,
    resolution_note: str = '',
    idempotency_key: str = '',
) -> dict[str, object]:
    """项目管理员手动标记任务诊断已处理。

    该函数只更新诊断读模型，并写入 outbox 与审计记录；不会执行 runner 清理、
    重放事件或其他外部副作用。
    """
    job = _visible_job(actor, job_id)
    _require_project_admin(actor, job.project_id)
    safe_code = str(code or '').strip()[:80]
    if not safe_code:
        raise NotFound('诊断不存在')
    note = str(resolution_note or '').strip()[:1000]
    idem = str(idempotency_key or '').strip()[:100]
    existing = _repository().diagnosis(job.id, safe_code)
    if existing is None:
        raise NotFound('诊断不存在')
    payload = {
        'job_id': job.id, 'project_id': job.project_id, 'diagnosis_code': safe_code,
        'diagnosis_id': existing.id, 'resolved_by_user_id': int(actor.user_id),
        'resolution_note': note, 'idempotency_key': idem,
    }
    row, changed = _repository().resolve(
        job, safe_code, now=system_now(), payload=payload,
    )
    if changed:
        _emit_timeline_audit(
            'training.job.diagnosis.resolved', actor,
            f'job_id={job.id} diagnosis_code={safe_code} idempotency_key={idem}',
        )
    response = _diagnosis_to_response(row)
    response['changed'] = changed
    return response


def replay_runner_cleanup_for_diagnosis(
    actor: ActorContext,
    job_id: str,
    code: str,
    *,
    reason: str = '',
    idempotency_key: str = '',
) -> dict[str, object]:
    """项目管理员对 cleanup 失败诊断发起受审批保护的 runner 清理重放。"""
    job = _visible_job(actor, job_id)
    _require_project_admin(actor, job.project_id)
    safe_code = str(code or '').strip()[:80]
    if safe_code != 'runner_cleanup_failed':
        raise ValidationError('只有 runner_cleanup_failed 诊断支持清理重放')

    materialize_job_observability(str(job.id), reason='cleanup_replay_precheck', emit_events=False)
    diagnosis = _get_active_diagnosis(job, safe_code)
    cleanup_event = _latest_cleanup_failure_event(job)
    idem = (
        str(idempotency_key or '').strip()[:100]
        or f'cleanup-replay:{str(job.id)}:{str(cleanup_event.id)}'
    )
    replayed_event = _find_cleanup_replay_event(job, idem)
    if replayed_event is not None:
        replay_payload = dict(replayed_event.payload_json or {})
        return {
            'state': str(replay_payload.get('state') or 'replayed'),
            'replayed': bool(replay_payload.get('replayed')),
            'idempotency_replay': True,
            'approval_id': str(replay_payload.get('approval_id') or ''),
            'runner_plugin_id': str(replay_payload.get('runner_plugin_id') or ''),
            'diagnosis': _diagnosis_to_response(diagnosis),
        }

    from .approval_gate import request_approval
    decision = request_approval(
        operation='training.runner.cleanup.replay',
        resource_id=str(job.id),
        requester_user_id=int(actor.user_id),
        reason=str(reason or '重放 Runner cleanup 清理动作')[:1000],
        urgency='high',
        idempotency_token=idem,
        pending_context={
            'job_id': str(job.id),
            'project_id': str(job.project_id),
            'diagnosis_code': safe_code,
            'cleanup_event_id': str(cleanup_event.id),
            'reason': str(reason or '')[:1000],
            'actor_is_superuser': bool(actor.is_superuser),
        },
    )
    if decision.unavailable:
        return {
            'state': 'pending_approval_unavailable',
            'replayed': False,
            'approval_id': decision.approval_id,
            'reason': decision.reason,
            'diagnosis': _diagnosis_to_response(diagnosis),
        }
    if decision.denied:
        return {
            'state': 'approval_denied',
            'replayed': False,
            'approval_id': decision.approval_id,
            'reason': decision.reason,
            'diagnosis': _diagnosis_to_response(diagnosis),
        }
    if decision.pending:
        return {
            'state': 'pending_approval',
            'replayed': False,
            'approval_id': decision.approval_id,
            'diagnosis': _diagnosis_to_response(diagnosis),
        }
    if not decision.approved:
        return {
            'state': decision.status,
            'replayed': False,
            'approval_id': decision.approval_id,
            'diagnosis': _diagnosis_to_response(diagnosis),
        }

    runner_plugin_id, replay_payload = _cleanup_replay_payload_from_event(
        job,
        cleanup_event,
        actor,
        approval_id=decision.approval_id,
        idempotency_key=idem,
    )
    runner_result = _call_runner_cleanup_replay(runner_plugin_id, replay_payload)
    replayed = bool(runner_result.get('replayed'))
    state = 'replayed' if replayed else 'replay_failed'
    _record_cleanup_replay_request(
        job,
        actor,
        diagnosis,
        cleanup_event,
        runner_plugin_id=runner_plugin_id,
        approval_id=decision.approval_id,
        idempotency_key=idem,
        state=state,
        replayed=replayed,
        runner_result=runner_result,
    )
    return {
        'state': state,
        'replayed': replayed,
        'idempotency_replay': False,
        'approval_id': decision.approval_id,
        'runner_plugin_id': runner_plugin_id,
        'runner_result': dict(runner_result),
        'diagnosis': _diagnosis_to_response(diagnosis),
    }


def _get_active_diagnosis(job: object, code: str) -> object:
    """读取当前未解决诊断，找不到时返回 NotFound。"""
    rows = _repository().diagnoses(job.id, code=code)
    if not rows or rows[0].project_id != job.project_id:
        raise NotFound('诊断不存在或已处理')
    return rows[0]


def _latest_cleanup_failure_event(job: object) -> object:
    """读取任务最近一次 runner cleanup failed 观察事件。"""
    rows = _repository().events(
        job.id, event_type='training.observed.runner.cleanup.failed', limit=500,
    )
    if not rows:
        raise NotFound('未找到 Runner cleanup 失败事件')
    return rows[0]


def _find_cleanup_replay_event(job: object, idempotency_key: str) -> object | None:
    """按幂等键查找已记录的 cleanup replay 请求。"""
    rows = _repository().events(
        job.id, event_type='training.job.cleanup.replay.requested', limit=50,
    )
    for row in rows:
        payload = row.payload_json if isinstance(row.payload_json, dict) else {}
        if str(payload.get('idempotency_key') or '') == idempotency_key:
            return row
    return None


def _cleanup_replay_payload_from_event(
    job: object,
    cleanup_event: object,
    actor: ActorContext,
    *,
    approval_id: str,
    idempotency_key: str,
) -> tuple[str, dict[str, object]]:
    """从 cleanup failed 事件构造 runner 插件 API 的窄载荷。"""
    payload = cleanup_event.payload_json if isinstance(cleanup_event.payload_json, dict) else {}
    runner_plugin_id = str(payload.get('source_plugin') or '').strip()
    runner_kind = str(payload.get('runner_kind') or job.runner_kind or '').strip().lower()
    if not runner_plugin_id and runner_kind in {'docker', 'venv'}:
        runner_plugin_id = f'training-runner-{runner_kind}'
    if runner_plugin_id not in RUNNER_CLEANUP_REPLAY_PLUGINS:
        raise ValidationError('cleanup 事件缺少可重放的 Runner 插件标识')
    replay_payload: dict[str, object] = {
        'job_id': str(job.id),
        'project_id': str(job.project_id),
        'cleanup_event_id': str(cleanup_event.id),
        'exec_handle_id': str(payload.get('exec_handle_id') or payload.get('handle_id') or job.runner_exec_handle or ''),
        'handle_id': str(payload.get('handle_id') or payload.get('exec_handle_id') or job.runner_exec_handle or ''),
        'node_uuid': str(payload.get('node_uuid') or ''),
        'retain_artifacts': bool(payload.get('retain_artifacts') or False),
        'actor_user_id': int(actor.user_id),
        'approval_id': str(approval_id or ''),
        'idempotency_key': idempotency_key,
    }
    if runner_plugin_id == 'training-runner-docker':
        replay_payload['container_id'] = str(payload.get('container_id') or '')
    if runner_plugin_id == 'training-runner-venv':
        replay_payload['process_id'] = str(payload.get('process_id') or '')
    return runner_plugin_id, replay_payload


def _call_runner_cleanup_replay(
    runner_plugin_id: str,
    replay_payload: dict[str, object],
) -> dict[str, object]:
    """通过插件 API 调用 runner cleanup replay，禁止跨插件内部导入。"""
    try:
        from .. import _get_plugin
        plugin = _get_plugin()
        if plugin is None:
            raise RuntimeError('training-core plugin instance is not available')
        result = plugin.call_plugin_api(
            runner_plugin_id,
            'training.runner.cleanup.replay',
            replay_payload,
        )
    except Exception as exc:
        raise Conflict(f'Runner cleanup 重放失败: {exc}') from exc
    if not isinstance(result, dict):
        raise Conflict('Runner cleanup 重放返回无效响应')
    return dict(result)


def _record_cleanup_replay_request(
    job: object,
    actor: ActorContext,
    diagnosis: object,
    cleanup_event: object,
    *,
    runner_plugin_id: str,
    approval_id: str,
    idempotency_key: str,
    state: str,
    replayed: bool,
    runner_result: Mapping[str, object],
) -> None:
    """记录 cleanup 重放请求 outbox 与审计。"""
    payload = {
        'job_id': str(job.id),
        'project_id': str(job.project_id),
        'diagnosis_code': str(diagnosis.code or ''),
        'diagnosis_id': str(diagnosis.id),
        'cleanup_event_id': str(cleanup_event.id),
        'runner_plugin_id': runner_plugin_id,
        'approval_id': str(approval_id or ''),
        'idempotency_key': idempotency_key,
        'state': state,
        'replayed': bool(replayed),
        'runner_result': dict(runner_result),
        'requested_by_user_id': int(actor.user_id),
    }
    _create_observability_outbox(job, 'training.job.cleanup.replay.requested', payload)
    _emit_timeline_audit(
        'training.job.cleanup.replay.requested', actor,
        f'job_id={job.id} diagnosis_code={diagnosis.code} '
        f'runner_plugin_id={runner_plugin_id} idempotency_key={idempotency_key}',
    )


def _create_observability_outbox(job: object, event_type: str, payload: dict[str, object]) -> None:
    """为时间线/诊断物化结果写入可重放 outbox 事件。"""
    _repository().create_outbox(job, event_type, payload)


def _timeline_sort_key(item: Mapping[str, object]) -> tuple[int, float]:
    """按归一化 UTC 时间排序，避免不同时区偏移字符串字典序错排。"""
    parsed = _utc_dt(item.get('started_at'))
    if parsed is None:
        return (1, 0.0)
    return (0, parsed.timestamp())


def _timeline_items_for_job(
    job: object,
    events: list[object],
    *,
    milestone_events: Sequence[object] | None = None,
    include_base_phases: bool = True,
) -> list[dict[str, object]]:
    """组装生命周期与诊断事件条目；原始日志分片仍留在日志侧。"""
    base = _base_phase_items(job, events if milestone_events is None else milestone_events) if include_base_phases else []
    items = base + [_event_to_timeline_item(event) for event in events]
    items.sort(key=_timeline_sort_key)
    return items


def materialize_job_observability(job_id: str, *, reason: str = 'manual', emit_events: bool = True) -> dict[str, object]:
    """物化任务时间线与诊断，并按需写入 outbox 事件。

    该函数用于 runner 日志摄取、hook 写路径或 worker；HTTP 读接口调用时必须
    设置 ``emit_events=False``，避免刷新页面产生领域事件。
    """
    repository = _repository()
    job = repository.job(job_id)
    if job is None:
        return {'materialized': False, 'reason': 'job_not_found'}
    events, event_count = repository.event_page(job.id, job.project_id, technical=False, limit=500)
    events = list(events)
    log_count = repository.log_count(job.id)
    items = _timeline_items_for_job(job, events)
    log_tail_text, log_tail_complete = (
        _read_log_chunk_tail_text(repository.logs(job.id))
        if job.state == 'failed'
        else ('', True)
    )
    diagnostics = _diagnose(
        job, events, log_chunk_count=log_count,
        log_tail_text=log_tail_text,
    )
    timeline_stats = _persist_timeline_items(job, items)
    diagnosis_stats = _persist_diagnostics(
        job,
        diagnostics,
        preserve_codes=frozenset() if log_tail_complete else _LOG_TAIL_FAULT_CODES,
    )

    # 同步投影统一时间线（幂等，失败不影响 job 级物化）
    try:
        from .unified_timeline import materialize_unified_timeline_from_outbox
        materialize_unified_timeline_from_outbox(
            job_id=str(job.id),
            project_id=str(job.project_id),
            limit=500,
        )
    except Exception as exc:
        Log.warning(f'[training-core/timeline] 统一时间线投影失败 job={job.id}: {exc}')

    emitted_events: list[str] = []
    if emit_events and int(timeline_stats['created']) > 0:
        payload = {
            'job_id': str(job.id),
            'project_id': str(job.project_id),
            'reason': str(reason or 'unknown')[:80],
            'created_count': int(timeline_stats['created']),
            'updated_count': int(timeline_stats['updated']),
            'log_chunk_count': log_count,
            'outbox_event_count': event_count,
        }
        _create_observability_outbox(job, 'training.job.timeline.recorded', payload)
        emitted_events.append('training.job.timeline.recorded')
    diagnosis_changed = (
        int(diagnosis_stats['created']) > 0
        or int(diagnosis_stats['updated']) > 0
        or int(diagnosis_stats['resolved']) > 0
    )
    if emit_events and diagnosis_changed:
        payload = {
            'job_id': str(job.id),
            'project_id': str(job.project_id),
            'reason': str(reason or 'unknown')[:80],
            'created_count': int(diagnosis_stats['created']),
            'updated_count': int(diagnosis_stats['updated']),
            'resolved_count': int(diagnosis_stats['resolved']),
            'codes': list(diagnosis_stats['codes']),
            'severity': _max_diagnosis_severity(diagnostics),
        }
        _create_observability_outbox(job, 'training.job.diagnosis.updated', payload)
        emitted_events.append('training.job.diagnosis.updated')
    return {
        'materialized': True,
        'timeline': timeline_stats,
        'diagnosis': diagnosis_stats,
        'emitted_events': emitted_events,
    }


def _max_diagnosis_severity(diagnostics: list[dict]) -> str:
    """返回本轮诊断中的最高严重级别。"""
    order = {'info': 0, 'warning': 1, 'error': 2, 'critical': 3}
    severity = 'info'
    score = 0
    for item in diagnostics:
        candidate = str(item.get('severity') or 'info')
        candidate_score = order.get(candidate, 0)
        if candidate_score > score:
            severity = candidate
            score = candidate_score
    return severity


def materialize_job_observability_handler(payload: Mapping[str, object]) -> dict[str, object]:
    """worker handler：根据 job_id 物化时间线/诊断并发出 outbox 事件。"""
    data = dict(payload or {})
    job_id = str(data.get('job_id') or '').strip()
    if not job_id:
        return {'materialized': False, 'reason': 'missing_job_id'}
    return materialize_job_observability(
        job_id,
        reason=str(data.get('reason') or 'worker')[:80],
        emit_events=True,
    )


def enqueue_job_observability_materialization(job_id: str, *, reason: str) -> str:
    """事务提交后入队任务观测物化 worker，失败时仅记录告警。"""
    from src.plugin_sdk import Log
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        return ''
    safe_job_id = str(job_id or '').strip()
    if not safe_job_id:
        return ''
    try:
        task = plugin.host_enqueue_task(
            'default',
            MATERIALIZE_OBSERVABILITY_TASK_TYPE,
            {'job_id': safe_job_id, 'reason': str(reason or 'unknown')[:80]},
            idempotency_key=f'job-observability:{safe_job_id}:{str(reason or "unknown")[:80]}',
        )
        if isinstance(task, dict):
            return str(task.get('task_id') or '')
        return str(task or '')
    except Exception as exc:
        Log.warning(f'[training-core/timeline] enqueue observability materialization failed job_id={safe_job_id}: {exc}')
        return ''


def _suggestion_for_code(code: str) -> str:
    """根据故障诊断编码返回面向用户的排查与处理建议。"""
    suggestions = {
        'cuda_oom': '尝试调小批大小（batch size）、开启梯度累积，或选择显存更大的 GPU 后重试。',
        'nccl_timeout': '检查多机网络连接、各节点在线状态及分布式通信环境变量配置。',
        'gpu_xid': '请联系管理员检查该节点的 GPU 驱动与硬件健康状态，必要时更换运行节点后重试。',
        'node_offline': '请检查节点网络与在线状态，待节点恢复或改派其他可用节点后重试。',
        'image_pull_failed': '检查环境预设中的镜像地址、镜像仓库访问凭证及节点网络连接。',
        'pip_install_failed': '前往「日志」查看报错的依赖包名，检查 Python 与 CUDA 版本兼容性，或改用预构建环境。',
        'dataset_missing': '检查任务关联的数据集版本是否正确，并核对代码中的数据读取路径。',
        'dataset_not_attached': '在提交页选择至少一个数据集版本后重新提交；若脚本不需要数据集，请改用不依赖数据集的入口命令。',
        'code_not_attached': '在提交页选择可用的代码快照后重新提交，并确认入口命令与代码仓中的脚本路径一致。',
        'disk_full': '清理多余输出文件，或联系管理员扩容节点磁盘空间后重试。',
        'permission_denied': '检查工作目录读写权限、运行用户配置及项目密钥与数据集授权。',
        'container_exit': '前往「日志」查看退出前的输出内容，确认入口命令与参数无误后重试。',
    }
    return suggestions.get(code, '请打开「日志」查看详细报错信息，确认环境与命令配置后再重试。')


def job_timeline(actor: ActorContext, job_id: str, *, view: str = 'timeline', limit: int = 100, page: int = 1) -> dict:
    """任务时间线 API：timeline 视图返回阶段+诊断，events 视图返回技术事件分页。"""
    job = _visible_job(actor, job_id)
    repository = _repository()
    if view not in ('timeline', 'events') or type(limit) is not int or not 1 <= limit <= 100 or type(page) is not int or not 1 <= page <= 10000:
        raise ValidationError('时间线分页参数无效')
    if view == 'events':
        technical_events, total = repository.event_page(job.id, job.project_id, technical=True, limit=limit, page=page)
        return {'job_id': str(job.id), 'events': [_event_to_timeline_item(event) for event in technical_events],
                'page': page, 'limit': limit, 'total': total, 'has_more': page * limit < total}
    events, core_total = repository.event_page(job.id, job.project_id, technical=False, limit=limit, page=page)
    _, technical_total = repository.event_page(job.id, job.project_id, technical=True, limit=1)
    events = list(events)
    diagnostic_events = events if page == 1 and core_total <= limit else list(repository.event_page(
        job.id, job.project_id, technical=False, limit=500)[0])
    log_count = repository.log_count(job.id)
    items = _timeline_items_for_job(
        job,
        events,
        milestone_events=diagnostic_events,
        include_base_phases=(page == 1),
    )
    # 读接口不读对象存储：日志尾部由 runner 的终态事件携带，这里只复用已有
    # 语料，避免 GET 路径产生外部 IO（AGENTS 的 HTTP 路径约束）。
    diagnostics = _diagnose(job, diagnostic_events, log_chunk_count=log_count)
    # 页面读取必须保持可用。物化通常由 runner log/event 的 worker 完成，
    # 但旧数据回放、SQLite 并发写入或数据库短暂不可用时，不能让一次 GET
    # 因为幂等投影失败而丢失当前任务的日志和诊断。保留最佳努力物化，
    # 响应仍以本次只读计算结果为准。
    try:
        if page == 1:
            _persist_timeline_items(job, items)
            # GET 读路径不读取对象存储日志尾部，仅保留依赖日志尾部的 FAULT_PATTERNS 诊断，
            # 其余基于主库事实可判定的旧诊断（如 no_logs）照常自动关闭。
            _persist_diagnostics(job, diagnostics, preserve_codes=_LOG_TAIL_FAULT_CODES)
    except Exception as exc:  # pragma: no cover - 取决于运行时数据库并发
        Log.warning(f'[training-core/timeline] read projection skipped job={job.id}: {exc}')
    try:
        persisted_diagnostics = _active_diagnostics_for_job(job)
        resolved_diagnostics = _repository().diagnoses(
            str(job.id), include_resolved=True,
        )
        resolved_codes = {
            str(item.code or '') for item in resolved_diagnostics if item.resolved_at is not None
        }
    except Exception as exc:  # pragma: no cover - 取决于运行时数据库并发
        Log.warning(f'[training-core/timeline] persisted diagnosis read skipped job={job.id}: {exc}')
        persisted_diagnostics = []
        resolved_codes = set()
    persisted_codes = {
        str(item.get('code') or '') for item in persisted_diagnostics
    }
    computed_diagnostics = [
        {
            'id': '',
            'job_id': str(job.id),
            'project_id': str(job.project_id),
            'code': str(item.get('code') or ''),
            'title': str(item.get('title') or ''),
            'severity': str(item.get('severity') or 'warning'),
            'summary': str(item.get('summary') or ''),
            'suggestion': str(item.get('suggestion') or ''),
            'requires_approval': bool(item.get('requires_approval') or False),
            'source': 'computed',
            'first_detected_at': None,
            'last_detected_at': None,
            'resolved_at': None,
        }
        for item in diagnostics
        if (
            str(item.get('code') or '') not in persisted_codes
            and str(item.get('code') or '') not in resolved_codes
        )
    ]
    active_diagnostics = persisted_diagnostics + computed_diagnostics
    if job.state == 'queued':
        from .job_query import job_waiting_reasons

        reason = job_waiting_reasons((job,)).get(str(job.id))
        if reason:
            for item in items:
                if item['phase'] == 'queue':
                    item['waiting_reason'] = reason
                    item['status'] = 'running'
                    item['ended_at'] = None
                    item['duration_seconds'] = None
    dispatch_id = _latest_dispatch_id(diagnostic_events, job=job)
    if not dispatch_id and job.state in ('allocating', 'dispatching'):
        # repository.events(event_type=...) 返回倒序，需反转为正序再取最新 dispatch_id。
        dispatch_events = list(reversed(repository.events(job.id, event_type=_DISPATCH_EVENT_TYPE, limit=5)))
        dispatch_id = _latest_dispatch_id(dispatch_events, job=job)
    return {
        'job_id': str(job.id),
        'project_id': str(job.project_id),
        'state': job.state,
        'timeline': items,
        'timeline_page': page, 'timeline_limit': limit, 'timeline_total': core_total,
        'timeline_has_more': page * limit < core_total,
        'diagnostics': active_diagnostics,
        'observability': {
            'outbox_event_count': core_total + technical_total,
            'technical_event_count': technical_total,
            'log_chunk_count': log_count,
            'has_runner_exec_handle': bool(job.runner_exec_handle),
            'assigned_node_uuids': list(job.assigned_node_uuids_json),
            # 最近一次派发的标识；管理员重置 uncertain 派发缓存时需要它。
            'dispatch_id': dispatch_id,
        },
    }


__all__ = (
    'MATERIALIZE_OBSERVABILITY_TASK_TYPE',
    'clear_dispatch_uncertain_diagnosis',
    'enqueue_job_observability_materialization',
    'job_timeline',
    'materialize_job_observability',
    'materialize_job_observability_handler',
    'record_dispatch_uncertain_diagnosis',
    'replay_runner_cleanup_for_diagnosis',
    'resolve_job_diagnosis',
)
