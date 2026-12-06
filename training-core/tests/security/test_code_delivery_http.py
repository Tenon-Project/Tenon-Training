"""训练代码交付 HTTP 路由的真实认证、权限与状态机测试。"""
from __future__ import annotations

import hashlib
import io
import importlib
import uuid
import zipfile

import pytest
from django.core.cache import cache
from django.test import Client

from src.apps.auth.service import invalidate as invalidate_user_permissions
from src.apps.permission_manager.models import (
    GroupPermissionNode,
    PermissionCode,
    PermissionGroup,
    UserGroupMembership,
)
from src.apps.user_manager.models import User

import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, get_with_token, post_json
from test_code_snapshot_browser import _browser_cache_host


class _CodeDeliveryStoragePlugin:
    """记录真实 HTTP 路由调用的受控对象存储与队列端口替身。"""

    def __init__(self) -> None:
        self.enqueued: list[tuple[str, str, dict[str, object], str]] = []
        self.objects: dict[str, bytes] = {}
        self.cache_host = _browser_cache_host()

    def host_storage_read(self, key: str, *, max_bytes: int | None = None) -> bytes:
        value = self.objects[key]
        if max_bytes is not None and len(value) > max_bytes:
            raise ValueError('object exceeds read limit')
        return value

    def host_storage_presigned_put(
        self,
        key: str,
        *,
        expires_seconds: int,
        content_type: str,
        max_size_bytes: int,
    ) -> dict[str, object]:
        """返回不包含敏感凭据的固定上传地址。"""
        return {
            'url': f'https://s3.test/{key}?upload=1',
            'expires_at': 1_800_000_000,
            'content_type': content_type,
            'max_size_bytes': max_size_bytes,
        }

    def host_enqueue_task(
        self,
        queue: str,
        task_type: str,
        payload: dict[str, object],
        idempotency_key: str | None = None,
    ) -> str:
        """记录待执行快照任务，禁止测试触发真实 Worker。"""
        self.enqueued.append((queue, task_type, dict(payload), str(idempotency_key or '')))
        return f'task-{len(self.enqueued)}'


def _grant_permissions(user: User, permissions: tuple[str, ...]) -> None:
    """为真实插件路由测试用户授予最小训练核心权限。"""
    role_key = f'code-delivery-http-{user.id}'
    role, _ = PermissionGroup.objects.get_or_create(
        key=role_key,
        defaults={'name': role_key, 'builtin': False, 'disable': False},
    )
    if role.disable:
        role.disable = False
        role.save(update_fields=['disable'])
    for code in permissions:
        permission, _ = PermissionCode.objects.get_or_create(
            code=code,
            defaults={'module_id': 'training-core', 'risk_level': 'normal'},
        )
        GroupPermissionNode.objects.get_or_create(
            group=role,
            node=permission.code,
            defaults={'value': True},
        )
    UserGroupMembership.objects.get_or_create(user=user, group=role)
    invalidate_user_permissions(user.id)
    cache.delete(f'user_permissions:{user.id}')


def _runtime_code_delivery_service() -> object:
    """获取真实插件路由会导入的代码交付服务模块。"""
    return importlib.import_module('plugins.training-core.backend.services.code_delivery')


@pytest.mark.django_db(transaction=True)
def test_complete_upload_queue_failure_returns_503_with_failed_persistent_state(monkeypatch: pytest.MonkeyPatch) -> None:
    owner, token = bootstrap_plain_user(username='code-http-queue-failure')
    _grant_permissions(owner, ('plugin.training-core.job.submit',))
    project = F.make_project(owner_user_id=owner.id)
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_CodeDeliveryStoragePlugin()))
    service = _runtime_code_delivery_service()
    monkeypatch.setattr(service, '_get_plugin', lambda: plugin)
    response = post_json(Client(), '/api/plugins/training-core/code-uploads', {
        'project_id': str(project.id), 'source_filename': 'source.zip', 'size_bytes': 7,
    }, token=token)
    assert response.status_code == 201
    upload = response.json()['data']
    calls = []

    def unavailable(*args, **kwargs):
        calls.append(args)
        raise RuntimeError('queue unavailable https://storage.example/private?signature=secret')

    monkeypatch.setattr(plugin, 'host_enqueue_task', unavailable)
    path = f"/api/plugins/training-core/code-uploads/{upload['id']}/complete"
    response = post_json(Client(), path, {}, token=token)
    assert response.status_code == 503
    envelope = response.json()
    assert envelope['status'] == 0
    assert envelope['code'] == 'training.code_snapshot_enqueue_failed'
    assert 'signature' not in response.content.decode()
    package = F.get_model('CodeUploadPackage').objects.get(upload_id=upload['id'])
    snapshot = F.get_model('CodeSnapshot').objects.get(upload_package_id=package.id)
    assert package.status == snapshot.status == 'failed'
    response = post_json(Client(), path, {}, token=token)
    assert response.status_code == 409
    assert response.json()['code'] == 'training.code_snapshot_failed'
    assert len(calls) == 1
    assert F.get_model('CodeSnapshot').objects.filter(upload_package_id=package.id).count() == 1


@pytest.mark.django_db(transaction=True)
def test_code_delivery_routes_queue_snapshots_and_enforce_project_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实路由必须完成入队，并对同权限的跨项目用户执行 IDOR 拒绝。"""
    owner, owner_token = bootstrap_plain_user(username='code-delivery-http-owner')
    permissions = (
        'plugin.training-core.project.read',
        'plugin.training-core.job.submit',
    )
    _grant_permissions(owner, permissions)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_CodeDeliveryStoragePlugin()))
    plugin.ctx.cache = plugin.cache_host.context().cache
    service = _runtime_code_delivery_service()
    monkeypatch.setattr(service, '_get_plugin', lambda: plugin)

    repository = F.get_model('CodeRepository').objects.create(
        project_id=project.id,
        url='https://github.com/example/http-training.git',
        default_branch='main',
        created_by_id=owner.id,
    )

    repository_list_response = get_with_token(
        Client(),
        f'/api/plugins/training-core/code-repositories?project_id={project.id}',
        token=owner_token,
    )
    assert repository_list_response.status_code == 200, repository_list_response.content
    repository_list = repository_list_response.json()['data']
    assert repository_list['list'][0]['id'] == str(repository.id)
    assert repository_list['provisioning_failed'] is False

    snapshot_response = post_json(
        Client(),
        f"/api/plugins/training-core/code-repositories/{repository.id}/snapshot",
        {'ref': 'main'},
        token=owner_token,
    )
    assert snapshot_response.status_code == 202, snapshot_response.content
    git_snapshot = snapshot_response.json()['data']

    upload_response = post_json(
        Client(),
        '/api/plugins/training-core/code-uploads',
        {
            'project_id': str(project.id),
            'source_filename': 'http-code.tar.gz',
            'size_bytes': 17,
        },
        token=owner_token,
    )
    assert upload_response.status_code == 201, upload_response.content
    upload = upload_response.json()['data']
    assert upload['presigned_put_url'].startswith('https://s3.test/')

    complete_response = post_json(
        Client(),
        f"/api/plugins/training-core/code-uploads/{upload['id']}/complete",
        {},
        token=owner_token,
    )
    assert complete_response.status_code == 202, complete_response.content
    upload_snapshot = complete_response.json()['data']['snapshot']
    assert upload_snapshot['status'] == 'pending'

    legacy_hash_response = post_json(
        Client(),
        '/api/plugins/training-core/code-uploads',
        {
            'project_id': str(project.id),
            'source_filename': 'legacy-client-hash.tar.gz',
            'size_bytes': 17,
            'content_hash': 'a' * 64,
        },
        token=owner_token,
    )
    assert legacy_hash_response.status_code == 400, legacy_hash_response.content

    snapshot_list_response = get_with_token(
        Client(),
        f'/api/plugins/training-core/code-snapshots?project_id={project.id}',
        token=owner_token,
    )
    assert snapshot_list_response.status_code == 200, snapshot_list_response.content
    snapshot_list = snapshot_list_response.json()['data']
    assert {item['id'] for item in snapshot_list['list']} == {
        git_snapshot['id'],
        upload_snapshot['id'],
    }
    listed_upload = next(item for item in snapshot_list['list'] if item['id'] == upload_snapshot['id'])
    package = F.get_model('CodeUploadPackage').objects.get(upload_id=upload['id'])
    assert str(package.id) != upload['id']
    assert listed_upload['upload_package_id'] == upload_snapshot['upload_package_id'] == upload['id']
    assert next(item for item in snapshot_list['list'] if item['id'] == git_snapshot['id'])['upload_package_id'] is None
    assert plugin.enqueued == [
        (
            'default',
            'training_core.code_snapshot.materialize',
            {'snapshot_id': git_snapshot['id']},
            f'code-snapshot:{git_snapshot["id"]}',
        ),
        (
            'default',
            'training_core.code_snapshot.materialize',
            {'snapshot_id': upload_snapshot['id']},
            f'code-snapshot:{upload_snapshot["id"]}',
        ),
    ]

    invalid_response = post_json(
        Client(),
        '/api/plugins/training-core/code-uploads',
        {
            'project_id': str(project.id),
            'source_filename': 'http-code.tar.gz',
            'size_bytes': 17,
            'unexpected': True,
        },
        token=owner_token,
    )
    assert invalid_response.status_code == 400, invalid_response.content

    outsider, outsider_token = bootstrap_plain_user(username='code-delivery-http-outsider')
    _grant_permissions(outsider, permissions)
    denied_response = get_with_token(
        Client(),
        f'/api/plugins/training-core/code-snapshots?project_id={project.id}',
        token=outsider_token,
    )
    assert denied_response.status_code == 403, denied_response.content


@pytest.mark.django_db(transaction=True)
def test_code_snapshot_files_route_reads_ready_archive_and_enforces_query_and_project_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """文件树 API 必须走真实路由、Ready 状态、项目成员和未知查询参数拒绝。"""
    owner, owner_token = bootstrap_plain_user(username='code-snapshot-browser-owner')
    permissions = ('plugin.training-core.project.read',)
    _grant_permissions(owner, permissions)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_CodeDeliveryStoragePlugin()))
    plugin.ctx.cache = plugin.cache_host.context().cache
    code_delivery = _runtime_code_delivery_service()

    monkeypatch.setattr(code_delivery, '_get_plugin', lambda: plugin)
    output = io.BytesIO()
    with zipfile.ZipFile(output, mode='w', compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('src/train.py', "print('http')\n")
    payload = output.getvalue()
    snapshot_id = uuid.uuid4()
    object_key = f'code-snapshots/{project.id}/{snapshot_id}/source.zip'
    F.get_model('CodeSnapshot').objects.create(
        id=snapshot_id,
        project_id=project.id,
        repository_id=None,
        upload_package_id=None,
        source_kind='git',
        commit_sha='b' * 40,
        content_hash=hashlib.sha256(payload).hexdigest(),
        object_key=object_key,
        size_bytes=len(payload),
        branch='main',
        ref='main',
        archive_format='zip',
        status='ready',
        error_message='',
        created_by_id=owner.id,
    )
    plugin.objects[object_key] = payload

    pending_response = get_with_token(Client(), f'/api/plugins/training-core/code-snapshots/{snapshot_id}/files', token=owner_token)
    assert pending_response.status_code == 409, pending_response.content
    assert pending_response.json()['code'] == 'training.code_snapshot_browser_pending'
    assert plugin.enqueued[-1][2] == {'snapshot_id': str(snapshot_id), 'preview_path': ''}
    browser_cache = importlib.import_module('plugins.training-core.backend.services.code_snapshot_browser_cache')
    browser_cache.build_snapshot_browser_cache(str(snapshot_id), 'src/train.py')
    tree_response = get_with_token(
        Client(),
        f'/api/plugins/training-core/code-snapshots/{snapshot_id}/files',
        token=owner_token,
    )
    assert tree_response.status_code == 200, tree_response.content
    assert tree_response.json()['data']['entries'][0]['path'] == 'src'

    preview_response = get_with_token(
        Client(),
        f'/api/plugins/training-core/code-snapshots/{snapshot_id}/files?path=src%2Ftrain.py',
        token=owner_token,
    )
    assert preview_response.status_code == 200, preview_response.content
    assert preview_response.json()['data']['preview']['content'] == "print('http')\n"

    unknown_query_response = get_with_token(
        Client(),
        f'/api/plugins/training-core/code-snapshots/{snapshot_id}/files?unexpected=1',
        token=owner_token,
    )
    assert unknown_query_response.status_code == 400, unknown_query_response.content

    outsider, outsider_token = bootstrap_plain_user(username='code-snapshot-browser-outsider')
    _grant_permissions(outsider, permissions)
    denied_response = get_with_token(
        Client(),
        f'/api/plugins/training-core/code-snapshots/{snapshot_id}/files',
        token=outsider_token,
    )
    assert denied_response.status_code == 403, denied_response.content


@pytest.mark.django_db(transaction=True)
def test_code_delivery_project_id_variants_and_invalid_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """project_id 非 UUID 输入必须 400 而非 500；规范小写连字符 UUID 可用。"""
    owner, owner_token = bootstrap_plain_user(username='code-delivery-http-variants')
    _grant_permissions(
        owner,
        (
            'plugin.training-core.project.read',
            'plugin.training-core.project.admin',
            'plugin.training-core.job.submit',
        ),
    )
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_CodeDeliveryStoragePlugin()))
    plugin.ctx.cache = plugin.cache_host.context().cache
    service = _runtime_code_delivery_service()
    monkeypatch.setattr(service, '_get_plugin', lambda: plugin)

    canonical = str(project.id)
    for path in ('/api/plugins/training-core/code-repositories', '/api/plugins/training-core/code-snapshots'):
        unknown = get_with_token(Client(), f'{path}?project_id={canonical}&unknown=1', token=owner_token)
        duplicate = get_with_token(Client(), f'{path}?project_id={canonical}&project_id={canonical}', token=owner_token)
        assert unknown.status_code == 400
        assert unknown.json()['code'] == 'training.unknown_fields'
        assert duplicate.status_code == 400
        assert duplicate.json()['code'] == 'training.validation_error'
    # 契约：路由 project_id 只接受规范小写连字符 UUID（大写变体被拒绝属既有契约，
    # 非本轮变更）；无连字符形态被 400 拒绝（本轮变更：不再 500）。
    for formatted in (canonical, str(uuid.UUID(canonical)).upper()):
        repository_response = get_with_token(
            Client(),
            f'/api/plugins/training-core/code-repositories?project_id={formatted}',
            token=owner_token,
        )
        expected = 200 if formatted == canonical else 400
        assert repository_response.status_code == expected, (formatted, repository_response.content)
    compact = canonical.replace('-', '')
    for path in ('/api/plugins/training-core/code-repositories', '/api/plugins/training-core/code-snapshots'):
        compact_response = get_with_token(
            Client(),
            f'{path}?project_id={compact}',
            token=owner_token,
        )
        assert compact_response.status_code == 400, (path, compact_response.content)
        assert compact_response.json()['code'] == 'training.validation_error'

    for response in (
        get_with_token(
            Client(),
            '/api/plugins/training-core/code-repositories?project_id=zzzz',
            token=owner_token,
        ),
        get_with_token(
            Client(),
            '/api/plugins/training-core/code-snapshots?project_id=zzzz',
            token=owner_token,
        ),
        post_json(
            Client(),
            '/api/plugins/training-core/code-uploads',
            {'project_id': 'zzzz', 'source_filename': 'v.tar.gz', 'size_bytes': 17},
            token=owner_token,
        ),
    ):
        assert response.status_code == 400, response.content
        assert response.json()['status'] == 0
        assert response.json()['code'] == 'training.validation_error'


@pytest.mark.django_db(transaction=True)
def test_code_snapshot_files_route_accepts_unhyphenated_snapshot_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """文件树路由必须接受规范连字符快照 id，非 UUID 路径由路由层 404 拦截。"""
    owner, owner_token = bootstrap_plain_user(username='code-snapshot-browser-unhyphenated')
    _grant_permissions(owner, ('plugin.training-core.project.read',))
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_CodeDeliveryStoragePlugin()))
    plugin.ctx.cache = plugin.cache_host.context().cache
    code_delivery = _runtime_code_delivery_service()
    monkeypatch.setattr(code_delivery, '_get_plugin', lambda: plugin)
    output = io.BytesIO()
    with zipfile.ZipFile(output, mode='w', compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('src/train.py', "print('http')\n")
    payload = output.getvalue()
    snapshot_id = uuid.uuid4()
    object_key = f'code-snapshots/{project.id}/{snapshot_id}/source.zip'
    F.get_model('CodeSnapshot').objects.create(
        id=snapshot_id,
        project_id=project.id,
        repository_id=None,
        upload_package_id=None,
        source_kind='git',
        commit_sha='c' * 40,
        content_hash=hashlib.sha256(payload).hexdigest(),
        object_key=object_key,
        size_bytes=len(payload),
        branch='main',
        ref='main',
        archive_format='zip',
        status='ready',
        error_message='',
        created_by_id=owner.id,
    )
    plugin.objects[object_key] = payload

    browser_cache = importlib.import_module('plugins.training-core.backend.services.code_snapshot_browser_cache')
    browser_cache.build_snapshot_browser_cache(str(snapshot_id))
    unhyphenated_response = get_with_token(
        Client(),
        f"/api/plugins/training-core/code-snapshots/{str(snapshot_id).replace('-', '')}/files",
        token=owner_token,
    )
    assert unhyphenated_response.status_code == 404, unhyphenated_response.content

    canonical_response = get_with_token(
        Client(),
        f'/api/plugins/training-core/code-snapshots/{snapshot_id}/files',
        token=owner_token,
    )
    assert canonical_response.status_code == 200, canonical_response.content
    assert canonical_response.json()['data']['entries'][0]['path'] == 'src'

    uppercase_response = get_with_token(
        Client(),
        f'/api/plugins/training-core/code-snapshots/{str(uuid.UUID(str(snapshot_id).replace("-", ""))).upper()}/files',
        token=owner_token,
    )
    assert uppercase_response.status_code == 200, uppercase_response.content
    assert uppercase_response.json()['data']['entries'][0]['path'] == 'src'

    # 非 UUID 路径不匹配路由 converter，由宿主统一返回 routeNotFound 404（契约即路由层拦截）。
    invalid_response = get_with_token(
        Client(),
        '/api/plugins/training-core/code-snapshots/not-a-uuid/files',
        token=owner_token,
    )
    assert invalid_response.status_code == 404, invalid_response.content
