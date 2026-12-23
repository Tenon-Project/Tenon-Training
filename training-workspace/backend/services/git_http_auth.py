"""Workspace Git HTTPS 认证边界：仅验证代理子请求，绝不转发 Git 数据正文。"""

from __future__ import annotations

import base64
import binascii
import time
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from ..capability_contracts import secret_key
from ..repositories.capability import WorkspaceCapabilityGrantRecord
from .git_http_protocol import USERNAME, GitOperation, clone_target, git_operation, token_digest, verify_token


@dataclass(frozen=True, slots=True)
class GitHttpIdentity:
    """通过工作区权限验证、可由可信网关传递的用户身份。"""

    user_id: int
    project_id: str = ""
    repository_id: str = ""


def workspace_password(authorization: str) -> str | None:
    """识别专用 Basic credential；其他 Git 原生认证方式保留原语义。"""
    parts = authorization.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "basic":
        return None
    encoded = parts[1]
    try:
        decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
    except (UnicodeError, ValueError, binascii.Error):
        # 包含专用用户名标记的畸形 Basic 不能降级为普通 Git 凭据。
        if encoded.startswith("dGVub24td3M6"):
            raise PermissionError("Workspace Git credential is invalid") from None
        return None
    username, colon, password = decoded.partition(":")
    if username != USERNAME:
        return None
    if not colon or not password or len(authorization) > 1024:
        raise PermissionError("Workspace Git credential is invalid")
    return password


class WorkspaceGitHttpAuthenticator:
    """校验短期凭据、租约绑定、当前项目与每个 SCM 仓库的真实归属。"""

    def __init__(
        self,
        *,
        get_grant: Callable[[str], WorkspaceCapabilityGrantRecord | None],
        resolve_capability: Callable[[WorkspaceCapabilityGrantRecord], str],
        check_active: Callable[[WorkspaceCapabilityGrantRecord, str, str], None],
        repositories: Callable[[WorkspaceCapabilityGrantRecord], object],
        authorize_repository: Callable[[WorkspaceCapabilityGrantRecord, str, GitOperation], None],
        now: Callable[[], int] = lambda: int(time.time()),
    ) -> None:
        self._get_grant = get_grant
        self._resolve_capability = resolve_capability
        self._check_active = check_active
        self._repositories = repositories
        self._authorize_repository = authorize_repository
        self._now = now

    def authenticate(self, password: str, *, authority: str, uri: str, method: str,
                     lfs_metadata_operation: str | None = None) -> GitHttpIdentity:
        """仅在所有服务端边界通过时返回经过验证的身份。"""
        now = self._now()
        operation = git_operation(authority, uri, method, lfs_metadata_operation=lfs_metadata_operation)
        grant = self._get_grant(token_digest(password, now))
        if grant is None or not grant.secret_ref.endswith("-active") or grant.expires_at.timestamp() <= now:
            raise PermissionError("Workspace Git credential is invalid")
        secret_key(grant.secret_ref)
        capability = self._resolve_capability(grant)
        verify_token(password, capability, operation.target, now)
        self._check_active(grant, capability, operation.scope)
        repositories = self._repositories(grant)
        if type(repositories) is not list or len(repositories) > 10_000:
            raise PermissionError("Workspace Git repository is unavailable")
        matching: list[str] = []
        for binding in repositories:
            if type(binding) is not dict or binding.get("project_id") != grant.project_id or binding.get("owner_plugin_id") != "training-workspace":
                raise PermissionError("Workspace Git repository scope is invalid")
            if binding.get("state") != "active":
                continue
            url = binding.get("https_clone_url")
            if not isinstance(url, str) or not url.startswith("https://"):
                continue
            if clone_target(url) == operation.target:
                repository_id = binding.get("code_repository_id")
                if type(repository_id) is not str or str(UUID(repository_id)) != repository_id:
                    raise PermissionError("Workspace Git repository identity is invalid")
                matching.append(repository_id)
        if len(matching) != 1:
            raise PermissionError("Workspace Git repository is unavailable")
        self._authorize_repository(grant, matching[0], operation)
        # 鉴权和仓库调用期间停止、撤销或换代，必须在最终返回身份前再次检查。
        self._check_active(grant, capability, operation.scope)
        return GitHttpIdentity(grant.user_id, grant.project_id, matching[0])
