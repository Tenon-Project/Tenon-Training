from __future__ import annotations

import re
import time
from uuid import UUID

from src.plugin_sdk.errors import PluginConflictError, PluginPermissionError, PluginValidationError

from ..repositories import WorkspaceTrainingSubmissionRepository


def _uuid(value: object) -> str:
    if type(value) is not str:
        raise PluginValidationError('training_workspace.invalid_continuation')
    try:
        if str(UUID(value)) != value:
            raise ValueError
    except ValueError as error:
        raise PluginValidationError('training_workspace.invalid_continuation') from error
    return value


class WorkspaceTrainingContinuation:
    def __init__(self, plugin, *, operation_id: str, workspace_id: str):
        self._plugin = plugin
        self._repository = WorkspaceTrainingSubmissionRepository(plugin.ctx.data)
        self._operation_id = _uuid(operation_id)
        self._workspace_id = _uuid(workspace_id)

    def _facts(self, actor: object):
        try:
            operation = self._repository.continuation(operation_id=self._operation_id, workspace_id=self._workspace_id)
        except (PermissionError, ValueError, LookupError) as error:
            raise PluginPermissionError('training_workspace.continuation_denied') from error
        if type(actor) is not dict or set(actor) != {'user_id', 'username', 'is_superuser'} or type(actor['user_id']) is not int or actor['user_id'] != operation.actor_user_id or type(actor['username']) is not str or actor['is_superuser'] is not False:
            raise PluginPermissionError('training_workspace.continuation_denied')
        return operation

    def _invoke(self, operation, api: str, *args, **kwargs):
        project_id = _uuid(operation.request['project_id'])
        purpose = f'workspace-training:{operation.id}:{api}'
        lease = self._plugin.host_issue_invocation_delegation(caller_plugin_id='training-workspace',
            target_plugin_id='training-core', api_name=api, final_user_id=operation.actor_user_id,
            project_ids=(project_id,), purpose=purpose, expires_at=int(time.time()) + 300)
        try:
            current = self._repository.continuation(operation_id=self._operation_id, workspace_id=self._workspace_id)
        except (PermissionError, ValueError, LookupError) as error:
            raise PluginPermissionError('training_workspace.continuation_denied') from error
        if current.version != operation.version:
            raise PluginConflictError('training_workspace.continuation_changed')
        actor = {'user_id': operation.actor_user_id, 'username': f'user-{operation.actor_user_id}', 'is_superuser': False}
        return self._plugin.call_plugin_api_delegated('training-core', api, lease.reference, purpose, actor, *args, **kwargs)

    def create_snapshot(self, actor: object, **kwargs):
        operation = self._facts(actor)
        if set(kwargs) != {'repository_id', 'ref', 'credential_delegation', 'credential_delegation_key'} or kwargs['repository_id'] != operation.request['repository_id'] or kwargs['ref'] != operation.request['commit_sha'] or kwargs['credential_delegation_key'] != f'workspace-snapshot-{operation.id}' or type(kwargs['credential_delegation']) is not str or not 1 <= len(kwargs['credential_delegation']) <= 8192:
            raise PluginPermissionError('training_workspace.continuation_intent_mismatch')
        return self._invoke(operation, 'training.code_snapshot.create', **kwargs)

    def get_snapshot(self, actor: object, snapshot_id: str):
        operation = self._facts(actor)
        snapshot_id = _uuid(snapshot_id)
        candidates = (operation.result.get('snapshot_id'), operation.request.get('snapshot_id'))
        if any(value not in (None, '') and type(value) is not str for value in candidates) or snapshot_id not in candidates:
            raise PluginPermissionError('training_workspace.continuation_intent_mismatch')
        return self._invoke(operation, 'training.code_snapshot.get', snapshot_id=snapshot_id)

    def submit_job(self, actor: object, value: object):
        operation = self._facts(actor)
        if type(value) is not dict or set(value) != {'project_id', 'workspace_id', 'experiment_id', 'name', 'priority', 'config', 'submitted_via'}:
            raise PluginValidationError('training_workspace.invalid_continuation')
        options = operation.request['options']
        expected = {key: options[key] for key in ('experiment_id', 'name', 'priority')}
        config = value['config']
        if value['project_id'] != operation.request['project_id'] or value['workspace_id'] != self._workspace_id or value['submitted_via'] != 'human' or any(value[key] != expected[key] for key in expected) or type(config) is not dict or not operation.result.get('snapshot_id') or config.get('code_snapshot_id') != operation.result['snapshot_id']:
            raise PluginPermissionError('training_workspace.continuation_intent_mismatch')
        original = dict(options['config'])
        original.pop('code_snapshot_id', None); original.pop('idempotency_key', None)
        actual = {key: item for key, item in config.items() if key not in {'code_snapshot_id', 'idempotency_key'}}
        key = config.get('idempotency_key')
        if actual != original or type(key) is not str or re.fullmatch(r'workspace-training-submit:[0-9a-f]{64}', key) is None:
            raise PluginPermissionError('training_workspace.continuation_intent_mismatch')
        return self._invoke(operation, 'training.job.submit', **value)
