"""训练 TrackingRun、尝试、指标与血缘的声明式数据持久化。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Mapping

from src.plugin_sdk.data import (
    CreateRecord, DataFilter, DataQuery, RecordKey, UpdateRecord,
)


FIELDS = {
    "TrackingRun": (
        "project_id", "experiment_id", "job_id", "attempt_id", "name", "status",
        "source", "framework", "created_by_user_id", "tags_json", "params_hash",
        "offline_resume_key", "started_at", "ended_at", "created_at", "updated_at",
        "version", "idempotency_key",
    ),
    "TrackingParam": (
        "run_id", "project_id", "experiment_id", "key", "value_text", "value_type",
        "source", "created_at", "idempotency_key",
    ),
    "TrackingTag": (
        "run_id", "project_id", "experiment_id", "key", "value_text", "created_at",
        "version", "idempotency_key",
    ),
    "TrackingMetricSample": (
        "run_id", "attempt_id", "project_id", "experiment_id", "job_id", "name",
        "step", "wall_time", "value_decimal", "source", "rank", "node_uuid",
        "series_key", "idempotency_key", "created_at",
    ),
    "TrackingMetricAgg": (
        "run_id", "project_id", "experiment_id", "job_id", "name", "source", "rank",
        "sample_count", "min_value", "max_value", "avg_value", "last_value",
        "last_step", "last_wall_time", "created_at", "updated_at", "version",
        "idempotency_key",
    ),
    "TrackingArtifactRef": (
        "run_id", "project_id", "experiment_id", "artifact_id", "kind", "logical_path",
        "metadata_json", "created_at", "idempotency_key",
    ),
    "TrackingInputDataset": (
        "run_id", "project_id", "experiment_id", "dataset_version_id", "role",
        "schema_hash", "slice_ref", "created_at", "idempotency_key",
    ),
    "TrackingTokenGrant": (
        "token_hash", "project_id", "experiment_id", "job_id", "attempt_id", "run_id",
        "scopes_json", "created_by_user_id", "expires_at", "revoked_at", "created_at",
        "idempotency_key",
    ),
    "TrackingIngestBatch": (
        "run_id", "project_id", "batch_id", "payload_hash", "status", "created_at",
        "idempotency_key",
    ),
    "TrainingJobAttempt": (
        "artifact_cleanup_pending",
        "job_id", "project_id", "experiment_id", "attempt_no", "runner_exec_handle",
        "runner_resource_id", "runner_kind", "state", "assigned_node_uuids_json",
        "assigned_gpu_alloc_ids_json", "failure_type", "failure_reason", "started_at",
        "finished_at", "exit_code", "created_at", "updated_at", "version",
        "idempotency_key",
    ),
}

VERSIONED = frozenset({"TrackingRun", "TrackingTag", "TrackingMetricAgg", "TrainingJobAttempt"})


def stable_key(prefix: str, *values: object) -> str:
    """以 SHA-256 摘要派生稳定的幂等键。"""
    digest = hashlib.sha256("\0".join(str(value) for value in values).encode()).hexdigest()
    return f"{prefix}:{digest}"


def _time(value: object) -> datetime | None:
    """把时间值解析为 datetime；空值返回 None，字符串支持 Z 后缀。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _optional(value: object) -> str | None:
    """把空值（None 或空串）规范化为 None，其余转为字符串。"""
    return None if value in (None, "") else str(value)


def _mapping(value: object) -> Mapping[str, object]:
    """校验 JSON 对象字段并复制为普通 dict。"""
    if not isinstance(value, Mapping):
        raise ValueError("Tracking Host JSON 对象无效")
    return dict(value)


def _tuple(value: object) -> tuple[object, ...]:
    """校验 JSON 列表字段并复制为元组。"""
    if not isinstance(value, (list, tuple)):
        raise ValueError("Tracking Host JSON 列表无效")
    return tuple(value)


@dataclass(frozen=True, slots=True)
class TrackingRecord:
    """Tracking 各模型的统一只读记录：全模型字段并集，按 model 区分。"""

    model: str
    id: str
    project_id: str = ""
    experiment_id: str = ""
    job_id: str | None = None
    attempt_id: str | None = None
    run_id: str | None = None
    name: str = ""
    status: str = ""
    state: str = ""
    source: str = ""
    framework: str = ""
    created_by_user_id: int = 0
    tags_json: Mapping[str, object] | None = None
    params_hash: str = ""
    offline_resume_key: str = ""
    key: str = ""
    value_text: str = ""
    value_type: str = ""
    step: int = 0
    value_decimal: Decimal | None = None
    rank: int = 0
    node_uuid: str = ""
    series_key: str = ""
    sample_count: int = 0
    min_value: Decimal | None = None
    max_value: Decimal | None = None
    avg_value: Decimal | None = None
    last_value: Decimal | None = None
    last_step: int = 0
    artifact_id: str | None = None
    kind: str = ""
    logical_path: str = ""
    metadata_json: Mapping[str, object] | None = None
    dataset_version_id: str | None = None
    role: str = ""
    schema_hash: str = ""
    slice_ref: str = ""
    token_hash: str = ""
    scopes_json: tuple[object, ...] = ()
    batch_id: str = ""
    payload_hash: str = ""
    attempt_no: int = 0
    runner_exec_handle: str = ""
    runner_resource_id: str = ""
    runner_kind: str = ""
    assigned_node_uuids_json: tuple[object, ...] = ()
    assigned_gpu_alloc_ids_json: tuple[object, ...] = ()
    failure_type: str = ""
    failure_reason: str = ""
    exit_code: int | None = None
    wall_time: datetime | None = None
    last_wall_time: datetime | None = None
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    version: int = 0
    idempotency_key: str = ""
    created: bool = False

    @classmethod
    def from_dto(cls, model: str, value) -> "TrackingRecord":
        """从 Host 返回的 RecordDTO 构造统一记录；版本化模型严格校验并发版本。"""
        fields = value.fields
        if set(fields) != set(FIELDS[model]):
            raise ValueError(f"{model} Host 返回字段无效")
        version = int(fields.get("version") or 0)
        if model in VERSIONED and (type(value.version) is not int or value.version != version):
            raise ValueError(f"{model} Host 并发版本无效")
        return cls(
            model=model, id=str(value.key.id), project_id=str(fields.get("project_id") or ""),
            experiment_id=str(fields.get("experiment_id") or ""),
            job_id=_optional(fields.get("job_id")), attempt_id=_optional(fields.get("attempt_id")),
            run_id=_optional(fields.get("run_id")), name=str(fields.get("name") or ""),
            status=str(fields.get("status") or ""), state=str(fields.get("state") or ""),
            source=str(fields.get("source") or ""), framework=str(fields.get("framework") or ""),
            created_by_user_id=int(fields.get("created_by_user_id") or 0),
            tags_json=_mapping(fields.get("tags_json") or {}),
            params_hash=str(fields.get("params_hash") or ""),
            offline_resume_key=str(fields.get("offline_resume_key") or ""),
            key=str(fields.get("key") or ""), value_text=str(fields.get("value_text") or ""),
            value_type=str(fields.get("value_type") or ""), step=int(fields.get("step") or 0),
            value_decimal=(
                None if fields.get("value_decimal") is None
                else Decimal(str(fields["value_decimal"]))
            ), rank=int(fields.get("rank") or 0),
            node_uuid=str(fields.get("node_uuid") or ""),
            series_key=str(fields.get("series_key") or ""),
            sample_count=int(fields.get("sample_count") or 0),
            min_value=(
                None if fields.get("min_value") is None else Decimal(str(fields["min_value"]))
            ),
            max_value=(
                None if fields.get("max_value") is None else Decimal(str(fields["max_value"]))
            ),
            avg_value=(
                None if fields.get("avg_value") is None else Decimal(str(fields["avg_value"]))
            ),
            last_value=(
                None if fields.get("last_value") is None else Decimal(str(fields["last_value"]))
            ),
            last_step=int(fields.get("last_step") or 0),
            artifact_id=_optional(fields.get("artifact_id")), kind=str(fields.get("kind") or ""),
            logical_path=str(fields.get("logical_path") or ""),
            metadata_json=_mapping(fields.get("metadata_json") or {}),
            dataset_version_id=_optional(fields.get("dataset_version_id")),
            role=str(fields.get("role") or ""), schema_hash=str(fields.get("schema_hash") or ""),
            slice_ref=str(fields.get("slice_ref") or ""),
            token_hash=str(fields.get("token_hash") or ""),
            scopes_json=_tuple(fields.get("scopes_json") or []),
            batch_id=str(fields.get("batch_id") or ""),
            payload_hash=str(fields.get("payload_hash") or ""),
            attempt_no=int(fields.get("attempt_no") or 0),
            runner_exec_handle=str(fields.get("runner_exec_handle") or ""),
            runner_resource_id=str(fields.get("runner_resource_id") or ""),
            runner_kind=str(fields.get("runner_kind") or ""),
            assigned_node_uuids_json=_tuple(fields.get("assigned_node_uuids_json") or []),
            assigned_gpu_alloc_ids_json=_tuple(fields.get("assigned_gpu_alloc_ids_json") or []),
            failure_type=str(fields.get("failure_type") or ""),
            failure_reason=str(fields.get("failure_reason") or ""),
            exit_code=None if fields.get("exit_code") is None else int(fields["exit_code"]),
            wall_time=_time(fields.get("wall_time")),
            last_wall_time=_time(fields.get("last_wall_time")),
            expires_at=_time(fields.get("expires_at")), revoked_at=_time(fields.get("revoked_at")),
            started_at=_time(fields.get("started_at")), ended_at=_time(fields.get("ended_at")),
            finished_at=_time(fields.get("finished_at")), created_at=_time(fields.get("created_at")),
            updated_at=_time(fields.get("updated_at")), version=version,
            idempotency_key=str(fields.get("idempotency_key") or ""),
            created=bool(value.created),
        )


class TrackingRepository:
    """Tracking 通用仓储：按模型名的读取、幂等创建与 CAS 更新原语。"""

    __slots__ = ("data",)

    def __init__(self, data) -> None:
        """保存 DataClient 句柄。"""
        self.data = data

    def first(self, model: str, filters=(), *, ordering=()) -> TrackingRecord | None:
        """按过滤与排序读取指定模型首条记录；无命中返回 None。"""
        page = self.data.repository(model).list(DataQuery(
            filters=tuple(filters), ordering=tuple(ordering), page_size=1,
            select=FIELDS[model],
        ))
        return TrackingRecord.from_dto(model, page.records[0]) if page.records else None

    def get(self, model: str, record_id: str) -> TrackingRecord | None:
        """按主键读取指定模型记录；不存在返回 None。"""
        return self.first(model, (DataFilter("id", "eq", record_id),))

    def list(self, model: str, filters=(), *, ordering=(), maximum=500):
        """读取指定模型的记录列表；总数超过 maximum 抛错。"""
        page = self.data.repository(model).list(DataQuery(
            filters=tuple(filters), ordering=tuple(ordering), page_size=maximum,
            select=FIELDS[model],
        ))
        if page.total > maximum:
            raise ValueError(f"{model} 声明查询超过 {maximum} 条上限")
        return tuple(TrackingRecord.from_dto(model, value) for value in page.records)

    def page(self, model: str, filters=(), *, ordering=(), page=1, page_size=500):
        """分页读取指定模型记录；返回记录元组与总行数。"""
        result = self.data.repository(model).list(DataQuery(
            filters=tuple(filters), ordering=tuple(ordering), page=page,
            page_size=page_size, select=FIELDS[model],
        ))
        return (
            tuple(TrackingRecord.from_dto(model, value) for value in result.records),
            int(result.total),
        )

    def all(self, model: str, filters=(), *, ordering=(), maximum=10_000):
        """分页读取全部记录直至达到 maximum；超限抛错拒绝截断。"""
        records = []
        page_number = 1
        while True:
            page_size = min(500, maximum - len(records))
            if page_size <= 0:
                raise ValueError(f"{model} 声明查询超过 {maximum} 条上限")
            page = self.data.repository(model).list(DataQuery(
                filters=tuple(filters), ordering=tuple(ordering), page=page_number,
                page_size=page_size, select=FIELDS[model],
            ))
            records.extend(TrackingRecord.from_dto(model, value) for value in page.records)
            if len(records) >= page.total:
                return tuple(records)
            if len(records) >= maximum:
                raise ValueError(f"{model} 声明查询超过 {maximum} 条上限")
            page_number += 1

    def create(self, model: str, values: Mapping[str, object], *, write_key: str):
        """以幂等键创建指定模型记录。"""
        value = self.data.repository(model).create(
            CreateRecord(dict(values)), idempotency_key=write_key, select=FIELDS[model],
        )
        return TrackingRecord.from_dto(model, value)

    def update(self, current: TrackingRecord, changes: Mapping[str, object]):
        """以 CAS 更新版本化模型记录；非版本化模型抛错。"""
        if current.model not in VERSIONED:
            raise ValueError(f"{current.model} 不支持更新")
        value = self.data.repository(current.model).update(
            RecordKey(current.id), UpdateRecord(dict(changes)),
            expected_version=current.version, select=FIELDS[current.model],
        )
        return TrackingRecord.from_dto(current.model, value)

    def emit_event(
        self, *, event_type: str, aggregate_id: str, project_id: str,
        payload: Mapping[str, object], generation: object,
    ) -> None:
        """写入 Tracking 领域事件 outbox，幂等键由事件类型、聚合与代次派生。"""
        self.data.repository("JobOutboxEvent").create(
            CreateRecord({
                "aggregate_id": aggregate_id, "project_id": project_id,
                "event_type": event_type, "payload_json": dict(payload),
                "published": False,
            }),
            idempotency_key=stable_key(event_type, aggregate_id, generation),
            select=("event_type",),
        )

    def mirror_job_metric(
        self, *, job_id: str, project_id: str, step: int, name: str, value: Decimal,
    ) -> None:
        """把 Tracking 指标镜像到 TrainingJobMetric；同任务同步骤同名幂等跳过。"""
        repository = self.data.repository("TrainingJobMetric")
        page = repository.list(DataQuery(
            filters=(
                DataFilter("job_id", "eq", job_id), DataFilter("step", "eq", step),
                DataFilter("name", "eq", name),
            ), page_size=1, select=("job_id",),
        ))
        if page.records:
            return
        repository.create(
            CreateRecord({
                "job_id": job_id, "project_id": project_id, "step": step,
                "name": name, "value": value,
            }), idempotency_key=stable_key("tracking-job-metric", job_id, step, name),
            select=("job_id",),
        )


__all__ = ("TrackingRecord", "TrackingRepository", "stable_key")
