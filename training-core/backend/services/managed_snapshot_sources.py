"""托管代码快照源的生命周期：规格签发、原生准备、凭据绑定与到期清理。"""
import time
from datetime import datetime, timezone

from src.plugin_sdk.data import RecordKey
from src.plugin_sdk.errors import PluginConflictError, PluginPermissionError, PluginValidationError, PluginNotFoundError, PluginUnavailableError
from src.plugin_sdk.runtime import get_actor_user_id, get_caller_plugin_id, get_invocation_delegation_id, get_invocation_project_ids
from src.util.logger import Log

from .. import _require_plugin
from ..dtos import ActorContext
from ..exceptions import TrainingCoreError, Conflict, ValidationError
from ..managed_repository_contracts import canonical_id, positive
from ..repositories.code_delivery import CodeDeliveryRepository
from ..repositories.managed_snapshot_sources import ManagedSnapshotSources
from .code_snapshot_worker_v3 import CredentialBinding
from .managed_repository_access import authorize
from .scm_membership import ScmMembershipQuery, _membership_snapshot


TASK_TYPE = 'training_core.managed_snapshot_cleanup'
_SPEC_FIELDS = {'snapshot_id', 'snapshot_version', 'cleanup'}


def _facts(plugin, snapshot_id: str, snapshot_version: int):
    """读取快照与其远端仓库的当前事实；状态或归属不符时抛 Conflict。"""
    repository = CodeDeliveryRepository(plugin.ctx.data)
    snapshot = repository.snapshot(snapshot_id)
    remote = repository.repository_by_internal(snapshot.repository_id) if snapshot and snapshot.repository_id else None
    if snapshot is None or snapshot.status != 'running' or snapshot.version != snapshot_version or snapshot.source_kind != 'git' or snapshot.credential_ref or remote is None or remote.status != 'active' or remote.external_id is None or remote.project_id != snapshot.project_id:
        raise Conflict(code='training.code_snapshot_failed')
    canonical_id(remote.external_id)
    return snapshot, remote


def _claim_facts(plugin, claim):
    """按声明（claim）校验快照事实与仓库 URL/ref 的一致性。"""
    snapshot, remote = _facts(plugin, claim.snapshot_id, claim.version)
    if (snapshot.project_id, remote.url, snapshot.ref or remote.default_branch) != (
        claim.project_id, claim.repository_url, claim.ref,
    ):
        raise Conflict(code='training.code_snapshot_failed')
    return snapshot, remote


def source_spec(payload: object) -> dict[str, object]:
    """返回快照源当前规格，供 training-workspace 续作核对。

    仅 training-workspace 可调；非清理路径要求调用者是源声明用户、
    项目在其委托范围内、快照未过期且项目成员资格未变。

    Args:
        payload: 含 ``snapshot_id`` / ``snapshot_version`` / ``cleanup``。

    Returns:
        快照源规格字典。

    Raises:
        PluginPermissionError: 调用方或状态校验失败。
        PluginValidationError: 字段非法。
        PluginConflictError: 状态在检查期间变化。
    """
    if get_caller_plugin_id() != 'training-workspace':
        raise PluginPermissionError('training.workspace_continuation_forbidden')
    if type(payload) is not dict or set(payload) != _SPEC_FIELDS or type(payload['cleanup']) is not bool:
        raise PluginValidationError('training.repository.invalid_fields')
    snapshot_id = canonical_id(payload['snapshot_id'])
    cleanup = payload['cleanup']
    if type(payload['snapshot_version']) is not int or (payload['snapshot_version'] != 0 if cleanup else payload['snapshot_version'] < 1):
        raise PluginValidationError('training.repository.invalid_fields')
    plugin = _require_plugin()
    source = ManagedSnapshotSources(plugin.ctx.data).get(snapshot_id)
    if source is None or source.state not in ({'cleanup', 'completed'} if cleanup else {'preparing', 'ready'}):
        raise PluginPermissionError('training.workspace_continuation_forbidden')
    url = ''
    if not cleanup:
        if get_actor_user_id(default=None) != source.actor_user_id or source.project_id not in get_invocation_project_ids() or source.expires_at <= datetime.now(timezone.utc):
            raise PluginPermissionError('training.workspace_continuation_forbidden')
        authorize(plugin, ActorContext(user_id=source.actor_user_id), source.project_id, manage=False)
        member = _membership_snapshot(ScmMembershipQuery(source.project_id, source.actor_user_id), managed=False)
        if member['desired_role'] not in {'admin', 'write'}:
            raise PluginPermissionError('training.workspace_continuation_forbidden')
        snapshot, remote = _facts(plugin, snapshot_id, positive(payload['snapshot_version']))
        if (snapshot.project_id, snapshot.created_by_id, remote.external_id) != (source.project_id, source.actor_user_id, source.repository_id):
            raise PluginPermissionError('training.workspace_continuation_forbidden')
        project = plugin.ctx.data.repository('Project').get(key=RecordKey(source.project_id), select=('archived', 'membership_version'))
        if project is None or project.fields['archived'] is not False or project.fields['membership_version'] != member['membership_version']:
            raise PluginPermissionError('training.workspace_continuation_forbidden')
        latest = ManagedSnapshotSources(plugin.ctx.data).get(snapshot_id)
        if latest is None or latest.state not in {'preparing', 'ready'} or latest.expires_at != source.expires_at:
            raise PluginConflictError('training.code_snapshot_failed')
        url = remote.url
    return {'snapshot_id': source.id, 'snapshot_version': payload['snapshot_version'], 'cleanup': cleanup,
        'project_id': source.project_id, 'repository_id': source.repository_id, 'actor_user_id': source.actor_user_id,
        'expires_at': int(source.expires_at.timestamp()), 'namespace': source.namespace, 'key': source.key, 'repository_url': url}


def api_source_spec(payload: object) -> dict[str, object]:
    """API 入口：把插件公开异常映射为 SDK 错误类型后重抛。"""
    try:
        return source_spec(payload)
    except TrainingCoreError as error:
        exception_type = PluginPermissionError if error.http_status in {401, 403} else PluginConflictError if error.http_status == 409 else PluginNotFoundError if error.http_status == 404 else PluginUnavailableError if error.http_status >= 500 else PluginValidationError
        raise exception_type(error.code, code=error.code) from error
    except ValueError as error:
        raise PluginValidationError('training.repository.invalid_fields') from error


def native_prepare(payload):
    """training-core 委托入口：为快照源执行原生准备并置为 ready。

    要求调用方为 training-core 且携带委托标识；委托范围必须精确
    等于源的声明用户与项目。

    Args:
        payload: 含 ``snapshot_id`` / ``snapshot_version`` 的字典。

    Returns:
        含 ``snapshot_id`` 与 ``state`` 的结果字典。

    Raises:
        PluginPermissionError: 缺少委托或范围不符。
        PluginValidationError: 字段非法。
    """
    from .native_snapshot_keys import prepare
    try:
        if get_caller_plugin_id() != 'training-core' or not get_invocation_delegation_id():
            raise PluginPermissionError('Core snapshot delegation required')
        if type(payload) is not dict or set(payload) != {'snapshot_id', 'snapshot_version'}:
            raise PluginValidationError('Snapshot preparation differs')
        snapshot_id, version = canonical_id(payload['snapshot_id']), positive(payload['snapshot_version'])
        plugin = _require_plugin()
        snapshot, remote = _facts(plugin, snapshot_id, version)
        store = ManagedSnapshotSources(plugin.ctx.data)
        source = store.get(snapshot_id)
        if (source is None or source.state not in {'preparing', 'ready'} or source.actor_user_id != snapshot.created_by_id
                or source.repository_id != remote.external_id or source.project_id != snapshot.project_id
                or get_actor_user_id(default=None) != source.actor_user_id or get_invocation_project_ids() != (source.project_id,)):
            raise PluginPermissionError('Core snapshot delegation scope differs')
        accepted, grant_id, fingerprint = prepare(plugin, source, remote)
        _facts(plugin, snapshot_id, version)
        current = store.ready(source, accepted, grant_id=grant_id, fingerprint=fingerprint)
        return {'snapshot_id': current.id, 'state': current.state}
    except TrainingCoreError as error:
        kind = PluginPermissionError if error.http_status in {401, 403} else PluginConflictError if error.http_status == 409 else PluginNotFoundError if error.http_status == 404 else PluginUnavailableError if error.http_status >= 500 else PluginValidationError
        raise kind(error.code, code=error.code) from error


def resolve(plugin, claim) -> CredentialBinding:
    """为声明解析快照源凭据绑定：签发短期委托并完成原生准备。

    以委托调用方式触发 native_prepare，回执与状态双重确认后才返回
    凭据绑定；任何不一致抛 Conflict。

    Args:
        plugin: 插件实例。
        claim: 快照声明（含 snapshot_id 与 version）。

    Returns:
        供 worker 使用的 CredentialBinding。

    Raises:
        Conflict: 回执或状态不一致。
    """
    snapshot, remote = _claim_facts(plugin, claim)
    store = ManagedSnapshotSources(plugin.ctx.data)
    source = store.prepare(snapshot, remote, now=datetime.now(timezone.utc))
    name = 'training.code_snapshot.native_prepare'
    purpose = f'managed-snapshot:{source.id}'
    lease = plugin.host_issue_invocation_delegation(caller_plugin_id=plugin.plugin_id, target_plugin_id=plugin.plugin_id,
        api_name=name, final_user_id=source.actor_user_id, project_ids=(source.project_id,), purpose=purpose,
        expires_at=min(int(source.expires_at.timestamp()), int(time.time()) + 300))
    receipt = plugin.call_plugin_api_delegated(plugin.plugin_id, name, lease.reference, purpose,
        {'snapshot_id': source.id, 'snapshot_version': claim.version})
    current = store.get(source.id)
    if receipt != {'snapshot_id': source.id, 'state': 'ready'} or current is None or current.state != 'ready':
        raise Conflict(code='training.code_snapshot_failed')
    _claim_facts(plugin, claim)
    return CredentialBinding(current.namespace, current.key, current.claim_token, current.claim_id, current.claim_generation,
        secret_id=current.id, project_id=current.project_id)


def finish(plugin, claim) -> None:
    """任务收尾：清理声明对应的快照源；未完成的交给周期任务重试。"""
    store = ManagedSnapshotSources(plugin.ctx.data)
    source = store.cleanup(claim.snapshot_id, snapshot_version=claim.version)
    if source is not None and source.state != 'completed':
        _cleanup_one(plugin, store, source)


def _cleanup_one(plugin, store, source):
    """清理单个快照源：删除声明 Secret、吊销原生密钥并推进状态。

    任一侧失败时保留 cleanup 状态等待下轮重试；两侧都确认后才置
    为 completed。

    Args:
        plugin: 插件实例。
        store: 快照源存储。
        source: 当前快照源记录。

    Returns:
        推进后的快照源记录。

    Raises:
        Conflict: 源已消失。
        RuntimeError: 清理未完整完成。
    """
    source = store.cleanup(source.id)
    if source is None:
        raise Conflict(code='training.code_snapshot_failed')
    if source.state == 'completed':
        return source
    target_done = source.expires_at <= datetime.now(timezone.utc)
    failure = None
    if source.claim_id:
        try:
            result = plugin.host_delete_claimed_secret(source.namespace, source.key, source.claim_token, source.claim_id, source.claim_generation)
            if type(result) is not dict or set(result) != {'deleted', 'replayed', 'stale'} or any(type(value) is not bool for value in result.values()) or sum(result.values()) != 1 or result['stale']:
                raise ValueError('snapshot target cleanup receipt is invalid')
            target_done = True
        except Exception as error:
            failure = error
    native_done = False
    try:
        from .native_snapshot_keys import cleanup
        response = cleanup(plugin, source)
        if type(response) is not dict or set(response) != {'snapshot_id', 'revoked'} or response['snapshot_id'] != source.id or type(response['revoked']) is not bool:
            raise ValueError('snapshot source cleanup receipt is invalid')
        native_done = response['revoked']
    except Exception as error:
        if failure is None:
            failure = error
    if failure is not None:
        raise RuntimeError('snapshot source cleanup is incomplete') from failure
    return store.update(source, state='completed' if target_done and native_done else 'cleanup')


def reconcile(plugin, payload: object) -> dict[str, int]:
    """周期任务入口：清理全部到期的快照源。

    单源失败不阻断整轮；失败条目留在 cleanup 状态由下一轮重试。

    Args:
        plugin: 插件实例。
        payload: 必须为空字典。

    Returns:
        含 ``completed`` 计数的字典。

    Raises:
        ValueError: 载荷非空。
    """
    if type(payload) is not dict or payload:
        raise ValueError('snapshot cleanup accepts an empty payload')
    store = ManagedSnapshotSources(plugin.ctx.data)
    completed = 0
    for source in store.due(datetime.now(timezone.utc)):
        try:
            result = _cleanup_one(plugin, store, source)
            completed += int(result.state == 'completed')
        except Exception as exc:
            # 清理失败会把条目留在 cleanup 状态、15 秒后重试。此前异常被完全
            # 吞掉，日志里只有上层包装的 invalid_operation，运维看不到真实原因
            # （实测是 scm-gitea 的 ssh_known_hosts 未配置），只能看到每 10 秒
            # 刷一条同样的 ERROR。
            #
            # 注意 _cleanup_one 抛的是包装后的 RuntimeError，真实原因在
            # __cause__ 里（'snapshot source cleanup is incomplete'），只打
            # str(exc) 仍然定位不到——必须把异常链一起打出来。
            Log.warning(
                f'[training-core] 快照源清理失败，将在下一轮重试 '
                f'snapshot_id={source.id} {_failure_chain_text(exc)}'
            )
            current = store.get(source.id)
            if current is not None and current.state not in {'completed', 'cleanup'}:
                store.update(current, state='cleanup')
    return {'completed': completed}


def _failure_chain_text(exc: BaseException) -> str:
    """把异常及其 __cause__/__context__ 链压成一行，保留真实失败原因。"""

    parts: list[str] = []
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen and len(parts) < 4:
        seen.add(id(current))
        parts.append(f'{type(current).__name__}: {str(current)[:200]}')
        current = current.__cause__ or current.__context__
    return ' cause='.join(parts) if parts else 'error=<unknown>'
