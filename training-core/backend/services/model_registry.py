"""完整模型注册表服务。

提供 RegisteredModel / RegisteredModelVersion / ModelAlias / ModelSignature /
ModelCard / ModelPromotionRequest 的完整生命周期管理。

设计要点：
- ``RegisteredModel`` 是项目级命名实体（project_id + name 唯一）。
- ``RegisteredModelVersion`` 是版本号自增的子实体，关联 source_run_id / source_job_id /
  source_artifact_id / source_model_version_id（旧 ModelVersion 迁移源）。
- 版本 ``stage`` 在 none/dev/staging/prod/archived 之间转换。
- ``staging → prod``、修改 champion alias、归档 prod 版本为高风险操作，
  必须经过 ``ModelPromotionRequest`` 审批门控。
- 所有操作幂等、可审计、带并发版本校验（``select_for_update``）。
- 跨项目 IDOR 在每个入口校验 project_id 归属。
"""
from __future__ import annotations

import re
import logging
from typing import Any

from .. import _get_plugin
from ..dtos import ActorContext
from ..exceptions import Conflict, IDORError, NotFound, ValidationError
from . import _common as _C
from . import model_registry_operations as _operations
from ._auth import _assert_actor_authorized

logger = logging.getLogger(__name__)


def _emit_registry_audit(action: str, actor: ActorContext, content: str) -> None:
    """写入模型注册表操作审计日志。

    参数:
        action: 审计动作名称（已在 hooks.py 中通过 @audit_action 声明）
        actor: 操作者上下文
        content: 人类可读的审计内容摘要
    """
    try:
        plugin = _get_plugin()
        if plugin is not None:
            plugin.write_audit(int(actor.user_id), action, 'TrainingModelRegistry', content)
    except Exception as exc:
        logger.warning(f'[training-core/model_registry] 审计写入失败 action={action}: {exc}')


MAX_NAME_LENGTH = 200
MAX_FIELD_NAME_LENGTH = 160
MAX_SIGNATURE_FIELDS = 64
MAX_TENSOR_RANK = 8

ALLOWED_DTYPES: frozenset[str] = frozenset({
    'float32', 'float64', 'float16', 'bfloat16',
    'int8', 'int16', 'int32', 'int64', 'uint8', 'uint16', 'uint32', 'uint64',
    'bool', 'string', 'bytes', 'complex64', 'complex128',
    'any',  # 用户自定义或动态类型
})

_FIELD_NAME_PATTERN = re.compile(r'^[A-Za-z_][A-Za-z0-9_\-./]*$')


def _validate_tensor_spec(spec: object, kind: str) -> dict[str, object]:
    """校验单个输入/输出 tensor 规格。

    每个规格必须是字典，包含以下字段：
    - ``name`` (str, 必填): tensor 名称
    - ``dtype`` (str, 可选): 数据类型，必须在 ALLOWED_DTYPES 中
    - ``shape`` (list, 可选): 维度列表，每项是 int 或 None（动态维度）
    - ``description`` (str, 可选): 字段描述

    Args:
        spec: 待校验的规格对象。
        kind: ``'input'`` 或 ``'output'``，用于错误信息。

    Returns:
        校验通过后的规格字典。

    Raises:
        ValidationError: 规格格式、名称、dtype 或 shape 非法。
    """
    if not isinstance(spec, dict):
        raise ValidationError(f'{kind} 规格必须是对象')
    name = str(spec.get('name', '')).strip()
    if not name:
        raise ValidationError(f'{kind} name 不能为空')
    if len(name) > MAX_FIELD_NAME_LENGTH:
        raise ValidationError(f'{kind} name 过长（最多 {MAX_FIELD_NAME_LENGTH} 字符）')
    if not _FIELD_NAME_PATTERN.match(name):
        raise ValidationError(f'{kind} name 包含非法字符: {name}')
    result: dict[str, object] = {'name': name}
    dtype = str(spec.get('dtype', '') or '').strip().lower()
    if dtype:
        if dtype not in ALLOWED_DTYPES:
            raise ValidationError(
                f'{kind} "{name}" dtype 非法: {dtype}，允许值: {sorted(ALLOWED_DTYPES)}'
            )
        result['dtype'] = dtype
    else:
        result['dtype'] = 'any'
    shape = spec.get('shape')
    if shape is not None:
        if not isinstance(shape, list):
            raise ValidationError(f'{kind} "{name}" shape 必须是数组')
        if len(shape) > MAX_TENSOR_RANK:
            raise ValidationError(f'{kind} "{name}" shape 维度过多（最多 {MAX_TENSOR_RANK}）')
        validated_shape: list[int | None] = []
        for dim in shape:
            if dim is None:
                validated_shape.append(None)
            else:
                try:
                    dim_int = int(dim)
                except (TypeError, ValueError) as exc:
                    raise ValidationError(f'{kind} "{name}" shape 维度必须为整数或 null') from exc
                if dim_int < 0:
                    raise ValidationError(f'{kind} "{name}" shape 维度不能为负数')
                validated_shape.append(dim_int)
        result['shape'] = validated_shape
    description = str(spec.get('description', '') or '').strip()
    if description:
        if len(description) > 500:
            raise ValidationError(f'{kind} "{name}" description 过长（最多 500 字符）')
        result['description'] = description
    for extra_key in spec:
        if extra_key not in ('name', 'dtype', 'shape', 'description'):
            raise ValidationError(f'{kind} "{name}" 包含未知字段: {extra_key}')
    return result


def _validate_signature_fields(
    inputs: list[dict] | None,
    outputs: list[dict] | None,
    params: dict[str, Any] | None,
) -> tuple[list[dict[str, object]], list[dict[str, object]], dict[str, object]]:
    """校验签名字段并返回规范化后的值。

    Args:
        inputs: 输入 tensor 规格列表。
        outputs: 输出 tensor 规格列表。
        params: 参数键值对。

    Returns:
        ``(validated_inputs, validated_outputs, validated_params)`` 元组。

    Raises:
        ValidationError: 任何字段格式非法。
    """
    validated_inputs: list[dict[str, object]] = []
    if inputs is not None:
        if not isinstance(inputs, list):
            raise ValidationError('inputs 必须是数组')
        if len(inputs) > MAX_SIGNATURE_FIELDS:
            raise ValidationError(f'inputs 最多 {MAX_SIGNATURE_FIELDS} 个字段')
        seen_names: set[str] = set()
        for spec in inputs:
            validated = _validate_tensor_spec(spec, 'input')
            if validated['name'] in seen_names:
                raise ValidationError(f'input 名称重复: {validated["name"]}')
            seen_names.add(validated['name'])
            validated_inputs.append(validated)

    validated_outputs: list[dict[str, object]] = []
    if outputs is not None:
        if not isinstance(outputs, list):
            raise ValidationError('outputs 必须是数组')
        if len(outputs) > MAX_SIGNATURE_FIELDS:
            raise ValidationError(f'outputs 最多 {MAX_SIGNATURE_FIELDS} 个字段')
        seen_names_out: set[str] = set()
        for spec in outputs:
            validated = _validate_tensor_spec(spec, 'output')
            if validated['name'] in seen_names_out:
                raise ValidationError(f'output 名称重复: {validated["name"]}')
            seen_names_out.add(validated['name'])
            validated_outputs.append(validated)

    validated_params: dict[str, object] = {}
    if params is not None:
        if not isinstance(params, dict):
            raise ValidationError('params 必须是对象')
        if len(params) > MAX_SIGNATURE_FIELDS:
            raise ValidationError(f'params 最多 {MAX_SIGNATURE_FIELDS} 个键')
        for key, value in params.items():
            key_str = str(key).strip()
            if not key_str:
                raise ValidationError('params 键不能为空')
            if len(key_str) > MAX_FIELD_NAME_LENGTH:
                raise ValidationError(f'params 键过长: {key_str}')
            if not _FIELD_NAME_PATTERN.match(key_str):
                raise ValidationError(f'params 键包含非法字符: {key_str}')
            if isinstance(value, (dict, list)):
                validated_params[key_str] = value
            else:
                validated_params[key_str] = str(value)

    return validated_inputs, validated_outputs, validated_params


MAX_ALIAS_LENGTH = 100
MAX_DESCRIPTION_LENGTH = 5000
MAX_BODY_MD_LENGTH = 50000
MAX_MODELS_PER_PROJECT = 500
MAX_VERSIONS_PER_MODEL = 1000

STAGES = frozenset({'none', 'dev', 'staging', 'prod', 'archived'})
STATUSES = frozenset({'draft', 'pending_review', 'approved', 'rejected', 'archived'})
PROMOTION_STATES = frozenset({'pending', 'approved', 'rejected', 'expired', 'unavailable'})
HIGH_RISK_TRANSITIONS = frozenset({('staging', 'prod'), ('prod', 'archived')})
RESERVED_ALIASES = frozenset({'champion', 'challenger'})

_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_\-./]{0,199}$')
_ALIAS_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_\-]{0,99}$')


def _assert_expected_updated_at(row: object, expected_updated_at: str | None) -> None:
    """使用响应中的 updated_at 令牌执行乐观并发校验。"""
    if expected_updated_at is None:
        return
    expected = str(expected_updated_at or '').strip()
    if not expected:
        raise ValidationError('expected_updated_at 不能为空')
    current_value = row.updated_at
    current = current_value.isoformat() if current_value is not None else ''
    if expected != current:
        raise Conflict('资源已被其他请求修改，请刷新后重试')


def _authorize_project(actor: ActorContext, project_id: object) -> bool:
    """校验 actor 对项目的访问权。"""
    is_service = _assert_actor_authorized(actor)
    if is_service or actor.is_superuser:
        return is_service
    if not _C.user_is_project_member(project_id, actor.user_id):
        raise IDORError('不是项目成员')
    return False


def _validate_name(name: Any, *, field_name: str = 'name') -> str:
    """校验模型/别名名称。"""
    text = str(name or '').strip()
    if not text:
        raise ValidationError(f'{field_name} 不能为空')
    if len(text) > MAX_NAME_LENGTH:
        raise ValidationError(f'{field_name} 长度不能超过 {MAX_NAME_LENGTH}')
    if not _NAME_RE.match(text):
        raise ValidationError(f'{field_name} 只能包含字母、数字、下划线、连字符、点、斜杠，且以字母或数字开头')
    return text


def _validate_alias(alias: Any) -> str:
    """校验 alias 名称。"""
    text = str(alias or '').strip()
    if not text:
        raise ValidationError('alias 不能为空')
    if len(text) > MAX_ALIAS_LENGTH:
        raise ValidationError(f'alias 长度不能超过 {MAX_ALIAS_LENGTH}')
    if not _ALIAS_RE.match(text):
        raise ValidationError('alias 只能包含字母、数字、下划线、连字符，且以字母开头')
    return text


def _validate_stage(stage: str) -> str:
    """校验 stage 值。"""
    if stage not in STAGES:
        raise ValidationError(f'非法 stage: {stage!r}，支持 {sorted(STAGES)}')
    return stage


def _validate_status(status: str) -> str:
    """校验 status 值。"""
    if status not in STATUSES:
        raise ValidationError(f'非法 status: {status!r}，支持 {sorted(STATUSES)}')
    return status


def _registered_model_to_response(row: object) -> dict[str, object]:
    """序列化 RegisteredModel。"""
    return {
        'id': _C.to_uuid_str(row.id),
        'project_id': _C.to_uuid_str(row.project_id),
        'name': row.name or '',
        'description': row.description or '',
        'owner_user_id': int(row.owner_user_id or 0),
        'visibility': row.visibility or 'project',
        'archived': bool(row.archived),
        'latest_version_number': int(row.version_sequence or 0) or None,
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'updated_at': row.updated_at.isoformat() if row.updated_at else None,
    }


def _version_to_response(row: object) -> dict[str, object]:
    """序列化 RegisteredModelVersion。"""
    return {
        'id': _C.to_uuid_str(row.id),
        'registered_model_id': _C.to_uuid_str(row.registered_model_id),
        'project_id': _C.to_uuid_str(row.project_id),
        'version': int(row.version or 1),
        'source_run_id': _C.to_uuid_str(row.source_run_id) if row.source_run_id else '',
        'source_job_id': _C.to_uuid_str(row.source_job_id) if row.source_job_id else '',
        'source_artifact_id': _C.to_uuid_str(row.source_artifact_id) if row.source_artifact_id else '',
        'source_model_version_id': _C.to_uuid_str(row.source_model_version_id) if row.source_model_version_id else '',
        'status': row.status or 'draft',
        'stage': row.stage or 'none',
        'description': row.description or '',
        'object_key': row.object_key or '',
        'lineage': _C._json_value(row.lineage_json, {}),
        'created_by_user_id': int(row.created_by_user_id or 0),
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'updated_at': row.updated_at.isoformat() if row.updated_at else None,
    }


def _alias_to_response(row: object) -> dict[str, object]:
    """序列化 ModelAlias。"""
    return {
        'id': _C.to_uuid_str(row.id),
        'registered_model_id': _C.to_uuid_str(row.registered_model_id),
        'project_id': _C.to_uuid_str(row.project_id),
        'alias': row.alias or '',
        'version_id': _C.to_uuid_str(row.version_id),
        'updated_by_user_id': int(row.updated_by_user_id or 0),
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'updated_at': row.updated_at.isoformat() if row.updated_at else None,
    }


def _signature_to_response(row: object) -> dict[str, object]:
    """序列化 ModelSignature。"""
    return {
        'id': _C.to_uuid_str(row.id),
        'version_id': _C.to_uuid_str(row.version_id),
        'project_id': _C.to_uuid_str(row.project_id),
        'inputs': _C._json_value(row.inputs_json, []),
        'outputs': _C._json_value(row.outputs_json, []),
        'params': _C._json_value(row.params_json, {}),
        'examples_artifact_id': _C.to_uuid_str(row.examples_artifact_id) if row.examples_artifact_id else '',
        'created_by_user_id': int(row.created_by_user_id or 0),
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'updated_at': row.updated_at.isoformat() if row.updated_at else None,
    }


def _card_to_response(row: object) -> dict[str, object]:
    """序列化 ModelCard。"""
    return {
        'id': _C.to_uuid_str(row.id),
        'version_id': _C.to_uuid_str(row.version_id),
        'project_id': _C.to_uuid_str(row.project_id),
        'body_md': row.body_md or '',
        'risks': _C._json_value(row.risks_json, []),
        'intended_use': _C._json_value(row.intended_use_json, {}),
        'limitations': _C._json_value(row.limitations_json, []),
        'updated_by_user_id': int(row.updated_by_user_id or 0),
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'updated_at': row.updated_at.isoformat() if row.updated_at else None,
    }


def _promotion_request_to_response(row: object) -> dict[str, object]:
    """序列化 ModelPromotionRequest。"""
    return {
        'id': _C.to_uuid_str(row.id),
        'version_id': _C.to_uuid_str(row.version_id),
        'registered_model_id': _C.to_uuid_str(row.registered_model_id),
        'project_id': _C.to_uuid_str(row.project_id),
        'from_stage': row.from_stage or 'none',
        'to_stage': row.to_stage or 'none',
        'state': row.state or 'pending',
        'reason': row.reason or '',
        'requested_by_user_id': int(row.requested_by_user_id or 0),
        'approved_by_user_id': int(row.approved_by_user_id or 0),
        'approval_id': row.approval_id or '',
        'idempotency_key': row.idempotency_key or '',
        'resolved_at': row.resolved_at.isoformat() if row.resolved_at else None,
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'updated_at': row.updated_at.isoformat() if row.updated_at else None,
    }


_get_visible_model = _operations.visible_model
_get_visible_version = _operations.visible_version
resolve_model_project_id = _operations.resolve_model_project_id
resolve_version_project_id = _operations.resolve_version_project_id
resolve_promotion_project_id = _operations.resolve_promotion_project_id
create_registered_model = _operations.create_registered_model
list_registered_models = _operations.list_registered_models
get_registered_model = _operations.get_registered_model
update_registered_model = _operations.update_registered_model
delete_registered_model = _operations.delete_registered_model
create_model_version = _operations.create_model_version
list_model_versions = _operations.list_model_versions
get_model_version = _operations.get_model_version
get_model_version_download_url = _operations.get_model_version_download_url
transition_stage = _operations.transition_stage
list_aliases = _operations.list_aliases
set_alias = _operations.set_alias
delete_alias = _operations.delete_alias
get_signature = _operations.get_signature
set_signature = _operations.set_signature
get_model_card = _operations.get_model_card
set_model_card = _operations.set_model_card
list_promotion_requests = _operations.list_promotion_requests
get_promotion_request = _operations.get_promotion_request
approve_promotion_request = _operations.approve_promotion_request
reject_promotion_request = _operations.reject_promotion_request


def _do_high_risk_transition(actor, version_row, from_stage, to_stage, reason, approval_token):
    """重新读取版本行后执行高风险 stage 转换（走审批门控）。"""
    del from_stage
    version = _operations.repo().version(str(version_row.id))
    if version is None:
        raise NotFound('模型版本不存在')
    return _operations.high_risk_transition(actor, version, to_stage, reason, approval_token)


__all__ = [
    'resolve_model_project_id',
    'resolve_version_project_id',
    'resolve_promotion_project_id',
    'create_registered_model',
    'list_registered_models',
    'get_registered_model',
    'update_registered_model',
    'delete_registered_model',
    'create_model_version',
    'list_model_versions',
    'get_model_version',
    'get_model_version_download_url',
    'transition_stage',
    'list_aliases',
    'set_alias',
    'delete_alias',
    'get_signature',
    'set_signature',
    'get_model_card',
    'set_model_card',
    'list_promotion_requests',
    'get_promotion_request',
    'approve_promotion_request',
    'reject_promotion_request',
    'STAGES',
    'STATUSES',
    'PROMOTION_STATES',
    'HIGH_RISK_TRANSITIONS',
    'RESERVED_ALIASES',
    'MAX_MODELS_PER_PROJECT',
    'MAX_VERSIONS_PER_MODEL',
]
