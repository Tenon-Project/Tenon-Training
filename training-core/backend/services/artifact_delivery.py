from __future__ import annotations

import hashlib
import re
from datetime import timedelta
from uuid import uuid4

from src.plugin_sdk import Log
from src.plugin_sdk.data import DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord
from src.plugin_sdk.time import system_now

from ..artifact_delivery import parse_artifact_outputs, parse_resolved_artifact_inputs
from ..dtos import ActorContext, TrainingJobDTO
from ..exceptions import Conflict, Forbidden, NotFound, ValidationError
from ..repositories.artifacts import ArtifactRepository
from ..repositories.job_queries import JobQueryRepository
from ._auth import _current_caller_plugin_id, caller_required
from .artifacts import _artifact_storage, register_artifact
from .dataset import _metadata_size_value
from .tracking import _presigned_put_to_response


RUNNERS = ('training-runner-docker', 'training-runner-venv')
EXPIRY_SECONDS = 600
MAX_ARTIFACT_BYTES = 1024**3
_DIGEST = re.compile(r'[0-9a-f]{64}')
_ATTEMPT_FIELDS = ('project_id', 'runner_kind', 'assigned_node_uuids_json', 'artifact_delivery_json', 'artifact_cleanup_pending')
_TERMINAL = frozenset({'completed', 'failed', 'cancelled', 'preempted', 'killed'})


def _data():
    from .. import _get_plugin

    return _get_plugin().ctx.data


def _runner_job(job_id: str, exec_handle_id: str, node_uuid: str) -> TrainingJobDTO:
    job = JobQueryRepository(_data()).get(job_id)
    if job is None:
        raise NotFound('训练任务不存在')
    if (
        f'training-runner-{job.runner_kind}' != _current_caller_plugin_id()
        or job.runner_exec_handle != exec_handle_id or node_uuid not in job.assigned_node_uuids
    ):
        raise Forbidden('产物交付与任务执行不匹配')
    return job


def _attempt(data, job: TrainingJobDTO):
    return next(iter(data.repository('TrainingJobAttempt').list(DataQuery(
        filters=(DataFilter('job_id', 'eq', str(job.id)),
                 DataFilter('project_id', 'eq', str(job.project_id)),
                 DataFilter('runner_kind', 'eq', job.runner_kind),
                 DataFilter('runner_exec_handle', 'eq', job.runner_exec_handle)),
        select=_ATTEMPT_FIELDS, ordering=(DataSort('attempt_no', 'desc'),), page_size=1,
    )).records), None)


def _expired(job: TrainingJobDTO) -> bool:
    return bool(job.finished_at and system_now() >= job.finished_at + timedelta(seconds=EXPIRY_SECONDS))


def output_results(job: TrainingJobDTO) -> list[dict[str, object]]:
    outputs = parse_artifact_outputs(job.repro_bundle.get('artifact_outputs', []))
    if not outputs:
        return []
    attempt = _attempt(_data(), job) if job.runner_exec_handle else None
    collection = attempt.fields['artifact_delivery_json'] if attempt is not None else {}
    outcomes = collection.get('results', {})
    default_status = 'pending'
    if job.state in {'failed', 'cancelled', 'preempted'}:
        default_status = 'skipped'
    elif _expired(job):
        default_status = 'failed'
    elif collection.get('transfer_id'):
        default_status = 'uploading'
    return [dict(output.to_payload(), **outcomes.get(output.name, {'status': default_status}))
            for output in outputs]


def api_retry_artifact_collection(actor: ActorContext, job_id: str) -> dict:
    """重新触发已完成任务的产物收集。

    仅重置当前 attempt 的收集状态并置 ``artifact_cleanup_pending``，
    由 Runner 的周期恢复任务重新走 prepare/collect/finish；不重跑训练本身。

    Args:
        actor: 调用者上下文（项目成员校验在 ``get_job`` 内完成）。
        job_id: 任务 ID。

    Returns:
        触发结果。

    Raises:
        Conflict: 任务未完成、无失败项或执行记录缺失时抛出。
    """
    from .job_query import get_job

    job = get_job(actor, job_id)
    if job.state != 'completed':
        raise Conflict('只有已完成任务的产物收集可以重试')
    attempt = _attempt(_data(), job)
    if attempt is None:
        raise Conflict('任务执行记录不存在，无法重试产物收集')
    collection = attempt.fields['artifact_delivery_json'] or {}
    results = collection.get('results') or {}
    outputs = parse_artifact_outputs(job.repro_bundle.get('artifact_outputs', []))
    if outputs and all(
        isinstance(results.get(output.name), dict)
        and results[output.name].get('status') == 'ready'
        for output in outputs
    ):
        raise Conflict('当前产物均已收集完成，无需重试')
    with _data().transaction() as transaction:
        transaction.repository('TrainingJobAttempt').update(
            RecordKey(attempt.key.id),
            UpdateRecord({'artifact_delivery_json': {}, 'artifact_cleanup_pending': True}),
            expected_version=attempt.version,
        )
    return {'retried': True, 'job_id': str(job.id)}


def _prefix(job: TrainingJobDTO, attempt_id: str) -> str:
    return f'artifacts/{job.project_id}/{job.id}/{attempt_id}'


def _transfer_key(prefix: str, transfer_id: str, name: str) -> str:
    return f'{prefix}/incoming/{transfer_id}/{hashlib.sha256(name.encode()).hexdigest()}'


@caller_required(*RUNNERS)
def api_runner_artifact_inputs(*, job_id: str, exec_handle_id: str, node_uuid: str) -> dict:
    job = _runner_job(job_id, exec_handle_id, node_uuid)
    if job.state not in {'allocating', 'dispatching', 'running'}:
        raise Conflict('已结束的执行不能下载输入产物')
    bindings = parse_resolved_artifact_inputs(job.repro_bundle.get('artifact_inputs', []))
    repository = ArtifactRepository(_data())
    storage = _artifact_storage() if bindings else None
    files = []
    for binding in bindings:
        artifact = repository.artifact(binding.artifact_id)
        if artifact is None or str(artifact.project_id) != str(job.project_id):
            raise NotFound('输入产物已删除或不可访问')
        if not _DIGEST.fullmatch(artifact.sha256) or artifact.size_bytes > MAX_ARTIFACT_BYTES:
            raise ValidationError('输入产物未校验或超过大小上限')
        files.append({
            'path': binding.path, 'size_bytes': artifact.size_bytes, 'sha256': artifact.sha256,
            'presigned_url': storage.presigned_get(artifact.object_key, expires_seconds=900, absolute=True),
        })
    result = {'files': files}
    if job.runner_kind == 'venv' and job.code_snapshot_id:
        from .code_delivery import resolve_snapshot_for_submission

        # Runner 拉取的是「自己正在执行的这个任务」的代码归档，没有最终用户
        # 身份：必须显式标记为受权 service actor，否则 _require_member 会把
        # user_id=0 当作非法用户直接拒绝（venv 任务派发必然失败）。
        # 归属安全性由本函数的 @caller_required(*RUNNERS) 与 job 绑定校验保证。
        descriptor = resolve_snapshot_for_submission(
            ActorContext(
                user_id=0,
                service_caller_plugin_id=_current_caller_plugin_id(),
                _is_service=True,
            ),
            project_id=str(job.project_id), snapshot_id=job.code_snapshot_id,
        )
        result['code_repo_ref'] = {
            **{key: descriptor[key] for key in ('snapshot_id', 'object_key', 'content_hash', 'archive_format')},
            'presigned_url': _artifact_storage().presigned_get(
                descriptor['object_key'], expires_seconds=900, absolute=True,
            ),
        }
    return result


@caller_required(*RUNNERS)
def api_prepare_runner_artifacts(*, job_id: str, exec_handle_id: str, node_uuid: str) -> dict:
    job = _runner_job(job_id, exec_handle_id, node_uuid)
    outputs = parse_artifact_outputs(job.repro_bundle.get('artifact_outputs', []))
    if not outputs or job.state in {'failed', 'cancelled', 'preempted'} or _expired(job):
        return {'files': []}
    if job.state != 'completed':
        return {'pending': True, 'files': []}
    attempt = _attempt(_data(), job)
    if attempt is None:
        return {'pending': True, 'files': []}
    current = attempt.fields['artifact_delivery_json']
    if 'results' in current:
        return {'files': []}
    transfer_id = current.get('transfer_id') or uuid4().hex
    if not current:
        _data().repository('TrainingJobAttempt').update(
            RecordKey(attempt.key.id), UpdateRecord({'artifact_delivery_json': {'transfer_id': transfer_id}}),
            expected_version=attempt.version,
        )
    storage = _artifact_storage()
    prefix = _prefix(job, str(attempt.key.id))
    files = []
    for index, output in enumerate(outputs):
        grant = _presigned_put_to_response(storage.presigned_put(
            _transfer_key(prefix, transfer_id, output.name), expires_seconds=EXPIRY_SECONDS,
            content_type='application/octet-stream', max_size_bytes=MAX_ARTIFACT_BYTES, absolute=True,
        ))
        files.append({'index': index, 'path': output.path, 'max_size_bytes': MAX_ARTIFACT_BYTES,
                      'presigned_url': grant['presigned_put_url'], 'headers': grant['headers']})
    return {'transfer_id': transfer_id, 'files': files, 'working_dir': job.working_dir}


def _finish_result(outputs, results: dict) -> dict:
    failed = [output.name for output in outputs
              if output.required and results.get(output.name, {}).get('status') != 'ready']
    response = {'finished': True, 'failed_required': failed}
    if failed:
        response['failed_paths'] = [output.path for output in outputs if output.name in failed]
    return response


@caller_required(*RUNNERS)
def api_finish_runner_artifacts(
    *, job_id: str, exec_handle_id: str, node_uuid: str, transfer_id: str, receipts: list,
) -> dict:
    job = _runner_job(job_id, exec_handle_id, node_uuid)
    if job.state != 'completed' or _expired(job):
        raise Conflict('产物交付已结束')
    attempt = _attempt(_data(), job)
    current = attempt.fields['artifact_delivery_json'] if attempt is not None else {}
    if not transfer_id or current.get('transfer_id') != transfer_id:
        raise Forbidden('产物上传凭据与执行不匹配')
    outputs = parse_artifact_outputs(job.repro_bundle.get('artifact_outputs', []))
    if 'results' in current:
        return _finish_result(outputs, current['results'])
    if type(receipts) is not list or len(receipts) != len(outputs):
        raise ValidationError('产物回执数量不匹配')
    for index, receipt in enumerate(receipts):
        if type(receipt) is not dict or type(receipt.get('index')) is not int or receipt['index'] != index:
            raise ValidationError('产物回执顺序无效')
        if receipt.get('status') in ('missing', 'failed') and set(receipt) <= {'index', 'status', 'detail'}:
            detail = receipt.get('detail')
            if detail is not None and (type(detail) is not str or len(detail) > 500):
                raise ValidationError('产物失败原因无效')
            continue
        if (
            set(receipt) != {'index', 'status', 'sha256', 'size_bytes'} or receipt.get('status') != 'uploaded'
            or type(receipt['size_bytes']) is not int or not 0 <= receipt['size_bytes'] <= MAX_ARTIFACT_BYTES
            or type(receipt['sha256']) is not str or not _DIGEST.fullmatch(receipt['sha256'])
        ):
            raise ValidationError('产物上传回执无效')
    storage = _artifact_storage()
    prefix = _prefix(job, str(attempt.key.id))
    verified = {}
    for output, receipt in zip(outputs, receipts, strict=True):
        status = receipt['status']
        if status == 'uploaded':
            size, digest = receipt['size_bytes'], receipt['sha256']
            incoming = _transfer_key(prefix, transfer_id, output.name)
            name_hash = hashlib.sha256(output.name.encode()).hexdigest()
            key = f'{prefix}/verified/{name_hash}/{digest}'
            if storage.head(key) is None:
                head = storage.head(incoming)
                if head is None or _metadata_size_value(head) != size:
                    raise ValidationError('上传对象的大小与回执不符')
                if size:
                    storage.compose(key, ({'key': incoming, 'size_bytes': size},))
                else:
                    storage.write(key, b'')
            if _metadata_size_value(storage.head(key)) != size or storage.sha256(key) != digest:
                storage.delete(key)
                raise ValidationError('上传对象的摘要与回执不符')
            verified[output.name] = key
    with _data().transaction() as transaction:
        results = {}
        for output, receipt in zip(outputs, receipts, strict=True):
            if output.name in verified:
                artifact = register_artifact(
                    # Runner 回传产物同样没有最终用户身份：必须显式标记
                    # service actor，否则 register_artifact 的 job 授权会按
                    # user_id=0 拒绝（venv/docker 产物回传都会失败）。
                    ActorContext(
                        user_id=0,
                        service_caller_plugin_id=_current_caller_plugin_id(),
                        _is_service=True,
                    ),
                    str(job.id), artifact_type=output.type, name=output.name, object_key=verified[output.name],
                    size_bytes=receipt['size_bytes'], sha256=receipt['sha256'], source='runner',
                    metadata={'attempt_id': str(attempt.key.id), 'logical_path': output.path},
                    transaction=transaction,
                )
                results[output.name] = {'status': 'ready', 'artifact_id': artifact['id']}
            else:
                results[output.name] = {'status': receipt['status']}
                detail = str(receipt.get('detail') or '').strip()
                if detail:
                    results[output.name]['detail'] = detail[:500]
        transaction.repository('TrainingJobAttempt').update(
            RecordKey(attempt.key.id),
            UpdateRecord({'artifact_delivery_json': {'transfer_id': transfer_id, 'results': results}}),
            expected_version=attempt.version,
        )
    for output in outputs:
        try:
            storage.delete(_transfer_key(prefix, transfer_id, output.name))
        except Exception as exc:
            Log.warning(f'产物临时对象清理失败 job={job.id} error={type(exc).__name__}')
    from .pipeline_operations import advance_linked_pipeline_for_job

    try:
        advance_linked_pipeline_for_job(str(job.id), {'state': job.state, 'exit_code': job.exit_code})
    except Exception as exc:
        Log.warning(f'流水线产物就绪后推进失败 job={job.id} error={type(exc).__name__}')
    return _finish_result(outputs, results)


@caller_required(*RUNNERS)
def api_runner_artifact_recovery() -> dict:
    caller = _current_caller_plugin_id()
    runner_kind = caller.removeprefix('training-runner-')
    data = _data()
    attempts = data.repository('TrainingJobAttempt').list(DataQuery(
        filters=(DataFilter('runner_kind', 'eq', runner_kind), DataFilter('artifact_cleanup_pending', 'eq', True),
                 DataFilter('state', 'in', tuple(sorted(_TERMINAL)))),
        select=('job_id', 'runner_exec_handle', 'runner_resource_id', 'assigned_node_uuids_json'),
        ordering=(DataSort('attempt_no'), DataSort('id')), page_size=100,
    )).records
    jobs = JobQueryRepository(data).get_many(tuple(dict.fromkeys(str(row.fields['job_id']) for row in attempts)))
    items = []
    for attempt in attempts:
        job = jobs.get(str(attempt.fields['job_id']))
        handle = attempt.fields['runner_exec_handle']
        resource = attempt.fields['runner_resource_id']
        nodes = attempt.fields['assigned_node_uuids_json']
        if (
            job is None or job.state not in _TERMINAL or job.runner_exec_handle != handle or not handle or not resource
            or len(nodes) != 1 or tuple(nodes) != tuple(job.assigned_node_uuids) or job.runner_kind != runner_kind
        ):
            continue
        items.append({
            'job_id': str(job.id), 'project_id': str(job.project_id), 'exec_handle_id': handle,
            'resource_id': resource, 'node_uuid': nodes[0], 'state': job.state,
            'actor_context': {'user_id': job.submitted_by_user_id, 'service_caller_plugin_id': caller},
        })
    return {'items': items}


@caller_required(*RUNNERS)
def api_runner_artifact_cleanup_done(
    *, job_id: str, exec_handle_id: str, node_uuid: str, reason: str = '',
) -> dict:
    job = _runner_job(job_id, exec_handle_id, node_uuid)
    if job.state not in _TERMINAL:
        raise Conflict('任务尚未结束')
    if type(reason) is not str or len(reason) > 500:
        raise ValidationError('产物收集失败原因无效')
    attempt = _attempt(_data(), job)
    if attempt is not None and attempt.fields['artifact_cleanup_pending']:
        collection = dict(attempt.fields['artifact_delivery_json'])
        transfer_id = collection.get('transfer_id')
        outputs = parse_artifact_outputs(job.repro_bundle.get('artifact_outputs', []))
        if transfer_id and 'results' not in collection:
            storage = _artifact_storage()
            prefix = _prefix(job, str(attempt.key.id))
            for output in outputs:
                storage.delete(_transfer_key(prefix, transfer_id, output.name))
            detail = reason.strip()
            collection['results'] = {
                output.name: (
                    {'status': 'failed', 'detail': detail}
                    if detail else {'status': 'failed'}
                )
                for output in outputs
            }
        _data().repository('TrainingJobAttempt').update(
            RecordKey(attempt.key.id), UpdateRecord({
                'artifact_cleanup_pending': False, 'artifact_delivery_json': collection,
            }),
            expected_version=attempt.version,
        )
    return {'cleaned': True}
