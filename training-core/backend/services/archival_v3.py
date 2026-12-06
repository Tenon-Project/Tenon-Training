"""SDK V3 experiment archive packer with durable worker ownership."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from src.plugin_sdk.data import DataClient
from ..repro_bundle import public_repro_bundle

from ..repositories.archive_materialization import (
    ArchiveJobSnapshot, ArchiveMaterializationRepository, ArchiveMetric,
)


ARCHIVE_TASK_TYPE = "training_core.archive_job"


def _json_default(value: object) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return str(value)


def _summary(job: ArchiveJobSnapshot) -> dict[str, object]:
    fields = job.fields
    return {
        "job_id": job.id, "experiment_id": str(fields["experiment_id"]),
        "project_id": str(fields["project_id"]), "state": str(fields["state"]),
        "reserved_gpu_hours": str(fields["reserved_gpu_hours"]),
        "actual_gpu_hours": str(fields["actual_gpu_hours"]),
        "submitted_at": _json_default(fields["submitted_at"]) if fields["submitted_at"] else None,
        "started_at": _json_default(fields["started_at"]) if fields["started_at"] else None,
        "finished_at": _json_default(fields["finished_at"]) if fields["finished_at"] else None,
        "exit_code": fields["exit_code"], "entrypoint": str(fields["entrypoint"] or ""),
        "env_preset_version_id": str(fields["env_preset_version_id"]),
    }


def _metrics(metrics: tuple[ArchiveMetric, ...]) -> bytes:
    buffer = io.BytesIO()
    for metric in metrics:
        payload = {
            "step": metric.step, "name": metric.name, "value": str(metric.value),
            "recorded_at": _json_default(metric.recorded_at) if metric.recorded_at else None,
        }
        buffer.write((json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode())
    return buffer.getvalue()


def _bundle(job: ArchiveJobSnapshot, metrics: bytes, stdout: bytes, stderr: bytes,
            summary: dict[str, object]) -> tuple[bytes, str]:
    raw = io.BytesIO()
    with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w") as archive:
            repro = json.dumps(
                public_repro_bundle(job.fields["repro_bundle_json"] or {}), ensure_ascii=False,
                sort_keys=True, default=_json_default,
            ).encode()
            members = (
                ("repro_bundle.json", repro), ("metrics.jsonl", metrics),
                ("stdout.log", stdout), ("stderr.log", stderr),
                ("summary.json", json.dumps(
                    summary, ensure_ascii=False, sort_keys=True, default=_json_default,
                ).encode()),
            )
            for name, payload in members:
                info = tarfile.TarInfo(name)
                info.size = len(payload)
                info.mtime = 0
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                archive.addfile(info, io.BytesIO(payload))
    payload = raw.getvalue()
    return payload, hashlib.sha256(payload).hexdigest()


def _safe_error(value: object) -> str:
    text = str(value or "")
    return text[:500]


@dataclass(frozen=True, slots=True)
class ArchivalDependencies:
    upload: object
    read: object
    delete: object
    retention_days: object

    def __post_init__(self) -> None:
        if not all(callable(value) for value in (
            self.upload, self.read, self.delete, self.retention_days,
        )):
            raise TypeError("ArchivalDependencies 必须全部可调用")


class ArchivalV3Service:
    __slots__ = ("__dependencies", "__repository")

    def __init__(self, data: DataClient, dependencies: ArchivalDependencies) -> None:
        if type(data) is not DataClient or type(dependencies) is not ArchivalDependencies:
            raise TypeError("ArchivalV3Service 依赖无效")
        self.__repository = ArchiveMaterializationRepository(data)
        self.__dependencies = dependencies

    def archive(
        self, payload: Mapping[str, object], *, now: datetime,
        claim_timeout: timedelta = timedelta(minutes=10),
    ) -> dict[str, object]:
        if type(payload) is not dict or set(payload) - {"job_id", "experiment_id", "project_id"}:
            return {"archived": False, "reason": "invalid_payload"}
        job_id = str(payload.get("job_id") or "").strip()
        if not job_id:
            return {"archived": False, "reason": "missing_job_id"}
        claim = self.__repository.claim(job_id, now=now, claim_timeout=claim_timeout)
        if claim.state == "completed":
            return {"archived": True, "idempotent_skip": True, "job_id": job_id}
        if claim.state == "busy":
            return {"archived": False, "reason": "busy", "retryable": True, "job_id": job_id}
        experiment_id = str(claim.job.fields["experiment_id"])
        object_key = f"archives/{experiment_id}/{job_id}/claim-{claim.version}.tar.gz"
        uploaded = False
        try:
            stdout_parts: list[bytes] = []
            stderr_parts: list[bytes] = []
            chunks = self.__repository.log_chunks(job_id)
            for chunk in chunks:
                try:
                    content = bytes(self.__dependencies.read(chunk.object_key) or b"")
                except Exception:
                    content = b""
                (stderr_parts if chunk.level.lower() == "stderr" else stdout_parts).append(content)
            summary = _summary(claim.job)
            payload_bytes, digest = _bundle(
                claim.job, _metrics(self.__repository.metrics(job_id)),
                b"".join(stdout_parts), b"".join(stderr_parts), summary,
            )
            self.__dependencies.upload(object_key, payload_bytes, "application/gzip")
            uploaded = True
            committed = self.__repository.complete(
                claim, object_key=object_key, size_bytes=len(payload_bytes),
                digest=digest, summary=summary,
            )
            if committed.superseded:
                self.__dependencies.delete(object_key)
                return {"archived": False, "reason": "superseded", "retryable": True, "job_id": job_id}
            deleted = self._cleanup_logs(chunks)
            return {
                "archived": True, "idempotent_skip": committed.reused,
                "archive_id": committed.archive_id, "bundle_object_key": object_key,
                "bundle_size_bytes": len(payload_bytes), "bundle_sha256": digest,
                "log_chunks_deleted": deleted,
            }
        except Exception as exc:
            if uploaded:
                try:
                    self.__dependencies.delete(object_key)
                except Exception:
                    pass
            try:
                self.__repository.fail(claim, error_message=_safe_error(exc))
            except Exception:
                pass
            return {
                "archived": False, "reason": "archive_failed", "retryable": True,
                "job_id": job_id, "error_message": _safe_error(exc),
            }

    def _cleanup_logs(self, chunks) -> int:
        retention = self.__dependencies.retention_days()
        if retention is None or int(retention) > 0:
            return 0
        deleted = []
        for chunk in chunks:
            try:
                self.__dependencies.delete(chunk.object_key)
            except Exception:
                continue
            deleted.append(chunk)
        if deleted:
            self.__repository.delete_log_rows(tuple(deleted))
        return len(deleted)


def enqueue_archive_on_settled(event_data: object, enqueue) -> None:
    payload = event_data if type(event_data) is dict else None
    if payload is None or not callable(enqueue):
        return
    job_id = str(payload.get("job_id") or "").strip()
    if not job_id:
        return
    enqueue(
        "default", ARCHIVE_TASK_TYPE,
        {
            "job_id": job_id, "experiment_id": str(payload.get("experiment_id") or ""),
            "project_id": str(payload.get("project_id") or ""),
        },
        idempotency_key=f"archive:{job_id}",
    )


__all__ = (
    "ARCHIVE_TASK_TYPE", "ArchivalDependencies", "ArchivalV3Service",
    "enqueue_archive_on_settled",
)
