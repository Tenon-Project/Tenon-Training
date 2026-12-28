"""实验的 HTTP 视图。"""
from __future__ import annotations
from typing import TYPE_CHECKING

from src.plugin_sdk.http import HttpRequest, JsonResponse
from src.plugin_sdk.runtime import get_context

from ..exceptions import TrainingCoreError
from ..uuid_identifiers import canonical_uuid_text
from ..serializers import parse_int, parse_optional_str, parse_str, parse_str_list, parse_uuid_list
from ..services import experiment as experiment_service
from ..dtos import ExperimentDTO
from ..services.identity import user_summary, user_summary_map
from ..schemas.project_activity import parse_project_activity_query
from . import _helpers as H
if TYPE_CHECKING:
    from ..repositories.experiments import ExperimentRecord


def _exp_to_response(
    dto: ExperimentDTO | ExperimentRecord, *,
    created_by: dict[str, object] | None = None,
    running_job_count: int | None = None,
) -> dict[str, object]:
    """序列化实验与经过权限过滤的展示身份。"""
    payload: dict[str, object] = {
        'id': dto.id,
        'project_id': dto.project_id,
        'name': dto.name,
        'description': dto.description,
        'created_by_id': dto.created_by_id,
        'created_by': created_by if created_by is not None else user_summary(dto.created_by_id),
        'git_repo': dto.git_repo,
        'git_commit_sha': dto.git_commit_sha,
        'created_at': dto.created_at.isoformat() if dto.created_at else None,
        'updated_at': dto.updated_at.isoformat() if dto.updated_at else None,
    }
    if running_job_count is not None:
        payload['running_job_count'] = running_job_count
    return payload


def list_experiments(request: HttpRequest, project_id) -> JsonResponse:
    """分页列出项目实验，按权限决定是否附带运行中任务数。"""
    try:
        actor = H.require_actor(request)
        query = parse_project_activity_query({key: request.GET.getlist(key) for key in request.GET.keys()})
        include_running_jobs = H.has_permission(request, 'plugin.training-core.job.read')
        result = experiment_service.list_experiments(
            actor, str(project_id), page=query.page, page_size=query.page_size,
            sort_by=query.sort_by, descending=query.descending,
            include_running_jobs=include_running_jobs,
            data=get_context().data,
        )
        identities = user_summary_map(row.created_by_id for row in result.records)
        payload = H.paginated_payload(
            [
                _exp_to_response(
                    row, created_by=identities.get(row.created_by_id),
                    running_job_count=(
                        result.running_job_counts.get(canonical_uuid_text(str(row.id)), 0)
                        if include_running_jobs else None
                    ),
                )
                for row in result.records
            ],
            total=result.total, page=result.page, page_size=result.page_size,
        )
        return H.json_response(dict(payload, total=result.total, pageSize=result.page_size))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_experiment(request: HttpRequest, project_id) -> JsonResponse:
    """在项目中创建实验，支持 Idempotency-Key 去重。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'name', 'description', 'git_repo', 'git_commit_sha'},
            required={'name'},
        )
        name = parse_str(body['name'], 'name', max_length=200)
        description = parse_optional_str(body, 'description', max_length=4096) or ''
        git_repo = parse_optional_str(body, 'git_repo', max_length=500) or ''
        git_commit_sha = parse_optional_str(body, 'git_commit_sha', max_length=64) or ''
        idempotency_key = str(request.headers.get('Idempotency-Key') or '').strip()
        dto = experiment_service.create_experiment(
            actor,
            project_id=str(project_id),
            name=name,
            idempotency_key=idempotency_key,
            description=description,
            git_repo=git_repo,
            git_commit_sha=git_commit_sha,
            data=get_context().data,
        )
        from ..services.view_realtime_stream import publish_project_update
        publish_project_update(str(project_id), kind='experiments', list_kind='experiments')
        return H.json_response(_exp_to_response(dto), status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_experiment(request: HttpRequest, experiment_id) -> JsonResponse:
    """读取单个实验详情。"""
    try:
        actor = H.require_actor(request)
        dto = experiment_service.get_experiment(
            actor, str(experiment_id), data=get_context().data,
        )
        return H.json_response(_exp_to_response(dto))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_experiment(request: HttpRequest, experiment_id) -> JsonResponse:
    """删除实验；需要审批时返回 202 并等待审批令牌。"""
    try:
        actor = H.require_actor(request)
        body = {}
        if H.has_request_body(request):
            body = H.parse_request_body(request, allowed={'approval_token'})
        token = str(body.get('approval_token') or '') if isinstance(body, dict) else ''
        result = experiment_service.delete_experiment(
            actor, str(experiment_id), approval_token=token, data=get_context().data,
        )
        from ..services.view_realtime_stream import publish_experiment_update, publish_project_update
        publish_experiment_update(str(experiment_id), kind='experiment')
        if isinstance(result, dict) and result.get('project_id'):
            publish_project_update(str(result['project_id']), kind='experiments', list_kind='experiments')
        status_code = 200 if result.get('deleted') else 202
        return H.json_response(result, status=status_code)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def analyze_experiment(request: HttpRequest, experiment_id) -> JsonResponse:
    """汇总实验内任务的指标曲线，用于对比分析。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'job_ids', 'metric_names', 'max_points_per_series'},
        )
        payload = experiment_service.experiment_analysis(
            actor,
            str(experiment_id),
            job_ids=parse_uuid_list(body.get('job_ids', []), 'job_ids', max_items=12),
            metric_names=parse_str_list(body.get('metric_names', []), 'metric_names', item_max_length=120, max_items=20),
            max_points_per_series=parse_int(
                body.get('max_points_per_series', 200),
                'max_points_per_series',
                minimum=10,
                maximum=1000,
            ),
            data=get_context().data,
        )
        return H.json_response(payload)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_experiment_telemetry_stream_ticket(request: HttpRequest, experiment_id) -> JsonResponse:
    """为实验详情页签发 SSE 实时流订阅票据。"""
    try:
        actor = H.require_actor(request)
        if set(request.GET.keys()):
            from ..exceptions import UnknownFieldError
            raise UnknownFieldError(set(request.GET.keys()))
        if H.has_request_body(request):
            H.parse_request_body(request, allowed=set())
        from ..services.view_realtime_stream import issue_experiment_telemetry_stream_ticket
        return H.json_response(issue_experiment_telemetry_stream_ticket(actor, str(experiment_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = (
    'list_experiments',
    'create_experiment',
    'get_experiment',
    'delete_experiment',
    'analyze_experiment',
    'get_experiment_telemetry_stream_ticket',
)
