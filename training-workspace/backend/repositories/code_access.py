from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from src.plugin_sdk.data import CreateRecord, DataClient, DataFilter, DataQuery, DataSort, RecordDTO, RecordKey, UpdateRecord

from ..exceptions import WorkspaceCodeAccessPending, WorkspaceConflictError, WorkspaceProtocolError


_FIELDS = ('project_id', 'owner_user_id', 'state', 'deleted_at')
_POLICY_FIELDS = ('workspace_id', 'project_id', 'owner_user_id', 'source_version', 'role', 'applied_version')
_BINDING_FIELDS = ('workspace_id', 'project_id', 'code_repository_id', 'deploy_key_state')
_ROLES = {'unverified', 'read', 'removed', 'write', 'admin'}


def _uuid(value: object) -> str:
    try:
        if type(value) is not str or str(UUID(value)) != value:
            raise ValueError
    except (ValueError, TypeError, AttributeError) as error:
        raise WorkspaceProtocolError('code access resource identity is invalid') from error
    return value


@dataclass(frozen=True, slots=True)
class WorkspaceCodeAccess:
    workspace_id: str
    project_id: str
    owner_user_id: int
    state: str
    version: int
    access_version: int
    access_role: str
    applied_version: int

    @classmethod
    def parse(cls, workspace: RecordDTO, policy: RecordDTO | None) -> "WorkspaceCodeAccess":
        fields = workspace.fields
        if (set(fields) != set(_FIELDS) or type(fields['owner_user_id']) is not int or fields['owner_user_id'] < 1
                or type(fields['state']) is not str or type(workspace.version) is not int or workspace.version < 1):
            raise WorkspaceProtocolError('workspace code access identity is invalid')
        workspace_id, project_id = _uuid(str(workspace.key.id)), _uuid(fields['project_id'])
        source, role, applied = 0, 'unverified', 0
        if policy is not None:
            p = policy.fields
            if (set(p) != set(_POLICY_FIELDS) or p['workspace_id'] != workspace_id or p['project_id'] != project_id
                    or p['owner_user_id'] != fields['owner_user_id'] or type(p['source_version']) is not int or p['source_version'] < 0
                    or type(p['applied_version']) is not int or not 0 <= p['applied_version'] <= p['source_version']
                    or type(p['role']) is not str or p['role'] not in _ROLES):
                raise WorkspaceProtocolError('workspace code access policy is invalid')
            source, role, applied = p['source_version'], p['role'], p['applied_version']
        return cls(workspace_id, project_id, fields['owner_user_id'], fields['state'], workspace.version, source, role, applied)


class WorkspaceCodeAccessRepository:
    def __init__(self, data: DataClient):
        if type(data) is not DataClient:
            raise TypeError('code access data must be DataClient')
        self._data = data

    @staticmethod
    def _rows(repository, *, project_id: str, fields: tuple[str, ...], user_id: int | None = None):
        filters = [DataFilter('project_id', 'eq', project_id)]
        if user_id is not None:
            filters.append(DataFilter('owner_user_id', 'eq', user_id))
        rows, seen = [], set()
        total, page_number = None, 1
        while True:
            page = repository.list(DataQuery(filters=tuple(filters), ordering=(DataSort('id'),), page=page_number, page_size=200, select=fields))
            if type(page.total) is not int or not 0 <= page.total <= 10000 or total is not None and total != page.total:
                raise WorkspaceProtocolError('code access resource set changed or exceeds its bound')
            total = page.total
            for row in page.records:
                identity = str(row.key.id)
                if identity in seen:
                    raise WorkspaceProtocolError('code access resource identities are duplicated')
                seen.add(identity)
                rows.append(row)
            if len(rows) == total:
                break
            if not page.records or len(rows) > total:
                raise WorkspaceProtocolError('code access resource set is incomplete')
            page_number += 1
        return tuple(rows)

    @staticmethod
    def _policy(repository, workspace_id: str) -> RecordDTO | None:
        page = repository.list(DataQuery(filters=(DataFilter('workspace_id', 'eq', workspace_id),), page_size=2, select=_POLICY_FIELDS))
        if type(page.total) is not int or page.total not in {0, 1} or len(page.records) != page.total:
            raise WorkspaceProtocolError('workspace code access policy set is invalid')
        return page.records[0] if page.records else None

    def workspaces(self, project_id: str, *, user_id: int | None = None) -> tuple[WorkspaceCodeAccess, ...]:
        project_id = _uuid(project_id)
        if user_id is not None and (type(user_id) is not int or user_id < 1):
            raise WorkspaceProtocolError('code access user is invalid')
        rows = self._rows(self._data.repository('Workspace'), project_id=project_id, user_id=user_id, fields=_FIELDS)
        policies = self._rows(self._data.repository('WorkspaceCodeAccessPolicy'), project_id=project_id, user_id=user_id, fields=_POLICY_FIELDS)
        by_workspace = {}
        for policy in policies:
            identity = policy.fields['workspace_id']
            if identity in by_workspace:
                raise WorkspaceProtocolError('workspace code access policies are duplicated')
            by_workspace[identity] = policy
        result = []
        for row in rows:
            if row.fields['deleted_at'] is not None or row.fields['state'] == 'deleted':
                continue
            fact = WorkspaceCodeAccess.parse(row, by_workspace.get(str(row.key.id)))
            if fact.project_id != project_id or user_id is not None and fact.owner_user_id != user_id:
                raise WorkspaceProtocolError('workspace code access scope differs')
            result.append(fact)
        return tuple(result)

    def binding(self, workspace_id: str, project_id: str) -> RecordDTO | None:
        page = self._data.repository('WorkspaceGitBinding').list(DataQuery(filters=(DataFilter('workspace_id', 'eq', _uuid(workspace_id)),), page_size=2, select=_BINDING_FIELDS))
        if type(page.total) is not int or page.total not in {0, 1} or len(page.records) != page.total:
            raise WorkspaceProtocolError('workspace code binding set is invalid')
        if not page.records:
            return None
        row = page.records[0]
        if row.fields['workspace_id'] != workspace_id or row.fields['project_id'] != project_id:
            raise WorkspaceProtocolError('workspace code binding scope differs')
        _uuid(row.fields['code_repository_id'])
        return row

    def begin(self, workspace: WorkspaceCodeAccess, *, role: str, version: int) -> WorkspaceCodeAccess | None:
        if type(role) is not str or role not in _ROLES - {'unverified'} or type(version) is not int or not 1 <= version < 2**63:
            raise WorkspaceProtocolError('code access policy is invalid')
        with self._data.transaction() as transaction:
            row = transaction.repository('Workspace').get(key=RecordKey(workspace.workspace_id), select=_FIELDS)
            if row is None or row.fields['deleted_at'] is not None or row.fields['state'] == 'deleted':
                return None
            policies = transaction.repository('WorkspaceCodeAccessPolicy')
            policy = self._policy(policies, workspace.workspace_id)
            current = WorkspaceCodeAccess.parse(row, policy)
            if current.project_id != workspace.project_id or current.owner_user_id != workspace.owner_user_id:
                raise WorkspaceProtocolError('code access workspace ownership changed')
            if current.access_version > version:
                return None
            if current.access_version == version:
                if current.access_role != role:
                    raise WorkspaceConflictError('code access policy version conflicts')
                return current
            if policy is None:
                updated = policies.create(CreateRecord({'workspace_id': current.workspace_id, 'project_id': current.project_id,
                    'owner_user_id': current.owner_user_id, 'source_version': version, 'role': role, 'applied_version': 0}),
                    idempotency_key=f'workspace-code-policy:{current.workspace_id}', select=_POLICY_FIELDS)
            else:
                updated = policies.update(policy.key, UpdateRecord({'source_version': version, 'role': role}), expected_version=policy.version, select=_POLICY_FIELDS)
            return WorkspaceCodeAccess.parse(row, updated)

    def complete(self, workspace: WorkspaceCodeAccess, *, role: str, version: int, key_state: str) -> None:
        if key_state not in {'pending', 'active', 'verified', 'revoking', 'revoked'}:
            raise WorkspaceProtocolError('code access key state is invalid')
        with self._data.transaction() as transaction:
            row = transaction.repository('Workspace').get(key=RecordKey(workspace.workspace_id), select=_FIELDS)
            if row is None:
                return
            policies = transaction.repository('WorkspaceCodeAccessPolicy')
            policy = self._policy(policies, workspace.workspace_id)
            current = WorkspaceCodeAccess.parse(row, policy)
            if current.access_version > version:
                return
            if policy is None or current.access_version != version or current.access_role != role:
                raise WorkspaceConflictError('code access policy changed during application')
            page = transaction.repository('WorkspaceGitBinding').list(DataQuery(filters=(DataFilter('workspace_id', 'eq', current.workspace_id),), page_size=2, select=_BINDING_FIELDS))
            if page.total != 1 or len(page.records) != 1 or page.records[0].fields['project_id'] != current.project_id:
                raise WorkspaceProtocolError('code access binding is unavailable')
            binding = page.records[0]
            if binding.fields['deploy_key_state'] != key_state:
                transaction.repository('WorkspaceGitBinding').update(binding.key, UpdateRecord({'deploy_key_state': key_state}), expected_version=binding.version)
            policies.update(policy.key, UpdateRecord({'applied_version': version}), expected_version=policy.version)

    def pending_users(self, project_id: str, version: int) -> set[int]:
        result = set()
        bindings = {}
        for row in self._rows(self._data.repository('WorkspaceGitBinding'), project_id=project_id, fields=_BINDING_FIELDS):
            identity = _uuid(row.fields['workspace_id'])
            if row.fields['project_id'] != project_id or identity in bindings:
                raise WorkspaceProtocolError('workspace code bindings are inconsistent')
            bindings[identity] = row
        for workspace in self.workspaces(project_id):
            binding = bindings.get(workspace.workspace_id)
            if workspace.access_version < version or workspace.applied_version < version or binding is None:
                result.add(workspace.owner_user_id)
            elif workspace.access_role in {'read', 'removed'} and binding.fields['deploy_key_state'] in {'active', 'verified', 'pending'}:
                result.add(workspace.owner_user_id)
            elif workspace.access_role in {'write', 'admin'} and binding.fields['deploy_key_state'] in {'revoked', 'revoking'}:
                result.add(workspace.owner_user_id)
        return result

    def assert_writable(self, workspace_id: str, required_version: int) -> None:
        row = self._data.repository('Workspace').get(key=RecordKey(_uuid(workspace_id)), select=_FIELDS)
        if row is None:
            raise WorkspaceConflictError('workspace code access is unavailable')
        policy = self._policy(self._data.repository('WorkspaceCodeAccessPolicy'), workspace_id)
        fact = WorkspaceCodeAccess.parse(row, policy)
        if fact.access_version < required_version or fact.applied_version < required_version or fact.access_role not in {'write', 'admin'}:
            raise WorkspaceCodeAccessPending('workspace code access reconciliation is pending')
