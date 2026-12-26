"""Declared-data persistence and history queries for TrainingJob logs."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from decimal import Decimal

from src.plugin_sdk.data import (
    CreateRecord, DataClient, DataFilter, DataPredicate, DataQuery, DataSort,
    NamedQueryRequest, PageDTO, RecordDTO, RecordKey, ScalarResultDTO,
)
from src.plugin_sdk.errors import PluginConflictError

from ..exceptions import NotFound, IDORError, Conflict
from ..reliable_log_keys import is_guarded_key, parse_guarded_log_key, reliable_log_prefix


_MAX_SEQ_QUERY = "log_max_seq_by_job"
_JOB_FIELDS = frozenset({"project_id", "submitted_by_user_id"})
_CHUNK_FIELDS = frozenset({
    "project_id", "seq", "object_key", "byte_size", "lines_count", "level",
    "created_at", "idempotency_key",
})
_HISTORY_FIELDS = frozenset({
    "job_id", "project_id", "seq", "object_key", "byte_size", "level", "content_text", "created_at",
})


@dataclass(frozen=True, slots=True)
class LogMetricDraft:
    step: int
    name: str
    value: Decimal


@dataclass(frozen=True, slots=True)
class LogIngestResult:
    job_id: str
    project_id: str
    owner_user_id: int
    chunk_id: str
    seq: int
    created: bool
    metrics_created: int


@dataclass(frozen=True, slots=True)
class LogHistoryChunk:
    seq: int
    object_key: str
    byte_size: int
    level: str
    created_at: object
    content_text: str | None = None


class LogIngestRepository:
    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def runner_identity(self, job_id: str, *, runner_kind: str, exec_handle_id: str) -> tuple[str, int]:
        fields = _JOB_FIELDS | {'runner_kind', 'runner_exec_handle'}
        record = self.__data.repository('TrainingJob').get(key=RecordKey(job_id), select=tuple(sorted(fields)))
        if record is None:
            raise NotFound('训练任务不存在')
        if type(record) is not RecordDTO or set(record.fields) != fields or record.relations:
            raise ValueError('TrainingJob log Host 返回字段无效')
        if record.fields['runner_kind'] != runner_kind or record.fields['runner_exec_handle'] != exec_handle_id:
            raise IDORError('执行句柄与日志任务不匹配')
        return str(record.fields['project_id']), int(record.fields['submitted_by_user_id'])

    @staticmethod
    def _job(repository, job_id: str) -> RecordDTO:
        record = repository.get(key=RecordKey(job_id), select=tuple(sorted(_JOB_FIELDS)))
        if record is None:
            raise NotFound("训练任务不存在")
        if type(record) is not RecordDTO or record.relations or set(record.fields) != _JOB_FIELDS:
            raise ValueError("TrainingJob log Host 返回字段无效")
        return record

    @staticmethod
    def _chunk_key(job_id: str, object_key: str) -> str:
        if is_guarded_key(object_key):
            job,handle,source,stream,_digest,offset = parse_guarded_log_key(object_key)
            if job != job_id:
                raise IDORError('可靠日志对象任务归属不匹配')
            identity = object_key.rsplit('/',2)[0] + f'/{offset:020d}.bin'
            return 'log-chunk:' + hashlib.sha256(f'{job_id}\0{identity}'.encode()).hexdigest()
        parts = object_key.split('/')
        if (len(parts) == 8 and parts[0] == 'jobs' and parts[2] == 'executions'
                and parts[4] == 'logs' and re.fullmatch(r'[0-9a-f]{64}', parts[6])):
            object_key = '/'.join(parts[:6] + parts[7:])
        digest = hashlib.sha256(f"{job_id}\0{object_key}".encode()).hexdigest()
        return f"log-chunk:{digest}"

    @staticmethod
    def _existing(repository, idempotency_key: str) -> RecordDTO | None:
        page = repository.list(DataQuery(
            filters=(DataFilter("idempotency_key", "eq", idempotency_key),),
            page_size=1, select=tuple(sorted(_CHUNK_FIELDS)),
        ))
        if type(page) is not PageDTO or page.total not in {0, 1} or len(page.records) != page.total:
            raise ValueError("TrainingJobLogChunk 幂等响应无效")
        return page.records[0] if page.records else None

    @staticmethod
    def _result(
        chunk: RecordDTO, job: RecordDTO, *, job_id: str, metrics_created: int,
    ) -> LogIngestResult:
        if set(chunk.fields) != _CHUNK_FIELDS:
            raise ValueError("TrainingJobLogChunk Host 返回字段无效")
        return LogIngestResult(
            job_id=job_id,
            project_id=str(job.fields["project_id"]),
            owner_user_id=int(job.fields["submitted_by_user_id"]),
            chunk_id=str(chunk.key.id), seq=int(chunk.fields["seq"]),
            created=bool(chunk.created), metrics_created=metrics_created,
        )

    def ingest(
        self, *, job_id: str, object_key: str, byte_size: int, lines_count: int,
        level: str, metrics: tuple[LogMetricDraft, ...], content_text: str | None = None,
        retries: int = 3,
    ) -> LogIngestResult:
        key = self._chunk_key(job_id, object_key)
        last_conflict: Exception | None = None
        for _attempt in range(retries):
            try:
                result = self._ingest_once(
                    job_id=job_id, object_key=object_key, byte_size=byte_size,
                    lines_count=lines_count, level=level, metrics=metrics,
                    content_text=content_text, key=key,
                )
                return LogIngestResult(
                    job_id=job_id, project_id=result.project_id,
                    owner_user_id=result.owner_user_id, chunk_id=result.chunk_id,
                    seq=result.seq, created=result.created,
                    metrics_created=result.metrics_created,
                )
            except PluginConflictError as exc:
                last_conflict = exc
                chunks = self.__data.repository("TrainingJobLogChunk")
                existing = self._existing(chunks, key)
                if existing is not None:
                    self._validate_replay(existing, object_key, byte_size, level)
                    job = self._job(self.__data.repository("TrainingJob"), job_id)
                    replay = self._result(existing, job, job_id=job_id, metrics_created=0)
                    return LogIngestResult(
                        job_id=job_id, project_id=replay.project_id,
                        owner_user_id=replay.owner_user_id, chunk_id=replay.chunk_id,
                        seq=replay.seq, created=False, metrics_created=0,
                    )
        assert last_conflict is not None
        raise last_conflict

    def _ingest_once(
        self, *, job_id: str, object_key: str, byte_size: int, lines_count: int,
        level: str, metrics: tuple[LogMetricDraft, ...], key: str,
        content_text: str | None = None,
    ) -> LogIngestResult:
        with self.__data.transaction() as transaction:
            return self.ingest_in_transaction(transaction, job_id=job_id, object_key=object_key,
                byte_size=byte_size, lines_count=lines_count, level=level, metrics=metrics,
                content_text=content_text, key=key)

    def ingest_in_transaction(
        self, transaction, *, job_id: str, object_key: str, byte_size: int,
        lines_count: int, level: str, metrics: tuple[LogMetricDraft, ...],
        content_text: str | None = None, key: str | None = None,
    ) -> LogIngestResult:
        key = key or self._chunk_key(job_id, object_key)
        jobs = transaction.repository("TrainingJob")
        job = self._job(jobs, job_id)
        chunks = transaction.repository("TrainingJobLogChunk")
        existing = self._existing(chunks, key)
        if existing is not None:
            self._validate_replay(existing, object_key, byte_size, level)
            replay = self._result(existing, job, job_id=job_id, metrics_created=0)
            return LogIngestResult(
                job_id=job_id, project_id=replay.project_id,
                owner_user_id=replay.owner_user_id, chunk_id=replay.chunk_id,
                seq=replay.seq, created=False, metrics_created=0,
            )
        scalar = chunks.query_named(NamedQueryRequest(
            name=_MAX_SEQ_QUERY,
            filters=DataPredicate.all_of(DataFilter("job_id", "eq", job_id)),
        ))
        if type(scalar) is not ScalarResultDTO or scalar.name != _MAX_SEQ_QUERY:
            raise ValueError("TrainingJobLogChunk max seq 响应无效")
        if scalar.value is None:
            seq = 0
        elif type(scalar.value) is int and scalar.value >= 0:
            seq = scalar.value + 1
        else:
            raise ValueError("TrainingJobLogChunk max seq 值无效")
        chunk = chunks.create(CreateRecord({
            "job_id": job_id, "project_id": str(job.fields["project_id"]),
            "seq": seq, "object_key": object_key, "byte_size": byte_size,
            "lines_count": lines_count, "level": level, "content_text": content_text,
        }), idempotency_key=key, select=tuple(sorted(_CHUNK_FIELDS)))
        metrics_repository = transaction.repository("TrainingJobMetric")
        created_metrics = 0
        for index, metric in enumerate(metrics):
            record = metrics_repository.create(CreateRecord({
                "job_id": job_id, "project_id": str(job.fields["project_id"]),
                "step": metric.step, "name": metric.name, "value": metric.value,
            }), idempotency_key=f"{key}:metric:{index}", select=("name",))
            if type(record) is not RecordDTO or set(record.fields) != {"name"}:
                raise ValueError("TrainingJobMetric Host 返回字段无效")
            created_metrics += int(record.created)
        result = self._result(chunk, job, job_id=job_id, metrics_created=created_metrics)
        return LogIngestResult(
            job_id=job_id, project_id=result.project_id,
            owner_user_id=result.owner_user_id, chunk_id=result.chunk_id,
            seq=result.seq, created=result.created, metrics_created=result.metrics_created,
        )

    @staticmethod
    def _validate_replay(chunk: RecordDTO, object_key: str, byte_size: int, level: str) -> None:
        """同一执行偏移的重放必须保持内容与长度一致。"""
        if (chunk.fields['object_key'] != object_key or chunk.fields['byte_size'] != byte_size
                or chunk.fields['level'] != level):
            raise Conflict('同一日志偏移的内容不一致')

    def record_framework_metrics(
        self, job_id: str, exec_handle_id: str, metrics: tuple[LogMetricDraft, ...],
    ) -> int:
        """Replay-safe framework observations from one accepted execution's logs."""
        if not metrics:
            return 0
        with self.__data.transaction() as transaction:
            return self.record_framework_metrics_in_transaction(transaction, job_id, exec_handle_id, metrics)

    def record_framework_metrics_in_transaction(
        self, transaction, job_id: str, exec_handle_id: str, metrics: tuple[LogMetricDraft, ...],
    ) -> int:
        """Atomic projection alongside an exact durable log receipt."""
        if not metrics:
            return 0
        job = self._job(transaction.repository("TrainingJob"), job_id)
        repository = transaction.repository("TrainingJobMetric")
        count = 0
        seen = set()
        for metric in metrics:
            identity = (metric.step, metric.name, metric.value)
            if identity in seen:
                continue
            seen.add(identity)
            digest = hashlib.sha256(
                f"{job_id}\0{exec_handle_id}\0{metric.step}\0{metric.name}\0{metric.value}".encode()
            ).hexdigest()
            record = repository.create(CreateRecord({
                "job_id": job_id, "project_id": str(job.fields["project_id"]),
                "step": metric.step, "name": metric.name, "value": metric.value,
            }), idempotency_key=f"framework-log:{digest}", select=("name",))
            if type(record) is not RecordDTO or set(record.fields) != {"name"}:
                raise ValueError("TrainingJobMetric Host 返回字段无效")
            count += int(record.created)
        return count

    def job_identity(self, job_id: str) -> tuple[str, int]:
        job = self._job(self.__data.repository("TrainingJob"), job_id)
        return str(job.fields["project_id"]), int(job.fields["submitted_by_user_id"])

    def history(
        self, job_id: str, *, level: str, limit: int, exec_handle_id: str = '',
        before_seq: int | None = None, after_seq: int | None = None, project_id: str | None = None,
    ) -> tuple[tuple[LogHistoryChunk, ...], int]:
        filters = (DataFilter("job_id", "eq", job_id),
            DataFilter("level", "in", ('stdout', 'stderr')) if level == 'all' else DataFilter("level", "eq", level))
        if before_seq is not None:
            filters += (DataFilter("seq", "lt", before_seq),)
        if after_seq is not None:
            filters += (DataFilter("seq", "gt", after_seq),)
        predicate = None
        if exec_handle_id:
            # Formal framework data only; legacy and guarded namespaces are
            # separately reassembled by the service. Never select prep/collection.
            predicate = DataPredicate.any_of(
                DataFilter("object_key", "startswith", f"jobs/{job_id}/executions/{exec_handle_id}/logs/{level}/"),
                DataFilter("object_key", "startswith", reliable_log_prefix(job_id,exec_handle_id,level)),
            )
        direction = "asc" if after_seq is not None else "desc"
        target_count = limit + 1
        max_db_page = 500
        rows: list[LogHistoryChunk] = []
        total = 0
        cursor_seq: int | None = None
        while len(rows) < target_count:
            request_size = min(max_db_page, target_count - len(rows))
            page_filters = filters
            if cursor_seq is not None:
                op = "gt" if direction == "asc" else "lt"
                page_filters = filters + (DataFilter("seq", op, cursor_seq),)
            page = self.__data.repository("TrainingJobLogChunk").list(DataQuery(
                filters=page_filters, predicate=predicate,
                ordering=(DataSort("seq", direction), DataSort("id", direction)),
                page=1, page_size=request_size, select=tuple(sorted(_HISTORY_FIELDS)),
            ))
            if type(page) is not PageDTO or len(page.records) > request_size:
                raise ValueError("TrainingJobLogChunk history 响应无效")
            if cursor_seq is None:
                total = int(page.total)
            for record in page.records:
                if set(record.fields) != _HISTORY_FIELDS:
                    raise ValueError("TrainingJobLogChunk history 字段无效")
                if (str(record.fields["job_id"]) != job_id
                        or (project_id is not None and str(record.fields["project_id"]) != project_id)):
                    raise IDORError("日志历史任务归属不匹配")
                raw_content = record.fields["content_text"]
                rows.append(LogHistoryChunk(
                    seq=int(record.fields["seq"]), object_key=str(record.fields["object_key"]),
                    byte_size=int(record.fields["byte_size"]), level=str(record.fields["level"]),
                    created_at=record.fields["created_at"],
                    content_text=raw_content if type(raw_content) is str else None,
                ))
            if len(page.records) < request_size or not rows:
                break
            cursor_seq = rows[-1].seq
        return tuple(rows), total


__all__ = ("LogHistoryChunk", "LogIngestRepository", "LogIngestResult", "LogMetricDraft")
