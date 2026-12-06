"""实验报告 HTTP API。

支持生成、列出、获取、删除实验报告。
权限：``experiment.read`` / ``experiment.write``。
"""
from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse
from src.plugin_sdk.runtime import get_context

from ..exceptions import TrainingCoreError, ValidationError
from ..schemas.experiment_reports import REPORT_GENERATE_FIELDS, parse_report_generate, parse_report_list
from ..services import experiment_reports
from . import _helpers as H


def generate_report(request: HttpRequest, project_id) -> JsonResponse:
    """生成实验报告（POST，复用 experiment_analysis + compare_runs 快照）。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed=REPORT_GENERATE_FIELDS,
        )
        parsed = parse_report_generate(body)
        idempotency_key = str(request.headers.get('Idempotency-Key') or '').strip()
        if not idempotency_key:
            raise ValidationError('缺少 Idempotency-Key')
        return H.json_response(
            experiment_reports.generate_experiment_report(
                get_context().data,
                actor,
                project_id=str(project_id),
                idempotency_key=idempotency_key,
                title=parsed.title,
                experiment_id=parsed.experiment_id,
                job_ids=list(parsed.job_ids) or None,
                run_ids=list(parsed.run_ids) or None,
                metric_names=list(parsed.metric_names) or None,
                param_keys=list(parsed.param_keys) or None,
                max_points=parsed.max_points,
                object_key=parsed.object_key,
                report_format=parsed.report_format,
            ),
            status=201,
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_reports(request: HttpRequest, project_id) -> JsonResponse:
    """列出实验报告。"""
    try:
        actor = H.require_actor(request)
        parsed = parse_report_list({key: request.GET.getlist(key) for key in request.GET.keys()})
        if parsed.view == 'catalog':
            return H.json_response(experiment_reports.list_report_catalog(
                get_context().data, actor, str(project_id), experiment_id=parsed.experiment_id,
                limit=parsed.limit, page=parsed.page,
            ))
        return H.json_response(
            experiment_reports.list_experiment_reports(
                get_context().data,
                actor,
                project_id=str(project_id),
                experiment_id=parsed.experiment_id,
                limit=parsed.limit,
                page=parsed.page,
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_report(request: HttpRequest, project_id, report_id) -> JsonResponse:
    """获取单个实验报告。"""
    try:
        actor = H.require_actor(request)
        return H.json_response(
            experiment_reports.get_experiment_report(
                get_context().data, actor, str(project_id), str(report_id),
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_report(request: HttpRequest, project_id, report_id) -> JsonResponse:
    """删除实验报告。"""
    try:
        actor = H.require_actor(request)
        experiment_reports.delete_experiment_report(
            get_context().data, actor, str(project_id), str(report_id),
        )
        return H.json_response({'deleted': True})
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = [
    'generate_report',
    'list_reports',
    'get_report',
    'delete_report',
]
