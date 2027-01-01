"""Git HTTPS 的内部网关鉴权接口。

为 Nginx 的 bodyless auth_request 与 LFS 元数据转发提供统一的凭据校验入口，
所有失败路径一律 fail closed，不泄露凭据、不回落原生 Basic/PAT。
"""

from __future__ import annotations

from src.plugin_sdk.http import HttpRequest, HttpResponse, JsonResponse
from src.plugin_sdk.response import empty_response

from ..capability_contracts import secret_key
from ..repositories.capability import WorkspaceCapabilityGrantRecord, WorkspaceCapabilityRepository
from ..services.code_access import require_code_access
from ..services.editor_repository import resolve_editor_repository
from ..services.git_http_auth import WorkspaceGitHttpAuthenticator, workspace_password
from ..services.git_transit import consume_transit, issue_transit
from ..services.git_http_protocol import GitCredentialExpired, GitOperation, clone_target, git_operation
from ..services.git_lfs_metadata import MAX_BODY, MEDIA, parse_metadata, rewrite_batch
from . import _helpers as H


def authenticate_git_http(request: HttpRequest, *, metadata=None):
    """供 Nginx bodyless auth_request 使用，普通 Gitea 凭据永不转换身份。

    Args:
        request: 网关转发的原始请求，须带 X-Original-Host/URI/Method 头。
        metadata: 可选的 LFS 元数据二元组（操作类型、已解析请求体）；
            提供时走 LFS 元数据代理分支，否则走纯鉴权分支。

    Returns:
        鉴权通过返回 204 空响应并附受控身份头；LFS 分支返回改写后的
        batch 响应；任何失败路径返回 401/403/422 空响应。
    """
    try:
        password = workspace_password(str(request.headers.get("Authorization") or ""))
        if password is None:
            if metadata is not None:
                return empty_response(status=401, headers={"WWW-Authenticate": 'Basic realm="tenon-lfs"'})
            return empty_response(status=204)
        plugin = H.plugin_service()
        repository = WorkspaceCapabilityRepository(plugin.ctx.data)
        capability_service = H.capability_service()
        authority = str(request.headers.get("X-Original-Host") or "")
        uri = str(request.headers.get("X-Original-URI") or "")
        method = str(request.headers.get("X-Original-Method") or "")
        operation, body = metadata if metadata is not None else (None, None)
        requested = git_operation(authority, uri, method, lfs_metadata_operation=operation)

        def resolve(grant: WorkspaceCapabilityGrantRecord) -> str:
            """解析并严格校验能力凭据对应的宿主密钥值。"""
            key = secret_key(grant.secret_ref)
            secret = plugin.host_resolve_secret("runtime-capability", key)
            if (
                secret.plugin_id != "training-workspace" or secret.namespace != "runtime-capability"
                or secret.key != key or secret.secret_ref != grant.secret_ref
                or secret.claim_id != grant.secret_claim_id or secret.claim_generation != grant.secret_claim_generation
                or type(secret.value) is not str
            ):
                raise PermissionError("Workspace Git capability is unavailable")
            return secret.value

        def active(grant: WorkspaceCapabilityGrantRecord, capability: str, scope: str) -> None:
            """确认授权记录仍活跃、运行时未停止，且凭据身份与授权一致。"""
            current = repository.get_active_grant_by_token_hash(grant.token_hash)
            if current is None or current != grant or not repository.git_runtime_is_active(grant):
                raise PermissionError("Workspace Git capability is unavailable")
            actor = capability_service.authenticate(capability, project_id=grant.project_id,
                                                    workspace_id=grant.workspace_id, required_scope=scope)
            if actor.user_id != grant.user_id:
                raise PermissionError("Workspace Git capability identity differs")
            # 核对即时成员事实，而不是等待异步 Gitea 成员同步或会话停止事件。
            require_code_access(plugin, grant.project_id, grant.user_id)

        def repositories(grant: WorkspaceCapabilityGrantRecord) -> object:
            """列出该授权用户在项目内可见的代码仓库。"""
            return plugin.host_call_scm_provider("repository.list", {
                "actor": {"user_id": grant.user_id}, "project_id": grant.project_id,
            })

        def authorize(grant: WorkspaceCapabilityGrantRecord, repository_id: str, operation: GitOperation) -> None:
            """校验目标仓库与项目绑定一致，并向 SCM 核实读写权限。"""
            binding = resolve_editor_repository(plugin, grant.project_id, grant.user_id,
                                                repository_id=repository_id)
            if clone_target(binding.web_url + ".git") != operation.target:
                raise PermissionError("Workspace Git repository differs")
            access = plugin.host_call_scm_provider("repository.workspace_user_access", {
                "actor": {"user_id": grant.user_id}, "project_id": grant.project_id,
                "repository_id": repository_id,
                "operation": "write" if operation.scope == "git:write" else "read",
            })
            if access != {"authorized": True}:
                raise PermissionError("Workspace Git repository permission is denied")

        authenticator = WorkspaceGitHttpAuthenticator(
            get_grant=repository.get_active_grant_by_token_hash, resolve_capability=resolve,
            check_active=active, repositories=repositories, authorize_repository=authorize,
        )
        identity = authenticator.authenticate(password, authority=authority, uri=uri, method=method,
                                             lfs_metadata_operation=operation)
        if metadata is not None:
            result = plugin.host_call_scm_provider("repository.workspace_lfs_metadata", {
                "actor": {"user_id": identity.user_id}, "project_id": identity.project_id,
                "repository_id": identity.repository_id, "operation": operation, "metadata": body,
            })
            # SCM 请求可能较慢；防止停止或撤权后返回后续可用的动作。
            authenticator.authenticate(password, authority=authority, uri=uri, method=method,
                                       lfs_metadata_operation=operation)
            if operation == "verify":
                if result != {"verified": True}:
                    return empty_response(status=422)
                return empty_response(status=200)
            target = requested.target
            return JsonResponse(rewrite_batch(result, body=body, target_url=f"https://{target.authority}{target.path}"), content_type=MEDIA)
        # 仅返回受控数值身份；网关根据 Gitea 稳定用户映射生成反代身份头。
        headers = {"X-Tenon-Git-User-Id": str(identity.user_id)}
        if request.headers.get("X-Workspace-Transit") == "issue":
            headers["X-Workspace-Transit"] = issue_transit(
                plugin.ctx.cache.namespace("git_transit"), identity.user_id, method, uri,
            )
        return empty_response(status=204, headers=headers)
    except GitCredentialExpired:
        return empty_response(status=401, headers={"WWW-Authenticate": 'Basic realm="tenon-workspace-git"'})
    except Exception:
        # 不返回、不记录 bearer、证明、仓库目录或 host secret 异常正文。
        # 任一依赖不可用也 fail closed，不使用 native Basic/PAT 作为兜底。
        return empty_response(status=403)


def redeem_git_transit(request: HttpRequest) -> HttpResponse:
    try:
        user_id = consume_transit(
            H.plugin_service().ctx.cache.namespace("git_transit"),
            request.headers.get("X-Workspace-Transit", ""),
            request.headers.get("X-Original-Method", ""),
            request.headers.get("X-Original-URI", ""),
        )
        return empty_response(status=204, headers={"X-Tenon-Git-User-Id": str(user_id)})
    except Exception:
        return empty_response(status=403)


def git_lfs_metadata(request: HttpRequest) -> HttpResponse:
    """小型 LFS batch/verify 专用端点，拒绝流式文件及其他请求。

    Args:
        request: 由 Nginx 转发的内部请求，须带原始方法、URI 与 LFS 内容类型头。

    Returns:
        校验通过后交鉴权主流程处理；否则返回 400/413/415 空响应。
    """
    try:
        if (str(request.headers.get("X-Original-LFS-Content-Type", "")).split(";", 1)[0] != MEDIA
                or str(request.headers.get("Content-Type", "")).split(";", 1)[0] != "application/json"
                or request.headers.get("X-Original-Method") != "POST"):
            return empty_response(status=415)
        uri = str(request.headers.get("X-Original-URI") or "")
        if not uri.endswith(("/info/lfs/objects/batch", "/info/lfs/verify")):
            return empty_response(status=400)
        length = str(request.headers.get("Content-Length") or "")
        if length and (not length.isascii() or not length.isdigit()):
            return empty_response(status=400)
        if length and (len(length) > 20 or int(length) > MAX_BODY):
            return empty_response(status=413)
        # 通用 DRF PluginRouteAPIView 在解析 JSON 前会缓存原始 body，
        # 其解析器可能已消费数据流。内部 Nginx 元数据路由已在此缓存之前
        # 强制执行固定的 128 KiB 与分块长度上限。
        body = request.body
        if len(body) > MAX_BODY:
            return empty_response(status=413)
        metadata = parse_metadata(body, verify=uri.endswith("/info/lfs/verify"))
    except (ValueError, TypeError, RecursionError):
        return empty_response(status=400)
    return authenticate_git_http(request, metadata=metadata)
