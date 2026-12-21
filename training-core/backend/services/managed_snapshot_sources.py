import time
from datetime import datetime, timezone

from src.plugin_sdk.data import RecordKey
from src.plugin_sdk.errors import PluginConflictError, PluginPermissionError, PluginValidationError, PluginNotFoundError, PluginUnavailableError
from src.plugin_sdk.runtime import get_actor_user_id, get_caller_plugin_id, get_invocation_project_ids
from src.plugin_sdk.service import SecretDelegationAcceptance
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
_RECEIPT_FIELDS = {'snapshot_id', 'project_id', 'repository_id', 'expires_at', 'grant_id', 'fingerprint', 'delegation'}


def _facts(plugin, snapshot_id: str, snapshot_version: int):
    repository = CodeDeliveryRepository(plugin.ctx.data)
    snapshot = repository.snapshot(snapshot_id)
    remote = repository.repository_by_internal(snapshot.repository_id) if snapshot and snapshot.repository_id else None
    if snapshot is None or snapshot.status != 'running' or snapshot.version != snapshot_version or snapshot.source_kind != 'git' or snapshot.credential_ref or remote is None or remote.status != 'active' or remote.external_id is None or remote.project_id != snapshot.project_id:
        raise Conflict(code='training.code_snapshot_failed')
    canonical_id(remote.external_id)
    return snapshot, remote


def _call(plugin, source, *, snapshot_version: int, cleanup: bool):
    api = 'workspace.code_snapshot.source_cleanup' if cleanup else 'workspace.code_snapshot.source_prepare'
    payload = {'snapshot_id': source.id, 'snapshot_version': snapshot_version, 'cleanup': cleanup}
    if cleanup:
        return plugin.call_plugin_api('training-workspace', api, payload)
    purpose = f'managed-snapshot:{source.id}'
    lease = plugin.host_issue_invocation_delegation(caller_plugin_id=plugin.plugin_id, target_plugin_id='training-workspace',
        api_name=api, final_user_id=source.actor_user_id, project_ids=(source.project_id,), purpose=purpose,
        expires_at=min(int(source.expires_at.timestamp()), int(time.time()) + 300))
    return plugin.call_plugin_api_delegated('training-workspace', api, lease.reference, purpose, payload)


def _claim_facts(plugin, claim):
    snapshot, remote = _facts(plugin, claim.snapshot_id, claim.version)
    if (snapshot.project_id, remote.url, snapshot.ref or remote.default_branch) != (
        claim.project_id, claim.repository_url, claim.ref,
    ):
        raise Conflict(code='training.code_snapshot_failed')
    return snapshot, remote


def source_spec(payload: object) -> dict[str, object]:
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
    try:
        return source_spec(payload)
    except TrainingCoreError as error:
        exception_type = PluginPermissionError if error.http_status in {401, 403} else PluginConflictError if error.http_status == 409 else PluginNotFoundError if error.http_status == 404 else PluginUnavailableError if error.http_status >= 500 else PluginValidationError
        raise exception_type(error.code, code=error.code) from error
    except ValueError as error:
        raise PluginValidationError('training.repository.invalid_fields') from error


def resolve(plugin, claim) -> CredentialBinding:
    snapshot, remote = _claim_facts(plugin, claim)
    store = ManagedSnapshotSources(plugin.ctx.data)
    source = store.prepare(snapshot, remote, now=datetime.now(timezone.utc))
    receipt = _call(plugin, source, snapshot_version=claim.version, cleanup=False)
    if type(receipt) is not dict or set(receipt) != _RECEIPT_FIELDS or (receipt['snapshot_id'], receipt['project_id'], receipt['repository_id'], receipt['expires_at']) != (
        source.id, source.project_id, source.repository_id, int(source.expires_at.timestamp()),
    ) or type(receipt['expires_at']) is not int or type(receipt['delegation']) is not str or not receipt['delegation'] or len(receipt['delegation']) > 8192 or type(receipt['fingerprint']) is not str or not receipt['fingerprint'].startswith('SHA256:'):
        raise ValidationError(code='training.code_snapshot_failed')
    canonical_id(receipt['grant_id'])
    accepted = plugin.host_accept_secret_delegation(receipt['delegation'], expected_target_namespace=source.namespace,
        expected_target_key=source.key, expected_purpose='git-source-archive')
    if type(accepted) is not SecretDelegationAcceptance or accepted.plugin_id != 'training-core' or accepted.namespace != source.namespace or accepted.key != source.key or accepted.secret_ref != f'plugin-secret://training-core/{source.namespace}/{source.key}' or accepted.revoked is not False or accepted.expires_at != source.expires_at or not accepted.claim_token or not accepted.claim_id or type(accepted.claim_generation) is not int or accepted.claim_generation < 1:
        raise ValidationError(code='training.code_snapshot_failed')
    metadata = accepted.metadata
    if metadata.get('secret_delegation_retain_source') is not True or any(metadata.get(key) != value for key, value in {
        'secret_delegation_issuer': 'training-workspace', 'secret_delegation_purpose': 'git-source-archive',
    }.items()):
        raise ValidationError(code='training.code_snapshot_failed')
    _claim_facts(plugin, claim)
    current = store.ready(source, accepted, grant_id=receipt['grant_id'], fingerprint=receipt['fingerprint'])
    return CredentialBinding(current.namespace, current.key, current.claim_token, current.claim_id, current.claim_generation,
        secret_id=current.id, project_id=current.project_id)


def finish(plugin, claim) -> None:
    store = ManagedSnapshotSources(plugin.ctx.data)
    source = store.cleanup(claim.snapshot_id, snapshot_version=claim.version)
    if source is not None and source.state != 'completed':
        _cleanup_one(plugin, store, source)


def _cleanup_one(plugin, store, source):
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
        response = _call(plugin, source, snapshot_version=0, cleanup=True)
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
