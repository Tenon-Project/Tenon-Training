from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar

from src.plugin_sdk.errors import (
    PluginConflictError,
    PluginNotFoundError,
    PluginPermissionError,
    PluginQuotaError,
    PluginUnavailableError,
    PluginValidationError,
)

from ..exceptions import (
    Conflict,
    Forbidden,
    InsufficientProjectQuota,
    InsufficientUserQuota,
    NotFound,
    StorageQuotaUnconfigured,
    UpstreamUnavailable,
    ValidationError,
)


_T = TypeVar("_T")


def call_storage_plugin_api(operation: str, callback: Callable[[], _T]) -> _T:
    """Expose only stable SDK errors across the plugin sandbox boundary."""

    try:
        return callback()
    except StorageQuotaUnconfigured as error:
        raise PluginUnavailableError(
            'Training storage quota is not configured',
            code='TRAINING_STORAGE_QUOTA_UNCONFIGURED', retryable=False,
        ) from error
    except UpstreamUnavailable as error:
        raise PluginUnavailableError(
            f"training storage {operation} is unavailable"
        ) from error
    except (InsufficientProjectQuota, InsufficientUserQuota) as error:
        raise PluginQuotaError(
            f"training storage {operation} exceeds quota"
        ) from error
    except NotFound as error:
        raise PluginNotFoundError(
            f"training storage {operation} resource was not found"
        ) from error
    except Forbidden as error:
        raise PluginPermissionError(
            f"training storage {operation} was denied"
        ) from error
    except ValidationError as error:
        raise PluginValidationError(
            f"training storage {operation} request is invalid"
        ) from error
    except Conflict as error:
        raise PluginConflictError(
            f"training storage {operation} conflicts with current state"
        ) from error


__all__ = ["call_storage_plugin_api"]
