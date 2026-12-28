"""训练任务列表查询参数的解析契约。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping
from ..exceptions import UnknownFieldError, ValidationError
from ..models import JobState
from ..serializers import parse_int, parse_optional_uuid

@dataclass(frozen=True)
class JobListQuery:
    """任务列表接口的过滤、分页与排序条件。"""

    project_id: str | None
    experiment_id: str | None
    state: str | None
    node_uuid: str | None
    active: bool
    include_archived: bool
    page: int
    page_size: int
    sort_by: str = 'submitted_at'
    descending: bool = True

def parse_job_list_query(params: Mapping[str, list[str]]) -> JobListQuery:
    """解析任务列表的查询参数并归一化布尔与排序取值。

    Args:
        params: 查询字符串解析出的多值映射，每个键只允许出现一次。

    Returns:
        校验后的 JobListQuery，sort_by 限定为 entrypoint/state/submitted_at。

    Raises:
        UnknownFieldError: 出现允许集合之外的未知参数。
        ValidationError: 参数重复、state 非法、布尔值无法识别或排序参数非法。
    """
    allowed = {'project_id', 'experiment_id', 'state', 'node_uuid', 'active', 'include_archived', 'page', 'pageSize', 'sortBy', 'sortDesc'}
    unknown = set(params) - allowed
    if unknown:
        raise UnknownFieldError(unknown)
    for key, values in params.items():
        if len(values) != 1:
            raise ValidationError(f'{key} 只能出现一次')
    values = {key: entries[0] for key, entries in params.items()}
    state = values.get('state') or None
    if state is not None and state not in JobState.ALL:
        raise ValidationError('state 无效')
    booleans = {'true': True, '1': True, 'yes': True, 'false': False, '0': False, 'no': False, '': False}
    active = values.get('active', '').strip().lower()
    archived = values.get('include_archived', '').strip().lower()
    sort_by = values.get('sortBy') or 'submitted_at'
    descending = values.get('sortDesc', 'true').lower()
    if sort_by not in {'entrypoint', 'state', 'submitted_at'} or descending not in {'true', 'false'}:
        raise ValidationError('任务排序参数无效')
    if active not in booleans or archived not in booleans:
        raise ValidationError('active 和 include_archived 必须是布尔值')
    return JobListQuery(
        project_id=parse_optional_uuid(values.get('project_id'), 'project_id'),
        experiment_id=parse_optional_uuid(values.get('experiment_id'), 'experiment_id'),
        node_uuid=parse_optional_uuid(values.get('node_uuid'), 'node_uuid'), state=state,
        active=booleans[active], include_archived=booleans[archived],
        page=parse_int(values.get('page', 1), 'page', minimum=1),
        page_size=parse_int(values.get('pageSize', 50), 'pageSize', minimum=1, maximum=200),
        sort_by=sort_by, descending=descending == 'true',
    )
