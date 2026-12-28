"""审批门控写操作的跨插件入口。"""
from __future__ import annotations

import dataclasses
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json

from ..dtos import ActorContext
from ..exceptions import ValidationError
from ..serializers import parse_str, parse_uuid
from ._auth import actor_required


def _uuid(value: object, field_name: str) -> str:
    """解析并校验 uuid 字段。"""
    return parse_uuid(value, field_name)


def _plain(value):
    """递归把 dataclass、字典、列表、Decimal 与日期规范化为可序列化基础类型。"""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {key: _plain(item) for key, item in dataclasses.asdict(value).items()}
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


@actor_required(allow_observer=False)
def api_project_delete(actor: ActorContext, project_id: str) -> dict:
    """删除项目（审批门控写操作入口）。"""
    from .project import delete_project

    return _plain(delete_project(actor, _uuid(project_id, 'project_id')))


@actor_required(allow_observer=False)
def api_experiment_delete(actor: ActorContext, experiment_id: str) -> dict:
    """删除实验（审批门控写操作入口）。"""
    from .experiment import delete_experiment

    return _plain(delete_experiment(actor, _uuid(experiment_id, 'experiment_id')))


@actor_required(allow_observer=False)
def api_dataset_delete(actor: ActorContext, dataset_id: str) -> dict:
    """删除数据集（审批门控写操作入口）。"""
    from .dataset import delete_dataset

    return _plain(delete_dataset(actor, _uuid(dataset_id, 'dataset_id')))


@actor_required(allow_observer=False)
def api_envpreset_modify(
    actor: ActorContext,
    preset_id: str,
    kind: str,
    spec_json: dict,
    idempotency_key: str = '',
) -> dict:
    """申请环境预设新版本（审批门控写操作入口）。

    Args:
        actor: 操作者上下文。
        preset_id: 预设 id。
        kind: 预设类型。
        spec_json: 预设规格 JSON 对象。
        idempotency_key: 幂等键，缺省时按用户与规格摘要自动生成。

    Returns:
        规范化后的申请结果字典。

    Raises:
        ValidationError: spec_json 非对象或不可序列化时抛出。
    """
    from .envpreset import request_env_preset_version

    if not isinstance(spec_json, dict):
        raise ValidationError('spec_json 必须是对象')
    key = parse_str(idempotency_key, 'idempotency_key', max_length=128, allow_blank=True)
    if not key:
        try:
            encoded = json.dumps(
                spec_json, sort_keys=True, separators=(',', ':'), allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise ValidationError('spec_json 必须是可序列化的 JSON 对象') from exc
        digest = hashlib.sha256(
            f'{actor.user_id}:{encoded}'.encode('utf-8'),
        ).hexdigest()[:16]
        key = 'agent-' + digest
    return _plain(request_env_preset_version(
        actor,
        preset_id=_uuid(preset_id, 'preset_id'),
        kind=parse_str(kind, 'kind', max_length=20),
        spec_json=spec_json,
        idempotency_key=key,
    ))


@actor_required(allow_observer=False)
def api_envpreset_delete(actor: ActorContext, preset_id: str) -> dict:
    """删除环境预设（审批门控写操作入口）。"""
    from .envpreset import delete_env_preset

    return _plain(delete_env_preset(actor, _uuid(preset_id, 'preset_id')))


__all__ = (
    'api_dataset_delete',
    'api_envpreset_delete',
    'api_envpreset_modify',
    'api_experiment_delete',
    'api_project_delete',
)
