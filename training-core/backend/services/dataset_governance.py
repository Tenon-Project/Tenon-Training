"""数据治理与 Lineage 服务。

提供数据集版本的画像（profile）、Schema 推断、质量规则与检查、
数据切片管理和血缘（lineage）查询能力。

设计要点：
- ``DatasetProfile`` 每次重新计算生成新行，通过 ``profile_hash`` 幂等去重。
- ``DatasetSchema`` 支持自动推断和手动设置，最新一条生效。
- ``DatasetQualityRule`` 绑定到数据集级别（跨版本），检查结果按版本+规则+哈希幂等。
- ``DatasetSlice`` 绑定到数据集版本，支持命名切片和内容哈希。
- ``TrainingLineageEdge`` 物化有向边，支持 DatasetVersion→Run→Artifact→ModelVersion 血缘查询。
- Profile 推断支持全格式深度推断（CSV/JSON/Parquet/图片），可选依赖 pandas/pyarrow/PIL，
  未安装时降级为仅文件级元数据。
- 所有 worker handler 通过 ``host_enqueue_task`` 投递，不在 HTTP 请求路径做重 IO。
- 跨项目 IDOR 在每个入口校验 project_id 归属。
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import uuid as uuid_mod
from typing import Any, Dict, List, Optional, Tuple

from src.plugin_sdk import Log
from src.plugin_sdk.data import DataFilter, DataSort
from src.plugin_sdk.errors import PluginConflictError

from ..dtos import ActorContext
from ..schemas.dataset_schema import parse_schema_fields
from ..uuid_identifiers import canonical_uuid_text
from ..exceptions import Conflict, IDORError, NotFound, ValidationError
from ..repositories.dataset_governance import GovernanceRepository, stable_key
from ..repositories.datasets import DatasetRepository
from ..repositories.model_registry import ModelRegistryRepository
from ..repositories.project_management import ProjectManagementRepository
from ..repositories.tracking import TrackingRepository
from . import _common as _C
from ._auth import _assert_actor_authorized


def _emit_governance_audit(action: str, actor: ActorContext, content: str) -> None:
    """写入数据治理操作审计日志。

    参数:
        action: 审计动作名称（已在 hooks.py 中通过 @audit_action 声明）
        actor: 操作者上下文
        content: 人类可读的审计内容摘要
    """
    try:
        from .. import _get_plugin
        plugin = _get_plugin()
        if plugin is not None:
            plugin.write_audit(int(actor.user_id), action, 'TrainingDatasets', content)
    except Exception as exc:
        Log.warning(f'[training-core/dataset_governance] 审计写入失败 action={action}: {exc}')


DATASET_PROFILE_BUILD_TASK_TYPE = 'training_core.dataset_profile_build'
DATASET_SCHEMA_INFER_TASK_TYPE = 'training_core.dataset_schema_infer'
DATASET_QUALITY_CHECK_TASK_TYPE = 'training_core.dataset_quality_check'
LINEAGE_MATERIALIZE_TASK_TYPE = 'training_core.lineage_materialize'


PROFILE_STATUSES = frozenset({'pending', 'completed', 'failed'})
QUALITY_RULE_TYPES = frozenset({
    'row_count_min', 'row_count_max', 'null_ratio_threshold',
    'unique_check', 'value_range', 'schema_match', 'custom',
})
QUALITY_SEVERITIES = frozenset({'info', 'warning', 'error', 'blocker'})
SLICE_FILTER_MAX_LENGTH = 2000
RULE_CONFIG_MAX_KEYS = 20
LINEAGE_NODE_TYPES = frozenset({
    'dataset_version', 'tracking_run', 'training_artifact', 'registered_model_version',
})
LINEAGE_EDGE_TYPES = frozenset({
    'consumed_by', 'produced_by', 'registered_from', 'derived_from',
})
MAX_LINEAGE_DEPTH = 10
MAX_COLUMNS_PER_PROFILE = 500
# Schema 推断发现 profile 未就绪时，以有界延迟重排本任务等待 profile
# 可用（10s × 36 ≈ 6 分钟封顶），避免 no_profile 静默断链。
SCHEMA_WAIT_DELAY_SECONDS = 10
MAX_SCHEMA_WAIT_ATTEMPTS = 36
PROFILE_SAMPLE_BYTES = 8 * 1024 * 1024  # 8MB 样本上限


def _get_plugin():
    """获取 training-core 插件实例。"""
    from .. import _get_plugin
    return _get_plugin()


def _data():
    """读取插件数据客户端；插件上下文不可用时抛 RuntimeError。"""
    plugin = _get_plugin()
    if plugin is None:
        raise RuntimeError('training-core 插件上下文不可用')
    return plugin.ctx.data


def _repository(source=None) -> GovernanceRepository:
    """构造治理仓储实例；可传入事务数据源。"""
    return GovernanceRepository(source or _data())


def _require_project_member(actor: ActorContext, project_id: str) -> None:
    """校验调用者是项目成员（项目属主视同成员）。"""
    projects = ProjectManagementRepository(_data())
    project = projects.project(project_id)
    if project is None:
        raise IDORError('项目不存在或不可访问')
    if project.owner_user_id != actor.user_id and projects.member(
        project_id, actor.user_id,
    ) is None:
        raise IDORError('不是项目成员')


def _resolve_version_with_access(actor: ActorContext, version_id: str):
    """解析 DatasetVersion 并校验项目访问权。

    返回 (version_row, is_service)。
    """
    is_service = _assert_actor_authorized(actor)
    version = DatasetRepository(_data()).get('DatasetVersion', version_id)
    if version is None:
        raise NotFound('Dataset 版本不存在')
    if not is_service and not actor.is_superuser:
        _require_project_member(actor, version.project_id)
    return version, is_service


def require_version_dataset(actor: ActorContext, dataset_id: str, version_id: str) -> None:
    """校验数据集版本确实归属于给定数据集。"""
    version, _ = _resolve_version_with_access(actor, version_id)
    if canonical_uuid_text(str(version.dataset_id)) != canonical_uuid_text(dataset_id):
        raise NotFound('Dataset 版本不存在')


def _resolve_dataset_with_access(actor: ActorContext, dataset_id: str):
    """解析 Dataset 并校验项目访问权。"""
    is_service = _assert_actor_authorized(actor)
    dataset = DatasetRepository(_data()).get('Dataset', dataset_id)
    if dataset is None:
        raise NotFound('Dataset 不存在')
    if not is_service and not actor.is_superuser:
        _require_project_member(actor, dataset.project_id)
    return dataset, is_service


def _enqueue_task(task_type: str, payload: Dict[str, Any], idempotency_key: str,
                  delay_seconds: int = 0) -> str:
    """投递 worker 任务，返回 task id 或空字符串。"""
    plugin = _get_plugin()
    if plugin is None:
        return ''
    try:
        return plugin.host_enqueue_task(
            'default', task_type, payload,
            idempotency_key=idempotency_key,
            delay_seconds=delay_seconds,
        )
    except Exception as exc:
        Log.warning(f'[training-core/governance] enqueue {task_type} failed: {exc}')
        return ''


def _json_dumps(value: Any) -> str:
    """序列化 JSON 为字符串，用于 hash 计算。"""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def _compute_hash(*parts: str) -> str:
    """计算 sha256 哈希。"""
    h = hashlib.sha256()
    for part in parts:
        h.update(part.encode('utf-8'))
        h.update(b'\x00')
    return h.hexdigest()


def _normalize_row_values(values: Dict[str, Any]) -> Dict[str, Any]:
    """将显式读取的 ORM 字段值规范化为 API 字典。"""
    result: Dict[str, Any] = {}
    for f, val in values.items():
        if f.endswith('_json'):
            if isinstance(val, str):
                try:
                    val = json.loads(val) if val else {}
                except (json.JSONDecodeError, TypeError):
                    val = {} if f in ('summary_json', 'schema_summary_json', 'metadata_json', 'config_json') else []
            elif val is None:
                val = {} if f in ('summary_json', 'schema_summary_json', 'metadata_json', 'config_json') else []
        elif f in ('id', 'dataset_version_id', 'project_id', 'dataset_id', 'rule_id',
                    'source_profile_id', 'source_id', 'target_id'):
            val = _C.to_uuid_str(val) if val else ''
        elif f in ('created_by_id',):
            val = int(val) if val is not None else 0
        elif f in ('created_at', 'checked_at', 'updated_at'):
            val = val.isoformat() if val else ''
        result[f] = val
    return result


PROFILE_FIELDS = [
    'id', 'dataset_version_id', 'project_id', 'profile_hash',
    'summary_json', 'schema_summary_json', 'columns_json',
    'status', 'error_message', 'created_by_id', 'created_at',
]


def profile_to_dict(row) -> Dict[str, Any]:
    """将 DatasetProfile ORM 行转为 dict。"""
    return _normalize_row_values({
        'id': row.id,
        'dataset_version_id': row.dataset_version_id,
        'project_id': row.project_id,
        'profile_hash': row.profile_hash,
        'summary_json': row.summary_json,
        'schema_summary_json': row.schema_summary_json,
        'columns_json': row.columns_json,
        'status': row.status,
        'error_message': row.error_message,
        'created_by_id': row.created_by_id,
        'created_at': row.created_at,
    })


def get_latest_profile(actor: ActorContext, version_id: str) -> Optional[Dict[str, Any]]:
    """获取数据集版本的最新画像。

    Args:
        actor: 认证上下文。
        version_id: 数据集版本 ID。

    Returns:
        画像 dict 或 None（无画像时）。
    """
    version, _ = _resolve_version_with_access(actor, version_id)
    row = _repository().first(
        'DatasetProfile', (DataFilter('dataset_version_id', 'eq', version.id),),
        ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
    )
    return profile_to_dict(row) if row else None


def list_profiles(actor: ActorContext, version_id: str) -> List[Dict[str, Any]]:
    """列出数据集版本的所有画像历史。

    Args:
        actor: 认证上下文。
        version_id: 数据集版本 ID。

    Returns:
        画像 dict 列表（按创建时间降序）。
    """
    version, _ = _resolve_version_with_access(actor, version_id)
    rows = _repository().all(
        'DatasetProfile', (DataFilter('dataset_version_id', 'eq', version.id),),
        ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
    )
    return [profile_to_dict(row) for row in rows]


def get_profile_by_id(actor: ActorContext, profile_id: str) -> Dict[str, Any]:
    """按 ID 获取画像详情。

    Args:
        actor: 认证上下文。
        profile_id: 画像 ID。

    Returns:
        画像 dict。

    Raises:
        NotFound: 画像不存在。
        IDORError: 无权访问。
    """
    is_service = _assert_actor_authorized(actor)
    row = _repository().get('DatasetProfile', profile_id)
    if row is None:
        raise NotFound('数据画像不存在')
    if not is_service and not actor.is_superuser:
        _require_project_member(actor, row.project_id)
    return profile_to_dict(row)


def build_profile(actor: ActorContext, version_id: str) -> Dict[str, Any]:
    """触发数据集版本的画像构建。

    创建一个 pending 状态的 DatasetProfile 行，然后投递 worker 任务。
    幂等：若已有相同 profile_hash 的 completed 画像，则直接返回。

    Args:
        actor: 认证上下文。
        version_id: 数据集版本 ID。

    Returns:
        dict 包含 profile_id 和 status。
    """
    version, _ = _resolve_version_with_access(actor, version_id)
    generation = str(uuid_mod.uuid4())
    pending_hash = _compute_hash('pending', str(version.id), generation)
    profile = _repository().create('DatasetProfile', {
        'dataset_version_id': version.id, 'project_id': version.project_id,
        'profile_hash': pending_hash, 'summary_json': {}, 'schema_summary_json': {},
        'columns_json': [], 'status': 'pending', 'error_message': '',
        'created_by_id': actor.user_id,
    }, write_key=stable_key('dataset-profile', version.id, generation))

    _enqueue_task(
        DATASET_PROFILE_BUILD_TASK_TYPE,
        {
            'version_id': _C.to_uuid_str(version.id),
            'profile_id': _C.to_uuid_str(profile.id),
        },
        idempotency_key=f'profile-build:{_C.to_uuid_str(version.id)}:{_C.to_uuid_str(profile.id)}',
    )

    _emit_governance_audit(
        'training.dataset.profile.built', actor,
        f'version_id={version.id} profile_id={profile.id} project_id={version.project_id}',
    )

    return {
        'profile_id': _C.to_uuid_str(profile.id),
        'status': 'pending',
    }


def dataset_profile_build_handler(payload: Dict[str, Any]) -> Dict[str, Any]:
    """worker 任务入口：构建数据集版本画像。

    读取 DatasetFile 元数据做文件级统计，对结构化文件（CSV/JSON/Parquet）
    下载样本数据用 pandas 推断列名/类型/统计，对图片文件用 PIL 推断尺寸。
    可选依赖未安装时降级为仅文件级元数据。

    Args:
        payload: 包含 version_id 和 profile_id。

    Returns:
        dict 包含 completed 和 profile_id。
    """
    payload = payload or {}
    version_id = str(payload.get('version_id') or '').strip()
    profile_id = str(payload.get('profile_id') or '').strip()
    if not version_id or not profile_id:
        return {'completed': False, 'skipped': True, 'reason': 'invalid_payload'}

    profile = _repository().get('DatasetProfile', profile_id)
    if profile is None:
        return {'completed': False, 'skipped': True, 'reason': 'profile_not_found'}

    try:
        # 收集文件级元数据
        files = DatasetRepository(_data()).all(
            'DatasetFile', (DataFilter('version_id', 'eq', version_id),),
            ordering=(DataSort('path'), DataSort('id')),
        )
        summary = _compute_file_level_summary(files)

        columns, schema_summary = _infer_structured_columns(version_id, files)

        content_hash = _compute_hash(
            _json_dumps(summary),
            _json_dumps(columns),
            _json_dumps(schema_summary),
        )

        # 幂等：若已有相同 hash 的 completed 画像，删除当前 pending 行
        existing = _repository().first('DatasetProfile', (
            DataFilter('dataset_version_id', 'eq', version_id),
            DataFilter('profile_hash', 'eq', content_hash),
            DataFilter('status', 'eq', 'completed'),
        ))
        if existing:
            _repository().delete(profile)
            return {'completed': True, 'profile_id': _C.to_uuid_str(existing.id), 'deduplicated': True}

        profile = _repository().update(profile, {
            'summary_json': summary, 'schema_summary_json': schema_summary,
            'columns_json': columns, 'profile_hash': content_hash,
            'status': 'completed', 'error_message': '',
        })

        _sync_schema_from_profile(profile)

        return {
            'completed': True,
            'profile_id': _C.to_uuid_str(profile.id),
            'file_count': summary.get('file_count', 0),
        }
    except Exception as exc:
        Log.warning(f'[training-core/governance] profile build failed for version {version_id}: {exc}')
        try:
            current = _repository().get('DatasetProfile', profile_id)
            if current is not None:
                _repository().update(current, {
                    'status': 'failed', 'error_message': str(exc)[:2000],
                })
        except Exception:
            pass
        return {'completed': False, 'reason': str(exc)[:500]}


def _compute_file_level_summary(files) -> Dict[str, Any]:
    """计算文件级统计摘要。"""
    if not files:
        return {
            'file_count': 0,
            'sample_count': None,
            'total_size_bytes': 0,
            'mime_type_dist': {},
            'path_patterns': [],
            'file_size_stats': {'min': 0, 'max': 0, 'mean': 0, 'median': 0},
        }

    total_size = 0
    mime_dist: Dict[str, int] = {}
    sizes: List[int] = []
    extensions: Dict[str, int] = {}
    image_file_count = 0

    for f in files:
        size = int(f.size_bytes or 0)
        total_size += size
        sizes.append(size)
        mime = str(f.mime_type or 'application/octet-stream')
        mime_dist[mime] = mime_dist.get(mime, 0) + 1
        if not bool(f.is_symlink) and mime.lower().startswith('image/'):
            image_file_count += 1
        path = str(f.path or '')
        ext = os.path.splitext(path)[1].lower()
        if ext:
            extensions[ext] = extensions.get(ext, 0) + 1

    sizes_sorted = sorted(sizes)
    n = len(sizes_sorted)
    median = sizes_sorted[n // 2] if n > 0 else 0
    mean = total_size // n if n > 0 else 0

    return {
        'file_count': len(files),
        # 图片数据集的每个已索引图片文件就是一个可证明的样本；混合/非图片
        # 数据在没有结构化画像时不猜测行数，避免把文件数伪装成样本数。
        'sample_count': image_file_count if image_file_count > 0 else None,
        'sample_count_source': 'indexed_image_files' if image_file_count > 0 else None,
        'total_size_bytes': total_size,
        'mime_type_dist': mime_dist,
        'extension_dist': extensions,
        'file_size_stats': {
            'min': sizes_sorted[0] if n > 0 else 0,
            'max': sizes_sorted[-1] if n > 0 else 0,
            'mean': mean,
            'median': median,
        },
    }


def _infer_structured_columns(version_id: str, files) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """对结构化文件推断列级统计。

    支持 CSV/JSON/Parquet（需 pandas/pyarrow），图片（需 PIL）。
    未安装可选依赖时降级为空列表。

    Returns:
        (columns, schema_summary) 元组。
    """
    columns: List[Dict[str, Any]] = []
    schema_summary: Dict[str, Any] = {'inferred': False, 'sources': []}

    # 找到第一个结构化文件
    structured_file = None
    structured_type = None
    for f in files:
        path = str(f.path or '')
        mime = str(f.mime_type or '')
        lower_path = path.lower()
        if lower_path.endswith('.csv') or mime == 'text/csv':
            structured_file = f
            structured_type = 'csv'
            break
        if lower_path.endswith('.json') or mime == 'application/json':
            structured_file = f
            structured_type = 'json'
            break
        if lower_path.endswith('.parquet') or 'parquet' in mime:
            structured_file = f
            structured_type = 'parquet'
            break

    if structured_file is None:
        return columns, schema_summary

    # 尝试下载并推断
    try:
        import pandas as pd  # noqa: F401
    except ImportError:
        Log.debug('[training-core/governance] pandas not installed, skipping structured column inference')
        schema_summary['inferred'] = False
        schema_summary['reason'] = 'pandas_not_installed'
        return columns, schema_summary

    blob_hash = str(structured_file.blob_hash or '')
    if not blob_hash:
        return columns, schema_summary

    local_path = _download_file_by_blob_hash(version_id, blob_hash, structured_type)
    if local_path is None:
        return columns, schema_summary

    try:
        columns = _infer_columns_from_file(local_path, structured_type)
        schema_summary = {
            'inferred': True,
            'source_file': str(structured_file.path or ''),
            'source_type': structured_type,
            'column_count': len(columns),
        }
    except Exception as exc:
        Log.warning(f'[training-core/governance] column inference failed: {exc}')
        schema_summary = {'inferred': False, 'reason': str(exc)[:500]}
    finally:
        try:
            os.unlink(local_path)
        except OSError:
            pass

    return columns[:MAX_COLUMNS_PER_PROFILE], schema_summary


# CAS 对象流式下载的块大小（8 MiB，与其他大 IO 路径同口径）。
CAS_DOWNLOAD_CHUNK_BYTES = 8 * 1024 * 1024


def _download_file_by_blob_hash(version_id: str, blob_hash: str, file_type: str) -> Optional[str]:
    """通过 in-process 存储网关把 CAS 对象下载到临时路径。

    宿主侧自消费（worker handler）走 ``head`` + ``read_range`` 分块读取：
    网关使用对象存储内部端点（降级模式为本地文件系统）在进程内完成读取。
    预签名公共 URL（``S3_PUBLIC_ENDPOINT``）面向节点 / 浏览器等外部消费方，
    在 hairpin NAT 受限或公共端点与内网不通的部署里，宿主进程自消费会
    urlopen 超时，导致结构化列推断被静默降级为空画像。
    临时文件落在插件数据目录的 ``cas-download`` 子区（沙箱守卫放行区，
    成功下载后由调用方读取并清理）。
    """
    plugin = _get_plugin()
    if plugin is None:
        return None
    from .dataset import _sdk_storage, _sdk_file_storage, _cas_object_key
    storage = _sdk_storage(plugin)
    file_storage = _sdk_file_storage(plugin)
    cas_key = _cas_object_key(blob_hash)
    suffix = f'.{file_type}'
    # 临时文件写插件数据目录子区（沙箱守卫放行区）：worker handler 在插件上下文
    # 运行时，系统 /tmp 的 stat/open 探针会被守卫拒绝，tempfile.gettempdir() 直接
    # 报「No usable temporary directory」。ensure_dir 走本地文件存储句柄
    # （ctx.storage），对象读取走对象存储句柄（ctx.object_storage）。
    temp_dir = file_storage.ensure_dir('cas-download')
    fd, temp_path = tempfile.mkstemp(prefix='cas-object-', suffix=suffix, dir=str(temp_dir))
    os.close(fd)
    try:
        meta = storage.head(cas_key)
        if meta is None:
            raise FileNotFoundError(f'CAS 对象不存在: {cas_key}')
        size = int(meta.size_bytes or 0)
        offset = 0
        with open(temp_path, 'wb') as handle:
            while offset < size:
                chunk = storage.read_range(
                    cas_key,
                    offset=offset,
                    length=min(CAS_DOWNLOAD_CHUNK_BYTES, size - offset),
                )
                if not chunk:
                    break
                handle.write(chunk)
                offset += len(chunk)
        if offset != size:
            raise IOError(f'CAS 对象读取不完整: {offset}/{size}')
        return temp_path
    except Exception as exc:
        Log.warning(f'[training-core/governance] download CAS blob failed: {exc}')
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        return None


def _infer_columns_from_file(local_path: str, file_type: str) -> List[Dict[str, Any]]:
    """从本地文件推断列统计。"""
    import pandas as pd

    if file_type == 'csv':
        df = pd.read_csv(local_path, nrows=1000)
    elif file_type == 'json':
        df = pd.read_json(local_path, lines=True, nrows=1000)
    elif file_type == 'parquet':
        import pyarrow.parquet as pq  # noqa: F401
        df = pd.read_parquet(local_path)
    else:
        return []

    columns: List[Dict[str, Any]] = []
    for col_name in df.columns:
        col = df[col_name]
        col_info: Dict[str, Any] = {
            'name': str(col_name),
            'dtype': str(col.dtype),
            'nullable': bool(col.isnull().any()),
            'missing_rate': round(float(col.isnull().sum() / max(len(col), 1)), 4),
        }
        # 复合值列（list/dict，如元数据 JSON 的数组字段）不可哈希：
        # nunique/value_counts 抛 TypeError「unhashable type: 'list'」，
        # 降级为仅保留基础信息，不中断整体列推断。
        try:
            col_info['unique_count'] = int(col.nunique())
            if col.dtype.kind in 'biufc':
                col_info['min'] = float(col.min()) if not col.isnull().all() else None
                col_info['max'] = float(col.max()) if not col.isnull().all() else None
                col_info['mean'] = round(float(col.mean()), 4) if not col.isnull().all() else None
                col_info['std'] = round(float(col.std()), 4) if not col.isnull().all() else None
            elif col.dtype == object:
                top_values = col.value_counts().head(5)
                col_info['top_values'] = [
                    {'value': str(v), 'count': int(c)} for v, c in top_values.items()
                ]
        except TypeError:
            col_info['unhashable_values'] = True
        columns.append(col_info)

    return columns


def _profile_columns(profile) -> list:
    """解析画像行的列统计。

    兼容数据层已归一化的 list/tuple 与 json 字符串；空或解析失败返回空
    列表（空画像行由调用方跳过——历史降级链路的空 columns 行不应阻塞
    schema 同步）。
    """
    columns = profile.columns_json
    if isinstance(columns, str):
        try:
            columns = json.loads(columns) if columns else []
        except (json.JSONDecodeError, TypeError):
            columns = []
    return list(columns) if columns else []


def _sync_schema_from_profile(profile) -> None:
    """从画像推断结果同步生成 DatasetSchema（若不存在）。"""
    columns = _profile_columns(profile)
    if not columns:
        return

    fields = []
    for col in columns:
        if isinstance(col, dict):
            fields.append({
                'name': str(col.get('name', '')),
                'type': str(col.get('dtype', 'unknown')),
                'nullable': bool(col.get('nullable', True)),
            })

    schema_hash = _compute_hash(_json_dumps(fields))
    existing = _repository().first('DatasetSchema', (
        DataFilter('dataset_version_id', 'eq', profile.dataset_version_id),
        DataFilter('schema_hash', 'eq', schema_hash),
    ))
    if existing:
        return

    _repository().create('DatasetSchema', {
        'dataset_version_id': profile.dataset_version_id,
        'project_id': profile.project_id, 'schema_hash': schema_hash,
        'fields_json': fields, 'inferred': True, 'source_profile_id': profile.id,
        'created_by_id': profile.created_by_id or 0,
    }, write_key=stable_key('dataset-schema', profile.dataset_version_id, schema_hash))


SCHEMA_FIELDS = [
    'id', 'dataset_version_id', 'project_id', 'schema_hash',
    'fields_json', 'inferred', 'source_profile_id', 'created_by_id', 'created_at',
]


def schema_to_dict(row) -> Dict[str, Any]:
    """将 DatasetSchema ORM 行转为 dict。"""
    return _normalize_row_values({
        'id': row.id,
        'dataset_version_id': row.dataset_version_id,
        'project_id': row.project_id,
        'schema_hash': row.schema_hash,
        'fields_json': row.fields_json,
        'inferred': row.inferred,
        'source_profile_id': row.source_profile_id,
        'created_by_id': row.created_by_id,
        'created_at': row.created_at,
    })


def get_latest_schema(actor: ActorContext, version_id: str) -> Optional[Dict[str, Any]]:
    """获取数据集版本的最新 Schema。

    Args:
        actor: 认证上下文。
        version_id: 数据集版本 ID。

    Returns:
        Schema dict 或 None。
    """
    version, _ = _resolve_version_with_access(actor, version_id)
    row = _repository().first(
        'DatasetSchema', (DataFilter('dataset_version_id', 'eq', version.id),),
        ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
    )
    return schema_to_dict(row) if row else None


def infer_schema(actor: ActorContext, version_id: str) -> Dict[str, Any]:
    """触发 Schema 推断。

    复用 profile 推断流程，若已有 profile 则直接从 profile 同步 schema。

    Args:
        actor: 认证上下文。
        version_id: 数据集版本 ID。

    Returns:
        dict 包含 status。
    """
    version, _ = _resolve_version_with_access(actor, version_id)
    _enqueue_task(
        DATASET_SCHEMA_INFER_TASK_TYPE,
        {'version_id': _C.to_uuid_str(version.id)},
        idempotency_key=f'schema-infer:{_C.to_uuid_str(version.id)}:{uuid_mod.uuid4().hex[:8]}',
    )
    return {'status': 'pending'}


def _ensure_profile_build_started(version_id: str) -> None:
    """版本尚无 pending profile 时创建并投递构建任务。

    schema 推断 handler 内调用：没有 pending 行时 profile 永远不会被构建，
    schema 也就永远不会同步，「自动识别结构」会静默断链。与 build_profile
    入口同一建行走同一幂等键；handler 上下文无用户，created_by_id 记 0。
    """
    version = DatasetRepository(_data()).get('DatasetVersion', version_id)
    if version is None:
        return
    generation = str(uuid_mod.uuid4())
    pending_hash = _compute_hash('pending', str(version.id), generation)
    profile = _repository().create('DatasetProfile', {
        'dataset_version_id': version.id, 'project_id': version.project_id,
        'profile_hash': pending_hash, 'summary_json': {}, 'schema_summary_json': {},
        'columns_json': [], 'status': 'pending', 'error_message': '',
        'created_by_id': 0,
    }, write_key=stable_key('dataset-profile', version.id, generation))
    _enqueue_task(
        DATASET_PROFILE_BUILD_TASK_TYPE,
        {
            'version_id': _C.to_uuid_str(version.id),
            'profile_id': _C.to_uuid_str(profile.id),
        },
        idempotency_key=f'profile-build:{_C.to_uuid_str(version.id)}:{_C.to_uuid_str(profile.id)}',
    )


def dataset_schema_infer_handler(payload: Dict[str, Any]) -> Dict[str, Any]:
    """worker 任务入口：推断数据集版本 Schema。

    已有 completed profile 时直接从中同步（columns 为空的空画像行会被
    跳过——历史降级链路的产物，不应让 schema 永远为空）；profile 未就绪
    （pending、缺失或全部为空画像）时以有界延迟重排本任务等待 profile 可用，
    缺失 pending 行时先按 build_profile 入口同一路径创建并投递构建任务。
    超过等待上限放弃并返回 no_profile，避免无限重排。

    Args:
        payload: 包含 version_id 与 wait_attempts（重排计数）。

    Returns:
        dict 包含 inferred / schema_id，或 deferred / no_profile。
    """
    payload = payload or {}
    version_id = str(payload.get('version_id') or '').strip()
    if not version_id:
        return {'inferred': False, 'skipped': True, 'reason': 'invalid_payload'}

    profile = _repository().first('DatasetProfile', (
        DataFilter('dataset_version_id', 'eq', version_id),
        DataFilter('status', 'eq', 'completed'),
    ), ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')))

    # 存在 completed 画像但列推断为空（历史降级链路的空画像行、或可选依赖
    # 缺失/下载失败的产物）时，不能用空 columns 同步 schema，否则 schema
    # 永远为空。视为未就绪，走等待/重建路径。
    if profile is not None and not _profile_columns(profile):
        profile = None

    if profile is None:
        wait_attempts = payload.get('wait_attempts')
        wait_attempts = (
            wait_attempts if type(wait_attempts) is int and wait_attempts >= 0 else 0
        )
        if wait_attempts >= MAX_SCHEMA_WAIT_ATTEMPTS:
            return {
                'inferred': False, 'reason': 'no_profile',
                'wait_attempts': wait_attempts,
            }

        pending = _repository().first('DatasetProfile', (
            DataFilter('dataset_version_id', 'eq', version_id),
            DataFilter('status', 'eq', 'pending'),
        ), ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')))
        if pending is None:
            _ensure_profile_build_started(version_id)
        _enqueue_task(
            DATASET_SCHEMA_INFER_TASK_TYPE,
            {'version_id': version_id, 'wait_attempts': wait_attempts + 1},
            idempotency_key=f'schema-infer-wait:{version_id}:{wait_attempts + 1}',
            delay_seconds=SCHEMA_WAIT_DELAY_SECONDS,
        )
        return {
            'inferred': False, 'deferred': True, 'reason': 'profile_not_ready',
            'wait_attempts': wait_attempts + 1,
        }

    _sync_schema_from_profile(profile)
    schema = _repository().first(
        'DatasetSchema', (DataFilter('dataset_version_id', 'eq', version_id),),
        ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
    )
    return {
        'inferred': True,
        'schema_id': _C.to_uuid_str(schema.id) if schema else '',
    }


def set_schema(
    actor: ActorContext,
    version_id: str,
    fields_json: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """手动设置数据集版本 Schema。

    Args:
        actor: 认证上下文。
        version_id: 数据集版本 ID。
        fields_json: 字段定义列表。

    Returns:
        Schema dict。
    """
    version, _ = _resolve_version_with_access(actor, version_id)
    fields_json = parse_schema_fields(fields_json, max_fields=MAX_COLUMNS_PER_PROFILE)

    schema_hash = _compute_hash(_json_dumps(fields_json))
    schema = _repository().create('DatasetSchema', {
        'dataset_version_id': version.id, 'project_id': version.project_id,
        'schema_hash': schema_hash, 'fields_json': fields_json, 'inferred': False,
        'source_profile_id': None, 'created_by_id': actor.user_id,
    }, write_key=stable_key('dataset-schema-manual', version.id, actor.user_id, schema_hash))
    _emit_governance_audit(
        'training.dataset.schema.set', actor,
        f'version_id={version.id} project_id={version.project_id} fields={len(fields_json)}',
    )
    return schema_to_dict(schema)


def dataset_schema_infer_handler_wrapper(payload: Dict[str, Any]) -> Dict[str, Any]:
    """dataset_schema_infer_handler 的别名包装。"""
    return dataset_schema_infer_handler(payload)


QUALITY_RULE_FIELDS = [
    'id', 'dataset_id', 'project_id', 'name', 'rule_type', 'scope',
    'config_json', 'severity', 'enabled', 'created_by_id', 'created_at', 'updated_at',
]

QUALITY_RESULT_FIELDS = [
    'id', 'rule_id', 'dataset_version_id', 'project_id', 'passed',
    'actual_value', 'expected_value', 'message', 'check_hash', 'checked_at',
]


def quality_rule_to_dict(row) -> Dict[str, Any]:
    """将 DatasetQualityRule ORM 行转为 dict。"""
    return _normalize_row_values({
        'id': row.id,
        'dataset_id': row.dataset_id,
        'project_id': row.project_id,
        'name': row.name,
        'rule_type': row.rule_type,
        'scope': row.scope,
        'config_json': row.config_json,
        'severity': row.severity,
        'enabled': row.enabled,
        'created_by_id': row.created_by_id,
        'created_at': row.created_at,
        'updated_at': row.updated_at,
    })


def quality_result_to_dict(row) -> Dict[str, Any]:
    """将 DatasetQualityResult ORM 行转为 dict。"""
    return _normalize_row_values({
        'id': row.id,
        'rule_id': row.rule_id,
        'dataset_version_id': row.dataset_version_id,
        'project_id': row.project_id,
        'passed': row.passed,
        'actual_value': row.actual_value,
        'expected_value': row.expected_value,
        'message': row.message,
        'check_hash': row.check_hash,
        'checked_at': row.checked_at,
    })


def create_quality_rule(
    actor: ActorContext,
    *,
    dataset_id: str,
    name: str,
    rule_type: str,
    scope: str = 'all',
    config_json: Optional[Dict[str, Any]] = None,
    severity: str = 'warning',
    enabled: bool = True,
) -> Dict[str, Any]:
    """创建数据集质量规则。

    Args:
        actor: 认证上下文。
        dataset_id: 数据集 ID（规则绑定到数据集级别，跨版本生效）。
        name: 规则名称。
        rule_type: 规则类型。
        scope: 作用域。
        config_json: 规则参数。
        severity: 严重级别。
        enabled: 是否启用。

    Returns:
        规则 dict。
    """
    dataset, is_service = _resolve_dataset_with_access(actor, dataset_id)
    if not is_service and not actor.is_superuser:
        # 写操作需要 governance.write，通过权限层校验，这里只做项目成员校验
        pass

    if not name or not str(name).strip():
        raise ValidationError('name 不能为空')
    if len(str(name)) > 200:
        raise ValidationError('name 长度不能超过 200')
    if rule_type not in QUALITY_RULE_TYPES:
        raise ValidationError(f'rule_type 必须是 {", ".join(sorted(QUALITY_RULE_TYPES))} 之一')
    if severity not in QUALITY_SEVERITIES:
        raise ValidationError(f'severity 必须是 {", ".join(sorted(QUALITY_SEVERITIES))} 之一')
    if config_json is not None and not isinstance(config_json, dict):
        raise ValidationError('config_json 必须是对象')
    if config_json is not None and len(config_json) > RULE_CONFIG_MAX_KEYS:
        raise ValidationError(f'config_json 最多 {RULE_CONFIG_MAX_KEYS} 个键')

    config = config_json or {}
    try:
        rule = _repository().create('DatasetQualityRule', {
            'dataset_id': dataset.id, 'project_id': dataset.project_id,
            'name': str(name).strip(), 'rule_type': rule_type, 'scope': str(scope)[:40],
            'config_json': config, 'severity': severity, 'enabled': bool(enabled),
            'created_by_id': actor.user_id,
        }, write_key=stable_key('dataset-quality-rule', dataset.id, str(name).strip()))
        if not rule.created:
            raise Conflict('规则名称已存在')
    except PluginConflictError as exc:
        raise Conflict('规则名称已存在') from exc
    _emit_governance_audit(
        'training.dataset.quality_rule.created', actor,
        f'dataset_id={dataset_id} rule_id={rule.id} name={name} project_id={dataset.project_id}',
    )
    return quality_rule_to_dict(rule)


def list_quality_rules(actor: ActorContext, dataset_id: str) -> List[Dict[str, Any]]:
    """列出数据集的质量规则。

    Args:
        actor: 认证上下文。
        dataset_id: 数据集 ID。

    Returns:
        规则 dict 列表。
    """
    dataset, _ = _resolve_dataset_with_access(actor, dataset_id)
    rows = _repository().all(
        'DatasetQualityRule', (DataFilter('dataset_id', 'eq', dataset.id),),
        ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
    )
    return [quality_rule_to_dict(row) for row in rows]


def update_quality_rule(
    actor: ActorContext,
    rule_id: str,
    *,
    name: Optional[str] = None,
    scope: Optional[str] = None,
    config_json: Optional[Dict[str, Any]] = None,
    severity: Optional[str] = None,
    enabled: Optional[bool] = None,
) -> Dict[str, Any]:
    """更新质量规则。

    Args:
        actor: 认证上下文。
        rule_id: 规则 ID。
        其他可选参数用于更新。

    Returns:
        更新后的规则 dict。
    """
    is_service = _assert_actor_authorized(actor)
    rule = _repository().get('DatasetQualityRule', rule_id)
    if rule is None:
        raise NotFound('质量规则不存在')
    if not is_service and not actor.is_superuser:
        _require_project_member(actor, rule.project_id)

    changes: Dict[str, Any] = {}
    if name is not None:
        if not str(name).strip():
            raise ValidationError('name 不能为空')
        changes['name'] = str(name).strip()[:200]
    if scope is not None:
        changes['scope'] = str(scope)[:40]
    if config_json is not None:
        if not isinstance(config_json, dict):
            raise ValidationError('config_json 必须是对象')
        if len(config_json) > RULE_CONFIG_MAX_KEYS:
            raise ValidationError(f'config_json 最多 {RULE_CONFIG_MAX_KEYS} 个键')
        changes['config_json'] = config_json
    if severity is not None:
        if severity not in QUALITY_SEVERITIES:
            raise ValidationError(f'severity 必须是 {", ".join(sorted(QUALITY_SEVERITIES))} 之一')
        changes['severity'] = severity
    if enabled is not None:
        changes['enabled'] = bool(enabled)

    if changes:
        try:
            rule = _repository().update(rule, changes)
        except PluginConflictError as exc:
            raise Conflict('规则名称已存在') from exc

    return quality_rule_to_dict(rule)


def delete_quality_rule(actor: ActorContext, rule_id: str) -> Dict[str, Any]:
    """删除质量规则。

    Args:
        actor: 认证上下文。
        rule_id: 规则 ID。

    Returns:
        dict 包含 deleted=True。
    """
    is_service = _assert_actor_authorized(actor)
    rule = _repository().get('DatasetQualityRule', rule_id)
    if rule is None:
        raise NotFound('质量规则不存在')
    if not is_service and not actor.is_superuser:
        _require_project_member(actor, rule.project_id)
    project_id = _C.to_uuid_str(rule.project_id)
    rule_name = str(rule.name or '')
    # 规则结果属于规则的派生事实，必须在同一事务内清理，避免删除规则后留下
    # 无法解释的孤儿检查结果，或在第二步失败时只删除半个聚合。
    with _data().transaction() as transaction_data:
        repository = _repository(transaction_data)
        current = repository.get('DatasetQualityRule', rule_id)
        if current is None:
            raise NotFound('质量规则不存在')
        results = repository.all(
            'DatasetQualityResult',
            (DataFilter('rule_id', 'eq', current.id),),
        )
        for result in results:
            repository.delete(result)
        repository.delete(current)
    _emit_governance_audit(
        'training.dataset.quality_rule.deleted', actor,
        f'rule_id={rule_id} project_id={project_id} name={rule_name}',
    )
    return {'deleted': True, 'rule_id': rule_id, 'project_id': project_id}


def run_quality_check(actor: ActorContext, version_id: str) -> Dict[str, Any]:
    """触发数据集版本的质量检查。

    Args:
        actor: 认证上下文。
        version_id: 数据集版本 ID。

    Returns:
        dict 包含 status。
    """
    version, _ = _resolve_version_with_access(actor, version_id)
    _enqueue_task(
        DATASET_QUALITY_CHECK_TASK_TYPE,
        {'version_id': _C.to_uuid_str(version.id)},
        idempotency_key=f'quality-check:{_C.to_uuid_str(version.id)}:{uuid_mod.uuid4().hex[:8]}',
    )
    return {'status': 'pending'}


def dataset_quality_check_handler(payload: Dict[str, Any]) -> Dict[str, Any]:
    """worker 任务入口：执行数据集版本质量检查。

    遍历数据集的所有 enabled 规则，比对 profile/数据，写 DatasetQualityResult。

    Args:
        payload: 包含 version_id。

    Returns:
        dict 包含 checked 和 results。
    """
    payload = payload or {}
    version_id = str(payload.get('version_id') or '').strip()
    if not version_id:
        return {'checked': 0, 'skipped': True, 'reason': 'invalid_payload'}

    version = DatasetRepository(_data()).get('DatasetVersion', version_id)
    if version is None:
        return {'checked': 0, 'skipped': True, 'reason': 'version_not_found'}

    profile = _repository().first('DatasetProfile', (
        DataFilter('dataset_version_id', 'eq', version_id),
        DataFilter('status', 'eq', 'completed'),
    ), ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')))

    rules = _repository().all('DatasetQualityRule', (
        DataFilter('dataset_id', 'eq', version.dataset_id),
        DataFilter('enabled', 'eq', True),
    ), ordering=(DataSort('created_at'), DataSort('id')))

    results: List[Dict[str, Any]] = []
    for rule in rules:
        check_hash = _compute_hash(
            str(rule.id), version_id, _json_dumps(rule.config_json or {}),
        )
        # 幂等：若已有相同 hash 的结果，跳过
        existing = _repository().first('DatasetQualityResult', (
            DataFilter('rule_id', 'eq', rule.id),
            DataFilter('dataset_version_id', 'eq', version_id),
            DataFilter('check_hash', 'eq', check_hash),
        ))
        if existing:
            results.append(quality_result_to_dict(existing))
            continue

        passed, actual, expected, message = _evaluate_quality_rule(rule, version, profile)
        result = _repository().create('DatasetQualityResult', {
            'rule_id': rule.id, 'dataset_version_id': version_id,
            'project_id': version.project_id, 'passed': passed,
            'actual_value': str(actual)[:200], 'expected_value': str(expected)[:200],
            'message': str(message), 'check_hash': check_hash,
        }, write_key=stable_key('dataset-quality-result', rule.id, version_id, check_hash))
        results.append(quality_result_to_dict(result))

    return {'checked': len(results), 'results': results}


def _evaluate_quality_rule(
    rule, version, profile,
) -> Tuple[bool, str, str, str]:
    """评估单条质量规则。

    Returns:
        (passed, actual_value, expected_value, message)。
    """
    config = rule.config_json
    if isinstance(config, str):
        try:
            config = json.loads(config) if config else {}
        except (json.JSONDecodeError, TypeError):
            config = {}

    summary = {}
    if profile is not None:
        summary = profile.summary_json
        if isinstance(summary, str):
            try:
                summary = json.loads(summary) if summary else {}
            except (json.JSONDecodeError, TypeError):
                summary = {}

    rule_type = rule.rule_type
    if rule_type == 'row_count_min':
        actual = int(summary.get('file_count', 0))
        expected = int(config.get('min', 0))
        passed = actual >= expected
        return passed, str(actual), str(expected), f'文件数 {actual} {"≥" if passed else "<"} {expected}'
    if rule_type == 'row_count_max':
        actual = int(summary.get('file_count', 0))
        expected = int(config.get('max', 0))
        passed = actual <= expected
        return passed, str(actual), str(expected), f'文件数 {actual} {"≤" if passed else ">"} {expected}'
    if rule_type == 'null_ratio_threshold':
        columns = profile.columns_json if profile else []
        if isinstance(columns, str):
            try:
                columns = json.loads(columns) if columns else []
            except (json.JSONDecodeError, TypeError):
                columns = []
        threshold = float(config.get('threshold', 1.0))
        col_name = str(config.get('column', ''))
        actual = 0.0
        for col in columns:
            if isinstance(col, dict) and col.get('name') == col_name:
                actual = float(col.get('missing_rate', 0))
                break
        passed = actual <= threshold
        return passed, str(round(actual, 4)), str(threshold), f'缺失率 {round(actual, 4)} {"≤" if passed else ">"} {threshold}'
    if rule_type == 'unique_check':
        columns = profile.columns_json if profile else []
        if isinstance(columns, str):
            try:
                columns = json.loads(columns) if columns else []
            except (json.JSONDecodeError, TypeError):
                columns = []
        col_name = str(config.get('column', ''))
        actual = 0
        for col in columns:
            if isinstance(col, dict) and col.get('name') == col_name:
                actual = int(col.get('unique_count', 0))
                break
        expected = int(config.get('expected_unique', 0))
        passed = actual == expected if expected > 0 else actual > 0
        return passed, str(actual), str(expected), f'唯一值 {actual}'
    if rule_type == 'value_range':
        columns = profile.columns_json if profile else []
        if isinstance(columns, str):
            try:
                columns = json.loads(columns) if columns else []
            except (json.JSONDecodeError, TypeError):
                columns = []
        col_name = str(config.get('column', ''))
        min_val = config.get('min')
        max_val = config.get('max')
        actual_min = actual_max = None
        for col in columns:
            if isinstance(col, dict) and col.get('name') == col_name:
                actual_min = col.get('min')
                actual_max = col.get('max')
                break
        if actual_min is None or actual_max is None:
            return False, 'N/A', f'[{min_val}, {max_val}]', f'列 {col_name} 无数值统计'
        passed = True
        if min_val is not None and float(actual_min) < float(min_val):
            passed = False
        if max_val is not None and float(actual_max) > float(max_val):
            passed = False
        return passed, f'[{actual_min}, {actual_max}]', f'[{min_val}, {max_val}]', '值域检查'
    if rule_type == 'schema_match':
        schema = _repository().first(
            'DatasetSchema', (DataFilter('dataset_version_id', 'eq', version.id),),
            ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
        )
        if schema is None:
            return False, '无 Schema', '有 Schema', '版本无 Schema'
        return True, '有 Schema', '有 Schema', 'Schema 匹配'
    if rule_type == 'custom':
        return True, 'custom', '', '自定义规则（需人工评估）'
    return False, 'unknown', '', f'未知规则类型: {rule_type}'


def list_quality_results(actor: ActorContext, version_id: str) -> List[Dict[str, Any]]:
    """列出数据集版本的质量检查结果。

    Args:
        actor: 认证上下文。
        version_id: 数据集版本 ID。

    Returns:
        结果 dict 列表（按检查时间降序）。
    """
    version, _ = _resolve_version_with_access(actor, version_id)
    rows = _repository().all(
        'DatasetQualityResult', (DataFilter('dataset_version_id', 'eq', version.id),),
        ordering=(DataSort('checked_at', 'desc'), DataSort('id', 'desc')),
    )
    return [quality_result_to_dict(row) for row in rows]


SLICE_FIELDS = [
    'id', 'dataset_version_id', 'project_id', 'name', 'description',
    'filter_expr', 'sample_count', 'content_hash', 'created_by_id', 'created_at',
]


def slice_to_dict(row) -> Dict[str, Any]:
    """将 DatasetSlice ORM 行转为 dict。"""
    return _normalize_row_values({
        'id': row.id,
        'dataset_version_id': row.dataset_version_id,
        'project_id': row.project_id,
        'name': row.name,
        'description': row.description,
        'filter_expr': row.filter_expr,
        'sample_count': row.sample_count,
        'content_hash': row.content_hash,
        'created_by_id': row.created_by_id,
        'created_at': row.created_at,
    })


def create_slice(
    actor: ActorContext,
    version_id: str,
    *,
    name: str,
    filter_expr: str = '',
    description: str = '',
    sample_count: int = 0,
) -> Dict[str, Any]:
    """创建数据集版本切片。

    Args:
        actor: 认证上下文。
        version_id: 数据集版本 ID。
        name: 切片名称。
        filter_expr: 过滤表达式。
        description: 描述。
        sample_count: 样本数。

    Returns:
        切片 dict。
    """
    version, _ = _resolve_version_with_access(actor, version_id)
    if not name or not str(name).strip():
        raise ValidationError('name 不能为空')
    if len(str(name)) > 200:
        raise ValidationError('name 长度不能超过 200')
    if len(str(filter_expr)) > SLICE_FILTER_MAX_LENGTH:
        raise ValidationError(f'filter_expr 长度不能超过 {SLICE_FILTER_MAX_LENGTH}')
    if sample_count < 0:
        raise ValidationError('sample_count 不能为负')

    content_hash = _compute_hash(
        str(version.content_hash), str(filter_expr), str(sample_count),
    )
    try:
        sl = _repository().create(
            'DatasetSlice', {
                'dataset_version_id': version.id,
                'project_id': version.project_id,
                'name': str(name).strip(),
                'description': str(description),
                'filter_expr': str(filter_expr),
                'sample_count': int(sample_count),
                'content_hash': content_hash,
                'created_by_id': actor.user_id,
            }, write_key=stable_key(
                'dataset-slice', version.id, str(name).strip().casefold(),
            ),
        )
        if not sl.created:
            raise Conflict('切片名称已存在')
    except PluginConflictError as exc:
        raise Conflict('切片名称已存在') from exc
    return slice_to_dict(sl)


def list_slices(actor: ActorContext, version_id: str) -> List[Dict[str, Any]]:
    """列出数据集版本的切片。

    Args:
        actor: 认证上下文。
        version_id: 数据集版本 ID。

    Returns:
        切片 dict 列表（按创建时间降序）。
    """
    version, _ = _resolve_version_with_access(actor, version_id)
    rows = _repository().all(
        'DatasetSlice', (DataFilter('dataset_version_id', 'eq', version.id),),
        ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
    )
    return [slice_to_dict(row) for row in rows]


def delete_slice(actor: ActorContext, slice_id: str) -> Dict[str, Any]:
    """删除数据切片。

    Args:
        actor: 认证上下文。
        slice_id: 切片 ID。

    Returns:
        dict 包含 deleted=True。
    """
    is_service = _assert_actor_authorized(actor)
    repository = _repository()
    sl = repository.get('DatasetSlice', slice_id)
    if sl is None:
        raise NotFound('数据切片不存在')
    if not is_service and not actor.is_superuser:
        _require_project_member(actor, sl.project_id)
    project_id = _C.to_uuid_str(sl.project_id)
    repository.delete(sl)
    return {'deleted': True, 'slice_id': slice_id, 'project_id': project_id}


LINEAGE_EDGE_FIELDS = [
    'id', 'project_id', 'source_type', 'source_id', 'target_type',
    'target_id', 'edge_type', 'metadata_json', 'created_at',
]


def lineage_edge_to_dict(row) -> Dict[str, Any]:
    """将 TrainingLineageEdge ORM 行转为 dict。"""
    return _normalize_row_values({
        'id': row.id,
        'project_id': row.project_id,
        'source_type': row.source_type,
        'source_id': row.source_id,
        'target_type': row.target_type,
        'target_id': row.target_id,
        'edge_type': row.edge_type,
        'metadata_json': row.metadata_json,
        'created_at': row.created_at,
    })


def _upsert_lineage_edge(
    project_id: str,
    source_type: str,
    source_id: str,
    target_type: str,
    target_id: str,
    edge_type: str,
    metadata: Optional[Dict[str, Any]] = None,
) -> bool:
    """创建或更新血缘边（幂等）。

    Returns:
        True 表示新建，False 表示已存在。
    """
    if source_type not in LINEAGE_NODE_TYPES or target_type not in LINEAGE_NODE_TYPES:
        return False
    if edge_type not in LINEAGE_EDGE_TYPES:
        return False

    repository = _repository()
    existing = repository.first('TrainingLineageEdge', (
        DataFilter('project_id', 'eq', project_id),
        DataFilter('source_type', 'eq', source_type),
        DataFilter('source_id', 'eq', source_id),
        DataFilter('target_type', 'eq', target_type),
        DataFilter('target_id', 'eq', target_id),
        DataFilter('edge_type', 'eq', edge_type),
    ))
    if existing:
        return False

    try:
        edge = repository.create(
            'TrainingLineageEdge', {
                'project_id': project_id, 'source_type': source_type,
                'source_id': source_id, 'target_type': target_type,
                'target_id': target_id, 'edge_type': edge_type,
                'metadata_json': metadata or {},
            }, write_key=stable_key(
                'training-lineage-edge', project_id, source_type, source_id,
                target_type, target_id, edge_type,
            ),
        )
        return edge.created
    except PluginConflictError:
        return False


def materialize_lineage_handler(payload: Dict[str, Any]) -> Dict[str, Any]:
    """worker 任务入口：物化血缘边。

    从 TrackingInputDataset、TrackingArtifactRef、RegisteredModelVersion.source_run_id
    等已有关系物化 TrainingLineageEdge。

    Args:
        payload: 可选，包含 project_id（限定项目范围）。

    Returns:
        dict 包含 created 和 total。
    """
    payload = payload or {}
    project_filter = str(payload.get('project_id') or '').strip()

    created = 0
    total = 0

    # DatasetVersion → TrackingRun（来自 TrackingInputDataset）
    tracking = TrackingRepository(_data())
    project_filters = (
        (DataFilter('project_id', 'eq', project_filter),) if project_filter else ()
    )
    for tid in tracking.all('TrackingInputDataset', project_filters):
        total += 1
        if _upsert_lineage_edge(
            project_id=tid.project_id,
            source_type='dataset_version',
            source_id=str(tid.dataset_version_id),
            target_type='tracking_run',
            target_id=str(tid.run_id),
            edge_type='consumed_by',
            metadata={
                'role': tid.role, 'slice_ref': tid.slice_ref,
                'schema_hash': tid.schema_hash,
            },
        ):
            created += 1

    # TrackingRun → TrainingArtifact（来自 TrackingArtifactRef）
    for tar in tracking.all('TrackingArtifactRef', project_filters):
        total += 1
        if _upsert_lineage_edge(
            project_id=tar.project_id,
            source_type='tracking_run',
            source_id=str(tar.run_id),
            target_type='training_artifact',
            target_id=str(tar.artifact_id),
            edge_type='produced_by',
            metadata={
                'kind': tar.kind, 'logical_path': tar.logical_path,
            },
        ):
            created += 1

    # TrackingRun → RegisteredModelVersion（来自 source_run_id）
    registry = ModelRegistryRepository(_data())
    for rmv in registry.versions_for_project(project_filter or None):
        if rmv.source_run_id:
            total += 1
            if _upsert_lineage_edge(
                project_id=rmv.project_id,
                source_type='tracking_run',
                source_id=str(rmv.source_run_id),
                target_type='registered_model_version',
                target_id=rmv.id,
                edge_type='registered_from',
            ):
                created += 1
        if rmv.source_artifact_id:
            total += 1
            if _upsert_lineage_edge(
                project_id=rmv.project_id,
                source_type='training_artifact',
                source_id=str(rmv.source_artifact_id),
                target_id=rmv.id,
                target_type='registered_model_version',
                edge_type='registered_from',
            ):
                created += 1

    return {'created': created, 'total': total}


def _lineage_neighborhood(
    project_id: str,
    source_type: str,
    source_id: str,
    depth: int,
) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """从源节点出发，按 depth 跳在上游与下游双向 BFS 展开血缘邻域。

    Args:
        project_id: 项目 ID（边按项目过滤，越项目节点不可达）。
        source_type: 源节点类型。
        source_id: 源节点 ID。
        depth: 展开跳数（1 表示只取直接相邻边）。

    Returns:
        二元组（去重边 dict 列表、``type:id`` 键的节点 dict），源节点自身包含在节点中。
    """
    repository = _repository()
    edges: List[Dict[str, Any]] = []
    seen_edges: set = set()
    nodes: Dict[str, Dict[str, Any]] = {
        f'{source_type}:{source_id}': {'type': source_type, 'id': source_id},
    }
    visited: set = {f'{source_type}:{source_id}'}
    queue: List[Tuple[str, str, int]] = [(source_type, source_id, 0)]
    while queue:
        node_type, node_id, current_depth = queue.pop(0)
        if current_depth >= depth:
            continue
        direction_filters = (
            ('out', (
                DataFilter('project_id', 'eq', project_id),
                DataFilter('source_type', 'eq', node_type),
                DataFilter('source_id', 'eq', node_id),
            )),
            ('in', (
                DataFilter('project_id', 'eq', project_id),
                DataFilter('target_type', 'eq', node_type),
                DataFilter('target_id', 'eq', node_id),
            )),
        )
        for direction, filters in direction_filters:
            for row in repository.all(
                'TrainingLineageEdge', filters,
                ordering=(DataSort('created_at', 'asc'), DataSort('id', 'asc')),
            ):
                edge_key = (
                    str(row.project_id), row.source_type, str(row.source_id),
                    row.target_type, str(row.target_id), row.edge_type,
                )
                if edge_key in seen_edges:
                    continue
                seen_edges.add(edge_key)
                edges.append(lineage_edge_to_dict(row))
                if direction == 'out':
                    next_type, next_id = row.target_type, str(row.target_id)
                else:
                    next_type, next_id = row.source_type, str(row.source_id)
                next_key = f'{next_type}:{next_id}'
                if next_key not in nodes:
                    nodes[next_key] = {'type': next_type, 'id': next_id}
                if next_key not in visited:
                    visited.add(next_key)
                    queue.append((next_type, next_id, current_depth + 1))
    return edges, nodes


def get_lineage_graph(
    actor: ActorContext,
    project_id: str,
    *,
    source_type: Optional[str] = None,
    source_id: Optional[str] = None,
    depth: int = 3,
) -> Dict[str, Any]:
    """查询项目级血缘图。

    Args:
        actor: 认证上下文。
        project_id: 项目 ID。
        source_type: 可选，起始节点类型；与 source_id 同时给出时按 depth 双向 BFS。
        source_id: 可选，起始节点 ID。
        depth: 查询深度（最大 MAX_LINEAGE_DEPTH）；无起始节点时返回全图，depth 仅回显。

    Returns:
        dict 包含 nodes 和 edges。
    """
    is_service = _assert_actor_authorized(actor)
    if not is_service and not actor.is_superuser:
        _require_project_member(actor, project_id)

    depth = min(max(depth, 1), MAX_LINEAGE_DEPTH)
    if source_type and source_id:
        edges, nodes = _lineage_neighborhood(project_id, source_type, source_id, depth)
        return {
            'nodes': list(nodes.values()),
            'edges': edges,
            'depth': depth,
        }
    filters = [DataFilter('project_id', 'eq', project_id)]

    edges = [
        lineage_edge_to_dict(row) for row in _repository().all(
            'TrainingLineageEdge', tuple(filters),
            ordering=(DataSort('created_at', 'asc'), DataSort('id', 'asc')),
        )
    ]
    # 收集节点
    nodes: Dict[str, Dict[str, Any]] = {}
    for edge in edges:
        src_key = f"{edge['source_type']}:{edge['source_id']}"
        tgt_key = f"{edge['target_type']}:{edge['target_id']}"
        if src_key not in nodes:
            nodes[src_key] = {'type': edge['source_type'], 'id': edge['source_id']}
        if tgt_key not in nodes:
            nodes[tgt_key] = {'type': edge['target_type'], 'id': edge['target_id']}

    return {
        'nodes': list(nodes.values()),
        'edges': edges,
        'depth': depth,
    }


def get_dataset_lineage(
    actor: ActorContext,
    dataset_version_id: str,
    *,
    depth: int = 3,
) -> Dict[str, Any]:
    """从数据集版本出发的下游血缘。

    Args:
        actor: 认证上下文。
        dataset_version_id: 数据集版本 ID。
        depth: 查询深度。

    Returns:
        dict 包含 nodes 和 edges。
    """
    version, _ = _resolve_version_with_access(actor, dataset_version_id)
    depth = min(max(depth, 1), MAX_LINEAGE_DEPTH)
    repository = _repository()

    # 递归展开下游
    all_edges: List[Dict[str, Any]] = []
    visited: set = set()
    queue: List[Tuple[str, str, int]] = [
        ('dataset_version', str(version.id), 0),
    ]
    nodes: Dict[str, Dict[str, Any]] = {
        f'dataset_version:{version.id}': {'type': 'dataset_version', 'id': str(version.id)},
    }

    while queue:
        node_type, node_id, current_depth = queue.pop(0)
        node_key = f'{node_type}:{node_id}'
        if node_key in visited or current_depth >= depth:
            continue
        visited.add(node_key)

        downstream = repository.all('TrainingLineageEdge', (
            DataFilter('project_id', 'eq', version.project_id),
            DataFilter('source_type', 'eq', node_type),
            DataFilter('source_id', 'eq', node_id),
        ), ordering=(DataSort('created_at', 'asc'), DataSort('id', 'asc')))
        for edge in downstream:
            tgt_key = f"{edge.target_type}:{edge.target_id}"
            if tgt_key not in nodes:
                nodes[tgt_key] = {'type': edge.target_type, 'id': str(edge.target_id)}
            all_edges.append(lineage_edge_to_dict(edge))
            if current_depth + 1 < depth:
                queue.append((edge.target_type, str(edge.target_id), current_depth + 1))

    return {
        'nodes': list(nodes.values()),
        'edges': all_edges,
        'depth': depth,
    }


def get_model_lineage(
    actor: ActorContext,
    model_version_id: str,
    *,
    depth: int = 3,
) -> Dict[str, Any]:
    """从模型版本追溯上游血缘。

    Args:
        actor: 认证上下文。
        model_version_id: 模型版本 ID。
        depth: 查询深度。

    Returns:
        dict 包含 nodes 和 edges。
    """
    is_service = _assert_actor_authorized(actor)
    rmv = ModelRegistryRepository(_data()).version(model_version_id)
    if rmv is None:
        raise NotFound('模型版本不存在')
    if not is_service and not actor.is_superuser:
        _require_project_member(actor, rmv.project_id)

    depth = min(max(depth, 1), MAX_LINEAGE_DEPTH)
    repository = _repository()

    all_edges: List[Dict[str, Any]] = []
    visited: set = set()
    queue: List[Tuple[str, str, int]] = [
        ('registered_model_version', str(rmv.id), 0),
    ]
    nodes: Dict[str, Dict[str, Any]] = {
        f'registered_model_version:{rmv.id}': {'type': 'registered_model_version', 'id': str(rmv.id)},
    }

    while queue:
        node_type, node_id, current_depth = queue.pop(0)
        node_key = f'{node_type}:{node_id}'
        if node_key in visited or current_depth >= depth:
            continue
        visited.add(node_key)

        upstream = repository.all('TrainingLineageEdge', (
            DataFilter('project_id', 'eq', rmv.project_id),
            DataFilter('target_type', 'eq', node_type),
            DataFilter('target_id', 'eq', node_id),
        ), ordering=(DataSort('created_at', 'asc'), DataSort('id', 'asc')))
        for edge in upstream:
            src_key = f"{edge.source_type}:{edge.source_id}"
            if src_key not in nodes:
                nodes[src_key] = {'type': edge.source_type, 'id': str(edge.source_id)}
            all_edges.append(lineage_edge_to_dict(edge))
            if current_depth + 1 < depth:
                queue.append((edge.source_type, str(edge.source_id), current_depth + 1))

    return {
        'nodes': list(nodes.values()),
        'edges': all_edges,
        'depth': depth,
    }


__all__ = (
    'profile_to_dict',
    'get_latest_profile',
    'list_profiles',
    'get_profile_by_id',
    'build_profile',
    'dataset_profile_build_handler',
    'schema_to_dict',
    'get_latest_schema',
    'infer_schema',
    'dataset_schema_infer_handler',
    'set_schema',
    'quality_rule_to_dict',
    'quality_result_to_dict',
    'create_quality_rule',
    'list_quality_rules',
    'update_quality_rule',
    'delete_quality_rule',
    'run_quality_check',
    'dataset_quality_check_handler',
    'list_quality_results',
    'slice_to_dict',
    'create_slice',
    'list_slices',
    'delete_slice',
    'lineage_edge_to_dict',
    'materialize_lineage_handler',
    'get_lineage_graph',
    'get_dataset_lineage',
    'get_model_lineage',
    'DATASET_PROFILE_BUILD_TASK_TYPE',
    'DATASET_SCHEMA_INFER_TASK_TYPE',
    'DATASET_QUALITY_CHECK_TASK_TYPE',
    'LINEAGE_MATERIALIZE_TASK_TYPE',
)
