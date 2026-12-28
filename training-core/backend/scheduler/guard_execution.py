"""队列审批（guard）操作的执行幂等登记与结果核对。"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256

from src.plugin_sdk.data import CreateRecord, DataClient, DataFilter, DataQuery, DataTransaction
from src.plugin_sdk.errors import PluginConflictError


QUEUE_GUARD_ACTIONS = {
    "training.adjust_job_priority": "scheduler.queue.adjust_priority",
    "training.requeue_job": "scheduler.queue.requeue",
    "training.cancel_job": "scheduler.queue.cancel",
}
QUEUE_GUARD_AUDIT_EVENTS = frozenset(QUEUE_GUARD_ACTIONS.values())


def queue_audit_content(result: Mapping[str, object]) -> str:
    """把队列审批结果序列化为规范 JSON 审计内容。"""
    return json.dumps(
        {"resource": "queue_entry", **result},
        ensure_ascii=False, separators=(",", ":"), sort_keys=True,
    )


@dataclass(frozen=True)
class QueueGuardExecution:
    """队列审批执行身份：幂等键、载荷哈希与执行人。"""

    idempotency_key: str
    payload_hash: str
    actor_user_id: int

    def __post_init__(self) -> None:
        """校验执行身份三要素；无效抛 ValueError。"""
        if (
            type(self.idempotency_key) is not str or not self.idempotency_key
            or type(self.payload_hash) is not str or not self.payload_hash
            or type(self.actor_user_id) is not int or self.actor_user_id < 1
        ):
            raise ValueError("审批执行身份无效")

    @property
    def outbox_key(self) -> str:
        """由幂等键摘要派生 outbox 幂等键。"""
        digest = sha256(self.idempotency_key.encode("utf-8")).hexdigest()
        return f"queue-guard:{digest}"


def read_queue_guard_result(
    data: DataClient | DataTransaction,
    execution: QueueGuardExecution,
    *,
    action: str,
    job_id: str,
) -> dict[str, object] | None:
    """读取已登记的审批执行结果；未执行返回 None，不匹配抛不可重试冲突。"""
    page = data.repository("JobOutboxEvent").list(DataQuery(
        filters=(DataFilter("idempotency_key", "eq", execution.outbox_key),),
        select=("aggregate_id", "event_type", "payload_json"),
        page_size=1,
    ))
    if not page.records:
        return None
    fields = page.records[0].fields
    payload = fields["payload_json"]
    if (
        fields["aggregate_id"] != job_id
        or fields["event_type"] != action
        or payload["actor_user_id"] != execution.actor_user_id
        or payload["approval_payload_hash"] != execution.payload_hash
    ):
        raise PluginConflictError("审批执行结果与当前操作不匹配", retryable=False)
    return dict(payload["result"])


def record_queue_guard_result(
    transaction: DataTransaction,
    execution: QueueGuardExecution,
    *,
    action: str,
    job_id: str,
    result: dict[str, object],
) -> None:
    """登记审批执行结果到 outbox；已登记过视为重复执行抛冲突。"""
    recorded = transaction.repository("JobOutboxEvent").create(CreateRecord({
        "aggregate_id": job_id,
        "project_id": None,
        "event_type": action,
        "payload_json": {
            "actor_user_id": execution.actor_user_id,
            "approval_payload_hash": execution.payload_hash,
            "result": result,
        },
        "published": False,
    }), idempotency_key=execution.outbox_key, select=("event_type",))
    if not recorded.created:
        raise PluginConflictError("审批操作已执行")
