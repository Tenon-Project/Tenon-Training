"""等待中 gang（多节点分布式）任务的重启安全真实宿主派发编排。"""
from __future__ import annotations

from datetime import datetime, timedelta
from hashlib import sha256

from src.plugin_sdk.time import system_now
from src.plugin_sdk.workload import RunnerDispatchReceipt
from src.plugin_sdk import Log
from src.plugin_sdk.security import safe_error
from src.plugin_sdk.runner_dispatch import RunnerDispatchCompensatedError

from ..repositories import QueueEntryRecord, SchedulerDataRepository, SingleEntryDispatchCandidate
from .gang_dispatch_v3 import GangDispatchRequest, prepare_gang_dispatch
from .rendezvous_secret_binding_v3 import ensure_persisted_gang_rendezvous_secret
from .scheduler_host_adapter_v3 import SchedulerHostAdapterV3, gpu_min_memory_bytes
from .scheduler_tick_v3 import DispatchAllocation, SingleEntryDispatchIntent


def _text(value: object, *, field_name: str, maximum: int = 128) -> str:
    """严格校验标识文本：非空、无空白与控制字符、长度受限且可 UTF-8 编码。"""
    if (
        type(value) is not str
        or value != value.strip()
        or not value
        or len(value) > maximum
        or any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ValueError(f"{field_name} 无效")
    value.encode("utf-8")
    return value


def _exact_int(value: object, *, field_name: str, minimum: int, maximum: int) -> int:
    """严格校验整数值在闭区间内。"""
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{field_name} 无效")
    return value


def _gang_dispatch_id(gang_id: str) -> str:
    """由 gang ID 派生稳定的 64 位十六进制派发标识，用于跨重启幂等。"""
    return sha256(f"training-scheduler:gang:{gang_id}".encode("ascii")).hexdigest()


def gang_root_handle(gang_id: str) -> str:
    """构造 gang 根执行句柄，供终态事件与取消清理定位根进程。"""
    return f"dispatch-{_gang_dispatch_id(gang_id)}"


def _core_request(
    *,
    preparation,
    payload: dict[str, object],
    runner_kind: str,
    runner_plugin_id: str,
    master_node_uuid: str,
    transitioned_at: datetime,
) -> dict[str, object]:
    """构造提交给 Core 的 gang 派发请求，含期望任务版本与全部分配 ID。"""
    allocation_ids = sorted(allocation.id for allocation in preparation.allocations)
    return {
        "project_id": _text(payload.get("project_id"), field_name="project_id", maximum=64),
        "job_id": preparation.entry.job_id,
        "node_uuid": master_node_uuid,
        "expected_job_version": _exact_int(
            payload["version"] - {"allocating": 1, "dispatching": 2}.get(payload["state"], 0),
            field_name="job version",
            minimum=0,
            maximum=2**63 - 1,
        ),
        "dispatch_id": _gang_dispatch_id(preparation.gang.id),
        "runner_kind": runner_kind,
        "runner_plugin_id": runner_plugin_id,
        "exec_handle_id": gang_root_handle(preparation.gang.id),
        "allocation_ids": allocation_ids,
        "transitioned_at": transitioned_at.isoformat(),
    }


def _validate_core(value: object, request: dict[str, object], operation: str) -> None:
    """校验 Core 侧 ensure/commit 回执与请求身份一致；列表字段转为可变副本比对。"""
    from .scheduler_delivery_v3 import _validate_core_result

    callback = {
        key: list(item) if type(item) is list else item
        for key, item in request.items()
    }
    _validate_core_result(
        value,
        request=request,
        callback_request=callback,
        operation=operation,
    )


def _receipt(value: object, *, payload: dict[str, object], node_uuid: str) -> RunnerDispatchReceipt:
    """把 Runner 回执解析为冻结 DTO，并核对派发身份与目标节点一致。

    Args:
        value: Runner 返回的原始回执，须为精确 dict。
        payload: 成员派发 payload，提供期望的派发身份字段。
        node_uuid: 该成员的目标节点 UUID。

    Returns:
        校验通过的 RunnerDispatchReceipt。

    Raises:
        TypeError: 回执不是精确 dict。
        ValueError: 回执身份字段与期望不符。
    """
    if type(value) is not dict:
        raise TypeError("gang Runner 回执必须是精确 dict")
    receipt = RunnerDispatchReceipt(
        dispatch_id=value.get("dispatch_id"),
        job_id=value.get("job_id"),
        runner_kind=value.get("runner_kind"),
        runner_plugin_id=value.get("runner_plugin_id"),
        exec_handle_id=value.get("exec_handle_id"),
        node_uuid=value.get("node_uuid"),
        resource_id=value.get("resource_id"),
    )
    if (
        receipt.dispatch_id != payload["dispatch_id"]
        or receipt.job_id != payload["job_id"]
        or receipt.runner_kind != payload["runner_kind"]
        or receipt.runner_plugin_id != payload["runner_plugin_id"]
        or receipt.node_uuid != node_uuid
    ):
        raise ValueError("gang Runner 回执身份不匹配")
    return receipt


def _job_request(
    adapter: SchedulerHostAdapterV3,
    candidate: SingleEntryDispatchCandidate | QueueEntryRecord,
    *,
    rendezvous_port: int,
) -> tuple[dict[str, object], GangDispatchRequest, str]:
    """读取权威任务载荷并组装 gang 派发请求。

    Args:
        adapter: 调度器宿主适配器，提供任务载荷与放置策略解析。
        candidate: 待派发的队列条目或单条目派发候选。
        rendezvous_port: 已认领的 rendezvous 主节点端口。

    Returns:
        (原始任务载荷, gang 派发请求, runner 类型) 三元组。

    Raises:
        LookupError: 权威任务不存在。
        ValueError: 任务状态不可派发、成员数少于 2、runner 非 Docker 或字段非法。
        TypeError: node_constraint.gpu_counts 不是精确 dict。
    """
    payload = adapter._job_payload(candidate.job_id)
    if payload is None:
        raise LookupError("gang authoritative job 不存在")
    if payload.get("dataset_archive_pending") is True:
        from .scheduler_preparation_v3 import DatasetPreparationPendingError
        raise DatasetPreparationPendingError("正在准备数据集归档")
    if payload.get("state") not in {"queued", "allocating", "dispatching"}:
        raise ValueError("分布式任务状态无法派发")
    gpu = adapter._gpu_request(payload)
    constrained = adapter._node_constraint(payload)
    node_constraint = payload.get("node_constraint_json", payload.get("node_constraint", {}))
    gpu_counts = node_constraint.get("gpu_counts", {})
    if type(gpu_counts) is not dict:
        raise TypeError("node_constraint.gpu_counts 必须是精确 dict")
    if len(constrained) < 2:
        raise ValueError("非 gang job")
    env = adapter._env_spec(payload)
    runner_kind = _text(
        payload.get("runner_kind") or env.get("kind"),
        field_name="runner_kind",
        maximum=32,
    )
    if runner_kind != "docker":
        raise ValueError("分布式任务只支持 Docker Runner")
    online_nodes, compute, scope = adapter._placement(payload, constrained, env_spec=env)
    request = GangDispatchRequest(
        entry_id=candidate.id,
        job_id=candidate.job_id,
        expected_members=len(constrained),
        gpus_per_member=_exact_int(
            gpu.get("count"),
            field_name="gpu count",
            minimum=1,
            maximum=500,
        ),
        gpu_vendor=_text(gpu.get("vendor"), field_name="gpu vendor", maximum=32),
        min_gpu_memory_bytes=gpu_min_memory_bytes(gpu),
        runner_kind=runner_kind,
        rendezvous_master_port=rendezvous_port,
        online_node_uuids=online_nodes,
        scope=scope,
        node_uuids=constrained,
        gpu_model=gpu.get("model", ""),
        gpu_counts=tuple(gpu_counts.items()),
        compute=compute,
    )
    return payload, request, runner_kind


def dispatch_waiting_gangs_v3(
    plugin: object,
    repository: SchedulerDataRepository,
    *,
    call_training_core,
    now: datetime | None = None,
    limit: int = 50,
) -> dict[str, object]:
    """派发一页有界的等待中 gang 任务；非 gang 候选留给单条目调度周期处理。

    Args:
        plugin: training-core 插件实例，提供 runner 解析、委托调用与事件发布能力。
        repository: 调度器声明式数据仓储。
        call_training_core: 调用 Core 服务的回调，用于 ensure/commit 与成员委托。
        now: 时间基准，缺省取系统当前时间，必须带时区。
        limit: 单轮扫描上限，取值 1..150。

    Returns:
        统计字典，含 scanned、gangs、dispatched、no_capacity、no_runner、errors 与 last_error。

    Raises:
        ValueError: now 不带时区或 limit 越界。
    """
    current_time = system_now() if now is None else now
    if current_time.tzinfo is None or current_time.utcoffset() is None:
        raise ValueError("now 必须带时区")
    page_limit = _exact_int(limit, field_name="limit", minimum=1, maximum=150)
    adapter = SchedulerHostAdapterV3(
        plugin,
        repository,
        call_training_core=call_training_core,
    )
    retries = tuple(entry for entry in repository.list_queue_entries(states=("allocating",), limit=page_limit)
                    if entry.gang_id is not None)
    candidates = retries + repository.list_waiting_single_entry_dispatch_candidates(limit=page_limit)
    stats: dict[str, object] = {
        "scanned": len(candidates),
        "gangs": 0,
        "dispatched": 0,
        "no_capacity": 0,
        "no_runner": 0,
        "errors": 0,
        "last_error": "",
    }
    for candidate in candidates:
        # A gang discovery pass must never materialize dataset refs for an
        # ordinary single-node candidate.
        raw_payload = adapter._job_payload(candidate.job_id, include_dataset_refs=False)
        if raw_payload is None:
            continue
        try:
            constrained = adapter._node_constraint(raw_payload)
        except Exception as exc:
            Log.error(
                f"[training-scheduler/gang-v3] dispatch failed "
                f"job_id={candidate.job_id}: {safe_error(exc)}",
            )
            stats["errors"] += 1
            continue
        if len(constrained) < 2:
            continue
        try:
            raw_payload = adapter._job_payload(candidate.job_id)
        except Exception as exc:
            Log.error(f"[training-scheduler/gang-v3] archive resolution failed job_id={candidate.job_id}: {safe_error(exc)}")
            stats["errors"] += 1
            continue
        if raw_payload is None:
            continue
        if raw_payload.get("dataset_archive_pending") is True:
            if candidate.state == "waiting":
                repository.record_capacity_wait(candidate, "preparation:正在准备数据集归档")
            continue
        stats["gangs"] = int(stats["gangs"]) + 1
        limits = (
            _exact_int(raw_payload.get(field, 0), field_name=field, minimum=0, maximum=7 * 24 * 3600)
            for field in ("timeout_seconds", "max_runtime_seconds")
        )
        timeout = min((seconds for seconds in limits if seconds), default=7 * 24 * 3600)
        claim = repository.claim_gang_rendezvous_port(
            owner_job_id=candidate.job_id,
            now=current_time,
            expires_at=current_time + timedelta(seconds=timeout),
        )
        try:
            payload, request, runner_kind = _job_request(
                adapter,
                candidate,
                rendezvous_port=claim.lease.port,
            )
            outcome = prepare_gang_dispatch(
                repository,
                request=request,
                resolve_runner=plugin.host_resolve_runner,
            )
            if outcome.status == "no_capacity":
                repository.release_gang_rendezvous_port(
                    owner_job_id=candidate.job_id,
                    lease_id=claim.lease.lease_id,
                    generation=claim.lease.generation,
                    released_at=current_time,
                )
                repository.record_capacity_wait(candidate, "capacity:可用节点暂时无法同时满足多节点任务的资源要求")
                stats["no_capacity"] = int(stats["no_capacity"]) + 1
                continue
            if outcome.status == "no_runner":
                repository.release_gang_rendezvous_port(
                    owner_job_id=candidate.job_id,
                    lease_id=claim.lease.lease_id,
                    generation=claim.lease.generation,
                    released_at=current_time,
                )
                stats["no_runner"] = int(stats["no_runner"]) + 1
                continue
            preparation = outcome.preparation
            repository.bind_gang_rendezvous_port(
                lease_id=claim.lease.lease_id,
                generation=claim.lease.generation,
                gang_id=preparation.gang.id,
                now=current_time,
            )
            secret = ensure_persisted_gang_rendezvous_secret(
                plugin,
                repository,
                gang_id=preparation.gang.id,
                root_job_id=candidate.job_id,
                expires_at=current_time + timedelta(seconds=timeout),
                now=current_time,
            )
            plans = preparation.member_plans
            master_node = plans[0].node_uuid
            master_address = f"sm-training-{preparation.gang.id}-0"
            transitioned_at = preparation.entry.state_changed_at or current_time
            core_request = _core_request(
                preparation=preparation,
                payload=payload,
                runner_kind=runner_kind,
                runner_plugin_id=outcome.runner_plugin_id,
                master_node_uuid=master_node,
                transitioned_at=transitioned_at,
            )
            ensured = call_training_core(
                "training.job.dispatch.ensure.v3",
                dict(core_request),
            )
            _validate_core(ensured, core_request, "ensure")
            leases = call_training_core(
                "training.job.gang.members.ensure",
                {
                    "job_id": candidate.job_id, "gang_id": preparation.gang.id,
                    "members": [{"node_uuid": plan.node_uuid, "dispatch_id": plan.dispatch_id} for plan in plans],
                },
            )
            if (type(leases) is not dict or set(leases) != {"members", "network", "network_previously_ready"}
                    or type(leases["network_previously_ready"]) is not bool):
                raise ValueError("分布式派发委托回执无效")
            delegations = leases["members"]
            if type(delegations) is not dict or set(delegations) != {plan.dispatch_id for plan in plans}:
                raise ValueError("分布式成员委托回执无效")
            network = plugin.call_plugin_api_delegated(
                outcome.runner_plugin_id, "training.runner.gang.network.prepare",
                _text(leases["network"], field_name="分布式网络委托", maximum=4096),
                f"training-network:{preparation.gang.id}",
                {"job_id": candidate.job_id, "gang_id": preparation.gang.id,
                 "nodes": [plan.node_uuid for plan in plans], "port": preparation.gang.rendezvous_master_port},
            )
            call_training_core(
                "training.job.gang.network.record",
                job_id=candidate.job_id, gang_id=preparation.gang.id, report=network,
            )
            if type(network) is dict and network.get("ready") is False and not leases["network_previously_ready"]:
                from .terminal_events_v3 import _release_gang_rendezvous, handle_runner_exec_state_changed_v3

                timestamp = int(current_time.timestamp())
                handle_runner_exec_state_changed_v3(plugin, {
                    "job_id": candidate.job_id, "handle_id": core_request["exec_handle_id"],
                    "runner_kind": runner_kind, "state": "failed", "node_uuid": master_node,
                    "started_at": timestamp, "finished_at": timestamp,
                    "failure_type": "infrastructure", "failure_reason": "分布式任务网络预检未通过",
                })
                repository.abort_gang(preparation.gang.id)
                _release_gang_rendezvous(plugin, repository, preparation.gang.id)
            if type(network) is not dict or network.get("ready") is not True:
                raise ValueError("分布式网络预检未通过")
            by_id = {allocation.id: allocation for allocation in preparation.allocations}
            world_size = sum(len(plan.allocation_ids) for plan in plans)
            rank_offset = 0
            compensated_from = None
            for index, plan in enumerate(plans):
                intent = SingleEntryDispatchIntent(
                    entry_id=preparation.entry.id,
                    job_id=candidate.job_id,
                    project_id=_text(payload.get("project_id"), field_name="project_id", maximum=64),
                    job_version=core_request["expected_job_version"],
                    entry_version=plan.queue_entry_version,
                    transitioned_at=transitioned_at,
                    runner_kind=runner_kind,
                    runner_plugin_id=outcome.runner_plugin_id,
                    node_uuid=plan.node_uuid,
                    allocations=tuple(
                        DispatchAllocation(
                            allocation_id=by_id[allocation_id].id,
                            gpu_device_id=by_id[allocation_id].gpu_device_id,
                            mig_slice_id=by_id[allocation_id].mig_slice_id,
                            state=by_id[allocation_id].state,
                        )
                        for allocation_id in plan.allocation_ids
                    ),
                )
                member_payload = adapter.build_envelope(intent).to_event_payload()
                member_payload["dispatch_id"] = plan.dispatch_id
                assignment = member_payload["allocation"]["assignments"][0]
                assignment["rendezvous"] = {
                    "gang_id": preparation.gang.id,
                    "master_addr": master_address,
                    "master_port": preparation.gang.rendezvous_master_port,
                    "world_size": world_size,
                    "rank": rank_offset,
                    "node_rank": plan.rank,
                    "rdzv_secret": secret.material.value,
                }
                rank_offset += len(plan.allocation_ids)
                try:
                    raw_receipt = adapter.deliver_runner(
                        plan.runner_plugin_id,
                        "training.runner.dispatch.v3",
                        _text(delegations[plan.dispatch_id], field_name="分布式成员委托", maximum=4096),
                        member_payload,
                    )
                except RunnerDispatchCompensatedError:
                    compensated_from = index
                    break
                _receipt(raw_receipt, payload=member_payload, node_uuid=plan.node_uuid)
            committed = call_training_core(
                "training.job.dispatch.commit.v3",
                dict(core_request),
            )
            _validate_core(committed, core_request, "commit")
            repository.mark_gang_dispatched(
                preparation.gang.id,
                rendezvous_master_addr=master_address,
            )
            if compensated_from is not None:
                from .terminal_events_v3 import handle_runner_exec_state_changed_v3

                timestamp = int(system_now().timestamp())
                for plan in plans[compensated_from:]:
                    handle_runner_exec_state_changed_v3(plugin, {
                        "job_id": candidate.job_id, "gang_id": preparation.gang.id,
                        "handle_id": f"dispatch-{plan.dispatch_id}", "runner_kind": runner_kind,
                        "state": "failed", "node_uuid": plan.node_uuid, "started_at": timestamp,
                        "finished_at": timestamp, "failure_type": "infrastructure",
                        "failure_reason": "分布式成员启动失败",
                    })
                current_entry = repository.get_queue_entry_by_job(candidate.job_id)
                if current_entry is not None and current_entry.state == "allocating":
                    repository.mark_queue_entry_dispatched(preparation.entry.id)
                raise ValueError("分布式成员启动失败")
            repository.mark_queue_entry_dispatched(preparation.entry.id)
            fresh_gang = repository.get_gang_set(preparation.gang.id)
            if fresh_gang is not None and fresh_gang.state == "ready":
                from .scheduler_live_v3 import promote_dispatched_job_running
                promote_dispatched_job_running(
                    plugin,
                    adapter.deliver_core,
                    job_id=candidate.job_id,
                    exec_handle_id=gang_root_handle(preparation.gang.id),
                    runner_kind=runner_kind,
                )
            stats["dispatched"] = int(stats["dispatched"]) + 1
        except Exception as exc:
            Log.error(
                f"[training-scheduler/gang-v3] dispatch failed "
                f"job_id={candidate.job_id}: {safe_error(exc)}",
            )
            stats["errors"] = int(stats["errors"]) + 1
            stats["last_error"] = safe_error(exc)
    return stats


__all__ = ("dispatch_waiting_gangs_v3", "gang_root_handle")
