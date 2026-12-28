"""工作区运行时操作仓储：为启动、停止与续期汇聚持久事实并同步运行时绑定。

启动路径固定环境版本、资源快照与 Git 绑定，停止路径把绑定检查点写回操作结果，
续期路径按同步时间挑选待刷新绑定；所有写入都以乐观版本或幂等键约束并发。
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
    """把无关联的 RecordDTO 摊平为普通字典，并保留乐观版本字段。

    Args:
        value: 数据网关返回的记录 DTO。

    Returns:
        含 id 与全部业务字段的字典；DTO 带版本号时写入 sync_version 或 version。

    Raises:
        ValueError: DTO 类型不精确或携带关联数据时抛出。
    """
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
    """读取记录的正整数乐观版本号。

    Args:
        value: 数据网关返回的记录 DTO。
        field: 用于错误信息的字段描述。

    Returns:
        记录的版本号。

    Raises:
        ValueError: 版本号不是正整数时抛出。
    """
    if type(value.version) is not int or value.version < 1:
        raise ValueError(f"{field} version 无效")
    return value.version


def _one(repository, *filters: DataFilter) -> RecordDTO | None:
    """按过滤条件取唯一一条记录，响应形状异常时直接失败。

    Args:
        repository: 数据网关仓储对象。
        filters: 过滤条件集合。

    Returns:
        唯一匹配的记录；无匹配时返回 None。

    Raises:
        ValueError: 分页响应形状不合法或匹配到多条记录时抛出。
    """
    page = repository.list(DataQuery(
        filters=tuple(filters), ordering=(DataSort("id"),), page=1, page_size=1,
    ))
    if type(page) is not PageDTO or page.total != len(page.records) or page.total > 1:
        raise ValueError("workspace runtime operation 单项响应无效")
    return page.records[0] if page.records else None


class WorkspaceRuntimeOperationRepository:
    """工作区运行时操作仓储：为启动、停止与续期提供持久事实与绑定写入。"""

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

    def facts(self, *, workspace_id: str, operation_id: str, kind: str) -> tuple[dict[str, object], dict[str, object]]:
        """读取工作区与操作记录，校验操作归属该工作区且种类与期望一致。

        Args:
            workspace_id: 工作区标识。
            operation_id: 操作标识。
            kind: 期望的操作种类。

        Returns:
            二元组：工作区记录字典与操作记录字典。

        Raises:
            LookupError: 工作区或操作不可用，或操作不属于该工作区时抛出。
            TypeError: 操作种类与期望不一致时抛出。
        """
        workspace = self.__data.repository("Workspace").get(key=RecordKey(workspace_id))
        operation = self.__data.repository("WorkspaceOperation").get(key=RecordKey(operation_id))
        if workspace is None or operation is None or operation.fields.get("workspace_id") != workspace_id:
            raise LookupError("workspace runtime facts are unavailable")
        if operation.fields.get("kind") != kind:
            raise TypeError("workspace operation kind differs")
        return _record(workspace), _record(operation)

    def binding(self, workspace_id: str) -> dict[str, object] | None:
        """读取工作区当前的运行时绑定行。

        Args:
            workspace_id: 工作区标识。

        Returns:
            绑定记录字典；尚无绑定时返回 None。

        Raises:
            ValueError: 分页响应形状不合法时抛出。
        """
        row = _one(
            self.__data.repository("WorkspaceRuntimeBinding"),
            DataFilter("workspace_id", "eq", workspace_id),
        )
        return _record(row) if row is not None else None

    def start_target(self, workspace_id: str, binding: Mapping[str, object] | None) -> str | None:
        """解析启动操作的目标标识，区分「仅创建资源」与「需要真正启动」两种目标。

        Args:
            workspace_id: 工作区标识。
            binding: 现有运行时绑定；为 None 时回落到预留记录取操作标识。

        Returns:
            需要执行启动时返回 start 操作标识；目标只是创建时返回 None。

        Raises:
            LookupError: 预留记录不可用时抛出。
            ValueError: 操作归属不符、种类非法或启动目标无法唯一解析时抛出。
        """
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
        """读取工作区最近一次失败操作的种类，用于区分失败原因分支。

        Args:
            workspace_id: 工作区标识。

        Returns:
            最近失败操作的种类；无失败操作时返回 None。

        Raises:
            ValueError: 分页响应形状不合法或种类不在允许集合内时抛出。
        """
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
        """判断是否存在可续跑的启动绑定：同操作、同资源池且已持有租约与放置。

        Args:
            workspace: 工作区字段映射。
            operation: 启动操作字段映射。

        Returns:
            存在可续跑的绑定返回 True，否则返回 False。

        Raises:
            ValueError: 分页响应形状不合法时抛出。
        """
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
        """读取固定启动输入，避免重试期间混用新环境版本。

        Args:
            workspace: 工作区字段映射。
            operation_id: 启动操作标识；提供时以该操作冻结的环境版本与资源快照为准。

        Returns:
            含构建摘要、资源快照、运行时模板、预留、Git 绑定与推理提供方的字典。

        Raises:
            ValueError: 操作归属不符或推理提供方响应不合法时抛出。
            LookupError: 模板、预留或 Git 绑定不可用时抛出。
        """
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
            # 这些字段在插件模型的访问契约中已显式声明。
            # 不要请求未声明的排序，也不要把权限失败静默成空的 AI 目录。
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
        """读取工作区当前生效的 Git 绑定行。

        Args:
            workspace: 工作区字段映射。

        Returns:
            Git 绑定记录字典。

        Raises:
            LookupError: 绑定不可用时抛出。
            ValueError: 分页响应形状不合法时抛出。
        """
        git = _one(
            self.__data.repository("WorkspaceGitBinding"),
            DataFilter("workspace_id", "eq", workspace["id"]),
            DataFilter("project_id", "eq", workspace["project_id"]),
        )
        if git is None:
            raise LookupError("Workspace Git binding is unavailable")
        return _record(git)

    def begin_git_key_cleanup(self, workspace: Mapping[str, object]) -> dict[str, object]:
        """先封住绑定写入，再返回必须回收的材料位置。

        已处于 revoking / revoked 时不再改写状态；pending / revoking / revoked
        状态下补齐缺失的私钥与 known-hosts 引用位置，使回收动作可重试且不重复。

        Args:
            workspace: 工作区字段映射。

        Returns:
            更新后的 Git 绑定记录字典；无需变更时返回原记录。

        Raises:
            LookupError: 绑定不可用时抛出。
            ValueError: 部署密钥状态非法或乐观版本冲突时抛出。
        """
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
        """返回启动时需要重放的受信扩展事实，不包含下载 URL 或密钥内容。

        Args:
            workspace: 工作区字段映射。

        Returns:
            以 sources、policies、installations 为键的分组记录元组字典。

        Raises:
            ValueError: 任一分组分页响应不合法或超过条数上限时抛出。
        """
        def rows(model: str, *filters: DataFilter) -> tuple[dict[str, object], ...]:
            """读取单页（上限 500 条）分组记录，响应不合法时抛错。"""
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
        """收集部署密钥迁移所需事实：绑定代次、当前密钥状态与待撤销的历史凭据授权。

        Args:
            workspace_id: 工作区标识。
            project_id: 项目标识。

        Returns:
            含绑定标识与版本、部署密钥状态以及历史凭据授权元组的字典。

        Raises:
            LookupError: 生效中的 Git 绑定不可用时抛出。
            ValueError: 分页不完整、总数漂移或历史授权字段非法时抛出。
        """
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
        """按乐观版本撤销历史凭据授权，并记录迁移到 SSH 部署密钥的原因。

        Args:
            grant_id: 凭据授权标识。
            expected_version: 期望的授权版本号。
            now: 撤销时刻。

        Raises:
            ValueError: 版本不匹配或更新结果未体现撤销时刻时抛出。
        """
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
        """把部署密钥状态从 active 推进到 verified；已是 verified 时幂等返回。

        Args:
            binding_id: 绑定标识，用于校验绑定身份未变。
            workspace_id: 工作区标识。
            expected_version: 期望的绑定版本号。

        Raises:
            LookupError: 绑定行消失时抛出。
            ValueError: 绑定身份或版本变化、状态不是 active 时抛出。
        """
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
        """在事务内确认启动仍是当前意图，并写入或更新运行时绑定行。

        Args:
            workspace: 工作区字段映射。
            operation: 启动操作字段映射。
            pool: 资源池字段映射。
            summary: 控制面返回的租约与放置摘要。
            now: 同步时刻。

        Returns:
            写入后的绑定记录字典。

        Raises:
            ValueError: 启动已不是当前意图，或绑定被另一条存活绑定占用时抛出。
        """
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
        """把停止绑定检查点写入操作结果；已存在检查点时原样返回而不覆盖。

        Args:
            operation_id: 操作标识。
            checkpoint: 停止绑定检查点。

        Returns:
            生效的停止绑定检查点字典。

        Raises:
            LookupError: 操作不可用时抛出。
            ValueError: 已有检查点不是映射结构时抛出。
        """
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
        """读取租约续期所需的工作区与运行时绑定记录。

        Args:
            workspace_id: 工作区标识。

        Returns:
            二元组：工作区记录字典与绑定记录字典。

        Raises:
            LookupError: 工作区或绑定不可用时抛出。
        """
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
        """在事务内推进绑定的同步时间，表示一次租约续期成功。

        Args:
            workspace_id: 工作区标识。
            lease_id: 期望的租约标识。
            placement_version: 期望的放置版本。
            expected_version: 期望的绑定版本号。
            now: 同步时刻。

        Returns:
            绑定已更新返回 True；当前版本落后于期望值时返回 False。

        Raises:
            LookupError: 绑定消失时抛出。
            ValueError: 绑定状态、租约或放置版本不匹配时抛出。
        """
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
        """挑选待续期的活跃绑定，按同步时间从旧到新排序并受上限约束。

        Args:
            limit: 本次返回的绑定数量上限。

        Returns:
            待续期任务字典元组；无候选时为空元组。

        Raises:
            ValueError: 工作区或绑定的分页响应不合法、总数超限时抛出。
        """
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
