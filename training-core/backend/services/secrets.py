"""Project Secret service entry points."""

from __future__ import annotations

import hashlib
from typing import Mapping

from ..dtos import ActorContext
from ..exceptions import ValidationError
from .workers_live_v3 import project_secret_service_v3


_UNSET = object()


def _validate_value(value: str) -> None:
    if type(value) is not str or not value or len(value) > 65536:
        raise ValidationError('Secret 值必须非空且不超过 64 KiB')
    try:
        size = len(value.encode('utf-8'))
    except UnicodeEncodeError as exc:
        raise ValidationError('Secret 值必须是有效 UTF-8') from exc
    if size > 65536:
        raise ValidationError('Secret 值不能超过 64 KiB UTF-8 字节')


def _resolve_plugin():
    from .. import _get_plugin

    return _get_plugin()


def _service():
    return project_secret_service_v3(_resolve_plugin())


def _idempotency_key(kind: str, *values: object) -> str:
    digest = hashlib.sha256(
        "\x1f".join(str(value) for value in values).encode("utf-8")
    ).hexdigest()
    return f"{kind}:{digest}"


def list_secrets(
    actor: ActorContext, project_id: str, *, include_revoked: bool = False,
) -> dict[str, object]:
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
    _validate_value(value)
    key = str(idempotency_key or "").strip() or _idempotency_key(
        "secret-rotate", actor.user_id, project_id, secret_id, value, expires_at,
    )
    kwargs: dict[str, object] = {"value": value, "idempotency_key": key}
    if expires_at is not _UNSET:
        kwargs["expires_at"] = expires_at
    return _service().rotate(actor, str(project_id), str(secret_id), **kwargs)


def delete_secret(actor: ActorContext, project_id: str, secret_id: str) -> dict[str, object]:
    return _service().delete(actor, str(project_id), str(secret_id))


def validate_secret_refs(
    actor: ActorContext, project_id: str, secret_refs,
) -> tuple[str, ...]:
    return _service().validate_refs(actor, str(project_id), tuple(secret_refs or ()))


def validate_secret_bindings(
    actor: ActorContext, project_id: str, secret_bindings: object,
) -> tuple[dict[str, str], ...]:
    return _service().validate_bindings(actor, str(project_id), secret_bindings)


def create_runtime_secret(
    *,
    project_id: str,
    name: str,
    value: str,
    expires_at: object,
    actor_user_id: int,
) -> str:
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
    _service().delete_runtime(
        project_id=str(project_id), name=name, actor_user_id=int(actor_user_id),
    )


def resolve_runtime_secret_value(*, project_id: str, name: str) -> str:
    return _service().resolve_runtime_value(project_id=str(project_id), name=name)


def reject_sensitive_env_vars(env_vars: Mapping[str, object]) -> None:
    from .project_secrets_v3 import ProjectSecretV3Service

    ProjectSecretV3Service.reject_sensitive_env_vars(env_vars)


def resolve_job_secrets_for_runner(job_id: str, *, caller_plugin_id: str) -> dict[str, object]:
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
