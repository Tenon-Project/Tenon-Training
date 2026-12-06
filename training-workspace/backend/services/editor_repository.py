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
    try:
        if type(value) is not str or str(UUID(value)) != value:
            raise ValueError
    except (ValueError, TypeError, AttributeError) as error:
        raise WorkspaceProtocolError('editor repository identity is invalid') from error
    return value


@dataclass(frozen=True)
class EditorRepository:
    project_id: str
    repository_id: str
    user_id: int
    membership_version: int
    name: str
    url: str
    web_url: str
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
