"""工作区代码仓库供给服务：远端仓库、部署密钥与绑定的幂等收敛。"""
from __future__ import annotations

import uuid
from hashlib import sha256
from collections.abc import Callable, Mapping
from urllib.parse import urlsplit

from ..exceptions import WorkspaceConflictError, WorkspaceProtocolError, WorkspaceForbidden
from ..repositories import WorkspaceProvisioningRepository
from ..repositories.provisioning import ProvisioningFacts, key_material_epoch
from .provisioning_key_material import WorkspaceProvisioningKeyStore
from .external_url import is_https_or_loopback_http
from .editor_repository import EditorRepository
from .code_access import ProjectCodeAccessDenied


_TASK_FIELDS = frozenset({
    "operation_id",
    "workspace_id",
    "kind",
    "workspace_version",
})
_REMOTE_FIELDS = frozenset({
    "owner_plugin_id",
    "project_id",
    "code_repository_id",
    "organization_name",
    "repository_name",
    "default_branch",
    "https_clone_url",
    "ssh_clone_url",
    "state",
    "last_commit",
    "webhook_ready",
})
_CORE_FIELDS = frozenset({
    "id",
    "project_id",
    "url",
    "credential_ref",
    "default_branch",
    "status",
})
_CORE_ALLOWED_FIELDS = _CORE_FIELDS | frozenset({"created_at", "updated_at", "web_url"})
_DEPLOY_KEY_FIELDS = frozenset({
    "grant_id",
    "code_repository_id",
    "consumer_resource_id",
    "purpose",
    "access",
    "fingerprint",
    "state",
    "ssh_known_hosts",
})


def _canonical_uuid(value: object, field: str) -> str:
    """校验字段值是规范形式的 UUID 字符串。

    Args:
        value: 待校验的值。
        field: 字段名，用于错误信息定位。

    Returns:
        规范形式的 UUID 字符串。

    Raises:
        WorkspaceProtocolError: 值非字符串、不是 UUID 或未采用规范形式时抛出。
    """
    if not isinstance(value, str):
        raise WorkspaceProtocolError(f"{field} must be a UUID")
    try:
        normalized = str(uuid.UUID(value))
    except ValueError as exc:
        raise WorkspaceProtocolError(f"{field} must be a UUID") from exc
    if normalized != value:
        raise WorkspaceProtocolError(f"{field} must be canonical")
    return value


def _valid_clone_urls(
    https_clone_url: object,
    ssh_clone_url: object,
    *,
    allow_portable_e2e_git_http: bool = False,
) -> bool:
    """校验 SCM 返回的 clone URL 对（https + ssh 必须同配合法）。

    https URL 走统一的外部 URL 校验；开关显式开启的本机 Docker 验收链路
    额外放行精确临时域名的 loopback http 高端口（见 external_url），生产
    默认关闭，行为与严格规则完全一致。

    Args:
        https_clone_url: SCM 返回的 HTTPS clone 地址。
        ssh_clone_url: SCM 返回的 SSH clone 地址。
        allow_portable_e2e_git_http: 是否放行 portable 验收用的回环 HTTP。

    Returns:
        两个地址同时满足各自协议约束时返回 True，否则返回 False。
    """
    https_url = urlsplit(str(https_clone_url or ""))
    https_valid = (
        is_https_or_loopback_http(
            https_url,
            allow_portable_e2e_git_http=allow_portable_e2e_git_http,
        )
        and not https_url.query
        and not https_url.fragment
    )
    ssh_url = urlsplit(str(ssh_clone_url or ""))
    return (
        https_valid
        and ssh_url.scheme == "ssh"
        and bool(ssh_url.hostname)
        and ssh_url.password is None
        and not ssh_url.query
        and not ssh_url.fragment
    )


class WorkspaceProvisioningService:
    """把工作区供给请求收敛为可用的远端仓库、部署密钥与代码绑定。"""

    def __init__(
        self,
        repository: WorkspaceProvisioningRepository,
        *,
        create_remote_repository: Callable[[dict[str, object]], object],
        register_code_repository: Callable[[dict[str, object]], object],
        ensure_deploy_key: Callable[[dict[str, object]], object],
        revoke_deploy_key: Callable[[dict[str, object]], object],
        key_store: WorkspaceProvisioningKeyStore,
        get_deploy_key_policy: Callable[[dict[str, object]], object],
        get_deploy_key_status: Callable[[dict[str, object]], object],
        begin_operation: Callable[..., object],
        complete_create: Callable[..., dict[str, object]],
        enqueue_membership: Callable[[str, int, str, str], object],
        require_code_access: Callable[[str, int], int],
        get_remote_repository: Callable[[dict[str, object]], object] | None = None,
        resolve_editor_repository: Callable[[str, int, str], EditorRepository] | None = None,
        allow_portable_e2e_git_http: Callable[[], bool] | None = None,
    ) -> None:
        """注入仓储、SCM 回调、密钥存储与代码访问校验依赖。

        Args:
            repository: 供给仓储。
            create_remote_repository: 创建远端仓库的回调。
            register_code_repository: 向 training-core 登记仓库的回调。
            ensure_deploy_key: 确认部署密钥的回调。
            revoke_deploy_key: 撤销部署密钥的回调。
            key_store: 密钥材料存储。
            get_deploy_key_policy: 查询部署密钥策略的回调。
            get_deploy_key_status: 查询部署密钥状态的回调。
            begin_operation: 开启供给操作的回调。
            complete_create: 完成创建操作的回调。
            enqueue_membership: 投递成员同步任务的回调。
            require_code_access: 校验代码访问权限的回调。
            get_remote_repository: 可选的查询既有远端仓库回调。
            resolve_editor_repository: 可选的解析项目仓库绑定回调。
            allow_portable_e2e_git_http: 可选的 portable 验收开关解析回调。

        Raises:
            TypeError: 仓储或密钥存储类型不符，或任一必需依赖不可调用时抛出。
        """
        if type(repository) is not WorkspaceProvisioningRepository:
            raise TypeError("repository must be WorkspaceProvisioningRepository")
        if not all(callable(item) for item in (
            create_remote_repository, register_code_repository,
            ensure_deploy_key, revoke_deploy_key, get_deploy_key_policy, get_deploy_key_status,
            begin_operation, complete_create, enqueue_membership, require_code_access,
        )):
            raise TypeError("provisioning dependencies are invalid")
        self._repository = repository
        self._create_remote_repository = create_remote_repository
        self._register_code_repository = register_code_repository
        self._ensure_deploy_key = ensure_deploy_key
        self._revoke_deploy_key = revoke_deploy_key
        if type(key_store) is not WorkspaceProvisioningKeyStore:
            raise TypeError('key_store must be WorkspaceProvisioningKeyStore')
        self._key_store = key_store
        self._get_deploy_key_policy = get_deploy_key_policy
        self._get_deploy_key_status = get_deploy_key_status
        self._begin_operation = begin_operation
        self._complete_create = complete_create
        self._enqueue_membership = enqueue_membership
        self._require_code_access = require_code_access
        if get_remote_repository is not None and not callable(get_remote_repository) or resolve_editor_repository is not None and not callable(resolve_editor_repository):
            raise TypeError('project repository dependencies are invalid')
        self._get_remote_repository = get_remote_repository
        self._resolve_editor_repository = resolve_editor_repository
        if allow_portable_e2e_git_http is not None and not callable(allow_portable_e2e_git_http):
            raise TypeError('portable E2E git http resolver is invalid')
        self._allow_portable_e2e_git_http = allow_portable_e2e_git_http

    def process(self, payload: object, *, deploy_key_migration: bool = False) -> dict[str, object]:
        """处理一次供给任务，幂等收敛到仓库可用与绑定生效。

        Args:
            payload: 任务载荷，须含 operation_id、workspace_id、kind 与
                workspace_version。
            deploy_key_migration: 为 True 时按部署密钥迁移语义处理，
                只收敛已 revoked 的密钥状态。

        Returns:
            含 workspace 与 operation 的结果字典，按分支可能附带
            superseded_by_delete、deploy_key_cleanup 或 deploy_key_migrated 标志。

        Raises:
            WorkspaceProtocolError: 载荷字段、任务类别、仓库来源、SCM 响应或
                clone URL 非法时抛出。
            WorkspaceConflictError: 供给事实不可用、被删除流程接管或密钥状态
                冲突时抛出。
            WorkspaceForbidden: 代码访问校验失败时抛出。
        """
        if not isinstance(payload, Mapping) or set(payload) != _TASK_FIELDS:
            raise WorkspaceProtocolError("provisioning task fields are invalid")
        data = dict(payload)
        operation_id = _canonical_uuid(data["operation_id"], "operation_id")
        workspace_id = _canonical_uuid(data["workspace_id"], "workspace_id")
        if data["kind"] != "create":
            raise WorkspaceProtocolError("provisioning task kind is invalid")
        version = data["workspace_version"]
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise WorkspaceProtocolError("provisioning workspace version is invalid")

        facts = self._repository.get_facts(
            operation_id=operation_id,
            workspace_id=workspace_id,
        )
        if facts is None:
            raise WorkspaceConflictError("workspace provisioning facts are unavailable")
        if facts.operation_kind != "create":
            raise WorkspaceProtocolError("workspace operation kind is invalid")
        if facts.workspace_desired_state == "deleted" and facts.deploy_key_state != 'revoking':
            # 删除流程已接管 teardown：create 收敛重跑不得对已吊销的密钥重新
            # ensure（会把绑定行复活为 active 并误判 create 成功），密钥/秘密/
            # 卷的回收全部归 delete 操作。revoking 排空期走下方持久化清理分支。
            if facts.operation_state == "succeeded":
                return {'workspace': {'id': facts.workspace_id, 'version': facts.workspace_version},
                        'operation': {'id': facts.operation_id, 'state': facts.operation_state},
                        'superseded_by_delete': True}
            raise WorkspaceConflictError("workspace provisioning superseded by delete")
        if deploy_key_migration and facts.deploy_key_state == 'revoked':
            return {'workspace': {'id': facts.workspace_id, 'version': facts.workspace_version},
                    'operation': {'id': facts.operation_id, 'state': facts.operation_state}, 'deploy_key_cleanup': True}
        if deploy_key_migration and (facts.operation_state == 'succeeded' or facts.deploy_key_state == 'revoking'):
            try:
                self._require_code_access(facts.project_id, facts.owner_user_id)
            except ProjectCodeAccessDenied as denied:
                self._repository.assert_key_cleanup_identity(facts)
                if facts.deploy_key_state == 'revoking':
                    self._cleanup_deploy_key_material(facts, denied_version=denied.membership_version)
                else:
                    self._request_deploy_key_cleanup(facts, denied_version=denied.membership_version)
                return {'workspace': {'id': facts.workspace_id, 'version': facts.workspace_version},
                        'operation': {'id': facts.operation_id, 'state': facts.operation_state}, 'deploy_key_cleanup': True}
        if facts.deploy_key_state == 'revoking':
            self._cleanup_deploy_key_material(facts)
            return {'workspace': {'id': facts.workspace_id, 'version': facts.workspace_version},
                    'operation': {'id': facts.operation_id, 'state': facts.operation_state}, 'deploy_key_cleanup': True}
        self._require_code_access(facts.project_id, facts.owner_user_id)
        migrate_completed_workspace = facts.operation_state == "succeeded"
        if facts.operation_state not in {"pending", "running", "succeeded"}:
            raise WorkspaceConflictError("workspace provisioning operation is unavailable")
        if not migrate_completed_workspace:
            self._begin_operation(
                operation_id=operation_id,
                workspace_id=workspace_id,
                expected_version=version,
            )

        request = dict(facts.request)
        repository_name = str(request.get("repository_name") or "")
        source = request.get('repository_source', 'new')
        if type(source) is not str or source not in {'new', 'project'}:
            raise WorkspaceProtocolError('workspace repository source is invalid')
        selected: EditorRepository | None = None
        if source == 'project':
            if self._get_remote_repository is None or self._resolve_editor_repository is None:
                raise WorkspaceProtocolError('project repository dependencies are unavailable')
            selected = self._resolve_editor_repository(facts.project_id, facts.owner_user_id, facts.repository_id)
            if type(selected) is not EditorRepository or (selected.project_id, selected.user_id, selected.repository_id, selected.name, selected.default_branch) != (facts.project_id, facts.owner_user_id, facts.repository_id, repository_name, facts.default_branch):
                raise WorkspaceProtocolError('project repository selection differs from persisted intent')
            remote = self._get_remote_repository({'actor': {'user_id': facts.owner_user_id},
                'project_id': facts.project_id, 'code_repository_id': facts.repository_id})
        else:
            remote = self._create_remote_repository({
                "actor": {"user_id": facts.owner_user_id},
                "project_id": facts.project_id,
                "project_display_name": str(request.get("project_display_name") or facts.project_id),
                "code_repository_id": facts.repository_id,
                "repository_name": repository_name,
                "description": f"Workspace {facts.workspace_name}",
                "default_branch": facts.default_branch,
            })
        if not isinstance(remote, Mapping) or set(remote) != _REMOTE_FIELDS:
            raise WorkspaceProtocolError("SCM repository response fields are invalid")
        remote = dict(remote)
        if (
            str(remote["project_id"]) != facts.project_id
            or str(remote["code_repository_id"]) != facts.repository_id
            or remote["state"] != "active"
            or remote["webhook_ready"] is not True
        ):
            raise WorkspaceProtocolError("SCM repository response identity is invalid")
        https_clone_url = str(remote["https_clone_url"] or "")
        ssh_clone_url = str(remote["ssh_clone_url"] or "")
        if not _valid_clone_urls(
            https_clone_url,
            ssh_clone_url,
            allow_portable_e2e_git_http=(
                self._allow_portable_e2e_git_http()
                if self._allow_portable_e2e_git_http is not None
                else False
            ),
        ):
            raise WorkspaceProtocolError("SCM repository clone URLs are invalid")
        # 授权边界是仓库身份（Gitea 组织+名称唯一，再加默认分支）：克隆地址是
        # 「部署设置 × 身份」的派生值，ssh_domain/public_url 等设置变更后合法
        # 漂移，这里不做快照比对——地址以下方实时远端值为准并收敛持久化副本。
        if selected is not None and (
            remote['owner_plugin_id'] != 'training-workspace'
            or remote['repository_name'] != selected.name
            or remote['default_branch'] != selected.default_branch
        ):
            raise WorkspaceProtocolError('SCM repository differs from authorized project binding')

        issued_keys = facts.deploy_key_state not in {'active', 'verified'}
        if issued_keys:
            self._provision_deploy_keys(facts, ssh_clone_url)
            refreshed = self._repository.get_facts(
                operation_id=operation_id,
                workspace_id=workspace_id,
            )
            if refreshed is None:
                raise WorkspaceConflictError("workspace deploy key facts are unavailable")
            facts = refreshed
        self._validate_active_deploy_keys(facts)
        try:
            self._require_code_access(facts.project_id, facts.owner_user_id)
        except Exception as error:
            if issued_keys or isinstance(error, WorkspaceForbidden):
                self._request_deploy_key_cleanup(facts)
            raise

        # 新仓库与既有项目仓库统一走幂等登记：training-core 侧按 external_id
        # 幂等，克隆地址漂移（部署设置变更）时以实时远端值收敛其持久化副本。
        self._register_new_repository(facts, remote, https_clone_url, ssh_clone_url)
        if selected is not None:
            try:
                refreshed = self._resolve_editor_repository(facts.project_id, facts.owner_user_id, facts.repository_id)
                # TOCTOU 复核同样按身份：URL 已收敛为实时值，整体快照比对会
                # 把合法的设置漂移误判为仓库被替换。
                if (refreshed.project_id, refreshed.user_id, refreshed.repository_id, refreshed.name, refreshed.default_branch) != (
                    selected.project_id, selected.user_id, selected.repository_id, selected.name, selected.default_branch
                ):
                    raise WorkspaceConflictError('project repository changed during provisioning')
            except Exception:
                if issued_keys:
                    self._request_deploy_key_cleanup(facts)
                raise

        self._repository.activate_binding(
            facts,
            https_clone_url=https_clone_url,
            ssh_clone_url=ssh_clone_url,
            default_branch=str(remote["default_branch"]),
            last_commit=str(remote["last_commit"] or ""),
        )
        self._enqueue_membership(
            facts.project_id, facts.owner_user_id, facts.repository_id, facts.workspace_id
        )
        if migrate_completed_workspace:
            return {
                "workspace": {
                    "id": facts.workspace_id,
                    "version": facts.workspace_version,
                },
                "operation": {"id": facts.operation_id, "state": "succeeded"},
                "deploy_key_migrated": True,
            }
        return self._complete_create(
            operation_id=operation_id,
            workspace_id=workspace_id,
            expected_version=version,
            result={"provisioned": True},
        )

    def _register_new_repository(self, facts, remote, https_clone_url: str, ssh_clone_url: str) -> None:
        """把远端仓库信息幂等登记到 training-core 并核对回执身份。

        Args:
            facts: 供给事实。
            remote: SCM 返回的远端仓库字段。
            https_clone_url: HTTPS clone 地址。
            ssh_clone_url: SSH clone 地址。

        Raises:
            WorkspaceProtocolError: 登记回执的字段集合或身份与事实不一致时抛出。
        """
        core = self._register_code_repository({
            "actor": {
                "user_id": facts.owner_user_id,
                "username": f"user-{facts.owner_user_id}",
                "is_superuser": False,
            },
            "project_id": facts.project_id,
            "repository_id": facts.repository_id,
            "url": ssh_clone_url,
            "web_url": https_clone_url.removesuffix('.git'),
            "default_branch": str(remote["default_branch"]),
        })
        if (
            not isinstance(core, Mapping)
            or set(core) - _CORE_ALLOWED_FIELDS
            or not _CORE_FIELDS <= set(core)
        ):
            raise WorkspaceProtocolError("training repository response fields are invalid")
        if (
            str(core["id"]) != facts.repository_id
            or str(core["project_id"]) != facts.project_id
            or str(core["url"]) != ssh_clone_url
            or core["status"] != "active"
            or core.get('web_url') != https_clone_url.removesuffix('.git')
        ):
            raise WorkspaceProtocolError("training repository response identity is invalid")


    def _provision_deploy_keys(self, facts: ProvisioningFacts, ssh_clone_url: str) -> None:
        """保存材料检查点后确认原生只读与交互密钥。

        Args:
            facts: 供给事实，其部署密钥状态必须为 pending。
            ssh_clone_url: 用于核对策略的 SSH clone 地址。

        Raises:
            WorkspaceProtocolError: 策略、密钥状态或 SSH host 策略与预期不一致时抛出。
            WorkspaceConflictError: 密钥状态非法、退役或检查点被并发改变，
                或撤销仍在进行时抛出。
            WorkspaceForbidden: 代码访问校验失败时抛出。
        """
        if facts.deploy_key_state != 'pending':
            raise WorkspaceConflictError('workspace deploy key state is invalid')
        policy = self._get_deploy_key_policy({'actor': {'user_id': facts.owner_user_id},
            'project_id': facts.project_id, 'code_repository_id': facts.repository_id})
        if type(policy) is not dict or set(policy) != {'project_id', 'code_repository_id', 'ssh_clone_url', 'ssh_known_hosts'} or (
            policy['project_id'], policy['code_repository_id'], policy['ssh_clone_url'],
        ) != (facts.project_id, facts.repository_id, ssh_clone_url) or type(policy['ssh_known_hosts']) is not str or not policy['ssh_known_hosts'].strip() or len(policy['ssh_known_hosts']) > 65535:
            raise WorkspaceProtocolError('workspace deploy key policy differs')
        known_hosts = policy['ssh_known_hosts']
        saved = all((facts.interactive_private_key_secret_ref, facts.interactive_public_key,
            facts.interactive_key_fingerprint, facts.snapshot_private_key_secret_ref,
            facts.snapshot_public_key, facts.snapshot_key_fingerprint, facts.ssh_known_hosts_secret_ref)) and not (
            facts.interactive_grant_id or facts.snapshot_grant_id)
        if saved:
            try:
                key_material_epoch(facts)
            except ValueError:
                saved = False
        if not saved:
            references = (facts.interactive_private_key_secret_ref, facts.snapshot_private_key_secret_ref,
                facts.ssh_known_hosts_secret_ref)
            reserved = False
            if all(references) and not (facts.interactive_grant_id or facts.snapshot_grant_id):
                try:
                    key_material_epoch(facts)
                    reserved = True
                except ValueError:
                    pass
            if not reserved:
                if any(references):
                    self._repository.begin_key_retirement(facts)
                    current = self._repository.get_facts(operation_id=facts.operation_id, workspace_id=facts.workspace_id)
                    if current is None or current.binding_version != facts.binding_version + 1:
                        raise WorkspaceConflictError('workspace key retirement changed')
                    facts = current
                    self._retire_deploy_key_material(facts)
                self._require_code_access(facts.project_id, facts.owner_user_id)
                self._repository.reserve_key_material(facts)
                current = self._repository.get_facts(operation_id=facts.operation_id, workspace_id=facts.workspace_id)
                if current is None or current.binding_version != facts.binding_version + 1:
                    raise WorkspaceConflictError('workspace key reservation changed')
                facts = current
            material = self._key_store.prepare(facts, known_hosts)
            self._require_code_access(facts.project_id, facts.owner_user_id)
            self._repository.checkpoint_key_material(facts,
                interactive_ref=material.interactive.secret_ref, interactive_public_key=material.interactive.public_key,
                interactive_fingerprint=material.interactive.fingerprint, snapshot_ref=material.snapshot.secret_ref,
                snapshot_public_key=material.snapshot.public_key, snapshot_fingerprint=material.snapshot.fingerprint,
                known_hosts_ref=material.known_hosts.secret_ref)
            current = self._repository.get_facts(operation_id=facts.operation_id, workspace_id=facts.workspace_id)
            if current is None or current.binding_version != facts.binding_version + 1:
                raise WorkspaceConflictError('workspace key checkpoint changed')
            facts = current
        material = self._key_store.load(facts, known_hosts)
        ensured: dict[str, dict[str, object]] = {}
        for purpose, access, key in (
            ('interactive_git', 'write', material.interactive),
            ('training_snapshot', 'read', material.snapshot),
        ):
            self._require_code_access(facts.project_id, facts.owner_user_id)
            current = self._repository.get_facts(operation_id=facts.operation_id, workspace_id=facts.workspace_id)
            if current != facts or current.operation_state not in {'pending', 'running', 'succeeded'}:
                raise WorkspaceConflictError('workspace key provisioning intent changed')
            identity = {'actor': {'user_id': facts.owner_user_id}, 'project_id': facts.project_id,
                'code_repository_id': facts.repository_id, 'consumer_resource_id': facts.workspace_id, 'purpose': purpose}
            from src.plugin_sdk.errors import PluginNotFoundError
            try:
                previous = self._get_deploy_key_status(identity)
            except PluginNotFoundError as error:
                if error.code != 'scm.deploy_key_not_found':
                    raise
                previous = None
            if previous is not None:
                if type(previous) is not dict or set(previous) != _DEPLOY_KEY_FIELDS or (
                    previous['code_repository_id'], previous['consumer_resource_id'], previous['purpose'], previous['access'],
                ) != (facts.repository_id, facts.workspace_id, purpose, access) or previous['state'] not in {'active', 'revoking', 'revoked'}:
                    raise WorkspaceProtocolError('workspace deploy key status differs')
                if previous['state'] == 'revoking':
                    raise WorkspaceConflictError('workspace deploy key revocation is pending')
                if previous['state'] == 'active' and previous['fingerprint'] != key.fingerprint:
                    self._revoke_deploy_key({**identity, 'reason': 'workspace key material replaced',
                        'idempotency_key': f'workspace-key-replace:{facts.binding_id}:{facts.binding_version}:{purpose}'})
                    raise WorkspaceConflictError('workspace deploy key revocation is pending')
            response = self._ensure_deploy_key({**identity, 'access': access, 'public_key': key.public_key,
                'idempotency_key': f'workspace-deploy-key:{facts.workspace_id}:{purpose}'})
            ensured[purpose] = self._deploy_key_response(response, facts=facts, purpose=purpose,
                access=access, local_fingerprint=key.fingerprint)
            if ensured[purpose]['ssh_known_hosts'] != known_hosts:
                raise WorkspaceProtocolError('workspace SSH host policy changed')
        self._repository.checkpoint_deploy_keys(facts,
            interactive_private_key_secret_ref=material.interactive.secret_ref,
            interactive_public_key=material.interactive.public_key, interactive_key_fingerprint=material.interactive.fingerprint,
            interactive_grant_id=str(ensured['interactive_git']['grant_id']),
            snapshot_private_key_secret_ref=material.snapshot.secret_ref,
            snapshot_public_key=material.snapshot.public_key, snapshot_key_fingerprint=material.snapshot.fingerprint,
            snapshot_grant_id=str(ensured['training_snapshot']['grant_id']),
            ssh_known_hosts_secret_ref=material.known_hosts.secret_ref)

    def _request_deploy_key_cleanup(self, facts: ProvisioningFacts, *, denied_version: int | None = None) -> None:
        """先登记回收事实，再尝试原生撤销，失败交给现有迁移任务接续。

        Args:
            facts: 供给事实。
            denied_version: 可选的越权成员版本号，用于在撤销回执中标明身份。

        Raises:
            WorkspaceConflictError: 回收意图被并发改变时抛出。
        """
        self._repository.request_key_cleanup(facts)
        current = self._repository.get_facts(operation_id=facts.operation_id, workspace_id=facts.workspace_id)
        if current is None or current.binding_version != facts.binding_version + 1 or current.deploy_key_state != 'revoking':
            raise WorkspaceConflictError('workspace key cleanup intent changed')
        self._cleanup_deploy_key_material(current, denied_version=denied_version)

    def _cleanup_deploy_key_material(self, facts: ProvisioningFacts, *, denied_version: int | None = None) -> None:
        """按已持久化的旧绑定回收密钥，不要求已撤权用户重新获得编辑权。

        Args:
            facts: 供给事实。
            denied_version: 可选的越权成员版本号；给定时表示回收由撤权触发。
        """
        self._retire_deploy_key_material(facts, require_access=False, denied_version=denied_version)
        self._repository.complete_key_cleanup(facts, revoked=denied_version is not None)

    def _retire_deploy_key_material(self, facts: ProvisioningFacts, *, require_access: bool = True, denied_version: int | None = None) -> None:
        """确认旧原生密钥撤销后回收原材料，原位置保留到全部完成。

        Args:
            facts: 供给事实。
            require_access: 是否在撤销前校验代码访问权限。
            denied_version: 可选的越权成员版本号，会并入幂等键与撤销请求。

        Raises:
            Exception: 任一用途的撤销回执身份或状态不符时抛出首个异常。
        """
        retirement = sha256(':'.join((facts.interactive_private_key_secret_ref, facts.interactive_public_key,
            facts.snapshot_private_key_secret_ref, facts.snapshot_public_key, facts.ssh_known_hosts_secret_ref)).encode()).hexdigest()[:24]
        failure: Exception | None = None
        for purpose, access, public_key in (('interactive_git', 'write', facts.interactive_public_key),
            ('training_snapshot', 'read', facts.snapshot_public_key)):
            try:
                if require_access:
                    self._require_code_access(facts.project_id, facts.owner_user_id)
                response = self._revoke_deploy_key({'actor': {'user_id': facts.owner_user_id},
                    'project_id': facts.project_id, 'code_repository_id': facts.repository_id,
                    'consumer_resource_id': facts.workspace_id, 'purpose': purpose, 'access': access,
                    'public_key': public_key, 'reason': 'workspace key material replaced',
                    'idempotency_key': f'workspace-material-retire:{facts.binding_id}:{retirement}:{purpose}' + (f':{denied_version}' if denied_version is not None else ''),
                    **({'membership_user_id': facts.owner_user_id, 'membership_version': denied_version, 'membership_action': 'revoke'} if denied_version is not None else {})})
                if type(response) is not dict or set(response) != _DEPLOY_KEY_FIELDS or (
                    response['code_repository_id'], response['consumer_resource_id'], response['purpose'], response['access'],
                ) != (facts.repository_id, facts.workspace_id, purpose, access):
                    raise WorkspaceProtocolError('workspace key retirement response differs')
                _canonical_uuid(response['grant_id'], 'grant_id')
                if response['state'] == 'revoking':
                    raise WorkspaceConflictError('workspace deploy key revocation is pending')
                if response['state'] != 'revoked':
                    raise WorkspaceProtocolError('workspace key retirement state differs')
            except Exception as error:
                if failure is None:
                    failure = error
        if failure is not None:
            raise failure
        self._key_store.retire(facts)

    @staticmethod
    def _deploy_key_response(
        value: object,
        *,
        facts,
        purpose: str,
        access: str,
        local_fingerprint: str,
    ) -> dict[str, object]:
        """校验 SCM 部署密钥回执的字段集合与身份一致性。

        Args:
            value: 部署密钥回调的返回值。
            facts: 供给事实，提供仓库与工作区标识。
            purpose: 期望的密钥用途。
            access: 期望的访问级别。
            local_fingerprint: 本地材料指纹，用于比对回执指纹。

        Returns:
            校验通过的部署密钥回执字典。

        Raises:
            WorkspaceProtocolError: 字段集合、身份、状态、指纹或 known_hosts
                不合法时抛出。
        """
        if not isinstance(value, Mapping) or set(value) != _DEPLOY_KEY_FIELDS:
            raise WorkspaceProtocolError("SCM deploy key response fields are invalid")
        response = dict(value)
        if (
            str(response["code_repository_id"]) != facts.repository_id
            or str(response["consumer_resource_id"]) != facts.workspace_id
            or response["purpose"] != purpose
            or response["access"] != access
            or response["state"] != "active"
            or response["fingerprint"] != local_fingerprint
        ):
            raise WorkspaceProtocolError("SCM deploy key response identity is invalid")
        _canonical_uuid(response["grant_id"], "grant_id")
        known_hosts = str(response["ssh_known_hosts"] or "")
        if not known_hosts or len(known_hosts) > 65535:
            raise WorkspaceProtocolError("SCM SSH known_hosts response is invalid")
        return response

    @staticmethod
    def _validate_active_deploy_keys(facts) -> None:
        """校验生效绑定的密钥材料引用与公钥指纹齐备且形态合法。

        Args:
            facts: 供给事实。

        Raises:
            WorkspaceConflictError: 部署密钥状态非 active/verified，或任一
                引用前缀、公钥、指纹形态不符时抛出。
            WorkspaceProtocolError: 授权标识不是规范 UUID 时抛出。
        """
        refs = (
            facts.interactive_private_key_secret_ref,
            facts.snapshot_private_key_secret_ref,
            facts.ssh_known_hosts_secret_ref,
        )
        if (
            facts.deploy_key_state not in {'active', 'verified'}
            or any(
                not ref.startswith("plugin-secret://training-workspace/workspace-git/")
                for ref in refs
            )
            or not facts.interactive_public_key.startswith("ssh-ed25519 ")
            or not facts.snapshot_public_key.startswith("ssh-ed25519 ")
            or not facts.interactive_key_fingerprint.startswith("SHA256:")
            or not facts.snapshot_key_fingerprint.startswith("SHA256:")
        ):
            raise WorkspaceConflictError("workspace deploy keys are unavailable")
        _canonical_uuid(facts.interactive_grant_id, "interactive_grant_id")
        _canonical_uuid(facts.snapshot_grant_id, "snapshot_grant_id")


__all__ = ["WorkspaceProvisioningService"]
