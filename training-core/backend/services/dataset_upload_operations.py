from __future__ import annotations

from dataclasses import asdict
import re
import time
import uuid

from src.plugin_sdk import Log
from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord
from src.plugin_sdk.errors import PluginConflictError
from src.plugin_sdk.runtime import get_actor_user_id, get_caller_plugin_id, get_invocation_project_ids

from ..dtos import ActorContext, DatasetUploadFileSpec
from ..exceptions import IDORError, NotFound, ValidationError
from ..repositories.datasets import stable_key
from . import dataset as ds


#: 日志中需要打码的敏感键（连接串、密码、令牌等）。异常文本常把上游配置
#: 原样拼进 message（如 ``password=...``），直接落日志等于泄漏凭据。
_SENSITIVE_PATTERN = re.compile(
    r'(?i)\b(password|passwd|pwd|token|secret|api[_-]?key|access[_-]?key'
    r'|authorization|credential)\b(\s*[=:]\s*)([^\s,;&\'"]+)'
)
#: URL 内嵌凭据（``scheme://user:password@host``）——驱动与连接串最常泄漏的形态。
_URL_CREDENTIAL_PATTERN = re.compile(r'(?i)([a-z][a-z0-9+.-]*://[^/:@\s]+):([^@\s]+)@')


def _redact_error_text(exc: BaseException, *, limit: int = 300) -> str:
    """把异常格式化为可诊断但不含凭据的日志文本。

    Args:
        exc: 异常对象。
        limit: 输出最大长度。

    Returns:
        形如 ``RuntimeError: <脱敏后的消息>`` 的文本。
    """
    message = str(exc)
    message = _URL_CREDENTIAL_PATTERN.sub(lambda m: f'{m.group(1)}:***@', message)
    message = _SENSITIVE_PATTERN.sub(lambda m: f'{m.group(1)}{m.group(2)}***', message)
    return f'{type(exc).__name__}: {message}'[:limit]
from ._auth import _trusted_actor

TASK_TYPE = 'training_core.dataset_upload_batch'
RECOVERY_TASK_TYPE = 'training_core.dataset_upload_recovery'
_PROCESS_API = 'training.dataset.upload.process'
_FIELDS = ('id', 'project_id', 'dataset_id', 'actor_user_id', 'actor_was_superuser', 'phase', 'state',
    'request_json', 'result_json', 'processed_files', 'claim_until', 'attempts', 'error_message', 'row_version')
_BATCH_SIZE = 64
_BATCH_BYTES = 8 * 1024 * 1024


def _repo(data=None):
    return (data or ds._data()).repository('DatasetUploadOperation')


def _get(operation_id: str, data=None):
    row = _repo(data).get(key=RecordKey(operation_id), select=_FIELDS)
    if row is None:
        raise NotFound('上传操作不存在')
    return row


def _public(row) -> dict:
    fields = row.fields
    return {'operation_id': str(row.key.id), 'state': fields['state'],
        'processed_files': fields['processed_files'], 'total_files': len(fields['request_json']['files']),
        'result': fields['result_json'] if fields['state'] == 'completed' else None,
        'error_message': fields['error_message']}


def _enqueue(plugin, row) -> None:
    try:
        plugin.host_enqueue_task('default', TASK_TYPE, {'operation_id': str(row.key.id)},
            idempotency_key=f'dataset-upload:{row.key.id}:{row.version}')
    except Exception as exc:
        Log.warning(f'[training-core/dataset] 上传操作等待恢复: {type(exc).__name__}')


def request(actor: ActorContext, *, phase: str, project_id: str, dataset_id: str, version: str,
    files: list[DatasetUploadFileSpec], session_id: str = '', branch_id: str | None = None) -> dict:
    if phase not in {'prepare', 'complete'}:
        raise ValidationError('上传操作类型无效')
    ds._require_upload_dataset(actor, project_id=project_id, dataset_id=dataset_id)
    normalized = ds._validate_directory_upload_files(files)
    expected = ds._directory_session_id(project_id=project_id, dataset_id=dataset_id, version=version, files=normalized)
    if phase == 'complete' and expected != session_id:
        raise ValidationError('session_id 与文件清单不匹配')
    key = stable_key('dataset-upload', actor.user_id, project_id, dataset_id, version, expected, phase)
    operation_id = str(uuid.uuid5(uuid.NAMESPACE_URL, key))
    payload = {'version': version, 'session_id': expected, 'branch_id': branch_id,
        'files': [asdict(item) for item in normalized]}
    try:
        with ds._data().transaction() as transaction:
            repository = _repo(transaction)
            row = repository.get(key=RecordKey(operation_id), select=_FIELDS)
            if row is None:
                row = repository.create(CreateRecord({'project_id': project_id,
                    'dataset_id': dataset_id, 'actor_user_id': actor.user_id,
                    'actor_was_superuser': actor.is_superuser, 'phase': phase, 'state': 'queued',
                    'request_json': payload, 'result_json': [], 'processed_files': 0, 'claim_until': 0,
                    'attempts': 0, 'error_message': ''}), idempotency_key=key, key=RecordKey(operation_id))
            elif row.fields['state'] == 'failed':
                row = repository.update(row.key, UpdateRecord({'state': 'queued', 'claim_until': 0, 'error_message': ''}), expected_version=row.version)
    except PluginConflictError:
        row = _get(operation_id)
    if row.fields['state'] in {'queued', 'running'}:
        _enqueue(ds._storage_plugin(), row)
    return _public(row)


def read(actor: ActorContext, *, project_id: str, dataset_id: str, operation_id: str) -> dict:
    ds._require_upload_dataset(actor, project_id=project_id, dataset_id=dataset_id)
    row = _get(operation_id)
    if (str(row.fields['project_id']) != project_id or str(row.fields['dataset_id']) != dataset_id
        or row.fields['actor_user_id'] != actor.user_id):
        raise IDORError('无权读取该上传操作')
    return _public(row)


def _files(value: object) -> list[DatasetUploadFileSpec]:
    if not isinstance(value, list) or not value:
        raise ValidationError('上传文件清单无效')
    items = []
    for item in value:
        if type(item) is not dict or set(item) != {'path', 'size_bytes', 'content_type', 'sha256'}:
            raise ValidationError('上传文件清单无效')
        if type(item['size_bytes']) is not int or any(not isinstance(item[key], str) for key in ('path', 'content_type', 'sha256')):
            raise ValidationError('上传文件清单无效')
        items.append(DatasetUploadFileSpec(**item))
    return ds._validate_directory_upload_files(items)


def _operation_id(payload: object) -> str:
    if type(payload) is not dict or set(payload) != {'operation_id'}:
        raise ValidationError('上传工作参数无效')
    try:
        return str(uuid.UUID(payload['operation_id']))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValidationError('上传操作 ID 无效') from exc


def worker(payload: object) -> dict:
    operation_id = _operation_id(payload)
    row = _get(operation_id)
    if row.fields['state'] in {'completed', 'failed'}:
        return _public(row)
    plugin = ds._storage_plugin()
    purpose = f'dataset-upload:{operation_id}:{row.version}'
    lease = plugin.host_issue_invocation_delegation(caller_plugin_id='training-core', target_plugin_id='training-core',
        api_name=_PROCESS_API, final_user_id=int(row.fields['actor_user_id']),
        project_ids=(str(row.fields['project_id']),), purpose=purpose, expires_at=int(time.time()) + 300)
    return plugin.call_plugin_api_delegated('training-core', _PROCESS_API, lease.reference, purpose, payload)


def process(payload: object) -> dict:
    operation_id = _operation_id(payload)
    current = _get(operation_id)
    if (get_caller_plugin_id() != 'training-core' or get_actor_user_id(default=None) != current.fields['actor_user_id']
        or str(current.fields['project_id']) not in get_invocation_project_ids()):
        raise IDORError('上传操作身份不匹配')
    plugin = ds._storage_plugin()
    now = int(time.time())
    try:
        with ds._data().transaction() as transaction:
            row = _get(operation_id, transaction)
            if row.fields['state'] in {'completed', 'failed'}:
                return _public(row)
            if row.fields['state'] == 'running' and row.fields['claim_until'] > now:
                return _public(row)
            row = _repo(transaction).update(row.key, UpdateRecord({'state': 'running',
                'claim_until': now + 120, 'attempts': row.fields['attempts'] + 1}), expected_version=row.version)
    except PluginConflictError:
        return {'state': 'superseded'}
    fields = row.fields
    try:
        user_id = int(fields['actor_user_id'])
        if not plugin.host_check_user_permission(user_id, 'plugin.training-core.dataset.write'):
            raise IDORError('上传权限已撤销')
        actor = _trusted_actor(user_id)
        project_id, dataset_id = str(fields['project_id']), str(fields['dataset_id'])
        ds._require_upload_dataset(actor, project_id=project_id, dataset_id=dataset_id)
        request_data = fields['request_json']
        files = _files(request_data['files'])
        session_id = ds._directory_session_id(project_id=project_id, dataset_id=dataset_id, version=request_data['version'], files=files)
        if session_id != request_data['session_id']:
            raise ValidationError('上传会话无效')
        cursor = fields['processed_files']
        result = list(fields['result_json'])
        batch = files[cursor:cursor + _BATCH_SIZE]
        if fields['phase'] == 'prepare':
            prepared = ds.prepare_directory_upload(actor, project_id=project_id, dataset_id=dataset_id,
                version=request_data['version'], files=batch, branch_id=request_data['branch_id'])
            result.extend(prepared['files'])
        else:
            prefix = ds._directory_upload_prefix(project_id, dataset_id, request_data['version'], session_id)
            processed = 0
            batch_bytes = 0
            authorized_hashes = ds._authorized_cas_hashes(project_id, batch)
            for item in batch:
                cached = ds._cas_hit_for_file(plugin, item, authorized_hashes=authorized_hashes)
                if not cached and processed and batch_bytes + item.size_bytes > _BATCH_BYTES:
                    break
                result.append(ds._materialize_directory_file(plugin, item, project_id=project_id,
                    dataset_id=dataset_id, version=request_data['version'], prefix=prefix, cas_verified=cached))
                processed += 1
                if not cached:
                    batch_bytes += item.size_bytes
            batch = batch[:processed]
        cursor += len(batch)
        finished = cursor == len(files)
        if finished and fields['phase'] == 'prepare':
            result = {'upload_type': 'web', 'upload_mode': 'directory', 'session_id': session_id,
                'chunk_size_bytes': ds._DIRECTORY_UPLOAD_CHUNK_SIZE, 'expires_at': int(time.time()) + 3600,
                'total_size_bytes': sum(item.size_bytes for item in files),
                'upload_required_bytes': sum(item['size_bytes'] for item in result if not item['skip_upload']),
                'files': result, 'upload_prefix': ds._directory_upload_prefix(project_id, dataset_id, request_data['version'], session_id),
                'manifest_object_key': ds._directory_manifest_key(project_id, dataset_id, request_data['version'])}
        elif finished:
            result = ds._write_directory_manifest(plugin, project_id=project_id, dataset_id=dataset_id,
                version=request_data['version'], expected_session=session_id, manifest_files=result)
        updates = {'state': 'completed' if finished else 'queued', 'processed_files': cursor,
            'claim_until': 0, 'result_json': result}
    except Exception as exc:
        # 异常文本可能夹带上游凭据（例如连接串里的 password=...），因此
        # 对外只暴露异常类型，完整内容仅进日志（并经 _redact_error_text 脱敏）。
        Log.warning(
            f'[training-core/dataset] 上传操作失败 operation={operation_id} '
            f'{_redact_error_text(exc)}'
        )
        updates = {
            'state': 'failed',
            'claim_until': 0,
            # 对外固定文案、不带异常类型或消息：类型名同样会暴露内部实现与
            # 上游组件，可诊断信息全部留给受控日志。
            'error_message': '上传文件处理失败，请重试',
        }
    try:
        with ds._data().transaction() as transaction:
            changed = _repo(transaction).update(row.key, UpdateRecord(updates), expected_version=row.version)
    except PluginConflictError:
        return {'state': 'superseded'}
    if changed.fields['state'] == 'queued':
        _enqueue(plugin, changed)
    return _public(changed)


def recover(payload: object = None) -> dict:
    if payload not in (None, {}):
        raise ValidationError('上传恢复参数无效')
    now = int(time.time())
    candidates = _repo().list(DataQuery(filters=(DataFilter('state', 'in', ('queued', 'running')),
        DataFilter('claim_until', 'lte', now)), ordering=(DataSort('updated_at'),), page_size=100, select=_FIELDS))
    recovered = 0
    plugin = ds._storage_plugin()
    for candidate in candidates.records:
        try:
            with ds._data().transaction() as transaction:
                row = _get(str(candidate.key.id), transaction)
                if row.version != candidate.version or row.fields['claim_until'] > now:
                    continue
                exhausted = row.fields['attempts'] >= max(1000, len(row.fields['request_json']['files']) + 128)
                row = _repo(transaction).update(row.key, UpdateRecord({'state': 'failed' if exhausted else 'queued',
                    'claim_until': now + 120, 'error_message': '上传处理重试次数已达上限' if exhausted else ''}), expected_version=row.version)
            if not exhausted:
                _enqueue(plugin, row)
                recovered += 1
        except PluginConflictError:
            continue
    return {'recovered': recovered}
