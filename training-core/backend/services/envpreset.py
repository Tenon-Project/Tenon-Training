"""环境预设服务：管理训练任务的容器镜像与 venv 环境预设版本。"""
from __future__ import annotations

from dataclasses import replace
import hashlib
import re
from typing import Optional
from uuid import UUID

from src.plugin_sdk import Log
from src.plugin_sdk.container_images import ContainerImageSummary
from src.plugin_sdk.data import DataFilter, DataQuery
from src.plugin_sdk.errors import PluginConflictError, PluginValidationError

from ..dtos import ActorContext, EnvPresetVersionDTO
from ..exceptions import ApprovalRejected, Conflict, IDORError, NotFound, UpstreamUnavailable, ValidationError
from ..models import JobEnvNamespace, RunnerKind
from ..repositories.env_presets import (
    EnvPresetPage, EnvPresetRepository, EnvPresetVersionPage,
    EnvPresetVersionRecord,
)
from ..repositories.project_access import ProjectAccessRepository
from ..repositories.project_authorization import ProjectAuthorizationRepository
from ..serializers import parse_bool, parse_str, parse_str_list


_ENV_PRESET_IMAGE_SOURCE_TYPES = frozenset({
    'manual', 'public_pull', 'docker_push', 'docker_build',
})
_ENV_PRESET_ENV_NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')


def _data(value=None):
    """返回给定数据源或插件默认数据客户端。"""
    if value is not None:
        return value
    from .. import _get_plugin
    return _get_plugin().ctx.data


def _require_actor(actor: ActorContext) -> None:
    """校验调用身份非匿名。"""
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')


def _require_member(data, actor: ActorContext, project_id: str) -> None:
    """校验调用者是项目成员；超管与服务 actor 放行。"""
    if actor.is_superuser or actor.is_service_actor:
        return
    try:
        ProjectAccessRepository(data).require_member(project_id, user_id=actor.user_id)
    except PermissionError as exc:
        raise IDORError('不是项目成员') from exc


def _require_admin(data, actor: ActorContext, project_id: str) -> None:
    """校验调用者是项目管理员；超管放行。"""
    if actor.is_superuser:
        return
    try:
        ProjectAuthorizationRepository(data).require_admin(project_id, user_id=actor.user_id)
    except PermissionError as exc:
        raise IDORError('需要项目管理员权限') from exc


def _dto(record: EnvPresetVersionRecord) -> EnvPresetVersionDTO:
    """把环境预设版本记录转换为 DTO。"""
    return EnvPresetVersionDTO(
        id=record.id, preset_id=record.preset_id, project_id=record.project_id,
        version=record.version, kind=record.kind, spec_json=dict(record.spec_json),
        created_by_id=record.created_by_id, created_at=record.created_at,
    )


def _ready_container_image_rows(
    *, search: str = '', architecture: str = '', limit: int = 100,
) -> list[dict[str, str]]:
    """读取宿主只读镜像目录并投影为前端字段。"""
    from .. import _get_plugin
    plugin = _get_plugin()
    if plugin is None:
        raise UpstreamUnavailable('宿主容器镜像目录暂不可用')
    try:
        rows = plugin.host_list_ready_container_images(
            search=search, architecture=architecture, limit=limit,
        )
    except Exception as exc:
        Log.warning(f'[training-core] 宿主容器镜像目录调用失败: {type(exc).__name__}')
        raise UpstreamUnavailable('宿主容器镜像目录暂不可用') from exc
    return [{
        'id': row.id, 'name': row.name, 'repository': row.repository, 'tag': row.tag,
        'architecture': row.architecture, 'digest': row.digest,
        'push_reference': row.push_reference,
        'source_type': row.source_type,
        'source_reference': row.source_reference,
        'description': row.description,
    } for row in (rows or ()) if isinstance(row, ContainerImageSummary)]


def list_ready_container_images(
    actor: ActorContext, project_id: str, *, search: str = '', architecture: str = '',
    limit: int = 100, data=None,
) -> list[dict[str, str]]:
    """列出项目成员可见的已发布容器镜像目录。"""
    _require_actor(actor)
    client = _data(data)
    if not ProjectAccessRepository(client).exists(project_id):
        raise NotFound('项目不存在')
    _require_member(client, actor, project_id)
    return _ready_container_image_rows(
        search=search, architecture=architecture, limit=limit,
    )


def list_catalog_container_images(
    actor: ActorContext, *, search: str = '', architecture: str = '',
    limit: int = 100,
) -> list[dict[str, str]]:
    """列出已发布容器镜像目录，供尚无项目上下文的创建流程选择默认镜像。"""
    _require_actor(actor)
    return _ready_container_image_rows(
        search=search, architecture=architecture, limit=limit,
    )


def _validate_spec_json(data, actor: ActorContext, project_id: str, kind: str, value: Optional[dict]) -> dict:
    """校验并归一化环境预设 spec_json；venv 预设额外校验架构与隔离配置。"""
    if value is None:
        spec = {}
    elif isinstance(value, dict):
        spec = dict(value)
    else:
        raise ValidationError('spec_json 必须是 JSON 对象')
    # 运行时 spec 仍由各 Runner 消费；这里不重写旧版 runtime 字段。
    # UI 元数据是版本快照的一部分，但必须经过字段级校验，避免把任意
    # JSON 直接投影到列表/详情页。
    if 'framework' in spec:
        spec['framework'] = parse_str(
            spec['framework'], 'spec_json.framework', max_length=80, allow_blank=True,
        ).strip()
    if 'description' in spec:
        spec['description'] = parse_str(
            spec['description'], 'spec_json.description', max_length=2000, allow_blank=True,
        ).strip()
    if 'image_source_type' in spec:
        image_source_type = parse_str(
            spec['image_source_type'], 'spec_json.image_source_type', max_length=32,
            allow_blank=True,
        ).strip()
        if image_source_type and image_source_type not in _ENV_PRESET_IMAGE_SOURCE_TYPES:
            raise ValidationError('spec_json.image_source_type 不受支持')
        spec['image_source_type'] = image_source_type
    for field_name, max_length in (
        ('image_name', 255), ('image_tag', 256),
    ):
        if field_name in spec:
            spec[field_name] = parse_str(
                spec[field_name], f'spec_json.{field_name}', max_length=max_length,
                allow_blank=True,
            ).strip()
    if 'environment_variable_names' in spec:
        names = parse_str_list(
            spec['environment_variable_names'], 'spec_json.environment_variable_names',
            item_max_length=128, max_items=64,
        )
        if any(not _ENV_PRESET_ENV_NAME_RE.fullmatch(name) for name in names):
            raise ValidationError('spec_json.environment_variable_names 包含非法环境变量名')
        spec['environment_variable_names'] = names

    if kind != RunnerKind.VENV:
        return spec
    if spec.get('requirements_text') or spec.get('requirements_object_key'):
        architecture = spec.get('architecture') or spec.get('arch')
        if not isinstance(architecture, str) or architecture.strip().lower() in {'', 'any'}:
            raise ValidationError('请填写 venv 目标节点架构，例如 x86_64 或 aarch64')
        spec['architecture'] = architecture.strip().lower()
    if 'venv_persistent_home' in spec and spec['venv_persistent_home'] is not None:
        spec['venv_persistent_home'] = parse_bool(
            spec['venv_persistent_home'], 'spec_json.venv_persistent_home',
        )
    isolation = spec.get('isolation')
    if isolation is None:
        return spec
    if not isinstance(isolation, dict):
        raise ValidationError('spec_json.isolation 必须是 JSON 对象')
    if 'env_allowlist' in isolation:
        names = parse_str_list(
            isolation['env_allowlist'], 'spec_json.isolation.env_allowlist',
            item_max_length=128, max_items=64,
        )
        if any(not _ENV_PRESET_ENV_NAME_RE.fullmatch(name) for name in names):
            raise ValidationError('环境变量允许列表包含非法名称')
        reserved = [name for name in names if JobEnvNamespace.is_reserved(name)]
        if reserved:
            raise ValidationError(
                f'环境变量允许列表不能包含系统保留前缀 {JobEnvNamespace.RESERVED_PREFIX} 的变量：'
                + '、'.join(reserved)
            )
        isolation = {**isolation, 'env_allowlist': list(dict.fromkeys(names))}
        spec['isolation'] = isolation
    if 'allow_insecure_fallback' in isolation:
        allowed = parse_bool(
            isolation['allow_insecure_fallback'], 'spec_json.isolation.allow_insecure_fallback',
        )
        if allowed:
            if not actor.is_superuser:
                try:
                    ProjectAuthorizationRepository(data).require_admin(project_id, user_id=actor.user_id)
                except PermissionError as exc:
                    raise IDORError('仅项目管理员或所有者可以启用不安全回退') from exc
            # Runner 侧要求弱隔离回退必须携带审批凭据（fail-closed）。预设编辑
            # 本身已在此处校验了项目管理员权限，因此把该授权固化为审批标记，
            # 避免 UI 勾选后产出的 spec 缺少审批字段、直到任务派发时才在
            # Runner 层失败（表现为任务卡在排队/分配中）。
            isolation = dict(isolation)
            isolation.setdefault('fallback_approval_id', f'env-preset:{actor.user_id}:{project_id}')
            isolation.setdefault('fallback_approved_by_user_id', int(actor.user_id))
            spec = {**spec, 'isolation': isolation}
    return spec


def _validate_create(actor: ActorContext, *, name: str = '', kind: str) -> None:
    """校验创建入参：身份、名称与 Runner 类型合法。"""
    _require_actor(actor)
    if name and not name.strip():
        raise ValidationError('name 不能为空')
    if kind not in RunnerKind.ALL:
        raise ValidationError(f'kind 只能是 {sorted(RunnerKind.ALL)}')


def _raise_data_error(error: Exception) -> None:
    """把 SDK 数据层异常映射为插件异常类型后重抛。"""
    if isinstance(error, PluginConflictError):
        raise Conflict(str(error)) from error
    if isinstance(error, PluginValidationError):
        raise ValidationError(str(error)) from error
    raise error


def available_runner_kinds() -> list[str]:
    """只列出宿主当前加载并启用的 Runner；解析失败时禁止新建预设。"""
    from .. import _get_plugin

    try:
        plugin = _get_plugin()
        if plugin is not None:
            return [kind for kind in sorted(RunnerKind.ALL) if plugin.host_resolve_runner(kind)]
    except Exception as exc:
        Log.warning(f'[training-core] 运行器注册状态读取失败: {type(exc).__name__}')
    return []


def _require_available_runner(kind: str) -> None:
    """要求指定运行器类型已启用并注册，否则抛 ValidationError。"""
    if kind not in available_runner_kinds():
        raise ValidationError('当前运行环境类型未启用或尚未注册，请先启用相应的运行器插件')


def create_env_preset(
    actor: ActorContext, *, project_id: str, name: str, idempotency_key: str,
    kind: str = RunnerKind.DOCKER, spec_json: Optional[dict] = None, data=None,
) -> EnvPresetVersionDTO:
    """创建环境预设及其首个版本。

    Args:
        actor: 调用身份，须为项目成员。
        project_id: 项目标识符。
        name: 预设名称。
        idempotency_key: 幂等键。
        kind: Runner 类型（docker / venv）。
        spec_json: 可选的规格对象。
        data: 可选数据源。

    Returns:
        首个版本的 DTO。

    Raises:
        ValidationError: 名称、幂等键或 spec 非法。
        NotFound: 项目不存在。
        IDORError: 非项目成员。
    """
    _validate_create(actor, name=name, kind=kind)
    if not str(name or '').strip():
        raise ValidationError('name 不能为空')
    if not str(idempotency_key or '').strip():
        raise ValidationError('缺少 Idempotency-Key')
    client = _data(data)
    if not ProjectAccessRepository(client).exists(project_id):
        raise NotFound('项目不存在')
    _require_member(client, actor, project_id)
    _require_available_runner(kind)
    spec = _validate_spec_json(client, actor, project_id, kind, spec_json)
    try:
        record = EnvPresetRepository(client).create_preset(
            project_id=project_id, name=name.strip(), kind=kind, spec_json=spec,
            created_by_id=actor.user_id, idempotency_key=idempotency_key,
        )
    except Exception as error:
        _raise_data_error(error)
    from .wheelhouse import maybe_prepare_wheelhouse_for_version
    maybe_prepare_wheelhouse_for_version(actor, record)
    return _dto(record)


def create_env_preset_version(
    actor: ActorContext, *, preset_id: str, kind: str, spec_json: dict,
    idempotency_key: str, data=None,
) -> EnvPresetVersionDTO:
    """为既有环境预设创建新的不可变版本。

    Args:
        actor: 调用身份，须为预设所属项目成员。
        preset_id: 预设 ID。
        kind: Runner 类型。
        spec_json: 规格对象。
        idempotency_key: 幂等键。
        data: 可选数据源。

    Returns:
        新版本 DTO。

    Raises:
        NotFound: 预设不存在。
        ValidationError: 幂等键或 spec 非法。
    """
    _validate_create(actor, kind=kind)
    if not str(idempotency_key or '').strip():
        raise ValidationError('缺少 Idempotency-Key')
    client = _data(data)
    repository = EnvPresetRepository(client)
    preset = repository.get_preset(preset_id)
    if preset is None:
        raise NotFound('EnvPreset 不存在')
    _require_member(client, actor, preset.project_id)
    _require_available_runner(kind)
    spec = _validate_spec_json(client, actor, preset.project_id, kind, spec_json)
    record = repository.create_version(
        preset, kind=kind, spec_json=spec, created_by_id=actor.user_id,
        idempotency_key=idempotency_key,
    )
    from .wheelhouse import maybe_prepare_wheelhouse_for_version
    maybe_prepare_wheelhouse_for_version(actor, record)
    return _dto(record)


def request_env_preset_version(
    actor: ActorContext,
    *,
    preset_id: str,
    kind: str,
    spec_json: dict,
    idempotency_key: str,
    approval_token: str = '',
    data=None,
) -> dict:
    """审批通过后为环境预设创建新的不可变版本。"""
    _validate_create(actor, kind=kind)
    if not str(idempotency_key or '').strip():
        raise ValidationError('缺少幂等键')
    client = _data(data)
    repository = EnvPresetRepository(client)
    preset = repository.get_preset(preset_id)
    if preset is None:
        raise NotFound('EnvPreset 不存在')
    _require_member(client, actor, preset.project_id)
    _require_available_runner(kind)
    spec = _validate_spec_json(client, actor, preset.project_id, kind, spec_json)
    token = approval_token or env_preset_modify_token(
        preset_id, idempotency_key, actor.user_id,
    )
    from .approval_gate import STATUS_PENDING, request_approval

    decision = request_approval(
        operation='training.modify.envpreset',
        resource_id=str(preset_id),
        requester_user_id=actor.user_id,
        reason=f'修改 EnvPreset {preset.name}',
        urgency='normal',
        idempotency_token=token,
        pending_context={
            'resource_name': preset.name,
            'preset_id': str(preset_id),
            'project_id': preset.project_id,
            'kind': kind,
            'spec_json': spec,
            'idempotency_key': idempotency_key,
            'actor_is_superuser': actor.is_superuser,
        },
    )
    if decision.unavailable:
        return {
            'modified': False,
            'state': 'pending_approval_unavailable',
            'approval_id': decision.approval_id,
            'reason': decision.reason,
        }
    if decision.denied:
        raise IDORError(decision.reason or '环境预设修改被审批拒绝')
    if decision.status == STATUS_PENDING:
        return {
            'modified': False,
            'state': 'pending_approval',
            'approval_id': decision.approval_id,
        }
    if not decision.approved:
        return {
            'modified': False,
            'state': decision.status,
            'approval_id': decision.approval_id,
        }
    record = create_env_preset_version(
        actor,
        preset_id=str(preset_id),
        kind=kind,
        spec_json=spec,
        idempotency_key=idempotency_key,
        data=client,
    )
    return {
        'modified': True,
        'state': 'created',
        'approval_id': decision.approval_id,
        'version': _dto(record),
    }


def env_preset_modify_token(
    preset_id: str, idempotency_key: str, requester_user_id: int,
) -> str:
    """按预设、幂等键与申请人派生稳定的审批幂等令牌。"""
    return (
        'modify-envpreset:'
        + hashlib.sha256(
            f'{preset_id}:{idempotency_key}:{requester_user_id}'.encode(),
        ).hexdigest()[:32]
    )


def list_presets(
    actor: ActorContext,
    project_id: str,
    *,
    page: int = 1,
    page_size: int = 50,
    search: str = '',
    framework: str = '',
    archived: bool | None = None,
    status: str = '',
    data=None,
) -> EnvPresetPage:
    """分页列出项目的环境预设，附带最新版本、版本数与任务数。"""
    _require_actor(actor)
    client = _data(data)
    _require_member(client, actor, project_id)
    project_name = ProjectAccessRepository(client).name(project_id)
    repository = EnvPresetRepository(client)
    result = repository.list_presets(
        project_id,
        page=int(page),
        page_size=int(page_size),
        search=str(search or '').strip(),
        framework=str(framework or '').strip(),
        archived=archived,
        status=str(status or '').strip(),
    )
    preset_ids = [record.id for record in result.records]
    latest_versions = repository.latest_versions_for_presets(preset_ids)
    version_counts = repository.version_counts_by_preset(preset_ids)
    version_index = repository.preset_version_index(preset_ids)
    return replace(
        result,
        project_name=project_name,
        latest_versions=latest_versions,
        version_counts=version_counts,
        other_version_status_counts=repository.other_version_status_counts(latest_versions, version_index),
        job_counts=repository.job_counts_by_preset(preset_ids, version_index=version_index),
        statuses=repository.preset_statuses(result.records, latest_versions),
    )


def list_preset_versions(
    actor: ActorContext, preset_id: str, *, page: int = 1, page_size: int = 50,
    project_id: str | None = None, data=None,
) -> EnvPresetVersionPage:
    """按预设自身归属校验访问，并返回指定页的不可变版本。"""
    _require_actor(actor)
    client = _data(data)
    repository = EnvPresetRepository(client)
    preset = repository.get_preset(preset_id)
    if preset is None:
        raise NotFound('EnvPreset 不存在')
    _require_member(client, actor, preset.project_id)
    if project_id is not None:
        try:
            project_matches = UUID(preset.project_id) == UUID(project_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValidationError('preset_id 不属于指定项目') from exc
        if not project_matches:
            raise ValidationError('preset_id 不属于指定项目')
    return repository.list_versions(preset_id, page=int(page), page_size=int(page_size))


def _resolve_record(actor: ActorContext, version_id: str, *, data=None) -> EnvPresetVersionRecord:
    """解析环境预设版本记录并校验项目成员身份。"""
    _require_actor(actor)
    client = _data(data)
    record = EnvPresetRepository(client).get_version(version_id)
    if record is None:
        raise NotFound('EnvPreset 版本不存在')
    _require_member(client, actor, record.project_id)
    return record


def resolve_version(actor: ActorContext, version_id: str, *, data=None) -> EnvPresetVersionDTO:
    """按 ID 解析环境预设版本并返回 DTO。"""
    return _dto(_resolve_record(actor, version_id, data=data))


def resolve_version_for_runner(actor: ActorContext, version_id: str, *, data=None) -> EnvPresetVersionDTO:
    """为 Runner 解析版本：docker 缺镜像时补项目默认镜像，venv 补 wheelhouse。"""
    client = _data(data)
    record = _resolve_record(actor, version_id, data=client)
    spec = dict(record.spec_json)
    if record.kind == RunnerKind.DOCKER and not str(spec.get('docker_image') or '').strip():
        project = client.repository('Project').list(DataQuery(
            filters=(DataFilter('id', 'eq', record.project_id),), page_size=1,
            select=('default_image',),
        ))
        if project.records:
            default_image = str(project.records[0].fields.get('default_image') or '').strip()
            if default_image:
                spec['docker_image'] = default_image
    elif record.kind == RunnerKind.VENV:
        from .wheelhouse import enrich_spec_for_runner
        spec = enrich_spec_for_runner(record, spec)
    return EnvPresetVersionDTO(
        id=record.id, preset_id=record.preset_id, project_id=record.project_id,
        version=record.version, kind=record.kind, spec_json=spec,
        created_by_id=record.created_by_id, created_at=record.created_at,
    )


def _gate_decision(*, operation, resource_id, requester_user_id, reason, token, ctx):
    """请求审批门决策并归一化为 (outcome, payload) 二元组。"""
    from .approval_gate import STATUS_PENDING, request_approval
    decision = request_approval(
        operation=operation, resource_id=str(resource_id), requester_user_id=requester_user_id,
        reason=reason, urgency='high', idempotency_token=token, pending_context=ctx,
    )
    if decision.unavailable:
        return 'unavailable', {'deleted': False, 'state': 'pending_approval_unavailable', 'approval_id': decision.approval_id, 'reason': decision.reason}
    if decision.denied:
        raise ApprovalRejected(decision.reason or '删除请求被审批拒绝')
    if decision.status == STATUS_PENDING:
        return 'pending', {'deleted': False, 'state': 'pending_approval', 'approval_id': decision.approval_id}
    if not decision.approved:
        return 'other', {'deleted': False, 'state': decision.status, 'approval_id': decision.approval_id}
    return 'approved', decision


def delete_env_preset(actor: ActorContext, preset_id: str, *, approval_token: str = '', data=None) -> dict:
    """经审批门删除环境预设。

    Args:
        actor: 调用身份，须为项目管理员。
        preset_id: 预设 ID。
        approval_token: 可选的审批幂等令牌。
        data: 可选数据源。

    Returns:
        含 ``deleted``、``state`` 与 ``approval_id`` 的结果字典。

    Raises:
        NotFound: 预设不存在。
        IDORError: 非项目管理员。
        ApprovalRejected: 删除请求被审批拒绝。
    """
    _require_actor(actor)
    client = _data(data)
    repository = EnvPresetRepository(client)
    preset = repository.get_preset(preset_id)
    if preset is None:
        raise NotFound('EnvPreset 不存在')
    _require_admin(client, actor, preset.project_id)
    outcome, payload = _gate_decision(
        operation='training.delete.envpreset', resource_id=preset_id,
        requester_user_id=actor.user_id, reason=f'删除 EnvPreset {preset.name}',
        token=approval_token or f'delete-envpreset:{preset_id}',
        ctx={
            'preset_id': preset_id,
            'resource_name': preset.name,
            'project_id': preset.project_id,
            'actor_is_superuser': actor.is_superuser,
        },
    )
    if outcome != 'approved':
        return payload
    repository.delete_preset(
        preset, approval_id=payload.approval_id, actor_user_id=actor.user_id,
    )
    return {'deleted': True, 'state': 'deleted', 'approval_id': payload.approval_id, 'preset_id': preset_id}


def delete_env_preset_version(
    actor: ActorContext, version_id: str, *, approval_token: str = '', data=None,
) -> dict:
    """经审批门删除环境预设的单个版本。

    Args:
        actor: 调用身份，须为项目管理员。
        version_id: 版本 ID。
        approval_token: 可选的审批幂等令牌。
        data: 可选数据源。

    Returns:
        含 ``deleted``、``state`` 与 ``approval_id`` 的结果字典。

    Raises:
        NotFound: 版本不存在。
        IDORError: 非项目管理员。
        ApprovalRejected: 删除请求被审批拒绝。
    """
    _require_actor(actor)
    client = _data(data)
    repository = EnvPresetRepository(client)
    version = repository.get_version(version_id)
    if version is None:
        raise NotFound('EnvPreset 版本不存在')
    _require_admin(client, actor, version.project_id)
    outcome, payload = _gate_decision(
        operation='training.delete.envpreset_version', resource_id=version_id,
        requester_user_id=actor.user_id, reason=f'删除 EnvPreset 版本 {version_id}',
        token=approval_token or f'delete-envpreset-version:{version_id}',
        ctx={
            'version_id': version_id,
            'resource_name': str(version.version),
            'preset_id': version.preset_id,
            'project_id': version.project_id,
            'actor_is_superuser': actor.is_superuser,
        },
    )
    if outcome != 'approved':
        return payload
    repository.delete_version(
        version, approval_id=payload.approval_id, actor_user_id=actor.user_id,
    )
    return {'deleted': True, 'state': 'deleted', 'approval_id': payload.approval_id, 'version_id': version_id}


__all__ = (
    'create_env_preset', 'create_env_preset_version', 'list_presets',
    'env_preset_modify_token', 'list_catalog_container_images',
    'list_ready_container_images', 'list_preset_versions',
    'request_env_preset_version',
    'resolve_version',
    'resolve_version_for_runner', 'delete_env_preset', 'delete_env_preset_version',
)
