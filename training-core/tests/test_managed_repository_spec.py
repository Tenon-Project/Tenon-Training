from datetime import datetime, timezone

import pytest

from src.plugin_sdk.errors import PluginConflictError, PluginPermissionError
from src.plugin_sdk.system.users import UserPermissionCheckResponse

from test_managed_repository_access import plugin as actor_plugin
from test_managed_repository_requests import environment, request


def setup(monkeypatch):
    from backend.services import managed_repository_spec as service

    host, repository, project_id = environment()
    record, _ = repository.request(request(project_id))
    claim = repository.claim(record.id, generation=1, now=datetime.now(timezone.utc))
    bound = actor_plugin(host, 7)
    monkeypatch.setattr(service, '_require_plugin', lambda: bound)
    monkeypatch.setattr(service, 'get_actor_user_id', lambda default=None: 7)
    monkeypatch.setattr(service, 'get_invocation_project_ids', lambda: (project_id,))
    monkeypatch.setattr('backend.services._auth.get_caller_plugin_id', lambda: 'training-workspace')
    monkeypatch.setattr('backend.services.managed_repository_access.get_actor_user_id', lambda default=None: 7)
    monkeypatch.setattr('backend.services.managed_repository_access.get_invocation_project_ids', lambda: (project_id,))
    monkeypatch.setattr('backend.services.scm_membership._get_plugin', lambda: bound)
    monkeypatch.setattr('backend.services.scm_membership.get_invocation_project_ids', lambda: (project_id,))
    payload = {'operation_id': record.id, 'generation': 1, 'claim_version': claim.version}
    return service, host, bound, payload


def test_spec_reads_current_project_policy_and_stored_intent(monkeypatch):
    service, _, _, payload = setup(monkeypatch)
    result = service.api_provisioning_spec(payload)
    assert result['actor_user_id'] == 7
    assert result['repository_name'] == 'classifier'
    assert result['members'] == [{'user_id': 7, 'role': 'admin'}]
    assert result['has_remote'] is False


def test_spec_rechecks_permission_after_queueing(monkeypatch):
    service, _, bound, payload = setup(monkeypatch)
    bound.ctx.users.check_permission = lambda **_kwargs: UserPermissionCheckResponse(False)
    with pytest.raises(PluginPermissionError):
        service.api_provisioning_spec(payload)


@pytest.mark.parametrize('changed', ['actor', 'scope', 'caller'])
def test_spec_rejects_cross_user_project_or_plugin(monkeypatch, changed):
    service, _, _, payload = setup(monkeypatch)
    if changed == 'actor':
        monkeypatch.setattr(service, 'get_actor_user_id', lambda default=None: 8)
    elif changed == 'scope':
        monkeypatch.setattr(service, 'get_invocation_project_ids', lambda: ())
    else:
        monkeypatch.setattr('backend.services._auth.get_caller_plugin_id', lambda: 'other-plugin')
    with pytest.raises(PluginPermissionError):
        service.api_provisioning_spec(payload)


def test_spec_old_claim_cannot_run_after_version_change(monkeypatch):
    service, _, _, payload = setup(monkeypatch)
    with pytest.raises(PluginConflictError):
        service.api_provisioning_spec({**payload, 'claim_version': payload['claim_version'] + 1})
