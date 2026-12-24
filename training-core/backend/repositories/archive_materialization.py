"""Crash-recoverable declared-data materialization for ExperimentArchive."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from src.plugin_sdk.data import (
    CreateRecord, DataClient, DataFilter, DataQuery, DataSort, PageDTO, RecordDTO,
    RecordKey, UpdateRecord,
)
from src.plugin_sdk.time import parse_datetime_value

from ..exceptions import Conflict, IDORError, NotFound, ValidationError
from ..reliable_log_keys import is_guarded_key, parse_reliable_log_key, PLATFORM_LOG_INTENT_EVENT
from .reliable_output_retention import ARCHIVE_INTENT_EVENT, validate_archive_intent, _key, _enqueue_tombstone, _rows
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
_LOG_FIELDS = frozenset({"object_key", "seq", "level", "byte_size"})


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
    guarded: bool = False
    capture_incomplete: bool = False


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
    byte_size: int = 0
    attempt_handle: str = ""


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

    @staticmethod
    def _guarded_ready(transaction,job_id):
        page=transaction.repository('TrainingReliableOutputCursor').list(DataQuery(
            filters=(DataFilter('job_id','eq',job_id),),page_size=100,
            select=('terminal_final_sequence','terminal_ack_sequence','next_sequence','capture_incomplete')))
        if page.total>len(page.records):
            return True,False,True
        # Prep-only failed tasks and collection-only tasks may have guarded
        # platform logs even without a formal process cursor.
        intents=_rows(transaction.repository('JobOutboxEvent'),(DataFilter('aggregate_id','eq',job_id),
            DataFilter('event_type','eq',PLATFORM_LOG_INTENT_EVENT)),('payload_json',),ordering=('id',))
        if any(not isinstance(row.fields['payload_json'],dict) or row.fields['payload_json'].get('state')!='committed'
                for row in intents):
            return True,False,True
        if not page.records:
            return bool(intents),True,False
        for row in page.records:
            final=row.fields['terminal_final_sequence']; count=row.fields['next_sequence']
            if type(final) is not int or final < -1 or row.fields['terminal_ack_sequence']!=final or count!=final+1:
                return True,False,True
            receipts=transaction.repository('TrainingReliableOutputReceipt'); filters=(DataFilter('cursor_id','eq',str(row.key.id)),)
            all_rows=receipts.list(DataQuery(filters=filters,page_size=1,select=('state',)))
            committed=receipts.list(DataQuery(filters=(*filters,DataFilter('state','eq','committed')),page_size=1,select=('state',)))
            if all_rows.total!=count or committed.total!=count:
                return True,False,True
        return True,True,any(row.fields['capture_incomplete'] is True for row in page.records)

    @staticmethod
    def _lock_guarded_job(transaction,job):
        repository=transaction.repository('TrainingJob')
        row=repository.get(key=RecordKey(job.id),select=('project_id','experiment_id','state'))
        if row is None:
            raise NotFound('训练任务已删除')
        if (str(row.fields['project_id'])!=str(job.fields['project_id']) or
                str(row.fields['experiment_id'])!=str(job.fields['experiment_id']) or row.fields['state'] not in JobState.TERMINAL):
            raise IDORError('可靠归档任务归属或终态不匹配')
        repository.update(row.key,UpdateRecord({'state':row.fields['state']}),expected_version=row.version,select=('state',))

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
            guarded,ready,incomplete=self._guarded_ready(transaction,job_id)
            if guarded and not ready:
                return ArchiveMaterializationClaim('',job,0,'busy',True,True,incomplete)
            if guarded:
                self._lock_guarded_job(transaction,job)
            archive = self._archive(transaction.repository("ExperimentArchive"), job_id)
            claims = transaction.repository("ExperimentArchiveClaim")
            claim = self._claim(claims, job_id)
            if archive is not None:
                return ArchiveMaterializationClaim(
                    str(claim.key.id) if claim else "", job,
                    claim.version if claim else 0, "completed", True, guarded, incomplete,
                )
            if claim is None:
                created = claims.create(CreateRecord({
                    "job_id": job.id, "experiment_id": str(job.fields["experiment_id"]),
                    "project_id": str(job.fields["project_id"]), "state": "running",
                    "claimed_at": now, "bundle_object_key": "", "bundle_size_bytes": 0,
                    "bundle_sha256": "", "error_message": "",
                }), idempotency_key=f"archive-claim:{job.id}", select=tuple(sorted(_CLAIM_FIELDS)))
                claim = _record(created, _CLAIM_FIELDS, label="ExperimentArchiveClaim create", versioned=True)
                return ArchiveMaterializationClaim(str(claim.key.id), job, claim.version, "running", False, guarded, incomplete)
            if claim.fields["state"] == "completed":
                return ArchiveMaterializationClaim(str(claim.key.id), job, claim.version, "completed", True, guarded, incomplete)
            claimed_at = claim.fields["claimed_at"]
            if claim.fields["state"] == "running" and claimed_at is not None:
                if _time(claimed_at, label="ExperimentArchiveClaim.claimed_at") > now - claim_timeout:
                    return ArchiveMaterializationClaim(str(claim.key.id), job, claim.version, "busy", True, guarded, incomplete)
            updated = claims.update(
                RecordKey(claim.key.id), UpdateRecord({
                    "state": "running", "claimed_at": now, "error_message": "",
                }), expected_version=claim.version, select=tuple(sorted(_CLAIM_FIELDS)),
            )
            updated = _record(updated, _CLAIM_FIELDS, label="ExperimentArchiveClaim reclaim", versioned=True)
            return ArchiveMaterializationClaim(str(updated.key.id), job, updated.version, "running", False, guarded, incomplete)

    def _paged(self, repository_name: str, job_id: str, fields: frozenset[str], *,
               ordering: tuple[DataSort, ...], maximum: int, extra_filters=(),require_complete=False) -> tuple[RecordDTO, ...]:
        records: list[RecordDTO] = []
        page_number = 1
        while len(records) < maximum:
            page = self.__data.repository(repository_name).list(DataQuery(
                filters=(DataFilter("job_id", "eq", job_id),*extra_filters), ordering=ordering,
                page=page_number, page_size=min(500, maximum - len(records)),
                select=tuple(sorted(fields)),
            ))
            if type(page) is not PageDTO or page.page != page_number or len(page.records) > page.page_size:
                raise ValueError(f"{repository_name} archive 分页响应无效")
            if require_complete and page.total>maximum:
                raise Conflict("可靠归档日志数量超过有界读取上限")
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

    def log_chunks(self, job_id: str, *, guarded=False) -> tuple[ArchiveLogChunk, ...]:
        records = self._paged("TrainingJobLogChunk",job_id,_LOG_FIELDS,
            ordering=(DataSort("seq"),DataSort("id")),maximum=5000,require_complete=guarded)
        result=[ArchiveLogChunk(id=str(item.key.id),object_key=str(item.fields['object_key']),
            seq=int(item.fields['seq']),level=str(item.fields['level'] or 'info'),byte_size=int(item.fields['byte_size']))
            for item in records]
        if guarded:
            # Only historical late receipts lack a global TrainingJobLogChunk.
            # Include them in distinct per-attempt archive files, never splice
            # old late bytes into current stdout/stderr.
            receipts=self._paged('TrainingReliableOutputReceipt',job_id,
                frozenset(('cursor_id','object_key','sequence','stream','byte_size')),
                ordering=(DataSort('sequence'),DataSort('id')),maximum=5000,require_complete=True,
                extra_filters=(DataFilter('history_only','eq',True),DataFilter('state','eq','committed')))
            per_cursor={}
            for row in receipts:
                c=str(row.fields['cursor_id'])
                if c not in per_cursor:
                    cursor=self.__data.repository('TrainingReliableOutputCursor').get(key=RecordKey(c),
                        select=('job_id','exec_handle_id'))
                    if cursor is None or str(cursor.fields['job_id'])!=job_id:
                        raise IDORError('历史归档回执游标归属不匹配')
                    per_cursor[c]=cursor.fields['exec_handle_id']
                handle=per_cursor[c]; key=row.fields['object_key']; j,h,l,_d,_o=parse_reliable_log_key(key)
                if (j,h,l)!=(job_id,handle,row.fields['stream']):
                    raise IDORError('历史归档日志对象归属不匹配')
                result.append(ArchiveLogChunk(str(row.key.id),key,int(row.fields['sequence']),l,
                    int(row.fields['byte_size']),handle))
        return tuple(result)

    def reserve_guarded_write(self,claim,payload):
        if not claim.guarded:
            raise IDORError('普通归档不能写入保护日志归档')
        job,project,experiment=claim.job.id,str(claim.job.fields['project_id']),str(claim.job.fields['experiment_id'])
        validate_archive_intent(payload,job=job,project=project,experiment=experiment)
        if payload['claim_id']!=claim.id or payload['claim_version']!=claim.version:
            raise IDORError('可靠归档写入意图与实际声明不匹配')
        with self.__data.transaction() as transaction:
            self._lock_guarded_job(transaction,claim.job)
            current=self._claim(transaction.repository('ExperimentArchiveClaim'),job)
            if current is None or current.version!=claim.version or current.fields['state']!='running':
                raise Conflict('可靠归档声明已被替换')
            transaction.repository('JobOutboxEvent').create(CreateRecord({
                'aggregate_id':job,'project_id':project,'event_type':ARCHIVE_INTENT_EVENT,
                'payload_json':payload,'published':True,
            }),idempotency_key=_key('guarded-archive-intent',job,claim.id,claim.version),select=('event_type',))

    def abandon_guarded_write(self,claim,payload):
        # A superseded/failed archive may have written some immutable parts.
        # Persist exact tombstones only if this manifest is not the committed archive;
        # delayed writes of that claim cannot resurrect any part afterwards.
        job,project,experiment=claim.job.id,str(claim.job.fields['project_id']),str(claim.job.fields['experiment_id'])
        manifest,parts=validate_archive_intent(payload,job=job,project=project,experiment=experiment)
        with self.__data.transaction() as transaction:
            if transaction.repository('TrainingJob').get(key=RecordKey(job),select=('state',)) is None:
                return  # owned-job deletion already included all durable intents
            self._lock_guarded_job(transaction,claim.job)
            existing=self._archive(transaction.repository('ExperimentArchive'),job)
            if existing is not None and existing.fields['bundle_object_key']==manifest['key']:
                return
            outbox=transaction.repository('JobOutboxEvent')
            found=outbox.list(DataQuery(filters=(DataFilter('idempotency_key','eq',_key('guarded-archive-intent',job,claim.id,claim.version)),),
                page_size=1,select=('payload_json',)))
            if not found.records:
                return  # no external guarded write was permitted
            intent=found.records[0]
            if intent.fields['payload_json']!=payload:
                raise IDORError('可靠归档销毁意图与原始写入凭证不符')
            for item in (*parts,manifest):
                _enqueue_tombstone(transaction,project=project,job=job,item={**item,'kind':'archive','source_id':str(intent.key.id)})

    def complete(
        self, claim: ArchiveMaterializationClaim, *, object_key: str, size_bytes: int,
        digest: str, summary: dict[str, object],
    ) -> ArchiveCommitResult:
        with self.__data.transaction() as transaction:
            if claim.guarded:
                self._lock_guarded_job(transaction,claim.job)
                if not is_guarded_key(object_key):
                    raise IDORError('可靠日志归档禁止普通对象写入')
                intent=transaction.repository('JobOutboxEvent').list(DataQuery(filters=(DataFilter('idempotency_key','eq',
                    _key('guarded-archive-intent',claim.job.id,claim.id,claim.version)),),page_size=1,select=('payload_json',)))
                if len(intent.records)!=1:
                    raise Conflict('可靠归档缺少持久写入凭证')
                payload=intent.records[0].fields['payload_json']
                manifest,_parts=validate_archive_intent(payload,job=claim.job.id,project=str(claim.job.fields['project_id']),
                    experiment=str(claim.job.fields['experiment_id']))
                if (manifest['key'],payload['bundle_size'],payload['bundle_sha256'])!=(object_key,size_bytes,digest):
                    raise IDORError('可靠归档完成凭证与写入意图不匹配')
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
