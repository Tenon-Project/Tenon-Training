from __future__ import annotations

from datetime import datetime
from typing import Callable, Mapping
import re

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
from ..constants import RUNTIME_RELEASE_SIGNATURE_REF_PREFIX


_PAGE_SIZE = 500
_HARD_LIMIT = 10_000
_ARCH_ALIASES = {"amd64": "x86_64", "aarch64": "arm64", "loong64": "loongarch64"}


def _architectures(value) -> set[str]:
    if type(value) not in {list, tuple} or not value or any(type(item) is not str for item in value):
        raise ValueError("runtime template architectures are invalid")
    result = {_ARCH_ALIASES.get(item, item) for item in value}
    if not result <= {"x86_64", "arm64", "loongarch64"}:
        raise ValueError("runtime template architectures are invalid")
    return result


def _record(value: RecordDTO) -> dict[str, object]:
    if type(value) is not RecordDTO or value.relations:
        raise ValueError("workspace image rollout 响应无效")
    result = dict(value.fields)
    result["id"] = str(value.key.id)
    if value.version is not None:
        result["repository_version"] = value.version
    return result


def _version(value: RecordDTO, field: str) -> int:
    if type(value.version) is not int or value.version < 1:
        raise ValueError(f"{field} repository version 无效")
    return value.version


def _records(page: PageDTO) -> tuple[RecordDTO, ...]:
    if type(page) is not PageDTO or page.total < len(page.records) or page.total > _HARD_LIMIT:
        raise ValueError("workspace image rollout 查询响应无效")
    return page.records


def _list_all(repository, *, filters=(), ordering=(DataSort("id"),)) -> tuple[RecordDTO, ...]:
    result: list[RecordDTO] = []
    page_number = 1
    while True:
        page = repository.list(DataQuery(
            filters=tuple(filters), ordering=tuple(ordering), page=page_number, page_size=_PAGE_SIZE,
        ))
        rows = _records(page)
        result.extend(rows)
        if len(result) >= page.total:
            return tuple(result)
        if not rows or len(result) > _HARD_LIMIT:
            raise ValueError("workspace image rollout 分页无进展")
        page_number += 1


def _one(repository, *filters: DataFilter) -> RecordDTO | None:
    page = repository.list(DataQuery(
        filters=tuple(filters), ordering=(DataSort("id"),), page=1, page_size=1,
    ))
    rows = _records(page)
    if page.total != len(rows) or len(rows) > 1:
        raise ValueError("workspace image rollout 单项响应无效")
    return rows[0] if rows else None


class WorkspaceImageRolloutRepository:
    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def list_releases(self) -> tuple[dict[str, object], ...]:
        rows = _list_all(
            self.__data.repository("WorkspaceRuntimeTemplateVersion"),
            ordering=(DataSort("version", "desc"), DataSort("id")),
        )
        return tuple(_record(row) for row in rows)

    def get_release(self, template_id: str) -> dict[str, object] | None:
        row = self.__data.repository("WorkspaceRuntimeTemplateVersion").get(
            key=RecordKey(template_id)
        )
        return _record(row) if row is not None else None

    def list_release_history(self, name: str) -> tuple[dict[str, object], ...]:
        rows = _list_all(
            self.__data.repository("WorkspaceRuntimeTemplateVersion"),
            filters=(DataFilter("name", "eq", name),),
            ordering=(DataSort("version", "desc"), DataSort("id")),
        )
        return tuple(_record(row) for row in rows)

    def create_draft(self, release: Mapping[str, object]) -> dict[str, object]:
        with self.__data.transaction() as transaction:
            repository = transaction.repository("WorkspaceRuntimeTemplateVersion")
            existing = _one(
                repository,
                DataFilter("name", "eq", release["name"]),
                DataFilter("version", "eq", release["version"]),
            )
            if existing is not None:
                if existing.fields.get("attestation_hash") == release["attestation_hash"]:
                    return _record(existing)
                raise ValueError("runtime template name and version already exist")
            duplicate = _one(
                repository,
                DataFilter("attestation_hash", "eq", release["attestation_hash"]),
            )
            if duplicate is not None:
                raise ValueError("release attestation is already registered")
            row = repository.create(CreateRecord({
                "name": release["name"],
                "version": release["version"],
                "image_digest": release["image_digest"],
                "extension_digest": release["extension_digest"],
                "architectures_json": list(release["architectures"]),
                "runtime_defaults_json": dict(release["runtime_defaults"]),
                "template_definition_json": dict(release["template_definition"]),
                "config_schema_version": release["config_schema_version"],
                "volume_schema_version": release["volume_schema_version"],
                "min_gateway_version": release["min_gateway_version"],
                "min_agent_version": release["min_agent_version"],
                "min_protocol_version": release["min_protocol_version"],
                "sbom_ref": release["sbom_ref"],
                "signature_ref": release["signature_ref"],
                "release_key_id": release["release_key_id"],
                "attestation_hash": release["attestation_hash"],
                "verified_at": release["verified_at"],
                "vulnerability_state": release["vulnerability_state"],
                "rollout_state": "draft",
                "canary_percent": 0,
                "rollback_target_id": None,
                "block_reason": "",
                "blocked_at": None,
                "published_at": None,
            }), idempotency_key=f"runtime-template:{release['attestation_hash']}")
            return _record(row)

    @staticmethod
    def _verified(template: RecordDTO) -> None:
        fields = template.fields
        if (fields.get("vulnerability_state") != "clean" or fields.get("verified_at") is None
                or not str(fields.get("signature_ref") or "").startswith(RUNTIME_RELEASE_SIGNATURE_REF_PREFIX)
                or not re.fullmatch(r"[0-9a-f]{64}", str(fields.get("attestation_hash") or ""))
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", str(fields.get("release_key_id") or ""))):
            raise ValueError("runtime template verification is incomplete")

    @staticmethod
    def _rollback(
        repository,
        *,
        target_id: str | None,
        current: RecordDTO,
    ) -> RecordDTO | None:
        if target_id is None:
            return None
        rollback = repository.get(key=RecordKey(target_id))
        current_version = current.fields.get("version")
        if (
            rollback is None
            or rollback.key == current.key
            or rollback.fields.get("name") != current.fields.get("name")
            or rollback.fields.get("rollout_state") not in {"active", "deprecated"}
            or rollback.fields.get("blocked_at") is not None
            or type(current_version) is not int
            or type(rollback.fields.get("version")) is not int
            or rollback.fields["version"] >= current_version
        ):
            raise ValueError("runtime template rollback target is invalid")
        WorkspaceImageRolloutRepository._verified(rollback)
        return rollback

    @staticmethod
    def _clear_target(repository, binding: RecordDTO) -> RecordDTO:
        return repository.update(binding.key, UpdateRecord({
            "target_template_id": None,
            "state": "current",
            "target_assigned_at": None,
            "upgrade_deadline": None,
            "last_error_code": "",
        }), expected_version=_version(binding, "image binding"))

    @staticmethod
    def _targeted_candidates(workspaces, bindings, templates, target: RecordDTO, *,
                             workspace_ids: tuple[str, ...],
                             eligible_pools: Mapping[str, tuple[str, ...]]) -> tuple[tuple[RecordDTO, RecordDTO], ...]:
        """Validate every requested workspace before any writes; guarded later by CAS."""
        result = []
        target_id = str(target.key.id)
        target_architectures = _architectures(target.fields.get("architectures_json"))
        for workspace_id in sorted(workspace_ids):
            workspace = workspaces.get(key=RecordKey(workspace_id))
            if (workspace is None or workspace.fields.get("deleted_at") is not None
                    or workspace.fields.get("state") not in {"stopped", "dormant"}
                    or workspace.fields.get("desired_state") != "stopped"):
                raise ValueError("targeted canary workspace is unavailable or not stopped")
            binding = _one(bindings, DataFilter("workspace_id", "eq", workspace_id))
            current_id = str(workspace.fields.get("runtime_template_version_id"))
            if (binding is None or binding.fields.get("current_template_id") != current_id
                    or binding.fields.get("state") != "current" or binding.fields.get("target_template_id") is not None
                    or current_id == target_id):
                raise ValueError("targeted canary workspace image binding is not eligible")
            current = templates.get(key=RecordKey(current_id))
            if (current is None or current.fields.get("name") != target.fields.get("name")
                    or type(current.fields.get("version")) is not int or current.fields["version"] >= target.fields["version"]
                    or current.fields.get("rollout_state") not in {"active", "deprecated"}):
                raise ValueError("targeted canary workspace release is not eligible")
            WorkspaceImageRolloutRepository._verified(current)
            if (binding.fields.get("current_config_schema_version") != current.fields.get("config_schema_version")
                    or binding.fields.get("current_volume_schema_version") != current.fields.get("volume_schema_version")
                    or binding.fields.get("current_config_schema_version") != target.fields.get("config_schema_version")
                    or binding.fields.get("current_volume_schema_version") != target.fields.get("volume_schema_version")):
                raise ValueError("targeted canary workspace requires runtime schema migration")
            pool_architectures = eligible_pools.get(str(workspace.fields.get("runtime_pool_id")))
            if (pool_architectures is None or not (target_architectures & _architectures(pool_architectures))
                    or not (_architectures(current.fields.get("architectures_json")) & target_architectures & _architectures(pool_architectures))):
                raise ValueError("targeted canary workspace pool architecture is unavailable or incompatible")
            result.append((workspace, binding))
        return tuple(result)

    @staticmethod
    def _assign_binding(
        repository,
        binding: RecordDTO,
        target: RecordDTO,
        *,
        now: datetime,
        preserve_error: bool = False,
    ) -> None:
        current_config = binding.fields.get("current_config_schema_version")
        current_volume = binding.fields.get("current_volume_schema_version")
        target_config = target.fields.get("config_schema_version")
        target_volume = target.fields.get("volume_schema_version")
        if not all(type(value) is int for value in (current_config, current_volume, target_config, target_volume)):
            raise ValueError("runtime template schema version 无效")
        compatible = current_config == target_config and current_volume == target_volume
        repository.update(
            binding.key,
            UpdateRecord({
                "target_template_id": str(target.key.id),
                "state": "pending_restart" if compatible else "migration_required",
                "target_assigned_at": now,
                "last_error_code": "" if compatible or preserve_error else "runtime_schema_migration_required",
            }),
            expected_version=_version(binding, "image binding"),
        )

    def transition(
        self,
        *,
        template_id: str,
        target_state: str,
        canary_percent: int,
        rollback_target_id: str | None,
        block_reason: str,
        now: datetime,
        canary_selected: Callable[[str, str, int], bool],
        workspace_ids: tuple[str, ...] | None = None,
        eligible_pools: Mapping[str, tuple[str, ...]] | None = None,
    ) -> dict[str, object]:
        with self.__data.transaction() as transaction:
            templates = transaction.repository("WorkspaceRuntimeTemplateVersion")
            row = templates.get(key=RecordKey(template_id))
            if row is None:
                raise LookupError("runtime template is unavailable")
            fields = row.fields
            if (fields.get("rollout_state") in {"canary", "active", "blocked"}
                    and fields.get("rollback_target_id") is not None
                    and fields.get("rollback_target_id") != rollback_target_id):
                raise ValueError("runtime template rollback target differs from the published release")
            rollback = self._rollback(
                templates, target_id=rollback_target_id, current=row
            )
            workspaces = transaction.repository("Workspace")
            bindings = transaction.repository("WorkspaceImageBinding")
            if target_state == "blocked":
                if rollback is None:
                    raise TypeError("blocked transition requires a rollback target")
                replay = fields.get("rollout_state") == "blocked"
                if fields.get("rollout_state") not in {"canary", "active", "deprecated", "blocked"}:
                    raise ValueError("runtime template cannot be blocked from its current state")
                if replay and (fields.get("rollback_target_id") != rollback_target_id
                               or fields.get("block_reason") != block_reason):
                    raise ValueError("runtime template block replay differs")
                if not replay:
                    row = templates.update(
                        row.key,
                        UpdateRecord({
                            "rollout_state": "blocked",
                            "canary_percent": 0,
                            "rollback_target_id": str(rollback.key.id),
                            "block_reason": block_reason,
                            "blocked_at": now,
                        }),
                        expected_version=_version(row, "runtime template"),
                    )
                active = _list_all(templates, filters=(DataFilter("name", "eq", fields.get("name")),
                    DataFilter("rollout_state", "eq", "active")))
                if not active and rollback.fields.get("rollout_state") == "deprecated":
                    if rollback.fields.get("published_at") is None:
                        raise ValueError("runtime template rollback was never published")
                    templates.update(rollback.key, UpdateRecord({"rollout_state": "active"}),
                                     expected_version=_version(rollback, "rollback template"))
                current_bindings = _list_all(bindings, filters=(DataFilter("current_template_id", "eq", template_id),))
                pending_bindings = _list_all(bindings, filters=(DataFilter("target_template_id", "eq", template_id),))
                affected = {str(binding.key.id): binding for binding in (*current_bindings, *pending_bindings)}
                for binding in sorted(affected.values(), key=lambda item: str(item.fields.get("workspace_id"))):
                    workspace = workspaces.get(key=RecordKey(str(binding.fields.get("workspace_id"))))
                    if workspace is None or workspace.fields.get("deleted_at") is not None:
                        continue
                    if workspace.fields.get("runtime_template_version_id") != binding.fields.get("current_template_id"):
                        raise ValueError("workspace runtime image binding differs")
                    if binding.fields.get("state") in {"migrating", "upgrade_failed"}:
                        raise ValueError("workspace runtime migration must be safely recovered before rollback")
                    if binding.fields.get("current_template_id") == template_id:
                        if (binding.fields.get("target_template_id") == rollback_target_id
                                and binding.fields.get("state") in {"pending_restart", "migration_required"}):
                            continue
                        if not (_architectures(fields.get("architectures_json")) & _architectures(rollback.fields.get("architectures_json"))):
                            raise ValueError("runtime template rollback architecture is incompatible")
                        self._assign_binding(bindings, binding, rollback, now=now)
                    elif binding.fields.get("target_template_id") == template_id:
                        self._clear_target(bindings, binding)
                return _record(row)

            expected_state = "draft" if target_state == "canary" else "canary"
            if workspace_ids is not None and fields.get("rollout_state") == "canary" and fields.get("canary_percent") == 0:
                # A targeted replay is a no-op, never a means to enlarge the
                # cohort. Already adopted members count as originally selected.
                self._verified(row)
                current = _list_all(bindings, filters=(DataFilter("current_template_id", "eq", template_id),))
                pending = _list_all(bindings, filters=(DataFilter("target_template_id", "eq", template_id),))
                assigned = {str(item.fields.get("workspace_id")) for item in (*current, *pending)}
                if assigned != set(workspace_ids) or fields.get("rollback_target_id") != rollback_target_id:
                    raise ValueError("targeted canary replay differs")
                return _record(row)
            if fields.get("rollout_state") != expected_state:
                raise ValueError(f"only a {expected_state} template can enter {target_state}")
            self._verified(row)
            same_name = _list_all(
                templates,
                filters=(DataFilter("name", "eq", fields.get("name")),),
                ordering=(DataSort("version"), DataSort("id")),
            )
            release_version = fields.get("version")
            if type(release_version) is not int:
                raise ValueError("runtime template version 无效")
            lower = tuple(item for item in same_name if item.fields.get("version", release_version) < release_version)
            if rollback is None:
                other_ids = tuple(str(item.key.id) for item in same_name if item.key != row.key)
                referenced = ()
                if other_ids:
                    referenced = _list_all(workspaces, filters=(
                        DataFilter("deleted_at", "is_null", True),
                        DataFilter("runtime_template_version_id", "in", other_ids),
                    ))
                if lower or referenced:
                    raise ValueError("runtime template rollback target is required")
            targeted = ()
            if workspace_ids is not None:
                if target_state != "canary" or canary_percent != 0 or not workspace_ids or eligible_pools is None:
                    raise ValueError("targeted canary rollout fields are invalid")
                targeted = self._targeted_candidates(workspaces, bindings, templates, row,
                    workspace_ids=workspace_ids, eligible_pools=eligible_pools)
            if target_state == "active":
                for active in same_name:
                    if active.key != row.key and active.fields.get("rollout_state") == "active":
                        templates.update(
                            active.key,
                            UpdateRecord({"rollout_state": "deprecated"}),
                            expected_version=_version(active, "runtime template"),
                        )
            row = templates.update(
                row.key,
                UpdateRecord({
                    "rollout_state": target_state,
                    "canary_percent": canary_percent if target_state == "canary" else 0,
                    "rollback_target_id": str(rollback.key.id) if rollback is not None else None,
                    "published_at": fields.get("published_at") or now,
                }),
                expected_version=_version(row, "runtime template"),
            )
            if workspace_ids is not None:
                for workspace, binding in targeted:
                    # Lock/check the observed workspace state version in the same
                    # transaction. A concurrent start/delete cannot silently
                    # turn a stopped-only assignment into an ineligible one.
                    workspaces.update(workspace.key, UpdateRecord({
                        "runtime_template_version_id": workspace.fields["runtime_template_version_id"],
                    }), expected_version=_version(workspace, "workspace"))
                    self._assign_binding(bindings, binding, row, now=now)
                return _record(row)
            source_ids = tuple(str(item.key.id) for item in lower)
            if source_ids:
                workspace_filters = [
                    DataFilter("deleted_at", "is_null", True),
                    DataFilter("runtime_template_version_id", "in", source_ids),
                ]
                if target_state == "canary":
                    workspace_filters.append(DataFilter("state", "in", ("stopped", "dormant")))
                candidates = _list_all(workspaces, filters=tuple(workspace_filters))
                candidate_ids = tuple(str(item.key.id) for item in candidates)
                if candidate_ids:
                    for binding in _list_all(bindings, filters=(
                        DataFilter("workspace_id", "in", candidate_ids),
                        DataFilter("current_template_id", "in", source_ids),
                    )):
                        workspace_id = str(binding.fields.get("workspace_id"))
                        existing_target = binding.fields.get("target_template_id")
                        if existing_target not in {None, template_id}:
                            continue
                        if target_state == "canary" and not canary_selected(
                            template_id, workspace_id, canary_percent
                        ):
                            continue
                        self._assign_binding(bindings, binding, row, now=now, preserve_error=True)
            return _record(row)

    @staticmethod
    def _startable(template: RecordDTO) -> None:
        if template.fields.get("rollout_state") not in {"canary", "active", "deprecated"}:
            raise ValueError("workspace Runtime template is blocked")
        if template.fields.get("vulnerability_state") != "clean" or template.fields.get("verified_at") is None:
            raise ValueError("workspace Runtime template verification is incomplete")

    def start_candidates(self, workspace: Mapping[str, object], operation: Mapping[str, object],
                         pool_architectures: tuple[str, ...]) -> dict[str, object] | None:
        """读取同一版本的可验证架构候选和资源，供宿主只读容量预选。"""
        from .environment import EnvironmentRepository
        environments = EnvironmentRepository(self.__data)
        head = environments.read()
        if not head.get("active_revision_id"):
            return None
        requested = operation.get("request_json") or {}
        frozen = operation.get("env_revision_id")
        revision = frozen or requested.get("environment_revision") or head["active_revision_id"]
        environment = environments._resolve(self.__data, revision)
        by_arch = {target.arch: target for target in environment.targets}
        arches = tuple(_ARCH_ALIASES.get(architecture, architecture) for architecture in pool_architectures)
        if frozen:
            arches = (operation.get("arch"),)
        candidates = []
        for architecture in arches:
            target = by_arch.get(architecture)
            if target is None:
                continue
            candidates.append({"architecture": architecture, "image_digest": environments._target_digest(self.__data, target)})
        resources = environment.resources
        disk = (workspace.get("volume_capacity_bytes") if requested.get("storage_recovery") else resources.disk_bytes)
        if not candidates or type(disk) is not int or disk < 1:
            raise ValueError("工作区架构或磁盘容量不可用")
        return {"candidates": candidates, "cpu_millicores": resources.cpu_millicores,
                "memory_bytes": resources.memory_bytes, "disk_bytes": disk}

    def resolve_for_start(
        self, workspace_id: str, *, operation_id: str | None = None,
        pool_architectures: tuple[str, ...] = (), placement_architecture: str | None = None,
        preferred_digest: str | None = None,
    ) -> dict[str, object]:
        """按已有卷的主机架构或可用池架构固定本次启动输入。"""
        with self.__data.transaction() as transaction:
            workspaces = transaction.repository("Workspace")
            workspace = workspaces.get(key=RecordKey(workspace_id))
            if workspace is None or workspace.fields.get("deleted_at") is not None:
                raise LookupError("workspace is unavailable")
            templates = transaction.repository("WorkspaceRuntimeTemplateVersion")
            bindings = transaction.repository("WorkspaceImageBinding")
            binding = _one(bindings, DataFilter("workspace_id", "eq", workspace_id))
            if binding is None:
                current_id = str(workspace.fields.get("runtime_template_version_id"))
                current = templates.get(key=RecordKey(current_id))
                if current is None:
                    raise LookupError("workspace Runtime template is unavailable")
                binding = bindings.create(CreateRecord({
                    "workspace_id": workspace_id,
                    "current_template_id": current_id,
                    "target_template_id": None,
                    "state": "current",
                    "current_config_schema_version": current.fields.get("config_schema_version"),
                    "current_volume_schema_version": current.fields.get("volume_schema_version"),
                    "target_assigned_at": None,
                    "upgrade_deadline": None,
                    "last_error_code": "",
                }), idempotency_key=f"workspace-image-binding:{workspace_id}")
            target_id = binding.fields.get("target_template_id")
            current = templates.get(key=RecordKey(str(binding.fields.get("current_template_id"))))
            if current is None:
                raise LookupError("workspace current Runtime template is unavailable")
            if str(workspace.fields.get("runtime_template_version_id")) != str(current.key.id):
                raise ValueError("workspace runtime image binding differs")
            from .environment import EnvironmentRepository, _head
            head = _head(transaction.repository("WorkspaceEnvHead"))
            if head and head.fields.get("active_revision_id"):
                if binding.fields.get("state") in {"migrating", "upgrade_failed"}:
                    raise ValueError("工作区迁移尚未完成")
                operations = transaction.repository("WorkspaceOperation")
                operation = operations.get(key=RecordKey(operation_id)) if operation_id else None
                if (not operation or operation.fields.get("workspace_id") != workspace_id
                        or operation.fields.get("kind") != "start" or operation.fields.get("state") != "running"):
                    raise ValueError("工作区启动操作不存在或不再有效")
                frozen_revision = operation.fields.get("env_revision_id")
                requested = operation.fields.get("request_json") or {}
                revision_id = frozen_revision or requested.get("environment_revision") or head.fields["active_revision_id"]
                recovery = requested.get("storage_recovery") is True
                environment = EnvironmentRepository._resolve(transaction, revision_id)
                preferred = _ARCH_ALIASES.get(placement_architecture, placement_architecture)
                pool_arches = _architectures(pool_architectures)
                if preferred is not None and preferred not in pool_arches:
                    raise ValueError("工作区已有数据所在架构不再属于资源池")
                candidates = {t.arch: t for t in environment.targets if t.arch in pool_arches}
                if frozen_revision:
                    architecture = operation.fields.get("arch")
                    if preferred is not None and architecture != preferred:
                        raise ValueError("已固定启动架构与实际数据卷位置不一致")
                elif preferred is not None:
                    architecture = preferred
                else:
                    current_arches = _architectures(current.fields["architectures_json"])
                    ordered = tuple(_ARCH_ALIASES.get(a, a) for a in pool_architectures)
                    architecture = next((a for a in ordered if a in candidates and a in current_arches), None)
                    architecture = architecture or next((a for a in ordered if a in candidates), None)
                selected = candidates.get(architecture)
                if selected is None:
                    raise ValueError("当前架构没有可用的工作区镜像")
                if frozen_revision and operation.fields.get("artifact_id") != selected.artifact_id:
                    raise ValueError("已固定启动镜像与版本不一致")
                target = templates.get(key=RecordKey(selected.artifact_id))
                if not target or target.fields["image_digest"] != EnvironmentRepository._target_digest(transaction, selected):
                    raise ValueError("工作区镜像摘要不匹配")
                if preferred_digest is not None and target.fields["image_digest"] != preferred_digest:
                    raise ValueError("工作区架构预选期间环境版本已变化")
                self._startable(target)
                if (target.fields["volume_schema_version"] != binding.fields["current_volume_schema_version"]
                        or target.fields["config_schema_version"] != binding.fields["current_config_schema_version"]):
                    raise ValueError("工作区需要先迁移数据")
                reservations = transaction.repository("WorkspaceReservation")
                reservation = _one(reservations, DataFilter("workspace_id", "eq", workspace_id))
                resources = environment.resources
                if not reservation or (not recovery and reservation.fields["disk_bytes"] != resources.disk_bytes):
                    raise ValueError("磁盘配额尚未同步")
                physical_capacity = workspace.fields.get("volume_capacity_bytes") or reservation.fields["disk_bytes"]
                if recovery and (type(physical_capacity) is not int or physical_capacity < 1
                                 or workspace.fields.get("storage_recovery_mode") is not True):
                    raise ValueError("工作区恢复模式与实际卷容量不一致")
                snapshot = {"cpu_millicores": resources.cpu_millicores, "memory_bytes": resources.memory_bytes,
                            "disk_bytes": physical_capacity if recovery else resources.disk_bytes,
                            "desired_disk_bytes": resources.disk_bytes,
                            "storage_recovery": recovery, "idle_timeout_seconds": resources.idle_timeout_seconds}
                if frozen_revision:
                    if operation.fields.get("resource_snapshot_json") != snapshot:
                        raise ValueError("已固定启动资源与环境版本不一致")
                else:
                    operations.update(operation.key, UpdateRecord({
                        "env_revision_id": str(revision_id), "artifact_id": selected.artifact_id,
                        "arch": architecture, "resource_snapshot_json": snapshot,
                    }), expected_version=operation.version)
                if (reservation.fields["cpu_millicores"] != resources.cpu_millicores
                        or reservation.fields["memory_bytes"] != resources.memory_bytes):
                    reservations.update(reservation.key, UpdateRecord({
                        "cpu_millicores": resources.cpu_millicores, "memory_bytes": resources.memory_bytes,
                    }), expected_version=reservation.version)
                if (binding.fields.get("pending_revision_id") != revision_id
                        or binding.fields.get("target_template_id") != selected.artifact_id):
                    bindings.update(binding.key, UpdateRecord({
                        "target_template_id": selected.artifact_id, "pending_revision_id": str(revision_id),
                        "upgrade_deadline": None, "last_error_code": "",
                    }), expected_version=binding.version)
                return _record(target)
            forced_rollback = current.fields.get("rollout_state") == "blocked"
            if forced_rollback:
                # Recover a stale/missing assignment left by a prior block.
                # Only the recorded, valid rollback may replace a blocked current.
                rollback = self._rollback(templates, target_id=current.fields.get("rollback_target_id"), current=current)
                if rollback is None:
                    raise ValueError("blocked Runtime template has no verified rollback")
                if binding.fields.get("state") in {"migrating", "upgrade_failed"}:
                    raise ValueError("workspace Runtime migration must be safely recovered before rollback")
                target_id = str(rollback.key.id)
            elif target_id is not None:
                pending = templates.get(key=RecordKey(str(target_id)))
                if pending is None:
                    raise LookupError("workspace target Runtime template is unavailable")
                if pending.fields.get("rollout_state") == "blocked":
                    if binding.fields.get("state") in {"migrating", "upgrade_failed"}:
                        raise ValueError("workspace Runtime migration must be safely recovered before start")
                    self._startable(current)
                    binding = self._clear_target(bindings, binding)
                    target_id = None
            if target_id is not None:
                target = templates.get(key=RecordKey(str(target_id)))
                if target is None:
                    raise LookupError("workspace target Runtime template is unavailable")
                current = templates.get(
                    key=RecordKey(str(binding.fields.get("current_template_id")))
                )
                if current is None:
                    raise LookupError("workspace current Runtime template is unavailable")
                active = _list_all(
                    templates,
                    filters=(
                        DataFilter("name", "eq", target.fields.get("name")),
                        DataFilter("rollout_state", "eq", "active"),
                    ),
                    ordering=(DataSort("version", "desc"), DataSort("id")),
                )
                latest = active[0] if active else None
                if (
                    not forced_rollback
                    and
                    latest is not None
                    and type(latest.fields.get("version")) is int
                    and type(target.fields.get("version")) is int
                    and latest.fields["version"] > target.fields["version"]
                    and binding.fields.get("current_config_schema_version")
                    == latest.fields.get("config_schema_version")
                    and binding.fields.get("current_volume_schema_version")
                    == latest.fields.get("volume_schema_version")
                ):
                    target = latest
                if forced_rollback and not (
                    _architectures(current.fields.get("architectures_json"))
                    & _architectures(target.fields.get("architectures_json"))
                ):
                    raise ValueError("runtime template rollback architecture is incompatible")
                current_config = binding.fields.get("current_config_schema_version")
                current_volume = binding.fields.get("current_volume_schema_version")
                if (
                    current_config != target.fields.get("config_schema_version")
                    or current_volume != target.fields.get("volume_schema_version")
                ):
                    bindings.update(
                        binding.key,
                        UpdateRecord({
                            "state": "migration_required",
                            "last_error_code": "runtime_schema_migration_required",
                        }),
                        expected_version=_version(binding, "image binding"),
                    )
                    raise ValueError("workspace Runtime template migration is required")
                self._startable(target)
                bindings.update(
                    binding.key,
                    UpdateRecord({
                        "current_template_id": str(target.key.id),
                        "target_template_id": None,
                        "state": "current",
                        "current_config_schema_version": target.fields.get("config_schema_version"),
                        "current_volume_schema_version": target.fields.get("volume_schema_version"),
                        "target_assigned_at": None,
                        "upgrade_deadline": None,
                        "last_error_code": "",
                    }),
                    expected_version=_version(binding, "image binding"),
                )
                workspaces.update(
                    workspace.key,
                    UpdateRecord({"runtime_template_version_id": str(target.key.id)}),
                    expected_version=_version(workspace, "workspace"),
                )
                current = target
            else:
                current = templates.get(key=RecordKey(str(binding.fields.get("current_template_id"))))
                if current is None:
                    raise LookupError("workspace Runtime template is unavailable")
                self._startable(current)
                active = _list_all(
                    templates,
                    filters=(
                        DataFilter("name", "eq", current.fields.get("name")),
                        DataFilter("rollout_state", "eq", "active"),
                    ),
                    ordering=(DataSort("version", "desc"), DataSort("id")),
                )
                latest = active[0] if active else None
                if (
                    current.fields.get("rollout_state") == "deprecated"
                    and latest is not None
                    and type(latest.fields.get("version")) is int
                    and type(current.fields.get("version")) is int
                    and latest.fields["version"] > current.fields["version"]
                    and binding.fields.get("current_config_schema_version")
                    == latest.fields.get("config_schema_version")
                    and binding.fields.get("current_volume_schema_version")
                    == latest.fields.get("volume_schema_version")
                ):
                    self._startable(latest)
                    bindings.update(
                        binding.key,
                        UpdateRecord({
                            "current_template_id": str(latest.key.id),
                            "target_template_id": None,
                            "state": "current",
                            "current_config_schema_version": latest.fields.get(
                                "config_schema_version"
                            ),
                            "current_volume_schema_version": latest.fields.get(
                                "volume_schema_version"
                            ),
                            "target_assigned_at": None,
                            "upgrade_deadline": None,
                            "last_error_code": "",
                        }),
                        expected_version=_version(binding, "image binding"),
                    )
                    workspaces.update(
                        workspace.key,
                        UpdateRecord({
                            "runtime_template_version_id": str(latest.key.id)
                        }),
                        expected_version=_version(workspace, "workspace"),
                    )
                    current = latest
            return _record(current)


__all__ = ["WorkspaceImageRolloutRepository"]
