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
    """校验标识文本非空且未超长。

    Raises:
        ValueError: 文本为空或超长。
    """
    text = str(value or "").strip()
    if not text or len(text) > _MAX_IDENTIFIER_LENGTH:
        raise ValueError(f"{field} 无效")
    return text


def _timestamp(value: object) -> str | None:
    """把时间字段归一为 ISO 文本，空值归一为 None。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _freeze_json(value: object) -> object:
    """把 JSON 结构递归转为不可变形态（映射与元组）。"""
    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _freeze_json(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_json(item) for item in value)
    return value


def _spec_json(value: object) -> Mapping[str, object]:
    """把环境规格归一为键排序的不可变映射。

    Raises:
        ValueError: 规格不是映射或含不可序列化内容。
    """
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
    """环境预设版本的只读视图。

    Attributes:
        id: 版本 ID。
        preset_id: 所属环境预设 ID。
        project_id: 所属项目 ID。
        version: 正整数版本号。
        kind: 运行器类型。
        spec_json: 不可变的环境规格映射。
        created_by_id: 创建者用户 ID。
        created_at: 创建时间 ISO 文本。
    """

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
        """从宿主数据记录构造只读视图，校验版本号与规格格式。

        Raises:
            ValueError: 版本号非正整数或环境规格格式非法。
        """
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
    """环境预设版本的分页只读视图。

    Attributes:
        records: 当前页记录。
        total: 总条数。
        page: 当前页码。
        page_size: 每页条数。
    """

    records: tuple[EnvPresetVersionReadRecord, ...]
    total: int
    page: int
    page_size: int

    @classmethod
    def from_dto(cls, page: PageDTO) -> "EnvPresetVersionReadPage":
        """从宿主分页响应构造只读视图。"""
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
        """绑定插件声明式数据客户端。"""
        self.__data = data

    def list_for_preset(
        self,
        project_id: object,
        preset_id: object,
        *,
        page: int = 1,
        page_size: int = 50,
    ) -> EnvPresetVersionReadPage:
        """分页列出指定环境预设的版本，按版本号升序。

        Args:
            project_id: 项目 ID，用于跨项目拒绝。
            preset_id: 环境预设 ID。
            page: 页码，从 1 开始。
            page_size: 每页条数，上限 200。

        Returns:
            版本分页视图。

        Raises:
            ValueError: 分页参数越界。
        """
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
        """在项目范围内按 ID 读取单个环境预设版本。

        Returns:
            匹配的版本记录；不存在时返回 ``None``。
        """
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
