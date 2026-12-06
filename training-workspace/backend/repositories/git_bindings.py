from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from src.plugin_sdk.data import DataClient, DataFilter, DataQuery, DataSort, PageDTO, RecordDTO, RecordKey, UpdateRecord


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
class WorkspaceGitBindingRecord:
    workspace_id: str
    project_id: str
    repository_id: str
    https_clone_url: str
    ssh_clone_url: str
    snapshot_private_key_secret_ref: str

    @classmethod
    def from_dto(cls, value: object) -> "WorkspaceGitBindingRecord":
        if type(value) is not RecordDTO or value.created or value.relations:
            raise ValueError("WorkspaceGitBinding 响应无效")
        fields = value.fields
        url = fields.get("https_clone_url")
        if type(url) is not str or not url or url != url.strip() or len(url) > 500:
            raise ValueError("WorkspaceGitBinding clone URL 无效")
        if fields.get("state") != "active":
            raise ValueError("WorkspaceGitBinding 状态无效")
        ssh_url = fields.get("ssh_clone_url")
        snapshot_ref = fields.get("snapshot_private_key_secret_ref")
        if (
            type(ssh_url) is not str
            or not ssh_url.startswith("ssh://git@")
            or type(snapshot_ref) is not str
            or not snapshot_ref.startswith(
                "plugin-secret://training-workspace/workspace-git/"
            )
            # A runtime start verifies the active key and moves the binding to
            # `verified`; snapshot creation must continue to use that same
            # read-only key after the verification transition.
            or fields.get("deploy_key_state") not in {"active", "verified"}
        ):
            raise ValueError("WorkspaceGitBinding deploy key 无效")
        return cls(
            workspace_id=_uuid(fields.get("workspace_id"), "workspace_id"),
            project_id=_uuid(fields.get("project_id"), "project_id"),
            repository_id=_uuid(fields.get("code_repository_id"), "repository_id"),
            https_clone_url=url,
            ssh_clone_url=ssh_url,
            snapshot_private_key_secret_ref=snapshot_ref,
        )


class WorkspaceGitBindingRepository:
    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def prepare_snapshot_delegation(self, *, operation_id: str, workspace_id: str, project_id: str,
        repository_id: str, commit_sha: str, user_id: int, now: int) -> int:
        if type(user_id) is not int or user_id < 1 or type(now) is not int or now < 1:
            raise ValueError('snapshot delegation identity is invalid')
        with self.__data.transaction() as transaction:
            workspace = transaction.repository('Workspace').get(key=RecordKey(_uuid(workspace_id, 'workspace_id')))
            operations = transaction.repository('WorkspaceOperation')
            operation = operations.get(key=RecordKey(_uuid(operation_id, 'operation_id')))
            if workspace is None or operation is None:
                raise ValueError('snapshot delegation facts are unavailable')
            wf, of = workspace.fields, operation.fields
            if wf['owner_user_id'] != user_id or wf['project_id'] != project_id or wf['deleted_at'] is not None or of['workspace_id'] != workspace_id or of['actor_user_id'] != user_id or of['kind'] != 'submit_training' or of['state'] not in {'pending', 'running'}:
                raise PermissionError('snapshot delegation scope differs')
            request, result = of['request_json'], of['result_json']
            if type(request) is not dict or type(result) is not dict or (request.get('project_id'), request.get('repository_id'), request.get('commit_sha')) != (project_id, repository_id, commit_sha):
                raise ValueError('snapshot delegation intent differs')
            expires_at = result.get('snapshot_delegation_expires_at')
            if expires_at is not None:
                if type(expires_at) is not int or not now < expires_at <= now + 300:
                    raise ValueError('snapshot delegation has expired or changed')
                return expires_at
            expires_at = now + 300
            updated = operations.update(operation.key, UpdateRecord({'result_json': {**result, 'snapshot_delegation_expires_at': expires_at}}), expected_version=operation.version)
            if type(updated) is not RecordDTO or updated.fields['result_json'].get('snapshot_delegation_expires_at') != expires_at:
                raise ValueError('snapshot delegation checkpoint is invalid')
            return expires_at

    def get_active(
        self,
        *,
        workspace_id: object,
        project_id: object,
        repository_id: object,
    ) -> WorkspaceGitBindingRecord | None:
        identities = (
            _uuid(workspace_id, "workspace_id"),
            _uuid(project_id, "project_id"),
            _uuid(repository_id, "repository_id"),
        )
        page = self.__data.repository("WorkspaceGitBinding").list(DataQuery(
            filters=(
                DataFilter("workspace_id", "eq", identities[0]),
                DataFilter("project_id", "eq", identities[1]),
                DataFilter("code_repository_id", "eq", identities[2]),
                DataFilter("state", "eq", "active"),
            ),
            ordering=(DataSort("id"),),
            page=1,
            page_size=1,
        ))
        if type(page) is not PageDTO or page.total not in {0, 1} or len(page.records) != page.total:
            raise ValueError("WorkspaceGitBinding 查询响应无效")
        return WorkspaceGitBindingRecord.from_dto(page.records[0]) if page.records else None

    def get_active_for_workspace(
        self,
        *,
        workspace_id: object,
        project_id: object,
    ) -> WorkspaceGitBindingRecord | None:
        normalized_workspace_id = _uuid(workspace_id, "workspace_id")
        normalized_project_id = _uuid(project_id, "project_id")
        page = self.__data.repository("WorkspaceGitBinding").list(DataQuery(
            filters=(
                DataFilter("workspace_id", "eq", normalized_workspace_id),
                DataFilter("project_id", "eq", normalized_project_id),
                DataFilter("state", "eq", "active"),
            ),
            ordering=(DataSort("id"),),
            page=1,
            page_size=1,
        ))
        if type(page) is not PageDTO or page.total not in {0, 1} or len(page.records) != page.total:
            raise ValueError("WorkspaceGitBinding 查询响应无效")
        return WorkspaceGitBindingRecord.from_dto(page.records[0]) if page.records else None


__all__ = ("WorkspaceGitBindingRecord", "WorkspaceGitBindingRepository")
