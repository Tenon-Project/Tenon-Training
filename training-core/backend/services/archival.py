"""Declared-data experiment archive worker entry points."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Optional

from src.plugin_sdk import Log
from src.plugin_sdk.events import PluginEvent

from ..exceptions import NotFound, ValidationError
from .archival_v3 import ARCHIVE_TASK_TYPE, enqueue_archive_on_settled
from .workers_live_v3 import archive_job_handler_v3


ARCHIVE_KEY_PREFIX = "archives"


def _resolve_plugin():
    from .. import _get_plugin

    return _get_plugin()


def _sdk_storage(plugin):
    context = plugin.ctx
    storage = context.object_storage if context is not None else None
    if storage is None:
        raise RuntimeError("training-core plugin context does not expose object_storage")
    return storage


def _retention_days() -> Optional[int]:
    from .. import get_manifest_storage_retention_days

    return get_manifest_storage_retention_days(default=None)


def archive_job(
    *,
    job_id: str,
    experiment_id: Optional[str] = None,
    project_id: Optional[str] = None,
) -> dict[str, object]:
    plugin = _resolve_plugin()
    if plugin is None:
        return {
            "archived": False,
            "reason": "plugin_unavailable",
            "job_id": str(job_id or ""),
            "retryable": True,
        }
    try:
        return archive_job_handler_v3(plugin, {
            "job_id": str(job_id or ""),
            "experiment_id": str(experiment_id or ""),
            "project_id": str(project_id or ""),
        })
    except NotFound:
        return {
            "archived": False,
            "reason": "job_not_found",
            "job_id": str(job_id or ""),
        }
    except ValidationError as exc:
        return {
            "archived": False,
            "reason": exc.code,
            "job_id": str(job_id or ""),
            "error_message": str(exc),
        }


def archive_job_handler(payload: Mapping[str, object]) -> dict[str, object]:
    if not isinstance(payload, Mapping):
        return {"archived": False, "reason": "invalid_payload"}
    values = dict(payload)
    unknown = set(values) - {"job_id", "experiment_id", "project_id"}
    if unknown:
        return {
            "archived": False,
            "reason": "unknown_fields",
            "fields": sorted(unknown),
        }
    job_id = str(values.get("job_id") or "").strip()
    if not job_id:
        return {"archived": False, "reason": "missing_job_id"}
    return archive_job(
        job_id=job_id,
        experiment_id=str(values.get("experiment_id") or "") or None,
        project_id=str(values.get("project_id") or "") or None,
    )


def on_job_settled(event_data: object) -> None:
    if isinstance(event_data, Mapping):
        payload = dict(event_data)
    elif type(event_data) is PluginEvent and isinstance(event_data.data, Mapping):
        payload = dict(event_data.data)
    else:
        return
    plugin = _resolve_plugin()
    if plugin is None:
        return
    try:
        enqueue_archive_on_settled(payload, plugin.host_enqueue_task)
    except Exception as exc:
        Log.warning(f"[training-core] archival enqueue failed: {exc}")


__all__ = (
    "ARCHIVE_KEY_PREFIX",
    "ARCHIVE_TASK_TYPE",
    "archive_job",
    "archive_job_handler",
    "on_job_settled",
)
