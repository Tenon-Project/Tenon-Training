"""项目 Secret 管理测试。

验证项目 Secret 的创建/列表/删除委托宿主存储且只暴露掩码值、名称项目内唯一、
任务提交仅记录 Secret 引用不落明文、Runner 专用明文解析与使用审计，以及
Agent 等非 Runner 调用方的越权拦截。
"""
from __future__ import annotations

import uuid
from dataclasses import replace
from types import SimpleNamespace

import pytest

import training_core_test_factories as F


class _FakeSecretHost:
    """模拟宿主 Secret 存储能力的内存假对象，记录存储/删除/认领/审计调用。"""

    def __init__(self):
        """初始化存储、删除、审计与认领记录的内存容器。"""
        self.stored = []
        self.deleted = []
        self.audits = []
        self.claims = {}

    def host_store_secret(self, namespace, key, value, **kwargs):
        """模拟宿主存储明文 Secret，返回 secret 引用与掩码值。"""
        self.stored.append((namespace, key, value, kwargs))
        return {
            'secret_ref': f'plugin-secret://training-core/{namespace}/{key}',
            'masked_value': 'hf_***ken',
        }

    def host_claim_secret(self, namespace, key, value, claim_token, **kwargs):
        """模拟宿主认领 Secret：首次认领创建记录，值或令牌不一致的重复认领抛冲突。"""
        identity = (namespace, key)
        existing = self.claims.get(identity)
        created = existing is None
        if existing is None:
            existing = {
                'value': value,
                'claim_token': claim_token,
                'claim_id': str(uuid.uuid4()),
                'claim_generation': 1,
            }
            self.claims[identity] = existing
            self.stored.append((namespace, key, value, kwargs))
        elif existing['value'] != value or existing['claim_token'] != claim_token:
            from src.plugin_sdk.errors import PluginConflictError
            raise PluginConflictError('claim conflict')
        return {
            'reference': {
                'secret_ref': f'plugin-secret://training-core/{namespace}/{key}',
                'masked_value': 'hf_***ken',
            },
            'claim_token': existing['claim_token'],
            'claim_id': existing['claim_id'],
            'claim_generation': existing['claim_generation'],
            'created': created,
        }

    def host_delete_claimed_secret(self, namespace, key, token, claim_id, generation):
        """模拟宿主删除已认领 Secret，仅认领凭据完全匹配时移除认领记录。"""
        existing = self.claims.get((namespace, key))
        if existing and (
            existing['claim_token'] == token
            and existing['claim_id'] == claim_id
            and existing['claim_generation'] == generation
        ):
            self.claims.pop((namespace, key), None)
        self.deleted.append((namespace, key))
        return True

    def host_delete_secret(self, namespace, key):
        """模拟宿主直接删除 Secret 并清理对应认领记录。"""
        self.claims.pop((namespace, key), None)
        self.deleted.append((namespace, key))
        return True

    def host_resolve_secret(self, namespace, key):
        """模拟宿主解析 Secret 明文：优先认领记录、其次历史存储，未找到抛 KeyError。"""
        existing = self.claims.get((namespace, key))
        if existing is not None:
            value = existing['value']
            return SimpleNamespace(
                plugin_id='training-core', namespace=namespace, key=key,
                secret_ref=f'plugin-secret://training-core/{namespace}/{key}',
                value=value, key_version=1,
            )
        for stored_namespace, stored_key, stored_value, _kwargs in reversed(self.stored):
            if stored_namespace == namespace and stored_key == key:
                return SimpleNamespace(
                    plugin_id='training-core',
                    namespace=namespace,
                    key=key,
                    secret_ref=f'plugin-secret://training-core/{namespace}/{key}',
                    value=stored_value,
                    key_version=1,
                )
        raise KeyError('secret not found')

    def write_audit(self, user_id, action, module, content):
        """将审计条目追加到内存审计列表。"""
        self.audits.append((user_id, action, module, content))


def _bind_secret_host(monkeypatch):
    """将假 Secret 宿主绑定为插件上下文并替换服务层的插件解析入口。

    Args:
        monkeypatch: pytest 猴子补丁夹具，测试结束后自动还原。

    Returns:
        (假宿主实例, secrets 服务模块) 元组。
    """
    host = F.bind_declared_data_context(F.bind_sdk_context(_FakeSecretHost()))
    import backend
    from backend.services import secrets
    monkeypatch.setattr(backend, '_get_plugin', lambda: host)
    monkeypatch.setattr(secrets, '_resolve_plugin', lambda: host)
    return host, secrets


@pytest.mark.django_db(transaction=True)
def test_project_secret_create_list_and_delete_delegate_plaintext_to_host(monkeypatch):
    """验证项目 Secret 的创建/列表/删除将明文委托给宿主存储，且响应只返回掩码值。"""
    host, secrets = _bind_secret_host(monkeypatch)

    F.make_user_pool(user_id=1, total=None)
    project = F.make_project(owner_user_id=1, pool_total='100')

    created = secrets.create_secret(
        F.actor(1),
        str(project.id),
        name='HF_TOKEN',
        value='hf_super_secret_token',
        description='huggingface',
        metadata={'scope': 'model-registry'},
    )

    assert created['name'] == 'HF_TOKEN'
    assert created['masked_value'] == 'hf_***ken'
    assert 'value' not in created
    assert host.stored[0][0] == f'project-{project.id}'
    assert host.stored[0][1] == 'HF_TOKEN'
    assert host.stored[0][2] == 'hf_super_secret_token'

    listed = secrets.list_secrets(F.actor(1), str(project.id))
    assert listed['items'][0]['name'] == 'HF_TOKEN'
    assert 'value' not in listed['items'][0]

    deleted = secrets.delete_secret(F.actor(1), str(project.id), created['id'])
    assert deleted['deleted'] is True
    assert host.deleted == [(f'project-{project.id}', 'HF_TOKEN')]


@pytest.mark.django_db(transaction=True)
def test_project_secret_names_are_project_scoped_and_unique(monkeypatch):
    """验证 Secret 名称在项目内唯一，重名创建被冲突拒绝。"""
    host, secrets = _bind_secret_host(monkeypatch)

    F.make_user_pool(user_id=2, total=None)
    project = F.make_project(owner_user_id=2, pool_total='100')

    secrets.create_secret(F.actor(2), str(project.id), name='SFTP_PASSWORD', value='first')

    from backend.exceptions import Conflict
    with pytest.raises(Conflict):
        secrets.create_secret(F.actor(2), str(project.id), name='SFTP_PASSWORD', value='second')


@pytest.mark.django_db(transaction=True)
def test_submit_with_secret_refs_stores_only_names_and_rejects_sensitive_env(monkeypatch):
    """验证提交任务只记录 Secret 名称引用不落明文，且以明文环境变量提交敏感值被拒绝。"""
    host, secrets = _bind_secret_host(monkeypatch)

    F.make_user_pool(user_id=3, total=None)
    project = F.make_project(owner_user_id=3, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    secrets.create_secret(F.actor(3), str(project.id), name='S3_ACCESS_KEY', value='s3-secret')

    spec = F.make_job_spec(
        project_id=project.id,
        experiment_id=exp.id,
        env_version_id=env.id,
    )
    spec = replace(spec, secret_refs=('S3_ACCESS_KEY',))

    from backend.services.submission import SubmissionService
    result = SubmissionService.submit(F.actor(3), spec)

    TrainingJob = F.get_model('TrainingJob')
    job = TrainingJob.objects.get(id=result.job_id)
    assert job.secret_refs_json == ['S3_ACCESS_KEY']
    assert 's3-secret' not in str(job.env_vars_json)
    assert result.repro_bundle['secret_refs'] == ['S3_ACCESS_KEY']

    bad_spec = replace(
        spec,
        idempotency_key=str(uuid.uuid4()),
        env_vars={'HF_TOKEN': 'plaintext-token'},
        secret_refs=(),
    )
    from backend.exceptions import ValidationError
    with pytest.raises(ValidationError):
        SubmissionService.submit(F.actor(3), bad_spec)


@pytest.mark.django_db(transaction=True)
def test_secret_binding_cannot_target_platform_env_namespace(monkeypatch):
    """Secret 不得绑定到平台 SM_ 命名空间的环境变量，否则取值时会被 Runner 丢弃。"""
    _host, secrets = _bind_secret_host(monkeypatch)
    F.make_user_pool(user_id=5, total=None)
    project = F.make_project(owner_user_id=5, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    runtime_ref = secrets.create_runtime_secret(
        project_id=str(project.id),
        name='runtime-credential',
        value='runtime-password',
        expires_at=None,
        actor_user_id=5,
    )
    spec = F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id)

    from backend.exceptions import ValidationError
    from backend.services.submission import SubmissionService
    for env_name in ('SM_TRACKING_URI', 'SM_WORKSPACE_ROOT', 'SM_HPO_PARAM_LR'):
        with pytest.raises(ValidationError, match='系统保留前缀') as error:
            SubmissionService.submit(F.actor(5), replace(
                spec, secret_bindings=({'env_name': env_name, 'secret_ref': runtime_ref},),
            ))
        assert env_name in str(error.value)
        assert 'runtime-password' not in str(error.value)

    assert not F.get_model('TrainingJob').objects.filter(experiment_id=exp.id).exists()


@pytest.mark.django_db(transaction=True)
def test_submit_rejects_missing_secret_refs(monkeypatch):
    """验证提交任务引用不存在的 Secret 时被 NotFound 拒绝。"""
    _bind_secret_host(monkeypatch)
    F.make_user_pool(user_id=4, total=None)
    project = F.make_project(owner_user_id=4, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    spec = F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id)
    spec = replace(spec, secret_refs=('MISSING_TOKEN',))

    from backend.exceptions import NotFound
    from backend.services.submission import SubmissionService

    with pytest.raises(NotFound):
        SubmissionService.submit(F.actor(4), spec)


@pytest.mark.django_db(transaction=True)
def test_runner_only_resolves_job_secrets_and_updates_usage(monkeypatch):
    """验证仅 Runner 调用方可解析任务 Secret 明文，且解析后更新最近使用时间与审计。"""
    host, secrets = _bind_secret_host(monkeypatch)

    F.make_user_pool(user_id=5, total=None)
    project = F.make_project(owner_user_id=5, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    secrets.create_secret(F.actor(5), str(project.id), name='HF_TOKEN', value='hf_runtime_token')

    spec = F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id)
    spec = replace(spec, secret_refs=('HF_TOKEN',))
    from backend.services.submission import SubmissionService
    result = SubmissionService.submit(F.actor(5), spec)

    from backend.services.job_query import api_resolve_job_secrets_for_runner

    with F.sdk_call_context(
        caller_plugin_id='training-runner-docker',
        target_plugin_id='training-core',
        capability='plugin.api',
        callable_name='training.secrets.resolve_for_job',
    ):
        resolved = api_resolve_job_secrets_for_runner(result.job_id)

    assert resolved['items'] == [{
        'name': 'HF_TOKEN',
        'env_name': 'HF_TOKEN',
        'value': 'hf_runtime_token',
    }]
    assert resolved['redaction_values'] == ['hf_runtime_token']

    Secret = F.get_model('TrainingProjectSecret')
    row = Secret.objects.get(project_id=project.id, name='HF_TOKEN')
    assert row.last_used_at is not None
    assert any(a[1] == 'training.secret.used' for a in host.audits)


@pytest.mark.django_db(transaction=True)
def test_secret_binding_resolves_internal_ref_to_requested_env_name(monkeypatch):
    """内部 Secret 名称与 Runner 环境变量名必须保持分离。"""
    host, secrets = _bind_secret_host(monkeypatch)

    F.make_user_pool(user_id=7, total=None)
    project = F.make_project(owner_user_id=7, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    runtime_ref = secrets.create_runtime_secret(
        project_id=str(project.id),
        name='workspace-runtime-credential',
        value='workspace-password',
        expires_at=None,
        actor_user_id=7,
    )
    spec = F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id)
    spec = replace(
        spec,
        secret_bindings=({'env_name': 'PASSWORD', 'secret_ref': runtime_ref},),
    )
    from backend.services.submission import SubmissionService
    result = SubmissionService.submit(F.actor(7), spec)

    TrainingJob = F.get_model('TrainingJob')
    job = TrainingJob.objects.get(id=result.job_id)
    assert job.secret_bindings_json == [{
        'env_name': 'PASSWORD',
        'secret_ref': 'workspace-runtime-credential',
    }]

    from backend.services.job_query import api_resolve_job_secrets_for_runner
    with F.sdk_call_context(
        caller_plugin_id='training-runner-docker',
        target_plugin_id='training-core',
        capability='plugin.api',
        callable_name='training.secrets.resolve_for_job',
    ):
        resolved = api_resolve_job_secrets_for_runner(result.job_id)

    assert resolved['items'] == [{
        'name': 'workspace-runtime-credential',
        'env_name': 'PASSWORD',
        'value': 'workspace-password',
    }]


@pytest.mark.django_db(transaction=True)
def test_agent_cannot_resolve_job_secret_plaintext(monkeypatch):
    """验证非 Runner 插件（Agent）解析任务 Secret 明文时被跨插件授权拒绝。"""
    host, secrets = _bind_secret_host(monkeypatch)

    F.make_user_pool(user_id=6, total=None)
    project = F.make_project(owner_user_id=6, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    secrets.create_secret(F.actor(6), str(project.id), name='HF_TOKEN', value='hf_runtime_token')

    spec = F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id)
    spec = replace(spec, secret_refs=('HF_TOKEN',))
    from backend.services.submission import SubmissionService
    result = SubmissionService.submit(F.actor(6), spec)

    from backend.exceptions import CrossPluginAuthzError
    from backend.services.job_query import api_resolve_job_secrets_for_runner

    with F.sdk_call_context(
        caller_plugin_id='training-agent-optimizer',
        target_plugin_id='training-core',
        capability='plugin.api',
        callable_name='training.secrets.resolve_for_job',
    ):
        with pytest.raises(CrossPluginAuthzError):
            api_resolve_job_secrets_for_runner(result.job_id)
