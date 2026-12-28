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


class _CodeDeliveryStoragePlugin:
    """记录真实 HTTP 路由调用的受控对象存储与队列端口替身。"""

    def __init__(self) -> None:
        """初始化待执行任务记录与内存对象存储。"""
        self.enqueued: list[tuple[str, str, dict[str, object], str]] = []
        self.objects: dict[str, bytes] = {}

    def host_storage_read(self, key: str, *, max_bytes: int | None = None) -> bytes:
        """按对象键读取内存中的对象内容，超过读取上限时报错。

        Args:
            key: 对象存储键。
            max_bytes: 允许的最大读取字节数，None 表示不限。

        Returns:
            对象的字节内容。

        Raises:
            ValueError: 对象长度超过 ``max_bytes``。
        """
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
def test_internal_code_copy_has_no_public_routes():
    """内部代码拷贝能力不对外暴露路由，猜测路径一律 404。"""
    owner, token = bootstrap_plain_user(username='code-internal-only')
    _grant_permissions(owner, ('plugin.training-core.project.read', 'plugin.training-core.job.submit'))
    client = Client()
    key = str(uuid.uuid4())
    for path in ('code-snapshots', f'code-snapshots/{key}/files'):
        response = get_with_token(client, '/api/plugins/training-core/' + path, token=token)
        assert response.status_code == 404
    for path in ('code-uploads', f'code-uploads/{key}/complete',
                 f'code-repositories/{key}/snapshot', f'code-repositories/{key}/commit-snapshot'):
        response = post_json(client, '/api/plugins/training-core/' + path, {}, token=token)
        assert response.status_code == 404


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
    service = _runtime_code_delivery_service()
    monkeypatch.setattr(service, '_get_plugin', lambda: plugin)

    canonical = str(project.id)
    for path in ('/api/plugins/training-core/code-repositories',):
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
    for path in ('/api/plugins/training-core/code-repositories',):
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
    ):
        assert response.status_code == 400, response.content
        assert response.json()['status'] == 0
        assert response.json()['code'] == 'training.validation_error'
