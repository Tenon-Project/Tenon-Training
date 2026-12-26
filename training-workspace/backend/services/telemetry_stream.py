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
    """为已通过管理员鉴权的调用方签发工作区实时遥测 SSE 订阅票据。"""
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
    """推送一条轻量工作区遥测更新通知；失败不影响主业务链路。"""
    if kind not in _ALLOWED_KINDS:
        raise WorkspaceValidationError(f"invalid workspace telemetry event kind: {kind}")
    normalized_id = str(workspace_id or "").strip()
    if not normalized_id:
        return
    try:
        plugin = get_plugin()
        if plugin is None:
            return
        # A real, authorized subscriber registers the shared stream when
        # requesting its ticket. Background events do not have a user owner.
        plugin.host_push_realtime_event(
            ADMIN_TELEMETRY_STREAM_ID,
            "workspace.telemetry.updated",
            {},
        )
    except Exception as exc:
        Log.debug(
            f"[training-workspace/telemetry-sse] 推送跳过 workspace={normalized_id} kind={kind} error={type(exc).__name__}"
        )
