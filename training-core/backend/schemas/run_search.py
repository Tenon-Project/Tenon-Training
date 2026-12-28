"""运行搜索的 Pydantic 结构化查询契约。"""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError as PydanticValidationError,
    field_validator,
    model_validator,
)

from ..exceptions import UnknownFieldError, ValidationError
from ..serializers import parse_int


ScalarValue = str | int | float | bool
FilterOperator = Literal['eq', 'ne', 'lt', 'lte', 'gt', 'gte', 'in', 'like']

_FILTER_KEY_RE = re.compile(r'^[A-Za-z0-9_.:/-]{1,160}$')
_MAX_FILTER_VALUES = 50
_MAX_STRING_VALUE_LENGTH = 500


def _canonical_uuid(value: str) -> str:
    """校验并规范化字符串 UUID。"""
    try:
        return str(UUID(value))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError('必须是合法 UUID') from exc


def _canonical_uuid_list(values: list[str]) -> list[str]:
    """校验并规范化 UUID 字符串列表。"""
    return [_canonical_uuid(value) for value in values]


class StrictSearchModel(BaseModel):
    """拒绝未知字段的结构化搜索基类。"""

    model_config = ConfigDict(extra='forbid', strict=True)


class ComparisonFilter(StrictSearchModel):
    """参数或标签的比较表达式。"""

    operator: FilterOperator = 'eq'
    value: ScalarValue | list[ScalarValue]

    @model_validator(mode='after')
    def validate_operator_value(self) -> 'ComparisonFilter':
        """校验集合与标量操作符的值类型。"""
        if self.operator == 'in':
            if not isinstance(self.value, list) or not self.value:
                raise ValueError('in 操作符需要非空数组')
            if len(self.value) > _MAX_FILTER_VALUES:
                raise ValueError(f'in 操作符最多接受 {_MAX_FILTER_VALUES} 个值')
        elif isinstance(self.value, list):
            raise ValueError(f'{self.operator} 操作符不接受数组')
        if self.operator in {'lt', 'lte', 'gt', 'gte'} and (
            isinstance(self.value, bool)
            or not isinstance(self.value, (int, float))
        ):
            raise ValueError(f'{self.operator} 操作符需要数值')
        if self.operator == 'like' and not isinstance(self.value, str):
            raise ValueError('like 操作符需要字符串')
        values = self.value if isinstance(self.value, list) else [self.value]
        if any(
            isinstance(item, str) and len(item) > _MAX_STRING_VALUE_LENGTH
            for item in values
        ):
            raise ValueError(f'字符串过滤值不能超过 {_MAX_STRING_VALUE_LENGTH} 个字符')
        return self


class MetricFilter(ComparisonFilter):
    """指标聚合值比较表达式。"""

    aggregation: Literal['min', 'max', 'last'] = 'last'

    @model_validator(mode='after')
    def validate_metric_value(self) -> 'MetricFilter':
        """指标只允许数值比较且不支持集合与正则。"""
        if (
            self.operator in {'in', 'like'}
            or isinstance(self.value, bool)
            or not isinstance(self.value, (int, float))
        ):
            raise ValueError('metric 过滤只支持数值比较')
        return self


class DatasetFilter(StrictSearchModel):
    """输入数据集维度过滤。"""

    version_ids: list[str] = Field(default_factory=list, max_length=100)
    roles: list[str] = Field(default_factory=list, max_length=20)
    slice_refs: list[str] = Field(default_factory=list, max_length=100)

    @field_validator('version_ids')
    @classmethod
    def validate_version_ids(cls, values: list[str]) -> list[str]:
        """校验数据集版本 UUID。"""
        return _canonical_uuid_list(values)

    @model_validator(mode='after')
    def validate_not_empty(self) -> 'DatasetFilter':
        """拒绝无实际约束的空数据集过滤器。"""
        if not self.version_ids and not self.roles and not self.slice_refs:
            raise ValueError('dataset 至少需要一个过滤条件')
        return self


class ModelFilter(StrictSearchModel):
    """模型版本和 Registry 维度过滤。"""

    version_ids: list[str] = Field(default_factory=list, max_length=100)
    registered_model_ids: list[str] = Field(default_factory=list, max_length=100)
    stages: list[Literal['none', 'dev', 'staging', 'prod', 'archived']] = Field(
        default_factory=list,
        max_length=10,
    )

    @field_validator('version_ids', 'registered_model_ids')
    @classmethod
    def validate_model_ids(cls, values: list[str]) -> list[str]:
        """校验模型与注册模型 UUID。"""
        return _canonical_uuid_list(values)

    @model_validator(mode='after')
    def validate_not_empty(self) -> 'ModelFilter':
        """拒绝无实际约束的空模型过滤器。"""
        if not self.version_ids and not self.registered_model_ids and not self.stages:
            raise ValueError('model 至少需要一个过滤条件')
        return self


class RunStructuredSearch(StrictSearchModel):
    """params/metrics/tags/dataset/model 统一结构化搜索请求。"""

    experiment_id: str | None = None
    statuses: list[str] = Field(default_factory=list, max_length=20)
    frameworks: list[str] = Field(default_factory=list, max_length=20)
    sources: list[str] = Field(default_factory=list, max_length=20)
    names: list[str] = Field(default_factory=list, max_length=100)
    params: dict[str, ComparisonFilter] = Field(default_factory=dict)
    metrics: dict[str, MetricFilter] = Field(default_factory=dict)
    tags: dict[str, ComparisonFilter] = Field(default_factory=dict)
    dataset: DatasetFilter | None = None
    model: ModelFilter | None = None
    sort_by: Literal['created_at', 'started_at', 'name', 'status'] = 'created_at'
    sort_desc: bool = True
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0)

    @field_validator('experiment_id')
    @classmethod
    def validate_experiment_id(cls, value: str | None) -> str | None:
        """校验可选实验 UUID。"""
        return _canonical_uuid(value) if value is not None else None

    @field_validator('params', 'metrics', 'tags')
    @classmethod
    def validate_filter_keys(
        cls,
        value: dict[str, ComparisonFilter] | dict[str, MetricFilter],
    ) -> dict[str, ComparisonFilter] | dict[str, MetricFilter]:
        """限制过滤维度数量和键名，避免构造超大查询。"""
        if len(value) > 50:
            raise ValueError('单类过滤条件不能超过 50 个')
        for key in value:
            if not _FILTER_KEY_RE.fullmatch(str(key)):
                raise ValueError(f'过滤键名非法: {key!r}')
        return value

    @model_validator(mode='after')
    def validate_tag_operators(self) -> 'RunStructuredSearch':
        """标签只支持文本等值、集合和受限通配过滤。"""
        for key, expression in self.tags.items():
            if expression.operator not in {'eq', 'ne', 'in', 'like'}:
                raise ValueError(f'tag {key!r} 不支持 {expression.operator} 操作符')
        return self


class RunSearchQuery(StrictSearchModel):
    """运行全文搜索的查询参数模型，字段不可变以防中途篡改。"""

    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)

    query: str = Field(default='', max_length=10000)
    text: str = Field(default='', max_length=200)
    experiment_id: str | None = None
    sort_by: Literal['created_at', 'started_at', 'name', 'status'] = 'created_at'
    sort_desc: bool = True
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0)

    @field_validator('experiment_id')
    @classmethod
    def validate_experiment_id(cls, value: str | None) -> str | None:
        """校验可选实验 UUID 并规范化为标准形式。"""
        return _canonical_uuid(value) if value is not None else None


def parse_run_search_query(params: Mapping[str, list[str]]) -> RunSearchQuery:
    """解析运行搜索的查询参数并交给 Pydantic 模型校验。

    Args:
        params: 查询字符串解析出的多值映射，每个键只允许出现一次。

    Returns:
        校验后的 RunSearchQuery 实例。

    Raises:
        UnknownFieldError: 出现允许集合之外的未知参数。
        ValidationError: 参数重复、sort_desc 非布尔、数值越界或模型校验失败。
    """
    allowed = {'query', 'text', 'experiment_id', 'sort_by', 'sort_desc', 'limit', 'offset'}
    unknown = set(params) - allowed
    if unknown:
        raise UnknownFieldError(unknown)
    values: dict[str, object] = {}
    for key, entries in params.items():
        if len(entries) != 1:
            raise ValidationError(f'{key} 只能出现一次')
        value = entries[0]
        if key in {'limit', 'offset'}:
            values[key] = parse_int(value, key, minimum=1 if key == 'limit' else 0, maximum=200 if key == 'limit' else None)
        elif key == 'sort_desc':
            boolean_values = {'true': True, '1': True, 'yes': True, 'false': False, '0': False, 'no': False}
            if value.lower() not in boolean_values:
                raise ValidationError('sort_desc 必须是布尔值')
            values[key] = boolean_values[value.lower()]
        else:
            values[key] = value
    try:
        return RunSearchQuery.model_validate(values)
    except PydanticValidationError as exc:
        first_error = exc.errors(include_url=False)[0]
        location = '.'.join(str(item) for item in first_error.get('loc') or ())
        raise ValidationError(f'{location}: {first_error["msg"]}') from exc


def parse_structured_search(payload: object) -> RunStructuredSearch:
    """解析结构化查询并转换为 training-core 统一校验异常。"""
    try:
        return RunStructuredSearch.model_validate(payload)
    except PydanticValidationError as exc:
        first_error = exc.errors(include_url=False)[0]
        location = '.'.join(str(item) for item in first_error.get('loc') or ())
        message = str(first_error.get('msg') or '结构化查询非法')
        prefix = f'{location}: ' if location else ''
        raise ValidationError(f'{prefix}{message}') from exc
