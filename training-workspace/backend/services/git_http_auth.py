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

    # 最终用户 ID。
    user_id: int
    # 所属项目标识；未绑定项目时为空串。
    project_id: str = ""
    # 命中的代码仓库标识；未绑定仓库时为空串。
    repository_id: str = ""


def workspace_password(authorization: str) -> str | None:
    """识别专用 Basic credential；其他 Git 原生认证方式保留原语义。

    Args:
        authorization: HTTP 请求的 Authorization 头原文。

    Returns:
        命中专用用户名时返回解密出的密码；不属于专用凭据形态时返回 None，
        交由 Git 原生认证流程处理。

    Raises:
        PermissionError: 专用凭据的 Base64 解码失败、缺少密码段或头长度越界时抛出。
    """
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
        """注入授权记录查询与仓库授权等回调依赖。

        Args:
            get_grant: 按凭据摘要查询能力授权记录的回调。
            resolve_capability: 由授权记录解析出能力标识的回调。
            check_active: 校验授权与能力仍然有效的回调。
            repositories: 列出授权可访问仓库绑定的回调。
            authorize_repository: 对具体仓库与操作做最终授权的回调。
            now: 返回当前 Unix 时间秒的可调用对象。
        """
        self._get_grant = get_grant
        self._resolve_capability = resolve_capability
        self._check_active = check_active
        self._repositories = repositories
        self._authorize_repository = authorize_repository
        self._now = now

    def authenticate(self, password: str, *, authority: str, uri: str, method: str,
                     lfs_metadata_operation: str | None = None) -> GitHttpIdentity:
        """仅在所有服务端边界通过时返回经过验证的身份。

        Args:
            password: 客户端提交的凭据密码段。
            authority: 请求的 Host 权威部分。
            uri: 请求的路径与查询部分。
            method: HTTP 方法。
            lfs_metadata_operation: 可选的 LFS 控制面操作名。

        Returns:
            经验证的用户身份，含用户、项目与仓库标识。

        Raises:
            PermissionError: 凭据无效或过期、仓库作用域非法、仓库不可用或
                仓库身份无效时抛出。
        """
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
