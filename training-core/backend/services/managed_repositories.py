"""托管代码仓库开通服务：能力探测、操作流转、worker 执行与周期对账。"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from src.plugin_sdk.cache_namespace import CacheKey
from src.plugin_sdk.data import DataFilter, DataQuery, DataSort, PageDTO
from src.plugin_sdk.errors import PluginError, PluginUnavailableError, PluginValidationError
from src.plugin_sdk.logger import Log
from src.plugin_sdk.service import PluginService

from .. import _require_plugin
from ..dtos import ActorContext
from ..exceptions import Conflict, NotFound, TrainingCoreError, UpstreamUnavailable, ValidationError
from ..managed_repository_contracts import ManagedRepositoryOperation, ManagedRepositoryRemote, ManagedRepositoryTask, canonical_id, positive
from ..repositories.managed_repositories import ManagedRepositoryRepository
from .managed_repository_access import authorize


TASK_TYPE = 'training_core.managed_repository'
RECONCILE_TASK_TYPE = 'training_core.managed_repository_reconcile'
BACKFILL_TASK_TYPE = 'training_core.managed_repository_backfill'

# 项目创建后多久才允许补建：给正常的事件投递与首轮开通留出时间。
BACKFILL_GRACE_MINUTES = 5
# 单页补建规模。
BACKFILL_BATCH_SIZE = 50
_BACKFILL_CACHE = 'managed_repository_backfill'
_BACKFILL_CURSOR = CacheKey({'name': 'project_id'})
_BACKFILL_CURSOR_TTL_SECONDS = 86400


def _call(plugin, actor_user_id: int, project_id: str, api: str, payload: dict[str, object], purpose: str):
    """经调用委托访问代码平台原生操作；capabilities 走直达路径。"""
    from .managed_native_repository import call
    if api == 'capabilities':
        return call(plugin, actor_user_id, project_id, api, payload)
    name = 'training.code_repository.native_operation'
    lease = plugin.host_issue_invocation_delegation(caller_plugin_id=plugin.plugin_id, target_plugin_id=plugin.plugin_id,
        api_name=name, final_user_id=actor_user_id, project_ids=(project_id,), purpose=purpose, expires_at=int(time.time()) + 300)
    return plugin.call_plugin_api_delegated(plugin.plugin_id, name, lease.reference, purpose, {'operation': api, **payload})


def _enqueue(plugin, record: ManagedRepositoryOperation, *, delay: int = 0) -> None:
    """把托管仓库操作入队到默认 worker 队列；失败仅记日志延迟重试。"""
    try:
        plugin.host_enqueue_task('default', TASK_TYPE, {'operation_id': record.id, 'generation': record.generation},
            idempotency_key=f'managed-repository:{record.id}:{record.generation}:{record.version}', delay_seconds=delay)
    except PluginError as error:
        Log.warning(f'[training-core/managed-repository] enqueue deferred operation={record.id} error={type(error).__name__}')


def _notify_code_updated(record: ManagedRepositoryOperation) -> None:
    """仓库状态已提交，立即通知项目视图；持久 Outbox 仍负责补投。"""
    try:
        from .view_realtime_stream import publish_project_update
        publish_project_update(record.project_id, kind='code')
    except Exception as error:
        Log.debug(f'[training-core/managed-repository] code view update deferred error={type(error).__name__}')


def capabilities(actor: ActorContext, *, project_id: str) -> dict[str, object]:
    """返回项目托管仓库能力可用性；上游异常时降级为不可用。"""
    plugin = _require_plugin()
    project_id = canonical_id(project_id)
    authorize(plugin, actor, project_id, manage=False)
    try:
        result = _call(plugin, actor.user_id, project_id, 'capabilities', {'project_id': project_id}, f'managed-repository-options:{project_id}')
    except (PluginError, LookupError, ValueError):
        return {'project_id': project_id, 'available': False}
    if type(result) is not dict or set(result) != {'project_id', 'available'} or result['project_id'] != project_id or type(result['available']) is not bool:
        raise UpstreamUnavailable(code='training.repository.invalid_capabilities')
    return result


def read(actor: ActorContext, *, project_id: str, operation_id: str) -> dict[str, object]:
    """读取单个托管仓库操作的公开视图。"""
    plugin = _require_plugin()
    project_id = canonical_id(project_id)
    authorize(plugin, actor, project_id, manage=False)
    record = ManagedRepositoryRepository(plugin.ctx.data).get(operation_id)
    if record is None or record.project_id != project_id:
        raise NotFound(code='training.repository.operation_not_found')
    return record.public()


def list_operations(actor: ActorContext, *, project_id: str, page: int) -> dict[str, object]:
    """分页列出项目托管仓库操作。"""
    plugin = _require_plugin()
    project_id = canonical_id(project_id)
    authorize(plugin, actor, project_id, manage=False)
    records, total = ManagedRepositoryRepository(plugin.ctx.data).list(project_id, page=page)
    return {'project_id': project_id, 'page': page, 'page_size': 20, 'total': total, 'list': [row.public() for row in records]}


def retry(actor: ActorContext, *, project_id: str, operation_id: str, expected_version: int) -> dict[str, object]:
    """以 CAS 版本号重试失败的托管仓库操作并重新入队。"""
    plugin = _require_plugin()
    project_id = canonical_id(project_id)
    authorize(plugin, actor, project_id, manage=True)
    repository = ManagedRepositoryRepository(plugin.ctx.data)
    current = repository.get(operation_id)
    if current is None or current.project_id != project_id:
        raise NotFound(code='training.repository.operation_not_found')
    if not capabilities(actor, project_id=project_id)['available']:
        raise UpstreamUnavailable(code='training.repository.provider_unavailable')
    record = repository.retry(operation_id, user_id=actor.user_id, expected_version=positive(expected_version))
    _notify_code_updated(record)
    _enqueue(plugin, record)
    return record.public()


def _requeue(plugin, repository, record):
    """重新排队待处理操作（带退避延迟）；被取代时返回 superseded。"""
    try:
        pending = repository.requeue(record)
    except Conflict:
        return {'state': 'superseded'}
    _enqueue(plugin, pending, delay=min(30, 2 + pending.attempts * 2))
    return pending.public()


def worker(plugin, payload: object) -> dict[str, object]:
    """执行一次托管仓库操作：认领→开通/同步→完成或按原因归类失败。"""
    task = ManagedRepositoryTask.parse(payload)
    repository = ManagedRepositoryRepository(plugin.ctx.data)
    try:
        record = repository.claim(task.operation_id, generation=task.generation, now=datetime.now(timezone.utc))
    except Conflict:
        return {'state': 'superseded'}
    if record is None:
        return {'state': 'skipped'}
    request = {'operation_id': record.id, 'generation': record.generation, 'claim_version': record.version}
    try:
        if record.remote is None:
            result = _call(plugin, record.execution_user_id, record.project_id, 'provision', request, f'managed-repository:{record.id}')
            remote = ManagedRepositoryRemote.parse(result)
            received = repository.record_remote(record, remote)
            return _requeue(plugin, repository, received)
        result = _call(plugin, record.execution_user_id, record.project_id, 'synchronize', request, f'managed-repository:{record.id}')
        fields = {'operation_id', 'project_id', 'repository_id', 'generation', 'membership_version', 'ready'}
        if type(result) is not dict or set(result) != fields or (result['operation_id'], result['project_id'], result['repository_id'], result['generation']) != (record.id, record.project_id, record.repository_id, record.generation) or type(result['generation']) is not int or type(result['ready']) is not bool:
            raise ValidationError(code='training.repository.invalid_remote')
        version = positive(result['membership_version'])
        if not result['ready']:
            return _requeue(plugin, repository, record)
        completed = repository.complete(record, membership_version=version)
        _notify_code_updated(completed)
        return completed.public()
    except Conflict as error:
        if error.code == 'training.repository.membership_changed':
            return _requeue(plugin, repository, record)
        if error.code == 'training.repository.operation_changed':
            return {'state': 'superseded'}
        try:
            failed = repository.fail(record, code='project_unavailable' if error.code in {'training.repository.project_archived', 'training.repository.project_not_found'} else 'provisioning_failed')
            _notify_code_updated(failed)
            return failed.public()
        except Conflict:
            return {'state': 'superseded'}
    except (TrainingCoreError, PluginError, PermissionError, LookupError, ValueError) as error:
        code = error.code if isinstance(error, (TrainingCoreError, PluginError)) else ''
        if code in {'training.repository.operation_changed', 'training.repository.membership_changed', 'training_workspace.conflict'}:
            return _requeue(plugin, repository, record)
        if isinstance(error, PermissionError) or code in {'training.idor', 'training.forbidden', 'PLUGIN_PERMISSION_DENIED', 'training_workspace.forbidden'}:
            reason = 'permission_denied'
        elif code in {'training.repository.project_archived', 'training.repository.project_not_found'}:
            reason = 'project_unavailable'
        elif code in {'PLUGIN_UNAVAILABLE', 'training_workspace.unavailable'} or isinstance(error, PluginUnavailableError):
            # 代码平台 / Workspace 短暂不可用：这是唯一允许自动复活的失败原因。
            reason = 'provider_unavailable'
        elif code == 'PLUGIN_QUOTA_EXCEEDED':
            reason = 'storage_limit'
        elif isinstance(error, (ValidationError, ValueError, PluginValidationError)) or code == 'training_workspace.protocol_error':
            reason = 'provisioning_failed'
        elif isinstance(error, LookupError):
            # 资源查找失败（KeyError 等）是程序/数据缺陷，不是平台不可用，
            # 标成 provider_unavailable 会让自动复活掩盖真实故障。
            reason = 'provisioning_failed'
        else:
            return _requeue(plugin, repository, record)
        try:
            failed = repository.fail(record, code=reason)
            _notify_code_updated(failed)
            return failed.public()
        except Conflict:
            return {'state': 'superseded'}


def reconcile(plugin, payload: object) -> dict[str, int]:
    """推进在途操作并恢复因代码平台暂时不可用而失败的开通请求。"""
    if type(payload) is not dict or payload:
        raise ValidationError(code='training.repository.invalid_fields')
    repository = ManagedRepositoryRepository(plugin.ctx.data)
    now = datetime.now(timezone.utc)
    candidates = list(repository.candidates(now=now))
    revived = 0
    for failed in repository.rearm_candidates(now=now):
        try:
            record = repository.retry(
                failed.id, user_id=failed.execution_user_id, expected_version=failed.version,
            )
        except (Conflict, NotFound):
            # 项目被删除/归档或行被并发流转：把孤儿失败行收敛为
            # project_unavailable 终态，否则下一轮 rearm 会重选同一行——
            # 项目缺失会让整轮周期 reconcile 崩进死信直至熔断，已归档则
            # 让该行永远占据候选页。项目仍存活时 retire 抛 Conflict 放弃，
            # 交回正常 rearm 流程。
            try:
                repository.retire_orphaned(failed.id, expected_version=failed.version)
            except (Conflict, NotFound, ValidationError):
                pass
            continue
        candidate = repository.get(record.id)
        if candidate is not None:
            _notify_code_updated(candidate)
            candidates.append(candidate)
            revived += 1
    for record in candidates:
        _enqueue(plugin, record)
    return {'scheduled': len(candidates), 'revived': revived}


def backfill(plugin: PluginService, payload: object) -> dict[str, int]:
    """按项目主键循环检查，每轮最多补查一批没有开通记录的项目。"""
    from .auto_repository import ensure_project_repository

    if type(payload) is not dict or payload:
        raise ValidationError(code='training.repository.invalid_fields')
    cache = plugin.ctx.cache.namespace(_BACKFILL_CACHE)
    try:
        cursor = cache.get(key=_BACKFILL_CURSOR, default='')
        cursor = canonical_id(cursor) if cursor else ''
    except (PluginError, TrainingCoreError):
        cursor = ''
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=BACKFILL_GRACE_MINUTES)
    filters = [DataFilter('archived', 'eq', False), DataFilter('created_at', 'lte', cutoff)]
    if cursor:
        filters.append(DataFilter('id', 'gt', cursor))
    data = plugin.ctx.data
    page = data.repository('Project').list(DataQuery(
        filters=tuple(filters), ordering=(DataSort('id'),),
        page_size=BACKFILL_BATCH_SIZE, select=('owner_user_id',),
    ))
    if type(page) is not PageDTO:
        raise ValidationError(code='training.repository.invalid_state')
    filled = 0
    repository = ManagedRepositoryRepository(data)
    for row in page.records:
        project_id = str(row.key.id)
        owner_user_id = row.fields['owner_user_id']
        if type(owner_user_id) is not int or owner_user_id < 1:
            continue
        try:
            if repository.by_project(project_id) is None and ensure_project_repository(
                project_id, owner_user_id=owner_user_id,
            ):
                filled += 1
        except Exception as error:
            Log.warning(
                f'[training-core/managed-repository] 补建开通失败 project={project_id} '
                f'error={type(error).__name__}'
            )
    try:
        cache.set(key=_BACKFILL_CURSOR,
            value=str(page.records[-1].key.id) if page.records and page.total > len(page.records) else '',
            ttl_seconds=_BACKFILL_CURSOR_TTL_SECONDS)
    except PluginError as error:
        Log.warning(f'[training-core/managed-repository] 保存补建游标失败 error={type(error).__name__}')
    return {'backfilled': filled}
