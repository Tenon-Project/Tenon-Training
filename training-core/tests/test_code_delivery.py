"""训练代码快照交付服务测试。"""
from __future__ import annotations

import hashlib
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from src.plugin_sdk import SecretDelegationAcceptance

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _declared_plugin(monkeypatch):
    """绑定已声明的 worker 插件。"""
    return F.bind_declared_worker_plugin(monkeypatch)


class _StoragePlugin:
    """提供代码包测试所需的受控对象存储桩。"""

    def __init__(self) -> None:
        """初始化对象表、任务记录与委托接收记录。"""
        self.enqueued: list[tuple[str, str, dict[str, object], str]] = []
        self.objects: dict[str, dict[str, object]] = {}
        self.deleted_objects: list[str] = []
        self.accepted_delegations: list[str] = []
        self.delegation_namespace = 'project-private'
        self.delegation_key = f'workspace-snapshot-{uuid.uuid4()}'

    def host_storage_presigned_put(
        self,
        key: str,
        *,
        expires_seconds: int,
        content_type: str,
        max_size_bytes: int,
        absolute: bool = False,
    ) -> dict[str, object]:
        """返回固定的直传地址。"""
        return {
            'url': f'https://s3.test/{key}?upload=1',
            'expires_at': 1_800_000_000,
            'content_type': content_type,
            'max_size_bytes': max_size_bytes,
        }

    def host_storage_head(self, key: str) -> dict[str, object] | None:
        """返回测试设置的对象元数据。"""
        return self.objects.get(key)

    def host_storage_sha256(self, key: str) -> str:
        """返回测试对象的已知 SHA-256。"""
        row = self.objects.get(key) or {}
        return str(row.get('sha256') or '')

    def host_storage_presigned_get(self, key: str, *, expires_seconds: int, absolute: bool = False) -> str:
        """返回固定的下载地址。"""
        return f'https://s3.test/{key}?download=1&expires={expires_seconds}'

    def host_storage_delete(self, key: str) -> bool:
        """记录过期或校验失败对象的清理。"""
        self.deleted_objects.append(key)
        self.objects.pop(key, None)
        return True

    def host_enqueue_task(
        self,
        queue: str,
        task_type: str,
        payload: dict[str, object],
        idempotency_key: str | None = None,
    ) -> str:
        """记录异步快照任务。"""
        self.enqueued.append((queue, task_type, dict(payload), str(idempotency_key or '')))
        return 'task-code-snapshot'

    def host_accept_secret_delegation(self, token: str, **expectations) -> SecretDelegationAcceptance:
        """校验委托期望并返回受控的委托接受结果。"""
        self.accepted_delegations.append(token)
        assert expectations == {
            'expected_target_namespace': self.delegation_namespace,
            'expected_target_key': self.delegation_key,
            'expected_purpose': 'git-source-archive',
        }
        return SecretDelegationAcceptance(
            plugin_id='training-core',
            namespace=self.delegation_namespace,
            key=self.delegation_key,
            secret_ref=(
                'plugin-secret://training-core/'
                f'{self.delegation_namespace}/{self.delegation_key}'
            ),
            key_version=1,
            masked_value='***ENCRYPTED***',
            metadata={'secret_delegation_purpose': 'git-source-archive', 'secret_delegation_issuer': 'training-workspace', 'secret_delegation_retain_source': True},
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            revoked=False,
            claim_token='delegation-unit-claim', claim_id=str(uuid.uuid4()), claim_generation=1,
        )


def _bind_data(plugin: _StoragePlugin) -> None:
    """绑定声明式数据上下文。"""
    F.bind_declared_data_context(plugin)


def _service():
    """惰性导入代码交付服务。"""
    from backend.services import code_delivery

    return code_delivery


@pytest.mark.django_db(transaction=True)
def test_existing_repository_can_queue_git_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """已有仓库可以排队生成不可变 Git 快照。"""
    project = F.make_project(owner_user_id=8101, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    plugin.delegation_namespace = f'project-{project.id}'
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)

    repository = F.get_model('CodeRepository').objects.create(
        project_id=project.id, created_by_id=8101,
        url='https://github.com/example/training-demo.git',
        default_branch='main',
    )
    snapshot = _service().create_git_snapshot(
        F.actor(8101),
        repository_id=str(repository.id),
        ref='main',
    )

    assert snapshot['status'] == 'pending'
    assert snapshot['repository_id'] == str(repository.id)
    assert plugin.enqueued == [
        ('default', 'training_core.code_snapshot.materialize', {'snapshot_id': snapshot['id']}, f'code-snapshot:{snapshot["id"]}')
    ]


@pytest.mark.django_db(transaction=True)
def test_failed_snapshot_does_not_block_retry_for_same_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    """首次自动准备失败后，同一 ref 的重试必须能重建镜像。

    失败行占用确定性幂等键；若重试沿用同键，创建恒抛 PluginConflictError，
    项目会永久停在「项目代码暂不可用」——仓库空仓时自动准备失败是真实路径。
    """
    project = F.make_project(owner_user_id=8102, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    plugin.delegation_namespace = f'project-{project.id}'
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)

    repository = F.get_model('CodeRepository').objects.create(
        project_id=project.id, created_by_id=8102,
        url='https://github.com/example/retry-demo.git',
        default_branch='main',
    )
    repo = _service()._repository()
    record = repo.repository(str(repository.id))
    for ref in ('a' * 40, 'main'):
        failed, created = repo.create_git_snapshot(
            record, ref=ref, created_by_id=8102, deduplicate=True,
        )
        assert created
        repo.mark_snapshot_enqueue_failed(failed.id, error='target plugin call failed')
        if ref != 'main':
            retry, created = repo.create_git_snapshot(
                record, ref=ref, commit_sha=ref, created_by_id=8102, deduplicate=True,
            )
            assert created and retry.id != failed.id and retry.status == 'pending'
            reused, created = repo.create_git_snapshot(
                record, ref=ref, commit_sha=ref, created_by_id=8102, deduplicate=True,
            )
            assert not created and reused.id == retry.id

    snapshot = _service().create_git_snapshot(
        F.actor(8102),
        repository_id=str(repository.id),
        ref='main',
        recover_pending=True,
    )

    assert snapshot['status'] == 'pending'
    assert plugin.enqueued == [
        ('default', 'training_core.code_snapshot.materialize', {'snapshot_id': snapshot['id']}, f'code-snapshot:{snapshot["id"]}')
    ]


@pytest.mark.django_db(transaction=True)
def test_nonmember_superuser_cannot_publish_code_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """非项目成员的系统管理员在发布阶段即被拒绝。

    材料化阶段按创建人的项目成员角色复核（非成员超管必然失败），若 API 先
    接受请求，用户只会看到一个永远失败的版本。这里验证同一口径提前生效，
    且不排队 Worker、不产生快照行。
    """
    from backend.exceptions import Forbidden

    project = F.make_project(owner_user_id=8201, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)

    repository = F.get_model('CodeRepository').objects.create(
        project_id=project.id, created_by_id=8201,
        url='https://github.com/example/training-demo.git',
        default_branch='main',
    )
    with pytest.raises(Forbidden, match='写权限'):
        _service().create_git_snapshot(
            F.actor(8299, is_superuser=True),
            repository_id=str(repository.id),
            ref='main',
        )

    assert plugin.enqueued == []
    assert F.get_model('CodeSnapshot').objects.filter(repository_id=repository.id).count() == 0


@pytest.mark.django_db(transaction=True)
def test_superuser_project_owner_can_publish_code_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """作为项目 Owner 的系统管理员（写成员）可以正常发布代码镜像。"""
    project = F.make_project(owner_user_id=8202, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)

    repository = F.get_model('CodeRepository').objects.create(
        project_id=project.id, created_by_id=8202,
        url='https://github.com/example/training-demo.git',
        default_branch='main',
    )
    snapshot = _service().create_git_snapshot(
        F.actor(8202, is_superuser=True),
        repository_id=str(repository.id),
        ref='main',
    )

    assert snapshot['status'] == 'pending'
    assert len(plugin.enqueued) == 1


@pytest.mark.django_db
def test_repository_rejects_credential_in_url() -> None:
    """仓库 URL 不得内嵌账号或令牌。"""
    project = F.make_project(owner_user_id=8102, pool_total='100')

    from backend.exceptions import ValidationError

    with pytest.raises(ValidationError):
        _service().register_managed_repository(
            F.actor(8102),
            project_id=str(project.id),
            repository_id=str(uuid.uuid4()),
            url='https://token@github.com/example/training-demo.git',
            default_branch='main',
        )


@pytest.mark.parametrize(
    "url",
    (
        "ssh://root@git.panel.example.com/example/training-demo.git",
        "ssh://git:secret@git.panel.example.com/example/training-demo.git",
    ),
)
def test_git_url_rejects_non_deploy_key_ssh_userinfo(url: str) -> None:
    """非部署密钥用户的 SSH userinfo 必须拒绝。"""
    with pytest.raises(_service().ValidationError):
        _service()._validate_git_url(url)


@pytest.mark.parametrize(
    ('url', 'accepted'),
    (
        ('http://localhost:18080/example/training-demo.git', True),
        ('http://127.0.0.1:18080/example/training-demo.git', True),
        ('http://[::1]:18080/example/training-demo.git', True),
        ('http://workspace-0123456789ab.localhost:18080/example/training-demo.git', True),
        ('http://git.panel.example.com/example/training-demo.git', False),
        ('http://192.0.2.10/example/training-demo.git', False),
        ('http://workspace-0123456789ab.localhost.evil.test/example/training-demo.git', False),
        ('https://localhost/example/training-demo.git', False),
        ('https://workspace-0123456789ab.localhost/example/training-demo.git', False),
    ),
)
def test_git_url_allows_http_only_for_loopback_hosts(url: str, accepted: bool) -> None:
    """明文 Git 仅用于受控的本机 Docker 验收环境。"""
    if accepted:
        assert _service()._validate_git_url(url) == url
    else:
        with pytest.raises(_service().ValidationError):
            _service()._validate_git_url(url)


@pytest.mark.django_db(transaction=True)
def test_register_managed_repository_is_idempotent_with_caller_selected_id() -> None:
    """调用方自选仓库 ID 的登记必须幂等且外部标识与内部主键分离。"""
    project = F.make_project(owner_user_id=81021, pool_total='100')
    repository_id = str(uuid.uuid4())
    actor = F.actor(81021)

    created = _service().register_managed_repository(
        actor,
        project_id=str(project.id),
        repository_id=repository_id,
        url='https://git.panel.example.com/sm-p-project/ws-demo.git',
        default_branch='main',
    )
    replay = _service().register_managed_repository(
        actor,
        project_id=str(project.id),
        repository_id=repository_id,
        url='https://git.panel.example.com/sm-p-project/ws-demo.git',
        default_branch='main',
    )

    assert created == replay
    assert created['id'] == repository_id
    assert created['credential_ref'] == ''
    CodeRepository = F.get_model('CodeRepository')
    row = CodeRepository.objects.get()
    assert str(row.external_id) == repository_id
    assert str(row.id) != repository_id


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('mode', ['superuser_owner', 'owner_claim', 'superuser_nonmember', 'viewer', 'actor_mismatch'])
def test_workspace_managed_registration_has_no_claimed_admin_or_read_only_bypass(monkeypatch, mode, _declared_plugin):
    """工作区托管仓库登记无超管/只读角色旁路，越权身份全部拒绝。"""
    from backend.exceptions import IDORError
    from src.plugin_sdk.system.users import CurrentUserProfile

    project = F.make_project(owner_user_id=82101, pool_total='100')
    claimed_user = {'superuser_owner': 82101, 'owner_claim': 82101,
                    'superuser_nonmember': 82103, 'viewer': 82102, 'actor_mismatch': 82101}[mode]
    if mode == 'viewer':
        F.get_model('ProjectMember').objects.create(project_id=project.id, user_id=82102, role='viewer')
    profile = CurrentUserProfile(user_id=claimed_user, username='current-user', real_name='', email='', avatar='',
        role_id=None, is_superuser=mode in {'superuser_owner', 'superuser_nonmember'})
    monkeypatch.setattr(_declared_plugin.ctx.users, 'get_current_profile', lambda *, identity_only=False: profile)
    repository_id = str(uuid.uuid4())
    with F.sdk_call_context(caller_plugin_id='training-workspace', actor_user_id=82103 if mode == 'actor_mismatch' else claimed_user,
                           project_ids=(str(project.id),)):
        if mode in {'superuser_owner', 'owner_claim'}:
            result = _service().api_register_managed_repository({'user_id': claimed_user, 'is_superuser': True},
                project_id=str(project.id), repository_id=repository_id, url='https://git.example.test/team/classifier.git')
            assert result['id'] == repository_id and result['project_id'] == str(project.id)
        else:
            with pytest.raises(IDORError):
                _service().api_register_managed_repository({'user_id': claimed_user, 'is_superuser': True},
                    project_id=str(project.id), repository_id=repository_id, url='https://git.example.test/team/classifier.git')
            assert not F.get_model('CodeRepository').objects.exists()


@pytest.mark.django_db(transaction=True)
def test_workspace_managed_registration_rejects_service_actor(monkeypatch, _declared_plugin):
    """机器 service actor 不得走用户面登记通道（保留宿主最终用户语义）。"""
    from backend.dtos import SchedulerServiceActor
    from backend.exceptions import IDORError
    from src.plugin_sdk.system.users import CurrentUserProfile

    project = F.make_project(owner_user_id=82101, pool_total='100')
    monkeypatch.setattr(_declared_plugin.ctx.users, 'get_current_profile',
        lambda *, identity_only=False: CurrentUserProfile(user_id=82101, username='owner', real_name='', email='', avatar='',
                                   role_id=None, is_superuser=False))
    with F.sdk_call_context(caller_plugin_id='training-workspace', actor_user_id=82101,
                           project_ids=(str(project.id),)):
        with pytest.raises(IDORError):
            _service().api_register_managed_repository(
                SchedulerServiceActor(user_id=82101, username='scheduler'),
                project_id=str(project.id), repository_id=str(uuid.uuid4()),
                url='https://git.example.test/team/classifier.git')
        assert not F.get_model('CodeRepository').objects.exists()


@pytest.mark.django_db(transaction=True)
def test_register_managed_repository_migrates_url_for_same_managed_identity() -> None:
    """同一托管身份的重复登记迁移克隆地址且不产生新行。"""
    project = F.make_project(owner_user_id=81026, pool_total='100')
    repository_id = str(uuid.uuid4())
    actor = F.actor(81026)
    created = _service().register_managed_repository(
        actor,
        project_id=str(project.id),
        repository_id=repository_id,
        url='https://git.panel.example.com/sm-p-project/ws-demo.git',
        default_branch='main',
    )

    migrated = _service().register_managed_repository(
        actor,
        project_id=str(project.id),
        repository_id=repository_id,
        url='ssh://git@git.panel.example.com/sm-p-project/ws-demo.git',
        default_branch='main',
    )

    assert migrated["id"] == created["id"] == repository_id
    assert migrated["url"] == 'ssh://git@git.panel.example.com/sm-p-project/ws-demo.git'
    assert migrated["credential_ref"] == ""
    CodeRepository = F.get_model('CodeRepository')
    assert CodeRepository.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_local_repository_without_external_id_keeps_internal_public_id() -> None:
    """无外部标识的本地仓库使用内部主键作为公开 ID。"""
    project = F.make_project(owner_user_id=81025, pool_total='100')
    row = F.get_model('CodeRepository').objects.create(
        project_id=project.id, url='https://git.panel.example.com/local/history.git',
        default_branch='main', created_by_id=81025,
    )

    assert row.external_id is None
    assert _service().list_repositories(
        F.actor(81025), project_id=str(project.id),
    )[0]['id'] == str(row.id)


@pytest.mark.django_db(transaction=True)
def test_register_managed_repository_rejects_idempotency_conflict() -> None:
    """同 ID 换项目重登记被幂等冲突拒绝。"""
    project = F.make_project(owner_user_id=81022, pool_total='100')
    repository_id = str(uuid.uuid4())
    actor = F.actor(81022)
    _service().register_managed_repository(
        actor,
        project_id=str(project.id),
        repository_id=repository_id,
        url='https://git.panel.example.com/sm-p-project/ws-demo.git',
        default_branch='main',
    )

    with pytest.raises(_service().Conflict):
        _service().register_managed_repository(
            actor,
            project_id=str(F.make_project(owner_user_id=81022, pool_total='100').id),
            repository_id=repository_id,
            url='https://git.panel.example.com/sm-p-project/other.git',
            default_branch='main',
        )


@pytest.mark.django_db(transaction=True)
def test_code_snapshot_plugin_apis_create_and_read_only_actor_project(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """快照插件 API 创建幂等且仅允许归属项目成员读取。"""
    project = F.make_project(owner_user_id=81023, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)
    repository = _service().register_managed_repository(
        F.actor(81023),
        project_id=str(project.id),
        repository_id=str(uuid.uuid4()),
        url='https://git.panel.example.com/sm-p-project/ws-api.git',
        default_branch='main',
    )

    created = _service().api_create_git_snapshot(
        F.actor(81023),
        repository_id=repository['id'],
        ref='a' * 40,
    )
    replay = _service().api_create_git_snapshot(
        F.actor(81023),
        repository_id=repository['id'],
        ref='a' * 40,
    )
    fetched = _service().api_get_code_snapshot(
        F.actor(81023),
        snapshot_id=created['id'],
    )

    assert replay == created
    assert fetched == created
    assert created['ref'] == 'a' * 40
    with pytest.raises(_service().IDORError):
        _service().api_get_code_snapshot(
            F.actor(81999),
            snapshot_id=created['id'],
        )


@pytest.mark.django_db(transaction=True)
def test_managed_snapshot_accepts_target_bound_secret_delegation_before_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """托管快照在排队前接受目标绑定的凭据委托并落库引用。"""
    project = F.make_project(owner_user_id=81025, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    plugin.delegation_namespace = f'project-{project.id}'
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)
    repository = _service().register_managed_repository(
        F.actor(81025),
        project_id=str(project.id),
        repository_id=str(uuid.uuid4()),
        url='https://git.panel.example.com/sm-p-project/private.git',
        default_branch='main',
    )

    created = _service().api_create_git_snapshot(
        F.actor(81025),
        repository_id=repository['id'],
        ref='c' * 40,
        credential_delegation='opaque-one-time-delegation',
        credential_delegation_key=plugin.delegation_key,
    )

    assert plugin.accepted_delegations == ['opaque-one-time-delegation']
    Snapshot = F.get_model('CodeSnapshot')
    snapshot = Snapshot.objects.get(id=created['id'])
    assert snapshot.credential_ref == (
        f'plugin-secret://training-core/project-{project.id}/'
        f'{plugin.delegation_key}'
    )
    Secret = F.get_model('TrainingProjectSecret')
    secret = Secret.objects.get(host_secret_ref=snapshot.credential_ref)
    assert secret.name == plugin.delegation_key
    assert secret.metadata_json['purpose'] == 'git-source-archive'
    assert secret.host_claim_token == 'delegation-unit-claim'
    assert secret.host_claim_id is not None and secret.host_claim_generation == 1
    assert 'claim_token' not in created and 'host_claim_id' not in created
    assert plugin.enqueued == [(
        'default',
        'training_core.code_snapshot.materialize',
        {'snapshot_id': created['id']},
        f'code-snapshot:{created["id"]}',
    )]


@pytest.mark.django_db(transaction=True)
def test_job_submit_plugin_api_maps_workspace_snapshot_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """作业提交插件 API 映射工作区快照来源与项目归属。"""
    from backend.services import job_query
    from src.plugin_sdk.system.users import UserAccountStatusResponse, UserPermissionCheckResponse

    captured = []
    monkeypatch.setattr(
        job_query.SubmissionService,
        'submit',
        lambda actor, spec: (
            captured.append((actor, spec))
            or SimpleNamespace(
                job_id=str(uuid.uuid4()),
                state='queued',
                reserved_gpu_hours=0,
                estimated_gpu_hours=0,
            )
        ),
    )
    snapshot_id = str(uuid.uuid4())
    workspace_id = str(uuid.uuid4())
    project_id = str(F.make_project(owner_user_id=81024, pool_total='100').id)
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    F.make_host_actor_user(81024)
    get_profile = plugin.ctx.users.get_current_profile
    plugin.ctx.users = SimpleNamespace(
        get_account_status=lambda **_kwargs: UserAccountStatusResponse(user_id=81024, is_active=True),
        check_permission=lambda **_kwargs: UserPermissionCheckResponse(allowed=True),
        get_current_profile=get_profile,
    )

    with F.sdk_call_context(
        caller_plugin_id='training-workspace',
        callable_name='training.job.submit',
        actor_user_id=81024,
        project_ids=(project_id,),
        delegation_id='unit-workspace-delegation',
    ):
        job_query.api_job_submit(
            {'user_id': 81024},
            project_id=project_id,
            workspace_id=workspace_id,
            experiment_id=str(uuid.uuid4()),
            config={
                'entrypoint': 'python',
                'code_snapshot_id': snapshot_id,
            },
        )

    assert captured[0][1].code_snapshot_id == snapshot_id
    assert captured[0][1].source_workspace_id == workspace_id


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('caller_plugin_id', ('training-runner-venv', 'training-workspace', 'training-scheduler'))
def test_snapshot_resolution_rejects_unapproved_callers(caller_plugin_id: str) -> None:
    """快照下载地址只对声明该 API 的 Runner 签发，其他调用方必须被拒绝。"""
    from backend.exceptions import CrossPluginAuthzError

    with F.sdk_call_context(caller_plugin_id=caller_plugin_id):
        with pytest.raises(CrossPluginAuthzError):
            _service().resolve_snapshot_for_runner(str(uuid.uuid4()))


@pytest.mark.django_db(transaction=True)
def test_snapshot_resolution_requires_a_trusted_caller_context() -> None:
    """没有可信调用上下文时不得自行构造 service 身份绕过项目校验。"""
    from backend.exceptions import CrossPluginAuthzError

    with pytest.raises(CrossPluginAuthzError):
        _service().resolve_snapshot_for_runner(str(uuid.uuid4()))


@pytest.mark.django_db(transaction=True)
def test_upload_package_requires_complete_before_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """上传包必须完成对象校验后才能变为可提交代码快照。"""
    project = F.make_project(owner_user_id=8103, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)
    digest = hashlib.sha256(b'archive').hexdigest()

    prepared = _service().prepare_upload_package(
        F.actor(8103),
        project_id=str(project.id),
        source_filename='training-code.tar.gz',
        size_bytes=7,
        content_hash=digest,
    )
    assert prepared['status'] == 'pending_upload'
    assert prepared['presigned_put_url'].startswith('https://s3.test/')

    completed = _service().complete_upload_package(F.actor(8103), upload_id=prepared['id'])

    assert completed['status'] == 'verifying'
    assert completed['snapshot']['status'] == 'pending'
    assert completed['snapshot']['upload_package_id'] == prepared['id']
    assert plugin.enqueued == [
        (
            'default',
            'training_core.code_snapshot.materialize',
            {'snapshot_id': completed['snapshot']['id']},
            f'code-snapshot:{completed["snapshot"]["id"]}',
        ),
    ]
    with F.sdk_call_context(caller_plugin_id='training-runner-docker'):
        with pytest.raises(_service().NotFound):
            _service().resolve_snapshot_for_runner(completed['snapshot']['id'])

    plugin.objects[prepared['object_key']] = {'size_bytes': 7, 'sha256': digest}
    _bind_data(plugin)
    from backend.services import code_snapshot_worker
    monkeypatch.setattr(code_snapshot_worker, '_get_plugin', lambda: plugin)
    result = code_snapshot_worker.materialize_code_snapshot({
        'snapshot_id': completed['snapshot']['id'],
    })

    assert result['status'] == 'ready'
    with F.sdk_call_context(caller_plugin_id='training-runner-docker'):
        resolved = _service().resolve_snapshot_for_runner(completed['snapshot']['id'])
    assert resolved['content_hash'] == digest
    assert resolved['presigned_url'].startswith('https://s3.test/')
    listed = _service().list_snapshots(F.actor(8103), project_id=str(project.id))
    assert listed[0]['upload_package_id'] == prepared['id']
    assert _service().api_get_code_snapshot(
        F.actor(8103), snapshot_id=completed['snapshot']['id'],
    )['upload_package_id'] == prepared['id']


@pytest.mark.django_db(transaction=True)
def test_failed_enqueue_is_reported_and_cannot_return_a_stale_pending_upload(monkeypatch: pytest.MonkeyPatch) -> None:
    """入队失败可见为 failed 且脱敏，重放不重复建快照行。"""
    project = F.make_project(owner_user_id=81101)
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)
    prepared = _service().prepare_upload_package(
        F.actor(81101), project_id=str(project.id), source_filename='source.zip', size_bytes=7,
    )
    attempts = []

    def unavailable(*args, **kwargs):
        """注入入队失败并断言不在事务内。"""
        from django.db import connection
        assert not connection.in_atomic_block
        attempts.append(args)
        raise RuntimeError('unavailable https://storage.example/private?signature=secret')

    monkeypatch.setattr(plugin, 'host_enqueue_task', unavailable)
    with pytest.raises(_service().UpstreamUnavailable) as error:
        _service().complete_upload_package(F.actor(81101), upload_id=prepared['id'])
    assert error.value.http_status == 503
    assert error.value.code == 'training.code_snapshot_enqueue_failed'
    assert 'signature' not in str(error.value)
    package = F.get_model('CodeUploadPackage').objects.get(upload_id=prepared['id'])
    snapshot = F.get_model('CodeSnapshot').objects.get(upload_package_id=package.id)
    assert package.status == snapshot.status == 'failed'
    assert 'signature' not in snapshot.error_message
    with pytest.raises(_service().Conflict):
        _service().complete_upload_package(F.actor(81101), upload_id=prepared['id'])
    assert len(attempts) == 1
    assert F.get_model('CodeSnapshot').objects.filter(upload_package_id=package.id).count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('result', ['ready', 'failed', 'ready_ack_lost'])
def test_completion_reads_worker_result_committed_before_enqueue_returns(monkeypatch: pytest.MonkeyPatch, result: str) -> None:
    """完成接口读取入队前已提交的 Worker 结果并处理确认丢失。"""
    project = F.make_project(owner_user_id=81102)
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)
    prepared = _service().prepare_upload_package(
        F.actor(81102), project_id=str(project.id), source_filename='source.zip', size_bytes=7,
    )
    digest = hashlib.sha256(b'archive').hexdigest()
    succeeds = result != 'failed'
    plugin.objects[prepared['object_key']] = {'size_bytes': 7 if succeeds else 8, 'sha256': digest}
    from backend.services import code_snapshot_worker
    monkeypatch.setattr(code_snapshot_worker, '_get_plugin', lambda: plugin)

    def consume(*args, **kwargs):
        """同步消费队列并按参数模拟 Worker 结果与确认丢失。"""
        from django.db import connection
        assert not connection.in_atomic_block
        completed = code_snapshot_worker.materialize_code_snapshot(args[2])
        assert completed['status'] == ('ready' if succeeds else 'failed')
        if result == 'ready_ack_lost':
            raise TimeoutError('queue acknowledgement lost after the worker committed')
        return 'consumed'

    monkeypatch.setattr(plugin, 'host_enqueue_task', consume)
    if succeeds:
        completed = _service().complete_upload_package(F.actor(81102), upload_id=prepared['id'])
        assert completed['status'] == completed['snapshot']['status'] == 'ready'
        assert completed['content_hash'] == completed['snapshot']['content_hash'] == digest
        again = _service().complete_upload_package(F.actor(81102), upload_id=prepared['id'])
        assert again == completed
    else:
        with pytest.raises(_service().Conflict) as error:
            _service().complete_upload_package(F.actor(81102), upload_id=prepared['id'])
        assert error.value.code == 'training.code_snapshot_failed'
        assert plugin.deleted_objects == [prepared['object_key']]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('keeps_changing', [False, True])
def test_completion_version_recheck_handles_a_worker_commit_between_reads(monkeypatch: pytest.MonkeyPatch, keeps_changing: bool) -> None:
    """完成接口对版本复检处理读取间隙的 Worker 提交。"""
    from src.plugin_sdk.data import RepositoryClient

    project = F.make_project(owner_user_id=81103)
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)
    prepared = _service().prepare_upload_package(
        F.actor(81103), project_id=str(project.id), source_filename='source.zip', size_bytes=7,
    )
    initial = _service().complete_upload_package(F.actor(81103), upload_id=prepared['id'])
    snapshot_id = initial['snapshot']['id']
    package = F.get_model('CodeUploadPackage').objects.get(upload_id=prepared['id'])
    original_get = RepositoryClient.get
    reads = []
    digest = hashlib.sha256(b'archive').hexdigest()

    def interleaved(client, *, key, **kwargs):
        """在读取间隙注入版本或状态变更模拟竞态。"""
        if str(key.id) == snapshot_id:
            reads.append(key.id)
            if keeps_changing or len(reads) == 1:
                current = F.get_model('CodeUploadPackage').objects.get(id=package.id)
                changes = {'version': current.version + 1}
                if not keeps_changing:
                    changes.update(status='ready', content_hash=digest)
                    snapshot = F.get_model('CodeSnapshot').objects.get(id=snapshot_id)
                    F.get_model('CodeSnapshot').objects.filter(id=snapshot_id).update(
                        status='ready', content_hash=digest, version=snapshot.version + 1,
                    )
                F.get_model('CodeUploadPackage').objects.filter(id=package.id).update(**changes)
        return original_get(client, key=key, **kwargs)

    with monkeypatch.context() as isolated:
        isolated.setattr(RepositoryClient, 'get', interleaved)
        if keeps_changing:
            with pytest.raises(_service().Conflict) as error:
                _service().complete_upload_package(F.actor(81103), upload_id=prepared['id'])
            assert error.value.code == 'training.code_snapshot_state_updating'
            assert len(reads) == 3
        else:
            completed = _service().complete_upload_package(F.actor(81103), upload_id=prepared['id'])
            assert completed['status'] == completed['snapshot']['status'] == 'ready'
            assert completed['content_hash'] == completed['snapshot']['content_hash'] == digest
            assert len(reads) == 2
    recovered = _service().complete_upload_package(F.actor(81103), upload_id=prepared['id'])
    assert recovered['status'] == ('verifying' if keeps_changing else 'ready')
    assert len(plugin.enqueued) == 1


@pytest.mark.django_db(transaction=True)
def test_ready_upload_rejects_non_ready_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """快照非 ready 时完成接口拒绝且不改状态。"""
    project = F.make_project(owner_user_id=81038, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)
    prepared = _service().prepare_upload_package(
        F.actor(81038), project_id=str(project.id), source_filename='source.zip',
        size_bytes=7, content_hash=hashlib.sha256(b'archive').hexdigest(),
    )
    completed = _service().complete_upload_package(F.actor(81038), upload_id=prepared['id'])
    F.get_model('CodeUploadPackage').objects.filter(upload_id=prepared['id']).update(status='ready')

    with pytest.raises(_service().Conflict, match='状态异常'):
        _service().complete_upload_package(F.actor(81038), upload_id=prepared['id'])

    assert F.get_model('CodeSnapshot').objects.get(
        id=completed['snapshot']['id'],
    ).status == 'pending'


@pytest.mark.django_db(transaction=True)
def test_list_snapshots_maps_managed_repository_ids_in_one_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """快照列表把托管仓库公开 ID 映射收敛为一次批量查询。"""
    project = F.make_project(owner_user_id=81039, pool_total='100')
    F.make_host_actor_user(81039)
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)
    public_repository_id = str(uuid.uuid4())
    with F.sdk_call_context(
        caller_plugin_id='training-workspace',
        callable_name='training.code_repository.register_managed',
        actor_user_id=81039,
        project_ids=(str(project.id),),
    ):
        repository = _service().api_register_managed_repository(
            {'user_id': 81039}, project_id=str(project.id), repository_id=public_repository_id,
            url='https://git.example/repeated.git', default_branch='main',
        )
    first = _service().create_git_snapshot(
        F.actor(81039), repository_id=repository['id'], ref='main',
    )
    second = _service().create_git_snapshot(
        F.actor(81039), repository_id=repository['id'], ref='main',
    )
    from backend.repositories.code_delivery import CodeDeliveryRepository

    batch_calls: list[tuple[str, ...]] = []
    original_public_ids = CodeDeliveryRepository.repository_public_ids

    def capture_public_ids(self, repository_ids: tuple[str, ...]) -> dict[str, str]:
        """记录批量调用参数并透传原实现。"""
        batch_calls.append(repository_ids)
        return original_public_ids(self, repository_ids)

    monkeypatch.setattr(CodeDeliveryRepository, 'repository_public_ids', capture_public_ids)

    rows = _service().list_snapshots(F.actor(81039), project_id=str(project.id))

    selected = {row['id']: row for row in rows if row['id'] in {first['id'], second['id']}}
    assert set(selected) == {first['id'], second['id']}
    assert {row['repository_id'] for row in selected.values()} == {public_repository_id}
    assert len(batch_calls) == 1
    assert len(batch_calls[0]) == 1


@pytest.mark.django_db(transaction=True)
def test_snapshot_upload_public_ids_are_batched_and_project_scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    """快照上传包公开 ID 批量映射且跨项目记录被过滤。"""
    project = F.make_project(owner_user_id=81040)
    foreign_project = F.make_project(owner_user_id=81041)
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)
    uploads = [
        _service().prepare_upload_package(
            F.actor(81040), project_id=str(project.id), source_filename=f'source-{i}.zip', size_bytes=7,
        ) for i in range(2)
    ]
    snapshots = [
        _service().complete_upload_package(F.actor(81040), upload_id=upload['id'])['snapshot']
        for upload in uploads
    ]
    foreign = _service().prepare_upload_package(
        F.actor(81041), project_id=str(foreign_project.id), source_filename='foreign.zip', size_bytes=7,
    )
    foreign_package = F.get_model('CodeUploadPackage').objects.get(upload_id=foreign['id'])
    F.get_model('CodeSnapshot').objects.filter(id=snapshots[1]['id']).update(upload_package_id=foreign_package.id)
    from backend.repositories.code_delivery import CodeDeliveryRepository

    calls: list[tuple[str, tuple[str, ...]]] = []
    original = CodeDeliveryRepository.upload_public_ids

    def capture(self, project_id: str, upload_ids: tuple[str, ...]) -> dict[str, str]:
        """记录批量调用参数并透传原实现。"""
        calls.append((project_id, upload_ids))
        return original(self, project_id, upload_ids)

    monkeypatch.setattr(CodeDeliveryRepository, 'upload_public_ids', capture)
    rows = {row['id']: row for row in _service().list_snapshots(F.actor(81040), project_id=str(project.id))}
    assert rows[snapshots[0]['id']]['upload_package_id'] == uploads[0]['id']
    assert rows[snapshots[1]['id']]['upload_package_id'] is None
    assert len(calls) == 1 and calls[0][0] == str(project.id) and len(calls[0][1]) == 2
    assert _service().api_get_code_snapshot(
        F.actor(81040), snapshot_id=snapshots[1]['id'],
    )['upload_package_id'] is None


@pytest.mark.django_db(transaction=True)
def test_upload_public_ids_respect_host_filter_batch_limit(monkeypatch):
    """上传包公开 ID 映射遵守宿主过滤器批量上限并分批。"""
    from backend.repositories import code_delivery

    calls = []
    identifiers = tuple(str(uuid.uuid4()) for _ in range(201))

    def read(repository, *, filters, fields):
        """桩：断言项目过滤与批量上限并返回映射。"""
        assert filters[0].field == 'project_id' and filters[0].value == 'project-a'
        ids = filters[1].value
        assert 0 < len(ids) <= 200
        calls.append(ids)
        return tuple(SimpleNamespace(key=SimpleNamespace(id=key), fields={'upload_id': 'public-' + key}) for key in ids)

    monkeypatch.setattr(code_delivery, '_all', read)
    repository = code_delivery.CodeDeliveryRepository(SimpleNamespace(repository=lambda name: name))
    result = repository.upload_public_ids('project-a', identifiers + identifiers[:2])
    assert [len(batch) for batch in calls] == [200, 1]
    assert len(result) == 201 and result[identifiers[-1]] == 'public-' + identifiers[-1]
    assert repository.upload_public_ids('project-a', ()) == {}


@pytest.mark.django_db(transaction=True)
def test_repository_public_ids_respect_host_filter_batch_limit(monkeypatch):
    """仓库公开标识映射在201项时分批且保留外部标识。"""
    from backend.repositories import code_delivery

    identifiers = tuple(str(uuid.uuid4()) for _ in range(201))
    batches = []

    def read(repository, *, filters, fields):
        """桩：断言批量上限并按 ID 伪造仓库行。"""
        ids = filters[0].value
        assert 0 < len(ids) <= 200
        batches.append(ids)
        return tuple(SimpleNamespace(key=SimpleNamespace(id=key), version=0, fields={
            'external_id': 'public-' + key, 'project_id': 'project-a', 'url': 'https://example.test/repo.git',
            'web_url': 'https://example.test/repo',
            'credential_ref': '', 'default_branch': 'main', 'webhook_secret_ref': '', 'status': 'active',
            'created_by_id': 1, 'created_at': None, 'updated_at': None,
        }) for key in ids)

    monkeypatch.setattr(code_delivery, '_all', read)
    repository = code_delivery.CodeDeliveryRepository(SimpleNamespace(repository=lambda name: name))
    result = repository.repository_public_ids(identifiers + identifiers[:2])
    assert [len(batch) for batch in batches] == [200, 1]
    assert len(result) == 201 and result[identifiers[-1]] == 'public-' + identifiers[-1]
    assert repository.repository_public_ids(()) == {}


@pytest.mark.django_db(transaction=True)
def test_upload_package_limits_inflight_reservations_per_user_and_project(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """在途上传预约受用户与项目双上限约束。"""
    project = F.make_project(owner_user_id=81032, pool_total='100')
    actor = F.actor(81032)
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)

    for index in range(4):
        _service().prepare_upload_package(
            actor,
            project_id=str(project.id),
            source_filename=f'training-code-{index}.tar.gz',
            size_bytes=1024,
            content_hash=hashlib.sha256(str(index).encode()).hexdigest(),
        )

    with pytest.raises(_service().Conflict, match='上传'):
        _service().prepare_upload_package(
            actor,
            project_id=str(project.id),
            source_filename='training-code-over-limit.tar.gz',
            size_bytes=1024,
            content_hash=hashlib.sha256(b'over-limit').hexdigest(),
        )


@pytest.mark.django_db(transaction=True)
def test_failed_uploads_do_not_consume_inflight_admission_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """失败上传不占用在途准入名额。"""
    project = F.make_project(owner_user_id=81035, pool_total='100')
    actor = F.actor(81035)
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)

    created = _service().prepare_upload_package(
        actor,
        project_id=str(project.id),
        source_filename='failed.tar.gz',
        size_bytes=1024,
        content_hash=hashlib.sha256(b'failed').hexdigest(),
    )
    F.get_model('CodeUploadPackage').objects.filter(id=created['id']).update(
        status='failed'
    )

    result = _service().prepare_upload_package(
        actor,
        project_id=str(project.id),
        source_filename='retry.tar.gz',
        size_bytes=1024,
        content_hash=hashlib.sha256(b'retry').hexdigest(),
    )

    assert result['status'] == 'pending_upload'


@pytest.mark.django_db(transaction=True)
def test_expired_pending_uploads_are_released_during_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """准入时释放过期待上传预约并转入清理状态。"""
    project = F.make_project(owner_user_id=81036, pool_total='100')
    actor = F.actor(81036)
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)
    monkeypatch.setattr(_service(), '_MAX_INFLIGHT_UPLOADS_PER_USER', 1)
    monkeypatch.setattr(_service(), '_MAX_INFLIGHT_UPLOADS_PER_PROJECT', 1)

    expired = _service().prepare_upload_package(
        actor,
        project_id=str(project.id),
        source_filename='expired.tar.gz',
        size_bytes=1024,
        content_hash=hashlib.sha256(b'expired').hexdigest(),
    )
    F.get_model('CodeUploadPackage').objects.filter(upload_id=expired['id']).update(
        created_at=datetime.now() - timedelta(hours=2),
    )
    stored = _service()._repository().upload(expired['id'])
    assert stored is not None
    assert stored.created_at is not None
    assert stored.created_at < datetime.now(timezone.utc) - timedelta(hours=1)

    replacement = _service().prepare_upload_package(
        actor,
        project_id=str(project.id),
        source_filename='replacement.tar.gz',
        size_bytes=1024,
        content_hash=hashlib.sha256(b'replacement').hexdigest(),
    )

    packages = F.get_model('CodeUploadPackage').objects
    assert replacement['status'] == 'pending_upload'
    assert packages.get(upload_id=expired['id']).status == 'cleanup_pending'


@pytest.mark.django_db(transaction=True)
def test_concurrent_upload_admission_allows_only_one_at_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """并发上传准入在限额下仅放行一个预约。"""
    project = F.make_project(owner_user_id=81037, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)
    monkeypatch.setattr(_service(), '_MAX_INFLIGHT_UPLOADS_PER_USER', 1)
    monkeypatch.setattr(_service(), '_MAX_INFLIGHT_UPLOADS_PER_PROJECT', 1)
    barrier = threading.Barrier(2)

    def submit(index: int) -> str:
        """并发提交上传包并归一返回结果。"""
        barrier.wait(timeout=5)
        try:
            result = _service().prepare_upload_package(
                F.actor(81037), project_id=str(project.id),
                source_filename=f'concurrent-{index}.zip', size_bytes=10,
                content_hash=hashlib.sha256(f'payload-{index}'.encode()).hexdigest(),
            )
            return f"created:{result['id']}"
        except _service().Conflict:
            return 'conflict'

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = tuple(executor.map(submit, (1, 2)))

    assert sum(item.startswith('created:') for item in outcomes) == 1
    assert outcomes.count('conflict') == 1
    assert F.get_model('CodeUploadPackage').objects.filter(
        project_id=project.id, status__in=_service()._INFLIGHT_UPLOAD_STATUSES,
    ).count() == 1

@pytest.mark.django_db(transaction=True)
def test_stale_code_upload_cleanup_deletes_object_before_releasing_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """过期上传清理先删对象再释放预约并标记 expired。"""
    project = F.make_project(owner_user_id=81033, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)
    prepared = _service().prepare_upload_package(
        F.actor(81033),
        project_id=str(project.id),
        source_filename='abandoned.tar.gz',
        size_bytes=2048,
        content_hash=hashlib.sha256(b'abandoned').hexdigest(),
    )
    package_model = F.get_model('CodeUploadPackage')
    package_model.objects.filter(upload_id=prepared['id']).update(
        created_at=datetime.now() - timedelta(hours=2),
    )
    plugin.objects[prepared['object_key']] = {
        'size_bytes': 2048,
        'sha256': prepared['content_hash'],
    }

    result = _service().cleanup_stale_code_uploads({'limit': 100})

    assert result == {'claimed': 1, 'deleted': 1, 'failed': 0}
    assert plugin.deleted_objects == [prepared['object_key']]
    assert package_model.objects.get(upload_id=prepared['id']).status == 'expired'


@pytest.mark.django_db(transaction=True)
def test_code_upload_plugin_api_is_project_bound_and_returns_direct_put(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上传包插件 API 绑定项目归属并返回直传地址。"""
    project = F.make_project(owner_user_id=81035, pool_total='100')
    other = F.make_project(owner_user_id=81035, pool_total='100')
    actor = F.actor(81035)
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)
    digest = hashlib.sha256(b'workspace-dirty-archive').hexdigest()

    prepared = _service().api_prepare_upload_package(
        actor,
        project_id=str(project.id),
        source_filename='workspace-code.tar.gz',
        size_bytes=23,
        content_hash=digest,
    )

    assert prepared['project_id'] == str(project.id)
    assert prepared['presigned_put_url'].startswith('https://s3.test/')
    with pytest.raises(_service().IDORError):
        _service().api_complete_upload_package(
            actor,
            project_id=str(other.id),
            upload_id=prepared['id'],
        )
    completed = _service().api_complete_upload_package(
        actor,
        project_id=str(project.id),
        upload_id=prepared['id'],
    )
    assert completed['project_id'] == str(project.id)
    assert completed['snapshot']['source_kind'] == 'upload'


@pytest.mark.django_db(transaction=True)
def test_upload_package_legacy_hash_mismatch_fails_snapshot_and_upload(monkeypatch: pytest.MonkeyPatch) -> None:
    """Worker 对历史声明哈希仍执行防篡改校验。"""
    project = F.make_project(owner_user_id=81031, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)
    expected_hash = hashlib.sha256(b'expected').hexdigest()
    prepared = _service().prepare_upload_package(
        F.actor(81031),
        project_id=str(project.id),
        source_filename='training-code.tar.gz',
        size_bytes=8,
        content_hash=expected_hash,
    )
    completed = _service().complete_upload_package(F.actor(81031), upload_id=prepared['id'])
    plugin.objects[prepared['object_key']] = {
        'size_bytes': 8,
        'sha256': hashlib.sha256(b'tampered').hexdigest(),
    }
    _bind_data(plugin)
    from backend.services import code_snapshot_worker
    monkeypatch.setattr(code_snapshot_worker, '_get_plugin', lambda: plugin)

    result = code_snapshot_worker.materialize_code_snapshot({
        'snapshot_id': completed['snapshot']['id'],
    })

    assert result['status'] == 'failed'
    CodeSnapshot = F.get_model('CodeSnapshot')
    CodeUploadPackage = F.get_model('CodeUploadPackage')
    assert CodeSnapshot.objects.get(id=completed['snapshot']['id']).status == 'failed'
    assert CodeUploadPackage.objects.get(upload_id=prepared['id']).status == 'expired'
    assert plugin.deleted_objects == [prepared['object_key']]


@pytest.mark.django_db(transaction=True)
def test_upload_package_without_client_hash_uses_storage_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    """没有客户端哈希时，Worker 必须以对象存储计算结果固化快照元数据。"""
    project = F.make_project(owner_user_id=81039, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)
    prepared = _service().prepare_upload_package(
        F.actor(81039),
        project_id=str(project.id),
        source_filename='server-hashed-code.tar.gz',
        size_bytes=7,
    )
    assert prepared['content_hash'] == ''
    completed = _service().complete_upload_package(F.actor(81039), upload_id=prepared['id'])
    actual_hash = hashlib.sha256(b'archive').hexdigest()
    plugin.objects[prepared['object_key']] = {'size_bytes': 7, 'sha256': actual_hash}
    _bind_data(plugin)
    from backend.services import code_snapshot_worker
    monkeypatch.setattr(code_snapshot_worker, '_get_plugin', lambda: plugin)

    result = code_snapshot_worker.materialize_code_snapshot({
        'snapshot_id': completed['snapshot']['id'],
    })

    assert result['status'] == 'ready'
    CodeSnapshot = F.get_model('CodeSnapshot')
    CodeUploadPackage = F.get_model('CodeUploadPackage')
    assert CodeSnapshot.objects.get(id=completed['snapshot']['id']).content_hash == actual_hash
    assert CodeUploadPackage.objects.get(upload_id=prepared['id']).content_hash == actual_hash


@pytest.mark.django_db(transaction=True)
def test_snapshot_selection_rejects_cross_project_access(monkeypatch: pytest.MonkeyPatch) -> None:
    """其他项目成员不能把代码快照注入自己的任务。"""
    source = F.make_project(owner_user_id=8104, pool_total='100')
    target = F.make_project(owner_user_id=8105, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)
    digest = hashlib.sha256(b'archive').hexdigest()
    prepared = _service().prepare_upload_package(
        F.actor(8104),
        project_id=str(source.id),
        source_filename='training-code.zip',
        size_bytes=7,
        content_hash=digest,
    )
    plugin.objects[prepared['object_key']] = {'size_bytes': 7}
    snapshot = _service().complete_upload_package(F.actor(8104), upload_id=prepared['id'])['snapshot']

    from backend.exceptions import IDORError

    with pytest.raises(IDORError):
        _service().resolve_snapshot_for_submission(
            F.actor(8105),
            project_id=str(target.id),
            snapshot_id=snapshot['id'],
        )


@pytest.mark.django_db(transaction=True)
def test_submission_persists_selected_code_snapshot() -> None:
    """任务提交必须持久化所选快照并写入不可变可复现性包。"""
    F.make_user_pool(user_id=8106, total=None)
    project = F.make_project(owner_user_id=8106, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=8106)
    env_version = F.make_env_preset_version(project_id=project.id, created_by_id=8106)
    CodeSnapshot = F.get_model('CodeSnapshot')
    snapshot = CodeSnapshot.objects.create(
        id=uuid.uuid4(),
        project_id=project.id,
        repository_id=None,
        upload_package_id=None,
        source_kind='upload',
        commit_sha='',
        content_hash='b' * 64,
        object_key=f'code-snapshots/{project.id}/source.tar.gz',
        size_bytes=1024,
        branch='',
        ref='source.tar.gz',
        archive_format='tar.gz',
        status='ready',
        error_message='',
        created_by_id=8106,
    )
    spec = replace(
        F.make_job_spec(
            project_id=project.id,
            experiment_id=experiment.id,
            env_version_id=env_version.id,
        ),
        code_snapshot_id=str(snapshot.id),
        source_workspace_id=str(uuid.uuid4()),
    )

    from backend.services.submission import SubmissionService
    from backend.services import _common

    result = SubmissionService.submit(F.actor(8106), spec)
    TrainingJob = F.get_model('TrainingJob')
    row = TrainingJob.objects.get(id=result.job_id)

    assert str(row.code_snapshot_id) == str(snapshot.id)
    assert str(row.source_workspace_id) == spec.source_workspace_id
    assert _common.job_to_dto(row).source_workspace_id == spec.source_workspace_id
    event = F.get_model('JobOutboxEvent').objects.get(
        aggregate_id=row.id,
        event_type='training.job.submitted',
    )
    assert event.payload_json['source_workspace_id'] == spec.source_workspace_id
    assert result.repro_bundle['code_snapshot']['snapshot_id'] == str(snapshot.id)
    assert result.repro_bundle['code_snapshot']['content_hash'] == 'b' * 64


@pytest.mark.django_db(transaction=True)
def test_ensure_snapshot_for_commit_reuses_ready_mirror(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一提交已有可用镜像时必须复用，不重复物化。"""
    project = F.make_project(owner_user_id=8301, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)

    repository = F.get_model('CodeRepository').objects.create(
        project_id=project.id, created_by_id=8301,
        url='https://github.com/example/ensure-demo.git', default_branch='main',
    )
    commit_sha = 'c' * 40
    CodeSnapshot = F.get_model('CodeSnapshot')
    existing = CodeSnapshot.objects.create(
        project_id=project.id, repository_id=repository.id, source_kind='git',
        ref=commit_sha, commit_sha=commit_sha, status='ready',
        content_hash='d' * 64, object_key=f'code-snapshots/{project.id}/x/source.tar.gz',
        size_bytes=10, branch='main', branch_name='main', archive_format='tar.gz',
        created_by_id=8301,
    )

    result = _service().ensure_snapshot_for_commit(
        F.actor(8301), repository_id=str(repository.id), commit_sha=commit_sha,
    )

    assert result['reused'] is True
    assert result['id'] == str(existing.id)
    assert plugin.enqueued == []


@pytest.mark.django_db(transaction=True)
def test_ensure_snapshot_for_commit_creates_and_queues(monkeypatch: pytest.MonkeyPatch) -> None:
    """首次提交该 commit 时必须创建镜像并排队物化。"""
    project = F.make_project(owner_user_id=8302, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)

    repository = F.get_model('CodeRepository').objects.create(
        project_id=project.id, created_by_id=8302,
        url='https://github.com/example/ensure-new.git', default_branch='main',
    )
    commit_sha = 'e' * 40

    result = _service().ensure_snapshot_for_commit(
        F.actor(8302), repository_id=str(repository.id),
        commit_sha=commit_sha, branch_name='main',
    )

    assert result['reused'] is False
    assert result['status'] == 'pending'
    assert result['commit_sha'] == commit_sha
    assert len(plugin.enqueued) == 1
    assert plugin.enqueued[0][1] == 'training_core.code_snapshot.materialize'


@pytest.mark.django_db(transaction=True)
def test_ensure_snapshot_for_commit_rejects_branch_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """提交必须是完整 SHA，分支名不得当作提交提交。"""
    from backend.exceptions import ValidationError

    project = F.make_project(owner_user_id=8303, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)

    repository = F.get_model('CodeRepository').objects.create(
        project_id=project.id, created_by_id=8303,
        url='https://github.com/example/ensure-bad.git', default_branch='main',
    )

    with pytest.raises(ValidationError):
        _service().ensure_snapshot_for_commit(
            F.actor(8303), repository_id=str(repository.id), commit_sha='main',
        )


@pytest.mark.django_db(transaction=True)
def test_snapshot_dedup_uses_commit_sha_not_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    """分支移动后再建镜像不得复用旧提交的镜像。

    分支名是可变引用：按分支名去重会让「选最新提交」拿到 force-push 之前的
    旧内容。去重必须以提交 SHA 为准。
    """
    project = F.make_project(owner_user_id=8304, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)

    repository = F.get_model('CodeRepository').objects.create(
        project_id=project.id, created_by_id=8304,
        url='https://github.com/example/dedup-demo.git', default_branch='main',
    )
    first_sha = '1' * 40
    second_sha = '2' * 40

    first = _service().ensure_snapshot_for_commit(
        F.actor(8304), repository_id=str(repository.id),
        commit_sha=first_sha, branch_name='main',
    )
    second = _service().ensure_snapshot_for_commit(
        F.actor(8304), repository_id=str(repository.id),
        commit_sha=second_sha, branch_name='main',
    )

    assert first['id'] != second['id'], '不同提交必须产生不同镜像'
    assert second['commit_sha'] == second_sha


@pytest.mark.django_db(transaction=True)
def test_repository_catalog_never_exposes_scm_web_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    """仓库目录不得下发底层代码托管服务的网页入口。

    平台不向用户暴露该服务：克隆地址由平台配置生成，网页浏览由本插件提供。
    一旦把网页入口下发到前端，任何渲染都会绕过这层封装。
    """
    project = F.make_project(owner_user_id=8401, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)

    F.get_model('CodeRepository').objects.create(
        project_id=project.id, created_by_id=8401,
        url='ssh://git@panel.example.test:443/project-8401/demo.git',
        web_url='https://scm.internal.example.test/project-8401/demo',
        default_branch='main', status='active',
    )

    catalog = _service().repository_catalog(F.actor(8401), project_id=str(project.id))
    repository = catalog['list'][0]

    assert 'web_url' not in repository, '不得下发底层代码托管服务的网页入口'
    assert 'scm.internal.example.test' not in str(catalog), '响应中不得出现底层服务域名'
    assert repository['url'] == 'ssh://git@panel.example.test:443/project-8401/demo.git'


@pytest.mark.django_db(transaction=True)
def test_repository_catalog_marks_ref_browsing_capability(monkeypatch: pytest.MonkeyPatch) -> None:
    """仓库目录必须标明能否浏览分支与提交。

    提交页据此过滤：只有平台托管仓库有 refs，上传包与外部 Git 地址都没有。
    若不下发该标记，前端只能把不可用仓库也列出来，用户选完才看到
    「该仓库不支持在线浏览」。
    """
    project = F.make_project(owner_user_id=8402, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)
    model = F.get_model('CodeRepository')

    model.objects.create(
        project_id=project.id, created_by_id=8402,
        url='ssh://git@panel.example.test:443/project-8402/managed.git',
        external_id='11111111-2222-4333-8444-555555558402', default_branch='main', status='active',
    )
    model.objects.create(
        project_id=project.id, created_by_id=8402,
        url='https://example.test/external.git',
        default_branch='master', status='active',
    )

    catalog = _service().repository_catalog(F.actor(8402), project_id=str(project.id))
    managed = [row for row in catalog['list'] if row['managed']]
    external = [row for row in catalog['list'] if not row['managed']]

    assert managed and managed[0]['can_browse_refs'] is True
    assert external and external[0]['can_browse_refs'] is False


@pytest.mark.django_db(transaction=True)
def test_force_push_keeps_existing_snapshot_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    """源分支 force-push 后，已提交任务绑定的镜像必须仍指向原提交字节。

    任务是按镜像固化的：分支名会移动，但镜像记录的是物化时的提交 SHA。
    这里先为提交 A 建镜像，再让分支指向全新提交 B（模拟 force-push），
    然后确认查询提交 A 仍返回同一个镜像，且镜像的 commit_sha 未被改写。
    """
    project = F.make_project(owner_user_id=8310, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)

    repository = F.get_model('CodeRepository').objects.create(
        project_id=project.id, created_by_id=8310,
        url='https://example.test/force-push-demo.git', default_branch='main',
    )
    original_sha = 'a' * 40
    rewritten_sha = 'b' * 40

    created = _service().ensure_snapshot_for_commit(
        F.actor(8310), repository_id=str(repository.id),
        commit_sha=original_sha, branch_name='main',
    )

    # 分支被 force-push 到新提交：同名分支现在指向另一份内容。
    rewritten = _service().ensure_snapshot_for_commit(
        F.actor(8310), repository_id=str(repository.id),
        commit_sha=rewritten_sha, branch_name='main',
    )
    assert rewritten['id'] != created['id'], '新提交必须产生独立镜像'

    # 回到原提交：必须命中原镜像且内容未变，而不是复用分支当前指向的镜像。
    again = _service().ensure_snapshot_for_commit(
        F.actor(8310), repository_id=str(repository.id),
        commit_sha=original_sha, branch_name='main',
    )
    assert again['id'] == created['id'], '同一提交必须复用同一镜像'
    assert again['reused'] is True, '已存在的镜像必须标记为复用'
    assert again['commit_sha'] == original_sha, '镜像不得被分支移动改写提交'


@pytest.mark.django_db(transaction=True)
def test_snapshot_commit_binding_is_project_scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    """跨项目不得引用他人仓库的提交镜像。"""
    from backend.exceptions import IDORError, NotFound

    owner_project = F.make_project(owner_user_id=8311, pool_total='100')
    other_project = F.make_project(owner_user_id=8312, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)

    repository = F.get_model('CodeRepository').objects.create(
        project_id=owner_project.id, created_by_id=8311,
        url='https://example.test/scope-demo.git', default_branch='main',
    )

    with pytest.raises((IDORError, NotFound)):
        _service().ensure_snapshot_for_commit(
            F.actor(8312), repository_id=str(repository.id),
            commit_sha='c' * 40, branch_name='main',
        )


@pytest.mark.django_db(transaction=True)
def test_managed_repository_registration_persists_and_converges_clone_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    """登记幂等收敛克隆地址副本。

    web_url 为平台公开路径入口（由部署设置派生，与代码页开通路径同一口径），
    与克隆地址一起落库：editor_binding 依赖其非空，工作区 provision 按完整
    地址对断言收敛结果。地址漂移（部署设置变更）后幂等重登记以实时值收敛。
    """
    project = F.make_project(owner_user_id=8420, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), '_get_plugin', lambda: plugin)

    web = 'http://localhost/plugins/training/project-8420/gitea/sm-p-project/demo'
    repository_id = '11111111-2222-4333-8444-555555558420'
    registered = _service().register_managed_repository(
        F.actor(8420), project_id=str(project.id),
        repository_id=repository_id,
        url='ssh://git@gitea-ssh:443/project-8420/demo.git',
        web_url=web,
        default_branch='main',
    )

    assert registered['web_url'] == web
    CodeRepository = F.get_model('CodeRepository')
    row = CodeRepository.objects.get(external_id=repository_id)
    assert row.web_url == web, f'web_url 应与代码页路径同口径落库: {row.web_url}'

    converged = _service().register_managed_repository(
        F.actor(8420), project_id=str(project.id),
        repository_id=repository_id,
        url='ssh://git@gitea-ssh.localhost:443/project-8420/demo.git',
        web_url=web,
        default_branch='main',
    )

    assert converged['url'] == 'ssh://git@gitea-ssh.localhost:443/project-8420/demo.git'
    assert converged['web_url'] == web
    assert CodeRepository.objects.count() == 1
    row = CodeRepository.objects.get(external_id=repository_id)
    assert row.url == converged['url']
    assert row.web_url == web


@pytest.mark.django_db(transaction=True)
def test_code_package_rejects_over_host_single_object_limit_before_signing(monkeypatch):
    """超出真实单对象上限时不得创建上传记录或调用签发。"""
    from backend.services.storage_limits import MAX_SIGNED_SINGLE_OBJECT_BYTES

    project = F.make_project(owner_user_id=81095, pool_total="100")
    actor = F.actor(81095)
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    monkeypatch.setattr(_service(), "_get_plugin", lambda: plugin)
    with pytest.raises(_service().ValidationError, match="4 GiB"):
        _service().prepare_upload_package(actor, project_id=str(project.id),
            source_filename="code.zip", size_bytes=MAX_SIGNED_SINGLE_OBJECT_BYTES + 1)
    assert F.get_model("CodeUploadPackage").objects.filter(project_id=project.id).count() == 0
    result = _service().prepare_upload_package(actor, project_id=str(project.id),
        source_filename="code.zip", size_bytes=MAX_SIGNED_SINGLE_OBJECT_BYTES)
    assert result["size_bytes"] == MAX_SIGNED_SINGLE_OBJECT_BYTES
