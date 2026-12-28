"""工作区开通仓储：以绑定版本为围栏，编排部署密钥材料的预留、检查点与回收。

密钥材料的引用位置、公钥与授权标识都绑定到同一绑定代次，
任何原生副作用前后都要先落库检查点，保证中断后可恢复且不重复授权。
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from types import MappingProxyType
from typing import Mapping
from uuid import UUID

from src.plugin_sdk.data import (
    DataClient,
    DataTransaction,
    DataFilter,
    DataQuery,
    DataSort,
    PageDTO,
    RecordDTO,
    RecordKey,
    UpdateRecord,
)


def _uuid(value: object, field: str) -> str:
    """校验并规范化 UUID 字符串，非法取值抛出带字段名的错误。"""
    if type(value) is not str:
        raise ValueError(f"{field} 无效")
    try:
        normalized = str(UUID(value))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError(f"{field} 无效") from exc
    if normalized != value:
        raise ValueError(f"{field} 无效")
    return normalized


@dataclass(frozen=True)
class ProvisioningFacts:
    """一次工作区开通所需的全部事实快照：操作、工作区与 Git 绑定及密钥材料位置。"""

    operation_id: str
    operation_kind: str
    operation_state: str
    request: Mapping[str, object]
    workspace_id: str
    project_id: str
    owner_user_id: int
    workspace_name: str
    workspace_version: int
    workspace_desired_state: str
    repository_id: str
    default_branch: str
    binding_id: str
    binding_version: int
    interactive_private_key_secret_ref: str
    interactive_public_key: str
    interactive_key_fingerprint: str
    interactive_grant_id: str
    snapshot_private_key_secret_ref: str
    snapshot_public_key: str
    snapshot_key_fingerprint: str
    snapshot_grant_id: str
    ssh_known_hosts_secret_ref: str
    deploy_key_state: str


def key_material_epoch(facts: ProvisioningFacts) -> int:
    """读取三份材料位置共享的绑定代次。"""
    epochs: set[int] = set()
    for reference, suffix in (
        (facts.interactive_private_key_secret_ref, 'interactive'),
        (facts.snapshot_private_key_secret_ref, 'snapshot'),
        (facts.ssh_known_hosts_secret_ref, 'known-hosts'),
    ):
        match = re.fullmatch(re.escape(f'plugin-secret://training-workspace/workspace-git/{facts.workspace_id}-')
            + r'([1-9][0-9]*)-' + suffix, reference)
        if match is None or int(match.group(1)) > facts.binding_version:
            raise ValueError('workspace key material locations are invalid')
        epochs.add(int(match.group(1)))
    if len(epochs) != 1:
        raise ValueError('workspace key material locations differ')
    return epochs.pop()


class WorkspaceProvisioningRepository:
    """工作区开通仓储，封装事实读取与密钥材料各阶段的状态推进。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """绑定数据客户端，类型不符立即拒绝。"""
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        self.__data = data

    def get_facts(self, *, operation_id: object, workspace_id: object) -> ProvisioningFacts | None:
        """读取操作、工作区与 Git 绑定，合成开通事实快照。

        Args:
            operation_id: 开通操作标识。
            workspace_id: 目标工作区标识。

        Returns:
            开通事实快照；三者任一缺失时返回 None。

        Raises:
            ValueError: 标识非法、响应形态不符或身份版本不一致时抛出。
        """
        operation_identity = _uuid(operation_id, "operation_id")
        workspace_identity = _uuid(workspace_id, "workspace_id")
        operation = self.__data.repository("WorkspaceOperation").get(
            key=RecordKey(operation_identity),
        )
        workspace = self.__data.repository("Workspace").get(
            key=RecordKey(workspace_identity),
        )
        binding_page = self.__data.repository("WorkspaceGitBinding").list(DataQuery(
            filters=(DataFilter("workspace_id", "eq", workspace_identity),),
            ordering=(DataSort("id"),),
            page=1,
            page_size=1,
        ))
        if (
            type(binding_page) is not PageDTO
            or binding_page.total not in {0, 1}
            or len(binding_page.records) != binding_page.total
        ):
            raise ValueError("workspace provisioning binding 查询响应无效")
        binding = binding_page.records[0] if binding_page.records else None
        if operation is None or workspace is None or binding is None:
            return None
        if any(type(item) is not RecordDTO or item.created or item.relations for item in (operation, workspace, binding)):
            raise ValueError("workspace provisioning facts 响应无效")
        of, wf, bf = operation.fields, workspace.fields, binding.fields
        if of.get("workspace_id") != workspace_identity or bf.get("workspace_id") != workspace_identity:
            raise ValueError("workspace provisioning facts 身份不一致")
        owner = wf.get("owner_user_id")
        workspace_version = wf.get("version")
        binding_version = binding.version
        if type(owner) is not int or owner < 1 or type(workspace_version) is not int or workspace_version < 1:
            raise ValueError("workspace provisioning workspace 响应无效")
        if type(binding_version) is not int or binding_version < 1 or bf.get("repository_version") != binding_version:
            raise ValueError("workspace provisioning binding version 无效")
        request = of.get("request_json")
        if type(request) is not dict:
            raise ValueError("workspace provisioning request 无效")
        return ProvisioningFacts(
            operation_id=operation_identity,
            operation_kind=str(of.get("kind") or ""),
            operation_state=str(of.get("state") or ""),
            request=MappingProxyType(dict(request)),
            workspace_id=workspace_identity,
            project_id=_uuid(wf.get("project_id"), "project_id"),
            owner_user_id=owner,
            workspace_name=str(wf.get("name") or ""),
            workspace_version=workspace_version,
            workspace_desired_state=str(wf.get("desired_state") or ""),
            repository_id=_uuid(bf.get("code_repository_id"), "repository_id"),
            default_branch=str(bf.get("default_branch") or "main"),
            binding_id=_uuid(binding.key.id, "binding_id"),
            binding_version=binding_version,
            interactive_private_key_secret_ref=str(
                bf.get("interactive_private_key_secret_ref") or ""
            ),
            interactive_public_key=str(bf.get("interactive_public_key") or ""),
            interactive_key_fingerprint=str(
                bf.get("interactive_key_fingerprint") or ""
            ),
            interactive_grant_id=str(bf.get("interactive_grant_id") or ""),
            snapshot_private_key_secret_ref=str(
                bf.get("snapshot_private_key_secret_ref") or ""
            ),
            snapshot_public_key=str(bf.get("snapshot_public_key") or ""),
            snapshot_key_fingerprint=str(
                bf.get("snapshot_key_fingerprint") or ""
            ),
            snapshot_grant_id=str(bf.get("snapshot_grant_id") or ""),
            ssh_known_hosts_secret_ref=str(
                bf.get("ssh_known_hosts_secret_ref") or ""
            ),
            deploy_key_state=str(bf.get("deploy_key_state") or "pending"),
        )

    def checkpoint_deploy_keys(
        self,
        facts: ProvisioningFacts,
        *,
        interactive_private_key_secret_ref: str,
        interactive_public_key: str,
        interactive_key_fingerprint: str,
        interactive_grant_id: str,
        snapshot_private_key_secret_ref: str,
        snapshot_public_key: str,
        snapshot_key_fingerprint: str,
        snapshot_grant_id: str,
        ssh_known_hosts_secret_ref: str,
    ) -> None:
        """把已核对的密钥材料与授权标识写入绑定，并把状态推进为 active。

        Args:
            facts: 开通事实快照，部署密钥状态须为 pending。
            interactive_private_key_secret_ref: 交互私钥的密钥引用。
            interactive_public_key: 交互公钥。
            interactive_key_fingerprint: 交互密钥指纹。
            interactive_grant_id: 交互密钥的授权标识。
            snapshot_private_key_secret_ref: 快照私钥的密钥引用。
            snapshot_public_key: 快照公钥。
            snapshot_key_fingerprint: 快照密钥指纹。
            snapshot_grant_id: 快照密钥的授权标识。
            ssh_known_hosts_secret_ref: known_hosts 的密钥引用。

        Raises:
            ValueError: 事实状态非法、材料与已存内容不一致或响应不符时抛出。
        """
        if type(facts) is not ProvisioningFacts or facts.deploy_key_state != "pending":
            raise ValueError("workspace deploy key checkpoint facts 无效")
        if (interactive_private_key_secret_ref, interactive_public_key, interactive_key_fingerprint,
            snapshot_private_key_secret_ref, snapshot_public_key, snapshot_key_fingerprint, ssh_known_hosts_secret_ref) != (
            facts.interactive_private_key_secret_ref, facts.interactive_public_key, facts.interactive_key_fingerprint,
            facts.snapshot_private_key_secret_ref, facts.snapshot_public_key, facts.snapshot_key_fingerprint, facts.ssh_known_hosts_secret_ref,
        ):
            raise ValueError('workspace key grant differs from saved material')
        with self.__data.transaction() as transaction:
            self._guard_operation(transaction, facts)
            updated = transaction.repository("WorkspaceGitBinding").update(
                RecordKey(facts.binding_id),
                UpdateRecord({
                    "interactive_private_key_secret_ref": interactive_private_key_secret_ref,
                    "interactive_public_key": interactive_public_key,
                    "interactive_key_fingerprint": interactive_key_fingerprint,
                    "interactive_grant_id": interactive_grant_id,
                    "snapshot_private_key_secret_ref": snapshot_private_key_secret_ref,
                    "snapshot_public_key": snapshot_public_key,
                    "snapshot_key_fingerprint": snapshot_key_fingerprint,
                    "snapshot_grant_id": snapshot_grant_id,
                    "ssh_known_hosts_secret_ref": ssh_known_hosts_secret_ref,
                    "deploy_key_state": "active",
                }),
                expected_version=facts.binding_version,
            )
        if type(updated) is not RecordDTO or updated.version != facts.binding_version + 1:
            raise ValueError("workspace deploy key checkpoint 响应无效")
        fields = updated.fields
        if (
            fields.get("workspace_id") != facts.workspace_id
            or fields.get("deploy_key_state") != "active"
            or fields.get("interactive_grant_id") != interactive_grant_id
            or fields.get("snapshot_grant_id") != snapshot_grant_id
        ):
            raise ValueError("workspace deploy key checkpoint 响应不一致")

    @staticmethod
    def _guard_operation(transaction: DataTransaction, facts: ProvisioningFacts) -> None:
        """以操作版本围栏核对本次材料写入归属。"""
        operations = transaction.repository('WorkspaceOperation')
        operation = operations.get(key=RecordKey(facts.operation_id))
        workspace = transaction.repository('Workspace').get(key=RecordKey(facts.workspace_id))
        if operation is None or workspace is None or operation.fields['workspace_id'] != facts.workspace_id or operation.fields['kind'] != 'create' or operation.fields['state'] not in {'pending', 'running', 'succeeded'} or workspace.fields['project_id'] != facts.project_id or workspace.fields['owner_user_id'] != facts.owner_user_id or workspace.version != facts.workspace_version:
            raise ValueError('workspace provisioning intent changed')
        operations.update(operation.key, UpdateRecord({'request_json': operation.fields['request_json']}), expected_version=operation.version)

    def checkpoint_key_material(self, facts: ProvisioningFacts, *, interactive_ref: str, interactive_public_key: str,
            interactive_fingerprint: str, snapshot_ref: str, snapshot_public_key: str,
            snapshot_fingerprint: str, known_hosts_ref: str) -> None:
        """在原生调用前原子保存材料引用与公钥。"""
        if type(facts) is not ProvisioningFacts or facts.deploy_key_state != 'pending':
            raise ValueError('workspace key material checkpoint is invalid')
        key_material_epoch(facts)
        if (interactive_ref, snapshot_ref, known_hosts_ref) != (facts.interactive_private_key_secret_ref,
            facts.snapshot_private_key_secret_ref, facts.ssh_known_hosts_secret_ref):
            raise ValueError('workspace key material locations changed')
        with self.__data.transaction() as transaction:
            self._guard_operation(transaction, facts)
            transaction.repository('WorkspaceGitBinding').update(RecordKey(facts.binding_id), UpdateRecord({
                'interactive_private_key_secret_ref': interactive_ref, 'interactive_public_key': interactive_public_key,
                'interactive_key_fingerprint': interactive_fingerprint, 'interactive_grant_id': None,
                'snapshot_private_key_secret_ref': snapshot_ref, 'snapshot_public_key': snapshot_public_key,
                'snapshot_key_fingerprint': snapshot_fingerprint, 'snapshot_grant_id': None,
                'ssh_known_hosts_secret_ref': known_hosts_ref, 'deploy_key_state': 'pending',
            }), expected_version=facts.binding_version)

    def reserve_key_material(self, facts: ProvisioningFacts) -> None:
        """在任何宿主认领前持久化本代材料位置。"""
        if type(facts) is not ProvisioningFacts or facts.deploy_key_state != 'pending':
            raise ValueError('workspace key material reservation is invalid')
        prefix = f'plugin-secret://training-workspace/workspace-git/{facts.workspace_id}-{facts.binding_version}'
        with self.__data.transaction() as transaction:
            self._guard_operation(transaction, facts)
            transaction.repository('WorkspaceGitBinding').update(RecordKey(facts.binding_id), UpdateRecord({
                'interactive_private_key_secret_ref': prefix + '-interactive',
                'snapshot_private_key_secret_ref': prefix + '-snapshot',
                'ssh_known_hosts_secret_ref': prefix + '-known-hosts',
                'interactive_public_key': '', 'interactive_key_fingerprint': '', 'interactive_grant_id': None,
                'snapshot_public_key': '', 'snapshot_key_fingerprint': '', 'snapshot_grant_id': None,
            }), expected_version=facts.binding_version)

    def begin_key_retirement(self, facts: ProvisioningFacts) -> None:
        """在旧代密钥的外部撤销前取得绑定版本围栏。"""
        if type(facts) is not ProvisioningFacts or facts.deploy_key_state != 'pending':
            raise ValueError('workspace key retirement is invalid')
        with self.__data.transaction() as transaction:
            self._guard_operation(transaction, facts)
            transaction.repository('WorkspaceGitBinding').update(RecordKey(facts.binding_id),
                UpdateRecord({'deploy_key_state': 'pending'}), expected_version=facts.binding_version)

    def assert_key_cleanup_identity(self, facts: ProvisioningFacts) -> None:
        """在撤销原生密钥前，核实持久化的项目与仓库身份未变。"""
        page = self.__data.repository('WorkspaceGitBinding').list(DataQuery(
            filters=(DataFilter('workspace_id', 'eq', facts.workspace_id),),
            ordering=(DataSort('id'),), page_size=1))
        if type(page) is not PageDTO or page.total != 1 or len(page.records) != 1:
            raise ValueError('workspace key cleanup binding is unavailable')
        binding = page.records[0]
        if (str(binding.key.id) != facts.binding_id or binding.version != facts.binding_version
                or binding.fields.get('project_id') != facts.project_id
                or binding.fields.get('code_repository_id') != facts.repository_id
                or binding.fields.get('deploy_key_state') != facts.deploy_key_state):
            raise ValueError('workspace key cleanup identity changed')

    def request_key_cleanup(self, facts: ProvisioningFacts) -> None:
        """在补偿调用前持久化原绑定的回收意图与版本围栏。"""
        if type(facts) is not ProvisioningFacts or facts.deploy_key_state not in {'pending', 'active', 'verified'}:
            raise ValueError('workspace key cleanup intent is invalid')
        with self.__data.transaction() as transaction:
            self._guard_operation(transaction, facts)
            transaction.repository('WorkspaceGitBinding').update(RecordKey(facts.binding_id),
                UpdateRecord({'deploy_key_state': 'revoking'}), expected_version=facts.binding_version)

    def complete_key_cleanup(self, facts: ProvisioningFacts, *, revoked: bool = False) -> None:
        """仅在旧绑定所有材料已回收后清空旧检查点，允许后续重新授权准备。"""
        if type(facts) is not ProvisioningFacts or facts.deploy_key_state != 'revoking':
            raise ValueError('workspace key cleanup completion is invalid')
        with self.__data.transaction() as transaction:
            workspace = transaction.repository('Workspace').get(key=RecordKey(facts.workspace_id))
            operation = transaction.repository('WorkspaceOperation').get(key=RecordKey(facts.operation_id))
            bindings = transaction.repository('WorkspaceGitBinding')
            page = bindings.list(DataQuery(filters=(DataFilter('workspace_id', 'eq', facts.workspace_id),),
                ordering=(DataSort('id'),), page_size=1))
            if page.total != 1 or len(page.records) != 1:
                raise ValueError('workspace key cleanup binding is unavailable')
            binding = page.records[0]
            if (workspace is None or operation is None or binding is None
                    or workspace.fields['project_id'] != facts.project_id or workspace.fields['owner_user_id'] != facts.owner_user_id
                    or operation.fields['workspace_id'] != facts.workspace_id or operation.fields['kind'] != 'create'
                    or str(binding.key.id) != facts.binding_id
                    or binding.fields['workspace_id'] != facts.workspace_id or binding.fields['project_id'] != facts.project_id
                    or binding.fields['code_repository_id'] != facts.repository_id or binding.fields['deploy_key_state'] != 'revoking'):
                raise ValueError('workspace key cleanup identity changed')
            bindings.update(binding.key, UpdateRecord({
                'deploy_key_state': 'revoked' if revoked else 'pending',
                'interactive_private_key_secret_ref': '', 'interactive_public_key': '',
                'interactive_key_fingerprint': '', 'interactive_grant_id': None,
                'snapshot_private_key_secret_ref': '', 'snapshot_public_key': '',
                'snapshot_key_fingerprint': '', 'snapshot_grant_id': None, 'ssh_known_hosts_secret_ref': '',
            }), expected_version=facts.binding_version)

    def activate_binding(
        self,
        facts: ProvisioningFacts,
        *,
        https_clone_url: str,
        ssh_clone_url: str,
        default_branch: str,
        last_commit: str,
    ) -> None:
        """写入克隆地址与初始提交，把 Git 绑定推进为 active。

        Args:
            facts: 开通事实快照。
            https_clone_url: HTTPS 克隆地址。
            ssh_clone_url: SSH 克隆地址。
            default_branch: 默认分支名。
            last_commit: 初始提交摘要。

        Raises:
            TypeError: 事实快照类型非法时抛出。
            ValueError: 绑定激活响应无效或不一致时抛出。
        """
        if type(facts) is not ProvisioningFacts:
            raise TypeError("facts 无效")
        updated = self.__data.repository("WorkspaceGitBinding").update(
            RecordKey(facts.binding_id),
            UpdateRecord({
                "https_clone_url": https_clone_url,
                "ssh_clone_url": ssh_clone_url,
                "default_branch": default_branch,
                "checkout_ref": default_branch,
                "initial_commit": last_commit,
                "last_push_commit": last_commit,
                "state": "active",
            }),
            expected_version=facts.binding_version,
        )
        if type(updated) is not RecordDTO or updated.version != facts.binding_version + 1:
            raise ValueError("workspace Git binding 激活响应无效")
        fields = updated.fields
        if (
            fields.get("workspace_id") != facts.workspace_id
            or fields.get("state") != "active"
            or fields.get("https_clone_url") != https_clone_url
            or fields.get("repository_version") != facts.binding_version + 1
        ):
            raise ValueError("workspace Git binding 激活响应不一致")


__all__ = ("ProvisioningFacts", "WorkspaceProvisioningRepository")
