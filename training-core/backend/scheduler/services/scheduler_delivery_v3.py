"""Scheduler V3 准备批次到 Runner 回执及本地 ACK 的严格消费边界。"""

from __future__ import annotations

from src.plugin_sdk.optional_member import read_optional_member
import traceback
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from unicodedata import category as unicode_category

from src.plugin_sdk import Log
from src.plugin_sdk.data import DataTransaction
from src.plugin_sdk.runner_dispatch import (
    RunnerDispatchCompensatedError,
    RunnerDispatchInProgressError,
    RunnerDispatchUncertainError,
)
from src.plugin_sdk.workload import RunnerDispatchReceipt

from ..repositories import SchedulerDataRepository
from .scheduler_preparation_v3 import (
    SchedulerPreparationBatch,
    SchedulerPreparationFailure,
    _DATASET_LIMIT_FAILURE_CODE,
    _DATASET_INTEGRITY_FAILURE_CODE,
)
from .scheduler_runner_envelope_v3 import RunnerDispatchEnvelope
from .scheduler_tick_v3 import (
    DispatchAcknowledgement,
    GpuIndexPendingError,
    DispatchAllocation,
    SingleEntryDispatchIntent,
    SingleEntryDispatchOutcome,
    acknowledge_single_entry_dispatch,
)


_RUNNER_DISPATCH_API = "training.runner.dispatch.v3"
# 同一任务连续因「可安全重试」的派发失败而回退的次数上限。补偿失败通常源于
# 节点侧确定性条件（缺 systemd-run、入口文件不存在、隔离能力未就绪），重试
# 不会自愈；没有上限时任务会一直停在 allocating 并无限新建 attempt，还会长期
# 占用派发名额把后续任务挤在 waiting。
_COMPENSATED_RETRY_LIMIT = 5
_PREPARATION_STATUSES = frozenset({
    "prepared",
    "replayed",
    "no_capacity",
    "blocked_no_runner",
    "retryable",
    "failed",
})
_DELIVERY_STATUSES = frozenset({
    "skipped",
    "build_failed",
    "core_ensure_retryable",
    "in_progress",
    "compensated",
    "uncertain",
    "core_commit_retryable",
    "ack_retryable",
    "acknowledged",
    "ack_replayed",
})
_DISPATCH_PREPARATION_STATUSES = frozenset({"prepared", "replayed"})
_RECEIPT_STATUSES = frozenset({
    "core_commit_retryable",
    "ack_retryable",
    "acknowledged",
    "ack_replayed",
})
_ACK_STATUSES = frozenset({"acknowledged", "ack_replayed"})
_RECEIPT_FIELDS = frozenset({
    "dispatch_id",
    "job_id",
    "runner_kind",
    "runner_plugin_id",
    "exec_handle_id",
    "node_uuid",
    "resource_id",
})
_CORE_ENSURE_API = "training.job.dispatch.ensure.v3"
_CORE_COMMIT_API = "training.job.dispatch.commit.v3"
_CORE_REQUEST_FIELDS = frozenset({
    "project_id",
    "job_id",
    "node_uuid",
    "expected_job_version",
    "dispatch_id",
    "runner_kind",
    "runner_plugin_id",
    "exec_handle_id",
    "allocation_ids",
    "transitioned_at",
})
_CORE_RESPONSE_FIELDS = frozenset({
    "phase", "replayed", "delegation_reference", "job",
})
_CORE_JOB_FIELDS = frozenset({
    "job_id",
    "project_id",
    "state",
    "version",
    "runner_kind",
    "runner_plugin_id",
    "dispatch_id",
    "exec_handle_id",
    "node_uuid",
    "allocation_ids",
    "state_changed_at",
})


def _log_delivery_exception(*, phase: str, job_id: str, exc: Exception) -> None:
    """记录一次交付失败，保留可用于定位的原因与堆栈。

    宿主插件异常包装成 ``PluginExecutionError`` 时既不是 RuntimeError 也不是
    TypeError/ValueError，早先只按这三个类型取 detail，结果外层日志只剩
    ``error=PluginExecutionError``，真实原因（节点返回、补偿失败等）完全丢失。
    这里对所有异常都取 ``str(exc)``，并在 debug 级别保留 traceback。
    """
    detail = str(exc).strip()
    suffix = f": {detail[:400]}" if detail else ""
    Log.error(
        "[training-scheduler] delivery failed "
        f"phase={phase} job_id={job_id} "
        f"error={type(exc).__name__}{suffix}"
    )
    Log.debug(
        "[training-scheduler] delivery failure traceback "
        f"phase={phase} job_id={job_id}\n{_format_exception(exc)}"
    )


def _format_exception(exc: BaseException) -> str:
    """把异常格式化为完整 traceback 文本。"""
    return "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))


_PERMANENT_LAUNCH_FAILURES = {
    "RunnerQuotaConflictError": ("disk_quota_conflict", "节点现有配额卷与环境容量不兼容。请保留原配额、迁移到新目录，或检查节点扩容工具。"),
    "RunnerQuotaUnavailableError": ("disk_quota_unavailable", "节点缺少 CAP_SYS_ADMIN，无法挂载磁盘配额卷。请配置文件系统项目配额或改选节点。"),
    "RunnerIsolationAccountUnavailableError": ("isolation_account_unavailable", "节点无权创建 Venv 隔离账户。请改选支持创建隔离账户的节点，或联系管理员检查节点服务权限。"),
    "RunnerEntrypointMissingError": ("entrypoint_missing", "FileNotFoundError：训练入口文件不存在或环境中未安装对应命令，请检查代码版本、工作目录和启动命令。"),
    "RunnerDependencyMissingError": ("dependency_missing", "ModuleNotFoundError：训练启动依赖缺失，请检查所选环境及依赖配置。"),
    "RunnerLaunchArgumentError": ("launch_argument_invalid", "训练启动参数无效，请检查启动命令、相对路径和参数格式。"),
    "RunnerDispatchValidationError": ("launch_argument_invalid", "训练启动参数无效，请检查启动命令、相对路径和参数格式。"),
}


def _compensated_dispatch_type(exc: BaseException) -> str:
    """判断异常是否代表「已补偿、可安全重试」的派发失败。

    异常跨插件边界时会被宿主包装成 ``PluginExecutionError``，原始类型名只
    保留在 ``error_type`` 字段里，因此这里同时检查异常链与 ``error_type``。

    这里必须用 ``getattr`` 取 ``error_type``：插件不允许 import
    ``src.apps.plugin.core.sandbox``（边界测试 test_v3_delivery_source_and_live_v2_boundary
    禁止插件依赖宿主内部模块），所以无法写成显式的
    ``isinstance(exc, PluginExecutionError)``。这是「框架适配器读取第三方
    对象能力」的允许场景，不是业务对象反射。
    """
    compensated_types = {
        "RunnerDispatchCompensatedError",
        *_PERMANENT_LAUNCH_FAILURES,
    }
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if type(current).__name__ in compensated_types:
            return type(current).__name__
        error_type = read_optional_member(current, lambda member: member.error_type, None)
        if isinstance(error_type, str) and error_type in compensated_types:
            return error_type
        current = current.__cause__ or current.__context__
    return ""


_PROVEN_COMMIT_RETRIES = 3
_RETRYABLE_COMMIT_ERRORS = frozenset({
    "PluginConflictError", "TrainingJobDispatchConflict", "TrainingJobDataAccessFailure",
})


def _retryable_commit_error(exc: BaseException) -> bool:
    error_type = read_optional_member(exc, lambda member: member.error_type, None)
    return (type(exc).__name__ in _RETRYABLE_COMMIT_ERRORS
            or isinstance(error_type, str) and error_type in _RETRYABLE_COMMIT_ERRORS)


def _commit_confirmed_dispatch(repository, deliver_core, original_request, *, durable_dispatch: bool) -> None:
    """Commit an existing Runner receipt; retry only from the exact durable version proof."""
    attempts = _PROVEN_COMMIT_RETRIES if durable_dispatch else 1
    for attempt in range(attempts):
        try:
            request = repository.rebase_dispatch_commit(original_request) if durable_dispatch else original_request
        except Exception as exc:
            if attempt + 1 < attempts and _retryable_commit_error(exc):
                continue
            raise
        callback = {**request, "allocation_ids": list(request["allocation_ids"])}
        try:
            response = deliver_core(_CORE_COMMIT_API, callback)
        except Exception as exc:
            if (attempt + 1 < attempts and _retryable_commit_error(exc)
                    and _exact_tree_equal(callback, request)):
                continue
            raise
        if not _exact_tree_equal(callback, request):
            raise ValueError("core commit callback 篡改请求")
        _validate_core_result(response, request=request, callback_request=callback, operation="commit")
        return


def _request_confirmed_dispatch_reconcile(repository, handle: str) -> None:
    """Make an existing, unclaimed ledger eligible for the next normal scheduler tick."""
    try:
        repository.expedite_dispatch_reconcile(handle)
    except Exception as exc:
        Log.debug(f"[training-scheduler] dispatch reconcile expedite failed: {type(exc).__name__}")


def _fail_invalid_dispatch(repository, deliver_core, job_id: str, reason: str) -> None:
    """在 Runner 尚未启动时结清失败任务；账务未确认前不删除队列记录。"""
    actor = {"user_id": 0, "service_caller_plugin_id": "training-scheduler"}
    try:
        deliver_core("training.job.update_state", {
            "actor_context": dict(actor), "job_id": job_id,
            "new_state": "failed", "failure_type": "dispatch_prepare_failed",
            "failure_reason": reason, "finished_at_ts": int(datetime.now(timezone.utc).timestamp()),
        })
        deliver_core("training.budget.settle", {
            "actor_context": dict(actor), "job_id": job_id, "actual_gpu_hours": "0",
            "outcome": "failed", "idempotency_token": f"dispatch-prepare-failed:{job_id}",
        })
        repository.complete_terminal_queue_entry(job_id=job_id, last_error=reason)
    except Exception as exc:
        Log.error(f"[training-scheduler] 派发准备失败后记账未完成 job_id={job_id} error={type(exc).__name__}: {exc}")


def _schedule_compensated_retry(
    repository: SchedulerDataRepository,
    job_id: str,
    exc: BaseException,
    deliver_core: Callable[[str, dict[str, object]], object],
    *, ledger_handle: str | None = None, error_type_override: str | None = None,
) -> bool:
    """按次数上限决定补偿失败是否还能安全重试。

    重试次数用队列条目的 ``attempts`` 记录：退出 ``allocating`` 时保留计数，
    下一轮重新领取继续累加。达到上限后将训练任务落为失败终态并结束队列条目。

    Returns:
        是否已成功安排重试，或已可靠地将任务收敛为失败终态。
    """
    error_type = error_type_override or _compensated_dispatch_type(exc)
    permanent = _PERMANENT_LAUNCH_FAILURES.get(error_type)
    try:
        def _reset_job_execution(active_transaction: DataTransaction) -> None:
            """在给定事务内清空任务的执行绑定，把任务退回 queued 等待重新派发。

            Args:
                active_transaction: 当前调度事务，补偿写入必须与之同事务提交。
            """
            # 补偿重试必须是完整 requeue：条目重新领取会推进派发 epoch
            # （新 dispatch_id/执行句柄/时间戳），任务行若保留旧执行绑定，
            # 下一轮 ensure 与 Runner prepare 的句柄比对必然冲突，任务会
            # 永久卡在 allocating（实测三任务死锁且无任何日志）。与管理面
            # requeue 的 sync_job 同语义，且必须与条目退回 waiting 同事务。
            deliver_core("training.job.update_state", {
                "actor_context": {"user_id": 0, "service_caller_plugin_id": "training-scheduler"},
                "job_id": job_id,
                "new_state": "queued",
                "runner_exec_handle": "",
                "runner_kind": "",
                "assigned_node_uuids": (),
                "assigned_gpu_alloc_ids": (),
                "transaction": active_transaction,
            })
            if ledger_handle is not None:repository.complete_dispatch_compensation_in_transaction(active_transaction,ledger_handle)

        outcome = repository.retry_compensated_queue_entry(
            job_id=job_id,
            error_message=f"{type(exc).__name__}: {exc}",
            retry_limit=1 if permanent else _COMPENSATED_RETRY_LIMIT,
            sync_job=_reset_job_execution,
            **({"ledger_handle":ledger_handle} if ledger_handle is not None else {}),
        )
    except Exception as retry_exc:
        Log.error(
            "[training-scheduler] 补偿失败后重试记账失败 "
            f"job_id={job_id} error={type(retry_exc).__name__}: {retry_exc}"
        )
        return False
    if outcome.get("retried"):
        Log.warning(
            "[training-scheduler] 派发已补偿，退回队列重试 "
            f"job_id={job_id} attempts={outcome.get('attempts')} "
            f"limit={_COMPENSATED_RETRY_LIMIT} "
            f"error={type(exc).__name__}: {exc}"
        )
    elif outcome.get("retry_exhausted"):
        finished_at = int(datetime.now(timezone.utc).timestamp())
        failure_type, failure_reason = permanent or ("dispatch_retry_exhausted", "Runner 派发连续补偿失败，已达到重试上限。")
        try:
            deliver_core("training.job.update_state", {
                "actor_context": {"user_id": 0, "service_caller_plugin_id": "training-scheduler"},
                "job_id": job_id,
                "new_state": "failed",
                "failure_type": failure_type,
                "failure_reason": failure_reason,
                "finished_at_ts": finished_at,
            })
            deliver_core("training.budget.settle", {
                "actor_context": {"user_id": 0, "service_caller_plugin_id": "training-scheduler"},
                "job_id": job_id,
                "actual_gpu_hours": "0",
                "outcome": "failed",
                "idempotency_token": f"dispatch-retry-exhausted:{job_id}",
            })
            repository.complete_terminal_queue_entry(
                job_id=job_id,
                last_error=failure_reason[:1_000],
            )
            if ledger_handle is not None:repository.finalize_terminal_dispatch_compensation(ledger_handle)
        except Exception as terminal_exc:
            Log.error(
                "[training-scheduler] 派发补偿重试耗尽后终态记账失败 "
                f"job_id={job_id} error={type(terminal_exc).__name__}: {terminal_exc}"
            )
            return False
        Log.error(
            f"[training-scheduler] 派发失败，任务已标记失败 failure_type={failure_type} "
            f"job_id={job_id} attempts={outcome.get('attempts')} "
            f"limit={_COMPENSATED_RETRY_LIMIT}"
        )
        return True
    elif outcome.get("already_terminal"):
        if ledger_handle is not None:
            try:repository.finalize_terminal_dispatch_compensation(ledger_handle)
            except Exception:return False
        return True
    else:
        Log.error(
            "[training-scheduler] 派发补偿重试次数已耗尽，转为状态不确定 "
            f"job_id={job_id} attempts={outcome.get('attempts')} "
            f"limit={_COMPENSATED_RETRY_LIMIT} "
            f"error={type(exc).__name__}: {exc}"
        )
    return bool(outcome.get("retried"))


def _release_compensated_reservation(
    repository: SchedulerDataRepository,
    job_id: str,
) -> bool:
    """释放 compensated 失败任务的 GPU 预留，返回是否成功。

    释放失败不能静默：预留会挂在非终态任务上，而
    ``reconciliation_v3`` 的泄漏回收只扫**终态**任务，永远救不回来。
    因此失败时明确记录并返回 False，由调用方决定后续处理。
    """
    try:
        repository.release_job_gpu_allocations(job_id)
    except Exception as release_exc:
        Log.error(
            "[training-scheduler] 补偿失败后释放 GPU 预留失败 "
            f"job_id={job_id} "
            f"error={type(release_exc).__name__}: {release_exc}"
        )
        return False
    return True


def _strict_identity(
    value: object,
    *,
    field_name: str,
    maximum: int = 128,
) -> str:
    """严格校验标识文本：非空、无首尾空白、可 UTF-8 编码且不含控制与不安全字符。

    Args:
        value: 待校验的原始值。
        field_name: 字段名，用于生成错误文案。
        maximum: 最大字符数，默认 128。

    Returns:
        原样返回的校验通过标识。

    Raises:
        ValueError: 为空、含首尾空白、超长、非法 UTF-8 或含不安全字符。
    """
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{field_name} 无效")
    if len(value) > maximum:
        raise ValueError(f"{field_name} 过长")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} 必须是有效 UTF-8") from exc
    if any(
        character.isspace()
        or ord(character) < 32
        or 127 <= ord(character) <= 159
        or unicode_category(character) in {"Cc", "Cf", "Cs"}
        for character in value
    ):
        raise ValueError(f"{field_name} 包含不安全字符")
    return value


def _strict_exact_int(
    value: object,
    *,
    field_name: str,
    minimum: int,
    maximum: int,
) -> int:
    """校验整数值为精确 int 且落在闭区间内。"""
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{field_name} 无效")
    return value


def _strict_utc_datetime(value: object, *, field_name: str) -> datetime:
    """校验时间为精确 UTC datetime，并重建为规范 UTC 实例保留 fold 语义。"""
    if (
        type(value) is not datetime
        or value.tzinfo is None
        or value.utcoffset() != timedelta(0)
    ):
        raise ValueError(f"{field_name} 必须是精确 UTC datetime")
    return datetime(
        value.year,
        value.month,
        value.day,
        value.hour,
        value.minute,
        value.second,
        value.microsecond,
        tzinfo=timezone.utc,
        fold=value.fold,
    )


def _exact_tree_equal(left: object, right: object) -> bool:
    """递归比较两棵数据树，要求类型、键序与元素完全一致。

    用于确认 Core 返回的任务快照与请求预期逐项相同，而不是仅值相等。

    Args:
        left: 左侧数据树。
        right: 右侧数据树。

    Returns:
        两者是否在所有层级上精确相等。
    """
    if type(left) is not type(right):
        return False
    if type(left) is dict:
        if tuple(left) != tuple(right):
            return False
        return all(_exact_tree_equal(left[key], right[key]) for key in left)
    if type(left) is list:
        return len(left) == len(right) and all(
            _exact_tree_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    return left == right


def _rebuild_intent(value: object) -> SingleEntryDispatchIntent:
    """按字段重建派发意图及其分配项，并复验重建结果与原值相等。

    Args:
        value: 待重建的派发意图。

    Returns:
        与原值完全一致的新派发意图实例。

    Raises:
        TypeError: 意图或分配项类型不符。
        ValueError: transitioned_at 非精确 UTC，或重建结果不一致。
    """
    if type(value) is not SingleEntryDispatchIntent:
        raise TypeError("delivery intent 必须是精确 SingleEntryDispatchIntent")
    if type(value.allocations) is not tuple:
        raise TypeError("delivery intent allocations 必须是精确 tuple")
    allocations: list[DispatchAllocation] = []
    for allocation in value.allocations:
        if type(allocation) is not DispatchAllocation:
            raise TypeError("delivery allocation 必须是精确 DispatchAllocation")
        allocations.append(DispatchAllocation(
            allocation_id=allocation.allocation_id,
            gpu_device_id=allocation.gpu_device_id,
            mig_slice_id=allocation.mig_slice_id,
            state=allocation.state,
        ))
    rebuilt = SingleEntryDispatchIntent(
        entry_id=value.entry_id,
        job_id=value.job_id,
        project_id=value.project_id,
        job_version=value.job_version,
        entry_version=value.entry_version,
        transitioned_at=_strict_utc_datetime(
            value.transitioned_at,
            field_name="delivery intent transitioned_at",
        ),
        runner_kind=value.runner_kind,
        runner_plugin_id=value.runner_plugin_id,
        node_uuid=value.node_uuid,
        allocations=tuple(allocations),
    )
    if rebuilt != value:
        raise ValueError("delivery intent 重建不一致")
    return rebuilt


def _rebuild_preparation_batch(
    value: object,
) -> tuple[SingleEntryDispatchOutcome | SchedulerPreparationFailure, ...]:
    """复验准备批次的底层 tuple 与属性访问一致，并取出其中的结果项。

    Args:
        value: 准备批次对象。

    Returns:
        批次内的派发结论与失败记录元组。

    Raises:
        TypeError: 批次类型或内部容器类型不符。
        ValueError: tuple 长度不符，或重建结果与底层 tuple 不一致。
    """
    if type(value) is not SchedulerPreparationBatch:
        raise TypeError("preparation batch 必须是精确 SchedulerPreparationBatch")
    raw = tuple(value)
    if len(raw) != 3:
        raise ValueError("preparation batch tuple shape 无效")
    if type(raw[0]) is not tuple or value.planned_candidates is not raw[0]:
        raise TypeError("preparation batch candidates 必须是精确 tuple")
    if type(raw[1]) is not tuple or value.items is not raw[1]:
        raise TypeError("preparation batch items 必须是精确 tuple")
    if value.counts is not raw[2]:
        raise ValueError("preparation batch counts 字段与底层 tuple 不一致")
    rebuilt = SchedulerPreparationBatch(
        planned_candidates=raw[0],
        items=raw[1],
        counts=raw[2],
    )
    if tuple(rebuilt) != raw:
        raise ValueError("preparation batch 重建结果不一致")
    return rebuilt.items


def _rebuild_receipt(value: object) -> RunnerDispatchReceipt:
    """重建 Runner 派发回执并复验重建结果与原值相等。

    Args:
        value: 待重建的派发回执。

    Returns:
        与原值完全一致的回执实例。

    Raises:
        TypeError: 回执类型不符。
        ValueError: 重建结果不一致。
    """
    if type(value) is not RunnerDispatchReceipt:
        raise TypeError("delivery receipt 必须是精确 RunnerDispatchReceipt")
    rebuilt = RunnerDispatchReceipt(
        dispatch_id=value.dispatch_id,
        job_id=value.job_id,
        runner_kind=value.runner_kind,
        runner_plugin_id=value.runner_plugin_id,
        exec_handle_id=value.exec_handle_id,
        node_uuid=value.node_uuid,
        resource_id=value.resource_id,
    )
    if rebuilt != value:
        raise ValueError("delivery receipt 重建不一致")
    return rebuilt


def _rebuild_acknowledgement(value: object) -> DispatchAcknowledgement:
    """重建本地派发 ACK 结论并复验重建结果与原值相等。

    Args:
        value: 待重建的 ACK 结论。

    Returns:
        与原值完全一致的 ACK 结论实例。

    Raises:
        TypeError: ACK 结论类型不符。
        ValueError: 重建结果不一致。
    """
    if type(value) is not DispatchAcknowledgement:
        raise TypeError("delivery acknowledgement 必须是精确 DispatchAcknowledgement")
    rebuilt = DispatchAcknowledgement(
        entry_id=value.entry_id,
        job_id=value.job_id,
        state=value.state,
        version=value.version,
        replayed=value.replayed,
    )
    if rebuilt != value:
        raise ValueError("delivery acknowledgement 重建不一致")
    return rebuilt


class SchedulerDeliveryItem(tuple):
    """单个准备结果的精确冻结 delivery/ACK 分类。"""

    __slots__ = ()

    def __new__(
        cls: type[SchedulerDeliveryItem],
        entry_id: str,
        job_id: str,
        preparation_status: str,
        status: str,
        receipt: RunnerDispatchReceipt | None,
        acknowledgement: DispatchAcknowledgement | None,
    ) -> SchedulerDeliveryItem:
        """校验准备状态与交付状态的组合，并绑定回执与 ACK 后创建冻结值。

        Args:
            cls: 被实例化的类，必须是精确 SchedulerDeliveryItem。
            entry_id: 队列条目 ID。
            job_id: 训练任务 ID。
            preparation_status: 准备阶段结论。
            status: 交付阶段结论。
            receipt: Runner 派发回执，仅在需要回执的状态下允许存在。
            acknowledgement: 本地 ACK 结论，仅在已 ACK 的状态下允许存在。

        Returns:
            冻结后的交付条目 tuple。

        Raises:
            TypeError: 尝试子类化，或回执/ACK 类型不符。
            ValueError: 状态枚举非法、状态与回执/ACK 组合矛盾或身份不匹配。
        """
        if cls is not SchedulerDeliveryItem:
            raise TypeError("SchedulerDeliveryItem 不允许子类")
        entry = _strict_identity(entry_id, field_name="delivery entry_id")
        job = _strict_identity(
            job_id,
            field_name="delivery job_id",
            maximum=64,
        )
        if (
            type(preparation_status) is not str
            or preparation_status not in _PREPARATION_STATUSES
        ):
            raise ValueError("delivery preparation_status 无效")
        if type(status) is not str or status not in _DELIVERY_STATUSES:
            raise ValueError("delivery status 无效")
        if preparation_status in _DISPATCH_PREPARATION_STATUSES:
            if status == "skipped":
                raise ValueError("dispatch preparation 不得标记 skipped")
        elif status != "skipped":
            raise ValueError("非 dispatch preparation 只能标记 skipped")
        current_receipt = None if receipt is None else _rebuild_receipt(receipt)
        current_ack = (
            None
            if acknowledgement is None
            else _rebuild_acknowledgement(acknowledgement)
        )
        if (current_receipt is not None) is (status not in _RECEIPT_STATUSES):
            raise ValueError("delivery receipt 与 status 组合无效")
        if (current_ack is not None) is (status not in _ACK_STATUSES):
            raise ValueError("delivery acknowledgement 与 status 组合无效")
        if current_receipt is not None and current_receipt.job_id != job:
            raise ValueError("delivery receipt 与 item job 不匹配")
        if (
            current_receipt is not None
            and current_receipt.exec_handle_id
            != f"dispatch-{current_receipt.dispatch_id}"
        ):
            raise ValueError("delivery receipt exec handle 无效")
        if current_ack is not None and (
            current_ack.entry_id != entry or current_ack.job_id != job
        ):
            raise ValueError("delivery acknowledgement 与 item 身份不匹配")
        if status == "acknowledged" and current_ack.replayed is not False:
            raise ValueError("acknowledged 必须是首次 ACK")
        if status == "ack_replayed" and current_ack.replayed is not True:
            raise ValueError("ack_replayed 必须是重放 ACK")
        return tuple.__new__(
            cls,
            (
                entry,
                job,
                preparation_status,
                status,
                current_receipt,
                current_ack,
            ),
        )

    @property
    def entry_id(self) -> str:
        """返回队列条目 ID。"""
        return self[0]

    @property
    def job_id(self) -> str:
        """返回训练任务 ID。"""
        return self[1]

    @property
    def preparation_status(self) -> str:
        """返回准备阶段结论。"""
        return self[2]

    @property
    def status(self) -> str:
        """返回交付阶段结论。"""
        return self[3]

    @property
    def receipt(self) -> RunnerDispatchReceipt | None:
        """返回 Runner 派发回执；无回执状态为 None。"""
        return self[4]

    @property
    def acknowledgement(self) -> DispatchAcknowledgement | None:
        """返回本地 ACK 结论；未 ACK 状态为 None。"""
        return self[5]


def _rebuild_delivery_item(value: object) -> SchedulerDeliveryItem:
    """复验交付条目的属性访问与底层 tuple 一致后重建。

    Args:
        value: 待重建的交付条目。

    Returns:
        与原值完全一致的新交付条目实例。

    Raises:
        TypeError: 条目类型不符。
        ValueError: tuple 长度不符、字段与底层不一致或重建结果不一致。
    """
    if type(value) is not SchedulerDeliveryItem:
        raise TypeError("delivery item 必须是精确 SchedulerDeliveryItem")
    raw = tuple(value)
    if len(raw) != 6:
        raise ValueError("delivery item tuple shape 无效")
    exposed = (
        value.entry_id,
        value.job_id,
        value.preparation_status,
        value.status,
        value.receipt,
        value.acknowledgement,
    )
    if raw != exposed:
        raise ValueError("delivery item 字段与底层 tuple 不一致")
    rebuilt = SchedulerDeliveryItem(*exposed)
    if rebuilt != value:
        raise ValueError("delivery item 重建不一致")
    return rebuilt


class SchedulerDeliveryCounts(tuple):
    """Delivery 批次各固定状态的精确冻结计数。"""

    __slots__ = ()

    def __new__(
        cls: type[SchedulerDeliveryCounts],
        total: int,
        skipped: int,
        build_failed: int,
        core_ensure_retryable: int,
        in_progress: int,
        compensated: int,
        uncertain: int,
        core_commit_retryable: int,
        ack_retryable: int,
        acknowledged: int,
        ack_replayed: int,
    ) -> SchedulerDeliveryCounts:
        """校验各状态计数为有界精确整数，且分项之和等于 total。

        Args:
            cls: 被实例化的类，必须是精确 SchedulerDeliveryCounts。
            total: 批次总条目数。
            skipped: 跳过数。
            build_failed: 信封构建失败数。
            core_ensure_retryable: Core ensure 可重试数。
            in_progress: 进行中数。
            compensated: 已补偿数。
            uncertain: 状态不确定数。
            core_commit_retryable: Core commit 可重试数。
            ack_retryable: ACK 可重试数。
            acknowledged: 首次 ACK 成功数。
            ack_replayed: 重放 ACK 数。

        Returns:
            冻结后的计数 tuple。

        Raises:
            TypeError: 尝试子类化。
            ValueError: 计数非精确整数、超出 0 到 150，或与 total 不一致。
        """
        if cls is not SchedulerDeliveryCounts:
            raise TypeError("SchedulerDeliveryCounts 不允许子类")
        values = (
            total,
            skipped,
            build_failed,
            core_ensure_retryable,
            in_progress,
            compensated,
            uncertain,
            core_commit_retryable,
            ack_retryable,
            acknowledged,
            ack_replayed,
        )
        if any(type(value) is not int or not 0 <= value <= 150 for value in values):
            raise ValueError("delivery counts 必须是 0 到 150 的精确整数")
        if sum(values[1:]) != total:
            raise ValueError("delivery counts 与 total 不一致")
        return tuple.__new__(cls, values)

    @property
    def total(self) -> int:
        """返回批次总条目数。"""
        return self[0]

    @property
    def skipped(self) -> int:
        """返回跳过数。"""
        return self[1]

    @property
    def build_failed(self) -> int:
        """返回信封构建失败数。"""
        return self[2]

    @property
    def in_progress(self) -> int:
        """返回进行中数。"""
        return self[4]

    @property
    def core_ensure_retryable(self) -> int:
        """返回 Core ensure 可重试数。"""
        return self[3]

    @property
    def compensated(self) -> int:
        """返回已补偿数。"""
        return self[5]

    @property
    def uncertain(self) -> int:
        """返回状态不确定数。"""
        return self[6]

    @property
    def core_commit_retryable(self) -> int:
        """返回 Core commit 可重试数。"""
        return self[7]

    @property
    def ack_retryable(self) -> int:
        """返回 ACK 可重试数。"""
        return self[8]

    @property
    def acknowledged(self) -> int:
        """返回首次 ACK 成功数。"""
        return self[9]

    @property
    def ack_replayed(self) -> int:
        """返回重放 ACK 数。"""
        return self[10]


def _rebuild_delivery_counts(value: object) -> SchedulerDeliveryCounts:
    """复验计数的属性访问与底层 tuple 一致后重建。

    Args:
        value: 待重建的计数对象。

    Returns:
        与原值完全一致的计数实例。

    Raises:
        TypeError: 计数类型不符。
        ValueError: tuple 长度不符、字段与底层不一致或重建结果不一致。
    """
    if type(value) is not SchedulerDeliveryCounts:
        raise TypeError("delivery counts 必须是精确 SchedulerDeliveryCounts")
    raw = tuple(value)
    if len(raw) != 11:
        raise ValueError("delivery counts tuple shape 无效")
    exposed = (
        value.total,
        value.skipped,
        value.build_failed,
        value.core_ensure_retryable,
        value.in_progress,
        value.compensated,
        value.uncertain,
        value.core_commit_retryable,
        value.ack_retryable,
        value.acknowledged,
        value.ack_replayed,
    )
    if raw != exposed:
        raise ValueError("delivery counts 字段与底层 tuple 不一致")
    rebuilt = SchedulerDeliveryCounts(*exposed)
    if rebuilt != value:
        raise ValueError("delivery counts 重建不一致")
    return rebuilt


class SchedulerDeliveryBatch(tuple):
    """按准备顺序保存 item 和精确状态计数的冻结结果。"""

    __slots__ = ()

    def __new__(
        cls: type[SchedulerDeliveryBatch],
        items: tuple[SchedulerDeliveryItem, ...],
        counts: SchedulerDeliveryCounts,
    ) -> SchedulerDeliveryBatch:
        """逐项重建交付条目，并按实际状态重算计数后校验一致。

        Args:
            cls: 被实例化的类，必须是精确 SchedulerDeliveryBatch。
            items: 按准备顺序排列的交付条目。
            counts: 声称的状态计数。

        Returns:
            冻结后的交付批次 tuple。

        Raises:
            TypeError: 尝试子类化，或条目容器类型不符。
            ValueError: 条目身份重复、计数与条目实际状态不一致。
        """
        if cls is not SchedulerDeliveryBatch:
            raise TypeError("SchedulerDeliveryBatch 不允许子类")
        if type(items) is not tuple:
            raise TypeError("delivery batch items 必须是精确 tuple")
        rebuilt_items = tuple(_rebuild_delivery_item(item) for item in items)
        identities = tuple((item.entry_id, item.job_id) for item in rebuilt_items)
        if (
            len({identity[0] for identity in identities}) != len(identities)
            or len({identity[1] for identity in identities}) != len(identities)
        ):
            raise ValueError("delivery batch item 身份重复")
        rebuilt_counts = _rebuild_delivery_counts(counts)
        expected = SchedulerDeliveryCounts(
            total=len(rebuilt_items),
            skipped=sum(item.status == "skipped" for item in rebuilt_items),
            build_failed=sum(item.status == "build_failed" for item in rebuilt_items),
            core_ensure_retryable=sum(
                item.status == "core_ensure_retryable" for item in rebuilt_items
            ),
            in_progress=sum(item.status == "in_progress" for item in rebuilt_items),
            compensated=sum(item.status == "compensated" for item in rebuilt_items),
            uncertain=sum(item.status == "uncertain" for item in rebuilt_items),
            core_commit_retryable=sum(
                item.status == "core_commit_retryable" for item in rebuilt_items
            ),
            ack_retryable=sum(item.status == "ack_retryable" for item in rebuilt_items),
            acknowledged=sum(item.status == "acknowledged" for item in rebuilt_items),
            ack_replayed=sum(item.status == "ack_replayed" for item in rebuilt_items),
        )
        if rebuilt_counts != expected:
            raise ValueError("delivery counts 与 item status 不一致")
        return tuple.__new__(cls, (rebuilt_items, rebuilt_counts))

    @property
    def items(self) -> tuple[SchedulerDeliveryItem, ...]:
        """返回按准备顺序排列的交付条目。"""
        return self[0]

    @property
    def counts(self) -> SchedulerDeliveryCounts:
        """返回与条目实际状态一致的状态计数。"""
        return self[1]


def _envelope_payload(
    envelope: object,
    *,
    intent: SingleEntryDispatchIntent,
) -> tuple[RunnerDispatchEnvelope, dict[str, object]]:
    """复验 Runner 信封与派发意图完全一致，并取出可发布的公开载荷。

    校验覆盖信封底层 tuple shape、内嵌意图、authoritative job 事实、
    payload 各身份字段、project 归属与 GPU 分配结构。

    Args:
        envelope: 信封构建器返回的信封对象。
        intent: 对应的派发意图。

    Returns:
        (信封对象, 公开载荷 dict) 二元组。

    Raises:
        TypeError: 信封或载荷容器类型不符。
        ValueError: 信封与意图在任一身份或事实字段上不匹配。
    """
    if type(envelope) is not RunnerDispatchEnvelope:
        raise TypeError("envelope builder 必须返回精确 RunnerDispatchEnvelope")
    raw = tuple(envelope)
    if len(raw) != 10:
        raise ValueError("RunnerDispatchEnvelope tuple shape 无效")
    envelope_intent = _rebuild_intent(raw[8])
    if envelope_intent != intent:
        raise ValueError("RunnerDispatchEnvelope 与 delivery intent 不匹配")
    if (
        envelope.project_id != intent.project_id
        or envelope.job_version != intent.job_version
    ):
        raise ValueError("RunnerDispatchEnvelope authoritative job 事实不匹配")
    payload = envelope.to_event_payload()
    if type(payload) is not dict:
        raise TypeError("RunnerDispatchEnvelope payload 必须是精确 dict")
    if (
        payload.get("queue_entry_id") != intent.entry_id
        or payload.get("queue_entry_version") != intent.entry_version
        or payload.get("job_id") != intent.job_id
        or payload.get("runner_kind") != intent.runner_kind
        or payload.get("runner_plugin_id") != intent.runner_plugin_id
    ):
        raise ValueError("RunnerDispatchEnvelope payload 与 delivery intent 不匹配")
    job_spec = payload.get("job_spec")
    if type(job_spec) is not dict or job_spec.get("project_id") != intent.project_id:
        raise ValueError("RunnerDispatchEnvelope project 与 delivery intent 不匹配")
    allocation = payload.get("allocation")
    if type(allocation) is not dict:
        raise TypeError("RunnerDispatchEnvelope allocation payload 无效")
    assignments = allocation.get("assignments")
    if type(assignments) is not list or len(assignments) != 1:
        raise ValueError("RunnerDispatchEnvelope assignment payload 无效")
    assignment = assignments[0]
    if type(assignment) is not dict or assignment.get("node_uuid") != intent.node_uuid:
        raise ValueError("RunnerDispatchEnvelope node 与 delivery intent 不匹配")
    return envelope, payload


def _receipt_from_runner_result(
    value: object,
    *,
    envelope: RunnerDispatchEnvelope,
    intent: SingleEntryDispatchIntent,
) -> RunnerDispatchReceipt:
    """把 Runner 派发结果重建为回执 DTO，并核对与信封、意图完全一致。

    Args:
        value: Runner 返回的派发结果 dict。
        envelope: 本次派发使用的信封。
        intent: 对应的派发意图。

    Returns:
        校验通过的回执对象。

    Raises:
        TypeError: 结果字段集合不精确。
        ValueError: 回执与信封或意图在任一身份字段上不匹配。
    """
    if type(value) is not dict or frozenset(value) != _RECEIPT_FIELDS:
        raise TypeError("Runner delivery result 字段集合无效")
    receipt = RunnerDispatchReceipt(
        dispatch_id=value["dispatch_id"],
        job_id=value["job_id"],
        runner_kind=value["runner_kind"],
        runner_plugin_id=value["runner_plugin_id"],
        exec_handle_id=value["exec_handle_id"],
        node_uuid=value["node_uuid"],
        resource_id=value["resource_id"],
    )
    if (
        receipt.dispatch_id != envelope.dispatch_id
        or receipt.job_id != intent.job_id
        or receipt.runner_kind != intent.runner_kind
        or receipt.runner_plugin_id != intent.runner_plugin_id
        or receipt.node_uuid != intent.node_uuid
        or receipt.exec_handle_id != f"dispatch-{receipt.dispatch_id}"
    ):
        raise ValueError("Runner delivery receipt 与 envelope 不匹配")
    return receipt


def _core_request(
    *,
    intent: SingleEntryDispatchIntent,
    envelope: RunnerDispatchEnvelope,
) -> dict[str, object]:
    """由派发意图与信封组装调用 Core 的固定字段请求体。

    Args:
        intent: 派发意图。
        envelope: 本次派发使用的信封。

    Returns:
        字段集合精确等于 Core 请求契约的 dict。

    Raises:
        ValueError: 字段集合与契约不符，或标识/时间字段校验失败。
    """
    current = _rebuild_intent(intent)
    dispatch_id = _strict_identity(
        envelope.dispatch_id,
        field_name="core dispatch_id",
        maximum=64,
    )
    transitioned_at = _strict_utc_datetime(
        current.transitioned_at,
        field_name="core transitioned_at",
    ).isoformat()
    payload: dict[str, object] = {
        "project_id": current.project_id,
        "job_id": current.job_id,
        "node_uuid": current.node_uuid,
        "expected_job_version": current.job_version,
        "dispatch_id": dispatch_id,
        "runner_kind": current.runner_kind,
        "runner_plugin_id": current.runner_plugin_id,
        "exec_handle_id": f"dispatch-{dispatch_id}",
        "allocation_ids": [
            allocation.allocation_id for allocation in current.allocations
        ],
        "transitioned_at": transitioned_at,
    }
    if frozenset(payload) != _CORE_REQUEST_FIELDS:
        raise ValueError("core request 字段集合无效")
    return payload


def _validate_core_result(
    value: object,
    *,
    request: dict[str, object],
    callback_request: dict[str, object],
    operation: str,
) -> tuple[str, bool, str]:
    """严格校验 Core ensure / commit 的响应与请求逐项一致。

    校验覆盖响应字段集合、phase 与 replayed 组合、委托引用约束、
    allocation_ids 无别名且无重复、任务版本按 phase 精确推进、
    各身份字段与请求相同，以及 state / state_changed_at 匹配。

    Args:
        value: Core 返回的响应 dict。
        request: 本次发出的请求体。
        callback_request: 回调路径使用的等价请求体。
        operation: 操作类型，取 ensure 或 commit。

    Returns:
        (phase, replayed, 任务状态) 三元组。

    Raises:
        TypeError: 请求或响应容器类型、字段集合不符。
        ValueError: phase、版本、身份或 allocation 集合与请求不匹配。
    """
    if type(request) is not dict or frozenset(request) != _CORE_REQUEST_FIELDS:
        raise TypeError("core request 必须是精确固定字段 dict")
    if (
        type(callback_request) is not dict
        or frozenset(callback_request) != _CORE_REQUEST_FIELDS
    ):
        raise TypeError("core callback request 必须是精确固定字段 dict")
    if type(value) is not dict or frozenset(value) != _CORE_RESPONSE_FIELDS:
        raise TypeError("core response 必须是精确固定字段 dict")
    phase = value["phase"]
    replayed = value["replayed"]
    delegation_reference = value["delegation_reference"]
    if type(delegation_reference) is not str or len(delegation_reference) > 4096:
        raise TypeError("core delegation reference 无效")
    if operation == "ensure" and not delegation_reference:
        raise ValueError("core ensure 缺少最终用户调用委托")
    if operation == "commit" and delegation_reference:
        raise ValueError("core commit 不得返回调用委托")
    job = value["job"]
    if type(phase) is not str or phase not in {"prepared", "committed"}:
        raise ValueError("core response phase 无效")
    if type(replayed) is not bool:
        raise TypeError("core response replayed 必须是精确 bool")
    if type(job) is not dict or frozenset(job) != _CORE_JOB_FIELDS:
        raise TypeError("core response job 必须是精确固定字段 dict")
    allocation_ids = job["allocation_ids"]
    request_allocations = request["allocation_ids"]
    callback_allocations = callback_request["allocation_ids"]
    if (
        type(allocation_ids) is not list
        or type(request_allocations) is not list
        or type(callback_allocations) is not list
        or allocation_ids is request_allocations
        or allocation_ids is callback_allocations
        # CPU 任务派发零 GPU 分配，允许空 allocation 列表。
        or not 0 <= len(allocation_ids) <= 500
    ):
        raise TypeError("core response allocation_ids 无效或存在可变别名")
    rebuilt_allocations = [
        _strict_identity(
            allocation_id,
            field_name="core response allocation_id",
        )
        for allocation_id in allocation_ids
    ]
    if len(rebuilt_allocations) != len(set(rebuilt_allocations)):
        raise ValueError("core response allocation_ids 重复")
    expected_version = _strict_exact_int(
        request["expected_job_version"],
        field_name="core request expected_job_version",
        minimum=0,
        maximum=2**63 - 1,
    )
    if operation == "ensure":
        if phase == "prepared":
            expected_state = "allocating"
            expected_version += 1
        else:
            expected_state = "dispatching"
            expected_version += 2
            if replayed is not True:
                raise ValueError("core ensure committed 必须是 replay")
    elif operation == "commit":
        if phase != "committed":
            raise ValueError("core commit phase 必须是 committed")
        expected_state = "dispatching"
        expected_version += 2
    else:
        raise ValueError("core operation 无效")
    actual_version = _strict_exact_int(
        job["version"],
        field_name="core response job version",
        minimum=0,
        maximum=2**63 - 1,
    )
    exact_pairs = (
        ("job_id", 64),
        ("project_id", 64),
        ("runner_kind", 32),
        ("runner_plugin_id", 128),
        ("dispatch_id", 64),
        ("exec_handle_id", 128),
        ("node_uuid", 64),
    )
    for field_name, maximum in exact_pairs:
        actual = _strict_identity(
            job[field_name],
            field_name=f"core response {field_name}",
            maximum=maximum,
        )
        expected = _strict_identity(
            request[field_name],
            field_name=f"core request {field_name}",
            maximum=maximum,
        )
        if actual != expected:
            raise ValueError(f"core response {field_name} 与请求不匹配")
    state = job["state"]
    if type(state) is not str or state != expected_state:
        raise ValueError("core response state 与 phase 不匹配")
    state_changed_at = job["state_changed_at"]
    transitioned_at = request["transitioned_at"]
    if (
        type(state_changed_at) is not str
        or type(transitioned_at) is not str
        or state_changed_at != transitioned_at
    ):
        raise ValueError("core response state_changed_at 与请求不匹配")
    _strict_identity(
        state_changed_at,
        field_name="core response state_changed_at",
        maximum=64,
    )
    if actual_version != expected_version or not _exact_tree_equal(
        rebuilt_allocations,
        request_allocations,
    ):
        raise ValueError("core response 版本或 allocation_ids 与请求不匹配")
    return phase, replayed, delegation_reference


def _delivery_counts(items: tuple[SchedulerDeliveryItem, ...]) -> SchedulerDeliveryCounts:
    """按交付条目的实际状态统计各分类计数。

    Args:
        items: 交付条目元组。

    Returns:
        与条目实际状态一致的冻结计数对象。
    """
    return SchedulerDeliveryCounts(
        total=len(items),
        skipped=sum(item.status == "skipped" for item in items),
        build_failed=sum(item.status == "build_failed" for item in items),
        core_ensure_retryable=sum(
            item.status == "core_ensure_retryable" for item in items
        ),
        in_progress=sum(item.status == "in_progress" for item in items),
        compensated=sum(item.status == "compensated" for item in items),
        uncertain=sum(item.status == "uncertain" for item in items),
        core_commit_retryable=sum(
            item.status == "core_commit_retryable" for item in items
        ),
        ack_retryable=sum(item.status == "ack_retryable" for item in items),
        acknowledged=sum(item.status == "acknowledged" for item in items),
        ack_replayed=sum(item.status == "ack_replayed" for item in items),
    )


def deliver_prepared_single_entries(
    preparation: SchedulerPreparationBatch,
    repository: SchedulerDataRepository,
    *,
    build_envelope: Callable[[SingleEntryDispatchIntent], RunnerDispatchEnvelope],
    deliver_core: Callable[[str, dict[str, object]], object],
    deliver_runner: Callable[[str, str, str, dict[str, object]], object],
    durable_dispatch: bool = False,
    on_core_ensured: Callable[[str], None] | None = None,
) -> SchedulerDeliveryBatch:
    """按 Core ensure、Runner、Core commit、Queue ACK 顺序协调派发。

    每个准备结果独立收敛为一个交付结论：准备失败的条目就地结清为失败终态，
    信封构建失败记为 build_failed，Runner 侧异常按「可安全重试 / 进行中 /
    不确定」分别落 compensated、in_progress、uncertain，Core commit 与本地
    ACK 失败分别记为可重试状态，全部成功后结清派发台账。

    Args:
        preparation: 调度准备批次。
        repository: 调度器声明式数据仓储。
        build_envelope: 由派发意图构建 Runner 信封的回调。
        deliver_core: 调用 Core 服务的回调。
        deliver_runner: 向 Runner 派发任务的回调。
        durable_dispatch: 是否走持久派发台账路径（记录补偿账本与版本证明）。
        on_core_ensured: Core 确认首次预留状态后、调用可能耗时的 Runner 前通知队列。

    Returns:
        含逐条交付结论与精确状态计数的冻结批次。

    Raises:
        TypeError: 准备批次、仓储或回调类型不符。
        ValueError: 回调返回的信封或 Core 响应与派发意图不一致。
    """

    prepared_items = _rebuild_preparation_batch(preparation)
    if type(repository) is not SchedulerDataRepository:
        raise TypeError("repository 必须是精确 SchedulerDataRepository")
    if (
        not callable(build_envelope)
        or not callable(deliver_core)
        or not callable(deliver_runner)
        or (on_core_ensured is not None and not callable(on_core_ensured))
    ):
        raise TypeError("delivery callbacks 必须可调用")
    results: list[SchedulerDeliveryItem] = []
    for prepared in prepared_items:
        if type(prepared) is SchedulerPreparationFailure:
            if prepared.error_code == _DATASET_LIMIT_FAILURE_CODE:
                _fail_invalid_dispatch(
                    repository, deliver_core, prepared.candidate.job_id,
                    "数据集文件数、大小或归档卷数超过单次训练下发上限，请拆分数据集版本。",
                )
            elif prepared.entry.attempts >= _COMPENSATED_RETRY_LIMIT:
                reason = (
                    "数据集文件索引、完整性校验或下载准备在重试后仍未成功，请检查数据集版本并重新提交。"
                    if prepared.error_code == _DATASET_INTEGRITY_FAILURE_CODE
                    else "派发准备已达到重试上限，请检查 GPU 厂商、型号和任务配置。"
                )
                _fail_invalid_dispatch(repository, deliver_core, prepared.candidate.job_id, reason)
            results.append(SchedulerDeliveryItem(
                prepared.candidate.id,
                prepared.candidate.job_id,
                "failed",
                "skipped",
                None,
                None,
            ))
            continue
        if prepared.status not in _DISPATCH_PREPARATION_STATUSES:
            results.append(SchedulerDeliveryItem(
                prepared.entry_id,
                prepared.job_id,
                prepared.status,
                "skipped",
                None,
                None,
            ))
            continue
        intent = _rebuild_intent(prepared.intent)
        callback_intent = _rebuild_intent(intent)
        try:
            built_envelope = build_envelope(callback_intent)
        except GpuIndexPendingError:
            # 重放已有分配时可能再次失去可信索引；尚未调用 Runner，安全等下一轮。
            results.append(SchedulerDeliveryItem(
                prepared.entry_id, prepared.job_id, prepared.status, "in_progress", None, None,
            ))
            continue
        except ValueError as exc:
            Log.error(
                "[training-scheduler] Runner 信封构建参数校验失败 "
                f"job_id={prepared.job_id} error={type(exc).__name__}: {exc}"
            )
            reason = (
                "启动命令无效，请使用不含控制符和首尾空白的单行命令。"
                if str(exc).startswith(("entrypoint ", "job_spec entrypoint "))
                else f"Runner 派发参数校验失败：{exc}"
            )
            _fail_invalid_dispatch(repository, deliver_core, prepared.job_id, reason)
            results.append(SchedulerDeliveryItem(
                prepared.entry_id,
                prepared.job_id,
                prepared.status,
                "build_failed",
                None,
                None,
            ))
            continue
        except Exception as exc:
            Log.error(
                "[training-scheduler] Runner 信封构建失败 "
                f"job_id={prepared.job_id} error={type(exc).__name__}: {exc}"
            )
            results.append(SchedulerDeliveryItem(
                prepared.entry_id,
                prepared.job_id,
                prepared.status,
                "build_failed",
                None,
                None,
            ))
            continue
        try:
            if _rebuild_intent(callback_intent) != intent:
                raise ValueError("envelope builder 篡改了 delivery intent")
            envelope, _payload = _envelope_payload(
                built_envelope,
                intent=intent,
            )
        except Exception as exc:
            Log.error(
                "[training-scheduler] Runner 信封绑定校验失败 "
                f"job_id={prepared.job_id} error={type(exc).__name__}: {exc}"
            )
            results.append(SchedulerDeliveryItem(
                prepared.entry_id,
                prepared.job_id,
                prepared.status,
                "build_failed",
                None,
                None,
            ))
            continue
        ensure_request = _core_request(intent=intent, envelope=envelope)
        ensure_callback_request = _core_request(intent=intent, envelope=envelope)
        try:
            ensure_result = deliver_core(
                _CORE_ENSURE_API,
                ensure_callback_request,
            )
            if not _exact_tree_equal(ensure_callback_request, ensure_request):
                raise ValueError("core ensure callback 篡改请求")
            _phase, _replayed, delegation_reference = _validate_core_result(
                ensure_result,
                request=ensure_request,
                callback_request=ensure_callback_request,
                operation="ensure",
            )
        except Exception as exc:
            # core ensure 异常此前被静默吞掉：任务卡死在 allocating 时
            # 没有任何日志可定位（实测三次派发失败后每 tick 重试、
            # 无告警无痕迹）。与其余 delivery 阶段保持同口径留痕。
            _log_delivery_exception(
                phase="core_ensure",
                job_id=prepared.job_id,
                exc=exc,
            )
            results.append(SchedulerDeliveryItem(
                prepared.entry_id,
                prepared.job_id,
                prepared.status,
                "core_ensure_retryable",
                None,
                None,
            ))
            continue
        # QueueEntry resource reservation and the authoritative Core allocating
        # transition are committed now. Runner may synchronously prepare an
        # environment for minutes; publish this exact state before its RPC.
        # A best-effort SSE failure must never undo an already committed
        # reservation or turn it into a retryable dispatch failure.
        if (on_core_ensured is not None and _phase == "prepared"
                and (not _replayed or prepared.status == "prepared")):
            try:
                on_core_ensured(prepared.job_id)
            except Exception as exc:
                Log.warning(f"[training-scheduler] reservation notification failed: {type(exc).__name__}")
        runner_intent = _rebuild_intent(intent)
        try:
            current_envelope, payload = _envelope_payload(
                envelope,
                intent=runner_intent,
            )
        except Exception:
            results.append(SchedulerDeliveryItem(
                prepared.entry_id,
                prepared.job_id,
                prepared.status,
                "uncertain",
                None,
                None,
            ))
            continue
        try:
            if runner_intent.runner_kind == "venv":
                repository.record_venv_dispatch_identity(
                    entry_id=runner_intent.entry_id, job_id=runner_intent.job_id,
                    project_id=runner_intent.project_id, dispatch_id=current_envelope.dispatch_id,
                    node_uuid=runner_intent.node_uuid, queue_entry_version=runner_intent.entry_version,
                )
        except Exception as exc:
            _log_delivery_exception(phase="cancel_dispatch_fence", job_id=prepared.job_id, exc=exc)
            if durable_dispatch and runner_intent.runner_kind == "venv":
                try:
                    def reset_preissue_job(transaction):
                        deliver_core("training.job.update_state", {
                            "actor_context": {"user_id": 0, "service_caller_plugin_id": "training-scheduler"},
                            "job_id": runner_intent.job_id, "new_state": "queued",
                            "runner_exec_handle": "", "runner_kind": "",
                            "assigned_node_uuids": (), "assigned_gpu_alloc_ids": (),
                            "version_expected": runner_intent.job_version + 1, "transaction": transaction,
                        })
                    repository.recover_venv_preissue_dispatch(
                        intent=runner_intent, dispatch_id=current_envelope.dispatch_id,
                        sync_job=reset_preissue_job,
                    )
                except Exception as recovery_exc:
                    _log_delivery_exception(phase="preissue_requeue", job_id=prepared.job_id, exc=recovery_exc)
            results.append(SchedulerDeliveryItem(prepared.entry_id, prepared.job_id, prepared.status,
                                                 "in_progress", None, None))
            continue
        try:
            if durable_dispatch and not repository.begin_dispatch_ledger(runner_intent,ensure_request):
                results.append(SchedulerDeliveryItem(prepared.entry_id,prepared.job_id,prepared.status,'in_progress',None,None))
                continue
        except Exception as exc:
            _log_delivery_exception(phase='dispatch_ledger',job_id=prepared.job_id,exc=exc)
            results.append(SchedulerDeliveryItem(prepared.entry_id,prepared.job_id,prepared.status,'in_progress',None,None))
            continue
        try:
            runner_result = deliver_runner(
                runner_intent.runner_plugin_id,
                _RUNNER_DISPATCH_API,
                delegation_reference,
                payload,
            )
        except RunnerDispatchInProgressError as exc:
            _log_delivery_exception(
                phase="runner_in_progress",
                job_id=prepared.job_id,
                exc=exc,
            )
            status = "in_progress"
        except RunnerDispatchCompensatedError as exc:
            _log_delivery_exception(
                phase="runner_compensated",
                job_id=prepared.job_id,
                exc=exc,
            )
            # compensated 的语义是「已确认没有遗留执行资源，可以安全重试」。
            # GPU 预留属于调度侧资源，runner 的补偿不会碰它；不释放的话下一轮
            # allocating replay 会因找不到匹配预留言判 stale，任务永久卡在
            # allocating（实测 4 个失败任务泄漏了 4 张卡）。
            # 释放失败时不能继续按可重试处理：预留会挂在非终态任务上，而泄漏
            # 回收只扫终态任务，重试只会把同一张卡越占越久。
            if durable_dispatch:
                handle=f'dispatch-{current_envelope.dispatch_id}'
                repository.begin_dispatch_compensation(handle,_compensated_dispatch_type(exc))
                status='compensated' if _schedule_compensated_retry(repository,prepared.job_id,exc,deliver_core,ledger_handle=handle) else 'uncertain'
            else:
                status=('compensated' if _release_compensated_reservation(repository,prepared.job_id) and _schedule_compensated_retry(repository,prepared.job_id,exc,deliver_core) else 'uncertain')
        except RunnerDispatchUncertainError as exc:
            _log_delivery_exception(
                phase="runner_uncertain",
                job_id=prepared.job_id,
                exc=exc,
            )
            status = "uncertain"
        except Exception as exc:
            _log_delivery_exception(
                phase="runner_unexpected",
                job_id=prepared.job_id,
                exc=exc,
            )
            # 跨插件边界（sandbox → SDK gateway）会把 runner 抛出的异常统一
            # 包装成 PluginExecutionError，原始类型名只留在 error_type 里。
            # 不按 error_type 还原，RunnerDispatchCompensatedError 的「可安全
            # 重试」语义就丢了，任务会按 uncertain 永久锁死。
            if read_optional_member(exc, lambda member: member.error_type, None) == "RunnerDispatchInProgressError":
                # 已认领的派发仍在准备中；按同一派发身份继续轮询。
                status = "in_progress"
            elif _compensated_dispatch_type(exc):
                if durable_dispatch:
                    handle=f'dispatch-{current_envelope.dispatch_id}'
                    repository.begin_dispatch_compensation(handle,_compensated_dispatch_type(exc))
                    status='compensated' if _schedule_compensated_retry(repository,prepared.job_id,exc,deliver_core,ledger_handle=handle) else 'uncertain'
                else:
                    status=('compensated' if _release_compensated_reservation(repository,prepared.job_id) and _schedule_compensated_retry(repository,prepared.job_id,exc,deliver_core) else 'uncertain')
            else:
                status = "uncertain"
        else:
            try:
                _validated_envelope, fresh_payload = _envelope_payload(
                    current_envelope,
                    intent=runner_intent,
                )
                if not _exact_tree_equal(payload, fresh_payload):
                    raise ValueError("Runner callback 篡改请求")
                receipt = _receipt_from_runner_result(
                    runner_result,
                    envelope=current_envelope,
                    intent=runner_intent,
                )
            except Exception:
                status = "uncertain"
            else:
                committed_receipt = _rebuild_receipt(receipt)
                commit_intent = _rebuild_intent(intent)
                commit_request = _core_request(
                    intent=commit_intent,
                    envelope=current_envelope,
                )
                try:
                    _commit_confirmed_dispatch(
                        repository, deliver_core, commit_request, durable_dispatch=durable_dispatch,
                    )
                    if _rebuild_receipt(committed_receipt) != receipt:
                        raise ValueError("core commit 前 Runner 回执重建不一致")
                except Exception as exc:
                    _log_delivery_exception(phase="core_commit", job_id=prepared.job_id, exc=exc)
                    if durable_dispatch:
                        _request_confirmed_dispatch_reconcile(repository, commit_request["exec_handle_id"])
                    results.append(SchedulerDeliveryItem(
                        prepared.entry_id, prepared.job_id, prepared.status,
                        "core_commit_retryable", committed_receipt, None,
                    ))
                    continue
                try:
                    acknowledgement_intent = _rebuild_intent(intent)
                    if acknowledgement_intent != intent:
                        raise ValueError("Queue ACK intent 重建不一致")
                    acknowledgement = _rebuild_acknowledgement(
                        acknowledge_single_entry_dispatch(
                            repository,
                            intent=acknowledgement_intent,
                        )
                    )
                    if (
                        acknowledgement.entry_id != intent.entry_id
                        or acknowledgement.job_id != intent.job_id
                        or acknowledgement.state != "dispatched"
                        or acknowledgement.version != intent.entry_version + 1
                    ):
                        raise ValueError("ACK 与 delivery intent 不匹配")
                except Exception:
                    if durable_dispatch:
                        _request_confirmed_dispatch_reconcile(repository, commit_request["exec_handle_id"])
                    results.append(SchedulerDeliveryItem(
                        prepared.entry_id,
                        prepared.job_id,
                        prepared.status,
                        "ack_retryable",
                        committed_receipt,
                        None,
                    ))
                    continue
                if durable_dispatch:
                    repository.finish_dispatch_ledger(f'dispatch-{current_envelope.dispatch_id}','done')
                status = (
                    "ack_replayed"
                    if acknowledgement.replayed
                    else "acknowledged"
                )
                results.append(SchedulerDeliveryItem(
                    prepared.entry_id,
                    prepared.job_id,
                    prepared.status,
                    status,
                    committed_receipt,
                    acknowledgement,
                ))
                continue
        results.append(SchedulerDeliveryItem(
            prepared.entry_id,
            prepared.job_id,
            prepared.status,
            status,
            None,
            None,
        ))
    items = tuple(results)
    return SchedulerDeliveryBatch(items, _delivery_counts(items))


__all__ = (
    "SchedulerDeliveryBatch",
    "SchedulerDeliveryCounts",
    "SchedulerDeliveryItem",
    "deliver_prepared_single_entries",
)
