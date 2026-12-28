"""工作区 Git 绑定仓储：查询活跃绑定并为训练提交签发快照委托窗口。"""
from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from src.plugin_sdk.data import DataClient, DataFilter, DataQuery, DataSort, PageDTO, RecordDTO, RecordKey, UpdateRecord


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
class WorkspaceGitBindingRecord:
    """一条活跃的工作区 Git 绑定，含克隆地址与快照私钥引用。"""

    workspace_id: str
    project_id: str
    repository_id: str
    https_clone_url: str
    ssh_clone_url: str
    snapshot_private_key_secret_ref: str

    @classmethod
    def from_dto(cls, value: object) -> "WorkspaceGitBindingRecord":
        """从记录 DTO 构造绑定，校验状态、克隆地址与部署密钥形态。

        Args:
            value: WorkspaceGitBinding 仓储返回的记录 DTO。

        Returns:
            冻结的绑定记录。

        Raises:
            ValueError: 响应类型不符、含关联数据、状态非 active、
                地址或密钥引用形态非法时抛出。
        """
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
            # 运行时启动会校验活跃密钥并把绑定推进到 verified；
            # 快照创建在验证迁移之后仍须继续使用同一把只读密钥。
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
    """工作区 Git 绑定仓储，提供绑定查询与快照委托窗口签发。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """绑定数据客户端，类型不符立即拒绝。"""
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def prepare_snapshot_delegation(self, *, operation_id: str, workspace_id: str, project_id: str,
        repository_id: str, commit_sha: str, user_id: int, now: int) -> int:
        """为进行中的训练提交操作签发或复用快照委托过期时刻。

        Args:
            operation_id: 训练提交操作标识。
            workspace_id: 目标工作区标识。
            project_id: 目标项目标识。
            repository_id: 代码仓库标识。
            commit_sha: 期望检出的提交摘要。
            user_id: 发起用户标识。
            now: 当前 Unix 时间戳秒。

        Returns:
            快照委托的过期时刻（Unix 秒），新签发时为 now + 300。

        Raises:
            ValueError: 身份标识非法、事实缺失、意图不一致或委托已过期时抛出。
            PermissionError: 工作区归属或操作范围与入参不符时抛出。
        """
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
        """按工作区、项目与仓库三元组查询唯一活跃绑定。

        Args:
            workspace_id: 工作区标识。
            project_id: 项目标识。
            repository_id: 代码仓库标识。

        Returns:
            活跃绑定记录；不存在时返回 None。

        Raises:
            ValueError: 标识非法或分页响应形态不合契约时抛出。
        """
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
        """按工作区与项目查询唯一活跃绑定，不限定具体仓库。

        Args:
            workspace_id: 工作区标识。
            project_id: 项目标识。

        Returns:
            活跃绑定记录；不存在时返回 None。

        Raises:
            ValueError: 标识非法或分页响应形态不合契约时抛出。
        """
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
