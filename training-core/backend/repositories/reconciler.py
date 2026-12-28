"""任务对账（reconcile）的声明式数据候选查询与 CAS 状态迁移。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from src.plugin_sdk.data import (
    CreateRecord, DataClient, DataFilter, DataPredicate, DataQuery, DataSort,
    PageDTO, RecordDTO, RecordKey, UpdateRecord,
)

from ..models import JobState


_JOB_FIELDS = frozenset({
    "project_id", "env_preset_version_id", "state", "submitted_at", "state_changed_at",
    "started_at", "finished_at", "gpu_request_json", "node_constraint_json",
    "actual_gpu_hours", "priority", "version", "runner_exec_handle",
})
_ENV_FIELDS = frozenset({"project_id", "kind"})


def _page(value: object, *, label: str) -> tuple[RecordDTO, ...]:
    """校验 Host 分页响应形状并返回记录；超限或形状异常抛错。"""
    if type(value) is not PageDTO or len(value.records) > 200 or value.total < len(value.records):
        raise ValueError(f"{label} Host 响应无效")
    return value.records


def _job(value: object, *, label: str) -> RecordDTO:
    """校验任务返回的字段集与并发版本一致。"""
    if (
        type(value) is not RecordDTO or value.relations or set(value.fields) != _JOB_FIELDS
        or type(value.version) is not int or value.fields["version"] != value.version
    ):
        raise ValueError(f"{label} Host 返回字段无效")
    return value


@dataclass(frozen=True, slots=True)
class ReconcileCandidate:
    """对账候选任务：状态、时间与调度约束的只读快照。"""

    id: str
    project_id: str
    env_preset_version_id: str
    state: str
    submitted_at: object
    state_changed_at: object
    started_at: object
    finished_at: object
    gpu_request: object
    node_constraint: object
    actual_gpu_hours: object
    priority: int
    version: int
    runner_exec_handle: str

    @classmethod
    def from_dto(cls, value: object) -> "ReconcileCandidate":
        """从 Host 返回的 RecordDTO 构造对账候选。"""
        record = _job(value, label="TrainingJob reconcile")
        fields = record.fields
        raw_handle = fields["runner_exec_handle"]
        return cls(
            id=str(record.key.id), project_id=str(fields["project_id"]),
            env_preset_version_id=str(fields["env_preset_version_id"]),
            state=str(fields["state"]), submitted_at=fields["submitted_at"],
            state_changed_at=fields["state_changed_at"], started_at=fields["started_at"],
            finished_at=fields["finished_at"], gpu_request=fields["gpu_request_json"],
            node_constraint=fields["node_constraint_json"],
            actual_gpu_hours=fields["actual_gpu_hours"], priority=int(fields["priority"]),
            version=record.version,
            runner_exec_handle="" if raw_handle is None else str(raw_handle),
        )


class JobReconcilerRepository:
    """任务对账仓储：候选查询、CAS 状态回退与提交恢复补偿事件。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """要求传入精确类型的 DataClient，防止误用鸭子类型对象。"""
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def _candidates(self, query: DataQuery, *, label: str) -> tuple[ReconcileCandidate, ...]:
        """执行查询并构造候选列表。"""
        page = self.__data.repository("TrainingJob").list(query)
        return tuple(ReconcileCandidate.from_dto(item) for item in _page(page, label=label))

    @staticmethod
    def _query(*, filters=(), predicate=None) -> DataQuery:
        """构造候选查询：单页至多 200 条，按提交时间排序。"""
        return DataQuery(
            filters=tuple(filters), predicate=predicate,
            ordering=(DataSort("submitted_at"), DataSort("id")), page_size=200,
            select=tuple(sorted(_JOB_FIELDS)),
        )

    def queued_before(self, cutoff: datetime) -> tuple[ReconcileCandidate, ...]:
        """返回排队超时（提交时间早于 cutoff）的候选任务。"""
        return self._candidates(self._query(filters=(
            DataFilter("state", "eq", JobState.QUEUED),
            DataFilter("submitted_at", "lt", cutoff),
        )), label="queued reconcile")

    def blocked(self) -> tuple[ReconcileCandidate, ...]:
        """返回处于无可用 Runner 阻塞状态的候选任务。"""
        return self._candidates(self._query(filters=(
            DataFilter("state", "eq", JobState.BLOCKED_NO_RUNNER),
        )), label="blocked reconcile")

    def stuck_mid(self, cutoff: datetime) -> tuple[ReconcileCandidate, ...]:
        """返回真正卡在中间态、需要回退到排队状态的候选任务。

        已建立派发绑定（``runner_exec_handle`` 非空）的任务必须排除：Scheduler
        已经接手该任务的派发，重复的失败重试由其自身的幂等/放弃逻辑处理。若
        reconciler 也把它们回退到 queued，会与 Scheduler 形成「回退→重新 prepare
        →再次失败」的无限循环，且每次回退都推进任务版本，使派发身份摘要持续变化。
        """
        candidates = self._candidates(self._query(predicate=DataPredicate.all_of(
            DataFilter("state", "in", (JobState.ALLOCATING, JobState.DISPATCHING)),
            DataPredicate.any_of(
                DataPredicate.all_of(
                    DataFilter("state_changed_at", "is_null", False),
                    DataFilter("state_changed_at", "lt", cutoff),
                ),
                DataPredicate.all_of(
                    DataFilter("state_changed_at", "is_null", True),
                    DataFilter("submitted_at", "lt", cutoff),
                ),
            ),
        )), label="mid-state reconcile")
        return tuple(
            candidate for candidate in candidates if not candidate.runner_exec_handle
        )

    def unsettled_terminal(self, cutoff: datetime) -> tuple[ReconcileCandidate, ...]:
        """返回已结束但未结算（GPU 时长缺失且完成时间早于 cutoff）的候选任务。"""
        return self._candidates(self._query(filters=(
            DataFilter("state", "in", tuple(sorted(JobState.TERMINAL))),
            DataFilter("actual_gpu_hours", "is_null", True),
            DataFilter("finished_at", "lt", cutoff),
        )), label="unsettled reconcile")

    def env_kind(self, candidate: ReconcileCandidate) -> str | None:
        """读取候选任务绑定环境预置版本的种类；版本缺失或跨项目返回 None。"""
        page = self.__data.repository("EnvPresetVersion").list(DataQuery(
            filters=(DataFilter("id", "eq", candidate.env_preset_version_id),),
            page_size=1, select=tuple(sorted(_ENV_FIELDS)),
        ))
        records = _page(page, label="EnvPresetVersion reconcile")
        if page.total not in {0, 1} or len(records) != page.total:
            raise ValueError("EnvPresetVersion reconcile Host 响应无效")
        if not records:
            return None
        record = records[0]
        if set(record.fields) != _ENV_FIELDS or record.relations:
            raise ValueError("EnvPresetVersion reconcile Host 返回字段无效")
        if str(record.fields["project_id"]) != candidate.project_id:
            return None
        kind = str(record.fields["kind"])
        return kind if kind in {"docker", "venv"} else None

    def transition(
        self, candidate: ReconcileCandidate, *, target: str, reason: str, now: datetime,
    ) -> bool:
        """以 CAS 把候选任务回退到目标状态，并在同一事务写入状态变更 outbox。

        Args:
            candidate: 候选任务快照，其版本号与状态必须与当前行一致。
            target: 目标状态值。
            reason: 状态迁移原因，写入事件 payload。
            now: 状态变更时间。

        Returns:
            迁移成功返回 True；任务不存在、版本或状态已被其他写入改变时返回 False。
        """
        with self.__data.transaction() as transaction:
            jobs = transaction.repository("TrainingJob")
            current = jobs.get(key=RecordKey(candidate.id), select=tuple(sorted(_JOB_FIELDS)))
            if current is None:
                return False
            current = _job(current, label="TrainingJob reconcile transition")
            if current.version != candidate.version or current.fields["state"] != candidate.state:
                return False
            jobs.update(
                RecordKey(candidate.id), UpdateRecord({"state": target, "state_changed_at": now}),
                expected_version=current.version, select=tuple(sorted(_JOB_FIELDS)),
            )
            transaction.repository("JobOutboxEvent").create(CreateRecord({
                "aggregate_id": candidate.id, "project_id": candidate.project_id,
                "event_type": "training.job.state_changed",
                "payload_json": {
                    "job_id": candidate.id, "project_id": candidate.project_id,
                    "old_state": candidate.state, "new_state": target, "reason": reason,
                }, "published": False,
            }), idempotency_key=f"reconcile:{candidate.id}:{candidate.version}:{target}",
               select=("event_type",))
            return True

    def enqueue_submission_recovery(self, candidate: ReconcileCandidate, *, bucket: int) -> None:
        """周期性重放排队事实，修复事件窗口中丢失的 Scheduler 投影。"""
        if type(bucket) is not int or bucket < 0:
            raise ValueError("recovery bucket 无效")
        key = f"job-submitted-recovery:{candidate.id}:{candidate.version}:{bucket}"
        events = self.__data.repository("JobOutboxEvent")
        page = events.list(DataQuery(
            filters=(DataFilter("idempotency_key", "eq", key),),
            page_size=1, select=("event_type",),
        ))
        if type(page) is not PageDTO or page.total not in {0, 1}:
            raise ValueError("JobOutboxEvent recovery Host 响应无效")
        if page.total == 1:
            # 同一 5 分钟窗口的补偿事件已存在（可能已被 outbox 消费为 published=True）。
            # 再次以相同幂等键创建会与已消费事件冲突，且重复重放并无必要。
            return
        events.create(CreateRecord({
            "aggregate_id": candidate.id,
            "project_id": candidate.project_id,
            "event_type": "training.job.submitted",
            "payload_json": {
                "job_id": candidate.id,
                "priority": candidate.priority,
                "state": candidate.state,
            },
            "published": False,
        }), idempotency_key=key, select=("event_type",))


__all__ = ("JobReconcilerRepository", "ReconcileCandidate")
