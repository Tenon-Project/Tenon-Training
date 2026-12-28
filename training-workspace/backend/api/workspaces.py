"""training-workspace 工作区 HTTP API 视图层：薄视图，校验参数后委派 access_service。"""

from __future__ import annotations

import json
from uuid import UUID
from datetime import datetime, timezone

from src.plugin_sdk.http import HttpRequest, JsonResponse
from src.plugin_sdk.errors import PluginUnavailableError

from ..exceptions import (
    TrainingWorkspaceError,
    WorkspaceConflictError,
    WorkspaceStopIntentStale,
    WorkspaceDependencyUnavailable,
    WorkspaceNotFound,
    WorkspaceProtocolError,
    WorkspaceValidationError,
)
from ..runtime_host import workspace_runtime_host
from ..services.ide_public_endpoint import workspace_ide_public_endpoint
from . import _helpers as H


_CREATE_FIELDS = {"name", "runtime_pool_id", "repository_name", "idempotency_key"}
_CREATE_REQUIRED_FIELDS = _CREATE_FIELDS - {"runtime_pool_id"}
_OPERATION_FIELDS = {"expected_version", "operation_id", "idempotency_key"}
_RESIZE_FIELDS = {
    "expected_version",
    "idempotency_key",
    "disk_bytes",
    "disk_inodes",
    "reason",
}
_POLICY_FIELDS = {
    "expected_version",
    "idempotency_key",
    "idle_timeout_minutes",
    "max_runtime_minutes",
    "reason",
}


def list_projects(request: HttpRequest) -> JsonResponse:
    """列出当前用户可见项目；查询参数非法时拒绝。"""
    try:
        actor = H.require_actor(request)
        if set(request.GET):
            raise WorkspaceValidationError("project query fields are invalid")
        return H.success({"items": H.list_visible_projects(actor)})
    except TrainingWorkspaceError as error:
        return H.failure(error)


def list_my_running_workspaces(request: HttpRequest) -> JsonResponse:
    """列出当前用户运行中的工作区；响应禁用缓存。"""
    try:
        actor = H.require_actor(request)
        if set(request.GET):
            raise WorkspaceValidationError("workspace slot query fields are invalid")
        response = H.success(H.access_service().list_my_running_workspaces(actor, projects=H.list_visible_projects(actor)))
        response["Cache-Control"] = "no-store, max-age=0"
        return response
    except TrainingWorkspaceError as error:
        return H.failure(error)


def get_my_workspace_stop(request: HttpRequest, project_id, workspace_id) -> JsonResponse:
    """读取本人工作区的停止前摘要（脏状态、终端/任务计数、截止与停止意图）。"""
    try:
        actor = H.require_actor(request)
        if set(request.GET):
            raise WorkspaceValidationError("workspace stop query fields are invalid")
        row = H.access_service().get_workspace(actor, project_id=str(project_id), workspace_id=str(workspace_id),
            include_stop_intent=True, owner_only=True)
        fields = ("id", "project_id", "name", "state", "version", "dirty_state",
                  "unsaved_file_count", "git_change_count", "active_terminal_count", "active_task_count",
                  "debug_active", "idle_deadline", "max_run_deadline", "stop_intent")
        response = H.success({key: row[key] for key in fields if key in row})
        response["Cache-Control"] = "no-store, max-age=0"
        return response
    except TrainingWorkspaceError as error:
        return H.failure(error)


def stop_my_workspace(request: HttpRequest, project_id, workspace_id) -> JsonResponse:
    """停止本人工作区（仅所有者，携带停止意图与未保存确认）。"""
    return _operation(request, project_id, workspace_id, "stop", owner_only=True)


def list_admin_workspaces(request: HttpRequest) -> JsonResponse:
    """返回管理员运行管理页的跨项目聚合，避免前端并发扇出。"""
    try:
        actor = H.require_actor(request)
        if set(request.GET):
            raise WorkspaceValidationError("admin workspace query fields are invalid")
        return H.success(
            H.access_service().list_admin_workspaces(actor)
        )
    except TrainingWorkspaceError as error:
        return H.failure(error)


def list_admin_workspace_telemetry(request: HttpRequest) -> JsonResponse:
    """返回管理员卡片视图所需的各工作区真实资源遥测快照。"""
    try:
        actor = H.require_actor(request)
        if set(request.GET):
            raise WorkspaceValidationError("admin workspace telemetry query fields are invalid")
        return H.success(
            H.access_service().list_admin_workspace_telemetry(actor)
        )
    except TrainingWorkspaceError as error:
        return H.failure(error)


def get_admin_telemetry_stream_ticket(request: HttpRequest) -> JsonResponse:
    """为管理员工作区卡片视图签发 SSE 实时遥测流订阅票据。"""
    try:
        actor = H.require_actor(request)
        if set(request.GET):
            raise WorkspaceValidationError("admin telemetry ticket query fields are invalid")
        H.parse_body(request, allowed=set(), required=set())
        projects = tuple(H.list_visible_projects(actor))
        H.access_service().require_admin_access(actor, projects=projects)
        from ..services.telemetry_stream import issue_admin_telemetry_stream_ticket

        return H.success(issue_admin_telemetry_stream_ticket(actor))
    except TrainingWorkspaceError as error:
        return H.failure(error)


def list_pools(request: HttpRequest, project_id) -> JsonResponse:
    """列出项目可用的运行时资源池目录。"""
    try:
        actor = H.require_actor(request)
        return H.success(
            H.access_service().pool_catalog(actor, project_id=str(project_id))
        )
    except TrainingWorkspaceError as error:
        return H.failure(error)


def list_workspaces(request: HttpRequest, project_id) -> JsonResponse:
    """列出项目工作区。"""
    try:
        actor = H.require_actor(request)
        return H.success(
            {
                "items": H.access_service().list_workspaces(
                    actor,
                    project_id=str(project_id),
                )
            }
        )
    except TrainingWorkspaceError as error:
        return H.failure(error)


def get_project_scm_entry(request: HttpRequest, project_id) -> JsonResponse:
    """返回项目 SCM（代码仓库）入口配置。"""
    try:
        actor = H.require_actor(request)
        if set(request.GET):
            raise WorkspaceValidationError("SCM entry query fields are invalid")
        return H.success(
            H.access_service().project_web_entry(
                actor,
                project_id=str(project_id),
            )
        )
    except TrainingWorkspaceError as error:
        return H.failure(error)


def list_runtime_templates(request: HttpRequest, project_id) -> JsonResponse:
    """列出项目可用的运行时模板。"""
    try:
        actor = H.require_actor(request)
        return H.success(
            {
                "items": H.access_service().list_runtime_templates(
                    actor,
                    project_id=str(project_id),
                )
            }
        )
    except TrainingWorkspaceError as error:
        return H.failure(error)


def create_workspace(request: HttpRequest, project_id) -> JsonResponse:
    """按配置创建工作区（名称、运行时池、仓库名，幂等键必填）。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_body(
            request,
            allowed=_CREATE_FIELDS,
            required=_CREATE_REQUIRED_FIELDS,
        )
        result = H.access_service().create_configured_workspace(
            actor,
            project_id=str(project_id),
            value=body,
        )
        return H.success(result, status=201)
    except TrainingWorkspaceError as error:
        return H.failure(error)
    except PluginUnavailableError:
        return H.failure(
            WorkspaceDependencyUnavailable("workspace quota persistence is unavailable")
        )


def ensure_private_editor(request: HttpRequest, project_id) -> JsonResponse:
    """确保私有编辑器会话：按请求形态分发为恢复重启、切换停止或打开新会话。

    三种 body 形态互斥：resume（恢复已回收工作区）、stop+expected_version
    （切换时停止旧会话）、纯 repository_id（打开）。
    """
    try:
        actor = H.require_actor(request)
        if request.GET:
            raise WorkspaceValidationError('private editor query fields are invalid')
        body = H.parse_body(request, allowed={'repository_id', 'stop_workspace_id', 'resume_workspace_id', 'expected_version'}, required=set())
        if 'resume_workspace_id' in body:
            pair = {'resume_workspace_id', 'expected_version'}
            if not pair <= set(body) <= pair | {'repository_id'} or type(body['expected_version']) is not int or body['expected_version'] < 1:
                raise WorkspaceValidationError('invalid recovery restart')
            repository_id = _editor_repository_id(body['repository_id']) if 'repository_id' in body else None
            return H.success(H.access_service().resume_recovered_private_editor(
                actor, project_id=str(project_id), repository_id=repository_id,
                workspace_id=_editor_repository_id(body['resume_workspace_id']), expected_version=body['expected_version'],
            ), status=201)
        if 'stop_workspace_id' in body or 'expected_version' in body:
            if set(body) != {'repository_id', 'stop_workspace_id', 'expected_version'} or type(body['expected_version']) is not int or body['expected_version'] < 1:
                raise WorkspaceValidationError('invalid workspace switch')
            target = _editor_repository_id(body['repository_id'])
            current = _editor_repository_id(body['stop_workspace_id'])
            return H.success(H.access_service().stop_private_editor(
                actor, project_id=str(project_id), repository_id=target,
                workspace_id=current, expected_version=body['expected_version'],
            ), status=202)
        repository_id = _editor_repository_id(body.get('repository_id')) if 'repository_id' in body else None
        return H.success(
            H.access_service().open_private_editor(
                actor,
                project_id=str(project_id),
                repository_id=repository_id,
            ),
            status=201,
        )
    except TrainingWorkspaceError as error:
        return H.failure(error)
    except PluginUnavailableError:
        return H.failure(
            WorkspaceDependencyUnavailable("workspace quota persistence is unavailable")
        )


def get_private_editor(request: HttpRequest, project_id) -> JsonResponse:
    """读取调用者自己的编辑会话，不把项目工作区列表暴露给普通用户。"""

    try:
        actor = H.require_actor(request)
        if set(request.GET) - {'repository_id'} or len(request.GET.getlist('repository_id')) > 1:
            raise WorkspaceValidationError("private editor query fields are invalid")
        repository_id = _editor_repository_id(request.GET['repository_id']) if 'repository_id' in request.GET else None
        return H.success(
            H.access_service().get_private_editor(
                actor,
                project_id=str(project_id),
                repository_id=repository_id,
            )
        )
    except TrainingWorkspaceError as error:
        return H.failure(error)


def get_workspace(request: HttpRequest, project_id, workspace_id) -> JsonResponse:
    """读取单个工作区详情（含停止意图）；响应禁用缓存。"""
    try:
        actor = H.require_actor(request)
        response = H.success(H.access_service().get_workspace(actor, project_id=str(project_id),
            workspace_id=str(workspace_id), include_stop_intent=True))
        response['Cache-Control'] = 'no-store, max-age=0'
        return response
    except TrainingWorkspaceError as error:
        return H.failure(error)


def list_workspace_operations(
    request: HttpRequest,
    project_id,
    workspace_id,
) -> JsonResponse:
    """列出工作区操作历史（limit 可选，默认 20）。"""
    try:
        actor = H.require_actor(request)
        if set(request.GET) - {"limit"}:
            raise WorkspaceValidationError("operation query fields are invalid")
        if "limit" in request.GET and len(request.GET.getlist("limit")) != 1:
            raise WorkspaceValidationError("operation limit must be singular")
        try:
            limit = int(request.GET.get("limit", "20"))
        except (TypeError, ValueError) as error:
            raise WorkspaceValidationError("operation limit must be an integer") from error
        return H.success(
            {
                "items": H.access_service().list_operations(
                    actor,
                    project_id=str(project_id),
                    workspace_id=str(workspace_id),
                    limit=limit,
                )
            }
        )
    except TrainingWorkspaceError as error:
        return H.failure(error)


def get_workspace_traffic(
    request: HttpRequest,
    project_id,
    workspace_id,
) -> JsonResponse:
    """读取工作区网络流量汇总。"""
    try:
        actor = H.require_actor(request)
        if set(request.GET):
            raise WorkspaceValidationError("traffic query fields are invalid")
        return H.success(
            H.access_service().traffic_summary(
                actor,
                project_id=str(project_id),
                workspace_id=str(workspace_id),
            )
        )
    except TrainingWorkspaceError as error:
        return H.failure(error)


def get_workspace_diagnostics(
    request: HttpRequest,
    project_id,
    workspace_id,
) -> JsonResponse:
    """读取工作区诊断信息。"""
    try:
        actor = H.require_actor(request)
        if set(request.GET):
            raise WorkspaceValidationError("diagnostic query fields are invalid")
        return H.success(
            H.access_service().diagnostics(
                actor,
                project_id=str(project_id),
                workspace_id=str(workspace_id),
            )
        )
    except TrainingWorkspaceError as error:
        return H.failure(error)


def _operation(request, project_id, workspace_id, kind: str, *, owner_only: bool = False) -> JsonResponse:
    """生命周期操作统一入口：校验停止意图/版本/幂等键后派发 start/stop/delete。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_body(
            request,
            allowed=_OPERATION_FIELDS | ({'stop_intent', 'allow_unsaved'} if kind == 'stop' else set()),
            required=_OPERATION_FIELDS,
        )
        if 'allow_unsaved' in body and (type(body['allow_unsaved']) is not bool or (body['allow_unsaved'] and not body.get('stop_intent'))):
            raise WorkspaceStopIntentStale()
        if 'stop_intent' in body and type(body['stop_intent']) is not str:
            raise WorkspaceStopIntentStale()
        method = {
            "start": H.access_service().request_start,
            "stop": H.access_service().request_stop,
            "delete": H.access_service().request_delete,
        }[kind]
        result = method(
            actor,
            project_id=str(project_id),
            workspace_id=str(workspace_id),
            expected_version=body["expected_version"],
            operation_id=body["operation_id"],
            idempotency_key=body["idempotency_key"],
            **({'stop_intent': body['stop_intent']} if 'stop_intent' in body else {}),
            **({'allow_unsaved': True} if body.get('allow_unsaved') is True else {}),
            **({"owner_only": True} if owner_only else {}),
        )
        from ..services.telemetry_stream import publish_admin_workspace_telemetry

        publish_admin_workspace_telemetry(str(workspace_id), kind="lifecycle")
        return H.success(result, status=202)
    except TrainingWorkspaceError as error:
        return H.failure(error)
    except PluginUnavailableError:
        return H.failure(
            WorkspaceDependencyUnavailable("workspace quota persistence is unavailable")
        )


def start_workspace(request: HttpRequest, project_id, workspace_id) -> JsonResponse:
    """启动工作区。"""
    return _operation(request, project_id, workspace_id, "start")


def resize_workspace(request: HttpRequest, project_id, workspace_id) -> JsonResponse:
    """调整工作区磁盘配额（字节/inode）；非幂等重放时落审计。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_body(request, allowed=_RESIZE_FIELDS, required=_RESIZE_FIELDS)
        result = H.access_service().resize_workspace(
            actor,
            project_id=str(project_id),
            workspace_id=str(workspace_id),
            expected_version=body["expected_version"],
            idempotency_key=body["idempotency_key"],
            disk_bytes=body["disk_bytes"],
            disk_inodes=body["disk_inodes"],
            reason=body["reason"],
        )
        replayed = result.pop("_replayed", False)
        if replayed is not False and replayed is not True:
            raise WorkspaceProtocolError("workspace resize replay state is invalid")
        if not replayed:
            H.plugin_service().write_audit(
                actor.user_id,
                "training.workspace.resized",
                "TrainingWorkspace",
                json.dumps({"operation_id": str(result["operation"]["id"]), "project_id": str(project_id), "workspace_id": str(workspace_id), "disk_bytes": int(body["disk_bytes"]), "disk_inodes": int(body["disk_inodes"]), "reason": body["reason"]}, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
            )
        return H.success(result)
    except TrainingWorkspaceError as error:
        return H.failure(error)
    except PluginUnavailableError:
        return H.failure(
            WorkspaceDependencyUnavailable("workspace quota persistence is unavailable")
        )


def update_workspace_policy(request: HttpRequest, project_id, workspace_id) -> JsonResponse:
    """更新工作区策略（空闲/最长运行时长）；非幂等重放时落审计。"""
    try:
        actor = H.require_actor(request)
        if set(request.GET):
            raise WorkspaceValidationError("unknown workspace policy query fields")
        body = H.parse_body(request, allowed=_POLICY_FIELDS, required=_POLICY_FIELDS)
        result = H.access_service().update_workspace_policy(
            actor,
            project_id=str(project_id),
            workspace_id=str(workspace_id),
            expected_version=body["expected_version"],
            idempotency_key=body["idempotency_key"],
            idle_timeout_minutes=body["idle_timeout_minutes"],
            max_runtime_minutes=body["max_runtime_minutes"],
            reason=body["reason"],
        )
        replayed = result.pop("_replayed", False)
        if replayed is not False and replayed is not True:
            raise WorkspaceProtocolError("workspace policy replay state is invalid")
        if not replayed:
            H.plugin_service().write_audit(
                actor.user_id,
                "training.workspace.policy_updated",
                "TrainingWorkspace",
                json.dumps({
                    "operation_id": str(result["operation"]["id"]),
                    "project_id": str(project_id),
                    "workspace_id": str(workspace_id),
                    "idle_timeout_minutes": int(body["idle_timeout_minutes"]),
                    "max_runtime_minutes": int(body["max_runtime_minutes"]),
                    "reason": body["reason"],
                }, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
            )
        return H.success(result)
    except TrainingWorkspaceError as error:
        return H.failure(error)


def report_activity(request: HttpRequest, project_id, workspace_id) -> JsonResponse:
    """上报活动心跳，刷新工作区空闲计时。"""
    try:
        actor = H.require_actor(request)
        H.parse_body(request, allowed=set(), required=set())
        return H.success(
            H.access_service().report_activity(
                actor,
                project_id=str(project_id),
                workspace_id=str(workspace_id),
                now=datetime.now(timezone.utc),
            )
        )
    except TrainingWorkspaceError as error:
        return H.failure(error)


def stop_workspace(request: HttpRequest, project_id, workspace_id) -> JsonResponse:
    """停止工作区。"""
    return _operation(request, project_id, workspace_id, "stop")


def _issue_ide_ticket_for_workspace(
    request: HttpRequest,
    *,
    actor,
    project_id: str,
    workspace: object,
) -> JsonResponse:
    """为运行中工作区签发 IDE 接入票据并拼装公网入口地址。

    校验工作区形态、代码访问权限与票据响应协议；响应禁用缓存。
    """
    if not isinstance(workspace, dict):
        raise WorkspaceProtocolError("private editor workspace result is invalid")
    workspace_id = workspace.get("id")
    if type(workspace_id) is not str:
        raise WorkspaceProtocolError("private editor workspace id is invalid")
    if workspace.get("state") not in {"running", "idle"}:
        raise WorkspaceConflictError("workspace Runtime is not running")
    plugin = H.plugin_service()
    from ..services.code_access import require_code_access
    from ..repositories.code_access import WorkspaceCodeAccessRepository
    access_version = require_code_access(plugin, str(project_id), actor.user_id)
    WorkspaceCodeAccessRepository(plugin.ctx.data).assert_writable(workspace_id, access_version)
    runtime_host = workspace_runtime_host(plugin)
    result = runtime_host.issue_ticket({
        "workspace_id": workspace_id,
        "user_id": actor.user_id,
        "route_namespace": project_id,
    })
    if (
        not isinstance(result, dict)
        or set(result) != {"ticket", "workspace_id", "expires_at"}
        or result["workspace_id"] != workspace_id
        or not isinstance(result["ticket"], str)
        or not result["ticket"].startswith("wrt2.")
        or isinstance(result["expires_at"], bool)
        or not isinstance(result["expires_at"], int)
    ):
        raise WorkspaceProtocolError("workspace ticket response is invalid")
    try:
        endpoint = workspace_ide_public_endpoint(
            plugin,
            ingress_headers=request.headers,
            require_trusted_ingress=True,
        )
    except ValueError as error:
        raise WorkspaceProtocolError(
            "workspace public ingress configuration is invalid"
        ) from error
    payload = {
        "ticket": result["ticket"],
        "workspace_id": result["workspace_id"],
        "expires_at": result["expires_at"],
        "session_exchange_url": endpoint.session_exchange_url_for(
            workspace_id, project_id=project_id
        ),
        "ide_url": endpoint.ide_url_for(workspace_id, project_id=project_id),
    }
    response = H.success(payload)
    response["Cache-Control"] = "no-store, max-age=0"
    response["Pragma"] = "no-cache"
    return response


def _editor_repository_id(value: object) -> str:
    """校验编辑器仓库标识为规范 UUID 字符串；非法时抛 WorkspaceValidationError。"""
    try:
        if type(value) is not str or str(UUID(value)) != value:
            raise ValueError
    except (ValueError, TypeError, AttributeError) as error:
        raise WorkspaceValidationError('editor repository id is invalid') from error
    return value


def issue_private_editor_ticket(request: HttpRequest, project_id) -> JsonResponse:
    """为调用者当前私有编辑器会话签发 IDE 接入票据。"""
    try:
        actor = H.require_actor(request)
        if request.GET:
            raise WorkspaceValidationError('private editor ticket query fields are invalid')
        body = H.parse_body(request, allowed={'repository_id'}, required=set())
        repository_id = _editor_repository_id(body.get('repository_id')) if 'repository_id' in body else None
        result = H.access_service().get_private_editor(
            actor,
            project_id=str(project_id),
            repository_id=repository_id,
        )
        workspace = result.get("workspace") if isinstance(result, dict) else None
        if workspace is None:
            raise WorkspaceNotFound("private editor workspace not found")
        return _issue_ide_ticket_for_workspace(
            request,
            actor=actor,
            project_id=str(project_id),
            workspace=workspace,
        )
    except TrainingWorkspaceError as error:
        return H.failure(error)


def delete_workspace(request: HttpRequest, project_id, workspace_id) -> JsonResponse:
    """删除工作区（含恢复点与持久文件的受控回收）。"""
    return _operation(request, project_id, workspace_id, "delete")


__all__ = [
    "create_workspace",
    "ensure_private_editor",
    "get_private_editor",
    "resize_workspace",
    "delete_workspace",
    "get_workspace",
    "get_workspace_traffic",
    "get_workspace_diagnostics",
    "issue_private_editor_ticket",
    "get_project_scm_entry",
    "list_pools",
    "list_admin_workspaces",
    "list_admin_workspace_telemetry",
    "get_admin_telemetry_stream_ticket",
    "list_workspace_operations",
    "list_runtime_templates",
    "list_workspaces",
    "report_activity",
    "start_workspace",
    "stop_workspace",
]
