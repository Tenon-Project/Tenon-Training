"""用于重试或克隆训练任务的声明式源任务快照。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Mapping

from src.plugin_sdk.data import DataClient, RecordDTO, RecordKey
from ..repro_bundle import public_repro_bundle


_FIELDS = frozenset({
    "project_id", "experiment_id", "state", "actual_gpu_hours", "parent_job_id",
    "retry_attempt", "env_preset_version_id", "code_snapshot_id", "source_workspace_id",
    "dataset_version_ids_json", "entrypoint", "args_json", "env_vars_json",
    "secret_refs_json", "secret_bindings_json", "service_endpoints_json", "working_dir",
    "gpu_request_json", "node_constraint_json", "priority", "timeout_seconds",
    "max_runtime_seconds", "repro_bundle_json", "auto_retry_enabled",
    "auto_retry_max_attempts", "auto_retry_backoff_seconds",
    "auto_retry_failure_types_json",
})


def _json(value: object, expected: type, *, field: str):
    """校验并深拷贝指定类型的 JSON 字段，序列化往返保证不可变。"""
    if type(value) is not expected:
        raise ValueError(f"{field} Host JSON 类型无效")
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} Host JSON 无效") from exc


def _optional_id(value: object) -> str | None:
    """把空值（None 或空串）规范化为 None，其余转为字符串。"""
    return None if value in (None, "") else str(value)


@dataclass(frozen=True, slots=True)
class ResubmissionSource:
    """可重试/克隆的源任务声明：启动参数、资源、Secret 引用与自动重试配置。"""

    id: str
    project_id: str
    experiment_id: str
    state: str
    actual_gpu_hours: Decimal | None
    parent_job_id: str | None
    retry_attempt: int
    env_preset_version_id: str
    code_snapshot_id: str | None
    source_workspace_id: str | None
    dataset_version_ids: tuple[str, ...]
    entrypoint: str
    args: tuple[str, ...]
    env_vars: Mapping[str, object]
    secret_refs: tuple[str, ...]
    secret_bindings: tuple[Mapping[str, str], ...]
    service_endpoints: tuple[Mapping[str, object], ...]
    working_dir: str
    gpu_request: Mapping[str, object]
    node_constraint: Mapping[str, object]
    priority: int
    timeout_seconds: int
    max_runtime_seconds: int
    repro_bundle: Mapping[str, object]
    auto_retry_enabled: bool
    auto_retry_max_attempts: int
    auto_retry_backoff_seconds: int
    auto_retry_failure_types: tuple[str, ...]

    @classmethod
    def from_dto(cls, value: object) -> "ResubmissionSource":
        """从 Host 返回的 RecordDTO 构造源任务快照，严格校验 JSON 与整数类型。"""
        if type(value) is not RecordDTO or value.relations or set(value.fields) != _FIELDS:
            raise ValueError("TrainingJob resubmit Host 返回字段无效")
        fields = value.fields
        list_fields = {
            name: _json(fields[name], list, field=name)
            for name in (
                "dataset_version_ids_json", "args_json", "secret_refs_json",
                "secret_bindings_json", "service_endpoints_json",
                "auto_retry_failure_types_json",
            )
        }
        dict_fields = {
            name: _json(fields[name], dict, field=name)
            for name in (
                "env_vars_json", "gpu_request_json", "node_constraint_json", "repro_bundle_json",
            )
        }
        if any(type(item) is not str for item in (
            *list_fields["dataset_version_ids_json"], *list_fields["args_json"],
            *list_fields["secret_refs_json"], *list_fields["auto_retry_failure_types_json"],
        )):
            raise ValueError("TrainingJob resubmit 字符串数组无效")
        if any(type(item) is not dict for item in (
            *list_fields["secret_bindings_json"], *list_fields["service_endpoints_json"],
        )):
            raise ValueError("TrainingJob resubmit 对象数组无效")
        actual = fields["actual_gpu_hours"]
        actual_gpu_hours = None if actual is None else Decimal(str(actual))
        integers = {}
        for name in (
            "retry_attempt", "priority", "timeout_seconds", "max_runtime_seconds",
            "auto_retry_max_attempts", "auto_retry_backoff_seconds",
        ):
            if type(fields[name]) is not int:
                raise ValueError(f"{name} 无效")
            integers[name] = fields[name]
        if type(fields["auto_retry_enabled"]) is not bool:
            raise ValueError("auto_retry_enabled 无效")
        return cls(
            id=str(value.key.id), project_id=str(fields["project_id"]),
            experiment_id=str(fields["experiment_id"]), state=str(fields["state"]),
            actual_gpu_hours=actual_gpu_hours, parent_job_id=_optional_id(fields["parent_job_id"]),
            retry_attempt=integers["retry_attempt"],
            env_preset_version_id=str(fields["env_preset_version_id"]),
            code_snapshot_id=_optional_id(fields["code_snapshot_id"]),
            source_workspace_id=_optional_id(fields["source_workspace_id"]),
            dataset_version_ids=tuple(list_fields["dataset_version_ids_json"]),
            entrypoint=str(fields["entrypoint"]), args=tuple(list_fields["args_json"]),
            env_vars=MappingProxyType(dict_fields["env_vars_json"]),
            secret_refs=tuple(list_fields["secret_refs_json"]),
            secret_bindings=tuple(MappingProxyType(item) for item in list_fields["secret_bindings_json"]),
            service_endpoints=tuple(MappingProxyType(item) for item in list_fields["service_endpoints_json"]),
            working_dir=str(fields["working_dir"]),
            gpu_request=MappingProxyType(dict_fields["gpu_request_json"]),
            node_constraint=MappingProxyType(dict_fields["node_constraint_json"]),
            priority=integers["priority"], timeout_seconds=integers["timeout_seconds"],
            max_runtime_seconds=integers["max_runtime_seconds"],
            repro_bundle=MappingProxyType(public_repro_bundle(dict_fields["repro_bundle_json"])),
            auto_retry_enabled=fields["auto_retry_enabled"],
            auto_retry_max_attempts=integers["auto_retry_max_attempts"],
            auto_retry_backoff_seconds=integers["auto_retry_backoff_seconds"],
            auto_retry_failure_types=tuple(list_fields["auto_retry_failure_types_json"]),
        )


class ResubmissionRepository:
    """重试/克隆源任务读取仓储。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """要求传入精确类型的 DataClient，防止误用鸭子类型对象。"""
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def get(self, job_id: object) -> ResubmissionSource | None:
        """按任务 ID 读取重试/克隆源快照；任务不存在返回 None。"""
        record = self.__data.repository("TrainingJob").get(
            key=RecordKey(str(job_id)), select=tuple(sorted(_FIELDS)),
        )
        return ResubmissionSource.from_dto(record) if record is not None else None


__all__ = ("ResubmissionRepository", "ResubmissionSource")
