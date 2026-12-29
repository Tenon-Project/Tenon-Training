"""工作区生命周期仓储模块：定义工作区创建、启动、停止、删除操作的持久化实现与停止围栏校验。"""
from __future__ import annotations

from datetime import datetime, timedelta
from hashlib import sha256
import json
import re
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

from src.plugin_sdk.errors import PluginConflictError

from ..exceptions import WorkspaceStopIntentStale
from ..state import InvalidStateTransition, transition_operation, transition_workspace
from .runtime_start_facts import pending_failed_runtime_count, pending_runtime_workspace_ids, release_start_facts, revoke_start_grants


_RUNNING_SLOT_STATES = ("queued", "starting", "running", "idle", "stopping", "deleting")
# An idle stop save rejection remains in the same idle episode, never grants
# another full inactivity timeout or changes the independently enforced max runtime.
_IDLE_STOP_SAVE_RETRY_SECONDS = 300


def _record(value: RecordDTO) -> dict[str, object]:
    """将 RecordDTO 转为字典（含 id 与版本），校验无关联字段。"""
    if type(value) is not RecordDTO or value.relations:
        raise ValueError("workspace lifecycle 响应无效")
    result = dict(value.fields)
    result["id"] = str(value.key.id)
    if value.version is not None:
        result["version"] = value.version
    return result


def _records(page: PageDTO, *, maximum: int) -> tuple[RecordDTO, ...]:
    """校验分页响应一致且未超限，返回记录元组。"""
    if (
        type(page) is not PageDTO
        or page.total != len(page.records)
        or page.total > maximum
        or page.page != 1
    ):
        raise ValueError("workspace lifecycle 查询响应无效")
    return page.records


def _single(page: PageDTO) -> RecordDTO | None:
    """从分页响应取唯一记录，无记录时返回 None。"""
    records = _records(page, maximum=1)
    return records[0] if records else None


def _version(value: RecordDTO, field: str, *, minimum: int = 1) -> int:
    """校验并返回记录版本号（不低于给定最小值）。"""
    if type(value.version) is not int or value.version < minimum:
        raise ValueError(f"{field} version 无效")
    return value.version


def _storage_measurement_datetime(value: object) -> datetime | None:
    """解码 SDK 时间戳；对不带时区的旧值不赋予来源可信度。"""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return value if isinstance(value, datetime) and value.utcoffset() is not None else None


def _query_one(repository, *filters: DataFilter) -> RecordDTO | None:
    """按过滤条件查询唯一记录（按 id 排序取首条）。"""
    return _single(repository.list(DataQuery(
        filters=tuple(filters),
        ordering=(DataSort("id"),),
        page=1,
        page_size=1,
    )))


# Only the storage report writes these fields while a workspace is stopping.
_STOP_TELEMETRY_FIELDS = frozenset({
    'version', 'updated_at', 'storage_logical_bytes', 'storage_physical_bytes',
    'storage_inodes', 'storage_usage_generation', 'storage_measured_at',
    'storage_status', 'storage_over_limit_since',
})


def document_proof_fresh(proof: object, *, now: datetime) -> bool:
    """校验文档指纹凭证结构合法且校验时间落在允许窗口内。"""
    return (isinstance(proof, Mapping) and set(proof) == {'fingerprint','checked_at_ms'}
            and type(proof.get('fingerprint')) is str and re.fullmatch(r'[0-9a-f]{64}', proof['fingerprint']) is not None
            and type(proof.get('checked_at_ms')) is int
            and int(now.timestamp()*1000) - 15_000 <= proof['checked_at_ms'] <= int(now.timestamp()*1000) + 5_000)


def _stop_hash(value: object) -> str:
    """对值做规范化 JSON 序列化并返回 SHA-256 十六进制摘要。"""
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), default=str).encode()).hexdigest()


def _stop_workspace_identity(workspace_id: str, fields: Mapping[str, object]) -> str:
    """计算工作区身份摘要（排除遥测字段与 id）。"""
    stable = {key: value for key, value in fields.items() if key not in _STOP_TELEMETRY_FIELDS and key != 'id'}
    return _stop_hash([workspace_id, stable])


def _stop_workspace_digest(workspace: RecordDTO) -> str:
    """从工作区记录推导其身份摘要。"""
    return _stop_workspace_identity(str(workspace.key.id), workspace.fields)


def _stop_binding_identity(binding_id: str, fields: Mapping[str, object]) -> str:
    """计算运行时绑定身份摘要（绑定 id 与关键放置字段）。"""
    return _stop_hash([binding_id, *(fields.get(field) for field in ('workspace_id', 'pool_id', 'placement_id', 'placement_version'))])


def _stop_reservation_digest(reservation: RecordDTO) -> str:
    """计算存储预留摘要（排除版本、更新时间、状态与释放时间）。"""
    resources = {key: value for key, value in reservation.fields.items()
                 if key not in {'version', 'updated_at', 'state', 'released_at'}}
    return _stop_hash([str(reservation.key.id), resources])


def _stop_fence(transaction, workspace: RecordDTO) -> dict[str, object] | None:
    """构造停止操作围栏：校验绑定与预留一致并汇总各资源摘要。"""
    workspace_id = str(workspace.key.id)
    binding = _query_one(transaction.repository('WorkspaceRuntimeBinding'), DataFilter('workspace_id', 'eq', workspace_id))
    reservation = _query_one(transaction.repository('WorkspaceReservation'), DataFilter('workspace_id', 'eq', workspace_id))
    if binding is None or reservation is None:
        return None
    facts = binding.fields
    resources = reservation.fields
    if (facts.get('runtime_state') != 'active' or not facts.get('lease_id')
            or not facts.get('placement_id') or not facts.get('runtime_operation_id')
            or type(facts.get('placement_version')) is not int or facts['placement_version'] < 1
            or facts.get('pool_id') != workspace.fields.get('runtime_pool_id')
            or resources.get('pool_id') != facts.get('pool_id')
            or resources.get('operation_id') != facts.get('runtime_operation_id')
            or resources.get('released_at') is not None):
        return None
    # Do not expose opaque resource references in the operation DTO.
    identity = [str(binding.key.id), *(facts.get(field) for field in (
        'workspace_id', 'pool_id', 'placement_id', 'runtime_operation_id', 'runtime_state'))]
    return {'schema': 1, 'workspace': _stop_workspace_digest(workspace),
            'reservation': _stop_reservation_digest(reservation),
            'reservation_state': _stop_hash(resources.get('state')),
            'binding': _stop_hash(identity),
            'binding_identity': _stop_binding_identity(str(binding.key.id), facts),
            'lease': _stop_hash([facts['lease_id'], facts['placement_version']])}


def _stop_ticket(operation: RecordDTO) -> int:
    """从停止操作的期望版本推导票据版本号。"""
    initial = operation.fields.get('expected_workspace_version')
    if type(initial) is not int or initial < 1:
        raise ValueError('stop operation version is invalid')
    return initial + 1


def _stop_fence_matches(transaction, workspace: RecordDTO, operation: RecordDTO) -> bool:
    """校验停止围栏与当前资源一致；允许已停止租约的检查点重放。"""
    request = operation.fields.get('request_json')
    expected = request.get('stop_fence') if isinstance(request, Mapping) else None
    if not isinstance(expected, dict) or expected.get('schema') != 1:
        return False
    if expected == _stop_fence(transaction, workspace):
        return True
    if operation.fields.get('state') != 'running' or expected.get('workspace') != _stop_workspace_digest(workspace):
        return False
    # A prior worker may have stopped this very lease, then lost its completion response.
    result = operation.fields.get('result_json')
    checkpoint = result.get('runtime_stop_binding') if isinstance(result, Mapping) else None
    if not isinstance(checkpoint, Mapping) or expected.get('lease') != _stop_hash([checkpoint.get('lease_id'), checkpoint.get('placement_version')]):
        return False
    workspace_id = str(workspace.key.id)
    binding = _query_one(transaction.repository('WorkspaceRuntimeBinding'), DataFilter('workspace_id', 'eq', workspace_id))
    reservation = _query_one(transaction.repository('WorkspaceReservation'), DataFilter('workspace_id', 'eq', workspace_id))
    return (binding is not None and binding.fields.get('runtime_state') == 'released'
            and binding.fields.get('lease_id') is None and binding.fields.get('runtime_operation_id') is None
            and expected.get('binding_identity') == _stop_binding_identity(str(binding.key.id), binding.fields)
            and reservation is not None and expected.get('reservation') == _stop_reservation_digest(reservation))


# Activity timestamps may advance while the confirmation is open. Dirty/status counts, identity,
# configuration, and all actual lifecycle fields remain part of the confirmation.
_STOP_INTENT_TELEMETRY_FIELDS = _STOP_TELEMETRY_FIELDS | {'last_activity_at', 'idle_deadline', 'runtime_status_at'}


def _stop_intent_snapshot(transaction, workspace: RecordDTO) -> dict[str, object] | None:
    """生成停止确认快照：校验运行/空闲状态、围栏、绑定与启动操作一致。"""
    fields = workspace.fields
    if (fields.get('state') not in {'running', 'idle'} or fields.get('desired_state') != 'running'
            or fields.get('deleted_at') is not None):
        return None
    wid = str(workspace.key.id)
    fence = _stop_fence(transaction, workspace)
    if fence is None:
        return None
    binding = _query_one(transaction.repository('WorkspaceRuntimeBinding'), DataFilter('workspace_id', 'eq', wid))
    if (binding is None or fence['binding_identity'] != _stop_binding_identity(str(binding.key.id), binding.fields)
            or fence['binding'] != _stop_hash([str(binding.key.id), *(binding.fields.get(field) for field in (
                'workspace_id', 'pool_id', 'placement_id', 'runtime_operation_id', 'runtime_state'))])
            or fence['lease'] != _stop_hash([binding.fields.get('lease_id'), binding.fields.get('placement_version')])):
        return None
    operations = transaction.repository('WorkspaceOperation')
    start = operations.get(key=RecordKey(str(binding.fields.get('runtime_operation_id'))))
    if (start is None or start.fields.get('workspace_id') != wid or start.fields.get('kind') != 'start'
            or start.fields.get('state') != 'succeeded'):
        return None
    lifecycle = (DataFilter('workspace_id', 'eq', wid), DataFilter('kind', 'in', ('create', 'start', 'stop', 'delete')))
    page = operations.list(DataQuery(filters=lifecycle, ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')), page_size=1))
    if type(page) is not PageDTO or len(page.records) != 1 or page.total < 1:
        return None
    latest = page.records[0]
    if (latest.fields.get('state') not in {'succeeded', 'failed', 'cancelled'}
            or WorkspaceLifecycleRepository._has_newer_operation(operations, latest, wid)):
        return None
    stable = {key: value for key, value in fields.items() if key not in _STOP_INTENT_TELEMETRY_FIELDS and key != 'id'}
    fence['workspace'] = _stop_hash([wid, stable])
    digest = _stop_hash([fence, str(latest.key.id), latest.version, latest.fields.get('kind'), latest.fields.get('state'),
                         latest.fields.get('expected_workspace_version'), str(start.key.id), start.version])
    return {'fingerprint': digest, 'resources_fingerprint': _stop_hash({key: value for key, value in fence.items() if key != 'workspace'}),
            'lease_id': binding.fields['lease_id'], 'placement_version': binding.fields['placement_version'],
            'workspace_version': _version(workspace, 'workspace'), 'owner_user_id': fields.get('owner_user_id')}


class _StopBeginCAS(Exception):
    """停止操作开始阶段的 CAS 冲突信号（触发上层重试）。"""
    pass


class WorkspaceLifecycleRepository:
    """工作区生命周期仓储：封装工作区生命周期操作的数据库事务与状态机流转。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """初始化仓储：校验并注入数据客户端。"""
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    @staticmethod
    def _has_newer_operation(operations, operation: RecordDTO, workspace_id: str) -> bool:
        """判断工作区是否已有期望版本更高的生命周期操作（操作被取代）。"""
        version = operation.fields.get('expected_workspace_version')
        if type(version) is not int or version < 0:
            raise ValueError('operation workspace version is invalid')
        page = operations.list(DataQuery(filters=(DataFilter('workspace_id', 'eq', workspace_id),
            DataFilter('kind', 'in', ('create', 'start', 'stop', 'delete')),
            DataFilter('expected_workspace_version', 'gt', version)), ordering=(DataSort('id'),), select=('kind',), page_size=1))
        if type(page) is not PageDTO or len(page.records) != min(1, page.total):
            raise ValueError('workspace operation lineage is invalid')
        return bool(page.records)

    @staticmethod
    def _result(
        workspace: RecordDTO,
        operation: RecordDTO,
        *,
        dispatch_required: bool | None = None,
    ) -> dict[str, object]:
        """组装操作结果字典（工作区与操作记录），可选附带派发标记。"""
        result: dict[str, object] = {
            "workspace": _record(workspace),
            "operation": _record(operation),
        }
        if dispatch_required is not None:
            result["_dispatch_required"] = dispatch_required
        return result

    @staticmethod
    def _operation_replay(repository, idempotency_key: str) -> RecordDTO | None:
        """按幂等键查询已有操作记录，用于幂等重放。"""
        return _query_one(
            repository,
            DataFilter("idempotency_key", "eq", idempotency_key),
        )

    @staticmethod
    def _is_discardable_failed_create(
        workspace: RecordDTO,
        *,
        operation: RecordDTO,
        reservation: RecordDTO | None,
    ) -> bool:
        """判断失败 create 的残留是否可丢弃。

        仅当 create 操作处于 failed 终态、工作区已进入删除流程（deleting /
        deleted 墓碑）、且从未提交跨插件存储预留/分配时成立：此时残留不占用
        任何实际资源，同一幂等键可安全重建。仍处于 failed 的工作区属于终态
        失败（同幂等键重放必须稳定返回原失败结果），只能由调用方显式发起
        删除后再重建；已提交存储状态的失败同样禁止丢弃。
        """
        from .private_editor_lineage import KEY_PREFIX, private_editor_v2_record
        if private_editor_v2_record(workspace) or str(operation.fields.get("idempotency_key")).startswith(KEY_PREFIX):
            return False
        if operation.fields.get("state") != "failed":
            return False
        if workspace.fields.get("state") not in {"deleting", "deleted"}:
            return False
        if reservation is not None and (
            reservation.fields.get("storage_reservation_id") is not None
            or reservation.fields.get("storage_allocation_id") is not None
        ):
            return False
        return True

    @staticmethod
    def _is_discardable_private_editor_residue(
        workspace: RecordDTO,
        *,
        operation: RecordDTO,
        reservation: RecordDTO | None,
        values: Mapping[str, object],
    ) -> bool:
        """判断重放残留是否为上一代已完全删除的私有编辑器。

        私有编辑器名称固定，代际幂等键在「上一代墓碑已被本代创建丢弃」后
        计数保持稳定，跨代重放会命中上一代 create 操作。仅当新请求本身就是
        私有编辑器、重放工作区同 (project, owner, name, 资源类)、create 操作
        已终态、工作区为墓碑且存储预留已释放（或预留行不存在）时成立：
        此时残留不占任何实际资源，丢弃后以同一幂等键重建是安全的。
        """
        from .private_editor_lineage import KEY_PREFIX, private_editor_v2_record
        if private_editor_v2_record(workspace) or str(operation.fields.get("idempotency_key")).startswith(KEY_PREFIX):
            return False
        if values.get("resource_class") != "private-editor-default":
            return False
        fields = workspace.fields
        if (
            fields.get("project_id") != values.get("project_id")
            or fields.get("owner_user_id") != values.get("owner_user_id")
            or fields.get("name") != values.get("name")
            or fields.get("resource_class") != "private-editor-default"
            or fields.get("deleted_at") is None
        ):
            return False
        if operation.fields.get("state") not in {"failed", "succeeded"}:
            return False
        if reservation is not None and (
            reservation.fields.get("state") != "released"
            or reservation.fields.get("released_at") is None
        ):
            return False
        return True

    @staticmethod
    def _discard_failed_create(
        transaction,
        *,
        workspace: RecordDTO,
        operation: RecordDTO,
        reservation: RecordDTO | None,
    ) -> None:
        """在当前事务内丢弃失败 create 的数据库残留，释放幂等键供重建。

        只允许在 _is_discardable_failed_create 成立时调用。删除范围覆盖
        create 事务写入的全部五行（Workspace/Operation/ImageBinding/
        GitBinding/Reservation），残留无运行时绑定、无活动存储状态。
        """
        workspace_id = str(workspace.key.id)
        WorkspaceLifecycleRepository._assert_storage_release_delivered(
            transaction, workspace_id=workspace_id, reservation=reservation
        )
        transaction.repository("Workspace").delete(
            workspace.key, expected_version=workspace.version
        )
        transaction.repository("WorkspaceOperation").delete(
            operation.key, expected_version=operation.version
        )
        image_binding = _query_one(
            transaction.repository("WorkspaceImageBinding"),
            DataFilter("workspace_id", "eq", workspace_id),
        )
        if image_binding is not None:
            transaction.repository("WorkspaceImageBinding").delete(
                image_binding.key, expected_version=image_binding.version
            )
        git_binding = _query_one(
            transaction.repository("WorkspaceGitBinding"),
            DataFilter("workspace_id", "eq", workspace_id),
        )
        if git_binding is not None:
            transaction.repository("WorkspaceGitBinding").delete(
                git_binding.key, expected_version=git_binding.version
            )
        if reservation is not None:
            transaction.repository("WorkspaceReservation").delete(
                reservation.key, expected_version=reservation.version
            )

    @staticmethod
    def _assert_storage_release_delivered(
        transaction, *, workspace_id: str, reservation: RecordDTO | None,
    ) -> None:
        """本地删除不代表中央存储台账已释放。"""
        repository = transaction.repository("WorkspaceStorageAccountingOutbox")
        page = repository.list(DataQuery(
            filters=(DataFilter("workspace_id", "eq", workspace_id),
                     DataFilter("event_kind", "eq", "reservation_release")),
            ordering=(DataSort("id"),), page=1, page_size=100,
        ))
        releases = _records(page, maximum=100)
        if any(row.fields.get("state") != "delivered" or row.fields.get("delivered_at") is None
               for row in releases):
            raise ValueError("workspace storage release is pending; retry after accounting completes")
        if reservation is None:
            return
        storage_reservation_id = reservation.fields.get("storage_reservation_id")
        if storage_reservation_id is None:
            if reservation.fields.get("storage_allocation_id") is not None:
                raise ValueError("workspace storage release binding is invalid")
            return
        release = _query_one(repository, DataFilter(
            "idempotency_key", "eq", f"workspace-storage-release-outbox:{storage_reservation_id}"
        ))
        if (release is None or release.fields.get("workspace_id") != workspace_id
                or release.fields.get("event_kind") != "reservation_release"
                or release.fields.get("state") != "delivered"
                or release.fields.get("delivered_at") is None):
            raise ValueError("workspace storage release is pending; retry after accounting completes")

    @staticmethod
    def _discard_tombstoned_private_editor(
        transaction,
        *,
        project_id: str,
        owner_user_id: int,
        name: str,
    ) -> None:
        """重建私有编辑器前，丢弃同 (project, owner, name) 的已删除工作区残留。

        私有编辑器名称固定（``private-editor-{user_id}``）且 ``(project_id, name)``
        上有唯一约束，已删除墓碑仍占用该槽位会阻断同名重建。墓碑无活动
        runtime、存储已释放，可安全硬删除（工作区 + create 操作 + image/git
        绑定 + 代码访问策略 + 预留）以释放槽位。仅处理
        ``private-editor-default`` 资源类，不影响其他工作区类型。
        """
        workspaces = transaction.repository("Workspace")
        page = workspaces.list(DataQuery(
            filters=(
                DataFilter("project_id", "eq", project_id),
                DataFilter("owner_user_id", "eq", owner_user_id),
            ),
            ordering=(DataSort("id"),), page=1, page_size=500,
        ))
        if type(page) is not PageDTO:
            raise ValueError("workspace tombstone 查询响应无效")
        from .private_editor_lineage import private_editor_v2_record
        for item in page.records:
            fields = item.fields
            if private_editor_v2_record(item):
                continue
            if (
                fields.get("name") != name
                or fields.get("resource_class") != "private-editor-default"
                or fields.get("deleted_at") is None
            ):
                continue
            workspace_id = str(item.key.id)
            reservation = _query_one(
                transaction.repository("WorkspaceReservation"),
                DataFilter("workspace_id", "eq", workspace_id),
            )
            WorkspaceLifecycleRepository._assert_storage_release_delivered(
                transaction, workspace_id=workspace_id, reservation=reservation
            )
            image_binding = _query_one(
                transaction.repository("WorkspaceImageBinding"),
                DataFilter("workspace_id", "eq", workspace_id),
            )
            if image_binding is not None:
                transaction.repository("WorkspaceImageBinding").delete(
                    image_binding.key, expected_version=image_binding.version
                )
            git_binding = _query_one(
                transaction.repository("WorkspaceGitBinding"),
                DataFilter("workspace_id", "eq", workspace_id),
            )
            if git_binding is not None:
                transaction.repository("WorkspaceGitBinding").delete(
                    git_binding.key, expected_version=git_binding.version
                )
            code_access_policy = _query_one(
                transaction.repository("WorkspaceCodeAccessPolicy"),
                DataFilter("workspace_id", "eq", workspace_id),
            )
            if code_access_policy is not None:
                transaction.repository("WorkspaceCodeAccessPolicy").delete(
                    code_access_policy.key, expected_version=code_access_policy.version
                )
            operations = transaction.repository("WorkspaceOperation")
            create_page = operations.list(DataQuery(
                filters=(
                    DataFilter("workspace_id", "eq", workspace_id),
                    DataFilter("kind", "eq", "create"),
                ),
                ordering=(DataSort("id"),), page=1, page_size=1,
            ))
            if type(create_page) is PageDTO and create_page.records:
                create_op = create_page.records[0]
                operations.delete(create_op.key, expected_version=create_op.version)
            if reservation is not None:
                transaction.repository("WorkspaceReservation").delete(
                    reservation.key, expected_version=reservation.version
                )
            workspaces.delete(item.key, expected_version=item.version)

    @staticmethod
    def _lock_admission(transaction, owner_user_id: int) -> None:
        """获取并递增用户工作区准入门锁（CAS 串行化配额校验）。"""
        repository = transaction.repository("WorkspaceQuotaLock")
        admission = _query_one(
            repository,
            DataFilter("owner_user_id", "eq", owner_user_id),
        )
        if admission is None:
            admission = repository.create(
                CreateRecord({"owner_user_id": owner_user_id}),
                idempotency_key=f"workspace-admission:{owner_user_id}",
            )
        version = _version(admission, "workspace admission")
        locked = repository.update(
            admission.key,
            UpdateRecord({"owner_user_id": owner_user_id}),
            expected_version=version,
        )
        if _version(locked, "workspace admission") != version + 1:
            raise ValueError("workspace admission CAS 响应无效")

    @staticmethod
    def _check_private_slot(transaction, project_id, owner_user_id):
        """校验私有编辑器槽位：同项目同用户下不允许已存在的活动私有编辑器。"""
        rows = transaction.repository("Workspace").list(DataQuery(page_size=500, filters=(
            DataFilter("project_id", "eq", project_id),
            DataFilter("owner_user_id", "eq", owner_user_id),
            DataFilter("deleted_at", "is_null", True),
            DataFilter("state", "in", (*_RUNNING_SLOT_STATES, "provisioning")),
        )))
        if any(row.fields["resource_class"] == "private-editor-default" for row in _records(rows, maximum=500)):
            raise ValueError("private editor already active")

    def create(
        self,
        values: Mapping[str, object],
        *,
        max_workspaces_per_user: int,
        accounting_required: bool,
    ) -> dict[str, object]:
        """创建工作区：在单事务内写入工作区、create 操作、镜像/Git 绑定与存储预留。

        Args:
            values: 创建工作区请求字段。
            max_workspaces_per_user: 单用户可保留工作区上限。
            accounting_required: 是否要求中央存储台账已提交分配。

        Returns:
            含工作区、操作记录及存储预留/分配 id 的结果字典。
        """
        if type(accounting_required) is not bool:
            raise TypeError("accounting_required must be a boolean")
        owner_user_id = int(values["owner_user_id"])
        idempotency_key = str(values["idempotency_key"])
        from .private_editor_lineage import KEY_PREFIX, private_editor_create_identity, private_editor_v2_record
        retained_lineage = idempotency_key.startswith(KEY_PREFIX)
        if retained_lineage and (values.get("resource_class") != "private-editor-default"
                or values.get("repository_source") != "project"):
            raise ValueError("private editor lineage is invalid")
        with self.__data.transaction() as transaction:
            # v2 validation/replay is serialized with actual user admission.
            if retained_lineage:
                self._lock_admission(transaction, owner_user_id)
            operations = transaction.repository("WorkspaceOperation")
            replay = self._operation_replay(operations, idempotency_key)
            if replay is not None:
                if replay.fields.get("kind") != "create":
                    raise ValueError("idempotency key conflicts")
                workspace = transaction.repository("Workspace").get(
                    key=RecordKey(str(replay.fields.get("workspace_id"))),
                )
                if workspace is None:
                    raise ValueError("workspace is unavailable")
                if retained_lineage and (not private_editor_v2_record(workspace)
                        or workspace.fields.get("owner_user_id") != owner_user_id
                        or workspace.fields.get("project_id") != values["project_id"]
                        or workspace.fields.get("deleted_at") is not None
                        or workspace.fields.get("state") == "deleted"):
                    raise ValueError("private editor lineage replay is stale")
                reservation_repository = transaction.repository(
                    "WorkspaceReservation"
                )
                reservation = _query_one(
                    reservation_repository,
                    DataFilter("workspace_id", "eq", str(workspace.key.id)),
                )
                if self._is_discardable_private_editor_residue(
                    workspace, operation=replay, reservation=reservation, values=values
                ):
                    # 私有编辑器跨代残留：上一代 create 操作已终态且会话已完全
                    # 删除（墓碑 + 预留释放、存储已归还）。幂等键仍被上一代操作
                    # 行占用，直接重放会返回已删除会话，使单例重建死路。丢弃
                    # 残留释放键，落入下方 fresh 路径以同一键重建（同代并发
                    # 去重语义不变：存活/删除中的会话仍走原重放分支）。
                    self._discard_tombstoned_private_editor(
                        transaction,
                        project_id=str(values["project_id"]),
                        owner_user_id=owner_user_id,
                        name=str(values["name"]),
                    )
                elif reservation is None:
                    if self._is_discardable_failed_create(workspace, operation=replay, reservation=None):
                        # 失败 create 的预留行已被删除流程清理，丢弃残留墓碑后重建
                        self._discard_failed_create(
                            transaction,
                            workspace=workspace,
                            operation=replay,
                            reservation=None,
                        )
                    else:
                        raise ValueError("workspace storage reservation is unavailable")
                else:
                    request = replay.fields.get("request_json")
                    source = values.get('repository_source', 'new')
                    if not isinstance(request, Mapping) or request.get('repository_source', 'new') != source or source == 'project' and (request.get('code_repository_id'), request.get('repository_default_branch')) != (values['code_repository_id'], values['repository_default_branch']):
                        raise ValueError('idempotency key conflicts')
                    expected = {
                        "project_id": values["project_id"],
                        "name": values["name"],
                        "runtime_pool_id": values["runtime_pool_id"],
                        "runtime_template_version_id": values[
                            "runtime_template_version_id"
                        ],
                        "resource_class": values["resource_class"],
                        "repository_name": values["repository_name"],
                        "cpu_millicores": values["cpu_millicores"],
                        "memory_bytes": values["memory_bytes"],
                        "disk_bytes": values["disk_bytes"],
                        "disk_inodes": values["disk_inodes"],
                        "idle_timeout_seconds": values.get("idle_timeout_seconds", 30 * 60),
                    }
                    if not isinstance(request, Mapping) or any(
                        request.get(field) != value for field, value in expected.items()
                    ):
                        raise ValueError("idempotency key conflicts")
                    if self._is_discardable_failed_create(
                        workspace, operation=replay, reservation=reservation
                    ):
                        # 失败 create 未产生任何可用资源（无已提交的存储预留/分配），
                        # 丢弃残留行，允许同一幂等键重建；否则终态 failed 操作会永久占用该键
                        self._discard_failed_create(
                            transaction,
                            workspace=workspace,
                            operation=replay,
                            reservation=reservation,
                        )
                    else:
                        result = self._result(
                            workspace,
                            replay,
                            dispatch_required=(
                                accounting_required
                                and (
                                    replay.fields.get("state") == "pending"
                                    and reservation.fields.get("storage_allocation_id")
                                    is not None
                                )
                            ),
                        )
                        result["_storage_reservation_id"] = reservation.fields.get(
                            "storage_reservation_id"
                        )
                        result["_storage_allocation_id"] = reservation.fields.get(
                            "storage_allocation_id"
                        )
                        return result

            if not retained_lineage:
                self._lock_admission(transaction, owner_user_id)
            if values.get("resource_class") == "private-editor-default":
                self._check_private_slot(transaction, values["project_id"], owner_user_id)
                if retained_lineage:
                    key, name, predecessors = private_editor_create_identity(transaction,
                        project_id=str(values["project_id"]), owner_user_id=owner_user_id,
                        repository_id=str(values["code_repository_id"]))
                    if key != idempotency_key or name != values["name"]:
                        raise ValueError("private editor lineage changed; retry current editor")
                    for predecessor in predecessors:
                        if predecessor.fields.get("state") != "deleted" or predecessor.fields.get("deleted_at") is None:
                            raise ValueError("private editor lineage already exists")
                        prior_id = str(predecessor.key.id)
                        reservation = _query_one(transaction.repository("WorkspaceReservation"),
                            DataFilter("workspace_id", "eq", prior_id))
                        if reservation is not None and (reservation.fields.get("state") != "released"
                                or reservation.fields.get("released_at") is None):
                            raise ValueError("workspace storage release is pending; retry after accounting completes")
                        self._assert_storage_release_delivered(transaction, workspace_id=prior_id, reservation=reservation)
                else:
                    # Legacy explicit callers retain their old compatibility, but
                    # cannot discard any v2 retained lineage.
                    self._discard_tombstoned_private_editor(transaction,
                        project_id=str(values["project_id"]), owner_user_id=owner_user_id, name=str(values["name"]))
            workspaces = transaction.repository("Workspace")
            retained = workspaces.count(DataQuery(filters=(
                DataFilter("owner_user_id", "eq", owner_user_id),
                DataFilter("deleted_at", "is_null", True),
            )))
            if type(retained) is not int or retained < 0:
                raise ValueError("workspace count 响应无效")
            if retained >= max_workspaces_per_user:
                raise ValueError("retained workspace limit reached")
            constrained = workspaces.count(DataQuery(filters=(
                DataFilter("owner_user_id", "eq", owner_user_id),
                DataFilter("deleted_at", "is_null", True),
                DataFilter("storage_status", "in", ("warning", "over_limit")),
            )))
            if type(constrained) is not int or constrained < 0:
                raise ValueError("workspace storage admission response invalid")
            if constrained:
                raise ValueError("workspace storage admission is constrained")

            volume_id = str(values["volume_id"])
            idle_timeout_seconds = values.get("idle_timeout_seconds", 30 * 60)
            if (
                isinstance(idle_timeout_seconds, bool)
                or not isinstance(idle_timeout_seconds, int)
                or not 60 <= idle_timeout_seconds <= 24 * 60 * 60
            ):
                raise ValueError("workspace idle timeout invalid")
            workspace = workspaces.create(CreateRecord({
                "project_id": values["project_id"],
                "owner_user_id": owner_user_id,
                "name": values["name"],
                "state": "provisioning",
                "desired_state": "stopped",
                "runtime_pool_id": values["runtime_pool_id"],
                "runtime_template_version_id": values["runtime_template_version_id"],
                "resource_class": values["resource_class"],
                "idle_timeout_seconds": idle_timeout_seconds,
                "volume_ref": f"workspace-volume://{volume_id}",
                "storage_logical_bytes": 0,
                "storage_physical_bytes": 0,
                "storage_inodes": 0,
                "storage_usage_generation": 0,
                "storage_measured_at": None,
                "storage_status": "unknown",
                "storage_over_limit_since": None,
                "deleted_at": None,
            }), idempotency_key=f"workspace:{idempotency_key}")
            workspace_id = str(workspace.key.id)
            # The host owns record IDs, so bind the volume after the canonical
            # workspace ID exists and before any operation can be dispatched.
            workspace = workspaces.update(
                workspace.key,
                UpdateRecord({
                    "volume_ref": f"workspace-volume://{workspace_id}",
                }),
                expected_version=_version(workspace, "workspace"),
            )
            operation = operations.create(CreateRecord({
                "workspace_id": workspace_id,
                "actor_user_id": owner_user_id,
                "kind": "create",
                "state": "pending",
                "expected_workspace_version": 0,
                "request_json": {
                    "project_id": values["project_id"],
                    "name": values["name"],
                    "runtime_pool_id": values["runtime_pool_id"],
                    "runtime_template_version_id": values[
                        "runtime_template_version_id"
                    ],
                    "resource_class": values["resource_class"],
                    "repository_name": values["repository_name"],
                    "project_display_name": values["project_id"],
                    "repository_source": values.get('repository_source', 'new'),
                    "repository_default_branch": values.get('repository_default_branch', 'main'),
                    "code_repository_id": values['code_repository_id'],
                    "volume_id": volume_id,
                    "cpu_millicores": values["cpu_millicores"],
                    "memory_bytes": values["memory_bytes"],
                    "disk_bytes": values["disk_bytes"],
                    "disk_inodes": values["disk_inodes"],
                    "idle_timeout_seconds": idle_timeout_seconds,
                },
                "result_json": {},
                "error_code": "",
                "error_message": "",
                "attempts": 0,
                "started_at": None,
                "completed_at": None,
            }), idempotency_key=idempotency_key)
            operation_id = str(operation.key.id)
            transaction.repository("WorkspaceImageBinding").create(CreateRecord({
                "workspace_id": workspace_id,
                "current_template_id": values["runtime_template_version_id"],
                "target_template_id": None,
                "state": "current",
                "current_config_schema_version": values["runtime_config_schema_version"],
                "current_volume_schema_version": values["runtime_volume_schema_version"],
                "target_assigned_at": None,
                "upgrade_deadline": None,
                "last_error_code": "",
            }), idempotency_key=f"workspace-image:{idempotency_key}")
            transaction.repository("WorkspaceGitBinding").create(CreateRecord({
                "workspace_id": workspace_id,
                "project_id": values["project_id"],
                "code_repository_id": values["code_repository_id"],
                "provider_kind": "git",
                "https_clone_url": "",
                "ssh_clone_url": "",
                "default_branch": values.get('repository_default_branch', 'main'),
                "checkout_ref": values.get('repository_default_branch', 'main'),
                "initial_commit": "",
                "last_push_commit": "",
                "state": "provisioning",
            }), idempotency_key=f"workspace-git:{idempotency_key}")
            transaction.repository("WorkspaceReservation").create(CreateRecord({
                "workspace_id": workspace_id,
                "pool_id": values["runtime_pool_id"],
                "operation_id": operation_id,
                "state": "reserved",
                "cpu_millicores": values["cpu_millicores"],
                "memory_bytes": values["memory_bytes"],
                "disk_bytes": values["disk_bytes"],
                "disk_inodes": values["disk_inodes"],
                "storage_reservation_id": None,
                "storage_allocation_id": None,
                "expires_at": values["reservation_expires_at"],
                "released_at": None,
            }), idempotency_key=f"workspace-reservation:{idempotency_key}")
            result = self._result(
                workspace,
                operation,
                dispatch_required=not accounting_required,
            )
            result["_storage_reservation_id"] = None
            result["_storage_allocation_id"] = None
            return result

    def bind_create_reservation(
        self,
        *,
        workspace_id: str,
        idempotency_key: str,
        storage_reservation_id: str,
    ) -> dict[str, object]:
        """将中央存储台账预留 id 绑定到工作区存储预留行（仅首次写入）。"""
        with self.__data.transaction() as transaction:
            operations = transaction.repository("WorkspaceOperation")
            operation = self._operation_replay(operations, idempotency_key)
            workspace = transaction.repository("Workspace").get(
                key=RecordKey(workspace_id)
            )
            reservations = transaction.repository("WorkspaceReservation")
            reservation = _query_one(
                reservations,
                DataFilter("workspace_id", "eq", workspace_id),
            )
            if (
                operation is None
                or operation.fields.get("workspace_id") != workspace_id
                or operation.fields.get("kind") != "create"
                or operation.fields.get("state") != "pending"
                or workspace is None
                or reservation is None
            ):
                raise ValueError("workspace create accounting facts unavailable")
            current = reservation.fields.get("storage_reservation_id")
            if current not in {None, storage_reservation_id}:
                raise ValueError("workspace storage reservation differs")
            if current is None:
                reservation = reservations.update(
                    reservation.key,
                    UpdateRecord({
                        "storage_reservation_id": storage_reservation_id,
                    }),
                    expected_version=_version(reservation, "reservation"),
                )
            result = self._result(workspace, operation, dispatch_required=False)
            result["_storage_reservation_id"] = reservation.fields.get(
                "storage_reservation_id"
            )
            result["_storage_allocation_id"] = reservation.fields.get(
                "storage_allocation_id"
            )
            return result

    def finalize_create_accounting(
        self,
        *,
        workspace_id: str,
        idempotency_key: str,
        storage_reservation_id: str,
        storage_allocation_id: str,
    ) -> dict[str, object]:
        """提交中央存储分配 id 到预留行与 create 操作结果，标记可派发。"""
        with self.__data.transaction() as transaction:
            operations = transaction.repository("WorkspaceOperation")
            operation = self._operation_replay(operations, idempotency_key)
            workspace = transaction.repository("Workspace").get(
                key=RecordKey(workspace_id)
            )
            reservations = transaction.repository("WorkspaceReservation")
            reservation = _query_one(
                reservations,
                DataFilter("workspace_id", "eq", workspace_id),
            )
            if (
                operation is None
                or operation.fields.get("workspace_id") != workspace_id
                or operation.fields.get("kind") != "create"
                or operation.fields.get("state") != "pending"
                or workspace is None
                or reservation is None
                or reservation.fields.get("storage_reservation_id")
                != storage_reservation_id
            ):
                raise ValueError("workspace create accounting facts unavailable")
            current = reservation.fields.get("storage_allocation_id")
            if current not in {None, storage_allocation_id}:
                raise ValueError("workspace storage allocation differs")
            if current is None:
                reservations.update(
                    reservation.key,
                    UpdateRecord({
                        "storage_allocation_id": storage_allocation_id,
                    }),
                    expected_version=_version(reservation, "reservation"),
                )
            result_json = operation.fields.get("result_json")
            if not isinstance(result_json, Mapping):
                raise ValueError("workspace create operation result is invalid")
            if (
                result_json.get("storage_reservation_id")
                != storage_reservation_id
                or result_json.get("storage_allocation_id")
                != storage_allocation_id
            ):
                operation = operations.update(
                    operation.key,
                    UpdateRecord({
                        "result_json": {
                            **dict(result_json),
                            "storage_reservation_id": storage_reservation_id,
                            "storage_allocation_id": storage_allocation_id,
                        },
                    }),
                    expected_version=_version(operation, "operation"),
                )
            return self._result(workspace, operation, dispatch_required=True)

    def read_stop_intent(self, *, workspace_id: str, project_id: str, actor_user_id: int,
                         allow_project_admin: bool, expected_version: int) -> dict[str, object] | None:
        """读取停止确认快照：校验工作区归属与版本后返回当前快照，否则 None。"""
        with self.__data.transaction() as transaction:
            repository = transaction.repository('Workspace')
            workspace = repository.get(key=RecordKey(workspace_id))
            if (workspace is None or workspace.fields.get('project_id') != project_id
                    or (workspace.fields.get('owner_user_id') != actor_user_id and not allow_project_admin)
                    or workspace.version != expected_version):
                return None
            snapshot = _stop_intent_snapshot(transaction, workspace)
            current = repository.get(key=RecordKey(workspace_id))
            return snapshot if current is not None and current.version == expected_version else None

    def request_operation(
        self,
        *,
        kind: str,
        target_state: str,
        desired_state: str,
        workspace_id: str,
        project_id: str,
        actor_user_id: int,
        expected_version: int,
        operation_id: str,
        idempotency_key: str,
        allow_project_admin: bool,
        system_reason: str,
        now: datetime,
        max_running_workspaces_per_user: int,
        code_access_version: int | None = None,
        accounting_required: bool = False,
        environment_revision: str | None = None,
        desired_disk_bytes: int | None = None,
        storage_recovery: bool = False,
        storage_quota_metric: str = "logical_bytes",
        storage_backend_verified_at: int | None = None,
        stop_intent: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        """请求生命周期操作（启动/停止/删除）：校验状态、配额与停止意图，创建操作并推进工作区状态。

        Args:
            kind: 操作类型（start/stop/delete）。
            target_state: 工作区目标状态。
            desired_state: 工作区期望状态。
            workspace_id: 工作区 id。
            project_id: 项目 id。
            actor_user_id: 操作者用户 id（0 表示系统）。
            expected_version: 期望的工作区版本。
            operation_id: 操作 id。
            idempotency_key: 幂等键。
            allow_project_admin: 是否允许项目管理员代操作。
            system_reason: 系统触发原因（用户操作时为空）。
            now: 当前时间。
            max_running_workspaces_per_user: 单用户并发运行上限。
            code_access_version: 代码访问版本（成员变更停止时必填）。
            accounting_required: 是否要求中央存储台账。
            environment_revision: 环境修订 id（可选）。
            desired_disk_bytes: 期望磁盘字节数（可选）。
            storage_recovery: 是否存储恢复模式。
            storage_quota_metric: 存储配额度量（logical_bytes/referenced_bytes）。
            storage_backend_verified_at: 存储后端校验时间戳（referenced_bytes 时必填）。
            stop_intent: 停止意图确认（可选）。

        Returns:
            含工作区与操作记录的结果字典。
        """
        with self.__data.transaction() as transaction:
            if system_reason == 'membership_changed':
                if type(code_access_version) is not int or code_access_version < 1:
                    raise ValueError('membership stop requires a code access version')
                policies = transaction.repository('WorkspaceCodeAccessPolicy')
                page = policies.list(DataQuery(filters=(DataFilter('workspace_id', 'eq', workspace_id),), page_size=2,
                    select=('project_id', 'source_version', 'role')))
                if (page.total != 1 or len(page.records) != 1 or page.records[0].fields['project_id'] != project_id
                        or page.records[0].fields['source_version'] != code_access_version):
                    raise ValueError('workspace code access changed before stop')
                policy = page.records[0]
                policies.update(policy.key, UpdateRecord({'role': policy.fields['role']}), expected_version=policy.version)
            operations = transaction.repository("WorkspaceOperation")
            replay = self._operation_replay(operations, idempotency_key)
            workspaces = transaction.repository("Workspace")
            if replay is not None:
                if (
                    str(replay.key.id) != operation_id
                    or replay.fields.get("workspace_id") != workspace_id
                    or replay.fields.get("kind") != kind
                ):
                    raise ValueError("idempotency key conflicts")
                workspace = workspaces.get(key=RecordKey(workspace_id))
                if workspace is None:
                    raise ValueError("workspace is unavailable")
                request = replay.fields.get('request_json')
                if isinstance(request, Mapping) and request.get('stop_allow_unsaved') is True and stop_intent is None:
                    raise WorkspaceStopIntentStale()
                if stop_intent is not None:
                    if (kind != 'stop' or system_reason or not isinstance(request, Mapping)
                            or replay.fields.get('actor_user_id') != actor_user_id
                            or workspace.fields.get('project_id') != project_id
                            or (workspace.fields.get('owner_user_id') != actor_user_id and not allow_project_admin)
                            or request.get('stop_intent_hash') != stop_intent.get('token_hash')
                            or request.get('stop_intent_version') != expected_version
                            or request.get('stop_intent_channel', 'manager') != stop_intent.get('channel', 'manager')
                            or (request.get('stop_allow_unsaved') is True) != (stop_intent.get('allow_unsaved') is True)):
                        raise WorkspaceStopIntentStale()
                return self._result(
                    workspace,
                    replay,
                    dispatch_required=replay.fields.get("state") == "pending",
                )

            workspace = workspaces.get(key=RecordKey(workspace_id))
            if workspace is None:
                raise ValueError("workspace is unavailable")
            fields = workspace.fields
            if fields.get("project_id") != project_id:
                raise ValueError("workspace project differs")
            owner_user_id = fields.get("owner_user_id")
            if type(owner_user_id) is not int or owner_user_id < 1:
                raise ValueError("workspace owner 无效")
            if owner_user_id != actor_user_id and not allow_project_admin and not system_reason:
                raise ValueError("workspace owner differs")
            intent_metadata = {}
            current_version = _version(workspace, 'workspace')
            if stop_intent is not None:
                proof = stop_intent.get('proof')
                token_hash = stop_intent.get('token_hash')
                if (kind != 'stop' or system_reason or not isinstance(proof, Mapping) or type(token_hash) is not str
                        or proof.get('workspace_id') != workspace_id or proof.get('project_id') != project_id
                        or proof.get('actor_user_id') != actor_user_id or proof.get('owner_user_id') != owner_user_id
                        or proof.get('workspace_version') != expected_version or current_version < expected_version
                        or proof.get('channel', 'manager') != stop_intent.get('channel', 'manager')
                        or stop_intent.get('authority_hash') != proof.get('authority_hash') or not proof.get('authority_hash')):
                    raise WorkspaceStopIntentStale()
                initial_document_proof = proof.get('document_proof')
                current_document_proof = stop_intent.get('current_document_proof')
                if initial_document_proof is not None or current_document_proof is not None:
                    if (proof.get('channel') != 'runtime' or not isinstance(initial_document_proof, Mapping)
                            or not document_proof_fresh(current_document_proof, now=now)
                            or type(initial_document_proof.get('checked_at_ms')) is not int
                            or initial_document_proof.get('fingerprint') != current_document_proof['fingerprint']
                            or current_document_proof['checked_at_ms'] < initial_document_proof['checked_at_ms']
                            or fields.get('dirty_state') != 'unknown' or fields.get('unsaved_file_count') != 0
                            or fields.get('git_change_count') != 0):
                        raise WorkspaceStopIntentStale()
                current_intent = _stop_intent_snapshot(transaction, workspace)
                if (current_intent is None or current_intent['fingerprint'] != proof.get('fingerprint')
                        or current_intent['lease_id'] != proof.get('lease_id')
                        or current_intent['placement_version'] != proof.get('placement_version')):
                    raise WorkspaceStopIntentStale()
                allow_unsaved = stop_intent.get('allow_unsaved', False)
                if type(allow_unsaved) is not bool or (allow_unsaved and proof.get('channel') == 'runtime' and proof.get('allow_unsaved') is not True):
                    raise WorkspaceStopIntentStale()
                intent_metadata = {'stop_intent_hash': token_hash, 'stop_intent_version': expected_version,
                                   **({'stop_allow_unsaved': True} if allow_unsaved else {}),
                                   'stop_intent_authority_hash': proof['authority_hash'], 'stop_intent_channel': proof.get('channel', 'manager')}
                expected_version = current_version
            elif current_version != expected_version:
                raise ValueError('workspace version differs')

            if kind == "delete" and operations.list(DataQuery(
                filters=(
                    DataFilter("workspace_id", "eq", workspace_id),
                    DataFilter("kind", "eq", "submit_training"),
                    DataFilter("state", "in", ("pending", "running")),
                ), page_size=1, select=("state",),
            )).records:
                raise ValueError("训练提交尚未完成，请稍后再销毁工作区")

            if system_reason == "workspace_expired":
                expiry = _storage_measurement_datetime(fields.get("expires_at"))
                stopped = _storage_measurement_datetime(fields.get("stopped_at"))
                if (
                    kind != "delete" or actor_user_id != 0
                    or fields.get("state") != "expired" or fields.get("desired_state") != "stopped"
                    or fields.get("deleted_at") is not None or expiry is None or stopped is None
                    or not stopped < expiry <= now
                    or pending_runtime_workspace_ids(transaction, (workspace_id,))
                ):
                    raise ValueError("workspace expiry is not confirmed")

            if kind == 'stop':
                starts = operations.list(DataQuery(filters=(DataFilter('workspace_id', 'eq', workspace_id), DataFilter('kind', 'eq', 'start'),
                    DataFilter('state', 'in', ('pending', 'running'))), page_size=100, select=('state',)))
                if starts.total > 100 or len(starts.records) != starts.total:
                    raise ValueError('workspace start operation set is incomplete')
                for start in starts.records:
                    operations.update(start.key, UpdateRecord({'state': 'cancelled', 'completed_at': now}), expected_version=start.version)

            reservation = None
            if kind == "start":
                create_operation = _query_one(
                    operations,
                    DataFilter("workspace_id", "eq", workspace_id),
                    DataFilter("kind", "eq", "create"),
                )
                # A failed or unfinished create must never enter the runtime
                # worker. Older retained workspaces may lack the create row,
                # but an earlier completed start is persisted proof of creation.
                if create_operation is not None and create_operation.fields.get("state") != "succeeded":
                    raise ValueError("workspace creation has not completed successfully")
                if accounting_required and create_operation is None and fields.get("last_started_at") is None:
                    raise ValueError("workspace successful creation is unavailable")
                if pending_runtime_workspace_ids(transaction, (workspace_id,)):
                    raise ValueError('workspace runtime cleanup is pending')
                pending_resize = _query_one(
                    operations,
                    DataFilter("workspace_id", "eq", workspace_id),
                    DataFilter("kind", "eq", "resize"),
                    DataFilter("state", "eq", "pending"),
                )
                if pending_resize is not None:
                    raise ValueError("workspace resize accounting is pending")
                reservation = _query_one(
                    transaction.repository("WorkspaceReservation"),
                    DataFilter("workspace_id", "eq", workspace_id),
                )
                if reservation is None:
                    raise ValueError("workspace storage reservation is unavailable")
                if accounting_required:
                    if not reservation.fields.get("storage_reservation_id") or not reservation.fields.get("storage_allocation_id"):
                        raise ValueError("workspace storage allocation is unavailable")
                    git = _query_one(
                        transaction.repository("WorkspaceGitBinding"),
                        DataFilter("workspace_id", "eq", workspace_id),
                        DataFilter("project_id", "eq", project_id),
                        DataFilter("state", "eq", "active"),
                    )
                    if not storage_recovery and (git is None or git.fields.get("deploy_key_state") not in {"active", "verified"}
                            or not all(git.fields.get(field) for field in (
                                "ssh_clone_url", "default_branch", "interactive_private_key_secret_ref",
                                "ssh_known_hosts_secret_ref",
                            ))):
                        raise ValueError("workspace Git binding is unavailable")
                storage_bytes = fields.get("storage_logical_bytes")
                referenced_bytes = fields.get("storage_physical_bytes")
                if storage_quota_metric == "referenced_bytes":
                    from ..storage import referenced_usage_matches_backend
                    if type(storage_bytes) is not int or type(referenced_bytes) is not int or referenced_bytes < 0:
                        raise ValueError("workspace referenced storage usage is unavailable")
                    if (not storage_recovery and (fields.get("storage_usage_generation", 0) > 0 or fields.get("last_started_at") is not None)
                            and not referenced_usage_matches_backend(_storage_measurement_datetime(fields.get("storage_measured_at")), storage_backend_verified_at)):
                        raise ValueError("workspace referenced storage usage is from a previous backend")
                    # Keep the independent logical governance limit as well as ZFS refquota.
                    storage_bytes = max(storage_bytes, referenced_bytes)
                storage_inodes = fields.get("storage_inodes")
                disk_bytes = reservation.fields.get("disk_bytes")
                disk_inodes = reservation.fields.get("disk_inodes")
                if environment_revision:
                    from .environment import EnvironmentRepository, _head
                    head = _head(transaction.repository("WorkspaceEnvHead"))
                    if (not head or head.fields.get("active_revision_id") != environment_revision
                            or EnvironmentRepository._resolve(transaction, environment_revision).resources.disk_bytes != desired_disk_bytes
                            or (not storage_recovery and disk_bytes != desired_disk_bytes)):
                        raise ValueError("workspace environment changed before start")
                    if storage_recovery and not accounting_required:
                        raise ValueError("workspace recovery requires storage accounting")
                if (
                    type(storage_bytes) is not int
                    or type(storage_inodes) is not int
                    or type(disk_bytes) is not int
                    or type(disk_inodes) is not int
                    or (not storage_recovery and (storage_bytes >= disk_bytes
                        or storage_inodes >= disk_inodes or fields.get("storage_status") == "over_limit"))
                ):
                    raise ValueError("workspace storage limit exceeded")
                self._lock_admission(transaction, owner_user_id)
                if fields.get("resource_class") == "private-editor-default":
                    self._check_private_slot(transaction, project_id, owner_user_id)
                active = workspaces.count(DataQuery(filters=(
                    DataFilter("owner_user_id", "eq", owner_user_id),
                    DataFilter("deleted_at", "is_null", True),
                    DataFilter("state", "in", _RUNNING_SLOT_STATES),
                )))
                if type(active) is not int or active < 0:
                    raise ValueError("workspace count 响应无效")
                active += pending_failed_runtime_count(transaction, owner_user_id=owner_user_id)
                if active >= max_running_workspaces_per_user:
                    raise ValueError("running workspace limit reached")

            try:
                next_state = transition_workspace(str(fields.get("state")), target_state)
            except InvalidStateTransition as exc:
                raise ValueError(f"workspace state rejects {kind}") from exc
            changes = {"state": next_state, "desired_state": desired_state}
            if kind == "start" and environment_revision:
                changes.update({"desired_disk_bytes": desired_disk_bytes,
                                "volume_capacity_bytes": fields.get("volume_capacity_bytes") or reservation.fields["disk_bytes"],
                                "storage_recovery_mode": storage_recovery})
            workspace = workspaces.update(
                workspace.key,
                UpdateRecord(changes),
                expected_version=expected_version,
            )
            stop_fence = _stop_fence(transaction, workspace) if kind == "stop" else None
            if stop_intent is not None and (stop_fence is None or current_intent['resources_fingerprint'] !=
                    _stop_hash({key: value for key, value in stop_fence.items() if key != 'workspace'})):
                raise WorkspaceStopIntentStale()
            operation = operations.create(CreateRecord({
                "workspace_id": workspace_id,
                "actor_user_id": actor_user_id,
                "kind": kind,
                "state": "pending",
                "expected_workspace_version": expected_version,
                "request_json": {
                    "workspace_version": expected_version,
                    **intent_metadata,
                    **({"stop_fence": stop_fence} if stop_fence is not None else {}),
                    **({"reason": system_reason} if system_reason else {}),
                    **({"environment_revision": environment_revision, "desired_disk_bytes": desired_disk_bytes,
                        "storage_recovery": storage_recovery} if environment_revision else {}),
                    **({"storage_quota_metric": "referenced_bytes", "storage_backend_verified_at": storage_backend_verified_at}
                        if storage_quota_metric == "referenced_bytes" else {}),
                    **({"recovery_minimum_decrease_from": storage_bytes}
                       if storage_recovery and fields.get("state") == "failed"
                       and fields.get("volume_capacity_bytes") and fields["volume_capacity_bytes"] > desired_disk_bytes
                       and (storage_quota_metric != "referenced_bytes" or referenced_usage_matches_backend(
                           _storage_measurement_datetime(fields.get("storage_measured_at")), storage_backend_verified_at)) else {}),
                },
                "result_json": {},
                "error_code": "",
                "error_message": "",
                "attempts": 0,
                "started_at": None,
                "completed_at": None,
            }), idempotency_key=idempotency_key, key=RecordKey(operation_id))
            if reservation is not None:
                transaction.repository("WorkspaceReservation").update(
                    reservation.key,
                    UpdateRecord({
                        "operation_id": str(operation.key.id),
                        "state": "reserved",
                        "expires_at": now + timedelta(minutes=5),
                        "released_at": None,
                    }),
                    expected_version=_version(reservation, "reservation"),
                )
            return self._result(workspace, operation, dispatch_required=True)

    def begin_operation(
        self,
        *,
        operation_id: str,
        workspace_id: str,
        expected_version: int,
        now: datetime,
    ) -> dict[str, object]:
        """开始操作（带停止 CAS 重试）：委托 _begin_operation，最多三次。"""
        for attempt in range(3):
            try:
                return self._begin_operation(operation_id=operation_id, workspace_id=workspace_id,
                                             expected_version=expected_version, now=now)
            except _StopBeginCAS as error:
                if attempt == 2:
                    raise error.__cause__ from None
        raise AssertionError('stop begin retry exhausted')

    def _begin_operation(
        self, *, operation_id: str, workspace_id: str, expected_version: int, now: datetime,
    ) -> dict[str, object]:
        """在事务内将操作置为运行中：校验版本与停止围栏，start 操作同步推进工作区状态。"""
        with self.__data.transaction() as transaction:
            operations = transaction.repository("WorkspaceOperation")
            operation = operations.get(key=RecordKey(operation_id))
            workspaces = transaction.repository("Workspace")
            workspace = workspaces.get(key=RecordKey(workspace_id))
            if operation is None or operation.fields.get("workspace_id") != workspace_id:
                raise ValueError("operation is unavailable")
            if workspace is None:
                raise ValueError("workspace is unavailable")
            state = operation.fields.get("state")
            if state not in {"pending", "running"}:
                raise ValueError("operation is terminal")
            kind = operation.fields.get('kind')
            current_version = _version(workspace, 'workspace')
            if kind == 'stop':
                if (expected_version != _stop_ticket(operation) or current_version < expected_version
                        or workspace.fields.get('state') != 'stopping'
                        or workspace.fields.get('desired_state') != 'stopped'
                        or workspace.fields.get('deleted_at') is not None
                        or self._has_newer_operation(operations, operation, workspace_id)):
                    raise ValueError('stop operation lifecycle differs')
                request = operation.fields.get('request_json')
                frozen = isinstance(request, Mapping) and 'stop_fence' in request
                if state == 'running':
                    # After claiming the operation the normal runtime checkpoint owns the lease fence.
                    if frozen and not _stop_fence_matches(transaction, workspace, operation):
                        raise ValueError('stop operation resource binding differs')
                    return self._result(workspace, operation)
                if frozen and not _stop_fence_matches(transaction, workspace, operation):
                    raise ValueError('stop operation resource binding differs')
                if not frozen and current_version != expected_version:
                    raise ValueError('workspace version differs')
                if frozen:
                    # Serialize the claim with competing workspace lifecycle/telemetry writes.
                    try:
                        workspace = workspaces.update(workspace.key, UpdateRecord({'state': 'stopping'}),
                                                      expected_version=current_version)
                    except PluginConflictError as error:
                        raise _StopBeginCAS() from error
            elif state == 'running':
                return self._result(workspace, operation)
            elif current_version != expected_version:
                raise ValueError("workspace version differs")
            try:
                next_operation_state = transition_operation(str(state), "running")
                if operation.fields.get("kind") == "start":
                    next_workspace_state = transition_workspace(
                        str(workspace.fields.get("state")), "starting"
                    )
                    workspace = workspaces.update(
                        workspace.key,
                        UpdateRecord({"state": next_workspace_state}),
                        expected_version=expected_version,
                    )
            except InvalidStateTransition as exc:
                raise ValueError("operation state rejects begin") from exc
            attempts = operation.fields.get("attempts")
            if type(attempts) is not int or attempts < 0:
                raise ValueError("operation attempts 无效")
            try:
                operation = operations.update(
                    operation.key,
                    UpdateRecord({"state": next_operation_state, "attempts": attempts + 1, "started_at": now}),
                    expected_version=_version(operation, "operation"),
                )
            except PluginConflictError as error:
                if kind == 'stop':
                    raise _StopBeginCAS() from error
                raise
            return self._result(workspace, operation)

    def _release_runtime_facts(
        self,
        transaction,
        *,
        workspace_id: str,
        now: datetime,
        reason: str,
    ) -> None:
        """释放工作区运行时事实：释放预留、清空绑定租约并吊销凭证与能力授权。"""
        reservation_repo = transaction.repository("WorkspaceReservation")
        reservation = _query_one(
            reservation_repo,
            DataFilter("workspace_id", "eq", workspace_id),
        )
        if reservation is not None and reason in {'workspace_stopped', 'workspace_deleted'}:
            operations = transaction.repository('WorkspaceOperation')
            target = operations.get(key=RecordKey(str(reservation.fields.get('operation_id'))))
            if target is not None and target.fields.get('workspace_id') == workspace_id and target.fields.get('kind') == 'start' and target.fields.get('state') in {'failed', 'cancelled'} and target.fields.get('runtime_start_cleanup_state') == 'pending':
                operations.update(target.key, UpdateRecord({'runtime_start_cleanup_state': 'complete'}), expected_version=target.version)
        if reservation is not None and reservation.fields.get("released_at") is None:
            reservation_repo.update(
                reservation.key,
                UpdateRecord({"state": "released", "released_at": now}),
                expected_version=_version(reservation, "reservation"),
            )
        runtime_repo = transaction.repository("WorkspaceRuntimeBinding")
        binding = _query_one(runtime_repo, DataFilter("workspace_id", "eq", workspace_id))
        if binding is not None:
            runtime_repo.update(
                binding.key,
                UpdateRecord({
                    "lease_id": None,
                    "runtime_operation_id": None,
                    "runtime_state": "released",
                    "synced_at": now,
                }),
                expected_version=_version(binding, "runtime binding"),
            )
        for name in ("WorkspaceCredentialGrant", "WorkspaceCapabilityGrant"):
            repository = transaction.repository(name)
            active = _records(repository.list(DataQuery(
                filters=(
                    DataFilter("workspace_id", "eq", workspace_id),
                    DataFilter("revoked_at", "is_null", True),
                ),
                ordering=(DataSort("id"),),
                page=1,
                page_size=100,
            )), maximum=100)
            for grant in active:
                repository.update(
                    grant.key,
                    UpdateRecord({"revoked_at": now, "revoke_reason": reason}),
                    expected_version=_version(
                        grant,
                        name,
                        minimum=0 if name == "WorkspaceCapabilityGrant" else 1,
                    ),
                )

    @staticmethod
    def _enqueue_storage_release(
        transaction,
        *,
        workspace: RecordDTO,
        workspace_id: str,
        now: datetime,
        reservation_id_override: object = None,
    ) -> None:
        """登记中央存储释放 outbox 事件（幂等键去重，已登记则跳过）。"""
        reservation = _query_one(
            transaction.repository("WorkspaceReservation"),
            DataFilter("workspace_id", "eq", workspace_id),
        )
        if reservation is None:
            raise ValueError("workspace storage reservation is unavailable")
        reservation_id = reservation.fields.get("storage_reservation_id")
        if reservation_id is None:
            reservation_id = reservation_id_override
        if reservation_id is None:
            return
        project_id = workspace.fields.get("project_id")
        owner_user_id = workspace.fields.get("owner_user_id")
        if (
            type(reservation_id) is not str
            or type(project_id) is not str
            or type(owner_user_id) is not int
            or owner_user_id < 1
        ):
            raise ValueError("workspace storage release binding is invalid")
        release_key = f"workspace-storage-release:{reservation_id}"
        outbox_key = f"workspace-storage-release-outbox:{reservation_id}"
        # create 失败路径（fail_operation）与删除完成路径（complete_operation）
        # 共用同一释放幂等键：create 失败时释放行已登记，删除完成若以更晚的
        # available_at 重建会触发幂等重放冲突并把删除推进死信队列。行已存在
        # （pending/in-flight/delivered）即释放已登记，幂等跳过。
        existing_release = _query_one(
            transaction.repository("WorkspaceStorageAccountingOutbox"),
            DataFilter("idempotency_key", "eq", outbox_key),
        )
        if existing_release is None:
            transaction.repository("WorkspaceStorageAccountingOutbox").create(
                CreateRecord({
                    "workspace_id": workspace_id,
                    "event_kind": "reservation_release",
                    "generation": 0,
                    "payload_json": {
                        "owner_plugin_id": "training-workspace",
                        "project_id": project_id,
                        "user_id": owner_user_id,
                        "workspace_id": workspace_id,
                        "resource_kind": "workspace_volume",
                        "reservation_id": reservation_id,
                        "idempotency_key": release_key,
                    },
                    "state": "pending",
                    "attempts": 0,
                    "available_at": now,
                    "lease_expires_at": None,
                    "delivered_at": None,
                    "last_error": "",
                }),
                idempotency_key=outbox_key,
            )

    def complete_operation(
        self, *, kind: str, target_state: str, operation_id: str, workspace_id: str,
        expected_version: int, result: Mapping[str, object], now: datetime,
    ) -> dict[str, object]:
        """完成操作（带停止冲突重试）：委托 _complete_operation_once，最多三次。"""
        for attempt in range(3):
            try:
                return self._complete_operation_once(kind=kind, target_state=target_state, operation_id=operation_id,
                    workspace_id=workspace_id, expected_version=expected_version, result=result, now=now)
            except PluginConflictError:
                if kind != 'stop' or attempt == 2:
                    raise
        raise AssertionError('stop completion retry exhausted')

    def _complete_operation_once(
        self, *, kind: str, target_state: str, operation_id: str, workspace_id: str,
        expected_version: int, result: Mapping[str, object], now: datetime,
    ) -> dict[str, object]:
        """在事务内完成操作：校验围栏与状态机，按类型写入工作区终态、清理绑定并释放资源。"""
        with self.__data.transaction() as transaction:
            operations = transaction.repository("WorkspaceOperation")
            operation = operations.get(key=RecordKey(operation_id))
            workspaces = transaction.repository("Workspace")
            workspace = workspaces.get(key=RecordKey(workspace_id))
            if (
                operation is None
                or operation.fields.get("workspace_id") != workspace_id
                or operation.fields.get("kind") != kind
            ):
                raise ValueError("operation is unavailable")
            if workspace is None:
                raise ValueError("workspace is unavailable")
            operation_state = operation.fields.get("state")
            if operation_state == "succeeded":
                return self._result(workspace, operation)
            if operation_state in {"failed", "cancelled"}:
                raise ValueError("operation is terminal")
            if self._has_newer_operation(operations, operation, workspace_id):
                raise ValueError('workspace operation was superseded')
            if kind == "start" and operation_state != "running":
                raise ValueError("operation must begin before completion")
            current_version = _version(workspace, 'workspace')
            request = operation.fields.get('request_json')
            if kind == 'stop' and isinstance(request, Mapping) and 'stop_fence' in request:
                if (operation_state != 'running' or workspace.fields.get('state') != 'stopping'
                        or workspace.fields.get('desired_state') != 'stopped'
                        or workspace.fields.get('deleted_at') is not None
                        or expected_version < _stop_ticket(operation) or expected_version > current_version
                        or not _stop_fence_matches(transaction, workspace, operation)):
                    raise ValueError('stop completion lifecycle differs')
                expected_version = current_version
            elif current_version != expected_version:
                raise ValueError("workspace version differs")
            try:
                if operation_state == "pending":
                    operation_state = transition_operation("pending", "running")
                next_operation_state = transition_operation(str(operation_state), "succeeded")
                next_workspace_state = transition_workspace(
                    str(workspace.fields.get("state")), target_state
                )
            except InvalidStateTransition as exc:
                raise ValueError("operation state rejects completion") from exc
            workspace_changes: dict[str, object] = {"state": next_workspace_state}
            if kind == "create":
                workspace_changes["stopped_at"] = now
            elif kind == "start":
                idle_timeout = workspace.fields.get("idle_timeout_seconds")
                max_runtime = workspace.fields.get("max_runtime_seconds")
                revision_id = operation.fields.get("env_revision_id")
                if revision_id:
                    snapshot = operation.fields.get("resource_snapshot_json")
                    artifact_id = operation.fields.get("artifact_id")
                    architecture = operation.fields.get("arch")
                    bindings = transaction.repository("WorkspaceImageBinding")
                    binding = _query_one(bindings, DataFilter("workspace_id", "eq", workspace_id))
                    if (not isinstance(snapshot, Mapping) or not artifact_id or not architecture or not binding
                            or binding.fields.get("pending_revision_id") != revision_id
                            or binding.fields.get("target_template_id") != artifact_id):
                        raise ValueError("workspace environment start binding differs")
                    idle_timeout = snapshot.get("idle_timeout_seconds")
                    recovery = snapshot.get("storage_recovery") is True
                    bindings.update(binding.key, UpdateRecord({
                        **({"current_template_id": artifact_id, "active_revision_id": revision_id} if not recovery else {}),
                        "target_template_id": None, "pending_revision_id": None,
                        "resolved_arch": architecture, "state": "current", "target_assigned_at": None,
                        "upgrade_deadline": None, "last_error_code": "",
                    }), expected_version=binding.version)
                    workspace_changes.update({"idle_timeout_seconds": idle_timeout,
                                              "storage_recovery_mode": recovery,
                                              **({"runtime_template_version_id": artifact_id,
                                                  "volume_capacity_bytes": snapshot["disk_bytes"]} if not recovery else {})})
                if type(idle_timeout) is not int or type(max_runtime) is not int:
                    raise ValueError("workspace runtime limits 无效")
                workspace_changes.update({
                    "last_started_at": now,
                    "stopped_at": None,
                    "last_activity_at": now,
                    "idle_deadline": now + timedelta(seconds=idle_timeout),
                    "max_run_deadline": now + timedelta(seconds=max_runtime),
                    # 工作区重新启动时重置 stop_notice 去重戳，允许下一轮预警。
                    "stop_notice_sent_at": None,
                })
            elif kind == "stop":
                workspace_changes["stopped_at"] = now
                if workspace.fields.get("storage_recovery_mode"):
                    workspace_changes["storage_recovery_mode"] = False
                bindings = transaction.repository("WorkspaceImageBinding")
                binding = _query_one(bindings, DataFilter("workspace_id", "eq", workspace_id))
                if binding and binding.fields.get("pending_revision_id"):
                    bindings.update(binding.key, UpdateRecord({
                        "target_template_id": None, "pending_revision_id": None,
                        "target_assigned_at": None, "state": "current",
                    }), expected_version=binding.version)
                self._release_runtime_facts(
                    transaction, workspace_id=workspace_id, now=now, reason="workspace_stopped"
                )
            elif kind == "delete":
                from ..services.terminal_storage import enqueue_terminal_zero
                if dict(result) != {"volume_deleted": True}:
                    raise ValueError("workspace native volume deletion receipt is invalid")
                workspace_changes["deleted_at"] = now
                workspace_changes.update(enqueue_terminal_zero(transaction, workspace=workspace,
                    operation_id=operation_id, now=now))
                self._enqueue_storage_release(
                    transaction,
                    workspace=workspace,
                    workspace_id=workspace_id,
                    now=now,
                )
                self._release_runtime_facts(
                    transaction, workspace_id=workspace_id, now=now, reason="workspace_deleted"
                )
            workspace = workspaces.update(
                workspace.key,
                UpdateRecord(workspace_changes),
                expected_version=expected_version,
            )
            attempts = operation.fields.get("attempts")
            if type(attempts) is not int or attempts < 0:
                raise ValueError("operation attempts 无效")
            operation = operations.update(
                operation.key,
                UpdateRecord({
                    "state": next_operation_state,
                    "result_json": dict(result),
                    **({'runtime_start_cleanup_state': 'complete'} if kind == 'start' else {}),
                    "attempts": attempts + 1,
                    "started_at": operation.fields.get("started_at") or now,
                    "completed_at": now,
                }),
                expected_version=_version(operation, "operation"),
            )
            return self._result(workspace, operation)

    def reject_save_blocked_stop(
        self, *, operation_id: str, workspace_id: str,
        checkpoint: Mapping[str, object], now: datetime,
    ) -> dict[str, object]:
        """拒绝被存档阻塞的停止操作：按原因回退工作区状态并登记自动重试（空闲超时）。"""
        with self.__data.transaction() as transaction:
            operations = transaction.repository("WorkspaceOperation")
            workspaces = transaction.repository("Workspace")
            operation = operations.get(key=RecordKey(operation_id))
            workspace = workspaces.get(key=RecordKey(workspace_id))
            if (operation is None or workspace is None
                    or operation.fields.get("workspace_id") != workspace_id
                    or operation.fields.get("kind") != "stop"):
                raise ValueError("save-blocked stop operation is unavailable")
            if operation.fields.get("state") == "failed" and operation.fields.get("error_code") == "runtime_stop_save_blocked":
                return self._result(workspace, operation)
            reason = (operation.fields.get("request_json") or {}).get("reason") or "user_requested"
            stored = (operation.fields.get("result_json") or {}).get("runtime_stop_binding")
            if (operation.fields.get("state") != "running"
                    or reason not in {"user_requested", "idle_timeout"}
                    or stored != dict(checkpoint)):
                raise ValueError("save-blocked stop operation binding differs")
            retry_result = {}
            if not self._has_newer_operation(operations, operation, workspace_id):
                binding = _query_one(transaction.repository("WorkspaceRuntimeBinding"),
                                     DataFilter("workspace_id", "eq", workspace_id))
                if (binding is None or binding.fields.get("runtime_state") != "active"
                        or binding.fields.get("lease_id") != checkpoint["lease_id"]
                        or binding.fields.get("placement_version") != checkpoint["placement_version"]
                        or workspace.fields.get("state") != "stopping"
                        or workspace.fields.get("desired_state") != "stopped"):
                    raise ValueError("save-blocked stop workspace binding differs")
                target = "idle" if reason == "idle_timeout" else "running"
                changes = {"state": transition_workspace("stopping", target), "desired_state": "running"}
                if reason == "idle_timeout":
                    idle_timeout = workspace.fields.get("idle_timeout_seconds")
                    if type(idle_timeout) is not int or idle_timeout < 1:
                        raise ValueError("workspace idle timeout is invalid")
                    retry_at = now + timedelta(seconds=_IDLE_STOP_SAVE_RETRY_SECONDS)
                    # Keep last_activity/max_run_deadline and the existing stop
                    # notice timestamp: this is a retry in the same idle episode.
                    changes["idle_deadline"] = retry_at
                    existing_result = operation.fields.get("result_json")
                    retry_result = {"result_json": {
                        **(existing_result if isinstance(existing_result, Mapping) else {}),
                        "automatic_stop_retry": {
                            "reason": "idle_timeout",
                            "retry_at": retry_at.isoformat(),
                            "retry_seconds": _IDLE_STOP_SAVE_RETRY_SECONDS,
                        },
                    }}
                workspace = workspaces.update(workspace.key, UpdateRecord(changes), expected_version=_version(workspace, "workspace"))
            operation = operations.update(operation.key, UpdateRecord({
                "state": transition_operation("running", "failed"),
                "error_code": "runtime_stop_save_blocked",
                "error_message": "Workspace is still running. Save all documents and retry stopping.",
                "completed_at": now,
                **retry_result,
            }), expected_version=_version(operation, "operation"))
            return self._result(workspace, operation)

    def fail_operation(
        self,
        *,
        operation_id: str,
        workspace_id: str,
        error_code: str,
        error_message: str,
        now: datetime,
        storage_reservation_id: object = None,
        error_details: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        """将操作标记为失败：处理被取代操作、create 存储释放、start 授权吊销与状态回退。"""
        with self.__data.transaction() as transaction:
            operations = transaction.repository("WorkspaceOperation")
            operation = operations.get(key=RecordKey(operation_id))
            workspaces = transaction.repository("Workspace")
            workspace = workspaces.get(key=RecordKey(workspace_id))
            if operation is None or operation.fields.get("workspace_id") != workspace_id:
                raise ValueError("operation is unavailable")
            if workspace is None:
                raise ValueError("workspace is unavailable")
            operation_state = operation.fields.get("state")
            if operation_state == "failed":
                return self._result(workspace, operation)
            if operation_state in {"succeeded", "cancelled"}:
                return self._result(workspace, operation)
            current_workspace_version = _version(workspace, "workspace")
            operation_kind = operation.fields.get("kind")
            failure_result = {}
            if error_details is not None:
                if operation_kind != 'start':
                    raise ValueError('only start operations may persist runtime capacity details')
                previous_result = operation.fields.get('result_json')
                failure_result = {'result_json': {**(previous_result if isinstance(previous_result, Mapping) else {}),
                                                   'start_failure_details': dict(error_details)}}
            desired_state = {
                "create": "deleted",
                "start": "running",
                "stop": "stopped",
                "delete": "deleted",
            }.get(operation_kind)
            if desired_state is None:
                raise ValueError("operation kind rejects failure")
            if self._has_newer_operation(operations, operation, workspace_id):
                attempts = operation.fields.get('attempts')
                if type(attempts) is not int or attempts < 0:
                    raise ValueError('operation attempts is invalid')
                operation = operations.update(operation.key, UpdateRecord({
                    'state': 'failed', 'error_code': error_code, 'error_message': error_message, **failure_result,
                    'attempts': attempts + 1, 'started_at': operation.fields.get('started_at') or now, 'completed_at': now,
                }), expected_version=operation.version)
                if operation_kind == 'start':
                    revoke_start_grants(transaction, workspace_id=workspace_id, operation_id=operation_id, now=now)
                revision_id = operation.fields.get("env_revision_id")
                if revision_id:
                    bindings = transaction.repository("WorkspaceImageBinding")
                    binding = _query_one(bindings, DataFilter("workspace_id", "eq", workspace_id))
                    if binding and binding.fields.get("pending_revision_id") == revision_id:
                        bindings.update(binding.key, UpdateRecord({
                            "target_template_id": None, "pending_revision_id": None,
                            "target_assigned_at": None, "state": "current",
                        }), expected_version=binding.version)
                return self._result(workspace, operation)
            try:
                next_operation_state = transition_operation(str(operation_state), "failed")
                next_workspace_state = transition_workspace(
                    str(workspace.fields.get("state")), "failed"
                )
            except InvalidStateTransition as exc:
                raise ValueError("operation state rejects failure") from exc
            if operation.fields.get("kind") == "create":
                self._enqueue_storage_release(
                    transaction,
                    workspace=workspace,
                    workspace_id=workspace_id,
                    now=now,
                    reservation_id_override=storage_reservation_id,
                )
            workspace = workspaces.update(
                workspace.key,
                UpdateRecord({
                    "state": next_workspace_state,
                    "desired_state": desired_state,
                }),
                expected_version=current_workspace_version,
            )
            attempts = operation.fields.get("attempts")
            if type(attempts) is not int or attempts < 0:
                raise ValueError("operation attempts 无效")
            operation = operations.update(
                operation.key,
                UpdateRecord({
                    "state": next_operation_state,
                    "error_code": error_code,
                    "error_message": error_message,
                    **failure_result,
                    "attempts": attempts + 1,
                    "started_at": operation.fields.get("started_at") or now,
                    "completed_at": now,
                }),
                expected_version=_version(operation, "operation"),
            )
            if operation_kind == "start":
                revoke_start_grants(transaction, workspace_id=workspace_id, operation_id=operation_id, now=now)
                if operation.fields.get('runtime_start_cleanup_state') != 'pending':
                    release_start_facts(transaction, workspace_id=workspace_id, operation_id=operation_id,
                        now=now, confirmed_lease_id=None)
            return self._result(workspace, operation)


__all__ = ["WorkspaceLifecycleRepository"]
