"""HPO HTTP API。

提供 HPO Study 的创建、启动、暂停、取消和 Trial 查询。
权限：``hpo.read`` / ``hpo.write``。
"""
from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import TrainingCoreError
from ..schemas.hpo import parse_job_template
from ..services import hpo
from . import _helpers as H


def list_studies(request: HttpRequest, project_id) -> JsonResponse:
    """列出项目内 HPO Study。"""
    try:
        actor = H.require_actor(request)
        return H.json_response(hpo.list_studies(actor, str(project_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_study(request: HttpRequest, project_id) -> JsonResponse:
    """创建 HPO Study。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed=('experiment_id', 'name', 'strategy', 'objective_metric',
                     'direction', 'max_trials', 'max_concurrent_trials',
                     'max_total_gpu_hours', 'search_space', 'job_template',
                     'asha_num_rungs', 'asha_divisor', 'asha_rung_interval'),
        )
        if isinstance(body.get('job_template'), dict) and 'code_snapshot_id' in body['job_template']:
            from ..exceptions import UnknownFieldError
            raise UnknownFieldError({'job_template.code_snapshot_id'})
        return H.json_response(
            hpo.create_study(
                actor, str(project_id),
                experiment_id=body.get('experiment_id', ''),
                name=body.get('name', ''),
                strategy=body.get('strategy', 'random'),
                objective_metric=body.get('objective_metric', 'loss'),
                direction=body.get('direction', 'minimize'),
                max_trials=body.get('max_trials', 10),
                max_concurrent_trials=body.get('max_concurrent_trials', 1),
                max_total_gpu_hours=body.get('max_total_gpu_hours', '0'),
                search_space=body.get('search_space'),
                job_template=parse_job_template(body.get('job_template')),
                asha_num_rungs=body.get('asha_num_rungs', 3),
                asha_divisor=body.get('asha_divisor', 4),
                asha_rung_interval=body.get('asha_rung_interval', 100),
            ),
            status=201,
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_study(request: HttpRequest, project_id, study_id) -> JsonResponse:
    """获取单个 HPO Study。"""
    try:
        actor = H.require_actor(request)
        return H.json_response(hpo.get_study(actor, str(project_id), str(study_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def start_study(request: HttpRequest, project_id, study_id) -> JsonResponse:
    """启动 Study。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(request, allowed=('approval_token',))
        return H.json_response(
            hpo.start_study(
                actor,
                str(project_id),
                str(study_id),
                approval_token=str(body.get('approval_token') or ''),
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def pause_study(request: HttpRequest, project_id, study_id) -> JsonResponse:
    """暂停 Study。"""
    try:
        actor = H.require_actor(request)
        return H.json_response(hpo.pause_study(actor, str(project_id), str(study_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def cancel_study(request: HttpRequest, project_id, study_id) -> JsonResponse:
    """取消 Study。"""
    try:
        actor = H.require_actor(request)
        return H.json_response(hpo.cancel_study(actor, str(project_id), str(study_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_trials(request: HttpRequest, project_id, study_id) -> JsonResponse:
    """列出 Study 下的 Trial。"""
    try:
        actor = H.require_actor(request)
        return H.json_response(hpo.list_trials(actor, str(project_id), str(study_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = [
    'list_studies', 'create_study', 'get_study',
    'start_study', 'pause_study', 'cancel_study',
    'list_trials',
]
