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


__all__ = ["to_host_runtime_identity"]
