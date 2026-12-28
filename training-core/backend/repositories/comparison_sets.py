"""运行对比集的 SDK V3 声明式数据仓储。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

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

from ..uuid_identifiers import canonical_uuid_text


_MAX_IDENTIFIER_LENGTH = 64
_MAX_NAME_LENGTH = 200
_MAX_PAGE_SIZE = 200
_MAX_RUN_IDS = 12
_MAX_METRIC_NAMES = 30
_MAX_PARAM_KEYS = 50
_MAX_LIST_ITEM_LENGTH = 160
_COUNT_QUERY_NAME = "comparison_sets_by_project_count"


def _required_text(value: object, *, field: str, maximum: int) -> str:
    """校验必填文本非空且未超长。

    Raises:
        ValueError: 文本为空或超长。
    """
    text = str(value or "").strip()
    if not text or len(text) > maximum:
        raise ValueError(f"{field} 无效")
    return text


def _positive_user_id(value: object) -> int:
    """把取值解析为正整数用户 ID。

    Raises:
        ValueError: 值为布尔、无法转为整数或不大于 0。
    """
    if isinstance(value, bool):
        raise ValueError("owner_user_id 无效")
    try:
        user_id = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("owner_user_id 无效") from exc
    if user_id <= 0:
        raise ValueError("owner_user_id 无效")
    return user_id


def _identifiers(value: tuple[str, ...] | list[str], *, field: str, maximum: int, item_maximum: int) -> tuple[str, ...]:
    """校验 UUID 标识数组：归一、去重并限制数量。

    Raises:
        TypeError: 取值不是字符串数组。
        ValueError: 单项为空或超长，或去重后数量越界。
    """
    if isinstance(value, str) or not isinstance(value, (tuple, list)):
        raise TypeError(f"{field} 必须是字符串数组")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        text = canonical_uuid_text(_required_text(item, field=field, maximum=item_maximum))
        if text in seen:
            continue
        seen.add(text)
        result.append(text)
    if not result or len(result) > maximum:
        raise ValueError(f"{field} 数量无效")
    return tuple(result)


def _optional_identifiers(value: tuple[str, ...] | list[str], *, field: str, maximum: int) -> tuple[str, ...]:
    """校验可选文本标识数组：跳过空项、去重并限制数量。

    Raises:
        TypeError: 取值不是字符串数组。
        ValueError: 单项过长或数量越界。
    """
    if isinstance(value, str) or not isinstance(value, (tuple, list)):
        raise TypeError(f"{field} 必须是字符串数组")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        text = str(item or "").strip()
        if not text:
            continue
        if len(text) > _MAX_LIST_ITEM_LENGTH:
            raise ValueError(f"{field} 单项过长")
        if text not in seen:
            seen.add(text)
            result.append(text)
    if len(result) > maximum:
        raise ValueError(f"{field} 数量无效")
    return tuple(result)


def _timestamp(value: object) -> str | None:
    """把时间字段归一为 ISO 文本，空值归一为 None。"""
    if value in (None, ""):
        return None
    return value.isoformat() if isinstance(value, datetime) else str(value)


@dataclass(slots=True)
class ComparisonSetDraft:
    """新建对比集的入参草稿。

    Attributes:
        project_id: 所属项目 ID。
        owner_user_id: 归属用户 ID。
        name: 对比集名称。
        run_ids: 参与对比的跟踪运行 ID。
        metric_names: 参与对比的指标名。
        param_keys: 参与对比的超参键。
    """

    project_id: str
    owner_user_id: int
    name: str
    run_ids: tuple[str, ...]
    metric_names: tuple[str, ...] = ()
    param_keys: tuple[str, ...] = ()

    def __post_init__(self):
        """归一并校验全部字段，非法取值立即抛出。"""
        self.project_id = _required_text(self.project_id, field="project_id", maximum=_MAX_IDENTIFIER_LENGTH)
        self.owner_user_id = _positive_user_id(self.owner_user_id)
        self.name = _required_text(self.name, field="name", maximum=_MAX_NAME_LENGTH)
        self.run_ids = _identifiers(self.run_ids, field="run_ids", maximum=_MAX_RUN_IDS, item_maximum=_MAX_IDENTIFIER_LENGTH)
        self.metric_names = _optional_identifiers(self.metric_names, field="metric_names", maximum=_MAX_METRIC_NAMES)
        self.param_keys = _optional_identifiers(self.param_keys, field="param_keys", maximum=_MAX_PARAM_KEYS)


@dataclass(slots=True)
class ComparisonSetUpdate:
    """更新对比集的补丁草稿，仅校验显式给出的字段。

    Attributes:
        name: 新名称。
        run_ids: 新的跟踪运行 ID 列表。
        metric_names: 新的指标名列表。
        param_keys: 新的超参键列表。
    """

    name: str | None = None
    run_ids: tuple[str, ...] | None = None
    metric_names: tuple[str, ...] | None = None
    param_keys: tuple[str, ...] | None = None

    def __post_init__(self):
        """归一并校验非 None 字段，保持未给出的字段不变。"""
        if self.name is not None:
            self.name = _required_text(self.name, field="name", maximum=_MAX_NAME_LENGTH)
        if self.run_ids is not None:
            self.run_ids = _identifiers(self.run_ids, field="run_ids", maximum=_MAX_RUN_IDS, item_maximum=_MAX_IDENTIFIER_LENGTH)
        if self.metric_names is not None:
            self.metric_names = _optional_identifiers(self.metric_names, field="metric_names", maximum=_MAX_METRIC_NAMES)
        if self.param_keys is not None:
            self.param_keys = _optional_identifiers(self.param_keys, field="param_keys", maximum=_MAX_PARAM_KEYS)


@dataclass(frozen=True)
class ComparisonSetRecord:
    """对比集记录的只读视图。

    Attributes:
        id: 对比集 ID。
        project_id: 所属项目 ID。
        name: 名称。
        run_ids: 跟踪运行 ID。
        metric_names: 指标名。
        param_keys: 超参键。
        owner_user_id: 归属用户 ID。
        created_at: 创建时间 ISO 文本。
        updated_at: 更新时间 ISO 文本。
        version: 乐观锁版本号。
        created: 本次调用是否为新建。
    """

    id: str
    project_id: str
    name: str
    run_ids: tuple[str, ...]
    metric_names: tuple[str, ...]
    param_keys: tuple[str, ...]
    owner_user_id: int
    created_at: str | None
    updated_at: str | None
    version: int
    created: bool

    @classmethod
    def from_dto(cls, record: RecordDTO) -> "ComparisonSetRecord":
        """从宿主数据记录构造只读视图。

        Raises:
            ValueError: 缺少并发版本、JSON 字段非列表或标识数组非法。
        """
        if record.version is None:
            raise ValueError("对比集缺少并发版本")
        fields = record.fields
        run_ids = fields.get("run_ids_json")
        metric_names = fields.get("metric_names_json")
        param_keys = fields.get("param_keys_json")
        if not isinstance(run_ids, (tuple, list)) or not isinstance(metric_names, (tuple, list)) or not isinstance(param_keys, (tuple, list)):
            raise ValueError("对比集 JSON 字段无效")
        return cls(
            id=str(record.key.id),
            project_id=str(fields["project_id"]),
            name=str(fields["name"]),
            run_ids=_identifiers(tuple(str(item or "") for item in run_ids), field="run_ids", maximum=_MAX_RUN_IDS, item_maximum=_MAX_IDENTIFIER_LENGTH),
            metric_names=_optional_identifiers(tuple(str(item or "") for item in metric_names), field="metric_names", maximum=_MAX_METRIC_NAMES),
            param_keys=_optional_identifiers(tuple(str(item or "") for item in param_keys), field="param_keys", maximum=_MAX_PARAM_KEYS),
            owner_user_id=_positive_user_id(fields["owner_user_id"]),
            created_at=_timestamp(fields.get("created_at")),
            updated_at=_timestamp(fields.get("updated_at")),
            version=int(record.version),
            created=record.created,
        )


@dataclass(frozen=True)
class ComparisonSetPage:
    """对比集分页结果。

    Attributes:
        records: 当页记录。
        total: 总条数。
        page: 当前页码。
        page_size: 每页条数。
    """

    records: tuple[ComparisonSetRecord, ...]
    total: int
    page: int
    page_size: int

    @classmethod
    def from_dto(cls, page: PageDTO) -> "ComparisonSetPage":
        """从宿主分页响应构造分页结果。"""
        return cls(
            records=tuple(ComparisonSetRecord.from_dto(record) for record in page.records),
            total=int(page.total),
            page=int(page.page),
            page_size=int(page.page_size),
        )


class ComparisonSetRepository:
    """对比集和其项目内 TrackingRun 校验所需的固定 V3 操作。"""

    __slots__ = ("__data",)

    def __init__(self, data):
        """绑定插件声明式数据客户端。"""
        self.__data = data

    def _repository(self, name: str, transaction=None):
        """取得指定仓储，事务内调用时复用传入事务。"""
        data = transaction or self.__data
        return data.repository(name)

    @staticmethod
    def _filters(project_id: str, *, owner_user_id: int | None = None, set_id: str | None = None, name: str | None = None):
        """构造项目范围过滤条件，可按归属用户、对比集 ID 与名称收紧。

        Raises:
            ValueError: 标识或名称文本非法。
        """
        filters = [DataFilter("project_id", "eq", _required_text(project_id, field="project_id", maximum=_MAX_IDENTIFIER_LENGTH))]
        if owner_user_id is not None:
            filters.append(DataFilter("owner_user_id", "eq", _positive_user_id(owner_user_id)))
        if set_id is not None:
            filters.append(DataFilter("id", "eq", _required_text(set_id, field="set_id", maximum=_MAX_IDENTIFIER_LENGTH)))
        if name is not None:
            filters.append(DataFilter("name", "eq", _required_text(name, field="name", maximum=_MAX_NAME_LENGTH)))
        return tuple(filters)

    def _validate_run_ids(self, project_id: str, run_ids: tuple[str, ...]) -> tuple[str, ...]:
        """复验全部跟踪运行都属于当前项目。

        Args:
            project_id: 项目 ID。
            run_ids: 待复验的跟踪运行 ID。

        Returns:
            原样返回的 ``run_ids``。

        Raises:
            PermissionError: 存在不属于当前项目的跟踪运行。
            ValueError: 项目标识非法。
        """
        safe_project_id = _required_text(project_id, field="project_id", maximum=_MAX_IDENTIFIER_LENGTH)
        page = self._repository("TrackingRun").list(DataQuery(
            filters=(
                DataFilter("project_id", "eq", safe_project_id),
                DataFilter("id", "in", run_ids),
            ),
            page_size=len(run_ids),
        ))
        found = {str(record.key.id) for record in page.records}
        if found != set(run_ids):
            raise PermissionError("对比集包含不属于当前项目的 run")
        return run_ids

    def create(self, draft: ComparisonSetDraft, *, idempotency_key: str) -> ComparisonSetRecord:
        """按幂等键创建对比集，并强制项目内总量上限。

        Args:
            draft: 对比集草稿。
            idempotency_key: 幂等键，最长 128 字符。

        Returns:
            对比集记录；命中幂等键时返回原记录。

        Raises:
            TypeError: 草稿类型不符。
            ValueError: 幂等键非法、超过项目数量上限或 run 归属校验失败。
            PermissionError: 对比集包含不属于当前项目的 run。
        """
        if not isinstance(draft, ComparisonSetDraft):
            raise TypeError("draft 必须是 ComparisonSetDraft")
        key = _required_text(idempotency_key, field="idempotency_key", maximum=128)
        run_ids = self._validate_run_ids(draft.project_id, draft.run_ids)
        values = {
            "project_id": draft.project_id,
            "name": draft.name,
            "run_ids_json": list(run_ids),
            "metric_names_json": list(draft.metric_names),
            "param_keys_json": list(draft.param_keys),
            "owner_user_id": draft.owner_user_id,
        }
        data = self.__data
        with data.transaction() as transaction:
            from ..services.job_deletion import touch_project_scope
            touch_project_scope(transaction, project_id=draft.project_id)
            record = self._repository("RunComparisonSet", transaction).create(CreateRecord(values), idempotency_key=key)
            if not record.created:
                return ComparisonSetRecord.from_dto(record)
            if self._count_for_project(draft.project_id, transaction=transaction) > 200:
                raise ValueError("对比集数量已达上限")
        return ComparisonSetRecord.from_dto(record)

    def list_owned(self, project_id: str, *, owner_user_id: int, page: int = 1, page_size: int = 50) -> ComparisonSetPage:
        """分页列出当前用户名下的对比集，按更新时间倒序。

        Raises:
            ValueError: 每页条数越界。
        """
        result_page_size = int(page_size)
        if not 1 <= result_page_size <= _MAX_PAGE_SIZE:
            raise ValueError("page_size 无效")
        page_result = self._repository("RunComparisonSet").list(DataQuery(
            filters=self._filters(project_id, owner_user_id=owner_user_id),
            ordering=(DataSort("updated_at", "desc"), DataSort("id", "desc")),
            page=int(page),
            page_size=result_page_size,
        ))
        return ComparisonSetPage.from_dto(page_result)

    def list_for_project(
        self, project_id: str, *, page: int = 1, page_size: int = 50,
    ) -> ComparisonSetPage:
        """分页列出项目内全部对比集，按更新时间倒序。

        Raises:
            ValueError: 页码或每页条数非法。
        """
        if type(page) is not int or type(page_size) is not int or page < 1 or not 1 <= page_size <= _MAX_PAGE_SIZE:
            raise ValueError("对比集分页参数无效")
        result = self._repository("RunComparisonSet").list(DataQuery(
            filters=self._filters(project_id),
            ordering=(DataSort("updated_at", "desc"), DataSort("id", "desc")),
            page=page,
            page_size=page_size,
        ))
        return ComparisonSetPage.from_dto(result)

    def get_owned(self, project_id: str, *, owner_user_id: int, set_id: str) -> ComparisonSetRecord | None:
        """在项目与归属用户范围内读取单个对比集。

        Returns:
            对比集记录；不匹配时返回 ``None``。
        """
        result = self._repository("RunComparisonSet").list(DataQuery(
            filters=self._filters(project_id, owner_user_id=owner_user_id, set_id=set_id),
            page_size=1,
        ))
        return ComparisonSetRecord.from_dto(result.records[0]) if result.records else None

    def get_for_project(self, project_id: str, set_id: str) -> ComparisonSetRecord | None:
        """在项目范围内读取单个对比集，不限制归属用户。

        Returns:
            对比集记录；不匹配时返回 ``None``。
        """
        result = self._repository("RunComparisonSet").list(DataQuery(
            filters=self._filters(project_id, set_id=set_id),
            page_size=1,
        ))
        return ComparisonSetRecord.from_dto(result.records[0]) if result.records else None

    def get_owned_by_name(self, project_id: str, *, owner_user_id: int, name: str) -> ComparisonSetRecord | None:
        """按名称在项目与归属用户范围内读取对比集，用于重名判定。

        Returns:
            对比集记录；不存在时返回 ``None``。
        """
        result = self._repository("RunComparisonSet").list(DataQuery(
            filters=self._filters(project_id, owner_user_id=owner_user_id, name=name),
            page_size=1,
        ))
        return ComparisonSetRecord.from_dto(result.records[0]) if result.records else None

    def _count_for_project(self, project_id: str, *, transaction=None) -> int:
        """用宿主命名计数查询统计项目内对比集数量。

        Raises:
            ValueError: 项目标识非法或计数响应形状、取值不符。
        """
        result = self._repository("RunComparisonSet", transaction).query_named(NamedQueryRequest(
            name=_COUNT_QUERY_NAME,
            filters=DataPredicate.all_of(DataFilter(
                "project_id",
                "eq",
                _required_text(project_id, field="project_id", maximum=_MAX_IDENTIFIER_LENGTH),
            )),
        ))
        if not isinstance(result, ScalarResultDTO) or result.name != _COUNT_QUERY_NAME:
            raise ValueError("对比集计数查询返回无效")
        if isinstance(result.value, bool) or not isinstance(result.value, int) or result.value < 0:
            raise ValueError("对比集计数查询返回无效")
        return result.value

    def count_for_project(self, project_id: str) -> int:
        """统计项目内对比集数量。"""
        return self._count_for_project(project_id)

    def update_owned(
        self,
        project_id: str,
        *,
        owner_user_id: int,
        set_id: str,
        update: ComparisonSetUpdate,
    ) -> ComparisonSetRecord | None:
        """按归属用户范围更新对比集，带乐观锁版本号。

        Args:
            project_id: 项目 ID。
            owner_user_id: 归属用户 ID。
            set_id: 对比集 ID。
            update: 更新补丁。

        Returns:
            更新后的记录；对比集不存在或补丁为空时返回原记录或 ``None``。

        Raises:
            TypeError: 补丁类型不符。
        """
        if not isinstance(update, ComparisonSetUpdate):
            raise TypeError("update 必须是 ComparisonSetUpdate")
        current = self.get_owned(project_id, owner_user_id=owner_user_id, set_id=set_id)
        if current is None:
            return None
        values: dict[str, object] = {}
        if update.name is not None:
            values["name"] = update.name
        if update.run_ids is not None:
            values["run_ids_json"] = list(self._validate_run_ids(project_id, update.run_ids))
        if update.metric_names is not None:
            values["metric_names_json"] = list(update.metric_names)
        if update.param_keys is not None:
            values["param_keys_json"] = list(update.param_keys)
        if not values:
            return current
        data = self.__data
        with data.transaction() as transaction:
            record = self._repository("RunComparisonSet", transaction).update(
                RecordKey(current.id),
                UpdateRecord(values),
                expected_version=current.version,
            )
        return ComparisonSetRecord.from_dto(record)

    def update_for_project(
        self,
        project_id: str,
        *,
        set_id: str,
        update: ComparisonSetUpdate,
    ) -> ComparisonSetRecord | None:
        """在项目范围内更新对比集，带乐观锁版本号。

        Args:
            project_id: 项目 ID。
            set_id: 对比集 ID。
            update: 更新补丁。

        Returns:
            更新后的记录；对比集不存在或补丁为空时返回原记录或 ``None``。

        Raises:
            TypeError: 补丁类型不符。
        """
        if not isinstance(update, ComparisonSetUpdate):
            raise TypeError("update 必须是 ComparisonSetUpdate")
        current = self.get_for_project(project_id, set_id)
        if current is None:
            return None
        values: dict[str, object] = {}
        if update.name is not None:
            values["name"] = update.name
        if update.run_ids is not None:
            values["run_ids_json"] = list(self._validate_run_ids(project_id, update.run_ids))
        if update.metric_names is not None:
            values["metric_names_json"] = list(update.metric_names)
        if update.param_keys is not None:
            values["param_keys_json"] = list(update.param_keys)
        if not values:
            return current
        with self.__data.transaction() as transaction:
            record = self._repository("RunComparisonSet", transaction).update(
                RecordKey(current.id), UpdateRecord(values), expected_version=current.version,
            )
        return ComparisonSetRecord.from_dto(record)

    def delete_owned(self, project_id: str, *, owner_user_id: int, set_id: str) -> bool:
        """按归属用户范围删除对比集。

        Returns:
            是否实际删除；对比集不存在时返回 ``False``。
        """
        current = self.get_owned(project_id, owner_user_id=owner_user_id, set_id=set_id)
        if current is None:
            return False
        data = self.__data
        with data.transaction() as transaction:
            self._repository("RunComparisonSet", transaction).delete(
                RecordKey(current.id),
                expected_version=current.version,
            )
        return True

    def delete_for_project(self, project_id: str, set_id: str) -> bool:
        """在项目范围内删除对比集。

        Returns:
            是否实际删除；对比集不存在时返回 ``False``。
        """
        current = self.get_for_project(project_id, set_id)
        if current is None:
            return False
        with self.__data.transaction() as transaction:
            self._repository("RunComparisonSet", transaction).delete(
                RecordKey(current.id), expected_version=current.version,
            )
        return True


__all__ = (
    "ComparisonSetDraft",
    "ComparisonSetPage",
    "ComparisonSetRecord",
    "ComparisonSetRepository",
    "ComparisonSetUpdate",
)
