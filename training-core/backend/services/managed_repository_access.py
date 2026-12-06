from __future__ import annotations

from src.plugin_sdk.runtime import get_actor_user_id, get_invocation_project_ids
from src.plugin_sdk.system.users import CurrentUserProfile, UserAccountStatusResponse, UserPermissionCheckResponse

from ..dtos import ActorContext
from ..exceptions import IDORError, NotFound, UpstreamUnavailable
from ..managed_repository_contracts import canonical_id, positive
from ..repositories.project_access import ProjectAccessRepository
from ..repositories.project_authorization import ProjectAuthorizationRepository


def authorize(plugin, actor: ActorContext, project_id: str, *, manage: bool) -> bool:
    canonical_id(project_id)
    if type(actor) is not ActorContext or actor._is_service:
        raise IDORError()
    positive(actor.user_id)
    if get_actor_user_id(default=None) != actor.user_id:
        raise IDORError()
    scope = get_invocation_project_ids()
    if scope and project_id not in scope:
        raise IDORError()
    projects = ProjectAccessRepository(plugin.ctx.data)
    if not projects.exists(project_id):
        raise NotFound(code='training.repository.project_not_found')
    try:
        account = plugin.ctx.users.get_account_status(user_id=actor.user_id)
        permission = plugin.ctx.users.check_permission(user_id=actor.user_id,
            permissions=('plugin.training-core.project.admin' if manage else 'plugin.training-core.project.read',))
    except Exception as error:
        raise UpstreamUnavailable(code='training.repository.authorization_unavailable') from error
    if type(account) is not UserAccountStatusResponse or account.user_id != actor.user_id or account.is_active is not True or type(permission) is not UserPermissionCheckResponse or permission.allowed is not True:
        raise IDORError()
    allowed = ProjectAuthorizationRepository(plugin.ctx.data).is_admin(project_id, user_id=actor.user_id) if manage else projects.is_member(project_id, user_id=actor.user_id)
    if allowed:
        return False
    try:
        profile = plugin.ctx.users.get_current_profile()
    except Exception as error:
        raise UpstreamUnavailable(code='training.repository.authorization_unavailable') from error
    if type(profile) is not CurrentUserProfile or profile.user_id != actor.user_id or profile.is_superuser is not True:
        raise IDORError()
    return True
