"""工作区运行时镜像灰度发布仓储：管理模板版本状态机与镜像绑定升级。

模板以 draft → canary → active → deprecated 推进，可被 blocked 并强制回滚；
每次状态迁移都在同一事务内以 CAS 更新绑定，schema 版本不兼容时标记需迁移。
"""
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


# 分页页大小、单次查询硬上限，以及外部架构名到内部架构名的别名映射。
_PAGE_SIZE = 500
_HARD_LIMIT = 10_000
_ARCH_ALIASES = {"amd64": "x86_64", "aarch64": "arm64", "loong64": "loongarch64"}


def _architectures(value) -> set[str]:
    """把架构列表规范化为内部架构名集合。

    Args:
        value: 架构名列表或元组。

    Returns:
        规范化后的架构名集合。

    Raises:
        ValueError: 类型不符、为空或含不支持的架构名时抛出。
    """
    if type(value) not in {list, tuple} or not value or any(type(item) is not str for item in value):
        raise ValueError("runtime template architectures are invalid")
    result = {_ARCH_ALIASES.get(item, item) for item in value}
    if not result <= {"x86_64", "arm64", "loongarch64"}:
        raise ValueError("runtime template architectures are invalid")
    return result


def _record(value: RecordDTO) -> dict[str, object]:
    """把无关联的 RecordDTO 摊平为普通字典，并把版本号写成 repository_version。

    Args:
        value: 数据网关返回的记录 DTO。

    Returns:
        含 id 与全部业务字段的字典。

    Raises:
        ValueError: DTO 类型不精确或携带关联数据时抛出。
    """
    if type(value) is not RecordDTO or value.relations:
        raise ValueError("workspace image rollout 响应无效")
    result = dict(value.fields)
    result["id"] = str(value.key.id)
    if value.version is not None:
        result["repository_version"] = value.version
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
        raise ValueError(f"{field} repository version 无效")
    return value.version


def _records(page: PageDTO) -> tuple[RecordDTO, ...]:
    """校验分页响应自洽且未超硬上限，并返回其中记录。

    Args:
        page: 数据网关返回的分页响应。

    Returns:
        记录元组。

    Raises:
        ValueError: 响应类型不符、总数不自洽或超出硬上限时抛出。
    """
    if type(page) is not PageDTO or page.total < len(page.records) or page.total > _HARD_LIMIT:
        raise ValueError("workspace image rollout 查询响应无效")
    return page.records


def _list_all(repository, *, filters=(), ordering=(DataSort("id"),)) -> tuple[RecordDTO, ...]:
    """按页翻完全部匹配记录，分页无进展时立即失败。

    Args:
        repository: 数据网关仓储对象。
        filters: 过滤条件集合。
        ordering: 排序条件集合。

    Returns:
        全部匹配记录的元组。

    Raises:
        ValueError: 分页无进展或累计条数超硬上限时抛出。
    """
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
    """按过滤条件取唯一一条记录，响应形状异常时直接失败。

    Args:
        repository: 数据网关仓储对象。
        filters: 过滤条件集合。

    Returns:
        唯一匹配的记录；无匹配时返回 None。

    Raises:
        ValueError: 响应形状不合法或匹配到多条记录时抛出。
    """
    page = repository.list(DataQuery(
        filters=tuple(filters), ordering=(DataSort("id"),), page=1, page_size=1,
    ))
    rows = _records(page)
    if page.total != len(rows) or len(rows) > 1:
        raise ValueError("workspace image rollout 单项响应无效")
    return rows[0] if rows else None


class WorkspaceImageRolloutRepository:
    """工作区运行时镜像灰度发布仓储：模板状态机迁移与镜像绑定升级的唯一写入口。"""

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

    def list_releases(self) -> tuple[dict[str, object], ...]:
        """按版本降序列出全部运行时模板版本。

        Returns:
            模板版本记录字典元组。

        Raises:
            ValueError: 分页无进展或超出硬上限时抛出。
        """
        rows = _list_all(
            self.__data.repository("WorkspaceRuntimeTemplateVersion"),
            ordering=(DataSort("version", "desc"), DataSort("id")),
        )
        return tuple(_record(row) for row in rows)

    def get_release(self, template_id: str) -> dict[str, object] | None:
        """按标识读取单个运行时模板版本。

        Args:
            template_id: 模板版本标识。

        Returns:
            模板版本记录字典；不存在时返回 None。
        """
        row = self.__data.repository("WorkspaceRuntimeTemplateVersion").get(
            key=RecordKey(template_id)
        )
        return _record(row) if row is not None else None

    def list_release_history(self, name: str) -> tuple[dict[str, object], ...]:
        """按模板名称列出其全部历史版本，按版本降序排列。

        Args:
            name: 模板名称。

        Returns:
            模板版本记录字典元组。

        Raises:
            ValueError: 分页无进展或超出硬上限时抛出。
        """
        rows = _list_all(
            self.__data.repository("WorkspaceRuntimeTemplateVersion"),
            filters=(DataFilter("name", "eq", name),),
            ordering=(DataSort("version", "desc"), DataSort("id")),
        )
        return tuple(_record(row) for row in rows)

    def create_draft(self, release: Mapping[str, object]) -> dict[str, object]:
        """登记一个 draft 状态的模板版本，同名同版本重放时按证明哈希幂等。

        Args:
            release: 发布事实，含名称、版本、镜像摘要、架构、schema 版本与证明哈希等。

        Returns:
            新建或已存在的模板版本记录字典。

        Raises:
            ValueError: 同名同版本但证明哈希不同，或证明哈希已被其它版本占用时抛出。
        """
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
        """断言模板已通过完整校验：无漏洞、有校验时间、签名引用与证明哈希合规。

        Args:
            template: 模板版本记录。

        Raises:
            ValueError: 校验条件不完整或格式不合规时抛出。
        """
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
        """校验回滚目标：同名、状态可用、版本更低且本身已通过校验。

        Args:
            repository: 模板版本仓储。
            target_id: 回滚目标标识；为 None 时直接返回 None。
            current: 当前模板版本记录。

        Returns:
            回滚目标记录；未指定目标时返回 None。

        Raises:
            ValueError: 目标不存在、指向自身、名称或状态不符、版本不低于当前时抛出。
        """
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
        """清除镜像绑定上的目标版本，并把绑定恢复为 current 状态。

        Args:
            repository: 镜像绑定仓储。
            binding: 待清理的镜像绑定记录。

        Returns:
            更新后的绑定记录。

        Raises:
            ValueError: 绑定版本号非法时抛出。
        """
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
        """在任何写入之前校验全部指定工作区；并发安全由后续 CAS 兜底。

        Args:
            workspaces: 工作区仓储。
            bindings: 镜像绑定仓储。
            templates: 模板版本仓储。
            target: 目标模板版本记录。
            workspace_ids: 指定的工作区标识元组。
            eligible_pools: 资源池标识到其可用架构的映射。

        Returns:
            工作区与镜像绑定的二元组元组。

        Raises:
            ValueError: 工作区不可用或未停止、绑定不合资格、版本不更低、
                schema 版本需迁移或架构不兼容时抛出。
        """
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
        """把镜像绑定指向目标模板，schema 版本兼容时置 pending_restart，否则置需迁移。

        Args:
            repository: 镜像绑定仓储。
            binding: 待更新的镜像绑定记录。
            target: 目标模板版本记录。
            now: 目标分配时刻。
            preserve_error: 为真时不覆盖既有的错误码。

        Raises:
            ValueError: schema 版本字段不是整数时抛出。
        """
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
        """推进模板发布状态机：blocked 走强制回滚，canary/active 走灰度或全量发布。

        blocked 分支把当前绑定切到回滚目标、清除指向本版本的目标绑定；
        canary 分支支持定向灰度（指定工作区）与按比例灰度（由回调判定入选）；
        active 分支把同名旧 active 版本降级为 deprecated。

        Args:
            template_id: 模板版本标识。
            target_state: 目标状态，限 canary、active、blocked。
            canary_percent: 灰度比例，仅 canary 生效。
            rollback_target_id: 回滚目标标识。
            block_reason: 阻断原因，仅 blocked 生效。
            now: 当前时刻。
            canary_selected: 判定某工作区是否入选灰度的回调。
            workspace_ids: 定向灰度的工作区标识；None 表示按比例灰度。
            eligible_pools: 定向灰度时资源池到可用架构的映射。

        Returns:
            迁移后的模板版本记录字典。

        Raises:
            LookupError: 模板版本不可用时抛出。
            TypeError: blocked 迁移未给出回滚目标时抛出。
            ValueError: 回滚目标不合法、重放字段漂移、状态迁移不合前提、
                架构不兼容或 schema 版本需要迁移时抛出。
        """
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
                # 定向灰度重放是空操作，绝不作为扩大灰度批次的手段。
                # 已采纳该版本的成员视为最初就已入选。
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
                    # 在同一事务内以原值回写锁定并复核观测到的工作区状态版本，
                    # 防止并发的启动或删除把「仅限已停止」的指派悄悄变成不合资格的指派。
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
        """断言模板可用于启动：状态未被阻断，且漏洞扫描与校验均已通过。

        Args:
            template: 模板版本记录。

        Raises:
            ValueError: 状态为 blocked，或校验不完整时抛出。
        """
        if template.fields.get("rollout_state") not in {"canary", "active", "deprecated"}:
            raise ValueError("workspace Runtime template is blocked")
        if template.fields.get("vulnerability_state") != "clean" or template.fields.get("verified_at") is None:
            raise ValueError("workspace Runtime template verification is incomplete")

    def start_candidates(self, workspace: Mapping[str, object], operation: Mapping[str, object],
                         pool_architectures: tuple[str, ...]) -> dict[str, object] | None:
        """读取同一版本的可验证架构候选和资源，供宿主只读容量预选。

        Args:
            workspace: 工作区字段映射。
            operation: 启动操作字段映射。
            pool_architectures: 资源池可用架构元组。

        Returns:
            含架构候选与 CPU、内存、磁盘需求的字典；无生效环境版本时返回 None。

        Raises:
            ValueError: 无可用架构候选或磁盘容量非法时抛出。
        """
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
        """按已有卷的主机架构或可用池架构固定本次启动输入。

        存在生效环境版本时走「冻结启动」路径：把环境版本、镜像、架构与资源快照
        写回启动操作，并同步预留配额与镜像绑定；否则走传统的目标模板采纳路径，
        包括 blocked 强制回滚与 deprecated 自动追平到最新 active 版本。

        Args:
            workspace_id: 工作区标识。
            operation_id: 启动操作标识。
            pool_architectures: 资源池可用架构元组。
            placement_architecture: 放置阶段选定的架构，可选。
            preferred_digest: 预选阶段观测到的镜像摘要，用于检测环境版本变化。

        Returns:
            本次启动生效的模板版本记录字典。

        Raises:
            LookupError: 工作区、模板或绑定不可用时抛出。
            ValueError: 启动操作失效、架构或镜像摘要不一致、需要数据迁移、
                磁盘配额未同步或回滚架构不兼容时抛出。
        """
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
                # 恢复此前阻断遗留的过期或缺失指派。
                # 只有已记录且校验通过的回滚目标才能替换被阻断的当前版本。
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
