"""工作区镜像迁移仓储：编排恢复点创建、迁移完成与失败回滚的事实落库。

所有状态推进都在事务内以期望版本号做乐观并发控制，并以幂等键复用恢复点。
"""
from __future__ import annotations

from datetime import datetime
from typing import Mapping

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


def _record(value: RecordDTO) -> dict[str, object]:
    """把记录 DTO 展开为含 id 与 version 的字典。"""
    if type(value) is not RecordDTO or value.relations:
        raise ValueError("workspace image migration 响应无效")
    result = dict(value.fields)
    result["id"] = str(value.key.id)
    if value.version is not None:
        result["version"] = value.version
    return result


def _version(value: RecordDTO, field: str) -> int:
    """读取记录版本号，缺失或非正整数时拒绝。"""
    if type(value.version) is not int or value.version < 1:
        raise ValueError(f"{field} version 无效")
    return value.version


def _one(repository, *filters: DataFilter, ordering=(DataSort("id"),)) -> RecordDTO | None:
    """按过滤条件取唯一一条记录，命中多条时拒绝。"""
    page = repository.list(DataQuery(
        filters=tuple(filters), ordering=tuple(ordering), page=1, page_size=1,
    ))
    if type(page) is not PageDTO or page.total != len(page.records) or page.total > 1:
        raise ValueError("workspace image migration 单项响应无效")
    return page.records[0] if page.records else None


class WorkspaceImageMigrationRepository:
    """镜像迁移仓储，负责迁移前置校验、恢复点登记与结算。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """绑定数据客户端，类型不符立即拒绝。"""
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def stage(
        self,
        *,
        workspace_id: str,
        expected_binding_version: int | None,
    ) -> dict[str, object]:
        """校验迁移前置条件并创建或复用恢复点，把工作区置为迁移中。

        Args:
            workspace_id: 目标工作区标识。
            expected_binding_version: 期望的镜像绑定版本号，可为空表示不校验。

        Returns:
            含工作区、绑定、源与目标模板、恢复点的字典；已应用过时
            already_applied 为 True 且不含源与目标。

        Raises:
            LookupError: 绑定、模板或恢复点事实不可用时抛出。
            ValueError: 工作区未停止、运行时仍在、版本不符或目标模板不可用时抛出。
        """
        with self.__data.transaction() as transaction:
            workspace_dto = transaction.repository("Workspace").get(key=RecordKey(workspace_id))
            bindings = transaction.repository("WorkspaceImageBinding")
            binding_dto = _one(bindings, DataFilter("workspace_id", "eq", workspace_id))
            if workspace_dto is None or workspace_dto.fields.get("deleted_at") is not None or binding_dto is None:
                raise LookupError("workspace image binding is unavailable")
            if expected_binding_version is not None and _version(binding_dto, "image binding") != expected_binding_version:
                raise ValueError("workspace image binding version differs")
            workspace = _record(workspace_dto)
            binding = _record(binding_dto)
            if workspace.get("state") not in {"stopped", "dormant"} or workspace.get("desired_state") != "stopped":
                raise ValueError("workspace must be stopped before migration")
            runtime = _one(
                transaction.repository("WorkspaceRuntimeBinding"),
                DataFilter("workspace_id", "eq", workspace_id),
                DataFilter("runtime_state", "in", ("acquiring", "active", "stopping")),
            )
            if runtime is not None:
                raise ValueError("workspace Runtime must be absent before migration")
            target_id = binding.get("target_template_id")
            recoveries = transaction.repository("WorkspaceRecoveryPoint")
            if target_id is None:
                applied = _one(
                    recoveries,
                    DataFilter("workspace_id", "eq", workspace_id),
                    DataFilter("state", "eq", "applied"),
                    DataFilter("target_template_id", "eq", binding.get("current_template_id")),
                    ordering=(DataSort("applied_at", "desc"), DataSort("created_at", "desc"), DataSort("id")),
                )
                if applied is None:
                    raise ValueError("workspace image migration target is unavailable")
                return {
                    "already_applied": True,
                    "workspace": workspace,
                    "binding": binding,
                    "recovery": _record(applied),
                }
            if binding.get("state") not in {"migration_required", "upgrade_failed", "migrating"}:
                raise ValueError("workspace image binding does not require migration")
            templates = transaction.repository("WorkspaceRuntimeTemplateVersion")
            source_dto = templates.get(key=RecordKey(str(binding.get("current_template_id"))))
            target_dto = templates.get(key=RecordKey(str(target_id)))
            if source_dto is None or target_dto is None or source_dto.fields.get("name") != target_dto.fields.get("name"):
                raise LookupError("workspace image migration templates are unavailable")
            source = _record(source_dto)
            target = _record(target_dto)
            if workspace.get("runtime_template_version_id") != source["id"]:
                raise ValueError("workspace image migration source differs")
            if (
                binding.get("current_config_schema_version") != source.get("config_schema_version")
                or binding.get("current_volume_schema_version") != source.get("volume_schema_version")
            ):
                raise ValueError("workspace image migration source schema differs")
            if (
                source.get("config_schema_version") == target.get("config_schema_version")
                and source.get("volume_schema_version") == target.get("volume_schema_version")
            ):
                raise ValueError("workspace image migration is unnecessary")
            if target.get("rollout_state") not in {"canary", "active", "deprecated"}:
                raise ValueError("workspace Runtime template is blocked")
            if target.get("vulnerability_state") != "clean" or target.get("verified_at") is None:
                raise ValueError("workspace Runtime template verification is incomplete")
            idempotency_key = f"workspace-image-migration:{workspace_id}:{target['id']}"
            recovery_dto = _one(
                recoveries, DataFilter("idempotency_key", "eq", idempotency_key)
            )
            if recovery_dto is None:
                recovery_dto = recoveries.create(CreateRecord({
                    "workspace_id": workspace_id,
                    "source_template_id": source["id"],
                    "target_template_id": target["id"],
                    "source_image_digest": source.get("image_digest"),
                    "source_extension_digest": source.get("extension_digest"),
                    "source_config_schema_version": source.get("config_schema_version"),
                    "source_volume_schema_version": source.get("volume_schema_version"),
                    "volume_ref": workspace.get("volume_ref"),
                    "recovery_ref": None,
                    "git_head": "",
                    "dirty_hash": "",
                    "extensions_json": [],
                    "state": "creating",
                    "migration_attempts": 0,
                    "cleanup_attempts": 0,
                    "error_code": "",
                    "error_message": "",
                    "ready_at": None,
                    "applied_at": None,
                    "restored_at": None,
                    "deleted_at": None,
                }), idempotency_key=idempotency_key)
            recovery = _record(recovery_dto)
            if (
                recovery.get("workspace_id") != workspace_id
                or recovery.get("source_template_id") != source["id"]
                or recovery.get("target_template_id") != target["id"]
                or recovery.get("volume_ref") != workspace.get("volume_ref")
                or recovery.get("state") == "applied"
            ):
                raise ValueError("workspace recovery point identity differs")
            attempts = recovery.get("migration_attempts")
            if type(attempts) is not int or attempts < 0:
                raise ValueError("workspace recovery attempts 无效")
            recovery_dto = recoveries.update(
                recovery_dto.key,
                UpdateRecord({
                    "state": "ready" if recovery.get("recovery_ref") else "creating",
                    "migration_attempts": attempts + 1,
                    "error_code": "",
                    "error_message": "",
                }),
                expected_version=_version(recovery_dto, "recovery point"),
            )
            binding_dto = bindings.update(
                binding_dto.key,
                UpdateRecord({"state": "migrating", "last_error_code": ""}),
                expected_version=_version(binding_dto, "image binding"),
            )
            return {
                "already_applied": False,
                "workspace": workspace,
                "binding": _record(binding_dto),
                "source": source,
                "target": target,
                "recovery": _record(recovery_dto),
            }

    def store_recovery(
        self,
        *,
        recovery_id: str,
        expected_version: int,
        value: Mapping[str, object],
        now: datetime,
    ) -> dict[str, object]:
        """写入恢复点引用与快照信息，把恢复点置为就绪。

        Args:
            recovery_id: 恢复点标识。
            expected_version: 期望的恢复点版本号。
            value: 恢复点内容，含引用、Git 头、脏树摘要与扩展列表。
            now: 就绪时刻。

        Returns:
            更新后的恢复点字典。

        Raises:
            LookupError: 恢复点不存在时抛出。
            ValueError: 已有不同的恢复引用时抛出。
        """
        with self.__data.transaction() as transaction:
            repository = transaction.repository("WorkspaceRecoveryPoint")
            row = repository.get(key=RecordKey(recovery_id))
            if row is None:
                raise LookupError("workspace recovery point is unavailable")
            if row.fields.get("recovery_ref") not in {None, value["recovery_ref"]}:
                raise ValueError("workspace recovery reference differs")
            updated = repository.update(
                row.key,
                UpdateRecord({
                    "recovery_ref": value["recovery_ref"],
                    "git_head": value["git_head"],
                    "dirty_hash": value["dirty_hash"],
                    "extensions_json": list(value["extensions"]),
                    "state": "ready",
                    "ready_at": now,
                }),
                expected_version=expected_version,
            )
            return _record(updated)

    def fail(
        self,
        *,
        workspace_id: str,
        recovery_id: str,
        restored: bool,
        now: datetime,
    ) -> None:
        """登记迁移失败：可选已回滚或仅失败，并把绑定标记为升级失败。

        Args:
            workspace_id: 目标工作区标识。
            recovery_id: 恢复点标识。
            restored: True 表示已从恢复点回滚，False 表示仅迁移失败。
            now: 当前时刻。

        Raises:
            LookupError: 恢复点或绑定不存在时抛出。
        """
        with self.__data.transaction() as transaction:
            recoveries = transaction.repository("WorkspaceRecoveryPoint")
            recovery = recoveries.get(key=RecordKey(recovery_id))
            bindings = transaction.repository("WorkspaceImageBinding")
            binding = _one(bindings, DataFilter("workspace_id", "eq", workspace_id))
            if recovery is None or binding is None:
                raise LookupError("workspace migration failure facts unavailable")
            error_code = (
                "runtime_schema_migration_failed" if restored else "runtime_recovery_restore_failed"
            )
            recoveries.update(
                recovery.key,
                UpdateRecord({
                    "state": "restored" if restored else "failed",
                    "error_code": error_code,
                    "error_message": "runtime schema migration failed",
                    "restored_at": now if restored else None,
                }),
                expected_version=_version(recovery, "recovery point"),
            )
            bindings.update(
                binding.key,
                UpdateRecord({"state": "upgrade_failed", "last_error_code": error_code}),
                expected_version=_version(binding, "image binding"),
            )

    def complete(
        self,
        *,
        facts: Mapping[str, object],
        migration: Mapping[str, object],
        now: datetime,
    ) -> dict[str, object]:
        """结算迁移完成：把绑定与工作区切换到目标模板并把恢复点标记为已应用。

        Args:
            facts: stage 阶段产出的事实集合，含工作区、绑定、源与目标。
            migration: 迁移执行结果，须含恢复引用。
            now: 完成时刻。

        Returns:
            含更新后工作区、绑定与恢复点的字典。

        Raises:
            LookupError: 工作区、绑定或恢复点不可用时抛出。
            ValueError: 相关事实已被并发修改时抛出。
        """
        workspace_id = str(facts["workspace"]["id"])
        with self.__data.transaction() as transaction:
            workspaces = transaction.repository("Workspace")
            workspace = workspaces.get(key=RecordKey(workspace_id))
            bindings = transaction.repository("WorkspaceImageBinding")
            binding = _one(bindings, DataFilter("workspace_id", "eq", workspace_id))
            recoveries = transaction.repository("WorkspaceRecoveryPoint")
            recovery = recoveries.get(key=RecordKey(str(facts["recovery"]["id"])))
            target = facts["target"]
            source = facts["source"]
            if workspace is None or binding is None or recovery is None:
                raise LookupError("workspace image migration completion facts unavailable")
            if (
                workspace.fields.get("state") not in {"stopped", "dormant"}
                or workspace.fields.get("desired_state") != "stopped"
                or workspace.fields.get("runtime_template_version_id") != source["id"]
                or binding.fields.get("current_template_id") != source["id"]
                or binding.fields.get("target_template_id") != target["id"]
                or binding.fields.get("state") != "migrating"
                or recovery.fields.get("recovery_ref") != migration["recovery_ref"]
            ):
                raise ValueError("workspace image migration changed concurrently")
            binding = bindings.update(
                binding.key,
                UpdateRecord({
                    "current_template_id": target["id"],
                    "target_template_id": None,
                    "state": "current",
                    "current_config_schema_version": target["config_schema_version"],
                    "current_volume_schema_version": target["volume_schema_version"],
                    "target_assigned_at": None,
                    "upgrade_deadline": None,
                    "last_error_code": "",
                }),
                expected_version=_version(binding, "image binding"),
            )
            workspace = workspaces.update(
                workspace.key,
                UpdateRecord({"runtime_template_version_id": target["id"]}),
                expected_version=_version(workspace, "workspace"),
            )
            recovery = recoveries.update(
                recovery.key,
                UpdateRecord({
                    "state": "applied", "error_code": "", "error_message": "", "applied_at": now,
                }),
                expected_version=_version(recovery, "recovery point"),
            )
            return {
                "workspace": _record(workspace),
                "binding": _record(binding),
                "recovery_point": _record(recovery),
            }


__all__ = ["WorkspaceImageMigrationRepository"]
