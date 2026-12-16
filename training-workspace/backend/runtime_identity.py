"""Translate Workspace-owned runtime identities at the plugin boundary."""

from __future__ import annotations

from collections.abc import Mapping


def to_host_runtime_identity(value: object) -> object:
    """Translate plugin-owned identity fields without importing host DTOs."""
    if not isinstance(value, Mapping):
        return value

    result = dict(value)
    if "workspace_id" in result:
        if "resource_id" in result:
            raise ValueError("duplicate Workspace resource identity")
        result["resource_id"] = result.pop("workspace_id")

    for field in ("volume_ref", "recovery_ref"):
        reference = result.get(field)
        if isinstance(reference, str):
            result[field] = reference.replace(
                "workspace-volume://",
                "resource-volume://",
            ).replace(
                "workspace-recovery://",
                "resource-recovery://",
            )

    secret_ref = result.get("secret_ref")
    if isinstance(secret_ref, str) and secret_ref.startswith("workspace-secret://"):
        result["secret_ref"] = secret_ref.replace(
            "workspace-secret://",
            "plugin-secret://training-workspace/",
            1,
        )

    for field, nested in tuple(result.items()):
        if isinstance(nested, Mapping):
            result[field] = to_host_runtime_identity(nested)
        elif isinstance(nested, (list, tuple)):
            result[field] = [
                to_host_runtime_identity(item) if isinstance(item, Mapping) else item
                for item in nested
            ]
    return result


_HOST_VOLUME_PREFIX = "resource-volume://"
_HOST_RECOVERY_PREFIX = "resource-recovery://"
_HOST_SECRET_PREFIX = "plugin-secret://training-workspace/"
_WORKSPACE_VOLUME_PREFIX = "workspace-volume://"
_WORKSPACE_RECOVERY_PREFIX = "workspace-recovery://"
_WORKSPACE_SECRET_PREFIX = "workspace-secret://"


def to_workspace_runtime_identity(value: object) -> object:
    """Translate host-owned identity fields back to plugin-owned fields.

    作为 to_host_runtime_identity 的逆，把 host 返回的 resource_id /
    resource-volume:// / resource-recovery:// / plugin-secret://training-workspace/
    还原为插件侧的 workspace_id / workspace-volume:// / workspace-recovery:// /
    workspace-secret://，与请求方向保持对称。
    """
    if not isinstance(value, Mapping):
        return value

    result = dict(value)
    if "resource_id" in result:
        if "workspace_id" in result:
            raise ValueError("duplicate Workspace resource identity")
        result["workspace_id"] = result.pop("resource_id")

    for field in ("volume_ref", "recovery_ref"):
        reference = result.get(field)
        if isinstance(reference, str):
            result[field] = reference.replace(
                _HOST_VOLUME_PREFIX,
                _WORKSPACE_VOLUME_PREFIX,
            ).replace(
                _HOST_RECOVERY_PREFIX,
                _WORKSPACE_RECOVERY_PREFIX,
            )

    secret_ref = result.get("secret_ref")
    if isinstance(secret_ref, str) and secret_ref.startswith(_HOST_SECRET_PREFIX):
        result["secret_ref"] = _WORKSPACE_SECRET_PREFIX + secret_ref[
            len(_HOST_SECRET_PREFIX):
        ]

    for field, nested in tuple(result.items()):
        if isinstance(nested, Mapping):
            result[field] = to_workspace_runtime_identity(nested)
        elif isinstance(nested, (list, tuple)):
            result[field] = [
                to_workspace_runtime_identity(item) if isinstance(item, Mapping) else item
                for item in nested
            ]
    return result


__all__ = ["to_host_runtime_identity", "to_workspace_runtime_identity"]
