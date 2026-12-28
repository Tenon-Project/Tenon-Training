"""TrainingJob 公开查询与状态 API 的声明式持久化层。"""

from __future__ import annotations

import uuid
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Mapping

from src.plugin_sdk.data import (
    CreateRecord, DataFilter, DataPredicate, DataQuery, DataSort, DataTransaction, RecordKey, UpdateRecord,
)

from ..resource_pool_bindings import stored_pool_bindings
from ..dtos import BudgetSnapshotDTO, ProjectDTO, TrainingJobDTO, UserPoolDTO
from ..exceptions import NotFound, OptimisticLockConflict
from ..repro_bundle import public_repro_bundle


_JOB_FIELDS = (
    "name", "name_source",
    "experiment_id", "project_id", "submitted_by_user_id", "submitted_via",
    "agent_session_id", "source_workspace_id", "parent_job_id", "derived_from_job_id",
    "clone_source_job_id", "retry_attempt", "lineage_kind", "auto_retry_enabled",
    "auto_retry_max_attempts", "auto_retry_backoff_seconds", "auto_retry_failure_types_json",
    "auto_retry_exhausted_at", "failure_type", "failure_reason", "resume_checkpoint_id",
    "state", "priority", "version", "gpu_request_json", "node_constraint_json",
    "estimated_gpu_hours", "reserved_gpu_hours", "actual_gpu_hours", "max_runtime_seconds",
    "env_preset_version_id", "code_snapshot_id", "dataset_version_ids_json", "entrypoint",
    "args_json", "env_vars_json", "secret_refs_json", "secret_bindings_json",
    "service_endpoints_json", "working_dir", "timeout_seconds", "repro_bundle_json",
    "assigned_node_uuids_json", "assigned_gpu_alloc_ids_json", "runner_exec_handle",
    "runner_kind", "submitted_at", "started_at", "finished_at", "exit_code",
    "archived_at", "archived_by_user_id", "idempotency_key",
)

_PROJECT_FIELDS = (
    "name", "slug", "description", "owner_user_id", "group_id",
    "budget_source_user_id", "pool_total_gpu_hours", "pool_used_gpu_hours",
    "pool_reserved_gpu_hours", "agent_auto_approve_threshold_gpu_hours",
    "archived", "over_committed", "default_image", "default_resource_pool_slug", "default_resource_pool_name", "default_resource_pools_json", "created_by_id",
    "created_at", "updated_at",
)


def _datetime(value: object) -> datetime | None:
    """把原始值解析为 datetime；空值返回 None，ISO 字符串按 UTC 归一解析。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _mapping(value: object, field: str) -> dict:
    """校验字段为 Mapping 并复制为普通 dict，非法类型抛 ValueError。"""
    if not isinstance(value, Mapping):
        raise ValueError(f"TrainingJob {field} 无效")
    return dict(value)


def _tuple(value: object, field: str) -> tuple:
    """校验字段为列表/元组并复制为元组，非法类型抛 ValueError。"""
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"TrainingJob {field} 无效")
    return tuple(value)


def _optional(value: object) -> str | None:
    """把空值归一为 None，其余转为字符串。"""
    return None if value in (None, "") else str(value)


def _record_key_candidates(value: object) -> tuple[str, ...]:
    """返回声明式数据主键查找可接受的 UUID 拼写形式。

    Django 在 SQLite 上把 UUID 列存成十六进制，而路由转换器传入的是
    带连字符的标准形式。插件数据网关刻意不在两者之间猜测，因此仓储
    调用方必须在这个边界完成换算，避免把可见资源当作不存在。
    """
    raw = str(value).strip()
    if not raw:
        return ()
    try:
        parsed = uuid.UUID(raw)
    except (TypeError, ValueError, AttributeError):
        return (raw,)
    return tuple(dict.fromkeys((raw, str(parsed), parsed.hex)))


def _canonical_record_id(value: object) -> str:
    """把 UUID 规范化为标准连字符形式；无法解析时原样返回。"""
    raw = str(value).strip()
    try:
        return str(uuid.UUID(raw))
    except (TypeError, ValueError, AttributeError):
        return raw


def job_dto(value) -> TrainingJobDTO:
    """把 Host 记录转换为 TrainingJobDTO，并校验并发版本与绑定 JSON。"""
    fields = value.fields
    if type(value.version) is not int or int(fields["version"]) != value.version:
        raise ValueError("TrainingJob Host 并发版本无效")
    secret_bindings = _tuple(fields.get("secret_bindings_json") or [], "secret_bindings_json")
    service_endpoints = _tuple(fields.get("service_endpoints_json") or [], "service_endpoints_json")
    if any(not isinstance(item, Mapping) for item in (*secret_bindings, *service_endpoints)):
        raise ValueError("TrainingJob 绑定 JSON 无效")
    submitted_at = _datetime(fields.get("submitted_at"))
    if submitted_at is None:
        raise ValueError("TrainingJob submitted_at 无效")
    actual = fields.get("actual_gpu_hours")
    return TrainingJobDTO(
        id=str(value.key.id), experiment_id=str(fields["experiment_id"]),
        project_id=str(fields["project_id"]),
        name=str(fields.get("name") or ""),
        name_source=str(fields.get("name_source") or "auto"),
        submitted_by_user_id=int(fields["submitted_by_user_id"]),
        submitted_via=str(fields.get("submitted_via") or "human"),
        agent_session_id=_optional(fields.get("agent_session_id")),
        source_workspace_id=_optional(fields.get("source_workspace_id")),
        parent_job_id=_optional(fields.get("parent_job_id")),
        derived_from_job_id=_optional(fields.get("derived_from_job_id")),
        clone_source_job_id=_optional(fields.get("clone_source_job_id")),
        retry_attempt=int(fields.get("retry_attempt") or 0),
        lineage_kind=str(fields.get("lineage_kind") or "original"),
        auto_retry_enabled=bool(fields.get("auto_retry_enabled")),
        auto_retry_max_attempts=int(fields.get("auto_retry_max_attempts") or 0),
        auto_retry_backoff_seconds=int(fields.get("auto_retry_backoff_seconds") or 0),
        auto_retry_failure_types=tuple(str(item) for item in _tuple(
            fields.get("auto_retry_failure_types_json") or [], "auto_retry_failure_types_json",
        )),
        auto_retry_exhausted_at=_datetime(fields.get("auto_retry_exhausted_at")),
        failure_type=str(fields.get("failure_type") or ""),
        failure_reason=str(fields.get("failure_reason") or ""),
        resume_checkpoint_id=_optional(fields.get("resume_checkpoint_id")),
        state=str(fields["state"]), priority=int(fields.get("priority") or 0),
        version=value.version, gpu_request_json=_mapping(fields.get("gpu_request_json"), "gpu_request_json"),
        node_constraint_json=_mapping(fields.get("node_constraint_json"), "node_constraint_json"),
        estimated_gpu_hours=Decimal(str(fields.get("estimated_gpu_hours") or 0)),
        reserved_gpu_hours=Decimal(str(fields.get("reserved_gpu_hours") or 0)),
        actual_gpu_hours=None if actual is None else Decimal(str(actual)),
        max_runtime_seconds=int(fields.get("max_runtime_seconds") or 0),
        env_preset_version_id=str(fields["env_preset_version_id"]),
        code_snapshot_id=_optional(fields.get("code_snapshot_id")),
        dataset_version_ids=tuple(str(item) for item in _tuple(
            fields.get("dataset_version_ids_json") or [], "dataset_version_ids_json",
        )),
        entrypoint=str(fields.get("entrypoint") or ""),
        args=tuple(str(item) for item in _tuple(fields.get("args_json") or [], "args_json")),
        env_vars=_mapping(fields.get("env_vars_json"), "env_vars_json"),
        secret_refs=tuple(str(item) for item in _tuple(
            fields.get("secret_refs_json") or [], "secret_refs_json",
        )),
        secret_bindings=tuple(dict(item) for item in secret_bindings),
        service_endpoints=tuple(dict(item) for item in service_endpoints),
        working_dir=str(fields.get("working_dir") or ""),
        timeout_seconds=int(fields.get("timeout_seconds") or 0),
        repro_bundle=public_repro_bundle(_mapping(fields.get("repro_bundle_json"), "repro_bundle_json")),
        assigned_node_uuids=tuple(str(item) for item in _tuple(
            fields.get("assigned_node_uuids_json") or [], "assigned_node_uuids_json",
        )),
        assigned_gpu_alloc_ids=tuple(str(item) for item in _tuple(
            fields.get("assigned_gpu_alloc_ids_json") or [], "assigned_gpu_alloc_ids_json",
        )),
        runner_exec_handle=_optional(fields.get("runner_exec_handle")),
        runner_kind=_optional(fields.get("runner_kind")), submitted_at=submitted_at,
        started_at=_datetime(fields.get("started_at")), finished_at=_datetime(fields.get("finished_at")),
        exit_code=None if fields.get("exit_code") is None else int(fields["exit_code"]),
        archived_at=_datetime(fields.get("archived_at")),
        archived_by_user_id=(
            None if fields.get("archived_by_user_id") is None else int(fields["archived_by_user_id"])
        ),
        idempotency_key=_optional(fields.get("idempotency_key")),
    )


def project_dto(value) -> ProjectDTO:
    """把 Host 记录转换为 ProjectDTO，并校验时间字段。"""
    fields = value.fields
    created_at = _datetime(fields.get("created_at"))
    updated_at = _datetime(fields.get("updated_at"))
    if created_at is None or updated_at is None:
        raise ValueError("Project 时间字段无效")
    threshold = fields.get("agent_auto_approve_threshold_gpu_hours")
    return ProjectDTO(
        id=str(value.key.id), name=str(fields["name"]),
        slug=str(fields.get("slug") or ""),
        description=str(fields.get("description") or ""),
        owner_user_id=int(fields["owner_user_id"]),
        group_id=None if fields.get("group_id") is None else int(fields["group_id"]),
        budget_source_user_id=int(fields["budget_source_user_id"]),
        pool_total_gpu_hours=Decimal(str(fields.get("pool_total_gpu_hours") or 0)),
        pool_used_gpu_hours=Decimal(str(fields.get("pool_used_gpu_hours") or 0)),
        pool_reserved_gpu_hours=Decimal(str(fields.get("pool_reserved_gpu_hours") or 0)),
        agent_auto_approve_threshold_gpu_hours=(
            None if threshold is None else Decimal(str(threshold))
        ),
        archived=bool(fields.get("archived")),
        over_committed=bool(fields.get("over_committed")),
        default_image=str(fields.get("default_image") or ""),
        default_resource_pool_slug=str(fields.get("default_resource_pool_slug") or ""),
        default_resource_pool_name=str(fields.get("default_resource_pool_name") or ""),
        default_resource_pools=stored_pool_bindings(fields.get("default_resource_pools_json"), str(fields.get("default_resource_pool_slug") or ""), str(fields.get("default_resource_pool_name") or "")),
        created_by_id=int(fields["created_by_id"]),
        created_at=created_at, updated_at=updated_at,
    )


@dataclass(frozen=True, slots=True)
class JobPage:
    """训练任务分页结果：记录列表与总数。"""

    records: tuple[TrainingJobDTO, ...]
    total: int


_JOB_TERMINAL_TO_RUN_STATUS: dict[str, str] = {
    "completed": "finished",
    "failed": "failed",
    "cancelled": "cancelled",
    "preempted": "killed",
}


class JobQueryRepository:
    """TrainingJob / Project 的查询与状态变更仓储。"""

    __slots__ = ("__data",)

    def __init__(self, data) -> None:
        """绑定插件数据网关上下文。"""
        self.__data = data

    def get(self, job_id: str, *, repository=None) -> TrainingJobDTO | None:
        """按 ID 读取任务 DTO；尝试多种 UUID 拼写，未命中返回 None。"""
        target = repository or self.__data.repository("TrainingJob")
        for candidate in _record_key_candidates(job_id):
            value = target.get(key=RecordKey(candidate), select=_JOB_FIELDS)
            if value is not None:
                return job_dto(value)
        return None

    def get_many(self, job_ids: tuple[str, ...]) -> dict[str, TrainingJobDTO]:
        """批量读取任务 DTO（最多 500 条），返回规范 ID 到 DTO 的映射。"""
        normalized = tuple(dict.fromkeys(str(item) for item in job_ids if str(item)))
        if not normalized:
            return {}
        if len(normalized) > 500:
            raise ValueError("TrainingJob 批量读取不得超过 500 条")
        lookup_ids = tuple(dict.fromkeys(
            candidate
            for item in normalized
            for candidate in _record_key_candidates(item)
        ))
        result = self.__data.repository("TrainingJob").list(DataQuery(
            filters=(DataFilter("id", "in", lookup_ids),),
            page_size=len(normalized),
            select=_JOB_FIELDS,
        ))
        return {
            _canonical_record_id(value.key.id): job_dto(value)
            for value in result.records
        }

    def member_project_ids(self, user_id: int) -> tuple[str, ...]:
        """分页扫描项目成员表，返回用户作为成员的全部项目 ID。"""
        repository = self.__data.repository("ProjectMember")
        output: list[str] = []
        page = 1
        while True:
            result = repository.list(DataQuery(
                filters=(DataFilter("user_id", "eq", user_id),), page=page, page_size=500,
                select=("project_id",),
            ))
            output.extend(str(item.fields["project_id"]) for item in result.records)
            if page * result.page_size >= result.total:
                return tuple(output)
            page += 1

    def projects_for_user(self, *, user_id: int, is_superuser: bool) -> tuple[ProjectDTO, ...]:
        """返回用户可见项目：超管全量，普通用户按成员关系过滤。"""
        project_ids = () if is_superuser else self.member_project_ids(user_id)
        return self._projects_for_ids(project_ids, is_superuser=is_superuser)

    def projects_with_roles_for_user(self, *, user_id: int, is_superuser: bool) -> tuple[tuple[ProjectDTO, str], ...]:
        """单次成员扫描解析操作者的归一化角色（admin/owner/member）。"""
        roles: dict[str, str] = {}
        if not is_superuser:
            repository = self.__data.repository("ProjectMember")
            page = 1
            while True:
                result = repository.list(DataQuery(
                    filters=(DataFilter("user_id", "eq", user_id),), page=page, page_size=500,
                    select=("project_id", "role"),
                ))
                for item in result.records:
                    project_id = _canonical_record_id(item.fields["project_id"])
                    roles[project_id] = "admin" if item.fields["role"] in {"admin", "owner"} else "member"
                if page * result.page_size >= result.total:
                    break
                page += 1
        projects = self._projects_for_ids(tuple(roles), is_superuser=is_superuser)
        return tuple(
            (project, "admin" if is_superuser else
                "owner" if project.owner_user_id == user_id else roles[project.id])
            for project in projects
        )

    def _projects_for_ids(self, project_ids: tuple[str, ...], *, is_superuser: bool) -> tuple[ProjectDTO, ...]:
        """按项目 ID 集合分页读取项目 DTO；超管传空元组表示全量。"""
        if not is_superuser and not project_ids:
            return ()
        output: list[ProjectDTO] = []
        repository = self.__data.repository("Project")
        # The host rejects IN predicates with more than 200 values.
        chunks = ((),) if is_superuser else tuple(
            project_ids[offset:offset + 200] for offset in range(0, len(project_ids), 200)
        )
        for chunk in chunks:
            page = 1
            while True:
                filters = (DataFilter("id", "in", chunk),) if chunk else ()
                result = repository.list(DataQuery(
                    filters=filters,
                    ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
                    page=page, page_size=500, select=_PROJECT_FIELDS,
                ))
                output.extend(project_dto(item) for item in result.records)
                if page * result.page_size >= result.total:
                    break
                page += 1
        output.sort(key=lambda item: (item.created_at, item.id), reverse=True)
        return tuple(output)

    def list(
        self, *, project_ids: tuple[str, ...] = (), project_id: str | None = None,
        source_workspace_id: str | None = None,
        experiment_id: str | None = None, submitted_by_user_id: int | None = None,
        state: str | None = None,
        active_terminal_states: tuple[str, ...] = (), include_archived: bool = False,
        page: int = 1, page_size: int = 50, scan_cap: int | None = None,
        sort_by: str = 'submitted_at', descending: bool = True,
    ) -> JobPage:
        """按多维过滤条件分页查询训练任务。

        Args:
            project_ids: 项目 ID 集合（IN 过滤）。
            project_id: 单个项目 ID。
            source_workspace_id: 来源工作区 ID。
            experiment_id: 实验 ID。
            submitted_by_user_id: 提交人用户 ID。
            state: 任务状态。
            active_terminal_states: 需排除的终态集合（NOT IN）。
            include_archived: 是否包含已归档任务。
            page: 页码。
            page_size: 每页条数。
            scan_cap: 单次扫描上限；None 时直接服务端分页。
            sort_by: 排序字段。
            descending: 是否降序。

        Returns:
            JobPage（记录与总数）。
        """
        filters = []
        if project_ids:
            filters.append(DataFilter("project_id", "in", project_ids))
        if project_id:
            filters.append(DataFilter("project_id", "eq", project_id))
        if source_workspace_id:
            filters.append(DataFilter("source_workspace_id", "eq", source_workspace_id))
        if experiment_id:
            filters.append(DataFilter("experiment_id", "eq", experiment_id))
        if submitted_by_user_id is not None:
            filters.append(DataFilter("submitted_by_user_id", "eq", submitted_by_user_id))
        if state:
            filters.append(DataFilter("state", "eq", state))
        if not include_archived:
            filters.append(DataFilter("archived_at", "is_null", True))
        predicate = None
        if active_terminal_states:
            predicate = DataPredicate.negate(DataFilter("state", "in", active_terminal_states))
        repository = self.__data.repository("TrainingJob")
        if scan_cap is None:
            result = repository.list(DataQuery(
                filters=tuple(filters), predicate=predicate,
                ordering=(DataSort(sort_by, 'desc' if descending else 'asc'), DataSort("id", "desc")),
                page=page, page_size=page_size, select=_JOB_FIELDS,
            ))
            return JobPage(tuple(job_dto(item) for item in result.records), result.total)

        output: list[TrainingJobDTO] = []
        request_page = 1
        total = 0
        while len(output) < scan_cap:
            request_page_size = min(500, scan_cap - len(output))
            result = repository.list(DataQuery(
                filters=tuple(filters), predicate=predicate,
                ordering=(DataSort(sort_by, 'desc' if descending else 'asc'), DataSort("id", "desc")),
                page=request_page, page_size=request_page_size, select=_JOB_FIELDS,
            ))
            total = result.total
            output.extend(job_dto(item) for item in result.records)
            if request_page * result.page_size >= result.total:
                break
            request_page += 1
        return JobPage(tuple(output[:scan_cap]), total)

    def archive(self, current: TrainingJobDTO, *, actor_user_id: int, now: datetime) -> TrainingJobDTO:
        """事务内归档任务：乐观锁校验后写归档字段并落 Outbox 事件。"""
        with self.__data.transaction() as transaction:
            jobs = transaction.repository("TrainingJob")
            locked = self.get(current.id, repository=jobs)
            if locked is None:
                raise NotFound("训练任务不存在")
            if locked.version != current.version:
                raise OptimisticLockConflict(expected=current.version, actual=locked.version)
            if locked.archived_at is not None:
                return locked
            value = jobs.update(
                RecordKey(locked.id), UpdateRecord({
                    "archived_at": now, "archived_by_user_id": actor_user_id,
                }), expected_version=locked.version, select=_JOB_FIELDS,
            )
            updated = job_dto(value)
            transaction.repository("JobOutboxEvent").create(CreateRecord({
                "aggregate_id": updated.id, "project_id": updated.project_id,
                "event_type": "training.job.archived",
                "payload_json": {
                    "job_id": updated.id, "project_id": updated.project_id,
                    "experiment_id": updated.experiment_id,
                    "archived_by_user_id": actor_user_id, "state": updated.state,
                }, "published": False,
            }), idempotency_key=f"job-archived:{updated.id}:{locked.version}")
            return updated

    def transition(
        self, current: TrainingJobDTO, *, changes: Mapping[str, object],
        attempt_changes: Mapping[str, object], event_payload: Mapping[str, object],
        transaction: DataTransaction | None = None,
    ) -> TrainingJobDTO:
        """事务内状态迁移：更新任务、同步尝试记录与运行中记录并写 Outbox 事件。"""
        scope = self.__data.transaction() if transaction is None else nullcontext(transaction)
        with scope as transaction:
            jobs = transaction.repository("TrainingJob")
            locked = self.get(current.id, repository=jobs)
            if locked is None:
                raise NotFound("训练任务不存在")
            if locked.version != current.version:
                raise OptimisticLockConflict(expected=current.version, actual=locked.version)
            value = jobs.update(
                RecordKey(locked.id), UpdateRecord(dict(changes)),
                expected_version=locked.version, select=_JOB_FIELDS,
            )
            updated = job_dto(value)
            attempts = transaction.repository("TrainingJobAttempt")
            attempt_page = attempts.list(DataQuery(
                filters=(DataFilter("job_id", "eq", locked.id),),
                ordering=(DataSort("attempt_no", "desc"),), page_size=1,
                select=(
                    "job_id", "attempt_no", "state", "failure_type", "failure_reason",
                    "exit_code", "started_at", "finished_at", "assigned_node_uuids_json",
                    "assigned_gpu_alloc_ids_json", "version",
                ),
            ))
            if attempt_page.records and attempt_changes:
                attempt = attempt_page.records[0]
                attempts.update(
                    RecordKey(attempt.key.id), UpdateRecord(dict(attempt_changes)),
                    expected_version=attempt.version,
                )
            run_terminal_status = _JOB_TERMINAL_TO_RUN_STATUS.get(updated.state)
            if run_terminal_status:
                runs = transaction.repository("TrackingRun")
                ended_at = updated.finished_at or datetime.now(timezone.utc)
                while True:
                    run_page = runs.list(DataQuery(
                        filters=(
                            DataFilter("job_id", "eq", locked.id),
                            DataFilter("status", "eq", "running"),
                        ),
                        ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
                        page_size=50,
                        select=("status", "ended_at", "version"),
                    ))
                    if not run_page.records:
                        break
                    for run_record in run_page.records:
                        runs.update(
                            RecordKey(run_record.key.id),
                            UpdateRecord({
                                "status": run_terminal_status,
                                "ended_at": run_record.fields.get("ended_at") or ended_at,
                            }),
                            expected_version=run_record.version,
                        )
                    if len(run_page.records) < 50:
                        break
            transaction.repository("JobOutboxEvent").create(CreateRecord({
                "aggregate_id": updated.id, "project_id": updated.project_id,
                "event_type": "training.job.state_changed",
                "payload_json": dict(event_payload), "published": False,
            }), idempotency_key=(
                f"job-state:{updated.id}:{locked.version}:{updated.state}"
            ))
            return updated

    def visible_existing(self, job_ids: tuple[str, ...]) -> tuple[TrainingJobDTO, ...]:
        """按 ID 集合批量读取已存在的任务（每批最多 500 条）。"""
        if not job_ids:
            return ()
        output: list[TrainingJobDTO] = []
        repository = self.__data.repository("TrainingJob")
        unique_ids = tuple(dict.fromkeys(job_ids))
        for offset in range(0, len(unique_ids), 500):
            chunk = unique_ids[offset:offset + 500]
            lookup_ids = tuple(dict.fromkeys(
                candidate
                for item in chunk
                for candidate in _record_key_candidates(item)
            ))
            result = repository.list(DataQuery(
                filters=(DataFilter("id", "in", lookup_ids),), page_size=len(chunk),
                select=_JOB_FIELDS,
            ))
            output.extend(job_dto(item) for item in result.records)
        return tuple(output)

    def metrics(self, job_id: str, *, name: str | None = None, last_n: int | None = None) -> tuple[dict[str, object], ...]:
        """读取任务指标序列；提供 last_n 时倒序取最近 N 条。"""
        filters = [DataFilter("job_id", "eq", job_id)]
        if name:
            filters.append(DataFilter("name", "eq", name))
        output = []
        page = 1
        reverse = last_n is not None and last_n > 0
        ordering = (DataSort("recorded_at", "desc"), DataSort("id", "desc")) if reverse else (
            DataSort("recorded_at"), DataSort("id"))
        page_size = min(500, last_n) if reverse else 500
        while True:
            result = self.__data.repository("TrainingJobMetric").list(DataQuery(
                filters=tuple(filters), ordering=ordering, page=page, page_size=page_size,
            ))
            output.extend({
                "step": int(item.fields.get("step") or 0), "name": str(item.fields["name"]),
                "value": str(item.fields["value"]),
                "recorded_at": (
                    _datetime(item.fields.get("recorded_at")).isoformat()
                    if item.fields.get("recorded_at") else None
                ),
            } for item in result.records)
            if reverse and len(output) >= last_n:
                return tuple(reversed(output[:last_n]))
            if page * result.page_size >= result.total:
                return tuple(reversed(output)) if reverse else tuple(output)
            page += 1

    def budget_snapshot(self, project_id: str) -> BudgetSnapshotDTO | None:
        """读取项目预算快照，聚合项目池用量与预算来源用户的资源池信息。"""
        project_page = self.__data.repository("Project").list(DataQuery(
            filters=(DataFilter("id", "eq", project_id),), page_size=1,
            select=(
                "budget_source_user_id", "pool_total_gpu_hours", "pool_used_gpu_hours",
                "pool_reserved_gpu_hours", "over_committed",
                "agent_auto_approve_threshold_gpu_hours",
            ),
        ))
        if not project_page.records:
            return None
        fields = project_page.records[0].fields
        pool_page = self.__data.repository("UserResourcePool").list(DataQuery(
            filters=(DataFilter("user_id", "eq", int(fields["budget_source_user_id"])),),
            page_size=1,
        ))
        total = Decimal(str(fields.get("pool_total_gpu_hours") or 0))
        used = Decimal(str(fields.get("pool_used_gpu_hours") or 0))
        reserved = Decimal(str(fields.get("pool_reserved_gpu_hours") or 0))
        user_pool = None
        if pool_page.records:
            pool = pool_page.records[0].fields
            limit = pool.get("total_gpu_hours_per_month")
            user_pool = UserPoolDTO(
                user_id=int(pool["user_id"]),
                total_gpu_hours_per_month=None if limit is None else Decimal(str(limit)),
                last_reset_at=_datetime(pool.get("last_reset_at")),
                used_this_cycle=Decimal(str(pool.get("used_this_cycle") or 0)),
                reserved_this_cycle=Decimal(str(pool.get("reserved_this_cycle") or 0)),
            )
        threshold = fields.get("agent_auto_approve_threshold_gpu_hours")
        return BudgetSnapshotDTO(
            project_id=project_id, pool_total_gpu_hours=total, pool_used_gpu_hours=used,
            pool_reserved_gpu_hours=reserved, pool_remaining_gpu_hours=total - used - reserved,
            over_committed=bool(fields.get("over_committed")),
            agent_auto_approve_threshold_gpu_hours=(
                None if threshold is None else Decimal(str(threshold))
            ), user_pool=user_pool,
        )


__all__ = ("JobPage", "JobQueryRepository", "job_dto", "project_dto")
