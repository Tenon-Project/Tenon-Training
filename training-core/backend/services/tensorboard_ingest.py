"""Declared-data TensorBoard event ingestion entry points."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone

from src.plugin_sdk.time import system_now

from .tensorboard_ingest_v3 import TENSORBOARD_EVENT_PARSE_TASK_TYPE
from .workers_live_v3 import tensorboard_ingest_service_v3


def _plugin():
    from .. import _get_plugin

    value = _get_plugin()
    if value is None:
        raise RuntimeError("training-core 插件实例不可用")
    return value


def _wall_time_to_aware(wall_time: float) -> datetime:
    return datetime.fromtimestamp(float(wall_time), tz=timezone.utc)


def _now() -> datetime:
    return system_now()


def parse_event_file(event_file_id: str) -> dict[str, object]:
    return tensorboard_ingest_service_v3(_plugin()).parse_file(
        str(event_file_id),
        now=system_now(),
    )


def scan_pending_event_files(
    payload: Mapping[str, object] | None = None,
) -> dict[str, int]:
    return tensorboard_ingest_service_v3(_plugin()).scan(
        dict(payload or {}),
        now=system_now(),
    )


def tensorboard_event_parse_handler(payload: Mapping[str, object]) -> dict[str, int]:
    return scan_pending_event_files(payload)


def register_event_file(
    *,
    job_id: str,
    project_id: str,
    object_key: str,
    run_id: str | None = None,
    attempt_id: str | None = None,
    node_uuid: str = "",
    rank: int = 0,
    size_bytes: int = 0,
    sha256: str = "",
    uploaded_at: datetime | None = None,
) -> dict[str, object]:
    return tensorboard_ingest_service_v3(_plugin()).register(
        job_id=str(job_id),
        project_id=str(project_id),
        object_key=str(object_key),
        run_id=str(run_id) if run_id else None,
        attempt_id=str(attempt_id) if attempt_id else None,
        node_uuid=str(node_uuid),
        rank=rank,
        size_bytes=size_bytes,
        sha256=str(sha256),
        uploaded_at=uploaded_at,
        now=system_now(),
    )


__all__ = (
    "TENSORBOARD_EVENT_PARSE_TASK_TYPE",
    "parse_event_file",
    "register_event_file",
    "scan_pending_event_files",
    "tensorboard_event_parse_handler",
)
