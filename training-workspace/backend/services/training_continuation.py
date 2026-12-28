"""工作区训练续作服务：在原始提交意图的严格约束下续接快照与训练任务。"""
from __future__ import annotations

import re
import time
from uuid import UUID

from src.plugin_sdk.errors import PluginConflictError, PluginPermissionError, PluginValidationError

from ..repositories import WorkspaceTrainingSubmissionRepository


def _uuid(value: object) -> str:
    """校验值是规范形式的 UUID 字符串。

    Args:
        value: 待校验的值。

    Returns:
        原 UUID 字符串。

    Raises:
        PluginValidationError: 值非字符串、不是 UUID 或未采用规范形式时抛出。
    """
    if type(value) is not str:
        raise PluginValidationError('training_workspace.invalid_continuation')
    try:
        if str(UUID(value)) != value:
            raise ValueError
    except ValueError as error:
        raise PluginValidationError('training_workspace.invalid_continuation') from error
    return value


class WorkspaceTrainingContinuation:
    """续接既有训练操作：只允许延续原始意图，不允许扩大作用范围。

    任何偏离原始请求字段或原始结果快照标识的调用都会被判为意图不符而拒绝；
    对外部插件的调用统一以短期委托身份转发给 training-core。
    """

    def __init__(self, plugin, *, operation_id: str, workspace_id: str):
        """绑定插件宿主与提交仓储，并校验操作与工作区标识。

        Args:
            plugin: 插件宿主对象，提供委托签发与跨插件调用能力。
            operation_id: 续作操作标识。
            workspace_id: 工作区标识。

        Raises:
            PluginValidationError: 操作或工作区标识不是规范 UUID 时抛出。
        """
        self._plugin = plugin
        self._repository = WorkspaceTrainingSubmissionRepository(plugin.ctx.data)
        self._operation_id = _uuid(operation_id)
        self._workspace_id = _uuid(workspace_id)

    def _facts(self, actor: object):
        """读取续作操作事实，并确认调用者正是该操作的发起人。

        Args:
            actor: 操作者映射，须恰含 user_id、username、is_superuser 三个键。

        Returns:
            续作操作记录。

        Raises:
            PluginPermissionError: 操作记录不可读、操作者字段形状不符、
                user_id 与发起人不一致，或调用者自称超级管理员时抛出。
        """
        try:
            operation = self._repository.continuation(operation_id=self._operation_id, workspace_id=self._workspace_id)
        except (PermissionError, ValueError, LookupError) as error:
            raise PluginPermissionError('training_workspace.continuation_denied') from error
        if type(actor) is not dict or set(actor) != {'user_id', 'username', 'is_superuser'} or type(actor['user_id']) is not int or actor['user_id'] != operation.actor_user_id or type(actor['username']) is not str or actor['is_superuser'] is not False:
            raise PluginPermissionError('training_workspace.continuation_denied')
        return operation

    def _invoke(self, operation, api: str, *args, **kwargs):
        """以短期委托身份把一次调用转发给 training-core。

        调用前重新读回续作操作并比对版本号，避免基于过期事实发起委托。

        Args:
            operation: 续作操作记录，其 request 提供项目归属。
            api: training-core 侧的 API 名称。
            *args: 透传给目标 API 的位置参数。
            **kwargs: 透传给目标 API 的关键字参数。

        Returns:
            training-core API 的返回结果。

        Raises:
            PluginPermissionError: 续作操作不可读时抛出。
            PluginConflictError: 读回的操作版本与调用起点不一致时抛出。
        """
        project_id = _uuid(operation.request['project_id'])
        purpose = f'workspace-training:{operation.id}:{api}'
        lease = self._plugin.host_issue_invocation_delegation(caller_plugin_id='training-workspace',
            target_plugin_id='training-core', api_name=api, final_user_id=operation.actor_user_id,
            project_ids=(project_id,), purpose=purpose, expires_at=int(time.time()) + 300)
        try:
            current = self._repository.continuation(operation_id=self._operation_id, workspace_id=self._workspace_id)
        except (PermissionError, ValueError, LookupError) as error:
            raise PluginPermissionError('training_workspace.continuation_denied') from error
        if current.version != operation.version:
            raise PluginConflictError('training_workspace.continuation_changed')
        actor = {'user_id': operation.actor_user_id, 'username': f'user-{operation.actor_user_id}', 'is_superuser': False}
        return self._plugin.call_plugin_api_delegated('training-core', api, lease.reference, purpose, actor, *args, **kwargs)

    def create_snapshot(self, actor: object, **kwargs):
        """在仓库、提交与凭据委托键均与原始意图一致时创建代码快照。

        Args:
            actor: 操作者映射，须是发起人本人且非超级管理员。
            **kwargs: 须恰含 repository_id、ref、credential_delegation 与
                credential_delegation_key。

        Returns:
            training-core 创建代码快照的返回结果。

        Raises:
            PluginPermissionError: 操作者不是发起人，或任一关键字参数偏离
                原始请求与凭据委托约定时抛出。
        """
        operation = self._facts(actor)
        if set(kwargs) != {'repository_id', 'ref', 'credential_delegation', 'credential_delegation_key'} or kwargs['repository_id'] != operation.request['repository_id'] or kwargs['ref'] != operation.request['commit_sha'] or kwargs['credential_delegation_key'] != f'workspace-snapshot-{operation.id}' or type(kwargs['credential_delegation']) is not str or not 1 <= len(kwargs['credential_delegation']) <= 8192:
            raise PluginPermissionError('training_workspace.continuation_intent_mismatch')
        return self._invoke(operation, 'training.code_snapshot.create', **kwargs)

    def get_snapshot(self, actor: object, snapshot_id: str):
        """仅允许读取本次续作已经产生或预先绑定的快照。

        Args:
            actor: 操作者映射，须是发起人本人且非超级管理员。
            snapshot_id: 待读取的快照标识。

        Returns:
            training-core 返回的快照详情。

        Raises:
            PluginValidationError: 快照标识不是规范 UUID 时抛出。
            PluginPermissionError: 操作者不是发起人，或快照标识既不在操作
                结果也不在原始请求中时抛出。
        """
        operation = self._facts(actor)
        snapshot_id = _uuid(snapshot_id)
        candidates = (operation.result.get('snapshot_id'), operation.request.get('snapshot_id'))
        if any(value not in (None, '') and type(value) is not str for value in candidates) or snapshot_id not in candidates:
            raise PluginPermissionError('training_workspace.continuation_intent_mismatch')
        return self._invoke(operation, 'training.code_snapshot.get', snapshot_id=snapshot_id)

    def submit_job(self, actor: object, value: object):
        """按人工提交的续作意图提交训练任务。

        除项目、工作区与实验元信息必须与原始请求一致外，训练配置只允许在
        原配置基础上替换 code_snapshot_id 与幂等键，且幂等键必须是本次续作
        派生的固定格式，防止借续作夹带任意配置。

        Args:
            actor: 操作者映射，须是发起人本人且非超级管理员。
            value: 训练任务提交体，须恰含 project_id、workspace_id、
                experiment_id、name、priority、config 与 submitted_via。

        Returns:
            training-core 提交训练任务的返回结果。

        Raises:
            PluginValidationError: 提交体不是映射或字段集合不符时抛出。
            PluginPermissionError: 操作者不是发起人，或项目、工作区、实验
                元信息、训练配置与幂等键任一偏离续作约定时抛出。
        """
        operation = self._facts(actor)
        if type(value) is not dict or set(value) != {'project_id', 'workspace_id', 'experiment_id', 'name', 'priority', 'config', 'submitted_via'}:
            raise PluginValidationError('training_workspace.invalid_continuation')
        options = operation.request['options']
        expected = {key: options[key] for key in ('experiment_id', 'name', 'priority')}
        config = value['config']
        if value['project_id'] != operation.request['project_id'] or value['workspace_id'] != self._workspace_id or value['submitted_via'] != 'human' or any(value[key] != expected[key] for key in expected) or type(config) is not dict or not operation.result.get('snapshot_id') or config.get('code_snapshot_id') != operation.result['snapshot_id']:
            raise PluginPermissionError('training_workspace.continuation_intent_mismatch')
        original = dict(options['config'])
        original.pop('code_snapshot_id', None); original.pop('idempotency_key', None)
        actual = {key: item for key, item in config.items() if key not in {'code_snapshot_id', 'idempotency_key'}}
        key = config.get('idempotency_key')
        if actual != original or type(key) is not str or re.fullmatch(r'workspace-training-submit:[0-9a-f]{64}', key) is None:
            raise PluginPermissionError('training_workspace.continuation_intent_mismatch')
        return self._invoke(operation, 'training.job.submit', **value)
