"""TrainingJob 日志的声明式数据持久化与历史查询。"""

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
    """从日志提取的单条框架指标草稿。"""

    step: int
    name: str
    value: Decimal


@dataclass(frozen=True, slots=True)
class LogIngestResult:
    """日志分块摄取结果，含幂等新建标记与派生指标计数。"""

    job_id: str
    project_id: str
    owner_user_id: int
    chunk_id: str
    seq: int
    created: bool
    metrics_created: int


@dataclass(frozen=True, slots=True)
class LogHistoryChunk:
    """日志历史分块读模型，可内嵌小体积日志正文。"""

    seq: int
    object_key: str
    byte_size: int
    level: str
    created_at: object
    content_text: str | None = None


class LogIngestRepository:
    """日志摄取仓储：幂等落盘日志分块、派生指标与历史查询。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """要求传入精确类型的 DataClient，防止误用鸭子类型对象。"""
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def runner_identity(self, job_id: str, *, runner_kind: str, exec_handle_id: str) -> tuple[str, int]:
        """校验执行句柄归属并返回 (项目 ID, 提交者用户 ID)。

        Raises:
            NotFound: 任务不存在。
            IDORError: 执行句柄与日志任务不匹配。
        """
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
        """读取任务基础字段；不存在或返回形状无效时抛错。"""
        record = repository.get(key=RecordKey(job_id), select=tuple(sorted(_JOB_FIELDS)))
        if record is None:
            raise NotFound("训练任务不存在")
        if type(record) is not RecordDTO or record.relations or set(record.fields) != _JOB_FIELDS:
            raise ValueError("TrainingJob log Host 返回字段无效")
        return record

    @staticmethod
    def _chunk_key(job_id: str, object_key: str) -> str:
        """由任务与对象 key 派生稳定的幂等键；可靠日志 key 需校验任务归属。"""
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
        """按幂等键查询已存在的日志分块；无命中返回 None。"""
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
        """校验分块返回字段形状并组装统一摄取结果。"""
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
        """摄取日志分块：冲突时按幂等键重放校验，重试至多 retries 次。

        Args:
            job_id: 目标任务 ID。
            object_key: 日志对象存储 key。
            byte_size: 字节数。
            lines_count: 行数。
            level: 日志级别（stdout/stderr 等）。
            metrics: 随日志提取的框架指标。
            content_text: 可选内嵌正文（小日志）。
            retries: 冲突重试次数。

        Returns:
            摄取结果（含重放时 created=False）。

        Raises:
            PluginConflictError: 重试耗尽仍冲突。
            Conflict: 同一偏移重放内容不一致。
        """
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
        """开启事务执行一次摄取。"""
        with self.__data.transaction() as transaction:
            return self.ingest_in_transaction(transaction, job_id=job_id, object_key=object_key,
                byte_size=byte_size, lines_count=lines_count, level=level, metrics=metrics,
                content_text=content_text, key=key)

    def ingest_in_transaction(
        self, transaction, *, job_id: str, object_key: str, byte_size: int,
        lines_count: int, level: str, metrics: tuple[LogMetricDraft, ...],
        content_text: str | None = None, key: str | None = None,
    ) -> LogIngestResult:
        """在既有事务内幂等写入日志分块及其派生指标。

        经命名聚合取当前最大 seq 递增编号；同幂等键重放时校验内容一致。
        """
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

    def ingest_reliable_batch_indices(self,transaction,*,job_id,items):
        """Allocate a contiguous task log index range with one aggregate query.

        Bodies and derived metrics are deliberately omitted. The enclosing
        reliable cursor CAS owns the transaction and prevents duplicate ranges.
        """
        if type(items) is not tuple or not 1<=len(items)<=8:
            raise ValueError("invalid reliable batch indices")
        job=self._job(transaction.repository("TrainingJob"),job_id)
        chunks=transaction.repository("TrainingJobLogChunk")
        scalar=chunks.query_named(NamedQueryRequest(name=_MAX_SEQ_QUERY,
            filters=DataPredicate.all_of(DataFilter("job_id","eq",job_id))))
        if type(scalar) is not ScalarResultDTO or scalar.name!=_MAX_SEQ_QUERY:
            raise ValueError("invalid reliable batch index high water")
        if scalar.value is None:seq=0
        elif type(scalar.value) is int and scalar.value>=0:seq=scalar.value+1
        else:raise ValueError("invalid reliable batch sequence")
        result=[]
        for reference,size,lines,stream in items:
            if not reference.startswith("business-log:") or stream not in ("stdout","stderr") or not 0<=size<=8192 or (size==0 and lines!=0):
                raise ValueError("invalid reliable batch index")
            record=chunks.create(CreateRecord({"job_id":job_id,"project_id":str(job.fields["project_id"]),
                "seq":seq,"object_key":reference,"byte_size":size,"lines_count":lines,"level":stream,"content_text":None}),
                idempotency_key=self._chunk_key(job_id,reference),select=tuple(sorted(_CHUNK_FIELDS)))
            self._validate_replay(record,reference,size,stream)
            if not record.created or record.fields["seq"]!=seq:
                raise PluginConflictError("reliable batch index already committed")
            result.append(seq);seq+=1
        return tuple(result)

    @staticmethod
    def _validate_replay(chunk: RecordDTO, object_key: str, byte_size: int, level: str) -> None:
        """同一执行偏移的重放必须保持内容与长度一致。"""
        if (chunk.fields['object_key'] != object_key or chunk.fields['byte_size'] != byte_size
                or chunk.fields['level'] != level):
            raise Conflict('同一日志偏移的内容不一致')

    def record_reliable_json_metrics_in_transaction(
        self, transaction, job_id: str, exec_handle_id: str,
        observations: tuple[tuple[int, tuple[LogMetricDraft, ...]], ...],
    ) -> int:
        """Project completed JSON lines using the immutable execution/frame/index identity."""
        if not observations:
            return 0
        job = self._job(transaction.repository("TrainingJob"), job_id)
        repository = transaction.repository("TrainingJobMetric")
        count = 0
        for sequence, metrics in observations:
            for index, metric in enumerate(metrics):
                digest = hashlib.sha256(
                    f"{job_id}\0{exec_handle_id}\0{sequence}\0{index}".encode()
                ).hexdigest()
                record = repository.create(CreateRecord({
                    "job_id": job_id, "project_id": str(job.fields["project_id"]),
                    "step": metric.step, "name": metric.name, "value": metric.value,
                }), idempotency_key=f"reliable-json:{digest}", select=("step", "name", "value"))
                if (
                    type(record) is not RecordDTO
                    or set(record.fields) != {"step", "name", "value"}
                    or record.fields["step"] != metric.step or record.fields["name"] != metric.name
                    or Decimal(str(record.fields["value"])) != metric.value
                ):
                    raise ValueError("TrainingJobMetric Host 返回字段无效")
                count += int(record.created)
        return count

    def record_framework_metrics(
        self, job_id: str, exec_handle_id: str, metrics: tuple[LogMetricDraft, ...],
    ) -> int:
        """从一次已接受执行的日志中重放安全的框架指标观测。"""
        if not metrics:
            return 0
        with self.__data.transaction() as transaction:
            return self.record_framework_metrics_in_transaction(transaction, job_id, exec_handle_id, metrics)

    def record_framework_metrics_in_transaction(
        self, transaction, job_id: str, exec_handle_id: str, metrics: tuple[LogMetricDraft, ...],
    ) -> int:
        """在调用方事务内幂等投影框架指标。"""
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
        """返回 (项目 ID, 提交者用户 ID)。"""
        job = self._job(self.__data.repository("TrainingJob"), job_id)
        return str(job.fields["project_id"]), int(job.fields["submitted_by_user_id"])

    def history(
        self, job_id: str, *, level: str, limit: int, exec_handle_id: str = '',
        before_seq: int | None = None, after_seq: int | None = None, project_id: str | None = None,
    ) -> tuple[tuple[LogHistoryChunk, ...], int]:
        """按 seq 游标分页查询日志历史，返回 (分块列表, 总数)。

        Args:
            job_id: 目标任务 ID。
            level: 级别过滤；"all" 表示 stdout+stderr。
            limit: 目标条数。
            exec_handle_id: 可选执行句柄，限定该次执行的日志前缀。
            before_seq: 取该 seq 之前的记录。
            after_seq: 取该 seq 之后的记录（升序）。
            project_id: 可选项目 ID，用于归属校验。

        Returns:
            (LogHistoryChunk 元组, 匹配总数) 元组。

        Raises:
            IDORError: 记录归属与请求不符。
        """
        filters = (DataFilter("job_id", "eq", job_id),
            DataFilter("level", "in", ('stdout', 'stderr')) if level == 'all' else DataFilter("level", "eq", level))
        if before_seq is not None:
            filters += (DataFilter("seq", "lt", before_seq),)
        if after_seq is not None:
            filters += (DataFilter("seq", "gt", after_seq),)
        predicate = None
        if exec_handle_id:
            # 仅取正式框架数据；legacy 与 guarded 命名空间由 service 单独重组。
            # 绝不选取 prep/collection 前缀。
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
