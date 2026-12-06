from datetime import datetime, timezone
from uuid import uuid4

import pytest
from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.errors import PluginConflictError, PluginNotFoundError, PluginPermissionError, PluginValidationError

from test_managed_repository_access import plugin as actor_plugin
from test_managed_repository_requests import environment, request, remote


def setup(monkeypatch):
    from backend.services import editor_repository as service

    host, repository, project_id = environment()
    operation, _ = repository.request(request(project_id))
    claim = repository.claim(operation.id, generation=1, now=datetime.now(timezone.utc))
    receipt = repository.record_remote(claim, remote(claim))
    repository.complete(receipt, membership_version=1)
    bound = actor_plugin(host, 7)
    monkeypatch.setattr(service, '_require_plugin', lambda: bound)
    monkeypatch.setattr(service, 'get_actor_user_id', lambda default=None: 7)
    monkeypatch.setattr('backend.services.scm_membership._get_plugin', lambda: bound)
    monkeypatch.setattr('backend.services.scm_membership.get_invocation_project_ids', lambda: (project_id,))
    monkeypatch.setattr('backend.services.managed_repository_access.get_actor_user_id', lambda default=None: 7)
    monkeypatch.setattr('backend.services.managed_repository_access.get_invocation_project_ids', lambda: (project_id,))
    monkeypatch.setattr('backend.services._auth.get_caller_plugin_id', lambda: 'training-workspace')
    return service, host, project_id, operation.repository_id, bound


def test_selects_only_active_managed_repository_and_does_not_expose_credential_references(monkeypatch):
    service, host, project_id, repository_id, _ = setup(monkeypatch)
    result = service.api_editor_binding({'project_id': project_id})
    assert result['repository_id'] == repository_id
    assert result['user_id'] == 7 and result['membership_version'] == 1
    assert result['name'] == 'classifier'
    assert 'credential_ref' not in result and 'webhook_secret_ref' not in result
    internal = host.gateway.declared_v3_models['CodeRepository'].rows[0]['id']
    with pytest.raises(PluginNotFoundError):
        service.api_editor_binding({'project_id': project_id, 'repository_id': internal})


def test_multiple_repositories_require_explicit_selection_without_picking_the_latest(monkeypatch):
    service, host, project_id, repository_id, _ = setup(monkeypatch)
    host.context().data.repository('CodeRepository').create(CreateRecord({'project_id': project_id,
        'external_id': str(uuid4()), 'url': 'ssh://git@git.example.test/team/other.git',
        'web_url': 'https://git.example.test/team/other', 'default_branch': 'main', 'status': 'active',
        'created_by_id': 7}), idempotency_key='another-repository')
    with pytest.raises(PluginConflictError) as error:
        service.api_editor_binding({'project_id': project_id})
    assert error.value.code == 'training.repository.selection_required'
    assert service.api_editor_binding({'project_id': project_id, 'repository_id': repository_id})['repository_id'] == repository_id


@pytest.mark.parametrize('member,superuser', [(True, False), (False, True)])
def test_viewer_and_nonmember_system_admin_do_not_gain_private_editing_access(monkeypatch, member, superuser):
    service, host, project_id, _, bound = setup(monkeypatch)
    if member:
        host.context().data.repository('ProjectMember').create(CreateRecord({'project_id': project_id,
            'user_id': 8, 'role': 'viewer'}), idempotency_key='viewer')
    bound.ctx.users = actor_plugin(host, 8, superuser=superuser).ctx.users
    monkeypatch.setattr(service, 'get_actor_user_id', lambda default=None: 8)
    monkeypatch.setattr('backend.services.managed_repository_access.get_actor_user_id', lambda default=None: 8)
    with pytest.raises(PluginPermissionError):
        service.api_editor_binding({'project_id': project_id})


def test_foreign_repository_and_untrusted_caller_are_rejected(monkeypatch):
    service, _, project_id, _, _ = setup(monkeypatch)
    with pytest.raises(PluginNotFoundError):
        service.api_editor_binding({'project_id': project_id, 'repository_id': str(uuid4())})
    monkeypatch.setattr('backend.services._auth.get_caller_plugin_id', lambda: 'another-plugin')
    with pytest.raises(PluginPermissionError):
        service.api_editor_binding({'project_id': project_id})


@pytest.mark.parametrize('extra', [{'actor_user_id': 1}, {'is_superuser': True}, {'url': 'https://private.test/repo'}])
def test_editor_binding_does_not_accept_user_or_repository_intent_overrides(monkeypatch, extra):
    service, _, project_id, _, _ = setup(monkeypatch)
    with pytest.raises(PluginValidationError):
        service.api_editor_binding({'project_id': project_id, **extra})
