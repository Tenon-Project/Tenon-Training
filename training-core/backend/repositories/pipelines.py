"""流水线定义与运行的声明式持久化原语。"""

from __future__ import annotations

import hashlib

from src.plugin_sdk.data import (
    CreateRecord, DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord,
)

from .pipeline_definitions import PipelineDefinition
from .pipeline_records import (
    FIELDS, CacheRecord, ConditionalRecord, ContractRecord, EdgeRecord,
    PipelineRecord, RunRecord, StepRecord, StepRunRecord,
)

def key(prefix: str, *values: object) -> str:
    """以 SHA-256 摘要派生稳定的幂等键。"""
    digest = hashlib.sha256("\0".join(str(value) for value in values).encode()).hexdigest()
    return f"{prefix}:{digest}"


def one(repository, filters, fields):
    """读取满足过滤条件的第一条记录；无命中返回 None。"""
    result = repository.list(DataQuery(
        filters=tuple(filters), page_size=1, select=tuple(fields),
    ))
    return result.records[0] if result.records else None


def first(repository, filters, fields, *, ordering=()):
    """按排序读取首条记录；后续历史记录多于一条不算错误。

    ``many`` 刻意拒绝截断结果。最新记录投影不同：页大小刻意取 1，
    而底层集合可能包含任意数量的历史行。
    """
    result = repository.list(DataQuery(
        filters=tuple(filters), ordering=tuple(ordering), page_size=1,
        select=tuple(fields),
    ))
    return result.records[0] if result.records else None


def many(repository, filters, fields, *, ordering=(), maximum=500):
    """读取至多 maximum 条记录；总数超限时抛错拒绝截断。"""
    result = repository.list(DataQuery(
        filters=tuple(filters), ordering=tuple(ordering), page_size=maximum,
        select=tuple(fields),
    ))
    if result.total > maximum:
        raise ValueError(f"Pipeline 声明查询超过 {maximum} 条上限")
    return result.records


# 模型名到只读记录类型的显式映射表。
RECORD_TYPES = {
    "Pipeline": PipelineRecord, "PipelineStep": StepRecord, "PipelineEdge": EdgeRecord,
    "PipelineRun": RunRecord, "PipelineStepRun": StepRunRecord,
    "PipelineCacheEntry": CacheRecord, "PipelineStepContract": ContractRecord,
    "PipelineConditional": ConditionalRecord,
}


class PipelineRepository:
    """流水线仓储：按模型名的通用 CRUD 与流水线领域查询。"""

    __slots__ = ("data",)

    def __init__(self, data) -> None:
        """保存数据客户端。"""
        self.data = data

    def get(self, model: str, record_id: str):
        """按主键读取指定模型记录；不存在返回 None。"""
        value = one(
            self.data.repository(model), (DataFilter("id", "eq", record_id),), FIELDS[model],
        )
        return None if value is None else RECORD_TYPES[model].from_dto(value)

    def first(self, model: str, filters=(), *, ordering=()):
        """按过滤与排序读取指定模型首条记录；无命中返回 None。"""
        value = first(
            self.data.repository(model), filters, FIELDS[model], ordering=ordering,
        )
        return None if value is None else RECORD_TYPES[model].from_dto(value)

    def list(self, model: str, filters=(), *, ordering=(), maximum=500):
        """读取指定模型的记录列表，超过 maximum 抛错。"""
        values = many(
            self.data.repository(model), filters, FIELDS[model], ordering=ordering,
            maximum=maximum,
        )
        record_type = RECORD_TYPES[model]
        return tuple(record_type.from_dto(value) for value in values)

    def exists(self, model: str, filters=()) -> bool:
        """判断过滤条件下是否存在记录。"""
        return one(self.data.repository(model), filters, FIELDS[model]) is not None

    def create(self, model: str, values: dict, *, write_key: str):
        """幂等创建指定模型记录。"""
        value = self.data.repository(model).create(
            CreateRecord(values), idempotency_key=write_key, select=FIELDS[model],
        )
        return RECORD_TYPES[model].from_dto(value)

    def update(self, model: str, current, changes: dict):
        """以 CAS 更新指定模型记录字段。"""
        value = self.data.repository(model).update(
            RecordKey(current.id), UpdateRecord(changes), expected_version=current.row_version,
            select=FIELDS[model],
        )
        return RECORD_TYPES[model].from_dto(value)

    def delete(self, model: str, current) -> None:
        """以 CAS 删除指定模型记录。"""
        self.data.repository(model).delete(
            RecordKey(current.id), expected_version=current.row_version,
        )

    def pipeline(self, pipeline_id: str):
        """读取流水线定义记录；不存在返回 None。"""
        return self.get("Pipeline", pipeline_id)

    def steps(self, pipeline_id: str):
        """读取流水线全部步骤，按 order_index 排序。"""
        return self.list(
            "PipelineStep", (DataFilter("pipeline_id", "eq", pipeline_id),),
            ordering=(DataSort("order_index"), DataSort("id")),
        )

    def edges(self, pipeline_id: str):
        """读取流水线全部依赖边。"""
        return self.list(
            "PipelineEdge", (DataFilter("pipeline_id", "eq", pipeline_id),),
            ordering=(DataSort("created_at"), DataSort("id")),
        )

    def run(self, run_id: str):
        """读取流水线运行记录；不存在返回 None。"""
        return self.get("PipelineRun", run_id)

    def capture_definition(self, pipeline):
        """读取当前定义并往返序列化校验，返回冻结的流水线定义。"""
        definition = PipelineDefinition(pipeline.id, pipeline.project_id, pipeline.name, pipeline.version,
            self.steps(pipeline.id), self.edges(pipeline.id), self.conditionals(pipeline_id=pipeline.id),
            self.list('PipelineStepContract', (DataFilter('pipeline_id', 'eq', pipeline.id),)))
        return PipelineDefinition.from_payload(definition.to_payload(),
            pipeline_id=pipeline.id, project_id=pipeline.project_id)

    def definition_for_run(self, run):
        """读取运行时的定义快照并解析为流水线定义；无快照返回 None。"""
        from ..exceptions import NotFound

        row = one(self.data.repository('PipelineRun'), (DataFilter('id', 'eq', run.id),),
            ('definition_snapshot',))
        if row is None:
            raise NotFound('流水线运行不存在')
        value = row.fields['definition_snapshot']
        if value is None:
            return None
        return PipelineDefinition.from_payload(value, pipeline_id=run.pipeline_id, project_id=run.project_id)

    def step_runs(self, run_id: str):
        """读取流水线运行的全部步骤运行记录。"""
        return self.list(
            "PipelineStepRun", (DataFilter("pipeline_run_id", "eq", run_id),),
            ordering=(DataSort("created_at"), DataSort("id")),
        )

    def step_run(self, run_id: str, step_id: str):
        """读取运行内某步骤的运行记录；多于一条视为唯一性冲突。"""
        values = self.list("PipelineStepRun", (
            DataFilter("pipeline_run_id", "eq", run_id),
            DataFilter("pipeline_step_id", "eq", step_id),
        ), maximum=2)
        if len(values) > 1:
            raise ValueError("PipelineStepRun 唯一性冲突")
        return values[0] if values else None

    def step_run_for_job(self, job_id: str):
        """按任务反查步骤运行记录；一个任务只允许关联一条。"""
        values = self.list(
            "PipelineStepRun", (DataFilter("job_id", "eq", job_id),), maximum=2,
        )
        if len(values) > 1:
            raise ValueError("任务关联多个 PipelineStepRun")
        return values[0] if values else None

    def conditionals(self, *, pipeline_id: str | None = None, from_step_id: str | None = None):
        """读取条件分支，可按流水线与来源步骤过滤，按优先级倒序。"""
        filters = []
        if pipeline_id is not None:
            filters.append(DataFilter("pipeline_id", "eq", pipeline_id))
        if from_step_id is not None:
            filters.append(DataFilter("from_step_id", "eq", from_step_id))
        return self.list(
            "PipelineConditional", tuple(filters),
            ordering=(DataSort("priority", "desc"), DataSort("created_at"), DataSort("id")),
        )

    def emit_event(
        self, *, event_type: str, aggregate_id: str, project_id: str, payload: dict,
        generation: object,
    ) -> None:
        """写入流水线领域事件 outbox，幂等键由事件类型、聚合与代次派生。"""
        self.data.repository("JobOutboxEvent").create(
            CreateRecord({
                "aggregate_id": aggregate_id, "project_id": project_id,
                "event_type": event_type, "payload_json": payload, "published": False,
            }),
            idempotency_key=key(event_type, aggregate_id, generation),
            select=("event_type",),
        )


__all__ = (
    "CacheRecord", "ConditionalRecord", "ContractRecord", "EdgeRecord", "FIELDS",
    "PipelineRecord", "PipelineRepository", "RunRecord", "StepRecord", "StepRunRecord",
    "key",
)
