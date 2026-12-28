"""TrainingJob 取消流程的原子声明式数据工作流。"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from src.plugin_sdk.data import (
    CreateRecord,
    DataClient,
    DataFilter,
    DataQuery,
    DataTransaction,
    PageDTO,
    RecordDTO,
    RecordKey,
    UpdateRecord,
)
from src.plugin_sdk.errors import PluginConflictError

from ..exceptions import IDORError, NotFound, ValidationError
from ..models import JobState
from .project_authorization import ProjectAuthorizationRepository


_JOB_FIELDS = frozenset({
    "project_id", "submitted_by_user_id", "state", "reserved_gpu_hours", "version",
    "runner_kind", "runner_exec_handle", "finished_at", "actual_gpu_hours",
})
_PROJECT_FIELDS = frozenset({
    "budget_source_user_id", "pool_reserved_gpu_hours", "version",
})
_POOL_FIELDS = frozenset({"user_id", "reserved_this_cycle", "version"})
_ACTIVE = frozenset({JobState.ALLOCATING, JobState.DISPATCHING, JobState.RUNNING})


def _one(page: object, *, label: str) -> RecordDTO | None:
    """把分页响应收敛为至多一条记录，形状不符时拒绝。

    Raises:
        ValueError: 响应类型、总数或记录数不一致。
    """
    if type(page) is not PageDTO or page.total not in {0, 1} or len(page.records) != page.total:
        raise ValueError(f"{label} Host 响应无效")
    return page.records[0] if page.records else None


def _decimal(value: object, *, field: str) -> Decimal:
    """把取值解析为非负有限 Decimal。

    Raises:
        ValueError: 无法解析、非有限或为负。
    """
    try:
        result = Decimal(str(value))
    except Exception as exc:
        raise ValueError(f"{field} 无效") from exc
    if not result.is_finite() or result < 0:
        raise ValueError(f"{field} 无效")
    return result


@dataclass(frozen=True, slots=True)
class CancellationResult:
    """取消流程的执行结论。

    Attributes:
        job_id: 任务 ID。
        project_id: 所属项目 ID。
        state: 取消后的任务状态。
        version: 任务乐观锁版本号。
        event_type: 派发的 Outbox 事件类型；无事件时为空。
        event_id: Outbox 事件 ID。
        replayed: 是否为重放收敛结果（任务已处于终态或事件已存在）。
    """

    job_id: str
    project_id: str
    state: str
    version: int
    event_type: str
    event_id: str | None
    replayed: bool


class CancellationUnitOfWork:
    """取消流程的事务边界：状态迁移、额度退款与事件派发原子提交。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """绑定插件声明式数据客户端。

        Raises:
            TypeError: 传入的不是精确的 ``DataClient``。
        """
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def _job(self, repository, job_id: str) -> RecordDTO:
        """读取任务记录并校验字段集与版本号一致性。

        Raises:
            NotFound: 任务不存在。
            ValueError: 字段集或版本号非法。
        """
        record = repository.get(key=RecordKey(job_id), select=tuple(sorted(_JOB_FIELDS)))
        if record is None:
            raise NotFound("训练任务不存在")
        if set(record.fields) != _JOB_FIELDS or record.relations:
            raise ValueError("TrainingJob cancel Host 返回字段无效")
        if type(record.version) is not int or record.fields["version"] != record.version:
            raise ValueError("TrainingJob cancel 版本无效")
        return record

    def inspect(self, job_id: str) -> RecordDTO:
        """读取任务记录供授权与状态预检使用。"""
        return self._job(self.__data.repository("TrainingJob"), job_id)

    def cancel(
        self, job_id: str, *, actor_user_id: int, now: datetime,
        transaction: DataTransaction | None = None,
    ) -> CancellationResult:
        """执行取消，遇到并发冲突时按终态或重放语义收敛。

        Args:
            job_id: 任务 ID。
            actor_user_id: 发起取消的用户 ID。
            now: 取消时间，必须带时区。
            transaction: 外部传入的事务；为空时自建事务。

        Returns:
            取消结论。

        Raises:
            ValidationError: 用户 ID 或时间参数非法。
            PluginConflictError: 非终态下的并发冲突。
        """
        if type(actor_user_id) is not int or actor_user_id < 0:
            raise ValidationError("取消用户无效")
        if type(now) is not datetime or now.tzinfo is None:
            raise ValidationError("取消时间必须包含时区")
        try:
            return self._cancel_once(
                job_id, actor_user_id=actor_user_id, now=now, transaction=transaction,
            )
        except PluginConflictError:
            if transaction is not None:
                raise
            replay = self.inspect(job_id)
            if str(replay.fields["state"]) in JobState.TERMINAL:
                return CancellationResult(
                    job_id=str(replay.key.id), project_id=str(replay.fields["project_id"]),
                    state=str(replay.fields["state"]), version=replay.version,
                    event_type="", event_id=None, replayed=True,
                )
            raise

    def _cancel_once(
        self, job_id: str, *, actor_user_id: int, now: datetime,
        transaction: DataTransaction | None = None,
    ) -> CancellationResult:
        """在单事务内完成取消：活跃任务派发取消事件，非活跃任务直接退款结算。"""
        scope = self.__data.transaction() if transaction is None else nullcontext(transaction)
        with scope as transaction:
            from ..scheduler.repositories import SchedulerDataRepository
            from .cancellation_fence import prepare_fence, mark_pending
            scheduler = SchedulerDataRepository(self.__data)
            scheduler._acquire_job_allocation_guard(transaction, job_id)
            jobs = transaction.repository("TrainingJob")
            job = self._job(jobs, job_id)
            fields = job.fields
            project_id = str(fields["project_id"])
            state = str(fields["state"])
            if state in JobState.TERMINAL:
                return CancellationResult(
                    job_id=job_id, project_id=project_id, state=state, version=job.version,
                    event_type="", event_id=None, replayed=True,
                )
            from ..services.reliable_exit import current_exit_for_id
            if state in _ACTIVE and fields["runner_kind"] == "venv" and current_exit_for_id(transaction, job_id) is not None:
                raise PluginConflictError("训练进程已退出，正在保护日志和产物")
            payload = {
                "job_id": job_id,
                "project_id": project_id,
                "state": state,
                "cancelled_by_user_id": actor_user_id,
                "runner_kind": str(fields["runner_kind"] or ""),
                "runner_exec_handle": str(fields["runner_exec_handle"] or ""),
                "exec_handle": str(fields["runner_exec_handle"] or ""),
            }
            outboxes = transaction.repository("JobOutboxEvent")
            if state in _ACTIVE:
                from .dispatch_ledger import require_docker_issue_resolved
                if fields['runner_kind']=='docker':require_docker_issue_resolved(transaction,job_id)
                if fields["runner_kind"] == "venv":
                    queue = scheduler._terminal_queue_entry_by_job(transaction.repository("QueueEntry"), job_id)
                    if queue is None:
                        raise PluginConflictError("取消目标缺少队列记录，不能安全回收运行资源")
                    fence = prepare_fence(transaction, queue, job_id=job_id)
                    if fence is not None:
                        mark_pending(transaction, queue, fence)
                        # 历史不确定的世代只保留围栏，绝不当作派发凭据；
                        # 不带世代的取消请求同样持久化，且对 Runner 可见。
                        payload.update({k: fence[k] for k in ("dispatch_id", "queue_entry_version", "node_uuid")})
                        payload["cancel_cleanup_required"] = True
                event_type = "training.job.cancel_requested"
                event = outboxes.create(CreateRecord({
                    "aggregate_id": job_id, "project_id": project_id,
                    "event_type": event_type, "payload_json": payload, "published": False,
                }), idempotency_key=f"cancel-request:{job_id}", select=("event_type",))
                return CancellationResult(
                    job_id=job_id, project_id=project_id, state=state, version=job.version,
                    event_type=event_type, event_id=str(event.key.id), replayed=not event.created,
                )

            reserved = _decimal(fields["reserved_gpu_hours"], field="reserved_gpu_hours")
            projects = transaction.repository("Project")
            project = _one(projects.list(DataQuery(
                filters=(DataFilter("id", "eq", project_id),), page_size=1,
                select=tuple(sorted(_PROJECT_FIELDS)),
            )), label="Project")
            if project is None or set(project.fields) != _PROJECT_FIELDS:
                raise NotFound("项目不存在")
            project_reserved = _decimal(
                project.fields["pool_reserved_gpu_hours"], field="pool_reserved_gpu_hours",
            )
            if reserved > project_reserved:
                raise ValueError("项目预留额度小于任务退款额度")
            projects.update(
                RecordKey(project_id),
                UpdateRecord({"pool_reserved_gpu_hours": project_reserved - reserved}),
                expected_version=project.version,
                select=("pool_reserved_gpu_hours", "version"),
            )
            pools = transaction.repository("UserResourcePool")
            pool = _one(pools.list(DataQuery(
                filters=(DataFilter(
                    "user_id", "eq", project.fields["budget_source_user_id"],
                ),),
                page_size=1,
                select=tuple(sorted(_POOL_FIELDS)),
            )), label="UserResourcePool")
            if pool is not None:
                if set(pool.fields) != _POOL_FIELDS:
                    raise ValueError("UserResourcePool cancel Host 返回字段无效")
                pool_reserved = _decimal(
                    pool.fields["reserved_this_cycle"], field="reserved_this_cycle",
                )
                if reserved > pool_reserved:
                    raise ValueError("用户预留额度小于任务退款额度")
                pools.update(
                    RecordKey(pool.key.id),
                    UpdateRecord({"reserved_this_cycle": pool_reserved - reserved}),
                    expected_version=pool.version,
                    select=("reserved_this_cycle", "version"),
                )
            cancelled = jobs.update(
                RecordKey(job_id),
                UpdateRecord({
                    "state": JobState.CANCELLED, "finished_at": now,
                    "actual_gpu_hours": Decimal("0"),
                }),
                expected_version=job.version,
                select=tuple(sorted(_JOB_FIELDS)),
            )
            event_type = "training.job.cancelled"
            payload["state"] = JobState.CANCELLED
            event = outboxes.create(CreateRecord({
                "aggregate_id": job_id, "project_id": project_id,
                "event_type": event_type, "payload_json": payload, "published": False,
            }), idempotency_key=f"cancelled:{job_id}", select=("event_type",))
            return CancellationResult(
                job_id=job_id, project_id=project_id, state=JobState.CANCELLED,
                version=int(cancelled.version), event_type=event_type,
                event_id=str(event.key.id), replayed=False,
            )


class CancellationV3Service:
    """取消用例服务：先做授权判定，再进入事务工作流并按需派发事件。"""

    __slots__ = ("__data", "__publish", "__uow")

    def __init__(self, data: DataClient, publish) -> None:
        """绑定数据客户端与事件派发回调。

        Raises:
            TypeError: 数据客户端类型不符或派发回调不可调用。
        """
        if type(data) is not DataClient or not callable(publish):
            raise TypeError("CancellationV3Service 依赖无效")
        self.__data = data
        self.__publish = publish
        self.__uow = CancellationUnitOfWork(data)

    def cancel(self, actor, job_id: str, *, now: datetime, transaction: DataTransaction | None = None) -> CancellationResult:
        """校验取消授权后执行取消，并在事务外派发 Outbox 事件。

        Args:
            actor: 调用者上下文，不允许匿名。
            job_id: 任务 ID。
            now: 取消时间。
            transaction: 外部事务；传入时由调用方负责派发。

        Returns:
            取消结论。

        Raises:
            IDORError: 匿名调用者，或既非提交人也非管理员。
        """
        if actor.is_anonymous:
            raise IDORError("未授权的取消操作")
        inspected = self.__uow.inspect(job_id)
        fields = inspected.fields
        is_submitter = int(fields["submitted_by_user_id"]) == actor.user_id
        is_admin = actor.is_superuser or actor._is_service
        if not is_admin:
            is_admin = ProjectAuthorizationRepository(self.__data).is_admin(
                fields["project_id"], user_id=actor.user_id,
            )
        if not (is_submitter or is_admin):
            raise IDORError("无权取消该任务")
        result = self.__uow.cancel(job_id, actor_user_id=actor.user_id, now=now, transaction=transaction)
        if transaction is None and result.event_id is not None and not result.replayed:
            self.__publish(result.event_id)
        return result


__all__ = ("CancellationResult", "CancellationUnitOfWork", "CancellationV3Service")
