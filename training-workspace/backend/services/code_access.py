from __future__ import annotations

from ..exceptions import WorkspaceForbidden, WorkspaceProtocolError


class ProjectCodeAccessDenied(WorkspaceForbidden):
    """Authenticated Core access projection denies editing a specific membership version."""

    def __init__(self, membership_version: int):
        super().__init__('project code editing is not permitted')
        self.membership_version = membership_version


def require_code_access(plugin, project_id: str, user_id: int) -> int:
    result = plugin.call_plugin_api('training-core', 'training.project.code_access', {'project_id': project_id, 'user_id': user_id})
    if (type(result) is not dict or set(result) != {'project_id', 'user_id', 'can_edit', 'membership_version'}
            or result['project_id'] != project_id or type(result['user_id']) is not int or result['user_id'] != user_id
            or type(result['can_edit']) is not bool or type(result['membership_version']) is not int
            or not 1 <= result['membership_version'] < 2**63):
        raise WorkspaceProtocolError('project code access response is invalid')
    if not result['can_edit']:
        raise ProjectCodeAccessDenied(result['membership_version'])
    return result['membership_version']
