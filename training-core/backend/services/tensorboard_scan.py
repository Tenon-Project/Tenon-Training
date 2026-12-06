"""Bounded TensorBoard event-file scan through declared plugin data."""

from __future__ import annotations

import shlex
from collections.abc import Mapping

from src.plugin_sdk import Log
from src.plugin_sdk.command import ActorContext
from src.plugin_sdk.runtime import get_plugin

from ..repositories.tensorboard_scan import TensorBoardScanJob, TensorBoardScanRepository


_TB_MARKER_PREFIX = "/tmp/tb_marker_"
_TB_LOGS_DIR = "/workspace/tb-logs"
_TB_EVENTS_KEY_PREFIX = "tb-events"


def _marker_path(job_id: str) -> str:
    safe_id = "".join(character for character in str(job_id) if character.isalnum() or character in "-_.")
    return f"{_TB_MARKER_PREFIX}{safe_id}"


def _get_actor_context(job: TensorBoardScanJob) -> ActorContext:
    if type(job) is not TensorBoardScanJob:
        raise TypeError("job must be exact TensorBoardScanJob")
    return ActorContext(user_id=job.submitted_by_user_id, is_superuser=False)


class TensorBoardScanService:
    __slots__ = ("_repository", "_plugin")

    def __init__(self, repository: TensorBoardScanRepository, plugin) -> None:
        if type(repository) is not TensorBoardScanRepository:
            raise TypeError("repository must be exact TensorBoardScanRepository")
        self._repository = repository
        self._plugin = plugin

    def scan(self, payload: object) -> dict[str, int]:
        if not isinstance(payload, Mapping) or payload:
            raise ValueError("TensorBoard scan payload must be an empty object")
        jobs = self._repository.list_running(limit=500)
        jobs_with_nodes: list[tuple[TensorBoardScanJob, tuple[str, ...]]] = []
        skipped = 0
        for job in jobs:
            if not job.assigned_node_uuids:
                skipped += 1
                continue
            jobs_with_nodes.append((job, job.assigned_node_uuids))
        if not jobs_with_nodes:
            return {"scanned": 0, "uploaded": 0, "skipped": skipped, "errors": 0}

        scanned = uploaded = errors = 0
        for job, assigned_nodes in jobs_with_nodes:
            actor = _get_actor_context(job)
            for node_uuid in assigned_nodes:
                scanned += 1
                try:
                    result = _scan_node_for_job(
                        self._plugin, actor, job.id, node_uuid
                    )
                    uploaded += int(result.get("uploaded") is True)
                    errors += int(result.get("error") is True)
                except Exception as error:
                    errors += 1
                    Log.warning(
                        f"[training-core/tb-scan] node scan failed "
                        f"job={job.id} node={node_uuid}: {error}"
                    )
        return {
            "scanned": scanned,
            "uploaded": uploaded,
            "skipped": skipped,
            "errors": errors,
        }


def _scan_node_for_job(plugin, actor: ActorContext, job_id: str, node_uuid: str) -> dict[str, object]:
    marker = _marker_path(job_id)
    find_command = (
        f"find {shlex.quote(_TB_LOGS_DIR)} -name \"events.out.tfevents.*\" "
        f"-newer {shlex.quote(marker)} 2>/dev/null"
    )
    try:
        handle = plugin.host_execute_command_on_node(
            node_uuid=node_uuid,
            shell=find_command,
            base_path="/",
            timeout_seconds=30,
            capture_stdout=True,
            actor_context={"user_id": actor.user_id, "is_superuser": False},
        )
    except Exception:
        return {"uploaded": False, "file_count": 0, "error": True}
    stdout = _get_command_output(plugin, handle)
    if stdout is None:
        return {"uploaded": False, "file_count": 0}
    event_files = tuple(line.strip() for line in stdout.splitlines() if line.strip())
    if not event_files:
        return {"uploaded": False, "file_count": 0}
    try:
        plugin.host_request_node_artifact_upload(
            actor_context=actor,
            node_uuid=node_uuid,
            local_path=_TB_LOGS_DIR,
            namespace_key=f"{_TB_EVENTS_KEY_PREFIX}/{job_id}/",
            content_type="application/octet-stream",
            max_size_bytes=10 * 1024**3,
            expires_seconds=3600,
        )
    except Exception:
        return {"uploaded": False, "file_count": len(event_files), "error": True}
    _touch_marker(plugin, actor, node_uuid, marker)
    return {"uploaded": True, "file_count": len(event_files)}


def _get_command_output(plugin, handle) -> str | None:
    try:
        status = plugin.host_get_command_handle(handle.handle_id)
    except Exception:
        return None
    return None if status is None else str(status.stdout or "")


def _touch_marker(plugin, actor: ActorContext, node_uuid: str, marker_path: str) -> None:
    try:
        plugin.host_execute_command_on_node(
            node_uuid=node_uuid,
            shell=f"touch {shlex.quote(marker_path)}",
            base_path="/",
            timeout_seconds=10,
            capture_stdout=False,
            actor_context={"user_id": actor.user_id, "is_superuser": False},
        )
    except Exception as error:
        Log.warning(
            f"[training-core/tensorboard] marker update failed "
            f"node={node_uuid} marker={marker_path}: {error}"
        )


def scan_tensorboard_jobs(
    repository: TensorBoardScanRepository,
    plugin,
    payload: object | None = None,
) -> dict[str, int]:
    return TensorBoardScanService(repository, plugin).scan({} if payload is None else payload)


def tensorboard_scan_handler(payload: object) -> dict[str, int]:
    plugin = get_plugin("training-core")
    return scan_tensorboard_jobs(
        TensorBoardScanRepository(plugin.ctx.data),
        plugin,
        payload,
    )


__all__ = (
    "TensorBoardScanService",
    "scan_tensorboard_jobs",
    "tensorboard_scan_handler",
    "_TB_MARKER_PREFIX",
    "_TB_LOGS_DIR",
    "_TB_EVENTS_KEY_PREFIX",
    "_marker_path",
)
