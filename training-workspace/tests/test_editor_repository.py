from types import SimpleNamespace
from uuid import uuid4

import pytest


def binding(project_id=None, repository_id=None, **changes):
    """创建编辑器仓库绑定配置的测试数据"""
    return {'project_id': project_id or str(uuid4()), 'repository_id': repository_id or str(uuid4()),
        'user_id': 7, 'membership_version': 3, 'name': 'classifier',
        'url': 'ssh://git@git.example.test/team/classifier.git',
        'web_url': 'https://git.example.test/team/classifier', 'default_branch': 'main', **changes}


def test_fixed_delegation_reads_project_repository_as_the_actual_user():
    """验证固定委托模式以实际用户身份读取项目仓库"""
    from backend.services.editor_repository import resolve_editor_repository

    value = binding()
    issued, called = [], []
    plugin = SimpleNamespace(host_issue_invocation_delegation=lambda **kwargs: (issued.append(kwargs), SimpleNamespace(reference='opaque-unit-reference'))[1],
        call_plugin_api_delegated=lambda *args: (called.append(args), value)[1])
    result = resolve_editor_repository(plugin, value['project_id'], 7, value['repository_id'])
    assert result.repository_id == value['repository_id']
    assert issued[0]['final_user_id'] == 7 and issued[0]['project_ids'] == (value['project_id'],)
    assert issued[0]['api_name'] == 'training.code_repository.editor_binding'
    assert called[0][4] == {'project_id': value['project_id'], 'repository_id': value['repository_id']}
    assert 'reference' not in repr(result)


@pytest.mark.parametrize('changes', [{'user_id': True}, {'user_id': 8}, {'membership_version': 0},
    {'is_superuser': True}, {'url': 'ssh://root:password@git.example.test/team/classifier.git'},
    {'web_url': 'javascript:alert(1)'}, {'repository_id': str(uuid4())}])
def test_binding_parser_rejects_scope_changes_or_untrusted_references(changes):
    """验证绑定解析器拒绝范围变更或不可信引用"""
    from backend.exceptions import WorkspaceProtocolError
    from backend.services.editor_repository import EditorRepository

    value = binding()
    with pytest.raises(WorkspaceProtocolError):
        EditorRepository.parse({**value, **changes}, project_id=value['project_id'], user_id=7, repository_id=value['repository_id'])


def test_lifecycle_persists_selected_repository_and_rejects_idempotency_rebinding():
    """验证生命周期持久化选中的仓库并拒绝幂等重绑定"""
    from datetime import datetime, timezone
    from backend.repositories import WorkspaceLifecycleRepository, WorkspaceAccessRepository
    from backend.services.lifecycle import WorkspaceLifecycleService, WorkspaceConflict
    from test_v3_lifecycle import _host, _create_payload

    host = _host()
    now = datetime(2026, 10, 24, tzinfo=timezone.utc)
    service = WorkspaceLifecycleService(WorkspaceLifecycleRepository(host.context().data), clock=lambda: now)
    payload = {**_create_payload(now), 'repository_source': 'project', 'repository_default_branch': 'dev'}
    result = service.create(payload)
    operation = host.gateway.declared_v3_models['WorkspaceOperation'].rows[0]
    assert operation['request_json']['code_repository_id'] == payload['code_repository_id']
    assert operation['request_json']['repository_source'] == 'project'
    git = host.gateway.declared_v3_models['WorkspaceGitBinding'].rows[0]
    assert git['default_branch'] == git['checkout_ref'] == 'dev'
    assert WorkspaceAccessRepository(host.context().data).workspace_repository(result['workspace']['id'], payload['project_id']) == payload['code_repository_id']
    with pytest.raises(WorkspaceConflict):
        service.create({**payload, 'code_repository_id': str(uuid4())})
    with pytest.raises(WorkspaceConflict):
        service.create({**payload, 'repository_source': 'new'})
    assert len(host.gateway.declared_v3_models['Workspace'].rows) == 1


def test_existing_private_session_rejects_rebinding_without_modifying_code_or_volume():
    """验证现有私有会话拒绝重绑定且不修改代码或卷"""
    from datetime import datetime, timezone
    from backend.dtos import ActorContext
    from backend.exceptions import WorkspaceRepositoryMismatch
    from backend.repositories import WorkspaceAccessRepository, WorkspaceLifecycleRepository
    from backend.services.access import WorkspaceAccessService
    from backend.services.lifecycle import WorkspaceLifecycleService
    from test_v3_lifecycle import _host, _create_payload

    host = _host()
    now = datetime(2026, 10, 24, tzinfo=timezone.utc)
    lifecycle = WorkspaceLifecycleService(WorkspaceLifecycleRepository(host.context().data), clock=lambda: now)
    payload = {**_create_payload(now), 'name': 'private-editor-7', 'owner_user_id': 7, 'resource_class': 'private-editor-default'}
    result = lifecycle.create(payload)
    service = WorkspaceAccessService(WorkspaceAccessRepository(host.context().data), lifecycle=lifecycle,
        resolve_project_role=lambda *_args: 'member', list_runtime_pools=lambda _actor: [], require_code_access=lambda *_args: 1,
        clock=lambda: now)
    before = dict(host.gateway.declared_v3_models['Workspace'].rows[0])
    actor = ActorContext(user_id=7)
    with pytest.raises(WorkspaceRepositoryMismatch):
        service.get_private_editor(actor, project_id=payload['project_id'], repository_id=str(uuid4()))
    assert host.gateway.declared_v3_models['Workspace'].rows[0] == before
    assert service.get_private_editor(actor, project_id=payload['project_id'], repository_id=payload['code_repository_id'])['workspace']['id'] == result['workspace']['id']
