"""training-cvat 导入任务 API 视图。

提供 CVAT 数据集快照导入的来源查询、导入任务创建/列表/查询/取消/
忽略/重试端点，并按数据集或连接权限细分鉴权。
"""

from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..dtos import CreateCvatImportCommand
from ..exceptions import CvatForbidden, CvatValidationError, TrainingCvatError
from ..services.audit_events import emit_import_audit
from ..services import import_runs as import_service
from . import _helpers as H


def _positive_int(value: object, field: str) -> int:
    """校验字段值为正整数。

    Args:
        value: 待校验的值，拒绝 bool 与非正整数。
        field: 字段名，用于错误提示。

    Returns:
        校验通过的正整数。

    Raises:
        CvatValidationError: 值不是正整数时。
    """
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CvatValidationError(f'{field} 必须是正整数')
    return value


def _has_permission(request: HttpRequest, permission: str) -> bool:
    """检查当前请求主体是否持有指定权限码。

    Args:
        request: HTTP 请求。
        permission: 权限码。

    Returns:
        持有权限返回 True；上下文缺失或无权限返回 False。
    """
    try:
        return bool(request.context.principal.has_permission(permission))
    except AttributeError:
        return False


def get_dataset_source(request: HttpRequest, project_id, dataset_id, version_id) -> JsonResponse:
    """查询数据集版本的 CVAT 导入来源及可操作权限。

    需要 dataset.read 权限；响应中附带当前用户是否可读连接信息、
    是否可发起更新导入的判定结果。

    Args:
        request: HTTP 请求。
        project_id: 训练项目 ID。
        dataset_id: 数据集 ID。
        version_id: 数据集版本 ID。

    Returns:
        统一 JSON 响应；无权限或领域异常时返回对应失败响应。
    """
    try:
        actor = H.require_actor(request)
        H.require_empty_query(request)
        if not _has_permission(request, "plugin.training-core.dataset.read"):
            raise CvatForbidden("无权查看数据集来源")
        return H.success(import_service.get_dataset_import_source(
            actor, project_id=str(project_id), dataset_id=str(dataset_id), version_id=str(version_id),
            plugin_service=H.plugin_service(), can_read_connection=_has_permission(request, "plugin.training-cvat.connection.read"),
            can_update=(_has_permission(request, "plugin.training-cvat.import.write")
                        and _has_permission(request, "plugin.training-core.dataset.write"))))
    except TrainingCvatError as exc:
        return H.failure(exc)


def list_imports(request: HttpRequest, project_id) -> JsonResponse:
    """列出有权项目的 CVAT 导入任务。

    Args:
        request: HTTP 请求。
        project_id: 训练项目 ID。

    Returns:
        统一 JSON 响应，items 为导入任务列表。
    """
    try:
        actor = H.require_actor(request)
        H.require_empty_query(request)
        rows = import_service.list_import_runs(
            actor,
            project_id=str(project_id),
            plugin_service=H.plugin_service(),
        )
        return H.success({'items': rows})
    except TrainingCvatError as exc:
        return H.failure(exc)


def create_import(request: HttpRequest, project_id, import_run_id=None, dataset_id=None, version_id=None) -> JsonResponse:
    """创建 CVAT 导入任务，或更新既有导入/绑定数据集版本导入。

    按入参分派：携带 dataset_id/version_id 时要求 dataset.write 权限并
    走数据集导入更新；携带 import_run_id 时修改既有导入任务；
    否则创建新导入任务。成功后发布 training.cvat.import.started 审计事件。

    Args:
        request: HTTP 请求，携带连接、来源、模板等必填字段。
        project_id: 训练项目 ID。
        import_run_id: 可选，要修改的导入任务 ID。
        dataset_id: 可选，要更新导入的数据集 ID。
        version_id: 可选，数据集版本 ID（与 dataset_id 配合使用）。

    Returns:
        status=201 的统一 JSON 响应；领域异常时返回对应失败响应。
    """
    try:
        actor = H.require_actor(request)
        H.require_empty_query(request)
        fields = {"branch_id"} if dataset_id is not None else set()
        if dataset_id is not None and not _has_permission(request, "plugin.training-core.dataset.write"):
            raise CvatForbidden("无权更新数据集")
        body = H.parse_body(
            request,
            allowed=fields | {'connection_id', 'source_kind', 'source_id', 'template_id', 'dataset_name', 'version'},
            required=fields | {'connection_id', 'source_kind', 'source_id', 'template_id', 'dataset_name', 'version'},
        )
        source_kind = body['source_kind']
        source_id = _positive_int(body['source_id'], 'source_id')
        command = CreateCvatImportCommand(
            project_id=str(project_id),
            connection_id=body['connection_id'],
            source_kind=source_kind,
            source_id=source_id,
            source_name=f'CVAT {source_kind} {source_id}',
            template_id=body['template_id'],
            dataset_name=body['dataset_name'],
            version=body['version'],
        )
        service = H.plugin_service()
        created = (import_service.update_dataset_import(actor, command, plugin_service=service, dataset_id=str(dataset_id),
                   version_id=str(version_id), branch_id=body["branch_id"]) if dataset_id is not None else
                   import_service.modify_import_run(actor, command, plugin_service=service, import_run_id=str(import_run_id))
                   if import_run_id else import_service.create_import_run(actor, command, plugin_service=service))
        row = import_service._row(created.id)
        emit_import_audit(
            service,
            'training.cvat.import.started',
            actor.user_id,
            row,
        )
        return H.success(created, status=201)
    except TrainingCvatError as exc:
        return H.failure(exc)


def get_import(request: HttpRequest, project_id, import_run_id) -> JsonResponse:
    """查询单个 CVAT 导入任务详情。

    Args:
        request: HTTP 请求。
        project_id: 训练项目 ID。
        import_run_id: 导入任务 ID。

    Returns:
        统一 JSON 响应；领域异常时返回对应失败响应。
    """
    try:
        actor = H.require_actor(request)
        H.require_empty_query(request)
        result = import_service.get_import_run(
            actor,
            project_id=str(project_id),
            import_run_id=str(import_run_id),
            plugin_service=H.plugin_service(),
        )
        return H.success(result)
    except TrainingCvatError as exc:
        return H.failure(exc)


def cancel_import(request: HttpRequest, project_id, import_run_id) -> JsonResponse:
    """取消 CVAT 导入任务并记录取消/关闭审计。

    取消成功且任务状态为 cancelled 或卡片已取消时，
    按关闭语义发布 training.cvat.import.closed 或 training.cvat.import.cancelled。

    Args:
        request: HTTP 请求，必须携带空请求体。
        project_id: 训练项目 ID。
        import_run_id: 导入任务 ID。

    Returns:
        统一 JSON 响应；领域异常时返回对应失败响应。
    """
    try:
        actor = H.require_actor(request)
        H.require_empty_query(request)
        H.parse_body(request, allowed=set())
        service = H.plugin_service()
        result = import_service.cancel_import_run(
            actor,
            project_id=str(project_id),
            import_run_id=str(import_run_id),
            plugin_service=service,
        )
        if result.status == 'cancelled' or result.card_cancelled:
            emit_import_audit(
                service,
                'training.cvat.import.closed' if result.card_cancelled else 'training.cvat.import.cancelled',
                actor.user_id,
                import_service._row(result.id),
            )
        return H.success(result)
    except TrainingCvatError as exc:
        return H.failure(exc)


def dismiss_import(request: HttpRequest, project_id, import_run_id) -> JsonResponse:
    """忽略（dismiss）已结束的 CVAT 导入任务并记录审计。

    Args:
        request: HTTP 请求，必须携带空请求体。
        project_id: 训练项目 ID。
        import_run_id: 导入任务 ID。

    Returns:
        统一 JSON 响应；领域异常时返回对应失败响应。
    """
    try:
        actor = H.require_actor(request)
        H.require_empty_query(request)
        H.parse_body(request, allowed=set())
        service = H.plugin_service()
        result = import_service.dismiss_import_run(
            actor, project_id=str(project_id), import_run_id=str(import_run_id), plugin_service=service,
        )
        emit_import_audit(service, 'training.cvat.import.dismissed', actor.user_id, import_service._row(result.id))
        return H.success(result)
    except TrainingCvatError as exc:
        return H.failure(exc)


def retry_import(request: HttpRequest, project_id, import_run_id) -> JsonResponse:
    """重试失败的 CVAT 导入任务并记录审计。

    Args:
        request: HTTP 请求，必须携带空请求体。
        project_id: 训练项目 ID。
        import_run_id: 导入任务 ID。

    Returns:
        status=201 的统一 JSON 响应；领域异常时返回对应失败响应。
    """
    try:
        actor = H.require_actor(request)
        H.require_empty_query(request)
        H.parse_body(request, allowed=set())
        service = H.plugin_service()
        result = import_service.retry_import_run(
            actor,
            project_id=str(project_id),
            import_run_id=str(import_run_id),
            plugin_service=service,
        )
        emit_import_audit(
            service,
            'training.cvat.import.retried',
            actor.user_id,
            import_service._row(result.id),
        )
        return H.success(result, status=201)
    except TrainingCvatError as exc:
        return H.failure(exc)


__all__ = ('cancel_import', 'create_import', 'get_import', 'list_imports', 'retry_import')
