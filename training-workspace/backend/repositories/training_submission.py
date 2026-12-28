"""工作区训练提交操作仓储：以乐观版本号推进提交状态机并绑定代码快照。

重试次数有上限，超限即落为超时失败；每次更新都校验版本号递增，避免并发覆盖。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Mapping
from uuid import UUID

from src.plugin_sdk.data import DataClient, RecordDTO, RecordKey, UpdateRecord
from ..state import WORKSPACE_STATES


def _uuid(value: object, field: str) -> str:
    """校验并规范化 UUID 字符串，非法取值抛出带字段名的错误。"""
    if type(value) is not str:
        raise ValueError(f"{field} 无效")
    try:
        normalized = str(UUID(value))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError(f"{field} 无效") from exc
    if normalized != value:
        raise ValueError(f"{field} 无效")
    return normalized


@dataclass(frozen=True)
class TrainingSubmissionOperation:
    """一条训练提交操作记录，请求与结果以只读映射暴露。"""

    id: str
    workspace_id: str
    actor_user_id: int
    state: str
    attempts: int
    request: Mapping[str, object]
    result: Mapping[str, object]
    version: int

    @classmethod
    def from_dto(cls, value: object, *, workspace_id: str | None = None) -> "TrainingSubmissionOperation":
        """从记录 DTO 构造提交操作，严格校验状态、重试次数与归属。

        Args:
            value: WorkspaceOperation 仓储返回的记录 DTO。
            workspace_id: 可选的期望工作区标识，用于核对归属一致。

        Returns:
            冻结的提交操作对象。

        Raises:
            ValueError: 响应类型不符、含关联数据、kind 或状态非法、
                重试次数越界或工作区不一致时抛出。
        """
        if type(value) is not RecordDTO or value.created or value.relations:
            raise ValueError("training submission operation 响应无效")
        fields = value.fields
        identity = _uuid(value.key.id, "operation_id")
        operation_workspace_id = _uuid(fields.get("workspace_id"), "workspace_id")
        if workspace_id is not None and operation_workspace_id != workspace_id:
            raise ValueError("training submission operation workspace 不一致")
        if fields.get("kind") != "submit_training":
            raise ValueError("training submission operation kind 无效")
        state = fields.get("state")
        attempts = fields.get("attempts")
        actor_user_id = fields.get("actor_user_id")
        version = value.version
        request = fields.get("request_json")
        result = fields.get("result_json")
        if (
            type(state) is not str
            or state not in {"pending", "running", "succeeded", "failed", "cancelled"}
            or type(attempts) is not int
            or not 0 <= attempts <= 120
            or type(actor_user_id) is not int
            or actor_user_id < 1
            or type(version) is not int
            or version < 1
            or fields.get("version") != version
            or not isinstance(request, Mapping)
            or not isinstance(result, Mapping)
        ):
            raise ValueError("training submission operation 字段无效")
        return cls(
            id=identity,
            workspace_id=operation_workspace_id,
            actor_user_id=actor_user_id,
            state=state,
            attempts=attempts,
            request=MappingProxyType(dict(request)),
            result=MappingProxyType(dict(result)),
            version=version,
        )


class WorkspaceTrainingSubmissionRepository:
    """训练提交操作的持久化仓储，封装状态推进与乐观并发更新。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """绑定数据客户端，类型不符立即拒绝。"""
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def continuation(self, *, operation_id: str, workspace_id: str) -> TrainingSubmissionOperation:
        """校验提交操作仍可续跑，返回该操作记录。

        Args:
            operation_id: 提交操作标识。
            workspace_id: 目标工作区标识。

        Returns:
            处于 running 状态的提交操作。

        Raises:
            PermissionError: 操作不存在、非运行中，或工作区归属与项目不一致时抛出。
        """
        with self.__data.transaction() as transaction:
            operation = self._get_operation(transaction, _uuid(operation_id, 'operation_id'))
            workspace = transaction.repository('Workspace').get(key=RecordKey(_uuid(workspace_id, 'workspace_id')))
            if workspace is None or operation.workspace_id != workspace_id or operation.state != 'running':
                raise PermissionError('training continuation is unavailable')
            fields = workspace.fields
            if fields['deleted_at'] is not None or type(fields['state']) is not str or fields['state'] not in WORKSPACE_STATES or fields['state'] in {'deleting', 'deleted'} or type(fields['owner_user_id']) is not int or fields['owner_user_id'] != operation.actor_user_id or fields['project_id'] != operation.request.get('project_id'):
                raise PermissionError('training continuation scope differs')
            return operation

    def begin(
        self,
        *,
        operation_id: object,
        workspace_id: object,
        attempt: object,
        started_at: datetime,
    ) -> TrainingSubmissionOperation:
        """开启或推进一次提交尝试，重试超限时落为超时失败。

        Args:
            operation_id: 提交操作标识。
            workspace_id: 目标工作区标识。
            attempt: 本次尝试序号，须与记录中的次数衔接。
            started_at: 本次尝试的开始时刻。

        Returns:
            推进后的提交操作；已终态或尝试已过期时原样返回。

        Raises:
            ValueError: 标识、尝试序号非法或与记录不一致时抛出。
            LookupError: 工作区或操作记录不可用时抛出。
        """
        operation_identity = _uuid(operation_id, "operation_id")
        workspace_identity = _uuid(workspace_id, "workspace_id")
        if type(attempt) is not int or not 0 <= attempt <= 120:
            raise ValueError("training submission attempt 无效")
        with self.__data.transaction() as transaction:
            workspace = transaction.repository("Workspace").get(key=RecordKey(workspace_identity))
            operation_dto = transaction.repository("WorkspaceOperation").get(key=RecordKey(operation_identity))
            if workspace is None or operation_dto is None:
                raise LookupError("training submission facts are unavailable")
            if type(workspace) is not RecordDTO or workspace.fields.get("deleted_at") is not None:
                raise LookupError("training submission facts are unavailable")
            operation = TrainingSubmissionOperation.from_dto(
                operation_dto,
                workspace_id=workspace_identity,
            )
            if operation.state in {"succeeded", "failed", "cancelled"}:
                return operation
            if attempt < operation.attempts:
                return operation
            if attempt != operation.attempts:
                raise ValueError("training submission attempt differs")
            if operation.attempts >= 120:
                return self._update(
                    transaction,
                    operation,
                    {
                        "state": "failed",
                        "error_code": "training_submission_timeout",
                        "error_message": "training submission did not become ready in time",
                        "completed_at": started_at,
                    },
                )
            changes: dict[str, object] = {"attempts": operation.attempts + 1}
            if operation.state == "pending":
                changes.update({"state": "running", "started_at": started_at})
            return self._update(transaction, operation, changes)

    def bind_snapshot(
        self,
        *,
        operation_id: object,
        snapshot_id: object,
    ) -> TrainingSubmissionOperation:
        """把代码快照绑定到提交操作，重复绑定同一快照时幂等返回。

        Args:
            operation_id: 提交操作标识。
            snapshot_id: 代码快照标识。

        Returns:
            绑定后的提交操作。

        Raises:
            ValueError: 快照与已绑定值不同，或操作已终态时抛出。
            LookupError: 操作记录不可用时抛出。
        """
        operation_identity = _uuid(operation_id, "operation_id")
        snapshot_identity = _uuid(snapshot_id, "snapshot_id")
        with self.__data.transaction() as transaction:
            operation = self._get_operation(transaction, operation_identity)
            current = operation.result.get("snapshot_id")
            if current:
                if current != snapshot_identity:
                    raise ValueError("training submission snapshot changed")
                return operation
            if operation.state != "running":
                raise ValueError("training submission operation is terminal")
            result = dict(operation.result)
            result["snapshot_id"] = snapshot_identity
            return self._update(transaction, operation, {"result_json": result})

    def succeed(
        self,
        *,
        operation_id: object,
        snapshot_id: object,
        job_id: object,
        job_state: str,
        completed_at: datetime,
    ) -> TrainingSubmissionOperation:
        """把提交操作结算为成功，写入快照、任务标识与任务状态。

        Args:
            operation_id: 提交操作标识。
            snapshot_id: 代码快照标识。
            job_id: 训练任务标识。
            job_state: 训练任务的初始状态。
            completed_at: 完成时刻。

        Returns:
            结算后的提交操作；已成功时校验任务一致后原样返回。

        Raises:
            ValueError: 任务与已记录值不同，或操作已终态时抛出。
            LookupError: 操作记录不可用时抛出。
        """
        operation_identity = _uuid(operation_id, "operation_id")
        snapshot_identity = _uuid(snapshot_id, "snapshot_id")
        job_identity = _uuid(job_id, "job_id")
        with self.__data.transaction() as transaction:
            operation = self._get_operation(transaction, operation_identity)
            if operation.state == "succeeded":
                if operation.result.get("job_id") != job_identity:
                    raise ValueError("training submission job changed")
                return operation
            if operation.state != "running":
                raise ValueError("training submission operation is terminal")
            return self._update(transaction, operation, {
                "state": "succeeded",
                "result_json": {
                    "snapshot_id": snapshot_identity,
                    "job_id": job_identity,
                    "job_state": job_state,
                },
                "completed_at": completed_at,
            })

    def fail(
        self,
        *,
        operation_id: object,
        code: str,
        message: str,
        completed_at: datetime,
    ) -> TrainingSubmissionOperation:
        """把提交操作结算为失败，错误信息截断到 500 字符后落库。

        Args:
            operation_id: 提交操作标识。
            code: 错误码。
            message: 错误信息，超长部分被截断。
            completed_at: 完成时刻。

        Returns:
            结算后的提交操作；已处于失败、取消或成功态时原样返回。

        Raises:
            LookupError: 操作记录不可用时抛出。
        """
        operation_identity = _uuid(operation_id, "operation_id")
        with self.__data.transaction() as transaction:
            operation = self._get_operation(transaction, operation_identity)
            if operation.state in {"failed", "cancelled", "succeeded"}:
                return operation
            return self._update(transaction, operation, {
                "state": "failed",
                "error_code": code,
                "error_message": message[:500],
                "completed_at": completed_at,
            })

    @staticmethod
    def _get_operation(transaction, operation_id: str) -> TrainingSubmissionOperation:
        """在事务内读取提交操作，缺失时抛出。"""
        dto = transaction.repository("WorkspaceOperation").get(key=RecordKey(operation_id))
        if dto is None:
            raise LookupError("training submission operation is unavailable")
        return TrainingSubmissionOperation.from_dto(dto)

    @staticmethod
    def _update(transaction, operation: TrainingSubmissionOperation, changes: dict[str, object]) -> TrainingSubmissionOperation:
        """按期望版本号更新操作记录，并确认版本号恰好递增一。"""
        dto = transaction.repository("WorkspaceOperation").update(
            RecordKey(operation.id),
            UpdateRecord(changes),
            expected_version=operation.version,
        )
        updated = TrainingSubmissionOperation.from_dto(dto, workspace_id=operation.workspace_id)
        if updated.version != operation.version + 1:
            raise ValueError("training submission operation version 无效")
        return updated


__all__ = ("TrainingSubmissionOperation", "WorkspaceTrainingSubmissionRepository")
