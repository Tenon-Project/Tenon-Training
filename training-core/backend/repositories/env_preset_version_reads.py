"""训练 EnvPresetVersion 的 SDK V3 项目范围只读仓储。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Mapping

from src.plugin_sdk.data import DataFilter, DataQuery, DataSort, PageDTO, RecordDTO


_MAX_IDENTIFIER_LENGTH = 64
_MAX_PAGE_SIZE = 200


def _identifier(value: object, *, field: str) -> str:
    text = str(value or "").strip()
    if not text or len(text) > _MAX_IDENTIFIER_LENGTH:
        raise ValueError(f"{field} 无效")
    return text


def _timestamp(value: object) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _freeze_json(value: object) -> object:
    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _freeze_json(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_json(item) for item in value)
    return value


def _spec_json(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError("环境规格格式无效")
    try:
        normalized = json.loads(json.dumps(dict(value), ensure_ascii=False, sort_keys=True))
    except (TypeError, ValueError) as exc:
        raise ValueError("环境规格格式无效") from exc
    if not isinstance(normalized, dict):
        raise ValueError("环境规格格式无效")
    frozen = _freeze_json(normalized)
    if not isinstance(frozen, Mapping):
        raise ValueError("环境规格格式无效")
    return frozen


@dataclass(frozen=True)
class EnvPresetVersionReadRecord:
    id: str
    preset_id: str
    project_id: str
    version: int
    kind: str
    spec_json: Mapping[str, object]
    created_by_id: int
    created_at: str | None

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "EnvPresetVersionReadRecord":
        fields = record.fields
        version = fields["version"]
        if isinstance(version, bool):
            raise ValueError("环境版本号无效")
        try:
            normalized_version = int(version)
        except (TypeError, ValueError) as exc:
            raise ValueError("环境版本号无效") from exc
        if normalized_version <= 0:
            raise ValueError("环境版本号无效")
        return cls(
            id=str(record.key.id),
            preset_id=str(fields["preset_id"]),
            project_id=str(fields["project_id"]),
            version=normalized_version,
            kind=str(fields["kind"]),
            spec_json=_spec_json(fields.get("spec_json")),
            created_by_id=int(fields["created_by_id"]),
            created_at=_timestamp(fields.get("created_at")),
        )


@dataclass(frozen=True)
class EnvPresetVersionReadPage:
    records: tuple[EnvPresetVersionReadRecord, ...]
    total: int
    page: int
    page_size: int

    @classmethod
    def from_dto(cls, page: PageDTO) -> "EnvPresetVersionReadPage":
        return cls(
            records=tuple(EnvPresetVersionReadRecord.from_dto(record) for record in page.records),
            total=int(page.total),
            page=int(page.page),
            page_size=int(page.page_size),
        )


class EnvPresetVersionReadRepository:
    """固定读取项目内环境版本，供任务提交与 Runner 解析迁移使用。"""

    __slots__ = ("__data",)

    def __init__(self, data):
        self.__data = data

    def list_for_preset(
        self,
        project_id: object,
        preset_id: object,
        *,
        page: int = 1,
        page_size: int = 50,
    ) -> EnvPresetVersionReadPage:
        normalized_page = int(page)
        normalized_page_size = int(page_size)
        if normalized_page < 1 or not 1 <= normalized_page_size <= _MAX_PAGE_SIZE:
            raise ValueError("分页参数无效")
        result = self.__data.repository("EnvPresetVersion").list(DataQuery(
            filters=(
                DataFilter("project_id", "eq", _identifier(project_id, field="project_id")),
                DataFilter("preset_id", "eq", _identifier(preset_id, field="preset_id")),
            ),
            ordering=(DataSort("version", "asc"), DataSort("id", "asc")),
            page=normalized_page,
            page_size=normalized_page_size,
        ))
        return EnvPresetVersionReadPage.from_dto(result)

    def get_for_project(
        self,
        project_id: object,
        env_preset_version_id: object,
    ) -> EnvPresetVersionReadRecord | None:
        page = self.__data.repository("EnvPresetVersion").list(DataQuery(
            filters=(
                DataFilter("project_id", "eq", _identifier(project_id, field="project_id")),
                DataFilter("id", "eq", _identifier(env_preset_version_id, field="env_preset_version_id")),
            ),
            page_size=1,
        ))
        return EnvPresetVersionReadRecord.from_dto(page.records[0]) if page.records else None


__all__ = (
    "EnvPresetVersionReadPage",
    "EnvPresetVersionReadRecord",
    "EnvPresetVersionReadRepository",
)
