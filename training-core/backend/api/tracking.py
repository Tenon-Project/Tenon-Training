"""实验跟踪的 HTTP 视图：跟踪运行的起止、指标写入、令牌签发与产物上传。"""

from __future__ import annotations

from typing import Iterable, Mapping

from src.plugin_sdk.http import HttpRequest, JsonResponse
from src.plugin_sdk.runtime import get_context

from ..exceptions import TrainingCoreError, UnknownFieldError, ValidationError
from ..serializers import (
    parse_bool,
    parse_int,
    parse_json_object,
    parse_optional_str,
    parse_optional_uuid,
    parse_str,
    parse_str_list,
    parse_uuid,
)
from ..services import tracking as tracking_service
from ..services import experiment as experiment_service
from . import _helpers as H


def get_experiment_context(request: HttpRequest, experiment_id) -> JsonResponse:
    """读取实验的 Tracking 上下文（ID、所属项目与名称）。"""
    try:
        actor = H.require_actor(request)
        if request.GET:
            raise UnknownFieldError(set(request.GET.keys()))
        H.parse_request_body(request, allowed=())
        context = experiment_service.get_tracking_context(actor, str(experiment_id), data=get_context().data)
        return H.json_response({'id': context.id, 'project_id': context.project_id, 'name': context.name})
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def _mapping(value: object, field_name: str) -> Mapping[str, object]:
    """校验 JSON 对象。"""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValidationError(f'{field_name} 必须是 JSON 对象')
    return value


def _mapping_list(value: object, field_name: str) -> Iterable[Mapping[str, object]]:
    """校验 JSON 对象数组。"""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValidationError(f'{field_name} 必须是 JSON 对象数组')
    rows: list[Mapping[str, object]] = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValidationError(f'{field_name}[{index}] 必须是 JSON 对象')
        rows.append(item)
    return rows


def _flush_payload(body: Mapping[str, object]) -> dict[str, object]:
    """解析 flush/ingest 请求体。"""
    return {
        'batch_id': parse_str(body.get('batch_id'), 'batch_id', max_length=160),
        'params': _mapping(body.get('params'), 'params'),
        'tags': _mapping(body.get('tags'), 'tags'),
        'metrics': _mapping_list(body.get('metrics'), 'metrics'),
        'input_datasets': _mapping_list(body.get('input_datasets'), 'input_datasets'),
        'artifact_refs': _mapping_list(body.get('artifact_refs'), 'artifact_refs'),
        'end_status': parse_optional_str(body, 'end_status', max_length=32),
    }


def list_project_runs(request: HttpRequest, project_id) -> JsonResponse:
    """分页列出项目 TrackingRun（limit/offset，返回真实总数）。

    offset 经 ``offset // limit`` 换算为页码：不整除时截断到页边界
    （limit=20 且 offset=30 取第 2 页 = skip 20，而非 skip 30）。
    """
    try:
        actor = H.require_actor(request)
        limit = parse_int(request.GET.get('limit', 20), 'limit', minimum=1, maximum=200)
        offset = parse_int(request.GET.get('offset', 0), 'offset', minimum=0, maximum=1_000_000)
        page = offset // limit + 1
        payload, total = tracking_service.list_runs_page(
            actor,
            str(project_id),
            experiment_id=parse_optional_uuid(request.GET.get('experiment_id'), 'experiment_id'),
            job_id=parse_optional_uuid(request.GET.get('job_id'), 'job_id'),
            status=parse_optional_str(request.GET, 'status', max_length=32),
            page=page,
            page_size=limit,
        )
        return H.paginated_response(payload, total=total, page=page, page_size=limit)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def start_run(request: HttpRequest, project_id) -> JsonResponse:
    """创建或恢复 TrackingRun。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={
                'experiment_id',
                'job_id',
                'attempt_id',
                'name',
                'source',
                'framework',
                'tags',
                'params',
                'input_datasets',
                'offline_resume_key',
                'issue_token',
                'token_expires_seconds',
            },
            required={'experiment_id'},
        )
        payload = tracking_service.start_run(
            actor,
            str(project_id),
            parse_uuid(body['experiment_id'], 'experiment_id'),
            job_id=parse_optional_uuid(body.get('job_id'), 'job_id'),
            attempt_id=parse_optional_uuid(body.get('attempt_id'), 'attempt_id'),
            name=parse_optional_str(body, 'name', max_length=200) or '',
            source=parse_optional_str(body, 'source', max_length=32) or 'sdk',
            framework=parse_optional_str(body, 'framework', max_length=64) or '',
            tags=parse_json_object(body.get('tags'), 'tags'),
            params=parse_json_object(body.get('params'), 'params'),
            input_datasets=_mapping_list(body.get('input_datasets'), 'input_datasets'),
            offline_resume_key=parse_optional_str(body, 'offline_resume_key', max_length=160),
            issue_token=parse_bool(body.get('issue_token', False), 'issue_token'),
            token_expires_seconds=parse_int(
                body.get('token_expires_seconds', tracking_service.DEFAULT_TOKEN_EXPIRES_SECONDS),
                'token_expires_seconds',
                minimum=60,
                maximum=7 * 24 * 3600,
            ),
        )
        return H.json_response(payload, status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_run(request: HttpRequest, run_id) -> JsonResponse:
    """获取 TrackingRun。"""
    try:
        actor = H.require_actor(request)
        return H.json_response(tracking_service.get_run(actor, str(run_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def flush_run(request: HttpRequest, run_id) -> JsonResponse:
    """登录用户写入 TrackingRun 批次。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'batch_id', 'params', 'tags', 'metrics', 'input_datasets', 'artifact_refs', 'end_status'},
            required={'batch_id'},
        )
        return H.json_response(tracking_service.flush_run(actor, str(run_id), **_flush_payload(body)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def ingest_with_token(request: HttpRequest) -> JsonResponse:
    """SDK token 写入 TrackingRun 批次。"""
    try:
        body = H.parse_request_body(
            request,
            allowed={
                'token',
                'run_id',
                'batch_id',
                'params',
                'tags',
                'metrics',
                'input_datasets',
                'artifact_refs',
                'end_status',
            },
            required={'token', 'batch_id'},
        )
        payload = _flush_payload(body)
        payload['run_id'] = parse_optional_uuid(body.get('run_id'), 'run_id')
        return H.json_response(
            tracking_service.ingest_batch_with_token(
                parse_str(body['token'], 'token', max_length=512),
                **payload,
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def prepare_artifact_upload(request: HttpRequest) -> JsonResponse:
    """SDK token 获取 artifact 预上传 URL。"""
    try:
        body = H.parse_request_body(
            request,
            allowed={
                'token',
                'run_id',
                'file_name',
                'artifact_type',
                'content_type',
                'size_bytes',
                'logical_path',
                'metadata',
            },
            required={'token', 'file_name'},
        )
        payload = tracking_service.prepare_artifact_upload_with_token(
            parse_str(body['token'], 'token', max_length=512),
            run_id=parse_optional_uuid(body.get('run_id'), 'run_id'),
            file_name=parse_str(body['file_name'], 'file_name', max_length=220),
            artifact_type=parse_optional_str(body, 'artifact_type', max_length=32) or 'other',
            content_type=parse_optional_str(body, 'content_type', max_length=120) or 'application/octet-stream',
            size_bytes=parse_int(body.get('size_bytes', 0), 'size_bytes', minimum=0),
            logical_path=parse_optional_str(body, 'logical_path', max_length=500) or '',
            metadata=parse_json_object(body.get('metadata'), 'metadata'),
        )
        return H.json_response(payload, status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def complete_artifact_upload(request: HttpRequest) -> JsonResponse:
    """SDK token 完成 artifact 元数据登记。"""
    try:
        body = H.parse_request_body(
            request,
            allowed={
                'token',
                'run_id',
                'object_key',
                'artifact_type',
                'name',
                'size_bytes',
                'sha256',
                'content_type',
                'logical_path',
                'metadata',
                'checkpoint',
            },
            required={'token', 'object_key', 'artifact_type'},
        )
        payload = tracking_service.complete_artifact_upload_with_token(
            parse_str(body['token'], 'token', max_length=512),
            run_id=parse_optional_uuid(body.get('run_id'), 'run_id'),
            object_key=parse_str(body['object_key'], 'object_key', max_length=500),
            artifact_type=parse_str(body['artifact_type'], 'artifact_type', max_length=32),
            name=parse_optional_str(body, 'name', max_length=200) or '',
            size_bytes=parse_int(body.get('size_bytes', 0), 'size_bytes', minimum=0),
            sha256=parse_optional_str(body, 'sha256', max_length=64) or '',
            content_type=parse_optional_str(body, 'content_type', max_length=120) or 'application/octet-stream',
            logical_path=parse_optional_str(body, 'logical_path', max_length=500) or '',
            metadata=parse_json_object(body.get('metadata'), 'metadata'),
            checkpoint=parse_json_object(body.get('checkpoint'), 'checkpoint') if body.get('checkpoint') is not None else None,
        )
        return H.json_response(payload, status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def end_run(request: HttpRequest, run_id) -> JsonResponse:
    """结束 TrackingRun。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(request, allowed={'status'})
        return H.json_response(
            tracking_service.end_run(
                actor,
                str(run_id),
                status=parse_optional_str(body, 'status', max_length=32) or 'finished',
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def issue_token(request: HttpRequest, run_id) -> JsonResponse:
    """为 TrackingRun 签发短期 token。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(request, allowed={'scopes', 'expires_seconds'})
        scopes = parse_str_list(
            body.get('scopes') or ['tracking:write', 'artifact:write'],
            'scopes',
            item_max_length=64,
            max_items=8,
        )
        return H.json_response(
            tracking_service.issue_tracking_token(
                actor,
                str(run_id),
                scopes=tuple(scopes),
                expires_seconds=parse_int(
                    body.get('expires_seconds', tracking_service.DEFAULT_TOKEN_EXPIRES_SECONDS),
                    'expires_seconds',
                    minimum=60,
                    maximum=7 * 24 * 3600,
                ),
            ),
            status=201,
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_run_detail(request: HttpRequest, run_id) -> JsonResponse:
    """读取 TrackingRun 详情（含参数/标签/指标摘要/产物/数据集/attempt）。"""
    try:
        actor = H.require_actor(request)
        return H.json_response(tracking_service.get_run_detail(actor, str(run_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_run_metrics(request: HttpRequest, run_id) -> JsonResponse:
    """读取 TrackingRun 指标序列，支持按 name/rank/source 过滤并降采样。"""
    try:
        actor = H.require_actor(request)
        name = request.GET.get('name') or None
        rank_param = request.GET.get('rank')
        rank = parse_int(rank_param, 'rank', minimum=0) if rank_param not in (None, '') else None
        source = parse_optional_str(request.GET, 'source', max_length=32)
        max_points = parse_int(request.GET.get('max_points', tracking_service.MAX_METRIC_SERIES_POINTS), 'max_points', minimum=1, maximum=tracking_service.MAX_METRIC_SERIES_POINTS)
        return H.json_response(
            tracking_service.get_run_metrics(
                actor,
                str(run_id),
                name=name,
                rank=rank,
                source=source,
                max_points=max_points,
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_run_metric_names(request: HttpRequest, run_id) -> JsonResponse:
    """列出 TrackingRun 可用的指标名与 rank。"""
    try:
        actor = H.require_actor(request)
        return H.json_response(tracking_service.list_run_metric_names(actor, str(run_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_sdk_guide(request: HttpRequest, project_id) -> JsonResponse:
    """按项目生成 SDK 接入指南，不返回任何 token 明文。"""
    try:
        actor = H.require_actor(request)
        return H.json_response(tracking_service.get_sdk_guide(actor, str(project_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = (
    'list_project_runs',
    'start_run',
    'get_run',
    'flush_run',
    'ingest_with_token',
    'prepare_artifact_upload',
    'complete_artifact_upload',
    'end_run',
    'issue_token',
    'get_run_detail',
    'get_run_metrics',
    'list_run_metric_names',
    'get_sdk_guide',
)
