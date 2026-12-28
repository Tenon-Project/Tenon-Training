"""把 training-core 的项目成员变化同步到 SCM 原生成员与本地编辑权限。

只持久化身份不携带历史授权，任务执行时重读权威权限事实；对尚未绑定托管仓库
的项目按未绑定收敛，避免周期性对账把任务送进死信。
"""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.plugin_sdk.events import PluginEvent
from src.plugin_sdk.runtime import get_plugin

if TYPE_CHECKING:
    from .. import TrainingWorkspace
    from ..repositories.code_access import WorkspaceCodeAccess


TASK_TYPE = 'training_workspace.scm_membership'
PROJECT_TASK_TYPE = 'training_workspace.scm_project_membership'
RECONCILE_TASK_TYPE = 'training_workspace.scm_membership_reconcile'
_ROLES = {'owner', 'admin', 'developer', 'viewer'}
_EVENTS = {
    'training.project.deleted': {'project_id', 'name', 'approval_id', 'actor_user_id'},
    'training.project.member.added': {'project_id', 'user_id', 'role', 'previous_role', 'admin_user_id'},
    'training.project.member.role_changed': {'project_id', 'user_id', 'role', 'previous_role', 'admin_user_id'},
    'training.project.member.removed': {'project_id', 'user_id', 'admin_user_id'},
}


@dataclass(frozen=True, slots=True)
class ScmMembershipTask:
    """仅持久化身份、不携带历史授权角色的成员同步任务。"""

    # 目标项目标识。
    project_id: str
    # 待同步的成员用户 ID。
    user_id: int
    # 触发本次同步的操作者用户 ID。
    actor_user_id: int

    @classmethod
    def parse(cls, value: object) -> "ScmMembershipTask":
        """校验任务字段、规范项目标识与可信用户标识。

        Args:
            value: 待解析的任务字典，字段集合必须完全匹配。

        Returns:
            校验通过的任务对象。

        Raises:
            ValueError: 字段集合、项目标识或用户标识非法时抛出。
        """
        if type(value) is not dict or set(value) != {'project_id', 'user_id', 'actor_user_id'}:
            raise ValueError('SCM membership task fields are invalid')
        project_id = value['project_id']
        try:
            if type(project_id) is not str or str(uuid.UUID(project_id)) != project_id:
                raise ValueError
        except (TypeError, ValueError, AttributeError) as error:
            raise ValueError('SCM membership project is invalid') from error
        for key in ('user_id', 'actor_user_id'):
            if type(value[key]) is not int or not 1 <= value[key] < 2**63:
                raise ValueError('SCM membership user is invalid')
        return cls(project_id, value['user_id'], value['actor_user_id'])

    def payload(self) -> dict[str, object]:
        """生成可以重新读取权威权限事实的最小任务载荷。

        Returns:
            仅含 project_id、user_id 与 actor_user_id 的载荷字典。
        """
        return {'project_id': self.project_id, 'user_id': self.user_id, 'actor_user_id': self.actor_user_id}


def handle_membership_event(event: object) -> None:
    """校验 Core 成员与删除事件，仅按事件身份派发重读任务。

    Args:
        event: 待处理的插件事件，必须来自 training-core 且属于已登记的事件名。

    Raises:
        PermissionError: 事件来源或事件名不在可信集合内时抛出。
        ValueError: 事件字段集合、角色或删除事件字段非法时抛出。
    """
    if type(event) is not PluginEvent or event.source_plugin != 'training-core' or event.name not in _EVENTS:
        raise PermissionError('trusted project membership event is required')
    data = event.data
    if type(data) is not dict or set(data) != _EVENTS[event.name]:
        raise ValueError('project membership event fields are invalid')
    if 'role' in data and (type(data['role']) is not str or data['role'] not in _ROLES or data['previous_role'] is not None and (type(data['previous_role']) is not str or data['previous_role'] not in _ROLES)):
        raise ValueError('project membership event role is invalid')
    fingerprint = hashlib.sha256(json.dumps(event.to_dict(), sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    if event.name == 'training.project.deleted':
        if type(data['name']) is not str or type(data['approval_id']) is not str:
            raise ValueError('project deletion event fields are invalid')
        identity = ScmMembershipTask.parse({'project_id': data['project_id'], 'user_id': data['actor_user_id'], 'actor_user_id': data['actor_user_id']})
        enqueue_project_membership(get_plugin('training-workspace'), project_id=identity.project_id,
            actor_user_id=identity.actor_user_id, key=f'scm-project-deleted:{fingerprint}')
        return
    task = ScmMembershipTask.parse({'project_id': data['project_id'], 'user_id': data['user_id'], 'actor_user_id': data['admin_user_id']})
    get_plugin('training-workspace').host_enqueue_task(
        'default', TASK_TYPE, task.payload(), idempotency_key=f'scm-member-event:{fingerprint}',
    )


_UNBOUND_ERROR_TYPES = frozenset({'NotFound'})


def _unbound(error: Exception) -> bool:
    """判断错误是否表示「项目尚未绑定托管仓库」。

    跨插件调用会把源插件异常压成 `PluginExecutionError`，原始 `code` 丢失，
    但 `error_type` 保留了源类型名（training-core 用 `NotFound` 表示该状态）。
    同时兼容 provider 适配层的裸 LookupError；裸 KeyError 必须继续抛出——
    它是 provider 内部缺陷，当 unbound 会静默吞掉真实故障。

    Args:
        error: 跨插件调用或 provider 适配层抛出的异常。

    Returns:
        表示「项目尚未绑定托管仓库」时返回 True，其它情形返回 False。
    """
    if isinstance(error, KeyError):
        return False
    if isinstance(error, LookupError):
        return True
    try:
        error_type = error.error_type
    except AttributeError:
        error_type = ''
    if error_type in _UNBOUND_ERROR_TYPES:
        return True
    try:
        error_code = error.code
    except AttributeError:
        error_code = ''
    return error_code in {
        'training.not_found',
        'training.repository.project_not_found',
    }


def scm_membership_worker(plugin: TrainingWorkspace, payload: object) -> dict[str, object]:
    """同步当前成员角色，原生故障时仍独立处置本地编辑权限。

    Args:
        plugin: 插件宿主对象。
        payload: 成员同步任务载荷。

    Returns:
        含 status 的字典，取值为 unbound、ignored 或 queued。

    Raises:
        ValueError: 任务载荷或 SCM 成员变更回执非法时抛出。
    """
    task = ScmMembershipTask.parse(payload)
    try:
        result = _current_membership(plugin, task)
    except Exception as error:
        # 项目还没有托管仓库（仓库由系统随项目自动开通，可能长期未就绪）：
        # 没有可同步的原生成员，按未绑定收敛，避免每个 reconcile 周期
        # 都把这个任务送进死信。
        if _unbound(error):
            return {'status': 'unbound'}
        raise
    version = result['membership_version']
    try:
        applied = plugin.host_call_scm_provider('membership.change', {**result, 'actor_user_id': task.actor_user_id})
        if type(applied) is not dict or set(applied) != {'project_id', 'user_id', 'membership_version', 'ignored'}:
            raise ValueError('SCM membership result fields are invalid')
        if applied['project_id'] != task.project_id or type(applied['user_id']) is not int or applied['user_id'] != task.user_id or type(applied['ignored']) is not bool or type(applied['membership_version']) is not int or applied['membership_version'] < version or not applied['ignored'] and applied['membership_version'] != version:
            raise ValueError('SCM membership result identity is invalid')
    except Exception as error:
        current = _current_membership(plugin, task)
        enforce_member_workspace_access(plugin, task, role=current['desired_role'], version=current['membership_version'])
        if _unbound(error):
            return {'status': 'unbound'}
        raise
    if applied['membership_version'] == version:
        enforce_member_workspace_access(plugin, task, role=result['desired_role'], version=version)
    return {'status': 'ignored' if applied['ignored'] else 'queued'}


def _current_membership(plugin: TrainingWorkspace, task: ScmMembershipTask) -> dict[str, object]:
    """读取并严格校验 Core 当前项目成员事实。

    Args:
        plugin: 插件宿主对象。
        task: 成员同步任务。

    Returns:
        含 project_id、user_id、desired_role 与 membership_version 的快照字典。

    Raises:
        ValueError: 快照字段集合、身份、版本号或期望角色非法时抛出。
    """
    result = plugin.call_plugin_api('training-core', 'training.project.scm_membership', {'project_id': task.project_id, 'user_id': task.user_id})
    expected = {'project_id', 'user_id', 'desired_role', 'membership_version'}
    if type(result) is not dict or set(result) != expected or result['project_id'] != task.project_id or type(result['user_id']) is not int or result['user_id'] != task.user_id:
        raise ValueError('SCM membership snapshot identity is invalid')
    version = result['membership_version']
    if type(version) is not int or not 1 <= version < 2**63 or type(result['desired_role']) is not str or result['desired_role'] not in {'read', 'write', 'admin', 'removed'}:
        raise ValueError('SCM membership snapshot state is invalid')
    return result


def enforce_member_workspace_access(plugin: TrainingWorkspace, task: ScmMembershipTask, *, role: str, version: int) -> None:
    """通过插件已有权限账本、票据和生命周期服务处置会话。

    Args:
        plugin: 插件宿主对象。
        task: 成员同步任务，提供项目与成员身份。
        role: 期望的成员角色。
        version: 对应的成员版本号。
    """
    from ..repositories.code_access import WorkspaceCodeAccessRepository
    from ..repositories.lifecycle import WorkspaceLifecycleRepository
    from ..api._helpers import capability_service
    from .code_access_enforcement import WorkspaceCodeAccessEnforcer
    from .lifecycle import WorkspaceLifecycleService

    repository = WorkspaceCodeAccessRepository(plugin.ctx.data)
    if not repository.workspaces(task.project_id, user_id=task.user_id):
        return
    lifecycle = WorkspaceLifecycleService(WorkspaceLifecycleRepository(plugin.ctx.data),
        lambda value: plugin.host_enqueue_task('default', 'training_workspace.operation', value, idempotency_key=f"workspace-operation:{value['operation_id']}"))
    capabilities = capability_service()
    def stop(workspace: WorkspaceCodeAccess, access_version: int) -> object:
        """按成员版本派发可重试且不可覆盖新策略的系统停止请求。

        Args:
            workspace: 待停止的工作区访问记录。
            access_version: 对应的代码访问版本号。

        Returns:
            生命周期服务返回的停止请求结果。
        """
        key = f'member-stop:{workspace.workspace_id}:{access_version}'
        return lifecycle.request_system_stop(workspace_id=workspace.workspace_id, project_id=workspace.project_id,
            expected_version=workspace.version, operation_id=str(uuid.uuid5(uuid.NAMESPACE_URL, key)), idempotency_key=key,
            reason='membership_changed', code_access_version=access_version)
    WorkspaceCodeAccessEnforcer(repository,
        revoke_capabilities=lambda workspace, access_version: capabilities.revoke_workspace(workspace, reason='membership_changed', code_access_version=access_version),
        stop_workspace=stop, scm=plugin.host_call_scm_provider,
    ).apply(project_id=task.project_id, user_id=task.user_id, actor_user_id=task.actor_user_id, role=role, version=version)


def enqueue_project_membership(plugin: TrainingWorkspace, *, project_id: str, actor_user_id: int, key: str, priority_user_id: int | None = None, coalesce_key: str | None = None) -> None:
    """按稳定幂等键派发项目同步及可选的优先成员同步。

    Args:
        plugin: 插件宿主对象。
        project_id: 目标项目标识。
        actor_user_id: 触发同步的操作者用户 ID。
        key: 项目级同步的幂等键。
        priority_user_id: 可选的优先成员用户 ID，给定时先派发其成员同步。
        coalesce_key: 可选的合并键，用于折叠重复的项目同步任务。
    """
    identity = ScmMembershipTask.parse({'project_id': project_id, 'user_id': actor_user_id, 'actor_user_id': actor_user_id})
    if priority_user_id is not None:
        priority = ScmMembershipTask.parse({'project_id': project_id, 'user_id': priority_user_id, 'actor_user_id': actor_user_id})
        plugin.host_enqueue_task('default', TASK_TYPE, priority.payload(), idempotency_key=f'{key}:owner')
    plugin.host_enqueue_task('default', PROJECT_TASK_TYPE, {'project_id': identity.project_id, 'actor_user_id': identity.actor_user_id}, idempotency_key=key,
        **({'coalesce_key': coalesce_key} if coalesce_key is not None else {}))


def scm_project_membership_worker(plugin: TrainingWorkspace, payload: object) -> dict[str, object]:
    """合并权威目录、原生成员和本地待处置用户后分别派发。

    Args:
        plugin: 插件宿主对象。
        payload: 任务载荷，须含 project_id 与 actor_user_id。

    Returns:
        含 status 与 queued 计数的字典；项目未绑定托管仓库时状态为 unbound。

    Raises:
        ValueError: 载荷、目录快照、版本号或成员列表非法时抛出。
    """
    if type(payload) is not dict or set(payload) != {'project_id', 'actor_user_id'}:
        raise ValueError('SCM project membership task fields are invalid')
    task = ScmMembershipTask.parse({**payload, 'user_id': payload['actor_user_id']})
    current = plugin.call_plugin_api('training-core', 'training.project.scm_members', {'project_id': task.project_id})
    if type(current) is not dict or set(current) != {'project_id', 'membership_version', 'user_ids'} or current['project_id'] != task.project_id:
        raise ValueError('SCM project membership snapshot is invalid')
    version = current['membership_version']
    if type(version) is not int or not 1 <= version < 2**63:
        raise ValueError('SCM project membership version is invalid')
    ids = current['user_ids']
    if type(ids) is not list or len(ids) > 10001 or any(type(user) is not int or not 1 <= user < 2**63 for user in ids) or len(set(ids)) != len(ids):
        raise ValueError('SCM membership directory users are invalid')
    directory_failure: Exception | None = None
    try:
        known = plugin.host_call_scm_provider('membership.directory', {'project_id': task.project_id})
        versions = _membership_directory_versions(known, task.project_id)
    except Exception as error:
        directory_failure = error
        versions = {}
    queued = 0
    from ..repositories.code_access import WorkspaceCodeAccessRepository
    pending = WorkspaceCodeAccessRepository(plugin.ctx.data).pending_users(task.project_id, version)
    for user_id in sorted(set(ids) | set(versions) | pending):
        if versions.get(user_id, 0) >= version and user_id not in pending:
            continue
        plugin.host_enqueue_task(
            'default', TASK_TYPE, ScmMembershipTask(task.project_id, user_id, task.actor_user_id).payload(),
            idempotency_key=f'scm-project-member:{task.project_id}:{user_id}:{version}',
            coalesce_key=f'scm-project-member:{task.project_id}:{user_id}:{version}',
        )
        queued += 1
    if directory_failure is not None:
        if _unbound(directory_failure):
            return {'status': 'unbound'}
        raise directory_failure
    return {'status': 'queued', 'count': queued}


def _membership_directory_versions(value: object, project_id: str) -> dict[int, int]:
    """校验原生成员目录，仅返回作用域一致且无重复的成员版本。

    Args:
        value: SCM provider 返回的成员目录。
        project_id: 期望的项目标识。

    Returns:
        用户 ID 到成员版本号的映射。

    Raises:
        ValueError: 目录字段集合、项目标识、成员列表或成员版本非法时抛出。
    """
    if type(value) is not dict or set(value) != {'project_id', 'members'} or value['project_id'] != project_id:
        raise ValueError('SCM project membership directory is invalid')
    members = value['members']
    if type(members) is not list or len(members) > 10001:
        raise ValueError('SCM membership directory users are invalid')
    versions: dict[int, int] = {}
    for member in members:
        if type(member) is not dict or set(member) != {'user_id', 'membership_version'}:
            raise ValueError('SCM membership directory member is invalid')
        user_id, version = member['user_id'], member['membership_version']
        if type(user_id) is not int or not 1 <= user_id < 2**63 or type(version) is not int or not 1 <= version < 2**63 or user_id in versions:
            raise ValueError('SCM membership directory member is invalid')
        versions[user_id] = version
    return versions


def scm_membership_reconcile_worker(plugin: TrainingWorkspace, payload: object) -> dict[str, object]:
    """分页补偿原生项目与私有会话绑定遗漏的成员同步。

    Args:
        plugin: 插件宿主对象。
        payload: 任务载荷，须含 1 到 2000 之间的 page。

    Returns:
        含 projects 计数的字典；SCM provider 不可用时状态为 unavailable。

    Raises:
        ValueError: 载荷、项目目录、绑定分页结果非法或存在重复身份时抛出。
    """
    from src.plugin_sdk.data import DataQuery, DataSort
    from src.plugin_sdk.errors import PluginUnavailableError
    from src.plugin_sdk.time import system_now

    if type(payload) is not dict or set(payload) != {'page'} or type(payload['page']) is not int or not 1 <= payload['page'] <= 2000:
        raise ValueError('SCM membership reconcile fields are invalid')
    number = payload['page']
    actor = plugin.host_get_system_audit_user_id()
    # 目录调用与校验必须先于任何任务派发：SCM provider 缺失（未配置或已停用）
    # 时按本轮不可用收敛，等待调度器下个周期重派；否则每分钟派发的补偿任务
    # 会以 retryable 异常进入无限 defer。目录畸形时也不应先派发绑定补偿。
    try:
        directory = plugin.host_call_scm_provider('project.directory', {'page': number})
    except PluginUnavailableError:
        return {'status': 'unavailable'}
    expected = {'page', 'total', 'project_ids'}
    if type(directory) is not dict or set(directory) != expected or type(directory['page']) is not int or directory['page'] != number:
        raise ValueError('SCM project directory fields are invalid')
    total, project_ids = directory['total'], directory['project_ids']
    if (type(total) is not int or not 0 <= total <= 100000 or type(project_ids) is not list
            or len(project_ids) != min(50, max(0, total - (number - 1) * 50))):
        raise ValueError('SCM project directory is incomplete')
    validated = tuple(ScmMembershipTask.parse({'project_id': project, 'user_id': actor, 'actor_user_id': actor}).project_id
                      for project in project_ids)
    if len(set(validated)) != len(validated):
        raise ValueError('SCM project directory contains duplicate identities')
    result = plugin.ctx.data.repository('WorkspaceGitBinding').list(DataQuery(
        page=number, page_size=50, ordering=(DataSort('id'),), select=('project_id',),
    ))
    if type(result.total) is not int or not 0 <= result.total <= 100000 or len(result.records) != min(50, max(0, result.total - (number - 1) * 50)):
        raise ValueError('SCM membership bindings exceed the reconciliation bound')
    bucket = int(system_now().timestamp()) // 60
    projects = set()
    for row in result.records:
        project_id = row.fields['project_id']
        if project_id in projects:
            continue
        enqueue_project_membership(plugin, project_id=project_id, actor_user_id=actor, key=f'scm-reconcile:{project_id}:{bucket}', coalesce_key=f'scm-reconcile:{project_id}')
        projects.add(project_id)
    if number * 50 < result.total:
        if not result.records:
            raise ValueError('SCM membership binding directory is incomplete')
        plugin.host_enqueue_task('default', RECONCILE_TASK_TYPE, {'page': number + 1}, idempotency_key=f'scm-reconcile-page:{bucket}:{number + 1}', coalesce_key=f'scm-reconcile-page:{number + 1}')
    for project_id in validated:
        if project_id not in projects:
            enqueue_project_membership(plugin, project_id=project_id, actor_user_id=actor, key=f'scm-reconcile:{project_id}:{bucket}', coalesce_key=f'scm-reconcile:{project_id}')
            projects.add(project_id)
    if number * 50 < total:
        plugin.host_enqueue_task('default', RECONCILE_TASK_TYPE, {'page': number + 1}, idempotency_key=f'scm-reconcile-page:{bucket}:{number + 1}', coalesce_key=f'scm-reconcile-page:{number + 1}')
    return {'projects': len(projects)}
