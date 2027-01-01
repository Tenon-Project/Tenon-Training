"""训练核心插件的请求体解析与字段形状校验层。

集中提供类型化解析器：未知字段一律拒绝、必填与长度/范围严格校验、
数值拒绝隐式转换（布尔不算整数、十进制拒绝非有限值），并覆盖 GPU/
执行槽资源请求、节点约束、重试策略、复现包与流水线步骤规格等领域结构。
"""

from __future__ import annotations

import json
import re
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, List, Mapping, Optional, Set

from .artifact_delivery import parse_artifact_inputs, parse_artifact_outputs
from .cpu_identity import legacy_cpu_architecture, normalize_cpu_architecture
from .exceptions import (
    MissingFieldError,
    UnknownFieldError,
    ValidationError,
)


def parse_body(raw: Any) -> dict:
    """把原始请求体归一为 JSON 对象字典。

    None 视为空请求体；字节串与文本按 UTF-8 解码后解析 JSON。

    Args:
        raw: 原始请求体，可为 None、字典、字节串或文本。

    Returns:
        JSON 对象字典；raw 为 None 时返回空字典。

    Raises:
        ValidationError: 请求体不是合法 JSON，或解析结果不是 JSON 对象。
    """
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
    """校验请求体字段形状：先拒绝未知字段，再检查必填字段。

    Args:
        body: 待校验的请求体映射。
        allowed: 允许的字段名集合。
        required: 必填字段名集合；取值为 None 或空串同样视为缺失。

    Raises:
        UnknownFieldError: 出现允许集合之外的字段。
        MissingFieldError: 必填字段缺失或为空。
    """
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
    """解析必填 UUID 字段并归一为标准文本形式。

    Args:
        value: 原始值，可为 uuid.UUID 实例或 UUID 文本。
        field_name: 字段名，用于错误信息定位。

    Returns:
        UUID 的标准文本表示。

    Raises:
        ValidationError: 值为 None、不是字符串或不匹配 UUID 格式。
    """
    if value is None:
        raise ValidationError(f'{field_name} 必填')
    if isinstance(value, uuid.UUID):
        return str(value)
    if not isinstance(value, str) or not _UUID_RE.match(value):
        raise ValidationError(f'{field_name} 必须是合法 UUID')
    return value


def parse_optional_uuid(value: Any, field_name: str) -> Optional[str]:
    """解析可选 UUID 字段；None 或空串返回 None，否则按必填 UUID 校验。"""
    if value in (None, ''):
        return None
    return parse_uuid(value, field_name)


def parse_str(value: Any, field_name: str, *, max_length: int = 1024, allow_blank: bool = False) -> str:
    """解析必填字符串字段，校验类型、空白与长度上限。

    Args:
        value: 原始值。
        field_name: 字段名，用于错误信息定位。
        max_length: 允许的最大字符数。
        allow_blank: 是否允许纯空白串。

    Returns:
        原样返回的字符串，不做 strip 归一。

    Raises:
        ValidationError: 值为 None、不是字符串、为空白或超长。
    """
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
    """从请求体读取可选字符串字段；字段缺失或为 None 时返回 None。

    与 parse_str 的差别是允许空白串，便于前端把「清空该字段」表达为空串。
    """
    if field_name not in body or body[field_name] is None:
        return None
    return parse_str(body[field_name], field_name, max_length=max_length, allow_blank=True)


def parse_int(value: Any, field_name: str, *, minimum: Optional[int] = None, maximum: Optional[int] = None) -> int:
    """解析必填整数字段，可附带上下界。

    显式拒绝布尔值，避免 True / False 被 int() 静默转成 1 / 0。

    Args:
        value: 原始值，可为整数或可转整数的文本。
        field_name: 字段名，用于错误信息定位。
        minimum: 下界（含）；None 表示不限制。
        maximum: 上界（含）；None 表示不限制。

    Returns:
        解析后的整数。

    Raises:
        ValidationError: 值为布尔、无法转整数或超出上下界。
    """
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
    """从请求体读取可选十进制字段；字段缺失或为 None 时返回 None。"""
    if field_name not in body or body[field_name] is None:
        return None
    return parse_decimal(body[field_name], field_name, minimum=minimum)


def parse_bool(value: Any, field_name: str) -> bool:
    """解析必填布尔字段，拒绝 0 / 1 与文本等隐式真值写法。"""
    if not isinstance(value, bool):
        raise ValidationError(f'{field_name} 必须是布尔值')
    return value


def parse_json_object(value: Any, field_name: str) -> dict:
    """解析 JSON 对象字段；None 归一为空字典，非对象类型则拒绝。"""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValidationError(f'{field_name} 必须是 JSON 对象')
    return value


def parse_str_list(value: Any, field_name: str, *, item_max_length: int = 1024, max_items: int = 1024) -> List[str]:
    """解析字符串数组字段，逐项校验元素长度并限制数组规模。

    Args:
        value: 原始值，None 归一为空列表。
        field_name: 字段名，元素级错误信息会带下标。
        item_max_length: 单个元素允许的最大字符数。
        max_items: 数组元素数量上限。

    Returns:
        字符串列表；value 为 None 时返回空列表。

    Raises:
        ValidationError: 不是数组、元素过多、某元素为空或超长。
    """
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
    """解析有界的字符串映射，禁止嵌套对象等不透明值。

    Args:
        value: 原始值，None 归一为空字典。
        field_name: 字段名，用于错误信息定位。
        key_max_length: 键允许的最大字符数。
        value_max_length: 值允许的最大字符数（值允许为空串）。
        max_items: 键值对数量上限。

    Returns:
        键与值均为字符串的字典。

    Raises:
        ValidationError: 不是对象、条目过多、键为空或超长、值超长。
    """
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
    """解析 UUID 数组字段，逐项校验格式并限制数组规模。

    Args:
        value: 原始值，None 归一为空列表。
        field_name: 字段名，元素级错误信息会带下标。
        max_items: 数组元素数量上限。

    Returns:
        UUID 标准文本列表；value 为 None 时返回空列表。

    Raises:
        ValidationError: 不是数组、元素过多或某元素不是合法 UUID。
    """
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
    """解析并归一任务提交时的加速器 / 执行槽资源请求。

    先做字段白名单校验，再逐项校验数量、显式型号与显式厂商；kind='cpu'
    时强制单节点执行槽形态：数量恒为 1、厂商固定为 'cpu'、不申请显存、
    禁用 MIG 切片与 GPU 型号。

    Args:
        value: 原始 gpu_request 对象。

    Returns:
        归一后的资源请求字典；model 为空时不出现在结果中。

    Raises:
        UnknownFieldError: 出现白名单之外的字段。
        ValidationError: 字段类型、取值或 CPU 形态约束不符。
    """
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
    """解析节点约束中的 CPU 型号 / 架构约束与算力配额。

    型号与架构约束独立于显式 CPU / 内存配额：只给型号或架构而不给配额时，
    直接返回该约束而不补配额数值，由已发布预设与用户池的自动限制兜底；
    一旦给出配额就必须是界内整数。显式架构与型号推导出的历史架构冲突时拒绝。

    Args:
        value: 原始 node_constraint.compute 对象。

    Returns:
        归一后的约束字典，cpu_architecture 已归一为标准写法。

    Raises:
        UnknownFieldError: 出现白名单之外的字段。
        ValidationError: 型号或架构含控制符 / 首尾空白、架构互相冲突、配额越界。
    """
    obj = dict(parse_json_object(value, 'node_constraint.compute'))
    unknown = set(obj) - {'cpu_cores', 'memory_gib', 'cpu_model', 'cpu_architecture', 'storage_gib', 'storage_gb'}
    if unknown:
        raise UnknownFieldError({f'node_constraint.compute.{key}' for key in unknown})
    model = parse_str(obj.get('cpu_model', ''), 'node_constraint.compute.cpu_model', max_length=256, allow_blank=True)
    if model != model.strip() or any(ord(char) < 32 or ord(char) == 127 for char in model):
        raise ValidationError('node_constraint.compute.cpu_model 无效')
    # 型号约束与显式 CPU/内存配额独立；未填写数值时沿用已发布预设和用户池的自动限制。
    arch = parse_str(obj.get('cpu_architecture', ''), 'node_constraint.compute.cpu_architecture', max_length=64, allow_blank=True)
    if arch != arch.strip() or any(ord(char) < 32 or ord(char) == 127 for char in arch):
        raise ValidationError('node_constraint.compute.cpu_architecture 无效')
    if arch:
        obj['cpu_architecture'] = normalize_cpu_architecture(arch)
        legacy_arch = legacy_cpu_architecture(model)
        if legacy_arch and obj['cpu_architecture'] != legacy_arch:
            raise ValidationError('CPU 架构约束互相冲突')
    if 'storage_gb' in obj:
        if 'storage_gib' in obj:
            raise ValidationError('存储空间不能重复设置')
        obj['storage_gib'] = obj.pop('storage_gb')
    if 'storage_gib' in obj and (type(obj['storage_gib']) is not int or not 1 <= obj['storage_gib'] <= 1048576):
        raise ValidationError('存储空间必须为正整数 GiB')
    if 'storage_gib' in obj and 'cpu_cores' not in obj and 'memory_gib' not in obj:
        return obj
    if 'cpu_cores' not in obj and 'memory_gib' not in obj and (model or arch):
        return {**({'cpu_model': model} if model else {}), **({'cpu_architecture': obj['cpu_architecture']} if arch else {})}
    for name, maximum in [('cpu_cores', 65536), ('memory_gib', 1048576)]:
        if type(obj.get(name)) is not int or not 1 <= obj[name] <= maximum:
            raise ValidationError(f'node_constraint.compute.{name} 必须为 1 到 {maximum} 之间的整数')
    return dict(obj)


def parse_job_node_constraint(value: Any) -> dict:
    """解析任务节点约束：候选节点集合、按节点卡数映射与算力约束。

    node_uuids 去重后排序以保证约束的确定性表达；gpu_counts 校验节点 UUID
    合法性并把键归一为 UUID 文本；白名单内的历史别名键（cores、cpu_count、
    ram_gb、disk_gb 等）原样透传由下游解释，白名单外字段仍拒绝。

    Args:
        value: 原始 node_constraint 对象。

    Returns:
        归一后的节点约束字典。

    Raises:
        UnknownFieldError: 出现白名单之外的字段。
        ValidationError: 节点 UUID 非法、重复、卡数映射规模越界或算力约束非法。
    """
    obj = parse_json_object(value, 'node_constraint')
    unknown = set(obj) - {
        'node_uuids', 'gpu_counts', 'compute',
        'cpu_cores', 'min_cpu_cores', 'cores', 'cpu_count', 'cpu_model', 'processor_model',
        'memory_gb', 'min_memory_gb', 'ram_gb', 'min_ram_gb',
        'storage_gib', 'storage_gb', 'min_storage_gb', 'disk_gb', 'min_disk_gb',
    }
    if unknown:
        raise UnknownFieldError({f'node_constraint.{key}' for key in unknown})
    result = dict(obj)
    for key in ('storage_gib', 'storage_gb'):
        if key in obj:
            if type(obj[key]) is not int or not 1 <= obj[key] <= 1048576:
                raise ValidationError('存储空间必须为正整数 GiB')
            if key == 'storage_gb' and 'storage_gib' in obj or isinstance(obj.get('compute'), dict) and {'storage_gib', 'storage_gb'}.intersection(obj['compute']):
                raise ValidationError('存储空间不能重复设置')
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
    """解析任务重试策略；未提供时返回关闭状态下的默认策略。

    目前仅支持基础设施类失败自动重试；enabled 为真时 max_attempts 必须大于 0，
    failure_types 为空时回落到 infrastructure。

    Args:
        value: 原始 retry_policy 对象，None 表示未配置。

    Returns:
        归一后的重试策略字典。

    Raises:
        UnknownFieldError: 出现白名单之外的字段。
        ValidationError: 类型或取值不符、失败类型不支持、开启却无重试次数。
    """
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
    """解析复现包输入：代码提交、镜像摘要与随机种子。

    Args:
        value: 原始 repro_bundle 对象。

    Returns:
        归一后的复现包字典，三个字段恒定出现。

    Raises:
        UnknownFieldError: 出现白名单之外的字段。
        ValidationError: 字段类型或长度不符。
    """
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
    """接受未填完的 GPU 请求草稿，但严格校验每个已填写的字段。

    流水线定义要经历多轮界面编辑，因此草稿允许缺字段；一旦提供某字段，
    其类型与取值就是严格的，白名单外字段仍拒绝。

    Args:
        value: 原始 job_spec_json.gpu_request 对象。

    Returns:
        仅含已提供字段的字典。

    Raises:
        UnknownFieldError: 出现白名单之外的字段。
        ValidationError: 已提供字段的类型或取值不符。
    """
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
    """归一持久化的流水线步骤任务规格。

    流水线定义要经历多轮界面编辑，因此在 DAG 设计阶段允许可选的运行期引用
    缺省；但字段一旦提供，其形状与嵌套字段名就是严格的。

    Args:
        value: 原始 job_spec_json 对象。

    Returns:
        仅含已提供字段的归一字典；产物输入 / 输出已转为载荷形式。

    Raises:
        UnknownFieldError: 出现白名单之外的字段。
        ValidationError: 字段类型、取值或嵌套结构解析失败。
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
    """解析流水线依赖边，校验两端步骤键非空且不含未知字段。

    Args:
        value: 原始依赖边映射。
        index: 依赖边下标，用于错误信息定位。

    Returns:
        含 from_step_key 与 to_step_key 的字典，两端已去除首尾空白。

    Raises:
        ValidationError: 不是映射、含未知字段或任一端为空。
    """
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
    """解析流水线步骤定义并递归归一其任务规格。

    Args:
        value: 原始步骤映射。
        index: 步骤下标，用于错误信息定位；None 时标签不带下标。

    Returns:
        归一后的步骤字典，job_spec_json 已递归归一，name 缺省回落 step_key。

    Raises:
        UnknownFieldError: 出现白名单之外的字段。
        ValidationError: 字段类型或任务规格解析失败。
    """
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
