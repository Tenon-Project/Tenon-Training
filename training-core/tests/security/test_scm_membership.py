"""SCM 成员快照契约：真实项目角色、跨项目隔离、版本推进与回滚。"""
from types import SimpleNamespace

import pytest

from src.plugin_sdk.data import CreateRecord, DataQuery, RecordKey
from src.plugin_sdk.testing import FakeHost


def host():
    """构建声明了删除意图、项目、成员、代码仓库与 Outbox 模型的 FakeHost。"""
    from backend.model_definitions import DATABASE_MODELS_BY_NAME
    common = {'id': 'uuid', 'version': 'int', 'idempotency_key': 'str', 'created_at': 'datetime', 'updated_at': 'datetime'}
    result = FakeHost(plugin_id='training-core')
    intent = DATABASE_MODELS_BY_NAME['ProjectDeletionIntent']
    access = intent['access']
    result.declare_model(
        'ProjectDeletionIntent', fields={key: value['type'] for key, value in intent['fields'].items()},
        operations=tuple(access['operations']), readable_fields=tuple(access['readable_fields']),
        writable_fields=tuple(access['writable_fields']),
        filters={key: tuple(value) for key, value in access['filters'].items()},
        ordering=tuple(access['ordering']), version_field=access['concurrency']['version_field'],
        idempotency_field=access['concurrency']['idempotency_field'],
    )
    result.declare_model('Project', fields={**common, 'owner_user_id': 'int', 'membership_version': 'bigint'}, operations=('get', 'list', 'create', 'update'),
                         readable_fields=tuple(common) + ('owner_user_id', 'membership_version'), writable_fields=('owner_user_id', 'membership_version'), filters={}, ordering=('id',))
    result.declare_model('ProjectMember', fields={**common, 'project_id': 'uuid', 'user_id': 'int', 'role': 'str'}, operations=('get', 'list', 'create', 'update', 'delete'),
                         readable_fields=tuple(common) + ('project_id', 'user_id', 'role'), writable_fields=('project_id', 'user_id', 'role'),
                         filters={'project_id': ('eq',), 'user_id': ('eq',)}, ordering=('id',),
                         defaults={'idempotency_key': None})
    result.declare_model('CodeRepository', fields={**common, 'project_id': 'uuid', 'external_id': 'uuid'},
                         operations=('list', 'create'), readable_fields=tuple(common) + ('project_id', 'external_id'),
                         writable_fields=('project_id', 'external_id'), filters={'project_id': ('eq',), 'external_id': ('is_null',)}, ordering=('id',))
    result.declare_model('JobOutboxEvent', fields={**common, 'aggregate_id': 'uuid', 'project_id': 'uuid', 'event_type': 'str', 'payload_json': 'json', 'published': 'bool'},
                         operations=('create', 'list'), readable_fields=tuple(common) + ('aggregate_id', 'project_id', 'event_type', 'payload_json', 'published'),
                         writable_fields=('aggregate_id', 'project_id', 'event_type', 'payload_json', 'published'), filters={}, ordering=('id',))
    return result


@pytest.fixture
def source(monkeypatch):
    """夹具：绑定数据客户端与 training-workspace 调用方身份，返回 (模块, 客户端, 项目 id)。"""
    from backend.services import _auth, scm_membership
    client = host().context().data
    row = client.repository('Project').create(CreateRecord({'owner_user_id': 7, 'membership_version': 1}), idempotency_key='project')
    client.repository('CodeRepository').create(CreateRecord({'project_id': str(row.key.id), 'external_id': '11111111-1111-4111-8111-111111111111'}), idempotency_key='managed-repo')
    monkeypatch.setattr(scm_membership, '_get_plugin', lambda: SimpleNamespace(ctx=SimpleNamespace(data=client)))
    monkeypatch.setattr(_auth, '_current_caller_plugin_id', lambda: 'training-workspace')
    return scm_membership, client, str(row.key.id)


@pytest.mark.parametrize('role,expected', [('viewer', 'read'), ('developer', 'write'), ('admin', 'admin')])
def test_snapshot_uses_real_project_role_without_granting_admin_by_default(source, role, expected):
    """验证成员快照映射真实项目角色，非成员与缺失者被标记为移除，默认不授管理员。"""
    module, client, project = source
    client.repository('ProjectMember').create(CreateRecord({'project_id': project, 'user_id': 42, 'role': role}), idempotency_key='member')
    assert module.scm_membership_snapshot({'project_id': project, 'user_id': 42}) == {'project_id': project, 'user_id': 42, 'desired_role': expected, 'membership_version': 1}
    assert module.scm_membership_snapshot({'project_id': project, 'user_id': 7})['desired_role'] == 'admin'
    assert module.scm_membership_snapshot({'project_id': project, 'user_id': 99})['desired_role'] == 'removed'


def test_snapshot_does_not_read_or_modify_another_project_membership(source):
    """验证快照不读取也不修改其他项目的成员关系。"""
    module, client, project = source
    other = client.repository('Project').create(CreateRecord({'owner_user_id': 99, 'membership_version': 1}), idempotency_key='other')
    client.repository('ProjectMember').create(CreateRecord({'project_id': str(other.key.id), 'user_id': 42, 'role': 'admin'}), idempotency_key='other-member')
    assert module.scm_membership_snapshot({'project_id': project, 'user_id': 42})['desired_role'] == 'removed'


def test_snapshot_requires_the_trusted_adapter_caller(source, monkeypatch):
    """验证快照接口只接受可信适配器调用方（training-workspace）。"""
    module, _, project = source
    from backend.services import _auth
    from backend.exceptions import CrossPluginAuthzError
    monkeypatch.setattr(_auth, '_current_caller_plugin_id', lambda: 'other-plugin')
    with pytest.raises(CrossPluginAuthzError):
        module.scm_membership_snapshot({'project_id': project, 'user_id': 42})


def test_snapshot_rejects_projects_without_a_managed_repository(source):
    """验证没有托管代码仓库的项目请求快照时返回 NotFound。"""
    from backend.exceptions import NotFound
    module, client, _ = source
    other = client.repository('Project').create(CreateRecord({'owner_user_id': 99, 'membership_version': 1}), idempotency_key='unmanaged')
    with pytest.raises(NotFound):
        module.scm_membership_snapshot({'project_id': str(other.key.id), 'user_id': 99})


def test_editor_access_is_available_before_repository_provisioning_and_respects_roles(source):
    """验证仓库尚未开通时编辑器访问按角色判定：所有者可编辑，成员/他人不可。"""
    module, client, _ = source
    project = client.repository('Project').create(CreateRecord({'owner_user_id': 99, 'membership_version': 1}), idempotency_key='new-code-project')
    project_id = str(project.key.id)
    client.repository('ProjectMember').create(CreateRecord({'project_id': project_id, 'user_id': 42, 'role': 'viewer'}), idempotency_key='reader')
    assert module.project_code_access({'project_id': project_id, 'user_id': 99})['can_edit'] is True
    assert module.project_code_access({'project_id': project_id, 'user_id': 42})['can_edit'] is False
    assert module.project_code_access({'project_id': project_id, 'user_id': 7})['can_edit'] is False


def test_member_mutations_advance_one_project_version_with_their_outbox(source):
    """验证成员变更每次推进恰好一次项目版本，并产生对应 Outbox 事件。"""
    _, client, project = source
    from backend.repositories.project_management import ProjectManagementRepository
    repository = ProjectManagementRepository(client)
    first, created, _ = repository.set_member(project_id=project, user_id=42, role='developer', actor_user_id=7)
    assert created is True
    assert client.repository('Project').get(key=RecordKey(project)).fields['membership_version'] == 2
    repository.set_member(project_id=project, user_id=42, role='developer', actor_user_id=7)
    assert client.repository('Project').get(key=RecordKey(project)).fields['membership_version'] == 2
    changed, _, _ = repository.set_member(project_id=project, user_id=42, role='viewer', actor_user_id=7)
    repository.remove_member(changed, actor_user_id=7)
    assert client.repository('Project').get(key=RecordKey(project)).fields['membership_version'] == 4
    assert client.repository('JobOutboxEvent').list(DataQuery()).total == 3


def test_membership_change_rolls_back_when_project_fencing_fails(source, monkeypatch):
    """验证项目版本推进失败时成员变更与 Outbox 事件全部回滚。"""
    _, client, project = source
    from backend.repositories.project_management import ProjectManagementRepository
    def failure(*_args):
        raise RuntimeError('injected project version conflict')
    monkeypatch.setattr(ProjectManagementRepository, '_advance_membership_version', staticmethod(failure))
    with pytest.raises(RuntimeError):
        ProjectManagementRepository(client).set_member(project_id=project, user_id=42, role='developer', actor_user_id=7)
    assert client.repository('ProjectMember').list(DataQuery()).total == 0
    assert client.repository('JobOutboxEvent').list(DataQuery()).total == 0


def test_repository_rejects_owner_mutations_without_membership_event(source):
    """验证仓库拒绝变更所有者角色的成员操作且不产生成员事件。"""
    _, client, project = source
    from backend.repositories.project_management import ProjectManagementRepository
    from src.plugin_sdk.errors import PluginConflictError
    repository = ProjectManagementRepository(client)
    owner, _, _ = repository.set_member(project_id=project, user_id=7, role='owner', actor_user_id=7)
    version = client.repository('Project').get(key=RecordKey(project)).fields['membership_version']
    events = client.repository('JobOutboxEvent').list(DataQuery()).total
    with pytest.raises(PluginConflictError):
        repository.set_member(project_id=project, user_id=7, role='viewer', actor_user_id=7)
    with pytest.raises(PluginConflictError):
        repository.set_member(project_id=project, user_id=42, role='owner', actor_user_id=7)
    with pytest.raises(PluginConflictError):
        repository.remove_member(owner, actor_user_id=7)
    assert client.repository('Project').get(key=RecordKey(project)).fields['membership_version'] == version
    assert client.repository('JobOutboxEvent').list(DataQuery()).total == events
