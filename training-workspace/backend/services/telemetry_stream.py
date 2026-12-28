"""工作区管理页 SSE 实时遥测流票据签发与事件推送。"""

from __future__ import annotations

from typing import Literal

from src.plugin_sdk import Log
from src.plugin_sdk.runtime import get_plugin

from ..dtos import ActorContext
from ..exceptions import WorkspaceForbidden, WorkspaceValidationError

ADMIN_TELEMETRY_STREAM_ID = "admin/workspaces/telemetry"
TelemetryEventKind = Literal["lifecycle", "storage", "traffic", "policy", "resource"]
_ALLOWED_KINDS = frozenset({"lifecycle", "storage", "traffic", "policy", "resource"})


def _ensure_stream(plugin: object, *, owner_user_id: int) -> str:
    """确保共享遥测流已开启；已存在时视为成功。

    Args:
        plugin: 插件宿主对象，提供实时流开启能力。
        owner_user_id: 流的归属用户 ID。

    Returns:
        流标识。

    Raises:
        ValueError: 开启失败且原因不是「流已存在」时抛出。
    """
    try:
        plugin.host_open_realtime_stream(
            ADMIN_TELEMETRY_STREAM_ID,
            owner_actor_context={
                "user_id": int(owner_user_id or 0),
                "username": "",
                "is_superuser": False,
            },
            transport="sse",
            metadata={"scope": "admin_workspaces", "stream": "telemetry"},
            shared=True,
        )
    except ValueError as exc:
        message = str(exc).lower()
        if "already exists" not in message and "流已存在" not in str(exc):
            raise
    return ADMIN_TELEMETRY_STREAM_ID


def issue_admin_telemetry_stream_ticket(actor: ActorContext) -> dict[str, object]:
    """为已通过管理员鉴权的调用方签发工作区实时遥测 SSE 订阅票据。

    Args:
        actor: 操作者上下文，必须是已认证的系统超级管理员。

    Returns:
        含 url、expires_at 与 stream_id 的票据字典。

    Raises:
        WorkspaceForbidden: 操作者匿名或非管理员时抛出。
        RuntimeError: 插件实例不可用时抛出。
    """
    if actor.is_anonymous or not actor.is_superuser:
        raise WorkspaceForbidden("workspace telemetry stream requires administration")
    plugin = get_plugin()
    if plugin is None:
        raise RuntimeError("training-workspace 插件实例不可用")
    stream_id = _ensure_stream(plugin, owner_user_id=int(actor.user_id))
    ticket = plugin.host_issue_stream_subscription_ticket(
        stream_id,
        {
            "user_id": int(actor.user_id),
            "is_superuser": bool(actor.is_superuser),
        },
    )
    return {
        "url": str(ticket.url),
        "expires_at": int(ticket.expires_at),
        "stream_id": stream_id,
    }


def publish_admin_workspace_telemetry(
    workspace_id: str,
    *,
    kind: TelemetryEventKind,
    ts_ms: int | None = None,
) -> None:
    """推送一条轻量工作区遥测更新通知；失败不影响主业务链路。

    Args:
        workspace_id: 触发更新的工作区标识；为空时直接跳过。
        kind: 事件类别，须在允许集合内。
        ts_ms: 可选的事件时间戳（毫秒），仅用于日志关联。

    Raises:
        WorkspaceValidationError: 事件类别不在允许集合内时抛出。
    """
    if kind not in _ALLOWED_KINDS:
        raise WorkspaceValidationError(f"invalid workspace telemetry event kind: {kind}")
    normalized_id = str(workspace_id or "").strip()
    if not normalized_id:
        return
    try:
        plugin = get_plugin()
        if plugin is None:
            return
        # 真正经过授权的订阅者在申请票据时就会注册共享流；
        # 后台事件没有用户归属。
        plugin.host_push_realtime_event(
            ADMIN_TELEMETRY_STREAM_ID,
            "workspace.telemetry.updated",
            {},
        )
    except Exception as exc:
        Log.debug(
            f"[training-workspace/telemetry-sse] 推送跳过 workspace={normalized_id} kind={kind} error={type(exc).__name__}"
        )
