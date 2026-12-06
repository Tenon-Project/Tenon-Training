"""Shared helpers for training-core security tests.

Both `test_drf_pipeline.py` and `test_security_boundaries.py` import these
to drive HTTP requests through the real Django+DRF+plugin-router pipeline
(rather than calling view functions directly with `RequestFactory`, which
bypasses middleware and consumed-stream semantics — see RawPostDataException
regression history).
"""
from __future__ import annotations

import json
import secrets
import uuid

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
from src.util.jwtUtils import generate_access_token


def grant_permissions(
    user: User,
    permissions: tuple[str, ...],
    *,
    role_key: str | None = None,
) -> None:
    """为安全测试用户授予指定插件权限并清理权限缓存。"""
    resolved_role_key = role_key or f'training-security-role-{user.id}'
    role, _ = PermissionGroup.objects.get_or_create(
        key=resolved_role_key,
        defaults={
            'name': resolved_role_key,
            'builtin': False,
            'disable': False,
        },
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
    # 沙箱环境无 Redis 时缓存后端不可用；权限缓存失效在此环境下本身无效
    # （缓存不可能持有数据），按 best-effort 处理，不阻断测试 bootstrap。
    try:
        invalidate_user_permissions(user.id)
        cache.delete(f'user_permissions:{user.id}')
    except Exception:
        pass


def _create_user(username: str) -> User:
    # User.passwordSalt has a UNIQUE constraint and no default; tests that
    # bootstrap multiple users in the same DB transaction must give each a
    # distinct salt or the second create raises IntegrityError.
    user, _ = User.objects.get_or_create(
        userName=username,
        defaults={'password': 'x', 'passwordSalt': secrets.token_hex(16)},
    )
    try:
        from src.apps.auth.service import invalidate
        invalidate(user.id)
    except Exception:
        pass
    return user


def bootstrap_super_admin(username: str):
    """创建超级管理员用户并赋予 'all' 权限。

    authz 中 `is_superuser` 由 "all" in perms 判定（apps.core.contracts.auth），
    所以 super_admin 角色必须显式绑定 'all' 权限码，否则其 token 会被普通权限
    校验拒绝（安全测试与 DRF 流程测试依赖此角色能通过任意 plugin 权限）。
    """
    from src.apps.permission_manager.models import (
        GroupPermissionNode,
        PermissionCode,
        PermissionGroup,
        UserGroupMembership,
    )

    # 确保 'all' 权限码存在（生产由启动同步 / permission_seed_service 注入，
    # 测试事务库可能为空）。
    all_perm, _ = PermissionCode.objects.get_or_create(
        code='all',
        defaults={'module_id': 'core', 'risk_level': 'critical'},
    )

    role, _ = PermissionGroup.objects.get_or_create(
        key='super_admin',
        defaults={'name': 'super_admin', 'builtin': True, 'disable': False},
    )
    if role.disable:
        role.disable = False
        role.save(update_fields=['disable'])

    # 绑定 'all' 权限到 super_admin 角色（幂等）。
    GroupPermissionNode.objects.get_or_create(
        group=role,
        node=all_perm.code,
        defaults={'value': True},
    )

    user = _create_user(username)
    UserGroupMembership.objects.get_or_create(user=user, group=role)

    # 清除该用户的权限缓存，确保上面对角色的改动被后续 authz 读取到。
    try:
        from django.core.cache import cache
        from src.apps.auth.service import CACHE_PREFIX
        cache.delete(f"{CACHE_PREFIX}:{user.id}")
    except Exception:
        pass

    token = generate_access_token(user.id, user.userName)
    _ensure_unlimited_training_pool(user.id)
    return user, token


def _ensure_unlimited_training_pool(user_id: int) -> None:
    """为真实 DRF pipeline 测试显式准备预算来源。

    生产代码中用户池自动创建默认为 0 额度，这是 fail-closed 安全语义。
    这些测试关注 DRF/插件路由/Decimal/Raw body 流程，不应被预算不足挡住。
    """
    import training_core_test_factories as F
    try:
        F.make_user_pool(user_id=user_id, total=None)
    except Exception:
        pass


def bootstrap_plain_user(username: str):
    user = _create_user(username)
    token = generate_access_token(user.id, user.userName)
    return user, token


def post_json(client: Client, path: str, payload: dict, *, token=None):
    headers = {}
    if token is not None:
        headers['HTTP_AUTHORIZATION'] = f'Bearer {token}'
    return client.post(
        path,
        data=json.dumps(payload),
        content_type='application/json',
        **headers,
    )


def get_with_token(client: Client, path: str, *, token=None):
    headers = {}
    if token is not None:
        headers['HTTP_AUTHORIZATION'] = f'Bearer {token}'
    return client.get(path, **headers)


def stub_workspace_runtime_secret(monkeypatch: object, workspace_service: object) -> None:
    """为安全测试替换宿主 Secret 写入，同时保留真实插件元数据校验。"""
    import training_core_test_factories as F
    credentials: dict[str, str] = {}
    from backend.services import secrets as secret_service
    from src.apps.plugin.core.port_adapters import SecretPortAdapter
    from src.apps.plugin.ports.secrets import SecretResolveResult

    def create_runtime_secret_metadata(**kwargs: object) -> str:
        """创建不含明文的工作区 Secret 元数据。"""
        workspace_id = str(kwargs['workspace_id'])
        name = f"workspace-{workspace_id.replace('-', '')}-credential"
        credentials[name] = str(kwargs['value'])
        TrainingProjectSecret = F.get_model('TrainingProjectSecret')
        TrainingProjectSecret.objects.create(
            id=uuid.uuid4(),
            project_id=str(kwargs['project_id']),
            name=name,
            description='security test runtime credential',
            host_secret_ref=f'secret://{name}',
            masked_value='***',
            metadata_json={'managed_by': 'security-test'},
            expires_at=None,
            revoked_at=None,
            last_used_at=None,
            created_by_id=int(kwargs['actor_user_id']),
            updated_by_id=int(kwargs['actor_user_id']),
        )
        return name

    def resolve_runtime_credential(row: object) -> str:
        """返回仅存在测试进程内存中的运行时凭据。"""
        workspace_id = str(getattr(row, 'id'))
        return credentials[f"workspace-{workspace_id.replace('-', '')}-credential"]

    def resolve_runtime_secret_value(*, project_id: str, name: str) -> str:
        """模拟宿主 SecretPort 的运行时解析结果。"""
        del project_id
        return credentials[name]

    def resolve_host_secret(
        _adapter: object,
        request: object,
    ) -> SecretResolveResult:
        """在插件模块重载后仍从稳定宿主适配器返回测试凭据。"""
        key = str(getattr(request, 'key'))
        plugin_id = str(getattr(request, 'plugin_id'))
        namespace = str(getattr(request, 'namespace'))
        return SecretResolveResult(
            plugin_id=plugin_id,
            namespace=namespace,
            key=key,
            secret_ref=f'plugin-secret://{plugin_id}/{namespace}/{key}',
            value=credentials[key],
            key_version=1,
            claim_id="00000000-0000-0000-0000-000000000001",
        )

    setattr_method = getattr(monkeypatch, 'setattr')
    setattr_method(
        workspace_service,
        '_create_workspace_runtime_secret',
        create_runtime_secret_metadata,
    )
    setattr_method(
        workspace_service,
        '_resolve_workspace_runtime_credential',
        resolve_runtime_credential,
    )
    setattr_method(
        secret_service,
        'resolve_runtime_secret_value',
        resolve_runtime_secret_value,
    )
    setattr_method(SecretPortAdapter, 'resolve', resolve_host_secret)
