"""产物、检查点、模型版本与评估的元数据服务。"""
from __future__ import annotations

import json
import re
import uuid as uuid_mod
from decimal import Decimal, InvalidOperation
from datetime import timedelta
from typing import Mapping, Optional

from src.plugin_sdk import Log
from src.plugin_sdk.time import system_now

from ..dtos import ActorContext
from ..exceptions import Conflict, IDORError, NotFound, TrainingCoreError, ValidationError
from ..repositories.artifacts import ArtifactRepository
from ..repositories.project_access import ProjectAccessRepository
from . import _common as _C


ARTIFACT_TYPES = frozenset({
    'checkpoint', 'model', 'metric', 'log', 'tensorboard', 'archive', 'other',
})
ARTIFACT_SOURCES = frozenset({'runner', 'agent', 'user', 'system', 'sdk'})
RETENTION_POLICIES = frozenset({'keep', 'latest_only', 'best_only', 'ttl', 'delete'})
MODEL_STATUSES = frozenset({'draft', 'pending_approval', 'approved', 'published', 'rejected', 'archived'})
APPROVAL_STATES = frozenset({'not_required', 'pending', 'approved', 'rejected'})
EVALUATION_STATUSES = frozenset({'pending', 'running', 'completed', 'failed'})
OBJECT_KEY_PREFIXES = (
    'artifacts/', 'checkpoints/', 'models/', 'metrics/', 'tensorboard/',
    'logs/', 'jobs/', 'archives/',
)
ARTIFACT_CLEANUP_TASK_TYPE = 'training_core.cleanup_artifacts'
MIN_DOWNLOAD_EXPIRES_SECONDS = 60
MAX_DOWNLOAD_EXPIRES_SECONDS = 3600
_SHA256_RE = re.compile(r'^[0-9a-fA-F]{64}$')
_PLUGIN_OBJECT_PREFIX = 'plugin/training-core/'


def _repository() -> ArtifactRepository:
    """构造绑定当前插件数据客户端的产物仓储。"""
    from .. import _get_plugin

    return ArtifactRepository(_get_plugin().ctx.data)


def _json_value(value, default):
    """把可能是 JSON 文本或已解析对象的值统一为 dict/list，异常回落默认值。"""
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str) and value:
        return json.loads(value)
    return default


def _event_payload_and_source(event_or_payload) -> tuple[dict, str]:
    """从事件信封或裸 payload 中同时取出数据体与来源插件标识。

    Args:
        event_or_payload: PluginEvent 信封、Mapping 或裸 payload。

    Returns:
        (数据体 dict, 来源插件标识) 二元组；无法解析时数据体为空 dict。
    """
    if isinstance(event_or_payload, Mapping):
        source = str(event_or_payload.get('source_plugin') or event_or_payload.get('source') or '').strip()
        payload = event_or_payload.get('data')
        if payload is None:
            payload = event_or_payload.get('payload')
        if payload is None:
            payload = event_or_payload
    else:
        source = str(event_or_payload.source_plugin or '').strip()
        payload = event_or_payload.data
        if payload is None:
            payload = event_or_payload.payload
    return (dict(payload) if isinstance(payload, Mapping) else {}, source)


def _authorize_job(actor: ActorContext, job_id: str):
    """校验发起人对目标训练任务的可见性，返回任务记录。

    Args:
        actor: 发起人上下文。
        job_id: 训练任务 ID。

    Returns:
        对应的任务记录。

    Raises:
        IDORError: 匿名访问，或发起人既非超管/服务身份也不是项目成员。
        NotFound: 任务不存在。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权访问训练产出物')
    job = _repository().job(job_id)
    if job is None:
        raise NotFound('训练任务不存在')
    if (
        not actor.is_superuser and not actor.is_service_actor
        and not ProjectAccessRepository(_get_data()).is_member(job.project_id, user_id=actor.user_id)
    ):
        raise IDORError('不是项目成员')
    return job


def _authorize_project(actor: ActorContext, project_id: str) -> None:
    """校验发起人是项目成员；超管与服务身份直接放行。

    Raises:
        IDORError: 发起人不是项目成员。
    """
    if actor.is_superuser or actor.is_service_actor:
        return
    if not ProjectAccessRepository(_get_data()).is_member(project_id, user_id=actor.user_id):
        raise IDORError('不是项目成员')


def _get_data():
    """取回已加载 training-core 插件的数据客户端。"""
    from .. import _get_plugin

    return _get_plugin().ctx.data


def _validate_object_key(object_key: str) -> str:
    """校验对象键位于受控命名空间内，拒绝绝对路径与路径穿越。

    Args:
        object_key: 待校验的对象存储键。

    Returns:
        去除首尾空白后的对象键。

    Raises:
        ValidationError: 为空、超长、含反斜杠或 NUL、含 ``..`` 穿越、
            不在受控前缀内，或保护产物未引用精确清单。
    """
    key = str(object_key or '').strip()
    if not key:
        raise ValidationError('object_key 不能为空')
    if len(key) > 500:
        raise ValidationError('object_key 长度不能超过 500')
    if key.startswith('/') or '\\' in key or '\x00' in key:
        raise ValidationError('object_key 不能是绝对路径或包含反斜杠')
    parts = [part for part in key.split('/') if part]
    if any(part == '..' for part in parts):
        raise ValidationError('object_key 不能包含路径穿越')
    if key.startswith("guarded/"):
        from .guarded_artifacts import parse_artifact_key
        if parse_artifact_key(key)[4] != "manifest":
            raise ValidationError("保护产物必须引用精确清单")
        return key
    if not any(key.startswith(prefix) for prefix in OBJECT_KEY_PREFIXES):
        raise ValidationError(f'object_key 必须位于受控命名空间: {OBJECT_KEY_PREFIXES}')
    return key


def _normalize_runner_object_key(object_key: str) -> str:
    """去掉 Runner 上报对象键上的插件私有前缀，还原为受控命名空间键。"""
    key = str(object_key or '').strip()
    if key.startswith(_PLUGIN_OBJECT_PREFIX):
        key = key[len(_PLUGIN_OBJECT_PREFIX):]
    return key


def _validate_sha256(value: str) -> str:
    """校验摘要为 64 位十六进制并统一小写；空值原样放行。

    Raises:
        ValidationError: 非空但不是合法 SHA-256 摘要。
    """
    digest = str(value or '').strip().lower()
    if digest and not _SHA256_RE.match(digest):
        raise ValidationError('sha256 必须是 64 位十六进制字符串')
    return digest


def _validate_choice(value: str, field_name: str, allowed: frozenset[str], default: str = '') -> str:
    """校验枚举取值在允许集合内，空值回落到默认值。

    Raises:
        ValidationError: 取值不在允许集合内。
    """
    item = str(value or default).strip() or default
    if item not in allowed:
        raise ValidationError(f'{field_name} 只能是 {sorted(allowed)}')
    return item


def _validate_size(value: int) -> int:
    """校验字节数为非负整数。

    Raises:
        ValidationError: 值为布尔、无法转整数或为负数。
    """
    if isinstance(value, bool):
        raise ValidationError('size_bytes 必须是非负整数')
    try:
        size = int(value or 0)
    except (TypeError, ValueError) as exc:
        raise ValidationError('size_bytes 必须是非负整数') from exc
    if size < 0:
        raise ValidationError('size_bytes 不能为负数')
    return size


def _validate_download_expires(value: int) -> int:
    """校验下载链接有效期在 60 到 3600 秒之间，缺省 600 秒。

    Raises:
        ValidationError: 值为布尔、无法转整数或超出允许区间。
    """
    if isinstance(value, bool):
        raise ValidationError('expires_seconds 必须是整数')
    try:
        expires = int(value or 600)
    except (TypeError, ValueError) as exc:
        raise ValidationError('expires_seconds 必须是整数') from exc
    if expires < MIN_DOWNLOAD_EXPIRES_SECONDS or expires > MAX_DOWNLOAD_EXPIRES_SECONDS:
        raise ValidationError(
            f'expires_seconds 必须在 {MIN_DOWNLOAD_EXPIRES_SECONDS} 到 {MAX_DOWNLOAD_EXPIRES_SECONDS} 秒之间'
        )
    return expires


def _validate_cleanup_limit(value) -> int:
    """校验清理批量的 limit 在 1 到 1000 之间，缺省 200。

    Raises:
        ValidationError: 值为布尔、无法转整数或超出允许区间。
    """
    if isinstance(value, bool):
        raise ValidationError('limit 必须是整数')
    try:
        limit = int(value or 200)
    except (TypeError, ValueError) as exc:
        raise ValidationError('limit 必须是整数') from exc
    if limit < 1 or limit > 1000:
        raise ValidationError('limit 必须在 1 到 1000 之间')
    return limit


def _validate_cleanup_bool(value, field_name: str) -> bool:
    """校验清理开关参数必须是真正的布尔值。

    Raises:
        ValidationError: 值不是 bool。
    """
    if isinstance(value, bool):
        return value
    raise ValidationError(f'{field_name} 必须是布尔值')


def _infer_artifact_type(kind: str, object_key: str) -> str:
    """按上报类型与对象键前缀推断产物类型，无法判定时归为 other。"""
    raw = f'{kind} {object_key}'.lower()
    if 'checkpoint' in raw or object_key.startswith('checkpoints/'):
        return 'checkpoint'
    if 'tensorboard' in raw or 'tfevents' in raw:
        return 'tensorboard'
    if 'model' in raw or object_key.startswith('models/'):
        return 'model'
    if 'metric' in raw or object_key.startswith('metrics/'):
        return 'metric'
    if kind.startswith('log/') or '/logs/' in object_key or object_key.startswith('logs/'):
        return 'log'
    return 'other'


def _runner_checkpoint_payload(payload: Mapping[str, object], artifact_type: str) -> Optional[dict]:
    """为检查点类产物归集 Runner 上报的检查点字段。

    Args:
        payload: Runner 上报的产物 payload。
        artifact_type: 推断出的产物类型。

    Returns:
        检查点字段字典；类型不是 checkpoint 时返回 None。
    """
    if artifact_type != 'checkpoint':
        return None
    checkpoint = payload.get('checkpoint')
    if isinstance(checkpoint, Mapping):
        raw = dict(checkpoint)
    else:
        raw = {}
    for key in ('step', 'metric_name', 'metric_value', 'is_latest', 'is_best', 'retention_policy'):
        if key in payload and key not in raw:
            raw[key] = payload[key]
    return raw


def _optional_uuid(value: object) -> str | None:
    """将外部 UUID 值规范化；非法值不进入事件文件关联字段。"""
    if value in (None, ''):
        return None
    try:
        return str(uuid_mod.UUID(str(value)))
    except (TypeError, ValueError, AttributeError):
        return None


def _tensorboard_event_metadata(job, metadata: Mapping[str, object]) -> tuple[str | None, str | None, str, int]:
    """解析 TensorBoard event 文件的 run、attempt、节点和 rank 归属。"""
    requested_run_id = _optional_uuid(metadata.get('run_id'))
    repository = _repository()
    run = (
        repository.tracking_run(requested_run_id, job.id, job.project_id)
        if requested_run_id else None
    )
    if run is None:
        run = repository.latest_tracking_run(job.id, job.project_id)
    run_id = run[0] if run is not None else None
    attempt_id = _optional_uuid(metadata.get('attempt_id'))
    if run is not None and run[0] == run_id and run[1]:
        attempt_id = run[1]

    node_uuid = str(metadata.get('node_uuid') or '')[:64]
    try:
        rank = int(metadata.get('rank') or 0)
    except (TypeError, ValueError):
        rank = 0
    return run_id, attempt_id, node_uuid, max(rank, 0)


def _tensorboard_event_values(
    job, *, object_key: str, size_bytes: int, sha256: str,
    metadata: Mapping[str, object], uploaded_at,
) -> dict[str, object]:
    """构造与制品同事务写入的 TensorBoard event-file 事实。"""
    run_id, attempt_id, node_uuid, rank = _tensorboard_event_metadata(job, metadata)
    return {
        'job_id': job.id, 'project_id': job.project_id, 'run_id': run_id,
        'attempt_id': attempt_id, 'node_uuid': node_uuid, 'rank': rank,
        'object_key': object_key, 'size_bytes': size_bytes, 'sha256': sha256,
        'first_wall_time': None, 'last_wall_time': None, 'last_step': 0,
        'parser_cursor': 0, 'status': 'pending', 'error': '',
        'metrics_ingested': 0, 'hparams_ingested': 0, 'profiler_ingested': 0,
        'uploaded_at': uploaded_at, 'parsed_at': None,
    }


def _decimal_or_none(value) -> Optional[Decimal]:
    """把指标值转为 Decimal，空值返回 None。

    Raises:
        ValidationError: 值不是合法数字。
    """
    if value in (None, ''):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError('metric_value 必须是数字') from exc


def artifact_to_response(row) -> dict:
    """把产物数据库行投影为前端响应字典（含元数据 JSON 解析）。"""
    return {
        'id': _C.to_uuid_str(row.id),
        'project_id': _C.to_uuid_str(row.project_id),
        'experiment_id': _C.to_uuid_str(row.experiment_id),
        'job_id': _C.to_uuid_str(row.job_id),
        'artifact_type': row.artifact_type or 'other',
        'name': row.name or '',
        'object_key': row.object_key or '',
        'size_bytes': int(row.size_bytes or 0),
        'sha256': row.sha256 or '',
        'content_type': row.content_type or 'application/octet-stream',
        'source': row.source or 'runner',
        'metadata': _json_value(row.metadata_json, {}),
        'created_by_user_id': int(row.created_by_user_id or 0),
        'created_by_plugin': row.created_by_plugin or '',
        'deleted': bool(row.deleted),
        'deleted_at': row.deleted_at.isoformat() if row.deleted_at else None,
        'created_at': row.created_at.isoformat() if row.created_at else None,
    }


def checkpoint_to_response(row, artifact=None) -> dict:
    """把检查点行投影为响应字典，并推导展示用 step 及其来源。

    step 为 0 且来源是 runner 时，只认可精确的检查点文件名约定
    （``checkpoints/step_<N>.zip``）来恢复步数，不接受任意路径。

    Args:
        row: 检查点数据库行。
        artifact: 可选的关联产物行，用于读取元数据与来源。

    Returns:
        检查点响应字典；传入 artifact 时附带 artifact 字段。
    """
    step = int(row.step or 0)
    display_step, step_source = (step, 'reported') if step > 0 else (None, 'unknown')
    if artifact is not None:
        metadata = _json_value(artifact.metadata_json, {})
        if not isinstance(metadata, dict):
            metadata = {}
        if metadata.get('checkpoint_step_reported') is True:
            display_step, step_source = step, 'reported'
        elif step == 0 and artifact.source == 'runner':
            # 历史 Runner 输出规则不上报结构化 step。
            # 只认可精确的检查点文件名约定，不接受任意路径。
            logical_path = metadata.get('logical_path')
            if isinstance(logical_path, str):
                matched = re.fullmatch(r'(?:[^/]+/)*checkpoints/step_([1-9][0-9]{0,14})\.zip', logical_path)
                if matched and not any(part in {'.', '..'} for part in logical_path.split('/')):
                    display_step, step_source = int(matched.group(1)), 'filename'
    payload = {
        'id': _C.to_uuid_str(row.id),
        'artifact_id': _C.to_uuid_str(row.artifact_id),
        'project_id': _C.to_uuid_str(row.project_id),
        'experiment_id': _C.to_uuid_str(row.experiment_id),
        'job_id': _C.to_uuid_str(row.job_id),
        'step': step,
        'display_step': display_step,
        'step_source': step_source,
        'metric_name': row.metric_name or '',
        'metric_value': str(row.metric_value) if row.metric_value is not None else None,
        'is_latest': bool(row.is_latest),
        'is_best': bool(row.is_best),
        'retention_policy': row.retention_policy or 'keep',
        'created_at': row.created_at.isoformat() if row.created_at else None,
    }
    if artifact is not None:
        payload['artifact'] = artifact_to_response(artifact)
    return payload


def model_version_to_response(row) -> dict:
    """把模型版本行投影为前端响应字典。"""
    return {
        'id': _C.to_uuid_str(row.id),
        'project_id': _C.to_uuid_str(row.project_id),
        'experiment_id': _C.to_uuid_str(row.experiment_id),
        'job_id': _C.to_uuid_str(row.job_id),
        'artifact_id': _C.to_uuid_str(row.artifact_id),
        'version_name': row.version_name,
        'dataset_version_ids': list(_json_value(row.dataset_version_ids_json, [])),
        'git_commit_sha': row.git_commit_sha or '',
        'env_preset_version_id': _C.to_uuid_str(row.env_preset_version_id) if row.env_preset_version_id else None,
        'status': row.status or 'draft',
        'approval_state': row.approval_state or 'not_required',
        'metrics': _json_value(row.metrics_json, {}),
        'metadata': _json_value(row.metadata_json, {}),
        'created_by_user_id': int(row.created_by_user_id or 0),
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'published_at': row.published_at.isoformat() if row.published_at else None,
    }


def evaluation_to_response(row) -> dict:
    """把评估记录行投影为前端响应字典。"""
    return {
        'id': _C.to_uuid_str(row.id),
        'model_version_id': _C.to_uuid_str(row.model_version_id),
        'project_id': _C.to_uuid_str(row.project_id),
        'experiment_id': _C.to_uuid_str(row.experiment_id),
        'job_id': _C.to_uuid_str(row.job_id),
        'evaluator': row.evaluator or '',
        'dataset_version_id': _C.to_uuid_str(row.dataset_version_id) if row.dataset_version_id else None,
        'metrics': _json_value(row.metrics_json, {}),
        'status': row.status or 'completed',
        'summary': row.summary or '',
        'created_at': row.created_at.isoformat() if row.created_at else None,
    }


def probe_stored_object_status(object_key: str, *, artifact=None) -> str:
    """检查对象存储中产物是否存在，返回 verified / missing / unknown。"""
    key = str(object_key or '').strip()
    if not key:
        return 'missing'
    try:
        storage = _artifact_storage()
        from .guarded_artifact_read import is_guarded, manifest
        if is_guarded(key):
            if artifact is None or artifact.object_key != key:
                return 'unknown'
            manifest(storage, artifact)
            return 'verified'
        metadata = storage.head(key)
        return 'verified' if metadata is not None else 'missing'
    except Exception:
        return 'unknown'


def list_artifacts(actor: ActorContext, job_id: str) -> list[dict]:
    """列出任务产出物。

    runner 上报的日志分片也会登记成 ``TrainingArtifact``（``artifact_type``
    为 ``log``），但日志已有独立的「日志」视图与实时流。混在产出物里会让用户
    在失败任务里看到 ``stdout-000…000.bin`` 这类采集物，误以为它是训练产物。

    Args:
        actor: 调用者上下文。
        job_id: 任务 ID。

    Returns:
        产出物响应列表，不含日志分片。
    """
    job = _authorize_job(actor, job_id)
    rows = [row for row in _repository().artifacts_for_job(job.id) if row.artifact_type != 'log']
    # 前 20 个产物仅在需要时并行做有界 HEAD 校验（最多 4 并发），避免 20 次串行对象存储阻塞；
    # 已有摘要校验标记或无 object_key 时直接判定。
    probe_targets = [(idx, row) for idx, row in enumerate(rows[:20]) if row.object_key]
    probed_status: dict[int, str] = {}
    if len(probe_targets) > 1:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(4, len(probe_targets))) as pool:
            futures = {
                idx: pool.submit(probe_stored_object_status, row.object_key, artifact=row)
                for idx, row in probe_targets
            }
            for idx, fut in futures.items():
                try:
                    probed_status[idx] = fut.result(timeout=5)
                except Exception:
                    probed_status[idx] = 'unknown'
    elif len(probe_targets) == 1:
        idx, row = probe_targets[0]
        probed_status[idx] = probe_stored_object_status(row.object_key, artifact=row)

    items: list[dict] = []
    for index, row in enumerate(rows):
        payload = artifact_to_response(row)
        if index < 20:
            payload['object_status'] = probed_status.get(index, 'missing' if not row.object_key else 'unknown')
        else:
            payload['object_status'] = 'unknown' if row.object_key else 'missing'
        items.append(payload)
    return items


def _artifact_visible(actor: ActorContext, artifact_id: str):
    """按 ID 取产物并校验发起人项目可见性。

    Raises:
        NotFound: 产物不存在。
        IDORError: 发起人不是产物所属项目的成员。
    """
    artifact = _repository().artifact(artifact_id)
    if artifact is None:
        raise NotFound('训练产出物不存在')
    _authorize_project(actor, artifact.project_id)
    return artifact


def _artifact_storage():
    """取回产物所在的 SDK 对象存储客户端。

    Raises:
        TrainingCoreError: 插件实例不可用，无法取得存储客户端。
    """
    from .archival import _resolve_plugin, _sdk_storage
    plugin = _resolve_plugin()
    if plugin is None:
        raise TrainingCoreError('training-core 插件实例不可用', code='training.storage_unavailable', http_status=503)
    return _sdk_storage(plugin)


def require_stored_object(object_key: str, *, size_bytes: int = 0, sha256: str = '') -> None:
    """签发下载链接或手动登记前校验对象，避免把悬空地址交给用户。"""
    from src.plugin_sdk.errors import PluginUnavailableError
    storage = _artifact_storage()
    try:
        metadata = storage.head(object_key)
        if metadata is None:
            raise NotFound('存储对象缺失，请重新上传或重新生成产物', code='training.artifact.object_missing')
        if size_bytes and metadata.size_bytes != size_bytes:
            raise ValidationError('产物大小与存储对象不一致')
        if sha256 and storage.sha256(object_key) != sha256:
            raise ValidationError('产物校验值与存储对象不一致')
    except (PluginUnavailableError, OSError, RuntimeError) as exc:
        raise TrainingCoreError('暂时无法校验存储对象', code='training.storage_unavailable', http_status=503) from exc


def get_artifact_download_url(actor: ActorContext, artifact_id: str, *, expires_seconds: int = 600) -> dict:
    """签发产物下载地址：保护产物走面板受权流，普通产物走预签名 URL。

    Args:
        actor: 调用者上下文。
        artifact_id: 产物 ID。
        expires_seconds: 预签名 URL 有效期秒数，限 60 到 3600。

    Returns:
        含产物信息、下载地址、有效期与下载模式的字典。

    Raises:
        NotFound: 产物或存储对象缺失。
        ValidationError: 有效期、对象键非法或存储对象与元数据不一致。
        TrainingCoreError: 对象存储不可用。
    """
    artifact = _artifact_visible(actor, artifact_id)
    expires = _validate_download_expires(expires_seconds)
    object_key = _validate_object_key(artifact.object_key)
    from .guarded_artifact_read import is_guarded, manifest, download_path
    if is_guarded(object_key):
        manifest(_artifact_storage(), artifact)
        return {'artifact':artifact_to_response(artifact), 'download_url':download_path('artifacts',artifact.id),
                'expires_seconds':min(expires,600),'download_mode':'guarded_stream'}
    require_stored_object(object_key)
    url = _artifact_storage().presigned_get(object_key, expires_seconds=expires)
    if not isinstance(url, str) or not url:
        raise TrainingCoreError('对象存储未返回有效下载地址', code='training.storage_unavailable', http_status=503)
    return {
        'artifact': artifact_to_response(artifact),
        'download_url': url,
        'expires_seconds': expires,
    }


def register_runner_artifact_ready(event_or_payload) -> dict:
    """登记 runner.exec.artifact_ready 事件携带的产物元数据。

    Runner 插件在日志/检查点/模型对象已落 S3 后发布该事件。这里刻意只
    当作元数据处理：不做任何存储读取或 head，对象键安全性仍由
    ``register_artifact`` 强制校验。

    Args:
        event_or_payload: 事件信封或裸 payload。

    Returns:
        含 registered 标志与产物信息（或跳过原因）的字典。

    Raises:
        ValidationError: 类型、大小、摘要或对象键非法。
        IDORError: 保护产物未经验证清单登记。
    """
    payload, source_plugin = _event_payload_and_source(event_or_payload)
    job_id = str(payload.get('job_id') or '').strip()
    object_key = _normalize_runner_object_key(payload.get('s3_key') or payload.get('object_key') or '')
    if not job_id or not object_key:
        return {'registered': False, 'reason': 'missing_job_or_object_key'}
    kind = str(payload.get('kind') or '').strip()
    artifact_type = _infer_artifact_type(kind, object_key)
    size_bytes = _validate_size(payload.get('size') or payload.get('size_bytes') or 0)
    sha256 = _validate_sha256(str(payload.get('sha256') or payload.get('checksum_hex') or ''))
    stream = ''
    if kind.startswith('log/'):
        stream = kind.split('/', 1)[1]
    name = str(payload.get('name') or '').strip()
    if not name:
        base = object_key.rsplit('/', 1)[-1] or artifact_type
        name = f'{stream}-{base}' if stream else base
    runner_plugin_id = str(
        source_plugin
        or payload.get('runner_plugin_id')
        or payload.get('created_by_plugin')
        or 'training-runner'
    )[:80]
    metadata = {
        'event': 'runner.exec.artifact_ready',
        'kind': kind,
        'handle_id': str(payload.get('handle_id') or ''),
        'offset': int(payload.get('offset') or 0),
        'ts': int(payload.get('ts') or 0),
        'source_plugin': runner_plugin_id,
    }
    for key in ('node_uuid', 'container_id', 'process_id', 'local_path'):
        if payload.get(key) not in (None, ''):
            metadata[key] = str(payload.get(key))
    actor = ActorContext(user_id=0, service_caller_plugin_id=runner_plugin_id)
    result = register_artifact(
        actor,
        job_id,
        artifact_type=artifact_type,
        name=name,
        object_key=object_key,
        size_bytes=size_bytes,
        sha256=sha256,
        content_type=str(payload.get('content_type') or 'application/octet-stream'),
        source='runner',
        metadata=metadata,
        checkpoint=_runner_checkpoint_payload(payload, artifact_type),
        created_by_plugin=runner_plugin_id,
    )
    return {'registered': True, 'artifact': result}


def on_runner_artifact_ready(event_or_payload) -> dict:
    """事件订阅入口：登记产物元数据，可预期的失败降级为跳过而不阻断事件。"""
    try:
        return register_runner_artifact_ready(event_or_payload)
    except (TrainingCoreError, ValueError, TypeError) as exc:
        from src.plugin_sdk import Log
        Log.debug(f'[training-core] runner artifact_ready ignored: {exc}')
        return {'registered': False, 'reason': str(exc)}


def list_checkpoints(actor: ActorContext, job_id: str) -> list[dict]:
    """列出任务的检查点，并附带各自关联的产物信息。

    Args:
        actor: 调用者上下文。
        job_id: 任务 ID。

    Returns:
        检查点响应列表；任务无产物时返回空列表。

    Raises:
        IDORError: 发起人不是项目成员。
        NotFound: 任务不存在。
    """
    job = _authorize_job(actor, job_id)
    artifacts = {
        _C.to_uuid_str(row.id): row
        for row in _repository().artifacts_for_job(job.id)
    }
    if not artifacts:
        return []
    rows = _repository().checkpoints_for_job(job.id)
    return [checkpoint_to_response(row, artifacts.get(_C.to_uuid_str(row.artifact_id))) for row in rows]


def register_artifact(
    actor: ActorContext,
    job_id: str,
    *,
    artifact_type: str,
    name: str,
    object_key: str,
    size_bytes: int = 0,
    sha256: str = '',
    content_type: str = 'application/octet-stream',
    source: str = 'runner',
    metadata: Optional[dict] = None,
    checkpoint: Optional[dict] = None,
    created_by_plugin: str = '',
    verify_object: bool = False,
    transaction=None,
    guarded_verified: bool = False,
) -> dict:
    """登记一个训练产物元数据，必要时同事务写入检查点与 TensorBoard 事实。

    校验类型与来源枚举、对象键命名空间、大小与摘要；保护（guarded/）对象
    只允许经已验证的 Runner 清单路径登记。

    Args:
        actor: 调用者上下文。
        job_id: 归属的训练任务 ID。
        artifact_type: 产物类型。
        name: 展示名称，缺省取对象键尾段。
        object_key: 对象存储键。
        size_bytes: 字节大小。
        sha256: 内容摘要。
        content_type: MIME 类型。
        source: 来源标识。
        metadata: 附加元数据 JSON 对象。
        checkpoint: 检查点字段，非空时按检查点登记。
        created_by_plugin: 登记方插件 ID。
        verify_object: 是否先校验存储对象存在且大小/摘要一致。
        transaction: 可选的外部事务，用于与调用方保持同事务写入。
        guarded_verified: 保护产物是否已经过清单验证。

    Returns:
        产物响应字典；检查点登记时附带 checkpoint 字段。

    Raises:
        IDORError: 保护产物登记路径不合法，或发起人不是项目成员。
        ValidationError: 枚举、对象键、大小、摘要、元数据或 content_type 非法。
        NotFound: 任务不存在，或 verify_object 时存储对象缺失。
    """
    job = _authorize_job(actor, job_id)
    artifact_type = _validate_choice(artifact_type, 'artifact_type', ARTIFACT_TYPES, 'other')
    source = _validate_choice(source, 'source', ARTIFACT_SOURCES, 'runner')
    object_key = _validate_object_key(object_key)
    if object_key.startswith("guarded/") and (guarded_verified is not True or source!="runner" or
            actor.service_caller_plugin_id not in ("training-runner-venv","training-runner-docker")):
        raise IDORError("保护产物仅能经已验证 Runner 清单登记")
    size_bytes = _validate_size(size_bytes)
    sha256 = _validate_sha256(sha256)
    if verify_object:
        require_stored_object(object_key, size_bytes=size_bytes, sha256=sha256)
    if not isinstance(metadata or {}, dict):
        raise ValidationError('metadata 必须是 JSON 对象')
    metadata_payload = dict(metadata or {})
    if checkpoint is not None and not isinstance(checkpoint, dict):
        raise ValidationError('checkpoint 必须是 JSON 对象')
    content_type = str(content_type or 'application/octet-stream').strip()
    if not content_type or len(content_type) > 120 or any(ord(ch) < 32 for ch in content_type):
        raise ValidationError('content_type 非法')
    safe_name = str(name or '').strip()[:200] or object_key.rsplit('/', 1)[-1][:200] or artifact_type

    checkpoint_values = None
    if artifact_type == 'checkpoint' or checkpoint:
        checkpoint_values = _checkpoint_values(checkpoint or {})
        metadata_payload['checkpoint_step_reported'] = checkpoint is not None and 'step' in checkpoint
    now = system_now()
    tensorboard_event = (
        _tensorboard_event_values(
            job, object_key=object_key, size_bytes=size_bytes, sha256=sha256,
            metadata=metadata_payload, uploaded_at=now,
        )
        if artifact_type == 'tensorboard' else None
    )
    artifact, checkpoint_record = _repository().register_artifact(
        job,
        {
            'project_id': job.project_id, 'experiment_id': job.experiment_id, 'job_id': job.id,
            'artifact_type': artifact_type, 'name': safe_name, 'object_key': object_key,
            'size_bytes': size_bytes, 'sha256': sha256, 'content_type': content_type,
            'source': source, 'metadata_json': metadata_payload,
            'created_by_user_id': int(actor.user_id or 0),
            'created_by_plugin': str(created_by_plugin or actor.service_caller_plugin_id or '')[:80],
            'deleted': False, 'deleted_at': None,
        },
        checkpoint=checkpoint_values, tensorboard_event=tensorboard_event, transaction=transaction,
    )

    payload = artifact_to_response(artifact)
    if checkpoint_record is not None:
        payload['checkpoint'] = checkpoint_to_response(checkpoint_record, artifact)
    return payload


def _checkpoint_values(checkpoint: dict) -> dict:
    """校验并归一检查点字段（步数、指标、保留策略、latest/best 标志）。

    Raises:
        ValidationError: 步数非负整数校验、指标数字或保留策略枚举非法。
    """
    step = _validate_size(checkpoint.get('step', 0))
    metric_name = str(checkpoint.get('metric_name') or '').strip()[:100]
    metric_value = _decimal_or_none(checkpoint.get('metric_value'))
    retention_policy = _validate_choice(
        checkpoint.get('retention_policy') or 'keep',
        'retention_policy',
        RETENTION_POLICIES,
        'keep',
    )
    is_latest = bool(checkpoint.get('is_latest', False))
    is_best = bool(checkpoint.get('is_best', False))
    return {
        'step': step, 'metric_name': metric_name, 'metric_value': metric_value,
        'retention_policy': retention_policy, 'is_latest': is_latest, 'is_best': is_best,
    }


def mark_checkpoint(actor: ActorContext, checkpoint_id: str, *, latest: bool = False, best: bool = False) -> dict:
    """把指定检查点标记为最新或最佳，并返回更新后的检查点。

    Args:
        actor: 调用者上下文。
        checkpoint_id: 检查点 ID。
        latest: 是否标记为最新。
        best: 是否标记为最佳。

    Returns:
        更新后的检查点响应字典。

    Raises:
        NotFound: 检查点或其产物不存在。
        IDORError: 发起人不是检查点所属项目的成员。
    """
    row = _repository().checkpoint(checkpoint_id)
    if row is None:
        raise NotFound('Checkpoint 不存在')
    artifact = _repository().artifact(row.artifact_id)
    if artifact is None:
        raise NotFound('Checkpoint 产出物不存在')
    _authorize_project(actor, row.project_id)
    row = _repository().mark_checkpoint(checkpoint_id, latest=latest, best=best)
    if row is None:
        raise NotFound('Checkpoint 不存在')
    return checkpoint_to_response(row, artifact)


def _delete_object_after_commit(object_key: str) -> None:
    """删除产出物对象。

    经插件上下文的 object_storage 端口调用：端口背后可能是 S3，也可能是降级期
    的本地对象存储，插件不得自行判断后端。
    """
    try:
        from .archival import _resolve_plugin, _sdk_storage
        plugin = _resolve_plugin()
        if plugin is None:
            raise RuntimeError('training-core plugin runtime is not bound')
        _sdk_storage(plugin).delete(object_key)
    except Exception as exc:
        Log.warning(
            f'[training-core] artifact object delete failed: {object_key}: '
            f'{type(exc).__name__}: {exc}'
        )


def delete_artifact(actor: ActorContext, artifact_id: str) -> dict:
    """注销任务自有产物；任务产出的产物不支持单独删除。

    只有来源为 user 且非保护对象的产物允许注销，且仍需确认没有其他资源
    引用它；Runner/SDK 产出与 guarded 对象随任务生命周期删除。

    Args:
        actor: 调用者上下文。
        artifact_id: 产物 ID。

    Returns:
        注销后的产物响应字典；已注销时幂等返回现状。

    Raises:
        NotFound: 产物不存在。
        IDORError: 发起人不是产物所属项目的成员。
        Conflict: 产物由任务生命周期拥有，或仍被其他资源引用。
    """
    artifact=_repository().artifact(artifact_id,include_deleted=True)
    if artifact is None:raise NotFound("训练产出物不存在")
    _authorize_project(actor,artifact.project_id)
    # 独立登记的产物只能注销，绝不能被任务界面操作物理删除。
    if artifact.source!="user" or str(artifact.object_key).startswith("guarded/"):
        raise Conflict("任务产出物随任务删除，不支持单独删除")
    from .job_deletion import protected_reference,reserved_job_key
    if reserved_job_key(artifact.object_key) is not None:
        raise Conflict("任务产出物随任务删除")
    if artifact.deleted:return artifact_to_response(artifact)
    if protected_reference(_get_data(),project_id=str(artifact.project_id),job_id=str(artifact.job_id),
        object_key=artifact.object_key,artifact_id=str(artifact.id)):
        raise Conflict("产物仍被其他资源引用")
    deleted=_repository().delete_artifact(artifact.id,reason="manual_deregister",now=system_now())
    if deleted is None:raise NotFound("训练产出物不存在")
    return artifact_to_response(deleted)


def _default_ttl_days() -> int:
    """读取归档保留天数作为默认 TTL，读取失败时回落 365 天。"""
    try:
        from .archival import _retention_days
        value = _retention_days()
        if value is not None:
            return max(0, int(value))
    except Exception as exc:
        Log.warning(f'[training-core/artifacts] 读取归档保留天数失败，使用默认 TTL: {exc}')
    return 365


def _ttl_days_for_artifact(artifact) -> int:
    """取产物元数据中声明的 TTL 天数，缺失或非法时回落默认 TTL。"""
    metadata = _json_value(artifact.metadata_json, {})
    raw = metadata.get('retention_ttl_days', metadata.get('ttl_days')) if isinstance(metadata, dict) else None
    if raw in (None, ''):
        return _default_ttl_days()
    try:
        ttl = int(raw)
    except (TypeError, ValueError):
        return _default_ttl_days()
    return max(0, ttl)


def _checkpoint_should_cleanup(row, artifact, *, now) -> tuple[bool, str]:
    """按检查点的保留策略判定是否应清理，并给出判定原因。

    Args:
        row: 检查点行。
        artifact: 关联产物行。
        now: 当前时间基准。

    Returns:
        (是否清理, 原因标识) 二元组；保留策略为 keep 时不清理。
    """
    policy = str(row.retention_policy or 'keep')
    if policy == 'delete':
        return True, 'retention_delete'
    if policy == 'latest_only':
        has_latest = _repository().job_has_marked_checkpoint(row.job_id, field='is_latest')
        return (has_latest and not bool(row.is_latest), 'retention_latest_only')
    if policy == 'best_only':
        has_best = _repository().job_has_marked_checkpoint(row.job_id, field='is_best')
        return (has_best and not bool(row.is_best), 'retention_best_only')
    if policy == 'ttl':
        created_at = row.created_at or artifact.created_at
        if created_at is None:
            return False, 'retention_ttl'
        return (created_at <= now - timedelta(days=_ttl_days_for_artifact(artifact)), 'retention_ttl')
    return False, ''


def cleanup_artifact_retention(*, limit: int = 200, dry_run: bool = False, now=None) -> dict:
    """扫描检查点并按保留策略清理过期产物，返回清理统计。

    Runner/SDK 产出与保护对象只登记候选、绝不物理删除，避免越权删除
    未证实归属的对象；dry_run 时只产出候选清单。

    Args:
        limit: 单轮扫描上限，取值 1 到 1000。
        dry_run: 是否只演练不删除。
        now: 当前时间基准，缺省取系统时间。

    Returns:
        含 scanned、candidates、deleted、跳过计数与候选明细的统计字典。

    Raises:
        ValidationError: limit 或 dry_run 非法。
    """
    limit = _validate_cleanup_limit(limit)
    if not isinstance(dry_run, bool):
        raise ValidationError('dry_run 必须是布尔值')
    now = now or system_now()
    rows = _repository().retention_checkpoints(limit=limit)
    scanned = 0
    deleted = 0
    candidates: list[dict] = []
    skipped_missing_artifact = 0
    skipped_invalid_key = 0
    for row in rows:
        if scanned >= limit:
            break
        scanned += 1
        artifact = _repository().artifact(row.artifact_id)
        if artifact is None:
            skipped_missing_artifact += 1
            continue
        should_cleanup, reason = _checkpoint_should_cleanup(row, artifact, now=now)
        if not should_cleanup:
            continue
        try:
            _validate_object_key(artifact.object_key)
        except ValidationError:
            skipped_invalid_key += 1
            continue
        candidates.append({
            'artifact_id': _C.to_uuid_str(artifact.id),
            'checkpoint_id': _C.to_uuid_str(row.id),
            'job_id': _C.to_uuid_str(row.job_id),
            'reason': reason,
        })
        if dry_run:
            continue
        if artifact.source in {"runner","sdk"} or str(artifact.object_key).startswith("guarded/"):
            continue  # 仅由任务自身生命周期负责回收；通用清理绝不删除保护或来源未证实的对象
        deleted_artifact = _repository().delete_artifact(
            artifact.id, reason=reason, now=now,
        )
        if deleted_artifact is not None and deleted_artifact.deleted:
            _delete_object_after_commit(artifact.object_key)
            deleted += 1
    return {
        'scanned': scanned,
        'candidates': len(candidates),
        'deleted': deleted,
        'dry_run': bool(dry_run),
        'skipped_missing_artifact': skipped_missing_artifact,
        'skipped_invalid_key': skipped_invalid_key,
        'items': candidates[:50],
    }


def cleanup_artifacts_handler(payload: Mapping[str, object]) -> dict:
    """周期任务入口：解析 limit / dry_run 并执行一轮产物保留清理。

    Args:
        payload: 任务载荷，仅允许 limit 与 dry_run 字段。

    Returns:
        清理统计字典；载荷非法或含未知字段时返回带 reason 的空统计。
    """
    if not isinstance(payload, Mapping):
        return {'scanned': 0, 'candidates': 0, 'deleted': 0, 'reason': 'invalid_payload'}
    unknown = set(payload.keys()) - {'limit', 'dry_run'}
    if unknown:
        return {
            'scanned': 0,
            'candidates': 0,
            'deleted': 0,
            'reason': 'unknown_fields',
            'fields': sorted(unknown),
        }
    try:
        return cleanup_artifact_retention(
            limit=_validate_cleanup_limit(payload.get('limit', 200)),
            dry_run=_validate_cleanup_bool(payload.get('dry_run', False), 'dry_run'),
        )
    except TrainingCoreError as exc:
        return {'scanned': 0, 'candidates': 0, 'deleted': 0, 'reason': exc.code, 'message': exc.message}


def list_model_versions(actor: ActorContext, job_id: str) -> list[dict]:
    """列出任务下的模型版本。

    Args:
        actor: 调用者上下文。
        job_id: 任务 ID。

    Returns:
        模型版本响应列表。

    Raises:
        IDORError: 发起人不是项目成员。
        NotFound: 任务不存在。
    """
    job = _authorize_job(actor, job_id)
    rows = _repository().model_versions(job.id)
    return [model_version_to_response(row) for row in rows]


def register_model_version(
    actor: ActorContext,
    job_id: str,
    *,
    artifact_id: str,
    version_name: str,
    dataset_version_ids: Optional[list[str]] = None,
    git_commit_sha: str = '',
    env_preset_version_id: Optional[str] = None,
    status: str = 'draft',
    approval_state: str = 'not_required',
    metrics: Optional[dict] = None,
    metadata: Optional[dict] = None,
) -> dict:
    """把任务的模型产物登记为一个模型版本。

    数据集版本、Git commit 与环境预设版本缺省时从任务复现包与任务字段继承。

    Args:
        actor: 调用者上下文。
        job_id: 归属的训练任务 ID。
        artifact_id: 模型产物 ID，必须属于该任务。
        version_name: 版本名称，必填且不超过 120 字符。
        dataset_version_ids: 关联的数据集版本 ID 列表。
        git_commit_sha: 代码提交 SHA，缺省取复现包记录。
        env_preset_version_id: 环境预设版本 ID，缺省取任务记录。
        status: 模型状态枚举。
        approval_state: 审批状态枚举。
        metrics: 指标 JSON 对象。
        metadata: 附加元数据 JSON 对象。

    Returns:
        模型版本响应字典。

    Raises:
        ValidationError: 状态、审批状态、名称长度或 JSON 字段非法。
        NotFound: 任务或模型产物不存在（含产物不属于该任务）。
        IDORError: 发起人不是项目成员。
    """
    job = _authorize_job(actor, job_id)
    status = _validate_choice(status, 'status', MODEL_STATUSES, 'draft')
    approval_state = _validate_choice(approval_state, 'approval_state', APPROVAL_STATES, 'not_required')
    if not version_name or len(str(version_name)) > 120:
        raise ValidationError('version_name 必填且长度不能超过 120')
    if not isinstance(metrics or {}, dict) or not isinstance(metadata or {}, dict):
        raise ValidationError('metrics 和 metadata 必须是 JSON 对象')
    artifact = _repository().artifact(artifact_id)
    if artifact is None or artifact.job_id != job.id:
        raise NotFound('模型产出物不存在')
    repro = _json_value(job.repro_bundle_json, {})
    dataset_ids = dataset_version_ids if dataset_version_ids is not None else _json_value(job.dataset_version_ids_json, [])
    row = _repository().register_model_version({
        'project_id': job.project_id, 'experiment_id': job.experiment_id, 'job_id': job.id,
        'artifact_id': artifact.id, 'version_name': str(version_name),
        'dataset_version_ids_json': list(dataset_ids or []),
        'git_commit_sha': str(git_commit_sha or repro.get('git_commit_sha') or '')[:64],
        'env_preset_version_id': env_preset_version_id or job.env_preset_version_id,
        'status': status, 'approval_state': approval_state, 'metrics_json': metrics or {},
        'metadata_json': metadata or {}, 'created_by_user_id': int(actor.user_id or 0),
        'published_at': system_now() if status == 'published' else None,
    })
    return model_version_to_response(row)


def _get_model_version_visible(actor: ActorContext, model_version_id: str):
    """按 ID 取模型版本并校验发起人项目可见性。

    Raises:
        NotFound: 模型版本不存在。
        IDORError: 发起人不是所属项目的成员。
    """
    row = _repository().model_version(model_version_id)
    if row is None:
        raise NotFound('模型版本不存在')
    _authorize_project(actor, row.project_id)
    return row


def list_evaluations(actor: ActorContext, model_version_id: str) -> list[dict]:
    """列出指定模型版本的评估记录。

    Args:
        actor: 调用者上下文。
        model_version_id: 模型版本 ID。

    Returns:
        评估记录响应列表。

    Raises:
        NotFound: 模型版本不存在。
        IDORError: 发起人不是所属项目的成员。
    """
    row = _get_model_version_visible(actor, model_version_id)
    rows = _repository().evaluations(row.id)
    return [evaluation_to_response(item) for item in rows]


def register_evaluation(
    actor: ActorContext,
    model_version_id: str,
    *,
    evaluator: str,
    dataset_version_id: Optional[str],
    metrics: dict,
    status: str = 'completed',
    summary: str = '',
) -> dict:
    """为模型版本登记一条评估记录。

    Args:
        actor: 调用者上下文。
        model_version_id: 模型版本 ID。
        evaluator: 评估器标识。
        dataset_version_id: 评估所用数据集版本 ID。
        metrics: 评估指标 JSON 对象。
        status: 评估状态枚举。
        summary: 评估结论摘要。

    Returns:
        评估记录响应字典。

    Raises:
        ValidationError: 状态枚举非法或 metrics 不是 JSON 对象。
        NotFound: 模型版本不存在。
        IDORError: 发起人不是所属项目的成员。
    """
    model_version = _get_model_version_visible(actor, model_version_id)
    status = _validate_choice(status, 'status', EVALUATION_STATUSES, 'completed')
    if not isinstance(metrics, dict):
        raise ValidationError('metrics 必须是 JSON 对象')
    row = _repository().register_evaluation({
        'model_version_id': model_version.id, 'project_id': model_version.project_id,
        'experiment_id': model_version.experiment_id, 'job_id': model_version.job_id,
        'evaluator': str(evaluator or '')[:100], 'dataset_version_id': dataset_version_id or None,
        'metrics_json': metrics, 'status': status, 'summary': str(summary or '')[:5000],
    })
    return evaluation_to_response(row)


def assert_checkpoint_visible(actor: ActorContext, checkpoint_id: str, *, project_id: Optional[str] = None) -> None:
    """断言检查点对发起人可见，且（可选）属于指定项目。

    供其他模块在跨模块引用检查点前做归属与权限前置校验。

    Args:
        actor: 调用者上下文。
        checkpoint_id: 检查点 ID。
        project_id: 可选的目标项目 ID，用于跨项目访问拦截。

    Raises:
        NotFound: 检查点或其产物不存在。
        IDORError: 检查点不属于目标项目，或发起人不是所属项目的成员。
    """
    row = _repository().checkpoint(checkpoint_id)
    if row is None:
        raise NotFound('Checkpoint 不存在')
    if _repository().artifact(row.artifact_id) is None:
        raise NotFound('Checkpoint 产出物不存在')
    if project_id is not None and _C.to_uuid_str(row.project_id) != str(project_id):
        raise IDORError('Checkpoint 不属于目标项目')
    _authorize_project(actor, row.project_id)


__all__ = (
    'register_artifact',
    'register_runner_artifact_ready',
    'on_runner_artifact_ready',
    'delete_artifact',
    'get_artifact_download_url',
    'cleanup_artifact_retention',
    'cleanup_artifacts_handler',
    'ARTIFACT_CLEANUP_TASK_TYPE',
    'list_artifacts',
    'list_checkpoints',
    'mark_checkpoint',
    'register_model_version',
    'list_model_versions',
    'register_evaluation',
    'list_evaluations',
    'assert_checkpoint_visible',
)
