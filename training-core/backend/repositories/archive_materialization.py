"""Crash-recoverable declared-data materialization for ExperimentArchive."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from src.plugin_sdk.data import (
    CreateRecord, DataClient, DataFilter, DataQuery, DataSort, PageDTO, RecordDTO,
    RecordKey, UpdateRecord,
)
from src.plugin_sdk.time import parse_datetime_value

from ..exceptions import NotFound, ValidationError
from ..models import JobState


_JOB_FIELDS = frozenset({
    "experiment_id", "project_id", "state", "reserved_gpu_hours", "actual_gpu_hours",
    "submitted_at", "started_at", "finished_at", "exit_code", "entrypoint",
    "env_preset_version_id", "repro_bundle_json",
})
_CLAIM_FIELDS = frozenset({
    "job_id", "experiment_id", "project_id", "state", "claimed_at", "bundle_object_key",
    "bundle_size_bytes", "bundle_sha256", "error_message", "version",
})
_ARCHIVE_FIELDS = frozenset({
    "experiment_id", "project_id", "job_id", "bundle_object_key", "bundle_size_bytes",
    "bundle_sha256", "summary_json", "archived_at",
})
_METRIC_FIELDS = frozenset({"step", "name", "value", "recorded_at"})
_LOG_FIELDS = frozenset({"object_key", "seq", "level"})


def _one(page: object, *, label: str) -> RecordDTO | None:
    if type(page) is not PageDTO or page.total not in {0, 1} or len(page.records) != page.total:
        raise ValueError(f"{label} Host 响应无效")
    return page.records[0] if page.records else None


def _record(value: object, fields: frozenset[str], *, label: str, versioned: bool = False) -> RecordDTO:
    if type(value) is not RecordDTO or value.relations or set(value.fields) != fields:
        raise ValueError(f"{label} Host 返回字段无效")
    if versioned and (
        type(value.version) is not int or value.fields["version"] != value.version
    ):
        raise ValueError(f"{label} Host 并发版本无效")
    return value


def _time(value: object, *, label: str) -> datetime:
    parsed = value if type(value) is datetime else parse_datetime_value(value)
    if type(parsed) is not datetime or parsed.tzinfo is None:
        raise ValueError(f"{label} 无效")
    return parsed


@dataclass(frozen=True, slots=True)
class ArchiveJobSnapshot:
    id: str
    fields: dict[str, object]


@dataclass(frozen=True, slots=True)
class ArchiveMaterializationClaim:
    id: str
    job: ArchiveJobSnapshot
    version: int
    state: str
    reused: bool


@dataclass(frozen=True, slots=True)
class ArchiveMetric:
    step: int
    name: str
    value: object
    recorded_at: object


@dataclass(frozen=True, slots=True)
class ArchiveLogChunk:
    id: str
    object_key: str
    seq: int
    level: str


@dataclass(frozen=True, slots=True)
class ArchiveCommitResult:
    archive_id: str
    status: str
    reused: bool
    superseded: bool


class ArchiveMaterializationRepository:
    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    @staticmethod
    def _archive(repository, job_id: str) -> RecordDTO | None:
        value = _one(repository.list(DataQuery(
            filters=(DataFilter("job_id", "eq", job_id),), page_size=1,
            select=tuple(sorted(_ARCHIVE_FIELDS)),
        )), label="ExperimentArchive materialization")
        return None if value is None else _record(value, _ARCHIVE_FIELDS, label="ExperimentArchive materialization")

    @staticmethod
    def _claim(repository, job_id: str) -> RecordDTO | None:
        value = _one(repository.list(DataQuery(
            filters=(DataFilter("job_id", "eq", job_id),), page_size=1,
            select=tuple(sorted(_CLAIM_FIELDS)),
        )), label="ExperimentArchiveClaim")
        return None if value is None else _record(
            value, _CLAIM_FIELDS, label="ExperimentArchiveClaim", versioned=True,
        )

    @staticmethod
    def _job(repository, job_id: str) -> ArchiveJobSnapshot:
        value = repository.get(key=RecordKey(job_id), select=tuple(sorted(_JOB_FIELDS)))
        if value is None:
            raise NotFound("训练任务不存在")
        record = _record(value, _JOB_FIELDS, label="TrainingJob archive")
        fields = dict(record.fields)
        if fields["state"] not in JobState.TERMINAL or fields["actual_gpu_hours"] is None:
            raise ValidationError("训练任务尚未终态结算")
        return ArchiveJobSnapshot(str(record.key.id), fields)

    def claim(
        self, job_id: str, *, now: datetime, claim_timeout: timedelta,
    ) -> ArchiveMaterializationClaim:
        if type(job_id) is not str or not job_id or len(job_id) > 64:
            raise ValidationError("job_id 无效")
        if type(now) is not datetime or now.tzinfo is None:
            raise ValidationError("now 必须包含时区")
        if type(claim_timeout) is not timedelta or not timedelta(minutes=1) <= claim_timeout <= timedelta(hours=1):
            raise ValidationError("claim_timeout 无效")
        with self.__data.transaction() as transaction:
            job = self._job(transaction.repository("TrainingJob"), job_id)
            archive = self._archive(transaction.repository("ExperimentArchive"), job_id)
            claims = transaction.repository("ExperimentArchiveClaim")
            claim = self._claim(claims, job_id)
            if archive is not None:
                return ArchiveMaterializationClaim(
                    str(claim.key.id) if claim else "", job,
                    claim.version if claim else 0, "completed", True,
                )
            if claim is None:
                created = claims.create(CreateRecord({
                    "job_id": job.id, "experiment_id": str(job.fields["experiment_id"]),
                    "project_id": str(job.fields["project_id"]), "state": "running",
                    "claimed_at": now, "bundle_object_key": "", "bundle_size_bytes": 0,
                    "bundle_sha256": "", "error_message": "",
                }), idempotency_key=f"archive-claim:{job.id}", select=tuple(sorted(_CLAIM_FIELDS)))
                claim = _record(created, _CLAIM_FIELDS, label="ExperimentArchiveClaim create", versioned=True)
                return ArchiveMaterializationClaim(str(claim.key.id), job, claim.version, "running", False)
            if claim.fields["state"] == "completed":
                return ArchiveMaterializationClaim(str(claim.key.id), job, claim.version, "completed", True)
            claimed_at = claim.fields["claimed_at"]
            if claim.fields["state"] == "running" and claimed_at is not None:
                if _time(claimed_at, label="ExperimentArchiveClaim.claimed_at") > now - claim_timeout:
                    return ArchiveMaterializationClaim(str(claim.key.id), job, claim.version, "busy", True)
            updated = claims.update(
                RecordKey(claim.key.id), UpdateRecord({
                    "state": "running", "claimed_at": now, "error_message": "",
                }), expected_version=claim.version, select=tuple(sorted(_CLAIM_FIELDS)),
            )
            updated = _record(updated, _CLAIM_FIELDS, label="ExperimentArchiveClaim reclaim", versioned=True)
            return ArchiveMaterializationClaim(str(updated.key.id), job, updated.version, "running", False)

    def _paged(self, repository_name: str, job_id: str, fields: frozenset[str], *,
               ordering: tuple[DataSort, ...], maximum: int) -> tuple[RecordDTO, ...]:
        records: list[RecordDTO] = []
        page_number = 1
        while len(records) < maximum:
            page = self.__data.repository(repository_name).list(DataQuery(
                filters=(DataFilter("job_id", "eq", job_id),), ordering=ordering,
                page=page_number, page_size=min(500, maximum - len(records)),
                select=tuple(sorted(fields)),
            ))
            if type(page) is not PageDTO or page.page != page_number or len(page.records) > page.page_size:
                raise ValueError(f"{repository_name} archive 分页响应无效")
            records.extend(page.records)
            if len(records) >= page.total:
                break
            page_number += 1
        if len(records) < page.total:
            raise ValueError(f"{repository_name} archive 超过 {maximum} 行上限")
        return tuple(_record(item, fields, label=f"{repository_name} archive") for item in records)

    def metrics(self, job_id: str) -> tuple[ArchiveMetric, ...]:
        records = self._paged(
            "TrainingJobMetric", job_id, _METRIC_FIELDS,
            ordering=(DataSort("recorded_at"), DataSort("id")), maximum=10_000,
        )
        return tuple(ArchiveMetric(
            step=int(item.fields["step"]), name=str(item.fields["name"]),
            value=item.fields["value"], recorded_at=item.fields["recorded_at"],
        ) for item in records)

    def log_chunks(self, job_id: str) -> tuple[ArchiveLogChunk, ...]:
        records = self._paged(
            "TrainingJobLogChunk", job_id, _LOG_FIELDS,
            ordering=(DataSort("seq"), DataSort("id")), maximum=5_000,
        )
        return tuple(ArchiveLogChunk(
            id=str(item.key.id), object_key=str(item.fields["object_key"]),
            seq=int(item.fields["seq"]), level=str(item.fields["level"] or "info"),
        ) for item in records)

    def complete(
        self, claim: ArchiveMaterializationClaim, *, object_key: str, size_bytes: int,
        digest: str, summary: dict[str, object],
    ) -> ArchiveCommitResult:
        with self.__data.transaction() as transaction:
            claims = transaction.repository("ExperimentArchiveClaim")
            current = self._claim(claims, claim.job.id)
            archives = transaction.repository("ExperimentArchive")
            existing = self._archive(archives, claim.job.id)
            if existing is not None:
                return ArchiveCommitResult(str(existing.key.id), "completed", True, False)
            if current is None or current.version != claim.version or current.fields["state"] != "running":
                return ArchiveCommitResult("", str(current.fields["state"]) if current else "missing", False, True)
            archive = archives.create(CreateRecord({
                "experiment_id": str(claim.job.fields["experiment_id"]),
                "project_id": str(claim.job.fields["project_id"]), "job_id": claim.job.id,
                "bundle_object_key": object_key, "bundle_size_bytes": size_bytes,
                "bundle_sha256": digest, "summary_json": summary,
            }), idempotency_key=f"archive:{claim.job.id}", select=tuple(sorted(_ARCHIVE_FIELDS)))
            archive = _record(archive, _ARCHIVE_FIELDS, label="ExperimentArchive complete")
            transaction.repository("JobOutboxEvent").create(CreateRecord({
                "aggregate_id": str(archive.key.id), "project_id": str(claim.job.fields["project_id"]),
                "event_type": "training.archive.completed", "payload_json": {
                    "archive_id": str(archive.key.id),
                    "experiment_id": str(claim.job.fields["experiment_id"]),
                    "job_id": claim.job.id, "bundle_object_key": object_key,
                    "bundle_size_bytes": size_bytes, "bundle_sha256": digest,
                }, "published": False,
            }), idempotency_key=f"archive-completed:{claim.job.id}", select=("event_type",))
            claims.update(
                RecordKey(current.key.id), UpdateRecord({
                    "state": "completed", "bundle_object_key": object_key,
                    "bundle_size_bytes": size_bytes, "bundle_sha256": digest, "error_message": "",
                }), expected_version=current.version, select=tuple(sorted(_CLAIM_FIELDS)),
            )
            return ArchiveCommitResult(str(archive.key.id), "completed", False, False)

    def fail(self, claim: ArchiveMaterializationClaim, *, error_message: str) -> None:
        with self.__data.transaction() as transaction:
            claims = transaction.repository("ExperimentArchiveClaim")
            current = self._claim(claims, claim.job.id)
            if current is None or current.version != claim.version or current.fields["state"] != "running":
                return
            claims.update(
                RecordKey(current.key.id), UpdateRecord({
                    "state": "failed", "error_message": str(error_message or "")[:500],
                }), expected_version=current.version, select=tuple(sorted(_CLAIM_FIELDS)),
            )

    def delete_log_rows(self, chunks: tuple[ArchiveLogChunk, ...]) -> None:
        with self.__data.transaction() as transaction:
            repository = transaction.repository("TrainingJobLogChunk")
            for chunk in chunks:
                repository.delete(RecordKey(chunk.id))


__all__ = (
    "ArchiveCommitResult", "ArchiveJobSnapshot", "ArchiveLogChunk", "ArchiveMaterializationClaim",
    "ArchiveMaterializationRepository", "ArchiveMetric",
)
