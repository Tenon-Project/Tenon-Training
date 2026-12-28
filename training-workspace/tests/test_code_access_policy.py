"""校验私有编辑器的代码访问判定：只读成员被拒、非类型化事实被拒、依赖缺失不降级放行。"""

from types import SimpleNamespace

import pytest


PROJECT = '123e4567-e89b-12d3-a456-426614174000'


def test_code_access_resolver_rejects_a_read_only_project_member():
    """验证项目成员无编辑权时访问判定抛禁止错误。"""
    from backend.exceptions import WorkspaceForbidden
    from backend.services.code_access import require_code_access
    plugin = SimpleNamespace(call_plugin_api=lambda *_args: {'project_id': PROJECT, 'user_id': 42, 'can_edit': False, 'membership_version': 7})
    with pytest.raises(WorkspaceForbidden):
        require_code_access(plugin, PROJECT, 42)


@pytest.mark.parametrize('response', [
    {'project_id': PROJECT, 'user_id': 43, 'can_edit': True, 'membership_version': 7},
    {'project_id': PROJECT, 'user_id': True, 'can_edit': True, 'membership_version': 7},
    {'project_id': PROJECT, 'user_id': 42, 'can_edit': 1, 'membership_version': 7},
    {'project_id': PROJECT, 'user_id': 42, 'can_edit': True, 'membership_version': False},
    {'project_id': PROJECT, 'user_id': 42, 'can_edit': True, 'membership_version': 7, 'admin': True},
])
def test_code_access_rejects_untyped_or_cross_user_facts(response):
    """验证跨用户、非布尔或非整数取值以及夹带额外字段的事实按协议错误拒绝。"""
    from backend.exceptions import WorkspaceProtocolError
    from backend.services.code_access import require_code_access
    with pytest.raises(WorkspaceProtocolError):
        require_code_access(SimpleNamespace(call_plugin_api=lambda *_args: response), PROJECT, 42)


def test_private_editor_checks_code_access_before_reading_session_data():
    """验证私有编辑器在读取会话数据前先做代码访问判定，且入参为项目与用户。"""
    from backend.dtos import ActorContext
    from backend.exceptions import WorkspaceForbidden
    from backend.services.access import WorkspaceAccessService
    checked = []
    def denied(project, user):
        """记录判定入参并抛出只读禁止错误。"""
        checked.append((project, user))
        raise WorkspaceForbidden('read only')
    service = WorkspaceAccessService(None, lifecycle=None, resolve_project_role=lambda *_args: 'member',
                                     list_runtime_pools=lambda *_args: [], require_code_access=denied)
    with pytest.raises(WorkspaceForbidden):
        service.get_private_editor(ActorContext(user_id=42, username='reader', is_superuser=False), project_id=PROJECT)
    assert checked == [(PROJECT, 42)]


def test_private_editor_does_not_treat_a_missing_permission_provider_as_write_access():
    """验证未注入代码访问判定能力时按依赖不可用拒绝，不默认为可写。"""
    from backend.dtos import ActorContext
    from backend.exceptions import WorkspaceDependencyUnavailable
    from backend.services.access import WorkspaceAccessService
    service = WorkspaceAccessService(None, lifecycle=None, resolve_project_role=lambda *_args: 'member', list_runtime_pools=lambda *_args: [])
    with pytest.raises(WorkspaceDependencyUnavailable):
        service.get_private_editor(ActorContext(user_id=42, username='reader', is_superuser=False), project_id=PROJECT)
