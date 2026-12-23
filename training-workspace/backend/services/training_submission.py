from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timezone

from src.plugin_sdk.errors import (
    PluginError,
    PluginUnavailableError,
)

from ..exceptions import (
    WorkspaceConflictError,
    WorkspaceProtocolError,
    WorkspaceValidationError,
    WorkspaceForbidden,
)
from ..repositories import WorkspaceTrainingSubmissionRepository


_TASK_FIELDS = frozenset({"operation_id", "workspace_id", "attempt"})
_REQUEST_FIELDS = frozenset(
    {"project_id", "repository_id", "commit_sha", "snapshot_id", "options"}
)
SNAPSHOT_RESPONSE_FIELDS = frozenset(
    {
        "id",
        "project_id",
        "repository_id",
        "upload_package_id",
        "source_kind",
        "commit_sha",
        "commit_subject",
        "commit_author",
        "committed_at",
        "content_hash",
        "object_key",
        "size_bytes",
        "branch",
        "ref",
        "archive_format",
        "status",
        "error_message",
        "created_at",
    }
)
_JOB_FIELDS = frozenset(
    {"job_id", "state", "reserved_gpu_hours", "estimated_gpu_hours"}
)


def _uuid(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise WorkspaceValidationError(f"{field} must be a UUID")
    try:
        normalized = str(uuid.UUID(value))
    except (AttributeError, TypeError, ValueError) as exc:
        raise WorkspaceValidationError(f"{field} must be a UUID") from exc
    if normalized != value:
        raise WorkspaceValidationError(f"{field} must be canonical")
    return normalized


class WorkspaceTrainingSubmissionService:
    def __init__(
        self,
        repository: WorkspaceTrainingSubmissionRepository,
        *,
        create_snapshot: Callable[[dict[str, object], dict[str, object]], object],
        get_snapshot: Callable[[dict[str, object], str], object],
        submit_job: Callable[[dict[str, object], dict[str, object]], object],
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        for callback in (create_snapshot, get_snapshot, submit_job, clock):
            if not callable(callback):
                raise TypeError("training submission callbacks must be callable")
        if type(repository) is not WorkspaceTrainingSubmissionRepository:
            raise TypeError("repository must be WorkspaceTrainingSubmissionRepository")
        self._repository = repository
        self._create_snapshot = create_snapshot
        self._get_snapshot = get_snapshot
        self._submit_job = submit_job
        self._clock = clock

    def process(self, value: object) -> dict[str, object]:
        task = self._task(value)
        try:
            operation = self._repository.begin(
                operation_id=task["operation_id"],
                workspace_id=task["workspace_id"],
                attempt=task["attempt"],
                started_at=self._clock(),
            )
        except (LookupError, ValueError) as exc:
            raise WorkspaceConflictError(str(exc)) from exc
        if operation.state == "succeeded":
            return self._operation_result(operation)
        if operation.state in {"failed", "cancelled"}:
            return {"operation_id": operation.id, "state": operation.state}
        if task["attempt"] < operation.attempts - 1:
            return self._waiting_result(operation)
        request = self._request(operation.request)
        config_error = self._config_error(request)
        if config_error:
            return self._fail(
                task["operation_id"],
                "training_config_invalid",
                config_error,
            )
        actor = {
            "user_id": operation.actor_user_id,
            "username": f"user-{operation.actor_user_id}",
            "is_superuser": False,
        }
        snapshot_id = str(operation.result.get("snapshot_id") or "")
        requested_snapshot_id = str(request["snapshot_id"] or "")
        if snapshot_id and requested_snapshot_id and snapshot_id != requested_snapshot_id:
            raise WorkspaceConflictError("training submission snapshot changed")
        snapshot_id = snapshot_id or requested_snapshot_id

        try:
            if not snapshot_id:
                snapshot = self._snapshot(
                    self._create_snapshot(
                        actor,
                        {
                            "operation_id": task["operation_id"],
                            "workspace_id": task["workspace_id"],
                            "project_id": request["project_id"],
                            "repository_id": request["repository_id"],
                            "commit_sha": request["commit_sha"],
                        },
                    ),
                    request,
                )
                snapshot_id = snapshot["id"]
                operation = self._repository.bind_snapshot(
                    operation_id=task["operation_id"],
                    snapshot_id=snapshot_id,
                )
                if snapshot["status"] in {"pending", "running"}:
                    return self._waiting_result(operation)
            else:
                operation = self._repository.bind_snapshot(
                    operation_id=task["operation_id"],
                    snapshot_id=snapshot_id,
                )
                snapshot = self._snapshot(
                    self._get_snapshot(actor, snapshot_id),
                    request,
                )

        except WorkspaceForbidden:
            return self._fail(task['operation_id'], 'code_snapshot_failed', 'training code snapshot failed')
        except PluginError as error:
            if error.retryable:
                raise
            return self._fail(task['operation_id'], 'code_snapshot_failed', 'training code snapshot failed')

        if snapshot["status"] in {"pending", "running"}:
            return self._waiting_result(operation)
        if snapshot["status"] == "failed":
            return self._fail(
                task["operation_id"],
                "code_snapshot_failed",
                "training code snapshot failed",
            )
        if (
            snapshot["status"] != "ready"
            or not snapshot["content_hash"]
            or not snapshot["object_key"]
        ):
            raise WorkspaceProtocolError("ready code snapshot metadata differs")
        if request["snapshot_id"]:
            if snapshot["source_kind"] != "upload" or snapshot["commit_sha"]:
                raise WorkspaceProtocolError("ready upload snapshot metadata differs")
        elif snapshot["commit_sha"] != request["commit_sha"]:
            raise WorkspaceProtocolError("ready Git snapshot metadata differs")

        options = dict(request["options"])
        config = dict(options["config"])
        config["code_snapshot_id"] = snapshot_id
        identity = (
            f"{task['workspace_id']}:{snapshot['content_hash']}:"
            f"{task['operation_id']}"
        ).encode("utf-8")
        config["idempotency_key"] = (
            f"workspace-training-submit:{hashlib.sha256(identity).hexdigest()}"
        )
        submission = {
            "project_id": request["project_id"],
            "workspace_id": task["workspace_id"],
            "experiment_id": options["experiment_id"],
            "name": options["name"],
            "priority": options["priority"],
            "config": config,
            "submitted_via": "human",
        }
        try:
            raw_job = self._submit_job(actor, submission)
        except PluginUnavailableError as exc:
            # 瞬时不可用：保留 running 状态，等待 Worker 重试或 maintenance
            # 重派；不在此处写 failed，避免在 quota 持久化暂时抖动时把操作
            # 错误终止为终态。
            if exc.retryable is False:
                # 显式声明不可重试的 PluginUnavailableError 视为终态拒绝，
                # 避免操作永久卡在 running。
                return self._fail(
                    task["operation_id"],
                    "training_submit_rejected",
                    exc.message or "training job submit rejected",
                )
            raise
        except PluginError as exc:
            if exc.retryable:
                # 明确声明可重试的 PluginError（如限流）仍向上抛出。
                raise
            # 不可重试：提交本身被训练控制面拒绝（权限/配额/校验），把操作
            # 标记为 failed 并返回终态，避免后续 Worker 重试继续产生副作用。
            return self._fail(
                task["operation_id"],
                "training_submit_rejected",
                exc.message or "training job submit rejected",
            )
        job = self._job(raw_job)
        operation = self._repository.succeed(
            operation_id=task["operation_id"],
            snapshot_id=snapshot_id,
            job_id=job["job_id"],
            job_state=job["state"],
            completed_at=self._clock(),
        )
        return self._operation_result(operation)

    @staticmethod
    def _task(value: object) -> dict[str, object]:
        if not isinstance(value, Mapping) or set(value) != _TASK_FIELDS:
            raise WorkspaceValidationError(
                "training submission task fields are invalid"
            )
        task = dict(value)
        task["operation_id"] = _uuid(task["operation_id"], "operation_id")
        task["workspace_id"] = _uuid(task["workspace_id"], "workspace_id")
        attempt = task["attempt"]
        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 0:
            raise WorkspaceValidationError(
                "training submission attempt is invalid"
            )
        return task

    @staticmethod
    def _request(value: object) -> dict[str, object]:
        if not isinstance(value, Mapping) or set(value) != _REQUEST_FIELDS:
            raise WorkspaceProtocolError(
                "training submission request is invalid"
            )
        request = dict(value)
        request["project_id"] = _uuid(request["project_id"], "project_id")
        request["repository_id"] = _uuid(
            request["repository_id"], "repository_id"
        )
        if not isinstance(request["commit_sha"], str):
            raise WorkspaceProtocolError(
                "training submission commit is invalid"
            )
        snapshot_id = request["snapshot_id"]
        if not isinstance(snapshot_id, str):
            raise WorkspaceProtocolError("training submission snapshot is invalid")
        if snapshot_id:
            request["snapshot_id"] = _uuid(snapshot_id, "snapshot_id")
        if not isinstance(request["options"], Mapping):
            raise WorkspaceProtocolError(
                "training submission options are invalid"
            )
        request["options"] = dict(request["options"])
        return request

    @staticmethod
    def _config_error(request: Mapping[str, object]) -> str:
        options = request["options"]
        if not isinstance(options, Mapping):
            return "training submission options are invalid"
        config = options.get("config")
        if not isinstance(config, Mapping):
            return "training submission config must be an object"
        env_preset_version_id = config.get("env_preset_version_id")
        if not isinstance(env_preset_version_id, str) or not env_preset_version_id.strip():
            return "训练环境预设版本不能为空，请先配置环境预设后重试"
        try:
            normalized = str(uuid.UUID(env_preset_version_id))
        except (AttributeError, TypeError, ValueError):
            return "训练环境预设版本 ID 无效"
        if normalized != env_preset_version_id:
            return "训练环境预设版本 ID 必须是规范 UUID"
        return ""

    @staticmethod
    def _snapshot(
        value: object,
        request: Mapping[str, object],
    ) -> dict[str, object]:
        if not isinstance(value, Mapping) or set(value) != SNAPSHOT_RESPONSE_FIELDS:
            raise WorkspaceProtocolError("code snapshot response fields are invalid")
        snapshot = dict(value)
        snapshot["id"] = _uuid(snapshot["id"], "snapshot.id")
        if snapshot["project_id"] != request["project_id"] or snapshot[
            "status"
        ] not in {"pending", "running", "ready", "failed"}:
            raise WorkspaceProtocolError("code snapshot response identity differs")
        if request["snapshot_id"]:
            if (
                snapshot["id"] != request["snapshot_id"]
                or snapshot["repository_id"] is not None
                or snapshot["source_kind"] != "upload"
                or not snapshot["upload_package_id"]
            ):
                raise WorkspaceProtocolError("upload snapshot response identity differs")
        elif (
            snapshot["repository_id"] != request["repository_id"]
            or snapshot["source_kind"] != "git"
            or snapshot["ref"] != request["commit_sha"]
        ):
            raise WorkspaceProtocolError("Git snapshot response identity differs")
        return snapshot

    @staticmethod
    def _job(value: object) -> dict[str, object]:
        if not isinstance(value, Mapping) or set(value) != _JOB_FIELDS:
            raise WorkspaceProtocolError("training job response fields are invalid")
        job = dict(value)
        job["job_id"] = _uuid(job["job_id"], "job_id")
        if job["state"] not in {"queued", "pending_approval"}:
            raise WorkspaceProtocolError("training job response state is invalid")
        return job

    def _fail(self, operation_id: str, code: str, message: str) -> dict[str, object]:
        operation = self._repository.fail(
            operation_id=operation_id,
            code=code,
            message=message,
            completed_at=self._clock(),
        )
        return {"operation_id": operation.id, "state": operation.state}

    @staticmethod
    def _waiting_result(operation) -> dict[str, object]:
        result = dict(operation.result)
        return {
            "operation_id": operation.id,
            "state": "waiting_snapshot",
            **(
                {"snapshot_id": str(result["snapshot_id"])}
                if result.get("snapshot_id")
                else {}
            ),
        }

    @staticmethod
    def _operation_result(operation) -> dict[str, object]:
        result = dict(operation.result)
        return {
            "operation_id": operation.id,
            "state": operation.state,
            **({"job_id": str(result["job_id"])} if result.get("job_id") else {}),
        }


__all__ = ["WorkspaceTrainingSubmissionService"]
