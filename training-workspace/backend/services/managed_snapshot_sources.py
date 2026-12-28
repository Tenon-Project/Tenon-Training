"""受管代码快照的 Git 来源凭据准备与清理。

为 training-core 派发的快照操作签发短期部署密钥与密钥委托租约，并在快照结束
时清理来源 Secret 与部署密钥授权。
"""
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256

from src.plugin_sdk.errors import PluginConflictError, PluginNotFoundError, PluginPermissionError, PluginValidationError
from src.plugin_sdk.runtime import get_actor_user_id, get_caller_plugin_id, get_invocation_delegation_id, get_invocation_project_ids, get_plugin
from src.plugin_sdk.secret_delegation import SecretDelegationLease
from src.plugin_sdk.time import parse_datetime_value

from ..exceptions import WorkspaceProtocolError
from .deploy_key_material import generate_workspace_deploy_key_pair
from .project_repository_bridge import _id, _positive
from .provisioning import _DEPLOY_KEY_FIELDS


@dataclass(frozen=True, slots=True)
class SnapshotSourceSpec:
    """快照来源规格，描述本次快照所需的仓库、凭据与有效期。"""

    # 快照标识。
    snapshot_id: str
    # 快照版本号；cleanup 为 True 时必须为 0。
    snapshot_version: int
    # 是否为清理操作。
    cleanup: bool
    # 所属项目标识。
    project_id: str
    # 代码仓库标识。
    repository_id: str
    # 最终用户标识。
    actor_user_id: int
    # 凭据到期的 Unix 时间秒。
    expires_at: int
    # 委托目标命名空间。
    namespace: str
    # 委托目标键名。
    key: str
    # 仓库的 SSH clone 地址。
    repository_url: str

    @classmethod
    def parse(cls, value: object):
        """把 training-core 返回的来源规格解析为类型化对象。

        Args:
            value: 待解析的规格字典，字段集合必须与协议完全一致。

        Returns:
            校验通过的快照来源规格对象。

        Raises:
            WorkspaceProtocolError: 字段集合、cleanup 与版本号组合、标识形态、
                命名空间、键名或仓库地址非法时抛出。
        """
        fields = {'snapshot_id', 'snapshot_version', 'cleanup', 'project_id', 'repository_id', 'actor_user_id',
            'expires_at', 'namespace', 'key', 'repository_url'}
        if type(value) is not dict or set(value) != fields or type(value['cleanup']) is not bool or type(value['snapshot_version']) is not int or (value['snapshot_version'] != 0 if value['cleanup'] else value['snapshot_version'] < 1):
            raise WorkspaceProtocolError('snapshot source fields are invalid')
        snapshot_id, project_id = _id(value['snapshot_id']), _id(value['project_id'])
        if value['namespace'] != f'project-{project_id}' or value['key'] != f'managed-snapshot-{snapshot_id}' or type(value['repository_url']) is not str:
            raise WorkspaceProtocolError('snapshot source location is invalid')
        return cls(snapshot_id, value['snapshot_version'], value['cleanup'], project_id, _id(value['repository_id']),
            _positive(value['actor_user_id']), _positive(value['expires_at']), value['namespace'], value['key'], value['repository_url'])

    @property
    def source_key(self) -> str:
        """返回来源 Secret 的键名。"""
        return f'snapshot-{self.snapshot_id}'

    @property
    def claim_token(self) -> str:
        """返回认领来源 Secret 用的确定性令牌。"""
        return 'snapshot-' + sha256(self.snapshot_id.encode()).hexdigest()

    def identity(self) -> dict[str, object]:
        """构造 SCM 部署密钥授权的身份与用途标识。"""
        return {'actor': {'user_id': self.actor_user_id}, 'project_id': self.project_id,
            'code_repository_id': self.repository_id, 'consumer_resource_id': self.snapshot_id, 'purpose': 'code_snapshot'}


def _spec(plugin, payload: object, *, cleanup: bool) -> SnapshotSourceSpec:
    """校验调用来源与载荷，并向 training-core 取回快照来源规格。

    Args:
        plugin: 插件宿主对象。
        payload: 调用载荷，须含 snapshot_id、snapshot_version 与 cleanup。
        cleanup: 期望的操作类别，用于拒绝越权的清理请求。

    Returns:
        校验通过的快照来源规格。

    Raises:
        PluginPermissionError: 调用方不是 training-core，或规格与载荷不一致、
            委托缺失、用户或项目不匹配、有效期越界时抛出。
        PluginValidationError: 载荷形状或 cleanup 取值不符时抛出。
    """
    if get_caller_plugin_id() != 'training-core':
        raise PluginPermissionError('training_workspace.forbidden')
    if type(payload) is not dict or set(payload) != {'snapshot_id', 'snapshot_version', 'cleanup'} or payload['cleanup'] is not cleanup:
        raise PluginValidationError('training_workspace.invalid_operation')
    spec = SnapshotSourceSpec.parse(plugin.call_plugin_api('training-core', 'training.code_snapshot.source_spec', dict(payload)))
    if (spec.snapshot_id, spec.snapshot_version, spec.cleanup) != (payload['snapshot_id'], payload['snapshot_version'], cleanup):
        raise PluginPermissionError('training_workspace.forbidden')
    if not cleanup and (not get_invocation_delegation_id() or get_actor_user_id(default=None) != spec.actor_user_id or spec.project_id not in get_invocation_project_ids() or not int(datetime.now(timezone.utc).timestamp()) < spec.expires_at <= int(datetime.now(timezone.utc).timestamp()) + 600):
        raise PluginPermissionError('training_workspace.forbidden')
    return spec


def _source(plugin, spec: SnapshotSourceSpec, known_hosts: str) -> dict[str, object]:
    """确保来源部署密钥 Secret 存在且与规格一致，返回其元数据。

    Secret 缺失时新建 Ed25519 密钥对并认领；已存在时逐项核对身份、有效期与
    Host Key，任何偏差都拒绝使用。

    Args:
        plugin: 插件宿主对象。
        spec: 快照来源规格。
        known_hosts: SCM 策略下发的 known_hosts 内容。

    Returns:
        来源 Secret 的元数据字典，含 public_key 与 fingerprint。

    Raises:
        WorkspaceProtocolError: Secret 身份、作用域、认领信息或 Host Key 与
            规格不一致时抛出。
    """
    namespace, key = 'managed-snapshot', spec.source_key
    expected = {'snapshot_id': spec.snapshot_id, 'project_id': spec.project_id, 'repository_id': spec.repository_id,
        'expires_at': spec.expires_at}
    try:
        description = plugin.host_describe_secret(namespace, key)
    except KeyError:
        pair = generate_workspace_deploy_key_pair(comment=key)
        metadata = {**expected, 'public_key': pair.public_key, 'fingerprint': pair.fingerprint}
        value = json.dumps({'kind': 'ssh_key', 'private_key': pair.private_key, 'known_hosts': known_hosts}, separators=(',', ':'))
        try:
            plugin.host_claim_secret(namespace, key, value, spec.claim_token, metadata=metadata,
                expires_at=datetime.fromtimestamp(spec.expires_at, timezone.utc))
        except PluginConflictError:
            pass
        description = plugin.host_describe_secret(namespace, key)
    if type(description) is not dict or description.get('plugin_id') != 'training-workspace' or description.get('namespace') != namespace or description.get('key') != key or description.get('revoked') is not False or parse_datetime_value(description.get('expires_at')) != datetime.fromtimestamp(spec.expires_at, timezone.utc):
        raise WorkspaceProtocolError('snapshot source Secret differs')
    metadata = description.get('metadata')
    if type(metadata) is not dict or set(metadata) != set(expected) | {'public_key', 'fingerprint'} or any(metadata.get(k) != v for k, v in expected.items()) or type(metadata['public_key']) is not str or not metadata['public_key'].startswith('ssh-ed25519 ') or type(metadata['fingerprint']) is not str or not metadata['fingerprint'].startswith('SHA256:'):
        raise WorkspaceProtocolError('snapshot source Secret scope differs')
    resolved = plugin.host_resolve_secret(namespace, key)
    if resolved.plugin_id != 'training-workspace' or resolved.namespace != namespace or resolved.key != key or resolved.claim_token != spec.claim_token or not resolved.claim_id or type(resolved.claim_generation) is not int or resolved.claim_generation < 1:
        raise WorkspaceProtocolError('snapshot source claim differs')
    value = json.loads(resolved.value)
    if type(value) is not dict or set(value) != {'kind', 'private_key', 'known_hosts'} or value['kind'] != 'ssh_key' or value['known_hosts'] != known_hosts:
        raise WorkspaceProtocolError('snapshot source Host Key changed')
    return metadata


def prepare(payload: object) -> dict[str, object]:
    """为快照操作准备只读部署密钥与密钥委托租约。

    Args:
        payload: 调用载荷，须含 snapshot_id、snapshot_version 与 cleanup。

    Returns:
        含 snapshot_id、project_id、repository_id、expires_at、grant_id、
        fingerprint 与 delegation 的结果字典。

    Raises:
        PluginPermissionError: 调用来源或规格校验不通过时抛出。
        PluginValidationError: 载荷形状非法时抛出。
        PluginConflictError: 前后两次规格比对不一致时抛出。
        WorkspaceProtocolError: SCM 策略、部署密钥回执或委托回执与规格不一致时抛出。
    """
    plugin = get_plugin('training-workspace')
    spec = _spec(plugin, payload, cleanup=False)
    policy = plugin.host_call_scm_provider('credential.deploy_key.policy', {
        'actor': {'user_id': spec.actor_user_id}, 'project_id': spec.project_id, 'code_repository_id': spec.repository_id,
    })
    if type(policy) is not dict or set(policy) != {'project_id', 'code_repository_id', 'ssh_clone_url', 'ssh_known_hosts'} or (policy['project_id'], policy['code_repository_id'], policy['ssh_clone_url']) != (spec.project_id, spec.repository_id, spec.repository_url) or type(policy['ssh_known_hosts']) is not str or not policy['ssh_known_hosts'].strip():
        raise WorkspaceProtocolError('snapshot source policy differs')
    material = _source(plugin, spec, policy['ssh_known_hosts'])
    if _spec(plugin, payload, cleanup=False) != spec:
        raise PluginConflictError('training_workspace.operation_changed')
    result = plugin.host_call_scm_provider('credential.deploy_key.ensure', {
        **spec.identity(), 'access': 'read', 'public_key': material['public_key'], 'expires_at': spec.expires_at,
        'idempotency_key': f'managed-snapshot:{spec.snapshot_id}',
    })
    if type(result) is not dict or set(result) != _DEPLOY_KEY_FIELDS or (result['code_repository_id'], result['consumer_resource_id'], result['purpose'], result['access'], result['state'], result['fingerprint'], result['ssh_known_hosts']) != (
        spec.repository_id, spec.snapshot_id, 'code_snapshot', 'read', 'active', material['fingerprint'], policy['ssh_known_hosts'],
    ):
        raise WorkspaceProtocolError('snapshot deploy key receipt differs')
    _id(result['grant_id'])
    if _spec(plugin, payload, cleanup=False) != spec:
        raise PluginConflictError('training_workspace.operation_changed')
    lease = plugin.host_issue_secret_delegation(target_plugin_id='training-core', source_namespace='managed-snapshot',
        source_key=spec.source_key, target_namespace=spec.namespace, target_key=spec.key, purpose='git-source-archive',
        expires_at=spec.expires_at, retain_source=True)
    if type(lease) is not SecretDelegationLease or (lease.issuer_plugin_id, lease.target_plugin_id, lease.target_namespace, lease.target_key, lease.purpose, lease.expires_at) != (
        'training-workspace', 'training-core', spec.namespace, spec.key, 'git-source-archive', spec.expires_at,
    ) or type(lease.token) is not str or not lease.token or len(lease.token) > 8192:
        raise WorkspaceProtocolError('snapshot delegation receipt differs')
    return {'snapshot_id': spec.snapshot_id, 'project_id': spec.project_id, 'repository_id': spec.repository_id,
        'expires_at': spec.expires_at, 'grant_id': result['grant_id'], 'fingerprint': material['fingerprint'], 'delegation': lease.token}


def _delete_source_secret(plugin, spec: SnapshotSourceSpec) -> None:
    """删除本插件认领的来源 Secret。

    Args:
        plugin: 插件宿主对象。
        spec: 快照来源规格。

    Raises:
        WorkspaceProtocolError: 认领信息与规格不一致，或删除结果不是唯一的
            deleted/replayed 确认时抛出。
    """
    try:
        resolved = plugin.host_resolve_secret('managed-snapshot', spec.source_key)
    except KeyError:
        resolved = None
    if resolved is not None:
        if resolved.plugin_id != 'training-workspace' or resolved.namespace != 'managed-snapshot' or resolved.key != spec.source_key or resolved.claim_token != spec.claim_token or not resolved.claim_id or type(resolved.claim_generation) is not int or resolved.claim_generation < 1:
            raise WorkspaceProtocolError('snapshot cleanup claim differs')
        _id(resolved.claim_id)
        deleted = plugin.host_delete_claimed_secret('managed-snapshot', spec.source_key, spec.claim_token, resolved.claim_id, resolved.claim_generation)
        if type(deleted) is not dict or set(deleted) != {'deleted', 'replayed', 'stale'} or any(type(value) is not bool for value in deleted.values()) or sum(deleted.values()) != 1 or deleted['stale']:
            raise WorkspaceProtocolError('snapshot source deletion differs')


def _revoke_source_key(plugin, spec: SnapshotSourceSpec) -> bool:
    """撤销本快照对应的部署密钥授权。

    Args:
        plugin: 插件宿主对象。
        spec: 快照来源规格。

    Returns:
        授权已完全撤销时返回 True，仍在撤销中时返回 False。

    Raises:
        WorkspaceProtocolError: 授权状态或撤销回执与规格不一致时抛出。
    """
    try:
        status = plugin.host_call_scm_provider('credential.deploy_key.status', spec.identity())
    except PluginNotFoundError:
        return True
    if type(status) is not dict or set(status) != _DEPLOY_KEY_FIELDS or (status['code_repository_id'], status['consumer_resource_id'], status['purpose'], status['access']) != (spec.repository_id, spec.snapshot_id, 'code_snapshot', 'read') or status['state'] not in {'active', 'revoking', 'revoked'}:
        raise WorkspaceProtocolError('snapshot cleanup status differs')
    _id(status['grant_id'])
    if status['state'] == 'active':
        result = plugin.host_call_scm_provider('credential.deploy_key.revoke', {**spec.identity(), 'reason': 'snapshot ended',
            'idempotency_key': f'managed-snapshot-revoke:{spec.snapshot_id}'})
        if type(result) is not dict or set(result) != _DEPLOY_KEY_FIELDS or (result['grant_id'], result['code_repository_id'], result['consumer_resource_id'], result['purpose'], result['access'], result['fingerprint']) != (
            status['grant_id'], spec.repository_id, spec.snapshot_id, 'code_snapshot', 'read', status['fingerprint'],
        ) or result['state'] not in {'revoking', 'revoked'}:
            raise WorkspaceProtocolError('snapshot revocation receipt differs')
        return result['state'] == 'revoked'
    return status['state'] == 'revoked'


def cleanup(payload: object) -> dict[str, object]:
    """清理快照来源：删除来源 Secret 并撤销部署密钥授权。

    两步各自捕获异常，都会尝试执行后再抛出首个失败，避免残留孤儿凭据。

    Args:
        payload: 调用载荷，cleanup 必须为 True。

    Returns:
        含 snapshot_id 与 revoked 标志的字典。

    Raises:
        PluginPermissionError: 调用来源或规格校验不通过时抛出。
        PluginValidationError: 载荷形状非法时抛出。
        WorkspaceProtocolError: 清理过程中身份或回执校验失败时抛出。
    """
    plugin = get_plugin('training-workspace')
    spec = _spec(plugin, payload, cleanup=True)
    failure = None
    try:
        _delete_source_secret(plugin, spec)
    except Exception as error:
        failure = error
    revoked = False
    try:
        revoked = _revoke_source_key(plugin, spec)
    except Exception as error:
        if failure is None:
            failure = error
    if failure is not None:
        raise failure
    return {'snapshot_id': spec.snapshot_id, 'revoked': revoked}


def public_call(payload: object, *, cleanup_source: bool):
    """跨插件公共入口：按 cleanup_source 分派准备或清理。

    Args:
        payload: 调用载荷。
        cleanup_source: 为 True 时执行清理，否则执行准备。

    Returns:
        对应操作的结果字典。

    Raises:
        PluginValidationError: 载荷非法或协议校验失败时抛出。
    """
    try:
        return cleanup(payload) if cleanup_source else prepare(payload)
    except (ValueError, WorkspaceProtocolError) as error:
        raise PluginValidationError('training_workspace.invalid_operation') from error
