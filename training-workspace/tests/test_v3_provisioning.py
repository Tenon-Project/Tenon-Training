from __future__ import annotations

from uuid import uuid4
from types import SimpleNamespace

import pytest
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("clone_url", "accepted"),
    (
        ("https://git.example.test/team/repo.git", True),
        ("http://localhost/team/repo.git", True),
        ("http://127.0.0.1/team/repo.git", True),
        ("http://workspace-0123456789ab.localhost/team/repo.git", True),
        ("http://localhost:18000/team/repo.git", False),
        ("http://git.example.test/team/repo.git", False),
        ("http://localhost.evil.test/team/repo.git", False),
        ("http://workspace-0123456789ab.localhost.evil.test/team/repo.git", False),
        ("https://user:secret@git.example.test/team/repo.git", False),
    ),
)
def test_v3_provisioning_allows_http_only_for_exact_loopback_hosts(
    clone_url,
    accepted,
) -> None:
    """验证 v3 供给仅对精确回环主机允许 HTTP"""
    from backend.services.provisioning import _valid_clone_urls

    assert _valid_clone_urls(
        clone_url,
        "ssh://git@git.example.test/team/repo.git",
    ) is accepted


def _host() -> FakeHost:
    """创建测试宿主，声明供给所需的模型"""
    host = FakeHost(plugin_id="training-workspace")
    host.declare_model(
        "Workspace",
        fields={"id": "uuid", "project_id": "uuid", "owner_user_id": "int", "name": "str", "state": "str", "version": "int", "desired_state": "str"},
        operations=("get",), readable_fields=("id", "project_id", "owner_user_id", "name", "state", "version", "desired_state"),
        writable_fields=(), filters={}, ordering=(),
    )
    host.declare_model(
        "WorkspaceOperation",
        fields={"id": "uuid", "version": "int", "workspace_id": "uuid", "kind": "str", "state": "str", "request_json": "json", "expected_workspace_version": "int"},
        operations=("get", "update"), readable_fields=("id", "version", "workspace_id", "kind", "state", "request_json", "expected_workspace_version"),
        writable_fields=("request_json",), filters={}, ordering=(),
    )
    fields = {
        "id": "uuid", "workspace_id": "uuid", "project_id": "uuid", "code_repository_id": "uuid",
        "https_clone_url": "str", "ssh_clone_url": "str", "default_branch": "str",
        "interactive_private_key_secret_ref": "str", "interactive_public_key": "str",
        "interactive_key_fingerprint": "str", "interactive_grant_id": "uuid",
        "snapshot_private_key_secret_ref": "str", "snapshot_public_key": "str",
        "snapshot_key_fingerprint": "str", "snapshot_grant_id": "uuid",
        "ssh_known_hosts_secret_ref": "str", "deploy_key_state": "str",
        "checkout_ref": "str", "initial_commit": "str", "last_push_commit": "str",
        "state": "str", "repository_version": "int",
    }
    return host.declare_model(
        "WorkspaceGitBinding", fields=fields, operations=("list", "update"),
        readable_fields=tuple(fields),
        writable_fields=(
            "https_clone_url", "ssh_clone_url", "default_branch", "checkout_ref",
            "initial_commit", "last_push_commit", "state",
            "interactive_private_key_secret_ref", "interactive_public_key",
            "interactive_key_fingerprint", "interactive_grant_id",
            "snapshot_private_key_secret_ref", "snapshot_public_key",
            "snapshot_key_fingerprint", "snapshot_grant_id",
            "ssh_known_hosts_secret_ref", "deploy_key_state",
        ),
        filters={"workspace_id": ("eq",), "project_id": ("eq",)}, ordering=("id",), version_field="repository_version",
    )


def _key_store(*, generate=None):
    """创建密钥存储的测试实现，配置认领和解析回调"""
    from backend.services.provisioning_key_material import WorkspaceProvisioningKeyStore
    from backend.services.deploy_key_material import generate_workspace_deploy_key_pair
    from src.plugin_sdk.errors import PluginConflictError

    rows = {}

    def claim(namespace, key, value, token, *, metadata, allow_reclaim=True):
        identity = (namespace, key)
        if identity in rows:
            if rows[identity].get('revoked'):
                if not allow_reclaim:
                    raise PluginConflictError('claim cannot be reactivated')
                del rows[identity]
                return claim(namespace, key, value, token, metadata=metadata, allow_reclaim=allow_reclaim)
            if rows[identity]['resolved'].value != value or rows[identity]['metadata'] != metadata:
                raise PluginConflictError('claim already exists')
            return None
        rows[identity] = {'metadata': metadata, 'resolved': SimpleNamespace(plugin_id='training-workspace',
            namespace=namespace, key=key, value=value, claim_token=token, claim_id=str(uuid4()), claim_generation=1)}

    def describe(namespace, key):
        return {'plugin_id': 'training-workspace', 'namespace': namespace, 'key': key,
            'revoked': rows[(namespace, key)].get('revoked', False), 'expires_at': None, 'metadata': rows[(namespace, key)]['metadata']}

    def resolve(namespace, key):
        if rows[(namespace, key)].get('revoked'):
            raise KeyError(key)
        return rows[(namespace, key)]['resolved']

    def retire(namespace, key):
        rows[(namespace, key)]['revoked'] = True
        return True

    store = WorkspaceProvisioningKeyStore(claim=claim, describe=describe,
        resolve=resolve, generate=generate or generate_workspace_deploy_key_pair, retire=retire)
    return store, rows


def _missing_native_key(_payload):
    """模拟缺失原生密钥的错误响应"""
    from src.plugin_sdk.errors import PluginNotFoundError
    raise PluginNotFoundError('not created', code='scm.deploy_key_not_found')


@pytest.mark.parametrize("operation_state", ("pending", "succeeded"))
@pytest.mark.parametrize('repository_source', ('new', 'project'))
def test_v3_provisioning_activates_binding_with_cas_after_external_registration(
    operation_state: str,
    repository_source: str,
) -> None:
    """验证 v3 供给在外部注册后用 CAS 激活绑定"""
    from backend.repositories import WorkspaceProvisioningRepository
    from backend.services.provisioning import WorkspaceProvisioningService
    from backend.services.deploy_key_material import WorkspaceDeployKeyPair

    host = _host()
    workspace_id, operation_id, project_id, repository_id, binding_id = (str(uuid4()) for _ in range(5))
    host.gateway.declared_v3_models["Workspace"].rows.append({
        "id": workspace_id, "project_id": project_id, "owner_user_id": 7,
        "name": "workspace", "version": 2,
    })
    host.gateway.declared_v3_models["WorkspaceOperation"].rows.append({
        "id": operation_id, "version": 1, "workspace_id": workspace_id, "kind": "create", "state": operation_state,
        "request_json": {"repository_name": "repo", "repository_source": repository_source}, "expected_workspace_version": 2,
    })
    host.gateway.declared_v3_models["WorkspaceGitBinding"].rows.append({
        "id": binding_id, "workspace_id": workspace_id, "code_repository_id": repository_id,
        "https_clone_url": "", "ssh_clone_url": "", "default_branch": "main",
        "checkout_ref": "main", "initial_commit": "", "last_push_commit": "",
        "state": "provisioning", "repository_version": 1, "deploy_key_state": "pending",
    })
    remote = {
        "owner_plugin_id": 'training-workspace' if repository_source == 'project' else "test-scm-provider", "project_id": project_id,
        "code_repository_id": repository_id,
        "organization_name": "team", "repository_name": "repo", "default_branch": "main",
        "https_clone_url": "https://git.example.test/team/repo.git",
        "ssh_clone_url": "ssh://git@git.example.test/team/repo.git", "state": "active",
        "last_commit": "a" * 40, "webhook_ready": True,
    }
    grant_ids = {
        "interactive_git": str(uuid4()),
        "training_snapshot": str(uuid4()),
    }
    from backend.services.deploy_key_material import generate_workspace_deploy_key_pair
    pairs = (generate_workspace_deploy_key_pair(comment='interactive'), generate_workspace_deploy_key_pair(comment='snapshot'))
    fingerprints = {'interactive_git': pairs[0].fingerprint, 'training_snapshot': pairs[1].fingerprint}
    generated = iter(pairs)
    key_store, _ = _key_store(generate=lambda **_kwargs: next(generated))
    begun: list[dict[str, object]] = []
    completed: list[dict[str, object]] = []
    enqueued_memberships: list[tuple[str, int, str, str]] = []

    def complete_create(**kwargs):
        completed.append(kwargs)
        return {"completed": kwargs["operation_id"]}

    from backend.services.editor_repository import EditorRepository
    selected = EditorRepository.parse({'project_id': project_id, 'repository_id': repository_id, 'user_id': 7,
        'membership_version': 1, 'name': 'repo', 'url': remote['ssh_clone_url'],
        'web_url': remote['https_clone_url'].removesuffix('.git'), 'default_branch': 'main'}, project_id=project_id, user_id=7)

    registered: list[dict[str, object]] = []

    def register_code_repository(payload):
        registered.append(dict(payload))
        return {
            "id": repository_id, "project_id": project_id, "url": remote["ssh_clone_url"],
            "credential_ref": "", "default_branch": "main", "status": "active",
            "web_url": remote['https_clone_url'].removesuffix('.git'),
        }

    service = WorkspaceProvisioningService(
        WorkspaceProvisioningRepository(host.context().data),
        create_remote_repository=lambda _payload: remote if repository_source == 'new' else pytest.fail('project repository must not be created again'),
        get_remote_repository=lambda _payload: remote,
        resolve_editor_repository=lambda _project, _user, _repository: selected,
        register_code_repository=register_code_repository,
        ensure_deploy_key=lambda payload: {
            "grant_id": grant_ids[payload["purpose"]],
            "code_repository_id": repository_id,
            "consumer_resource_id": workspace_id,
            "purpose": payload["purpose"],
            "access": payload["access"],
            "fingerprint": fingerprints[payload["purpose"]],
            "state": "active",
            "ssh_known_hosts": "git.example.test ssh-ed25519 AAAAHOST\n",
        },
        revoke_deploy_key=lambda _payload: pytest.fail("success must not revoke"),
        enqueue_membership=lambda project, actor, repository, workspace: enqueued_memberships.append(
            (project, actor, repository, workspace)
        ),
        require_code_access=lambda _project, _user: 1,
        key_store=key_store,
        get_deploy_key_policy=lambda _payload: {'project_id': project_id, 'code_repository_id': repository_id,
            'ssh_clone_url': remote['ssh_clone_url'], 'ssh_known_hosts': 'git.example.test ssh-ed25519 AAAAHOST\n'},
        get_deploy_key_status=_missing_native_key,
        begin_operation=lambda **kwargs: begun.append(kwargs),
        complete_create=complete_create,
    )

    result = service.process({
        "operation_id": operation_id, "workspace_id": workspace_id,
        "kind": "create", "workspace_version": 2,
    })

    if operation_state == "pending":
        assert result == {"completed": operation_id}
        assert len(begun) == len(completed) == 1
    else:
        assert result == {
            "workspace": {"id": workspace_id, "version": 2},
            "operation": {"id": operation_id, "state": "succeeded"},
            "deploy_key_migrated": True,
        }
        assert begun == []
        assert completed == []
    binding = host.gateway.declared_v3_models["WorkspaceGitBinding"].rows[0]
    assert binding["state"] == "active"
    assert binding["repository_version"] == 5
    assert binding["https_clone_url"] == remote["https_clone_url"]
    assert binding["deploy_key_state"] == "active"
    # 成员初始同步按工作区作用域派发：私有编辑器工作区在同一托管仓库上跨代
    # 重建，仅仓库级幂等键会被上一代消费，新工作区的策略应用任务被跳过。
    assert enqueued_memberships == [(project_id, 7, repository_id, workspace_id)]
    # 幂等登记对两种来源统一执行：既有项目仓库走此路径收敛克隆地址
    # （training-core 侧持久化副本与实时远端值对齐，设置漂移后自愈）。
    assert len(registered) == 1
    assert registered[0]["url"] == remote["ssh_clone_url"]
    assert registered[0]["web_url"] == remote["https_clone_url"].removesuffix(".git")


def test_v3_provisioning_converges_stale_editor_repository_url_on_settings_drift() -> None:
    """部署设置漂移（ssh_domain 变更）时按身份放行并收敛持久化副本。

    回归场景：绑定行创建时 ssh_domain 为单标签别名，之后改为多标签网关域名，
    training-core 侧授权选择仍是旧快照；身份（名称+默认分支）一致必须放行，
    工作区绑定与登记收敛均取实时远端值。
    """
    from backend.repositories import WorkspaceProvisioningRepository
    from backend.services.editor_repository import EditorRepository
    from backend.services.provisioning import WorkspaceProvisioningService

    host = _host()
    workspace_id, operation_id, project_id, repository_id, binding_id = (str(uuid4()) for _ in range(5))
    stale_ssh = "ssh://git@gitea-ssh:443/team/repo.git"
    live_ssh = "ssh://git@gitea-ssh.localhost:443/team/repo.git"
    https_url = "https://git.example.test/team/repo.git"
    host.gateway.declared_v3_models["Workspace"].rows.append({
        "id": workspace_id, "project_id": project_id, "owner_user_id": 7,
        "name": "workspace", "version": 2,
    })
    host.gateway.declared_v3_models["WorkspaceOperation"].rows.append({
        "id": operation_id, "version": 1, "workspace_id": workspace_id, "kind": "create", "state": "pending",
        "request_json": {"repository_name": "repo", "repository_source": "project"}, "expected_workspace_version": 2,
    })
    host.gateway.declared_v3_models["WorkspaceGitBinding"].rows.append({
        "id": binding_id, "workspace_id": workspace_id, "code_repository_id": repository_id,
        "https_clone_url": "", "ssh_clone_url": "", "default_branch": "main",
        "checkout_ref": "main", "initial_commit": "", "last_push_commit": "",
        "state": "provisioning", "repository_version": 1, "deploy_key_state": "pending",
    })
    remote = {
        "owner_plugin_id": "training-workspace", "project_id": project_id,
        "code_repository_id": repository_id,
        "organization_name": "team", "repository_name": "repo", "default_branch": "main",
        "https_clone_url": https_url, "ssh_clone_url": live_ssh, "state": "active",
        "last_commit": "a" * 40, "webhook_ready": True,
    }
    grant_ids = {"interactive_git": str(uuid4()), "training_snapshot": str(uuid4())}
    from backend.services.deploy_key_material import generate_workspace_deploy_key_pair
    pairs = (generate_workspace_deploy_key_pair(comment='interactive'), generate_workspace_deploy_key_pair(comment='snapshot'))
    fingerprints = {'interactive_git': pairs[0].fingerprint, 'training_snapshot': pairs[1].fingerprint}
    generated = iter(pairs)
    key_store, _ = _key_store(generate=lambda **_kwargs: next(generated))
    registered: list[dict[str, object]] = []

    def register_code_repository(payload):
        registered.append(dict(payload))
        return {
            "id": repository_id, "project_id": project_id, "url": payload["url"],
            "credential_ref": "", "default_branch": "main", "status": "active",
            "web_url": payload["web_url"],
        }

    # 授权选择仍是旧快照（单标签 ssh 地址），https 未漂移
    selected = EditorRepository.parse({'project_id': project_id, 'repository_id': repository_id, 'user_id': 7,
        'membership_version': 1, 'name': 'repo', 'url': stale_ssh,
        'web_url': https_url.removesuffix('.git'), 'default_branch': 'main'}, project_id=project_id, user_id=7)

    service = WorkspaceProvisioningService(
        WorkspaceProvisioningRepository(host.context().data),
        create_remote_repository=lambda _payload: pytest.fail('project repository must not be created again'),
        get_remote_repository=lambda _payload: remote,
        resolve_editor_repository=lambda _project, _user, _repository: selected,
        register_code_repository=register_code_repository,
        ensure_deploy_key=lambda payload: {
            "grant_id": grant_ids[payload["purpose"]],
            "code_repository_id": repository_id,
            "consumer_resource_id": workspace_id,
            "purpose": payload["purpose"],
            "access": payload["access"],
            "fingerprint": fingerprints[payload["purpose"]],
            "state": "active",
            "ssh_known_hosts": "git.example.test ssh-ed25519 AAAAHOST\n",
        },
        revoke_deploy_key=lambda _payload: pytest.fail("success must not revoke"),
        enqueue_membership=lambda *_args: None,
        require_code_access=lambda _project, _user: 1,
        key_store=key_store,
        get_deploy_key_policy=lambda _payload: {'project_id': project_id, 'code_repository_id': repository_id,
            'ssh_clone_url': live_ssh, 'ssh_known_hosts': 'git.example.test ssh-ed25519 AAAAHOST\n'},
        get_deploy_key_status=_missing_native_key,
        begin_operation=lambda **_kwargs: None,
        complete_create=lambda **kwargs: {"completed": kwargs["operation_id"]},
    )

    service.process({
        "operation_id": operation_id, "workspace_id": workspace_id,
        "kind": "create", "workspace_version": 2,
    })

    binding = host.gateway.declared_v3_models["WorkspaceGitBinding"].rows[0]
    assert binding["state"] == "active"
    assert binding["ssh_clone_url"] == live_ssh
    assert binding["https_clone_url"] == https_url
    # training-core 副本收敛到实时地址（而非沿用旧快照）
    assert len(registered) == 1
    assert registered[0]["url"] == live_ssh
    assert registered[0]["web_url"] == https_url.removesuffix(".git")


def test_v3_provisioning_rejects_identity_drift_even_when_urls_match() -> None:
    """仓库身份漂移（名称/默认分支不一致）必须拒绝，URL 一致也不能放行。"""
    from backend.exceptions import WorkspaceProtocolError
    from backend.repositories import WorkspaceProvisioningRepository
    from backend.services.editor_repository import EditorRepository
    from backend.services.provisioning import WorkspaceProvisioningService
    from backend.services.deploy_key_material import generate_workspace_deploy_key_pair

    for drifted_field, drifted_value in (("repository_name", "other"), ("default_branch", "dev")):
        host = _host()
        workspace_id, operation_id, project_id, repository_id, binding_id = (str(uuid4()) for _ in range(5))
        host.gateway.declared_v3_models["Workspace"].rows.append({
            "id": workspace_id, "project_id": project_id, "owner_user_id": 7,
            "name": "workspace", "version": 2,
        })
        host.gateway.declared_v3_models["WorkspaceOperation"].rows.append({
            "id": operation_id, "version": 1, "workspace_id": workspace_id, "kind": "create", "state": "pending",
            "request_json": {"repository_name": "repo", "repository_source": "project"}, "expected_workspace_version": 2,
        })
        host.gateway.declared_v3_models["WorkspaceGitBinding"].rows.append({
            "id": binding_id, "workspace_id": workspace_id, "code_repository_id": repository_id,
            "https_clone_url": "", "ssh_clone_url": "", "default_branch": "main",
            "checkout_ref": "main", "initial_commit": "", "last_push_commit": "",
            "state": "provisioning", "repository_version": 1, "deploy_key_state": "pending",
        })
        remote = {
            "owner_plugin_id": "training-workspace", "project_id": project_id,
            "code_repository_id": repository_id,
            "organization_name": "team", "repository_name": "repo", "default_branch": "main",
            "https_clone_url": "https://git.example.test/team/repo.git",
            "ssh_clone_url": "ssh://git@git.example.test/team/repo.git", "state": "active",
            "last_commit": "a" * 40, "webhook_ready": True,
        }
        remote[drifted_field] = drifted_value
        selected = EditorRepository.parse({'project_id': project_id, 'repository_id': repository_id, 'user_id': 7,
            'membership_version': 1, 'name': 'repo', 'url': 'ssh://git@git.example.test/team/repo.git',
            'web_url': 'https://git.example.test/team/repo', 'default_branch': 'main'}, project_id=project_id, user_id=7)
        pairs = (generate_workspace_deploy_key_pair(comment='interactive'), generate_workspace_deploy_key_pair(comment='snapshot'))
        generated = iter(pairs)
        key_store, _ = _key_store(generate=lambda **_kwargs: next(generated))
        service = WorkspaceProvisioningService(
            WorkspaceProvisioningRepository(host.context().data),
            create_remote_repository=lambda _payload: pytest.fail('project repository must not be created again'),
            get_remote_repository=lambda _payload: remote,
            resolve_editor_repository=lambda _project, _user, _repository: selected,
            register_code_repository=lambda _payload: pytest.fail("identity drift must not reach registration"),
            ensure_deploy_key=lambda _payload: pytest.fail("identity drift must not reach deploy keys"),
            revoke_deploy_key=lambda _payload: None,
            enqueue_membership=lambda *_args: None,
            require_code_access=lambda _project, _user: 1,
            key_store=key_store,
            get_deploy_key_policy=lambda _payload: pytest.fail("identity drift must not reach policy"),
            get_deploy_key_status=lambda _payload: pytest.fail("identity drift must not reach deploy keys"),
            begin_operation=lambda **_kwargs: None,
            complete_create=lambda **_kwargs: pytest.fail("identity drift must not complete"),
        )

        with pytest.raises(WorkspaceProtocolError, match="differs from authorized project binding"):
            service.process({
                "operation_id": operation_id, "workspace_id": workspace_id,
                "kind": "create", "workspace_version": 2,
            })


@pytest.mark.parametrize("operation_state, expected", (
    ("succeeded", "noop"),
    ("running", "conflict"),
))
def test_v3_provisioning_rerun_superseded_by_delete(operation_state, expected) -> None:
    """工作区已进入删除流程时，create 收敛重跑不得复活已吊销密钥。

    回归场景：delete 已吊销 Git 密钥（SCM 侧 revoked）后，维护任务按分钟重跑
    create 操作，旧逻辑对 revoked 绑定重新 ensure 会签发新密钥、把绑定行复活为
    active 并误判 create 成功，随后 delete 任务因速率限制死信，新密钥永不被回收。
    revoking 排空期（持久化清理分支）不受本守卫影响。
    """
    from backend.exceptions import WorkspaceConflictError
    from backend.repositories import WorkspaceProvisioningRepository
    from backend.services.provisioning import WorkspaceProvisioningService

    host = _host()
    workspace_id, operation_id, project_id, repository_id, binding_id = (str(uuid4()) for _ in range(5))
    host.gateway.declared_v3_models["Workspace"].rows.append({
        "id": workspace_id, "project_id": project_id, "owner_user_id": 7,
        "name": "workspace", "version": 3, "state": "failed", "desired_state": "deleted",
    })
    host.gateway.declared_v3_models["WorkspaceOperation"].rows.append({
        "id": operation_id, "version": 1, "workspace_id": workspace_id, "kind": "create",
        "state": operation_state, "request_json": {"repository_name": "repo"},
    })
    binding = {
        "id": binding_id, "workspace_id": workspace_id, "code_repository_id": repository_id,
        "https_clone_url": "", "ssh_clone_url": "", "default_branch": "main",
        "checkout_ref": "main", "initial_commit": "", "last_push_commit": "",
        "state": "active", "repository_version": 1, "deploy_key_state": "revoked",
    }
    host.gateway.declared_v3_models["WorkspaceGitBinding"].rows.append(binding)

    service = WorkspaceProvisioningService(
        WorkspaceProvisioningRepository(host.context().data),
        create_remote_repository=lambda _payload: pytest.fail("delete must not create repository"),
        get_remote_repository=lambda _payload: pytest.fail("delete must not read remote repository"),
        resolve_editor_repository=lambda *_args: pytest.fail("delete must not resolve editor repository"),
        register_code_repository=lambda _payload: pytest.fail("delete must not register repository"),
        ensure_deploy_key=lambda _payload: pytest.fail("delete must not resurrect deploy keys"),
        revoke_deploy_key=lambda _payload: pytest.fail("delete op owns revocation"),
        enqueue_membership=lambda *_args: None,
        require_code_access=lambda _project, _user: 1,
        key_store=_key_store()[0],
        get_deploy_key_policy=lambda _payload: pytest.fail("delete must not read key policy"),
        get_deploy_key_status=lambda _payload: pytest.fail("delete must not read key status"),
        begin_operation=lambda **_kwargs: pytest.fail("delete must not begin operation"),
        complete_create=lambda **_kwargs: pytest.fail("delete must not finalize create"),
    )

    if expected == "noop":
        result = service.process({
            "operation_id": operation_id, "workspace_id": workspace_id,
            "kind": "create", "workspace_version": 3,
        })
        assert result == {
            "workspace": {"id": workspace_id, "version": 3},
            "operation": {"id": operation_id, "state": "succeeded"},
            "superseded_by_delete": True,
        }
        # 绑定行保持原样：密钥材料未被重新签发或改写
        assert host.gateway.declared_v3_models["WorkspaceGitBinding"].rows[0] == binding
    else:
        with pytest.raises(WorkspaceConflictError, match="superseded by delete"):
            service.process({
                "operation_id": operation_id, "workspace_id": workspace_id,
                "kind": "create", "workspace_version": 3,
            })
        assert host.gateway.declared_v3_models["WorkspaceGitBinding"].rows[0] == binding


def test_v3_provisioning_revoking_cleanup_still_runs_during_delete() -> None:
    """revoking 排空期的持久化清理分支在删除中仍可执行（不复活密钥）。"""
    from backend.repositories import WorkspaceProvisioningRepository
    from backend.services.provisioning import WorkspaceProvisioningService

    host = _host()
    workspace_id, operation_id, project_id, repository_id, binding_id = (str(uuid4()) for _ in range(5))
    host.gateway.declared_v3_models["Workspace"].rows.append({
        "id": workspace_id, "project_id": project_id, "owner_user_id": 7,
        "name": "workspace", "version": 3, "state": "failed", "desired_state": "deleted",
    })
    host.gateway.declared_v3_models["WorkspaceOperation"].rows.append({
        "id": operation_id, "version": 1, "workspace_id": workspace_id, "kind": "create",
        "state": "failed", "request_json": {"repository_name": "repo"},
    })
    host.gateway.declared_v3_models["WorkspaceGitBinding"].rows.append({
        "id": binding_id, "workspace_id": workspace_id, "code_repository_id": repository_id,
        "project_id": project_id,
        "https_clone_url": "", "ssh_clone_url": "", "default_branch": "main",
        "checkout_ref": "main", "initial_commit": "", "last_push_commit": "",
        "state": "active", "repository_version": 1, "deploy_key_state": "revoking",
        "interactive_private_key_secret_ref": (
            f"plugin-secret://training-workspace/workspace-git/{workspace_id}-1-interactive"
        ),
        "snapshot_private_key_secret_ref": (
            f"plugin-secret://training-workspace/workspace-git/{workspace_id}-1-snapshot"
        ),
        "ssh_known_hosts_secret_ref": (
            f"plugin-secret://training-workspace/workspace-git/{workspace_id}-1-known-hosts"
        ),
    })
    key_store, secrets = _key_store()
    for suffix in ('interactive', 'snapshot', 'known-hosts'):
        secrets[('workspace-git', f"{workspace_id}-1-{suffix}")] = {'metadata': {}, 'revoked': False}

    def revoke_deploy_key(payload):
        return {
            "grant_id": str(uuid4()), "code_repository_id": repository_id,
            "consumer_resource_id": workspace_id, "purpose": payload["purpose"],
            "access": payload["access"], "fingerprint": "SHA256:public",
            "ssh_known_hosts": "git.example.test ssh-ed25519 AAAAHOST\n", "state": "revoked",
        }

    service = WorkspaceProvisioningService(
        WorkspaceProvisioningRepository(host.context().data),
        create_remote_repository=lambda _payload: pytest.fail("cleanup must not create repository"),
        get_remote_repository=lambda _payload: pytest.fail("cleanup must not read remote repository"),
        resolve_editor_repository=lambda *_args: pytest.fail("cleanup must not resolve editor repository"),
        register_code_repository=lambda _payload: pytest.fail("cleanup must not register repository"),
        ensure_deploy_key=lambda _payload: pytest.fail("cleanup must not ensure deploy keys"),
        revoke_deploy_key=revoke_deploy_key,
        enqueue_membership=lambda *_args: None,
        require_code_access=lambda _project, _user: 1,
        key_store=key_store,
        get_deploy_key_policy=lambda _payload: pytest.fail("cleanup must not read key policy"),
        get_deploy_key_status=lambda _payload: pytest.fail("cleanup must not read key status"),
        begin_operation=lambda **_kwargs: None,
        complete_create=lambda **_kwargs: pytest.fail("cleanup must not finalize create"),
    )

    result = service.process({
        "operation_id": operation_id, "workspace_id": workspace_id,
        "kind": "create", "workspace_version": 3,
    })

    assert result["deploy_key_cleanup"] is True
    assert result["operation"]["state"] == "failed"
    assert all(row['revoked'] for row in secrets.values())
    # 清理只回收材料并把状态复位 pending，绝不重新签发
    binding_after = host.gateway.declared_v3_models["WorkspaceGitBinding"].rows[0]
    assert binding_after["deploy_key_state"] == "pending"
    assert binding_after["interactive_private_key_secret_ref"] == ""


def test_v3_provisioning_rejects_provider_internal_fields_before_registration() -> None:
    from backend.exceptions import WorkspaceProtocolError
    from backend.repositories import WorkspaceProvisioningRepository
    from backend.services.provisioning import WorkspaceProvisioningService
    from backend.services.deploy_key_material import WorkspaceDeployKeyPair

    host = _host()
    workspace_id, operation_id, project_id, repository_id, binding_id = (
        str(uuid4()) for _ in range(5)
    )
    host.gateway.declared_v3_models["Workspace"].rows.append({
        "id": workspace_id, "project_id": project_id, "owner_user_id": 7,
        "name": "workspace", "version": 1,
    })
    host.gateway.declared_v3_models["WorkspaceOperation"].rows.append({
        "id": operation_id, "version": 1, "workspace_id": workspace_id, "kind": "create",
        "state": "pending", "request_json": {"repository_name": "repo"},
        "expected_workspace_version": 1,
    })
    host.gateway.declared_v3_models["WorkspaceGitBinding"].rows.append({
        "id": binding_id, "workspace_id": workspace_id,
        "code_repository_id": repository_id, "https_clone_url": "",
        "ssh_clone_url": "", "default_branch": "main", "checkout_ref": "main",
        "initial_commit": "", "last_push_commit": "", "state": "provisioning",
        "repository_version": 1, "deploy_key_state": "pending",
    })
    remote = {
        "owner_plugin_id": "test-scm-provider", "project_id": project_id,
        "code_repository_id": repository_id,
        "organization_name": "team", "repository_name": "repo",
        "default_branch": "main",
        "https_clone_url": "https://git.example.test/team/repo.git",
        "ssh_clone_url": "ssh://git@git.example.test/team/repo.git",
        "state": "active", "last_commit": "a" * 40, "webhook_ready": True,
        "database_id": 99,
    }
    registered: list[object] = []
    service = WorkspaceProvisioningService(
        WorkspaceProvisioningRepository(host.context().data),
        create_remote_repository=lambda _payload: remote,
        register_code_repository=registered.append,
        ensure_deploy_key=lambda _payload: pytest.fail("invalid remote must fail first"),
        revoke_deploy_key=lambda _payload: pytest.fail("invalid remote must fail first"),
        key_store=_key_store()[0],
        get_deploy_key_policy=lambda _payload: pytest.fail('invalid remote must fail first'),
        get_deploy_key_status=lambda _payload: pytest.fail('invalid remote must fail first'),
        begin_operation=lambda **_kwargs: None,
        complete_create=lambda **_kwargs: pytest.fail("invalid response must not complete"),
        enqueue_membership=lambda *_args: pytest.fail("invalid response must not enqueue members"),
        require_code_access=lambda _project, _user: 1,
    )

    with pytest.raises(WorkspaceProtocolError, match="fields"):
        service.process({
            "operation_id": operation_id, "workspace_id": workspace_id,
            "kind": "create", "workspace_version": 1,
        })

    assert registered == []
    binding = host.gateway.declared_v3_models["WorkspaceGitBinding"].rows[0]
    assert binding["state"] == "provisioning"
    assert binding["repository_version"] == 1
