"""Typed audit facts for project Webhook mutations."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass

_EVENTS = {
    "created": "training.webhook.created",
    "updated": "training.webhook.updated",
    "deleted": "training.webhook.deleted",
}
WEBHOOK_AUDIT_EVENTS = frozenset(_EVENTS.values())
_FIELDS = frozenset({"name", "url", "events", "enabled", "deleted"})


@dataclass(frozen=True, slots=True)
class ProjectWebhookAuditEvent:
    actor_id: int
    event_type: str
    project_id: str
    webhook_id: str
    changed_fields: tuple[str, ...]
    enabled: bool | None
    idempotency_key: str

    @classmethod
    def from_change(
        cls,
        actor_id: int,
        action: str,
        project_id: str,
        webhook_id: str,
        version: int,
        changed_fields: tuple[str, ...],
        enabled: bool | None,
    ) -> "ProjectWebhookAuditEvent":
        if type(actor_id) is not int or actor_id <= 0:
            raise ValueError("Webhook audit actor is invalid")
        if action not in _EVENTS:
            raise ValueError("Webhook audit action is invalid")
        project = str(uuid.UUID(project_id))
        webhook = str(uuid.UUID(webhook_id))
        if type(version) is not int or version < 0:
            raise ValueError("Webhook audit version is invalid")
        if type(changed_fields) is not tuple or not changed_fields or any(type(field) is not str or field not in _FIELDS for field in changed_fields):
            raise ValueError("Webhook audit field list is invalid")
        if len(set(changed_fields)) != len(changed_fields):
            raise ValueError("Webhook audit fields must be unique")
        if enabled is not None and type(enabled) is not bool:
            raise ValueError("Webhook audit enabled state is invalid")
        event_type = _EVENTS[action]
        key = hashlib.sha256(f"{event_type}:{project}:{webhook}:{version}".encode()).hexdigest()
        return cls(actor_id, event_type, project, webhook, changed_fields, enabled, f"training-webhook-audit:{key}")

    def outbox_values(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "actor_user_id": self.actor_id,
            "project_id": self.project_id,
            "webhook_id": self.webhook_id,
            "changed_fields": list(self.changed_fields),
        }
        if self.enabled is not None:
            payload["enabled"] = self.enabled
        return {
            "aggregate_id": self.webhook_id,
            "project_id": self.project_id,
            "event_type": self.event_type,
            "payload_json": json.loads(json.dumps(payload, ensure_ascii=False, sort_keys=True)),
        }
