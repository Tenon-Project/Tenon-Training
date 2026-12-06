"""Declared-data training job reconciler entry point."""

from __future__ import annotations

from collections.abc import Mapping

from src.plugin_sdk.time import system_now

from .workers_live_v3 import reconcile_job_states_handler_v3


def _plugin():
    from .. import _get_plugin

    value = _get_plugin()
    if value is None:
        raise RuntimeError("training-core 插件实例不可用")
    return value


def _default_has_runner_for_kind(kind: str) -> bool:
    return bool(_plugin().host_resolve_runner(str(kind)))


_has_runner_for_kind = _default_has_runner_for_kind


def reconcile_job_states_handler(payload: Mapping[str, object]) -> dict[str, int]:
    return reconcile_job_states_handler_v3(
        _plugin(),
        payload,
        has_runner=_has_runner_for_kind,
    )


__all__ = (
    "_has_runner_for_kind",
    "reconcile_job_states_handler",
    "system_now",
)
