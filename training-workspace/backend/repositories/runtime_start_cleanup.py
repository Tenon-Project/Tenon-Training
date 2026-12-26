from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID

from src.plugin_sdk.data import DataClient, DataFilter, DataQuery, DataSort, PageDTO, RecordDTO, RecordKey, UpdateRecord


def canonical_id(value: object) -> str:
    if type(value) is not str or str(UUID(value)) != value:
        raise ValueError('runtime start cleanup identity is invalid')
    return value


@dataclass(frozen=True)
class RuntimeStartCleanup:
    workspace_id: str
    operation_id: str
    version: int

    def __post_init__(self) -> None:
        canonical_id(self.workspace_id)
        canonical_id(self.operation_id)
        if type(self.version) is not int or self.version < 1:
            raise ValueError('runtime start cleanup version is invalid')

    @property
    def request(self) -> dict[str, object]:
        return {'workspace_id': self.workspace_id, 'request_id': self.operation_id,
            'idempotency_key': f'workspace-runtime-start:{self.operation_id}'}


@dataclass(frozen=True)
class RuntimeStartCleanupBatch:
    items: tuple[RuntimeStartCleanup, ...]
    next_cursor: str | None


@dataclass(frozen=True)
class RuntimeStartCancellation:
    workspace_id: str
    request_id: str
    state: str
    lease_id: str | None
    fencing_epoch: int
    placement_version: int
    forced_with_unsaved_risk: bool

    def __post_init__(self) -> None:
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
        fields = {'workspace_id', 'request_id', 'state', 'lease_id', 'fencing_epoch', 'placement_version', 'forced_with_unsaved_risk'}
        if type(value) is not dict or set(value) != fields or value['workspace_id'] != workspace_id or value['request_id'] != operation_id:
            raise ValueError('runtime cancellation response is invalid')
        return cls(**value)


def _checkpoint(row: RecordDTO) -> RuntimeStartCleanup:
    if type(row) is not RecordDTO or row.fields['kind'] != 'start' or type(row.fields['result_json']) is not dict:
        raise ValueError('runtime start cleanup checkpoint is invalid')
    item = RuntimeStartCleanup(row.fields['workspace_id'], row.key.id, row.version)
    request = row.fields['result_json'].get('runtime_start_request')
    if type(request) is not dict or request != item.request:
        raise ValueError('runtime start cleanup request differs')
    return item


class WorkspaceRuntimeStartCleanupRepository:
    def __init__(self, data: DataClient) -> None:
        if type(data) is not DataClient:
            raise TypeError('runtime start cleanup data client is invalid')
        self._data = data

    def reserve(self, *, operation_id: str, workspace_id: str) -> None:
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
        """Keep one bounded progress marker in the original operation checkpoint."""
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
                return  # Concurrent cancel/stop wins; never resurrect progress.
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
