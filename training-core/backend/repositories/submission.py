"""训练任务原子双层额度预留的声明式数据工作单元。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json
from types import MappingProxyType
from typing import Mapping

from src.plugin_sdk.data import (
    CreateRecord,
    DataClient,
    DataFilter,
    DataQuery,
    PageDTO,
    RecordDTO,
    RecordKey,
    UpdateRecord,
)
from src.plugin_sdk.time import parse_datetime_value
from src.plugin_sdk.errors import PluginConflictError
from ..repro_bundle import SUBMISSION_INTENT_FIELD, public_repro_bundle

from ..exceptions import (
    Conflict,
    IDORError,
    InsufficientProjectQuota,
    InsufficientUserQuota,
    InvalidStateTransition,
    NotFound,
    OverCommittedError,
    ValidationError,
)


_PROJECT_FIELDS = frozenset({
    "budget_source_user_id", "pool_total_gpu_hours", "pool_used_gpu_hours",
    "pool_reserved_gpu_hours", "archived", "over_committed", "version",
})
_POOL_FIELDS = frozenset({
    "user_id", "total_gpu_hours_per_month", "cpu_cores_limit", "cpu_model",
    "memory_gb_limit", "storage_gb_limit", "runner_kind_limit",
    "used_this_cycle", "reserved_this_cycle", "version",
})
_JOB_RESULT_FIELDS = frozenset({
    "project_id", "submitted_by_user_id", "state", "estimated_gpu_hours",
    "reserved_gpu_hours", "repro_bundle_json", "submitted_at", "idempotency_key",
})
_RUNTIME_FIELDS = frozenset({
    'state', 'reserved_gpu_hours', 'actual_gpu_hours', 'assigned_node_uuids_json',
    'assigned_gpu_alloc_ids_json', 'runner_exec_handle', 'runner_kind',
    'auto_retry_exhausted_at', 'auto_retry_handled_at', 'failure_type', 'failure_reason',
})


def _submission_fingerprint(values: Mapping[str, object]) -> str:
    """对提交意图做规范化 JSON 摘要，用于幂等键下的意图一致性校验。"""
    normalized = {key: str(value.normalize()) if isinstance(value, Decimal) else value
        for key, value in values.items()}
    return hashlib.sha256(json.dumps(normalized, sort_keys=True, ensure_ascii=False,
        separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _decimal(value: object, *, field: str, nullable: bool = False) -> Decimal | None:
    """把额度值解析为有限非负 Decimal；nullable=True 时允许 None。"""
    if value is None and nullable:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field} 无效")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field} 无效") from exc
    if not result.is_finite() or result < 0:
        raise ValueError(f"{field} 无效")
    return result


def _integer(value: object, *, field: str, minimum: int = 0) -> int:
    """校验整数字段：严格 int 类型且不小于 minimum。"""
    if type(value) is not int or value < minimum:
        raise ValueError(f"{field} 无效")
    return value


def _record_fields(value: object, expected: frozenset[str], *, label: str) -> Mapping[str, object]:
    """校验记录字段集与并发版本，返回字段映射。"""
    if type(value) is not RecordDTO or value.relations or set(value.fields) != expected:
        raise ValueError(f"{label} Host 返回字段无效")
    if type(value.version) is not int or value.version < 0:
        raise ValueError(f"{label} Host 并发版本无效")
    return value.fields


@dataclass(frozen=True, slots=True)
class ProjectBudgetRecord:
    """项目 GPU 预算记录：总额、已用、预留与超卖状态。"""

    id: str
    budget_source_user_id: int
    total: Decimal
    used: Decimal
    reserved: Decimal
    archived: bool
    over_committed: bool
    version: int

    @classmethod
    def from_dto(cls, value: object) -> "ProjectBudgetRecord":
        """从 Host 返回的 RecordDTO 构造项目预算记录，严格校验版本与状态字段。"""
        fields = _record_fields(value, _PROJECT_FIELDS, label="Project")
        if fields["version"] != value.version:
            raise ValueError("Project 版本字段不一致")
        if type(fields["archived"]) is not bool or type(fields["over_committed"]) is not bool:
            raise ValueError("Project 状态字段无效")
        return cls(
            id=str(value.key.id),
            budget_source_user_id=_integer(
                fields["budget_source_user_id"], field="budget_source_user_id", minimum=1,
            ),
            total=_decimal(fields["pool_total_gpu_hours"], field="pool_total_gpu_hours"),
            used=_decimal(fields["pool_used_gpu_hours"], field="pool_used_gpu_hours"),
            reserved=_decimal(fields["pool_reserved_gpu_hours"], field="pool_reserved_gpu_hours"),
            archived=fields["archived"],
            over_committed=fields["over_committed"],
            version=value.version,
        )


@dataclass(frozen=True, slots=True)
class UserPoolBudgetRecord:
    """用户资源池预算记录：月度 GPU 额度与 CPU/内存/存储/型号限制。"""

    id: str
    user_id: int
    total: Decimal | None
    used: Decimal
    reserved: Decimal
    cpu_cores_limit: int | None
    cpu_model: str
    memory_gb_limit: Decimal | None
    storage_gb_limit: Decimal | None
    runner_kind_limit: str
    version: int

    @classmethod
    def from_dto(cls, value: object) -> "UserPoolBudgetRecord":
        """从 Host 返回的 RecordDTO 构造用户资源池记录，校验版本与型号字段。"""
        fields = _record_fields(value, _POOL_FIELDS, label="UserResourcePool")
        if fields["version"] != value.version:
            raise ValueError("UserResourcePool 版本字段不一致")
        cpu_limit = fields["cpu_cores_limit"]
        if cpu_limit is not None:
            cpu_limit = _integer(cpu_limit, field="cpu_cores_limit", minimum=1)
        for field in ("cpu_model", "runner_kind_limit"):
            if type(fields[field]) is not str:
                raise ValueError(f"{field} 无效")
        return cls(
            id=str(value.key.id),
            user_id=_integer(fields["user_id"], field="user_id", minimum=1),
            total=_decimal(fields["total_gpu_hours_per_month"], field="total", nullable=True),
            used=_decimal(fields["used_this_cycle"], field="used_this_cycle"),
            reserved=_decimal(fields["reserved_this_cycle"], field="reserved_this_cycle"),
            cpu_cores_limit=cpu_limit,
            cpu_model=fields["cpu_model"],
            memory_gb_limit=_decimal(fields["memory_gb_limit"], field="memory_gb_limit", nullable=True),
            storage_gb_limit=_decimal(fields["storage_gb_limit"], field="storage_gb_limit", nullable=True),
            runner_kind_limit=fields["runner_kind_limit"],
            version=value.version,
        )


@dataclass(frozen=True, slots=True)
class SubmittedJobRecord:
    """已提交任务记录：额度、复现包与提交幂等结果。"""

    id: str
    project_id: str
    submitted_by_user_id: int
    state: str
    estimated_gpu_hours: Decimal
    reserved_gpu_hours: Decimal
    repro_bundle: Mapping[str, object]
    submitted_at: datetime
    idempotency_key: str
    replayed: bool

    @classmethod
    def from_dto(cls, value: object) -> "SubmittedJobRecord":
        """从 Host 返回的 RecordDTO 构造提交结果；created=False 标记为重放。"""
        if type(value) is not RecordDTO or value.relations or set(value.fields) != _JOB_RESULT_FIELDS:
            raise ValueError("TrainingJob Host 返回字段无效")
        fields = value.fields
        submitted_at = parse_datetime_value(fields["submitted_at"])
        if submitted_at is None or submitted_at.tzinfo is None:
            raise ValueError("TrainingJob submitted_at 无效")
        repro = fields["repro_bundle_json"]
        if type(repro) is not dict:
            raise ValueError("TrainingJob repro_bundle_json 无效")
        return cls(
            id=str(value.key.id),
            project_id=str(fields["project_id"]),
            submitted_by_user_id=_integer(
                fields["submitted_by_user_id"], field="submitted_by_user_id", minimum=1,
            ),
            state=str(fields["state"]),
            estimated_gpu_hours=_decimal(fields["estimated_gpu_hours"], field="estimated_gpu_hours"),
            reserved_gpu_hours=_decimal(fields["reserved_gpu_hours"], field="reserved_gpu_hours"),
            repro_bundle=MappingProxyType(public_repro_bundle(repro)),
            submitted_at=submitted_at,
            idempotency_key=str(fields["idempotency_key"] or ""),
            replayed=not value.created,
        )


@dataclass(frozen=True, slots=True)
class SubmissionWrite:
    """提交写入草稿：任务字段、outbox 载荷与幂等键。"""

    project_id: str
    submitted_by_user_id: int
    estimated_gpu_hours: Decimal
    runner_kind: str
    node_constraint: Mapping[str, object]
    job_values: Mapping[str, object]
    outbox_payload: Mapping[str, object]
    idempotency_key: str
    automatic_code_ref: str | None = None

    def intent_fingerprint(self) -> str:
        """计算提交意图指纹；自动代码引用存在时以固定 commit 形式归一。"""
        if self.automatic_code_ref is None:
            return _submission_fingerprint(self.job_values)
        values = dict(self.job_values)
        values["code_snapshot_id"] = None
        bundle = dict(values["repro_bundle_json"])
        bundle.pop("code_snapshot", None)
        bundle["git_commit_sha"] = self.automatic_code_ref
        values["repro_bundle_json"] = bundle
        return _submission_fingerprint(values)


def _constraint_decimal(values: Mapping[str, object], keys: tuple[str, ...]) -> Decimal | None:
    """按候选键顺序读取第一个非空的数值约束。"""
    for key in keys:
        if key in values and values[key] not in (None, ""):
            return _decimal(values[key], field=key)
    return None


def _validate_resource_limits(pool: UserPoolBudgetRecord, write: SubmissionWrite) -> None:
    """校验提交请求是否符合用户资源池限制：runner 类型、CPU/内存/存储与处理器型号。"""
    runner_limit = pool.runner_kind_limit.strip().lower()
    runner = write.runner_kind.strip().lower()
    if runner_limit and runner != runner_limit:
        raise ValidationError(f"用户资源池仅允许 runner={runner_limit}，当前为 {runner}")
    compute = write.node_constraint.get("compute")
    constraints = dict(write.node_constraint)
    if type(compute) is dict:
        constraints.update(compute)
    if not {"storage_gib", "storage_gb"}.intersection(constraints):
        constraints["storage_gib"] = 20
    checks = (
        (pool.cpu_cores_limit, ("cpu_cores", "min_cpu_cores", "cores", "cpu_count"), "CPU 核数"),
        (pool.memory_gb_limit, ("memory_gib", "memory_gb", "min_memory_gb", "ram_gb", "min_ram_gb"), "内存"),
        (pool.storage_gb_limit, ("storage_gib", "storage_gb", "min_storage_gb", "disk_gb", "min_disk_gb"), "存储"),
    )
    for limit, keys, label in checks:
        requested = _constraint_decimal(constraints, keys)
        if limit is not None and requested is not None and requested > Decimal(str(limit)):
            raise ValidationError(f"{label}请求 {requested} 超出用户资源池限制 {limit}")
    requested_model = str(
        constraints.get("cpu_model")
        or constraints.get("processor_model")
        or ""
    ).strip().lower()
    from ..cpu_identity import cpu_pool_constraints_match
    if not cpu_pool_constraints_match(pool.cpu_model, requested_model, constraints.get("cpu_architecture")):
        raise ValidationError("处理器型号请求不符合用户资源池限制")


class SubmissionUnitOfWork:
    """提交工作单元：项目/用户双层额度 CAS 预留、任务创建与 outbox 事件同事务。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """要求传入精确类型的 DataClient，防止误用鸭子类型对象。"""
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    @staticmethod
    def _single(repository, query: DataQuery, *, label: str) -> RecordDTO | None:
        """校验单行响应形状并返回记录；无命中返回 None。"""
        page = repository.list(query)
        if type(page) is not PageDTO or page.total not in {0, 1} or len(page.records) != page.total:
            raise ValueError(f"{label} 查询响应无效")
        return page.records[0] if page.records else None

    def _replay(self, write: SubmissionWrite, repository) -> SubmittedJobRecord | None:
        """按幂等键核对既有任务；归属不符或意图不同抛错，一致返回重放结果。"""
        existing = self._single(repository, DataQuery(
            filters=(DataFilter("idempotency_key", "eq", write.idempotency_key),),
            page_size=1,
            select=tuple(sorted(_JOB_RESULT_FIELDS)),
        ), label="TrainingJob 幂等")
        if existing is None:
            return None
        existing_result = SubmittedJobRecord.from_dto(existing)
        if (
            existing_result.project_id != write.project_id
            or existing_result.submitted_by_user_id != write.submitted_by_user_id
        ):
            raise IDORError("幂等键不属于当前提交者或项目")
        fingerprint = existing.fields['repro_bundle_json'].get(SUBMISSION_INTENT_FIELD)
        if fingerprint is not None:
            if fingerprint != write.intent_fingerprint():
                raise Conflict('幂等键已被不同提交请求使用')
        else:
            expected = {key: value for key, value in write.job_values.items() if key not in _RUNTIME_FIELDS}
            previous = self._single(repository, DataQuery(
                filters=(DataFilter('idempotency_key', 'eq', write.idempotency_key),),
                page_size=1, select=tuple(sorted(expected)),
            ), label='TrainingJob 历史提交意图')
            if previous is None or set(previous.fields) != set(expected):
                raise Conflict('历史提交意图无法核对，请查看已有任务')
            actual = dict(previous.fields)
            for key in ('estimated_gpu_hours',):
                if key in actual:
                    actual[key] = _decimal(actual[key], field=key)
            if _submission_fingerprint(actual) != _submission_fingerprint(expected):
                raise Conflict('幂等键已被不同提交请求使用')
        return existing_result

    def submit(self, write: SubmissionWrite) -> SubmittedJobRecord:
        """提交任务：CAS 冲突时最多重试 5 次，期间命中幂等重放则直接返回。"""
        # 不同训练提交可能同时读到同一项目/用户资源池的版本。Host 将冲突
        # 事务完整回滚；在新事务里重新读取额度和引用，不能只重试单个更新。
        for attempt in range(5):
            try:
                return self._submit_once(write)
            except PluginConflictError as exc:
                replay = self._replay(write, self.__data.repository("TrainingJob"))
                if replay is not None:
                    return replay
                if attempt == 4:
                    raise Conflict("训练任务提交遇到并发更新，请重试") from exc
        raise AssertionError("unreachable submission retry")

    def _submit_once(self, write: SubmissionWrite) -> SubmittedJobRecord:
        """在自开事务中执行单次提交。"""
        with self.__data.transaction() as transaction:
            return self.submit_in(transaction, write)

    def submit_in(self, transaction, write: SubmissionWrite) -> SubmittedJobRecord:
        """在调用方持有的 Host 事务内执行提交：幂等核对、双层额度 CAS 预留与事件写入。"""
        if type(write) is not SubmissionWrite:
            raise TypeError("write 类型无效")
        estimated = _decimal(write.estimated_gpu_hours, field="estimated_gpu_hours")
        gpu_request = write.job_values.get("gpu_request_json") if isinstance(
            write.job_values, Mapping,
        ) else None
        is_cpu_task = isinstance(gpu_request, Mapping) and gpu_request.get("kind") == "cpu"
        if estimated < 0 or (estimated == 0) != is_cpu_task or not write.idempotency_key:
            raise ValueError("提交额度或幂等键无效")
        jobs = transaction.repository("TrainingJob")
        replay = self._replay(write, jobs)
        if replay is not None:
            return replay

        projects = transaction.repository("Project")
        project_dto = projects.get_for_update(
            key=RecordKey(str(write.project_id)), select=tuple(sorted(_PROJECT_FIELDS)),
        )
        replay = self._replay(write, jobs)
        if replay is not None:
            return replay
        if project_dto is None:
            raise NotFound("项目不存在")
        project = ProjectBudgetRecord.from_dto(project_dto)
        from ..services.project_deletion_saga import assert_no_pending_intent
        assert_no_pending_intent(transaction, project.id)
        if project.archived:
            raise InvalidStateTransition(current="archived", requested="submit")
        if not is_cpu_task:
            if project.over_committed:
                raise OverCommittedError(project_id=project.id)
            remaining_project = project.total - project.used - project.reserved
            if estimated > remaining_project:
                raise InsufficientProjectQuota(requested=estimated, remaining=remaining_project)

        pools = transaction.repository("UserResourcePool")
        pool_dto = self._single(pools, DataQuery(
            filters=(DataFilter("user_id", "eq", project.budget_source_user_id),),
            page_size=1,
            select=tuple(sorted(_POOL_FIELDS)),
        ), label="UserResourcePool")
        if pool_dto is None:
            raise InsufficientUserQuota(requested=estimated, remaining=Decimal("0"))
        pool = UserPoolBudgetRecord.from_dto(pool_dto)
        if not is_cpu_task and pool.total is not None:
            remaining_user = pool.total - pool.used - pool.reserved
            if estimated > remaining_user:
                raise InsufficientUserQuota(requested=estimated, remaining=remaining_user)
        _validate_resource_limits(pool, write)

        if estimated > 0:
            projects.update(
                RecordKey(project.id),
                UpdateRecord({"pool_reserved_gpu_hours": project.reserved + estimated}),
                expected_version=project.version,
                select=("pool_reserved_gpu_hours", "version"),
            )
            pools.update(
                RecordKey(pool.id),
                UpdateRecord({"reserved_this_cycle": pool.reserved + estimated}),
                expected_version=pool.version,
                select=("reserved_this_cycle", "version"),
            )
        job_values = dict(write.job_values)
        from ..services.job_deletion import touch_submission_references, touch_project_scope, assert_experiment_scope
        if estimated == 0:
            touch_project_scope(transaction, project_id=str(write.project_id),
                                experiment_id=str(job_values["experiment_id"]))
        else:
            assert_experiment_scope(transaction, project_id=str(write.project_id),
                                    experiment_id=str(job_values["experiment_id"]))
        touch_submission_references(transaction, job_values, str(write.project_id))
        job_values['repro_bundle_json'] = {
            **dict(job_values['repro_bundle_json']), SUBMISSION_INTENT_FIELD: write.intent_fingerprint(),
        }
        job = jobs.create(
            CreateRecord(job_values),
            idempotency_key=write.idempotency_key,
            select=tuple(sorted(_JOB_RESULT_FIELDS)),
        )
        result = SubmittedJobRecord.from_dto(job)
        transaction.repository("JobOutboxEvent").create(
            CreateRecord({
                "aggregate_id": result.id,
                "project_id": write.project_id,
                "event_type": "training.job.submitted",
                "payload_json": {
                    **dict(write.outbox_payload),
                    "job_id": result.id,
                },
                "published": False,
            }),
            idempotency_key=f"job-submitted:{write.idempotency_key}",
            select=("event_type",),
        )
        return result


__all__ = (
    "ProjectBudgetRecord",
    "SubmissionUnitOfWork",
    "SubmissionWrite",
    "SubmittedJobRecord",
    "UserPoolBudgetRecord",
)
