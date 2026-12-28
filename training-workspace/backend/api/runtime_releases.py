"""运行时镜像发布的管理员路由：注册草稿、查询目录与推进灰度状态机。

所有端点都要求系统超管身份，状态推进与注册均写入审计。
"""
from __future__ import annotations

import json

from src.plugin_sdk.http import HttpRequest, JsonResponse

from ..exceptions import (
    TrainingWorkspaceError,
    WorkspaceForbidden,
    WorkspaceValidationError,
)
from . import _helpers as H


# 注册信封字段、状态推进必填字段与可选的定向工作区范围。
_ENVELOPE_FIELDS = {"attestation", "signature"}
_TRANSITION_FIELDS = {
    "target_state",
    "canary_percent",
    "rollback_target_id",
    "block_reason",
}
_TRANSITION_OPTIONAL_FIELDS = {"workspace_ids"}


def _require_system_admin(request: HttpRequest):
    """要求请求方为已登录的系统超管。"""
    actor = H.require_actor(request)
    if not actor.is_superuser:
        raise WorkspaceForbidden("system superuser is required")
    return actor


def _audit(actor, action: str, payload: dict[str, object]) -> None:
    """写入运行时发布相关审计，明细按键排序序列化。"""
    H.plugin_service().write_audit(
        actor.user_id,
        action,
        "TrainingWorkspace",
        json.dumps(payload, ensure_ascii=False, sort_keys=True),
    )


def list_runtime_releases(request: HttpRequest) -> JsonResponse:
    """列出全部运行时镜像发布记录。"""
    try:
        actor = _require_system_admin(request)
        if request.GET:
            raise WorkspaceValidationError("runtime release filters are unavailable")
        return H.success({"items": H.image_rollout_service().list_releases(actor)})
    except TrainingWorkspaceError as error:
        return H.failure(error)


def get_runtime_release(request: HttpRequest, template_id) -> JsonResponse:
    """返回单个运行时镜像发布的详情。"""
    try:
        actor = _require_system_admin(request)
        if request.GET:
            raise WorkspaceValidationError("runtime release detail filters are unavailable")
        return H.success(
            H.image_rollout_service().get_release(actor, template_id=str(template_id))
        )
    except TrainingWorkspaceError as error:
        return H.failure(error)


def list_runtime_release_catalog(request: HttpRequest) -> JsonResponse:
    """列出运行时池目录，供发布选择目标池。"""
    try:
        actor = _require_system_admin(request)
        if request.GET:
            raise WorkspaceValidationError("runtime release catalog filters are unavailable")
        return H.success(H.image_rollout_service().list_runtime_pool_catalog(actor))
    except TrainingWorkspaceError as error:
        return H.failure(error)


def register_runtime_release(request: HttpRequest) -> JsonResponse:
    """凭证明信封注册一个新的发布草稿，成功返回 201 并记录审计。

    Args:
        request: 含 attestation 与 signature 的信封请求体。

    Returns:
        新建草稿发布记录的响应。

    Raises:
        WorkspaceValidationError: 信封字段缺失或含未知字段时抛出。
        WorkspaceForbidden: 非系统超管时抛出。
    """
    try:
        actor = _require_system_admin(request)
        envelope = H.parse_body(
            request,
            allowed=_ENVELOPE_FIELDS,
            required=_ENVELOPE_FIELDS,
        )
        result = H.image_rollout_service().create_draft(
            actor,
            {"attestation": envelope},
        )
        _audit(
            actor,
            "training.workspace.template.registered",
            {
                "template_id": result["id"],
                "name": result["name"],
                "version": result["version"],
                "image_digest": result["image_digest"],
                "attestation_hash": result["attestation_hash"],
            },
        )
        return H.success(result, status=201)
    except TrainingWorkspaceError as error:
        return H.failure(error)


def transition_runtime_release(request: HttpRequest, template_id) -> JsonResponse:
    """推进发布状态机：灰度、阻断或回滚，并按目标状态写入对应审计。

    Args:
        request: 含 target_state、canary_percent、rollback_target_id、
            block_reason 的请求体，可选携带定向的 workspace_ids 数组。
        template_id: 目标发布记录标识。

    Returns:
        推进后的发布记录响应。

    Raises:
        WorkspaceValidationError: 字段非法、workspace_ids 不是数组时抛出。
        WorkspaceForbidden: 非系统超管或状态迁移不被允许时抛出。
    """
    try:
        actor = _require_system_admin(request)
        body = H.parse_body(
            request,
            allowed=_TRANSITION_FIELDS | _TRANSITION_OPTIONAL_FIELDS,
            required=_TRANSITION_FIELDS,
        )
        if "workspace_ids" in body and type(body["workspace_ids"]) is not list:
            raise WorkspaceValidationError("workspace_ids must be an array")
        result = H.image_rollout_service().transition(
            actor,
            template_id=str(template_id),
            target_state=body["target_state"],
            canary_percent=body["canary_percent"],
            rollback_target_id=body["rollback_target_id"],
            block_reason=body["block_reason"],
            **({"workspace_ids": body["workspace_ids"]} if "workspace_ids" in body else {}),
        )
        action = (
            "training.workspace.template.blocked"
            if body["target_state"] == "blocked"
            else "training.workspace.template.transitioned"
        )
        _audit(
            actor,
            action,
            {
                "template_id": str(template_id),
                "target_state": body["target_state"],
                "canary_percent": body["canary_percent"],
                "rollback_target_id": body["rollback_target_id"],
                "block_reason": body["block_reason"],
                **({"workspace_ids": body["workspace_ids"]} if "workspace_ids" in body else {}),
            },
        )
        return H.success(result)
    except TrainingWorkspaceError as error:
        return H.failure(error)


__all__ = [
    "get_runtime_release",
    "list_runtime_releases",
    "list_runtime_release_catalog",
    "register_runtime_release",
    "transition_runtime_release",
]
