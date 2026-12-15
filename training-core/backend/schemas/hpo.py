"""HPO Trial 任务模板的持久化输入契约。"""
from __future__ import annotations

from ..exceptions import UnknownFieldError, ValidationError
from ..services.project_secrets_v3 import ProjectSecretV3Service
from ..serializers import (
    parse_pipeline_gpu_request, parse_int, parse_repro_bundle, parse_str,
    parse_str_list, parse_string_map, parse_uuid_list, parse_uuid,
)

JOB_TEMPLATE_FIELDS = frozenset({
    'env_preset_version_id', 'code_snapshot_id', 'dataset_version_ids', 'entrypoint', 'args',
    'env_vars', 'secret_refs', 'working_dir', 'gpu_request', 'node_constraint',
    'priority', 'timeout_seconds', 'max_runtime_seconds', 'repro_bundle_input',
})


def parse_job_template(value: object) -> dict[str, object]:
    """校验所有已提供字段，保留草稿中未提供字段的控制器默认值。"""
    if not isinstance(value, dict):
        raise ValidationError('job_template 必须是对象')
    unknown = set(value) - JOB_TEMPLATE_FIELDS
    if unknown:
        raise UnknownFieldError({f'job_template.{key}' for key in unknown})
    result: dict[str, object] = {}
    for key in ('args', 'dataset_version_ids', 'secret_refs'):
        if key in value and not isinstance(value[key], list):
            raise ValidationError(f'job_template.{key} 必须是数组')
    if 'env_vars' in value and not isinstance(value['env_vars'], dict):
        raise ValidationError('job_template.env_vars 必须是对象')
    if 'entrypoint' in value:
        from ..serializers import validate_entrypoint
        result['entrypoint'] = validate_entrypoint(value['entrypoint'], 'job_template.entrypoint')
    # working_dir 允许空串：空值与各 runner 的默认工作区契约对齐（venv 归一
    # workspace 相对路径、docker 用 /workspace）；非空值仍按文本校验。
    if 'working_dir' in value:
        result['working_dir'] = parse_str(value['working_dir'], 'job_template.working_dir', max_length=500, allow_blank=True)
    if 'env_preset_version_id' in value:
        result['env_preset_version_id'] = parse_uuid(value['env_preset_version_id'], 'job_template.env_preset_version_id')
    if 'code_snapshot_id' in value:
        result['code_snapshot_id'] = parse_uuid(value['code_snapshot_id'], 'job_template.code_snapshot_id')
    if 'args' in value:
        result['args'] = parse_str_list(value['args'], 'job_template.args', item_max_length=2048)
    if 'dataset_version_ids' in value:
        result['dataset_version_ids'] = parse_uuid_list(value['dataset_version_ids'], 'job_template.dataset_version_ids', max_items=500)
    if 'secret_refs' in value:
        result['secret_refs'] = parse_str_list(value['secret_refs'], 'job_template.secret_refs', item_max_length=160, max_items=64)
    if 'env_vars' in value:
        result['env_vars'] = parse_string_map(value['env_vars'], 'job_template.env_vars')
        ProjectSecretV3Service.reject_sensitive_env_vars(result['env_vars'])
    if 'gpu_request' in value:
        gpu = value['gpu_request']
        if not isinstance(gpu, dict):
            raise ValidationError('job_template.gpu_request 必须是对象')
        for key in ('count', 'min_memory_gb'):
            if key in gpu and type(gpu[key]) is not int:
                raise ValidationError(f'job_template.gpu_request.{key} 必须是整数')
        if 'mig_profile' in gpu and not isinstance(gpu['mig_profile'], str):
            raise ValidationError('job_template.gpu_request.mig_profile 必须是字符串')
        result['gpu_request'] = parse_pipeline_gpu_request(gpu)
    if 'node_constraint' in value:
        constraint = value['node_constraint']
        if not isinstance(constraint, dict):
            raise ValidationError('job_template.node_constraint 必须是对象')
        unknown = set(constraint) - {'node_uuids'}
        if unknown:
            raise UnknownFieldError({f'job_template.node_constraint.{key}' for key in unknown})
        if 'node_uuids' in constraint and not isinstance(constraint['node_uuids'], list):
            raise ValidationError('job_template.node_constraint.node_uuids 必须是数组')
        nodes = parse_uuid_list(constraint.get('node_uuids', []), 'job_template.node_constraint.node_uuids')
        if len(set(nodes)) != len(nodes):
            raise ValidationError('job_template.node_constraint.node_uuids 不得重复')
        result['node_constraint'] = {'node_uuids': nodes}
    for key, maximum in (
        ('priority', 1_000_000), ('timeout_seconds', 7 * 24 * 3600),
        ('max_runtime_seconds', 7 * 24 * 3600),
    ):
        if key in value:
            if type(value[key]) is not int:
                raise ValidationError(f'job_template.{key} 必须是整数')
            result[key] = parse_int(value[key], f'job_template.{key}', minimum=0, maximum=maximum)
    if 'repro_bundle_input' in value:
        bundle = value['repro_bundle_input']
        if not isinstance(bundle, dict):
            raise ValidationError('job_template.repro_bundle_input 必须是对象')
        if 'seed' in bundle and type(bundle['seed']) is not int:
            raise ValidationError('job_template.repro_bundle_input.seed 必须是整数')
        result['repro_bundle_input'] = parse_repro_bundle(bundle)
    return result
