"""GPU 低利用率告警的纯 SDK V3 预备用例。

本模块只编排冻结仓储投影与调用方注入的 resolver，既不访问宿主，也不发布事件。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import json
import math
from types import MappingProxyType

from ..repositories import SchedulerDataRepository


EVENT_GPU_LOW_UTILIZATION = "training.scheduler.gpu.low_utilization"
EVENT_GPU_LOW_UTILIZATION_RECOVERED = "training.scheduler.gpu.low_utilization_recovered"
MAX_GPU_ALERT_PAYLOAD_BYTES = 4_096
MAX_GPU_TELEMETRY_SAMPLE_COUNT = 10_000_000
_MAX_GPU_RUNTIME_SECONDS = 315_537_897_599


def _aware_datetime(value: object, *, field_name: str) -> datetime:
    """校验时间为带时区的 datetime，拒绝 naive 时间。"""
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} 必须是带时区的 datetime")
    return value


def _identity_text(value: object, *, field_name: str, max_length: int) -> str:
    """严格校验标识文本：不允许任何空白字符，且长度与控制字符受限。"""
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > max_length
        or any(character.isspace() for character in value)
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ValueError(f"{field_name} 无效")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} 必须是有效 UTF-8 文本") from exc
    return value


def _display_text(value: object, *, field_name: str, max_length: int) -> str:
    """严格校验展示文本：允许普通空格但禁止其它空白与控制字符。"""
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > max_length
        or any(character.isspace() and character != " " for character in value)
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ValueError(f"{field_name} 无效")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} 必须是有效 UTF-8 文本") from exc
    return value


def _exact_bounded_int(value: object, *, field_name: str, minimum: int, maximum: int) -> int:
    """严格校验整数值在闭区间内，并拒绝 bool 冒充整数。"""
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValueError(f"{field_name} 必须在 {minimum} 到 {maximum} 之间")
    return value


def _finite_percent(value: object, *, field_name: str) -> float:
    """校验百分比为 0 到 100 之间的有限数值。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} 必须是有限数值")
    try:
        normalized = float(value)
    except OverflowError as exc:
        raise ValueError(f"{field_name} 必须是有限数值") from exc
    if not math.isfinite(normalized) or not 0.0 <= normalized <= 100.0:
        raise ValueError(f"{field_name} 必须在 0 到 100 之间")
    return normalized


@dataclass(frozen=True)
class GpuAlertConfig:
    """GPU 告警单页扫描的严格有界配置。"""

    limit: int = 500
    window_seconds: int = 900
    min_runtime_seconds: int = 300
    utilization_threshold: int | float = 10.0
    min_samples: int = 1

    def __post_init__(self) -> None:
        """校验扫描上限、时间窗、最短运行时长、利用率阈值与最小样本数。"""
        _exact_bounded_int(self.limit, field_name="limit", minimum=1, maximum=500)
        _exact_bounded_int(
            self.window_seconds,
            field_name="window_seconds",
            minimum=60,
            maximum=86_400,
        )
        _exact_bounded_int(
            self.min_runtime_seconds,
            field_name="min_runtime_seconds",
            minimum=60,
            maximum=86_400,
        )
        _finite_percent(self.utilization_threshold, field_name="utilization_threshold")
        _exact_bounded_int(
            self.min_samples,
            field_name="min_samples",
            minimum=1,
            maximum=10_000,
        )


@dataclass(frozen=True)
class GpuTelemetrySummary:
    """授权 telemetry adapter 返回的最小、不可变统计结果。"""

    node_uuid: str
    accelerator_id: str
    average_utilization: int | float | None
    sample_count: int

    def __post_init__(self) -> None:
        """校验节点与加速器标识、样本数范围，并要求平均值与样本数同时有或同时无。"""
        _identity_text(self.node_uuid, field_name="node_uuid", max_length=64)
        _identity_text(self.accelerator_id, field_name="accelerator_id", max_length=128)
        if isinstance(self.sample_count, bool) or not isinstance(self.sample_count, int):
            raise ValueError("sample_count 必须是整数")
        if not 0 <= self.sample_count <= MAX_GPU_TELEMETRY_SAMPLE_COUNT:
            raise ValueError("sample_count 超出允许范围")
        if self.average_utilization is None:
            if self.sample_count != 0:
                raise ValueError("无平均值时 sample_count 必须为 0")
            return
        _finite_percent(self.average_utilization, field_name="average_utilization")
        if self.sample_count == 0:
            raise ValueError("有平均值时 sample_count 必须大于 0")


@dataclass(frozen=True)
class GpuJobIdentity:
    """training-core adapter 返回的最小任务身份。"""

    project_id: str
    job_id: str

    def __post_init__(self) -> None:
        """校验项目 ID 与任务 ID 的身份文本约束。"""
        _identity_text(self.project_id, field_name="project_id", max_length=128)
        _identity_text(self.job_id, field_name="job_id", max_length=128)


@dataclass(frozen=True)
class GpuUtilizationAlertIntent:
    """数据查询和 resolver 完成后交给调用方的冻结事件意图。"""

    project_id: str
    job_id: str
    allocation_id: str
    gpu_device_id: str
    node_uuid: str
    accelerator_id: str
    allocation_state: str
    reserved_at: datetime
    runtime_seconds: int
    window_seconds: int
    sample_count: int
    average_utilization: float
    threshold: float
    vendor: str
    model: str
    _classification_average_utilization: float = field(repr=False, compare=False)
    resolved: bool

    def __post_init__(self) -> None:
        """校验各项标识、时间与计数，并核对 resolved 与阈值判定及 payload 字节预算。"""
        _identity_text(self.project_id, field_name="project_id", max_length=128)
        _identity_text(self.job_id, field_name="job_id", max_length=128)
        _identity_text(self.allocation_id, field_name="allocation_id", max_length=128)
        _identity_text(self.gpu_device_id, field_name="gpu_device_id", max_length=128)
        _identity_text(self.node_uuid, field_name="node_uuid", max_length=64)
        _identity_text(self.accelerator_id, field_name="accelerator_id", max_length=128)
        if self.allocation_state != "active":
            raise ValueError("allocation_state 必须是 active")
        _aware_datetime(self.reserved_at, field_name="reserved_at")
        _exact_bounded_int(
            self.runtime_seconds,
            field_name="runtime_seconds",
            minimum=0,
            maximum=_MAX_GPU_RUNTIME_SECONDS,
        )
        _exact_bounded_int(
            self.window_seconds,
            field_name="window_seconds",
            minimum=60,
            maximum=86_400,
        )
        if (
            isinstance(self.sample_count, bool)
            or not isinstance(self.sample_count, int)
            or not 1 <= self.sample_count <= MAX_GPU_TELEMETRY_SAMPLE_COUNT
        ):
            raise ValueError("sample_count 无效")
        average = _finite_percent(self.average_utilization, field_name="average_utilization")
        classification_average = _finite_percent(
            self._classification_average_utilization,
            field_name="_classification_average_utilization",
        )
        threshold = _finite_percent(self.threshold, field_name="threshold")
        _display_text(self.vendor, field_name="vendor", max_length=32)
        _display_text(self.model, field_name="model", max_length=128)
        if not isinstance(self.resolved, bool):
            raise ValueError("resolved 必须是布尔值")
        if average != round(classification_average, 4):
            raise ValueError("payload 平均利用率与原始分类值不一致")
        if self.resolved != (classification_average >= threshold):
            raise ValueError("resolved 与利用率阈值不一致")
        serialized = json.dumps(
            self._payload_values(),
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        if len(serialized) > MAX_GPU_ALERT_PAYLOAD_BYTES:
            raise ValueError("GPU 告警 payload 超过字节预算")

    def _payload_values(self) -> dict[str, object]:
        """构造事件 payload 字典，仅在已恢复时附带 resolved 标记。"""
        values: dict[str, object] = {
            "project_id": self.project_id,
            "job_id": self.job_id,
            "allocation_id": self.allocation_id,
            "gpu_device_id": self.gpu_device_id,
            "node_uuid": self.node_uuid,
            "accelerator_id": self.accelerator_id,
            "allocation_state": self.allocation_state,
            "reserved_at": self.reserved_at.isoformat(),
            "runtime_seconds": self.runtime_seconds,
            "window_seconds": self.window_seconds,
            "sample_count": self.sample_count,
            "average_utilization": self.average_utilization,
            "threshold": self.threshold,
            "vendor": self.vendor,
            "model": self.model,
        }
        if self.resolved:
            values["resolved"] = True
        return values

    @property
    def payload(self) -> Mapping[str, object]:
        """返回不可就地修改的只读事件 payload 视图。"""
        return MappingProxyType(self._payload_values())

    @property
    def event_name(self) -> str:
        """按是否已恢复选择低利用率告警或恢复事件名。"""
        return (
            EVENT_GPU_LOW_UTILIZATION_RECOVERED
            if self.resolved
            else EVENT_GPU_LOW_UTILIZATION
        )


@dataclass(frozen=True)
class GpuAlertScanResult:
    """一次只读扫描的冻结计数与事件意图。"""

    scanned_allocations: int
    events_published: int
    recovery_events_published: int
    skipped_allocations: int
    intents: tuple[GpuUtilizationAlertIntent, ...]

    def __post_init__(self) -> None:
        """校验各计数为非负整数、intents 类型正确，且计数与意图集合自洽。"""
        for field_name, value in (
            ("scanned_allocations", self.scanned_allocations),
            ("events_published", self.events_published),
            ("recovery_events_published", self.recovery_events_published),
            ("skipped_allocations", self.skipped_allocations),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field_name} 无效")
        if not isinstance(self.intents, tuple) or any(
            not isinstance(intent, GpuUtilizationAlertIntent) for intent in self.intents
        ):
            raise ValueError("intents 必须是冻结事件意图元组")
        if self.events_published + self.recovery_events_published != len(self.intents):
            raise ValueError("事件计数与 intents 不一致")
        if len(self.intents) + self.skipped_allocations != self.scanned_allocations:
            raise ValueError("GPU 告警扫描计数不一致")


def scan_gpu_utilization_alerts(
    repository: SchedulerDataRepository,
    *,
    now: datetime,
    config: GpuAlertConfig,
    resolve_telemetry: Callable[[str, str, int], GpuTelemetrySummary | None],
    resolve_job_identity: Callable[[str], GpuJobIdentity | None],
) -> GpuAlertScanResult:
    """先完成声明式查询，再逐项解析 telemetry 和任务身份。

    Args:
        repository: 调度器声明式数据仓储。
        now: 当前时间基准，必须带时区。
        config: 告警扫描配置，决定时间窗、最短运行时长、阈值与扫描上限。
        resolve_telemetry: 按节点与加速器 ID 解析利用率摘要的回调。
        resolve_job_identity: 按任务 ID 解析项目归属的回调。

    Returns:
        只读扫描结果，含各类计数与可发布的冻结事件意图元组。

    Raises:
        TypeError: repository、config 类型不符，或 resolver 回调不可调用。
    """
    if not isinstance(repository, SchedulerDataRepository):
        raise TypeError("repository 必须是 SchedulerDataRepository")
    current_time = _aware_datetime(now, field_name="now")
    if not isinstance(config, GpuAlertConfig):
        raise TypeError("config 必须是 GpuAlertConfig")
    if not callable(resolve_telemetry):
        raise TypeError("resolve_telemetry 必须可调用")
    if not callable(resolve_job_identity):
        raise TypeError("resolve_job_identity 必须可调用")

    cutoff = current_time - timedelta(seconds=config.min_runtime_seconds)
    candidates = repository.list_gpu_utilization_alert_candidates(
        cutoff=cutoff,
        limit=config.limit,
    )
    threshold = _finite_percent(
        config.utilization_threshold,
        field_name="utilization_threshold",
    )
    intents: list[GpuUtilizationAlertIntent] = []
    skipped = 0
    for candidate in candidates:
        device = candidate.device
        if device is None:
            skipped += 1
            continue
        try:
            telemetry = resolve_telemetry(
                device.node_uuid,
                device.accelerator_id,
                config.window_seconds,
            )
        except Exception:
            skipped += 1
            continue
        if (
            not isinstance(telemetry, GpuTelemetrySummary)
            or telemetry.node_uuid != device.node_uuid
            or telemetry.accelerator_id != device.accelerator_id
            or telemetry.average_utilization is None
            or telemetry.sample_count < config.min_samples
        ):
            skipped += 1
            continue
        try:
            identity = resolve_job_identity(candidate.job_id)
        except Exception:
            skipped += 1
            continue
        if not isinstance(identity, GpuJobIdentity) or identity.job_id != candidate.job_id:
            skipped += 1
            continue
        classification_average = float(telemetry.average_utilization)
        average = round(classification_average, 4)
        intents.append(GpuUtilizationAlertIntent(
            project_id=identity.project_id,
            job_id=candidate.job_id,
            allocation_id=candidate.id,
            gpu_device_id=device.id,
            node_uuid=device.node_uuid,
            accelerator_id=device.accelerator_id,
            allocation_state=candidate.state,
            reserved_at=candidate.reserved_at,
            runtime_seconds=max(0, int((current_time - candidate.reserved_at).total_seconds())),
            window_seconds=config.window_seconds,
            sample_count=telemetry.sample_count,
            average_utilization=average,
            threshold=threshold,
            vendor=device.vendor,
            model=device.model,
            _classification_average_utilization=classification_average,
            resolved=classification_average >= threshold,
        ))

    low_events = sum(1 for intent in intents if not intent.resolved)
    recovery_events = len(intents) - low_events
    return GpuAlertScanResult(
        scanned_allocations=len(candidates),
        events_published=low_events,
        recovery_events_published=recovery_events,
        skipped_allocations=skipped,
        intents=tuple(intents),
    )


__all__ = (
    "EVENT_GPU_LOW_UTILIZATION",
    "EVENT_GPU_LOW_UTILIZATION_RECOVERED",
    "MAX_GPU_ALERT_PAYLOAD_BYTES",
    "MAX_GPU_TELEMETRY_SAMPLE_COUNT",
    "GpuAlertConfig",
    "GpuAlertScanResult",
    "GpuJobIdentity",
    "GpuTelemetrySummary",
    "GpuUtilizationAlertIntent",
    "scan_gpu_utilization_alerts",
)
