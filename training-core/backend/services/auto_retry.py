"""完全基于声明式 SDK V3 数据访问实现的自动重试策略。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from src.plugin_sdk.data import DataClient
from src.plugin_sdk.runtime import get_context
from src.plugin_sdk.time import system_now

from ..dtos import ActorContext, SubmissionResult
from ..models import JobState
from ..repositories.auto_retry import AutoRetryJob, AutoRetryRepository
from .submission import retry_job


AUTO_RETRY_TASK_TYPE = "training_core.scan_auto_retries"
FAILURE_INFRASTRUCTURE = "infrastructure"
FAILURE_USER_CODE = "user_code"
FAILURE_UNKNOWN = "unknown"

_INFRA_FAILURE_ALIASES = frozenset({
    "infrastructure", "infra", "node_failure", "node_lost", "node_offline",
    "runner_lost", "runner_failure", "image_pull_failed", "registry_error",
    "disk_full", "preempted",
})
_INFRA_REASON_MARKERS = (
    "node offline", "node lost", "runner lost", "runner heartbeat", "image pull",
    "pull image", "manifest unknown", "registry", "no space left", "disk full",
    "preempt", "preempted",
    # 运行时/驱动与镜像不匹配属于平台环境问题，不是用户代码写错。缺少这些
    # marker 时会被 traceback 判成 user_code，用户看到的建议是「检查你的
    # 训练脚本」，而真实原因（镜像 CUDA 编译目标不含该卡算力、驱动版本过低）
    # 需要换镜像或换节点。
    #
    # 注意：CUDA OOM **不在此列**。显存耗尽是 batch size / 模型规模的选择
    # 问题，换节点重试只会把同样的任务再跑挂一次（自动重试还会形成风暴）。
    # 它应归 user_code，由用户调小 batch 或换更大显存的卡。
    #
    # 单独的 "compute capability" 也不在此列：训练脚本、日志或第三方库都可能
    # 打印这个词，作为 marker 会误伤正常任务。算力不匹配有两条常见报错形态：
    # PyTorch 是 "no kernel image is available"，TensorFlow 是
    # "minimum required Cuda capability is ..."；后者单独建一条窄 marker，
    # 而不是放宽成裸 "compute capability"。
    "no kernel image is available",
    "cudaerrornokernelimagefordevice",
    "minimum required cuda capability",
    "cuda driver version is insufficient",
    "cuda error 802",
    "unsupported gpu architecture",
    "nvidia driver",
    "libcuda.so",
    "cannot find libcuda",
)
_USER_REASON_MARKERS = (
    "traceback", "syntaxerror", "assertionerror", "module not found",
    "modulenotfounderror", "importerror", "user code", "exit code",
)
_RetrySubmitter = Callable[..., SubmissionResult]


@dataclass(frozen=True)
class AutoRetryDecision:
    """单个任务的自动重试决策结论。"""

    action: str
    job_id: str
    retry_job_id: str = ""
    reason: str = ""
    failure_type: str = ""
    next_attempt: int = 0
    due_at: Optional[datetime] = None


def classify_failure(
    *, state: str, failure_type: str = "", failure_reason: str = "", exit_code=None,
) -> str:
    """把失败信息归类为基础设施、用户代码或未知三类。

    判定顺序为：显式 failure_type 别名、任务状态、失败原因 marker，
    最后回落到退出码；无法判定时返回 unknown。

    Args:
        state: 任务终态。
        failure_type: 任务记录的失败类型。
        failure_reason: 失败原因文本。
        exit_code: 进程退出码。

    Returns:
        FAILURE_INFRASTRUCTURE、FAILURE_USER_CODE 或 FAILURE_UNKNOWN。
    """
    raw_type = str(failure_type or "").strip().lower()
    if raw_type in _INFRA_FAILURE_ALIASES:
        return FAILURE_INFRASTRUCTURE
    if raw_type in {FAILURE_USER_CODE, "user", "application", "app"}:
        return FAILURE_USER_CODE
    if str(state or "") == JobState.PREEMPTED:
        return FAILURE_INFRASTRUCTURE
    reason = str(failure_reason or "").strip().lower()
    if any(marker in reason for marker in _INFRA_REASON_MARKERS):
        return FAILURE_INFRASTRUCTURE
    if any(marker in reason for marker in _USER_REASON_MARKERS):
        return FAILURE_USER_CODE
    if exit_code not in (None, "", 0, "0"):
        return FAILURE_USER_CODE
    return FAILURE_UNKNOWN


def _retry_due_at(job: AutoRetryJob) -> datetime:
    """按已重试次数计算指数退避后的下次可重试时间（上限 24 小时）。"""
    exponent = min(job.retry_attempt, 10)
    wait_seconds = min(job.backoff_seconds * (2 ** exponent), 24 * 3600)
    anchor = job.state_changed_at or job.finished_at or job.submitted_at or system_now()
    return anchor + timedelta(seconds=wait_seconds)


def _skip(
    repository: AutoRetryRepository,
    job: AutoRetryJob,
    *,
    now: datetime,
    reason: str,
    mark_handled: bool = False,
    failure_type: str = "",
    next_attempt: int = 0,
    due_at: datetime | None = None,
) -> AutoRetryDecision:
    """构造跳过结论，并按需把任务标记为已处理以免反复扫描。

    Args:
        repository: 自动重试声明式仓储。
        job: 待跳过的任务记录。
        now: 当前时间基准。
        reason: 跳过原因。
        mark_handled: 是否同时标记已处理。
        failure_type: 已判定的失败类型。
        next_attempt: 下一次尝试序号。
        due_at: 退避到期时间。

    Returns:
        action 为 skipped 的决策结论。
    """
    if mark_handled:
        repository.mark_handled(job, now=now)
    return AutoRetryDecision(
        action="skipped",
        job_id=job.id,
        reason=reason,
        failure_type=failure_type,
        next_attempt=next_attempt,
        due_at=due_at,
    )


def attempt_auto_retry(
    data: DataClient,
    job_id: str,
    *,
    now: datetime | None = None,
    retry_submitter: _RetrySubmitter = retry_job,
) -> AutoRetryDecision:
    """对单个失败任务尝试一次自动重试，并落库重试账目。

    依次核对任务存在性、已处理标记、可重试状态、开关、结算完成、
    次数耗尽、失败类型白名单与退避到期；已存在同次重试时直接复用，
    否则以幂等键提交新任务。

    Args:
        data: SDK 数据客户端。
        job_id: 失败任务 ID。
        now: 当前时间基准，缺省取系统时间。
        retry_submitter: 提交重试任务的回调，默认 retry_job。

    Returns:
        retried、exhausted 或 skipped 决策结论。

    Raises:
        TypeError: data 不是精确 DataClient，或 retry_submitter 不可调用。
        ValueError: now 不是带时区时间。
    """
    if type(data) is not DataClient:
        raise TypeError("data 必须是精确 DataClient")
    if not callable(retry_submitter):
        raise TypeError("retry_submitter 必须可调用")
    current_time = now or system_now()
    if current_time.tzinfo is None or current_time.utcoffset() is None:
        raise ValueError("now 必须是带时区时间")
    repository = AutoRetryRepository(data)
    source = repository.get(str(job_id))
    if source is None:
        return AutoRetryDecision(action="skipped", job_id=str(job_id), reason="not_found")
    if source.handled_at is not None:
        return _skip(repository, source, now=current_time, reason="handled")
    if source.state not in (JobState.FAILED, JobState.PREEMPTED):
        return _skip(repository, source, now=current_time, reason="not_retryable_state")
    if not source.enabled:
        return _skip(repository, source, now=current_time, reason="disabled", mark_handled=True)
    if source.actual_gpu_hours is None:
        return _skip(repository, source, now=current_time, reason="not_settled")
    if source.exhausted_at is not None:
        return _skip(repository, source, now=current_time, reason="exhausted")

    next_attempt = source.retry_attempt + 1
    if source.max_attempts <= 0:
        return _skip(
            repository, source, now=current_time, reason="max_attempts_zero",
            mark_handled=True, next_attempt=next_attempt,
        )
    if next_attempt > source.max_attempts:
        repository.mark_exhausted(source, now=current_time)
        return AutoRetryDecision(
            action="exhausted",
            job_id=source.id,
            reason="max_attempts_reached",
            next_attempt=next_attempt,
        )

    failure_type = classify_failure(
        state=source.state,
        failure_type=source.failure_type,
        failure_reason=source.failure_reason,
        exit_code=source.exit_code,
    )
    if failure_type not in source.failure_types:
        return _skip(
            repository, source, now=current_time, reason="failure_type_not_retryable",
            mark_handled=True, failure_type=failure_type, next_attempt=next_attempt,
        )

    due_at = _retry_due_at(source)
    if due_at > current_time:
        return _skip(
            repository, source, now=current_time, reason="backoff_not_due",
            failure_type=failure_type, next_attempt=next_attempt, due_at=due_at,
        )

    existing_retry_id = repository.find_retry(source.id, next_attempt=next_attempt)
    if existing_retry_id:
        repository.record_retry_created(
            source,
            retry_job_id=existing_retry_id,
            next_attempt=next_attempt,
            failure_type=failure_type,
            now=current_time,
        )
        return AutoRetryDecision(
            action="skipped",
            job_id=source.id,
            retry_job_id=existing_retry_id,
            reason="retry_already_created",
            failure_type=failure_type,
            next_attempt=next_attempt,
        )

    actor = ActorContext(user_id=source.submitted_by_user_id, username="", is_superuser=False)
    result = retry_submitter(
        actor,
        source.id,
        idempotency_key=f"auto-retry:{source.id}:{next_attempt}",
    )
    repository.record_retry_created(
        source,
        retry_job_id=result.job_id,
        next_attempt=next_attempt,
        failure_type=failure_type,
        now=current_time,
    )
    return AutoRetryDecision(
        action="retried",
        job_id=source.id,
        retry_job_id=result.job_id,
        failure_type=failure_type,
        next_attempt=next_attempt,
    )


def scan_auto_retries(
    data: DataClient,
    *,
    limit: int = 200,
    now: datetime | None = None,
    retry_submitter: _RetrySubmitter = retry_job,
) -> dict[str, int]:
    """扫描待自动重试的候选任务并逐个尝试，返回分类计数。

    单条任务异常只计入 errors，不中断整轮扫描。

    Args:
        data: SDK 数据客户端。
        limit: 单轮扫描上限，取值 1 到 500。
        now: 当前时间基准，缺省取系统时间。
        retry_submitter: 提交重试任务的回调。

    Returns:
        含 scanned、retried、skipped、exhausted、errors 的计数字典。

    Raises:
        ValueError: limit 不是 1 到 500 的整数。
    """
    if type(limit) is not int or isinstance(limit, bool) or not 1 <= limit <= 500:
        raise ValueError("limit 必须在 1 到 500 之间")
    current_time = now or system_now()
    rows = AutoRetryRepository(data).list_candidates(limit=limit)
    result = {"scanned": len(rows), "retried": 0, "skipped": 0, "exhausted": 0, "errors": 0}
    for row in rows:
        try:
            decision = attempt_auto_retry(
                data,
                row.id,
                now=current_time,
                retry_submitter=retry_submitter,
            )
        except Exception:
            result["errors"] += 1
            continue
        if decision.action == "retried":
            result["retried"] += 1
        elif decision.action == "exhausted":
            result["exhausted"] += 1
        else:
            result["skipped"] += 1
    return result


def scan_auto_retries_handler(payload: object = None) -> dict[str, int]:
    """调度任务入口：解析 payload 中的扫描上限并执行一轮自动重试扫描。

    Args:
        payload: 任务载荷，允许为空对象或仅含 limit 字段。

    Returns:
        扫描分类计数字典。

    Raises:
        ValueError: payload 不是对象、含未知字段，或 limit 非 1 到 500 的整数。
    """
    if payload is None:
        body: Mapping[str, object] = {}
    elif type(payload) is dict:
        body = payload
    else:
        raise ValueError("payload 必须是对象")
    unknown = set(body) - {"limit"}
    if unknown:
        raise ValueError(f"未知字段: {', '.join(sorted(unknown))}")
    raw_limit = body.get("limit", 200)
    if type(raw_limit) is not int or isinstance(raw_limit, bool):
        raise ValueError("limit 必须是整数")
    if not 1 <= raw_limit <= 500:
        raise ValueError("limit 必须在 1 到 500 之间")
    return scan_auto_retries(get_context().data, limit=raw_limit)


__all__ = (
    "AUTO_RETRY_TASK_TYPE",
    "FAILURE_INFRASTRUCTURE",
    "FAILURE_USER_CODE",
    "FAILURE_UNKNOWN",
    "AutoRetryDecision",
    "classify_failure",
    "attempt_auto_retry",
    "scan_auto_retries",
    "scan_auto_retries_handler",
)
