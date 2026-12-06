from collections.abc import Mapping
from dataclasses import dataclass

from ..exceptions import UnknownFieldError, ValidationError
from ..serializers import parse_int, parse_optional_uuid, parse_str, parse_str_list, parse_uuid_list


REPORT_GENERATE_FIELDS = frozenset({
    'title', 'experiment_id', 'job_ids', 'run_ids', 'metric_names',
    'param_keys', 'max_points', 'object_key', 'format',
})


@dataclass(frozen=True)
class ReportGenerateInput:
    title: str
    experiment_id: str | None
    job_ids: tuple[str, ...]
    run_ids: tuple[str, ...]
    metric_names: tuple[str, ...]
    param_keys: tuple[str, ...]
    max_points: int
    object_key: str
    report_format: str


@dataclass(frozen=True)
class ReportListQuery:
    experiment_id: str | None
    limit: int
    page: int
    view: str


def parse_report_generate(body: Mapping[str, object]) -> ReportGenerateInput:
    unknown = set(body) - REPORT_GENERATE_FIELDS
    if unknown:
        raise UnknownFieldError(unknown)
    max_points = body.get('max_points', 200)
    if not isinstance(max_points, int) or isinstance(max_points, bool):
        raise ValidationError('max_points 必须是整数')
    report_format = parse_str(body.get('format', 'markdown'), 'format', max_length=20)
    if report_format != 'markdown':
        raise ValidationError('format 不受支持')
    return ReportGenerateInput(
        title=parse_str(body.get('title'), 'title', max_length=200),
        experiment_id=parse_optional_uuid(body.get('experiment_id'), 'experiment_id'),
        job_ids=tuple(parse_uuid_list(body.get('job_ids'), 'job_ids')),
        run_ids=tuple(parse_uuid_list(body.get('run_ids'), 'run_ids', max_items=12)),
        metric_names=tuple(parse_str_list(body.get('metric_names'), 'metric_names', item_max_length=160)),
        param_keys=tuple(parse_str_list(body.get('param_keys'), 'param_keys', item_max_length=160)),
        max_points=parse_int(max_points, 'max_points', minimum=1, maximum=200),
        object_key=parse_str(body.get('object_key', ''), 'object_key', max_length=500, allow_blank=True),
        report_format=report_format,
    )


def parse_report_list(params: Mapping[str, list[str]]) -> ReportListQuery:
    unknown = set(params) - {'experiment_id', 'limit', 'page', 'view'}
    if unknown:
        raise UnknownFieldError(unknown)
    for field, values in params.items():
        if len(values) != 1:
            raise ValidationError(f'{field} 只能出现一次')
    experiment_values = params.get('experiment_id')
    view = params.get('view', ['full'])[0]
    if view not in {'full', 'catalog'}:
        raise ValidationError('view 不受支持')
    return ReportListQuery(
        experiment_id=parse_optional_uuid(experiment_values[0] if experiment_values else None, 'experiment_id'),
        limit=parse_int(params.get('limit', ['50'])[0], 'limit', minimum=1, maximum=200),
        page=parse_int(params.get('page', ['1'])[0], 'page', minimum=1, maximum=500),
        view=view,
    )
