"""训练实验追踪服务。

该模块负责 Tracking Run、Attempt、参数、指标、标签、输入数据、
产物引用和短期写入 token 的核心写入路径。外部 SDK/Runner 不直接写表，
统一通过这里的幂等批次入口进入 training-core。
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import uuid as uuid_mod
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as datetime_timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
from pathlib import PurePosixPath
from typing import Iterable, Mapping, Sequence

from src.plugin_sdk.data import DataFilter, DataQuery, DataSort
from src.plugin_sdk.time import ensure_aware_datetime, system_now
from src.plugin_sdk.telemetry import TelemetryMetricSample

from .. import _get_plugin
from ..dtos import ActorContext, TrainingJobDTO
from ..exceptions import Conflict, Forbidden, IDORError, NotFound, ValidationError
from ..repositories.artifacts import ArtifactRepository
from ..repositories.dataset_version_reads import DatasetVersionReadRepository
from ..repositories.datasets import DatasetRepository
from ..repositories.experiments import ExperimentRepository
from ..repositories.job_queries import JobQueryRepository
from ..repositories.project_management import ProjectManagementRepository
from ..repositories.tracking import TrackingRepository, stable_key
from .storage_limits import MAX_SIGNED_SINGLE_OBJECT_BYTES
from . import _common as _C
from ._auth import actor_required, caller_required, _assert_actor_authorized, _current_caller_plugin_id


RUN_STATUSES = frozenset({'running', 'finished', 'failed', 'cancelled', 'killed'})
RUN_SOURCES = frozenset({
    'sdk', 'runner', 'manual',
    'framework', 'framework_epoch', 'framework_eval', 'framework_final',
    'tensorboard', 'log_parser',
})
TOKEN_SCOPES = frozenset({'tracking:read', 'tracking:write', 'artifact:write', 'tracking:admin'})
DEFAULT_TOKEN_EXPIRES_SECONDS = 24 * 3600
MAX_BATCH_METRICS = 10000
MAX_BATCH_KV = 1000
TOKEN_PREFIX = 'smt_'
_AGGREGATE_QUANTUM = Decimal('0.00000001')


def _aggregate_decimal(value: Decimal) -> Decimal:
    """按统一精度量化聚合值（银行家舍入）。"""
    return value.quantize(_AGGREGATE_QUANTUM, rounding=ROUND_HALF_EVEN)
MAX_ARTIFACT_UPLOAD_BYTES = MAX_SIGNED_SINGLE_OBJECT_BYTES


def _data():
    """取 training-core 插件的 DataClient；插件不可用时抛 RuntimeError。"""
    from .. import _get_plugin as get_plugin

    plugin = get_plugin()
    if plugin is None:
        raise RuntimeError('training-core 插件上下文不可用')
    return plugin.ctx.data


def _repo(source=None) -> TrackingRepository:
    """构造 Tracking 仓储；传入事务对象时绑定到该事务。"""
    return TrackingRepository(source or _data())


def _decimal_to_str(value: object) -> str:
    """将 Decimal/数值安全序列化为字符串，去除多余尾零，供 API 响应使用。"""
    if value is None:
        return ''
    if isinstance(value, Decimal):
        text = format(value, 'f')
        if '.' in text:
            text = text.rstrip('0').rstrip('.')
        return text
    return str(value)


def _json_default(value: object) -> str:
    """将非 JSON 原生对象转成稳定字符串。"""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return str(value)


def _canonical_json(value: object) -> str:
    """生成稳定 JSON 字符串，用于 hash 和幂等比较。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=_json_default)


def _payload_hash(payload: Mapping[str, object]) -> str:
    """计算批次 payload hash。"""
    return hashlib.sha256(_canonical_json(dict(payload)).encode('utf-8')).hexdigest()


def _hash_token(token: str) -> str:
    """计算 tracking token 的不可逆 hash。"""
    return hashlib.sha256(str(token or '').encode('utf-8')).hexdigest()


def _timestamp_to_datetime(value: object) -> datetime | None:
    """将秒级时间戳转换为 datetime；非法或空值返回 None。"""
    if value in (None, ''):
        return None
    if isinstance(value, bool):
        return None
    try:
        timestamp = int(value)
    except (TypeError, ValueError):
        return None
    if timestamp <= 0:
        return None
    return datetime.fromtimestamp(timestamp, tz=datetime_timezone.utc)


def _json_value(value: object, default: object) -> object:
    """读取动态模型 JSON 字段。"""
    if value is None:
        return default
    if isinstance(value, (dict, list, tuple)):
        return value
    if isinstance(value, str) and value:
        return json.loads(value)
    return default


def _bounded_str(value: object, field_name: str, *, max_length: int, allow_blank: bool = True) -> str:
    """校验字符串长度。"""
    if value is None:
        if allow_blank:
            return ''
        raise ValidationError(f'{field_name} 必填')
    if not isinstance(value, str):
        raise ValidationError(f'{field_name} 必须是字符串')
    result = value.strip()
    if not result and not allow_blank:
        raise ValidationError(f'{field_name} 不能为空')
    if len(result) > max_length:
        raise ValidationError(f'{field_name} 长度不能超过 {max_length}')
    return result


def _decimal_value(value: object, field_name: str) -> Decimal:
    """解析指标值为 Decimal。"""
    if isinstance(value, bool) or value in (None, ''):
        raise ValidationError(f'{field_name} 必须是数字')
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError(f'{field_name} 必须是数字') from exc


def _int_value(value: object, field_name: str, *, default: int = 0, minimum: int = 0) -> int:
    """解析整数并校验下限。"""
    if value in (None, ''):
        value = default
    if isinstance(value, bool):
        raise ValidationError(f'{field_name} 必须是整数')
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f'{field_name} 必须是整数') from exc
    if result < minimum:
        raise ValidationError(f'{field_name} 不能小于 {minimum}')
    return result


def _datetime_value(value: object, field_name: str) -> datetime | None:
    """解析可选 datetime。"""
    if value in (None, ''):
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.replace('Z', '+00:00')
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValidationError(f'{field_name} 必须是 ISO datetime') from exc
    else:
        raise ValidationError(f'{field_name} 必须是 ISO datetime')
    return ensure_aware_datetime(parsed)


def _value_text_and_type(value: object) -> tuple[str, str]:
    """将参数值压成文本和值类型。"""
    if isinstance(value, bool):
        return ('true' if value else 'false', 'bool')
    if isinstance(value, int) and not isinstance(value, bool):
        return (str(value), 'int')
    if isinstance(value, (float, Decimal)):
        return (str(value), 'float')
    if isinstance(value, (dict, list)):
        return (_canonical_json(value), 'json')
    if value is None:
        return ('', 'none')
    return (str(value), 'str')


def _validate_status(status: object, *, default: str = 'running') -> str:
    """校验 run 状态枚举。"""
    value = _bounded_str(status or default, 'status', max_length=32, allow_blank=False)
    if value not in RUN_STATUSES:
        raise ValidationError(f'status 仅支持 {sorted(RUN_STATUSES)}')
    return value


def _validate_source(source: object, *, default: str = 'sdk') -> str:
    """校验 tracking 来源枚举。"""
    value = _bounded_str(source or default, 'source', max_length=32, allow_blank=False)
    if value not in RUN_SOURCES:
        raise ValidationError(f'source 仅支持 {sorted(RUN_SOURCES)}')
    return value


def _create_outbox(
    repository: TrackingRepository, event_type: str, aggregate_id: object,
    project_id: object, payload: Mapping[str, object], *, generation: object,
) -> None:
    """创建训练领域 outbox 事件。"""
    repository.emit_event(
        event_type=event_type, aggregate_id=str(aggregate_id), project_id=str(project_id),
        payload=payload, generation=generation,
    )


def _authorize_project(actor: ActorContext, project_id: object) -> bool:
    """校验 actor 对项目的访问权，返回是否为 service actor。"""
    is_service = _assert_actor_authorized(actor)
    if is_service or actor.is_superuser:
        return is_service
    projects = ProjectManagementRepository(_data())
    project = projects.project(str(project_id))
    if project is None:
        raise IDORError('项目不存在或不可访问')
    if project.owner_user_id != actor.user_id and projects.member(
        str(project_id), actor.user_id,
    ) is None:
        raise IDORError('不是项目成员')
    return False


def _get_experiment(project_id: str, experiment_id: str) -> object:
    """读取并校验实验归属。"""
    experiment = ExperimentRepository(_data()).get(experiment_id)
    if experiment is None or experiment.project_id != str(project_id):
        raise NotFound('实验不存在或不属于该项目')
    return experiment


def _get_job(project_id: str, experiment_id: str, job_id: str) -> object:
    """读取并校验任务归属。"""
    job = JobQueryRepository(_data()).get(job_id)
    if job is None or job.project_id != str(project_id) or job.experiment_id != str(experiment_id):
        raise NotFound('任务不存在或不属于该实验')
    return job


def _get_attempt(project_id: str, job_id: str, attempt_id: str) -> object:
    """读取并校验 attempt 归属。"""
    attempt = _repo().get('TrainingJobAttempt', attempt_id)
    if attempt is None or attempt.project_id != str(project_id) or attempt.job_id != str(job_id):
        raise NotFound('任务执行尝试不存在或不属于该任务')
    return attempt


def _run_to_response(row: object, *, token_payload: Mapping[str, object] | None = None, replay: bool = False) -> dict[str, object]:
    """序列化 TrackingRun。"""
    payload: dict[str, object] = {
        'id': _C.to_uuid_str(row.id),
        'project_id': _C.to_uuid_str(row.project_id),
        'experiment_id': _C.to_uuid_str(row.experiment_id),
        'job_id': _C.to_uuid_str(row.job_id) if row.job_id else '',
        'attempt_id': _C.to_uuid_str(row.attempt_id) if row.attempt_id else '',
        'name': row.name or '',
        'status': row.status or '',
        'source': row.source or '',
        'framework': row.framework or '',
        'created_by_user_id': int(row.created_by_user_id or 0),
        'tags': _json_value(row.tags_json, {}),
        'params_hash': row.params_hash or '',
        'offline_resume_key': row.offline_resume_key or '',
        'started_at': row.started_at.isoformat() if row.started_at else None,
        'ended_at': row.ended_at.isoformat() if row.ended_at else None,
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'updated_at': row.updated_at.isoformat() if row.updated_at else None,
        'idempotency_replay': bool(replay),
    }
    if token_payload:
        payload['tracking_token'] = dict(token_payload)
    return payload


def _token_to_response(row: object, raw_token: str) -> dict[str, object]:
    """序列化一次性可见的 tracking token。"""
    return {
        'token': raw_token,
        'project_id': _C.to_uuid_str(row.project_id),
        'experiment_id': _C.to_uuid_str(row.experiment_id) if row.experiment_id else '',
        'job_id': _C.to_uuid_str(row.job_id) if row.job_id else '',
        'attempt_id': _C.to_uuid_str(row.attempt_id) if row.attempt_id else '',
        'run_id': _C.to_uuid_str(row.run_id) if row.run_id else '',
        'scopes': list(_json_value(row.scopes_json, [])),
        'expires_at': row.expires_at.isoformat() if row.expires_at else None,
    }


def _presigned_put_to_response(result: object) -> dict[str, object]:
    """归一化 object_storage.presigned_put 返回值。"""
    if isinstance(result, Mapping):
        raw = result
        url = raw.get('url') or raw.get('presigned_url')
        headers = raw.get('headers') or {}
        expires_at = raw.get('expires_at') or 0
        content_type = raw.get('content_type') or 'application/octet-stream'
        max_size = raw.get('max_size_bytes') or raw.get('max_size') or 0
    else:
        url = result.url or result.presigned_url
        headers = result.headers or {}
        expires_at = result.expires_at or 0
        content_type = result.content_type or 'application/octet-stream'
        max_size = result.max_size_bytes or 0
    if not isinstance(url, str) or not url:
        raise ValidationError('对象存储未返回 presigned PUT URL')
    if isinstance(headers, Mapping):
        normalized_headers = {str(k): str(v) for k, v in headers.items()}
    else:
        normalized_headers = {
            str(item[0]): str(item[1])
            for item in (headers or ())
            if isinstance(item, (list, tuple)) and len(item) == 2
        }
    return {
        'presigned_put_url': url,
        'headers': normalized_headers,
        'expires_at': int(expires_at or 0),
        'content_type': str(content_type or 'application/octet-stream'),
        'max_size_bytes': int(max_size or 0),
    }


def _safe_artifact_file_name(value: object) -> str:
    """生成适合对象存储 key 的文件名。"""
    raw = str(value or '').strip().replace('\\', '/')
    name = PurePosixPath(raw).name if raw else 'artifact.bin'
    cleaned = ''.join(ch if ch.isalnum() or ch in ('-', '_', '.', '+') else '_' for ch in name)
    cleaned = cleaned.strip('._') or 'artifact.bin'
    return cleaned[:180]


def _artifact_object_key(run: object, file_name: str) -> str:
    """构造 run 归属的受控 artifact object key。"""
    return (
        f"artifacts/{_C.to_uuid_str(run.project_id)}/"
        f"{_C.to_uuid_str(run.job_id)}/"
        f"{_C.to_uuid_str(run.id)}/"
        f"{uuid_mod.uuid4()}-{_safe_artifact_file_name(file_name)}"
    )


def _content_type(value: object) -> str:
    """校验 content_type。"""
    text = str(value or 'application/octet-stream').strip()
    if not text or len(text) > 120 or any(ord(ch) < 32 for ch in text):
        raise ValidationError('content_type 非法')
    return text


def _artifact_type(value: object) -> str:
    """校验 artifact_type。"""
    text = _bounded_str(value or 'other', 'artifact_type', max_length=32, allow_blank=False)
    if text not in {'checkpoint', 'model', 'metric', 'log', 'tensorboard', 'archive', 'table', 'image', 'other'}:
        raise ValidationError('artifact_type 非法')
    return text


def _metadata_object(value: object) -> dict[str, object]:
    """校验 metadata 对象。"""
    if value in (None, ''):
        return {}
    if not isinstance(value, dict):
        raise ValidationError('metadata 必须是 JSON 对象')
    return dict(value)


def _checkpoint_object(value: object) -> dict[str, object] | None:
    """校验 checkpoint 对象。"""
    if value in (None, ''):
        return None
    if not isinstance(value, dict):
        raise ValidationError('checkpoint 必须是 JSON 对象')
    return dict(value)


def _tracking_actor_from_grant(grant: object) -> ActorContext:
    """从 token grant 构造服务写入 actor。"""
    return ActorContext(
        user_id=int(grant.created_by_user_id or 0),
        service_caller_plugin_id='training-tracking-token',
    )


def _run_from_grant(grant: object, run_id: str | None = None) -> object:
    """校验 grant 与 run 绑定并返回 run 行。"""
    bound_run_id = _C.to_uuid_str(grant.run_id)
    if run_id and str(run_id) != bound_run_id:
        raise Forbidden('tracking token 与 run_id 不匹配')
    return _get_run_row(bound_run_id)


def _validate_artifact_object_key_for_run(run: object, object_key: str) -> str:
    """校验 SDK 上传完成回调只能登记当前 run 下的对象 key。"""
    key = _bounded_str(object_key, 'object_key', max_length=500, allow_blank=False)
    expected_prefix = (
        f"artifacts/{_C.to_uuid_str(run.project_id)}/"
        f"{_C.to_uuid_str(run.job_id)}/"
        f"{_C.to_uuid_str(run.id)}/"
    )
    if not key.startswith(expected_prefix):
        raise Forbidden('object_key 不属于当前 TrackingRun')
    return key


def _issue_token_row(
    repository: TrackingRepository,
    *,
    project_id: object,
    experiment_id: object | None,
    job_id: object | None,
    attempt_id: object | None,
    run_id: object | None,
    scopes: Sequence[str],
    created_by_user_id: int,
    expires_seconds: int,
) -> tuple[object, str]:
    """创建 token grant，并返回数据库行与明文 token。"""
    invalid = set(scopes) - TOKEN_SCOPES
    if invalid:
        raise ValidationError(f'tracking token scope 非法: {sorted(invalid)}')
    if not scopes:
        raise ValidationError('tracking token scopes 不能为空')
    ttl = max(60, min(int(expires_seconds or DEFAULT_TOKEN_EXPIRES_SECONDS), 7 * 24 * 3600))
    raw_token = f'{TOKEN_PREFIX}{secrets.token_urlsafe(32)}'
    token_hash = _hash_token(raw_token)
    row = repository.create('TrackingTokenGrant', {
        'token_hash': token_hash, 'project_id': project_id,
        'experiment_id': experiment_id, 'job_id': job_id, 'attempt_id': attempt_id,
        'run_id': run_id, 'scopes_json': list(scopes),
        'created_by_user_id': int(created_by_user_id or 0),
        'expires_at': system_now() + timedelta(seconds=ttl), 'revoked_at': None,
    }, write_key=stable_key('tracking-token', token_hash))
    return row, raw_token


def issue_tracking_token(
    actor: ActorContext,
    run_id: str,
    *,
    scopes: Sequence[str] = ('tracking:write', 'artifact:write'),
    expires_seconds: int = DEFAULT_TOKEN_EXPIRES_SECONDS,
) -> dict[str, object]:
    """为已有 TrackingRun 签发短期写入 token。"""
    run = get_run(actor, run_id)
    with _data().transaction() as transaction_data:
        from .job_deletion import touch_project_scope
        touch_project_scope(transaction_data,project_id=str(run["project_id"]),experiment_id=str(run["experiment_id"]))
        token_row, raw_token = _issue_token_row(
            _repo(transaction_data), project_id=run['project_id'],
            experiment_id=run['experiment_id'], job_id=run['job_id'] or None,
            attempt_id=run['attempt_id'] or None, run_id=run['id'], scopes=tuple(scopes),
            created_by_user_id=actor.user_id, expires_seconds=expires_seconds,
        )
    return _token_to_response(token_row, raw_token)


def _refresh_run_tags(repository: TrackingRepository, run: object):
    """将 TrackingTag 表里的标签快照回填到 TrackingRun.tags_json。"""
    tags = {
        str(row.key): str(row.value_text)
        for row in repository.list(
            'TrackingTag', (DataFilter('run_id', 'eq', run.id),),
            ordering=(DataSort('key'), DataSort('id')),
        )
    }
    return repository.update(run, {'tags_json': tags})


def _recompute_params_hash(repository: TrackingRepository, run: object):
    """根据 TrackingParam 重新计算参数 hash。"""
    params = {
        str(row.key): str(row.value_text)
        for row in repository.list(
            'TrackingParam', (DataFilter('run_id', 'eq', run.id),),
            ordering=(DataSort('key'), DataSort('id')),
        )
    }
    params_hash = hashlib.sha256(
        _canonical_json(params).encode('utf-8'),
    ).hexdigest() if params else ''
    return repository.update(run, {'params_hash': params_hash})


def _log_params(
    repository: TrackingRepository, run: object, params: Mapping[str, object],
) -> tuple[int, object]:
    """幂等写入参数，已存在不同值时报冲突。"""
    if len(params) > MAX_BATCH_KV:
        raise ValidationError('params 元素过多')
    created_count = 0
    for raw_key, raw_value in params.items():
        key = _bounded_str(str(raw_key), 'params.key', max_length=160, allow_blank=False)
        value_text, value_type = _value_text_and_type(raw_value)
        existing = repository.first('TrackingParam', (
            DataFilter('run_id', 'eq', run.id), DataFilter('key', 'eq', key),
        ))
        if existing is not None:
            if str(existing.value_text) != value_text or str(existing.value_type) != value_type:
                raise Conflict(f'参数 {key} 已存在且值不同')
            continue
        repository.create('TrackingParam', {
            'run_id': run.id, 'project_id': run.project_id,
            'experiment_id': run.experiment_id, 'key': key,
            'value_text': value_text, 'value_type': value_type, 'source': 'sdk',
        }, write_key=stable_key('tracking-param', run.id, key))
        created_count += 1
    if params:
        run = _recompute_params_hash(repository, run)
    return created_count, run


def _set_tags(
    repository: TrackingRepository, run: object, tags: Mapping[str, object],
) -> tuple[int, object]:
    """幂等写入或更新标签。"""
    if len(tags) > MAX_BATCH_KV:
        raise ValidationError('tags 元素过多')
    changed_count = 0
    for raw_key, raw_value in tags.items():
        key = _bounded_str(str(raw_key), 'tags.key', max_length=160, allow_blank=False)
        value_text = _bounded_str(str(raw_value), 'tags.value', max_length=500, allow_blank=True)
        row = repository.first('TrackingTag', (
            DataFilter('run_id', 'eq', run.id), DataFilter('key', 'eq', key),
        ))
        if row is None:
            repository.create('TrackingTag', {
                'run_id': run.id, 'project_id': run.project_id,
                'experiment_id': run.experiment_id, 'key': key, 'value_text': value_text,
            }, write_key=stable_key('tracking-tag', run.id, key))
            changed_count += 1
        elif str(row.value_text) != value_text:
            repository.update(row, {'value_text': value_text})
            changed_count += 1
    if tags:
        run = _refresh_run_tags(repository, run)
    return changed_count, run


def _mirror_job_metric(
    repository: TrackingRepository, run: object, *, step: int, name: str, value: Decimal,
) -> None:
    """将 job 绑定 run 的指标镜像到旧 TrainingJobMetric，保持现有分析页可用。"""
    if not run.job_id:
        return
    repository.mirror_job_metric(
        job_id=run.job_id, project_id=run.project_id, step=step, name=name, value=value,
    )


def _update_metric_aggregate(
    repository: TrackingRepository, run: object,
    *,
    name: str,
    source: str,
    rank: int,
    step: int,
    value: Decimal,
    wall_time: datetime | None,
) -> None:
    """在事务中更新单个指标序列的 PostgreSQL 聚合快照。"""
    filters = (
        DataFilter('run_id', 'eq', run.id), DataFilter('name', 'eq', name),
        DataFilter('source', 'eq', source), DataFilter('rank', 'eq', rank),
    )
    stored_value = _aggregate_decimal(value)
    aggregate = repository.first('TrackingMetricAgg', filters)
    if aggregate is None:
        repository.create('TrackingMetricAgg', {
            'run_id': run.id, 'project_id': run.project_id,
            'experiment_id': run.experiment_id, 'job_id': run.job_id, 'name': name,
            'source': source, 'rank': rank, 'sample_count': 1, 'min_value': stored_value,
            'max_value': stored_value, 'avg_value': stored_value, 'last_value': stored_value,
            'last_step': step, 'last_wall_time': wall_time,
        }, write_key=stable_key('tracking-aggregate', run.id, name, source, rank))
        return
    previous_count = int(aggregate.sample_count or 0)
    next_count = previous_count + 1
    previous_average = _C.to_decimal(aggregate.avg_value) if aggregate.avg_value is not None else Decimal('0')
    changes = {
        'sample_count': next_count,
        'min_value': stored_value if aggregate.min_value is None else min(
            _C.to_decimal(aggregate.min_value), stored_value,
        ),
        'max_value': stored_value if aggregate.max_value is None else max(
            _C.to_decimal(aggregate.max_value), stored_value,
        ),
        'avg_value': _aggregate_decimal(
            (previous_average * previous_count + stored_value) / next_count
        ),
    }
    if step >= int(aggregate.last_step or 0):
        changes.update({
            'last_value': stored_value,
            'last_step': step,
            'last_wall_time': wall_time,
        })
    repository.update(aggregate, changes)


def _enqueue_raw_metric_stream(run: object, *, batch_id: str, rows: tuple[Mapping[str, object], ...]) -> None:
    """镜像已提交的主库指标，不占用训练业务 Worker。"""
    plugin = _get_plugin()
    if plugin is None:
        _C.Log.warning('training-core 插件未加载，跳过原始指标镜像')
        return
    run_id = _C.to_uuid_str(run.id)
    project_id = _C.to_uuid_str(run.project_id)
    try:
        for offset in range(0, len(rows), 256):
            samples = tuple(
                TelemetryMetricSample(
                    entity_id=run_id,
                    metric_name=str(row['name']).strip(),
                    sequence=int(row['step']),
                    numeric_value=float(row['value']),
                    source=str(row['source']).strip(),
                    partition=int(row['rank']),
                    timestamp_ms=int(row['timestamp_ms']),
                )
                for row in rows[offset:offset + 256]
            )
            plugin.ctx.telemetry.enqueue_metrics('metrics', samples, project_id=project_id)
    except Exception as exc:
        _C.Log.warning(f'原始指标镜像提交失败 run={run_id}: {type(exc).__name__}')


def _log_metrics(
    repository: TrackingRepository, run: object,
    metrics: Iterable[Mapping[str, object]],
    *,
    tdengine_rows: list[dict[str, object]] | None = None,
) -> int:
    """幂等写入指标样本。"""
    rows = list(metrics or ())
    if len(rows) > MAX_BATCH_METRICS:
        raise ValidationError('metrics 元素过多')
    created_count = 0
    for index, item in enumerate(rows):
        if not isinstance(item, Mapping):
            raise ValidationError(f'metrics[{index}] 必须是 JSON 对象')
        name = _bounded_str(item.get('name') or item.get('metric'), f'metrics[{index}].name', max_length=160, allow_blank=False)
        value = _decimal_value(item.get('value'), f'metrics[{index}].value')
        step = _int_value(item.get('step'), f'metrics[{index}].step', default=0, minimum=0)
        source = _validate_source(item.get('source'), default='sdk')
        rank = _int_value(item.get('rank'), f'metrics[{index}].rank', default=0, minimum=0)
        idempotency_key = _bounded_str(
            item.get('idempotency_key') or f'{name}:{step}:{source}:{rank}',
            f'metrics[{index}].idempotency_key',
            max_length=160,
            allow_blank=False,
        )
        row = repository.first('TrackingMetricSample', (
            DataFilter('run_id', 'eq', run.id), DataFilter('name', 'eq', name),
            DataFilter('step', 'eq', step), DataFilter('source', 'eq', source),
            DataFilter('rank', 'eq', rank),
            DataFilter('idempotency_key', 'eq', idempotency_key),
        ))
        if row is not None:
            if _C.to_decimal(row.value_decimal) != value:
                raise Conflict(f'指标 {name}@{step} 幂等键重复但值不同')
            continue
        wall_time = _datetime_value(item.get('wall_time'), f'metrics[{index}].wall_time')
        repository.create('TrackingMetricSample', {
            'run_id': run.id, 'attempt_id': run.attempt_id, 'project_id': run.project_id,
            'experiment_id': run.experiment_id, 'job_id': run.job_id, 'name': name,
            'step': step, 'wall_time': wall_time, 'value_decimal': value,
            'source': source, 'rank': rank,
            'node_uuid': _bounded_str(
                item.get('node_uuid') or '', f'metrics[{index}].node_uuid', max_length=64,
            ),
            'series_key': _bounded_str(
                item.get('series_key') or '', f'metrics[{index}].series_key', max_length=220,
            ),
            'idempotency_key': idempotency_key,
        }, write_key=stable_key(
            'tracking-sample', run.id, name, step, source, rank, idempotency_key,
        ))
        _update_metric_aggregate(
            repository, run,
            name=name,
            source=source,
            rank=rank,
            step=step,
            value=value,
            wall_time=wall_time,
        )
        if tdengine_rows is not None:
            sample_time = wall_time or system_now()
            tdengine_rows.append({
                'name': name,
                'step': step,
                'value': str(value),
                'source': source,
                'rank': rank,
                'wall_time': wall_time.isoformat() if wall_time is not None else '',
                'timestamp_ms': int(sample_time.timestamp() * 1000) + index,
            })
        _mirror_job_metric(repository, run, step=step, name=name, value=value)
        created_count += 1
    return created_count


def _log_input_datasets(
    repository: TrackingRepository, run: object,
    input_datasets: Iterable[Mapping[str, object]],
) -> int:
    """写入 run 使用的数据版本 lineage。"""
    versions = DatasetVersionReadRepository(repository.data)
    created_count = 0
    for index, item in enumerate(list(input_datasets or ())):
        if not isinstance(item, Mapping):
            raise ValidationError(f'input_datasets[{index}] 必须是 JSON 对象')
        dataset_version_id = _bounded_str(item.get('dataset_version_id'), f'input_datasets[{index}].dataset_version_id', max_length=64, allow_blank=False)
        if versions.get_for_project(run.project_id, dataset_version_id) is None:
            raise NotFound('输入数据版本不存在或不属于该项目')
        role = _bounded_str(item.get('role') or 'train', f'input_datasets[{index}].role', max_length=40, allow_blank=False)
        slice_ref = _bounded_str(item.get('slice_ref') or '', f'input_datasets[{index}].slice_ref', max_length=160)
        row = repository.first('TrackingInputDataset', (
            DataFilter('run_id', 'eq', run.id),
            DataFilter('dataset_version_id', 'eq', dataset_version_id),
            DataFilter('role', 'eq', role), DataFilter('slice_ref', 'eq', slice_ref),
        ))
        if row is not None:
            continue
        repository.create('TrackingInputDataset', {
            'run_id': run.id, 'project_id': run.project_id,
            'experiment_id': run.experiment_id, 'dataset_version_id': dataset_version_id,
            'role': role,
            'schema_hash': _bounded_str(
                item.get('schema_hash') or '', f'input_datasets[{index}].schema_hash',
                max_length=64,
            ),
            'slice_ref': slice_ref,
        }, write_key=stable_key(
            'tracking-input', run.id, dataset_version_id, role, slice_ref,
        ))
        created_count += 1
    return created_count


def _log_artifact_refs(
    repository: TrackingRepository, run: object,
    artifact_refs: Iterable[Mapping[str, object]],
) -> int:
    """写入 run 与已登记 artifact 的引用关系。"""
    artifacts = ArtifactRepository(repository.data)
    created_count = 0
    for index, item in enumerate(list(artifact_refs or ())):
        if not isinstance(item, Mapping):
            raise ValidationError(f'artifact_refs[{index}] 必须是 JSON 对象')
        artifact_id = _bounded_str(item.get('artifact_id'), f'artifact_refs[{index}].artifact_id', max_length=64, allow_blank=False)
        artifact = artifacts.artifact(artifact_id)
        if artifact is None or artifact.project_id != run.project_id:
            raise NotFound('产物不存在或不属于该项目')
        row = repository.first('TrackingArtifactRef', (
            DataFilter('run_id', 'eq', run.id), DataFilter('artifact_id', 'eq', artifact.id),
        ))
        if row is not None:
            continue
        from .job_deletion import touch_artifact_reference
        touch_artifact_reference(repository.data,str(artifact.id),str(run.project_id))
        repository.create('TrackingArtifactRef', {
            'run_id': run.id, 'project_id': run.project_id,
            'experiment_id': run.experiment_id, 'artifact_id': artifact.id,
            'kind': _bounded_str(
                item.get('kind') or artifact.artifact_type or 'artifact',
                f'artifact_refs[{index}].kind', max_length=32, allow_blank=False,
            ),
            'logical_path': _bounded_str(
                item.get('logical_path') or artifact.object_key or '',
                f'artifact_refs[{index}].logical_path', max_length=500,
            ),
            'metadata_json': dict(item.get('metadata') or {}),
        }, write_key=stable_key('tracking-artifact-ref', run.id, artifact.id))
        created_count += 1
    return created_count


def _get_run_row(run_id: str, *, repository: TrackingRepository | None = None) -> object:
    """读取 TrackingRun 行。"""
    run = (repository or _repo()).get('TrackingRun', run_id)
    if run is None:
        raise NotFound('TrackingRun 不存在')
    return run


_JOB_TERMINAL_TO_RUN_STATUS: dict[str, str] = {
    'completed': 'finished',
    'failed': 'failed',
    'cancelled': 'cancelled',
    'preempted': 'killed',
}


def _reconcile_run_payloads(rows: Sequence[object]) -> list[dict[str, object]]:
    """对历史仍标记 running 但关联任务已终态的 TrackingRun 在读取时对账终态。"""
    payloads = [_run_to_response(row) for row in rows]
    if not payloads:
        return payloads
    from ..repositories.run_presentation import project_run_presentations
    presentation = project_run_presentations(_data(), payloads)
    for item in payloads:
        item.update(presentation[str(item["id"])])
    running_job_ids = tuple(dict.fromkeys(
        str(item['job_id'])
        for item in payloads
        if item.get('status') == 'running' and item.get('job_id')
    ))
    if not running_job_ids:
        return payloads
    jobs = JobQueryRepository(_data()).get_many(running_job_ids)
    for item in payloads:
        if item.get('status') != 'running' or not item.get('job_id'):
            continue
        job = jobs.get(str(item['job_id']))
        if job is None or str(job.project_id) != str(item.get('project_id')):
            continue
        reconciled = _JOB_TERMINAL_TO_RUN_STATUS.get(str(job.state or ''))
        if reconciled:
            item['status'] = reconciled
            if not item.get('ended_at') and job.finished_at is not None:
                item['ended_at'] = job.finished_at.isoformat()
    return payloads


def get_run(actor: ActorContext, run_id: str) -> dict[str, object]:
    """读取单个 TrackingRun。"""
    run = _get_run_row(str(run_id))
    _authorize_project(actor, run.project_id)
    return _reconcile_run_payloads([run])[0]


def _run_list_filters(
    project_id: str,
    *,
    experiment_id: str | None = None,
    job_id: str | None = None,
    status: str | None = None,
) -> list[DataFilter]:
    """构建 TrackingRun 列表过滤条件（list_runs / list_runs_page 共用）。"""
    filters = [DataFilter('project_id', 'eq', project_id)]
    if experiment_id:
        filters.append(DataFilter('experiment_id', 'eq', experiment_id))
    if job_id:
        filters.append(DataFilter('job_id', 'eq', job_id))
    if status:
        filters.append(DataFilter('status', 'eq', _validate_status(status)))
    return filters


def _list_runs_by_db_status(
    project_id: str,
    *,
    experiment_id: str | None = None,
    job_id: str | None = None,
    db_status: str,
    max_rows: int = 2000,
) -> list[object]:
    """按 DB 原始 status 有界分页拉取 TrackingRun 行，供读侧状态对账后二次过滤使用。"""
    filters = tuple(_run_list_filters(
        project_id, experiment_id=experiment_id, job_id=job_id, status=db_status,
    ))
    ordering = (DataSort('created_at', 'desc'), DataSort('id', 'desc'))
    collected: list[object] = []
    page_no = 1
    page_size = 200
    while len(collected) < max_rows:
        rows, total = _repo().page(
            'TrackingRun',
            filters,
            ordering=ordering,
            page=page_no,
            page_size=page_size,
        )
        if not rows:
            break
        collected.extend(rows)
        if len(collected) >= total or len(rows) < page_size:
            break
        page_no += 1
    return collected[:max_rows]


def _reconciled_runs_for_status(
    project_id: str,
    *,
    experiment_id: str | None = None,
    job_id: str | None = None,
    status: str,
    max_rows: int = 2000,
) -> list[dict[str, object]]:
    """对账按 status 过滤的 TrackingRun：

    历史终态任务可能遗留 DB `status='running'` 的 Run。若直接按 DB `status` 过滤：
    - `status='failed'/'finished'/'cancelled'/'killed'` 会漏掉历史滞留行；
    - `status='running'` 会返回已被对账为终态的行并虚增 total。
    因此对账 `running` 行后再按最终状态筛选与排序。
    """
    validated = _validate_status(status)
    candidates: list[object] = []
    seen_ids: set[str] = set()
    for db_status in (('running',) if validated == 'running' else (validated, 'running')):
        for row in _list_runs_by_db_status(
            project_id,
            experiment_id=experiment_id,
            job_id=job_id,
            db_status=db_status,
            max_rows=max_rows,
        ):
            row_id = str(row.id)
            if row_id in seen_ids:
                continue
            seen_ids.add(row_id)
            candidates.append(row)
    reconciled = [
        item for item in _reconcile_run_payloads(candidates)
        if str(item.get('status') or '') == validated
    ]
    reconciled.sort(
        key=lambda item: (str(item.get('created_at') or ''), str(item.get('id') or '')),
        reverse=True,
    )
    return reconciled


def list_runs(
    actor: ActorContext,
    project_id: str,
    *,
    experiment_id: str | None = None,
    job_id: str | None = None,
    status: str | None = None,
    limit: int = 100,
) -> list[dict[str, object]]:
    """列出项目内 TrackingRun（有界单页，命中总数超 limit 抛错；分页请用 list_runs_page）。"""
    _authorize_project(actor, project_id)
    capped_limit = max(1, min(int(limit or 100), 500))
    if status:
        matched = _reconciled_runs_for_status(
            project_id,
            experiment_id=experiment_id,
            job_id=job_id,
            status=status,
            max_rows=max(2000, capped_limit + 1),
        )
        if len(matched) > capped_limit:
            raise ValidationError(f'查询结果超过上限 {capped_limit}，请改用分页接口')
        return matched
    rows = _repo().list(
        'TrackingRun',
        tuple(_run_list_filters(project_id, experiment_id=experiment_id, job_id=job_id, status=None)),
        ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
        maximum=capped_limit,
    )
    return _reconcile_run_payloads(rows)


def list_runs_page(
    actor: ActorContext,
    project_id: str,
    *,
    experiment_id: str | None = None,
    job_id: str | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[dict[str, object]], int]:
    """分页列出项目内 TrackingRun，返回（当前页数据, 命中总数）。"""
    _authorize_project(actor, project_id)
    page_no = max(1, int(page or 1))
    size = max(1, min(int(page_size or 20), 200))
    if status:
        matched = _reconciled_runs_for_status(
            project_id,
            experiment_id=experiment_id,
            job_id=job_id,
            status=status,
            max_rows=max(2000, page_no * size),
        )
        start = (page_no - 1) * size
        return (matched[start:start + size], len(matched))
    rows, total = _repo().page(
        'TrackingRun',
        tuple(_run_list_filters(project_id, experiment_id=experiment_id, job_id=job_id, status=None)),
        ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
        page=page_no,
        page_size=size,
    )
    return (_reconcile_run_payloads(rows), total)


_TERMINAL_ATTEMPT_STATES = frozenset({'completed', 'failed', 'cancelled', 'killed'})
_ACTIVE_DISPATCH_STATES = frozenset({'allocating', 'dispatching', 'running'})
_FORMAL_DISPATCH_HANDLE = re.compile(r'dispatch-[0-9a-f]{64}\Z')


@dataclass(frozen=True)
class _RunnerAttemptBinding:
    """已验证的单实例派发身份。"""

    project_id: str
    handle: str
    node_uuid: str
    runner_kind: str
    generation: int | None


def _verify_current_runner(
    data, job: TrainingJobDTO, *, handle: str, node_uuid: str,
    runner_kind: str, project_id: str, generation: int | None,
) -> int | None:
    """在任务写事务内复核当前绑定及不可变派发代次。"""
    if (str(job.project_id) != project_id or job.runner_exec_handle != handle
            or job.runner_kind != runner_kind
            or node_uuid not in job.assigned_node_uuids
            or job.state not in _ACTIVE_DISPATCH_STATES):
        raise Conflict('Runner execution 与训练任务派发绑定不匹配')
    if generation is not None and (type(generation) is not int or not 1 <= generation <= 2**53 - 1):
        raise ValidationError('attempt_generation 必须为有效正整数')
    if not _FORMAL_DISPATCH_HANDLE.fullmatch(handle):
        if generation is not None:
            raise Conflict('Runner 派发世代与执行句柄不匹配')
        return None

    from ..repositories.dispatch_ledger import _lookup, _payload
    from ..repositories.cancellation_fence import pending_fence, _row, _payload as identity_payload, _DISPATCH_EVENT

    if runner_kind == 'venv':
        fence = pending_fence(data, str(job.id))
        if fence is not None and fence.get('exec_handle') == handle:
            raise Conflict('Runner 派发已进入取消清理')

    verified = None
    ledger = _lookup(data, handle)
    if ledger is not None:
        payload = _payload(ledger)
        request = payload['request']
        if (payload['phase'] not in {'issued', 'committed', 'done'}
                or request['job_id'] != str(job.id)
                or request['project_id'] != project_id
                or payload['experiment_id'] != str(job.experiment_id)
                or payload['actor_user_id'] != job.submitted_by_user_id
                or request['exec_handle_id'] != handle
                or request['runner_kind'] != runner_kind
                or request['node_uuid'] != node_uuid
                or tuple(request['allocation_ids']) != tuple(job.assigned_gpu_alloc_ids)
                or tuple(job.assigned_node_uuids) != (node_uuid,)):
            raise Conflict('Runner 派发账本与执行身份不匹配')
        verified = payload['intent']['entry_version']
    elif runner_kind == 'venv':
        proof = identity_payload(
            _row(data, 'dispatch-identity:' + handle.removeprefix('dispatch-'), _DISPATCH_EVENT),
            str(job.id),
        )
        if proof is not None:
            if (proof.get('project_id') != project_id or proof.get('exec_handle') != handle
                    or proof.get('runner_kind') != runner_kind or proof.get('node_uuid') != node_uuid
                    or tuple(job.assigned_node_uuids) != (node_uuid,)):
                raise Conflict('Runner 派发身份事实不匹配')
            verified = proof.get('queue_entry_version')
    if verified is not None and (type(verified) is not int or not 1 <= verified <= 2**53 - 1):
        raise Conflict('Runner 派发世代事实无效')
    if generation is not None and generation != verified:
        raise Conflict('Runner 派发世代缺失或不匹配')
    return verified


def _exact_attempt(repository: TrackingRepository, job: TrainingJobDTO, handle: str):
    """按任务及精确执行句柄读取唯一尝试，重复记录拒绝猜测。"""
    if not handle:
        return None
    try:
        rows = repository.list('TrainingJobAttempt', (
            DataFilter('job_id', 'eq', job.id), DataFilter('runner_exec_handle', 'eq', handle),
        ), maximum=2)
    except ValueError as exc:
        raise Conflict('Runner 执行尝试身份存在歧义') from exc
    if len(rows) > 1:
        raise Conflict('Runner 执行尝试身份存在歧义')
    row = rows[0] if rows else None
    if row is not None:
        _validate_attempt_scope(row, job)
    return row


def _validate_attempt_scope(row, job: TrainingJobDTO) -> None:
    """尝试、任务、项目及实验必须属于同一资源范围。"""
    if (str(row.job_id) != str(job.id) or str(row.project_id) != str(job.project_id)
            or str(row.experiment_id) != str(job.experiment_id)):
        raise Conflict('Runner 执行尝试不属于当前任务范围')


def _check_attempt_binding(row, *, handle: str, kind: str,
                           node_uuids: Sequence[str] = (), allocation_ids: Sequence[str] = (),
                           resource_id: str = '') -> None:
    """已有执行身份不可被不同句柄、资源、Runner 或节点替换。"""
    if ((handle and row.runner_exec_handle and row.runner_exec_handle != handle)
            or (kind and row.runner_kind and row.runner_kind != kind)
            or (resource_id and row.runner_resource_id and row.runner_resource_id != resource_id)
            or (node_uuids and row.assigned_node_uuids_json
                and tuple(row.assigned_node_uuids_json) != tuple(node_uuids))
            or (allocation_ids and row.assigned_gpu_alloc_ids_json
                and tuple(row.assigned_gpu_alloc_ids_json) != tuple(allocation_ids))):
        raise Conflict('Runner execution identity conflict')


def _locked_job(data, job: TrainingJobDTO, *, dispatch_source: str) -> TrainingJobDTO:
    """通过任务 CAS 串行化写入并重新读取权威当前绑定。"""
    from .job_deletion import touch_job
    touch_job(data, str(job.id), str(job.project_id), dispatch_source=dispatch_source)
    current = JobQueryRepository(data).get(str(job.id))
    if (current is None or current.project_id != job.project_id
            or current.experiment_id != job.experiment_id):
        raise Conflict('Runner 任务归属已变化')
    return current


def _ensure_attempt_row(
    repository: TrackingRepository, job: TrainingJobDTO, *,
    attempt_no: int | None = None,
    runner_exec_handle: str = '',
    runner_resource_id: str = '',
    runner_kind: str = '',
    assigned_node_uuids: Sequence[str] = (),
    assigned_gpu_alloc_ids: Sequence[str] = (),
    state: str = 'pending',
):
    """幂等确保任务的第 attempt_no 次执行尝试行存在；缺省时自动递增编号。"""
    row = _exact_attempt(repository, job, runner_exec_handle)
    if row is not None:
        if attempt_no is not None and int(attempt_no) != row.attempt_no:
            raise Conflict('Runner 执行尝试编号与句柄不匹配')
        attempt_no = row.attempt_no
    elif attempt_no is None:
        previous = repository.first(
            'TrainingJobAttempt', (DataFilter('job_id', 'eq', job.id),),
            ordering=(DataSort('attempt_no', 'desc'), DataSort('id')),
        )
        attempt_no = 1 if previous is None else int(previous.attempt_no or 0) + 1
    attempt_no = _int_value(attempt_no, 'attempt_no', default=1, minimum=1)
    if row is None:
        row = repository.first('TrainingJobAttempt', (
            DataFilter('job_id', 'eq', job.id), DataFilter('attempt_no', 'eq', attempt_no),
        ))
    if row is not None:
        _validate_attempt_scope(row, job)
        _check_attempt_binding(row, handle=runner_exec_handle, kind=runner_kind,
                               node_uuids=assigned_node_uuids, allocation_ids=assigned_gpu_alloc_ids,
                               resource_id=runner_resource_id)
        if (runner_exec_handle and _FORMAL_DISPATCH_HANDLE.fullmatch(runner_exec_handle)
                and not row.runner_exec_handle):
            raise Conflict('不能将匿名尝试推断为特定派发')
        if row.state in _TERMINAL_ATTEMPT_STATES and state not in _TERMINAL_ATTEMPT_STATES:
            raise Conflict('Runner 执行尝试已结束')
    created = row is None
    if row is None:
        row = repository.create('TrainingJobAttempt', {
            'job_id': job.id, 'project_id': job.project_id,
            'experiment_id': job.experiment_id, 'attempt_no': attempt_no,
            'runner_exec_handle': runner_exec_handle[:200], 'runner_kind': runner_kind[:20],
            'runner_resource_id': runner_resource_id[:200],
            'state': _bounded_str(
                state or 'pending', 'state', max_length=40, allow_blank=False,
            ),
            'assigned_node_uuids_json': list(assigned_node_uuids or ()),
            'assigned_gpu_alloc_ids_json': list(assigned_gpu_alloc_ids or ()),
            'failure_type': '', 'failure_reason': '', 'started_at': None,
            'finished_at': None, 'exit_code': None,
        }, write_key=stable_key('tracking-attempt', job.id, attempt_no))
    else:
        row = repository.update(row, {
            'runner_exec_handle': runner_exec_handle[:200] or row.runner_exec_handle,
            'runner_resource_id': runner_resource_id[:200] or row.runner_resource_id,
            'runner_kind': runner_kind[:20] or row.runner_kind,
            'state': _bounded_str(
                state or row.state or 'pending', 'state', max_length=40, allow_blank=False,
            ),
            'assigned_node_uuids_json': list(
                assigned_node_uuids or row.assigned_node_uuids_json,
            ),
            'assigned_gpu_alloc_ids_json': list(
                assigned_gpu_alloc_ids or row.assigned_gpu_alloc_ids_json,
            ),
        })
    return row, created


def ensure_attempt_for_job(
    actor: ActorContext, job_id: str, *, attempt_no: int | None = None,
    runner_exec_handle: str = '', runner_resource_id: str = '', runner_kind: str = '',
    assigned_node_uuids: Sequence[str] = (), assigned_gpu_alloc_ids: Sequence[str] = (),
    state: str = 'pending',
) -> dict[str, object]:
    """为 Runner 执行创建或复用 TrainingJobAttempt。"""
    job = JobQueryRepository(_data()).get(job_id)
    if job is None:
        raise NotFound('训练任务不存在')
    _authorize_project(actor, job.project_id)
    with _data().transaction() as transaction_data:
        job = _locked_job(transaction_data, job, dispatch_source='tracking-attempt')
        row, created = _ensure_attempt_row(
            _repo(transaction_data), job, attempt_no=attempt_no,
            runner_exec_handle=runner_exec_handle,
            runner_resource_id=runner_resource_id,
            runner_kind=runner_kind,
            assigned_node_uuids=assigned_node_uuids,
            assigned_gpu_alloc_ids=assigned_gpu_alloc_ids, state=state,
        )
    return _ensure_attempt_response(row, created)


def _ensure_attempt_response(row, created: bool) -> dict[str, object]:
    """投影创建或复用的执行尝试。"""
    return {
        'id': _C.to_uuid_str(row.id),
        'job_id': _C.to_uuid_str(row.job_id),
        'project_id': _C.to_uuid_str(row.project_id),
        'experiment_id': _C.to_uuid_str(row.experiment_id),
        'attempt_no': int(row.attempt_no),
        'runner_exec_handle': row.runner_exec_handle or '',
        'runner_resource_id': row.runner_resource_id or '',
        'runner_kind': row.runner_kind or '',
        'state': row.state,
        'created': created,
    }


def update_attempt_lifecycle(
    actor: ActorContext,
    job_id: str,
    *,
    attempt_id: str | None = None,
    attempt_no: int | None = None,
    state: str,
    runner_exec_handle: str = '',
    runner_resource_id: str = '',
    runner_kind: str = '',
    started_at_ts: object | None = None,
    finished_at_ts: object | None = None,
    exit_code: object | None = None,
    failure_type: str = '',
    failure_reason: str = '',
    assigned_node_uuids: Sequence[str] = (),
    assigned_gpu_alloc_ids: Sequence[str] = (),
) -> dict[str, object]:
    """幂等更新精确 TrainingJobAttempt 生命周期字段。"""
    job = JobQueryRepository(_data()).get(job_id)
    if job is None:
        raise NotFound('训练任务不存在')
    _authorize_project(actor, job.project_id)
    with _data().transaction() as transaction_data:
        job = _locked_job(transaction_data, job, dispatch_source='tracking-attempt-lifecycle')
        return _update_attempt_lifecycle_locked(
            transaction_data, job, attempt_id=attempt_id, attempt_no=attempt_no,
            state=state, runner_exec_handle=runner_exec_handle, runner_resource_id=runner_resource_id,
            runner_kind=runner_kind, started_at_ts=started_at_ts, finished_at_ts=finished_at_ts,
            exit_code=exit_code, failure_type=failure_type, failure_reason=failure_reason,
            assigned_node_uuids=assigned_node_uuids, assigned_gpu_alloc_ids=assigned_gpu_alloc_ids,
        )


def _update_attempt_lifecycle_locked(
    transaction_data,
    job: TrainingJobDTO,
    *,
    attempt_id: str | None = None,
    attempt_no: int | None = None,
    state: str,
    runner_exec_handle: str = '',
    runner_resource_id: str = '',
    runner_kind: str = '',
    started_at_ts: object | None = None,
    finished_at_ts: object | None = None,
    exit_code: object | None = None,
    failure_type: str = '',
    failure_reason: str = '',
    assigned_node_uuids: Sequence[str] = (),
    assigned_gpu_alloc_ids: Sequence[str] = (),
) -> dict[str, object]:
    """调用方持有任务写事务；显式尝试或句柄不允许回落至任意最新尝试。"""
    repository = _repo(transaction_data)
    handle = _bounded_str(runner_exec_handle, 'runner_exec_handle', max_length=200)
    row = None
    if attempt_id:
        row = repository.get('TrainingJobAttempt', attempt_id)
        if row is None:
            raise Conflict('Runner 执行尝试不存在')
        _validate_attempt_scope(row, job)
        if attempt_no is not None and row.attempt_no != _int_value(attempt_no, 'attempt_no', minimum=1):
            raise Conflict('Runner 执行尝试编号不匹配')
        if handle:
            exact = _exact_attempt(repository, job, handle)
            if exact is not None and exact.id != row.id:
                raise Conflict('Runner 执行尝试与精确句柄不匹配')
    elif handle:
        row = _exact_attempt(repository, job, handle)
        if row is not None and attempt_no is not None and row.attempt_no != _int_value(attempt_no, 'attempt_no', minimum=1):
            raise Conflict('Runner 执行尝试编号与句柄不匹配')
    elif attempt_no is not None:
        number = _int_value(attempt_no, 'attempt_no', minimum=1)
        row = repository.first('TrainingJobAttempt', (
            DataFilter('job_id', 'eq', job.id), DataFilter('attempt_no', 'eq', number),
        ))
        if row is None:
            raise Conflict('Runner 执行尝试编号不存在')
    elif job.runner_exec_handle:
        handle = str(job.runner_exec_handle)
        row = _exact_attempt(repository, job, handle)
        if row is None:
            raise Conflict('缺少当前 Runner 执行尝试')
    else:
        row = repository.first(
            'TrainingJobAttempt', (DataFilter('job_id', 'eq', job.id),),
            ordering=(DataSort('attempt_no', 'desc'), DataSort('id')),
        )

    if row is None:
        if handle and _FORMAL_DISPATCH_HANDLE.fullmatch(handle):
            nodes = tuple(assigned_node_uuids or job.assigned_node_uuids)
            if len(nodes) != 1 or attempt_no is not None:
                raise Conflict('缺少可证明的 Runner 执行尝试绑定')
            verified = _verify_current_runner(
                transaction_data, job, handle=handle, node_uuid=nodes[0],
                runner_kind=runner_kind or job.runner_kind, project_id=str(job.project_id), generation=None,
            )
            if verified is None:
                raise Conflict('缺少 Runner 派发世代证明')
            runner_kind = runner_kind or job.runner_kind
            assigned_node_uuids = nodes
            assigned_gpu_alloc_ids = tuple(assigned_gpu_alloc_ids or job.assigned_gpu_alloc_ids)
        elif handle and job.runner_exec_handle and handle != job.runner_exec_handle:
            raise Conflict('Runner 执行句柄与当前任务不匹配')
        row, _created = _ensure_attempt_row(
            repository, job, runner_exec_handle=handle,
            runner_kind=runner_kind, assigned_node_uuids=assigned_node_uuids,
            assigned_gpu_alloc_ids=assigned_gpu_alloc_ids, state=state or 'running',
        )
    _validate_attempt_scope(row, job)

    normalized_state = _bounded_str(
        state or row.state or 'running', 'state', max_length=40, allow_blank=False,
    )
    changes: dict[str, object] = {}
    normalized_handle = _bounded_str(
        handle, 'runner_exec_handle', max_length=200,
    )
    if normalized_handle and row.runner_exec_handle != normalized_handle:
        if _FORMAL_DISPATCH_HANDLE.fullmatch(normalized_handle):
            raise Conflict('不能将匿名尝试推断为特定派发')
        changes['runner_exec_handle'] = normalized_handle
    normalized_resource_id = _bounded_str(
        runner_resource_id, 'runner_resource_id', max_length=200,
    )
    if normalized_resource_id and row.runner_resource_id != normalized_resource_id:
        if row.runner_resource_id:
            raise Conflict('Runner execution resource identity conflict')
        changes['runner_resource_id'] = normalized_resource_id
    if normalized_resource_id and normalized_state == 'running' and job.repro_bundle.get('artifact_outputs'):
        changes['artifact_cleanup_pending'] = True
    normalized_runner_kind = _bounded_str(
        runner_kind, 'runner_kind', max_length=20,
    )
    _check_attempt_binding(row, handle=normalized_handle, kind=normalized_runner_kind,
                           node_uuids=assigned_node_uuids, allocation_ids=assigned_gpu_alloc_ids,
                           resource_id=normalized_resource_id)
    if row.state in _TERMINAL_ATTEMPT_STATES and normalized_state not in _TERMINAL_ATTEMPT_STATES:
        raise Conflict('Runner 执行尝试已结束')
    if normalized_runner_kind and row.runner_kind != normalized_runner_kind:
        changes['runner_kind'] = normalized_runner_kind
    if row.state != normalized_state:
        changes['state'] = normalized_state

    started_at = _timestamp_to_datetime(started_at_ts)
    if started_at is not None and row.started_at is None:
        changes['started_at'] = started_at
    elif normalized_state == 'running' and row.started_at is None:
        changes['started_at'] = system_now()

    finished_at = _timestamp_to_datetime(finished_at_ts)
    if normalized_state in {'completed', 'failed', 'cancelled', 'killed'}:
        if finished_at is None:
            finished_at = system_now()
        changes['finished_at'] = finished_at
        if exit_code is not None and not isinstance(exit_code, bool):
            try:
                changes['exit_code'] = int(exit_code)
            except (TypeError, ValueError):
                pass
        changes['failure_type'] = _bounded_str(
            failure_type, 'failure_type', max_length=40,
        )
        changes['failure_reason'] = str(failure_reason or '')[:2000]

    if assigned_node_uuids:
        changes['assigned_node_uuids_json'] = [str(item) for item in assigned_node_uuids]
    if assigned_gpu_alloc_ids:
        changes['assigned_gpu_alloc_ids_json'] = [
            str(item) for item in assigned_gpu_alloc_ids
        ]
    if changes:
        row = repository.update(row, changes)
    return _attempt_to_response(row)


def start_run(
    actor: ActorContext,
    project_id: str,
    experiment_id: str,
    *,
    job_id: str | None = None,
    attempt_id: str | None = None,
    name: str = '',
    source: str = 'sdk',
    framework: str = '',
    tags: Mapping[str, object] | None = None,
    params: Mapping[str, object] | None = None,
    input_datasets: Iterable[Mapping[str, object]] = (),
    offline_resume_key: str | None = None,
    issue_token: bool = False,
    token_expires_seconds: int = DEFAULT_TOKEN_EXPIRES_SECONDS,
    _runner_binding: _RunnerAttemptBinding | None = None,
) -> dict[str, object]:
    """创建或恢复 TrackingRun。"""
    _authorize_project(actor, project_id)
    _get_experiment(project_id, experiment_id)
    if job_id:
        _get_job(project_id, experiment_id, job_id)
    if attempt_id:
        if not job_id:
            raise ValidationError('attempt_id 需要同时提供 job_id')
        _get_attempt(project_id, job_id, attempt_id)
    resume_key = _bounded_str(offline_resume_key or '', 'offline_resume_key', max_length=160)
    generation = resume_key or str(uuid_mod.uuid4())
    with _data().transaction() as transaction_data:
        from .job_deletion import touch_project_scope,touch_job
        touch_project_scope(transaction_data,project_id=str(project_id),experiment_id=str(experiment_id))
        if job_id:touch_job(transaction_data,str(job_id),str(project_id),dispatch_source="tracking-run")
        repository = _repo(transaction_data)
        if _runner_binding is not None:
            current = JobQueryRepository(transaction_data).get(str(job_id))
            if current is None or str(current.experiment_id) != str(experiment_id):
                raise Conflict('Runner 训练任务已变化')
            _verify_current_runner(
                transaction_data, current, handle=_runner_binding.handle,
                node_uuid=_runner_binding.node_uuid, runner_kind=_runner_binding.runner_kind,
                project_id=_runner_binding.project_id, generation=_runner_binding.generation,
            )
            row = _exact_attempt(repository, current, _runner_binding.handle)
            if row is None or str(row.id) != str(attempt_id) or row.state in _TERMINAL_ATTEMPT_STATES:
                raise Conflict('Runner 执行尝试已变化')
        if resume_key:
            existing = repository.first(
                'TrackingRun', (DataFilter('offline_resume_key', 'eq', resume_key),),
            )
            if existing is not None:
                if existing.project_id != str(project_id):
                    raise IDORError('offline_resume_key 不属于该项目')
                return _run_to_response(existing, replay=True)
        run = repository.create('TrackingRun', {
            'project_id': project_id, 'experiment_id': experiment_id,
            'job_id': job_id or None, 'attempt_id': attempt_id or None,
            'name': _bounded_str(name or '', 'name', max_length=200),
            'status': 'running', 'source': _validate_source(source),
            'framework': _bounded_str(framework or '', 'framework', max_length=64),
            'created_by_user_id': int(actor.user_id or 0), 'tags_json': {},
            'params_hash': '', 'offline_resume_key': resume_key or None,
            'started_at': system_now(), 'ended_at': None,
        }, write_key=stable_key('tracking-run', generation))
        params_created, run = _log_params(repository, run, params or {})
        tags_created, run = _set_tags(repository, run, tags or {})
        input_dataset_count = _log_input_datasets(repository, run, input_datasets)
        token_payload = None
        if issue_token:
            token_row, raw_token = _issue_token_row(
                repository, project_id=run.project_id,
                experiment_id=run.experiment_id, job_id=run.job_id,
                attempt_id=run.attempt_id, run_id=run.id,
                scopes=('tracking:write', 'artifact:write'),
                created_by_user_id=actor.user_id, expires_seconds=token_expires_seconds,
            )
            token_payload = _token_to_response(token_row, raw_token)
        _create_outbox(
            repository, 'training.tracking.run.started', run.id, run.project_id, {
                'run_id': run.id, 'project_id': run.project_id,
                'experiment_id': run.experiment_id, 'job_id': run.job_id or '',
                'attempt_id': run.attempt_id or '', 'source': run.source,
                'framework': run.framework or '', 'params_created': params_created,
                'tags_changed': tags_created,
                'input_datasets_created': input_dataset_count,
            }, generation=generation,
        )
    return _run_to_response(run, token_payload=token_payload)


def _validate_token(raw_token: str, *, required_scope: str) -> object:
    """校验 SDK tracking token 并返回 grant 行。"""
    token = str(raw_token or '').strip()
    if token.startswith('Bearer '):
        token = token[7:].strip()
    if not token.startswith(TOKEN_PREFIX):
        raise Forbidden('tracking token 非法')
    row = _repo().first('TrackingTokenGrant', (
        DataFilter('token_hash', 'eq', _hash_token(token)),
        DataFilter('revoked_at', 'is_null', True),
        DataFilter('expires_at', 'gt', system_now()),
    ))
    if row is None:
        raise Forbidden('tracking token 不存在、已撤销或已过期')
    scopes = set(str(item) for item in _json_value(row.scopes_json, []))
    if required_scope not in scopes and 'tracking:admin' not in scopes:
        raise Forbidden('tracking token scope 不足')
    if not row.run_id:
        raise Forbidden('tracking token 未绑定 run')
    return row


def _batch_payload(
    *,
    params: Mapping[str, object],
    tags: Mapping[str, object],
    metrics: Iterable[Mapping[str, object]],
    input_datasets: Iterable[Mapping[str, object]],
    artifact_refs: Iterable[Mapping[str, object]],
    end_status: str | None,
) -> dict[str, object]:
    """构造用于幂等检测的批次 payload。"""
    return {
        'params': dict(params or {}),
        'tags': dict(tags or {}),
        'metrics': list(metrics or ()),
        'input_datasets': list(input_datasets or ()),
        'artifact_refs': list(artifact_refs or ()),
        'end_status': end_status or '',
    }


def _flush_run_rows(
    repository: TrackingRepository, run: object,
    *,
    batch_id: str,
    params: Mapping[str, object],
    tags: Mapping[str, object],
    metrics: Iterable[Mapping[str, object]],
    input_datasets: Iterable[Mapping[str, object]],
    artifact_refs: Iterable[Mapping[str, object]],
    end_status: str | None,
) -> tuple[dict[str, object], tuple[dict[str, object], ...]]:
    """在已完成授权后写入一个 tracking 批次。"""
    safe_batch_id = _bounded_str(batch_id, 'batch_id', max_length=160, allow_blank=False)
    payload = _batch_payload(
        params=params,
        tags=tags,
        metrics=metrics,
        input_datasets=input_datasets,
        artifact_refs=artifact_refs,
        end_status=end_status,
    )
    digest = _payload_hash(payload)
    existing = repository.first('TrackingIngestBatch', (
        DataFilter('run_id', 'eq', run.id), DataFilter('batch_id', 'eq', safe_batch_id),
    ))
    if existing is not None:
        if str(existing.payload_hash) != digest:
            raise Conflict('batch_id 已存在但 payload_hash 不一致')
        return {
            'run': _run_to_response(run),
            'batch_id': safe_batch_id,
            'idempotency_replay': True,
            'params_created': 0,
            'tags_changed': 0,
            'metrics_created': 0,
            'input_datasets_created': 0,
            'artifact_refs_created': 0,
        }, ()
    params_created, run = _log_params(repository, run, params or {})
    tags_changed, run = _set_tags(repository, run, tags or {})
    metric_rows = list(metrics or ())
    input_dataset_rows = list(input_datasets or ())
    artifact_ref_rows = list(artifact_refs or ())
    tdengine_rows: list[dict[str, object]] = []
    metrics_created = _log_metrics(
        repository, run, metric_rows, tdengine_rows=tdengine_rows,
    )
    input_datasets_created = _log_input_datasets(repository, run, input_dataset_rows)
    artifact_refs_created = _log_artifact_refs(repository, run, artifact_ref_rows)
    if end_status:
        run = repository.update(run, {
            'status': _validate_status(end_status), 'ended_at': system_now(),
        })
    repository.create('TrackingIngestBatch', {
        'run_id': run.id, 'project_id': run.project_id, 'batch_id': safe_batch_id,
        'payload_hash': digest, 'status': 'accepted',
    }, write_key=stable_key('tracking-batch', run.id, safe_batch_id))
    _create_outbox(
        repository, 'training.tracking.batch.ingested', run.id, run.project_id, {
            'run_id': run.id, 'project_id': run.project_id, 'batch_id': safe_batch_id,
            'params_created': params_created, 'tags_changed': tags_changed,
            'metrics_created': metrics_created,
            'input_datasets_created': input_datasets_created,
            'artifact_refs_created': artifact_refs_created, 'end_status': end_status or '',
        }, generation=safe_batch_id,
    )
    return {
        'run': _run_to_response(run),
        'batch_id': safe_batch_id,
        'idempotency_replay': False,
        'params_created': params_created,
        'tags_changed': tags_changed,
        'metrics_created': metrics_created,
        'input_datasets_created': input_datasets_created,
        'artifact_refs_created': artifact_refs_created,
    }, tuple(dict(row) for row in tdengine_rows)


def flush_run(
    actor: ActorContext,
    run_id: str,
    *,
    batch_id: str,
    params: Mapping[str, object] | None = None,
    tags: Mapping[str, object] | None = None,
    metrics: Iterable[Mapping[str, object]] = (),
    input_datasets: Iterable[Mapping[str, object]] = (),
    artifact_refs: Iterable[Mapping[str, object]] = (),
    end_status: str | None = None,
) -> dict[str, object]:
    """使用登录用户或 service actor 写入一个 tracking 批次。"""
    run = _get_run_row(str(run_id))
    _authorize_project(actor, run.project_id)
    with _data().transaction() as transaction_data:
        repository = _repo(transaction_data)
        run = _get_run_row(str(run_id), repository=repository)
        result, stream_rows = _flush_run_rows(
            repository, run, batch_id=batch_id, params=params or {}, tags=tags or {},
            metrics=metrics, input_datasets=input_datasets,
            artifact_refs=artifact_refs, end_status=end_status,
        )
    if stream_rows:
        _enqueue_raw_metric_stream(run, batch_id=batch_id, rows=stream_rows)
    if int(result.get('metrics_created') or 0) > 0 and run.job_id:
        try:
            from .job_telemetry_stream import publish_job_telemetry_update
            publish_job_telemetry_update(
                str(run.job_id),
                owner_user_id=int(run.created_by_user_id or 0),
                kind='run_metric',
            )
        except Exception:
            pass
    if int(result.get('metrics_created') or 0) > 0 and run.experiment_id:
        try:
            from .view_realtime_stream import publish_experiment_update
            publish_experiment_update(
                str(run.experiment_id),
                project_id=str(run.project_id or ''),
                kind='runs',
            )
        except Exception:
            pass
    return result


def ingest_batch_with_token(
    token: str,
    *,
    batch_id: str,
    run_id: str | None = None,
    params: Mapping[str, object] | None = None,
    tags: Mapping[str, object] | None = None,
    metrics: Iterable[Mapping[str, object]] = (),
    input_datasets: Iterable[Mapping[str, object]] = (),
    artifact_refs: Iterable[Mapping[str, object]] = (),
    end_status: str | None = None,
) -> dict[str, object]:
    """使用短期 tracking token 写入 SDK 批次。"""
    grant = _validate_token(token, required_scope='tracking:write')
    bound_run_id = _C.to_uuid_str(grant.run_id)
    if run_id and str(run_id) != bound_run_id:
        raise Forbidden('tracking token 与 run_id 不匹配')
    with _data().transaction() as transaction_data:
        repository = _repo(transaction_data)
        run = _get_run_row(bound_run_id, repository=repository)
        result, stream_rows = _flush_run_rows(
            repository, run, batch_id=batch_id, params=params or {}, tags=tags or {},
            metrics=metrics, input_datasets=input_datasets,
            artifact_refs=artifact_refs, end_status=end_status,
        )
    if stream_rows:
        _enqueue_raw_metric_stream(run, batch_id=batch_id, rows=stream_rows)
    if int(result.get('metrics_created') or 0) > 0 and run.job_id:
        try:
            from .job_telemetry_stream import publish_job_telemetry_update
            publish_job_telemetry_update(
                str(run.job_id),
                owner_user_id=int(run.created_by_user_id or 0),
                kind='run_metric',
            )
        except Exception:
            pass
    if int(result.get('metrics_created') or 0) > 0 and run.experiment_id:
        try:
            from .view_realtime_stream import publish_experiment_update
            publish_experiment_update(
                str(run.experiment_id),
                project_id=str(run.project_id or ''),
                kind='runs',
            )
        except Exception:
            pass
    return result


def prepare_artifact_upload_with_token(
    token: str,
    *,
    file_name: str,
    run_id: str | None = None,
    artifact_type: str = 'other',
    content_type: str = 'application/octet-stream',
    size_bytes: int = 0,
    logical_path: str = '',
    metadata: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """使用 SDK token 为当前 run 准备受控 artifact 预上传 URL。"""
    grant = _validate_token(token, required_scope='artifact:write')
    run = _run_from_grant(grant, run_id)
    if not run.job_id:
        raise ValidationError('当前 TrackingRun 未绑定训练任务，不能登记 artifact')
    safe_file_name = _safe_artifact_file_name(file_name)
    upload_size = _int_value(size_bytes, 'size_bytes', default=0, minimum=0)
    if upload_size > MAX_ARTIFACT_UPLOAD_BYTES:
        raise ValidationError(f'size_bytes 不能超过 {MAX_ARTIFACT_UPLOAD_BYTES}')
    max_size_bytes = upload_size or MAX_ARTIFACT_UPLOAD_BYTES
    object_key = _artifact_object_key(run, safe_file_name)
    upload_content_type = _content_type(content_type)
    artifact_kind = _artifact_type(artifact_type)
    _metadata_object(metadata)
    _bounded_str(logical_path or '', 'logical_path', max_length=500)
    from . import artifacts as artifact_service
    # 保持既有独立 Tracking 上传 API/URL 形态不变；持久化登记精确的
    # 直连 grant 准入，使任务删除绝不会把「过期」推断为「已接受的
    # 写入已完成」。
    from .job_deletion import reserve_external_write,begin_external_write,close_external_write
    _validate_token(token,required_scope="artifact:write")
    claim=reserve_external_write(_data(),job_id=str(run.job_id),project_id=str(run.project_id),object_key=object_key,kind="sdk_presign")
    begin_external_write(_data(),claim,job_id=str(run.job_id),project_id=str(run.project_id))
    presigned = artifact_service._artifact_storage().presigned_put(
        object_key,
        expires_seconds=900,
        content_type=upload_content_type,
        max_size_bytes=max(1, max_size_bytes),
    )
    with _data().transaction() as transaction_data:
        close_external_write(transaction_data,claim,job_id=str(run.job_id),project_id=str(run.project_id),issued=True)
    upload = _presigned_put_to_response(presigned)
    if not upload.get('max_size_bytes'):
        upload['max_size_bytes'] = max_size_bytes
    return {
        'run_id': _C.to_uuid_str(run.id),
        'project_id': _C.to_uuid_str(run.project_id),
        'job_id': _C.to_uuid_str(run.job_id),
        'object_key': object_key,
        'file_name': safe_file_name,
        'artifact_type': artifact_kind,
        'content_type': upload_content_type,
        'logical_path': str(logical_path or ''),
        **upload,
    }


def complete_artifact_upload_with_token(
    token: str,
    *,
    object_key: str,
    artifact_type: str,
    run_id: str | None = None,
    name: str = '',
    size_bytes: int = 0,
    sha256: str = '',
    content_type: str = 'application/octet-stream',
    logical_path: str = '',
    metadata: Mapping[str, object] | None = None,
    checkpoint: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """使用 SDK token 完成 artifact 元数据登记并绑定 TrackingRun。"""
    grant = _validate_token(token, required_scope='artifact:write')
    run = _run_from_grant(grant, run_id)
    if not run.job_id:
        raise ValidationError('当前 TrackingRun 未绑定训练任务，不能登记 artifact')
    safe_key = _validate_artifact_object_key_for_run(run, object_key)
    artifact_kind = _artifact_type(artifact_type)
    upload_size = _int_value(size_bytes, 'size_bytes', default=0, minimum=0)
    if upload_size > MAX_ARTIFACT_UPLOAD_BYTES:
        raise ValidationError(f'size_bytes 不能超过 {MAX_ARTIFACT_UPLOAD_BYTES}')
    logical = _bounded_str(logical_path or safe_key, 'logical_path', max_length=500)
    metadata_payload = _metadata_object(metadata)
    metadata_payload.setdefault('run_id', _C.to_uuid_str(run.id))
    metadata_payload.setdefault('tracking_source', 'sdk')
    artifact_name = _bounded_str(
        name or _safe_artifact_file_name(safe_key),
        'name',
        max_length=200,
        allow_blank=False,
    )
    from . import artifacts as artifact_service
    artifact = artifact_service.register_artifact(
        _tracking_actor_from_grant(grant),
        _C.to_uuid_str(run.job_id),
        artifact_type=artifact_kind,
        name=artifact_name,
        object_key=safe_key,
        size_bytes=upload_size,
        sha256=str(sha256 or ''),
        content_type=_content_type(content_type),
        source='sdk',
        metadata=metadata_payload,
        checkpoint=_checkpoint_object(checkpoint),
        created_by_plugin='training-core-sdk',
    )
    with _data().transaction() as transaction_data:
        repository = _repo(transaction_data)
        run = _get_run_row(run.id, repository=repository)
        refs_created = _log_artifact_refs(repository, run, [{
            'artifact_id': artifact['id'], 'kind': artifact_kind,
            'logical_path': logical, 'metadata': metadata_payload,
        }])
        _create_outbox(
            repository, 'training.tracking.artifact.uploaded', run.id, run.project_id, {
                'run_id': run.id, 'project_id': run.project_id, 'job_id': run.job_id,
                'artifact_id': str(artifact['id']), 'artifact_type': artifact_kind,
                'object_key': safe_key,
            }, generation=artifact['id'],
        )
    return {
        'run': _run_to_response(run),
        'artifact': artifact,
        'artifact_refs_created': refs_created,
    }


def end_run(actor: ActorContext, run_id: str, *, status: str = 'finished') -> dict[str, object]:
    """结束 TrackingRun。"""
    run = _get_run_row(str(run_id))
    _authorize_project(actor, run.project_id)
    target_status = _validate_status(status, default='finished')
    if target_status == 'running':
        raise ValidationError('结束 run 时 status 不能是 running')
    if run.status == target_status and run.ended_at:
        return _run_to_response(run, replay=True)
    with _data().transaction() as transaction_data:
        repository = _repo(transaction_data)
        run = _get_run_row(str(run_id), repository=repository)
        run = repository.update(run, {'status': target_status, 'ended_at': system_now()})
        _create_outbox(
            repository, 'training.tracking.run.ended', run.id, run.project_id, {
                'run_id': run.id, 'project_id': run.project_id, 'status': target_status,
            }, generation=target_status,
        )
    return _run_to_response(run)


@caller_required('training-runner-docker', 'training-runner-venv')
def api_start_run_for_job(
    job_id: str,
    *,
    attempt_no: int | None = None,
    runner_exec_handle: str = '',
    runner_kind: str = '',
    framework: str = '',
    name: str = '',
    issue_token: bool = True,
    project_id: str = '',
    node_uuid: str = '',
    attempt_generation: int | None = None,
) -> dict[str, object]:
    """Runner 专用 plugin_api：创建 attempt 并启动绑定 run。"""
    caller = _current_caller_plugin_id()
    actor = ActorContext(user_id=0, service_caller_plugin_id=caller)
    kind = _RUNNER_KIND_BY_PLUGIN[caller]
    if runner_kind and runner_kind != kind:
        raise Forbidden('runner_kind 与可信调用插件不匹配')
    job = JobQueryRepository(_data()).get(str(job_id))
    if job is None:
        raise NotFound('训练任务不存在')
    _authorize_project(actor, job.project_id)
    explicit = bool(project_id or node_uuid or attempt_generation is not None)
    binding = None
    with _data().transaction() as transaction_data:
        current = _locked_job(transaction_data, job, dispatch_source='tracking-attempt')
        gang = kind == 'docker' and len(current.node_constraint_json.get('node_uuids', ())) > 1
        current_formal = bool(_FORMAL_DISPATCH_HANDLE.fullmatch(current.runner_exec_handle or ''))
        supplied_formal = bool(_FORMAL_DISPATCH_HANDLE.fullmatch(runner_exec_handle))
        repository = _repo(transaction_data)
        if explicit or (not gang and (current_formal or supplied_formal)):
            if explicit and not (project_id and node_uuid and runner_exec_handle and attempt_generation is not None):
                raise ValidationError('Runner 派发身份字段必须完整提供')
            if gang or len(current.assigned_node_uuids) != 1:
                raise Conflict('Runner 派发与单节点执行绑定不匹配')
            handle = runner_exec_handle or current.runner_exec_handle
            project = project_id or str(current.project_id)
            node = node_uuid or current.assigned_node_uuids[0]
            verified = _verify_current_runner(
                transaction_data, current, handle=handle, node_uuid=node,
                runner_kind=kind, project_id=project, generation=attempt_generation,
            )
            exact = _exact_attempt(repository, current, handle)
            if exact is None and (verified is None or attempt_no is not None):
                raise Conflict('缺少可证明的 Runner 执行尝试绑定')
            row, created = _ensure_attempt_row(
                repository, current, attempt_no=attempt_no, runner_exec_handle=handle,
                runner_kind=kind, assigned_node_uuids=(node,),
                assigned_gpu_alloc_ids=current.assigned_gpu_alloc_ids, state='running',
            )
            binding = _RunnerAttemptBinding(project, handle, node, kind, verified)
        else:
            row, created = _ensure_attempt_row(
                repository, current, attempt_no=attempt_no,
                runner_exec_handle=runner_exec_handle, runner_kind=kind, state='running',
            )
        attempt = _ensure_attempt_response(row, created)
    run = start_run(
        actor,
        str(attempt['project_id']),
        str(attempt['experiment_id']),
        job_id=str(job_id),
        attempt_id=str(attempt['id']),
        source='runner',
        framework=framework,
        name=name,
        issue_token=issue_token,
        _runner_binding=binding,
    )
    run['attempt'] = attempt
    return run


@caller_required('training-scheduler')
def api_update_attempt_lifecycle(job_id: str, **kwargs: object) -> dict[str, object]:
    """Scheduler 专用 plugin_api：回写 TrainingJobAttempt 生命周期。"""
    actor = ActorContext(user_id=0, service_caller_plugin_id='training-scheduler')
    return update_attempt_lifecycle(actor, str(job_id), **dict(kwargs))


@actor_required()
def api_start_run(actor: ActorContext, project_id: str, experiment_id: str, **kwargs: object) -> dict[str, object]:
    """用户态 plugin_api：启动 TrackingRun。"""
    return start_run(actor, str(project_id), str(experiment_id), **dict(kwargs))


@actor_required()
def api_flush_run(actor: ActorContext, run_id: str, **kwargs: object) -> dict[str, object]:
    """用户态 plugin_api：写入 TrackingRun 批次。"""
    return flush_run(actor, str(run_id), **dict(kwargs))


@actor_required()
def api_issue_tracking_token(actor: ActorContext, run_id: str, **kwargs: object) -> dict[str, object]:
    """用户态 plugin_api：签发 TrackingRun token。"""
    return issue_tracking_token(actor, str(run_id), **dict(kwargs))


def api_ingest_batch_with_token(token: str, **kwargs: object) -> dict[str, object]:
    """SDK token plugin_api：写入 TrackingRun 批次。"""
    return ingest_batch_with_token(str(token), **dict(kwargs))


# 读取侧：Run 详情、指标序列与 SDK 接入指南

MAX_METRIC_SERIES_POINTS = 2000
MAX_METRIC_NAMES_RETURN = 200


def _param_to_response(row: object) -> dict[str, object]:
    """序列化 TrackingParam 行为前端响应。"""
    return {
        'key': str(row.key or ''),
        'value': str(row.value_text or ''),
        'value_type': str(row.value_type or 'str'),
        'source': str(row.source or 'sdk'),
    }


def _tag_to_response(row: object) -> dict[str, object]:
    """序列化 TrackingTag 行为前端响应。"""
    return {
        'key': str(row.key or ''),
        'value': str(row.value_text or ''),
    }


def _input_dataset_to_response(row: object) -> dict[str, object]:
    """序列化 TrackingInputDataset 行为前端响应。"""
    return {
        'dataset_version_id': _C.to_uuid_str(row.dataset_version_id),
        'role': str(row.role or 'train'),
        'schema_hash': str(row.schema_hash or ''),
        'slice_ref': str(row.slice_ref or ''),
    }


def _artifact_ref_to_response(row: object, artifact_lookup: Mapping[object, object] | None = None) -> dict[str, object]:
    """序列化 TrackingArtifactRef 行为前端响应，合并 TrainingArtifact 元数据。"""
    artifact_id = row.artifact_id
    meta: dict[str, object] = {}
    if artifact_lookup is not None and artifact_id in artifact_lookup:
        art = artifact_lookup[artifact_id]
        meta = {
            'name': str(art.name or ''),
            'object_key': str(art.object_key or ''),
            'size_bytes': int(art.size_bytes or 0),
            'sha256': str(art.sha256 or ''),
            'content_type': str(art.content_type or ''),
            'artifact_type': str(art.artifact_type or 'other'),
            'created_at': art.created_at.isoformat() if art.created_at else None,
        }
    return {
        'artifact_id': _C.to_uuid_str(artifact_id),
        'kind': str(row.kind or 'artifact'),
        'logical_path': str(row.logical_path or ''),
        'metadata': _json_value(row.metadata_json, {}),
        'artifact': meta,
    }


def _attempt_to_response(row: object) -> dict[str, object]:
    """序列化 TrainingJobAttempt 行为前端响应，包含完整生命周期字段。"""
    import json as _json
    assigned_nodes = row.assigned_node_uuids_json
    if isinstance(assigned_nodes, str):
        try:
            assigned_nodes = _json.loads(assigned_nodes)
        except (ValueError, TypeError):
            assigned_nodes = []
    assigned_gpus = row.assigned_gpu_alloc_ids_json
    if isinstance(assigned_gpus, str):
        try:
            assigned_gpus = _json.loads(assigned_gpus)
        except (ValueError, TypeError):
            assigned_gpus = []
    return {
        'id': _C.to_uuid_str(row.id),
        'attempt_no': int(row.attempt_no or 1),
        'runner_kind': str(row.runner_kind or ''),
        'state': str(row.state or ''),
        'runner_exec_handle': str(row.runner_exec_handle or ''),
        'runner_resource_id': str(row.runner_resource_id or ''),
        'started_at': row.started_at.isoformat() if row.started_at else None,
        'finished_at': row.finished_at.isoformat() if row.finished_at else None,
        'exit_code': row.exit_code,
        'failure_type': str(row.failure_type or ''),
        'failure_reason': str(row.failure_reason or ''),
        'assigned_node_uuids': list(assigned_nodes or []),
        'assigned_gpu_alloc_ids': list(assigned_gpus or []),
        'idempotency_key': str(row.idempotency_key or ''),
    }


_RUNNER_KIND_BY_PLUGIN = {
    'training-runner-docker': 'docker',
    'training-runner-venv': 'venv',
}


def _runner_identity(value: object, field_name: str, *, maximum: int = 200) -> str:
    """校验并返回非空的 runner 身份字符串（截断到 maximum）。"""
    return _bounded_str(
        value, field_name, max_length=maximum, allow_blank=False,
    )


@caller_required('training-runner-docker', 'training-runner-venv')
def api_register_runner_execution(
    *,
    job_id: str,
    exec_handle_id: str,
    resource_id: str,
    node_uuid: str,
    runner_kind: str,
    started_at_ts: object | None = None,
    project_id: str = '',
    attempt_generation: int | None = None,
) -> dict[str, object]:
    """持久登记实际容器/进程身份，供 Redis 全失后受控恢复。"""

    caller = _current_caller_plugin_id()
    expected_kind = _RUNNER_KIND_BY_PLUGIN[caller]
    normalized_kind = _runner_identity(runner_kind, 'runner_kind', maximum=20)
    if normalized_kind != expected_kind:
        raise Forbidden('runner_kind 与可信调用插件不匹配')
    normalized_job_id = _runner_identity(job_id, 'job_id', maximum=64)
    normalized_handle = _runner_identity(
        exec_handle_id, 'exec_handle_id', maximum=200,
    )
    normalized_resource = _runner_identity(
        resource_id, 'resource_id', maximum=200,
    )
    normalized_node = _runner_identity(node_uuid, 'node_uuid', maximum=128)
    job = JobQueryRepository(_data()).get(normalized_job_id)
    if job is None:
        raise NotFound('训练任务不存在')
    if (expected_kind == 'docker' and normalized_handle != job.runner_exec_handle
            and len(job.node_constraint_json.get('node_uuids', ())) > 1):
        from .gang_executions import register
        return register(_data(), job, handle=normalized_handle, resource_id=normalized_resource, node_uuid=normalized_node)
    actor = ActorContext(user_id=0, service_caller_plugin_id=caller)
    _authorize_project(actor, job.project_id)
    if attempt_generation is not None and not project_id:
        raise ValidationError('Runner 派发身份字段必须完整提供')
    with _data().transaction() as transaction_data:
        current = _locked_job(transaction_data, job, dispatch_source='tracking-attempt-lifecycle')
        verified = _verify_current_runner(
            transaction_data, current, handle=normalized_handle, node_uuid=normalized_node,
            runner_kind=normalized_kind, project_id=project_id or str(current.project_id),
            generation=attempt_generation,
        )
        exact = _exact_attempt(_repo(transaction_data), current, normalized_handle)
        if exact is None and _FORMAL_DISPATCH_HANDLE.fullmatch(normalized_handle) and verified is None:
            raise Conflict('缺少 Runner 派发世代证明')
        result = _update_attempt_lifecycle_locked(
            transaction_data, current, attempt_id=str(exact.id) if exact is not None else None,
            state='running',
            runner_exec_handle=normalized_handle,
            runner_resource_id=normalized_resource,
            runner_kind=normalized_kind,
            started_at_ts=started_at_ts,
            assigned_node_uuids=(normalized_node,),
            assigned_gpu_alloc_ids=current.assigned_gpu_alloc_ids,
        )
        if (
            result.get('runner_exec_handle') != normalized_handle
            or result.get('runner_resource_id') != normalized_resource
            or result.get('runner_kind') != normalized_kind
            or result.get('assigned_node_uuids') != [normalized_node]
        ):
            raise Conflict('Runner execution 持久化结果不一致')
    return result


@caller_required('training-runner-docker', 'training-runner-venv')
def api_get_runner_execution(
    *, job_id: str, exec_handle_id: str,
) -> dict[str, object] | None:
    """读取调用 Runner 自身的单个持久执行事实，用于登记结果确认。"""

    caller = _current_caller_plugin_id()
    runner_kind = _RUNNER_KIND_BY_PLUGIN[caller]
    normalized_job_id = _runner_identity(job_id, 'job_id', maximum=64)
    normalized_handle = _runner_identity(
        exec_handle_id, 'exec_handle_id', maximum=200,
    )
    row = _repo().first(
        'TrainingJobAttempt',
        (
            DataFilter('job_id', 'eq', normalized_job_id),
            DataFilter('runner_exec_handle', 'eq', normalized_handle),
            DataFilter('runner_kind', 'eq', runner_kind),
            DataFilter('state', 'eq', 'running'),
        ),
        ordering=(DataSort('attempt_no', 'desc'), DataSort('id', 'desc')),
    )
    if row is None:
        if runner_kind == 'docker':
            job = JobQueryRepository(_data()).get(normalized_job_id)
            if job is not None and len(job.node_constraint_json.get('node_uuids', ())) > 1:
                from .gang_executions import get
                return get(_data(), job_id=normalized_job_id, handle=normalized_handle)
        return None
    job = JobQueryRepository(_data()).get(normalized_job_id)
    return _runner_execution_payload(row, job, caller=caller, runner_kind=runner_kind)


def _runner_execution_payload(row, job, *, caller: str, runner_kind: str):
    """构造 runner 活动执行索引条目；执行句柄/节点/状态与任务不一致时返回 None。"""
    resource_id = str(row.runner_resource_id or '').strip()
    exec_handle_id = str(row.runner_exec_handle or '').strip()
    node_ids = tuple(str(item) for item in (row.assigned_node_uuids_json or ()))
    if (
        not resource_id
        or not exec_handle_id
        or len(node_ids) != 1
        or job is None
        or job.state not in {'dispatching', 'running'}
        or job.runner_kind != runner_kind
        or job.runner_exec_handle != exec_handle_id
        or tuple(job.assigned_node_uuids) != node_ids
    ):
        return None
    return {
        'job_id': str(job.id),
        'project_id': str(job.project_id),
        'exec_handle_id': exec_handle_id,
        'resource_id': resource_id,
        'node_uuid': node_ids[0],
        'runner_kind': runner_kind,
        'runner_plugin_id': caller,
        **({'collect_artifacts': True} if job.repro_bundle.get('artifact_outputs') else {}),
        'started_at_ms': int(row.started_at.timestamp() * 1000) if row.started_at else 0,
        'actor_context': {
            'user_id': int(job.submitted_by_user_id),
            'service_caller_plugin_id': caller,
        },
    }


@caller_required('training-runner-docker', 'training-runner-venv')
def api_list_active_runner_executions(
    *, page: int = 1, page_size: int = 500, gang: bool = False,
    include_terminal_receipt: bool = False,
) -> dict[str, object]:
    """仅向调用 runner 返回自身 kind 的持久化活动执行索引。"""

    if type(page) is not int or page < 1:
        raise ValidationError('page 必须为正整数')
    if type(page_size) is not int or not 1 <= page_size <= 500:
        raise ValidationError('page_size 必须在 1 到 500 之间')
    caller = _current_caller_plugin_id()
    runner_kind = _RUNNER_KIND_BY_PLUGIN[caller]
    if type(gang) is not bool or type(include_terminal_receipt) is not bool:
        raise ValidationError('活动执行索引参数无效')
    if include_terminal_receipt and (runner_kind != "venv" or gang):
        raise Forbidden("终态证明仅适用于单节点Venv执行")
    if gang:
        if runner_kind != 'docker':
            raise Forbidden('当前 Runner 不支持分布式任务')
        from .gang_executions import list_active
        return list_active(_data(), page=page, page_size=page_size)
    if page == 1:
        active = _data().repository('TrainingJob').list(DataQuery(
            filters=(DataFilter('state', 'in', ('allocating', 'dispatching', 'running')),),
            select=('id',), page_size=1,
        ))
        if type(active.total) is int and active.total == 0 and not active.records:
            return {'items': [], 'total': 0, 'next_page': None}
    rows, total = _repo().page(
        'TrainingJobAttempt',
        (
            DataFilter('runner_kind', 'eq', runner_kind),
            DataFilter('state', 'eq', 'running'),
        ),
        ordering=(DataSort('started_at'), DataSort('id')),
        page=page,
        page_size=page_size,
    )
    results: list[dict[str, object]] = []
    jobs = JobQueryRepository(_data()).get_many(tuple(str(row.job_id) for row in rows))
    for row in rows:
        job = jobs.get(str(row.job_id))
        payload = _runner_execution_payload(
            row, job, caller=caller, runner_kind=runner_kind,
        )
        if payload is not None:
            if include_terminal_receipt:
                from .reliable_exit import recover_terminal_receipt
                proof = recover_terminal_receipt(_data(), job)
                if proof is not None:
                    payload["reliable_terminal_receipt"] = proof
            results.append(payload)
    return {
        'items': results,
        'total': total,
        'next_page': page + 1 if page * page_size < total else None,
    }


def _runner_job_projection(run: object):
    """Resolve legacy job-level facts only for one proven runner execution."""
    if run.source != 'runner' or not run.job_id:
        return None
    data = _data()
    job = JobQueryRepository(data).get(run.job_id)
    if (job is None or str(job.project_id) != str(run.project_id)
            or str(job.experiment_id) != str(run.experiment_id)):
        return None
    repo = _repo()
    attempts, count = repo.page(
        'TrainingJobAttempt', (DataFilter('job_id', 'eq', run.job_id),), page_size=2,
    )
    if run.attempt_id:
        if count != 1 or len(attempts) != 1:
            return None
        attempt = attempts[0]
        if (str(attempt.id) != str(run.attempt_id)
                or str(attempt.project_id) != str(run.project_id)
                or str(attempt.experiment_id) != str(run.experiment_id)):
            return None
    elif count != 0 or attempts:
        return None
    runs = [candidate for candidate in repo.all(
        'TrackingRun', (DataFilter('job_id', 'eq', run.job_id),),
    ) if candidate.source == 'runner']
    if len(runs) != 1 or str(runs[0].id) != str(run.id):
        return None
    return job


def _legacy_runner_metric_points(run: object, job: object, *, name: str | None = None):
    """分页遍历旧 TrainingJobMetric 镜像，产出合法指标点，分页不完整时拒绝返回。"""
    filters = [DataFilter('job_id', 'eq', job.id)]
    if name:
        filters.append(DataFilter('name', 'eq', name))
    repository = _data().repository('TrainingJobMetric')
    page_number = 1
    count = 0
    while True:
        page = repository.list(DataQuery(
            filters=tuple(filters),
            ordering=(DataSort('recorded_at'), DataSort('id')),
            page=page_number, page_size=500,
            select=('name', 'step', 'value', 'recorded_at'),
        ))
        if page_number == 1:
            expected = page.total
        if page.total != expected or len(page.records) != min(500, expected - count):
            raise ValueError('TrainingJobMetric 查询结果不完整')
        for row in page.records:
            fields = row.fields
            try:
                value = Decimal(str(fields['value']))
                step = int(fields['step'])
            except (KeyError, ValueError, TypeError, InvalidOperation):
                continue
            if not value.is_finite() or step < 0 or not fields.get('name'):
                continue
            yield {'name': str(fields['name']), 'rank': 0, 'source': 'runner',
                   'step': step, 'value': value, 'wall_time': fields.get('recorded_at')}
        count += len(page.records)
        if count >= page.total:
            return
        if not page.records:
            raise ValueError('TrainingJobMetric 查询结果不完整')
        page_number += 1


def _run_metric_points(run: object, actor: ActorContext, *, name=None, rank=None, source=None,
                       projected_job=None) -> list[dict[str, object]]:
    """Read native samples, then fill only missing unambiguous runner points."""
    filters = [DataFilter('run_id', 'eq', run.id),
               DataFilter('project_id', 'eq', run.project_id)]
    if name:
        filters.append(DataFilter('name', 'eq', str(name)))
    if rank is not None:
        filters.append(DataFilter('rank', 'eq', int(rank)))
    if source and projected_job is None:
        filters.append(DataFilter('source', 'eq', str(source)))
    points = {}
    for row in _repo().all('TrackingMetricSample', tuple(filters),
                           ordering=(DataSort('name'), DataSort('rank'), DataSort('source'),
                                     DataSort('step'), DataSort('id'))):
        if str(row.experiment_id) != str(run.experiment_id):
            continue
        key = (str(row.name), int(row.rank or 0), str(row.source or 'sdk'), int(row.step or 0))
        points[key] = {'name': key[0], 'rank': key[1], 'source': key[2], 'step': key[3],
                       'value': row.value_decimal, 'wall_time': row.wall_time}
    for point in _query_tdengine_metric_points(
        run, actor, name=name, rank=rank, source=source if projected_job is None else None,
    ):
        key = (str(point['name']), int(point['rank']), str(point['source']), int(point['step']))
        points[key] = point
    if projected_job is not None and rank in (None, 0) and source in (None, 'runner'):
        existing = {(n, r, step) for n, r, _, step in points}
        legacy_points = list(_legacy_runner_metric_points(run, projected_job, name=name))
        for point in legacy_points if _runner_job_projection(run) is not None else ():
            key = (point['name'], point['rank'], point['source'], point['step'])
            if (key[0], key[1], key[3]) not in existing:
                points[key] = point
    return [point for point in points.values()
            if (not name or point['name'] == name)
            and (rank is None or point['rank'] == rank)
            and (not source or point['source'] == source)]


def _dataset_version_payload(run: object, dataset_version_id: str) -> dict[str, object]:
    """解析 run 引用的数据版本元数据；版本或数据集缺失时返回空字典。"""
    if not dataset_version_id:
        return {}
    version = DatasetVersionReadRepository(_data()).get_for_project(run.project_id, dataset_version_id)
    if version is None:
        return {}
    dataset = DatasetRepository(_data()).get('Dataset', version.dataset_id)
    if dataset is None or str(dataset.project_id) != str(run.project_id):
        return {}
    return {'dataset_id': version.dataset_id, 'dataset_name': dataset.name,
            'version': version.version}


def _job_artifact_response(artifact: object) -> dict[str, object]:
    """把任务 artifact 序列化为 API 响应字典（source 标记为 job）。"""
    return {
        'artifact_id': _C.to_uuid_str(artifact.id), 'kind': str(artifact.artifact_type or 'other'),
        'logical_path': '', 'metadata': {}, 'source': 'job',
        'artifact': {'name': str(artifact.name or ''), 'size_bytes': int(artifact.size_bytes or 0),
                     'sha256': str(artifact.sha256 or ''), 'content_type': str(artifact.content_type or ''),
                     'artifact_type': str(artifact.artifact_type or 'other'),
                     'created_at': artifact.created_at.isoformat() if artifact.created_at else None},
    }


def get_run_detail(actor: ActorContext, run_id: str) -> dict[str, object]:
    """读取 TrackingRun 详情，包含参数、标签、指标摘要、产物引用、输入数据集和 attempt。"""
    run = _get_run_row(str(run_id))
    _authorize_project(actor, run.project_id)
    run_payload = _reconcile_run_payloads([run])[0]
    repository = _repo()
    run_filter = (DataFilter('run_id', 'eq', run.id),
                  DataFilter('project_id', 'eq', run.project_id))
    projected_job = _runner_job_projection(run)
    params = repository.all(
        'TrackingParam', run_filter, ordering=(DataSort('key'), DataSort('id')),
    )
    tags = repository.all(
        'TrackingTag', run_filter, ordering=(DataSort('key'), DataSort('id')),
    )
    input_datasets = repository.all(
        'TrackingInputDataset', run_filter,
        ordering=(DataSort('role'), DataSort('created_at'), DataSort('id')),
    )
    artifact_refs = repository.all(
        'TrackingArtifactRef', run_filter,
        ordering=(DataSort('created_at', 'desc'), DataSort('id', 'desc')),
    )
    params = [row for row in params if str(row.experiment_id) == str(run.experiment_id)]
    tags = [row for row in tags if str(row.experiment_id) == str(run.experiment_id)]
    input_datasets = [row for row in input_datasets if str(row.experiment_id) == str(run.experiment_id)]
    artifact_refs = [row for row in artifact_refs if str(row.experiment_id) == str(run.experiment_id)]
    artifact_lookup: dict[object, object] = {}
    if artifact_refs:
        artifact_ids = tuple(ref.artifact_id for ref in artifact_refs if ref.artifact_id)
        for art in ArtifactRepository(_data()).artifacts_by_ids(artifact_ids):
            if str(art.project_id) == str(run.project_id) and str(art.experiment_id) == str(run.experiment_id):
                artifact_lookup[art.id] = art
    artifacts = [_artifact_ref_to_response(item, artifact_lookup) for item in artifact_refs
                 if item.artifact_id in artifact_lookup]
    inputs = []
    for item in input_datasets:
        metadata = _dataset_version_payload(run, item.dataset_version_id)
        if metadata:
            inputs.append({**_input_dataset_to_response(item), **metadata})
    if projected_job is not None:
        native_artifacts, native_inputs = list(artifacts), list(inputs)
        known_artifacts = {item['artifact_id'] for item in artifacts}
        for artifact in ArtifactRepository(_data()).artifacts_for_job(projected_job.id):
            if (str(artifact.project_id) == str(run.project_id)
                    and str(artifact.experiment_id) == str(run.experiment_id)
                    and str(artifact.job_id) == str(projected_job.id)
                    and artifact.source == 'runner' and not artifact.deleted
                    and _C.to_uuid_str(artifact.id) not in known_artifacts):
                artifacts.append(_job_artifact_response(artifact))
        known_datasets = {item['dataset_version_id'] for item in inputs}
        for version_id in projected_job.dataset_version_ids:
            version_id = _C.to_uuid_str(version_id)
            if version_id in known_datasets:
                continue
            metadata = _dataset_version_payload(run, version_id)
            if metadata:
                inputs.append({'dataset_version_id': version_id, 'role': 'input',
                               'schema_hash': '', 'slice_ref': '', 'source': 'job', **metadata})
                known_datasets.add(version_id)
        if _runner_job_projection(run) is None:
            artifacts, inputs = native_artifacts, native_inputs
            projected_job = None
    # 指标摘要：每个 (name, rank) 取最新值、样本数、step 范围
    metric_summary: list[dict[str, object]] = []
    metric_rows = _run_metric_points(run, actor, projected_job=projected_job)
    summary_index: dict[tuple[str, int], dict[str, object]] = {}
    for sample in sorted(metric_rows, key=lambda p: (str(p['name']), int(p['rank']), int(p['step']), str(p['source']))):
        key = (str(sample['name']), int(sample['rank']))
        step_value = int(sample['step'])
        bucket = summary_index.setdefault(key, {
            'name': key[0], 'rank': key[1], 'sample_count': 0,
            'min_step': step_value, 'max_step': step_value,
            'last_step': step_value, 'last_value': sample['value'],
            'source': str(sample['source']),
        })
        bucket['sample_count'] += 1
        bucket['min_step'] = min(bucket['min_step'], step_value)
        bucket['max_step'] = max(bucket['max_step'], step_value)
        bucket['last_step'] = step_value
        bucket['last_value'] = sample['value']
        bucket['source'] = str(sample['source'])
    for bucket in summary_index.values():
        bucket['last_value'] = _decimal_to_str(bucket['last_value'])
        metric_summary.append(bucket)
    metric_summary.sort(key=lambda item: (str(item['name']), int(item['rank'])))
    attempt_payload: dict[str, object] | None = None
    attempt_id = run.attempt_id
    if attempt_id:
        attempt_row = repository.get('TrainingJobAttempt', attempt_id)
        if (attempt_row is not None and str(attempt_row.project_id) == str(run.project_id)
                and str(attempt_row.job_id) == str(run.job_id)
                and str(attempt_row.experiment_id) == str(run.experiment_id)):
            attempt_payload = _attempt_to_response(attempt_row)
    job_payload: dict[str, object] | None = None
    job_id = run.job_id
    if job_id:
        job_row = JobQueryRepository(_data()).get(job_id)
        if (job_row is not None and str(job_row.project_id) == str(run.project_id)
                and str(job_row.experiment_id) == str(run.experiment_id)):
            job_payload = {
                'id': _C.to_uuid_str(job_row.id),
                'name': str(job_row.name or ''),
                'state': str(job_row.state or ''),
            }
            if run_payload.get('status') == 'running' and str(job_row.project_id) == str(run.project_id):
                reconciled = _JOB_TERMINAL_TO_RUN_STATUS.get(str(job_row.state or ''))
                if reconciled:
                    run_payload['status'] = reconciled
                    if not run_payload.get('ended_at') and job_row.finished_at is not None:
                        run_payload['ended_at'] = job_row.finished_at.isoformat()
    return {
        **run_payload,
        'params': [_param_to_response(item) for item in params],
        'tags': [_tag_to_response(item) for item in tags],
        'metrics_summary': metric_summary,
        'artifact_refs': artifacts,
        'input_datasets': inputs,
        'attempt': attempt_payload,
        'job': job_payload,
    }


def _metric_wall_time_to_iso(value: object) -> str | None:
    """将指标时间值规范化为 API 响应使用的 ISO 字符串。"""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str) and value:
        return value
    return None


def _query_tdengine_metric_points(
    run: object,
    actor: ActorContext,
    *,
    name: str | None = None,
    rank: int | None = None,
    source: str | None = None,
) -> list[dict[str, object]]:
    """经通用 Telemetry Port 读取当前 run 的高频原始指标。

    TDengine 不可用或尚未完成异步双写时返回空列表，由 PostgreSQL 历史样本
    兜底；调用方以 TDengine 同键点覆盖 PostgreSQL，确保新旧数据连续。
    """
    plugin = _get_plugin()
    if plugin is None:
        return []
    try:
        from src.plugin_sdk.telemetry import TelemetryFilter, TelemetryTimeRange

        created_at = run.created_at
        start_timestamp = int(created_at.timestamp()) if isinstance(created_at, datetime) else 0
        filters = [
            TelemetryFilter('stream', 'eq', 'metrics'),
            TelemetryFilter('entity_id', 'eq', _C.to_uuid_str(run.id)),
        ]
        if name:
            filters.append(TelemetryFilter('metric_name', 'eq', str(name)))
        if rank is not None:
            filters.append(TelemetryFilter('partition', 'eq', int(rank)))
        if source:
            filters.append(TelemetryFilter('source', 'eq', str(source)))
        rows = plugin.host_query_telemetry(
            actor,
            'st_plugin_metric',
            filters=tuple(filters),
            time_range=TelemetryTimeRange(
                start_ts=max(0, start_timestamp),
                end_ts=int(system_now().timestamp()) + 1,
            ),
        )
    except Exception:
        return []

    points: list[dict[str, object]] = []
    for row in tuple(rows or ()):
        values = dict(row.values)
        try:
            metric_name = str(values['metric_name']).strip()
            metric_source = str(values.get('source') or 'sdk').strip() or 'sdk'
            metric_rank = int(values.get('partition') or 0)
            metric_step = int(values['sequence'])
            metric_value = Decimal(str(values['numeric_value']))
            timestamp_ms = int(row.ts or 0)
        except (InvalidOperation, KeyError, TypeError, ValueError):
            continue
        if not metric_name or metric_rank < 0 or metric_step < 0:
            continue
        wall_time = datetime.fromtimestamp(timestamp_ms / 1000, tz=datetime_timezone.utc).isoformat() if timestamp_ms > 0 else None
        points.append({
            'name': metric_name,
            'rank': metric_rank,
            'source': metric_source,
            'step': metric_step,
            'value': metric_value,
            'wall_time': wall_time,
        })
    return points


def get_run_metrics(
    actor: ActorContext,
    run_id: str,
    *,
    name: str | None = None,
    rank: int | None = None,
    source: str | None = None,
    max_points: int = MAX_METRIC_SERIES_POINTS,
) -> dict[str, object]:
    """读取 TrackingRun 的指标序列，支持按 name/rank/source 过滤并降采样。"""
    run = _get_run_row(str(run_id))
    _authorize_project(actor, run.project_id)
    points_limit = max(1, min(int(max_points or MAX_METRIC_SERIES_POINTS), MAX_METRIC_SERIES_POINTS))
    points = _run_metric_points(run, actor, name=name, rank=rank, source=source,
                               projected_job=_runner_job_projection(run))

    # 按 (name, rank, source) 分组聚合，每组按等步长降采样到 points_limit 个点。
    grouped: dict[tuple[str, int, str], list[dict[str, object]]] = {}
    for point in points:
        group_key = (str(point['name']), int(point['rank']), str(point['source']))
        grouped.setdefault(group_key, []).append(point)
    series: list[dict[str, object]] = []
    for (series_name, series_rank, series_source), samples in grouped.items():
        ordered_samples = sorted(samples, key=lambda item: int(item['step']))
        if len(ordered_samples) > points_limit:
            stride = max(1, len(ordered_samples) // points_limit)
            downsampled = ordered_samples[::stride]
            # 始终保留最后一个点，便于前端显示最新值
            if downsampled[-1] != ordered_samples[-1]:
                downsampled.append(ordered_samples[-1])
        else:
            downsampled = ordered_samples
        points = [
            {
                'step': int(item['step']),
                'value': _decimal_to_str(item['value']),
                'wall_time': _metric_wall_time_to_iso(item['wall_time']),
            }
            for item in downsampled
        ]
        series.append({
            'name': series_name,
            'rank': series_rank,
            'source': series_source,
            'points': points,
        })
    series.sort(key=lambda item: (str(item['name']), int(item['rank']), str(item['source'])))
    return {
        'run_id': _C.to_uuid_str(run.id),
        'series': series,
    }


def list_run_metric_names(actor: ActorContext, run_id: str) -> dict[str, object]:
    """列出 TrackingRun 可用的指标名与 rank，供前端选择器使用。"""
    run = _get_run_row(str(run_id))
    _authorize_project(actor, run.project_id)
    names: list[dict[str, object]] = []
    seen: set[tuple[str, int, str]] = set()
    for point in _run_metric_points(run, actor, projected_job=_runner_job_projection(run)):
        key = (str(point['name']), int(point['rank']), str(point['source']))
        if key in seen:
            continue
        seen.add(key)
        names.append({'name': key[0], 'rank': key[1], 'source': key[2]})
    names.sort(key=lambda item: (str(item['name']), int(item['rank']), str(item['source'])))
    return {'run_id': _C.to_uuid_str(run.id), 'names': names[:MAX_METRIC_NAMES_RETURN]}


SDK_GUIDE_FRAMEWORKS = ('pytorch', 'tensorflow', 'sklearn', 'hf_trainer', 'lightning', 'rllib', 'yolo')


def get_sdk_guide(actor: ActorContext, project_id: str) -> dict[str, object]:
    """按项目生成 SDK 接入指南，包含安装、最小示例与框架适配器片段。

    不返回任何 token 明文或长期密钥；前端只展示接入说明。
    """
    _authorize_project(actor, str(project_id))
    project_experiments = ExperimentRepository(_data()).list_for_project(
        str(project_id), page=1, page_size=1,
    ).records
    example_experiment_id = project_experiments[0].id if project_experiments else '<experiment_id>'
    install = 'pip install tenon-training'
    base_snippet = (
        'import tenon_training as smt\n'
        '\n'
        'with smt.start_run(\n'
        f'    project_id="{str(project_id)}",\n'
        f'    experiment_id="{example_experiment_id}",\n'
        '    framework="pytorch",\n'
        ') as run:\n'
        '    for step in range(epochs):\n'
        '        loss = train_step(step)\n'
        '        smt.log_metric("loss", loss, step=step)\n'
        '    smt.log_artifact("./model.pt", kind="model", logical_path="models/model.pt")\n'
    )
    framework_snippets: dict[str, str] = {
        'pytorch': '# PyTorch：手动调用\n' + base_snippet,
        'tensorflow': (
            '# TensorFlow/Keras：以 Callback 形式接入\n'
            'import tenon_training as smt\n'
            'from tenon_training.frameworks import KerasTrainingCallback\n'
            '\n'
            'model.fit(x, y, callbacks=[KerasTrainingCallback(\n'
            f'    project_id="{str(project_id)}", experiment_id="{example_experiment_id}",\n'
            ')])\n'
        ),
        'sklearn': (
            '# scikit-learn：显式 wrapper\n'
            'import tenon_training as smt\n'
            'from tenon_training.frameworks import SklearnRunLogger\n'
            '\n'
            'logger = SklearnRunLogger(\n'
            f'    project_id="{str(project_id)}", experiment_id="{example_experiment_id}",\n'
            ')\n'
            'model = logger.wrap(estimator).fit(X, y)\n'
            'logger.log_metric("score", model.score(X_test, y_test), step=0)\n'
        ),
        'hf_trainer': (
            '# Hugging Face Trainer：插入 callback\n'
            'from tenon_training.frameworks import HuggingFaceTrainerCallback\n'
            '\n'
            'trainer.add_callback(HuggingFaceTrainerCallback(\n'
            f'    project_id="{str(project_id)}", experiment_id="{example_experiment_id}",\n'
            '))\n'
            'trainer.train()\n'
        ),
        'lightning': (
            '# PyTorch Lightning：logger + callback\n'
            'from tenon_training.frameworks import LightningMetricLogger\n'
            '\n'
            'logger = LightningMetricLogger(\n'
            f'    project_id="{str(project_id)}", experiment_id="{example_experiment_id}",\n'
            ')\n'
            'trainer = pl.Trainer(logger=logger, callbacks=[logger])\n'
            'trainer.fit(model)\n'
        ),
        'rllib': (
            '# Ray RLlib：自定义 callbacks\n'
            'from tenon_training.frameworks import RLLibCallbacks\n'
            '\n'
            'config.callbacks_callbacks = RLLibCallbacks\n'
            f'# start_run 由 RLlib 回调隐式触发，project_id={str(project_id)}\n'
        ),
        'yolo': (
            '# YOLO/Ultralytics：解析日志后导入\n'
            'from tenon_training.frameworks import YoloLogParser\n'
            'import tenon_training as smt\n'
            '\n'
            f'with smt.start_run(project_id="{str(project_id)}", experiment_id="{example_experiment_id}", framework="yolo"):\n'
            '    YoloLogParser(open("train.log").read()).flush_to(smt)\n'
        ),
    }
    return {
        'project_id': str(project_id),
        'install': install,
        'base_snippet': base_snippet,
        'frameworks': list(SDK_GUIDE_FRAMEWORKS),
        'framework_snippets': framework_snippets,
        'env_vars': [
            {'name': 'SM_TRACKING_URI', 'description': 'training-core 插件 API 基础 URL（Runner 自动注入）'},
            {'name': 'SM_PROJECT_ID', 'description': '当前训练项目 ID（Runner 自动注入）'},
            {'name': 'SM_JOB_ID', 'description': '当前训练任务 ID（Runner 自动注入）'},
            {'name': 'SM_RUN_ID', 'description': '当前 TrackingRun ID（Runner 自动注入）'},
            {'name': 'SM_ATTEMPT_ID', 'description': '当前 TrainingJobAttempt ID（Runner 自动注入）'},
            {'name': 'SM_TRACKING_TOKEN', 'description': '短期上报 token（Runner 自动注入，日志脱敏）'},
        ],
        'note': 'Runner 会自动注入 SM_* 环境变量并签发短期 token；手动接入时请在受信任的环境调用 start_run，切勿在前端或日志中暴露 token。',
    }


__all__ = (
    'start_run',
    'list_runs',
    'get_run',
    'flush_run',
    'end_run',
    'issue_tracking_token',
    'ingest_batch_with_token',
    'prepare_artifact_upload_with_token',
    'complete_artifact_upload_with_token',
    'ensure_attempt_for_job',
    'update_attempt_lifecycle',
    'api_start_run_for_job',
    'api_update_attempt_lifecycle',
    'api_start_run',
    'api_flush_run',
    'api_issue_tracking_token',
    'api_ingest_batch_with_token',
    'get_run_detail',
    'get_run_metrics',
    'list_run_metric_names',
    'get_sdk_guide',
    'SDK_GUIDE_FRAMEWORKS',
)
