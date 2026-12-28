"""队列等待告警的纯 SDK V3 扫描实现（经 ``training_core.scheduler_scan_queue_wait_alerts`` live worker 处理器接线）。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import json
from types import MappingProxyType

from src.plugin_sdk.security import sanitize_error
from src.plugin_sdk.validation import CONTROL_CHAR_RE

from ..repositories import QueueEntryRecord, SchedulerDataRepository


EVENT_QUEUE_WAIT_OVERDUE = "training.scheduler.queue.wait_overdue"
MAX_QUEUE_WAIT_ALERT_LAST_ERROR_CHARS = 1_000
MAX_QUEUE_WAIT_ALERT_PAYLOAD_BYTES = 8_192


def _required_identity_text(value: object, *, field_name: str) -> str:
    """严格校验标识文本：必须为无空白、无控制字符且长度受限的字符串。"""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} 必须是字符串")
    normalized = value.strip()
    if (
        value != normalized
        or not normalized
        or len(normalized) > 128
        or any(character.isspace() for character in normalized)
        or CONTROL_CHAR_RE.search(normalized) is not None
    ):
        raise ValueError(f"{field_name} 无效")
    return normalized


def _aware_datetime(value: object, *, field_name: str) -> datetime:
    """校验时间为带时区的 datetime，拒绝 naive 时间。"""
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} 必须是带时区的 datetime")
    return value


def _sanitize_last_error(value: str) -> str:
    """先脱敏并清洗所有 ASCII 控制字符，最后才执行字符预算截断。"""
    redacted = sanitize_error(value)
    cleaned = CONTROL_CHAR_RE.sub(" ", redacted)
    return cleaned[:MAX_QUEUE_WAIT_ALERT_LAST_ERROR_CHARS]


@dataclass(frozen=True)
class QueueJobIdentity:
    """training-core resolver 返回的最小任务身份。"""

    project_id: str
    job_id: str

    def __post_init__(self) -> None:
        """校验项目 ID 与任务 ID 的身份文本约束。"""
        _required_identity_text(self.project_id, field_name="project_id")
        _required_identity_text(self.job_id, field_name="job_id")


@dataclass(frozen=True)
class QueueWaitAlertConfig:
    """队列等待告警的有界扫描配置。"""

    wait_threshold_seconds: int = 3_600
    include_allocating: bool = False
    limit: int = 500

    def __post_init__(self) -> None:
        """校验等待阈值、开关与扫描上限是否在允许区间内。"""
        if (
            isinstance(self.wait_threshold_seconds, bool)
            or not isinstance(self.wait_threshold_seconds, int)
            or not 60 <= self.wait_threshold_seconds <= 604_800
        ):
            raise ValueError("wait_threshold_seconds 必须在 60 到 604800 之间")
        if not isinstance(self.include_allocating, bool):
            raise ValueError("include_allocating 必须是布尔值")
        if isinstance(self.limit, bool) or not isinstance(self.limit, int) or not 1 <= self.limit <= 500:
            raise ValueError("limit 必须在 1 到 500 之间")


@dataclass(frozen=True)
class QueueWaitAlertIntent:
    """调用方可在用例返回后发布的不可变事件意图。"""

    project_id: str
    job_id: str
    queue_entry_id: str
    queue_state: str
    priority: int
    attempts: int
    submitted_at: datetime
    state_changed_at: datetime | None
    wait_seconds: int
    threshold_seconds: int
    last_error: str
    event_name: str = field(default=EVENT_QUEUE_WAIT_OVERDUE, init=False)

    def __post_init__(self) -> None:
        """校验身份、队列状态、时间与计数合法性，并确保 last_error 已脱敏且 payload 在字节预算内。"""
        _required_identity_text(self.project_id, field_name="project_id")
        _required_identity_text(self.job_id, field_name="job_id")
        _required_identity_text(self.queue_entry_id, field_name="queue_entry_id")
        if self.queue_state not in {"waiting", "allocating"}:
            raise ValueError("queue_state 无效")
        if isinstance(self.priority, bool) or not isinstance(self.priority, int):
            raise ValueError("priority 无效")
        if isinstance(self.attempts, bool) or not isinstance(self.attempts, int) or self.attempts < 0:
            raise ValueError("attempts 无效")
        _aware_datetime(self.submitted_at, field_name="submitted_at")
        if self.state_changed_at is not None:
            _aware_datetime(self.state_changed_at, field_name="state_changed_at")
        if (
            isinstance(self.wait_seconds, bool)
            or not isinstance(self.wait_seconds, int)
            or self.wait_seconds < 0
        ):
            raise ValueError("wait_seconds 无效")
        if (
            isinstance(self.threshold_seconds, bool)
            or not isinstance(self.threshold_seconds, int)
            or not 60 <= self.threshold_seconds <= 604_800
        ):
            raise ValueError("threshold_seconds 无效")
        if (
            not isinstance(self.last_error, str)
            or len(self.last_error) > MAX_QUEUE_WAIT_ALERT_LAST_ERROR_CHARS
            or CONTROL_CHAR_RE.search(self.last_error) is not None
            or sanitize_error(self.last_error) != self.last_error
        ):
            raise ValueError("last_error 未满足脱敏、控制字符或长度约束")
        serialized = json.dumps(
            self._payload_values(),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(serialized) > MAX_QUEUE_WAIT_ALERT_PAYLOAD_BYTES:
            raise ValueError("队列等待告警 payload 超过字节预算")

    def _payload_values(self) -> dict[str, object]:
        """构造事件 payload 的字典形式，时间字段序列化为 ISO 文本。"""
        return {
            "project_id": self.project_id,
            "job_id": self.job_id,
            "queue_entry_id": self.queue_entry_id,
            "queue_state": self.queue_state,
            "priority": self.priority,
            "attempts": self.attempts,
            "submitted_at": self.submitted_at.isoformat(),
            "state_changed_at": (
                self.state_changed_at.isoformat() if self.state_changed_at is not None else None
            ),
            "wait_seconds": self.wait_seconds,
            "threshold_seconds": self.threshold_seconds,
            "last_error": self.last_error,
        }

    @property
    def payload(self) -> Mapping[str, object]:
        """返回与现有 V1 事件一致、不可就地修改的 payload。"""
        return MappingProxyType(self._payload_values())


@dataclass(frozen=True)
class QueueWaitAlertScanResult:
    """只读扫描结果；``alert_intents`` 必须与 intents 数量一致。"""

    scanned_entries: int
    alert_intents: int
    skipped_entries: int
    intents: tuple[QueueWaitAlertIntent, ...]

    def __post_init__(self) -> None:
        """校验计数为非负整数、intents 类型正确，且计数与意图集合自洽。"""
        if (
            isinstance(self.scanned_entries, bool)
            or not isinstance(self.scanned_entries, int)
            or self.scanned_entries < 0
        ):
            raise ValueError("scanned_entries 无效")
        if (
            isinstance(self.alert_intents, bool)
            or not isinstance(self.alert_intents, int)
            or self.alert_intents < 0
        ):
            raise ValueError("alert_intents 无效")
        if (
            isinstance(self.skipped_entries, bool)
            or not isinstance(self.skipped_entries, int)
            or self.skipped_entries < 0
        ):
            raise ValueError("skipped_entries 无效")
        if not isinstance(self.intents, tuple) or any(
            not isinstance(intent, QueueWaitAlertIntent) for intent in self.intents
        ):
            raise ValueError("intents 必须是 QueueWaitAlertIntent 元组")
        if self.alert_intents != len(self.intents):
            raise ValueError("alert_intents 与 intents 数量不一致")
        if self.alert_intents + self.skipped_entries != self.scanned_entries:
            raise ValueError("扫描结果计数不一致")


def scan_queue_wait_alerts(
    repository: SchedulerDataRepository,
    *,
    now: datetime,
    config: QueueWaitAlertConfig,
    resolve_job_identity: Callable[[str], QueueJobIdentity | None],
) -> QueueWaitAlertScanResult:
    """读取逾期投影并在事务外调用 resolver；本模块不直接访问 host 或发布事件。

    Args:
        repository: 调度器声明式数据仓储。
        now: 当前时间基准，必须带时区。
        config: 告警扫描配置，决定阈值、是否含 allocating 与扫描上限。
        resolve_job_identity: 按任务 ID 解析项目归属的回调，异常或身份不符按跳过计入。

    Returns:
        只读扫描结果，含扫描、告警与跳过计数及可发布的意图元组。

    Raises:
        TypeError: repository、config 或 resolve_job_identity 类型不符。
    """
    if not isinstance(repository, SchedulerDataRepository):
        raise TypeError("repository 必须是 SchedulerDataRepository")
    current_time = _aware_datetime(now, field_name="now")
    if not isinstance(config, QueueWaitAlertConfig):
        raise TypeError("config 必须是 QueueWaitAlertConfig")
    if not callable(resolve_job_identity):
        raise TypeError("resolve_job_identity 必须可调用")

    cutoff = current_time - timedelta(seconds=config.wait_threshold_seconds)
    entries = repository.list_overdue_queue_entries(
        cutoff=cutoff,
        include_allocating=config.include_allocating,
        limit=config.limit,
    )
    intents: list[QueueWaitAlertIntent] = []
    skipped = 0
    for entry in entries:
        try:
            identity = resolve_job_identity(entry.job_id)
        except Exception:
            skipped += 1
            continue
        if not isinstance(identity, QueueJobIdentity) or identity.job_id != entry.job_id:
            skipped += 1
            continue
        intents.append(_intent_from_entry(
            entry,
            identity=identity,
            now=current_time,
            threshold_seconds=config.wait_threshold_seconds,
        ))

    return QueueWaitAlertScanResult(
        scanned_entries=len(entries),
        alert_intents=len(intents),
        skipped_entries=skipped,
        intents=tuple(intents),
    )


def _intent_from_entry(
    entry: QueueEntryRecord,
    *,
    identity: QueueJobIdentity,
    now: datetime,
    threshold_seconds: int,
) -> QueueWaitAlertIntent:
    """由队列条目与任务身份构造告警意图，等待时长按提交时间推算并做下限保护。"""
    return QueueWaitAlertIntent(
        project_id=identity.project_id,
        job_id=entry.job_id,
        queue_entry_id=entry.id,
        queue_state=entry.state,
        priority=entry.priority,
        attempts=entry.attempts,
        submitted_at=entry.submitted_at,
        state_changed_at=entry.state_changed_at,
        wait_seconds=max(0, int((now - entry.submitted_at).total_seconds())),
        threshold_seconds=threshold_seconds,
        last_error=_sanitize_last_error(entry.last_error),
    )


__all__ = (
    "EVENT_QUEUE_WAIT_OVERDUE",
    "MAX_QUEUE_WAIT_ALERT_LAST_ERROR_CHARS",
    "MAX_QUEUE_WAIT_ALERT_PAYLOAD_BYTES",
    "QueueJobIdentity",
    "QueueWaitAlertConfig",
    "QueueWaitAlertIntent",
    "QueueWaitAlertScanResult",
    "scan_queue_wait_alerts",
)
