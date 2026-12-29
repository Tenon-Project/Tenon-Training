"""工作区维护服务：周期清理过期意图、回收恢复点、对账运行时绑定并请求逾期停止。"""
from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Callable

from src.plugin_sdk.errors import PluginError
from src.plugin_sdk.time import parse_datetime_value

from ..repositories import WorkspaceMaintenanceRepository
from .lifecycle import WorkspaceConflict, WorkspaceLifecycleService


class WorkspaceMaintenanceService:
    """工作区维护服务：清理失败意图、回收恢复点、对账运行时绑定与请求逾期停止。"""

    def __init__(
        self,
        repository: WorkspaceMaintenanceRepository,
        *,
        lifecycle: WorkspaceLifecycleService,
        dispatch_operation: Callable[[dict[str, object]], None] | None = None,
        dispatch_training_submission: Callable[[dict[str, object]], None] | None = None,
        dispatch_image_migration: Callable[[dict[str, object]], None] | None = None,
        dispatch_deploy_key_migration: Callable[[dict[str, object]], None] | None = None,
        dispatch_stop_notice: Callable[[dict[str, object]], None] | None = None,
        resolve_runtime_absence: Callable[[str], object] | None = None,
        delete_recovery_point: Callable[[dict[str, object]], object] | None = None,
    ) -> None:
        """初始化维护服务：校验并注入仓储、生命周期与各派发/解析回调。"""
        if type(repository) is not WorkspaceMaintenanceRepository:
            raise TypeError("repository must be WorkspaceMaintenanceRepository")
        if type(lifecycle) is not WorkspaceLifecycleService:
            raise TypeError("lifecycle must be WorkspaceLifecycleService")
        for callback in (
            dispatch_operation, dispatch_training_submission, dispatch_image_migration,
            dispatch_deploy_key_migration, dispatch_stop_notice,
            resolve_runtime_absence, delete_recovery_point,
        ):
            if callback is not None and not callable(callback):
                raise TypeError("workspace maintenance callback must be callable")
        self._repository = repository
        self._lifecycle = lifecycle
        self._dispatch_operation = dispatch_operation
        self._dispatch_training_submission = dispatch_training_submission
        self._dispatch_image_migration = dispatch_image_migration
        self._dispatch_deploy_key_migration = dispatch_deploy_key_migration
        self._dispatch_stop_notice = dispatch_stop_notice
        self._resolve_runtime_absence = resolve_runtime_absence
        self._delete_recovery_point = delete_recovery_point

    def run(
        self,
        *,
        now: datetime,
        idle_grace_seconds: int = 300,
        dormant_after_seconds: int = 7 * 86400,
        expire_after_seconds: int = 30 * 86400,
        recovery_retention_seconds: int = 30 * 86400,
        recovery_keep_versions: int = 3,
        limit: int = 100,
    ) -> dict[str, int]:
        """执行一轮维护：校验时间窗与限额，清理意图、回收恢复点、对账绑定并请求停止。

        Args:
            now: 当前时间（须为带时区 datetime）。
            idle_grace_seconds: 空闲宽限秒数（30 到 3600）。
            dormant_after_seconds: 休眠判定的秒数阈值。
            expire_after_seconds: 过期判定的秒数阈值（须大于休眠阈值）。
            recovery_retention_seconds: 恢复点保留秒数。
            recovery_keep_versions: 每个工作区保留的恢复点版本数。
            limit: 单轮处理的候选数量上限（1 到 1000）。

        Returns:
            含各类计数（归一化、对账、入队、删除等）的字典。

        Raises:
            ValueError: 时间窗或限额参数非法。
        """
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be a timezone-aware datetime")
        now = now.astimezone(timezone.utc)
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        if type(idle_grace_seconds) is not int or not 30 <= idle_grace_seconds <= 3600:
            raise ValueError("idle_grace_seconds must be between 30 and 3600")
        if type(dormant_after_seconds) is not int or dormant_after_seconds < 3600:
            raise ValueError("dormant_after_seconds is invalid")
        if type(expire_after_seconds) is not int or expire_after_seconds <= dormant_after_seconds:
            raise ValueError("expire_after_seconds must exceed dormant_after_seconds")
        if type(recovery_retention_seconds) is not int or not 86400 <= recovery_retention_seconds <= 3650 * 86400:
            raise ValueError("recovery_retention_seconds is invalid")
        if type(recovery_keep_versions) is not int or not 1 <= recovery_keep_versions <= 100:
            raise ValueError("recovery_keep_versions is invalid")

        dispatch_error: Exception | None = None

        def dispatch(
            enqueue: Callable[[dict[str, object]], None],
            tasks: tuple[dict[str, object], ...],
        ) -> int:
            """批量派发任务，记录首个派发错误并返回任务数。"""
            nonlocal dispatch_error
            for task in tasks:
                try:
                    enqueue(dict(task))
                except Exception as error:
                    if dispatch_error is None:
                        dispatch_error = error
            return len(tasks)

        failed_intents_normalized = (
            self._repository.normalize_failed_workspace_intents(limit=limit)
        )
        reconciled = self._reconcile_runtime_bindings(now=now, limit=limit)
        remaining = max(0, limit - reconciled)
        runtime_retried = 0
        if self._dispatch_operation is not None and remaining:
            runtime_retried = dispatch(
                self._dispatch_operation,
                self._repository.retry_runtime_tasks(now=now, limit=remaining),
            )
        if self._dispatch_training_submission is not None:
            dispatch(
                self._dispatch_training_submission,
                self._repository.retry_training_tasks(now=now, limit=limit),
            )
        remaining = max(0, remaining - runtime_retried)
        stop_notices_sent = self._request_imminent_stop_notices(
            now=now, limit=remaining
        )
        remaining = max(0, remaining - stop_notices_sent)
        stop_requested = self._request_overdue_stops(now=now, limit=remaining)
        remaining = max(0, remaining - stop_requested)
        idle_marked = self._repository.mark_idle(
            now=now, grace_seconds=idle_grace_seconds, limit=remaining
        )
        remaining = max(0, remaining - idle_marked)
        expired_marked = self._repository.mark_state(
            current="dormant", target="expired", timestamp_field="expires_at", now=now,
            cutoff=now - timedelta(seconds=expire_after_seconds), limit=remaining,
        )
        remaining = max(0, remaining - expired_marked)
        for expired in self._repository.expired_candidates(
            now=now, cutoff=now - timedelta(seconds=expire_after_seconds), limit=limit,
        ):
            try:
                self._lifecycle.request_delete(
                    workspace_id=expired["id"], project_id=expired["project_id"],
                    actor_user_id=0, expected_version=expired["version"],
                    operation_id=str(uuid.uuid4()), system_reason="workspace_expired",
                    idempotency_key=f"expire-delete:{expired['id']}:{expired['version']}",
                )
            except WorkspaceConflict:
                continue
            except Exception as error:
                if dispatch_error is None:
                    dispatch_error = error
        dormant_marked = self._repository.mark_state(
            current="stopped", target="dormant", timestamp_field="dormant_at", now=now,
            cutoff=now - timedelta(seconds=dormant_after_seconds), limit=remaining,
        )
        image_count = deploy_key_migration_count = 0
        if self._dispatch_image_migration is not None:
            image_count = dispatch(
                self._dispatch_image_migration, self._repository.image_migration_tasks(limit=limit)
            )
        if self._dispatch_deploy_key_migration is not None:
            deploy_key_migration_count = dispatch(
                self._dispatch_deploy_key_migration,
                self._repository.deploy_key_migration_tasks(limit=limit),
            )
        deleted, cleanup_failed = self._cleanup_recovery_points(
            now=now,
            cutoff=now - timedelta(seconds=recovery_retention_seconds),
            keep_versions=recovery_keep_versions,
            limit=limit,
        )
        if dispatch_error is not None:
            raise dispatch_error
        return {
            "runtime_bindings_reconciled": reconciled,
            "failed_workspace_intents_normalized": failed_intents_normalized,
            "runtime_operations_retried": runtime_retried,
            "idle_marked": idle_marked,
            "stop_notices_sent": stop_notices_sent,
            "stop_requested": stop_requested,
            "dormant_marked": dormant_marked,
            "expired_marked": expired_marked,
            "image_migrations_enqueued": image_count,
            "deploy_key_migrations_enqueued": deploy_key_migration_count,
            "recovery_points_deleted": deleted,
            "recovery_cleanup_failed": cleanup_failed,
        }

    def _cleanup_recovery_points(
        self, *, now: datetime, cutoff: datetime, keep_versions: int, limit: int
    ) -> tuple[int, int]:
        """清理过期恢复点：暂存、调用删除回调并落库结果，返回 (成功, 失败) 数。"""
        if self._delete_recovery_point is None or limit <= 0:
            return 0, 0
        deleted = failed = 0
        for recovery_id in self._repository.cleanup_candidates(
            cutoff=cutoff, keep_versions=keep_versions, limit=limit
        ):
            staged = self._repository.begin_cleanup(
                recovery_id=recovery_id, cutoff=cutoff, keep_versions=keep_versions
            )
            if staged is None:
                continue
            request = staged["request"]
            succeeded = False
            try:
                result = self._delete_recovery_point(dict(request))
                succeeded = (
                    isinstance(result, Mapping)
                    and set(result) == {"workspace_id", "volume_ref", "recovery_ref", "deleted"}
                    and result["workspace_id"] == request["workspace_id"]
                    and result["volume_ref"] == request["volume_ref"]
                    and result["recovery_ref"] == request["recovery_ref"]
                    and result["deleted"] is True
                )
            except Exception:
                succeeded = False
            self._repository.finish_cleanup(
                recovery_id=recovery_id,
                expected_version=staged["expected_version"],
                now=now,
                succeeded=succeeded,
            )
            if succeeded:
                deleted += 1
            else:
                failed += 1
        return deleted, failed

    def _reconcile_runtime_bindings(self, *, now: datetime, limit: int) -> int:
        """对账运行时绑定：解析运行时缺席并释放失活绑定，返回对账数。"""
        if self._resolve_runtime_absence is None or limit <= 0:
            return 0
        reconciled = 0
        for candidate in self._repository.runtime_binding_candidates(limit=limit):
            workspace_id = candidate["workspace_id"]
            try:
                resolved = self._parse_runtime_absence(
                    self._resolve_runtime_absence(workspace_id), workspace_id=workspace_id
                )
            except Exception:
                continue
            if resolved["absent"] is not True:
                continue
            if self._repository.release_inactive_runtime_binding(
                workspace_id=workspace_id,
                lease_id=candidate["lease_id"],
                expected_sync_version=candidate["sync_version"],
                now=now,
            ):
                reconciled += 1
        return reconciled

    @staticmethod
    def _parse_runtime_absence(value: object, *, workspace_id: str) -> dict[str, object]:
        """校验运行时缺席响应的字段与身份合法性，返回原字典。"""
        if type(value) is not dict or set(value) != {'workspace_id', 'absent'}:
            raise ValueError('Runtime absence response fields are invalid')
        if value['workspace_id'] != workspace_id or type(value['absent']) is not bool:
            raise ValueError('Runtime absence response identity is invalid')
        return dict(value)

    def _request_overdue_stops(self, *, now: datetime, limit: int) -> int:
        """为逾期候选工作区请求系统停止，返回成功请求数。"""
        requested = 0
        for candidate in self._repository.overdue_stop_candidates(now=now, limit=limit):
            workspace, reason = candidate["workspace"], candidate["reason"]
            try:
                self._lifecycle.request_system_stop(
                    workspace_id=workspace["id"], project_id=workspace["project_id"],
                    expected_version=workspace["version"], operation_id=str(uuid.uuid4()),
                    idempotency_key=f"auto-stop:{workspace['id']}:{workspace['version']}:{reason}",
                    reason=reason,
                )
            except WorkspaceConflict:
                continue
            requested += 1
        return requested

    def _request_imminent_stop_notices(self, *, now: datetime, limit: int) -> int:
        """扫描 120 秒窗口内即将逾期的候选工作区并派发 stop_notice。

        :param now: 当前时间（UTC）。
        :param limit: 最多处理的候选数量。
        :returns: 成功派发 stop_notice 的工作区数量。
        """
        if self._dispatch_stop_notice is None or limit <= 0:
            return 0
        sent = 0
        for candidate in self._repository.imminent_stop_candidates(
            now=now, notice_lead_seconds=120, limit=limit
        ):
            workspace, reason = candidate["workspace"], candidate["reason"]
            workspace_id = workspace["id"]
            expected_version = workspace["version"]
            deadline_field = (
                "max_run_deadline" if reason == "max_runtime" else "idle_deadline"
            )
            # Host SDK serializes datetime fields as ISO strings. Require an
            # explicit timezone rather than interpreting a malformed/naive
            # value as a deadline; do not warn after the deadline elapsed.
            raw_deadline = workspace.get(deadline_field)
            if isinstance(raw_deadline, str):
                try:
                    raw_deadline = datetime.fromisoformat(raw_deadline)
                except ValueError:
                    continue
            if not isinstance(raw_deadline, datetime) or raw_deadline.utcoffset() is None:
                continue
            deadline_value = parse_datetime_value(raw_deadline)
            if deadline_value is None or not now < deadline_value <= now + timedelta(seconds=120):
                continue
            # 倒计时取实际剩余秒数，下限 120（契约要求至少提前 120 秒预警）、
            # 上限 600（扩展端与 IPC 校验上限一致）。扫描窗口为 now+120，
            # 剩余秒数通常落在 0-120 之间，故取 max(120, remaining) 后恒为 120；
            # 保留计算是为了未来可配置更长预警窗口时直接生效。
            remaining_seconds = int((deadline_value - now).total_seconds())
            countdown_seconds = min(600, max(120, remaining_seconds))
            payload = {
                "workspace_id": workspace_id,
                "project_id": workspace["project_id"],
                "expected_version": expected_version,
                "reason": reason,
                "countdown_seconds": countdown_seconds,
                "idempotency_key": (
                    f"workspace-stop-notice:{workspace_id}:{expected_version}"
                ),
                "request_id": str(uuid.uuid4()),
            }
            try:
                self._dispatch_stop_notice(dict(payload))
            except Exception:
                # stop_notice 是 best-effort 预警，派发失败不阻塞 reconcile。
                continue
            if self._repository.mark_stop_notice_sent(
                workspace_id=workspace_id,
                expected_version=expected_version,
                now=now,
            ):
                sent += 1
        return sent


__all__ = ["WorkspaceMaintenanceService"]
