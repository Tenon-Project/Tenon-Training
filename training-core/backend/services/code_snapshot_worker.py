"""Public code-snapshot worker entrypoint backed by the API-v2 implementation."""

from __future__ import annotations

from collections.abc import Mapping

from .. import _get_plugin
from .code_snapshot_worker_v3 import CODE_SNAPSHOT_MATERIALIZE_TASK_TYPE
from .workers_live_v3 import code_snapshot_materialize_handler_v3


def materialize_code_snapshot(payload: Mapping[str, object]) -> dict[str, object]:
    snapshot_id = str(payload.get("snapshot_id") or "").strip()
    if not snapshot_id:
        return {"status": "failed", "error_message": "缺少 snapshot_id"}
    plugin = _get_plugin()
    if plugin is None:
        return {
            "status": "failed",
            "error_message": "training-core plugin instance is not available",
        }
    return code_snapshot_materialize_handler_v3(plugin, payload)


__all__ = ("CODE_SNAPSHOT_MATERIALIZE_TASK_TYPE", "materialize_code_snapshot")
