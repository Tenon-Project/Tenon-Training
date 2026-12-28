"""模型注册表服务门面的声明式数据操作实现。"""

from __future__ import annotations

import uuid

from src.plugin_sdk import Log
from src.plugin_sdk.errors import PluginConflictError, PluginPermissionError, PluginUnavailableError, PluginNotFoundError
from src.plugin_sdk.runtime import get_actor_user_id
from src.plugin_sdk.services.business_approval import BusinessApprovalDecision

from ..dtos import ActorContext
from ..exceptions import Conflict, Forbidden, IDORError, NotFound, ValidationError, UpstreamUnavailable
from ..repositories.artifacts import ArtifactRepository
from ..repositories.job_queries import JobQueryRepository
from ..repositories.model_registry import ModelRegistryRepository, ModelPromotionRecord
from ..repositories.model_registry_context import (
    build_model_version_context,
    build_model_version_list_summary,
)
from ..repositories.tracking_run_reads import TrackingRunReadRepository
from .identity import user_summary_map
from . import model_registry as facade

_PROMOTION_TERMINAL_CONFLICT_MESSAGES = {
    'rejected': '该转换的既有晋级请求已被拒绝，请确认后重新提交',
    'expired': '该转换的既有晋级请求已过期，请确认后重新提交',
}


def repo() -> ModelRegistryRepository:
    """返回模型注册表声明式仓储。"""
    return ModelRegistryRepository(facade._get_plugin().ctx.data)


def _review_promotion_approval(
    promotion: ModelPromotionRecord, *, decision: str, actor_user_id: int, reason: str = '', submit_pending: bool = True,
    step_up_token: str = '', step_up_method: str = 'totp',
) -> BusinessApprovalDecision:
    """通过 Guard 业务审批处理模型晋级，禁止继承或替换其他审批人身份。"""
    if decision not in {'approved', 'rejected'} or get_actor_user_id(default=None) != actor_user_id:
        raise IDORError()
    if not promotion.approval_id:
        raise UpstreamUnavailable(code='training.model.approval_unavailable')
    try:
        client = facade._get_plugin().ctx.business_approval
        result = client.status(promotion.approval_id, any_requester=True)
        if result.approval_id != promotion.approval_id:
            raise TypeError('approval decision receipt is invalid')
        expected_operation = (
            f'training.model.promote:{promotion.from_stage}->{promotion.to_stage}'
        )
        context = result.pending_context
        if (
            result.operation != expected_operation
            or result.resource_id != promotion.version_id
            or result.requester_user_id != promotion.requested_by_user_id
            or str(context.get('project_id') or promotion.project_id) != promotion.project_id
            or str(context.get('version_id') or promotion.version_id) != promotion.version_id
        ):
            raise IDORError('审批绑定与晋级对象不一致')
        if not submit_pending:
            return _promotion_decision(result, actor_user_id)
        if result.pending:
            result = client.decide(
                promotion.approval_id,
                approved=decision == 'approved',
                note=reason,
                **({'step_up_token': step_up_token, 'step_up_method': step_up_method} if step_up_token else {}),
            )
    except PluginPermissionError as error:
        message = str(error)
        Log.warning(
            f"[training-core] model promotion approval permission denied "
            f"promotion_id={promotion.id} approval_id={promotion.approval_id} "
            f"actor={actor_user_id}: {message}"
        )
        if message == '当前用户不在本阶段审批人范围内':
            raise IDORError(message) from error
        if message in {'该审批需要二次验证', '二次验证失败'}:
            code = 'step_up_required' if message == '该审批需要二次验证' else 'step_up_invalid'
            raise Forbidden(message, code=f'training.model.{code}') from error
        if message == '审批绑定已损坏':
            raise Conflict('审批绑定已损坏，请重新申请', code='training.model.approval_conflict') from error
        raise Forbidden('当前账号无法处理此审批', code='training.model.approval_denied') from error
    except PluginConflictError as error:
        raise Conflict(code='training.model.approval_conflict') from error
    except (PluginUnavailableError, PluginNotFoundError, ValueError, TypeError, RuntimeError) as error:
        raise UpstreamUnavailable(code='training.model.approval_unavailable') from error
    if result.unavailable:
        raise UpstreamUnavailable(code='training.model.approval_unavailable')
    mapped = _promotion_decision(result, actor_user_id)
    if mapped.status == 'pending':
        raise Conflict(code='training.model.approval_pending')
    if mapped.status != decision:
        raise Conflict(code='training.model.approval_conflict')
    return mapped


def _promotion_decision(
    result: BusinessApprovalDecision,
    actor_user_id: int,
) -> BusinessApprovalDecision:
    """把 Guard 公共状态映射为模型晋级审批状态。"""
    status = 'pending'
    if result.approved:
        status = 'approved'
    elif result.denied:
        status = 'rejected'
    return BusinessApprovalDecision(
        approval_id=result.approval_id,
        status=status,
        resolution_note=result.resolution_note or result.reason,
        resolved_by_user_id=result.resolved_by_user_id or (actor_user_id if status != 'pending' else 0),
    )


def visible_model(actor: ActorContext, project_id: str, model_id: str):
    """校验项目访问权后读取注册模型；不存在时抛 NotFound。"""
    facade._authorize_project(actor, project_id)
    value = repo().model(model_id, project_id)
    if value is None:
        raise NotFound('注册模型不存在')
    return value


def visible_version(actor: ActorContext, project_id: str, version_id: str):
    """校验项目访问权后读取模型版本；不存在时抛 NotFound。"""
    facade._authorize_project(actor, project_id)
    value = repo().version(version_id, project_id)
    if value is None:
        raise NotFound('模型版本不存在')
    return value


def resolve_model_project_id(actor: ActorContext, model_id: str) -> str:
    """由模型 ID 解析项目并校验访问权；不存在时抛 NotFound。"""
    value = repo().model(model_id)
    if value is None:
        raise NotFound('注册模型不存在')
    facade._authorize_project(actor, value.project_id)
    return value.project_id


def resolve_version_project_id(actor: ActorContext, version_id: str) -> str:
    """由版本 ID 解析项目并校验访问权；不存在时抛 NotFound。"""
    value = repo().version(version_id)
    if value is None:
        raise NotFound('模型版本不存在')
    facade._authorize_project(actor, value.project_id)
    return value.project_id


def resolve_promotion_project_id(actor: ActorContext, request_id: str) -> str:
    """由晋级请求 ID 解析项目并校验访问权；不存在时抛 NotFound。"""
    value = repo().promotion(request_id)
    if value is None:
        raise NotFound('晋级请求不存在')
    facade._authorize_project(actor, value.project_id)
    return value.project_id


def create_registered_model(
    actor: ActorContext, project_id: str, *, name: str, description: str = '',
    visibility: str = 'project',
):
    """创建项目级注册模型；名称项目内唯一。"""
    facade._authorize_project(actor, project_id)
    name_clean = facade._validate_name(name)
    if len(description) > facade.MAX_DESCRIPTION_LENGTH:
        raise ValidationError(f'description 长度不能超过 {facade.MAX_DESCRIPTION_LENGTH}')
    if visibility not in {'private', 'project', 'public'}:
        raise ValidationError('visibility 非法')
    try:
        row = repo().create_model({
            'project_id': project_id, 'name': name_clean, 'description': description,
            'owner_user_id': actor.user_id, 'visibility': visibility, 'archived': False,
        })
    except (ValueError, PluginConflictError) as exc:
        raise ValidationError(str(exc)) from exc
    facade._emit_registry_audit(
        'training.model.registered', actor,
        f'model_id={row.id} project_id={project_id} name={name_clean}',
    )
    return facade._registered_model_to_response(row)


def list_registered_models(
    actor: ActorContext, project_id: str, *, include_archived: bool = False,
):
    """列出项目注册模型，附各模型最新版本摘要与所有者显示名。"""
    facade._authorize_project(actor, project_id)
    repository = repo()
    models = repository.models(project_id, include_archived=include_archived)
    latest_by_model = {}
    for version in repository.versions_for_project(project_id):
        current = latest_by_model.get(version.registered_model_id)
        if current is None or (version.version, version.id) > (current.version, current.id):
            latest_by_model[version.registered_model_id] = version
    data = facade._get_plugin().ctx.data
    owner_summaries = user_summary_map(row.owner_user_id for row in models)
    result = []
    for row in models:
        payload = facade._registered_model_to_response(row)
        owner_summary = owner_summaries.get(int(row.owner_user_id or 0), {})
        payload['owner_display_name'] = str(owner_summary.get('display_name') or '')
        latest = latest_by_model.get(row.id)
        payload["latest_version"] = (
            build_model_version_list_summary(latest, data) if latest is not None else None
        )
        result.append(payload)
    return result


def get_registered_model(actor: ActorContext, project_id: str, model_id: str):
    """读取单个注册模型。"""
    return facade._registered_model_to_response(visible_model(actor, project_id, model_id))


def update_registered_model(
    actor: ActorContext, project_id: str, model_id: str, *, description: str | None = None,
    visibility: str | None = None, archived: bool | None = None,
    expected_updated_at: str | None = None,
):
    """更新注册模型的描述、可见性或归档标记；支持乐观并发令牌。"""
    row = visible_model(actor, project_id, model_id)
    facade._assert_expected_updated_at(row, expected_updated_at)
    changes = {}
    if description is not None:
        if len(description) > facade.MAX_DESCRIPTION_LENGTH:
            raise ValidationError(f'description 长度不能超过 {facade.MAX_DESCRIPTION_LENGTH}')
        changes['description'] = description
    if visibility is not None:
        if visibility not in {'private', 'project', 'public'}:
            raise ValidationError('visibility 非法')
        changes['visibility'] = visibility
    if archived is not None:
        if type(archived) is not bool:
            raise ValidationError('archived 必须是布尔值')
        changes['archived'] = archived
    if changes:
        try:
            row = repo().update_model(row, **changes)
        except PluginConflictError as exc:
            raise Conflict('资源已被其他请求修改，请刷新后重试') from exc
    facade._emit_registry_audit(
        'training.model.updated', actor, f'model_id={model_id} project_id={project_id}',
    )
    return facade._registered_model_to_response(row)


def delete_registered_model(
    actor: ActorContext, project_id: str, model_id: str,
    *, expected_updated_at: str | None = None,
) -> None:
    """删除注册模型及其整棵子树（版本、别名、签名、卡片等）。"""
    row = visible_model(actor, project_id, model_id)
    facade._assert_expected_updated_at(row, expected_updated_at)
    try:
        repo().delete_model_tree(row)
    except PluginConflictError as exc:
        raise Conflict('资源已被其他请求修改，请刷新后重试') from exc
    facade._emit_registry_audit(
        'training.model.deleted', actor, f'model_id={model_id} project_id={project_id}',
    )


def _source_identifier(value: object, field: str) -> str | None:
    """严格规范模型版本来源引用，避免把任意字符串持久化为 UUID 关系。"""
    if value in (None, ''):
        return None
    if not isinstance(value, str):
        raise ValidationError(f'{field} 必须是 UUID 字符串')
    try:
        return str(uuid.UUID(value.strip()))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValidationError(f'{field} 必须是有效 UUID') from exc


def _same_reference(left: object, right: object) -> bool:
    """按 UUID 语义比较两个引用；无法解析时退回字符串比较。"""
    try:
        return uuid.UUID(str(left)) == uuid.UUID(str(right))
    except (AttributeError, TypeError, ValueError):
        return str(left) == str(right)


def _validate_source_references(
    project_id: str,
    *,
    source_run_id: object,
    source_job_id: object,
    source_artifact_id: object,
    source_model_version_id: object,
) -> tuple[str | None, str | None, str | None, str | None]:
    """在注册版本写入前校验所有血缘引用的存在性和项目归属。"""
    run_id = _source_identifier(source_run_id, 'source_run_id')
    job_id = _source_identifier(source_job_id, 'source_job_id')
    artifact_id = _source_identifier(source_artifact_id, 'source_artifact_id')
    legacy_version_id = _source_identifier(source_model_version_id, 'source_model_version_id')
    data = facade._get_plugin().ctx.data
    jobs = JobQueryRepository(data)
    tracking = TrackingRunReadRepository(data)
    artifacts = ArtifactRepository(data)

    job = jobs.get(job_id) if job_id else None
    if job_id and (job is None or not _same_reference(job.project_id, project_id)):
        raise IDORError('来源任务不存在或不属于当前项目')

    run = tracking.get_for_project(project_id, run_id) if run_id else None
    if run_id and run is None:
        raise IDORError('来源 Run 不存在或不属于当前项目')
    if run is not None and run.job_id:
        run_job = jobs.get(run.job_id)
        if run_job is None or not _same_reference(run_job.project_id, project_id):
            raise IDORError('来源 Run 关联的任务不存在或不属于当前项目')
        if job_id and not _same_reference(run.job_id, job_id):
            raise ValidationError('source_run_id 与 source_job_id 不匹配')
        if job is None:
            job_id = str(run.job_id)

    artifact = artifacts.artifact(artifact_id) if artifact_id else None
    if artifact_id and (artifact is None or not _same_reference(artifact.project_id, project_id)):
        raise IDORError('来源制品不存在或不属于当前项目')
    if artifact is not None:
        artifact_job = jobs.get(artifact.job_id)
        if artifact_job is None or not _same_reference(artifact_job.project_id, project_id):
            raise IDORError('来源制品关联的任务不存在或不属于当前项目')
        if job_id and not _same_reference(artifact.job_id, job_id):
            raise ValidationError('source_artifact_id 与 source_job_id 不匹配')
        if job_id is None:
            job_id = str(artifact.job_id)

    legacy_version = artifacts.model_version(legacy_version_id) if legacy_version_id else None
    if legacy_version_id and (
        legacy_version is None
        or not _same_reference(legacy_version.project_id, project_id)
    ):
        raise IDORError('来源模型版本不存在或不属于当前项目')
    if legacy_version is not None:
        legacy_job = jobs.get(legacy_version.job_id)
        legacy_artifact = artifacts.artifact(legacy_version.artifact_id)
        if (
            legacy_job is None
            or not _same_reference(legacy_job.project_id, project_id)
            or legacy_artifact is None
            or not _same_reference(legacy_artifact.project_id, project_id)
        ):
            raise IDORError('来源模型版本关联资源不存在或不属于当前项目')
        if job_id and not _same_reference(legacy_version.job_id, job_id):
            raise ValidationError('source_model_version_id 与 source_job_id 不匹配')
        if artifact_id and not _same_reference(legacy_version.artifact_id, artifact_id):
            raise ValidationError('source_model_version_id 与 source_artifact_id 不匹配')
        if job_id is None:
            job_id = str(legacy_version.job_id)
        if artifact_id is None:
            artifact_id = str(legacy_version.artifact_id)

    return run_id, job_id, artifact_id, legacy_version_id


def _version_object_key(project_id: str, job_id: str | None, artifact_id: str | None, supplied: str) -> str:
    """从可见的源产物解析下载对象，禁止用别的对象冒充该产物。"""
    from .artifacts import _validate_object_key
    if not artifact_id:
        if str(supplied or '').startswith('guarded/'):
            raise IDORError('保护产物必须绑定可见来源产物')
        return _validate_object_key(supplied) if supplied else ''
    artifact = ArtifactRepository(facade._get_plugin().ctx.data).artifact(artifact_id)
    if artifact is None or not _same_reference(artifact.project_id, project_id):
        raise NotFound('来源产物不可用')
    if job_id and not _same_reference(artifact.job_id, job_id):
        raise IDORError('来源产物与任务不匹配')
    if supplied and supplied != artifact.object_key:
        raise ValidationError('object_key 与来源产物不匹配')
    return _validate_object_key(artifact.object_key) if artifact.object_key else ''


def create_model_version(
    actor: ActorContext, project_id: str, model_id: str, *, source_run_id=None,
    source_job_id=None, source_artifact_id=None, source_model_version_id=None,
    status='draft', stage='none', description='', object_key='', lineage=None,
):
    """创建模型版本：校验血缘引用与对象键后写入，版本号自增。"""
    facade._authorize_project(actor, project_id)
    facade._validate_status(status)
    facade._validate_stage(stage)
    if len(description) > facade.MAX_DESCRIPTION_LENGTH:
        raise ValidationError(f'description 长度不能超过 {facade.MAX_DESCRIPTION_LENGTH}')
    source_run_id, source_job_id, source_artifact_id, source_model_version_id = (
        _validate_source_references(
            project_id,
            source_run_id=source_run_id,
            source_job_id=source_job_id,
            source_artifact_id=source_artifact_id,
            source_model_version_id=source_model_version_id,
        )
    )
    object_key = _version_object_key(project_id, source_job_id, source_artifact_id, object_key)
    try:
        row, replay = repo().create_version(model_id, project_id, {
            'source_run_id': source_run_id or None, 'source_job_id': source_job_id or None,
            'source_artifact_id': source_artifact_id or None,
            'source_model_version_id': source_model_version_id or None,
            'status': status, 'stage': stage, 'description': description,
            'object_key': object_key, 'lineage_json': dict(lineage or {}),
            'created_by_user_id': actor.user_id,
        })
    except (ValueError, PluginConflictError) as exc:
        raise Conflict(str(exc)) from exc
    if row is None:
        raise NotFound('注册模型不存在或已归档')
    if not replay:
        facade._emit_registry_audit(
            'training.model.version.created', actor,
            f'version_id={row.id} model_id={model_id} project_id={project_id}',
        )
    return facade._version_to_response(row)


def list_model_versions(actor, project_id, model_id, *, stage=None, status=None):
    """列出模型版本，可按 stage / status 过滤。"""
    visible_model(actor, project_id, model_id)
    if stage is not None:
        facade._validate_stage(stage)
    if status is not None:
        facade._validate_status(status)
    return [facade._version_to_response(row) for row in repo().versions(
        model_id, project_id, stage=stage, status=status,
    )]


def get_model_version(actor, project_id, version_id):
    """读取模型版本详情，附对象存储状态与血缘上下文。"""
    row = visible_version(actor, project_id, version_id)
    from .artifacts import probe_stored_object_status
    safe_key = _version_object_key(project_id, row.source_job_id, row.source_artifact_id, row.object_key)
    artifact = ArtifactRepository(facade._get_plugin().ctx.data).artifact(row.source_artifact_id) if row.source_artifact_id else None
    object_status = probe_stored_object_status(safe_key, artifact=artifact) if safe_key else 'missing'
    return {
        **facade._version_to_response(row),
        'object_status': object_status,
        'context': build_model_version_context(row, facade._get_plugin().ctx.data),
    }


def get_model_version_download_url(actor, project_id, version_id, *, expires_seconds=900):
    """签发模型版本下载地址。

    受保护产物走流式下载路径（不暴露直链）；普通对象返回预签名 URL。

    Args:
        actor: 调用身份。
        project_id: 项目 ID。
        version_id: 版本 ID。
        expires_seconds: 预签名有效期。

    Returns:
        含 ``download_url`` / ``object_key`` / ``expires_seconds`` 的字典。

    Raises:
        Conflict: 版本未绑定可下载对象。
        IDORError: 保护产物来源不匹配。
    """
    row = visible_version(actor, project_id, version_id)
    from .artifacts import _artifact_storage, _validate_download_expires, require_stored_object
    expires = _validate_download_expires(expires_seconds)
    safe_key = _version_object_key(project_id, row.source_job_id, row.source_artifact_id, row.object_key)
    if not safe_key:
        raise Conflict('模型版本未绑定可下载对象', code='training.model.object_unbound')
    from .guarded_artifact_read import is_guarded, manifest, download_path
    if is_guarded(safe_key):
        artifact = ArtifactRepository(facade._get_plugin().ctx.data).artifact(row.source_artifact_id)
        if artifact is None or not _same_reference(artifact.project_id, project_id) or artifact.object_key != safe_key:
            raise IDORError('保护产物来源不匹配')
        manifest(_artifact_storage(), artifact)
        return {**facade._version_to_response(row), 'object_key':safe_key,
                'download_url':download_path('model-versions',row.id),'expires_seconds':min(expires,600),
                'download_mode':'guarded_stream'}
    require_stored_object(safe_key)
    return {
        **facade._version_to_response(row),
        'object_key': safe_key,
        'download_url': _artifact_storage().presigned_get(safe_key, expires_seconds=expires),
        'expires_seconds': expires,
    }


def transition_stage(
    actor, project_id, version_id, *, to_stage, reason='', approval_token='',
    expected_updated_at=None,
):
    """转换版本 stage；高风险转换（staging→prod、prod→archived）走审批。"""
    row = visible_version(actor, project_id, version_id)
    facade._assert_expected_updated_at(row, expected_updated_at)
    target = facade._validate_stage(to_stage)
    if row.stage == target:
        return facade._version_to_response(row)
    transition = (row.stage, target)
    if transition in facade.HIGH_RISK_TRANSITIONS:
        return high_risk_transition(actor, row, target, reason, approval_token)
    try:
        row = repo().transition_and_emit(row, to_stage=target, actor_user_id=actor.user_id)
    except PluginConflictError as exc:
        raise Conflict('资源已被其他请求修改，请刷新后重试') from exc
    facade._emit_registry_audit(
        'training.model.version.stage_transitioned', actor,
        f'version_id={version_id} project_id={project_id} {transition[0]}->{target}',
    )
    return facade._version_to_response(row)


def _promotion_values(actor, version, from_stage, to_stage, key, state, reason, approval_id):
    """组装晋级请求行的持久化字段字典。"""
    return {
        'version_id': version.id, 'registered_model_id': version.registered_model_id,
        'project_id': version.project_id, 'from_stage': from_stage, 'to_stage': to_stage,
        'state': state, 'reason': reason, 'requested_by_user_id': actor.user_id,
        'approved_by_user_id': actor.user_id if state == 'approved' else 0,
        'approval_id': approval_id, 'idempotency_key': key, 'resolved_at': None,
    }


def high_risk_transition(actor, version, to_stage, reason, approval_token):
    """高风险 stage 转换：创建/复用晋级请求并联动审批门控。

    按 approval_token 幂等：既有 pending 请求继续走审批决议；已终态
    （rejected/expired）且未携带新令牌时抛 Conflict，引导确认后重提。

    Args:
        actor: 调用身份。
        version: 模型版本记录。
        to_stage: 目标 stage。
        reason: 转换原因。
        approval_token: 审批幂等令牌。

    Returns:
        版本或晋级请求的响应字典。

    Raises:
        Conflict: 幂等键冲突、请求终态或审批状态不一致。
        NotFound: 模型版本不存在。
        IDORError: 审批被拒绝。
    """
    from .approval_gate import STATUS_PENDING, request_approval
    key = approval_token or f'promotion:{version.id}:{version.stage}->{to_stage}'
    existing = repo().promotion_by_token(version.id, key)
    if existing is not None:
        if (existing.project_id, existing.version_id, existing.from_stage, existing.to_stage) != (
            version.project_id, version.id, version.stage, to_stage,
        ):
            raise Conflict(code='training.model.approval_conflict')
        if existing.state == 'approved':
            raise Conflict(code='training.model.approval_conflict')
        if existing.state == 'pending':
            reviewed = _review_promotion_approval(existing, decision='approved', actor_user_id=actor.user_id, submit_pending=False)
            if reviewed.status == 'pending':
                return facade._promotion_request_to_response(existing)
            if reviewed.status not in {'approved', 'rejected', 'expired'}:
                raise Conflict(code='training.model.approval_conflict')
            try:
                result = repo().resolve_promotion(existing, state=reviewed.status,
                    actor_user_id=reviewed.resolved_by_user_id, reason=reviewed.resolution_note or existing.reason,
                    promote=reviewed.status == 'approved')
            except PluginConflictError as error:
                raise Conflict(code='training.model.approval_conflict') from error
            if result is None:
                raise NotFound('模型版本不存在')
            resolved, updated = result
            return facade._version_to_response(updated) if reviewed.status == 'approved' else facade._promotion_request_to_response(resolved)
        # 既有请求已终态（rejected/expired）且未携带新的 approval_token：
        # 同一幂等键不能静默复用陈旧请求（UI 会把 200 误报为提交成功），
        # 也无需再走宿主审批（重放语义无意义）。返回 409 冲突，
        # UI 引导用户确认重提并携带新的 approval_token。
        raise Conflict(_PROMOTION_TERMINAL_CONFLICT_MESSAGES.get(existing.state, '该转换的既有晋级请求已结束，请确认后重新提交'))
    decision = request_approval(
        operation=f'training.model.promote:{version.stage}->{to_stage}',
        resource_id=version.id, requester_user_id=actor.user_id,
        reason=reason or f'模型版本 {version.id} 从 {version.stage} 晋级到 {to_stage}',
        urgency='high', idempotency_token=key,
        pending_context={
            'project_id': version.project_id,
            'version_id': version.id,
            'from_stage': version.stage,
            'to_stage': to_stage,
            'idempotency_key': key,
            'reason': reason,
            'actor_is_superuser': bool(actor.is_superuser),
        },
    )
    state = decision.status
    if decision.denied:
        state = 'rejected'
    elif decision.approved:
        state = 'pending'
    elif decision.status == STATUS_PENDING:
        state = 'pending'
    promo, _ = repo().create_promotion(_promotion_values(
        actor, version, version.stage, to_stage, key, state,
        str(decision.reason or reason or ''), decision.approval_id or '',
    ))
    if decision.denied:
        raise IDORError(decision.reason or '晋级请求被审批拒绝')
    if decision.approved:
        reviewed = _review_promotion_approval(promo, decision='approved', actor_user_id=actor.user_id)
        try:
            result = repo().resolve_promotion(promo, state='approved', actor_user_id=reviewed.resolved_by_user_id, promote=True)
        except PluginConflictError as error:
            raise Conflict(code='training.model.approval_conflict') from error
        if result is None:
            raise NotFound('模型版本不存在')
        _promotion, updated = result
        return facade._version_to_response(updated)
    return facade._promotion_request_to_response(promo)


def list_aliases(actor, project_id, model_id):
    """列出模型的全部别名。"""
    visible_model(actor, project_id, model_id)
    return [facade._alias_to_response(row) for row in repo().aliases(model_id, project_id)]


def set_alias(
    actor, project_id, model_id, *, alias, version_id, expected_updated_at=None,
):
    """设置别名指向的版本；已存在时校验乐观并发令牌。"""
    facade._authorize_project(actor, project_id)
    alias_clean = facade._validate_alias(alias)
    version_id = _source_identifier(version_id, 'version_id')
    if not version_id:
        raise ValidationError('version_id 为必填字段')
    current = repo().alias(model_id, project_id, alias_clean)
    if current is not None:
        facade._assert_expected_updated_at(current, expected_updated_at)
    try:
        row = repo().set_alias(
            model_id=model_id, project_id=project_id, alias=alias_clean,
            version_id=version_id, actor_user_id=actor.user_id,
            expected_version=current.version if current is not None else None,
        )
    except PluginConflictError as exc:
        raise Conflict('资源已被其他请求修改，请刷新后重试') from exc
    if row is None:
        raise NotFound('模型版本不存在')
    facade._emit_registry_audit(
        'training.model.alias.set', actor,
        f'model_id={model_id} project_id={project_id} alias={alias_clean} version_id={version_id}',
    )
    return facade._alias_to_response(row)


def delete_alias(actor, project_id, model_id, alias, *, expected_updated_at=None):
    """删除模型别名。"""
    facade._authorize_project(actor, project_id)
    row = repo().alias(model_id, project_id, alias)
    if row is None:
        raise NotFound('别名不存在')
    facade._assert_expected_updated_at(row, expected_updated_at)
    try:
        repo().delete_alias(row)
    except PluginConflictError as exc:
        raise Conflict('资源已被其他请求修改，请刷新后重试') from exc


def get_signature(actor, project_id, version_id):
    """读取模型版本签名；未设置时返回 None。"""
    facade._authorize_project(actor, project_id)
    row = repo().signature(version_id, project_id)
    return None if row is None else facade._signature_to_response(row)


def set_signature(
    actor, project_id, version_id, *, inputs=None, outputs=None, params=None,
    examples_artifact_id=None, expected_updated_at=None,
):
    """设置或更新模型版本签名（输入/输出/参数与示例产物）。"""
    facade._authorize_project(actor, project_id)
    visible_version(actor, project_id, version_id)
    validated_inputs, validated_outputs, validated_params = facade._validate_signature_fields(
        inputs, outputs, params,
    )
    current = repo().signature(version_id, project_id)
    if current is not None:
        facade._assert_expected_updated_at(current, expected_updated_at)
    try:
        row = repo().set_signature(current, {
            'version_id': version_id, 'project_id': project_id,
            'inputs_json': validated_inputs, 'outputs_json': validated_outputs,
            'params_json': validated_params,
            'examples_artifact_id': examples_artifact_id or None,
            'created_by_user_id': current.created_by_user_id if current else actor.user_id,
            'updated_by_user_id': actor.user_id,
        })
    except PluginConflictError as exc:
        raise Conflict('资源已被其他请求修改，请刷新后重试') from exc
    facade._emit_registry_audit(
        'training.model.signature.set', actor,
        f'version_id={version_id} project_id={project_id}',
    )
    return facade._signature_to_response(row)


def get_model_card(actor, project_id, version_id):
    """读取模型卡片；未设置时返回 None。"""
    facade._authorize_project(actor, project_id)
    row = repo().card(version_id, project_id)
    return None if row is None else facade._card_to_response(row)


def set_model_card(
    actor, project_id, version_id, *, body_md='', risks=None, intended_use=None,
    limitations=None, expected_updated_at=None,
):
    """设置或更新模型卡片（Markdown 正文、风险、用途与限制）。"""
    facade._authorize_project(actor, project_id)
    visible_version(actor, project_id, version_id)
    if len(body_md) > facade.MAX_BODY_MD_LENGTH:
        raise ValidationError(f'body_md 长度不能超过 {facade.MAX_BODY_MD_LENGTH}')
    current = repo().card(version_id, project_id)
    if current is not None:
        facade._assert_expected_updated_at(current, expected_updated_at)
    try:
        row = repo().set_card(current, {
            'version_id': version_id, 'project_id': project_id, 'body_md': body_md,
            'risks_json': list(risks or []), 'intended_use_json': dict(intended_use or {}),
            'limitations_json': list(limitations or []), 'updated_by_user_id': actor.user_id,
        })
    except PluginConflictError as exc:
        raise Conflict('资源已被其他请求修改，请刷新后重试') from exc
    facade._emit_registry_audit(
        'training.model.card.set', actor, f'version_id={version_id} project_id={project_id}',
    )
    return facade._card_to_response(row)


def list_promotion_requests(actor, project_id, *, version_id=None, state=None):
    """列出晋级请求，可按版本与状态过滤。"""
    facade._authorize_project(actor, project_id)
    if state is not None and state not in facade.PROMOTION_STATES:
        raise ValidationError(f'illegal state: {state!r}')
    return [facade._promotion_request_to_response(row) for row in repo().promotions(
        project_id, version_id=version_id, state=state,
    )]


def get_promotion_request(actor, project_id, request_id):
    """读取单个晋级请求。"""
    facade._authorize_project(actor, project_id)
    row = repo().promotion(request_id, project_id)
    if row is None:
        raise NotFound('晋级请求不存在')
    return facade._promotion_request_to_response(row)


def approve_promotion_request(
    actor, project_id, request_id, *, expected_updated_at=None,
    step_up_token: str = '', step_up_method: str = 'totp',
):
    """批准晋级请求：经 Guard 审批决议后执行版本晋级。"""
    facade._authorize_project(actor, project_id)
    row = repo().promotion(request_id, project_id)
    if row is None:
        raise NotFound('晋级请求不存在')
    facade._assert_expected_updated_at(row, expected_updated_at)
    decision = _review_promotion_approval(
        row, decision='approved', actor_user_id=actor.user_id,
        **({'step_up_token': step_up_token, 'step_up_method': step_up_method} if step_up_token else {}),
    )
    try:
        result = repo().resolve_promotion(
            row, state='approved', actor_user_id=decision.resolved_by_user_id, promote=True,
        )
    except PluginConflictError as exc:
        raise Conflict(str(exc)) from exc
    if result is None:
        raise NotFound('模型版本不存在')
    updated, _version = result
    facade._emit_registry_audit(
        'training.model.promotion.approved', actor,
        f'request_id={request_id} version_id={row.version_id} project_id={project_id}',
    )
    return facade._promotion_request_to_response(updated)


def reject_promotion_request(
    actor, project_id, request_id, *, reason='', expected_updated_at=None,
    step_up_token: str = '', step_up_method: str = 'totp',
):
    """拒绝晋级请求：经 Guard 审批决议后记录拒绝原因。"""
    facade._authorize_project(actor, project_id)
    row = repo().promotion(request_id, project_id)
    if row is None:
        raise NotFound('晋级请求不存在')
    facade._assert_expected_updated_at(row, expected_updated_at)
    decision = _review_promotion_approval(
        row, decision='rejected', actor_user_id=actor.user_id, reason=reason,
        **({'step_up_token': step_up_token, 'step_up_method': step_up_method} if step_up_token else {}),
    )
    try:
        result = repo().resolve_promotion(
            row, state='rejected', actor_user_id=decision.resolved_by_user_id,
            reason=decision.resolution_note or row.reason, promote=False,
        )
    except PluginConflictError as exc:
        raise Conflict(str(exc)) from exc
    if result is None:
        raise NotFound('模型版本不存在')
    updated, _version = result
    facade._emit_registry_audit(
        'training.model.promotion.rejected', actor,
        f'request_id={request_id} version_id={row.version_id} project_id={project_id}',
    )
    return facade._promotion_request_to_response(updated)
