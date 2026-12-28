"""编辑器代码仓库绑定测试，覆盖托管仓库选取、权限边界与旧数据 web_url 修复。"""
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from src.plugin_sdk.data import CreateRecord, RecordKey, UpdateRecord
from src.plugin_sdk.errors import PluginConflictError, PluginNotFoundError, PluginPermissionError, PluginValidationError

from test_managed_repository_access import plugin as actor_plugin
from test_managed_repository_requests import environment, request, remote


def setup(monkeypatch):
    """搭建可复用的托管仓库操作环境，并把权限校验打桩到当前项目上下文。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。

    Returns:
        tuple: 依次为编辑器仓库服务、宿主插件、项目 ID、仓库 ID 与已绑定插件。
    """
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
    """仅选取启用的托管仓库，且返回结果不含任何凭据引用字段。"""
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
    """同一项目存在多个仓库时要求显式选择，不自动挑最新的一个。"""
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
    """只读成员与非成员超管都拿不到私有仓库的编辑绑定。"""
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
    """陌生仓库 ID 与非授权调用插件分别被拒为不存在与无权限。"""
    service, _, project_id, _, _ = setup(monkeypatch)
    with pytest.raises(PluginNotFoundError):
        service.api_editor_binding({'project_id': project_id, 'repository_id': str(uuid4())})
    monkeypatch.setattr('backend.services._auth.get_caller_plugin_id', lambda: 'another-plugin')
    with pytest.raises(PluginPermissionError):
        service.api_editor_binding({'project_id': project_id})


@pytest.mark.parametrize('extra', [{'actor_user_id': 1}, {'is_superuser': True}, {'url': 'https://private.test/repo'}])
def test_editor_binding_does_not_accept_user_or_repository_intent_overrides(monkeypatch, extra):
    """绑定接口拒绝调用方覆写操作者身份或仓库地址等意图字段。"""
    service, _, project_id, _, _ = setup(monkeypatch)
    with pytest.raises(PluginValidationError):
        service.api_editor_binding({'project_id': project_id, **extra})


def legacy_editor_setup(monkeypatch):
    """构造 web_url 缺失的旧仓库数据，并挂上可控的 SCM 提供方桩。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。

    Returns:
        tuple: 依次为服务、宿主插件、项目 ID、仓库 ID、绑定插件、提供方绑定字典
        与调用记录列表。
    """
    service, host, project_id, repository_id, bound = setup(monkeypatch)
    repository = host.context().data.repository('CodeRepository')
    row = host.gateway.declared_v3_models['CodeRepository'].rows[0]
    repository.update(RecordKey(row['id']), UpdateRecord({'web_url': ''}), expected_version=row['version'])
    binding = {'project_id': project_id, 'code_repository_id': repository_id,
        'owner_plugin_id': 'training-workspace', 'state': 'active', 'webhook_ready': True,
        'default_branch': 'main', 'ssh_clone_url': row['url'],
        'https_clone_url': 'https://git.example.test/team/classifier.git'}
    calls = []
    def provider(operation, payload):
        """记录调用并返回固定的托管仓库绑定信息。"""
        calls.append((operation, payload))
        return binding
    monkeypatch.setattr(bound, 'host_call_scm_provider', provider, raising=False)
    return service, host, project_id, repository_id, bound, binding, calls


def test_missing_web_url_is_recovered_only_from_exact_managed_provider_binding(monkeypatch):
    """web_url 缺失时仅凭精确匹配的托管绑定回填，且结果被缓存不重复调用。"""
    service, host, project_id, repository_id, _, binding, calls = legacy_editor_setup(monkeypatch)
    result = service.api_editor_binding({'project_id': project_id, 'repository_id': repository_id})
    assert result['web_url'] == binding['https_clone_url']
    assert host.gateway.declared_v3_models['CodeRepository'].rows[0]['web_url'] == binding['https_clone_url']
    assert calls == [('training.repository.get', {'actor': {'user_id': 7}, 'project_id': project_id, 'code_repository_id': repository_id})]
    assert service.api_editor_binding({'project_id': project_id}) == result
    assert len(calls) == 1


@pytest.mark.parametrize('override', [
    {'project_id': str(uuid4())}, {'code_repository_id': str(uuid4())}, {'owner_plugin_id': 'other'},
    {'state': 'deleting'}, {'webhook_ready': False}, {'default_branch': 'other'},
    {'ssh_clone_url': 'ssh://git@git.example.test/team/other.git'},
    {'https_clone_url': 'http://git.example.test/team/classifier.git'},
    {'https_clone_url': 'https://user:pass@git.example.test/team/classifier.git'},
    {'https_clone_url': 'https://git.example.test/team/other.git'},
    {'https_clone_url': 'ssh://git@git.example.test/team/classifier.git'},
])
def test_missing_web_url_repair_rejects_foreign_or_invalid_provider_binding(monkeypatch, override):
    """提供方绑定不匹配或地址非法时拒绝回填，且原 web_url 保持为空。"""
    service, host, project_id, _, _, binding, _ = legacy_editor_setup(monkeypatch)
    binding.update(override)
    with pytest.raises(PluginValidationError):
        service.api_editor_binding({'project_id': project_id})
    assert host.gateway.declared_v3_models['CodeRepository'].rows[0]['web_url'] == ''


def test_missing_web_url_repair_never_overwrites_concurrent_repository_change(monkeypatch):
    """回填期间仓库被并发修改时抛出冲突，不覆盖对方的变更。"""
    service, host, project_id, _, bound, binding, _ = legacy_editor_setup(monkeypatch)
    def concurrent_provider(*args):
        """在返回绑定前抢先修改仓库 URL，制造并发写冲突。"""
        row = host.gateway.declared_v3_models['CodeRepository'].rows[0]
        host.context().data.repository('CodeRepository').update(
            RecordKey(row['id']), UpdateRecord({'url': 'ssh://git@git.example.test/team/changed.git'}),
            expected_version=row['version'])
        return binding
    monkeypatch.setattr(bound, 'host_call_scm_provider', concurrent_provider)
    with pytest.raises(PluginConflictError):
        service.api_editor_binding({'project_id': project_id})
    row = host.gateway.declared_v3_models['CodeRepository'].rows[0]
    assert row['web_url'] == '' and row['url'].endswith('/changed.git')


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('mode', ['valid', 'race', 'foreign', 'viewer'])
def test_legacy_url_recovery_uses_real_database_cas_and_preserves_existing_fields(monkeypatch, mode):
    """真实数据库上验证旧 URL 恢复的 CAS 语义，并保留仓库既有字段。"""
    from types import SimpleNamespace
    import training_core_test_factories as F
    from backend.services import editor_repository as service
    from src.plugin_sdk.system.users import UserAccountStatusResponse, UserPermissionCheckResponse

    bound = F.bind_declared_worker_plugin(monkeypatch)
    project = F.make_project(owner_user_id=7)
    project_id = str(project.id)
    actor_id = 8 if mode == 'viewer' else 7
    if mode == 'viewer':
        F.add_member(project.id, actor_id, role='viewer')
    repository_id = str(uuid4())
    model = F.get_model('CodeRepository')
    ssh = 'ssh://git@git.example.test/team/classifier.git'
    web = 'https://git.example.test/team/classifier.git'
    row = model.objects.create(project_id=project.id, external_id=repository_id, url=ssh,
        web_url='', status='active', default_branch='main', created_by_id=7)
    bound.ctx.users = SimpleNamespace(
        get_account_status=lambda **_: UserAccountStatusResponse(user_id=actor_id, is_active=True),
        check_permission=lambda **_: UserPermissionCheckResponse(allowed=True))
    monkeypatch.setattr(service, 'get_actor_user_id', lambda default=None: actor_id)
    monkeypatch.setattr('backend.services.managed_repository_access.get_actor_user_id', lambda default=None: actor_id)
    monkeypatch.setattr('backend.services.managed_repository_access.get_invocation_project_ids', lambda: (project_id,))
    monkeypatch.setattr('backend.services.scm_membership.get_invocation_project_ids', lambda: (project_id,))
    monkeypatch.setattr('backend.services._auth.get_caller_plugin_id', lambda: 'training-workspace')
    provider_calls = []
    def provider(operation, payload):
        """校验查询参数并按 mode 制造跨项目或竞态场景。"""
        provider_calls.append(operation)
        assert operation == 'training.repository.get'
        assert payload == {'actor': {'user_id': actor_id}, 'project_id': project_id, 'code_repository_id': repository_id}
        if mode == 'race':
            model.objects.filter(id=row.id).update(url='ssh://git@git.example.test/team/replaced.git', version=row.version+1)
        return {'project_id': str(uuid4()) if mode == 'foreign' else project_id, 'code_repository_id': repository_id, 'owner_plugin_id': 'training-workspace',
            'state': 'active', 'webhook_ready': True, 'default_branch': 'main', 'ssh_clone_url': ssh, 'https_clone_url': web}
    monkeypatch.setattr(bound, 'host_call_scm_provider', provider, raising=False)
    if mode == 'race':
        with pytest.raises(PluginConflictError):
            service.api_editor_binding({'project_id': project_id, 'repository_id': repository_id})
        row.refresh_from_db()
        assert row.web_url == '' and row.url.endswith('/replaced.git')
    elif mode in {'viewer', 'foreign'}:
        expected_error = PluginPermissionError if mode == 'viewer' else PluginValidationError
        with pytest.raises(expected_error):
            service.api_editor_binding({'project_id': project_id, 'repository_id': repository_id})
        row.refresh_from_db()
        assert row.web_url == '' and row.url == ssh
        assert provider_calls == ([] if mode == 'viewer' else ['training.repository.get'])
    else:
        result = service.api_editor_binding({'project_id': project_id, 'repository_id': repository_id})
        row.refresh_from_db()
        assert result['web_url'] == row.web_url == web
        assert row.url == ssh and row.status == 'active' and str(row.external_id) == repository_id
