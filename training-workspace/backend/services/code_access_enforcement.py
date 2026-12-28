"""工作区代码访问执行服务：按成员版本落地读/写权限变化对应的会话与密钥处置。

权限收紧时先撤销能力票据并停止会话，再按用途逐个吊销部署密钥；
权限放开且密钥曾处于吊销态时走轮换路径。任一边界失败都只记录首个异常，
待该用户全部工作区尝试完毕后再抛出，使账本保持可对账的中间态以便幂等重试。
"""
from __future__ import annotations

import uuid
from collections.abc import Callable

from src.plugin_sdk.errors import PluginError

from ..exceptions import WorkspaceProtocolError
from ..repositories.code_access import WorkspaceCodeAccess, WorkspaceCodeAccessRepository


# 需要处置的部署密钥用途及其访问级别，以及 SCM 原生密钥回执的字段白名单。
_PURPOSES = (('interactive_git', 'write'), ('training_snapshot', 'read'))
_KEY_FIELDS = {'grant_id', 'code_repository_id', 'consumer_resource_id', 'purpose', 'access', 'fingerprint', 'state', 'ssh_known_hosts'}


class WorkspaceCodeAccessEnforcer:
    """按成员版本独立执行编辑票据、会话与原生密钥的权限处置。"""

    def __init__(self, repository: WorkspaceCodeAccessRepository, *,
                 revoke_capabilities: Callable[[str, int], object],
                 stop_workspace: Callable[[WorkspaceCodeAccess, int], object],
                 scm: Callable[[str, dict[str, object]], object]) -> None:
        """绑定权限账本、会话处置与受权 SCM 调用入口。

        Args:
            repository: 代码访问账本仓储。
            revoke_capabilities: 撤销工作区能力票据的回调，接收工作区标识与成员版本。
            stop_workspace: 停止工作区会话的回调，接收访问事实与成员版本。
            scm: 受权 SCM 调用入口，接收动作名与请求字典。
        """
        self._repository = repository
        self._revoke_capabilities = revoke_capabilities
        self._stop_workspace = stop_workspace
        self._scm = scm

    @staticmethod
    def _key(value: object, workspace: WorkspaceCodeAccess, repository_id: str, purpose: str, access: str) -> dict[str, object]:
        """校验原生密钥回执的资源归属、用途与状态。

        Args:
            value: SCM 返回的部署密钥状态回执。
            workspace: 当前工作区的访问事实，用于校验消费者归属。
            repository_id: 期望的代码仓库标识。
            purpose: 期望的用途。
            access: 期望的访问级别。

        Returns:
            校验通过的原键回执字典。

        Raises:
            WorkspaceProtocolError: 字段集合、归属、用途、状态或指纹格式不合法时抛出。
        """
        if (type(value) is not dict or set(value) != _KEY_FIELDS or value['code_repository_id'] != repository_id
                or value['consumer_resource_id'] != workspace.workspace_id or value['purpose'] != purpose or value['access'] != access
                or value['state'] not in {'active', 'revoking', 'revoked'} or type(value['fingerprint']) is not str
                or not value['fingerprint'].startswith('SHA256:') or type(value['ssh_known_hosts']) is not str):
            raise WorkspaceProtocolError('workspace deploy key state is invalid')
        if type(value['grant_id']) is not str or str(uuid.UUID(value['grant_id'])) != value['grant_id']:
            raise WorkspaceProtocolError('workspace deploy key identity is invalid')
        return value

    def apply(self, *, project_id: str, user_id: int, actor_user_id: int, role: str, version: int) -> int:
        """处理用户的全部会话，保留失败项以便幂等重试。

        Args:
            project_id: 项目标识。
            user_id: 被处置的成员用户标识。
            actor_user_id: 发起本次权限变更的操作者标识。
            role: 变更后的成员角色，限 read、removed、write、admin。
            version: 本次成员版本号，作为幂等与对账依据。

        Returns:
            成功完成处置的工作区数量。

        Raises:
            WorkspaceProtocolError: 角色或版本号非法时抛出。
            Exception: 任一工作区处置失败时抛出其中首个异常。
        """
        if role not in {'read', 'removed', 'write', 'admin'} or type(version) is not int or version < 1:
            raise WorkspaceProtocolError('workspace access policy is invalid')
        count = 0
        failure: Exception | None = None
        for original in self._repository.workspaces(project_id, user_id=user_id):
            try:
                count += self._apply_workspace(original, actor_user_id=actor_user_id, user_id=user_id,
                                               role=role, version=version)
            except Exception as error:
                if failure is None:
                    failure = error
        if failure is not None:
            raise failure
        return count

    def _apply_workspace(self, original: WorkspaceCodeAccess, *, actor_user_id: int,
                         user_id: int, role: str, version: int) -> int:
        """执行单会话处置，任一边界失败均不提前完成账本。

        Args:
            original: 变更前读到的访问事实。
            actor_user_id: 发起本次权限变更的操作者标识。
            user_id: 被处置的成员用户标识。
            role: 变更后的成员角色。
            version: 本次成员版本号。

        Returns:
            完成处置返回 1；账本已被并发推进而无需处置时返回 0。

        Raises:
            WorkspaceProtocolError: Git 绑定不可用或密钥吊销未进入队列时抛出。
            Exception: 撤销票据、停止会话或吊销密钥失败时抛出其中首个异常。
        """
        current = self._repository.begin(original, role=role, version=version)
        if current is None:
            return 0
        denied = role in {'read', 'removed'}
        failure: Exception | None = None
        if denied:
            try:
                self._revoke_capabilities(current.workspace_id, version)
            except Exception as error:
                failure = error
            if current.state in {'queued', 'starting', 'running', 'idle', 'failed'}:
                try:
                    self._stop_workspace(current, version)
                except Exception as error:
                    if failure is None:
                        failure = error
        binding = self._repository.binding(current.workspace_id, current.project_id)
        if binding is None:
            raise WorkspaceProtocolError('workspace Git binding is unavailable') from failure
        repository_id = binding.fields['code_repository_id']
        key_state = binding.fields['deploy_key_state']
        rotate = not denied and (original.access_role in {'read', 'removed'} or key_state in {'revoked', 'revoking'})
        if rotate:
            try:
                self._revoke_capabilities(current.workspace_id, version)
            except Exception as error:
                failure = error
            if current.state in {'queued', 'starting', 'running', 'idle', 'failed'}:
                try:
                    self._stop_workspace(current, version)
                except Exception as error:
                    if failure is None:
                        failure = error
        if denied or rotate:
            for purpose, access in _PURPOSES:
                identity = {'actor': {'user_id': actor_user_id}, 'project_id': current.project_id, 'code_repository_id': repository_id,
                            'consumer_resource_id': current.workspace_id, 'purpose': purpose}
                try:
                    try:
                        value = self._scm('credential.deploy_key.status', identity)
                    except PluginError as error:
                        if error.code != 'scm.deploy_key_not_found':
                            raise
                        continue
                    key = self._key(value, current, repository_id, purpose, access)
                    if not denied and key['state'] == 'revoked':
                        continue
                    request = {**identity, 'reason': 'project membership changed',
                               'idempotency_key': f"member-{'revoke' if denied else 'rotate'}:{current.workspace_id}:{version}:{purpose}"}
                    request.update({'membership_user_id': user_id, 'membership_version': version, 'membership_action': 'revoke' if denied else 'rotate'})
                    response = self._key(self._scm('credential.deploy_key.revoke', request), current, repository_id, purpose, access)
                    if response['state'] not in {'revoking', 'revoked'}:
                        raise WorkspaceProtocolError('workspace deploy key revocation is not queued')
                except Exception as error:
                    if failure is None:
                        failure = error
            key_state = 'revoking' if denied else 'pending'
        if failure is not None:
            raise failure
        self._repository.complete(current, role=role, version=version, key_state=key_state)
        return 1
