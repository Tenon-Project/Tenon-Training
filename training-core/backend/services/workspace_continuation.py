"""工作区续作（continuation）调用的跨插件权限与成员一致性校验。"""
from __future__ import annotations

from src.plugin_sdk.data import RecordKey
from src.plugin_sdk.errors import PluginConflictError, PluginPermissionError, PluginUnavailableError, PluginValidationError
from src.plugin_sdk.runtime import get_actor_user_id, get_caller_plugin_id, get_invocation_delegation_id, get_invocation_project_ids
from src.plugin_sdk.system.users import UserPermissionCheckResponse

from .. import _require_plugin
from ..dtos import ActorContext
from ..exceptions import TrainingCoreError
from ..managed_repository_contracts import canonical_id
from .managed_repository_access import authorize
from .scm_membership import ScmMembershipQuery, _membership_snapshot


def require_workspace_continuation(actor: ActorContext, project_id: str, *, write: bool) -> None:
    """校验 training-workspace 续作调用方的身份、项目归属与成员权限。

    Args:
        actor: 操作者上下文（须为受信真实用户）。
        project_id: 目标项目 id。
        write: 是否为写操作（写操作要求 admin/write 角色）。

    Raises:
        PluginPermissionError: 调用方非 training-workspace、身份不受信、
            非项目成员或角色不足时抛出。
        PluginConflictError: 项目成员版本与查询快照不一致时抛出。
        PluginValidationError / PluginUnavailableError: 内部错误按状态码映射抛出。
    """
    if get_caller_plugin_id() != 'training-workspace':
        return
    project_id = canonical_id(project_id)
    trusted_user = get_actor_user_id(default=None)
    delegation = get_invocation_delegation_id()
    if type(actor) is not ActorContext or actor._is_service or actor.is_superuser or type(trusted_user) is not int or trusted_user != actor.user_id or project_id not in get_invocation_project_ids() or type(delegation) is not str or not delegation:
        raise PluginPermissionError('training.workspace_continuation_forbidden')
    plugin = _require_plugin()
    try:
        authorize(plugin, actor, project_id, manage=False)
        member = _membership_snapshot(ScmMembershipQuery(project_id, actor.user_id), managed=False)
        project = plugin.ctx.data.repository('Project').get(key=RecordKey(project_id), select=('archived', 'membership_version'))
        if project is None or project.fields['archived'] is not False:
            raise PluginPermissionError('training.workspace_continuation_forbidden')
        if project.fields['membership_version'] != member['membership_version']:
            raise PluginConflictError('training.workspace_continuation_changed')
        if member['desired_role'] not in ({'admin', 'write'} if write else {'admin', 'write', 'read'}):
            raise PluginPermissionError('training.workspace_continuation_forbidden')
        if write:
            checked = plugin.ctx.users.check_permission(user_id=actor.user_id, permissions=('plugin.training-core.job.submit',))
            if type(checked) is not UserPermissionCheckResponse or checked.allowed is not True:
                raise PluginPermissionError('training.workspace_continuation_forbidden')
    except TrainingCoreError as error:
        exception_type = PluginPermissionError if error.http_status in {401, 403, 404} else PluginUnavailableError if error.http_status >= 500 else PluginValidationError
        raise exception_type(error.code, code=error.code) from error
