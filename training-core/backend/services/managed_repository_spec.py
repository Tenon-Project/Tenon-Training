"""托管代码仓库开通规格：供 training-workspace 续作时核对当前事实。"""
from __future__ import annotations

from src.plugin_sdk.runtime import get_actor_user_id, get_invocation_project_ids

from .. import _require_plugin
from ..dtos import ActorContext
from ..exceptions import Conflict, IDORError, NotFound, ValidationError
from ..managed_repository_contracts import canonical_id, positive
from ..repositories.managed_repositories import ManagedRepositoryRepository
from .managed_repository_access import authorize
from .scm_membership import project_scm_policy
from ._auth import caller_required


@caller_required('training-workspace')
def provisioning_spec(payload: object) -> dict[str, object]:
    """返回开通操作当前的事实规格，供 workspace 续作核对。

    仅 training-workspace 可调；操作必须仍在 running/syncing 且
    generation/claim_version 未变，执行用户须为项目管理员（或全局
    超管旁路）。返回前后各做一次事实复核，防 TOCTOU。

    Args:
        payload: 含 ``operation_id`` / ``generation`` / ``claim_version``。

    Returns:
        开通规格字典（含成员策略与远端状态）。

    Raises:
        ValidationError / NotFound / IDORError / Conflict: 校验失败。
    """
    if type(payload) is not dict or set(payload) != {'operation_id', 'generation', 'claim_version'}:
        raise ValidationError(code='training.repository.invalid_fields')
    operation_id = canonical_id(payload['operation_id'])
    generation, version = positive(payload['generation']), positive(payload['claim_version'])
    plugin = _require_plugin()
    record = ManagedRepositoryRepository(plugin.ctx.data).get(operation_id)
    if record is None:
        raise NotFound(code='training.repository.operation_not_found')
    if record.project_id not in get_invocation_project_ids() or get_actor_user_id(default=None) != record.execution_user_id:
        raise IDORError()
    if record.generation != generation or record.version != version or record.state not in {'running', 'syncing'}:
        raise Conflict(code='training.repository.operation_changed')
    global_admin = authorize(plugin, ActorContext(user_id=record.execution_user_id, username='', is_superuser=False), record.project_id, manage=True)
    policy = project_scm_policy(record.project_id)
    roles = {item['user_id']: item['role'] for item in policy['members']}
    if not global_admin and roles.get(record.execution_user_id) != 'admin':
        raise IDORError()
    latest = ManagedRepositoryRepository(plugin.ctx.data).get(operation_id)
    if latest is None or latest.version != version or latest.generation != generation:
        raise Conflict(code='training.repository.operation_changed')
    return {'operation_id': record.id, 'generation': record.generation, 'claim_version': record.version,
        'project_id': record.project_id, 'repository_id': record.repository_id, 'repository_name': record.name,
        'description': record.description, 'project_display_name': policy['project_name'][:100], 'default_branch': 'main',
        'actor_user_id': record.execution_user_id, 'membership_version': policy['membership_version'],
        'members': policy['members'], 'has_remote': record.remote is not None}


def api_provisioning_spec(payload: object) -> dict[str, object]:
    """API 入口：把插件公开异常映射为 SDK 错误类型后重抛。"""
    from src.plugin_sdk.errors import PluginConflictError, PluginNotFoundError, PluginPermissionError, PluginUnavailableError, PluginValidationError
    from ..exceptions import TrainingCoreError

    try:
        return provisioning_spec(payload)
    except TrainingCoreError as error:
        exception_type = PluginPermissionError if error.http_status in {401, 403} else PluginConflictError if error.http_status == 409 else PluginNotFoundError if error.http_status == 404 else PluginUnavailableError if error.http_status >= 500 else PluginValidationError
        raise exception_type(error.code, code=error.code) from error
