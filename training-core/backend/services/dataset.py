"""training-core 数据集服务：数据集/版本的创建、上传、索引、回收与下发全生命周期。"""

from __future__ import annotations

from src.plugin_sdk.optional_member import read_optional_member

import hashlib
import io
import json
import mimetypes
import os
import re
import tarfile
import tempfile
import time
import uuid
import zipfile
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Iterable, List, Optional, Tuple

from src.plugin_sdk import Log
from src.plugin_sdk.data import CreateRecord, DataFilter, DataPredicate, DataQuery, DataSort, DataTransaction, NamedQueryRequest, RelationFilter
from src.plugin_sdk.errors import (
    PluginConflictError,
    PluginPermissionError,
    PluginQuotaError,
    PluginUnavailableError,
)

from ..dtos import ActorContext, DatasetListSummaryDTO, DatasetUploadFileSpec, DatasetVersionDTO, DatasetVersionPageDTO
from ..exceptions import ApprovalRejected, Conflict, Forbidden, IDORError, NotFound, RunnerDatasetIntegrityError, RunnerDatasetLimitError, UpstreamUnavailable, ValidationError
from ..repositories.datasets import DatasetRecord, DatasetRepository, stable_key
from ..models import JobState, ProjectRole
from ..repositories.project_management import ProjectManagementRepository
from . import _common as _C


_MAX_FILE_SIZE_FOR_CAS = 500 * 1024 * 1024   # 单文件超过 500MB 不写 CAS，仅记录元信息
_INDEXING_TIMEOUT_SECONDS = 300              # 整体索引超时 5 分钟
_CAS_PREFIX = 'cas'                          # CAS 对象 key 前缀（在 plugin namespace 内）
_DOWNLOAD_CHUNK_SIZE = 1024 * 1024           # 1 MiB 流式下载块
_DATASET_MANIFEST_FORMAT = 'tenon.training.dataset.v1'
_DIRECTORY_UPLOAD_CHUNK_SIZE = 8 * 1024 * 1024
_DIRECTORY_PREPARE_MAX_FILES = 64
# 文件数与分块数都不设业务上限：散图数据集动辄数万个小文件，任何按文件数
# 封顶的阈值都会把正常业务挡在门外。容量由项目/用户的存储配额（字节）约束。
_DIRECTORY_UPLOAD_MAX_PATH_LENGTH = 500
_DIRECTORY_UPLOAD_MAX_FILE_SIZE = 1024 * 1024 * 1024
#: SFTP 上传版本段：作为 S3 前缀一部分，只允许单段安全字符。
_SFTP_VERSION_SEGMENT_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$')
DATASET_INDEX_TASK_TYPE = 'training_core.dataset_index'
RESERVED_DATASET_RECLAIM_TASK_TYPE = 'training_core.reclaim_reserved_datasets'
#: 逐文件签发 URL 与打包 tar 的切换阈值。少量文件直接发签名 URL 最省事；
#: 超过该数量则打包，避免节点建立数万条连接。
_RUNNER_TAR_FILE_THRESHOLD = 512
# Bound one scheduling/materialization pass (100 complete SDK pages).
# Directory uploads still use the user/project byte quota, not this dispatch cap.
_RUNNER_DATASET_MAX_FILES = 50_000
_RUNNER_DATASET_MAX_BYTES = 100 * 1024 * 1024 * 1024
_RUNNER_DATASET_MANIFEST_BYTES = 20 * 1024 * 1024
_RUNNER_TAR_MAX_VOLUMES = 100
#: tar 分卷大小上限。单卷过大不便断点续传与重试。
_RUNNER_TAR_VOLUME_BYTES = 4 * 1024 * 1024 * 1024
#: 分卷内部的上传分段大小。打包按此粒度落对象再由服务端拼接，
#: 内存占用恒等于一段而不是整卷（4GiB 整卷入内存会直接 OOM）。
_RUNNER_TAR_SEGMENT_BYTES = 64 * 1024 * 1024
_PENDING_DIRECTORY_INDEX_TTL_SECONDS = 3600
_PENDING_DIRECTORY_INDEX_MAX_ENTRIES = 256
_pending_directory_indexes: dict[str, tuple[float, list[dict]]] = {}


def _same_uuid_text(left: object, right: object) -> bool:
    """接受同一 UUID 的带连字符与紧凑表示，避免跨 API 投影错配。"""
    left_text = str(left or '').replace('-', '').lower()
    right_text = str(right or '').replace('-', '').lower()
    return bool(left_text and right_text) and left_text == right_text


def _data():
    """返回插件上下文的数据层句柄；插件不可用时抛出 RuntimeError。"""
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        raise RuntimeError('training-core 插件上下文不可用')
    return plugin.ctx.data


def _repository(source=None) -> DatasetRepository:
    """构造数据集仓储；未传入数据源时使用插件上下文数据层。"""
    return DatasetRepository(source or _data())


def _require_project(actor: ActorContext, project_id: str):
    """校验调用者是项目成员（或超管/所有者）并返回项目记录。

    Raises:
        NotFound: 项目不存在。
        IDORError: 调用者不是项目成员。
    """
    projects = ProjectManagementRepository(_data())
    project = projects.project(project_id)
    if project is None:
        raise NotFound('项目不存在')
    if actor.is_superuser or project.owner_user_id == actor.user_id:
        return project
    if projects.member(project_id, actor.user_id) is None:
        raise IDORError('不是项目成员')
    return project


def _require_project_admin(actor: ActorContext, project_id: str):
    """校验调用者具备项目管理员权限（所有者/ADMIN/超管）并返回项目记录。

    Raises:
        NotFound: 项目不存在。
        IDORError: 调用者不具备项目管理员权限。
    """
    projects = ProjectManagementRepository(_data())
    project = projects.project(project_id)
    if project is None:
        raise NotFound('项目不存在')
    if actor.is_superuser or project.owner_user_id == actor.user_id:
        return project
    member = projects.member(project_id, actor.user_id)
    if member is None or member.role not in {ProjectRole.OWNER, ProjectRole.ADMIN}:
        raise IDORError('需要项目管理员权限')
    return project


def _release_external_blob_references(
    repository: DatasetRepository, version_ids,
) -> tuple[str, ...]:
    """删除版本文件索引并递减仅由外部导入维护的 CAS 引用。"""
    normalized_ids = tuple(version_ids or ())
    if not normalized_ids:
        return ()
    hashes = Counter()
    for start in range(0, len(normalized_ids), 200):
        filters = (DataFilter('version_id', 'in', normalized_ids[start:start + 200]),)
        while files := repository.top('DatasetFile', filters, limit=500):
            repository.delete_files(files)
            hashes.update(row.blob_hash for row in files if row.blob_hash)
    released = tuple(sorted(hashes))
    for start in range(0, len(released), 200):
        references = repository.all(
            'DatasetBlobReference', (DataFilter('blob_hash', 'in', released[start:start + 200]),),
            maximum=200,
        )
        for reference in references:
            if reference.ref_count > 0:
                remaining = max(0, reference.ref_count - hashes[reference.blob_hash])
                repository.update(reference, {'ref_count': remaining})
    return released


def _enqueue_external_import_gc(blob_hashes) -> None:
    """为已释放引用的外部导入 blob 入队垃圾回收任务（幂等键按摘要去重）。"""
    hashes = tuple(sorted(set(str(value) for value in (blob_hashes or ()) if value)))
    if not hashes:
        return
    from .. import _get_plugin
    from .external_tree_import import enqueue_hash_batches

    plugin = _get_plugin()
    if plugin is not None:
        enqueue_hash_batches(plugin, hashes)


def _cas_object_key(blob_hash: str) -> str:
    """CAS 在 plugin namespace 下的 key：cas/<hash[:2]>/<hash>"""
    return f'{_CAS_PREFIX}/{blob_hash[:2]}/{blob_hash}'


def _normalize_content_hash(value: str) -> str:
    """校验并规范化 content_hash 为 64 字符小写 hex。

    Raises:
        ValidationError: 为空或不是 64 字符 lowercase hex。
    """
    if not value or not isinstance(value, str):
        raise ValidationError('content_hash 必填')
    cleaned = value.strip().lower()
    if len(cleaned) != 64 or not all(c in '0123456789abcdef' for c in cleaned):
        raise ValidationError('content_hash 必须是 64 字符 lowercase hex')
    return cleaned


def _validate_manifest_reference(project_id: str, key: str) -> str:
    """校验上传清单对象 key 归属当前项目且不含路径穿越。

    Raises:
        ValidationError: key 不属于当前项目或含非法路径片段。
    """
    if not key:
        return ''
    key = _storage_relative_key(key)
    parts = key.split('/')
    if ('\\' in key or '\x00' in key or any(part in ('', '.', '..') for part in parts)
            or len(parts) < 3 or parts[0] not in {'datasets', 'upload-manifests'}
            or not _same_uuid_text(parts[1], project_id)):
        raise ValidationError('上传对象不属于当前项目')
    return key


def _presigned_put_url_value(result) -> str:
    """从存储端口返回值中提取具体的 PUT URL。

    Raises:
        ValidationError: 存储端口未返回可用 URL。
    """
    if isinstance(result, str):
        return result
    url = result.url
    if isinstance(url, str) and url.strip():
        return url
    if isinstance(result, dict):
        url = result.get('url')
        if isinstance(url, str) and url.strip():
            return url
    raise ValidationError('生成上传 URL 失败: storage port 未返回可用 URL')


def _metadata_etag_value(metadata) -> str:
    """从存储元数据（对象或字典）中提取 ETag，缺失时返回空串。"""
    if metadata is None:
        return ''
    if isinstance(metadata, dict):
        return str(metadata.get('etag', '') or '')
    return str(metadata.etag or '')


def _metadata_size_value(metadata) -> int:
    """从存储元数据（对象或字典）中提取字节大小，缺失时返回 0。"""
    if metadata is None:
        return 0
    if isinstance(metadata, dict):
        return int(metadata.get('size_bytes', metadata.get('size', 0)) or 0)
    return int(metadata.size_bytes or 0)


def _temporary_credentials_value(result) -> dict:
    """规范化 S3 临时凭据并校验必填字段完整。

    Raises:
        ValidationError: 凭据缺少 bucket/prefix/access_key/secret_key/session_token。
    """
    if isinstance(result, dict):
        data = dict(result)
    else:
        data = {
            'endpoint': result.endpoint,
            'bucket': result.bucket,
            'prefix': result.prefix,
            'access_key': result.access_key,
            'secret_key': result.secret_key,
            'session_token': result.session_token,
            'expiration': result.expiration,
            'expires_at': result.expires_at,
            'actions': result.actions,
        }
    required = ('bucket', 'prefix', 'access_key', 'secret_key', 'session_token')
    missing = [field for field in required if not data.get(field)]
    if missing:
        raise ValidationError(f'S3存储 临时凭据不完整: {", ".join(missing)}')
    return {
        'endpoint': str(data.get('endpoint') or ''),
        'bucket': str(data.get('bucket') or ''),
        'prefix': str(data.get('prefix') or ''),
        'access_key': str(data.get('access_key') or ''),
        'secret_key': str(data.get('secret_key') or ''),
        'session_token': str(data.get('session_token') or ''),
        'expiration': str(data.get('expiration') or ''),
        'expires_at': int(data.get('expires_at') or 0),
        'actions': list(data.get('actions') or []),
    }


def _metadata_hash_fallback(*, object_key: str, etag: str, size_bytes: int) -> str:
    """由对象 key 与 ETag 推导确定性 64 位 content_hash（无客户端 hash 时的兜底）。"""
    etag_clean = str(etag or '').strip('"')
    if etag_clean and len(etag_clean) == 32 and all(c in '0123456789abcdefABCDEF' for c in etag_clean):
        suffix = hashlib.sha256((object_key + etag_clean).encode('utf-8')).hexdigest()[:32]
        return etag_clean.lower() + suffix
    return hashlib.sha256(f'{object_key}:{etag_clean}:{int(size_bytes)}'.encode('utf-8')).hexdigest()


def create_dataset(
    actor: ActorContext,
    *,
    project_id: str,
    name: str,
    version: str,
    content_hash: str,
    manifest_object_key: str = '',
    total_size_bytes: int = 0,
    source_uri: Optional[str] = None,
    branch_id: Optional[str] = None,
) -> DatasetVersionDTO:
    """创建数据集容器及其首个版本，并在存在清单对象时触发索引任务。

    Args:
        actor: 调用身份。
        project_id: 数据集归属项目。
        name: 数据集名称，项目内唯一。
        version: 首个版本号。
        content_hash: 64 字符小写 hex 内容摘要。
        manifest_object_key: 上传清单对象 key，可选。
        total_size_bytes: 版本总字节数。
        source_uri: 数据来源 URI，可选。
        branch_id: 目标分支 ID，可选。

    Returns:
        新建版本的 DTO。

    Raises:
        IDORError: 匿名身份。
        ValidationError: 参数校验失败。
        Conflict: 同名数据集或版本已存在。
        NotFound: 项目不存在或调用者不是成员。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    if not name or not name.strip():
        raise ValidationError('name 不能为空')
    if not version or not str(version).strip():
        raise ValidationError('version 不能为空')
    content_hash = _normalize_content_hash(content_hash)
    if total_size_bytes < 0:
        raise ValidationError('total_size_bytes 不能为负')

    _require_project(actor, project_id)
    manifest_object_key = _validate_manifest_reference(project_id, manifest_object_key)
    generation = stable_key('dataset-create', project_id, name.strip())
    try:
        with _data().transaction() as transaction_data:
            repository = _repository(transaction_data)
            ds = repository.create('Dataset', {
                'project_id': project_id, 'name': name.strip(), 'archived': False,
            }, write_key=generation)
            if not ds.created:
                raise Conflict(f'同名 Dataset 已存在: {name}')
            dsv = repository.create('DatasetVersion', {
                'dataset_id': ds.id, 'project_id': project_id, 'version': str(version),
                'content_hash': content_hash, 'manifest_object_key': manifest_object_key,
                'total_size_bytes': int(total_size_bytes), 'source_uri': source_uri or None,
                'branch_id': branch_id or '', 'parent_version_id': '',
                'created_by_id': actor.user_id,
            }, write_key=stable_key('dataset-version', ds.id, version))
            if not dsv.created:
                raise Conflict('Dataset 版本冲突')
            repository.emit_event(
                event_type='training.dataset.version.created', aggregate_id=dsv.id,
                project_id=project_id, generation=dsv.id, payload={
                    'dataset_id': ds.id, 'version_id': dsv.id, 'version': str(version),
                    'content_hash': content_hash, 'project_id': str(project_id),
                    'created_by_id': actor.user_id,
                },
            )
    except PluginConflictError as exc:
        raise Conflict(f'同名 Dataset 或版本已存在: {name}') from exc
    if manifest_object_key:
        _enqueue_dataset_index(dsv.id, manifest_object_key)

    return _C.dataset_version_to_dto(dsv)


def check_upload_availability(
    actor: ActorContext, *, project_id: str, name: str, version: str, dataset_id: str | None = None,
) -> dict:
    """检查数据集名称与版本号是否可用，供上传前预检。

    Returns:
        含 ``name_available`` 与 ``version_available`` 的字典。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    _require_project(actor, project_id)
    repository = _repository()
    if dataset_id:
        dataset = _require_upload_dataset(actor, project_id=project_id, dataset_id=dataset_id)
        if name and dataset.name != name:
            raise ValidationError('数据集名称与 ID 不匹配')
        name_available = True
    else:
        dataset = repository.first('Dataset', (
            DataFilter('project_id', 'eq', project_id), DataFilter('name', 'eq', name),
        ))
        name_available = dataset is None
    version_exists = dataset is not None and repository.first('DatasetVersion', (
        DataFilter('dataset_id', 'eq', dataset.id), DataFilter('version', 'eq', version),
    )) is not None
    return {'name_available': name_available, 'version_available': not version_exists}


def reserve_dataset(
    actor: ActorContext,
    *,
    project_id: str,
    name: str,
) -> dict:
    """创建数据集占名容器（不产生 DatasetVersion）。

    浏览器上传需要先拿到 dataset_id 才能上传字节，而用户提供的版本号
    必须等到上传完成后才写入，因此预留阶段只建容器。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    if not name or not name.strip():
        raise ValidationError('name 不能为空')

    _require_project(actor, project_id)
    try:
        ds = _repository().create('Dataset', {
            'project_id': project_id, 'name': name.strip(), 'archived': False,
        }, write_key=stable_key('dataset-reserve', project_id, name.strip()))
        if not ds.created:
            raise Conflict(f'同名 Dataset 已存在: {name}')
    except PluginConflictError as exc:
        raise Conflict(f'同名 Dataset 已存在: {name}') from exc

    return {
        'id': _C.to_uuid_str(ds.id),
        'project_id': _C.to_uuid_str(ds.project_id),
        'name': ds.name,
        'archived': bool(ds.archived),
        'created_at': ds.created_at,
    }


def abandon_reserved_dataset(
    actor: ActorContext,
    *,
    project_id: str,
    dataset_id: str,
) -> dict:
    """放弃零版本预留数据集——上传失败/取消后的即时回收通道。

    reserve 是两阶段设计的占名容器：只有 commit-upload 才写版本。上传
    失败或用户取消后，零版本空壳会挡住同名重试（availability 冲突），
    而列表只展示有版本的数据集，用户看不到也删不掉；后台 reclaim 有
    6 小时窗口兜底，但窗口内名称仍被锁。本接口给前端失败/取消路径
    提供即时回收。

    与 reclaim_reserved_datasets 同口径：只删零版本行（S3 staging 对象
    交由保留期清理任务统一回收，与后台 reclaim 行为一致）；产生过版本
    的数据集一律走审批删除（delete_dataset），这里显式拒绝。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    _require_project(actor, project_id)
    with _data().transaction() as transaction_data:
        repository = _repository(transaction_data)
        ds = repository.get('Dataset', dataset_id)
        if ds is None or _C.to_uuid_str(ds.project_id) != _C.to_uuid_str(project_id):
            # 归属不一致与不存在同响应，避免泄露其他项目数据集的存在性。
            raise NotFound('Dataset 不存在')
        if bool(ds.archived):
            raise Conflict('已归档数据集不能通过放弃通道删除')
        has_version = repository.first(
            'DatasetVersion',
            (DataFilter('dataset_id', 'eq', str(ds.id)),),
        ) is not None
        if has_version:
            raise Conflict('Dataset 已产生版本，请走审批删除通道')
        repository.delete(ds)
    return {'abandoned': True, 'dataset_id': str(dataset_id)}


# 浏览器上传先 reserve Dataset 再上传字节，只有 commit-upload 才写版本。若上传
# 中途失败或浏览器关闭，Dataset 会永久停在“零版本”状态，并且唯一约束
# (project_id, name) 会让用户无法用同名重新上传，删除又要走审批门控，形成死角。
# 因此需要按保留时长回收这类空壳数据集；失败/取消路径由 abandon_reserved_dataset
# 即时回收，本任务仅兜底浏览器直接关闭等未走放弃通道的场景。
_RESERVED_DATASET_GC_SECONDS = 6 * 3600
_RESERVED_DATASET_GC_LIMIT = 200


def collect_reserved_dataset_candidates(*, now=None, older_than_seconds: int = _RESERVED_DATASET_GC_SECONDS,
    limit: int = _RESERVED_DATASET_GC_LIMIT) -> list[dict]:
    """列出超过保留时长且从未产生版本的数据集保留记录。

    只返回元数据（id/项目/名称/创建时间），不做任何写入，供回收任务与
    运维排查复用。

    Args:
        now: 当前时间，默认取 UTC 当前时刻；测试可注入固定值。
        older_than_seconds: 保留时长阈值，必须为正整数。
        limit: 单次返回上限，避免一次扫描过大结果集。

    Returns:
        按创建时间升序排列的候选列表，每项包含 ``id``、``project_id``、
        ``name`` 与 ``created_at``。

    Raises:
        ValidationError: 阈值或上限非法。
    """
    if isinstance(older_than_seconds, bool) or not isinstance(older_than_seconds, int) or older_than_seconds <= 0:
        raise ValidationError('保留时长阈值必须是正整数')
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise ValidationError('回收上限必须在 1 到 1000 之间')

    from datetime import datetime, timedelta, timezone as dt_timezone

    current = now or datetime.now(dt_timezone.utc)
    repository = _repository()
    candidates = repository.all(
        'Dataset',
        (DataFilter('created_at', 'lte', current - timedelta(seconds=older_than_seconds)),),
        ordering=(DataSort('created_at'), DataSort('id')),
        maximum=limit * 5,
    )
    with_version = {
        str(version.dataset_id)
        for version in repository.all('DatasetVersion', (), maximum=limit * 50)
    }
    reserved = [
        {
            'id': _C.to_uuid_str(dataset.id),
            'project_id': _C.to_uuid_str(dataset.project_id),
            'name': dataset.name,
            'created_at': dataset.created_at,
        }
        for dataset in candidates
        if str(dataset.id) not in with_version
    ]
    return reserved[:limit]


def reclaim_reserved_datasets(*, now=None, older_than_seconds: int = _RESERVED_DATASET_GC_SECONDS,
    limit: int = _RESERVED_DATASET_GC_LIMIT) -> dict:
    """回收超时且无任何版本的数据集保留记录。

    回收只针对“零版本空壳”：一旦数据集产生过版本（含已删除版本留下的审批
    事件），说明它承载过真实数据，必须走审批删除而不是被后台静默清理。

    Args:
        now: 当前时间，默认取 UTC 当前时刻。
        older_than_seconds: 保留时长阈值，必须为正整数。
        limit: 单次回收上限。

    Returns:
        统计结果，包含 ``scanned``、``reclaimed``、``skipped`` 与 ``failed``。

    Raises:
        ValidationError: 阈值或上限非法。
    """
    candidates = collect_reserved_dataset_candidates(
        now=now, older_than_seconds=older_than_seconds, limit=limit,
    )
    result = {'scanned': len(candidates), 'reclaimed': 0, 'skipped': 0, 'failed': 0}
    for candidate in candidates:
        try:
            with _data().transaction() as transaction_data:
                repository = _repository(transaction_data)
                current = repository.get('Dataset', candidate['id'])
                if current is None:
                    result['skipped'] += 1
                    continue
                has_version = repository.first(
                    'DatasetVersion',
                    (DataFilter('dataset_id', 'eq', str(current.id)),),
                ) is not None
                if has_version:
                    # 并发上传已写入版本，回收必须让位。
                    result['skipped'] += 1
                    continue
                repository.delete(current)
            result['reclaimed'] += 1
        except Exception as exc:
            result['failed'] += 1
            Log.warning(
                f'[training-core/dataset] 预留数据集回收失败 id={candidate["id"]} '
                f'error={type(exc).__name__}'
            )
    return result


def create_dataset_version(
    actor: ActorContext,
    *,
    dataset_id: str,
    version: str,
    content_hash: str,
    manifest_object_key: str = '',
    total_size_bytes: int = 0,
    source_uri: Optional[str] = None,
    branch_id: Optional[str] = None,
    before_write: Callable[[DataTransaction], None] | None = None,
    after_write: Callable[[DataTransaction, object], None] | None = None,
    expected_parent_version_id: Optional[str] = None,
    index_already_committed: bool = False,
) -> DatasetVersionDTO:
    """在既有数据集上创建新版本，支持分支头推进与前后置钩子。

    Args:
        actor: 调用身份。
        dataset_id: 目标数据集。
        version: 版本号。
        content_hash: 64 字符小写 hex 内容摘要。
        manifest_object_key: 上传清单对象 key，可选。
        total_size_bytes: 版本总字节数。
        source_uri: 数据来源 URI，可选。
        branch_id: 目标分支 ID，可选；提供时校验分支头并推进。
        before_write: 事务内写版本前的钩子。
        after_write: 事务内写版本后的钩子。
        expected_parent_version_id: 期望的分支头版本，用于乐观并发校验。
        index_already_committed: 索引是否已提交，为真时跳过索引任务入队。

    Returns:
        新建版本的 DTO。

    Raises:
        IDORError: 匿名身份。
        ValidationError: 参数校验失败。
        NotFound: 数据集或分支不存在。
        Conflict: 版本冲突、内容重复或分支已锁定。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    if not version or not str(version).strip():
        raise ValidationError('version 不能为空')
    content_hash = _normalize_content_hash(content_hash)
    if total_size_bytes < 0:
        raise ValidationError('total_size_bytes 不能为负')

    ds = _repository().get('Dataset', dataset_id)
    if ds is None:
        raise NotFound('Dataset 不存在')
    _require_project(actor, ds.project_id)
    manifest_object_key = _validate_manifest_reference(ds.project_id, manifest_object_key)
    try:
        with _data().transaction() as transaction_data:
            if before_write is not None:
                before_write(transaction_data)
            repository = _repository(transaction_data)
            ds = repository.get('Dataset', dataset_id)
            if ds is None:
                raise NotFound('Dataset 不存在')
            branch_obj = None
            parent_version_id = ''
            if branch_id:
                branch_obj = repository.get('DatasetBranch', branch_id)
                if branch_obj is None or branch_obj.dataset_id != dataset_id:
                    raise NotFound('指定的分支不存在')
                if branch_obj.is_locked:
                    raise Conflict('分支已锁定')
                parent_version_id = branch_obj.head_version_id or ''
                if expected_parent_version_id is not None and parent_version_id != expected_parent_version_id:
                    raise Conflict('目标分支已有更新，请刷新后选择最新版本')
            dsv = repository.create('DatasetVersion', {
                'dataset_id': dataset_id, 'project_id': ds.project_id,
                'version': str(version), 'content_hash': content_hash,
                'manifest_object_key': manifest_object_key,
                'total_size_bytes': int(total_size_bytes), 'source_uri': source_uri or None,
                'branch_id': branch_id or '', 'parent_version_id': parent_version_id,
                'created_by_id': actor.user_id,
            }, write_key=stable_key('dataset-version', dataset_id, version))
            if not dsv.created:
                raise Conflict(
                    f'上传内容与版本「{dsv.version}」完全相同，未创建新版本',
                    code='training.dataset_content_exists',
                )
            if branch_obj is not None:
                repository.update(branch_obj, {'head_version_id': dsv.id})
            if after_write is not None:
                after_write(transaction_data, dsv)
            repository.emit_event(
                event_type='training.dataset.version.created', aggregate_id=dsv.id,
                project_id=ds.project_id, generation=dsv.id, payload={
                    'dataset_id': dataset_id, 'version_id': dsv.id, 'version': str(version),
                    'content_hash': content_hash, 'project_id': ds.project_id,
                    'created_by_id': actor.user_id,
                },
            )
    except PluginConflictError as exc:
        duplicate = _repository().first('DatasetVersion', (
            DataFilter('dataset_id', 'eq', dataset_id),
            DataFilter('content_hash', 'eq', content_hash),
        ))
        if duplicate is not None:
            raise Conflict(
                f'上传内容与版本「{duplicate.version}」完全相同，未创建新版本',
                code='training.dataset_content_exists',
            ) from exc
        raise Conflict(f'版本号「{version}」已存在，请使用其他版本号', code='training.dataset_version_exists') from exc
    if manifest_object_key and not index_already_committed:
        _enqueue_dataset_index(dsv.id, manifest_object_key)

    return _C.dataset_version_to_dto(dsv)


def list_datasets(actor: ActorContext, project_id: str) -> Iterable:
    """列出项目内的全部数据集，按名称排序。"""
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    _require_project(actor, project_id)
    return _repository().all(
        'Dataset', (DataFilter('project_id', 'eq', project_id),),
        ordering=(DataSort('name'), DataSort('id')),
    )


def _all_selected_rows(
    model: str,
    filters,
    select: tuple[str, ...],
    *,
    ordering: tuple[DataSort, ...] = (),
    maximum: int = 10_000,
) -> list[dict]:
    """读取插件模型的显式字段，供列表聚合使用。"""
    rows: list[dict] = []
    selected_fields = tuple(field for field in select if field != 'id')
    page_number = 1
    while True:
        remaining = maximum - len(rows)
        if remaining <= 0:
            raise ValidationError(f'{model} 列表超过安全上限')
        page = _data().repository(model).list(DataQuery(
            filters=tuple(filters),
            ordering=ordering,
            page=page_number,
            page_size=min(500, remaining),
            select=selected_fields,
        ))
        for value in page.records:
            fields = value.fields
            if set(fields) != set(selected_fields):
                raise ValidationError(f'{model} 列表字段无效')
            projected = dict(fields)
            if 'id' in select:
                projected['id'] = str(value.key.id)
            rows.append(projected)
        if len(rows) >= int(page.total or 0):
            return rows
        page_number += 1


def _summary_status(value: object, *, default: str) -> str:
    """规范化状态字符串；为空时返回给定默认值。"""
    normalized = str(value or '').strip().lower()
    return normalized or default


def _dataset_file_counts(
    version_ids: tuple[str, ...], *, images_only: bool = False, non_symlinks: bool = False,
) -> dict[str, int]:
    """只聚合已授权版本的文件数量；每批最多 200 组，不读取文件明细。"""
    ids = tuple(dict.fromkeys(str(value) for value in version_ids if value))
    result: dict[str, int] = {}
    for offset in range(0, len(ids), 200):
        batch = ids[offset:offset + 200]
        filters = [DataFilter('version_id', 'in', batch)]
        if non_symlinks or images_only:
            filters.append(DataFilter('is_symlink', 'eq', False))
        if images_only:
            filters.append(DataFilter('mime_type', 'startswith', 'image/'))
        grouped = _data().repository('DatasetFile').query_named(NamedQueryRequest(
            'version_file_counts', filters=DataPredicate.all_of(*filters),
        ))
        for row in grouped.records:
            version_id = str(row.fields.get('version_id', ''))
            count = row.fields.get('value')
            if version_id not in batch or version_id in result or type(count) is not int or count < 0:
                raise ValidationError('数据集文件聚合结果无效')
            result[version_id] = count
    return result


def list_dataset_summaries(actor: ActorContext, project_id: str) -> tuple[DatasetListSummaryDTO, ...]:
    """返回 P08 列表所需的项目内真实数据摘要。

    版本、文件、分支、治理和任务引用均来自已持久化记录，所有聚合先绑定
    到 project_id，不创建或猜测视觉稿中的字段。
    """
    return _summarize_datasets(tuple(list_datasets(actor, project_id)), project_id)


def list_dataset_summary_page(actor: ActorContext, project_id: str, *, page: int, page_size: int):
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    _require_project(actor, project_id)
    result = _repository().dataset_page(project_id, page=page, page_size=page_size)
    return _summarize_datasets(result.records, project_id), result.total


def _summarize_datasets(datasets, project_id: str) -> tuple[DatasetListSummaryDTO, ...]:
    if not datasets:
        return ()

    repository = _repository()
    dataset_ids = tuple(str(row.id) for row in datasets)
    versions = tuple(
        version
        for offset in range(0, len(dataset_ids), 200)
        for version in repository.all(
            'DatasetVersion',
            (DataFilter('project_id', 'eq', project_id), DataFilter('dataset_id', 'in', dataset_ids[offset:offset + 200])),
            ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
        )
    )
    branches = tuple(
        branch
        for offset in range(0, len(dataset_ids), 200)
        for branch in repository.all(
            'DatasetBranch', (DataFilter('dataset_id', 'in', dataset_ids[offset:offset + 200]), DataFilter('name', 'eq', 'main')),
            ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
        )
    )
    jobs = repository.jobs_for_project(project_id)

    versions_by_dataset: dict[str, list] = {dataset_id: [] for dataset_id in dataset_ids}
    version_to_dataset: dict[str, str] = {}
    for version in versions:
        dataset_id = str(version.dataset_id)
        versions_by_dataset.setdefault(dataset_id, []).append(version)
        version_to_dataset[str(version.id)] = dataset_id
    branches_by_dataset: dict[str, list] = {dataset_id: [] for dataset_id in dataset_ids}
    for branch in branches:
        branches_by_dataset.setdefault(str(branch.dataset_id), []).append(branch)
    # Only the selected main head (or newest fallback) is rendered in the list.
    # Counting all historical file indexes is expensive, particularly for large
    # datasets with many versions, and contributes no field to the response.
    latest_by_dataset = {}
    main_by_dataset = {}
    for dataset_id in dataset_ids:
        dataset_versions = versions_by_dataset.get(dataset_id, [])
        main_branch = next(
            (branch for branch in branches_by_dataset.get(dataset_id, []) if branch.name == 'main'),
            None,
        )
        main_by_dataset[dataset_id] = main_branch
        latest = None
        if main_branch is not None and main_branch.head_version_id:
            latest = next(
                (version for version in dataset_versions if _same_uuid_text(version.id, main_branch.head_version_id)),
                None,
            )
        if latest is None and dataset_versions:
            latest = dataset_versions[0]
        if latest is not None:
            latest_by_dataset[dataset_id] = latest
    heads = tuple(str(version.id) for version in latest_by_dataset.values())
    files_by_version = _dataset_file_counts(heads)

    def selected(model, field, ids, *fields):
        return [
            row
            for offset in range(0, len(ids), 200)
            for row in _all_selected_rows(
                model,
                (DataFilter('project_id', 'eq', project_id), DataFilter(field, 'in', ids[offset:offset + 200])),
                (field, *fields),
            )
        ]

    profiles = selected('DatasetProfile', 'dataset_version_id', heads, 'status', 'created_at')
    schemas = selected('DatasetSchema', 'dataset_version_id', heads, 'created_at')
    rules = selected('DatasetQualityRule', 'dataset_id', dataset_ids, 'enabled')
    quality_results = selected('DatasetQualityResult', 'dataset_version_id', heads, 'passed', 'checked_at')

    job_ids_by_dataset: dict[str, set[str]] = {dataset_id: set() for dataset_id in dataset_ids}
    for job in jobs:
        for version_id in job.dataset_version_ids:
            dataset_id = version_to_dataset.get(str(version_id))
            if dataset_id:
                job_ids_by_dataset.setdefault(dataset_id, set()).add(str(job.id))

    profile_by_version = {str(row['dataset_version_id']): row for row in profiles}
    schema_versions = {str(row['dataset_version_id']) for row in schemas}
    enabled_rule_datasets = {
        str(row['dataset_id']) for row in rules if bool(row['enabled'])
    }
    results_by_version: dict[str, list[bool]] = {}
    for row in quality_results:
        results_by_version.setdefault(str(row['dataset_version_id']), []).append(bool(row['passed']))

    summaries: list[DatasetListSummaryDTO] = []
    for dataset in datasets:
        dataset_id = str(dataset.id)
        dataset_versions = versions_by_dataset.get(dataset_id, [])
        main_branch = main_by_dataset.get(dataset_id)
        latest = latest_by_dataset.get(dataset_id)
        latest_id = str(latest.id) if latest is not None else ''
        latest_profile = profile_by_version.get(latest_id)
        result_values = results_by_version.get(latest_id, [])
        if dataset_id not in enabled_rule_datasets:
            quality_status = 'unconfigured'
        elif not result_values:
            quality_status = 'pending'
        else:
            quality_status = 'passed' if all(result_values) else 'attention'
        latest_file_count = files_by_version.get(latest_id, 0)
        summaries.append(DatasetListSummaryDTO(
            id=dataset_id,
            project_id=str(dataset.project_id),
            name=dataset.name,
            archived=bool(dataset.archived),
            created_at=dataset.created_at,
            updated_at=latest.created_at if latest is not None else dataset.created_at,
            default_branch_name=main_branch.name if main_branch is not None else '',
            latest_version_id=latest_id,
            latest_version=str(latest.version) if latest is not None else '',
            version_count=len(dataset_versions),
            # 文件数按实际索引行统计，大小取版本行声明值。两者口径不同：索引
            # 未完成或版本由外部写入时会出现「0 个文件但 N MB」，展示上以
            # 文件数为准——没有任何已索引文件时大小也按 0 呈现，避免自相矛盾。
            latest_file_count=latest_file_count,
            latest_size_bytes=(
                int(latest.total_size_bytes)
                if latest is not None and latest_file_count > 0 else 0
            ),
            latest_source_uri=str(read_optional_member(latest, lambda member: member.source_uri, '') or '') if latest is not None else '',
            referenced_job_count=len(job_ids_by_dataset.get(dataset_id, set())),
            schema_status='available' if latest_id in schema_versions else 'unavailable',
            profile_status=_summary_status(
                latest_profile.get('status') if latest_profile is not None else None,
                default='unavailable',
            ),
            quality_status=quality_status,
        ))
    return tuple(summaries)


def list_dataset_versions(
    actor: ActorContext,
    dataset_id: str,
    *,
    expected_project_id: Optional[str] = None,
) -> Iterable[DatasetVersionDTO]:
    """列出数据集的全部版本（按创建时间倒序），附文件数与样本数。"""
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    ds = _repository().get('Dataset', dataset_id)
    if ds is None:
        raise NotFound('Dataset 不存在')
    if expected_project_id is not None and ds.project_id != str(expected_project_id):
        raise ValidationError('dataset_id 不属于指定项目')
    _require_project(actor, ds.project_id)
    repository = _repository()
    rows = repository.all(
        'DatasetVersion', (DataFilter('dataset_id', 'eq', dataset_id),),
        ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
    )
    return _summarize_dataset_versions(repository, rows)


def list_dataset_version_page(actor: ActorContext, dataset_id: str, *, expected_project_id: str, page: int, page_size: int) -> DatasetVersionPageDTO:
    """分页列出版本，校验数据集归属项目并返回分页 DTO。"""
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    if page < 1 or page_size < 1 or page_size > 200:
        raise ValidationError('版本分页参数无效')
    repository = _repository()
    dataset = repository.get('Dataset', dataset_id)
    if dataset is None:
        raise NotFound('Dataset 不存在')
    if not _same_uuid_text(dataset.project_id, expected_project_id):
        raise ValidationError('dataset_id 不属于指定项目')
    _require_project(actor, dataset.project_id)
    result = repository.version_page(dataset_id, page=page, page_size=page_size)
    return DatasetVersionPageDTO(_summarize_dataset_versions(repository, result.records), result.total)


def _summarize_dataset_versions(repository: DatasetRepository, rows: Iterable[DatasetRecord]) -> tuple[DatasetVersionDTO, ...]:
    """为版本记录批量补充文件数与样本数后转换为 DTO。"""
    rows = tuple(rows)
    file_counts: dict[str, int] = {}
    sample_counts: dict[str, int] = {}
    for offset in range(0, len(rows), 200):
        sample_counts.update(_sample_counts_for_versions(
            repository, tuple(str(row.id) for row in rows[offset:offset + 200]), file_counts=file_counts,
        ))
    return tuple(
        replace(
            _C.dataset_version_to_dto(row),
            file_count=file_counts.get(str(row.id), 0),
            sample_count=sample_counts.get(str(row.id)),
        )
        for row in rows
    )


def user_display_name(user_id: object) -> str:
    """用户显示名解析（复用 _common.user_display_name），供 API 层序列化版本创建者。"""
    return _C.user_display_name(user_id)


def user_display_names(user_ids: Iterable[object]) -> dict[int, str]:
    """版本列表序列化使用的批量创建者显示名解析。"""
    return _C.user_display_names(user_ids)


def _sftp_staging_prefix(project_id: str, dataset_id: str, version: str) -> str:
    """返回数据集版本的插件相对 S3 前缀（SFTPGo 的 key_prefix 去掉命名空间）。"""
    return f'datasets/{project_id}/{dataset_id}/{version}/'


def _logical_quota_remaining(actor: ActorContext, project_id: str) -> tuple[bool, int]:
    """读取项目/用户逻辑配额剩余量。

    Returns:
        ``(是否配置了上限, 剩余字节)``；未配置上限时剩余量无业务含义。
    """
    limits: list[int] = []
    for _kind, scope in _read_quota_scopes(str(project_id), int(actor.user_id)):
        limit = scope.get('logical_bytes_limit')
        if isinstance(limit, int) and limit > 0:
            used = int(scope.get('used_logical_bytes') or 0)
            limits.append(max(0, limit - used))
    return bool(limits), (min(limits) if limits else 0)


def sftp_status(
    actor: ActorContext,
    *,
    project_id: str,
    public_host: str = '',
) -> dict:
    """返回当前项目可用的数据集 SFTP 上传能力状态。

    Args:
        actor: 调用身份。
        project_id: 项目 ID。
        public_host: 当前请求 Host，用于推导展示给用户的 SFTP 主机名。

    Returns:
        含 ``available``/``host``/``port``/``mode``/``reason`` 的字典。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    _require_project(actor, str(project_id))
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        raise UpstreamUnavailable('SFTP 上传暂不可用', code='training.sftp_unavailable')
    try:
        result = plugin.host_sftp_status(public_host=str(public_host or ''))
    except PluginPermissionError as exc:
        raise Forbidden('SFTP 上传能力未授权，请联系管理员审批 host.sftp.upload') from exc
    except Exception as exc:
        Log.warning(f'[training-core/dataset] 查询 SFTP 状态失败: {type(exc).__name__}')
        raise UpstreamUnavailable('SFTP 上传暂不可用', code='training.sftp_unavailable') from exc
    if not isinstance(result, dict):
        raise UpstreamUnavailable('SFTP 上传暂不可用', code='training.sftp_unavailable')
    return {
        'available': bool(result.get('available')),
        'host': str(result.get('host') or ''),
        'port': int(result.get('port') or 0),
        'mode': str(result.get('mode') or ''),
        'reason': str(result.get('reason') or ''),
    }


def _prepare_sftp_upload(
    actor: ActorContext,
    *,
    project_id: str,
    dataset_id: str,
    version: str,
    public_host: str,
) -> dict:
    """通过宿主能力签发数据集版本的临时 SFTP 凭据。"""
    if not _SFTP_VERSION_SEGMENT_RE.fullmatch(str(version or '')):
        raise ValidationError('版本号只能包含字母、数字、点、下划线和短横线')
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        raise UpstreamUnavailable('SFTP 上传暂不可用', code='training.sftp_unavailable')
    has_limit, remaining = _logical_quota_remaining(actor, project_id)
    if has_limit and remaining <= 0:
        raise ValidationError('项目或用户存储空间不足，无法签发 SFTP 上传凭据')
    prefix = _sftp_staging_prefix(project_id, dataset_id, version)
    try:
        issued = plugin.host_sftp_issue_upload(
            prefix,
            scope={
                'project_id': str(project_id),
                'dataset_id': str(dataset_id),
                'version': str(version),
            },
            max_total_bytes=remaining if has_limit else 0,
            public_host=str(public_host or ''),
        )
    except PluginPermissionError as exc:
        raise Forbidden('SFTP 上传能力未授权，请联系管理员审批 host.sftp.upload') from exc
    except PluginQuotaError as exc:
        raise ValidationError('存储空间不足，无法签发 SFTP 上传凭据') from exc
    except PluginUnavailableError as exc:
        raise UpstreamUnavailable(str(exc) or 'SFTP 上传暂不可用', code='training.sftp_unavailable') from exc
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    except Exception as exc:
        Log.warning(f'[training-core/dataset] 签发 SFTP 凭据失败: {type(exc).__name__}')
        raise UpstreamUnavailable('SFTP 上传暂不可用', code='training.sftp_unavailable') from exc
    if not isinstance(issued, dict):
        raise UpstreamUnavailable('SFTP 上传暂不可用', code='training.sftp_unavailable')
    required_text = ('host', 'username', 'password')
    if any(not str(issued.get(key) or '').strip() for key in required_text):
        raise UpstreamUnavailable('SFTP 上传暂不可用', code='training.sftp_unavailable')
    try:
        port = int(issued.get('port') or 0)
        expires_at = int(issued.get('expires_at') or 0)
        expires_in_seconds = int(issued.get('expires_in_seconds') or 0)
    except (TypeError, ValueError) as exc:
        raise UpstreamUnavailable('SFTP 上传暂不可用', code='training.sftp_unavailable') from exc
    return {
        'upload_type': 'sftp',
        'host': str(issued.get('host')),
        'port': port,
        'username': str(issued.get('username')),
        'password': str(issued.get('password')),
        'expires_at': expires_at,
        'expires_in_seconds': expires_in_seconds,
        's3_key_prefix': str(issued.get('storage_prefix') or ''),
        'staging_prefix': prefix,
    }


def _prepare_git_upload(
    actor: ActorContext,
    *,
    project_id: str,
    dataset_id: str,
    version: str,
    public_origin: str,
) -> dict:
    """通过宿主 Git 数据面签发短期推送 Token。"""
    if not _SFTP_VERSION_SEGMENT_RE.fullmatch(str(version or '')):
        raise ValidationError('版本号只能包含字母、数字、点、下划线和短横线')
    existing = _repository().first('DatasetVersion', (
        DataFilter('dataset_id', 'eq', str(dataset_id)),
        DataFilter('version', 'eq', str(version)),
    ))
    if existing is not None:
        raise Conflict('版本号已存在')
    object_key = f'{_sftp_staging_prefix(project_id, dataset_id, version)}{version}.bundle'
    has_limit, remaining = _logical_quota_remaining(actor, project_id)
    if has_limit and remaining <= 0:
        raise ValidationError('项目或用户存储空间不足，无法签发 Git 推送凭证')
    max_bytes = min(1024 * 1024 * 1024, remaining) if has_limit else 1024 * 1024 * 1024
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        raise UpstreamUnavailable('Git 推送暂不可用', code='training.git_push_unavailable')
    try:
        issued = plugin.host_git_push_issue(
            namespace='datasets',
            resource_id=str(dataset_id),
            repo=str(version),
            object_key=object_key,
            scope={
                'project_id': str(project_id),
                'dataset_id': str(dataset_id),
                'version': str(version),
            },
            max_bytes=max_bytes,
            ttl_seconds=900,
        )
    except PluginPermissionError as exc:
        raise Forbidden('Git 推送能力未授权，请联系管理员审批 host.git.push') from exc
    except PluginQuotaError as exc:
        raise ValidationError('存储空间不足，无法签发 Git 推送凭证') from exc
    except PluginUnavailableError as exc:
        raise UpstreamUnavailable(str(exc) or 'Git 推送暂不可用', code='training.git_push_unavailable') from exc
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    except Exception as exc:
        Log.warning(f'[training-core/dataset] 签发 Git 推送凭证失败: {type(exc).__name__}')
        raise UpstreamUnavailable('Git 推送暂不可用', code='training.git_push_unavailable') from exc
    if not isinstance(issued, dict):
        raise UpstreamUnavailable('Git 推送暂不可用', code='training.git_push_unavailable')
    token = str(issued.get('token') or '').strip()
    path = str(issued.get('path') or '').strip()
    try:
        expires_at = int(issued.get('expires_at') or 0)
        issued_max_bytes = int(issued.get('max_bytes') or max_bytes)
    except (TypeError, ValueError) as exc:
        raise UpstreamUnavailable('Git 推送暂不可用', code='training.git_push_unavailable') from exc
    if not token or not path.startswith('/git/') or expires_at <= 0:
        raise UpstreamUnavailable('Git 推送暂不可用', code='training.git_push_unavailable')
    origin = str(public_origin or '').rstrip('/')
    return {
        'upload_type': 'git',
        'upload_mode': 'git_push',
        'credential_type': 'git_push_token',
        'git_push_url': f'{origin}{path}' if origin else path,
        'token': token,
        'expires_at': expires_at,
        'branch': 'main',
        'max_bytes': issued_max_bytes,
    }


def prepare_upload(
    actor: ActorContext,
    *,
    project_id: str,
    dataset_id: str,
    version: str,
    upload_type: str,
    file_name: str = '',
    content_type: str = 'application/octet-stream',
    branch_id: Optional[str] = None,
    public_host: str = '',
    public_origin: str = '',
) -> dict:
    """生成上传凭证。流量不走后端。

    返回数据形态因 upload_type 而异：
    - web:  presigned PUT URL，前端直传 S3存储
    - sftp: 宿主 SFTPGo 临时账号（host/port/username/password），客户端直连上传
    - git:  宿主 Git 数据面的短期推送 Token 与推送 URL
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    upload_type = str(upload_type or '').strip().lower()
    if upload_type not in ('web', 'sftp', 'git'):
        raise ValidationError('upload_type 必须是 web / sftp / git')

    ds = _repository().get('Dataset', dataset_id)
    if ds is None or ds.project_id != str(project_id):
        raise NotFound('Dataset 不存在')
    _require_project(actor, ds.project_id)

    if upload_type == 'git':
        return _prepare_git_upload(
            actor,
            project_id=str(project_id),
            dataset_id=str(dataset_id),
            version=str(version),
            public_origin=str(public_origin or ''),
        )
    if upload_type == 'sftp':
        return _prepare_sftp_upload(
            actor,
            project_id=str(project_id),
            dataset_id=str(dataset_id),
            version=str(version),
            public_host=str(public_host or ''),
        )

    import time
    expires_at = int(time.time()) + 3600  # 1 小时有效期
    safe_file_name = str(file_name or '').strip().lstrip('/') or ('repository.bundle' if upload_type == 'git' else 'dataset.tar.gz')
    if '/' in safe_file_name or '\\' in safe_file_name or safe_file_name in ('.', '..'):
        raise ValidationError('file_name 只能是文件名，不能包含目录')
    object_prefix = f'datasets/{project_id}/{dataset_id}/{version}/'
    object_key = f'{object_prefix}{safe_file_name}'

    if upload_type == 'web':
        # 通过 SDK object_storage 生成 presigned PUT URL；前端直传 S3存储
        try:
            from .. import _get_plugin
            plugin = _get_plugin()
            if plugin is None:
                raise RuntimeError('training-core plugin instance not available')
            storage = _sdk_storage(plugin)
            presigned_result = storage.presigned_put(
                key=object_key,
                content_type=content_type,
                expires_seconds=3600,
                max_size_bytes=1024 * 1024 * 1024,  # 1 GiB（与 plugin.yaml storage.max_object_bytes 一致）
            )
            presigned_url = _presigned_put_url_value(presigned_result)
        except Exception as exc:
            raise ValidationError(f'生成上传 URL 失败: {exc}') from exc
        return {
            'upload_type': 'web',
            'presigned_put_url': presigned_url,
            'object_key': object_key,
            'expires_at': expires_at,
            'method': 'PUT',
            'headers': {'Content-Type': content_type},
        }

    try:
        from .. import _get_plugin
        plugin = _get_plugin()
        if plugin is None:
            raise RuntimeError('training-core plugin instance not available')
        storage = _sdk_storage(plugin)
        issue = storage.temporary_credentials
        if not callable(issue):
            raise RuntimeError('object_storage 未暴露 S3存储 临时凭据能力')
        credentials = _temporary_credentials_value(issue(
            object_prefix,
            expires_seconds=3600,
            content_type=content_type,
            max_size_bytes=1024 * 1024 * 1024,
            actions=(
                's3:PutObject',
                's3:GetObject',
                's3:AbortMultipartUpload',
                's3:ListMultipartUploadParts',
                's3:ListBucket',
                's3:GetBucketLocation',
            ),
        ))
    except Exception as exc:
        raise ValidationError(f'生成 S3存储 临时上传凭据失败: {exc}') from exc

    storage_object_key = f"plugin/training-core/{object_key}"
    return {
        'upload_type': upload_type,
        'upload_mode': 's3_sts',
        'credential_type': 's3_sts',
        'object_key': object_key,
        'manifest_object_key': object_key,
        'storage_object_key': storage_object_key,
        'prefix': object_prefix,
        'storage_prefix': credentials['prefix'],
        'bucket': credentials['bucket'],
        'endpoint': credentials['endpoint'],
        's3_uri': f"s3://{credentials['bucket']}/{storage_object_key}",
        'expires_at': credentials['expires_at'] or expires_at,
        'method': 'S3',
        's3': credentials,
        'headers': {'Content-Type': content_type},
    }


def _require_upload_dataset(actor: ActorContext, *, project_id: str, dataset_id: str):
    """加载上传目标数据集并校验项目归属与成员权限。

    Raises:
        IDORError: 匿名身份。
        NotFound: 数据集不存在或不属于指定项目。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    ds = _repository().get('Dataset', dataset_id)
    if ds is None or ds.project_id != str(project_id):
        raise NotFound('Dataset 不存在')
    _require_project(actor, ds.project_id)
    return ds


def _normalize_dataset_upload_path(path: str) -> str:
    """规范化目录上传相对路径：拒绝绝对路径、反斜杠、空段与穿越片段。

    Raises:
        ValidationError: 路径非法或超长。
    """
    if not isinstance(path, str):
        raise ValidationError('files[].path 必须是字符串')
    if '\x00' in path:
        raise ValidationError('files[].path 含非法字符')
    if '\\' in path:
        raise ValidationError('files[].path 不允许包含反斜杠')
    raw = path.strip()
    if raw.startswith('/'):
        raise ValidationError('files[].path 不允许使用绝对路径')
    while raw.startswith('./'):
        raw = raw[2:]
    if not raw:
        raise ValidationError('files[].path 不能为空')
    if len(raw) > _DIRECTORY_UPLOAD_MAX_PATH_LENGTH:
        raise ValidationError(f'files[].path 长度不能超过 {_DIRECTORY_UPLOAD_MAX_PATH_LENGTH}')
    if raw.startswith('plugin/'):
        raise ValidationError('files[].path 不能包含对象存储命名空间前缀')
    parts = raw.split('/')
    if any(part in ('', '.', '..') for part in parts):
        raise ValidationError(f'非法目录文件路径: {path}')
    return '/'.join(parts)


def _validate_directory_upload_files(files: Iterable[DatasetUploadFileSpec]) -> List[DatasetUploadFileSpec]:
    """校验目录上传文件清单：类型、路径、大小、MIME 与 sha256 合法性，并去重。

    Raises:
        ValidationError: 清单为空或任一条目非法。
    """
    normalized: List[DatasetUploadFileSpec] = []
    seen = set()
    total_chunks = 0
    for index, file_spec in enumerate(files):
        if not isinstance(file_spec, DatasetUploadFileSpec):
            raise ValidationError(f'files[{index}] 必须是 DatasetUploadFileSpec')
        path = _normalize_dataset_upload_path(file_spec.path)
        if path in seen:
            raise ValidationError(f'重复文件路径: {path}')
        seen.add(path)
        size = int(file_spec.size_bytes)
        if size < 0:
            raise ValidationError(f'files[{index}].size_bytes 不能为负')
        if size > _DIRECTORY_UPLOAD_MAX_FILE_SIZE:
            raise ValidationError(f'files[{index}].size_bytes 超过单文件上限 {_DIRECTORY_UPLOAD_MAX_FILE_SIZE}')
        content_type = str(file_spec.content_type or 'application/octet-stream').strip() or 'application/octet-stream'
        if len(content_type) > 200:
            raise ValidationError(f'files[{index}].content_type 长度不能超过 200')
        sha256 = str(file_spec.sha256 or '').strip().lower()
        if sha256 and (len(sha256) != 64 or not all(c in '0123456789abcdef' for c in sha256)):
            raise ValidationError(f'files[{index}].sha256 必须是 64 字符 lowercase hex')
        chunks = max(1, (size + _DIRECTORY_UPLOAD_CHUNK_SIZE - 1) // _DIRECTORY_UPLOAD_CHUNK_SIZE)
        total_chunks += chunks
        normalized.append(DatasetUploadFileSpec(
            path=path,
            size_bytes=size,
            content_type=content_type,
            sha256=sha256,
        ))
    if not normalized:
        raise ValidationError('files 不能为空')
    return normalized


def _directory_session_id(
    *,
    project_id: str,
    dataset_id: str,
    version: str,
    files: Iterable[DatasetUploadFileSpec],
) -> str:
    """按排序后的文件清单计算确定性上传会话 ID（与提交顺序无关）。"""
    payload = {
        'project_id': str(project_id),
        'dataset_id': str(dataset_id),
        'version': str(version),
        # 必须按 path 排序：session 决定上传前缀，若顺序参与哈希，前端分批/并发
        # 提交同一份清单时会算出不同 session，分块落到不同前缀下，complete 阶段
        # 就报「缺少上传分块」。顺序对幂等语义没有意义。
        'files': [
            {
                'path': item.path,
                'size_bytes': item.size_bytes,
                'content_type': item.content_type,
                'sha256': item.sha256,
            }
            for item in sorted(files, key=lambda entry: entry.path)
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()[:32]


def _directory_upload_prefix(project_id: str, dataset_id: str, version: str, session_id: str) -> str:
    """计算目录上传会话在对象存储中的分块前缀。"""
    return f'datasets/{project_id}/{dataset_id}/{version}/.uploads/{session_id}'


def _directory_file_id(path: str) -> str:
    """由文件路径推导稳定的文件 ID（sha256 前 24 位）。"""
    return hashlib.sha256(path.encode('utf-8')).hexdigest()[:24]


def _directory_final_object_key(project_id: str, dataset_id: str, version: str, path: str) -> str:
    """计算目录上传文件物化后的最终对象 key。"""
    return f'datasets/{project_id}/{dataset_id}/{version}/files/{path}'


def _directory_chunk_key(prefix: str, path: str, chunk_index: int) -> str:
    """计算目录上传分块的对象 key。"""
    return f'{prefix}/chunks/{_directory_file_id(path)}/{chunk_index:08d}.part'


def _directory_manifest_key(project_id: str, dataset_id: str, version: str) -> str:
    """计算目录上传版本清单的固定对象 key。"""
    return f'upload-manifests/{project_id}/{dataset_id}/{version}/dataset-manifest.json'


def _authorized_cas_hashes(project_id: str, files: Iterable[DatasetUploadFileSpec]) -> frozenset[str]:
    """筛选当前项目已授权（且大小一致）的 CAS blob 哈希集合。"""
    requested = {item.sha256: item.size_bytes for item in files if item.sha256}
    allowed = set()
    hashes = tuple(requested)
    for offset in range(0, len(hashes), 64):
        grants = _data().repository('DatasetBlobGrant').list(DataQuery(
            filters=(DataFilter('project_id', 'eq', project_id),
                DataFilter('blob_hash', 'in', hashes[offset:offset + 64])),
            page=1, page_size=500, select=('blob_hash', 'size_bytes'),
        ))
        allowed.update(row.fields['blob_hash'] for row in grants.records
            if row.fields['size_bytes'] == requested[row.fields['blob_hash']])
        page = _data().repository('DatasetFile').query_named(NamedQueryRequest('project_blob_sizes',
            filters=DataPredicate.all_of(DataFilter('blob_hash', 'in', hashes[offset:offset + 64]),
                DataFilter('is_symlink', 'eq', False)),
            related_filters=(RelationFilter('version', (DataFilter('project_id', 'eq', project_id),)),)))
        allowed.update(row.fields['blob_hash'] for row in page.records
            if requested[row.fields['blob_hash']] == row.fields['size_bytes'])
    return frozenset(allowed)


def _record_verified_blob(project_id: str, blob_hash: str, size_bytes: int) -> None:
    """幂等记录已校验 blob 的项目授权（DatasetBlobGrant）。"""
    from .job_deletion import touch_project_scope
    with _data().transaction() as transaction_data:
        touch_project_scope(transaction_data, project_id=str(project_id))
        transaction_data.repository('DatasetBlobGrant').create(CreateRecord({
            'project_id': project_id, 'blob_hash': blob_hash, 'size_bytes': size_bytes,
        }), idempotency_key=stable_key('dataset-blob-grant', project_id, blob_hash, size_bytes),
            select=('blob_hash', 'size_bytes'))


def _assert_storage_quota(
    actor: ActorContext,
    *,
    project_id: str,
    incoming_bytes: int,
    incoming_inodes: int,
) -> None:
    """校验上传是否会突破项目或用户的存储配额。

    数据集不再按文件数或总字节硬封顶——散图数据集动辄数万小文件、几十 GB，
    真正该管的是「这个项目/用户还能用多少空间」。未配置配额时视为不限，
    避免默认部署下把所有上传都拒掉。

    Args:
        actor: 调用身份。
        project_id: 项目 ID。
        incoming_bytes: 本次新增写入的逻辑字节数（已扣除 CAS 命中）。
        incoming_inodes: 本次新增的文件数。

    Raises:
        ValidationError: 超出配额，或配额记账不一致。
    """
    if incoming_bytes <= 0 and incoming_inodes <= 0:
        return
    scopes = _read_quota_scopes(str(project_id), int(actor.user_id))
    for kind, scope in scopes:
        label = '项目' if kind == 'project' else '用户'
        limit = scope.get('logical_bytes_limit')
        if isinstance(limit, int) and limit > 0:
            used = int(scope.get('used_logical_bytes') or 0)
            if used + incoming_bytes > limit:
                raise ValidationError(
                    f'{label}存储空间不足：本次需要 '
                    f'{_human_bytes(incoming_bytes)}，剩余 {_human_bytes(max(0, limit - used))}'
                )


def _read_quota_scopes(project_id: str, user_id: int) -> list[tuple[str, dict]]:
    """读取项目与用户两个维度的存储配额。

    只读 ``StorageQuotaScope`` 而不走 ``storage.summary``：后者要求
    ``resource_kind`` 属于受管资源类型（目前仅 workspace_volume），数据集
    上传不属于那个维度，但配额上限本身是按项目/用户记录的，可以直接读。

    Args:
        project_id: 项目 ID。
        user_id: 用户 ID。

    Returns:
        (维度, 配额字典) 列表；未配置的维度不出现。
    """
    result: list[tuple[str, dict]] = []
    try:
        repository = _data().repository('StorageQuotaScope')
    except Exception:
        return result
    for kind, value in (('project', project_id), ('user', str(user_id))):
        try:
            rows = repository.list(DataQuery(
                filters=(DataFilter('scope_key', 'eq', f'{kind}:{value}'),),
                page_size=1,
            )).records
        except Exception:
            continue
        if not rows:
            continue
        fields = read_optional_member(rows[0], lambda member: member.fields, {}) or {}
        used = (
            int(fields.get('allocated_logical_bytes') or 0)
            + int(fields.get('unallocated_logical_bytes') or 0)
        )
        result.append((kind, {
            'logical_bytes_limit': fields.get('logical_bytes_limit'),
            'used_logical_bytes': used,
        }))
    return result


def _human_bytes(value: int) -> str:
    """把字节数格式化为便于阅读的单位。

    Args:
        value: 字节数。

    Returns:
        带单位的字符串。
    """
    size = float(max(0, int(value)))
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if size < 1024 or unit == 'TiB':
            return f'{size:.0f} {unit}' if unit == 'B' else f'{size:.1f} {unit}'
        size /= 1024
    return f'{size:.1f} TiB'


def _cas_hit_for_file(plugin, file_spec: DatasetUploadFileSpec, *, authorized_hashes=frozenset()) -> bool:
    """判断文件是否命中已授权且大小一致的既有 CAS 对象（免上传）。"""
    if not file_spec.sha256 or file_spec.sha256 not in authorized_hashes:
        return False
    try:
        head = _sdk_storage(plugin).head(_cas_object_key(file_spec.sha256))
    except Exception:
        return False
    if head is None:
        return False
    return _metadata_size_value(head) == int(file_spec.size_bytes)


def _storage_plugin():
    """返回运行中的 training-core 插件实例，不可用时抛出 ValidationError。"""
    plugin = _resolve_storage_plugin()
    if plugin is None:
        raise ValidationError('training-core plugin instance not available')
    return plugin


def _resolve_storage_plugin():
    """解析本包所属的运行中 training-core 插件实例。"""
    from .. import _get_plugin
    return _get_plugin()


def _storage_relative_key(key: str) -> str:
    """去除对象 key 的插件命名空间前缀，返回插件相对 key。"""
    prefix = 'plugin/training-core/'
    if isinstance(key, str) and key.startswith(prefix):
        return key[len(prefix):]
    return key


def _prune_pending_directory_indexes(now: float) -> None:
    """清理过期的目录上传轻量索引缓存，避免 worker 进程长期运行时无限增长。"""
    expired_keys = [
        key for key, (created_at, _) in _pending_directory_indexes.items()
        if now - created_at > _PENDING_DIRECTORY_INDEX_TTL_SECONDS
    ]
    for key in expired_keys:
        _pending_directory_indexes.pop(key, None)
    while len(_pending_directory_indexes) > _PENDING_DIRECTORY_INDEX_MAX_ENTRIES:
        oldest_key = min(
            _pending_directory_indexes,
            key=lambda item: _pending_directory_indexes[item][0],
        )
        _pending_directory_indexes.pop(oldest_key, None)


def _remember_pending_directory_index(manifest_object_key: str, files: list[dict]) -> None:
    """记录目录上传过程中已得到的文件索引，等待 commit 后绑定到 DatasetVersion。

    这里不读 S3存储、不解包、不重新 hash，只保存 complete_directory_upload 已经拿到
    的 path/size/blob_hash/mime 元数据，因此不会明显拖慢上传完成路径。
    """
    if not manifest_object_key or not files:
        return
    now = time.time()
    _prune_pending_directory_indexes(now)
    entries = []
    for item in files:
        entries.append({
            'path': item.get('path', ''),
            'blob_hash': item.get('blob_hash', ''),
            'size_bytes': int(item.get('size_bytes', 0) or 0),
            'mime_type': item.get('mime_type') or item.get('content_type') or '',
            'is_symlink': False,
            'link_target': '',
        })
    _pending_directory_indexes[str(manifest_object_key)] = (now, entries)


def _consume_pending_directory_index(version_id, manifest_object_key: str) -> int:
    """将目录上传阶段缓存的轻量索引批量写入 DatasetFile。"""
    if not manifest_object_key:
        return 0
    _prune_pending_directory_indexes(time.time())
    cached = _pending_directory_indexes.pop(str(manifest_object_key), None)
    if not cached:
        return 0
    _, entries = cached
    return _batch_upsert_files(version_id, entries)


def _sdk_storage(plugin):
    """获取插件上下文暴露的对象存储句柄（CAS 对象读写）。"""
    ctx = plugin.ctx or plugin.context
    storage = ctx.object_storage if ctx is not None else None
    if storage is None:
        raise RuntimeError('training-core plugin context does not expose object_storage')
    return storage


def _sdk_file_storage(plugin):
    """获取插件上下文暴露的本地文件存储句柄（数据目录子区操作）。"""
    ctx = plugin.ctx or plugin.context
    storage = ctx.storage if ctx is not None else None
    if storage is None:
        raise RuntimeError('training-core plugin context does not expose storage')
    return storage


def _prepare_entries(plugin, *, project_id, dataset_id, version, files):
    """为目录上传文件清单计算上传条目：分块数、最终 key、CAS 命中与去重 key。"""
    authorized_hashes = _authorized_cas_hashes(project_id, files)
    file_entries = []
    for item in files:
        skip_upload = _cas_hit_for_file(plugin, item, authorized_hashes=authorized_hashes)
        file_entries.append({
            'path': item.path,
            'size_bytes': item.size_bytes,
            'content_type': item.content_type,
            'sha256': item.sha256,
            'chunk_count': max(1, (item.size_bytes + _DIRECTORY_UPLOAD_CHUNK_SIZE - 1) // _DIRECTORY_UPLOAD_CHUNK_SIZE),
            'object_key': _directory_final_object_key(project_id, dataset_id, version, item.path),
            'file_id': _directory_file_id(item.path),
            'skip_upload': skip_upload,
            'upload_required': not skip_upload,
            'dedupe_object_key': _cas_object_key(item.sha256) if skip_upload else '',
        })
    return {'files': file_entries}


def prepare_directory_upload(
    actor: ActorContext,
    *,
    project_id: str,
    dataset_id: str,
    version: str,
    files: Iterable[DatasetUploadFileSpec],
    branch_id: Optional[str] = None,
) -> dict:
    """准备浏览器目录上传会话。

    返回 deterministic session_id；客户端可中断后用相同文件清单重新获取凭证。
    """
    _require_upload_dataset(actor, project_id=project_id, dataset_id=dataset_id)
    normalized = _validate_directory_upload_files(files)
    session_id = _directory_session_id(
        project_id=project_id,
        dataset_id=dataset_id,
        version=version,
        files=normalized,
    )
    prefix = _directory_upload_prefix(project_id, dataset_id, version, session_id)
    expires_at = int(time.time()) + 3600
    total_size = sum(item.size_bytes for item in normalized)
    plugin = _storage_plugin()
    file_entries = _prepare_entries(plugin, project_id=project_id, dataset_id=dataset_id, version=version, files=normalized)['files']
    upload_required_bytes = sum(item['size_bytes'] for item in file_entries if item['upload_required'])
    # 配额按「本次实际新写入字节」校验：CAS 命中的文件在新版本里只增加索引行，
    # 不占额外对象存储，因此不能计入配额，否则增量上传 50G 数据集的第 2 版
    # 会被误判为超出限额。
    _assert_storage_quota(
        actor,
        project_id=str(project_id),
        incoming_bytes=upload_required_bytes,
        incoming_inodes=sum(1 for item in file_entries if item['upload_required']),
    )
    return {
        'upload_type': 'web',
        'upload_mode': 'directory',
        'session_id': session_id,
        'chunk_size_bytes': _DIRECTORY_UPLOAD_CHUNK_SIZE,
        'prepare_files_limit': _DIRECTORY_PREPARE_MAX_FILES,
        'expires_at': expires_at,
        'total_size_bytes': total_size,
        'upload_required_bytes': upload_required_bytes,
        'files': file_entries,
        'upload_prefix': prefix,
        'manifest_object_key': _directory_manifest_key(project_id, dataset_id, version),
    }


# Raw, bounded concatenation; the canonical manifest supplies all offsets and hashes.
_PACK_TRANSPORT = 'packed-v1'
_PACK_MAX_FILES = 512
_PACK_MAX_BYTES = 4 * 1024 * 1024
_PACK_FILE_MAX_BYTES = 64 * 1024


def _directory_pack_plan(files):
    """按路径排序生成稳定的上传文件包分组，与 CAS 命中和提交顺序无关。"""
    groups = []
    group, size = [], 0
    def flush():
        """将当前分组结算为一个稳定标识的包并重置分组状态。"""
        nonlocal group, size
        if group:
            identity = hashlib.sha256(json.dumps([(item.path, item.size_bytes, item.sha256)
                for item in group], ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
            groups.append((identity, tuple(group)))
            group, size = [], 0
    for item in sorted(files, key=lambda item: item.path):
        if not item.sha256 or item.size_bytes > _PACK_FILE_MAX_BYTES:
            flush()
            continue
        if len(group) >= _PACK_MAX_FILES or size + item.size_bytes > _PACK_MAX_BYTES:
            flush()
        group.append(item)
        size += item.size_bytes
    flush()
    return groups


def _directory_pack_key(prefix, pack_id):
    """计算上传文件包在对象存储中的 key。"""
    return f'{prefix}/packs/{pack_id}.bin'


def _directory_pack_ticket(files, entries):
    """由分组计划与上传条目生成文件包票据（id、路径、大小、是否需上传）。"""
    hints = {entry['path']: entry for entry in entries}
    return [{'id': identity, 'paths': [item.path for item in group],
        'size_bytes': sum(item.size_bytes for item in group),
        'upload_required': any(not hints[item.path]['skip_upload'] for item in group)}
        for identity, group in _directory_pack_plan(files)]


def _read_directory_pack(plugin, *, prefix, identity, group):
    """读取已上传的文件包并按 sha256 逐文件校验，返回路径到内容的映射。

    Raises:
        ValidationError: 包大小不匹配或任一文件摘要校验失败。
    """
    size = sum(item.size_bytes for item in group)
    storage = _sdk_storage(plugin)
    data = storage.read(_directory_pack_key(prefix, identity), max_bytes=max(1, size))
    if len(data) != size:
        raise ValidationError('上传文件包大小不匹配，请重新上传')
    offset, entries = 0, {}
    for item in group:
        payload = data[offset:offset + item.size_bytes]
        if hashlib.sha256(payload).hexdigest() != item.sha256:
            raise ValidationError(f'文件 sha256 校验失败: {item.path}，请重新上传')
        entries[item.path] = payload
        offset += item.size_bytes
    return entries


def _flush_packed_files(plugin, project_id, pending, *, authorized_hashes=frozenset()):
    """批量写入待落盘 CAS blob 并补齐项目授权记录（幂等）。"""
    if not pending:
        return
    _sdk_storage(plugin).write_verified_many(tuple(
        (_cas_object_key(item.sha256), data, item.sha256) for item, data in pending))
    repository = _data().repository('DatasetBlobGrant')
    rebuilding = tuple(sorted({item.sha256 for item, _ in pending if item.sha256 in authorized_hashes}))
    existing = set()
    for start in range(0, len(rebuilding), 200):
        page = repository.list(DataQuery(filters=(DataFilter('project_id', 'eq', project_id),
            DataFilter('blob_hash', 'in', rebuilding[start:start + 200])), page=1, page_size=500,
            select=('blob_hash', 'size_bytes')))
        existing.update((row.fields['blob_hash'], row.fields['size_bytes']) for row in page.records)
    entries = tuple(
        (stable_key('dataset-blob-grant', project_id, item.sha256, item.size_bytes),
         CreateRecord({'project_id': project_id, 'blob_hash': item.sha256, 'size_bytes': item.size_bytes}))
        for item, _ in pending if (item.sha256, item.size_bytes) not in existing)
    if entries:
        from .job_deletion import touch_project_scope
        with _data().transaction() as transaction_data:
            touch_project_scope(transaction_data, project_id=str(project_id))
            grants = transaction_data.repository('DatasetBlobGrant')
            for start in range(0, len(entries), 200):
                grants.create_many(entries[start:start + 200])


def _materialize_packed_file(plugin, item, *, project_id, data=None, cached=False, pending=None):
    """校验并物化文件包中的单个文件：命中缓存直接返回，否则落 CAS 或入待写队列。

    Raises:
        ValidationError: 内容长度或 sha256 校验失败。
    """
    key = _cas_object_key(item.sha256)
    if not cached:
        if data is None or len(data) != item.size_bytes or hashlib.sha256(data).hexdigest() != item.sha256:
            raise ValidationError('上传文件包内容校验失败')
        if pending is None:
            _flush_packed_files(plugin, project_id, [(item, data)])
        else:
            pending.append((item, data))
    return {'path': item.path, 'size_bytes': item.size_bytes,
        'mime_type': mimetypes.guess_type(item.path)[0] or item.content_type or '',
        'content_type': item.content_type, 'blob_hash': item.sha256, 'object_key': key}


def prepare_directory_files_upload(actor: ActorContext, *, project_id: str, dataset_id: str,
    version: str, session_id: str, files: Iterable[DatasetUploadFileSpec]) -> dict:
    """为一批目录上传文件签发分块 PUT 凭证，已存在的分块标记跳过。

    Raises:
        ValidationError: 批量大小、分块数或 session_id 非法。
        Conflict: 存储空间不足。
        UpstreamUnavailable: 对象存储暂不可用。
    """
    items = list(files)
    if not 1 <= len(items) <= _DIRECTORY_PREPARE_MAX_FILES:
        raise ValidationError(f'每批文件数必须在 1 到 {_DIRECTORY_PREPARE_MAX_FILES} 之间')
    normalized = _validate_directory_upload_files(items)
    chunk_count = sum(max(1, (item.size_bytes + _DIRECTORY_UPLOAD_CHUNK_SIZE - 1) // _DIRECTORY_UPLOAD_CHUNK_SIZE) for item in normalized)
    if chunk_count > 128:
        raise ValidationError('每批分块数不能超过 128')
    _require_upload_dataset(actor, project_id=project_id, dataset_id=dataset_id)
    session = str(session_id or '').strip()
    if not re.fullmatch(r'[a-f0-9]{32}', session):
        raise ValidationError('session_id 非法')
    prefix = _directory_upload_prefix(project_id, dataset_id, version, session)
    storage = _sdk_storage(_storage_plugin())
    results, requests, pending = [], [], []
    try:
        for item in normalized:
            count = max(1, (item.size_bytes + _DIRECTORY_UPLOAD_CHUNK_SIZE - 1) // _DIRECTORY_UPLOAD_CHUNK_SIZE)
            chunks = []
            for index in range(count):
                offset = index * _DIRECTORY_UPLOAD_CHUNK_SIZE
                size = min(_DIRECTORY_UPLOAD_CHUNK_SIZE, max(0, item.size_bytes - offset))
                key = _directory_chunk_key(prefix, item.path, index)
                chunk = {'index': index, 'offset': offset, 'size_bytes': size, 'object_key': key}
                existing = storage.head(key)
                if existing is not None and _metadata_size_value(existing) == size:
                    chunk['skip_upload'] = True
                else:
                    requests.append({'key': key, 'content_type': 'application/octet-stream', 'max_size_bytes': max(1, size)})
                    pending.append(chunk)
                chunks.append(chunk)
            results.append({'upload_type': 'web', 'upload_mode': 'directory', 'session_id': session,
                'path': item.path, 'size_bytes': item.size_bytes, 'content_type': item.content_type,
                'chunk_size_bytes': _DIRECTORY_UPLOAD_CHUNK_SIZE, 'chunk_count': count,
                'object_key': _directory_final_object_key(project_id, dataset_id, version, item.path), 'chunks': chunks})
        if requests:
            signed = storage.presigned_put_many(requests, expires_seconds=3600)
            if len(signed) != len(pending):
                raise ValueError('批量上传凭证数量不匹配')
            for chunk, presigned in zip(pending, signed):
                chunk.update({'presigned_put_url': _presigned_put_url_value(presigned),
                    'headers': {'Content-Type': 'application/octet-stream'}, 'expires_at': int(presigned.expires_at or 0)})
    except PluginQuotaError:
        raise Conflict('存储空间不足，请清理数据后重试') from None
    except Exception as exc:
        Log.warning(f'[training-core/dataset] 分块上传地址签发失败: {type(exc).__name__}')
        raise UpstreamUnavailable('对象存储暂不可用，请稍后重试') from None
    return {'files': results}


def prepare_directory_file_upload(actor: ActorContext, *, project_id: str, dataset_id: str,
    version: str, session_id: str, path: str, size_bytes: int, content_type: str) -> dict:
    """单文件入口：复用批量分块凭证逻辑，返回该文件的上传计划。"""
    result = prepare_directory_files_upload(actor, project_id=project_id, dataset_id=dataset_id,
        version=version, session_id=session_id, files=[DatasetUploadFileSpec(path=path,
            size_bytes=size_bytes, content_type=content_type, sha256='')])
    return result['files'][0]


def _storage_write_blob(plugin, *, object_key: str, data: bytes, content_type: str) -> None:
    """将字节内容写入对象存储指定 key。"""
    _sdk_storage(plugin).write(object_key, data, content_type=content_type)


def _compose_uploaded_file(
    plugin,
    *,
    destination_key: str,
    chunk_keys: List[str],
    chunk_sizes: List[int],
    content_type: str,
) -> None:
    """将上传分块拼接为目标对象；分块列表为空时写入空对象。

    Raises:
        ValidationError: chunk_keys 与 chunk_sizes 数量不一致。
    """
    storage = _sdk_storage(plugin)
    if len(chunk_keys) != len(chunk_sizes):
        raise ValidationError('chunk_keys 与 chunk_sizes 数量不一致')
    if not chunk_keys:
        _storage_write_blob(plugin, object_key=destination_key, data=b'', content_type=content_type)
        return
    storage.compose(
        destination_key,
        tuple(
            {'key': key, 'size_bytes': size}
            for key, size in zip(chunk_keys, chunk_sizes)
        ),
        content_type=content_type,
    )
    return


def _materialize_directory_file(plugin, file_spec: DatasetUploadFileSpec, *, project_id: str, dataset_id: str, version: str, prefix: str, cas_verified: bool | None = None) -> dict:
    """物化单个已上传的目录文件：校验分块、拼接快照、核对 sha256 并落入 CAS。

    返回文件索引条目（path/size/mime/blob_hash/object_key）。

    Raises:
        ValidationError: 缺少分块、分块大小不匹配或 sha256 校验失败。
    """
    storage = _sdk_storage(plugin)
    cached = _cas_hit_for_file(plugin, file_spec,
        authorized_hashes=_authorized_cas_hashes(project_id, (file_spec,))) if cas_verified is None else cas_verified
    if cached:
        blob_hash = file_spec.sha256
        object_key = _cas_object_key(blob_hash)
        chunk_count = max(1, (file_spec.size_bytes + _DIRECTORY_UPLOAD_CHUNK_SIZE - 1) // _DIRECTORY_UPLOAD_CHUNK_SIZE)
        for chunk_index in range(chunk_count):
            try:
                storage.delete(_directory_chunk_key(prefix, file_spec.path, chunk_index))
            except Exception as exc:
                Log.warning(f'[training-core/dataset] 上传分块清理失败: {type(exc).__name__}')
    else:
        chunk_count = max(1, (file_spec.size_bytes + _DIRECTORY_UPLOAD_CHUNK_SIZE - 1) // _DIRECTORY_UPLOAD_CHUNK_SIZE)
        chunk_keys, chunk_sizes = [], []
        for chunk_index in range(chunk_count):
            expected_size = min(_DIRECTORY_UPLOAD_CHUNK_SIZE, max(0, file_spec.size_bytes - chunk_index * _DIRECTORY_UPLOAD_CHUNK_SIZE))
            chunk_key = _directory_chunk_key(prefix, file_spec.path, chunk_index)
            head = storage.head(chunk_key)
            if head is None:
                # 带上 prefix 与最终 key：缺分块时只有文件名无法判断是上传没到位
                # 还是前缀（session/version）对不上。
                Log.warning(
                    f'[Dataset] 缺少上传分块 path={file_spec.path} '
                    f'index={chunk_index} prefix={prefix} key={chunk_key}'
                )
                raise ValidationError(f'缺少上传分块: {file_spec.path} #{chunk_index}')
            if _metadata_size_value(head) != expected_size:
                raise ValidationError(f'分块大小不匹配: {file_spec.path} #{chunk_index}')
            chunk_keys.append(chunk_key)
            chunk_sizes.append(expected_size)
        snapshot = f'upload-snapshots/{uuid.uuid4().hex}'
        retained = False
        try:
            _compose_uploaded_file(plugin, destination_key=snapshot, chunk_keys=chunk_keys,
                chunk_sizes=chunk_sizes, content_type='application/octet-stream')
            blob_hash = storage.sha256(snapshot)
            if (not isinstance(blob_hash, str) or not re.fullmatch(r'[0-9a-f]{64}', blob_hash)
                    or (file_spec.sha256 and file_spec.sha256 != blob_hash)):
                for key in chunk_keys:
                    storage.delete(key)
                raise ValidationError(f'文件 sha256 校验失败: {file_spec.path}，请重新上传')
            object_key = snapshot
            if file_spec.size_bytes <= _MAX_FILE_SIZE_FOR_CAS:
                cas_key = _cas_object_key(blob_hash)
                if storage.head(cas_key) is None:
                    _compose_uploaded_file(plugin, destination_key=cas_key, chunk_keys=[snapshot],
                        chunk_sizes=[file_spec.size_bytes], content_type='application/octet-stream')
                object_key = cas_key
                _record_verified_blob(project_id, blob_hash, file_spec.size_bytes)
            else:
                retained = True
        finally:
            if not retained:
                try:
                    storage.delete(snapshot)
                except Exception as exc:
                    Log.warning(f'[training-core/dataset] 上传快照清理失败: {type(exc).__name__}')
        if not retained:
            for key in chunk_keys:
                try:
                    storage.delete(key)
                except Exception as exc:
                    Log.warning(f'[training-core/dataset] 上传分块清理失败: {type(exc).__name__}')
    return {'path': file_spec.path, 'size_bytes': file_spec.size_bytes,
        'mime_type': mimetypes.guess_type(file_spec.path)[0] or file_spec.content_type or '',
        'content_type': file_spec.content_type, 'blob_hash': blob_hash, 'object_key': object_key}


def _write_directory_manifest(plugin, *, project_id: str, dataset_id: str, version: str, expected_session: str, manifest_files: list[dict]) -> dict:
    """写入目录上传清单对象并缓存轻量文件索引，返回清单摘要信息。"""
    total_size = sum(item['size_bytes'] for item in manifest_files)
    dataset_hash = hashlib.sha256()
    for item in manifest_files:
        dataset_hash.update(item['path'].encode('utf-8'))
        dataset_hash.update(b'\0')
        dataset_hash.update(str(item['size_bytes']).encode('ascii'))
        dataset_hash.update(b'\0')
        dataset_hash.update(item['blob_hash'].encode('ascii'))
        dataset_hash.update(b'\n')
    content_hash = dataset_hash.hexdigest()
    manifest = {
        'format': _DATASET_MANIFEST_FORMAT,
        'project_id': str(project_id),
        'dataset_id': str(dataset_id),
        'version': str(version),
        'session_id': expected_session,
        'content_hash': content_hash,
        'total_size_bytes': total_size,
        'files': manifest_files,
        'created_at': int(time.time()),
    }
    manifest_payload = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    manifest_key = (f'upload-manifests/{project_id}/{dataset_id}/'
        f'{hashlib.sha256(manifest_payload).hexdigest()}/dataset-manifest.json')
    _storage_write_blob(
        plugin,
        object_key=manifest_key,
        data=manifest_payload,
        content_type='application/json',
    )
    _remember_pending_directory_index(manifest_key, manifest_files)
    return {
        'upload_type': 'web',
        'upload_mode': 'directory',
        'session_id': expected_session,
        'manifest_object_key': manifest_key,
        'content_hash': content_hash,
        'total_size_bytes': total_size,
        'files_count': len(manifest_files),
    }


def complete_directory_upload(
    actor: ActorContext,
    *,
    project_id: str,
    dataset_id: str,
    version: str,
    session_id: str,
    files: Iterable[DatasetUploadFileSpec],
    branch_id: Optional[str] = None,
) -> dict:
    """完成目录上传：校验会话一致性、物化全部文件并写入版本清单。

    Raises:
        ValidationError: session_id 与文件清单不匹配或文件物化失败。
    """
    _require_upload_dataset(actor, project_id=project_id, dataset_id=dataset_id)
    normalized = _validate_directory_upload_files(files)
    expected_session = _directory_session_id(
        project_id=project_id,
        dataset_id=dataset_id,
        version=version,
        files=normalized,
    )
    if str(session_id or '').strip() != expected_session:
        raise ValidationError('session_id 与文件清单不匹配')
    plugin = _storage_plugin()
    prefix = _directory_upload_prefix(project_id, dataset_id, version, expected_session)
    manifest_files = []
    authorized_hashes = _authorized_cas_hashes(project_id, normalized)

    for file_spec in normalized:
        materialized = _materialize_directory_file(plugin, file_spec, project_id=project_id,
            dataset_id=dataset_id, version=version, prefix=prefix,
            cas_verified=_cas_hit_for_file(plugin, file_spec, authorized_hashes=authorized_hashes))
        manifest_files.append(materialized)

    return _write_directory_manifest(plugin, project_id=project_id, dataset_id=dataset_id, version=version, expected_session=expected_session, manifest_files=manifest_files)


def git_push_status(
    actor: ActorContext,
    *,
    project_id: str,
    dataset_id: str,
    version: str,
) -> dict:
    """查询 Git 推送状态与成功回执。"""
    _require_upload_dataset(actor, project_id=project_id, dataset_id=dataset_id)
    if not _SFTP_VERSION_SEGMENT_RE.fullmatch(str(version or '')):
        raise ValidationError('版本号只能包含字母、数字、点、下划线和短横线')
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        raise UpstreamUnavailable('Git 推送暂不可用', code='training.git_push_unavailable')
    try:
        status = plugin.host_git_push_status(
            namespace='datasets',
            resource_id=str(dataset_id),
            repo=str(version),
        )
    except PluginPermissionError as exc:
        raise Forbidden('Git 推送能力未授权，请联系管理员审批 host.git.push') from exc
    except PluginUnavailableError as exc:
        raise UpstreamUnavailable(str(exc) or 'Git 推送暂不可用', code='training.git_push_unavailable') from exc
    except Exception as exc:
        Log.warning(f'[training-core/dataset] 查询 Git 推送状态失败: {type(exc).__name__}')
        raise UpstreamUnavailable('Git 推送暂不可用', code='training.git_push_unavailable') from exc
    if not isinstance(status, dict):
        raise UpstreamUnavailable('Git 推送暂不可用', code='training.git_push_unavailable')
    state = str(status.get('state') or 'none')
    if state not in {'none', 'pending', 'uploading', 'uploaded', 'expired'}:
        state = 'none'
    try:
        result = {
            'state': state,
            'expires_at': int(status.get('expires_at') or 0),
            'received_bytes': int(status.get('received_bytes') or 0),
        }
    except (TypeError, ValueError) as exc:
        raise UpstreamUnavailable('Git 推送暂不可用', code='training.git_push_unavailable') from exc
    receipt = status.get('receipt')
    if isinstance(receipt, dict):
        try:
            result.update({
                'size_bytes': int(receipt.get('size_bytes') or 0),
                'sha256': str(receipt.get('bundle_sha256') or ''),
                'commit': str(receipt.get('commit') or ''),
                'ref': str(receipt.get('ref') or ''),
                'uploaded_at': int(receipt.get('uploaded_at') or 0),
            })
        except (TypeError, ValueError):
            pass
    return result


def _commit_git_upload(
    actor: ActorContext,
    *,
    project_id: str,
    dataset_id: str,
    version: str,
    branch_id: Optional[str],
) -> DatasetVersionDTO:
    """从 Git 数据面回执创建不可变数据集版本。"""
    if not _SFTP_VERSION_SEGMENT_RE.fullmatch(str(version or '')):
        raise ValidationError('版本号只能包含字母、数字、点、下划线和短横线')
    _require_upload_dataset(actor, project_id=project_id, dataset_id=dataset_id)
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        raise UpstreamUnavailable('Git 推送暂不可用', code='training.git_push_unavailable')
    try:
        status = plugin.host_git_push_status(
            namespace='datasets',
            resource_id=str(dataset_id),
            repo=str(version),
        )
    except PluginPermissionError as exc:
        raise Forbidden('Git 推送能力未授权，请联系管理员审批 host.git.push') from exc
    except PluginUnavailableError as exc:
        raise UpstreamUnavailable(str(exc) or 'Git 推送暂不可用', code='training.git_push_unavailable') from exc
    except Exception as exc:
        Log.warning(f'[training-core/dataset] 读取 Git 推送回执失败: {type(exc).__name__}')
        raise UpstreamUnavailable('Git 推送暂不可用', code='training.git_push_unavailable') from exc
    if not isinstance(status, dict) or status.get('state') != 'uploaded':
        raise Conflict('尚未收到 Git 推送或推送未完成')
    receipt = status.get('receipt')
    if not isinstance(receipt, dict):
        raise Conflict('尚未收到 Git 推送或推送未完成')
    try:
        object_key = str(receipt.get('relative_object_key') or '').strip()
        ref = str(receipt.get('ref') or '')
        commit = str(receipt.get('commit') or '')
        size_bytes = int(receipt.get('size_bytes') or 0)
        bundle_sha256 = str(receipt.get('bundle_sha256') or '').strip().lower()
    except (TypeError, ValueError) as exc:
        raise Conflict('Git 推送回执非法') from exc
    expected_key = f'{_sftp_staging_prefix(project_id, dataset_id, version)}{version}.bundle'
    if object_key != expected_key:
        raise Conflict('Git 推送回执与当前版本不匹配')
    manifest_object_key = _validate_manifest_reference(project_id, object_key)
    if not manifest_object_key:
        raise Conflict('Git 推送回执缺少对象 key')
    if size_bytes <= 0 or not re.fullmatch(r'[0-9a-f]{64}', bundle_sha256):
        raise Conflict('Git 推送回执摘要非法')
    if not re.fullmatch(r'[0-9a-f]{40}', commit) or not ref.startswith('refs/heads/'):
        raise Conflict('Git 推送回执引用非法')
    try:
        head = _sdk_storage(plugin).head(manifest_object_key)
    except Exception as exc:
        Log.warning(f'[training-core/dataset] 校验 Git bundle 对象失败 key={manifest_object_key}: {exc}')
        raise UpstreamUnavailable('Git 推送对象校验失败', code='training.git_push_unavailable') from exc
    if head is None:
        raise ValidationError('上传对象不存在或尚未上传完成')
    if _metadata_size_value(head) != size_bytes:
        raise Conflict('上传对象大小与推送回执不一致')
    dto = create_dataset_version(
        actor,
        dataset_id=dataset_id,
        version=version,
        content_hash=bundle_sha256,
        manifest_object_key=manifest_object_key,
        total_size_bytes=size_bytes,
        source_uri=f'git-bundle://{commit}/{ref}',
        branch_id=branch_id,
    )
    try:
        plugin.write_audit(
            int(actor.user_id),
            'training.dataset.git_push.completed',
            'TrainingDatasets',
            (
                f'dataset={dataset_id} version={version} ref={ref} commit={commit} '
                f'size={size_bytes} sha256={bundle_sha256}'
            ),
        )
    except Exception as exc:
        Log.warning(f'[training-core/dataset] Git 推送完成审计写入失败: {exc}')
    return dto


def commit_upload(
    actor: ActorContext,
    *,
    project_id: str,
    dataset_id: str,
    version: str,
    upload_type: str,
    manifest_object_key: str = '',
    total_size_bytes: int = 0,
    content_hash: Optional[str] = None,
    source_uri: Optional[str] = None,
    branch_id: Optional[str] = None,
) -> DatasetVersionDTO:
    """上传完成后记录版本元数据。

    若未提供 content_hash，从 storage 后端读取对象元数据（ETag）作为代理。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    upload_type = str(upload_type or '').strip().lower()
    if upload_type not in ('web', 'sftp', 'git'):
        raise ValidationError('upload_type 必须是 web / sftp / git')
    if upload_type == 'git':
        return _commit_git_upload(
            actor,
            project_id=str(project_id),
            dataset_id=str(dataset_id),
            version=str(version),
            branch_id=branch_id,
        )
    if upload_type == 'sftp':
        raise ValidationError('SFTP 上传请使用 sftp-commit 完成文件索引与版本提交')
    _require_upload_dataset(actor, project_id=project_id, dataset_id=dataset_id)
    manifest_object_key = _validate_manifest_reference(project_id, str(manifest_object_key or '').strip())
    if not manifest_object_key:
        raise ValidationError('manifest_object_key 必填')
    if total_size_bytes < 0:
        raise ValidationError('total_size_bytes 不能为负')

    # 若客户端未上报 hash，尝试从 S3存储 ETag 推导
    head = None
    if not content_hash:
        try:
            from .. import _get_plugin
            plugin = _get_plugin()
            if plugin is not None:
                head = _sdk_storage(plugin).head(manifest_object_key)
                etag = _metadata_etag_value(head)
                if head is not None:
                    total_size_bytes = total_size_bytes or _metadata_size_value(head)
                    # S3存储 单段上传时 ETag 即 md5。直接用 32 位 ETag 作为 content_hash
                    # 前缀，再用 manifest_object_key 的 sha256 补齐到 64 位，避免不同版本
                    # 产生相同 placeholder hash 导致唯一约束冲突（H6 修复）。
                    content_hash = _metadata_hash_fallback(
                        object_key=manifest_object_key,
                        etag=etag,
                        size_bytes=total_size_bytes,
                    )
        except Exception as exc:
            Log.warning(f'[training-core/dataset] 从对象元数据推导 content_hash 失败 key={manifest_object_key}: {exc}')

    if upload_type in ('sftp', 'git') and head is None:
        try:
            from .. import _get_plugin
            plugin = _get_plugin()
            if plugin is not None:
                head = _sdk_storage(plugin).head(manifest_object_key)
        except Exception as exc:
            Log.warning(f'[training-core/dataset] 校验 S3存储 上传对象失败 key={manifest_object_key}: {exc}')
        if head is None:
            raise ValidationError('上传对象不存在或尚未上传完成')
        total_size_bytes = total_size_bytes or _metadata_size_value(head)
        if not content_hash:
            content_hash = _metadata_hash_fallback(
                object_key=manifest_object_key,
                etag=_metadata_etag_value(head),
                size_bytes=total_size_bytes,
            )

    if not content_hash:
        # 不能用随机 UUID 兜底，否则相同内容每次都会算出不同 hash，去重直接失效。
        # 客户端没给 content_hash 且无法从 ETag 推导时，改为基于 manifest_object_key
        # 生成确定性 hash，代价是只对同一个 key 幂等。
        content_hash = hashlib.sha256(manifest_object_key.encode('utf-8')).hexdigest()

    if upload_type in ('sftp', 'git') and not source_uri:
        source_uri = f's3-object://plugin/training-core/{manifest_object_key}'

    dto = create_dataset_version(
        actor,
        dataset_id=dataset_id,
        version=version,
        content_hash=content_hash,
        manifest_object_key=manifest_object_key,
        total_size_bytes=total_size_bytes,
        source_uri=source_uri,
        branch_id=branch_id,
    )
    try:
        _consume_pending_directory_index(dto.id, manifest_object_key)
    except Exception as exc:
        Log.warning(f'[training-core/dataset] pending directory index apply failed: {exc}')

    return dto


def resolve_version(actor: ActorContext, version_id: str) -> DatasetVersionDTO:
    """按 ID 解析数据集版本为 DTO，并校验项目成员权限。"""
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    version = _repository().get('DatasetVersion', version_id)
    if version is None:
        raise NotFound('Dataset 版本不存在')
    _require_project(actor, version.project_id)
    return _C.dataset_version_to_dto(version)


def _runner_dataset_rows(version, rows):
    """校验训练下发的文件索引行：路径合法、摘要完整、大小在限额内且无目录冲突。

    Returns:
        (路径到 (blob_hash, size) 的映射, 总字节数, 内容摘要)。

    Raises:
        RunnerDatasetIntegrityError: 索引非法或不可物化。
        RunnerDatasetLimitError: 单文件或总大小超过下发限额。
    """
    paths = set()
    entries = []
    total = 0
    for row in rows:
        path = row.path
        digest = str(row.blob_hash or '')
        size = row.size_bytes
        try:
            normalized = _normalize_dataset_upload_path(path)
        except ValidationError as exc:
            raise RunnerDatasetIntegrityError('Dataset 文件索引路径非法') from exc
        if (row.is_symlink or not re.fullmatch(r'[0-9a-f]{64}', digest)
                or type(size) is not int or size < 0 or normalized != path
                or path in paths):
            raise RunnerDatasetIntegrityError('Dataset 文件索引非法或不可物化')
        if size > _DIRECTORY_UPLOAD_MAX_FILE_SIZE:
            raise RunnerDatasetLimitError('Dataset 单文件超过训练下发限额')
        paths.add(path)
        total += size
        if total > _RUNNER_DATASET_MAX_BYTES:
            raise RunnerDatasetLimitError('Dataset 文件总大小超过训练下发限额')
        entries.append((path, digest, size))
    for path in paths:
        parts = path.split('/')
        if any('/'.join(parts[:i]) in paths for i in range(1, len(parts))):
            raise RunnerDatasetIntegrityError('Dataset 文件与目录路径冲突')
    digest = hashlib.sha256()
    for path, blob_hash, size in sorted(entries):
        digest.update(path.encode('utf-8') + b'\0' + str(size).encode('ascii') +
                      b'\0' + blob_hash.encode('ascii') + b'\n')
    return {path: (blob_hash, size) for path, blob_hash, size in entries}, total, digest.hexdigest()


def _verify_native_runner_manifest(storage, version, facts, total):
    """核验原生目录数据集清单：对象摘要、归属、与版本索引完全一致。

    早期 ZIP/TAR/导入版本没有原生清单，直接跳过。

    Raises:
        IDORError: 清单归属不匹配。
        RunnerDatasetIntegrityError: 清单无法完整核验或与索引不一致。
    """
    key = _storage_relative_key(version.manifest_object_key)
    if not isinstance(key, str) or not key.startswith('upload-manifests/'):
        # Earlier ZIP/TAR/import versions have an indexed immutable archive,
        # not the native directory's content-addressed JSON manifest.
        return
    stem = f'upload-manifests/{version.project_id}/{version.dataset_id}/'
    match = re.fullmatch(re.escape(stem) + r'([0-9a-f]{64})/dataset-manifest\.json', key)
    if match is None:
        raise IDORError('Dataset 文件清单归属不匹配')
    try:
        body = storage.read(key, max_bytes=_RUNNER_DATASET_MANIFEST_BYTES)
        if type(body) is not bytes or len(body) > _RUNNER_DATASET_MANIFEST_BYTES or hashlib.sha256(body).hexdigest() != match.group(1):
            raise ValueError('manifest digest mismatch')
        manifest = json.loads(body.decode('utf-8'))
    except Exception as exc:
        raise RunnerDatasetIntegrityError('Dataset 文件清单无法完整核验') from exc
    if (type(manifest) is not dict or manifest.get('format') != _DATASET_MANIFEST_FORMAT
            or not _same_uuid_text(manifest.get('project_id'), version.project_id)
            or not _same_uuid_text(manifest.get('dataset_id'), version.dataset_id)
            or manifest.get('version') != version.version_name
            or manifest.get('content_hash') != version.content_hash
            or type(manifest.get('total_size_bytes')) is not int
            or manifest['total_size_bytes'] != total or version.total_size_bytes != total
            or type(manifest.get('files')) is not list
            or len(manifest['files']) != len(facts)):
        raise RunnerDatasetIntegrityError('Dataset 文件清单与完整版本索引不一致')
    digest = hashlib.sha256()
    seen = set()
    for item in manifest['files']:
        if type(item) is not dict:
            raise RunnerDatasetIntegrityError('Dataset 文件清单记录非法')
        path, size, blob_hash = item.get('path'), item.get('size_bytes'), item.get('blob_hash')
        if (type(path) is not str or path in seen or type(size) is not int
                or facts.get(path) != (blob_hash, size)):
            raise RunnerDatasetIntegrityError('Dataset 文件清单与索引路径、大小或摘要不一致')
        seen.add(path)
        digest.update(path.encode('utf-8') + b'\0' + str(size).encode('ascii') +
                      b'\0' + blob_hash.encode('ascii') + b'\n')
    if digest.hexdigest() != version.content_hash or seen != set(facts):
        raise RunnerDatasetIntegrityError('Dataset 文件清单内容摘要不一致')


def build_runner_dataset_refs(
    actor: ActorContext,
    version_ids,
    *,
    project_id: str | None = None,
    expires_seconds: int = 600,
    allow_tar_materialization: bool = True,
) -> list[dict[str, object]]:
    """Build a bounded complete dispatch plan; sign only the authorized version."""
    from ._auth import _assert_actor_authorized

    is_service_actor = _assert_actor_authorized(actor, allow_observer=False)
    if is_service_actor and not project_id:
        raise IDORError('调度数据集必须绑定任务项目')
    if expires_seconds < 60 or expires_seconds > 3600:
        raise ValidationError('数据集下载 URL 有效期非法')
    from .. import _get_plugin
    plugin = _get_plugin()
    if plugin is None:
        raise ValidationError('training-core 存储能力不可用')
    storage = _sdk_storage(plugin)
    repository = _repository()
    refs: list[dict[str, object]] = []
    selected = []
    seen_versions = set()
    total_files = 0
    total_bytes = 0
    for raw_version_id in version_ids or ():
        version = repository.get('DatasetVersion', str(raw_version_id))
        if version is None:
            raise NotFound('Dataset 版本不存在')
        if (project_id is not None and version.project_id != str(project_id)) or not (
            is_service_actor
            or actor.is_superuser
            or ProjectManagementRepository(_data()).member(
                version.project_id, actor.user_id,
            ) is not None
        ):
            raise IDORError('Dataset 版本不属于任务项目或无权读取')
        if version.id in seen_versions:
            raise RunnerDatasetIntegrityError('Dataset 版本不能重复')
        seen_versions.add(version.id)
        filters = (DataFilter('version_id', 'eq', version.id),)
        count = repository.count('DatasetFile', filters)
        if count > _RUNNER_DATASET_MAX_FILES - total_files:
            raise RunnerDatasetLimitError(
                f'Dataset 文件数超过单次训练下发上限（{_RUNNER_DATASET_MAX_FILES}）')
        try:
            rows = repository.all('DatasetFile', filters,
                ordering=(DataSort('path'), DataSort('id')),
                maximum=_RUNNER_DATASET_MAX_FILES)
        except ValueError as exc:
            raise RunnerDatasetIntegrityError('Dataset 版本文件索引分页不完整') from exc
        if len(rows) != count or not rows or any(row.version_id != version.id for row in rows):
            raise RunnerDatasetIntegrityError('Dataset 版本文件索引不完整或归属不匹配')
        if not re.fullmatch(r'[0-9a-f]{64}', version.content_hash):
            raise RunnerDatasetIntegrityError('Dataset 版本内容摘要无效')
        facts,total,manifest_digest = _runner_dataset_rows(version, rows)
        total_files += count
        total_bytes += total
        if total_bytes > _RUNNER_DATASET_MAX_BYTES:
            raise RunnerDatasetLimitError('Dataset 文件总大小超过单次训练下发限额')
        _verify_native_runner_manifest(storage, version, facts, total)
        selected.append((version, rows, manifest_digest))
    # All selected versions are scoped and complete prior to signing any URL.
    delivered_bytes = 0
    for version, rows, manifest_digest in selected:
        if len(rows) > _RUNNER_TAR_FILE_THRESHOLD:
            if not allow_tar_materialization:
                raise RunnerDatasetIntegrityError('Dataset 文件索引在下发期间变化')
            try:
                ref = _tar_dataset_ref(storage, version, rows, expires_seconds=expires_seconds,
                    manifest_digest=manifest_digest)
            except (RunnerDatasetIntegrityError, RunnerDatasetLimitError):
                raise
            except Exception as exc:
                raise RunnerDatasetIntegrityError('Dataset 归档物化暂不可用') from exc
            delivered_bytes += sum(item['size_bytes'] for item in ref['volumes'])
            refs.append(ref)
        else:
            files: list[dict[str, object]] = []
            for item in rows:
                blob_hash = str(item.blob_hash)
                try:
                    url = storage.presigned_get(
                        key=_cas_object_key(blob_hash), expires_seconds=expires_seconds, absolute=True)
                except Exception as exc:
                    raise RunnerDatasetIntegrityError('Dataset 文件签名暂不可用') from exc
                files.append({
                    'path': str(item.path), 'sha256': blob_hash,
                    'size_bytes': int(item.size_bytes), 'presigned_url': str(url),
                })
            delivered_bytes += sum(item['size_bytes'] for item in files)
            refs.append({'version_id': str(version.id), 'content_hash': str(version.content_hash), 'files': files})
        if delivered_bytes > _RUNNER_DATASET_MAX_BYTES:
            raise RunnerDatasetLimitError('Dataset 归档总大小超过单次训练下发限额')
        latest = repository.get('DatasetVersion', version.id)
        if latest is None or latest.project_id != version.project_id or latest.concurrency_version != version.concurrency_version or latest.content_hash != version.content_hash:
            raise RunnerDatasetIntegrityError('Dataset 版本在下发期间变化')
    return refs


def _tar_dataset_ref(storage, version, rows, *, expires_seconds: int, manifest_digest: str | None = None) -> dict[str, object]:
    """把版本打包成按体积切分的 tar 分卷并签发下载地址。

    散图数据集有数万个小文件。逐文件签发 URL 会让节点建立数万条连接、Panel
    签发数万个签名，是 I/O 与请求数双重爆炸；打包后节点只需下载少量分卷再
    本地解包。分卷在版本内容哈希相同的重复提交之间复用，不会重复打包。

    Args:
        storage: 存储适配器。
        version: 数据集版本行。
        rows: 该版本的文件行（含 blob_hash 与 path）。
        expires_seconds: 下载地址有效期。

    Returns:
        含 volumes 列表的数据集引用；每个分卷含 URL、字节数与摘要。
    """
    _, _, checked_digest = _runner_dataset_rows(version, rows)
    if manifest_digest is not None and manifest_digest != checked_digest:
        raise RunnerDatasetIntegrityError('Dataset 归档索引摘要变化')
    archive_key = _tar_archive_key(version)
    volumes = _read_tar_volume_index(storage, archive_key, expected=(version, len(rows), checked_digest))
    if volumes is None:
        volumes = _build_tar_volumes(storage, version, rows, archive_key, checked_digest)
    signed = []
    for item in volumes:
        signed.append({
            'volume_index': int(item['volume_index']),
            'object_key_hint': str(item['object_key_hint']),
            'size_bytes': int(item['size_bytes']),
            'sha256': str(item['sha256']),
            'presigned_url': str(storage.presigned_get(
                key=item['object_key'],
                expires_seconds=expires_seconds,
                absolute=True,
            )),
        })
    return {
        'version_id': str(version.id),
        'content_hash': str(version.content_hash),
        'archive_format': 'tar',
        'volumes': signed,
        'files': [],
    }


def _tar_archive_key(version) -> str:
    """返回版本归档的索引对象键。

    Args:
        version: 数据集版本行。

    Returns:
        索引对象键。
    """
    return f'runner-archives/{version.dataset_id}/{version.content_hash}/index.json'


@dataclass(frozen=True)
class _ArchiveVersionRef:
    """归档定位所需的最小版本信息。

    版本行删除后不能再读其字段，因此清理归档前先取出这两个值。

    Attributes:
        dataset_id: 数据集 ID。
        content_hash: 版本内容哈希，构成归档路径。
    """

    dataset_id: str
    content_hash: str


def discard_tar_archive(storage, version) -> int:
    """删除版本对应的 tar 归档分卷与索引。

    归档是下发的派生副本（原始字节仍在 CAS 里），版本删除后必须一并回收，
    否则每个下载过的版本都会永久多占一份等同于数据集大小的空间。

    Args:
        storage: 存储适配器。
        version: 数据集版本行。

    Returns:
        删除的对象数量。
    """
    archive_key = _tar_archive_key(version)
    removed = 0
    volumes = _read_tar_volume_index(storage, archive_key)
    for item in volumes or ():
        key = str(item.get('object_key') or '')
        if not key:
            continue
        try:
            storage.delete(key)
            removed += 1
        except Exception:  # noqa: BLE001 - 单个分卷缺失不阻断其余清理
            pass
    try:
        storage.delete(archive_key)
        removed += 1
    except Exception:  # noqa: BLE001
        pass
    return removed


def _read_tar_volume_index(storage, archive_key: str, *, expected=None, expected_index_digest=None) -> list[dict] | None:
    """读取已存在的分卷索引，命中则直接复用。

    Args:
        storage: 存储适配器。
        archive_key: 索引对象键。

    Returns:
        分卷列表；不存在或格式不符时返回 None。
    """
    try:
        payload = storage.read(archive_key, max_bytes=_RUNNER_DATASET_MANIFEST_BYTES)
    except Exception:
        return None
    try:
        if expected_index_digest is not None and hashlib.sha256(payload).hexdigest() != expected_index_digest:
            return None
        data = json.loads(payload.decode('utf-8'))
    except Exception:
        return None
    volumes = data.get('volumes') if isinstance(data, dict) else None
    if not isinstance(volumes, list) or not volumes:
        return None
    if expected is not None:
        version, count, manifest_digest = expected
        if (data.get('format') != 'tenon.training.dataset.tar.v3'
                or data.get('dataset_id') != str(version.dataset_id)
                or data.get('content_hash') != str(version.content_hash)
                or data.get('file_count') != count
                or data.get('manifest_sha256') != manifest_digest
                or len(volumes) > _RUNNER_TAR_MAX_VOLUMES):
            return None
        total = 0
        covered = 0
        base = archive_key.rsplit('/index.json', 1)[0]
        for index, item in enumerate(volumes):
            entry_count = item.get('file_count') if isinstance(item, dict) else None
            hint = f'volume-{index:05d}.tar'
            if (not isinstance(item, dict) or type(item.get('volume_index')) is not int
                    or item['volume_index'] != index or item.get('object_key_hint') != hint
                    or item.get('object_key') != f'{base}/{hint}'
                    or type(item.get('size_bytes')) is not int or item['size_bytes'] <= 0
                    or type(item.get('sha256')) is not str or not re.fullmatch(r'[0-9a-f]{64}', item['sha256'])
                    or type(entry_count) is not int or entry_count <= 0):
                return None
            total += item['size_bytes']
            covered += entry_count
            try:
                head = storage.head(item['object_key'])
            except Exception:
                return None
            if head is None or _metadata_size_value(head) != item['size_bytes']:
                return None
        if covered != count or total > _RUNNER_DATASET_MAX_BYTES:
            return None
    return volumes


class _TarSegmentWriter:
    """有界的 tar 流写入器：按固定分段大小落临时对象，供 compose 拼接分卷。"""

    def __init__(self, storage, base: str, build_id: str, volume_index: int):
        """初始化分段写入器：记录存储句柄、构建标识与卷序号。"""
        self.storage = storage
        self.base = base
        self.build_id = build_id
        self.volume_index = volume_index
        self.buffer = bytearray()
        self.parts = []
        self.size = 0
        self.digest = hashlib.sha256()

    def write(self, value):
        """写入字节流：累计大小与摘要，缓冲区满一个分段即落盘。"""
        self.size += len(value)
        self.digest.update(value)
        offset = 0
        while offset < len(value):
            take = min(_RUNNER_TAR_SEGMENT_BYTES - len(self.buffer), len(value) - offset)
            self.buffer.extend(value[offset:offset + take])
            offset += take
            if len(self.buffer) == _RUNNER_TAR_SEGMENT_BYTES:
                self.flush()
        return len(value)

    def flush(self):
        """将当前缓冲区写为临时分段对象并记录 compose 输入。"""
        if not self.buffer:
            return
        key = f'{self.base}/_build-{self.build_id}-seg-{self.volume_index:05d}-{len(self.parts):05d}'
        size = len(self.buffer)
        # Record before write so an unknown outcome is cleaned as well.
        self.parts.append({'key': key, 'size_bytes': size})
        self.storage.write(key, bytes(self.buffer), content_type='application/octet-stream')
        self.buffer.clear()

    def cleanup(self):
        """删除本构建的全部临时分段对象（仅清理自己的 key）。"""
        for part in self.parts:
            try:
                self.storage.delete(part['key'])
            except Exception:
                pass
        self.parts.clear()

    def finish(self, file_count: int):
        """收尾：拼接全部分段为卷对象并做大小与 sha256 完整性校验。

        Returns:
            卷元数据字典（卷序号、对象 key、大小、摘要、文件数）。

        Raises:
            RunnerDatasetIntegrityError: 归档为空或完整性校验失败。
        """
        self.flush()
        index = self.volume_index
        key = f'{self.base}/volume-{index:05d}.tar'
        if not self.parts:
            raise RunnerDatasetIntegrityError('数据集归档为空，无法生成分卷')
        try:
            self.storage.compose(key, self.parts, content_type='application/octet-stream')
            head = self.storage.head(key)
            digest = self.digest.hexdigest()
            if head is None or _metadata_size_value(head) != self.size or self.storage.sha256(key) != digest:
                raise RunnerDatasetIntegrityError('数据集归档分卷完整性校验失败')
            return {'volume_index': index, 'object_key': key, 'object_key_hint': f'volume-{index:05d}.tar',
                    'size_bytes': self.size, 'sha256': digest, 'file_count': file_count}
        finally:
            self.cleanup()


def _build_tar_volumes(storage, version, rows, archive_key: str, manifest_digest: str, *, progress=None) -> list[dict]:
    """将版本文件索引流式打包为 tar 分卷并写入归档索引。

    每个成员从 CAS 区间读取并校验摘要；卷数或总大小超限时抛出限额错误。

    Returns:
        卷元数据列表。

    Raises:
        RunnerDatasetIntegrityError: 原始文件缺失、摘要不匹配或文件数不完整。
        RunnerDatasetLimitError: 卷数或总大小超过训练下发限额。
    """
    base = archive_key.rsplit('/index.json', 1)[0]
    volumes = []
    build_id = uuid.uuid4().hex
    verified_small_blobs: dict[str, bytes] = {}
    writer = _TarSegmentWriter(storage, base, build_id, 0)
    tar = tarfile.open(fileobj=writer, mode='w|', format=tarfile.PAX_FORMAT)
    members = 0
    logical_size = 0
    delivered = 0

    def close_volume():
        """关闭当前卷：收尾写入并校验累计下发量不超限额。"""
        nonlocal delivered
        tar.close()
        volume = writer.finish(members)
        delivered += volume['size_bytes']
        if delivered > _RUNNER_DATASET_MAX_BYTES or len(volumes) >= _RUNNER_TAR_MAX_VOLUMES:
            raise RunnerDatasetLimitError('Dataset 归档卷数或总大小超过训练下发限额')
        volumes.append(volume)

    try:
        for row in rows:
            if progress is not None:
                progress()
            info = tarfile.TarInfo(name=str(row.path))
            info.size = int(row.size_bytes)
            info.mtime = 0
            info.mode = 0o644
            member_size = len(info.tobuf(format=tarfile.PAX_FORMAT)) + ((info.size + 511) // 512) * 512
            if members and logical_size + member_size + 10240 > _RUNNER_TAR_VOLUME_BYTES:
                close_volume()
                writer = _TarSegmentWriter(storage, base, build_id, len(volumes))
                tar = tarfile.open(fileobj=writer, mode='w|', format=tarfile.PAX_FORMAT)
                members = 0
                logical_size = 0
            blob_hash = str(row.blob_hash)
            key = _cas_object_key(blob_hash)
            cached = verified_small_blobs.get(blob_hash)
            if cached is not None:
                if len(cached) != info.size:
                    raise RunnerDatasetIntegrityError('Dataset 原始文件大小不匹配')
                tar.addfile(info, io.BytesIO(cached))
            else:
                head = storage.head(key)
                if head is None or _metadata_size_value(head) != info.size:
                    raise RunnerDatasetIntegrityError('Dataset 原始文件缺失或大小不匹配')
                reader = _BlobStreamReader(storage, key, info.size)
                if info.size <= 32 * 1024:
                    payload = reader.read(info.size)
                    reader.verify(blob_hash)
                    if len(verified_small_blobs) >= 256:
                        verified_small_blobs.clear()
                    verified_small_blobs[blob_hash] = payload
                    tar.addfile(info, io.BytesIO(payload))
                else:
                    tar.addfile(info, reader)
                    reader.verify(blob_hash)
            members += 1
            logical_size += member_size
        if not members:
            raise RunnerDatasetIntegrityError('Dataset 版本没有完整文件索引')
        close_volume()
        if sum(item['file_count'] for item in volumes) != len(rows):
            raise RunnerDatasetIntegrityError('Dataset 归档文件数不完整')
        storage.write(archive_key, json.dumps({
            'format': 'tenon.training.dataset.tar.v3',
            'dataset_id': str(version.dataset_id),
            'content_hash': str(version.content_hash),
            'manifest_sha256': manifest_digest,
            'file_count': len(rows),
            'volume_bytes_limit': _RUNNER_TAR_VOLUME_BYTES,
            'volumes': volumes,
        }, ensure_ascii=False, sort_keys=True).encode('utf-8'), content_type='application/json')
        return volumes
    finally:
        # Do not publish an index if any member/volume failed. Temporary
        # segment keys are build-private, never delete another build's parts.
        try:
            if not tar.closed:
                tar.close()
        except Exception:
            pass
        writer.cleanup()


class _BlobStreamReader(io.RawIOBase):
    """把对象存储中的 blob 暴露成 tarfile 可读的流。

    tarfile 会按需 ``read``，所以这里用区间读取回源，避免把整个成员文件
    读入内存。
    """

    _CHUNK = 8 * 1024 * 1024

    def __init__(self, storage, key: str, size: int) -> None:
        """初始化流读取器。

        Args:
            storage: 存储适配器。
            key: blob 对象键。
            size: 成员字节数。
        """
        super().__init__()
        self._storage = storage
        self._key = key
        self._size = max(0, int(size))
        self._offset = 0
        self._buffer = b''
        self._digest = hashlib.sha256()

    def verify(self, expected_sha256):
        """校验流已完整读取且累计摘要与期望值一致。

        Raises:
            RunnerDatasetIntegrityError: 内容摘要不匹配或存在未消费缓冲。
        """
        if self._offset != self._size or self._buffer or self._digest.hexdigest() != expected_sha256:
            raise RunnerDatasetIntegrityError('Dataset 原始文件内容摘要不匹配')

    def readable(self) -> bool:
        """声明可读。

        Returns:
            恒为 True。
        """
        return True

    def readinto(self, target) -> int:
        """把数据读入调用方缓冲。

        ``_offset`` 记录已从存储取回的字节数，``_buffer`` 保存尚未被调用方
        消费的尾部；两者分开，才能在调用方每次只取一小段时不丢数据。

        Args:
            target: 目标缓冲。

        Returns:
            实际写入的字节数。
        """
        if not self._buffer:
            if self._offset >= self._size:
                return 0
            length = min(self._CHUNK, self._size - self._offset)
            self._buffer = self._storage.read_range(self._key, offset=self._offset, length=length)
            if type(self._buffer) is not bytes or len(self._buffer) != length:
                raise RunnerDatasetIntegrityError('Dataset 文件范围读取不完整')
            self._digest.update(self._buffer)
            self._offset += len(self._buffer)
        take = min(len(target), len(self._buffer))
        target[:take] = self._buffer[:take]
        self._buffer = self._buffer[take:]
        return take



def _gate_decision(*, operation, resource_id, requester_user_id, reason, token, ctx):
    """向审批门控发起删除审批请求，归一化为决策结果。

    Returns:
        (结果类型, 载荷) 二元组；结果类型为 unavailable/pending/other/approved。

    Raises:
        ApprovalRejected: 审批被拒绝。
    """
    from .approval_gate import request_approval, STATUS_PENDING
    decision = request_approval(
        operation=operation,
        resource_id=str(resource_id),
        requester_user_id=requester_user_id,
        reason=reason,
        urgency='high',
        idempotency_token=token,
        pending_context=ctx,
    )
    if decision.unavailable:
        return ('unavailable', {'deleted': False, 'state': 'pending_approval_unavailable', 'approval_id': decision.approval_id, 'reason': decision.reason})
    if decision.denied:
        raise ApprovalRejected(decision.reason or '删除请求被审批拒绝')
    if decision.status == STATUS_PENDING:
        return ('pending', {'deleted': False, 'state': 'pending_approval', 'approval_id': decision.approval_id})
    if not decision.approved:
        return ('other', {'deleted': False, 'state': decision.status, 'approval_id': decision.approval_id})
    return ('approved', decision)


def _delete_dataset_approved(actor: ActorContext, dataset_id: str, approval_id: str) -> dict:
    """审批通过后物理删除数据集：释放外部 blob 引用、删除全部版本并发出删除事件。

    Raises:
        NotFound: 数据集不存在。
        Conflict: 数据集仍被任务引用。
    """
    with _data().transaction() as transaction_data:
        repository = _repository(transaction_data)
        ds = repository.get('Dataset', dataset_id)
        if ds is None:
            raise NotFound('Dataset 不存在')
        from .job_deletion import touch_project_scope
        touch_project_scope(transaction_data, project_id=ds.project_id)
        versions = repository.all(
            'DatasetVersion', (DataFilter('dataset_id', 'eq', dataset_id),),
            ordering=(DataSort('created_at'), DataSort('id')),
        )
        version_ids = tuple(version.id for version in versions)
        if version_ids:
            version_id_strings = {str(vid) for vid in version_ids}
            if any(
                version_id_strings.intersection(job.dataset_version_ids)
                for job in repository.jobs_for_project(ds.project_id)
            ):
                raise Conflict('Dataset 仍被任务引用（包括终态任务的 repro_bundle），无法物理删除')
        released_blob_hashes = _release_external_blob_references(repository, version_ids)
        for version in versions:
            repository.delete(version)
        repository.emit_event(
            event_type='training.dataset.deleted', aggregate_id=ds.id,
            project_id=ds.project_id, generation=approval_id, payload={
                'dataset_id': ds.id, 'project_id': ds.project_id, 'name': ds.name,
                'approval_id': approval_id, 'actor_user_id': actor.user_id,
            },
        )
        repository.delete(ds)
    _enqueue_external_import_gc(released_blob_hashes)
    return {'deleted': True, 'state': 'deleted', 'approval_id': approval_id, 'dataset_id': str(dataset_id)}


def _delete_dataset_version_approved(actor: ActorContext, version_id: str, approval_id: str) -> dict:
    """审批通过后物理删除数据集版本：释放 blob 引用、发出删除事件并回收派生归档。

    Raises:
        NotFound: 版本不存在。
        Conflict: 版本仍被任务引用。
    """
    with _data().transaction() as transaction_data:
        repository = _repository(transaction_data)
        version = repository.get('DatasetVersion', version_id)
        if version is None:
            raise NotFound('Dataset 版本不存在')
        from .job_deletion import touch_project_scope
        touch_project_scope(transaction_data, project_id=version.project_id)
        vid_str = str(version_id)
        if any(
            vid_str in job.dataset_version_ids
            for job in repository.jobs_for_project(version.project_id)
        ):
            raise Conflict('Dataset 版本仍被任务引用（包括终态任务的 repro_bundle），无法物理删除')
        released_blob_hashes = _release_external_blob_references(repository, [version_id])
        repository.emit_event(
            event_type='training.dataset.version.deleted', aggregate_id=version.id,
            project_id=version.project_id, generation=approval_id, payload={
                'dataset_id': version.dataset_id, 'version_id': version.id,
                'project_id': version.project_id, 'approval_id': approval_id,
                'actor_user_id': actor.user_id,
            },
        )
        repository.delete(version)
    _enqueue_external_import_gc(released_blob_hashes)
    # 派生归档在事务外回收：它是下发副本，原始字节仍在 CAS，删失败只需重试。
    try:
        archive_version = _ArchiveVersionRef(
            dataset_id=str(version.dataset_id), content_hash=str(version.content_hash),
        )
        discard_tar_archive(_sdk_storage(_storage_plugin()), archive_version)
    except Exception as exc:  # noqa: BLE001 - 归档残留不影响版本删除结果
        Log.warning(f'[Dataset] 清理归档失败 version={version_id}: {type(exc).__name__}')
    return {'deleted': True, 'state': 'deleted', 'approval_id': approval_id, 'version_id': str(version_id)}


def delete_dataset(actor: ActorContext, dataset_id: str, *, approval_token: str = '') -> dict:
    """删除数据集入口：经审批门控，批准后执行物理删除。

    Raises:
        IDORError: 匿名身份。
        NotFound: 数据集不存在。
        IDORError: 调用者不具备项目管理员权限。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    ds = _repository().get('Dataset', dataset_id)
    if ds is None:
        raise NotFound('Dataset 不存在')
    _require_project_admin(actor, ds.project_id)

    outcome, payload = _gate_decision(
        operation='training.delete.dataset',
        resource_id=str(dataset_id),
        requester_user_id=actor.user_id,
        reason=f'删除 Dataset {ds.name}',
        token=approval_token or f'delete-dataset:{dataset_id}',
        ctx={
            'dataset_id': str(dataset_id),
            'resource_name': ds.name,
            'project_id': str(ds.project_id),
            'actor_is_superuser': bool(actor.is_superuser),
        },
    )
    if outcome != 'approved':
        return payload
    return _delete_dataset_approved(actor, str(dataset_id), payload.approval_id)


def delete_dataset_version(actor: ActorContext, version_id: str, *, approval_token: str = '') -> dict:
    """删除数据集版本入口：经审批门控，批准后执行物理删除。

    Raises:
        IDORError: 匿名身份。
        NotFound: 版本不存在。
        IDORError: 调用者不具备项目管理员权限。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    version = _repository().get('DatasetVersion', version_id)
    if version is None:
        raise NotFound('Dataset 版本不存在')
    _require_project_admin(actor, version.project_id)

    outcome, payload = _gate_decision(
        operation='training.delete.dataset_version',
        resource_id=str(version_id),
        requester_user_id=actor.user_id,
        reason=f'删除 Dataset 版本 {version_id}',
        token=approval_token or f'delete-dataset-version:{version_id}',
        ctx={
            'version_id': str(version_id),
            'resource_name': version.version,
            'dataset_id': str(version.dataset_id),
            'project_id': str(version.project_id),
            'actor_is_superuser': bool(actor.is_superuser),
        },
    )
    if outcome != 'approved':
        return payload
    return _delete_dataset_version_approved(actor, str(version_id), payload.approval_id)


def replay_approved_delete(
    *,
    operation: str,
    subject_id: str,
    requester_id: int,
    project_id: str,
    dataset_id: str,
    version_id: str,
    approval_id: str,
    actor_is_superuser: bool,
    tag_id: str = '',
    branch_id: str = '',
) -> dict:
    """重放已批准的删除操作（outbox/worker 路径）：校验归属后执行对应删除。

    Returns:
        含 ``success`` 与执行结果的字典；资源已删除时幂等返回 already_deleted。
    """
    actor = ActorContext(user_id=requester_id, is_superuser=actor_is_superuser)
    repository = _repository()
    if operation == 'training.delete.dataset':
        if subject_id != dataset_id:
            return {'success': False, 'error': 'subject_context_mismatch'}
        current = repository.get('Dataset', dataset_id)
        if current is None:
            already_deleted = repository.has_deletion_event(
                dataset_id,
                event_type='training.dataset.deleted',
                approval_id=approval_id,
                project_id=project_id,
            )
            return {
                'success': already_deleted,
                'state': 'already_deleted' if already_deleted else 'missing',
                'error': None if already_deleted else 'resource_not_found',
                'approval_id': approval_id,
                'dataset_id': dataset_id,
            }
        if current.project_id != project_id:
            return {'success': False, 'error': 'resource_project_mismatch'}
        _require_project_admin(actor, project_id)
        result = _delete_dataset_approved(actor, dataset_id, approval_id)
        return {'success': True, **result}
    if operation == 'training.delete.dataset_version':
        if subject_id != version_id:
            return {'success': False, 'error': 'subject_context_mismatch'}
        current = repository.get('DatasetVersion', version_id)
        if current is None:
            already_deleted = repository.has_deletion_event(
                version_id,
                event_type='training.dataset.version.deleted',
                approval_id=approval_id,
                project_id=project_id,
            )
            return {
                'success': already_deleted,
                'state': 'already_deleted' if already_deleted else 'missing',
                'error': None if already_deleted else 'resource_not_found',
                'approval_id': approval_id,
                'version_id': version_id,
            }
        if current.project_id != project_id or current.dataset_id != dataset_id:
            return {'success': False, 'error': 'resource_project_mismatch'}
        _require_project_admin(actor, project_id)
        result = _delete_dataset_version_approved(actor, version_id, approval_id)
        return {'success': True, **result}
    if operation == 'training.delete.dataset_tag':
        if not tag_id or subject_id != tag_id:
            return {'success': False, 'error': 'subject_context_mismatch'}
        tag = repository.get('DatasetTag', tag_id)
        if tag is None:
            return {'success': True, 'state': 'already_deleted', 'approval_id': approval_id, 'tag_id': tag_id}
        ds = repository.get('Dataset', tag.dataset_id)
        if ds is None or str(ds.project_id) != project_id:
            return {'success': False, 'error': 'resource_project_mismatch'}
        _require_project_admin(actor, project_id)
        result = _delete_tag_approved(actor, tag_id)
        return {'success': True, **result}
    if operation == 'training.delete.dataset_branch':
        if not branch_id or subject_id != branch_id:
            return {'success': False, 'error': 'subject_context_mismatch'}
        branch = repository.get('DatasetBranch', branch_id)
        if branch is None:
            return {'success': True, 'state': 'already_deleted', 'approval_id': approval_id, 'branch_id': branch_id}
        ds = repository.get('Dataset', branch.dataset_id)
        if ds is None or str(ds.project_id) != project_id:
            return {'success': False, 'error': 'resource_project_mismatch'}
        _require_project_admin(actor, project_id)
        result = _delete_branch_approved(actor, branch_id)
        return {'success': True, **result}
    raise ValueError('审批操作不受支持')


def _detect_archive_type(local_path: str) -> str:
    """根据文件头探测压缩格式：tar / zip / unknown。"""
    try:
        if zipfile.is_zipfile(local_path):
            return 'zip'
        if tarfile.is_tarfile(local_path):
            return 'tar'
    except Exception as exc:
        Log.warning(f'[training-core/dataset] 探测归档格式失败 path={local_path}: {exc}')
    return 'unknown'


def _download_to_tempfile(plugin, manifest_object_key: str) -> Optional[str]:
    """通过 SDK object_storage 流式下载到临时文件。返回本地路径或 None。"""
    if not manifest_object_key:
        return None
    from src.plugin_sdk import Log

    storage_key = _storage_relative_key(manifest_object_key)
    errors: list[str] = []
    try:
        suffix = '.dataset-manifest.json' if storage_key.endswith('/dataset-manifest.json') else '.archive'
        return _sdk_storage(plugin).download_to_tempfile(
            storage_key,
            expires_seconds=900,
            suffix=suffix,
        )
    except Exception as exc:
        errors.append(f'sdk_download: {exc}')
        Log.warning(f'[training-core/dataset] download manifest failed before GET: {manifest_object_key}; {"; ".join(errors)}')
        return None


def _hash_and_upload_blob(plugin, file_obj, declared_size: int) -> Tuple[str, int]:
    """流式读取 file_obj，计算 sha256 并上传到 CAS（若不存在）。返回 (sha256, size)。"""
    # 第一遍：流式 hash + 写入临时文件（避免重复读 tar/zip stream）
    h = hashlib.sha256()
    spool = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode='w+b')
    total = 0
    try:
        while True:
            chunk = file_obj.read(_DOWNLOAD_CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
            spool.write(chunk)
            total += len(chunk)
        sha = h.hexdigest()
        cas_key = _cas_object_key(sha)
        storage = _sdk_storage(plugin)
        try:
            existing = storage.head(cas_key)
            if existing:
                return sha, total
        except Exception as exc:
            Log.warning(f'[training-core/dataset] 查询 CAS 对象失败 key={cas_key}: {exc}')
        spool.seek(0)
        try:
            storage.write(cas_key, spool.read(), content_type='application/octet-stream')
        except Exception as exc:
            Log.warning(f'[training-core/dataset] 写入 CAS 对象失败 key={cas_key}: {exc}')
        return sha, total
    finally:
        spool.close()


def _batch_upsert_files(version_id, entries: list) -> int:
    """Upsert the declared file index without changing identical historical rows."""
    if not entries:
        return 0
    by_path = {}
    for entry in entries:
        path = str(entry['path'])
        values = {'version_id': str(version_id), 'path': path,
            'blob_hash': entry.get('blob_hash', ''), 'size_bytes': int(entry.get('size_bytes', 0)),
            'mime_type': entry.get('mime_type', ''), 'is_symlink': bool(entry.get('is_symlink', False)),
            'link_target': entry.get('link_target', '')}
        if path in by_path and by_path[path] != values:
            raise ValidationError('文件索引包含冲突的重复路径')
        by_path[path] = values
    paths = tuple(by_path)
    unchanged = set()
    with _data().transaction() as transaction_data:
        from .job_deletion import touch_project_scope
        repository = _repository(transaction_data)
        version = repository.get('DatasetVersion', str(version_id))
        if version is None:
            raise NotFound('Dataset 版本不存在')
        touch_project_scope(transaction_data, project_id=version.project_id)
        if repository.get('DatasetVersion', str(version_id)) is None:
            raise NotFound('Dataset 版本不存在')
        for offset in range(0, len(paths), 200):
            replacements = []
            existing = repository.all('DatasetFile', (
                DataFilter('version_id', 'eq', str(version_id)),
                DataFilter('path', 'in', paths[offset:offset + 200]),
            ), maximum=200)
            for row in existing:
                values = by_path[row.path]
                if (row.blob_hash == values['blob_hash'] and row.size_bytes == values['size_bytes']
                        and row.mime_type == values['mime_type'] and row.is_symlink == values['is_symlink']
                        and row.link_target == values['link_target']):
                    unchanged.add(row.path)
                else:
                    replacements.append(row)
            if replacements:
                repository.delete_files(tuple(replacements))
        target = transaction_data.repository('DatasetFile')
        pending = tuple((stable_key('dataset-file', version_id, path), CreateRecord(by_path[path]))
                        for path in paths if path not in unchanged)
        for offset in range(0, len(pending), 200):
            target.create_many(pending[offset:offset + 200])
    return len(paths)


def _index_tar_archive(plugin, version_id, local_path: str, deadline: float) -> int:
    """索引 tar/tar.gz 包。返回索引到的文件数。"""
    entries = []
    with tarfile.open(local_path, 'r:*') as tar:
        for member in tar:
            if time.time() > deadline:
                break
            if member.isdir():
                continue
            path = member.name.lstrip('./').lstrip('/')
            if not path:
                continue

            if member.issym() or member.islnk():
                entries.append({
                    'path': path, 'blob_hash': '', 'size_bytes': 0,
                    'mime_type': '', 'is_symlink': True,
                    'link_target': str(member.linkname or ''),
                })
                continue

            if not member.isfile():
                continue

            size = int(member.size or 0)
            mime = mimetypes.guess_type(path)[0] or ''

            if size > _MAX_FILE_SIZE_FOR_CAS:
                entries.append({
                    'path': path, 'blob_hash': '', 'size_bytes': size,
                    'mime_type': mime, 'is_symlink': False, 'link_target': '',
                })
                continue

            f = tar.extractfile(member)
            if f is None:
                continue
            try:
                sha, actual_size = _hash_and_upload_blob(plugin, f, size)
            finally:
                f.close()

            entries.append({
                'path': path, 'blob_hash': sha, 'size_bytes': actual_size,
                'mime_type': mime, 'is_symlink': False, 'link_target': '',
            })

    return _batch_upsert_files(version_id, entries)


def _index_zip_archive(plugin, version_id, local_path: str, deadline: float) -> int:
    """索引 zip 包。返回索引到的文件数。"""
    entries = []
    with zipfile.ZipFile(local_path, 'r') as zf:
        for info in zf.infolist():
            if time.time() > deadline:
                break
            if info.is_dir():
                continue
            path = info.filename.lstrip('./').lstrip('/')
            if not path:
                continue
            size = int(info.file_size or 0)
            mime = mimetypes.guess_type(path)[0] or ''

            if size > _MAX_FILE_SIZE_FOR_CAS:
                entries.append({
                    'path': path, 'blob_hash': '', 'size_bytes': size,
                    'mime_type': mime, 'is_symlink': False, 'link_target': '',
                })
                continue

            with zf.open(info, 'r') as f:
                sha, actual_size = _hash_and_upload_blob(plugin, f, size)

            entries.append({
                'path': path, 'blob_hash': sha, 'size_bytes': actual_size,
                'mime_type': mime, 'is_symlink': False, 'link_target': '',
            })

    return _batch_upsert_files(version_id, entries)


def _index_dataset_manifest_payload(version_id, payload: bytes, deadline: float) -> Optional[int]:
    """索引 Web 目录上传生成的 Dataset manifest JSON bytes。"""
    try:
        manifest = json.loads(payload.decode('utf-8'))
    except Exception:
        return None
    if not isinstance(manifest, dict) or manifest.get('format') != _DATASET_MANIFEST_FORMAT:
        return None
    version = _repository().get('DatasetVersion', str(version_id))
    if version is None:
        raise NotFound('Dataset 版本不存在')
    if (not _same_uuid_text(manifest.get('project_id'), version.project_id)
            or not _same_uuid_text(manifest.get('dataset_id'), version.dataset_id)
            or str(manifest.get('version') or '') != version.version_name):
        raise ValidationError('文件清单与数据集版本不匹配')
    trusted_key = (f'upload-manifests/{version.project_id}/{version.dataset_id}/'
        f'{hashlib.sha256(payload).hexdigest()}/dataset-manifest.json')
    trusted = _storage_relative_key(version.manifest_object_key) == trusted_key
    files = manifest.get('files')
    if not isinstance(files, list):
        raise ValidationError('dataset manifest files 必须是数组')
    entries = []
    for index, item in enumerate(files):
        if time.time() > deadline:
            break
        if not isinstance(item, dict):
            raise ValidationError(f'dataset manifest files[{index}] 必须是对象')
        path = _normalize_dataset_upload_path(str(item.get('path') or ''))
        size = int(item.get('size_bytes', 0) or 0)
        if size < 0:
            raise ValidationError(f'dataset manifest files[{index}].size_bytes 不能为负')
        blob_hash = str(item.get('blob_hash') or '').strip().lower()
        if blob_hash and (len(blob_hash) != 64 or not all(c in '0123456789abcdef' for c in blob_hash)):
            blob_hash = ''
        mime = str(item.get('mime_type') or item.get('content_type') or mimetypes.guess_type(path)[0] or '')
        entries.append({
            'path': path, 'blob_hash': blob_hash, 'size_bytes': size,
            'mime_type': mime[:100], 'is_symlink': False, 'link_target': '',
        })
    if not trusted:
        references = [DatasetUploadFileSpec(path=item['path'], size_bytes=item['size_bytes'],
            content_type=item['mime_type'], sha256=item['blob_hash']) for item in entries]
        authorized = _authorized_cas_hashes(version.project_id, references)
        if any(not item['blob_hash'] or item['blob_hash'] not in authorized for item in entries):
            raise ValidationError('文件清单包含未经授权的内容，请重新上传文件')
    return _batch_upsert_files(version_id, entries)


def _index_dataset_manifest(plugin, version_id, local_path: str, deadline: float) -> Optional[int]:
    """索引 Web 目录上传生成的 Dataset manifest JSON。"""
    try:
        with open(local_path, 'rb') as f:
            payload = f.read(20 * 1024 * 1024)
    except Exception:
        return None
    return _index_dataset_manifest_payload(version_id, payload, deadline)


def _read_dataset_manifest_payload(plugin, manifest_object_key: str) -> Optional[bytes]:
    """Read directory-upload manifest without using a filesystem temp file."""
    storage_key = _storage_relative_key(manifest_object_key)
    if not storage_key.endswith('/dataset-manifest.json'):
        return None
    return _sdk_storage(plugin).read(storage_key, max_bytes=20 * 1024 * 1024)


def _index_version_files(version_id: str, manifest_object_key: str) -> dict:
    """索引一个 DatasetVersion 的清单包内容到 DatasetFile + CAS。

    幂等：对已存在的 (version_id, path) 行使用 update_or_create。
    返回 {indexed: int, skipped: bool, archive_type: str}。
    """
    from src.plugin_sdk import Log

    plugin = _resolve_storage_plugin()
    if plugin is None:
        return {'indexed': 0, 'skipped': True, 'archive_type': 'no_plugin'}
    if not manifest_object_key:
        return {'indexed': 0, 'skipped': True, 'archive_type': 'no_manifest'}
    version = _repository().get('DatasetVersion', str(version_id))
    if version is None or version.manifest_object_key != manifest_object_key:
        raise ValidationError('索引对象与数据集版本不匹配')

    deadline = time.time() + _INDEXING_TIMEOUT_SECONDS
    if str(manifest_object_key).endswith('/dataset-manifest.json'):
        try:
            manifest_payload = _read_dataset_manifest_payload(plugin, manifest_object_key)
            if manifest_payload is not None:
                indexed = _index_dataset_manifest_payload(version_id, manifest_payload, deadline)
                if indexed is not None:
                    return {'indexed': indexed, 'skipped': False, 'archive_type': 'dataset-manifest'}
        except Exception as exc:
            Log.warning(f'[training-core/dataset] dataset manifest in-memory index failed for version {version_id}: {exc}')

    local_path = _download_to_tempfile(plugin, manifest_object_key)
    if local_path is None:
        Log.warning(f'[training-core/dataset] download manifest failed: {manifest_object_key}')
        return {'indexed': 0, 'skipped': True, 'archive_type': 'download_failed'}

    try:
        archive_type = _detect_archive_type(local_path)
        try:
            manifest_indexed = _index_dataset_manifest(plugin, version_id, local_path, deadline)
            if manifest_indexed is not None:
                indexed = manifest_indexed
                archive_type = 'dataset-manifest'
            elif archive_type == 'tar':
                indexed = _index_tar_archive(plugin, version_id, local_path, deadline)
            elif archive_type == 'zip':
                indexed = _index_zip_archive(plugin, version_id, local_path, deadline)
            else:
                indexed = _index_single_file(plugin, version_id, local_path, manifest_object_key)
        except Exception as exc:
            Log.warning(f'[training-core/dataset] index error for version {version_id}: {exc}')
            return {'indexed': 0, 'skipped': True, 'archive_type': archive_type, 'error': str(exc)}
        return {'indexed': indexed, 'skipped': False, 'archive_type': archive_type}
    finally:
        try:
            os.unlink(local_path)
        except OSError as exc:
            Log.warning(f'[training-core/dataset] 删除临时索引文件失败 path={local_path}: {exc}')


def _enqueue_dataset_index(version_id, manifest_object_key: str) -> str:
    """将 DatasetVersion 文件索引投递到 worker，避免 HTTP 请求路径做 S3存储 IO。

    返回任务 ID；未投递时返回空串。调用方在版本已落库后必须确认非空，
    否则会留下一个「有版本但点不进任何文件」的残缺数据集。

    Args:
        version_id: 数据集版本 ID。
        manifest_object_key: 清单对象键。

    Returns:
        任务 ID，未投递时为空串。
    """
    if not manifest_object_key:
        return ''
    from src.plugin_sdk import Log
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        Log.warning(f'[training-core/dataset] 索引未投递：当前上下文没有插件实例 version={version_id}')
        return ''
    try:
        return plugin.host_enqueue_task(
            'default',
            DATASET_INDEX_TASK_TYPE,
            {
                'version_id': _C.to_uuid_str(version_id),
                'manifest_object_key': str(manifest_object_key),
            },
            idempotency_key=stable_key(f'dataset-index:{_C.to_uuid_str(version_id)}', manifest_object_key),
        )
    except Exception as exc:
        Log.warning(f'[training-core/dataset] enqueue index failed for version {version_id}: {exc}')
        return ''


def dataset_index_handler(payload) -> dict:
    """worker handler: 索引 DatasetVersion 的 manifest/archive 文件。

    索引失败必须让任务失败而不是静默返回 0：版本行已经落库，用户能看到
    一个版本却点不进任何文件，把失败吞成「完成」会让这种半成品看起来正常。

    Args:
        payload: 含 ``version_id`` 与 ``manifest_object_key`` 的任务参数。

    Returns:
        索引统计，含 ``indexed`` 与 ``archive_type``。

    Raises:
        ValidationError: 版本与清单对象不匹配。
        UpstreamUnavailable: 清单读取失败或没有索引到任何文件。
    """
    payload = payload or {}
    version_id = str(payload.get('version_id') or '').strip()
    manifest_object_key = str(payload.get('manifest_object_key') or '').strip()
    if not version_id or not manifest_object_key:
        raise ValidationError('数据集索引参数不完整')
    result = _index_version_files(version_id, manifest_object_key)
    if result.get('skipped') or int(result.get('indexed') or 0) <= 0:
        reason = str(result.get('error') or result.get('archive_type') or 'unknown')
        raise UpstreamUnavailable(
            f'数据集版本 {version_id} 未能索引任何文件（{reason}）',
            code='training.dataset_index_empty',
        )
    return result


def reserved_dataset_reclaim_handler(payload: object = None) -> dict:
    """worker handler: 回收超时且零版本的预留数据集。

    Args:
        payload: 调度任务参数，仅允许 ``older_than_seconds`` 与 ``limit``。

    Returns:
        ``reclaim_reserved_datasets`` 的统计结果。

    Raises:
        ValidationError: 参数包含未知字段或取值非法。
    """
    value = dict(payload or {}) if isinstance(payload, dict) else None
    if value is None:
        raise ValidationError('预留数据集回收参数必须是对象')
    unknown = set(value) - {'older_than_seconds', 'limit'}
    if unknown:
        raise ValidationError(f'预留数据集回收参数非法: {sorted(unknown)}')
    return reclaim_reserved_datasets(
        older_than_seconds=value.get('older_than_seconds', _RESERVED_DATASET_GC_SECONDS),
        limit=value.get('limit', _RESERVED_DATASET_GC_LIMIT),
    )


def _index_single_file(plugin, version_id, local_path: str, manifest_object_key: str) -> int:
    """非 tar/zip 包：把单文件作为根目录下的条目索引。"""
    name = os.path.basename(manifest_object_key) or 'data'
    size = os.path.getsize(local_path)
    mime = mimetypes.guess_type(name)[0] or ''
    if size > _MAX_FILE_SIZE_FOR_CAS:
        return _batch_upsert_files(version_id, [{
            'path': name, 'blob_hash': '', 'size_bytes': size, 'mime_type': mime,
            'is_symlink': False, 'link_target': '',
        }])
    with open(local_path, 'rb') as f:
        sha, actual_size = _hash_and_upload_blob(plugin, f, size)
    return _batch_upsert_files(version_id, [{
        'path': name, 'blob_hash': sha, 'size_bytes': actual_size, 'mime_type': mime,
        'is_symlink': False, 'link_target': '',
    }])


def list_version_tree(actor: ActorContext, version_id: str, *, page=1, page_size=200, summary=False, overview=False, search='', file_path='', metadata=None, prefix: str = '', recursive: bool = False, expected_project_id: Optional[str] = None, expected_dataset_id: Optional[str] = None) -> List[dict]:
    """列出某版本的文件树。

    - prefix=''       → 返回根目录的直接子项
    - prefix='data/'  → 返回 data/ 下的直接子项
    - recursive=True  → 返回扁平分页文件列表（不聚合目录）
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    version = _repository().get('DatasetVersion', version_id)
    if version is None:
        raise NotFound('Dataset 版本不存在')
    _require_project(actor, version.project_id)
    if expected_project_id is not None and not _same_uuid_text(version.project_id, expected_project_id):
        raise ValidationError('版本不属于指定项目')
    if expected_dataset_id is not None and not _same_uuid_text(version.dataset_id, expected_dataset_id):
        raise ValidationError('版本不属于指定数据集')
    norm_prefix = (prefix or '').lstrip('/').rstrip('/')
    filters = (DataFilter('version_id', 'eq', version_id),)
    if file_path:
        if not recursive or norm_prefix or search or summary or overview:
            raise ValidationError('精确文件路径查询不可与目录或统计查询混用')
        filters += (DataFilter('path', 'eq', file_path.lstrip('/')),)
    directories, records, total, stats = _data().repository('DatasetFile').path_page(
        DataQuery(filters=filters, page=page, page_size=page_size),
        field='path', size_field='size_bytes', prefix=norm_prefix + '/' if norm_prefix else '',
        recursive=recursive, summary=summary, search=search, extensions=overview,
        mime_field='mime_type' if overview else '')
    items = [dict(path=path, type='dir', size_bytes=0, blob_hash='', mime_type='',
                  created_at=None, is_symlink=False, link_target='') for path in directories]
    rows = (DatasetRecord.from_dto('DatasetFile', record) for record in records)
    items.extend([
            {
                'path': f.path,
                'type': 'file',
                'size_bytes': int(f.size_bytes or 0),
                'blob_hash': f.blob_hash or '',
                'mime_type': f.mime_type or '',
                'created_at': f.created_at.isoformat() if f.created_at else None,
                'is_symlink': bool(f.is_symlink),
                'link_target': f.link_target or '',
            }
            for f in rows
        ])
    if metadata is not None:
        metadata.update(total=total, page=page, page_size=page_size, **stats)
        if overview:
            samples = _data().repository('DatasetFile').list(DataQuery(
                filters=(DataFilter('version_id', 'eq', version_id), DataFilter('is_symlink', 'eq', False),
                         DataFilter('mime_type', 'startswith', 'image/')),
                ordering=(DataSort('path'),), page_size=5, select=('path', 'size_bytes', 'mime_type')))
            metadata['images'] = [dict(row.fields, type='file') for row in samples.records]
    return items


def get_version_file(actor: ActorContext, version_id: str, file_path: str, *, expected_project_id: Optional[str] = None, expected_dataset_id: Optional[str] = None) -> dict:
    """读取版本中的单个文件元信息 + 内容获取方式。

    返回结构：
    - 可用文件：{path, blob_hash, size_bytes, mime_type, mode: 'presigned', presigned_url}
    - 占位/无 hash：{path, size_bytes, mime_type, mode: 'unavailable', reason}

    注意：HTTP 路径只做权限校验和签发 S3存储 URL，不读取/转发对象内容。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    version = _repository().get('DatasetVersion', version_id)
    if version is None:
        raise NotFound('Dataset 版本不存在')
    _require_project(actor, version.project_id)
    if expected_project_id is not None and not _same_uuid_text(version.project_id, expected_project_id):
        raise ValidationError('版本不属于指定项目')
    if expected_dataset_id is not None and not _same_uuid_text(version.dataset_id, expected_dataset_id):
        raise ValidationError('版本不属于指定数据集')

    norm_path = (file_path or '').lstrip('/')
    f = _repository().first('DatasetFile', (
        DataFilter('version_id', 'eq', version_id), DataFilter('path', 'eq', norm_path),
    ))
    if f is None:
        raise NotFound('文件不存在')

    base = {
        'path': f.path,
        'blob_hash': f.blob_hash or '',
        'size_bytes': int(f.size_bytes or 0),
        'mime_type': f.mime_type or '',
        'created_at': f.created_at.isoformat() if f.created_at else None,
        'is_symlink': bool(f.is_symlink),
        'link_target': f.link_target or '',
    }
    if not f.blob_hash:
        return {**base, 'mode': 'unavailable', 'reason': 'file_too_large_or_unindexed'}

    from .. import _get_plugin
    plugin = _get_plugin()
    if plugin is None:
        return {**base, 'mode': 'unavailable', 'reason': 'plugin_unavailable'}

    storage = _sdk_storage(plugin)
    cas_key = _cas_object_key(f.blob_hash)
    try:
        url = storage.presigned_get(key=cas_key, expires_seconds=600)
    except Exception as exc:
        return {**base, 'mode': 'unavailable', 'reason': f'presign_failed: {exc}'}
    return {
        **base,
        'mode': 'presigned',
        'presigned_url': url,
        'preview': _file_preview_hint(path=norm_path, size_bytes=int(f.size_bytes or 0)),
    }


_ROW_PREVIEW_SUFFIXES = {'.csv': 'csv', '.tsv': 'tsv', '.jsonl': 'jsonl', '.ndjson': 'jsonl'}
_MAX_ROW_PREVIEW_BYTES = 8 * 1024 * 1024


def _file_preview_hint(*, path: str, size_bytes: int) -> dict[str, object]:
    """给出该文件的预览方式提示。

    后端只签发地址、不转发内容，因此这里只回答「前端该用哪种预览器」，不返回
    任何行数据。超过阈值的表格文件按不可行回报，避免前端拉取整份大文件。

    Args:
        path: 仓库内相对路径。
        size_bytes: 文件字节数。

    Returns:
        含 kind 的提示字典；``kind`` 为 ``table`` / ``text`` / ``binary``。
    """
    lowered = str(path or '').lower()
    for suffix, flavor in _ROW_PREVIEW_SUFFIXES.items():
        if lowered.endswith(suffix):
            return {
                'kind': 'table',
                'format': flavor,
                'rows_inline': size_bytes > 0 and size_bytes <= _MAX_ROW_PREVIEW_BYTES,
                'size_limit_bytes': _MAX_ROW_PREVIEW_BYTES,
            }
    if size_bytes and size_bytes <= _MAX_ROW_PREVIEW_BYTES:
        return {'kind': 'text', 'format': 'raw'}
    return {'kind': 'binary', 'format': ''}


def diff_versions(actor: ActorContext, dataset_id: str, *, from_version_id: str, to_version_id: str) -> dict:
    """对比两个 DatasetVersion 的文件级差异。"""
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    if from_version_id == to_version_id:
        raise ValidationError('from 与 to 版本相同')
    repository = _repository()
    v_from = repository.get('DatasetVersion', from_version_id)
    v_to = repository.get('DatasetVersion', to_version_id)
    if (
        v_from is None or v_to is None
        or v_from.dataset_id != dataset_id or v_to.dataset_id != dataset_id
    ):
        raise NotFound('Dataset 版本不存在或不属于该 dataset')
    if v_from.project_id != v_to.project_id:
        raise ValidationError('两个版本不属于同一项目')
    _require_project(actor, v_from.project_id)

    files_from = {f.path: f for f in repository.files(from_version_id)}
    files_to = {f.path: f for f in repository.files(to_version_id)}

    paths = sorted(set(files_from.keys()) | set(files_to.keys()))
    added: List[dict] = []
    removed: List[dict] = []
    modified: List[dict] = []
    unchanged_count = 0

    for p in paths:
        a = files_from.get(p)
        b = files_to.get(p)
        if a is None:
            added.append({'path': p, 'to_hash': b.blob_hash or '', 'to_size': int(b.size_bytes or 0), 'mime_type': b.mime_type or ''})
        elif b is None:
            removed.append({'path': p, 'from_hash': a.blob_hash or '', 'from_size': int(a.size_bytes or 0), 'mime_type': a.mime_type or ''})
        elif (a.blob_hash or '') != (b.blob_hash or '') or int(a.size_bytes or 0) != int(b.size_bytes or 0):
            modified.append({
                'path': p,
                'from_hash': a.blob_hash or '',
                'to_hash': b.blob_hash or '',
                'from_size': int(a.size_bytes or 0),
                'to_size': int(b.size_bytes or 0),
                'mime_type': b.mime_type or a.mime_type or '',
            })
        else:
            unchanged_count += 1

    return {
        'from_version': {
            'id': str(v_from.id),
            'version': v_from.version,
            'created_at': v_from.created_at.isoformat() if v_from.created_at else None,
        },
        'to_version': {
            'id': str(v_to.id),
            'version': v_to.version,
            'created_at': v_to.created_at.isoformat() if v_to.created_at else None,
        },
        'summary': {
            'added': len(added),
            'removed': len(removed),
            'modified': len(modified),
            'unchanged': unchanged_count,
        },
        'added': added,
        'removed': removed,
        'modified': modified,
    }


def diff_blob(actor: ActorContext, dataset_id: str, *, from_hash: str, to_hash: str) -> dict:
    """获取两个 blob 的 unified diff（仅文本）。

    返回：{mode: 'unified', diff} 或 {mode: 'binary'|'too_large', from_size, to_size}
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    repository = _repository()
    ds = repository.get('Dataset', dataset_id)
    if ds is None:
        raise NotFound('Dataset 不存在')
    _require_project(actor, ds.project_id)

    # 校验两个 hash 都属于该 dataset 的某个版本（防止跨数据集枚举 CAS）
    version_ids = tuple(version.id for version in repository.all(
        'DatasetVersion', (DataFilter('dataset_id', 'eq', dataset_id),),
    ))
    valid_hashes = set()
    for offset in range(0, len(version_ids), 200):
        for digest in {from_hash, to_hash} - valid_hashes:
            if repository.first('DatasetFile', (
                DataFilter('version_id', 'in', version_ids[offset:offset + 200]),
                DataFilter('blob_hash', 'eq', digest),
            )):
                valid_hashes.add(digest)
    if from_hash not in valid_hashes or to_hash not in valid_hashes:
        raise NotFound('blob hash 不属于该 Dataset')

    MAX_DIFF_BYTES = 10 * 1024 * 1024  # 单边 10 MiB

    from .. import _get_plugin
    plugin = _get_plugin()
    if plugin is None:
        raise NotFound('plugin 不可用')
    storage = _sdk_storage(plugin)

    def _fetch(h: str) -> Tuple[Optional[bytes], int]:
        """有界读取 CAS 对象内容：超过单边上限时只返回大小不返回内容。"""
        try:
            head = storage.head(_cas_object_key(h))
            size = int((head or {}).get('size', 0)) if isinstance(head, dict) else 0
        except Exception:
            size = 0
        if size > MAX_DIFF_BYTES:
            return None, size
        try:
            data = storage.read(_cas_object_key(h), max_bytes=MAX_DIFF_BYTES + 1)
            if len(data) > MAX_DIFF_BYTES:
                return None, len(data)
            return data, len(data)
        except Exception:
            return None, size

    from_data, from_size = _fetch(from_hash)
    to_data, to_size = _fetch(to_hash)

    if from_data is None or to_data is None:
        return {
            'mode': 'too_large',
            'from_size': from_size,
            'to_size': to_size,
            'limit_bytes': MAX_DIFF_BYTES,
        }

    # 二进制检测：含 NUL 字节
    if b'\x00' in from_data[:8192] or b'\x00' in to_data[:8192]:
        return {
            'mode': 'binary',
            'from_size': from_size,
            'to_size': to_size,
        }

    try:
        from_text = from_data.decode('utf-8', errors='replace')
        to_text = to_data.decode('utf-8', errors='replace')
    except Exception:
        return {
            'mode': 'binary',
            'from_size': from_size,
            'to_size': to_size,
        }

    import difflib
    diff_lines = difflib.unified_diff(
        from_text.splitlines(keepends=True),
        to_text.splitlines(keepends=True),
        fromfile=f'a/{from_hash[:12]}',
        tofile=f'b/{to_hash[:12]}',
        n=3,
    )
    return {
        'mode': 'unified',
        'diff': ''.join(diff_lines),
        'from_size': from_size,
        'to_size': to_size,
    }


def _require_dataset_access(actor: ActorContext, dataset_id: str):
    """校验 actor 身份并加载 Dataset，确保其为项目成员。

    返回 Dataset 模型实例。供分支/标签相关接口复用鉴权逻辑。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    ds = _repository().get('Dataset', dataset_id)
    if ds is None:
        raise NotFound('Dataset 不存在')
    _require_project(actor, ds.project_id)
    return ds


def _branch_to_dict(branch) -> dict:
    """将 DatasetBranch 实例序列化为字典。"""
    return {
        'id': _C.to_uuid_str(branch.id),
        'dataset_id': _C.to_uuid_str(branch.dataset_id),
        'name': branch.name,
        'parent_version_id': branch.parent_version_id or '',
        'head_version_id': branch.head_version_id or '',
        'is_locked': bool(branch.is_locked),
        'created_by_id': int(branch.created_by_id),
        'created_at': branch.created_at,
    }


def audit_metadata_change(actor: ActorContext, project_id: str, dataset_id: str,
                          operation: str, resource_id: str) -> None:
    """为数据集元数据变更写入治理审计事件。"""
    from .dataset_governance import _emit_governance_audit

    _emit_governance_audit(
        'training.dataset.metadata.changed', actor,
        f'{operation} project={project_id} dataset={dataset_id} resource={resource_id}',
    )


def _tag_to_dict(tag) -> dict:
    """将 DatasetTag 实例序列化为字典。"""
    return {
        'id': _C.to_uuid_str(tag.id),
        'dataset_id': _C.to_uuid_str(tag.dataset_id),
        'version_id': _C.to_uuid_str(tag.version_id),
        'name': tag.name,
        'message': tag.message or '',
        'is_locked': bool(tag.is_locked),
        'created_by_id': int(tag.created_by_id),
        'created_at': tag.created_at,
    }


def list_branches(actor: ActorContext, dataset_id: str) -> Iterable:
    """列出指定 Dataset 的所有分支，按创建时间倒序返回 QuerySet。"""
    _require_dataset_access(actor, dataset_id)
    return _repository().all(
        'DatasetBranch', (DataFilter('dataset_id', 'eq', dataset_id),),
        ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
    )


def create_branch(
    actor: ActorContext,
    dataset_id: str,
    name: str,
    parent_version_id: Optional[str] = None,
) -> dict:
    """为 Dataset 创建新分支。

    - 校验分支名称非空且在该 Dataset 内唯一；
    - 若 parent_version_id 为空，则使用默认分支（main）的 head 作为起点；
    - 若该 Dataset 尚无任何分支，则将当前分支作为默认分支（命名为 main）创建；
    - 新分支的 head_version_id 初始等于 parent_version_id。

    返回新建分支的字典表示。
    """
    ds = _require_dataset_access(actor, dataset_id)
    norm_name = (name or '').strip()
    if not norm_name:
        raise ValidationError('分支名称不能为空')
    if len(norm_name) > 100:
        raise ValidationError('分支名称长度不能超过 100')

    first_branch_original_name = norm_name
    renamed_first_branch = False
    try:
        with _data().transaction() as transaction_data:
            repository = _repository(transaction_data)
            current_dataset = repository.get('Dataset', dataset_id)
            if current_dataset is None:
                raise NotFound('Dataset 不存在')
            repository.update(current_dataset, {'archived': current_dataset.archived})
            branches = repository.all(
                'DatasetBranch', (DataFilter('dataset_id', 'eq', dataset_id),),
                ordering=(DataSort('created_at'), DataSort('id')),
            )
            has_branches = bool(branches)
            if not has_branches:
                if norm_name != 'main':
                    renamed_first_branch = True
                norm_name = 'main'
            if any(item.name == norm_name for item in branches):
                raise Conflict(f'分支名称已存在: {norm_name}')
            resolved_parent = parent_version_id or ''
            if not resolved_parent and has_branches:
                default_branch = next((item for item in branches if item.name == 'main'), None)
                if default_branch is not None:
                    resolved_parent = default_branch.head_version_id or ''
            branch = repository.create('DatasetBranch', {
                'dataset_id': dataset_id, 'name': norm_name,
                'parent_version_id': resolved_parent, 'head_version_id': resolved_parent,
                'is_locked': False, 'created_by_id': actor.user_id,
            }, write_key=stable_key('dataset-branch', dataset_id, norm_name))
            if not branch.created:
                raise Conflict(f'分支名称已存在: {norm_name}')
    except PluginConflictError as exc:
        raise Conflict('分支创建冲突') from exc

    if renamed_first_branch:
        # 事务内禁止调用日志等外部能力，重命名日志必须在事务提交后记录。
        Log.info(
            f'[training-core] first branch for dataset {dataset_id} '
            f'renamed from "{first_branch_original_name}" to "main" (default branch)'
        )

    audit_metadata_change(actor, ds.project_id, dataset_id, 'branch.create', branch.id)
    return _branch_to_dict(branch)


def _delete_branch_approved(actor: ActorContext, branch_id: str) -> dict:
    """审批通过后执行分支删除：级联删除分支上的版本，并复核全部冲突条件。

    审批与执行之间存在时间差，main / 锁定 / 外部引用等条件必须在事务内重新校验。
    """
    with _data().transaction() as transaction_data:
        repository = _repository(transaction_data)
        branch = repository.get('DatasetBranch', branch_id)
        if branch is None:
            raise NotFound('分支不存在')
        if branch.name == 'main':
            raise Conflict('不允许删除默认分支 main')
        if bool(branch.is_locked):
            raise Conflict('分支已锁定，无法删除')
        ds = repository.get('Dataset', branch.dataset_id)
        if ds is None:
            raise NotFound('Dataset 不存在')
        from .job_deletion import touch_project_scope
        touch_project_scope(transaction_data, project_id=ds.project_id)
        versions = repository.all(
            'DatasetVersion', (DataFilter('branch_id', 'eq', branch_id),),
            ordering=(DataSort('created_at'), DataSort('id')),
        )
        version_ids = tuple(version.id for version in versions)
        for offset in range(0, len(version_ids), 200):
            batch = version_ids[offset:offset + 200]
            tags = repository.top(
                'DatasetTag', (DataFilter('version_id', 'in', batch),),
                ordering=(DataSort('created_at'), DataSort('id')), limit=5,
            )
            if tags:
                raise Conflict(
                    '分支上的版本被标签引用，无法删除。涉及标签: '
                    + ', '.join(tag.name for tag in tags[:5])
                )
            other_branches = repository.top(
                'DatasetBranch', (
                    DataFilter('dataset_id', 'eq', branch.dataset_id),
                    DataFilter('parent_version_id', 'in', batch),
                ), limit=5,
            )
            other_branches = tuple(item for item in other_branches if item.id != branch.id)
            if other_branches:
                raise Conflict(
                    '分支上的版本被其它分支引用为 parent，无法删除。涉及分支: '
                    + ', '.join(item.name for item in other_branches[:5])
                )
        if version_ids:
            for job in repository.jobs_for_project(ds.project_id):
                if job.state not in JobState.TERMINAL and set(version_ids).intersection(
                    job.dataset_version_ids,
                ):
                    raise Conflict(f'分支上的版本被活跃任务 {job.id} 引用，无法删除')
        released_blob_hashes = _release_external_blob_references(repository, version_ids)
        for version in versions:
            repository.delete(version)
        repository.delete(branch)
    _enqueue_external_import_gc(released_blob_hashes)
    audit_metadata_change(actor, ds.project_id, ds.id, 'branch.delete', branch_id)
    return {'deleted': True, 'branch_id': _C.to_uuid_str(branch_id)}


def delete_branch(actor: ActorContext, branch_id: str, *, approval_token: str = '') -> dict:
    """删除指定分支。

    - 不允许删除默认分支（main）；
    - 不允许删除已锁定（is_locked=True）的分支；
    - 需要项目管理员权限；
    - 需要通过审批门控（与 delete_dataset_version 一致）；
    - 删除前检查版本是否被 tag 引用、被其它分支的 parent_version_id 指向、
      被活跃任务引用（H10 修复）；
    - 删除该分支上的所有 DatasetVersion；
    - 最后删除分支本身。

    返回 {deleted: True, branch_id: ...}。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    branch = _repository().get('DatasetBranch', branch_id)
    if branch is None:
        raise NotFound('分支不存在')

    ds = _require_dataset_access(actor, branch.dataset_id)
    _require_project_admin(actor, ds.project_id)

    if branch.name == 'main':
        raise Conflict('不允许删除默认分支 main')
    if bool(branch.is_locked):
        raise Conflict('分支已锁定，无法删除')

    # 删除分支与删除数据集、删除版本走同一道审批门控
    outcome, payload = _gate_decision(
        operation='training.delete.dataset_branch',
        resource_id=str(branch_id),
        requester_user_id=actor.user_id,
        reason=f'删除分支 {branch.name}',
        token=approval_token or f'delete-branch:{branch_id}',
        ctx={'branch_id': str(branch_id), 'dataset_id': _C.to_uuid_str(branch.dataset_id), 'resource_name': branch.name,
             'project_id': _C.to_uuid_str(ds.project_id)},
    )
    if outcome != 'approved':
        return payload

    return _delete_branch_approved(actor, branch_id)


def lock_branch(actor: ActorContext, branch_id: str, locked: bool = True) -> dict:
    """切换分支的锁定状态。

    需要项目管理员权限（锁定/解锁会影响其他成员的工作流）。
    设置 is_locked = locked；返回更新后的分支字典。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    branch = _repository().get('DatasetBranch', branch_id)
    if branch is None:
        raise NotFound('分支不存在')
    ds = _require_dataset_access(actor, branch.dataset_id)
    _require_project_admin(actor, ds.project_id)
    if branch.is_locked != locked:
        branch = _repository().update(branch, {'is_locked': bool(locked)})
        audit_metadata_change(actor, ds.project_id, ds.id, 'branch.lock' if locked else 'branch.unlock', branch.id)
    return _branch_to_dict(branch)


def list_tags(actor: ActorContext, dataset_id: str) -> Iterable:
    """列出指定 Dataset 的所有标签，按创建时间倒序返回 QuerySet。"""
    _require_dataset_access(actor, dataset_id)
    return _repository().all(
        'DatasetTag', (DataFilter('dataset_id', 'eq', dataset_id),),
        ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
    )


def create_tag(
    actor: ActorContext,
    dataset_id: str,
    version_id: str,
    name: str,
    message: str = '',
    is_locked: bool = False,
) -> dict:
    """为 Dataset 的某个版本创建标签。

    - 校验 version_id 存在且属于该 Dataset；
    - 校验标签名称在该 Dataset 内唯一；
    - 返回新建标签的字典表示。
    """
    ds = _require_dataset_access(actor, dataset_id)
    norm_name = (name or '').strip()
    if not norm_name:
        raise ValidationError('标签名称不能为空')
    if len(norm_name) > 100:
        raise ValidationError('标签名称长度不能超过 100')

    version = _repository().get('DatasetVersion', version_id)
    if version is None or version.dataset_id != dataset_id:
        raise NotFound('Dataset 版本不存在或不属于该 Dataset')
    try:
        tag = _repository().create('DatasetTag', {
            'dataset_id': dataset_id, 'version_id': version_id, 'name': norm_name,
            'message': message or '', 'is_locked': bool(is_locked),
            'created_by_id': actor.user_id,
        }, write_key=stable_key('dataset-tag', dataset_id, norm_name))
        if not tag.created:
            raise Conflict(f'标签名称已存在: {norm_name}')
    except PluginConflictError as exc:
        raise Conflict(f'标签名称已存在: {norm_name}') from exc

    audit_metadata_change(actor, ds.project_id, dataset_id, 'tag.create', tag.id)
    return _tag_to_dict(tag)


def _delete_tag_approved(actor: ActorContext, tag_id: str) -> dict:
    """审批通过后执行标签删除，事务内复核锁定状态。"""
    with _data().transaction() as transaction_data:
        repository = _repository(transaction_data)
        tag = repository.get('DatasetTag', tag_id)
        if tag is None:
            raise NotFound('标签不存在')
        if bool(tag.is_locked):
            raise Conflict('标签已锁定，无法删除')
        ds = repository.get('Dataset', tag.dataset_id)
        if ds is None:
            raise NotFound('Dataset 不存在')
        repository.delete(tag)
    audit_metadata_change(actor, ds.project_id, ds.id, 'tag.delete', tag_id)
    return {'deleted': True, 'tag_id': _C.to_uuid_str(tag_id)}


def delete_tag(actor: ActorContext, tag_id: str, *, approval_token: str = '') -> dict:
    """删除指定标签。

    - 不允许删除已锁定（is_locked=True）的标签；
    - 需要项目管理员权限；
    - 需要通过审批门控（与 delete_dataset_version 一致）；
    - 返回 {deleted: True, tag_id: ...}。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    tag = _repository().get('DatasetTag', tag_id)
    if tag is None:
        raise NotFound('标签不存在')
    ds = _require_dataset_access(actor, tag.dataset_id)
    _require_project_admin(actor, ds.project_id)

    if bool(tag.is_locked):
        raise Conflict('标签已锁定，无法删除')

    # 删除标签同样需要审批门控
    outcome, payload = _gate_decision(
        operation='training.delete.dataset_tag',
        resource_id=str(tag_id),
        requester_user_id=actor.user_id,
        reason=f'删除标签 {tag.name}',
        token=approval_token or f'delete-tag:{tag_id}',
        ctx={'tag_id': str(tag_id), 'dataset_id': _C.to_uuid_str(tag.dataset_id), 'resource_name': tag.name,
             'project_id': _C.to_uuid_str(ds.project_id)},
    )
    if outcome != 'approved':
        return payload

    return _delete_tag_approved(actor, tag_id)


def merge_branch(
    actor: ActorContext,
    dataset_id: str,
    source_branch_id: str,
    target_branch_id: str,
    version: str,
    allow_conflicts: bool = False,
) -> dict:
    """将源分支合并到目标分支，在目标分支上产生一个新的 DatasetVersion。

    采用 2-way merge（source overwrites target on conflict）。
    当 allow_conflicts=False 时，检测到源与目标对同一文件有不同修改会拒绝合并。

    合并策略：
    - 以目标分支 head 版本的文件集合为基底；
    - 源分支中「新增」的文件加入合并集；
    - 源分支中「修改」的文件以源版本为准；
    - 源分支中「删除」的文件从合并集中移除；
    - 仅在目标分支中存在的文件保持不变。

    约束：
    - 目标分支不能处于锁定状态；
    - 两个分支必须属于同一 Dataset；
    - 合并产生的新版本号由调用方提供。

    返回摘要：{merged_version_id, files_added, files_removed, files_modified}。
    """
    ds = _require_dataset_access(actor, dataset_id)
    norm_version = (version or '').strip()
    if not norm_version:
        raise ValidationError('version 不能为空')

    try:
        with _data().transaction() as transaction_data:
            repository = _repository(transaction_data)
            from .job_deletion import touch_project_scope
            touch_project_scope(transaction_data, project_id=ds.project_id)
            source_branch = repository.get('DatasetBranch', source_branch_id)
            if source_branch is None or source_branch.dataset_id != dataset_id:
                raise NotFound('源分支不存在或不属于该 Dataset')
            target_branch = repository.get('DatasetBranch', target_branch_id)
            if target_branch is None or target_branch.dataset_id != dataset_id:
                raise NotFound('目标分支不存在或不属于该 Dataset')
            if source_branch.id == target_branch.id:
                raise ValidationError('源分支与目标分支相同')
            if target_branch.is_locked:
                raise Conflict('目标分支已锁定，无法合并')
            source_head_id = source_branch.head_version_id or ''
            target_head_id = target_branch.head_version_id or ''
            if not source_head_id:
                raise ValidationError('源分支无 head 版本，无法合并')
            if not target_head_id:
                raise ValidationError('目标分支无 head 版本，无法合并')
            target_files = {item.path: item for item in repository.files(target_head_id)}
            source_files = {item.path: item for item in repository.files(source_head_id)}
            target_paths = set(target_files)
            source_paths = set(source_files)
            added_paths = source_paths - target_paths
            removed_paths = target_paths - source_paths
            modified_paths = {
                path for path in source_paths.intersection(target_paths)
                if (
                    source_files[path].blob_hash != target_files[path].blob_hash
                    or source_files[path].size_bytes != target_files[path].size_bytes
                )
            }

            if not allow_conflicts and modified_paths:
                conflict_list = sorted(modified_paths)[:10]
                raise Conflict(
                    f'检测到 {len(modified_paths)} 个文件冲突（源分支和目标分支均有修改），'
                    f"冲突文件: {', '.join(conflict_list)}"
                    f"{'...' if len(modified_paths) > 10 else ''}。"
                    f'设置 allow_conflicts=true 可强制合并（冲突文件以源分支为准）。'
                )
            merged_files = dict(source_files)

            merge_hasher = hashlib.sha256()
            total_size = 0
            for path in sorted(merged_files):
                item = merged_files[path]
                merge_hasher.update(path.encode('utf-8'))
                merge_hasher.update(b'\0')
                merge_hasher.update(str(item.size_bytes).encode('ascii'))
                merge_hasher.update(b'\0')
                merge_hasher.update(item.blob_hash.encode('ascii'))
                merge_hasher.update(b'\n')
                total_size += item.size_bytes
            merged_version = repository.create('DatasetVersion', {
                'dataset_id': dataset_id, 'project_id': ds.project_id,
                'version': norm_version, 'content_hash': merge_hasher.hexdigest(),
                'manifest_object_key': '', 'total_size_bytes': total_size,
                'source_uri': None, 'created_by_id': actor.user_id,
                'branch_id': target_branch_id, 'parent_version_id': target_head_id,
            }, write_key=stable_key('dataset-version', dataset_id, norm_version))
            if not merged_version.created:
                raise Conflict('合并版本号或 content_hash 已存在')
            repository.copy_files(merged_version.id, merged_files.values())
            repository.update(target_branch, {'head_version_id': merged_version.id})
            repository.emit_event(
                event_type='training.dataset.version.merged',
                aggregate_id=merged_version.id, project_id=ds.project_id,
                generation=merged_version.id, payload={
                    'dataset_id': dataset_id, 'merged_version_id': merged_version.id,
                    'source_branch_id': source_branch_id,
                    'target_branch_id': target_branch_id,
                    'source_head_version_id': source_head_id,
                    'target_head_version_id': target_head_id,
                    'project_id': ds.project_id, 'created_by_id': actor.user_id,
                    'files_added': len(added_paths), 'files_removed': len(removed_paths),
                    'files_modified': len(modified_paths),
                },
            )
    except PluginConflictError as exc:
        raise Conflict('合并版本号或 content_hash 已存在') from exc

    return {
        'merged_version_id': _C.to_uuid_str(merged_version.id),
        'files_added': len(added_paths),
        'files_removed': len(removed_paths),
        'files_modified': len(modified_paths),
    }


def _json_object(value: object) -> dict:
    """将值解析为 JSON 对象：字典直接返回，字符串尝试解析，非法时返回空字典。"""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _validated_sample_count(value: object) -> Optional[int]:
    """校验样本数：仅接受非负整数（排除 bool），非法时返回 None。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _sample_counts_for_versions(
    repository: DatasetRepository,
    version_ids: tuple[str, ...],
    *,
    file_counts: Optional[dict[str, int]] = None,
) -> dict[str, int]:
    """读取版本的可证明样本数，不把文件数或切片数当作样本数。

    已完成画像可以提供结构化数据的真实样本数；没有画像时，图片文件索引
    是当前唯一可从 DatasetFile 直接证明的样本语义。其他文件类型返回空值，
    由前端显示“未统计”。所有查询都限定在传入的版本 ID 集合内。
    """
    normalized_ids = tuple(dict.fromkeys(str(value) for value in version_ids if value))
    if not normalized_ids:
        return {}

    if len(normalized_ids) > 200:
        return {key: count for offset in range(0, len(normalized_ids), 200)
                for key, count in _sample_counts_for_versions(
                    repository, normalized_ids[offset:offset + 200], file_counts=file_counts).items()}
    counts: dict[str, int] = {}
    # DatasetRepository 只维护数据集/版本等主领域模型的字段映射；画像属于
    # 治理子域，使用显式字段查询避免把它伪装成主仓储模型，也避免读取无关字段。
    profiles = _all_selected_rows(
        'DatasetProfile',
        (
            DataFilter('dataset_version_id', 'in', normalized_ids),
            DataFilter('status', 'eq', 'completed'),
        ),
        ('id', 'dataset_version_id', 'summary_json', 'created_at'),
        ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
    )
    for profile in profiles:
        version_id = str(profile['dataset_version_id'])
        if version_id in counts:
            continue
        summary = _json_object(profile.get('summary_json'))
        if 'sample_count' not in summary:
            continue
        sample_count = _validated_sample_count(summary.get('sample_count'))
        if sample_count is not None:
            counts[version_id] = sample_count

    if file_counts is not None:
        file_counts.update(_dataset_file_counts(normalized_ids))
    # 混合格式的目录可能只有预览图片，不能把预览图当作训练样本。
    # 无已完成画像时仅在非软链接文件均为图片时才有可证明的样本数。
    remaining_ids = tuple(version_id for version_id in normalized_ids if version_id not in counts)
    if remaining_ids:
        image_counts = _dataset_file_counts(remaining_ids, images_only=True)
        real_counts = _dataset_file_counts(remaining_ids, non_symlinks=True)
        for version_id, image_count in image_counts.items():
            if image_count > 0 and image_count == real_counts.get(version_id):
                counts[version_id] = image_count
    return counts


def get_dataset_detail(actor: ActorContext, dataset_id: str) -> dict:
    """返回数据集的综合详情。

    包括：基本信息、默认分支（main）、分支数、版本数、标签数、
    总体量（所有版本 total_size_bytes 之和）、最近 5 个版本、全部标签。

    概览统计字段（P09 数据集详情概览卡）：
    - latest_version_id / latest_version_number：最新版本（默认分支 head 优先，
      否则按 created_at 倒序取最新）
    - latest_file_count：最新版本已索引文件数（point 查询 total，不拉全量行）
    - latest_created_at / latest_created_by_name：最新版本创建时间与创建者显示名
    """
    ds = _require_dataset_access(actor, dataset_id)
    repository = _repository()
    filters = (DataFilter('dataset_id', 'eq', dataset_id),)
    branches = repository.all(
        'DatasetBranch', filters,
        ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
    )
    versions = repository.all(
        'DatasetVersion', filters,
        ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
    )
    tags = repository.all(
        'DatasetTag', filters,
        ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
    )
    default_branch = next((item for item in branches if item.name == 'main'), None)
    total_size = sum(version.total_size_bytes for version in versions)
    latest_version = None
    if default_branch is not None and default_branch.head_version_id:
        latest_version = next(
            (version for version in versions
             if str(version.id) == str(default_branch.head_version_id)),
            None,
        )
    if latest_version is None and versions:
        latest_version = versions[0]
    version_ids = tuple(dict.fromkeys(
        [str(version.id) for version in versions[:5]]
        + ([str(latest_version.id)] if latest_version is not None else []),
    ))
    sample_counts = _sample_counts_for_versions(repository, version_ids)
    latest_file_count = 0
    latest_sample_count = None
    latest_created_at = None
    latest_created_by_name = ''
    if latest_version is not None:
        latest_file_count = repository.count(
            'DatasetFile',
            (DataFilter('version_id', 'eq', str(latest_version.id)),),
        )
        latest_created_at = (
            latest_version.created_at.isoformat() if latest_version.created_at else None
        )
        latest_created_by_name = _C.user_display_name(latest_version.created_by_id)
        latest_sample_count = sample_counts.get(str(latest_version.id))
    recent_versions = [
        replace(
            _C.dataset_version_to_dto(version),
            sample_count=sample_counts.get(str(version.id)),
            # 内嵌版本同样要给出文件数：留 0 会让 API 消费者以为该版本没有
            # 文件，而顶层 latest_file_count 又是对的，形成自相矛盾。
            file_count=repository.count(
                'DatasetFile', (DataFilter('version_id', 'eq', str(version.id)),),
            ),
        )
        for version in versions[:5]
    ]
    tags_list = [_tag_to_dict(tag) for tag in tags]

    return {
        'id': _C.to_uuid_str(ds.id),
        'project_id': _C.to_uuid_str(ds.project_id),
        'name': ds.name,
        'archived': bool(ds.archived),
        'created_at': ds.created_at,
        'default_branch': _branch_to_dict(default_branch) if default_branch else None,
        'counts': {
            'branches': len(branches),
            'versions': len(versions),
            'tags': len(tags),
        },
        'total_size_bytes': total_size,
        'latest_version_id': str(latest_version.id) if latest_version is not None else '',
        'latest_version_number': str(latest_version.version) if latest_version is not None else '',
        'latest_file_count': latest_file_count,
        'latest_sample_count': latest_sample_count,
        'latest_created_at': latest_created_at,
        'latest_created_by_name': latest_created_by_name,
        'recent_versions': recent_versions,
        'tags': tags_list,
    }


_REVISION_SHA_RE = re.compile(r'[0-9a-f]{64}')
_REVISION_PREFIX_RE = re.compile(r'[0-9a-f]{7,63}')


def derive_revision_label(content_hash: str) -> str:
    """由内容哈希派生默认版本显示标签。

    数据集版本的可复现标识是内容哈希，用户不必再手填 ``v1``、``v2`` 这类与内容
    无关的序号。默认标签取哈希前 12 位，需要可读名时用分支或标签引用。

    Args:
        content_hash: 64 位内容哈希。

    Returns:
        12 位短哈希；输入非法时返回空串。
    """
    value = str(content_hash or '').strip().lower()
    return value[:12] if _REVISION_SHA_RE.fullmatch(value) else ''


def resolve_revision(
    actor: ActorContext,
    dataset_id: str,
    revision: str,
) -> DatasetVersionDTO:
    """把 revision 解析为具体数据集版本。

    解析顺序与 HuggingFace 一致：完整内容哈希 → 唯一哈希前缀 → 标签名 →
    分支头 → 历史版本号字符串。前缀命中多条时拒绝而不是任选其一；旧版本号
    作为最后兜底，保证导入前的数据仍然可访问。

    Args:
        actor: 调用身份。
        dataset_id: 数据集 ID。
        revision: 完整哈希、哈希前缀、标签名、分支名或历史版本号。

    Returns:
        解析到的版本。

    Raises:
        ValidationError: revision 为空或前缀歧义。
        NotFound: 无法解析。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    value = str(revision or '').strip()
    if not value:
        raise ValidationError('revision 不能为空')
    dataset = _repository().get('Dataset', dataset_id)
    if dataset is None:
        raise NotFound('数据集不存在')
    project_id = dataset.project_id
    _require_project(actor, project_id)
    lowered = value.lower()
    versions = tuple(_repository().all(
        'DatasetVersion', (DataFilter('dataset_id', 'eq', dataset_id),),
        ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
    ))
    by_hash = {str(row.content_hash or '').lower(): row for row in versions}
    if _REVISION_SHA_RE.fullmatch(lowered):
        match = by_hash.get(lowered)
        if match is None:
            raise NotFound('该 revision 不存在')
        return _C.dataset_version_to_dto(match)
    if _REVISION_PREFIX_RE.fullmatch(lowered):
        matches = [row for digest, row in by_hash.items() if digest.startswith(lowered)]
        if len(matches) == 1:
            return _C.dataset_version_to_dto(matches[0])
        if len(matches) > 1:
            raise ValidationError('revision 前缀存在歧义，请提供更长的哈希')
    tags = _repository().all(
        'DatasetTag', (DataFilter('dataset_id', 'eq', dataset_id),),
        ordering=(DataSort('created_at'), DataSort('id')),
    )
    for tag in tags:
        if str(tag.name or '') == value:
            version = _repository().get('DatasetVersion', str(tag.version_id or ''))
            if version is None:
                raise NotFound('标签指向的版本不存在')
            return _C.dataset_version_to_dto(version)
    branches = _repository().all(
        'DatasetBranch', (DataFilter('dataset_id', 'eq', dataset_id),),
        ordering=(DataSort('created_at'), DataSort('id')),
    )
    for branch in branches:
        if str(branch.name or '') == value:
            head = str(branch.head_version_id or '')
            version = _repository().get('DatasetVersion', head) if head else None
            if version is None:
                raise NotFound('分支尚无可用版本')
            return _C.dataset_version_to_dto(version)
    for row in versions:
        if str(row.version or '') == value:
            return _C.dataset_version_to_dto(row)
    raise NotFound('无法解析该 revision')


__all__ = (
    'list_dataset_version_page',
    'create_dataset',
    'reserve_dataset',
    'create_dataset_version',
    'list_datasets',
    'list_dataset_summaries',
    'list_dataset_versions',
    'prepare_upload',
    'git_push_status',
    'prepare_directory_upload',
    'prepare_directory_file_upload',
    'prepare_directory_files_upload',
    'complete_directory_upload',
    'commit_upload',
    'resolve_version',
    'delete_dataset',
    'delete_dataset_version',
    'replay_approved_delete',
    'DATASET_INDEX_TASK_TYPE',
    'dataset_index_handler',
    '_index_version_files',
    'list_version_tree',
    'get_version_file',
    'diff_versions',
    'diff_blob',
    'list_branches',
    'create_branch',
    'delete_branch',
    'lock_branch',
    'list_tags',
    'create_tag',
    'delete_tag',
    'merge_branch',
    'get_dataset_detail',
    'user_display_name',
    'user_display_names',
    'resolve_revision',
    'derive_revision_label',
)
