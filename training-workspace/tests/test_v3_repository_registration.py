"""托管仓库登记的宿主委托调用（worker 上下文代属主登记）"""
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.plugin_sdk.errors import PluginPermissionError


def _value(**changes):
    """构建仓库登记请求的测试数据"""
    return {
        "actor": {"user_id": 7, "username": "user-7", "is_superuser": False},
        "project_id": str(uuid4()),
        "repository_id": str(uuid4()),
        "url": "ssh://git@git.example.test/team/repo.git",
        "web_url": "https://git.example.test/team/repo",
        "default_branch": "main",
        **changes,
    }


def test_registration_issues_delegation_for_the_workspace_owner():
    """验证登记为工作区所有者签发委托"""
    from backend.services.repository_registration import register_managed_repository

    value = _value()
    response = {"id": value["repository_id"], "project_id": value["project_id"],
        "url": value["url"], "web_url": value["web_url"], "status": "active"}
    issued, called = [], []
    plugin = SimpleNamespace(
        host_issue_invocation_delegation=lambda **kwargs: (issued.append(kwargs), SimpleNamespace(reference='opaque-unit-reference'))[1],
        call_plugin_api_delegated=lambda *args, **kwargs: (called.append((args, kwargs)), response)[1],
    )
    result = register_managed_repository(plugin, value)
    assert result == response
    assert issued[0]['caller_plugin_id'] == 'training-workspace'
    assert issued[0]['target_plugin_id'] == 'training-core'
    assert issued[0]['api_name'] == 'training.code_repository.register_managed'
    assert issued[0]['final_user_id'] == 7
    assert issued[0]['project_ids'] == (value['project_id'],)
    assert issued[0]['purpose'] == f"workspace-repository-registration:{value['project_id']}:7"
    assert issued[0]['expires_at'] > 0
    args, kwargs = called[0]
    target, api, reference, purpose, actor = args
    assert (target, api) == ('training-core', 'training.code_repository.register_managed')
    assert reference == 'opaque-unit-reference'
    assert purpose == issued[0]['purpose']
    assert actor == value['actor']
    assert kwargs == {key: value[key] for key in ('project_id', 'repository_id', 'url', 'web_url', 'default_branch')}


def test_registration_rejects_invalid_actor_or_scope_before_issuing():
    """验证登记在签发前拒绝无效操作者或范围"""
    from backend.exceptions import WorkspaceProtocolError
    from backend.services.repository_registration import register_managed_repository

    cases = [
        _value(actor={'user_id': '7', 'username': 'user-7', 'is_superuser': False}),
        _value(actor={'user_id': 0, 'username': 'user-0', 'is_superuser': False}),
        _value(actor={'user_id': 7, 'username': 'user-7', 'is_superuser': True, 'extra': True}),
        _value(actor={'user_id': 7, 'username': 7}),
        _value(actor=None),
        _value(project_id=''),
    ]
    for value in cases:
        issued, called = [], []
        plugin = SimpleNamespace(
            host_issue_invocation_delegation=lambda **kwargs: (issued.append(kwargs), SimpleNamespace(reference='opaque-unit-reference'))[1],
            call_plugin_api_delegated=lambda *args: (called.append(args), {})[1],
        )
        with pytest.raises(WorkspaceProtocolError):
            register_managed_repository(plugin, value)
        assert issued == [] and called == []


def test_registration_delegation_failure_propagates_without_delegated_call():
    """验证登记委托失败传播且不执行委托调用"""
    from backend.services.repository_registration import register_managed_repository

    issued, called = [], []

    def issue(**kwargs):
        issued.append(kwargs)
        raise PluginPermissionError('delegation permission is missing')

    plugin = SimpleNamespace(
        host_issue_invocation_delegation=issue,
        call_plugin_api_delegated=lambda *args: (called.append(args), {})[1],
    )
    with pytest.raises(PluginPermissionError):
        register_managed_repository(plugin, _value())
    assert len(issued) == 1 and called == []
