"""Declared persistence primitives for pipeline definitions and runs."""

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
    digest = hashlib.sha256("\0".join(str(value) for value in values).encode()).hexdigest()
    return f"{prefix}:{digest}"


def one(repository, filters, fields):
    result = repository.list(DataQuery(
        filters=tuple(filters), page_size=1, select=tuple(fields),
    ))
    return result.records[0] if result.records else None


def first(repository, filters, fields, *, ordering=()):
    """Read the first ordered record without treating later records as an error.

    ``many`` deliberately rejects truncated results. A latest-record
    projection is different: the page size is intentionally one, while the
    underlying collection may contain an arbitrary number of historical rows.
    """
    result = repository.list(DataQuery(
        filters=tuple(filters), ordering=tuple(ordering), page_size=1,
        select=tuple(fields),
    ))
    return result.records[0] if result.records else None


def many(repository, filters, fields, *, ordering=(), maximum=500):
    result = repository.list(DataQuery(
        filters=tuple(filters), ordering=tuple(ordering), page_size=maximum,
        select=tuple(fields),
    ))
    if result.total > maximum:
        raise ValueError(f"Pipeline 声明查询超过 {maximum} 条上限")
    return result.records


RECORD_TYPES = {
    "Pipeline": PipelineRecord, "PipelineStep": StepRecord, "PipelineEdge": EdgeRecord,
    "PipelineRun": RunRecord, "PipelineStepRun": StepRunRecord,
    "PipelineCacheEntry": CacheRecord, "PipelineStepContract": ContractRecord,
    "PipelineConditional": ConditionalRecord,
}


class PipelineRepository:
    __slots__ = ("data",)

    def __init__(self, data) -> None:
        self.data = data

    def get(self, model: str, record_id: str):
        value = one(
            self.data.repository(model), (DataFilter("id", "eq", record_id),), FIELDS[model],
        )
        return None if value is None else RECORD_TYPES[model].from_dto(value)

    def first(self, model: str, filters=(), *, ordering=()):
        value = first(
            self.data.repository(model), filters, FIELDS[model], ordering=ordering,
        )
        return None if value is None else RECORD_TYPES[model].from_dto(value)

    def list(self, model: str, filters=(), *, ordering=(), maximum=500):
        values = many(
            self.data.repository(model), filters, FIELDS[model], ordering=ordering,
            maximum=maximum,
        )
        record_type = RECORD_TYPES[model]
        return tuple(record_type.from_dto(value) for value in values)

    def exists(self, model: str, filters=()) -> bool:
        return one(self.data.repository(model), filters, FIELDS[model]) is not None

    def create(self, model: str, values: dict, *, write_key: str):
        value = self.data.repository(model).create(
            CreateRecord(values), idempotency_key=write_key, select=FIELDS[model],
        )
        return RECORD_TYPES[model].from_dto(value)

    def update(self, model: str, current, changes: dict):
        value = self.data.repository(model).update(
            RecordKey(current.id), UpdateRecord(changes), expected_version=current.row_version,
            select=FIELDS[model],
        )
        return RECORD_TYPES[model].from_dto(value)

    def delete(self, model: str, current) -> None:
        self.data.repository(model).delete(
            RecordKey(current.id), expected_version=current.row_version,
        )

    def pipeline(self, pipeline_id: str):
        return self.get("Pipeline", pipeline_id)

    def steps(self, pipeline_id: str):
        return self.list(
            "PipelineStep", (DataFilter("pipeline_id", "eq", pipeline_id),),
            ordering=(DataSort("order_index"), DataSort("id")),
        )

    def edges(self, pipeline_id: str):
        return self.list(
            "PipelineEdge", (DataFilter("pipeline_id", "eq", pipeline_id),),
            ordering=(DataSort("created_at"), DataSort("id")),
        )

    def run(self, run_id: str):
        return self.get("PipelineRun", run_id)

    def capture_definition(self, pipeline):

        definition = PipelineDefinition(pipeline.id, pipeline.project_id, pipeline.name, pipeline.version,
            self.steps(pipeline.id), self.edges(pipeline.id), self.conditionals(pipeline_id=pipeline.id),
            self.list('PipelineStepContract', (DataFilter('pipeline_id', 'eq', pipeline.id),)))
        return PipelineDefinition.from_payload(definition.to_payload(),
            pipeline_id=pipeline.id, project_id=pipeline.project_id)

    def definition_for_run(self, run):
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
        return self.list(
            "PipelineStepRun", (DataFilter("pipeline_run_id", "eq", run_id),),
            ordering=(DataSort("created_at"), DataSort("id")),
        )

    def step_run(self, run_id: str, step_id: str):
        values = self.list("PipelineStepRun", (
            DataFilter("pipeline_run_id", "eq", run_id),
            DataFilter("pipeline_step_id", "eq", step_id),
        ), maximum=2)
        if len(values) > 1:
            raise ValueError("PipelineStepRun 唯一性冲突")
        return values[0] if values else None

    def step_run_for_job(self, job_id: str):
        values = self.list(
            "PipelineStepRun", (DataFilter("job_id", "eq", job_id),), maximum=2,
        )
        if len(values) > 1:
            raise ValueError("任务关联多个 PipelineStepRun")
        return values[0] if values else None

    def conditionals(self, *, pipeline_id: str | None = None, from_step_id: str | None = None):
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
