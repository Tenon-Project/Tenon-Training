from __future__ import annotations

import hashlib
import re
from datetime import timedelta
from uuid import uuid4

from src.plugin_sdk import Log
from src.plugin_sdk.data import DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord
from src.plugin_sdk.time import system_now

from ..artifact_delivery import parse_artifact_outputs, parse_resolved_artifact_inputs
from ..artifact_expansion import EXPANSION_PROTOCOL, SAFE_EXPANSION_DETAILS, expanded_outputs, validate_expansion
from ..dtos import ActorContext, TrainingJobDTO
from ..exceptions import Conflict, Forbidden, NotFound, ValidationError
from ..repositories.artifacts import ArtifactRepository
from ..repositories.job_queries import JobQueryRepository
from ._auth import _current_caller_plugin_id, caller_required
from .artifacts import _artifact_storage, register_artifact
from .dataset import _metadata_size_value
from .tracking import _presigned_put_to_response
from . import guarded_artifacts as guarded


RUNNERS = ('training-runner-docker', 'training-runner-venv')
EXPIRY_SECONDS = 600
ARTIFACT_QUEUE_RETENTION_SECONDS = 1800
GUARDED_FINALIZATION_SECONDS = 600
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


def _expired(job: TrainingJobDTO, now=None) -> bool:
    return bool(job.finished_at and (now or system_now()) >= job.finished_at + timedelta(seconds=EXPIRY_SECONDS))


def output_results(job: TrainingJobDTO) -> list[dict[str, object]]:
    outputs = parse_artifact_outputs(job.repro_bundle.get('artifact_outputs', []))
    if not outputs:
        return []
    attempt = _attempt(_data(), job) if job.runner_exec_handle else None
    collection = attempt.fields['artifact_delivery_json'] if attempt is not None else {}
    outcomes = collection.get('results', {})
    if collection.get('publication_pause') and 'results' not in collection:
        outcomes = {o.name: {'status':'failed','detail':'产物上传暂停，系统已停止自动回收'} for o in outputs}
    default_status = 'pending'
    if job.state in {'failed', 'cancelled', 'preempted'}:
        default_status = 'skipped'
    elif (_guarded_expired(job, collection) if collection.get('guarded_protocol') == guarded.PROTOCOL
          else _collection_expired(job, collection)):
        default_status = 'failed'
    elif collection.get('transfer_id'):
        default_status = 'uploading'
    return [dict(output.to_payload(), **outcomes.get(output.name, {'status': default_status}))
            for output in outputs]


def api_retry_artifact_collection(actor: ActorContext, job_id: str) -> dict:
    """Resume only a paused, current, unreclaimed Venv delivery."""
    from .job_query import get_job
    from ..repositories.project_access import ProjectAccessRepository
    data = _data()
    job = get_job(actor, job_id, data=data)
    if actor.is_anonymous or actor.is_service_actor or (
        not actor.is_superuser and not ProjectAccessRepository(data).can_edit_code(job.project_id, user_id=actor.user_id)
    ):
        raise Forbidden('没有重新收集产物的权限')
    with data.transaction() as tx:
        job = get_job(actor, job_id, data=tx)
        project = tx.repository('Project').get(key=RecordKey(str(job.project_id)),select=('membership_version',))
        if project is None or (not actor.is_superuser and not ProjectAccessRepository(tx).can_edit_code(job.project_id,user_id=actor.user_id)):
            raise Forbidden('没有重新收集产物的权限')
        tx.repository('Project').update(project.key,UpdateRecord({'membership_version':project.fields['membership_version']}),expected_version=project.version)
        attempt = _attempt(tx, job)
        collection = dict(attempt.fields['artifact_delivery_json'] or {}) if attempt else {}
        if (job.runner_kind != 'venv' or job.state in _TERMINAL or attempt is None
                or not attempt.fields['artifact_cleanup_pending'] or not collection.get('process_terminal')
                or not collection.get('publication_pause') or 'results' in collection
                or collection.get('guarded_protocol') not in (None, guarded.PROTOCOL)
                or len(job.assigned_node_uuids) != 1):
            raise Conflict('此训练产物不存在可恢复的上传')
        _guarded_dispatch_generation(tx, job, job.assigned_node_uuids[0])
        collection.pop('publication_pause')
        collection['publication_epoch'] = int(collection.get('publication_epoch', 0)) + 1
        collection['publication_progress_at'] = system_now().isoformat()
        if 'guarded_finalizing' in collection:
            collection['guarded_finalizing_started_at'] = collection['publication_progress_at']
        tx.repository('TrainingJobAttempt').update(attempt.key,
            UpdateRecord({'artifact_delivery_json': collection}), expected_version=attempt.version)
    return {'accepted': True, 'publication_epoch': collection['publication_epoch']}


def publication_pause_status(job: TrainingJobDTO) -> dict:
    attempt = _attempt(_data(), job) if job.runner_exec_handle else None
    collection = dict(attempt.fields['artifact_delivery_json'] or {}) if attempt else {}
    paused = bool(collection.get('publication_pause') and attempt and attempt.fields['artifact_cleanup_pending'])
    return {'artifact_collection_paused': paused,
            'artifact_collection_recoverable': paused and 'results' not in collection and job.runner_kind == 'venv'
            and job.state not in _TERMINAL and len(job.assigned_node_uuids) == 1
            and bool(collection.get('process_terminal')) and collection.get('guarded_protocol') in (None, guarded.PROTOCOL)}


DISCARD_OPERATION = 'training.artifacts.discard_unpublished'


def _discard_scope(job, attempt, collection):
    return {
        'job_id': str(job.id), 'project_id': str(job.project_id),
        'attempt_id': str(attempt.key.id), 'exec_handle_id': job.runner_exec_handle,
        'node_uuid': job.assigned_node_uuids[0],
        'publication_epoch': int(collection.get('publication_epoch', 0)),
        'transfer_id': collection.get('transfer_id') or '',
        'paused_at': collection['publication_pause']['paused_at'],
    }


def _discard_resource(scope):
    import json
    return hashlib.sha256(json.dumps(scope, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def request_publication_discard(actor, job_id, *, request_token):
    from .job_deletion import _authorize
    from .job_query import get_job
    from .approval_gate import request_approval
    if type(request_token) is not str or not re.fullmatch(r'[a-zA-Z0-9-]{1,64}',request_token):
        raise ValidationError('产物放弃确认标识无效')
    data = _data()
    job = get_job(actor, job_id, data=data)
    _authorize(actor, str(job.project_id), data=data)
    attempt = _attempt(data, job)
    collection = dict(attempt.fields['artifact_delivery_json'] or {}) if attempt else {}
    if (job.runner_kind != 'venv' or len(job.assigned_node_uuids) != 1 or attempt is None
            or not attempt.fields['artifact_cleanup_pending'] or not collection.get('publication_pause')
            or not collection.get('process_terminal')):
        raise Conflict('没有可明确放弃的暂停产物')
    _guarded_dispatch_generation(data, job, job.assigned_node_uuids[0])
    scope = _discard_scope(job, attempt, collection)
    resource = _discard_resource(scope)
    decision = request_approval(operation=DISCARD_OPERATION, resource_id=resource,
        requester_user_id=actor.user_id, reason='永久放弃本次未完成上传的训练产物并回收节点原文件',
        urgency='critical', idempotency_token='artifact-discard:'+resource+':'+request_token,
        pending_context={'scope':scope, 'resource_name':str(job.id), 'actor_is_superuser':actor.is_superuser})
    return {'state':decision.status, 'approval_id':decision.approval_id}


def execute_publication_discard(actor, *, scope, resource, approval_id):
    from .job_deletion import _authorize
    from .job_query import get_job
    from ..repositories.project_authorization import ProjectAuthorizationRepository
    if type(scope) is not dict or not approval_id or _discard_resource(scope) != resource:
        raise Forbidden('产物放弃审批范围不匹配')
    data = _data()
    job = get_job(actor, scope['job_id'], data=data)
    current_superuser = _authorize(actor, str(job.project_id), data=data)
    with data.transaction() as tx:
        job = get_job(actor, scope['job_id'], data=tx)
        project = tx.repository('Project').get(key=RecordKey(str(job.project_id)), select=('membership_version',))
        if project is None or (not current_superuser and not ProjectAuthorizationRepository(tx).is_admin(job.project_id, user_id=actor.user_id)):
            raise Forbidden('需要项目管理员权限')
        tx.repository('Project').update(project.key, UpdateRecord({'membership_version':project.fields['membership_version']}), expected_version=project.version)
        attempt = _attempt(tx, job)
        if attempt is None:
            raise Conflict('产物执行尝试不存在')
        collection = dict(attempt.fields['artifact_delivery_json'] or {})
        existing = collection.get('publication_discard')
        if isinstance(existing,dict) and existing.get('resource')==resource and existing.get('approval_id')==approval_id:
            return {'accepted':True,'replayed':True}
        if (job.runner_kind != 'venv' or len(job.assigned_node_uuids) != 1 or not attempt.fields['artifact_cleanup_pending']
                or not collection.get('publication_pause') or not collection.get('process_terminal')
                or _discard_scope(job, attempt, collection) != scope):
            raise Conflict('产物恢复世代已变化，旧审批无效')
        _guarded_dispatch_generation(tx, job, job.assigned_node_uuids[0])
        outputs = parse_artifact_outputs(job.repro_bundle.get('artifact_outputs', []))
        preserve_result = 'results' in collection
        if not preserve_result:
            collection['results'] = {o.name:{'status':'failed','detail':'经审批放弃未完成上传的产物'} for o in outputs}
        collection.pop('publication_pause')
        collection['publication_epoch'] = scope['publication_epoch'] + 1
        collection['publication_discard'] = {'resource':resource,'approval_id':approval_id,'preserve_result':preserve_result}
        tx.repository('TrainingJobAttempt').update(attempt.key, UpdateRecord({'artifact_delivery_json':collection}), expected_version=attempt.version)
    # The approved durable intent, not the requester's cached permission or a
    # direct cleanup call, enables the normal exact runner recovery workflow.
    return {'accepted':True,'replayed':False}


def _deadline_expired(timestamp: object, seconds: int, now=None) -> bool:
    from datetime import datetime

    try:
        started = datetime.fromisoformat(timestamp)
    except (KeyError, ValueError, TypeError):
        return True
    now = now or system_now()
    return started.tzinfo is None or started > now or now >= started + timedelta(seconds=seconds)


def _collection_expired(job: TrainingJobDTO, current: dict, now=None) -> bool:
    # Existing transfers without a start timestamp retain their original
    # deadline. Only a newly committed guarded transfer starts a new lease.
    if job.runner_kind == "venv" and current.get("publication_progress_at"):
        return _deadline_expired(current["publication_progress_at"],
            EXPIRY_SECONDS if current.get("transfer_id") else ARTIFACT_QUEUE_RETENTION_SECONDS, now)
    if "guarded_transfer_started_at" in current:
        if not current.get("transfer_id") or current.get("guarded_protocol") != guarded.PROTOCOL:
            return True
        return _deadline_expired(current["guarded_transfer_started_at"], EXPIRY_SECONDS, now)
    terminal = current.get('process_terminal')
    if 'process_terminal' in current:
        if not isinstance(terminal, dict):
            return True
        limit = EXPIRY_SECONDS if current.get("transfer_id") else ARTIFACT_QUEUE_RETENTION_SECONDS
        return _deadline_expired(terminal.get('staged_at'), limit, now)
    return _expired(job, now)


def _log_collection_result(job: TrainingJobDTO, event_id: str, outputs, results: dict) -> None:
    from .log_ingest import _plugin
    from .workers_live_v3 import log_ingest_service_v3
    labels = {'missing': '文件不存在', 'failed': '失败'}
    lines = []
    from collections import Counter
    path_counts=Counter(output.path for output in outputs)
    for output in outputs:
        outcome = results.get(output.name, {})
        for row in outcome.get("matches", [outcome]):
            status = row.get('status')
            if status not in labels or (status == 'missing' and not output.required):
                continue
            requirement = '必需' if output.required else '可选'
            detail = str(row.get('detail') or '')
            safe_detail = detail if (detail in SAFE_EXPANSION_DETAILS or detail in {'产物收集超时或上传失败', '产物收集超时', '产物等待收集超时', '多节点产物收集尚不支持', '原产物收集未完成'}
                or re.fullmatch(r'文件大小 [0-9]{1,20} 超过上限 [0-9]{1,20} 字节', detail)
                or re.fullmatch(r'(?:工作负载文件上传失败 HTTP |节点产物上传失败: HTTP )[1-5][0-9]{2}', detail)) else ''
            label=f"{output.name} · " if path_counts[output.path]>1 else ""
            lines.append(f"[产物收集] {requirement}产物{labels[status]}：{label}{row.get('path',output.path)}" +
                         (f'（{safe_detail}）' if safe_detail else ''))
    for start in range(0, len(lines), 64):
        log_ingest_service_v3(_plugin()).store_collection_result(
            str(job.id), exec_handle_id=job.runner_exec_handle, runner_kind=job.runner_kind,
            event_id=event_id if start == 0 else f"{event_id}-{start}",
            lines=tuple(lines[start:start+64]), failed=True,
        )


def _settle_capture_failure(event: dict) -> dict:
    """Preserve successful process outputs without reporting damaged capture as success."""
    if (event.get("runner_kind") == "venv" and event.get("exit_code") == 0
            and event.get("logs_incomplete") is True
            and event.get("failure_type") == "logs_incomplete"):
        return {**event, "state": "failed", "failure_type": "logs_incomplete",
                "failure_reason": "训练日志捕获不完整", "error": "训练日志捕获不完整"}
    return event


def stage_process_terminal(job: TrainingJobDTO, event: dict, *, data, gang_root: bool = False) -> dict | None:
    """Persist verified successful process exit and defer final task settlement.

    Invoked by the internal scheduler only after checking the runner's identity.
    The original process timestamps/exit code are immutable across retries.
    None is a durable deferral; a dict is the terminal event to settle.
    """
    from .reliable_exit import current_exit, delivery_complete
    reliable_exit = current_exit(data, job)
    if reliable_exit and not delivery_complete(data, job, reliable_exit):
        return None
    outputs = parse_artifact_outputs(job.repro_bundle.get('artifact_outputs', []))
    if not outputs:
        return _settle_capture_failure(event)
    handle = event.get('handle_id') or event.get('exec_handle') or event.get('runner_exec_handle')
    if (job.runner_exec_handle != handle or job.runner_kind != event.get('runner_kind')
            or event.get('node_uuid') not in job.assigned_node_uuids):
        raise Forbidden('产物收集与任务执行不匹配')
    attempt = _attempt(data, job)
    if attempt is None:
        if job.state in _TERMINAL:
            return event
        raise Conflict('任务执行记录尚未就绪')
    current = dict(attempt.fields['artifact_delivery_json'] or {})
    terminal = current.get('process_terminal')
    if terminal is None:
        if job.state in _TERMINAL:
            return event
        # Do not persist raw stdout/stderr tails or arbitrary remote error details.
        source = {k: event[k] for k in ('job_id', 'node_uuid', 'runner_kind', 'started_at', 'finished_at', 'exit_code', 'ts', 'logs_incomplete') if k in event}
        source.update(handle_id=handle, state='completed')
        if (event.get("runner_kind") == "venv" and event.get("exit_code") == 0
                and event.get("logs_incomplete") is True
                and event.get("failure_type") == "logs_incomplete"):
            source["failure_type"] = "logs_incomplete"
        terminal = {'event': source, 'staged_at': system_now().isoformat(), 'event_id': uuid4().hex}
        # The existing collector binds exactly one execution and node. A gang
        # root has no unambiguous output owner, so never report its artifacts
        # successful or wait indefinitely for an impossible collection.
        if len(job.assigned_node_uuids) != 1 or gang_root:
            results = {o.name: {'status': 'failed', 'detail': '多节点产物收集尚不支持'} for o in outputs}
            current = {**current, 'process_terminal': terminal, 'results': results}
            data.repository('TrainingJobAttempt').update(RecordKey(attempt.key.id),
                UpdateRecord({'artifact_delivery_json': current, 'artifact_cleanup_pending': False}), expected_version=attempt.version)
            _log_collection_result(job, terminal['event_id'], outputs, results)
        else:
            data.repository('TrainingJobAttempt').update(RecordKey(attempt.key.id),
                UpdateRecord({'artifact_delivery_json': {**current, 'process_terminal': terminal},
                              'artifact_cleanup_pending': True}), expected_version=attempt.version)
            return None
    outcome = current.get('results')
    if not isinstance(outcome, dict) or any(o.name not in outcome for o in outputs):
        return None
    event = dict(terminal['event'])
    if reliable_exit:
        from .reliable_exit import recover_terminal_receipt
        delivery = recover_terminal_receipt(data, job)
        if delivery and delivery["output_capture_incomplete"]:
            event.update(logs_incomplete=True, failure_type="logs_incomplete")
    from collections import Counter
    counts=Counter(o.path for o in outputs)
    failed = [f"{o.name} · {o.path}" if counts[o.path]>1 else o.path
              for o in outputs if o.required and outcome[o.name].get('status') != 'ready']
    discarded_unresolved = current.get('publication_discard') and not current['publication_discard'].get('preserve_result')
    if failed or discarded_unresolved:
        reason = ('必需产物收集失败：' + '、'.join(failed))[:1000] if failed else '经审批放弃未完成上传的产物'
        event.update(state='failed', failure_type='artifact_collection', failure_reason=reason, error=reason)
        return event
    return _settle_capture_failure(event)


def _finalize_staged(job: TrainingJobDTO, current: dict) -> bool:
    terminal = current.get('process_terminal')
    if not terminal or not current.get('results'):
        return True
    from .reliable_exit import current_exit, delivery_complete
    facts = current_exit(_data(), job)
    if facts and not delivery_complete(_data(), job, facts):
        return False
    outputs = parse_artifact_outputs(job.repro_bundle.get('artifact_outputs', []))
    _log_collection_result(job, terminal['event_id'], outputs, current['results'])
    from .. import _get_plugin
    from ..scheduler.services.terminal_events_v3 import handle_runner_exec_state_changed_v3
    # Scheduler applies the deferred event exactly once, using process exit
    # timestamp rather than upload completion to settle GPU accounting.
    result = handle_runner_exec_state_changed_v3(_get_plugin(), dict(terminal['event']))
    if not result.get('terminal'):
        raise Conflict('任务产物终态尚未完成')
    return True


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
        from .guarded_artifact_read import is_guarded, manifest
        entry={'path':binding.path,'size_bytes':artifact.size_bytes,'sha256':artifact.sha256}
        if is_guarded(artifact.object_key):
            manifest(storage,artifact)
            entry.update(guarded_artifact_id=str(binding.artifact_id),transfer_protocol='guarded_chunk_v1')
        else:
            entry['presigned_url']=storage.presigned_get(artifact.object_key,expires_seconds=900,absolute=True)
        files.append(entry)
    result = {'files': files}
    if any(item.get('transfer_protocol')=='guarded_chunk_v1' for item in files):
        result['project_id']=str(job.project_id)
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
def api_read_runner_artifact_chunk(*,job_id:str,exec_handle_id:str,node_uuid:str,artifact_id:str,path:str,offset:int)->dict:
    job=_runner_job(job_id,exec_handle_id,node_uuid)
    if job.state not in {'allocating','dispatching','running'}:
        raise Conflict('已结束的执行不能下载输入产物')
    bindings=parse_resolved_artifact_inputs(job.repro_bundle.get('artifact_inputs',[]))
    if sum(binding.artifact_id==artifact_id and binding.path==path for binding in bindings)!=1:
        raise Forbidden('输入产物未绑定到此任务路径')
    artifact=ArtifactRepository(_data()).artifact(artifact_id)
    if artifact is None or str(artifact.project_id)!=str(job.project_id):
        raise NotFound('输入产物已删除或不可访问')
    from .guarded_artifact_read import verified_chunk
    return {'job_id':str(job.id),'project_id':str(job.project_id),'exec_handle_id':exec_handle_id,'node_uuid':node_uuid,'artifact_id':artifact_id,
        'path':path,**verified_chunk(_artifact_storage(),artifact,offset)}


@caller_required(*RUNNERS)
def api_prepare_runner_artifacts(*, job_id: str, exec_handle_id: str, node_uuid: str) -> dict:
    job = _runner_job(job_id, exec_handle_id, node_uuid)
    outputs = parse_artifact_outputs(job.repro_bundle.get('artifact_outputs', []))
    if not outputs or job.state in {'cancelled', 'preempted', 'killed'}:
        return {'files': []}
    attempt = _attempt(_data(), job)
    if attempt is None:
        return {'pending': True, 'files': []}
    current = attempt.fields['artifact_delivery_json'] or {}
    if current.get('publication_pause'):
        return {'files': [], 'publication_paused': True}
    if job.state == 'failed' and (job.runner_kind != 'venv' or 'results' not in current):
        return {'files': []}
    if 'results' in current:
        finalized = _finalize_staged(job, current)
        return {'files': [], **({'publication_epoch':current['publication_epoch']} if current.get('publication_epoch') else {}), **({"delivery_pending": True} if not finalized else {})}
    if not current.get('process_terminal') and job.state != 'completed':
        return {'pending': True, 'files': []}
    if tuple(job.assigned_node_uuids)!=(node_uuid,):
        raise Forbidden('保护产物收集仅允许精确单节点执行')
    if (_guarded_expired(job,current) if current.get('guarded_protocol')==guarded.PROTOCOL else _collection_expired(job,current)):
        return {'files': [], 'expired': True, **({'publication_epoch':current['publication_epoch']} if current.get('publication_epoch') else {}), **({'finalization_expired':True} if 'guarded_finalizing' in current else {})}
    if current.get("transfer_id") and current.get("guarded_protocol") != guarded.PROTOCOL:
        # Historical direct grant cannot be converted to safe immutable state.
        return {"pending": True, "files": [], "legacy_unresolved": True}
    if current.get("process_terminal") and not attempt.fields["artifact_cleanup_pending"]:
        return {"files": []}
    generation = _guarded_dispatch_generation(_data(), job, node_uuid)
    transfer_id = current.get("transfer_id") or uuid4().hex
    if not current.get("transfer_id"):
        started_at = system_now()
        if _collection_expired(job, current, started_at):
            return {"files": [], "expired": True, **({"publication_epoch":current["publication_epoch"]} if current.get("publication_epoch") else {})}
        _data().repository("TrainingJobAttempt").update(
            RecordKey(attempt.key.id), UpdateRecord({"artifact_delivery_json": {
                **current, "transfer_id": transfer_id, "guarded_protocol": guarded.PROTOCOL,
                "guarded_transfer_started_at": started_at.isoformat(),
                **({"publication_progress_at":started_at.isoformat()} if job.runner_kind=="venv" else {}),
            }}),
            expected_version=attempt.version,
        )
    offsets = _guarded_committed_offsets(job, attempt, transfer_id)
    files = [{"index": index, "path": output.path, "max_size_bytes": MAX_ARTIFACT_BYTES,
              "next_offset": 0 if expanded_outputs(outputs) else offsets.get(index, 0),
              **({"mode": output.mode, "pattern": output.pattern, "pattern_kind": output.pattern_kind}
                 if output.mode != "file" else {})} for index, output in enumerate(outputs)]
    return {"protocol": guarded.PROTOCOL, "attempt_id": str(attempt.key.id), "transfer_id": transfer_id,
            "files": files, "working_dir": job.working_dir, "max_chunk_bytes": guarded.CHUNK_LIMIT,
            **({"publication_progress_bytes":sum(offsets.values())} if job.runner_kind=="venv" else {}),
            **({"publication_epoch":current["publication_epoch"]} if current.get("publication_epoch") else {}),
            **({"expansion": EXPANSION_PROTOCOL} if expanded_outputs(outputs) else {}),
            **({"attempt_generation":generation} if generation is not None else {}),
            **({"finalizing_receipts":current["guarded_finalizing"]} if "guarded_finalizing" in current else {})}


def _guarded_expired(job,current):
    if "guarded_finalizing" not in current:
        return _collection_expired(job,current)
    from datetime import datetime
    try:started=datetime.fromisoformat(current["guarded_finalizing_started_at"])
    except (KeyError,ValueError,TypeError):return True
    if started.tzinfo is None:return True
    now=system_now()
    return started>now or now>=started+timedelta(seconds=GUARDED_FINALIZATION_SECONDS)


def _guarded_dispatch_generation(data,job,node_uuid):
    if job.runner_kind!="venv":
        return None
    from ..repositories.cancellation_fence import _row,_payload,_DISPATCH_EVENT
    handle=job.runner_exec_handle
    if type(handle) is not str or not handle.startswith("dispatch-"):
        raise Conflict("guarded artifact dispatch proof missing")
    proof=_payload(_row(data,"dispatch-identity:"+handle.removeprefix("dispatch-"),_DISPATCH_EVENT),str(job.id))
    if (not isinstance(proof,dict) or proof.get("project_id")!=str(job.project_id) or proof.get("exec_handle")!=handle
            or proof.get("node_uuid")!=str(node_uuid) or proof.get("runner_kind")!="venv"
            or type(proof.get("queue_entry_version")) is not int or proof["queue_entry_version"]<1):
        raise Conflict("guarded artifact dispatch generation unverified")
    return proof["queue_entry_version"]


def _guarded_cursor(current,index):
    value=(current.get("guarded_offsets") or {}).get(str(index),{"next_offset":0,"last_size":0})
    if type(value) is not dict or set(value)!={"next_offset","last_size"}:
        raise Conflict("invalid guarded artifact durable offset")
    guarded.bounded_int(value["next_offset"],upper=guarded.ARTIFACT_LIMIT)
    guarded.bounded_int(value["last_size"],upper=guarded.CHUNK_LIMIT)
    if (value["next_offset"]==0)!=(value["last_size"]==0):raise Conflict("invalid guarded artifact durable offset")
    return value


def _guarded_committed_offsets(job, attempt, transfer):
    current=attempt.fields["artifact_delivery_json"] or {}
    if current.get("transfer_id") not in (None,transfer):
        raise Conflict("artifact transfer offset scope changed")
    return {int(index):_guarded_cursor(current,int(index))["next_offset"] for index in (current.get("guarded_offsets") or {})}


def _guarded_base(job,attempt,node_uuid,transfer,index):
    return {"job_id":str(job.id),"project_id":str(job.project_id),"experiment_id":str(job.experiment_id),
            "attempt_id":str(attempt.key.id),"exec_handle_id":job.runner_exec_handle,"node_uuid":str(node_uuid),
            "transfer_id":transfer,"index":index}


def _guarded_active(transaction,job,node_uuid,transfer,index):
    # Same job-version CAS used by owned deletion. No new claim or committed
    # metadata can cross the transition to deleted or completed collection.
    _guarded_dispatch_generation(transaction,job,node_uuid)
    repo=transaction.repository("TrainingJob")
    current_job=repo.get(key=RecordKey(str(job.id)),select=("project_id","experiment_id","state","runner_exec_handle","runner_kind","assigned_node_uuids_json"))
    if (current_job is None or str(current_job.fields["project_id"])!=str(job.project_id)
            or str(current_job.fields["experiment_id"])!=str(job.experiment_id)
            or current_job.fields["runner_exec_handle"]!=job.runner_exec_handle
            or current_job.fields["runner_kind"]!=job.runner_kind
            or tuple(current_job.fields["assigned_node_uuids_json"] or ())!=(node_uuid,)
            or tuple(job.assigned_node_uuids)!=(node_uuid,)
            or current_job.fields["state"] in {"failed","cancelled","preempted","killed"}):
        raise Conflict("guarded artifact job no longer accepts writes")
    attempt=_attempt(transaction,job)
    if attempt is None:raise Conflict("guarded artifact attempt absent")
    current=attempt.fields["artifact_delivery_json"] or {}
    outputs=parse_artifact_outputs(job.repro_bundle.get("artifact_outputs",[]))
    limit = len(current.get("guarded_expansion", outputs))
    if (type(index) is not int or not 0<=index<limit or current.get("transfer_id")!=transfer
            or current.get("guarded_protocol")!=guarded.PROTOCOL or "results" in current
            or current.get("publication_pause")
            or not current.get("process_terminal") and current_job.fields["state"]!="completed"
            or _guarded_expired(job,current)):
        raise Conflict("guarded artifact collection closed")
    repo.update(current_job.key,UpdateRecord({"state":current_job.fields["state"]}),
                expected_version=current_job.version,select=("state",))
    # Job CAS serializes all declared output indexes. Attempt row also
    # serializes prepare/finish/recovery transitions that do not touch Job.
    transaction.repository("TrainingJobAttempt").update(attempt.key,
        UpdateRecord({"artifact_delivery_json":current}),expected_version=attempt.version,select=("artifact_delivery_json",))
    return _guarded_base(job,attempt,node_uuid,transfer,index)


@caller_required(*RUNNERS)
def api_accept_runner_artifact_manifest(*, job_id, exec_handle_id, node_uuid, transfer_id, files):
    """Freeze the validated signed-node expansion before admitting any chunk."""
    job = _runner_job(job_id, exec_handle_id, node_uuid)
    outputs = parse_artifact_outputs(job.repro_bundle.get("artifact_outputs", []))
    if not expanded_outputs(outputs):
        raise ValidationError("当前任务未声明匹配产物")
    entries = validate_expansion(outputs, files)
    with _data().transaction() as tx:
        _guarded_active(tx, job, node_uuid, transfer_id, 0)
        attempt = _attempt(tx, job)
        current = attempt.fields["artifact_delivery_json"]
        existing = current.get("guarded_expansion")
        if existing is not None and existing != entries:
            raise Conflict("受控产物展开清单已冻结")
        if existing is None:
            if current.get("guarded_offsets") or "guarded_finalizing" in current:
                raise Conflict("产物展开清单须在分块前登记")
            tx.repository("TrainingJobAttempt").update(attempt.key,
                UpdateRecord({"artifact_delivery_json": {**current, "guarded_expansion":entries}}),
                expected_version=attempt.version)
        offsets = [{"index":row["index"], "next_offset":_guarded_cursor(current,row["index"])["next_offset"]}
                   for row in entries]
    return {"accepted":True, "expansion":EXPANSION_PROTOCOL, "offsets":offsets}


def _intent_from_base(base,key,digest,size,kind,offset=None):
    return guarded.intent_payload(job=base["job_id"],project=base["project_id"],experiment=base["experiment_id"],
        attempt=base["attempt_id"],handle=base["exec_handle_id"],node=base["node_uuid"],
        transfer=base["transfer_id"],index=base["index"],key=key,digest=digest,size=size,kind=kind,offset=offset)


@caller_required(*RUNNERS)
def api_push_runner_artifact_chunk(*,job_id,exec_handle_id,node_uuid,transfer_id,index,offset,chunk_sha256,body_b64):
    job=_runner_job(job_id,exec_handle_id,node_uuid)
    raw=guarded.decode_chunk(body_b64,chunk_sha256)
    with _data().transaction() as tx:
        base=_guarded_active(tx,job,node_uuid,transfer_id,index)
        if expanded_outputs(parse_artifact_outputs(job.repro_bundle.get("artifact_outputs", []))):
            rows = _attempt(tx,job).fields["artifact_delivery_json"].get("guarded_expansion")
            if (not isinstance(rows, list) or not 0 <= index < len(rows)
                    or rows[index]["status"] != "ready" or offset + len(raw) > rows[index]["size_bytes"]):
                raise Conflict("产物分块超出已冻结展开清单")
        if "guarded_finalizing" in _attempt(tx,job).fields["artifact_delivery_json"]:
            raise Conflict("guarded artifact finalization closes chunk admission")
        key=guarded.artifact_chunk_key(str(job.id),exec_handle_id,transfer_id,index,offset,chunk_sha256)
        p=_intent_from_base(base,key,chunk_sha256,len(raw),"chunk",offset)
        guarded.reserve(tx,p,cursor=_guarded_cursor(_attempt(tx,job).fields["artifact_delivery_json"],index))
    guarded.write_verified(_artifact_storage(),p,raw)
    # No content in DB or outbox. A crash or late deletion leaves the exact
    # pending receipt, which is still tombstone-able in the guarded bucket.
    with _data().transaction() as tx:
        _guarded_active(tx,job,node_uuid,transfer_id,index)
        if "guarded_finalizing" in _attempt(tx,job).fields["artifact_delivery_json"]:
            raise Conflict("guarded artifact finalization already started")
        changed=guarded.commit(tx,p)
        exact=_attempt(tx,job);current=exact.fields["artifact_delivery_json"]
        cursor=_guarded_cursor(current,index)
        end=offset+len(raw)
        if changed:
            if cursor["next_offset"]!=offset:
                raise Conflict("guarded artifact committed offset conflict")
            offsets={**(current.get("guarded_offsets") or {}),str(index):{"next_offset":end,"last_size":len(raw)}}
            tx.repository("TrainingJobAttempt").update(exact.key,UpdateRecord({"artifact_delivery_json":{**current,"guarded_offsets":offsets,
                **({"publication_progress_at":system_now().isoformat()} if job.runner_kind=="venv" else {})}}),expected_version=exact.version)
        elif cursor["next_offset"]<end:
            raise Conflict("guarded artifact replay offset receipt missing")
    return {"accepted":True,"next_offset":offset+len(raw),"chunk_sha256":chunk_sha256}


def _finish_guarded(job,attempt,current,outputs,receipts,node_uuid):
    expansion = current.get("guarded_expansion")
    is_expanded = expanded_outputs(outputs)
    if is_expanded and not isinstance(expansion, list):
        raise Conflict("产物展开清单未登记")
    count = len(expansion) if is_expanded else len(outputs)
    if type(receipts) is not list or len(receipts)!=count:
        raise ValidationError("产物回执数量不匹配")
    # Freeze exact finalization declaration before reading any guarded parts.
    # A retry may replay identical metadata but cannot append a late chunk or
    # substitute another full size/digest after verification.
    for index,receipt in enumerate(receipts):
        if type(receipt) is not dict or type(receipt.get("index")) is not int or receipt["index"]!=index:
            raise ValidationError("产物回执顺序无效")
        if receipt.get("status")=="ready":
            if set(receipt)!={"index","status","size_bytes","sha256"}:
                raise ValidationError("产物成功回执无效")
            guarded.bounded_int(receipt["size_bytes"],upper=guarded.ARTIFACT_LIMIT)
            guarded.digest_text(receipt["sha256"])
        elif (receipt.get("status") not in ("missing","failed") or set(receipt)-{"index","status","detail"}
                or "detail" in receipt and (type(receipt["detail"]) is not str or len(receipt["detail"])>500)):
            raise ValidationError("产物失败回执无效")
        if is_expanded:
            planned = expansion[index]
            if (receipt["status"] != planned["status"]
                    or receipt["status"] == "ready" and
                    (receipt["size_bytes"], receipt["sha256"]) != (planned["size_bytes"], planned["sha256"])):
                raise Conflict("产物最终回执与冻结展开清单不匹配")
    transfer=current["transfer_id"]
    with _data().transaction() as tx:
        if outputs:_guarded_active(tx,job,node_uuid,transfer,0)
        frozen=_attempt(tx,job)
        existing=frozen.fields["artifact_delivery_json"]
        declared=existing.get("guarded_finalizing")
        if declared is not None and declared!=receipts:
            raise Conflict("guarded artifact finalization receipt conflict")
        if declared is None:
            # Ready output cannot freeze until every claimed part is committed
            # and exact total is reached. Failed outputs retain pending facts
            # for same-key tombstone recovery.
            for index,receipt in enumerate(receipts):
                if receipt["status"]!="ready":continue
                base=_guarded_base(job,frozen,node_uuid,transfer,index)
                parts=[claim for _,claim in guarded.output_rows(tx,base) if claim["kind"]=="chunk"]
                if guarded._contiguous(parts)!=receipt["size_bytes"]:
                    raise Conflict("guarded artifact chunks not yet complete")
            tx.repository("TrainingJobAttempt").update(frozen.key,
                UpdateRecord({"artifact_delivery_json":{**existing,"guarded_finalizing":receipts,"guarded_finalizing_started_at":system_now().isoformat()}}),expected_version=frozen.version)
    ready={};storage=_artifact_storage()
    for index,receipt in enumerate(receipts):
        if type(receipt) is not dict or type(receipt.get("index")) is not int or receipt["index"]!=index:
            raise ValidationError("产物回执顺序无效")
        status=receipt.get("status")
        if status in ("missing","failed"):
            if set(receipt)-{"index","status","detail"} or len(str(receipt.get("detail") or ""))>500:
                raise ValidationError("产物失败回执无效")
            continue
        if status!="ready" or set(receipt)!={"index","status","size_bytes","sha256"}:
            raise ValidationError("产物成功回执无效")
        base=_guarded_base(job,attempt,node_uuid,transfer,index)
        p,raw=guarded.build_manifest(_data(),storage,base,full_digest=receipt["sha256"],full_size=receipt["size_bytes"])
        with _data().transaction() as tx:
            _guarded_active(tx,job,node_uuid,transfer,index)
            guarded.reserve(tx,p)
        guarded.write_verified(storage,p,raw)
        with _data().transaction() as tx:
            _guarded_active(tx,job,node_uuid,transfer,index)
            changed=guarded.commit(tx,p)
            if changed and job.runner_kind == 'venv':
                progress=_attempt(tx,job)
                updated={**progress.fields['artifact_delivery_json'],
                         'guarded_finalizing_started_at':system_now().isoformat()}
                tx.repository('TrainingJobAttempt').update(progress.key,
                    UpdateRecord({'artifact_delivery_json':updated}), expected_version=progress.version)
        ready[index]=p
    with _data().transaction() as tx:
        from .job_deletion import touch_project_scope
        touch_project_scope(tx,project_id=str(job.project_id),experiment_id=str(job.experiment_id))
        if outputs:
            _guarded_active(tx,job,node_uuid,transfer,0)
        exact=_attempt(tx,job)
        current=exact.fields["artifact_delivery_json"]
        results={}
        matches_by_name = {output.name: [] for output in outputs}
        for index,receipt in enumerate(receipts):
            row = expansion[index] if is_expanded else None
            output = outputs[row["rule_index"]] if row is not None else outputs[index]
            logical_path = row["path"] if row is not None else output.path
            display_name = output.name
            if output.mode == "files" and index in ready:
                display_name = logical_path
                if len(display_name) > 200:
                    basename = logical_path.rsplit("/", 1)[-1]
                    display_name = basename[:170] + "-" + hashlib.sha256(logical_path.encode()).hexdigest()[:12]
            if index in ready:
                p=ready[index]
                artifact=register_artifact(ActorContext(user_id=0,service_caller_plugin_id=_current_caller_plugin_id(),_is_service=True),
                    str(job.id),artifact_type=output.type,name=display_name,object_key=p["key"],size_bytes=receipt["size_bytes"],
                    sha256=receipt["sha256"],source="runner",
                    content_type="application/zip" if output.mode=="directory" else "application/octet-stream",
                    metadata={"attempt_id":str(exact.key.id),"logical_path":logical_path,
                        "guarded_protocol":guarded.PROTOCOL,
                        **({"archive_format":"zip","archive_filter":output.pattern,"archive_member_count":row["member_count"]} if output.mode=="directory" else {}),
                        **({"output_rule":output.name} if output.mode=="files" else {})},transaction=tx,guarded_verified=True)
                result={"status":"ready","artifact_id":artifact["id"]}
                if output.mode == "directory":
                    result["member_count"] = row["member_count"]
            else:
                result={"status":receipt["status"]}
                if row is not None:
                    if row.get("detail"):result["detail"]=row["detail"]
                elif receipt.get("detail"):result["detail"]=str(receipt["detail"])[:500]
            if output.mode == "files":
                matches_by_name[output.name].append({"path":logical_path, **result})
            else:
                results[output.name] = result
        for output in outputs:
            if output.mode != "files":
                continue
            matches = matches_by_name[output.name]
            statuses = {match["status"] for match in matches}
            state = "failed" if "failed" in statuses or ("missing" in statuses and "ready" in statuses) else (
                "missing" if "missing" in statuses else "ready")
            results[output.name] = {"status":state, "matches":matches,
                "artifact_ids":[match["artifact_id"] for match in matches if match["status"]=="ready"]}
        tx.repository("TrainingJobAttempt").update(exact.key,UpdateRecord({"artifact_delivery_json":{**current,"results":results}}),
            expected_version=exact.version)
    finalized = True
    if current.get("process_terminal"):
        finalized = _finalize_staged(job,{**current,"results":results})
    else:
        _log_collection_result(job,transfer,outputs,results)
    return {**_finish_result(outputs,results), **({"delivery_pending": True} if not finalized else {})}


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
    attempt = _attempt(_data(), job)
    current = attempt.fields['artifact_delivery_json'] if attempt is not None else {}
    if (job.state != 'completed' and not current.get('process_terminal')) or job.state in {'cancelled', 'preempted', 'killed'}:
        raise Conflict('产物交付已结束')
    if not transfer_id or current.get('transfer_id') != transfer_id:
        raise Forbidden('产物上传凭据与执行不匹配')
    outputs = parse_artifact_outputs(job.repro_bundle.get('artifact_outputs', []))
    if 'results' in current:
        finalized = _finalize_staged(job, current)
        return {**_finish_result(outputs, current['results']), **({"delivery_pending": True} if not finalized else {})}
    if (_guarded_expired(job,current) if current.get('guarded_protocol')==guarded.PROTOCOL else _collection_expired(job,current)):
        raise Conflict('产物交付已结束')
    if current.get("guarded_protocol")==guarded.PROTOCOL:
        return _finish_guarded(job,attempt,current,outputs,receipts,node_uuid)
    if expanded_outputs(outputs):
        raise Conflict("匹配产物只允许受控分块上传")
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
            UpdateRecord({'artifact_delivery_json': {**current, 'transfer_id': transfer_id, 'results': results}}),
            expected_version=attempt.version,
        )
    # Historical direct upload rights cannot be proven drained by a successful receipt.
    # Preserve incoming objects; scoped legacy cleanup remains pending.
    finalized = True
    if current.get('process_terminal'):
        finalized = _finalize_staged(job, {**current, 'results': results})
    else:
        # A historical already-terminal job is not reclassified.
        _log_collection_result(job, transfer_id, outputs, results)
    return {**_finish_result(outputs, results), **({"delivery_pending": True} if not finalized else {})}


@caller_required(*RUNNERS)
def api_runner_artifact_recovery() -> dict:
    caller = _current_caller_plugin_id()
    runner_kind = caller.removeprefix('training-runner-')
    data = _data()
    attempts = []
    for page in range(1, 101):
        result = data.repository('TrainingJobAttempt').list(DataQuery(
            filters=(DataFilter('runner_kind', 'eq', runner_kind), DataFilter('artifact_cleanup_pending', 'eq', True),
                     DataFilter('state', 'in', tuple(sorted(_TERMINAL | {'running', 'dispatching', 'allocating'})))),
            select=('job_id', 'runner_exec_handle', 'runner_resource_id', 'assigned_node_uuids_json', 'artifact_delivery_json'),
            ordering=(DataSort('attempt_no'), DataSort('id')), page=page, page_size=100,
        ))
        attempts.extend(row for row in result.records if not (row.fields['artifact_delivery_json'] or {}).get('publication_pause'))
        if len(attempts) >= 100 or page * 100 >= result.total:
            break
    attempts = attempts[:100]
    jobs = JobQueryRepository(data).get_many(tuple(dict.fromkeys(str(row.fields['job_id']) for row in attempts)))
    items = []
    for attempt in attempts:
        job = jobs.get(str(attempt.fields['job_id']))
        handle = attempt.fields['runner_exec_handle']
        resource = attempt.fields['runner_resource_id']
        nodes = attempt.fields['assigned_node_uuids_json']
        collection = attempt.fields['artifact_delivery_json'] or {}
        process_terminal = collection.get('process_terminal')
        if collection.get('publication_pause'):
            continue
        if (
            job is None or (job.state not in _TERMINAL and not process_terminal) or job.runner_exec_handle != handle or not handle or not resource
            or len(nodes) != 1 or tuple(nodes) != tuple(job.assigned_node_uuids) or job.runner_kind != runner_kind
        ):
            continue
        try:
            generation=_guarded_dispatch_generation(data,job,nodes[0])
        except Conflict:
            # Historical direct-grant attempt cannot be reconstituted as a
            # trusted new guarded transfer. Keep remediation pending.
            continue
        items.append({
            'job_id': str(job.id), 'project_id': str(job.project_id),
            **({"attempt_generation":generation} if generation is not None else {}), 'exec_handle_id': handle,
            'resource_id': resource, 'node_uuid': nodes[0], 'state': 'completed' if process_terminal else job.state,
            **({'publication_epoch':collection['publication_epoch']} if collection.get('publication_epoch') else {}),
            **({'process_terminal': True} if process_terminal else {}),
            'actor_context': {'user_id': job.submitted_by_user_id, 'service_caller_plugin_id': caller},
        })
    return {'items': items}


@caller_required(*RUNNERS)
def api_runner_artifact_cleanup_done(
    *, job_id: str, exec_handle_id: str, node_uuid: str, reason: str = '', finalize_only: bool = False, publication_epoch: int = 0,
) -> dict:
    job = _runner_job(job_id, exec_handle_id, node_uuid)
    if type(reason) is not str or len(reason) > 500 or type(finalize_only) is not bool:
        raise ValidationError('产物收集失败原因无效')
    attempt = _attempt(_data(), job)
    collection = dict(attempt.fields['artifact_delivery_json'] or {}) if attempt else {}
    if job.runner_kind == 'venv' and attempt is None and parse_artifact_outputs(job.repro_bundle.get('artifact_outputs', [])):
        raise Conflict('缺少产物执行记录，禁止自动回收')
    if type(publication_epoch) is not int or publication_epoch != int(collection.get('publication_epoch',0)):
        raise Conflict('产物收集恢复世代已更新')
    if job.state not in _TERMINAL and not collection.get('process_terminal'):
        raise Conflict('任务尚未结束')
    if attempt is not None and attempt.fields['artifact_cleanup_pending']:
        outputs = parse_artifact_outputs(job.repro_bundle.get('artifact_outputs', []))
        transfer_id = collection.get('transfer_id')
        if job.runner_kind == 'venv' and collection.get('process_terminal'):
            outcomes = collection.get('results')
            complete = isinstance(outcomes, dict) and all(
                (outcomes.get(o.name, {}).get('status') == 'ready' or
                 not o.required and outcomes.get(o.name, {}).get('status') == 'missing')
                for o in outputs)
            if (not complete and not collection.get('publication_discard')) or collection.get('publication_pause'):
                if not collection.get('publication_pause'):
                    collection['publication_pause'] = {
                        'reason': 'output_not_verified' if outcomes is not None else 'delivery_incomplete',
                        'paused_at': system_now().isoformat(),
                    }
                    _data().repository('TrainingJobAttempt').update(attempt.key,
                        UpdateRecord({'artifact_delivery_json': collection}), expected_version=attempt.version)
                return {'cleaned': False, 'finalized': False, 'publication_paused': True}
        if 'results' not in collection and collection.get('process_terminal'):
            detail = '产物收集超时' if '超时' in reason else '产物收集超时或上传失败'
            if not transfer_id and '超时' in reason and _collection_expired(job, collection):
                detail = '产物等待收集超时'
            collection['results'] = {o.name: {'status': 'failed', 'detail': detail} for o in outputs}
            _data().repository('TrainingJobAttempt').update(RecordKey(attempt.key.id),
                UpdateRecord({'artifact_delivery_json': collection}), expected_version=attempt.version)
        if collection.get('process_terminal'):
            if not _finalize_staged(job, collection):
                return {"cleaned": False, "finalized": False, "delivery_pending": True}
        elif transfer_id and 'results' not in collection and outputs:
            detail = reason if re.fullmatch(r'节点产物上传失败: HTTP [1-5][0-9]{2}', reason) else '原产物收集未完成'
            collection['results'] = {o.name: {'status': 'failed', 'detail': detail} for o in outputs}
            _data().repository('TrainingJobAttempt').update(RecordKey(attempt.key.id),
                UpdateRecord({'artifact_delivery_json': collection}), expected_version=attempt.version)
            _log_collection_result(job, transfer_id, outputs, collection['results'])
        if finalize_only:
            return {'cleaned': False, 'finalized': True}
        # Guarded intents persist for exact tombstone recovery. Historical direct
        # incoming objects are not safely deletable from URL expiry alone.
        # Re-read after terminal settlement, which also updates the attempt version.
        latest = _attempt(_data(), job)
        if latest is not None and latest.fields['artifact_cleanup_pending']:
            _data().repository('TrainingJobAttempt').update(RecordKey(latest.key.id),
                UpdateRecord({'artifact_cleanup_pending': False}), expected_version=latest.version)
    return {'cleaned': not finalize_only, 'finalized': True}
