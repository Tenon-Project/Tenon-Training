"""训练任务遥测（资源监控 + 训练指标）SSE 实时流票据签发与事件推送。"""

from __future__ import annotations

import time
import uuid
from collections.abc import Mapping
from typing import Literal

from src.plugin_sdk import Log

from ..dtos import ActorContext
from ..exceptions import IDORError, NotFound, ValidationError
from ..repositories.job_queries import JobQueryRepository
from ..repositories.project_access import ProjectAccessRepository
from ._auth import _assert_actor_authorized, _trusted_actor, _current_caller_plugin_id
from ..timeline_visibility import TECHNICAL_EVENT_TYPES

TelemetryKind = Literal["resource", "job_metric", "run_metric", "state", "timeline", "artifact"]
_ALLOWED_KINDS = frozenset({"resource", "job_metric", "run_metric", "state", "timeline", "artifact"})


def _plugin():
    """返回当前插件实例；未绑定时抛 RuntimeError 由调用方降级。"""
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        raise RuntimeError("training-core 插件实例不可用")
    return plugin


def _canonical_job_id(job_id: str) -> str:
    """把任务 ID 归一为规范 UUID 文本；无法解析时原样返回。"""
    raw = str(job_id or "").strip()
    if not raw:
        return ""
    try:
        return str(uuid.UUID(raw))
    except (ValueError, AttributeError):
        return raw


def _stream_id(job_id: str) -> str:
    """构造任务遥测实时流的流标识。"""
    return f"jobs/{_canonical_job_id(job_id)}/telemetry"


def _ensure_stream(plugin: object, job_id: str, owner_user_id: int) -> str:
    """确保任务的共享遥测流已打开；已存在时忽略冲突。"""
    canonical_id = _canonical_job_id(job_id)
    value = _stream_id(canonical_id)
    try:
        plugin.host_open_realtime_stream(
            value,
            owner_actor_context={
                "user_id": int(owner_user_id or 0),
                "username": "",
                "is_superuser": False,
            },
            transport="sse",
            metadata={"job_id": canonical_id, "stream": "telemetry"},
            shared=True,
        )
    except ValueError as exc:
        message = str(exc).lower()
        if "already exists" not in message and "流已存在" not in str(exc):
            raise
    return value


def issue_job_telemetry_stream_ticket(actor: ActorContext, job_id: str) -> dict[str, object]:
    """为有权读取该任务的项目成员、超管或内部服务签发短期 SSE 订阅票据。

    Args:
        actor: 调用身份。
        job_id: 任务 ID。

    Returns:
        含 ``url`` / ``expires_at`` / ``stream_id`` 的票据字典。

    Raises:
        NotFound: 任务不存在。
        IDORError: 非项目成员且非超管。
    """
    is_service = _assert_actor_authorized(actor)
    plugin = _plugin()
    job = JobQueryRepository(plugin.ctx.data).get(str(job_id))
    if job is None:
        raise NotFound("训练任务不存在")
    if not is_service and not actor.is_superuser:
        try:
            ProjectAccessRepository(plugin.ctx.data).require_member(
                job.project_id,
                user_id=actor.user_id,
            )
        except PermissionError as exc:
            raise IDORError("不是项目成员") from exc

    canonical_id = _canonical_job_id(job.id)
    owner_user_id = int(job.submitted_by_user_id or 0)
    stream_id = _ensure_stream(plugin, canonical_id, owner_user_id)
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


def authorize_live_telemetry_subscription(job_id: str) -> dict[str, bool]:
    """宿主侧对已消费遥测票据的实时 ACL 复核。

    仅接受 system 调用方；复核权限、任务存在性与项目成员身份，任何
    异常都返回拒绝，不回传原因细节。

    Args:
        job_id: 任务 ID。

    Returns:
        含 ``allowed`` 布尔的字典。
    """
    from src.plugin_sdk.runtime import get_actor_user_id
    if _current_caller_plugin_id() != "system":
        return {"allowed": False}
    user_id = get_actor_user_id(default=None)
    if type(user_id) is not int or user_id <= 0:
        return {"allowed": False}
    try:
        actor = _trusted_actor(user_id)
        plugin = _plugin()
        permissions = plugin.ctx.users.check_permission(
            user_id=user_id, permissions=("plugin.training-core.job.read",))
        if permissions.allowed is not True:
            return {"allowed": False}
        job = JobQueryRepository(plugin.ctx.data).get(_canonical_job_id(job_id))
        if job is None:
            return {"allowed": False}
        if not actor.is_superuser:
            ProjectAccessRepository(plugin.ctx.data).require_member(job.project_id, user_id=user_id)
    except Exception:
        return {"allowed": False}
    return {"allowed": True}


def publish_job_telemetry_update(
    job_id: str,
    *,
    owner_user_id: int = 0,
    kind: TelemetryKind,
    ts_ms: int | None = None,
) -> None:
    """在数据提交后推送一条轻量的遥测更新通知；失败不影响主写入链路。

    Args:
        job_id: 任务 ID。
        owner_user_id: 流归属用户 ID。
        kind: 遥测事件类型。
        ts_ms: 事件时间戳（毫秒）；缺省取当前时间。

    Raises:
        ValidationError: 事件类型非法。
    """
    if kind not in _ALLOWED_KINDS:
        raise ValidationError(f"非法遥测事件类型: {kind}")
    canonical_id = _canonical_job_id(job_id)
    if not canonical_id:
        return
    try:
        plugin = _plugin()
        # 只有真实票据请求才会注册共享流；产生事件的 actor 并非
        # 已认证的流归属者。
        plugin.host_push_realtime_event(
            _stream_id(canonical_id),
            "training.telemetry.updated",
            {
                "job_id": canonical_id,
                "kind": kind,
                "ts_ms": int(ts_ms) if ts_ms is not None else int(time.time() * 1000),
            },
        )
    except Exception as exc:
        Log.debug(
            f"[training-core/telemetry-sse] 推送跳过 job={canonical_id} kind={kind} error={type(exc).__name__}"
        )


def publish_outbox_job_telemetry(
    event_type: str,
    payload: Mapping[str, object],
    *,
    aggregate_id: str = "",
    failure_count: int = 0,
    dead_lettered: bool = False,
) -> None:
    """将已提交的 Outbox 领域事件映射为任务独立 SSE 流的轻量刷新通知。

    技术类事件在未失败且未进死信时跳过；按事件前缀映射到对应遥测
    类型后推送，任务归属只认 payload.job_id，防止实体 ID 冒充。

    Args:
        event_type: Outbox 事件类型。
        payload: 事件载荷。
        aggregate_id: 聚合根 ID（兜底任务来源）。
        failure_count: 已失败次数。
        dead_lettered: 是否已进入死信。
    """
    if event_type in TECHNICAL_EVENT_TYPES and failure_count == 0 and not dead_lettered:
        return
    if event_type.startswith("training.job.timeline.") or event_type.startswith("training.job.diagnosis."):
        kinds: tuple[TelemetryKind, ...] = ("timeline",)
        raw_job_id = str(payload.get("job_id") or aggregate_id or "").strip()
    elif event_type.startswith("training.job."):
        kinds = ("state", "timeline")
        raw_job_id = str(payload.get("job_id") or aggregate_id or "").strip()
    elif event_type.startswith("training.observed."):
        kinds = ("timeline",)
        raw_job_id = str(payload.get("job_id") or aggregate_id or "").strip()
    elif event_type.startswith("training.checkpoint."):
        kinds = ("artifact", "timeline")
        raw_job_id = str(payload.get("job_id") or "").strip()
    elif (
        event_type.startswith("training.artifact.")
        or event_type.startswith("training.model.version.")
        or event_type.startswith("training.evaluation.")
    ):
        kinds = ("artifact",)
        # 产物/模型/评估事件的 aggregate_id 是实体自身 ID，必须只取 payload.job_id。
        raw_job_id = str(payload.get("job_id") or "").strip()
    else:
        return

    if not raw_job_id:
        return
    raw_owner = payload.get("actor_user_id") or payload.get("submitted_by_user_id") or 0
    owner_user_id = raw_owner if isinstance(raw_owner, int) and not isinstance(raw_owner, bool) else 0
    for kind in kinds:
        publish_job_telemetry_update(raw_job_id, owner_user_id=owner_user_id, kind=kind)


__all__ = (
    "TelemetryKind",
    "issue_job_telemetry_stream_ticket",
    "authorize_live_telemetry_subscription",
    "publish_job_telemetry_update",
    "publish_outbox_job_telemetry",
)
