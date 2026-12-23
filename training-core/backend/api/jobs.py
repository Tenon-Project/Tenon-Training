"""TrainingJob HTTP views — submit + cancel + get + list."""
from __future__ import annotations

from ..artifact_delivery import parse_artifact_outputs

from src.plugin_sdk.http import HttpRequest, JsonResponse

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
    diagnosis_summary: dict[str, object] | None = None,
    experiment_name: str | None = None,
):
    node_summaries = node_summary_map(dto.assigned_node_uuids) if include_node_summaries else {}
    reference_labels = job_query_service._job_reference_labels(dto)
    if diagnosis_summary is None:
        diagnosis_summary = job_query_service.job_diagnosis_summaries((dto,))[str(dto.id)]
    return {
        'id': dto.id,
        'experiment_id': dto.experiment_id,
        'experiment_name': experiment_name,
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
        'dataset_version_ids': list(dto.dataset_version_ids),
        'dataset_version_labels': reference_labels['dataset_version_labels'],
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
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request,
            allowed={
                'env_preset_version_id', 'dataset_version_ids', 'entrypoint', 'args', 'env_vars', 'working_dir',
                'gpu_request', 'node_constraint', 'priority', 'timeout_seconds', 'max_runtime_seconds',
                'repro_bundle', 'idempotency_key', 'submitted_via', 'agent_session_id', 'secret_refs',
                'retry_policy', 'name', 'code_snapshot_id',
                'dataset_consumption_profile_id', 'outputs',
            },
            required={'env_preset_version_id', 'gpu_request', 'max_runtime_seconds', 'repro_bundle'},
        )
        code_snapshot_id = parse_optional_uuid(body.get('code_snapshot_id'), 'code_snapshot_id')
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
    try:
        actor = H.require_actor(request)
        H.parse_request_body(request, allowed=set())
        dto = submission_service.cancel_job(actor, str(job_id))
        return H.json_response(_dto_to_response(dto, include_node_summaries=True))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def retry_job(request: HttpRequest, job_id) -> JsonResponse:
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


def get_job(request: HttpRequest, job_id) -> JsonResponse:
    try:
        actor = H.require_actor(request)
        enforce_field_shape(dict(request.GET), allowed=set())
        dto = job_query_service.get_job(actor, str(job_id))
        from ..services.artifact_delivery import output_results

        experiment_names = (
            job_query_service.job_experiment_names((dto,))
            if H.has_permission(request, 'plugin.training-core.experiment.read') else {}
        )
        response = {
            **_dto_to_response(dto, include_node_summaries=True, experiment_name=experiment_names.get(str(dto.id))),
            'artifact_outputs': output_results(dto),
        }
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
    try:
        actor = H.require_actor(request)
        return H.json_response(timeline_service.job_timeline(actor, str(job_id)))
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
        interval = parse_optional_str(request.GET, 'interval', max_length=8) or '1m'
        return H.json_response(resource_series_service.resource_series(
            actor,
            str(job_id),
            start_ts=start_ts or None,
            end_ts=end_ts or None,
            interval=interval,
        ))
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


def get_job_log_history(request: HttpRequest, job_id) -> JsonResponse:
    """返回当前用户可见任务的有界历史日志尾部窗口。"""
    try:
        actor = H.require_actor(request)
        enforce_field_shape(
            request.GET,
            allowed={'stream', 'limit', 'max_bytes'},
        )
        stream = parse_optional_str(request.GET, 'stream', max_length=20) or 'stdout'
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
        return H.json_response(log_ingest_service.read_job_log_history(
            actor,
            str(job_id),
            stream=stream,
            limit=limit,
            max_bytes=max_bytes,
        ))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def resolve_job_diagnosis(request: HttpRequest, job_id, diagnosis_code) -> JsonResponse:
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


def list_jobs(request: HttpRequest) -> JsonResponse:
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
        experiment_names = (
            job_query_service.job_experiment_names(items)
            if H.has_permission(request, 'plugin.training-core.experiment.read') else {}
        )
        payload = H.paginated_payload(
            [
                dict(_dto_to_response(
                    item,
                    submitted_by=summaries.get(item.submitted_by_user_id),
                    diagnosis_summary=diagnosis_summaries[str(item.id)],
                    experiment_name=experiment_names.get(str(item.id)),
                ), can_archive=archive_permissions.get(item.id, False))
                for item in items
            ],
            total=total,
            page=query.page,
            page_size=query.page_size,
        )
        return H.json_response(dict(payload, total=total, pageSize=query.page_size))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def archive_job(request: HttpRequest, job_id) -> JsonResponse:
    """软归档终态任务，默认列表不再展示该记录。"""
    try:
        actor = H.require_actor(request)
        H.parse_request_body(request, allowed=set())
        dto = job_query_service.archive_job(actor, str(job_id))
        return H.json_response(_dto_to_response(dto, include_node_summaries=True))
    except TrainingCoreError as exc:
        return H.from_exception(exc)


def _validate_resubmit_placement(request, actor, job_id: str, node_constraint: dict | None = None) -> None:
    source = job_query_service.get_job(actor, job_id)
    constraint = source.node_constraint_json if node_constraint is None else node_constraint
    validate_visible_placement_nodes(request, str(source.project_id), constraint.get('node_uuids', []))


def _parse_resubmit_overrides(body: dict, *, allow_spec_changes: bool = False) -> dict:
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
    'retry_job',
    'clone_job',
    'get_job',
    'get_job_timeline',
    'replay_runner_cleanup_diagnosis',
    'resolve_job_diagnosis',
    'list_jobs',
)
