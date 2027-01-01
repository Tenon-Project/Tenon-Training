"""训练管理聚合视图（实验详情 / 项目详情 / 项目列表）SSE 实时流票据签发、ACL 复核与事件派发。"""

from __future__ import annotations

from src.plugin_sdk.optional_member import has_optional_member, read_optional_member

import time
import uuid
from collections.abc import Iterable, Mapping
from typing import Literal

from src.plugin_sdk import Log
from src.plugin_sdk.cache_namespace import CacheKey

from ..dtos import ActorContext
from ..exceptions import IDORError, NotFound, ValidationError
from ..repositories.experiments import ExperimentRepository
from ..repositories.job_queries import JobQueryRepository
from ..repositories.project_access import ProjectAccessRepository
from ..timeline_visibility import TECHNICAL_EVENT_TYPES
from ._auth import _assert_actor_authorized, _current_caller_plugin_id

ExperimentStreamKind = Literal["jobs", "runs", "reports", "experiment"]
ProjectStreamKind = Literal[
    "overview",
    "experiments",
    "jobs",
    "datasets",
    "env_presets",
    "code",
    "members",
    "settings",
    "deletion",
]
ProjectsListStreamKind = Literal[
    "project",
    "experiments",
    "jobs",
    "members",
    "deletion",
    "overview",
]

_EXPERIMENT_KINDS = frozenset({"jobs", "runs", "reports", "experiment"})
_PROJECT_KINDS = frozenset({
    "overview",
    "experiments",
    "jobs",
    "datasets",
    "env_presets",
    "code",
    "members",
    "settings",
    "deletion",
})
_PROJECTS_LIST_KINDS = frozenset({
    "project",
    "experiments",
    "jobs",
    "members",
    "deletion",
    "overview",
})

_SUBSCRIBER_TTL_SECONDS = 600
_SUBSCRIBER_BUCKETS = 16
_MAX_SUBSCRIBERS_PER_BUCKET = 128
_SUBSCRIBER_CACHE_NAMESPACE = "projects_list_sse_subscribers"
# 仅在单测无 cache 端口时退回本地内存；生产多进程统一走分桶共享 Redis 缓存。
_LOCAL_PROJECT_LIST_SUBSCRIBERS: dict[int, tuple[float, bool]] = {}


def _bucket_key(bucket_index: int) -> CacheKey:
    """构造指定订阅者分桶的缓存键。"""
    return CacheKey({"scope": f"bucket-{bucket_index}"})


def _plugin():
    """获取 training-core 插件实例，不可用时抛异常。"""
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        raise RuntimeError("training-core 插件实例不可用")
    return plugin


def _canonical_uuid(value: object) -> str:
    """规范化为标准 UUID 字符串，无效时返回空串。"""
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        return str(uuid.UUID(raw))
    except (ValueError, AttributeError):
        return ""


def _experiment_stream_id(experiment_id: str) -> str:
    """生成实验遥测实时流 ID。"""
    return f"experiments/{_canonical_uuid(experiment_id)}/telemetry"


def _project_stream_id(project_id: str) -> str:
    """生成项目遥测实时流 ID。"""
    return f"projects/{_canonical_uuid(project_id)}/telemetry"


def _projects_list_stream_id(user_id: int) -> str:
    """生成用户维度的项目列表遥测实时流 ID。"""
    return f"users/{int(user_id)}/projects-telemetry"


def _subscriber_cache(plugin: object):
    """获取共享订阅者缓存命名空间，不可用时返回 None。"""
    ctx = read_optional_member(plugin, lambda member: member.ctx, None)
    cache = read_optional_member(ctx, lambda member: member.cache, None)
    if cache is None or not has_optional_member(cache, lambda member: member.namespace):
        return None
    try:
        return cache.namespace(_SUBSCRIBER_CACHE_NAMESPACE)
    except Exception:
        return None


def _parse_subscriber_map(raw: object, now: float) -> dict[int, tuple[float, bool]]:
    """解析订阅者原始映射，过滤过期与非法条目。"""
    result: dict[int, tuple[float, bool]] = {}
    if not isinstance(raw, Mapping):
        return result
    for key, value in raw.items():
        try:
            uid = int(key)
        except (TypeError, ValueError):
            continue
        if uid <= 0 or not isinstance(value, Mapping):
            continue
        exp = value.get("exp")
        is_super = value.get("super")
        if type(exp) in (int, float) and now < exp <= now + _SUBSCRIBER_TTL_SECONDS and type(is_super) is bool:
            result[uid] = (float(exp), is_super)
    return result


def _register_list_subscriber(user_id: int, *, is_superuser: bool) -> None:
    """登记项目列表订阅者：优先写共享缓存，失败回退进程内记录。"""
    if user_id <= 0:
        return
    now = time.time()
    cache = None
    try:
        cache = _subscriber_cache(_plugin())
    except Exception:
        cache = None

    if cache is not None:
        try:
            key = _bucket_key(user_id % _SUBSCRIBER_BUCKETS)
            current = _parse_subscriber_map(cache.get(key=key), now)
            previous = current.get(user_id)
            if previous and previous[1] is is_superuser and previous[0] > now + _SUBSCRIBER_TTL_SECONDS / 2:
                return
            if len(current) >= _MAX_SUBSCRIBERS_PER_BUCKET and user_id not in current:
                oldest_uid = min(current, key=lambda k: current[k][0])
                current.pop(oldest_uid, None)
            current[user_id] = (now + _SUBSCRIBER_TTL_SECONDS, bool(is_superuser))
            serialized = {
                str(uid): {"exp": exp, "super": is_sup}
                for uid, (exp, is_sup) in current.items()
            }
            cache.set(key=key, value=serialized, ttl_seconds=_SUBSCRIBER_TTL_SECONDS)
            return
        except Exception as exc:
            Log.warning(f"[training-core/view-sse] 写入共享订阅者缓存失败，回退进程内记录: {type(exc).__name__}")

    expired = [uid for uid, (exp, _) in _LOCAL_PROJECT_LIST_SUBSCRIBERS.items() if exp <= now]
    for uid in expired:
        _LOCAL_PROJECT_LIST_SUBSCRIBERS.pop(uid, None)
    if len(_LOCAL_PROJECT_LIST_SUBSCRIBERS) >= (_SUBSCRIBER_BUCKETS * _MAX_SUBSCRIBERS_PER_BUCKET) and user_id not in _LOCAL_PROJECT_LIST_SUBSCRIBERS:
        oldest_uid = min(_LOCAL_PROJECT_LIST_SUBSCRIBERS, key=lambda k: _LOCAL_PROJECT_LIST_SUBSCRIBERS[k][0])
        _LOCAL_PROJECT_LIST_SUBSCRIBERS.pop(oldest_uid, None)
    _LOCAL_PROJECT_LIST_SUBSCRIBERS[user_id] = (now + _SUBSCRIBER_TTL_SECONDS, bool(is_superuser))


def _active_list_subscribers() -> list[tuple[int, bool]]:
    """读取当前活跃的项目列表订阅者列表（共享缓存优先，回退进程内）。"""
    now = time.time()
    try:
        cache = _subscriber_cache(_plugin())
    except Exception:
        cache = None
    if cache is not None:
        merged: dict[int, bool] = {}
        read_ok = False
        for idx in range(_SUBSCRIBER_BUCKETS):
            try:
                bucket = _parse_subscriber_map(cache.get(key=_bucket_key(idx)), now)
                read_ok = True
                for uid, (_, is_super) in bucket.items():
                    merged[uid] = is_super
            except Exception as exc:
                Log.warning(f"[training-core/view-sse] 读取共享订阅者缓存桶 {idx} 失败: {type(exc).__name__}")
        if read_ok and merged:
            return list(merged.items())
    expired = [uid for uid, (exp, _) in _LOCAL_PROJECT_LIST_SUBSCRIBERS.items() if exp <= now]
    for uid in expired:
        _LOCAL_PROJECT_LIST_SUBSCRIBERS.pop(uid, None)
    return [(uid, is_super) for uid, (_, is_super) in _LOCAL_PROJECT_LIST_SUBSCRIBERS.items()]


def _ensure_stream(
    plugin: object,
    stream_id: str,
    *,
    owner_user_id: int,
    metadata: dict[str, object],
    shared: bool,
) -> str:
    """确保实时流已打开，返回流 ID。"""
    try:
        plugin.host_open_realtime_stream(
            stream_id,
            owner_actor_context={
                "user_id": int(owner_user_id or 0),
                "username": "",
                "is_superuser": False,
            },
            transport="sse",
            metadata=metadata,
            shared=shared,
        )
    except ValueError as exc:
        message = str(exc).lower()
        if "already exists" not in message and "流已存在" not in str(exc):
            raise
    return stream_id


def issue_experiment_telemetry_stream_ticket(
    actor: ActorContext,
    experiment_id: str,
) -> dict[str, object]:
    """为有权读取该实验的项目成员、超管或内部服务签发短期 SSE 订阅票据。"""
    is_service = _assert_actor_authorized(actor)
    canonical_id = _canonical_uuid(experiment_id)
    if not canonical_id:
        raise NotFound("实验不存在")
    plugin = _plugin()
    exp = ExperimentRepository(plugin.ctx.data).get(canonical_id)
    if exp is None:
        raise NotFound("实验不存在")
    if not is_service and not actor.is_superuser:
        try:
            ProjectAccessRepository(plugin.ctx.data).require_member(
                exp.project_id,
                user_id=actor.user_id,
            )
        except PermissionError as exc:
            raise IDORError("不是项目成员") from exc

    stream_id = _ensure_stream(
        plugin,
        _experiment_stream_id(canonical_id),
        owner_user_id=int(exp.created_by_id or 0),
        metadata={"experiment_id": canonical_id, "project_id": str(exp.project_id), "stream": "experiment"},
        shared=True,
    )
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


def issue_project_telemetry_stream_ticket(
    actor: ActorContext,
    project_id: str,
) -> dict[str, object]:
    """为有权读取该项目的成员、超管或内部服务签发短期 SSE 订阅票据。"""
    is_service = _assert_actor_authorized(actor)
    canonical_id = _canonical_uuid(project_id)
    if not canonical_id:
        raise NotFound("训练项目不存在")
    plugin = _plugin()
    access_repo = ProjectAccessRepository(plugin.ctx.data)
    if not access_repo.exists(canonical_id):
        raise NotFound("训练项目不存在")
    if not is_service and not actor.is_superuser:
        try:
            access_repo.require_member(canonical_id, user_id=actor.user_id)
        except PermissionError as exc:
            raise IDORError("不是项目成员") from exc

    stream_id = _ensure_stream(
        plugin,
        _project_stream_id(canonical_id),
        owner_user_id=int(actor.user_id or 0),
        metadata={"project_id": canonical_id, "stream": "project"},
        shared=True,
    )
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


def issue_projects_list_telemetry_stream_ticket(actor: ActorContext) -> dict[str, object]:
    """为当前登录用户签发个人作用域的项目列表 SSE 订阅票据，杜绝跨项目元数据泄露。"""
    _assert_actor_authorized(actor)
    if actor.user_id <= 0:
        raise IDORError("缺少有效用户身份")
    plugin = _plugin()
    stream_id = _ensure_stream(
        plugin,
        _projects_list_stream_id(actor.user_id),
        owner_user_id=int(actor.user_id),
        metadata={"user_id": int(actor.user_id), "stream": "projects_list"},
        shared=False,
    )
    _register_list_subscriber(int(actor.user_id), is_superuser=bool(actor.is_superuser))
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


def authorize_experiment_telemetry_subscription(experiment_id: str) -> dict[str, bool]:
    """仅宿主可调的实验遥测 SSE 流实时 ACL 复核。"""
    from src.plugin_sdk.runtime import get_actor_user_id

    if _current_caller_plugin_id() != "system":
        return {"allowed": False}
    user_id = get_actor_user_id(default=None)
    if type(user_id) is not int or user_id <= 0:
        return {"allowed": False}
    canonical_id = _canonical_uuid(experiment_id)
    if not canonical_id:
        return {"allowed": False}
    try:
        plugin = _plugin()
        permissions = plugin.ctx.users.check_permission(
            user_id=user_id,
            permissions=("plugin.training-core.experiment.read",),
        )
        if permissions.allowed is not True:
            return {"allowed": False}
        exp = ExperimentRepository(plugin.ctx.data).get(canonical_id)
        if exp is None:
            return {"allowed": False}
        if permissions.self_is_superuser is not True:
            ProjectAccessRepository(plugin.ctx.data).require_member(exp.project_id, user_id=user_id)
    except Exception:
        return {"allowed": False}
    return {"allowed": True}


def authorize_project_telemetry_subscription(project_id: str) -> dict[str, bool]:
    """仅宿主可调的项目详情遥测 SSE 流实时 ACL 复核。"""
    from src.plugin_sdk.runtime import get_actor_user_id

    if _current_caller_plugin_id() != "system":
        return {"allowed": False}
    user_id = get_actor_user_id(default=None)
    if type(user_id) is not int or user_id <= 0:
        return {"allowed": False}
    canonical_id = _canonical_uuid(project_id)
    if not canonical_id:
        return {"allowed": False}
    try:
        plugin = _plugin()
        permissions = plugin.ctx.users.check_permission(
            user_id=user_id,
            permissions=("plugin.training-core.project.read",),
        )
        if permissions.allowed is not True:
            return {"allowed": False}
        access_repo = ProjectAccessRepository(plugin.ctx.data)
        if not access_repo.exists(canonical_id):
            return {"allowed": False}
        if permissions.self_is_superuser is not True:
            access_repo.require_member(canonical_id, user_id=user_id)
    except Exception:
        return {"allowed": False}
    return {"allowed": True}


def authorize_projects_list_telemetry_subscription(user_id: int) -> dict[str, bool]:
    """仅宿主可调的用户维度项目列表 SSE 流实时 ACL 复核。"""
    from src.plugin_sdk.runtime import get_actor_user_id

    if _current_caller_plugin_id() != "system":
        return {"allowed": False}
    actor_user_id = get_actor_user_id(default=None)
    if type(actor_user_id) is not int or actor_user_id <= 0:
        return {"allowed": False}
    if type(user_id) is not int or actor_user_id != user_id:
        return {"allowed": False}
    try:
        plugin = _plugin()
        permissions = plugin.ctx.users.check_permission(
            user_id=actor_user_id,
            permissions=("plugin.training-core.project.read",),
        )
        if permissions.allowed is not True:
            return {"allowed": False}
        _register_list_subscriber(actor_user_id, is_superuser=permissions.self_is_superuser is True)
    except Exception:
        return {"allowed": False}
    return {"allowed": True}


def publish_experiment_update(
    experiment_id: str,
    *,
    project_id: str = "",
    kind: ExperimentStreamKind,
    ts_ms: int | None = None,
) -> None:
    """推送实验详情轻量失效通知；失败仅打 debug 日志，不阻断主链路。"""
    if kind not in _EXPERIMENT_KINDS:
        raise ValidationError(f"非法实验流事件类型: {kind}")
    canonical_exp = _canonical_uuid(experiment_id)
    if not canonical_exp:
        return
    canonical_proj = _canonical_uuid(project_id)
    try:
        plugin = _plugin()
        plugin.host_push_realtime_event(
            _experiment_stream_id(canonical_exp),
            "training.experiment.updated",
            {
                "experiment_id": canonical_exp,
                "project_id": canonical_proj,
                "kind": kind,
                "ts_ms": int(ts_ms) if ts_ms is not None else int(time.time() * 1000),
            },
        )
    except Exception as exc:
        Log.debug(
            f"[training-core/view-sse] 实验流推送跳过 experiment={canonical_exp} kind={kind} error={type(exc).__name__}"
        )


def publish_project_update(
    project_id: str,
    *,
    kind: ProjectStreamKind,
    list_kind: ProjectsListStreamKind | None = None,
    extra_user_ids: Iterable[int] = (),
    ts_ms: int | None = None,
) -> None:
    """推送项目详情流并向有权访问该项目的活跃用户列表流扇出通知。"""
    if kind not in _PROJECT_KINDS:
        raise ValidationError(f"非法项目流事件类型: {kind}")
    if list_kind is not None and list_kind not in _PROJECTS_LIST_KINDS:
        raise ValidationError(f"非法项目列表流事件类型: {list_kind}")
    canonical_proj = _canonical_uuid(project_id)
    if not canonical_proj:
        return
    now_ms = int(ts_ms) if ts_ms is not None else int(time.time() * 1000)
    try:
        plugin = _plugin()
    except Exception:
        return

    try:
        plugin.host_push_realtime_event(
            _project_stream_id(canonical_proj),
            "training.project.updated",
            {
                "project_id": canonical_proj,
                "kind": kind,
                "ts_ms": now_ms,
            },
        )
    except Exception as exc:
        Log.debug(
            f"[training-core/view-sse] 项目流推送跳过 project={canonical_proj} kind={kind} error={type(exc).__name__}"
        )

    effective_list_kind = list_kind
    if effective_list_kind is None:
        if kind in {"experiments", "jobs", "members", "deletion", "overview"}:
            effective_list_kind = kind
        elif kind == "settings":
            effective_list_kind = "project"
    if effective_list_kind is None:
        return

    subscribers = _active_list_subscribers()
    if not subscribers:
        return
    extra_set = {int(uid) for uid in extra_user_ids if isinstance(uid, int) and uid > 0}
    candidates = tuple(uid for uid, is_super in subscribers if not is_super and uid not in extra_set)
    try:
        members = ProjectAccessRepository(plugin.ctx.data).member_ids(canonical_proj, candidates) if candidates else set()
    except Exception as exc:
        Log.warning(f"[training-core/view-sse] 项目成员查询失败: {type(exc).__name__}")
        members = set()
    for uid, is_super in subscribers:
        try:
            allowed = is_super or uid in extra_set or uid in members
            if not allowed:
                continue
            plugin.host_push_realtime_event(
                _projects_list_stream_id(uid),
                "training.projects.updated",
                {
                    "project_id": canonical_proj,
                    "kind": effective_list_kind,
                    "ts_ms": now_ms,
                },
            )
        except Exception as exc:
            Log.debug(
                f"[training-core/view-sse] 列表流推送跳过 user={uid} project={canonical_proj} error={type(exc).__name__}"
            )


def publish_outbox_view_updates(
    event_type: str,
    payload: Mapping[str, object],
    *,
    project_id: str = "",
    aggregate_id: str = "",
    failure_count: int = 0,
    dead_lettered: bool = False,
) -> None:
    """将已提交的 Outbox 领域事件映射为实验详情、项目详情与项目列表 SSE 轻量通知。"""
    if event_type in TECHNICAL_EVENT_TYPES and failure_count == 0 and not dead_lettered:
        return

    try:
        from .queue_realtime_stream import publish_queue_outbox_update
        publish_queue_outbox_update(event_type, payload, project_id=project_id, aggregate_id=aggregate_id)
    except Exception as exc:
        Log.debug(f"[training-core/queue-sse] outbox invalidation skipped: {type(exc).__name__}")

    raw_project_id = _canonical_uuid(payload.get("project_id") or project_id)
    raw_experiment_id = _canonical_uuid(payload.get("experiment_id"))

    if event_type.startswith("training.job."):
        if not raw_experiment_id or not raw_project_id:
            raw_job_id = _canonical_uuid(payload.get("job_id") or aggregate_id)
            if raw_job_id:
                try:
                    job = JobQueryRepository(_plugin().ctx.data).get(raw_job_id)
                    if job is not None:
                        if not raw_experiment_id:
                            raw_experiment_id = _canonical_uuid(job.experiment_id)
                        if not raw_project_id:
                            raw_project_id = _canonical_uuid(job.project_id)
                except Exception:
                    pass
        if raw_experiment_id:
            publish_experiment_update(raw_experiment_id, project_id=raw_project_id, kind="jobs")
        if raw_project_id:
            publish_project_update(raw_project_id, kind="jobs", list_kind="jobs")
        return

    if event_type.startswith("training.experiment."):
        exp_id = raw_experiment_id or _canonical_uuid(aggregate_id)
        if exp_id:
            publish_experiment_update(exp_id, project_id=raw_project_id, kind="experiment")
        if raw_project_id:
            publish_project_update(raw_project_id, kind="experiments", list_kind="experiments")
        return

    if event_type.startswith("training.dataset."):
        if raw_project_id:
            publish_project_update(raw_project_id, kind="datasets", list_kind="overview")
        return

    if event_type.startswith(("training.envpreset.", "training.env.wheelhouse.")):
        if raw_project_id:
            publish_project_update(raw_project_id, kind="env_presets")
        return

    if event_type.startswith("training.tracking."):
        if raw_experiment_id:
            publish_experiment_update(raw_experiment_id, project_id=raw_project_id, kind="runs")
        return

    if event_type.startswith("training.report."):
        if raw_experiment_id:
            publish_experiment_update(raw_experiment_id, project_id=raw_project_id, kind="reports")
        return

    if event_type.startswith("training.code_repository.") or event_type.startswith("training.code_snapshot."):
        if raw_project_id:
            publish_project_update(raw_project_id, kind="code")
        return

    if event_type.startswith("training.project.member."):
        proj_id = raw_project_id or _canonical_uuid(aggregate_id)
        extra_uids: list[int] = []
        for field in ("member_user_id", "user_id", "target_user_id"):
            raw_uid = payload.get(field)
            if isinstance(raw_uid, int) and not isinstance(raw_uid, bool) and raw_uid > 0:
                extra_uids.append(raw_uid)
        if proj_id:
            publish_project_update(proj_id, kind="members", list_kind="members", extra_user_ids=tuple(extra_uids))
        return

    if event_type.startswith("training.project.deletion.") or event_type.startswith("training.project.delete"):
        proj_id = raw_project_id or _canonical_uuid(aggregate_id)
        extra_uids = []
        for field in ("actor_user_id", "owner_user_id", "requester_user_id"):
            raw_uid = payload.get(field)
            if isinstance(raw_uid, int) and not isinstance(raw_uid, bool) and raw_uid > 0:
                extra_uids.append(raw_uid)
        if proj_id:
            publish_project_update(proj_id, kind="deletion", list_kind="deletion", extra_user_ids=tuple(extra_uids))
        return

    if event_type.startswith("training.project."):
        proj_id = raw_project_id or _canonical_uuid(aggregate_id)
        if proj_id:
            publish_project_update(proj_id, kind="settings", list_kind="project")
        return


__all__ = [
    "authorize_experiment_telemetry_subscription",
    "authorize_project_telemetry_subscription",
    "authorize_projects_list_telemetry_subscription",
    "issue_experiment_telemetry_stream_ticket",
    "issue_project_telemetry_stream_ticket",
    "issue_projects_list_telemetry_stream_ticket",
    "publish_experiment_update",
    "publish_outbox_view_updates",
    "publish_project_update",
]
