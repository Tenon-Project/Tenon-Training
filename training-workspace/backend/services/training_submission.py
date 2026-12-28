"""工作区训练提交编排：绑定代码快照并以幂等键提交训练任务。"""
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
    """校验字段值是规范形式的 UUID 字符串。

    Args:
        value: 待校验的值。
        field: 字段名，用于错误信息定位。

    Returns:
        规范形式的 UUID 字符串。

    Raises:
        WorkspaceValidationError: 值非字符串、不是 UUID 或未采用规范形式时抛出。
    """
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
    """把一次工作区训练提交推进到终态：快照就绪后派生幂等键并提交任务。

    操作记录本身充当幂等锚点：重复投递或 Worker 重试都会命中同一 operation，
    已终态的操作直接返回结论，过期的 attempt 不再产生副作用。
    """

    def __init__(
        self,
        repository: WorkspaceTrainingSubmissionRepository,
        *,
        create_snapshot: Callable[[dict[str, object], dict[str, object]], object],
        get_snapshot: Callable[[dict[str, object], str], object],
        submit_job: Callable[[dict[str, object], dict[str, object]], object],
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        """注入提交仓储、快照与任务回调以及时钟。

        Args:
            repository: 训练提交仓储。
            create_snapshot: 创建代码快照的回调。
            get_snapshot: 查询代码快照的回调。
            submit_job: 提交训练任务的回调。
            clock: 返回当前时间的可调用对象，默认取 UTC 当前时间。

        Raises:
            TypeError: 任一回调不可调用，或仓储类型不符时抛出。
        """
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
        """推进一次训练提交操作至终态或等待快照。

        流程为：领取操作 → 校验请求与训练配置 → 绑定或创建代码快照并核验其
        身份 → 派生确定性幂等键 → 提交训练任务 → 记录成功结论。快照未就绪时
        返回 waiting_snapshot 交由 Worker 稍后续跑。

        Args:
            value: 任务载荷，须恰含 operation_id、workspace_id 与 attempt。

        Returns:
            含 operation_id 与 state 的字典；成功时附带 job_id，等待快照时
            附带 snapshot_id。

        Raises:
            WorkspaceValidationError: 任务字段或 attempt 非法时抛出。
            WorkspaceConflictError: 操作无法领取，或已绑定快照与请求快照不一致时抛出。
            WorkspaceProtocolError: 请求、快照或任务响应的元信息与预期不符时抛出。
            PluginError: 快照或提交环节出现可重试错误时向上抛出以触发重试。
        """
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
        """校验并归一 Worker 派发的任务载荷。

        Args:
            value: 待校验的任务映射。

        Returns:
            标识已归一、attempt 已确认非负的任务字典。

        Raises:
            WorkspaceValidationError: 字段集合不符、标识非规范 UUID 或 attempt
                为布尔值、非整数、负数时抛出。
        """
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
        """校验操作记录中持久化的原始提交请求。

        Args:
            value: 待校验的请求映射。

        Returns:
            标识已归一、options 已转为字典的请求字典。

        Raises:
            WorkspaceProtocolError: 字段集合不符、标识非规范 UUID、提交标识
                非字符串或 options 不是映射时抛出。
        """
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
        """检查训练配置中环境预设版本是否可用，返回面向用户的错误文案。

        Args:
            request: 已归一的原始提交请求。

        Returns:
            配置合法时返回空字符串；否则返回可直接展示给用户的中文原因。
        """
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
        """校验快照响应字段完整，且身份与本次请求的来源方式一致。

        Args:
            value: training-core 返回的快照响应。
            request: 已归一的原始提交请求，用于比对来源与提交标识。

        Returns:
            校验通过的快照字典。

        Raises:
            WorkspaceProtocolError: 字段集合不符、项目或状态非法，或快照来源
                （上传包 / Git 提交）与请求方式不匹配时抛出。
        """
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
        """校验训练任务响应字段，且任务处于可接受的初始状态。

        Args:
            value: training-core 返回的任务响应。

        Returns:
            校验通过的任务字典。

        Raises:
            WorkspaceProtocolError: 字段集合不符、job_id 非规范 UUID，或任务
                状态不属于 queued / pending_approval 时抛出。
        """
        if not isinstance(value, Mapping) or set(value) != _JOB_FIELDS:
            raise WorkspaceProtocolError("training job response fields are invalid")
        job = dict(value)
        job["job_id"] = _uuid(job["job_id"], "job_id")
        if job["state"] not in {"queued", "pending_approval"}:
            raise WorkspaceProtocolError("training job response state is invalid")
        return job

    def _fail(self, operation_id: str, code: str, message: str) -> dict[str, object]:
        """把操作标记为失败终态并返回精简结论。

        Args:
            operation_id: 操作标识。
            code: 失败原因码。
            message: 面向用户的失败说明。

        Returns:
            含 operation_id 与 state 的字典。
        """
        operation = self._repository.fail(
            operation_id=operation_id,
            code=code,
            message=message,
            completed_at=self._clock(),
        )
        return {"operation_id": operation.id, "state": operation.state}

    @staticmethod
    def _waiting_result(operation) -> dict[str, object]:
        """构造等待快照的中间态结论，已绑定快照时附带其标识。"""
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
        """把操作记录投影为对外结论，成功时附带训练任务标识。"""
        result = dict(operation.result)
        return {
            "operation_id": operation.id,
            "state": operation.state,
            **({"job_id": str(result["job_id"])} if result.get("job_id") else {}),
        }


__all__ = ["WorkspaceTrainingSubmissionService"]
