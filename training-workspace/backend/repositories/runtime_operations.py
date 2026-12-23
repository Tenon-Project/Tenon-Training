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
    if type(value) is not RecordDTO or value.relations:
        raise ValueError("workspace runtime operation 响应无效")
    result = dict(value.fields)
    result["id"] = str(value.key.id)
    if value.version is not None:
        if "sync_version" in value.fields:
            result["sync_version"] = value.version
        else:
            result["version"] = value.version
    return result


def _version(value: RecordDTO, field: str) -> int:
    if type(value.version) is not int or value.version < 1:
        raise ValueError(f"{field} version 无效")
    return value.version


def _one(repository, *filters: DataFilter) -> RecordDTO | None:
    page = repository.list(DataQuery(
        filters=tuple(filters), ordering=(DataSort("id"),), page=1, page_size=1,
    ))
    if type(page) is not PageDTO or page.total != len(page.records) or page.total > 1:
        raise ValueError("workspace runtime operation 单项响应无效")
    return page.records[0] if page.records else None


class WorkspaceRuntimeOperationRepository:
    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def facts(self, *, workspace_id: str, operation_id: str, kind: str) -> tuple[dict[str, object], dict[str, object]]:
        workspace = self.__data.repository("Workspace").get(key=RecordKey(workspace_id))
        operation = self.__data.repository("WorkspaceOperation").get(key=RecordKey(operation_id))
        if workspace is None or operation is None or operation.fields.get("workspace_id") != workspace_id:
            raise LookupError("workspace runtime facts are unavailable")
        if operation.fields.get("kind") != kind:
            raise TypeError("workspace operation kind differs")
        return _record(workspace), _record(operation)

    def binding(self, workspace_id: str) -> dict[str, object] | None:
        row = _one(
            self.__data.repository("WorkspaceRuntimeBinding"),
            DataFilter("workspace_id", "eq", workspace_id),
        )
        return _record(row) if row is not None else None

    def start_target(self, workspace_id: str, binding: Mapping[str, object] | None) -> str | None:
        operation_id = binding.get('runtime_operation_id') if binding is not None else None
        if operation_id is None:
            reservation = _one(self.__data.repository('WorkspaceReservation'), DataFilter('workspace_id', 'eq', workspace_id))
            if reservation is None:
                raise LookupError('runtime reservation is unavailable')
            operation_id = reservation.fields['operation_id']
        operation = self.__data.repository('WorkspaceOperation').get(key=RecordKey(str(operation_id)))
        if operation is None or operation.fields['workspace_id'] != workspace_id:
            raise ValueError('runtime start target scope differs')
        if operation.fields['kind'] == 'create':
            page = self.__data.repository('WorkspaceOperation').list(DataQuery(filters=(
                DataFilter('workspace_id', 'eq', workspace_id), DataFilter('kind', 'eq', 'start'),
            ), page_size=1, select=('kind',)))
            if type(page) is not PageDTO or page.total != 0 or page.records:
                raise ValueError('runtime start target is unresolved')
            return None
        if operation.fields['kind'] != 'start':
            raise ValueError('runtime start target is invalid')
        return operation.key.id

    def latest_failed_operation_kind(self, workspace_id: str) -> str | None:
        page = self.__data.repository("WorkspaceOperation").list(DataQuery(
            filters=(
                DataFilter("workspace_id", "eq", workspace_id),
                DataFilter("state", "eq", "failed"),
            ),
            ordering=(DataSort("updated_at", "desc"), DataSort("id", "desc")),
            page=1,
            page_size=1,
        ))
        if (
            type(page) is not PageDTO
            or page.total > 1000
            or len(page.records) > 1
            or (page.total > 0) != bool(page.records)
        ):
            raise ValueError("workspace failed operation query is invalid")
        if not page.records:
            return None
        kind = page.records[0].fields.get("kind")
        if kind not in {"create", "start", "stop", "delete"}:
            raise ValueError("workspace failed operation kind is invalid")
        return str(kind)

    def has_resumable_start_binding(
        self, *, workspace: Mapping[str, object], operation: Mapping[str, object]
    ) -> bool:
        row = _one(
            self.__data.repository("WorkspaceRuntimeBinding"),
            DataFilter("workspace_id", "eq", workspace["id"]),
            DataFilter("pool_id", "eq", workspace["runtime_pool_id"]),
            DataFilter("runtime_operation_id", "eq", operation["id"]),
            DataFilter("runtime_state", "in", ("acquiring", "active")),
            DataFilter("lease_id", "is_null", False),
            DataFilter("placement_id", "is_null", False),
        )
        return row is not None

    def runtime_spec_facts(self, workspace: Mapping[str, object], *, operation_id: str | None = None) -> dict[str, object]:
        """读取固定启动输入，避免重试期间混用新环境版本。"""
        operation = (self.__data.repository("WorkspaceOperation").get(key=RecordKey(operation_id))
                     if operation_id else None)
        if operation is not None and operation.fields.get("workspace_id") != workspace["id"]:
            raise ValueError("workspace runtime operation scope differs")
        frozen = operation.fields if operation is not None and operation.fields.get("env_revision_id") else {}
        template = self.__data.repository("WorkspaceRuntimeTemplateVersion").get(
            key=RecordKey(str(frozen.get("artifact_id") or workspace["runtime_template_version_id"]))
        )
        reservation = _one(
            self.__data.repository("WorkspaceReservation"),
            DataFilter("workspace_id", "eq", workspace["id"]),
        )
        git = _one(
            self.__data.repository("WorkspaceGitBinding"),
            DataFilter("workspace_id", "eq", workspace["id"]),
            DataFilter("project_id", "eq", workspace["project_id"]),
            DataFilter("state", "eq", "active"),
        )
        snapshot = dict(frozen.get("resource_snapshot_json") or {})
        if template is None or reservation is None or (git is None and not snapshot.get("storage_recovery")):
            raise LookupError("Workspace Runtime template, reservation or Git binding is unavailable")
        providers_page = self.__data.repository("WorkspaceInferenceProvider").list(DataQuery(
            filters=(DataFilter("state", "eq", "active"),),
            # These fields are explicitly declared in the plugin model's
            # access contract.  Do not request an undeclared ordering and do
            # not turn a permission failure into a silently empty AI catalog.
            ordering=(DataSort("created_at"), DataSort("id")), page=1, page_size=128,
        ))
        if (
            type(providers_page) is not PageDTO
            or providers_page.total != len(providers_page.records)
            or providers_page.total > 128
        ):
            raise ValueError("Workspace inference provider facts are invalid")
        providers = tuple(_record(item) for item in providers_page.records)
        built_digest = None
        if not template.fields.get("signature_ref"):
            from .environment import EnvironmentRepository
            environments = EnvironmentRepository(self.__data)
            if frozen:
                built_digest = environments.artifact_digest(str(template.key.id), frozen["arch"])
            else:
                built_digest = environments.published_digest(str(template.key.id), template.fields["architectures_json"])
        return {
            "built_digest": built_digest,
            "resource_snapshot": snapshot,
            "template": _record(template), "reservation": _record(reservation),
            "git": _record(git) if git is not None else {}, "inference_providers": providers,
        }

    def git_binding(self, workspace: Mapping[str, object]) -> dict[str, object]:
        git = _one(
            self.__data.repository("WorkspaceGitBinding"),
            DataFilter("workspace_id", "eq", workspace["id"]),
            DataFilter("project_id", "eq", workspace["project_id"]),
        )
        if git is None:
            raise LookupError("Workspace Git binding is unavailable")
        return _record(git)

    def begin_git_key_cleanup(self, workspace: Mapping[str, object]) -> dict[str, object]:
        """先封住绑定写入，再返回必须回收的材料位置。"""
        with self.__data.transaction() as transaction:
            bindings = transaction.repository('WorkspaceGitBinding')
            git = _one(bindings, DataFilter('workspace_id', 'eq', workspace['id']),
                DataFilter('project_id', 'eq', workspace['project_id']))
            if git is None:
                raise LookupError('Workspace Git binding is unavailable')
            state = git.fields['deploy_key_state']
            if state not in {'pending', 'active', 'verified', 'revoking', 'revoked'}:
                raise ValueError('Workspace Git key cleanup state is invalid')
            changes: dict[str, object] = {} if state in {'revoking', 'revoked'} else {'deploy_key_state': 'revoking'}
            if state in {'pending', 'revoking', 'revoked'}:
                prefix = f"plugin-secret://training-workspace/workspace-git/{workspace['id']}-{git.version}"
                for field, suffix in (('interactive_private_key_secret_ref', 'interactive'),
                    ('snapshot_private_key_secret_ref', 'snapshot'), ('ssh_known_hosts_secret_ref', 'known-hosts')):
                    if not git.fields.get(field):
                        changes[field] = prefix + '-' + suffix
            if not changes:
                return _record(git)
            updated = bindings.update(git.key, UpdateRecord(changes), expected_version=git.version)
        return _record(updated)

    def extension_runtime_facts(self, workspace: Mapping[str, object]) -> dict[str, tuple[dict[str, object], ...]]:
        """返回启动时需要重放的受信扩展事实，不包含下载 URL 或密钥内容。"""
        def rows(model: str, *filters: DataFilter) -> tuple[dict[str, object], ...]:
            page = self.__data.repository(model).list(DataQuery(
                filters=filters, ordering=(DataSort("id"),), page=1, page_size=500,
            ))
            if type(page) is not PageDTO or page.total != len(page.records) or page.total > 500:
                raise ValueError("Workspace extension runtime facts are invalid")
            return tuple(_record(item) for item in page.records)

        return {
            "sources": rows("WorkspaceExtensionSource", DataFilter("state", "eq", "active")),
            "policies": rows("WorkspaceExtensionPolicy", DataFilter("state", "eq", "active")),
            "installations": rows("WorkspaceExtensionInstallation", DataFilter("workspace_id", "eq", workspace["id"])),
        }

    def deploy_key_migration_facts(
        self,
        *,
        workspace_id: str,
        project_id: str,
    ) -> dict[str, object]:
        binding = _one(
            self.__data.repository("WorkspaceGitBinding"),
            DataFilter("workspace_id", "eq", workspace_id),
            DataFilter("project_id", "eq", project_id),
            DataFilter("state", "eq", "active"),
        )
        if binding is None:
            raise LookupError("Workspace Git binding is unavailable")
        grant_repository = self.__data.repository("WorkspaceCredentialGrant")
        grant_rows: list[RecordDTO] = []
        expected_total = None
        for page_number in range(1, 11):
            page = grant_repository.list(DataQuery(
                filters=(
                    DataFilter("workspace_id", "eq", workspace_id),
                    DataFilter("revoked_at", "is_null", True),
                ),
                ordering=(DataSort("id"),),
                page=page_number,
                page_size=100,
            ))
            if type(page) is not PageDTO or page.total > 1000:
                raise ValueError(
                    "legacy Workspace credential grant query is invalid"
                )
            if expected_total is None:
                expected_total = page.total
            elif page.total != expected_total:
                raise ValueError(
                    "legacy Workspace credential grant query changed"
                )
            grant_rows.extend(page.records)
            if len(grant_rows) >= page.total:
                break
        if expected_total is None or len(grant_rows) != expected_total:
            raise ValueError("legacy Workspace credential grant query is incomplete")
        grants = []
        for grant in grant_rows:
            fields = grant.fields
            provider_grant_id = fields.get("provider_grant_id")
            fencing_epoch = fields.get("fencing_epoch")
            if (
                type(provider_grant_id) is not str
                or not provider_grant_id
                or fields.get("project_id") != project_id
                or type(fencing_epoch) is not int
                or fencing_epoch < 1
            ):
                raise ValueError("legacy Workspace credential grant is invalid")
            grants.append({
                "id": str(grant.key.id),
                "version": _version(grant, "legacy credential grant"),
                "provider_grant_id": provider_grant_id,
                "fencing_epoch": fencing_epoch,
            })
        return {
            "binding_id": str(binding.key.id),
            "binding_version": _version(binding, "Git binding"),
            "deploy_key_state": str(
                binding.fields.get("deploy_key_state") or ""
            ),
            "legacy_grants": tuple(grants),
        }

    def mark_legacy_credential_revoked(
        self,
        *,
        grant_id: str,
        expected_version: int,
        now: datetime,
    ) -> None:
        updated = self.__data.repository("WorkspaceCredentialGrant").update(
            RecordKey(grant_id),
            UpdateRecord({
                "revoked_at": now,
                "revoke_reason": "migrated_to_ssh_deploy_key",
            }),
            expected_version=expected_version,
        )
        if (
            type(updated) is not RecordDTO
            or updated.fields.get("revoked_at") != now
        ):
            raise ValueError("legacy Workspace credential revoke update failed")

    def mark_deploy_key_verified(
        self,
        *,
        binding_id: str,
        workspace_id: str,
        expected_version: int,
    ) -> None:
        repository = self.__data.repository("WorkspaceGitBinding")
        row = _one(
            repository,
            DataFilter("workspace_id", "eq", workspace_id),
        )
        if row is None:
            raise LookupError("Workspace Git binding disappeared")
        if str(row.key.id) != binding_id:
            raise ValueError("Workspace Git binding identity changed")
        if row.fields.get("deploy_key_state") == "verified":
            return
        if (
            _version(row, "Git binding") != expected_version
            or row.fields.get("deploy_key_state") != "active"
        ):
            raise ValueError("Workspace Git binding changed during verification")
        updated = repository.update(
            row.key,
            UpdateRecord({"deploy_key_state": "verified"}),
            expected_version=expected_version,
        )
        if (
            type(updated) is not RecordDTO
            or updated.fields.get("deploy_key_state") != "verified"
        ):
            raise ValueError("Workspace deploy key verification update failed")

    def sync_binding(
        self,
        *,
        workspace: Mapping[str, object],
        operation: Mapping[str, object],
        pool: Mapping[str, object],
        summary: Mapping[str, object],
        now: datetime,
    ) -> dict[str, object]:
        workspace_id = str(workspace["id"])
        with self.__data.transaction() as transaction:
            operations = transaction.repository('WorkspaceOperation')
            current = operations.get(key=RecordKey(str(operation['id'])), select=('workspace_id', 'kind', 'state'))
            actual = transaction.repository('Workspace').get(key=RecordKey(workspace_id), select=('state', 'desired_state', 'runtime_pool_id'))
            if (
                current is None or current.fields != {'workspace_id': workspace_id, 'kind': 'start', 'state': 'running'}
                or actual is None or actual.fields != {'state': 'starting', 'desired_state': 'running', 'runtime_pool_id': workspace['runtime_pool_id']}
                or pool['id'] != workspace['runtime_pool_id'] or summary['workspace_id'] != workspace_id
            ):
                raise ValueError('workspace start binding is no longer current')
            operations.update(current.key, UpdateRecord({'state': 'running'}), expected_version=current.version)
            repository = transaction.repository("WorkspaceRuntimeBinding")
            row = _one(repository, DataFilter("workspace_id", "eq", workspace_id))
            if row is not None and row.fields['runtime_state'] in {'acquiring', 'active'} and (
                row.fields['runtime_operation_id'] != operation['id'] or row.fields['lease_id'] != summary['lease_id']
            ):
                raise ValueError('workspace start cannot replace a different live binding')
            values = {
                "workspace_id": workspace_id,
                "pool_id": workspace["runtime_pool_id"],
                "placement_id": summary["placement_id"],
                "lease_id": summary["lease_id"],
                "runtime_operation_id": operation["id"],
                "pool_name": pool["name"],
                "pool_target_kind": pool["target_kind"],
                "pool_storage_mode": pool["storage_mode"],
                "placement_version": summary["placement_version"],
                "runtime_state": summary["state"],
                "synced_at": now,
            }
            if row is None:
                row = repository.create(
                    CreateRecord(values),
                    idempotency_key=f"workspace-runtime-binding:{workspace_id}",
                )
            else:
                values.pop("workspace_id")
                row = repository.update(
                    row.key, UpdateRecord(values), expected_version=_version(row, "runtime binding")
                )
            return _record(row)

    def checkpoint_stop_binding(
        self,
        *,
        operation_id: str,
        checkpoint: Mapping[str, object],
    ) -> Mapping[str, object]:
        with self.__data.transaction() as transaction:
            operations = transaction.repository("WorkspaceOperation")
            row = operations.get(key=RecordKey(operation_id))
            if row is None:
                raise LookupError("workspace operation is unavailable")
            result = row.fields.get("result_json")
            current = dict(result) if isinstance(result, Mapping) else {}
            stored = current.get("runtime_stop_binding")
            if stored is not None:
                if not isinstance(stored, Mapping):
                    raise ValueError("runtime stop binding checkpoint invalid")
                return dict(stored)
            current["runtime_stop_binding"] = dict(checkpoint)
            operations.update(
                row.key,
                UpdateRecord({"result_json": current}),
                expected_version=_version(row, "operation"),
            )
            return dict(checkpoint)

    def renewal_facts(self, *, workspace_id: str) -> tuple[dict[str, object], dict[str, object]]:
        workspace = self.__data.repository("Workspace").get(key=RecordKey(workspace_id))
        binding = _one(
            self.__data.repository("WorkspaceRuntimeBinding"),
            DataFilter("workspace_id", "eq", workspace_id),
        )
        if workspace is None or binding is None:
            raise LookupError("workspace Runtime renewal binding is unavailable")
        return _record(workspace), _record(binding)

    def complete_renewal(
        self,
        *,
        workspace_id: str,
        lease_id: str,
        placement_version: int,
        expected_version: int,
        now: datetime,
    ) -> bool:
        with self.__data.transaction() as transaction:
            repository = transaction.repository("WorkspaceRuntimeBinding")
            row = _one(repository, DataFilter("workspace_id", "eq", workspace_id))
            if row is None:
                raise LookupError("workspace Runtime binding disappeared")
            current = _version(row, "runtime binding")
            if current > expected_version:
                return False
            if (
                current != expected_version
                or row.fields.get("runtime_state") != "active"
                or row.fields.get("lease_id") != lease_id
                or row.fields.get("placement_version") != placement_version
            ):
                raise ValueError("workspace Runtime binding changed")
            repository.update(
                row.key, UpdateRecord({"synced_at": now}), expected_version=current
            )
            return True

    def renewal_tasks(self, *, limit: int) -> tuple[dict[str, object], ...]:
        workspace_repository = self.__data.repository("Workspace")
        workspace_rows: list[RecordDTO] = []
        for page_number in (1, 2):
            page = workspace_repository.list(DataQuery(
                filters=(
                    DataFilter("state", "in", ("running", "idle")),
                    DataFilter("desired_state", "eq", "running"),
                ),
                ordering=(DataSort("id"),), page=page_number, page_size=500,
            ))
            if type(page) is not PageDTO or page.total > 1000:
                raise ValueError("workspace renewal workspace query invalid")
            workspace_rows.extend(page.records)
            if len(workspace_rows) >= page.total:
                break
        if len(workspace_rows) > 1000:
            raise ValueError("workspace renewal workspace query invalid")
        ids = tuple(str(row.key.id) for row in workspace_rows)
        if not ids:
            return ()
        binding_repository = self.__data.repository("WorkspaceRuntimeBinding")
        binding_rows: list[RecordDTO] = []
        binding_page_size = min(limit, 500)
        for page_number in (1, 2):
            if len(binding_rows) >= limit:
                break
            binding_page = binding_repository.list(DataQuery(
                filters=(
                    DataFilter("workspace_id", "in", ids),
                    DataFilter("runtime_state", "eq", "active"),
                    DataFilter("lease_id", "is_null", False),
                    DataFilter("placement_version", "gte", 1),
                ),
                ordering=(DataSort("synced_at"), DataSort("id")),
                page=page_number, page_size=binding_page_size,
            ))
            if type(binding_page) is not PageDTO or binding_page.total > 1000:
                raise ValueError("workspace renewal binding query invalid")
            binding_rows.extend(binding_page.records)
            if len(binding_rows) >= min(binding_page.total, limit):
                break
        result = []
        for row in binding_rows[:limit]:
            fields = row.fields
            result.append({
                "workspace_id": str(fields.get("workspace_id")),
                "lease_id": str(fields.get("lease_id")),
                "placement_version": fields.get("placement_version"),
                "binding_version": _version(row, "runtime binding"),
            })
        return tuple(result)


__all__ = ["WorkspaceRuntimeOperationRepository"]
