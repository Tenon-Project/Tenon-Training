"""R43 跨服务存储配额与仅追加账本仓储。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Mapping

from src.plugin_sdk.data import (
    CreateRecord,
    DataFilter,
    DataQuery,
    DataSort,
    PageDTO,
    RecordDTO,
    RecordKey,
    UpdateRecord,
)
from src.plugin_sdk.errors import PluginConflictError
from src.plugin_sdk.time import parse_datetime_value

from ..exceptions import (
    Conflict, IDORError, InsufficientProjectQuota, InsufficientUserQuota, NotFound,
    StorageQuotaUnconfigured, UpstreamUnavailable, ValidationError,
)


GIB = 1024 ** 3
RESERVATION_TTL_SECONDS = 900
FRESHNESS_MAX_AGE_SECONDS = 300
RESOURCE_KINDS = frozenset({
    "workspace_volume",
})
# 代码仓库（Gitea）的存储配额由 Gitea 自己管理，平台不再计量它；
# 因此这里既无 scm_* 外部资源，也不再要求外部事实齐备才允许预留。
_INTERNAL_STORAGE_OWNERS = frozenset({"training-core", "training-workspace"})


@dataclass(frozen=True)
class StorageIdentity:
    """存储核算身份（所属插件、项目、用户、工作区与资源类型）。"""

    owner_plugin_id: str  # 所属插件标识。
    project_id: str  # 项目标识。
    user_id: int  # 用户标识。
    workspace_id: str  # 工作区标识。
    resource_kind: str  # 资源类型。

    @property
    def metered_volume(self) -> bool:
        """是否为需要计量的工作区卷。"""
        return self.owner_plugin_id == "training-workspace" and self.resource_kind == "workspace_volume"


@dataclass(frozen=True)
class StorageAmount:
    """存储用量数量（逻辑字节与 inode 数）。"""

    logical_bytes: int  # 逻辑字节数。
    inodes: int  # inode 数。


@dataclass(frozen=True)
class UsageMeasurement:
    """用量测量事实（代次、字节、inode、核算完整性与测量时间）。"""

    generation: int  # 测量代次。
    logical_bytes: int  # 逻辑字节数。
    physical_bytes: int | None  # 物理字节数。
    inodes: int | None  # inode 数。
    accounting_complete: bool  # 核算是否完整。
    measured_at: datetime  # 测量时间。
    allocation_id: str | None = None  # 关联分配标识。
    physical_scope: str = "project"  # 物理用量范围。


@dataclass(frozen=True)
class _Scope:
    """配额作用域快照（用户或项目维度的限额与用量）。"""

    id: str  # 记录标识。
    version: int  # 乐观版本号。
    scope_key: str  # 作用域键。
    scope_kind: str  # 作用域类型（user/project）。
    user_id: int | None  # 用户标识。
    project_id: str | None  # 项目标识。
    logical_bytes_limit: int  # 逻辑字节限额。
    reserved_logical_bytes: int  # 已预留逻辑字节。
    allocated_logical_bytes: int  # 已分配逻辑字节。
    unallocated_logical_bytes: int  # 未分配逻辑字节。
    reserved_inodes: int  # 已预留 inode。
    allocated_inodes: int  # 已分配 inode。
    unallocated_inodes: int  # 未分配 inode。
    physical_bytes: int  # 物理字节。
    incomplete_usage_count: int  # 不完整核算计数。
    quota_state: str  # 配额状态。

    @classmethod
    def from_dto(cls, value: RecordDTO) -> "_Scope":
        """从 DTO 构造作用域快照。"""
        fields = value.fields
        return cls(
            id=str(value.key.id),
            version=int(value.version or 0),
            scope_key=str(fields["scope_key"]),
            scope_kind=str(fields["scope_kind"]),
            user_id=int(fields["user_id"]) if fields["user_id"] is not None else None,
            project_id=str(fields["project_id"]) if fields["project_id"] is not None else None,
            logical_bytes_limit=int(fields["logical_bytes_limit"]),
            reserved_logical_bytes=int(fields["reserved_logical_bytes"]),
            allocated_logical_bytes=int(fields["allocated_logical_bytes"]),
            unallocated_logical_bytes=int(fields["unallocated_logical_bytes"]),
            reserved_inodes=int(fields["reserved_inodes"]),
            allocated_inodes=int(fields["allocated_inodes"]),
            unallocated_inodes=int(fields["unallocated_inodes"]),
            physical_bytes=int(fields["physical_bytes"]),
            incomplete_usage_count=int(fields["incomplete_usage_count"]),
            quota_state=str(fields["quota_state"]),
        )


_SCOPE_SELECT = (
    "scope_key", "scope_kind", "user_id", "project_id", "logical_bytes_limit",
    "reserved_logical_bytes", "allocated_logical_bytes", "unallocated_logical_bytes",
    "reserved_inodes", "allocated_inodes", "unallocated_inodes", "physical_bytes",
    "incomplete_usage_count", "quota_state", "version",
)
_RESERVATION_SELECT = (
    "request_hash", "owner_plugin_id", "project_id", "user_id", "workspace_id",
    "resource_kind", "logical_bytes", "inodes", "reserved_logical_bytes",
    "reserved_inodes", "state", "allocation_id", "expires_at", "released_at", "version",
)
_ALLOCATION_SELECT = (
    "reservation_id", "owner_plugin_id", "project_id", "user_id", "workspace_id",
    "resource_kind", "logical_bytes", "inodes", "state", "released_at", "version",
)
_USAGE_SELECT = (
    "usage_key", "owner_plugin_id", "project_id", "user_id", "workspace_id",
    "resource_kind", "allocation_id", "generation", "logical_bytes", "physical_scope", "physical_bytes",
    "inodes", "charged_logical_bytes", "charged_inodes", "accounting_complete",
    "measured_at", "version",
)


def _one(repository, query: DataQuery, *, label: str) -> RecordDTO | None:
    """查询唯一记录（ total 必须为 0 或 1，否则视为唯一性损坏）。"""
    page = repository.list(query)
    if type(page) is not PageDTO or page.total not in {0, 1} or len(page.records) != page.total:
        raise Conflict(f"{label} 唯一性已损坏")
    return page.records[0] if page.records else None


def _non_negative(value: object, *, field: str, positive: bool = False) -> int:
    """将值规范化为非负整数（positive 时要求大于零）。"""
    if isinstance(value, bool):
        raise ValidationError(f"{field} 必须是整数")
    try:
        normalized = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{field} 必须是整数") from exc
    if normalized < 0 or (positive and normalized == 0):
        raise ValidationError(f"{field} 超出允许范围")
    return normalized


def _quota_bytes(value: object) -> int:
    """将 GiB 配额值转换为字节数（校验有限性与正数）。"""
    if value is None:
        raise StorageQuotaUnconfigured("用户存储额度未配置")
    try:
        gib = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise UpstreamUnavailable("用户存储额度配置无效") from exc
    if not gib.is_finite() or gib <= 0:
        raise StorageQuotaUnconfigured("用户存储额度必须是非零有限值")
    result = int(gib * GIB)
    if result <= 0:
        raise UpstreamUnavailable("用户存储额度配置无效")
    return result


def _request_hash(identity: StorageIdentity, amount: StorageAmount) -> str:
    """计算预留请求的幂等哈希（身份 + 用量）。"""
    value = "\x1f".join((
        identity.owner_plugin_id,
        identity.project_id,
        str(identity.user_id),
        identity.workspace_id,
        identity.resource_kind,
        str(amount.logical_bytes),
        str(amount.inodes),
    ))
    return sha256(value.encode("utf-8")).hexdigest()


def _usage_key(identity: StorageIdentity) -> str:
    """计算用量记录的幂等键（身份五元组的 SHA-256）。"""
    value = "\x1f".join((
        identity.owner_plugin_id,
        identity.project_id,
        str(identity.user_id),
        identity.workspace_id,
        identity.resource_kind,
    ))
    return sha256(value.encode("utf-8")).hexdigest()


def _ledger_idempotency_key(operation_key: str, scope_kind: str) -> str:
    """生成作用域账本写入的幂等键（控制在宿主数据 API 键长度限制内）。"""
    digest = sha256(
        f"{operation_key}\x1f{scope_kind}".encode("utf-8")
    ).hexdigest()
    return f"storage-ledger:{digest}"


def _optional_record_int(value: object) -> int | None:
    """将可空记录值转换为整数（None 保持 None）。"""
    return None if value is None else int(value)


def _record_datetime(
    value: object,
    *,
    field: str,
    nullable: bool = False,
) -> datetime | None:
    """解析记录中的时间字段为 UTC datetime（nullable 时允许 None）。"""
    parsed = parse_datetime_value(value)
    if parsed is None and not nullable:
        raise Conflict(f"{field} 时间字段无效")
    return parsed.astimezone(timezone.utc) if parsed is not None else None


def _same_identity(fields: Mapping[str, object], identity: StorageIdentity) -> bool:
    """判断记录字段与存储身份是否完全一致。"""
    return (
        str(fields["owner_plugin_id"]) == identity.owner_plugin_id
        and str(fields["project_id"]) == identity.project_id
        and int(fields["user_id"]) == identity.user_id
        and str(fields["workspace_id"]) == identity.workspace_id
        and str(fields["resource_kind"]) == identity.resource_kind
    )


def _state_for(values: Mapping[str, int]) -> str:
    """根据用量与限额计算配额状态（incomplete/over_limit/within_limit）。"""
    if int(values["incomplete_usage_count"]) > 0:
        return "accounting_incomplete"
    billable = (
        int(values["reserved_logical_bytes"])
        + int(values["allocated_logical_bytes"])
        + int(values["unallocated_logical_bytes"])
    )
    return "over_limit" if billable >= int(values["logical_bytes_limit"]) else "within_limit"


class StorageAccountingRepository:
    """通过乐观锁行串行化用户与项目作用域的存储配额变更。"""

    __slots__ = ("__data", "__now")

    def __init__(self, data, *, now=None):
        """初始化仓储：注入数据 API 与时钟。"""
        self.__data = data
        self.__now = now or (lambda: datetime.now(timezone.utc))

    @staticmethod
    def _identity_filters(identity: StorageIdentity) -> tuple[DataFilter, ...]:
        """构造身份五元组的等值过滤条件。"""
        return (
            DataFilter("owner_plugin_id", "eq", identity.owner_plugin_id),
            DataFilter("project_id", "eq", identity.project_id),
            DataFilter("user_id", "eq", identity.user_id),
            DataFilter("workspace_id", "eq", identity.workspace_id),
            DataFilter("resource_kind", "eq", identity.resource_kind),
        )

    @staticmethod
    def _retry(operation):
        """重试包装：乐观锁冲突时最多重试 3 次。"""
        last_error = None
        for _attempt in range(3):
            try:
                return operation()
            except PluginConflictError as exc:
                last_error = exc
        raise Conflict("存储额度发生并发冲突，请重试") from last_error

    def _project_facts(self, transaction, identity: StorageIdentity) -> tuple[int, int]:
        """获取项目事实：返回（项目属主用户，预算来源用户）。"""
        owner, budget_source, _project_token, _member_token = self._project_snapshot(transaction, identity)
        return owner, budget_source

    def _project_snapshot(self, transaction, identity: StorageIdentity) -> tuple[int, int, tuple, tuple | None]:
        """读取项目快照：校验项目存在、未归档、用户为成员，返回属主与预算来源。"""
        projects = transaction.repository("Project")
        project = _one(projects, DataQuery(
            filters=(DataFilter("id", "eq", identity.project_id),),
            page_size=1,
            select=("owner_user_id", "budget_source_user_id", "archived"),
        ), label="Project")
        if project is None:
            raise NotFound("项目不存在")
        if bool(project.fields["archived"]):
            raise Conflict("项目已归档")
        owner_user_id = int(project.fields["owner_user_id"])
        budget_source_user_id = int(project.fields["budget_source_user_id"])
        member_token = None
        if identity.user_id != owner_user_id:
            member = _one(transaction.repository("ProjectMember"), DataQuery(
                filters=(
                    DataFilter("project_id", "eq", identity.project_id),
                    DataFilter("user_id", "eq", identity.user_id),
                ),
                page_size=1,
                select=("user_id",),
            ), label="ProjectMember")
            if member is None:
                raise IDORError("用户不属于目标项目")
            member_token = (str(member.key.id), member.version)
        return (owner_user_id, budget_source_user_id,
                (str(project.key.id), project.version), member_token)

    def project_budget_identity(self, project_id: str) -> dict[str, object]:
        """查询项目预算身份：预算来源用户与逻辑字节限额。"""
        with self.__data.transaction() as transaction:
            project = _one(transaction.repository("Project"), DataQuery(
                filters=(DataFilter("id", "eq", project_id),),
                page_size=1,
                select=("budget_source_user_id", "archived"),
            ), label="Project")
            if project is None:
                raise NotFound("项目不存在")
            if bool(project.fields["archived"]):
                raise Conflict("项目已归档")
            budget_source_user_id = _non_negative(
                project.fields["budget_source_user_id"],
                field="budget_source_user_id",
                positive=True,
            )
            logical_bytes_limit = self._pool_limit(
                transaction,
                budget_source_user_id,
            )
        return {
            "project_id": project_id,
            "budget_source_user_id": budget_source_user_id,
            "logical_bytes_limit": logical_bytes_limit,
        }

    def project_status(self, project_id: str) -> dict[str, object]:
        """查询项目存储状态：用户与项目作用域配额、核算完整性与可写性。"""
        now = self.__now()
        with self.__data.transaction() as transaction:
            project = _one(transaction.repository("Project"), DataQuery(
                filters=(DataFilter("id", "eq", project_id),),
                page_size=1,
                select=("budget_source_user_id", "archived"),
            ), label="Project")
            if project is None:
                raise NotFound("项目不存在")
            if bool(project.fields["archived"]):
                raise Conflict("项目已归档")
            budget_source_user_id = _non_negative(
                project.fields["budget_source_user_id"],
                field="budget_source_user_id",
                positive=True,
            )
            limit = self._pool_limit(transaction, budget_source_user_id)
            user_scope = self._scope_or_empty(
                transaction,
                kind="user",
                value=budget_source_user_id,
                limit=limit,
            )
            project_scope = self._scope_or_empty(
                transaction,
                kind="project",
                value=project_id,
                limit=limit,
            )
            external_freshness = "unknown"
        quota_state = self._combined_quota_state(user_scope, project_scope)
        accounting_complete = (
            user_scope.incomplete_usage_count == 0
            and project_scope.incomplete_usage_count == 0
        )
        return {
            "project_id": project_id,
            "quota_state": quota_state,
            "user_quota_state": user_scope.quota_state,
            "project_quota_state": project_scope.quota_state,
            "accounting_complete": accounting_complete,
            "external_freshness": external_freshness,
            "writable": quota_state == "within_limit" and accounting_complete,
        }

    @staticmethod
    def _pool_limit(transaction, user_id: int) -> int:
        """查询用户资源池的逻辑字节限额。"""
        limit, _id, _version = StorageAccountingRepository._pool_snapshot(transaction, user_id)
        return limit

    @staticmethod
    def _pool_snapshot(transaction, user_id: int) -> tuple[int, str, int | None]:
        """读取用户资源池快照：限额、记录标识与版本号。"""
        pool = _one(transaction.repository("UserResourcePool"), DataQuery(
            filters=(DataFilter("user_id", "eq", user_id),),
            page_size=1,
            select=("storage_gb_limit",),
        ), label="UserResourcePool")
        if pool is None:
            raise UpstreamUnavailable("用户资源池不存在")
        return _quota_bytes(pool.fields["storage_gb_limit"]), str(pool.key.id), pool.version

    @staticmethod
    def _scope_key(kind: str, value: object) -> str:
        """构造作用域键（类型:值）。"""
        return f"{kind}:{value}"

    def _scope(self, transaction, *, kind: str, value: object, limit: int) -> _Scope:
        """获取或创建配额作用域（幂等创建，带限额）。"""
        repository = transaction.repository("StorageQuotaScope")
        scope_key = self._scope_key(kind, value)
        found = _one(repository, DataQuery(
            filters=(DataFilter("scope_key", "eq", scope_key),),
            page_size=1,
            select=_SCOPE_SELECT,
        ), label="StorageQuotaScope")
        if found is not None:
            return self._scope_with_limit(_Scope.from_dto(found), limit=limit)
        values = {
            "scope_key": scope_key,
            "scope_kind": kind,
            "user_id": int(value) if kind == "user" else None,
            "project_id": str(value) if kind == "project" else None,
            "logical_bytes_limit": limit,
            "reserved_logical_bytes": 0,
            "allocated_logical_bytes": 0,
            "unallocated_logical_bytes": 0,
            "reserved_inodes": 0,
            "allocated_inodes": 0,
            "unallocated_inodes": 0,
            "physical_bytes": 0,
            "incomplete_usage_count": 0,
            "quota_state": "within_limit",
        }
        created = repository.create(
            CreateRecord(values),
            idempotency_key=f"storage-scope:{scope_key}",
            select=_SCOPE_SELECT,
        )
        return _Scope.from_dto(created)

    @staticmethod
    def _scope_with_limit(scope: _Scope, *, limit: int) -> _Scope:
        """用最新限额替换作用域限额并重算配额状态。"""
        adjusted = replace(scope, logical_bytes_limit=limit)
        quota_state = _state_for({
            "logical_bytes_limit": adjusted.logical_bytes_limit,
            "reserved_logical_bytes": adjusted.reserved_logical_bytes,
            "allocated_logical_bytes": adjusted.allocated_logical_bytes,
            "unallocated_logical_bytes": adjusted.unallocated_logical_bytes,
            "incomplete_usage_count": adjusted.incomplete_usage_count,
        })
        return replace(adjusted, quota_state=quota_state)

    def _scope_or_empty(
        self,
        transaction,
        *,
        kind: str,
        value: object,
        limit: int,
    ) -> _Scope:
        """查询作用域，不存在时返回全零空作用域（不创建记录）。"""
        found = _one(transaction.repository("StorageQuotaScope"), DataQuery(
            filters=(DataFilter("scope_key", "eq", self._scope_key(kind, value)),),
            page_size=1,
            select=_SCOPE_SELECT,
        ), label="StorageQuotaScope")
        if found is not None:
            return self._scope_with_limit(_Scope.from_dto(found), limit=limit)
        return _Scope(
            id="",
            version=0,
            scope_key=self._scope_key(kind, value),
            scope_kind=kind,
            user_id=int(value) if kind == "user" else None,
            project_id=str(value) if kind == "project" else None,
            logical_bytes_limit=limit,
            reserved_logical_bytes=0,
            allocated_logical_bytes=0,
            unallocated_logical_bytes=0,
            reserved_inodes=0,
            allocated_inodes=0,
            unallocated_inodes=0,
            physical_bytes=0,
            incomplete_usage_count=0,
            quota_state="within_limit",
        )

    def _scopes(self, transaction, identity: StorageIdentity) -> tuple[_Scope, _Scope]:
        """按固定顺序获取用户与项目作用域（用户作用域先读先更新）。"""
        _owner, budget_source = self._project_facts(transaction, identity)
        if (
            identity.owner_plugin_id not in _INTERNAL_STORAGE_OWNERS
            and identity.user_id != budget_source
        ):
            raise IDORError("外部项目核算必须绑定项目预算来源用户")
        user_limit = self._pool_limit(transaction, identity.user_id)
        project_limit = self._pool_limit(transaction, budget_source)
        # Lock ordering is contractual: user scope is always read/updated first.
        user_scope = self._scope(transaction, kind="user", value=identity.user_id, limit=user_limit)
        project_scope = self._scope(
            transaction, kind="project", value=identity.project_id, limit=project_limit,
        )
        return user_scope, project_scope

    @staticmethod
    def _scope_values(scope: _Scope, **deltas: int) -> dict[str, int | str]:
        """在作用域当前值上叠加增量，校验非负并重算配额状态。"""
        values: dict[str, int | str] = {
            "logical_bytes_limit": scope.logical_bytes_limit,
            "reserved_logical_bytes": scope.reserved_logical_bytes,
            "allocated_logical_bytes": scope.allocated_logical_bytes,
            "unallocated_logical_bytes": scope.unallocated_logical_bytes,
            "reserved_inodes": scope.reserved_inodes,
            "allocated_inodes": scope.allocated_inodes,
            "unallocated_inodes": scope.unallocated_inodes,
            "physical_bytes": scope.physical_bytes,
            "incomplete_usage_count": scope.incomplete_usage_count,
        }
        for field, delta in deltas.items():
            if field not in values:
                raise ValueError(f"未知 scope delta: {field}")
            values[field] = int(values[field]) + int(delta)
            if int(values[field]) < 0:
                raise Conflict("存储额度账本出现负数")
        values["quota_state"] = _state_for(values)
        return values

    @staticmethod
    def _assert_reservable(scope: _Scope, *, logical_delta: int) -> None:
        """断言作用域可容纳新的预留（核算不完整或超额时抛异常）。"""
        if scope.incomplete_usage_count > 0:
            raise UpstreamUnavailable("存储核算不完整，新的预留已关闭")
        projected = (
            scope.reserved_logical_bytes
            + scope.allocated_logical_bytes
            + scope.unallocated_logical_bytes
            + logical_delta
        )
        if projected > scope.logical_bytes_limit:
            remaining = max(0, scope.logical_bytes_limit - (
                scope.reserved_logical_bytes
                + scope.allocated_logical_bytes
                + scope.unallocated_logical_bytes
            ))
            quota_error = InsufficientUserQuota if scope.scope_kind == "user" else InsufficientProjectQuota
            raise quota_error(requested=Decimal(logical_delta), remaining=Decimal(remaining))

    @staticmethod
    def _update_scope(transaction, scope: _Scope, values: Mapping[str, object]) -> _Scope:
        """以乐观锁更新作用域记录并返回新快照。"""
        updated = transaction.repository("StorageQuotaScope").update(
            RecordKey(scope.id),
            UpdateRecord(dict(values)),
            expected_version=scope.version,
            select=_SCOPE_SELECT,
        )
        return _Scope.from_dto(updated)

    @staticmethod
    def _active_allocations(transaction, identity: StorageIdentity) -> tuple[RecordDTO, ...]:
        """查询身份下所有 active 状态的存储分配。"""
        page = transaction.repository("StorageAllocation").list(DataQuery(
            filters=(*StorageAccountingRepository._identity_filters(identity), DataFilter("state", "eq", "active")),
            ordering=(DataSort("created_at", "asc"), DataSort("id", "asc")),
            page_size=500,
            select=_ALLOCATION_SELECT,
        ))
        return tuple(page.records)

    @staticmethod
    @staticmethod
    def _current_usage(transaction, identity: StorageIdentity) -> RecordDTO | None:
        """查询身份的当前用量记录（StorageUsageCurrent）。"""
        return _one(transaction.repository("StorageUsageCurrent"), DataQuery(
            filters=(DataFilter("usage_key", "eq", _usage_key(identity)),),
            page_size=1,
            select=_USAGE_SELECT,
        ), label="StorageUsageCurrent")

    def _write_ledgers(
        self,
        transaction,
        *,
        identity: StorageIdentity,
        operation_key: str,
        event_type: str,
        occurred_at: datetime,
        reservation_id: str | None = None,
        allocation_id: str | None = None,
        usage_id: str | None = None,
        generation: int | None = None,
        logical_bytes: int = 0,
        physical_scope: str = "project",
        physical_bytes: int | None = 0,
        inodes: int | None = 0,
        accounting_complete: bool = True,
        physical_bytes_delta: int = 0,
        **deltas: int,
    ) -> None:
        """为用户与项目两个作用域各写一条仅追加账本记录（幂等键去重）。"""
        repository = transaction.repository("StorageUsageLedger")
        for scope_kind, scope_value in (("user", identity.user_id), ("project", identity.project_id)):
            scope_key = self._scope_key(scope_kind, scope_value)
            values = {
                "scope_key": scope_key,
                "scope_kind": scope_kind,
                "owner_plugin_id": identity.owner_plugin_id,
                "project_id": identity.project_id,
                "user_id": identity.user_id,
                "workspace_id": identity.workspace_id,
                "resource_kind": identity.resource_kind,
                "event_type": event_type,
                "reservation_id": reservation_id,
                "allocation_id": allocation_id,
                "usage_id": usage_id,
                "generation": generation,
                "physical_scope": physical_scope,
                "reserved_logical_delta": int(deltas.get("reserved_logical_bytes", 0)),
                "allocated_logical_delta": int(deltas.get("allocated_logical_bytes", 0)),
                "unallocated_logical_delta": int(deltas.get("unallocated_logical_bytes", 0)),
                "reserved_inode_delta": int(deltas.get("reserved_inodes", 0)),
                "allocated_inode_delta": int(deltas.get("allocated_inodes", 0)),
                "unallocated_inode_delta": int(deltas.get("unallocated_inodes", 0)),
                "physical_bytes_delta": int(physical_bytes_delta),
                "logical_bytes": logical_bytes,
                "physical_bytes": physical_bytes,
                "inodes": inodes,
                "accounting_complete": bool(accounting_complete),
                "occurred_at": occurred_at,
            }
            repository.create(
                CreateRecord(values),
                idempotency_key=_ledger_idempotency_key(operation_key, scope_kind),
                select=("event_type",),
            )

    def reserve(
        self,
        identity: StorageIdentity,
        amount: StorageAmount,
        *,
        idempotency_key: str,
    ) -> dict[str, object]:
        """预留存储配额（带并发重试）。"""
        return self._retry(lambda: self._reserve_once(identity, amount, idempotency_key=idempotency_key))

    def _reserve_once(
        self,
        identity: StorageIdentity,
        amount: StorageAmount,
        *,
        idempotency_key: str,
    ) -> dict[str, object]:
        """单次预留：幂等重放、过期释放、额度断言、更新作用域并写账本。"""
        now = self.__now()
        request_hash = _request_hash(identity, amount)
        with self.__data.transaction() as transaction:
            reservations = transaction.repository("StorageReservation")
            replay = _one(reservations, DataQuery(
                filters=(DataFilter("idempotency_key", "eq", idempotency_key),),
                page_size=1,
                select=_RESERVATION_SELECT,
            ), label="StorageReservation idempotency")
            if replay is not None:
                if str(replay.fields["request_hash"]) != request_hash:
                    raise Conflict("幂等键已绑定不同的存储预留请求")
                return self._reservation_result(replay, replayed=True)

            from ..services.job_deletion import touch_project_scope
            touch_project_scope(transaction, project_id=identity.project_id)
            user_scope, project_scope = self._scopes(transaction, identity)
            active_reservation = _one(reservations, DataQuery(
                filters=(*self._identity_filters(identity), DataFilter("state", "eq", "active")),
                page_size=1,
                select=_RESERVATION_SELECT,
            ), label="StorageReservation active")
            expired_reserved_bytes = 0
            expired_reserved_inodes = 0
            if active_reservation is not None:
                expires_at = _record_datetime(
                    active_reservation.fields["expires_at"],
                    field="StorageReservation.expires_at",
                )
                if expires_at > now:
                    raise Conflict("该资源已有进行中的存储预留")
                expired_reserved_bytes = int(active_reservation.fields["reserved_logical_bytes"])
                expired_reserved_inodes = int(active_reservation.fields["reserved_inodes"])
                reservations.update(
                    active_reservation.key,
                    UpdateRecord({"state": "released", "released_at": now}),
                    expected_version=active_reservation.version,
                    select=("state",),
                )

            allocations = self._active_allocations(transaction, identity)
            current_allocated = sum(int(item.fields["logical_bytes"]) for item in allocations)
            current_inodes = sum(int(item.fields["inodes"]) for item in allocations)
            reserved_bytes = max(0, amount.logical_bytes - current_allocated)
            reserved_inodes = max(0, amount.inodes - current_inodes)
            if identity.metered_volume:
                reserved_bytes = reserved_inodes = 0
            net_reserved_bytes = reserved_bytes - expired_reserved_bytes
            net_reserved_inodes = reserved_inodes - expired_reserved_inodes

            for scope in (user_scope, project_scope):
                effective = replace(
                    scope,
                    reserved_logical_bytes=scope.reserved_logical_bytes - expired_reserved_bytes,
                    reserved_inodes=scope.reserved_inodes - expired_reserved_inodes,
                )
                self._assert_reservable(
                    effective, logical_delta=1 if identity.metered_volume and not allocations else reserved_bytes
                )
            deltas = {
                "reserved_logical_bytes": net_reserved_bytes,
                "reserved_inodes": net_reserved_inodes,
            }
            self._update_scope(transaction, user_scope, self._scope_values(user_scope, **deltas))
            self._update_scope(transaction, project_scope, self._scope_values(project_scope, **deltas))
            created = reservations.create(CreateRecord({
                "request_hash": request_hash,
                "owner_plugin_id": identity.owner_plugin_id,
                "project_id": identity.project_id,
                "user_id": identity.user_id,
                "workspace_id": identity.workspace_id,
                "resource_kind": identity.resource_kind,
                "logical_bytes": amount.logical_bytes,
                "inodes": amount.inodes,
                "reserved_logical_bytes": reserved_bytes,
                "reserved_inodes": reserved_inodes,
                "state": "active",
                "allocation_id": None,
                "expires_at": datetime.fromtimestamp(
                    now.timestamp() + RESERVATION_TTL_SECONDS, tz=timezone.utc,
                ),
                "released_at": None,
            }), idempotency_key=idempotency_key, select=_RESERVATION_SELECT)
            if active_reservation is not None:
                self._write_ledgers(
                    transaction,
                    identity=identity,
                    operation_key=f"storage-ledger:expire:{active_reservation.key.id}",
                    event_type="expired",
                    occurred_at=now,
                    reservation_id=str(active_reservation.key.id),
                    logical_bytes=int(active_reservation.fields["logical_bytes"]),
                    inodes=int(active_reservation.fields["inodes"]),
                    reserved_logical_bytes=-expired_reserved_bytes,
                    reserved_inodes=-expired_reserved_inodes,
                )
            self._write_ledgers(
                transaction,
                identity=identity,
                operation_key=f"storage-ledger:reserve:{created.key.id}",
                event_type="reserved",
                occurred_at=now,
                reservation_id=str(created.key.id),
                logical_bytes=amount.logical_bytes,
                inodes=amount.inodes,
                reserved_logical_bytes=reserved_bytes,
                reserved_inodes=reserved_inodes,
            )
            return self._reservation_result(created, replayed=False)

    @staticmethod
    def _reservation_result(value: RecordDTO, *, replayed: bool) -> dict[str, object]:
        """将预留记录 DTO 转换为对外结果字典（含是否重放标记）。"""
        return {
            "reservation_id": str(value.key.id),
            "expires_at": _record_datetime(
                value.fields["expires_at"],
                field="StorageReservation.expires_at",
            ),
            "state": str(value.fields["state"]),
            "replayed": replayed,
        }

    def commit(
        self,
        identity: StorageIdentity,
        reservation_id: str,
        amount: StorageAmount,
        *,
        idempotency_key: str,
    ) -> dict[str, object]:
        """提交存储预留为正式分配（带乐观锁冲突重试）。"""
        result = self._retry(lambda: self._commit_once(
            identity, reservation_id, amount, idempotency_key=idempotency_key,
        ))
        if result.pop("expired", False):
            raise Conflict("存储预留已过期并释放")
        return result

    def _commit_once(
        self,
        identity: StorageIdentity,
        reservation_id: str,
        amount: StorageAmount,
        *,
        idempotency_key: str,
    ) -> dict[str, object]:
        """单次提交：校验预留归属与用量，过期则释放，否则转正式分配并写账本。"""
        now = self.__now()
        with self.__data.transaction() as transaction:
            from ..services.job_deletion import touch_project_scope
            touch_project_scope(transaction, project_id=identity.project_id)
            reservations = transaction.repository("StorageReservation")
            reservation = reservations.get(key=RecordKey(reservation_id), select=_RESERVATION_SELECT)
            if reservation is None:
                raise NotFound("存储预留不存在")
            if not _same_identity(reservation.fields, identity):
                raise IDORError("存储预留不属于当前调用方或项目")
            if int(reservation.fields["logical_bytes"]) != amount.logical_bytes or int(
                reservation.fields["inodes"]
            ) != amount.inodes:
                raise Conflict("提交用量与预留目标不一致")
            state = str(reservation.fields["state"])
            if state == "committed":
                return {
                    "allocation_id": str(reservation.fields["allocation_id"]),
                    "state": "active",
                    "replayed": True,
                    "expired": False,
                }
            if state == "released":
                raise Conflict("存储预留已释放")

            user_scope, project_scope = self._scopes(transaction, identity)
            expires_at = _record_datetime(
                reservation.fields["expires_at"],
                field="StorageReservation.expires_at",
            )
            if expires_at <= now:
                deltas = {
                    "reserved_logical_bytes": -int(reservation.fields["reserved_logical_bytes"]),
                    "reserved_inodes": -int(reservation.fields["reserved_inodes"]),
                }
                self._update_scope(transaction, user_scope, self._scope_values(user_scope, **deltas))
                self._update_scope(transaction, project_scope, self._scope_values(project_scope, **deltas))
                reservations.update(
                    reservation.key,
                    UpdateRecord({"state": "released", "released_at": now}),
                    expected_version=reservation.version,
                    select=("state",),
                )
                self._write_ledgers(
                    transaction,
                    identity=identity,
                    operation_key=f"storage-ledger:expire:{reservation_id}",
                    event_type="expired",
                    occurred_at=now,
                    reservation_id=reservation_id,
                    logical_bytes=amount.logical_bytes,
                    inodes=amount.inodes,
                    **deltas,
                )
                return {"expired": True}

            old_allocations = self._active_allocations(transaction, identity)
            old_logical = sum(int(item.fields["logical_bytes"]) for item in old_allocations)
            old_inodes = sum(int(item.fields["inodes"]) for item in old_allocations)
            usage = self._current_usage(transaction, identity)
            if identity.metered_volume:
                # Resize must not silently release unknown legacy use before a
                # complete measurement. New volumes still start with zero charge.
                measured = usage is not None and usage.fields["accounting_complete"] is True
                amount = StorageAmount(logical_bytes=0 if measured else old_logical,
                                       inodes=0 if measured else old_inodes)
            allocations = transaction.repository("StorageAllocation")
            for old in old_allocations:
                allocations.update(
                    old.key,
                    UpdateRecord({"state": "released", "released_at": now}),
                    expected_version=old.version,
                    select=("state",),
                )
            allocation = allocations.create(CreateRecord({
                "reservation_id": reservation_id,
                "owner_plugin_id": identity.owner_plugin_id,
                "project_id": identity.project_id,
                "user_id": identity.user_id,
                "workspace_id": identity.workspace_id,
                "resource_kind": identity.resource_kind,
                "logical_bytes": amount.logical_bytes,
                "inodes": amount.inodes,
                "state": "active",
                "released_at": None,
            }), idempotency_key=f"storage-allocation:{reservation_id}", select=_ALLOCATION_SELECT)

            old_charged_logical = int(usage.fields["charged_logical_bytes"]) if usage else 0
            old_charged_inodes = int(usage.fields["charged_inodes"]) if usage else 0
            new_charged_logical = max(0, int(usage.fields["logical_bytes"]) - amount.logical_bytes) if usage else 0
            new_charged_inodes = (
                max(0, (_optional_record_int(usage.fields["inodes"]) or 0) - amount.inodes)
                if usage else 0
            )
            if usage is not None:
                transaction.repository("StorageUsageCurrent").update(
                    usage.key,
                    UpdateRecord({
                        "allocation_id": str(allocation.key.id),
                        "charged_logical_bytes": new_charged_logical,
                        "charged_inodes": new_charged_inodes,
                    }),
                    expected_version=usage.version,
                    select=("allocation_id",),
                )
            deltas = {
                "reserved_logical_bytes": -int(reservation.fields["reserved_logical_bytes"]),
                "reserved_inodes": -int(reservation.fields["reserved_inodes"]),
                "allocated_logical_bytes": amount.logical_bytes - old_logical,
                "allocated_inodes": amount.inodes - old_inodes,
                "unallocated_logical_bytes": new_charged_logical - old_charged_logical,
                "unallocated_inodes": new_charged_inodes - old_charged_inodes,
            }
            self._update_scope(transaction, user_scope, self._scope_values(user_scope, **deltas))
            self._update_scope(transaction, project_scope, self._scope_values(project_scope, **deltas))
            reservations.update(
                reservation.key,
                UpdateRecord({"state": "committed", "allocation_id": str(allocation.key.id)}),
                expected_version=reservation.version,
                select=("state",),
            )
            self._write_ledgers(
                transaction,
                identity=identity,
                operation_key=idempotency_key,
                event_type="committed",
                occurred_at=now,
                reservation_id=reservation_id,
                allocation_id=str(allocation.key.id),
                logical_bytes=amount.logical_bytes,
                inodes=amount.inodes,
                **deltas,
            )
            return {
                "allocation_id": str(allocation.key.id),
                "state": "active",
                "replayed": False,
                "expired": False,
            }

    def release(
        self,
        identity: StorageIdentity,
        reservation_id: str,
        *,
        idempotency_key: str,
    ) -> dict[str, object]:
        """释放存储预留（带乐观锁冲突重试）。"""
        return self._retry(lambda: self._release_once(
            identity, reservation_id, idempotency_key=idempotency_key,
        ))

    def _release_once(
        self,
        identity: StorageIdentity,
        reservation_id: str,
        *,
        idempotency_key: str,
    ) -> dict[str, object]:
        """单次释放：校验预留归属，幂等重放或释放额度并写账本。"""
        now = self.__now()
        with self.__data.transaction() as transaction:
            reservations = transaction.repository("StorageReservation")
            reservation = reservations.get(key=RecordKey(reservation_id), select=_RESERVATION_SELECT)
            if reservation is None:
                raise NotFound("存储预留不存在")
            if not _same_identity(reservation.fields, identity):
                raise IDORError("存储预留不属于当前调用方或项目")
            if str(reservation.fields["state"]) == "released":
                return {
                    "reservation_id": reservation_id,
                    "allocation_id": (
                        str(reservation.fields["allocation_id"])
                        if reservation.fields["allocation_id"] else None
                    ),
                    "state": "released",
                    "released_at": _record_datetime(
                        reservation.fields["released_at"],
                        field="StorageReservation.released_at",
                    ),
                    "replayed": True,
                }

            user_scope, project_scope = self._scopes(transaction, identity)
            deltas = {
                "reserved_logical_bytes": 0,
                "reserved_inodes": 0,
                "allocated_logical_bytes": 0,
                "allocated_inodes": 0,
                "unallocated_logical_bytes": 0,
                "unallocated_inodes": 0,
            }
            allocation_id = reservation.fields["allocation_id"]
            if str(reservation.fields["state"]) == "active":
                deltas["reserved_logical_bytes"] = -int(reservation.fields["reserved_logical_bytes"])
                deltas["reserved_inodes"] = -int(reservation.fields["reserved_inodes"])
            elif allocation_id:
                allocations = transaction.repository("StorageAllocation")
                allocation = allocations.get(key=RecordKey(str(allocation_id)), select=_ALLOCATION_SELECT)
                if allocation is not None and str(allocation.fields["state"]) == "active":
                    if not _same_identity(allocation.fields, identity):
                        raise IDORError("存储分配不属于当前调用方或项目")
                    deltas["allocated_logical_bytes"] = -int(allocation.fields["logical_bytes"])
                    deltas["allocated_inodes"] = -int(allocation.fields["inodes"])
                    usage = self._current_usage(transaction, identity)
                    if usage is not None and str(usage.fields["allocation_id"] or "") == str(allocation_id):
                        new_charge_logical = int(usage.fields["logical_bytes"])
                        new_charge_inodes = _optional_record_int(usage.fields["inodes"]) or 0
                        deltas["unallocated_logical_bytes"] = (
                            new_charge_logical - int(usage.fields["charged_logical_bytes"])
                        )
                        deltas["unallocated_inodes"] = (
                            new_charge_inodes - int(usage.fields["charged_inodes"])
                        )
                        transaction.repository("StorageUsageCurrent").update(
                            usage.key,
                            UpdateRecord({
                                "allocation_id": None,
                                "charged_logical_bytes": new_charge_logical,
                                "charged_inodes": new_charge_inodes,
                            }),
                            expected_version=usage.version,
                            select=("allocation_id",),
                        )
                    allocations.update(
                        allocation.key,
                        UpdateRecord({"state": "released", "released_at": now}),
                        expected_version=allocation.version,
                        select=("state",),
                    )
            self._update_scope(transaction, user_scope, self._scope_values(user_scope, **deltas))
            self._update_scope(transaction, project_scope, self._scope_values(project_scope, **deltas))
            updated = reservations.update(
                reservation.key,
                UpdateRecord({"state": "released", "released_at": now}),
                expected_version=reservation.version,
                select=_RESERVATION_SELECT,
            )
            self._write_ledgers(
                transaction,
                identity=identity,
                operation_key=idempotency_key,
                event_type="released",
                occurred_at=now,
                reservation_id=reservation_id,
                allocation_id=str(allocation_id) if allocation_id else None,
                logical_bytes=int(reservation.fields["logical_bytes"]),
                inodes=int(reservation.fields["inodes"]),
                **deltas,
            )
            return {
                "reservation_id": reservation_id,
                "allocation_id": str(allocation_id) if allocation_id else None,
                "state": "released",
                "released_at": _record_datetime(
                    updated.fields["released_at"],
                    field="StorageReservation.released_at",
                ),
                "replayed": False,
            }

    def _workspace_deleted_ledger(self, transaction, identity: StorageIdentity):
        """查询工作区销毁墓碑账本记录（仅培训插件工作区卷，无则返回 None）。"""
        if identity.owner_plugin_id != "training-workspace" or identity.resource_kind != "workspace_volume":
            return None
        return _one(transaction.repository("StorageUsageLedger"), DataQuery(
            filters=(DataFilter("scope_kind", "eq", "user"),
                     DataFilter("owner_plugin_id", "eq", identity.owner_plugin_id),
                     DataFilter("project_id", "eq", identity.project_id),
                     DataFilter("user_id", "eq", identity.user_id),
                     DataFilter("workspace_id", "eq", identity.workspace_id),
                     DataFilter("resource_kind", "eq", identity.resource_kind),
                     DataFilter("event_type", "eq", "workspace_destroyed")),
            page_size=1,
        ), label="Workspace deletion storage receipt")

    def publish_workspace_destroyed(self, identity: StorageIdentity, measurement: UsageMeasurement, *,
                                    reservation_id: str, allocation_id: str, idempotency_key: str) -> dict:
        """清除精确终态的工作区存储核算；保留不可变账本围栏。"""
        if (identity.owner_plugin_id != "training-workspace" or identity.resource_kind != "workspace_volume"
                or measurement.logical_bytes != 0 or measurement.physical_bytes != 0 or measurement.inodes != 0
                or measurement.accounting_complete is not True or measurement.allocation_id != allocation_id):
            raise IDORError("invalid workspace destruction measurement")
        return self._retry(lambda: self._publish_workspace_destroyed_once(identity, measurement,
            reservation_id=reservation_id, allocation_id=allocation_id, idempotency_key=idempotency_key))

    def _publish_workspace_destroyed_once(self, identity, measurement, *, reservation_id, allocation_id, idempotency_key):
        """单次工作区销毁结算：校验预留/分配身份一致，清零用量并写销毁账本。"""
        now = self.__now()
        with self.__data.transaction() as transaction:
            reservation = transaction.repository("StorageReservation").get(key=RecordKey(reservation_id), select=_RESERVATION_SELECT)
            allocation = transaction.repository("StorageAllocation").get(key=RecordKey(allocation_id), select=_ALLOCATION_SELECT)
            if (reservation is None or allocation is None or not _same_identity(reservation.fields, identity)
                    or not _same_identity(allocation.fields, identity)
                    or str(reservation.fields.get("allocation_id")) != allocation_id
                    or str(allocation.fields.get("reservation_id")) != reservation_id
                    or allocation.fields.get("state") not in {"active", "released"}):
                raise IDORError("workspace destruction allocation identity differs")
            released = allocation.fields["state"] == "released"
            if released != (reservation.fields.get("state") == "released"):
                raise Conflict("workspace destruction reservation state differs")
            current = self._current_usage(transaction, identity)
            tombstone = self._workspace_deleted_ledger(transaction, identity)
            if tombstone is not None:
                if (str(tombstone.fields.get("allocation_id")) != allocation_id
                        or str(tombstone.fields.get("reservation_id")) != reservation_id
                        or tombstone.fields.get("generation") != measurement.generation
                        or current is None or current.fields.get("generation") != measurement.generation
                        or any(current.fields.get(field) != 0 for field in ("logical_bytes", "physical_bytes", "inodes", "charged_logical_bytes", "charged_inodes"))
                        or current.fields.get("accounting_complete") is not True):
                    raise Conflict("workspace destruction receipt differs")
                return {"accepted": True, "stale": False, "generation": measurement.generation,
                        "quota_state": "within_limit", "replayed": True}
            if current is not None and (str(current.fields.get("allocation_id") or "") not in {"", allocation_id}
                    or int(current.fields["generation"]) >= measurement.generation
                    or current.fields.get("physical_scope") != "project"):
                raise Conflict("workspace destruction generation or allocation differs")
            # Existing allocations already establish both exact accounting scopes. This also permits
            # correcting a released historical reservation after its project/member row was removed.
            scopes = []
            for kind, value in (("user", identity.user_id), ("project", identity.project_id)):
                record = _one(transaction.repository("StorageQuotaScope"), DataQuery(
                    filters=(DataFilter("scope_key", "eq", self._scope_key(kind, value)),),
                    page_size=1, select=_SCOPE_SELECT), label="StorageQuotaScope")
                if record is None:
                    raise Conflict("workspace destruction accounting scope is absent")
                scopes.append(_Scope.from_dto(record))
            deltas = {"unallocated_logical_bytes": -int(current.fields["charged_logical_bytes"]) if current else 0,
                      "unallocated_inodes": -int(current.fields["charged_inodes"]) if current else 0,
                      "physical_bytes": -int(current.fields.get("physical_bytes") or 0) if current else 0,
                      "incomplete_usage_count": -1 if current and not current.fields["accounting_complete"] else 0}
            updated = [self._update_scope(transaction, scope, self._scope_values(scope, **deltas)) for scope in scopes]
            values = {"usage_key": _usage_key(identity), "owner_plugin_id": identity.owner_plugin_id,
                      "project_id": identity.project_id, "user_id": identity.user_id, "workspace_id": identity.workspace_id,
                      "resource_kind": identity.resource_kind, "allocation_id": None if released else allocation_id,
                      "generation": measurement.generation, "logical_bytes": 0, "physical_scope": "project",
                      "physical_bytes": 0, "inodes": 0, "charged_logical_bytes": 0, "charged_inodes": 0,
                      "accounting_complete": True, "measured_at": measurement.measured_at}
            usages = transaction.repository("StorageUsageCurrent")
            usage = usages.create(CreateRecord(values), idempotency_key=idempotency_key, select=_USAGE_SELECT) if current is None else usages.update(
                current.key, UpdateRecord({key: value for key, value in values.items() if key != "usage_key"}),
                expected_version=current.version, select=_USAGE_SELECT)
            self._write_ledgers(transaction, identity=identity, operation_key=idempotency_key,
                event_type="workspace_destroyed", occurred_at=now, reservation_id=reservation_id,
                allocation_id=allocation_id, usage_id=str(usage.key.id), generation=measurement.generation,
                logical_bytes=0, physical_scope="project", physical_bytes=0, inodes=0, accounting_complete=True,
                physical_bytes_delta=deltas["physical_bytes"],
                **{key: value for key, value in deltas.items() if key != "physical_bytes"})
            return {"accepted": True, "stale": False, "generation": measurement.generation,
                    "quota_state": self._combined_quota_state(*updated), "replayed": False}

    def publish(
        self,
        identity: StorageIdentity,
        measurement: UsageMeasurement,
        *,
        idempotency_key: str,
    ) -> dict[str, object]:
        """发布用量测量事实（带乐观锁冲突重试）。"""
        return self._retry(lambda: self._publish_once(
            identity, measurement, idempotency_key=idempotency_key,
        ))

    def _publish_once(
        self,
        identity: StorageIdentity,
        measurement: UsageMeasurement,
        *,
        idempotency_key: str,
    ) -> dict[str, object]:
        """单次发布：在事务内提交用量测量。"""
        now = self.__now()
        with self.__data.transaction() as transaction:
            return self._publish_in_transaction(
                transaction,
                identity,
                measurement,
                idempotency_key=idempotency_key,
                now=now,
            )

    @staticmethod
    def _combined_quota_state(user_scope: _Scope, project_scope: _Scope) -> str:
        """合并用户与项目作用域的配额状态（不完整优先，其次超额，否则正常）。"""
        states = {user_scope.quota_state, project_scope.quota_state}
        if "accounting_incomplete" in states:
            return "accounting_incomplete"
        if "over_limit" in states:
            return "over_limit"
        return "within_limit"

    @staticmethod
    def _same_measurement(current: RecordDTO, measurement: UsageMeasurement) -> bool:
        """判断当前用量记录与测量事实在全部字段上完全一致。"""
        return (
            int(current.fields["logical_bytes"]) == measurement.logical_bytes
            and str(current.fields["physical_scope"]) == measurement.physical_scope
            and _optional_record_int(current.fields["physical_bytes"])
            == measurement.physical_bytes
            and _optional_record_int(current.fields["inodes"]) == measurement.inodes
            and bool(current.fields["accounting_complete"])
            == measurement.accounting_complete
            and str(current.fields["allocation_id"] or "")
            == str(measurement.allocation_id or "")
            and _record_datetime(
                current.fields["measured_at"],
                field="StorageUsageCurrent.measured_at",
            )
            == measurement.measured_at
        )

    def _publish_in_transaction(
        self,
        transaction,
        identity: StorageIdentity,
        measurement: UsageMeasurement,
        *,
        idempotency_key: str,
        now: datetime,
    ) -> dict[str, object]:
        """在事务内发布用量：墓碑拦截、代次比较、分配抵扣、作用域增量与账本写入。"""
        tombstone = self._workspace_deleted_ledger(transaction, identity)
        if tombstone is not None:
            generation = int(tombstone.fields["generation"])
            if measurement.generation < generation:
                return {"accepted": False, "stale": True, "generation": generation,
                        "quota_state": "within_limit", "replayed": False}
            raise Conflict("已销毁工作区禁止恢复用量记录")
        user_scope, project_scope = self._scopes(transaction, identity)
        allocation = None
        if measurement.allocation_id:
            allocation = transaction.repository("StorageAllocation").get(
                key=RecordKey(measurement.allocation_id), select=_ALLOCATION_SELECT,
            )
            if (
                allocation is None
                or not _same_identity(allocation.fields, identity)
                or str(allocation.fields["state"]) != "active"
            ):
                raise IDORError("存储分配不存在或不属于当前资源")
        current = self._current_usage(transaction, identity)
        if current is not None:
            current_generation = int(current.fields["generation"])
            if measurement.generation < current_generation:
                return {
                    "accepted": False,
                    "stale": True,
                    "generation": current_generation,
                    "quota_state": user_scope.quota_state,
                    "replayed": False,
                }
            if measurement.generation == current_generation:
                if not self._same_measurement(current, measurement):
                    raise Conflict("同一 generation 已绑定不同的存储事实")
                return {
                    "accepted": True,
                    "stale": False,
                    "generation": current_generation,
                    "quota_state": user_scope.quota_state,
                    "replayed": True,
                }

        if measurement.physical_scope not in {"project", "provider_global"}:
            raise ValidationError("physical_scope 无效")
        if measurement.physical_scope == "project":
            if measurement.physical_bytes is None or measurement.inodes is None:
                raise ValidationError("项目物理用量必须包含 physical_bytes 和 inodes")
            new_physical = measurement.physical_bytes
            measured_inodes = measurement.inodes
        else:
            if measurement.physical_bytes is not None or measurement.inodes is not None:
                raise ValidationError("provider_global 物理用量必须由全局容量事实发布")
            new_physical = 0
            measured_inodes = 0
        allocated_logical = int(allocation.fields["logical_bytes"]) if allocation else 0
        allocated_inodes = int(allocation.fields["inodes"]) if allocation else 0
        released_bytes = released_inodes = 0
        if allocation and identity.metered_volume and measurement.accounting_complete and (allocated_logical or allocated_inodes):
            transaction.repository("StorageAllocation").update(
                allocation.key, UpdateRecord({"logical_bytes": 0, "inodes": 0}),
                expected_version=allocation.version, select=_ALLOCATION_SELECT,
            )
            released_bytes, released_inodes = allocated_logical, allocated_inodes
            allocated_logical = allocated_inodes = 0
        charged_logical = max(0, measurement.logical_bytes - allocated_logical)
        charged_inodes = max(0, measured_inodes - allocated_inodes)
        old_charged_logical = int(current.fields["charged_logical_bytes"]) if current else 0
        old_charged_inodes = int(current.fields["charged_inodes"]) if current else 0
        old_physical = (
            int(current.fields["physical_bytes"])
            if current is not None
            and str(current.fields["physical_scope"]) == "project"
            and current.fields["physical_bytes"] is not None
            else 0
        )
        old_incomplete = 0 if current is None or bool(current.fields["accounting_complete"]) else 1
        new_incomplete = 0 if measurement.accounting_complete else 1
        deltas = {
            "allocated_logical_bytes": -released_bytes,
            "allocated_inodes": -released_inodes,
            "unallocated_logical_bytes": charged_logical - old_charged_logical,
            "unallocated_inodes": charged_inodes - old_charged_inodes,
            "physical_bytes": new_physical - old_physical,
            "incomplete_usage_count": new_incomplete - old_incomplete,
        }
        updated_user = self._update_scope(
            transaction, user_scope, self._scope_values(user_scope, **deltas),
        )
        self._update_scope(
            transaction, project_scope, self._scope_values(project_scope, **deltas),
        )
        values = {
            "usage_key": _usage_key(identity),
            "owner_plugin_id": identity.owner_plugin_id,
            "project_id": identity.project_id,
            "user_id": identity.user_id,
            "workspace_id": identity.workspace_id,
            "resource_kind": identity.resource_kind,
            "allocation_id": measurement.allocation_id,
            "generation": measurement.generation,
            "logical_bytes": measurement.logical_bytes,
            "physical_scope": measurement.physical_scope,
            "physical_bytes": measurement.physical_bytes,
            "inodes": measurement.inodes,
            "charged_logical_bytes": charged_logical,
            "charged_inodes": charged_inodes,
            "accounting_complete": measurement.accounting_complete,
            "measured_at": measurement.measured_at,
        }
        usages = transaction.repository("StorageUsageCurrent")
        if current is None:
            usage = usages.create(
                CreateRecord(values), idempotency_key=idempotency_key, select=_USAGE_SELECT,
            )
        else:
            usage = usages.update(
                current.key,
                UpdateRecord({key: value for key, value in values.items() if key != "usage_key"}),
                expected_version=current.version,
                select=_USAGE_SELECT,
            )
        self._write_ledgers(
            transaction,
            identity=identity,
            operation_key=idempotency_key,
            event_type="usage_published",
            occurred_at=now,
            allocation_id=measurement.allocation_id,
            usage_id=str(usage.key.id),
            generation=measurement.generation,
            logical_bytes=measurement.logical_bytes,
            physical_scope=measurement.physical_scope,
            physical_bytes=measurement.physical_bytes,
            inodes=measurement.inodes,
            accounting_complete=measurement.accounting_complete,
            physical_bytes_delta=int(deltas["physical_bytes"]),
            **{key: value for key, value in deltas.items() if key != "physical_bytes"},
        )
        return {
            "accepted": True,
            "stale": False,
            "generation": measurement.generation,
            "quota_state": updated_user.quota_state,
            "replayed": False,
        }

    def migrate_workspace_allocations(self, payload: object) -> dict[str, int]:
        """迁移遗留工作区分配到计量核算（分页处理，返回迁移数）。"""
        if type(payload) is not dict or payload:
            raise ValidationError("工作区存储核算任务不接受参数")
        page = self.__data.repository("StorageAllocation").list(DataQuery(
            filters=(
                DataFilter("owner_plugin_id", "eq", "training-workspace"),
                DataFilter("resource_kind", "eq", "workspace_volume"),
                DataFilter("state", "eq", "active"),
                DataFilter("logical_bytes", "gt", 0),
            ),
            ordering=(DataSort("id"),), page_size=25, select=_ALLOCATION_SELECT,
        ))
        migrated = 0
        first_conflict = None
        for row in page.records:
            try:
                migrated += self._retry(lambda key=row.key: self._meter_legacy_volume(key))
            except Conflict as error:
                if first_conflict is None:
                    first_conflict = error
        if first_conflict is not None:
            raise first_conflict
        return {"migrated": migrated}

    def _meter_legacy_volume(self, key: RecordKey) -> int:
        """将单个遗留工作区卷转为计量核算：清零分配额度并按完整测量重算用量。"""
        with self.__data.transaction() as transaction:
            allocations = transaction.repository("StorageAllocation")
            row = allocations.get(key=key, select=_ALLOCATION_SELECT)
            if row is None or row.fields["state"] != "active" or not row.fields["logical_bytes"]:
                return 0
            fields = row.fields
            identity = StorageIdentity(
                owner_plugin_id=fields["owner_plugin_id"], project_id=fields["project_id"],
                user_id=fields["user_id"], workspace_id=fields["workspace_id"],
                resource_kind=fields["resource_kind"],
            )
            if not identity.metered_volume:
                raise Conflict("工作区存储分配归属不匹配")
            usage = self._current_usage(transaction, identity)
            # An absent/incomplete report is not evidence that a retained legacy
            # volume is empty. Keep its old accounting until a complete measurement
            # arrives (or its verified deletion releases the volume).
            if usage is None or usage.fields["accounting_complete"] is not True:
                return 0
            logical = inodes = 0
            deltas = {
                "allocated_logical_bytes": -int(fields["logical_bytes"]),
                "allocated_inodes": -int(fields["inodes"]),
            }
            if usage is not None:
                if not _same_identity(usage.fields, identity) or str(usage.fields["allocation_id"]) != str(key.id):
                    raise Conflict("工作区用量与分配不匹配")
                logical = int(usage.fields["logical_bytes"])
                inodes = int(usage.fields["inodes"] or 0)
                deltas.update(
                    unallocated_logical_bytes=logical - int(usage.fields["charged_logical_bytes"]),
                    unallocated_inodes=inodes - int(usage.fields["charged_inodes"]),
                )
                transaction.repository("StorageUsageCurrent").update(
                    usage.key, UpdateRecord({"charged_logical_bytes": logical, "charged_inodes": inodes}),
                    expected_version=usage.version, select=_USAGE_SELECT,
                )
            for kind, value in (("user", identity.user_id), ("project", identity.project_id)):
                scope = self._find_scope(transaction, self._scope_key(kind, value))
                if scope is None:
                    raise Conflict("工作区存储额度不存在")
                self._update_scope(transaction, scope, self._scope_values(scope, **deltas))
            allocations.update(key, UpdateRecord({"logical_bytes": 0, "inodes": 0}),
                               expected_version=row.version, select=_ALLOCATION_SELECT)
            self._write_ledgers(
                transaction, identity=identity, operation_key=f"meter-workspace:{key.id}",
                event_type="metered", occurred_at=self.__now(), allocation_id=str(key.id),
                reservation_id=str(fields["reservation_id"]), logical_bytes=logical,
                inodes=inodes, **deltas,
            )
            return 1

    def _summary_snapshot(self, transaction, identity: StorageIdentity) -> tuple:
        """读取摘要快照：项目、用户/项目资源池、双作用域与当前用量。"""
        project = self._project_snapshot(transaction, identity)
        budget_source = project[1]
        if identity.owner_plugin_id not in _INTERNAL_STORAGE_OWNERS and identity.user_id != budget_source:
            raise IDORError("外部项目核算必须绑定项目预算来源用户")
        user_pool = self._pool_snapshot(transaction, identity.user_id)
        project_pool = user_pool if budget_source == identity.user_id else self._pool_snapshot(transaction, budget_source)
        user_scope = self._find_scope(transaction, self._scope_key("user", identity.user_id))
        project_scope = self._find_scope(transaction, self._scope_key("project", identity.project_id))
        usage = _one(transaction.repository("StorageUsageCurrent"), DataQuery(
            filters=(DataFilter("usage_key", "eq", _usage_key(identity)),),
            page_size=1,
            select=_USAGE_SELECT,
        ), label="StorageUsageCurrent")
        return project, user_pool, project_pool, user_scope, project_scope, usage

    def summary(self, identity: StorageIdentity) -> dict[str, object]:
        """查询存储配额摘要：作用域、当前用量与新鲜度（带并发冲突重试）。"""
        def read():
            """单次一致性读取：同事务双读比对检测并发变更。"""
            with self.__data.transaction() as transaction:
                snapshot = self._summary_snapshot(transaction, identity)
                # READ COMMITTED can change between statements. Comparing a second
                # complete versioned read detects concurrent pool/ledger changes.
                if snapshot != self._summary_snapshot(transaction, identity):
                    raise PluginConflictError("存储额度摘要发生并发冲突")
                _, user_pool, project_pool, user_scope, project_scope, usage = snapshot
                return {
                    "consistency": "transactional",
                    "freshness": self._freshness(self._usage_summary(usage), now=self.__now()),
                    "user_scope": self._scope_summary(self._scope_with_limit(user_scope, limit=user_pool[0]) if user_scope is not None else None),
                    "project_scope": self._scope_summary(self._scope_with_limit(project_scope, limit=project_pool[0]) if project_scope is not None else None),
                    "current_usage": self._usage_summary(usage),
                }
        return self._retry(read)

    def _find_scope(self, transaction, scope_key: str) -> _Scope | None:
        """按作用域键查询配额作用域快照（不存在返回 None）。"""
        value = _one(transaction.repository("StorageQuotaScope"), DataQuery(
            filters=(DataFilter("scope_key", "eq", scope_key),),
            page_size=1,
            select=_SCOPE_SELECT,
        ), label="StorageQuotaScope")
        return _Scope.from_dto(value) if value is not None else None

    @staticmethod
    def _scope_summary(scope: _Scope | None) -> dict[str, object] | None:
        """构造作用域摘要字典（已用/计费/剩余字节与 inode、配额状态）。"""
        if scope is None:
            return None
        used = scope.allocated_logical_bytes + scope.unallocated_logical_bytes
        billable = used + scope.reserved_logical_bytes
        return {
            "scope_key": scope.scope_key,
            "logical_bytes_limit": scope.logical_bytes_limit,
            "reserved_logical_bytes": scope.reserved_logical_bytes,
            "allocated_logical_bytes": scope.allocated_logical_bytes,
            "unallocated_logical_bytes": scope.unallocated_logical_bytes,
            "used_logical_bytes": used,
            "billable_logical_bytes": billable,
            "remaining_logical_bytes": max(0, scope.logical_bytes_limit - billable),
            "reserved_inodes": scope.reserved_inodes,
            "allocated_inodes": scope.allocated_inodes,
            "unallocated_inodes": scope.unallocated_inodes,
            "used_inodes": scope.allocated_inodes + scope.unallocated_inodes,
            "physical_bytes": scope.physical_bytes,
            "quota_state": scope.quota_state,
            "accounting_complete": scope.incomplete_usage_count == 0,
            "version": scope.version,
        }

    @staticmethod
    def _usage_summary(usage: RecordDTO | None) -> dict[str, object] | None:
        """构造当前用量摘要字典（无记录返回 None）。"""
        if usage is None:
            return None
        return {
            "workspace_id": str(usage.fields["workspace_id"]),
            "resource_kind": str(usage.fields["resource_kind"]),
            "allocation_id": str(usage.fields["allocation_id"]) if usage.fields["allocation_id"] else None,
            "generation": int(usage.fields["generation"]),
            "logical_bytes": int(usage.fields["logical_bytes"]),
            "physical_scope": str(usage.fields["physical_scope"]),
            "physical_bytes": _optional_record_int(usage.fields["physical_bytes"]),
            "inodes": _optional_record_int(usage.fields["inodes"]),
            "accounting_complete": bool(usage.fields["accounting_complete"]),
            "measured_at": _record_datetime(
                usage.fields["measured_at"],
                field="StorageUsageCurrent.measured_at",
            ),
        }

    @staticmethod
    def _freshness(current: dict[str, object] | None, *, now: datetime) -> dict[str, object]:
        """计算用量新鲜度状态（unknown/incomplete/stale/fresh）与年龄秒数。"""
        if current is None:
            return {
                "state": "unknown",
                "measured_at": None,
                "age_seconds": None,
                "max_age_seconds": FRESHNESS_MAX_AGE_SECONDS,
            }
        measured_at = current["measured_at"]
        if not isinstance(measured_at, datetime):
            raise Conflict("存储用量时间字段无效")
        age = max(0, int((now - measured_at).total_seconds()))
        if not bool(current["accounting_complete"]):
            state = "incomplete"
        elif age > FRESHNESS_MAX_AGE_SECONDS:
            state = "stale"
        else:
            state = "fresh"
        return {
            "state": state,
            "measured_at": measured_at,
            "age_seconds": age,
            "max_age_seconds": FRESHNESS_MAX_AGE_SECONDS,
        }


__all__ = (
    "FRESHNESS_MAX_AGE_SECONDS",
    "RESOURCE_KINDS",
    "StorageAccountingRepository",
    "StorageAmount",
    "StorageIdentity",
    "UsageMeasurement",
)
