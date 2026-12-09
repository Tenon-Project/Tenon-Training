from __future__ import annotations

from dataclasses import asdict
import hashlib
import mimetypes
import re
import time
import uuid

from src.plugin_sdk import Log
from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord
from src.plugin_sdk.errors import PluginConflictError
from src.plugin_sdk.runtime import get_actor_user_id, get_caller_plugin_id, get_invocation_project_ids

from ..dtos import ActorContext, DatasetUploadFileSpec
from ..exceptions import Conflict, IDORError, NotFound, ValidationError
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
#: SFTP 提交批次的文件数与哈希/复制字节预算。单文件最大 1 GiB，至少处理一个文件。
_SFTP_BATCH_FILES = 32
_SFTP_BATCH_BYTES = 256 * 1024 * 1024
#: SFTP 单次提交允许的最大文件数（与宿主 SFTPGO_MAX_FILES 默认值对齐）。
_SFTP_MAX_FILES = 50000
#: SFTP 提交领取租约时长：逐文件哈希/服务端复制可能远超普通目录上传。
_SFTP_CLAIM_SECONDS = 900


class _UserFacingUploadError(ValidationError):
    """可安全展示给最终用户的提交失败原因。"""


def _is_validation_error(exc: BaseException) -> bool:
    """识别跨插件沙箱模块副本的 ValidationError。

    插件运行时可能为同一模块加载不同副本，``isinstance`` 会因类身份不同而
    失配；这里以类名兜底，仅用于错误分类与清理，不放宽校验。
    """
    return isinstance(exc, ValidationError) or type(exc).__name__ == "ValidationError"


def _repo(data=None):
    return (data or ds._data()).repository('DatasetUploadOperation')


def _get(operation_id: str, data=None):
    row = _repo(data).get(key=RecordKey(operation_id), select=_FIELDS)
    if row is None:
        raise NotFound('上传操作不存在')
    return row


def _public(row) -> dict:
    fields = row.fields
    request_data = fields['request_json']
    files = request_data.get('files')
    if isinstance(files, list):
        total_files = len(files)
    else:
        total_files = int(request_data.get('total_files') or 0)
    return {'operation_id': str(row.key.id), 'state': fields['state'],
        'processed_files': fields['processed_files'], 'total_files': total_files,
        'result': fields['result_json'] if fields['state'] == 'completed' else None,
        'error_message': fields['error_message']}


def _enqueue(plugin, row) -> None:
    try:
        plugin.host_enqueue_task('default', TASK_TYPE, {'operation_id': str(row.key.id)},
            idempotency_key=f'dataset-upload:{row.key.id}:{row.version}')
    except Exception as exc:
        Log.warning(f'[training-core/dataset] 上传操作等待恢复: {type(exc).__name__}')


def request_sftp_commit(
    actor: ActorContext,
    *,
    project_id: str,
    dataset_id: str,
    version: str,
    branch_id: str | None = None,
) -> dict:
    """创建（或复用）SFTP 上传的异步提交操作。

    提交只记录版本与 staging 前缀；真正的对象列举、逐文件 sha256、CAS 复制与
    版本创建在 worker 中执行，避免 HTTP 请求路径承担对象存储 IO。

    Args:
        actor: 调用身份。
        project_id: 项目 ID。
        dataset_id: 数据集 ID。
        version: 目标版本号。
        branch_id: 可选分支 ID。

    Returns:
        上传操作公开状态（202 响应体）。
    """
    version = str(version or '').strip()
    if not ds._SFTP_VERSION_SEGMENT_RE.fullmatch(version):
        raise ValidationError('版本号只能包含字母、数字、点、下划线和短横线')
    ds._require_upload_dataset(actor, project_id=project_id, dataset_id=dataset_id)
    prefix = ds._sftp_staging_prefix(str(project_id), str(dataset_id), version)
    key = stable_key('dataset-upload-sftp', actor.user_id, project_id, dataset_id, version)
    operation_id = str(uuid.uuid5(uuid.NAMESPACE_URL, key))
    payload = {
        'version': version,
        'branch_id': branch_id,
        'prefix': prefix,
        'total_files': 0,
        'new_bytes': 0,
        'new_files': 0,
    }
    try:
        with ds._data().transaction() as transaction:
            repository = _repo(transaction)
            row = repository.get(key=RecordKey(operation_id), select=_FIELDS)
            if row is None:
                row = repository.create(CreateRecord({
                    'project_id': project_id,
                    'dataset_id': dataset_id,
                    'actor_user_id': actor.user_id,
                    'actor_was_superuser': actor.is_superuser,
                    'phase': 'sftp_commit',
                    'state': 'queued',
                    'request_json': payload,
                    'result_json': [],
                    'processed_files': 0,
                    'claim_until': 0,
                    'attempts': 0,
                    'error_message': '',
                }), idempotency_key=key, key=RecordKey(operation_id))
            elif row.fields['state'] == 'failed':
                row = repository.update(row.key, UpdateRecord({
                    'state': 'queued',
                    'claim_until': 0,
                    'error_message': '',
                    'request_json': payload,
                    'result_json': [],
                    'processed_files': 0,
                }), expected_version=row.version)
    except PluginConflictError:
        row = _get(operation_id)
    if row.fields['state'] in {'queued', 'running'}:
        _enqueue(ds._storage_plugin(), row)
    return _public(row)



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


def _cleanup_sftp_staging(plugin, project_id: str, dataset_id: str, version: str) -> None:
    """清理配额/校验失败后遗留的 SFTP staging 并吊销凭据。

    Args:
        plugin: 当前插件上下文。
        project_id: 项目 ID。
        dataset_id: 数据集 ID。
        version: 数据集版本。
    """
    if not project_id or not dataset_id or not version:
        return
    prefix = ds._sftp_staging_prefix(project_id, dataset_id, version)
    try:
        storage = ds._sdk_storage(plugin)
        for item in storage.list(prefix) or ():
            storage.delete(str(item.key))
    except Exception as exc:
        Log.warning(f'[training-core/dataset] 清理失败的 SFTP staging 失败: {type(exc).__name__}')
    try:
        plugin.host_sftp_revoke_upload(prefix)
    except Exception as exc:
        Log.warning(f'[training-core/dataset] 吊销失败的 SFTP 凭据失败: {type(exc).__name__}')


def _process_sftp_commit(plugin, actor: ActorContext, operation_id: str, fields, project_id: str, dataset_id: str) -> dict:
    """执行一批 SFTP 已上传对象的哈希/CAS 复制，全部完成后创建版本。

    Returns:
        供操作行更新的字段；未完成时 state=queued 并保留累计清单。

    Raises:
        _UserFacingUploadError: 可安全展示给用户的失败原因。
    """
    request_data = dict(fields['request_json'])
    version = str(request_data.get('version') or '')
    if not ds._SFTP_VERSION_SEGMENT_RE.fullmatch(version):
        raise _UserFacingUploadError('版本号只能包含字母、数字、点、下划线和短横线')
    prefix = ds._sftp_staging_prefix(project_id, dataset_id, version)
    if str(request_data.get('prefix') or prefix.rstrip('/') + '/') != prefix:
        raise _UserFacingUploadError('上传前缀与数据集版本不匹配')
    storage = ds._sdk_storage(plugin)
    try:
        objects = storage.list(prefix) or ()
    except Exception as exc:
        raise _UserFacingUploadError('读取上传目录失败，请稍后重试') from exc

    entries: list[tuple[str, str, int]] = []
    for item in objects:
        key = str(item.key)
        relative = ds._storage_relative_key(key)
        if not relative.startswith(prefix):
            continue
        file_path = relative[len(prefix):]
        if not file_path or file_path.endswith('/'):
            continue
        entries.append((key, file_path, int(item.size_bytes or 0)))
    entries.sort(key=lambda entry: entry[1])
    if not entries:
        raise _UserFacingUploadError('未检测到上传文件，请先在 SFTP 客户端完成上传')
    if len(entries) > _SFTP_MAX_FILES:
        raise _UserFacingUploadError(f'文件数超过上限 {_SFTP_MAX_FILES}')

    request_data['total_files'] = len(entries)
    result = [entry for entry in fields['result_json'] if isinstance(entry, dict) and entry.get('path')]
    processed_paths = {str(entry.get('path')) for entry in result}
    new_bytes = int(request_data.get('new_bytes') or 0)
    new_files = int(request_data.get('new_files') or 0)
    batch_files = 0
    batch_bytes = 0
    for key, file_path, size_bytes in entries:
        try:
            normalized = ds._normalize_dataset_upload_path(file_path)
        except ValidationError as exc:
            raise _UserFacingUploadError(str(exc)) from exc
        if normalized in processed_paths:
            continue
        if batch_files and (batch_files >= _SFTP_BATCH_FILES or batch_bytes + size_bytes > _SFTP_BATCH_BYTES):
            break
        head = storage.head(key)
        if head is None:
            raise _UserFacingUploadError(f'上传对象已不存在，请重新上传: {normalized}')
        actual_size = int(head.size_bytes or 0)
        if actual_size < 0 or actual_size > ds._DIRECTORY_UPLOAD_MAX_FILE_SIZE:
            raise _UserFacingUploadError(f'文件大小超过单文件上限: {normalized}')
        try:
            blob_hash = storage.sha256(key)
        except Exception as exc:
            raise _UserFacingUploadError(f'文件读取失败，请稍后重试: {normalized}') from exc
        if not isinstance(blob_hash, str) or not re.fullmatch(r'[0-9a-f]{64}', blob_hash):
            raise _UserFacingUploadError(f'文件哈希校验失败: {normalized}')
        cas_key = ds._cas_object_key(blob_hash)
        existed = storage.head(cas_key) is not None
        if not existed:
            try:
                if actual_size == 0:
                    storage.write(cas_key, b'', content_type='application/octet-stream')
                else:
                    storage.compose(
                        cas_key,
                        ({'key': key, 'size_bytes': actual_size},),
                        content_type='application/octet-stream',
                    )
            except Exception as exc:
                raise _UserFacingUploadError(f'文件入库失败，请稍后重试: {normalized}') from exc
            ds._record_verified_blob(project_id, blob_hash, actual_size)
            new_bytes += actual_size
            new_files += 1
        result.append({
            'path': normalized,
            'size_bytes': actual_size,
            'mime_type': mimetypes.guess_type(normalized)[0] or '',
            'content_type': 'application/octet-stream',
            'blob_hash': blob_hash,
        })
        processed_paths.add(normalized)
        batch_files += 1
        batch_bytes += actual_size
    request_data['new_bytes'] = new_bytes
    request_data['new_files'] = new_files

    if len(processed_paths) < len(entries):
        return {
            'state': 'queued',
            'processed_files': len(processed_paths),
            'claim_until': 0,
            'result_json': result,
            'request_json': request_data,
        }

    try:
        ds._assert_storage_quota(
            actor,
            project_id=project_id,
            incoming_bytes=new_bytes,
            incoming_inodes=new_files,
        )
    except Exception as exc:
        if not _is_validation_error(exc):
            raise
        _cleanup_sftp_staging(plugin, project_id, dataset_id, version)
        raise _UserFacingUploadError(
            f'{exc}；已清理本次上传文件，请调整配额后重新上传'
        ) from exc
    expected_session = f'sftp-{operation_id[:28]}'
    try:
        manifest = ds._write_directory_manifest(
            plugin,
            project_id=project_id,
            dataset_id=dataset_id,
            version=version,
            expected_session=expected_session,
            manifest_files=result,
        )
    except Exception as exc:
        if _is_validation_error(exc):
            _cleanup_sftp_staging(plugin, project_id, dataset_id, version)
            raise _UserFacingUploadError(
                f'{exc}；已清理本次上传文件，请重新上传'
            ) from exc
        raise _UserFacingUploadError('生成数据集清单失败，请稍后重试') from exc

    try:
        version_dto = ds.create_dataset_version(
            actor,
            dataset_id=dataset_id,
            version=version,
            content_hash=manifest['content_hash'],
            manifest_object_key=manifest['manifest_object_key'],
            total_size_bytes=manifest['total_size_bytes'],
            source_uri=f's3-object://plugin/training-core/{manifest["manifest_object_key"]}',
            branch_id=request_data.get('branch_id'),
        )
    except Conflict:
        existing = ds._repository().all(
            'DatasetVersion',
            (DataFilter('dataset_id', 'eq', dataset_id), DataFilter('version', 'eq', version)),
            maximum=1,
        )
        if not existing:
            raise
        version_dto = ds._C.dataset_version_to_dto(existing[0])
    except Exception as exc:
        if not _is_validation_error(exc):
            raise
        _cleanup_sftp_staging(plugin, project_id, dataset_id, version)
        raise _UserFacingUploadError(
            f'{exc}；已清理本次上传文件，请重新上传'
        ) from exc

    try:
        ds._consume_pending_directory_index(version_dto.id, manifest['manifest_object_key'])
    except Exception as exc:
        Log.warning(f'[training-core/dataset] SFTP 清单即时索引失败: {type(exc).__name__}')
    try:
        plugin.host_sftp_revoke_upload(prefix)
    except Exception as exc:
        Log.warning(f'[training-core/dataset] 吊销 SFTP 凭据失败: {type(exc).__name__}')
    try:
        for item in storage.list(prefix) or ():
            storage.delete(str(item.key))
    except Exception as exc:
        Log.warning(f'[training-core/dataset] 清理 SFTP staging 失败: {type(exc).__name__}')

    payload = {
        'id': version_dto.id,
        'dataset_id': version_dto.dataset_id,
        'project_id': version_dto.project_id,
        'version': version_dto.version,
        'content_hash': version_dto.content_hash,
        'manifest_object_key': version_dto.manifest_object_key,
        'total_size_bytes': version_dto.total_size_bytes,
        'source_uri': version_dto.source_uri,
        'branch_id': version_dto.branch_id,
        'parent_version_id': version_dto.parent_version_id,
        'created_by_id': version_dto.created_by_id,
        'created_at': version_dto.created_at.isoformat() if version_dto.created_at else None,
        'sample_count': version_dto.sample_count,
        'files_count': len(result),
    }
    return {
        'state': 'completed',
        'processed_files': len(result),
        'claim_until': 0,
        'result_json': payload,
        'request_json': request_data,
    }


def process(payload: object) -> dict:
    operation_id = _operation_id(payload)
    current = _get(operation_id)
    if (get_caller_plugin_id() != 'training-core' or get_actor_user_id(default=None) != current.fields['actor_user_id']
        or str(current.fields['project_id']) not in get_invocation_project_ids()):
        raise IDORError('上传操作身份不匹配')
    plugin = ds._storage_plugin()
    now = int(time.time())
    claim_seconds = _SFTP_CLAIM_SECONDS if current.fields['phase'] == 'sftp_commit' else 120
    try:
        with ds._data().transaction() as transaction:
            row = _get(operation_id, transaction)
            if row.fields['state'] in {'completed', 'failed'}:
                return _public(row)
            if row.fields['state'] == 'running' and row.fields['claim_until'] > now:
                return _public(row)
            row = _repo(transaction).update(row.key, UpdateRecord({'state': 'running',
                'claim_until': now + claim_seconds, 'attempts': row.fields['attempts'] + 1}), expected_version=row.version)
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
        if fields['phase'] == 'sftp_commit':
            updates = _process_sftp_commit(plugin, actor, operation_id, fields, project_id, dataset_id)
        else:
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
            # 可展示的校验错误保留原文；其余固定文案、不带异常类型或消息。
            'error_message': (
                str(exc) if isinstance(exc, _UserFacingUploadError)
                else '上传文件处理失败，请重试'
            ),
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
