"""外部数据集导入：从 HuggingFace / ModelScope 拉取到平台数据集。

流程只有三步，重活都在宿主：

1. 适配器只问文件清单（一次小请求）；
2. ``host_transfer_download`` 在宿主传输线程池内完成分块并行、断点续传、
   指数退避重试与摘要校验——插件沙箱没有线程与套接字，无法自行并行；
3. 复用既有目录上传的 manifest 与版本落库链路，保证导入结果与手工上传
   的数据集在结构上完全一致。

因此插件侧只有一张作业表：进度、重试与分块状态由宿主按目标对象键管理。
"""
from __future__ import annotations

from src.plugin_sdk.optional_member import has_optional_member, read_optional_member
import hashlib
from contextlib import contextmanager
import json
import re
from urllib.parse import quote
from uuid import NAMESPACE_URL, uuid5
from datetime import datetime, timezone

from src.plugin_sdk.data import (
    CreateRecord,
    DataFilter,
    DataQuery,
    DataSort,
    RecordKey,
    UpdateRecord,
)
from src.plugin_sdk.errors import PluginConflictError, PluginNotFoundError

from ..dtos import ActorContext
from ..exceptions import Conflict, IDORError, ImportCancelled, NotFound, UpstreamUnavailable, ValidationError
from ..repositories.datasets import stable_key
from . import dataset as dataset_service
from . import dataset_sources

_IMPORT_FIELDS = (
    'id', 'project_id', 'dataset_id', 'dataset_version_id', 'target_dataset_id', 'target_branch_id', 'source_version_id', 'result_status', 'dataset_name', 'version_label', 'provider', 'repo_id', 'revision',
    'resolved_revision', 'state', 'dismissed', 'card_cancelled', 'superseded_by_id', 'total_files', 'total_bytes', 'processed_files',
    'error_message', 'created_by_id', 'created_at', 'updated_at', 'version',
)
_STATE_QUEUED = 'queued'
_STATE_RUNNING = 'running'
_STATE_COMPLETED = 'completed'
_STATE_FAILED = 'failed'
_STATE_CANCELLED = 'cancelled'
#: 导入作业的 Worker 任务类型；HTTP 只建作业并入队，下载在 worker 内执行。
IMPORT_TASK_TYPE = 'training_core.dataset_import'
_SEGMENT_BYTES = 16 * 1024 * 1024
#: 每次向宿主传输端口提交的文件数。批次越小进度越细，但请求往返越多。
_TRANSFER_BATCH_SIZE = 8
#: 无服务端复制能力时搬运对象的读取粒度。
_CAS_COPY_CHUNK_BYTES = 8 * 1024 * 1024
#: 未推进的作业判定为僵尸的时长。Worker 重启会丢弃内存中的队列条目，
#: 而作业行仍停在 running，此后所有重试都会被「仍在进行」直接短路。
#: 阈值按「单批最坏耗时」留足余量：每批默认 8 个文件、单文件可到数 GiB，
#: 慢速链路上单批超过 15 分钟是可能的，取 1 小时避免把正常下载误判为僵尸。
_STALE_JOB_SECONDS = 3600


def _is_stale_job(fields: dict[str, object]) -> bool:
    """判断排队中或运行中的导入作业是否已停止推进。

    Args:
        fields: 导入作业字段。

    Returns:
        最后更新时间早于阈值时返回 True。
    """
    stamp = fields.get('updated_at') or fields.get('created_at')
    if isinstance(stamp, datetime):
        moment = stamp
    elif isinstance(stamp, str) and stamp:
        try:
            moment = datetime.fromisoformat(stamp)
        except ValueError:
            return False
    else:
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - moment).total_seconds() > _STALE_JOB_SECONDS


def _store(data=None):
    """返回导入作业的声明式仓储。"""
    return (data or dataset_service._data()).repository('DatasetImportJob')


@contextmanager
def _admission_store(project_id: str):
    """在项目删除串行化范围内返回导入作业仓储。"""
    from .job_deletion import touch_project_scope
    with dataset_service._data().transaction() as transaction:
        touch_project_scope(transaction, project_id=str(project_id))
        yield _store(transaction)


def _fields(row) -> dict[str, object]:
    """读取记录字段。

    Args:
        row: 记录对象。

    Returns:
        字段字典。
    """
    return read_optional_member(row, lambda member: member.fields, {}) or {}


def _record_id(row) -> str:
    """读取记录主键。

    Args:
        row: 记录对象。

    Returns:
        主键字符串。
    """
    key = read_optional_member(row, lambda member: member.key, None)
    return str(read_optional_member(key, lambda member: member.id, '') or '')


def _require_member(actor: ActorContext, project_id: str) -> None:
    """校验调用方是项目成员。

    Args:
        actor: 调用身份。
        project_id: 项目 ID。

    Raises:
        IDORError: 未授权或非成员。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    dataset_service._require_project(actor, project_id)


def _plugin():
    """返回当前插件实例。

    Returns:
        插件对象。

    Raises:
        RuntimeError: 插件上下文不可用。
    """
    from .. import _get_plugin

    plugin = _get_plugin()
    if plugin is None:
        raise RuntimeError('training-core 插件上下文不可用')
    return plugin


def _materialize_cas_object(plugin, *, source_key: str, blob_hash: str, size_bytes: int) -> None:
    """把导入下载落地的对象搬进 CAS，供训练下发按摘要读取。

    训练侧按 ``cas/<摘要前两位>/<摘要>`` 取文件，导入若只记录摘要而不落
    CAS，数据集能列出却拉不到内容。这里用服务端 compose 复制单源对象，
    不经过插件进程搬运字节。

    Args:
        plugin: 插件实例。
        source_key: 下载落地对象键。
        blob_hash: 期望的内容摘要。
        size_bytes: 对象字节数。

    Raises:
        UpstreamUnavailable: 复制失败或复制后摘要不符。
    """
    storage = dataset_service._sdk_storage(plugin)
    target = dataset_service._cas_object_key(blob_hash)
    try:
        existing = storage.head(target)
    except Exception:
        existing = None
    if existing is not None:
        return
    try:
        try:
            # 生产后端支持服务端复制，字节不经过插件进程。
            storage.compose(
                target,
                ({'key': source_key, 'size_bytes': int(size_bytes)},),
                content_type='application/octet-stream',
            )
        except AttributeError:
            _copy_object_chunks(storage, source_key, target, int(size_bytes))
    except Exception as exc:
        raise UpstreamUnavailable(
            f'导入文件写入 CAS 失败: {type(exc).__name__}', code='training.dataset_cas_write_failed',
        ) from exc
    try:
        actual = str(storage.sha256(target) or '')
    except Exception as exc:
        raise UpstreamUnavailable(
            f'导入文件 CAS 校验失败: {type(exc).__name__}', code='training.dataset_cas_verify_failed',
        ) from exc
    if actual != blob_hash:
        raise UpstreamUnavailable(
            '导入文件 CAS 摘要与下载结果不一致', code='training.dataset_cas_mismatch',
        )


def _copy_object_chunks(storage, source_key: str, target_key: str, size_bytes: int) -> None:
    """在缺少服务端复制能力时，按区间读搬运对象内容。

    Args:
        storage: 对象存储适配器。
        source_key: 源对象键。
        target_key: 目标对象键。
        size_bytes: 对象字节数。
    """
    offset = 0
    payload = bytearray()
    while offset < size_bytes:
        length = min(_CAS_COPY_CHUNK_BYTES, size_bytes - offset)
        chunk = storage.read_range(source_key, offset=offset, length=length)
        data = bytes(chunk or b'')
        if not data:
            break
        payload.extend(data)
        offset += len(data)
    storage.write(target_key, bytes(payload), content_type='application/octet-stream')


def _http(plugin):
    """返回宿主出站请求函数。

    Args:
        plugin: 插件实例。

    Returns:
        可调用对象，签名兼容 host_authenticated_http_request。
    """
    def _request(*, egress: str, method: str, url: str, params=(), secret_ref: str = '',
                 authorization_scheme: str = '') -> object:
        """发起一次受控出站请求。

        Args:
            egress: 命名出口。
            method: HTTP 方法。
            url: 目标地址。
            params: 查询参数。
            secret_ref: 可选 Secret 引用。
            authorization_scheme: 认证方案。

        Returns:
            宿主响应对象。
        """
        kwargs = {
            'egress': egress,
            'method': method,
            'url': url,
            'params': tuple(params or ()),
        }
        if secret_ref:
            kwargs['secret_ref'] = secret_ref
            kwargs['authorization_scheme'] = authorization_scheme or 'Bearer'
        else:
            kwargs['secret_ref'] = ''
            kwargs['authorization_scheme'] = ''
        return plugin.host_authenticated_http_request(**kwargs)

    return _request


def _job_for_key(project_id: str, provider: str, key: str):
    """按幂等键查询最近一条导入作业记录。"""
    rows = _store().list(DataQuery(
        filters=(
            DataFilter('project_id', 'eq', project_id),
            DataFilter('provider', 'eq', provider),
            DataFilter('idempotency_key', 'eq', key),
        ),
        ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
        page_size=1,
        select=_IMPORT_FIELDS,
    )).records
    return rows[0] if rows else None


def _job_payload(fields: dict[str, object], *, record_id: str = '') -> dict[str, object]:
    """把作业行转换为响应字典。

    Args:
        fields: 作业行字段。
        record_id: 记录主键。

    Returns:
        响应字典。
    """
    def _iso(value: object) -> str | None:
        """把时间对象格式化为 ISO 字符串；非时间值返回 None。"""
        return value.isoformat() if has_optional_member(value, lambda member: member.isoformat) else None

    return {
        'id': record_id,
        'project_id': str(fields.get('project_id') or ''),
        'dataset_id': str(fields.get('dataset_id') or ''),
        'dataset_version_id': str(fields.get('dataset_version_id') or ''),
        'target_dataset_id': str(fields.get('target_dataset_id') or ''),
        'target_branch_id': str(fields.get('target_branch_id') or ''),
        'bootstrap_main': bool(fields.get('target_dataset_id') and not fields.get('target_branch_id')),
        'source_version_id': str(fields.get('source_version_id') or ''),
        'result_status': str(fields.get('result_status') or ''),
        'result_message': '数据内容未变化，未创建新版本' if fields.get('result_status') == 'no_change' else '',
        'dataset_name': str(fields.get('dataset_name') or ''),
        'version_label': str(fields.get('version_label') or ''),
        'provider': str(fields.get('provider') or ''),
        'repo_id': str(fields.get('repo_id') or ''),
        'revision': str(fields.get('revision') or ''),
        'resolved_revision': str(fields.get('resolved_revision') or ''),
        'state': str(fields.get('state') or _STATE_QUEUED),
        'dismissed': bool(fields.get('dismissed')),
        'card_cancelled': bool(fields.get('card_cancelled')),
        'superseded_by_id': str(fields.get('superseded_by_id') or ''),
        'stalled': fields.get('state') in {_STATE_QUEUED, _STATE_RUNNING} and _is_stale_job(fields),
        'total_files': int(fields.get('total_files') or 0),
        'total_bytes': int(fields.get('total_bytes') or 0),
        'processed_files': int(fields.get('processed_files') or 0),
        'error_message': str(fields.get('error_message') or ''),
        'created_at': _iso(fields.get('created_at')),
        'updated_at': _iso(fields.get('updated_at')),
    }


def _scope_dataset_version(actor, project_id: str, dataset_id: str, version_id: str):
    """校验数据集版本归属并返回 (dataset, version) 记录。"""
    _require_member(actor, project_id)
    repository = dataset_service._repository()
    dataset = repository.get('Dataset', dataset_id)
    version = repository.get('DatasetVersion', version_id)
    if (dataset is None or str(dataset.project_id) != project_id or version is None
            or str(version.dataset_id) != dataset_id or str(version.project_id) != project_id):
        raise NotFound('数据集版本不存在')
    return dataset, version


def _source_record_matches(row, dataset_id: str, version) -> bool:
    """判断导入作业记录是否与目标数据集版本的来源 URI 匹配。"""
    fields = _fields(row)
    if (not row or fields.get('state') != _STATE_COMPLETED
            or str(fields.get('dataset_id') or '') != dataset_id):
        return False
    if fields.get('dataset_version_id') and str(fields['dataset_version_id']) != str(version.id):
        return False
    try:
        repo_id = dataset_sources.validate_repo_id(fields.get('repo_id'))
    except ValidationError:
        return False
    provider = fields.get('provider')
    resolved = str(fields.get('resolved_revision') or fields.get('revision') or '')
    return (provider in {'hf', 'modelscope'}
            and bool(resolved)
            and str(version.source_uri or '') == f'{provider}://datasets/{repo_id}@{resolved}')


def get_import_source(actor: ActorContext, *, project_id: str, dataset_id: str, version_id: str) -> dict | None:
    """读取数据集版本的外部导入来源信息（含更新能力判定）。

    Args:
        actor: 调用身份，须为项目成员。
        project_id: 项目 ID。
        dataset_id: 数据集 ID。
        version_id: 数据集版本 ID。

    Returns:
        来源描述字典；版本没有可验证导入来源时返回 None。
    """
    dataset, version = _scope_dataset_version(actor, project_id, dataset_id, version_id)
    rows = _store().list(DataQuery(
        filters=(DataFilter('project_id', 'eq', project_id), DataFilter('dataset_id', 'eq', dataset_id),
                 DataFilter('dataset_version_id', 'eq', version_id), DataFilter('state', 'eq', _STATE_COMPLETED)),
        page_size=2, select=_IMPORT_FIELDS,
    )).records
    row = next((item for item in rows if _source_record_matches(item, dataset_id, version)), None)
    if row is None:
        # 旧版导入未持久化版本 ID：不信任用户可改的 URI，
        # 改为核对实际清单的导入会话与已完成作业。
        if not str(version.source_uri or '').startswith(('hf://datasets/', 'modelscope://datasets/')):
            return None
        try:
            payload = dataset_service._read_dataset_manifest_payload(_plugin(), version.manifest_object_key)
            manifest = json.loads(payload) if payload else {}
            match = re.fullmatch(r'import-([0-9a-fA-F-]{36})-[0-9]+', str(manifest.get('session_id') or ''))
            if (not match or str(manifest.get('project_id')) != project_id or
                    str(manifest.get('dataset_id')) != dataset_id or manifest.get('version') != version.version
                    or manifest.get('content_hash') != version.content_hash):
                return None
            row = _store().get(key=RecordKey(match.group(1)), select=_IMPORT_FIELDS)
            if (not row or str(_fields(row).get('project_id')) != project_id
                    or not _source_record_matches(row, dataset_id, version)):
                return None
        except (ValueError, TypeError, AttributeError, PluginNotFoundError, OSError):
            return None
        except Exception:
            # 旧清单可能已不可读；绝不伪造来源归属。
            return None
    fields = _fields(row)
    provider = str(fields['provider'])
    repo_id = dataset_sources.validate_repo_id(fields['repo_id'])
    revision = str(fields.get('revision') or '')
    resolved = str(fields.get('resolved_revision') or revision)
    host = 'https://huggingface.co' if provider == 'hf' else 'https://www.modelscope.cn'
    repository = dataset_service._repository()
    branches = repository.all('DatasetBranch', (DataFilter('dataset_id', 'eq', dataset_id),))
    if branches:
        current_head = any(not branch.is_locked and str(branch.head_version_id or '') == version_id for branch in branches)
    else:
        head = repository.first('DatasetVersion', (DataFilter('dataset_id', 'eq', dataset_id),),
                                ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')))
        current_head = head is not None and str(head.id) == version_id
    return {
        'provider': provider, 'repo_id': repo_id, 'run_id': _record_id(row),
        'revision': revision, 'resolved_revision': resolved, 'version': version.version,
        'imported_at': version.created_at.isoformat() if version.created_at else None,
        'source_url': f'{host}/datasets/{quote(repo_id, safe="/")}',
        'can_update': not bool(dataset.archived) and current_head,
        'requires_branch': True,
        'parameters': {'repo_id': repo_id, 'revision': revision, 'dataset_name': dataset.name, 'version_label': ''},
    }


def _validate_update_target(project_id: str, dataset_id: str, branch_id: str, version_id: str, *, data=None):
    """校验导入更新目标：数据集未归档且分支头仍是所选版本。"""
    repository = dataset_service._repository(data)
    dataset = repository.get('Dataset', dataset_id)
    version = repository.get('DatasetVersion', version_id)
    if (dataset is None or str(dataset.project_id) != project_id or version is None
            or str(version.dataset_id) != dataset_id):
        raise NotFound('数据集版本不存在')
    if dataset.archived:
        raise Conflict('已归档数据集不能更新')
    if branch_id:
        branch = repository.get('DatasetBranch', branch_id)
        if branch is None or str(branch.dataset_id) != dataset_id:
            raise NotFound('数据集分支不存在')
        if branch.is_locked:
            raise Conflict('分支已锁定')
        if str(branch.head_version_id or '') != version_id:
            raise Conflict('目标分支已有更新，请刷新后选择最新版本')
    else:
        if repository.first('DatasetBranch', (DataFilter('dataset_id', 'eq', dataset_id),)):
            raise ValidationError('请选择目标分支')
        head = repository.first('DatasetVersion', (DataFilter('dataset_id', 'eq', dataset_id),),
                                ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')))
        if head is None or str(head.id) != version_id:
            raise Conflict('数据集已有更新，请刷新后选择最新版本')
    return dataset


def update_import(actor: ActorContext, *, project_id: str, dataset_id: str, version_id: str,
                  branch_id: str, provider: str, repo_id: str, revision: str = '',
                  dataset_name: str = '', version_label: str = '') -> dict:
    """按原导入来源对既有数据集版本发起更新导入。

    更新必须复用原来源的 provider 与仓库标识，目标须是当前分支头。

    Args:
        actor: 调用身份。
        project_id: 项目 ID。
        dataset_id: 目标数据集 ID。
        version_id: 目标版本 ID。
        branch_id: 目标分支 ID。
        provider: ``hf`` 或 ``modelscope``。
        repo_id: 远端仓库标识。
        revision: 修订（空串用默认分支）。
        dataset_name: 数据集名（须与现名一致）。
        version_label: 新版本显示标签。

    Returns:
        导入作业结果字典。

    Raises:
        ValidationError: 来源不可验证、来源不匹配或名称变更。
        Conflict: 数据集已归档、分支锁定或头已移动。
    """
    source = get_import_source(actor, project_id=project_id, dataset_id=dataset_id, version_id=version_id)
    if source is None:
        raise ValidationError('该版本没有可验证的外部导入来源')
    if source['provider'] != provider or source['repo_id'] != repo_id:
        raise ValidationError('更新数据集必须使用原导入来源')
    dataset = _validate_update_target(project_id, dataset_id, branch_id, version_id)
    if dataset_name and dataset_name != dataset.name:
        raise ValidationError('不能更改目标数据集名称')
    return start_import(actor, project_id=project_id, provider=provider, repo_id=repo_id,
                        revision=revision, dataset_name=dataset.name, version_label=version_label,
                        target_dataset_id=dataset_id, target_branch_id=branch_id, source_version_id=version_id)


def start_import(
    actor: ActorContext,
    *,
    project_id: str,
    provider: str,
    repo_id: str,
    revision: str = '',
    dataset_name: str,
    version_label: str = '',
    target_dataset_id: str = '',
    target_branch_id: str = '',
    source_version_id: str = '',
) -> dict[str, object]:
    """创建外部数据集导入作业并排队下载。

    下载必须异步：清单一次取回后，文件下载由宿主传输线程池并行完成，真实
    数据集动辄数十秒到数分钟，同步执行会必然撞上插件调用超时，导致作业
    卡在 running 而调用方只得到一个超时错误。

    Args:
        actor: 调用身份。
        project_id: 目标项目。
        provider: ``hf`` 或 ``modelscope``。
        repo_id: 远端仓库标识。
        revision: 分支、标签或提交；空串表示使用 provider 默认分支。
        dataset_name: 新建数据集名称。
        version_label: 版本显示标签；为空时按内容哈希派生。

    Returns:
        导入结果，含数据集与版本标识。

    Raises:
        ValidationError: 参数非法或文件数超限。
        IDORError: 非项目成员。
    """
    _require_member(actor, str(project_id))
    repo_id = dataset_sources.validate_repo_id(repo_id)
    if target_dataset_id:
        dataset = _validate_update_target(str(project_id), target_dataset_id, target_branch_id, source_version_id)
        dataset_name = dataset.name
    label = str(dataset_name or '').strip()
    if not label or len(label) > 200:
        raise ValidationError('dataset_name 必填且不超过 200 字符')
    plugin = _plugin()
    source = dataset_sources.build_source(provider, http=_http(plugin))
    tree = source.list_files(repo_id, revision)
    if not tree.files:
        raise ValidationError('远端数据集没有任何文件')
    # 空修订表示「provider 默认分支」（HF=main，ModelScope=master）：清单已按
    # 该默认分支取到，后续作业记录、幂等键与任务载荷必须使用 tree 上报的
    # provider 默认分支归一，不能再回退成 'main'——否则 worker 按记录修订
    # 重新取清单时会在 ModelScope 上 404。
    revision = str(revision or '').strip() or str(tree.default_branch)
    # 文件数不设上限：散图数据集动辄数万小文件，真正该管的是可用空间。
    # 配额按清单总字节预估（此刻还没下载，无法判断 CAS 命中）。
    total_bytes = sum(item.size_bytes for item in tree.files)
    dataset_service._assert_storage_quota(
        actor,
        project_id=str(project_id),
        incoming_bytes=total_bytes,
        incoming_inodes=len(tree.files),
    )
    # 幂等键按「项目 + 远端仓库 + 修订 + 平台数据集名」去重。重复导入同一来源
    # 有两种语义：仍在进行则直接复用；已结束（完成或失败）则把原作业重置为
    # running 重新执行——既保住幂等键，又让失败重试不必换键。
    version_label = version_label.strip()
    if len(version_label) > 100:
        raise ValidationError('version_label 不超过 100 字符')
    identity = json.dumps([str(project_id), source.provider, repo_id, revision, label, version_label])
    if target_dataset_id:
        tree_descriptor = hashlib.sha256(json.dumps(sorted(
            (item.path, item.size_bytes, item.sha256, item.etag) for item in tree.files
        )).encode('utf-8')).hexdigest()
        identity = json.dumps([str(project_id), source.provider, repo_id, revision, target_dataset_id,
                               target_branch_id, source_version_id, version_label, tree.resolved_revision, tree_descriptor])
    key = 'dataset-import-v2:' + hashlib.sha256(identity.encode('utf-8')).hexdigest()
    existing = _job_for_key(str(project_id), source.provider, key)
    # 未解析出不可变提交的移动分支可能在清单元数据不变时内容已变化。
    # 允许在「无变化」结果后显式发起新检查；并发点击仍共享同一确定性
    # pending 作业。
    if target_dataset_id and not re.fullmatch(r'[0-9a-fA-F]{40,64}', tree.resolved_revision or ''):
        for _ in range(100):
            if not existing or _fields(existing).get('result_status') != 'no_change':
                break
            key = 'dataset-import-v2:' + hashlib.sha256(f'{identity}:{_record_id(existing)}'.encode()).hexdigest()
            existing = _job_for_key(str(project_id), source.provider, key)
        else:
            raise Conflict('重复检查次数过多，请使用新的版本号')
    if existing is None and not version_label and not target_dataset_id:
        legacy_key = f'dataset-import:{project_id}:{repo_id}:{revision}:{label}'
        if len(legacy_key) <= 128:
            legacy = _job_for_key(str(project_id), source.provider, legacy_key)
            if legacy is not None:
                linked_id = str(_fields(legacy).get('dataset_id') or '')
                if not linked_id or linked_id == _dataset_id_by_name(str(project_id), label):
                    existing, key = legacy, legacy_key
    if existing is not None:
        fields = _fields(existing)
        if fields.get('state') == _STATE_COMPLETED:
            return _job_payload(fields, record_id=_record_id(existing))
        if (
            str(fields.get('state') or '') in {_STATE_QUEUED, _STATE_RUNNING}
            and not _is_stale_job(fields)
        ):
            return _job_payload(fields, record_id=_record_id(existing))
        try:
            with _admission_store(project_id) as admission:
                job = admission.update(
                    RecordKey(_record_id(existing)),
                    UpdateRecord({
                        'provider': source.provider,
                        'dataset_name': label,
                        'version_label': version_label,
                        'resolved_revision': tree.resolved_revision,
                        'state': _STATE_QUEUED,
                        'dismissed': False,
                        'card_cancelled': False,
                        'superseded_by_id': None,
                        'result_status': '',
                        'total_files': len(tree.files),
                        'total_bytes': total_bytes,
                        'processed_files': 0,
                        'error_message': '',
                    }),
                    expected_version=read_optional_member(existing, lambda member: member.version, None),
                    select=_IMPORT_FIELDS,
                )
        except PluginConflictError:
            # 并发请求已经把这行重置并入队：直接读回现状，不重复入队。
            concurrent = _job_for_key(str(project_id), source.provider, key)
            if concurrent is None:
                raise
            return _job_payload(_fields(concurrent), record_id=_record_id(concurrent))
    else:
        try:
            with _admission_store(project_id) as admission:
                job = admission.create(CreateRecord({
                    'project_id': str(project_id),
                    'dataset_id': target_dataset_id or None,
                    'target_dataset_id': target_dataset_id or None,
                    'target_branch_id': target_branch_id or None,
                    'source_version_id': source_version_id or None,
                    'dataset_name': label,
                    'version_label': version_label,
                    'provider': source.provider,
                    'repo_id': str(repo_id),
                    'revision': str(revision),
                    'resolved_revision': tree.resolved_revision,
                    'state': _STATE_QUEUED,
                    'total_files': len(tree.files),
                    'total_bytes': total_bytes,
                    'processed_files': 0,
                    'error_message': '',
                    'created_by_id': actor.user_id,
                }), idempotency_key=key,
                    select=_IMPORT_FIELDS)
        except PluginConflictError:
            # 并发请求抢先建了同一来源的作业：复用那一行而不是报 500，
            # 也不重复入队（对方已经入队）。
            concurrent = _job_for_key(str(project_id), source.provider, key)
            if concurrent is None:
                raise
            concurrent_fields = _fields(concurrent)
            return _job_payload(concurrent_fields, record_id=_record_id(concurrent))
        if not job.created:
            return _job_payload(_fields(job), record_id=_record_id(job))
    job_id = _record_id(job)
    attempt = job.version
    try:
        plugin.host_enqueue_task(
            'default',
            IMPORT_TASK_TYPE,
            {
                'job_id': job_id,
                'project_id': str(project_id),
                'provider': source.provider,
                'repo_id': str(repo_id),
                'revision': str(revision),
                'dataset_name': label,
                'version_label': version_label,
                'actor_user_id': actor.user_id,
                'job_version': attempt,
            },
            idempotency_key=f'dataset-import-task:{job_id}:{attempt}',
        )
    except Exception as exc:
        try:
            _update_job(job_id, attempt, {'state': _STATE_FAILED, 'error_message': '导入任务投递失败，请重试'})
        except ImportCancelled:
            # 入队响应可能在 Worker 已认领任务后才失败。
            return _job(job_id)
        raise UpstreamUnavailable('导入任务投递失败，请重试') from exc
    return {
        'job': _job(job_id),
        'dataset_id': target_dataset_id,
        'version_id': '',
        'state': str(_fields(job).get('state') or _STATE_QUEUED),
        'total_files': len(tree.files),
        'total_bytes': total_bytes,
        'queued': True,
    }


def run_import_job(plugin, task: dict[str, object]) -> dict[str, object]:
    """Worker 入口：执行一次导入作业的下载与落库。

    Args:
        plugin: 插件实例（提供宿主能力）。
        task: 含作业与来源信息的任务载荷。

    Returns:
        含数据集与版本标识的结果。

    Raises:
        ValidationError: 载荷缺失关键字段。
        ImportCancelled: 作业在开始前或执行期间被取消。
        UpstreamUnavailable: 下载失败。
    """
    job_id = str(task.get('job_id') or '').strip()
    project_id = str(task.get('project_id') or '').strip()
    label = str(task.get('dataset_name') or '').strip()
    if not job_id or not project_id or not label:
        raise ValidationError('导入任务载荷缺少 job_id / project_id / dataset_name')
    attempt = task.get('job_version', 0)
    if type(attempt) is not int or attempt < 0:
        raise ValidationError('导入任务版本无效')
    job_version = _mark_running(job_id, project_id, attempt)
    if job_version is None:
        return {'state': 'skipped', 'reason': 'superseded_import_attempt'}
    dataset_id = ''
    created_container = False
    sources = []
    try:
        actor = ActorContext(user_id=int(task.get('actor_user_id') or 0), _is_service=True)
        provider = str(task.get('provider') or 'hf')
        repo_id = str(task.get('repo_id') or '')
        revision = str(task.get('revision') or '').strip()
        version_label = str(task.get('version_label') or '')
        _require_member(actor, project_id)
        row = _store().get(key=RecordKey(job_id), select=_IMPORT_FIELDS)
        persisted = _fields(row)
        target_dataset_id = str(persisted.get('target_dataset_id') or '')
        target_branch_id = str(persisted.get('target_branch_id') or '')
        source_version_id = str(persisted.get('source_version_id') or '')
        if target_dataset_id:
            _validate_update_target(project_id, target_dataset_id, target_branch_id, source_version_id)
            if provider != persisted.get('provider') or repo_id != persisted.get('repo_id'):
                raise ValidationError('更新来源与持久化任务不一致')
        source = dataset_sources.build_source(provider, http=_http(plugin))
        tree = source.list_files(repo_id, revision)
        if not tree.files:
            raise ValidationError('远端数据集没有任何文件')
        job_version = _update_job(
            job_id, job_version, {'resolved_revision': resolved_revision(tree, revision)},
        )
        prefix = f'imports/{project_id}/{job_id}/{attempt}/'
        sources = [
            {
                'url': source.file_url(repo_id, resolved_revision(tree, revision), item.path),
                'destination_key': f'{prefix}{item.path}',
                'size_bytes': item.size_bytes,
                'sha256': item.sha256,
                'expected_etag': item.etag,
            }
            for item in tree.files
        ]
        # 分批下载并按批写回进度：宿主传输端口只在整批结束后返回结果，
        # 一次性提交全部文件会让作业在整个下载期间恒为 0/N，用户看不到推进。
        outcomes: list[dict] = []
        failed_count = 0
        for offset in range(0, len(sources), _TRANSFER_BATCH_SIZE):
            _require_attempt(job_id, job_version)
            batch = sources[offset:offset + _TRANSFER_BATCH_SIZE]
            batch_result = plugin.host_transfer_download(
                egress='huggingface_hub' if source.provider == 'hf' else 'modelscope_hub',
                sources=batch,
                concurrency=8,
                segment_bytes=_SEGMENT_BYTES,
                max_retries=5,
                resume=True,
                deadline_seconds=3600,
            )
            outcomes.extend(batch_result.get('outcomes') or [])
            failed_count += int(batch_result.get('failed_count') or 0)
            job_version = _update_job(job_id, job_version, {
                'processed_files': min(offset + len(batch), len(sources)),
            })
        result = {'outcomes': outcomes, 'failed_count': failed_count}
        if failed_count:
            # 逐文件给出可诊断原因：只说「N 个文件下载失败」时运维无法判断是
            # 网络、鉴权还是上游文件缺失，也不知道具体是哪几个文件。
            detail = _failure_detail(result)
            raise UpstreamUnavailable(f'{failed_count} 个文件下载失败: {detail}')
        by_path = {
            str(outcome.get('destination_key') or ''): outcome
            for outcome in (result.get('outcomes') or [])
        }
        manifest_files = []
        for index, item in enumerate(tree.files):
            if index % _TRANSFER_BATCH_SIZE == 0:
                _require_attempt(job_id, job_version)
            key = f'{prefix}{item.path}'
            outcome = by_path.get(key) or {}
            digest = str(outcome.get('sha256') or item.sha256 or '')
            if not digest:
                continue
            size_bytes = int(outcome.get('size_bytes') or item.size_bytes)
            # 训练下发按 cas/<前两位>/<摘要> 取对象，因此导入文件必须真正落进
            # CAS。只把摘要写进清单会让数据集「能列出、训练拉不到」。
            _materialize_cas_object(
                plugin, source_key=key, blob_hash=digest, size_bytes=size_bytes,
            )
            manifest_files.append({
                'path': item.path,
                'size_bytes': size_bytes,
                'blob_hash': digest,
            })
        if not manifest_files:
            raise UpstreamUnavailable('导入后没有得到可索引的文件')
        with dataset_service._data().transaction() as data:
            locked_version = _update_job(job_id, job_version, {'state': _STATE_RUNNING}, data=data)
            if target_dataset_id:
                _validate_update_target(project_id, target_dataset_id, target_branch_id, source_version_id, data=data)
                dataset_id, created_container = target_dataset_id, False
            else:
                dataset_id, created_container = _create_dataset_container(
                    data, project_id, label, source.provider, repo_id, job_id,
                )
            linked_version = _update_job(job_id, locked_version, {'dataset_id': dataset_id}, data=data)
        job_version = linked_version
        version = str(version_label or '').strip()
        # 版本名必须先确定再写清单：索引时会校验清单内 ``version`` 与版本行
        # 的版本名一致，事后派生会让两者对不上，整个索引被判为不匹配。
        if not version:
            digest = hashlib.sha256()
            for item in manifest_files:
                digest.update(item['path'].encode('utf-8'))
                digest.update(b'\0')
                digest.update(str(item['size_bytes']).encode('ascii'))
                digest.update(b'\0')
                digest.update(item['blob_hash'].encode('ascii'))
                digest.update(b'\n')
            version = dataset_service.derive_revision_label(digest.hexdigest()) or 'import'
        payload = dataset_service._write_directory_manifest(
            plugin,
            project_id=str(project_id),
            dataset_id=str(dataset_id),
            version=version,
            expected_session=f'import-{job_id}-{attempt}',
            manifest_files=manifest_files,
        )
        resolved_version = version
        content_hash = str(payload['content_hash'])
        reused = False
        completed = {'state': _STATE_COMPLETED, 'processed_files': len(manifest_files)}

        completion_version = job_version
        bootstrap_main = bool(target_dataset_id and not target_branch_id)
        effective_branch_id = (str(uuid5(NAMESPACE_URL, 'training-core:dataset-main:' + target_dataset_id))
                               if bootstrap_main else target_branch_id)

        def complete_attempt(data):
            """版本创建前置写钩子：串行化校验并引导 main 分支。"""
            nonlocal completion_version
            if target_dataset_id:
                # 无分支导入在数据集行上串行化（有分支导入走分支的乐观
                # HEAD 更新）。
                if not target_branch_id:
                    repository = dataset_service._repository(data)
                    target = repository.get('Dataset', target_dataset_id)
                    if target is None:
                        raise NotFound('数据集不存在')
                    repository.update(target, {'name': target.name})
                _validate_update_target(project_id, target_dataset_id, target_branch_id, source_version_id, data=data)
                if bootstrap_main:
                    branch = data.repository('DatasetBranch').create(CreateRecord({
                        'dataset_id': target_dataset_id, 'name': 'main',
                        'parent_version_id': source_version_id, 'head_version_id': source_version_id,
                        'is_locked': False, 'created_by_id': actor.user_id,
                    }), key=RecordKey(effective_branch_id),
                        idempotency_key=stable_key('dataset-branch', target_dataset_id, 'main'),
                        select=('id',))
                    if not branch.created:
                        raise Conflict('目标数据集已有分支，请刷新后选择最新版本')
            completion_version = _update_job(job_id, job_version, {'state': _STATE_RUNNING}, data=data)

        def bind_created_version(data, created):
            """版本创建后置写钩子：把作业收敛到 completed 并绑定新版本。"""
            changes = {**completed, 'dataset_version_id': str(created.id), 'result_status': 'created'}
            if bootstrap_main:
                changes['target_branch_id'] = effective_branch_id
            _update_job(job_id, completion_version, changes, data=data)

        try:
            dto = dataset_service.create_dataset_version(
                actor,
                dataset_id=str(dataset_id),
                version=resolved_version,
                content_hash=content_hash,
                manifest_object_key=str(payload['manifest_object_key']),
                total_size_bytes=int(payload['total_size_bytes']),
                source_uri=f'{source.provider}://datasets/{repo_id}@{resolved_revision(tree, revision)}',
                branch_id=effective_branch_id or None,
                before_write=complete_attempt,
                after_write=bind_created_version,
                expected_parent_version_id=source_version_id if effective_branch_id else None,
            )
            version_id = dto.id
            if bootstrap_main:
                dataset_service.audit_metadata_change(actor, project_id, dataset_id, 'branch.create', effective_branch_id)
        except Conflict as exc:
            if exc.code != 'training.dataset_content_exists':
                raise
            existing_version = dataset_service._repository().first('DatasetVersion', (
                DataFilter('dataset_id', 'eq', str(dataset_id)),
                DataFilter('content_hash', 'eq', content_hash),
            ))
            if existing_version is None:
                raise
            if target_dataset_id:
                repository = dataset_service._repository()
                if target_branch_id:
                    branch = repository.get('DatasetBranch', target_branch_id)
                    head_id = str(branch.head_version_id or '') if branch else ''
                else:
                    head = repository.first('DatasetVersion', (DataFilter('dataset_id', 'eq', str(dataset_id)),),
                                            ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')))
                    head_id = str(head.id) if head else ''
                if str(existing_version.id) != head_id:
                    raise
            elif version_label and existing_version.version != version_label:
                raise
            version_id = existing_version.id
            resolved_version = existing_version.version
            reused = True
            _update_job(job_id, job_version, {**completed, 'result_status': 'no_change'})
        return {
            'job': _job(job_id),
            'dataset_id': str(dataset_id),
            'version_id': version_id,
            'version': resolved_version,
            'content_hash': content_hash,
            'files': len(manifest_files),
            **({'reused': True, 'result_status': 'no_change'} if reused else {'result_status': 'created'}),
        }
    except ImportCancelled:
        if created_container:
            _cleanup_cancelled_attempt(job_id, job_version, dataset_id)
        raise
    except Exception as exc:
        try:
            with dataset_service._data().transaction() as data:
                _update_job(job_id, job_version, {
                    'state': _STATE_FAILED, 'error_message': str(exc)[:500],
                }, data=data)
                if created_container:
                    _discard_empty_dataset(dataset_id, data=data)
        except ImportCancelled:
            if created_container:
                _cleanup_cancelled_attempt(job_id, job_version, dataset_id)
            raise
        raise
    finally:
        _discard_import_objects(plugin, [spec['destination_key'] for spec in sources])


def _require_attempt(job_id: str, version: int) -> None:
    """校验作业仍处于本次执行版本且状态为 running，否则抛取消。"""
    row = _store().get(key=RecordKey(job_id), select=('state', 'version'))
    if row is None or row.version != version or row.fields['state'] != _STATE_RUNNING:
        raise ImportCancelled('导入已取消或已重新提交')


def _mark_running(job_id: str, project_id: str, attempt: int) -> int | None:
    """把排队作业原子置为 running；返回 None 表示该尝试已被取代。"""
    row = _store().get(key=RecordKey(job_id), select=('state', 'version', 'project_id'))
    if row is None or str(row.fields['project_id']) != project_id:
        return None
    if row.fields['state'] == _STATE_CANCELLED:
        raise ImportCancelled('导入已取消')
    if row.fields['state'] != _STATE_QUEUED or row.version != attempt:
        return None
    try:
        return _update_job(job_id, attempt, {'state': _STATE_RUNNING})
    except ImportCancelled:
        return None


def _update_job(job_id: str, version: int, changes: dict[str, object], *, data=None) -> int:
    """按乐观版本更新作业行，返回新版本号；冲突或不存在时抛取消。"""
    try:
        updated = _store(data).update(
            RecordKey(job_id), UpdateRecord(changes),
            expected_version=version, select=('state', 'version'),
        )
    except (PluginConflictError, PluginNotFoundError) as exc:
        raise ImportCancelled('导入已取消或已重新提交') from exc
    return updated.version


def _cleanup_cancelled_attempt(job_id: str, version: int, dataset_id: str) -> None:
    """清理被取消尝试创建的关联与空数据集容器。"""
    with dataset_service._data().transaction() as data:
        row = _store(data).get(key=RecordKey(job_id), select=('state', 'version'))
        if row is None or row.fields['state'] != _STATE_CANCELLED or row.version != version + 1:
            return
        _update_job(job_id, row.version, {'dataset_id': None}, data=data)
        _discard_empty_dataset(dataset_id, data=data)


def _dataset_id_by_name(project_id: str, name: str, *, data=None) -> str:
    """按名称查找项目内数据集。

    Args:
        project_id: 项目 ID。
        name: 数据集名称。

    Returns:
        数据集 ID；不存在时返回空串。
    """
    rows = (data or dataset_service._data()).repository('Dataset').list(DataQuery(
        filters=(DataFilter('project_id', 'eq', project_id), DataFilter('name', 'eq', name)),
        page_size=1,
        select=('id', 'name'),
    )).records
    for row in rows:
        if str(_fields(row).get('name') or '') == name:
            return _record_id(row)
    return ''


def _discard_empty_dataset(dataset_id: str, *, data) -> None:
    """删除没有任何版本的数据集容器。

    只清理本次导入新建且仍为空的数据集，避免失败导入在列表里留下空壳。

    Args:
        dataset_id: 数据集 ID。
    """
    if not dataset_id:
        return
    repo = data.repository('Dataset')
    versions = data.repository('DatasetVersion').list(DataQuery(
        filters=(DataFilter('dataset_id', 'eq', dataset_id),),
        page_size=1,
        select=('id',),
    )).records
    if versions:
        return
    row = repo.get(key=RecordKey(dataset_id), select=('id', 'version'))
    if row is None:
        return
    repo.delete(RecordKey(dataset_id), expected_version=read_optional_member(row, lambda member: member.version, None))


def list_remote_revisions(
    actor: ActorContext, *, project_id: str, provider: str, repo_id: str,
) -> dict[str, object]:
    """列出远端仓库可选的修订，供导入表单下拉选择。

    上游不提供该能力时返回空列表，前端退化为手填——不让用户面对一个永远
    为空的必选下拉。

    Args:
        actor: 调用身份。
        project_id: 项目 ID。
        provider: ``hf`` 或 ``modelscope``。
        repo_id: 远端仓库标识。

    Returns:
        含 ``list`` 的修订清单，每项有 ``name``、``commit`` 与 ``kind``。
    """
    _require_member(actor, str(project_id))
    plugin = _plugin()
    source = dataset_sources.build_source(provider, http=_http(plugin))
    return {'list': list(source.list_revisions(repo_id))}


def list_remote_commits(
    actor: ActorContext, *, project_id: str, provider: str, repo_id: str, revision: str,
) -> dict[str, object]:
    """列出远端仓库某个分支下的提交历史，供导入表单选择具体提交。

    Args:
        actor: 调用身份。
        project_id: 项目 ID。
        provider: ``hf`` 或 ``modelscope``。
        repo_id: 远端仓库标识。
        revision: 分支或标签。

    Returns:
        含 ``list`` 的提交清单，每项有 ``commit`` 与 ``title``。
    """
    _require_member(actor, str(project_id))
    plugin = _plugin()
    source = dataset_sources.build_source(provider, http=_http(plugin))
    return {'list': list(source.list_commits(repo_id, revision))}


def resolved_revision(tree: dataset_sources.RemoteTree, requested_revision: str = '') -> str:
    """返回用于固定下载内容的修订标识。

    Args:
        tree: 远端清单。

    Returns:
        稳定修订；未知时保留请求的分支或标签，其次回退默认分支名。
    """
    return tree.resolved_revision or requested_revision or tree.default_branch


def _failure_detail(result: dict, *, limit: int = 5) -> str:
    """汇总下载失败的文件与原因。

    Args:
        result: 传输结果。
        limit: 最多列出多少条。

    Returns:
        形如 ``path: reason; path: reason`` 的明细；无失败项时给出通用说明。
    """
    failures = [
        outcome for outcome in (result.get('outcomes') or [])
        if str(outcome.get('state') or '') == 'failed'
    ]
    if not failures:
        return '未知原因'
    parts = []
    for outcome in failures[:limit]:
        path = str(outcome.get('destination_key') or '').rsplit('/', 1)[-1] or '未知文件'
        reason = str(outcome.get('error') or '未知原因')
        parts.append(f'{path}: {reason}')
    if len(failures) > limit:
        parts.append(f'另有 {len(failures) - limit} 个文件失败')
    return '; '.join(parts)


def _discard_import_objects(plugin, keys) -> None:
    """删除导入用的中转对象。

    对象内容已复制进 CAS 或本次导入失败时调用；删除失败只记日志，不影响
    导入结论（残留对象由后续清理覆盖，不会污染数据集）。

    Args:
        plugin: 插件实例。
        keys: 待删除的对象键。
    """
    from src.plugin_sdk import Log

    storage = dataset_service._sdk_storage(plugin)
    for key in keys:
        try:
            storage.delete(key)
        except Exception as exc:  # noqa: BLE001 - 清理失败不改变导入结论
            Log.warning(f'[training-core/dataset] 删除导入中转对象失败 key={key}: {type(exc).__name__}')


def _create_dataset_container(
    data, project_id: str, name: str, provider: str, repo_id: str, job_id: str,
) -> tuple[str, bool]:
    """按名称复用或新建导入目标数据集容器。

    Args:
        data: 事务数据源。
        project_id: 项目 ID。
        name: 数据集名称。
        provider: 数据来源。
        repo_id: 远端仓库标识。
        job_id: 当前导入作业 ID。

    Returns:
        (数据集 ID, 是否本次新建) 元组。

    Raises:
        ValidationError: 同名数据集存在但来源不符。
    """
    existing = _dataset_id_by_name(project_id, name, data=data)
    if existing:
        linked = _store(data).list(DataQuery(
            filters=(
                DataFilter('project_id', 'eq', project_id),
                DataFilter('dataset_id', 'eq', existing),
                DataFilter('provider', 'eq', provider),
                DataFilter('repo_id', 'eq', repo_id),
                DataFilter('state', 'eq', _STATE_COMPLETED),
            ),
            page_size=1,
            select=('id',),
        )).records
        if linked:
            return existing, False
        job = _store(data).get(key=RecordKey(job_id), select=('dataset_id',))
        if job is not None and str(job.fields.get('dataset_id') or '') == existing:
            return existing, True
        raise ValidationError('同名数据集已存在')
    try:
        created = data.repository('Dataset').create(CreateRecord({
            'project_id': project_id,
            'name': name,
            'archived': False,
        }), idempotency_key=stable_key('dataset-container', project_id, name), select=('id', 'name'))
    except PluginConflictError as exc:
        raise ValidationError('同名数据集已存在') from exc
    if not created.created:
        raise ValidationError('同名数据集已存在')
    return _record_id(created), True




def _job(job_id: str) -> dict[str, object]:
    """读取作业详情。

    Args:
        job_id: 作业 ID。

    Returns:
        作业摘要。

    Raises:
        NotFound: 作业不存在。
    """
    rows = _store().list(DataQuery(
        filters=(DataFilter('id', 'eq', str(job_id)),),
        page_size=1,
        select=_IMPORT_FIELDS,
    )).records
    if not rows:
        raise NotFound('导入作业不存在')
    return _job_payload(_fields(rows[0]), record_id=str(job_id))


def list_imports(actor: ActorContext, *, project_id: str) -> dict[str, object]:
    """列出项目的导入作业。

    Args:
        actor: 调用身份。
        project_id: 项目 ID。

    Returns:
        作业列表。
    """
    _require_member(actor, str(project_id))
    rows = _store().list(DataQuery(
        filters=(DataFilter('project_id', 'eq', str(project_id)),),
        ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
        page_size=100,
        select=_IMPORT_FIELDS,
    )).records
    return {'list': [_job_payload(_fields(row), record_id=_record_id(row)) for row in rows]}


def cancel_import(actor: ActorContext, *, project_id: str, job_id: str) -> dict[str, object]:
    """取消一个排队中或运行中的导入作业。

    端点只写 cancelled 终态。Worker 开始执行即标记 running，并在每批下载
    前、最后一批结束后复核状态：看到 ``cancelled`` 即停止后续批次、清理
    中转对象并收敛为已取消，且已取消终态不会被失败覆盖；已开始的单批
    下载本身不可中断（宿主传输端口无取消令牌），最多继续到该批结束。

    Args:
        actor: 调用身份。
        project_id: 项目 ID。
        job_id: 作业 ID。

    Returns:
        更新后的作业。

    Raises:
        NotFound: 作业不存在或不属于该项目。
        IDORError: 非项目成员。
        Conflict: 作业已结束，无法取消。
    """
    _require_member(actor, str(project_id))
    store = _store()
    for _ in range(3):
        row = store.get(key=RecordKey(job_id), select=_IMPORT_FIELDS)
        if row is None or str(row.fields.get('project_id') or '') != str(project_id):
            raise NotFound('导入作业不存在')
        if row.fields['state'] in {_STATE_COMPLETED, _STATE_CANCELLED} or row.fields.get('card_cancelled'):
            return _job_payload(_fields(row), record_id=job_id)
        try:
            updated = store.update(
                row.key,
                UpdateRecord({'card_cancelled': True} if row.fields['state'] == _STATE_FAILED else {'state': _STATE_CANCELLED, 'error_message': '已取消'}),
                expected_version=row.version,
                select=_IMPORT_FIELDS,
            )
        except PluginConflictError:
            continue
        return _job_payload(_fields(updated), record_id=job_id)
    raise Conflict('导入作业状态已变化，请刷新后重试')


def assert_import_modifiable(actor: ActorContext, *, project_id: str, job_id: str, provider: str | None = None) -> None:
    """校验导入作业可被修改：仅 failed/cancelled 终态，且来源不可变更。"""
    _require_member(actor, str(project_id))
    row = _store().get(key=RecordKey(job_id), select=_IMPORT_FIELDS)
    if row is None or str(row.fields.get('project_id') or '') != str(project_id):
        raise NotFound('导入作业不存在')
    if row.fields['state'] not in {_STATE_FAILED, _STATE_CANCELLED}:
        raise Conflict('仅可修改已失败或取消的导入作业')
    if provider is not None and row.fields.get('provider') != provider:
        raise ValidationError('修改导入参数不能改变数据来源')


def modify_import(actor: ActorContext, *, project_id: str, job_id: str, **parameters) -> dict[str, object]:
    """以常规导入管线提交修改后的参数，保留旧作业记录。

    Args:
        actor: 调用身份。
        project_id: 项目 ID。
        job_id: 原作业 ID。
        parameters: 修改后的导入参数。

    Returns:
        新导入作业结果；旧作业标记 ``superseded_by_id`` 指向新作业。

    Raises:
        Conflict: 作业不在可修改终态。
        ValidationError: 试图变更数据来源。
    """
    assert_import_modifiable(actor, project_id=project_id, job_id=job_id, provider=str(parameters.get('provider') or ''))
    old = _fields(_store().get(key=RecordKey(job_id), select=_IMPORT_FIELDS))
    if old.get('target_dataset_id'):
        if parameters.get('repo_id') != old.get('repo_id'):
            raise ValidationError('更新数据集必须使用原导入来源')
        result = update_import(actor, project_id=project_id, dataset_id=str(old['target_dataset_id']),
                               version_id=str(old['source_version_id']), branch_id=str(old.get('target_branch_id') or ''),
                               **parameters)
    else:
        result = start_import(actor, project_id=project_id, **parameters)
    new_id = str((result.get('job') or {}).get('id') or result.get('id') or '')
    if not new_id or new_id == job_id:
        return result
    store = _store()
    for _ in range(3):
        old = store.get(key=RecordKey(job_id), select=_IMPORT_FIELDS)
        if old is None or str(old.fields.get('project_id') or '') != str(project_id):
            break
        if old.fields['state'] not in {_STATE_FAILED, _STATE_CANCELLED}:
            break
        if str(old.fields.get('superseded_by_id') or '') == new_id:
            break
        try:
            store.update(old.key, UpdateRecord({'superseded_by_id': new_id}), expected_version=old.version, select=_IMPORT_FIELDS)
            break
        except PluginConflictError:
            continue
    return result


def dismiss_import(actor: ActorContext, *, project_id: str, job_id: str) -> dict[str, object]:
    """隐藏终态导入卡片，但保留作业与数据集记录。"""
    _require_member(actor, str(project_id))
    store = _store()
    for _ in range(3):
        row = store.get(key=RecordKey(job_id), select=_IMPORT_FIELDS)
        if row is None or str(row.fields.get('project_id') or '') != str(project_id):
            raise NotFound('导入作业不存在')
        if row.fields['state'] != _STATE_CANCELLED and not (row.fields['state'] == _STATE_FAILED and row.fields.get('card_cancelled')):
            raise Conflict('请先取消导入，再删除记录')
        if row.fields.get('dismissed'):
            return _job_payload(_fields(row), record_id=job_id)
        try:
            updated = store.update(row.key, UpdateRecord({'dismissed': True}), expected_version=row.version, select=_IMPORT_FIELDS)
            return _job_payload(_fields(updated), record_id=job_id)
        except PluginConflictError:
            continue
    raise Conflict('导入作业状态已变化，请刷新后重试')


def resubmit_import(actor: ActorContext, *, project_id: str, job_id: str) -> dict[str, object]:
    """基于原导入作业身份原地重置并重新入队（仅允许 failed/cancelled/stalled）。"""
    _require_member(actor, str(project_id))
    plugin = _plugin()
    store = _store()
    row = store.get(key=RecordKey(job_id), select=_IMPORT_FIELDS)
    if row is None or str(row.fields.get('project_id') or '') != str(project_id):
        raise NotFound('导入作业不存在')
    fields = _fields(row)
    state = str(fields.get('state') or '')
    stalled = state in {_STATE_QUEUED, _STATE_RUNNING} and _is_stale_job(fields)
    if state not in {_STATE_FAILED, _STATE_CANCELLED} and not stalled:
        raise Conflict('仅支持重新提交已失败、已取消或已卡死的导入作业')

    if fields.get('target_dataset_id'):
        _validate_update_target(project_id, str(fields['target_dataset_id']), str(fields.get('target_branch_id') or ''), str(fields['source_version_id']))
    dataset_service._assert_storage_quota(
        actor,
        project_id=str(project_id),
        incoming_bytes=int(fields.get('total_bytes') or 0),
        incoming_inodes=int(fields.get('total_files') or 0),
    )

    provider = str(fields.get('provider') or '')
    repo_id = str(fields.get('repo_id') or '')
    revision = str(fields.get('revision') or '')
    dataset_name = str(fields.get('dataset_name') or '').strip()
    linked_dataset_id = str(fields.get('dataset_id') or '')
    if not dataset_name and linked_dataset_id:
        ds_row = dataset_service._data().repository('Dataset').get(
            key=RecordKey(linked_dataset_id), select=('name', 'project_id'),
        )
        if ds_row is not None and str(_fields(ds_row).get('project_id') or '') == str(project_id):
            dataset_name = str(_fields(ds_row).get('name') or '').strip()
    if not dataset_name:
        dataset_name = (repo_id.split('/')[-1] or repo_id or 'dataset').strip()[:120]

    try:
        with _admission_store(project_id) as admission:
            updated = admission.update(
                row.key,
                UpdateRecord({
                    'state': _STATE_QUEUED,
                    'dismissed': False,
                    'card_cancelled': False,
                    'superseded_by_id': None,
                    'result_status': '',
                    'processed_files': 0,
                    'error_message': '',
                }),
                expected_version=row.version,
                select=_IMPORT_FIELDS,
            )
    except PluginConflictError as exc:
        raise Conflict('导入作业状态已变化，请刷新后重试') from exc

    attempt = updated.version
    try:
        plugin.host_enqueue_task(
            'default',
            IMPORT_TASK_TYPE,
            {
                'job_id': str(job_id),
                'project_id': str(project_id),
                'provider': provider,
                'repo_id': repo_id,
                'revision': revision,
                'dataset_name': dataset_name,
                'version_label': str(fields.get('version_label') or ''),
                'actor_user_id': actor.user_id,
                'job_version': attempt,
            },
            idempotency_key=f'dataset-import-task:{job_id}:{attempt}',
        )
    except Exception as exc:
        try:
            _update_job(str(job_id), attempt, {'state': _STATE_FAILED, 'error_message': '导入任务投递失败，请重试'})
        except ImportCancelled:
            return _job(str(job_id))
        raise UpstreamUnavailable('导入任务投递失败，请重试') from exc
    return _job_payload(_fields(updated), record_id=str(job_id))


__all__ = (
    'cancel_import',
    'list_imports',
    'list_remote_commits',
    'resolved_revision',
    'resubmit_import',
    'start_import',
)
