"""资源池快照 HTTP 视图：用户池与项目池预算状态查询。"""
from __future__ import annotations

from decimal import Decimal

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import NotFound, TrainingCoreError, ValidationError
from ..serializers import parse_int, parse_gpu_request, parse_json_object
from ..services import job_query as job_query_service
from ..services import project as project_service
from ..services import user_quota as user_quota_service
from ..services._common import compute_reserved_gpu_hours, effective_gpu_count
from . import _helpers as H


def get_user_pool(request: HttpRequest) -> JsonResponse:
    """返回当前登录用户的月度 GPU 资源池状态。

    缺失用户池必须沿用服务层的 fail-closed 语义：未显式配置时视为 0 额度，
    只有管理员显式设置 ``null`` 才代表无限额。
    """
    try:
        actor = H.require_actor(request)
        if request.GET:
            raise ValidationError(f'不支持的查询字段: {sorted(request.GET)}')
        data = project_service.get_user_pool_status(actor, int(actor.user_id))
        return H.json_response({**data, 'is_system_admin': bool(actor.is_superuser)})
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_project_pool(request: HttpRequest, project_id) -> JsonResponse:
    """返回指定项目的 GPU 预算快照与用户池配额状态。"""
    try:
        actor = H.require_actor(request)
        snap = job_query_service.budget_snapshot(actor, str(project_id))
        return H.json_response({
            'project_id': snap.project_id,
            'pool_total_gpu_hours': str(snap.pool_total_gpu_hours),
            'pool_used_gpu_hours': str(snap.pool_used_gpu_hours),
            'pool_reserved_gpu_hours': str(snap.pool_reserved_gpu_hours),
            'pool_remaining_gpu_hours': str(snap.pool_remaining_gpu_hours),
            'over_committed': snap.over_committed,
            'agent_auto_approve_threshold_gpu_hours': (
                str(snap.agent_auto_approve_threshold_gpu_hours)
                if snap.agent_auto_approve_threshold_gpu_hours is not None
                else None
            ),
            'user_pool': (
                {
                    'user_id': snap.user_pool.user_id,
                    'total_gpu_hours_per_month': (
                        str(snap.user_pool.total_gpu_hours_per_month)
                        if snap.user_pool.total_gpu_hours_per_month is not None else None
                    ),
                    'used_this_cycle': str(snap.user_pool.used_this_cycle),
                    'reserved_this_cycle': str(snap.user_pool.reserved_this_cycle),
                    'unlimited': snap.user_pool.unlimited,
                }
                if snap.user_pool is not None else None
            ),
        })
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = (
    'get_user_pool', 'get_project_pool', 'update_user_pool', 'budget_precheck',
    'list_user_pools', 'get_user_pool_status', 'reset_user_pool', 'list_user_pool_reset_records',
    'get_quota_catalog', 'get_quota_overview',
)


def get_quota_catalog(request: HttpRequest) -> JsonResponse:
    """返回管理员额度页的用户/项目选择目录，不返回内部资源字段。"""
    try:
        actor = H.require_actor(request)
        unknown = set(request.GET or {})
        if unknown:
            raise ValidationError(f'不支持的查询字段: {sorted(unknown)}')
        return H.json_response(user_quota_service.quota_catalog(actor))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_quota_overview(request: HttpRequest) -> JsonResponse:
    """返回一个用户/项目范围内的额度策略、实时使用量和资源明细。"""
    try:
        actor = H.require_actor(request)
        unknown = set(request.GET or {}) - {'userId', 'projectId'}
        if unknown:
            raise ValidationError(f'不支持的查询字段: {sorted(unknown)}')
        raw_user_id = request.GET.get('userId')
        raw_project_id = request.GET.get('projectId')
        if raw_user_id in (None, '') or raw_project_id in (None, ''):
            raise ValidationError('userId 和 projectId 必填')
        user_id = parse_int(raw_user_id, 'userId', minimum=1)
        project_id = str(raw_project_id)
        return H.json_response(
            user_quota_service.quota_overview(
                actor, user_id=user_id, project_id=project_id,
            )
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_user_pools(request: HttpRequest) -> JsonResponse:
    """管理员列出所有用户资源池（含用户名与额度状态）。

    查询参数: page, pageSize, search（按用户名/ID 模糊匹配）
    """
    try:
        actor = H.require_actor(request)
        page = parse_int(request.GET.get('page', 1) or 1, 'page', minimum=1)
        page_size = parse_int(
            request.GET.get('pageSize') or 50,
            'pageSize',
            minimum=1,
            maximum=200,
        )
        search = str(request.GET.get('search', '') or '').strip()
        result = project_service.list_user_pools(actor, page=page, page_size=page_size, search=search)
        return H.paginated_response(result.get('items', []), total=result.get('total'), page=page, page_size=page_size)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_user_pool_status(request: HttpRequest, user_id) -> JsonResponse:
    """读取单个用户池详情（含 over_quota/near_exhausted 状态）。

    超级管理员可查任意用户；普通用户仅可查本人。
    """
    try:
        actor = H.require_actor(request)
        result = project_service.get_user_pool_status(actor, parse_int(user_id, 'user_id', minimum=1))
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def reset_user_pool(request: HttpRequest, user_id) -> JsonResponse:
    """管理员手动重置用户池当期使用量（写审计与重置历史记录）。"""
    try:
        actor = H.require_actor(request)
        result = project_service.reset_user_pool_cycle(actor, target_user_id=parse_int(user_id, 'user_id', minimum=1))
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_user_pool_reset_records(request: HttpRequest) -> JsonResponse:
    """查询用户池月度重置历史记录。

    查询参数: user_id（可选，普通用户强制为本人）, page, pageSize
    """
    try:
        actor = H.require_actor(request)
        raw_user_id = request.GET.get('user_id')
        target_user_id = parse_int(raw_user_id, 'user_id', minimum=1) if raw_user_id else None
        page = parse_int(request.GET.get('page', 1) or 1, 'page', minimum=1)
        page_size = parse_int(
            request.GET.get('pageSize') or 50,
            'pageSize',
            minimum=1,
            maximum=200,
        )
        result = project_service.list_user_pool_reset_records(
            actor, target_user_id=target_user_id, page=page, page_size=page_size,
        )
        return H.paginated_response(result.get('items', []), total=result.get('total'), page=page, page_size=page_size)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def budget_precheck(request: HttpRequest, project_id) -> JsonResponse:
    """预算预检端点 — 提交前检查项目/用户池剩余额度是否充足。

    POST body:
      - gpu_request: dict (同 submit_job 的 gpu_request 格式)
      - max_runtime_seconds: int

    返回:
      - sufficient: bool — 预算是否充足
      - estimated_gpu_hours: str — 预估 GPU 小时数
      - project_remaining_gpu_hours: str — 项目剩余额度
      - user_pool_remaining_gpu_hours: str|null — 用户池剩余额度（null=无限）
      - over_committed: bool — 项目是否已超分
    """
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'gpu_request', 'node_constraint', 'max_runtime_seconds'},
            required={'gpu_request', 'max_runtime_seconds'},
        )
        gpu_request = parse_gpu_request(body['gpu_request'])
        node_constraint = parse_json_object(body.get('node_constraint'), 'node_constraint')
        # max_runtime_seconds 为 0 表示不限时长，预算预估需要退回到默认时长
        max_runtime_seconds = parse_int(body['max_runtime_seconds'], 'max_runtime_seconds', minimum=0)

        # 计算预估 GPU 小时数（无限制任务用可配置默认时长估算，与提交预留口径一致）
        gpu_count = effective_gpu_count(gpu_request, node_constraint)
        estimated = compute_reserved_gpu_hours(gpu_count, max_runtime_seconds)
        runtime_unlimited = (max_runtime_seconds == 0)

        snap = job_query_service.budget_snapshot(actor, str(project_id))

        cpu_only = gpu_request.get('kind') == 'cpu'
        project_remaining = snap.pool_remaining_gpu_hours
        project_sufficient = cpu_only or project_remaining is None or project_remaining >= estimated

        user_sufficient = snap.user_pool is not None
        user_remaining = None
        if snap.user_pool is not None and not snap.user_pool.unlimited:
            user_remaining = snap.user_pool.remaining_this_cycle
            user_sufficient = cpu_only or user_remaining is None or user_remaining >= estimated

        sufficient = project_sufficient and user_sufficient and (cpu_only or not snap.over_committed)

        return H.json_response({
            'sufficient': sufficient,
            'estimated_gpu_hours': str(estimated),
            'runtime_unlimited': runtime_unlimited,
            'project_remaining_gpu_hours': str(project_remaining) if project_remaining is not None else None,
            'user_pool_remaining_gpu_hours': str(user_remaining) if user_remaining is not None else None,
            'over_committed': snap.over_committed,
            'project_sufficient': project_sufficient,
            'user_pool_sufficient': user_sufficient,
        })
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def update_user_pool(request: HttpRequest, user_id) -> JsonResponse:
    """更新用户资源池额度和资源限制。"""
    try:
        actor = H.require_actor(request)
        # required={'total_gpu_hours_per_month'} 会拒绝 None；这里要允许显式 null（无限额），
        # 所以只用 allowed 限制 key 集合，再手动验证 key 存在性
        body = H.parse_request_body(
            request,
            allowed={
                'total_gpu_hours_per_month',
                'cpu_cores_limit',
                'cpu_model',
                'memory_gb_limit',
                'storage_gb_limit',
                'runner_kind_limit',
                'gpu_cards_limit',
                'runtime_instances_limit',
                'training_concurrency_limit',
                'workspace_concurrency_limit',
                'gpu_quotas',
                'runtime_instance_quotas',
                'storage_quotas',
            },
        )
        if not body:
            raise ValidationError('至少提供一个资源限制字段')
        update_kwargs: dict[str, object] = {}
        if 'total_gpu_hours_per_month' in body:
            raw_total = body.get('total_gpu_hours_per_month')
            new_total = None
            if raw_total is not None:
                try:
                    new_total = Decimal(str(raw_total))
                except Exception as exc:
                    raise ValidationError('total_gpu_hours_per_month 必须是数字或 null') from exc
            update_kwargs['new_total_gpu_hours_per_month'] = new_total
        if 'cpu_cores_limit' in body:
            raw_cpu = body.get('cpu_cores_limit')
            update_kwargs['cpu_cores_limit'] = (
                None if raw_cpu in (None, '') else parse_int(raw_cpu, 'cpu_cores_limit', minimum=0)
            )
        for decimal_field in ('memory_gb_limit', 'storage_gb_limit'):
            if decimal_field not in body:
                continue
            raw_value = body.get(decimal_field)
            if raw_value in (None, ''):
                update_kwargs[decimal_field] = None
                continue
            try:
                update_kwargs[decimal_field] = Decimal(str(raw_value))
            except Exception as exc:
                raise ValidationError(f'{decimal_field} 必须是数字或 null') from exc
        if 'cpu_model' in body:
            raw_cpu_model = body.get('cpu_model')
            if raw_cpu_model is not None and not isinstance(raw_cpu_model, str):
                raise ValidationError('cpu_model 必须是字符串或 null')
            update_kwargs['cpu_model'] = str(raw_cpu_model or '').strip()
        if 'runner_kind_limit' in body:
            raw_runner_kind = body.get('runner_kind_limit')
            if raw_runner_kind is not None and not isinstance(raw_runner_kind, str):
                raise ValidationError('runner_kind_limit 必须是字符串或 null')
            update_kwargs['runner_kind_limit'] = str(raw_runner_kind or '').strip()
        for limit_field in (
            'gpu_cards_limit', 'runtime_instances_limit',
            'training_concurrency_limit', 'workspace_concurrency_limit',
        ):
            if limit_field in body:
                raw_limit = body.get(limit_field)
                update_kwargs[limit_field] = (
                    None if raw_limit is None else parse_int(raw_limit, limit_field, minimum=0)
                )
        for policy_field in ('gpu_quotas', 'runtime_instance_quotas', 'storage_quotas'):
            if policy_field in body:
                update_kwargs[policy_field] = body.get(policy_field)
        target_user_id = parse_int(user_id, 'user_id', minimum=1)
        project_service.update_user_pool(
            actor,
            target_user_id=target_user_id,
            **update_kwargs,
        )
        # 返回与 GET 详情同形状的富化结果（remaining/over_quota/近耗尽/用量比），
        # 前端保存后按详情契约解析，薄响应会导致对话框误报失败。
        return H.json_response(project_service.get_user_pool_status(actor, target_user_id))
    except TrainingCoreError as exc:
        return H.from_exception(exc)
