"""中心化存储记账的严格 plugin API 适配器（预留、提交、释放、发布与汇总）。"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Mapping
from uuid import UUID

from src.plugin_sdk.runtime import (
    get_actor_user_id,
    get_caller_plugin_id,
    get_invocation_delegation_id,
    get_invocation_project_ids,
)
from src.plugin_sdk.system.users import CurrentUserProfile

from .. import _require_plugin
from ..exceptions import CrossPluginAuthzError, IDORError, UnknownFieldError, ValidationError
from ..repositories.project_authorization import ProjectAuthorizationRepository
from ..repositories.storage_accounting import (
    RESOURCE_KINDS,
    StorageAccountingRepository,
    StorageAmount,
    StorageIdentity,
    UsageMeasurement,
)


_CALLER_RESOURCE_KINDS = {
    "training-workspace": frozenset({"workspace_volume"}),
    "training-core": RESOURCE_KINDS,
}
_RESERVATION_CALLERS = frozenset({"training-workspace", "training-core"})
_RESOURCE_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,63}$")
_MAX_ACCOUNTING_VALUE = (1 << 63) - 1


def _mapping(payload: object, *, required: frozenset[str], optional: frozenset[str] = frozenset()) -> dict:
    """校验请求体：必须是对象，拒绝未知字段与缺失的必填字段。

    Raises:
        ValidationError: 非对象或缺必填字段时抛出。
        UnknownFieldError: 含未知字段时抛出。
    """
    if not isinstance(payload, Mapping):
        raise ValidationError("请求体必须是对象")
    values = dict(payload)
    unknown = set(values).difference(required | optional)
    if unknown:
        raise UnknownFieldError(unknown)
    missing = required.difference(values)
    if missing:
        raise ValidationError(f"缺少必填字段: {', '.join(sorted(missing))}")
    return values


def _canonical_uuid(value: object, *, field: str) -> str:
    """校验并返回 canonical 形式的 UUID 文本。"""
    text = str(value or "").strip()
    try:
        normalized = str(UUID(text))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValidationError(f"{field} 必须是 UUID") from exc
    if text != normalized:
        raise ValidationError(f"{field} 必须使用 canonical UUID")
    return normalized


def _positive_int(value: object, *, field: str, allow_zero: bool = False) -> int:
    """校验非负整数（可选允许零）且在记账上限范围内。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{field} 必须是整数")
    if value < 0 or value > _MAX_ACCOUNTING_VALUE or (value == 0 and not allow_zero):
        raise ValidationError(f"{field} 超出允许范围")
    return value


def _optional_nonnegative_int(value: object, *, field: str) -> int | None:
    """可选的非负整数字段校验；None 原样返回。"""
    if value is None:
        return None
    return _positive_int(value, field=field, allow_zero=True)


def _idempotency(value: object, *, caller: str, operation: str) -> str:
    """校验幂等键（8-96 位可见 ASCII）并拼接为带操作与调用方的全局键。"""
    text = str(value or "").strip()
    if not 8 <= len(text) <= 96:
        raise ValidationError("idempotency_key 长度必须在 8 到 96 之间")
    if any(character.isspace() or ord(character) < 33 or ord(character) > 126 for character in text):
        raise ValidationError("idempotency_key 只能包含可见 ASCII 字符")
    return f"storage:{operation}:{caller}:{text}"


def _timestamp(value: object, *, field: str) -> datetime:
    """校验 RFC3339 时间字符串（须含时区、不得在未来），归一为 UTC。"""
    if not isinstance(value, str):
        raise ValidationError(f"{field} 必须是 RFC3339 字符串")
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError as exc:
        raise ValidationError(f"{field} 必须是 RFC3339 字符串") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValidationError(f"{field} 必须包含时区")
    normalized = parsed.astimezone(timezone.utc)
    now = datetime.now(timezone.utc)
    if normalized.timestamp() > now.timestamp() + 30:
        raise ValidationError(f"{field} 不能位于未来")
    return normalized


def _caller(*, operation: str, allow_unreserved: bool = False) -> str:
    """校验调用方插件身份在受信名单内，返回调用方 id。

    Raises:
        CrossPluginAuthzError: 调用方不在受信名单时抛出。
    """
    caller = get_caller_plugin_id()
    if caller not in _CALLER_RESOURCE_KINDS:
        raise CrossPluginAuthzError(
            caller_plugin_id=caller,
            required=f"training.storage.{operation} 受信调用方",
        )
    if not allow_unreserved and caller not in _RESERVATION_CALLERS:
        raise CrossPluginAuthzError(
            caller_plugin_id=caller,
            required="training-workspace 或 training-core",
        )
    return caller


def _identity(values: Mapping[str, object], *, caller: str) -> StorageIdentity:
    """构造存储身份并校验 owner 与调用方一致、resource_kind 在声明范围内。

    Raises:
        IDORError: owner_plugin_id 与真实调用方不一致时抛出。
        CrossPluginAuthzError: resource_kind 越界时抛出。
    """
    owner_plugin_id = str(values["owner_plugin_id"] or "").strip()
    if owner_plugin_id != caller:
        raise IDORError("owner_plugin_id 与真实调用方不一致")
    resource_kind = str(values["resource_kind"] or "").strip()
    if resource_kind not in _CALLER_RESOURCE_KINDS[caller]:
        raise CrossPluginAuthzError(
            caller_plugin_id=caller,
            required="调用方声明范围内的 resource_kind",
        )
    return StorageIdentity(
        owner_plugin_id=owner_plugin_id,
        project_id=_canonical_uuid(values["project_id"], field="project_id"),
        user_id=_positive_int(values["user_id"], field="user_id"),
        workspace_id=_canonical_uuid(values["workspace_id"], field="workspace_id"),
        resource_kind=resource_kind,
    )


def _authorize_final_user(
    values: Mapping[str, object],
    identity: StorageIdentity,
    *,
    caller: str,
    required: bool,
) -> int | None:
    """校验宿主委托的最终用户身份与委托项目范围，返回最终用户 id 或 None。

    Raises:
        IDORError: 委托项目不覆盖目标、身份不一致或后台操作非法声明委托时抛出。
    """
    actor_user_id = get_actor_user_id(default=None)
    delegation_id = get_invocation_delegation_id()
    project_ids = get_invocation_project_ids()
    if delegation_id and project_ids != (identity.project_id,):
        raise IDORError("最终用户委托未覆盖目标项目")
    if actor_user_id is None:
        if required:
            raise IDORError("该操作需要宿主委托的最终用户身份")
        if values.get("delegated_by_user_id") is not None:
            raise IDORError("后台操作不得声明管理员委托")
        return None
    delegated_by = values.get("delegated_by_user_id")
    if delegated_by is not None:
        delegated_by = _positive_int(
            delegated_by,
            field="delegated_by_user_id",
        )
    if actor_user_id == identity.user_id:
        if delegated_by is not None and delegated_by != actor_user_id:
            raise IDORError("管理员委托身份与最终用户不一致")
        return actor_user_id
    if caller != "training-workspace" or delegated_by != actor_user_id:
        raise IDORError("最终用户身份与 user_id 不一致")
    plugin = _require_plugin()
    try:
        is_project_admin = ProjectAuthorizationRepository(plugin.ctx.data).is_admin(
            identity.project_id,
            user_id=actor_user_id,
        )
    except (KeyError, LookupError, TypeError, ValueError) as exc:
        raise IDORError("最终用户不是目标项目管理员") from exc
    if not is_project_admin:
        try:
            profile = plugin.ctx.users.get_current_profile()
        except Exception as exc:
            raise IDORError("最终用户不是目标项目管理员") from exc
        if (
            type(profile) is not CurrentUserProfile
            or profile.user_id != actor_user_id
            or profile.is_superuser is not True
        ):
            raise IDORError("最终用户不是目标项目管理员")
    return actor_user_id


def _amount(values: Mapping[str, object]) -> StorageAmount:
    """从请求体构造存储量（逻辑字节与 inode 数）。"""
    return StorageAmount(
        logical_bytes=_positive_int(values["logical_bytes"], field="logical_bytes"),
        inodes=_positive_int(values["inodes"], field="inodes", allow_zero=True),
    )


def _repository() -> StorageAccountingRepository:
    """构造存储记账仓储。"""
    return StorageAccountingRepository(_require_plugin().ctx.data)


def _json_value(value: object) -> object:
    """递归规范化为 JSON 可序列化值（datetime 转 UTC ISO 字符串）。"""
    if isinstance(value, datetime):
        normalized = value.astimezone(timezone.utc)
        return normalized.isoformat(timespec="microseconds").replace("+00:00", "Z")
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    return value


_IDENTITY_FIELDS = frozenset({
    "owner_plugin_id", "project_id", "user_id", "workspace_id", "resource_kind",
})


def api_storage_reserve(payload: object) -> dict[str, object]:
    """预留存储配额（需最终用户身份）。

    Args:
        payload: 含身份字段、logical_bytes、inodes、idempotency_key 的请求体。

    Returns:
        预留结果（JSON 规范化）。

    Raises:
        ValidationError / UnknownFieldError / IDORError / CrossPluginAuthzError: 校验失败时抛出。
    """
    values = _mapping(
        payload,
        required=_IDENTITY_FIELDS | frozenset({"logical_bytes", "inodes", "idempotency_key"}),
        optional=frozenset({"delegated_by_user_id"}),
    )
    caller = _caller(operation="reserve")
    identity = _identity(values, caller=caller)
    _authorize_final_user(values, identity, caller=caller, required=True)
    result = _repository().reserve(
        identity,
        _amount(values),
        idempotency_key=_idempotency(values["idempotency_key"], caller=caller, operation="reserve"),
    )
    return _json_value(result)


def api_storage_commit(payload: object) -> dict[str, object]:
    """提交存储预留（把预留转为正式分配）。

    Args:
        payload: 含身份字段、reservation_id、logical_bytes、inodes、idempotency_key 的请求体。

    Returns:
        提交结果（JSON 规范化）。
    """
    values = _mapping(
        payload,
        required=_IDENTITY_FIELDS | frozenset({
            "reservation_id", "logical_bytes", "inodes", "idempotency_key",
        }),
        optional=frozenset({"delegated_by_user_id"}),
    )
    caller = _caller(operation="commit")
    identity = _identity(values, caller=caller)
    _authorize_final_user(values, identity, caller=caller, required=False)
    result = _repository().commit(
        identity,
        _canonical_uuid(values["reservation_id"], field="reservation_id"),
        _amount(values),
        idempotency_key=_idempotency(values["idempotency_key"], caller=caller, operation="commit"),
    )
    return _json_value(result)


def api_storage_release(payload: object) -> dict[str, object]:
    """释放存储预留。

    Args:
        payload: 含身份字段、reservation_id、idempotency_key 的请求体。

    Returns:
        释放结果（JSON 规范化）。
    """
    values = _mapping(
        payload,
        required=_IDENTITY_FIELDS | frozenset({"reservation_id", "idempotency_key"}),
        optional=frozenset({"delegated_by_user_id"}),
    )
    caller = _caller(operation="release")
    identity = _identity(values, caller=caller)
    _authorize_final_user(values, identity, caller=caller, required=False)
    result = _repository().release(
        identity,
        _canonical_uuid(values["reservation_id"], field="reservation_id"),
        idempotency_key=_idempotency(values["idempotency_key"], caller=caller, operation="release"),
    )
    return _json_value(result)


def api_storage_publish(payload: object) -> dict[str, object]:
    """发布存储用量测量（含工作区销毁回执的特例校验）。

    Args:
        payload: 含身份字段、generation、logical_bytes、physical_bytes、
            inodes、accounting_complete、measured_at、idempotency_key 的请求体；
            可选 allocation_id、delegated_by_user_id、deletion_receipt。

    Returns:
        发布结果（JSON 规范化）。

    Raises:
        IDORError: 后台 Workspace 发布缺少 allocation_id 或销毁回执非法时抛出。
        ValidationError: 数值或时间字段非法时抛出。
    """
    values = _mapping(
        payload,
        required=_IDENTITY_FIELDS | frozenset({
            "generation", "logical_bytes", "physical_bytes", "inodes",
            "accounting_complete", "measured_at", "idempotency_key",
        }),
        optional=frozenset({"allocation_id", "delegated_by_user_id", "deletion_receipt"}),
    )
    caller = _caller(operation="publish", allow_unreserved=True)
    identity = _identity(values, caller=caller)
    actor_user_id = _authorize_final_user(
        values,
        identity,
        caller=caller,
        required=False,
    )
    allocation_id = values.get("allocation_id")
    if allocation_id is not None:
        allocation_id = _canonical_uuid(allocation_id, field="allocation_id")
    if actor_user_id is None and caller == "training-workspace" and allocation_id is None:
        raise IDORError("后台 Workspace 用量发布必须绑定 allocation_id")
    accounting_complete = values["accounting_complete"]
    if type(accounting_complete) is not bool:
        raise ValidationError("accounting_complete 必须是布尔值")
    measurement = UsageMeasurement(
        generation=_positive_int(values["generation"], field="generation"),
        logical_bytes=_positive_int(values["logical_bytes"], field="logical_bytes", allow_zero=True),
        physical_bytes=_positive_int(values["physical_bytes"], field="physical_bytes", allow_zero=True),
        inodes=_positive_int(values["inodes"], field="inodes", allow_zero=True),
        accounting_complete=accounting_complete,
        measured_at=_timestamp(values["measured_at"], field="measured_at"),
        allocation_id=allocation_id,
        physical_scope="project",
    )
    if "deletion_receipt" in values:
        proof = values["deletion_receipt"]
        if (caller != "training-workspace" or actor_user_id is not None or allocation_id is None
                or not isinstance(proof, dict) or set(proof) != {"operation_id", "reservation_id", "volume_ref"}
                or not isinstance(proof.get("volume_ref"), str)
                or proof["volume_ref"] != f"workspace-volume://{identity.workspace_id}"
                or measurement.logical_bytes != 0 or measurement.physical_bytes != 0 or measurement.inodes != 0
                or measurement.accounting_complete is not True):
            raise IDORError("workspace destruction receipt is invalid")
        reservation_id = _canonical_uuid(proof["reservation_id"], field="reservation_id")
        operation_id = _canonical_uuid(proof["operation_id"], field="operation_id")
        if values["idempotency_key"] != f"workspace-storage-destroyed:{operation_id}":
            raise IDORError("workspace destruction idempotency differs")
        expected = {"workspace_id": identity.workspace_id, "project_id": identity.project_id,
                    "user_id": identity.user_id, "operation_id": operation_id,
                    "reservation_id": reservation_id, "allocation_id": allocation_id,
                    "volume_ref": proof["volume_ref"], "generation": measurement.generation,
                    "measured_at": values["measured_at"]}
        receipt = _require_plugin().call_plugin_api("training-workspace", "workspace.storage.deletion_receipt", expected)
        if receipt != {**expected, "confirmed": True}:
            raise IDORError("workspace destruction receipt was not confirmed")
        result = _repository().publish_workspace_destroyed(identity, measurement,
            reservation_id=reservation_id, allocation_id=allocation_id,
            idempotency_key=_idempotency(values["idempotency_key"], caller=caller, operation="publish"))
    else:
        result = _repository().publish(
            identity, measurement,
            idempotency_key=_idempotency(values["idempotency_key"], caller=caller, operation="publish"),
        )
    return _json_value(result)


def api_storage_summary(payload: object) -> dict[str, object]:
    """汇总指定身份的存储用量（需最终用户身份）。

    Args:
        payload: 含身份字段的请求体。

    Returns:
        用量汇总（JSON 规范化）。
    """
    values = _mapping(
        payload,
        required=_IDENTITY_FIELDS,
        optional=frozenset({"delegated_by_user_id"}),
    )
    caller = _caller(operation="summary", allow_unreserved=True)
    identity = _identity(values, caller=caller)
    _authorize_final_user(values, identity, caller=caller, required=True)
    return _json_value(_repository().summary(identity))
