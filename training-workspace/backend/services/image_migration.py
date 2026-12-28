"""工作区运行时镜像迁移服务：创建恢复点、迁移卷并在失败时回滚。"""
from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from urllib.parse import urlsplit

from src.plugin_sdk.errors import PluginError
from src.plugin_sdk.time import ensure_aware_datetime

from ..exceptions import WorkspaceConflictError, WorkspaceProtocolError
from ..repositories import WorkspaceImageMigrationRepository


_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_GIT_HEAD = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_EXTENSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_EXTENSION_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+_-]{0,63}$")
_RECOVERY_FIELDS = frozenset({
    "workspace_id", "recovery_ref", "volume_ref", "git_head", "dirty_hash", "extensions",
})
_MIGRATION_FIELDS = frozenset({
    "workspace_id", "recovery_ref", "volume_ref", "target_config_schema_version",
    "target_volume_schema_version", "healthcheck_passed",
})
_RESTORE_FIELDS = frozenset({"workspace_id", "recovery_ref", "volume_ref", "restored"})


def _canonical_uuid(value: object, field: str) -> str:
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


def _reference(value: object, field: str, schemes: set[str]) -> str:
    """校验资源引用是允许协议下的合法无查询串地址。

    Args:
        value: 待校验的引用字符串。
        field: 字段名，用于错误信息定位。
        schemes: 允许的 URL 协议集合。

    Returns:
        校验通过的引用字符串。

    Raises:
        WorkspaceProtocolError: 值非字符串、过长、协议不允许、缺少 netloc 或
            带查询串与片段时抛出。
    """
    if type(value) is not str or len(value) > 500:
        raise WorkspaceProtocolError(f"{field} is invalid")
    parsed = urlsplit(value)
    if parsed.scheme not in schemes or not parsed.netloc or parsed.query or parsed.fragment:
        raise WorkspaceProtocolError(f"{field} is invalid")
    return value


def _extensions(value: object) -> list[dict[str, str]]:
    """校验恢复点中的扩展清单，去重并归一为 id/version 列表。

    Args:
        value: 扩展清单原始值。

    Returns:
        形如 [{"id": ..., "version": ...}] 的清单列表。

    Raises:
        WorkspaceProtocolError: 清单非列表、条目字段不符、ID 或版本形态非法
            或存在重复 ID 时抛出。
    """
    if type(value) is not list or len(value) > 512:
        raise WorkspaceProtocolError("recovery extension inventory is invalid")
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, Mapping) or set(item) != {"id", "version"}:
            raise WorkspaceProtocolError("recovery extension inventory is invalid")
        extension_id = str(item["id"] or "")
        version = str(item["version"] or "")
        if (
            not _EXTENSION_ID.fullmatch(extension_id)
            or not _EXTENSION_VERSION.fullmatch(version)
            or extension_id in seen
        ):
            raise WorkspaceProtocolError("recovery extension inventory is invalid")
        seen.add(extension_id)
        result.append({"id": extension_id, "version": version})
    return result


class WorkspaceImageMigrationService:
    """把工作区卷从源镜像迁移到目标镜像，失败时依据恢复点回滚。"""

    def __init__(
        self,
        repository: WorkspaceImageMigrationRepository,
        *,
        create_recovery_point: Callable[[dict[str, object]], object],
        migrate_volume: Callable[[dict[str, object]], object],
        restore_recovery_point: Callable[[dict[str, object]], object],
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        """注入仓储与迁移、恢复、回滚回调。

        Args:
            repository: 工作区镜像迁移仓储。
            create_recovery_point: 创建恢复点的回调。
            migrate_volume: 执行卷迁移的回调。
            restore_recovery_point: 从恢复点回滚的回调。
            now: 返回当前时间的可调用对象，默认取 UTC 当前时间。

        Raises:
            TypeError: 仓储类型不符或任一回调不可调用时抛出。
        """
        if type(repository) is not WorkspaceImageMigrationRepository:
            raise TypeError("repository must be WorkspaceImageMigrationRepository")
        if any(not callable(callback) for callback in (
            create_recovery_point, migrate_volume, restore_recovery_point, now,
        )):
            raise TypeError("workspace image migration callback is invalid")
        self._repository = repository
        self._create_recovery_point = create_recovery_point
        self._migrate_volume = migrate_volume
        self._restore_recovery_point = restore_recovery_point
        self._now = now

    def _clock(self) -> datetime:
        """取当前时间并归一为带时区的 UTC datetime。

        Raises:
            WorkspaceProtocolError: 时钟回调返回值不是 datetime 时抛出。
        """
        value = self._now()
        if not isinstance(value, datetime):
            raise WorkspaceProtocolError("workspace migration timestamp is invalid")
        return ensure_aware_datetime(value).astimezone(timezone.utc)

    def process(
        self, workspace_id: str, *, expected_binding_version: int | None = None
    ) -> dict[str, object]:
        """执行一次完整的镜像迁移，失败时自动回滚到恢复点。

        Args:
            workspace_id: 目标工作区标识。
            expected_binding_version: 可选的期望绑定版本号，用于乐观并发控制。

        Returns:
            含 workspace、binding 与 recovery_point 的结果字典。

        Raises:
            WorkspaceProtocolError: 绑定版本号非法时抛出。
            WorkspaceConflictError: 预置阶段失败或迁移执行失败时抛出。
        """
        if expected_binding_version is not None and (
            type(expected_binding_version) is not int or expected_binding_version < 1
        ):
            raise WorkspaceProtocolError("binding version is invalid")
        workspace_id = _canonical_uuid(workspace_id, "workspace_id")
        try:
            facts = self._repository.stage(
                workspace_id=workspace_id,
                expected_binding_version=expected_binding_version,
            )
        except (LookupError, PluginError, TypeError, ValueError) as error:
            raise WorkspaceConflictError(str(error)) from error
        if facts["already_applied"]:
            return {
                "workspace": facts["workspace"],
                "binding": facts["binding"],
                "recovery_point": facts["recovery"],
            }
        try:
            recovery = facts["recovery"]
            if recovery.get("recovery_ref") is None:
                recovery_value = self._parse_recovery(
                    self._create_recovery_point(self._recovery_request(facts)), facts
                )
                recovery = self._repository.store_recovery(
                    recovery_id=str(recovery["id"]),
                    expected_version=int(recovery["version"]),
                    value=recovery_value,
                    now=self._clock(),
                )
                facts["recovery"] = recovery
            migration = self._parse_migration(
                self._migrate_volume(self._migration_request(facts)), facts
            )
            return self._repository.complete(facts=facts, migration=migration, now=self._clock())
        except Exception as error:
            self._recover_failure(facts)
            raise WorkspaceConflictError("workspace Runtime template migration failed") from error

    @staticmethod
    def _recovery_request(facts: Mapping[str, object]) -> dict[str, object]:
        """由预置事实构造创建恢复点的请求体。"""
        workspace, source, target, recovery = (
            facts["workspace"], facts["source"], facts["target"], facts["recovery"]
        )
        return {
            "schema_version": 1,
            "workspace_id": workspace["id"],
            "volume_ref": workspace["volume_ref"],
            "source_template_id": source["id"],
            "target_template_id": target["id"],
            "source_image_digest": source["image_digest"],
            "source_extension_digest": source["extension_digest"],
            "source_config_schema_version": source["config_schema_version"],
            "source_volume_schema_version": source["volume_schema_version"],
            "target_config_schema_version": target["config_schema_version"],
            "target_volume_schema_version": target["volume_schema_version"],
            "idempotency_key": recovery["idempotency_key"],
        }

    @staticmethod
    def _parse_recovery(value: object, facts: Mapping[str, object]) -> dict[str, object]:
        """校验恢复点响应与工作区身份、卷及 Git 状态一致。

        Args:
            value: 恢复点回调的返回值。
            facts: 预置事实，提供工作区、源与目标信息。

        Returns:
            校验并归一后的恢复点字典。

        Raises:
            WorkspaceProtocolError: 字段集合、身份、引用、卷、Git HEAD、
                脏工作区摘要或扩展清单不合法时抛出。
        """
        if not isinstance(value, Mapping) or set(value) != _RECOVERY_FIELDS:
            raise WorkspaceProtocolError("workspace recovery response fields are invalid")
        result = dict(value)
        workspace = facts["workspace"]
        if result["workspace_id"] != workspace["id"]:
            raise WorkspaceProtocolError("workspace recovery identity differs")
        result["recovery_ref"] = _reference(
            result["recovery_ref"], "recovery_ref", {"workspace-recovery"}
        )
        if result["volume_ref"] != workspace["volume_ref"]:
            raise WorkspaceProtocolError("workspace recovery volume differs")
        git_head = str(result["git_head"] or "")
        if git_head and not _GIT_HEAD.fullmatch(git_head):
            raise WorkspaceProtocolError("workspace recovery Git HEAD is invalid")
        dirty_hash = str(result["dirty_hash"] or "")
        if dirty_hash and not _DIGEST.fullmatch(dirty_hash):
            raise WorkspaceProtocolError("workspace recovery dirty hash is invalid")
        result["git_head"] = git_head
        result["dirty_hash"] = dirty_hash
        result["extensions"] = _extensions(result["extensions"])
        return result

    @staticmethod
    def _migration_request(facts: Mapping[str, object]) -> dict[str, object]:
        """由预置事实构造卷迁移的请求体。"""
        workspace, source, target, recovery = (
            facts["workspace"], facts["source"], facts["target"], facts["recovery"]
        )
        return {
            "schema_version": 1,
            "workspace_id": workspace["id"],
            "volume_ref": workspace["volume_ref"],
            "recovery_ref": recovery["recovery_ref"],
            "source_template_id": source["id"],
            "target_template_id": target["id"],
            "source_config_schema_version": source["config_schema_version"],
            "source_volume_schema_version": source["volume_schema_version"],
            "target_config_schema_version": target["config_schema_version"],
            "target_volume_schema_version": target["volume_schema_version"],
            "idempotency_key": recovery["idempotency_key"],
        }

    @staticmethod
    def _parse_migration(value: object, facts: Mapping[str, object]) -> dict[str, object]:
        """校验迁移响应与健康检查结果符合预期。

        Args:
            value: 卷迁移回调的返回值。
            facts: 预置事实，提供工作区、恢复点与目标信息。

        Returns:
            校验通过的迁移结果字典。

        Raises:
            WorkspaceProtocolError: 字段集合不符、身份或 schema 版本不一致，
                或健康检查未通过时抛出。
        """
        if not isinstance(value, Mapping) or set(value) != _MIGRATION_FIELDS:
            raise WorkspaceProtocolError("workspace migration response fields are invalid")
        result = dict(value)
        workspace, recovery, target = facts["workspace"], facts["recovery"], facts["target"]
        if (
            result["workspace_id"] != workspace["id"]
            or result["recovery_ref"] != recovery["recovery_ref"]
            or result["volume_ref"] != workspace["volume_ref"]
            or result["target_config_schema_version"] != target["config_schema_version"]
            or result["target_volume_schema_version"] != target["volume_schema_version"]
            or result["healthcheck_passed"] is not True
        ):
            raise WorkspaceProtocolError("workspace migration response differs")
        return result

    def _recover_failure(self, facts: Mapping[str, object]) -> None:
        """迁移失败后尝试从恢复点回滚，并记录失败结论。"""
        recovery = facts["recovery"]
        restored = False
        if recovery.get("recovery_ref"):
            try:
                value = self._restore_recovery_point({
                    "schema_version": 1,
                    "workspace_id": facts["workspace"]["id"],
                    "volume_ref": facts["workspace"]["volume_ref"],
                    "recovery_ref": recovery["recovery_ref"],
                    "source_template_id": facts["source"]["id"],
                    "target_template_id": facts["target"]["id"],
                    "idempotency_key": recovery["idempotency_key"],
                    "reason": "migration_failed",
                })
                restored = self._parse_restore(value, facts)
            except Exception:
                restored = False
        self._repository.fail(
            workspace_id=facts["workspace"]["id"],
            recovery_id=recovery["id"],
            restored=restored,
            now=self._clock(),
        )

    @staticmethod
    def _parse_restore(value: object, facts: Mapping[str, object]) -> bool:
        """校验回滚响应确认恢复点已生效。

        Args:
            value: 回滚回调的返回值。
            facts: 预置事实，提供恢复点与工作区信息。

        Returns:
            回滚确认成功时返回 True。

        Raises:
            WorkspaceProtocolError: 字段集合不符、身份或恢复引用不一致，
                或 restored 不为 True 时抛出。
        """
        if not isinstance(value, Mapping) or set(value) != _RESTORE_FIELDS:
            raise WorkspaceProtocolError("workspace recovery restore fields are invalid")
        recovery, workspace = facts["recovery"], facts["workspace"]
        if (
            value["workspace_id"] != workspace["id"]
            or value["recovery_ref"] != recovery["recovery_ref"]
            or value["volume_ref"] != workspace["volume_ref"]
            or value["restored"] is not True
        ):
            raise WorkspaceProtocolError("workspace recovery restore differs")
        return True


__all__ = ["WorkspaceImageMigrationService"]
