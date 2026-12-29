"""工作区存储治理服务：周期扫描超额任务、发送通知、请求系统停止并驱动恢复就绪。"""
from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone

from src.plugin_sdk.time import ensure_aware_datetime, parse_datetime_value

from ..repositories.storage_governance import WorkspaceStorageGovernanceRepository
from .lifecycle import WorkspaceConflict, WorkspaceLifecycleService


class WorkspaceStorageGovernanceService:
    """工作区存储治理服务：扫描超额任务、通知属主、请求系统停止并处理恢复就绪工作区。"""

    def __init__(
        self,
        repository: WorkspaceStorageGovernanceRepository,
        *,
        lifecycle: WorkspaceLifecycleService,
        send_notification: Callable[..., object],
        write_audit: Callable[[int, str], object],
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        """初始化存储治理服务：校验并注入仓储、生命周期、通知、审计与时钟依赖。"""
        if type(repository) is not WorkspaceStorageGovernanceRepository:
            raise TypeError("repository must be WorkspaceStorageGovernanceRepository")
        if type(lifecycle) is not WorkspaceLifecycleService:
            raise TypeError("lifecycle must be WorkspaceLifecycleService")
        if not all(callable(item) for item in (send_notification, write_audit, now)):
            raise TypeError("storage governance callback invalid")
        self._repository = repository
        self._lifecycle = lifecycle
        self._send_notification = send_notification
        self._write_audit = write_audit
        self._now = now

    def run(self, *, limit: int = 100) -> dict[str, int]:
        """执行一轮存储治理：标记已解决任务、发送超额通知、对超额工作区请求系统停止。

        Args:
            limit: 单轮处理的候选数量上限（1 到 500）。

        Returns:
            含 notified/stopping/resolved/failed 计数的字典。

        Raises:
            ValueError: limit 非法或任务/工作区结构无效。
        """
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("storage governance limit invalid")
        now = self._clock()
        notified = stopping = resolved = failed = 0
        for candidate in self._repository.candidates(now=now, limit=limit):
            task = candidate["task"]
            workspace = candidate["workspace"]
            if not isinstance(task, Mapping):
                raise ValueError("storage governance task invalid")
            try:
                if not isinstance(workspace, Mapping) or (
                    workspace.get("deleted_at") is not None
                    or workspace.get("storage_status") != "over_limit"
                ):
                    self._repository.mark_resolved(
                        task_id=str(task["id"]),
                        expected_version=int(task["version"]),
                        now=now,
                    )
                    resolved += 1
                    continue
                current = dict(task)
                if current.get("notification_sent_at") is None:
                    self._notify(current, workspace)
                    current = self._repository.mark_notified(
                        task_id=str(current["id"]),
                        expected_version=int(current["version"]),
                        now=now,
                    )
                    notified += 1
                over_since = workspace.get("storage_over_limit_since")
                if (
                    isinstance(over_since, datetime)
                    and ensure_aware_datetime(over_since).astimezone(timezone.utc)
                    <= now - timedelta(minutes=5)
                    and workspace.get("state") in {"running", "idle"}
                    and not workspace.get("storage_recovery_mode")
                ):
                    self._lifecycle.request_system_stop(
                        workspace_id=str(workspace["id"]),
                        project_id=str(workspace["project_id"]),
                        expected_version=int(workspace["version"]),
                        operation_id=str(uuid.uuid4()),
                        idempotency_key=f"storage-stop:{current['id']}",
                        reason="storage_over_limit",
                    )
                    self._repository.mark_stopping(
                        task_id=str(current["id"]),
                        expected_version=int(current["version"]),
                        now=now,
                    )
                    stopping += 1
            except (LookupError, TypeError, ValueError, WorkspaceConflict) as error:
                try:
                    self._repository.mark_failed(
                        task_id=str(task["id"]),
                        expected_version=int(task["version"]),
                        attempts=int(task.get("attempts") or 0),
                        now=now,
                        error=str(error),
                    )
                except (LookupError, TypeError, ValueError):
                    pass
                failed += 1
        for workspace in self._repository.ready_recovery(now=now, limit=limit):
            try:
                self._request_recovery_stop(workspace)
                stopping += 1
            except (LookupError, TypeError, ValueError, WorkspaceConflict):
                failed += 1
        return {
            "notified": notified,
            "stopping": stopping,
            "resolved": resolved,
            "failed": failed,
        }

    def run_recovery_probe(self, *, probe: dict[str, object], resolve_runtime_lease) -> dict[str, int]:
        """绝不扫描其他工作区，也不对已被替换的租约或更新的代次采取行动。"""
        from src.plugin_sdk.errors import PluginError
        now = self._clock()
        workspace = self._repository.ready_recovery_for(probe=probe, now=now)
        if workspace is None:
            return {"stopping": 0}
        try:
            lease = resolve_runtime_lease(str(probe["workspace_id"]))
            if (not isinstance(lease, Mapping) or lease.get("active") is not True
                    or lease.get("workspace_id") != probe["workspace_id"]
                    or lease.get("lease_id") != probe["lease_id"]
                    or lease.get("placement_version") != probe["placement_version"]
                    or type(lease.get("fencing_epoch")) is not int or lease["fencing_epoch"] < 1
                    or (expires := parse_datetime_value(lease.get("expires_at"))) is None or expires <= now):
                return {"stopping": 0}
            # Recheck after the remote lookup; lifecycle stop also takes the existing stop fence and workspace CAS.
            current = self._repository.ready_recovery_for(probe=probe, now=self._clock())
            if current is None:
                return {"stopping": 0}
            self._request_recovery_stop(current)
        except (LookupError, TypeError, ValueError, PluginError, WorkspaceConflict):
            return {"stopping": 0}
        return {"stopping": 1}

    def _request_recovery_stop(self, workspace):
        """为恢复就绪的工作区请求系统停止（幂等键含版本号）。"""
        version = int(workspace["version"])
        self._lifecycle.request_system_stop(
            workspace_id=str(workspace["id"]), project_id=str(workspace["project_id"]),
            expected_version=version, operation_id=str(uuid.uuid4()),
            idempotency_key=f"storage-recovery-ready:{workspace['id']}:{version}",
            reason="storage_recovery_ready",
        )

    def _notify(
        self, task: Mapping[str, object], workspace: Mapping[str, object]
    ) -> None:
        """向任务属主发送超额通知并写入审计记录。"""
        task_id = str(task["id"])
        owner_user_id = int(task["owner_user_id"])
        dimensions = task.get("reason_dimensions_json")
        if not isinstance(dimensions, list) or not dimensions:
            raise ValueError("storage governance dimensions invalid")
        self._send_notification(
            [owner_user_id],
            "工作区存储已超过逻辑限额",
            "工作区不会立即产生 ENOSPC，但新的启动、快照和上传已被暂停。请清理数据或联系管理员扩容。",
            "warning",
            idempotency_key=f"workspace-storage-limit:{task_id}",
        )
        self._write_audit(
            owner_user_id,
            json.dumps(
                {
                    "dimensions": dimensions,
                    "generation": int(task["observed_generation"]),
                    "outcome": "over_limit",
                    "task_id": task_id,
                    "workspace_id": str(workspace["id"]),
                },
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ),
        )

    def _clock(self) -> datetime:
        """读取时钟并规范化为 UTC 带时区 datetime。"""
        value = self._now()
        if not isinstance(value, datetime):
            raise ValueError("storage governance clock invalid")
        return ensure_aware_datetime(value).astimezone(timezone.utc)


__all__ = ["WorkspaceStorageGovernanceService"]
