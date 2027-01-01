"""训练任务 HTTP 视图：提交、取消、查询与列表。"""
from __future__ import annotations

from src.plugin_sdk.optional_member import read_optional_member
import re

from ..artifact_delivery import parse_artifact_outputs

from src.plugin_sdk.http import HttpRequest, HttpResponse, JsonResponse

from ..exceptions import TrainingCoreError, ValidationError
from ..models import SubmittedVia
from ..serializers import (
    enforce_field_shape,
    parse_int,
    parse_json_object,
    parse_optional_str,
    parse_optional_uuid,
    parse_repro_bundle,
    parse_str,
    parse_str_list,
    parse_uuid_list,
    parse_gpu_request,
    parse_job_node_constraint,
    parse_retry_policy,
)
from ..services import job_query as job_query_service
from ..services import log_ingest as log_ingest_service
from ..services import resource_series as resource_series_service
from ..services import submission as submission_service
from ..services import timeline as timeline_service
from ..services._common import job_to_dto
from ..services.identity import node_summary_map, user_summary, user_summary_map
from ..schemas.job_lists import parse_job_list_query
from . import _helpers as H
from .scheduler_facade import validate_visible_placement_nodes


def _dto_to_response(
    dto,
    *,
    submitted_by: dict[str, object] | None = None,
    include_node_summaries: bool = False,
    include_dataset_refs: bool = False,
    include_dataset_metadata: bool | None = None,
    diagnosis_summary: dict[str, object] | None = None,
):
    """把任务 DTO 序列化为 API 响应字典（含节点摘要、引用标签与诊断摘要）。"""
    node_summaries = node_summary_map(dto.assigned_node_uuids) if include_node_summaries else {}
    reference_labels = job_query_service._job_reference_labels(
        dto, include_dataset_metadata=(
            include_dataset_refs if include_dataset_metadata is None else include_dataset_metadata
        ),
    )
    if diagnosis_summary is None:
        diagnosis_summary = job_query_service.job_diagnosis_summaries((dto,))[str(dto.id)]
    return {
        'id': dto.id,
        'experiment_id': dto.experiment_id,
        'project_id': dto.project_id,
        'name': dto.name,
        'submitted_by_user_id': dto.submitted_by_user_id,
        'submitted_by': submitted_by or user_summary(dto.submitted_by_user_id),
        'submitted_via': dto.submitted_via,
        'agent_session_id': dto.agent_session_id,
        'parent_job_id': dto.parent_job_id,
        'derived_from_job_id': dto.derived_from_job_id,
        'clone_source_job_id': dto.clone_source_job_id,
        'retry_attempt': dto.retry_attempt,
        'lineage_kind': dto.lineage_kind,
        'auto_retry_enabled': dto.auto_retry_enabled,
        'auto_retry_max_attempts': dto.auto_retry_max_attempts,
        'auto_retry_backoff_seconds': dto.auto_retry_backoff_seconds,
        'auto_retry_failure_types': list(dto.auto_retry_failure_types),
        'auto_retry_exhausted_at': dto.auto_retry_exhausted_at.isoformat() if dto.auto_retry_exhausted_at else None,
        'failure_type': dto.failure_type,
        'failure_reason': dto.failure_reason,
        'resume_checkpoint_id': dto.resume_checkpoint_id,
        'state': dto.state,
        'priority': dto.priority,
        'version': dto.version,
        'gpu_request': dto.gpu_request_json,
        'node_constraint': dto.node_constraint_json,
        'estimated_gpu_hours': str(dto.estimated_gpu_hours),
        'reserved_gpu_hours': str(dto.reserved_gpu_hours),
        'actual_gpu_hours': (str(dto.actual_gpu_hours) if dto.actual_gpu_hours is not None else None),
        'max_runtime_seconds': dto.max_runtime_seconds,
        'env_preset_version_id': dto.env_preset_version_id,
        'env_preset_version_label': reference_labels['env_preset_version_label'],
        'env_preset_id': reference_labels['env_preset_id'],
        'dataset_version_ids': list(dto.dataset_version_ids),
        'dataset_version_labels': reference_labels['dataset_version_labels'],
        **({'dataset_version_refs': reference_labels['dataset_version_refs']} if include_dataset_refs else {}),
        'waiting_reason': diagnosis_summary.get('waiting_reason'),
        'diagnosis_available': diagnosis_summary['diagnosis_available'],
        'diagnosis_count': diagnosis_summary['diagnosis_count'],
        'diagnosis_severity': diagnosis_summary['diagnosis_severity'],
        'entrypoint': dto.entrypoint,
        'args': list(dto.args),
        'env_vars': dto.env_vars,
        'secret_refs': list(dto.secret_refs),
        'secret_ref_labels': reference_labels['secret_ref_labels'],
        'working_dir': dto.working_dir,
        'timeout_seconds': dto.timeout_seconds,
        'repro_bundle': {key: value for key, value in dto.repro_bundle.items() if key != 'code_snapshot'},
        'assigned_node_uuids': list(dto.assigned_node_uuids),
        'assigned_nodes': [
            node_summaries.get(node_uuid, {'uuid': node_uuid, 'name': node_uuid, 'online': False})
            for node_uuid in dto.assigned_node_uuids
        ],
        'assigned_gpu_alloc_ids': list(dto.assigned_gpu_alloc_ids),
        'runner_exec_handle': dto.runner_exec_handle,
        'runner_kind': dto.runner_kind,
        'submitted_at': dto.submitted_at.isoformat() if dto.submitted_at else None,
        'started_at': dto.started_at.isoformat() if dto.started_at else None,
        'finished_at': dto.finished_at.isoformat() if dto.finished_at else None,
        'exit_code': dto.exit_code,
        'archived_at': dto.archived_at.isoformat() if dto.archived_at else None,
        'archived_by_user_id': dto.archived_by_user_id,
        'idempotency_key': dto.idempotency_key,
    }


def submit_job(request: HttpRequest, experiment_id) -> JsonResponse:
    """提交训练任务：校验请求体与代码来源后委托 SubmissionService。

    Args:
        request: HTTP 请求。
        experiment_id: 目标实验 ID。

    Returns:
        201（新任务）或 200（幂等重放）的提交结果。
    """
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={
                'env_preset_version_id', 'dataset_version_ids', 'entrypoint', 'args', 'env_vars', 'working_dir',
                'gpu_request', 'node_constraint', 'priority', 'timeout_seconds', 'max_runtime_seconds',
                'repro_bundle', 'idempotency_key', 'submitted_via', 'agent_session_id', 'secret_refs',
                'retry_policy', 'name', 'code_snapshot_id', 'code_git_ref',
                'dataset_consumption_profile_id', 'outputs',
            },
            required={'env_preset_version_id', 'gpu_request', 'max_runtime_seconds', 'repro_bundle'},
        )
        code_snapshot_id = parse_optional_uuid(body.get('code_snapshot_id'), 'code_snapshot_id')
        code_git_ref = None
        if 'code_git_ref' in body:
            from ..services.code_refs import commit_sha
            raw_ref = body['code_git_ref']
            if type(raw_ref) is not dict or set(raw_ref) != {'repository_id', 'commit_sha'}:
                raise ValidationError('代码版本必须包含仓库和完整提交摘要')
            repository_id = parse_optional_uuid(raw_ref['repository_id'], 'code_git_ref.repository_id')
            if not repository_id or code_snapshot_id:
                raise ValidationError('只能选择一个代码来源')
            code_git_ref = {'repository_id': repository_id, 'commit_sha': commit_sha(raw_ref['commit_sha'])}
        env_preset_version_id = parse_str(body['env_preset_version_id'], 'env_preset_version_id', max_length=36)
        dataset_version_ids = tuple(parse_uuid_list(body.get('dataset_version_ids', []), 'dataset_version_ids'))
        dataset_consumption_profile_id = parse_optional_uuid(
            body.get('dataset_consumption_profile_id'),
            'dataset_consumption_profile_id',
        )
        entrypoint = parse_optional_str(body, 'entrypoint', max_length=500) or ''
        if not dataset_consumption_profile_id and not entrypoint:
            raise ValidationError('entrypoint 或 dataset_consumption_profile_id 至少提供一个')
        args = tuple(parse_str_list(body.get('args', []), 'args'))
        env_vars = parse_json_object(body.get('env_vars'), 'env_vars')
        secret_refs = tuple(parse_str_list(body.get('secret_refs', []), 'secret_refs', item_max_length=160, max_items=64))
        working_dir = parse_optional_str(body, 'working_dir', max_length=500) or ''
        gpu_request = parse_gpu_request(body['gpu_request'])
        node_constraint = parse_job_node_constraint(body.get('node_constraint'))
        priority = parse_int(body.get('priority', 0) or 0, 'priority', minimum=-1000, maximum=1000)
        timeout_seconds = parse_int(body.get('timeout_seconds', 0) or 0, 'timeout_seconds', minimum=0, maximum=7 * 24 * 3600)
        max_runtime_seconds = parse_int(body['max_runtime_seconds'], 'max_runtime_seconds', minimum=0, maximum=7 * 24 * 3600)
        repro_bundle_input = parse_repro_bundle(body['repro_bundle'])
        idempotency_key = parse_optional_str(body, 'idempotency_key', max_length=100)
        submitted_via = parse_optional_str(body, 'submitted_via', max_length=10) or SubmittedVia.HUMAN
        agent_session_id = parse_optional_str(body, 'agent_session_id', max_length=64)
        retry_policy = parse_retry_policy(body.get('retry_policy'))

        from ..services.experiment import get_experiment
        exp = get_experiment(actor, experiment_id)
        validate_visible_placement_nodes(request, str(exp.project_id), node_constraint.get('node_uuids', []))
        spec = submission_service.JobSpec(
            project_id=str(exp.project_id),
            experiment_id=str(experiment_id),
            name=parse_optional_str(body, 'name', max_length=200) or '',
            env_preset_version_id=env_preset_version_id,
            dataset_version_ids=dataset_version_ids,
            entrypoint=entrypoint,
            args=args,
            env_vars=env_vars,
            secret_refs=secret_refs,
            working_dir=working_dir,
            gpu_request=gpu_request,
            node_constraint=node_constraint,
            priority=priority,
            timeout_seconds=timeout_seconds,
            max_runtime_seconds=max_runtime_seconds,
            repro_bundle_input=repro_bundle_input,
            idempotency_key=idempotency_key,
            submitted_via=submitted_via,
            agent_session_id=agent_session_id,
            auto_retry_enabled=retry_policy['enabled'],
            auto_retry_max_attempts=retry_policy['max_attempts'],
            auto_retry_backoff_seconds=retry_policy['backoff_seconds'],
            auto_retry_failure_types=tuple(retry_policy['failure_types']),
            dataset_consumption_profile_id=dataset_consumption_profile_id,
            outputs=parse_artifact_outputs(body.get('outputs', [])),
            code_snapshot_id=code_snapshot_id,
            code_git_ref=code_git_ref,
        )
        result = submission_service.SubmissionService.submit(actor, spec)
        return H.json_response({
            'job_id': result.job_id,
            'state': result.state,
            'reserved_gpu_hours': str(result.reserved_gpu_hours),
            'estimated_gpu_hours': str(result.estimated_gpu_hours),
            'repro_bundle': {key: value for key, value in result.repro_bundle.items() if key != 'code_snapshot'},
            'submitted_at': result.submitted_at.isoformat() if result.submitted_at else None,
            'idempotency_replay': result.idempotency_replay,
        }, status=200 if result.idempotency_replay else 201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def cancel_job(request: HttpRequest, job_id) -> JsonResponse:
    """取消训练任务并返回最新状态。"""
    try:
        actor = H.require_actor(request)
        H.parse_request_body(request, allowed=set())
        dto = submission_service.cancel_job(actor, str(job_id))
        return H.json_response(_dto_to_response(
            dto,
            include_node_summaries=True,
            include_dataset_refs=H.has_permission(request, 'plugin.training-core.dataset.read'),
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def retry_job(request: HttpRequest, job_id) -> JsonResponse:
    """重试训练任务：可选覆盖优先级、时限与恢复检查点。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={
                'idempotency_key', 'priority', 'max_runtime_seconds', 'timeout_seconds',
                'resume_checkpoint_id',
            },
        )
        overrides = _parse_resubmit_overrides(body)
        _validate_resubmit_placement(request, actor, str(job_id))
        result = submission_service.retry_job(actor, str(job_id), **overrides)
        return H.json_response({
            'job_id': result.job_id,
            'state': result.state,
            'reserved_gpu_hours': str(result.reserved_gpu_hours),
            'estimated_gpu_hours': str(result.estimated_gpu_hours),
            'repro_bundle': {key: value for key, value in result.repro_bundle.items() if key != 'code_snapshot'},
            'submitted_at': result.submitted_at.isoformat() if result.submitted_at else None,
            'idempotency_replay': result.idempotency_replay,
        }, status=200 if result.idempotency_replay else 201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def clone_job(request: HttpRequest, job_id) -> JsonResponse:
    """克隆训练任务：允许覆盖执行规格后派生新任务。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={
                'idempotency_key', 'priority', 'max_runtime_seconds', 'timeout_seconds',
                'entrypoint', 'args', 'env_vars', 'working_dir', 'gpu_request',
                'node_constraint', 'dataset_version_ids', 'env_preset_version_id',
                'resume_checkpoint_id', 'secret_refs',
            },
        )
        overrides = _parse_resubmit_overrides(body, allow_spec_changes=True)
        _validate_resubmit_placement(request, actor, str(job_id), overrides.get('node_constraint'))
        result = submission_service.clone_job(actor, str(job_id), **overrides)
        return H.json_response({
            'job_id': result.job_id,
            'state': result.state,
            'reserved_gpu_hours': str(result.reserved_gpu_hours),
            'estimated_gpu_hours': str(result.estimated_gpu_hours),
            'repro_bundle': {key: value for key, value in result.repro_bundle.items() if key != 'code_snapshot'},
            'submitted_at': result.submitted_at.isoformat() if result.submitted_at else None,
            'idempotency_replay': result.idempotency_replay,
        }, status=200 if result.idempotency_replay else 201)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def _detail_allocations(dto, *, data=None) -> dict[str, object]:
    """项目授权、任务粒度的资源摘要；绝不暴露分配 ID。"""
    from src.plugin_sdk.data import DataFilter
    from ..scheduler.compute_resources import compute_reservations

    client = job_query_service._data(data)
    gpu_allocations = job_query_service.job_gpu_allocation_summaries(dto, data=client)
    rows = tuple(compute_reservations(client, DataFilter('job_id', 'eq', str(dto.id))))
    # 当前尝试的 active 预留优先；否则仅显示最终已分配节点的释放记录，不能将旧尝试累加。
    assigned_nodes = {str(node) for node in dto.assigned_node_uuids}
    active = [row for row in rows if row.fields['active']]
    selected = active or [row for row in rows if str(row.fields['node_uuid']) in assigned_nodes]
    compute_allocations = [
        {'cpu_cores': int(row.fields['cpu_count']), 'memory_bytes': int(row.fields['memory_bytes']),
         'state': 'active' if row.fields['active'] else 'released'}
        for row in selected
    ]
    return {'assigned_gpus': gpu_allocations, 'assigned_compute': compute_allocations}


_ENV_NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
_SENSITIVE_DISPLAY_NAME_RE = re.compile(
    r'(?:^|_)(?:TOKEN|SECRET|PASSWORD|PASSWD|PRIVATE_KEY|API_KEY|ACCESS_KEY|CREDENTIALS?|AUTHORIZATION)(?:_|$)', re.IGNORECASE,
)


def _secret_environment_names(dto, reference_labels=()) -> list[str]:
    """项目凭据引用不是展示名，尤其是遗留 UUID 形态；只回显合法环境变量名。"""
    names = set()
    for index, reference in enumerate(dto.secret_refs):
        label = reference_labels[index] if index < len(reference_labels) else None
        # A UUID-style reference is never exposed; an older direct env name can
        # be displayed only if it has the shape of a normal env variable name.
        candidate = str(label or reference or '')
        if _ENV_NAME_RE.fullmatch(candidate):
            names.add(candidate)
    for item in read_optional_member(dto, lambda member: member.secret_bindings, ()):
        candidate = str(item.get('env_name') or '')
        if _ENV_NAME_RE.fullmatch(candidate):
            names.add(candidate)
    return sorted(names)


def _detail_environment_projection(dto, reference_labels=()) -> dict[str, object]:
    """安全的公开详情视图；保持原始 DTO 与 runner/重提交 API 不变。"""
    hidden = set(_secret_environment_names(dto, reference_labels))
    ordinary = {}
    for name, value in dto.env_vars.items():
        if name in hidden or _SENSITIVE_DISPLAY_NAME_RE.search(name):
            hidden.add(name)
        else:
            ordinary[name] = value
    return {
        'env_vars': ordinary,
        'secret_env_names': sorted(hidden),
        # Preserve legacy response shape but do not expose opaque secret IDs or
        # duplicate them in the reproducibility bundle on this read endpoint.
        'secret_refs': [],
        'secret_ref_labels': [],
        'repro_bundle': {key: value for key, value in dto.repro_bundle.items()
                         if key not in {'code_snapshot', 'secret_refs', 'secret_bindings', 'env_vars'}},
    }


def get_job(request: HttpRequest, job_id) -> JsonResponse:
    """返回任务详情：资源分配、产出物、诊断、环境投影与生命周期时间戳。"""
    try:
        actor = H.require_actor(request)
        enforce_field_shape(dict(request.GET), allowed=set())
        dto = job_query_service.get_job(actor, str(job_id))
        from ..services.artifact_delivery import output_results, publication_pause_status

        experiment_names = (
            job_query_service.job_experiment_names((dto,))
            if H.has_permission(request, 'plugin.training-core.experiment.read') else {}
        )
        project_name = None
        try:
            project_row = job_query_service._data().repository('TrainingProject').get(str(dto.project_id))
            if project_row is not None:
                project_name = str(project_row.fields.get('name') or '').strip() or None
        except Exception:
            project_name = None
        response = {
            **_dto_to_response(
                dto,
                include_node_summaries=True,
                include_dataset_refs=H.has_permission(request, 'plugin.training-core.dataset.read'),
            ),
            'project_name': project_name,
            'experiment_name': experiment_names.get(str(dto.id)),
            'artifact_outputs': output_results(dto),
            **_detail_allocations(dto),
        }
        if H.has_permission(request, 'plugin.training-core.artifact.read'):
            response.update(publication_pause_status(dto))
        response['can_delete'] = False
        if H.has_permission(request, 'plugin.training-core.job.delete'):
            from ..services.job_deletion import job_delete_eligibility
            response['can_delete'], response['delete_block_reason'] = job_delete_eligibility(actor, str(job_id))
        response.update(_detail_environment_projection(dto, response.get('secret_ref_labels') or ()))
        from ..services.execution_phase import execution_phase_projection
        phase = execution_phase_projection(dto, data=job_query_service._data())
        response.update(phase)
        from ..services.lifecycle_timestamps import lifecycle_timestamps
        response['lifecycle_timestamps'] = lifecycle_timestamps(
            dto, data=job_query_service._data(), phase=phase['execution_phase'])
        # Legacy failed-before-launch records may have a synthesized start.
        response['started_at'] = phase['actual_started_at']
        if len(dto.node_constraint_json.get('node_uuids', ())) > 1 and dto.runner_exec_handle:
            from ..services.gang_executions import job_network_report
            from ..services.tracking import _data
            report = job_network_report(_data(), dto)
            if report is not None:
                response['distributed_network'] = report
                response['distributed_nodes'] = node_summary_map(dto.node_constraint_json['node_uuids'])
        return H.json_response(response)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_job_timeline(request: HttpRequest, job_id) -> JsonResponse:
    """返回任务时间线或事件流（view=timeline/events，支持分页）。"""
    try:
        actor = H.require_actor(request)
        enforce_field_shape(request.GET, allowed={'view', 'limit', 'page'})
        view = parse_optional_str(request.GET, 'view', max_length=20) or 'timeline'
        limit = parse_int(request.GET.get('limit', 50 if view == 'events' else 100), 'limit', minimum=1, maximum=100)
        page = parse_int(request.GET.get('page', 1), 'page', minimum=1, maximum=10000)
        return H.json_response(timeline_service.job_timeline(actor, str(job_id), view=view, limit=limit, page=page))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_job_resource_series(request: HttpRequest, job_id) -> JsonResponse:
    """返回当前用户可见任务的运行期资源曲线。

    只接受可选的 ``start_ts`` / ``end_ts`` / ``interval`` 查询参数；节点范围
    完全由任务分配决定，调用方不能指定节点。
    """
    try:
        actor = H.require_actor(request)
        enforce_field_shape(request.GET, allowed={'start_ts', 'end_ts', 'interval'})
        start_ts = parse_optional_str(request.GET, 'start_ts', max_length=32)
        end_ts = parse_optional_str(request.GET, 'end_ts', max_length=32)
        interval = parse_optional_str(request.GET, 'interval', max_length=8) or '1s'
        return H.json_response(resource_series_service.resource_series(
            actor,
            str(job_id),
            start_ts=start_ts or None,
            end_ts=end_ts or None,
            interval=interval,
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_job_metrics(request: HttpRequest, job_id) -> JsonResponse:
    """读取实际的任务指标，独立于 SDK tracking-run 是否存在。

    路由强制 job.read；Tracking 数据另需 tracking.read；成员与任务身份
    在共享查询服务中校验。
    """
    try:
        actor = H.require_actor(request)
        if not H.has_permission(request, 'plugin.training-core.tracking.read'):
            return H.error_response('无权读取训练指标', code='training.permission_denied', status=403)
        enforce_field_shape(request.GET, allowed={'metric_name', 'limit'})
        name = parse_optional_str(request.GET, 'metric_name', max_length=100) or None
        limit = parse_int(request.GET.get('limit', '5000'), 'limit', minimum=1, maximum=20000)
        rows = job_query_service.job_metrics(actor, str(job_id), metric_name=name, last_n=limit + 1)
        return H.json_response({
            'list': rows[-limit:], 'limit': limit, 'truncated': len(rows) > limit,
        })
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_job_log_stream_ticket(request: HttpRequest, job_id) -> JsonResponse:
    """签发当前用户可访问的 Job 实时日志 SSE 票据。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(request, allowed={'stream'})
        enforce_field_shape(dict(request.GET), allowed=set())
        return H.json_response(
            log_ingest_service.issue_job_log_stream_ticket(actor, str(job_id),
                stream=parse_optional_str(body, 'stream', max_length=20) or 'stdout'),
        )
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_job_telemetry_stream_ticket(request: HttpRequest, job_id) -> JsonResponse:
    """签发当前用户可访问的 Job 资源与指标实时 SSE 票据。"""
    try:
        actor = H.require_actor(request)
        H.parse_request_body(request, allowed=())
        enforce_field_shape(dict(request.GET), allowed=set())
        from ..services.job_telemetry_stream import issue_job_telemetry_stream_ticket
        return H.json_response(issue_job_telemetry_stream_ticket(actor, str(job_id)))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def _execution_view(job_id, action, **params):
    """Delegate protected log reads to a host that supports the shared viewer."""
    from .. import _get_plugin
    plugin = _get_plugin()
    try:
        client = plugin.ctx.business_logs
        view = client.execution_view
    except (AttributeError, RuntimeError):
        if action in {"metadata", "capture_status"}:
            return {}
        raise TrainingCoreError("历史日志查看器尚不可用", code="training.log_storage_unavailable", http_status=503)
    try:
        return view(job_id=str(job_id), action=action, **params)
    except PermissionError:
        if action in {"metadata", "capture_status"}:
            return {}
        raise TrainingCoreError("无权读取该任务执行的日志", code="training.forbidden", http_status=403)
    except ValueError as exc:
        if action == "capture_status":
            return {}
        raise ValidationError("历史日志参数无效") from exc
    except Exception as exc:
        if action in {"metadata", "capture_status"}:
            return {}
        raise TrainingCoreError("历史日志暂时不可用", code="training.log_storage_unavailable", http_status=503) from exc


def get_job_log_context(request: HttpRequest, job_id) -> JsonResponse:
    """按执行和受保护字节偏移返回上下文。"""
    try:
        H.require_actor(request)
        query = request.GET
        enforce_field_shape(query, allowed={"exec_handle_id", "stream", "byte_start", "before", "after", "refresh_index"})
        return H.json_response(_execution_view(
            job_id, "context", execution_id=parse_str(query.get("exec_handle_id"), "exec_handle_id", max_length=128),
            stream=parse_str(query.get("stream"), "stream", max_length=20),
            byte_start=parse_int(query.get("byte_start"), "byte_start", minimum=0, maximum=2**63-1),
            refresh_index=parse_int(query["refresh_index"], "refresh_index", minimum=0, maximum=2**31-1) if "refresh_index" in query else None,
            before=parse_int(query.get("before", 20), "before", minimum=0, maximum=100),
            after=parse_int(query.get("after", 20), "after", minimum=0, maximum=100),
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def get_job_log_history(request: HttpRequest, job_id) -> JsonResponse:
    """返回当前用户可见任务的有界历史日志尾部窗口。"""
    try:
        actor = H.require_actor(request)
        if "keyword" in request.GET:
            enforce_field_shape(request.GET, allowed={"exec_handle_id", "stream", "keyword", "limit", "direction"})
            if request.GET.get("direction", "newer") != "newer":
                raise ValidationError("检索方向无效")
            stream = parse_optional_str(request.GET, "stream", max_length=20)
            return H.json_response(_execution_view(
                job_id, "search", execution_id=parse_optional_str(request.GET, "exec_handle_id", max_length=128) or "",
                stream=None if stream in (None, "", "all") else stream,
                keyword=parse_str(request.GET.get("keyword"), "keyword", max_length=256),
                limit=parse_int(request.GET.get("limit", 100), "limit", minimum=1, maximum=1000),
            ))
        enforce_field_shape(
            request.GET,
            allowed={'stream', 'limit', 'max_bytes', 'exec_handle_id', 'before_seq', 'after_seq'},
        )
        stream = parse_optional_str(request.GET, 'stream', max_length=20) or 'stdout'
        exec_handle_id = parse_optional_str(request.GET, 'exec_handle_id', max_length=128) or ''
        limit = parse_int(
            request.GET.get('limit') or log_ingest_service.MAX_LOG_HISTORY_CHUNKS,
            'limit',
            minimum=1,
            maximum=log_ingest_service.MAX_LOG_HISTORY_CHUNKS,
        )
        max_bytes = parse_int(
            request.GET.get('max_bytes') or log_ingest_service.DEFAULT_LOG_HISTORY_BYTES,
            'max_bytes',
            minimum=log_ingest_service.MAX_LOG_CHUNK_READ_BYTES,
            maximum=log_ingest_service.MAX_LOG_HISTORY_BYTES,
        )
        before_seq = parse_int(request.GET['before_seq'], 'before_seq', minimum=0, maximum=2**31 - 1) if 'before_seq' in request.GET else None
        after_seq = parse_int(request.GET['after_seq'], 'after_seq', minimum=-1, maximum=2**31 - 1) if 'after_seq' in request.GET else None
        data = log_ingest_service.read_job_log_history(
            actor,
            str(job_id),
            stream=stream,
            limit=limit,
            max_bytes=max_bytes,
            exec_handle_id=exec_handle_id,
            before_seq=before_seq,
            after_seq=after_seq,
        )
        view_meta = {}
        if before_seq is None and after_seq is None:
            view_meta = _execution_view(job_id, "metadata", execution_id=exec_handle_id)
        elif after_seq is not None:
            view_meta = _execution_view(job_id, "capture_status", execution_id=exec_handle_id)
        page_coverage = data.get("coverage")
        data = {**data, **view_meta}
        if page_coverage and page_coverage != "complete" and data.get("coverage") == "complete":
            data["coverage"] = page_coverage
        return H.json_response(data)
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def export_job_logs(request: HttpRequest, job_id) -> HttpResponse | JsonResponse:
    """完整导出当前用户可见任务的日志；超限或读取失败不返回部分文件。"""
    try:
        actor = H.require_actor(request)
        enforce_field_shape(request.GET, allowed={'stream'})
        stream = parse_optional_str(request.GET, 'stream', max_length=20) or 'all'
        chunks = log_ingest_service.export_job_logs_stream(actor, str(job_id), stream=stream)
        safe_job_id = re.sub(r'[^A-Za-z0-9._-]+', '-', str(job_id)).strip('-') or 'logs'
        response = HttpResponse(chunks, content_type='text/plain; charset=utf-8')
        response['Content-Disposition'] = f'attachment; filename="job-{safe_job_id}-logs.txt"'
        response['X-Content-Type-Options'] = 'nosniff'
        response['Cache-Control'] = 'no-store'
        return response
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def resolve_job_diagnosis(request: HttpRequest, job_id, diagnosis_code) -> JsonResponse:
    """解决（关闭）任务失败诊断条目，支持幂等键与处理备注。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'idempotency_key', 'resolution_note'},
        )
        return H.json_response(timeline_service.resolve_job_diagnosis(
            actor,
            str(job_id),
            str(diagnosis_code),
            resolution_note=str(body.get('resolution_note') or ''),
            idempotency_key=str(body.get('idempotency_key') or ''),
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def replay_runner_cleanup_diagnosis(request: HttpRequest, job_id, diagnosis_code) -> JsonResponse:
    """请求对 runner cleanup 失败诊断执行受审批保护的清理重放。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={'idempotency_key', 'reason'},
        )
        return H.json_response(timeline_service.replay_runner_cleanup_for_diagnosis(
            actor,
            str(job_id),
            str(diagnosis_code),
            reason=str(body.get('reason') or ''),
            idempotency_key=str(body.get('idempotency_key') or ''),
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def _list_job_gpu_summaries(items, *, data=None) -> dict[str, list[dict[str, object]]]:
    """只读取已通过 RBAC 授权的页内 ID；保留最近一次分配，绝不展开全部重试历史。"""
    from src.plugin_sdk.data import DataFilter, DataQuery, DataSort, RelationPath
    from ..scheduler.repositories import GpuAllocationRecord, GpuDeviceRecord

    summaries = {str(item.id): [] for item in items}
    assigned = {str(item.id): set(map(str, item.assigned_gpu_alloc_ids)) for item in items}
    ids = sorted({allocation_id for values in assigned.values() for allocation_id in values})
    if not ids:
        return summaries
    # Exact current/last IDs usually total less than the page size. Chunk SQL IN
    # and relation expansion rather than issuing per-job or per-device queries.
    repository = job_query_service._data(data).repository('GpuAllocation')
    seen = {job_id: set() for job_id in assigned}
    for offset in range(0, len(ids), 200):
        chunk = tuple(ids[offset:offset + 200])
        page = repository.list(DataQuery(
            filters=(DataFilter('id', 'in', chunk),),
            ordering=(DataSort('id'),), page=1, page_size=len(chunk),
            include=(RelationPath('device'),),
        ))
        for row in page.records:
            allocation = GpuAllocationRecord.from_dto(row)
            job_id = str(allocation.job_id)
            if allocation.id not in assigned.get(job_id, ()) or allocation.id in seen[job_id]:
                continue
            seen[job_id].add(allocation.id)
            related = row.relations.get('device')
            device = None
            if related is not None and str(related.key.id) == allocation.gpu_device_id:
                device = GpuDeviceRecord.from_dto(related)
            summaries[job_id].append({
                'model': device.model if device else '',
                'state': allocation.state,
            })
    for job_id, values in assigned.items():
        # The recorded ID proves an assignment even when the inventory or
        # allocation row was deleted; don't replace its unknown model with a request.
        summaries[job_id].extend({'model': '', 'state': 'unknown'} for _ in values - seen[job_id])
    return summaries


def list_jobs(request: HttpRequest) -> JsonResponse:
    """分页列出训练任务：筛选、排序、诊断与 GPU 摘要批量装配。"""
    try:
        actor = H.require_actor(request)
        query = parse_job_list_query({key: request.GET.getlist(key) for key in request.GET.keys()})
        items, total = job_query_service.list_jobs(
            actor,
            project_id=query.project_id,
            experiment_id=query.experiment_id,
            state=query.state,
            node_uuid=query.node_uuid,
            active=query.active,
            include_archived=query.include_archived,
            page=query.page,
            page_size=query.page_size,
            sort_by=query.sort_by, descending=query.descending,
        )
        summaries = user_summary_map(item.submitted_by_user_id for item in items)
        archive_permissions = job_query_service.job_archive_permissions(actor, items)
        diagnosis_summaries = job_query_service.job_diagnosis_summaries(items)
        gpu_summaries = _list_job_gpu_summaries(items)
        experiment_names = (
            job_query_service.job_experiment_names(items)
            if H.has_permission(request, 'plugin.training-core.experiment.read') else {}
        )
        include_dataset_refs = bool(
            query.project_id and H.has_permission(request, 'plugin.training-core.dataset.read')
        )
        payload = H.paginated_payload(
            [
                dict(_dto_to_response(
                    item,
                    submitted_by=summaries.get(item.submitted_by_user_id),
                    diagnosis_summary=diagnosis_summaries[str(item.id)],
                    include_dataset_refs=include_dataset_refs,
                    include_dataset_metadata=False,
                ), experiment_name=experiment_names.get(str(item.id)), can_archive=archive_permissions.get(item.id, False), assigned_gpus=gpu_summaries[str(item.id)])
                for item in items
            ],
            total=total,
            page=query.page,
            page_size=query.page_size,
        )
        return H.json_response(dict(payload, total=total, pageSize=query.page_size))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def delete_job(request: HttpRequest, job_id) -> JsonResponse:
    """请求永久删除任务：必须显式 confirm，可携带审批令牌。"""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(request, allowed={'approval_token', 'confirm'}, required={'confirm'})
        if body['confirm'] is not True:
            raise ValidationError('必须确认永久删除任务')
        from ..services.job_deletion import request_job_delete
        return H.json_response(request_job_delete(actor, str(job_id),
            approval_token=parse_optional_str(body, 'approval_token', max_length=128) or ''))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def archive_job(request: HttpRequest, job_id) -> JsonResponse:
    """软归档终态任务，默认列表不再展示该记录。"""
    try:
        actor = H.require_actor(request)
        H.parse_request_body(request, allowed=set())
        dto = job_query_service.archive_job(actor, str(job_id))
        return H.json_response(_dto_to_response(
            dto,
            include_node_summaries=True,
            include_dataset_refs=H.has_permission(request, 'plugin.training-core.dataset.read'),
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def _validate_resubmit_placement(request, actor, job_id: str, node_constraint: dict | None = None) -> None:
    """校验重提交/克隆约束中的节点对当前用户可见。"""
    source = job_query_service.get_job(actor, job_id)
    constraint = source.node_constraint_json if node_constraint is None else node_constraint
    validate_visible_placement_nodes(request, str(source.project_id), constraint.get('node_uuids', []))


def _parse_resubmit_overrides(body: dict, *, allow_spec_changes: bool = False) -> dict:
    """解析重提交/克隆的覆盖参数；克隆时额外允许执行规格变更。"""
    overrides = {
        'idempotency_key': parse_optional_str(body, 'idempotency_key', max_length=100),
        'priority': parse_int(body['priority'], 'priority', minimum=-1000, maximum=1000) if 'priority' in body else None,
        'max_runtime_seconds': parse_int(body['max_runtime_seconds'], 'max_runtime_seconds', minimum=0, maximum=7 * 24 * 3600) if 'max_runtime_seconds' in body else None,
        'timeout_seconds': parse_int(body['timeout_seconds'], 'timeout_seconds', minimum=0, maximum=7 * 24 * 3600) if 'timeout_seconds' in body else None,
        'resume_checkpoint_id': parse_optional_uuid(body.get('resume_checkpoint_id'), 'resume_checkpoint_id'),
    }
    if not allow_spec_changes:
        return {k: v for k, v in overrides.items() if v is not None}
    optional_spec = {
        'entrypoint': parse_optional_str(body, 'entrypoint', max_length=500),
        'args': tuple(parse_str_list(body.get('args'), 'args')) if 'args' in body else None,
        'env_vars': parse_json_object(body.get('env_vars'), 'env_vars') if 'env_vars' in body else None,
        'secret_refs': tuple(parse_str_list(body.get('secret_refs'), 'secret_refs', item_max_length=160, max_items=64)) if 'secret_refs' in body else None,
        'working_dir': parse_optional_str(body, 'working_dir', max_length=500),
        'gpu_request': parse_gpu_request(body['gpu_request']) if 'gpu_request' in body else None,
        'node_constraint': parse_job_node_constraint(body['node_constraint']) if 'node_constraint' in body else None,
        'dataset_version_ids': tuple(parse_uuid_list(body.get('dataset_version_ids', []), 'dataset_version_ids')) if 'dataset_version_ids' in body else None,
        'env_preset_version_id': parse_optional_uuid(body.get('env_preset_version_id'), 'env_preset_version_id') if 'env_preset_version_id' in body else None,
    }
    overrides.update(optional_spec)
    return {k: v for k, v in overrides.items() if v is not None}


__all__ = (
    'submit_job',
    'cancel_job',
    'archive_job',
    'delete_job',
    'retry_job',
    'clone_job',
    'get_job',
    'get_job_timeline',
    'get_job_metrics',
    'get_job_resource_series',
    'get_job_log_stream_ticket',
    'get_job_telemetry_stream_ticket',
    'get_job_log_history',
    'export_job_logs',
    'replay_runner_cleanup_diagnosis',
    'resolve_job_diagnosis',
    'list_jobs',
)
