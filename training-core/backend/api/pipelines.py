"""Pipeline HTTP views."""
from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import TrainingCoreError
from ..services import pipeline as pipeline_service
from ..schemas.pipelines import parse_pipeline_validation
from . import _helpers as H


def _can_access_project(actor, project_id: str) -> bool:
    """Project membership plus the system-admin boundary used by the UI."""
    if actor.is_superuser:
        return True
    from ..services._common import user_is_project_member

    return user_is_project_member(project_id, actor.user_id)


def list_pipelines(request: HttpRequest, project_id) -> JsonResponse:
    """List all pipelines for a project."""
    try:
        actor = H.require_actor(request)
        if not _can_access_project(actor, str(project_id)):
            return H.error_response('无权访问该项目', code='training.idor', status=403)

        rows = pipeline_service.list_pipelines(
            actor.user_id,
            project_id=str(project_id),
            limit=500,
            actor_is_superuser=actor.is_superuser,
        )
        return H.paginated_response(rows)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_pipeline(request: HttpRequest, project_id) -> JsonResponse:
    """Create a new pipeline with steps and edges."""
    try:
        actor = H.require_actor(request)
        if not _can_access_project(actor, str(project_id)):
            return H.error_response('无权访问该项目', code='training.idor', status=403)

        body = H.parse_request_body(
            request,
            allowed={'name', 'description', 'steps', 'edges'},
            required={'name', 'steps'},
        )
        draft = parse_pipeline_validation(body)
        result = pipeline_service.create_pipeline(
            actor_user_id=actor.user_id,
            project_id=str(project_id),
            name=draft.name or '',
            description=draft.description or '',
            steps=draft.steps or (),
            edges=draft.edges or (),
        )
        return H.json_response(result, status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_pipeline(request: HttpRequest, pipeline_id) -> JsonResponse:
    """Get a pipeline definition with steps and edges."""
    try:
        actor = H.require_actor(request)
        pipeline = pipeline_service.get_pipeline(str(pipeline_id))
        if not _can_access_project(actor, pipeline['project_id']):
            return H.error_response('无权访问该流水线', code='training.idor', status=403)
        return H.json_response(pipeline)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def trigger_pipeline_run(request: HttpRequest, pipeline_id) -> JsonResponse:
    """Trigger a pipeline run."""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'experiment_id'},
        )
        pipeline = pipeline_service.get_pipeline(str(pipeline_id))
        if not _can_access_project(actor, pipeline['project_id']):
            return H.error_response('无权访问该流水线', code='training.idor', status=403)

        readiness = pipeline_service.validate_pipeline_definition(
            actor_user_id=actor.user_id,
            pipeline_id=str(pipeline_id),
            actor_is_superuser=actor.is_superuser,
        )
        if not readiness['ready_to_run']:
            return H.error_response(
                '流水线尚未配置完成，无法执行',
                code='training.pipeline_not_ready',
                status=400,
                extra={'errors': readiness['errors'], 'warnings': readiness['warnings']},
            )

        result = pipeline_service.trigger_pipeline_run(
            actor_user_id=actor.user_id,
            pipeline_id=str(pipeline_id),
            experiment_id=body.get('experiment_id'),
            actor_is_superuser=actor.is_superuser,
        )
        return H.json_response(result, status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_pipeline_run(request: HttpRequest, run_id) -> JsonResponse:
    """Get pipeline run details with step runs."""
    try:
        actor = H.require_actor(request)
        run = pipeline_service.get_pipeline_run(str(run_id))
        if not _can_access_project(actor, run['project_id']):
            return H.error_response('无权访问该运行', code='training.idor', status=403)
        return H.json_response(run)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def cancel_pipeline_run(request: HttpRequest, run_id) -> JsonResponse:
    """Cancel a pipeline run."""
    try:
        actor = H.require_actor(request)
        run = pipeline_service.get_pipeline_run(str(run_id))
        if not _can_access_project(actor, run['project_id']):
            return H.error_response('无权访问该运行', code='training.idor', status=403)

        result = pipeline_service.cancel_pipeline_run(
            run_id=str(run_id),
            actor_user_id=actor.user_id,
            actor_is_superuser=actor.is_superuser,
        )
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def update_pipeline(request: HttpRequest, pipeline_id) -> JsonResponse:
    """更新流水线定义。"""
    try:
        actor = H.require_actor(request)
        pipeline = pipeline_service.get_pipeline(str(pipeline_id))
        if not _can_access_project(actor, pipeline['project_id']):
            return H.error_response('无权访问该流水线', code='training.idor', status=403)

        body = H.parse_request_body(
            request,
            allowed={'name', 'description', 'steps', 'edges'},
        )
        draft = parse_pipeline_validation(body)
        result = pipeline_service.update_pipeline(
            actor_user_id=actor.user_id,
            pipeline_id=str(pipeline_id),
            name=draft.name,
            description=draft.description,
            steps=draft.steps,
            edges=draft.edges,
            actor_is_superuser=actor.is_superuser,
        )
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def validate_pipeline(request: HttpRequest, pipeline_id) -> JsonResponse:
    """Validate an editor draft without persisting it."""
    try:
        actor = H.require_actor(request)
        pipeline = pipeline_service.get_pipeline(str(pipeline_id))
        if not _can_access_project(actor, pipeline['project_id']):
            return H.error_response('无权访问该流水线', code='training.forbidden', status=403)

        body = H.parse_request_body(
            request,
            allowed={'name', 'description', 'steps', 'edges'},
        )
        draft = parse_pipeline_validation(body)
        result = pipeline_service.validate_pipeline_definition(
            actor_user_id=actor.user_id,
            pipeline_id=str(pipeline_id),
            name=draft.name,
            description=draft.description,
            steps=draft.steps,
            edges=draft.edges,
            actor_is_superuser=actor.is_superuser,
        )
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_pipeline(request: HttpRequest, pipeline_id) -> JsonResponse:
    """删除流水线定义。"""
    try:
        actor = H.require_actor(request)
        pipeline = pipeline_service.get_pipeline(str(pipeline_id))
        if not _can_access_project(actor, pipeline['project_id']):
            return H.error_response('无权访问该流水线', code='training.idor', status=403)

        result = pipeline_service.delete_pipeline(
            actor_user_id=actor.user_id,
            pipeline_id=str(pipeline_id),
            actor_is_superuser=actor.is_superuser,
        )
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_pipeline_runs(request: HttpRequest, project_id) -> JsonResponse:
    """列出项目内流水线运行记录。"""
    try:
        actor = H.require_actor(request)
        state = request.GET.get('state') or None
        pipeline_id = request.GET.get('pipeline_id') or None
        limit = 100
        try:
            limit = int(request.GET.get('limit') or '100')
        except (TypeError, ValueError):
            pass
        result = pipeline_service.list_pipeline_runs(
            actor_user_id=actor.user_id,
            project_id=str(project_id),
            pipeline_id=pipeline_id,
            state=state,
            limit=limit,
            actor_is_superuser=actor.is_superuser,
        )
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_pipeline_lineage(request: HttpRequest, pipeline_id) -> JsonResponse:
    """获取流水线血缘图。"""
    try:
        actor = H.require_actor(request)
        run_id = request.GET.get('run_id') or None
        lineage = pipeline_service.get_pipeline_lineage(
            str(pipeline_id),
            run_id=run_id,
        )
        if not _can_access_project(actor, lineage['project_id']):
            return H.error_response('无权访问该流水线', code='training.idor', status=403)
        return H.json_response(lineage)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def set_step_contract(request: HttpRequest, pipeline_id, step_id) -> JsonResponse:
    """设置步骤输入输出契约。"""
    try:
        actor = H.require_actor(request)
        pipeline = pipeline_service.get_pipeline(str(pipeline_id))
        if not _can_access_project(actor, pipeline['project_id']):
            return H.error_response('无权访问该流水线', code='training.idor', status=403)

        body = H.parse_request_body(
            request,
            allowed={'contract_type', 'name', 'schema_json', 'artifact_uri_pattern', 'required'},
            required={'contract_type', 'name'},
        )
        result = pipeline_service.set_step_contract(
            pipeline_step_id=str(step_id),
            pipeline_id=str(pipeline_id),
            project_id=pipeline['project_id'],
            contract_type=body['contract_type'],
            name=body['name'],
            schema_json=body.get('schema_json'),
            artifact_uri_pattern=body.get('artifact_uri_pattern', ''),
            required=body.get('required', True),
        )
        return H.json_response(result, status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_step_contracts(request: HttpRequest, pipeline_id, step_id) -> JsonResponse:
    """获取步骤契约列表。"""
    try:
        actor = H.require_actor(request)
        pipeline = pipeline_service.get_pipeline(str(pipeline_id))
        if not _can_access_project(actor, pipeline['project_id']):
            return H.error_response('无权访问该流水线', code='training.idor', status=403)

        contract_type = request.GET.get('type') or None
        result = pipeline_service.get_step_contracts(
            str(step_id),
            pipeline_id=str(pipeline_id),
            contract_type=contract_type,
        )
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def set_conditional_edge(request: HttpRequest, pipeline_id) -> JsonResponse:
    """设置条件分支边。"""
    try:
        actor = H.require_actor(request)
        pipeline = pipeline_service.get_pipeline(str(pipeline_id))
        if not _can_access_project(actor, pipeline['project_id']):
            return H.error_response('无权访问该流水线', code='training.idor', status=403)

        body = H.parse_request_body(
            request,
            allowed={'from_step_id', 'to_step_id', 'condition_expr', 'condition_type', 'priority'},
            required={'from_step_id', 'to_step_id'},
        )
        result = pipeline_service.set_conditional_edge(
            pipeline_id=str(pipeline_id),
            from_step_id=body['from_step_id'],
            to_step_id=body['to_step_id'],
            condition_expr=body.get('condition_expr', ''),
            condition_type=body.get('condition_type', 'expr'),
            priority=body.get('priority', 0),
        )
        return H.json_response(result, status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_conditionals(request: HttpRequest, pipeline_id) -> JsonResponse:
    """获取流水线条件分支列表。"""
    try:
        actor = H.require_actor(request)
        pipeline = pipeline_service.get_pipeline(str(pipeline_id))
        if not _can_access_project(actor, pipeline['project_id']):
            return H.error_response('无权访问该流水线', code='training.idor', status=403)

        result = pipeline_service.get_conditionals(str(pipeline_id))
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)
