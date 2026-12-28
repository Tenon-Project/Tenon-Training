"""运行时镜像的验证、灰度发布与状态流转服务。"""
from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone

from src.plugin_sdk.errors import PluginError
from src.plugin_sdk.time import ensure_aware_datetime

from ..constants import RUNTIME_RELEASE_SIGNATURE_REF_PREFIX
from ..dtos import ActorContext
from ..exceptions import (
    WorkspaceConflictError,
    WorkspaceForbidden,
    WorkspaceNotFound,
    WorkspaceProtocolError,
    WorkspaceValidationError,
)
from ..repositories import WorkspaceImageRolloutRepository
from .template_definition import validate_template_definition
from .runtime_defaults import validate_runtime_defaults


_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_HEX_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,119}$")
_KEY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SEMVER = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
_ARCHITECTURES = {"x86_64", "amd64", "arm64", "aarch64", "loongarch64", "loong64"}
_POOL_FIELDS = frozenset({
    "id", "name", "target_kind", "storage_mode", "architectures", "health",
    "draining", "available",
})
_POOL_TARGET_KINDS = frozenset({"panel_local", "dedicated_hosts", "node_group", "fixed_node"})
_POOL_STORAGE_MODES = frozenset({"node_local", "shared"})
_CREATE_FIELDS = frozenset({"attestation"})
_MAX_EXPLICIT_CANARY_WORKSPACES = 100
_VERIFIED_REQUIRED_FIELDS = frozenset({
    "name", "version", "image_digest", "extension_digest", "architectures",
    "runtime_defaults", "config_schema_version", "volume_schema_version",
    "min_gateway_version", "min_agent_version", "min_protocol_version",
    "sbom_ref", "signature_ref", "release_key_id", "attestation_hash",
    "vulnerability_state", "verified_at",
})
_VERIFIED_OPTIONAL_FIELDS = frozenset({"template_definition"})


def _positive_int(value: object, field: str) -> int:
    """校验字段是正整数。"""
    if type(value) is not int or value < 1:
        raise WorkspaceProtocolError(f"verified release {field} is invalid")
    return value


def _uuid(value: object, field: str) -> str:
    """校验字段值是规范形式的 UUID 字符串。

    Args:
        value: 待校验的值。
        field: 字段名，用于错误信息定位。

    Returns:
        规范形式的 UUID 字符串。

    Raises:
        WorkspaceProtocolError: 值非字符串、不是 UUID 或未采用规范形式时抛出。
    """
    if type(value) is not str:
        raise WorkspaceProtocolError(f"{field} must be a UUID")
    try:
        normalized = str(uuid.UUID(value))
    except ValueError as error:
        raise WorkspaceProtocolError(f"{field} must be a UUID") from error
    if normalized != value:
        raise WorkspaceProtocolError(f"{field} must be canonical")
    return value


def _utc_aware(value: datetime) -> datetime:
    """把时间值归一为带时区的 UTC datetime。"""
    return ensure_aware_datetime(value).astimezone(timezone.utc)


class WorkspaceImageRolloutService:
    """运行时镜像发行的管理员服务：登记验证结果、灰度发布与状态流转。"""

    def __init__(
        self,
        repository: WorkspaceImageRolloutRepository | None,
        *,
        verify_release: Callable[[object], object] | None = None,
        list_runtime_pools: Callable[[dict[str, object]], object] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        """注入仓储、发行验证、运行池目录与时钟回调。

        Args:
            repository: 镜像发行仓储；为 None 时相关操作报仓储不可用。
            verify_release: 验证发行证明的回调；为 None 时登记操作不可用。
            list_runtime_pools: 列出运行时池目录的回调。
            now: 返回当前时间的可调用对象，默认取 UTC 当前时间。

        Raises:
            TypeError: 仓储类型不符或任一回调不可调用时抛出。
        """
        if repository is not None and type(repository) is not WorkspaceImageRolloutRepository:
            raise TypeError("repository must be WorkspaceImageRolloutRepository")
        if verify_release is not None and not callable(verify_release):
            raise TypeError("verify_release must be callable")
        if list_runtime_pools is not None and not callable(list_runtime_pools):
            raise TypeError("list_runtime_pools must be callable")
        if not callable(now):
            raise TypeError("now must be callable")
        self._repository = repository
        self._verify_release = verify_release
        self._list_runtime_pools = list_runtime_pools
        self._now = now

    def _repo(self) -> WorkspaceImageRolloutRepository:
        """取回仓储实例，未注入时抛出不可用。"""
        if self._repository is None:
            raise WorkspaceProtocolError("image rollout repository is unavailable")
        return self._repository

    @staticmethod
    def _require_admin(actor: ActorContext) -> None:
        """要求操作者是已认证的系统超级管理员。

        Raises:
            WorkspaceForbidden: 操作者非管理员或匿名时抛出。
        """
        if not isinstance(actor, ActorContext) or actor.is_anonymous or not actor.is_superuser:
            raise WorkspaceForbidden("system superuser is required")

    def _verified(self, value: object) -> dict[str, object]:
        """验证发行证明并逐字段收敛为可发布的发行记录。

        Args:
            value: 发行证明原始值。

        Returns:
            校验通过的发行记录字典，verified_at 已归一为 UTC。

        Raises:
            WorkspaceProtocolError: 验证失败、字段集合或任一字段形态非法、
                漏洞状态非 clean 或验证时间超过当前时间 5 分钟以上时抛出。
        """
        try:
            verified = self._verify_release(value)
        except Exception as error:
            raise WorkspaceProtocolError("release verification failed") from error
        if (
            not isinstance(verified, Mapping)
            or not _VERIFIED_REQUIRED_FIELDS.issubset(verified)
            or set(verified) - _VERIFIED_REQUIRED_FIELDS - _VERIFIED_OPTIONAL_FIELDS
        ):
            raise WorkspaceProtocolError("verified release fields are invalid")
        result = dict(verified)
        if not _NAME.fullmatch(str(result["name"])):
            raise WorkspaceProtocolError("verified release name is invalid")
        _positive_int(result["version"], "version")
        for field in ("image_digest", "extension_digest"):
            if not _DIGEST.fullmatch(str(result[field])):
                raise WorkspaceProtocolError(f"verified release {field} is invalid")
        architectures = result["architectures"]
        if (
            type(architectures) is not list
            or not architectures
            or len(architectures) != len(set(architectures))
            or any(item not in _ARCHITECTURES for item in architectures)
        ):
            raise WorkspaceProtocolError("verified release architectures are invalid")
        validate_runtime_defaults(result["runtime_defaults"])
        for field in ("config_schema_version", "volume_schema_version", "min_protocol_version"):
            _positive_int(result[field], field)
        for field in ("min_gateway_version", "min_agent_version"):
            if not _SEMVER.fullmatch(str(result[field])):
                raise WorkspaceProtocolError(f"verified release {field} is invalid")
        if not str(result["sbom_ref"]).startswith("minio-object://"):
            raise WorkspaceProtocolError("verified release SBOM reference is invalid")
        result["template_definition"] = validate_template_definition(
            result.get("template_definition", {})
        )
        if not str(result["signature_ref"]).startswith(
            RUNTIME_RELEASE_SIGNATURE_REF_PREFIX
        ):
            raise WorkspaceProtocolError("verified release signature reference is invalid")
        if not _KEY_ID.fullmatch(str(result["release_key_id"])):
            raise WorkspaceProtocolError("verified release key ID is invalid")
        if not _HEX_DIGEST.fullmatch(str(result["attestation_hash"])):
            raise WorkspaceProtocolError("verified release attestation hash is invalid")
        if result["vulnerability_state"] != "clean":
            raise WorkspaceProtocolError("verified release vulnerability state rejects rollout")
        verified_at = result["verified_at"]
        current = self._now()
        if not isinstance(verified_at, datetime) or not isinstance(current, datetime):
            raise WorkspaceProtocolError("verified release timestamp is invalid")
        verified_at = _utc_aware(verified_at)
        if verified_at > _utc_aware(current) + timedelta(minutes=5):
            raise WorkspaceProtocolError("verified release timestamp is invalid")
        result["verified_at"] = verified_at
        return result

    def list_releases(self, actor: ActorContext) -> tuple[dict[str, object], ...]:
        """列出全部运行时镜像发行记录。

        Args:
            actor: 操作者上下文，必须是系统超级管理员。

        Returns:
            发行记录元组。

        Raises:
            WorkspaceForbidden: 操作者不是管理员时抛出。
            WorkspaceProtocolError: 仓储读取失败时抛出。
        """
        self._require_admin(actor)
        try:
            return self._repo().list_releases()
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError(str(error)) from error

    def get_release(self, actor: ActorContext, *, template_id: str) -> dict[str, object]:
        """取回单个发行记录及其同名历史。

        Args:
            actor: 操作者上下文，必须是系统超级管理员。
            template_id: 运行时模板标识。

        Returns:
            含 release 与 history 的字典。

        Raises:
            WorkspaceForbidden: 操作者不是管理员时抛出。
            WorkspaceNotFound: 模板不存在时抛出。
            WorkspaceProtocolError: 模板标识非法或名称无效时抛出。
        """
        self._require_admin(actor)
        template_id = _uuid(template_id, "template_id")
        try:
            release = self._repo().get_release(template_id)
            if release is None:
                raise WorkspaceNotFound("runtime template is unavailable")
            name = release.get("name")
            if type(name) is not str or not name:
                raise ValueError("runtime template name is invalid")
            return {
                "release": release,
                "history": self._repo().list_release_history(name),
            }
        except WorkspaceNotFound:
            raise
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError(str(error)) from error

    def list_runtime_pool_catalog(self, actor: ActorContext) -> dict[str, object]:
        """列出并校验运行时池目录，供灰度目标筛选使用。

        Args:
            actor: 操作者上下文，必须是系统超级管理员。

        Returns:
            含 items 元组的字典，每项为收敛后的运行池字段。

        Raises:
            WorkspaceForbidden: 操作者不是管理员或池目录回调未注入时抛出。
            WorkspaceProtocolError: 目录结构、字段集合或取值非法时抛出。
        """
        self._require_admin(actor)
        if self._list_runtime_pools is None:
            raise WorkspaceProtocolError("runtime pool catalog is unavailable")
        try:
            raw = self._list_runtime_pools(actor.to_plugin_payload())
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError(str(error)) from error
        if not isinstance(raw, (list, tuple)):
            raise WorkspaceProtocolError("runtime pool catalog is invalid")
        pools: list[dict[str, object]] = []
        for item in raw:
            if not isinstance(item, Mapping) or set(item) != _POOL_FIELDS:
                raise WorkspaceProtocolError("runtime pool catalog fields are invalid")
            pool = dict(item)
            if not isinstance(pool.get("id"), str):
                raise WorkspaceProtocolError("runtime pool ID is invalid")
            _uuid(pool["id"], "pool.id")
            if (
                type(pool.get("name")) is not str
                or not 1 <= len(pool["name"]) <= 100
                or pool.get("target_kind") not in _POOL_TARGET_KINDS
                or pool.get("storage_mode") not in _POOL_STORAGE_MODES
                or type(pool.get("health")) is not str
                or type(pool.get("draining")) is not bool
                or type(pool.get("available")) is not bool
            ):
                raise WorkspaceProtocolError("runtime pool catalog values are invalid")
            architectures = pool.get("architectures")
            if (
                type(architectures) is not list
                or not architectures
                or any(type(value) is not str or value not in _ARCHITECTURES for value in architectures)
                or len(architectures) != len(set(architectures))
            ):
                raise WorkspaceProtocolError("runtime pool architectures are invalid")
            pools.append({
                "id": pool["id"],
                "name": pool["name"],
                "target_kind": pool["target_kind"],
                "storage_mode": pool["storage_mode"],
                "architectures": list(architectures),
                "health": pool["health"],
                "draining": pool["draining"],
                "available": pool["available"],
            })
        return {"items": tuple(pools)}

    def create_draft(self, actor: ActorContext, value: object) -> dict[str, object]:
        """验证发行证明并登记为草稿发行。

        Args:
            actor: 操作者上下文，必须是系统超级管理员。
            value: 只含 attestation 字段的登记请求。

        Returns:
            创建的草稿发行记录。

        Raises:
            WorkspaceForbidden: 操作者不是管理员或验证服务未注入时抛出。
            WorkspaceProtocolError: 字段集合或发行证明非法时抛出。
            WorkspaceConflictError: 仓储登记失败时抛出。
        """
        self._require_admin(actor)
        if self._verify_release is None:
            raise WorkspaceProtocolError("release verification service is unavailable")
        if not isinstance(value, Mapping) or set(value) != _CREATE_FIELDS:
            raise WorkspaceProtocolError("release registration fields are invalid")
        release = self._verified(value["attestation"])
        try:
            return self._repo().create_draft(release)
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceConflictError(str(error)) from error

    @staticmethod
    def _canary_selected(template_id: str, workspace_id: str, percent: int) -> bool:
        """按模板与工作区 ID 的稳定哈希判断是否落入灰度桶。"""
        bucket = int.from_bytes(
            hashlib.sha256(f"{template_id}:{workspace_id}".encode("ascii")).digest()[:8],
            "big",
        ) % 10_000
        return bucket < percent * 100

    def transition(
        self,
        actor: ActorContext,
        *,
        template_id: str,
        target_state: str,
        canary_percent: int,
        rollback_target_id: str,
        block_reason: str,
        workspace_ids: object = None,
    ) -> dict[str, object]:
        """把发行推进到指定状态：灰度、全量生效或阻断。

        Args:
            actor: 操作者上下文，必须是系统超级管理员。
            template_id: 运行时模板标识。
            target_state: 目标状态，取 canary、active 或 blocked。
            canary_percent: 灰度百分比；非灰度状态必须为 0。
            rollback_target_id: 回滚目标模板标识；空串表示不设回滚目标。
            block_reason: 阻断原因；仅 blocked 状态要求，其它状态必须为空。
            workspace_ids: 可选的定向灰度工作区列表；仅在 canary_percent 为 0
                且目标状态为 canary 时允许。

        Returns:
            流转后的发行记录。

        Raises:
            WorkspaceForbidden: 操作者不是管理员时抛出。
            WorkspaceValidationError: 定向灰度参数或工作区列表非法时抛出。
            WorkspaceProtocolError: 模板标识、灰度百分比、回滚目标或时间戳非法时抛出。
            WorkspaceConflictError: 目标状态不可用或仓储流转失败时抛出。
        """
        self._require_admin(actor)
        template_id = _uuid(template_id, "template_id")
        if target_state not in {"canary", "active", "blocked"}:
            raise WorkspaceConflictError("runtime template transition is unavailable")
        selected_ids = None
        eligible_pools = None
        if workspace_ids is not None:
            if (target_state != "canary" or type(canary_percent) is not int or canary_percent != 0
                    or type(workspace_ids) is not list or not 1 <= len(workspace_ids) <= _MAX_EXPLICIT_CANARY_WORKSPACES):
                raise WorkspaceValidationError("workspace_ids requires a targeted canary with canary_percent zero")
            try:
                selected_ids = tuple(_uuid(item, "workspace_id") for item in workspace_ids)
            except WorkspaceProtocolError as error:
                raise WorkspaceValidationError("workspace_ids must contain canonical workspace UUIDs") from error
            if len(set(selected_ids)) != len(selected_ids):
                raise WorkspaceValidationError("workspace_ids contains duplicate workspace IDs")
            pools = self.list_runtime_pool_catalog(actor)["items"]
            eligible_pools = {
                pool["id"]: tuple(pool["architectures"])
                for pool in pools
                if pool["available"] and not pool["draining"]
            }
        elif target_state == "canary":
            if type(canary_percent) is not int or not 1 <= canary_percent <= 100:
                raise WorkspaceProtocolError("canary_percent must be between 1 and 100")
        elif type(canary_percent) is not int or canary_percent != 0:
            raise WorkspaceProtocolError("non-canary transition requires canary_percent zero")
        reason = str(block_reason or "").strip()
        if target_state == "blocked":
            if not 1 <= len(reason) <= 500:
                raise WorkspaceProtocolError("blocked transition requires a block reason")
        elif reason:
            raise WorkspaceProtocolError("publish transition cannot include a block reason")
        rollback_id = None if rollback_target_id == "" else _uuid(
            rollback_target_id, "rollback_target_id"
        )
        current = self._now()
        if not isinstance(current, datetime):
            raise WorkspaceProtocolError("rollout timestamp is invalid")
        try:
            return self._repo().transition(
                template_id=template_id,
                target_state=target_state,
                canary_percent=canary_percent,
                rollback_target_id=rollback_id,
                block_reason=reason,
                now=_utc_aware(current),
                canary_selected=self._canary_selected,
                workspace_ids=selected_ids,
                eligible_pools=eligible_pools,
            )
        except TypeError as error:
            raise WorkspaceProtocolError(str(error)) from error
        except (LookupError, PluginError, ValueError) as error:
            raise WorkspaceConflictError(str(error)) from error

    def resolve_for_start(
        self, workspace_id: str, *, operation_id: str | None = None,
        pool_architectures: tuple[str, ...] = (), placement_architecture: str | None = None,
        preferred_digest: str | None = None,
    ) -> dict[str, object]:
        """固定当前启动操作对应的环境版本和实际架构。

        Args:
            workspace_id: 工作区标识。
            operation_id: 可选的启动操作标识。
            pool_architectures: 候选运行池支持的架构集合。
            placement_architecture: 已确定的放置架构。
            preferred_digest: 期望的镜像摘要。

        Returns:
            含环境版本与实际架构的解析结果字典。

        Raises:
            WorkspaceProtocolError: 工作区标识非法时抛出。
            WorkspaceConflictError: 仓储解析失败时抛出。
        """
        workspace_id = _uuid(workspace_id, "workspace_id")
        try:
            return self._repo().resolve_for_start(
                workspace_id, operation_id=operation_id,
                pool_architectures=pool_architectures, placement_architecture=placement_architecture,
                preferred_digest=preferred_digest,
            )
        except (LookupError, PluginError, TypeError, ValueError) as error:
            raise WorkspaceConflictError(str(error)) from error

    def start_candidates(self, workspace: Mapping[str, object], operation: Mapping[str, object],
                         pool_architectures: tuple[str, ...]) -> dict[str, object] | None:
        """读取已验证的启动候选，不在事务内调用外部调度。

        Args:
            workspace: 工作区记录。
            operation: 启动操作记录。
            pool_architectures: 候选运行池支持的架构集合。

        Returns:
            启动候选字典；无候选时返回 None。

        Raises:
            WorkspaceConflictError: 仓储读取失败时抛出。
        """
        try:
            return self._repo().start_candidates(workspace, operation, pool_architectures)
        except (LookupError, PluginError, TypeError, ValueError) as error:
            raise WorkspaceConflictError(str(error)) from error


__all__ = ["WorkspaceImageRolloutService"]
