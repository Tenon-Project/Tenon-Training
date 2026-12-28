"""training-core 各服务共享的内部辅助函数。

这些辅助函数避免在每个服务中重复模型访问与 DTO 转换。它们自身不做任何
插件权限检查——每个公开服务入口才是权限闸门。
"""
from __future__ import annotations

from src.plugin_sdk.optional_member import read_optional_member
import hashlib
import json
import uuid as uuid_mod
from decimal import Decimal
from typing import Iterable, Optional

from src.plugin_sdk import Log

from ..repro_bundle import public_repro_bundle
from ..dtos import (
    BudgetSnapshotDTO,
    DatasetVersionDTO,
    EnvPresetVersionDTO,
    ExperimentDTO,
    ProjectDTO,
    TrainingJobDTO,
    UserPoolDTO,
)


def to_uuid_str(value) -> str:
    """将 UUID 或任意值规范为字符串。"""
    if isinstance(value, uuid_mod.UUID):
        return str(value)
    return str(value)


def to_decimal(value) -> Decimal:
    """转换为 Decimal；None 视为 0。"""
    if isinstance(value, Decimal):
        return value
    if value is None:
        return Decimal('0')
    return Decimal(str(value))


def maybe_decimal(value) -> Optional[Decimal]:
    """可空转换：None 保持 None，其余转 Decimal。"""
    if value is None:
        return None
    return to_decimal(value)


def _display_name(summary: object) -> str:
    """从用户摘要映射中提取显示名，兼容多种键名。"""
    if not isinstance(summary, dict):
        return ''
    return str(
        summary.get('userName')
        or summary.get('username')
        or summary.get('display_name')
        or summary.get('realName')
        or summary.get('real_name')
        or ''
    )


def user_display_names(user_ids: Iterable[object]) -> dict[int, str]:
    """批量解析用户显示名；无权或异常用户保留为空串而不阻断列表。"""
    normalized_ids: list[int] = []
    for value in user_ids:
        try:
            user_id = int(value)
        except (TypeError, ValueError):
            continue
        if user_id > 0 and user_id not in normalized_ids:
            normalized_ids.append(user_id)
    if not normalized_ids:
        return {}
    from .. import get_user_summaries

    summaries = get_user_summaries(normalized_ids)
    return {
        user_id: _display_name(summaries.get(user_id))
        for user_id in normalized_ids
    }


def user_display_name(user_id: object) -> str:
    """单用户兼容入口，实际复用批量 users port。"""
    try:
        normalized_user_id = int(user_id)
    except (TypeError, ValueError):
        return ''
    if normalized_user_id <= 0:
        return ''
    return user_display_names((normalized_user_id,)).get(normalized_user_id, '')


def project_to_dto(row) -> ProjectDTO:
    """将项目 ORM 行转换为 ProjectDTO。"""
    from ..resource_pool_bindings import stored_pool_bindings
    slug=read_optional_member(row, lambda member: member.default_resource_pool_slug, '') or ""
    name=read_optional_member(row, lambda member: member.default_resource_pool_name, '') or ""
    return ProjectDTO(
        id=to_uuid_str(row.id),
        name=row.name,
        slug=row.slug or '',
        description=row.description or '',
        owner_user_id=int(row.owner_user_id),
        group_id=int(row.group_id) if row.group_id is not None else None,
        budget_source_user_id=int(row.budget_source_user_id),
        pool_total_gpu_hours=to_decimal(row.pool_total_gpu_hours),
        pool_used_gpu_hours=to_decimal(row.pool_used_gpu_hours),
        pool_reserved_gpu_hours=to_decimal(row.pool_reserved_gpu_hours),
        agent_auto_approve_threshold_gpu_hours=maybe_decimal(row.agent_auto_approve_threshold_gpu_hours),
        archived=bool(row.archived),
        over_committed=bool(row.over_committed),
        default_image=row.default_image or '',
        default_resource_pool_slug=slug, default_resource_pool_name=name,
        default_resource_pools=stored_pool_bindings(read_optional_member(row, lambda member: member.default_resource_pools_json, None), slug, name),
        created_by_id=int(row.created_by_id),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def user_pool_to_dto(row) -> UserPoolDTO:
    """将用户资源池 ORM 行转换为 UserPoolDTO。"""
    return UserPoolDTO(
        user_id=int(row.user_id),
        total_gpu_hours_per_month=maybe_decimal(row.total_gpu_hours_per_month),
        last_reset_at=row.last_reset_at,
        used_this_cycle=to_decimal(row.used_this_cycle),
        reserved_this_cycle=to_decimal(row.reserved_this_cycle),
    )


def experiment_to_dto(row) -> ExperimentDTO:
    """将实验 ORM 行转换为 ExperimentDTO。"""
    return ExperimentDTO(
        id=to_uuid_str(row.id),
        project_id=to_uuid_str(row.project_id),
        name=row.name,
        description=row.description or '',
        created_by_id=int(row.created_by_id),
        git_repo=row.git_repo or '',
        git_commit_sha=row.git_commit_sha or '',
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def env_version_to_dto(row) -> EnvPresetVersionDTO:
    """将环境预设版本 ORM 行转换为 EnvPresetVersionDTO。"""
    return EnvPresetVersionDTO(
        id=to_uuid_str(row.id),
        preset_id=to_uuid_str(row.preset_id),
        project_id=to_uuid_str(row.project_id),
        version=int(row.version),
        kind=row.kind,
        spec_json=row.spec_json if isinstance(row.spec_json, dict) else (json.loads(row.spec_json) if row.spec_json else {}),
        created_by_id=int(row.created_by_id),
        created_at=row.created_at,
    )


def dataset_version_to_dto(row) -> DatasetVersionDTO:
    """将数据集版本 ORM 行转换为 DatasetVersionDTO。"""
    return DatasetVersionDTO(
        id=to_uuid_str(row.id),
        dataset_id=to_uuid_str(row.dataset_id),
        project_id=to_uuid_str(row.project_id),
        version=row.version,
        content_hash=row.content_hash,
        manifest_object_key=row.manifest_object_key or '',
        total_size_bytes=int(row.total_size_bytes or 0),
        source_uri=row.source_uri,
        branch_id=row.branch_id or '',
        parent_version_id=row.parent_version_id or '',
        created_by_id=int(row.created_by_id),
        created_at=row.created_at,
    )


def _json_value(field_value, default):
    """解析 JSON 字段：None/空回退默认值，字符串则反序列化。"""
    if field_value is None:
        return default
    if isinstance(field_value, (dict, list)):
        return field_value
    if isinstance(field_value, str) and field_value:
        return json.loads(field_value)
    return default


def job_to_dto(row) -> TrainingJobDTO:
    """将训练任务 ORM 行转换为 TrainingJobDTO（含 JSON 字段解析与归一化）。"""
    dataset_ids = _json_value(row.dataset_version_ids_json, [])
    args = _json_value(row.args_json, [])
    env_vars = _json_value(row.env_vars_json, {})
    secret_refs = _json_value(row.secret_refs_json, [])
    secret_bindings = _json_value(row.secret_bindings_json, [])
    service_endpoints = _json_value(row.service_endpoints_json, [])
    gpu_request = _json_value(row.gpu_request_json, {})
    node_constraint = _json_value(row.node_constraint_json, {})
    repro_bundle = public_repro_bundle(_json_value(row.repro_bundle_json, {}))
    assigned_nodes = _json_value(row.assigned_node_uuids_json, [])
    assigned_allocs = _json_value(row.assigned_gpu_alloc_ids_json, [])
    retry_failure_types = _json_value(row.auto_retry_failure_types_json, [])
    return TrainingJobDTO(
        id=to_uuid_str(row.id),
        experiment_id=to_uuid_str(row.experiment_id),
        project_id=to_uuid_str(row.project_id),
        name=str(row.name or ''),
        name_source=str(row.name_source or 'auto'),
        submitted_by_user_id=int(row.submitted_by_user_id),
        submitted_via=row.submitted_via,
        agent_session_id=row.agent_session_id or None,
        source_workspace_id=(
            to_uuid_str(row.source_workspace_id)
            if row.source_workspace_id
            else None
        ),
        parent_job_id=to_uuid_str(row.parent_job_id) if row.parent_job_id else None,
        derived_from_job_id=to_uuid_str(row.derived_from_job_id) if row.derived_from_job_id else None,
        clone_source_job_id=to_uuid_str(row.clone_source_job_id) if row.clone_source_job_id else None,
        retry_attempt=int(row.retry_attempt or 0),
        lineage_kind=row.lineage_kind or 'original',
        auto_retry_enabled=bool(row.auto_retry_enabled),
        auto_retry_max_attempts=int(row.auto_retry_max_attempts or 0),
        auto_retry_backoff_seconds=int(row.auto_retry_backoff_seconds or 0),
        auto_retry_failure_types=tuple(str(item) for item in retry_failure_types),
        auto_retry_exhausted_at=row.auto_retry_exhausted_at,
        failure_type=row.failure_type or '',
        failure_reason=row.failure_reason or '',
        resume_checkpoint_id=to_uuid_str(row.resume_checkpoint_id) if row.resume_checkpoint_id else None,
        state=row.state,
        priority=int(row.priority),
        version=int(row.version),
        gpu_request_json=gpu_request,
        node_constraint_json=node_constraint,
        estimated_gpu_hours=to_decimal(row.estimated_gpu_hours),
        reserved_gpu_hours=to_decimal(row.reserved_gpu_hours),
        actual_gpu_hours=maybe_decimal(row.actual_gpu_hours),
        max_runtime_seconds=int(row.max_runtime_seconds),
        env_preset_version_id=to_uuid_str(row.env_preset_version_id),
        code_snapshot_id=(to_uuid_str(row.code_snapshot_id) if row.code_snapshot_id else None),
        dataset_version_ids=tuple(str(x) for x in dataset_ids),
        entrypoint=row.entrypoint or '',
        args=tuple(args),
        env_vars=env_vars,
        secret_refs=tuple(str(item) for item in secret_refs),
        secret_bindings=tuple(
            {
                'env_name': str(item.get('env_name') or ''),
                'secret_ref': str(item.get('secret_ref') or ''),
            }
            for item in secret_bindings
            if isinstance(item, dict)
        ),
        service_endpoints=tuple(
            dict(item) for item in service_endpoints if isinstance(item, dict)
        ),
        working_dir=row.working_dir or '',
        timeout_seconds=int(row.timeout_seconds or 0),
        repro_bundle=repro_bundle,
        assigned_node_uuids=tuple(str(x) for x in assigned_nodes),
        assigned_gpu_alloc_ids=tuple(str(x) for x in assigned_allocs),
        runner_exec_handle=row.runner_exec_handle or None,
        runner_kind=row.runner_kind or None,
        submitted_at=row.submitted_at,
        started_at=row.started_at,
        finished_at=row.finished_at,
        exit_code=int(row.exit_code) if row.exit_code is not None else None,
        archived_at=row.archived_at,
        archived_by_user_id=(
            int(row.archived_by_user_id)
            if row.archived_by_user_id is not None
            else None
        ),
        idempotency_key=row.idempotency_key or None,
    )


def build_budget_snapshot(project, user_pool=None) -> BudgetSnapshotDTO:
    """由项目与用户资源池组装预算快照 DTO。"""
    proj_dto = project_to_dto(project)
    user_dto = user_pool_to_dto(user_pool) if user_pool is not None else None
    return BudgetSnapshotDTO(
        project_id=proj_dto.id,
        pool_total_gpu_hours=proj_dto.pool_total_gpu_hours,
        pool_used_gpu_hours=proj_dto.pool_used_gpu_hours,
        pool_reserved_gpu_hours=proj_dto.pool_reserved_gpu_hours,
        pool_remaining_gpu_hours=proj_dto.pool_remaining_gpu_hours,
        over_committed=proj_dto.over_committed,
        agent_auto_approve_threshold_gpu_hours=proj_dto.agent_auto_approve_threshold_gpu_hours,
        user_pool=user_dto,
    )


def user_is_project_member(project_id, user_id: int) -> bool:
    """判断用户是否为项目所有者或成员；插件不可用时返回 False。"""
    if not user_id:
        return False
    from .. import _get_plugin
    from ..repositories.project_management import ProjectManagementRepository

    plugin = _get_plugin()
    if plugin is None:
        return False
    repository = ProjectManagementRepository(plugin.ctx.data)
    project = repository.project(str(project_id))
    return bool(
        project is not None
        and (
            project.owner_user_id == int(user_id)
            or repository.member(str(project_id), int(user_id)) is not None
        )
    )


def user_is_project_admin(project_id, user_id: int, *, allow_superuser: bool = False) -> bool:
    """判断用户是否为项目管理员（所有者或 owner/admin 角色成员）。"""
    if not user_id:
        return False
    from .. import _get_plugin
    from ..repositories.project_management import ProjectManagementRepository

    plugin = _get_plugin()
    if plugin is None:
        return False
    repository = ProjectManagementRepository(plugin.ctx.data)
    project = repository.project(str(project_id))
    if project is None:
        return False
    if project.owner_user_id == int(user_id):
        return True
    member = repository.member(str(project_id), int(user_id))
    return member is not None and member.role in ('owner', 'admin')


def compute_env_digest(env_vars: dict, args: Iterable[str], image_digest: str, dataset_hashes: Iterable[str]) -> str:
    """计算环境配置规范化摘要（SHA-256），用于环境复用与缓存键。"""
    canonical = json.dumps(
        {
            'env_vars': env_vars or {},
            'args': list(args or ()),
            'image_digest': image_digest or '',
            'dataset_hashes': sorted(dataset_hashes or ()),
        },
        sort_keys=True,
        separators=(',', ':'),
    )
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def compute_estimated_gpu_hours(gpu_count: int, max_runtime_seconds: int) -> Decimal:
    """按 GPU 数与最长运行时长估算 GPU·小时（微秒级精度）。"""
    seconds = Decimal(max_runtime_seconds)
    hours = seconds / Decimal(3600)
    return (Decimal(gpu_count) * hours).quantize(Decimal('0.000001'))


def effective_gpu_count(gpu_request: dict, node_constraint: dict | None = None) -> int:
    """计算任务实际占用的 GPU 数，支持每节点 GPU 数乘以集群节点数。

    CPU 任务（``kind == 'cpu'``）不申请 GPU 设备，占用恒为 0。
    """
    request = gpu_request or {}
    if request.get('kind') == 'cpu':
        return 0
    gpu_counts = (node_constraint or {}).get('gpu_counts')
    if gpu_counts:
        return sum(gpu_counts.values())
    per_node = int(request.get('count', 0) or 0)
    raw_nodes = (node_constraint or {}).get('node_uuids') or ()
    node_count = len({str(node).strip() for node in raw_nodes if str(node).strip()})
    return per_node * max(1, node_count)


# max_runtime_seconds 为 0 表示不限运行时长，执行层不会强制超时。
# 这类任务无法按运行时长估算 GPU 小时，预留预算时改用一个可配置的默认时长
# （配置键 ``default_runtime_seconds_for_budget``，缺省 86400s 即 24 小时）。
# 这保证预算预检/预留仍有意义，结算时按实际 GPU·小时多退少补（settle 已是事后口径）。
DEFAULT_BUDGET_RUNTIME_SECONDS = 86400


def resolve_budget_runtime_seconds(max_runtime_seconds: int) -> int:
    """将任务 max_runtime_seconds 映射为预算预估用的运行时长（秒）。

    - 正数：原样返回（有限运行时长，预估即真实上限）。
    - 0/None：返回 ``default_runtime_seconds_for_budget`` 配置值（默认 24h），
      仅供预留预算估算，不改变任务的实际「无限制」语义。
    """
    if max_runtime_seconds:
        return int(max_runtime_seconds)
    cfg_value = DEFAULT_BUDGET_RUNTIME_SECONDS
    try:
        from .. import _get_plugin
        plugin = _get_plugin()
        if plugin is not None:
            raw = plugin.get_config('default_runtime_seconds_for_budget', cfg_value)
            if raw:
                cfg_value = int(raw)
    except Exception as exc:
        Log.warning(f'[training-core/common] 读取默认预算运行时配置失败: {exc}')
    if cfg_value <= 0:
        cfg_value = DEFAULT_BUDGET_RUNTIME_SECONDS
    return cfg_value


def compute_reserved_gpu_hours(gpu_count: int, max_runtime_seconds: int) -> Decimal:
    """提交时预留的 GPU·小时。

    无限制任务（max_runtime_seconds=0）使用可配置默认时长估算预留，
    与 ``compute_estimated_gpu_hours`` 区分以表达「预估上限」与「预留占用」的差异。
    """
    budget_seconds = resolve_budget_runtime_seconds(max_runtime_seconds)
    return compute_estimated_gpu_hours(gpu_count, budget_seconds)


__all__ = (
    'to_uuid_str',
    'to_decimal',
    'maybe_decimal',
    'project_to_dto',
    'user_pool_to_dto',
    'experiment_to_dto',
    'env_version_to_dto',
    'dataset_version_to_dto',
    'job_to_dto',
    'build_budget_snapshot',
    'user_is_project_member',
    'user_is_project_admin',
    'compute_env_digest',
    'compute_estimated_gpu_hours',
    'effective_gpu_count',
    'resolve_budget_runtime_seconds',
    'compute_reserved_gpu_hours',
)
