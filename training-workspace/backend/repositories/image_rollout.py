from __future__ import annotations

from datetime import datetime
from typing import Callable, Mapping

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


_PAGE_SIZE = 500
_HARD_LIMIT = 10_000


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
            or rollback.fields.get("vulnerability_state") != "clean"
            or rollback.fields.get("rollout_state") not in {"active", "deprecated"}
            or type(current_version) is not int
            or type(rollback.fields.get("version")) is not int
            or rollback.fields["version"] >= current_version
        ):
            raise ValueError("runtime template rollback target is invalid")
        return rollback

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
    ) -> dict[str, object]:
        with self.__data.transaction() as transaction:
            templates = transaction.repository("WorkspaceRuntimeTemplateVersion")
            row = templates.get(key=RecordKey(template_id))
            if row is None:
                raise LookupError("runtime template is unavailable")
            fields = row.fields
            rollback = self._rollback(
                templates, target_id=rollback_target_id, current=row
            )
            workspaces = transaction.repository("Workspace")
            bindings = transaction.repository("WorkspaceImageBinding")
            if target_state == "blocked":
                if rollback is None:
                    raise TypeError("blocked transition requires a rollback target")
                if fields.get("rollout_state") not in {"canary", "active", "deprecated"}:
                    raise ValueError("runtime template cannot be blocked from its current state")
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
                candidates = _list_all(workspaces, filters=(
                    DataFilter("deleted_at", "is_null", True),
                    DataFilter("runtime_template_version_id", "eq", template_id),
                ))
                candidate_ids = tuple(str(item.key.id) for item in candidates)
                if candidate_ids:
                    for binding in _list_all(bindings, filters=(
                        DataFilter("workspace_id", "in", candidate_ids),
                        DataFilter("current_template_id", "eq", template_id),
                    )):
                        self._assign_binding(bindings, binding, rollback, now=now)
                return _record(row)

            expected_state = "draft" if target_state == "canary" else "canary"
            if fields.get("rollout_state") != expected_state:
                raise ValueError(f"only a {expected_state} template can enter {target_state}")
            if fields.get("vulnerability_state") != "clean" or fields.get("verified_at") is None:
                raise ValueError("runtime template verification is incomplete")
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

    def resolve_for_start(self, workspace_id: str) -> dict[str, object]:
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
