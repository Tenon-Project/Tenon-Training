"""声明式调度器管理 API 用例。

该 facade 只负责权限、固定 DTO 投影和数据事务提交后的跨插件意图。
队列与 GPU 状态的所有读写都由 ``SchedulerDataRepository`` 完成，不能在此
模块中引入 ORM、缓存或通用表达式。
"""
from __future__ import annotations

from .pool_scope import pool_scope, project_pool_scope
from ...resource_pool_bindings import scoped_pool_slugs

from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any
import uuid

from src.plugin_sdk import (
    Log,
    PluginConflictError,
    PluginNotFoundError,
    PluginPermissionError,
    PluginValidationError,
    PluginUnavailableError,
)
from src.plugin_sdk.data import DataTransaction
from src.plugin_sdk.system.nodes import NodeDetail, NodeSummary

from ...dtos import SCHEDULER_INTERNAL_IDENTITY, SchedulerServiceActor
from ...exceptions import Conflict, NotFound, OptimisticLockConflict
from ..dtos import (
    ClusterCapacityDTO,
    GpuDeviceSpecDTO,
    GpuInventoryDTO,
    GpuInventoryDeviceDTO,
    GpuInventoryNodeDTO,
    GpuInventorySummaryDTO,
    GpuAllocationDTO,
    NodeCapacityDeviceDTO,
    NodeCapacityDTO,
    QueueEntryDTO,
    QueueSnapshotDTO,
    ResourcePoolDTO,
    ResourcePoolAssignmentOptionDTO,
    ResourcePoolDeviceDTO,
    SchedulerGpuDeviceOptionDTO,
    SchedulerNodeOptionDTO,
)
from ..repositories import (
    GpuAllocationProjection,
    GpuDeviceRecord,
    QueueCancellationResult,
    QueueEntryRecord,
    QueuePriorityAdjustmentResult,
    QueueRequeueResult,
    ResourcePoolManagementSnapshot,
    SchedulerDataRepository,
)
from ..guard_execution import QueueGuardExecution, queue_audit_content as _audit_content
from .allocation_v3 import is_gpu_allocatable_backend
from ._auth import (
    declare_scheduler_project_assignment_read,
    require_scheduler_admin,
    require_scheduler_capacity_read,
    require_scheduler_project_assignment_read,
    require_scheduler_read,
)


@require_scheduler_admin
def _require_admin(actor_context: Mapping[str, Any] | None = None) -> None:
    """复用调度器统一管理员权限契约。"""


@require_scheduler_read
def _require_read(actor_context: Mapping[str, Any] | None = None) -> None:
    """复用调度器统一读取权限契约。"""


@require_scheduler_capacity_read
def _require_capacity_read(actor_context: Mapping[str, Any] | None = None) -> None:
    """复用容量读取权限契约。"""


@require_scheduler_project_assignment_read
def _require_project_assignment_read(actor_context: Mapping[str, Any] | None = None) -> None:
    """复用 Core 项目资源池绑定摘要读取权限契约。"""


def _deny_visible_jobs(
    _actor_context: Mapping[str, Any],
    _job_ids: tuple[str, ...],
) -> tuple[str, ...]:
    """默认可见任务解析器：一律拒绝（未注入时保持最小可见性）。"""

    return ()


# Public execution phases are evidence from Core; these are not queue protocol states.
_QUEUE_USER_PHASES = frozenset({
    "queued", "scheduling", "initializing", "running", "finalizing",
    "artifact_collection_paused", "completed", "failed", "cancelled", "preempted",
})


def redact_queue_observer_item(item: Mapping[str, object]) -> dict[str, object]:
    """白名单化最小调度读取摘要：不含用户输入名称、命令、项目/实验标识、任务配置或原始失败消息。"""

    fields = ("entry_id", "job_id", "priority", "state", "attempts", "submitted_at_ts",
              "queue_position", "wait_seconds", "estimated_wait_seconds", "execution_phase", "compute_released")
    result = {key: item[key] for key in fields if key in item}
    result["can_open_job_detail"] = False
    request = item.get("gpu_request")
    if isinstance(request, Mapping):
        # Resource request summary is necessary to understand the scheduler, not training configuration.
        result["gpu_request"] = {key: request[key] for key in ("kind", "count", "vendor", "model")
                                 if key in request and type(request[key]) in {str, int}}
    reasons = {
        "queued": "排队等待资源", "scheduling": "正在分配计算资源",
        "initializing": "正在初始化运行环境", "running": "训练进程已启动",
        "finalizing": "训练进程已退出，正在收尾", "artifact_collection_paused": "产物收集暂停",
        "completed": "训练任务已完成", "failed": "训练任务已失败",
        "cancelled": "训练任务已取消", "preempted": "训练任务已被抢占",
    }
    result["unscheduled_reason"] = reasons.get(item.get("execution_phase"), "等待调度")
    if item.get("execution_phase") == "finalizing" and item.get("compute_released") is True:
        result["unscheduled_reason"] = "训练进程已退出，计算资源已释放，正在收尾"
    return result


def _unscheduled_reason(entry: QueueEntryRecord) -> str:
    """按队列条目状态与错误推导等待原因文案。"""

    if entry.state == "dispatched":
        return "已派发到 runner，等待启动确认"
    if entry.state == "allocating":
        return "正在分配 GPU 资源"
    if entry.state == "ready":
        return "资源已就绪，等待派发"
    if entry.state == "waiting" and entry.last_error.startswith("capacity:"):
        return entry.last_error.removeprefix("capacity:")
    if entry.state == "waiting" and entry.last_error.startswith("preparation:"):
        return entry.last_error.removeprefix("preparation:")
    if entry.attempts > 0 and entry.last_error:
        return f"重试中（第 {entry.attempts} 次）：{entry.last_error[:120]}"
    return "排队等待资源（按优先级 + 提交顺序）"


def _discard_event(_event_name: str, _payload: Mapping[str, object]) -> None:
    """未注入事件发布器时保持声明式 facade 无外部副作用。"""


def _discard_audit(
    _user_id: int | None,
    _action: str,
    _module: str,
    _content: str,
) -> None:
    """未注入审计写入器时保持声明式 facade 无外部副作用。"""


def _strict_dispatch_id(value: object) -> str:
    """校验派发标识：64 位小写十六进制 SHA-256。

    与 runner 侧缓存 key 的约束一致；不合法时无法定位缓存条目。

    Args:
        value: 待校验值。

    Returns:
        合法的小写十六进制串。

    Raises:
        ValueError: 长度或字符集不符合要求。
    """
    if type(value) is not str or len(value) != 64 or any(ch not in '0123456789abcdef' for ch in value):
        raise ValueError("dispatch_id 必须是 64 位小写十六进制")
    return value


def _strict_text(value: object, *, field_name: str, maximum: int = 128) -> str:
    """校验非空去空白 UTF-8 文本字段。"""

    if type(value) is not str or value != value.strip() or not value or len(value) > maximum:
        raise ValueError(f"{field_name} 无效")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(f"{field_name} 无效")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} 必须是有效 UTF-8") from exc
    if len(encoded) > maximum * 4:
        raise ValueError(f"{field_name} UTF-8 长度无效")
    return value


def _strict_optional_text(
    value: object,
    *,
    field_name: str,
    maximum: int,
    maximum_bytes: int,
) -> str:
    """校验可选文本字段（长度与字节上限）。"""

    if type(value) is not str or len(value) > maximum:
        raise ValueError(f"{field_name} 无效")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(f"{field_name} 包含控制字符")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} 必须是有效 UTF-8") from exc
    if len(encoded) > maximum_bytes:
        raise ValueError(f"{field_name} UTF-8 长度无效")
    return value


def _strict_int(value: object, *, field_name: str, minimum: int, maximum: int) -> int:
    """校验整数范围。"""

    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{field_name} 无效")
    return value


def _node_lookup_key(value: object) -> str:
    """归一化节点 UUID 查找键（去连字符小写）。"""

    return str(value or "").replace("-", "").strip().lower()


def _visible_job_ids(
    resolver: Callable[[Mapping[str, Any], tuple[str, ...]], tuple[str, ...]],
    actor: Mapping[str, Any],
    job_ids: tuple[str, ...],
) -> frozenset[str]:
    """校验权威可见任务集合，读取或协议失败时返回类型化服务错误。"""
    try:
        result = set()
        for start in range(0, len(job_ids), 500):
            batch = job_ids[start:start + 500]
            visible = resolver(actor, batch)
            if type(visible) is not tuple:
                raise ValueError("可见任务解析结果必须是元组")
            if any(type(job_id) is not str for job_id in visible):
                raise ValueError("可见任务解析结果类型无效")
            if len(visible) != len(set(visible)) or set(visible) - set(batch):
                raise ValueError("可见任务解析结果身份无效")
            result.update(visible)
        return frozenset(result)
    except Exception as exc:
        Log.warning(
            "解析队列可见任务失败",
            error_type=type(exc).__name__,
            requested_job_count=len(job_ids),
        )
        raise PluginUnavailableError('scheduler visibility service unavailable') from exc


def _training_core_visible_job_ids(
    call_training_core: Callable[..., object],
    actor_context: Mapping[str, Any],
    job_ids: tuple[str, ...],
) -> tuple[str, ...]:
    """经 Training Core 同时确认任务存在性与调用者项目可见性。"""

    if not job_ids:
        return ()
    visible = call_training_core(
        "training.job.filter_visible",
        actor_context=_identity_payload(actor_context),
        job_ids=list(job_ids),
    )
    if type(visible) not in {list, tuple}:
        raise TypeError("training.job.filter_visible 必须返回 list 或 tuple")
    return tuple(str(job_id) for job_id in visible)


def _queue_dto(entry: QueueEntryRecord) -> QueueEntryDTO:
    """投影队列条目为固定 DTO。"""

    return QueueEntryDTO(
        entry_id=entry.id,
        job_id=entry.job_id,
        priority=entry.priority,
        state=entry.state,
        attempts=entry.attempts,
        submitted_at_ts=int(entry.submitted_at.timestamp()),
        last_error=entry.last_error,
    )


def _normalize_node_uuid(value: object) -> str:
    """归一化节点 UUID 为公共标准格式。"""

    text = _strict_text(value, field_name="node_uuid", maximum=128)
    try:
        # NodePort 公布的是 ``str(UUID)``。使用同一标准格式作为 API
        # 边界，避免 catalog 的有连字符 UUID 在提交资源池时换成另一身份。
        return str(uuid.UUID(text))
    except ValueError:
        return text


def _trusted_actor(actor_context: object) -> dict[str, object]:
    """复制并验证宿主提供的 actor，拒绝请求 payload 冒充可信身份。

    所有信任失败统一抛出 ``PluginPermissionError``：跨插件边界后被映射为
    稳定的权限拒绝语义，原始校验细节不会泄露给调用方。
    """

    if not isinstance(actor_context, Mapping):
        raise PluginPermissionError("可信 actor_context 必须是映射")
    actor = dict(actor_context)
    user_id = actor.get("user_id")
    if type(user_id) is not int or user_id <= 0:
        raise PluginPermissionError("可信 actor_context user_id 无效")
    raw_permissions = actor.get("permissions", ())
    if type(raw_permissions) is not tuple or any(
        type(permission) is not str or not permission or len(permission) > 128
        for permission in raw_permissions
    ):
        raise PluginPermissionError("可信 actor_context permissions 无效")
    if len(raw_permissions) != len(set(raw_permissions)):
        raise PluginPermissionError("可信 actor_context permissions 重复")
    is_superuser = actor.get("is_superuser", False)
    if type(is_superuser) is not bool:
        raise PluginPermissionError("可信 actor_context is_superuser 无效")
    username = actor.get("username")
    if username is not None:
        try:
            username = _strict_optional_text(
                username,
                field_name="actor_context username",
                maximum=128,
                maximum_bytes=512,
            )
        except ValueError as exc:
            raise PluginPermissionError("可信 actor_context username 无效") from exc
    projected: dict[str, object] = {
        "user_id": user_id,
        "permissions": raw_permissions,
        "is_superuser": is_superuser,
    }
    if username is not None:
        projected["username"] = username
    return projected


def _identity_payload(actor_context: object) -> dict[str, object]:
    """把可信 actor 投影收敛为下游只认的身份字段。

    ``_trusted_actor`` 的投影附带 ``permissions``，那是本插件做权限判断用的
    本地事实；转发给其它插件时必须剥掉，否则对方严格的载荷校验会把整条
    调用判为非法身份。这里只保留纯身份字段，不做任何权限放宽。
    """
    actor = _trusted_actor(actor_context)
    payload: dict[str, object] = {
        "user_id": actor["user_id"],
        "is_superuser": actor["is_superuser"],
    }
    username = actor.get("username")
    if username is not None:
        payload["username"] = username
    service = actor.get("service_caller_plugin_id")
    if isinstance(service, str) and service:
        payload["service_caller_plugin_id"] = service
    return payload


def _read_actor(actor_context: object) -> dict[str, object]:
    """校验可信 actor 并施加读取权限。"""

    actor = _trusted_actor(actor_context)
    _require_read(actor)
    return actor


def _admin_actor(actor_context: object) -> dict[str, object]:
    """校验可信 actor 并施加管理员权限。"""

    actor = _trusted_actor(actor_context)
    _require_admin(actor)
    return actor


def _capacity_actor(actor_context: object) -> dict[str, object]:
    """校验可信 actor 并施加容量读取权限。"""

    actor = _trusted_actor(actor_context)
    _require_capacity_read(actor)
    return actor


def _scheduler_service_actor(actor: Mapping[str, object]) -> SchedulerServiceActor:
    """投影调度服务身份 DTO。"""

    return SchedulerServiceActor(
        user_id=int(actor["user_id"]),
        username=str(actor.get("username", "")),
    )


class SchedulerPluginApiV3:
    """API v2 调度管理写用例的显式依赖容器。"""

    __slots__ = (
        "_repository",
        "_call_training_core",
        "_call_runner",
        "_filter_visible_job_ids",
        "_publish_event",
        "_list_visible_nodes",
        "_count_nodes",
        "_get_node_detail",
        "_write_audit",
    )

    def __init__(
        self,
        repository: SchedulerDataRepository,
        *,
        call_training_core: Callable[..., object],
        call_runner: Callable[..., object] | None = None,
        list_visible_nodes: Callable[[], tuple[NodeSummary, ...]] | None = None,
        count_nodes: Callable[[tuple[str, ...]], int] | None = None,
        get_node_detail: Callable[[str], NodeDetail] | None = None,
        filter_visible_job_ids: Callable[[Mapping[str, Any], tuple[str, ...]], tuple[str, ...]] = _deny_visible_jobs,
        publish_event: Callable[[str, Mapping[str, object]], None] = _discard_event,
        write_audit: Callable[[int | None, str, str, str], None] = _discard_audit,
    ) -> None:
        """校验并保存显式依赖。"""

        if not isinstance(repository, SchedulerDataRepository):
            raise TypeError("repository 必须是 SchedulerDataRepository")
        if not callable(call_training_core):
            raise TypeError("call_training_core 必须可调用")
        if not callable(filter_visible_job_ids):
            raise TypeError("filter_visible_job_ids 必须可调用")
        if not callable(publish_event):
            raise TypeError("publish_event 必须可调用")
        if not callable(write_audit):
            raise TypeError("write_audit 必须可调用")
        if list_visible_nodes is not None and not callable(list_visible_nodes):
            raise TypeError("list_visible_nodes 必须可调用")
        if count_nodes is not None and not callable(count_nodes):
            raise TypeError("count_nodes 必须可调用")
        if get_node_detail is not None and not callable(get_node_detail):
            raise TypeError("get_node_detail 必须可调用")
        if call_runner is not None and not callable(call_runner):
            raise TypeError("call_runner 必须可调用")
        self._repository = repository
        self._call_training_core = call_training_core
        self._call_runner = call_runner
        self._filter_visible_job_ids = filter_visible_job_ids
        self._publish_event = publish_event
        self._list_visible_nodes = list_visible_nodes
        self._count_nodes = count_nodes
        self._get_node_detail = get_node_detail
        self._write_audit = write_audit

    def queue_snapshot(
        self,
        actor_context: Mapping[str, Any] | None,
    ) -> QueueSnapshotDTO:
        """返回与 V1 区分的基础队列分桶快照。"""

        actor = _read_actor(actor_context)
        entries = self._repository.list_management_queue_entries()
        visible_ids = _visible_job_ids(
            self._filter_visible_job_ids,
            actor,
            tuple(entry.job_id for entry in entries),
        )
        buckets: dict[str, list[QueueEntryDTO]] = {
            state: [] for state in ("waiting", "allocating", "ready", "dispatched")
        }
        for entry in entries:
            if entry.job_id in visible_ids:
                buckets[entry.state].append(_queue_dto(entry))
        return QueueSnapshotDTO(
            waiting=tuple(buckets["waiting"]),
            allocating=tuple(buckets["allocating"]),
            ready=tuple(buckets["ready"]),
            dispatched=tuple(buckets["dispatched"]),
            counts_by_state={state: len(items) for state, items in buckets.items()},
        )

    def list_queue(
        self,
        actor_context: Mapping[str, Any] | None,
        *, page=1, page_size=None, state=None,
    ) -> dict[str, object]:
        """列出队列明细（按可见任务过滤）。"""

        actor = _read_actor(actor_context)
        entries = self._repository.list_management_queue_entries()
        job_ids = tuple(entry.job_id for entry in entries)
        visible_job_ids = _visible_job_ids(self._filter_visible_job_ids, actor, job_ids)
        now = datetime.now(timezone.utc)
        waiting_count = sum(1 for entry in entries if entry.state == "waiting")
        estimated_wait = (
            max(60, waiting_count * 30)
            if waiting_count and self._repository.has_done_queue_entries()
            else None
        )
        queue_positions = {
            entry.job_id: index
            for index, entry in enumerate(
                (entry for entry in entries if entry.state == "waiting"),
                start=1,
            )
        }
        counts = dict.fromkeys(("waiting", "allocating", "ready", "dispatched"), 0)
        selected = []
        for entry in entries:
            if entry.job_id in visible_job_ids:
                counts[entry.state] += 1
                if state is None or state == entry.state:
                    selected.append(entry)
        total = len(selected)
        if page_size is not None:
            selected = selected[(page - 1) * page_size:page * page_size]
        job_metadata = self._queue_job_metadata(
            {entry.job_id: entry.state for entry in selected},
            actor_context=actor,
        )
        items = [
            self._queue_detail(
                entry,
                now=now,
                queue_position=queue_positions.get(entry.job_id),
                estimated_wait=estimated_wait,
                job_metadata=job_metadata.get(entry.job_id),
            )
            for entry in selected
        ]
        return {"items": items, "counts_by_state": counts, "total": total}

    def _queue_job_metadata(self, job_states, *, actor_context):
        metadata = {}
        job_ids = tuple(job_states)
        rows = {}
        for start in range(0, len(job_ids), 100):
            batch = job_ids[start:start + 100]
            try:
                result = self._call_training_core(
                    "training.queue.metadata", actor_context=_identity_payload(actor_context),
                    job_states={key: job_states[key] for key in batch},
                )
            except Exception as exc:
                Log.warning(f"队列任务摘要读取失败: {type(exc).__name__}")
                continue
            if isinstance(result, Mapping):
                rows.update({key: result.get(key) for key in batch})
        for job_id, raw_job in rows.items():
            if not isinstance(raw_job, Mapping) or raw_job.get("id") != job_id:
                continue
            item: dict[str, object] = {}
            # Only the current actor's successful Core read for this exact job
            # can confirm the resource ACL; scheduler.read alone is insufficient
            # to open the independently protected training job detail route.
            can_read_job = actor_context.get("is_superuser") is True or (
                "plugin.training-core.job.read" in actor_context.get("permissions", ())
            )
            if can_read_job and type(raw_job.get("id")) is str:
                try:
                    if uuid.UUID(raw_job["id"]) == uuid.UUID(job_id):
                        item["can_open_job_detail"] = True
                except ValueError:
                    pass
            phase = raw_job.get("execution_phase")
            if type(phase) is str and phase in _QUEUE_USER_PHASES:
                item["execution_phase"] = phase
                if phase in {"finalizing", "artifact_collection_paused"} and type(raw_job.get("compute_released")) is bool:
                    item["compute_released"] = raw_job["compute_released"]
            if item.get("can_open_job_detail") is True:
                job_name = raw_job.get("name")
                if type(job_name) is str and job_name.strip():
                    item["job_name"] = job_name.strip()
                entrypoint = raw_job.get("entrypoint")
                if type(entrypoint) is str and entrypoint.strip():
                    item["entrypoint"] = entrypoint.strip()
                project_id = raw_job.get("project_id")
                if type(project_id) is str and project_id:
                    item["project_id"] = project_id
                    project_name = raw_job.get("project_name")
                    if type(project_name) is str and project_name.strip():
                        item["project_name"] = project_name.strip()
                experiment_id = raw_job.get("experiment_id")
                if type(experiment_id) is str and experiment_id:
                    item["experiment_id"] = experiment_id
                    experiment_name = raw_job.get("experiment_name")
                    if type(experiment_name) is str and experiment_name.strip():
                        item["experiment_name"] = experiment_name.strip()
            gpu_request = raw_job.get("gpu_request_json", raw_job.get("gpu_request"))
            if isinstance(gpu_request, Mapping):
                # 仅返回调度选择器已声明的 GPU 约束，不把 env、Secret 或内部参数带入队列读模型。
                allowed_gpu_fields = ("kind", "count", "vendor", "model", "architecture", "memory_gb", "min_memory_gb")
                item["gpu_request"] = {
                    field: gpu_request[field]
                    for field in allowed_gpu_fields
                    if field in gpu_request
                }
            if item:
                metadata[job_id] = item
        return metadata

    def _queue_write(
        self, actor: Mapping[str, object], job_id: str, action: str,
        apply: Callable[[DataTransaction | None], dict[str, object]],
        execution: QueueGuardExecution | None,
    ) -> dict[str, object]:
        """执行队列写操作：审批执行或直写并落审计。"""

        user_id = int(actor["user_id"])
        if execution is not None:
            if execution.actor_user_id != user_id:
                raise PluginPermissionError("审批执行用户不匹配")
            result = self._repository.execute_guard_queue_action(
                job_id=job_id, action=action, execution=execution, apply=apply,
            )
        else:
            result = apply(None)
            self._write_audit(user_id, action, "TrainingScheduler", _audit_content(result))
        try:
            from ...services.queue_realtime_stream import publish_queue_job_updates
            publish_queue_job_updates((job_id,))
        except Exception:
            pass
        return result

    def adjust_queue_priority(
        self,
        actor_context: Mapping[str, Any] | None,
        *,
        job_id: str,
        priority: int,
        execution: QueueGuardExecution | None = None,
    ) -> dict[str, object]:
        """调整队列条目优先级（管理员）。"""

        actor = _admin_actor(actor_context)
        try:
            job_text = _strict_text(job_id, field_name="job_id")
            priority_value = _strict_int(
                priority,
                field_name="priority",
                minimum=-1_000,
                maximum=1_000,
            )
        except ValueError as exc:
            # 入参校验失败属于调用方错误，跨插件边界后必须保持 4xx 语义。
            raise PluginValidationError(str(exc)) from exc
        def apply(transaction: DataTransaction | None) -> dict[str, object]:
            """应用优先级变更并校验结果。"""

            try:
                raw_adjustment = self._repository.adjust_queue_entry_priority(
                    job_id=job_text, priority=priority_value, transaction=transaction,
                )
            except LookupError as exc:
                raise PluginNotFoundError(str(exc) or "队列条目不存在") from exc
            except ValueError as exc:
                raise PluginConflictError(
                    str(exc) or "队列条目状态不允许调整优先级", retryable=execution is None,
                ) from exc
            adjustment = QueuePriorityAdjustmentResult(
                previous_priority=raw_adjustment.previous_priority,
                entry=raw_adjustment.entry,
            )
            entry = adjustment.entry
            if entry.job_id != job_text or entry.priority != priority_value:
                raise ValueError("队列优先级更新结果无效")
            return {
                "job_id": entry.job_id,
                "previous_priority": adjustment.previous_priority,
                "new_priority": entry.priority,
            }

        return self._queue_write(
            actor, job_text, "scheduler.queue.adjust_priority", apply, execution,
        )

    def requeue_queue_entry(
        self,
        actor_context: Mapping[str, Any] | None,
        *,
        job_id: str,
        execution: QueueGuardExecution | None = None,
    ) -> dict[str, object]:
        """重入队队列条目并同步任务状态。"""

        actor = _admin_actor(actor_context)
        try:
            job_text = _strict_text(job_id, field_name="job_id")
        except ValueError as exc:
            raise PluginValidationError(str(exc)) from exc

        def sync_job(transaction: DataTransaction) -> None:
            """同一事务内把任务状态同步为 queued。"""

            self._call_training_core(
                "training.job.update_state",
                actor_context=_scheduler_service_actor(actor),
                job_id=job_text,
                new_state="queued",
                runner_exec_handle="",
                runner_kind="",
                assigned_node_uuids=(),
                assigned_gpu_alloc_ids=(),
                transaction=transaction,
            )

        def apply(transaction: DataTransaction | None) -> dict[str, object]:
            """应用重入队并返回释放结果。"""

            try:
                raw_result = self._repository.requeue_queue_entry(
                    job_id=job_text, sync_job=sync_job, transaction=transaction,
                )
            except (LookupError, NotFound) as exc:
                raise PluginNotFoundError(str(exc) or "队列条目不存在") from exc
            except (Conflict, ValueError) as exc:
                raise PluginConflictError(
                    str(exc) or "队列条目状态不允许重入队",
                    retryable=execution is None or isinstance(exc, OptimisticLockConflict),
                ) from exc
            result = QueueRequeueResult(
                job_id=raw_result.job_id,
                previous_state=raw_result.previous_state,
                entry=raw_result.entry,
                released_allocations=raw_result.released_allocations,
            )
            return {
                "job_id": result.entry.job_id,
                "previous_state": result.previous_state,
                "new_state": result.entry.state,
                "released_allocations": result.released_allocations,
                "training_core_state_sync_scheduled": True,
            }

        return self._queue_write(
            actor, job_text, "scheduler.queue.requeue", apply, execution,
        )

    def reset_job_dispatch(
        self,
        actor_context: Mapping[str, Any] | None,
        *,
        job_id: str,
        dispatch_id: str = "",
        runner_kind: str = "",
        requeue: bool = True,
    ) -> dict[str, object]:
        """清除 uncertain 派发缓存，让卡住的任务可以重新派发。

        ``uncertain`` 表示「上次派发可能已经启动了执行资源」，所以正常流程
        永久禁止自动重放。本方法提供管理员显式出口：先通知对应 runner 清除
        该 dispatch 的缓存状态，再可选地把队列条目重新入队。

        Args:
            actor_context: 调用者上下文（必须为调度管理员）。
            job_id: 任务 ID。
            dispatch_id: uncertain 记录里的派发标识（64 位十六进制）；为空时
                自动尝试从任务的 ``runner_exec_handle`` 解析。
            runner_kind: ``docker`` / ``venv``；为空时两个 runner 都尝试。
            requeue: 清除成功后是否立即重新入队。

        Returns:
            含 cleared / requeued / runner 清理结果的操作摘要。
        """
        actor = _admin_actor(actor_context)
        if type(runner_kind) is not str or runner_kind not in {"", "docker", "venv"}:
            raise PluginValidationError("runner_kind 无效")
        if type(requeue) is not bool:
            raise PluginValidationError("requeue 必须是布尔值")
        try:
            job_text = _strict_text(job_id, field_name="job_id")
            if dispatch_id == "":
                resolved_dispatch_id = ""
                try:
                    raw_job = self._call_training_core(
                        "training.job.get",
                        include_dataset_refs=False,
                        actor_context={"user_id": 0, "service_caller_plugin_id": "training-scheduler"},
                        job_id=job_text,
                    )
                except Exception:
                    raw_job = None
                if isinstance(raw_job, Mapping):
                    handle = str(raw_job.get("runner_exec_handle") or "").strip()
                    if handle.startswith("dispatch-"):
                        resolved_dispatch_id = handle[len("dispatch-"):]
                    if runner_kind == "":
                        candidate_kind = str(raw_job.get("runner_kind") or "").strip()
                        if candidate_kind in {"docker", "venv"}:
                            runner_kind = candidate_kind
                dispatch_text = _strict_dispatch_id(resolved_dispatch_id)
            else:
                dispatch_text = _strict_dispatch_id(dispatch_id)
        except ValueError as exc:
            raise PluginValidationError(str(exc)) from exc
        self._repository.require_dispatch_reset_safe(job_text,dispatch_text)
        self._write_audit(
            int(actor["user_id"]),
            "scheduler.queue.dispatch_reset",
            "TrainingScheduler",
            _audit_content({
                "phase": "requested", "job_id": job_text, "dispatch_id": dispatch_text,
                "runner_kind": runner_kind, "requeue": requeue,
            }),
        )
        runner_plugins = (
            [f"training-runner-{runner_kind}"] if runner_kind in {"docker", "venv"}
            else ["training-runner-docker", "training-runner-venv"]
        )
        cleared_by: list[str] = []
        for plugin_id in runner_plugins:
            if self._call_runner is None:
                break
            try:
                response = self._call_runner(
                    plugin_id,
                    "training.runner.dispatch.reset",
                    payload={
                        "job_id": job_text,
                        "dispatch_id": dispatch_text,
                        "actor_user_id": int(actor["user_id"]),
                    },
                )
            except PluginNotFoundError:
                continue
            except Exception as exc:  # noqa: BLE001 - 单个 runner 失败不应中断其它 runner 清理
                Log.warning(
                    f"[training-scheduler] runner dispatch reset failed "
                    f"plugin={plugin_id}: {type(exc).__name__}"
                )
                continue
            if isinstance(response, Mapping) and response.get("cleared"):
                cleared_by.append(plugin_id)

        requeue_result: dict[str, object] = {}
        # 只有真的清掉了缓存才重新入队：缓存没清时条目回到 waiting 会让调度器
        # 与仍然存活的 uncertain 执行二次派发，比卡住更糟。
        if requeue and cleared_by:
            try:
                requeue_result = self.requeue_queue_entry(actor_context, job_id=job_text)
            except (PluginNotFoundError, PluginConflictError) as exc:
                # 队列条目可能已结束或仍在派发中；重置缓存本身已经生效，
                # 把重新入队的失败原因带回给调用方，不吞掉。
                requeue_result = {"error": str(exc)}
        elif requeue:
            requeue_result = {"skipped": "dispatch_cache_not_found"}

        if cleared_by:
            try:
                from ...services.timeline import clear_dispatch_uncertain_diagnosis
                clear_dispatch_uncertain_diagnosis(job_text)
            except Exception:
                pass

        payload = {
            "job_id": job_text,
            "dispatch_id": dispatch_text,
            "cleared_by": cleared_by,
            "cleared": bool(cleared_by),
            "requeue": requeue_result,
        }
        self._write_audit(
            int(actor["user_id"]),
            "scheduler.queue.dispatch_reset",
            "TrainingScheduler",
            _audit_content({"phase": "result", **payload}),
        )
        return payload

    def cancel_queue_entry(
        self,
        actor_context: Mapping[str, Any] | None,
        *,
        job_id: str,
        execution: QueueGuardExecution | None = None,
    ) -> dict[str, object]:
        """取消队列条目并派发取消意图。"""

        actor = _admin_actor(actor_context)
        try:
            job_text = _strict_text(job_id, field_name="job_id")
        except ValueError as exc:
            raise PluginValidationError(str(exc)) from exc
        def apply(transaction: DataTransaction | None) -> dict[str, object]:
            """应用取消并派发跨插件意图。"""

            try:
                raw_cancellation = self._repository.cancel_queue_entry(
                    job_id=job_text, transaction=transaction,
                )
            except LookupError as exc:
                raise PluginNotFoundError(str(exc) or "队列条目不存在") from exc
            except ValueError as exc:
                raise PluginConflictError(
                    str(exc) or "队列条目状态不允许取消", retryable=execution is None,
                ) from exc
            cancellation = QueueCancellationResult(
                job_id=raw_cancellation.job_id,
                entry=raw_cancellation.entry,
                previous_state=raw_cancellation.previous_state,
                released_allocations=raw_cancellation.released_allocations,
                request_runner_cancellation_after_commit=(
                    raw_cancellation.request_runner_cancellation_after_commit
                ),
                settle_budget_after_commit=raw_cancellation.settle_budget_after_commit,
                already_done=raw_cancellation.already_done,
            )
            action = self._dispatch_cancel_intent(actor, cancellation, transaction=transaction)
            if cancellation.already_done:
                return {
                    "job_id": cancellation.entry.job_id,
                    "already_done": True,
                    "released_allocations": 0,
                    "training_core_action": action,
                }
            return {
                "job_id": cancellation.entry.job_id,
                "previous_state": cancellation.previous_state,
                "new_state": cancellation.entry.state,
                "released_allocations": cancellation.released_allocations,
                "training_core_action": action,
            }

        return self._queue_write(
            actor, job_text, "scheduler.queue.cancel", apply, execution,
        )

    def _dispatch_cancel_intent(
        self,
        actor_context: dict[str, Any],
        cancellation: QueueCancellationResult,
        *,
        transaction: DataTransaction | None = None,
    ) -> str:
        """提交后派发取消或结算意图到 training-core。"""

        service_actor = _scheduler_service_actor(actor_context)
        shared = {"transaction": transaction} if transaction is not None else {}
        if cancellation.request_runner_cancellation_after_commit:
            self._call_training_core(
                "training.job.cancel",
                actor_context=service_actor,
                job_id=cancellation.entry.job_id,
                **shared,
            )
            return "cancel_requested"
        if cancellation.settle_budget_after_commit:
            self._call_training_core(
                "training.budget.settle",
                actor_context=service_actor,
                job_id=cancellation.entry.job_id,
                actual_gpu_hours="0",
                outcome="cancelled",
                idempotency_token=f"queue-cancel:{cancellation.entry.job_id}",
                **shared,
            )
            return "settle_cancelled"
        return "none"

    def list_allocations(
        self,
        actor_context: Mapping[str, Any] | None,
        *,
        node_uuid: str | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> tuple[GpuAllocationDTO, ...]:
        """列出活跃分配，并通过固定设备关系返回 V1 DTO。"""

        _read_actor(actor_context)
        page = self._repository.list_active_gpu_allocation_page(
            node_uuid=node_uuid,
            limit=_strict_int(limit, field_name="limit", minimum=1, maximum=500),
            offset=_strict_int(offset, field_name="offset", minimum=0, maximum=1_000_000),
        )
        return tuple(self._allocation_dto(item) for item in page.items)

    def cluster_capacity(
        self,
        actor_context: Mapping[str, Any] | None,
        *,
        project_pool_slug: str | None = None,
        project_pool_slugs: tuple[str, ...] | list[str] | None = None,
        project_scoped: bool = False,
    ) -> ClusterCapacityDTO:
        """返回保留 capacity-read 权限边界的集群容量。"""

        _capacity_actor(actor_context)
        # 空串表示项目未配置默认资源池，此时必须回落到全局容量：按空 slug
        # 过滤会把所有节点都排除，表单会显示「可用 GPU 0/0 / 可用 CPU 节点 0」，
        # 普通用户因此无法提交任何任务。
        if project_pool_slugs is not None or project_pool_slug or project_scoped:
            return self._project_capacity(project_pool_slug or "", project_pool_slugs)
        snapshot = self._repository.cluster_capacity_snapshot()
        node_names = {}
        visible_keys: set[str] | None = None
        if self._list_visible_nodes is not None:
            raw_nodes = self._list_visible_nodes()
            if type(raw_nodes) not in {tuple, list}:
                raise TypeError("节点目录必须返回 list 或 tuple")
            visible_keys = {
                _node_lookup_key(node.node_id)
                for node in raw_nodes
                if _node_lookup_key(node.node_id)
            }
            node_names = {
                _node_lookup_key(node.node_id): str(node.name or "").strip()
                for node in raw_nodes
                if _node_lookup_key(node.node_id) and str(node.name or "").strip()
            }
        return ClusterCapacityDTO(
            total_gpus_by_vendor=dict(snapshot.total_gpus_by_vendor),
            free_gpus_by_vendor=dict(snapshot.free_gpus_by_vendor),
            by_node=tuple(
                NodeCapacityDTO(
                    node_uuid=item.node_uuid,
                    total_by_vendor=dict(item.total_by_vendor),
                    free_by_vendor=dict(item.free_by_vendor),
                    node_name=node_names.get(_node_lookup_key(item.node_uuid), ""),
                    devices=tuple(
                        NodeCapacityDeviceDTO(
                            vendor=device.vendor,
                            model=device.model,
                            memory_gb=device.total_memory_bytes / (1024 ** 3),
                            busy=device.busy,
                        )
                        for device in item.devices
                    ),
                )
                for item in snapshot.by_node
                if visible_keys is None or _node_lookup_key(item.node_uuid) in visible_keys
            ),
            cpu_nodes=self._online_node_count(()),
        )

    def _online_node_count(self, node_ids: tuple[str, ...]) -> int:
        """返回在线节点数。

        GPU 容量来自调度器自有的设备投影，口径是全集群；``cpu_nodes`` 必须
        与之保持一致，否则普通用户会看到「可用 GPU 1/1」但「可用 CPU 节点 0」，
        因为按人过滤的节点目录对他为空。数量来自宿主聚合计数端口，不返回
        节点身份，也不放大他本可读取的节点范围。
        """
        if self._count_nodes is None:
            return 0
        return max(0, int(self._count_nodes(node_ids)))

    def _project_capacity(self, pool_slug: str, pool_slugs=None) -> ClusterCapacityDTO:
        """按项目资源池作用域聚合集群容量。"""

        allowed = None
        slugs = scoped_pool_slugs(pool_slugs, pool_slug)
        scope = project_pool_scope(self._repository, slugs)
        if scope is not None:
            allowed = scope.nodes
            if not allowed:
                return ClusterCapacityDTO({}, {}, ())
            snapshot = self._repository.cluster_capacity_snapshot(allows=scope.allows)
        else:
            snapshot = self._repository.cluster_capacity_snapshot()
        inventory = {_node_lookup_key(item.node_uuid): item for item in snapshot.by_node}
        nodes = ()
        if self._list_visible_nodes is not None:
            nodes = self._list_visible_nodes()
        total_by_vendor: dict[str, int] = {}
        free_by_vendor: dict[str, int] = {}
        by_node: list[NodeCapacityDTO] = []
        usage = self._repository.node_compute_usage()
        for node in nodes:
            node_id = _node_lookup_key(node.node_id)
            if not node_id or node.status != "online" or (allowed is not None and node_id not in allowed):
                continue
            item = inventory.get(node_id)
            used = usage.get(node.node_id)
            total = dict(item.total_by_vendor) if item else {}
            free = dict(item.free_by_vendor) if item else {}
            for vendor, count in total.items():
                total_by_vendor[vendor] = total_by_vendor.get(vendor, 0) + count
            for vendor, count in free.items():
                free_by_vendor[vendor] = free_by_vendor.get(vendor, 0) + count
            by_node.append(NodeCapacityDTO(
                node_uuid=node.node_id,
                node_name=node.name,
                total_by_vendor=total,
                free_by_vendor=free,
                devices=tuple(
                    NodeCapacityDeviceDTO(
                        vendor=device.vendor,
                        model=device.model,
                        memory_gb=device.total_memory_bytes / (1024 ** 3),
                        busy=device.busy,
                    )
                    for device in (item.devices if item else ())
                ),
                cpu_model=node.cpu_model,
                cpu_architecture=node.architecture,
                cpu_count=node.cpu_count,
                memory_bytes=node.memory_bytes,
                free_cpu_count=max(0, node.cpu_count - (used.cpu_count if used else 0)),
                free_memory_bytes=max(0, node.memory_bytes - (used.memory_bytes if used else 0)),
            ))
        # CPU 容量跟着可见节点走：项目池里的节点若对调用者不可见，既不能出现在
        # by_node 里，也不能计入 cpu_nodes，否则等于用数量旁路可见性边界。
        return ClusterCapacityDTO(total_by_vendor, free_by_vendor, tuple(by_node), len(by_node))

    def project_pool_gpu_specs(
        self,
        actor_context: Mapping[str, Any] | None,
        *,
        pool_slug: str = "",
        pool_slugs: tuple[str, ...] | list[str] | None = None,
    ) -> tuple[GpuDeviceSpecDTO, ...]:
        """按服务身份读取项目作用域 GPU 设备规格摘要。

        数据边界与派发分配一致：池 slug 非空时取项目默认资源池的在线
        GPU 设备，未配置池时取全部在线设备（与派发载荷的节点边界同源）。
        与最终用户作用域的容量快照不同，本路径不查询节点可见性端口，
        因此 worker tick 等无最终用户身份的上下文可以调用；权限边界仍为
        ``training.scheduler.capacity.read``。只返回 (vendor, model, 显存)
        去重摘要，不暴露节点、设备 UUID 或容量明细。
        """
        _capacity_actor(actor_context)
        scope = project_pool_scope(self._repository, scoped_pool_slugs(pool_slugs, pool_slug))
        if scope is not None and not scope.nodes:
            return ()
        specs: dict[tuple[str, str], GpuDeviceSpecDTO] = {}
        for device in self._repository.list_online_gpu_devices():
            if scope is not None and not scope.allows(device.node_uuid, device.accelerator_id):
                continue
            # 与派发候选选择同口径：专用加速器栈（NPU 等）不参与 CUDA 语义。
            if not is_gpu_allocatable_backend(device.accelerator_backend):
                continue
            key = (device.vendor.casefold(), device.model.casefold())
            memory = device.total_memory_bytes / (1024 ** 3)
            if key not in specs or specs[key].memory_gb < memory:
                specs[key] = GpuDeviceSpecDTO(vendor=device.vendor, model=device.model, memory_gb=memory)
        return tuple(specs[key] for key in sorted(specs))

    def gpu_inventory(
        self,
        actor_context: Mapping[str, object] | None,
    ) -> GpuInventoryDTO:
        """组合节点、GPU、分配和 GPU 资源池 的只读库存快照。

        节点只来自宿主 ``nodes.visible.list``，GPU 只来自本插件自己的
        ``GpuDevice`` 投影，活跃占用只来自 ``GpuAllocation``。因此页面不会
        因为视觉稿样例而展示不存在的硬件，也不会把不可见节点的设备带出边界。
        """

        _read_actor(actor_context)
        raw_nodes = () if self._list_visible_nodes is None else self._list_visible_nodes()
        if type(raw_nodes) not in {tuple, list}:
            raise TypeError("节点目录必须返回 list 或 tuple")

        visible_nodes: list[NodeSummary] = []
        visible_ids: set[str] = set()
        for raw_node in raw_nodes:
            if type(raw_node) is not NodeSummary:
                raise TypeError("节点目录条目类型无效")
            node_id = _normalize_node_uuid(raw_node.node_id)
            if node_id in visible_ids:
                raise ValueError("节点目录包含重复节点")
            visible_ids.add(node_id)
            visible_nodes.append(raw_node)

        if not visible_nodes:
            # No authorized node can contribute anything to the inventory.
            return GpuInventoryDTO(
                nodes=(),
                summary=GpuInventorySummaryDTO(
                    node_count=0, gpu_total=0, gpu_idle=0, schedulable_node_count=0,
                ),
                last_sync_at=datetime.now(timezone.utc).isoformat(),
            )

        devices_by_node: dict[str, list[GpuDeviceRecord]] = {
            node_id: [] for node_id in visible_ids
        }
        for device in self._repository.list_gpu_devices(strict_online=True):
            if device.mig_enabled and device.mig_parent_id is None:
                continue
            node_id = _normalize_node_uuid(device.node_uuid)
            if node_id in devices_by_node:
                devices_by_node[node_id].append(device)

        allocations = self._repository.list_active_gpu_allocations()
        if len(allocations) > 500:
            raise ValueError("资源池 GPU 分配快照无效")
        active_device_ids = {allocation.gpu_device_id for allocation in allocations}
        pool_names_by_node: dict[str, set[str]] = {node_id: set() for node_id in visible_ids}
        pool_names_by_device: dict[tuple[str, str], set[str]] = {}
        for snapshot in self._repository.list_resource_pool_membership_snapshots(
            include_disabled=False,
        ):
            pool_name = snapshot.pool.name.strip() or snapshot.pool.slug.strip()
            if not pool_name or any(_normalize_node_uuid(row[0]) not in visible_ids for row in (*snapshot.node_members, *snapshot.device_members)):
                continue
            for node_uuid, _note, *mode in snapshot.node_members:
                node_id = _normalize_node_uuid(node_uuid)
                if node_id in pool_names_by_node:
                    pool_names_by_node[node_id].add(pool_name)
            for node_uuid, accelerator_id, _note in snapshot.device_members:
                node_id = _normalize_node_uuid(node_uuid)
                if node_id in visible_ids:
                    pool_names_by_device.setdefault((node_id, accelerator_id), set()).add(pool_name)

        usage = self._repository.node_compute_usage()
        inventory_nodes: list[GpuInventoryNodeDTO] = []
        for raw_node in sorted(visible_nodes, key=lambda item: (item.name.casefold(), item.node_id)):
            node_id = _normalize_node_uuid(raw_node.node_id)
            node_devices = devices_by_node[node_id]
            groups: dict[tuple[str, str, int], list[GpuDeviceRecord]] = {}
            for device in node_devices:
                groups.setdefault(
                    (device.vendor.strip(), device.model.strip(), device.total_memory_bytes),
                    [],
                ).append(device)
            device_dtos: list[GpuInventoryDeviceDTO] = []
            idle_gpus = 0
            for (vendor, model, memory_bytes), group in sorted(
                groups.items(),
                key=lambda item: (item[0][0].casefold(), item[0][1].casefold(), item[0][2]),
            ):
                idle_count = sum(
                    1
                    for device in group
                    if device.state == "online" and device.id not in active_device_ids
                )
                idle_gpus += idle_count
                device_dtos.append(GpuInventoryDeviceDTO(
                    vendor=vendor,
                    model=model,
                    memory_gb=memory_bytes / (1024 ** 3),
                    total_count=len(group),
                    idle_count=idle_count,
                ))

            pool_names = set(pool_names_by_node[node_id])
            for device in node_devices:
                pool_names.update(pool_names_by_device.get((node_id, device.accelerator_id), ()))
            status = raw_node.status.strip().lower() or "unknown"
            total_gpus = len(node_devices)
            schedulable = status == "online" and idle_gpus > 0
            if schedulable:
                scheduling_reason = "schedulable"
            elif status != "online":
                scheduling_reason = "node_offline"
            elif total_gpus == 0:
                scheduling_reason = "no_gpu"
            else:
                scheduling_reason = "no_idle_gpu"

            last_heartbeat: str | None = None
            if self._get_node_detail is not None:
                try:
                    detail = self._get_node_detail(node_id)
                    if type(detail) is NodeDetail and _normalize_node_uuid(detail.node_id) == node_id and detail.last_heartbeat.strip():
                        last_heartbeat = detail.last_heartbeat.strip()
                except Exception:
                    # 心跳是辅助展示字段；节点列表和 GPU 库存仍然可用。
                    last_heartbeat = None

            available = self._hardware(raw_node, usage)
            inventory_nodes.append(GpuInventoryNodeDTO(
                cpu_model=raw_node.cpu_model, architecture=raw_node.architecture,
                cpu_count=raw_node.cpu_count, memory_bytes=raw_node.memory_bytes,
                storage_total_bytes=raw_node.storage_total_bytes, storage_free_bytes=raw_node.storage_free_bytes,
                free_cpu_count=available["free_cpu_count"], free_memory_bytes=available["free_memory_bytes"],
                free_storage_bytes=available["free_storage_bytes"],
                node_id=node_id,
                name=raw_node.name.strip(),
                status=status,
                devices=tuple(device_dtos),
                total_gpus=total_gpus,
                idle_gpus=idle_gpus,
                schedulable=schedulable,
                scheduling_reason=scheduling_reason,
                resource_pools=tuple(sorted(pool_names, key=str.casefold)),
                last_heartbeat=last_heartbeat,
            ))

        return GpuInventoryDTO(
            nodes=tuple(inventory_nodes),
            summary=GpuInventorySummaryDTO(
                **self._totals(visible_nodes, usage),
                node_count=len(inventory_nodes),
                gpu_total=sum(item.total_gpus for item in inventory_nodes),
                gpu_idle=sum(item.idle_gpus for item in inventory_nodes),
                schedulable_node_count=sum(1 for item in inventory_nodes if item.schedulable),
            ),
            last_sync_at=datetime.now(timezone.utc).isoformat(),
        )

    def upsert_resource_pool(
        self,
        actor_context: Mapping[str, Any] | None,
        *,
        slug: str,
        name: str,
        description: str = "",
        enabled: bool = True,
        node_uuids: object = (),
        cpu_node_uuids: object = (),
        devices: object = (),
    ) -> ResourcePoolDTO:
        """原子更新资源池及成员，并返回 V1 冻结 DTO。"""

        actor = _admin_actor(actor_context)
        slug_text = _strict_text(slug, field_name="slug", maximum=64)
        if not all(
            "a" <= character <= "z"
            or "A" <= character <= "Z"
            or "0" <= character <= "9"
            or character in {"_", "-"}
            for character in slug_text
        ):
            raise ValueError("slug 无效")
        name_text = _strict_text(name, field_name="name", maximum=128)
        description_text = _strict_optional_text(
            description,
            field_name="description",
            maximum=4_096,
            maximum_bytes=12_000,
        )
        if type(enabled) is not bool:
            raise ValueError("enabled 必须是布尔值")
        node_members = self._parse_node_members(node_uuids) + tuple(
            (node, note, False) for node, note in self._parse_node_members(cpu_node_uuids)
        )
        device_members = self._parse_device_members(devices)
        if {row[0] for row in node_members}.intersection(row[0] for row in device_members):
            raise ValueError("同一节点不能重复选择整机和单卡")
        if not node_members and not device_members:
            raise ValueError("资源池至少需要一个成员")
        visible_nodes, visible_devices = self._visible_gpu_catalog()
        self._assert_resource_pool_members_authorized(
            node_members,
            device_members,
            visible_node_ids={node.node_id for node in visible_nodes},
            visible_devices=visible_devices,
        )
        existing = self._resource_pool_snapshot(slug_text)
        if existing is not None:
            self._assert_resource_pool_members_authorized(
                existing.node_members,
                existing.device_members,
                visible_node_ids={node.node_id for node in visible_nodes},
                visible_devices=visible_devices,
            )
        user_id = actor.get("user_id")
        if type(user_id) is not int or user_id <= 0:
            raise ValueError("actor user_id 无效")
        snapshot = self._repository.upsert_resource_pool_with_members(
            slug=slug_text,
            name=name_text,
            description=description_text,
            enabled=enabled,
            node_members=node_members,
            device_members=device_members,
            node_architectures={node.node_id: node.architecture for node in visible_nodes},
            created_by_user_id=user_id,
            expected_pool=(existing.pool.id, existing.pool.version) if existing is not None else None,
        )
        return self._pool_dto(snapshot, visible_nodes, self._repository.node_compute_usage())

    def list_resource_pools(
        self,
        actor_context: Mapping[str, Any] | None,
        *,
        include_disabled: bool = False,
    ) -> tuple[ResourcePoolDTO, ...]:
        """列出资源池管理快照。"""

        _read_actor(actor_context)
        if type(include_disabled) is not bool:
            raise ValueError("include_disabled 必须是布尔值")
        visible_nodes, visible_devices = self._visible_gpu_catalog()
        visible_node_ids = {node.node_id for node in visible_nodes}
        usage = self._repository.node_compute_usage()
        return tuple(
            self._pool_dto(snapshot, visible_nodes, usage)
            for snapshot in self._repository.list_resource_pool_management_snapshots(
                include_disabled=include_disabled,
            )
            if self._resource_pool_members_are_visible(
                snapshot,
                visible_node_ids=visible_node_ids,
                visible_devices=visible_devices,
            )
        )

    @declare_scheduler_project_assignment_read
    def list_resource_pool_assignment_options(
        self,
        actor_context: Mapping[str, Any] | None,
        *,
        include_disabled: bool = False,
    ) -> tuple[ResourcePoolAssignmentOptionDTO, ...]:
        """返回项目绑定所需的最小资源池摘要，不泄露节点或 GPU 成员。"""

        _require_project_assignment_read(actor_context)
        if type(include_disabled) is not bool:
            raise ValueError("include_disabled 必须是布尔值")
        nodes, devices = self._visible_gpu_catalog()
        visible_ids = {node.node_id for node in nodes}
        return tuple(
            ResourcePoolAssignmentOptionDTO(
                slug=snapshot.pool.slug,
                name=snapshot.pool.name,
                enabled=snapshot.pool.enabled,
                accelerator_backend=snapshot.pool.accelerator_backend,
                vendor=snapshot.pool.vendor,
                cpu_architecture=snapshot.pool.cpu_architecture,
                has_gpu_members=bool(snapshot.device_members or any(row[2:] != (False,) for row in snapshot.node_members)),
            )
            for snapshot in self._repository.list_resource_pool_management_snapshots(
                include_disabled=include_disabled,
            )
            if (include_disabled or snapshot.pool.enabled) and self._resource_pool_members_are_visible(
                snapshot, visible_node_ids=visible_ids, visible_devices=devices,
            )
        )

    def resource_pool_catalog(
        self,
        actor_context: Mapping[str, Any] | None,
    ) -> dict[str, tuple[SchedulerNodeOptionDTO, ...] | tuple[SchedulerGpuDeviceOptionDTO, ...]]:
        """返回已授权节点及其 GPU 清单，供管理页选择而不暴露输入 UUID。"""

        _read_actor(actor_context)
        nodes, devices = self._visible_gpu_catalog()
        return {
            "nodes": nodes,
            "devices": tuple(
                SchedulerGpuDeviceOptionDTO(
                    accelerator_backend=device.accelerator_backend, architecture=device.architecture,
                    generation=device.generation, sdk_family=device.sdk_family,
                    node_id=_normalize_node_uuid(device.node_uuid),
                    accelerator_id=device.accelerator_id,
                    vendor=device.vendor,
                    model=device.model,
                    total_memory_bytes=device.total_memory_bytes,
                    state=device.state,
                )
                for device in devices
            ),
        }

    def _visible_gpu_catalog(
        self,
    ) -> tuple[tuple[SchedulerNodeOptionDTO, ...], tuple[GpuDeviceRecord, ...]]:
        """返回当前授权范围内的节点与 GPU 设备目录。"""

        raw_nodes = () if self._list_visible_nodes is None else self._list_visible_nodes()
        if type(raw_nodes) not in {tuple, list}:
            raise TypeError("节点目录必须返回 list 或 tuple")

        nodes: list[SchedulerNodeOptionDTO] = []
        node_ids: set[str] = set()
        for raw_node in raw_nodes:
            if type(raw_node) is not NodeSummary:
                raise TypeError("节点目录条目类型无效")
            node_id = _normalize_node_uuid(raw_node.node_id)
            if node_id in node_ids:
                raise ValueError("节点目录包含重复节点")
            node_ids.add(node_id)
            nodes.append(SchedulerNodeOptionDTO(
                cpu_model=raw_node.cpu_model, architecture=raw_node.architecture,
                cpu_count=raw_node.cpu_count, memory_bytes=raw_node.memory_bytes,
                storage_total_bytes=raw_node.storage_total_bytes, storage_free_bytes=raw_node.storage_free_bytes,
                node_id=node_id,
                name=_strict_optional_text(
                    raw_node.name,
                    field_name="node name",
                    maximum=128,
                    maximum_bytes=512,
                ),
                status=_strict_optional_text(
                    raw_node.status,
                    field_name="node status",
                    maximum=32,
                    maximum_bytes=128,
                ),
            ))

        devices = tuple(
            device
            for device in self._repository.list_gpu_devices()
            if _normalize_node_uuid(device.node_uuid) in node_ids
            and self._is_eligible_pool_device(device)
        )
        return tuple(nodes), devices

    @staticmethod
    def _is_eligible_pool_device(device: GpuDeviceRecord) -> bool:
        """判断设备是否参与资源池（排除 MIG 父卡）。"""

        return not (device.mig_enabled and device.mig_parent_id is None)

    @staticmethod
    def _assert_resource_pool_members_authorized(
        node_members: tuple[tuple[str, str], ...],
        device_members: tuple[tuple[str, str, str], ...],
        *,
        visible_node_ids: set[str],
        visible_devices: tuple[GpuDeviceRecord, ...],
    ) -> None:
        """校验资源池成员节点与设备均在授权范围内。"""

        requested_node_ids = {
            *(_normalize_node_uuid(node_uuid) for node_uuid, _note, *mode in node_members),
            *(
                _normalize_node_uuid(node_uuid)
                for node_uuid, _accelerator_id, _note in device_members
            ),
        }
        hidden_node_ids = requested_node_ids - visible_node_ids
        if hidden_node_ids:
            raise PluginPermissionError("资源池成员节点不在当前授权范围")
        device_pairs = {
            (_normalize_node_uuid(device.node_uuid), device.accelerator_id)
            for device in visible_devices
        }
        nodes_with_devices = {node_uuid for node_uuid, _accelerator_id in device_pairs}
        empty_node_members = {
            node_uuid
            for node_uuid, _note, *mode in node_members
            if mode != [False] and _normalize_node_uuid(node_uuid) not in nodes_with_devices
        }
        if empty_node_members:
            raise ValueError("资源池节点成员未发现真实 GPU 设备")
        unknown_device_members = {
            (node_uuid, accelerator_id)
            for node_uuid, accelerator_id, _note in device_members
            if (_normalize_node_uuid(node_uuid), accelerator_id) not in device_pairs
        }
        if unknown_device_members:
            raise ValueError("资源池设备成员不存在或不属于指定节点")

    def _resource_pool_snapshot(self, slug: str) -> ResourcePoolManagementSnapshot | None:
        """按 slug 查找资源池管理快照。"""

        return next(
            (
                snapshot
                for snapshot in self._repository.list_resource_pool_management_snapshots(
                    include_disabled=True,
                )
                if snapshot.pool.slug == slug
            ),
            None,
        )

    @classmethod
    def _resource_pool_members_are_visible(
        cls,
        snapshot: ResourcePoolManagementSnapshot,
        *,
        visible_node_ids: set[str],
        visible_devices: tuple[GpuDeviceRecord, ...],
    ) -> bool:
        """判断资源池成员是否全部可见（不抛错版）。"""

        try:
            cls._assert_resource_pool_members_authorized(
                snapshot.node_members,
                snapshot.device_members,
                visible_node_ids=visible_node_ids,
                visible_devices=visible_devices,
            )
        except (PluginPermissionError, ValueError):
            return False
        return True

    def _assert_resource_pool_visible(
        self,
        slug: str,
        *,
        visible_node_ids: set[str],
        visible_devices: tuple[GpuDeviceRecord, ...],
    ) -> ResourcePoolManagementSnapshot | None:
        """断言资源池存在且成员可见，返回快照。"""

        snapshot = self._resource_pool_snapshot(slug)
        if snapshot is None:
            return None
        self._assert_resource_pool_members_authorized(
            snapshot.node_members,
            snapshot.device_members,
            visible_node_ids=visible_node_ids,
            visible_devices=visible_devices,
        )
        return snapshot

    def delete_resource_pool(
        self,
        actor_context: Mapping[str, Any] | None,
        *,
        slug: str,
    ) -> bool:
        """删除命名资源池及其成员。"""

        _admin_actor(actor_context)
        slug_text = _strict_text(slug, field_name="slug", maximum=64)
        visible_nodes, visible_devices = self._visible_gpu_catalog()
        existing = self._assert_resource_pool_visible(
            slug_text,
            visible_node_ids={node.node_id for node in visible_nodes},
            visible_devices=visible_devices,
        )
        return self._repository.delete_resource_pool_by_slug(
            slug_text,
            expected_pool=(existing.pool.id, existing.pool.version) if existing is not None else None,
        )

    def resource_pool_capacity(
        self,
        actor_context: Mapping[str, Any] | None,
        *,
        slug: str | None = None,
    ) -> dict[str, object] | None:
        """返回一个资源池或全部启用资源池的容量。"""

        _read_actor(actor_context)
        slug_text = None if slug is None else _strict_text(slug, field_name="slug", maximum=64)
        visible_nodes, visible_devices = self._visible_gpu_catalog()
        visible_node_ids = {node.node_id for node in visible_nodes}
        if slug_text is not None:
            snapshot = self._assert_resource_pool_visible(
                slug_text,
                visible_node_ids=visible_node_ids,
                visible_devices=visible_devices,
            )
            visible = (snapshot,) if snapshot is not None else ()
        else:
            visible = tuple(
                snapshot
                for snapshot in self._repository.list_resource_pool_management_snapshots(
                    include_disabled=False,
                )
                if self._resource_pool_members_are_visible(
                    snapshot,
                    visible_node_ids=visible_node_ids,
                    visible_devices=visible_devices,
                )
            )
        records = self._repository.list_resource_pool_capacities(
            slug=slug_text,
            include_disabled=False,
            snapshots=visible,
        )
        usage = self._repository.node_compute_usage()
        capacities = {snap.pool.slug: self._pool_capacity(snap, visible_nodes, usage) for snap in visible}
        items = [
            {
                **capacities[item.slug],
                "slug": item.slug,
                "name": item.name,
                "enabled": item.enabled,
                "total_capacity": item.total_capacity,
                "idle_capacity": item.idle_capacity,
                "active_allocations": item.active_allocations,
            }
            for item in records
        ]
        if slug_text is not None:
            return items[0] if items else None
        return {"items": items, "total": len(items)}

    def list_resource_pool_allocations(
        self,
        actor_context: Mapping[str, Any] | None,
        *,
        slug: str,
        limit: int = 200,
        offset: int = 0,
    ) -> dict[str, object]:
        """返回资源池成员并集内的活跃分配页。"""

        _read_actor(actor_context)
        slug_text = _strict_text(slug, field_name="slug", maximum=64)
        visible_nodes, visible_devices = self._visible_gpu_catalog()
        self._assert_resource_pool_visible(
            slug_text,
            visible_node_ids={node.node_id for node in visible_nodes},
            visible_devices=visible_devices,
        )
        page = self._repository.list_resource_pool_allocation_page(
            slug=slug_text,
            limit=_strict_int(limit, field_name="limit", minimum=1, maximum=500),
            offset=_strict_int(offset, field_name="offset", minimum=0, maximum=1_000_000),
        )
        return {
            "items": [
                {
                    "id": item.allocation.id,
                    "job_id": item.allocation.job_id or None,
                    "node_uuid": item.device.node_uuid,
                    "accelerator_id": item.device.accelerator_id,
                    "vendor": item.device.vendor,
                    "state": item.allocation.state,
                    "reserved_at": item.reserved_at.isoformat(),
                }
                for item in page.items
            ],
            "total": page.total,
        }

    def set_gpu_device_state(
        self,
        actor_context: Mapping[str, Any] | None,
        *,
        node_uuid: str,
        accelerator_id: str | None,
        state: str,
    ) -> dict[str, object]:
        """提交 GPU 状态后解析任务项目并发布状态事件。"""

        _admin_actor(actor_context)
        node_text = _normalize_node_uuid(node_uuid)
        accelerator_text = (
            None
            if accelerator_id is None
            else _strict_text(accelerator_id, field_name="accelerator_id", maximum=128)
        )
        if type(state) is not str or state not in {"drain", "online", "offline"}:
            raise ValueError("state 无效")
        visible_nodes, visible_devices = self._visible_gpu_catalog()
        visible_node_ids = {node.node_id for node in visible_nodes}
        if node_text not in visible_node_ids:
            raise PluginPermissionError("GPU 设备节点不在当前授权范围")
        device_pairs = {
            (_normalize_node_uuid(device.node_uuid), device.accelerator_id)
            for device in visible_devices
        }
        if accelerator_text is None:
            if not any(device_node_id == node_text for device_node_id, _device_id in device_pairs):
                raise ValueError("节点未发现真实 GPU 设备")
        elif (node_text, accelerator_text) not in device_pairs:
            raise ValueError("GPU 设备不存在或不属于指定节点")
        # 仓储的状态更新按存储中的 node_uuid 精确过滤；通过可见目录把公共
        # UUID 投影回已验证的真实设备节点，兼容历史无连字符存量。
        target_node_uuids = {
            device.node_uuid
            for device in visible_devices
            if _normalize_node_uuid(device.node_uuid) == node_text
            and (
                accelerator_text is None
                or device.accelerator_id == accelerator_text
            )
        }
        if len(target_node_uuids) != 1:
            raise ValueError("GPU 设备节点身份不唯一")
        batch = self._repository.set_gpu_devices_state(
            node_uuid=next(iter(target_node_uuids)),
            accelerator_id=accelerator_text,
            state=state,
        )
        scope = "device" if accelerator_text is not None else "node"
        active = tuple(dict.fromkeys(key for change in batch.changes for key in change.active_job_ids))
        projects = {}
        for start in range(0, len(active), 100):
            try:
                result = self._call_training_core("training.queue.projects", job_ids=active[start:start + 100])
                if isinstance(result, Mapping):
                    projects.update(result)
            except Exception as exc:
                Log.warning(f"设备事件项目读取失败: {type(exc).__name__}")
        for change in batch.changes:
            job_ids = change.active_job_ids or ("",)
            for job_id in job_ids:
                project_id = projects.get(job_id, "")
                payload = {
                    "node_uuid": node_text,
                    "accelerator_id": change.device.accelerator_id,
                    "gpu_device_id": change.device.id,
                    "previous_state": change.previous_state,
                    "state": batch.state,
                    "job_id": job_id,
                    "scope": scope,
                    "project_id": project_id,
                }
                try:
                    self._publish_event("training.scheduler.gpu_device.state_changed", payload)
                except Exception:
                    continue
        return {
            "node_uuid": node_text,
            "accelerator_id": batch.accelerator_id,
            "state": batch.state,
            "affected": len(batch.changes),
        }

    @staticmethod
    def _allocation_dto(item: GpuAllocationProjection) -> GpuAllocationDTO:
        """投影活跃分配为固定 DTO。"""

        return GpuAllocationDTO(
            allocation_id=item.allocation.id,
            job_id=item.allocation.job_id,
            node_uuid=item.device.node_uuid,
            gpu_device_id=item.device.id,
            accelerator_id=item.device.accelerator_id,
            vendor=item.device.vendor,
            mig_slice_id=item.allocation.mig_slice_id,
            state=item.allocation.state,
            reserved_at_ts=int(item.reserved_at.timestamp()),
            released_at_ts=(
                int(item.allocation.released_at.timestamp())
                if item.allocation.released_at is not None
                else None
            ),
        )

    @staticmethod
    def _parse_node_members(raw: object) -> tuple[tuple[str, str], ...]:
        """解析并校验节点成员列表。"""

        if type(raw) not in {tuple, list} or len(raw) > 500:
            raise ValueError("node_uuids 无效")
        members = tuple((_normalize_node_uuid(value), "") for value in raw)
        if len({node_uuid for node_uuid, _note in members}) != len(members):
            raise ValueError("node_uuids 不能重复")
        return members

    @staticmethod
    def _parse_device_members(raw: object) -> tuple[tuple[str, str, str], ...]:
        """解析并校验设备成员列表。"""

        if type(raw) not in {tuple, list} or len(raw) > 500:
            raise ValueError("devices 无效")
        members: list[tuple[str, str, str]] = []
        for item in raw:
            if type(item) is not dict or set(item) - {"node_uuid", "accelerator_id", "note"}:
                raise ValueError("devices 成员无效")
            node_uuid = _normalize_node_uuid(item.get("node_uuid"))
            accelerator = _strict_text(
                item.get("accelerator_id"),
                field_name="accelerator_id",
                maximum=128,
            )
            note = item.get("note", "")
            note_text = _strict_optional_text(
                note,
                field_name="device note",
                maximum=255,
                maximum_bytes=1_000,
            )
            members.append((node_uuid, accelerator, note_text))
        identities = tuple((node_uuid, accelerator) for node_uuid, accelerator, _note in members)
        if len(set(identities)) != len(identities):
            raise ValueError("devices 不能重复")
        return tuple(members)

    @staticmethod
    def _hardware(node, usage):
        used = usage.get(node.node_id)
        return {
            "total_cpu_count": node.cpu_count, "total_memory_bytes": node.memory_bytes,
            "total_storage_bytes": node.storage_total_bytes,
            "free_cpu_count": max(0, node.cpu_count - (used.cpu_count if used else 0)),
            "free_memory_bytes": max(0, node.memory_bytes - (used.memory_bytes if used else 0)),
            "free_storage_bytes": min(node.storage_free_bytes, max(0, node.storage_total_bytes - (used.storage_bytes if used else 0))),
        }

    @classmethod
    def _totals(cls, nodes, usage):
        result = {}
        for node in nodes:
            for key, value in cls._hardware(node, usage).items():
                result[key] = result.get(key, 0) + value
        return result

    @classmethod
    def _pool_capacity(cls, snapshot, nodes, usage):
        ids = {_normalize_node_uuid(row[0]) for row in (*snapshot.node_members, *snapshot.device_members)}
        return dict(cls._totals((n for n in nodes if n.node_id in ids), usage),
                    cpu_architecture=snapshot.pool.cpu_architecture,
                    has_gpu_members=bool(snapshot.device_members or any(row[2:] != (False,) for row in snapshot.node_members)))

    @classmethod
    def _pool_dto(cls, snapshot: ResourcePoolManagementSnapshot, nodes, usage) -> ResourcePoolDTO:
        """投影资源池快照为固定 DTO。"""

        pool = snapshot.pool
        return ResourcePoolDTO(
            **cls._pool_capacity(snapshot, nodes, usage),
            cpu_node_uuids=tuple(_normalize_node_uuid(n) for n, _, *mode in snapshot.node_members if mode == [False]),
            pool_id=pool.id,
            slug=pool.slug,
            name=pool.name,
            description=pool.description,
            enabled=pool.enabled,
            accelerator_backend=pool.accelerator_backend,
            vendor=pool.vendor,
            architecture=pool.architecture,
            generation=pool.generation,
            sdk_family=pool.sdk_family,
            min_sdk_version=pool.min_sdk_version,
            min_compute_capability=pool.min_compute_capability,
            sdk_versions=snapshot.sdk_versions,
            compute_capabilities=snapshot.compute_capabilities,
            max_gpus_per_node=snapshot.max_gpus_per_node,
            node_uuids=tuple(
                _normalize_node_uuid(node_uuid)
                for node_uuid, _note, *mode in snapshot.node_members if mode != [False]
            ),
            devices=tuple(
                ResourcePoolDeviceDTO(
                    node_uuid=_normalize_node_uuid(node_uuid),
                    accelerator_id=accelerator_id,
                )
                for node_uuid, accelerator_id, _note in snapshot.device_members
            ),
        )

    @staticmethod
    def _queue_detail(
        entry: QueueEntryRecord,
        *,
        now: datetime,
        queue_position: int | None,
        estimated_wait: int | None,
        job_metadata: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        """组装队列明细并做观察者脱敏。"""

        submitted_at = entry.submitted_at
        submitted_at_ts = int(submitted_at.timestamp())
        detail: dict[str, object] = {
            "entry_id": entry.id,
            "job_id": entry.job_id,
            "priority": entry.priority,
            "state": entry.state,
            "attempts": entry.attempts,
            "submitted_at_ts": submitted_at_ts,
            "last_error": entry.last_error,
            "queue_position": queue_position if entry.state == "waiting" else None,
            "wait_seconds": max(0, int((now - submitted_at).total_seconds())),
            "unscheduled_reason": _unscheduled_reason(entry),
            "estimated_wait_seconds": estimated_wait if entry.state == "waiting" else None,
        }
        # Preserve queue protocol state for permissions, requeue, ACK and counts.
        # A dispatched queue entry alone is never evidence the training process ran.
        phase = (job_metadata or {}).get("execution_phase")
        if type(phase) is not str or phase not in _QUEUE_USER_PHASES:
            phase = {"waiting": "queued", "allocating": "scheduling", "ready": "initializing", "dispatched": "initializing"}.get(entry.state, "queued")
        if entry.state == "waiting" and phase in {"scheduling", "initializing", "running"}:
            phase = "queued"
        detail["execution_phase"] = phase
        detail["can_open_job_detail"] = (job_metadata or {}).get("can_open_job_detail") is True
        if phase == "initializing":
            detail["unscheduled_reason"] = "资源已分配，正在初始化运行环境"
        elif phase == "running":
            detail["unscheduled_reason"] = "训练进程已启动"
        elif phase == "scheduling":
            detail["unscheduled_reason"] = "正在分配计算资源"
        elif phase in {"finalizing", "artifact_collection_paused"}:
            released = (job_metadata or {}).get("compute_released")
            if type(released) is bool:
                detail["compute_released"] = released
            if phase == "artifact_collection_paused":
                detail["unscheduled_reason"] = "产物收集暂停，等待恢复"
            elif released is True:
                detail["unscheduled_reason"] = "训练进程已退出，计算资源已释放，正在完成产物交付与结算"
            else:
                detail["unscheduled_reason"] = "训练进程已退出，正在完成产物交付与结算"
        elif phase in {"completed", "failed", "cancelled", "preempted"}:
            detail["unscheduled_reason"] = {
                "completed": "训练任务已完成", "failed": "训练任务已失败",
                "cancelled": "训练任务已取消", "preempted": "训练任务已被抢占",
            }[phase]
        if job_metadata is not None:
            job_name = job_metadata.get("job_name")
            if type(job_name) is str and job_name:
                detail["job_name"] = job_name
            entrypoint = job_metadata.get("entrypoint")
            if type(entrypoint) is str and entrypoint:
                detail["entrypoint"] = entrypoint
            for field in ("project_id", "experiment_id", "project_name", "experiment_name"):
                value = job_metadata.get(field)
                if type(value) is str and value:
                    detail[field] = value
            gpu_request = job_metadata.get("gpu_request")
            if isinstance(gpu_request, Mapping):
                detail["gpu_request"] = dict(gpu_request)
        return detail if detail["can_open_job_detail"] else redact_queue_observer_item(detail)


_live_call_training_core = None
_live_filter_visible_job_ids = None
_live_publish_event = None
_live_list_visible_nodes = None
_live_count_nodes = None


def configure_plugin_apis(
    *,
    filter_visible_job_ids=None,
    call_training_core=None,
    publish_event=None,
    list_visible_nodes=None,
    count_nodes=None,
) -> None:
    """注入测试回调覆盖宿主端口。"""

    global _live_call_training_core, _live_filter_visible_job_ids, _live_publish_event, _live_list_visible_nodes, _live_count_nodes
    if filter_visible_job_ids is not None:
        _live_filter_visible_job_ids = filter_visible_job_ids
    if call_training_core is not None:
        _live_call_training_core = call_training_core
    if publish_event is not None:
        _live_publish_event = publish_event
    if list_visible_nodes is not None:
        _live_list_visible_nodes = list_visible_nodes
    if count_nodes is not None:
        _live_count_nodes = count_nodes


def reset_plugin_apis() -> None:
    """清空测试回调注入。"""

    global _live_call_training_core, _live_filter_visible_job_ids, _live_publish_event, _live_list_visible_nodes, _live_count_nodes
    _live_call_training_core = None
    _live_filter_visible_job_ids = None
    _live_publish_event = None
    _live_list_visible_nodes = None
    _live_count_nodes = None


def _read_complete_visible_nodes(list_visible: Callable[..., Any]) -> tuple[NodeSummary, ...]:
    """完整读取有界节点目录，不把截断结果用于容量或权限过滤。"""
    nodes: list[NodeSummary] = []
    seen: set[str] = set()
    page = 1
    page_size = 500
    maximum_total = 5_000
    total = None
    while True:
        response = list_visible(page=page, page_size=page_size, online_only=False)
        if type(response.nodes) is not tuple:
            raise TypeError("Host 节点目录必须返回 tuple")
        if type(response.total) is not int or not 0 <= response.total <= maximum_total:
            raise PluginValidationError("可见节点目录超过完整读取上限或总数无效")
        if ((total is not None and total != response.total)
                or len(response.nodes) != min(page_size, response.total - len(nodes))):
            raise PluginValidationError("可见节点目录分页期间发生变化，请重试")
        total = response.total
        for node in response.nodes:
            if type(node) is not NodeSummary:
                raise TypeError("Host 节点目录必须返回 NodeSummary")
            key = _node_lookup_key(node.node_id)
            if not key or key in seen:
                raise PluginValidationError("可见节点目录存在无效或重复节点，请重试")
            seen.add(key)
            nodes.append(node)
        if len(nodes) == total:
            return tuple(nodes)
        page += 1


def _live_service() -> SchedulerPluginApiV3:
    """把 facade 绑定到当前插件声明的数据与宿主端口。"""

    from src.plugin_sdk.runtime import get_context

    context = get_context()

    def call_training_core(api_name: str, /, *, transaction: DataTransaction | None = None, **kwargs):
        """同进程直调 core 服务；事务内走专用 UnitOfWork。"""

        if transaction is not None:
            from ...repositories.cancellation import CancellationUnitOfWork
            from ...repositories.settlement import SettlementUnitOfWork
            from ...services.job_query import update_state

            actor = kwargs.pop("actor_context")
            if type(actor) is not SchedulerServiceActor:
                raise PluginPermissionError("事务内训练状态更新需要调度服务身份")
            if api_name == "training.job.update_state":
                return update_state(
                    caller_plugin_id=SCHEDULER_INTERNAL_IDENTITY, transaction=transaction, **kwargs,
                )
            now = datetime.now(timezone.utc)
            if api_name == "training.job.cancel":
                return CancellationUnitOfWork(context.data).cancel(
                    kwargs["job_id"], actor_user_id=actor.user_id, now=now, transaction=transaction,
                )
            if api_name == "training.budget.settle":
                return SettlementUnitOfWork(context.data).settle(
                    job_id=kwargs["job_id"], actual_gpu_hours=kwargs["actual_gpu_hours"],
                    outcome=kwargs["outcome"], actor_user_id=actor.user_id,
                    caller_plugin_id=SCHEDULER_INTERNAL_IDENTITY, now=now, transaction=transaction,
                )
            raise PluginPermissionError("不支持此调度事务操作")
        # 合并后调度器与 core 同进程：直调 core 服务函数，身份以
        # SCHEDULER_INTERNAL_IDENTITY 声明，由 core 认证层按受信内部身份授权。
        from .. import call_training_core as _in_process
        return _in_process(api_name, **kwargs)

    def filter_visible_job_ids(
        actor_context: Mapping[str, Any],
        job_ids: tuple[str, ...],
    ) -> tuple[str, ...]:
        """经 training-core 过滤可见任务。"""

        # 即使是系统管理员，也必须经 training-core 解析为仍存在的训练任务。
        # 否则已删除任务留下的 QueueEntry 会泄漏到 P10，并以“未命名训练
        # 任务”的假上下文污染统计和列表；管理员权限只扩大可见项目范围，
        # 不应绕过资源存在性校验。
        return _training_core_visible_job_ids(
            lambda api_name, **kwargs: call_training_core(api_name, **kwargs),
            actor_context,
            job_ids,
        )

    def list_visible_nodes() -> tuple[NodeSummary, ...]:
        """分页拉取宿主可见节点目录。"""

        if _live_list_visible_nodes is not None:
            value = _live_list_visible_nodes()
            if type(value) not in {tuple, list}:
                raise TypeError("测试节点目录必须返回 list 或 tuple")
            return tuple(value)
        return _read_complete_visible_nodes(context.nodes.list_visible)

    def count_nodes(node_ids: tuple[str, ...]) -> int:
        """读取在线节点数；``node_ids`` 为空时统计全集群。"""
        if _live_count_nodes is not None:
            return int(_live_count_nodes(node_ids))
        return int(context.nodes.count(node_ids=tuple(node_ids)).online)

    visibility = filter_visible_job_ids
    if _live_filter_visible_job_ids is not None:
        def visibility(actor_context, job_ids):
            """包装测试可见性回调并校验返回类型。"""

            value = _live_filter_visible_job_ids(actor_context, list(job_ids))
            if type(value) not in {list, tuple}:
                raise TypeError("测试可见性回调必须返回 list 或 tuple")
            return tuple(value)

    def write_audit(user_id: int | None, action: str, module: str, content: str) -> None:
        """经插件实例写审计。"""

        from .. import _require_plugin

        _require_plugin().write_audit(user_id, action, module, content)

    def call_runner(plugin_id: str, api_name: str, *, payload: object) -> object:
        """向指定 runner 插件转发管理动作；未安装该 runner 时由调用方跳过。"""
        from .. import _require_plugin

        return _require_plugin().call_plugin_api(plugin_id, api_name, payload=payload)

    return SchedulerPluginApiV3(
        SchedulerDataRepository(context.data),
        call_training_core=_live_call_training_core or call_training_core,
        call_runner=call_runner,
        list_visible_nodes=list_visible_nodes,
        count_nodes=count_nodes,
        # The fixed host nodes.detail.read contract currently emits an empty
        # last_heartbeat. Do not repeat its visibility check and sensitive-read
        # audit for every node when it cannot add any inventory information.
        filter_visible_job_ids=visibility,
        publish_event=_live_publish_event or (
            lambda event_name, payload: context.events.publish(
                event_name,
                dict(payload),
            )
        ),
        write_audit=write_audit,
    )


def api_queue_snapshot(actor_context=None):
    """队列基础分桶快照 API 入口。"""

    return _live_service().queue_snapshot(actor_context)


def api_queue_detailed_snapshot(actor_context=None, *, page=1, page_size=None, state=None):
    """队列明细快照 API 入口。"""

    return _live_service().list_queue(actor_context, page=page, page_size=page_size, state=state)


def api_queue_adjust_priority(actor_context=None, *, job_id, priority, execution=None):
    """调整优先级 API 入口。"""

    return _live_service().adjust_queue_priority(
        actor_context,
        job_id=job_id,
        priority=priority,
        execution=execution,
    )


def api_queue_requeue(actor_context=None, *, job_id, execution=None):
    """重入队 API 入口。"""

    return _live_service().requeue_queue_entry(actor_context, job_id=job_id, execution=execution)


def api_queue_cancel(actor_context=None, *, job_id, execution=None):
    """取消队列条目 API 入口。"""

    return _live_service().cancel_queue_entry(actor_context, job_id=job_id, execution=execution)


def api_job_dispatch_reset(
    actor_context=None, *, job_id, dispatch_id="", runner_kind="", requeue=True,
):
    """清除 uncertain 派发缓存，必要时重新入队。

    管理面入口：``uncertain`` 是防止重复启动的保护状态，正常流程没有出口。
    重置后调度器会重新派发，调用方须先确认节点上没有残留容器/进程。
    """
    return _live_service().reset_job_dispatch(
        actor_context,
        job_id=job_id,
        dispatch_id=dispatch_id,
        runner_kind=runner_kind,
        requeue=requeue,
    )


def api_alloc_list(actor_context=None, *, node_uuid=None, limit=200, offset=0):
    """活跃分配列表 API 入口。"""

    return _live_service().list_allocations(
        actor_context,
        node_uuid=node_uuid,
        limit=limit,
        offset=offset,
    )


def api_cluster_capacity(actor_context=None, *, project_pool_slug=None, project_pool_slugs=None, project_scoped=False):
    """集群容量 API 入口。"""

    return _live_service().cluster_capacity(
        actor_context,
        project_pool_slug=project_pool_slug,
        **({"project_pool_slugs": project_pool_slugs} if project_pool_slugs is not None else {}),
        project_scoped=project_scoped,
    )


def api_project_pool_gpu_specs(actor_context: Mapping[str, object] | None = None, *, pool_slug: str = "", pool_slugs=None):
    """按服务身份读取项目作用域 GPU 设备规格摘要（HPO 模板补全数据源）。"""
    return _live_service().project_pool_gpu_specs(actor_context, pool_slug=pool_slug, **({"pool_slugs": pool_slugs} if pool_slugs is not None else {}))


def api_gpu_inventory(actor_context: Mapping[str, object] | None = None) -> GpuInventoryDTO:
    """读取当前调用者可见的节点 GPU 库存。"""
    return _live_service().gpu_inventory(actor_context)


def api_resource_pool_upsert(actor_context=None, **kwargs):
    """资源池 upsert API 入口。"""

    return _live_service().upsert_resource_pool(actor_context, **kwargs)


def api_resource_pool_list(actor_context=None, *, include_disabled=False):
    """资源池列表 API 入口。"""

    return _live_service().list_resource_pools(
        actor_context,
        include_disabled=include_disabled,
    )


def api_resource_pool_assignment_options(actor_context=None, *, include_disabled=False):
    """资源池分配选项 API 入口。"""

    return _live_service().list_resource_pool_assignment_options(
        actor_context,
        include_disabled=include_disabled,
    )


def api_resource_pool_catalog(actor_context=None):
    """资源池目录 API 入口。"""

    return _live_service().resource_pool_catalog(actor_context)


def api_resource_pool_delete(actor_context=None, *, slug):
    """删除资源池 API 入口。"""

    return _live_service().delete_resource_pool(actor_context, slug=slug)


def api_resource_pool_capacity(actor_context=None, *, slug=None):
    """资源池容量 API 入口。"""

    return _live_service().resource_pool_capacity(actor_context, slug=slug)


def api_resource_pool_allocations(
    actor_context=None,
    *,
    slug,
    limit=200,
    offset=0,
):
    """资源池分配列表 API 入口。"""

    return _live_service().list_resource_pool_allocations(
        actor_context,
        slug=slug,
        limit=limit,
        offset=offset,
    )


def api_gpu_device_set_state(
    actor_context=None,
    *,
    node_uuid,
    accelerator_id=None,
    state,
):
    """GPU 设备状态变更 API 入口。"""

    return _live_service().set_gpu_device_state(
        actor_context,
        node_uuid=node_uuid,
        accelerator_id=accelerator_id,
        state=state,
    )


__all__ = (
    "SchedulerPluginApiV3",
    "configure_plugin_apis",
    "api_alloc_list",
    "api_cluster_capacity",
    "api_gpu_inventory",
    "api_gpu_device_set_state",
    "api_project_pool_gpu_specs",
    "api_queue_adjust_priority",
    "api_queue_cancel",
    "api_queue_detailed_snapshot",
    "api_queue_requeue",
    "api_queue_snapshot",
    "api_resource_pool_allocations",
    "api_resource_pool_capacity",
    "api_resource_pool_catalog",
    "api_resource_pool_delete",
    "api_resource_pool_list",
    "api_resource_pool_upsert",
    "reset_plugin_apis",
)
