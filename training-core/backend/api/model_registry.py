"""模型注册表 HTTP API。

提供 RegisteredModel / Version / Alias / Signature / Card / PromotionRequest
的完整 CRUD 路由。
权限：``model.read`` / ``model.write`` / ``model.admin``。
"""
from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import TrainingCoreError, ValidationError
from ..services import model_registry
from . import _helpers as H


def _required_expected_updated_at(body: dict[str, object]) -> str:
    """读取公开写接口必须携带的乐观锁修订令牌。"""
    value = str(body.get('expected_updated_at') or '').strip()
    if not value:
        raise ValidationError('expected_updated_at 为必填字段')
    return value


def _review_credentials(body: dict[str, object]) -> dict[str, str]:
    """仅转交本次决策的验证码，不写入审批记录。"""
    token = body.get('step_up_token', '')
    method = body.get('step_up_method', 'totp')
    if not isinstance(token, str) or len(token) > 128 or method != 'totp':
        raise ValidationError('二次验证参数无效')
    return {'step_up_token': token.strip(), 'step_up_method': method} if token else {}


def list_models(request: HttpRequest, project_id) -> JsonResponse:
    """列出项目内注册模型。"""
    try:
        actor = H.require_actor(request)
        include_archived = (request.GET.get('include_archived') or '').lower() in ('1', 'true', 'yes')
        return H.json_response(
            model_registry.list_registered_models(
                actor, str(project_id), include_archived=include_archived,
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_model(request: HttpRequest, project_id) -> JsonResponse:
    """创建注册模型。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(request, allowed=('name', 'description', 'visibility'))
        return H.json_response(
            model_registry.create_registered_model(
                actor, str(project_id),
                name=body.get('name', ''),
                description=body.get('description', ''),
                visibility=body.get('visibility', 'project'),
            ),
            status=201,
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_model(request: HttpRequest, model_id) -> JsonResponse:
    """获取单个注册模型。"""
    try:
        actor = H.require_actor(request)
        project_id = model_registry.resolve_model_project_id(actor, str(model_id))
        return H.json_response(
            model_registry.get_registered_model(actor, str(project_id), str(model_id))
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def update_model(request: HttpRequest, model_id) -> JsonResponse:
    """更新注册模型。"""
    try:
        actor = H.require_actor(request)
        project_id = model_registry.resolve_model_project_id(actor, str(model_id))
        body = H.parse_request_body(
            request,
            allowed=('description', 'visibility', 'archived', 'expected_updated_at'),
        )
        return H.json_response(
            model_registry.update_registered_model(
                actor, str(project_id), str(model_id),
                description=body.get('description'),
                visibility=body.get('visibility'),
                archived=body.get('archived'),
                expected_updated_at=_required_expected_updated_at(body),
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_model(request: HttpRequest, model_id) -> JsonResponse:
    """删除注册模型。"""
    try:
        actor = H.require_actor(request)
        project_id = model_registry.resolve_model_project_id(actor, str(model_id))
        body = H.parse_request_body(request, allowed=('expected_updated_at',))
        model_registry.delete_registered_model(
            actor,
            str(project_id),
            str(model_id),
            expected_updated_at=_required_expected_updated_at(body),
        )
        return H.json_response({'deleted': True})
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_versions(request: HttpRequest, model_id) -> JsonResponse:
    """列出注册模型的版本。"""
    try:
        actor = H.require_actor(request)
        project_id = model_registry.resolve_model_project_id(actor, str(model_id))
        stage = request.GET.get('stage') or None
        status = request.GET.get('status') or None
        return H.json_response(
            model_registry.list_model_versions(
                actor, str(project_id), str(model_id),
                stage=stage, status=status,
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_version(request: HttpRequest, model_id) -> JsonResponse:
    """创建模型版本。"""
    try:
        actor = H.require_actor(request)
        project_id = model_registry.resolve_model_project_id(actor, str(model_id))
        body = H.parse_request_body(
            request,
            allowed=('source_run_id', 'source_job_id', 'source_artifact_id',
                     'source_model_version_id', 'description', 'object_key',
                     'lineage', 'status'),
        )
        return H.json_response(
            model_registry.create_model_version(
                actor, str(project_id), str(model_id),
                source_run_id=body.get('source_run_id'),
                source_job_id=body.get('source_job_id'),
                source_artifact_id=body.get('source_artifact_id'),
                source_model_version_id=body.get('source_model_version_id'),
                description=body.get('description', ''),
                object_key=body.get('object_key', ''),
                lineage=body.get('lineage'),
                status=body.get('status', 'draft'),
            ),
            status=201,
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_version(request: HttpRequest, version_id) -> JsonResponse:
    """获取单个模型版本。"""
    try:
        actor = H.require_actor(request)
        project_id = model_registry.resolve_version_project_id(actor, str(version_id))
        return H.json_response(
            model_registry.get_model_version(actor, str(project_id), str(version_id))
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def transition_version_stage(request: HttpRequest, version_id) -> JsonResponse:
    """转换版本 stage（高风险需审批）。"""
    try:
        actor = H.require_actor(request)
        project_id = model_registry.resolve_version_project_id(actor, str(version_id))
        body = H.parse_request_body(
            request,
            allowed=('to_stage', 'reason', 'approval_token', 'expected_updated_at'),
        )
        return H.json_response(
            model_registry.transition_stage(
                actor, str(project_id), str(version_id),
                to_stage=body.get('to_stage', ''),
                reason=body.get('reason', ''),
                approval_token=body.get('approval_token', ''),
                expected_updated_at=_required_expected_updated_at(body),
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_version_download_url(request: HttpRequest, version_id) -> JsonResponse:
    """获取模型版本对象的预签名下载 URL。"""
    try:
        actor = H.require_actor(request)
        project_id = model_registry.resolve_version_project_id(actor, str(version_id))
        body = H.parse_request_body(request, allowed=('expires_seconds',))
        result=model_registry.get_model_version_download_url(actor,str(project_id),str(version_id),
            expires_seconds=int(body.get('expires_seconds') or 600))
        if result.get('download_mode')=='guarded_stream':
            from src.plugin_sdk.download import issue_stream_download_ticket
            result.update(issue_stream_download_ticket(request,result['download_url']))
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_aliases(request: HttpRequest, model_id) -> JsonResponse:
    """列出别名。"""
    try:
        actor = H.require_actor(request)
        project_id = model_registry.resolve_model_project_id(actor, str(model_id))
        return H.json_response(
            model_registry.list_aliases(actor, str(project_id), str(model_id))
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def set_alias(request: HttpRequest, model_id) -> JsonResponse:
    """设置或更新别名。"""
    try:
        actor = H.require_actor(request)
        project_id = model_registry.resolve_model_project_id(actor, str(model_id))
        body = H.parse_request_body(
            request,
            allowed=('alias', 'version_id', 'expected_updated_at'),
            required={'alias', 'version_id'},
        )
        existing_alias = next(
            (
                item
                for item in model_registry.list_aliases(actor, str(project_id), str(model_id))
                if item['alias'] == str(body.get('alias') or '').strip()
            ),
            None,
        )
        expected_updated_at = (
            _required_expected_updated_at(body) if existing_alias is not None else None
        )
        return H.json_response(
            model_registry.set_alias(
                actor, str(project_id), str(model_id),
                alias=body.get('alias', ''),
                version_id=body['version_id'],
                expected_updated_at=expected_updated_at,
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_alias(request: HttpRequest, model_id, alias) -> JsonResponse:
    """删除别名。"""
    try:
        actor = H.require_actor(request)
        project_id = model_registry.resolve_model_project_id(actor, str(model_id))
        body = H.parse_request_body(request, allowed=('expected_updated_at',))
        model_registry.delete_alias(
            actor,
            str(project_id),
            str(model_id),
            str(alias),
            expected_updated_at=_required_expected_updated_at(body),
        )
        return H.json_response({'deleted': True})
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_signature(request: HttpRequest, version_id) -> JsonResponse:
    """获取版本签名。"""
    try:
        actor = H.require_actor(request)
        project_id = model_registry.resolve_version_project_id(actor, str(version_id))
        result = model_registry.get_signature(actor, str(project_id), str(version_id))
        return H.json_response(result if result is not None else {})
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def set_signature(request: HttpRequest, version_id) -> JsonResponse:
    """创建或更新版本签名。"""
    try:
        actor = H.require_actor(request)
        project_id = model_registry.resolve_version_project_id(actor, str(version_id))
        body = H.parse_request_body(
            request,
            allowed=(
                'inputs', 'outputs', 'params', 'examples_artifact_id',
                'expected_updated_at',
            ),
        )
        existing_signature = model_registry.get_signature(
            actor,
            str(project_id),
            str(version_id),
        )
        return H.json_response(
            model_registry.set_signature(
                actor, str(project_id), str(version_id),
                inputs=body.get('inputs'),
                outputs=body.get('outputs'),
                params=body.get('params'),
                examples_artifact_id=body.get('examples_artifact_id'),
                expected_updated_at=(
                    _required_expected_updated_at(body)
                    if existing_signature is not None
                    else None
                ),
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_card(request: HttpRequest, version_id) -> JsonResponse:
    """获取模型卡片。"""
    try:
        actor = H.require_actor(request)
        project_id = model_registry.resolve_version_project_id(actor, str(version_id))
        result = model_registry.get_model_card(actor, str(project_id), str(version_id))
        return H.json_response(result if result is not None else {})
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def set_card(request: HttpRequest, version_id) -> JsonResponse:
    """创建或更新模型卡片。"""
    try:
        actor = H.require_actor(request)
        project_id = model_registry.resolve_version_project_id(actor, str(version_id))
        body = H.parse_request_body(
            request,
            allowed=(
                'body_md', 'risks', 'intended_use', 'limitations',
                'expected_updated_at',
            ),
        )
        existing_card = model_registry.get_model_card(
            actor,
            str(project_id),
            str(version_id),
        )
        return H.json_response(
            model_registry.set_model_card(
                actor, str(project_id), str(version_id),
                body_md=body.get('body_md', ''),
                risks=body.get('risks'),
                intended_use=body.get('intended_use'),
                limitations=body.get('limitations'),
                expected_updated_at=(
                    _required_expected_updated_at(body)
                    if existing_card is not None
                    else None
                ),
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_promotion_requests(request: HttpRequest, project_id) -> JsonResponse:
    """列出晋级请求。"""
    try:
        actor = H.require_actor(request)
        version_id = request.GET.get('version_id') or None
        state = request.GET.get('state') or None
        return H.json_response(
            model_registry.list_promotion_requests(
                actor, str(project_id),
                version_id=version_id, state=state,
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_promotion_request(request: HttpRequest, request_id) -> JsonResponse:
    """获取单个晋级请求。"""
    try:
        actor = H.require_actor(request)
        project_id = model_registry.resolve_promotion_project_id(actor, str(request_id))
        return H.json_response(
            model_registry.get_promotion_request(actor, str(project_id), str(request_id))
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def approve_promotion(request: HttpRequest, request_id) -> JsonResponse:
    """审批通过晋级请求。"""
    try:
        actor = H.require_actor(request)
        project_id = model_registry.resolve_promotion_project_id(actor, str(request_id))
        body = H.parse_request_body(
            request,
            allowed=('expected_updated_at', 'step_up_token', 'step_up_method'),
        )
        return H.json_response(
            model_registry.approve_promotion_request(
                actor, str(project_id), str(request_id),
                **_review_credentials(body),
                expected_updated_at=_required_expected_updated_at(body),
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def reject_promotion(request: HttpRequest, request_id) -> JsonResponse:
    """拒绝晋级请求。"""
    try:
        actor = H.require_actor(request)
        project_id = model_registry.resolve_promotion_project_id(actor, str(request_id))
        body = H.parse_request_body(
            request,
            allowed=('reason', 'expected_updated_at', 'step_up_token', 'step_up_method'),
        )
        return H.json_response(
            model_registry.reject_promotion_request(
                actor, str(project_id), str(request_id),
                **_review_credentials(body),
                reason=body.get('reason', ''),
                expected_updated_at=_required_expected_updated_at(body),
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = [
    'list_models', 'create_model', 'get_model', 'update_model', 'delete_model',
    'list_versions', 'create_version', 'get_version', 'transition_version_stage',
    'get_version_download_url',
    'list_aliases', 'set_alias', 'delete_alias',
    'get_signature', 'set_signature',
    'get_card', 'set_card',
    'list_promotion_requests', 'get_promotion_request',
    'approve_promotion', 'reject_promotion',
]


def download_guarded_version(request,version_id):
    """校验模型版本绑定的保护产物后以受控流方式下载。"""
    try:
        actor=H.require_actor(request)
        project=str(model_registry.resolve_version_project_id(actor,str(version_id)))
        from ..services import model_registry_operations as operations
        from ..services.artifacts import _artifact_storage
        from ..services.guarded_artifact_read import response
        row=operations.visible_version(actor,project,str(version_id))
        key=operations._version_object_key(project,row.source_job_id,row.source_artifact_id,row.object_key)
        artifact=operations.ArtifactRepository(operations.facade._get_plugin().ctx.data).artifact(row.source_artifact_id) if row.source_artifact_id else None
        if artifact is None or artifact.object_key!=key:
            from ..exceptions import Forbidden
            raise Forbidden('模型未绑定可下载的保护产物')
        return response(_artifact_storage(),artifact,request)
    except TrainingCoreError as exc:
        return H.from_exception(exc)
