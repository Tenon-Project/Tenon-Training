"""Workspace capability 的声明式仓储。

该模块是 API-v2 切换前的迁移目标：它只通过 ``DataClient`` 访问经过
manifest 声明的 Workspace 与 WorkspaceCapabilityGrant，绝不返回 ORM 对象，
也不在数据事务内执行 Secret 等外部副作用。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from urllib.parse import unquote, urlsplit
from uuid import UUID

from src.plugin_sdk.data import (
    CreateRecord,
    DataClient,
    DataFilter,
    DataQuery,
    DataSort,
    PageDTO,
    RecordDTO,
    RecordKey,
    UpdateRecord,
)
from src.plugin_sdk.time import parse_datetime_value

from ..state import WORKSPACE_STATES
from ..capability_contracts import CapabilitySecretIntent


# 单项查询的页大小上限、活动授权条数上限、作用域数量上限与作用域允许集合。
_MAX_PAGE_SIZE = 2
_MAX_ACTIVE_GRANTS = 100
_MAX_SCOPE_COUNT = 8
_ALLOWED_SCOPES = frozenset({
    "git:read",
    "git:write",
    "workspace:activity",
    "training:submit",
    "inference:use",
})


def _uuid(value: object, *, field: str) -> str:
    """把入参规范化为小写规范 UUID 字符串。

    Args:
        value: 待校验的原始值。
        field: 用于错误信息的字段名。

    Returns:
        规范化后的 UUID 字符串。

    Raises:
        ValueError: 不是字符串、无法解析或大小写不规范时抛出。
    """
    if type(value) is not str:
        raise ValueError(f"{field} 无效")
    try:
        normalized = str(UUID(value))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError(f"{field} 无效") from exc
    if normalized != value:
        raise ValueError(f"{field} 无效")
    return normalized


def _positive_int(value: object, *, field: str) -> int:
    """校验入参为正整数。

    Args:
        value: 待校验的原始值。
        field: 用于错误信息的字段名。

    Returns:
        原值本身。

    Raises:
        ValueError: 不是整数或小于一时抛出。
    """
    if type(value) is not int or value < 1:
        raise ValueError(f"{field} 无效")
    return value


def _nonnegative_int(value: object, *, field: str) -> int:
    """校验入参为非负整数。

    Args:
        value: 待校验的原始值。
        field: 用于错误信息的字段名。

    Returns:
        原值本身。

    Raises:
        ValueError: 不是整数或小于一时抛出。
    """
    if type(value) is not int or value < 0:
        raise ValueError(f"{field} 无效")
    return value


def _token_hash(value: object) -> str:
    """校验令牌摘要为 64 位小写十六进制字符串。

    Args:
        value: 待校验的摘要值。

    Returns:
        原摘要字符串。

    Raises:
        ValueError: 长度或字符集不符合 SHA-256 十六进制形式时抛出。
    """
    if (
        type(value) is not str
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ValueError("token_hash 无效")
    return value


def _state(value: object) -> str:
    """校验工作区状态落在声明的状态枚举内。

    Args:
        value: 待校验的状态字符串。

    Returns:
        原状态字符串。

    Raises:
        ValueError: 状态不在枚举内时抛出。
    """
    if type(value) is not str or value not in WORKSPACE_STATES:
        raise ValueError("workspace state 无效")
    return value


def _scopes(value: object) -> tuple[str, ...]:
    """校验作用域列表非空、不重复、有序且全部在允许集合内。

    Args:
        value: 待校验的作用域列表。

    Returns:
        作用域元组。

    Raises:
        ValueError: 数量越界、存在重复或顺序非字典序时抛出。
    """
    if type(value) is not list or not 1 <= len(value) <= _MAX_SCOPE_COUNT:
        raise ValueError("capability scopes 无效")
    scopes = tuple(value)
    if (
        any(type(scope) is not str or scope not in _ALLOWED_SCOPES for scope in scopes)
        or tuple(sorted(set(scopes))) != scopes
    ):
        raise ValueError("capability scopes 无效")
    return scopes


def _input_scopes(value: object) -> tuple[str, ...]:
    """校验调用方传入的作用域为精确 tuple 后再做集合校验。

    Args:
        value: 待校验的作用域输入。

    Returns:
        作用域元组。

    Raises:
        TypeError: 输入不是精确 tuple 时抛出。
        ValueError: 集合校验不通过时抛出。
    """
    if type(value) is not tuple:
        raise TypeError("capability scopes 必须是精确 tuple")
    return _scopes(list(value))


def _aware_datetime(value: object, *, field: str) -> datetime:
    """把入参解析为带时区的 datetime，字符串必须与其自身回写形式一致。

    Args:
        value: datetime 实例或规范化时间字符串。
        field: 用于错误信息的字段名。

    Returns:
        带时区的 datetime。

    Raises:
        ValueError: 类型不符、字符串无法解析或不含时区偏移时抛出。
    """
    if type(value) is datetime:
        parsed = value
    elif type(value) is str and value == value.strip():
        parsed = parse_datetime_value(value)
        if parsed is None or parsed.isoformat() != value:
            raise ValueError(f"{field} 无效")
    else:
        raise ValueError(f"{field} 无效")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field} 无效")
    return parsed


def _bounded_text(value: object, *, field: str, maximum: int) -> str:
    """校验文本非空、首尾无空白、长度受限且不含控制字符。

    Args:
        value: 待校验的文本。
        field: 用于错误信息的字段名。
        maximum: 允许的最大长度。

    Returns:
        原文本。

    Raises:
        ValueError: 任一条件不满足时抛出。
    """
    if (
        type(value) is not str
        or not value
        or value != value.strip()
        or len(value) > maximum
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ValueError(f"{field} 无效")
    return value


def _nullable_bounded_text(
    value: object,
    *,
    field: str,
    maximum: int,
) -> str | None:
    """校验可为空的受限文本，None 直接放行。

    Args:
        value: 待校验的文本或 None。
        field: 用于错误信息的字段名。
        maximum: 允许的最大长度。

    Returns:
        原文本；入参为 None 时返回 None。

    Raises:
        ValueError: 非 None 且文本校验不通过时抛出。
    """
    if value is None:
        return None
    return _bounded_text(value, field=field, maximum=maximum)


def _secret_ref(value: object) -> str:
    """校验 SecretRef 为固定前缀的两段式 plugin-secret 引用，且与自身回写形式一致。

    Args:
        value: 待校验的引用字符串。

    Returns:
        原引用字符串。

    Raises:
        ValueError: 协议、主机、路径段数或键长度不合法时抛出。
    """
    text = _bounded_text(value, field="secret_ref", maximum=500)
    parsed = urlsplit(text)
    parts = tuple(unquote(part) for part in parsed.path.split("/") if part)
    if (
        parsed.scheme != "plugin-secret"
        or parsed.netloc != "training-workspace"
        or parsed.query
        or parsed.fragment
        or parts[:1] != ("runtime-capability",)
        or len(parts) != 2
        or text != f"plugin-secret://training-workspace/{parts[0]}/{parts[1]}"
    ):
        raise ValueError("secret_ref 无效")
    _bounded_text(parts[1], field="secret_ref key", maximum=160)
    return text


def _single(page: object, *, field: str) -> RecordDTO | None:
    """断言分页响应至多一条记录，并返回该记录。

    Args:
        page: 数据网关返回的分页响应。
        field: 用于错误信息的查询名。

    Returns:
        唯一记录；无匹配时返回 None。

    Raises:
        TypeError: 响应不是 PageDTO 时抛出。
        ValueError: 总数与记录数不自洽或命中多条时抛出。
    """
    if type(page) is not PageDTO:
        raise TypeError(f"{field} 查询响应无效")
    if page.total < len(page.records) or page.total > 1:
        raise ValueError(f"{field} 查询结果不唯一")
    if not page.records:
        return None
    if len(page.records) != 1 or type(page.records[0]) is not RecordDTO:
        raise ValueError(f"{field} 查询响应无效")
    return page.records[0]


def _records(page: object, *, field: str) -> tuple[RecordDTO, ...]:
    """断言分页响应完整且未超活动授权上限，并返回全部记录。

    Args:
        page: 数据网关返回的分页响应。
        field: 用于错误信息的查询名。

    Returns:
        记录元组。

    Raises:
        TypeError: 响应不是 PageDTO 时抛出。
        ValueError: 总数与记录数不自洽、超出上限或含非 RecordDTO 项时抛出。
    """
    if type(page) is not PageDTO:
        raise TypeError(f"{field} 查询响应无效")
    if page.total != len(page.records) or page.total > _MAX_ACTIVE_GRANTS:
        raise ValueError(f"{field} 查询响应不完整")
    if any(type(record) is not RecordDTO for record in page.records):
        raise ValueError(f"{field} 查询响应无效")
    return tuple(page.records)


@dataclass(frozen=True)
class WorkspaceOwnedRecord:
    """未被软删除的工作区归属事实，用于能力签发前的身份校验。"""

    workspace_id: str
    project_id: str
    owner_user_id: int
    state: str
    max_runtime_seconds: int

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "WorkspaceOwnedRecord":
        """从记录 DTO 构造归属事实。

        Args:
            record: 数据网关返回的工作区记录。

        Returns:
            归属事实对象。

        Raises:
            TypeError: 记录不是精确 RecordDTO 时抛出。
            ValueError: 工作区已软删除或字段非法时抛出。
        """
        if type(record) is not RecordDTO:
            raise TypeError("workspace record 无效")
        fields = record.fields
        if fields.get("deleted_at") is not None:
            raise ValueError("workspace 已删除")
        return cls(
            workspace_id=_uuid(record.key.id, field="workspace_id"),
            project_id=_uuid(fields.get("project_id"), field="project_id"),
            owner_user_id=_positive_int(fields.get("owner_user_id"), field="owner_user_id"),
            state=_state(fields.get("state")),
            max_runtime_seconds=_positive_int(
                fields.get("max_runtime_seconds"),
                field="max_runtime_seconds",
            ),
        )


@dataclass(frozen=True)
class WorkspaceCapabilityGrantRecord:
    """未撤销的能力授权记录，含令牌摘要、Secret 认领标识与租约绑定字段。"""

    grant_id: str
    workspace_id: str
    project_id: str
    user_id: int
    scopes: tuple[str, ...]
    token_hash: str
    token_hash_prefix: str
    secret_ref: str
    secret_claim_id: str | None
    secret_claim_generation: int
    idempotency_key: str | None
    lease_id: str
    fencing_epoch: int
    expires_at: datetime
    version: int

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "WorkspaceCapabilityGrantRecord":
        """从记录 DTO 构造授权记录，并校验摘要前缀与两处版本号一致。

        Args:
            record: 数据网关返回的授权记录。

        Returns:
            授权记录对象。

        Raises:
            TypeError: 记录不是精确 RecordDTO 时抛出。
            ValueError: 授权已撤销、摘要前缀不匹配、版本不自洽或字段非法时抛出。
        """
        if type(record) is not RecordDTO:
            raise TypeError("capability grant record 无效")
        fields = record.fields
        if fields.get("revoked_at") is not None:
            raise ValueError("capability grant 已撤销")
        token_hash = _token_hash(fields.get("token_hash"))
        token_hash_prefix = _bounded_text(
            fields.get("token_hash_prefix"),
            field="token_hash_prefix",
            maximum=16,
        )
        if token_hash_prefix != token_hash[:16]:
            raise ValueError("token_hash_prefix 无效")
        version = _nonnegative_int(record.version, field="grant version")
        if _nonnegative_int(fields.get("version"), field="grant version") != version:
            raise ValueError("grant version 响应不一致")
        return cls(
            grant_id=_uuid(record.key.id, field="grant_id"),
            workspace_id=_uuid(fields.get("workspace_id"), field="workspace_id"),
            project_id=_uuid(fields.get("project_id"), field="project_id"),
            user_id=_positive_int(fields.get("user_id"), field="user_id"),
            scopes=_scopes(fields.get("scopes_json")),
            token_hash=token_hash,
            token_hash_prefix=token_hash_prefix,
            secret_ref=_secret_ref(fields.get("secret_ref")),
            secret_claim_id=(None if fields.get('secret_claim_id') is None else _uuid(fields['secret_claim_id'], field='secret_claim_id')),
            secret_claim_generation=_nonnegative_int(fields.get('secret_claim_generation', 0), field='secret_claim_generation'),
            idempotency_key=_nullable_bounded_text(
                fields.get("idempotency_key"),
                field="idempotency_key",
                maximum=160,
            ),
            lease_id=_uuid(fields.get("lease_id"), field="lease_id"),
            fencing_epoch=_positive_int(fields.get("fencing_epoch"), field="fencing_epoch"),
            expires_at=_aware_datetime(fields.get("expires_at"), field="expires_at"),
            version=version,
        )


@dataclass(frozen=True)
class CapabilitySecretCleanup:
    """待清理的 Secret 事实：已吊销但 Secret 材料尚未删除的授权项。"""

    grant_id: str
    secret_ref: str
    token_hash: str
    claim_id: str
    claim_generation: int
    expires_at: datetime
    version: int

    @classmethod
    def from_dto(cls, row: RecordDTO) -> 'CapabilitySecretCleanup':
        """从记录 DTO 构造清理事实，要求授权已吊销且 Secret 尚未删除。

        Args:
            row: 数据网关返回的授权记录。

        Returns:
            清理事实对象。

        Raises:
            ValueError: 授权未吊销、Secret 已删除或字段非法时抛出。
        """
        fields = row.fields
        if fields['revoked_at'] is None or fields['secret_deleted_at'] is not None:
            raise ValueError('capability Secret cleanup state differs')
        return cls(
            _uuid(row.key.id, field='grant_id'), _secret_ref(fields['secret_ref']),
            _token_hash(fields['token_hash']), _uuid(fields['secret_claim_id'], field='secret_claim_id'),
            _positive_int(fields['secret_claim_generation'], field='secret_claim_generation'),
            _aware_datetime(fields['expires_at'], field='expires_at'),
            _nonnegative_int(row.version, field='grant version'),
        )


@dataclass(frozen=True)
class CapabilityCleanupBatch:
    """一轮 Secret 清理批次：待清理项与可选的续跑游标。"""

    items: tuple[CapabilitySecretCleanup, ...]
    next_cursor: str | None


@dataclass(frozen=True)
class CapabilityOrphanCleanup:
    """一轮孤儿回收项：失败或取消的启动操作及其尚未提交的 Secret 意图。"""

    operation_id: str
    version: int
    intents: tuple[CapabilitySecretIntent, ...]


@dataclass(frozen=True)
class CapabilityOrphanBatch:
    """一轮孤儿回收批次：待回收项与可选的续跑游标。"""

    items: tuple[CapabilityOrphanCleanup, ...]
    next_cursor: str | None


def _secret_checkpoint(operation: RecordDTO) -> tuple[dict[str, object], dict[str, CapabilitySecretIntent], tuple[str, ...]]:
    """读取启动操作结果中的 Secret 意图检查点，并校验其归属与提交顺序。

    Args:
        operation: 启动操作的记录 DTO。

    Returns:
        三元组：结果字典、按受众索引的意图字典、已提交受众元组。

    Raises:
        ValueError: 检查点结构、提交列表或意图归属不合法时抛出。
    """
    result = operation.fields['result_json']
    if type(result) is not dict:
        raise ValueError('capability operation checkpoint is invalid')
    payloads = result.get('capability_intents', {})
    committed = result.get('capability_committed', [])
    if type(payloads) is not dict or set(payloads) - {'runtime', 'inference'} or type(committed) is not list:
        raise ValueError('capability operation checkpoint is invalid')
    if any(type(value) is not str or value not in payloads for value in committed) or committed != sorted(set(committed)):
        raise ValueError('capability committed checkpoint is invalid')
    intents = {audience: CapabilitySecretIntent.from_payload(payload) for audience, payload in payloads.items()}
    if any(intent.audience != audience or intent.operation_id != operation.key.id or intent.workspace_id != operation.fields['workspace_id'] for audience, intent in intents.items()):
        raise ValueError('capability operation checkpoint scope differs')
    return dict(result), intents, tuple(committed)


def _validate_revoked_update(
    original: WorkspaceCapabilityGrantRecord,
    updated: object,
    *,
    revoked_at: datetime,
    reason: str,
) -> None:
    """校验撤销更新只改动了 revoked_at 与 revoke_reason，其余字段完全一致。

    Args:
        original: 更新前的授权记录。
        updated: 数据网关返回的更新结果。
        revoked_at: 期望的撤销时刻。
        reason: 期望的撤销原因。

    Raises:
        TypeError: 更新结果不是 RecordDTO 时抛出。
        ValueError: 版本未恰好加一、身份字段漂移或响应为新建时抛出。
    """
    if type(updated) is not RecordDTO:
        raise TypeError("capability revoke 响应无效")
    fields = updated.fields
    version = _nonnegative_int(updated.version, field="grant version")
    if (
        _uuid(updated.key.id, field="grant_id") != original.grant_id
        or version != original.version + 1
        or _nonnegative_int(fields.get("version"), field="grant version") != version
        or _uuid(fields.get("workspace_id"), field="workspace_id") != original.workspace_id
        or _uuid(fields.get("project_id"), field="project_id") != original.project_id
        or _positive_int(fields.get("user_id"), field="user_id") != original.user_id
        or _scopes(fields.get("scopes_json")) != original.scopes
        or _token_hash(fields.get("token_hash")) != original.token_hash
        or _bounded_text(
            fields.get("token_hash_prefix"),
            field="token_hash_prefix",
            maximum=16,
        ) != original.token_hash_prefix
        or _secret_ref(fields.get("secret_ref")) != original.secret_ref
        or fields.get('secret_claim_id') != original.secret_claim_id
        or fields.get('secret_claim_generation', 0) != original.secret_claim_generation
        or _nullable_bounded_text(
            fields.get("idempotency_key"),
            field="idempotency_key",
            maximum=160,
        ) != original.idempotency_key
        or _uuid(fields.get("lease_id"), field="lease_id") != original.lease_id
        or _positive_int(
            fields.get("fencing_epoch"),
            field="fencing_epoch",
        ) != original.fencing_epoch
        or _aware_datetime(fields.get("expires_at"), field="expires_at") != original.expires_at
        or _aware_datetime(fields.get("revoked_at"), field="revoked_at") != revoked_at
        or fields.get("revoke_reason") != reason
        or updated.created is not False
        or bool(updated.relations)
    ):
        raise ValueError("capability revoke 响应不一致")


class WorkspaceCapabilityRepository:
    """固定用户/项目/撤销过滤与 CAS 写入的 capability 入口。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """绑定数据网关客户端。

        Args:
            data: 插件 SDK 数据网关客户端。

        Raises:
            TypeError: 客户端不是精确 DataClient 类型时抛出。
        """
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def get_owned_active_workspace(
        self,
        *,
        project_id: object,
        workspace_id: object,
        owner_user_id: object,
    ) -> WorkspaceOwnedRecord | None:
        """按项目、工作区与归属用户三重过滤取出未删除的工作区。

        Args:
            project_id: 项目标识。
            workspace_id: 工作区标识。
            owner_user_id: 归属用户标识。

        Returns:
            归属事实对象；无匹配时返回 None。

        Raises:
            ValueError: 标识格式或字段非法时抛出。
        """
        normalized_project_id = _uuid(project_id, field="project_id")
        normalized_workspace_id = _uuid(workspace_id, field="workspace_id")
        normalized_owner_user_id = _positive_int(
            owner_user_id,
            field="owner_user_id",
        )
        record = _single(
            self.__data.repository("Workspace").list(DataQuery(
                filters=(
                    DataFilter("id", "eq", normalized_workspace_id),
                    DataFilter("project_id", "eq", normalized_project_id),
                    DataFilter("owner_user_id", "eq", normalized_owner_user_id),
                    DataFilter("deleted_at", "is_null", True),
                ),
                ordering=(DataSort("id", "asc"),),
                page_size=1,
            )),
            field="workspace",
        )
        return WorkspaceOwnedRecord.from_dto(record) if record is not None else None

    def get_active_grant_by_token_hash(
        self,
        token_hash: object,
    ) -> WorkspaceCapabilityGrantRecord | None:
        """按令牌摘要取出未撤销的授权记录。

        Args:
            token_hash: 令牌原文的 SHA-256 十六进制摘要。

        Returns:
            授权记录对象；无匹配时返回 None。

        Raises:
            ValueError: 摘要格式非法或命中多条时抛出。
        """
        normalized_token_hash = _token_hash(token_hash)
        record = _single(
            self.__data.repository("WorkspaceCapabilityGrant").list(DataQuery(
                filters=(
                    DataFilter("token_hash", "eq", normalized_token_hash),
                    DataFilter("revoked_at", "is_null", True),
                ),
                ordering=(DataSort("id", "asc"),),
                page_size=1,
            )),
            field="capability grant",
        )
        return WorkspaceCapabilityGrantRecord.from_dto(record) if record is not None else None

    def git_runtime_is_active(self, grant: WorkspaceCapabilityGrantRecord) -> bool:
        """停止请求已记录时即拒绝新的 Git 操作，无需等待运行时回收。

        Args:
            grant: 待判定的能力授权记录。

        Returns:
            工作区仍处于期望运行且状态为 running 或 idle 时返回 True。

        Raises:
            TypeError: 授权记录类型不精确时抛出。
            ValueError: 工作区查询响应不唯一时抛出。
        """
        if type(grant) is not WorkspaceCapabilityGrantRecord:
            raise TypeError("workspace Git grant is invalid")
        record = _single(
            self.__data.repository("Workspace").list(DataQuery(
                filters=(
                    DataFilter("id", "eq", grant.workspace_id),
                    DataFilter("project_id", "eq", grant.project_id),
                    DataFilter("owner_user_id", "eq", grant.user_id),
                    DataFilter("state", "in", ["running", "idle"]),
                    DataFilter("desired_state", "eq", "running"),
                    DataFilter("deleted_at", "is_null", True),
                ),
                ordering=(DataSort("id", "asc"),),
                page_size=1,
                select=("id",),
            )),
            field="workspace Git active state",
        )
        return record is not None

    def get_active_grant_for_lease(
        self,
        *,
        workspace_id: object,
        lease_id: object,
        fencing_epoch: object,
        secret_ref: object | None = None,
    ) -> WorkspaceCapabilityGrantRecord | None:
        """按工作区、租约与围栏代次取出未撤销的授权，可选再限定 SecretRef。

        Args:
            workspace_id: 工作区标识。
            lease_id: 租约标识。
            fencing_epoch: 围栏代次。
            secret_ref: 限定 SecretRef，可选。

        Returns:
            授权记录对象；无匹配时返回 None。

        Raises:
            ValueError: 标识格式非法或命中多条时抛出。
        """
        normalized_workspace_id = _uuid(workspace_id, field="workspace_id")
        normalized_lease_id = _uuid(lease_id, field="lease_id")
        normalized_epoch = _positive_int(fencing_epoch, field="fencing_epoch")
        normalized_secret_ref = (
            _secret_ref(secret_ref) if secret_ref is not None else None
        )
        filters = [
            DataFilter("workspace_id", "eq", normalized_workspace_id),
            DataFilter("lease_id", "eq", normalized_lease_id),
            DataFilter("fencing_epoch", "eq", normalized_epoch),
            DataFilter("revoked_at", "is_null", True),
        ]
        if normalized_secret_ref is not None:
            filters.append(DataFilter("secret_ref", "eq", normalized_secret_ref))
        record = _single(
            self.__data.repository("WorkspaceCapabilityGrant").list(DataQuery(
                filters=tuple(filters),
                ordering=(DataSort("id", "asc"),),
                page_size=_MAX_PAGE_SIZE,
            )),
            field="capability lease",
        )
        return WorkspaceCapabilityGrantRecord.from_dto(record) if record is not None else None

    def _lock_start(self, transaction, *, normalized_workspace_id: str, normalized_project_id: str, normalized_user_id: int, normalized_operation_id: str, normalized_lease_id: str) -> RecordDTO:
        """在事务内锁定启动前置条件：操作、工作区、运行时绑定与代码访问策略。

        代码访问策略以「原值回写」的方式触发一次乐观锁写入，
        从而把并发的成员权限变更挤到本次签发之前。

        Args:
            transaction: 当前数据事务。
            normalized_workspace_id: 规范化后的工作区标识。
            normalized_project_id: 规范化后的项目标识。
            normalized_user_id: 规范化后的归属用户标识。
            normalized_operation_id: 规范化后的启动操作标识。
            normalized_lease_id: 规范化后的租约标识。

        Returns:
            推进后的启动操作记录。

        Raises:
            ValueError: 启动操作、工作区状态、运行时绑定或代码访问策略不再满足前提时抛出。
        """
        operations = transaction.repository('WorkspaceOperation')
        operation = operations.get(key=RecordKey(normalized_operation_id), select=('workspace_id', 'kind', 'state', 'result_json'))
        if operation is None or any(operation.fields[key] != value for key, value in {'workspace_id': normalized_workspace_id, 'kind': 'start', 'state': 'running'}.items()):
            raise ValueError('capability start operation is no longer current')
        workspace = _single(transaction.repository('Workspace').list(DataQuery(filters=(
            DataFilter('id', 'eq', normalized_workspace_id),
            DataFilter('project_id', 'eq', normalized_project_id),
            DataFilter('owner_user_id', 'eq', normalized_user_id),
            DataFilter('deleted_at', 'is_null', True),
        ), select=('state', 'desired_state'), page_size=1)), field='capability workspace')
        if workspace is None or workspace.fields != {'state': 'starting', 'desired_state': 'running'}:
            raise ValueError('capability workspace is no longer starting')
        binding = _single(transaction.repository('WorkspaceRuntimeBinding').list(DataQuery(
            filters=(DataFilter('workspace_id', 'eq', normalized_workspace_id),),
            select=('lease_id', 'runtime_operation_id', 'runtime_state'), page_size=1,
        )), field='capability runtime binding')
        if binding is None or binding.fields['lease_id'] != normalized_lease_id or binding.fields['runtime_operation_id'] != normalized_operation_id or binding.fields['runtime_state'] not in {'acquiring', 'active'}:
            raise ValueError('capability runtime binding changed')
        policies = transaction.repository('WorkspaceCodeAccessPolicy')
        policy = _single(policies.list(DataQuery(filters=(DataFilter('workspace_id', 'eq', normalized_workspace_id),),
            select=('project_id', 'owner_user_id', 'source_version', 'applied_version', 'role'), page_size=1)), field='capability code policy')
        if (
            policy is None or policy.fields['project_id'] != normalized_project_id or policy.fields['owner_user_id'] != normalized_user_id
            or policy.fields['role'] not in {'write', 'admin'}
            or _positive_int(policy.fields['source_version'], field='code policy version') != policy.fields['applied_version']
        ):
            raise ValueError('capability code policy is not ready')
        policies.update(policy.key, UpdateRecord({'role': policy.fields['role']}), expected_version=policy.version)
        return operations.update(operation.key, UpdateRecord({'state': 'running'}), expected_version=operation.version)

    def reserve_secret_intent(self, intent: CapabilitySecretIntent) -> CapabilitySecretIntent:
        """在启动操作检查点中预留某受众的 Secret 意图，重复预留返回原意图。

        Args:
            intent: 待预留的 Secret 意图。

        Returns:
            生效的意图对象；已有同受众意图时返回原意图。

        Raises:
            TypeError: 意图类型不精确时抛出。
            ValueError: 启动前提不满足，或已有意图的元数据与到期时间不一致时抛出。
        """
        if type(intent) is not CapabilitySecretIntent:
            raise TypeError('capability Secret intent is invalid')
        with self.__data.transaction() as transaction:
            operation = self._lock_start(transaction, normalized_workspace_id=intent.workspace_id,
                normalized_project_id=intent.project_id, normalized_user_id=intent.user_id,
                normalized_operation_id=intent.operation_id, normalized_lease_id=intent.lease_id)
            result, intents, committed = _secret_checkpoint(operation)
            existing = intents.get(intent.audience)
            if existing is not None:
                if existing.metadata != intent.metadata or not intent.now < existing.expires_at <= intent.expires_at:
                    raise ValueError('capability Secret intent differs from original start')
                return existing
            intents[intent.audience] = intent
            result['capability_intents'] = {audience: item.payload() for audience, item in intents.items()}
            transaction.repository('WorkspaceOperation').update(operation.key, UpdateRecord({
                'result_json': result, 'capability_cleanup_state': 'pending',
            }), expected_version=operation.version)
            return intent

    def _commit_secret_intent(self, transaction, operation: RecordDTO, *, audience: str, project_id: str,
        user_id: int, lease_id: str, fencing_epoch: int, secret_ref: str, scopes: tuple[str, ...], expires_at: datetime) -> None:
        """把某受众的 Secret 意图标记为已提交，全部受众提交后把清理状态置为 complete。

        Args:
            transaction: 当前数据事务。
            operation: 启动操作的记录 DTO。
            audience: 受众标识。
            project_id: 项目标识，必须与预留意图一致。
            user_id: 归属用户标识，必须与预留意图一致。
            lease_id: 租约标识，必须与预留意图一致。
            fencing_epoch: 围栏代次，必须与预留意图一致。
            secret_ref: SecretRef，必须与预留意图一致。
            scopes: 作用域元组，必须与预留意图一致。
            expires_at: 到期时刻，必须与预留意图一致。

        Raises:
            ValueError: 意图缺失或任一绑定字段与预留意图不一致时抛出。
        """
        result, intents, committed = _secret_checkpoint(operation)
        intent = intents.get(audience)
        if intent is None or (intent.project_id, intent.user_id, intent.lease_id, intent.fencing_epoch, intent.secret_ref, intent.scopes, intent.expires_at) != (project_id, user_id, lease_id, fencing_epoch, secret_ref, scopes, expires_at):
            raise ValueError('capability grant differs from reserved Secret intent')
        completed = sorted({*committed, audience})
        result['capability_committed'] = completed
        transaction.repository('WorkspaceOperation').update(operation.key, UpdateRecord({
            'result_json': result,
            'capability_cleanup_state': 'complete' if set(completed) == set(intents) else 'pending',
        }), expected_version=operation.version)

    def pending_orphan_cleanup(self, *, after_id: str | None = None) -> CapabilityOrphanBatch:
        """挑选待孤儿回收的启动操作，并把清理状态推进为 watch 以防并发重复处理。

        Args:
            after_id: 续跑游标，仅在给定后按标识大于该值过滤。

        Returns:
            孤儿回收批次；仍有剩余记录时带续跑游标。

        Raises:
            ValueError: 分页响应不自洽，或检查点已无待回收意图时抛出。
        """
        filters = [DataFilter('kind', 'eq', 'start'), DataFilter('state', 'in', ('failed', 'cancelled')),
            DataFilter('capability_cleanup_state', 'in', ('pending', 'watch'))]
        if after_id is not None:
            filters.append(DataFilter('id', 'gt', _uuid(after_id, field='after_id')))
        pending: list[CapabilityOrphanCleanup] = []
        with self.__data.transaction() as transaction:
            repository = transaction.repository('WorkspaceOperation')
            page = repository.list(DataQuery(filters=tuple(filters), ordering=(DataSort('id'),), page_size=100))
            if type(page) is not PageDTO or len(page.records) != min(page.total, 100):
                raise ValueError('orphan capability cleanup query is invalid')
            for row in page.records:
                _, intents, committed = _secret_checkpoint(row)
                remaining = tuple(intent for audience, intent in intents.items() if audience not in committed)
                if not remaining:
                    raise ValueError('orphan capability cleanup checkpoint is empty')
                changed = repository.update(row.key, UpdateRecord({'capability_cleanup_state': 'watch'}), expected_version=row.version)
                pending.append(CapabilityOrphanCleanup(row.key.id, changed.version, remaining))
        return CapabilityOrphanBatch(tuple(pending), page.records[-1].key.id if page.total > len(page.records) else None)

    def complete_orphan_cleanup(self, item: CapabilityOrphanCleanup, *, now: datetime) -> bool:
        """在意图全部过期后把孤儿回收状态置为 complete。

        Args:
            item: 待落地的孤儿回收项。
            now: 当前时刻；仍有意图未到期时不动状态。

        Returns:
            已置为 complete 返回 True；因未到期而跳过时返回 False。

        Raises:
            TypeError: 回收项类型不精确时抛出。
            ValueError: 操作已变化或检查点版本不匹配时抛出。
        """
        if type(item) is not CapabilityOrphanCleanup:
            raise TypeError('orphan capability checkpoint is invalid')
        now = _aware_datetime(now, field='now')
        if any(intent.expires_at > now for intent in item.intents):
            return False
        with self.__data.transaction() as transaction:
            repository = transaction.repository('WorkspaceOperation')
            row = repository.get(key=RecordKey(item.operation_id))
            if row is None or row.fields['kind'] != 'start' or row.fields['state'] not in {'failed', 'cancelled'}:
                raise ValueError('orphan cleanup operation changed')
            _, intents, committed = _secret_checkpoint(row)
            remaining = tuple(intent for audience, intent in intents.items() if audience not in committed)
            if remaining != item.intents or row.version != item.version:
                raise ValueError('orphan cleanup checkpoint changed')
            repository.update(row.key, UpdateRecord({'capability_cleanup_state': 'complete'}), expected_version=row.version)
        return True

    def replace_active_grant(
        self,
        *,
        workspace_id: object,
        project_id: object,
        user_id: object,
        operation_id: object,
        scopes: object,
        token_hash: object,
        secret_ref: object,
        secret_claim_id: object,
        secret_claim_generation: object,
        lease_id: object,
        fencing_epoch: object,
        audience: object = "runtime",
        expires_at: object,
        revoked_at: object,
        idempotency_key: object,
    ) -> tuple[WorkspaceCapabilityGrantRecord, tuple[str, ...], bool]:
        """在事务内提交 Secret 意图并替换同受众的活动授权，重复调用返回原授权。

        SecretRef 必须与启动操作的受众后缀严格对应，幂等键必须与租约加围栏代次
        推导出的期望值一致；同受众旧授权以 superseded_epoch 原因逐条 CAS 撤销。

        Args:
            workspace_id: 工作区标识。
            project_id: 项目标识。
            user_id: 归属用户标识。
            operation_id: 启动操作标识。
            scopes: 作用域元组。
            token_hash: 令牌摘要。
            secret_ref: SecretRef。
            secret_claim_id: Secret 认领标识。
            secret_claim_generation: Secret 认领代次。
            lease_id: 租约标识。
            fencing_epoch: 围栏代次。
            audience: 受众，限 runtime 与 inference。
            expires_at: 到期时刻。
            revoked_at: 旧授权的撤销时刻。
            idempotency_key: 幂等键。

        Returns:
            三元组：生效的授权记录、被取代的 SecretRef 元组、是否为重放命中。

        Raises:
            ValueError: 字段校验、SecretRef 或幂等键一致性校验、重放字段漂移或
                创建响应不一致时抛出。
        """
        normalized_workspace_id = _uuid(workspace_id, field="workspace_id")
        normalized_project_id = _uuid(project_id, field="project_id")
        normalized_user_id = _positive_int(user_id, field="user_id")
        normalized_operation_id = _uuid(operation_id, field='operation_id')
        normalized_scopes = _input_scopes(scopes)
        normalized_token_hash = _token_hash(token_hash)
        normalized_secret_ref = _secret_ref(secret_ref)
        normalized_claim_id = _uuid(secret_claim_id, field='secret_claim_id')
        normalized_generation = _positive_int(secret_claim_generation, field='secret_claim_generation')
        normalized_lease_id = _uuid(lease_id, field="lease_id")
        normalized_epoch = _positive_int(fencing_epoch, field="fencing_epoch")
        if audience not in {"runtime", "inference"}:
            raise ValueError("capability audience 无效")
        suffix = 'inference' if audience == 'inference' else 'active'
        if normalized_secret_ref != f'plugin-secret://training-workspace/runtime-capability/workspace-{normalized_workspace_id}-{normalized_operation_id}-{suffix}':
            raise ValueError('capability SecretRef differs from start operation')
        normalized_expires_at = _aware_datetime(expires_at, field="expires_at")
        normalized_revoked_at = _aware_datetime(revoked_at, field="revoked_at")
        expected_idempotency_key = (
            f"capability:{audience}:{normalized_workspace_id}:{normalized_lease_id}:{normalized_epoch}"
        )
        normalized_idempotency_key = _bounded_text(
            idempotency_key,
            field="idempotency_key",
            maximum=160,
        )
        if normalized_idempotency_key != expected_idempotency_key:
            raise ValueError("idempotency_key 与 capability lease 不一致")
        if normalized_revoked_at >= normalized_expires_at:
            raise ValueError("capability expiry 必须晚于 revoke 时间")

        with self.__data.transaction() as transaction:
            operation = self._lock_start(transaction,
                normalized_workspace_id=normalized_workspace_id, normalized_project_id=normalized_project_id,
                normalized_user_id=normalized_user_id, normalized_operation_id=normalized_operation_id,
                normalized_lease_id=normalized_lease_id)
            self._commit_secret_intent(transaction, operation, audience=audience,
                project_id=normalized_project_id, user_id=normalized_user_id,
                lease_id=normalized_lease_id, fencing_epoch=normalized_epoch,
                secret_ref=normalized_secret_ref, scopes=normalized_scopes, expires_at=normalized_expires_at)
            repository = transaction.repository("WorkspaceCapabilityGrant")
            replay_filters = [
                DataFilter("workspace_id", "eq", normalized_workspace_id),
                DataFilter("lease_id", "eq", normalized_lease_id),
                DataFilter("fencing_epoch", "eq", normalized_epoch),
                DataFilter("revoked_at", "is_null", True),
            ]
            replay_filters.append(DataFilter("secret_ref", "eq", normalized_secret_ref))
            existing = _single(
                repository.list(DataQuery(
                    filters=tuple(replay_filters),
                    ordering=(DataSort("id", "asc"),),
                    page_size=1,
                )),
                field="capability replay",
            )
            if existing is not None:
                record = WorkspaceCapabilityGrantRecord.from_dto(existing)
                if (
                    record.workspace_id != normalized_workspace_id
                    or record.project_id != normalized_project_id
                    or record.user_id != normalized_user_id
                    or record.scopes != normalized_scopes
                    or record.token_hash != normalized_token_hash
                    or record.secret_ref != normalized_secret_ref
                    or record.secret_claim_id != normalized_claim_id
                    or record.secret_claim_generation != normalized_generation
                    or record.lease_id != normalized_lease_id
                    or record.fencing_epoch != normalized_epoch
                    or record.expires_at != normalized_expires_at
                    or record.idempotency_key != normalized_idempotency_key
                ):
                    raise ValueError("capability lease 已绑定不同 grant")
                return record, (), True

            active_filters = [
                DataFilter("workspace_id", "eq", normalized_workspace_id),
                DataFilter("revoked_at", "is_null", True),
            ]
            active_records = tuple(
                WorkspaceCapabilityGrantRecord.from_dto(record)
                for record in _records(
                    repository.list(DataQuery(
                        filters=tuple(active_filters),
                        ordering=(DataSort("id", "asc"),),
                        page_size=_MAX_ACTIVE_GRANTS,
                    )),
                    field="active capability grants",
                )
            )
            active_records = tuple(active for active in active_records if active.secret_ref.endswith('-inference') == (audience == 'inference'))
            for active in active_records:
                updated = repository.update(
                    RecordKey(active.grant_id),
                    UpdateRecord({
                        "revoked_at": normalized_revoked_at,
                        "revoke_reason": "superseded_epoch",
                    }),
                    expected_version=active.version,
                )
                _validate_revoked_update(
                    active,
                    updated,
                    revoked_at=normalized_revoked_at,
                    reason="superseded_epoch",
                )

            created = WorkspaceCapabilityGrantRecord.from_dto(
                repository.create(
                    CreateRecord({
                        "workspace_id": normalized_workspace_id,
                        "project_id": normalized_project_id,
                        "user_id": normalized_user_id,
                        "scopes_json": list(normalized_scopes),
                        "token_hash": normalized_token_hash,
                        "token_hash_prefix": normalized_token_hash[:16],
                        "secret_ref": normalized_secret_ref,
                        "secret_claim_id": normalized_claim_id,
                        "secret_claim_generation": normalized_generation,
                        "secret_deleted_at": None,
                        "lease_id": normalized_lease_id,
                        "fencing_epoch": normalized_epoch,
                        "expires_at": normalized_expires_at,
                        "revoked_at": None,
                        "revoke_reason": "",
                    }),
                    idempotency_key=normalized_idempotency_key,
                )
            )
            if (
                created.workspace_id != normalized_workspace_id
                or created.project_id != normalized_project_id
                or created.user_id != normalized_user_id
                or created.scopes != normalized_scopes
                or created.token_hash != normalized_token_hash
                or created.secret_ref != normalized_secret_ref
                or created.secret_claim_id != normalized_claim_id
                or created.secret_claim_generation != normalized_generation
                or created.lease_id != normalized_lease_id
                or created.fencing_epoch != normalized_epoch
                or created.expires_at != normalized_expires_at
                or created.idempotency_key != normalized_idempotency_key
            ):
                raise ValueError("capability create 响应不一致")
            superseded_refs = tuple(sorted({
                active.secret_ref
                for active in active_records
                if active.secret_ref != normalized_secret_ref
            }))
            return created, superseded_refs, False

    def revoke_active_grants(
        self,
        *,
        workspace_id: object,
        revoked_at: object,
        reason: object,
        code_access_version: int | None = None,
        lease_id: str | None = None,
    ) -> tuple[str, ...]:
        """在事务内撤销工作区的全部（或指定租约的）活动授权，返回被吊销的 SecretRef。

        给定 code_access_version 时先核对代码访问策略的期望版本仍然一致，
        并以原值回写触发乐观锁，避免与并发的成员权限变更相互覆盖。

        Args:
            workspace_id: 工作区标识。
            revoked_at: 撤销时刻。
            reason: 撤销原因，最长 120 字符。
            code_access_version: 关联的代码访问版本号，可选。
            lease_id: 限定只撤销该租约的授权，可选。

        Returns:
            被吊销授权对应的 SecretRef 排序去重元组。

        Raises:
            ValueError: 字段非法、代码访问版本已变化或撤销响应不一致时抛出。
        """
        normalized_workspace_id = _uuid(workspace_id, field="workspace_id")
        normalized_revoked_at = _aware_datetime(revoked_at, field="revoked_at")
        normalized_reason = _bounded_text(
            reason,
            field="revoke reason",
            maximum=120,
        )
        with self.__data.transaction() as transaction:
            if code_access_version is not None:
                if type(code_access_version) is not int or code_access_version < 1:
                    raise ValueError('code access revocation version is invalid')
                policies = transaction.repository('WorkspaceCodeAccessPolicy')
                page = policies.list(DataQuery(filters=(DataFilter('workspace_id', 'eq', normalized_workspace_id),), page_size=2,
                    select=('source_version', 'role')))
                if page.total != 1 or len(page.records) != 1 or page.records[0].fields['source_version'] != code_access_version:
                    raise ValueError('code access changed before capability revocation')
                policy = page.records[0]
                policies.update(policy.key, UpdateRecord({'role': policy.fields['role']}), expected_version=policy.version)
            repository = transaction.repository("WorkspaceCapabilityGrant")
            filters = [DataFilter('workspace_id', 'eq', normalized_workspace_id), DataFilter('revoked_at', 'is_null', True)]
            if lease_id is not None:
                filters.append(DataFilter('lease_id', 'eq', _uuid(lease_id, field='lease_id')))
            active_records = tuple(
                WorkspaceCapabilityGrantRecord.from_dto(record)
                for record in _records(
                    repository.list(DataQuery(
                        filters=tuple(filters),
                        ordering=(DataSort("id", "asc"),),
                        page_size=_MAX_ACTIVE_GRANTS,
                    )),
                    field="active capability grants",
                )
            )
            for active in active_records:
                updated = repository.update(
                    RecordKey(active.grant_id),
                    UpdateRecord({
                        "revoked_at": normalized_revoked_at,
                        "revoke_reason": normalized_reason,
                    }),
                    expected_version=active.version,
                )
                _validate_revoked_update(
                    active,
                    updated,
                    revoked_at=normalized_revoked_at,
                    reason=normalized_reason,
                )
            return tuple(sorted({active.secret_ref for active in active_records}))

    def pending_secret_cleanup(self, *, now: datetime, workspace_id: str | None = None, lease_id: str | None = None, after_id: str | None = None) -> CapabilityCleanupBatch:
        """挑选待清理 Secret 的授权：已撤销的与已到期的各取一批后合并排序。

        未撤销但已到期的记录先以 expired 原因补写撤销时刻，再纳入清理批次，
        单批上限 100 条，超出部分通过游标续跑。

        Args:
            now: 当前时刻，用于过期判定与补写撤销时刻。
            workspace_id: 限定工作区，可选。
            lease_id: 限定租约，可选。
            after_id: 续跑游标，可选。

        Returns:
            清理批次；仍有剩余候选时带续跑游标。

        Raises:
            ValueError: 分页响应不自洽或候选中出现重复授权时抛出。
        """
        now = _aware_datetime(now, field='now')
        filters = [DataFilter('secret_deleted_at', 'is_null', True), DataFilter('secret_claim_generation', 'gt', 0)]
        if workspace_id is not None:
            filters.append(DataFilter('workspace_id', 'eq', _uuid(workspace_id, field='workspace_id')))
        if lease_id is not None:
            filters.append(DataFilter('lease_id', 'eq', _uuid(lease_id, field='lease_id')))
        if after_id is not None:
            filters.append(DataFilter('id', 'gt', _uuid(after_id, field='after_id')))
        pending: list[CapabilitySecretCleanup] = []
        has_more = False
        with self.__data.transaction() as transaction:
            repository = transaction.repository('WorkspaceCapabilityGrant')
            candidates: list[RecordDTO] = []
            for expired in (False, True):
                conditions = [*filters, DataFilter('revoked_at', 'is_null', expired)]
                if expired:
                    conditions.append(DataFilter('expires_at', 'lte', now))
                page = repository.list(DataQuery(filters=tuple(conditions), ordering=(DataSort('id', 'asc'),), page_size=100))
                if type(page) is not PageDTO or len(page.records) != min(page.total, 100):
                    raise ValueError('capability cleanup query is invalid')
                has_more = has_more or page.total > len(page.records)
                candidates.extend(page.records)
            candidates.sort(key=lambda row: _uuid(row.key.id, field='grant_id'))
            if len({row.key.id for row in candidates}) != len(candidates):
                raise ValueError('capability cleanup query contains duplicate grants')
            has_more = has_more or len(candidates) > 100
            for row in candidates[:100]:
                if row.fields['revoked_at'] is None:
                    row = repository.update(row.key, UpdateRecord({'revoked_at': now, 'revoke_reason': 'expired'}), expected_version=row.version)
                pending.append(CapabilitySecretCleanup.from_dto(row))
        return CapabilityCleanupBatch(tuple(pending), pending[-1].grant_id if has_more and pending else None)

    def complete_secret_cleanup(self, item: CapabilitySecretCleanup, *, now: datetime) -> None:
        """标记 Secret 材料已删除；已标记过时幂等返回。

        Args:
            item: 清理事实对象。
            now: 删除完成时刻。

        Raises:
            TypeError: 清理事实类型不精确时抛出。
            ValueError: 对应授权不可用，或认领字段与当前记录不一致时抛出。
        """
        if type(item) is not CapabilitySecretCleanup:
            raise TypeError('capability cleanup record is invalid')
        repository = self.__data.repository('WorkspaceCapabilityGrant')
        row = _single(repository.list(DataQuery(filters=(DataFilter('token_hash', 'eq', item.token_hash),), page_size=1)), field='capability cleanup')
        if row is None:
            raise ValueError('capability cleanup record is unavailable')
        if row.fields['secret_deleted_at'] is not None:
            return
        if CapabilitySecretCleanup.from_dto(row) != item:
            raise ValueError('capability cleanup claim changed')
        repository.update(row.key, UpdateRecord({'secret_deleted_at': _aware_datetime(now, field='now')}), expected_version=item.version)


__all__ = (
    "WorkspaceCapabilityGrantRecord",
    "WorkspaceCapabilityRepository",
    "WorkspaceOwnedRecord",
)
