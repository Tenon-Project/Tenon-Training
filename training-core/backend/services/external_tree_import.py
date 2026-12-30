"""通用外部文件树导入、版本提交与 CAS 引用回收。"""
from __future__ import annotations

import dataclasses
import base64
import hashlib
import json
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone

from ..dtos import ActorContext, ExternalTreeImportEntry, ExternalTreeImportStart
from ..exceptions import (
    Conflict,
    CrossPluginAuthzError,
    IDORError,
    MissingFieldError,
    NotFound,
    UnknownFieldError,
    ValidationError,
)
from ..repositories.external_tree_imports import ExternalTreeImportRepository
from ..repositories.project_access import ProjectAccessRepository
from ._auth import _current_caller_plugin_id, actor_required


DATASET_EXTERNAL_IMPORT_GC_TASK_TYPE = 'training_core.dataset_external_import_gc'
_LEASE_TTL_SECONDS = 30 * 60
# CVAT 下载可能在 30 分钟内合法开始，但解压与存储需要数小时。
# 签名下载令牌保持短时效；只延长经过认证、与回执绑定的数据库
# 最终化窗口。
_CVAT_FINALIZE_TTL_SECONDS = 6 * 60 * 60
# 归档导入尺寸守卫采用 1 TiB 天花板：CVAT 等大项目含镜像导出归档实测可达 50 GiB 级，
# 过小默认值会把合法大归档在下载阶段截断报 archive_download_size_exceeded。
_MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024 * 1024
_MAX_SINGLE_FILE_BYTES = 1024 * 1024 * 1024 * 1024
_MAX_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024 * 1024
_MAX_DERIVED_TEXT_BYTES = 1024 * 1024
_MAX_DERIVED_REPLACEMENT_MATCHES = 100_000


def _data():
    """读取插件数据客户端。"""
    from .. import _get_plugin

    return _get_plugin().ctx.data


def _repository() -> ExternalTreeImportRepository:
    """构造外部树导入仓储实例。"""
    return ExternalTreeImportRepository(_data())


def _require_member(actor: ActorContext, project_id: str) -> None:
    """校验项目作用域与项目成员身份。"""
    from ..invocation_scope import require_project_scope
    require_project_scope(project_id)
    access = ProjectAccessRepository(_data())
    if not access.exists(project_id):
        raise NotFound('项目不存在')
    if actor.is_superuser:
        return
    try:
        access.require_member(project_id, user_id=actor.user_id)
    except PermissionError as exc:
        raise IDORError('不是项目成员') from exc


def _utcnow() -> datetime:
    """返回当前 UTC 时间。"""
    return datetime.now(timezone.utc)


def _strict_payload(payload: Mapping[str, object], *, required: set[str], optional: set[str] = set()) -> dict:
    """严格校验 payload：未知字段与缺失必填字段都直接拒绝。"""
    if not isinstance(payload, Mapping):
        raise ValidationError('payload 必须是对象')
    unknown = set(payload) - required - optional
    if unknown:
        raise UnknownFieldError(unknown)
    missing = {field for field in required if field not in payload}
    if missing:
        raise MissingFieldError(missing)
    return dict(payload)


def _normalize_hashes(values) -> tuple[str, ...]:
    """归一化 SHA-256 哈希列表：校验格式并按序去重。"""
    if values is None:
        return ()
    if not isinstance(values, (list, tuple)):
        raise ValidationError('created_blob_hashes 必须是数组')
    result = {}
    for value in values:
        normalized = str(value or '').strip().lower()
        if len(normalized) != 64 or any(char not in '0123456789abcdef' for char in normalized):
            raise ValidationError('created_blob_hashes 包含非法 SHA-256')
        result[normalized] = None
    return tuple(result)


def assert_external_import_caller(
    actor: ActorContext,
    *,
    expected_caller_plugin_id: str,
) -> None:
    """断言 actor 的服务调用方与期望插件一致。"""
    if actor is None or not actor.service_caller_plugin_id:
        raise PermissionError('external_import_caller_denied')
    if actor.service_caller_plugin_id != str(expected_caller_plugin_id or '').strip():
        raise PermissionError('external_import_caller_mismatch')


def _require_trusted_caller(expected_caller_plugin_id: str) -> str:
    """校验当前可信 plugin_api 调用方并返回其插件 ID。"""
    trusted_caller = _current_caller_plugin_id()
    if not trusted_caller:
        raise CrossPluginAuthzError(
            caller_plugin_id='',
            required='可信 plugin_api 调用方上下文',
        )
    if trusted_caller != str(expected_caller_plugin_id or '').strip():
        raise CrossPluginAuthzError(
            caller_plugin_id=trusted_caller,
            required=f'调用方必须匹配 provider {expected_caller_plugin_id}',
        )
    return trusted_caller


def normalize_import_entries(
    entries: Iterable[Mapping[str, object] | ExternalTreeImportEntry],
) -> tuple[ExternalTreeImportEntry, ...]:
    """把导入条目归一为 ExternalTreeImportEntry 元组并按路径排序去重。"""
    normalized: list[ExternalTreeImportEntry] = []
    seen_paths: set[str] = set()
    for raw in tuple(entries or ()):
        if isinstance(raw, ExternalTreeImportEntry):
            entry = raw
        elif isinstance(raw, Mapping):
            unknown = set(raw) - {
                'path', 'sha256', 'blob_hash', 'size_bytes', 'object_key', 'mime_type',
            }
            if unknown:
                raise ValueError(f'unknown_import_entry_fields:{sorted(unknown)}')
            entry = ExternalTreeImportEntry(
                path=str(raw.get('path') or ''),
                blob_hash=str(raw.get('blob_hash') or raw.get('sha256') or ''),
                size_bytes=raw.get('size_bytes'),
                object_key=str(raw.get('object_key') or ''),
                mime_type=str(raw.get('mime_type') or 'application/octet-stream'),
            )
        else:
            raise ValueError('invalid_import_entry')
        if entry.path in seen_paths:
            raise ValueError('duplicate_import_path')
        seen_paths.add(entry.path)
        normalized.append(entry)
    if not normalized:
        raise ValueError('empty_import_entries')
    return tuple(sorted(normalized, key=lambda item: item.path))


def materialize_derived_import_entries(
    entries: Iterable[Mapping[str, object] | ExternalTreeImportEntry],
    *,
    plugin,
) -> tuple[tuple[Mapping[str, object] | ExternalTreeImportEntry, ...], tuple[str, ...]]:
    """在 training-core 自有 CAS 中物化受限的文本替换/追加条目。"""
    materialized: list[Mapping[str, object] | ExternalTreeImportEntry] = []
    created_hashes: list[str] = []
    for raw in tuple(entries or ()):
        if not isinstance(raw, Mapping) or not (
            'append_text_base64' in raw or 'text_replacements' in raw
        ):
            materialized.append(raw)
            continue
        allowed = {
            'path', 'source_sha256', 'source_object_key',
            'append_text_base64', 'text_replacements', 'mime_type',
        }
        unknown = set(raw) - allowed
        if unknown:
            raise ValidationError(f'派生导入条目包含未知字段: {sorted(unknown)}')
        source_hash = str(raw.get('source_sha256') or '').strip().lower()
        if len(source_hash) != 64 or any(char not in '0123456789abcdef' for char in source_hash):
            raise ValidationError('source_sha256 非法')
        expected_object_key = f'plugin/training-core/cas/{source_hash[:2]}/{source_hash}'
        if str(raw.get('source_object_key') or '') != expected_object_key:
            raise ValidationError('source_object_key 与 source_sha256 不匹配')
        source = plugin.host_storage_read(
            f'cas/{source_hash[:2]}/{source_hash}',
            max_bytes=_MAX_DERIVED_TEXT_BYTES,
        )
        if not isinstance(source, (bytes, bytearray)):
            raise ValidationError('源 CAS 对象不是字节内容')
        source = bytes(source)
        if len(source) > _MAX_DERIVED_TEXT_BYTES or hashlib.sha256(source).hexdigest() != source_hash:
            raise ValidationError('源 CAS 对象校验失败')
        try:
            source.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise ValidationError('源 CAS 对象必须是 UTF-8 文本') from exc

        payload = source
        replacements = raw.get('text_replacements')
        if replacements is not None:
            if not isinstance(replacements, (list, tuple)) or not 1 <= len(replacements) <= 16:
                raise ValidationError('text_replacements 必须包含 1 到 16 项')
            for index, replacement in enumerate(replacements):
                allowed_replacement_fields = {
                    'old_text_base64', 'new_text_base64', 'expected_count',
                }
                if (
                    not isinstance(replacement, Mapping)
                    or not {'old_text_base64', 'new_text_base64'}.issubset(replacement)
                    or set(replacement) - allowed_replacement_fields
                ):
                    raise ValidationError(f'text_replacements[{index}] 字段非法')
                old = _decode_derived_text(
                    replacement.get('old_text_base64'),
                    f'text_replacements[{index}].old_text_base64',
                    allow_empty=False,
                )
                new = _decode_derived_text(
                    replacement.get('new_text_base64'),
                    f'text_replacements[{index}].new_text_base64',
                    allow_empty=True,
                )
                expected_count = replacement.get('expected_count', 1)
                if (
                    isinstance(expected_count, bool)
                    or not isinstance(expected_count, int)
                    or not 1 <= expected_count <= _MAX_DERIVED_REPLACEMENT_MATCHES
                ):
                    raise ValidationError(f'text_replacements[{index}].expected_count 非法')
                actual_count = payload.count(old)
                if actual_count != expected_count:
                    if expected_count == 1:
                        raise ValidationError(f'text_replacements[{index}] 必须精确匹配一次')
                    raise ValidationError(
                        f'text_replacements[{index}] 匹配次数必须为 {expected_count}'
                    )
                payload = payload.replace(old, new)

        if 'append_text_base64' in raw:
            appended = _decode_derived_text(
                raw.get('append_text_base64'),
                'append_text_base64',
                allow_empty=False,
            )
            payload += appended
        if len(payload) > _MAX_DERIVED_TEXT_BYTES:
            raise ValidationError('派生文本超过大小限制')
        digest = hashlib.sha256(payload).hexdigest()
        relative_key = f'cas/{digest[:2]}/{digest}'
        mime_type = str(raw.get('mime_type') or 'text/plain')
        if plugin.host_storage_head(relative_key) is None:
            plugin.host_storage_write(relative_key, payload, content_type=mime_type)
            created_hashes.append(digest)
        materialized.append({
            'path': str(raw.get('path') or ''),
            'sha256': digest,
            'size_bytes': len(payload),
            'object_key': f'plugin/training-core/{relative_key}',
            'mime_type': mime_type,
        })
    return tuple(materialized), tuple(created_hashes)


def _decode_derived_text(value: object, field: str, *, allow_empty: bool) -> bytes:
    """严格解码派生文本字段，并限制单个变换的资源消耗。"""
    if not isinstance(value, str):
        raise ValidationError(f'{field} 必须是 base64 字符串')
    try:
        decoded = base64.b64decode(value, validate=True)
        decoded.decode('utf-8')
    except (ValueError, TypeError, UnicodeDecodeError) as exc:
        raise ValidationError(f'{field} 必须是 UTF-8 文本') from exc
    if (not allow_empty and not decoded) or len(decoded) > 64 * 1024 or b'\0' in decoded:
        raise ValidationError(f'{field} 为空、过大或包含 NUL')
    return decoded


def compute_tree_content_hash(entries: Iterable[ExternalTreeImportEntry]) -> str:
    """对文件树条目计算内容哈希（按路径排序，摘要含路径、blob 哈希与大小）。"""
    digest = hashlib.sha256()
    for entry in sorted(tuple(entries), key=lambda item: item.path):
        digest.update(entry.path.encode('utf-8'))
        digest.update(b'\0')
        digest.update(entry.blob_hash.encode('ascii'))
        digest.update(b'\0')
        digest.update(str(entry.size_bytes).encode('ascii'))
        digest.update(b'\n')
    return digest.hexdigest()


def _issue_external_archive_lease(**kwargs) -> dict[str, object]:
    """向宿主签发外部归档下载 lease 并归一返回字段。"""
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        raise RuntimeError('training-core plugin instance is not available')
    result = plugin.host_issue_external_archive_lease(
        caller_plugin_id=kwargs['caller_plugin_id'],
        project_id=kwargs['project_id'],
        egress=kwargs['egress'],
        target_prefix='cas',
        expires_at=kwargs['expires_at'],
        max_archive_bytes=kwargs.get('max_archive_bytes', _MAX_ARCHIVE_BYTES),
        max_files=kwargs.get('max_files', 100_000),
        max_single_file_bytes=kwargs.get('max_single_file_bytes', _MAX_SINGLE_FILE_BYTES),
        max_uncompressed_bytes=kwargs.get('max_uncompressed_bytes', _MAX_UNCOMPRESSED_BYTES),
        max_compression_ratio=kwargs.get('max_compression_ratio', 200.0),
        lease_id=kwargs['lease_id'],
    )
    if isinstance(result, Mapping):
        return {
            'token': str(result.get('token') or ''),
            'lease_id': str(result.get('lease_id') or ''),
            'caller_plugin_id': str(result.get('caller_plugin_id') or ''),
            'target_plugin_id': str(result.get('target_plugin_id') or ''),
            'project_id': str(result.get('project_id') or ''),
            'expires_at': int(result.get('expires_at') or 0),
        }
    return {
        'token': str(result.token or ''),
        'lease_id': str(result.lease_id or ''),
        'caller_plugin_id': str(result.caller_plugin_id or ''),
        'target_plugin_id': str(result.target_plugin_id or ''),
        'project_id': str(result.project_id or ''),
        'expires_at': int(result.expires_at or 0),
    }


def _write_import_manifest(
    *,
    content_hash: str,
    entries: tuple[ExternalTreeImportEntry, ...],
    total_size_bytes: int,
) -> str:
    """写入外部树导入清单对象并返回其对象键。"""
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        raise RuntimeError('training-core plugin instance is not available')
    key = f'manifests/external/{content_hash}.json'
    payload = json.dumps(
        {
            'format': 'tenon.training.external-tree.v1',
            'content_hash': content_hash,
            'total_size_bytes': total_size_bytes,
            'files': [dataclasses.asdict(entry) for entry in entries],
        },
        sort_keys=True,
        separators=(',', ':'),
    ).encode('utf-8')
    plugin.host_storage_write(key, payload, content_type='application/json')
    return key


_GC_BATCH = 64


def enqueue_hash_batches(plugin, hashes, *, retry=0):
    for start in range(0, len(hashes), _GC_BATCH):
        batch = hashes[start:start + _GC_BATCH]
        digest = hashlib.sha256(':'.join(batch).encode('ascii')).hexdigest()
        plugin.host_enqueue_task(
            'default', DATASET_EXTERNAL_IMPORT_GC_TASK_TYPE, {'blob_hashes': list(batch), 'retry': retry},
            idempotency_key=f'training-core:dataset-blob-gc:{digest}:{retry}',
            delay_seconds=5 * retry,
        )


def _enqueue_gc(lease_id: str, blob_hashes: Iterable[str] = ()) -> None:
    """投递外部导入 CAS 垃圾回收任务；投递失败只记日志。"""
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        return
    try:
        hashes = _normalize_hashes(tuple(blob_hashes))
        if hashes:
            enqueue_hash_batches(plugin, hashes)
        else:
            plugin.host_enqueue_task(
                'default', DATASET_EXTERNAL_IMPORT_GC_TASK_TYPE, {'lease_id': str(lease_id)},
                idempotency_key=f'training-core:dataset-external-import-gc:{lease_id}',
            )
    except Exception as exc:
        from src.plugin_sdk import Log

        Log.warning(
            '[training-core/external-import] GC enqueue failed '
            f'lease_id={lease_id} error={type(exc).__name__}'
        )


def start_external_tree_import(
    actor: ActorContext,
    request: ExternalTreeImportStart,
) -> dict[str, object]:
    """发起外部文件树导入：建 lease 记录并向宿主签发下载凭证。

    更新目标（target_dataset_id）时校验数据集名称未变化。CVAT 出口
    使用更长的最终化窗口，其余出口与下载令牌同 TTL。

    Args:
        actor: 调用身份，须为项目成员且与 actor_user_id 一致。
        request: 类型化的导入请求。

    Returns:
        含 ``lease_id``、下载令牌 ``lease`` 与 ``expires_at`` 的字典。

    Raises:
        IDORError: 未授权、actor 不一致或非项目成员。
        Conflict: 更新目标名称已变化。
        ValidationError: 宿主返回的 lease 与请求不一致。
    """
    if actor is None or bool(actor.is_anonymous):
        raise IDORError('未授权')
    if not isinstance(request, ExternalTreeImportStart):
        raise ValidationError('request 必须是 ExternalTreeImportStart')
    if actor.user_id != request.actor_user_id and not actor.is_superuser:
        raise IDORError('actor_user_id 与当前用户不一致')
    _require_member(actor, request.project_id)
    repository = _repository()
    if request.target_dataset_id:
        dataset, _, _ = repository.update_target(_data(), project_id=request.project_id,
            dataset_id=request.target_dataset_id, branch_id=request.target_branch_id,
            source_version_id=request.source_version_id, source_uri=request.source_uri,
            caller_plugin_id=request.caller_plugin_id, bootstrap_main=request.bootstrap_main)
        if dataset.fields["name"] != request.dataset_name:
            raise Conflict("更新目标数据集名称已变化，请刷新")
    now = _utcnow()
    expires_at_epoch = int((now + timedelta(seconds=_LEASE_TTL_SECONDS)).timestamp())
    finalize_expires_at = (now + timedelta(seconds=_CVAT_FINALIZE_TTL_SECONDS)
        if request.caller_plugin_id == 'training-cvat' and request.egress == 'cvat_api'
        else datetime.fromtimestamp(expires_at_epoch, tz=timezone.utc))
    placeholder_hash = hashlib.sha256(
        f'issuing:{request.project_id}:{request.actor_user_id}:{_utcnow().isoformat()}'.encode(),
    ).hexdigest()
    lease_record = repository.create_lease(
        request, placeholder_hash=placeholder_hash,
        expires_at=finalize_expires_at,
    )
    lease_id = lease_record.id

    try:
        lease = _issue_external_archive_lease(
            lease_id=lease_id,
            caller_plugin_id=request.caller_plugin_id,
            project_id=str(request.project_id),
            egress=request.egress,
            expires_at=expires_at_epoch,
        )
        if (
            lease['lease_id'] != lease_id
            or lease['caller_plugin_id'] != request.caller_plugin_id
            or lease['target_plugin_id'] != 'training-core'
            or lease['project_id'] != str(request.project_id)
            or not lease['token']
        ):
            raise ValidationError('宿主返回的外部归档 lease 与请求不一致')
        token_hash = hashlib.sha256(lease['token'].encode('utf-8')).hexdigest()
        repository.update_lease(lease_record, {
            'status': 'issued', 'lease_token_hash': token_hash,
        })
        return {
            'lease_id': lease_id,
            'lease': lease['token'],
            'expires_at': expires_at_epoch,
        }
    except Exception:
        repository.mark_aborted(lease_id, ())
        raise


def _load_lease_for_actor(lease_id: str, actor: ActorContext):
    """读取 lease 并校验调用者为发起用户或超管。"""
    lease = _repository().get_lease(lease_id)
    if lease is None:
        raise NotFound('外部导入 lease 不存在')
    if not actor.is_superuser and int(lease.actor_user_id) != int(actor.user_id):
        raise IDORError('仅导入发起用户可完成或终止导入')
    _require_member(actor, lease.project_id)
    return lease


def _verify_import_result(lease, data):
    """经宿主核验外部归档回执与条目摘要，返回原始条目与新建哈希。"""
    from .. import _get_plugin
    plugin = _get_plugin()
    if plugin is None:
        raise RuntimeError('training-core plugin instance is not available')
    originals = normalize_import_entries(data['original_entries'])
    created_hashes = _normalize_hashes(data.get('created_blob_hashes') or ())
    def digest(value):
        return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    verified = plugin.host_verify_external_archive_result(receipt=data['receipt'],
        lease_id=lease.id, caller_plugin_id=lease.caller_plugin_id, project_id=lease.project_id,
        entries_digest=digest([[item.path, item.blob_hash, item.size_bytes, item.object_key] for item in originals]),
        created_hashes_digest=digest(sorted(created_hashes)))
    if verified is not True:
        raise ValidationError('外部导入回执无效')
    return originals, created_hashes


def finalize_external_tree_import(
    actor: ActorContext,
    payload: Mapping[str, object],
    *,
    caller_plugin_id: str = '',
):
    """完成外部树导入：核验回执、物化派生条目并固化数据集版本。

    条目必须属于本次导入（原始条目或派生自本次导入的源文件）；
    content_hash 与 total_size_bytes 必须与文件树一致。失败时把
    lease 置为 aborted 并投递 GC。

    Args:
        actor: 调用身份，须为 lease 发起用户。
        payload: 含 lease_id、回执与条目数据的严格 payload。
        caller_plugin_id: 可选的期望调用方插件 ID。

    Returns:
        固化后的 DatasetVersion 记录。

    Raises:
        IDORError: 未授权或跨用户访问。
        Conflict: lease 状态不允许 finalize 或已过期。
        ValidationError: 回执无效、哈希/大小不一致或条目越界。
    """
    if actor is None or bool(actor.is_anonymous):
        raise IDORError('未授权')
    data = _strict_payload(
        payload,
        required={'lease_id', 'total_size_bytes', 'entries', 'original_entries', 'receipt'},
        optional={'content_hash', 'created_blob_hashes'},
    )
    lease = _load_lease_for_actor(str(data['lease_id']), actor)
    if caller_plugin_id and caller_plugin_id != lease.caller_plugin_id:
        raise CrossPluginAuthzError(
            caller_plugin_id=caller_plugin_id,
            required=f'调用方须为 {lease.caller_plugin_id}',
        )
    if lease.status == 'completed' and lease.dataset_version_id:
        version = _repository().version(lease.dataset_version_id)
        if version is None:
            raise Conflict('已完成 lease 缺少 DatasetVersion')
        return version
    if lease.status not in {'issued', 'finalizing'}:
        raise Conflict(f'lease 状态不允许 finalize: {lease.status}')
    if lease.expires_at and lease.expires_at <= _utcnow():
        raise Conflict('外部导入 lease 已过期')
    originals, created_hashes = _verify_import_result(lease, data)
    original_files = {(item.path, item.blob_hash, item.size_bytes, item.object_key) for item in originals}
    original_sources = {(item.blob_hash, item.object_key) for item in originals}
    raw_entries = tuple(data['entries'] or ())
    for raw in raw_entries:
        if isinstance(raw, Mapping) and ('append_text_base64' in raw or 'text_replacements' in raw):
            if (str(raw.get('source_sha256') or ''), str(raw.get('source_object_key') or '')) not in original_sources:
                raise ValidationError('派生文件不属于本次导入')
        else:
            entry = normalize_import_entries((raw,))[0]
            if (entry.path, entry.blob_hash, entry.size_bytes, entry.object_key) not in original_files:
                raise ValidationError('文件不属于本次导入')
    derived_created: tuple[str, ...] = ()
    if any(
        isinstance(item, Mapping)
        and ('append_text_base64' in item or 'text_replacements' in item)
        for item in raw_entries
    ):
        from .. import _get_plugin

        plugin = _get_plugin()
        if plugin is None:
            raise RuntimeError('training-core plugin instance is not available')
        raw_entries, derived_created = materialize_derived_import_entries(raw_entries, plugin=plugin)
    entries = normalize_import_entries(raw_entries)
    computed_content_hash = compute_tree_content_hash(entries)
    content_hash = str(data.get('content_hash') or '').strip().lower()
    if content_hash and computed_content_hash != content_hash:
        raise ValidationError('content_hash 与文件树不一致')
    content_hash = computed_content_hash
    total_size_bytes = data['total_size_bytes']
    if isinstance(total_size_bytes, bool) or not isinstance(total_size_bytes, int) or total_size_bytes < 0:
        raise ValidationError('total_size_bytes 必须是非负整数')
    if sum(entry.size_bytes for entry in entries) != total_size_bytes:
        raise ValidationError('total_size_bytes 与文件树不一致')
    created_hashes = _normalize_hashes(created_hashes + derived_created)

    repository = _repository()
    lease = repository.claim_finalize(lease, created_hashes, clock=_utcnow)
    if lease.status == 'completed' and lease.dataset_version_id:
        version = repository.version(lease.dataset_version_id)
        if version is None:
            raise Conflict('已完成 lease 缺少 DatasetVersion')
        return version

    try:
        manifest_object_key = _write_import_manifest(
            content_hash=content_hash,
            entries=entries,
            total_size_bytes=total_size_bytes,
        )
        version = repository.finalize(
            lease, entries=entries, content_hash=content_hash,
            manifest_object_key=manifest_object_key, total_size_bytes=total_size_bytes,
            actor_user_id=actor.user_id,
        )
        unused_created_hashes = tuple(
            blob_hash for blob_hash in created_hashes
            if blob_hash not in {entry.blob_hash for entry in entries}
        )
        if unused_created_hashes:
            _enqueue_gc(lease.id, unused_created_hashes)
        return version
    except Exception:
        repository.mark_aborted(lease.id, created_hashes)
        _enqueue_gc(lease.id)
        raise


def abort_external_tree_import(
    actor: ActorContext,
    lease_id: str,
    *,
    caller_plugin_id: str = '',
    created_blob_hashes=(),
    original_entries=(),
    receipt: str = '',
) -> dict[str, object]:
    """终止外部导入：标记 lease 为 aborted 并投递 CAS 回收。

    Args:
        actor: 调用身份，须为 lease 发起用户。
        lease_id: lease ID。
        caller_plugin_id: 可选的期望调用方插件 ID。
        created_blob_hashes: 可选的已创建 blob 哈希（终止前会核验回执）。
        original_entries: 可选的原始条目（配合回执核验）。
        receipt: 可选的宿主回执。

    Returns:
        含 ``lease_id`` 与 ``status`` 的结果字典。

    Raises:
        NotFound: lease 不存在。
        ValidationError: 回执核验失败。
    """
    if actor is None or bool(actor.is_anonymous):
        raise IDORError('未授权')
    candidate_hashes = _normalize_hashes(created_blob_hashes)
    lease = _load_lease_for_actor(str(lease_id), actor)
    if caller_plugin_id and caller_plugin_id != lease.caller_plugin_id:
        raise CrossPluginAuthzError(
            caller_plugin_id=caller_plugin_id,
            required=f'调用方须为 {lease.caller_plugin_id}',
        )
    if candidate_hashes:
        _verify_import_result(lease, {'original_entries': original_entries, 'receipt': receipt,
            'created_blob_hashes': candidate_hashes})
    updated = _repository().mark_aborted(lease.id, candidate_hashes)
    if updated is None:
        raise NotFound('外部导入 lease 不存在')
    _enqueue_gc(updated.id)
    return {'lease_id': updated.id, 'status': 'aborted'}


def dataset_external_import_gc_handler(payload=None) -> dict[str, int]:
    """worker 任务入口：回收未被引用的外部导入 CAS 对象。"""
    from .. import _get_plugin

    payload = _strict_payload(payload or {}, required=set(), optional={'lease_id', 'blob_hashes', 'retry', 'pass_remaining'})
    pass_remaining = payload.get('pass_remaining')
    if 'pass_remaining' in payload and (
        type(pass_remaining) is not int or pass_remaining < 1 or not payload.get('lease_id')
    ):
        raise ValidationError('回收批次范围无效')
    retry = payload.get('retry', 0)
    if type(retry) is not int or not 0 <= retry <= 3:
        raise ValidationError('回收重试次数无效')
    direct = _normalize_hashes(payload.get('blob_hashes'))
    plugin = _get_plugin()
    if plugin is None:
        raise Conflict('回收服务不可用')
    repository = _repository()
    deleted = retained = 0

    def collect(batch):
        nonlocal deleted, retained
        referenced = repository.referenced_hashes(batch)
        failed = []
        for digest in batch:
            if digest in referenced:
                retained += 1
                continue
            try:
                plugin.host_storage_delete(f'cas/{digest[:2]}/{digest}')
                deleted += 1
            except Exception:
                failed.append(digest)
                retained += 1
        return failed

    if direct:
        enqueue_hash_batches(plugin, direct[_GC_BATCH:], retry=retry)
        failed = collect(direct[:_GC_BATCH])
        if failed and retry < 3:
            enqueue_hash_batches(plugin, failed, retry=retry + 1)
        elif failed:
            raise Conflict('部分文件回收失败，请重试')
    lease_id = str(payload.get('lease_id') or '').strip()
    if lease_id or not direct:
        budget = _GC_BATCH
        for lease in repository.gc_leases(lease_id=lease_id, now=_utcnow()):
            candidates = _normalize_hashes(lease.candidate_blob_hashes)
            pending = min(len(candidates), pass_remaining or len(candidates))
            if not pending:
                continue
            size = min(budget, pending)
            batch, tail = candidates[:size], candidates[size:]
            failed = collect(batch)
            remaining = [*tail, *failed]
            saved = repository.update_lease(lease, {'candidate_blob_hashes_json': remaining})
            unvisited = pending - size
            if unvisited or (remaining and retry < 3):
                next_retry = retry if unvisited else retry + 1
                plugin.host_enqueue_task(
                    'default', DATASET_EXTERNAL_IMPORT_GC_TASK_TYPE,
                    {'lease_id': lease.id, 'retry': next_retry,
                     'pass_remaining': unvisited or len(remaining)}, delay_seconds=5 * next_retry,
                    idempotency_key=f'training-core:dataset-external-import-gc:{lease.id}:{saved.version}',
                )
            elif remaining:
                raise Conflict('部分文件回收失败，请重试')
            budget -= len(batch)
            if not budget:
                break
    return {'deleted': deleted, 'retained': retained}


@actor_required(allow_observer=False)
def api_external_tree_import_source(actor, payload: Mapping[str, object]) -> dict[str, object] | None:
    """核验精确的 provider 来源归属，而不是任意的版本元数据。"""
    caller = _require_trusted_caller('training-cvat')
    data = _strict_payload(payload, required={'project_id', 'dataset_id', 'version_id', 'source_uri'},
                           optional={'branch_id', 'bootstrap_main'})
    project = str(data['project_id'])
    _require_member(actor, project)
    repository = _repository()
    arguments = dict(project_id=project, dataset_id=str(data['dataset_id']),
                     source_uri=str(data['source_uri']), caller_plugin_id=caller)
    if data.get('branch_id'):
        dataset, _, version = repository.update_target(_data(), **arguments,
            branch_id=str(data['branch_id']), source_version_id=str(data['version_id']),
            bootstrap_main=data.get('bootstrap_main') is True)
    else:
        result = repository.verified_source(_data(), **arguments, version_id=str(data['version_id']))
        if result is None:
            return None
        dataset, version = result
    return {'dataset_name': dataset.fields['name'], 'archived': bool(dataset.fields['archived']),
            'version': version.version, 'version_id': version.id, 'dataset_id': version.dataset_id,
            'content_hash': version.content_hash}


@actor_required(allow_observer=False)
def api_external_tree_import_start(actor, payload: Mapping[str, object]) -> dict[str, object]:
    """API 入口：校验可信调用方后发起外部树导入。"""
    data = _strict_payload(
        payload,
        required={
            'project_id', 'dataset_name', 'version', 'caller_plugin_id',
            'actor_user_id', 'source_uri',
        },
        optional={'egress', 'target_dataset_id', 'target_branch_id', 'source_version_id', 'bootstrap_main'},
    )
    _require_trusted_caller(str(data['caller_plugin_id']))
    request = ExternalTreeImportStart(
        project_id=str(data['project_id']),
        dataset_name=str(data['dataset_name']),
        version=str(data['version']),
        caller_plugin_id=str(data['caller_plugin_id']),
        actor_user_id=data['actor_user_id'],
        source_uri=str(data['source_uri']),
        egress=str(data.get('egress') or 'external_api'),
        target_dataset_id=str(data.get('target_dataset_id') or ''),
        target_branch_id=str(data.get('target_branch_id') or ''),
        source_version_id=str(data.get('source_version_id') or ''),
        bootstrap_main=data.get('bootstrap_main', False),
    )
    return start_external_tree_import(actor, request)


@actor_required(allow_observer=False)
def api_external_tree_import_finalize(actor, payload: Mapping[str, object]) -> dict[str, object]:
    """API 入口：校验可信调用方后完成外部树导入。"""
    if not isinstance(payload, Mapping):
        raise ValidationError('payload 必须是对象')
    lease_id = str(payload.get('lease_id') or '').strip()
    lease = _load_lease_for_actor(lease_id, actor)
    trusted_caller = _require_trusted_caller(lease.caller_plugin_id)
    return dataclasses.asdict(finalize_external_tree_import(
        actor,
        payload,
        caller_plugin_id=trusted_caller,
    ))


@actor_required(allow_observer=False)
def api_external_tree_import_inspect(actor, payload: Mapping[str, object]) -> dict[str, object]:
    """读取单个授权范围内的 lease，到期时原子过期；绝不暴露令牌或导入数据。"""
    data = _strict_payload(payload, required={'lease_id'})
    lease = _load_lease_for_actor(str(data['lease_id']), actor)
    _require_trusted_caller(lease.caller_plugin_id)
    # 过期持久化与 finalize 使用同一 lease CAS。看似已过期的 issued
    # 行投影本身不构成重试的授权。
    lease = _repository().expire_lease_if_due(lease.id, now=_utcnow())
    status = lease.status
    version = None
    if status == 'completed':
        version = _repository().version(lease.dataset_version_id)
        if version is None:
            raise Conflict('已完成 lease 缺少 DatasetVersion')
    return {'lease_id': lease.id, 'status': status,
        'expires_at': int(lease.expires_at.timestamp()),
        'dataset_version': dataclasses.asdict(version) if version else None}


@actor_required(allow_observer=False)
def api_external_tree_import_abort(actor, payload: Mapping[str, object]) -> dict[str, object]:
    """API 入口：校验可信调用方后终止外部树导入。"""
    data = _strict_payload(
        payload,
        required={'lease_id'},
        optional={'created_blob_hashes', 'original_entries', 'receipt'},
    )
    lease = _load_lease_for_actor(str(data['lease_id']), actor)
    trusted_caller = _require_trusted_caller(lease.caller_plugin_id)
    return abort_external_tree_import(
        actor,
        str(data['lease_id']),
        caller_plugin_id=trusted_caller,
        created_blob_hashes=data.get('created_blob_hashes') or (),
        original_entries=data.get('original_entries') or (), receipt=data.get('receipt') or '',
    )


__all__ = [
    'DATASET_EXTERNAL_IMPORT_GC_TASK_TYPE',
    'abort_external_tree_import',
    'api_external_tree_import_abort',
    'api_external_tree_import_finalize',
    'api_external_tree_import_inspect',
    'api_external_tree_import_start',
    'assert_external_import_caller',
    'compute_tree_content_hash',
    'dataset_external_import_gc_handler',
    'finalize_external_tree_import',
    'materialize_derived_import_entries',
    'normalize_import_entries',
    'start_external_tree_import',
]
