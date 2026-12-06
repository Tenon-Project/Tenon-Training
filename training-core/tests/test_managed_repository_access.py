from types import SimpleNamespace

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.system.users import CurrentUserProfile, UserAccountStatusResponse, UserPermissionCheckResponse

from test_managed_repository_requests import environment


def plugin(host, user_id, *, active=True, permission=True, superuser=False):
    return SimpleNamespace(ctx=SimpleNamespace(data=host.context().data, users=SimpleNamespace(
        get_account_status=lambda **_kwargs: UserAccountStatusResponse(user_id=user_id, is_active=active),
        check_permission=lambda **_kwargs: UserPermissionCheckResponse(allowed=permission),
        get_current_profile=lambda: CurrentUserProfile(user_id, 'actor', '', '', '', None, superuser))))


def test_manage_uses_current_permissions_not_claimed_superuser(monkeypatch):
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError
    from backend.services.managed_repository_access import authorize

    host, _, project_id = environment()
    host.context().data.repository('ProjectMember').create(CreateRecord({'project_id': project_id, 'user_id': 8, 'role': 'viewer'}), idempotency_key='viewer')
    monkeypatch.setattr('backend.services.managed_repository_access.get_actor_user_id', lambda default=None: 8)
    monkeypatch.setattr('backend.services.managed_repository_access.get_invocation_project_ids', lambda: (project_id,))
    with pytest.raises(IDORError):
        authorize(plugin(host, 8), ActorContext(user_id=8, username='', is_superuser=True), project_id, manage=True)
    assert authorize(plugin(host, 8, superuser=True), ActorContext(user_id=8, username='', is_superuser=False), project_id, manage=True)


@pytest.mark.parametrize('active,permission', [(False, True), (True, False)])
def test_owner_still_needs_active_account_and_current_permission(monkeypatch, active, permission):
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError
    from backend.services.managed_repository_access import authorize

    host, _, project_id = environment()
    monkeypatch.setattr('backend.services.managed_repository_access.get_actor_user_id', lambda default=None: 7)
    monkeypatch.setattr('backend.services.managed_repository_access.get_invocation_project_ids', lambda: (project_id,))
    with pytest.raises(IDORError):
        authorize(plugin(host, 7, active=active, permission=permission), ActorContext(user_id=7, username='', is_superuser=False), project_id, manage=True)


def test_missing_or_cross_user_invocation_cannot_borrow_stored_actor(monkeypatch):
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError
    from backend.services.managed_repository_access import authorize

    host, _, project_id = environment()
    for current in (None, 8):
        monkeypatch.setattr('backend.services.managed_repository_access.get_actor_user_id', lambda default=None: current)
        with pytest.raises(IDORError):
            authorize(plugin(host, 7), ActorContext(user_id=7, username='', is_superuser=False), project_id, manage=True)
