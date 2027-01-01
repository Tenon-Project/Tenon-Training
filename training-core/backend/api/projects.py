"""训练项目 HTTP 视图。"""
from __future__ import annotations

from decimal import Decimal

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import ApprovalPending, Forbidden, TrainingCoreError, ValidationError
from ..serializers import (
    enforce_field_shape,
    parse_decimal,
    parse_int,
    parse_optional_decimal,
    parse_optional_str,
    parse_str,
)
from ..services import project as project_service
from ..services.identity import user_summary_map
from . import _helpers as H


def _project_dto_to_response(dto, *, actor=None, identities: dict[int, dict[str, object]] | None = None):
    """将项目 DTO 转为响应字典，可为当前 actor 附加访问摘要。"""
    if identities is None:
        identities = user_summary_map((dto.created_by_id, dto.budget_source_user_id))
    created_by = identities[dto.created_by_id]
    budget_source = identities[dto.budget_source_user_id]
    default_resource_pools = [{'slug': pool.slug, 'name': pool.name} for pool in dto.resource_pool_bindings]
    default_resource_pool = None
    if dto.default_resource_pool_slug:
        default_resource_pool = {
            'slug': dto.default_resource_pool_slug,
            'name': dto.default_resource_pool_name or dto.default_resource_pool_slug,
        }
    response = {
        'id': dto.id,
        'name': dto.name,
        'slug': dto.slug,
        'description': dto.description,
        'owner_user_id': dto.owner_user_id,
        'group_id': dto.group_id,
        'budget_source_user_id': dto.budget_source_user_id,
        'budget_source': budget_source,
        'budget_source_username': str(budget_source.get('display_name') or ''),
        'pool_total_gpu_hours': str(dto.pool_total_gpu_hours),
        'pool_used_gpu_hours': str(dto.pool_used_gpu_hours),
        'pool_reserved_gpu_hours': str(dto.pool_reserved_gpu_hours),
        'pool_remaining_gpu_hours': str(dto.pool_remaining_gpu_hours),
        'agent_auto_approve_threshold_gpu_hours': (
            str(dto.agent_auto_approve_threshold_gpu_hours)
            if dto.agent_auto_approve_threshold_gpu_hours is not None
            else None
        ),
        'archived': dto.archived,
        'over_committed': dto.over_committed,
        'default_image': dto.default_image,
        'default_resource_pool_slug': dto.default_resource_pool_slug,
        'default_resource_pool_name': dto.default_resource_pool_name,
        'default_resource_pool': default_resource_pool,
        'default_resource_pools': default_resource_pools,
        'resource_pool_slugs': list(dto.resource_pool_slugs),
        'resource_pools': [{'slug': pool.slug, 'name': pool.name, 'cpu_architecture': pool.cpu_architecture,
                            'has_gpu_members': pool.has_gpu_members} for pool in dto.resource_pool_bindings],
        'created_by_id': dto.created_by_id,
        'created_by': created_by,
        'created_at': dto.created_at.isoformat() if dto.created_at else None,
        'updated_at': dto.updated_at.isoformat() if dto.updated_at else None,
    }
    if actor is not None:
        response.update(project_service.project_access_summary(actor, dto.id))
    return response


def list_projects(request: HttpRequest) -> JsonResponse:
    """分页列出当前 actor 可见的训练项目。"""
    try:
        actor = H.require_actor(request)
        page, page_size = H.parse_pagination(request)
        rows, total = project_service.list_projects_page(
            actor, page=page, page_size=page_size,
        )
        summaries = project_service.project_list_summaries(
            actor, rows, include_activity_status=H.has_permission(request, 'plugin.training-core.job.read'),
        )
        identities = user_summary_map(user_id for row in rows for user_id in (row.created_by_id, row.budget_source_user_id))
        items = []
        for row in rows:
            data = _project_dto_to_response(row, identities=identities)
            data.update(summaries.get(str(row.id), {}))
            items.append(data)
        return H.paginated_response(
            items, total=total, page=page, page_size=page_size,
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def create_project(request: HttpRequest) -> JsonResponse:
    """创建训练项目。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'name', 'slug', 'description', 'pool_total_gpu_hours', 'agent_auto_approve_threshold_gpu_hours', 'default_image', 'group_id'},
            required={'name'},
        )
        name = parse_str(body['name'], 'name', max_length=200)
        pool_total = parse_decimal(body.get('pool_total_gpu_hours', '0'), 'pool_total_gpu_hours', minimum=Decimal('0'))
        threshold = parse_optional_decimal(body, 'agent_auto_approve_threshold_gpu_hours', minimum=Decimal('0'))
        slug = parse_optional_str(body, 'slug', max_length=200) or ''
        description = parse_optional_str(body, 'description', max_length=4096) or ''
        default_image = parse_optional_str(body, 'default_image', max_length=500) or ''
        group_id = None
        if 'group_id' in body and body['group_id'] is not None:
            group_id = parse_int(body['group_id'], 'group_id', minimum=1)
        dto = project_service.create_project(
            actor,
            name=name,
            slug=slug,
            description=description,
            pool_total_gpu_hours=pool_total,
            agent_auto_approve_threshold_gpu_hours=threshold,
            default_image=default_image,
            group_id=group_id,
            idempotency_key=str(request.headers.get('Idempotency-Key') or '').strip(),
        )
        from ..services.view_realtime_stream import publish_project_update
        publish_project_update(str(dto.id), kind='overview', list_kind='project', extra_user_ids=(int(actor.user_id),))
        return H.json_response(_project_dto_to_response(dto), status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_project(request: HttpRequest, project_id) -> JsonResponse:
    """获取项目详情（含访问摘要与可选任务状态计数）。"""
    try:
        actor = H.require_actor(request)
        enforce_field_shape(dict(request.GET), allowed=set())
        dto = project_service.get_project_for_user(actor, str(project_id))
        response = _project_dto_to_response(dto, actor=actor)
        response['job_status_counts'] = None
        response['project_status'] = None
        if request.context.principal.has_permission('plugin.training-core.job.read'):
            summary = project_service.project_list_summaries(actor, (dto,))[str(dto.id)]
            response['job_status_counts'] = summary['job_status_counts']
            response['project_status'] = summary['project_status']
        return H.json_response(response)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def update_project(request: HttpRequest, project_id) -> JsonResponse:
    """更新项目基本信息（名称、描述、默认镜像与自动审批阈值）。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'name', 'description', 'default_image', 'agent_auto_approve_threshold_gpu_hours',
                     'expected_agent_threshold'},
        )
        name = parse_optional_str(body, 'name', max_length=200)
        description = parse_optional_str(body, 'description', max_length=4096)
        default_image = parse_optional_str(body, 'default_image', max_length=500)
        threshold_fields = {}
        if 'agent_auto_approve_threshold_gpu_hours' in body or 'expected_agent_threshold' in body:
            if not {'agent_auto_approve_threshold_gpu_hours', 'expected_agent_threshold'} <= body.keys():
                raise ValidationError('修改自动审批阈值时需要同时提供原值和新值')
            threshold_fields = {
                key: parse_optional_decimal(body, key, minimum=Decimal('0'))
                for key in ('agent_auto_approve_threshold_gpu_hours', 'expected_agent_threshold')
            }
        dto = project_service.update_project_meta(
            actor,
            str(project_id),
            name=name,
            description=description,
            default_image=default_image,
            **threshold_fields,
        )
        from ..services.view_realtime_stream import publish_project_update
        publish_project_update(str(project_id), kind='settings', list_kind='project')
        return H.json_response(_project_dto_to_response(dto, actor=actor))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def update_pool(request: HttpRequest, project_id) -> JsonResponse:
    """更新项目 GPU 时池总额。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'pool_total_gpu_hours'},
            required={'pool_total_gpu_hours'},
        )
        new_total = parse_decimal(body['pool_total_gpu_hours'], 'pool_total_gpu_hours', minimum=Decimal('0'))
        dto = project_service.update_project_pool(actor, str(project_id), new_pool_total_gpu_hours=new_total)
        from ..services.view_realtime_stream import publish_project_update
        publish_project_update(str(project_id), kind='settings', list_kind='project')
        return H.json_response(_project_dto_to_response(dto))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_resource_pool_options(request: HttpRequest, project_id) -> JsonResponse:
    """列出项目可选的资源池选项。"""
    try:
        actor = H.require_actor(request)
        options = project_service.project_resource_pool_options(actor, str(project_id))
        return H.json_response({'list': options})
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def update_resource_pool(request: HttpRequest, project_id) -> JsonResponse:
    """更新项目默认资源池。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'slug'},
        )
        if 'slug' not in body:
            raise ValidationError('缺少资源池标识')
        slug = parse_optional_str(body, 'slug', max_length=64)
        if slug == '':
            raise ValidationError('资源池标识不能为空')
        dto = project_service.update_project_resource_pool(
            actor,
            str(project_id),
            resource_pool_slug=slug,
        )
        from ..services.view_realtime_stream import publish_project_update
        publish_project_update(str(project_id), kind='settings', list_kind='project')
        return H.json_response(_project_dto_to_response(dto, actor=actor))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def patch_project_pools(request: HttpRequest, project_id) -> JsonResponse:
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(request, allowed={'resource_pool_slugs', 'default_resource_pool_slug', 'expected_resource_pool_slugs'})
        if ('resource_pool_slugs' in body) == ('default_resource_pool_slug' in body):
            raise ValidationError('请选择一种资源池配置方式')
        current = project_service.get_project_for_user(actor, str(project_id))
        if 'resource_pool_slugs' in body:
            target = body['resource_pool_slugs']
        else:
            if len(current.resource_pool_slugs) > 1:
                raise ValidationError('请使用多选资源池配置')
            slug = body['default_resource_pool_slug']
            target = [] if slug in ('', None) else [slug]
        expected = body.get('expected_resource_pool_slugs', list(current.resource_pool_slugs))
        if type(target) is not list or type(expected) is not list:
            raise ValidationError('资源池必须使用数组')
        dto = project_service.update_project_resource_settings(
            actor, str(project_id), resource_pool_slugs=target, expected_resource_pool_slugs=expected)
        from ..services.view_realtime_stream import publish_project_update
        publish_project_update(str(project_id), kind='settings', list_kind='project')
        return H.json_response(_project_dto_to_response(dto, actor=actor))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def update_resource_settings(request: HttpRequest, project_id) -> JsonResponse:
    """原子化保存资源/调度表单，字段权限保持不变。"""
    try:
        actor = H.require_actor(request)
        pairs = (
            ('resource_pool_slug', 'expected_resource_pool_slug'),
            ('agent_auto_approve_threshold_gpu_hours', 'expected_agent_threshold'),
            ('pool_total_gpu_hours', 'expected_pool_total_gpu_hours'),
            ('resource_pool_slugs', 'expected_resource_pool_slugs'),
        )
        body = H.parse_request_body(request, allowed={name for pair in pairs for name in pair})
        if not body or any((new in body) != (old in body) for new, old in pairs):
            raise ValidationError('每项配置都需要同时提供原值和新值')
        fields = {}
        if pairs[0][0] in body:
            for key in pairs[0]:
                value = parse_optional_str(body, key, max_length=64)
                if value == '':
                    raise ValidationError('资源池标识不能为空')
                fields[key] = value
        if pairs[3][0] in body:
            if pairs[0][0] in body:
                raise ValidationError('不能同时提交单选和多选资源池配置')
            from ..resource_pool_bindings import normalize_pool_slugs
            try:
                for key in pairs[3]:
                    if type(body[key]) is not list:
                        raise ValueError('资源池必须使用数组')
                    fields[key] = normalize_pool_slugs(body[key])
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
        if pairs[1][0] in body:
            if not H.has_permission(request, 'plugin.training-core.project.write'):
                raise Forbidden('没有修改自动审批阈值的权限')
            for key in pairs[1]:
                fields[key] = parse_optional_decimal(body, key, minimum=Decimal('0'))
        if pairs[2][0] in body:
            fields['new_pool_total_gpu_hours'] = parse_decimal(body[pairs[2][0]], pairs[2][0], minimum=Decimal('0'))
            fields[pairs[2][1]] = parse_decimal(body[pairs[2][1]], pairs[2][1], minimum=Decimal('0'))
        dto = project_service.update_project_resource_settings(actor, str(project_id), **fields)
        from ..services.view_realtime_stream import publish_project_update
        publish_project_update(str(project_id), kind='settings', list_kind='project')
        return H.json_response(_project_dto_to_response(dto, actor=actor))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def preview_pool_update(request: HttpRequest, project_id) -> JsonResponse:
    """预览池总额更新的影响（不实际提交）。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'pool_total_gpu_hours'},
            required={'pool_total_gpu_hours'},
        )
        new_total = parse_decimal(body['pool_total_gpu_hours'], 'pool_total_gpu_hours', minimum=Decimal('0'))
        result = project_service.preview_project_pool_update(
            actor,
            str(project_id),
            new_pool_total_gpu_hours=new_total,
        )
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def transfer_budget_source(request: HttpRequest, project_id) -> JsonResponse:
    """将项目预算源用户转移到另一个项目成员。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'new_user_id', 'approval_token'},
            required={'new_user_id'},
        )
        new_user_id = parse_int(body['new_user_id'], 'new_user_id', minimum=1)
        approval_token = parse_optional_str(body, 'approval_token', max_length=200) or ''
        dto = project_service.transfer_budget_source(
            actor, str(project_id), new_user_id=new_user_id, approval_token=approval_token,
        )
        from ..services.view_realtime_stream import publish_project_update
        publish_project_update(str(project_id), kind='settings', list_kind='project')
        return H.json_response(_project_dto_to_response(dto))
    except ApprovalPending as exc:
        return H.json_response({'state': 'pending_approval', 'approval_id': exc.approval_id}, status=202)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_members(request: HttpRequest, project_id) -> JsonResponse:
    """列出项目成员。"""
    try:
        actor = H.require_actor(request)
        items = project_service.list_members(actor, str(project_id))
        return H.paginated_response(items)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def list_member_candidates(request: HttpRequest, project_id) -> JsonResponse:
    """搜索可添加为项目成员的用户候选。"""
    try:
        actor = H.require_actor(request)
        unknown = set(request.GET.keys()) - {'search', 'limit'}
        if unknown:
            from ..exceptions import UnknownFieldError

            raise UnknownFieldError(unknown)
        search = parse_str(
            request.GET.get('search', ''),
            'search',
            max_length=100,
            allow_blank=True,
        )
        limit = parse_int(request.GET.get('limit', 20), 'limit', minimum=1, maximum=50)
        items = project_service.list_member_candidates(
            actor,
            str(project_id),
            search=search,
            limit=limit,
        )
        return H.json_response({'list': items})
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def update_member_role(request: HttpRequest, project_id, member_user_id) -> JsonResponse:
    """更新项目成员角色。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(request, allowed={'role'}, required={'role'})
        role = parse_str(body['role'], 'role', max_length=20)
        result = project_service.update_member_role(
            actor, str(project_id), user_id=int(member_user_id), new_role=role,
        )
        from ..services.view_realtime_stream import publish_project_update
        publish_project_update(str(project_id), kind='members', list_kind='members', extra_user_ids=(int(member_user_id),))
        return H.json_response(result)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def add_member(request: HttpRequest, project_id) -> JsonResponse:
    """添加项目成员。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'user_id', 'role'},
            required={'user_id'},
        )
        user_id = parse_int(body['user_id'], 'user_id', minimum=1)
        role = parse_optional_str(body, 'role', max_length=20) or 'developer'
        result = project_service.add_member(actor, str(project_id), user_id=user_id, role=role)
        from ..services.view_realtime_stream import publish_project_update
        publish_project_update(str(project_id), kind='members', list_kind='members', extra_user_ids=(user_id,))
        return H.json_response(result, status=201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def remove_member(request: HttpRequest, project_id, member_user_id) -> JsonResponse:
    """移除项目成员。"""
    try:
        actor = H.require_actor(request)
        deleted = project_service.remove_member(actor, str(project_id), user_id=int(member_user_id))
        from ..services.view_realtime_stream import publish_project_update
        publish_project_update(str(project_id), kind='members', list_kind='members', extra_user_ids=(int(member_user_id),))
        return H.json_response({'removed': deleted})
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_project(request: HttpRequest, project_id) -> JsonResponse:
    """删除项目（需审批与预检令牌，可能转入异步删除流程）。"""
    try:
        actor = H.require_actor(request)
        body = {}
        if H.has_request_body(request):
            try:
                body = H.parse_request_body(request, allowed={'approval_token', 'preview_token'})
            except TrainingCoreError as exc:
                return H.from_exception(exc)
        token = str(body.get('approval_token') or '') if isinstance(body, dict) else ''
        preview_token = body.get('preview_token') if isinstance(body, dict) else None
        if 'preview_token' in body and not isinstance(preview_token, str):
            raise ValidationError('删除预检标识无效')
        result = project_service.delete_project(actor, str(project_id), approval_token=token, preview_token=preview_token)
        from ..services.view_realtime_stream import publish_project_update
        publish_project_update(str(project_id), kind='deletion', list_kind='deletion', extra_user_ids=(int(actor.user_id),))
        status_code = 200 if result.get('deleted') else 202
        return H.json_response(result, status=status_code)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def project_delete_preview(request: HttpRequest, project_id) -> JsonResponse:
    """预览项目删除的影响范围。"""
    try:
        actor = H.require_actor(request)
        enforce_field_shape(dict(request.GET), allowed=set())
        return H.json_response(project_service.project_delete_preview(actor, str(project_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def project_delete_status(request: HttpRequest, project_id) -> JsonResponse:
    """查询项目删除审批的状态。"""
    try:
        actor = H.require_actor(request)
        from ..services.project_deletion_saga import status
        approval_id = request.GET.get("approval_id", "")
        try:
            return H.json_response(status(actor, str(project_id), approval_id))
        except ValueError:
            raise ValidationError("审批标识无效") from None
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_project_telemetry_stream_ticket(request: HttpRequest, project_id) -> JsonResponse:
    """为项目详情页签发 SSE 实时流订阅票据。"""
    try:
        actor = H.require_actor(request)
        if set(request.GET.keys()):
            from ..exceptions import UnknownFieldError
            raise UnknownFieldError(set(request.GET.keys()))
        if H.has_request_body(request):
            H.parse_request_body(request, allowed=set())
        from ..services.view_realtime_stream import issue_project_telemetry_stream_ticket
        return H.json_response(issue_project_telemetry_stream_ticket(actor, str(project_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_projects_list_telemetry_stream_ticket(request: HttpRequest) -> JsonResponse:
    """为训练项目列表页签发用户作用域 SSE 实时流订阅票据。"""
    try:
        actor = H.require_actor(request)
        if set(request.GET.keys()):
            from ..exceptions import UnknownFieldError
            raise UnknownFieldError(set(request.GET.keys()))
        if H.has_request_body(request):
            H.parse_request_body(request, allowed=set())
        from ..services.view_realtime_stream import issue_projects_list_telemetry_stream_ticket
        return H.json_response(issue_projects_list_telemetry_stream_ticket(actor))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


__all__ = (
    'list_projects',
    'create_project',
    'get_project',
    'update_project',
    'update_pool',
    'preview_pool_update',
    'list_resource_pool_options',
    'update_resource_pool',
    'list_members',
    'list_member_candidates',
    'add_member',
    'remove_member',
    'update_member_role',
    'delete_project',
    'get_project_telemetry_stream_ticket',
    'get_projects_list_telemetry_stream_ticket',
)
