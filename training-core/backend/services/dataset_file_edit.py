"""编辑既有普通 UTF-8 文件时追加不可变数据集版本。"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from pathlib import PurePosixPath

from src.plugin_sdk.data import CreateRecord, DataFilter, DataSort, RecordKey, UpdateRecord

from ..dtos import ActorContext, DatasetVersionDTO
from ..exceptions import Conflict, IDORError, NotFound, UpstreamUnavailable, ValidationError
from ..repositories.datasets import stable_key
from . import dataset as ds

_MAX_TEXT_BYTES = 1024 * 1024
_MAX_MANIFEST_BYTES = 20 * 1024 * 1024
_MAX_EDIT_TREE_FILES = 20_000
_TEXT_SUFFIXES = frozenset({
    '.txt', '.yaml', '.yml', '.json', '.jsonl', '.ndjson', '.md', '.markdown', '.rst',
    '.csv', '.tsv', '.toml', '.ini', '.cfg', '.conf', '.xml', '.html', '.htm',
    '.py', '.js', '.ts', '.sh', '.css', '.sql', '.log', '.properties',
})
_TEXT_BASENAMES = frozenset({'readme', 'license', 'copying', '.gitignore', '.gitattributes'})
_HASH = re.compile(r'^[a-f0-9]{64}$')


def _safe_path(path: str) -> str:
    """校验路径已是规范相对路径并返回归一化结果。"""
    normalized = ds._normalize_dataset_upload_path(path)
    if normalized != path:
        raise ValidationError('文件路径必须是原始规范相对路径')
    return normalized


def _text_bytes(content: str) -> bytes:
    """校验内容为可编辑的 UTF-8 普通文本并返回其字节表示。"""
    if not isinstance(content, str):
        raise ValidationError('内容必须为 UTF-8 文本')
    try:
        encoded = content.encode('utf-8', errors='strict')
    except UnicodeError as exc:
        raise ValidationError('内容必须为 UTF-8 文本') from exc
    if len(encoded) > _MAX_TEXT_BYTES:
        raise ValidationError('文本编辑文件最大为 1 MiB')
    if any((ord(char) < 32 and char not in '\t\r\n') or 127 <= ord(char) < 160 for char in content):
        raise ValidationError('文件包含二进制或不支持的控制字符')
    return encoded


def _validate_head(repository, dataset_id: str, version_id: str, branch_id: str):
    """校验目标版本仍是分支头（或未选分支时为最新主线版本）。"""
    dataset = repository.get('Dataset', dataset_id)
    version = repository.get('DatasetVersion', version_id)
    if dataset is None or version is None or version.dataset_id != dataset_id or version.project_id != dataset.project_id:
        raise NotFound('数据集版本不存在')
    if dataset.archived:
        raise Conflict('已归档数据集不能编辑')
    if branch_id:
        branch = repository.get('DatasetBranch', branch_id)
        if branch is None or branch.dataset_id != dataset_id:
            raise NotFound('数据集分支不存在')
        if branch.is_locked:
            raise Conflict('分支已锁定')
        if str(branch.head_version_id or '') != version_id:
            raise Conflict('分支已有更新，请刷新后编辑最新版本')
    else:
        if repository.first('DatasetBranch', (DataFilter('dataset_id', 'eq', dataset_id),)):
            raise ValidationError('请选择目标分支')
        head = repository.first('DatasetVersion', (DataFilter('dataset_id', 'eq', dataset_id),),
                                ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')))
        if head is None or head.id != version_id:
            raise Conflict('数据集已有更新，请刷新后编辑最新版本')
    return dataset, version


def _read_storage(storage, key: str, maximum: int) -> bytes:
    """从对象存储读取内容并强制大小上限。"""
    try:
        payload = storage.read(key, max_bytes=maximum)
    except Exception as exc:
        raise UpstreamUnavailable('文件内容暂不可读取或超过编辑限制') from exc
    if not isinstance(payload, bytes) or len(payload) > maximum:
        raise ValidationError('文件内容类型无效或超过编辑限制')
    return payload


def _tree_digest(entries, *, external: bool = False) -> str:
    """对文件树条目计算内容哈希，外部树按路径排序后摘要。"""
    digest = hashlib.sha256()
    for entry in entries:
        digest.update(entry['path'].encode('utf-8'))
        digest.update(b'\0')
        first = entry['blob_hash'] if external else str(entry['size_bytes'])
        second = str(entry['size_bytes']) if external else entry['blob_hash']
        digest.update(first.encode('ascii'))
        digest.update(b'\0')
        digest.update(second.encode('ascii'))
        digest.update(b'\n')
    return digest.hexdigest()


def _verified_source_tree(storage, repository, version) -> list[dict]:
    """对照不可变清单证明整棵文件树完整，而非仅部分文件索引。

    合并版本的空清单按其完整树做内容寻址；清单缺失或损坏时拒绝
    在线编辑。返回的每个条目含路径、blob 哈希、大小与 CAS 对象键。

    Args:
        storage: SDK 对象存储客户端。
        repository: 数据集仓储。
        version: 待复制的数据集版本记录。

    Returns:
        已验证的文件条目字典列表。

    Raises:
        Conflict: 清单缺失、损坏或与版本不匹配。
        ValidationError: 文件数或类型超出在线编辑限制。
        UpstreamUnavailable: 存储读取失败。
    """
    key = ds._storage_relative_key(version.manifest_object_key)
    external = key == f'manifests/external/{version.content_hash}.json'
    directory = key.startswith(f'upload-manifests/{version.project_id}/{version.dataset_id}/') and key.endswith('/dataset-manifest.json')
    if not (directory or external):
        # worker 截断索引的归档无法安全复制。
        # 空清单的合并版本由完整树做内容寻址。
        if key:
            raise Conflict('此版本没有可验证的完整文件清单，不能安全在线编辑')
        manifest_files = None
    else:
        raw = _read_storage(storage, key, _MAX_MANIFEST_BYTES)
        try:
            manifest = json.loads(raw.decode('utf-8'))
        except (ValueError, UnicodeError) as exc:
            raise Conflict('版本文件清单损坏') from exc
        if not isinstance(manifest, dict):
            raise Conflict('版本文件清单损坏')
        if directory:
            trusted_key = f'upload-manifests/{version.project_id}/{version.dataset_id}/{hashlib.sha256(raw).hexdigest()}/dataset-manifest.json'
            if (key != trusted_key or manifest.get('format') != 'tenon.training.dataset.v1'
                    or str(manifest.get('project_id')) != version.project_id
                    or str(manifest.get('dataset_id')) != version.dataset_id
                    or manifest.get('version') != version.version):
                raise Conflict('文件清单与数据集版本不匹配')
        elif manifest.get('format') != 'tenon.training.external-tree.v1':
            raise Conflict('外部文件清单格式无效')
        if (manifest.get('content_hash') != version.content_hash
                or manifest.get('total_size_bytes') != version.total_size_bytes):
            raise Conflict('文件清单与数据集版本不匹配')
        manifest_files = manifest.get('files')
        if not isinstance(manifest_files, list) or not manifest_files:
            raise Conflict('当前版本没有完整可编辑文件索引')
        if len(manifest_files) > _MAX_EDIT_TREE_FILES:
            raise ValidationError('文件数超出在线编辑限制，请使用完整数据上传')

    filters = (DataFilter('version_id', 'eq', version.id),)
    if repository.count('DatasetFile', filters) > _MAX_EDIT_TREE_FILES:
        raise ValidationError('文件数超出在线编辑限制，请使用完整数据上传')
    indexed = repository.all('DatasetFile', filters,
                             ordering=(DataSort('path'), DataSort('id')), maximum=_MAX_EDIT_TREE_FILES + 1)
    if not indexed or len(indexed) > _MAX_EDIT_TREE_FILES:
        raise Conflict('当前版本没有完整可编辑文件索引或文件数超出在线编辑限制')
    rows = {}
    for row in indexed:
        path = _safe_path(row.path)
        if row.is_symlink or not _HASH.fullmatch(row.blob_hash or '') or row.size_bytes < 0 or path in rows:
            raise Conflict('版本包含无法安全复用的链接、重复路径或未索引内容')
        rows[path] = {'path': path, 'blob_hash': row.blob_hash, 'size_bytes': row.size_bytes,
                      'mime_type': row.mime_type or '', 'object_key': ds._cas_object_key(row.blob_hash)}
    if manifest_files is None:
        entries = list(rows.values())
        if _tree_digest(entries) != version.content_hash:
            raise Conflict('当前版本的文件索引未能证明完整性，不能在线编辑')
    else:
        entries = []
        seen = set()
        for manifest_entry in manifest_files:
            if not isinstance(manifest_entry, dict):
                raise Conflict('版本文件清单损坏')
            path = manifest_entry.get('path')
            entry = rows.get(path) if isinstance(path, str) else None
            if (entry is None or path in seen or manifest_entry.get('blob_hash') != entry['blob_hash']
                    or manifest_entry.get('size_bytes') != entry['size_bytes']):
                raise Conflict('文件索引尚不完整，请稍后重试')
            object_key = manifest_entry.get('object_key')
            if object_key is not None and ds._storage_relative_key(str(object_key)) != entry['object_key']:
                raise Conflict('版本含未物化到 CAS 的文件，不能安全在线编辑')
            seen.add(path)
            entries.append(entry)
        if len(entries) != len(rows):
            raise Conflict('文件索引与完整清单不一致')
        digest_entries = sorted(entries, key=lambda item: item['path']) if external else entries
        if _tree_digest(digest_entries, external=external) != version.content_hash:
            raise Conflict('文件树内容哈希不匹配')
    if sum(entry['size_bytes'] for entry in entries) != version.total_size_bytes:
        raise Conflict('文件树总大小与版本不一致')
    return entries


def edit_dataset_file(
    actor: ActorContext, *, dataset_id: str, version_id: str, branch_id: str,
    path: str, content: str, version: str,
) -> DatasetVersionDTO:
    """把单个文件的编辑写入新的、独立索引的不可变数据集版本。

    流程：校验项目权限与分支头 → 证明源版本文件树完整 → 校验新内容为
    UTF-8 文本且有变化 → 写入 CAS → 同步落库文件行与引用计数 →
    创建新版本与审计。

    Args:
        actor: 调用身份，须为项目开发者及以上角色。
        dataset_id: 数据集 ID。
        version_id: 编辑基线版本 ID。
        branch_id: 目标分支 ID，空表示主线引导。
        path: 相对文件路径。
        content: 新的文件内容（UTF-8 文本）。
        version: 新版本名称。

    Returns:
        新版本的 DTO。

    Raises:
        IDORError: 未授权或非项目成员。
        NotFound: 数据集、版本、分支或文件不存在。
        Conflict: 分支头移动、CAS 校验失败或内容无变化。
        ValidationError: 路径、内容或版本名非法。
        UpstreamUnavailable: 存储暂不可用。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    repository = ds._repository()
    dataset = repository.get('Dataset', dataset_id)
    if dataset is None:
        raise NotFound('数据集版本不存在')
    project = ds._require_project(actor, dataset.project_id)
    if not actor.is_superuser and project.owner_user_id != actor.user_id:
        member = ds.ProjectManagementRepository(ds._data()).member(dataset.project_id, actor.user_id)
        if member is None or member.role not in {ds.ProjectRole.OWNER, ds.ProjectRole.ADMIN, ds.ProjectRole.DEVELOPER}:
            raise IDORError('需要项目开发者权限')
    dataset, old_version = _validate_head(repository, dataset_id, version_id, branch_id)
    path = _safe_path(path)
    if PurePosixPath(path).suffix.lower() not in _TEXT_SUFFIXES and PurePosixPath(path).name.lower() not in _TEXT_BASENAMES:
        raise ValidationError('仅支持已知扩展名的普通文本文件')
    new_data = _text_bytes(content)
    new_hash = hashlib.sha256(new_data).hexdigest()
    version = str(version or '').strip()
    if not version or len(version) > 100:
        raise ValidationError('新版本名称不能为空且不超过 100 字符')
    plugin = ds._resolve_storage_plugin()
    if plugin is None:
        raise UpstreamUnavailable('文件存储暂不可用')
    storage = ds._sdk_storage(plugin)
    entries = _verified_source_tree(storage, ds._repository(), old_version)
    target = next((entry for entry in entries if entry['path'] == path), None)
    if target is None:
        raise NotFound('文件不存在')
    if target['size_bytes'] > _MAX_TEXT_BYTES:
        raise ValidationError('文本编辑文件最大为 1 MiB')
    old_data = _read_storage(storage, target['object_key'], _MAX_TEXT_BYTES)
    if len(old_data) != target['size_bytes'] or hashlib.sha256(old_data).hexdigest() != target['blob_hash']:
        raise Conflict('源文件内容与版本哈希不匹配')
    try:
        _text_bytes(old_data.decode('utf-8', errors='strict'))
    except UnicodeError as exc:
        raise ValidationError('源文件不是 UTF-8 文本') from exc
    if new_hash == target['blob_hash']:
        raise Conflict('文件内容未发生变化，未创建新版本')

    ds._assert_storage_quota(actor, project_id=dataset.project_id, incoming_bytes=len(new_data), incoming_inodes=1)
    new_key = ds._cas_object_key(new_hash)
    try:
        existing = storage.head(new_key)
        if existing is None:
            storage.write(new_key, new_data, content_type='application/octet-stream')
        else:
            # CAS 键不可变，绝不覆盖已存在对象。
            if ds._metadata_size_value(existing) != len(new_data):
                raise Conflict('CAS 对象大小不匹配')
        if hashlib.sha256(_read_storage(storage, new_key, _MAX_TEXT_BYTES)).hexdigest() != new_hash:
            raise Conflict('CAS 内容校验失败')
    except (ValidationError, Conflict, UpstreamUnavailable):
        raise
    except Exception as exc:
        raise UpstreamUnavailable('文件保存失败，请稍后重试') from exc

    target.update(blob_hash=new_hash, size_bytes=len(new_data), object_key=new_key)
    manifest = ds._write_directory_manifest(plugin, project_id=dataset.project_id, dataset_id=dataset_id,
                                            version=version, expected_session=f'edit-{uuid.uuid4()}', manifest_files=entries)
    # 文件行与引用计数随版本和分支同步提交。
    bootstrap_main = not branch_id
    effective_branch = branch_id or str(uuid.uuid5(uuid.NAMESPACE_URL, 'training-core:dataset-main:' + dataset_id))

    def before_write(data):
        repository = ds._repository(data)
        if bootstrap_main:
            current = repository.get('Dataset', dataset_id)
            if current is None:
                raise NotFound('数据集不存在')
            repository.update(current, {'archived': current.archived})
        _validate_head(repository, dataset_id, version_id, branch_id)
        if bootstrap_main:
            branch = data.repository('DatasetBranch').create(CreateRecord({
                'dataset_id': dataset_id, 'name': 'main', 'parent_version_id': version_id,
                'head_version_id': version_id, 'is_locked': False, 'created_by_id': actor.user_id,
            }), key=RecordKey(effective_branch), idempotency_key=stable_key('dataset-branch', dataset_id, 'main'), select=('id',))
            if not branch.created:
                raise Conflict('目标数据集已有分支，请刷新后选择最新版本')

    def after_write(data, created):
        hashes = {}
        for start in range(0, len(entries), 200):
            data.repository('DatasetFile').create_many(tuple(
                (stable_key('dataset-file', created.id, entry['path']), CreateRecord({
                    'version_id': created.id, 'path': entry['path'], 'blob_hash': entry['blob_hash'],
                    'size_bytes': entry['size_bytes'], 'mime_type': entry['mime_type'],
                    'is_symlink': False, 'link_target': '',
                })) for entry in entries[start:start + 200]
            ))
        for entry in entries:
            digest = entry['blob_hash']
            size, count = hashes.get(digest, (entry['size_bytes'], 0))
            if size != entry['size_bytes']:
                raise Conflict('相同 CAS 摘要的大小不一致')
            hashes[digest] = (size, count + 1)
        blobs = data.repository('DatasetBlobReference')
        fields = ('size_bytes', 'ref_count', 'last_referenced_at', 'version', 'idempotency_key')
        for digest, (size, count) in sorted(hashes.items()):
            key = RecordKey(digest)
            blob = blobs.get(key=key, select=fields)
            if blob is None:
                blob = blobs.create(CreateRecord({
                    'blob_hash': digest, 'size_bytes': size, 'ref_count': 0,
                }), idempotency_key=f'blob:{digest}', select=fields)
            if int(blob.fields['size_bytes']) != size:
                raise Conflict('相同 CAS 摘要的大小不一致')
            blobs.update(key, UpdateRecord({'ref_count': int(blob.fields['ref_count'] or 0) + count}),
                         expected_version=blob.version, select=fields)

    try:
        result = ds.create_dataset_version(
            actor, dataset_id=dataset_id, version=version, content_hash=manifest['content_hash'],
            manifest_object_key=manifest['manifest_object_key'], total_size_bytes=manifest['total_size_bytes'],
            branch_id=effective_branch, expected_parent_version_id=version_id, before_write=before_write,
            after_write=after_write, index_already_committed=True,
        )
    finally:
        ds._pending_directory_indexes.pop(manifest['manifest_object_key'], None)
    ds.audit_metadata_change(actor, dataset.project_id, dataset_id, 'file.edit', result.id)
    if bootstrap_main:
        ds.audit_metadata_change(actor, dataset.project_id, dataset_id, 'branch.create', effective_branch)
    return result
