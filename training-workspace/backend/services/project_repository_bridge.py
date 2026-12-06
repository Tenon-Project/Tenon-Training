from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from src.plugin_sdk.runtime import get_actor_user_id, get_caller_plugin_id, get_invocation_project_ids, get_plugin

from ..exceptions import TrainingWorkspaceError, WorkspaceConflictError, WorkspaceForbidden, WorkspaceProtocolError
from .external_url import is_portable_e2e_git_http_enabled
from .provisioning import _REMOTE_FIELDS, _valid_clone_urls
from .scm_membership import enqueue_project_membership


def _id(value: object) -> str:
    if type(value) is not str or str(UUID(value)) != value:
        raise WorkspaceProtocolError('repository identity is invalid')
    return value


def _positive(value: object) -> int:
    if type(value) is not int or not 1 <= value < 2**63:
        raise WorkspaceProtocolError('repository version is invalid')
    return value


def _caller() -> int:
    actor = get_actor_user_id(default=None)
    if get_caller_plugin_id() != 'training-core' or type(actor) is not int or actor < 1:
        raise WorkspaceForbidden('repository bridge requires a delegated Core actor')
    return actor


@dataclass(frozen=True)
class RepositorySpec:
    operation_id: str
    generation: int
    claim_version: int
    project_id: str
    repository_id: str
    name: str
    description: str
    project_name: str
    actor_user_id: int
    membership_version: int
    members: tuple[tuple[int, str], ...]
    has_remote: bool

    @classmethod
    def parse(cls, value: object) -> 'RepositorySpec':
        fields = {'operation_id', 'generation', 'claim_version', 'project_id', 'repository_id', 'repository_name',
            'description', 'project_display_name', 'default_branch', 'actor_user_id', 'membership_version', 'members', 'has_remote'}
        if type(value) is not dict or set(value) != fields or value['default_branch'] != 'main' or type(value['has_remote']) is not bool:
            raise WorkspaceProtocolError('repository spec fields are invalid')
        for key, maximum in (('repository_name', 100), ('description', 500), ('project_display_name', 100)):
            if type(value[key]) is not str or len(value[key]) > maximum or key != 'description' and not value[key]:
                raise WorkspaceProtocolError('repository spec text is invalid')
        if type(value['members']) is not list or not 1 <= len(value['members']) <= 10001:
            raise WorkspaceProtocolError('repository membership policy is invalid')
        members = []
        seen = set()
        for row in value['members']:
            if type(row) is not dict or set(row) != {'user_id', 'role'} or type(row['role']) is not str or row['role'] not in {'admin', 'write', 'read'}:
                raise WorkspaceProtocolError('repository member fields are invalid')
            user_id = _positive(row['user_id'])
            if user_id in seen:
                raise WorkspaceProtocolError('repository membership policy repeats a user')
            seen.add(user_id)
            members.append((user_id, row['role']))
        return cls(_id(value['operation_id']), _positive(value['generation']), _positive(value['claim_version']),
            _id(value['project_id']), _id(value['repository_id']), value['repository_name'], value['description'],
            value['project_display_name'], _positive(value['actor_user_id']), _positive(value['membership_version']),
            tuple(members), value['has_remote'])


def _spec(plugin, payload: object) -> RepositorySpec:
    actor = _caller()
    if type(payload) is not dict or set(payload) != {'operation_id', 'generation', 'claim_version'}:
        raise WorkspaceProtocolError('repository bridge fields are invalid')
    _id(payload['operation_id'])
    _positive(payload['generation'])
    _positive(payload['claim_version'])
    spec = RepositorySpec.parse(plugin.call_plugin_api('training-core', 'training.code_repository.provisioning_spec', dict(payload)))
    if (spec.operation_id, spec.generation, spec.claim_version) != (payload['operation_id'], payload['generation'], payload['claim_version']) or spec.actor_user_id != actor or spec.project_id not in get_invocation_project_ids():
        raise WorkspaceForbidden('repository bridge exceeds delegated scope')
    return spec


def capabilities(payload: object) -> dict[str, object]:
    _caller()
    if type(payload) is not dict or set(payload) != {'project_id'}:
        raise WorkspaceProtocolError('repository capabilities fields are invalid')
    project_id = _id(payload['project_id'])
    if project_id not in get_invocation_project_ids():
        raise WorkspaceForbidden('repository project exceeds delegated scope')
    result = get_plugin('training-workspace').host_call_scm_provider('repository.capabilities', {'project_id': project_id})
    if type(result) is not dict or set(result) != {'project_id', 'available'} or result['project_id'] != project_id or type(result['available']) is not bool:
        raise WorkspaceProtocolError('repository capabilities response is invalid')
    return result


def provision(payload: object) -> dict[str, object]:
    plugin = get_plugin('training-workspace')
    spec = _spec(plugin, payload)
    if spec.has_remote:
        raise WorkspaceProtocolError('repository is already provisioned')
    result = plugin.host_call_scm_provider('repository.create', {'actor': {'user_id': spec.actor_user_id},
        'project_id': spec.project_id, 'project_display_name': spec.project_name, 'code_repository_id': spec.repository_id,
        'repository_name': spec.name, 'description': spec.description, 'default_branch': 'main'})
    if type(result) is not dict or set(result) != _REMOTE_FIELDS or result['owner_plugin_id'] != 'training-workspace' or result['project_id'] != spec.project_id or result['code_repository_id'] != spec.repository_id or result['repository_name'] != spec.name or result['default_branch'] != 'main' or result['state'] != 'active' or result['webhook_ready'] is not True:
        raise WorkspaceProtocolError('SCM repository response scope is invalid')
    if type(result['https_clone_url']) is not str or type(result['ssh_clone_url']) is not str or not _valid_clone_urls(result['https_clone_url'], result['ssh_clone_url'],
        allow_portable_e2e_git_http=is_portable_e2e_git_http_enabled(plugin)):
        raise WorkspaceProtocolError('SCM repository clone URLs are invalid')
    _spec(plugin, payload)
    return {'project_id': spec.project_id, 'repository_id': spec.repository_id, 'url': result['ssh_clone_url'],
        'web_url': result['https_clone_url'].removesuffix('.git'), 'default_branch': 'main'}


def synchronize(payload: object) -> dict[str, object]:
    plugin = get_plugin('training-workspace')
    spec = _spec(plugin, payload)
    if not spec.has_remote:
        raise WorkspaceProtocolError('repository has no recorded remote')
    enqueue_project_membership(plugin, project_id=spec.project_id, actor_user_id=spec.actor_user_id,
        key=f'managed-repository-members:{spec.operation_id}:{spec.generation}:{spec.membership_version}',
        priority_user_id=spec.actor_user_id if spec.actor_user_id in dict(spec.members) else None)
    expected = dict(spec.members)
    applied = {}
    total = None
    page_number = 1
    while True:
        result = plugin.host_call_scm_provider('membership.progress', {'project_id': spec.project_id, 'page': page_number})
        if type(result) is not dict or set(result) != {'project_id', 'page', 'total', 'members'} or result['project_id'] != spec.project_id or type(result['page']) is not int or result['page'] != page_number or type(result['total']) is not int or not 0 <= result['total'] <= 10001 or type(result['members']) is not list:
            raise WorkspaceProtocolError('membership progress response is invalid')
        if total is not None and total != result['total']:
            raise WorkspaceConflictError('membership progress changed during pagination')
        total = result['total']
        if len(result['members']) != min(200, max(0, total - (page_number - 1) * 200)):
            raise WorkspaceProtocolError('membership progress response is incomplete')
        for member in result['members']:
            if type(member) is not dict or set(member) != {'user_id', 'version', 'synced_version', 'role', 'state'} or type(member['role']) is not str or member['role'] not in {'admin', 'write', 'read', 'removed'} or type(member['state']) is not str or member['state'] not in {'pending', 'synced', 'failed'}:
                raise WorkspaceProtocolError('membership progress member is invalid')
            user_id = _positive(member['user_id'])
            _positive(member['version'])
            if type(member['synced_version']) is not int or not 0 <= member['synced_version'] < 2**63 or user_id in applied:
                raise WorkspaceProtocolError('membership progress member version is invalid')
            applied[user_id] = member
        if page_number * 200 >= total:
            break
        page_number += 1
    ready = set(expected) <= set(applied) and all(row['role'] == expected.get(user_id, 'removed') and row['version'] >= spec.membership_version and row['synced_version'] >= row['version'] and row['state'] == 'synced' for user_id, row in applied.items())
    latest = _spec(plugin, payload)
    if latest.membership_version != spec.membership_version or latest.members != spec.members:
        ready = False
    return {'operation_id': spec.operation_id, 'project_id': spec.project_id, 'repository_id': spec.repository_id,
        'generation': spec.generation, 'membership_version': spec.membership_version, 'ready': ready}


def public_call(action: str, payload: object) -> dict[str, object]:
    from src.plugin_sdk.errors import PluginConflictError, PluginPermissionError, PluginUnavailableError, PluginValidationError

    operations = {'capabilities': capabilities, 'provision': provision, 'synchronize': synchronize}
    if action not in operations:
        raise PluginValidationError('training_workspace.invalid_operation')
    try:
        return operations[action](payload)
    except TrainingWorkspaceError as error:
        exception_type = PluginPermissionError if error.http_status == 403 else PluginConflictError if error.http_status == 409 else PluginUnavailableError if error.http_status == 503 else PluginValidationError
        raise exception_type(error.code, code=error.code) from error
    except PermissionError as error:
        raise PluginPermissionError('training_workspace.forbidden', code='training_workspace.forbidden') from error
    except ValueError as error:
        raise PluginValidationError('training_workspace.protocol_error', code='training_workspace.protocol_error') from error
