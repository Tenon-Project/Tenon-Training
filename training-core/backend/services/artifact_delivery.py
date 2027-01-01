"""训练产物交付服务：Runner 上报产物、保护传输、终态冻结与回收审批。"""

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
    """取回已加载 training-core 插件的数据客户端。"""
    from .. import _get_plugin

    return _get_plugin().ctx.data


def _runner_job(job_id: str, exec_handle_id: str, node_uuid: str) -> TrainingJobDTO:
    """校验调用方是对应 Runner 插件、且句柄与节点匹配当前任务执行。

    Args:
        job_id: 训练任务 ID。
        exec_handle_id: Runner 执行句柄。
        node_uuid: 上报节点 UUID。

    Returns:
        匹配的 TrainingJobDTO。

    Raises:
        NotFound: 任务不存在。
        Forbidden: 调用方插件身份、执行句柄或节点与任务执行不匹配。
    """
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
    """取回任务当前执行对应的最新 attempt 记录；无匹配时返回 None。"""
    return next(iter(data.repository('TrainingJobAttempt').list(DataQuery(
        filters=(DataFilter('job_id', 'eq', str(job.id)),
                 DataFilter('project_id', 'eq', str(job.project_id)),
                 DataFilter('runner_kind', 'eq', job.runner_kind),
                 DataFilter('runner_exec_handle', 'eq', job.runner_exec_handle)),
        select=_ATTEMPT_FIELDS, ordering=(DataSort('attempt_no', 'desc'),), page_size=1,
    )).records), None)


def _expired(job: TrainingJobDTO, now=None) -> bool:
    """判断任务是否已超过终态后的产物交付窗口。"""
    return bool(job.finished_at and (now or system_now()) >= job.finished_at + timedelta(seconds=EXPIRY_SECONDS))


def output_results(job: TrainingJobDTO) -> list[dict[str, object]]:
    """汇总任务声明的产物输出及其当前交付状态。

    状态优先级为：已记录的单产物结论 > 暂停提示 > 按任务状态与交付窗口
    推导的默认状态（skipped / failed / uploading / pending）。

    Args:
        job: 训练任务 DTO。

    Returns:
        产物输出 payload 与状态合并后的列表；无声明输出时为空列表。
    """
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
    """仅恢复已暂停、仍属当前执行且未回收的 Venv 产物交付。

    在同事务内以 membership_version 乐观锁复核权限，校验 runner 类型、
    任务非终态、cleanup 待处理、进程终态已冻结、暂停中且尚无结论，
    随后解除暂停并推进 publication_epoch。

    Args:
        actor: 调用者上下文。
        job_id: 训练任务 ID。

    Returns:
        含 accepted 与新 publication_epoch 的字典。

    Raises:
        Forbidden: 匿名、服务身份或发起人不具备代码编辑权限。
        NotFound: 任务不存在。
        Conflict: 不存在可恢复的暂停上传。
    """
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
    """报告产物回收是否处于暂停态，以及本次暂停是否可被用户恢复。

    Args:
        job: 训练任务 DTO。

    Returns:
        含 paused 标志与可恢复标志的字典。
    """
    attempt = _attempt(_data(), job) if job.runner_exec_handle else None
    collection = dict(attempt.fields['artifact_delivery_json'] or {}) if attempt else {}
    paused = bool(collection.get('publication_pause') and attempt and attempt.fields['artifact_cleanup_pending'])
    return {'artifact_collection_paused': paused,
            'artifact_collection_recoverable': paused and 'results' not in collection and job.runner_kind == 'venv'
            and job.state not in _TERMINAL and len(job.assigned_node_uuids) == 1
            and bool(collection.get('process_terminal')) and collection.get('guarded_protocol') in (None, guarded.PROTOCOL)}


DISCARD_OPERATION = 'training.artifacts.discard_unpublished'


def _discard_scope(job, attempt, collection):
    """构造产物放弃审批的精确范围快照（任务、执行、节点、世代与传输 ID）。"""
    return {
        'job_id': str(job.id), 'project_id': str(job.project_id),
        'attempt_id': str(attempt.key.id), 'exec_handle_id': job.runner_exec_handle,
        'node_uuid': job.assigned_node_uuids[0],
        'publication_epoch': int(collection.get('publication_epoch', 0)),
        'transfer_id': collection.get('transfer_id') or '',
        'paused_at': collection['publication_pause']['paused_at'],
    }


def _discard_resource(scope):
    """把放弃范围快照规范化序列化后取 SHA-256，作为审批资源标识。"""
    import json
    return hashlib.sha256(json.dumps(scope, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def request_publication_discard(actor, job_id, *, request_token):
    """为「永久放弃本次未完成上传的产物」发起 Guard 审批。

    Args:
        actor: 调用者上下文。
        job_id: 训练任务 ID。
        request_token: 前端确认标识，参与幂等键派生。

    Returns:
        含审批状态与 approval_id 的字典。

    Raises:
        ValidationError: 确认标识格式非法。
        Forbidden: 发起人不具备项目权限。
        Conflict: 没有可明确放弃的暂停产物。
    """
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
    """执行已通过审批的产物放弃：落库放弃意图并推进发布世代。

    范围摘要必须与审批资源一致，且放弃范围与当前交付状态完全吻合，
    否则视为旧审批失效。已有相同资源与审批单的放弃记录时幂等重放。

    Args:
        actor: 执行者上下文（Guard 审批通过后的执行身份）。
        scope: 审批时冻结的放弃范围快照。
        resource: 范围快照的 SHA-256 资源标识。
        approval_id: 审批单 ID。

    Returns:
        含 accepted 与 replayed 标志的字典。

    Raises:
        Forbidden: 范围不匹配或执行者不具备项目管理员权限。
        NotFound: 任务不存在。
        Conflict: 执行尝试不存在，或发布世代已变化导致旧审批无效。
    """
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
    # 使能正常精确 Runner 回收流程的是已批准的持久意图，而不是请求者的
    # 缓存权限或直接调用清理接口。
    return {'accepted':True,'replayed':False}


def _deadline_expired(timestamp: object, seconds: int, now=None) -> bool:
    """判断带 ISO 时间戳的租约是否已过期；时间戳缺失、非法或来自未来均视为过期。"""
    from datetime import datetime

    try:
        started = datetime.fromisoformat(timestamp)
    except (KeyError, ValueError, TypeError):
        return True
    now = now or system_now()
    return started.tzinfo is None or started > now or now >= started + timedelta(seconds=seconds)


def _collection_expired(job: TrainingJobDTO, current: dict, now=None) -> bool:
    """判断当前产物交付集合是否已超出租约窗口。

    Args:
        job: 训练任务 DTO。
        current: 当前交付集合状态。
        now: 当前时间基准，缺省取系统时间。

    Returns:
        是否已过期。
    """
    # 没有起始时间戳的既有传输沿用原到期时间。只有新提交的保护传输
    # 才启动新的租约。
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
    """把产物收集失败结论写入任务日志流，供用户在时间线上看到原因。

    只输出安全白名单内的详情文案，并按 64 行分批写入避免单次过大。

    Args:
        job: 训练任务 DTO。
        event_id: 本次收集的事件标识，用于日志幂等。
        outputs: 任务声明的产物输出集合。
        results: 各产物的收集结论。
    """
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


def _settle_capture_failure(event: dict, facts=None) -> dict:
    """将已核实的计算结果与日志完整性分开结算，旧无凭证终态保持保守。"""
    from .reliable_exit import confirmed_successful_exit
    if (event.get("runner_kind") == "venv" and event.get("exit_code") == 0
            and event.get("logs_incomplete") is True
            and (event.get("failure_type") == "logs_incomplete"
                 or (facts and not event.get("failure_type") and not confirmed_successful_exit(facts)))):
        handle = event.get("handle_id") or event.get("exec_handle") or event.get("runner_exec_handle")
        if (confirmed_successful_exit(facts) and event.get("state") == "completed"
                and handle == facts["handle"] and event.get("node_uuid") == facts["node_uuid"]
                and event.get("finished_at") == facts["process"].get("finished_at")):
            return {k: v for k, v in event.items() if k not in ("failure_type", "failure_reason", "error")}
        return {**event, "state": "failed", "failure_type": "logs_incomplete",
                "failure_reason": "训练日志捕获不完整", "error": "训练日志捕获不完整"}
    return event


def stage_process_terminal(job: TrainingJobDTO, event: dict, *, data, gang_root: bool = False) -> dict | None:
    """冻结已核验成功的进程退出事实，并推迟任务最终结算。

    仅由内部调度器在核对 Runner 身份后调用。原始进程时间戳与退出码在
    重试之间不可改写。返回 None 表示持久延迟等待，返回 dict 表示可以
    结算的终态事件。

    Args:
        job: 训练任务 DTO。
        event: Runner 终态事件数据。
        data: 数据客户端。
        gang_root: 是否为 gang 根任务（无唯一输出归属）。

    Returns:
        可结算的终态事件字典，或表示延迟等待的 None。

    Raises:
        Forbidden: 产物收集与任务执行不匹配。
        Conflict: 任务执行记录尚未就绪。
    """
    from .reliable_exit import current_exit, delivery_complete
    reliable_exit = current_exit(data, job)
    if reliable_exit and event.get("state") == "completed":
        process = reliable_exit["process"]
        if (process.get("status") != "completed" or type(process.get("exit_code")) is not int
                or process["exit_code"] != 0 or type(event.get("exit_code")) is not int or event["exit_code"] != 0):
            raise Conflict("成功终态与已确认的进程退出结果不符")
    if reliable_exit and not delivery_complete(data, job, reliable_exit):
        return None
    outputs = parse_artifact_outputs(job.repro_bundle.get('artifact_outputs', []))
    if not outputs:
        return _settle_capture_failure(event, reliable_exit)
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
        # 不持久化原始 stdout/stderr 尾部或任意远端错误详情。
        source = {k: event[k] for k in ('job_id', 'node_uuid', 'runner_kind', 'started_at', 'finished_at', 'exit_code', 'ts', 'logs_incomplete') if k in event}
        source.update(handle_id=handle, state='completed')
        if (event.get("runner_kind") == "venv" and event.get("exit_code") == 0
                and event.get("logs_incomplete") is True
                and event.get("failure_type") == "logs_incomplete"):
            source["failure_type"] = "logs_incomplete"
        terminal = {'event': source, 'staged_at': system_now().isoformat(), 'event_id': uuid4().hex}
        # 现有收集器只绑定唯一一次执行与单个节点。gang 根任务没有明确
        # 的输出归属，因此绝不把它的产物报成成功，也不无限等待一个
        # 不可能完成的收集。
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
    return _settle_capture_failure(event, reliable_exit)


def _finalize_staged(job: TrainingJobDTO, current: dict) -> bool:
    """把已冻结的进程终态事件交给调度器结算，返回是否已完成终态。

    Args:
        job: 训练任务 DTO。
        current: 当前交付集合状态。

    Returns:
        终态是否已完成。

    Raises:
        Conflict: 任务产物终态尚未完成。
    """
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
    # 调度器只应用延迟事件一次，并用进程退出时间戳（而非上传完成时间）
    # 结算 GPU 账务。
    result = handle_runner_exec_state_changed_v3(_get_plugin(), dict(terminal['event']))
    if not result.get('terminal'):
        raise Conflict('任务产物终态尚未完成')
    return True


def _prefix(job: TrainingJobDTO, attempt_id: str) -> str:
    """构造本次执行产物的对象存储键前缀。"""
    return f'artifacts/{job.project_id}/{job.id}/{attempt_id}'


def _transfer_key(prefix: str, transfer_id: str, name: str) -> str:
    """构造单次传输中某个产物名的接收对象键（名称以摘要形式参与）。"""
    return f'{prefix}/incoming/{transfer_id}/{hashlib.sha256(name.encode()).hexdigest()}'


@caller_required(*RUNNERS)
def api_runner_artifact_inputs(*, job_id: str, exec_handle_id: str, node_uuid: str) -> dict:
    """向 Runner 下发本次执行的输入产物清单与下载地址。

    保护（guarded/）输入走分块协议并附带清单校验，普通输入签发预签名
    URL；venv 任务额外下发代码归档快照地址。

    Args:
        job_id: 训练任务 ID。
        exec_handle_id: Runner 执行句柄。
        node_uuid: 上报节点 UUID。

    Returns:
        含输入文件清单，必要时含 project_id、代码归档引用与协议标识的字典。

    Raises:
        Conflict: 任务已结束，不允许再下载输入产物。
        NotFound: 输入产物已删除或跨项目不可访问。
        ValidationError: 输入产物未校验或超过大小上限。
        Forbidden: 调用方身份或执行绑定与任务不匹配。
    """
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
    """按偏移向 Runner 提供单个输入产物的已校验分块内容。

    Args:
        job_id: 训练任务 ID。
        exec_handle_id: Runner 执行句柄。
        node_uuid: 上报节点 UUID。
        artifact_id: 输入产物 ID。
        path: 任务内的产物路径。
        offset: 起始字节偏移。

    Returns:
        含任务绑定信息与分块内容的字典。

    Raises:
        Conflict: 任务已结束，不允许再下载输入产物。
        Forbidden: 该产物未绑定到此任务路径。
        NotFound: 输入产物已删除或跨项目不可访问。
    """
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
    """为 Runner 准备本次执行的输出产物上传会话。

    按当前交付状态分派：暂停、已过期、已冻结待结算、legacy 未决、
    无需上传等情形直接返回对应标志；否则提交新的保护传输并返回逐文件
    的续传游标与协议参数。

    Args:
        job_id: 训练任务 ID。
        exec_handle_id: Runner 执行句柄。
        node_uuid: 上报节点 UUID。

    Returns:
        含 files 清单与协议、transfer_id、续传偏移等字段的字典。

    Raises:
        Forbidden: 保护产物收集要求精确单节点执行，或调用方身份不匹配。
        Conflict: 保护传输的派发世代无法验证。
    """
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
        # 历史的直接授权传输无法安全转换为不可变保护状态。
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
    """判断保护协议的交付或终态冻结租约是否已过期。"""
    if "guarded_finalizing" not in current:
        return _collection_expired(job,current)
    from datetime import datetime
    try:started=datetime.fromisoformat(current["guarded_finalizing_started_at"])
    except (KeyError,ValueError,TypeError):return True
    if started.tzinfo is None:return True
    now=system_now()
    return started>now or now>=started+timedelta(seconds=GUARDED_FINALIZATION_SECONDS)


def _guarded_dispatch_generation(data,job,node_uuid):
    """从派发身份持久事件解析 venv 保护产物的派发世代（队列条目版本）。

    Raises:
        Conflict: 派发身份凭据缺失，或与任务、句柄、节点、runner 类型不匹配。
    """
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
    """读取并校验指定文件的持久续传游标（next_offset 与 last_size 必须同生同灭）。

    Raises:
        Conflict: 游标 shape 非法、超出上限或两字段不自洽。
    """
    value=(current.get("guarded_offsets") or {}).get(str(index),{"next_offset":0,"last_size":0})
    if type(value) is not dict or set(value)!={"next_offset","last_size"}:
        raise Conflict("invalid guarded artifact durable offset")
    guarded.bounded_int(value["next_offset"],upper=guarded.ARTIFACT_LIMIT)
    guarded.bounded_int(value["last_size"],upper=guarded.CHUNK_LIMIT)
    if (value["next_offset"]==0)!=(value["last_size"]==0):raise Conflict("invalid guarded artifact durable offset")
    return value


def _guarded_committed_offsets(job, attempt, transfer):
    """汇总本次传输各文件已提交的续传偏移；传输 scope 变化时拒绝。

    Raises:
        Conflict: 交付集合中的 transfer_id 与请求的传输不一致。
    """
    current=attempt.fields["artifact_delivery_json"] or {}
    if current.get("transfer_id") not in (None,transfer):
        raise Conflict("artifact transfer offset scope changed")
    return {int(index):_guarded_cursor(current,int(index))["next_offset"] for index in (current.get("guarded_offsets") or {})}


def _guarded_base(job,attempt,node_uuid,transfer,index):
    """构造保护分块归属基址（任务、执行、节点、传输与文件索引）。"""
    return {"job_id":str(job.id),"project_id":str(job.project_id),"experiment_id":str(job.experiment_id),
            "attempt_id":str(attempt.key.id),"exec_handle_id":job.runner_exec_handle,"node_uuid":str(node_uuid),
            "transfer_id":transfer,"index":index}


def _guarded_active(transaction,job,node_uuid,transfer,index):
    """确认任务与交付集合当前仍接受该文件 index 的保护分块写入，并施加 CAS。

    Args:
        transaction: 当前数据事务。
        job: 训练任务 DTO。
        node_uuid: 上报节点 UUID，必须是唯一节点。
        transfer: 传输 ID。
        index: 文件索引。

    Returns:
        分块归属基址字典。

    Raises:
        Conflict: 派发世代不可验证、任务已不再接受写入、执行记录缺失，
            或交付集合已关闭（索引越界、暂停、缺终态、已过期或已出结论）。
    """
    # 与自有删除路径相同的 job 版本 CAS：任何新的认领或已提交元数据
    # 都不能跨过转向 deleted 或已完成收集的状态迁移。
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
    # Job CAS 串行化所有已声明的输出索引。attempt 行同时串行化
    # 不触碰 Job 的 prepare/finish/recovery 状态迁移。
    transaction.repository("TrainingJobAttempt").update(attempt.key,
        UpdateRecord({"artifact_delivery_json":current}),expected_version=attempt.version,select=("artifact_delivery_json",))
    return _guarded_base(job,attempt,node_uuid,transfer,index)


@caller_required(*RUNNERS)
def api_accept_runner_artifact_manifest(*, job_id, exec_handle_id, node_uuid, transfer_id, files):
    """在接纳任何分块之前，先冻结已经过校验的受签名节点展开清单。

    Args:
        job_id: 训练任务 ID。
        exec_handle_id: Runner 执行句柄。
        node_uuid: 上报节点 UUID。
        transfer_id: 传输 ID。
        files: Runner 上报的展开文件清单。

    Returns:
        含 accepted、展开协议标识与各文件续传偏移的字典。

    Raises:
        ValidationError: 任务未声明匹配产物，或展开清单校验失败。
        Conflict: 展开清单已冻结、与既有清单不一致，或未在分块前登记。
    """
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
    """由归属基址与分块元数据构造保护写入意图 payload。"""
    return guarded.intent_payload(job=base["job_id"],project=base["project_id"],experiment=base["experiment_id"],
        attempt=base["attempt_id"],handle=base["exec_handle_id"],node=base["node_uuid"],
        transfer=base["transfer_id"],index=base["index"],key=key,digest=digest,size=size,kind=kind,offset=offset)


@caller_required(*RUNNERS)
def api_push_runner_artifact_chunk(*,job_id,exec_handle_id,node_uuid,transfer_id,index,offset,chunk_sha256,body_b64):
    """接收并持久化一个保护分块：先登记意图并预留游标，再写存储后提交。

    分块内容不入库、不进 outbox；崩溃或迟到删除只会留下精确的 pending
    回执，仍可在保护桶内按同键墓碑化。

    Args:
        job_id: 训练任务 ID。
        exec_handle_id: Runner 执行句柄。
        node_uuid: 上报节点 UUID。
        transfer_id: 传输 ID。
        index: 文件索引。
        offset: 分块起始偏移。
        chunk_sha256: 分块摘要。
        body_b64: Base64 编码的分块内容。

    Returns:
        含 accepted、下一偏移与分块摘要的字典。

    Raises:
        Conflict: 交付集合已关闭、超出冻结展开清单、已进入终态冻结、
            提交偏移冲突或缺少重放偏移回执。
    """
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
    # 数据库与 outbox 中都不保存内容。崩溃或迟到删除只会留下精确的
    # pending 回执，它仍然可以在保护桶内被墓碑化。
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
    """校验全部产物回执、冻结终态声明，再登记产物并返回收集结论。

    Args:
        job: 训练任务 DTO。
        attempt: 当前执行尝试记录。
        current: 当前交付集合状态。
        outputs: 任务声明的产物输出集合。
        receipts: Runner 上报的逐文件回执。
        node_uuid: 上报节点 UUID。

    Returns:
        产物收集结论字典。

    Raises:
        ValidationError: 回执数量、顺序、shape 或摘要非法。
        Conflict: 展开清单未登记、与冻结清单不匹配、分块尚未完整，
            或终态回执冲突。
    """
    expansion = current.get("guarded_expansion")
    is_expanded = expanded_outputs(outputs)
    if is_expanded and not isinstance(expansion, list):
        raise Conflict("产物展开清单未登记")
    count = len(expansion) if is_expanded else len(outputs)
    if type(receipts) is not list or len(receipts)!=count:
        raise ValidationError("产物回执数量不匹配")
    # 在读取任何保护分块之前先冻结精确的终态声明。重试可以重放相同
    # 元数据，但不能追加迟到的分块，也不能在校验后替换成另一份
    # 大小与摘要。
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
            # 成功的输出必须等到所有已认领分块都提交且总量精确一致
            # 才能冻结。失败的输出保留 pending 事实，供同键墓碑恢复。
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
    """汇总产物收集结论，列出仍未 ready 的必需产物。

    Args:
        outputs: 任务声明的产物输出集合。
        results: 各产物的收集结论。

    Returns:
        含 finished 与失败必需产物名单（及路径）的字典。
    """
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
    """接收 Runner 的产物上传完成回执，校验对象后登记产物并落库结论。

    保护协议交给 ``_finish_guarded`` 走分块清单校验；普通协议把 incoming
    对象合并为 verified 键并逐项核对大小与摘要，不一致即删除并报失败。

    Args:
        job_id: 训练任务 ID。
        exec_handle_id: Runner 执行句柄。
        node_uuid: 上报节点 UUID。
        transfer_id: 传输 ID。
        receipts: 逐产物上传回执。

    Returns:
        收集结论字典；终态尚未完成时附带 delivery_pending。

    Raises:
        Conflict: 产物交付已结束、匹配产物要求受控分块上传。
        Forbidden: 上传凭据与执行不匹配。
        ValidationError: 回执数量、顺序、shape 或对象大小/摘要不符。
    """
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
    # 成功回执无法证明历史直接上传权限已被排空。
    # 保留 incoming 对象；限定范围的 legacy 清理仍处于待处理状态。
    finalized = True
    if current.get('process_terminal'):
        finalized = _finalize_staged(job, {**current, 'results': results})
    else:
        # 历史上已处于终态的任务不会被重新分类。
        _log_collection_result(job, transfer_id, outputs, results)
    return {**_finish_result(outputs, results), **({"delivery_pending": True} if not finalized else {})}


@caller_required(*RUNNERS)
def api_runner_artifact_recovery() -> dict:
    """向调用方 Runner 插件返回仍待回收产物的执行清单。

    只返回绑定完整（终态或已冻结进程终态、句柄与节点一致、单节点）且
    未处于发布暂停的执行，跳过无法验证派发世代的历史直接授权尝试。

    Returns:
        含待回收执行条目列表的字典。
    """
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
            # 历史的直接授权尝试无法重建为可信的新保护传输。
            # 保持待处理状态。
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
    """确认节点侧产物清理完成：必要时冻结收集结论并解除 cleanup 待处理标志。

    venv 任务在产物未全部核验且未走放弃审批时会先置为发布暂停并返回，
    等待用户恢复或明确放弃。

    Args:
        job_id: 训练任务 ID。
        exec_handle_id: Runner 执行句柄。
        node_uuid: 上报节点 UUID。
        reason: 节点侧收集失败原因，限 500 字符。
        finalize_only: 是否只冻结终态而不解除清理待处理标志。
        publication_epoch: 调用方持有的发布世代，必须与当前一致。

    Returns:
        含 cleaned、finalized，必要时含 publication_paused / delivery_pending
        的字典。

    Raises:
        ValidationError: 失败原因或 finalize_only 类型非法。
        Conflict: 缺少执行记录、发布世代已更新或任务尚未结束。
    """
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
        # 保护意图持久保留，用于精确的墓碑恢复。历史直接上传的
        # incoming 对象不能仅凭 URL 过期就安全删除。
        # 终态结算后重新读取，结算同时会推进 attempt 版本。
        latest = _attempt(_data(), job)
        if latest is not None and latest.fields['artifact_cleanup_pending']:
            _data().repository('TrainingJobAttempt').update(RecordKey(latest.key.id),
                UpdateRecord({'artifact_cleanup_pending': False}), expected_version=latest.version)
    return {'cleaned': not finalize_only, 'finalized': True}
