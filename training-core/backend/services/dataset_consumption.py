"""数据集消费模板服务：注册、查询与派发前的环境兼容性断言。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence

from src.plugin_sdk.errors import PluginConflictError

from ..dtos import ActorContext, DatasetConsumptionProfileDTO
from ..exceptions import Conflict, CrossPluginAuthzError, IDORError, NotFound, ValidationError
from ..repositories.dataset_consumption import (
    DatasetConsumptionProfileDraft,
    DatasetConsumptionProfileRecord,
    DatasetConsumptionRepository,
)
from ..repositories.dataset_version_reads import DatasetVersionReadRepository
from ..repositories.project_access import ProjectAccessRepository
from ._auth import _current_caller_plugin_id, actor_required


_PLUGIN_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$')
_MAX_ARGS = 128
_MAX_ARG_LENGTH = 500
_MAX_VALIDATION_JSON_BYTES = 64 * 1024
_OPTION_ARG_RE = re.compile(r'^([A-Za-z][A-Za-z0-9_.-]*)=(.*)$')


def _require_text(value: object, field: str, *, max_length: int, allow_empty: bool = False) -> str:
    """校验字段为合法文本并做长度与空值约束。"""
    if not isinstance(value, str):
        raise ValidationError(f'{field} 必须是字符串')
    result = value.strip()
    if not allow_empty and not result:
        raise ValidationError(f'{field} 不能为空')
    if '\x00' in result:
        raise ValidationError(f'{field} 含非法字符')
    if len(result) > max_length:
        raise ValidationError(f'{field} 长度不能超过 {max_length}')
    return result


def normalize_data_entry_path(value: object) -> str:
    """校验并规范化数据集入口相对路径：拒绝绝对路径、反斜杠与穿越段。"""
    path = _require_text(value, 'data_entry_path', max_length=500)
    if '\\' in path:
        raise ValidationError('data_entry_path 不允许包含反斜杠')
    if path.startswith('/'):
        raise ValidationError('data_entry_path 不允许使用绝对路径')
    while path.startswith('./'):
        path = path[2:]
    if not path or path.startswith('plugin/'):
        raise ValidationError('data_entry_path 非法')
    parts = path.split('/')
    if any(part in ('', '.', '..') for part in parts):
        raise ValidationError('data_entry_path 非法')
    return '/'.join(parts)


def _normalize_args(value: object) -> tuple[str, ...]:
    """校验 args 为有限数量的字符串数组并归一为元组。"""
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
        raise ValidationError('args 必须是字符串数组')
    if len(value) > _MAX_ARGS:
        raise ValidationError(f'args 最多包含 {_MAX_ARGS} 项')
    args: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise ValidationError(f'args[{index}] 必须是字符串')
        if '\x00' in item or len(item) > _MAX_ARG_LENGTH:
            raise ValidationError(f'args[{index}] 非法或过长')
        args.append(item)
    return tuple(args)


def _normalize_validation_summary(value: object) -> dict[str, object]:
    """校验 validation_summary 为 JSON 可序列化对象且不超过 64KiB。"""
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValidationError('validation_summary 必须是对象')
    result = dict(value)
    try:
        encoded = json.dumps(result, ensure_ascii=False, sort_keys=True).encode('utf-8')
    except (TypeError, ValueError) as exc:
        raise ValidationError('validation_summary 必须是 JSON 可序列化对象') from exc
    if len(encoded) > _MAX_VALIDATION_JSON_BYTES:
        raise ValidationError('validation_summary 不能超过 64KiB')
    return result


def merge_consumption_profile_args(
    profile_args: Sequence[str],
    client_args: Sequence[str],
) -> tuple[str, ...]:
    """保留 profile 命令，只追加不冲突的结构化训练选项。

    profile 中已有的 ``key=value`` 选项视为冻结参数，客户端传入的同名
    选项被丢弃；客户端选项内部去重后按序追加在 profile 参数之后。

    Args:
        profile_args: 消费模板冻结的参数序列。
        client_args: 客户端追加的参数序列。

    Returns:
        合并后的参数元组。
    """
    frozen_args = tuple(str(item) for item in profile_args)
    protected_keys = {
        match.group(1).lower()
        for item in frozen_args
        if (match := _OPTION_ARG_RE.fullmatch(item)) is not None
    }
    accepted: list[str] = []
    accepted_keys: set[str] = set()
    for item in client_args:
        match = _OPTION_ARG_RE.fullmatch(str(item))
        if match is None:
            continue
        key = match.group(1).lower()
        if key in protected_keys or key in accepted_keys:
            continue
        accepted_keys.add(key)
        accepted.append(str(item))
    return (*frozen_args, *accepted)


def _profile_to_dto(row: DatasetConsumptionProfileRecord) -> DatasetConsumptionProfileDTO:
    """把消费模板持久记录转换为 DTO。"""
    return DatasetConsumptionProfileDTO(
        id=row.id,
        dataset_version_id=row.dataset_version_id,
        provider_plugin_id=str(row.provider_plugin_id),
        template_id=str(row.template_id),
        display_name=str(row.display_name),
        data_entry_path=str(row.data_entry_path),
        entrypoint=str(row.entrypoint),
        args=row.args,
        environment_requirement=str(row.environment_requirement or ''),
        validation_summary=dict(row.validation_summary),
    )


def _profile_to_plain(profile: DatasetConsumptionProfileDTO) -> dict[str, object]:
    """把消费模板 DTO 序列化为普通字典（API 响应形状）。"""
    return {
        'id': profile.id,
        'dataset_version_id': profile.dataset_version_id,
        'provider_plugin_id': profile.provider_plugin_id,
        'template_id': profile.template_id,
        'display_name': profile.display_name,
        'data_entry_path': profile.data_entry_path,
        'entrypoint': profile.entrypoint,
        'args': list(profile.args),
        'environment_requirement': profile.environment_requirement,
        'validation_summary': dict(profile.validation_summary),
    }


def _require_version(data, actor: ActorContext, version_id: str):
    """读取数据集版本并校验项目作用域、成员身份与 finalise 状态。"""
    version = DatasetVersionReadRepository(data).get(version_id)
    if version is None:
        raise NotFound('数据集版本不存在')
    from ..invocation_scope import require_project_scope
    require_project_scope(version.project_id)
    if not actor.is_superuser:
        try:
            ProjectAccessRepository(data).require_member(version.project_id, user_id=actor.user_id)
        except PermissionError as exc:
            raise IDORError('不是数据集所属项目成员') from exc
    if not re.fullmatch(r'[0-9a-f]{64}', version.content_hash) or not version.manifest_object_key:
        raise ValidationError('数据集版本尚未 finalise')
    return version


def register_consumption_profile(
    data, actor: ActorContext, payload: Mapping[str, object],
) -> DatasetConsumptionProfileDTO:
    """校验载荷并由声明的 provider 插件注册数据集消费模板。

    调用方插件 ID 必须与 payload 中的 ``provider_plugin_id`` 一致，
    防止任意插件替其他 provider 注册模板。

    Args:
        data: 插件数据客户端。
        actor: 调用身份，须为数据集所属项目成员。
        payload: 模板注册字段，未知字段拒绝。

    Returns:
        注册成功的消费模板 DTO。

    Raises:
        ValidationError: 字段缺失、格式非法或版本未 finalise。
        CrossPluginAuthzError: 调用方与 provider 不匹配。
        NotFound: 数据集版本不存在。
        Conflict: 并发注册冲突。
    """
    if not isinstance(payload, Mapping):
        raise ValidationError('payload 必须是对象')
    allowed = {
        'dataset_version_id', 'provider_plugin_id', 'template_id', 'display_name',
        'data_entry_path', 'entrypoint', 'args', 'environment_requirement',
        'validation_summary',
    }
    unknown = set(payload) - allowed
    if unknown:
        raise ValidationError(f'未知字段: {", ".join(sorted(unknown))}')
    required = allowed - {'environment_requirement', 'validation_summary'}
    missing = {name for name in required if name not in payload}
    if missing:
        raise ValidationError(f'缺少必填字段: {", ".join(sorted(missing))}')

    provider_plugin_id = _require_text(payload['provider_plugin_id'], 'provider_plugin_id', max_length=80)
    if not _PLUGIN_ID_RE.fullmatch(provider_plugin_id):
        raise ValidationError('provider_plugin_id 格式非法')
    trusted_caller = _current_caller_plugin_id()
    if not trusted_caller or trusted_caller != provider_plugin_id:
        raise CrossPluginAuthzError(
            caller_plugin_id=trusted_caller,
            required=f'调用方必须匹配 provider {provider_plugin_id}',
        )

    version_id = _require_text(payload['dataset_version_id'], 'dataset_version_id', max_length=36)
    version = _require_version(data, actor, version_id)
    template_id = _require_text(payload['template_id'], 'template_id', max_length=100)
    display_name = _require_text(payload['display_name'], 'display_name', max_length=160)
    data_entry_path = normalize_data_entry_path(payload['data_entry_path'])
    entrypoint = _require_text(payload['entrypoint'], 'entrypoint', max_length=500)
    args = _normalize_args(payload['args'])
    environment_requirement = _require_text(
        payload.get('environment_requirement', ''),
        'environment_requirement',
        max_length=200,
        allow_empty=True,
    )
    validation_summary = _normalize_validation_summary(payload.get('validation_summary'))

    try:
        row = DatasetConsumptionRepository(data).register(DatasetConsumptionProfileDraft(
            project_id=version.project_id,
            dataset_version_id=version.id,
            provider_plugin_id=provider_plugin_id,
            template_id=template_id,
            display_name=display_name,
            data_entry_path=data_entry_path,
            entrypoint=entrypoint,
            args=args,
            environment_requirement=environment_requirement,
            validation_summary=validation_summary,
        ))
    except PluginConflictError as exc:
        raise Conflict('消费模板并发注册冲突') from exc
    return _profile_to_dto(row)


def list_consumption_profiles(
    data, actor: ActorContext, dataset_version_id: str,
) -> list[DatasetConsumptionProfileDTO]:
    """列出某数据集版本下的全部消费模板。"""
    version = _require_version(data, actor, str(dataset_version_id))
    rows = DatasetConsumptionRepository(data).list_for_version(version.id)
    return [_profile_to_dto(row) for row in rows]


def resolve_consumption_profile(
    data,
    actor: ActorContext,
    profile_id: str,
    *,
    project_id: str,
    dataset_version_ids: Sequence[str],
) -> DatasetConsumptionProfileDTO:
    """按 ID 解析消费模板并校验项目归属与已选数据集版本绑定。

    Args:
        data: 插件数据客户端。
        actor: 调用身份，须为模板所属项目成员。
        profile_id: 消费模板公开 ID。
        project_id: 当前项目标识符。
        dataset_version_ids: 本次任务已选的数据集版本 ID 集合。

    Returns:
        消费模板 DTO。

    Raises:
        NotFound: 模板不存在。
        IDORError: 跨项目访问或模板未绑定到已选版本。
    """
    row = DatasetConsumptionRepository(data).get(profile_id)
    if row is None:
        raise NotFound('数据集消费模板不存在')
    if str(row.project_id) != str(project_id):
        raise IDORError('数据集消费模板不属于当前项目')
    if not actor.is_superuser:
        try:
            ProjectAccessRepository(data).require_member(row.project_id, user_id=actor.user_id)
        except PermissionError as exc:
            raise IDORError('不是数据集消费模板所属项目成员') from exc
    selected = {str(value) for value in dataset_version_ids}
    if str(row.dataset_version_id) not in selected:
        raise IDORError('数据集消费模板未绑定到已选数据集版本')
    return _profile_to_dto(row)


def _iter_environment_text(value: object):
    """递归遍历环境预设结构，产出其中所有字符串文本。"""
    if isinstance(value, str):
        yield value
        return
    if isinstance(value, Mapping):
        for nested in value.values():
            yield from _iter_environment_text(nested)
        return
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        for nested in value:
            yield from _iter_environment_text(nested)


def _normalize_package_name(value: str) -> str:
    """按 PEP 503 规范化包名：小写并把连续分隔符折叠为单横线。"""
    return re.sub(r'[-_.]+', '-', value.strip().lower())


def assert_environment_requirement(env_version, requirement: str) -> None:
    """断言环境预设满足依赖要求：包名须出现在预设规格文本中。

    Args:
        env_version: 环境预设版本记录，读取其 ``spec_json``。
        requirement: 形如 ``package>=1.0`` 的依赖声明。

    Raises:
        ValidationError: 声明格式非法或预设中找不到该包。
    """
    requirement = str(requirement or '').strip()
    if not requirement:
        return
    match = re.match(r'^([A-Za-z0-9][A-Za-z0-9_.-]*)', requirement)
    if not match:
        raise ValidationError('environment_requirement 格式非法')
    required_name = _normalize_package_name(match.group(1))
    spec = env_version.spec_json if isinstance(env_version.spec_json, Mapping) else {}
    candidates: set[str] = set()
    for text in _iter_environment_text(spec):
        for token in re.findall(r'[A-Za-z0-9][A-Za-z0-9_.-]*', text):
            candidates.add(_normalize_package_name(token))
    if required_name not in candidates:
        raise ValidationError(
            f'环境预设不满足依赖要求: {requirement}',
            code='training.environment_incompatible',
        )


@actor_required(allow_observer=False)
def api_dataset_register_consumption_profile(actor, payload):
    """API 入口：注册数据集消费模板并返回普通字典形状。"""
    return _profile_to_plain(register_consumption_profile(_data(), actor, payload))


@actor_required()
def api_dataset_list_consumption_profiles(actor, dataset_version_id):
    """API 入口：列出数据集版本下的消费模板。"""
    return [
        _profile_to_plain(item)
        for item in list_consumption_profiles(_data(), actor, str(dataset_version_id))
    ]


__all__ = (
    'api_dataset_list_consumption_profiles',
    'api_dataset_register_consumption_profile',
    'assert_environment_requirement',
    'list_consumption_profiles',
    'merge_consumption_profile_args',
    'normalize_data_entry_path',
    'register_consumption_profile',
    'resolve_consumption_profile',
)
def _data():
    """读取插件数据客户端。"""
    from .. import _get_plugin

    return _get_plugin().ctx.data
