"""工作区生命周期服务：编排工作区的创建、启动、停止与删除操作，并联动中央存储台账。"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Callable, Mapping

from src.plugin_sdk.time import ensure_aware_datetime
from src.plugin_sdk.errors import PluginError, PluginUnavailableError, PluginConflictError

from ..repositories import WorkspaceLifecycleRepository
from .storage_accounting import WorkspaceStorageAccountingService
from ..exceptions import WorkspaceStorageQuotaExceeded, WorkspaceStorageQuotaUnconfigured, WorkspaceStopIntentStale, RUNTIME_START_FAILURE_CODES, runtime_start_failure


class WorkspaceConflict(ValueError):
    """工作区操作冲突或参数非法异常。"""
    pass


_COMPLETION_RESULT_FIELDS = {
    "create": {"provisioned"},
    "start": {"runtime_ready"},
    "stop": {"runtime_absent", "forced_with_unsaved_risk"},
    "delete": {"volume_deleted"},
}
_COMPLETION_SUCCESS_FIELDS = {
    "create": "provisioned",
    "start": "runtime_ready",
    "stop": "runtime_absent",
    "delete": "volume_deleted",
}
_COMPLETION_TARGET_STATES = {
    "create": "stopped",
    "start": "running",
    "stop": "stopped",
    "delete": "deleted",
}
_CREATE_FIELDS = {
    "volume_id",
    "project_id",
    "owner_user_id",
    "name",
    "runtime_pool_id",
    "runtime_template_version_id",
    "runtime_config_schema_version",
    "runtime_volume_schema_version",
    "resource_class",
    "code_repository_id",
    "repository_name",
    "repository_source",
    "repository_default_branch",
    "operation_id",
    "idempotency_key",
    "reservation_expires_at",
    "cpu_millicores",
    "memory_bytes",
    "disk_bytes",
    "disk_inodes",
    "idle_timeout_seconds",
}


def _positive_limit(value: object, field: str) -> int:
    """校验限额为 1 到 1000 之间的整数，否则抛出冲突异常。"""
    if type(value) is not int or not 1 <= value <= 1000:
        raise WorkspaceConflict(f"{field} must be between 1 and 1000")
    return value


def _uuid(value: object, field: str) -> str:
    """校验值为规范化的 UUID 字符串，否则抛出冲突异常。"""
    if type(value) is not str:
        raise WorkspaceConflict(f"{field} must be a UUID")
    try:
        normalized = str(uuid.UUID(value))
    except ValueError as error:
        raise WorkspaceConflict(f"{field} must be a UUID") from error
    if normalized != value:
        raise WorkspaceConflict(f"{field} must be canonical")
    return value


def _utc_aware(value: datetime) -> datetime:
    """将时间转换为带时区的 UTC 时间。"""
    return ensure_aware_datetime(value).astimezone(timezone.utc)


def _request_fields(
    *,
    actor_user_id: int,
    expected_version: int,
    operation_id: str,
    idempotency_key: str,
) -> None:
    """校验生命周期操作请求的公共字段（操作者、版本、操作 id、幂等键）。"""
    if type(actor_user_id) is not int or actor_user_id < 1:
        raise WorkspaceConflict("actor_user_id is invalid")
    if type(expected_version) is not int or expected_version < 1:
        raise WorkspaceConflict("expected_version is invalid")
    _uuid(operation_id, "operation_id")
    if type(idempotency_key) is not str or not 8 <= len(idempotency_key) <= 128:
        raise WorkspaceConflict("idempotency_key is invalid")


class WorkspaceLifecycleService:
    """工作区生命周期服务：编排创建、启动、停止、删除及其存储核算与操作派发。"""

    def __init__(
        self,
        repository: WorkspaceLifecycleRepository,
        dispatch_operation: Callable[[dict[str, object]], None] | None = None,
        *,
        max_workspaces_per_user: int = 10,
        max_running_workspaces_per_user: int = 1,
        clock: Callable[[], datetime] | None = None,
        storage_accounting: WorkspaceStorageAccountingService | None = None,
    ) -> None:
        """初始化生命周期服务：校验仓储、限额、时钟与存储核算依赖。"""
        if type(repository) is not WorkspaceLifecycleRepository:
            raise TypeError("repository 必须是精确 WorkspaceLifecycleRepository")
        self._repository = repository
        self._dispatch_operation = dispatch_operation
        self._max_workspaces_per_user = _positive_limit(
            max_workspaces_per_user, "max_workspaces_per_user"
        )
        self._max_running_workspaces_per_user = _positive_limit(
            max_running_workspaces_per_user, "max_running_workspaces_per_user"
        )
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        if (
            storage_accounting is not None
            and type(storage_accounting) is not WorkspaceStorageAccountingService
        ):
            raise TypeError(
                "storage_accounting 必须是精确 WorkspaceStorageAccountingService"
            )
        self._storage_accounting = storage_accounting

    @property
    def running_workspace_limit(self) -> int:
        """返回单用户可同时运行的工作区上限。"""
        return self._max_running_workspaces_per_user

    def _now(self) -> datetime:
        """返回当前 UTC 时间（经时钟回调并校验）。"""
        value = self._clock()
        if not isinstance(value, datetime):
            raise WorkspaceConflict("clock is invalid")
        return _utc_aware(value)

    @staticmethod
    def _translate(call: Callable[[], dict[str, object]]) -> dict[str, object]:
        """执行仓储调用，将插件错误与类型错误翻译为工作区冲突异常。"""
        try:
            return call()
        except WorkspaceConflict:
            raise
        except PluginUnavailableError:
            raise
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceConflict(str(error)) from error

    def _dispatch(self, result: dict[str, object]) -> None:
        """若结果要求派发，则向操作派发回调提交操作负载。"""
        dispatch_required = result.pop("_dispatch_required", False)
        if dispatch_required is not True or self._dispatch_operation is None:
            return
        operation = result.get("operation")
        workspace = result.get("workspace")
        if type(operation) is not dict or type(workspace) is not dict:
            raise WorkspaceConflict("lifecycle result is invalid")
        payload = {
            "operation_id": str(operation.get("id")),
            "workspace_id": str(workspace.get("id")),
            "kind": str(operation.get("kind")),
            "workspace_version": (operation['expected_workspace_version'] + 1
                if operation.get('kind') == 'stop' and type(operation.get('expected_workspace_version')) is int
                else workspace.get('version')),
        }
        self._dispatch_operation(payload)

    def create(self, value: object) -> dict[str, object]:
        """创建工作区：校验字段、预留并绑定中央存储台账，失败时标记操作失败。"""
        accepted_fields = _CREATE_FIELDS - {"idle_timeout_seconds", "repository_source", "repository_default_branch"}
        if (
            not isinstance(value, Mapping)
            or not accepted_fields <= set(value) <= _CREATE_FIELDS
        ):
            raise WorkspaceConflict("create fields are invalid")
        payload = dict(value)
        source = payload.setdefault('repository_source', 'new')
        branch = payload.setdefault('repository_default_branch', 'main')
        if type(source) is not str or source not in {'new', 'project'} or type(branch) is not str or not 1 <= len(branch) <= 255 or branch != branch.strip() or any(ord(char) < 32 or ord(char) == 127 for char in branch):
            raise WorkspaceConflict('repository source or branch is invalid')
        idle_timeout = payload.setdefault("idle_timeout_seconds", 30 * 60)
        if (
            isinstance(idle_timeout, bool)
            or not isinstance(idle_timeout, int)
            or not 60 <= idle_timeout <= 24 * 60 * 60
        ):
            raise WorkspaceConflict("idle_timeout_seconds is invalid")
        for field in (
            "volume_id", "project_id", "runtime_pool_id",
            "runtime_template_version_id", "code_repository_id", "operation_id",
        ):
            payload[field] = _uuid(payload[field], field)
        for field in ("runtime_config_schema_version", "runtime_volume_schema_version"):
            if type(payload[field]) is not int or payload[field] < 1:
                raise WorkspaceConflict("runtime schema versions are invalid")
        owner_user_id = payload["owner_user_id"]
        if type(owner_user_id) is not int or owner_user_id < 1:
            raise WorkspaceConflict("owner_user_id is invalid")
        for field, maximum in (("name", 120), ("repository_name", 100)):
            item = payload[field]
            if type(item) is not str or not 1 <= len(item) <= maximum or item != item.strip():
                raise WorkspaceConflict(f"{field} is invalid")
        idempotency_key = payload["idempotency_key"]
        if type(idempotency_key) is not str or not 8 <= len(idempotency_key) <= 128:
            raise WorkspaceConflict("idempotency_key is invalid")
        expires_at = payload["reservation_expires_at"]
        if not isinstance(expires_at, datetime):
            raise WorkspaceConflict("reservation expiry is invalid")
        expires_at = _utc_aware(expires_at)
        if expires_at <= self._now():
            raise WorkspaceConflict("reservation expiry is invalid")
        payload["reservation_expires_at"] = expires_at
        for field in ("cpu_millicores", "memory_bytes", "disk_bytes", "disk_inodes"):
            if type(payload[field]) is not int or payload[field] < 1:
                raise WorkspaceConflict("reservation resources are invalid")
        accounting = self._storage_accounting
        result = self._translate(lambda: self._repository.create(
            payload,
            max_workspaces_per_user=self._max_workspaces_per_user,
            accounting_required=accounting is not None,
        ))
        local_reservation_id = result.pop("_storage_reservation_id", None)
        local_allocation_id = result.pop("_storage_allocation_id", None)
        if accounting is None:
            self._dispatch(result)
            return result

        workspace = result.get("workspace")
        operation = result.get("operation")
        if type(workspace) is not dict or type(operation) is not dict:
            raise WorkspaceConflict("lifecycle result is invalid")
        if operation.get("state") == "failed":
            if operation.get("error_code") == "storage_quota_unconfigured":
                raise WorkspaceStorageQuotaUnconfigured(requested_bytes=int(payload["disk_bytes"]))
            if operation.get("error_code") == "storage_quota_exceeded":
                raise WorkspaceStorageQuotaExceeded(requested_bytes=int(payload["disk_bytes"]))
            raise WorkspaceConflict("workspace storage accounting previously failed")
        workspace_id = _uuid(workspace.get("id"), "workspace_id")
        actor = {
            "user_id": owner_user_id,
            "username": f"user-{owner_user_id}",
            "is_superuser": False,
        }
        # 存储台账幂等键按工作区作用域：工作区 uuid 每代唯一，同一工作区的
        # 重试仍以同一键命中台账重放（幂等语义不变）。不复用外层 create 幂等键：
        # 私有编辑器的代际键在 delete→recreate 周期中会复用，传入中央存储台账
        # 将命中上一代同键已释放记录（同键不同工作区）而冲突，使重建失败。
        ledger_idempotency_key = f"workspace-create:{workspace_id}"
        reservation = None
        try:
            reservation = accounting.reserve(
                actor=actor,
                project_id=str(payload["project_id"]),
                user_id=owner_user_id,
                workspace_id=workspace_id,
                logical_bytes=int(payload["disk_bytes"]),
                inodes=int(payload["disk_inodes"]),
                idempotency_key=ledger_idempotency_key,
                new_allocation=True,
            )
            if (
                local_reservation_id is not None
                and local_reservation_id != reservation.reservation_id
            ):
                raise WorkspaceConflict("workspace storage reservation differs")
            if local_reservation_id is None:
                result = self._translate(
                    lambda: self._repository.bind_create_reservation(
                        workspace_id=workspace_id,
                        idempotency_key=str(idempotency_key),
                        storage_reservation_id=reservation.reservation_id,
                    )
                )
            allocation_id = accounting.commit(
                actor=actor,
                project_id=str(payload["project_id"]),
                user_id=owner_user_id,
                workspace_id=workspace_id,
                reservation_id=reservation.reservation_id,
                logical_bytes=int(payload["disk_bytes"]),
                inodes=int(payload["disk_inodes"]),
                idempotency_key=ledger_idempotency_key,
            )
            if local_allocation_id is not None and local_allocation_id != allocation_id:
                raise WorkspaceConflict("workspace storage allocation differs")
            if local_allocation_id is None:
                result = self._translate(
                    lambda: self._repository.finalize_create_accounting(
                        workspace_id=workspace_id,
                        idempotency_key=str(idempotency_key),
                        storage_reservation_id=reservation.reservation_id,
                        storage_allocation_id=allocation_id,
                    )
                )
        except Exception as error:
            quota_exceeded = isinstance(error, WorkspaceStorageQuotaExceeded)
            error_code = ("storage_quota_unconfigured" if isinstance(error, WorkspaceStorageQuotaUnconfigured)
                          else "storage_quota_exceeded" if quota_exceeded else "storage_accounting_failed")
            message = error.message if quota_exceeded else "workspace storage accounting failed"
            try:
                self.fail_operation(
                    operation_id=str(operation["id"]),
                    workspace_id=workspace_id,
                    error_code=error_code,
                    error_message=message[:500],
                    storage_reservation_id=(
                        reservation.reservation_id
                        if reservation is not None
                        else None
                    ),
                )
            except Exception as failure_error:
                raise WorkspaceConflict(
                    "workspace storage accounting failure could not be persisted"
                ) from failure_error
            raise
        self._dispatch(result)
        return result

    def _request_operation(
        self,
        *,
        kind: str,
        target_state: str,
        desired_state: str,
        workspace_id: str,
        project_id: str,
        actor_user_id: int,
        expected_version: int,
        operation_id: str,
        idempotency_key: str,
        allow_project_admin: bool = False,
        system_reason: str = "",
        code_access_version: int | None = None,
        environment_revision: str | None = None,
        desired_disk_bytes: int | None = None,
        storage_recovery: bool = False,
        storage_quota_metric: str = "logical_bytes",
        storage_backend_verified_at: int | None = None,
        stop_intent: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        """构造并请求一次生命周期操作（启动/停止/删除），含环境校验与停止意图重试。"""
        workspace_id = _uuid(workspace_id, "workspace_id")
        project_id = _uuid(project_id, "project_id")
        if (type(storage_recovery) is not bool or (environment_revision is None) != (desired_disk_bytes is None)
                or (environment_revision is not None and (kind != "start" or type(desired_disk_bytes) is not int or desired_disk_bytes < 1))
                or (storage_recovery and environment_revision is None)
                or storage_quota_metric not in ("logical_bytes", "referenced_bytes")
                or (storage_quota_metric == "referenced_bytes" and (environment_revision is None
                    or type(storage_backend_verified_at) is not int or storage_backend_verified_at < 1))
                or (storage_quota_metric == "logical_bytes" and storage_backend_verified_at is not None)):
            raise WorkspaceConflict("workspace environment start request invalid")
        if system_reason:
            allowed_stop = kind == "stop" and system_reason in {
                "idle_timeout", "max_runtime", "storage_over_limit", "membership_changed", "storage_recovery_ready"
            }
            allowed_expiry = kind == "delete" and system_reason == "workspace_expired"
            if actor_user_id != 0 or not (allowed_stop or allowed_expiry):
                raise WorkspaceConflict("system operation is invalid")
            validation_actor = 1
        else:
            validation_actor = actor_user_id
        _request_fields(
            actor_user_id=validation_actor,
            expected_version=expected_version,
            operation_id=operation_id,
            idempotency_key=idempotency_key,
        )
        if stop_intent is not None and (kind != 'stop' or system_reason):
            raise WorkspaceStopIntentStale()
        def request_once():
            """调用仓储提交单次操作请求。"""
            return self._repository.request_operation(
            kind=kind,
            target_state=target_state,
            desired_state=desired_state,
            workspace_id=workspace_id,
            project_id=project_id,
            actor_user_id=actor_user_id,
            expected_version=expected_version,
            operation_id=operation_id,
            idempotency_key=idempotency_key,
            allow_project_admin=bool(allow_project_admin),
            system_reason=system_reason,
            code_access_version=code_access_version,
            now=self._now(),
            max_running_workspaces_per_user=self._max_running_workspaces_per_user,
            accounting_required=self._storage_accounting is not None,
            environment_revision=environment_revision, desired_disk_bytes=desired_disk_bytes,
            storage_recovery=storage_recovery,
            storage_quota_metric=storage_quota_metric,
            storage_backend_verified_at=storage_backend_verified_at,
            **({'stop_intent': stop_intent} if stop_intent is not None else {}),
            )
        def request_with_fence():
            """对停止意图请求做最多三次冲突重试，超限则报停止意图失效。"""
            for attempt in range(3):
                try:
                    return request_once()
                except PluginConflictError:
                    if stop_intent is None:
                        raise
                    if attempt == 2:
                        raise WorkspaceStopIntentStale() from None
            raise AssertionError('stop confirmation retry exhausted')
        result = self._translate(request_with_fence)
        self._dispatch(result)
        return result

    def request_start(self, **kwargs) -> dict[str, object]:
        """请求启动工作区（目标状态 queued，期望状态 running）。"""
        return self._request_operation(
            kind="start", target_state="queued", desired_state="running", **kwargs
        )

    def request_stop(self, **kwargs) -> dict[str, object]:
        """请求停止工作区（目标状态 stopping，期望状态 stopped）。"""
        return self._request_operation(
            kind="stop", target_state="stopping", desired_state="stopped", **kwargs
        )

    def request_delete(self, **kwargs) -> dict[str, object]:
        """请求删除工作区（目标状态 deleting，期望状态 deleted）。"""
        return self._request_operation(
            kind="delete", target_state="deleting", desired_state="deleted", **kwargs
        )

    def request_system_stop(
        self,
        *,
        workspace_id: str,
        project_id: str,
        expected_version: int,
        operation_id: str,
        idempotency_key: str,
        reason: str,
        code_access_version: int | None = None,
    ) -> dict[str, object]:
        """以系统身份（actor=0）按指定原因请求停止工作区。"""
        return self._request_operation(
            kind="stop",
            target_state="stopping",
            desired_state="stopped",
            workspace_id=workspace_id,
            project_id=project_id,
            actor_user_id=0,
            expected_version=expected_version,
            operation_id=operation_id,
            idempotency_key=idempotency_key,
            allow_project_admin=False,
            system_reason=reason,
            code_access_version=code_access_version,
        )

    def begin_operation(
        self, *, operation_id: str, workspace_id: str, expected_version: int
    ) -> dict[str, object]:
        """将操作标记为开始执行（校验版本并写入当前时间）。"""
        operation_id = _uuid(operation_id, "operation_id")
        workspace_id = _uuid(workspace_id, "workspace_id")
        if type(expected_version) is not int or expected_version < 1:
            raise WorkspaceConflict("expected_version is invalid")
        return self._translate(lambda: self._repository.begin_operation(
            operation_id=operation_id,
            workspace_id=workspace_id,
            expected_version=expected_version,
            now=self._now(),
        ))

    def _complete_operation(
        self,
        *,
        kind: str,
        operation_id: str,
        workspace_id: str,
        expected_version: int,
        result: object,
    ) -> dict[str, object]:
        """校验操作结果字段并以目标状态完成操作。"""
        operation_id = _uuid(operation_id, "operation_id")
        workspace_id = _uuid(workspace_id, "workspace_id")
        if type(expected_version) is not int or expected_version < 1:
            raise WorkspaceConflict("expected_version is invalid")
        fields = _COMPLETION_RESULT_FIELDS[kind]
        success_field = _COMPLETION_SUCCESS_FIELDS[kind]
        if (
            not isinstance(result, Mapping)
            or set(result) != fields
            or any(type(result[field]) is not bool for field in fields)
            or result[success_field] is not True
        ):
            raise WorkspaceConflict("result is invalid")
        return self._translate(lambda: self._repository.complete_operation(
            kind=kind,
            target_state=_COMPLETION_TARGET_STATES[kind],
            operation_id=operation_id,
            workspace_id=workspace_id,
            expected_version=expected_version,
            result=dict(result),
            now=self._now(),
        ))

    def complete_create(self, **kwargs) -> dict[str, object]:
        """以 create 类型完成操作。"""
        return self._complete_operation(kind="create", **kwargs)

    def complete_start(self, **kwargs) -> dict[str, object]:
        """以 start 类型完成操作。"""
        return self._complete_operation(kind="start", **kwargs)

    def complete_stop(self, **kwargs) -> dict[str, object]:
        """以 stop 类型完成操作。"""
        return self._complete_operation(kind="stop", **kwargs)

    def complete_delete(self, **kwargs) -> dict[str, object]:
        """以 delete 类型完成操作。"""
        return self._complete_operation(kind="delete", **kwargs)

    def reject_save_blocked_stop(
        self, *, operation_id: str, workspace_id: str, checkpoint: Mapping[str, object]
    ) -> dict[str, object]:
        """拒绝被存档阻塞的停止操作并记录检查点。"""
        operation_id = _uuid(operation_id, "operation_id")
        workspace_id = _uuid(workspace_id, "workspace_id")
        return self._translate(lambda: self._repository.reject_save_blocked_stop(
            operation_id=operation_id, workspace_id=workspace_id,
            checkpoint=checkpoint, now=self._now(),
        ))

    def fail_operation(
        self,
        *,
        operation_id: str,
        workspace_id: str,
        error_code: str,
        error_message: str,
        storage_reservation_id: object = None,
        error_details: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        """将操作标记为失败，校验错误码与信息并可选记录运行失败详情。"""
        operation_id = _uuid(operation_id, "operation_id")
        workspace_id = _uuid(workspace_id, "workspace_id")
        if type(error_code) is not str or not 1 <= len(error_code) <= 64:
            raise WorkspaceConflict("error_code is invalid")
        if type(error_message) is not str or not 1 <= len(error_message) <= 500:
            raise WorkspaceConflict("error_message is invalid")
        if error_details is not None:
            try:
                error_details = runtime_start_failure({'code': error_code, 'details': dict(error_details)})['details']
            except (TypeError, ValueError) as error:
                raise WorkspaceConflict('runtime start failure details are invalid') from error
        elif error_code in RUNTIME_START_FAILURE_CODES:
            error_details = {}
        if storage_reservation_id is not None:
            storage_reservation_id = _uuid(
                storage_reservation_id, "storage_reservation_id"
            )
        return self._translate(lambda: self._repository.fail_operation(
            operation_id=operation_id,
            workspace_id=workspace_id,
            error_code=error_code,
            error_message=error_message,
            storage_reservation_id=storage_reservation_id,
            **({"error_details": error_details} if error_details is not None else {}),
            now=self._now(),
        ))


__all__ = ["WorkspaceConflict", "WorkspaceLifecycleService"]
