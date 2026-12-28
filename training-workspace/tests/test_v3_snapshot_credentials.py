from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from src.plugin_sdk.testing import FakeHost
from src.plugin_sdk.secret_delegation import SecretDelegationLease


pytestmark = pytest.mark.unit


def _host() -> FakeHost:
    """创建测试宿主，声明快照凭据所需的模型"""
    host = FakeHost(plugin_id="training-workspace").declare_model(
        "WorkspaceGitBinding",
        fields={
            "id": "uuid", "workspace_id": "uuid", "project_id": "uuid",
            "code_repository_id": "uuid", "https_clone_url": "str",
            "ssh_clone_url": "str", "snapshot_private_key_secret_ref": "str",
            "deploy_key_state": "str", "state": "str",
        },
        operations=("list",),
        readable_fields=(
            "id", "workspace_id", "project_id", "code_repository_id",
            "https_clone_url", "ssh_clone_url", "snapshot_private_key_secret_ref",
            "deploy_key_state", "state",
        ),
        writable_fields=(),
        filters={
            "workspace_id": ("eq",), "project_id": ("eq",),
            "code_repository_id": ("eq",), "state": ("eq",),
        },
        ordering=("id",),
    )
    host.declare_model('Workspace', fields={'id': 'uuid', 'project_id': 'uuid', 'owner_user_id': 'int', 'deleted_at': 'datetime'},
        operations=('get',), readable_fields=('id', 'project_id', 'owner_user_id', 'deleted_at'), writable_fields=(), filters={}, ordering=())
    fields = {'id': 'uuid', 'workspace_id': 'uuid', 'actor_user_id': 'int', 'kind': 'str', 'state': 'str',
        'request_json': 'json', 'result_json': 'json', 'version': 'bigint'}
    host.declare_model('WorkspaceOperation', fields=fields, operations=('get', 'update'), readable_fields=tuple(fields),
        writable_fields=('result_json',), filters={}, ordering=(), version_field='version')
    return host


def _intent(host, workspace_id, project_id, repository_id, operation_id, commit_sha):
    """构建快照意图的测试数据，创建工作区和操作记录"""
    host.gateway.declared_v3_models['Workspace'].rows.append({'id': workspace_id, 'project_id': project_id, 'owner_user_id': 7, 'deleted_at': None})
    host.gateway.declared_v3_models['WorkspaceOperation'].rows.append({'id': operation_id, 'workspace_id': workspace_id,
        'actor_user_id': 7, 'kind': 'submit_training', 'state': 'running', 'version': 1, 'result_json': {},
        'request_json': {'project_id': project_id, 'repository_id': repository_id, 'commit_sha': commit_sha}})


def _lease(**kwargs):
    """构建密钥委托租约的测试数据"""
    return SecretDelegationLease(token='delegation-token', issuer_plugin_id='training-workspace',
        target_plugin_id=kwargs['target_plugin_id'], target_namespace=kwargs['target_namespace'],
        target_key=kwargs['target_key'], purpose=kwargs['purpose'], expires_at=kwargs['expires_at'])


def test_snapshot_delegation_checkpoint_binds_owner_operation_and_fixed_expiry():
    """验证快照委托检查点绑定所有者、操作和固定过期时间"""
    from backend.repositories import WorkspaceGitBindingRepository

    host = _host()
    workspace_id, project_id, repository_id, operation_id = (str(uuid4()) for _ in range(4))
    _intent(host, workspace_id, project_id, repository_id, operation_id, 'b' * 40)
    repository = WorkspaceGitBindingRepository(host.context().data)
    request = dict(operation_id=operation_id, workspace_id=workspace_id, project_id=project_id,
        repository_id=repository_id, commit_sha='b' * 40, user_id=7)
    assert repository.prepare_snapshot_delegation(**request, now=1_000) == 1_300
    assert repository.prepare_snapshot_delegation(**request, now=1_010) == 1_300
    row = host.gateway.declared_v3_models['WorkspaceOperation'].rows[0]
    version = row['version']
    with pytest.raises(PermissionError):
        repository.prepare_snapshot_delegation(**{**request, 'user_id': 8}, now=1_020)
    with pytest.raises(ValueError):
        repository.prepare_snapshot_delegation(**{**request, 'commit_sha': 'c' * 40}, now=1_020)
    with pytest.raises(ValueError):
        repository.prepare_snapshot_delegation(**request, now=1_301)
    assert row['version'] == version
    assert row['result_json']['snapshot_delegation_expires_at'] == 1_300


@pytest.mark.parametrize("deploy_key_state", ["active", "verified"])
def test_v3_snapshot_credential_delegates_persisted_readonly_deploy_key(
    deploy_key_state: str,
) -> None:
    """验证 v3 快照凭据委托持久化的只读部署密钥"""
    from backend.dtos import ActorContext
    from backend.repositories import WorkspaceGitBindingRepository
    from backend.services.snapshot_credentials import WorkspaceSnapshotCredentialService

    host = _host()
    workspace_id = str(uuid4())
    project_id = str(uuid4())
    repository_id = str(uuid4())
    operation_id = str(uuid4())
    _intent(host, workspace_id, project_id, repository_id, operation_id, 'a' * 40)
    host.gateway.declared_v3_models["WorkspaceGitBinding"].rows.append({
        "id": str(uuid4()),
        "workspace_id": workspace_id,
        "project_id": project_id,
        "code_repository_id": repository_id,
        "https_clone_url": "https://git.example.test/team/repository.git",
        "ssh_clone_url": "ssh://git@git.example.test/team/repository.git",
        "snapshot_private_key_secret_ref": (
            f"plugin-secret://training-workspace/workspace-git/{workspace_id}-snapshot"
        ),
        "deploy_key_state": deploy_key_state,
        "state": "active",
    })
    now = datetime(2026, 7, 17, 12, tzinfo=timezone.utc)
    delegations: list[dict[str, object]] = []
    snapshot_calls: list[dict[str, object]] = []
    service = WorkspaceSnapshotCredentialService(
        WorkspaceGitBindingRepository(host.context().data),
        issue_delegation=lambda **kwargs: delegations.append(kwargs) or _lease(**kwargs),
        create_snapshot=lambda _actor, **kwargs: snapshot_calls.append(kwargs) or {"id": "snapshot"},
        clock=lambda: now,
        require_code_access=lambda _project, _user: 1,
    )

    result = service.create(ActorContext(user_id=7), {
        "operation_id": operation_id,
        "workspace_id": workspace_id,
        "project_id": project_id,
        "repository_id": repository_id,
        "commit_sha": "a" * 40,
    })

    assert result == {"id": "snapshot"}
    assert snapshot_calls[0]["repository_id"] == repository_id
    assert snapshot_calls[0]["credential_delegation"] == "delegation-token"
    assert delegations[0]["source_namespace"] == "workspace-git"
    assert delegations[0]["source_key"] == f"{workspace_id}-snapshot"
    assert delegations[0]["target_key"] == f"workspace-snapshot-{operation_id}"
    assert delegations[0]['retain_source'] is True
    service.create(ActorContext(user_id=7), {'operation_id': operation_id, 'workspace_id': workspace_id,
        'project_id': project_id, 'repository_id': repository_id, 'commit_sha': 'a' * 40})
    assert delegations[1]['expires_at'] == delegations[0]['expires_at']


def test_v3_snapshot_credential_missing_binding_fails_before_external_calls() -> None:
    """验证 v3 快照凭据缺失绑定在外部调用前失败"""
    from backend.dtos import ActorContext
    from backend.exceptions import WorkspaceProtocolError
    from backend.repositories import WorkspaceGitBindingRepository
    from backend.services.snapshot_credentials import WorkspaceSnapshotCredentialService

    host = _host()
    external: list[str] = []
    service = WorkspaceSnapshotCredentialService(
        WorkspaceGitBindingRepository(host.context().data),
        issue_delegation=lambda **_kwargs: external.append("delegate"),
        create_snapshot=lambda *_args, **_kwargs: external.append("snapshot"),
    )
    with pytest.raises(WorkspaceProtocolError, match="binding"):
        service.create(ActorContext(user_id=7), {
            "operation_id": str(uuid4()), "workspace_id": str(uuid4()),
            "project_id": str(uuid4()), "repository_id": str(uuid4()),
            "commit_sha": "b" * 40,
        })
    assert external == []


def test_v3_snapshot_credential_accepts_typed_secret_delegation_lease() -> None:
    """验证 v3 快照凭据接受类型化密钥委托租约"""
    from backend.dtos import ActorContext
    from backend.repositories import WorkspaceGitBindingRepository
    from backend.services.snapshot_credentials import WorkspaceSnapshotCredentialService

    host = _host()
    workspace_id = str(uuid4())
    project_id = str(uuid4())
    repository_id = str(uuid4())
    operation_id = str(uuid4())
    _intent(host, workspace_id, project_id, repository_id, operation_id, 'c' * 40)
    host.gateway.declared_v3_models["WorkspaceGitBinding"].rows.append({
        "id": str(uuid4()),
        "workspace_id": workspace_id,
        "project_id": project_id,
        "code_repository_id": repository_id,
        "https_clone_url": "https://git.example.test/team/repository.git",
        "ssh_clone_url": "ssh://git@git.example.test/team/repository.git",
        "snapshot_private_key_secret_ref": (
            f"plugin-secret://training-workspace/workspace-git/{workspace_id}-snapshot"
        ),
        "deploy_key_state": "verified",
        "state": "active",
    })
    result = WorkspaceSnapshotCredentialService(
        WorkspaceGitBindingRepository(host.context().data),
        issue_delegation=lambda **kwargs: SecretDelegationLease(
            token="typed-token",
            issuer_plugin_id="training-workspace",
            target_plugin_id="training-core",
            target_namespace=f"project-{project_id}",
            target_key=f"workspace-snapshot-{operation_id}",
            purpose="git-source-archive",
            expires_at=kwargs['expires_at'],
        ),
        create_snapshot=lambda _actor, **kwargs: kwargs,
        clock=lambda: datetime(2026, 7, 17, 12, tzinfo=timezone.utc),
        require_code_access=lambda _project, _user: 1,
    ).create(ActorContext(user_id=7), {
        "operation_id": operation_id,
        "workspace_id": workspace_id,
        "project_id": project_id,
        "repository_id": repository_id,
        "commit_sha": "c" * 40,
    })

    assert result["credential_delegation"] == "typed-token"
