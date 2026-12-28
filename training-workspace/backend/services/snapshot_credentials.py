"""代码快照凭据服务：把工作区只读部署密钥短期委托给快照拥有者。"""
from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit

from src.plugin_sdk.time import ensure_aware_datetime
from src.plugin_sdk.secret_delegation import SecretDelegationLease

from ..dtos import ActorContext
from ..exceptions import WorkspaceProtocolError, WorkspaceValidationError, WorkspaceForbidden
from ..repositories import WorkspaceGitBindingRepository
from .storage_accounting import WorkspaceStorageAccountingService


_REQUEST_FIELDS = frozenset({
    "operation_id",
    "workspace_id",
    "project_id",
    "repository_id",
    "commit_sha",
})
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


class WorkspaceSnapshotCredentialService:
    """把 Workspace 只读 SSH deploy key 短期委托给快照拥有者。"""

    def __init__(
        self,
        repository: WorkspaceGitBindingRepository,
        *,
        issue_delegation: Callable[..., object],
        create_snapshot: Callable[..., object],
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        storage_accounting: WorkspaceStorageAccountingService | None = None,
        require_code_access: Callable[[str, int], int] | None = None,
    ) -> None:
        """注入仓储、委托签发、快照创建与时钟等依赖。

        Args:
            repository: Git 绑定仓储。
            issue_delegation: 签发密钥委托租约的回调。
            create_snapshot: 创建代码快照的回调。
            clock: 返回当前时间的可调用对象，默认取 UTC 当前时间。
            storage_accounting: 可选的存储计量服务，用于校验卷可写。
            require_code_access: 可选的代码访问校验回调。

        Raises:
            TypeError: 必需回调不可调用，或仓储、存储计量服务类型不符时抛出。
        """
        callbacks = (
            issue_delegation,
            create_snapshot,
            clock,
        )
        if any(not callable(callback) for callback in callbacks):
            raise TypeError("snapshot credential callbacks must be callable")
        if type(repository) is not WorkspaceGitBindingRepository:
            raise TypeError("repository must be WorkspaceGitBindingRepository")
        self._repository = repository
        self._issue_delegation = issue_delegation
        self._create_snapshot = create_snapshot
        self._clock = clock
        if (
            storage_accounting is not None
            and type(storage_accounting) is not WorkspaceStorageAccountingService
        ):
            raise TypeError(
                "storage_accounting must be WorkspaceStorageAccountingService"
            )
        self._storage_accounting = storage_accounting
        self._require_code_access = require_code_access

    def create(
        self,
        actor: ActorContext,
        value: object,
    ) -> object:
        """为指定提交创建代码快照，并携带短期只读凭据委托。

        Args:
            actor: 操作者上下文，必须是已认证的普通用户。
            value: 快照请求，须含 operation_id、workspace_id、project_id、
                repository_id 与 commit_sha。

        Returns:
            快照创建回调的返回结果。

        Raises:
            WorkspaceValidationError: 操作者身份或请求字段、commit_sha 非法时抛出。
            WorkspaceProtocolError: Git 绑定不可用、代码访问或存储计量事实缺失、
                SecretRef 形态非法或委托回执作用域不符时抛出。
            WorkspaceForbidden: 快照委托访问被拒时抛出。
        """
        if type(actor) is not ActorContext or actor.is_anonymous or actor.is_superuser or type(actor.user_id) is not int:
            raise WorkspaceValidationError("snapshot actor is invalid")
        if type(value) is not dict or set(value) != _REQUEST_FIELDS:
            raise WorkspaceValidationError("snapshot request fields are invalid")
        request = dict(value)
        for field in (
            "operation_id",
            "workspace_id",
            "project_id",
            "repository_id",
        ):
            request[field] = _uuid(request[field], field)
        commit = request["commit_sha"]
        if not isinstance(commit, str) or not re.fullmatch(
            r"(?:[0-9a-f]{40}|[0-9a-f]{64})",
            commit,
        ):
            raise WorkspaceValidationError("commit_sha is invalid")

        binding = self._repository.get_active(
            workspace_id=request["workspace_id"],
            project_id=request["project_id"],
            repository_id=request["repository_id"],
        )
        if binding is None:
            raise WorkspaceProtocolError("workspace Git binding is unavailable")
        if self._require_code_access is None or not callable(self._require_code_access):
            raise WorkspaceProtocolError('snapshot code access is unavailable')
        access_version = self._require_code_access(request['project_id'], actor.user_id)
        if type(access_version) is not int or access_version < 1:
            raise WorkspaceProtocolError('snapshot code access is invalid')
        if self._storage_accounting is not None:
            facts = self._storage_accounting.volume_facts(
                workspace_id=request["workspace_id"],
                project_id=request["project_id"],
            )
            if facts is None or facts.owner_user_id != actor.user_id:
                raise WorkspaceProtocolError(
                    "workspace storage accounting facts are unavailable"
                )
            self._storage_accounting.assert_writable(
                facts,
                actor=actor.to_plugin_payload(),
                facts_loader=lambda: self._storage_accounting.volume_facts(
                    workspace_id=request["workspace_id"],
                    project_id=request["project_id"],
                ),
            )
        now = self._clock()
        now = ensure_aware_datetime(now)
        try:
            expires_at = self._repository.prepare_snapshot_delegation(operation_id=request['operation_id'],
                workspace_id=request['workspace_id'], project_id=request['project_id'], repository_id=request['repository_id'],
                commit_sha=commit, user_id=actor.user_id, now=int(now.timestamp()))
        except PermissionError as error:
            raise WorkspaceForbidden('snapshot delegation access denied') from error
        except (ValueError, TypeError) as error:
            raise WorkspaceProtocolError('snapshot delegation intent is unavailable') from error
        parsed_ref = urlsplit(binding.snapshot_private_key_secret_ref)
        parts = tuple(unquote(part) for part in parsed_ref.path.split("/") if part)
        if (
            parsed_ref.scheme != "plugin-secret"
            or parsed_ref.netloc != "training-workspace"
            or parsed_ref.query or parsed_ref.fragment
            or len(parts) != 2 or parts[0] != 'workspace-git'
            or re.fullmatch(re.escape(request['workspace_id']) + r'(?:-[1-9][0-9]*)?-snapshot', parts[1]) is None
        ):
            raise WorkspaceProtocolError("snapshot deploy key SecretRef is invalid")
        source_key = f'workspace-snapshot-{request["operation_id"]}'
        delegated = self._issue_delegation(
            target_plugin_id="training-core",
            source_namespace="workspace-git",
            source_key=parts[1],
            target_namespace=f'project-{request["project_id"]}',
            target_key=source_key,
            purpose="git-source-archive",
            expires_at=int(expires_at),
            retain_source=True,
        )
        if type(delegated) is not SecretDelegationLease or (delegated.issuer_plugin_id, delegated.target_plugin_id, delegated.target_namespace, delegated.target_key, delegated.purpose, delegated.expires_at) != ('training-workspace', 'training-core', f'project-{request["project_id"]}', source_key, 'git-source-archive', int(expires_at)) or type(delegated.expires_at) is not int:
            raise WorkspaceProtocolError('snapshot Secret delegation scope is invalid')
        token = delegated.token
        if type(token) is not str or not token or len(token) > 8192:
            raise WorkspaceProtocolError("snapshot Secret delegation is invalid")
        return self._create_snapshot(
            actor.to_plugin_payload(),
            repository_id=request["repository_id"],
            ref=commit,
            credential_delegation=token,
            credential_delegation_key=source_key,
        )


__all__ = ["WorkspaceSnapshotCredentialService"]
