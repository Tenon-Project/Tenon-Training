"""数据集数据卡、配置与切分。

对齐 HuggingFace 的数据集组织方式：数据卡描述数据集本身，配置（config）
区分同一数据集下的不同子集，切分（split）把配置拆成 train/validation/test。

数据卡与配置是数据集级事实，不随版本变化；切分绑定到具体版本，因为
``train`` 指向哪些文件取决于那一版的目录结构。
"""
from __future__ import annotations

from src.plugin_sdk.optional_member import has_optional_member, read_optional_member
from datetime import datetime, timezone
from typing import Iterable

from src.plugin_sdk.data import (
    CreateRecord,
    DataFilter,
    DataQuery,
    DataSort,
    RecordKey,
    UpdateRecord,
)

from ..dtos import ActorContext
from ..exceptions import IDORError, NotFound, ValidationError
from . import dataset as dataset_service

_CARD_FIELDS = (
    'id', 'dataset_id', 'project_id', 'content', 'metadata_json',
    'updated_by_id', 'created_at', 'updated_at', 'version',
)
_CONFIG_FIELDS = (
    'id', 'dataset_id', 'project_id', 'name', 'default_split', 'created_by_id',
    'created_at', 'updated_at', 'version',
)
_SPLIT_FIELDS = (
    'id', 'dataset_id', 'project_id', 'config_id', 'name', 'version_ref',
    'file_patterns_json', 'sample_count', 'created_at', 'version',
)
_MAX_CARD_CHARS = 200_000
_MAX_CONFIGS = 50
_MAX_SPLITS = 50


def _store(model_name: str):
    """返回指定模型的声明式仓储。

    Args:
        model_name: 模型名。

    Returns:
        模型仓储。
    """
    return dataset_service._data().repository(model_name)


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


def _dataset_or_404(dataset_id: str):
    """读取数据集行。

    Args:
        dataset_id: 数据集 ID。

    Returns:
        数据集记录。

    Raises:
        NotFound: 数据集不存在。
    """
    row = dataset_service._repository().get('Dataset', dataset_id)
    if row is None:
        raise NotFound('数据集不存在')
    return row


def _iso(value: object) -> str | None:
    """把时间值序列化为 ISO 字符串。

    声明式数据层可能返回时间对象，也可能已序列化为字符串；两者都要正确透传，
    否则刚写入的对象在响应里会显示成 null。

    Args:
        value: 时间对象、ISO 字符串或空值。

    Returns:
        ISO 字符串；空值时返回 None。
    """
    if value in (None, ''):
        return None
    if has_optional_member(value, lambda member: member.isoformat):
        return value.isoformat()
    text = str(value).strip()
    return text or None


def get_card(actor: ActorContext, dataset_id: str) -> dict[str, object]:
    """读取数据集数据卡。

    未设置时返回空正文而不是 404：数据卡是可选内容，前端据此显示空态。

    Args:
        actor: 调用身份。
        dataset_id: 数据集 ID。

    Returns:
        含 content / metadata 的字典。
    """
    dataset = _dataset_or_404(str(dataset_id))
    project_id = str(dataset.project_id)
    _require_member(actor, project_id)
    rows = _store('DatasetCard').list(DataQuery(
        filters=(DataFilter('dataset_id', 'eq', str(dataset_id)),),
        page_size=1,
        select=_CARD_FIELDS,
    )).records
    if not rows:
        return {
            'dataset_id': str(dataset_id),
            'content': '',
            'metadata': {},
            'updated_by_id': 0,
            'updated_at': None,
        }
    fields = _fields(rows[0])
    metadata = fields.get('metadata_json')
    return {
        'dataset_id': str(dataset_id),
        'content': str(fields.get('content') or ''),
        'metadata': dict(metadata) if isinstance(metadata, dict) else {},
        'updated_by_id': int(fields.get('updated_by_id') or 0),
        'updated_at': _iso(fields.get('updated_at')),
    }

def set_card(
    actor: ActorContext,
    dataset_id: str,
    *,
    content: str,
    metadata: dict[str, object] | None = None,
) -> dict[str, object]:
    """写入数据集数据卡。

    Args:
        actor: 调用身份，必须是项目成员。
        dataset_id: 数据集 ID。
        content: Markdown 正文。
        metadata: 结构化元数据（frontmatter）。

    Returns:
        写入后的数据卡。

    Raises:
        ValidationError: 正文过长。
    """
    dataset = _dataset_or_404(str(dataset_id))
    project_id = str(dataset.project_id)
    _require_member(actor, project_id)
    text = str(content or '')
    if len(text) > _MAX_CARD_CHARS:
        raise ValidationError(f'数据卡正文不能超过 {_MAX_CARD_CHARS} 字符')
    payload = dict(metadata or {})
    rows = _store('DatasetCard').list(DataQuery(
        filters=(DataFilter('dataset_id', 'eq', str(dataset_id)),),
        page_size=1,
        select=_CARD_FIELDS,
    )).records
    written_at = datetime.now(timezone.utc)
    now_fields = {
        'content': text,
        'metadata_json': payload,
        'updated_by_id': actor.user_id,
    }
    if rows:
        row = rows[0]
        _store('DatasetCard').update(
            RecordKey(_record_id(row)),
            UpdateRecord(now_fields),
            expected_version=row.version,
            select=_CARD_FIELDS,
        )
    else:
        _store('DatasetCard').create(CreateRecord({
            'dataset_id': str(dataset_id),
            'project_id': project_id,
            **now_fields,
        }), idempotency_key=f'dataset-card:{dataset_id}', select=_CARD_FIELDS)
    result = get_card(actor, str(dataset_id))
    if not result.get('updated_at'):
        result['updated_at'] = _iso(written_at)
    return result


def list_configs(actor: ActorContext, dataset_id: str) -> dict[str, object]:
    """列出数据集的配置与切分。

    Args:
        actor: 调用身份。
        dataset_id: 数据集 ID。

    Returns:
        含 configs 的字典，每项内嵌 splits。
    """
    dataset = _dataset_or_404(str(dataset_id))
    project_id = str(dataset.project_id)
    _require_member(actor, project_id)
    configs = _store('DatasetConfig').list(DataQuery(
        filters=(DataFilter('dataset_id', 'eq', str(dataset_id)),),
        ordering=(DataSort('name'), DataSort('id')),
        page_size=_MAX_CONFIGS,
        select=_CONFIG_FIELDS,
    )).records
    splits = _store('DatasetSplit').list(DataQuery(
        filters=(DataFilter('dataset_id', 'eq', str(dataset_id)),),
        ordering=(DataSort('name'), DataSort('id')),
        page_size=_MAX_SPLITS * max(1, len(configs) or 1),
        select=_SPLIT_FIELDS,
    )).records
    by_config: dict[str, list[dict[str, object]]] = {}
    for row in splits:
        fields = _fields(row)
        by_config.setdefault(str(fields.get('config_id') or ''), []).append(
            _split_payload(fields, record_id=_record_id(row)),
        )
    return {
        'list': [
            {
                'id': _record_id(row),
                'name': str(_fields(row).get('name') or ''),
                'default_split': str(_fields(row).get('default_split') or ''),
                'splits': by_config.get(_record_id(row), []),
                'created_at': _iso(_fields(row).get('created_at')),
            }
            for row in configs
        ]
    }


def _split_payload(fields: dict[str, object], *, record_id: str = '') -> dict[str, object]:
    """把切分行转换为响应字典。

    Args:
        fields: 切分行字段。
        record_id: 记录主键。

    Returns:
        响应字典。
    """
    patterns = fields.get('file_patterns_json')
    sample_count = fields.get('sample_count')
    return {
        'id': record_id,
        'name': str(fields.get('name') or ''),
        'version_ref': str(fields.get('version_ref') or ''),
        'file_patterns': list(patterns) if isinstance(patterns, list) else [],
        'sample_count': int(sample_count) if isinstance(sample_count, int) else None,
    }


def upsert_config(
    actor: ActorContext,
    dataset_id: str,
    *,
    name: str,
    default_split: str = '',
) -> dict[str, object]:
    """创建或更新数据集配置。

    Args:
        actor: 调用身份。
        dataset_id: 数据集 ID。
        name: 配置名。
        default_split: 默认切分名。

    Returns:
        配置摘要。

    Raises:
        ValidationError: 名称非法或数量超限。
    """
    dataset = _dataset_or_404(str(dataset_id))
    project_id = str(dataset.project_id)
    _require_member(actor, project_id)
    label = str(name or '').strip()
    if not label or len(label) > 100:
        raise ValidationError('配置名必填且不超过 100 字符')
    rows = _store('DatasetConfig').list(DataQuery(
        filters=(
            DataFilter('dataset_id', 'eq', str(dataset_id)),
            DataFilter('name', 'eq', label),
        ),
        page_size=1,
        select=_CONFIG_FIELDS,
    )).records
    if rows:
        row = rows[0]
        if str(_fields(row).get('default_split') or '') != default_split:
            _store('DatasetConfig').update(
                RecordKey(_record_id(row)),
                UpdateRecord({'default_split': str(default_split or '')[:100]}),
                expected_version=row.version,
                select=_CONFIG_FIELDS,
            )
            dataset_service.audit_metadata_change(actor, project_id, dataset_id, 'config.update', _record_id(row))
        return {
            'id': _record_id(row),
            'name': label,
            'default_split': str(default_split or ''),
        }
    existing = _store('DatasetConfig').list(DataQuery(
        filters=(DataFilter('dataset_id', 'eq', str(dataset_id)),),
        page_size=_MAX_CONFIGS + 1,
        select=('id',),
    )).records
    if len(existing) >= _MAX_CONFIGS:
        raise ValidationError(f'配置最多 {_MAX_CONFIGS} 个')
    created = _store('DatasetConfig').create(CreateRecord({
        'dataset_id': str(dataset_id),
        'project_id': project_id,
        'name': label,
        'default_split': str(default_split or '')[:100],
        'created_by_id': actor.user_id,
    }), idempotency_key=f'dataset-config:{dataset_id}:{label}', select=_CONFIG_FIELDS)
    if created.created:
        dataset_service.audit_metadata_change(actor, project_id, dataset_id, 'config.create', _record_id(created))
    return {
        'id': _record_id(created),
        'name': label,
        'default_split': str(default_split or ''),
    }


def upsert_split(
    actor: ActorContext,
    dataset_id: str,
    config_id: str,
    *,
    name: str,
    version_ref: str = '',
    file_patterns: Iterable[str] | None = None,
) -> dict[str, object]:
    """创建或更新切分。

    Args:
        actor: 调用身份。
        dataset_id: 数据集 ID。
        config_id: 配置 ID。
        name: 切分名，如 train / validation / test。
        version_ref: 绑定的版本引用（内容哈希或版本号）。
        file_patterns: 匹配该切分的路径前缀或通配模式。

    Returns:
        切分摘要。

    Raises:
        NotFound: 配置不存在。
        ValidationError: 参数非法。
    """
    dataset = _dataset_or_404(str(dataset_id))
    project_id = str(dataset.project_id)
    _require_member(actor, project_id)
    config_rows = _store('DatasetConfig').list(DataQuery(
        filters=(
            DataFilter('dataset_id', 'eq', str(dataset_id)),
            DataFilter('id', 'eq', str(config_id)),
        ),
        page_size=1,
        select=_CONFIG_FIELDS,
    )).records
    if not config_rows:
        raise NotFound('配置不存在')
    label = str(name or '').strip()
    if not label or len(label) > 100:
        raise ValidationError('切分名必填且不超过 100 字符')
    patterns = [str(item or '').strip() for item in (file_patterns or ())]
    patterns = [item for item in patterns if item]
    if len(patterns) > 50:
        raise ValidationError('路径模式最多 50 条')
    rows = _store('DatasetSplit').list(DataQuery(
        filters=(
            DataFilter('config_id', 'eq', str(config_id)),
            DataFilter('name', 'eq', label),
        ),
        page_size=1,
        select=_SPLIT_FIELDS,
    )).records
    payload = {
        'version_ref': str(version_ref or '')[:100],
        'file_patterns_json': patterns,
    }
    if rows:
        row = rows[0]
        if any(_fields(row).get(key) != value for key, value in payload.items()):
            _store('DatasetSplit').update(
                RecordKey(_record_id(row)),
                UpdateRecord(payload),
                expected_version=row.version,
                select=_SPLIT_FIELDS,
            )
            dataset_service.audit_metadata_change(actor, project_id, dataset_id, 'split.update', _record_id(row))
        return {'id': _record_id(row), 'name': label, **payload}
    existing = _store('DatasetSplit').list(DataQuery(
        filters=(DataFilter('config_id', 'eq', str(config_id)),),
        page_size=_MAX_SPLITS + 1,
        select=('id',),
    )).records
    if len(existing) >= _MAX_SPLITS:
        raise ValidationError(f'切分最多 {_MAX_SPLITS} 个')
    created = _store('DatasetSplit').create(CreateRecord({
        'dataset_id': str(dataset_id),
        'project_id': project_id,
        'config_id': str(config_id),
        'name': label,
        **payload,
    }), idempotency_key=f'dataset-split:{config_id}:{label}', select=_SPLIT_FIELDS)
    if created.created:
        dataset_service.audit_metadata_change(actor, project_id, dataset_id, 'split.create', _record_id(created))
    return {'id': _record_id(created), 'name': label, **payload}


def delete_config(actor: ActorContext, dataset_id: str, config_id: str) -> dict[str, object]:
    """删除配置及其切分。

    Args:
        actor: 调用身份。
        dataset_id: 数据集 ID。
        config_id: 配置 ID。

    Returns:
        删除结果。

    Raises:
        NotFound: 配置不存在。
    """
    dataset = _dataset_or_404(str(dataset_id))
    project_id = str(dataset.project_id)
    _require_member(actor, project_id)
    rows = _store('DatasetConfig').list(DataQuery(
        filters=(
            DataFilter('dataset_id', 'eq', str(dataset_id)),
            DataFilter('id', 'eq', str(config_id)),
        ),
        page_size=1,
        select=_CONFIG_FIELDS,
    )).records
    if not rows:
        raise NotFound('配置不存在')
    with dataset_service._data().transaction() as data:
        splits = data.repository('DatasetSplit').list(DataQuery(
            filters=(DataFilter('config_id', 'eq', str(config_id)),),
            page_size=_MAX_SPLITS,
            select=('id', 'version'),
        )).records
        for split in splits:
            data.repository('DatasetSplit').delete(RecordKey(_record_id(split)), expected_version=split.version)
        data.repository('DatasetConfig').delete(
            RecordKey(_record_id(rows[0])), expected_version=rows[0].version,
        )
    dataset_service.audit_metadata_change(actor, project_id, dataset_id, 'config.delete', config_id)
    return {'deleted': True, 'config_id': str(config_id)}


__all__ = (
    'delete_config',
    'get_card',
    'list_configs',
    'set_card',
    'upsert_config',
    'upsert_split',
)
