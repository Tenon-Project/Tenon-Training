"""training-cvat CVAT 连接管理 API 视图。

提供项目级 CVAT 连接的列出、创建、连通性测试、Token 轮换与删除端点，
所有变更操作均记录审计事件。
"""

from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..dtos import CvatConnectionCreate
from ..exceptions import CvatConflict, TrainingCvatError
from ..services.audit_events import emit_connection_audit
from ..services import connections as connection_service
from . import _helpers as H


def list_connections(request: HttpRequest, project_id: object) -> JsonResponse:
    """返回有权项目的完整有界连接集合。"""
    try:
        actor = H.require_actor(request)
        H.require_empty_query(request)
        service = H.plugin_service()
        rows = connection_service.list_connections(
            actor,
            project_id=str(project_id),
            plugin_service=service,
        )
        return H.success({'items': rows})
    except TrainingCvatError as exc:
        return H.failure(exc)


def create_connection(request: HttpRequest, project_id: object) -> JsonResponse:
    """创建项目连接并记录审计。

    请求体仅接受 name/base_url/token/organization_slug/enabled 字段，
    前三个为必填；创建成功后发布 training.cvat.connection.created 审计事件。

    Args:
        request: HTTP 请求。
        project_id: 训练项目 ID。

    Returns:
        status=201 的统一 JSON 响应；领域异常时返回对应失败响应。
    """
    try:
        actor = H.require_actor(request)
        H.require_empty_query(request)
        body = H.parse_body(
            request,
            allowed={'name', 'base_url', 'token', 'organization_slug', 'enabled'},
            required={'name', 'base_url', 'token'},
        )
        command = CvatConnectionCreate(
            name=body['name'],
            base_url=body['base_url'],
            token=body['token'],
            organization_slug=body.get('organization_slug', ''),
            enabled=body.get('enabled', True),
        )
        service = H.plugin_service()
        created = connection_service.create_connection(
            actor,
            project_id=str(project_id),
            command=command,
            plugin_service=service,
        )
        emit_connection_audit(
            service,
            'training.cvat.connection.created',
            actor.user_id,
            project_id=created.project_id,
            connection_id=created.id,
        )
        return H.success(created, status=201)
    except TrainingCvatError as exc:
        return H.failure(exc)


def list_or_create_connections(request: HttpRequest, project_id) -> JsonResponse:
    """按 HTTP 方法分派：GET 列出连接，其余方法创建连接。

    Args:
        request: HTTP 请求。
        project_id: 训练项目 ID。

    Returns:
        列出或创建对应的统一 JSON 响应。
    """
    if request.method == 'GET':
        return list_connections(request, project_id)
    return create_connection(request, project_id)


def test_connection(request: HttpRequest, project_id: object, connection_id: object) -> JsonResponse:
    """测试当前配置并保存同版本连接的验证事实。

    执行连通性测试与格式列表拉取，解析可用模板集合，并以乐观版本号
    记录验证结果；连接已被并发修改时返回冲突。

    Args:
        request: HTTP 请求，必须携带空请求体。
        project_id: 训练项目 ID。
        connection_id: CVAT 连接 ID。

    Returns:
        统一 JSON 响应；失败时记录失败事实并返回对应失败响应。
    """
    config = None
    try:
        actor = H.require_actor(request)
        H.require_empty_query(request)
        H.parse_body(request, allowed=set())
        service = H.plugin_service()
        config = connection_service.get_connection_config(
            actor,
            project_id=str(project_id),
            connection_id=str(connection_id),
            plugin_service=service,
        )
        client = connection_service.build_client(config, service)
        health = client.test_connection()
        formats = client.list_formats()
        from ..services.templates import TEMPLATES, resolve_template
        templates = []
        for spec in TEMPLATES:
            try:
                resolved = resolve_template(spec.id, formats)
            except TrainingCvatError:
                continue
            templates.append({
                'id': resolved.id,
                'display_name': resolved.display_name,
                'include_images': resolved.include_images,
                'environment_requirement': resolved.environment_requirement,
            })
        updated = connection_service.record_connection_test(
            project_id=config.project_id,
            connection_id=config.id,
            expected_version=config.version,
            status='connected',
            version=health.version,
            template_count=len(templates),
        )
        if updated is None:
            raise CvatConflict(code='training_cvat.connection_changed')
        result = {'health': health, 'templates': templates, 'connection': updated}
        emit_connection_audit(
            service,
            'training.cvat.connection.tested',
            actor.user_id,
            project_id=project_id,
            connection_id=connection_id,
            ok=health.ok,
        )
        return H.success(result)
    except TrainingCvatError as exc:
        if config is not None:
            connection_service.record_connection_test(
                project_id=config.project_id,
                connection_id=config.id,
                expected_version=config.version,
                status='failed',
                error_code=exc.code,
            )
            emit_connection_audit(
                service,
                'training.cvat.connection.tested',
                actor.user_id,
                project_id=config.project_id,
                connection_id=config.id,
                ok=False,
            )
        return H.failure(exc)


def rotate_token(request: HttpRequest, project_id: object, connection_id: object) -> JsonResponse:
    """轮换受权连接的 Token 引用。

    请求体必须且仅允许携带新 token 字段；轮换成功后发布
    training.cvat.connection.rotated 审计事件。

    Args:
        request: HTTP 请求。
        project_id: 训练项目 ID。
        connection_id: CVAT 连接 ID。

    Returns:
        统一 JSON 响应；领域异常时返回对应失败响应。
    """
    try:
        actor = H.require_actor(request)
        H.require_empty_query(request)
        body = H.parse_body(request, allowed={'token'}, required={'token'})
        service = H.plugin_service()
        result = connection_service.rotate_connection_token(
            actor,
            project_id=str(project_id),
            connection_id=str(connection_id),
            token=body['token'],
            plugin_service=service,
        )
        emit_connection_audit(
            service,
            'training.cvat.connection.rotated',
            actor.user_id,
            project_id=result.project_id,
            connection_id=result.id,
        )
        return H.success(result)
    except TrainingCvatError as exc:
        return H.failure(exc)


def delete_connection(request: HttpRequest, project_id: object, connection_id: object) -> JsonResponse:
    """删除可移除连接并记录审计。

    Args:
        request: HTTP 请求，必须携带空请求体。
        project_id: 训练项目 ID。
        connection_id: CVAT 连接 ID。

    Returns:
        统一 JSON 响应；领域异常时返回对应失败响应。
    """
    try:
        actor = H.require_actor(request)
        H.require_empty_query(request)
        H.parse_body(request, allowed=set())
        service = H.plugin_service()
        result = connection_service.delete_connection(
            actor,
            project_id=str(project_id),
            connection_id=str(connection_id),
            plugin_service=service,
        )
        emit_connection_audit(
            service,
            'training.cvat.connection.deleted',
            actor.user_id,
            project_id=project_id,
            connection_id=connection_id,
        )
        return H.success(result)
    except TrainingCvatError as exc:
        return H.failure(exc)


__all__ = (
    'create_connection',
    'delete_connection',
    'list_connections',
    'list_or_create_connections',
    'rotate_token',
    'test_connection',
)
