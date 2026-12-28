"""校验代码访问策略仓储的版本推进、过期覆盖拒绝与写入门禁的瞬态语义。

覆盖：策略更新不改动运行时工作区版本、旧撤权不得覆盖更新的写策略、写入门禁区分
瞬态 pending 与终态冲突，以及未完成的策略在 SCM 已最新时仍被重新入队。
"""

import pytest

from src.plugin_sdk.data import CreateRecord, RecordKey
from src.plugin_sdk.testing import FakeHost
from workspace_test_manifest import load_test_manifest


PROJECT = '123e4567-e89b-12d3-a456-426614174000'
REPOSITORY = '22222222-2222-4222-8222-222222222222'


def environment():
    """按测试清单声明三个相关模型，并预置一个活跃绑定与工作区。

    Returns:
        tuple: (数据客户端, WorkspaceCodeAccessRepository, 工作区 id 字符串)。
    """
    from backend.repositories.code_access import WorkspaceCodeAccessRepository
    host = FakeHost(plugin_id='training-workspace')
    models = load_test_manifest()['database_models']
    for model in models:
        if model['name'] not in {'Workspace', 'WorkspaceGitBinding', 'WorkspaceCodeAccessPolicy'}:
            continue
        access = model['access']
        host.declare_model(model['name'], fields={key: value['type'] for key, value in model['fields'].items()},
            operations=tuple(access['operations']), readable_fields=tuple(access['readable_fields']), writable_fields=tuple(access['writable_fields']),
            filters={key: tuple(value) for key, value in access['filters'].items()}, ordering=tuple(access['ordering']),
            version_field=access['concurrency']['version_field'], idempotency_field=access['concurrency']['idempotency_field'])
    data = host.context().data
    workspace = data.repository('Workspace').create(CreateRecord({'project_id': PROJECT, 'owner_user_id': 42, 'state': 'running', 'deleted_at': None}), idempotency_key='workspace')
    data.repository('WorkspaceGitBinding').create(CreateRecord({'workspace_id': str(workspace.key.id), 'project_id': PROJECT,
        'code_repository_id': REPOSITORY, 'deploy_key_state': 'active'}), idempotency_key='binding')
    return data, WorkspaceCodeAccessRepository(data), str(workspace.key.id)


def test_policy_updates_do_not_change_the_runtime_workspace_version():
    """验证策略推进只更新已应用版本，不影响运行时工作区记录的版本号。"""
    data, repository, workspace = environment()
    before = data.repository('Workspace').get(key=RecordKey(workspace)).version
    fact = repository.workspaces(PROJECT, user_id=42)[0]
    assert fact.access_version == 0
    current = repository.begin(fact, role='read', version=1)
    repository.complete(current, role='read', version=1, key_state='revoking')
    assert data.repository('Workspace').get(key=RecordKey(workspace)).version == before
    assert repository.workspaces(PROJECT, user_id=42)[0].applied_version == 1


def test_old_revocation_cannot_complete_over_a_newer_write_policy():
    """验证低版本的旧撤权完成调用不覆盖已提交的高版本写策略与密钥状态。"""
    _, repository, _ = environment()
    original = repository.workspaces(PROJECT, user_id=42)[0]
    old = repository.begin(original, role='read', version=1)
    latest = repository.begin(old, role='write', version=2)
    repository.complete(latest, role='write', version=2, key_state='pending')
    repository.complete(old, role='read', version=1, key_state='revoking')
    current = repository.workspaces(PROJECT, user_id=42)[0]
    assert current.access_role == 'write'
    assert current.applied_version == 2
    assert repository.binding(current.workspace_id, PROJECT).fields['deploy_key_state'] == 'pending'


def test_write_gate_requires_completed_matching_policy():
    """验证写入门禁在未开始与 begin 后均报瞬态 pending，完成后才放行。"""
    from backend.exceptions import WorkspaceCodeAccessPending, WorkspaceConflictError
    _, repository, workspace = environment()
    # 未开始应用：瞬态 pending（子类保持，API 409 语义不变）
    with pytest.raises(WorkspaceCodeAccessPending, match="reconciliation is pending"):
        repository.assert_writable(workspace, 1)
    pending = repository.begin(repository.workspaces(PROJECT)[0], role='write', version=1)
    # begin 之后 complete 之前：仍然瞬态 pending
    with pytest.raises(WorkspaceCodeAccessPending, match="reconciliation is pending"):
        repository.assert_writable(workspace, 1)
    repository.complete(pending, role='write', version=1, key_state='active')
    repository.assert_writable(workspace, 1)


def test_write_gate_pending_is_distinct_from_terminal_conflict():
    """瞬态 pending 与终态冲突必须是不同异常：worker 只 defer 前者。"""
    from backend.exceptions import WorkspaceCodeAccessPending, WorkspaceConflictError
    data, repository, workspace = environment()
    # 工作区不存在是终态，不得误判为可重试的 pending
    with pytest.raises(WorkspaceConflictError, match="unavailable") as excinfo:
        repository.assert_writable('11111111-1111-4111-8111-111111111111', 1)
    assert not isinstance(excinfo.value, WorkspaceCodeAccessPending)
    # 已应用但角色只读：等待成员同步降级/升级，仍是瞬态 pending
    fact = repository.workspaces(PROJECT)[0]
    current = repository.begin(fact, role='read', version=1)
    repository.complete(current, role='read', version=1, key_state='active')
    with pytest.raises(WorkspaceCodeAccessPending, match="reconciliation is pending"):
        repository.assert_writable(workspace, 1)
    # 版本高于已应用版本：等待同步推进，仍是瞬态 pending
    with pytest.raises(WorkspaceCodeAccessPending, match="reconciliation is pending"):
        repository.assert_writable(workspace, 2)


def test_unfinished_workspace_policy_is_requeued_even_when_scm_is_current():
    """验证策略未 complete 时该用户仍在待处理集合内，完成后被移出。"""
    _, repository, _ = environment()
    current = repository.begin(repository.workspaces(PROJECT)[0], role='read', version=2)
    assert repository.pending_users(PROJECT, 2) == {42}
    repository.complete(current, role='read', version=2, key_state='revoking')
    assert repository.pending_users(PROJECT, 2) == set()
