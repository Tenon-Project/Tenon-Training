"""工作区 HTTP 入口的公共装配与响应工具。

集中提供插件句柄获取、请求身份解析、请求体严格校验、统一响应封装，
以及各业务服务的依赖装配入口，使视图函数只做参数解析与响应输出。
"""
from __future__ import annotations

import json
import math
import uuid
from datetime import datetime

from src.plugin_sdk.http import HttpRequest, JsonResponse
from src.plugin_sdk.runtime import get_plugin

from ..dtos import ActorContext, RuntimePoolPolicy
from ..exceptions import (
    TrainingWorkspaceError,
    WorkspaceStorageQuotaExceeded,
    WorkspaceRuntimeStartUnavailable,
    WorkspaceForbidden,
    WorkspaceProtocolError,
    WorkspaceValidationError,
)
from ..services.access import WorkspaceAccessService
from ..services.capability import WorkspaceCapabilityService
from ..services.image_rollout import WorkspaceImageRolloutService
from ..repositories import (
    WorkspaceAccessRepository,
    WorkspaceCapabilityRepository,
    WorkspaceGitBindingRepository,
    WorkspaceLifecycleRepository,
    WorkspaceImageRolloutRepository,
    WorkspaceInferenceRepository,
    WorkspaceStorageAccountingRepository,
)
from ..services.lifecycle import WorkspaceLifecycleService
from ..services.inference import WorkspaceInferenceService
from ..services.storage_accounting import WorkspaceStorageAccountingService
from ..runtime_host import workspace_runtime_host


def plugin_service():
    """取得 training-workspace 插件句柄。"""
    return get_plugin("training-workspace")


def actor_from_request(request: HttpRequest) -> ActorContext:
    """从请求上下文或 JWT 载荷解析操作者身份，无法识别时返回匿名身份。"""
    context = request.context
    principal = context.principal if context is not None else None
    payload = request.jwt_payload
    source = (
        principal
        if principal is not None and not principal.is_anonymous
        else payload
    )
    if source is None:
        return ActorContext(user_id=0)
    return ActorContext(
        user_id=int(source.user_id or 0),
        username=str(source.username or ""),
        is_superuser=bool(source.is_superuser),
    )


def require_actor(request: HttpRequest) -> ActorContext:
    """要求请求携带可识别的登录身份，否则拒绝。"""
    actor = actor_from_request(request)
    if actor.is_anonymous:
        raise WorkspaceForbidden("authentication required")
    return actor


def parse_body(
    request: HttpRequest,
    *,
    allowed: set[str],
    required: set[str] | None = None,
) -> dict[str, object]:
    """严格解析 JSON 请求体，未知字段与缺失字段一律拒绝。

    Args:
        request: 待解析的 HTTP 请求。
        allowed: 允许的字段白名单。
        required: 必须出现的字段集合，可为空。

    Returns:
        请求体的字典副本。

    Raises:
        WorkspaceValidationError: 请求体不是 JSON 对象，或含未知字段、
            缺失必填字段时抛出。
    """
    raw = request.data
    if raw is None:
        raw = request.body
    if isinstance(raw, dict):
        body = dict(raw)
    else:
        try:
            text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw or "")
            body = json.loads(text) if text.strip() else {}
        except (UnicodeDecodeError, TypeError, ValueError) as error:
            raise WorkspaceValidationError("request body must be a JSON object") from error
    if not isinstance(body, dict):
        raise WorkspaceValidationError("request body must be a JSON object")
    unknown = sorted(set(body) - allowed)
    missing = sorted((required or set()) - set(body))
    if unknown:
        raise WorkspaceValidationError(f"unknown fields: {', '.join(unknown)}")
    if missing:
        raise WorkspaceValidationError(f"missing fields: {', '.join(missing)}")
    return body


def _coerce(value):
    """递归归一化为可 JSON 序列化的值，非有限浮点降级为 None。"""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (tuple, list)):
        return [_coerce(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _coerce(item) for key, item in value.items()}
    return str(value)


def success(data, *, status: int = 200) -> JsonResponse:
    """按统一成功结构（status=1 + data）封装响应。"""
    return JsonResponse(
        {"status": 1, "data": _coerce(data)},
        status=status,
        safe=False,
    )


def failure(error: TrainingWorkspaceError) -> JsonResponse:
    """按统一失败结构封装响应，配额与运行时不可用类错误附带明细。"""
    return JsonResponse(
        {"status": 0, "code": error.code, "message": error.message,
         **({"details": error.details, "retryable": False}
            if isinstance(error, (WorkspaceStorageQuotaExceeded, WorkspaceRuntimeStartUnavailable)) else {})},
        status=error.http_status,
        safe=False,
    )


def _resolve_project_role(actor: ActorContext, project_id: str) -> str:
    """向 training-core 查询操作者在目标项目中的角色。"""
    plugin = plugin_service()
    try:
        result = plugin.call_plugin_api(
            "training-core",
            "training.project.access",
            actor.to_plugin_payload(),
            project_id,
        )
    except Exception as error:
        raise WorkspaceForbidden("project access denied") from error
    if not isinstance(result, dict) or set(result) != {"project_id", "role"}:
        raise WorkspaceProtocolError("project access response is invalid")
    if result["project_id"] != project_id or not isinstance(result["role"], str):
        raise WorkspaceProtocolError("project access response is invalid")
    return result["role"]


def list_visible_projects(actor: ActorContext, *, include_role: bool = False) -> list[dict[str, object]]:
    """列出操作者可见且未归档的项目，供前端选择器使用。

    Args:
        actor: 操作者身份。

    Returns:
        含 id 与 name 的项目字典列表，已归档项目被过滤掉。

    Raises:
        WorkspaceProtocolError: Core 不可达或返回结构不合契约时抛出。
    """
    plugin = plugin_service()
    try:
        result = plugin.call_plugin_api(
            "training-core",
            "training.project.list",
            actor.to_plugin_payload(),
            **({"include_role": True} if include_role else {}),
        )
    except Exception as error:
        raise WorkspaceProtocolError("project catalog is unavailable") from error
    if not isinstance(result, list):
        raise WorkspaceProtocolError("project catalog response is invalid")
    projects: list[dict[str, object]] = []
    for item in result:
        if not isinstance(item, dict):
            raise WorkspaceProtocolError("project catalog response is invalid")
        try:
            project_id = str(uuid.UUID(str(item.get("id") or "")))
        except (AttributeError, TypeError, ValueError) as error:
            raise WorkspaceProtocolError("project catalog response is invalid") from error
        name = item.get("name")
        archived = item.get("archived", False)
        if not isinstance(name, str) or not name.strip() or not isinstance(archived, bool):
            raise WorkspaceProtocolError("project catalog response is invalid")
        if not archived:
            project = {"id": project_id, "name": name.strip()}
            if include_role:
                role = item.get("role")
                if type(role) is not str or role not in {"member", "admin", "owner", "superuser"}:
                    raise WorkspaceProtocolError("project catalog role is invalid")
                project["role"] = role
            projects.append(project)
    return projects


def _list_runtime_pools(actor: ActorContext):
    """列出操作者可选的运行时池。"""
    return workspace_runtime_host(plugin_service()).list_pools(
        actor.to_plugin_payload()
    )


def _dispatch_operation(payload: dict[str, object]) -> None:
    """把工作区操作投递到任务队列，以操作 ID 作幂等键防重复执行。"""
    plugin = plugin_service()
    plugin.host_enqueue_task(
        "default",
        "training_workspace.operation",
        payload,
        idempotency_key=f"workspace-operation:{payload['operation_id']}",
    )


def _storage_api(operation: str):
    """构造调用 training-core 存储接口的适配闭包，供存储服务注入。"""
    def invoke(_actor, payload):
        """以固定 operation 名调用 training-core 插件接口并回传结果。"""
        return plugin_service().call_plugin_api(
            "training-core",
            operation,
            dict(payload),
        )

    return invoke


def storage_accounting_service() -> WorkspaceStorageAccountingService:
    """装配存储配额核算服务，把 Core 存储接口接为服务依赖。"""
    return WorkspaceStorageAccountingService(
        WorkspaceStorageAccountingRepository(plugin_service().ctx.data),
        reserve=_storage_api("training.storage.reserve"),
        commit=_storage_api("training.storage.commit"),
        release=_storage_api("training.storage.release"),
        publish=_storage_api("training.storage.publish"),
        summary=_storage_api("training.storage.summary"),
    )


def access_service() -> WorkspaceAccessService:
    """装配工作区访问服务：绑定生命周期、代码访问、运行时放置与存储核算依赖。

    Returns:
        已完成依赖注入的 WorkspaceAccessService 实例。

    Raises:
        WorkspaceProtocolError: 运行时目标类型设置或池策略配置非法时抛出。
    """
    from ..services.code_access import require_code_access
    from ..services.editor_repository import resolve_editor_repository
    from ..services.stop_intent import WorkspaceStopIntentService
    plugin = plugin_service()
    data = plugin.ctx.data
    storage_accounting = storage_accounting_service()
    lifecycle = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(data),
        _dispatch_operation,
        max_workspaces_per_user=plugin.get_setting("max_workspaces_per_user", 10),
        max_running_workspaces_per_user=plugin.get_setting(
            "max_running_workspaces_per_user", 1
        ),
        storage_accounting=storage_accounting,
    )
    raw_allowed_target_kinds = plugin.get_setting(
        "allowed_runtime_target_kinds",
        ["dedicated_hosts"],
    )
    if not isinstance(raw_allowed_target_kinds, list):
        raise WorkspaceProtocolError(
            "allowed runtime target kinds setting is invalid"
        )
    try:
        runtime_pool_policy = RuntimePoolPolicy(
            allowed_target_kinds=frozenset(raw_allowed_target_kinds),
            default_pool_id=str(
                plugin.get_setting("default_runtime_pool_id", "") or ""
            ).strip(),
            allow_project_pool_selection=plugin.get_setting(
                "allow_project_pool_selection",
                False,
            ),
        )
    except ValueError as error:
        raise WorkspaceProtocolError(
            "workspace runtime pool policy is invalid"
        ) from error
    return WorkspaceAccessService(
        WorkspaceAccessRepository(data),
        lifecycle=lifecycle,
        resolve_project_role=_resolve_project_role,
        list_project_catalog_with_roles=lambda actor: list_visible_projects(actor, include_role=True),
        require_code_access=lambda project, user: require_code_access(plugin, project, user),
        resolve_editor_repository=lambda project, user, repository: resolve_editor_repository(plugin, project, user, repository),
        list_runtime_pools=_list_runtime_pools,
        resolve_runtime_placement=workspace_runtime_host(plugin).resolve_runtime_placement,
        stop_intents=WorkspaceStopIntentService(WorkspaceLifecycleRepository(data),
            cache=plugin.ctx.cache.namespace('stop_intents'),
            resolve_lease=workspace_runtime_host(plugin).resolve_runtime_lease,
            resolve_usage_lease=workspace_runtime_host(plugin).resolve_runtime_usage_lease),
        resolve_project_web_entry=lambda _actor, project_id: (
            plugin.host_call_scm_provider(
                "project.web_entry",
                {"project_id": project_id},
            )
        ),
        runtime_pool_policy=runtime_pool_policy,
        storage_accounting=storage_accounting,
        list_user_summaries=lambda user_ids: plugin.host_get_user_summaries(user_ids),
    )


def image_rollout_service() -> WorkspaceImageRolloutService:
    """装配镜像灰度发布服务，绑定发布校验与运行时池列举能力。"""
    plugin = plugin_service()
    runtime_host = workspace_runtime_host(plugin)
    return WorkspaceImageRolloutService(
        WorkspaceImageRolloutRepository(plugin.ctx.data),
        verify_release=runtime_host.verify_release,
        list_runtime_pools=runtime_host.list_pools,
    )


def inference_service() -> WorkspaceInferenceService:
    """装配推理服务，把凭据存取与任务入队接为服务依赖。"""
    from urllib.parse import unquote, urlsplit

    plugin = plugin_service()

    def store_secret(key: str, value: str) -> str:
        """把推理凭据写入宿主密钥空间，返回引用标识。"""
        result = plugin.host_store_secret(
            "workspace-inference",
            key,
            value,
            metadata={"purpose": "workspace_inference_credential"},
        )
        if isinstance(result, dict):
            return str(result.get("secret_ref") or "")
        return str(result.secret_ref or "")

    def enqueue(task_type: str, payload: dict[str, object], idempotency_key: str) -> None:
        """按幂等键把工作负载投递到默认任务队列。"""
        plugin.host_enqueue_task("default", task_type, payload, idempotency_key=idempotency_key)

    def delete_secret(secret_ref: str) -> object:
        """校验引用格式后删除对应的推理凭据密钥。"""
        parsed = urlsplit(secret_ref)
        parts = tuple(unquote(part) for part in parsed.path.split("/") if part)
        if (
            parsed.scheme != "plugin-secret"
            or parsed.netloc != "training-workspace"
            or len(parts) != 2
            or parts[0] != "workspace-inference"
        ):
            raise WorkspaceProtocolError("inference credential SecretRef is invalid")
        return plugin.host_delete_secret(parts[0], parts[1])

    return WorkspaceInferenceService(
        WorkspaceInferenceRepository(plugin.ctx.data),
        store_secret=store_secret,
        delete_secret=delete_secret,
        enqueue=enqueue,
    )


def capability_service() -> WorkspaceCapabilityService:
    """装配能力凭据服务，绑定租约解析与凭据申领、删除、恢复能力。"""
    from ..services.capability_secrets import claim_capability_secret, delete_capability_secret, recover_capability_secret

    plugin = plugin_service()
    runtime_host = workspace_runtime_host(plugin)

    return WorkspaceCapabilityService(
        WorkspaceCapabilityRepository(plugin.ctx.data),
        resolve_runtime_lease=runtime_host.resolve_runtime_lease,
        store_secret=lambda intent, token: claim_capability_secret(plugin, intent, token),
        delete_secret=lambda claim: delete_capability_secret(plugin, claim),
        recover_secret=lambda intent, now: recover_capability_secret(plugin, intent, now),
    )


def require_workspace_capability(
    request: HttpRequest,
    *,
    project_id: str,
    workspace_id: str,
    required_scope: str,
) -> ActorContext:
    """校验请求携带的工作区能力凭据，并返回凭据对应的操作者身份。

    Args:
        request: 待校验的 HTTP 请求，须含单个 Bearer 形式的 Authorization 头。
        project_id: 目标项目标识。
        workspace_id: 目标工作区标识。
        required_scope: 本次访问所需的能力范围。

    Returns:
        凭据校验通过后的操作者身份。

    Raises:
        WorkspaceForbidden: 认证头格式不合法时抛出。
    """
    authorization = str(request.headers.get("Authorization") or "")
    if not authorization.startswith("Bearer ") or authorization.count(" ") != 1:
        raise WorkspaceForbidden("workspace capability is required")
    return capability_service().authenticate(
        authorization[7:],
        project_id=project_id,
        workspace_id=workspace_id,
        required_scope=required_scope,
    )


__all__ = [
    "access_service",
    "actor_from_request",
    "capability_service",
    "failure",
    "image_rollout_service",
    "inference_service",
    "parse_body",
    "plugin_service",
    "require_actor",
    "require_workspace_capability",
    "success",
]
