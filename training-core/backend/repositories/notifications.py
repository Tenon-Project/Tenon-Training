"""通知偏好、Webhook 订阅与告警状态的声明式持久化。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime

from src.plugin_sdk.data import DataTransaction
from src.plugin_sdk.data import (
    CreateRecord, DataFilter, DataPredicate, DataQuery, DataSort, NamedQueryRequest, PageDTO,
    RecordKey, UpdateRecord,
)

from .project_management import _PROJECT_FIELDS, ProjectRecord, UserPoolRecord


_PREFERENCE_FIELDS = (
    "project_id", "user_id", "enabled", "channels_json", "alert_types_json",
    "quiet_hours_json", "muted_until", "rate_limit_seconds", "created_at", "updated_at",
    "version", "idempotency_key",
)
_WEBHOOK_FIELDS = (
    "project_id", "name", "url", "events_json", "enabled", "created_by_id",
    "created_at", "updated_at", "last_delivered_at", "last_error", "failure_count",
    "dlq_at", "version", "idempotency_key",
)
_WEBHOOK_DELIVERY_FIELDS = frozenset({"last_delivered_at", "last_error", "failure_count", "dlq_at"})
_ALERT_FIELDS = (
    "project_id", "job_id", "alert_type", "entity_id", "status", "title", "content",
    "level", "payload_json", "first_seen_at", "last_seen_at", "resolved_at", "version",
    "idempotency_key",
)
_JOB_SCAN_FIELDS = (
    "project_id", "state", "started_at", "runner_kind", "runner_exec_handle",
    "retry_attempt", "lineage_kind", "parent_job_id", "derived_from_job_id",
    "state_changed_at", "submitted_at", "exit_code", "version",
)


def _ids_predicate(field, ids):
    from ..exceptions import ValidationError
    if not ids or len(ids) > 9400:
        raise ValidationError("项目筛选范围超限")
    return DataPredicate.any_of(*(
        DataFilter(field, "in", ids[start:start + 200])
        for start in range(0, len(ids), 200)
    ))


def _key(prefix: str, *values: object) -> str:
    """以 SHA-256 摘要派生稳定的幂等键。"""
    digest = hashlib.sha256("\0".join(str(value) for value in values).encode()).hexdigest()
    return f"{prefix}:{digest}"


def _time(value: object) -> datetime | None:
    """将 Host 返回的时间值解析为 datetime；空值返回 None。"""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _one(repository, filters, fields):
    """读取满足过滤条件的第一条记录；无命中返回 None。"""
    page = repository.list(DataQuery(
        filters=tuple(filters), page_size=1, select=tuple(fields),
    ))
    return page.records[0] if page.records else None


@dataclass(frozen=True, slots=True)
class PreferenceRecord:
    """用户通知偏好记录：通道、告警类型、静默时段与限流。"""

    id: str
    project_id: str
    user_id: int
    enabled: bool
    channels_json: tuple[str, ...]
    alert_types_json: tuple[str, ...]
    quiet_hours_json: dict
    muted_until: datetime | None
    rate_limit_seconds: int
    created_at: datetime | None
    updated_at: datetime | None
    version: int

    @classmethod
    def from_dto(cls, value):
        """从 Host 返回的 RecordDTO 构造通知偏好记录。"""
        fields = value.fields
        if set(fields) != set(_PREFERENCE_FIELDS) or fields["version"] != value.version:
            raise ValueError("TrainingNotificationPreference Host 返回字段无效")
        return cls(
            str(value.key.id), str(fields["project_id"]), int(fields["user_id"]),
            bool(fields["enabled"]), tuple(fields["channels_json"] or ()),
            tuple(fields["alert_types_json"] or ()), dict(fields["quiet_hours_json"] or {}),
            _time(fields["muted_until"]), int(fields["rate_limit_seconds"] or 300),
            _time(fields["created_at"]), _time(fields["updated_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class WebhookRecord:
    """Webhook 订阅记录，含投递状态与死信标记。"""

    id: str
    project_id: str
    name: str
    url: str
    events_json: tuple[str, ...]
    enabled: bool
    created_by_id: int
    created_at: datetime | None
    updated_at: datetime | None
    last_delivered_at: datetime | None
    last_error: str
    failure_count: int
    dlq_at: datetime | None
    version: int
    created: bool = False

    @classmethod
    def from_dto(cls, value):
        """从 Host 返回的 RecordDTO 构造 Webhook 订阅记录。"""
        fields = value.fields
        if set(fields) != set(_WEBHOOK_FIELDS) or fields["version"] != value.version:
            raise ValueError("TrainingWebhookSubscription Host 返回字段无效")
        return cls(
            str(value.key.id), str(fields["project_id"]), str(fields["name"]),
            str(fields["url"]), tuple(fields["events_json"] or ()), bool(fields["enabled"]),
            int(fields["created_by_id"]), _time(fields["created_at"]),
            _time(fields["updated_at"]), _time(fields["last_delivered_at"]),
            str(fields["last_error"] or ""), int(fields["failure_count"] or 0),
            _time(fields["dlq_at"]), value.version, bool(value.created),
        )


@dataclass(frozen=True, slots=True)
class AlertRecord:
    """告警状态记录：首次/最近出现时间、解决时间与负载快照。"""

    id: str
    project_id: str
    job_id: str | None
    alert_type: str
    entity_id: str
    status: str
    title: str
    content: str
    level: str
    payload_json: dict
    first_seen_at: datetime | None
    last_seen_at: datetime | None
    resolved_at: datetime | None
    version: int

    @classmethod
    def from_dto(cls, value):
        """从 Host 返回的 RecordDTO 构造告警状态记录。"""
        fields = value.fields
        if set(fields) != set(_ALERT_FIELDS) or fields["version"] != value.version:
            raise ValueError("TrainingAlertState Host 返回字段无效")
        return cls(
            str(value.key.id), str(fields["project_id"]),
            str(fields["job_id"]) if fields["job_id"] else None,
            str(fields["alert_type"]), str(fields["entity_id"]), str(fields["status"]),
            str(fields["title"] or ""), str(fields["content"] or ""),
            str(fields["level"] or "warning"), dict(fields["payload_json"] or {}),
            _time(fields["first_seen_at"]), _time(fields["last_seen_at"]),
            _time(fields["resolved_at"]), value.version,
        )


@dataclass(frozen=True, slots=True)
class JobScanRecord:
    """通知扫描所需的最小任务字段集合。"""

    id: str
    project_id: str
    state: str
    started_at: datetime | None
    runner_kind: str
    runner_exec_handle: str
    retry_attempt: int
    lineage_kind: str
    parent_job_id: str | None
    derived_from_job_id: str | None
    state_changed_at: datetime | None
    submitted_at: datetime | None
    exit_code: int | None
    version: int

    @classmethod
    def from_dto(cls, value):
        """从 Host 返回的 RecordDTO 构造任务扫描记录。"""
        fields = value.fields
        if set(fields) != set(_JOB_SCAN_FIELDS) or fields["version"] != value.version:
            raise ValueError("TrainingJob 通知扫描 Host 返回字段无效")
        return cls(
            str(value.key.id), str(fields["project_id"]), str(fields["state"]),
            _time(fields["started_at"]), str(fields["runner_kind"] or ""),
            str(fields["runner_exec_handle"] or ""), int(fields["retry_attempt"] or 0),
            str(fields["lineage_kind"] or "original"),
            str(fields["parent_job_id"]) if fields["parent_job_id"] else None,
            str(fields["derived_from_job_id"]) if fields["derived_from_job_id"] else None,
            _time(fields["state_changed_at"]), _time(fields["submitted_at"]),
            int(fields["exit_code"]) if fields["exit_code"] is not None else None,
            value.version,
        )


class NotificationRepository:
    """通知仓储：偏好、Webhook、告警的读写与通知扫描查询。"""

    __slots__ = ("__data",)

    def __init__(self, data) -> None:
        """保存宿主数据网关引用，供后续仓储查询使用。"""
        self.__data = data

    def preference(self, project_id: str, user_id: int) -> PreferenceRecord | None:
        """读取用户通知偏好；不存在返回 None。"""
        value = _one(self.__data.repository("TrainingNotificationPreference"), (
            DataFilter("project_id", "eq", project_id), DataFilter("user_id", "eq", user_id),
        ), _PREFERENCE_FIELDS)
        return None if value is None else PreferenceRecord.from_dto(value)

    def ensure_preference(self, project_id: str, user_id: int) -> PreferenceRecord:
        """确保用户偏好存在：缺失时幂等创建默认偏好。"""
        current = self.preference(project_id, user_id)
        if current is not None:
            return current
        value = self.__data.repository("TrainingNotificationPreference").create(
            CreateRecord({
                "project_id": project_id, "user_id": user_id, "enabled": True,
                "channels_json": ["site"], "alert_types_json": [],
                "quiet_hours_json": {}, "rate_limit_seconds": 300,
            }),
            idempotency_key=_key("notification-preference", project_id, user_id),
            select=_PREFERENCE_FIELDS,
        )
        return PreferenceRecord.from_dto(value)

    def update_preference(self, current: PreferenceRecord, changes: dict) -> PreferenceRecord:
        """以 CAS 更新用户通知偏好。"""
        value = self.__data.repository("TrainingNotificationPreference").update(
            RecordKey(current.id), UpdateRecord(changes), expected_version=current.version,
            select=_PREFERENCE_FIELDS,
        )
        return PreferenceRecord.from_dto(value)

    def preferences(self, project_id: str) -> tuple[PreferenceRecord, ...]:
        """列出项目内全部通知偏好，超过 500 条抛错。"""
        page = self.__data.repository("TrainingNotificationPreference").list(DataQuery(
            filters=(DataFilter("project_id", "eq", project_id),),
            ordering=(DataSort("user_id"), DataSort("id")), page_size=500,
            select=_PREFERENCE_FIELDS,
        ))
        if page.total > 500:
            raise ValueError("项目通知偏好超过 500 条")
        return tuple(PreferenceRecord.from_dto(value) for value in page.records)

    def webhooks(self, project_id: str, *, enabled: bool | None = None):
        """列出项目内 Webhook 订阅，可按启用状态过滤。"""
        filters = [DataFilter("project_id", "eq", project_id)]
        if enabled is not None:
            filters.append(DataFilter("enabled", "eq", enabled))
        page = self.__data.repository("TrainingWebhookSubscription").list(DataQuery(
            filters=tuple(filters),
            ordering=(DataSort("created_at"), DataSort("id")), page_size=500,
            select=_WEBHOOK_FIELDS,
        ))
        if page.total > 500:
            raise ValueError("项目 Webhook 超过 500 条")
        return tuple(WebhookRecord.from_dto(value) for value in page.records)

    def webhook(self, project_id: str, webhook_id: str) -> WebhookRecord | None:
        """在项目范围内读取单个 Webhook；不存在或越权返回 None。"""
        value = _one(self.__data.repository("TrainingWebhookSubscription"), (
            DataFilter("id", "eq", webhook_id), DataFilter("project_id", "eq", project_id),
        ), _WEBHOOK_FIELDS)
        return None if value is None else WebhookRecord.from_dto(value)

    def create_webhook(self, values: dict, *, idempotency_key: str) -> WebhookRecord:
        """创建 Webhook 订阅；新建成功时在同一事务写审计事件。"""
        with self.__data.transaction() as transaction:
            value = transaction.repository("TrainingWebhookSubscription").create(
                CreateRecord(values), idempotency_key=idempotency_key, select=_WEBHOOK_FIELDS,
            )
            record = WebhookRecord.from_dto(value)
            if value.created:
                self._append_webhook_audit(transaction, record, actor_id=int(values["created_by_id"]), action="created", changed_fields=("name", "url", "events", "enabled"))
        return record

    def update_webhook(self, current: WebhookRecord, changes: dict, *, actor_id: int) -> WebhookRecord:
        """以 CAS 更新 Webhook 订阅，并记录变更字段审计事件。"""
        with self.__data.transaction() as transaction:
            value = transaction.repository("TrainingWebhookSubscription").update(
                RecordKey(current.id), UpdateRecord(changes), expected_version=current.version,
                select=_WEBHOOK_FIELDS,
            )
            record = WebhookRecord.from_dto(value)
            public_fields = {"events_json": "events"}
            self._append_webhook_audit(transaction, record, actor_id=actor_id, action="updated", changed_fields=tuple(sorted(public_fields.get(key, key) for key in changes)))
        return record

    def record_webhook_delivery(self, current: WebhookRecord, changes: dict) -> WebhookRecord:
        """仅更新投递事实字段（成功时间、错误、失败计数、死信时间）。"""
        if type(changes) is not dict or not changes or set(changes) - _WEBHOOK_DELIVERY_FIELDS:
            raise ValueError("Webhook delivery facts contain unsupported fields")
        value = self.__data.repository("TrainingWebhookSubscription").update(
            RecordKey(current.id), UpdateRecord(changes), expected_version=current.version,
            select=_WEBHOOK_FIELDS,
        )
        return WebhookRecord.from_dto(value)

    def delete_webhook(self, current: WebhookRecord, *, actor_id: int) -> None:
        """以 CAS 删除 Webhook 订阅，并在同一事务写删除审计事件。"""
        with self.__data.transaction() as transaction:
            transaction.repository("TrainingWebhookSubscription").delete(
                RecordKey(current.id), expected_version=current.version,
            )
            self._append_webhook_audit(transaction, current, actor_id=actor_id, action="deleted", changed_fields=("deleted",), enabled=False)

    @staticmethod
    def _append_webhook_audit(transaction: DataTransaction, record: WebhookRecord, *, actor_id: int, action: str, changed_fields: tuple[str, ...], enabled: bool | None = None) -> None:
        """把 Webhook 变更投影为项目审计事件并写入 outbox。"""
        from ..services.webhook_audit_event import ProjectWebhookAuditEvent

        event = ProjectWebhookAuditEvent.from_change(
            actor_id, action, record.project_id, record.id,
            record.version, changed_fields, record.enabled if enabled is None else enabled,
        )
        transaction.repository("JobOutboxEvent").create(
            CreateRecord(event.outbox_values()),
            idempotency_key=event.idempotency_key,
        )

    def alert(self, project_id: str, alert_id: str) -> AlertRecord | None:
        """在项目范围内读取单条告警；不存在或越权返回 None。"""
        value = _one(self.__data.repository("TrainingAlertState"), (
            DataFilter("id", "eq", alert_id), DataFilter("project_id", "eq", project_id),
        ), _ALERT_FIELDS)
        return None if value is None else AlertRecord.from_dto(value)

    def alert_fact(
        self, project_id: str, alert_type: str, entity_id: str,
    ) -> AlertRecord | None:
        """按告警类型与实体 ID 读取告警事实（去重键），不存在返回 None。"""
        value = _one(self.__data.repository("TrainingAlertState"), (
            DataFilter("project_id", "eq", project_id),
            DataFilter("alert_type", "eq", alert_type),
            DataFilter("entity_id", "eq", entity_id),
        ), _ALERT_FIELDS)
        return None if value is None else AlertRecord.from_dto(value)

    def alert_project_scope(self, user_id, is_superuser, ids=None):
        """读取当前用户授权项目的角色，限定为请求范围（如有）。"""
        def pages(model, filters, select, predicate=None):
            page = 1
            while True:
                result = self.__data.repository(model).list(DataQuery(
                    filters=filters, predicate=predicate, ordering=(DataSort("id"),),
                    page=page, page_size=200, select=select))
                yield from result.records
                if page * 200 >= result.total:
                    return
                page += 1
        roles = {}
        member_ids = ()
        if not is_superuser:
            roles = {str(row.fields["project_id"]): str(row.fields["role"]) for row in pages(
                "ProjectMember", (DataFilter("user_id", "eq", user_id),), ("project_id", "role"),
                _ids_predicate("project_id", ids) if ids else None)}
            member_ids = tuple(roles)
        if is_superuser:
            predicate = _ids_predicate("id", ids) if ids else None
        else:
            owner = DataFilter("owner_user_id", "eq", user_id)
            permission = DataPredicate.any_of(owner, _ids_predicate("id", member_ids)) if member_ids else DataPredicate.all_of(owner)
            predicate = DataPredicate.all_of(permission, _ids_predicate("id", ids)) if ids else permission
        visible = {}
        for row in pages("Project", (), ("owner_user_id",), predicate):
            project_id = str(row.key.id)
            visible[project_id] = "owner" if is_superuser or int(row.fields["owner_user_id"]) == user_id else roles.get(project_id, "")
        return visible


    def alert_projects_page(self, ids, *, page, page_size):
        if not ids:
            return (), 0
        result = self.__data.repository("Project").list(DataQuery(
            predicate=_ids_predicate("id", ids), ordering=(DataSort("created_at", "desc"), DataSort("id", "desc")),
            page=page, page_size=page_size, select=("name",),
        ))
        return tuple({"id": str(row.key.id), "name": str(row.fields["name"])} for row in result.records), result.total

    def alert_job_names(self, rows):
        """批量读取本页告警涉及的真实任务名。"""
        ids = tuple(dict.fromkeys(row.job_id for row in rows if row.job_id))
        if not ids:
            return {}
        page = self.__data.repository("TrainingJob").list(DataQuery(
            filters=(DataFilter("id", "in", ids),), page_size=len(ids),
            select=("project_id", "name"),
        ))
        return {(str(row.fields["project_id"]), str(row.key.id)): str(row.fields["name"] or "")
                for row in page.records}

    def alerts_page(
        self, project_id: str | tuple[str, ...] | None, *, status: str | None, alert_type: str | None,
        level: str | None, search: str, page: int, page_size: int,
    ):
        """分页查询项目内告警，支持状态、类型、级别与标题/内容搜索。"""
        if project_id == ():
            return (), 0
        filters = [DataFilter("project_id", "eq", project_id)] if isinstance(project_id, str) else []
        predicates = [_ids_predicate("project_id", project_id)] if isinstance(project_id, tuple) else []
        for field, value in (("status", status), ("alert_type", alert_type), ("level", level)):
            if value:
                filters.append(DataFilter(field, "eq", value))
        if search:
            predicates.append(DataPredicate.any_of(
                DataFilter("title", "contains", search),
                DataFilter("content", "contains", search),
            ))
        predicate = DataPredicate.all_of(*predicates) if predicates else None
        result = self.__data.repository("TrainingAlertState").list(DataQuery(
            filters=tuple(filters), predicate=predicate,
            ordering=(DataSort("last_seen_at", "desc"), DataSort("id", "desc")),
            page=page, page_size=page_size, select=_ALERT_FIELDS,
        ))
        return tuple(AlertRecord.from_dto(value) for value in result.records), result.total

    def alert_counts(self, project_id: str | tuple[str, ...] | None) -> dict[str, int]:
        """返回项目范围的精确告警计数，不泄漏告警记录本体。

        声明式数据端口为每个有界查询返回权威 total，因此计数不依赖用户
        当前打开的分页；且仅暴露告警模型已持久化的状态与级别。
        """
        def count(*, status: str | None = None, level: str | None = None) -> int:
            """按状态/级别统计告警总数（借用分页 total，不取记录本体）。"""
            _rows, total = self.alerts_page(
                project_id,
                status=status,
                alert_type=None,
                level=level,
                search="",
                page=1,
                page_size=1,
            )
            return max(0, int(total))

        return {
            "active": count(status="active"),
            "resolved": count(status="resolved"),
            "error": count(level="error"),
            "total": count(),
        }

    def create_alert(self, values: dict, *, idempotency_key: str) -> AlertRecord:
        """幂等创建告警状态记录。"""
        value = self.__data.repository("TrainingAlertState").create(
            CreateRecord(values), idempotency_key=idempotency_key, select=_ALERT_FIELDS,
        )
        return AlertRecord.from_dto(value)

    def update_alert(self, current: AlertRecord, changes: dict) -> AlertRecord:
        """以 CAS 更新告警状态记录。"""
        value = self.__data.repository("TrainingAlertState").update(
            RecordKey(current.id), UpdateRecord(changes), expected_version=current.version,
            select=_ALERT_FIELDS,
        )
        return AlertRecord.from_dto(value)

    def projects_for_budget_scan(self, limit: int) -> tuple[ProjectRecord, ...]:
        """分页拉取未归档项目至多 limit 条，供预算扫描使用。"""
        rows = []
        page_number = 1
        while len(rows) < limit:
            page = self.__data.repository("Project").list(DataQuery(
                filters=(DataFilter("archived", "eq", False),),
                ordering=(DataSort("created_at"), DataSort("id")), page=page_number,
                page_size=min(500, limit - len(rows)), select=_PROJECT_FIELDS,
            ))
            rows.extend(page.records)
            if len(rows) >= page.total:
                break
            page_number += 1
        return tuple(ProjectRecord.from_dto(value) for value in rows[:limit])

    def user_pools(self, user_ids: tuple[int, ...]) -> dict[int, UserPoolRecord]:
        """批量读取用户资源池映射；空输入返回空字典。"""
        if not user_ids:
            return {}
        from .project_management import _POOL_FIELDS
        page = self.__data.repository("UserResourcePool").list(DataQuery(
            filters=(DataFilter("user_id", "in", user_ids),), page_size=min(500, len(user_ids)),
            select=_POOL_FIELDS,
        ))
        return {
            record.user_id: record
            for record in (UserPoolRecord.from_dto(value) for value in page.records)
        }

    def active_jobs_on_node(self, node_uuid: str):
        """生成器：分页扫描活跃任务，yield (项目 ID, 任务 ID, 名称) 中命中节点者。"""
        jobs = self.__data.repository("TrainingJob")
        page = 1
        while True:
            result = jobs.list(DataQuery(
                filters=(DataFilter("state", "in", ("allocating", "dispatching", "running")),),
                ordering=(DataSort("id"),), page=page, page_size=500,
                select=("project_id", "assigned_node_uuids_json", "name"),
            ))
            for row in result.records:
                nodes = row.fields["assigned_node_uuids_json"]
                if isinstance(nodes, (tuple, list)) and node_uuid in nodes:
                    yield str(row.fields["project_id"]), str(row.key.id), row.fields["name"]
            if page * 500 >= result.total or not result.records:
                return
            page += 1

    def running_jobs(self, *, started_before: datetime, limit: int):
        """拉取开始时间早于阈值且仍在 running 的任务，供超时告警扫描。"""
        rows = []
        page_number = 1
        while len(rows) < limit:
            result = self.__data.repository("TrainingJob").list(DataQuery(
                filters=(
                    DataFilter("state", "eq", "running"),
                    DataFilter("started_at", "is_null", False),
                    DataFilter("started_at", "lte", started_before),
                ),
                ordering=(DataSort("started_at"), DataSort("id")), page=page_number,
                page_size=min(500, limit - len(rows)), select=_JOB_SCAN_FIELDS,
            ))
            rows.extend(result.records)
            if len(rows) >= result.total:
                break
            page_number += 1
        return tuple(JobScanRecord.from_dto(value) for value in rows[:limit])

    def retry_exhausted_jobs(
        self, *, threshold: int, states: tuple[str, ...], limit: int,
    ):
        """拉取重试次数达到阈值且处于指定状态的 retry 谱系任务。"""
        rows = []
        page_number = 1
        while len(rows) < limit:
            result = self.__data.repository("TrainingJob").list(DataQuery(
                filters=(
                    DataFilter("lineage_kind", "eq", "retry"),
                    DataFilter("retry_attempt", "gte", threshold),
                    DataFilter("state", "in", states),
                ),
                ordering=(
                    DataSort("state_changed_at", "desc"),
                    DataSort("submitted_at", "desc"), DataSort("id"),
                ),
                page=page_number, page_size=min(500, limit - len(rows)),
                select=_JOB_SCAN_FIELDS,
            ))
            rows.extend(result.records)
            if len(rows) >= result.total:
                break
            page_number += 1
        return tuple(JobScanRecord.from_dto(value) for value in rows[:limit])

    def latest_job_observations(
        self, job_ids: tuple[str, ...], *, model: str,
    ) -> dict[str, datetime]:
        """经命名聚合读取各任务最新日志/指标观测时间。"""
        if not job_ids:
            return {}
        name = (
            "notification_latest_log_by_job"
            if model == "TrainingJobLogChunk"
            else "notification_latest_metric_by_job"
        )
        result = self.__data.repository(model).query_named(NamedQueryRequest(
            name=name,
            filters=DataPredicate.all_of(DataFilter("job_id", "in", job_ids)),
        ))
        if not isinstance(result, PageDTO):
            raise ValueError("通知观测聚合 Host 返回无效")
        observations = {}
        for value in result.records:
            job_id = value.fields.get("job_id")
            latest = _time(value.fields.get("value"))
            if job_id is not None and latest is not None:
                observations[str(job_id)] = latest
        return observations

    def job_entrypoint(self, job_id: str) -> str:
        """读取任务入口命令；任务不存在返回空串。"""
        value = _one(
            self.__data.repository("TrainingJob"),
            (DataFilter("id", "eq", job_id),), ("entrypoint",),
        )
        return "" if value is None else str(value.fields["entrypoint"] or "")


__all__ = (
    "AlertRecord", "JobScanRecord", "NotificationRepository", "PreferenceRecord",
    "WebhookRecord",
)
