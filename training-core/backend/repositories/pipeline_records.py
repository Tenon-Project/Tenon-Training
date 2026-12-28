"""流水线各实体的 Host 字段契约与只读记录解析。"""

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
    """流水线步骤运行记录：任务关联、重试次数与起止时间。"""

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
        """从 Host 返回的 RecordDTO 构造步骤运行记录。"""
        f = verify(value, "PipelineStepRun")
        return cls(
            str(value.key.id), str(f["pipeline_run_id"]), str(f["pipeline_step_id"]),
            str(f["job_id"]) if f["job_id"] else None, str(f["state"]),
            int(f["retry_attempt"] or 0), time_value(f["started_at"]),
            time_value(f["finished_at"]), str(f["error_message"] or ""),
            time_value(f["created_at"]), time_value(f["updated_at"]), value.version,
        )


def time_value(value: object) -> datetime | None:
    """将 Host 返回的时间值解析为 datetime；空值返回 None。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def verify(value, model: str):
    """校验 Host 返回字段集与行版本一致，返回字段映射。"""
    fields = value.fields
    if set(fields) != set(FIELDS[model]) or fields["row_version"] != value.version:
        raise ValueError(f"{model} Host 返回字段无效")
    return fields


@dataclass(frozen=True, slots=True)
class PipelineRecord:
    """流水线定义记录，含结构校验结论。"""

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
        """从 Host 返回的 RecordDTO 构造流水线记录。"""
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
    """流水线步骤定义记录，含任务 spec 与排序。"""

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
        """从 Host 返回的 RecordDTO 构造步骤记录。"""
        f = verify(value, "PipelineStep")
        return cls(
            str(value.key.id), str(f["pipeline_id"]), str(f["name"]), str(f["step_key"]),
            str(f["description"] or ""), dict(f["job_spec_json"] or {}),
            int(f["retry_limit"] or 0), int(f["order_index"] or 0),
            time_value(f["created_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class EdgeRecord:
    """流水线依赖边记录：from/to 步骤对。"""

    id: str
    pipeline_id: str
    from_step_id: str
    to_step_id: str
    created_at: datetime | None
    row_version: int

    @classmethod
    def from_dto(cls, value):
        """从 Host 返回的 RecordDTO 构造依赖边记录。"""
        f = verify(value, "PipelineEdge")
        return cls(
            str(value.key.id), str(f["pipeline_id"]), str(f["from_step_id"]),
            str(f["to_step_id"]), time_value(f["created_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class RunRecord:
    """流水线运行记录：触发者、状态与起止时间。"""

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
        """从 Host 返回的 RecordDTO 构造流水线运行记录。"""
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
    """步骤级缓存条目记录：缓存键、产物 URI 与过期时间。"""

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
        """从 Host 返回的 RecordDTO 构造缓存条目记录。"""
        f = verify(value, "PipelineCacheEntry")
        return cls(
            str(value.key.id), str(f["pipeline_id"]), str(f["project_id"]),
            str(f["step_key"]), str(f["cache_key"]), str(f["job_id"]),
            str(f["artifact_uri"] or ""), dict(f["cache_value_json"] or {}),
            time_value(f["expires_at"]), time_value(f["created_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class ContractRecord:
    """步骤输入/输出约束记录：schema 与产物 URI 模式。"""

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
        """从 Host 返回的 RecordDTO 构造步骤约束记录。"""
        f = verify(value, "PipelineStepContract")
        return cls(
            str(value.key.id), str(f["pipeline_step_id"]), str(f["pipeline_id"]),
            str(f["project_id"]), str(f["contract_type"]), str(f["name"]),
            dict(f["schema_json"] or {}), str(f["artifact_uri_pattern"] or ""),
            bool(f["required"]), time_value(f["created_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class ConditionalRecord:
    """条件分支记录：条件表达式、类型与优先级。"""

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
        """从 Host 返回的 RecordDTO 构造条件分支记录。"""
        f = verify(value, "PipelineConditional")
        return cls(
            str(value.key.id), str(f["pipeline_id"]), str(f["from_step_id"]),
            str(f["to_step_id"]), str(f["condition_expr"] or ""),
            str(f["condition_type"]), int(f["priority"] or 0),
            time_value(f["created_at"]), value.version,
        )
