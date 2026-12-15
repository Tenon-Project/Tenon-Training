from __future__ import annotations

import json
import re
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, List, Mapping, Optional, Set

from .artifact_delivery import parse_artifact_inputs, parse_artifact_outputs
from .exceptions import (
    MissingFieldError,
    UnknownFieldError,
    ValidationError,
)


def parse_body(raw: Any) -> dict:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, (bytes, str)):
        try:
            decoded = raw.decode('utf-8') if isinstance(raw, bytes) else raw
            payload = json.loads(decoded) if decoded else {}
        except Exception as exc:
            raise ValidationError('请求体必须是合法 JSON') from exc
        if not isinstance(payload, dict):
            raise ValidationError('请求体必须是 JSON 对象')
        return payload
    raise ValidationError('请求体必须是 JSON 对象')


def enforce_field_shape(
    body: Mapping[str, Any],
    *,
    allowed: Iterable[str],
    required: Iterable[str] = (),
) -> None:
    allowed_set: Set[str] = set(allowed)
    keys = set(body.keys())
    unknown = keys - allowed_set
    if unknown:
        raise UnknownFieldError(unknown)
    missing = [field for field in required if field not in body or body[field] in (None, '')]
    if missing:
        raise MissingFieldError(missing)


_UUID_RE = re.compile(r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')


def parse_uuid(value: Any, field_name: str) -> str:
    if value is None:
        raise ValidationError(f'{field_name} 必填')
    if isinstance(value, uuid.UUID):
        return str(value)
    if not isinstance(value, str) or not _UUID_RE.match(value):
        raise ValidationError(f'{field_name} 必须是合法 UUID')
    return value


def parse_optional_uuid(value: Any, field_name: str) -> Optional[str]:
    if value in (None, ''):
        return None
    return parse_uuid(value, field_name)


def parse_str(value: Any, field_name: str, *, max_length: int = 1024, allow_blank: bool = False) -> str:
    if value is None:
        raise ValidationError(f'{field_name} 必填')
    if not isinstance(value, str):
        raise ValidationError(f'{field_name} 必须是字符串')
    if not allow_blank and not value.strip():
        raise ValidationError(f'{field_name} 不能为空')
    if len(value) > max_length:
        raise ValidationError(f'{field_name} 长度不能超过 {max_length}')
    return value


def parse_optional_str(body: Mapping[str, Any], field_name: str, *, max_length: int = 1024) -> Optional[str]:
    if field_name not in body or body[field_name] is None:
        return None
    return parse_str(body[field_name], field_name, max_length=max_length, allow_blank=True)


def parse_int(value: Any, field_name: str, *, minimum: Optional[int] = None, maximum: Optional[int] = None) -> int:
    if isinstance(value, bool):
        raise ValidationError(f'{field_name} 必须是整数（不能是布尔值）')
    if not isinstance(value, int):
        try:
            value = int(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError(f'{field_name} 必须是整数') from exc
    if minimum is not None and value < minimum:
        raise ValidationError(f'{field_name} 不能小于 {minimum}')
    if maximum is not None and value > maximum:
        raise ValidationError(f'{field_name} 不能大于 {maximum}')
    return value


def parse_decimal(value: Any, field_name: str, *, minimum: Optional[Decimal] = None) -> Decimal:
    """解析必填十进制数，拒绝 NaN / Infinity 等非有限值。

    ``Decimal("Infinity")`` 能成功构造，但写入 ``DecimalField`` 时 Django 会抛
    ``ValidationError``，绕过业务层错误映射变成 500。这里提前拒绝。
    """
    if value is None:
        raise ValidationError(f'{field_name} 必填')
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError(f'{field_name} 必须是数字') from exc
    if not result.is_finite():
        raise ValidationError(f'{field_name} 必须是有限数字')
    if minimum is not None and result < minimum:
        raise ValidationError(f'{field_name} 不能小于 {minimum}')
    return result


def parse_optional_decimal(body: Mapping[str, Any], field_name: str, *, minimum: Optional[Decimal] = None) -> Optional[Decimal]:
    if field_name not in body or body[field_name] is None:
        return None
    return parse_decimal(body[field_name], field_name, minimum=minimum)


def parse_bool(value: Any, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ValidationError(f'{field_name} 必须是布尔值')
    return value


def parse_json_object(value: Any, field_name: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValidationError(f'{field_name} 必须是 JSON 对象')
    return value


def parse_str_list(value: Any, field_name: str, *, item_max_length: int = 1024, max_items: int = 1024) -> List[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValidationError(f'{field_name} 必须是字符串数组')
    if len(value) > max_items:
        raise ValidationError(f'{field_name} 元素过多')
    out = []
    for index, item in enumerate(value):
        out.append(parse_str(item, f'{field_name}[{index}]', max_length=item_max_length, allow_blank=False))
    return out


def parse_string_map(value: Any, field_name: str, *, key_max_length: int = 160, value_max_length: int = 4096, max_items: int = 256) -> dict[str, str]:
    """Parse a bounded string map without allowing opaque nested values."""
    obj = parse_json_object(value, field_name)
    if len(obj) > max_items:
        raise ValidationError(f'{field_name} 元素过多')
    result: dict[str, str] = {}
    for key, item in obj.items():
        if not isinstance(key, str) or not key.strip() or len(key) > key_max_length:
            raise ValidationError(f'{field_name} 的键无效')
        result[key] = parse_str(item, f'{field_name}.{key}', max_length=value_max_length, allow_blank=True)
    return result


def parse_uuid_list(value: Any, field_name: str, *, max_items: int = 1024) -> List[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValidationError(f'{field_name} 必须是 UUID 数组')
    if len(value) > max_items:
        raise ValidationError(f'{field_name} 元素过多')
    return [parse_uuid(item, f'{field_name}[{index}]') for index, item in enumerate(value)]


GPU_REQUEST_ALLOWED = {'count', 'kind', 'mig_profile', 'vendor', 'model', 'min_memory_gb'}
# 资源请求种类：'gpu' 为缺省 GPU 卡请求；'cpu' 表示单节点 CPU 执行槽（不占 GPU 设备）。
GPU_REQUEST_KINDS = {'gpu', 'cpu'}
# CPU 任务的固定 vendor 伪厂商值，与调度器/前端容量展示联动。
GPU_REQUEST_CPU_VENDOR = 'cpu'
RETRY_POLICY_ALLOWED = {'enabled', 'max_attempts', 'backoff_seconds', 'failure_types'}
RETRY_POLICY_FAILURE_TYPES = {'infrastructure'}


def parse_gpu_request(value: Any) -> dict:
    obj = parse_json_object(value, 'gpu_request')
    unknown = set(obj.keys()) - GPU_REQUEST_ALLOWED
    if unknown:
        raise UnknownFieldError({f'gpu_request.{k}' for k in unknown})
    count = parse_int(obj.get('count', 0), 'gpu_request.count', minimum=1, maximum=4096)
    kind = obj.get('kind', 'gpu')
    if not isinstance(kind, str) or not kind:
        raise ValidationError('gpu_request.kind 必须是字符串')
    if kind not in GPU_REQUEST_KINDS:
        raise ValidationError(f'gpu_request.kind 只支持 {sorted(GPU_REQUEST_KINDS)}')
    raw_min_memory_gb = obj.get('min_memory_gb', 0)
    if type(raw_min_memory_gb) is not int:
        raise ValidationError('gpu_request.min_memory_gb 必须是整数')
    min_memory_gb = parse_int(
        raw_min_memory_gb,
        'gpu_request.min_memory_gb',
        minimum=0,
        maximum=1_000_000,
    )
    vendor = parse_str(obj.get('vendor'), 'gpu_request.vendor', max_length=32)
    model = parse_str(obj.get('model', ''), 'gpu_request.model', max_length=256, allow_blank=True).strip()
    if any(ord(char) < 32 or ord(char) == 127 for char in model):
        raise ValidationError('gpu_request.model 无效')
    mig_profile = obj.get('mig_profile') or ''
    if kind == GPU_REQUEST_CPU_VENDOR:
        # CPU 任务固定为单节点执行槽：count 恒为 1、不申请显存、不允许 MIG。
        if count != 1:
            raise ValidationError('CPU 任务 gpu_request.count 必须为 1')
        if vendor != GPU_REQUEST_CPU_VENDOR:
            raise ValidationError("CPU 任务 gpu_request.vendor 必须为 'cpu'")
        if min_memory_gb != 0:
            raise ValidationError('CPU 任务 gpu_request.min_memory_gb 必须为 0')
        if mig_profile:
            raise ValidationError('CPU 任务不支持 mig_profile')
        if model:
            raise ValidationError('CPU 任务不支持 GPU 型号')
    return {
        'count': count,
        'kind': kind,
        'mig_profile': mig_profile,
        'vendor': vendor,
        **({'model': model} if model else {}),
        'min_memory_gb': min_memory_gb,
    }


def parse_compute_request(value: Any) -> dict:
    obj = parse_json_object(value, 'node_constraint.compute')
    unknown = set(obj) - {'cpu_cores', 'memory_gib', 'cpu_model'}
    if unknown:
        raise UnknownFieldError({f'node_constraint.compute.{key}' for key in unknown})
    for name, maximum in [('cpu_cores', 65536), ('memory_gib', 1048576)]:
        if type(obj.get(name)) is not int or not 1 <= obj[name] <= maximum:
            raise ValidationError(f'node_constraint.compute.{name} 必须为 1 到 {maximum} 之间的整数')
    model = parse_str(obj.get('cpu_model', ''), 'node_constraint.compute.cpu_model', max_length=256, allow_blank=True)
    if model != model.strip() or any(ord(char) < 32 or ord(char) == 127 for char in model):
        raise ValidationError('node_constraint.compute.cpu_model 无效')
    return dict(obj)


def parse_job_node_constraint(value: Any) -> dict:
    obj = parse_json_object(value, 'node_constraint')
    unknown = set(obj) - {
        'node_uuids', 'gpu_counts', 'compute',
        'cpu_cores', 'min_cpu_cores', 'cores', 'cpu_count', 'cpu_model', 'processor_model',
        'memory_gb', 'min_memory_gb', 'ram_gb', 'min_ram_gb',
        'storage_gb', 'min_storage_gb', 'disk_gb', 'min_disk_gb',
    }
    if unknown:
        raise UnknownFieldError({f'node_constraint.{key}' for key in unknown})
    result = dict(obj)
    if 'node_uuids' in obj:
        nodes = [str(uuid.UUID(node)) for node in parse_uuid_list(obj['node_uuids'], 'node_constraint.node_uuids', max_items=500)]
        if len(nodes) != len(set(nodes)):
            raise ValidationError('node_constraint.node_uuids 不能包含重复节点')
        result['node_uuids'] = sorted(nodes)
    if 'gpu_counts' in obj:
        counts = obj['gpu_counts']
        if type(counts) is not dict or not 2 <= len(counts) <= 500:
            raise ValidationError('node_constraint.gpu_counts 必须是各节点的卡数映射')
        normalized = {
            str(uuid.UUID(parse_uuid(node, 'node_constraint.gpu_counts 节点'))): count
            for node, count in counts.items()
        }
        if len(normalized) != len(counts):
            raise ValidationError('node_constraint.gpu_counts 不能包含重复节点')
        result['gpu_counts'] = normalized
    if 'compute' in obj:
        result['compute'] = parse_compute_request(obj['compute'])
    return result


def parse_retry_policy(value: Any) -> dict:
    if value is None:
        return {
            'enabled': False,
            'max_attempts': 0,
            'backoff_seconds': 300,
            'failure_types': ['infrastructure'],
        }
    obj = parse_json_object(value, 'retry_policy')
    unknown = set(obj.keys()) - RETRY_POLICY_ALLOWED
    if unknown:
        raise UnknownFieldError({f'retry_policy.{k}' for k in unknown})
    enabled = parse_bool(obj.get('enabled', False), 'retry_policy.enabled')
    max_attempts = parse_int(obj.get('max_attempts', 0), 'retry_policy.max_attempts', minimum=0, maximum=10)
    backoff_seconds = parse_int(
        obj.get('backoff_seconds', 300),
        'retry_policy.backoff_seconds',
        minimum=0,
        maximum=24 * 3600,
    )
    failure_types = parse_str_list(obj.get('failure_types', ['infrastructure']), 'retry_policy.failure_types', max_items=8)
    invalid = set(failure_types) - RETRY_POLICY_FAILURE_TYPES
    if invalid:
        raise ValidationError(f'retry_policy.failure_types 仅支持 {sorted(RETRY_POLICY_FAILURE_TYPES)}')
    if enabled and max_attempts <= 0:
        raise ValidationError('retry_policy.enabled=true 时 max_attempts 必须大于 0')
    return {
        'enabled': enabled,
        'max_attempts': max_attempts,
        'backoff_seconds': backoff_seconds,
        'failure_types': failure_types or ['infrastructure'],
    }


REPRO_BUNDLE_ALLOWED = {'git_commit_sha', 'image_digest', 'seed'}


def parse_repro_bundle(value: Any) -> dict:
    obj = parse_json_object(value, 'repro_bundle')
    unknown = set(obj.keys()) - REPRO_BUNDLE_ALLOWED
    if unknown:
        raise UnknownFieldError({f'repro_bundle.{k}' for k in unknown})
    git_commit_sha = parse_str(obj.get('git_commit_sha', ''), 'repro_bundle.git_commit_sha', max_length=64, allow_blank=True)
    image_digest = parse_str(obj.get('image_digest', ''), 'repro_bundle.image_digest', max_length=200, allow_blank=True)
    seed = parse_int(obj.get('seed', 0), 'repro_bundle.seed', minimum=0, maximum=2**31 - 1)
    return {
        'git_commit_sha': git_commit_sha,
        'image_digest': image_digest,
        'seed': seed,
    }


PIPELINE_JOB_SPEC_ALLOWED = {
    'env_preset_version_id', 'dataset_version_ids', 'entrypoint', 'args',
    'env_vars', 'secret_refs', 'working_dir', 'gpu_request', 'node_constraint', 'priority',
    'timeout_seconds', 'max_runtime_seconds', 'repro_bundle_input', 'retry_policy',
    'outputs', 'inputs',
}
PIPELINE_STEP_ALLOWED = {'step_key', 'name', 'description', 'job_spec_json', 'retry_limit', 'order_index'}
PIPELINE_GPU_REQUEST_ALLOWED = GPU_REQUEST_ALLOWED


def parse_pipeline_gpu_request(value: Any) -> dict:
    """Accept an incomplete GPU draft, while validating every supplied field."""
    obj = parse_json_object(value, 'job_spec_json.gpu_request')
    unknown = set(obj.keys()) - PIPELINE_GPU_REQUEST_ALLOWED
    if unknown:
        raise UnknownFieldError({f'job_spec_json.gpu_request.{field}' for field in unknown})
    result: dict[str, Any] = {}
    if 'count' in obj:
        result['count'] = parse_int(obj['count'], 'job_spec_json.gpu_request.count', minimum=1, maximum=4096)
    if 'kind' in obj:
        result['kind'] = parse_str(obj['kind'], 'job_spec_json.gpu_request.kind', max_length=32)
    if 'vendor' in obj:
        result['vendor'] = parse_str(
            obj['vendor'], 'job_spec_json.gpu_request.vendor', max_length=32, allow_blank=True,
        )
    if 'model' in obj:
        result['model'] = parse_str(
            obj['model'], 'job_spec_json.gpu_request.model', max_length=256, allow_blank=True,
        )
    if 'min_memory_gb' in obj:
        result['min_memory_gb'] = parse_int(
            obj['min_memory_gb'], 'job_spec_json.gpu_request.min_memory_gb', minimum=0, maximum=1_000_000,
        )
    if 'mig_profile' in obj:
        result['mig_profile'] = parse_str(
            obj['mig_profile'], 'job_spec_json.gpu_request.mig_profile', max_length=64, allow_blank=True,
        )
    return result


def validate_entrypoint(value: Any, field: str, *, allow_blank: bool = False) -> str:
    """校验单行训练入口命令（E131：拒绝换行、控制字符与首尾空白）。"""
    text = parse_str(value, field, max_length=500, allow_blank=allow_blank)
    if text and (
        text != text.strip()
        or any(ord(character) < 32 or ord(character) == 127 for character in text)
    ):
        raise ValidationError(f'{field} 不能含换行/控制符或首尾空白（派发信封仅接受单行命令）')
    return text


def parse_pipeline_job_spec(value: Any) -> dict:
    """Normalize the persisted pipeline step job spec.

    Pipeline definitions are edited over several UI passes, so optional runtime
    references are allowed to be absent while the DAG is being designed. Once a
    field is supplied, however, its shape and nested field names are strict.
    """
    obj = parse_json_object(value, 'job_spec_json')
    unknown = set(obj.keys()) - PIPELINE_JOB_SPEC_ALLOWED
    if unknown:
        raise UnknownFieldError({f'job_spec_json.{field}' for field in unknown})
    result: dict[str, Any] = {}
    if 'env_preset_version_id' in obj:
        result['env_preset_version_id'] = parse_str(
            obj['env_preset_version_id'], 'job_spec_json.env_preset_version_id',
            max_length=64,
        )
    if 'dataset_version_ids' in obj:
        result['dataset_version_ids'] = parse_str_list(
            obj['dataset_version_ids'], 'job_spec_json.dataset_version_ids',
            item_max_length=64,
        )
    if 'entrypoint' in obj:
        result['entrypoint'] = validate_entrypoint(
            obj['entrypoint'], 'job_spec_json.entrypoint', allow_blank=True,
        )
    if 'args' in obj:
        result['args'] = parse_str_list(obj['args'], 'job_spec_json.args', item_max_length=2048)
    if 'env_vars' in obj:
        result['env_vars'] = parse_string_map(obj['env_vars'], 'job_spec_json.env_vars')
    if 'secret_refs' in obj:
        result['secret_refs'] = parse_str_list(
            obj['secret_refs'], 'job_spec_json.secret_refs', item_max_length=160, max_items=64,
        )
    if 'working_dir' in obj:
        result['working_dir'] = parse_str(
            obj['working_dir'], 'job_spec_json.working_dir', max_length=500, allow_blank=True,
        )
    if 'gpu_request' in obj:
        result['gpu_request'] = parse_pipeline_gpu_request(obj['gpu_request'])
    if 'node_constraint' in obj:
        result['node_constraint'] = parse_json_object(obj['node_constraint'], 'job_spec_json.node_constraint')
    if 'priority' in obj:
        result['priority'] = parse_int(obj['priority'], 'job_spec_json.priority', minimum=0, maximum=1_000_000)
    if 'timeout_seconds' in obj:
        result['timeout_seconds'] = parse_int(
            obj['timeout_seconds'], 'job_spec_json.timeout_seconds', minimum=0, maximum=7 * 24 * 3600,
        )
    if 'max_runtime_seconds' in obj:
        result['max_runtime_seconds'] = parse_int(
            obj['max_runtime_seconds'], 'job_spec_json.max_runtime_seconds', minimum=0, maximum=7 * 24 * 3600,
        )
    if 'repro_bundle_input' in obj:
        result['repro_bundle_input'] = parse_repro_bundle(obj['repro_bundle_input'])
    if 'retry_policy' in obj:
        result['retry_policy'] = parse_retry_policy(obj['retry_policy'])
    if 'outputs' in obj:
        result['outputs'] = [item.to_payload() for item in parse_artifact_outputs(obj['outputs'])]
    if 'inputs' in obj:
        result['inputs'] = [item.to_payload() for item in parse_artifact_inputs(obj['inputs'])]
    return result


def parse_pipeline_edge(value: Mapping[str, object], *, index: int = 0) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise ValidationError(f'依赖边[{index}] 必须是 JSON 对象')
    unknown = set(value) - {'from_step_key', 'to_step_key'}
    if unknown:
        raise ValidationError(f'依赖边[{index}]包含未知字段: {", ".join(sorted(str(item) for item in unknown))}')
    from_key = value.get('from_step_key')
    to_key = value.get('to_step_key')
    if not isinstance(from_key, str) or not from_key.strip():
        raise ValidationError(f'依赖边[{index}].from_step_key 不能为空')
    if not isinstance(to_key, str) or not to_key.strip():
        raise ValidationError(f'依赖边[{index}].to_step_key 不能为空')
    return {'from_step_key': from_key.strip(), 'to_step_key': to_key.strip()}


def parse_pipeline_step(value: Any, *, index: int | None = None) -> dict:
    label = f'步骤[{index}]' if index is not None else '步骤'
    if not isinstance(value, Mapping):
        raise ValidationError(f'{label} 必须是 JSON 对象')
    unknown = set(value.keys()) - PIPELINE_STEP_ALLOWED
    if unknown:
        raise UnknownFieldError({f'{label}.{field}' for field in unknown})
    step_key = parse_str(value.get('step_key'), f'{label}.step_key', max_length=100)
    name = parse_str(value.get('name', step_key), f'{label}.name', max_length=200)
    description = parse_str(
        value.get('description', ''), f'{label}.description', max_length=5000, allow_blank=True,
    )
    return {
        'name': name,
        'step_key': step_key,
        'description': description,
        'job_spec_json': parse_pipeline_job_spec(value.get('job_spec_json', {})),
        'retry_limit': parse_int(value.get('retry_limit', 0), f'{label}.retry_limit', minimum=0, maximum=10),
        'order_index': parse_int(value.get('order_index', 0), f'{label}.order_index', minimum=0, maximum=1_000_000),
    }


__all__ = (
    'parse_body',
    'enforce_field_shape',
    'parse_uuid',
    'parse_optional_uuid',
    'parse_str',
    'parse_optional_str',
    'parse_int',
    'parse_decimal',
    'parse_optional_decimal',
    'parse_bool',
    'parse_json_object',
    'parse_str_list',
    'parse_string_map',
    'parse_uuid_list',
    'parse_gpu_request',
    'parse_retry_policy',
    'parse_repro_bundle',
    'parse_pipeline_job_spec',
    'parse_pipeline_gpu_request',
    'parse_pipeline_step',
    'parse_pipeline_edge',
)
