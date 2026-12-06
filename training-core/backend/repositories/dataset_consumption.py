"""Declared-data repository for dataset consumption profiles."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any, Mapping

from src.plugin_sdk.data import (
    CreateRecord,
    DataClient,
    DataFilter,
    DataQuery,
    DataSort,
    PageDTO,
    RecordDTO,
    RecordKey,
    UpdateRecord,
)


_FIELDS = frozenset({
    "project_id", "dataset_version_id", "provider_plugin_id", "template_id",
    "display_name", "data_entry_path", "entrypoint", "args_json",
    "environment_requirement", "validation_json", "created_at", "version",
})


def _text(value: object, *, field: str, maximum: int) -> str:
    if type(value) is not str:
        raise ValueError(f"{field} 必须是字符串")
    result = value.strip()
    if not result or len(result) > maximum:
        raise ValueError(f"{field} 无效")
    return result


def _json_object(value: object) -> Mapping[str, Any]:
    if type(value) is not dict:
        raise ValueError("validation_json 必须是对象")
    normalized = json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True))
    return MappingProxyType(normalized)


@dataclass(frozen=True, slots=True)
class DatasetConsumptionProfileRecord:
    id: str
    project_id: str
    dataset_version_id: str
    provider_plugin_id: str
    template_id: str
    display_name: str
    data_entry_path: str
    entrypoint: str
    args: tuple[str, ...]
    environment_requirement: str
    validation_summary: Mapping[str, Any]
    created_at: str
    version: int
    created: bool

    @classmethod
    def from_dto(cls, value: object) -> "DatasetConsumptionProfileRecord":
        if type(value) is not RecordDTO or value.relations or set(value.fields) != _FIELDS:
            raise ValueError("消费模板返回字段无效")
        if type(value.version) is not int or value.version < 0:
            raise ValueError("消费模板缺少并发版本")
        fields = value.fields
        args = fields["args_json"]
        if type(args) is not list or any(type(item) is not str for item in args):
            raise ValueError("消费模板 args 无效")
        created_at_value = fields["created_at"]
        if type(created_at_value) is datetime:
            created_at = created_at_value.isoformat()
        elif type(created_at_value) is str and created_at_value:
            created_at = created_at_value
        else:
            raise ValueError("消费模板 created_at 无效")
        return cls(
            id=str(value.key.id),
            project_id=str(fields["project_id"]),
            dataset_version_id=str(fields["dataset_version_id"]),
            provider_plugin_id=str(fields["provider_plugin_id"]),
            template_id=str(fields["template_id"]),
            display_name=str(fields["display_name"]),
            data_entry_path=str(fields["data_entry_path"]),
            entrypoint=str(fields["entrypoint"]),
            args=tuple(args),
            environment_requirement=str(fields["environment_requirement"] or ""),
            validation_summary=_json_object(fields["validation_json"]),
            created_at=created_at,
            version=value.version,
            created=value.created,
        )


@dataclass(frozen=True, slots=True)
class DatasetConsumptionProfileDraft:
    project_id: str
    dataset_version_id: str
    provider_plugin_id: str
    template_id: str
    display_name: str
    data_entry_path: str
    entrypoint: str
    args: tuple[str, ...]
    environment_requirement: str
    validation_summary: Mapping[str, Any]


class DatasetConsumptionRepository:
    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    @staticmethod
    def _filters(draft: DatasetConsumptionProfileDraft) -> tuple[DataFilter, ...]:
        return (
            DataFilter("dataset_version_id", "eq", draft.dataset_version_id),
            DataFilter("provider_plugin_id", "eq", draft.provider_plugin_id),
            DataFilter("template_id", "eq", draft.template_id),
        )

    @staticmethod
    def _values(draft: DatasetConsumptionProfileDraft) -> dict[str, object]:
        return {
            "project_id": draft.project_id,
            "dataset_version_id": draft.dataset_version_id,
            "provider_plugin_id": draft.provider_plugin_id,
            "template_id": draft.template_id,
            "display_name": draft.display_name,
            "data_entry_path": draft.data_entry_path,
            "entrypoint": draft.entrypoint,
            "args_json": list(draft.args),
            "environment_requirement": draft.environment_requirement,
            "validation_json": dict(draft.validation_summary),
        }

    def register(self, draft: DatasetConsumptionProfileDraft) -> DatasetConsumptionProfileRecord:
        if type(draft) is not DatasetConsumptionProfileDraft:
            raise TypeError("draft 类型无效")
        with self.__data.transaction() as transaction:
            repository = transaction.repository("DatasetConsumptionProfile")
            page = repository.list(DataQuery(filters=self._filters(draft), page_size=1))
            if type(page) is not PageDTO or page.total not in {0, 1} or len(page.records) != page.total:
                raise ValueError("消费模板自然键响应无效")
            values = self._values(draft)
            if page.records:
                current = DatasetConsumptionProfileRecord.from_dto(page.records[0])
                record = repository.update(
                    RecordKey(current.id),
                    UpdateRecord({
                        key: value
                        for key, value in values.items()
                        if key not in {"dataset_version_id", "provider_plugin_id", "template_id"}
                    }),
                    expected_version=current.version,
                )
            else:
                record = repository.create(
                    CreateRecord(values),
                    idempotency_key=(
                        f"consumption:{draft.dataset_version_id}:"
                        f"{draft.provider_plugin_id}:{draft.template_id}"
                    ),
                )
        return DatasetConsumptionProfileRecord.from_dto(record)

    def list_for_version(self, dataset_version_id: str) -> tuple[DatasetConsumptionProfileRecord, ...]:
        page = self.__data.repository("DatasetConsumptionProfile").list(DataQuery(
            filters=(DataFilter("dataset_version_id", "eq", dataset_version_id),),
            ordering=(DataSort("provider_plugin_id"), DataSort("template_id"), DataSort("id")),
            page_size=200,
        ))
        if type(page) is not PageDTO or page.total != len(page.records) or page.total > 200:
            raise ValueError("消费模板数量超过上限")
        return tuple(DatasetConsumptionProfileRecord.from_dto(item) for item in page.records)

    def get(self, profile_id: str) -> DatasetConsumptionProfileRecord | None:
        page = self.__data.repository("DatasetConsumptionProfile").list(DataQuery(
            filters=(DataFilter("id", "eq", profile_id),), page_size=1,
        ))
        if page.total not in {0, 1} or len(page.records) != page.total:
            raise ValueError("消费模板详情响应无效")
        return DatasetConsumptionProfileRecord.from_dto(page.records[0]) if page.records else None


__all__ = (
    "DatasetConsumptionProfileDraft",
    "DatasetConsumptionProfileRecord",
    "DatasetConsumptionRepository",
)
