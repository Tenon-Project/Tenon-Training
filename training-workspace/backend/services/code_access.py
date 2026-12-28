"""工作区侧的项目代码访问校验，依赖 training-core 的权限投影结果。"""

from __future__ import annotations

from ..exceptions import WorkspaceForbidden, WorkspaceProtocolError


class ProjectCodeAccessDenied(WorkspaceForbidden):
    """当前用户被 Core 代码访问投影判定为不可编辑该成员版本号。"""

    def __init__(self, membership_version: int):
        """记录触发拒绝的成员版本号，便于上层给出精确提示。"""
        super().__init__('project code editing is not permitted')
        self.membership_version = membership_version


def require_code_access(plugin, project_id: str, user_id: int) -> int:
    """向 training-core 查询代码访问权，无权限时抛出拒绝异常。

    Args:
        plugin: 已加载的插件宿主句柄，用于调用 plugin_api。
        project_id: 目标项目标识。
        user_id: 目标用户标识。

    Returns:
        Core 返回的成员版本号，供后续乐观并发校验使用。

    Raises:
        WorkspaceProtocolError: Core 返回结构或取值不合契约时抛出。
        ProjectCodeAccessDenied: 用户不具备该项目代码编辑权时抛出。
    """
    result = plugin.call_plugin_api('training-core', 'training.project.code_access', {'project_id': project_id, 'user_id': user_id})
    if (type(result) is not dict or set(result) != {'project_id', 'user_id', 'can_edit', 'membership_version'}
            or result['project_id'] != project_id or type(result['user_id']) is not int or result['user_id'] != user_id
            or type(result['can_edit']) is not bool or type(result['membership_version']) is not int
            or not 1 <= result['membership_version'] < 2**63):
        raise WorkspaceProtocolError('project code access response is invalid')
    if not result['can_edit']:
        raise ProjectCodeAccessDenied(result['membership_version'])
    return result['membership_version']
