"""工作区 Git 绑定所需的持久密钥材料存储。

按绑定世代隔离保存交互私钥、快照私钥与 SSH known_hosts 三份材料，
在轮换前撤销旧材料，并在恢复流程中从绑定检查点复验同一版本的材料。
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
from uuid import UUID

from src.plugin_sdk.errors import PluginConflictError

from ..exceptions import WorkspaceProtocolError
from ..repositories.provisioning import ProvisioningFacts, key_material_epoch
from .deploy_key_material import WorkspaceDeployKeyPair, validate_workspace_deploy_key_pair


_NAMESPACE = 'workspace-git'


def delete_workspace_git_secret(plugin, namespace: str, key: str) -> bool:
    """按真实认领身份撤销本插件 Git 凭据。

    Args:
        plugin: 插件宿主对象。
        namespace: 密钥命名空间，必须是 workspace-git。
        key: 密钥键名，须匹配 <workspace-uuid>[-<世代>]-<用途> 形态。

    Returns:
        凭据已不存在或已撤销时返回 True。

    Raises:
        WorkspaceProtocolError: 命名空间、键名、Secret 身份、认领信息或删除
            回执与预期不一致时抛出。
    """
    match = re.fullmatch(r'([0-9a-f-]{36})(?:-([1-9][0-9]*))?-(interactive|snapshot|known-hosts)', key)
    if namespace != _NAMESPACE or match is None or str(UUID(match.group(1))) != match.group(1):
        raise WorkspaceProtocolError('workspace Git secret namespace differs')
    try:
        description = plugin.host_describe_secret(namespace, key)
    except KeyError:
        if match.group(2) is None:
            return True
        try:
            plugin.host_claim_secret(namespace, key, 'retired',
                'retired-' + sha256(key.encode()).hexdigest(), metadata={'purpose': 'retired'}, allow_reclaim=False)
        except PluginConflictError:
            pass
        description = plugin.host_describe_secret(namespace, key)
    if type(description) is not dict or (description.get('plugin_id'), description.get('namespace'), description.get('key')) != ('training-workspace', namespace, key) or type(description.get('revoked')) is not bool:
        raise WorkspaceProtocolError('workspace Git secret description differs')
    if description['revoked']:
        return True
    try:
        secret = plugin.host_resolve_secret(namespace, key)
    except KeyError:
        return True
    if secret.plugin_id != 'training-workspace' or secret.namespace != namespace or secret.key != key:
        raise WorkspaceProtocolError('workspace Git secret identity differs')
    if secret.claim_token:
        response = plugin.host_delete_claimed_secret(namespace, key, secret.claim_token, secret.claim_id, secret.claim_generation)
        if type(response) is not dict or set(response) != {'deleted', 'replayed', 'stale'} or any(type(value) is not bool for value in response.values()) or sum(response.values()) != 1 or response['stale']:
            raise WorkspaceProtocolError('workspace Git secret deletion differs')
        return True
    result = plugin.host_delete_secret(namespace, key)
    if type(result) is not bool:
        raise WorkspaceProtocolError('workspace Git secret deletion receipt differs')
    if result:
        return True
    try:
        plugin.host_resolve_secret(namespace, key)
    except KeyError:
        return True
    raise WorkspaceProtocolError('workspace Git secret is still active')


@dataclass(frozen=True, slots=True)
class ProvisioningKey:
    """持久密钥材料的受权引用。"""

    # 材料的 SecretRef。
    secret_ref: str
    # 公钥行（known_hosts 材料为空串）。
    public_key: str
    # 公钥指纹（known_hosts 材料为空串）。
    fingerprint: str
    # 认领令牌；repr=False 防止其出现在日志中。
    claim_token: str = field(repr=False)
    # 认领标识。
    claim_id: str
    # 认领世代号。
    claim_generation: int


@dataclass(frozen=True, slots=True)
class ProvisioningKeyMaterial:
    """单次 Git 绑定版本的三份密钥材料引用。"""

    # 交互式会话用的私钥材料。
    interactive: ProvisioningKey
    # 代码快照拉取用的私钥材料。
    snapshot: ProvisioningKey
    # SSH known_hosts 策略材料。
    known_hosts: ProvisioningKey


class WorkspaceProvisioningKeyStore:
    """通过宿主原子认领保存和恢复 Git 密钥材料。"""

    def __init__(self, *, claim: Callable[..., object], describe: Callable[..., object],
                 resolve: Callable[..., object], generate: Callable[..., WorkspaceDeployKeyPair],
                 retire: Callable[[str, str], bool]) -> None:
        """绑定宿主 Secret 端口与本插件密钥生成器。

        Args:
            claim: 原子认领密钥的回调。
            describe: 查询密钥描述的回调。
            resolve: 解析密钥明文的回调。
            generate: 生成部署密钥对的回调。
            retire: 撤销密钥的回调。

        Raises:
            TypeError: 任一依赖不可调用时抛出。
        """
        if not all(callable(item) for item in (claim, describe, resolve, generate, retire)):
            raise TypeError('workspace key material dependencies must be callable')
        self._claim = claim
        self._describe = describe
        self._resolve = resolve
        self._generate = generate
        self._retire = retire

    @staticmethod
    def _key(facts: ProvisioningFacts, epoch: int, suffix: str) -> str:
        """按绑定版本生成隔离的材料位置。

        Args:
            facts: 供给事实，提供工作区标识与绑定版本号。
            epoch: 材料世代号，须落在 1 到绑定版本号之间。
            suffix: 材料用途后缀。

        Returns:
            密钥键名，形如 <workspace-uuid>-<世代>-<用途>。

        Raises:
            WorkspaceProtocolError: 世代号越界时抛出。
        """
        if type(epoch) is not int or epoch < 1 or epoch > facts.binding_version:
            raise WorkspaceProtocolError('workspace key material epoch is invalid')
        return f'{facts.workspace_id}-{epoch}-{suffix}'

    @staticmethod
    def _metadata(facts: ProvisioningFacts, epoch: int, suffix: str) -> dict[str, object]:
        """生成不含私钥的材料归属元数据。"""
        return {'workspace_id': facts.workspace_id, 'project_id': facts.project_id,
            'repository_id': facts.repository_id, 'operation_id': facts.operation_id,
            'binding_id': facts.binding_id, 'owner_user_id': facts.owner_user_id,
            'material_epoch': epoch, 'purpose': suffix}

    def _read(self, facts: ProvisioningFacts, epoch: int, suffix: str, known_hosts: str) -> ProvisioningKey:
        """核对宿主保存的材料身份和检查点。

        Args:
            facts: 供给事实。
            epoch: 材料世代号。
            suffix: 材料用途后缀。
            known_hosts: 期望的 SSH known_hosts 内容。

        Returns:
            复验通过的密钥材料引用。

        Raises:
            WorkspaceProtocolError: 材料引用、归属、认领信息、快照或
                known_hosts 内容、私钥与公钥指纹不一致时抛出。
        """
        key = self._key(facts, epoch, suffix)
        token = 'workspace-key-' + sha256(f'{facts.binding_id}:{epoch}:{suffix}'.encode()).hexdigest()
        description = self._describe(_NAMESPACE, key)
        expected = self._metadata(facts, epoch, suffix)
        if type(description) is not dict or description.get('plugin_id') != 'training-workspace' or description.get('namespace') != _NAMESPACE or description.get('key') != key or description.get('revoked') is not False or description.get('expires_at') is not None:
            raise WorkspaceProtocolError('workspace key material reference differs')
        metadata = description.get('metadata')
        if type(metadata) is not dict or set(metadata) != set(expected) | {'public_key', 'fingerprint'} or any(type(metadata.get(k)) is not type(v) or metadata[k] != v for k, v in expected.items()):
            raise WorkspaceProtocolError('workspace key material ownership differs')
        value = self._resolve(_NAMESPACE, key)
        if value.plugin_id != 'training-workspace' or value.namespace != _NAMESPACE or value.key != key or value.claim_token != token or type(value.claim_id) is not str or str(UUID(value.claim_id)) != value.claim_id or type(value.claim_generation) is not int or value.claim_generation < 1 or type(value.value) is not str:
            raise WorkspaceProtocolError('workspace key material claim differs')
        private_key = value.value
        if suffix == 'snapshot':
            raw = json.loads(value.value)
            if type(raw) is not dict or set(raw) != {'kind', 'private_key', 'known_hosts'} or raw['kind'] != 'ssh_key' or raw['known_hosts'] != known_hosts:
                raise WorkspaceProtocolError('workspace snapshot key material differs')
            private_key = raw['private_key']
        if suffix == 'known-hosts':
            if value.value != known_hosts or metadata['public_key'] != '' or metadata['fingerprint'] != '':
                raise WorkspaceProtocolError('workspace SSH host policy changed')
        elif type(private_key) is not str or not private_key.startswith('-----BEGIN OPENSSH PRIVATE KEY-----\n') or type(metadata['public_key']) is not str or not metadata['public_key'].startswith('ssh-ed25519 ') or type(metadata['fingerprint']) is not str or not metadata['fingerprint'].startswith('SHA256:'):
            raise WorkspaceProtocolError('workspace key material is invalid')
        if suffix != 'known-hosts':
            validate_workspace_deploy_key_pair(private_key, metadata['public_key'], metadata['fingerprint'])
        return ProvisioningKey(f'plugin-secret://training-workspace/{_NAMESPACE}/{key}', metadata['public_key'],
            metadata['fingerprint'], token, value.claim_id, value.claim_generation)

    def _ensure(self, facts: ProvisioningFacts, suffix: str, known_hosts: str) -> ProvisioningKey:
        """首次认领材料，竞争时复用已保存的赢家。

        Args:
            facts: 供给事实。
            suffix: 材料用途后缀。
            known_hosts: 期望的 SSH known_hosts 内容。

        Returns:
            已保存并通过复验的密钥材料引用。

        Raises:
            WorkspaceProtocolError: 密钥生成器响应形态不符时抛出。
            PluginConflictError: 认领竞争失败且读回已保存材料也失败时抛出。
        """
        epoch = key_material_epoch(facts)
        key = self._key(facts, epoch, suffix)
        try:
            self._describe(_NAMESPACE, key)
        except KeyError:
            metadata = self._metadata(facts, epoch, suffix)
            if suffix == 'known-hosts':
                value = known_hosts
                metadata.update(public_key='', fingerprint='')
            else:
                pair = self._generate(comment=key)
                if type(pair) is not WorkspaceDeployKeyPair:
                    raise WorkspaceProtocolError('workspace key generator response differs')
                value = pair.private_key if suffix == 'interactive' else json.dumps({
                    'kind': 'ssh_key', 'private_key': pair.private_key, 'known_hosts': known_hosts,
                }, separators=(',', ':'))
                metadata.update(public_key=pair.public_key, fingerprint=pair.fingerprint)
            token = 'workspace-key-' + sha256(f'{facts.binding_id}:{epoch}:{suffix}'.encode()).hexdigest()
            try:
                self._claim(_NAMESPACE, key, value, token, metadata=metadata, allow_reclaim=False)
            except PluginConflictError as error:
                try:
                    return self._read(facts, epoch, suffix, known_hosts)
                except KeyError:
                    raise error
        return self._read(facts, epoch, suffix, known_hosts)

    def prepare(self, facts: ProvisioningFacts, known_hosts: str) -> ProvisioningKeyMaterial:
        """在调用原生 Key API 前保存完整材料。

        Args:
            facts: 供给事实，其部署密钥状态必须为 pending。
            known_hosts: 期望的 SSH known_hosts 内容，不可为空白。

        Returns:
            三份材料的引用集合。

        Raises:
            WorkspaceProtocolError: 事实类型、状态或 known_hosts 非法时抛出。
        """
        if type(facts) is not ProvisioningFacts or facts.deploy_key_state != 'pending' or type(known_hosts) is not str or not known_hosts.strip():
            raise WorkspaceProtocolError('workspace key preparation is invalid')
        return ProvisioningKeyMaterial(self._ensure(facts, 'interactive', known_hosts),
            self._ensure(facts, 'snapshot', known_hosts), self._ensure(facts, 'known-hosts', known_hosts))

    def retire(self, facts: ProvisioningFacts) -> None:
        """轮换前撤销旧材料，失败时保留原位置供重试。

        三份材料逐一尝试撤销，全部执行完毕后才抛出首个失败，
        以便后续重试仍能定位到未清理的位置。

        Args:
            facts: 供给事实，提供三份材料的 SecretRef。

        Raises:
            Exception: 任一材料的位置不符、撤销未完成或撤销调用失败时抛出首个异常。
        """
        failure: Exception | None = None
        for reference, suffix in ((facts.interactive_private_key_secret_ref, 'interactive'),
            (facts.snapshot_private_key_secret_ref, 'snapshot'), (facts.ssh_known_hosts_secret_ref, 'known-hosts')):
            if not reference:
                continue
            try:
                prefix = f'plugin-secret://training-workspace/{_NAMESPACE}/'
                key = reference.removeprefix(prefix)
                if not reference.startswith(prefix) or re.fullmatch(re.escape(facts.workspace_id) + r'(?:-[1-9][0-9]*)?-' + suffix, key) is None:
                    raise WorkspaceProtocolError('workspace key retirement location differs')
                if self._retire(_NAMESPACE, key) is not True:
                    raise WorkspaceProtocolError('workspace key retirement is incomplete')
            except Exception as error:
                if failure is None:
                    failure = error
        if failure is not None:
            raise failure

    def load(self, facts: ProvisioningFacts, known_hosts: str) -> ProvisioningKeyMaterial:
        """从绑定检查点恢复同一版本的材料。

        Args:
            facts: 供给事实，提供三份材料的 SecretRef 与公钥指纹。
            known_hosts: 期望的 SSH known_hosts 内容。

        Returns:
            复验通过的三份材料引用集合。

        Raises:
            WorkspaceProtocolError: 检查点位置、世代号、公钥指纹不一致或
                材料复验失败时抛出。
        """
        refs = ((facts.interactive_private_key_secret_ref, 'interactive'),
            (facts.snapshot_private_key_secret_ref, 'snapshot'), (facts.ssh_known_hosts_secret_ref, 'known-hosts'))
        keys: list[ProvisioningKey] = []
        epochs: set[int] = set()
        for reference, suffix in refs:
            match = re.fullmatch(re.escape(f'plugin-secret://training-workspace/{_NAMESPACE}/{facts.workspace_id}-') + r'([1-9][0-9]*)-' + re.escape(suffix), reference)
            if match is None:
                raise WorkspaceProtocolError('workspace key checkpoint location differs')
            epoch = int(match.group(1))
            epochs.add(epoch)
            keys.append(self._read(facts, epoch, suffix, known_hosts))
        if len(epochs) != 1 or (keys[0].public_key, keys[0].fingerprint, keys[1].public_key, keys[1].fingerprint) != (
            facts.interactive_public_key, facts.interactive_key_fingerprint, facts.snapshot_public_key, facts.snapshot_key_fingerprint,
        ):
            raise WorkspaceProtocolError('workspace key checkpoint material differs')
        return ProvisioningKeyMaterial(keys[0], keys[1], keys[2])
