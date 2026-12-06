from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


FIELDS = {
    "Pipeline": (
        "project_id", "name", "description", "created_by_user_id", "version", "is_valid",
        "validation_error", "created_at", "updated_at", "row_version", "idempotency_key",
    ),
    "PipelineStep": (
        "pipeline_id", "name", "step_key", "description", "job_spec_json", "retry_limit",
        "order_index", "created_at", "row_version", "idempotency_key",
    ),
    "PipelineEdge": (
        "pipeline_id", "from_step_id", "to_step_id", "created_at", "row_version",
        "idempotency_key",
    ),
    "PipelineRun": (
        "pipeline_id", "project_id", "experiment_id", "triggered_by_user_id",
        "triggered_by_is_superuser", "state",
        "started_at", "finished_at", "error_message", "created_at", "updated_at",
        "row_version", "idempotency_key",
    ),
    "PipelineStepRun": (
        "pipeline_run_id", "pipeline_step_id", "job_id", "state", "retry_attempt",
        "started_at", "finished_at", "error_message", "created_at", "updated_at",
        "row_version", "idempotency_key",
    ),
    "PipelineCacheEntry": (
        "pipeline_id", "project_id", "step_key", "cache_key", "job_id", "artifact_uri",
        "cache_value_json", "expires_at", "created_at", "row_version", "idempotency_key",
    ),
    "PipelineStepContract": (
        "pipeline_step_id", "pipeline_id", "project_id", "contract_type", "name",
        "schema_json", "artifact_uri_pattern", "required", "created_at", "row_version",
        "idempotency_key",
    ),
    "PipelineConditional": (
        "pipeline_id", "from_step_id", "to_step_id", "condition_expr", "condition_type",
        "priority", "created_at", "row_version", "idempotency_key",
    ),
}


@dataclass(frozen=True, slots=True)
class StepRunRecord:
    id: str
    pipeline_run_id: str
    pipeline_step_id: str
    job_id: str | None
    state: str
    retry_attempt: int
    started_at: datetime | None
    finished_at: datetime | None
    error_message: str
    created_at: datetime | None
    updated_at: datetime | None
    row_version: int

    @classmethod
    def from_dto(cls, value):
        f = verify(value, "PipelineStepRun")
        return cls(
            str(value.key.id), str(f["pipeline_run_id"]), str(f["pipeline_step_id"]),
            str(f["job_id"]) if f["job_id"] else None, str(f["state"]),
            int(f["retry_attempt"] or 0), time_value(f["started_at"]),
            time_value(f["finished_at"]), str(f["error_message"] or ""),
            time_value(f["created_at"]), time_value(f["updated_at"]), value.version,
        )


def time_value(value: object) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def verify(value, model: str):
    fields = value.fields
    if set(fields) != set(FIELDS[model]) or fields["row_version"] != value.version:
        raise ValueError(f"{model} Host 返回字段无效")
    return fields


@dataclass(frozen=True, slots=True)
class PipelineRecord:
    id: str
    project_id: str
    name: str
    description: str
    created_by_user_id: int
    version: int
    is_valid: bool
    validation_error: str | None
    created_at: datetime | None
    updated_at: datetime | None
    row_version: int

    @classmethod
    def from_dto(cls, value):
        f = verify(value, "Pipeline")
        return cls(
            str(value.key.id), str(f["project_id"]), str(f["name"]),
            str(f["description"] or ""), int(f["created_by_user_id"]), int(f["version"]),
            bool(f["is_valid"]),
            str(f["validation_error"]) if f["validation_error"] else None,
            time_value(f["created_at"]), time_value(f["updated_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class StepRecord:
    id: str
    pipeline_id: str
    name: str
    step_key: str
    description: str
    job_spec_json: dict
    retry_limit: int
    order_index: int
    created_at: datetime | None
    row_version: int

    @classmethod
    def from_dto(cls, value):
        f = verify(value, "PipelineStep")
        return cls(
            str(value.key.id), str(f["pipeline_id"]), str(f["name"]), str(f["step_key"]),
            str(f["description"] or ""), dict(f["job_spec_json"] or {}),
            int(f["retry_limit"] or 0), int(f["order_index"] or 0),
            time_value(f["created_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class EdgeRecord:
    id: str
    pipeline_id: str
    from_step_id: str
    to_step_id: str
    created_at: datetime | None
    row_version: int

    @classmethod
    def from_dto(cls, value):
        f = verify(value, "PipelineEdge")
        return cls(
            str(value.key.id), str(f["pipeline_id"]), str(f["from_step_id"]),
            str(f["to_step_id"]), time_value(f["created_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class RunRecord:
    id: str
    pipeline_id: str
    project_id: str
    experiment_id: str | None
    triggered_by_user_id: int
    triggered_by_is_superuser: bool
    state: str
    started_at: datetime | None
    finished_at: datetime | None
    error_message: str
    created_at: datetime | None
    updated_at: datetime | None
    row_version: int

    @classmethod
    def from_dto(cls, value):
        f = verify(value, "PipelineRun")
        return cls(
            str(value.key.id), str(f["pipeline_id"]), str(f["project_id"]),
            str(f["experiment_id"]) if f["experiment_id"] else None,
            int(f["triggered_by_user_id"]), bool(f["triggered_by_is_superuser"]),
            str(f["state"]), time_value(f["started_at"]),
            time_value(f["finished_at"]), str(f["error_message"] or ""),
            time_value(f["created_at"]), time_value(f["updated_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class CacheRecord:
    id: str
    pipeline_id: str
    project_id: str
    step_key: str
    cache_key: str
    job_id: str
    artifact_uri: str
    cache_value_json: dict
    expires_at: datetime | None
    created_at: datetime | None
    row_version: int

    @classmethod
    def from_dto(cls, value):
        f = verify(value, "PipelineCacheEntry")
        return cls(
            str(value.key.id), str(f["pipeline_id"]), str(f["project_id"]),
            str(f["step_key"]), str(f["cache_key"]), str(f["job_id"]),
            str(f["artifact_uri"] or ""), dict(f["cache_value_json"] or {}),
            time_value(f["expires_at"]), time_value(f["created_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class ContractRecord:
    id: str
    pipeline_step_id: str
    pipeline_id: str
    project_id: str
    contract_type: str
    name: str
    schema_json: dict
    artifact_uri_pattern: str
    required: bool
    created_at: datetime | None
    row_version: int

    @classmethod
    def from_dto(cls, value):
        f = verify(value, "PipelineStepContract")
        return cls(
            str(value.key.id), str(f["pipeline_step_id"]), str(f["pipeline_id"]),
            str(f["project_id"]), str(f["contract_type"]), str(f["name"]),
            dict(f["schema_json"] or {}), str(f["artifact_uri_pattern"] or ""),
            bool(f["required"]), time_value(f["created_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class ConditionalRecord:
    id: str
    pipeline_id: str
    from_step_id: str
    to_step_id: str
    condition_expr: str
    condition_type: str
    priority: int
    created_at: datetime | None
    row_version: int

    @classmethod
    def from_dto(cls, value):
        f = verify(value, "PipelineConditional")
        return cls(
            str(value.key.id), str(f["pipeline_id"]), str(f["from_step_id"]),
            str(f["to_step_id"]), str(f["condition_expr"] or ""),
            str(f["condition_type"]), int(f["priority"] or 0),
            time_value(f["created_at"]), value.version,
        )
