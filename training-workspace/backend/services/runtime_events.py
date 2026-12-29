"""工作区运行时事件服务：处理运行时 Agent 上报的活动、卷用量与动作事件。"""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from src.plugin_sdk.errors import PluginError, PluginPermissionError
from src.plugin_sdk.time import ensure_aware_datetime, parse_datetime_value

from .training_submission import SNAPSHOT_RESPONSE_FIELDS
from ..exceptions import (
    WorkspaceConflictError,
    WorkspaceProtocolError,
    WorkspaceValidationError,
)
from ..repositories import WorkspaceRuntimeEventRepository
from ..storage import usage_is_fresh
from .storage_accounting import WorkspaceStorageAccountingService
from .external_url import is_https_or_loopback_http
from .git_ssh_auth import SSH_ACTIONS
from .runtime_self_stop import NATIVE_STOP_ACTIONS


_EVENT_FIELDS = frozenset(
    {
        "workspace_id",
        "lease_id",
        "fencing_epoch",
        "placement_version",
        "event_type",
        "nonce",
        "deadline",
        "payload",
    }
)
_LEASE_FIELDS = frozenset(
    {
        "workspace_id",
        "lease_id",
        "fencing_epoch",
        "placement_version",
        "active",
        "expires_at",
    }
)
_USAGE_LEASE_FIELDS = frozenset(
    {
        "workspace_id",
        "lease_id",
        "fencing_epoch",
        "placement_version",
        "state",
        "issued_at",
        "expires_at",
        "terminal_at",
    }
)
_ACTIVITY_FIELDS = frozenset({"kind", "occurred_at"})
_ACTIVITY_STATUS_FIELDS = frozenset(
    {
        "dirty_state",
        "unsaved_file_count",
        "git_change_count",
        "active_terminal_count",
        "active_task_count",
        "debug_active",
    }
)
_ACTIVITY_KINDS = frozenset(
    {"editor", "document", "focus", "terminal", "task", "debug"}
)
_VOLUME_USAGE_FIELDS = frozenset(
    {
        "logical_bytes_used",
        "physical_bytes_used",
        "inodes_used",
        "generation",
        "measured_at",
    }
)
_ACTION_FIELDS = frozenset({"name", "input"})
_SUBMIT_FIELDS = frozenset({"options", "dirty", "snapshot_id"})
_PREPARE_UPLOAD_FIELDS = frozenset(
    {"source_filename", "size_bytes", "content_hash"}
)
_COMPLETE_UPLOAD_FIELDS = frozenset({"upload_id"})
_UPLOAD_RESPONSE_FIELDS = frozenset(
    {
        "id",
        "upload_id",
        "project_id",
        "object_key",
        "content_hash",
        "size_bytes",
        "source_filename",
        "archive_format",
        "status",
    }
)
_OPTION_FIELDS = frozenset(
    {"submission_id", "experiment_id", "name", "priority", "config"}
)
_CONFIG_FIELDS = frozenset(
    {
        "env_preset_version_id",
        "dataset_version_ids",
        "entrypoint",
        "args",
        "env_vars",
        "secret_refs",
        "working_dir",
        "gpu_request",
        "node_constraint",
        "timeout_seconds",
        "max_runtime_seconds",
        "repro_bundle",
        "retry_policy",
        "dataset_consumption_profile_id",
    }
)
_DIRTY_FIELDS = frozenset(
    {
        "dirty_documents",
        "dirty_documents_truncated",
        "repositories",
        "repositories_truncated",
        "active_terminals",
        "active_tasks",
        "debug_active",
    }
)
_REPOSITORY_FIELDS = frozenset(
    {
        "root",
        "branch",
        "commit",
        "has_upstream",
        "ahead",
        "behind",
        "working_tree_changes",
        "index_changes",
        "merge_changes",
        "untracked_changes",
    }
)
_MAX_EVENT_AGE = timedelta(minutes=5)
_MAX_FUTURE_SKEW = timedelta(seconds=30)
_MAX_ACTIVITY_COUNT = 1_000_000


def _uuid(value: object, field: str) -> str:
    """校验并返回规范 UUID 字符串，非法或非规范时抛异常。"""
    if not isinstance(value, str):
        raise WorkspaceValidationError(f"{field} must be a UUID")
    try:
        normalized = str(uuid.UUID(value))
    except (AttributeError, TypeError, ValueError) as exc:
        raise WorkspaceValidationError(f"{field} must be a UUID") from exc
    if normalized != value:
        raise WorkspaceValidationError(f"{field} must be canonical")
    return normalized


def _positive_integer(value: object, field: str) -> int:
    """校验并返回正整数（排除 bool）。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise WorkspaceValidationError(f"{field} must be positive")
    return value


def _nonnegative_integer(value: object, field: str) -> int:
    """校验并返回非负整数（排除 bool）。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise WorkspaceValidationError(f"{field} must be nonnegative")
    return value


def _instant(value: object, field: str) -> datetime:
    """解析 RFC3339 UTC 时间戳（须以 Z 结尾）。"""
    if not isinstance(value, str) or not value.endswith("Z"):
        raise WorkspaceValidationError(f"{field} must be an RFC3339 UTC timestamp")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise WorkspaceValidationError(
            f"{field} must be an RFC3339 UTC timestamp"
        ) from exc
    return parsed.astimezone(timezone.utc)


def _lease_instant(value: object) -> datetime:
    """解析租约时间字段为 UTC datetime，无效时抛协议异常。"""
    if not isinstance(value, str) or not value:
        raise WorkspaceProtocolError("Runtime lease expiry is invalid")
    parsed = parse_datetime_value(value)
    if parsed is None:
        raise WorkspaceProtocolError("Runtime lease expiry is invalid")
    return parsed.astimezone(timezone.utc)


def _comparison_clock(value: datetime) -> datetime:
    """将时钟值规范化为 UTC 带时区 datetime 用于比较。"""
    if not isinstance(value, datetime):
        raise WorkspaceProtocolError("runtime event clock returned an invalid value")
    return ensure_aware_datetime(value).astimezone(timezone.utc)


def _activity_status(value: object) -> dict[str, object]:
    """校验并规范化活动状态字段（脏状态与各项计数一致）。"""
    if not isinstance(value, Mapping) or set(value) != _ACTIVITY_STATUS_FIELDS:
        raise WorkspaceValidationError("runtime activity status fields are invalid")
    status = dict(value)
    if status["dirty_state"] not in {"unknown", "clean", "dirty"}:
        raise WorkspaceValidationError("runtime dirty state is invalid")
    for field in (
        "unsaved_file_count",
        "git_change_count",
        "active_terminal_count",
        "active_task_count",
    ):
        count = status[field]
        if (
            isinstance(count, bool)
            or not isinstance(count, int)
            or not 0 <= count <= _MAX_ACTIVITY_COUNT
        ):
            raise WorkspaceValidationError("runtime activity count is invalid")
    if not isinstance(status["debug_active"], bool):
        raise WorkspaceValidationError("runtime debug state is invalid")
    dirty_count = int(status["unsaved_file_count"]) + int(status["git_change_count"])
    if status["dirty_state"] == "clean" and dirty_count != 0:
        raise WorkspaceValidationError("clean runtime status has dirty items")
    if status["dirty_state"] == "dirty" and dirty_count == 0:
        raise WorkspaceValidationError("dirty runtime status has no dirty items")
    return status


class WorkspaceRuntimeEventService:
    """工作区运行时事件服务：处理运行时 Agent 上报的活动、卷用量与动作事件。"""

    def __init__(
        self,
        repository: WorkspaceRuntimeEventRepository,
        *,
        resolve_runtime_lease: Callable[[str], object],
        resolve_runtime_usage_lease: Callable[[str, str], object],
        dispatch_training_submission: Callable[[dict[str, object]], None]
        | None = None,
        prepare_code_upload: Callable[[dict[str, object], dict[str, object]], object]
        | None = None,
        complete_code_upload: Callable[[dict[str, object], dict[str, object]], object]
        | None = None,
        training_read: Callable[[dict[str, object], dict[str, object]], object] | None = None,
        inference_broker_action: Callable[[Mapping[str, object], Mapping[str, object]], object]
        | None = None,
        extension_receipt: Callable[[Mapping[str, object], Mapping[str, object]], object]
        | None = None,
        git_ssh_action: Callable[[Mapping[str, object], Mapping[str, object], Mapping[str, object]], object]
        | None = None,
        native_stop_action: Callable[[Mapping[str, object], str, Mapping[str, object]], object] | None = None,
        dispatch_recovery_measurement: Callable[[Mapping[str, object], Mapping[str, object]], None] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        storage_accounting: WorkspaceStorageAccountingService | None = None,
    ) -> None:
        """初始化服务：校验并注入仓储、租约解析器与各回调。"""
        if not callable(resolve_runtime_lease) or not callable(
            resolve_runtime_usage_lease
        ):
            raise TypeError("runtime lease resolvers must be callable")
        if type(repository) is not WorkspaceRuntimeEventRepository:
            raise TypeError("repository must be WorkspaceRuntimeEventRepository")
        if not callable(clock):
            raise TypeError("clock must be callable")
        for callback in (training_read, prepare_code_upload, complete_code_upload, inference_broker_action, extension_receipt, git_ssh_action, native_stop_action, dispatch_recovery_measurement):
            if callback is not None and not callable(callback):
                raise TypeError("code upload callback must be callable")
        self._repository = repository
        self._resolve_runtime_lease = resolve_runtime_lease
        self._resolve_runtime_usage_lease = resolve_runtime_usage_lease
        self._dispatch_training_submission = dispatch_training_submission
        self._prepare_code_upload = prepare_code_upload
        self._complete_code_upload = complete_code_upload
        self._training_read = training_read
        self._inference_broker_action = inference_broker_action
        self._extension_receipt = extension_receipt
        self._git_ssh_action = git_ssh_action
        self._native_stop_action = native_stop_action
        self._dispatch_recovery_measurement = dispatch_recovery_measurement
        self._clock = clock
        if (
            storage_accounting is not None
            and type(storage_accounting) is not WorkspaceStorageAccountingService
        ):
            raise TypeError(
                "storage_accounting must be WorkspaceStorageAccountingService"
            )
        self._storage_accounting = storage_accounting

    def handle(self, value: object) -> dict[str, object]:
        """处理单个运行时事件：校验截止时间与租约后按事件类型分派。"""
        event = self._event(value)
        current_raw = self._clock()
        current = _comparison_clock(current_raw)
        current_epoch_ms = int(current_raw.timestamp() * 1000)
        if event["deadline"] < current_epoch_ms:
            raise WorkspaceConflictError("runtime event deadline has elapsed")
        lease = (
            self._usage_lease(event["workspace_id"], event["lease_id"])
            if event["event_type"] == "volume_usage"
            else self._lease(event["workspace_id"])
        )
        if (
            lease["lease_id"] != event["lease_id"]
            or lease["fencing_epoch"] != event["fencing_epoch"]
            or lease["placement_version"] != event["placement_version"]
        ):
            raise WorkspaceConflictError("workspace Runtime lease differs")
        if event["event_type"] != "volume_usage" and _lease_instant(
            lease["expires_at"]
        ) <= current:
            raise WorkspaceConflictError("workspace Runtime lease has expired")
        if event["event_type"] == "activity":
            return self._activity(event, current)
        if event["event_type"] == "volume_usage":
            return self._volume_usage(event, current, lease)
        return self._action(event)

    def _event(self, value: object) -> dict[str, object]:
        """校验并规范化运行时事件字段。"""
        if not isinstance(value, Mapping) or set(value) != _EVENT_FIELDS:
            raise WorkspaceValidationError("runtime event fields are invalid")
        event = dict(value)
        event["workspace_id"] = _uuid(event["workspace_id"], "workspace_id")
        event["lease_id"] = _uuid(event["lease_id"], "lease_id")
        event["nonce"] = _uuid(event["nonce"], "nonce")
        event["fencing_epoch"] = _positive_integer(
            event["fencing_epoch"], "fencing_epoch"
        )
        event["placement_version"] = _positive_integer(
            event["placement_version"], "placement_version"
        )
        event["deadline"] = _positive_integer(event["deadline"], "deadline")
        if not isinstance(event["event_type"], str) or event["event_type"] not in {
            "activity",
            "action",
            "volume_usage",
        }:
            raise WorkspaceValidationError("runtime event type is invalid")
        if not isinstance(event["payload"], Mapping):
            raise WorkspaceValidationError("runtime event payload must be an object")
        event["payload"] = dict(event["payload"])
        if event["event_type"] == "action":
            action = event["payload"]
            if (
                set(action) != _ACTION_FIELDS
                or action["name"] not in {
                    "prepare_snapshot_upload",
                    "complete_snapshot_upload",
                    "submit_training",
                    "training_read", "training_status",
                    "inference_broker_admit",
                    "inference_broker_settle",
                    "extension_receipt",
                    *SSH_ACTIONS,
                    *NATIVE_STOP_ACTIONS,
                }
                or not isinstance(action["input"], Mapping)
            ):
                raise WorkspaceValidationError("runtime action is invalid")
        return event

    def _volume_usage(
        self,
        event: Mapping[str, object],
        current: datetime,
        lease: Mapping[str, object],
    ) -> dict[str, object]:
        """处理卷用量事件：校验字段与租约区间，记录用量并可能派发恢复测量。"""
        payload = event["payload"]
        if not isinstance(payload, Mapping) or set(payload) != _VOLUME_USAGE_FIELDS:
            raise WorkspaceValidationError("runtime volume usage fields are invalid")
        logical_bytes = _nonnegative_integer(
            payload["logical_bytes_used"], "logical_bytes_used"
        )
        physical_bytes = _nonnegative_integer(
            payload["physical_bytes_used"], "physical_bytes_used"
        )
        inodes_used = _positive_integer(payload["inodes_used"], "inodes_used")
        generation = _positive_integer(payload["generation"], "generation")
        measured_at = _positive_integer(payload["measured_at"], "measured_at")
        if not int((current - timedelta(hours=24)).timestamp()) <= measured_at <= int(
            (current + _MAX_FUTURE_SKEW).timestamp()
        ):
            raise WorkspaceConflictError("runtime volume usage is stale")
        measured = datetime.fromtimestamp(measured_at, timezone.utc)
        issued_at = lease["issued_at"]
        terminal_at = lease["terminal_at"]
        if (
            not isinstance(issued_at, datetime)
            or not isinstance(terminal_at, datetime)
            or measured < issued_at - _MAX_FUTURE_SKEW
            or measured > terminal_at + _MAX_FUTURE_SKEW
        ):
            raise WorkspaceConflictError("runtime volume usage lease interval differs")
        try:
            result = self._repository.record_volume_usage(
                event=event,
                logical_bytes=logical_bytes,
                physical_bytes=physical_bytes,
                inodes=inodes_used,
                generation=generation,
                measured_at=measured,
            )
        except (LookupError, PluginError, TypeError, ValueError) as error:
            raise WorkspaceConflictError(str(error)) from error
        if self._dispatch_recovery_measurement is not None and (result.get("recovery_probe") or result.get("recovery_tail")):
            try:
                self._dispatch_recovery_measurement(event, result)
            except Exception:
                # The accepted usage and outbox are already durable; periodic tasks remain authoritative.
                pass
        return {
            "accepted": True,
            "logical_bytes_used": logical_bytes,
            "physical_bytes_used": physical_bytes,
            "inodes_used": inodes_used,
            "generation": generation,
            "limit_bytes": result["bytes_limit"],
            "limit_inodes": result["inodes_limit"],
            "storage_status": result["status"],
            "over_limit": result["status"] == "over_limit",
            "replayed": result["replayed"],
        }

    def _usage_lease(self, workspace_id: str, lease_id: str) -> dict[str, object]:
        """解析并校验用量租约（身份、状态与时间区间）。"""
        try:
            value = self._resolve_runtime_usage_lease(workspace_id, lease_id)
        except (PluginError, TypeError, ValueError) as error:
            raise WorkspaceConflictError("workspace Runtime usage lease unavailable") from error
        if not isinstance(value, Mapping) or set(value) != _USAGE_LEASE_FIELDS:
            raise WorkspaceProtocolError("workspace Runtime usage lease fields are invalid")
        lease = dict(value)
        if lease["workspace_id"] != workspace_id or lease["lease_id"] != lease_id:
            raise WorkspaceConflictError("workspace Runtime usage lease differs")
        if lease["state"] not in {
            "acquiring",
            "active",
            "revoking",
            "released",
            "expired",
            "failed",
        }:
            raise WorkspaceConflictError("workspace Runtime usage lease unavailable")
        issued_at = _lease_instant(lease["issued_at"])
        terminal_at = _lease_instant(lease["terminal_at"])
        expires_at = _lease_instant(lease["expires_at"])
        if terminal_at < issued_at or expires_at < issued_at:
            raise WorkspaceProtocolError("workspace Runtime usage lease interval is invalid")
        lease["issued_at"] = issued_at
        lease["expires_at"] = expires_at
        lease["terminal_at"] = terminal_at
        return lease

    def _action(self, event: Mapping[str, object]) -> dict[str, object]:
        """分派动作事件：按动作名路由到对应处理器或训练提交。"""
        action = event["payload"]
        if not isinstance(action, Mapping):
            raise WorkspaceValidationError("runtime action is invalid")
        name = action["name"]
        action_input = dict(action["input"])
        if name in NATIVE_STOP_ACTIONS:
            if self._native_stop_action is None:
                raise WorkspaceProtocolError('native stop action unavailable')
            result = self._native_stop_action(event, name, action_input)
            if not isinstance(result, dict):
                raise WorkspaceProtocolError('native stop response invalid')
            return result
        if name in SSH_ACTIONS:
            if self._git_ssh_action is None:
                raise WorkspaceProtocolError("workspace Git SSH authorization is unavailable")
            context = self._runtime_context(event)
            result = self._git_ssh_action(event, context, action_input)
            if type(result) is not dict:
                raise WorkspaceProtocolError("workspace Git SSH response is invalid")
            return result
        if name == "training_status":
            if set(action_input) != {"operation_id"}:
                raise WorkspaceValidationError("training operation is invalid")
            operation_id = _uuid(action_input["operation_id"], "operation_id")
            context = self._runtime_context(event)
            try:
                return self._repository.training_status(operation_id, context)
            except (ValueError, KeyError, TypeError) as error:
                raise WorkspaceConflictError("training operation unavailable") from error
        if name == "training_read":
            if self._training_read is None or set(action_input) - {"kind", "page", "id", "after_seq", "offset"}:
                raise WorkspaceValidationError("training query is invalid")
            context = self._runtime_context(event)
            value = {"project_id": context["project_id"], "workspace_id": context["workspace_id"], "query": action_input}
            if action_input.get("kind") in ("project_stream", "job_log_stream"):
                value["runtime_binding"] = {key: event[key] for key in ("workspace_id", "lease_id", "fencing_epoch", "placement_version")}
            try:
                result = self._training_read(context["actor"], value)
            except PluginPermissionError:
                if action_input.get("kind") in ("project_stream", "job_log_stream"):
                    # Propagate only a fixed, safe denial (never remote exception details).
                    # The extension terminates this event stream instead of retrying forever.
                    return {"denied": True}
                raise
            if type(result) is not dict:
                raise WorkspaceProtocolError("training response is invalid")
            return result
        if name == "prepare_snapshot_upload":
            return self._prepare_snapshot_upload(event, action_input)
        if name == "complete_snapshot_upload":
            return self._complete_snapshot_upload(event, action_input)
        if name in {"inference_broker_admit", "inference_broker_settle"}:
            if self._inference_broker_action is None:
                raise WorkspaceProtocolError("inference Broker action is unavailable")
            result = self._inference_broker_action(event, action_input)
            if not isinstance(result, Mapping):
                raise WorkspaceProtocolError("inference Broker admission response is invalid")
            return dict(result)
        if name == "extension_receipt":
            if self._extension_receipt is None:
                raise WorkspaceProtocolError("workspace extension receipt handler is unavailable")
            result = self._extension_receipt(event, action_input)
            if not isinstance(result, Mapping):
                raise WorkspaceProtocolError("workspace extension receipt response is invalid")
            return dict(result)
        submitted = dict(event)
        submitted["payload"] = action_input
        return self._submit_training(submitted)

    def _runtime_context(self, event: Mapping[str, object]) -> dict[str, object]:
        """读取运行时上下文（actor、项目与存储状态）。"""
        try:
            return self._repository.runtime_context(event=event)
        except (LookupError, PluginError, TypeError, ValueError) as error:
            raise WorkspaceConflictError(str(error)) from error

    def _prepare_snapshot_upload(
        self,
        event: Mapping[str, object],
        value: Mapping[str, object],
    ) -> dict[str, object]:
        """准备代码快照上传：校验字段与存储配额，返回预签名上传 URL。"""
        if self._prepare_code_upload is None:
            raise WorkspaceProtocolError("code upload preparation is unavailable")
        if set(value) != _PREPARE_UPLOAD_FIELDS:
            raise WorkspaceValidationError("code upload preparation fields are invalid")
        filename = value["source_filename"]
        size = value["size_bytes"]
        digest = value["content_hash"]
        if (
            not isinstance(filename, str)
            or not filename.endswith(".tar.gz")
            or not 1 <= len(filename) <= 255
            or "/" in filename
            or "\\" in filename
            or isinstance(size, bool)
            or not isinstance(size, int)
            or not 1 <= size <= 10 * 1024**3
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            raise WorkspaceValidationError("code upload preparation is invalid")
        context = self._runtime_context(event)
        if (
            context["storage_status"] == "over_limit"
            or not usage_is_fresh(context["storage_measured_at"], now=self._clock())
        ):
            raise WorkspaceConflictError("workspace storage limit exceeded")
        if self._storage_accounting is not None:
            facts = self._storage_accounting.volume_facts(
                workspace_id=str(event["workspace_id"]),
                project_id=str(context["project_id"]),
            )
            actor = context["actor"]
            if (
                facts is None
                or not isinstance(actor, Mapping)
                or actor.get("user_id") != facts.owner_user_id
            ):
                raise WorkspaceConflictError(
                    "workspace storage accounting facts are unavailable"
                )
            self._storage_accounting.assert_writable(
                facts,
                actor=dict(actor),
                facts_loader=lambda: self._storage_accounting.volume_facts(
                    workspace_id=str(event["workspace_id"]),
                    project_id=str(context["project_id"]),
                ),
            )
        response = self._prepare_code_upload(
            context["actor"],
            {
                "project_id": context["project_id"],
                "source_filename": filename,
                "size_bytes": size,
                "content_hash": digest,
            },
        )
        if not isinstance(response, Mapping):
            raise WorkspaceProtocolError("code upload preparation response is invalid")
        result = dict(response)
        if set(result) != _UPLOAD_RESPONSE_FIELDS | {"presigned_put_url"}:
            raise WorkspaceProtocolError("code upload preparation response fields are invalid")
        upload_id = _uuid(result["upload_id"], "upload_id")
        if (
            result["id"] != upload_id
            or result["project_id"] != context["project_id"]
            or result["content_hash"] != digest
            or result["size_bytes"] != size
            or result["source_filename"] != filename
            or result["archive_format"] != "tar.gz"
            or result["status"] != "pending_upload"
        ):
            raise WorkspaceProtocolError("code upload preparation response differs")
        upload_url = urlsplit(str(result["presigned_put_url"] or ""))
        if (
            not is_https_or_loopback_http(upload_url)
            or upload_url.fragment
        ):
            raise WorkspaceProtocolError("code upload URL is invalid")
        return {
            "upload_id": upload_id,
            "content_hash": digest,
            "size_bytes": size,
            "presigned_put_url": str(result["presigned_put_url"]),
        }

    def _complete_snapshot_upload(
        self,
        event: Mapping[str, object],
        value: Mapping[str, object],
    ) -> dict[str, object]:
        """完成代码快照上传并校验快照响应身份。"""
        if self._complete_code_upload is None:
            raise WorkspaceProtocolError("code upload completion is unavailable")
        if set(value) != _COMPLETE_UPLOAD_FIELDS:
            raise WorkspaceValidationError("code upload completion fields are invalid")
        upload_id = _uuid(value["upload_id"], "upload_id")
        context = self._runtime_context(event)
        response = self._complete_code_upload(
            context["actor"],
            {"project_id": context["project_id"], "upload_id": upload_id},
        )
        if not isinstance(response, Mapping):
            raise WorkspaceProtocolError("code upload completion response is invalid")
        result = dict(response)
        if set(result) != _UPLOAD_RESPONSE_FIELDS | {"snapshot"}:
            raise WorkspaceProtocolError("code upload completion response fields are invalid")
        snapshot = result["snapshot"]
        if not isinstance(snapshot, Mapping) or set(snapshot) != SNAPSHOT_RESPONSE_FIELDS:
            raise WorkspaceProtocolError("upload snapshot response fields are invalid")
        snapshot = dict(snapshot)
        snapshot_id = _uuid(snapshot["id"], "snapshot_id")
        if (
            result["id"] != upload_id
            or result["upload_id"] != upload_id
            or result["project_id"] != context["project_id"]
            or snapshot["project_id"] != context["project_id"]
            or snapshot["upload_package_id"] != upload_id
            or snapshot["repository_id"] is not None
            or snapshot["source_kind"] != "upload"
            or snapshot["archive_format"] != "tar.gz"
            or snapshot["status"] not in {"pending", "running", "ready"}
        ):
            raise WorkspaceProtocolError("upload snapshot response differs")
        return {"snapshot_id": snapshot_id, "status": snapshot["status"]}

    def _lease(self, workspace_id: str) -> dict[str, object]:
        """解析并校验运行时租约（身份、active 状态与字段）。"""
        try:
            raw = self._resolve_runtime_lease(workspace_id)
        except Exception as exc:
            raise WorkspaceProtocolError("Runtime lease resolution failed") from exc
        if not isinstance(raw, Mapping) or set(raw) != _LEASE_FIELDS:
            raise WorkspaceProtocolError("Runtime lease response fields are invalid")
        lease = dict(raw)
        if lease["workspace_id"] != workspace_id:
            raise WorkspaceConflictError("workspace Runtime lease identity differs")
        lease["lease_id"] = _uuid(lease["lease_id"], "lease.lease_id")
        lease["fencing_epoch"] = _positive_integer(
            lease["fencing_epoch"], "lease.fencing_epoch"
        )
        lease["placement_version"] = _positive_integer(
            lease["placement_version"], "lease.placement_version"
        )
        if lease["active"] is not True:
            raise WorkspaceConflictError("workspace Runtime lease is inactive")
        if not isinstance(lease["expires_at"], str):
            raise WorkspaceProtocolError("Runtime lease expiry is invalid")
        return lease

    def _activity(
        self,
        event: Mapping[str, object],
        current: datetime,
    ) -> dict[str, object]:
        """处理活动事件：校验字段与时间窗，记录活动状态。"""
        payload = event["payload"]
        if not isinstance(payload, Mapping) or set(payload) not in {
            _ACTIVITY_FIELDS,
            _ACTIVITY_FIELDS | {"status"},
        }:
            raise WorkspaceValidationError("runtime activity fields are invalid")
        kind = payload["kind"]
        if not isinstance(kind, str) or kind not in _ACTIVITY_KINDS:
            raise WorkspaceValidationError("runtime activity kind is invalid")
        occurred_at = _instant(payload["occurred_at"], "occurred_at")
        if occurred_at < current - _MAX_EVENT_AGE:
            raise WorkspaceConflictError("runtime activity is stale")
        if occurred_at > current + _MAX_FUTURE_SKEW:
            raise WorkspaceConflictError("runtime activity is in the future")
        status = _activity_status(payload["status"]) if "status" in payload else None

        try:
            state = self._repository.record_activity(
                event=event, occurred_at=occurred_at, status=status
            )
        except (LookupError, PluginError, TypeError, ValueError) as error:
            raise WorkspaceConflictError(str(error)) from error
        return {"accepted": True, "state": state}

    def _submit_training(
        self,
        event: Mapping[str, object],
    ) -> dict[str, object]:
        """提交训练任务：校验脏状态与快照，创建提交任务并派发。"""
        if self._dispatch_training_submission is None:
            raise WorkspaceProtocolError("training submission dispatcher is unavailable")
        payload = event["payload"]
        if not isinstance(payload, Mapping) or set(payload) != _SUBMIT_FIELDS:
            raise WorkspaceValidationError("training submission fields are invalid")
        options = self._submission_options(payload["options"])
        commit_sha, clean_and_pushed = self._repository_state(payload["dirty"])
        snapshot_id_value = payload["snapshot_id"]
        if not isinstance(snapshot_id_value, str):
            raise WorkspaceValidationError("training snapshot ID is invalid")
        if clean_and_pushed:
            if snapshot_id_value:
                raise WorkspaceConflictError(
                    "clean repository must not select an upload snapshot"
                )
            snapshot_id = ""
        else:
            if not snapshot_id_value:
                raise WorkspaceConflictError(
                    "dirty repository requires an uploaded code snapshot"
                )
            snapshot_id = _uuid(snapshot_id_value, "snapshot_id")

        operation_id = options["submission_id"]
        try:
            task, replayed = self._repository.create_training_submission(
                event=event,
                submission_identity=operation_id,
                request={
                    "commit_sha": commit_sha,
                    "snapshot_id": snapshot_id,
                    "options": options,
                },
            )
        except (LookupError, PluginError, TypeError, ValueError) as error:
            raise WorkspaceConflictError(str(error)) from error
        if not replayed:
            self._dispatch_training_submission(dict(task))
        return {
            "accepted": True,
            "operation_id": task["operation_id"],
            "state": task["state"],
        }

    @staticmethod
    def _submission_options(value: object) -> dict[str, object]:
        """校验并规范化训练提交选项（字段集、UUID、名称、优先级与大小）。"""
        if not isinstance(value, Mapping) or set(value) != _OPTION_FIELDS:
            raise WorkspaceValidationError("training options fields are invalid")
        options = dict(value)
        options["submission_id"] = _uuid(
            options["submission_id"], "submission_id"
        )
        options["experiment_id"] = _uuid(
            options["experiment_id"], "experiment_id"
        )
        if (
            not isinstance(options["name"], str)
            or len(options["name"]) > 200
            or options["name"] != options["name"].strip()
        ):
            raise WorkspaceValidationError("training name is invalid")
        priority = options["priority"]
        if (
            isinstance(priority, bool)
            or not isinstance(priority, int)
            or not -100 <= priority <= 100
        ):
            raise WorkspaceValidationError("training priority is invalid")
        config = options["config"]
        if not isinstance(config, Mapping) or not set(config) <= _CONFIG_FIELDS:
            raise WorkspaceValidationError("training config fields are invalid")
        options["config"] = dict(config)
        try:
            encoded = json.dumps(
                options,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise WorkspaceValidationError("training options must be JSON") from exc
        if len(encoded) > 64 * 1024:
            raise WorkspaceValidationError("training options are too large")
        return options

    @staticmethod
    def _repository_state(value: object) -> tuple[str, bool]:
        """校验 Git 脏汇总，返回 (commit, 是否干净且已推送)。"""
        if not isinstance(value, Mapping):
            raise WorkspaceValidationError("Git dirty summary is invalid")
        fields = set(value)
        if fields not in {_DIRTY_FIELDS, _DIRTY_FIELDS | {"collection_failed"}}:
            raise WorkspaceValidationError("Git dirty summary fields are invalid")
        dirty = dict(value)
        repositories = dirty["repositories"]
        if (
            dirty["collection_failed"] is True
            if "collection_failed" in dirty
            else False
        ):
            raise WorkspaceConflictError("repository snapshot state is unavailable")
        if (
            not isinstance(dirty["dirty_documents"], list)
            or dirty["dirty_documents_truncated"] is not False
            or dirty["repositories_truncated"] is not False
            or not isinstance(repositories, list)
            or len(repositories) != 1
        ):
            raise WorkspaceConflictError("repository snapshot state is incomplete")
        if dirty["dirty_documents"]:
            raise WorkspaceConflictError(
                "documents must be saved before creating a code snapshot"
            )
        repository = repositories[0]
        if not isinstance(repository, Mapping) or set(repository) != _REPOSITORY_FIELDS:
            raise WorkspaceValidationError("Git repository summary is invalid")
        repository = dict(repository)
        counts = tuple(
            repository[field]
            for field in (
                "ahead",
                "behind",
                "working_tree_changes",
                "index_changes",
                "merge_changes",
                "untracked_changes",
            )
        )
        if any(
            isinstance(item, bool) or not isinstance(item, int) or item < 0
            for item in counts
        ):
            raise WorkspaceValidationError("Git repository counts are invalid")
        commit = repository["commit"]
        if (
            not isinstance(repository["has_upstream"], bool)
            or not isinstance(commit, str)
            or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit)
        ):
            raise WorkspaceConflictError("repository snapshot identity is invalid")
        if (
            not isinstance(repository["root"], str)
            or len(repository["root"]) > 512
            or not isinstance(repository["branch"], str)
            or len(repository["branch"]) > 255
        ):
            raise WorkspaceValidationError("Git repository identity is invalid")
        for field in ("active_terminals", "active_tasks"):
            number = dirty[field]
            if isinstance(number, bool) or not isinstance(number, int) or number < 0:
                raise WorkspaceValidationError("workspace activity summary is invalid")
        if not isinstance(dirty["debug_active"], bool):
            raise WorkspaceValidationError("workspace activity summary is invalid")
        clean_and_pushed = (
            repository["has_upstream"] is True
            and repository["ahead"] == 0
            and all(
                repository[field] == 0
                for field in (
                    "working_tree_changes",
                    "index_changes",
                    "merge_changes",
                    "untracked_changes",
                )
            )
        )
        return commit, clean_and_pushed


__all__ = ["WorkspaceRuntimeEventService"]
