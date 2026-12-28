"""编辑器代码仓库绑定服务。

代表 training-core 侧下发的「编辑器仓库绑定」协议：校验绑定文档的字段形状、
项目与用户归属、仓库 URL 协议约束，并在委托调用被拒绝时映射为工作区侧异常。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import UUID

from src.plugin_sdk.errors import PluginError

from ..exceptions import WorkspaceRepositorySelectionRequired, WorkspaceRepositoryUnavailable, WorkspaceDependencyUnavailable, WorkspaceForbidden, WorkspaceProtocolError
from .external_url import is_portable_e2e_git_http_enabled, is_https_or_loopback_http


def _uuid(value: object) -> str:
    """校验标识是规范的 UUID 字符串，否则抛出工作区协议错误。"""
    try:
        if type(value) is not str or str(UUID(value)) != value:
            raise ValueError
    except (ValueError, TypeError, AttributeError) as error:
        raise WorkspaceProtocolError('editor repository identity is invalid') from error
    return value


@dataclass(frozen=True)
class EditorRepository:
    """编辑器可访问的代码仓库绑定，字段来自 training-core 的绑定协议文档。"""

    # 绑定所属项目标识（UUID 字符串）。
    project_id: str
    # 代码仓库标识（UUID 字符串）。
    repository_id: str
    # 绑定最终用户 ID。
    user_id: int
    # 成员关系版本号，用于识别成员资格变更后的陈旧绑定。
    membership_version: int
    # 仓库名称，需符合 [A-Za-z0-9][A-Za-z0-9._-]{0,99} 形态。
    name: str
    # SSH 克隆地址，主机用户必须为 git。
    url: str
    # 仓库 Web 浏览地址，须为 HTTPS 或受控回环 HTTP。
    web_url: str
    # 默认分支名。
    default_branch: str

    @classmethod
    def parse(
        cls,
        value: object,
        *,
        project_id: str,
        user_id: int,
        repository_id: str | None = None,
        allow_portable_e2e_git_http: bool = False,
    ) -> 'EditorRepository':
        """把 training-core 返回的绑定文档解析为类型化对象。

        Args:
            value: 待解析的绑定文档，字段集合必须与协议完全一致。
            project_id: 期望的项目标识，用于拒绝跨项目绑定。
            user_id: 期望的最终用户 ID，用于拒绝跨用户绑定。
            repository_id: 可选的指定仓库标识；给定时要求文档与之完全一致。
            allow_portable_e2e_git_http: 是否放宽 Web 地址的回环 HTTP 限制，
                仅用于本机端到端验收。

        Returns:
            校验通过的编辑器仓库绑定对象。

        Raises:
            WorkspaceProtocolError: 字段集合、归属、版本、名称、引用长度、
                端口或 URL 协议约束不满足时抛出。
        """
        fields = {'project_id', 'repository_id', 'user_id', 'membership_version', 'name', 'url', 'web_url', 'default_branch'}
        if type(value) is not dict or set(value) != fields or value['project_id'] != project_id or value['user_id'] != user_id:
            raise WorkspaceProtocolError('editor repository scope is invalid')
        _uuid(value['project_id']); _uuid(value['repository_id'])
        if repository_id is not None and value['repository_id'] != repository_id:
            raise WorkspaceProtocolError('editor repository selection differs')
        if any(type(value[key]) is not int or not 1 <= value[key] < 2**63 for key in ('user_id', 'membership_version')):
            raise WorkspaceProtocolError('editor repository version is invalid')
        if type(value['name']) is not str or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}', value['name']) is None:
            raise WorkspaceProtocolError('editor repository name is invalid')
        for key in ('url', 'web_url', 'default_branch'):
            if type(value[key]) is not str or not 1 <= len(value[key]) <= (255 if key == 'default_branch' else 500) or any(ord(char) < 32 or ord(char) == 127 for char in value[key]):
                raise WorkspaceProtocolError('editor repository reference is invalid')
        clone, web = urlsplit(value['url']), urlsplit(value['web_url'])
        try:
            _ = (clone.port, web.port)
        except ValueError as error:
            raise WorkspaceProtocolError('editor repository port is invalid') from error
        if clone.scheme != 'ssh' or clone.username != 'git' or not clone.hostname or clone.password is not None or clone.query or clone.fragment or not clone.path.startswith('/') or not is_https_or_loopback_http(web, allow_portable_e2e_git_http=allow_portable_e2e_git_http) or web.username is not None or web.password is not None or web.query or web.fragment:
            raise WorkspaceProtocolError('editor repository URLs are invalid')
        return cls(**value)


def resolve_editor_repository(plugin, project_id: str, user_id: int, repository_id: str | None = None) -> EditorRepository:
    """经委托调用向 training-core 取回编辑器仓库绑定并校验。

    Args:
        plugin: 插件宿主对象，用于申请委托租约并发起跨插件 API 调用。
        project_id: 目标项目标识。
        user_id: 绑定所属最终用户 ID。
        repository_id: 可选的指定仓库标识；为 None 时由 training-core 按默认策略选择。

    Returns:
        校验通过的编辑器仓库绑定对象。

    Raises:
        WorkspaceProtocolError: 项目、用户或仓库标识不是合法 UUID 时抛出。
        WorkspaceForbidden: 用户标识非法，或被 training-core 以越权、权限不足拒绝时抛出。
        WorkspaceRepositorySelectionRequired: training-core 要求先选择仓库时抛出。
        WorkspaceRepositoryUnavailable: training-core 报告仓库不存在时抛出。
        WorkspaceDependencyUnavailable: training-core 不可用或返回其它错误时抛出。
    """
    _uuid(project_id)
    if repository_id is not None:
        _uuid(repository_id)
    if type(user_id) is not int or not 1 <= user_id < 2**63:
        raise WorkspaceForbidden('editor repository user is invalid')
    purpose = f'workspace-editor-repository:{project_id}:{user_id}'
    payload = {'project_id': project_id, **({'repository_id': repository_id} if repository_id is not None else {})}
    try:
        lease = plugin.host_issue_invocation_delegation(caller_plugin_id='training-workspace', target_plugin_id='training-core',
            api_name='training.code_repository.editor_binding', final_user_id=user_id, project_ids=(project_id,),
            purpose=purpose, expires_at=int(time.time()) + 300)
        response = plugin.call_plugin_api_delegated('training-core', 'training.code_repository.editor_binding', lease.reference, purpose, payload)
    except PluginError as error:
        if error.code in {'training.idor', 'training.forbidden', 'PLUGIN_PERMISSION_DENIED'}:
            raise WorkspaceForbidden('editor repository access denied') from error
        if error.code == 'training.repository.selection_required':
            raise WorkspaceRepositorySelectionRequired() from error
        if error.code == 'training.repository.editor_repository_not_found':
            raise WorkspaceRepositoryUnavailable() from error
        raise WorkspaceDependencyUnavailable('editor repository is unavailable') from error
    # 开关只放宽 Git web URL 的 loopback http 高端口（本机 Docker 验收）；
    # 在此读取而非 parse 内直读，保留 parse 的纯函数语义便于测试与复用。
    return EditorRepository.parse(
        response,
        project_id=project_id,
        user_id=user_id,
        repository_id=repository_id,
        allow_portable_e2e_git_http=is_portable_e2e_git_http_enabled(plugin),
    )
