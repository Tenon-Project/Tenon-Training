"""Declared persistence for projects, memberships, user pools, and reset history."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from src.plugin_sdk.data import (
    CreateRecord, DataFilter, DataPredicate, DataQuery, DataSort, NamedQueryRequest,
    PageDTO, RecordKey, UpdateRecord,
)
from src.plugin_sdk.errors import PluginConflictError

from ..dtos import ProjectDTO
from ..resource_pool_bindings import ResourcePoolBinding, stored_pool_bindings
from .reliable_output_retention import assert_no_reliable_output, purge_guarded_owned_job_objects


_PROJECT_FIELDS = (
    "name", "slug", "description", "owner_user_id", "group_id",
    "budget_source_user_id", "pool_total_gpu_hours", "pool_used_gpu_hours",
    "pool_reserved_gpu_hours", "agent_auto_approve_threshold_gpu_hours", "archived",
    "over_committed", "default_image", "default_resource_pool_slug",
    "default_resource_pool_name", "default_resource_pools_json", "resource_pool_slugs", "created_by_id", "created_at", "updated_at",
    "version", "idempotency_key",
)
_PROJECT_CREATION_INTENT_FIELDS = ('idempotency_key', 'project_id', 'actor_user_id', 'fingerprint')


def _creation_decimal(value: Decimal, *, negative_zero: bool = False) -> str:
    if not value.is_finite():
        raise ValueError('项目额度必须是有限数值')
    if value.is_zero():
        return '-0' if negative_zero else '0'
    sign, digits, exponent = value.as_tuple()
    parts = list(digits)
    exponent = int(exponent)
    while parts[-1] == 0:
        parts.pop()
        exponent += 1
    return str(Decimal((sign, tuple(parts), exponent)))


def _creation_fingerprint(values: dict[str, object], *, negative_zero_keys: frozenset[str] = frozenset()) -> str:
    """规范化创建意图，不依赖后续可变的项目展示字段。"""
    canonical = {key: _creation_decimal(value, negative_zero=key in negative_zero_keys) if isinstance(value, Decimal) else value
                 for key, value in values.items()}
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(',', ':'),
        ensure_ascii=False, allow_nan=False).encode('utf-8')).hexdigest()
_MEMBER_FIELDS = (
    "project_id", "user_id", "role", "created_at", "version", "idempotency_key",
)
_POOL_FIELDS = (
    "user_id", "total_gpu_hours_per_month", "cpu_cores_limit", "cpu_model",
    "memory_gb_limit", "storage_gb_limit", "runner_kind_limit",
    "gpu_cards_limit", "runtime_instances_limit", "training_concurrency_limit",
    "workspace_concurrency_limit", "gpu_quotas_json", "runtime_instance_quotas_json",
    "storage_quotas_json", "last_reset_at",
    "used_this_cycle", "reserved_this_cycle", "created_at", "updated_at", "version",
    "idempotency_key",
)
_RESET_FIELDS = (
    "user_id", "trigger", "reset_at", "cycle_start", "previous_used_this_cycle",
    "previous_reserved_this_cycle", "admin_user_id", "created_at", "version",
    "idempotency_key",
)

_PROJECT_LIST_MEMBER_COUNT_QUERY = "project_list_member_count_by_project"
_PROJECT_LIST_EXPERIMENT_COUNT_QUERY = "project_list_experiment_count_by_project"
_PROJECT_LIST_ACTIVE_JOB_COUNT_QUERY = "project_list_active_job_count_by_project"
_PROJECT_LIST_JOB_COUNT_QUERY = "project_list_job_count_by_project"
_PROJECT_LIST_QUEUED_JOB_COUNT_QUERY = "project_list_queued_job_count_by_project"
_PROJECT_LIST_COMPLETED_JOB_COUNT_QUERY = "project_list_completed_job_count_by_project"
_PROJECT_LIST_ERROR_JOB_COUNT_QUERY = "project_list_error_job_count_by_project"
_PROJECT_LIST_LATEST_TERMINAL_SUBMISSION_QUERY = "project_list_latest_terminal_submission_by_project"
_PROJECT_LIST_BATCH_SIZE = 200


@dataclass(frozen=True, slots=True)
class UserPoolQuotaExceeded(Exception):
    requested: Decimal
    remaining: Decimal


class ActiveProjectJobs(Exception):
    pass


def _key(prefix: str, *values: object) -> str:
    digest = hashlib.sha256("\0".join(str(value) for value in values).encode()).hexdigest()
    return f"{prefix}:{digest}"


def _time(value: object) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _decimal(value: object) -> Decimal:
    return Decimal(str(value or "0"))


def _pool_limits(pool: "UserPoolRecord | None") -> dict[str, object]:
    if pool is None:
        return {
            "cpu_cores_limit": None, "cpu_model": "", "memory_gb_limit": None,
            "storage_gb_limit": None, "runner_kind_limit": "",
            "gpu_cards_limit": None, "runtime_instances_limit": None,
            "training_concurrency_limit": None, "workspace_concurrency_limit": None,
            "gpu_quotas": [], "runtime_instance_quotas": [], "storage_quotas": [],
        }
    return {
        "cpu_cores_limit": pool.cpu_cores_limit,
        "cpu_model": pool.cpu_model,
        "memory_gb_limit": (
            str(pool.memory_gb_limit) if pool.memory_gb_limit is not None else None
        ),
        "storage_gb_limit": (
            str(pool.storage_gb_limit) if pool.storage_gb_limit is not None else None
        ),
        "runner_kind_limit": pool.runner_kind_limit,
        "gpu_cards_limit": pool.gpu_cards_limit,
        "runtime_instances_limit": pool.runtime_instances_limit,
        "training_concurrency_limit": pool.training_concurrency_limit,
        "workspace_concurrency_limit": pool.workspace_concurrency_limit,
        "gpu_quotas": list(pool.gpu_quotas_json),
        "runtime_instance_quotas": list(pool.runtime_instance_quotas_json),
        "storage_quotas": list(pool.storage_quotas_json),
    }


def _one(repository, filters, fields, *, ordering=()):
    page = repository.list(DataQuery(
        filters=tuple(filters), ordering=tuple(ordering), page_size=1, select=tuple(fields),
    ))
    return page.records[0] if page.records else None


def _all(
    repository, *, filters=(), predicate=None, ordering=(), fields=(), max_rows=10_000,
):
    rows = []
    page_no = 1
    while True:
        page = repository.list(DataQuery(
            filters=tuple(filters), predicate=predicate, ordering=tuple(ordering), page=page_no,
            page_size=min(200, max_rows), select=tuple(fields),
        ))
        if page.total > max_rows or len(page.records) != min(200, page.total - len(rows)):
            raise ValueError("项目管理查询范围超限或已变化")
        rows.extend(page.records)
        if len(rows) >= page.total:
            return tuple(rows)
        if len(rows) >= max_rows:
            raise ValueError(f"项目管理声明式读取超过上限 {max_rows}")
        page_no += 1


def _batches(values: tuple[str, ...], *, size: int = _PROJECT_LIST_BATCH_SIZE):
    for start in range(0, len(values), size):
        yield values[start:start + size]


def _delete_rows(
    transaction, model: str, *, filters=(), predicate=None, select=(), max_rows=100_000,
) -> int:
    repository = transaction.repository(model)
    values = _all(
        repository, filters=filters, predicate=predicate, fields=select,
        max_rows=max_rows,
    )
    if model == "EnvPresetVersion":
        from .wheelhouses import retire_dependencies
        retire_dependencies(transaction, tuple(str(value.key.id) for value in values))
    for value in values:
        repository.delete(RecordKey(value.key.id), expected_version=value.version)
    return len(values)


@dataclass(frozen=True, slots=True)
class ProjectRecord:
    id: str
    name: str
    slug: str
    description: str
    owner_user_id: int
    group_id: int | None
    budget_source_user_id: int
    pool_total_gpu_hours: Decimal
    pool_used_gpu_hours: Decimal
    pool_reserved_gpu_hours: Decimal
    agent_auto_approve_threshold_gpu_hours: Decimal | None
    archived: bool
    over_committed: bool
    default_image: str
    default_resource_pool_slug: str
    default_resource_pool_name: str
    created_by_id: int
    created_at: datetime | None
    updated_at: datetime | None
    version: int
    default_resource_pools: tuple[ResourcePoolBinding, ...] = ()

    @property
    def resource_pool_bindings(self) -> tuple[ResourcePoolBinding, ...]:
        return self.default_resource_pools or stored_pool_bindings(None, self.default_resource_pool_slug, self.default_resource_pool_name)

    @property
    def resource_pool_slugs(self) -> tuple[str, ...]:
        return tuple(pool.slug for pool in self.resource_pool_bindings)

    @classmethod
    def from_dto(cls, value):
        fields = value.fields
        if set(fields) != set(_PROJECT_FIELDS) or fields["version"] != value.version:
            raise ValueError("Project Host 返回字段无效")
        snapshots = fields.get("default_resource_pools_json")
        slugs = fields.get("resource_pool_slugs")
        if slugs:
            if not isinstance(slugs, (list, tuple)) or not all(isinstance(slug, str) for slug in slugs):
                raise ValueError("项目资源池标识无效")
            if not snapshots:
                snapshots = [{"slug": slug, "name": slug} for slug in slugs]
            if list(slugs) != [row["slug"] for row in snapshots]:
                raise ValueError("项目资源池快照与绑定不一致")
        threshold = fields["agent_auto_approve_threshold_gpu_hours"]
        return cls(
            str(value.key.id), str(fields["name"]), str(fields["slug"] or ""),
            str(fields["description"] or ""), int(fields["owner_user_id"]),
            int(fields["group_id"]) if fields["group_id"] is not None else None,
            int(fields["budget_source_user_id"]), _decimal(fields["pool_total_gpu_hours"]),
            _decimal(fields["pool_used_gpu_hours"]),
            _decimal(fields["pool_reserved_gpu_hours"]),
            _decimal(threshold) if threshold is not None else None,
            bool(fields["archived"]), bool(fields["over_committed"]),
            str(fields["default_image"] or ""),
            str(fields["default_resource_pool_slug"] or ""),
            str(fields["default_resource_pool_name"] or ""),
            int(fields["created_by_id"]),
            _time(fields["created_at"]), _time(fields["updated_at"]), value.version,
            stored_pool_bindings(snapshots, str(fields["default_resource_pool_slug"] or ""), str(fields["default_resource_pool_name"] or "")),
        )

    def to_dto(self) -> ProjectDTO:
        if self.created_at is None or self.updated_at is None:
            raise ValueError("Project 时间字段缺失")
        return ProjectDTO(
            id=self.id, name=self.name, slug=self.slug, description=self.description,
            owner_user_id=self.owner_user_id, group_id=self.group_id,
            budget_source_user_id=self.budget_source_user_id,
            pool_total_gpu_hours=self.pool_total_gpu_hours,
            pool_used_gpu_hours=self.pool_used_gpu_hours,
            pool_reserved_gpu_hours=self.pool_reserved_gpu_hours,
            agent_auto_approve_threshold_gpu_hours=self.agent_auto_approve_threshold_gpu_hours,
            archived=self.archived, over_committed=self.over_committed,
            default_image=self.default_image,
            default_resource_pool_slug=self.default_resource_pool_slug,
            default_resource_pool_name=self.default_resource_pool_name,
            default_resource_pools=self.resource_pool_bindings,
            created_by_id=self.created_by_id,
            created_at=self.created_at, updated_at=self.updated_at,
        )


@dataclass(frozen=True, slots=True)
class ProjectMemberRecord:
    id: str
    project_id: str
    user_id: int
    role: str
    created_at: datetime | None
    version: int

    @classmethod
    def from_dto(cls, value):
        fields = value.fields
        if set(fields) != set(_MEMBER_FIELDS) or fields["version"] != value.version:
            raise ValueError("ProjectMember Host 返回字段无效")
        return cls(
            str(value.key.id), str(fields["project_id"]), int(fields["user_id"]),
            str(fields["role"]), _time(fields["created_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class UserPoolRecord:
    id: str
    user_id: int
    total_gpu_hours_per_month: Decimal | None
    cpu_cores_limit: int | None
    cpu_model: str
    memory_gb_limit: Decimal | None
    storage_gb_limit: Decimal | None
    runner_kind_limit: str
    gpu_cards_limit: int | None
    runtime_instances_limit: int | None
    training_concurrency_limit: int | None
    workspace_concurrency_limit: int | None
    gpu_quotas_json: list
    runtime_instance_quotas_json: list
    storage_quotas_json: list
    last_reset_at: datetime | None
    used_this_cycle: Decimal
    reserved_this_cycle: Decimal
    created_at: datetime | None
    updated_at: datetime | None
    version: int

    @classmethod
    def from_dto(cls, value):
        fields = value.fields
        if set(fields) != set(_POOL_FIELDS) or fields["version"] != value.version:
            raise ValueError("UserResourcePool Host 返回字段无效")
        def optional_decimal(name: str) -> Decimal | None:
            return _decimal(fields[name]) if fields[name] is not None else None

        return cls(
            str(value.key.id), int(fields["user_id"]),
            optional_decimal("total_gpu_hours_per_month"),
            int(fields["cpu_cores_limit"]) if fields["cpu_cores_limit"] is not None else None,
            str(fields["cpu_model"] or ""), optional_decimal("memory_gb_limit"),
            optional_decimal("storage_gb_limit"), str(fields["runner_kind_limit"] or ""),
            int(fields["gpu_cards_limit"]) if fields["gpu_cards_limit"] is not None else None,
            int(fields["runtime_instances_limit"]) if fields["runtime_instances_limit"] is not None else None,
            int(fields["training_concurrency_limit"]) if fields["training_concurrency_limit"] is not None else None,
            int(fields["workspace_concurrency_limit"]) if fields["workspace_concurrency_limit"] is not None else None,
            list(fields["gpu_quotas_json"] or []), list(fields["runtime_instance_quotas_json"] or []),
            list(fields["storage_quotas_json"] or []),
            _time(fields["last_reset_at"]), _decimal(fields["used_this_cycle"]),
            _decimal(fields["reserved_this_cycle"]), _time(fields["created_at"]),
            _time(fields["updated_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class UserPoolResetRecord:
    id: str
    user_id: int
    trigger: str
    reset_at: datetime | None
    cycle_start: datetime | None
    previous_used_this_cycle: Decimal
    previous_reserved_this_cycle: Decimal
    admin_user_id: int
    created_at: datetime | None
    version: int

    @classmethod
    def from_dto(cls, value):
        fields = value.fields
        if set(fields) != set(_RESET_FIELDS) or fields["version"] != value.version:
            raise ValueError("UserPoolResetRecord Host 返回字段无效")
        return cls(
            str(value.key.id), int(fields["user_id"]), str(fields["trigger"]),
            _time(fields["reset_at"]), _time(fields["cycle_start"]),
            _decimal(fields["previous_used_this_cycle"]),
            _decimal(fields["previous_reserved_this_cycle"]),
            int(fields["admin_user_id"]), _time(fields["created_at"]), value.version,
        )


class ProjectManagementRepository:
    __slots__ = ("__data",)

    def __init__(self, data) -> None:
        self.__data = data

    def project(self, project_id: str):
        value = _one(
            self.__data.repository("Project"),
            (DataFilter("id", "eq", project_id),), _PROJECT_FIELDS,
        )
        return None if value is None else ProjectRecord.from_dto(value)

    def member(self, project_id: str, user_id: int):
        value = _one(self.__data.repository("ProjectMember"), (
            DataFilter("project_id", "eq", project_id), DataFilter("user_id", "eq", user_id),
        ), _MEMBER_FIELDS)
        return None if value is None else ProjectMemberRecord.from_dto(value)

    def members(self, project_id: str):
        values = _all(
            self.__data.repository("ProjectMember"),
            filters=(DataFilter("project_id", "eq", project_id),),
            ordering=(DataSort("user_id"), DataSort("id")), fields=_MEMBER_FIELDS,
        )
        return tuple(ProjectMemberRecord.from_dto(value) for value in values)

    def members_for_projects(
        self, project_ids: tuple[str, ...], user_id: int,
    ) -> dict[str, ProjectMemberRecord]:
        """一次读取当前用户在一页项目中的成员角色。

        ``ProjectMember(project_id, user_id)`` 有唯一约束；按页分批既避免逐行
        查询，每批最多传入 200 个项目。
        """
        ids = tuple(dict.fromkeys(str(item) for item in project_ids if str(item)))
        if not ids or int(user_id) <= 0:
            return {}
        result: dict[str, ProjectMemberRecord] = {}
        target = self.__data.repository("ProjectMember")
        for batch in _batches(ids):
            values = _all(
                target,
                filters=(
                    DataFilter("project_id", "in", batch),
                    DataFilter("user_id", "eq", int(user_id)),
                ),
                fields=_MEMBER_FIELDS,
                max_rows=len(batch),
            )
            for value in values:
                record = ProjectMemberRecord.from_dto(value)
                result[record.project_id] = record
        return result

    def project_page(self, *, user_id: int, is_superuser: bool, page: int, page_size: int):
        filters = ()
        if not is_superuser:
            memberships = _all(
                self.__data.repository("ProjectMember"),
                filters=(DataFilter("user_id", "eq", user_id),), fields=_MEMBER_FIELDS,
                max_rows=10_000,
            )
            project_ids = tuple(str(value.fields["project_id"]) for value in memberships)
            if not project_ids:
                return (), 0
            filters = (DataFilter("id", "in", project_ids),)
        result = self.__data.repository("Project").list(DataQuery(
            filters=filters,
            ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
            page=page, page_size=page_size, select=_PROJECT_FIELDS,
        ))
        return tuple(ProjectRecord.from_dto(value) for value in result.records), result.total

    def project_list_stats(self, project_ids: tuple[str, ...], *, include_activity_status: bool = True) -> dict[str, dict[str, object]]:
        """批量聚合一页项目的成员、实验和任务状态计数。

        分组命名查询由模型 access 契约冻结，避免每个项目分别读取任务。
        ``job_status_counts`` 只投影任务状态，不把项目归档/额度状态混入视觉稿
        的运行状态；活动任务仍严格使用 ``JobState.ACTIVE`` 的既有语义。
        """
        from ..models import JobState

        ids = tuple(dict.fromkeys(str(item) for item in project_ids if str(item)))
        result = {
            project_id: {
                "member_count": 0,
                "experiment_count": 0,
                "running_job_count": 0,
                "total_job_count": 0,
                "queued_job_count": 0,
                "completed_job_count": 0,
                "error_job_count": 0,
                "latest_failed_submission": None,
                "latest_nonfailed_submission": None,
                "job_status_counts": {
                    "running": 0, "queued": 0, "completed": 0, "error": 0,
                },
            }
            for project_id in ids
        }
        if not ids:
            return result

        def fill_grouped_counts(target, query_name: str, field: str, filters) -> None:
            response = target.query_named(NamedQueryRequest(
                name=query_name,
                filters=DataPredicate.all_of(*filters),
            ))
            if not isinstance(response, PageDTO):
                raise ValueError(f"{query_name} Host 返回无效")
            for value in response.records:
                project_id = str(value.fields.get("project_id") or "")
                count = value.fields.get("value")
                if project_id not in result or type(count) is not int or count < 0:
                    raise ValueError(f"{query_name} Host 返回分组计数无效")
                result[project_id][field] = count

        def fill_latest_submission(project_filter, states, field: str) -> None:
            response = self.__data.repository("TrainingJob").query_named(NamedQueryRequest(
                name=_PROJECT_LIST_LATEST_TERMINAL_SUBMISSION_QUERY,
                filters=DataPredicate.all_of(project_filter, DataFilter("state", "in", states)),
            ))
            if not isinstance(response, PageDTO):
                raise ValueError("项目最新任务时间聚合无效")
            for value in response.records:
                project_id = str(value.fields.get("project_id") or "")
                raw = value.fields.get("value")
                if project_id not in result or not isinstance(raw, str):
                    raise ValueError("项目最新任务时间聚合无效")
                latest = datetime.fromisoformat(raw)
                if latest.tzinfo is None:
                    raise ValueError("项目最新任务时间缺少时区")
                result[project_id][field] = latest

        for batch in _batches(ids):
            project_filter = DataFilter("project_id", "in", batch)
            if include_activity_status:
                fill_latest_submission(project_filter, (JobState.FAILED,), "latest_failed_submission")
                fill_latest_submission(project_filter, (JobState.COMPLETED, JobState.CANCELLED, JobState.PREEMPTED), "latest_nonfailed_submission")
            fill_grouped_counts(
                self.__data.repository("ProjectMember"),
                _PROJECT_LIST_MEMBER_COUNT_QUERY,
                "member_count",
                (project_filter,),
            )
            fill_grouped_counts(
                self.__data.repository("Experiment"),
                _PROJECT_LIST_EXPERIMENT_COUNT_QUERY,
                "experiment_count",
                (project_filter,),
            )
            fill_grouped_counts(
                self.__data.repository("TrainingJob"),
                _PROJECT_LIST_ACTIVE_JOB_COUNT_QUERY,
                "running_job_count",
                (
                    project_filter,
                    DataFilter("state", "in", tuple(sorted(JobState.ACTIVE))),
                ),
            )
            fill_grouped_counts(
                self.__data.repository("TrainingJob"),
                _PROJECT_LIST_QUEUED_JOB_COUNT_QUERY,
                "queued_job_count",
                (
                    project_filter,
                    DataFilter(
                        "state", "in", (
                            JobState.QUEUED,
                            JobState.PENDING_APPROVAL,
                            JobState.PENDING_APPROVAL_UNAVAILABLE,
                            JobState.BLOCKED_NO_RUNNER,
                        ),
                    ),
                ),
            )
            fill_grouped_counts(
                self.__data.repository("TrainingJob"),
                _PROJECT_LIST_COMPLETED_JOB_COUNT_QUERY,
                "completed_job_count",
                (project_filter, DataFilter("state", "eq", JobState.COMPLETED)),
            )
            fill_grouped_counts(
                self.__data.repository("TrainingJob"),
                _PROJECT_LIST_ERROR_JOB_COUNT_QUERY,
                "error_job_count",
                (
                    project_filter,
                    # 只统计真正失败的任务。PREEMPTED 是资源竞争下的正常调度
                    # 结果（低优先级任务让位），把它算进 error 会让一个完全
                    # 合规、正常被抢占的项目在列表页显示「异常」并触发红色告警。
                    # 查询声明只允许 state 的 `in` 过滤，故仍用 in 单元素集合。
                    DataFilter("state", "in", (JobState.FAILED,)),
                ),
            )
            fill_grouped_counts(
                self.__data.repository("TrainingJob"),
                _PROJECT_LIST_JOB_COUNT_QUERY,
                "total_job_count",
                (project_filter,),
            )
        for counts in result.values():
            status_counts = counts["job_status_counts"]
            if not isinstance(status_counts, dict):
                raise ValueError("项目列表任务状态聚合无效")
            status_counts["running"] = int(counts["running_job_count"])
            status_counts["queued"] = int(counts["queued_job_count"])
            status_counts["completed"] = int(counts["completed_job_count"])
            status_counts["error"] = int(counts["error_job_count"])
        return result

    def user_pool(self, user_id: int):
        value = _one(
            self.__data.repository("UserResourcePool"),
            (DataFilter("user_id", "eq", user_id),), _POOL_FIELDS,
        )
        return None if value is None else UserPoolRecord.from_dto(value)

    def user_pool_page(self, *, page: int, page_size: int):
        result = self.__data.repository("UserResourcePool").list(DataQuery(
            ordering=(DataSort("user_id"), DataSort("id")), page=page,
            page_size=page_size, select=_POOL_FIELDS,
        ))
        return tuple(UserPoolRecord.from_dto(value) for value in result.records), result.total

    def update_user_pool(
        self, *, user_id: int, changes: dict, actor_user_id: int,
    ) -> tuple[UserPoolRecord | None, UserPoolRecord]:
        with self.__data.transaction() as transaction:
            pools = transaction.repository("UserResourcePool")
            current_value = _one(
                pools, (DataFilter("user_id", "eq", user_id),), _POOL_FIELDS,
            )
            previous = None
            if current_value is None:
                created_values = {
                    "user_id": user_id, "total_gpu_hours_per_month": Decimal("0"),
                    "cpu_cores_limit": None, "cpu_model": "", "memory_gb_limit": None,
                    "storage_gb_limit": None, "runner_kind_limit": "",
                    "gpu_cards_limit": None, "runtime_instances_limit": None,
                    "training_concurrency_limit": None, "workspace_concurrency_limit": None,
                    "gpu_quotas_json": [], "runtime_instance_quotas_json": [],
                    "storage_quotas_json": [],
                    "used_this_cycle": Decimal("0"),
                    "reserved_this_cycle": Decimal("0"), **changes,
                }
                current_value = pools.create(
                    CreateRecord(created_values),
                    idempotency_key=_key("user-pool", user_id), select=_POOL_FIELDS,
                )
            else:
                previous = UserPoolRecord.from_dto(current_value)
                if changes:
                    current_value = pools.update(
                        RecordKey(previous.id), UpdateRecord(changes),
                        expected_version=previous.version, select=_POOL_FIELDS,
                    )
            current = UserPoolRecord.from_dto(current_value)
            transaction.repository("JobOutboxEvent").create(
                CreateRecord({
                    "aggregate_id": str(uuid.uuid4()), "project_id": None,
                    "event_type": "training.user_pool.updated",
                    "payload_json": {
                        "target_user_id": user_id,
                        "previous_total_gpu_hours_per_month": (
                            str(previous.total_gpu_hours_per_month)
                            if previous and previous.total_gpu_hours_per_month is not None else None
                        ),
                        "new_total_gpu_hours_per_month": (
                            str(current.total_gpu_hours_per_month)
                            if current.total_gpu_hours_per_month is not None else None
                        ),
                        "previous_limits": _pool_limits(previous),
                        "new_limits": _pool_limits(current),
                        "admin_user_id": actor_user_id,
                    }, "published": False,
                }), idempotency_key=_key("user-pool-updated", current.id, current.version),
                select=("event_type",),
            )
            return previous, current

    def reset_user_pool(
        self, *, pool: UserPoolRecord, reset_at: datetime, trigger: str,
        actor_user_id: int, cycle_start: datetime | None,
    ) -> UserPoolRecord:
        with self.__data.transaction() as transaction:
            pools = transaction.repository("UserResourcePool")
            updated_value = pools.update(
                RecordKey(pool.id),
                UpdateRecord({"used_this_cycle": Decimal("0"), "last_reset_at": reset_at}),
                expected_version=pool.version, select=_POOL_FIELDS,
            )
            updated = UserPoolRecord.from_dto(updated_value)
            transaction.repository("UserPoolResetRecord").create(
                CreateRecord({
                    "user_id": pool.user_id, "trigger": trigger, "reset_at": reset_at,
                    "cycle_start": cycle_start,
                    "previous_used_this_cycle": pool.used_this_cycle,
                    "previous_reserved_this_cycle": pool.reserved_this_cycle,
                    "admin_user_id": actor_user_id,
                }), idempotency_key=_key(
                    "user-pool-reset", pool.user_id, trigger, reset_at.isoformat(),
                ), select=_RESET_FIELDS,
            )
            if trigger == "manual":
                transaction.repository("JobOutboxEvent").create(
                    CreateRecord({
                        "aggregate_id": str(uuid.uuid4()), "project_id": None,
                        "event_type": "training.user_pool.cycle_reset",
                        "payload_json": {
                            "target_user_id": pool.user_id,
                            "previous_used_this_cycle": str(pool.used_this_cycle),
                            "previous_reserved_this_cycle": str(pool.reserved_this_cycle),
                            "carried_reserved_this_cycle": str(pool.reserved_this_cycle),
                            "admin_user_id": actor_user_id, "trigger": trigger,
                        }, "published": False,
                    }), idempotency_key=_key(
                        "user-pool-cycle-reset", pool.user_id, updated.version,
                    ), select=("event_type",),
                )
            return updated

    def reset_user_pools_batch(
        self, *, pools: tuple[UserPoolRecord, ...], reset_at: datetime,
        cycle_start: datetime,
    ) -> int:
        if not pools:
            return 0
        with self.__data.transaction() as transaction:
            pool_repository = transaction.repository("UserResourcePool")
            reset_repository = transaction.repository("UserPoolResetRecord")
            for pool in pools:
                pool_repository.update(
                    RecordKey(pool.id),
                    UpdateRecord({
                        "used_this_cycle": Decimal("0"), "last_reset_at": reset_at,
                    }),
                    expected_version=pool.version, select=_POOL_FIELDS,
                )
                reset_repository.create(
                    CreateRecord({
                        "user_id": pool.user_id, "trigger": "auto", "reset_at": reset_at,
                        "cycle_start": cycle_start,
                        "previous_used_this_cycle": pool.used_this_cycle,
                        "previous_reserved_this_cycle": pool.reserved_this_cycle,
                        "admin_user_id": 0,
                    }),
                    idempotency_key=_key(
                        "user-pool-reset", pool.user_id, "auto", cycle_start.isoformat(),
                    ),
                    select=_RESET_FIELDS,
                )
        return len(pools)

    def stale_user_pools(self, cycle_start: datetime):
        values = _all(
            self.__data.repository("UserResourcePool"),
            fields=_POOL_FIELDS, ordering=(DataSort("user_id"), DataSort("id")),
            max_rows=10_000,
            predicate=DataPredicate.any_of(
                DataFilter("last_reset_at", "is_null", True),
                DataFilter("last_reset_at", "lt", cycle_start),
            ),
        )
        return tuple(UserPoolRecord.from_dto(value) for value in values)

    def reset_records_page(
        self, *, user_id: int | None, page: int, page_size: int,
    ):
        filters = () if user_id is None else (DataFilter("user_id", "eq", user_id),)
        result = self.__data.repository("UserPoolResetRecord").list(DataQuery(
            filters=filters,
            ordering=(DataSort("reset_at", "desc"), DataSort("id", "desc")),
            page=page, page_size=page_size, select=_RESET_FIELDS,
        ))
        return (
            tuple(UserPoolResetRecord.from_dto(value) for value in result.records),
            result.total,
        )

    def assert_project_delete_ready(self, project_id: str, *, approved_workspace_scope: tuple = ()) -> None:
        """Explain current blockers before creating a destructive approval."""
        from ..exceptions import Conflict
        from ..services.job_deletion import assert_scope_independent_assets
        assert_scope_independent_assets(self.__data, project_id=project_id, include_assets=True,
                                        approved_workspace_scope=approved_workspace_scope)
        active_jobs = self.__data.repository("TrainingJob").list(DataQuery(
            predicate=DataPredicate.all_of(
                DataFilter("project_id", "eq", project_id),
                DataPredicate.negate(DataFilter("state", "in", ("completed", "failed", "cancelled", "preempted"))),
            ), page_size=1, select=("state",),
        ))
        if active_jobs.records:
            raise Conflict("项目下仍有未结束任务，请先停止或等待任务结束")

    def delete_project_tree(
        self, project: ProjectRecord, *, approval_id: str, actor_user_id: int,
        include_assets: bool,
        approved_workspace_scope: tuple = (),
        approval_repository_scope: tuple = (),
        deletion_approval_id: str = "",
        dry_run: bool = False,
        workspace_usage_scope: tuple = (),
        expected_asset_digest: str = "",
    ) -> None:
        from .deletion_batches import delete_unversioned, scan_jobs

        terminal_states = ("completed", "failed", "cancelled", "preempted")
        from ..exceptions import Conflict
        from ..services.job_deletion import (touch_project_scope, assert_scope_independent_assets,
                                             assert_scope_no_retained_artifacts, delete_project_assets,
                                             retire_project_artifacts)
        with self.__data.transaction() as transaction:
            parent_version=touch_project_scope(transaction,project_id=project.id,expected_version=project.version,
                                               deletion_approval_id=deletion_approval_id)
            if expected_asset_digest:
                from ..services.project_delete_preview import assert_asset_digest
                assert_asset_digest(transaction, project.id, expected_asset_digest)
            if workspace_usage_scope:
                from ..services.project_deletion_saga import workspace_usage_cleared
                from src.plugin_sdk.errors import PluginUnavailableError
                if not workspace_usage_cleared(transaction, project.id, workspace_usage_scope):
                    raise PluginUnavailableError("工作区存储账本尚未归零，等待可信回执")
            assert_scope_independent_assets(transaction, project_id=project.id, include_assets=include_assets,
                                            approved_workspace_scope=approved_workspace_scope)
            active_jobs = transaction.repository("TrainingJob").list(DataQuery(
                predicate=DataPredicate.all_of(
                    DataFilter("project_id", "eq", project.id),
                    DataPredicate.negate(DataFilter("state", "in", terminal_states)),
                ),
                page_size=1, select=("state", "version"),
            ))
            if active_jobs.records:
                raise ActiveProjectJobs
            if include_assets:
                delete_project_assets(transaction, project.id)
            job_values = _all(
                transaction.repository("TrainingJob"),
                filters=(DataFilter("project_id", "eq", project.id),),
                fields=("state", "version"), max_rows=100_000,
            )
            job_ids = tuple(str(value.key.id) for value in job_values)
            # Prepare all guarded child tombstones and retire metadata in the
            # same transaction as owned job deletion. Unknown capture blocks.
            versions = {str(value.key.id): purge_guarded_owned_job_objects(transaction,
                project_id=project.id, job_id=str(value.key.id), state=value.fields['state'], version=value.version,
                deleting_job_ids=frozenset(job_ids) if include_assets else frozenset(),
                deletion_scope={'type':'project','id':project.id,'approval_id':approval_id})
                for value in job_values}
            assert_no_reliable_output(transaction, project_id=project.id)  # orphaned rows are not silently ignored
            if include_assets:
                retire_project_artifacts(transaction, project.id, frozenset(job_ids))
            assert_scope_no_retained_artifacts(transaction,project_id=project.id)
            if job_ids:
                for batch in _batches(job_ids):
                    filters = (DataFilter("job_id", "in", batch),)
                    for model in ("TrainingJobMetric", "TrainingJobLogChunk"):
                        delete_unversioned(transaction.repository(model), filters, ("job_id",))
                    _delete_rows(transaction, "ExperimentArchive", filters=filters, select=("job_id",))
                for value in job_values:
                    transaction.repository("TrainingJob").delete(
                        RecordKey(value.key.id), expected_version=versions[str(value.key.id)],
                    )
            if include_assets:
                from ..repositories.datasets import DatasetRepository
                from ..services.dataset import _release_external_blob_references
                versions = _all(
                    transaction.repository("DatasetVersion"),
                    filters=(DataFilter("project_id", "eq", project.id),),
                    fields=("project_id",), max_rows=100_000,
                )
                version_ids = tuple(str(row.key.id) for row in versions)
                if version_ids:
                    from ..services.job_deletion import _matches
                    references = set(version_ids)
                    for job in scan_jobs(transaction, fields=("dataset_version_ids_json", "repro_bundle_json")):
                        if (_matches(job.fields["dataset_version_ids_json"], references)
                                or _matches(job.fields["repro_bundle_json"], references)):
                            from ..exceptions import Conflict
                            raise Conflict("其他项目任务仍引用该数据集版本，无法删除")
                    # Retire only the exact indexed files in this project. Raw
                    # historical CAS bytes remain subject to independent GC proof.
                    for batch in _batches(version_ids):
                        _release_external_blob_references(DatasetRepository(transaction), batch)
            delete_unversioned(transaction.repository("DatasetBlobGrant"),
                               (DataFilter("project_id", "eq", project.id),), ("id",))
            for model, select in (
                ("Experiment", ("id", "version")),
                ("EnvPresetVersion", ("id", "row_version")),
                ("EnvPreset", ("id", "version")),
                ("DatasetVersion", ("id", "row_version")),
                ("Dataset", ("id", "version")),
                ("ProjectMember", ("id", "version")),
            ):
                _delete_rows(
                    transaction, model,
                    filters=(DataFilter("project_id", "eq", project.id),), select=select,
                )
            if approval_repository_scope:
                # Separate SCM deletion receipts are required before committing
                # this tree; the dry-run exercises the same exact local binding.
                from ..services.project_deletion_saga import _repo_bindings
                _repo_bindings(transaction, project.id, approval_repository_scope, allow_deleted=True)
                code_repositories = transaction.repository("CodeRepository")
                for item in approval_repository_scope:
                    row = _one(code_repositories, (
                        DataFilter("project_id", "eq", project.id),
                        DataFilter("external_id", "eq", item["code_repository_id"]),
                    ), ("status",))
                    if row is None or row.fields["status"] not in {"active", "deleted"}:
                        raise Conflict("项目托管仓库归属已变化")
                    if row.fields["status"] == "active":
                        code_repositories.update(row.key, UpdateRecord({"status": "deleted"}),
                                                 expected_version=row.version, select=("status",))
            transaction.repository("JobOutboxEvent").create(
                CreateRecord({
                    "aggregate_id": project.id, "project_id": project.id,
                    "event_type": "training.project.deleted",
                    "payload_json": {
                        "project_id": project.id, "name": project.name,
                        "approval_id": approval_id, "actor_user_id": actor_user_id,
                    }, "published": False,
                }), idempotency_key=_key("project-deleted", project.id, approval_id),
                select=("event_type",),
            )
            transaction.repository("Project").delete(
                RecordKey(project.id), expected_version=parent_version,
            )
            if dry_run:
                from ..services.project_deletion_saga import DeleteDryRunComplete
                raise DeleteDryRunComplete

    def create_project(
        self, *, actor_user_id: int, values: dict, idempotency_key: str,
        enforce_quota: bool,
    ) -> ProjectRecord:
        """在同一事务写入项目、原始创建意图、成员和事件。"""
        fingerprint = _creation_fingerprint(values)
        with self.__data.transaction() as transaction:
            projects = transaction.repository("Project")
            intents = transaction.repository('ProjectCreationIntent')
            intent = _one(intents, (DataFilter('idempotency_key', 'eq', idempotency_key),),
                _PROJECT_CREATION_INTENT_FIELDS)
            replay = _one(
                projects,
                (DataFilter("idempotency_key", "eq", idempotency_key),),
                _PROJECT_FIELDS,
            )
            if intent is not None:
                zero_keys = [key for key, value in values.items()
                    if key in ('pool_total_gpu_hours', 'agent_auto_approve_threshold_gpu_hours')
                    and isinstance(value, Decimal) and value.is_zero()]
                compatible = {fingerprint} | {_creation_fingerprint(values, negative_zero_keys=frozenset(
                    key for index, key in enumerate(zero_keys) if mask & (1 << index)))
                    for mask in range(1, 1 << len(zero_keys))}
                if (intent.fields['actor_user_id'] != actor_user_id or intent.fields['fingerprint'] not in compatible
                    or replay is None or str(intent.fields['project_id']) != str(replay.key.id)
                    or replay.fields['created_by_id'] != actor_user_id):
                    raise PluginConflictError('项目创建幂等意图不匹配')
                return ProjectRecord.from_dto(replay)
            if replay is not None:
                raise PluginConflictError('项目创建的原始意图不可验证')
            pools = transaction.repository("UserResourcePool")
            pool_value = _one(
                pools, (DataFilter("user_id", "eq", actor_user_id),), _POOL_FIELDS,
            )
            if pool_value is None:
                pool_value = pools.create(
                    CreateRecord({
                        "user_id": actor_user_id, "total_gpu_hours_per_month": Decimal("0"),
                        "cpu_cores_limit": None, "cpu_model": "", "memory_gb_limit": None,
                        "storage_gb_limit": None, "runner_kind_limit": "",
                        "gpu_cards_limit": None, "runtime_instances_limit": None,
                        "training_concurrency_limit": None, "workspace_concurrency_limit": None,
                        "gpu_quotas_json": [], "runtime_instance_quotas_json": [],
                        "storage_quotas_json": [],
                        "used_this_cycle": Decimal("0"),
                        "reserved_this_cycle": Decimal("0"),
                    }), idempotency_key=_key("user-pool", actor_user_id),
                    select=_POOL_FIELDS,
                )
            pool = UserPoolRecord.from_dto(pool_value)
            requested = _decimal(values["pool_total_gpu_hours"])
            if enforce_quota and pool.total_gpu_hours_per_month is not None:
                remaining = (
                    pool.total_gpu_hours_per_month - pool.used_this_cycle
                    - pool.reserved_this_cycle
                )
                if requested > remaining:
                    raise UserPoolQuotaExceeded(requested=requested, remaining=remaining)
            project_value = projects.create(
                CreateRecord(values), idempotency_key=idempotency_key, select=_PROJECT_FIELDS,
            )
            project = ProjectRecord.from_dto(project_value)
            intents.create(CreateRecord({'project_id': project.id, 'actor_user_id': actor_user_id,
                'fingerprint': fingerprint}), idempotency_key=idempotency_key)
            transaction.repository("ProjectMember").create(
                CreateRecord({
                    "project_id": project.id, "user_id": actor_user_id, "role": "owner",
                }), idempotency_key=_key("project-owner", project.id, actor_user_id),
                select=_MEMBER_FIELDS,
            )
            transaction.repository("JobOutboxEvent").create(
                CreateRecord({
                    "aggregate_id": project.id, "project_id": project.id,
                    "event_type": "training.project.created",
                    "payload_json": {
                        "project_id": project.id, "name": project.name,
                        "owner_user_id": actor_user_id,
                        "pool_total_gpu_hours": str(project.pool_total_gpu_hours),
                    }, "published": False,
                }), idempotency_key=_key("project-created", project.id),
                select=("event_type",),
            )
            return project

    def update_project(self, project: ProjectRecord, changes: dict):
        value = self.__data.repository("Project").update(
            RecordKey(project.id), UpdateRecord(changes), expected_version=project.version,
            select=_PROJECT_FIELDS,
        )
        return ProjectRecord.from_dto(value)

    def update_project_with_event(
        self, project: ProjectRecord, changes: dict, *, event_type: str,
        payload: dict, event_generation: object,
    ):
        return self.update_project_with_events(
            project, changes, events=((event_type, payload),), event_generation=event_generation,
        )

    def update_project_with_events(
        self, project: ProjectRecord, changes: dict, *, events: tuple[tuple[str, dict], ...],
        event_generation: object,
    ):
        """One versioned project update and all corresponding outbox events."""
        with self.__data.transaction() as transaction:
            value = transaction.repository("Project").update(
                RecordKey(project.id), UpdateRecord(changes), expected_version=project.version,
                select=_PROJECT_FIELDS,
            )
            updated = ProjectRecord.from_dto(value)
            for event_type, payload in events:
                transaction.repository("JobOutboxEvent").create(
                    CreateRecord({
                        "aggregate_id": updated.id, "project_id": updated.id,
                        "event_type": event_type, "payload_json": payload, "published": False,
                    }), idempotency_key=_key(event_type, updated.id, event_generation),
                    select=("event_type",),
                )
            return updated

    def set_member(
        self, *, project_id: str, user_id: int, role: str, actor_user_id: int,
    ) -> tuple[ProjectMemberRecord, bool, str | None]:
        with self.__data.transaction() as transaction:
            project = transaction.repository("Project").get(key=RecordKey(project_id), select=("owner_user_id",))
            if project is None:
                raise PluginConflictError("project membership scope is unavailable")
            owner_user_id = project.fields["owner_user_id"]
            members = transaction.repository("ProjectMember")
            value = _one(members, (
                DataFilter("project_id", "eq", project_id),
                DataFilter("user_id", "eq", user_id),
            ), _MEMBER_FIELDS)
            if ((user_id == owner_user_id or value is not None and value.fields["role"] == "owner") and role != "owner"
                    or role == "owner" and user_id != owner_user_id):
                raise PluginConflictError("project owner role cannot be reassigned")
            created = value is None
            previous_role = None
            if value is None:
                value = members.create(
                    CreateRecord({"project_id": project_id, "user_id": user_id, "role": role}),
                    idempotency_key=_key("project-member", project_id, user_id),
                    select=_MEMBER_FIELDS,
                )
            else:
                current = ProjectMemberRecord.from_dto(value)
                if current.role != role:
                    previous_role = current.role
                    value = members.update(
                        RecordKey(current.id), UpdateRecord({"role": role}),
                        expected_version=current.version, select=_MEMBER_FIELDS,
                    )
            member = ProjectMemberRecord.from_dto(value)
            if not created and previous_role is None:
                return member, False, None
            self._advance_membership_version(transaction, project_id)
            event_type = (
                "training.project.member.added" if created
                else "training.project.member.role_changed"
            )
            transaction.repository("JobOutboxEvent").create(
                CreateRecord({
                    "aggregate_id": project_id, "project_id": project_id,
                    "event_type": event_type,
                    "payload_json": {
                        "project_id": project_id, "user_id": user_id, "role": member.role,
                        "previous_role": previous_role, "admin_user_id": actor_user_id,
                    }, "published": False,
                }), idempotency_key=_key(event_type, member.id, member.version),
                select=("event_type",),
            )
            return member, created, previous_role

    def remove_member(
        self, member: ProjectMemberRecord, *, actor_user_id: int,
    ) -> None:
        with self.__data.transaction() as transaction:
            project = transaction.repository("Project").get(key=RecordKey(member.project_id), select=("owner_user_id",))
            if project is None or project.fields["owner_user_id"] == member.user_id or member.role == "owner":
                raise PluginConflictError("project owner cannot be removed")
            transaction.repository("ProjectMember").delete(
                RecordKey(member.id), expected_version=member.version,
            )
            self._advance_membership_version(transaction, member.project_id)
            transaction.repository("JobOutboxEvent").create(
                CreateRecord({
                    "aggregate_id": member.project_id, "project_id": member.project_id,
                    "event_type": "training.project.member.removed",
                    "payload_json": {
                        "project_id": member.project_id, "user_id": member.user_id,
                        "admin_user_id": actor_user_id,
                    }, "published": False,
                }), idempotency_key=_key("project-member-removed", member.id, member.version),
                select=("event_type",),
            )

    @staticmethod
    def _advance_membership_version(transaction, project_id: str) -> None:
        projects = transaction.repository("Project")
        project = projects.get(key=RecordKey(project_id), select=("membership_version",))
        if project is None:
            raise PluginConflictError("project membership scope is unavailable")
        version = project.fields["membership_version"]
        if type(version) is not int or not 1 <= version < 2**63 - 2:
            raise ValueError("project membership version is invalid")
        projects.update(
            RecordKey(project_id), UpdateRecord({"membership_version": version + 1}),
            expected_version=project.version, select=("membership_version",),
        )


__all__ = (
    "ActiveProjectJobs", "ProjectManagementRepository", "ProjectMemberRecord", "ProjectRecord",
    "UserPoolQuotaExceeded", "UserPoolRecord", "UserPoolResetRecord",
)
