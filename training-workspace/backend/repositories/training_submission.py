from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Mapping
from uuid import UUID

from src.plugin_sdk.data import DataClient, RecordDTO, RecordKey, UpdateRecord
from ..state import WORKSPACE_STATES


def _uuid(value: object, field: str) -> str:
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
    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def continuation(self, *, operation_id: str, workspace_id: str) -> TrainingSubmissionOperation:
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
        dto = transaction.repository("WorkspaceOperation").get(key=RecordKey(operation_id))
        if dto is None:
            raise LookupError("training submission operation is unavailable")
        return TrainingSubmissionOperation.from_dto(dto)

    @staticmethod
    def _update(transaction, operation: TrainingSubmissionOperation, changes: dict[str, object]) -> TrainingSubmissionOperation:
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
