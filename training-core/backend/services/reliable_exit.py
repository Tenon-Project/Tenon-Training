"""持久化的可靠输出退出登记，以及经正向静止证明后的算力释放。"""
from collections.abc import Mapping
from datetime import datetime
import re
from decimal import Decimal
from uuid import uuid4

from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, DataSort, UpdateRecord
from src.plugin_sdk.time import parse_datetime_value, system_now
from ..exceptions import Conflict, Forbidden
from ..repositories.job_queries import JobQueryRepository

_PROCESS_KEYS = frozenset({"status", "exit_code", "finished_at", "pid", "quiescence_receipt"})
_QUIESCENCE_KEYS = frozenset({"version", "workload_id", "exec_handle_id", "attempt_id",
    "generation", "pid", "finished_at", "status", "exit_code", "output_final_seq",
    "output_capture_incomplete"})


def _attempt(data, job):
    """读取任务当前执行句柄对应的最新一次尝试记录；不存在返回 None。"""
    return next(iter(data.repository("TrainingJobAttempt").list(DataQuery(filters=(
        DataFilter("job_id", "eq", str(job.id)), DataFilter("project_id", "eq", str(job.project_id)),
        DataFilter("runner_exec_handle", "eq", job.runner_exec_handle),
        DataFilter("runner_kind", "eq", job.runner_kind)),
        ordering=(DataSort("attempt_no", "desc"),), page_size=1,
        select=("runner_resource_id", "assigned_node_uuids_json", "artifact_delivery_json",
                "artifact_cleanup_pending", "state", "started_at"))).records), None)


def current_exit(data, job):
    """读取任务当前的可靠退出凭证；不满足条件返回 None，身份不符抛 Conflict。

    Args:
        data: 插件 SDK 数据客户端。
        job: 任务记录。

    Returns:
        可靠退出凭证字典；不适用时返回 None。

    Raises:
        Conflict: 凭证与当前派发不一致时抛出。
    """
    if (job is None or job.runner_kind != "venv" or len(job.assigned_node_uuids) != 1
            or not re.fullmatch(r"dispatch-[a-f0-9]{64}", job.runner_exec_handle or "")):
        return None
    return exit_from_attempt(job, _attempt(data, job))


def exit_from_attempt(job, attempt):
    if (attempt is not None and job.state in ("running", "dispatching", "allocating")
            and attempt.fields["state"] not in ("running", "dispatching")):
        # 新分配的重试在新执行句柄尚未绑定时，
        # 不得继承旧终态尝试的退出证明。
        return None
    facts = (attempt.fields["artifact_delivery_json"] or {}).get("reliable_exit") if attempt else None
    if facts is None:
        return None
    if (not isinstance(facts, Mapping) or facts.get("handle") != job.runner_exec_handle
            or facts.get("node_uuid") != str(job.assigned_node_uuids[0])
            or facts.get("project_id") != str(job.project_id)):
        raise Conflict("可靠任务退出凭证与当前派发不一致")
    return dict(facts)


def confirmed_successful_exit(facts):
    """Only a ledger-validated, quiescent successful process may outlive an incomplete capture."""
    if not facts or facts.get("released") is not True:
        return False
    process = facts.get("process") or {}
    proof = process.get("quiescence_receipt")
    return bool(isinstance(proof, Mapping) and process.get("status") == "completed"
                and type(process.get("exit_code")) is int and process["exit_code"] == 0
                and proof.get("status") == "completed"
                and type(proof.get("exit_code")) is int and proof["exit_code"] == 0
                and facts.get("handle") and proof.get("exec_handle_id") == facts["handle"]
                and proof.get("attempt_id") == facts["handle"])


def current_exit_for_id(data, job_id):
    """按任务 id 读取活动状态任务的可靠退出凭证；不适用返回 None。"""
    job = JobQueryRepository(data).get(job_id)
    if job is None or job.state not in ("running", "dispatching", "allocating"):
        return None
    return current_exit(data, job)


def _cursor(data, job_id, handle, node):
    """读取可靠输出日志游标（必须唯一）；缺失或多条时抛 Conflict。"""
    page = data.repository("TrainingReliableOutputCursor").list(DataQuery(filters=(
        DataFilter("job_id", "eq", job_id), DataFilter("exec_handle_id", "eq", handle),
        DataFilter("node_uuid", "eq", node)), page_size=2,
        select=("project_id", "runner_kind", "terminal_final_sequence", "terminal_ack_sequence",
                "capture_incomplete", "next_sequence")))
    if page.total != 1 or len(page.records) != 1:
        raise Conflict("可靠任务退出缺少唯一日志游标")
    return page.records[0].fields


def delivery_complete(data, job, facts):
    """核对可靠退出凭证与封存日志游标是否匹配（输出是否交付完整）。

    Returns:
        游标已确认到最终序列时返回 True。

    Raises:
        Conflict: 游标缺失或不匹配时抛出。
    """
    cur = _cursor(data, str(job.id), facts["handle"], facts["node_uuid"])
    if (str(cur["project_id"]) != str(job.project_id) or cur["runner_kind"] != "venv"
            or cur["terminal_final_sequence"] != facts["final_sequence"]):
        raise Conflict("可靠退出与封存游标不匹配")
    return (cur["next_sequence"] == facts["final_sequence"] + 1
            and cur["terminal_ack_sequence"] == facts["final_sequence"])


def recover_terminal_receipt(data, job):
    """从可靠退出凭证与游标恢复终态回执（含输出完整性与静止证明）。

    Returns:
        终态回执字典；无凭证时返回 None。

    Raises:
        Conflict: 身份不匹配或游标非法时抛出。
    """
    facts = current_exit(data, job)
    if not facts:
        return None
    cur = _cursor(data, str(job.id), facts["handle"], facts["node_uuid"])
    if (str(cur["project_id"]) != str(job.project_id) or cur["runner_kind"] != "venv"
            or cur["terminal_final_sequence"] != facts["final_sequence"]):
        raise Conflict("可靠退出恢复身份不匹配")
    process = facts["process"]
    ack = cur["terminal_ack_sequence"]
    if type(ack) is not int or not -1 <= ack <= min(facts["final_sequence"], cur["next_sequence"]-1):
        raise Conflict("可靠退出恢复游标非法")
    return {"status": process["status"], "exit_code": process["exit_code"],
            "finished_at": process["finished_at"], "pid": process["pid"],
            "reliable_output": True, "output_final_seq": facts["final_sequence"], "output_ack_seq": ack,
            "output_capture_incomplete": cur["capture_incomplete"],
            "logs_incomplete": bool(cur["capture_incomplete"] or ack < facts["final_sequence"]),
            **({"workload_quiescent": True, "quiescence_receipt": dict(process["quiescence_receipt"])}
               if process.get("quiescence_receipt") else {})}


def _validate_process(process):
    """严格校验进程退出证明与可选的计算资源静止证明字段。

    Returns:
        规范化后的进程证明字典。

    Raises:
        Conflict: 字段集合、类型或取值范围非法时抛出。
    """
    if (not isinstance(process, Mapping) or set(process) != _PROCESS_KEYS
            or process["status"] not in ("completed", "failed", "killed", "timeout")
            or type(process["exit_code"]) is not int or not -(2**31) <= process["exit_code"] < 2**31
            or type(process["finished_at"]) is not int or not 0 < process["finished_at"] <= int(system_now().timestamp())
            or type(process["pid"]) is not int or process["pid"] <= 0):
        raise Conflict("可靠任务进程退出证明非法")
    q = process["quiescence_receipt"]
    if q is not None and (not isinstance(q, Mapping) or set(q) != _QUIESCENCE_KEYS
            or type(q["version"]) is not int or q["version"] != 1
            or type(q["generation"]) is not int or q["generation"] < 1):
        raise Conflict("可靠任务计算资源静止证明非法")
    return {**dict(process), "quiescence_receipt": dict(q) if q is not None else None}


def record_exit(data, scope, *, final_sequence, process):
    """冻结原始分配与计费事实，仅对已验证静止的计算资源做原子释放。

    Args:
        data: 插件 SDK 数据客户端。
        scope: 派发范围（job_id、exec_handle_id、node_uuid）。
        final_sequence: 已封存的日志最终序列号。
        process: 进程退出证明。

    Returns:
        可靠退出事实字典（released 标志表示是否已释放算力）。

    Raises:
        Forbidden: 派发不匹配或静止证明与原始派发不符时抛出。
        Conflict: 身份、游标、状态或时间校验失败时抛出。
    """
    from ..scheduler.repositories import SchedulerDataRepository
    from ..scheduler.compute_resources import release_compute
    from ..repositories.dispatch_ledger import _lookup, _payload
    from ..artifact_delivery import parse_artifact_outputs
    process = _validate_process(process)
    repository = SchedulerDataRepository(data)
    with data.transaction() as tx:
        repository._acquire_job_allocation_guard(tx, scope.job_id)
        job = JobQueryRepository(tx).get(scope.job_id)
        if (job is None or job.runner_kind != "venv" or job.runner_exec_handle != scope.exec_handle_id
                or tuple(job.assigned_node_uuids) != (scope.node_uuid,)):
            raise Forbidden("可靠退出与当前任务派发不匹配")
        attempt = _attempt(tx, job)
        if attempt is None or str(attempt.fields["runner_resource_id"]) not in (str(process["pid"]), f"pid:{process['pid']}"):
            raise Conflict("可靠退出进程身份不匹配")
        cursor = _cursor(tx, scope.job_id, scope.exec_handle_id, scope.node_uuid)
        if (str(cursor["project_id"]) != str(job.project_id) or cursor["runner_kind"] != "venv"
                or cursor["terminal_final_sequence"] != final_sequence):
            raise Conflict("可靠退出必须关联已封存的日志游标")
        if (process["status"] == "completed" and process["exit_code"] != 0
                or process["status"] == "failed" and process["exit_code"] == 0 and not cursor["capture_incomplete"]):
            raise Conflict("可靠退出状态与真实退出码不一致")
        from ..repositories.cancellation_fence import pending_fence
        if pending_fence(tx, scope.job_id) is not None:
            raise Conflict("任务已有待处理取消凭证")
        original = dict(attempt.fields["artifact_delivery_json"] or {})
        prior = original.get("reliable_exit")
        if prior is not None:
            if (prior["handle"] != scope.exec_handle_id or prior["node_uuid"] != scope.node_uuid
                    or prior["final_sequence"] != final_sequence
                    or any(prior["process"][k] != process[k] for k in _PROCESS_KEYS - {"quiescence_receipt"})
                    or (prior["process"]["quiescence_receipt"] is not None and process["quiescence_receipt"] is not None
                        and prior["process"]["quiescence_receipt"] != process["quiescence_receipt"])):
                raise Conflict("可靠退出证明已冻结且不允许变化")
            if prior["released"] or process["quiescence_receipt"] is None:
                return dict(prior)
        if job.state not in ("running", "dispatching") or attempt.fields["state"] not in ("running", "dispatching"):
            raise Conflict("可靠退出只能登记当前活动尝试")
        start_time = job.started_at if job.started_at is not None else attempt.fields.get("started_at")
        # SDK repository 的 datetime 字段可能是 ISO 字符串。要求显式时区偏移：
        # 共享解析器会接受无时区的历史值，但那无法证明本次尝试的精确开始时间。
        try:
            if isinstance(start_time, str):
                if not re.search(r"(?:Z|[+-]\d{2}:\d{2})$", start_time.strip()):
                    raise ValueError("missing datetime offset")
            elif not isinstance(start_time, datetime) or start_time.utcoffset() is None:
                raise ValueError("missing datetime offset")
            parsed = parse_datetime_value(start_time)
            if parsed is None or parsed.utcoffset() is None:
                raise ValueError("invalid datetime")
            started = int(parsed.timestamp())
        except (ValueError, TypeError, OverflowError, OSError):
            raise Conflict("可靠退出缺少真实开始及结束时间") from None
        if not 0 < started <= process["finished_at"]:
            raise Conflict("可靠退出缺少真实开始及结束时间")
        facts = {"handle": scope.exec_handle_id, "node_uuid": scope.node_uuid,
                 "project_id": str(job.project_id), "final_sequence": final_sequence, "process": process,
                 "started_at": started, "allocation_ids": list(job.assigned_gpu_alloc_ids),
                 "released": False}
        q = process["quiescence_receipt"]
        if q is not None:
            ledger_row = _lookup(tx, scope.exec_handle_id)
            if ledger_row is None:
                raise Conflict("可靠退出缺少原始派发账本")
            ledger = _payload(ledger_row)
            request, intent = ledger["request"], ledger["intent"]
            if (ledger["phase"] not in ("committed", "done") or request["job_id"] != scope.job_id
                    or request["project_id"] != str(job.project_id) or request["node_uuid"] != scope.node_uuid
                    or request["exec_handle_id"] != scope.exec_handle_id or request["runner_kind"] != "venv"
                    or request["allocation_ids"] != facts["allocation_ids"]
                    or q["workload_id"] != scope.job_id or q["exec_handle_id"] != scope.exec_handle_id
                    or q["attempt_id"] != scope.exec_handle_id or q["generation"] != intent["entry_version"]
                    or any(type(q[k]) is not type(process[k]) or q[k] != process[k]
                           for k in ("pid", "finished_at", "status", "exit_code"))
                    or type(q["output_final_seq"]) is not int or q["output_final_seq"] != final_sequence
                    or type(q["output_capture_incomplete"]) is not bool
                    or q["output_capture_incomplete"] != cursor["capture_incomplete"]):
                raise Forbidden("计算资源静止证明与原始派发不匹配")
            queue = repository._terminal_queue_entry_by_job(tx.repository("QueueEntry"), scope.job_id)
            if queue is None or queue.id != intent["entry_id"] or queue.state != "dispatched" or queue.gang_id is not None:
                raise Conflict("计算资源释放队列身份变化")
            repository._guard_cancel_cleanup(tx, queue, scope.job_id)
            gpu_repo = tx.repository("GpuAllocation")
            allocations = repository._list_active_job_gpu_allocations(gpu_repo, scope.job_id)
            if sorted(str(a.id) for a in allocations) != sorted(facts["allocation_ids"]):
                raise Conflict("原始GPU分配身份变化")
            expected = {a["allocation_id"]:a for a in intent["allocations"]}
            if any(str(a.id) not in expected or str(a.gpu_device_id) != expected[str(a.id)]["gpu_device_id"]
                   or str(a.mig_slice_id or "") != expected[str(a.id)]["mig_slice_id"] for a in allocations):
                raise Conflict("原始GPU设备身份变化")
            from ..repositories.dispatch_ledger import _compute_snapshot
            live_compute = _compute_snapshot(tx,scope.job_id)
            if [{k:v for k,v in row.items() if k!="version"} for row in live_compute] != [
                    {k:v for k,v in row.items() if k!="version"} for row in ledger["compute"]]:
                raise Conflict("原始CPU/内存预留身份变化")
            facts["actual_gpu_hours"] = str(Decimal(len(allocations)) *
                Decimal(process["finished_at"] - started) / Decimal(3600))
            release_compute(tx, scope.job_id)
            repository._release_active_job_gpu_allocations(gpu_repo, allocations)
            facts["released"] = True
        updated = {**original, "reliable_exit": facts}
        updates = {"artifact_delivery_json": updated}
        outputs = parse_artifact_outputs(job.repro_bundle.get("artifact_outputs", []))
        if outputs and confirmed_successful_exit(facts):
            if "process_terminal" not in updated:
                event = {"job_id": scope.job_id, "handle_id": scope.exec_handle_id, "runner_kind":"venv",
                         "node_uuid":scope.node_uuid, "started_at":started, "finished_at":process["finished_at"],
                         "exit_code":0, "state":"completed", "ts":process["finished_at"]*1000}
                if cursor["capture_incomplete"]:
                    event["logs_incomplete"] = True
                updated["process_terminal"] = {"event":event, "staged_at":system_now().isoformat(),
                                               "event_id":uuid4().hex}
            updates["artifact_cleanup_pending"] = True
        tx.repository("TrainingJobAttempt").update(attempt.key, UpdateRecord(updates), expected_version=attempt.version)
        event_type = ("training.job.reliable_exit.compute_released" if prior is not None
                      else "training.job.reliable_exit.recorded")
        # 已提交的领域记录驱动既有持久 outbox 与正常任务遥测流；
        # 不发出虚假的原始状态迁移事件。
        tx.repository("JobOutboxEvent").create(CreateRecord({
            "aggregate_id": scope.job_id, "project_id": str(job.project_id),
            "event_type": event_type,
            "payload_json": {"job_id":scope.job_id,"project_id":str(job.project_id),
                             "actor_user_id":int(job.submitted_by_user_id),
                             "compute_released":facts["released"]},"published":False,
        }), idempotency_key=f"reliable-exit:{scope.exec_handle_id}:{'release' if prior is not None else 'record'}",
            select=("event_type",))
        return dict(facts)
