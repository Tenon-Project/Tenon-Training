"""Security boundary tests for training-core HTTP endpoints + plugin_apis.

All HTTP endpoint tests use ``django.test.Client`` to drive requests through
the REAL Django+DRF+plugin-router pipeline (URL routing, middleware, DRF
parsers, plugin sandbox dispatcher). RequestFactory was removed because it
bypassed DRF entirely and missed the ``RawPostDataException`` regression.

Layered defenses (each test exercises ONE layer):

* Framework permission middleware — denies plain users 403 before the handler
  runs (rejection layer #1).
* Service-level field-shape check — rejects unknown POST fields with
  ``code='training.unknown_fields'`` (rejection layer #3, super-admin path).

The last two tests cover plugin_api caller enforcement (cross-plugin authz),
which is invocation-context driven and not HTTP-bound.
"""
from __future__ import annotations

import hashlib
import importlib
import sys
import uuid
from contextlib import ExitStack
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import Client
from django.utils import timezone as dj_timezone

from src.apps.user_manager.models import User

import training_core_test_factories as F
from training_core_test_security import (
    bootstrap_plain_user,
    bootstrap_super_admin,
    get_with_token,
    post_json,
)


@pytest.fixture(autouse=True)
def _declared_training_plugin(monkeypatch):
    """Run migrated services through the real declared-data Host gateway."""
    declared_plugin = F.bind_declared_worker_plugin(monkeypatch)
    loaded_backend = sys.modules.get('plugins.training-core.backend')
    if loaded_backend is not None:
        loaded_plugin = loaded_backend._get_plugin()
        if loaded_plugin is not None:
            # loaded_plugin.ctx 是宿主进程级共享对象，直接赋值会让宿主数据口
            # 在后续用例里长期停在测试身份上；用 monkeypatch 保证用例结束还原。
            monkeypatch.setattr(loaded_plugin.ctx, 'data', declared_plugin.ctx.data)
    return declared_plugin


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('administrator', [True, False])
def test_project_repositories_cannot_be_created_via_http(administrator: bool) -> None:
    """拥有读取权限的项目成员和系统管理员都不能手动创建仓库。"""
    if administrator:
        user, token = bootstrap_super_admin('repository-route-admin')
    else:
        user, token = bootstrap_plain_user('repository-route-member')
        _grant_plugin_permissions(
            user, role_key='repository-route-reader', permissions=('plugin.training-core.project.read',),
        )
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    project_id = str(project.id)
    client = Client()
    path = '/api/plugins/training-core/code-repositories'
    assert get_with_token(client, f'{path}?project_id={project_id}', token=token).status_code == 200

    binding = post_json(client, path, {'project_id': project_id, 'url': 'https://example.com/code.git'}, token=token)
    assert binding.status_code == 405
    assert binding.json()['status'] == 0
    provision = post_json(
        client, f'/api/plugins/training-core/projects/{project_id}/managed-code-repositories',
        {'name': 'repository'}, token=token,
    )
    assert provision.status_code == 404
    assert not F.get_model('CodeRepository').objects.filter(project_id=project.id).exists()
    assert not F.get_model('ManagedCodeRepositoryOperation').objects.filter(project_id=project.id).exists()


class _WheelhouseStoragePlugin:
    def __init__(self):
        self.objects = {}
        self.enqueued = []

    def host_storage_write(self, key, data, *, content_type):
        self.objects[str(key)] = bytes(data)
        return SimpleNamespace(key=str(key), size_bytes=len(data), content_type=content_type)

    def host_storage_read(self, key, *, max_bytes=None):
        data = self.objects[str(key)]
        if max_bytes is not None and len(data) > max_bytes:
            raise ValueError('too large')
        return data

    def host_storage_presigned_get(self, key, *, expires_seconds):
        return f'https://s3.test/{key}?exp={expires_seconds}'

    def host_enqueue_task(self, queue, task_type, payload, idempotency_key=None):
        task_id = f'task-{len(self.enqueued) + 1}'
        self.enqueued.append((queue, task_type, dict(payload), idempotency_key))
        return task_id


def _grant_plugin_permissions(user: User, *, role_key: str, permissions: tuple[str, ...]) -> None:
    """为真实插件路由安全测试用户授予最小权限集合。"""
    from src.apps.permission_manager.models import PermissionCode, PermissionGroup, GroupPermissionNode, UserGroupMembership

    role, _ = PermissionGroup.objects.get_or_create(
        key=role_key,
        defaults={'name': role_key, 'builtin': False, 'disable': False},
    )
    if role.disable:
        role.disable = False
        role.save(update_fields=['disable'])
    for code in permissions:
        perm, _ = PermissionCode.objects.get_or_create(
            code=code,
            defaults={'module_id': 'training-core', 'risk_level': 'normal'},
        )
        GroupPermissionNode.objects.get_or_create(
            group=role,
            node=perm.code,
            defaults={'value': True},
        )
    UserGroupMembership.objects.get_or_create(user=user, group=role)


# Layer 1: framework permission middleware (plain users without plugin perms).


@pytest.mark.django_db(transaction=True)
def test_unauthenticated_submit_rejected():
    F.make_user_pool(user_id=600, total=None)
    project = F.make_project(owner_user_id=600, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)

    body = {
        'env_preset_version_id': str(env.id),
        'entrypoint': 'train.py',
        'gpu_request': {'count': 1, 'kind': 'gpu'},
        'max_runtime_seconds': 3600,
        'repro_bundle': {'git_commit_sha': 'a' * 40, 'image_digest': 'sha256:1', 'seed': 1},
    }
    client = Client()
    resp = post_json(client, f'/api/plugins/training-core/experiments/{exp.id}/jobs/submit', body)
    # 未认证请求按 HTTP 语义返回 401；403 留给「已认证但无权限」。
    assert resp.status_code == 401, resp.content
    assert resp.json().get('code') == 'TOKEN_MISSING'


@pytest.mark.django_db(transaction=True)
def test_pools_me_unauthenticated_rejected():
    client = Client()
    resp = client.get('/api/plugins/training-core/pools/me')
    # 未认证请求按 HTTP 语义返回 401；403 留给「已认证但无权限」。
    assert resp.status_code == 401, resp.content
    assert resp.json().get('code') == 'TOKEN_MISSING'


@pytest.mark.django_db(transaction=True)
def test_project_reader_can_view_own_pool_without_management_permission():
    """普通项目读者可查看本人额度，且不能被缺失池语义误判为无限额。"""
    user, token = bootstrap_plain_user(username='sb-pool-me-reader')
    _grant_plugin_permissions(
        user,
        role_key='training_project_reader_pool_me',
        permissions=('plugin.training-core.project.read',),
    )
    missing_resp = get_with_token(Client(), '/api/plugins/training-core/pools/me', token=token)

    assert missing_resp.status_code == 200, missing_resp.content
    missing_data = missing_resp.json()['data']
    assert missing_data['user_id'] == user.id
    assert missing_data['total_gpu_hours_per_month'] == '0'
    assert missing_data['used_this_cycle'] == '0'
    assert missing_data['reserved_this_cycle'] == '0'
    assert missing_data['remaining_this_cycle'] == '0'
    assert missing_data['unlimited'] is False
    assert missing_data['configured'] is False
    assert missing_data['is_system_admin'] is False

    F.make_user_pool(user_id=user.id, total='10', used='2', reserved='3')
    resp = get_with_token(Client(), '/api/plugins/training-core/pools/me', token=token)

    assert resp.status_code == 200, resp.content
    data = resp.json()['data']
    assert data['user_id'] == user.id
    assert data['total_gpu_hours_per_month'] == '10.000000'
    assert data['used_this_cycle'] == '2.000000'
    assert data['reserved_this_cycle'] == '3.000000'
    assert data['remaining_this_cycle'] == '5.000000'
    assert data['unlimited'] is False
    assert data['configured'] is True
    assert data['is_system_admin'] is False


@pytest.mark.django_db(transaction=True)
def test_pools_me_refuses_target_user_and_reports_unlimited_only_when_configured():
    reader, token = bootstrap_plain_user(username='sb-pool-self-unlimited')
    _grant_plugin_permissions(
        reader,
        role_key='training_project_reader_pool_self_unlimited',
        permissions=('plugin.training-core.project.read',),
    )
    admin, admin_token = bootstrap_super_admin(username='sb-pool-self-admin')
    F.make_user_pool(user_id=reader.id, total=None, used='2', reserved='3')
    F.make_user_pool(user_id=admin.id, total='10', used='1', reserved='2')
    own = get_with_token(Client(), '/api/plugins/training-core/pools/me', token=token)
    assert own.status_code == 200, own.content
    data = own.json()['data']
    assert data['user_id'] == reader.id
    assert data['configured'] is True
    assert data['unlimited'] is True
    assert data['total_gpu_hours_per_month'] is None
    assert data['remaining_this_cycle'] is None
    assert data['used_this_cycle'] == '2.000000'
    assert data['reserved_this_cycle'] == '3.000000'
    assert data['is_system_admin'] is False
    forged = get_with_token(Client(), f'/api/plugins/training-core/pools/me?user_id={admin.id}', token=token)
    assert forged.status_code == 400, forged.content
    admin_own = get_with_token(Client(), '/api/plugins/training-core/pools/me', token=admin_token)
    assert admin_own.status_code == 200, admin_own.content
    assert admin_own.json()['data']['user_id'] == admin.id
    assert admin_own.json()['data']['is_system_admin'] is True
    admin_forged = get_with_token(Client(), f'/api/plugins/training-core/pools/me?user_id={reader.id}', token=admin_token)
    assert admin_forged.status_code == 400, admin_forged.content


@pytest.mark.django_db(transaction=True)
def test_plain_user_get_project_blocked_by_middleware():
    owner, _ = bootstrap_super_admin(username='sb-mw-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    _, plain_token = bootstrap_plain_user(username='sb-mw-plain')

    client = Client()
    resp = get_with_token(client, f'/api/plugins/training-core/projects/{project.id}', token=plain_token)
    assert resp.status_code == 403, resp.content


@pytest.mark.django_db(transaction=True)
def test_plain_user_submit_blocked_by_middleware():
    owner, _ = bootstrap_super_admin(username='sb-mw-submit-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    _, plain_token = bootstrap_plain_user(username='sb-mw-submit-plain')

    body = {
        'env_preset_version_id': str(env.id),
        'entrypoint': 'train.py',
        'gpu_request': {'count': 1, 'kind': 'gpu'},
        'max_runtime_seconds': 3600,
        'repro_bundle': {'git_commit_sha': 'a' * 40, 'image_digest': '', 'seed': 0},
    }
    client = Client()
    resp = post_json(client, f'/api/plugins/training-core/experiments/{exp.id}/jobs/submit', body, token=plain_token)
    assert resp.status_code == 403, resp.content


@pytest.mark.django_db(transaction=True)
def test_plain_member_pool_update_blocked_by_middleware():
    owner, _ = bootstrap_super_admin(username='sb-mw-pool-owner')
    member, member_token = bootstrap_plain_user(username='sb-mw-pool-member')
    F.make_user_pool(user_id=owner.id, total=None)
    F.make_user_pool(user_id=member.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    F.add_member(project.id, member.id, role='developer')

    body = {'pool_total_gpu_hours': '50'}
    client = Client()
    resp = post_json(client, f'/api/plugins/training-core/projects/{project.id}/pool/update', body, token=member_token)
    assert resp.status_code == 403, resp.content


@pytest.mark.django_db(transaction=True)
def test_project_member_candidates_reject_cross_project_admin_permission():
    """拥有全局插件管理权限但不是项目管理员时，不得枚举候选用户。"""
    owner, _ = bootstrap_super_admin(username='sb-member-candidate-owner')
    outsider, outsider_token = bootstrap_plain_user(username='sb-member-candidate-outsider')
    _grant_plugin_permissions(
        outsider,
        role_key='training_member_candidate_outsider',
        permissions=('plugin.training-core.project.admin',),
    )
    project = F.make_project(owner_user_id=owner.id, pool_total='100')

    response = get_with_token(
        Client(),
        f'/api/plugins/training-core/projects/{project.id}/members/candidates?search=owner',
        token=outsider_token,
    )

    assert response.status_code == 403, response.content
    assert response.json()['code'] == 'training.idor'


@pytest.mark.django_db(transaction=True)
def test_plain_user_wheelhouse_build_blocked_by_middleware():
    owner, _ = bootstrap_super_admin(username='sb-mw-wheelhouse-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    env = F.make_env_preset_version(
        project_id=project.id,
        created_by_id=owner.id,
        kind='venv',
        spec={
            'python_version': '3.11',
            'platform': 'linux',
            'architecture': 'x86_64',
            'requirements_text': 'numpy==1.26.4\n',
        },
    )
    _, plain_token = bootstrap_plain_user(username='sb-mw-wheelhouse-plain')

    client = Client()
    resp = post_json(
        client,
        f'/api/plugins/training-core/env-presets/{env.preset_id}/versions/{env.id}/wheelhouse/build',
        {'force': True},
        token=plain_token,
    )
    assert resp.status_code == 403, resp.content


# Layer 3: service-level field-shape check (super-admin bypasses middleware,
# so we get to exercise the unknown-field rejection inside the handler).


@pytest.mark.django_db(transaction=True)
def test_submit_unknown_field_rejected_with_400():
    user, token = bootstrap_super_admin(username='sb-submit-unknown-field')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)

    body = {
        'env_preset_version_id': str(env.id),
        'entrypoint': 'train.py',
        'gpu_request': {'count': 1, 'kind': 'gpu'},
        'max_runtime_seconds': 3600,
        'repro_bundle': {'git_commit_sha': 'a' * 40, 'image_digest': '', 'seed': 1},
        'malicious_field': 'pwn',
    }
    client = Client()
    resp = post_json(client, f'/api/plugins/training-core/experiments/{exp.id}/jobs/submit', body, token=token)
    assert resp.status_code == 400, resp.content
    data = resp.json()
    assert data['code'] == 'training.unknown_fields'


@pytest.mark.django_db(transaction=True)
def test_submit_retry_policy_unknown_field_rejected_with_400():
    user, token = bootstrap_super_admin(username='sb-submit-retry-policy-unknown')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)

    body = {
        'env_preset_version_id': str(env.id),
        'entrypoint': 'train.py',
        'gpu_request': {'count': 1, 'kind': 'gpu', 'vendor': 'nvidia'},
        'max_runtime_seconds': 3600,
        'repro_bundle': {'git_commit_sha': 'a' * 40, 'image_digest': '', 'seed': 1},
        'retry_policy': {
            'enabled': True,
            'max_attempts': 2,
            'backoff_seconds': 60,
            'failure_types': ['infrastructure'],
            'unexpected': 'bad',
        },
    }
    resp = post_json(Client(), f'/api/plugins/training-core/experiments/{exp.id}/jobs/submit', body, token=token)
    assert resp.status_code == 400, resp.content
    assert resp.json()['code'] == 'training.unknown_fields'


@pytest.mark.django_db(transaction=True)
def test_retry_unknown_field_rejected_with_400():
    user, token = bootstrap_super_admin(username='sb-retry-unknown-field')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)

    from backend.models import JobState
    from backend.services.submission import SubmissionService

    result = SubmissionService.submit(
        F.actor(user.id, is_superuser=True),
        F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id),
    )
    F.get_model('TrainingJob').objects.filter(id=result.job_id).update(state=JobState.FAILED)

    resp = post_json(
        Client(),
        f'/api/plugins/training-core/jobs/{result.job_id}/retry',
        {'idempotency_key': 'retry-http', 'surprise': True},
        token=token,
    )
    assert resp.status_code == 400, resp.content
    assert resp.json()['code'] == 'training.unknown_fields'


@pytest.mark.django_db(transaction=True)
def test_retry_and_clone_routes_resubmit_with_lineage(monkeypatch):
    F.bind_declared_worker_plugin(monkeypatch)
    user, token = bootstrap_super_admin(username='sb-retry-clone-routes')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)

    from backend.models import JobState
    from backend.services.settlement import SettlementService
    from backend.services.submission import SubmissionService

    first = SubmissionService.submit(
        F.actor(user.id, is_superuser=True),
        F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id),
    )
    TrainingJob = F.get_model('TrainingJob')
    TrainingJob.objects.filter(id=first.job_id).update(state=JobState.RUNNING)
    SettlementService.settle(
        caller_plugin_id='training-scheduler',
        actor=F.actor(user.id, is_superuser=True),
        job_id=first.job_id,
        actual_gpu_hours=Decimal('0.5'),
        outcome=JobState.FAILED,
    )

    retry_resp = post_json(
        Client(),
        f'/api/plugins/training-core/jobs/{first.job_id}/retry',
        {'idempotency_key': 'retry-http-ok'},
        token=token,
    )
    assert retry_resp.status_code == 201, retry_resp.content
    retry_job_id = retry_resp.json()['data']['job_id']
    retry_row = TrainingJob.objects.get(id=retry_job_id)
    assert retry_row.lineage_kind == 'retry'
    assert str(retry_row.parent_job_id) == first.job_id

    clone_resp = post_json(
        Client(),
        f'/api/plugins/training-core/jobs/{first.job_id}/clone',
        {'idempotency_key': 'clone-http-ok', 'entrypoint': 'clone.py'},
        token=token,
    )
    assert clone_resp.status_code == 201, clone_resp.content
    clone_row = TrainingJob.objects.get(id=clone_resp.json()['data']['job_id'])
    assert clone_row.lineage_kind == 'clone'
    assert str(clone_row.clone_source_job_id) == first.job_id
    assert clone_row.entrypoint == 'clone.py'


@pytest.mark.django_db(transaction=True)
def test_artifact_register_unknown_field_rejected_with_400():
    user, token = bootstrap_super_admin(username='sb-artifact-unknown')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    from backend.services.submission import SubmissionService
    result = SubmissionService.submit(
        F.actor(user.id, is_superuser=True),
        F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id),
    )

    resp = post_json(
        Client(),
        f'/api/plugins/training-core/jobs/{result.job_id}/artifacts/register',
        {'artifact_type': 'checkpoint', 'object_key': f'checkpoints/{result.job_id}/step.pt', 'surprise': True},
        token=token,
    )
    assert resp.status_code == 400, resp.content
    assert resp.json()['code'] == 'training.unknown_fields'


@pytest.mark.django_db(transaction=True)
def test_artifact_register_rejects_path_traversal():
    user, token = bootstrap_super_admin(username='sb-artifact-path')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    from backend.services.submission import SubmissionService
    result = SubmissionService.submit(
        F.actor(user.id, is_superuser=True),
        F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id),
    )

    resp = post_json(
        Client(),
        f'/api/plugins/training-core/jobs/{result.job_id}/artifacts/register',
        {'artifact_type': 'checkpoint', 'object_key': '../etc/passwd'},
        token=token,
    )
    assert resp.status_code == 400, resp.content
    assert resp.json()['code'] == 'training.validation_error'


@pytest.mark.django_db(transaction=True)
def test_artifact_routes_enforce_project_membership_idor():
    owner, token = bootstrap_super_admin(username='sb-artifact-owner')
    outsider, outsider_token = bootstrap_plain_user(username='sb-artifact-outsider')
    from src.apps.permission_manager.models import PermissionCode, PermissionGroup, GroupPermissionNode, UserGroupMembership
    role, _ = PermissionGroup.objects.get_or_create(
        key='training_artifact_test_reader',
        defaults={'name': 'training_artifact_test_reader', 'builtin': False, 'disable': False},
    )
    for code in ('plugin.training-core.artifact.read', 'plugin.training-core.artifact.delete'):
        perm, _ = PermissionCode.objects.get_or_create(code=code, defaults={'module_id': 'training-core', 'risk_level': 'normal'})
        GroupPermissionNode.objects.get_or_create(
            group=role,
            node=perm.code,
            defaults={'value': True},
        )
    UserGroupMembership.objects.get_or_create(user=outsider, group=role)
    F.make_user_pool(user_id=owner.id, total=None)
    F.make_user_pool(user_id=outsider.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    from backend.services.submission import SubmissionService
    result = SubmissionService.submit(
        F.actor(owner.id, is_superuser=True),
        F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id),
    )
    TrainingJob = F.get_model('TrainingJob')
    job = TrainingJob.objects.get(id=result.job_id)
    artifact = F.make_artifact(job=job, object_key=f'checkpoints/{job.id}/step.pt', created_by_user_id=owner.id)
    F.make_checkpoint(artifact=artifact, step=1)

    # outsider has framework-level artifact permissions, so this reaches service IDOR.
    resp = get_with_token(Client(), f'/api/plugins/training-core/jobs/{result.job_id}/checkpoints', token=outsider_token)
    assert resp.status_code == 403, resp.content
    assert resp.json()['code'] == 'training.idor'

    delete_resp = post_json(Client(), f'/api/plugins/training-core/artifacts/{artifact.id}/delete', {}, token=outsider_token)
    assert delete_resp.status_code == 403, delete_resp.content
    assert delete_resp.json()['code'] == 'training.idor'

    download_resp = post_json(
        Client(),
        f'/api/plugins/training-core/artifacts/{artifact.id}/download-url',
        {'expires_seconds': 600},
        token=outsider_token,
    )
    assert download_resp.status_code == 403, download_resp.content
    assert download_resp.json()['code'] == 'training.idor'


@pytest.mark.django_db(transaction=True)
def test_artifact_download_url_rejects_unknown_fields_and_deleted_artifacts():
    import backend as training_backend

    user, token = bootstrap_super_admin(username='sb-artifact-download')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    from backend.services.submission import SubmissionService
    result = SubmissionService.submit(
        F.actor(user.id, is_superuser=True),
        F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id),
    )
    job = F.get_model('TrainingJob').objects.get(id=result.job_id)
    artifact = F.make_artifact(job=job, object_key=f'checkpoints/{job.id}/step-download.pt', created_by_user_id=user.id)
    storage_plugin = _WheelhouseStoragePlugin()
    storage_plugin.objects[artifact.object_key] = b'checkpoint-download-payload'
    plugin = F.bind_declared_data_context(F.bind_sdk_context(storage_plugin))

    backend_modules = [training_backend]
    loaded_backend = sys.modules.get('plugins.training-core.backend')
    if loaded_backend is not None:
        backend_modules.append(loaded_backend)
    with ExitStack() as stack:
        for backend_module in backend_modules:
            stack.enter_context(patch.object(backend_module, '_get_plugin', return_value=plugin))
        ok_resp = post_json(
            Client(),
            f'/api/plugins/training-core/artifacts/{artifact.id}/download-url',
            {'expires_seconds': 600},
            token=token,
        )
        assert ok_resp.status_code == 200, ok_resp.content
        assert 'exp=600' in ok_resp.json()['data']['download_url']

        unknown_resp = post_json(
            Client(),
            f'/api/plugins/training-core/artifacts/{artifact.id}/download-url',
            {'expires_seconds': 600, 'object_key': 'checkpoints/evil.pt'},
            token=token,
        )
        assert unknown_resp.status_code == 400, unknown_resp.content
        assert unknown_resp.json()['code'] == 'training.unknown_fields'

        delete_resp = post_json(Client(), f'/api/plugins/training-core/artifacts/{artifact.id}/delete', {}, token=token)
        assert delete_resp.status_code == 409, delete_resp.content
        assert delete_resp.json()['code'] == 'training.conflict'
        artifact.refresh_from_db()
        assert artifact.deleted is False
        # A task-level guarded cleanup can leave a tombstone. Seed that state directly
        # to test that download authorization rejects it without reintroducing standalone deletion.
        F.get_model('TrainingArtifact').objects.filter(pk=artifact.pk).update(deleted=True)

        deleted_resp = post_json(
            Client(),
            f'/api/plugins/training-core/artifacts/{artifact.id}/download-url',
            {'expires_seconds': 600},
            token=token,
        )
    assert deleted_resp.status_code == 404, deleted_resp.content
    assert deleted_resp.json()['code'] == 'training.not_found'


@pytest.mark.django_db(transaction=True)
def test_outbox_replay_rejects_unknown_fields_and_requeues_dead_letter():
    user, token = bootstrap_super_admin(username='sb-outbox-replay')
    JobOutboxEvent = F.get_model('JobOutboxEvent')
    event = JobOutboxEvent.objects.create(
        id=uuid.uuid4(),
        aggregate_id=uuid.uuid4(),
        event_type='training.job.state_changed',
        payload_json={'job_id': str(uuid.uuid4())},
        published=False,
        failure_count=3,
        last_error='bus down',
        last_attempted_at=dj_timezone.now(),
        dead_lettered_at=dj_timezone.now(),
    )

    unknown_resp = post_json(
        Client(),
        f'/api/plugins/training-core/outbox/{event.id}/replay',
        {'force': True},
        token=token,
    )
    assert unknown_resp.status_code == 400, unknown_resp.content
    assert unknown_resp.json()['code'] == 'training.unknown_fields'

    ok_resp = post_json(
        Client(),
        f'/api/plugins/training-core/outbox/{event.id}/replay',
        {},
        token=token,
    )
    assert ok_resp.status_code == 200, ok_resp.content
    data = ok_resp.json()['data']
    assert data['replayed'] is True
    assert data['event']['failure_count'] == 0

    event.refresh_from_db()
    assert event.dead_lettered_at is None
    assert event.last_error == ''
    assert event.failure_count == 0


@pytest.mark.django_db(transaction=True)
def test_notification_preferences_unknown_field_rejected_with_400():
    user, token = bootstrap_super_admin(username='sb-notify-pref-unknown')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')

    resp = post_json(
        Client(),
        f'/api/plugins/training-core/projects/{project.id}/notifications/preferences',
        {'enabled': True, 'channels': ['site'], 'unexpected': 'bad'},
        token=token,
    )

    assert resp.status_code == 400, resp.content
    assert resp.json()['code'] == 'training.unknown_fields'


@pytest.mark.django_db(transaction=True)
def test_webhook_routes_enforce_project_admin_idor():
    owner, _ = bootstrap_super_admin(username='sb-webhook-owner')
    outsider, outsider_token = bootstrap_plain_user(username='sb-webhook-outsider')
    from src.apps.permission_manager.models import PermissionCode, PermissionGroup, GroupPermissionNode, UserGroupMembership

    role, _ = PermissionGroup.objects.get_or_create(
        key='training_webhook_admin_global_only',
        defaults={'name': 'training_webhook_admin_global_only', 'builtin': False, 'disable': False},
    )
    for code in ('plugin.training-core.project.read', 'plugin.training-core.project.admin'):
        perm, _ = PermissionCode.objects.get_or_create(
            code=code,
            defaults={'module_id': 'training-core', 'risk_level': 'high'},
        )
        GroupPermissionNode.objects.get_or_create(
            group=role,
            node=perm.code,
            defaults={'value': True},
        )
    UserGroupMembership.objects.get_or_create(user=outsider, group=role)

    F.make_user_pool(user_id=owner.id, total=None)
    F.make_user_pool(user_id=outsider.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')

    list_resp = get_with_token(
        Client(),
        f'/api/plugins/training-core/projects/{project.id}/notifications/webhooks',
        token=outsider_token,
    )
    assert list_resp.status_code == 403, list_resp.content
    assert list_resp.json()['code'] == 'training.idor'

    create_resp = post_json(
        Client(),
        f'/api/plugins/training-core/projects/{project.id}/notifications/webhooks/create',
        {'name': 'ops', 'url': 'https://8.8.8.8/hook', 'events': ['job.failed']},
        token=outsider_token,
    )
    assert create_resp.status_code == 403, create_resp.content
    assert create_resp.json()['code'] == 'training.idor'


@pytest.mark.django_db(transaction=True)
def test_secret_routes_unknown_field_rejected_with_400():
    user, token = bootstrap_super_admin(username='sb-secret-unknown')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')

    resp = post_json(
        Client(),
        f'/api/plugins/training-core/projects/{project.id}/secrets/create',
        {'name': 'HF_TOKEN', 'value': 'secret', 'unexpected': 'bad'},
        token=token,
    )

    assert resp.status_code == 400, resp.content
    assert resp.json()['code'] == 'training.unknown_fields'


@pytest.mark.django_db(transaction=True)
def test_secret_routes_enforce_project_admin_idor():
    owner, _ = bootstrap_super_admin(username='sb-secret-owner')
    outsider, outsider_token = bootstrap_plain_user(username='sb-secret-outsider')
    from src.apps.permission_manager.models import PermissionCode, PermissionGroup, GroupPermissionNode, UserGroupMembership

    role, _ = PermissionGroup.objects.get_or_create(
        key='training_secret_admin_global_only',
        defaults={'name': 'training_secret_admin_global_only', 'builtin': False, 'disable': False},
    )
    for code in ('plugin.training-core.secret.read', 'plugin.training-core.secret.write'):
        perm, _ = PermissionCode.objects.get_or_create(
            code=code,
            defaults={'module_id': 'training-core', 'risk_level': 'high'},
        )
        GroupPermissionNode.objects.get_or_create(
            group=role,
            node=perm.code,
            defaults={'value': True},
        )
    UserGroupMembership.objects.get_or_create(user=outsider, group=role)

    F.make_user_pool(user_id=owner.id, total=None)
    F.make_user_pool(user_id=outsider.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')

    list_resp = get_with_token(
        Client(),
        f'/api/plugins/training-core/projects/{project.id}/secrets',
        token=outsider_token,
    )
    assert list_resp.status_code == 403, list_resp.content
    assert list_resp.json()['code'] == 'training.idor'

    create_resp = post_json(
        Client(),
        f'/api/plugins/training-core/projects/{project.id}/secrets/create',
        {'name': 'HF_TOKEN', 'value': 'secret'},
        token=outsider_token,
    )
    assert create_resp.status_code == 403, create_resp.content
    assert create_resp.json()['code'] == 'training.idor'


@pytest.mark.django_db(transaction=True)
def test_http_checkpoint_register_and_clone_resume_success():
    user, token = bootstrap_super_admin(username='sb-artifact-resume')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    from backend.services.submission import SubmissionService
    result = SubmissionService.submit(
        F.actor(user.id, is_superuser=True),
        F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id),
    )
    import backend as training_backend
    storage_plugin = _WheelhouseStoragePlugin()
    object_key = f'checkpoints/{result.job_id}/step-5.pt'
    payload = b'c' * 512
    storage_plugin.objects[object_key] = payload
    plugin = F.bind_declared_data_context(F.bind_sdk_context(storage_plugin))
    backend_modules = [training_backend]
    loaded_backend = sys.modules.get('plugins.training-core.backend')
    if loaded_backend is not None:
        backend_modules.append(loaded_backend)
    with ExitStack() as stack:
        for backend_module in backend_modules:
            stack.enter_context(patch.object(backend_module, '_get_plugin', return_value=plugin))
        register_resp = post_json(
            Client(),
            f'/api/plugins/training-core/jobs/{result.job_id}/artifacts/register',
            {
                'artifact_type': 'checkpoint',
                'name': 'step-5.pt',
                'object_key': object_key,
                'size_bytes': len(payload),
                'sha256': hashlib.sha256(payload).hexdigest(),
                'checkpoint': {'step': 5, 'is_latest': True},
            },
            token=token,
        )
    assert register_resp.status_code == 201, register_resp.content
    checkpoint_id = register_resp.json()['data']['checkpoint']['id']

    clone_resp = post_json(
        Client(),
        f'/api/plugins/training-core/jobs/{result.job_id}/clone',
        {'idempotency_key': 'clone-with-checkpoint', 'resume_checkpoint_id': checkpoint_id},
        token=token,
    )
    assert clone_resp.status_code == 201, clone_resp.content
    clone_row = F.get_model('TrainingJob').objects.get(id=clone_resp.json()['data']['job_id'])
    assert str(clone_row.resume_checkpoint_id) == checkpoint_id


@pytest.mark.django_db(transaction=True)
def test_experiment_analysis_unknown_field_rejected_with_400():
    user, token = bootstrap_super_admin(username='sb-exp-analysis-unknown')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user.id)

    resp = post_json(
        Client(),
        f'/api/plugins/training-core/experiments/{exp.id}/analysis',
        {'job_ids': [], 'surprise': True},
        token=token,
    )

    assert resp.status_code == 400, resp.content
    assert resp.json()['code'] == 'training.unknown_fields'


@pytest.mark.django_db(transaction=True)
def test_experiment_analysis_enforces_project_membership_idor():
    owner, _ = bootstrap_super_admin(username='sb-exp-analysis-owner')
    outsider, outsider_token = bootstrap_plain_user(username='sb-exp-analysis-outsider')
    from src.apps.permission_manager.models import PermissionCode, PermissionGroup, GroupPermissionNode, UserGroupMembership
    role, _ = PermissionGroup.objects.get_or_create(
        key='training_experiment_analysis_reader',
        defaults={'name': 'training_experiment_analysis_reader', 'builtin': False, 'disable': False},
    )
    perm, _ = PermissionCode.objects.get_or_create(
        code='plugin.training-core.experiment.read',
        defaults={'module_id': 'training-core', 'risk_level': 'normal'},
    )
    GroupPermissionNode.objects.get_or_create(
        group=role,
        node=perm.code,
        defaults={'value': True},
    )
    UserGroupMembership.objects.get_or_create(user=outsider, group=role)
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=owner.id)

    resp = post_json(
        Client(),
        f'/api/plugins/training-core/experiments/{exp.id}/analysis',
        {'job_ids': []},
        token=outsider_token,
    )

    assert resp.status_code == 403, resp.content
    assert resp.json()['code'] == 'training.idor'


@pytest.mark.django_db(transaction=True)
def test_job_timeline_enforces_project_membership_idor():
    owner, _ = bootstrap_super_admin(username='sb-job-timeline-owner')
    outsider, outsider_token = bootstrap_plain_user(username='sb-job-timeline-outsider')
    from src.apps.permission_manager.models import PermissionCode, PermissionGroup, GroupPermissionNode, UserGroupMembership
    role, _ = PermissionGroup.objects.get_or_create(
        key='training_job_timeline_reader',
        defaults={'name': 'training_job_timeline_reader', 'builtin': False, 'disable': False},
    )
    perm, _ = PermissionCode.objects.get_or_create(
        code='plugin.training-core.job.read',
        defaults={'module_id': 'training-core', 'risk_level': 'normal'},
    )
    GroupPermissionNode.objects.get_or_create(
        group=role,
        node=perm.code,
        defaults={'value': True},
    )
    UserGroupMembership.objects.get_or_create(user=outsider, group=role)
    F.make_user_pool(user_id=owner.id, total=None)
    F.make_user_pool(user_id=outsider.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)

    from backend.services.submission import SubmissionService
    result = SubmissionService.submit(
        F.actor(owner.id, is_superuser=True),
        F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id),
    )

    resp = get_with_token(
        Client(),
        f'/api/plugins/training-core/jobs/{result.job_id}/timeline',
        token=outsider_token,
    )

    assert resp.status_code == 403, resp.content
    assert resp.json()['code'] == 'training.idor'


def _create_job_with_cleanup_diagnosis(owner_id: int):
    """创建带 cleanup failed 诊断的训练任务安全测试夹具。"""
    F.make_user_pool(user_id=owner_id, total=None)
    project = F.make_project(owner_user_id=owner_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=owner_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=owner_id)
    TrainingJob = F.get_model('TrainingJob')
    JobOutboxEvent = F.get_model('JobOutboxEvent')
    job = TrainingJob.objects.create(
        id=uuid.uuid4(),
        experiment_id=exp.id,
        project_id=project.id,
        submitted_by_user_id=owner_id,
        state='failed',
        gpu_request_json={'count': 1, 'kind': 'gpu'},
        estimated_gpu_hours=Decimal('1.0'),
        reserved_gpu_hours=Decimal('1.0'),
        max_runtime_seconds=3600,
        env_preset_version_id=env.id,
        dataset_version_ids_json=[],
        entrypoint='train.py',
        args_json=[],
        env_vars_json={},
        repro_bundle_json={'git_commit_sha': 'a' * 40},
        assigned_node_uuids_json=['node-a'],
        assigned_gpu_alloc_ids_json=[],
        runner_exec_handle='runner-job-sec',
        runner_kind='docker',
        state_changed_at=dj_timezone.now(),
        started_at=dj_timezone.now(),
        finished_at=dj_timezone.now(),
        exit_code=137,
        idempotency_key=f'security-diagnosis-{uuid.uuid4().hex}',
    )
    JobOutboxEvent.objects.create(
        id=uuid.uuid4(),
        aggregate_id=job.id,
        project_id=project.id,
        event_type='training.observed.runner.cleanup.failed',
        payload_json={
            'runner_kind': 'docker',
            'source_plugin': 'training-runner-docker',
            'exec_handle_id': 'runner-job-sec',
            'node_uuid': 'node-a',
            'container_id': 'container-sec',
            'error_code': 'runner.cleanup_failed',
            'error_summary': 'workspace_cleanup_failed: permission denied',
        },
        published=False,
    )
    from backend.services import timeline
    timeline.job_timeline(F.actor(owner_id, is_superuser=True), str(job.id))
    return project, job


@pytest.mark.django_db(transaction=True)
def test_job_diagnosis_resolve_http_success_and_idempotent():
    owner, token = bootstrap_super_admin(username='sb-job-diagnosis-resolve-owner')
    _project, job = _create_job_with_cleanup_diagnosis(owner.id)

    client = Client()
    path = f'/api/plugins/training-core/jobs/{job.id}/diagnostics/runner_cleanup_failed/resolve'
    first = post_json(
        client,
        path,
        {'idempotency_key': 'diag-http-1', 'resolution_note': 'checked node'},
        token=token,
    )
    second = post_json(
        client,
        path,
        {'idempotency_key': 'diag-http-1', 'resolution_note': 'checked node'},
        token=token,
    )

    assert first.status_code == 200, first.content
    assert first.json()['data']['changed'] is True
    assert first.json()['data']['resolved_at'] is not None
    assert second.status_code == 200, second.content
    assert second.json()['data']['changed'] is False
    JobOutboxEvent = F.get_model('JobOutboxEvent')
    assert JobOutboxEvent.objects.filter(
        aggregate_id=job.id,
        event_type='training.job.diagnosis.resolved',
    ).count() == 1


@pytest.mark.django_db(transaction=True)
def test_job_diagnosis_resolve_rejects_unknown_fields():
    owner, token = bootstrap_super_admin(username='sb-job-diagnosis-resolve-unknown')
    _project, job = _create_job_with_cleanup_diagnosis(owner.id)

    resp = post_json(
        Client(),
        f'/api/plugins/training-core/jobs/{job.id}/diagnostics/runner_cleanup_failed/resolve',
        {'resolution_note': 'checked', 'extra': 'bad'},
        token=token,
    )

    assert resp.status_code == 400, resp.content
    assert resp.json()['code'] == 'training.unknown_fields'


@pytest.mark.django_db(transaction=True)
def test_job_diagnosis_resolve_cross_project_denied_even_with_route_permission():
    owner, _ = bootstrap_super_admin(username='sb-diagnosis-cross-owner')
    outsider, outsider_token = bootstrap_plain_user(username='sb-diagnosis-cross-outsider')
    _grant_plugin_permissions(
        outsider,
        role_key='training_job_diagnosis_resolver',
        permissions=('plugin.training-core.project.admin',),
    )
    _project, job = _create_job_with_cleanup_diagnosis(owner.id)

    resp = post_json(
        Client(),
        f'/api/plugins/training-core/jobs/{job.id}/diagnostics/runner_cleanup_failed/resolve',
        {'idempotency_key': 'diag-cross-1'},
        token=outsider_token,
    )

    assert resp.status_code == 403, resp.content
    assert resp.json()['code'] == 'training.idor'


@pytest.mark.django_db(transaction=True)
def test_job_cleanup_replay_http_success_and_idempotent(monkeypatch):
    owner, token = bootstrap_super_admin(username='sb-job-cleanup-replay-owner')
    _project, job = _create_job_with_cleanup_diagnosis(owner.id)

    class FakeRunnerCall:
        def __init__(self):
            self.calls = []

        def __call__(self, target_plugin_id, api_name, payload):
            self.calls.append((target_plugin_id, api_name, dict(payload)))
            return {'replayed': True, 'event': 'runner.cleanup.completed', 'errors': []}

    from src.plugin_sdk.services import business_approval as sdk_approval
    from src.plugin_sdk.services.business_approval import BusinessApprovalDecision
    from src.apps.plugin.core.registry import PluginRegistry

    fake = FakeRunnerCall()

    original_call_plugin_api = PluginRegistry.call_plugin_api

    def fake_call_plugin_api(self, caller_plugin_id, target_plugin_id, api_name, *args, **kwargs):
        """拦截 runner cleanup replay，其他插件 API 维持原实现。"""
        if target_plugin_id == 'training-runner-docker' and api_name == 'training.runner.cleanup.replay':
            return fake(target_plugin_id, api_name, args[0])
        return original_call_plugin_api(self, caller_plugin_id, target_plugin_id, api_name, *args, **kwargs)

    monkeypatch.setattr(PluginRegistry, 'call_plugin_api', fake_call_plugin_api)
    monkeypatch.setattr(
        sdk_approval,
        'request',
        lambda *_a, **_kw: BusinessApprovalDecision(
            approval_id='approval-http-1',
            status='approved',
        ),
    )

    path = f'/api/plugins/training-core/jobs/{job.id}/diagnostics/runner_cleanup_failed/cleanup-replay'
    first = post_json(
        Client(),
        path,
        {'idempotency_key': 'cleanup-http-1', 'reason': 'retry cleanup'},
        token=token,
    )
    second = post_json(
        Client(),
        path,
        {'idempotency_key': 'cleanup-http-1', 'reason': 'retry cleanup'},
        token=token,
    )

    assert first.status_code == 200, first.content
    assert first.json()['data']['state'] == 'replayed'
    assert second.status_code == 200, second.content
    assert second.json()['data']['idempotency_replay'] is True
    assert len(fake.calls) == 1
    assert fake.calls[0][0] == 'training-runner-docker'
    assert fake.calls[0][1] == 'training.runner.cleanup.replay'
    assert fake.calls[0][2]['node_uuid'] == 'node-a'
    assert fake.calls[0][2]['container_id'] == 'container-sec'

    JobOutboxEvent = F.get_model('JobOutboxEvent')
    assert JobOutboxEvent.objects.filter(
        aggregate_id=job.id,
        event_type='training.job.cleanup.replay.requested',
    ).count() == 1


@pytest.mark.django_db(transaction=True)
def test_job_cleanup_replay_rejects_unknown_fields():
    owner, token = bootstrap_super_admin(username='sb-job-cleanup-replay-unknown')
    _project, job = _create_job_with_cleanup_diagnosis(owner.id)

    resp = post_json(
        Client(),
        f'/api/plugins/training-core/jobs/{job.id}/diagnostics/runner_cleanup_failed/cleanup-replay',
        {'reason': 'retry cleanup', 'extra': 'bad'},
        token=token,
    )

    assert resp.status_code == 400, resp.content
    assert resp.json()['code'] == 'training.unknown_fields'


@pytest.mark.django_db(transaction=True)
def test_job_cleanup_replay_cross_project_denied_even_with_route_permission():
    owner, _ = bootstrap_super_admin(username='sb-cleanup-cross-owner')
    outsider, outsider_token = bootstrap_plain_user(username='sb-cleanup-cross-outsider')
    _grant_plugin_permissions(
        outsider,
        role_key='training_job_cleanup_replay',
        permissions=('plugin.training-core.project.admin',),
    )
    _project, job = _create_job_with_cleanup_diagnosis(owner.id)

    resp = post_json(
        Client(),
        f'/api/plugins/training-core/jobs/{job.id}/diagnostics/runner_cleanup_failed/cleanup-replay',
        {'idempotency_key': 'cleanup-cross-1'},
        token=outsider_token,
    )

    assert resp.status_code == 403, resp.content
    assert resp.json()['code'] == 'training.idor'


@pytest.mark.django_db(transaction=True)
def test_create_project_unknown_field_rejected():
    _, token = bootstrap_super_admin(username='sb-create-project-unknown')
    body = {'name': 'p1', 'pool_total_gpu_hours': '1', 'extra': 'bad'}
    client = Client()
    resp = post_json(client, '/api/plugins/training-core/projects/create', body, token=token)
    assert resp.status_code == 400, resp.content
    data = resp.json()
    assert data['code'] == 'training.unknown_fields'


@pytest.mark.django_db(transaction=True)
def test_create_experiment_unknown_field_rejected():
    user, token = bootstrap_super_admin(username='sb-create-exp-unknown')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')

    body = {'name': 'e1', 'foo': 'bar'}
    client = Client()
    resp = post_json(client, f'/api/plugins/training-core/projects/{project.id}/experiments/create', body, token=token)
    assert resp.status_code == 400, resp.content


@pytest.mark.django_db(transaction=True)
def test_update_pool_unknown_field_rejected():
    user, token = bootstrap_super_admin(username='sb-update-pool-unknown')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')

    body = {'pool_total_gpu_hours': '50', 'something_extra': 1}
    client = Client()
    resp = post_json(client, f'/api/plugins/training-core/projects/{project.id}/pool/update', body, token=token)
    assert resp.status_code == 400, resp.content


@pytest.mark.django_db(transaction=True)
def test_env_preset_list_query_is_strict_filtered_and_project_scoped():
    """环境预设列表只接受类型化筛选参数，且不能越出项目范围。"""
    user, token = bootstrap_super_admin(username='sb-env-preset-list-query')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    other_project = F.make_project(owner_user_id=user.id, pool_total='100')
    EnvPreset = F.get_model('EnvPreset')
    visible = EnvPreset.objects.create(
        id=uuid.uuid4(), project_id=project.id, name='Visible CUDA Preset', archived=False,
    )
    EnvPreset.objects.create(
        id=uuid.uuid4(), project_id=project.id, name='Visible Archived Preset', archived=True,
    )
    EnvPreset.objects.create(
        id=uuid.uuid4(), project_id=other_project.id, name='Visible Other Project', archived=False,
    )
    client = Client()
    base = f'/api/plugins/training-core/projects/{project.id}/env-presets'

    valid = get_with_token(
        client,
        f'{base}?search=Visible&status=available&page=1&pageSize=20',
        token=token,
    )
    assert valid.status_code == 200, valid.content
    valid_data = valid.json()['data']
    assert [row['id'] for row in valid_data['list']] == [str(visible.id)]
    assert valid_data['currentPage'] == 1
    assert valid_data['maxPage'] == 1

    unknown = get_with_token(client, f'{base}?unexpected=1', token=token)
    assert unknown.status_code == 400, unknown.content
    assert unknown.json()['code'] == 'training.unknown_fields'

    duplicate = get_with_token(client, f'{base}?status=available&status=archived', token=token)
    assert duplicate.status_code == 400, duplicate.content
    assert duplicate.json()['code'] == 'training.validation_error'

    invalid_status = get_with_token(client, f'{base}?status=retired', token=token)
    assert invalid_status.status_code == 400, invalid_status.content
    assert invalid_status.json()['code'] == 'training.validation_error'

    versions_unknown = get_with_token(
        client,
        f'{base}/{visible.id}/versions?unexpected=1',
        token=token,
    )
    assert versions_unknown.status_code == 400, versions_unknown.content
    assert versions_unknown.json()['code'] == 'training.unknown_fields'

    images_duplicate = get_with_token(
        client,
        f'/api/plugins/training-core/projects/{project.id}/container-images?limit=5&limit=6',
        token=token,
    )
    assert images_duplicate.status_code == 400, images_duplicate.content
    assert images_duplicate.json()['code'] == 'training.validation_error'


@pytest.mark.django_db(transaction=True)
def test_wheelhouse_build_unknown_field_rejected():
    user, token = bootstrap_super_admin(username='sb-wheelhouse-build-unknown')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    env = F.make_env_preset_version(
        project_id=project.id,
        created_by_id=user.id,
        kind='venv',
        spec={'python_version': '3.11', 'requirements_text': 'numpy==1.26.4\n'},
    )

    client = Client()
    resp = post_json(
        client,
        f'/api/plugins/training-core/env-presets/{env.preset_id}/versions/{env.id}/wheelhouse/build',
        {'force': False, 'unexpected': 'bad'},
        token=token,
    )
    assert resp.status_code == 400, resp.content
    data = resp.json()
    assert data['code'] == 'training.unknown_fields'


@pytest.mark.django_db(transaction=True)
def test_wheelhouse_build_preset_version_mismatch_returns_404():
    user, token = bootstrap_super_admin(username='sb-wheelhouse-build-mismatch')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    target = F.make_env_preset_version(
        project_id=project.id,
        created_by_id=user.id,
        kind='venv',
        spec={'python_version': '3.11', 'requirements_text': 'numpy==1.26.4\n'},
    )
    other = F.make_env_preset_version(
        project_id=project.id,
        created_by_id=user.id,
        kind='venv',
        spec={'python_version': '3.11', 'requirements_text': 'pandas==2.2.2\n'},
    )

    client = Client()
    resp = post_json(
        client,
        f'/api/plugins/training-core/env-presets/{other.preset_id}/versions/{target.id}/wheelhouse/build',
        {'force': True},
        token=token,
    )
    assert resp.status_code == 404, resp.content
    data = resp.json()
    assert data['code'] == 'training.not_found'


@pytest.mark.django_db(transaction=True)
def test_wheelhouse_build_via_real_pipeline_writes_requirements_and_enqueues():
    wheelhouse_module = importlib.import_module('plugins.training-core.backend.services.wheelhouse')

    user, token = bootstrap_super_admin(username='sb-wheelhouse-build-positive')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    requirements_text = 'numpy==1.26.4\n'
    env = F.make_env_preset_version(
        project_id=project.id,
        created_by_id=user.id,
        kind='venv',
        spec={
            'python_version': '3.11',
            'platform': 'linux',
            'architecture': 'x86_64',
            'requirements_text': requirements_text,
        },
    )
    plugin = F.bind_sdk_context(_WheelhouseStoragePlugin())

    client = Client()
    with patch.object(wheelhouse_module, '_resolve_plugin', return_value=plugin):
        resp = post_json(
            client,
            f'/api/plugins/training-core/env-presets/{env.preset_id}/versions/{env.id}/wheelhouse/build',
            {'force': True},
            token=token,
        )

    assert resp.status_code == 202, resp.content
    body = resp.json()
    assert body['status'] == 1
    data = body['data']
    req_hash = hashlib.sha256(requirements_text.encode('utf-8')).hexdigest()
    assert data['status'] == wheelhouse_module.WHEELHOUSE_STATUS_PENDING
    assert data['requirements_sha256'] == req_hash
    assert data['requirements_url'].startswith('https://s3.test/')
    assert data['requirements_object_key'] in plugin.objects
    assert plugin.objects[data['requirements_object_key']] == requirements_text.encode('utf-8')
    assert plugin.enqueued
    assert plugin.enqueued[0][1] == wheelhouse_module.WHEELHOUSE_TASK_TYPE


# Plugin_api caller enforcement — invocation-context-driven, not HTTP-bound.


@pytest.mark.django_db(transaction=True)
def test_update_state_caller_plugin_enforcement_negative():
    F.make_user_pool(user_id=611, total=None)
    project = F.make_project(owner_user_id=611, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    from backend.services.submission import SubmissionService
    spec = F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id)
    result = SubmissionService.submit(F.actor(611), spec)

    from backend.exceptions import CrossPluginAuthzError
    from backend.services.job_query import api_job_update_state

    with F.sdk_call_context(
        caller_plugin_id='agent-core',
        target_plugin_id='training-core',
        capability='plugin.api',
        callable_name='training.job.update_state',
    ):
        with pytest.raises(CrossPluginAuthzError):
            api_job_update_state(result.job_id, 'allocating')


@pytest.mark.django_db(transaction=True)
def test_settle_caller_plugin_enforcement_runner_rejected():
    F.make_user_pool(user_id=612, total=None)
    project = F.make_project(owner_user_id=612, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    from backend.services.submission import SubmissionService
    result = SubmissionService.submit(F.actor(612), F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id))

    from backend.exceptions import CrossPluginAuthzError
    from backend.services.settlement import api_settle

    with F.sdk_call_context(
        caller_plugin_id='training-runner-docker',
        target_plugin_id='training-core',
        capability='plugin.api',
        callable_name='training.budget.settle',
    ):
        with pytest.raises(CrossPluginAuthzError):
            api_settle({'user_id': 612}, result.job_id, Decimal('0.5'), 'completed', None)
