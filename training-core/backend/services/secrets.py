"""项目 Secret 管理服务入口（创建、更新、轮换、删除与运行时解析）。"""

from __future__ import annotations

import hashlib
from typing import Mapping

from ..dtos import ActorContext
from ..exceptions import ValidationError
from .workers_live_v3 import project_secret_service_v3


_UNSET = object()


def _validate_value(value: str) -> None:
    """校验 Secret 值：非空、有效 UTF-8 且不超过 64 KiB。

    Args:
        value: 待校验的 Secret 值。

    Raises:
        ValidationError: 值非法或超限时抛出。
    """
    if type(value) is not str or not value or len(value) > 65536:
        raise ValidationError('Secret 值必须非空且不超过 64 KiB')
    try:
        size = len(value.encode('utf-8'))
    except UnicodeEncodeError as exc:
        raise ValidationError('Secret 值必须是有效 UTF-8') from exc
    if size > 65536:
        raise ValidationError('Secret 值不能超过 64 KiB UTF-8 字节')


def _resolve_plugin():
    """获取 training-core 插件实例（可能为 None）。"""
    from .. import _get_plugin

    return _get_plugin()


def _service():
    """构造 SDK V3 项目 Secret 服务实例。"""
    return project_secret_service_v3(_resolve_plugin())


def _idempotency_key(kind: str, *values: object) -> str:
    """按字段值拼接摘要，生成确定性幂等键。"""
    digest = hashlib.sha256(
        "\x1f".join(str(value) for value in values).encode("utf-8")
    ).hexdigest()
    return f"{kind}:{digest}"


def list_secrets(
    actor: ActorContext, project_id: str, *, include_revoked: bool = False,
) -> dict[str, object]:
    """列出项目 Secret（可选包含已吊销项）。"""
    return _service().list(actor, str(project_id), include_revoked=include_revoked)


def create_secret(
    actor: ActorContext,
    project_id: str,
    *,
    name: str,
    value: str,
    description: str = "",
    metadata: dict | None = None,
    expires_at=None,
    idempotency_key: str = "",
) -> dict[str, object]:
    """创建项目 Secret；缺省幂等键时按用户、项目、名称与值生成。

    Args:
        actor: 操作者上下文。
        project_id: 项目 id。
        name: Secret 名称。
        value: Secret 值。
        description: 描述。
        metadata: 元数据。
        expires_at: 过期时间。
        idempotency_key: 幂等键。

    Returns:
        创建结果字典。

    Raises:
        ValidationError: 值非法时抛出。
    """
    _validate_value(value)
    key = str(idempotency_key or "").strip() or _idempotency_key(
        "secret-create", actor.user_id, project_id, name, value, expires_at,
    )
    return _service().create(
        actor,
        str(project_id),
        name=name,
        value=value,
        description=description,
        metadata=metadata,
        expires_at=expires_at,
        idempotency_key=key,
    )


def update_secret(
    actor: ActorContext,
    project_id: str,
    secret_id: str,
    *,
    description: str | None = None,
    metadata: dict | None = None,
    expires_at=_UNSET,
) -> dict[str, object]:
    """更新 Secret 元数据（描述、metadata、过期时间；未显式传入的字段不改动）。

    Args:
        actor: 操作者上下文。
        project_id: 项目 id。
        secret_id: Secret id。
        description: 新描述。
        metadata: 新元数据。
        expires_at: 新过期时间（_UNSET 表示不修改）。

    Returns:
        更新结果字典。
    """
    kwargs: dict[str, object] = {"description": description, "metadata": metadata}
    if expires_at is not _UNSET:
        kwargs["expires_at"] = expires_at
    return _service().update_metadata(actor, str(project_id), str(secret_id), **kwargs)


def rotate_secret(
    actor: ActorContext,
    project_id: str,
    secret_id: str,
    *,
    value: str,
    expires_at=_UNSET,
    idempotency_key: str = "",
) -> dict[str, object]:
    """轮换 Secret 值；缺省幂等键时按用户、项目、Secret 与新值生成。

    Args:
        actor: 操作者上下文。
        project_id: 项目 id。
        secret_id: Secret id。
        value: 新值。
        expires_at: 新过期时间（_UNSET 表示不修改）。
        idempotency_key: 幂等键。

    Returns:
        轮换结果字典。

    Raises:
        ValidationError: 值非法时抛出。
    """
    _validate_value(value)
    key = str(idempotency_key or "").strip() or _idempotency_key(
        "secret-rotate", actor.user_id, project_id, secret_id, value, expires_at,
    )
    kwargs: dict[str, object] = {"value": value, "idempotency_key": key}
    if expires_at is not _UNSET:
        kwargs["expires_at"] = expires_at
    return _service().rotate(actor, str(project_id), str(secret_id), **kwargs)


def delete_secret(actor: ActorContext, project_id: str, secret_id: str) -> dict[str, object]:
    """删除项目 Secret。"""
    return _service().delete(actor, str(project_id), str(secret_id))


def validate_secret_refs(
    actor: ActorContext, project_id: str, secret_refs,
) -> tuple[str, ...]:
    """校验 Secret 引用列表的合法性并返回规范化结果。"""
    return _service().validate_refs(actor, str(project_id), tuple(secret_refs or ()))


def validate_secret_bindings(
    actor: ActorContext, project_id: str, secret_bindings: object,
) -> tuple[dict[str, str], ...]:
    """校验 Secret 绑定列表（名称到值的映射）的合法性。"""
    return _service().validate_bindings(actor, str(project_id), secret_bindings)


def create_runtime_secret(
    *,
    project_id: str,
    name: str,
    value: str,
    expires_at: object,
    actor_user_id: int,
) -> str:
    """创建运行时 Secret（供任务执行期使用），返回 Secret id。

    Args:
        project_id: 项目 id。
        name: Secret 名称。
        value: Secret 值。
        expires_at: 过期时间。
        actor_user_id: 操作者用户 id。

    Returns:
        创建的运行时 Secret id。

    Raises:
        ValidationError: 值非法时抛出。
    """
    _validate_value(value)
    return _service().create_runtime(
        project_id=str(project_id),
        name=name,
        value=value,
        expires_at=expires_at,
        actor_user_id=int(actor_user_id),
        idempotency_key=_idempotency_key(
            "runtime-secret", project_id, name, value, expires_at,
        ),
    )


def delete_runtime_secret(*, project_id: str, name: str, actor_user_id: int) -> None:
    """删除运行时 Secret。"""
    _service().delete_runtime(
        project_id=str(project_id), name=name, actor_user_id=int(actor_user_id),
    )


def resolve_runtime_secret_value(*, project_id: str, name: str) -> str:
    """解析运行时 Secret 的明文值（仅限受信的 runner 调用链）。"""
    return _service().resolve_runtime_value(project_id=str(project_id), name=name)


def reject_sensitive_env_vars(env_vars: Mapping[str, object]) -> None:
    """拒绝把敏感信息放入环境变量（委托 ProjectSecretV3Service 校验）。"""
    from .project_secrets_v3 import ProjectSecretV3Service

    ProjectSecretV3Service.reject_sensitive_env_vars(env_vars)


def resolve_job_secrets_for_runner(job_id: str, *, caller_plugin_id: str) -> dict[str, object]:
    """为 runner 解析任务所需的全部 Secret（校验调用方插件身份）。"""
    return _service().resolve_for_job(str(job_id), caller_plugin_id=caller_plugin_id)


__all__ = (
    "create_secret",
    "create_runtime_secret",
    "delete_secret",
    "delete_runtime_secret",
    "list_secrets",
    "reject_sensitive_env_vars",
    "resolve_job_secrets_for_runner",
    "resolve_runtime_secret_value",
    "rotate_secret",
    "update_secret",
    "validate_secret_bindings",
    "validate_secret_refs",
)
