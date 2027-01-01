"""Real worker entrypoint for the declared-data single-entry scheduler cycle."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

from src.plugin_sdk import Log
from src.plugin_sdk.data import DataFilter, DataQuery, DataSort
from src.plugin_sdk.time import parse_datetime_value, system_now

from ..repositories import SchedulerDataRepository
from .fair_share_v3 import FairShareConfig
from .gang_live_v3 import dispatch_waiting_gangs_v3
from .priority_aging_v3 import PriorityAgingConfig
from .scheduler_cycle_v3 import run_single_entry_scheduler_cycle
from .scheduler_host_adapter_v3 import SchedulerHostAdapterV3
from .scheduler_planning_v3 import SchedulerPlanningConfig


_DEFAULT_DISPATCH_LIMIT = 50
_DEFAULT_WAITING_SCAN_LIMIT = 150
_DEFAULT_AGING_THRESHOLD_SECONDS = 300
_DEFAULT_AGING_BOOST_PER_TICK = 1
_DEFAULT_AGING_MAX_PRIORITY = 10
_DEFAULT_FAIR_SHARE_WEIGHT = 0.5
_DEFAULT_FAIR_SHARE_MAX_PENALTY = 20


def _exact_mapping(value: object, *, field_name: str) -> dict[str, object]:
    if type(value) is not dict:
        raise TypeError(f"{field_name} 必须是精确 dict")
    if any(type(key) is not str for key in value):
        raise TypeError(f"{field_name} 的键必须是精确字符串")
    return dict(value)


def _reject_unknown(value: Mapping[str, object], *, allowed: set[str], field_name: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ValueError(f"{field_name} 包含未知字段: {', '.join(unknown)}")


def _exact_bool(value: object, *, field_name: str) -> bool:
    if type(value) is not bool:
        raise TypeError(f"{field_name} 必须是精确 bool")
    return value


def _exact_int(
    value: object,
    *,
    field_name: str,
    minimum: int,
    maximum: int,
) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{field_name} 无效")
    return value


def _planning_config(payload: object) -> SchedulerPlanningConfig:
    root = {} if payload is None else _exact_mapping(payload, field_name="tick payload")
    _reject_unknown(root, allowed={"scheduling_strategy"}, field_name="tick payload")
    strategy = _exact_mapping(
        root.get("scheduling_strategy", {}),
        field_name="scheduling_strategy",
    )
    _reject_unknown(
        strategy,
        allowed={"aging", "fair_share", "dispatch_limit", "waiting_scan_limit"},
        field_name="scheduling_strategy",
    )

    aging_raw = _exact_mapping(strategy.get("aging", {}), field_name="aging")
    _reject_unknown(
        aging_raw,
        allowed={"enabled", "threshold_seconds", "boost_per_tick", "max_priority", "limit"},
        field_name="aging",
    )
    aging_enabled = _exact_bool(aging_raw.get("enabled", True), field_name="aging.enabled")
    aging = None
    if aging_enabled:
        aging = PriorityAgingConfig(
            threshold_seconds=_exact_int(
                aging_raw.get("threshold_seconds", _DEFAULT_AGING_THRESHOLD_SECONDS),
                field_name="aging.threshold_seconds",
                minimum=1,
                maximum=7 * 24 * 3600,
            ),
            boost_per_tick=_exact_int(
                aging_raw.get("boost_per_tick", _DEFAULT_AGING_BOOST_PER_TICK),
                field_name="aging.boost_per_tick",
                minimum=1,
                maximum=1_000,
            ),
            max_priority=_exact_int(
                aging_raw.get("max_priority", _DEFAULT_AGING_MAX_PRIORITY),
                field_name="aging.max_priority",
                minimum=-1_000,
                maximum=1_000,
            ),
            limit=_exact_int(
                aging_raw.get("limit", 200),
                field_name="aging.limit",
                minimum=1,
                maximum=500,
            ),
        )

    fair_share_raw = _exact_mapping(
        strategy.get("fair_share", {}),
        field_name="fair_share",
    )
    _reject_unknown(
        fair_share_raw,
        allowed={"enabled", "weight", "max_penalty"},
        field_name="fair_share",
    )
    fair_share_enabled = _exact_bool(
        fair_share_raw.get("enabled", True),
        field_name="fair_share.enabled",
    )
    fair_share = None
    if fair_share_enabled:
        weight = fair_share_raw.get("weight", _DEFAULT_FAIR_SHARE_WEIGHT)
        if type(weight) not in {int, float}:
            raise TypeError("fair_share.weight 必须是精确数值")
        fair_share = FairShareConfig(
            weight=weight,
            max_penalty=_exact_int(
                fair_share_raw.get("max_penalty", _DEFAULT_FAIR_SHARE_MAX_PENALTY),
                field_name="fair_share.max_penalty",
                minimum=0,
                maximum=1_000,
            ),
        )
    return SchedulerPlanningConfig(
        aging=aging,
        fair_share=fair_share,
        dispatch_limit=_exact_int(
            strategy.get("dispatch_limit", _DEFAULT_DISPATCH_LIMIT),
            field_name="dispatch_limit",
            minimum=1,
            maximum=150,
        ),
        waiting_scan_limit=_exact_int(
            strategy.get("waiting_scan_limit", _DEFAULT_WAITING_SCAN_LIMIT),
            field_name="waiting_scan_limit",
            minimum=1,
            maximum=150,
        ),
    )


def promote_dispatched_job_running(
    plugin: object,
    deliver_core,
    *,
    job_id: str,
    exec_handle_id: str,
    runner_kind: str,
) -> bool:
    """单机 V3 派发确认后立即推进到 running。

    Runner 的 ``prepare``（拉镜像 / 建 venv / pip install 等初始化）与
    ``launch``（启动用户训练代码）均已在 ``deliver_runner`` 内完成，且
    ``training.runner.execution.register`` 已把真实 ``started_at`` 写入
    ``TrainingJobAttempt``。在 ``core_commit`` 与队列 ACK 完成后直接同步推
    进到 ``running``，避免任务依赖一次性异步边沿事件而滞留在「初始化中」。
    """
    try:
        from ...repositories.job_queries import JobQueryRepository
        current_job = JobQueryRepository(plugin.ctx.data).get(str(job_id))
        if current_job is not None:
            if current_job.state == "running":
                return True
            if current_job.state != "dispatching":
                return False
    except Exception:
        pass

    started_at_ts = 0
    try:
        page = plugin.ctx.data.repository("TrainingJobAttempt").list(DataQuery(
            filters=(
                DataFilter("job_id", "eq", str(job_id)),
                DataFilter("runner_exec_handle", "eq", str(exec_handle_id)),
            ),
            ordering=(DataSort("attempt_no", "desc"),),
            page_size=1,
            select=("job_id", "runner_exec_handle", "started_at"),
        ))
        if page.records:
            fields = page.records[0].fields
            if (
                str(fields.get("job_id")) == str(job_id)
                and fields.get("runner_exec_handle") == str(exec_handle_id)
            ):
                parsed = parse_datetime_value(fields.get("started_at"))
                if parsed is not None:
                    started_at_ts = max(0, int(parsed.timestamp()))
    except Exception:
        started_at_ts = 0

    try:
        deliver_core(
            "training.job.update_state",
            {
                "actor_context": {
                    "user_id": 0,
                    "service_caller_plugin_id": "training-scheduler",
                },
                "job_id": str(job_id),
                "new_state": "running",
                "runner_exec_handle": str(exec_handle_id),
                "runner_kind": str(runner_kind),
                "started_at_ts": started_at_ts,
            },
        )
        return True
    except Exception as exc:
        Log.warning(
            "[training-scheduler] 派发确认后推进 running 失败，等待心跳/监控收敛 "
            f"job_id={job_id} handle={exec_handle_id} error={type(exc).__name__}: {exc}"
        )
        return False


def _queue_display_snapshot(repository):
    try:
        return repository.queue_display_snapshot()
    except Exception as exc:
        Log.warning(f"调度队列快照读取失败: {type(exc).__name__}")
        return None


def run_scheduler_tick_v3(
    plugin: object,
    payload: object = None,
    *,
    now: datetime | None = None,
    call_training_core=None,
) -> dict[str, object]:
    """Execute one real V3 cycle and return primitive worker-observability stats."""
    config = _planning_config(payload)
    current_time = system_now() if now is None else now
    core_call = call_training_core
    if core_call is None:
        from .. import call_training_core as core_call
    repository = SchedulerDataRepository(plugin.ctx.data)
    queue_before = _queue_display_snapshot(repository)
    adapter = SchedulerHostAdapterV3(
        plugin,
        repository,
        call_training_core=core_call,
    )
    from .dispatch_reconcile import run_due_dispatch_reconciles
    recovered = run_due_dispatch_reconciles(plugin,adapter,repository,now=current_time)
    if queue_before == {} and not recovered:
        return {
            "gang": {"scanned": 0, "gangs": 0, "dispatched": 0, "no_capacity": 0,
                     "no_runner": 0, "errors": 0, "last_error": ""},
            "scanned": 0, "prepared": 0, "replayed": 0, "no_capacity": 0, "no_runner": 0,
            "retryable": 0, "preparation_failed": 0, "dispatched": 0,
            "delivery": {"skipped": 0, "build_failed": 0, "core_ensure_retryable": 0,
                         "in_progress": 0, "compensated": 0, "uncertain": 0,
                         "core_commit_retryable": 0, "ack_retryable": 0},
            "aging": {"aged": 0, "skipped": 0, "capped": 0},
            "fair_share": {"active_allocations": 0, "unresolved_jobs": 0},
        }
    gang = dispatch_waiting_gangs_v3(
        plugin,
        repository,
        call_training_core=core_call,
        now=current_time,
        limit=config.dispatch_limit,
    )
    def notify_reserved(job_id: str) -> None:
        from ...services.queue_realtime_stream import publish_queue_job_updates

        publish_queue_job_updates((job_id,))

    result = run_single_entry_scheduler_cycle(
        repository,
        now=current_time,
        config=config,
        resolve_fair_share_job_identity=adapter.resolve_fair_share_identity,
        resolve_candidate_identity=adapter.resolve_candidate_identity,
        resolve_job=adapter.resolve_job,
        resolve_runner=adapter.resolve_runner,
        build_envelope=adapter.build_envelope,
        deliver_core=adapter.deliver_core,
        deliver_runner=adapter.deliver_runner, durable_dispatch=True,
        on_core_ensured=notify_reserved,
        verify_gpu_selection=adapter.verify_gpu_selection,
    )
    for item in result.delivery.items:
        if item.status in {"acknowledged", "ack_replayed"} and item.receipt is not None:
            promote_dispatched_job_running(
                plugin,
                adapter.deliver_core,
                job_id=item.receipt.job_id,
                exec_handle_id=item.receipt.exec_handle_id,
                runner_kind=item.receipt.runner_kind,
            )
    # Piggyback the real scheduler mutation cycle, not a separate polling job.
    # Only stable visible data changes justify events; wait-time ticking does not.
    if queue_before is not None:
        try:
            queue_after = _queue_display_snapshot(repository)
            if queue_after is not None:
                changed = {job for job in queue_before.keys() | queue_after.keys()
                           if queue_before.get(job) != queue_after.get(job)}
                if changed:
                    from ...services.queue_realtime_stream import publish_queue_job_updates
                    publish_queue_job_updates(changed)
        except Exception:
            pass
    preparation = result.preparation.counts
    delivery = result.delivery.counts
    return {
        "gang": gang,
        "scanned": preparation.scanned,
        "prepared": preparation.prepared,
        "replayed": preparation.replayed,
        "no_capacity": preparation.no_capacity,
        "no_runner": preparation.blocked_no_runner,
        "retryable": preparation.retryable,
        "preparation_failed": preparation.failed,
        "dispatched": delivery.acknowledged + delivery.ack_replayed + recovered,
        "delivery": {
            "skipped": delivery.skipped,
            "build_failed": delivery.build_failed,
            "core_ensure_retryable": delivery.core_ensure_retryable,
            "in_progress": delivery.in_progress,
            "compensated": delivery.compensated,
            "uncertain": delivery.uncertain,
            "core_commit_retryable": delivery.core_commit_retryable,
            "ack_retryable": delivery.ack_retryable,
        },
        "aging": {
            "aged": len(result.planning.aging.aged_job_ids),
            "skipped": result.planning.aging.skipped,
            "capped": result.planning.aging.capped,
        },
        "fair_share": {
            "active_allocations": result.planning.fair_share.active_allocations,
            "unresolved_jobs": len(result.planning.fair_share.unresolved_job_ids),
        },
    }


__all__ = ("promote_dispatched_job_running", "run_scheduler_tick_v3")
