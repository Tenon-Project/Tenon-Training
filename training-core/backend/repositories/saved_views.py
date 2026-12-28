"""保存运行视图的 SDK V3 声明式数据仓储。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any, Mapping

from src.plugin_sdk.data import (
    CreateRecord,
    DataFilter,
    DataPredicate,
    DataQuery,
    DataSort,
    NamedQueryRequest,
    PageDTO,
    RecordDTO,
    RecordKey,
    ScalarResultDTO,
    UpdateRecord,
)


_MAX_IDENTIFIER_LENGTH = 64
_MAX_NAME_LENGTH = 200
_MAX_PAGE_SIZE = 200
_MAX_COLUMNS = 50
_MAX_COLUMN_LENGTH = 160
_COUNT_QUERY_NAME = "saved_views_by_project_count"


def _required_text(value: object, *, field: str, maximum: int) -> str:
    """校验必填文本：去空白、非空且长度受限。"""
    text = str(value or "").strip()
    if not text or len(text) > maximum:
        raise ValueError(f"{field} 无效")
    return text


def _optional_text(value: object, *, field: str, maximum: int) -> str:
    """校验可选文本：允许空串但长度受限。"""
    text = str(value or "").strip()
    if len(text) > maximum:
        raise ValueError(f"{field} 过长")
    return text


def _positive_user_id(value: object) -> int:
    """校验用户 ID：拒绝 bool 与非正整数。"""
    if isinstance(value, bool):
        raise ValueError("owner_user_id 无效")
    try:
        user_id = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("owner_user_id 无效") from exc
    if user_id <= 0:
        raise ValueError("owner_user_id 无效")
    return user_id


def _json_mapping(value: Mapping[str, Any], *, field: str, maximum_bytes: int) -> Mapping[str, Any]:
    """把 JSON 对象规范化为只读 Mapping 并校验累计字节数。"""
    if not isinstance(value, Mapping):
        raise TypeError(f"{field} 必须是对象")
    try:
        normalized = json.loads(json.dumps(dict(value), ensure_ascii=False, sort_keys=True))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} 必须是 JSON 对象") from exc
    if not isinstance(normalized, dict) or len(json.dumps(normalized, ensure_ascii=False).encode("utf-8")) > maximum_bytes:
        raise ValueError(f"{field} 无效")
    return MappingProxyType(normalized)


def _columns(value: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    """校验列名数组：数量与非空长度受限。"""
    if isinstance(value, str) or not isinstance(value, (tuple, list)):
        raise TypeError("columns 必须是字符串数组")
    values = tuple(str(item or "") for item in value)
    if len(values) > _MAX_COLUMNS or any(not item or len(item) > _MAX_COLUMN_LENGTH for item in values):
        raise ValueError("columns 无效")
    return values


def _timestamp(value: object) -> str | None:
    """把时间值规范化为 ISO 文本；空值返回 None。"""
    if value in (None, ""):
        return None
    return value.isoformat() if isinstance(value, datetime) else str(value)


@dataclass(slots=True)
class SavedViewDraft:
    """创建保存视图的草稿字段，构造时即完成校验与规范化。"""

    project_id: str
    owner_user_id: int
    name: str
    query: Mapping[str, Any]
    columns: tuple[str, ...]
    chart_config: Mapping[str, Any]
    experiment_id: str = ""
    is_shared: bool = False

    def __post_init__(self):
        """校验并规范化全部草稿字段。"""
        self.project_id = _required_text(self.project_id, field="project_id", maximum=_MAX_IDENTIFIER_LENGTH)
        self.owner_user_id = _positive_user_id(self.owner_user_id)
        self.name = _required_text(self.name, field="name", maximum=_MAX_NAME_LENGTH)
        self.query = _json_mapping(self.query, field="query", maximum_bytes=16_000)
        self.columns = _columns(self.columns)
        self.chart_config = _json_mapping(self.chart_config, field="chart_config", maximum_bytes=10_000)
        self.experiment_id = _optional_text(self.experiment_id, field="experiment_id", maximum=_MAX_IDENTIFIER_LENGTH)
        self.is_shared = bool(self.is_shared)


@dataclass(slots=True)
class SavedViewUpdate:
    """保存视图的增量更新字段；None 表示不修改。"""

    name: str | None = None
    query: Mapping[str, Any] | None = None
    columns: tuple[str, ...] | None = None
    chart_config: Mapping[str, Any] | None = None
    is_shared: bool | None = None

    def __post_init__(self):
        """校验并规范化非 None 的更新字段。"""
        if self.name is not None:
            self.name = _required_text(self.name, field="name", maximum=_MAX_NAME_LENGTH)
        if self.query is not None:
            self.query = _json_mapping(self.query, field="query", maximum_bytes=16_000)
        if self.columns is not None:
            self.columns = _columns(self.columns)
        if self.chart_config is not None:
            self.chart_config = _json_mapping(self.chart_config, field="chart_config", maximum_bytes=10_000)
        if self.is_shared is not None:
            self.is_shared = bool(self.is_shared)

    def values(self) -> dict[str, object]:
        """把非 None 的更新字段映射为存储字段名键值。"""
        values: dict[str, object] = {}
        if self.name is not None:
            values["name"] = self.name
        if self.query is not None:
            values["query_json"] = dict(self.query)
        if self.columns is not None:
            values["columns_json"] = list(self.columns)
        if self.chart_config is not None:
            values["chart_config_json"] = dict(self.chart_config)
        if self.is_shared is not None:
            values["is_shared"] = self.is_shared
        return values


@dataclass(frozen=True)
class SavedViewRecord:
    """保存视图只读记录：查询条件、列、图表配置与共享状态。"""

    id: str
    project_id: str
    experiment_id: str | None
    name: str
    query: Mapping[str, Any]
    columns: tuple[str, ...]
    chart_config: Mapping[str, Any]
    owner_user_id: int
    is_shared: bool
    created_at: str | None
    updated_at: str | None
    version: int
    created: bool

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "SavedViewRecord":
        """从 Host 返回的 RecordDTO 构造视图记录，严格校验 JSON 与并发版本。"""
        if record.version is None:
            raise ValueError("保存视图缺少并发版本")
        fields = record.fields
        query = fields.get("query_json")
        chart_config = fields.get("chart_config_json")
        columns = fields.get("columns_json")
        if not isinstance(query, Mapping) or not isinstance(chart_config, Mapping) or not isinstance(columns, (tuple, list)):
            raise ValueError("保存视图 JSON 字段无效")
        experiment_id = fields.get("experiment_id")
        return cls(
            id=str(record.key.id),
            project_id=str(fields["project_id"]),
            experiment_id=str(experiment_id) if experiment_id not in (None, "") else None,
            name=str(fields["name"]),
            query=_json_mapping(query, field="query", maximum_bytes=16_000),
            columns=_columns(tuple(str(item or "") for item in columns)),
            chart_config=_json_mapping(chart_config, field="chart_config", maximum_bytes=10_000),
            owner_user_id=_positive_user_id(fields["owner_user_id"]),
            is_shared=bool(fields["is_shared"]),
            created_at=_timestamp(fields.get("created_at")),
            updated_at=_timestamp(fields.get("updated_at")),
            version=int(record.version),
            created=record.created,
        )


@dataclass(frozen=True)
class SavedViewPage:
    """保存视图分页结果。"""

    records: tuple[SavedViewRecord, ...]
    total: int
    page: int
    page_size: int

    @classmethod
    def from_dto(cls, page: PageDTO) -> "SavedViewPage":
        """从 Host 分页响应构造视图分页结果。"""
        return cls(
            records=tuple(SavedViewRecord.from_dto(record) for record in page.records),
            total=int(page.total),
            page=int(page.page),
            page_size=int(page.page_size),
        )


class SavedViewRepository:
    """保存视图流程实际使用的、固定的 V3 数据操作。"""

    __slots__ = ("__data",)

    def __init__(self, data):
        """保存 DataClient 句柄。"""
        self.__data = data

    def _repository(self, transaction=None):
        """返回 RunSavedView 数据仓储句柄；可指定事务上下文。"""
        data = transaction or self.__data
        return data.repository("RunSavedView")

    @staticmethod
    def _project_filters(
        project_id: str,
        *,
        owner_user_id: int | None = None,
        view_id: str | None = None,
        name: str | None = None,
        shared_only: bool = False,
    ) -> tuple[DataFilter, ...]:
        """构造项目作用域过滤条件，可选按所有者、ID、名称与共享状态过滤。"""
        filters = [DataFilter("project_id", "eq", _required_text(project_id, field="project_id", maximum=_MAX_IDENTIFIER_LENGTH))]
        if owner_user_id is not None:
            filters.append(DataFilter("owner_user_id", "eq", _positive_user_id(owner_user_id)))
        if view_id is not None:
            filters.append(DataFilter("id", "eq", _required_text(view_id, field="view_id", maximum=_MAX_IDENTIFIER_LENGTH)))
        if name is not None:
            filters.append(DataFilter("name", "eq", _required_text(name, field="name", maximum=_MAX_NAME_LENGTH)))
        if shared_only:
            filters.append(DataFilter("is_shared", "eq", True))
        return tuple(filters)

    @staticmethod
    def _visibility_predicate(viewer_user_id: int) -> DataPredicate:
        """构造可见性判定：本人拥有或已共享的视图。"""
        return DataPredicate.any_of(
            DataFilter("owner_user_id", "eq", _positive_user_id(viewer_user_id)),
            DataFilter("is_shared", "eq", True),
        )

    def create(self, draft: SavedViewDraft, *, idempotency_key: str) -> SavedViewRecord:
        """以幂等键创建保存视图；新建时校验项目内数量上限 200。"""
        if not isinstance(draft, SavedViewDraft):
            raise TypeError("draft 必须是 SavedViewDraft")
        key = _required_text(idempotency_key, field="idempotency_key", maximum=128)
        values = {
            "project_id": draft.project_id,
            "experiment_id": draft.experiment_id or None,
            "name": draft.name,
            "query_json": dict(draft.query),
            "columns_json": list(draft.columns),
            "chart_config_json": dict(draft.chart_config),
            "owner_user_id": draft.owner_user_id,
            "is_shared": draft.is_shared,
        }
        data = self.__data
        with data.transaction() as transaction:
            from ..services.job_deletion import touch_project_scope
            touch_project_scope(transaction, project_id=draft.project_id, experiment_id=draft.experiment_id)
            record = self._repository(transaction).create(CreateRecord(values), idempotency_key=key)
            if not record.created:
                return SavedViewRecord.from_dto(record)
            if self._count_for_project(draft.project_id, transaction=transaction) > 200:
                raise ValueError("保存视图数量已达上限")
        return SavedViewRecord.from_dto(record)

    def list_visible(
        self,
        project_id: str,
        *,
        viewer_user_id: int,
        shared_only: bool = False,
        page: int = 1,
        page_size: int = 50,
    ) -> SavedViewPage:
        """分页列出查看者可见的视图（本人拥有或已共享）。"""
        result_page_size = int(page_size)
        if not 1 <= result_page_size <= _MAX_PAGE_SIZE:
            raise ValueError("page_size 无效")
        result = self._repository().list(DataQuery(
            filters=self._project_filters(project_id, shared_only=shared_only),
            predicate=None if shared_only else self._visibility_predicate(viewer_user_id),
            ordering=(DataSort("updated_at", "desc"), DataSort("id", "desc")),
            page=int(page),
            page_size=result_page_size,
        ))
        return SavedViewPage.from_dto(result)

    def list_for_project(
        self,
        project_id: str,
        *,
        shared_only: bool = False,
        page: int = 1,
        page_size: int = 50,
    ) -> SavedViewPage:
        """分页列出项目内全部视图；分页参数严格校验。"""
        if type(shared_only) is not bool or type(page) is not int or type(page_size) is not int:
            raise TypeError("保存视图分页参数无效")
        if page < 1 or not 1 <= page_size <= _MAX_PAGE_SIZE:
            raise ValueError("保存视图分页参数无效")
        result = self._repository().list(DataQuery(
            filters=self._project_filters(project_id, shared_only=shared_only),
            ordering=(DataSort("updated_at", "desc"), DataSort("id", "desc")),
            page=page,
            page_size=page_size,
        ))
        return SavedViewPage.from_dto(result)

    def get_visible(self, project_id: str, *, viewer_user_id: int, view_id: str) -> SavedViewRecord | None:
        """按查看者可见性读取指定视图；不可见或不存在返回 None。"""
        result = self._repository().list(DataQuery(
            filters=self._project_filters(project_id, view_id=view_id),
            predicate=self._visibility_predicate(viewer_user_id),
            page_size=1,
        ))
        return SavedViewRecord.from_dto(result.records[0]) if result.records else None

    def get_owned(self, project_id: str, *, owner_user_id: int, view_id: str) -> SavedViewRecord | None:
        """按所有者读取指定视图；非本人所有或不存在返回 None。"""
        result = self._repository().list(DataQuery(
            filters=self._project_filters(project_id, owner_user_id=owner_user_id, view_id=view_id),
            page_size=1,
        ))
        return SavedViewRecord.from_dto(result.records[0]) if result.records else None

    def get_for_project(self, project_id: str, view_id: str) -> SavedViewRecord | None:
        """在项目范围内读取指定视图；不存在返回 None。"""
        result = self._repository().list(DataQuery(
            filters=self._project_filters(project_id, view_id=view_id),
            page_size=1,
        ))
        return SavedViewRecord.from_dto(result.records[0]) if result.records else None

    def get_owned_by_name(self, project_id: str, *, owner_user_id: int, name: str) -> SavedViewRecord | None:
        """按所有者与名称读取视图；不存在返回 None。"""
        result = self._repository().list(DataQuery(
            filters=self._project_filters(project_id, owner_user_id=owner_user_id, name=name),
            page_size=1,
        ))
        return SavedViewRecord.from_dto(result.records[0]) if result.records else None

    def _count_for_project(self, project_id: str, *, transaction=None) -> int:
        """通过声明式计数查询统计项目内视图总数；响应形状无效抛错。"""
        result = self._repository(transaction).query_named(NamedQueryRequest(
            name=_COUNT_QUERY_NAME,
            filters=DataPredicate.all_of(DataFilter(
                "project_id",
                "eq",
                _required_text(project_id, field="project_id", maximum=_MAX_IDENTIFIER_LENGTH),
            )),
        ))
        if not isinstance(result, ScalarResultDTO) or result.name != _COUNT_QUERY_NAME:
            raise ValueError("保存视图计数查询返回无效")
        if isinstance(result.value, bool) or not isinstance(result.value, int) or result.value < 0:
            raise ValueError("保存视图计数查询返回无效")
        return result.value

    def count_for_project(self, project_id: str) -> int:
        """统计项目内视图总数（不区分所有者与共享状态）。"""
        return self._count_for_project(project_id)

    def update_owned(
        self,
        project_id: str,
        *,
        owner_user_id: int,
        view_id: str,
        update: SavedViewUpdate,
    ) -> SavedViewRecord | None:
        """以 CAS 更新本人拥有的视图；不存在返回 None，无变更返回原记录。"""
        if not isinstance(update, SavedViewUpdate):
            raise TypeError("update 必须是 SavedViewUpdate")
        current = self.get_owned(project_id, owner_user_id=owner_user_id, view_id=view_id)
        if current is None:
            return None
        changes = update.values()
        if not changes:
            return current
        data = self.__data
        with data.transaction() as transaction:
            record = self._repository(transaction).update(
                RecordKey(current.id),
                UpdateRecord(changes),
                expected_version=current.version,
            )
        return SavedViewRecord.from_dto(record)

    def update_for_project(
        self,
        project_id: str,
        *,
        view_id: str,
        update: SavedViewUpdate,
    ) -> SavedViewRecord | None:
        """以 CAS 更新项目内视图（跨所有者场景）；不存在返回 None，无变更返回原记录。"""
        if not isinstance(update, SavedViewUpdate):
            raise TypeError("update 必须是 SavedViewUpdate")
        current = self.get_for_project(project_id, view_id)
        if current is None:
            return None
        changes = update.values()
        if not changes:
            return current
        with self.__data.transaction() as transaction:
            record = self._repository(transaction).update(
                RecordKey(current.id), UpdateRecord(changes), expected_version=current.version,
            )
        return SavedViewRecord.from_dto(record)

    def delete_owned(self, project_id: str, *, owner_user_id: int, view_id: str) -> bool:
        """以 CAS 删除本人拥有的视图；不存在返回 False。"""
        current = self.get_owned(project_id, owner_user_id=owner_user_id, view_id=view_id)
        if current is None:
            return False
        data = self.__data
        with data.transaction() as transaction:
            self._repository(transaction).delete(RecordKey(current.id), expected_version=current.version)
        return True

    def delete_for_project(self, project_id: str, view_id: str) -> bool:
        """以 CAS 删除项目内视图（跨所有者场景）；不存在返回 False。"""
        current = self.get_for_project(project_id, view_id)
        if current is None:
            return False
        with self.__data.transaction() as transaction:
            self._repository(transaction).delete(
                RecordKey(current.id), expected_version=current.version,
            )
        return True


__all__ = (
    "SavedViewDraft",
    "SavedViewPage",
    "SavedViewRecord",
    "SavedViewRepository",
    "SavedViewUpdate",
)
