"""Declared persistence for notification preferences, webhooks, and alerts."""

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


def _key(prefix: str, *values: object) -> str:
    digest = hashlib.sha256("\0".join(str(value) for value in values).encode()).hexdigest()
    return f"{prefix}:{digest}"


def _time(value: object) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _one(repository, filters, fields):
    page = repository.list(DataQuery(
        filters=tuple(filters), page_size=1, select=tuple(fields),
    ))
    return page.records[0] if page.records else None


@dataclass(frozen=True, slots=True)
class PreferenceRecord:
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
    __slots__ = ("__data",)

    def __init__(self, data) -> None:
        self.__data = data

    def preference(self, project_id: str, user_id: int) -> PreferenceRecord | None:
        value = _one(self.__data.repository("TrainingNotificationPreference"), (
            DataFilter("project_id", "eq", project_id), DataFilter("user_id", "eq", user_id),
        ), _PREFERENCE_FIELDS)
        return None if value is None else PreferenceRecord.from_dto(value)

    def ensure_preference(self, project_id: str, user_id: int) -> PreferenceRecord:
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
        value = self.__data.repository("TrainingNotificationPreference").update(
            RecordKey(current.id), UpdateRecord(changes), expected_version=current.version,
            select=_PREFERENCE_FIELDS,
        )
        return PreferenceRecord.from_dto(value)

    def preferences(self, project_id: str) -> tuple[PreferenceRecord, ...]:
        page = self.__data.repository("TrainingNotificationPreference").list(DataQuery(
            filters=(DataFilter("project_id", "eq", project_id),),
            ordering=(DataSort("user_id"), DataSort("id")), page_size=500,
            select=_PREFERENCE_FIELDS,
        ))
        if page.total > 500:
            raise ValueError("项目通知偏好超过 500 条")
        return tuple(PreferenceRecord.from_dto(value) for value in page.records)

    def webhooks(self, project_id: str, *, enabled: bool | None = None):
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
        value = _one(self.__data.repository("TrainingWebhookSubscription"), (
            DataFilter("id", "eq", webhook_id), DataFilter("project_id", "eq", project_id),
        ), _WEBHOOK_FIELDS)
        return None if value is None else WebhookRecord.from_dto(value)

    def create_webhook(self, values: dict, *, idempotency_key: str) -> WebhookRecord:
        with self.__data.transaction() as transaction:
            value = transaction.repository("TrainingWebhookSubscription").create(
                CreateRecord(values), idempotency_key=idempotency_key, select=_WEBHOOK_FIELDS,
            )
            record = WebhookRecord.from_dto(value)
            if value.created:
                self._append_webhook_audit(transaction, record, actor_id=int(values["created_by_id"]), action="created", changed_fields=("name", "url", "events", "enabled"))
        return record

    def update_webhook(self, current: WebhookRecord, changes: dict, *, actor_id: int) -> WebhookRecord:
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
        if type(changes) is not dict or not changes or set(changes) - _WEBHOOK_DELIVERY_FIELDS:
            raise ValueError("Webhook delivery facts contain unsupported fields")
        value = self.__data.repository("TrainingWebhookSubscription").update(
            RecordKey(current.id), UpdateRecord(changes), expected_version=current.version,
            select=_WEBHOOK_FIELDS,
        )
        return WebhookRecord.from_dto(value)

    def delete_webhook(self, current: WebhookRecord, *, actor_id: int) -> None:
        with self.__data.transaction() as transaction:
            transaction.repository("TrainingWebhookSubscription").delete(
                RecordKey(current.id), expected_version=current.version,
            )
            self._append_webhook_audit(transaction, current, actor_id=actor_id, action="deleted", changed_fields=("deleted",), enabled=False)

    @staticmethod
    def _append_webhook_audit(transaction: DataTransaction, record: WebhookRecord, *, actor_id: int, action: str, changed_fields: tuple[str, ...], enabled: bool | None = None) -> None:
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
        value = _one(self.__data.repository("TrainingAlertState"), (
            DataFilter("id", "eq", alert_id), DataFilter("project_id", "eq", project_id),
        ), _ALERT_FIELDS)
        return None if value is None else AlertRecord.from_dto(value)

    def alert_fact(
        self, project_id: str, alert_type: str, entity_id: str,
    ) -> AlertRecord | None:
        value = _one(self.__data.repository("TrainingAlertState"), (
            DataFilter("project_id", "eq", project_id),
            DataFilter("alert_type", "eq", alert_type),
            DataFilter("entity_id", "eq", entity_id),
        ), _ALERT_FIELDS)
        return None if value is None else AlertRecord.from_dto(value)

    def alerts_page(
        self, project_id: str, *, status: str | None, alert_type: str | None,
        level: str | None, search: str, page: int, page_size: int,
    ):
        filters = [DataFilter("project_id", "eq", project_id)]
        for field, value in (("status", status), ("alert_type", alert_type), ("level", level)):
            if value:
                filters.append(DataFilter(field, "eq", value))
        predicate = None
        if search:
            predicate = DataPredicate.any_of(
                DataFilter("title", "contains", search),
                DataFilter("content", "contains", search),
            )
        result = self.__data.repository("TrainingAlertState").list(DataQuery(
            filters=tuple(filters), predicate=predicate,
            ordering=(DataSort("last_seen_at", "desc"), DataSort("id", "desc")),
            page=page, page_size=page_size, select=_ALERT_FIELDS,
        ))
        return tuple(AlertRecord.from_dto(value) for value in result.records), result.total

    def alert_counts(self, project_id: str) -> dict[str, int]:
        """Return exact project-scoped counts without leaking alert records.

        The declared data port returns an authoritative total for each bounded
        query, so this does not depend on whichever page the user currently
        has open.  It deliberately exposes only states and severities that the
        alert model already persists.
        """
        def count(*, status: str | None = None, level: str | None = None) -> int:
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
        value = self.__data.repository("TrainingAlertState").create(
            CreateRecord(values), idempotency_key=idempotency_key, select=_ALERT_FIELDS,
        )
        return AlertRecord.from_dto(value)

    def update_alert(self, current: AlertRecord, changes: dict) -> AlertRecord:
        value = self.__data.repository("TrainingAlertState").update(
            RecordKey(current.id), UpdateRecord(changes), expected_version=current.version,
            select=_ALERT_FIELDS,
        )
        return AlertRecord.from_dto(value)

    def projects_for_budget_scan(self, limit: int) -> tuple[ProjectRecord, ...]:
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
        value = _one(
            self.__data.repository("TrainingJob"),
            (DataFilter("id", "eq", job_id),), ("entrypoint",),
        )
        return "" if value is None else str(value.fields["entrypoint"] or "")


__all__ = (
    "AlertRecord", "JobScanRecord", "NotificationRepository", "PreferenceRecord",
    "WebhookRecord",
)
