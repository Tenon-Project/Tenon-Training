"""项目 Webhook 变更的类型化审计事件构造与 outbox 载荷生成。"""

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
    """项目 Webhook 审计事件：记录操作者、动作、变更字段与幂等键。"""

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
        """校验各字段后构造审计事件，并生成确定性幂等键。

        Args:
            actor_id: 操作者用户 id（正整数）。
            action: 动作（created/updated/deleted）。
            project_id: 项目 uuid。
            webhook_id: Webhook uuid。
            version: 版本号（非负整数）。
            changed_fields: 变更字段元组（非空、唯一、属于允许集合）。
            enabled: 启用状态（可为 None）。

        Returns:
            构造完成的审计事件。

        Raises:
            ValueError: 任一字段校验失败时抛出。
        """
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
        """生成 outbox 事件载荷（含聚合 id、项目、事件类型与序列化 JSON）。"""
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
