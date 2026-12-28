"""产物、检查点与模型版本的 HTTP 视图。"""
from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import TrainingCoreError
from ..serializers import (
    enforce_field_shape,
    parse_bool,
    parse_int,
    parse_json_object,
    parse_optional_str,
    parse_optional_uuid,
    parse_str,
    parse_uuid,
)
from ..services import artifact_delivery, artifacts as artifact_service
from . import _helpers as H


def _parse_checkpoint(body: dict) -> dict | None:
    """解析可选的检查点字段，拒绝未知子字段。

    Args:
        body: 已校验形状的请求体。

    Returns:
        归一后的检查点字段字典；未提供检查点时返回 ``None``。

    Raises:
        TrainingCoreError: ``checkpoint`` 不是对象、含未知字段或取值非法。
    """
    if 'checkpoint' not in body or body.get('checkpoint') in (None, ''):
        return None
    checkpoint = parse_json_object(body.get('checkpoint'), 'checkpoint')
    enforce_field_shape(
        checkpoint,
        allowed={'step', 'metric_name', 'metric_value', 'is_latest', 'is_best', 'retention_policy'},
    )
    parsed = {
        'metric_name': parse_optional_str(checkpoint, 'metric_name', max_length=100) or '',
        'metric_value': checkpoint.get('metric_value'),
        'retention_policy': parse_optional_str(checkpoint, 'retention_policy', max_length=32) or 'keep',
    }
    if 'step' in checkpoint:
        parsed['step'] = parse_int(checkpoint['step'], 'checkpoint.step', minimum=0)
    if 'is_latest' in checkpoint:
        parsed['is_latest'] = parse_bool(checkpoint['is_latest'], 'checkpoint.is_latest')
    if 'is_best' in checkpoint:
        parsed['is_best'] = parse_bool(checkpoint['is_best'], 'checkpoint.is_best')
    return parsed


def list_job_artifacts(request: HttpRequest, job_id) -> JsonResponse:
    """分页列出任务的产物。"""
    try:
        actor = H.require_actor(request)
        return H.paginated_response(artifact_service.list_artifacts(actor, str(job_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def retry_job_artifact_collection(request: HttpRequest, job_id) -> JsonResponse:
    """重试任务产物的收集与发布流程。"""
    try:
        actor = H.require_actor(request)
        return H.json_response(artifact_delivery.api_retry_artifact_collection(actor, str(job_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def discard_job_artifact_collection(request: HttpRequest, job_id) -> JsonResponse:
    """申请放弃未上传的任务产物集合，需显式确认并携带请求令牌。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(request, allowed={'confirm_discard','request_token'}, required={'confirm_discard','request_token'})
        if body.get('confirm_discard') is not True:
            from ..exceptions import ValidationError
            raise ValidationError('必须明确确认放弃未上传产物')
        return H.json_response(artifact_delivery.request_publication_discard(actor, str(job_id),request_token=body['request_token']))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_job_checkpoints(request: HttpRequest, job_id) -> JsonResponse:
    """分页列出任务产生的检查点。"""
    try:
        actor = H.require_actor(request)
        return H.paginated_response(artifact_service.list_checkpoints(actor, str(job_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def register_artifact(request: HttpRequest, job_id) -> JsonResponse:
    """为任务登记产物，校验对象存在性与字段形状后落库。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={
                'artifact_type', 'name', 'object_key', 'size_bytes', 'sha256',
                'content_type', 'source', 'metadata', 'checkpoint', 'created_by_plugin',
            },
            required={'artifact_type', 'object_key'},
        )
        payload = artifact_service.register_artifact(
            actor,
            str(job_id),
            verify_object=True,
            artifact_type=parse_str(body['artifact_type'], 'artifact_type', max_length=32),
            name=parse_optional_str(body, 'name', max_length=200) or '',
            object_key=parse_str(body['object_key'], 'object_key', max_length=500),
            size_bytes=parse_int(body.get('size_bytes', 0), 'size_bytes', minimum=0),
            sha256=parse_optional_str(body, 'sha256', max_length=64) or '',
            content_type=parse_optional_str(body, 'content_type', max_length=120) or 'application/octet-stream',
            source=parse_optional_str(body, 'source', max_length=40) or 'runner',
            metadata=parse_json_object(body.get('metadata'), 'metadata'),
            checkpoint=_parse_checkpoint(body),
            created_by_plugin=parse_optional_str(body, 'created_by_plugin', max_length=80) or '',
        )
        return H.json_response(payload, status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_artifact(request: HttpRequest, artifact_id) -> JsonResponse:
    """删除指定产物记录及其对象。"""
    try:
        actor = H.require_actor(request)
        H.parse_request_body(request, allowed=set())
        return H.json_response(artifact_service.delete_artifact(actor, str(artifact_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_artifact_download_url(request: HttpRequest, artifact_id) -> JsonResponse:
    """签发产物下载地址；受控流式下载模式额外签发下载票据。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(request, allowed={'expires_seconds'})
        expires_seconds = parse_int(body.get('expires_seconds', 600), 'expires_seconds', minimum=60, maximum=3600)
        result=artifact_service.get_artifact_download_url(actor, str(artifact_id), expires_seconds=expires_seconds)
        if result.get('download_mode')=='guarded_stream':
            from src.plugin_sdk.download import issue_stream_download_ticket
            result.update(issue_stream_download_ticket(request,result['download_url']))
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def mark_checkpoint_latest(request: HttpRequest, checkpoint_id) -> JsonResponse:
    """把检查点标记为任务内最新检查点。"""
    try:
        actor = H.require_actor(request)
        H.parse_request_body(request, allowed=set())
        return H.json_response(artifact_service.mark_checkpoint(actor, str(checkpoint_id), latest=True))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def mark_checkpoint_best(request: HttpRequest, checkpoint_id) -> JsonResponse:
    """把检查点标记为任务内最优检查点。"""
    try:
        actor = H.require_actor(request)
        H.parse_request_body(request, allowed=set())
        return H.json_response(artifact_service.mark_checkpoint(actor, str(checkpoint_id), best=True))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_job_model_versions(request: HttpRequest, job_id) -> JsonResponse:
    """分页列出任务产出的模型版本。"""
    try:
        actor = H.require_actor(request)
        return H.paginated_response(artifact_service.list_model_versions(actor, str(job_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def register_model_version(request: HttpRequest, job_id) -> JsonResponse:
    """从产物登记模型版本，并记录数据集版本、代码提交与环境预设关联。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={
                'artifact_id', 'version_name', 'dataset_version_ids', 'git_commit_sha',
                'env_preset_version_id', 'status', 'approval_state', 'metrics', 'metadata',
            },
            required={'artifact_id', 'version_name'},
        )
        dataset_ids = body.get('dataset_version_ids')
        if dataset_ids is not None:
            if not isinstance(dataset_ids, list):
                from ..exceptions import ValidationError
                raise ValidationError('dataset_version_ids 必须是 UUID 数组')
            dataset_ids = [parse_uuid(item, f'dataset_version_ids[{index}]') for index, item in enumerate(dataset_ids)]
        payload = artifact_service.register_model_version(
            actor,
            str(job_id),
            artifact_id=parse_uuid(body['artifact_id'], 'artifact_id'),
            version_name=parse_str(body['version_name'], 'version_name', max_length=120),
            dataset_version_ids=dataset_ids,
            git_commit_sha=parse_optional_str(body, 'git_commit_sha', max_length=64) or '',
            env_preset_version_id=parse_optional_uuid(body.get('env_preset_version_id'), 'env_preset_version_id'),
            status=parse_optional_str(body, 'status', max_length=32) or 'draft',
            approval_state=parse_optional_str(body, 'approval_state', max_length=32) or 'not_required',
            metrics=parse_json_object(body.get('metrics'), 'metrics'),
            metadata=parse_json_object(body.get('metadata'), 'metadata'),
        )
        return H.json_response(payload, status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_model_evaluations(request: HttpRequest, model_version_id) -> JsonResponse:
    """分页列出模型版本的评估记录。"""
    try:
        actor = H.require_actor(request)
        return H.paginated_response(artifact_service.list_evaluations(actor, str(model_version_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def register_evaluation(request: HttpRequest, model_version_id) -> JsonResponse:
    """为模型版本登记一次评估结果与指标。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'evaluator', 'dataset_version_id', 'metrics', 'status', 'summary'},
            required={'metrics'},
        )
        payload = artifact_service.register_evaluation(
            actor,
            str(model_version_id),
            evaluator=parse_optional_str(body, 'evaluator', max_length=100) or '',
            dataset_version_id=parse_optional_uuid(body.get('dataset_version_id'), 'dataset_version_id'),
            metrics=parse_json_object(body['metrics'], 'metrics'),
            status=parse_optional_str(body, 'status', max_length=32) or 'completed',
            summary=parse_optional_str(body, 'summary', max_length=5000) or '',
        )
        return H.json_response(payload, status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = (
    'list_job_artifacts',
    'register_artifact',
    'delete_artifact',
    'get_artifact_download_url',
    'list_job_checkpoints',
    'mark_checkpoint_latest',
    'mark_checkpoint_best',
    'list_job_model_versions',
    'register_model_version',
    'list_model_evaluations',
    'register_evaluation',
)


def download_guarded_artifact(request, artifact_id):
    """经可见性校验后以受控流方式下载产物。"""
    try:
        actor=H.require_actor(request)
        artifact=artifact_service._artifact_visible(actor,str(artifact_id))
        from ..services.guarded_artifact_read import response
        return response(artifact_service._artifact_storage(),artifact,request)
    except TrainingCoreError as exc:
        return H.from_exception(exc)
