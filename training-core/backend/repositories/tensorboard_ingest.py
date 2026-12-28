"""TensorBoard 事件增量摄取过程的声明式数据持久化。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from src.plugin_sdk.data import (
    CreateRecord, DataClient, DataFilter, DataQuery, DataSort, PageDTO, RecordDTO,
    RecordKey, UpdateRecord,
)
from src.plugin_sdk.errors import PluginConflictError

from ..exceptions import NotFound, ValidationError


_EVENT_FIELDS = frozenset({
    "job_id", "project_id", "run_id", "attempt_id", "node_uuid", "rank", "object_key",
    "size_bytes", "sha256", "first_wall_time", "last_wall_time", "last_step",
    "parser_cursor", "status", "error", "metrics_ingested", "hparams_ingested",
    "profiler_ingested", "uploaded_at", "parsed_at", "version",
})
_RUN_FIELDS = frozenset({"experiment_id"})


def _one(page: object, *, label: str) -> RecordDTO | None:
    """校验单行响应形状并返回记录；无命中返回 None。"""
    if type(page) is not PageDTO or page.total not in {0, 1} or len(page.records) != page.total:
        raise ValueError(f"{label} Host 响应无效")
    return page.records[0] if page.records else None


def _event(value: object) -> RecordDTO:
    """校验事件文件记录的字段集与并发版本一致。"""
    if (
        type(value) is not RecordDTO or value.relations or set(value.fields) != _EVENT_FIELDS
        or type(value.version) is not int or value.fields["version"] != value.version
    ):
        raise ValueError("TensorBoardEventFile Host 返回字段无效")
    return value


def _key(prefix: str, *values: object) -> str:
    """以 SHA-256 摘要派生稳定的幂等键。"""
    digest = hashlib.sha256("\0".join(str(value) for value in values).encode()).hexdigest()
    return f"{prefix}:{digest}"


@dataclass(frozen=True, slots=True)
class TensorBoardEventRecord:
    """TensorBoard 事件文件记录：字段映射与并发版本。"""

    id: str
    fields: dict[str, object]
    version: int

    @classmethod
    def from_dto(cls, value: object) -> "TensorBoardEventRecord":
        """从 Host 返回的 RecordDTO 构造事件记录。"""
        record = _event(value)
        return cls(str(record.key.id), dict(record.fields), record.version)


@dataclass(frozen=True, slots=True)
class TensorBoardScalarDraft:
    """标量指标草稿：tag、步数、挂钟时间与数值。"""

    tag: str
    step: int
    wall_time: datetime
    value: Decimal


@dataclass(frozen=True, slots=True)
class TensorBoardHParamDraft:
    """超参数草稿：种类（文本/数值）与原始 tag。"""

    kind: str
    tag: str


@dataclass(frozen=True, slots=True)
class TensorBoardProfilerDraft:
    """Profiler 轨迹草稿：tag、文件路径、步数与挂钟时间。"""

    tag: str
    file_path: str
    step: int
    wall_time: datetime


@dataclass(frozen=True, slots=True)
class TensorBoardPersistResult:
    """摄取持久化结果：状态、各类新建计数与是否重放。"""

    status: str
    metrics_created: int
    hparams_created: int
    profiler_created: int
    replayed: bool


class TensorBoardIngestRepository:
    """TensorBoard 摄取仓储：事件文件登记、解析持久化与失败标记。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """要求传入精确类型的 DataClient，防止误用鸭子类型对象。"""
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def get(self, event_file_id: str, *, repository=None) -> TensorBoardEventRecord | None:
        """按主键读取事件文件记录；可指定事务内仓储，不存在返回 None。"""
        target = repository or self.__data.repository("TensorBoardEventFile")
        value = target.get(key=RecordKey(event_file_id), select=tuple(sorted(_EVENT_FIELDS)))
        return None if value is None else TensorBoardEventRecord.from_dto(value)

    def resolve_run(self, event: TensorBoardEventRecord) -> tuple[str, str] | None:
        """解析事件归属的 TrackingRun；优先 run_id，缺失时按任务取最新。"""
        run_id = str(event.fields["run_id"] or "")
        repository = self.__data.repository("TrackingRun")
        if run_id:
            value = repository.get(key=RecordKey(run_id), select=tuple(sorted(_RUN_FIELDS)))
        else:
            value = _one(repository.list(DataQuery(
                filters=(DataFilter("job_id", "eq", str(event.fields["job_id"])),),
                ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
                page_size=1, select=tuple(sorted(_RUN_FIELDS)),
            )), label="TrackingRun TensorBoard")
        if value is None:
            return None
        if set(value.fields) != _RUN_FIELDS or value.relations:
            raise ValueError("TrackingRun TensorBoard 字段无效")
        return str(value.key.id), str(value.fields["experiment_id"] or "")

    def pending_ids(self, *, limit: int) -> tuple[str, ...]:
        """按上传时间顺序返回待解析（pending/parsed）的事件文件 id，至多 limit 条。"""
        page = self.__data.repository("TensorBoardEventFile").list(DataQuery(
            filters=(DataFilter("status", "in", ("pending", "parsed")),),
            ordering=(DataSort("uploaded_at"), DataSort("created_at"), DataSort("id")),
            page_size=limit, select=("status",),
        ))
        if type(page) is not PageDTO or len(page.records) > limit:
            raise ValueError("TensorBoardEventFile scan 响应无效")
        return tuple(str(record.key.id) for record in page.records)

    def persist(
        self, event: TensorBoardEventRecord, *, run_id: str, experiment_id: str,
        cursor: int, size_bytes: int, first_wall_time: datetime | None,
        last_wall_time: datetime | None, last_step: int,
        scalars: tuple[TensorBoardScalarDraft, ...],
        hparams: tuple[TensorBoardHParamDraft, ...],
        profilers: tuple[TensorBoardProfilerDraft, ...], now: datetime,
    ) -> TensorBoardPersistResult:
        """持久化解析结果；CAS 冲突时若游标已推进则按重放返回，否则抛错。"""
        try:
            return self._persist_once(
                event, run_id=run_id, experiment_id=experiment_id, cursor=cursor,
                size_bytes=size_bytes, first_wall_time=first_wall_time,
                last_wall_time=last_wall_time, last_step=last_step, scalars=scalars,
                hparams=hparams, profilers=profilers, now=now,
            )
        except PluginConflictError:
            current = self.get(event.id)
            if current is not None and int(current.fields["parser_cursor"] or 0) >= cursor:
                return TensorBoardPersistResult("parsed", 0, 0, 0, True)
            raise

    def _persist_once(self, event: TensorBoardEventRecord, **values) -> TensorBoardPersistResult:
        """单事务持久化：幂等写入指标/超参/Profiler，CAS 推进事件文件游标。"""
        with self.__data.transaction() as transaction:
            files = transaction.repository("TensorBoardEventFile")
            current = self.get(event.id, repository=files)
            if current is None:
                raise NotFound("TensorBoard event file 不存在")
            if current.fields["status"] in {"deleted", "archived"}:
                return TensorBoardPersistResult(str(current.fields["status"]), 0, 0, 0, True)
            cursor = int(values["cursor"])
            if current.version != event.version:
                if int(current.fields["parser_cursor"] or 0) >= cursor:
                    return TensorBoardPersistResult("parsed", 0, 0, 0, True)
                raise PluginConflictError("TensorBoard event cursor 并发冲突")
            run_id, experiment_id = str(values["run_id"]), str(values["experiment_id"])
            project_id = str(current.fields["project_id"])
            job_id = str(current.fields["job_id"])
            attempt_id = current.fields["attempt_id"] or None
            rank = int(current.fields["rank"] or 0)
            node_uuid = str(current.fields["node_uuid"] or "")[:64]

            metrics_created = 0
            metrics = transaction.repository("TrackingMetricSample")
            for scalar in values["scalars"]:
                idem = _key("tb-scalar", event.id, scalar.tag, scalar.step, rank)
                existing = metrics.list(DataQuery(
                    filters=(
                        DataFilter("run_id", "eq", run_id), DataFilter("idempotency_key", "eq", idem),
                    ), page_size=1, select=("name",),
                ))
                if existing.records:
                    continue
                created = metrics.create(CreateRecord({
                    "run_id": run_id, "attempt_id": attempt_id, "project_id": project_id,
                    "experiment_id": experiment_id or None, "job_id": job_id or None,
                    "name": scalar.tag[:160], "step": scalar.step, "wall_time": scalar.wall_time,
                    "value_decimal": scalar.value, "source": "tensorboard", "rank": rank,
                    "node_uuid": node_uuid, "series_key": "", "idempotency_key": idem,
                }), idempotency_key=idem, select=("name",))
                metrics_created += int(created.created)

            hparams_created = 0
            tags = transaction.repository("TrackingTag")
            for hparam in values["hparams"]:
                tag_key = f"tb:hparam:{hparam.kind}"[:160]
                idem = _key("tb-hparam", run_id, tag_key)
                existing = tags.list(DataQuery(
                    filters=(DataFilter("run_id", "eq", run_id), DataFilter("key", "eq", tag_key)),
                    page_size=1, select=("key",),
                ))
                if existing.records:
                    continue
                created = tags.create(CreateRecord({
                    "run_id": run_id, "project_id": project_id,
                    "experiment_id": experiment_id or None, "key": tag_key,
                    "value_text": hparam.tag[:500],
                }), idempotency_key=idem, select=("key",))
                hparams_created += int(created.created)

            profiler_created = 0
            profilers = transaction.repository("ProfilerTraceSummary")
            for profiler in values["profilers"]:
                idem = _key("tb-profiler", event.id, run_id, rank, profiler.wall_time, profiler.step)
                created = profilers.create(CreateRecord({
                    "run_id": run_id, "attempt_id": attempt_id, "job_id": job_id or None,
                    "project_id": project_id, "event_file_id": event.id, "rank": rank,
                    "step_range_json": {"step": profiler.step},
                    "summary_json": {"tag": profiler.tag, "file_path": profiler.file_path},
                    "trace_artifact_id": None, "wall_time": profiler.wall_time,
                }), idempotency_key=idem, select=("rank",))
                profiler_created += int(created.created)

            update = {
                "run_id": run_id, "parser_cursor": cursor, "size_bytes": int(values["size_bytes"]),
                "last_step": max(int(current.fields["last_step"] or 0), int(values["last_step"])),
                "metrics_ingested": int(current.fields["metrics_ingested"] or 0) + metrics_created,
                "hparams_ingested": int(current.fields["hparams_ingested"] or 0) + hparams_created,
                "profiler_ingested": int(current.fields["profiler_ingested"] or 0) + profiler_created,
                "status": "parsed", "error": "", "parsed_at": values["now"],
            }
            if current.fields["first_wall_time"] is None and values["first_wall_time"] is not None:
                update["first_wall_time"] = values["first_wall_time"]
            if values["last_wall_time"] is not None:
                update["last_wall_time"] = values["last_wall_time"]
            files.update(
                RecordKey(event.id), UpdateRecord(update), expected_version=current.version,
                select=tuple(sorted(_EVENT_FIELDS)),
            )
            return TensorBoardPersistResult(
                "parsed", metrics_created, hparams_created, profiler_created, False,
            )

    def fail(self, event: TensorBoardEventRecord, *, error: str) -> None:
        """以 CAS 把事件文件标记为解析失败并记录截断后的错误信息。"""
        self.__data.repository("TensorBoardEventFile").update(
            RecordKey(event.id), UpdateRecord({"status": "failed", "error": str(error)[:500]}),
            expected_version=event.version, select=tuple(sorted(_EVENT_FIELDS)),
        )

    def register(self, values: dict[str, object], *, idempotency_key: str) -> tuple[str, bool]:
        """登记上传完成的事件文件（自开事务，先 touch 项目与任务范围）。"""
        from ..services.job_deletion import touch_job, touch_project_scope
        with self.__data.transaction() as transaction:
            touch_project_scope(transaction, project_id=str(values['project_id']))
            touch_job(transaction, str(values['job_id']), str(values['project_id']))
            return self._register(transaction, values, idempotency_key=idempotency_key)

    def _register(self, data, values: dict[str, object], *, idempotency_key: str) -> tuple[str, bool]:
        """幂等登记事件文件：同任务同对象键已存在时合并元数据，返回 id 与是否新建。"""
        repository = data.repository("TensorBoardEventFile")
        page = repository.list(DataQuery(
            filters=(
                DataFilter("job_id", "eq", values["job_id"]),
                DataFilter("object_key", "eq", values["object_key"]),
            ), page_size=1, select=tuple(sorted(_EVENT_FIELDS)),
        ))
        existing = _one(page, label="TensorBoardEventFile register")
        if existing is None:
            created = repository.create(CreateRecord(values), idempotency_key=idempotency_key,
                                        select=tuple(sorted(_EVENT_FIELDS)))
            return str(created.key.id), bool(created.created)
        current = TensorBoardEventRecord.from_dto(existing)
        update = {
            "size_bytes": max(int(current.fields["size_bytes"] or 0), int(values["size_bytes"])),
            "sha256": values["sha256"] or current.fields["sha256"],
            "uploaded_at": values["uploaded_at"] or current.fields["uploaded_at"],
            "run_id": current.fields["run_id"] or values["run_id"],
            "attempt_id": current.fields["attempt_id"] or values["attempt_id"],
        }
        if all(current.fields[key] == value for key, value in update.items() if key != "uploaded_at"):
            return current.id, False
        repository.update(RecordKey(current.id), UpdateRecord(update), expected_version=current.version,
                          select=tuple(sorted(_EVENT_FIELDS)))
        return current.id, False


__all__ = (
    "TensorBoardEventRecord", "TensorBoardHParamDraft", "TensorBoardIngestRepository",
    "TensorBoardPersistResult", "TensorBoardProfilerDraft", "TensorBoardScalarDraft",
)
