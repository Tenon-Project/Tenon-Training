"""training-scheduler 的 SDK V3 声明式数据仓储。

本模块只接受 SDK 的冻结数据 DTO，并将 GPU 设备目录收敛为固定的自然键、
列表和 CAS 更新操作。调度器仍在分批迁移，未切换的旧服务不得导入本模块。
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from types import MappingProxyType
from typing import Callable, Mapping
from unicodedata import category as unicode_category
from uuid import UUID, uuid4

from src.plugin_sdk.data import (
    CreateRecord,
    DataFilter,
    DataPredicate,
    DataQuery,
    DataSort,
    DataTransaction,
    NamedQueryRequest,
    PageDTO,
    RecordDTO,
    RecordKey,
    RelationPath,
    UpdateRecord,
)
from src.plugin_sdk.errors import PluginConflictError, PluginQuotaError
from src.plugin_sdk.system.nodes import NodeAcceleratorObservation

from .guard_execution import QueueGuardExecution, read_queue_guard_result, record_queue_guard_result
from .lifecycle_facts import persist_queue_lifecycle
from src.plugin_sdk.runtime import get_context
from src.plugin_sdk.time import parse_datetime_value
from src.plugin_sdk.workload import ALLOWED_RUNNER_KINDS

from .compute_resources import (
    _lock_node,
    ComputePlacement,
    ComputeResources,
    active_reservations,
    compute_usage,
    release_compute,
    reserve_compute,
)


_UNSPECIFIED_POOL_SCOPE = object()


def _record_key(value: object) -> RecordKey:
    """把主键值归一为 SDK 的 RecordKey：纯十进制文本转整数，其余保留文本。"""
    text = str(value)
    return RecordKey(int(text) if text.isdecimal() else text)


def _strict_record_key_identity(value: object, *, field_name: str) -> int | str:
    """严格校验主键身份：正整数直接返回，其余交给终态身份校验。"""
    if type(value) is int:
        if value <= 0:
            raise ValueError(f"{field_name} 无效")
        return value
    return _strict_terminal_identity(value, field_name=field_name)


def _strict_resource_pool_slug(value: object) -> str:
    """校验资源池 slug：非空、无首尾空白、长度不超过 64 且只含字母数字下划线连字符。"""
    if (
        type(value) is not str
        or value != value.strip()
        or not value
        or len(value) > 64
        or any(
            not (
                "a" <= character <= "z"
                or "A" <= character <= "Z"
                or "0" <= character <= "9"
                or character in {"_", "-"}
            )
            for character in value
        )
    ):
        raise ValueError("资源池 slug 无效")
    return value


def _strict_node_uuid(value: object, *, field_name: str = "node_uuid") -> str:
    """校验节点 UUID 文本：非空、无空白与控制符、字符数受限且可编码为 UTF-8。"""
    if (
        type(value) is not str
        or value != value.strip()
        or not value
        or len(value) > 128
        or any(
            character.isspace()
            or ord(character) < 32
            or ord(character) == 127
            for character in value
        )
    ):
        raise ValueError(f"{field_name} 无效")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} 必须是有效 UTF-8") from exc
    if len(encoded) > 512:
        raise ValueError(f"{field_name} UTF-8 长度无效")
    return value


CANCEL_INTENT_MARKER_PREFIX = "__scheduler_cancel_intent_v1__:"
CANCEL_RUNNER_REQUESTED_MARKER = f"{CANCEL_INTENT_MARKER_PREFIX}runner"
from ..repositories.cancellation_fence import (
    MARKER as CANCEL_CLEANUP_PENDING_MARKER, prepare_fence, mark_pending, require_cleanup, record_dispatch, pending_fence,
)
CANCEL_SETTLEMENT_PENDING_MARKER = f"{CANCEL_INTENT_MARKER_PREFIX}settlement"


class SchedulerDataContractViolation(RuntimeError):
    """Host 数据响应违反已声明契约，不能降级为容量或并发冲突。"""


class StaleSingleEntryDispatchCandidate(RuntimeError):
    """候选在 resolver 完成前已改变，调用方必须放弃本次准备。"""


class GpuReservationConflict(ValueError):
    """设备版本、状态、MIG 形态或占用在选择后发生容量竞争。"""


@dataclass(frozen=True)
class GpuDeviceRecord:
    """调度器可见的 GPU 设备快照，不泄露 ORM 实例。"""

    id: str
    node_uuid: str
    accelerator_id: str
    vendor: str
    model: str
    accelerator_backend: str
    architecture: str
    generation: str
    sdk_family: str
    sdk_version: str
    compute_capability: str
    total_memory_bytes: int
    mig_enabled: bool
    mig_parent_id: str | None
    mig_profile: str | None
    state: str
    version: int

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "GpuDeviceRecord":
        """从 SDK 记录 DTO 构造设备快照；缺少并发版本时拒绝。"""
        if record.version is None:
            raise ValueError("GPU 设备缺少并发版本")
        fields = record.fields
        optional_parent = fields.get("mig_parent_id")
        optional_profile = fields.get("mig_profile")
        return cls(
            id=str(record.key.id),
            node_uuid=str(fields["node_uuid"]),
            accelerator_id=str(fields["accelerator_id"]),
            vendor=str(fields["vendor"]),
            model=str(fields["model"]),
            accelerator_backend=str(fields.get("accelerator_backend") or ""),
            architecture=str(fields.get("architecture") or ""),
            generation=str(fields.get("generation") or ""),
            sdk_family=str(fields.get("sdk_family") or ""),
            sdk_version=str(fields.get("sdk_version") or ""),
            compute_capability=str(fields.get("compute_capability") or ""),
            total_memory_bytes=int(fields["total_memory_bytes"]),
            mig_enabled=bool(fields.get("mig_enabled")),
            mig_parent_id=str(optional_parent) if optional_parent not in (None, "") else None,
            mig_profile=str(optional_profile) if optional_profile not in (None, "") else None,
            state=str(fields["state"]),
            version=int(record.version),
        )


def _strict_management_device_record(
    record: object,
    *,
    expected_created: bool,
    error_message: str,
) -> GpuDeviceRecord:
    """在管理面使用前验证 GPU 设备原始 DTO 的精确类型。"""

    if type(record) is not RecordDTO:
        raise ValueError(error_message)
    try:
        fields = record.fields
        string_fields = (
            "node_uuid", "accelerator_id", "vendor", "model", "accelerator_backend",
            "architecture", "generation", "sdk_family", "sdk_version", "compute_capability",
            "state",
        )
        if type(record.key.id) is not str or not record.key.id:
            raise ValueError(error_message)
        if type(record.version) is not int or record.version < 0:
            raise ValueError(error_message)
        if type(record.created) is not bool or record.created is not expected_created:
            raise ValueError(error_message)
        if any(type(fields[field_name]) is not str for field_name in string_fields):
            raise ValueError(error_message)
        if fields["idempotency_key"] is not None and type(fields["idempotency_key"]) is not str:
            raise ValueError(error_message)
        if type(fields["total_memory_bytes"]) is not int or fields["total_memory_bytes"] < 0:
            raise ValueError(error_message)
        if type(fields["mig_enabled"]) is not bool:
            raise ValueError(error_message)
        if fields["mig_parent_id"] is not None and type(fields["mig_parent_id"]) is not str:
            raise ValueError(error_message)
        if fields["mig_profile"] is not None and type(fields["mig_profile"]) is not str:
            raise ValueError(error_message)
        if type(fields["version"]) is not int or fields["version"] != record.version:
            raise ValueError(error_message)
        if fields["state"] not in {"online", "offline", "drain"}:
            raise ValueError(error_message)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(error_message) from exc
    return GpuDeviceRecord.from_dto(record)


_GPU_INVENTORY_BUSINESS_FIELDS = frozenset({
    "node_uuid",
    "accelerator_id",
    "vendor",
    "model",
    "accelerator_backend",
    "architecture",
    "generation",
    "sdk_family",
    "sdk_version",
    "compute_capability",
    "total_memory_bytes",
    "mig_enabled",
    "mig_parent_id",
    "mig_profile",
    "state",
})
_GPU_INVENTORY_TECHNICAL_FIELDS = frozenset({"version", "idempotency_key"})
_GPU_INVENTORY_TIMESTAMP_FIELDS = frozenset({"created_at", "updated_at"})
_GPU_INVENTORY_MAX_ITEMS = 5_000
_GPU_INVENTORY_OFFLINE_LIMIT = 500


def _strict_inventory_text(
    value: object,
    *,
    field_name: str,
    max_characters: int,
    max_utf8_bytes: int,
    allow_empty: bool,
    identity: bool = False,
) -> str:
    """验证 inventory 文本，不做 trim、字符串化或替换。"""

    if type(value) is not str or value != value.strip():
        raise ValueError(f"{field_name} 无效")
    if not allow_empty and not value:
        raise ValueError(f"{field_name} 无效")
    if len(value) > max_characters:
        raise ValueError(f"{field_name} 长度无效")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} 必须是有效 UTF-8") from exc
    if len(encoded) > max_utf8_bytes:
        raise ValueError(f"{field_name} UTF-8 长度无效")
    for character in value:
        codepoint = ord(character)
        if (
            codepoint < 32
            or 127 <= codepoint <= 159
            or unicode_category(character) in {"Cc", "Cf", "Cs"}
        ):
            raise ValueError(f"{field_name} 包含控制字符")
        if identity and character.isspace():
            raise ValueError(f"{field_name} 包含空白字符")
    return value


def _strict_inventory_identity(
    value: object,
    *,
    field_name: str,
    max_characters: int,
) -> str:
    """校验盘点身份文本：非空、不含空白字符，UTF-8 字节上限按字符数推算。"""
    return _strict_inventory_text(
        value,
        field_name=field_name,
        max_characters=max_characters,
        max_utf8_bytes=max_characters * 4,
        allow_empty=False,
        identity=True,
    )


def _strict_inventory_optional_text(
    value: object,
    *,
    field_name: str,
    max_characters: int,
) -> str:
    """校验盘点可选文本：允许空串，其余规则与身份文本一致但不禁空白。"""
    return _strict_inventory_text(
        value,
        field_name=field_name,
        max_characters=max_characters,
        max_utf8_bytes=max_characters * 4,
        allow_empty=True,
    )


def _strict_gpu_record_id(value: object, *, field_name: str) -> str:
    """校验 GPU 记录主键是规范小写 UUID 文本。"""
    text = _strict_inventory_identity(
        value,
        field_name=field_name,
        max_characters=36,
    )
    try:
        parsed = UUID(text)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须是 UUID") from exc
    if str(parsed) != text.lower():
        raise ValueError(f"{field_name} UUID 格式无效")
    return text


def _gpu_device_idempotency_key(node_uuid: str, accelerator_id: str) -> str:
    """为完整自然键生成固定长度且不截断的稳定幂等键。"""

    encoded = (
        f"{len(node_uuid)}:{node_uuid}:{len(accelerator_id)}:{accelerator_id}"
    ).encode("utf-8")
    return f"gpu-device:v3:{sha256(encoded).hexdigest()}"


def _strict_inventory_datetime(value: object, *, field_name: str) -> datetime:
    """解析真实 host 的 ISO datetime，同时拒绝无 offset 的旧值。"""

    if type(value) is datetime:
        source = value
    elif type(value) is str and value == value.strip() and 1 <= len(value) <= 64:
        normalized = f"{value[:-1]}+00:00" if value.endswith("Z") else value
        try:
            source = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise ValueError(f"{field_name} 无效") from exc
    else:
        raise ValueError(f"{field_name} 无效")
    if source.tzinfo is None or source.utcoffset() is None:
        raise ValueError(f"{field_name} 必须带时区")
    parsed = parse_datetime_value(value)
    if (
        type(parsed) is not datetime
        or parsed.tzinfo is None
        or parsed.utcoffset() is None
    ):
        raise ValueError(f"{field_name} 无效")
    return parsed


@dataclass(frozen=True)
class GpuInventoryItem:
    """一次节点盘点中的单个 GPU 或 MIG slice，尚未绑定持久化主键。"""

    node_uuid: str
    accelerator_id: str
    vendor: str
    model: str
    total_memory_bytes: int
    mig_enabled: bool
    accelerator_backend: str
    architecture: str
    generation: str
    sdk_family: str
    sdk_version: str
    compute_capability: str
    mig_parent_accelerator_id: str = ""
    mig_profile: str = ""

    def __post_init__(self) -> None:
        """逐项严格校验盘点字段，并校验 MIG 父子关系与显存的自洽性。"""
        _strict_inventory_identity(
            self.node_uuid,
            field_name="node_uuid",
            max_characters=64,
        )
        accelerator_id = _strict_inventory_identity(
            self.accelerator_id,
            field_name="accelerator_id",
            max_characters=128,
        )
        parent_accelerator_id = _strict_inventory_optional_text(
            self.mig_parent_accelerator_id,
            field_name="mig_parent_accelerator_id",
            max_characters=128,
        )
        if parent_accelerator_id:
            _strict_inventory_identity(
                parent_accelerator_id,
                field_name="mig_parent_accelerator_id",
                max_characters=128,
            )
        mig_profile = _strict_inventory_optional_text(
            self.mig_profile,
            field_name="mig_profile",
            max_characters=32,
        )
        if parent_accelerator_id == accelerator_id:
            raise ValueError("MIG 子设备不能引用自身")
        if parent_accelerator_id and not mig_profile:
            raise ValueError("MIG 子设备必须声明 profile")
        if not parent_accelerator_id and mig_profile:
            raise ValueError("非 MIG 子设备不得声明 profile")
        if type(self.total_memory_bytes) is not int or self.total_memory_bytes < 0:
            raise ValueError("GPU 显存不能为负数")
        if self.total_memory_bytes > 2**63 - 1:
            raise ValueError("GPU 显存超过 bigint 上限")
        if type(self.mig_enabled) is not bool:
            raise TypeError("mig_enabled 必须是 bool")
        _strict_inventory_text(
            self.vendor,
            field_name="vendor",
            max_characters=32,
            max_utf8_bytes=128,
            allow_empty=False,
        )
        _strict_inventory_text(
            self.model,
            field_name="model",
            max_characters=128,
            max_utf8_bytes=512,
            allow_empty=False,
        )
        for field_name, value, max_characters in (
            ("accelerator_backend", self.accelerator_backend, 32),
            ("architecture", self.architecture, 64),
            ("generation", self.generation, 64),
            ("sdk_family", self.sdk_family, 32),
            ("sdk_version", self.sdk_version, 32),
            ("compute_capability", self.compute_capability, 32),
        ):
            _strict_inventory_optional_text(
                value,
                field_name=field_name,
                max_characters=max_characters,
            )


def _strict_inventory_device_record(
    record: object,
    *,
    expected_created: bool,
    error_message: str,
) -> GpuDeviceRecord:
    """在 inventory 路径归一化前验证原始 GpuDevice DTO。"""

    if type(record) is not RecordDTO:
        raise ValueError(error_message)
    try:
        fields = record.fields
        field_names = frozenset(fields)
        required = _GPU_INVENTORY_BUSINESS_FIELDS | _GPU_INVENTORY_TECHNICAL_FIELDS
        if field_names != required | _GPU_INVENTORY_TIMESTAMP_FIELDS:
            raise ValueError(error_message)
        if type(record.key) is not RecordKey or record.relations:
            raise ValueError(error_message)
        _strict_gpu_record_id(record.key.id, field_name="GpuDevice.id")
        if type(record.version) is not int or record.version < 1:
            raise ValueError(error_message)
        if type(record.created) is not bool or record.created is not expected_created:
            raise ValueError(error_message)
        _strict_inventory_identity(
            fields["node_uuid"],
            field_name="GpuDevice.node_uuid",
            max_characters=64,
        )
        _strict_inventory_identity(
            fields["accelerator_id"],
            field_name="GpuDevice.accelerator_id",
            max_characters=128,
        )
        _strict_inventory_text(
            fields["vendor"],
            field_name="GpuDevice.vendor",
            max_characters=32,
            max_utf8_bytes=128,
            allow_empty=False,
        )
        _strict_inventory_text(
            fields["model"],
            field_name="GpuDevice.model",
            max_characters=128,
            max_utf8_bytes=512,
            allow_empty=False,
        )
        for field_name, max_characters in (
            ("accelerator_backend", 32),
            ("architecture", 64),
            ("generation", 64),
            ("sdk_family", 32),
            ("sdk_version", 32),
            ("compute_capability", 32),
        ):
            _strict_inventory_optional_text(
                fields[field_name],
                field_name=f"GpuDevice.{field_name}",
                max_characters=max_characters,
            )
        if (
            type(fields["total_memory_bytes"]) is not int
            or not 0 <= fields["total_memory_bytes"] <= 2**63 - 1
            or type(fields["mig_enabled"]) is not bool
        ):
            raise ValueError(error_message)
        parent_id = fields["mig_parent_id"]
        if parent_id is not None:
            _strict_gpu_record_id(parent_id, field_name="GpuDevice.mig_parent_id")
        profile = fields["mig_profile"]
        if profile is not None:
            _strict_inventory_text(
                profile,
                field_name="GpuDevice.mig_profile",
                max_characters=32,
                max_utf8_bytes=128,
                allow_empty=False,
            )
        if (
            type(fields["state"]) is not str
            or fields["state"] not in {"online", "offline", "drain"}
        ):
            raise ValueError(error_message)
        if type(fields["version"]) is not int or fields["version"] != record.version:
            raise ValueError(error_message)
        idempotency_key = fields["idempotency_key"]
        if idempotency_key is not None:
            _strict_inventory_text(
                idempotency_key,
                field_name="GpuDevice.idempotency_key",
                max_characters=160,
                max_utf8_bytes=640,
                allow_empty=False,
            )
        created_at = _strict_inventory_datetime(
            fields["created_at"],
            field_name="GpuDevice.created_at",
        )
        updated_at = _strict_inventory_datetime(
            fields["updated_at"],
            field_name="GpuDevice.updated_at",
        )
        if updated_at < created_at:
            raise ValueError(error_message)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(error_message) from exc
    return GpuDeviceRecord.from_dto(record)


def _inventory_record_values(record: GpuDeviceRecord) -> dict[str, object]:
    """把设备快照投影为库存写入用的业务字段字典（不含版本与幂等键）。"""
    return {
        "node_uuid": record.node_uuid,
        "accelerator_id": record.accelerator_id,
        "vendor": record.vendor,
        "model": record.model,
        "accelerator_backend": record.accelerator_backend,
        "architecture": record.architecture,
        "generation": record.generation,
        "sdk_family": record.sdk_family,
        "sdk_version": record.sdk_version,
        "compute_capability": record.compute_capability,
        "total_memory_bytes": record.total_memory_bytes,
        "mig_enabled": record.mig_enabled,
        "mig_parent_id": record.mig_parent_id,
        "mig_profile": record.mig_profile,
        "state": record.state,
    }


@dataclass(frozen=True)
class GpuInventorySyncResult:
    """提交后的节点库存快照；所有数据修改都已在同一 SDK 事务内完成。"""

    devices: tuple[GpuDeviceRecord, ...]
    created: int
    updated: int
    offlined: int


@dataclass(frozen=True)
class ObservedGpuInventoryMergeResult:
    """部分观测仅合并匹配且可信的既有设备，不决定设备下线。"""

    matched: int
    updated: int
    deferred: int


@dataclass(frozen=True)
class JobAllocationGuardRecord:
    """按任务维度的分配协调行；本行不承载队列或分配载荷。"""

    id: str
    job_id: str
    version: int
    idempotency_key: str
    created_at: datetime
    updated_at: datetime
    created: bool

    @classmethod
    def from_dto(cls, record: object) -> "JobAllocationGuardRecord":
        """严格校验协调行 DTO 的字段集合、版本一致性与时间顺序后构造记录。"""
        error_message = "JobAllocationGuard 记录无效"
        if type(record) is not RecordDTO:
            raise ValueError(error_message)
        try:
            fields = record.fields
            if set(fields) != {
                "job_id",
                "version",
                "idempotency_key",
                "created_at",
                "updated_at",
            }:
                raise ValueError("fields 无效")
            guard_id = _strict_terminal_identity(record.key.id, field_name="guard_id")
            job_id = _strict_terminal_identity(fields["job_id"], field_name="job_id")
            version = _strict_terminal_int(
                record.version,
                field_name="version",
                minimum=1,
                maximum=_QUEUE_AGING_VERSION_MAX,
            )
            field_version = _strict_terminal_int(
                fields["version"],
                field_name="fields.version",
                minimum=1,
                maximum=_QUEUE_AGING_VERSION_MAX,
            )
            idempotency_key = fields["idempotency_key"]
            if (
                field_version != version
                or type(idempotency_key) is not str
                or idempotency_key != f"job-allocation-guard:{job_id}"
            ):
                raise ValueError("guard 并发字段无效")
            created_at = _strict_terminal_datetime(
                fields["created_at"],
                field_name="created_at",
            )
            updated_at = _strict_terminal_datetime(
                fields["updated_at"],
                field_name="updated_at",
            )
            if updated_at < created_at:
                raise ValueError("guard 时间顺序无效")
            if type(record.created) is not bool:
                raise ValueError("created 无效")
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(error_message) from exc
        return cls(
            id=guard_id,
            job_id=job_id,
            version=version,
            idempotency_key=idempotency_key,
            created_at=created_at,
            updated_at=updated_at,
            created=record.created,
        )


@dataclass(frozen=True)
class QueueEntryRecord:
    """调度器队列投影的不可变记录。"""

    id: str
    job_id: str
    priority: int
    submitted_at: datetime
    state_changed_at: datetime | None
    state: str
    attempts: int
    last_error: str
    gang_id: str | None
    version: int
    created: bool

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "QueueEntryRecord":
        """从 DTO 构造队列条目记录；缺少并发版本或提交时间时拒绝。"""
        if record.version is None:
            raise ValueError("队列条目缺少并发版本")
        fields = record.fields
        gang_id = fields.get("gang_id")
        submitted_at = parse_datetime_value(fields.get("submitted_at"))
        if submitted_at is None:
            raise ValueError("队列条目缺少有效提交时间")
        return cls(
            id=str(record.key.id),
            job_id=str(fields["job_id"]),
            priority=int(fields["priority"]),
            submitted_at=submitted_at,
            state_changed_at=parse_datetime_value(fields.get("state_changed_at")),
            state=str(fields["state"]),
            attempts=int(fields["attempts"]),
            last_error=str(fields.get("last_error") or ""),
            gang_id=str(gang_id) if gang_id not in (None, "") else None,
            version=int(record.version),
            created=record.created,
        )


_QUEUE_AGING_STATES = frozenset({"waiting", "allocating", "ready", "dispatched", "done"})
_QUEUE_AGING_PRIORITY_MIN = -(2**31)
_QUEUE_AGING_PRIORITY_MAX = 2**31 - 1
_QUEUE_AGING_VERSION_MAX = 2**63 - 1


def _strict_queue_aging_text(value: object, *, field_name: str) -> str:
    """校验老化路径文本：非空、无首尾空白、不含空白与控制符且长度不超过 128。"""
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > 128
        or any(character.isspace() for character in value)
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ValueError(f"{field_name} 无效")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} 必须是有效 UTF-8 文本") from exc
    return value


def _strict_queue_aging_int(
    value: object,
    *,
    field_name: str,
    minimum: int,
    maximum: int,
) -> int:
    """校验老化路径整数：拒绝布尔，且必须落在给定闭区间内。"""
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not minimum <= value <= maximum
    ):
        raise ValueError(f"{field_name} 无效")
    return value


def _strict_queue_aging_datetime(value: object, *, field_name: str) -> datetime:
    """解析老化路径时间：接受 datetime 或 ISO 文本，且必须带时区偏移。"""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        if (
            not value
            or value != value.strip()
            or any(ord(character) < 32 or ord(character) == 127 for character in value)
        ):
            raise ValueError(f"{field_name} 无效")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError(f"{field_name} 必须是有效 UTF-8 文本") from exc
        normalized = f"{value[:-1]}+00:00" if value.endswith("Z") else value
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise ValueError(f"{field_name} 无效") from exc
    else:
        raise ValueError(f"{field_name} 无效")
    if parsed is None or parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field_name} 必须是带时区的 datetime")
    return parsed


_TERMINAL_LAST_ERROR_MAX_CHARACTERS = 1_000
_TERMINAL_LAST_ERROR_MAX_BYTES = 3_000


def _strict_terminal_identity(value: object, *, field_name: str) -> str:
    """校验终态路径身份文本：非空、无空白与控制符、长度不超过 128 且可编码 UTF-8。"""
    if (
        type(value) is not str
        or not value
        or value != value.strip()
        or len(value) > 128
        or any(
            character.isspace()
            or ord(character) < 32
            or ord(character) == 127
            for character in value
        )
    ):
        raise ValueError(f"{field_name} 无效")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} 必须是有效 UTF-8 文本") from exc
    return value


def _strict_terminal_int(
    value: object,
    *,
    field_name: str,
    minimum: int,
    maximum: int,
) -> int:
    """校验终态路径整数：必须是 int 类型（不含布尔）且落在闭区间内。"""
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{field_name} 无效")
    return value


def _strict_terminal_last_error(value: object, *, field_name: str = "last_error") -> str:
    """校验终态错误文本：无控制符，字符数与 UTF-8 字节数分别受上限约束。"""
    if (
        type(value) is not str
        or len(value) > _TERMINAL_LAST_ERROR_MAX_CHARACTERS
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ValueError(f"{field_name} 无效")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} 必须是有效 UTF-8 文本") from exc
    if len(encoded) > _TERMINAL_LAST_ERROR_MAX_BYTES:
        raise ValueError(f"{field_name} 超过 UTF-8 字节上限")
    return value


def _strict_caller_last_error(value: object, *, field_name: str = "last_error") -> str:
    """校验调用方提交的错误文本，并禁止其伪造内部取消 marker 前缀。"""
    text = _strict_terminal_last_error(value, field_name=field_name)
    if text.startswith(CANCEL_INTENT_MARKER_PREFIX):
        raise ValueError(f"{field_name} 使用了保留取消 marker")
    return text


def _strict_terminal_datetime(value: object, *, field_name: str) -> datetime:
    """解析终态路径时间：接受 datetime 或 ISO 文本，且必须带时区偏移。"""
    if type(value) is datetime:
        parsed = value
    elif type(value) is str:
        if (
            not value
            or value != value.strip()
            or any(ord(character) < 32 or ord(character) == 127 for character in value)
        ):
            raise ValueError(f"{field_name} 无效")
        try:
            value.encode("utf-8")
            normalized = f"{value[:-1]}+00:00" if value.endswith("Z") else value
            parsed = datetime.fromisoformat(normalized)
        except (UnicodeEncodeError, ValueError) as exc:
            raise ValueError(f"{field_name} 无效") from exc
    else:
        raise ValueError(f"{field_name} 无效")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field_name} 必须是带时区的 datetime")
    return parsed


def _strict_terminal_queue_record(
    record: object,
    *,
    error_message: str,
) -> QueueEntryRecord:
    """在任何宽松归一化前解码事务内 QueueEntry 原始 DTO。"""

    if type(record) is not RecordDTO:
        raise ValueError(error_message)
    try:
        fields = record.fields
        entry_id = _strict_terminal_identity(record.key.id, field_name="entry_id")
        job_id = _strict_terminal_identity(fields["job_id"], field_name="job_id")
        priority = _strict_terminal_int(
            fields["priority"],
            field_name="priority",
            minimum=_QUEUE_AGING_PRIORITY_MIN,
            maximum=_QUEUE_AGING_PRIORITY_MAX,
        )
        submitted_at = _strict_terminal_datetime(
            fields["submitted_at"],
            field_name="submitted_at",
        )
        state = fields["state"]
        if type(state) is not str or state not in _QUEUE_AGING_STATES:
            raise ValueError("state 无效")
        attempts = _strict_terminal_int(
            fields["attempts"],
            field_name="attempts",
            minimum=0,
            maximum=_QUEUE_AGING_PRIORITY_MAX,
        )
        last_error = _strict_terminal_last_error(fields["last_error"])
        raw_state_changed_at = fields["state_changed_at"]
        state_changed_at = (
            None
            if raw_state_changed_at is None
            else _strict_terminal_datetime(
                raw_state_changed_at,
                field_name="state_changed_at",
            )
        )
        raw_gang_id = fields["gang_id"]
        gang_id = (
            None
            if raw_gang_id is None
            else _strict_terminal_identity(raw_gang_id, field_name="gang_id")
        )
        version = _strict_terminal_int(
            record.version,
            field_name="version",
            minimum=1,
            maximum=_QUEUE_AGING_VERSION_MAX,
        )
        if record.created is not False:
            raise ValueError("created 无效")
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(error_message) from exc
    return QueueEntryRecord(
        id=entry_id,
        job_id=job_id,
        priority=priority,
        submitted_at=submitted_at,
        state_changed_at=state_changed_at,
        state=state,
        attempts=attempts,
        last_error=last_error,
        gang_id=gang_id,
        version=version,
        created=record.created,
    )


@dataclass(frozen=True)
class SingleEntryDispatchCandidate:
    """单条非 gang 调度准备所需的严格队列投影。"""

    id: str
    job_id: str
    priority: int
    submitted_at: datetime
    state: str
    attempts: int
    last_error: str
    state_changed_at: datetime | None
    version: int

    def __post_init__(self) -> None:
        """逐字段严格校验候选投影；state 只允许 waiting 或 allocating。"""
        _strict_terminal_identity(self.id, field_name="候选 entry_id")
        _strict_terminal_identity(self.job_id, field_name="候选 job_id")
        _strict_terminal_int(
            self.priority,
            field_name="候选 priority",
            minimum=_QUEUE_AGING_PRIORITY_MIN,
            maximum=_QUEUE_AGING_PRIORITY_MAX,
        )
        _strict_terminal_datetime(self.submitted_at, field_name="候选 submitted_at")
        if type(self.state) is not str or self.state not in {"waiting", "allocating"}:
            raise ValueError("候选 state 无效")
        _strict_terminal_int(
            self.attempts,
            field_name="候选 attempts",
            minimum=0,
            maximum=_QUEUE_AGING_PRIORITY_MAX,
        )
        _strict_terminal_last_error(self.last_error, field_name="候选 last_error")
        if self.state_changed_at is not None:
            _strict_terminal_datetime(
                self.state_changed_at,
                field_name="候选 state_changed_at",
            )
        _strict_terminal_int(
            self.version,
            field_name="候选 version",
            minimum=1,
            maximum=_QUEUE_AGING_VERSION_MAX,
        )


_DISPATCH_CANDIDATE_FIELDS = frozenset({
    "job_id",
    "priority",
    "submitted_at",
    "state",
    "attempts",
    "last_error",
    "state_changed_at",
    "gang_id",
    "version",
    "idempotency_key",
})


def _strict_single_entry_queue_record(
    record: object,
    *,
    allowed_states: frozenset[str],
    error_message: str,
) -> QueueEntryRecord:
    """在调度候选路径严格解码队列 DTO：字段集合、版本一致性、状态与 gang 归属都必须合规。"""
    if type(record) is not RecordDTO:
        raise ValueError(error_message)
    try:
        if (
            type(record.key) is not RecordKey
            or type(record.fields) is not MappingProxyType
            or type(record.relations) is not MappingProxyType
            or record.relations
            or set(record.fields) != _DISPATCH_CANDIDATE_FIELDS
        ):
            raise ValueError(error_message)
        fields = record.fields
        entry = _strict_terminal_queue_record(record, error_message=error_message)
        if (
            type(fields["version"]) is not int
            or fields["version"] != record.version
            or entry.state not in allowed_states
            or entry.gang_id is not None
        ):
            raise ValueError(error_message)
        idempotency_key = fields["idempotency_key"]
        if idempotency_key is not None:
            if (
                type(idempotency_key) is not str
                or not idempotency_key
                or idempotency_key != idempotency_key.strip()
                or len(idempotency_key) > 160
                or any(
                    character.isspace()
                    or ord(character) < 32
                    or ord(character) == 127
                    for character in idempotency_key
                )
            ):
                raise ValueError(error_message)
            idempotency_key.encode("utf-8")
    except (KeyError, TypeError, UnicodeEncodeError, ValueError) as exc:
        raise ValueError(error_message) from exc
    return entry


def _strict_single_entry_dispatch_candidate(
    record: object,
    *,
    allowed_states: frozenset[str] = frozenset({"waiting", "allocating"}),
) -> SingleEntryDispatchCandidate:
    """把严格队列记录收敛为单条非 gang 调度候选投影。"""
    entry = _strict_single_entry_queue_record(
        record,
        allowed_states=allowed_states,
        error_message="调度候选记录无效",
    )
    return SingleEntryDispatchCandidate(
        id=entry.id,
        job_id=entry.job_id,
        priority=entry.priority,
        submitted_at=entry.submitted_at,
        state=entry.state,
        attempts=entry.attempts,
        last_error=entry.last_error,
        state_changed_at=entry.state_changed_at,
        version=entry.version,
    )


def _validate_terminal_queue_entry(entry: object, *, error_message: str) -> QueueEntryRecord:
    """复核内存中的队列记录是否仍满足终态路径的严格字段约束。"""
    if type(entry) is not QueueEntryRecord:
        raise ValueError(error_message)
    try:
        _strict_terminal_identity(entry.id, field_name="entry.id")
        _strict_terminal_identity(entry.job_id, field_name="entry.job_id")
        _strict_terminal_int(
            entry.priority,
            field_name="entry.priority",
            minimum=_QUEUE_AGING_PRIORITY_MIN,
            maximum=_QUEUE_AGING_PRIORITY_MAX,
        )
        _strict_terminal_datetime(entry.submitted_at, field_name="entry.submitted_at")
        if type(entry.state) is not str or entry.state not in _QUEUE_AGING_STATES:
            raise ValueError("entry.state 无效")
        _strict_terminal_int(
            entry.attempts,
            field_name="entry.attempts",
            minimum=0,
            maximum=_QUEUE_AGING_PRIORITY_MAX,
        )
        _strict_terminal_last_error(entry.last_error, field_name="entry.last_error")
        if entry.state_changed_at is not None:
            _strict_terminal_datetime(
                entry.state_changed_at,
                field_name="entry.state_changed_at",
            )
        if entry.gang_id is not None:
            _strict_terminal_identity(entry.gang_id, field_name="entry.gang_id")
        _strict_terminal_int(
            entry.version,
            field_name="entry.version",
            minimum=1,
            maximum=_QUEUE_AGING_VERSION_MAX,
        )
        if entry.created is not False:
            raise ValueError("entry.created 无效")
    except (TypeError, ValueError) as exc:
        raise ValueError(error_message) from exc
    return entry


def _strict_terminal_queue_update(
    record: object,
    *,
    current: QueueEntryRecord,
    expected_state: str,
    expected_last_error: str,
    expected_state_changed_at: datetime | None,
    error_message: str,
) -> QueueEntryRecord:
    """校验更新后的记录确实是当前记录的一次合法推进（版本 +1 且非新建）。"""
    updated = _strict_terminal_queue_record(record, error_message=error_message)
    if (
        updated.id != current.id
        or updated.job_id != current.job_id
        or updated.priority != current.priority
        or updated.submitted_at != current.submitted_at
        or updated.state != expected_state
        or updated.attempts != current.attempts
        or updated.last_error != expected_last_error
        or updated.state_changed_at != expected_state_changed_at
        or updated.gang_id != current.gang_id
        or updated.version != current.version + 1
        or updated.created
    ):
        raise ValueError(error_message)
    return updated


@dataclass(frozen=True)
class QueueEntryAgingCandidate:
    """优先级老化查询返回的严格、不可变 waiting 投影。"""

    id: str
    job_id: str
    priority: int
    submitted_at: datetime
    state: str
    version: int

    def __post_init__(self) -> None:
        """校验候选投影字段；state 必须恒为 waiting。"""
        _strict_queue_aging_text(self.id, field_name="entry_id")
        _strict_queue_aging_text(self.job_id, field_name="job_id")
        _strict_queue_aging_int(
            self.priority,
            field_name="priority",
            minimum=_QUEUE_AGING_PRIORITY_MIN,
            maximum=_QUEUE_AGING_PRIORITY_MAX,
        )
        if (
            not isinstance(self.submitted_at, datetime)
            or self.submitted_at.tzinfo is None
            or self.submitted_at.utcoffset() is None
        ):
            raise ValueError("submitted_at 必须是带时区的 datetime")
        if not isinstance(self.state, str) or self.state != "waiting":
            raise ValueError("候选 state 必须是 waiting")
        _strict_queue_aging_int(
            self.version,
            field_name="version",
            minimum=1,
            maximum=_QUEUE_AGING_VERSION_MAX,
        )

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "QueueEntryAgingCandidate":
        """从 RecordDTO 严格构造老化候选投影。"""
        if not isinstance(record, RecordDTO):
            raise TypeError("优先级老化候选必须来自 RecordDTO")
        fields = record.fields
        return cls(
            id=_strict_queue_aging_text(record.key.id, field_name="entry_id"),
            job_id=_strict_queue_aging_text(fields["job_id"], field_name="job_id"),
            priority=_strict_queue_aging_int(
                fields["priority"],
                field_name="priority",
                minimum=_QUEUE_AGING_PRIORITY_MIN,
                maximum=_QUEUE_AGING_PRIORITY_MAX,
            ),
            submitted_at=_strict_queue_aging_datetime(
                fields["submitted_at"],
                field_name="submitted_at",
            ),
            state=fields["state"],
            version=_strict_queue_aging_int(
                record.version,
                field_name="version",
                minimum=1,
                maximum=_QUEUE_AGING_VERSION_MAX,
            ),
        )


@dataclass(frozen=True)
class QueueEntryAgingCurrent:
    """事务内重新读取的严格、不可变队列投影。"""

    id: str
    job_id: str
    priority: int
    submitted_at: datetime
    state: str
    version: int

    def __post_init__(self) -> None:
        """校验事务内当前投影字段；state 必须落在合法队列状态集合内。"""
        _strict_queue_aging_text(self.id, field_name="entry_id")
        _strict_queue_aging_text(self.job_id, field_name="job_id")
        _strict_queue_aging_int(
            self.priority,
            field_name="priority",
            minimum=_QUEUE_AGING_PRIORITY_MIN,
            maximum=_QUEUE_AGING_PRIORITY_MAX,
        )
        if (
            not isinstance(self.submitted_at, datetime)
            or self.submitted_at.tzinfo is None
            or self.submitted_at.utcoffset() is None
        ):
            raise ValueError("submitted_at 必须是带时区的 datetime")
        if not isinstance(self.state, str) or self.state not in _QUEUE_AGING_STATES:
            raise ValueError("当前队列 state 无效")
        _strict_queue_aging_int(
            self.version,
            field_name="version",
            minimum=1,
            maximum=_QUEUE_AGING_VERSION_MAX,
        )

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "QueueEntryAgingCurrent":
        """从 RecordDTO 严格构造事务内当前队列投影。"""
        if not isinstance(record, RecordDTO):
            raise TypeError("事务内队列记录必须来自 RecordDTO")
        fields = record.fields
        return cls(
            id=_strict_queue_aging_text(record.key.id, field_name="entry_id"),
            job_id=_strict_queue_aging_text(fields["job_id"], field_name="job_id"),
            priority=_strict_queue_aging_int(
                fields["priority"],
                field_name="priority",
                minimum=_QUEUE_AGING_PRIORITY_MIN,
                maximum=_QUEUE_AGING_PRIORITY_MAX,
            ),
            submitted_at=_strict_queue_aging_datetime(
                fields["submitted_at"],
                field_name="submitted_at",
            ),
            state=fields["state"],
            version=_strict_queue_aging_int(
                record.version,
                field_name="version",
                minimum=1,
                maximum=_QUEUE_AGING_VERSION_MAX,
            ),
        )


@dataclass(frozen=True)
class QueueEntryAgingBatch:
    """单页严格候选与被拒绝的畸形记录计数。"""

    candidates: tuple[QueueEntryAgingCandidate, ...]
    malformed_count: int

    def __post_init__(self) -> None:
        """校验候选元组类型、身份唯一性与单页总量上限。"""
        if not isinstance(self.candidates, tuple) or any(
            not isinstance(candidate, QueueEntryAgingCandidate)
            for candidate in self.candidates
        ):
            raise ValueError("优先级老化 candidates 无效")
        if (
            len({candidate.id for candidate in self.candidates}) != len(self.candidates)
            or len({candidate.job_id for candidate in self.candidates}) != len(self.candidates)
        ):
            raise ValueError("优先级老化候选身份重复")
        _strict_queue_aging_int(
            self.malformed_count,
            field_name="malformed_count",
            minimum=0,
            maximum=500,
        )
        if len(self.candidates) + self.malformed_count > 500:
            raise ValueError("优先级老化批次超过单页上限")


@dataclass(frozen=True)
class QueueEntryAgingResult:
    """一次等待队列老化尝试的已提交结果。"""

    entry_id: str
    job_id: str
    status: str
    priority: int

    def __post_init__(self) -> None:
        """校验老化结果状态字面量与优先级区间。"""
        _strict_queue_aging_text(self.entry_id, field_name="entry_id")
        _strict_queue_aging_text(self.job_id, field_name="job_id")
        if not isinstance(self.status, str) or self.status not in {"aged", "skipped", "capped"}:
            raise ValueError("队列老化结果状态无效")
        _strict_queue_aging_int(
            self.priority,
            field_name="队列老化结果 priority",
            minimum=_QUEUE_AGING_PRIORITY_MIN,
            maximum=_QUEUE_AGING_PRIORITY_MAX,
        )


_QUEUE_ORPHAN_CANDIDATE_STATES = frozenset({"waiting", "allocating", "dispatched"})


@dataclass(frozen=True)
class QueueOrphanCandidate:
    """QueueEntry orphan 扫描的一行一任务严格候选。"""

    entry_id: str
    job_id: str
    state: str
    version: int

    def __post_init__(self) -> None:
        """校验 orphan 候选的身份、状态与版本字段。"""
        _strict_terminal_identity(self.entry_id, field_name="entry_id")
        _strict_terminal_identity(self.job_id, field_name="job_id")
        if type(self.state) is not str or self.state not in _QUEUE_ORPHAN_CANDIDATE_STATES:
            raise ValueError("queue orphan candidate state 无效")
        _strict_terminal_int(
            self.version,
            field_name="version",
            minimum=1,
            maximum=_QUEUE_AGING_VERSION_MAX,
        )

    @classmethod
    def from_dto(cls, record: object) -> "QueueOrphanCandidate":
        """从严格队列记录中提取 orphan 扫描所需的最小投影。"""
        current = _strict_terminal_queue_record(
            record,
            error_message="queue orphan 候选记录无效",
        )
        return cls(
            entry_id=current.id,
            job_id=current.job_id,
            state=current.state,
            version=current.version,
        )


@dataclass(frozen=True)
class QueueOrphanRecoveryResult:
    """QueueEntry orphan 恢复提交后的严格本地事实。"""

    entry_id: str
    job_id: str
    previous_state: str
    final_state: str
    released_allocations: int
    status: str

    def __post_init__(self) -> None:
        """校验恢复结果的前后状态与释放分配数；recovered 必须落到 done。"""
        error_message = "queue orphan 恢复结果无效"
        try:
            _strict_terminal_identity(self.entry_id, field_name="entry_id")
            _strict_terminal_identity(self.job_id, field_name="job_id")
            if (
                type(self.previous_state) is not str
                or self.previous_state not in _QUEUE_AGING_STATES
                or type(self.final_state) is not str
                or self.final_state not in _QUEUE_AGING_STATES
                or type(self.status) is not str
                or self.status not in {"recovered", "skipped"}
            ):
                raise ValueError(error_message)
            _strict_terminal_int(
                self.released_allocations,
                field_name="released_allocations",
                minimum=0,
                maximum=5_000,
            )
            if self.status == "recovered":
                if (
                    self.previous_state not in _QUEUE_ORPHAN_CANDIDATE_STATES
                    or self.final_state != "done"
                ):
                    raise ValueError(error_message)
            elif (
                self.previous_state not in {"ready", "done"}
                or self.final_state != self.previous_state
                or self.released_allocations != 0
            ):
                raise ValueError(error_message)
        except (TypeError, ValueError) as exc:
            raise ValueError(error_message) from exc


@dataclass(frozen=True)
class QueueFailureResult:
    """队列失败已提交结果；GPU 回收必须属于同一数据事务。"""

    entry: QueueEntryRecord
    released_allocations: int


@dataclass(frozen=True)
class QueueRequeueResult:
    """队列重新入队的已提交投影与释放数量。"""

    job_id: str
    previous_state: str
    entry: QueueEntryRecord
    released_allocations: int

    def __post_init__(self) -> None:
        """校验重新入队结果：队列身份匹配、状态回到 waiting 且计数与错误已清零。"""
        error_message = "队列重新入队结果无效"
        try:
            job_id = _strict_terminal_identity(self.job_id, field_name="job_id")
            entry = _validate_terminal_queue_entry(self.entry, error_message=error_message)
            if (
                entry.job_id != job_id
                or self.previous_state not in {"waiting", "allocating", "ready", "dispatched"}
                or entry.state != "waiting"
                or entry.attempts != 0
                or entry.last_error != ""
            ):
                raise ValueError(error_message)
            _strict_terminal_int(
                self.released_allocations,
                field_name="released_allocations",
                minimum=0,
                maximum=5_000,
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(error_message) from exc


@dataclass(frozen=True)
class QueuePriorityAdjustmentResult:
    """优先级调整的事务内前后投影。"""

    previous_priority: int
    entry: QueueEntryRecord

    def __post_init__(self) -> None:
        """校验优先级调整的前后取值都在允许区间内且队列未结束。"""
        error_message = "队列优先级调整结果无效"
        try:
            _strict_terminal_int(
                self.previous_priority,
                field_name="previous_priority",
                minimum=-1_000,
                maximum=1_000,
            )
            entry = _validate_terminal_queue_entry(self.entry, error_message=error_message)
            if entry.state == "done" or not -1_000 <= entry.priority <= 1_000:
                raise ValueError(error_message)
        except (TypeError, ValueError) as exc:
            raise ValueError(error_message) from exc


@dataclass(frozen=True)
class QueueCancellationResult:
    """取消队列的已提交投影结果与提交后副作用意图。

    仓储层只在事务内修改队列和 GPU 分配。调用方必须在事务成功返回后，
    根据两个 ``*_after_commit`` 标志调用训练核心或 runner；不得在本方法内
    执行跨插件调用、事件发布或缓存清理。
    """

    job_id: str
    entry: QueueEntryRecord
    previous_state: str
    released_allocations: int
    request_runner_cancellation_after_commit: bool
    settle_budget_after_commit: bool
    already_done: bool

    def __post_init__(self) -> None:
        """校验取消结果的三种互斥形态：完成重放、等待 runner 清理、等待预算结算。"""
        error_message = "队列取消结果无效"
        try:
            job_id = _strict_terminal_identity(self.job_id, field_name="job_id")
            entry = _validate_terminal_queue_entry(self.entry, error_message=error_message)
            if entry.job_id != job_id:
                raise ValueError("队列取消结果身份不匹配")
            if type(self.previous_state) is not str or self.previous_state not in _QUEUE_AGING_STATES:
                raise ValueError("队列取消前状态无效")
            _strict_terminal_int(
                self.released_allocations,
                field_name="released_allocations",
                minimum=0,
                maximum=5_000,
            )
            if any(
                type(value) is not bool
                for value in (
                    self.request_runner_cancellation_after_commit,
                    self.settle_budget_after_commit,
                    self.already_done,
                )
            ):
                raise ValueError("队列取消结果布尔标志无效")
            if self.request_runner_cancellation_after_commit and self.settle_budget_after_commit:
                raise ValueError("队列取消不能同时请求 runner 与预算结算")
            if self.already_done:
                if (
                    self.previous_state != "done"
                    or entry.state != "done"
                    or self.released_allocations != 0
                    or self.request_runner_cancellation_after_commit
                    or self.settle_budget_after_commit
                    is not (entry.last_error == CANCEL_SETTLEMENT_PENDING_MARKER)
                ):
                    raise ValueError("队列取消完成重放标志无效")
            elif entry.state in {"allocating", "dispatched"}:
                if (
                    self.previous_state != entry.state
                    or entry.last_error not in {CANCEL_RUNNER_REQUESTED_MARKER, CANCEL_CLEANUP_PENDING_MARKER}
                    or (entry.state == "allocating" and entry.last_error != CANCEL_CLEANUP_PENDING_MARKER)
                    or self.released_allocations != 0
                    or not self.request_runner_cancellation_after_commit
                    or self.settle_budget_after_commit
                ):
                    raise ValueError("队列取消 runner 意图无效")
            elif (
                entry.state != "done"
                or self.previous_state == "done"
                or entry.last_error != CANCEL_SETTLEMENT_PENDING_MARKER
                or self.request_runner_cancellation_after_commit
                or not self.settle_budget_after_commit
            ):
                raise ValueError("队列取消结算意图无效")
        except (TypeError, ValueError) as exc:
            raise ValueError(error_message) from exc


@dataclass(frozen=True)
class QueueCompletionResult:
    """任务终态的已提交队列/分配投影与一次性预算结算意图。"""

    job_id: str
    entry: QueueEntryRecord
    released_allocations: int
    settle_budget_after_commit: bool
    already_done: bool

    def __post_init__(self) -> None:
        """校验完成结果：队列必须为 done，且结算意图与重放标志互斥。"""
        error_message = "队列完成结果无效"
        try:
            job_id = _strict_terminal_identity(self.job_id, field_name="job_id")
            entry = _validate_terminal_queue_entry(self.entry, error_message=error_message)
            if entry.job_id != job_id or entry.state != "done":
                raise ValueError("队列完成结果身份或状态无效")
            _strict_terminal_int(
                self.released_allocations,
                field_name="released_allocations",
                minimum=0,
                maximum=5_000,
            )
            if type(self.settle_budget_after_commit) is not bool or type(self.already_done) is not bool:
                raise ValueError("队列完成结果布尔标志无效")
            if self.settle_budget_after_commit is self.already_done:
                raise ValueError("队列完成结算与重放标志无效")
        except (TypeError, ValueError) as exc:
            raise ValueError(error_message) from exc


@dataclass(frozen=True)
class AllocationLeakRecoveryResult:
    """终态任务泄漏恢复的已提交数据结果。

    调用方只能在本结果成功返回后发布恢复事件或记录审计；仓储在单个数据事务
    内释放该任务的活跃 GPU 分配，并将仍未结束的对应队列条目置为完成。
    """

    job_id: str
    entry: QueueEntryRecord | None
    released_allocations: int
    queue_completed: bool
    already_recovered: bool

    def __post_init__(self) -> None:
        """校验泄漏恢复结果：队列身份与 done 状态、释放数量上限，以及重放判定的一致性。"""
        job_id = _strict_queue_aging_text(self.job_id, field_name="job_id")
        if self.entry is not None:
            if type(self.entry) is not QueueEntryRecord:
                raise ValueError("泄漏恢复队列结果类型无效")
            _strict_queue_aging_text(self.entry.id, field_name="entry_id")
            entry_job_id = _strict_queue_aging_text(self.entry.job_id, field_name="entry.job_id")
            if entry_job_id != job_id or self.entry.state != "done":
                raise ValueError("泄漏恢复队列身份或状态无效")
        if not isinstance(self.released_allocations, int) or isinstance(
            self.released_allocations,
            bool,
        ) or not 0 <= self.released_allocations <= 5_000:
            raise ValueError("泄漏恢复释放数量无效")
        if not isinstance(self.queue_completed, bool) or not isinstance(
            self.already_recovered,
            bool,
        ):
            raise ValueError("泄漏恢复布尔状态无效")
        if self.queue_completed and self.entry is None:
            raise ValueError("完成队列时必须返回队列记录")
        expected_replay = self.released_allocations == 0 and not self.queue_completed
        if self.already_recovered is not expected_replay:
            raise ValueError("泄漏恢复重放状态无效")


def _strict_recovery_queue_update(
    record: object,
    *,
    current: QueueEntryRecord,
    expected_job_id: str,
    expected_state_changed_at: datetime,
) -> QueueEntryRecord:
    """在任何 QueueEntryRecord 归一化前验证恢复写入的原始 DTO。"""

    error_message = "泄漏恢复队列更新结果无效"
    if type(record) is not RecordDTO:
        raise ValueError(error_message)
    try:
        raw_entry_id = record.key.id
        fields = record.fields
        raw_job_id = fields["job_id"]
        raw_state = fields["state"]
        raw_last_error = fields["last_error"]
        raw_version = record.version
        if type(raw_entry_id) is not str:
            raise ValueError(error_message)
        _strict_queue_aging_text(raw_entry_id, field_name="entry_id")
        if raw_entry_id != current.id:
            raise ValueError(error_message)
        for value, expected, field_name in (
            (raw_job_id, expected_job_id, "job_id"),
            (raw_state, "done", "state"),
            (raw_last_error, "allocation_leak_recovered", "last_error"),
        ):
            if type(value) is not str:
                raise ValueError(error_message)
            _strict_queue_aging_text(value, field_name=field_name)
            if value != expected:
                raise ValueError(error_message)
        if type(raw_version) is not int or raw_version != current.version + 1:
            raise ValueError(error_message)
        submitted_at = _strict_queue_aging_datetime(
            fields["submitted_at"],
            field_name="submitted_at",
        )
        state_changed_at = _strict_queue_aging_datetime(
            fields["state_changed_at"],
            field_name="state_changed_at",
        )
        if (
            submitted_at != current.submitted_at
            or state_changed_at != expected_state_changed_at
        ):
            raise ValueError(error_message)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(error_message) from exc
    entry = QueueEntryRecord.from_dto(record)
    if (
        type(entry) is not QueueEntryRecord
        or entry.id != raw_entry_id
        or entry.job_id != raw_job_id
        or entry.state != raw_state
        or entry.last_error != raw_last_error
        or entry.version != raw_version
        or entry.submitted_at != submitted_at
        or entry.state_changed_at != state_changed_at
    ):
        raise ValueError(error_message)
    return entry


@dataclass(frozen=True)
class GpuAllocationRecord:
    """单个 GPU 或 MIG slice 的不可变分配记录。"""

    id: str
    gpu_device_id: str
    job_id: str
    state: str
    mig_slice_id: str
    released_at: datetime | None
    version: int
    created: bool

    def __post_init__(self) -> None:
        """校验分配记录字段，并要求 released 状态与释放时间严格一一对应。"""
        _strict_queue_aging_text(self.id, field_name="allocation_id")
        _strict_queue_aging_text(self.gpu_device_id, field_name="gpu_device_id")
        _strict_queue_aging_text(self.job_id, field_name="job_id")
        if self.state not in {"reserved", "active", "released"}:
            raise ValueError("GPU 分配状态无效")
        if (
            not isinstance(self.mig_slice_id, str)
            or self.mig_slice_id != self.mig_slice_id.strip()
            or len(self.mig_slice_id) > 128
            or any(
                character.isspace()
                or ord(character) < 32
                or ord(character) == 127
                for character in self.mig_slice_id
            )
        ):
            raise ValueError("GPU 分配 MIG slice 无效")
        try:
            self.mig_slice_id.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("GPU 分配 MIG slice 必须是有效 UTF-8 文本") from exc
        if self.released_at is not None and (
            not isinstance(self.released_at, datetime)
            or self.released_at.tzinfo is None
            or self.released_at.utcoffset() is None
        ):
            raise ValueError("GPU 分配释放时间必须是带时区的 datetime")
        if (self.state == "released") is (self.released_at is None):
            raise ValueError("GPU 分配状态与释放时间不一致")
        _strict_queue_aging_int(
            self.version,
            field_name="allocation.version",
            minimum=0,
            maximum=_QUEUE_AGING_VERSION_MAX,
        )
        if not isinstance(self.created, bool):
            raise ValueError("GPU 分配 created 状态无效")

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "GpuAllocationRecord":
        """从 DTO 构造分配记录；缺少并发版本时拒绝，释放时间按需严格解析。"""
        if type(record) is not RecordDTO or record.version is None:
            raise ValueError("GPU 分配缺少并发版本")
        fields = record.fields
        released_at_value = fields.get("released_at")
        released_at = (
            None
            if released_at_value is None
            else _strict_queue_aging_datetime(
                released_at_value,
                field_name="released_at",
            )
        )
        return cls(
            id=record.key.id,
            gpu_device_id=fields["gpu_device"],
            job_id=fields["job_id"],
            state=fields["state"],
            mig_slice_id=fields.get("mig_slice_id", ""),
            released_at=released_at,
            version=record.version,
            created=record.created,
        )


_DISPATCH_ALLOCATION_REQUIRED_FIELDS = frozenset({
    "gpu_device",
    "job_id",
    "state",
    "mig_slice_id",
    "released_at",
    "version",
    "idempotency_key",
})


def _strict_dispatch_allocation_record(
    record: object,
    *,
    expected_created: bool,
    expected_job_id: str | None,
    expected_gpu_device_id: str | None,
    expected_mig_slice_id: str | None,
    expected_idempotency_key: str | None,
    error_message: str,
) -> GpuAllocationRecord:
    """严格解码派发路径上的活跃分配 DTO，并核对期望的任务、设备、MIG 与幂等键。"""
    if type(record) is not RecordDTO:
        raise SchedulerDataContractViolation(error_message)
    try:
        fields = record.fields
        field_names = frozenset(fields)
        if field_names not in {
            _DISPATCH_ALLOCATION_REQUIRED_FIELDS,
            _DISPATCH_ALLOCATION_REQUIRED_FIELDS | {"reserved_at"},
        }:
            raise ValueError(error_message)
        if type(record.key) is not RecordKey or record.relations:
            raise ValueError(error_message)
        _strict_terminal_identity(record.key.id, field_name="allocation_id")
        gpu_device_id = _strict_terminal_identity(
            fields["gpu_device"],
            field_name="gpu_device_id",
        )
        job_id = _strict_terminal_identity(fields["job_id"], field_name="job_id")
        mig_slice_id = fields["mig_slice_id"]
        if type(mig_slice_id) is not str or mig_slice_id != mig_slice_id.strip():
            raise ValueError(error_message)
        if mig_slice_id:
            _strict_terminal_identity(mig_slice_id, field_name="mig_slice_id")
        if type(fields["state"]) is not str or fields["state"] not in {"reserved", "active"}:
            raise ValueError(error_message)
        if fields["released_at"] is not None:
            raise ValueError(error_message)
        version = _strict_terminal_int(
            record.version,
            field_name="allocation.version",
            minimum=0,
            maximum=_QUEUE_AGING_VERSION_MAX,
        )
        if type(fields["version"]) is not int or fields["version"] != version:
            raise ValueError(error_message)
        if type(record.created) is not bool or record.created is not expected_created:
            raise ValueError(error_message)
        idempotency_key = fields["idempotency_key"]
        if type(idempotency_key) is not str or not idempotency_key:
            raise ValueError(error_message)
        _strict_terminal_last_error(idempotency_key, field_name="allocation.idempotency_key")
        if expected_idempotency_key is not None and idempotency_key != expected_idempotency_key:
            raise ValueError(error_message)
        if "reserved_at" in fields:
            _strict_terminal_datetime(fields["reserved_at"], field_name="reserved_at")
        if expected_job_id is not None and job_id != expected_job_id:
            raise ValueError(error_message)
        if expected_gpu_device_id is not None and gpu_device_id != expected_gpu_device_id:
            raise ValueError(error_message)
        if expected_mig_slice_id is not None and mig_slice_id != expected_mig_slice_id:
            raise ValueError(error_message)
    except (KeyError, TypeError, ValueError) as exc:
        raise SchedulerDataContractViolation(error_message) from exc
    return GpuAllocationRecord.from_dto(record)


def _strict_released_dispatch_allocation_record(
    record: object,
    *,
    expected_job_id: str,
    expected_gpu_device_id: str,
    expected_mig_slice_id: str,
    expected_idempotency_key: str,
    error_message: str,
) -> GpuAllocationRecord:
    """严格解码已释放分配 DTO，确认它就是期望幂等键对应的那条释放记录。"""
    if type(record) is not RecordDTO:
        raise SchedulerDataContractViolation(error_message)
    try:
        fields = record.fields
        if frozenset(fields) not in {
            _DISPATCH_ALLOCATION_REQUIRED_FIELDS,
            _DISPATCH_ALLOCATION_REQUIRED_FIELDS | {"reserved_at"},
        }:
            raise ValueError(error_message)
        if type(record.key) is not RecordKey or record.relations or record.created is not False:
            raise ValueError(error_message)
        _strict_terminal_identity(record.key.id, field_name="allocation_id")
        if (
            _strict_terminal_identity(fields["job_id"], field_name="job_id")
            != expected_job_id
            or _strict_terminal_identity(
                fields["gpu_device"],
                field_name="gpu_device_id",
            )
            != expected_gpu_device_id
            or fields["mig_slice_id"] != expected_mig_slice_id
            or fields["state"] != "released"
            or fields["idempotency_key"] != expected_idempotency_key
        ):
            raise ValueError(error_message)
        if expected_mig_slice_id:
            _strict_terminal_identity(
                expected_mig_slice_id,
                field_name="mig_slice_id",
            )
        _strict_terminal_datetime(fields["released_at"], field_name="released_at")
        version = _strict_terminal_int(
            record.version,
            field_name="allocation.version",
            minimum=1,
            maximum=_QUEUE_AGING_VERSION_MAX,
        )
        if type(fields["version"]) is not int or fields["version"] != version:
            raise ValueError(error_message)
    except (KeyError, TypeError, ValueError) as exc:
        raise SchedulerDataContractViolation(error_message) from exc
    return GpuAllocationRecord.from_dto(record)


def _strict_replay_allocation_page_records(
    page: object,
    *,
    error_message: str,
) -> tuple[RecordDTO, ...]:
    """校验回放查询返回的是恰好一页 500 条的完整结果，避免分页遗漏。"""
    if (
        type(page) is not PageDTO
        or type(page.records) is not tuple
        or type(page.page) is not int
        or page.page != 1
        or type(page.page_size) is not int
        or page.page_size != 500
        or type(page.total) is not int
        or not 0 <= page.total <= 500
        or len(page.records) != page.total
    ):
        raise SchedulerDataContractViolation(error_message)
    return page.records


def _strict_dispatch_ack_allocation_identities(
    value: object,
) -> tuple[tuple[str, str, str, str], ...]:
    """校验派发 ACK 回报的分配身份集合：有界、四元组、无重复分配与设备切片。"""
    # CPU 任务派发零 GPU 分配，空 tuple 合法。
    if type(value) is not tuple or not 0 <= len(value) <= 500:
        raise ValueError("dispatch ack allocations 必须是有界 tuple")
    identities: list[tuple[str, str, str, str]] = []
    for item in value:
        if type(item) is not tuple or len(item) != 4:
            raise ValueError("dispatch ack allocation identity 无效")
        allocation_id = _strict_terminal_identity(item[0], field_name="allocation_id")
        gpu_device_id = _strict_terminal_identity(item[1], field_name="gpu_device_id")
        mig_slice_id = item[2]
        if (
            type(mig_slice_id) is not str
            or mig_slice_id != mig_slice_id.strip()
            or len(mig_slice_id) > 128
            or any(character.isspace() for character in mig_slice_id)
        ):
            raise ValueError("dispatch ack mig_slice_id 无效")
        state = item[3]
        if type(state) is not str or state not in {"reserved", "active"}:
            raise ValueError("dispatch ack allocation state 无效")
        identities.append((allocation_id, gpu_device_id, mig_slice_id, state))
    ids = tuple(item[0] for item in identities)
    pairs = tuple((item[1], item[2]) for item in identities)
    if len(ids) != len(set(ids)) or len(pairs) != len(set(pairs)):
        raise ValueError("dispatch ack allocation identity 重复")
    return tuple(identities)


def _strict_alert_text(
    value: object,
    *,
    field_name: str,
    max_length: int,
    allow_internal_ascii_space: bool = False,
) -> str:
    """校验告警路径文本：非空无控制符且长度受限，可按需放行词间普通空格。"""
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{field_name} 无效")
    if len(value) > max_length or any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(f"{field_name} 无效")
    if allow_internal_ascii_space:
        if any(character.isspace() and character != " " for character in value):
            raise ValueError(f"{field_name} 无效")
    elif any(character.isspace() for character in value):
        raise ValueError(f"{field_name} 无效")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} 必须是有效 UTF-8 文本") from exc
    return value


def _strict_alert_device(record: RecordDTO) -> GpuDeviceRecord:
    """校验关联设备关系的字段与版本后构造设备快照。"""
    fields = record.fields
    _strict_alert_text(record.key.id, field_name="gpu_device_id", max_length=128)
    _strict_alert_text(fields.get("node_uuid"), field_name="node_uuid", max_length=64)
    _strict_alert_text(fields.get("accelerator_id"), field_name="accelerator_id", max_length=128)
    _strict_alert_text(
        fields.get("vendor"),
        field_name="vendor",
        max_length=32,
        allow_internal_ascii_space=True,
    )
    _strict_alert_text(
        fields.get("model"),
        field_name="model",
        max_length=128,
        allow_internal_ascii_space=True,
    )
    if (
        isinstance(fields.get("total_memory_bytes"), bool)
        or not isinstance(fields.get("total_memory_bytes"), int)
        or int(fields["total_memory_bytes"]) < 0
        or not isinstance(fields.get("mig_enabled"), bool)
        or isinstance(record.version, bool)
        or not isinstance(record.version, int)
        or record.version < 1
    ):
        raise ValueError("GPU 设备关系字段无效")
    return GpuDeviceRecord.from_dto(record)


@dataclass(frozen=True)
class GpuUtilizationAlertCandidate:
    """低利用率告警扫描所需的最小冻结分配/设备投影。"""

    id: str
    job_id: str
    state: str
    reserved_at: datetime
    device: GpuDeviceRecord | None

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "GpuUtilizationAlertCandidate":
        """从分配 DTO 构造告警候选；设备关系缺失或非法时降级为 device=None。"""
        if not isinstance(record, RecordDTO):
            raise TypeError("GPU 告警候选必须来自 RecordDTO")
        allocation_id = _strict_alert_text(
            record.key.id,
            field_name="allocation_id",
            max_length=128,
        )
        fields = record.fields
        gpu_device_id = _strict_alert_text(
            fields.get("gpu_device"),
            field_name="gpu_device_id",
            max_length=128,
        )
        job_id = _strict_alert_text(fields.get("job_id"), field_name="job_id", max_length=128)
        state = fields.get("state")
        if state != "active":
            raise ValueError("GPU 告警候选必须是 active 分配")
        reserved_at = parse_datetime_value(fields.get("reserved_at"))
        if reserved_at is None:
            raise ValueError("reserved_at 必须是有效 datetime")
        related = record.relations.get("device")
        device: GpuDeviceRecord | None = None
        if isinstance(related, RecordDTO) and str(related.key.id) == gpu_device_id:
            try:
                device = _strict_alert_device(related)
            except (KeyError, TypeError, ValueError):
                device = None
        return cls(
            id=allocation_id,
            job_id=job_id,
            state=state,
            reserved_at=reserved_at,
            device=device,
        )


@dataclass
class GpuAllocationRequest:
    """一次调度尝试中一个固定的 GPU 或 MIG slice 预留请求。"""

    gpu_device_id: str
    mig_slice_id: str = ""

    def __post_init__(self):
        """归一设备与 MIG 切片标识并校验长度上限。"""
        device_id = str(self.gpu_device_id).strip()
        slice_id = str(self.mig_slice_id or "")
        if not device_id or len(device_id) > 128 or len(slice_id) > 128:
            raise ValueError("GPU 分配请求无效")
        self.gpu_device_id = device_id
        self.mig_slice_id = slice_id


@dataclass(frozen=True)
class GpuAllocationSelection:
    """调度选择阶段冻结的设备版本快照。"""

    gpu_device_id: str
    mig_slice_id: str
    expected_device_version: int

    def __post_init__(self) -> None:
        """校验设备标识、MIG 切片标识与期望设备版本的合法性。"""
        if (
            not isinstance(self.gpu_device_id, str)
            or not self.gpu_device_id
            or self.gpu_device_id != self.gpu_device_id.strip()
            or len(self.gpu_device_id) > 128
        ):
            raise ValueError("GPU 设备标识无效")
        if (
            not isinstance(self.mig_slice_id, str)
            or self.mig_slice_id != self.mig_slice_id.strip()
            or len(self.mig_slice_id) > 128
        ):
            raise ValueError("MIG slice 标识无效")
        if (
            isinstance(self.expected_device_version, bool)
            or not isinstance(self.expected_device_version, int)
            or self.expected_device_version < 1
        ):
            raise ValueError("GPU 设备版本无效")


@dataclass(frozen=True, slots=True)
class GangMemberPlanSpec:
    """一次 gang 准备中单个节点成员的稳定输入计划。"""

    rank: int
    node_uuid: str
    selections: tuple[GpuAllocationSelection, ...]
    runner_kind: str
    runner_plugin_id: str

    def __post_init__(self) -> None:
        """校验成员计划的 rank、节点、选择集合与 runner 归属，并禁止子类化。"""
        if type(self) is not GangMemberPlanSpec:
            raise TypeError("GangMemberPlanSpec 不允许子类")
        _strict_terminal_int(
            self.rank,
            field_name="gang member rank",
            minimum=0,
            maximum=499,
        )
        if (
            type(self.node_uuid) is not str
            or not self.node_uuid
            or self.node_uuid != self.node_uuid.strip()
            or len(self.node_uuid) > 64
            or any(
                character.isspace()
                or ord(character) < 32
                or ord(character) == 127
                for character in self.node_uuid
            )
        ):
            raise ValueError("gang member node_uuid 无效")
        try:
            self.node_uuid.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("gang member node_uuid 必须是有效 UTF-8") from exc
        if type(self.selections) is not tuple or not 1 <= len(self.selections) <= 500:
            raise ValueError("gang member selections 无效")
        if any(type(selection) is not GpuAllocationSelection for selection in self.selections):
            raise TypeError("gang member selection 必须是精确 GpuAllocationSelection")
        if type(self.runner_kind) is not str or self.runner_kind not in ALLOWED_RUNNER_KINDS:
            raise ValueError("gang member runner_kind 无效")
        _strict_terminal_identity(
            self.runner_plugin_id,
            field_name="gang member runner_plugin_id",
        )


@dataclass(frozen=True)
class GangSetRecord:
    """多节点训练 gang 的不可变协调状态。"""

    id: str
    root_job_id: str
    expected_members: int
    members_ready: int
    members_completed: int
    rendezvous_master_addr: str
    rendezvous_master_port: int
    state: str
    version: int
    created: bool

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "GangSetRecord":
        """从 DTO 构造 gang 协调状态；缺少并发版本时拒绝。"""
        if record.version is None:
            raise ValueError("GangSet 缺少并发版本")
        fields = record.fields
        return cls(
            id=str(record.key.id),
            root_job_id=str(fields["root_job_id"]),
            expected_members=int(fields["expected_members"]),
            members_ready=int(fields["members_ready"]),
            members_completed=int(fields["members_completed"]),
            rendezvous_master_addr=str(fields.get("rendezvous_master_addr") or ""),
            rendezvous_master_port=int(fields["rendezvous_master_port"]),
            state=str(fields["state"]),
            version=int(record.version),
            created=record.created,
        )


_GANG_SET_RESPONSE_FIELDS = frozenset({
    "root_job_id",
    "expected_members",
    "members_ready",
    "members_completed",
    "rendezvous_master_addr",
    "rendezvous_master_port",
    "rendezvous_secret_redacted",
    "state",
    "version",
    "idempotency_key",
    "created_at",
    "updated_at",
})
_GANG_MEMBER_FACT_RESPONSE_FIELDS = frozenset({
    "gang_id",
    "member_id",
    "phase",
    "version",
    "idempotency_key",
    "created_at",
})
_GANG_MEMBER_PLAN_RESPONSE_FIELDS = frozenset({
    "queue_entry_version",
    "gang_id",
    "rank",
    "node_uuid",
    "allocation_ids",
    "runner_kind",
    "runner_plugin_id",
    "dispatch_id",
    "version",
    "idempotency_key",
    "created_at",
    "updated_at",
})
_GANG_STATES = frozenset({"forming", "ready", "dispatched", "completed", "aborted"})
_GANG_MEMBER_CAS_ATTEMPTS = 5
_GANG_SECRET_BINDING_CAS_ATTEMPTS = 5
_GANG_SECRET_BINDING_RESPONSE_FIELDS = frozenset({
    "gang_id",
    "root_job_id",
    "secret_ref",
    "claim_id",
    "claim_generation",
    "state",
    "released_at",
    "invalidated_at",
    "invalid_reason",
    "version",
    "idempotency_key",
    "created_at",
    "updated_at",
})
_GANG_SECRET_BINDING_INVALID_REASONS = frozenset({
    "missing",
    "expired",
    "replaced",
    "stale",
})
_RENDEZVOUS_PORT_MIN = 29500
_RENDEZVOUS_PORT_MAX = 29599
_RENDEZVOUS_PORT_COUNT = _RENDEZVOUS_PORT_MAX - _RENDEZVOUS_PORT_MIN + 1
_RENDEZVOUS_PORT_CAS_ATTEMPTS = 10
_RENDEZVOUS_PORT_MAX_LEASE_SECONDS = 7 * 24 * 3600
_RENDEZVOUS_PORT_LEASE_RESPONSE_FIELDS = frozenset({
    "port",
    "owner_job_id",
    "active_owner_job_id",
    "gang_id",
    "lease_id",
    "generation",
    "state",
    "expires_at",
    "released_at",
    "version",
    "idempotency_key",
    "created_at",
    "updated_at",
})


def _strict_terminal_uuid(value: object, *, field_name: str) -> str:
    """校验值是规范小写 UUID 文本（字符串化后必须与原文完全一致）。"""
    text = _strict_terminal_identity(value, field_name=field_name)
    try:
        parsed = UUID(text)
    except ValueError as exc:
        raise ValueError(f"{field_name} 必须是 UUID") from exc
    if str(parsed) != text:
        raise ValueError(f"{field_name} UUID 格式无效")
    return text


def _strict_gang_member_gang_record(
    record: object,
    *,
    expected_gang_id: str,
) -> GangSetRecord:
    """严格解码 GangSet 响应，校验计数、状态机自洽性与密钥已脱敏。"""
    error_message = "GangSet 成员状态响应无效"
    if type(record) is not RecordDTO:
        raise ValueError(error_message)
    try:
        fields = record.fields
        if (
            type(record.key) is not RecordKey
            or record.relations
            or type(record.created) is not bool
            or record.created
            or frozenset(fields) != _GANG_SET_RESPONSE_FIELDS
        ):
            raise ValueError(error_message)
        gang_id = _strict_terminal_uuid(record.key.id, field_name="GangSet.id")
        root_job_id = _strict_terminal_uuid(
            fields["root_job_id"],
            field_name="GangSet.root_job_id",
        )
        expected_members = _strict_terminal_int(
            fields["expected_members"],
            field_name="GangSet.expected_members",
            minimum=2,
            maximum=500,
        )
        members_ready = _strict_terminal_int(
            fields["members_ready"],
            field_name="GangSet.members_ready",
            minimum=0,
            maximum=expected_members,
        )
        members_completed = _strict_terminal_int(
            fields["members_completed"],
            field_name="GangSet.members_completed",
            minimum=0,
            maximum=expected_members,
        )
        port = _strict_terminal_int(
            fields["rendezvous_master_port"],
            field_name="GangSet.rendezvous_master_port",
            minimum=1,
            maximum=65535,
        )
        address = fields["rendezvous_master_addr"]
        if (
            type(address) is not str
            or address != address.strip()
            or len(address) > 255
            or any(ord(character) < 32 or ord(character) == 127 for character in address)
        ):
            raise ValueError(error_message)
        state = fields["state"]
        if type(state) is not str or state not in _GANG_STATES:
            raise ValueError(error_message)
        version = _strict_terminal_int(
            record.version,
            field_name="GangSet.version",
            minimum=1,
            maximum=2**63 - 1,
        )
        if type(fields["version"]) is not int or fields["version"] != version:
            raise ValueError(error_message)
        idempotency_key = fields["idempotency_key"]
        if idempotency_key is not None and (
            type(idempotency_key) is not str
            or not idempotency_key
            or idempotency_key != idempotency_key.strip()
            or len(idempotency_key) > 160
            or any(ord(character) < 32 or ord(character) == 127 for character in idempotency_key)
        ):
            raise ValueError(error_message)
        created_at = _strict_terminal_datetime(
            fields["created_at"],
            field_name="GangSet.created_at",
        )
        updated_at = _strict_terminal_datetime(
            fields["updated_at"],
            field_name="GangSet.updated_at",
        )
        if (
            gang_id != expected_gang_id
            or fields["rendezvous_secret_redacted"] != "[REDACTED]"
            or updated_at < created_at
            or (state == "forming" and (members_ready or members_completed))
            or (state == "ready" and members_ready != expected_members)
            or (state == "completed" and members_completed != expected_members)
        ):
            raise ValueError(error_message)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(error_message) from exc
    return GangSetRecord(
        id=gang_id,
        root_job_id=root_job_id,
        expected_members=expected_members,
        members_ready=members_ready,
        members_completed=members_completed,
        rendezvous_master_addr=address,
        rendezvous_master_port=port,
        state=state,
        version=version,
        created=False,
    )


@dataclass(frozen=True)
class GangMemberStateFactRecord:
    """Gang 成员 ready/completed 的持久化幂等事实。"""

    id: str
    gang_id: str
    member_id: str
    phase: str
    version: int
    idempotency_key: str
    created_at: datetime
    created: bool

    @classmethod
    def from_dto(
        cls,
        record: object,
        *,
        expected_gang_id: str,
        expected_member_id: str,
        expected_phase: str,
        expected_idempotency_key: str,
    ) -> "GangMemberStateFactRecord":
        """严格解码成员事实响应，核对 gang、成员、阶段与幂等键均与期望一致。"""
        if type(record) is not RecordDTO:
            raise ValueError("Gang member fact 响应无效")
        try:
            fields = record.fields
            if (
                type(record.key) is not RecordKey
                or record.relations
                or frozenset(fields) != _GANG_MEMBER_FACT_RESPONSE_FIELDS
                or type(record.created) is not bool
            ):
                raise ValueError("Gang member fact 响应无效")
            fact_id = _strict_terminal_uuid(
                record.key.id,
                field_name="GangMemberStateFact.id",
            )
            gang_id = _strict_terminal_uuid(
                fields["gang_id"],
                field_name="GangMemberStateFact.gang_id",
            )
            member_id = _strict_terminal_identity(
                fields["member_id"],
                field_name="GangMemberStateFact.member_id",
            )
            phase = fields["phase"]
            if type(phase) is not str or phase not in {"ready", "completed"}:
                raise ValueError("Gang member fact 响应无效")
            version = _strict_terminal_int(
                record.version,
                field_name="GangMemberStateFact.version",
                minimum=1,
                maximum=2**63 - 1,
            )
            idempotency_key = _strict_terminal_identity(
                fields["idempotency_key"],
                field_name="GangMemberStateFact.idempotency_key",
            )
            created_at = _strict_terminal_datetime(
                fields["created_at"],
                field_name="GangMemberStateFact.created_at",
            )
            if (
                fields["version"] != version
                or gang_id != expected_gang_id
                or member_id != expected_member_id
                or phase != expected_phase
                or idempotency_key != expected_idempotency_key
            ):
                raise ValueError("Gang member fact 响应无效")
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("Gang member fact 响应无效") from exc
        if len(idempotency_key) > 160:
            raise ValueError("Gang member fact 响应无效")
        return cls(
            id=fact_id,
            gang_id=gang_id,
            member_id=member_id,
            phase=phase,
            version=version,
            idempotency_key=idempotency_key,
            created_at=created_at,
            created=record.created,
        )


@dataclass(frozen=True)
class GangMemberStateResult:
    """成员状态推进的已提交结论；applied 与 replayed 互斥。"""

    gang: GangSetRecord
    member_id: str
    phase: str
    applied: bool
    replayed: bool


@dataclass(frozen=True)
class GangRendezvousSecretBindingRecord:
    """单个持久化的 Host Secret 认领身份，不含 token 或任何明文。"""

    id: str
    gang_id: str
    root_job_id: str
    secret_ref: str
    claim_id: str = field(repr=False)
    claim_generation: int = field(repr=False)
    state: str
    released_at: datetime | None
    invalidated_at: datetime | None
    invalid_reason: str | None
    version: int
    idempotency_key: str
    created_at: datetime
    updated_at: datetime
    created: bool

    @classmethod
    def from_dto(
        cls,
        record: object,
        *,
        expected_created: bool | None,
    ) -> "GangRendezvousSecretBindingRecord":
        """严格解码 Secret 绑定响应，校验引用路径、状态机与时间字段的自洽性。"""
        error_message = "Gang rendezvous Secret binding 响应无效"
        if type(record) is not RecordDTO:
            raise ValueError(error_message)
        try:
            fields = record.fields
            if (
                type(record.key) is not RecordKey
                or type(fields) is not MappingProxyType
                or record.relations
                or type(record.created) is not bool
                or (
                    expected_created is not None
                    and record.created is not expected_created
                )
                or frozenset(fields) != _GANG_SECRET_BINDING_RESPONSE_FIELDS
            ):
                raise ValueError(error_message)
            record_id = _strict_terminal_uuid(
                record.key.id,
                field_name="GangRendezvousSecretBinding.id",
            )
            gang_id = _strict_terminal_uuid(
                fields["gang_id"],
                field_name="GangRendezvousSecretBinding.gang_id",
            )
            root_job_id = _strict_terminal_uuid(
                fields["root_job_id"],
                field_name="GangRendezvousSecretBinding.root_job_id",
            )
            secret_ref = fields["secret_ref"]
            expected_secret_ref = (
                "plugin-secret://training-core/gang-rendezvous/"
                f"{gang_id}"
            )
            if type(secret_ref) is not str or secret_ref != expected_secret_ref:
                raise ValueError(error_message)
            claim_id = _strict_terminal_uuid(
                fields["claim_id"],
                field_name="GangRendezvousSecretBinding.claim_id",
            )
            claim_generation = _strict_terminal_int(
                fields["claim_generation"],
                field_name="GangRendezvousSecretBinding.claim_generation",
                minimum=1,
                maximum=2**63 - 1,
            )
            state = fields["state"]
            if type(state) is not str or state not in {"active", "released", "invalid"}:
                raise ValueError(error_message)
            released_raw = fields["released_at"]
            released_at = (
                None
                if released_raw is None
                else _strict_terminal_datetime(
                    released_raw,
                    field_name="GangRendezvousSecretBinding.released_at",
                ).astimezone(timezone.utc)
            )
            invalidated_raw = fields["invalidated_at"]
            invalidated_at = (
                None
                if invalidated_raw is None
                else _strict_terminal_datetime(
                    invalidated_raw,
                    field_name="GangRendezvousSecretBinding.invalidated_at",
                ).astimezone(timezone.utc)
            )
            invalid_reason = fields["invalid_reason"]
            if invalid_reason is not None and type(invalid_reason) is not str:
                raise ValueError(error_message)
            version = _strict_terminal_int(
                record.version,
                field_name="GangRendezvousSecretBinding.version",
                minimum=1,
                maximum=2**63 - 1,
            )
            idempotency_key = _strict_terminal_identity(
                fields["idempotency_key"],
                field_name="GangRendezvousSecretBinding.idempotency_key",
            )
            created_at = _strict_terminal_datetime(
                fields["created_at"],
                field_name="GangRendezvousSecretBinding.created_at",
            ).astimezone(timezone.utc)
            updated_at = _strict_terminal_datetime(
                fields["updated_at"],
                field_name="GangRendezvousSecretBinding.updated_at",
            ).astimezone(timezone.utc)
            if (
                fields["version"] != version
                or idempotency_key != f"gang-secret-binding:{gang_id}"
                or len(idempotency_key) > 160
                or updated_at < created_at
                or (
                    state == "active"
                    and (
                        released_at is not None
                        or invalidated_at is not None
                        or invalid_reason is not None
                    )
                )
                or (
                    state == "released"
                    and (
                        released_at is None
                        or invalidated_at is not None
                        or invalid_reason is not None
                    )
                )
                or (
                    state == "invalid"
                    and (
                        released_at is not None
                        or invalidated_at is None
                        or invalid_reason not in _GANG_SECRET_BINDING_INVALID_REASONS
                    )
                )
                or (released_at is not None and released_at < created_at)
                or (invalidated_at is not None and invalidated_at < created_at)
            ):
                raise ValueError(error_message)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(error_message) from exc
        return cls(
            id=record_id,
            gang_id=gang_id,
            root_job_id=root_job_id,
            secret_ref=secret_ref,
            claim_id=claim_id,
            claim_generation=claim_generation,
            state=state,
            released_at=released_at,
            invalidated_at=invalidated_at,
            invalid_reason=invalid_reason,
            version=version,
            idempotency_key=idempotency_key,
            created_at=created_at,
            updated_at=updated_at,
            created=record.created,
        )


@dataclass(frozen=True)
class GangRendezvousSecretBindingReleaseResult:
    """Secret 绑定释放结论；released / replayed / stale 三者恰一为真。"""

    binding: GangRendezvousSecretBindingRecord | None
    released: bool
    replayed: bool
    stale: bool

    def __post_init__(self) -> None:
        """校验三个结论标志互斥，且非 stale 结论必须带回记录。"""
        outcomes = (self.released, self.replayed, self.stale)
        if any(type(value) is not bool for value in outcomes) or sum(outcomes) != 1:
            raise ValueError("Gang rendezvous Secret binding 释放结果无效")
        if self.binding is None and not self.stale:
            raise ValueError("Gang rendezvous Secret binding 释放结果缺少记录")


@dataclass(frozen=True)
class GangRendezvousSecretBindingInvalidationResult:
    """Secret 绑定失效结论；invalidated / replayed / stale 三者恰一为真。"""

    binding: GangRendezvousSecretBindingRecord | None
    invalidated: bool
    replayed: bool
    stale: bool

    def __post_init__(self) -> None:
        """校验三个结论标志互斥，且非 stale 结论必须带回记录。"""
        outcomes = (self.invalidated, self.replayed, self.stale)
        if any(type(value) is not bool for value in outcomes) or sum(outcomes) != 1:
            raise ValueError("Gang rendezvous Secret binding 失效结果无效")
        if self.binding is None and not self.stale:
            raise ValueError("Gang rendezvous Secret binding 失效结果缺少记录")


@dataclass(frozen=True)
class GangRendezvousPortLeaseRecord:
    """Gang rendezvous 端口槽位的当前 owner/generation 快照。"""

    id: str
    port: int
    owner_job_id: str
    active_owner_job_id: str | None
    gang_id: str | None
    lease_id: str
    generation: int
    state: str
    expires_at: datetime
    released_at: datetime | None
    version: int
    idempotency_key: str
    created_at: datetime
    updated_at: datetime
    created: bool

    @classmethod
    def from_dto(
        cls,
        record: object,
        *,
        expected_created: bool,
    ) -> "GangRendezvousPortLeaseRecord":
        """严格解码端口租约响应，校验端口区间、状态与代次字段。"""
        error_message = "Gang rendezvous 端口租约响应无效"
        if type(record) is not RecordDTO:
            raise ValueError(error_message)
        try:
            fields = record.fields
            if (
                type(record.key) is not RecordKey
                or record.relations
                or type(record.created) is not bool
                or record.created is not expected_created
                or frozenset(fields) != _RENDEZVOUS_PORT_LEASE_RESPONSE_FIELDS
            ):
                raise ValueError(error_message)
            record_id = _strict_terminal_uuid(
                record.key.id,
                field_name="GangRendezvousPortLease.id",
            )
            port = _strict_terminal_int(
                fields["port"],
                field_name="GangRendezvousPortLease.port",
                minimum=_RENDEZVOUS_PORT_MIN,
                maximum=_RENDEZVOUS_PORT_MAX,
            )
            owner_job_id = _strict_terminal_uuid(
                fields["owner_job_id"],
                field_name="GangRendezvousPortLease.owner_job_id",
            )
            active_owner_raw = fields["active_owner_job_id"]
            active_owner_job_id = (
                None
                if active_owner_raw is None
                else _strict_terminal_uuid(
                    active_owner_raw,
                    field_name="GangRendezvousPortLease.active_owner_job_id",
                )
            )
            gang_raw = fields["gang_id"]
            gang_id = (
                None
                if gang_raw is None
                else _strict_terminal_uuid(
                    gang_raw,
                    field_name="GangRendezvousPortLease.gang_id",
                )
            )
            lease_id = _strict_terminal_uuid(
                fields["lease_id"],
                field_name="GangRendezvousPortLease.lease_id",
            )
            generation = _strict_terminal_int(
                fields["generation"],
                field_name="GangRendezvousPortLease.generation",
                minimum=1,
                maximum=2**63 - 1,
            )
            state = fields["state"]
            if type(state) is not str or state not in {"active", "released"}:
                raise ValueError(error_message)
            expires_at = _strict_terminal_datetime(
                fields["expires_at"],
                field_name="GangRendezvousPortLease.expires_at",
            ).astimezone(timezone.utc)
            released_raw = fields["released_at"]
            released_at = (
                None
                if released_raw is None
                else _strict_terminal_datetime(
                    released_raw,
                    field_name="GangRendezvousPortLease.released_at",
                ).astimezone(timezone.utc)
            )
            version = _strict_terminal_int(
                record.version,
                field_name="GangRendezvousPortLease.version",
                minimum=1,
                maximum=2**63 - 1,
            )
            idempotency_key = _strict_terminal_identity(
                fields["idempotency_key"],
                field_name="GangRendezvousPortLease.idempotency_key",
            )
            created_at = _strict_terminal_datetime(
                fields["created_at"],
                field_name="GangRendezvousPortLease.created_at",
            ).astimezone(timezone.utc)
            updated_at = _strict_terminal_datetime(
                fields["updated_at"],
                field_name="GangRendezvousPortLease.updated_at",
            ).astimezone(timezone.utc)
            if (
                fields["version"] != version
                or idempotency_key != f"rendezvous-port-slot:{port}"
                or updated_at < created_at
                or (state == "active" and active_owner_job_id != owner_job_id)
                or (state == "active" and released_at is not None)
                or (state == "released" and active_owner_job_id is not None)
                or (state == "released" and released_at is None)
                or (released_at is not None and released_at < created_at)
            ):
                raise ValueError(error_message)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(error_message) from exc
        return cls(
            id=record_id,
            port=port,
            owner_job_id=owner_job_id,
            active_owner_job_id=active_owner_job_id,
            gang_id=gang_id,
            lease_id=lease_id,
            generation=generation,
            state=state,
            expires_at=expires_at,
            released_at=released_at,
            version=version,
            idempotency_key=idempotency_key,
            created_at=created_at,
            updated_at=updated_at,
            created=record.created,
        )


@dataclass(frozen=True)
class GangRendezvousPortClaimResult:
    """端口认领结论；replayed 表示重放自有租约，reclaimed 表示回收了他人过期槽位。"""

    lease: GangRendezvousPortLeaseRecord
    replayed: bool
    reclaimed: bool


@dataclass(frozen=True)
class GangRendezvousPortReleaseResult:
    """端口租约释放结论；released / replayed / stale 三者恰一为真。"""

    lease: GangRendezvousPortLeaseRecord | None
    released: bool
    replayed: bool
    stale: bool


@dataclass(frozen=True)
class GangDispatchPreparation:
    """同一数据事务内准备 gang 与其根队列条目。"""

    gang: GangSetRecord
    entry: QueueEntryRecord


@dataclass(frozen=True, slots=True)
class GangMemberDispatchPlanRecord:
    """已提交的单个 gang 节点成员派发计划。"""

    id: str
    gang_id: str
    rank: int
    node_uuid: str
    allocation_ids: tuple[str, ...]
    runner_kind: str
    runner_plugin_id: str
    dispatch_id: str
    queue_entry_version: int
    version: int
    idempotency_key: str
    created_at: datetime
    updated_at: datetime
    created: bool

    @classmethod
    def from_dto(cls, record: object) -> "GangMemberDispatchPlanRecord":
        """严格解码成员派发计划，并重算 dispatch_id 与幂等键确认未被篡改。"""
        error_message = "GangMemberDispatchPlan 响应无效"
        if type(record) is not RecordDTO:
            raise ValueError(error_message)
        fields = record.fields
        if (
            type(record.key) is not RecordKey
            or record.relations
            or type(record.created) is not bool
            or frozenset(fields) != _GANG_MEMBER_PLAN_RESPONSE_FIELDS
        ):
            raise ValueError(error_message)
        raw_allocation_ids = fields["allocation_ids"]
        if type(raw_allocation_ids) is not list or not 1 <= len(raw_allocation_ids) <= 500:
            raise ValueError(error_message)
        allocation_ids = tuple(
            _strict_terminal_uuid(value, field_name="GangMemberDispatchPlan.allocation_id")
            for value in raw_allocation_ids
        )
        if len(allocation_ids) != len(set(allocation_ids)):
            raise ValueError(error_message)
        node_uuid = fields["node_uuid"]
        if (
            type(node_uuid) is not str
            or not node_uuid
            or node_uuid != node_uuid.strip()
            or len(node_uuid) > 64
            or any(
                character.isspace()
                or ord(character) < 32
                or ord(character) == 127
                for character in node_uuid
            )
        ):
            raise ValueError(error_message)
        try:
            node_uuid.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError(error_message) from exc
        runner_kind = fields["runner_kind"]
        if type(runner_kind) is not str or runner_kind not in ALLOWED_RUNNER_KINDS:
            raise ValueError(error_message)
        runner_plugin_id = _strict_terminal_identity(
            fields["runner_plugin_id"],
            field_name="GangMemberDispatchPlan.runner_plugin_id",
        )
        gang_id = _strict_terminal_uuid(
            fields["gang_id"],
            field_name="GangMemberDispatchPlan.gang_id",
        )
        rank = _strict_terminal_int(
            fields["rank"],
            field_name="GangMemberDispatchPlan.rank",
            minimum=0,
            maximum=499,
        )
        dispatch_id = fields["dispatch_id"]
        if (
            type(dispatch_id) is not str
            or len(dispatch_id) != 64
            or any(character not in "0123456789abcdef" for character in dispatch_id)
        ):
            raise ValueError(error_message)
        field_version = _strict_terminal_int(
            fields["version"],
            field_name="GangMemberDispatchPlan.version",
            minimum=1,
            maximum=_QUEUE_AGING_VERSION_MAX,
        )
        version = _strict_terminal_int(
            record.version,
            field_name="GangMemberDispatchPlan.version",
            minimum=1,
            maximum=_QUEUE_AGING_VERSION_MAX,
        )
        if field_version != version:
            raise ValueError(error_message)
        created_at = _strict_queue_aging_datetime(
            fields["created_at"],
            field_name="GangMemberDispatchPlan.created_at",
        )
        updated_at = _strict_queue_aging_datetime(
            fields["updated_at"],
            field_name="GangMemberDispatchPlan.updated_at",
        )
        if updated_at < created_at:
            raise ValueError(error_message)
        idempotency_key = _strict_terminal_identity(
            fields["idempotency_key"],
            field_name="GangMemberDispatchPlan.idempotency_key",
        )
        expected_dispatch_id = _gang_member_dispatch_id(
            gang_id=gang_id,
            rank=rank,
            node_uuid=node_uuid,
            allocation_ids=allocation_ids,
            runner_kind=runner_kind,
            runner_plugin_id=runner_plugin_id,
        )
        if (
            dispatch_id != expected_dispatch_id
            or idempotency_key != f"gang-member-plan:{gang_id}:{rank}"
        ):
            raise ValueError(error_message)
        return cls(
            id=_strict_terminal_uuid(record.key.id, field_name="GangMemberDispatchPlan.id"),
            gang_id=gang_id,
            rank=rank,
            node_uuid=node_uuid,
            allocation_ids=allocation_ids,
            runner_kind=runner_kind,
            runner_plugin_id=runner_plugin_id,
            dispatch_id=dispatch_id,
            queue_entry_version=_strict_terminal_int(
                fields["queue_entry_version"], field_name="GangMemberDispatchPlan.queue_entry_version",
                minimum=1, maximum=_QUEUE_AGING_VERSION_MAX,
            ),
            version=version,
            idempotency_key=idempotency_key,
            created_at=created_at,
            updated_at=updated_at,
            created=record.created,
        )


def _gang_member_dispatch_id(
    *,
    gang_id: str,
    rank: int,
    node_uuid: str,
    allocation_ids: tuple[str, ...],
    runner_kind: str,
    runner_plugin_id: str,
) -> str:
    """用长度前缀编码生成稳定且无分隔符歧义的成员派发标识。"""

    digest = sha256()
    for value in (
        "training-scheduler-gang-member-dispatch-v1",
        gang_id,
        str(rank),
        node_uuid,
        runner_kind,
        runner_plugin_id,
        *allocation_ids,
    ):
        encoded = value.encode("utf-8")
        digest.update(len(encoded).to_bytes(8, byteorder="big", signed=False))
        digest.update(encoded)
    return digest.hexdigest()


@dataclass(frozen=True)
class GangQueueAllocationPreparation:
    """同一数据事务内准备 gang、领取队列并预留全部成员 GPU。"""

    gang: GangSetRecord
    entry: QueueEntryRecord
    allocations: tuple[GpuAllocationRecord, ...]
    member_plans: tuple[GangMemberDispatchPlanRecord, ...]
    already_prepared: bool


@dataclass(frozen=True)
class QueueAllocationClaimResult:
    """原子领取队列并预留 GPU 后的冻结投影。"""

    entry: QueueEntryRecord
    allocations: tuple[GpuAllocationRecord, ...]
    already_claimed: bool


@dataclass(frozen=True)
class QueueDispatchAcknowledgeResult:
    """派发确认的已提交队列投影；replayed 表示本次为幂等重放。"""

    entry: QueueEntryRecord
    replayed: bool


@dataclass(frozen=True)
class GangCancellationResult:
    """Gang 取消的已提交数据投影与提交后 rendezvous 清理意图。"""

    gang: GangSetRecord
    members: tuple[QueueEntryRecord, ...]
    released_allocations: int
    release_rendezvous_after_commit: bool
    already_aborted: bool


@dataclass(frozen=True)
class ResourcePoolRecord:
    """GPU 资源池的不可变基础配置。"""

    id: str
    slug: str
    name: str
    description: str
    enabled: bool
    accelerator_backend: str
    vendor: str
    architecture: str
    generation: str
    sdk_family: str
    min_sdk_version: str
    min_compute_capability: str
    created_by_user_id: int | None
    version: int
    created: bool
    cpu_architecture: str = ""

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "ResourcePoolRecord":
        """从 DTO 构造资源池配置；缺少并发版本时拒绝。"""
        if record.version is None:
            raise ValueError("资源池缺少并发版本")
        return cls(
            id=str(record.key.id),
            cpu_architecture=str(record.fields.get("cpu_architecture") or ""),
            slug=str(record.fields["slug"]),
            name=str(record.fields["name"]),
            description=str(record.fields.get("description") or ""),
            enabled=bool(record.fields["enabled"]),
            accelerator_backend=str(record.fields.get("accelerator_backend") or ""),
            vendor=str(record.fields.get("vendor") or ""),
            architecture=str(record.fields.get("architecture") or ""),
            generation=str(record.fields.get("generation") or ""),
            sdk_family=str(record.fields.get("sdk_family") or ""),
            min_sdk_version=str(record.fields.get("min_sdk_version") or ""),
            min_compute_capability=str(record.fields.get("min_compute_capability") or ""),
            created_by_user_id=(
                int(record.fields["created_by_user_id"])
                if record.fields.get("created_by_user_id") is not None
                else None
            ),
            version=int(record.version),
            created=record.created,
        )


@dataclass(frozen=True)
class ResourcePoolNodeMemberRecord:
    """资源池的单个节点成员归属记录。"""

    id: int | str
    pool_id: str
    node_uuid: str
    note: str
    version: int
    include_gpus: bool = True


@dataclass(frozen=True)
class ResourcePoolDeviceMemberRecord:
    """资源池的单个加速器设备成员归属记录。"""

    id: int | str
    pool_id: str
    node_uuid: str
    accelerator_id: str
    note: str
    version: int


def _strict_management_pool_record(
    record: object,
    *,
    expected_created: bool,
    error_message: str,
) -> ResourcePoolRecord:
    """验证资源池管理路径收到的原始宿主记录。"""

    if type(record) is not RecordDTO:
        raise ValueError(error_message)
    try:
        fields = record.fields
        string_fields = (
            "slug", "name", "description", "accelerator_backend", "vendor", "architecture",
            "generation", "sdk_family", "min_sdk_version", "min_compute_capability",
        )
        _strict_record_key_identity(record.key.id, field_name="resource_pool_id")
        if type(record.version) is not int or record.version < 0:
            raise ValueError(error_message)
        if type(record.created) is not bool or record.created is not expected_created:
            raise ValueError(error_message)
        if any(type(fields[field_name]) is not str for field_name in string_fields):
            raise ValueError(error_message)
        if type(fields["enabled"]) is not bool:
            raise ValueError(error_message)
        creator = fields["created_by_user_id"]
        if creator is not None and (type(creator) is not int or creator <= 0):
            raise ValueError(error_message)
        if type(fields["version"]) is not int or fields["version"] != record.version:
            raise ValueError(error_message)
        idempotency_key = fields["idempotency_key"]
        if idempotency_key is not None and type(idempotency_key) is not str:
            raise ValueError(error_message)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(error_message) from exc
    return ResourcePoolRecord.from_dto(record)


@dataclass(frozen=True)
class GpuAllocationProjection:
    """绑定分配与设备身份的管理面只读投影。"""

    allocation: GpuAllocationRecord
    device: GpuDeviceRecord
    reserved_at: datetime


@dataclass(frozen=True)
class GpuAllocationProjectionPage:
    """单次最多 500 行快照上的稳定分页结果。"""

    items: tuple[GpuAllocationProjection, ...]
    total: int
    limit: int
    offset: int


@dataclass(frozen=True)
class ResourcePoolMembershipSnapshot:
    """资源池及已验证的成员关系，不读取或计算设备能力。"""

    pool: ResourcePoolRecord
    node_members: tuple[tuple[str, str] | tuple[str, str, bool], ...]
    device_members: tuple[tuple[str, str, str], ...]


@dataclass(frozen=True)
class ResourcePoolManagementSnapshot:
    """资源池基础记录、成员及能力展示快照。"""

    pool: ResourcePoolRecord
    node_members: tuple[tuple[str, str] | tuple[str, str, bool], ...]
    device_members: tuple[tuple[str, str, str], ...]
    sdk_versions: tuple[str, ...] = ()
    compute_capabilities: tuple[str, ...] = ()
    max_gpus_per_node: int = 0
    total_capacity: int = 0
    idle_capacity: int = 0


@dataclass(frozen=True)
class GpuDeviceStateChange:
    """单个 GPU 状态更新后的冻结事件投影。"""

    device: GpuDeviceRecord
    previous_state: str
    active_job_ids: tuple[str, ...]


@dataclass(frozen=True)
class GpuDeviceStateChangeBatch:
    """一次节点或单卡状态切换的已提交结果。"""

    node_uuid: str
    accelerator_id: str | None
    state: str
    changes: tuple[GpuDeviceStateChange, ...]


@dataclass(frozen=True)
class MaintenanceDrainDeviceSnapshot:
    """排空窗口内单卡的恢复目标状态与排空时版本，供恢复时做 CAS 校验。"""

    gpu_device_id: str
    restore_state: str
    drain_version: int


@dataclass(frozen=True)
class MaintenanceDrainLeaseRecord:
    """维护排空租约记录：窗口、节点、设备快照与恢复进度计数。"""

    id: str
    window_id: str
    node_uuid: str
    device_snapshots: tuple[MaintenanceDrainDeviceSnapshot, ...]
    status: str
    active_allocations: int
    restored_count: int
    skipped_count: int
    version: int

    @classmethod
    def from_dto(cls, record: object) -> "MaintenanceDrainLeaseRecord":
        """严格解码排空租约响应，校验字段集合、计数非负与设备快照无重复。"""
        if type(record) is not RecordDTO or type(record.key.id) is not str:
            raise ValueError("维护排空租约响应无效")
        fields = record.fields
        expected_fields = {
            "window_id", "node_uuid", "device_snapshots", "status",
            "active_allocations", "restored_count", "skipped_count", "version",
            "idempotency_key", "created_at", "updated_at",
        }
        if set(fields) != expected_fields or type(record.version) is not int:
            raise ValueError("维护排空租约字段无效")
        if type(fields["version"]) is not int or fields["version"] != record.version:
            raise ValueError("维护排空租约版本无效")
        if type(fields["window_id"]) is not str or type(fields["node_uuid"]) is not str:
            raise ValueError("维护排空租约身份无效")
        if fields["status"] not in {"draining", "drained", "restored"}:
            raise ValueError("维护排空租约状态无效")
        counters = (
            fields["active_allocations"], fields["restored_count"], fields["skipped_count"],
        )
        if any(type(value) is not int or value < 0 for value in counters):
            raise ValueError("维护排空租约计数无效")
        raw_snapshots = fields["device_snapshots"]
        if type(raw_snapshots) is not list or len(raw_snapshots) > 500:
            raise ValueError("维护排空租约设备快照无效")
        snapshots: list[MaintenanceDrainDeviceSnapshot] = []
        for raw in raw_snapshots:
            if type(raw) is not dict or set(raw) != {
                "gpu_device_id", "restore_state", "drain_version",
            }:
                raise ValueError("维护排空租约设备快照无效")
            if (
                type(raw["gpu_device_id"]) is not str
                or not raw["gpu_device_id"]
                or raw["restore_state"] != "online"
                or type(raw["drain_version"]) is not int
                or raw["drain_version"] < 0
            ):
                raise ValueError("维护排空租约设备快照无效")
            snapshots.append(MaintenanceDrainDeviceSnapshot(
                gpu_device_id=raw["gpu_device_id"],
                restore_state="online",
                drain_version=raw["drain_version"],
            ))
        if len({item.gpu_device_id for item in snapshots}) != len(snapshots):
            raise ValueError("维护排空租约设备快照重复")
        return cls(
            id=record.key.id,
            window_id=fields["window_id"],
            node_uuid=fields["node_uuid"],
            device_snapshots=tuple(snapshots),
            status=fields["status"],
            active_allocations=fields["active_allocations"],
            restored_count=fields["restored_count"],
            skipped_count=fields["skipped_count"],
            version=record.version,
        )


@dataclass(frozen=True)
class MaintenanceDrainResult:
    """排空请求的已提交结论；存在活跃负载时不排空。"""

    drained: bool
    active_workloads: int
    changed_devices: int


@dataclass(frozen=True)
class MaintenanceRestoreResult:
    """恢复请求的已提交计数：实际恢复数与因版本不符跳过的数量。"""

    restored: int
    skipped: int


@dataclass(frozen=True)
class GpuCapacitySlot:
    """一个可计入容量的在线 GPU，包含冻结反向关系得到的占用状态。"""

    id: str
    node_uuid: str
    accelerator_id: str
    vendor: str
    model: str
    total_memory_bytes: int
    busy: bool


@dataclass(frozen=True)
class ResourcePoolCapacityRecord:
    """资源池的只读容量投影；不向调用方暴露 ORM 或关系原始数据。"""

    id: str
    slug: str
    name: str
    enabled: bool
    total_capacity: int
    idle_capacity: int
    active_allocations: int


@dataclass(frozen=True)
class NodeCapacityDeviceRecord:
    """单节点 GPU 展示快照，不携带设备内部 ID。"""

    vendor: str
    model: str
    total_memory_bytes: int
    busy: bool


@dataclass(frozen=True)
class NodeCapacityRecord:
    """单节点按厂商归类的冻结 GPU 容量。"""

    node_uuid: str
    total_by_vendor: tuple[tuple[str, int], ...]
    free_by_vendor: tuple[tuple[str, int], ...]
    devices: tuple[NodeCapacityDeviceRecord, ...] = ()


@dataclass(frozen=True)
class ClusterCapacityRecord:
    """全局容量投影，所有计数都来自已声明的 GPU 反向分配关系。"""

    total_gpus_by_vendor: tuple[tuple[str, int], ...]
    free_gpus_by_vendor: tuple[tuple[str, int], ...]
    by_node: tuple[NodeCapacityRecord, ...]


class SchedulerDataRepository:
    """当前 V3 调度器切片的固定 GPU 设备访问集合。"""

    __slots__ = ("__data",)

    def __init__(self, data=None):
        """绑定 SDK 数据客户端；缺省时取当前插件运行上下文的数据面。"""
        self.__data = get_context().data if data is None else data

    def _repository(self, name: str, transaction=None):
        """取声明仓储句柄；给定事务时使用事务内句柄。"""
        return (transaction or self.__data).repository(name)

    def node_compute_usage(self) -> dict[str, ComputeResources]:
        """汇总各节点的 CPU / 内存已用量。"""
        return compute_usage(self.__data)

    def reserved_compute_nodes(self, job_id: str) -> tuple[str, ...]:
        """列出该任务已预留执行资源的节点 UUID。"""
        return tuple(
            str(row.fields["node_uuid"])
            for row in active_reservations(self.__data, DataFilter("job_id", "eq", job_id))
        )

    def reserved_compute(self, job_id: str) -> dict[str, ComputeResources]:
        """读取已经原子预留的任务规格，派发重放不得重新估算。"""
        return {
            str(row.fields["node_uuid"]): ComputeResources(int(row.fields["cpu_count"]), int(row.fields["memory_bytes"]), int(row.fields.get("storage_bytes", 0)))
            for row in active_reservations(self.__data, DataFilter("job_id", "eq", job_id))
        }

    def _acquire_job_allocation_guard(
        self,
        transaction,
        job_id: str,
    ) -> JobAllocationGuardRecord:
        """先建或读持久化任务协调行，再用 CAS 取得宿主行锁。"""

        job_text = _strict_terminal_identity(job_id, field_name="job_id")
        error_message = "JobAllocationGuard 获取结果无效"
        guards = self._repository("JobAllocationGuard", transaction)
        for attempt in range(3):
            page = guards.list(DataQuery(
                filters=(DataFilter("job_id", "eq", job_text),),
                ordering=(DataSort("job_id"), DataSort("id")),
                page=1,
                page_size=1,
            ))
            if (
                type(page) is not PageDTO
                or type(page.page) is not int
                or page.page != 1
                or type(page.page_size) is not int
                or page.page_size != 1
                or type(page.total) is not int
                or page.total not in {0, 1}
                or len(page.records) != page.total
            ):
                raise ValueError(error_message)
            if page.records:
                guard = JobAllocationGuardRecord.from_dto(page.records[0])
                if guard.job_id != job_text or guard.created is not False:
                    raise ValueError(error_message)
            else:
                if attempt > 0:
                    raise ValueError(error_message)
                guard = JobAllocationGuardRecord.from_dto(guards.create(
                    CreateRecord({"job_id": job_text}),
                    idempotency_key=f"job-allocation-guard:{job_text}",
                ))
                if guard.job_id != job_text or (guard.created and guard.version != 1):
                    raise ValueError(error_message)
            try:
                updated = JobAllocationGuardRecord.from_dto(guards.update(
                    _record_key(guard.id),
                    UpdateRecord({"job_id": job_text}),
                    expected_version=guard.version,
                ))
            except PluginConflictError as exc:
                if attempt == 2:
                    raise PluginConflictError(
                        "JobAllocationGuard CAS 冲突重试耗尽"
                    ) from exc
                continue
            if (
                updated.id != guard.id
                or updated.job_id != job_text
                or updated.version != guard.version + 1
                or updated.created is not False
                or updated.created_at != guard.created_at
                or updated.updated_at < guard.updated_at
            ):
                raise ValueError(error_message)
            return updated
        raise AssertionError("unreachable job allocation guard retry")

    @staticmethod
    def _device_values(snapshot: Mapping[str, object]) -> dict[str, object]:
        """校验设备快照字段完整并归一为可写入的取值字典。"""
        required = {
            "node_uuid", "accelerator_id", "vendor", "model", "accelerator_backend",
            "architecture", "generation", "sdk_family", "sdk_version", "compute_capability",
            "total_memory_bytes", "mig_enabled", "mig_parent_id", "mig_profile", "state",
        }
        values = dict(snapshot)
        if set(values) != required:
            raise ValueError("GPU 设备字段不完整")
        if int(values["total_memory_bytes"]) < 0:
            raise ValueError("GPU 显存不能为负数")
        if str(values["state"]) not in {"online", "offline", "drain"}:
            raise ValueError("GPU 设备状态不合法")
        return {
            name: (int(value) if name == "total_memory_bytes" else value)
            for name, value in values.items()
        }

    def get_gpu_device(self, device_id: object) -> GpuDeviceRecord | None:
        """按主键读取单个 GPU 设备；不存在时返回 None。"""
        record = self._repository("GpuDevice").get(key=_record_key(device_id))
        return GpuDeviceRecord.from_dto(record) if record is not None else None

    def list_gpu_utilization_alert_candidates(
        self,
        *,
        cutoff: datetime,
        limit: int = 500,
    ) -> tuple[GpuUtilizationAlertCandidate, ...]:
        """单页读取旧 active 分配，并一次展开其设备关系。"""
        if (
            not isinstance(cutoff, datetime)
            or cutoff.tzinfo is None
            or cutoff.utcoffset() is None
        ):
            raise ValueError("cutoff 必须是带时区的 datetime")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("GPU 告警扫描 limit 必须在 1 到 500 之间")
        page = self._repository("GpuAllocation").list(DataQuery(
            filters=(
                DataFilter("state", "eq", "active"),
                DataFilter("reserved_at", "lte", cutoff),
            ),
            ordering=(DataSort("reserved_at"), DataSort("id")),
            page=1,
            page_size=limit,
            include=(RelationPath("device"),),
        ))
        return tuple(GpuUtilizationAlertCandidate.from_dto(record) for record in page.records)

    def list_online_gpu_devices(
        self,
        *,
        node_uuid: str | None = None,
        limit: int = 5_000,
    ) -> tuple[GpuDeviceRecord, ...]:
        """列出在线 GPU 设备，可按节点过滤并按稳定顺序返回。"""
        filters = [DataFilter("state", "eq", "online")]
        if node_uuid is not None:
            filters.append(DataFilter("node_uuid", "eq", str(node_uuid)))
        records = self._list_records(
            self._repository("GpuDevice"),
            filters=tuple(filters),
            ordering=(DataSort("node_uuid"), DataSort("accelerator_id"), DataSort("id")),
            limit=self._bounded_result_limit(limit),
        )
        return tuple(GpuDeviceRecord.from_dto(record) for record in records)

    def list_gpu_devices(
        self, *, limit: int = 5_000, strict_online: bool = False,
    ) -> tuple[GpuDeviceRecord, ...]:
        """返回管理页可见的当前 GPU 目录，不按运行状态过滤。

        物理资源池管理员需要看到正在排空或离线的设备，才能恢复或调整其
        维护状态；写操作仍由 ``set_gpu_devices_state`` 的原子路径负责。
        库存管理调用 strict_online 时保留原资源池能力读取对在线设备的
        类型校验及 500 条上限，不需重复查询一次相同在线设备。
        """
        if type(strict_online) is not bool:
            raise ValueError("strict_online 必须是布尔值")

        records = self._list_records(
            self._repository("GpuDevice"),
            filters=(),
            ordering=(DataSort("node_uuid"), DataSort("accelerator_id"), DataSort("id")),
            limit=self._bounded_result_limit(limit),
        )
        if strict_online:
            online_count = sum(record.fields["state"] == "online" for record in records)
            if online_count > 500:
                raise ValueError("资源池 GPU 能力快照无效")
            return tuple(
                _strict_management_device_record(
                    record, expected_created=False, error_message="资源池 GPU 能力快照无效",
                ) if record.fields["state"] == "online"
                else GpuDeviceRecord.from_dto(record)
                for record in records
            )
        return tuple(GpuDeviceRecord.from_dto(record) for record in records)

    def save_gpu_device(self, snapshot: Mapping[str, object]) -> GpuDeviceRecord:
        """按自然键幂等落库设备：存在则 CAS 更新，不存在则带幂等键创建。"""
        values = self._device_values(snapshot)
        node_uuid = str(values["node_uuid"])
        accelerator_id = str(values["accelerator_id"])
        with self.__data.transaction() as transaction:
            repository = self._repository("GpuDevice", transaction)
            page = repository.list(DataQuery(
                filters=(
                    DataFilter("node_uuid", "eq", node_uuid),
                    DataFilter("accelerator_id", "eq", accelerator_id),
                ),
                page_size=1,
            ))
            if page.records:
                current = GpuDeviceRecord.from_dto(page.records[0])
                updated = repository.update(
                    _record_key(current.id),
                    UpdateRecord(values),
                    expected_version=current.version,
                )
                return GpuDeviceRecord.from_dto(updated)
            created = repository.create(
                CreateRecord(values),
                idempotency_key=_gpu_device_idempotency_key(node_uuid, accelerator_id),
            )
        return GpuDeviceRecord.from_dto(created)

    @staticmethod
    def _inventory_values(item: GpuInventoryItem, *, parent_id: str | None) -> dict[str, object]:
        """把盘点条目投影为写入取值；父设备 ID 由调用方先行解析后传入。"""
        return {
            "node_uuid": item.node_uuid,
            "accelerator_id": item.accelerator_id,
            "vendor": item.vendor,
            "model": item.model,
            "accelerator_backend": item.accelerator_backend,
            "architecture": item.architecture,
            "generation": item.generation,
            "sdk_family": item.sdk_family,
            "sdk_version": item.sdk_version,
            "compute_capability": item.compute_capability,
            "total_memory_bytes": item.total_memory_bytes,
            "mig_enabled": item.mig_enabled,
            "mig_parent_id": parent_id,
            "mig_profile": item.mig_profile or None,
            "state": "online",
        }

    @staticmethod
    def _inventory_page_records(
        repository,
        *,
        node_uuid: str,
    ) -> tuple[tuple[GpuDeviceRecord, RecordDTO], ...]:
        """完整读取一个节点的有界库存，并严格绑定分页元数据与顺序。"""

        error_message = "GPU 库存查询结果无效"
        decoded: list[tuple[GpuDeviceRecord, RecordDTO]] = []
        expected_total: int | None = None
        for page_number in range(1, 11):
            page = repository.list(DataQuery(
                filters=(DataFilter("node_uuid", "eq", node_uuid),),
                ordering=(DataSort("accelerator_id"), DataSort("id")),
                page=page_number,
                page_size=500,
            ))
            if (
                type(page) is not PageDTO
                or type(page.records) is not tuple
                or type(page.total) is not int
                or not 0 <= page.total <= _GPU_INVENTORY_MAX_ITEMS
                or type(page.page) is not int
                or page.page != page_number
                or type(page.page_size) is not int
                or page.page_size != 500
            ):
                raise ValueError(error_message)
            if expected_total is None:
                expected_total = page.total
            if page.total != expected_total:
                raise ValueError(error_message)
            remaining = max(expected_total - (page_number - 1) * 500, 0)
            expected_count = min(500, remaining)
            if len(page.records) != expected_count:
                raise ValueError(error_message)
            for raw_record in page.records:
                record = _strict_inventory_device_record(
                    raw_record,
                    expected_created=False,
                    error_message=error_message,
                )
                if record.node_uuid != node_uuid:
                    raise ValueError(error_message)
                decoded.append((record, raw_record))
            if len(decoded) == expected_total:
                break
        if expected_total is None or len(decoded) != expected_total:
            raise ValueError(error_message)
        ids = tuple(record.id for record, _raw in decoded)
        natural_keys = tuple(record.accelerator_id for record, _raw in decoded)
        stable = tuple(sorted(decoded, key=lambda item: (item[0].accelerator_id, item[0].id)))
        if (
            len(ids) != len(set(ids))
            or len(natural_keys) != len(set(natural_keys))
            or tuple(decoded) != stable
        ):
            raise ValueError(error_message)
        return tuple(decoded)

    @staticmethod
    def _inventory_write_result(
        raw_record: object,
        *,
        expected_values: Mapping[str, object],
        expected_created: bool,
        expected_idempotency_key: str,
        current: tuple[GpuDeviceRecord, RecordDTO] | None,
        error_message: str,
    ) -> GpuDeviceRecord:
        """绑定 inventory create/update 的身份、值、版本与未改字段。"""

        record = _strict_inventory_device_record(
            raw_record,
            expected_created=expected_created,
            error_message=error_message,
        )
        raw_fields = raw_record.fields
        created_at = _strict_inventory_datetime(
            raw_fields["created_at"],
            field_name="GpuDevice.created_at",
        )
        updated_at = _strict_inventory_datetime(
            raw_fields["updated_at"],
            field_name="GpuDevice.updated_at",
        )
        if any(raw_fields[field_name] != value for field_name, value in expected_values.items()):
            raise ValueError(error_message)
        if expected_created:
            if (
                current is not None
                or record.version != 1
                or raw_fields["idempotency_key"] != expected_idempotency_key
            ):
                raise ValueError(error_message)
            return record
        if current is None:
            raise ValueError(error_message)
        previous, previous_raw = current
        previous_fields = previous_raw.fields
        previous_created_at = _strict_inventory_datetime(
            previous_fields["created_at"],
            field_name="GpuDevice.created_at",
        )
        previous_updated_at = _strict_inventory_datetime(
            previous_fields["updated_at"],
            field_name="GpuDevice.updated_at",
        )
        if (
            record.id != previous.id
            or record.version != previous.version + 1
            or raw_fields["idempotency_key"] != previous_fields["idempotency_key"]
        ):
            raise ValueError(error_message)
        # PluginDataRepository 的 update_fields 当前不含 auto_now 字段，故允许时间相等；
        # 任何倒退或 created_at 改写仍必须回滚。
        if created_at != previous_created_at or updated_at < previous_updated_at:
            raise ValueError(error_message)
        return record

    @staticmethod
    def _inventory_changes(current: GpuDeviceRecord, values: Mapping[str, object]) -> dict[str, object]:
        """仅更新盘点确实可观测的变化；零显存不覆盖既有有效容量。"""
        desired = dict(values)
        if int(desired["total_memory_bytes"]) == 0 and current.total_memory_bytes > 0:
            desired["total_memory_bytes"] = current.total_memory_bytes
        current_values = {
            "node_uuid": current.node_uuid,
            "accelerator_id": current.accelerator_id,
            "vendor": current.vendor,
            "model": current.model,
            "accelerator_backend": current.accelerator_backend,
            "architecture": current.architecture,
            "generation": current.generation,
            "sdk_family": current.sdk_family,
            "sdk_version": current.sdk_version,
            "compute_capability": current.compute_capability,
            "total_memory_bytes": current.total_memory_bytes,
            "mig_enabled": current.mig_enabled,
            "mig_parent_id": current.mig_parent_id,
            "mig_profile": current.mig_profile,
            "state": current.state,
        }
        return {
            field_name: value
            for field_name, value in desired.items()
            if current_values[field_name] != value
        }

    def sync_gpu_inventory(
        self,
        *,
        node_uuid: str,
        items: tuple[GpuInventoryItem, ...],
        static_mode: str = "complete",
    ) -> GpuInventorySyncResult:
        """按一个节点的完整可信盘点原子同步 GPU/MIG 目录。

        空盘点等同于暂时无法发现设备，保留当前设备状态；非空盘点中未出现的
        已有设备才会被标记离线。MIG 子设备必须引用同一批次中的父设备，避免
        任意运行时关系访问或跨节点关联。
        """
        node_text = _strict_inventory_identity(
            node_uuid,
            field_name="node_uuid",
            max_characters=64,
        )
        if type(items) is not tuple:
            raise TypeError("items 必须是 tuple")
        if static_mode not in {"complete","legacy_partial","current_partial"}:
            raise ValueError("静态GPU清单模式无效")
        normalized = items
        if len(normalized) > _GPU_INVENTORY_MAX_ITEMS:
            raise ValueError("单次盘点设备数不能超过 5000")
        if not normalized:
            return GpuInventorySyncResult((), 0, 0, 0)
        by_accelerator: dict[str, GpuInventoryItem] = {}
        for item in normalized:
            if type(item) is not GpuInventoryItem:
                raise TypeError("盘点项必须是 GpuInventoryItem")
            if item.node_uuid != node_text:
                raise ValueError("盘点项节点与目标节点不一致")
            if item.accelerator_id in by_accelerator:
                raise ValueError("盘点中出现重复 GPU 标识")
            by_accelerator[item.accelerator_id] = item
        for item in normalized:
            parent_accelerator_id = item.mig_parent_accelerator_id
            if not parent_accelerator_id:
                continue
            parent = by_accelerator.get(parent_accelerator_id)
            if parent is None or parent.mig_parent_accelerator_id:
                raise ValueError("MIG 子设备父设备必须在同一盘点中且为根设备")
            if not item.mig_enabled or not parent.mig_enabled:
                raise ValueError("MIG 父设备与子设备必须启用 MIG")

        parent_items = tuple(item for item in normalized if not item.mig_parent_accelerator_id)
        child_items = tuple(item for item in normalized if item.mig_parent_accelerator_id)
        created = 0
        updated = 0
        offlined = 0
        resolved: dict[str, GpuDeviceRecord] = {}
        with self.__data.transaction() as transaction:
            repository = self._repository("GpuDevice", transaction)
            existing_rows = self._inventory_page_records(
                repository,
                node_uuid=node_text,
            )
            existing = {
                record.accelerator_id: (record, raw_record)
                for record, raw_record in existing_rows
            }
            for item in (*parent_items, *child_items):
                parent_id = (
                    resolved[item.mig_parent_accelerator_id].id
                    if item.mig_parent_accelerator_id
                    else None
                )
                values = self._inventory_values(item, parent_id=parent_id)
                current_row = existing.get(item.accelerator_id)
                if current_row is None:
                    idempotency_key = _gpu_device_idempotency_key(
                        node_text,
                        item.accelerator_id,
                    )
                    if (static_mode!="complete" and parent_id is not None
                            and (resolved[item.mig_parent_accelerator_id].state!="online"
                                 or not resolved[item.mig_parent_accelerator_id].mig_enabled)):
                        values={**values,"state":"offline"}
                    raw_record = repository.create(
                        CreateRecord(values),
                        idempotency_key=idempotency_key,
                    )
                    record = self._inventory_write_result(
                        raw_record,
                        expected_values=values,
                        expected_created=True,
                        expected_idempotency_key=idempotency_key,
                        current=None,
                        error_message="GPU 库存创建结果无效",
                    )
                    created += 1
                else:
                    current, _current_raw = current_row
                    if static_mode == "legacy_partial":
                        # 无同代证明的旧节点上报仅可补充缺失条目；不改变已知布局或状态。
                        resolved[item.accelerator_id]=current
                        continue
                    if static_mode == "current_partial":
                        # 仅可信同代、相同已知拓扑的设备可恢复系统 offline。
                        # 不能证明完整布局时不修改既有拓扑或覆盖人工排空。
                        if (current.mig_enabled != item.mig_enabled or current.mig_parent_id != parent_id
                                or current.mig_profile != (item.mig_profile or None)):
                            resolved[item.accelerator_id]=current
                            continue
                        previous=_inventory_record_values(current)
                        filled=dict(previous)
                        for field in ("vendor","model","accelerator_backend","architecture","generation",
                                      "sdk_family","sdk_version","compute_capability"):
                            if str(previous[field] or "").casefold() in {"","unknown"} and values[field]:
                                filled[field]=values[field]
                        if current.total_memory_bytes==0 and item.total_memory_bytes>0:
                            filled["total_memory_bytes"]=item.total_memory_bytes
                        if (current.state=="offline" and (parent_id is None or
                                resolved[item.mig_parent_accelerator_id].state=="online")):
                            filled["state"]="online"
                        values=filled
                    if current.state == "drain":
                        values = {**values, "state": "drain"}
                    changes = self._inventory_changes(current, values)
                    if changes:
                        raw_record = repository.update(
                            RecordKey(current.id),
                            UpdateRecord(changes),
                            expected_version=current.version,
                        )
                        expected_values = {
                            **_inventory_record_values(current),
                            **changes,
                        }
                        record = self._inventory_write_result(
                            raw_record,
                            expected_values=expected_values,
                            expected_created=False,
                            expected_idempotency_key=str(
                                current_row[1].fields["idempotency_key"] or ""
                            ),
                            current=current_row,
                            error_message="GPU 库存更新结果无效",
                        )
                        updated += 1
                    else:
                        record = current
                resolved[item.accelerator_id] = record
            for accelerator_id, current_row in existing.items():
                current, _current_raw = current_row
                if (
                    static_mode!="complete" or accelerator_id in by_accelerator
                    or current.state in {"offline", "drain"}
                ):
                    continue
                raw_record = repository.update(
                    RecordKey(current.id),
                    UpdateRecord({"state": "offline"}),
                    expected_version=current.version,
                )
                self._inventory_write_result(
                    raw_record,
                    expected_values={
                        **_inventory_record_values(current),
                        "state": "offline",
                    },
                    expected_created=False,
                    expected_idempotency_key=str(
                        current_row[1].fields["idempotency_key"] or ""
                    ),
                    current=current_row,
                    error_message="GPU 库存离线更新结果无效",
                )
                offlined += 1
        return GpuInventorySyncResult(
            devices=tuple(resolved[item.accelerator_id] for item in normalized),
            created=created,
            updated=updated,
            offlined=offlined,
        )

    def merge_observed_gpu_inventory(
        self, *, node_uuid: str, items: tuple[NodeAcceleratorObservation, ...],
    ) -> ObservedGpuInventoryMergeResult:
        """合并现连接的部分设备观测；完整拓扑和设备状态仍由静态清单决定。"""
        node_text = _strict_inventory_identity(node_uuid, field_name="node_uuid", max_characters=64)
        if type(items) is not tuple or len(items)>128:
            raise ValueError("GPU 实时观测批次无效")
        if not items:
            return ObservedGpuInventoryMergeResult(0,0,0)
        seen=set()
        for item in items:
            if type(item) is not NodeAcceleratorObservation:
                raise TypeError("实时 GPU 观测项类型无效")
            _strict_inventory_identity(item.accelerator_id,field_name="accelerator_id",max_characters=128)
            if item.accelerator_id.casefold() in seen:
                raise ValueError("实时 GPU 标识重复")
            seen.add(item.accelerator_id.casefold())
            if item.identity_kind not in {"uuid","reported_id","index_alias"} or item.kind not in {"GPU","DCU","NPU","MPS"}:
                raise ValueError("实时 GPU 身份类型无效")
            _strict_inventory_text(item.vendor,field_name="vendor",max_characters=32,max_utf8_bytes=128,allow_empty=False)
            if item.model is not None:
                _strict_inventory_text(item.model,field_name="model",max_characters=128,max_utf8_bytes=512,allow_empty=False)
            if item.total_memory_bytes is not None and (type(item.total_memory_bytes) is not int
                    or not 0<item.total_memory_bytes<=2**63-1):
                raise ValueError("实时 GPU 显存无效")
            if item.reported_index is not None and (type(item.reported_index) is not int
                    or not 0<=item.reported_index<=65_535):
                raise ValueError("实时 GPU 上报索引无效")
        matched=updated=deferred=0
        with self.__data.transaction() as transaction:
            repository=self._repository("GpuDevice",transaction)
            existing={record.accelerator_id:(record,raw) for record,raw in self._inventory_page_records(
                repository,node_uuid=node_text)}
            for item in items:
                current_row=existing.get(item.accelerator_id)
                # 仅实时出现或合成索引的设备没有静态MIG/SDK证据，不能新建可调度行。
                if item.identity_kind=="index_alias" or current_row is None:
                    deferred+=1
                    continue
                current,current_raw=current_row
                if current.mig_parent_id is not None or (
                    current.vendor.casefold() not in {"unknown",item.vendor.casefold()}):
                    deferred+=1
                    continue
                matched+=1
                changes={}
                if current.vendor.casefold()=="unknown" and item.vendor.casefold()!="unknown":
                    changes["vendor"]=item.vendor
                if current.model.casefold() in {"","unknown"} and item.model and item.model.casefold()!="unknown":
                    changes["model"]=item.model
                if current.total_memory_bytes==0 and item.total_memory_bytes is not None:
                    changes["total_memory_bytes"]=item.total_memory_bytes
                if not changes:
                    continue
                raw=repository.update(RecordKey(current.id),UpdateRecord(changes),expected_version=current.version)
                self._inventory_write_result(raw,expected_values={**_inventory_record_values(current),**changes},
                    expected_created=False,expected_idempotency_key=str(current_raw.fields["idempotency_key"] or ""),
                    current=current_row,error_message="实时 GPU 增量合并结果无效")
                updated+=1
        return ObservedGpuInventoryMergeResult(matched,updated,deferred)

    def mark_node_offline(self, node_uuid: str) -> int:
        """把指定节点下所有在线设备在同一事务内逐条 CAS 置为离线。

        单节点在线设备数超过 500 时直接拒绝，避免无界批量写。

        Args:
            node_uuid: 目标节点 UUID。

        Returns:
            实际置为离线的设备数量。

        Raises:
            ValueError: 节点标识非法、分页结果不自洽或设备数超限。
        """
        node_text = _strict_inventory_identity(
            node_uuid,
            field_name="node_uuid",
            max_characters=64,
        )
        with self.__data.transaction() as transaction:
            repository = self._repository("GpuDevice", transaction)
            page = repository.list(DataQuery(
                filters=(
                    DataFilter("node_uuid", "eq", node_text),
                    DataFilter("state", "eq", "online"),
                ),
                ordering=(DataSort("accelerator_id"), DataSort("id")),
                page=1,
                page_size=_GPU_INVENTORY_OFFLINE_LIMIT,
            ))
            error_message = "GPU 离线查询结果无效"
            if type(page) is PageDTO and type(page.total) is int and page.total > 500:
                raise ValueError("GPU 离线单节点在线设备数不能超过 500")
            if (
                type(page) is not PageDTO
                or type(page.records) is not tuple
                or type(page.total) is not int
                or not 0 <= page.total <= _GPU_INVENTORY_OFFLINE_LIMIT
                or type(page.page) is not int
                or page.page != 1
                or type(page.page_size) is not int
                or page.page_size != _GPU_INVENTORY_OFFLINE_LIMIT
                or len(page.records) != page.total
            ):
                raise ValueError(error_message)
            current_rows: list[tuple[GpuDeviceRecord, RecordDTO]] = []
            for raw_record in page.records:
                current = _strict_inventory_device_record(
                    raw_record,
                    expected_created=False,
                    error_message=error_message,
                )
                if current.node_uuid != node_text or current.state != "online":
                    raise ValueError(error_message)
                current_rows.append((current, raw_record))
            ids = tuple(current.id for current, _raw in current_rows)
            natural_keys = tuple(
                current.accelerator_id for current, _raw in current_rows
            )
            stable = tuple(sorted(
                current_rows,
                key=lambda item: (item[0].accelerator_id, item[0].id),
            ))
            if (
                len(ids) != len(set(ids))
                or len(natural_keys) != len(set(natural_keys))
                or tuple(current_rows) != stable
            ):
                raise ValueError(error_message)
            for current_row in current_rows:
                current, raw_current = current_row
                raw_updated = repository.update(
                    RecordKey(current.id),
                    UpdateRecord({"state": "offline"}),
                    expected_version=current.version,
                )
                self._inventory_write_result(
                    raw_updated,
                    expected_values={
                        **_inventory_record_values(current),
                        "state": "offline",
                    },
                    expected_created=False,
                    expected_idempotency_key=str(
                        raw_current.fields["idempotency_key"] or ""
                    ),
                    current=current_row,
                    error_message="GPU 离线更新结果无效",
                )
        return len(current_rows)

    def mark_devices_outside_online_nodes(
        self,
        online_node_uuids: tuple[str, ...],
        *,
        limit: int = 5_000,
    ) -> int:
        """将不再属于宿主在线节点集合的在线设备安全地下线。"""
        allowed = {
            self._canonical_node_uuid(str(node_uuid))
            for node_uuid in online_node_uuids
            if str(node_uuid).strip()
        }
        records = self._list_records(
            self._repository("GpuDevice"),
            filters=(DataFilter("state", "eq", "online"),),
            ordering=(DataSort("node_uuid"), DataSort("accelerator_id"), DataSort("id")),
            limit=self._bounded_result_limit(limit),
        )
        stale = tuple(
            GpuDeviceRecord.from_dto(record)
            for record in records
            if self._canonical_node_uuid(str(record.fields["node_uuid"])) not in allowed
        )
        if not stale:
            return 0
        with self.__data.transaction() as transaction:
            repository = self._repository("GpuDevice", transaction)
            for device in stale:
                repository.update(
                    _record_key(device.id),
                    UpdateRecord({"state": "offline"}),
                    expected_version=device.version,
                )
        return len(stale)

    def set_gpu_device_state(self, device_id: object, *, state: str) -> GpuDeviceRecord:
        """按主键切换单个设备状态；状态已相同时幂等返回，不产生写入。"""
        state_text = str(state).strip()
        if state_text not in {"online", "offline", "drain"}:
            raise ValueError("GPU 设备状态不合法")
        with self.__data.transaction() as transaction:
            repository = self._repository("GpuDevice", transaction)
            record = repository.get(key=_record_key(device_id))
            if record is None:
                raise LookupError("GPU 设备不存在")
            device = GpuDeviceRecord.from_dto(record)
            if device.state == state_text:
                return device
            updated = repository.update(
                _record_key(device.id),
                UpdateRecord({"state": state_text}),
                expected_version=device.version,
            )
        return GpuDeviceRecord.from_dto(updated)

    def set_gpu_devices_state(
        self,
        *,
        node_uuid: str,
        accelerator_id: str | None,
        state: str,
    ) -> GpuDeviceStateChangeBatch:
        """原子切换节点或单卡状态并冻结活跃任务关系。"""

        node_text = _strict_node_uuid(node_uuid)
        accelerator_text = None if accelerator_id is None else accelerator_id
        if (
            accelerator_id is not None
            and (
                type(accelerator_text) is not str
                or accelerator_text != accelerator_text.strip()
                or not accelerator_text
                or len(accelerator_text) > 128
                or any(
                    character.isspace()
                    or ord(character) < 32
                    or ord(character) == 127
                    for character in accelerator_text
                )
            )
        ):
            raise ValueError("GPU accelerator_id 无效")
        if type(state) is not str or state not in {"online", "offline", "drain"}:
            raise ValueError("GPU 设备状态不合法")
        filters = [DataFilter("node_uuid", "eq", node_text)]
        if accelerator_text is not None:
            filters.append(DataFilter("accelerator_id", "eq", accelerator_text))
        with self.__data.transaction() as transaction:
            devices = self._repository("GpuDevice", transaction)
            page = self._strict_single_page(
                devices.list(DataQuery(
                    filters=tuple(filters),
                    ordering=(DataSort("accelerator_id"), DataSort("id")),
                    page=1,
                    page_size=500,
                )),
                page_size=500,
                maximum_total=500,
                error_message="GPU 状态目标分页无效",
            )
            if not page.records:
                raise LookupError("GPU 状态目标不存在")
            current_devices: list[GpuDeviceRecord] = []
            for record in page.records:
                try:
                    current = _strict_management_device_record(
                        record,
                        expected_created=False,
                        error_message="GPU 状态目标身份无效",
                    )
                    if (
                        current.node_uuid != node_text
                        or (
                            accelerator_text is not None
                            and current.accelerator_id != accelerator_text
                        )
                    ):
                        raise ValueError("GPU 状态目标身份无效")
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError("GPU 状态目标无效") from exc
                current_devices.append(current)
            if len({device.id for device in current_devices}) != len(current_devices):
                raise ValueError("GPU 状态目标身份重复")
            expected_device_order = tuple(
                sorted(
                    current_devices,
                    key=lambda item: (item.accelerator_id, item.id),
                )
            )
            if tuple(current_devices) != expected_device_order:
                raise ValueError("GPU 状态目标排序无效")

            selected_device_ids = tuple(device.id for device in current_devices)
            allocations = self._repository("GpuAllocation", transaction)
            allocation_page = self._strict_single_page(
                allocations.list(DataQuery(
                    filters=(
                        DataFilter("gpu_device", "in", selected_device_ids),
                        DataFilter("state", "in", ("reserved", "active")),
                    ),
                    ordering=(DataSort("id"),),
                    page=1,
                    page_size=500,
                )),
                page_size=500,
                maximum_total=500,
                error_message="GPU 活跃分配分页无效",
            )
            active_job_ids_by_device: dict[str, list[str]] = {
                device_id: [] for device_id in selected_device_ids
            }
            allocation_ids: list[str] = []
            for raw_allocation in allocation_page.records:
                try:
                    allocation = GpuAllocationRecord.from_dto(raw_allocation)
                    if (
                        raw_allocation.created is not False
                        or type(raw_allocation.key.id) is not str
                        or type(raw_allocation.version) is not int
                        or type(raw_allocation.fields["version"]) is not int
                        or raw_allocation.fields["version"] != raw_allocation.version
                        or allocation.gpu_device_id not in active_job_ids_by_device
                        or allocation.state not in {"reserved", "active"}
                        or allocation.released_at is not None
                    ):
                        raise ValueError("GPU 活跃分配身份无效")
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError("GPU 活跃分配无效") from exc
                allocation_ids.append(allocation.id)
                active_job_ids_by_device[allocation.gpu_device_id].append(allocation.job_id)
            if (
                len(allocation_ids) != len(set(allocation_ids))
                or allocation_ids != sorted(allocation_ids)
            ):
                raise ValueError("GPU 活跃分配身份或排序无效")

            changes: list[GpuDeviceStateChange] = []
            for current in current_devices:
                active_job_ids = tuple(sorted(set(active_job_ids_by_device[current.id])))
                raw_updated = devices.update(
                    _record_key(current.id),
                    UpdateRecord({"state": state}),
                    expected_version=current.version,
                )
                try:
                    updated = _strict_management_device_record(
                        raw_updated,
                        expected_created=False,
                        error_message="GPU 状态更新结果无效",
                    )
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError("GPU 状态更新结果无效") from exc
                if (
                    updated.id != current.id
                    or updated.node_uuid != current.node_uuid
                    or updated.accelerator_id != current.accelerator_id
                    or updated.vendor != current.vendor
                    or updated.model != current.model
                    or updated.accelerator_backend != current.accelerator_backend
                    or updated.architecture != current.architecture
                    or updated.generation != current.generation
                    or updated.sdk_family != current.sdk_family
                    or updated.sdk_version != current.sdk_version
                    or updated.compute_capability != current.compute_capability
                    or updated.total_memory_bytes != current.total_memory_bytes
                    or updated.mig_enabled != current.mig_enabled
                    or updated.mig_parent_id != current.mig_parent_id
                    or updated.mig_profile != current.mig_profile
                    or updated.state != state
                    or updated.version != current.version + 1
                ):
                    raise ValueError("GPU 状态更新结果无效")
                changes.append(GpuDeviceStateChange(
                    device=updated,
                    previous_state=current.state,
                    active_job_ids=active_job_ids,
                ))
            result = GpuDeviceStateChangeBatch(
                node_uuid=node_text,
                accelerator_id=accelerator_text,
                state=state,
                changes=tuple(changes),
            )
        return result

    @staticmethod
    def _validate_maintenance_device_update(
        raw_updated: object,
        current: GpuDeviceRecord,
        *,
        state: str,
    ) -> GpuDeviceRecord:
        """校验维护排空的设备更新结果：除状态与版本外所有身份字段必须原样不变。"""
        updated = _strict_management_device_record(
            raw_updated,
            expected_created=False,
            error_message="维护排空 GPU 更新结果无效",
        )
        if (
            updated.id != current.id
            or updated.node_uuid != current.node_uuid
            or updated.accelerator_id != current.accelerator_id
            or updated.vendor != current.vendor
            or updated.model != current.model
            or updated.accelerator_backend != current.accelerator_backend
            or updated.architecture != current.architecture
            or updated.generation != current.generation
            or updated.sdk_family != current.sdk_family
            or updated.sdk_version != current.sdk_version
            or updated.compute_capability != current.compute_capability
            or updated.total_memory_bytes != current.total_memory_bytes
            or updated.mig_enabled != current.mig_enabled
            or updated.mig_parent_id != current.mig_parent_id
            or updated.mig_profile != current.mig_profile
            or updated.state != state
            or updated.version != current.version + 1
        ):
            raise ValueError("维护排空 GPU 更新结果无效")
        return updated

    def _maintenance_devices_and_active_count(
        self,
        transaction,
        node_uuid: str,
    ) -> tuple[tuple[GpuDeviceRecord, ...], int]:
        """在事务内读取节点全部设备及其上的 reserved/active 分配数量。

        Args:
            transaction: 当前数据事务。
            node_uuid: 目标节点 UUID。

        Returns:
            (设备记录元组, 活跃分配数量)；节点无设备时返回空元组与 0。

        Raises:
            ValueError: 分页结果不自洽、设备身份重复或分配响应非法。
        """
        devices = self._repository("GpuDevice", transaction)
        page = self._strict_single_page(
            devices.list(DataQuery(
                filters=(DataFilter("node_uuid", "eq", node_uuid),),
                ordering=(DataSort("accelerator_id"), DataSort("id")),
                page=1,
                page_size=500,
            )),
            page_size=500,
            maximum_total=500,
            error_message="维护排空 GPU 分页无效",
        )
        parsed: list[GpuDeviceRecord] = []
        for raw in page.records:
            device = _strict_management_device_record(
                raw,
                expected_created=False,
                error_message="维护排空 GPU 响应无效",
            )
            if device.node_uuid != node_uuid:
                raise ValueError("维护排空 GPU 节点身份无效")
            parsed.append(device)
        if len({device.id for device in parsed}) != len(parsed):
            raise ValueError("维护排空 GPU 身份重复")
        if not parsed:
            return (), 0
        allocations = self._repository("GpuAllocation", transaction)
        allocation_page = self._strict_single_page(
            allocations.list(DataQuery(
                filters=(
                    DataFilter("gpu_device", "in", tuple(device.id for device in parsed)),
                    DataFilter("state", "in", ("reserved", "active")),
                ),
                ordering=(DataSort("id"),),
                page=1,
                page_size=500,
            )),
            page_size=500,
            maximum_total=500,
            error_message="维护排空活跃分配分页无效",
        )
        device_ids = {device.id for device in parsed}
        allocation_ids: list[str] = []
        for raw in allocation_page.records:
            allocation = GpuAllocationRecord.from_dto(raw)
            if (
                type(raw) is not RecordDTO
                or raw.created is not False
                or allocation.gpu_device_id not in device_ids
                or allocation.state not in {"reserved", "active"}
            ):
                raise ValueError("维护排空活跃分配响应无效")
            allocation_ids.append(allocation.id)
        if len(allocation_ids) != len(set(allocation_ids)):
            raise ValueError("维护排空活跃分配身份重复")
        return tuple(parsed), len(allocation_ids)

    def maintenance_precheck(self, *, node_uuid: str) -> int:
        """排空前置检查：返回该节点上仍在占用设备的活跃工作负载数量。"""
        node_text = _strict_node_uuid(node_uuid)
        with self.__data.transaction() as transaction:
            _, active = self._maintenance_devices_and_active_count(transaction, node_text)
        return active

    def request_maintenance_drain(
        self,
        *,
        window_id: str,
        node_uuid: str,
    ) -> MaintenanceDrainResult:
        """按维护窗口发起排空：把在线设备置为 drain 并记录恢复快照。

        窗口已存在租约时只刷新活跃分配数与状态，不重复改动设备，
        因此可安全重放；租约以 window_id 构造幂等键避免重复建单。

        Args:
            window_id: 维护窗口 ID，同时充当排空租约的幂等键来源。
            node_uuid: 目标节点 UUID。

        Returns:
            排空结论；drained 为真表示该节点已无活跃负载。
        """
        window_text = str(UUID(str(window_id))).lower()
        node_text = _strict_node_uuid(node_uuid)
        with self.__data.transaction() as transaction:
            leases = self._repository("MaintenanceDrainLease", transaction)
            lease_page = self._strict_single_page(
                leases.list(DataQuery(
                    filters=(DataFilter("window_id", "eq", window_text),),
                    ordering=(DataSort("id"),),
                    page=1,
                    page_size=1,
                )),
                page_size=1,
                maximum_total=1,
                error_message="维护排空租约分页无效",
            )
            devices, active = self._maintenance_devices_and_active_count(transaction, node_text)
            if lease_page.records:
                lease = MaintenanceDrainLeaseRecord.from_dto(lease_page.records[0])
                if lease.window_id != window_text or lease.node_uuid != node_text:
                    raise ValueError("maintenance lease node mismatch")
                status = "drained" if active == 0 else "draining"
                if lease.active_allocations != active or lease.status != status:
                    raw_lease = leases.update(
                        _record_key(lease.id),
                        UpdateRecord({"active_allocations": active, "status": status}),
                        expected_version=lease.version,
                    )
                    lease = MaintenanceDrainLeaseRecord.from_dto(raw_lease)
                return MaintenanceDrainResult(
                    drained=active == 0,
                    active_workloads=active,
                    changed_devices=len(lease.device_snapshots),
                )

            raw_lease = leases.create(
                CreateRecord({
                    "window_id": window_text,
                    "node_uuid": node_text,
                    "device_snapshots": [],
                    "status": "draining",
                    "active_allocations": 0,
                    "restored_count": 0,
                    "skipped_count": 0,
                }),
                idempotency_key=f"maintenance-drain:{window_text}",
            )
            lease = MaintenanceDrainLeaseRecord.from_dto(raw_lease)
            if lease.window_id != window_text or lease.node_uuid != node_text:
                raise ValueError("维护排空租约创建身份无效")
            device_repository = self._repository("GpuDevice", transaction)
            snapshots: list[dict[str, object]] = []
            for current in devices:
                if current.state != "online":
                    continue
                raw_updated = device_repository.update(
                    _record_key(current.id),
                    UpdateRecord({"state": "drain"}),
                    expected_version=current.version,
                )
                updated = self._validate_maintenance_device_update(
                    raw_updated,
                    current,
                    state="drain",
                )
                snapshots.append({
                    "gpu_device_id": updated.id,
                    "restore_state": "online",
                    "drain_version": updated.version,
                })
            status = "drained" if active == 0 else "draining"
            raw_committed = leases.update(
                _record_key(lease.id),
                UpdateRecord({
                    "device_snapshots": snapshots,
                    "active_allocations": active,
                    "status": status,
                }),
                expected_version=lease.version,
            )
            committed = MaintenanceDrainLeaseRecord.from_dto(raw_committed)
            if len(committed.device_snapshots) != len(snapshots):
                raise ValueError("维护排空租约快照写入无效")
            return MaintenanceDrainResult(
                drained=active == 0,
                active_workloads=active,
                changed_devices=len(committed.device_snapshots),
            )

    def restore_maintenance_drain(
        self,
        *,
        window_id: str,
        node_uuid: str,
    ) -> MaintenanceRestoreResult:
        """按排空快照把设备恢复为 online，并以 drain 版本做 CAS 防止误恢复。

        设备缺失、状态不是 drain 或版本与快照不符时计入 skipped 而不中断，
        保证部分失败下其余设备仍能恢复；租约已 restored 时直接重放结论。

        Args:
            window_id: 维护窗口 ID。
            node_uuid: 目标节点 UUID，必须与租约记录一致。

        Returns:
            实际恢复数与跳过数。

        Raises:
            LookupError: 窗口租约不存在或归属节点不匹配。
        """
        window_text = str(UUID(str(window_id))).lower()
        node_text = _strict_node_uuid(node_uuid)
        with self.__data.transaction() as transaction:
            leases = self._repository("MaintenanceDrainLease", transaction)
            page = self._strict_single_page(
                leases.list(DataQuery(
                    filters=(DataFilter("window_id", "eq", window_text),),
                    ordering=(DataSort("id"),),
                    page=1,
                    page_size=1,
                )),
                page_size=1,
                maximum_total=1,
                error_message="维护排空租约分页无效",
            )
            if not page.records:
                return MaintenanceRestoreResult(restored=0, skipped=0)
            lease = MaintenanceDrainLeaseRecord.from_dto(page.records[0])
            if lease.node_uuid != node_text:
                raise LookupError("maintenance_drain_lease_not_found")
            if lease.status == "restored":
                return MaintenanceRestoreResult(
                    restored=lease.restored_count,
                    skipped=lease.skipped_count,
                )
            devices = self._repository("GpuDevice", transaction)
            restored = 0
            skipped = 0
            for snapshot in lease.device_snapshots:
                raw_current = devices.get(key=_record_key(snapshot.gpu_device_id))
                if raw_current is None:
                    skipped += 1
                    continue
                current = _strict_management_device_record(
                    raw_current,
                    expected_created=False,
                    error_message="维护恢复 GPU 响应无效",
                )
                if (
                    current.node_uuid != node_text
                    or current.state != "drain"
                    or current.version != snapshot.drain_version
                ):
                    skipped += 1
                    continue
                raw_updated = devices.update(
                    _record_key(current.id),
                    UpdateRecord({"state": "online"}),
                    expected_version=current.version,
                )
                self._validate_maintenance_device_update(
                    raw_updated,
                    current,
                    state="online",
                )
                restored += 1
            raw_restored = leases.update(
                _record_key(lease.id),
                UpdateRecord({
                    "status": "restored",
                    "restored_count": restored,
                    "skipped_count": skipped,
                }),
                expected_version=lease.version,
            )
            committed = MaintenanceDrainLeaseRecord.from_dto(raw_restored)
            if committed.restored_count != restored or committed.skipped_count != skipped:
                raise ValueError("维护恢复租约结果无效")
            return MaintenanceRestoreResult(restored=restored, skipped=skipped)

    def maintenance_drain_status(
        self,
        *,
        window_id: str,
        node_uuid: str,
    ) -> MaintenanceDrainResult | None:
        """查询排空进度并按最新活跃分配数刷新租约状态。

        Args:
            window_id: 维护窗口 ID。
            node_uuid: 目标节点 UUID。

        Returns:
            排空结论；窗口不存在或节点不匹配时返回 None。
        """
        window_text = str(UUID(str(window_id))).lower()
        node_text = _strict_node_uuid(node_uuid)
        with self.__data.transaction() as transaction:
            leases = self._repository("MaintenanceDrainLease", transaction)
            page = self._strict_single_page(
                leases.list(DataQuery(
                    filters=(DataFilter("window_id", "eq", window_text),),
                    ordering=(DataSort("id"),),
                    page=1,
                    page_size=1,
                )),
                page_size=1,
                maximum_total=1,
                error_message="维护排空租约分页无效",
            )
            if not page.records:
                return None
            lease = MaintenanceDrainLeaseRecord.from_dto(page.records[0])
            if lease.node_uuid != node_text:
                return None
            _, active = self._maintenance_devices_and_active_count(transaction, node_text)
            status = "drained" if active == 0 else "draining"
            if lease.active_allocations != active or lease.status != status:
                raw_updated = leases.update(
                    _record_key(lease.id),
                    UpdateRecord({"active_allocations": active, "status": status}),
                    expected_version=lease.version,
                )
                lease = MaintenanceDrainLeaseRecord.from_dto(raw_updated)
            return MaintenanceDrainResult(
                drained=active == 0,
                active_workloads=active,
                changed_devices=len(lease.device_snapshots),
            )

    def enqueue_queue_entry(self, *, job_id: str, priority: int) -> QueueEntryRecord:
        """为任务入队；已存在队列条目时直接返回既有条目，不重复建单。

        入队前先取得任务分配协调行，使同任务的并发入队被串行化。
        """
        job_text = str(job_id).strip()
        if not job_text:
            raise ValueError("任务 ID 不能为空")
        with self.__data.transaction() as transaction:
            self._acquire_job_allocation_guard(transaction, job_text)
            repository = self._repository("QueueEntry", transaction)
            page = repository.list(DataQuery(
                filters=(DataFilter("job_id", "eq", job_text),),
                page_size=1,
            ))
            if page.records:
                return QueueEntryRecord.from_dto(page.records[0])
            created = repository.create(
                CreateRecord({
                    "job_id": job_text,
                    "priority": int(priority),
                    "submitted_at": datetime.now(timezone.utc),
                    "state": "waiting",
                    "attempts": 0,
                    "last_error": "",
                    "state_changed_at": None,
                    "gang_id": None,
                }),
                idempotency_key=f"queue-entry:{job_text}",
            )
        return QueueEntryRecord.from_dto(created)

    def upsert_submitted_queue_entry(self, *, job_id: str, priority: int) -> QueueEntryRecord:
        """按训练提交事件创建或回填队列投影，保留原始提交时间。"""
        job_text = str(job_id).strip()
        if not job_text:
            raise ValueError("任务 ID 不能为空")
        priority_value = int(priority)
        now = datetime.now(timezone.utc)
        with self.__data.transaction() as transaction:
            self._acquire_job_allocation_guard(transaction, job_text)
            repository = self._repository("QueueEntry", transaction)
            page = repository.list(DataQuery(
                filters=(DataFilter("job_id", "eq", job_text),),
                page_size=1,
            ))
            if not page.records:
                created = repository.create(
                    CreateRecord({
                        "job_id": job_text,
                        "priority": priority_value,
                        "submitted_at": now,
                        "state": "waiting",
                        "attempts": 0,
                        "last_error": "",
                        "state_changed_at": now,
                        "gang_id": None,
                    }),
                    idempotency_key=f"queue-entry:{job_text}",
                )
                return QueueEntryRecord.from_dto(created)
            record = page.records[0]
            entry = QueueEntryRecord.from_dto(record)
            if entry.state != "waiting":
                return entry
            changes: dict[str, object] = {}
            if entry.priority != priority_value:
                changes["priority"] = priority_value
            if entry.state == "waiting" and record.fields.get("state_changed_at") is None:
                changes["state_changed_at"] = now
            if not changes:
                return entry
            updated = repository.update(
                _record_key(entry.id),
                UpdateRecord(changes),
                expected_version=entry.version,
            )
        return QueueEntryRecord.from_dto(updated)

    def record_capacity_wait(self, candidate: SingleEntryDispatchCandidate, reason: str) -> None:
        """记录一次容量等待原因；仅在首次等待且未被他人推进时写入。

        已重试过、已有非容量类错误或原因相同的情况直接跳过；CAS 冲突说明
        队列已被其他路径推进，同样静默放弃。
        """
        if candidate.state != "waiting" or candidate.attempts or candidate.last_error == reason:
            return
        if candidate.last_error and not candidate.last_error.startswith(("capacity:", "preparation:")):
            return
        try:
            self._repository("QueueEntry").update(
                _record_key(candidate.id), UpdateRecord({"last_error": reason}),
                expected_version=candidate.version,
            )
        except PluginConflictError:
            return

    def claim_queue_entry(self, entry_id: object) -> QueueEntryRecord:
        """领取队列条目：置为 allocating 并递增尝试次数，仅接受 waiting 状态。"""
        with self.__data.transaction() as transaction:
            repository = self._repository("QueueEntry", transaction)
            record = repository.get(key=_record_key(entry_id))
            if record is None:
                raise LookupError("队列条目不存在")
            entry = QueueEntryRecord.from_dto(record)
            if entry.state != "waiting":
                raise ValueError("队列条目当前不可领取")
            updated = repository.update(
                _record_key(entry.id),
                UpdateRecord({"state": "allocating", "attempts": entry.attempts + 1}),
                expected_version=entry.version,
            )
        return QueueEntryRecord.from_dto(updated)

    def claim_queue_entry_and_reserve_gpu_allocations(
        self,
        *,
        entry_id: object,
        job_id: str,
        selections: tuple[GpuAllocationSelection, ...],
        expected_entry_state: str | None = None,
        expected_entry_version: int | None = None,
        expected_replay_allocations: tuple[GpuAllocationRecord, ...] | None = None,
        node_uuid: str | None = None,
        compute: ComputePlacement | None = None,
    ) -> QueueAllocationClaimResult:
        """以设备版本快照原子领取队列并预留 GPU。

        设备选择在服务层完成，但本方法会在同一数据事务内复核每张设备的版本、
        在线状态和 MIG 形态；任一复核或分配冲突失败时，队列状态不会残留为
        ``allocating``，也不会产生部分 GPU 分配。

        CPU 任务（``selections`` 为空）不占设备，必须显式传入 ``node_uuid``
        作为派发节点归属；GPU 领取则禁止显式节点（节点由设备归属推导）。
        """
        entry_text = _strict_terminal_identity(entry_id, field_name="entry_id")
        job_text = _strict_terminal_identity(job_id, field_name="job_id")
        if type(selections) is not tuple:
            raise TypeError("GPU 选择必须是 tuple")
        requested = selections
        if not 0 <= len(requested) <= 500:
            raise ValueError("队列 GPU 预留参数无效")
        if (len(requested) == 0) != (node_uuid is not None):
            raise ValueError("CPU 零分配领取必须提供节点，GPU 领取禁止显式节点")
        if node_uuid is not None:
            _strict_terminal_identity(node_uuid, field_name="cpu node_uuid")
        if any(type(item) is not GpuAllocationSelection for item in requested):
            raise TypeError("GPU 选择必须是 GpuAllocationSelection")
        if (expected_entry_state is None) != (expected_entry_version is None):
            raise ValueError("候选 state/version 必须同时提供")
        if expected_entry_state is not None:
            if (
                type(expected_entry_state) is not str
                or expected_entry_state not in {"waiting", "allocating"}
            ):
                raise ValueError("候选 state 无效")
            _strict_terminal_int(
                expected_entry_version,
                field_name="候选 version",
                minimum=1,
                maximum=_QUEUE_AGING_VERSION_MAX,
            )
        pairs = tuple((item.gpu_device_id, item.mig_slice_id) for item in requested)
        if len(pairs) != len(set(pairs)):
            raise ValueError("GPU 选择不能重复设备或 MIG slice")
        replay_allocations: tuple[GpuAllocationRecord, ...] | None = None
        if expected_entry_state == "allocating" and expected_replay_allocations is None:
            raise ValueError("allocating replay 必须绑定 allocation 预期")
        if expected_replay_allocations is not None:
            if (
                expected_entry_state != "allocating"
                or type(expected_replay_allocations) is not tuple
                or len(expected_replay_allocations) != len(requested)
                or any(
                    type(allocation) is not GpuAllocationRecord
                    for allocation in expected_replay_allocations
                )
            ):
                raise ValueError("replay allocation 预期无效")
            validated_replay: list[GpuAllocationRecord] = []
            for allocation in expected_replay_allocations:
                if (
                    _strict_terminal_identity(
                        allocation.id,
                        field_name="replay allocation_id",
                    ) != allocation.id
                    or _strict_terminal_identity(
                        allocation.gpu_device_id,
                        field_name="replay gpu_device_id",
                    ) != allocation.gpu_device_id
                    or _strict_terminal_identity(
                        allocation.job_id,
                        field_name="replay job_id",
                    ) != job_text
                    or type(allocation.state) is not str
                    or allocation.state not in {"reserved", "active"}
                    or type(allocation.mig_slice_id) is not str
                    or allocation.mig_slice_id != allocation.mig_slice_id.strip()
                    or allocation.released_at is not None
                    or type(allocation.version) is not int
                    or not 0 <= allocation.version <= _QUEUE_AGING_VERSION_MAX
                    or allocation.created is not False
                ):
                    raise ValueError("replay allocation 预期无效")
                if allocation.mig_slice_id:
                    _strict_terminal_identity(
                        allocation.mig_slice_id,
                        field_name="replay mig_slice_id",
                    )
                validated_replay.append(allocation)
            replay_ids = tuple(allocation.id for allocation in validated_replay)
            replay_pairs = tuple(
                (allocation.gpu_device_id, allocation.mig_slice_id)
                for allocation in validated_replay
            )
            if (
                len(replay_ids) != len(set(replay_ids))
                or replay_ids != tuple(sorted(replay_ids))
                or replay_pairs != pairs
            ):
                raise ValueError("replay allocation 预期无效")
            replay_allocations = tuple(validated_replay)

        with self.__data.transaction() as transaction:
            try:
                self._acquire_job_allocation_guard(transaction, job_text)
            except ValueError as exc:
                raise SchedulerDataContractViolation(
                    "JobAllocationGuard 获取结果无效"
                ) from exc
            queues = self._repository("QueueEntry", transaction)
            devices = self._repository("GpuDevice", transaction)
            allocations = self._repository("GpuAllocation", transaction)
            record = queues.get(key=_record_key(entry_id))
            if record is None:
                raise LookupError("队列条目不存在")
            try:
                entry = _strict_single_entry_queue_record(
                    record,
                    allowed_states=_QUEUE_AGING_STATES,
                    error_message="队列 GPU 预留记录无效",
                )
            except ValueError as exc:
                raise SchedulerDataContractViolation("队列 GPU 预留记录无效") from exc
            if entry.id != entry_text:
                raise SchedulerDataContractViolation(
                    "队列 GPU 预留 entry identity 与请求不匹配"
                )
            current_idempotency_key = record.fields["idempotency_key"]
            if entry.job_id != job_text:
                raise ValueError("队列条目与训练任务不匹配")
            if expected_entry_state is not None and (
                entry.state != expected_entry_state
                or entry.version != expected_entry_version
            ):
                raise StaleSingleEntryDispatchCandidate(
                    "stale 单条调度候选状态或版本已变化"
                )
            if entry.state == "waiting":
                state_changed_at = datetime.now(timezone.utc)
                updated_entry = queues.update(
                    _record_key(entry.id),
                    UpdateRecord({
                        "state": "allocating",
                        "attempts": entry.attempts + 1,
                        "last_error": "",
                        "state_changed_at": state_changed_at,
                    }),
                    expected_version=entry.version,
                )
                try:
                    claimed_entry = _strict_single_entry_queue_record(
                        updated_entry,
                        allowed_states=frozenset({"allocating"}),
                        error_message="队列 GPU 领取更新结果无效",
                    )
                except ValueError as exc:
                    raise SchedulerDataContractViolation(
                        "队列 GPU 领取更新结果无效"
                    ) from exc
                if (
                    claimed_entry.id != entry.id
                    or claimed_entry.job_id != entry.job_id
                    or claimed_entry.priority != entry.priority
                    or claimed_entry.submitted_at != entry.submitted_at
                    or claimed_entry.attempts != entry.attempts + 1
                    or claimed_entry.last_error != ""
                    or claimed_entry.state_changed_at != state_changed_at
                    or claimed_entry.version != entry.version + 1
                    or claimed_entry.created
                    or updated_entry.fields["idempotency_key"] != current_idempotency_key
                ):
                    raise SchedulerDataContractViolation("队列 GPU 领取更新结果无效")
                already_claimed = False
            elif entry.state == "allocating":
                # JobAllocationGuard 已在本事务开头通过 CAS 串行化同一 job。
                # replay 不得再对 QueueEntry 做同值 CAS：版本是 Runner 信封
                # dispatch identity 的组成部分，递增会把同一次不确定派发变成
                # 新 dispatch，既无法命中 Core ensure 绑定，也可能重复启动。
                claimed_entry = entry
                already_claimed = True
            else:
                raise GpuReservationConflict("队列条目当前不可领取")

            selected_nodes = {node_uuid} if node_uuid is not None else set()
            for selection in requested:
                device_record = devices.get(key=_record_key(selection.gpu_device_id))
                if device_record is None:
                    if replay_allocations is not None:
                        raise StaleSingleEntryDispatchCandidate(
                            "allocating replay 设备已不存在"
                        )
                    raise GpuReservationConflict("选择的 GPU 设备不存在")
                try:
                    device = _strict_management_device_record(
                        device_record,
                        expected_created=False,
                        error_message="选择的 GPU 设备记录无效",
                    )
                except ValueError as exc:
                    raise SchedulerDataContractViolation(
                        "选择的 GPU 设备记录无效"
                    ) from exc
                if device.version != selection.expected_device_version:
                    if replay_allocations is not None:
                        raise StaleSingleEntryDispatchCandidate(
                            "allocating replay 设备版本已变化"
                        )
                    raise GpuReservationConflict("选择的 GPU 设备版本已变化")
                if device.state != "online":
                    if replay_allocations is not None:
                        raise StaleSingleEntryDispatchCandidate(
                            "allocating replay 设备状态已变化"
                        )
                    raise GpuReservationConflict("选择的 GPU 设备已离线")
                selected_nodes.add(device.node_uuid)
                if selection.mig_slice_id:
                    if (
                        not device.mig_enabled
                        or device.mig_parent_id is None
                        or device.accelerator_id != selection.mig_slice_id
                    ):
                        if replay_allocations is not None:
                            raise StaleSingleEntryDispatchCandidate(
                                "allocating replay MIG slice 已变化"
                            )
                        raise GpuReservationConflict("选择的 MIG slice 已变化")
                elif device.mig_enabled or device.mig_parent_id is not None:
                    if replay_allocations is not None:
                        raise StaleSingleEntryDispatchCandidate(
                            "allocating replay GPU MIG 形态已变化"
                        )
                    raise GpuReservationConflict("选择的 GPU 已切换为 MIG")

            if compute is not None:
                if len(selected_nodes) != 1 or selected_nodes != {node for node, _ in compute.nodes}:
                    raise GpuReservationConflict("预留节点与任务分配不匹配")
                reserve_compute(transaction, job_text, compute, replay=already_claimed)

            replay_by_pair: dict[tuple[str, str], GpuAllocationRecord] | None = None
            if replay_allocations is not None:
                current_replay_records = _strict_replay_allocation_page_records(
                    allocations.list(DataQuery(
                        filters=(
                            DataFilter("job_id", "eq", job_text),
                            DataFilter("state", "in", ("reserved", "active")),
                        ),
                        ordering=(DataSort("id"),),
                        page=1,
                        page_size=500,
                    )),
                    error_message="replay GPU 活跃分配分页无效",
                )
                current_replay = tuple(
                    _strict_dispatch_allocation_record(
                        record,
                        expected_created=False,
                        expected_job_id=job_text,
                        expected_gpu_device_id=None,
                        expected_mig_slice_id=None,
                        expected_idempotency_key=None,
                        error_message="replay GPU 活跃分配记录无效",
                    )
                    for record in current_replay_records
                )
                current_replay_ids = tuple(
                    allocation.id for allocation in current_replay
                )
                if (
                    len(current_replay_ids) != len(set(current_replay_ids))
                    or current_replay_ids != tuple(sorted(current_replay_ids))
                ):
                    raise SchedulerDataContractViolation(
                        "replay GPU 活跃分配身份或排序无效"
                    )
                expected_identities = tuple(sorted(
                    (
                        allocation.id,
                        allocation.gpu_device_id,
                        allocation.mig_slice_id,
                        allocation.state,
                        allocation.version,
                    )
                    for allocation in replay_allocations
                ))
                current_identities = tuple(sorted(
                    (
                        allocation.id,
                        allocation.gpu_device_id,
                        allocation.mig_slice_id,
                        allocation.state,
                        allocation.version,
                    )
                    for allocation in current_replay
                ))
                if current_identities != expected_identities:
                    raise StaleSingleEntryDispatchCandidate(
                        "allocating replay allocation identity 已变化"
                    )
                replay_by_pair = {
                    (allocation.gpu_device_id, allocation.mig_slice_id): allocation
                    for allocation in current_replay
                }

            if replay_allocations is not None and requested:
                existing_records = _strict_replay_allocation_page_records(
                    allocations.list(DataQuery(
                        filters=(
                            DataFilter(
                                "gpu_device",
                                "in",
                                tuple(sorted({
                                    item.gpu_device_id for item in requested
                                })),
                            ),
                            DataFilter("state", "in", ("reserved", "active")),
                        ),
                        ordering=(DataSort("id"),),
                        page=1,
                        page_size=500,
                    )),
                    error_message="replay GPU 占用分配分页无效",
                )
            elif requested:
                existing_records = self._list_records(
                    allocations,
                    filters=(
                        DataFilter(
                            "gpu_device",
                            "in",
                            tuple(sorted({
                                item.gpu_device_id for item in requested
                            })),
                        ),
                        DataFilter("state", "in", ("reserved", "active")),
                    ),
                    ordering=(DataSort("id"),),
                    limit=5_000,
                )
            else:
                existing_records = ()
            existing_by_pair: dict[tuple[str, str], GpuAllocationRecord] = {}
            existing_ids: list[str] = []
            for record in existing_records:
                existing = _strict_dispatch_allocation_record(
                    record,
                    expected_created=False,
                    expected_job_id=None,
                    expected_gpu_device_id=None,
                    expected_mig_slice_id=None,
                    expected_idempotency_key=None,
                    error_message="GPU 活跃分配记录无效",
                )
                existing_ids.append(existing.id)
                for selection in requested:
                    if selection.gpu_device_id != existing.gpu_device_id:
                        continue
                    conflicts = (
                        selection.mig_slice_id == ""
                        or existing.mig_slice_id == ""
                        or selection.mig_slice_id == existing.mig_slice_id
                    )
                    if not conflicts:
                        continue
                    if existing.job_id != job_text:
                        if replay_allocations is not None:
                            raise StaleSingleEntryDispatchCandidate(
                                "allocating replay GPU 占用已变化"
                            )
                        raise GpuReservationConflict("GPU slice 已被占用")
                    if selection.mig_slice_id != existing.mig_slice_id:
                        if replay_allocations is not None:
                            raise StaleSingleEntryDispatchCandidate(
                                "allocating replay GPU slice 已变化"
                            )
                        raise GpuReservationConflict("GPU whole-device 预留与 MIG slice 冲突")
                    existing_by_pair[(selection.gpu_device_id, selection.mig_slice_id)] = existing
            if replay_allocations is not None and (
                len(existing_ids) != len(set(existing_ids))
                or existing_ids != sorted(existing_ids)
            ):
                raise SchedulerDataContractViolation(
                    "replay GPU 占用分配身份或排序无效"
                )

            reserved: list[GpuAllocationRecord] = []
            for selection in requested:
                pair = (selection.gpu_device_id, selection.mig_slice_id)
                if replay_by_pair is not None:
                    replayed = replay_by_pair.get(pair)
                    if replayed is None or existing_by_pair.get(pair) != replayed:
                        raise StaleSingleEntryDispatchCandidate(
                            "allocating replay allocation pairing 已变化"
                        )
                    reserved.append(replayed)
                    continue
                existing = existing_by_pair.get(pair)
                if existing is not None:
                    reserved.append(existing)
                    continue
                idempotency_key = (
                    f"gpu-allocation:{job_text}:{selection.gpu_device_id}:"
                    f"{selection.mig_slice_id or 'whole'}"
                )
                prior_records = self._list_records(
                    allocations,
                    filters=(DataFilter("idempotency_key", "eq", idempotency_key),),
                    ordering=(DataSort("id"),),
                    limit=2,
                )
                if len(prior_records) > 1:
                    raise SchedulerDataContractViolation(
                        "GPU 分配幂等键匹配多个记录"
                    )
                if not prior_records:
                    created = allocations.create(
                        CreateRecord({
                            "gpu_device": selection.gpu_device_id,
                            "job_id": job_text,
                            "state": "reserved",
                            "mig_slice_id": selection.mig_slice_id,
                            "released_at": None,
                        }),
                        idempotency_key=idempotency_key,
                    )
                    reservation = _strict_dispatch_allocation_record(
                        created,
                        expected_created=True,
                        expected_job_id=job_text,
                        expected_gpu_device_id=selection.gpu_device_id,
                        expected_mig_slice_id=selection.mig_slice_id,
                        expected_idempotency_key=idempotency_key,
                        error_message="GPU 分配创建结果无效",
                    )
                else:
                    released = _strict_released_dispatch_allocation_record(
                        prior_records[0],
                        expected_job_id=job_text,
                        expected_gpu_device_id=selection.gpu_device_id,
                        expected_mig_slice_id=selection.mig_slice_id,
                        expected_idempotency_key=idempotency_key,
                        error_message="GPU 已释放分配重用结果无效",
                    )
                    reactivated = allocations.update(
                        _record_key(released.id),
                        UpdateRecord({"state": "reserved", "released_at": None}),
                        expected_version=released.version,
                    )
                    reservation = _strict_dispatch_allocation_record(
                        reactivated,
                        expected_created=False,
                        expected_job_id=job_text,
                        expected_gpu_device_id=selection.gpu_device_id,
                        expected_mig_slice_id=selection.mig_slice_id,
                        expected_idempotency_key=idempotency_key,
                        error_message="GPU 已释放分配重用更新结果无效",
                    )
                    if reservation.id != released.id or reservation.version != released.version + 1:
                        raise SchedulerDataContractViolation(
                            "GPU 已释放分配重用更新结果无效"
                        )
                reserved.append(reservation)

            if not already_claimed:
                persist_queue_lifecycle(transaction, entry, claimed_entry, datetime.now(timezone.utc))

        return QueueAllocationClaimResult(
            entry=claimed_entry,
            allocations=tuple(reserved),
            already_claimed=already_claimed,
        )

    @staticmethod
    def _queue_entry_by_job(repository, job_id: str) -> QueueEntryRecord | None:
        """按任务 ID 宽松读取队列条目，供只读查询路径使用。"""
        page = repository.list(DataQuery(
            filters=(DataFilter("job_id", "eq", job_id),),
            page_size=1,
        ))
        return QueueEntryRecord.from_dto(page.records[0]) if page.records else None

    @staticmethod
    def _terminal_queue_entry_by_job(repository, job_id: str) -> QueueEntryRecord | None:
        """在事务内严格读取任务的队列条目，分页元数据必须完全自洽。"""
        error_message = "事务内队列记录无效"
        page = repository.list(DataQuery(
            filters=(DataFilter("job_id", "eq", job_id),),
            page_size=1,
        ))
        if type(page) is not PageDTO:
            raise ValueError(error_message)
        if (
            type(page.page) is not int
            or page.page != 1
            or type(page.page_size) is not int
            or page.page_size != 1
            or type(page.total) is not int
            or page.total not in {0, 1}
            or len(page.records) != page.total
        ):
            raise ValueError(error_message)
        if not page.records:
            return None
        return _strict_terminal_queue_record(
            page.records[0],
            error_message=error_message,
        )

    @staticmethod
    def _guard_queue_entry_allocation_mutation(
        repository,
        entry: QueueEntryRecord,
    ) -> QueueEntryRecord:
        """以同值 CAS 锁定分配路径，并仅推进 QueueEntry 技术版本。"""

        error_message = "队列分配并发 guard 更新结果无效"
        updated = repository.update(
            _record_key(entry.id),
            UpdateRecord({"state": entry.state}),
            expected_version=entry.version,
        )
        return _strict_terminal_queue_update(
            updated,
            current=entry,
            expected_state=entry.state,
            expected_last_error=entry.last_error,
            expected_state_changed_at=entry.state_changed_at,
            error_message=error_message,
        )

    def get_queue_entry_by_job(self, job_id: str) -> QueueEntryRecord | None:
        """按任务 ID 查询队列条目；不存在时返回 None。"""
        job_text = str(job_id).strip()
        if not job_text:
            raise ValueError("任务 ID 不能为空")
        return self._queue_entry_by_job(self._repository("QueueEntry"), job_text)

    def assert_single_entry_dispatch_candidate(
        self,
        *,
        entry_id: str,
        job_id: str,
        expected_state: str,
        expected_version: int,
    ) -> SingleEntryDispatchCandidate:
        """只读复核单条候选身份，用于区分容量不足与陈旧快照。"""

        entry_text = _strict_terminal_identity(entry_id, field_name="entry_id")
        job_text = _strict_terminal_identity(job_id, field_name="job_id")
        if type(expected_state) is not str or expected_state not in {"waiting", "allocating"}:
            raise ValueError("候选 state 无效")
        version = _strict_terminal_int(
            expected_version,
            field_name="候选 version",
            minimum=1,
            maximum=_QUEUE_AGING_VERSION_MAX,
        )
        with self.__data.transaction() as transaction:
            raw_entry = self._repository("QueueEntry", transaction).get(
                key=_record_key(entry_text)
            )
            if raw_entry is None:
                raise StaleSingleEntryDispatchCandidate("stale 单条调度候选已不存在")
            try:
                entry = _strict_single_entry_queue_record(
                    raw_entry,
                    allowed_states=_QUEUE_AGING_STATES,
                    error_message="调度候选复核记录无效",
                )
            except ValueError as exc:
                raise SchedulerDataContractViolation("调度候选复核记录无效") from exc
            if entry.id != entry_text:
                raise SchedulerDataContractViolation(
                    "调度候选复核 entry identity 与请求不匹配"
                )
            if entry.job_id != job_text:
                raise SchedulerDataContractViolation(
                    "调度候选复核 job identity 与请求不匹配"
                )
            if entry.state != expected_state or entry.version != version:
                raise StaleSingleEntryDispatchCandidate(
                    "stale 单条调度候选状态或版本已变化"
                )
            candidate = SingleEntryDispatchCandidate(
                id=entry.id,
                job_id=entry.job_id,
                priority=entry.priority,
                submitted_at=entry.submitted_at,
                state=entry.state,
                attempts=entry.attempts,
                last_error=entry.last_error,
                state_changed_at=entry.state_changed_at,
                version=entry.version,
            )
        return candidate

    def list_queue_entries(
        self,
        *,
        states: tuple[str, ...],
        limit: int = 500,
    ) -> tuple[QueueEntryRecord, ...]:
        """按状态集合读取队列条目，按优先级降序与提交时间稳定排序。

        Args:
            states: 非空且不重复的状态筛选集合。
            limit: 返回条数上限。

        Returns:
            队列条目记录元组。

        Raises:
            ValueError: 状态集合为空、含重复或存在非法状态。
        """
        state_values = tuple(str(state) for state in states)
        allowed_states = {"waiting", "allocating", "ready", "dispatched", "done"}
        if not state_values or len(state_values) != len(set(state_values)) or set(state_values) - allowed_states:
            raise ValueError("队列状态筛选无效")
        records = self._list_records(
            self._repository("QueueEntry"),
            filters=(DataFilter("state", "in", state_values),),
            ordering=(DataSort("priority", "desc"), DataSort("submitted_at"), DataSort("id")),
            limit=self._bounded_result_limit(limit),
        )
        return tuple(QueueEntryRecord.from_dto(record) for record in records)

    def list_single_entry_dispatch_candidates(
        self,
        *,
        limit: int = 150,
    ) -> tuple[SingleEntryDispatchCandidate, ...]:
        """读取一个有界、稳定排序的 waiting/allocating 非 gang 候选页。"""

        if type(limit) is not int or not 1 <= limit <= 150:
            raise ValueError("调度候选 limit 必须在 1 到 150 之间")
        page = self._repository("QueueEntry").list(DataQuery(
            filters=(DataFilter("state", "in", ("waiting", "allocating")),),
            ordering=(
                DataSort("priority", "desc"),
                DataSort("submitted_at"),
                DataSort("id"),
            ),
            page=1,
            page_size=limit,
        ))
        if (
            type(page) is not PageDTO
            or type(page.records) is not tuple
            or type(page.page) is not int
            or page.page != 1
            or type(page.page_size) is not int
            or page.page_size != limit
            or type(page.total) is not int
            or not 0 <= page.total <= limit
            or len(page.records) != page.total
        ):
            raise ValueError("调度候选分页无效")
        candidates: list[SingleEntryDispatchCandidate] = []
        for raw_record in page.records:
            candidates.append(_strict_single_entry_dispatch_candidate(raw_record))
        entry_ids = tuple(candidate.id for candidate in candidates)
        job_ids = tuple(candidate.job_id for candidate in candidates)
        if len(entry_ids) != len(set(entry_ids)) or len(job_ids) != len(set(job_ids)):
            raise ValueError("调度候选身份重复")
        ordered = sorted(
            candidates,
            key=lambda item: (-item.priority, item.submitted_at, item.id),
        )
        if candidates != ordered:
            raise ValueError("调度候选排序无效")
        return tuple(candidates)

    def _list_single_entry_candidates_by_state(
        self,
        *,
        state: str,
        limit: int,
    ) -> tuple[SingleEntryDispatchCandidate, ...]:
        """按单一状态读取有界候选页，并复核分页、身份唯一性与排序契约。"""
        if type(limit) is not int or not 1 <= limit <= 150:
            raise ValueError("调度候选 limit 必须在 1 到 150 之间")
        if state not in {"waiting", "allocating"}:
            raise ValueError("调度候选 state 无效")
        page = self._repository("QueueEntry").list(DataQuery(
            filters=(DataFilter("state", "eq", state),),
            ordering=(
                DataSort("priority", "desc"),
                DataSort("submitted_at"),
                DataSort("id"),
            ),
            page=1,
            page_size=limit,
        ))
        if (
            type(page) is not PageDTO
            or type(page.records) is not tuple
            or type(page.page) is not int
            or page.page != 1
            or type(page.page_size) is not int
            or page.page_size != limit
            or type(page.total) is not int
            or page.total < 0
            or len(page.records) != min(page.total, limit)
        ):
            raise ValueError("调度候选分页无效")
        candidates = tuple(
            _strict_single_entry_dispatch_candidate(
                raw_record,
                allowed_states=frozenset({state}),
            )
            for raw_record in page.records
        )
        entry_ids = tuple(candidate.id for candidate in candidates)
        job_ids = tuple(candidate.job_id for candidate in candidates)
        if len(entry_ids) != len(set(entry_ids)) or len(job_ids) != len(set(job_ids)):
            raise ValueError("调度候选身份重复")
        if candidates != tuple(sorted(
            candidates,
            key=lambda item: (-item.priority, item.submitted_at, item.id),
        )):
            raise ValueError("调度候选排序无效")
        return candidates

    def list_allocating_single_entry_replay_candidates(
        self,
        *,
        limit: int = 150,
    ) -> tuple[SingleEntryDispatchCandidate, ...]:
        """读取一个有界、稳定排序的 allocating 非 gang 重放候选页。"""

        return self._list_single_entry_candidates_by_state(
            state="allocating",
            limit=limit,
        )

    def list_waiting_single_entry_dispatch_candidates(
        self,
        *,
        limit: int = 150,
    ) -> tuple[SingleEntryDispatchCandidate, ...]:
        """读取一个有界、稳定排序的 waiting 非 gang 派发候选页。"""

        return self._list_single_entry_candidates_by_state(
            state="waiting",
            limit=limit,
        )

    def _management_queue_rows(self, select=()):
        repository = self._repository("QueueEntry")
        number = 1
        total = None
        while True:
            page = repository.list(DataQuery(
                filters=(DataFilter("state", "in", ("waiting", "allocating", "ready", "dispatched")),),
                ordering=(DataSort("priority", "desc"), DataSort("submitted_at"), DataSort("id")),
                page=number, page_size=500, select=select,
            ))
            offset = (number - 1) * 500
            if (type(page) is not PageDTO or type(page.page) is not int or page.page != number
                    or page.page_size != 500 or type(page.total) is not int or page.total < offset
                    or total is not None and page.total != total
                    or type(page.records) is not tuple or len(page.records) != min(500, page.total - offset)):
                raise ValueError("队列管理快照分页无效")
            total = page.total
            yield from page.records
            if offset + len(page.records) == total:
                return
            number += 1

    def queue_display_snapshot(self):
        result = {}
        fields = ("job_id", "state", "priority", "attempts", "last_error")
        for row in self._management_queue_rows(fields):
            job = str(row.fields["job_id"])
            if job in result or row.fields["state"] not in {"waiting", "allocating", "ready", "dispatched"}:
                raise ValueError("队列管理快照身份或状态无效")
            result[job] = tuple(row.fields[field] for field in fields[1:])
        return result

    def list_management_queue_entries(self) -> tuple[QueueEntryRecord, ...]:
        """按优先级分页读取可见队列，并验证任务归属唯一性。"""
        entries: list[QueueEntryRecord] = []
        seen_entry_ids: set[str] = set()
        seen_job_ids: set[str] = set()
        for record in self._management_queue_rows():
            try:
                entry = _strict_terminal_queue_record(
                    record,
                    error_message="队列管理快照记录无效",
                )
            except (TypeError, ValueError) as exc:
                raise ValueError("队列管理快照记录无效") from exc
            if (
                entry.state not in {"waiting", "allocating", "ready", "dispatched"}
                or entry.id in seen_entry_ids
                or entry.job_id in seen_job_ids
            ):
                raise ValueError("队列管理快照身份或状态无效")
            seen_entry_ids.add(entry.id)
            seen_job_ids.add(entry.job_id)
            entries.append(entry)
        return tuple(entries)

    def has_done_queue_entries(self) -> bool:
        """以固定一行查询判断详细队列估时是否有历史完成样本。"""

        page = self._repository("QueueEntry").list(DataQuery(
            filters=(DataFilter("state", "eq", "done"),),
            ordering=(DataSort("id"),),
            page=1,
            page_size=1,
        ))
        if (
            type(page) is not PageDTO
            or type(page.page) is not int
            or page.page != 1
            or type(page.page_size) is not int
            or page.page_size != 1
            or type(page.total) is not int
            or page.total < 0
            or len(page.records) != min(page.total, 1)
        ):
            raise ValueError("队列完成样本分页无效")
        if page.records:
            entry = _strict_terminal_queue_record(
                page.records[0],
                error_message="队列完成样本无效",
            )
            if entry.state != "done":
                raise ValueError("队列完成样本状态无效")
        return page.total > 0

    def list_overdue_queue_entries(
        self,
        *,
        cutoff: datetime,
        include_allocating: bool = False,
        limit: int = 500,
    ) -> tuple[QueueEntryRecord, ...]:
        """按 V1 告警语义读取已超过等待阈值的队列投影。"""
        if not isinstance(cutoff, datetime) or cutoff.tzinfo is None or cutoff.utcoffset() is None:
            raise ValueError("cutoff 必须是带时区的 datetime")
        if not isinstance(include_allocating, bool):
            raise ValueError("include_allocating 必须是布尔值")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("告警查询数量必须在 1 到 500 之间")
        states = ("waiting", "allocating") if include_allocating else ("waiting",)
        records = self._list_records(
            self._repository("QueueEntry"),
            filters=(
                DataFilter("state", "in", states),
                DataFilter("submitted_at", "lte", cutoff),
            ),
            predicate=DataPredicate.any_of(
                DataFilter("state_changed_at", "is_null", True),
                DataFilter("state_changed_at", "lte", cutoff),
            ),
            ordering=(DataSort("priority", "desc"), DataSort("submitted_at"), DataSort("id")),
            limit=limit,
        )
        return tuple(QueueEntryRecord.from_dto(record) for record in records)

    def list_priority_aging_candidates(
        self,
        *,
        cutoff: datetime,
        limit: int = 500,
    ) -> QueueEntryAgingBatch:
        """单页读取在严格截止时间前提交的 waiting 条目。"""
        if (
            not isinstance(cutoff, datetime)
            or cutoff.tzinfo is None
            or cutoff.utcoffset() is None
        ):
            raise ValueError("cutoff 必须是带时区的 datetime")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("优先级老化查询 limit 必须在 1 到 500 之间")
        page = self._repository("QueueEntry").list(DataQuery(
            filters=(
                DataFilter("state", "eq", "waiting"),
                DataFilter("submitted_at", "lt", cutoff),
            ),
            ordering=(DataSort("submitted_at"), DataSort("id")),
            page=1,
            page_size=limit,
        ))
        candidates: list[QueueEntryAgingCandidate] = []
        malformed_count = 0
        seen_entry_ids: set[str] = set()
        seen_job_ids: set[str] = set()
        for record in page.records:
            try:
                candidate = QueueEntryAgingCandidate.from_dto(record)
                if candidate.id in seen_entry_ids or candidate.job_id in seen_job_ids:
                    raise ValueError("优先级老化候选身份重复")
            except (KeyError, OverflowError, TypeError, ValueError):
                malformed_count += 1
                continue
            candidates.append(candidate)
            seen_entry_ids.add(candidate.id)
            seen_job_ids.add(candidate.job_id)
        return QueueEntryAgingBatch(
            candidates=tuple(candidates),
            malformed_count=malformed_count,
        )

    def list_queue_orphan_candidates(self, *, limit: int) -> tuple[QueueOrphanCandidate, ...]:
        """按 QueueEntry 唯一 job_id 返回 V1 状态集合的一页稳定候选。"""

        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("queue orphan 查询 limit 必须在 1 到 500 之间")
        page = self._repository("QueueEntry").list(DataQuery(
            filters=(DataFilter("state", "in", ("waiting", "allocating", "dispatched")),),
            ordering=(DataSort("job_id"), DataSort("id")),
            page=1,
            page_size=limit,
        ))
        if (
            type(page) is not PageDTO
            or type(page.page) is not int
            or page.page != 1
            or type(page.page_size) is not int
            or page.page_size != limit
            or type(page.total) is not int
            or page.total < 0
            or len(page.records) != min(page.total, limit)
        ):
            raise ValueError("queue orphan 候选批次无效")
        candidates = tuple(QueueOrphanCandidate.from_dto(record) for record in page.records)
        identities = tuple((candidate.job_id, candidate.entry_id) for candidate in candidates)
        if (
            len({candidate.entry_id for candidate in candidates}) != len(candidates)
            or len({candidate.job_id for candidate in candidates}) != len(candidates)
            or identities != tuple(sorted(identities))
        ):
            raise ValueError("queue orphan 候选身份重复或顺序无效")
        return candidates

    def age_waiting_queue_entry(
        self,
        *,
        entry_id: str,
        expected_job_id: str,
        boost_per_tick: int,
        max_priority: int,
    ) -> QueueEntryAgingResult:
        """在单个数据事务中复核 waiting 状态并以当前版本提升优先级。"""
        if (
            not isinstance(entry_id, str)
            or not entry_id
            or entry_id != entry_id.strip()
            or len(entry_id) > 128
            or any(character.isspace() for character in entry_id)
            or any(ord(character) < 32 or ord(character) == 127 for character in entry_id)
        ):
            raise ValueError("队列条目 ID 无效")
        try:
            entry_id.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("队列条目 ID 必须是有效 UTF-8 文本") from exc
        expected_job_text = _strict_queue_aging_text(
            expected_job_id,
            field_name="expected_job_id",
        )
        if (
            isinstance(boost_per_tick, bool)
            or not isinstance(boost_per_tick, int)
            or not 1 <= boost_per_tick <= 1_000
        ):
            raise ValueError("boost_per_tick 必须在 1 到 1000 之间")
        if (
            isinstance(max_priority, bool)
            or not isinstance(max_priority, int)
            or not -1_000 <= max_priority <= 1_000
        ):
            raise ValueError("max_priority 必须在 -1000 到 1000 之间")

        with self.__data.transaction() as transaction:
            repository = self._repository("QueueEntry", transaction)
            record = repository.get(key=_record_key(entry_id))
            if record is None:
                raise LookupError("队列条目不存在")
            current = QueueEntryAgingCurrent.from_dto(record)
            if current.id != entry_id or current.job_id != expected_job_text:
                raise ValueError("队列老化当前记录身份与候选不一致")
            if current.state != "waiting":
                return QueueEntryAgingResult(
                    entry_id=current.id,
                    job_id=current.job_id,
                    status="skipped",
                    priority=current.priority,
                )
            if current.priority >= max_priority:
                return QueueEntryAgingResult(
                    entry_id=current.id,
                    job_id=current.job_id,
                    status="capped",
                    priority=current.priority,
                )
            target_priority = min(current.priority + boost_per_tick, max_priority)
            updated_record = repository.update(
                _record_key(current.id),
                UpdateRecord({"priority": target_priority}),
                expected_version=current.version,
            )
            updated = QueueEntryAgingCurrent.from_dto(updated_record)
            if (
                updated.id != current.id
                or updated.job_id != current.job_id
                or updated.state != "waiting"
                or updated.priority != target_priority
                or updated.version != current.version + 1
                or updated.submitted_at != current.submitted_at
            ):
                raise ValueError("队列优先级更新结果无效")
            return QueueEntryAgingResult(
                entry_id=updated.id,
                job_id=updated.job_id,
                status="aged",
                priority=updated.priority,
            )

    def execute_guard_queue_action(
        self, *, job_id: str, action: str, execution: QueueGuardExecution,
        apply: Callable[[DataTransaction], dict[str, object]],
    ) -> dict[str, object]:
        """在单事务内以任务协调行串行化 Guard 队列动作，并复用已有执行结果。

        已有同动作结果时直接返回，避免重复执行副作用；否则执行 apply 并落库结果。
        """
        with self.__data.transaction() as transaction:
            self._acquire_job_allocation_guard(transaction, job_id)
            previous = read_queue_guard_result(transaction, execution, action=action, job_id=job_id)
            if previous is not None:
                return previous
            result = apply(transaction)
            record_queue_guard_result(
                transaction, execution, action=action, job_id=job_id, result=result,
            )
            return result

    def adjust_queue_entry_priority(
        self,
        *,
        job_id: str,
        priority: int,
        transaction: DataTransaction | None = None,
    ) -> QueuePriorityAdjustmentResult:
        """调整任务队列优先级；可复用调用方事务以并入更大的写边界。

        队列条目不存在时抛 LookupError，已 done 的条目拒绝调整。
        """
        job_text = _strict_terminal_identity(job_id, field_name="job_id")
        priority_value = _strict_terminal_int(
            priority,
            field_name="priority",
            minimum=-1_000,
            maximum=1_000,
        )
        scope = self.__data.transaction() if transaction is None else nullcontext(transaction)
        with scope as transaction:
            repository = self._repository("QueueEntry", transaction)
            entry = self._terminal_queue_entry_by_job(repository, job_text)
            if entry is None:
                raise LookupError("队列条目不存在")
            if entry.state == "done":
                raise ValueError("队列条目已结束")
            if entry.state != "waiting":
                if entry.priority == priority_value:
                    return QueuePriorityAdjustmentResult(previous_priority=entry.priority, entry=entry)
                raise ValueError("队列已分配，不能再调整优先级")
            raw_updated = repository.update(
                _record_key(entry.id),
                UpdateRecord({"priority": priority_value}),
                expected_version=entry.version,
            )
            updated = _strict_terminal_queue_record(
                raw_updated,
                error_message="队列优先级更新结果无效",
            )
            if (
                updated.id != entry.id
                or updated.job_id != entry.job_id
                or updated.priority != priority_value
                or updated.submitted_at != entry.submitted_at
                or updated.state_changed_at != entry.state_changed_at
                or updated.state != entry.state
                or updated.attempts != entry.attempts
                or updated.last_error != entry.last_error
                or updated.gang_id != entry.gang_id
                or updated.version != entry.version + 1
                or updated.created
            ):
                raise ValueError("队列优先级更新结果无效")
            return QueuePriorityAdjustmentResult(
                previous_priority=entry.priority,
                entry=updated,
            )

    def requeue_queue_entry(
        self, *, job_id: str, sync_job: Callable[[DataTransaction], None] | None = None,
        transaction: DataTransaction | None = None,
    ) -> QueueRequeueResult:
        """原子释放未派发条目的活跃分配并重新入队。"""

        job_text = _strict_terminal_identity(job_id, field_name="job_id")
        scope = self.__data.transaction() if transaction is None else nullcontext(transaction)
        with scope as active:
            if transaction is None:
                self._acquire_job_allocation_guard(active, job_text)
            transaction = active
            repository = self._repository("QueueEntry", transaction)
            allocations = self._repository("GpuAllocation", transaction)
            entry = self._terminal_queue_entry_by_job(repository, job_text)
            if entry is None:
                raise LookupError("队列条目不存在")
            if entry.last_error == CANCEL_CLEANUP_PENDING_MARKER or pending_fence(transaction, entry.job_id) is not None:
                raise ValueError("已请求取消的任务不得重新入队")
            from ..repositories.dispatch_ledger import require_requeue_safe
            require_requeue_safe(transaction,job_text)
            if entry.state == "done":
                raise ValueError("队列条目已结束")
            active_allocations = self._list_active_job_gpu_allocations(allocations, job_text)
            if entry.state == "dispatched" and (active_allocations or tuple(active_reservations(
                transaction, DataFilter("job_id", "eq", job_text),
            ))):
                raise ValueError("已派发队列条目仍有活跃 GPU 分配，必须先取消任务")
            release_compute(transaction, job_text)
            released = self._release_active_job_gpu_allocations(allocations, active_allocations)
            state_changed_at = datetime.now(timezone.utc)
            updated = repository.update(
                _record_key(entry.id),
                UpdateRecord({
                    "state": "waiting",
                    "attempts": 0,
                    "last_error": "",
                    "state_changed_at": state_changed_at,
                }),
                expected_version=entry.version,
            )
            try:
                committed = _strict_terminal_queue_record(
                    updated,
                    error_message="队列重新入队更新结果无效",
                )
            except (TypeError, ValueError) as exc:
                raise ValueError("队列重新入队更新结果无效") from exc
            if (
                committed.id != entry.id
                or committed.job_id != entry.job_id
                or committed.priority != entry.priority
                or committed.submitted_at != entry.submitted_at
                or committed.state != "waiting"
                or committed.attempts != 0
                or committed.last_error != ""
                or committed.state_changed_at != state_changed_at
                or committed.gang_id != entry.gang_id
                or committed.version != entry.version + 1
                or committed.created
            ):
                raise ValueError("队列重新入队更新结果无效")
            result = QueueRequeueResult(
                job_id=job_text,
                previous_state=entry.state,
                entry=committed,
                released_allocations=released,
            )
            if sync_job is not None:
                sync_job(transaction)
        return result

    def retry_compensated_queue_entry(
        self,
        *,
        job_id: str,
        error_message: str,
        retry_limit: int,
        sync_job: Callable[[DataTransaction], None] | None = None,
        ledger_handle: str | None = None,
    ) -> dict[str, object]:
        """把已补偿的派发失败条目退回等待队列或判定为耗尽。

        ``compensated`` 只表示「本次没有遗留执行资源」，并不代表重试有意义：
        节点侧缺 systemd-run、入口文件不存在这类确定性条件不会自愈。这里在
        退回等待时保留并递增 ``attempts``，让下一轮重新领取能继续计数；一旦
        达到 *retry_limit* 就不再退回，交由调用方按 ``uncertain`` 处理。

        退回等待时必须通过 ``sync_job`` 在同一事务内把任务执行绑定重置为
        queued（清执行句柄/Runner/节点/分配）：条目重新领取会推进派发
        epoch（新 dispatch_id/句柄/时间戳），任务行若保留旧绑定，下一轮
        ensure 与 Runner prepare 的句柄比对必然冲突，任务永久卡在
        allocating（实测三任务死锁）。语义与管理面 requeue 的 sync_job 一致。

        Args:
            job_id: 目标任务 ID。
            error_message: 本次补偿失败原因，写入条目可诊断字段。
            retry_limit: 允许的最大补偿重试次数。
            sync_job: 同事务内的任务状态同步回调（core 侧执行绑定重置）。

        Returns:
            含 ``retried``、``attempts``、``terminal`` 的结果字典。
        """
        job_text = _strict_terminal_identity(job_id, field_name="job_id")
        limit = int(retry_limit)
        if limit < 1:
            raise ValueError("retry_limit 必须为正整数")
        with self.__data.transaction() as transaction:
            self._acquire_job_allocation_guard(transaction, job_text)
            repository = self._repository("QueueEntry", transaction)
            allocations = self._repository("GpuAllocation", transaction)
            entry = self._terminal_queue_entry_by_job(repository, job_text)
            if entry is None:
                raise LookupError("队列条目不存在")
            if ledger_handle is not None:
                from ..repositories.dispatch_ledger import require_compensating
                require_compensating(transaction,ledger_handle,job_text,entry)
            else:
                from ..repositories.dispatch_ledger import require_requeue_safe
                require_requeue_safe(transaction,job_text)
            if entry.state == "done":
                return {
                    "retried": False,
                    "attempts": entry.attempts,
                    "terminal": True,
                    "already_terminal": True,
                }
            exhausted = entry.attempts >= limit
            if exhausted:
                return {
                    "retried": False,
                    "attempts": entry.attempts,
                    "terminal": True,
                    "retry_exhausted": True,
                }
            # 退回 waiting 前必须释放上一轮的 GPU 预留：预留生命周期绑定本轮
            # allocating，entry 一旦回到 waiting，下一轮 replay 会用新的
            # expected identity 比对，旧预留必然被判 stale（
            # StaleSingleEntryDispatchCandidate），同时这张卡再也不会被任何
            # 任务使用。实测一个 prepare 失败的任务就这样永久占住唯一一张 P4。
            if entry.last_error == CANCEL_CLEANUP_PENDING_MARKER or pending_fence(transaction, entry.job_id) is not None:
                raise ValueError("已请求取消的任务不得补偿重试")
            if ledger_handle is not None:release_compute(transaction,job_text)
            leftover = self._list_active_job_gpu_allocations(allocations, job_text)
            self._release_active_job_gpu_allocations(allocations, leftover)
            updated = repository.update(
                _record_key(entry.id),
                UpdateRecord({
                    "state": "waiting",
                    "last_error": str(error_message or "")[:4096],
                    "state_changed_at": datetime.now(timezone.utc),
                }),
                expected_version=entry.version,
            )
            committed = _strict_terminal_queue_record(
                updated,
                error_message="队列补偿重试更新结果无效",
            )
            if committed.state != "waiting" or committed.attempts != entry.attempts:
                raise ValueError("队列补偿重试更新结果无效")
            if sync_job is not None:
                sync_job(transaction)
        return {
            "retried": True,
            "attempts": committed.attempts,
            "terminal": False,
        }

    def mark_queue_entry_dispatched(self, entry_id: object) -> QueueEntryRecord:
        """把队列条目标记为 dispatched；仅接受 allocating/ready，已派发时幂等返回。"""
        with self.__data.transaction() as transaction:
            repository = self._repository("QueueEntry", transaction)
            record = repository.get(key=_record_key(entry_id))
            if record is None:
                raise LookupError("队列条目不存在")
            entry = QueueEntryRecord.from_dto(record)
            if entry.state == "dispatched":
                return entry
            if entry.state not in {"allocating", "ready"}:
                raise ValueError("队列条目当前不可派发")
            updated = repository.update(
                _record_key(entry.id),
                UpdateRecord({"state": "dispatched", "state_changed_at": datetime.now(timezone.utc)}),
                expected_version=entry.version,
            )
        return QueueEntryRecord.from_dto(updated)

    def acknowledge_single_entry_dispatch(
        self,
        *,
        entry_id: str,
        job_id: str,
        expected_version: int,
        expected_allocations: tuple[tuple[str, str, str, str], ...],
    ) -> QueueDispatchAcknowledgeResult:
        """严格确认同一条 allocating 队列；已 dispatched 的同一 intent 可幂等重放。"""

        entry_text = _strict_terminal_identity(entry_id, field_name="ack entry_id")
        job_text = _strict_terminal_identity(job_id, field_name="ack job_id")
        version = _strict_terminal_int(
            expected_version,
            field_name="ack expected_version",
            minimum=1,
            maximum=_QUEUE_AGING_VERSION_MAX,
        )
        allocation_identities = _strict_dispatch_ack_allocation_identities(
            expected_allocations,
        )
        raw_snapshot = self._repository("QueueEntry").get(key=_record_key(entry_text))
        if raw_snapshot is None:
            raise LookupError("ack 队列条目不存在")
        try:
            snapshot = _strict_single_entry_queue_record(
                raw_snapshot,
                allowed_states=frozenset({"allocating", "dispatched"}),
                error_message="dispatch ack 队列记录无效",
            )
        except ValueError as exc:
            raise SchedulerDataContractViolation("dispatch ack 队列记录无效") from exc
        if snapshot.id != entry_text or snapshot.job_id != job_text:
            raise ValueError("dispatch ack 队列 identity 不匹配")
        if (
            (snapshot.state == "allocating" and snapshot.version != version)
            or (snapshot.state == "dispatched" and snapshot.version != version + 1)
        ):
            raise ValueError("dispatch ack 队列版本不匹配")
        snapshot_idempotency_key = raw_snapshot.fields["idempotency_key"]

        with self.__data.transaction() as transaction:
            self._acquire_job_allocation_guard(transaction, job_text)
            queues = self._repository("QueueEntry", transaction)
            allocations = self._repository("GpuAllocation", transaction)
            raw_current = queues.get(key=_record_key(entry_text))
            if raw_current is None:
                raise LookupError("ack 队列条目不存在")
            try:
                current = _strict_single_entry_queue_record(
                    raw_current,
                    allowed_states=frozenset({"allocating", "dispatched"}),
                    error_message="dispatch ack 队列记录无效",
                )
            except ValueError as exc:
                raise SchedulerDataContractViolation("dispatch ack 队列记录无效") from exc
            current_idempotency_key = raw_current.fields["idempotency_key"]
            if current_idempotency_key != snapshot_idempotency_key:
                raise SchedulerDataContractViolation("dispatch ack idempotency_key 已变化")

            allocation_page = allocations.list(DataQuery(
                filters=(
                    DataFilter("job_id", "eq", job_text),
                    DataFilter("state", "in", ("reserved", "active")),
                ),
                ordering=(DataSort("id"),),
                page=1,
                page_size=500,
            ))
            if (
                type(allocation_page) is not PageDTO
                or type(allocation_page.records) is not tuple
                or type(allocation_page.page) is not int
                or allocation_page.page != 1
                or type(allocation_page.page_size) is not int
                or allocation_page.page_size != 500
                or type(allocation_page.total) is not int
                or allocation_page.total != len(allocation_identities)
                or len(allocation_page.records) != allocation_page.total
            ):
                raise SchedulerDataContractViolation("dispatch ack allocation 分页无效")
            actual_allocations = {
                allocation.id: allocation
                for allocation in (
                    _strict_dispatch_allocation_record(
                        raw_allocation,
                        expected_created=False,
                        expected_job_id=job_text,
                        expected_gpu_device_id=None,
                        expected_mig_slice_id=None,
                        expected_idempotency_key=None,
                        error_message="dispatch ack allocation 记录无效",
                    )
                    for raw_allocation in allocation_page.records
                )
            }
            if len(actual_allocations) != len(allocation_identities):
                raise SchedulerDataContractViolation("dispatch ack allocation identity 重复")
            for allocation_id, gpu_device_id, mig_slice_id, expected_state in allocation_identities:
                actual = actual_allocations.get(allocation_id)
                if (
                    actual is None
                    or actual.gpu_device_id != gpu_device_id
                    or actual.mig_slice_id != mig_slice_id
                    or (
                        expected_state == "active"
                        and actual.state != "active"
                    )
                    or (
                        expected_state == "reserved"
                        and actual.state not in {"reserved", "active"}
                    )
                ):
                    raise SchedulerDataContractViolation(
                        "dispatch ack allocation identity 或状态不匹配"
                    )

            if current.state == "dispatched":
                same_logical_entry = (
                    current.id == snapshot.id
                    and current.job_id == snapshot.job_id
                    and current.priority == snapshot.priority
                    and current.submitted_at == snapshot.submitted_at
                    and current.attempts == snapshot.attempts
                    and current.last_error == snapshot.last_error
                    and current.gang_id == snapshot.gang_id
                    and current.created == snapshot.created
                    and current.version == version + 1
                )
                if not same_logical_entry or (
                    snapshot.state == "dispatched" and current != snapshot
                ):
                    raise ValueError("dispatch ack 队列并发状态已变化")
                result = QueueDispatchAcknowledgeResult(current, True)
            else:
                if current != snapshot:
                    raise ValueError("dispatch ack 队列并发状态已变化")
                state_changed_at = datetime.now(timezone.utc)
                raw_updated = queues.update(
                    _record_key(entry_text),
                    UpdateRecord({
                        "state": "dispatched",
                        "state_changed_at": state_changed_at,
                    }),
                    expected_version=version,
                )
                try:
                    committed = _strict_single_entry_queue_record(
                        raw_updated,
                        allowed_states=frozenset({"dispatched"}),
                        error_message="dispatch ack 更新结果无效",
                    )
                except ValueError as exc:
                    raise SchedulerDataContractViolation(
                        "dispatch ack 更新结果无效"
                    ) from exc
                if (
                    committed.id != current.id
                    or committed.job_id != current.job_id
                    or committed.priority != current.priority
                    or committed.submitted_at != current.submitted_at
                    or committed.attempts != current.attempts
                    or committed.last_error != current.last_error
                    or committed.state_changed_at != state_changed_at
                    or committed.version != current.version + 1
                    or committed.created
                    or raw_updated.fields["idempotency_key"] != current_idempotency_key
                ):
                    raise SchedulerDataContractViolation("dispatch ack 更新结果无效")
                result = QueueDispatchAcknowledgeResult(committed, False)
        return result

    def mark_queue_entry_done(self, *, job_id: str, last_error: str = "") -> QueueEntryRecord:
        """把队列条目标记为 done 并释放算力预留；已 done 时幂等返回。

        与 complete_terminal_queue_entry 的差别是本方法不回收 GPU 分配，
        仅供调用方已自行处理分配的场景使用。
        """
        job_text = str(job_id).strip()
        if not job_text:
            raise ValueError("任务 ID 不能为空")
        error_text = _strict_caller_last_error(last_error)
        with self.__data.transaction() as transaction:
            self._acquire_job_allocation_guard(transaction, job_text)
            repository = self._repository("QueueEntry", transaction)
            entry = self._queue_entry_by_job(repository, job_text)
            if entry is None:
                raise LookupError("队列条目不存在")
            self._guard_cancel_cleanup(transaction, entry)
            if entry.state == "done":
                return entry
            release_compute(transaction, job_text)
            updated = repository.update(
                _record_key(entry.id),
                UpdateRecord({
                    "state": "done",
                    "last_error": error_text,
                    "state_changed_at": datetime.now(timezone.utc),
                }),
                expected_version=entry.version,
            )
        return QueueEntryRecord.from_dto(updated)

    def complete_terminal_queue_entry(
        self,
        *,
        job_id: str,
        last_error: str = "",
    ) -> QueueCompletionResult:
        """在单个数据事务内完成队列并回收该任务的 GPU 分配。

        训练核心预算结算、状态同步、审计与实时通知均是数据事务外的行为；调用方
        只能在 ``settle_budget_after_commit`` 为真时安排一次结算。
        """

        job_text = _strict_terminal_identity(job_id, field_name="job_id")
        error_text = _strict_caller_last_error(last_error)
        with self.__data.transaction() as transaction:
            self._acquire_job_allocation_guard(transaction, job_text)
            queues = self._repository("QueueEntry", transaction)
            allocations = self._repository("GpuAllocation", transaction)
            entry = self._terminal_queue_entry_by_job(queues, job_text)
            if entry is None:
                raise LookupError("队列条目不存在")
            self._guard_cancel_cleanup(transaction, entry)
            active_allocations = self._list_active_job_gpu_allocations(allocations, job_text)
            release_compute(transaction, job_text)
            released = self._release_active_job_gpu_allocations(allocations, active_allocations)
            if entry.state == "done":
                result = QueueCompletionResult(
                    job_id=job_text,
                    entry=entry,
                    released_allocations=released,
                    settle_budget_after_commit=False,
                    already_done=True,
                )
            else:
                state_changed_at = datetime.now(timezone.utc)
                updated = queues.update(
                    _record_key(entry.id),
                    UpdateRecord({
                        "state": "done",
                        "last_error": error_text,
                        "state_changed_at": state_changed_at,
                    }),
                    expected_version=entry.version,
                )
                updated_entry = _strict_terminal_queue_update(
                    updated,
                    current=entry,
                    expected_state="done",
                    expected_last_error=error_text,
                    expected_state_changed_at=state_changed_at,
                    error_message="队列完成更新结果无效",
                )
                result = QueueCompletionResult(
                    job_id=job_text,
                    entry=updated_entry,
                    released_allocations=released,
                    settle_budget_after_commit=True,
                    already_done=False,
                )
        return result

    def recover_terminal_queue_orphan(
        self,
        *,
        job_id: str,
        expected_entry_id: str,
    ) -> QueueOrphanRecoveryResult:
        """原子释放 orphan 的活跃分配并完成仍处于 V1 候选状态的 QueueEntry。"""

        job_text = _strict_terminal_identity(job_id, field_name="job_id")
        expected_entry_text = _strict_terminal_identity(
            expected_entry_id,
            field_name="expected_entry_id",
        )
        with self.__data.transaction() as transaction:
            self._acquire_job_allocation_guard(transaction, job_text)
            queues = self._repository("QueueEntry", transaction)
            entry = self._terminal_queue_entry_by_job(queues, job_text)
            if entry is None:
                raise LookupError("queue orphan 队列条目不存在")
            self._guard_cancel_cleanup(transaction, entry)
            if entry.id != expected_entry_text or entry.job_id != job_text:
                raise ValueError("queue orphan 当前队列身份无效")
            if entry.state not in _QUEUE_ORPHAN_CANDIDATE_STATES:
                result = QueueOrphanRecoveryResult(
                    entry_id=entry.id,
                    job_id=job_text,
                    previous_state=entry.state,
                    final_state=entry.state,
                    released_allocations=0,
                    status="skipped",
                )
            else:
                guarded_entry = self._guard_queue_entry_allocation_mutation(
                    queues,
                    entry,
                )
                allocations = self._repository("GpuAllocation", transaction)
                active_allocations = self._list_active_job_gpu_allocations(allocations, job_text)
                release_compute(transaction, job_text)
                released = self._release_active_job_gpu_allocations(
                    allocations,
                    active_allocations,
                )
                state_changed_at = datetime.now(timezone.utc)
                updated = queues.update(
                    _record_key(guarded_entry.id),
                    UpdateRecord({
                        "state": "done",
                        "last_error": "orphan_queue_entry_recovered",
                        "state_changed_at": state_changed_at,
                    }),
                    expected_version=guarded_entry.version,
                )
                committed = _strict_terminal_queue_update(
                    updated,
                    current=guarded_entry,
                    expected_state="done",
                    expected_last_error="orphan_queue_entry_recovered",
                    expected_state_changed_at=state_changed_at,
                    error_message="queue orphan 队列更新结果无效",
                )
                result = QueueOrphanRecoveryResult(
                    entry_id=committed.id,
                    job_id=committed.job_id,
                    previous_state=entry.state,
                    final_state=committed.state,
                    released_allocations=released,
                    status="recovered",
                )
        return result

    def mark_queue_entry_blocked_no_runner(
        self,
        entry_id: object,
        *,
        runner_kind: str,
    ) -> QueueEntryRecord:
        """将仍在等待的队列条目标记为无可用 runner；外部同步留给调用方。"""
        kind = str(runner_kind).strip()
        if kind not in ALLOWED_RUNNER_KINDS:
            raise ValueError("runner 类型不受支持")
        with self.__data.transaction() as transaction:
            repository = self._repository("QueueEntry", transaction)
            record = repository.get(key=_record_key(entry_id))
            if record is None:
                raise LookupError("队列条目不存在")
            entry = QueueEntryRecord.from_dto(record)
            if entry.state != "waiting":
                return entry
            updated = repository.update(
                _record_key(entry.id),
                UpdateRecord({
                    "state": "done",
                    "attempts": entry.attempts + 1,
                    "last_error": f"no_runner:{kind}",
                    "state_changed_at": datetime.now(timezone.utc),
                }),
                expected_version=entry.version,
            )
        return QueueEntryRecord.from_dto(updated)

    def block_waiting_single_entry_no_runner(
        self,
        *,
        entry_id: str,
        job_id: str,
        runner_kind: str,
        expected_version: int,
    ) -> QueueEntryRecord:
        """严格完成仍为 waiting 的单条队列；外部状态同步由提交后适配器负责。"""

        entry_text = _strict_terminal_identity(entry_id, field_name="entry_id")
        job_text = _strict_terminal_identity(job_id, field_name="job_id")
        if type(runner_kind) is not str or runner_kind not in ALLOWED_RUNNER_KINDS:
            raise ValueError("runner 类型不受支持")
        version = _strict_terminal_int(
            expected_version,
            field_name="expected_version",
            minimum=1,
            maximum=_QUEUE_AGING_VERSION_MAX,
        )
        with self.__data.transaction() as transaction:
            self._acquire_job_allocation_guard(transaction, job_text)
            queues = self._repository("QueueEntry", transaction)
            raw_entry = queues.get(key=_record_key(entry_text))
            if raw_entry is None:
                raise LookupError("队列条目不存在")
            candidate = _strict_single_entry_dispatch_candidate(raw_entry)
            if (
                candidate.id != entry_text
                or candidate.job_id != job_text
                or candidate.state != "waiting"
                or candidate.version != version
            ):
                raise ValueError("no-runner 队列条目不匹配")
            current = _strict_terminal_queue_record(
                raw_entry,
                error_message="no-runner 队列记录无效",
            )
            current_idempotency_key = raw_entry.fields["idempotency_key"]
            state_changed_at = datetime.now(timezone.utc)
            last_error = f"no_runner:{runner_kind}"
            raw_updated = queues.update(
                _record_key(entry_text),
                UpdateRecord({
                    "state": "done",
                    "attempts": current.attempts + 1,
                    "last_error": last_error,
                    "state_changed_at": state_changed_at,
                }),
                expected_version=version,
            )
            committed = _strict_terminal_queue_record(
                raw_updated,
                error_message="no-runner 队列更新结果无效",
            )
            if (
                committed.id != current.id
                or committed.job_id != current.job_id
                or committed.priority != current.priority
                or committed.submitted_at != current.submitted_at
                or committed.state != "done"
                or committed.attempts != current.attempts + 1
                or committed.last_error != last_error
                or committed.state_changed_at != state_changed_at
                or committed.gang_id is not None
                or committed.version != current.version + 1
                or committed.created
                or raw_updated.fields["idempotency_key"] != current_idempotency_key
            ):
                raise ValueError("no-runner 队列更新结果无效")
        return committed

    def record_queue_entry_failure(
        self,
        entry_id: object,
        *,
        error_message: str,
    ) -> QueueFailureResult:
        """记录队列失败原因：快照复核后递增尝试次数，必要时回收 GPU 分配。

        allocating / dispatched 状态失败会退回 waiting 并释放分配；已 done 的
        条目直接返回而不重复回收。错误文本禁止伪造取消 marker 前缀。
        """
        error_text = str(error_message).strip()
        if not error_text or len(error_text) > 1_000:
            raise ValueError("队列失败原因无效")
        if error_text.startswith(CANCEL_INTENT_MARKER_PREFIX):
            raise ValueError("队列失败原因使用了保留取消 marker")
        entry_key = _record_key(entry_id)
        snapshot_record = self._repository("QueueEntry").get(key=entry_key)
        if snapshot_record is None:
            raise LookupError("队列条目不存在")
        snapshot = _strict_terminal_queue_record(
            snapshot_record,
            error_message="队列失败快照无效",
        )
        with self.__data.transaction() as transaction:
            self._acquire_job_allocation_guard(transaction, snapshot.job_id)
            queues = self._repository("QueueEntry", transaction)
            record = queues.get(key=entry_key)
            if record is None:
                raise LookupError("队列条目不存在")
            entry = _strict_terminal_queue_record(
                record,
                error_message="队列失败当前记录无效",
            )
            if entry != snapshot:
                raise ValueError("队列失败当前记录与快照不一致")
            self._guard_cancel_cleanup(transaction, entry)
            if entry.state == "done":
                return QueueFailureResult(entry=entry, released_allocations=0)
            release_allocations = entry.state in {"allocating", "dispatched"}
            released = 0
            if release_allocations:
                allocations = self._repository("GpuAllocation", transaction)
                active_allocations = self._list_active_job_gpu_allocations(allocations, entry.job_id)
                release_compute(transaction, entry.job_id)
                released = self._release_active_job_gpu_allocations(allocations, active_allocations)
            changes: dict[str, object] = {
                "attempts": entry.attempts + 1,
                "last_error": error_text,
            }
            if entry.state in {"allocating", "dispatched"}:
                changes["state"] = "waiting"
                changes["state_changed_at"] = datetime.now(timezone.utc)
            updated = queues.update(
                _record_key(entry.id),
                UpdateRecord(changes),
                expected_version=entry.version,
            )
        return QueueFailureResult(
            entry=QueueEntryRecord.from_dto(updated),
            released_allocations=released,
        )

    def begin_dispatch_ledger(self, intent, request):
        """开启派发台账：登记本次派发意图与请求，供后续 ACK / 补偿核销。"""
        from ..repositories.dispatch_ledger import begin
        return begin(self.__data,intent,request)

    def rebase_dispatch_commit(self, request):
        """按新基线重放派发提交，保证同一意图重放不会二次生效。"""
        from ..repositories.dispatch_ledger import commit_request
        return commit_request(self.__data,request)

    def expedite_dispatch_reconcile(self, handle):
        """Schedule the exact existing dispatch for reconciliation without reissuing it."""
        from ..repositories.dispatch_ledger import expedite_reconcile
        expedite_reconcile(self.__data, handle)

    def require_dispatch_reset_safe(self,job_id,dispatch_id):
        """确认该派发可以安全重置；存在未决副作用时拒绝。"""
        from ..repositories.dispatch_ledger import require_reset_safe
        require_reset_safe(self.__data,job_id,dispatch_id)

    def begin_dispatch_compensation(self,handle,error_type):
        """开启派发补偿：登记失败类型，后续按 handle 逐步回滚。"""
        from ..repositories.dispatch_ledger import begin_compensation
        begin_compensation(self.__data,handle,error_type)

    @staticmethod
    def complete_dispatch_compensation_in_transaction(transaction,handle):
        """在调用方事务内完成一段补偿，与业务写入共用同一提交点。"""
        from ..repositories.dispatch_ledger import compensate_in_transaction
        compensate_in_transaction(transaction,handle)

    def finalize_terminal_dispatch_compensation(self,handle):
        """终结补偿：把台账置为终态，不再接受新的补偿步骤。"""
        from ..repositories.dispatch_ledger import finish_terminal_compensation
        finish_terminal_compensation(self.__data,handle)

    def finish_dispatch_ledger(self, handle, phase):
        """按阶段收束派发台账，标记该次派发已结束。"""
        from ..repositories.dispatch_ledger import finish
        finish(self.__data,handle,phase)

    def record_venv_dispatch_identity(self, *, entry_id, job_id, project_id, dispatch_id, node_uuid, queue_entry_version):
        """落库 venv 派发身份，并复核队列条目仍是该任务的当前条目。"""
        with self.__data.transaction() as transaction:
            self._acquire_job_allocation_guard(transaction, job_id)
            entry = self._terminal_queue_entry_by_job(transaction.repository("QueueEntry"), job_id)
            if entry is None or entry.id != entry_id:
                raise ValueError("派发队列身份已变化")
            record_dispatch(transaction, entry=entry, job_id=job_id, project_id=project_id,
                            dispatch_id=dispatch_id, node_uuid=node_uuid, queue_entry_version=queue_entry_version)

    def recover_venv_preissue_dispatch(self, *, intent, dispatch_id, sync_job):
        """Requeue only a proven never-issued prepared Venv under the job guard."""
        from ..repositories.cancellation_fence import preissue_requeue_proof, record_preissue_requeue
        with self.__data.transaction() as transaction:
            self._acquire_job_allocation_guard(transaction, intent.job_id)
            entry = self._terminal_queue_entry_by_job(transaction.repository("QueueEntry"), intent.job_id)
            previous = preissue_requeue_proof(transaction, entry=entry, intent=intent, dispatch_id=dispatch_id)
            if previous is None:
                return False
            # Recheck the actual reserved allocation identities before release.
            allocations = self._list_active_job_gpu_allocations(transaction.repository("GpuAllocation"), intent.job_id)
            if (tuple(sorted(a.id for a in allocations)) != tuple(sorted(a.allocation_id for a in intent.allocations))
                    or any(a.state != "reserved" for a in allocations)):
                return False
            compute = tuple(active_reservations(transaction, DataFilter("job_id", "eq", intent.job_id)))
            if (not compute or len(compute) != 1 or str(compute[0].fields["node_uuid"]) != intent.node_uuid):
                return False
            self.requeue_queue_entry(job_id=intent.job_id, transaction=transaction, sync_job=sync_job)
            reset = transaction.repository("TrainingJob").get(key=RecordKey(intent.job_id), select=(
                "state", "runner_exec_handle", "runner_kind", "assigned_node_uuids_json", "assigned_gpu_alloc_ids_json",
            ))
            if (reset is None or reset.fields["state"] != "queued" or reset.version != intent.job_version + 2
                    or reset.fields["runner_exec_handle"] or reset.fields["runner_kind"]
                    or reset.fields["assigned_node_uuids_json"] or reset.fields["assigned_gpu_alloc_ids_json"]):
                raise PluginConflictError("未发起派发的重新入队状态未同步")
            record_preissue_requeue(transaction, intent=intent, previous=previous)
            return True

    @staticmethod
    def _guard_cancel_cleanup(transaction, entry, job_id=None):
        """在释放资源前校验取消清理凭据齐备，避免早于回执释放。"""
        target = entry.job_id if entry is not None else job_id
        if target is None:
            return
        if entry is not None and entry.last_error == CANCEL_CLEANUP_PENDING_MARKER:
            if pending_fence(transaction, target) is None:
                raise ValueError("取消清理标记缺少持久凭据")
        # 即使旧的管理式队列投影丢掉了 marker，Core 侧持久围栏仍会阻止
        # 在回执之前释放资源。
        from ..repositories.dispatch_ledger import require_issue_resolved
        require_issue_resolved(transaction,target,allow_venv_cleanup=True)
        require_cleanup(transaction, target)

    def cancel_queue_entry(
        self, *, job_id: str, transaction: DataTransaction | None = None,
    ) -> QueueCancellationResult:
        """原子取消一个队列条目，并返回提交后的明确副作用意图。

        已派发且仍持有活跃 GPU 的任务不能提前释放资源：它保持 dispatched，
        只让上层在提交后请求 runner 终止。其余状态在同一数据事务内释放
        分配并标记 done，随后由上层提交后结算预算。
        """
        job_text = _strict_terminal_identity(job_id, field_name="job_id")
        scope = self.__data.transaction() if transaction is None else nullcontext(transaction)
        with scope as active:
            if transaction is None:
                self._acquire_job_allocation_guard(active, job_text)
            transaction = active
            queues = self._repository("QueueEntry", transaction)
            allocations = self._repository("GpuAllocation", transaction)
            entry = self._terminal_queue_entry_by_job(queues, job_text)
            if entry is None:
                raise LookupError("队列条目不存在")
            if entry.state == "dispatched":
                from ..services.reliable_exit import current_exit_for_id
                if current_exit_for_id(transaction, job_text) is not None:
                    raise ValueError("训练进程已退出，正在保护日志和产物")
            if entry.state in {"allocating", "dispatched"}:
                fence = prepare_fence(transaction, entry, job_id=job_text)
                if fence is not None:
                    raw = mark_pending(transaction, entry, fence)
                    marked = raw if type(raw) is QueueEntryRecord else QueueEntryRecord.from_dto(raw)
                    return QueueCancellationResult(
                        job_id=job_text, entry=marked, previous_state=entry.state,
                        released_allocations=0, request_runner_cancellation_after_commit=True,
                        settle_budget_after_commit=False, already_done=False,
                    )
            self._guard_cancel_cleanup(transaction, entry)
            if entry.state == "done":
                # 条目已终态时仍可能有残留预留：派发准备失败、多次 stale
                # 候选判定或补偿重试耗尽都可能把条目先置 done，而 GPU 预留
                # 留在这里。若不顺手释放，这张卡就永久不可调度（实测一个
                # 失败任务泄漏一张卡后，资源池可用数归零）。
                leftover = self._list_active_job_gpu_allocations(allocations, job_text)
                released_leftover = self._release_active_job_gpu_allocations(
                    allocations, leftover,
                )
                result = QueueCancellationResult(
                    job_id=job_text,
                    entry=entry,
                    previous_state="done",
                    released_allocations=released_leftover,
                    request_runner_cancellation_after_commit=False,
                    settle_budget_after_commit=(
                        entry.last_error == CANCEL_SETTLEMENT_PENDING_MARKER
                    ),
                    already_done=True,
                )
            else:
                active_allocations = self._list_active_job_gpu_allocations(allocations, job_text)
            if entry.state == "dispatched":
                if entry.last_error == CANCEL_RUNNER_REQUESTED_MARKER:
                    result = QueueCancellationResult(
                        job_id=job_text,
                        entry=entry,
                        previous_state="dispatched",
                        released_allocations=0,
                        request_runner_cancellation_after_commit=True,
                        settle_budget_after_commit=False,
                        already_done=False,
                    )
                else:
                    updated = queues.update(
                        _record_key(entry.id),
                        UpdateRecord({"last_error": CANCEL_RUNNER_REQUESTED_MARKER}),
                        expected_version=entry.version,
                    )
                    updated_entry = _strict_terminal_queue_update(
                        updated,
                        current=entry,
                        expected_state="dispatched",
                        expected_last_error=CANCEL_RUNNER_REQUESTED_MARKER,
                        expected_state_changed_at=entry.state_changed_at,
                        error_message="队列取消标记更新结果无效",
                    )
                    result = QueueCancellationResult(
                        job_id=job_text,
                        entry=updated_entry,
                        previous_state="dispatched",
                        released_allocations=0,
                        request_runner_cancellation_after_commit=True,
                        settle_budget_after_commit=False,
                        already_done=False,
                    )
            elif entry.state != "done":
                release_compute(transaction, job_text)
                released = self._release_active_job_gpu_allocations(allocations, active_allocations)
                state_changed_at = datetime.now(timezone.utc)
                updated = queues.update(
                    _record_key(entry.id),
                    UpdateRecord({
                        "state": "done",
                        "last_error": CANCEL_SETTLEMENT_PENDING_MARKER,
                        "state_changed_at": state_changed_at,
                    }),
                    expected_version=entry.version,
                )
                updated_entry = _strict_terminal_queue_update(
                    updated,
                    current=entry,
                    expected_state="done",
                    expected_last_error=CANCEL_SETTLEMENT_PENDING_MARKER,
                    expected_state_changed_at=state_changed_at,
                    error_message="队列取消完成更新结果无效",
                )
                result = QueueCancellationResult(
                    job_id=job_text,
                    entry=updated_entry,
                    previous_state=entry.state,
                    released_allocations=released,
                    request_runner_cancellation_after_commit=False,
                    settle_budget_after_commit=True,
                    already_done=False,
                )
        return result

    def reserve_gpu_allocation(
        self,
        *,
        job_id: str,
        gpu_device_id: str,
        mig_slice_id: str,
    ) -> GpuAllocationRecord:
        """预留单张 GPU 或 MIG slice，是批量预留接口的单项便捷封装。"""
        return self.reserve_gpu_allocations(
            job_id=job_id,
            requests=(GpuAllocationRequest(gpu_device_id=gpu_device_id, mig_slice_id=mig_slice_id),),
        )[0]

    def reserve_gpu_allocations(
        self,
        *,
        job_id: str,
        requests: tuple[GpuAllocationRequest, ...],
    ) -> tuple[GpuAllocationRecord, ...]:
        """原子预留一组 GPU/MIG slice；任何冲突都不会留下部分预留。"""

        job_text = str(job_id).strip()
        requested = tuple(requests)
        if not job_text or not 1 <= len(requested) <= 500:
            raise ValueError("GPU 分配请求数量无效")
        if any(not isinstance(request, GpuAllocationRequest) for request in requested):
            raise TypeError("GPU 分配请求必须是冻结 DTO")
        pairs = tuple((request.gpu_device_id, request.mig_slice_id) for request in requested)
        if len(pairs) != len(set(pairs)):
            raise ValueError("GPU 分配请求不能重复设备或 MIG slice")
        with self.__data.transaction() as transaction:
            self._acquire_job_allocation_guard(transaction, job_text)
            queues = self._repository("QueueEntry", transaction)
            entry = self._terminal_queue_entry_by_job(queues, job_text)
            if entry is not None:
                if entry.state == "done":
                    raise ValueError("已完成队列条目不能创建 GPU 分配")
                self._guard_queue_entry_allocation_mutation(queues, entry)
            repository = self._repository("GpuAllocation", transaction)
            records = self._list_records(
                repository,
                filters=(
                    DataFilter(
                        "gpu_device",
                        "in",
                        tuple(sorted({request.gpu_device_id for request in requested})),
                    ),
                    DataFilter("state", "in", ("reserved", "active")),
                ),
                ordering=(DataSort("id"),),
                limit=5_000,
            )
            existing_by_pair: dict[tuple[str, str], GpuAllocationRecord] = {}
            for record in records:
                existing = GpuAllocationRecord.from_dto(record)
                for request in requested:
                    if request.gpu_device_id != existing.gpu_device_id:
                        continue
                    conflicts = (
                        request.mig_slice_id == ""
                        or existing.mig_slice_id == ""
                        or request.mig_slice_id == existing.mig_slice_id
                    )
                    if not conflicts:
                        continue
                    if existing.job_id != job_text:
                        raise ValueError("GPU slice 已被占用")
                    if request.mig_slice_id != existing.mig_slice_id:
                        raise ValueError("GPU whole-device 预留与 MIG slice 冲突")
                    existing_by_pair[(request.gpu_device_id, request.mig_slice_id)] = existing
            if entry is not None and entry.state == "dispatched" and any(pair not in existing_by_pair for pair in pairs):
                raise ValueError("已派发队列条目的资源绑定不可新增或恢复")
            reservations: list[GpuAllocationRecord] = []
            for request in requested:
                pair = (request.gpu_device_id, request.mig_slice_id)
                existing = existing_by_pair.get(pair)
                if existing is not None:
                    reservations.append(existing)
                    continue
                created = repository.create(
                    CreateRecord({
                        "gpu_device": request.gpu_device_id,
                        "job_id": job_text,
                        "state": "reserved",
                        "mig_slice_id": request.mig_slice_id,
                        "released_at": None,
                    }),
                    idempotency_key=(
                        f"gpu-allocation:{job_text}:{request.gpu_device_id}:"
                        f"{request.mig_slice_id or 'whole'}"
                    ),
                )
                reservations.append(GpuAllocationRecord.from_dto(created))
        return tuple(reservations)

    @staticmethod
    def _list_active_job_gpu_allocations(repository, job_id: str) -> tuple[GpuAllocationRecord, ...]:
        """分页读取任务的 reserved/active 分配，逐页校验元数据与 id 递增。"""
        error_message = "GPU 活跃分配查询结果无效"
        job_text = _strict_terminal_identity(job_id, field_name="job_id")
        allocations: list[GpuAllocationRecord] = []
        page_number = 1
        expected_total: int | None = None
        previous_id: str | None = None
        while True:
            page = repository.list(DataQuery(
                filters=(
                    DataFilter("job_id", "eq", job_text),
                    DataFilter("state", "in", ("reserved", "active")),
                ),
                ordering=(DataSort("id"),),
                page=page_number,
                page_size=500,
            ))
            if (
                type(page) is not PageDTO
                or type(page.page) is not int
                or page.page != page_number
                or type(page.page_size) is not int
                or page.page_size != 500
                or type(page.total) is not int
                or not 0 <= page.total <= 5_000
            ):
                raise ValueError(error_message)
            if expected_total is None:
                expected_total = page.total
            elif page.total != expected_total:
                raise ValueError(error_message)
            offset = (page_number - 1) * 500
            expected_page_length = min(500, max(expected_total - offset, 0))
            if len(page.records) != expected_page_length:
                raise ValueError(error_message)
            for record in page.records:
                try:
                    allocation = GpuAllocationRecord.from_dto(record)
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError(error_message) from exc
                if (
                    allocation.job_id != job_text
                    or allocation.state not in {"reserved", "active"}
                    or allocation.created is not False
                    or (previous_id is not None and allocation.id <= previous_id)
                ):
                    raise ValueError(error_message)
                allocations.append(allocation)
                previous_id = allocation.id
            if len(allocations) == expected_total:
                return tuple(allocations)
            page_number += 1

    @staticmethod
    def _release_active_job_gpu_allocations(repository, allocations: tuple[GpuAllocationRecord, ...]) -> int:
        """逐条 CAS 释放分配并校验结果；任一不符即抛错由事务回滚。"""
        released_at = datetime.now(timezone.utc)
        for allocation in allocations:
            updated = repository.update(
                _record_key(allocation.id),
                UpdateRecord({"state": "released", "released_at": released_at}),
                expected_version=allocation.version,
            )
            try:
                released = GpuAllocationRecord.from_dto(updated)
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("GPU 分配释放结果无效") from exc
            if (
                released.id != allocation.id
                or released.job_id != allocation.job_id
                or released.gpu_device_id != allocation.gpu_device_id
                or released.mig_slice_id != allocation.mig_slice_id
                or released.state != "released"
                or released.version != allocation.version + 1
                or released.released_at != released_at
                or released.created
            ):
                raise ValueError("GPU 分配释放结果无效")
        return len(allocations)

    def release_job_gpu_allocations(self, job_id: str) -> int:
        """释放任务全部活跃 GPU 分配与算力预留，返回释放数量。"""
        job_text = str(job_id).strip()
        if not job_text:
            raise ValueError("任务 ID 不能为空")
        with self.__data.transaction() as transaction:
            self._acquire_job_allocation_guard(transaction, job_text)
            current_queue = self._terminal_queue_entry_by_job(transaction.repository("QueueEntry"), job_text)
            self._guard_cancel_cleanup(transaction, current_queue, job_text)
            repository = self._repository("GpuAllocation", transaction)
            allocations = self._list_active_job_gpu_allocations(repository, job_text)
            release_compute(transaction, job_text)
            return self._release_active_job_gpu_allocations(repository, allocations)

    def recover_terminal_job_allocation_leak(
        self,
        *,
        job_id: str,
    ) -> AllocationLeakRecoveryResult:
        """原子恢复已终态任务遗留的 GPU 分配及其队列投影。

        训练核心的终态确认发生在调用该方法之前。此处不调用跨插件 API、事件或
        缓存；所有外部可见副作用必须根据返回结果在事务提交后执行。
        """

        job_text = _strict_queue_aging_text(job_id, field_name="job_id")
        with self.__data.transaction() as transaction:
            self._acquire_job_allocation_guard(transaction, job_text)
            current_queue = self._terminal_queue_entry_by_job(transaction.repository("QueueEntry"), job_text)
            self._guard_cancel_cleanup(transaction, current_queue, job_text)
            queues = self._repository("QueueEntry", transaction)
            allocations = self._repository("GpuAllocation", transaction)
            active_allocations = self._list_active_job_gpu_allocations(allocations, job_text)
            release_compute(transaction, job_text)
            released = self._release_active_job_gpu_allocations(allocations, active_allocations)
            entry = self._queue_entry_by_job(queues, job_text)
            if entry is not None:
                _strict_queue_aging_text(entry.id, field_name="entry_id")
                current_job_id = _strict_queue_aging_text(
                    entry.job_id,
                    field_name="entry.job_id",
                )
                _strict_queue_aging_int(
                    entry.version,
                    field_name="entry.version",
                    minimum=1,
                    maximum=_QUEUE_AGING_VERSION_MAX,
                )
                if current_job_id != job_text or entry.state not in _QUEUE_AGING_STATES:
                    raise ValueError("泄漏恢复当前队列身份或状态无效")
            queue_completed = entry is not None and entry.state != "done"
            if queue_completed:
                current_entry = entry
                state_changed_at = datetime.now(timezone.utc)
                updated = queues.update(
                    _record_key(current_entry.id),
                    UpdateRecord({
                        "state": "done",
                        "last_error": "allocation_leak_recovered",
                        "state_changed_at": state_changed_at,
                    }),
                    expected_version=current_entry.version,
                )
                entry = _strict_recovery_queue_update(
                    updated,
                    current=current_entry,
                    expected_job_id=job_text,
                    expected_state_changed_at=state_changed_at,
                )
                if (
                    entry.id != current_entry.id
                    or entry.job_id != job_text
                    or entry.state != "done"
                    or entry.version != current_entry.version + 1
                    or entry.submitted_at != current_entry.submitted_at
                    or entry.last_error != "allocation_leak_recovered"
                    or entry.state_changed_at != state_changed_at
                ):
                    raise ValueError("泄漏恢复队列更新结果无效")
            result = AllocationLeakRecoveryResult(
                job_id=job_text,
                entry=entry,
                released_allocations=released,
                queue_completed=queue_completed,
                already_recovered=released == 0 and not queue_completed,
            )
        return result

    def activate_job_gpu_allocations(self, job_id: str) -> int:
        """把任务的 reserved 分配分批激活为 active，返回激活数量。"""
        job_text = str(job_id).strip()
        if not job_text:
            raise ValueError("任务 ID 不能为空")
        activated = 0
        with self.__data.transaction() as transaction:
            self._acquire_job_allocation_guard(transaction, job_text)
            repository = self._repository("GpuAllocation", transaction)
            while True:
                page = repository.list(DataQuery(
                    filters=(
                        DataFilter("job_id", "eq", job_text),
                        DataFilter("state", "eq", "reserved"),
                    ),
                    ordering=(DataSort("id"),),
                    page_size=500,
                ))
                if not page.records:
                    break
                for record in page.records:
                    allocation = GpuAllocationRecord.from_dto(record)
                    repository.update(
                        _record_key(allocation.id),
                        UpdateRecord({"state": "active"}),
                        expected_version=allocation.version,
                    )
                    activated += 1
        return activated

    def list_job_gpu_allocations(
        self,
        job_id: str,
        *,
        limit: int = 5_000,
    ) -> tuple[GpuAllocationRecord, ...]:
        """按任务 ID 读取其全部 GPU 分配记录（含已释放），供审计与展示使用。"""
        job_text = str(job_id).strip()
        if not job_text:
            raise ValueError("任务 ID 不能为空")
        records = self._list_records(
            self._repository("GpuAllocation"),
            filters=(DataFilter("job_id", "eq", job_text),),
            ordering=(DataSort("id"),),
            limit=self._bounded_result_limit(limit),
        )
        return tuple(GpuAllocationRecord.from_dto(record) for record in records)

    def list_active_gpu_allocations(
        self,
        *,
        limit: int = 5_000,
    ) -> tuple[GpuAllocationRecord, ...]:
        """批量读取活跃分配，供容量聚合使用，避免对每块设备逐一查询。"""
        records = self._list_records(
            self._repository("GpuAllocation"),
            filters=(DataFilter("state", "in", ("reserved", "active")),),
            ordering=(DataSort("id"),),
            limit=self._bounded_result_limit(limit),
        )
        return tuple(GpuAllocationRecord.from_dto(record) for record in records)

    def active_allocation_counts_by_job(self) -> dict[str, int]:
        """返回已声明的活跃 GPU 分配按训练任务聚合计数。"""
        repository = self._repository("GpuAllocation")
        active_filter = DataFilter("state", "in", ("reserved", "active"))
        try:
            result = repository.query_named(NamedQueryRequest(
                name="active_allocation_counts_by_job",
                filters=DataPredicate.all_of(active_filter),
            ))
        except PluginQuotaError as error:
            if not str(error).endswith("命名查询分组数超过声明上限"):
                raise
            # The host grouping contract allows at most 500 groups. Fall back
            # only for that limit; other errors must not bypass the contract.
            records = self._strict_management_pages(
                repository,
                filters=(active_filter,),
                ordering=(DataSort("id"),),
                error_message="GPU 活跃分配超过完整聚合上限或分页结果变化",
            )
            counts: dict[str, int] = {}
            for record in records:
                job_id = _strict_inventory_identity(
                    record.fields.get("job_id"), field_name="job_id", max_characters=128,
                )
                if record.fields.get("state") not in ("reserved", "active"):
                    raise ValueError("GPU 活跃分配聚合行无效")
                counts[job_id] = counts.get(job_id, 0) + 1
            return counts
        error_message = "GPU 活跃分配聚合结果无效"
        if (
            type(result) is not PageDTO
            or type(result.records) is not tuple
            or type(result.page) is not int
            or result.page != 1
            or type(result.page_size) is not int
            or result.page_size != 500
            or type(result.total) is not int
            or not 0 <= result.total <= 500
            or len(result.records) != result.total
        ):
            raise ValueError(error_message)
        validated: list[tuple[str, int]] = []
        record_keys: set[int | str] = set()
        job_ids: set[str] = set()
        for record in result.records:
            if (
                type(record) is not RecordDTO
                or type(record.key) is not RecordKey
                or type(record.key.id) not in {int, str}
                or (type(record.key.id) is str and not record.key.id.strip())
                or record.key.id in record_keys
                or type(record.fields) is not MappingProxyType
                or record.version is not None
                or type(record.created) is not bool
                or record.created is not False
                or type(record.relations) is not MappingProxyType
                or bool(record.relations)
                or set(record.fields) != {"job_id", "value"}
            ):
                raise ValueError(error_message)
            job_id = _strict_inventory_identity(
                record.fields["job_id"],
                field_name="job_id",
                max_characters=128,
            )
            value = record.fields["value"]
            if type(value) is not int or not 1 <= value <= 5_000:
                raise ValueError("GPU 活跃分配聚合行无效")
            if job_id in job_ids:
                raise ValueError("GPU 活跃分配聚合存在重复任务")
            record_keys.add(record.key.id)
            job_ids.add(job_id)
            validated.append((job_id, value))
        if len(validated) != result.total:
            raise ValueError("GPU 活跃分配聚合结果无效")
        return dict(validated)

    def list_active_gpu_allocation_job_ids(self, *, limit: int) -> tuple[str, ...]:
        """以单次分组查询返回稳定、有界的活跃分配任务候选。"""

        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise ValueError("恢复扫描条目上限无效")
        return tuple(sorted(self.active_allocation_counts_by_job()))[:limit]

    def create_gang_set(
        self,
        *,
        root_job_id: str,
        expected_members: int,
        rendezvous_master_port: int,
    ) -> GangSetRecord:
        """创建 gang 协调状态；同一根任务已存在时直接返回既有记录。

        以 root_job_id 构造幂等键，成员数至少 2，端口需在 1 到 65535 之间。
        """
        root_job_text = str(root_job_id).strip()
        member_count = int(expected_members)
        port = int(rendezvous_master_port)
        if not root_job_text or member_count < 2 or not 1 <= port <= 65535:
            raise ValueError("GangSet 创建参数无效")
        with self.__data.transaction() as transaction:
            repository = self._repository("GangSet", transaction)
            page = repository.list(DataQuery(
                filters=(DataFilter("root_job_id", "eq", root_job_text),),
                page_size=1,
            ))
            if page.records:
                return GangSetRecord.from_dto(page.records[0])
            created = repository.create(
                CreateRecord({
                    "root_job_id": root_job_text,
                    "expected_members": member_count,
                    "members_ready": 0,
                    "members_completed": 0,
                    "rendezvous_master_addr": "",
                    "rendezvous_master_port": port,
                    "rendezvous_secret_redacted": "[REDACTED]",
                    "state": "forming",
                }),
                idempotency_key=f"gang-set:{root_job_text}",
            )
        return GangSetRecord.from_dto(created)

    def prepare_gang_dispatch(
        self,
        *,
        entry_id: object,
        expected_members: int,
        rendezvous_master_port: int,
    ) -> GangDispatchPreparation:
        """准备 gang 派发：建或复用 GangSet，并把根队列条目绑定到该 gang。

        条目已带 gang_id 时按参数一致性与状态做重放校验后直接返回；
        仍以 root_job_id 构造幂等键，避免重复建 GangSet。

        Args:
            entry_id: 根队列条目 ID。
            expected_members: 期望成员数，至少 2。
            rendezvous_master_port: rendezvous 主节点端口。

        Returns:
            GangSet 与其根队列条目的冻结投影。

        Raises:
            LookupError: 队列条目不存在。
            ValueError: 参数非法、重放参数冲突或条目状态不可准备。
        """
        member_count = int(expected_members)
        port = int(rendezvous_master_port)
        if member_count < 2 or not 1 <= port <= 65535:
            raise ValueError("GangSet 创建参数无效")
        with self.__data.transaction() as transaction:
            queues = self._repository("QueueEntry", transaction)
            gangs = self._repository("GangSet", transaction)
            record = queues.get(key=_record_key(entry_id))
            if record is None:
                raise LookupError("队列条目不存在")
            entry = QueueEntryRecord.from_dto(record)
            if entry.gang_id is not None:
                gang_record = gangs.get(key=_record_key(entry.gang_id))
                if gang_record is None:
                    raise ValueError("队列条目的 GangSet 不存在")
                gang = GangSetRecord.from_dto(gang_record)
                if (
                    gang.root_job_id != entry.job_id
                    or gang.expected_members != member_count
                    or gang.rendezvous_master_port != port
                    or entry.state not in {"allocating", "dispatched"}
                ):
                    raise ValueError("队列条目的 GangSet 重放参数冲突")
                return GangDispatchPreparation(gang=gang, entry=entry)
            if entry.state != "waiting":
                raise ValueError("队列条目当前不可准备 GangSet")
            existing = gangs.list(DataQuery(
                filters=(DataFilter("root_job_id", "eq", entry.job_id),),
                page_size=1,
            ))
            if existing.records:
                gang = GangSetRecord.from_dto(existing.records[0])
            else:
                created = gangs.create(
                    CreateRecord({
                        "root_job_id": entry.job_id,
                        "expected_members": member_count,
                        "members_ready": 0,
                        "members_completed": 0,
                        "rendezvous_master_addr": "",
                        "rendezvous_master_port": port,
                        "rendezvous_secret_redacted": "[REDACTED]",
                        "state": "forming",
                    }),
                    idempotency_key=f"gang-set:{entry.job_id}",
                )
                gang = GangSetRecord.from_dto(created)
            updated = queues.update(
                _record_key(entry.id),
                UpdateRecord({
                    "gang_id": gang.id,
                    "state": "allocating",
                    "attempts": entry.attempts + 1,
                    "last_error": "",
                    "state_changed_at": datetime.now(timezone.utc),
                }),
                expected_version=entry.version,
            )
        return GangDispatchPreparation(gang=gang, entry=QueueEntryRecord.from_dto(updated))

    def get_gang_set(self, gang_id: str) -> GangSetRecord:
        """读取受权 Gang 身份，供成员回执校验。"""
        record = self._repository('GangSet').get(key=_record_key(_strict_terminal_uuid(gang_id, field_name='gang_id')))
        if record is None:
            raise LookupError('GangSet 不存在')
        return GangSetRecord.from_dto(record)

    def list_gang_member_dispatch_plans(
        self,
        gang_id: object,
    ) -> tuple[GangMemberDispatchPlanRecord, ...]:
        """按稳定 rank 返回已提交成员计划，供崩溃恢复和幂等重放使用。"""

        gang_text = _strict_terminal_uuid(gang_id, field_name="gang_id")
        page = self._repository("GangMemberDispatchPlan").list(DataQuery(
            filters=(DataFilter("gang_id", "eq", gang_text),),
            ordering=(DataSort("rank"), DataSort("id")),
            page=1,
            page_size=500,
        ))
        if (
            type(page) is not PageDTO
            or type(page.total) is not int
            or not 0 <= page.total <= 500
            or len(page.records) != page.total
        ):
            raise ValueError("Gang member plan 分页响应无效")
        plans = tuple(
            GangMemberDispatchPlanRecord.from_dto(record)
            for record in page.records
        )
        if any(
            plan.gang_id != gang_text or plan.rank != rank
            for rank, plan in enumerate(plans)
        ):
            raise ValueError("Gang member plan rank 或身份无效")
        return plans

    def prepare_gang_dispatch_and_reserve_gpu_allocations(
        self,
        *,
        entry_id: object,
        job_id: str,
        expected_members: int,
        rendezvous_master_port: int,
        member_specs: tuple[GangMemberPlanSpec, ...],
        compute: ComputePlacement | None = None,
    ) -> GangQueueAllocationPreparation:
        """原子准备 GangSet、队列、GPU 分配和稳定成员计划。

        rendezvous secret、端口 cache claim、runner 事件和训练核心状态更新均由调用方
        在本方法成功返回后处理。此方法只写已声明的插件模型，失败时不会留下形成中
        GangSet、``allocating`` 队列、部分 GPU 分配或部分成员计划。
        """
        entry_text = _strict_terminal_identity(entry_id, field_name="entry_id")
        job_text = _strict_terminal_identity(job_id, field_name="job_id")
        member_count = _strict_terminal_int(
            expected_members,
            field_name="expected_members",
            minimum=2,
            maximum=500,
        )
        port = _strict_terminal_int(
            rendezvous_master_port,
            field_name="rendezvous_master_port",
            minimum=1,
            maximum=65_535,
        )
        if type(member_specs) is not tuple:
            raise TypeError("Gang member_specs 必须是精确 tuple")
        members = member_specs
        if (
            len(members) != member_count
        ):
            raise ValueError("Gang GPU 预留参数无效")
        if any(type(member) is not GangMemberPlanSpec for member in members):
            raise TypeError("Gang member 必须是精确 GangMemberPlanSpec")
        if tuple(member.rank for member in members) != tuple(range(member_count)):
            raise ValueError("Gang member rank 必须从零连续且按序")
        node_uuids = tuple(member.node_uuid for member in members)
        if len(node_uuids) != len(set(node_uuids)):
            raise ValueError("Gang member 节点不能重复")
        requested = tuple(
            selection
            for member in members
            for selection in member.selections
        )
        if len(requested) > 5_000:
            raise ValueError("Gang GPU 选择超过事务上限")
        pairs = tuple((item.gpu_device_id, item.mig_slice_id) for item in requested)
        if len(pairs) != len(set(pairs)):
            raise ValueError("Gang GPU 选择不能重复设备或 MIG slice")

        with self.__data.transaction() as transaction:
            self._acquire_job_allocation_guard(transaction, job_text)
            queues = self._repository("QueueEntry", transaction)
            gangs = self._repository("GangSet", transaction)
            devices = self._repository("GpuDevice", transaction)
            allocations = self._repository("GpuAllocation", transaction)
            plans = self._repository("GangMemberDispatchPlan", transaction)
            entry_record = queues.get(key=_record_key(entry_text))
            if entry_record is None:
                raise LookupError("队列条目不存在")
            entry = QueueEntryRecord.from_dto(entry_record)
            if entry.job_id != job_text:
                raise ValueError("队列条目与训练任务不匹配")

            if entry.gang_id is not None:
                gang_record = gangs.get(key=_record_key(entry.gang_id))
                if gang_record is None:
                    raise ValueError("队列条目的 GangSet 不存在")
                gang = GangSetRecord.from_dto(gang_record)
                if (
                    gang.root_job_id != job_text
                    or gang.expected_members != member_count
                    or gang.rendezvous_master_port != port
                    or gang.state not in {"forming", "dispatched", "ready"}
                    or entry.state != "allocating"
                ):
                    raise ValueError("Gang GPU 预留重放参数冲突")
                prepared_entry = self._guard_queue_entry_allocation_mutation(queues, entry)
                already_prepared = True
            else:
                if entry.state != "waiting":
                    raise ValueError("队列条目当前不可准备 GangSet")
                existing = gangs.list(DataQuery(
                    filters=(DataFilter("root_job_id", "eq", job_text),),
                    page_size=1,
                ))
                if existing.records:
                    gang = GangSetRecord.from_dto(existing.records[0])
                    if (
                        gang.expected_members != member_count
                        or gang.rendezvous_master_port != port
                        or gang.state != "forming"
                    ):
                        raise ValueError("已有 GangSet 参数冲突")
                else:
                    created = gangs.create(
                        CreateRecord({
                            "root_job_id": job_text,
                            "expected_members": member_count,
                            "members_ready": 0,
                            "members_completed": 0,
                            "rendezvous_master_addr": "",
                            "rendezvous_master_port": port,
                            "rendezvous_secret_redacted": "[REDACTED]",
                            "state": "forming",
                        }),
                        idempotency_key=f"gang-set:{job_text}",
                    )
                    gang = GangSetRecord.from_dto(created)
                updated_entry = queues.update(
                    _record_key(entry.id),
                    UpdateRecord({
                        "gang_id": gang.id,
                        "state": "allocating",
                        "attempts": entry.attempts + 1,
                        "last_error": "",
                        "state_changed_at": datetime.now(timezone.utc),
                    }),
                    expected_version=entry.version,
                )
                prepared_entry = QueueEntryRecord.from_dto(updated_entry)
                already_prepared = False

            if compute is not None:
                if set(node_uuids) != {node for node, _ in compute.nodes}:
                    raise GpuReservationConflict("分布式任务的资源预留与节点不匹配")
                reserve_compute(transaction, job_text, compute, replay=already_prepared)

            for member in members:
                for selection in member.selections:
                    device_record = devices.get(key=_record_key(selection.gpu_device_id))
                    if device_record is None:
                        raise ValueError("选择的 GPU 设备不存在")
                    device = GpuDeviceRecord.from_dto(device_record)
                    if device.version != selection.expected_device_version:
                        raise ValueError("选择的 GPU 设备版本已变化")
                    if device.state != "online" or device.node_uuid != member.node_uuid:
                        raise ValueError("选择的 GPU 设备节点或状态已变化")
                    if selection.mig_slice_id:
                        if (
                            not device.mig_enabled
                            or device.mig_parent_id is None
                            or device.accelerator_id != selection.mig_slice_id
                        ):
                            raise ValueError("选择的 MIG slice 已变化")
                    elif device.mig_enabled or device.mig_parent_id is not None:
                        raise ValueError("选择的 GPU 已切换为 MIG")

            existing_records = self._list_records(
                allocations,
                filters=(
                    DataFilter(
                        "gpu_device",
                        "in",
                        tuple(sorted({item.gpu_device_id for item in requested})),
                    ),
                    DataFilter("state", "in", ("reserved", "active")),
                ),
                ordering=(DataSort("id"),),
                limit=5_000,
            )
            existing_by_pair: dict[tuple[str, str], GpuAllocationRecord] = {}
            for record in existing_records:
                existing_allocation = GpuAllocationRecord.from_dto(record)
                for selection in requested:
                    if selection.gpu_device_id != existing_allocation.gpu_device_id:
                        continue
                    conflicts = (
                        selection.mig_slice_id == ""
                        or existing_allocation.mig_slice_id == ""
                        or selection.mig_slice_id == existing_allocation.mig_slice_id
                    )
                    if not conflicts:
                        continue
                    if existing_allocation.job_id != job_text:
                        raise ValueError("GPU slice 已被占用")
                    if selection.mig_slice_id != existing_allocation.mig_slice_id:
                        raise ValueError("GPU whole-device 预留与 MIG slice 冲突")
                    existing_by_pair[(selection.gpu_device_id, selection.mig_slice_id)] = existing_allocation

            reserved: list[GpuAllocationRecord] = []
            for selection in requested:
                pair = (selection.gpu_device_id, selection.mig_slice_id)
                existing_allocation = existing_by_pair.get(pair)
                if existing_allocation is not None:
                    reserved.append(existing_allocation)
                    continue
                created = allocations.create(
                    CreateRecord({
                        "gpu_device": selection.gpu_device_id,
                        "job_id": job_text,
                        "state": "reserved",
                        "mig_slice_id": selection.mig_slice_id,
                        "released_at": None,
                    }),
                    idempotency_key=(
                        f"gpu-allocation:{job_text}:{selection.gpu_device_id}:"
                        f"{selection.mig_slice_id or 'whole'}"
                    ),
                )
                reserved.append(GpuAllocationRecord.from_dto(created))

            initialized_at = datetime.now(timezone.utc) if not already_prepared else None
            reserved_by_pair = {
                (allocation.gpu_device_id, allocation.mig_slice_id): allocation
                for allocation in reserved
            }
            persisted_plans: list[GangMemberDispatchPlanRecord] = []
            previous_versions = {}
            if already_prepared:
                previous = plans.list(DataQuery(
                    filters=(DataFilter("gang_id", "eq", gang.id),), page_size=member_count,
                ))
                if previous.total != member_count or len(previous.records) != member_count:
                    raise ValueError("已准备的分布式成员计划缺失")
                previous_versions = {
                    plan.rank: plan.queue_entry_version
                    for plan in map(GangMemberDispatchPlanRecord.from_dto, previous.records)
                }
            for member in members:
                allocation_ids = tuple(
                    reserved_by_pair[
                        (selection.gpu_device_id, selection.mig_slice_id)
                    ].id
                    for selection in member.selections
                )
                dispatch_id = _gang_member_dispatch_id(
                    gang_id=gang.id,
                    rank=member.rank,
                    node_uuid=member.node_uuid,
                    allocation_ids=allocation_ids,
                    runner_kind=member.runner_kind,
                    runner_plugin_id=member.runner_plugin_id,
                )
                idempotency_key = f"gang-member-plan:{gang.id}:{member.rank}"
                queue_entry_version = previous_versions[member.rank] if already_prepared else prepared_entry.version
                raw_plan = plans.create(
                    CreateRecord({
                        "gang_id": gang.id,
                        "rank": member.rank,
                        "node_uuid": member.node_uuid,
                        "allocation_ids": list(allocation_ids),
                        "runner_kind": member.runner_kind,
                        "runner_plugin_id": member.runner_plugin_id,
                        "dispatch_id": dispatch_id,
                        "queue_entry_version": queue_entry_version,
                    }),
                    idempotency_key=idempotency_key,
                )
                plan = GangMemberDispatchPlanRecord.from_dto(raw_plan)
                if (
                    plan.gang_id != gang.id
                    or plan.rank != member.rank
                    or plan.node_uuid != member.node_uuid
                    or plan.allocation_ids != allocation_ids
                    or plan.runner_kind != member.runner_kind
                    or plan.runner_plugin_id != member.runner_plugin_id
                    or plan.dispatch_id != dispatch_id
                    or plan.queue_entry_version != queue_entry_version
                    or plan.idempotency_key != idempotency_key
                ):
                    raise ValueError("Gang member plan 重放参数冲突")
                persisted_plans.append(plan)

            persisted_page = plans.list(DataQuery(
                filters=(DataFilter("gang_id", "eq", gang.id),),
                ordering=(DataSort("rank"), DataSort("id")),
                page=1,
                page_size=member_count,
            ))
            if (
                type(persisted_page) is not PageDTO
                or type(persisted_page.total) is not int
                or persisted_page.total != member_count
                or len(persisted_page.records) != member_count
            ):
                raise ValueError("Gang member plan 数量不一致")
            canonical_plans = tuple(
                GangMemberDispatchPlanRecord.from_dto(record)
                for record in persisted_page.records
            )
            if tuple(plan.rank for plan in canonical_plans) != tuple(range(member_count)):
                raise ValueError("Gang member plan rank 不连续")
            for created_plan, listed_plan in zip(persisted_plans, canonical_plans):
                created_identity = (
                    created_plan.id,
                    created_plan.gang_id,
                    created_plan.rank,
                    created_plan.node_uuid,
                    created_plan.allocation_ids,
                    created_plan.runner_kind,
                    created_plan.runner_plugin_id,
                    created_plan.dispatch_id,
                    created_plan.queue_entry_version,
                    created_plan.version,
                    created_plan.idempotency_key,
                    created_plan.created_at,
                    created_plan.updated_at,
                )
                listed_identity = (
                    listed_plan.id,
                    listed_plan.gang_id,
                    listed_plan.rank,
                    listed_plan.node_uuid,
                    listed_plan.allocation_ids,
                    listed_plan.runner_kind,
                    listed_plan.runner_plugin_id,
                    listed_plan.dispatch_id,
                    listed_plan.queue_entry_version,
                    listed_plan.version,
                    listed_plan.idempotency_key,
                    listed_plan.created_at,
                    listed_plan.updated_at,
                )
                if created_identity != listed_identity:
                    raise ValueError("Gang member plan 列表响应不一致")
            if initialized_at is not None:
                persist_queue_lifecycle(transaction, entry, prepared_entry, initialized_at)

        return GangQueueAllocationPreparation(
            gang=gang,
            entry=prepared_entry,
            allocations=tuple(reserved),
            member_plans=canonical_plans,
            already_prepared=already_prepared,
        )

    @staticmethod
    def _rendezvous_utc_datetime(value: object, *, field_name: str) -> datetime:
        """要求入参是零偏移的精确 UTC 时间，并重建为规范 UTC 实例。"""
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

    @staticmethod
    def _strict_single_gang_secret_binding_page(
        page: object,
    ) -> GangRendezvousSecretBindingRecord | None:
        """校验绑定分页恰为 0 或 1 条，并严格解码该条记录。"""
        if (
            type(page) is not PageDTO
            or type(page.total) is not int
            or page.total not in {0, 1}
            or type(page.page) is not int
            or page.page != 1
            or type(page.page_size) is not int
            or page.page_size != 1
            or len(page.records) != page.total
        ):
            raise ValueError("Gang rendezvous Secret binding 分页无效")
        if not page.records:
            return None
        return GangRendezvousSecretBindingRecord.from_dto(
            page.records[0],
            expected_created=False,
        )

    def get_gang_rendezvous_secret_binding(
        self,
        gang_id: object,
    ) -> GangRendezvousSecretBindingRecord | None:
        """按 gang 读取当前 Secret 绑定；不存在时返回 None。"""
        gang_identity = _strict_terminal_uuid(gang_id, field_name="gang_id")
        bindings = self._repository("GangRendezvousSecretBinding")
        binding = self._strict_single_gang_secret_binding_page(bindings.list(DataQuery(
            filters=(DataFilter("gang_id", "eq", gang_identity),),
            ordering=(DataSort("gang_id"), DataSort("id")),
            page=1,
            page_size=1,
        )))
        if binding is not None and binding.gang_id != gang_identity:
            raise ValueError("Gang rendezvous Secret binding 身份不一致")
        return binding

    def bind_gang_rendezvous_secret_claim(
        self,
        *,
        gang_id: object,
        root_job_id: object,
        secret_ref: object,
        claim_id: object,
        claim_generation: object,
    ) -> GangRendezvousSecretBindingRecord:
        """绑定 gang 的 rendezvous Secret 认领身份，CAS 冲突时有界重试。

        Secret 引用必须是该 gang 的固定引用路径；已存在且完全一致的绑定为幂等重放。
        """
        gang_identity = _strict_terminal_uuid(gang_id, field_name="gang_id")
        root_job_identity = _strict_terminal_uuid(
            root_job_id,
            field_name="root_job_id",
        )
        claim_identity = _strict_terminal_uuid(claim_id, field_name="claim_id")
        generation = _strict_terminal_int(
            claim_generation,
            field_name="claim_generation",
            minimum=1,
            maximum=2**63 - 1,
        )
        expected_secret_ref = (
            "plugin-secret://training-core/gang-rendezvous/"
            f"{gang_identity}"
        )
        if type(secret_ref) is not str or secret_ref != expected_secret_ref:
            raise ValueError("Gang rendezvous SecretRef 无效")
        for attempt in range(_GANG_SECRET_BINDING_CAS_ATTEMPTS):
            try:
                return self._bind_gang_rendezvous_secret_claim_once(
                    gang_identity=gang_identity,
                    root_job_identity=root_job_identity,
                    secret_ref=expected_secret_ref,
                    claim_identity=claim_identity,
                    generation=generation,
                )
            except PluginConflictError:
                if attempt + 1 >= _GANG_SECRET_BINDING_CAS_ATTEMPTS:
                    raise
        raise AssertionError("unreachable gang Secret binding CAS retry")

    def _bind_gang_rendezvous_secret_claim_once(
        self,
        *,
        gang_identity: str,
        root_job_identity: str,
        secret_ref: str,
        claim_identity: str,
        generation: int,
    ) -> GangRendezvousSecretBindingRecord:
        """单轮绑定尝试：命中同值绑定即重放返回，否则要求 gang 处于 forming 再建单。"""
        idempotency_key = f"gang-secret-binding:{gang_identity}"
        with self.__data.transaction() as transaction:
            bindings = self._repository("GangRendezvousSecretBinding", transaction)
            existing = self._strict_single_gang_secret_binding_page(bindings.list(DataQuery(
                filters=(DataFilter("gang_id", "eq", gang_identity),),
                ordering=(DataSort("gang_id"), DataSort("id")),
                page=1,
                page_size=1,
            )))
            if existing is not None:
                if (
                    existing.gang_id == gang_identity
                    and existing.root_job_id == root_job_identity
                    and existing.secret_ref == secret_ref
                    and existing.claim_id == claim_identity
                    and existing.claim_generation == generation
                    and existing.state == "active"
                    and existing.idempotency_key == idempotency_key
                ):
                    return existing
                raise ValueError("Gang rendezvous Secret binding 重放事实冲突")

            gangs = self._repository("GangSet", transaction)
            gang_record = gangs.get(key=_record_key(gang_identity))
            if gang_record is None:
                raise LookupError("GangSet 不存在")
            gang = _strict_gang_member_gang_record(
                gang_record,
                expected_gang_id=gang_identity,
            )
            if gang.root_job_id != root_job_identity or gang.state != "forming":
                raise ValueError("GangSet 当前不可绑定 rendezvous Secret")
            created = GangRendezvousSecretBindingRecord.from_dto(
                bindings.create(
                    CreateRecord({
                        "gang_id": gang_identity,
                        "root_job_id": root_job_identity,
                        "secret_ref": secret_ref,
                        "claim_id": claim_identity,
                        "claim_generation": generation,
                        "state": "active",
                        "released_at": None,
                        "invalidated_at": None,
                        "invalid_reason": None,
                    }),
                    idempotency_key=idempotency_key,
                ),
                expected_created=None,
            )
            if (
                created.gang_id != gang_identity
                or created.root_job_id != root_job_identity
                or created.secret_ref != secret_ref
                or created.claim_id != claim_identity
                or created.claim_generation != generation
                or created.state != "active"
                or created.released_at is not None
                or created.invalidated_at is not None
                or created.invalid_reason is not None
                or created.idempotency_key != idempotency_key
            ):
                raise ValueError("Gang rendezvous Secret binding 创建响应不一致")
            return created

    def release_gang_rendezvous_secret_binding(
        self,
        *,
        gang_id: object,
        claim_id: object,
        claim_generation: object,
        released_at: datetime,
    ) -> GangRendezvousSecretBindingReleaseResult:
        """按认领身份释放 Secret 绑定；认领不匹配或已失效时判为 stale。"""
        gang_identity = _strict_terminal_uuid(gang_id, field_name="gang_id")
        claim_identity = _strict_terminal_uuid(claim_id, field_name="claim_id")
        generation = _strict_terminal_int(
            claim_generation,
            field_name="claim_generation",
            minimum=1,
            maximum=2**63 - 1,
        )
        release_time = self._rendezvous_utc_datetime(
            released_at,
            field_name="released_at",
        )
        for attempt in range(_GANG_SECRET_BINDING_CAS_ATTEMPTS):
            try:
                return self._release_gang_rendezvous_secret_binding_once(
                    gang_identity=gang_identity,
                    claim_identity=claim_identity,
                    generation=generation,
                    release_time=release_time,
                )
            except PluginConflictError:
                if attempt + 1 >= _GANG_SECRET_BINDING_CAS_ATTEMPTS:
                    raise
        raise AssertionError("unreachable gang Secret release CAS retry")

    def _release_gang_rendezvous_secret_binding_once(
        self,
        *,
        gang_identity: str,
        claim_identity: str,
        generation: int,
        release_time: datetime,
    ) -> GangRendezvousSecretBindingReleaseResult:
        """单轮释放尝试：区分已释放重放、认领过期与真正释放三种结论。"""
        with self.__data.transaction() as transaction:
            bindings = self._repository("GangRendezvousSecretBinding", transaction)
            binding = self._strict_single_gang_secret_binding_page(bindings.list(DataQuery(
                filters=(DataFilter("gang_id", "eq", gang_identity),),
                ordering=(DataSort("gang_id"), DataSort("id")),
                page=1,
                page_size=1,
            )))
            if binding is None:
                return GangRendezvousSecretBindingReleaseResult(
                    binding=None,
                    released=False,
                    replayed=False,
                    stale=True,
                )
            if (
                binding.claim_id != claim_identity
                or binding.claim_generation != generation
            ):
                return GangRendezvousSecretBindingReleaseResult(
                    binding=binding,
                    released=False,
                    replayed=False,
                    stale=True,
                )
            if binding.state == "released":
                return GangRendezvousSecretBindingReleaseResult(
                    binding=binding,
                    released=False,
                    replayed=True,
                    stale=False,
                )
            if binding.state == "invalid":
                return GangRendezvousSecretBindingReleaseResult(
                    binding=binding,
                    released=False,
                    replayed=False,
                    stale=True,
                )
            updated = GangRendezvousSecretBindingRecord.from_dto(
                bindings.update(
                    _record_key(binding.id),
                    UpdateRecord({
                        "state": "released",
                        "released_at": release_time,
                    }),
                    expected_version=binding.version,
                ),
                expected_created=False,
            )
            if (
                updated.id != binding.id
                or updated.gang_id != binding.gang_id
                or updated.root_job_id != binding.root_job_id
                or updated.secret_ref != binding.secret_ref
                or updated.claim_id != claim_identity
                or updated.claim_generation != generation
                or updated.state != "released"
                or updated.released_at != release_time
                or updated.invalidated_at is not None
                or updated.invalid_reason is not None
                or updated.version != binding.version + 1
                or updated.idempotency_key != binding.idempotency_key
                or updated.created_at != binding.created_at
            ):
                raise ValueError("Gang rendezvous Secret binding 释放响应不一致")
            return GangRendezvousSecretBindingReleaseResult(
                binding=updated,
                released=True,
                replayed=False,
                stale=False,
            )

    def invalidate_gang_rendezvous_secret_binding(
        self,
        *,
        gang_id: object,
        claim_id: object,
        claim_generation: object,
        invalidated_at: datetime,
        reason: object,
    ) -> GangRendezvousSecretBindingInvalidationResult:
        """按认领身份失效 Secret 绑定；已释放或认领不匹配时判为 stale。"""
        gang_identity = _strict_terminal_uuid(gang_id, field_name="gang_id")
        claim_identity = _strict_terminal_uuid(claim_id, field_name="claim_id")
        generation = _strict_terminal_int(
            claim_generation,
            field_name="claim_generation",
            minimum=1,
            maximum=2**63 - 1,
        )
        invalidation_time = self._rendezvous_utc_datetime(
            invalidated_at,
            field_name="invalidated_at",
        )
        if type(reason) is not str or reason not in _GANG_SECRET_BINDING_INVALID_REASONS:
            raise ValueError("Gang rendezvous Secret binding 失效原因无效")
        for attempt in range(_GANG_SECRET_BINDING_CAS_ATTEMPTS):
            try:
                return self._invalidate_gang_rendezvous_secret_binding_once(
                    gang_identity=gang_identity,
                    claim_identity=claim_identity,
                    generation=generation,
                    invalidation_time=invalidation_time,
                    reason=reason,
                )
            except PluginConflictError:
                if attempt + 1 >= _GANG_SECRET_BINDING_CAS_ATTEMPTS:
                    raise
        raise AssertionError("unreachable gang Secret invalidation CAS retry")

    def _invalidate_gang_rendezvous_secret_binding_once(
        self,
        *,
        gang_identity: str,
        claim_identity: str,
        generation: int,
        invalidation_time: datetime,
        reason: str,
    ) -> GangRendezvousSecretBindingInvalidationResult:
        """单轮失效尝试：区分已失效重放、认领过期与真正失效三种结论。"""
        with self.__data.transaction() as transaction:
            bindings = self._repository("GangRendezvousSecretBinding", transaction)
            binding = self._strict_single_gang_secret_binding_page(bindings.list(DataQuery(
                filters=(DataFilter("gang_id", "eq", gang_identity),),
                ordering=(DataSort("gang_id"), DataSort("id")),
                page=1,
                page_size=1,
            )))
            if binding is None:
                return GangRendezvousSecretBindingInvalidationResult(
                    binding=None,
                    invalidated=False,
                    replayed=False,
                    stale=True,
                )
            if (
                binding.claim_id != claim_identity
                or binding.claim_generation != generation
                or binding.state == "released"
            ):
                return GangRendezvousSecretBindingInvalidationResult(
                    binding=binding,
                    invalidated=False,
                    replayed=False,
                    stale=True,
                )
            if binding.state == "invalid":
                return GangRendezvousSecretBindingInvalidationResult(
                    binding=binding,
                    invalidated=False,
                    replayed=True,
                    stale=False,
                )
            updated = GangRendezvousSecretBindingRecord.from_dto(
                bindings.update(
                    _record_key(binding.id),
                    UpdateRecord({
                        "state": "invalid",
                        "invalidated_at": invalidation_time,
                        "invalid_reason": reason,
                    }),
                    expected_version=binding.version,
                ),
                expected_created=False,
            )
            if (
                updated.id != binding.id
                or updated.gang_id != binding.gang_id
                or updated.root_job_id != binding.root_job_id
                or updated.secret_ref != binding.secret_ref
                or updated.claim_id != claim_identity
                or updated.claim_generation != generation
                or updated.state != "invalid"
                or updated.released_at is not None
                or updated.invalidated_at != invalidation_time
                or updated.invalid_reason != reason
                or updated.version != binding.version + 1
                or updated.idempotency_key != binding.idempotency_key
                or updated.created_at != binding.created_at
            ):
                raise ValueError("Gang rendezvous Secret binding 失效响应不一致")
            return GangRendezvousSecretBindingInvalidationResult(
                binding=updated,
                invalidated=True,
                replayed=False,
                stale=False,
            )

    @staticmethod
    def _strict_rendezvous_port_page(
        page: object,
        *,
        page_size: int,
    ) -> tuple[GangRendezvousPortLeaseRecord, ...]:
        """校验端口租约分页元数据，并要求端口与主键唯一且按端口升序。"""
        if (
            type(page) is not PageDTO
            or type(page.total) is not int
            or not 0 <= page.total <= _RENDEZVOUS_PORT_COUNT
            or type(page.page) is not int
            or page.page != 1
            or type(page.page_size) is not int
            or page.page_size != page_size
            or len(page.records) != page.total
        ):
            raise ValueError("Gang rendezvous 端口租约分页无效")
        records = tuple(
            GangRendezvousPortLeaseRecord.from_dto(record, expected_created=False)
            for record in page.records
        )
        ports = tuple(record.port for record in records)
        record_ids = tuple(record.id for record in records)
        if (
            len(set(ports)) != len(ports)
            or len(set(record_ids)) != len(record_ids)
            or ports != tuple(sorted(ports))
        ):
            raise ValueError("Gang rendezvous 端口租约身份或顺序无效")
        return records

    @classmethod
    def _strict_single_rendezvous_port_page(
        cls,
        page: object,
    ) -> GangRendezvousPortLeaseRecord | None:
        """校验单租约分页恰为 0 或 1 条，并严格解码该条租约。"""
        if (
            type(page) is not PageDTO
            or type(page.total) is not int
            or page.total not in {0, 1}
            or type(page.page) is not int
            or page.page != 1
            or type(page.page_size) is not int
            or page.page_size != 1
            or len(page.records) != page.total
        ):
            raise ValueError("Gang rendezvous 单租约分页无效")
        if not page.records:
            return None
        return GangRendezvousPortLeaseRecord.from_dto(
            page.records[0],
            expected_created=False,
        )

    def claim_gang_rendezvous_port(
        self,
        *,
        owner_job_id: object,
        now: datetime,
        expires_at: datetime,
    ) -> GangRendezvousPortClaimResult:
        """以 DB 槽位 claim 端口；Redis 不是 owner 或恢复事实来源。"""

        owner = _strict_terminal_uuid(owner_job_id, field_name="owner_job_id")
        claimed_at = self._rendezvous_utc_datetime(now, field_name="now")
        expiry = self._rendezvous_utc_datetime(expires_at, field_name="expires_at")
        if not claimed_at < expiry <= claimed_at + timedelta(
            seconds=_RENDEZVOUS_PORT_MAX_LEASE_SECONDS
        ):
            raise ValueError("Gang rendezvous 端口租约期限无效")
        new_lease_id = str(uuid4())
        start_offset = int(sha256(owner.encode("utf-8")).hexdigest()[:8], 16) % (
            _RENDEZVOUS_PORT_COUNT
        )
        for attempt in range(_RENDEZVOUS_PORT_CAS_ATTEMPTS):
            try:
                return self._claim_gang_rendezvous_port_once(
                    owner_job_id=owner,
                    lease_id=new_lease_id,
                    now=claimed_at,
                    expires_at=expiry,
                    start_offset=start_offset,
                )
            except PluginConflictError:
                if attempt + 1 >= _RENDEZVOUS_PORT_CAS_ATTEMPTS:
                    raise
        raise AssertionError("unreachable rendezvous port CAS retry")

    def _claim_gang_rendezvous_port_once(
        self,
        *,
        owner_job_id: str,
        lease_id: str,
        now: datetime,
        expires_at: datetime,
        start_offset: int,
    ) -> GangRendezvousPortClaimResult:
        """单轮端口认领：优先重放自有租约，否则从哈希起点环形寻找空槽或过期槽。

        槽位以端口号构造幂等键，回收他人过期租约时递增 generation 做代次栅栏。
        """
        with self.__data.transaction() as transaction:
            leases = self._repository("GangRendezvousPortLease", transaction)
            records = self._strict_rendezvous_port_page(
                leases.list(DataQuery(
                    ordering=(DataSort("port"), DataSort("id")),
                    page=1,
                    page_size=_RENDEZVOUS_PORT_COUNT,
                )),
                page_size=_RENDEZVOUS_PORT_COUNT,
            )
            owned = tuple(
                record
                for record in records
                if record.state == "active"
                and record.active_owner_job_id == owner_job_id
            )
            if len(owned) > 1:
                raise ValueError("同一任务存在多个活动 rendezvous 端口")
            if owned and owned[0].expires_at > now:
                return GangRendezvousPortClaimResult(
                    lease=owned[0],
                    replayed=True,
                    reclaimed=False,
                )

            by_port = {record.port: record for record in records}
            ordered_ports = tuple(
                _RENDEZVOUS_PORT_MIN + ((start_offset + index) % _RENDEZVOUS_PORT_COUNT)
                for index in range(_RENDEZVOUS_PORT_COUNT)
            )
            if owned:
                candidate_port = owned[0].port
            else:
                candidate_port = next(
                    (
                        port
                        for port in ordered_ports
                        if port not in by_port
                        or by_port[port].state == "released"
                        or by_port[port].expires_at <= now
                    ),
                    None,
                )
            if candidate_port is None:
                raise RuntimeError("没有可用的 rendezvous 端口")
            existing = by_port.get(candidate_port)
            if existing is None:
                created = GangRendezvousPortLeaseRecord.from_dto(
                    leases.create(
                        CreateRecord({
                            "port": candidate_port,
                            "owner_job_id": owner_job_id,
                            "active_owner_job_id": owner_job_id,
                            "gang_id": None,
                            "lease_id": lease_id,
                            "generation": 1,
                            "state": "active",
                            "expires_at": expires_at,
                            "released_at": None,
                        }),
                        idempotency_key=f"rendezvous-port-slot:{candidate_port}",
                    ),
                    expected_created=True,
                )
                if (
                    created.port != candidate_port
                    or created.owner_job_id != owner_job_id
                    or created.active_owner_job_id != owner_job_id
                    or created.gang_id is not None
                    or created.lease_id != lease_id
                    or created.generation != 1
                    or created.state != "active"
                    or created.expires_at != expires_at
                    or created.version != 1
                ):
                    raise ValueError("Gang rendezvous 新端口租约身份不一致")
                return GangRendezvousPortClaimResult(
                    lease=created,
                    replayed=False,
                    reclaimed=False,
                )

            if existing.generation >= 2**63 - 1:
                raise ValueError("Gang rendezvous 端口 generation 已耗尽")
            updated = GangRendezvousPortLeaseRecord.from_dto(
                leases.update(
                    _record_key(existing.id),
                    UpdateRecord({
                        "owner_job_id": owner_job_id,
                        "active_owner_job_id": owner_job_id,
                        "gang_id": None,
                        "lease_id": lease_id,
                        "generation": existing.generation + 1,
                        "state": "active",
                        "expires_at": expires_at,
                        "released_at": None,
                    }),
                    expected_version=existing.version,
                ),
                expected_created=False,
            )
            if (
                updated.id != existing.id
                or updated.port != existing.port
                or updated.owner_job_id != owner_job_id
                or updated.active_owner_job_id != owner_job_id
                or updated.gang_id is not None
                or updated.lease_id != lease_id
                or updated.generation != existing.generation + 1
                or updated.state != "active"
                or updated.expires_at != expires_at
                or updated.version != existing.version + 1
            ):
                raise ValueError("Gang rendezvous 重领端口租约身份不一致")
            return GangRendezvousPortClaimResult(
                lease=updated,
                replayed=False,
                reclaimed=True,
            )

    def bind_gang_rendezvous_port(
        self,
        *,
        lease_id: object,
        generation: object,
        gang_id: object,
        now: datetime,
    ) -> GangRendezvousPortLeaseRecord:
        """把端口租约绑定到 GangSet，并要求租约代次、归属与 gang 参数一致。"""
        lease_identity = _strict_terminal_uuid(lease_id, field_name="lease_id")
        expected_generation = _strict_terminal_int(
            generation,
            field_name="generation",
            minimum=1,
            maximum=2**63 - 1,
        )
        gang_identity = _strict_terminal_uuid(gang_id, field_name="gang_id")
        bind_time = self._rendezvous_utc_datetime(now, field_name="now")
        for attempt in range(_RENDEZVOUS_PORT_CAS_ATTEMPTS):
            try:
                return self._bind_gang_rendezvous_port_once(
                    lease_identity=lease_identity,
                    expected_generation=expected_generation,
                    gang_identity=gang_identity,
                    bind_time=bind_time,
                )
            except PluginConflictError:
                if attempt + 1 >= _RENDEZVOUS_PORT_CAS_ATTEMPTS:
                    raise
        raise AssertionError("unreachable rendezvous bind CAS retry")

    def _bind_gang_rendezvous_port_once(
        self,
        *,
        lease_identity: str,
        expected_generation: int,
        gang_identity: str,
        bind_time: datetime,
    ) -> GangRendezvousPortLeaseRecord:
        """单轮绑定尝试：租约已绑定同一 gang 时幂等返回，否则校验后写入 gang_id。"""
        with self.__data.transaction() as transaction:
            leases = self._repository("GangRendezvousPortLease", transaction)
            gangs = self._repository("GangSet", transaction)
            lease = self._strict_single_rendezvous_port_page(leases.list(DataQuery(
                filters=(DataFilter("lease_id", "eq", lease_identity),),
                ordering=(DataSort("port"), DataSort("id")),
                page=1,
                page_size=1,
            )))
            if lease is None:
                raise LookupError("Gang rendezvous 端口租约不存在")
            if (
                lease.lease_id != lease_identity
                or lease.generation != expected_generation
                or lease.state != "active"
                or lease.active_owner_job_id != lease.owner_job_id
                or lease.expires_at <= bind_time
            ):
                raise ValueError("Gang rendezvous 端口租约已失效")
            gang_record = gangs.get(key=_record_key(gang_identity))
            if gang_record is None:
                raise LookupError("GangSet 不存在")
            gang = _strict_gang_member_gang_record(
                gang_record,
                expected_gang_id=gang_identity,
            )
            if (
                gang.root_job_id != lease.owner_job_id
                or gang.rendezvous_master_port != lease.port
                or gang.state not in {"forming", "dispatched", "ready"}
            ):
                raise ValueError("GangSet 与 rendezvous 端口租约不匹配")
            if lease.gang_id == gang_identity:
                return lease
            if lease.gang_id is not None:
                raise ValueError("Gang rendezvous 端口租约已绑定其他 GangSet")
            updated = GangRendezvousPortLeaseRecord.from_dto(
                leases.update(
                    _record_key(lease.id),
                    UpdateRecord({"gang_id": gang_identity}),
                    expected_version=lease.version,
                ),
                expected_created=False,
            )
            if (
                updated.id != lease.id
                or updated.port != lease.port
                or updated.owner_job_id != lease.owner_job_id
                or updated.active_owner_job_id != lease.active_owner_job_id
                or updated.lease_id != lease.lease_id
                or updated.generation != lease.generation
                or updated.gang_id != gang_identity
                or updated.state != "active"
                or updated.expires_at != lease.expires_at
                or updated.version != lease.version + 1
            ):
                raise ValueError("Gang rendezvous 端口租约绑定响应不一致")
            return updated

    def release_gang_rendezvous_port(
        self,
        *,
        owner_job_id: object,
        lease_id: object,
        generation: object,
        released_at: datetime,
    ) -> GangRendezvousPortReleaseResult:
        """释放端口租约；owner、lease_id 与代次任一不匹配即判为 stale。"""
        owner = _strict_terminal_uuid(owner_job_id, field_name="owner_job_id")
        lease_identity = _strict_terminal_uuid(lease_id, field_name="lease_id")
        expected_generation = _strict_terminal_int(
            generation,
            field_name="generation",
            minimum=1,
            maximum=2**63 - 1,
        )
        release_time = self._rendezvous_utc_datetime(
            released_at,
            field_name="released_at",
        )
        for attempt in range(_RENDEZVOUS_PORT_CAS_ATTEMPTS):
            try:
                return self._release_gang_rendezvous_port_once(
                    owner=owner,
                    lease_identity=lease_identity,
                    expected_generation=expected_generation,
                    release_time=release_time,
                )
            except PluginConflictError:
                if attempt + 1 >= _RENDEZVOUS_PORT_CAS_ATTEMPTS:
                    raise
        raise AssertionError("unreachable rendezvous release CAS retry")

    def _release_gang_rendezvous_port_once(
        self,
        *,
        owner: str,
        lease_identity: str,
        expected_generation: int,
        release_time: datetime,
    ) -> GangRendezvousPortReleaseResult:
        """单轮释放尝试：区分已释放重放、身份过期与真正释放三种结论。"""
        with self.__data.transaction() as transaction:
            leases = self._repository("GangRendezvousPortLease", transaction)
            lease = self._strict_single_rendezvous_port_page(leases.list(DataQuery(
                filters=(DataFilter("lease_id", "eq", lease_identity),),
                ordering=(DataSort("port"), DataSort("id")),
                page=1,
                page_size=1,
            )))
            if lease is None:
                return GangRendezvousPortReleaseResult(
                    lease=None,
                    released=False,
                    replayed=False,
                    stale=True,
                )
            if (
                lease.owner_job_id != owner
                or lease.lease_id != lease_identity
                or lease.generation != expected_generation
            ):
                return GangRendezvousPortReleaseResult(
                    lease=lease,
                    released=False,
                    replayed=False,
                    stale=True,
                )
            if lease.state == "released":
                return GangRendezvousPortReleaseResult(
                    lease=lease,
                    released=False,
                    replayed=True,
                    stale=False,
                )
            updated = GangRendezvousPortLeaseRecord.from_dto(
                leases.update(
                    _record_key(lease.id),
                    UpdateRecord({
                        "active_owner_job_id": None,
                        "state": "released",
                        "released_at": release_time,
                    }),
                    expected_version=lease.version,
                ),
                expected_created=False,
            )
            if (
                updated.id != lease.id
                or updated.port != lease.port
                or updated.owner_job_id != owner
                or updated.active_owner_job_id is not None
                or updated.gang_id != lease.gang_id
                or updated.lease_id != lease_identity
                or updated.generation != expected_generation
                or updated.state != "released"
                or updated.released_at != release_time
                or updated.expires_at != lease.expires_at
                or updated.version != lease.version + 1
            ):
                raise ValueError("Gang rendezvous 端口释放响应不一致")
            return GangRendezvousPortReleaseResult(
                lease=updated,
                released=True,
                replayed=False,
                stale=False,
            )

    def release_gang_rendezvous_port_for_gang(
        self,
        *,
        gang_id: object,
        released_at: datetime,
    ) -> GangRendezvousPortReleaseResult:
        """释放绑定到指定 Gang 的持久化端口租约。

        这里的查询只是恢复用的索引；真正的归属仍由 ``release_gang_rendezvous_port``
        按不可变的租约 ID 与 generation 做栅栏校验。

        Args:
            gang_id: Gang 身份，必须是合法 UUID。
            released_at: 释放时间。

        Returns:
            释放结果；未找到租约时标记为 stale，未找到或身份不一致时不会误删他人租约。

        Raises:
            ValueError: gang_id 非法，或查到的租约绑定的 Gang 身份不一致。
        """

        gang_identity = _strict_terminal_uuid(gang_id, field_name="gang_id")
        leases = self._repository("GangRendezvousPortLease")
        lease = self._strict_single_rendezvous_port_page(leases.list(DataQuery(
            filters=(DataFilter("gang_id", "eq", gang_identity),),
            ordering=(DataSort("port"), DataSort("id")),
            page=1,
            page_size=1,
        )))
        if lease is None:
            return GangRendezvousPortReleaseResult(
                lease=None,
                released=False,
                replayed=False,
                stale=True,
            )
        if lease.gang_id != gang_identity:
            raise ValueError("Gang rendezvous 端口租约绑定身份不一致")
        return self.release_gang_rendezvous_port(
            owner_job_id=lease.owner_job_id,
            lease_id=lease.lease_id,
            generation=lease.generation,
            released_at=released_at,
        )

    def reconcile_expired_gang_rendezvous_ports(
        self,
        *,
        now: datetime,
    ) -> tuple[GangRendezvousPortLeaseRecord, ...]:
        """回收所有已过期的活动端口租约，返回本轮实际释放的租约。"""
        current_time = self._rendezvous_utc_datetime(now, field_name="now")
        leases = self._repository("GangRendezvousPortLease")
        records = self._strict_rendezvous_port_page(
            leases.list(DataQuery(
                filters=(
                    DataFilter("state", "eq", "active"),
                    DataFilter("expires_at", "lte", current_time),
                ),
                ordering=(DataSort("port"), DataSort("id")),
                page=1,
                page_size=_RENDEZVOUS_PORT_COUNT,
            )),
            page_size=_RENDEZVOUS_PORT_COUNT,
        )
        released: list[GangRendezvousPortLeaseRecord] = []
        for lease in records:
            result = self.release_gang_rendezvous_port(
                owner_job_id=lease.owner_job_id,
                lease_id=lease.lease_id,
                generation=lease.generation,
                released_at=current_time,
            )
            if result.released and result.lease is not None:
                released.append(result.lease)
        return tuple(released)

    def mark_gang_dispatched(
        self,
        gang_id: object,
        *,
        rendezvous_master_addr: str,
    ) -> GangSetRecord:
        """把 gang 置为 dispatched 并记录 rendezvous 主地址；同地址重放幂等。"""
        address = str(rendezvous_master_addr).strip()
        if not address or len(address) > 255:
            raise ValueError("GangSet rendezvous 地址无效")
        with self.__data.transaction() as transaction:
            repository = self._repository("GangSet", transaction)
            record = repository.get(key=_record_key(gang_id))
            if record is None:
                raise LookupError("GangSet 不存在")
            gang = GangSetRecord.from_dto(record)
            if gang.state == "dispatched":
                if gang.rendezvous_master_addr == address:
                    return gang
                raise ValueError("GangSet 已用其他 rendezvous 地址派发")
            if gang.state != "forming":
                raise ValueError("GangSet 当前不可派发")
            updated = repository.update(
                _record_key(gang.id),
                UpdateRecord({"state": "dispatched", "rendezvous_master_addr": address}),
                expected_version=gang.version,
            )
        return GangSetRecord.from_dto(updated)

    def _record_gang_member_state(
        self,
        gang_id: object,
        member_id: object,
        *,
        phase: str,
        outcome: str = "completed",
    ) -> GangMemberStateResult:
        """记录成员阶段事实并推进 GangSet 计数，CAS 冲突时有界重试。

        幂等键由阶段、gang 与成员 ID 摘要构成，保证同一成员同一阶段只计一次。
        """
        if phase not in {"ready", "completed"} or outcome not in {"completed", "failed", "cancelled"}:
            raise ValueError("Gang 成员阶段不受支持")
        gang_id_text = _strict_terminal_uuid(gang_id, field_name="gang_id")
        member_id_text = _strict_terminal_identity(member_id, field_name="member_id")
        idempotency_key = (
            f"gang-member:{phase}:{gang_id_text}:"
            f"{sha256(member_id_text.encode('utf-8')).hexdigest()}"
        )
        for attempt in range(_GANG_MEMBER_CAS_ATTEMPTS):
            try:
                return self._record_gang_member_state_once(
                    gang_id_text=gang_id_text,
                    member_id_text=member_id_text,
                    phase=phase,
                    idempotency_key=idempotency_key,
                    outcome=outcome,
                )
            except PluginConflictError:
                if attempt + 1 >= _GANG_MEMBER_CAS_ATTEMPTS:
                    raise
        raise AssertionError("unreachable gang member CAS retry")

    def _record_gang_member_state_once(
        self,
        *,
        gang_id_text: str,
        member_id_text: str,
        phase: str,
        idempotency_key: str,
        outcome: str,
    ) -> GangMemberStateResult:
        """单轮成员阶段记录：先落幂等事实，命中既有事实则按重放返回。

        计数打满期望成员数时同步推进 GangSet 状态；aborted 的 gang 不再受理。
        """
        counter = "members_ready" if phase == "ready" else "members_completed"
        terminal_state = phase
        allowed_states = {"dispatched"} if phase == "ready" else {"dispatched", "ready"}
        with self.__data.transaction() as transaction:
            gangs = self._repository("GangSet", transaction)
            facts = self._repository("GangMemberStateFact", transaction)
            record = gangs.get(key=_record_key(gang_id_text))
            if record is None:
                raise LookupError("GangSet 不存在")
            gang = _strict_gang_member_gang_record(
                record,
                expected_gang_id=gang_id_text,
            )
            if gang.state == "aborted":
                return GangMemberStateResult(
                    gang=gang,
                    member_id=member_id_text,
                    phase=phase,
                    applied=False,
                    replayed=False,
                )
            fact = GangMemberStateFactRecord.from_dto(
                facts.create(
                    CreateRecord({
                        "gang_id": gang.id,
                        "member_id": member_id_text,
                        "phase": phase,
                    }),
                    idempotency_key=idempotency_key,
                ),
                expected_gang_id=gang.id,
                expected_member_id=member_id_text,
                expected_phase=phase,
                expected_idempotency_key=idempotency_key,
            )
            if not fact.created:
                refreshed_record = gangs.get(key=_record_key(gang_id_text))
                if refreshed_record is None:
                    raise ValueError("GangSet 在成员事实重放期间消失")
                refreshed = _strict_gang_member_gang_record(
                    refreshed_record,
                    expected_gang_id=gang_id_text,
                )
                refreshed_count = (
                    refreshed.members_ready
                    if counter == "members_ready"
                    else refreshed.members_completed
                )
                if refreshed_count < 1:
                    raise ValueError("Gang member fact 与 GangSet 计数不一致")
                return GangMemberStateResult(
                    gang=refreshed,
                    member_id=member_id_text,
                    phase=phase,
                    applied=False,
                    replayed=True,
                )
            if gang.state not in allowed_states:
                raise ValueError("GangSet 当前不可记录成员阶段")
            current_count = gang.members_ready if counter == "members_ready" else gang.members_completed
            if current_count >= gang.expected_members:
                raise ValueError("GangSet 成员计数已满")
            if phase == "completed" and outcome != "completed":
                facts.create(
                    CreateRecord({"gang_id": gang.id, "member_id": member_id_text, "phase": outcome}),
                    idempotency_key=f"{outcome}:{idempotency_key}",
                )
            changes: dict[str, object] = {counter: current_count + 1}
            if current_count + 1 >= gang.expected_members:
                changes["state"] = terminal_state
            updated = gangs.update(
                _record_key(gang.id),
                UpdateRecord(changes),
                expected_version=gang.version,
            )
        return GangMemberStateResult(
            gang=_strict_gang_member_gang_record(
                updated,
                expected_gang_id=gang_id_text,
            ),
            member_id=member_id_text,
            phase=phase,
            applied=True,
            replayed=False,
        )

    def mark_gang_member_ready(
        self,
        gang_id: object,
        member_id: object,
    ) -> GangMemberStateResult:
        """记录单个成员进入 ready 阶段。"""
        return self._record_gang_member_state(gang_id, member_id, phase="ready")

    def mark_gang_member_completed(
        self,
        gang_id: object,
        member_id: object,
        *,
        outcome: str = "completed",
    ) -> GangMemberStateResult:
        """记录单个成员完成阶段，并附带 completed / failed / cancelled 结局。"""
        return self._record_gang_member_state(gang_id, member_id, phase="completed", outcome=outcome)

    def gang_terminal_outcome(self, gang_id: str) -> str:
        """读取 gang 的终态结局：存在 failed 或 cancelled 成员事实时以其为准。"""
        facts = self._repository("GangMemberStateFact")
        for outcome in ("failed", "cancelled"):
            result = facts.list(DataQuery(
                filters=(DataFilter("gang_id", "eq", gang_id), DataFilter("phase", "eq", outcome)),
                page_size=1,
            ))
            if result.records:
                return outcome
        return "completed"

    @staticmethod
    def _list_gang_queue_entries(gangs, gang_id: str) -> tuple[QueueEntryRecord, ...]:
        """经声明的 ``GangSet.queue_entries`` 反向关系分页读取成员。"""

        entries: list[QueueEntryRecord] = []
        page_number = 1
        while True:
            related = gangs.related(
                _record_key(gang_id),
                relation="queue_entries",
                query=DataQuery(
                    ordering=(DataSort("id"),),
                    page=page_number,
                    page_size=500,
                ),
            )
            if not isinstance(related, PageDTO):
                raise ValueError("GangSet queue_entries 关系声明无效")
            entries.extend(QueueEntryRecord.from_dto(record) for record in related.records)
            if len(entries) >= related.total or len(related.records) < 500:
                return tuple(entries)
            if len(entries) >= 5_000:
                raise ValueError("GangSet 队列成员超过上限")
            page_number += 1

    def abort_gang_and_release_members(self, gang_id: object) -> GangCancellationResult:
        """原子中止 Gang 并回收其声明反向关系内的队列与 GPU 分配。

        rendezvous secret 与端口属于缓存外部副作用；仅在数据事务成功后由调用方根据
        ``release_rendezvous_after_commit`` 清理。该方法不发布 runner 事件或调用训练核心。
        """

        gang_key = _record_key(gang_id)
        snapshot_gangs = self._repository("GangSet")
        snapshot_record = snapshot_gangs.get(key=gang_key)
        if snapshot_record is None:
            raise LookupError("GangSet 不存在")
        snapshot_gang = GangSetRecord.from_dto(snapshot_record)
        if snapshot_gang.state == "aborted":
            return GangCancellationResult(
                gang=snapshot_gang,
                members=(),
                released_allocations=0,
                release_rendezvous_after_commit=False,
                already_aborted=True,
            )
        snapshot_members = self._list_gang_queue_entries(
            snapshot_gangs,
            snapshot_gang.id,
        )
        job_ids = tuple(sorted({member.job_id for member in snapshot_members}))
        if len(job_ids) != len(snapshot_members):
            raise ValueError("GangSet 成员任务身份重复")

        with self.__data.transaction() as transaction:
            for job_id in job_ids:
                self._acquire_job_allocation_guard(transaction, job_id)
            gangs = self._repository("GangSet", transaction)
            record = gangs.get(key=gang_key)
            if record is None:
                raise LookupError("GangSet 不存在")
            gang = GangSetRecord.from_dto(record)
            members = self._list_gang_queue_entries(gangs, gang.id)
            if gang != snapshot_gang or members != snapshot_members:
                raise ValueError("GangSet 当前记录或成员与快照不一致")
            queues = self._repository("QueueEntry", transaction)
            allocations = self._repository("GpuAllocation", transaction)
            completed_members: list[QueueEntryRecord] = []
            released = 0
            for member in members:
                active_allocations = self._list_active_job_gpu_allocations(allocations, member.job_id)
                release_compute(transaction, member.job_id)
                released += self._release_active_job_gpu_allocations(allocations, active_allocations)
                if member.state == "done":
                    completed_members.append(member)
                    continue
                updated_entry = queues.update(
                    _record_key(member.id),
                    UpdateRecord({
                        "state": "done",
                        "last_error": "gang_cancelled",
                        "state_changed_at": datetime.now(timezone.utc),
                    }),
                    expected_version=member.version,
                )
                completed_members.append(QueueEntryRecord.from_dto(updated_entry))
            updated_gang = gangs.update(
                _record_key(gang.id),
                UpdateRecord({"state": "aborted"}),
                expected_version=gang.version,
            )
        return GangCancellationResult(
            gang=GangSetRecord.from_dto(updated_gang),
            members=tuple(completed_members),
            released_allocations=released,
            release_rendezvous_after_commit=True,
            already_aborted=False,
        )

    def abort_gang(self, gang_id: object) -> GangSetRecord:
        """把 gang 置为 aborted；已中止时幂等返回，不再重复写入。"""
        with self.__data.transaction() as transaction:
            repository = self._repository("GangSet", transaction)
            record = repository.get(key=_record_key(gang_id))
            if record is None:
                raise LookupError("GangSet 不存在")
            gang = GangSetRecord.from_dto(record)
            if gang.state == "aborted":
                return gang
            updated = repository.update(
                _record_key(gang.id),
                UpdateRecord({"state": "aborted"}),
                expected_version=gang.version,
            )
        return GangSetRecord.from_dto(updated)

    @staticmethod
    def _resource_pool_values(
        *,
        slug: str,
        name: str,
        description: str,
        enabled: bool,
        accelerator_backend: str,
        vendor: str,
        architecture: str,
        generation: str,
        sdk_family: str,
        min_sdk_version: str,
        min_compute_capability: str,
        created_by_user_id: int | None,
    ) -> dict[str, object]:
        """校验资源池写入取值：slug、名称、能力字段长度与创建人合法性。"""
        slug_text = _strict_resource_pool_slug(slug)
        name_text = str(name).strip()
        if (
            not name_text
            or len(name_text) > 128
        ):
            raise ValueError("资源池 slug 和名称不能为空")
        capability_values = {
            "accelerator_backend": str(accelerator_backend or ""),
            "vendor": str(vendor or ""),
            "architecture": str(architecture or ""),
            "generation": str(generation or ""),
            "sdk_family": str(sdk_family or ""),
            "min_sdk_version": str(min_sdk_version or ""),
            "min_compute_capability": str(min_compute_capability or ""),
        }
        maximum_lengths = {
            "accelerator_backend": 32,
            "vendor": 32,
            "architecture": 64,
            "generation": 64,
            "sdk_family": 32,
            "min_sdk_version": 32,
            "min_compute_capability": 32,
        }
        if any(len(capability_values[field]) > maximum_lengths[field] for field in capability_values):
            raise ValueError("资源池能力字段长度无效")
        if isinstance(created_by_user_id, bool) or (
            created_by_user_id is not None and int(created_by_user_id) <= 0
        ):
            raise ValueError("资源池创建人无效")
        return {
            "slug": slug_text,
            "name": name_text,
            "description": str(description or ""),
            "enabled": bool(enabled),
            **capability_values,
            "created_by_user_id": (
                int(created_by_user_id) if created_by_user_id is not None else None
            ),
        }

    @staticmethod
    def _bounded_result_limit(value: int) -> int:
        """把查询条数收敛到 1 到 5000 的有界区间。"""
        limit = int(value)
        if not 1 <= limit <= 5_000:
            raise ValueError("查询数量必须在 1 到 5000 之间")
        return limit

    @staticmethod
    def _list_records(
        repository,
        *,
        filters: tuple[DataFilter, ...],
        predicate: DataPredicate | None = None,
        ordering: tuple[DataSort, ...],
        limit: int,
    ) -> tuple[RecordDTO, ...]:
        """按 500 条一页迭代读取直到取满 limit 或数据耗尽，并截断到 limit。"""
        records: list[RecordDTO] = []
        page_number = 1
        page_size = min(500, limit)
        while len(records) < limit:
            page = repository.list(DataQuery(
                filters=filters,
                predicate=predicate,
                ordering=ordering,
                page=page_number,
                page_size=page_size,
            ))
            records.extend(page.records)
            if len(records) >= page.total or len(page.records) < page_size:
                break
            page_number += 1
        return tuple(records[:limit])

    def save_resource_pool(
        self,
        *,
        slug: str,
        name: str,
        description: str = "",
        enabled: bool = True,
        accelerator_backend: str = "",
        vendor: str = "",
        architecture: str = "",
        generation: str = "",
        sdk_family: str = "",
        min_sdk_version: str = "",
        min_compute_capability: str = "",
        created_by_user_id: int | None = None,
    ) -> ResourcePoolRecord:
        """按 slug 幂等落库资源池：存在则 CAS 更新，不存在则带幂等键创建。"""
        values = self._resource_pool_values(
            slug=slug,
            name=name,
            description=description,
            enabled=enabled,
            accelerator_backend=accelerator_backend,
            vendor=vendor,
            architecture=architecture,
            generation=generation,
            sdk_family=sdk_family,
            min_sdk_version=min_sdk_version,
            min_compute_capability=min_compute_capability,
            created_by_user_id=created_by_user_id,
        )
        slug_text = str(values["slug"])
        with self.__data.transaction() as transaction:
            repository = self._repository("GpuResourcePool", transaction)
            page = repository.list(DataQuery(
                filters=(DataFilter("slug", "eq", slug_text),),
                page_size=1,
            ))
            if page.records:
                current = ResourcePoolRecord.from_dto(page.records[0])
                updated = repository.update(
                    _record_key(current.id),
                    UpdateRecord(values),
                    expected_version=current.version,
                )
                return ResourcePoolRecord.from_dto(updated)
            created = repository.create(
                CreateRecord(values),
                idempotency_key=f"resource-pool:{slug_text}",
            )
        return ResourcePoolRecord.from_dto(created)

    @classmethod
    def _validate_pool_members(
        cls,
        node_members: tuple[tuple[str, str] | tuple[str, str, bool], ...],
        device_members: tuple[tuple[str, str, str], ...],
    ) -> None:
        """校验节点与设备成员均非空、无重复，且节点标识可规范化。"""
        if any(len(row) not in (2, 3) or (len(row) == 3 and type(row[2]) is not bool) for row in node_members):
            raise ValueError("资源池节点类型无效")
        node_ids = [str(node_uuid).strip() for node_uuid, _note, *mode in node_members]
        canonical_node_ids = [cls._canonical_node_uuid(node_uuid) for node_uuid in node_ids]
        device_ids = [
            (str(node_uuid).strip(), str(accelerator_id).strip())
            for node_uuid, accelerator_id, _note in device_members
        ]
        canonical_device_ids = [
            (cls._canonical_node_uuid(node_uuid), accelerator_id)
            for node_uuid, accelerator_id in device_ids
        ]
        if {cls._canonical_node_uuid(row[0]) for row in node_members if len(row) == 3}.intersection(node for node, _ in canonical_device_ids):
            raise ValueError("同一节点不能重复选择整机和单卡")
        if not all(node_ids) or len(canonical_node_ids) != len(set(canonical_node_ids)):
            raise ValueError("资源池节点成员无效或重复")
        if not all(node_uuid and accelerator_id for node_uuid, accelerator_id in device_ids):
            raise ValueError("资源池设备成员无效")
        if len(canonical_device_ids) != len(set(canonical_device_ids)):
            raise ValueError("资源池设备成员重复")

    @staticmethod
    def _strict_pool_member_record(
        record: object,
        *,
        pool_id: str,
        member_kind: str,
        expected_created: bool,
        error_message: str,
    ) -> ResourcePoolNodeMemberRecord | ResourcePoolDeviceMemberRecord:
        """严格解码资源池成员记录，核对归属池、版本一致性与备注长度。"""
        if type(record) is not RecordDTO:
            raise ValueError(error_message)
        try:
            fields = record.fields
            member_id = _strict_record_key_identity(record.key.id, field_name="member_id")
            version = _strict_terminal_int(
                record.version,
                field_name="member_version",
                minimum=1,
                maximum=_QUEUE_AGING_VERSION_MAX,
            )
            if (
                record.created is not expected_created
                or type(fields["version"]) is not int
                or fields["version"] != version
                or type(fields["pool"]) is not str
                or fields["pool"] != pool_id
                or (
                    fields["idempotency_key"] is not None
                    and type(fields["idempotency_key"]) is not str
                )
                or type(fields["note"]) is not str
                or len(fields["note"]) > 255
            ):
                raise ValueError(error_message)
            node_uuid = _strict_node_uuid(fields["node_uuid"])
            if member_kind == "node":
                if type(fields.get("include_gpus", True)) is not bool:
                    raise ValueError(error_message)
                return ResourcePoolNodeMemberRecord(
                    include_gpus=fields.get("include_gpus", True),
                    id=member_id,
                    pool_id=pool_id,
                    node_uuid=node_uuid,
                    note=fields["note"],
                    version=version,
                )
            if member_kind != "device":
                raise ValueError(error_message)
            accelerator_id = _strict_terminal_identity(
                fields["accelerator_id"],
                field_name="accelerator_id",
            )
            return ResourcePoolDeviceMemberRecord(
                id=member_id,
                pool_id=pool_id,
                node_uuid=node_uuid,
                accelerator_id=accelerator_id,
                note=fields["note"],
                version=version,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(error_message) from exc

    @staticmethod
    def _pool_member_id_sort_key(value: int | str) -> tuple[int, int | str]:
        """构造成员主键排序键，让整数主键恒排在文本主键之前。"""
        return (0, value) if type(value) is int else (1, value)

    @classmethod
    def _validate_pool_member_batch(
        cls,
        members: tuple[ResourcePoolNodeMemberRecord | ResourcePoolDeviceMemberRecord, ...],
        *,
        member_kind: str,
        error_message: str,
    ) -> None:
        """校验成员批次类型一致、主键与自然键唯一，且顺序符合声明的排序契约。"""
        member_ids = tuple(member.id for member in members)
        if member_kind == "node":
            if any(type(member) is not ResourcePoolNodeMemberRecord for member in members):
                raise ValueError(error_message)
            natural_keys = tuple(member.node_uuid for member in members)
            expected_order = tuple(sorted(
                members,
                key=lambda item: (
                    item.node_uuid,
                    cls._pool_member_id_sort_key(item.id),
                ),
            ))
        elif member_kind == "device":
            if any(type(member) is not ResourcePoolDeviceMemberRecord for member in members):
                raise ValueError(error_message)
            natural_keys = tuple(
                (member.node_uuid, member.accelerator_id)
                for member in members
            )
            expected_order = tuple(sorted(
                members,
                key=lambda item: (
                    item.node_uuid,
                    item.accelerator_id,
                    cls._pool_member_id_sort_key(item.id),
                ),
            ))
        else:
            raise ValueError(error_message)
        if (
            len(member_ids) != len(set(member_ids))
            or len(natural_keys) != len(set(natural_keys))
            or members != expected_order
        ):
            raise ValueError(error_message)

    def _strict_pool_member_records(
        self,
        repository,
        *,
        pool_id: object,
        member_kind: str,
        limit: int = 5_000,
    ) -> tuple[ResourcePoolNodeMemberRecord | ResourcePoolDeviceMemberRecord, ...]:
        """按成员类别分页读取并严格校验归属与顺序，返回规范化成员序列。"""
        pool_text = _strict_terminal_identity(pool_id, field_name="resource_pool_id")
        maximum = self._bounded_result_limit(limit)
        if member_kind == "node":
            ordering = (DataSort("node_uuid"), DataSort("id"))
            error_message = "资源池节点成员分页或归属无效"
        elif member_kind == "device":
            ordering = (
                DataSort("node_uuid"),
                DataSort("accelerator_id"),
                DataSort("id"),
            )
            error_message = "资源池设备成员分页或归属无效"
        else:
            raise ValueError("资源池成员类型无效")
        page_size = min(500, maximum)
        expected_total: int | None = None
        page_number = 1
        members: list[ResourcePoolNodeMemberRecord | ResourcePoolDeviceMemberRecord] = []
        while expected_total is None or len(members) < expected_total:
            page = repository.list(DataQuery(
                filters=(DataFilter("pool", "eq", pool_text),),
                ordering=ordering,
                page=page_number,
                page_size=page_size,
            ))
            if type(page) is not PageDTO:
                raise ValueError(error_message)
            if expected_total is None:
                if type(page.total) is not int or not 0 <= page.total <= maximum:
                    raise ValueError(error_message)
                expected_total = page.total
            expected_length = min(
                page_size,
                max(0, expected_total - ((page_number - 1) * page_size)),
            )
            if (
                type(page.page) is not int
                or page.page != page_number
                or type(page.page_size) is not int
                or page.page_size != page_size
                or type(page.total) is not int
                or page.total != expected_total
                or len(page.records) != expected_length
            ):
                raise ValueError(error_message)
            for record in page.records:
                members.append(self._strict_pool_member_record(
                    record,
                    pool_id=pool_text,
                    member_kind=member_kind,
                    expected_created=False,
                    error_message=error_message,
                ))
            page_number += 1
        result = tuple(members)
        self._validate_pool_member_batch(
            result,
            member_kind=member_kind,
            error_message=error_message,
        )
        return result

    def _delete_pool_members(
        self,
        repository,
        *,
        pool_id: object,
        member_kind: str,
    ) -> None:
        """读取指定类别的全部成员并逐条按版本删除。"""
        members = self._strict_pool_member_records(
            repository,
            pool_id=pool_id,
            member_kind=member_kind,
        )
        for member in members:
            repository.delete(RecordKey(member.id), expected_version=member.version)

    def replace_resource_pool_members(
        self,
        pool: ResourcePoolRecord,
        *,
        node_members: tuple[tuple[str, str] | tuple[str, str, bool], ...],
        node_architectures: Mapping[str, str] | None = None,
        device_members: tuple[tuple[str, str, str], ...],
        idempotency_key: str,
    ) -> None:
        """在单事务内整体替换资源池的节点与设备成员。

        先锁定父资源池版本并校验成员互斥，再清空重建；成员以幂等键前缀区分
        node / device，重放时不会产生重复行。
        """
        key = str(idempotency_key).strip()
        if not key:
            raise ValueError("资源池成员替换缺少幂等键")
        self._validate_pool_members(node_members, device_members)
        cpu_arch = self._pool_cpu_arch(node_members, device_members, node_architectures)
        normalized_nodes = tuple(
            (str(node_uuid).strip(), str(note), *mode)
            for node_uuid, note, *mode in node_members
        )
        normalized_devices = tuple(
            (str(node_uuid).strip(), str(accelerator_id).strip(), str(note))
            for node_uuid, accelerator_id, note in device_members
        )
        with self.__data.transaction() as transaction:
            current = self._lock_pool_member_edit(
                pool.slug,
                transaction,
                node_members=normalized_nodes,
                device_members=normalized_devices,
            )
            if current is None or current.id != pool.id:
                raise PluginConflictError("资源池已变更，请刷新后重试")
            self._assert_pool_members_exclusive(
                slug_text=pool.slug,
                node_members=normalized_nodes,
                device_members=normalized_devices,
                transaction=transaction,
            )
            changes = {"slug": current.slug, "cpu_architecture": cpu_arch}
            if node_architectures is not None or any(len(row) == 3 for row in normalized_nodes):
                devices, _ = self._management_devices(transaction)
                changes.update(self._pool_capabilities(devices, normalized_nodes, normalized_devices))
            updated = _strict_management_pool_record(
                self._repository("GpuResourcePool", transaction).update(
                    _record_key(current.id),
                    UpdateRecord(changes),
                    expected_version=current.version,
                ),
                expected_created=False,
                error_message="资源池成员更新结果无效",
            )
            if updated.id != current.id or updated.slug != current.slug or updated.version != current.version + 1:
                raise ValueError("资源池成员更新结果无效")
            nodes = self._repository("GpuResourcePoolNode", transaction)
            devices = self._repository("GpuResourcePoolDevice", transaction)
            self._delete_pool_members(nodes, pool_id=pool.id, member_kind="node")
            self._delete_pool_members(devices, pool_id=pool.id, member_kind="device")
            for node_text, note, *mode in normalized_nodes:
                nodes.create(
                    CreateRecord({"pool": pool.id, "node_uuid": node_text, "note": note, "include_gpus": mode != [False]}),
                    idempotency_key=f"{key}:node:{node_text}",
                )
            for node_text, accelerator_text, note in normalized_devices:
                devices.create(
                    CreateRecord({
                        "pool": pool.id,
                        "node_uuid": node_text,
                        "accelerator_id": accelerator_text,
                        "note": note,
                    }),
                    idempotency_key=f"{key}:device:{node_text}:{accelerator_text}",
                )

    def get_resource_pool_by_slug(self, slug: str) -> ResourcePoolRecord | None:
        """按 slug 读取资源池；不存在时返回 None，命中时复核 slug 一致。"""
        slug_text = _strict_resource_pool_slug(slug)
        page = self._strict_single_page(
            self._repository("GpuResourcePool").list(DataQuery(
                filters=(DataFilter("slug", "eq", slug_text),),
                ordering=(DataSort("slug"), DataSort("id")),
                page=1,
                page_size=1,
            )),
            page_size=1,
            maximum_total=1,
            error_message="资源池 slug 查询分页无效",
        )
        if not page.records:
            return None
        pool = _strict_management_pool_record(
            page.records[0],
            expected_created=False,
            error_message="资源池 slug 查询结果无效",
        )
        if pool.slug != slug_text:
            raise ValueError("资源池 slug 查询结果身份无效")
        return pool

    def list_resource_pools(
        self,
        *,
        include_disabled: bool = False,
        limit: int = 500,
    ) -> tuple[ResourcePoolRecord, ...]:
        """按 slug 升序列出资源池；默认只返回启用中的池。"""
        filters = () if include_disabled else (DataFilter("enabled", "eq", True),)
        records = self._list_records(
            self._repository("GpuResourcePool"),
            filters=filters,
            ordering=(DataSort("slug"), DataSort("id")),
            limit=self._bounded_result_limit(limit),
        )
        return tuple(ResourcePoolRecord.from_dto(record) for record in records)

    def list_resource_pool_nodes(self, pool_id: object, *, limit: int = 5_000) -> tuple[tuple[str, str] | tuple[str, str, bool], ...]:
        """列出资源池的节点成员，返回 (节点 UUID, 备注) 序列。"""
        records = self._strict_pool_member_records(
            self._repository("GpuResourcePoolNode"),
            pool_id=pool_id,
            member_kind="node",
            limit=limit,
        )
        return tuple(
            (record.node_uuid, record.note) if record.include_gpus else (record.node_uuid, record.note, False)
            for record in records
        )

    def list_resource_pool_devices(
        self,
        pool_id: object,
        *,
        limit: int = 5_000,
    ) -> tuple[tuple[str, str, str], ...]:
        """列出资源池的设备成员，返回 (节点 UUID, 加速器 ID, 备注) 序列。"""
        records = self._strict_pool_member_records(
            self._repository("GpuResourcePoolDevice"),
            pool_id=pool_id,
            member_kind="device",
            limit=limit,
        )
        return tuple(
            (
                record.node_uuid,
                record.accelerator_id,
                record.note,
            )
            for record in records
            if isinstance(record, ResourcePoolDeviceMemberRecord)
        )

    @staticmethod
    def _canonical_node_uuid(value: str) -> str:
        """归一节点标识用于比较：去连字符并转小写，抹平大小写与格式差异。"""
        return str(value).strip().replace("-", "").lower()

    @staticmethod
    def _strict_single_page(
        page: object,
        *,
        page_size: int,
        maximum_total: int,
        error_message: str,
    ) -> PageDTO:
        """校验单页查询结果形状：必须是第 1 页、页大小与请求一致、总数在给定上限内。

        Args:
            page: 声明式仓储返回的分页对象。
            page_size: 本次请求期望的页大小。
            maximum_total: 允许出现的最大记录总数。
            error_message: 校验失败时抛出的错误说明。

        Returns:
            通过校验的分页对象。

        Raises:
            ValueError: 分页形状与请求不符。
        """
        if (
            type(page) is not PageDTO
            or type(page.page) is not int
            or page.page != 1
            or type(page.page_size) is not int
            or page.page_size != page_size
            or type(page.total) is not int
            or not 0 <= page.total <= maximum_total
            or len(page.records) != min(page.total, page_size)
        ):
            raise ValueError(error_message)
        return page

    @staticmethod
    def _strict_relation_page(
        relation: object,
        *,
        error_message: str,
    ) -> PageDTO:
        """校验关联查询的单页结果形状：固定第 1 页、页大小 500、记录数等于总数。

        Args:
            relation: 声明式仓储返回的关联分页对象。
            error_message: 校验失败时抛出的错误说明。

        Returns:
            通过校验的分页对象。

        Raises:
            ValueError: 关联分页形状不符。
        """
        if (
            type(relation) is not PageDTO
            or type(relation.page) is not int
            or relation.page != 1
            or type(relation.page_size) is not int
            or relation.page_size != 500
            or type(relation.total) is not int
            or not 0 <= relation.total <= 500
            or len(relation.records) != relation.total
        ):
            raise ValueError(error_message)
        return relation

    @staticmethod
    def _strict_management_pages(
        repository,
        *,
        filters: tuple[DataFilter, ...],
        ordering: tuple[DataSort, ...],
        error_message: str,
        include: tuple[RelationPath, ...] = (),
    ) -> tuple[RecordDTO, ...]:
        """读取完整管理快照，按有界分页校验总数漂移及重复主键。"""
        page_size = 500
        maximum_total = 5_000
        records: list[RecordDTO] = []
        seen: set[int | str] = set()
        total = None
        page_number = 1
        while True:
            page = repository.list(DataQuery(
                filters=filters,
                ordering=ordering,
                page=page_number,
                page_size=page_size,
                include=include,
            ))
            if (
                type(page) is not PageDTO
                or type(page.page) is not int
                or page.page != page_number
                or type(page.page_size) is not int
                or page.page_size != page_size
                or type(page.total) is not int
                or not 0 <= page.total <= maximum_total
                or (total is not None and total != page.total)
                or len(page.records) != min(page_size, max(0, page.total - len(records)))
            ):
                raise ValueError(error_message)
            total = page.total
            for record in page.records:
                if (
                    type(record) is not RecordDTO
                    or type(record.key) is not RecordKey
                    or type(record.key.id) not in {int, str}
                    or record.key.id in seen
                ):
                    raise ValueError(error_message)
                seen.add(record.key.id)
                records.append(record)
            if len(records) == total:
                return tuple(records)
            page_number += 1

    @classmethod
    def _pool_device_matcher(
        cls,
        node_members: tuple[tuple[str, str] | tuple[str, str, bool], ...],
        device_members: tuple[tuple[str, str, str], ...],
    ):
        """构造设备归属判定闭包：命中整节点成员或精确设备成员之一即视为属于资源池。

        Args:
            node_members: 节点成员序列，元素为 (节点 UUID, 备注)。
            device_members: 设备成员序列，元素为 (节点 UUID, 加速器 ID, 备注)。

        Returns:
            接收 GPU 设备记录、返回其是否归属资源池的判定函数。
        """
        nodes = {
            cls._canonical_node_uuid(node_uuid)
            for node_uuid, _note, *mode in node_members if mode != [False]
        }
        devices = {
            (cls._canonical_node_uuid(node_uuid), accelerator_id)
            for node_uuid, accelerator_id, _note in device_members
        }

        def matches(device: GpuDeviceRecord) -> bool:
            """判断设备是否被整节点授权或按设备精确授权覆盖。"""
            node_id = cls._canonical_node_uuid(device.node_uuid)
            return node_id in nodes or (node_id, device.accelerator_id) in devices

        return matches

    @staticmethod
    def _version_sort_key(value: str) -> tuple[int, ...]:
        """把版本字符串拆成整数元组用于自然序比较；无法解析时归为 (0,)。"""
        parts = tuple(int(part) for part in str(value).replace("-", ".").split(".") if part.isdecimal())
        return parts or (0,)

    def _management_devices(
        self,
        transaction=None,
    ) -> tuple[tuple[GpuDeviceRecord, ...], set[str]]:
        """读取资源池管理所需的两类快照：在线 GPU 设备全集，以及仍被占用的设备 ID。

        Args:
            transaction: 可选的声明式数据事务，用于把读取纳入同一事务边界。

        Returns:
            (在线设备记录序列, 处于 reserved/active 状态分配所引用的设备 ID 集合)。

        Raises:
            ValueError: 设备或分配分页形状不合法。
        """
        devices_repository = self._repository("GpuDevice", transaction)
        device_records = self._strict_management_pages(
            devices_repository,
            filters=(DataFilter("state", "eq", "online"),),
            ordering=(DataSort("node_uuid"), DataSort("accelerator_id"), DataSort("id")),
            error_message="资源池 GPU 能力快照无效",
        )
        devices = tuple(
            _strict_management_device_record(
                record,
                expected_created=False,
                error_message="资源池 GPU 能力快照无效",
            )
            for record in device_records
        )
        allocations_repository = self._repository("GpuAllocation", transaction)
        allocation_records = self._strict_management_pages(
            allocations_repository,
            filters=(DataFilter("state", "in", ("reserved", "active")),),
            ordering=(DataSort("id"),),
            error_message="资源池 GPU 分配快照无效",
        )
        allocations = tuple(GpuAllocationRecord.from_dto(record) for record in allocation_records)
        return devices, {allocation.gpu_device_id for allocation in allocations}

    def _build_pool_management_snapshot(
        self,
        pool: ResourcePoolRecord,
        *,
        node_members: tuple[tuple[str, str] | tuple[str, str, bool], ...],
        device_members: tuple[tuple[str, str, str], ...],
        devices: tuple[GpuDeviceRecord, ...],
        busy_device_ids: set[str],
    ) -> ResourcePoolManagementSnapshot:
        """汇总资源池管理视图：可用设备、空闲/总容量、SDK 与算力版本候选集。

        统计口径说明：MIG 已开启但尚未落地的父卡不计入成员；被 reserved/active
        分配占用的设备不计入空闲容量；单节点空闲容量取各节点空闲数的最大值。

        Args:
            pool: 资源池主记录。
            node_members: 节点成员序列，元素为 (节点 UUID, 备注)。
            device_members: 设备成员序列，元素为 (节点 UUID, 加速器 ID, 备注)。
            devices: 在线 GPU 设备全集。
            busy_device_ids: 仍被分配占用的设备 ID 集合。

        Returns:
            组装完成的资源池管理快照。
        """
        matches = self._pool_device_matcher(node_members, device_members)
        members = tuple(
            device
            for device in devices
            if not (device.mig_enabled and device.mig_parent_id is None)
            and matches(device)
        )
        free_by_node: dict[str, int] = {}
        for device in members:
            if device.id in busy_device_ids:
                continue
            free_by_node[device.node_uuid] = free_by_node.get(device.node_uuid, 0) + 1
        sdk_versions = tuple(sorted(
            {device.sdk_version for device in members if device.sdk_version},
            key=self._version_sort_key,
        ))
        compute_capabilities = tuple(sorted(
            {device.compute_capability for device in members if device.compute_capability},
            key=self._version_sort_key,
        ))
        return ResourcePoolManagementSnapshot(
            pool=pool,
            node_members=node_members,
            device_members=device_members,
            sdk_versions=sdk_versions,
            compute_capabilities=compute_capabilities,
            max_gpus_per_node=max(free_by_node.values(), default=0),
            total_capacity=len(members),
            idle_capacity=sum(free_by_node.values()),
        )

    def _expanded_pool_members(self, record: RecordDTO, pool: ResourcePoolRecord):
        """从预载入的成员关系分页解出节点与设备成员，并逐条校验归属与去重。

        Args:
            record: 已预载入 node_members / device_members 关系的资源池记录。
            pool: 对应的资源池主记录，用于校验成员归属。

        Returns:
            (节点成员序列, 设备成员序列)，元素形状与成员记录解码结果一致。

        Raises:
            ValueError: 关系分页缺失、成员归属不符或类型不匹配。
        """
        try:
            node_page = self._strict_relation_page(
                record.relations["node_members"],
                error_message="资源池节点成员关系无效",
            )
            device_page = self._strict_relation_page(
                record.relations["device_members"],
                error_message="资源池设备成员关系无效",
            )
            decoded_nodes = tuple(
                self._strict_pool_member_record(
                    item,
                    pool_id=pool.id,
                    member_kind="node",
                    expected_created=False,
                    error_message="资源池节点成员关系无效",
                )
                for item in node_page.records
            )
            decoded_devices = tuple(
                self._strict_pool_member_record(
                    item,
                    pool_id=pool.id,
                    member_kind="device",
                    expected_created=False,
                    error_message="资源池设备成员关系无效",
                )
                for item in device_page.records
            )
            self._validate_pool_member_batch(
                decoded_nodes,
                member_kind="node",
                error_message="资源池节点成员关系无效",
            )
            self._validate_pool_member_batch(
                decoded_devices,
                member_kind="device",
                error_message="资源池设备成员关系无效",
            )
            node_members = tuple(
                (item.node_uuid, item.note) if item.include_gpus else (item.node_uuid, item.note, False)
                for item in decoded_nodes
                if type(item) is ResourcePoolNodeMemberRecord
            )
            device_members = tuple(
                (item.node_uuid, item.accelerator_id, item.note)
                for item in decoded_devices
                if type(item) is ResourcePoolDeviceMemberRecord
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("资源池成员关系无效") from exc
        return node_members, device_members

    def list_resource_pool_membership_snapshots(
        self,
        *,
        include_disabled: bool = False,
    ) -> tuple[ResourcePoolMembershipSnapshot, ...]:
        """一次展开并严格验证资源池成员关系，不读取 GPU 能力或分配。"""

        if type(include_disabled) is not bool:
            raise ValueError("include_disabled 必须是布尔值")
        filters = () if include_disabled else (DataFilter("enabled", "eq", True),)
        page = self._strict_single_page(
            self._repository("GpuResourcePool").list(DataQuery(
                filters=filters,
                ordering=(DataSort("slug"), DataSort("id")),
                page=1,
                page_size=500,
                include=(RelationPath("node_members"), RelationPath("device_members")),
            )),
            page_size=500,
            maximum_total=500,
            error_message="资源池管理快照无效",
        )
        snapshots: list[ResourcePoolMembershipSnapshot] = []
        for record in page.records:
            try:
                pool = _strict_management_pool_record(
                    record,
                    expected_created=False,
                    error_message="资源池管理快照无效",
                )
                node_members, device_members = self._expanded_pool_members(record, pool)
                self._validate_pool_members(node_members, device_members)
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("资源池管理快照无效") from exc
            snapshots.append(ResourcePoolMembershipSnapshot(
                pool=pool,
                node_members=node_members,
                device_members=device_members,
            ))
        return tuple(snapshots)

    def list_resource_pool_management_snapshots(
        self,
        *,
        include_disabled: bool = False,
    ) -> tuple[ResourcePoolManagementSnapshot, ...]:
        """在已验证的资源池成员关系上批量绑定 GPU 能力快照。"""

        memberships = self.list_resource_pool_membership_snapshots(
            include_disabled=include_disabled,
        )
        devices, busy_device_ids = self._management_devices()
        return tuple(
            self._build_pool_management_snapshot(
                membership.pool,
                node_members=membership.node_members,
                device_members=membership.device_members,
                devices=devices,
                busy_device_ids=busy_device_ids,
            )
            for membership in memberships
        )

    @classmethod
    def _pool_guard_node_id(cls, value: str) -> str:
        """把节点标识归一为行锁用的稳定身份：优先还原成标准 UUID 字符串，否则用归一值。

        Args:
            value: 原始节点标识文本。

        Returns:
            可用于节点行锁的规范身份字符串。

        Raises:
            ValueError: 归一后为空串或超过 64 字符。
        """
        canonical = cls._canonical_node_uuid(str(value).strip())
        if not canonical or len(canonical) > 64:
            raise ValueError("资源池节点身份无效")
        try:
            # 宿主节点目录与算力预留都用 str(UUID) 形式存节点身份，这里对齐同一形状。
            return str(UUID(canonical))
        except ValueError:
            return canonical

    def _pool_edit_state(self, slug_text: str, transaction):
        """读取资源池的编辑态快照：主记录加节点与设备成员，供并发冲突检测比对。

        Args:
            slug_text: 资源池 slug。
            transaction: 声明式数据事务，保证读取处于同一事务边界。

        Returns:
            (主记录或 None, 节点成员序列, 设备成员序列)；slug 不存在时主记录为 None。

        Raises:
            ValueError: 分页形状非法或返回记录 slug 与请求不一致。
        """
        pools = self._repository("GpuResourcePool", transaction)
        page = self._strict_single_page(
            pools.list(DataQuery(
                filters=(DataFilter("slug", "eq", slug_text),),
                ordering=(DataSort("slug"), DataSort("id")),
                page=1,
                page_size=1,
            )),
            page_size=1,
            maximum_total=1,
            error_message="资源池当前记录无效",
        )
        if not page.records:
            return None, (), ()
        pool = _strict_management_pool_record(
            page.records[0],
            expected_created=False,
            error_message="资源池当前记录无效",
        )
        if pool.slug != slug_text:
            raise ValueError("资源池当前记录身份无效")
        nodes = self._strict_pool_member_records(
            self._repository("GpuResourcePoolNode", transaction),
            pool_id=pool.id,
            member_kind="node",
        )
        devices = self._strict_pool_member_records(
            self._repository("GpuResourcePoolDevice", transaction),
            pool_id=pool.id,
            member_kind="device",
        )
        return pool, nodes, devices

    def _lock_pool_member_edit(
        self, slug_text: str, transaction, *,
        node_members: tuple[tuple[str, str] | tuple[str, str, bool], ...] = (),
        device_members: tuple[tuple[str, str, str], ...] = (),
        expected_pool: object = _UNSPECIFIED_POOL_SCOPE,
    ) -> ResourcePoolRecord | None:
        """按与算力预留相同的节点锁顺序串行化重叠的成员编辑，避免并发交叉加锁。

        Args:
            slug_text: 目标资源池 slug。
            transaction: 声明式数据事务，节点行锁在此事务上获取。
            node_members: 本次请求新增的节点成员。
            device_members: 本次请求新增的设备成员。
            expected_pool: 期望的 (资源池 ID, 版本) 乐观校验值，未指定时跳过比对。

        Returns:
            当前资源池主记录；slug 尚未创建时返回 None。

        Raises:
            PluginConflictError: 加锁期间成员发生变更，或与期望的资源池版本不符。
        """
        initial = self._pool_edit_state(slug_text, transaction)
        _, old_nodes, old_devices = initial
        identities = {
            self._pool_guard_node_id(value)
            for value in (
                *(member.node_uuid for member in old_nodes),
                *(member.node_uuid for member in old_devices),
                *(node_uuid for node_uuid, _note, *mode in node_members),
                *(node_uuid for node_uuid, _accelerator_id, _note in device_members),
            )
        }
        for identity in sorted(identities):
            _lock_node(transaction, identity)
        current = self._pool_edit_state(slug_text, transaction)
        pool = current[0]
        identity = (pool.id, pool.version) if pool is not None else None
        if current != initial or (
            expected_pool is not _UNSPECIFIED_POOL_SCOPE and identity != expected_pool
        ):
            # 陈旧的授权或资源池作用域不得继续获取乱序节点锁，也不得覆盖它未授权的成员关系。
            raise PluginConflictError("资源池成员发生并发变更，请刷新后重试")
        return pool

    def _assert_pool_members_exclusive(
        self,
        *,
        slug_text: str,
        node_members: tuple[tuple[str, str] | tuple[str, str, bool], ...],
        device_members: tuple[tuple[str, str, str], ...],
        transaction,
    ) -> None:
        """确保整机节点与单个 GPU 不会被重复分配到多个资源池。"""

        cpu_nodes = {self._canonical_node_uuid(n) for n, _, *mode in node_members if mode == [False]}
        requested_nodes = {
            self._canonical_node_uuid(str(node_uuid).strip()): node_uuid
            for node_uuid, _note, *mode in node_members if mode != [False]
        }
        requested_devices = {
            (self._canonical_node_uuid(str(node_uuid).strip()), str(accelerator_id).strip()): (node_uuid, accelerator_id)
            for node_uuid, accelerator_id, _note in device_members
        }
        if not cpu_nodes and not requested_nodes and not requested_devices:
            return
        pools = self._repository("GpuResourcePool", transaction)
        page = self._strict_single_page(
            pools.list(DataQuery(
                filters=(),
                ordering=(DataSort("slug"), DataSort("id")),
                page=1,
                page_size=500,
                include=(RelationPath("node_members"), RelationPath("device_members")),
            )),
            page_size=500,
            maximum_total=500,
            error_message="资源池管理快照无效",
        )
        for record in page.records:
            other_pool = _strict_management_pool_record(
                record,
                expected_created=False,
                error_message="资源池管理快照无效",
            )
            if other_pool.slug == slug_text:
                continue
            node_page = self._strict_relation_page(
                record.relations["node_members"],
                error_message="资源池节点成员关系无效",
            )
            device_page = self._strict_relation_page(
                record.relations["device_members"],
                error_message="资源池设备成员关系无效",
            )
            decoded_nodes = tuple(
                self._strict_pool_member_record(
                    item,
                    pool_id=other_pool.id,
                    member_kind="node",
                    expected_created=False,
                    error_message="资源池节点成员关系无效",
                )
                for item in node_page.records
            )
            decoded_devices = tuple(
                self._strict_pool_member_record(
                    item,
                    pool_id=other_pool.id,
                    member_kind="device",
                    expected_created=False,
                    error_message="资源池设备成员关系无效",
                )
                for item in device_page.records
            )
            other_node_ids = {
                self._canonical_node_uuid(str(item.node_uuid).strip())
                for item in decoded_nodes
                if type(item) is ResourcePoolNodeMemberRecord and item.include_gpus
            }
            if any(not item.include_gpus and self._canonical_node_uuid(item.node_uuid) in cpu_nodes for item in decoded_nodes):
                raise ValueError("该节点已分配至其他纯 CPU 资源池")
            other_device_pairs = {
                (self._canonical_node_uuid(str(item.node_uuid).strip()), str(item.accelerator_id).strip())
                for item in decoded_devices
                if type(item) is ResourcePoolDeviceMemberRecord
            }
            other_device_node_ids = {node_id for node_id, _accelerator_id in other_device_pairs}
            for canonical_node in requested_nodes:
                if canonical_node in other_node_ids or canonical_node in other_device_node_ids:
                    raise ValueError(
                        "该节点已有 GPU 分配至其他资源池，不能重复分配"
                    )
            for canonical_node, accelerator_id in requested_devices:
                if canonical_node in other_node_ids or (canonical_node, accelerator_id) in other_device_pairs:
                    raise ValueError(
                        "该 GPU 已分配至其他资源池，不能重复分配"
                    )

    @classmethod
    def _pool_cpu_arch(cls, nodes, devices, architectures):
        aliases = {"amd64": "x86_64", "x64": "x86_64", "aarch64": "arm64", "loong64": "loongarch64"}
        by_id = {cls._canonical_node_uuid(k): str(v or "").strip().lower() for k, v in (architectures or {}).items()}
        raw = {by_id.get(cls._canonical_node_uuid(row[0]), "") for row in (*nodes, *devices)}
        values = {aliases.get(v, v) for v in raw}
        if len(values) > 1:
            raise ValueError("资源池成员 CPU 架构不一致")
        return next(iter(values), "")

    def _pool_capabilities(self, devices, node_members, device_members):
        matches = self._pool_device_matcher(node_members, device_members)
        members = tuple(
            device
            for device in devices
            if not (device.mig_enabled and device.mig_parent_id is None)
            and matches(device)
        )
        hard_fields = (
            "accelerator_backend", "vendor", "architecture", "generation", "sdk_family",
        )
        capabilities: dict[str, str] = {}
        for field_name in hard_fields:
            device_values = {
                "accelerator_backend": tuple(device.accelerator_backend for device in members),
                "vendor": tuple(device.vendor for device in members),
                "architecture": tuple(device.architecture for device in members),
                "generation": tuple(device.generation for device in members),
                "sdk_family": tuple(device.sdk_family for device in members),
            }
            values = {
                str(value).strip().lower(): str(value).strip()
                for value in device_values[field_name]
                if str(value).strip()
            }
            if len(values) > 1:
                raise ValueError(f"资源池成员 {field_name} 能力不一致")
            capabilities[field_name] = next(iter(values.values()), "")
        sdk_versions = tuple(sorted(
            {device.sdk_version for device in members if device.sdk_version},
            key=self._version_sort_key,
        ))
        compute_capabilities = tuple(sorted(
            {device.compute_capability for device in members if device.compute_capability},
            key=self._version_sort_key,
        ))
        capabilities["min_sdk_version"] = sdk_versions[0] if sdk_versions else ""
        capabilities["min_compute_capability"] = compute_capabilities[0] if compute_capabilities else ""
        return capabilities

    def upsert_resource_pool_with_members(
        self,
        *,
        slug: str,
        name: str,
        description: str = "",
        enabled: bool = True,
        node_members: tuple[tuple[str, str] | tuple[str, str, bool], ...],
        node_architectures: Mapping[str, str] | None = None,
        device_members: tuple[tuple[str, str, str], ...],
        created_by_user_id: int | None,
        expected_pool: object = _UNSPECIFIED_POOL_SCOPE,
    ) -> ResourcePoolManagementSnapshot:
        """在一个数据事务内更新资源池、能力快照和完整成员集合。"""

        self._validate_pool_members(node_members, device_members)
        if not node_members and not device_members:
            raise ValueError("资源池至少需要一个成员")
        slug_text = _strict_resource_pool_slug(slug)
        with self.__data.transaction() as transaction:
            current = self._lock_pool_member_edit(
                slug_text,
                transaction,
                node_members=node_members,
                device_members=device_members,
                expected_pool=expected_pool,
            )
            self._assert_pool_members_exclusive(
                slug_text=slug_text,
                node_members=node_members,
                device_members=device_members,
                transaction=transaction,
            )
            devices, busy_device_ids = self._management_devices(transaction)
            capabilities = self._pool_capabilities(devices, node_members, device_members)
            values = self._resource_pool_values(
                slug=slug_text,
                name=name,
                description=description,
                enabled=enabled,
                **capabilities,
                created_by_user_id=created_by_user_id,
            )
            values["cpu_architecture"] = self._pool_cpu_arch(node_members, device_members, node_architectures)
            pools = self._repository("GpuResourcePool", transaction)
            if current is not None:
                values["created_by_user_id"] = current.created_by_user_id
                raw_pool = pools.update(
                    _record_key(current.id),
                    UpdateRecord(values),
                    expected_version=current.version,
                )
                pool = _strict_management_pool_record(
                    raw_pool,
                    expected_created=False,
                    error_message="资源池更新结果无效",
                )
                if (
                    pool.id != current.id
                    or pool.version != current.version + 1
                    or pool.slug != slug_text
                    or pool.name != str(values["name"])
                    or pool.description != str(values["description"])
                    or pool.enabled is not values["enabled"]
                    or pool.accelerator_backend != str(values["accelerator_backend"])
                    or pool.vendor != str(values["vendor"])
                    or pool.architecture != str(values["architecture"])
                    or pool.generation != str(values["generation"])
                    or pool.sdk_family != str(values["sdk_family"])
                    or pool.min_sdk_version != str(values["min_sdk_version"])
                    or pool.min_compute_capability != str(values["min_compute_capability"])
                    or pool.created_by_user_id != values["created_by_user_id"]
                ):
                    raise ValueError("资源池更新结果无效")
            else:
                raw_pool = pools.create(
                    CreateRecord(values),
                    idempotency_key=f"resource-pool:{slug_text}",
                )
                pool = _strict_management_pool_record(
                    raw_pool,
                    expected_created=True,
                    error_message="资源池创建结果无效",
                )
                if (
                    pool.slug != slug_text
                    or pool.name != str(values["name"])
                    or pool.description != str(values["description"])
                    or pool.enabled is not values["enabled"]
                    or pool.accelerator_backend != str(values["accelerator_backend"])
                    or pool.vendor != str(values["vendor"])
                    or pool.architecture != str(values["architecture"])
                    or pool.generation != str(values["generation"])
                    or pool.sdk_family != str(values["sdk_family"])
                    or pool.min_sdk_version != str(values["min_sdk_version"])
                    or pool.min_compute_capability != str(values["min_compute_capability"])
                    or pool.created_by_user_id != values["created_by_user_id"]
                ):
                    raise ValueError("资源池创建结果无效")
            nodes = self._repository("GpuResourcePoolNode", transaction)
            pool_devices = self._repository("GpuResourcePoolDevice", transaction)
            self._delete_pool_members(nodes, pool_id=pool.id, member_kind="node")
            self._delete_pool_members(
                pool_devices,
                pool_id=pool.id,
                member_kind="device",
            )
            for node_uuid, note, *mode in node_members:
                raw_member = nodes.create(
                    CreateRecord({"pool": pool.id, "node_uuid": node_uuid, "note": note, "include_gpus": mode != [False]}),
                    idempotency_key=f"resource-pool:{slug_text}:node:{node_uuid}",
                )
                member = self._strict_pool_member_record(
                    raw_member,
                    pool_id=pool.id,
                    member_kind="node",
                    expected_created=True,
                    error_message="资源池节点成员创建结果无效",
                )
                if (
                    type(member) is not ResourcePoolNodeMemberRecord
                    or member.node_uuid != node_uuid
                    or member.include_gpus != (mode != [False])
                    or member.note != note
                ):
                    raise ValueError("资源池节点成员创建结果无效")
            for node_uuid, accelerator_id, note in device_members:
                raw_member = pool_devices.create(
                    CreateRecord({
                        "pool": pool.id,
                        "node_uuid": node_uuid,
                        "accelerator_id": accelerator_id,
                        "note": note,
                    }),
                    idempotency_key=(
                        f"resource-pool:{slug_text}:device:{node_uuid}:{accelerator_id}"
                    ),
                )
                member = self._strict_pool_member_record(
                    raw_member,
                    pool_id=pool.id,
                    member_kind="device",
                    expected_created=True,
                    error_message="资源池设备成员创建结果无效",
                )
                if (
                    type(member) is not ResourcePoolDeviceMemberRecord
                    or member.node_uuid != node_uuid
                    or member.accelerator_id != accelerator_id
                    or member.note != note
                ):
                    raise ValueError("资源池设备成员创建结果无效")
            snapshot = self._build_pool_management_snapshot(
                pool,
                node_members=node_members,
                device_members=device_members,
                devices=devices,
                busy_device_ids=busy_device_ids,
            )
        return snapshot

    @staticmethod
    def _allocation_projection(record: RecordDTO) -> GpuAllocationProjection:
        """把分配记录与其预载入的设备关系拼成管理视图投影，并严格校验时区与归属。

        Args:
            record: 已预载入 device 关系的 GPU 分配记录。

        Returns:
            含分配、设备与预留时间的投影对象。

        Raises:
            ValueError: 设备关系缺失、设备 ID 与分配不一致，或预留时间不是带时区的时间值。
        """
        error_message = "GPU 分配管理投影无效"
        try:
            allocation = GpuAllocationRecord.from_dto(record)
            relation = record.relations["device"]
            if type(relation) is not RecordDTO:
                raise ValueError(error_message)
            device = _strict_management_device_record(
                relation,
                expected_created=False,
                error_message=error_message,
            )
            if allocation.created or device.id != allocation.gpu_device_id:
                raise ValueError(error_message)
            reserved_value = record.fields["reserved_at"]
            if type(reserved_value) is datetime:
                reserved_at = reserved_value
            elif type(reserved_value) is str and reserved_value == reserved_value.strip():
                normalized = (
                    f"{reserved_value[:-1]}+00:00"
                    if reserved_value.endswith("Z")
                    else reserved_value
                )
                reserved_at = datetime.fromisoformat(normalized)
            else:
                raise ValueError(error_message)
            if reserved_at.tzinfo is None or reserved_at.utcoffset() is None:
                raise ValueError(error_message)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(error_message) from exc
        return GpuAllocationProjection(allocation=allocation, device=device, reserved_at=reserved_at)

    def _active_gpu_allocation_projections(self) -> tuple[GpuAllocationProjection, ...]:
        """按预留时间升序读取全部 reserved/active 分配及其设备关系投影。

        Returns:
            活跃分配投影序列。

        Raises:
            ValueError: 分页形状非法或任一投影校验失败。
        """
        records = self._strict_management_pages(
            self._repository("GpuAllocation"),
            filters=(DataFilter("state", "in", ("reserved", "active")),),
            ordering=(DataSort("reserved_at"), DataSort("id")),
            include=(RelationPath("device"),),
            error_message="GPU 分配管理分页无效",
        )
        return tuple(self._allocation_projection(record) for record in records)

    def list_active_gpu_allocation_page(
        self,
        *,
        node_uuid: str | None,
        limit: int,
        offset: int,
    ) -> GpuAllocationProjectionPage:
        """返回绑定设备关系的活跃分配页。"""

        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("GPU 分配 limit 无效")
        if type(offset) is not int or offset < 0:
            raise ValueError("GPU 分配 offset 无效")
        node_text = None if node_uuid is None else _strict_node_uuid(node_uuid)
        projections = self._active_gpu_allocation_projections()
        filtered = tuple(
            item for item in projections
            if node_text is None or item.device.node_uuid == node_text
        )
        return GpuAllocationProjectionPage(
            items=filtered[offset:offset + limit],
            total=len(filtered),
            limit=limit,
            offset=offset,
        )

    def list_resource_pool_allocation_page(
        self,
        *,
        slug: str,
        limit: int,
        offset: int,
    ) -> GpuAllocationProjectionPage:
        """按节点成员与显式设备成员并集过滤活跃分配。"""

        slug_text = _strict_resource_pool_slug(slug)
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("资源池分配 limit 无效")
        if type(offset) is not int or not 0 <= offset <= 1_000_000:
            raise ValueError("资源池分配 offset 无效")
        snapshots = self.list_resource_pool_membership_snapshots(include_disabled=True)
        snapshot = next((item for item in snapshots if item.pool.slug == slug_text), None)
        if snapshot is None:
            raise LookupError("资源池不存在")
        matches = self._pool_device_matcher(snapshot.node_members, snapshot.device_members)
        filtered = tuple(
            item for item in self._active_gpu_allocation_projections()
            if matches(item.device)
        )
        return GpuAllocationProjectionPage(
            items=filtered[offset:offset + limit],
            total=len(filtered),
            limit=limit,
            offset=offset,
        )

    def list_online_gpu_capacity_slots(self, *, limit: int = 5_000) -> tuple[GpuCapacitySlot, ...]:
        """批量计算在线设备占用，不把 released 历史行计为占用。"""
        devices = self._repository("GpuDevice")
        records = self._list_records(
            devices,
            filters=(DataFilter("state", "eq", "online"),),
            ordering=(DataSort("node_uuid"), DataSort("accelerator_id"), DataSort("id")),
            limit=self._bounded_result_limit(limit),
        )
        busy_device_ids = {
            allocation.gpu_device_id
            for allocation in self.list_active_gpu_allocations(limit=limit)
        }
        slots: list[GpuCapacitySlot] = []
        for record in records:
            device = GpuDeviceRecord.from_dto(record)
            if device.mig_enabled and device.mig_parent_id is None:
                continue
            slots.append(GpuCapacitySlot(
                id=device.id,
                node_uuid=device.node_uuid,
                accelerator_id=device.accelerator_id,
                vendor=device.vendor,
                model=device.model,
                total_memory_bytes=device.total_memory_bytes,
                busy=device.id in busy_device_ids,
            ))
        return tuple(slots)

    def list_active_gpu_allocations_for_device(
        self,
        device_id: object,
        *,
        limit: int = 10,
    ) -> tuple[GpuAllocationRecord, ...]:
        """以固定的 ``GpuDevice.allocations`` 反向关系返回单卡活跃明细。"""
        result_limit = int(limit)
        if not 1 <= result_limit <= 10:
            raise ValueError("单卡活跃分配查询数量必须在 1 到 10 之间")
        relation = self._repository("GpuDevice").related(
            _record_key(device_id),
            relation="allocations",
            query=DataQuery(
                filters=(DataFilter("state", "in", ("reserved", "active")),),
                ordering=(DataSort("id"),),
                page_size=result_limit,
            ),
        )
        if relation is None:
            raise LookupError("GPU 设备不存在")
        if not isinstance(relation, PageDTO):
            raise ValueError("GPU 分配反向关系没有返回分页结果")
        return tuple(GpuAllocationRecord.from_dto(record) for record in relation.records)

    def cluster_capacity_snapshot(
        self, *, allows: Callable[[str, str], bool] | None = None,
    ) -> ClusterCapacityRecord:
        """返回集群容量，不读取未声明的节点或 ORM 关系。"""
        total_by_vendor: dict[str, int] = {}
        free_by_vendor: dict[str, int] = {}
        per_node_total: dict[str, dict[str, int]] = {}
        per_node_free: dict[str, dict[str, int]] = {}
        per_node_devices: dict[str, list[NodeCapacityDeviceRecord]] = {}
        for slot in self.list_online_gpu_capacity_slots():
            if allows is not None and not allows(slot.node_uuid, slot.accelerator_id):
                continue
            total_by_vendor[slot.vendor] = total_by_vendor.get(slot.vendor, 0) + 1
            node_total = per_node_total.setdefault(slot.node_uuid, {})
            node_total[slot.vendor] = node_total.get(slot.vendor, 0) + 1
            per_node_devices.setdefault(slot.node_uuid, []).append(
                NodeCapacityDeviceRecord(
                    vendor=slot.vendor,
                    model=slot.model,
                    total_memory_bytes=slot.total_memory_bytes,
                    busy=slot.busy,
                )
            )
            if slot.busy:
                continue
            free_by_vendor[slot.vendor] = free_by_vendor.get(slot.vendor, 0) + 1
            node_free = per_node_free.setdefault(slot.node_uuid, {})
            node_free[slot.vendor] = node_free.get(slot.vendor, 0) + 1
        return ClusterCapacityRecord(
            total_gpus_by_vendor=tuple(sorted(total_by_vendor.items())),
            free_gpus_by_vendor=tuple(sorted(free_by_vendor.items())),
            by_node=tuple(
                NodeCapacityRecord(
                    node_uuid=node_uuid,
                    total_by_vendor=tuple(sorted(per_node_total[node_uuid].items())),
                    free_by_vendor=tuple(sorted(per_node_free.get(node_uuid, {}).items())),
                    devices=tuple(sorted(
                        per_node_devices.get(node_uuid, ()),
                        key=lambda item: (item.vendor.casefold(), item.model.casefold(), item.total_memory_bytes, item.busy),
                    )),
                )
                for node_uuid in sorted(per_node_total)
            ),
        )

    def _capacity_pools(self, slug: str | None, include_disabled: bool):
        """为容量投影准备待统计的资源池，并尽量复用已预载入的成员关系记录。

        Args:
            slug: 指定资源池 slug；None 表示遍历全部。
            include_disabled: 未指定 slug 时是否包含已停用的池。

        Returns:
            (资源池记录, 预载入的关系记录或 None) 序列；第二项为 None 时需另行查询成员。

        Raises:
            ValueError: slug 文本非法。
        """
        if slug is not None:
            pool = self.get_resource_pool_by_slug(_strict_resource_pool_slug(slug))
            return ((pool, None),) if pool is not None else ()
        try:
            page = self._repository("GpuResourcePool").list(DataQuery(
                filters=() if include_disabled else (DataFilter("enabled", "eq", True),),
                ordering=(DataSort("slug"), DataSort("id")),
                page_size=500,
                include=(RelationPath("node_members"), RelationPath("device_members")),
            ))
        except PluginQuotaError:
            return tuple((pool, None) for pool in self.list_resource_pools(include_disabled=include_disabled))
        return tuple((ResourcePoolRecord.from_dto(record), record) for record in page.records)

    def list_resource_pool_capacities(
        self,
        *,
        slug: str | None = None,
        include_disabled: bool = False,
        snapshots: tuple[ResourcePoolManagementSnapshot, ...] | None = None,
    ) -> tuple[ResourcePoolCapacityRecord, ...]:
        """基于已声明成员和反向分配关系生成资源池容量投影。"""
        if snapshots is not None:
            slug_text = _strict_resource_pool_slug(slug) if slug is not None else None
            return tuple(
                ResourcePoolCapacityRecord(
                    id=item.pool.id, slug=item.pool.slug, name=item.pool.name, enabled=item.pool.enabled,
                    total_capacity=item.total_capacity, idle_capacity=item.idle_capacity,
                    active_allocations=item.total_capacity - item.idle_capacity,
                )
                for item in snapshots
                if (item.pool.slug == slug_text if slug_text is not None else include_disabled or item.pool.enabled)
            )
        pools = self._capacity_pools(slug, include_disabled)
        by_node: dict[str, list[bool]] = {}
        by_device: dict[tuple[str, str], list[bool]] = {}
        for slot in self.list_online_gpu_capacity_slots():
            node = self._canonical_node_uuid(slot.node_uuid)
            by_node.setdefault(node, []).append(slot.busy)
            by_device.setdefault((node, slot.accelerator_id), []).append(slot.busy)
        results: list[ResourcePoolCapacityRecord] = []
        for pool, record in pools:
            if record is None:
                nodes = self.list_resource_pool_nodes(pool.id)
                devices = self.list_resource_pool_devices(pool.id)
            else:
                nodes, devices = self._expanded_pool_members(record, pool)
            node_members = {self._canonical_node_uuid(node_uuid) for node_uuid, _note, *mode in nodes if mode != [False]}
            device_members = {
                (self._canonical_node_uuid(node_uuid), accelerator_id)
                for node_uuid, accelerator_id, _note in devices
            }
            groups = [by_node[node] for node in node_members if node in by_node]
            groups.extend(by_device[key] for key in device_members if key[0] not in node_members and key in by_device)
            total = sum(len(group) for group in groups)
            active = sum(sum(group) for group in groups)
            results.append(ResourcePoolCapacityRecord(
                id=pool.id,
                slug=pool.slug,
                name=pool.name,
                enabled=pool.enabled,
                total_capacity=total,
                idle_capacity=total - active,
                active_allocations=active,
            ))
        return tuple(results)

    def delete_resource_pool_by_slug(self, slug: str, *, expected_pool: object = _UNSPECIFIED_POOL_SCOPE) -> bool:
        """在单事务内删除资源池：先加节点锁串行化并发编辑，再清理成员与主记录。

        Args:
            slug: 目标资源池 slug。
            expected_pool: 期望的 (资源池 ID, 版本)；不符时按并发冲突拒绝。

        Returns:
            True 表示已删除；False 表示该 slug 不存在。

        Raises:
            ValueError: slug 文本非法。
            PluginConflictError: 成员或资源池版本发生并发变更。
        """
        slug_text = _strict_resource_pool_slug(slug)
        with self.__data.transaction() as transaction:
            pools = self._repository("GpuResourcePool", transaction)
            pool = self._lock_pool_member_edit(slug_text, transaction, expected_pool=expected_pool)
            if pool is None:
                return False
            nodes = self._repository("GpuResourcePoolNode", transaction)
            devices = self._repository("GpuResourcePoolDevice", transaction)
            self._delete_pool_members(nodes, pool_id=pool.id, member_kind="node")
            self._delete_pool_members(devices, pool_id=pool.id, member_kind="device")
            pools.delete(_record_key(pool.id), expected_version=pool.version)
        return True


__all__ = (
    "AllocationLeakRecoveryResult",
    "GpuAllocationRecord",
    "GpuAllocationProjection",
    "GpuAllocationProjectionPage",
    "GpuAllocationRequest",
    "GpuUtilizationAlertCandidate",
    "GpuDeviceRecord",
    "GpuDeviceStateChange",
    "GpuDeviceStateChangeBatch",
    "GpuInventoryItem",
    "GpuInventorySyncResult",
    "GangCancellationResult",
    "GangDispatchPreparation",
    "GangMemberDispatchPlanRecord",
    "GangMemberPlanSpec",
    "GangMemberStateFactRecord",
    "GangMemberStateResult",
    "GangRendezvousSecretBindingRecord",
    "GangRendezvousSecretBindingInvalidationResult",
    "GangRendezvousSecretBindingReleaseResult",
    "GangRendezvousPortClaimResult",
    "GangRendezvousPortLeaseRecord",
    "GangRendezvousPortReleaseResult",
    "GangSetRecord",
    "ClusterCapacityRecord",
    "GpuCapacitySlot",
    "NodeCapacityDeviceRecord",
    "NodeCapacityRecord",
    "ResourcePoolRecord",
    "ResourcePoolNodeMemberRecord",
    "ResourcePoolDeviceMemberRecord",
    "ResourcePoolCapacityRecord",
    "ResourcePoolMembershipSnapshot",
    "ResourcePoolManagementSnapshot",
    "QueueEntryRecord",
    "QueueEntryAgingBatch",
    "QueueEntryAgingCandidate",
    "QueueEntryAgingCurrent",
    "QueueEntryAgingResult",
    "QueueOrphanCandidate",
    "QueueOrphanRecoveryResult",
    "QueueCancellationResult",
    "QueuePriorityAdjustmentResult",
    "QueueRequeueResult",
    "QueueCompletionResult",
    "QueueFailureResult",
    "CANCEL_INTENT_MARKER_PREFIX",
    "CANCEL_RUNNER_REQUESTED_MARKER",
    "CANCEL_SETTLEMENT_PENDING_MARKER",
    "SchedulerDataRepository",
)
