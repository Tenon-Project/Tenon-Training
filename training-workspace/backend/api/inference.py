"""工作区推理服务与扩展治理的 HTTP 路由。

覆盖推理服务商、用户与平台凭据、并发池成员、会话与用量查询，
以及扩展策略、来源目录与安装申请；所有写操作都带审计记录。
"""
from __future__ import annotations

import json

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..dtos import ActorContext
from ..exceptions import TrainingWorkspaceError, WorkspaceValidationError
from . import _helpers as H


# 各端点允许的请求体字段白名单，未知字段一律拒绝。
_PROVIDER_FIELDS = {"provider", "idempotency_key"}
_PROVIDER_UPDATE_FIELDS = {"provider", "state", "expected_version"}
_CREDENTIAL_FIELDS = {"provider_id", "api_key", "idempotency_key"}
_POOL_FIELDS = {"provider_id", "credential_id", "priority", "max_concurrency", "rpm_limit", "tpm_limit", "idempotency_key"}
_SESSION_FIELDS = {"provider_id", "credential_source", "model_id", "idempotency_key"}
_POLICY_FIELDS = {"project_id", "extensions", "idempotency_key"}
_INSTALL_FIELDS = {"extension", "idempotency_key"}


def _workspace(actor, project_id: str, workspace_id: str) -> dict[str, object]:
    """按项目与工作区标识取出当前用户有权访问的工作区。"""
    return H.access_service().get_workspace(actor, project_id=project_id, workspace_id=workspace_id)


def list_providers(request: HttpRequest) -> JsonResponse:
    """列出当前用户可见的推理服务商。"""
    try:
        actor = H.require_actor(request)
        if set(request.GET):
            raise WorkspaceValidationError("inference provider query fields are invalid")
        return H.success({"items": H.inference_service().list_providers(actor)})
    except TrainingWorkspaceError as error:
        return H.failure(error)


def create_provider(request: HttpRequest) -> JsonResponse:
    """创建推理服务商配置并记录审计，成功返回 201。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_body(request, allowed=_PROVIDER_FIELDS, required=_PROVIDER_FIELDS)
        result = H.inference_service().create_provider(actor, value=body["provider"], idempotency_key=body["idempotency_key"])
        H.plugin_service().write_audit(actor.user_id, "training.workspace.inference.provider_created", "WorkspaceInferenceProvider", json.dumps({"provider_id": result["id"]}, separators=(",", ":")))
        return H.success(result, status=201)
    except TrainingWorkspaceError as error:
        return H.failure(error)


def update_provider(request: HttpRequest, provider_id) -> JsonResponse:
    """按期望版本号更新服务商配置与启用状态，并记录审计。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_body(request, allowed=_PROVIDER_UPDATE_FIELDS, required=_PROVIDER_UPDATE_FIELDS)
        result = H.inference_service().update_provider(actor, provider_id=str(provider_id), value=body["provider"], state=body["state"], expected_version=body["expected_version"])
        H.plugin_service().write_audit(actor.user_id, "training.workspace.inference.provider_updated", "WorkspaceInferenceProvider", json.dumps({"provider_id": result["id"], "state": result["state"]}, separators=(",", ":")))
        return H.success(result)
    except TrainingWorkspaceError as error:
        return H.failure(error)


def save_user_credential(request: HttpRequest) -> JsonResponse:
    """保存当前用户的私有服务商凭据，成功返回 201 并记录审计。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_body(request, allowed=_CREDENTIAL_FIELDS, required=_CREDENTIAL_FIELDS)
        result = H.inference_service().save_credential(actor, provider_id=body["provider_id"], api_key=body["api_key"], idempotency_key=body["idempotency_key"], platform=False)
        H.plugin_service().write_audit(actor.user_id, "training.workspace.inference.user_credential_saved", "WorkspaceInferenceCredential", json.dumps({"credential_id": result["id"], "provider_id": result["provider_id"]}, separators=(",", ":")))
        return H.success(result, status=201)
    except TrainingWorkspaceError as error:
        return H.failure(error)


def list_user_credentials(request: HttpRequest) -> JsonResponse:
    """列出当前用户的私有凭据，可按服务商过滤。"""
    try:
        actor = H.require_actor(request)
        provider_id = request.GET.get("provider_id")
        if set(request.GET) - {"provider_id"}:
            raise WorkspaceValidationError("inference credential query fields are invalid")
        return H.success({"items": H.inference_service().list_user_credentials(actor, provider_id=provider_id)})
    except TrainingWorkspaceError as error:
        return H.failure(error)


def revoke_user_credential(request: HttpRequest, credential_id) -> JsonResponse:
    """按期望版本号吊销用户私有凭据，并记录审计。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_body(request, allowed={"expected_version"}, required={"expected_version"})
        result = H.inference_service().revoke_user_credential(actor, credential_id=str(credential_id), expected_version=body["expected_version"])
        H.plugin_service().write_audit(actor.user_id, "training.workspace.inference.user_credential_revoked", "WorkspaceInferenceCredential", json.dumps({"credential_id": str(credential_id)}, separators=(",", ":")))
        return H.success(result)
    except TrainingWorkspaceError as error:
        return H.failure(error)


def save_platform_credential(request: HttpRequest) -> JsonResponse:
    """保存平台级共享服务商凭据，成功返回 201 并记录审计。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_body(request, allowed=_CREDENTIAL_FIELDS, required=_CREDENTIAL_FIELDS)
        result = H.inference_service().save_credential(actor, provider_id=body["provider_id"], api_key=body["api_key"], idempotency_key=body["idempotency_key"], platform=True)
        H.plugin_service().write_audit(actor.user_id, "training.workspace.inference.platform_credential_saved", "WorkspaceInferenceCredential", json.dumps({"credential_id": result["id"], "provider_id": result["provider_id"]}, separators=(",", ":")))
        return H.success(result, status=201)
    except TrainingWorkspaceError as error:
        return H.failure(error)


def list_platform_credentials(request: HttpRequest) -> JsonResponse:
    """列出平台级共享凭据，可按服务商过滤。"""
    try:
        actor = H.require_actor(request)
        provider_id = request.GET.get("provider_id")
        if set(request.GET) - {"provider_id"}:
            raise WorkspaceValidationError("inference credential query fields are invalid")
        return H.success({
            "items": H.inference_service().list_platform_credentials(
                actor,
                provider_id=provider_id,
            )
        })
    except TrainingWorkspaceError as error:
        return H.failure(error)


def create_pool_member(request: HttpRequest) -> JsonResponse:
    """新增推理并发池成员，配置优先级与速率上限，成功返回 201 并记录审计。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_body(request, allowed=_POOL_FIELDS, required=_POOL_FIELDS)
        result = H.inference_service().add_pool_member(actor, **body)
        H.plugin_service().write_audit(actor.user_id, "training.workspace.inference.pool_member_created", "WorkspaceInferencePoolMember", json.dumps({"pool_member_id": result["id"], "provider_id": result["provider_id"]}, separators=(",", ":")))
        return H.success(result, status=201)
    except TrainingWorkspaceError as error:
        return H.failure(error)


def list_pool_members(request: HttpRequest, provider_id) -> JsonResponse:
    """列出指定服务商下的并发池成员。"""
    try:
        actor = H.require_actor(request)
        if set(request.GET):
            raise WorkspaceValidationError("pool member query fields are invalid")
        return H.success({"items": H.inference_service().list_pool_members(actor, provider_id=str(provider_id))})
    except TrainingWorkspaceError as error:
        return H.failure(error)


def list_workspace_sessions(request: HttpRequest, project_id, workspace_id) -> JsonResponse:
    """列出指定工作区已开启的推理会话。"""
    try:
        actor = H.require_actor(request)
        workspace = _workspace(actor, str(project_id), str(workspace_id))
        return H.success({"items": H.inference_service().list_sessions(actor, workspace=workspace)})
    except TrainingWorkspaceError as error:
        return H.failure(error)


def list_all_sessions(request: HttpRequest) -> JsonResponse:
    """列出当前用户有权访问的全部推理会话。"""
    try:
        actor = H.require_actor(request)
        if set(request.GET):
            raise WorkspaceValidationError("inference session query fields are invalid")
        return H.success({"items": H.inference_service().list_all_sessions(actor)})
    except TrainingWorkspaceError as error:
        return H.failure(error)


def open_workspace_session(request: HttpRequest, project_id, workspace_id) -> JsonResponse:
    """为工作区开启推理会话，按凭据来源选择平台或用户凭据，成功返回 201。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_body(request, allowed=_SESSION_FIELDS, required=_SESSION_FIELDS)
        workspace = _workspace(actor, str(project_id), str(workspace_id))
        result = H.inference_service().open_session(actor, workspace=workspace, **body)
        H.plugin_service().write_audit(actor.user_id, "training.workspace.inference.session_opened", "WorkspaceInferenceSession", json.dumps({"session_id": result["id"], "workspace_id": str(workspace_id), "model_id": result["model_id"], "credential_source": result["credential_source"]}, separators=(",", ":")))
        return H.success(result, status=201)
    except TrainingWorkspaceError as error:
        return H.failure(error)


def list_workspace_usage(request: HttpRequest, project_id, workspace_id) -> JsonResponse:
    """列出指定工作区的推理用量记录。"""
    try:
        actor = H.require_actor(request)
        workspace = _workspace(actor, str(project_id), str(workspace_id))
        return H.success({"items": H.inference_service().list_usage(actor, workspace=workspace)})
    except TrainingWorkspaceError as error:
        return H.failure(error)


def list_all_usage(request: HttpRequest) -> JsonResponse:
    """列出当前用户有权访问的全部推理用量记录。"""
    try:
        actor = H.require_actor(request)
        if set(request.GET):
            raise WorkspaceValidationError("inference usage query fields are invalid")
        return H.success({"items": H.inference_service().list_all_usage(actor)})
    except TrainingWorkspaceError as error:
        return H.failure(error)


def set_extension_policy(request: HttpRequest) -> JsonResponse:
    """保存项目的扩展安装策略，生成新修订号并记录审计，成功返回 201。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_body(request, allowed=_POLICY_FIELDS, required=_POLICY_FIELDS)
        result = H.inference_service().set_extension_policy(actor, **body)
        H.plugin_service().write_audit(actor.user_id, "training.workspace.extension.policy_saved", "WorkspaceExtensionPolicy", json.dumps({"policy_id": result["id"], "project_id": result["project_id"], "revision": result["revision"]}, separators=(",", ":")))
        return H.success(result, status=201)
    except TrainingWorkspaceError as error:
        return H.failure(error)


def list_extension_policies(request: HttpRequest) -> JsonResponse:
    """列出当前用户可见的扩展安装策略。"""
    try:
        actor = H.require_actor(request)
        if set(request.GET):
            raise WorkspaceValidationError("extension policy query fields are invalid")
        return H.success({"items": H.inference_service().list_extension_policies(actor)})
    except TrainingWorkspaceError as error:
        return H.failure(error)


def list_extension_sources(request: HttpRequest) -> JsonResponse:
    """列出可用的扩展来源目录。"""
    try:
        actor = H.require_actor(request)
        if set(request.GET):
            raise WorkspaceValidationError("extension source query fields are invalid")
        return H.success({"items": H.inference_service().list_extension_sources(actor)})
    except TrainingWorkspaceError as error:
        return H.failure(error)


def request_workspace_extension(request: HttpRequest, project_id, workspace_id) -> JsonResponse:
    """为工作区提交扩展安装申请，异步执行，受理返回 202 并记录审计。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_body(request, allowed=_INSTALL_FIELDS, required=_INSTALL_FIELDS)
        workspace = _workspace(actor, str(project_id), str(workspace_id))
        result = H.inference_service().request_extension(actor, workspace=workspace, **body)
        H.plugin_service().write_audit(actor.user_id, "training.workspace.extension.requested", "WorkspaceExtensionInstallation", json.dumps({"installation_id": result["id"], "workspace_id": str(workspace_id), "extension_id": result["extension_id"]}, separators=(",", ":")))
        return H.success(result, status=202)
    except TrainingWorkspaceError as error:
        return H.failure(error)


def list_workspace_extensions(request: HttpRequest, project_id, workspace_id) -> JsonResponse:
    """列出指定工作区的扩展安装记录及其状态。"""
    try:
        actor = H.require_actor(request)
        workspace = _workspace(actor, str(project_id), str(workspace_id))
        return H.success({"items": H.inference_service().list_installations(actor, workspace=workspace)})
    except TrainingWorkspaceError as error:
        return H.failure(error)


def list_extension_catalog(request: HttpRequest, project_id) -> JsonResponse:
    """列出指定项目策略允许安装的扩展目录。"""
    try:
        actor = H.require_actor(request)
        if set(request.GET):
            raise WorkspaceValidationError("extension catalog query fields are invalid")
        return H.success({"items": H.inference_service().list_allowed_extensions(actor, project_id=str(project_id))})
    except TrainingWorkspaceError as error:
        return H.failure(error)
