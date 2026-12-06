from __future__ import annotations

from datetime import datetime
from uuid import UUID

from src.plugin_sdk.data import DataFilter, DataQuery, DataSort, PageDTO, RecordDTO, UpdateRecord


def _rows(repository, filters, *, maximum=100):
    page = repository.list(DataQuery(filters=tuple(filters), ordering=(DataSort('id'),), page_size=maximum))
    if type(page) is not PageDTO or page.total != len(page.records) or page.total > maximum:
        raise ValueError('runtime start fact set is incomplete')
    return page.records


def _owned_binding(transaction, workspace_id: str, operation_id: str) -> RecordDTO | None:
    rows = _rows(transaction.repository('WorkspaceRuntimeBinding'), [DataFilter('workspace_id', 'eq', workspace_id)], maximum=1)
    if not rows or rows[0].fields.get('runtime_operation_id') != operation_id:
        return None
    return rows[0]


def revoke_start_grants(transaction, *, workspace_id: str, operation_id: str, now: datetime) -> None:
    binding = _owned_binding(transaction, workspace_id, operation_id)
    lease_id = binding.fields.get('lease_id') if binding is not None else None
    for model in ('WorkspaceCapabilityGrant', 'WorkspaceCredentialGrant'):
        repository = transaction.repository(model)
        base = [DataFilter('workspace_id', 'eq', workspace_id), DataFilter('revoked_at', 'is_null', True)]
        if lease_id is not None:
            batches = [_rows(repository, [*base, DataFilter('lease_id', 'eq', lease_id)])]
        elif model == 'WorkspaceCapabilityGrant':
            batches = [_rows(repository, [*base, DataFilter('secret_ref', 'eq',
                f'plugin-secret://training-workspace/runtime-capability/workspace-{workspace_id}-{operation_id}-{suffix}')])
                for suffix in ('active', 'inference')]
        else:
            batches = []
        for rows in batches:
            for row in rows:
                repository.update(row.key, UpdateRecord({'revoked_at': now, 'revoke_reason': 'workspace_start_failed'}), expected_version=row.version)


def release_start_facts(transaction, *, workspace_id: str, operation_id: str, now: datetime, confirmed_lease_id: str | None) -> None:
    binding = _owned_binding(transaction, workspace_id, operation_id)
    if binding is not None:
        current_lease = binding.fields.get('lease_id')
        if current_lease is not None and current_lease != confirmed_lease_id:
            raise ValueError('runtime cleanup lease differs from owned binding')
        transaction.repository('WorkspaceRuntimeBinding').update(binding.key, UpdateRecord({
            'lease_id': None, 'runtime_operation_id': None, 'runtime_state': 'released', 'synced_at': now,
        }), expected_version=binding.version)
    repository = transaction.repository('WorkspaceReservation')
    rows = _rows(repository, [DataFilter('workspace_id', 'eq', workspace_id)], maximum=1)
    if rows and rows[0].fields.get('operation_id') == operation_id and rows[0].fields.get('released_at') is None:
        repository.update(rows[0].key, UpdateRecord({'state': 'released', 'released_at': now}), expected_version=rows[0].version)


def pending_runtime_workspace_ids(data_scope, workspace_ids: tuple[str, ...]) -> frozenset[str]:
    if type(workspace_ids) is not tuple or len(workspace_ids) > 10000 or len(set(workspace_ids)) != len(workspace_ids):
        raise ValueError('pending runtime workspace scope is invalid')
    if any(type(value) is not str or str(UUID(value)) != value for value in workspace_ids):
        raise ValueError('pending runtime workspace identity is invalid')
    pending: set[str] = set()
    for offset in range(0, len(workspace_ids), 200):
        batch = workspace_ids[offset:offset + 200]
        queries = (
            ('WorkspaceOperation', [DataFilter('workspace_id', 'in', batch), DataFilter('kind', 'eq', 'start'),
                DataFilter('state', 'in', ('failed', 'cancelled')), DataFilter('runtime_start_cleanup_state', 'eq', 'pending')]),
            ('WorkspaceRuntimeBinding', [DataFilter('workspace_id', 'in', batch), DataFilter('runtime_state', 'in', ('acquiring', 'active', 'stopping'))]),
        )
        for model, filters in queries:
            page_number = 1
            total = None
            while True:
                page = data_scope.repository(model).list(DataQuery(filters=tuple(filters), ordering=(DataSort('id'),),
                    select=('workspace_id',), page=page_number, page_size=100))
                if type(page) is not PageDTO or not 0 <= page.total <= 10000 or total is not None and total != page.total:
                    raise ValueError('pending runtime fact set changed')
                total = page.total
                if len(page.records) != min(100, max(0, total - (page_number - 1) * 100)):
                    raise ValueError('pending runtime fact set is incomplete')
                for row in page.records:
                    if row.fields['workspace_id'] not in batch:
                        raise ValueError('pending runtime fact scope differs')
                    pending.add(row.fields['workspace_id'])
                if page_number * 100 >= total:
                    break
                page_number += 1
    return frozenset(pending)


def pending_failed_runtime_count(data_scope, *, owner_user_id: int) -> int:
    if type(owner_user_id) is not int or owner_user_id < 1:
        raise ValueError('pending runtime owner is invalid')
    workspace_ids: list[str] = []
    page_number = 1
    total = None
    while True:
        page = data_scope.repository('Workspace').list(DataQuery(filters=(DataFilter('owner_user_id', 'eq', owner_user_id),
            DataFilter('state', 'eq', 'failed'), DataFilter('deleted_at', 'is_null', True)),
            select=('owner_user_id',), ordering=(DataSort('id'),), page=page_number, page_size=500))
        if type(page) is not PageDTO or not 0 <= page.total <= 10000 or total is not None and total != page.total:
            raise ValueError('failed runtime workspace set changed')
        total = page.total
        if len(page.records) != min(500, max(0, total - (page_number - 1) * 500)):
            raise ValueError('failed runtime workspace set is incomplete')
        for row in page.records:
            if row.fields['owner_user_id'] != owner_user_id:
                raise ValueError('failed runtime owner differs')
            workspace_ids.append(row.key.id)
        if page_number * 500 >= total:
            break
        page_number += 1
    return len(pending_runtime_workspace_ids(data_scope, tuple(workspace_ids)))
