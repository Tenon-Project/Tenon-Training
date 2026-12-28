"""运行时启动失败后的清理检查点仓储：登记待清理项并凭取消证明收尾。

清理请求以操作 ID 派生幂等键，检查点内固化原始请求，避免清理与重试错配。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID

from src.plugin_sdk.data import DataClient, DataFilter, DataQuery, DataSort, PageDTO, RecordDTO, RecordKey, UpdateRecord


def canonical_id(value: object) -> str:
    """校验取值为规范化 UUID 字符串。"""
    if type(value) is not str or str(UUID(value)) != value:
        raise ValueError('runtime start cleanup identity is invalid')
    return value


@dataclass(frozen=True)
class RuntimeStartCleanup:
    """一条启动清理待办，绑定工作区、启动操作与其记录版本。"""

    workspace_id: str
    operation_id: str
    version: int

    def __post_init__(self) -> None:
        """在构造时校验身份与版本号合法性。"""
        canonical_id(self.workspace_id)
        canonical_id(self.operation_id)
        if type(self.version) is not int or self.version < 1:
            raise ValueError('runtime start cleanup version is invalid')

    @property
    def request(self) -> dict[str, object]:
        """返回清理请求载荷，含由操作 ID 派生的幂等键。"""
        return {'workspace_id': self.workspace_id, 'request_id': self.operation_id,
            'idempotency_key': f'workspace-runtime-start:{self.operation_id}'}


@dataclass(frozen=True)
class RuntimeStartCleanupBatch:
    """一页清理待办及其续读游标。"""

    items: tuple[RuntimeStartCleanup, ...]
    next_cursor: str | None


@dataclass(frozen=True)
class RuntimeStartCancellation:
    """运行时取消的事实证明，含租约、围栏纪元与放置版本。"""

    workspace_id: str
    request_id: str
    state: str
    lease_id: str | None
    fencing_epoch: int
    placement_version: int
    forced_with_unsaved_risk: bool

    def __post_init__(self) -> None:
        """在构造时校验状态、围栏与缺席证明的自洽性。"""
        canonical_id(self.workspace_id)
        canonical_id(self.request_id)
        if type(self.state) is not str or self.state not in {'cancelled', 'pending'} or type(self.forced_with_unsaved_risk) is not bool:
            raise ValueError('runtime cancellation state is invalid')
        if any(type(value) is not int or not 0 <= value < 2**63 for value in (self.fencing_epoch, self.placement_version)):
            raise ValueError('runtime cancellation fencing is invalid')
        if self.lease_id is None:
            if self.state != 'cancelled' or self.fencing_epoch or self.placement_version or self.forced_with_unsaved_risk:
                raise ValueError('runtime cancellation absence proof is invalid')
        else:
            canonical_id(self.lease_id)
            if self.fencing_epoch < 1 or self.placement_version < 1:
                raise ValueError('runtime cancellation fencing is invalid')

    @classmethod
    def parse(cls, value: object, *, workspace_id: str, operation_id: str) -> 'RuntimeStartCancellation':
        """从宿主响应构造取消证明，字段集合与身份须完全匹配。

        Args:
            value: 宿主返回的取消事实字典。
            workspace_id: 期望的工作区标识。
            operation_id: 期望的启动操作标识。

        Returns:
            冻结的取消证明。

        Raises:
            ValueError: 响应类型、字段集合或身份不匹配时抛出。
        """
        fields = {'workspace_id', 'request_id', 'state', 'lease_id', 'fencing_epoch', 'placement_version', 'forced_with_unsaved_risk'}
        if type(value) is not dict or set(value) != fields or value['workspace_id'] != workspace_id or value['request_id'] != operation_id:
            raise ValueError('runtime cancellation response is invalid')
        return cls(**value)


def _checkpoint(row: RecordDTO) -> RuntimeStartCleanup:
    """从操作记录还原清理检查点，并校验固化的请求一致。"""
    if type(row) is not RecordDTO or row.fields['kind'] != 'start' or type(row.fields['result_json']) is not dict:
        raise ValueError('runtime start cleanup checkpoint is invalid')
    item = RuntimeStartCleanup(row.fields['workspace_id'], row.key.id, row.version)
    request = row.fields['result_json'].get('runtime_start_request')
    if type(request) is not dict or request != item.request:
        raise ValueError('runtime start cleanup request differs')
    return item


class WorkspaceRuntimeStartCleanupRepository:
    """启动清理待办的持久化仓储，负责登记、翻页与收尾。"""

    def __init__(self, data: DataClient) -> None:
        """绑定数据客户端，类型不符立即拒绝。"""
        if type(data) is not DataClient:
            raise TypeError('runtime start cleanup data client is invalid')
        self._data = data

    def reserve(self, *, operation_id: str, workspace_id: str) -> None:
        """在启动操作检查点内登记清理请求，已登记时幂等跳过。

        Args:
            operation_id: 启动操作标识。
            workspace_id: 目标工作区标识。

        Raises:
            ValueError: 操作或工作区状态已不是启动中，或检查点非法时抛出。
        """
        canonical_id(operation_id)
        canonical_id(workspace_id)
        with self._data.transaction() as transaction:
            operations = transaction.repository('WorkspaceOperation')
            row = operations.get(key=RecordKey(operation_id))
            workspace = transaction.repository('Workspace').get(key=RecordKey(workspace_id), select=('state', 'desired_state'))
            if row is None or row.fields['workspace_id'] != workspace_id or row.fields['kind'] != 'start' or row.fields['state'] != 'running' or workspace is None or workspace.fields != {'state': 'starting', 'desired_state': 'running'}:
                raise ValueError('runtime prepare operation is no longer current')
            result = row.fields['result_json']
            if type(result) is not dict:
                raise ValueError('runtime prepare checkpoint is invalid')
            if 'runtime_start_request' in result:
                _checkpoint(row)
                return
            result = {**result, 'runtime_start_request': RuntimeStartCleanup(workspace_id, operation_id, row.version).request}
            operations.update(row.key, UpdateRecord({'result_json': result, 'runtime_start_cleanup_state': 'pending'}), expected_version=row.version)

    def set_image_preparation_pending(self, *, operation_id: str, workspace_id: str,
                                      pending: bool, now: datetime) -> None:
        """在原操作检查点内维护一个有界的镜像准备进度标记。

        Args:
            operation_id: 启动操作标识。
            workspace_id: 目标工作区标识。
            pending: True 表示进入准备中，False 表示准备结束。
            now: 当前时刻，须带时区。

        Raises:
            ValueError: 进度参数非法或检查点缺失时抛出。
        """
        canonical_id(operation_id)
        canonical_id(workspace_id)
        if type(pending) is not bool or not isinstance(now, datetime) or now.tzinfo is None:
            raise ValueError('runtime image preparation progress is invalid')
        with self._data.transaction() as transaction:
            operations = transaction.repository('WorkspaceOperation')
            row = operations.get(key=RecordKey(operation_id))
            workspace = transaction.repository('Workspace').get(key=RecordKey(workspace_id), select=('state', 'desired_state'))
            if (row is None or row.fields['workspace_id'] != workspace_id or row.fields['kind'] != 'start'
                    or row.fields['state'] != 'running' or workspace is None
                    or workspace.fields != {'state': 'starting', 'desired_state': 'running'}):
                return  # 并发的取消或停止优先；绝不复活进度标记。
            result = row.fields['result_json']
            if type(result) is not dict or 'runtime_start_request' not in result:
                raise ValueError('runtime image preparation checkpoint is invalid')
            _checkpoint(row)
            if pending and 'image_preparation_started_at' not in result:
                result = {**result, 'image_preparation_started_at': now.astimezone(timezone.utc).isoformat()}
            elif not pending and 'image_preparation_started_at' in result:
                result = {key: value for key, value in result.items() if key != 'image_preparation_started_at'}
            else:
                return
            operations.update(row.key, UpdateRecord({'result_json': result}), expected_version=row.version)

    def pending(self, *, after_id: str | None = None) -> RuntimeStartCleanupBatch:
        """按游标翻下一页待清理项。

        Args:
            after_id: 续读起点，取上一页最后一条的操作标识。

        Returns:
            含本页待办与续读游标的批次；无更多数据时游标为 None。

        Raises:
            ValueError: 游标非法或分页响应形态不合契约时抛出。
        """
        filters = [DataFilter('kind', 'eq', 'start'), DataFilter('state', 'in', ('failed', 'cancelled')),
            DataFilter('runtime_start_cleanup_state', 'eq', 'pending')]
        if after_id is not None:
            filters.append(DataFilter('id', 'gt', canonical_id(after_id)))
        page = self._data.repository('WorkspaceOperation').list(DataQuery(filters=tuple(filters), ordering=(DataSort('id'),), page_size=100))
        if type(page) is not PageDTO or len(page.records) != min(page.total, 100):
            raise ValueError('runtime start cleanup query is invalid')
        items = tuple(_checkpoint(row) for row in page.records)
        return RuntimeStartCleanupBatch(items, items[-1].operation_id if page.total > len(items) else None)

    def complete(self, item: RuntimeStartCleanup, proof: RuntimeStartCancellation, *, now: datetime) -> None:
        """凭取消证明释放启动占用事实，并把清理状态标记为完成。

        Args:
            item: 待清理项，须与检查点一致。
            proof: 已取消的运行时证明。
            now: 当前时刻，须带时区与偏移。

        Raises:
            TypeError: 待清理项类型非法时抛出。
            ValueError: 证明不匹配、时钟非法、操作状态或检查点已变化时抛出。
        """
        if type(item) is not RuntimeStartCleanup:
            raise TypeError('runtime start cleanup item is invalid')
        if type(proof) is not RuntimeStartCancellation or proof.state != 'cancelled' or proof.workspace_id != item.workspace_id or proof.request_id != item.operation_id:
            raise ValueError('runtime start cleanup proof differs')
        if type(now) is not datetime or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError('runtime start cleanup clock is invalid')
        with self._data.transaction() as transaction:
            operations = transaction.repository('WorkspaceOperation')
            row = operations.get(key=RecordKey(item.operation_id))
            if row is None or row.fields['state'] not in {'failed', 'cancelled'}:
                raise ValueError('runtime start cleanup operation changed')
            if _checkpoint(row) != item:
                raise ValueError('runtime start cleanup checkpoint changed')
            from .runtime_start_facts import release_start_facts

            release_start_facts(transaction, workspace_id=item.workspace_id, operation_id=item.operation_id,
                now=now, confirmed_lease_id=proof.lease_id)
            operations.update(row.key, UpdateRecord({'runtime_start_cleanup_state': 'complete'}), expected_version=row.version)
