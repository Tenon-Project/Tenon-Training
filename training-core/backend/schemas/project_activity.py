"""项目活动分页的只读查询契约。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from ..exceptions import UnknownFieldError, ValidationError
from ..serializers import parse_int


@dataclass(frozen=True, slots=True)
class ProjectActivityQuery:
    """实验列表允许的分页参数。"""

    page: int
    page_size: int
    sort_by: str
    descending: bool


def parse_project_activity_query(params: Mapping[str, list[str]]) -> ProjectActivityQuery:
    """拒绝未知、重复和越界参数，保留默认每页五十条。"""
    unknown = set(params) - {'page', 'pageSize', 'sortBy', 'sortDesc'}
    if unknown:
        raise UnknownFieldError(unknown)
    if any(len(values) != 1 for values in params.values()):
        raise ValidationError('分页参数只能出现一次')
    values = {key: entries[0] for key, entries in params.items()}
    sort_by = values.get('sortBy') or 'created_at'
    descending = values.get('sortDesc', 'true').lower()
    if sort_by not in {'name', 'description', 'created_by_id', 'created_at'} or descending not in {'true', 'false'}:
        raise ValidationError('实验排序参数无效')
    return ProjectActivityQuery(
        page=parse_int(values.get('page', 1), 'page', minimum=1),
        page_size=parse_int(values.get('pageSize', 50), 'pageSize', minimum=1, maximum=200),
        sort_by=sort_by, descending=descending == 'true',
    )
