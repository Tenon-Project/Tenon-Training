"""托管代码仓库访问授权测试，覆盖当前权限判定与调用身份防伪。"""
from types import SimpleNamespace

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.system.users import CurrentUserProfile, UserAccountStatusResponse, UserPermissionCheckResponse

from test_managed_repository_requests import environment


def plugin(host, user_id, *, active=True, permission=True, superuser=False):
    """构造带用户状态与权限校验能力的插件替身。

    Args:
        host: 提供数据网关上下文的宿主替身。
        user_id: 当前用户标识。
        active: 账号是否处于启用状态。
        permission: 权限检查是否放行。
        superuser: 当前档案是否标记为超管。

    Returns:
        SimpleNamespace: 含数据网关与用户能力的插件替身。
    """
    return SimpleNamespace(ctx=SimpleNamespace(data=host.context().data, users=SimpleNamespace(
        get_account_status=lambda **_kwargs: UserAccountStatusResponse(user_id=user_id, is_active=active),
        check_permission=lambda **_kwargs: UserPermissionCheckResponse(allowed=permission),
        get_current_profile=lambda *, identity_only=False: CurrentUserProfile(user_id, 'actor', '', '', '', None, superuser))))


def test_manage_uses_current_permissions_not_claimed_superuser(monkeypatch):
    """授权依据当前实时权限，不采信调用方自称的超管标记。"""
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
    """归属人同样需要账号启用且当前有权限，否则被拒。"""
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError
    from backend.services.managed_repository_access import authorize

    host, _, project_id = environment()
    monkeypatch.setattr('backend.services.managed_repository_access.get_actor_user_id', lambda default=None: 7)
    monkeypatch.setattr('backend.services.managed_repository_access.get_invocation_project_ids', lambda: (project_id,))
    with pytest.raises(IDORError):
        authorize(plugin(host, 7, active=active, permission=permission), ActorContext(user_id=7, username='', is_superuser=False), project_id, manage=True)


def test_missing_or_cross_user_invocation_cannot_borrow_stored_actor(monkeypatch):
    """调用上下文缺失当前用户或指向他人时，不得借用已存储的操作者身份。"""
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError
    from backend.services.managed_repository_access import authorize

    host, _, project_id = environment()
    for current in (None, 8):
        monkeypatch.setattr('backend.services.managed_repository_access.get_actor_user_id', lambda default=None: current)
        with pytest.raises(IDORError):
            authorize(plugin(host, 7), ActorContext(user_id=7, username='', is_superuser=False), project_id, manage=True)
