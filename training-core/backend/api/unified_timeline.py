"""统一训练时间线 HTTP API。

提供按 project / run / job 查询统一时间线、来源分布摘要。
权限：``tracking.read``。
"""
from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import TrainingCoreError, ValidationError
from ..services import unified_timeline as timeline_service
from . import _helpers as H


def list_unified_timeline(request: HttpRequest, project_id) -> JsonResponse:
    """查询项目内统一时间线。"""
    try:
        actor = H.require_actor(request)
        run_id = request.GET.get('run_id') or None
        job_id = request.GET.get('job_id') or None
        experiment_id = request.GET.get('experiment_id') or None
        source = request.GET.get('source') or None
        event_type = request.GET.get('event_type') or None
        status = request.GET.get('status') or None
        node_uuid = request.GET.get('node_uuid') or None
        rank_param = request.GET.get('rank')
        limit_param = request.GET.get('limit') or '100'
        cursor = request.GET.get('cursor') or None
        try:
            limit = int(limit_param)
        except (TypeError, ValueError):
            limit = 100
        try:
            rank = int(rank_param) if rank_param not in (None, '') else None
        except (TypeError, ValueError) as exc:
            raise ValidationError('rank 必须是非负整数') from exc
        return H.json_response(
            timeline_service.list_unified_timeline(
                actor,
                project_id=str(project_id),
                run_id=run_id,
                job_id=job_id,
                experiment_id=experiment_id,
                source=source,
                event_type=event_type,
                status=status,
                node_uuid=node_uuid,
                rank=rank,
                limit=limit,
                cursor_wall_time=cursor,
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_unified_timeline_summary(request: HttpRequest, project_id) -> JsonResponse:
    """返回时间线来源/状态分布摘要。"""
    try:
        actor = H.require_actor(request)
        run_id = request.GET.get('run_id') or None
        job_id = request.GET.get('job_id') or None
        node_uuid = request.GET.get('node_uuid') or None
        rank_param = request.GET.get('rank')
        try:
            rank = int(rank_param) if rank_param not in (None, '') else None
        except (TypeError, ValueError) as exc:
            raise ValidationError('rank 必须是非负整数') from exc
        return H.json_response(
            timeline_service.get_unified_timeline_summary(
                actor,
                project_id=str(project_id),
                run_id=run_id,
                job_id=job_id,
                node_uuid=node_uuid,
                rank=rank,
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)
