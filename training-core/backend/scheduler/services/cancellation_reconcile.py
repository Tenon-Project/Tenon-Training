"""在 worker/Node 重启后重试被闸门锁定的取消清理与持久回执。"""
from __future__ import annotations

from datetime import timedelta
from src.plugin_sdk import Log
from src.plugin_sdk.data import DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord
from src.plugin_sdk.errors import PluginConflictError
from src.plugin_sdk.events import PluginEvent
from src.plugin_sdk.time import parse_datetime_value, system_now
from ...repositories.cancellation_fence import (
    ACK_EVENT, MARKER, _FENCE_EVENT, _payload, cleanup_receipt, pending_fence, wire_fence,
)
from ..repositories import SchedulerDataRepository
from ..compute_resources import active_reservations

SCAN_TASK = "training_core.scan_pending_cancellations"
RETRY_TASK = "training_core.retry_pending_cancellation"
_PENDING = "cancel-reconcile-pending"
_DONE = "cancel-reconcile-done"
# Node 停止超时 60s + 串行清理 600s，再预留传输与 worker 开销。
_CLAIM_SECONDS = 900
_BACKOFF = (5, 15, 30, 60, 120, 300)
_FIELDS = ("id", "aggregate_id", "project_id", "event_type", "payload_json", "idempotency_key",
           "published", "publish_claim_token", "publish_claimed_at", "failure_count", "last_attempted_at")


def _backoff(attempts: int) -> int:
    """按尝试次数返回递增的重试退避秒数，超出档位后取最大间隔。"""
    return _BACKOFF[min(max(attempts - 1, 0), len(_BACKOFF) - 1)]


def _eligible(row, now) -> bool:
    """判断 outbox 行是否处于可重试的取消闸门状态且租约已到期。"""
    if row is None or row.fields["event_type"] != _FENCE_EVENT or row.fields["published"] is not True:
        return False
    if row.fields.get("publish_claim_token") not in ("", _PENDING):
        return False
    due = parse_datetime_value(row.fields.get("publish_claimed_at"))
    return due is None or due <= now


def _get(data, fence_id):
    """按主键读取取消闸门对应的 outbox 行。"""
    return data.repository("JobOutboxEvent").get(key=RecordKey(str(fence_id)), select=_FIELDS)


def _current(data, fence):
    """读取闸门绑定的当前任务与队列条目，并校验身份与绑定关系未漂移。

    Raises:
        ValueError: 任务或队列条目缺失，或项目、执行句柄、节点绑定与闸门不符。
    """
    job = data.repository("TrainingJob").get(key=RecordKey(fence["job_id"]),
        select=("project_id", "state", "runner_kind", "runner_exec_handle", "assigned_node_uuids_json",
                "submitted_by_user_id", "actual_gpu_hours"))
    entry = data.repository("QueueEntry").get(key=RecordKey(fence["entry_id"]),
        select=("job_id", "state", "last_error"))
    if (job is None or entry is None or str(job.fields["project_id"]) != fence["project_id"]
            or str(entry.fields["job_id"]) != fence["job_id"]
            or job.fields["runner_kind"] != "venv" or job.fields["runner_exec_handle"] != fence["exec_handle"]
            or tuple(job.fields.get("assigned_node_uuids_json") or ()) != (fence["node_uuid"],)):
        raise ValueError("持久取消请求与当前任务或节点绑定不符")
    return job, entry


def _done(data, fence, job, entry, receipt):
    """判定取消清理是否已完全收敛：状态终态、GPU 已结算且无残留分配与预留。"""
    if (receipt is None or job.fields["state"] != "cancelled" or job.fields["actual_gpu_hours"] is None
            or entry.fields["state"] != "done"):
        return False
    active = data.repository("GpuAllocation").list(DataQuery(
        filters=(DataFilter("job_id", "eq", fence["job_id"]), DataFilter("state", "in", ("reserved", "active"))),
        page_size=1, select=("job_id", "state"),
    ))
    return not active.records and not tuple(active_reservations(data, DataFilter("job_id", "eq", fence["job_id"])))


def _enqueue(plugin, row):
    """把取消闸门行按 fence 版本入队重试任务，以幂等键防止重复派发。"""
    task = {"fence_id": str(row.key.id), "expected_version": row.version}
    plugin.host_enqueue_task("default", RETRY_TASK, task,
        idempotency_key=f"cancel-reconcile:{row.key.id}:{row.version}")


def enqueue_cancel_fence(plugin, job_id):
    """事件紧急路径：与周期扫描使用同一套 CAS/版本重试任务。"""
    now = system_now()
    data = plugin.ctx.data
    result = data.repository("JobOutboxEvent").list(DataQuery(
        filters=(DataFilter("idempotency_key", "eq", "cancel-cleanup:" + job_id),),
        page_size=2, select=_FIELDS,
    ))
    if len(result.records) != 1:
        raise ValueError("取消请求缺少持久闸门")
    row = result.records[0]
    if _eligible(row, now):
        _enqueue(plugin, row)


def scan_pending_cancellations(plugin, payload):
    """周期扫描待重试的取消闸门并入队，返回本轮入队数量。

    Args:
        plugin: training-core 插件实例，提供数据网关与任务队列。
        payload: worker 任务载荷，必须是空字典。

    Returns:
        含 queued 计数的结果字典。

    Raises:
        ValueError: payload 不是空字典对象。
    """
    if type(payload) is not dict or payload:
        raise ValueError("invalid cancellation scan payload")
    now = system_now()
    repository = plugin.ctx.data.repository("JobOutboxEvent")
    seen = set()
    queued = 0
    # 每个查询都命中既有的事件/认领字段索引，彼此独立设界。
    # 内部闸门行仍保持 published=True；普通发布器会忽略它们。
    for token in ("", _PENDING):
        for due in (DataFilter("publish_claimed_at", "is_null", True),
                    DataFilter("publish_claimed_at", "lt", now)):
            page = repository.list(DataQuery(
                filters=(DataFilter("event_type", "eq", _FENCE_EVENT), DataFilter("published", "eq", True),
                         DataFilter("publish_claim_token", "eq", token), due),
                page_size=25, ordering=(DataSort("created_at"), DataSort("id")), select=_FIELDS,
            ))
            for row in page.records:
                key = str(row.key.id)
                if key in seen or not _eligible(row, now):
                    continue
                seen.add(key)
                try:
                    _enqueue(plugin, row)
                    queued += 1
                except Exception as exc:
                    Log.warning(f"[training-core] cancellation retry enqueue failed: {type(exc).__name__}")
    return {"queued": queued}


def retry_pending_cancellation(plugin, payload):
    """按 CAS 认领单个取消闸门并重放清理，收敛状态、结算与资源释放。

    Args:
        plugin: training-core 插件实例。
        payload: 重试载荷，必须恰好含 fence_id 与非负整数 expected_version。

    Returns:
        状态字典：stale 表示版本或资格已失效，superseded 表示被更新的认领取代，
        done/retry 表示本轮是否收敛。

    Raises:
        ValueError: payload 结构非法或取消闸门身份发生变化。
    """
    if (type(payload) is not dict or set(payload) != {"fence_id", "expected_version"}
            or type(payload["fence_id"]) is not str or not payload["fence_id"]
            or type(payload["expected_version"]) is not int):
        raise ValueError("invalid cancellation retry payload")
    now = system_now()
    data = plugin.ctx.data
    fence_id = payload["fence_id"]
    with data.transaction() as tx:
        row = _get(tx, fence_id)
        if not _eligible(row, now) or row.version != payload["expected_version"]:
            return {"status": "stale"}
        job_id = str(row.fields["aggregate_id"])
        fence = _payload(row, job_id)
        if pending_fence(tx, job_id) != fence:
            raise ValueError("取消闸门身份变化")
        SchedulerDataRepository(data)._acquire_job_allocation_guard(tx, job_id)
        current = _get(tx, fence_id)
        if not _eligible(current, now) or current.version != row.version:
            return {"status": "stale"}
        attempts = min(int(row.fields.get("failure_count") or 0) + 1, 2**31-1)
        # 先持久化认领再发出任何外部 Node/Runner 事件：崩溃或长时间动作
        # 不会重复击打同一代次；认领到期后由后续扫描重试。
        claim = tx.repository("JobOutboxEvent").update(RecordKey(fence_id), UpdateRecord({
            "publish_claim_token": _PENDING, "publish_claimed_at": now + timedelta(seconds=_CLAIM_SECONDS),
            "failure_count": attempts, "last_attempted_at": now,
        }), expected_version=row.version, select=("version",))
    error = ""
    completed = False
    try:
        job, entry = _current(data, fence)
        receipt = cleanup_receipt(data, job_id)
        if _done(data, fence, job, entry, receipt):
            completed = True
        elif receipt is not None:
            # 已证实的清理：绝不再触碰 Node，只重放持久化的原始回执，
            # 直到状态、结算与资源释放全部收敛。
            from .terminal_events_v3 import handle_cancel_cleanup_confirmed_v3
            handle_cancel_cleanup_confirmed_v3(plugin, PluginEvent(ACK_EVENT, receipt, "training-core"))
        else:
            if (job.fields["state"] not in {"allocating", "dispatching", "running"}
                    or entry.fields["state"] not in {"allocating", "dispatched"}
                    or entry.fields["last_error"] != MARKER):
                raise ValueError("取消任务当前状态不允许重发节点清理")
            request = wire_fence(fence)
            request["actor_context"] = {"user_id": int(job.fields["submitted_by_user_id"]), "service_caller_plugin_id": "training-scheduler"}
            # 严格宿主事件传输：订阅方失败不能被静默当作清理已确认。
            plugin.publish_event_strict("training.scheduler.job.cancel_requested", request)
        job, entry = _current(data, fence)
        completed = _done(data, fence, job, entry, cleanup_receipt(data, job_id))
    except Exception as exc:
        error = type(exc).__name__
        Log.warning(f"[training-core] pending cancellation retained: {error}")
    try:
        data.repository("JobOutboxEvent").update(RecordKey(fence_id), UpdateRecord({
            "publish_claim_token": _DONE if completed else _PENDING,
            "publish_claimed_at": None if completed else system_now() + timedelta(seconds=_backoff(attempts)),
            "last_error": "" if completed else error,
        }), expected_version=claim.version, select=("version",))
    except PluginConflictError:
        # 更新的协调认领已接管恢复流程，绝不覆盖它。
        return {"status": "superseded"}
    return {"status": "done" if completed else "retry", "attempts": attempts}
