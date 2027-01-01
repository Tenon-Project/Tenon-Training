"""崩溃可恢复的声明式数据层 Outbox 发布器。"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Mapping

from src.plugin_sdk import Log
from src.plugin_sdk.data import DataClient
from src.plugin_sdk.errors import PluginConflictError

from ..repositories.outbox_publisher import OutboxPublishRecord, OutboxPublisherRepository
from ..dtos import ActorContext
from ..exceptions import Conflict, Forbidden, NotFound
from .webhook_audit_event import WEBHOOK_AUDIT_EVENTS
from ..managed_repository_contracts import AUDIT_EVENTS as MANAGED_REPOSITORY_AUDIT_EVENTS
from ..scheduler.guard_execution import QUEUE_GUARD_AUDIT_EVENTS

from .reliable_logs import LOG_FRAME_EVENT
from .reliable_batches import BATCH_EVENT, CLEANUP_EVENT, GAP_EVENT
from ..repositories.reliable_output_retention import BUSINESS_OUTPUT_DELETE_EVENT, GUARDED_PURGE_EVENT
from ..reliable_log_keys import PLATFORM_LOG_PUSH_EVENT

AUDIT_FACT_EVENTS = WEBHOOK_AUDIT_EVENTS | MANAGED_REPOSITORY_AUDIT_EVENTS | QUEUE_GUARD_AUDIT_EVENTS | {LOG_FRAME_EVENT, BATCH_EVENT, CLEANUP_EVENT, GAP_EVENT, GUARDED_PURGE_EVENT, BUSINESS_OUTPUT_DELETE_EVENT, PLATFORM_LOG_PUSH_EVENT}


@dataclass(frozen=True, slots=True)
class OutboxPublisherDependencies:
    """发布器的注入依赖：发布、消费、时钟、claim token 工厂、审计回放与单调时钟。"""

    publish: Callable[[str, Mapping[str, object]], None]
    consume: Callable[[OutboxPublishRecord], None]
    now: Callable[[], datetime]
    token: Callable[[str, int], str]
    audit_replay: Callable[[ActorContext, OutboxPublishRecord], None]
    monotonic: Callable[[], float] = time.monotonic


def _counts(*, processed=0, published=0, failed=0, dead_lettered=0):
    """构造四项计数结果字典。"""
    return {
        "processed_count": processed,
        "published_count": published,
        "failed_count": failed,
        "dead_lettered_count": dead_lettered,
    }


class OutboxPublisherV3Service:
    """Outbox 发布服务：claim 抢占后发布，失败计次，超限进入死信。"""

    __slots__ = ("__dependencies", "__repository")

    def __init__(self, data: DataClient, dependencies: OutboxPublisherDependencies) -> None:
        """绑定数据层与注入依赖；类型不符抛 TypeError。"""
        if type(data) is not DataClient or type(dependencies) is not OutboxPublisherDependencies:
            raise TypeError("OutboxPublisherV3Service 依赖无效")
        self.__repository = OutboxPublisherRepository(data)
        self.__dependencies = dependencies

    def _publish_one(
        self, current: OutboxPublishRecord, *, max_attempts: int,
    ) -> dict[str, int]:
        """发布单条事件：生成 token 并 claim，成功后发布或触发消费。

        Args:
            current: 待发布的 Outbox 记录。
            max_attempts: 失败计次上限，超限写入死信时间。

        Returns:
            四项计数结果；claim 冲突视为已被他人处理。
        """
        token = self.__dependencies.token(current.id, current.version)
        if type(token) is not str or len(token) != 64:
            raise ValueError("outbox token factory 返回无效")
        try:
            claimed = self.__repository.claim(
                current, token=token, now=self.__dependencies.now(),
            )
        except PluginConflictError:
            return _counts(processed=1)
        try:
            if current.event_type in AUDIT_FACT_EVENTS:
                self.__dependencies.consume(claimed)
            else:
                self.__dependencies.publish(current.event_type, current.payload)
        except Exception as exc:
            try:
                failed = self.__repository.fail(
                    claimed, token=token, now=self.__dependencies.now(),
                    error=type(exc).__name__, max_attempts=max_attempts,
                )
            except PluginConflictError:
                return _counts(processed=1, failed=1)
            return _counts(
                processed=1, failed=1,
                dead_lettered=1 if failed.dead_lettered_at is not None else 0,
            )
        published = self.__repository.succeed(
            claimed, token=token, now=self.__dependencies.now(),
        )
        if current.event_type not in AUDIT_FACT_EVENTS:
            try:
                self.__dependencies.consume(published)
            except Exception as exc:
                Log.warning(
                    f"[training-core/outbox] post-publish consumer failed "
                    f"event_id={published.id} error={type(exc).__name__}"
                )
        return _counts(processed=1, published=1)

    def publish_event(self, event_id: object, *, max_attempts: int = 5) -> dict[str, int]:
        """发布指定事件；已发布、已死信或已有在途 claim 时跳过。

        Args:
            event_id: Outbox 事件标识。
            max_attempts: 失败计次上限（1 到 20）。

        Returns:
            四项计数结果；跳过时全部为零。

        Raises:
            ValueError: max_attempts 越界。
        """
        if type(max_attempts) is not int or not 1 <= max_attempts <= 20:
            raise ValueError("max_attempts 无效")
        current = self.__repository.get(event_id)
        if current is None or current.published or current.dead_lettered_at is not None:
            return _counts()
        if current.claim_token and current.claimed_at is not None:
            return _counts(processed=1)
        return self._publish_one(current, max_attempts=max_attempts)

    def drain(
        self,
        *,
        max_attempts: int = 5,
        limit: int = 100,
        claim_timeout_seconds: int = 120,
        budget_seconds: float = 30.0,
    ) -> dict[str, int]:
        """按时间预算批量排空待发布 Outbox 事件。

        Args:
            max_attempts: 失败计次上限（1 到 20）。
            limit: 单轮拉取条数上限。
            claim_timeout_seconds: 在途 claim 的过期秒数。
            budget_seconds: 本轮处理的单调时钟预算（0 到 60 秒）。

        Returns:
            累计的四项计数结果。

        Raises:
            ValueError: max_attempts 或 budget_seconds 越界。
        """
        if type(max_attempts) is not int or not 1 <= max_attempts <= 20:
            raise ValueError("max_attempts 无效")
        if not isinstance(budget_seconds, (int, float)) or not 0 < budget_seconds <= 60:
            raise ValueError("budget_seconds 无效")
        pending = self.__repository.pending(
            now=self.__dependencies.now(), claim_timeout_seconds=claim_timeout_seconds, limit=limit,
        )
        totals = _counts()
        started = self.__dependencies.monotonic()
        for current in pending:
            if self.__dependencies.monotonic() - started > budget_seconds:
                break
            result = self._publish_one(current, max_attempts=max_attempts)
            for key in totals:
                totals[key] += result[key]
        return totals

    def replay_dead_letter(
        self, actor: ActorContext, event_id: object,
    ) -> OutboxPublishRecord:
        """系统管理员重放死信事件并记录审计。

        Args:
            actor: 调用者上下文；必须是匿名检查通过的系统管理员。
            event_id: Outbox 事件标识。

        Returns:
            重放后的新 Outbox 记录。

        Raises:
            Forbidden: 调用者不是系统管理员。
            NotFound: 事件不存在。
            Conflict: 事件已发布。
        """
        if type(actor) is not ActorContext or actor.is_anonymous or not actor.is_superuser:
            raise Forbidden("只有系统管理员可以重放 Outbox 事件")
        current = self.__repository.get(event_id)
        if current is None:
            raise NotFound("Outbox 事件不存在")
        if current.published:
            raise Conflict("已发布事件不能重放")
        replayed = self.__repository.replay(current)
        self.__dependencies.audit_replay(actor, replayed)
        return replayed


def new_claim_token(event_id: str, version: int) -> str:
    """生成 64 位十六进制 claim token：事件、版本与纳秒时间的 SHA-256。"""
    return hashlib.sha256(f"{event_id}:{version}:{time.time_ns()}".encode("utf-8")).hexdigest()


__all__ = (
    "OutboxPublisherDependencies",
    "OutboxPublisherV3Service",
    "new_claim_token",
)
