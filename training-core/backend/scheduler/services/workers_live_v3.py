"""声明式数据调度维护 worker 的真实宿主适配器。"""
from __future__ import annotations

from datetime import timedelta

from src.plugin_sdk.telemetry import TelemetryFilter, TelemetryTimeRange
from src.plugin_sdk.time import system_now

from ..repositories import SchedulerDataRepository
from .gpu_alerts_v3 import (
    GpuAlertConfig,
    GpuJobIdentity,
    GpuTelemetrySummary,
    scan_gpu_utilization_alerts,
)
from .queue_alerts_v3 import QueueJobIdentity, QueueWaitAlertConfig, scan_queue_wait_alerts
from .queue_orphan_reconciliation_v3 import (
    QueueOrphanJobState,
    reconcile_queue_orphans,
)
from .reconciliation_v3 import TerminalJobState, reconcile_terminal_jobs


def _payload(value: object, *, allowed: set[str]) -> dict[str, object]:
    """校验 worker 载荷为字典且不含未知键，返回独立副本。"""
    if type(value) is not dict or set(value) - allowed:
        raise ValueError("worker payload 无效")
    return dict(value)


def _integer(
    data: dict[str, object],
    key: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    """按区间校验 worker 载荷中的整数字段，缺省时取默认值。"""
    value = data.get(key, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{key} 无效")
    return value


def _job(plugin: object, job_id: str) -> dict[str, object] | None:
    """经 training-core 服务函数读取任务详情，任务不存在时返回 None。"""
    # 合并后调度器与 core 同进程：直调 core 服务函数，保留 plugin 形参以兼容
    # 既有调用点。
    from .. import call_training_core
    del plugin
    value = call_training_core(
        "training.job.get",
        actor_context={"user_id": 0, "service_caller_plugin_id": "training-scheduler"},
        job_id=job_id,
        include_dataset_refs=False,
    )
    if value is None:
        return None
    if type(value) is not dict or value.get("id") != job_id:
        raise ValueError("training.job.get 响应无效")
    return dict(value)


def scan_queue_wait_alerts_handler_v3(plugin: object, value: object) -> dict[str, int]:
    """队列等待告警扫描 worker 处理器：解析载荷、执行用例并发布告警事件。

    Args:
        plugin: training-core 插件实例，提供数据网关与事件发布能力。
        value: worker 载荷，允许 limit、wait_threshold_seconds、include_allocating。

    Returns:
        含 scanned_entries、alert_intents、skipped_entries 的计数字典。

    Raises:
        ValueError: 载荷含未知键、include_allocating 非布尔或数值字段越界。
    """
    data = _payload(
        value,
        allowed={"limit", "wait_threshold_seconds", "include_allocating"},
    )
    include = data.get("include_allocating", False)
    if type(include) is not bool:
        raise ValueError("include_allocating 无效")
    result = scan_queue_wait_alerts(
        SchedulerDataRepository(plugin.ctx.data),
        now=system_now(),
        config=QueueWaitAlertConfig(
            limit=_integer(data, "limit", 500, 1, 500),
            wait_threshold_seconds=_integer(
                data,
                "wait_threshold_seconds",
                3_600,
                60,
                604_800,
            ),
            include_allocating=include,
        ),
        resolve_job_identity=lambda job_id: (
            None
            if (job := _job(plugin, job_id)) is None
            else QueueJobIdentity(project_id=job.get("project_id"), job_id=job_id)
        ),
    )
    for intent in result.intents:
        plugin.publish_event(intent.event_name, dict(intent.payload))
    return {
        "scanned_entries": result.scanned_entries,
        "alert_intents": result.alert_intents,
        "skipped_entries": result.skipped_entries,
    }


def _telemetry(plugin: object, node_uuid: str, accelerator_id: str, window: int):
    """查询指定加速器在时间窗内的利用率遥测，返回均值与有效样本数摘要。"""
    now = system_now()
    rows = plugin.host_query_telemetry(
        {"user_id": 0, "is_superuser": True, "service_caller_plugin_id": "training-scheduler"},
        "st_node_accelerator",
        filters=(
            TelemetryFilter("node_uuid", "eq", node_uuid),
            TelemetryFilter("accelerator_id", "eq", accelerator_id),
        ),
        time_range=TelemetryTimeRange(
            start_ts=int((now - timedelta(seconds=window)).timestamp()),
            end_ts=int(now.timestamp()),
        ),
        aggregation=None,
    )
    values: list[float] = []
    for row in rows:
        fields = {**dict(row.tags), **dict(row.values)}
        if str(fields.get("accelerator_id") or "") != accelerator_id:
            continue
        usage = fields.get("usage")
        if type(usage) in {int, float} and type(usage) is not bool:
            values.append(float(usage))
    return GpuTelemetrySummary(
        node_uuid=node_uuid,
        accelerator_id=accelerator_id,
        average_utilization=(sum(values) / len(values) if values else None),
        sample_count=len(values),
    )


def scan_low_gpu_utilization_handler_v3(plugin: object, value: object) -> dict[str, int]:
    """低 GPU 利用率告警扫描 worker 处理器：拉取遥测、执行用例并发布告警事件。

    Args:
        plugin: training-core 插件实例，提供遥测查询与事件发布能力。
        value: worker 载荷，允许 limit、window_seconds、min_runtime_seconds、
            utilization_threshold、min_samples。

    Returns:
        含扫描分配数、已发布告警与恢复事件数、跳过分配数的计数字典。

    Raises:
        ValueError: 载荷含未知键、阈值为非数值或数值字段越界。
    """
    data = _payload(
        value,
        allowed={"limit", "window_seconds", "min_runtime_seconds", "utilization_threshold", "min_samples"},
    )
    threshold = data.get("utilization_threshold", 10.0)
    if type(threshold) not in {int, float}:
        raise ValueError("utilization_threshold 无效")
    result = scan_gpu_utilization_alerts(
        SchedulerDataRepository(plugin.ctx.data),
        now=system_now(),
        config=GpuAlertConfig(
            limit=_integer(data, "limit", 500, 1, 500),
            window_seconds=_integer(data, "window_seconds", 900, 60, 86_400),
            min_runtime_seconds=_integer(data, "min_runtime_seconds", 300, 60, 86_400),
            utilization_threshold=threshold,
            min_samples=_integer(data, "min_samples", 1, 1, 10_000),
        ),
        resolve_telemetry=lambda node, accelerator, window: _telemetry(
            plugin,
            node,
            accelerator,
            window,
        ),
        resolve_job_identity=lambda job_id: (
            None
            if (job := _job(plugin, job_id)) is None
            else GpuJobIdentity(project_id=job.get("project_id"), job_id=job_id)
        ),
    )
    for intent in result.intents:
        plugin.publish_event(intent.event_name, dict(intent.payload))
    return {
        "scanned_allocations": result.scanned_allocations,
        "events_published": result.events_published,
        "recovery_events_published": result.recovery_events_published,
        "skipped_allocations": result.skipped_allocations,
    }


def _state(plugin: object, job_id: str, dto_type):
    """读取任务状态并构造指定的冻结状态 DTO，任务不存在时返回 None。"""
    job = _job(plugin, job_id)
    return None if job is None else dto_type(job_id=job_id, state=job.get("state"))


def scan_allocation_leaks_handler_v3(plugin: object, value: object) -> dict[str, int]:
    """GPU 分配泄漏扫描 worker 处理器：核对终态任务并回收遗留分配。

    Args:
        plugin: training-core 插件实例。
        value: worker 载荷，允许 limit 与 dry_run。

    Returns:
        含 scanned、orphaned、recovered、errors 的计数字典。

    Raises:
        ValueError: 载荷含未知键、dry_run 非布尔或 limit 越界。
    """
    data = _payload(value, allowed={"limit", "dry_run"})
    dry_run = data.get("dry_run", False)
    if type(dry_run) is not bool:
        raise ValueError("dry_run 无效")
    result = reconcile_terminal_jobs(
        SchedulerDataRepository(plugin.ctx.data),
        resolve_job_state=lambda job_id: _state(plugin, job_id, TerminalJobState),
        limit=_integer(data, "limit", 200, 1, 500),
        dry_run=dry_run,
    )
    for intent in result.recovery_intents:
        plugin.publish_event("training.scheduler.gpu.leak_recovered", {
            "job_id": intent.job_id,
            "reason": intent.reason,
            "released_allocations": intent.released_allocations,
            "queue_completed": intent.queue_completed,
        })
    return {
        "scanned": result.scanned,
        "orphaned": result.orphaned,
        "recovered": result.recovered,
        "errors": result.errors,
    }


def scan_queue_orphans_handler_v3(plugin: object, value: object) -> dict[str, object]:
    """队列孤儿扫描 worker 处理器：清理任务已终态或已消失的遗留队列条目。

    Args:
        plugin: training-core 插件实例。
        value: worker 载荷，允许 limit 与 dry_run。

    Returns:
        含 scanned、orphaned、cleaned、errors、dry_run 的结果字典。

    Raises:
        ValueError: 载荷含未知键、dry_run 非布尔或 limit 越界。
    """
    data = _payload(value, allowed={"limit", "dry_run"})
    dry_run = data.get("dry_run", False)
    if type(dry_run) is not bool:
        raise ValueError("dry_run 无效")
    result = reconcile_queue_orphans(
        SchedulerDataRepository(plugin.ctx.data),
        resolve_job_state=lambda job_id: _state(plugin, job_id, QueueOrphanJobState),
        limit=_integer(data, "limit", 200, 1, 500),
        dry_run=dry_run,
    )
    for intent in result.recovery_intents:
        plugin.publish_event("training.scheduler.queue.orphan_recovered", {
            "entry_id": intent.entry_id,
            "job_id": intent.job_id,
            "previous_state": intent.previous_state,
            "reason": intent.reason,
            "released_allocations": intent.released_allocations,
        })
    return {
        "scanned": result.scanned,
        "orphaned": result.orphaned,
        "cleaned": result.cleaned,
        "errors": result.errors,
        "dry_run": result.dry_run,
    }


__all__ = (
    "scan_allocation_leaks_handler_v3",
    "scan_low_gpu_utilization_handler_v3",
    "scan_queue_orphans_handler_v3",
    "scan_queue_wait_alerts_handler_v3",
)
