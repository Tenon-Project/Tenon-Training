"""training-core 数据集上传端点的安全边界测试。"""
from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import json
import secrets
import sys
import uuid
from pathlib import Path

import pytest
from django.test import Client

from src.apps.permission_manager.models import (
    GroupPermissionNode,
    PermissionCode,
    PermissionGroup,
    UserGroupMembership,
)
from src.apps.user_manager.models import User
from src.util.jwtUtils import generate_access_token

import training_core_test_factories as F

# 兄弟导入固化在模块顶部：聚合跑中运行期相对导入会被长跑插件污染的
# sys.modules['security'] 父包劫持（收集期隔离后必然干净）。
from .test_code_delivery_http import _grant_permissions


PLUGIN_ROOT = plugin_paths_for(__file__).root
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))


@pytest.mark.django_db(transaction=True)
def test_upload_availability_real_http_roles_scope_and_no_writes():
    """可用性探测按项目隔离、区分无权限与未认证，且完全不产生写入。"""
    from backend.services import dataset as service
    from backend.dtos import ActorContext
    from backend.models import ProjectRole

    owner, admin_token = _bootstrap_super_admin('dataset-availability-admin')
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    version = service.create_dataset(ActorContext(owner.id, owner.userName, True),
        project_id=str(project.id), name='图像数据', version='v1', content_hash='a' * 64)
    dataset_id = version.dataset_id
    before = (F.get_model('Dataset').objects.count(), F.get_model('DatasetVersion').objects.count())
    path = f'/api/plugins/training-core/projects/{project.id}/datasets/availability'
    client = Client()
    headers = {'HTTP_AUTHORIZATION': 'Bearer ' + admin_token}
    available = client.get(path, {'name': '新数据集', 'version': 'v1'}, **headers)
    assert available.status_code == 200, available.content
    assert available.json() == {'status': 1, 'data': {'name_available': True, 'version_available': True}}
    conflict = client.get(path, {'name': '图像数据', 'version': 'v1'}, **headers)
    assert conflict.status_code == 200
    assert conflict.json()['data'] == {'name_available': False, 'version_available': False}
    own = client.get(path, {'name': '图像数据', 'version': 'v2', 'dataset_id': dataset_id}, **headers)
    assert own.status_code == 200
    assert own.json()['data'] == {'name_available': True, 'version_available': True}

    member = User.objects.create(userName='dataset-availability-member', password='x', passwordSalt=secrets.token_hex(16))
    _grant_permissions(member, ('plugin.training-core.dataset.write',))
    F.get_model('ProjectMember').objects.create(project_id=project.id, user_id=member.id, role=ProjectRole.DEVELOPER)
    member_headers = {'HTTP_AUTHORIZATION': 'Bearer ' + generate_access_token(member.id, member.userName)}
    assert client.get(path, {'name': '图像数据', 'version': 'v1'}, **member_headers).status_code == 200
    foreign = F.make_project(owner_user_id=owner.id, pool_total='100')
    cross_project = client.get(f'/api/plugins/training-core/projects/{foreign.id}/datasets/availability',
        {'name': '图像数据', 'version': 'v1'}, **member_headers)
    assert cross_project.status_code == 403, cross_project.content
    assert cross_project.json()['code'] == 'training.idor'
    cross_id = client.get(f'/api/plugins/training-core/projects/{foreign.id}/datasets/availability',
        {'name': '图像数据', 'version': 'v1', 'dataset_id': dataset_id}, **headers)
    assert cross_id.status_code == 404, cross_id.content

    denied = User.objects.create(userName='dataset-availability-denied', password='x', passwordSalt=secrets.token_hex(16))
    denied_token = generate_access_token(denied.id, denied.userName)
    assert client.get(path, {'name': '图像数据', 'version': 'v1'}, HTTP_AUTHORIZATION='Bearer ' + denied_token).status_code == 403
    assert client.get(path, {'name': '图像数据', 'version': 'v1'}).status_code in (401, 403)
    assert before == (F.get_model('Dataset').objects.count(), F.get_model('DatasetVersion').objects.count())


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('query', [
    'name=test', 'name=&version=v1', 'name=test&version=v1&unexpected=1',
    'name=test&version=v1&version=v2', 'name=test&version=v1&dataset_id=invalid',
])
def test_upload_availability_rejects_invalid_query(query):
    """可用性探测缺参、未知字段、重复参数与非法 dataset_id 一律 400。"""
    owner, token = _bootstrap_super_admin('dataset-availability-invalid')
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    response = Client().get(f'/api/plugins/training-core/projects/{project.id}/datasets/availability?{query}',
        HTTP_AUTHORIZATION='Bearer ' + token)
    assert response.status_code == 400, response.content
    assert response.json()['status'] == 0


@pytest.mark.django_db(transaction=True)
def test_directory_storage_failure_returns_safe_retryable_http_error(monkeypatch):
    """预签名签发失败时降级为 Panel 票据代理 URL，响应不泄漏存储内网凭据。"""
    from src.apps.plugin.core.port_adapters import StoragePortAdapter

    owner, token = _bootstrap_super_admin('dataset-storage-outage-http')
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    client = Client()
    reserved = _post_json(client, f'/api/plugins/training-core/projects/{project.id}/datasets/reserve',
        {'name': 'storage-outage'}, token=token)
    assert reserved.status_code == 201, reserved.content
    dataset_id = reserved.json()['data']['id']

    def unavailable(*_args, **_kwargs):
        """抛出含内网凭据的异常，验证降级路径不泄漏该信息。"""
        raise RuntimeError('http://private-user:private-password@storage.internal:9000')

    monkeypatch.setattr(StoragePortAdapter, 'presigned_put_url', unavailable)
    # 预签名签发失败时门面降级为 Panel 票据代理 URL（本地落盘），上传链路
    # 在降级窗口保持可用：票据 URL 为站内相对路径。
    monkeypatch.setattr('src.apps.s3_storage.state.is_s3_configured', lambda: False, raising=True)
    response = _post_json(client,
        f'/api/plugins/training-core/projects/{project.id}/datasets/{dataset_id}/versions/prepare-directory-file',
        {'version': 'v1', 'session_id': 'a' * 32, 'path': 'sample.csv', 'size_bytes': 12, 'content_type': 'text/csv'},
        token=token)
    assert response.status_code == 200, response.content
    body = response.json()
    # 单文件分块上传：票据 URL 位于 chunks[].presigned_put_url
    chunk_urls = [c.get('presigned_put_url') for c in (body['data'].get('chunks') or [])]
    assert chunk_urls, response.content
    assert all(url.startswith('/api/s3/storage/object/') for url in chunk_urls), chunk_urls
    assert b'private-password' not in response.content


@pytest.mark.django_db(transaction=True)
def test_directory_storage_outage_without_ticket_returns_safe_retryable_http_error(monkeypatch):
    """票据签发同样失败时安全失败：503 + 脱敏（不泄漏存储内网凭据）。"""
    from src.apps.plugin.core.port_adapters import StoragePortAdapter

    owner, token = _bootstrap_super_admin('dataset-storage-outage-http-503')
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    client = Client()
    reserved = _post_json(client, f'/api/plugins/training-core/projects/{project.id}/datasets/reserve',
        {'name': 'storage-outage'}, token=token)
    assert reserved.status_code == 201, reserved.content
    dataset_id = reserved.json()['data']['id']

    def unavailable(*_args, **_kwargs):
        """抛出含内网凭据的异常，模拟预签名签发彻底不可用。"""
        raise RuntimeError('http://private-user:private-password@storage.internal:9000')

    monkeypatch.setattr(StoragePortAdapter, 'presigned_put_url', unavailable)
    # 本地票据路径同样不可用（_panel_object_url 抛错）→ 保持 503 安全失败。
    monkeypatch.setattr(
        'src.util.s3Utils._panel_object_url',
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError('ticket unavailable')),
        raising=True,
    )
    response = _post_json(client,
        f'/api/plugins/training-core/projects/{project.id}/datasets/{dataset_id}/versions/prepare-directory-file',
        {'version': 'v1', 'session_id': 'a' * 32, 'path': 'sample.csv', 'size_bytes': 12, 'content_type': 'text/csv'},
        token=token)
    assert response.status_code == 503, response.content
    assert response.json() == {'status': 0, 'code': 'training.upstream_unavailable', 'message': '对象存储暂不可用，请稍后重试'}
    assert b'private-password' not in response.content


@pytest.fixture(autouse=True)
def _load_training_core_plugin(django_db_blocker):
    """根级安全测试不继承插件目录夹具，需在此自行启用 training-core 插件。"""
    with django_db_blocker.unblock():
        import yaml
        from src.apps.plugin.core.manager import plugin_manager
        from src.apps.plugin.core.registry import PluginRegistry
        from src.apps.plugin.models import Plugin as PluginModel

        manifest = yaml.safe_load((PLUGIN_ROOT / 'plugin.yaml').read_text(encoding='utf-8'))
        all_perms = [p['permission'] for p in (manifest.get('permissions') or [])]
        PluginModel.objects.update_or_create(
            name='training-core',
            defaults={'status': 'enabled', 'approved_permissions': all_perms},
        )
        if PluginRegistry().get_plugin('training-core') is not None:
            return
        try:
            plugin_manager.load_plugin('training-core', confirm_sandbox_disable=True)
        except Exception:
            pass


def _bootstrap_super_admin(username: str):
    """创建或复用超级管理员用户并签发访问令牌。

    Args:
        username: 用户名。

    Returns:
        (User 实例, JWT 访问令牌) 二元组。
    """
    role, _ = PermissionGroup.objects.get_or_create(
        key='super_admin',
        defaults={'name': 'super_admin', 'builtin': True, 'disable': False},
    )
    if role.disable:
        role.disable = False
        role.save(update_fields=['disable'])
    # super_admin 的判定依据是权限集合包含 'all'，与 training_core_test_security
    # 的 bootstrap_super_admin 保持一致，否则普通插件权限校验会失败。
    all_perm, _ = PermissionCode.objects.get_or_create(
        code='all',
        defaults={'module_id': 'core', 'risk_level': 'critical'},
    )
    GroupPermissionNode.objects.get_or_create(
        group=role,
        node=all_perm.code,
        defaults={'value': True},
    )
    user, _ = User.objects.get_or_create(
        userName=username,
        defaults={'password': 'x', 'passwordSalt': secrets.token_hex(16)},
    )
    UserGroupMembership.objects.get_or_create(user_id=user.id, group=role)
    return user, generate_access_token(user.id, user.userName)


def _post_json(client: Client, path: str, payload: dict, *, token: str):
    """以 Bearer 令牌向指定路径发送 JSON POST 请求。"""
    return client.post(
        path,
        data=json.dumps(payload),
        content_type='application/json',
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )


@pytest.mark.django_db(transaction=True)
def test_known_foreign_blob_and_manifest_cannot_cross_project_http(monkeypatch):
    """已知他项目 blob 哈希与跨项目清单对象键均无法在 HTTP 链路越界提交。"""
    import hashlib
    from types import SimpleNamespace
    from src.apps.plugin.core.port_adapters import StoragePortAdapter
    from backend.models import ProjectRole
    owner, admin_token = _bootstrap_super_admin('dataset-blob-boundary-admin')
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    foreign = F.make_project(owner_user_id=owner.id, pool_total='100')
    member = User.objects.create(userName='dataset-blob-member', password='x', passwordSalt=secrets.token_hex(16))
    _grant_permissions(member, ('plugin.training-core.dataset.write',))
    F.get_model('ProjectMember').objects.create(project_id=project.id, user_id=member.id, role=ProjectRole.DEVELOPER)
    member_token = generate_access_token(member.id, member.userName)
    digest = hashlib.sha256(b'private-image').hexdigest()
    victim_id = uuid.uuid4()
    F.get_model('DatasetVersion').objects.create(id=victim_id, dataset_id=uuid.uuid4(),
        project_id=foreign.id, version='v1', content_hash='a' * 64, created_by_id=owner.id)
    F.get_model('DatasetFile').objects.create(version_id=victim_id, path='image.png', blob_hash=digest, size_bytes=13)
    monkeypatch.setattr(StoragePortAdapter, 'head_object', lambda _self, _plugin, key:
        SimpleNamespace(size_bytes=13) if key.endswith(digest) else None)
    client = Client()
    reserved = _post_json(client, f'/api/plugins/training-core/projects/{project.id}/datasets/reserve',
        {'name': 'blob-boundary'}, token=admin_token)
    assert reserved.status_code == 201, reserved.content
    dataset_id = reserved.json()['data']['id']
    base = f'/api/plugins/training-core/projects/{project.id}/datasets/{dataset_id}/versions'
    files = [{'path': 'image.png', 'size_bytes': 13, 'content_type': 'image/png', 'sha256': digest}]
    for token in (admin_token, member_token):
        prepared = _post_json(client, base + '/prepare-directory-upload', {'version': 'v1', 'files': files}, token=token)
        assert prepared.status_code == 200, prepared.content
        assert prepared.json()['data']['files'][0]['skip_upload'] is False
        complete = _post_json(client, base + '/complete-directory-upload',
            {'version': 'v1', 'files': files, 'session_id': prepared.json()['data']['session_id']}, token=token)
        assert complete.status_code == 400, complete.content
        assert complete.json()['status'] == 0
        assert complete.json()['code'] == 'training.validation_error'
        denied = _post_json(client, base + '/commit-upload', {'version': 'v1', 'upload_type': 'web',
            'manifest_object_key': f'datasets/{foreign.id}/private/v1/dataset-manifest.json',
            'content_hash': 'b' * 64}, token=token)
        assert denied.status_code == 400, denied.content
    assert F.get_model('DatasetVersion').objects.filter(dataset_id=dataset_id).count() == 0
    assert F.get_model('DatasetFile').objects.filter(version_id=victim_id).count() == 1


@pytest.mark.django_db(transaction=True)
def test_reserve_dataset_real_pipeline_creates_container_without_version():
    """预留接口只创建数据集容器，不产生任何版本记录。"""
    _, token = _bootstrap_super_admin('training-dataset-reserve-sec-1')
    client = Client()
    project_resp = _post_json(
        client,
        '/api/plugins/training-core/projects/create',
        {'name': 'reserve-dataset-project', 'pool_total_gpu_hours': 2.0},
        token=token,
    )
    assert project_resp.status_code in (200, 201), project_resp.content
    project_id = project_resp.json()['data']['id']

    reserve_resp = _post_json(
        client,
        f'/api/plugins/training-core/projects/{project_id}/datasets/reserve',
        {'name': 'reserved-dataset'},
        token=token,
    )
    assert reserve_resp.status_code == 201, reserve_resp.content
    body = reserve_resp.json()
    assert body['status'] == 1
    assert body['data']['name'] == 'reserved-dataset'

    versions_resp = client.get(
        f"/api/plugins/training-core/projects/{project_id}/datasets/{body['data']['id']}/versions",
        HTTP_AUTHORIZATION=f'Bearer {token}',
    )
    assert versions_resp.status_code == 200, versions_resp.content
    assert versions_resp.json()['data']['list'] == []


@pytest.mark.django_db(transaction=True)
def test_reserve_dataset_unknown_field_rejected_real_pipeline():
    """预留接口的未知字段被拒绝，返回 training.unknown_fields。"""
    _, token = _bootstrap_super_admin('training-dataset-reserve-sec-2')
    client = Client()
    project_resp = _post_json(
        client,
        '/api/plugins/training-core/projects/create',
        {'name': 'reserve-unknown-project', 'pool_total_gpu_hours': 2.0},
        token=token,
    )
    assert project_resp.status_code in (200, 201), project_resp.content
    project_id = project_resp.json()['data']['id']

    resp = _post_json(
        client,
        f'/api/plugins/training-core/projects/{project_id}/datasets/reserve',
        {'name': 'reserved-dataset', 'version': 'v1'},
        token=token,
    )
    assert resp.status_code == 400, resp.content
    body = resp.json()
    assert body['status'] == 0
    assert body['code'] == 'training.unknown_fields'


@pytest.mark.django_db(transaction=True)
def test_large_directory_upload_is_accepted_and_scoped_real_pipeline(monkeypatch):
    """大批量目录上传转异步操作，重复请求幂等，且查询与跨项目访问按作用域隔离。"""
    from src.apps.workers.task_queue import TaskQueue
    from uuid import uuid4
    # 权限组成员关系保存会触发 Guard 待办重算入队；bootstrap 必须先完成，
    # 下面的计数只统计上传请求本身产生的任务。
    _, token = _bootstrap_super_admin('dataset-operation-http')
    enqueued = []
    def enqueue(*args, **kwargs):
        """记录入队参数并返回假任务 id，避免真实派发任务。"""
        enqueued.append((args, kwargs))
        return str(uuid4())
    monkeypatch.setattr(TaskQueue, 'enqueue', enqueue)
    client = Client()
    created = _post_json(client, '/api/plugins/training-core/projects/create',
        {'name': 'operation-http-project', 'pool_total_gpu_hours': 2.0}, token=token)
    assert created.status_code == 201, created.content
    project_id = created.json()['data']['id']
    reserved = _post_json(client, f'/api/plugins/training-core/projects/{project_id}/datasets/reserve',
        {'name': 'operation-http-dataset'}, token=token)
    assert reserved.status_code == 201, reserved.content
    dataset_id = reserved.json()['data']['id']
    base = f'/api/plugins/training-core/projects/{project_id}/datasets/{dataset_id}'
    payload = {'version': 'v1', 'files': [{'path': f'images/{index}.png', 'size_bytes': 3,
        'sha256': f'{index:064x}', 'content_type': 'image/png'} for index in range(17)]}
    response = _post_json(client, base + '/versions/prepare-directory-upload', payload, token=token)
    assert response.status_code == 202, response.content
    operation = response.json()['data']
    assert len(enqueued) == 1
    assert operation['state'] == 'queued'
    assert operation['processed_files'] == 0
    assert operation['total_files'] == 17
    replay = _post_json(client, base + '/versions/prepare-directory-upload', payload, token=token)
    assert replay.status_code == 202
    assert replay.json()['data']['operation_id'] == operation['operation_id']
    records = F.get_model('DatasetUploadOperation').objects.filter(project_id=project_id)
    assert records.count() == 1
    endpoint = base + '/upload-operations/' + operation['operation_id']
    read = client.get(endpoint, HTTP_AUTHORIZATION=f'Bearer {token}')
    assert read.status_code == 200
    assert read.json()['data']['result'] is None
    assert 'request_json' not in read.json()['data']
    assert client.get(endpoint + '?actor_user_id=1', HTTP_AUTHORIZATION=f'Bearer {token}').status_code == 400
    assert client.get(endpoint).status_code in (401, 403)
    outsider, _ = User.objects.get_or_create(userName='dataset-operation-no-permission',
        defaults={'password': 'x', 'passwordSalt': secrets.token_hex(16)})
    outsider_token = generate_access_token(outsider.id, outsider.userName)
    assert client.get(endpoint, HTTP_AUTHORIZATION=f'Bearer {outsider_token}').status_code == 403
    from backend.models import ProjectRole
    _grant_permissions(outsider, ('plugin.training-core.dataset.write',))
    F.get_model('ProjectMember').objects.create(project_id=project_id, user_id=outsider.id, role=ProjectRole.DEVELOPER)
    assert client.get(endpoint, HTTP_AUTHORIZATION=f'Bearer {outsider_token}').status_code == 403
    own = _post_json(client, base + '/versions/prepare-directory-upload', payload, token=outsider_token)
    assert own.status_code == 202, own.content
    own_endpoint = base + '/upload-operations/' + own.json()['data']['operation_id']
    assert client.get(own_endpoint, HTTP_AUTHORIZATION=f'Bearer {outsider_token}').status_code == 200
    foreign = F.make_project(owner_user_id=outsider.id, pool_total='100')
    wrong_scope = endpoint.replace(project_id, str(foreign.id))
    assert client.get(wrong_scope, HTTP_AUTHORIZATION=f'Bearer {outsider_token}').status_code == 404
    assert client.get(base + '/upload-operations/00000000-0000-0000-0000-000000000000', HTTP_AUTHORIZATION=f'Bearer {token}').status_code == 404
    before = records.count()
    invalid = _post_json(client, base + '/versions/prepare-directory-upload', {**payload, 'actor_user_id': outsider.id}, token=token)
    assert invalid.status_code == 400
    assert records.count() == before
    records.delete()


@pytest.mark.django_db(transaction=True)
def test_batch_chunk_credentials_real_http_scope_types_and_limits(monkeypatch):
    """批量分块凭据按项目签发，严格校验字段类型与总量上限，配额耗尽返回 409。"""
    from src.apps.plugin.core.port_adapters import StoragePortAdapter
    from src.apps.plugin.ports.storage import PresignedPutResult
    from src.apps.workers.task_queue import TaskQueue
    from uuid import uuid4
    monkeypatch.setattr(TaskQueue, 'enqueue', lambda *args, **kwargs: str(uuid4()))
    monkeypatch.setattr(StoragePortAdapter, 'head_object', lambda *_: None)
    calls = []
    def sign(_self, owner, specs, *, expires_seconds):
        """按声明的规格批量签发假预签名结果，并记录归属与规格数量。"""
        calls.append((owner, len(specs)))
        return tuple(PresignedPutResult('https://storage.example.test/object', (), (), 1800000000,
            'plugin/' + owner + '/' + spec.key, spec.max_size_bytes, spec.content_type) for spec in specs)
    monkeypatch.setattr(StoragePortAdapter, 'presigned_put_urls', sign)
    _, token = _bootstrap_super_admin('dataset-batch-http-admin')
    client = Client()
    created = _post_json(client, '/api/plugins/training-core/projects/create',
        {'name': 'batch-credential-project', 'pool_total_gpu_hours': 2.0}, token=token)
    assert created.status_code == 201
    project = created.json()['data']['id']
    reserved = _post_json(client, f'/api/plugins/training-core/projects/{project}/datasets/reserve', {'name': 'batch'}, token=token)
    dataset = reserved.json()['data']['id']
    endpoint = f'/api/plugins/training-core/projects/{project}/datasets/{dataset}/versions/prepare-directory-files'
    files = [{'path': f'images/{i}.png', 'size_bytes': 3, 'content_type': 'image/png', 'sha256': f'{i:064x}'} for i in range(2)]
    body = {'version': 'v1', 'session_id': 'a' * 32, 'files': files}
    result = _post_json(client, endpoint, body, token=token)
    assert result.status_code == 200, result.content
    assert len(result.json()['data']['files']) == 2
    assert calls == [('training-core', 2)]
    for invalid in ({**body, 'actor_user_id': 1}, {**body, 'files': files * 9},
            {**body, 'files': [{**files[0], 'size_bytes': True}]},
            {**body, 'files': [{**files[0], 'owner': 'other'}]},
            {**body, 'files': [{**files[0], 'size_bytes': 1024**3}, {**files[1], 'size_bytes': 1024**3}]}):
        assert _post_json(client, endpoint, invalid, token=token).status_code == 400
    assert calls == [('training-core', 2)]
    assert client.post(endpoint, data=json.dumps(body), content_type='application/json').status_code in (401, 403)
    outsider = User.objects.create(userName='dataset-batch-outsider', password='x', passwordSalt=secrets.token_hex(16))
    outsider_token = generate_access_token(outsider.id, outsider.userName)
    assert _post_json(client, endpoint, body, token=outsider_token).status_code == 403
    from backend.models import ProjectRole
    _grant_permissions(outsider, ('plugin.training-core.dataset.write',))
    assert _post_json(client, endpoint, body, token=outsider_token).status_code == 403
    F.get_model('ProjectMember').objects.create(project_id=project, user_id=outsider.id, role=ProjectRole.DEVELOPER)
    assert _post_json(client, endpoint, body, token=outsider_token).status_code == 200
    other = F.make_project(owner_user_id=outsider.id, pool_total='100')
    assert _post_json(client, endpoint.replace(project, str(other.id)), body, token=outsider_token).status_code == 404
    from src.apps.plugin.ports.storage import StorageQuotaExceededError
    def quota(*_args, **_kwargs):
        """抛出配额超限异常，验证被映射为 409 冲突。"""
        raise StorageQuotaExceededError('quota')
    monkeypatch.setattr(StoragePortAdapter, 'presigned_put_urls', quota)
    exceeded = _post_json(client, endpoint, body, token=token)
    assert exceeded.status_code == 409
    assert exceeded.json()['message'] == '存储空间不足，请清理数据后重试'
