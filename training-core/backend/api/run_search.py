"""运行搜索 HTTP API。

支持基于 DSL 的搜索、保存/复用视图、对比集管理。
权限：``tracking.read`` / ``tracking.write``。
"""
from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse
from src.plugin_sdk.runtime import get_context

from ..exceptions import TrainingCoreError
from ..schemas.run_search import parse_run_search_query, parse_structured_search
from ..services import run_search_executor, run_views, run_compare
from . import _helpers as H


def search_runs(request: HttpRequest, project_id) -> JsonResponse:
    """搜索项目内 run；GET 使用字符串 DSL，POST 使用 Pydantic 结构化查询。"""
    try:
        actor = H.require_actor(request)
        if request.method == 'POST':
            body = H.parse_request_body(
                request,
                allowed={
                    'experiment_id', 'statuses', 'frameworks', 'sources', 'names',
                    'params', 'metrics', 'tags', 'dataset', 'model',
                    'sort_by', 'sort_desc', 'limit', 'offset',
                },
            )
            return H.json_response(
                run_search_executor.search_runs_structured(
                    actor,
                    project_id=str(project_id),
                    query=parse_structured_search(body),
                    data=get_context().data,
                )
            )
        query = parse_run_search_query({key: request.GET.getlist(key) for key in request.GET.keys()})
        return H.json_response(
            run_search_executor.search_runs(
                actor,
                project_id=str(project_id),
                query=query.query,
                experiment_id=query.experiment_id,
                sort_by=query.sort_by,
                sort_desc=query.sort_desc,
                limit=query.limit,
                offset=query.offset,
                text=query.text,
                data=get_context().data,
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def count_runs(request: HttpRequest, project_id) -> JsonResponse:
    """仅返回匹配的 run 数量。"""
    try:
        actor = H.require_actor(request)
        query = request.GET.get('query') or ''
        experiment_id = request.GET.get('experiment_id') or None
        return H.json_response({
            'total': run_search_executor.count_runs_by_query(
                actor,
                project_id=str(project_id),
                query=query,
                experiment_id=experiment_id,
                data=get_context().data,
            )
        })
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def compare_runs(request: HttpRequest, project_id) -> JsonResponse:
    """对比多个 run（POST，body 含 run_ids/metric_names/param_keys/max_points）。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(request, allowed=('run_ids', 'metric_names', 'param_keys', 'max_points'))
        if not isinstance(body.get('run_ids'), list):
            from ..exceptions import ValidationError
            raise ValidationError('run_ids 必须是数组')
        return H.json_response(
            run_compare.compare_runs(
                get_context().data,
                actor,
                project_id=str(project_id),
                run_ids=body['run_ids'],
                metric_names=body.get('metric_names'),
                param_keys=body.get('param_keys'),
                max_points=body.get('max_points'),
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def parallel_coordinates(request: HttpRequest, project_id) -> JsonResponse:
    """构建平行坐标图数据（POST，body 含 run_ids/metric_names/param_keys/metric_aggregation）。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed=('run_ids', 'metric_names', 'param_keys', 'metric_aggregation'),
        )
        if not isinstance(body.get('run_ids'), list):
            from ..exceptions import ValidationError
            raise ValidationError('run_ids 必须是数组')
        return H.json_response(
            run_compare.build_parallel_coordinates(
                get_context().data,
                actor,
                project_id=str(project_id),
                run_ids=body['run_ids'],
                metric_names=body.get('metric_names'),
                param_keys=body.get('param_keys'),
                metric_aggregation=body.get('metric_aggregation', 'last'),
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def scatter_plot(request: HttpRequest, project_id) -> JsonResponse:
    """构建散点图数据（POST，body 含 run_ids/x_axis/y_axis/color_by/metric_aggregation）。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            required=('run_ids', 'x_axis', 'y_axis'),
            allowed=('run_ids', 'x_axis', 'y_axis', 'color_by', 'metric_aggregation'),
        )
        if not isinstance(body.get('run_ids'), list):
            from ..exceptions import ValidationError
            raise ValidationError('run_ids 必须是数组')
        return H.json_response(
            run_compare.build_scatter_plot(
                get_context().data,
                actor,
                project_id=str(project_id),
                run_ids=body['run_ids'],
                x_axis=body['x_axis'],
                y_axis=body['y_axis'],
                color_by=body.get('color_by'),
                metric_aggregation=body.get('metric_aggregation', 'last'),
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_saved_views(request: HttpRequest, project_id) -> JsonResponse:
    """列出保存视图。"""
    try:
        actor = H.require_actor(request)
        shared_only = (request.GET.get('shared_only') or '').lower() in ('1', 'true', 'yes')
        return H.json_response(
            run_views.list_saved_views(
                get_context().data, actor,
                project_id=str(project_id), include_shared_only=shared_only,
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_saved_view(request: HttpRequest, project_id) -> JsonResponse:
    """创建保存视图。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(request, allowed=('name', 'query_json', 'columns_json', 'chart_config_json', 'experiment_id', 'is_shared'))
        idempotency_key = str(request.headers.get('Idempotency-Key') or '').strip()
        if not idempotency_key:
            from ..exceptions import ValidationError
            raise ValidationError('缺少 Idempotency-Key')
        return H.json_response(
            run_views.create_saved_view(
                get_context().data,
                actor,
                project_id=str(project_id),
                idempotency_key=idempotency_key,
                name=body.get('name', ''),
                query_json=body.get('query_json', ''),
                columns_json=body.get('columns_json', ''),
                chart_config_json=body.get('chart_config_json', ''),
                experiment_id=body.get('experiment_id'),
                is_shared=bool(body.get('is_shared', False)),
            ),
            status=201,
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_saved_view(request: HttpRequest, project_id, view_id) -> JsonResponse:
    """获取单个保存视图。"""
    try:
        actor = H.require_actor(request)
        return H.json_response(run_views.get_saved_view(
            get_context().data, actor, str(project_id), str(view_id),
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def update_saved_view(request: HttpRequest, project_id, view_id) -> JsonResponse:
    """更新保存视图。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(request, allowed=('name', 'query_json', 'columns_json', 'chart_config_json', 'is_shared'))
        return H.json_response(
            run_views.update_saved_view(
                get_context().data,
                actor,
                project_id=str(project_id),
                view_id=str(view_id),
                name=body.get('name'),
                query_json=body.get('query_json'),
                columns_json=body.get('columns_json'),
                chart_config_json=body.get('chart_config_json'),
                is_shared=body.get('is_shared'),
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_saved_view(request: HttpRequest, project_id, view_id) -> JsonResponse:
    """删除保存视图。"""
    try:
        actor = H.require_actor(request)
        run_views.delete_saved_view(
            get_context().data, actor, str(project_id), str(view_id),
        )
        return H.json_response({'deleted': True})
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_comparison_sets(request: HttpRequest, project_id) -> JsonResponse:
    """列出对比集。"""
    try:
        actor = H.require_actor(request)
        return H.json_response(run_views.list_comparison_sets(
            get_context().data, actor, project_id=str(project_id),
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_comparison_set(request: HttpRequest, project_id) -> JsonResponse:
    """创建对比集。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(request, allowed=('name', 'run_ids', 'metric_names', 'param_keys'))
        if not isinstance(body.get('run_ids'), list):
            from ..exceptions import ValidationError
            raise ValidationError('run_ids 必须是数组')
        idempotency_key = str(request.headers.get('Idempotency-Key') or '').strip()
        if not idempotency_key:
            from ..exceptions import ValidationError
            raise ValidationError('缺少 Idempotency-Key')
        return H.json_response(
            run_views.create_comparison_set(
                get_context().data,
                actor,
                project_id=str(project_id),
                idempotency_key=idempotency_key,
                name=body.get('name', ''),
                run_ids=body['run_ids'],
                metric_names=body.get('metric_names'),
                param_keys=body.get('param_keys'),
            ),
            status=201,
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_comparison_set(request: HttpRequest, project_id, set_id) -> JsonResponse:
    """获取对比集。"""
    try:
        actor = H.require_actor(request)
        return H.json_response(run_views.get_comparison_set(
            get_context().data, actor, str(project_id), str(set_id),
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def update_comparison_set(request: HttpRequest, project_id, set_id) -> JsonResponse:
    """更新对比集。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(request, allowed=('name', 'run_ids', 'metric_names', 'param_keys'))
        return H.json_response(
            run_views.update_comparison_set(
                get_context().data,
                actor,
                project_id=str(project_id),
                set_id=str(set_id),
                name=body.get('name'),
                run_ids=body.get('run_ids') if isinstance(body.get('run_ids'), list) else None,
                metric_names=body.get('metric_names'),
                param_keys=body.get('param_keys'),
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_comparison_set(request: HttpRequest, project_id, set_id) -> JsonResponse:
    """删除对比集。"""
    try:
        actor = H.require_actor(request)
        run_views.delete_comparison_set(
            get_context().data, actor, str(project_id), str(set_id),
        )
        return H.json_response({'deleted': True})
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = [
    'search_runs',
    'count_runs',
    'compare_runs',
    'parallel_coordinates',
    'scatter_plot',
    'list_saved_views',
    'create_saved_view',
    'get_saved_view',
    'update_saved_view',
    'delete_saved_view',
    'list_comparison_sets',
    'create_comparison_set',
    'get_comparison_set',
    'update_comparison_set',
    'delete_comparison_set',
]
