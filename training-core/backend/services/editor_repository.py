from __future__ import annotations

from urllib.parse import urlsplit

from src.plugin_sdk.data import RecordKey
from src.plugin_sdk.errors import PluginConflictError, PluginNotFoundError, PluginPermissionError, PluginUnavailableError, PluginValidationError
from src.plugin_sdk.runtime import get_actor_user_id

from .. import _require_plugin
from ..dtos import ActorContext
from ..exceptions import Conflict, IDORError, NotFound, TrainingCoreError, ValidationError
from ..git_urls import validate_git_url
from ..managed_repository_contracts import canonical_id, positive, repository_name
from ..repositories.code_delivery import CodeDeliveryRepository
from ._auth import caller_required
from .managed_repository_access import authorize
from .scm_membership import ScmMembershipQuery, _membership_snapshot


@caller_required('training-workspace')
def editor_binding(payload: object) -> dict[str, object]:
    if type(payload) is not dict or set(payload) - {'project_id', 'repository_id'} or 'project_id' not in payload:
        raise ValidationError(code='training.repository.invalid_fields')
    project_id = canonical_id(payload['project_id'])
    selected = canonical_id(payload['repository_id']) if 'repository_id' in payload else None
    user_id = get_actor_user_id(default=None)
    if type(user_id) is not int or user_id < 1:
        raise IDORError()
    plugin = _require_plugin()
    authorize(plugin, ActorContext(user_id=user_id), project_id, manage=False)
    query = ScmMembershipQuery(project_id, user_id)
    membership = _membership_snapshot(query, managed=False)
    if membership['desired_role'] not in {'admin', 'write'}:
        raise IDORError()
    project = plugin.ctx.data.repository('Project').get(key=RecordKey(project_id), select=('archived',))
    if project is None or project.fields['archived'] is not False:
        raise Conflict(code='training.repository.project_archived')
    repositories = CodeDeliveryRepository(plugin.ctx.data)
    try:
        candidates, total = repositories.editor_candidates(project_id, selected)
    except (ValueError, TypeError) as error:
        raise ValidationError(code='training.repository.invalid_state') from error
    if total > 1:
        raise Conflict(code='training.repository.selection_required')
    repository = candidates[0] if candidates else None
    if repository is None or repository.project_id != project_id or repository.status != 'active' or repository.external_id is None or selected is not None and repository.external_id != selected:
        raise NotFound(code='training.repository.editor_repository_not_found')
    name = repository_name(urlsplit(repository.url).path.rsplit('/', 1)[-1].removesuffix('.git'))
    if validate_git_url(repository.url, allow_loopback_ssh=True) != repository.url:
        raise ValidationError(code='training.repository.invalid_remote')
    if not repository.web_url:
        # The native provisioning path used to omit the provider's web URL.
        # Recover it only from the exact active managed binding, never by
        # converting the SSH URL or accepting a web URL from the user.
        binding = plugin.host_call_scm_provider('training.repository.get', {
            'actor': {'user_id': user_id}, 'project_id': project_id,
            'code_repository_id': repository.external_id,
        })
        if (type(binding) is not dict or binding.get('owner_plugin_id') != 'training-workspace'
                or binding.get('project_id') != project_id
                or binding.get('code_repository_id') != repository.external_id
                or binding.get('state') != 'active' or binding.get('webhook_ready') is not True
                or binding.get('ssh_clone_url') != repository.url
                or binding.get('default_branch') != repository.default_branch):
            raise ValidationError(code='training.repository.invalid_remote')
        web_url = binding.get('https_clone_url')
        if (type(web_url) is not str or not web_url
                or validate_git_url(web_url) != web_url
                or urlsplit(web_url).scheme not in {'http', 'https'}):
            raise ValidationError(code='training.repository.invalid_remote')
        clone_path = urlsplit(repository.url).path.rstrip('/').split('/')
        web_path = urlsplit(web_url).path.rstrip('/').split('/')
        if (len(clone_path) < 3 or len(web_path) < 3
                or clone_path[-2] != web_path[-2]
                or clone_path[-1].removesuffix('.git') != web_path[-1].removesuffix('.git')):
            raise ValidationError(code='training.repository.invalid_remote')
        if _membership_snapshot(query, managed=False) != membership:
            raise Conflict(code='training.repository.membership_changed')
        repository = repositories.repair_editor_web_url(repository, web_url)
    if validate_git_url(repository.web_url) != repository.web_url:
        raise ValidationError(code='training.repository.invalid_remote')
    current = _membership_snapshot(query, managed=False)
    if current != membership:
        raise Conflict(code='training.repository.membership_changed')
    return {'project_id': project_id, 'repository_id': canonical_id(repository.external_id), 'user_id': positive(user_id),
        'membership_version': positive(membership['membership_version']), 'name': name,
        'url': repository.url, 'web_url': repository.web_url, 'default_branch': repository.default_branch}


def api_editor_binding(payload: object) -> dict[str, object]:
    try:
        return editor_binding(payload)
    except TrainingCoreError as error:
        exception_type = PluginPermissionError if error.http_status in {401, 403} else PluginConflictError if error.http_status == 409 else PluginNotFoundError if error.http_status == 404 else PluginUnavailableError if error.http_status >= 500 else PluginValidationError
        raise exception_type(error.code, code=error.code) from error
