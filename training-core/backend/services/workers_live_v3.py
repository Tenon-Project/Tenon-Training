"""Real Host adapters for training-core declared-data workers."""

from __future__ import annotations

from collections.abc import Mapping
from urllib.parse import urlsplit

from src.plugin_sdk import Log
from src.plugin_sdk.time import system_now

from .tensorboard_ingest_v3 import (
    TensorBoardIngestDependencies,
    TensorBoardIngestV3Service,
)
from .tensorboard_prepare_v3 import (
    MAX_EVENT_FILES,
    TensorBoardPrepareDependencies,
    TensorBoardPrepareV3Service,
)
from .tensorboard_session_v3 import (
    TensorBoardSessionDependencies,
    TensorBoardSessionV3Service,
)
from .code_snapshot_worker_v3 import (
    CodeSnapshotWorkerDependencies,
    CodeSnapshotWorkerV3Service,
    CredentialBinding,
    SourceArchive,
)
from .archival_v3 import ArchivalDependencies, ArchivalV3Service
from .log_ingest_v3 import LogIngestDependencies, LogIngestV3Service
from .outbox_publisher_v3 import (
    OutboxPublisherDependencies,
    OutboxPublisherV3Service,
    new_claim_token,
)
from .reconciler_v3 import JobReconcilerV3Service
from .settlement_v3 import SettlementV3Service
from .project_secrets_v3 import ProjectSecretDependencies, ProjectSecretV3Service
from .submission_v3 import SubmissionDependencies, SubmissionV3Service
from .resubmission_v3 import ResubmissionV3Service
from ..repositories.cancellation import CancellationV3Service
from ..dtos import ActorContext, SCHEDULER_PLUGIN_ID
from ..repositories.reconciler import ReconcileCandidate
from ..repositories.outbox_publisher import OutboxPublishRecord
from ..repositories.project_secrets import ProjectSecretRepository
from ..scheduler.guard_execution import QUEUE_GUARD_AUDIT_EVENTS, queue_audit_content


_OUTBOX_AUDIT_MODULES = {
    'training.code_snapshot.source_changed': 'TrainingProjects',
    'training.code_repository.requested': 'TrainingProjects',
    'training.code_repository.provisioned': 'TrainingProjects',
    'training.code_repository.ready': 'TrainingProjects',
    'training.code_repository.failed': 'TrainingProjects',
    'training.code_repository.retry_requested': 'TrainingProjects',
    "training.project.created": "TrainingProjects",
    "training.project.agent_threshold.updated": "TrainingProjects",
    "training.project.deleted": "TrainingProjects",
    "training.project.member.added": "TrainingProjects",
    "training.project.member.removed": "TrainingProjects",
    "training.project.member.role_changed": "TrainingProjects",
    "training.project.budget_source_transferred": "TrainingProjects",
    "training.project.over_committed": "TrainingProjects",
    "training.project.over_commit_cleared": "TrainingProjects",
    "training.dataset.version.created": "TrainingDatasets",
    "training.dataset.version.deleted": "TrainingDatasets",
    "training.dataset.version.merged": "TrainingDatasets",
    "training.dataset.deleted": "TrainingDatasets",
    "training.envpreset.version.created": "TrainingEnv",
    "training.envpreset.version.deleted": "TrainingEnv",
    "training.envpreset.deleted": "TrainingEnv",
    "training.experiment.created": "TrainingExperiments",
    "training.experiment.deleted": "TrainingExperiments",
    "training.job.submitted": "TrainingJobs",
    "training.job.cancelled": "TrainingJobs",
    "training.job.archived": "TrainingJobs",
    "training.job.state_changed": "TrainingJobs",
    "training.job.auto_retry_created": "TrainingJobs",
    "training.job.cleanup.replay.requested": "TrainingJobs",
    "training.archive.completed": "TrainingArchives",
    "training.user_pool.updated": "TrainingPools",
    "training.user_pool.cycle_reset": "TrainingPools",
    "training.webhook.created": "TrainingWebhooks",
    "training.webhook.updated": "TrainingWebhooks",
    "training.webhook.deleted": "TrainingWebhooks",
}


def project_secret_service_v3(plugin: object) -> ProjectSecretV3Service:
    def audit(action: str, actor: ActorContext, project_id: str, name: str) -> None:
        try:
            plugin.write_audit(
                actor.user_id,
                action,
                "TrainingSecrets",
                f"project_id={project_id} name={name}"[:1000],
            )
        except Exception as exc:
            Log.warning(
                f"[training-core/secrets] 审计写入失败 action={action} "
                f"error={type(exc).__name__}"
            )

    return ProjectSecretV3Service(plugin.ctx.data, ProjectSecretDependencies(
        claim=plugin.host_claim_secret,
        delete_claim=plugin.host_delete_claimed_secret,
        delete=plugin.host_delete_secret,
        resolve=plugin.host_resolve_secret,
        audit=audit,
        now=system_now,
    ))


def submission_service_v3(
    plugin: object, *, publish,
) -> SubmissionV3Service:
    from .code_delivery import default_training_snapshot, selected_training_snapshot

    secrets = project_secret_service_v3(plugin)
    return SubmissionV3Service(plugin.ctx.data, SubmissionDependencies(
        reject_sensitive_env_vars=secrets.reject_sensitive_env_vars,
        validate_secret_refs=secrets.validate_refs,
        validate_secret_bindings=secrets.validate_bindings,
        default_snapshot=default_training_snapshot,
        selected_snapshot=selected_training_snapshot,
        publish=publish,
    ))


def resubmission_service_v3(plugin: object, *, publish) -> ResubmissionV3Service:
    submission = submission_service_v3(plugin, publish=publish)
    return ResubmissionV3Service(plugin.ctx.data, submission.submit)


def cancellation_service_v3(plugin: object, *, publish) -> CancellationV3Service:
    return CancellationV3Service(plugin.ctx.data, publish)


def _outbox_actor_id(payload: Mapping[str, object]) -> int:
    for key in (
        "actor_user_id", "submitted_by_user_id", "created_by_user_id", "created_by_id",
        "updated_by_user_id", "deleted_by_user_id", "owner_user_id", "user_id",
        "budget_source_user_id",
    ):
        value = payload.get(key)
        if type(value) is int and value > 0:
            return value
        if type(value) is str and value.isascii() and value.isdecimal() and int(value) > 0:
            return int(value)
    return 1


def _outbox_audit_content(record: OutboxPublishRecord) -> str:
    values = [
        f"event_id={record.id}",
        f"event_type={record.event_type}",
        f"aggregate_id={record.aggregate_id}",
    ]
    for key in (
        "project_id", "job_id", "experiment_id", "dataset_id", "version_id",
        "preset_id", "member_user_id", "old_state", "new_state", "state", "reason",
        "failure_type", "caller_plugin_id",
        "webhook_id", "changed_fields", "enabled",
        'operation_id', 'repository_id', 'repository_name', 'snapshot_id',
    ):
        value = record.payload.get(key)
        if value not in (None, ""):
            values.append(f"{key}={str(value)[:120]}")
    return " ".join(values)[:1000]


WHEELHOUSE_EVENT_TYPES = frozenset({
    'training.env.wheelhouse.ready',
    'training.env.wheelhouse.failed',
})


def _push_wheelhouse_terminal_event(plugin: object, record: OutboxPublishRecord) -> None:
    """把构建终态事件转成实时流推送（worker 异常路径的兜底）。"""
    from . import wheelhouse_log as wheelhouse_log_service

    payload = record.payload
    build_id = str(payload.get('build_id') or '').strip()
    if not build_id:
        return
    status = 'ready' if record.event_type.endswith('.ready') else 'failed'
    stream_id = f'{wheelhouse_log_service.WHEELHOUSE_LOG_STREAM_PREFIX}/{build_id}'
    try:
        plugin.host_open_realtime_stream(
            stream_id,
            owner_actor_context={
                'user_id': int(_outbox_actor_id(payload) or 0),
                'username': '',
                'is_superuser': False,
            },
            transport='sse',
            metadata={
                'build_id': build_id,
                'env_preset_version_id': str(payload.get('env_preset_version_id') or ''),
                'project_id': str(payload.get('project_id') or ''),
            },
            shared=True,
        )
    except ValueError as exc:
        message = str(exc).lower()
        if 'already exists' not in message and '流已存在' not in str(exc):
            Log.debug(
                f"[training-core/wheelhouse] 兜底流注册失败 build={build_id}: {type(exc).__name__}"
            )
            return
    try:
        plugin.host_push_realtime_event(
            stream_id,
            wheelhouse_log_service.WHEELHOUSE_STATUS_EVENT,
            {
                'build_id': build_id,
                'env_preset_version_id': str(payload.get('env_preset_version_id') or ''),
                'status': status,
                'error_message': str(payload.get('error_message') or '')[:1000],
            },
            seq=0,
        )
    except Exception as exc:
        Log.debug(
            f"[training-core/wheelhouse] 兜底终态推送失败 build={build_id}: {type(exc).__name__}"
        )


def outbox_publisher_service_v3(
    plugin: object,
    *,
    inline_receipt_payloads: Mapping[str, bytes] | None = None,
) -> OutboxPublisherV3Service:
    def consume(record: OutboxPublishRecord) -> None:
        from .reliable_logs import LOG_FRAME_EVENT
        from ..reliable_log_keys import PLATFORM_LOG_PUSH_EVENT
        if record.event_type == PLATFORM_LOG_PUSH_EVENT:
            log_ingest_service_v3(plugin).push_platform_log(str(record.payload['intent_id']))
            return
        from ..repositories.reliable_output_retention import BUSINESS_OUTPUT_DELETE_EVENT, GUARDED_PURGE_EVENT, consume_guarded_tombstone
        if record.event_type == BUSINESS_OUTPUT_DELETE_EVENT:
            result=plugin.ctx.business_logs.execution_delete_output(outbox_id=record.id)
            if not result.get('logically_deleted'):
                raise RuntimeError('业务日志删除尚未提交')
            return
        if record.event_type == GUARDED_PURGE_EVENT:
            consume_guarded_tombstone(record, lambda key,digest,size: plugin.ctx.object_storage.tombstone_immutable(
                key,expected_sha256=digest,expected_size=size))
            return
        from .reliable_batches import BATCH_EVENT,CLEANUP_EVENT,GAP_EVENT
        if record.event_type==BATCH_EVENT:
            log_ingest_service_v3(plugin).push_reliable_batch(record,inline_payloads=inline_receipt_payloads)
            return
        if record.event_type==GAP_EVENT:
            result=plugin.ctx.business_logs.execution_commit_gap(outbox_id=record.id)
            if result.get("status") not in ("accepted","duplicate","staged"):
                raise RuntimeError("可靠日志缺口尚未持久化")
            return
        if record.event_type==CLEANUP_EVENT:
            cleanup_reliable_output_batches_handler_v3(plugin,{"cursor_id":str(record.payload["cursor_id"]),
                "job_id":str(record.aggregate_id),"project_id":str(record.project_id)})
            return
        if record.event_type == LOG_FRAME_EVENT:
            receipt_id = str(record.payload['receipt_id'])
            raw_bytes = inline_receipt_payloads.get(receipt_id) if inline_receipt_payloads else None
            log_ingest_service_v3(plugin).push_reliable_receipt(receipt_id, raw_bytes=raw_bytes)
            return
        if record.event_type in QUEUE_GUARD_AUDIT_EVENTS:
            plugin.write_audit(
                record.payload["actor_user_id"], record.event_type, "TrainingScheduler",
                queue_audit_content(record.payload["result"]),
            )
            return
        module = _OUTBOX_AUDIT_MODULES.get(record.event_type)
        if module:
            plugin.write_audit(
                _outbox_actor_id(record.payload),
                record.event_type,
                module,
                _outbox_audit_content(record),
            )
        if record.event_type == 'training.env.preheat.release':
            plugin.ctx.packages.preheat_files(str(record.payload['job_id']), operation='release')
            return
        if record.event_type in WHEELHOUSE_EVENT_TYPES:
            # 构建终态的兜底推送：worker 内正常路径已推过一次，这里覆盖
            # worker 崩溃 / 构建记录被新的缓存维度取代等异常路径。
            _push_wheelhouse_terminal_event(plugin, record)
        if record.event_type in WHEELHOUSE_EVENT_TYPES or record.event_type == 'training.env.wheelhouse.requested':
            from .view_realtime_stream import publish_outbox_view_updates
            publish_outbox_view_updates(
                record.event_type, record.payload, project_id=str(record.project_id or ""),
                aggregate_id=str(record.aggregate_id or ""),
            )
            return
        if record.event_type == 'training.archive.pending':
            from .archival_v3 import enqueue_archive_on_settled

            enqueue_archive_on_settled(dict(record.payload), plugin.host_enqueue_task)
            return
        if record.event_type == 'training.code_repository.ready':
            # 仓库就绪后自动准备首个代码镜像：仓库是系统随项目自动开通的，
            # 若还要用户先去代码页「发布」才能提交训练，就不算无感。
            # 这里在事务外入队，避免在 Outbox 发布事务里产生外部副作用。
            from .code_snapshot_bootstrap import enqueue_first_snapshot

            try:
                from .view_realtime_stream import publish_outbox_view_updates
                publish_outbox_view_updates(
                    record.event_type,
                    record.payload,
                    project_id=str(record.project_id or ""),
                    aggregate_id=str(record.aggregate_id or ""),
                )
            except Exception as exc:
                Log.debug(f"[training-core/outbox] 代码就绪 SSE 推送跳过 error={type(exc).__name__}")
            enqueue_first_snapshot(plugin, record)
            return
        if record.event_type in {
            'training.code_snapshot.source_changed',
            'training.code_repository.requested', 'training.code_repository.provisioned',
            'training.code_repository.failed', 'training.code_repository.retry_requested',
        }:
            try:
                from .view_realtime_stream import publish_outbox_view_updates
                publish_outbox_view_updates(
                    record.event_type,
                    record.payload,
                    project_id=str(record.project_id or ""),
                    aggregate_id=str(record.aggregate_id or ""),
                    failure_count=record.failure_count,
                    dead_lettered=record.dead_lettered_at is not None,
                )
            except Exception as exc:
                Log.debug(f"[training-core/outbox] 代码视图 SSE 推送跳过 error={type(exc).__name__}")
            return
        if record.event_type in {
            "training.webhook.created", "training.webhook.updated", "training.webhook.deleted",
        }:
            return
        job_id = str(record.payload.get("job_id") or record.aggregate_id or "").strip()
        project_id = str(record.payload.get("project_id") or record.project_id or "").strip()
        if job_id and project_id:
            plugin.host_enqueue_task(
                "default",
                "training_core.materialize_unified_timeline",
                {"job_id": job_id, "project_id": project_id, "limit": 1},
                idempotency_key=f"outbox-timeline:{record.id}",
            )
        try:
            from .job_telemetry_stream import publish_outbox_job_telemetry
            publish_outbox_job_telemetry(
                record.event_type,
                record.payload,
                aggregate_id=str(record.aggregate_id or ""),
                failure_count=record.failure_count,
                dead_lettered=record.dead_lettered_at is not None,
            )
        except Exception as exc:
            Log.debug(
                f"[training-core/outbox] 遥测 SSE 推送跳过 event_type={record.event_type} error={type(exc).__name__}"
            )
        try:
            from .view_realtime_stream import publish_outbox_view_updates
            publish_outbox_view_updates(
                record.event_type,
                record.payload,
                project_id=str(record.project_id or ""),
                aggregate_id=str(record.aggregate_id or ""),
                failure_count=record.failure_count,
                dead_lettered=record.dead_lettered_at is not None,
            )
        except Exception as exc:
            Log.debug(
                f"[training-core/outbox] 视图 SSE 推送跳过 event_type={record.event_type} error={type(exc).__name__}"
            )

    def audit_replay(actor: ActorContext, record: OutboxPublishRecord) -> None:
        plugin.write_audit(
            actor.user_id,
            "core.outbox.replayed",
            "TrainingCore",
            _outbox_audit_content(record),
        )

    return OutboxPublisherV3Service(
        plugin.ctx.data,
        OutboxPublisherDependencies(
            publish=lambda event_type, payload: plugin.publish_event_strict(
                event_type, dict(payload)
            ),
            consume=consume,
            now=system_now,
            token=new_claim_token,
            audit_replay=audit_replay,
        ),
    )


def cleanup_reliable_output_batches_handler_v3(plugin, payload):
    from .reliable_batches import cleanup_batch_receipts
    if type(payload) is not dict or set(payload)!={"cursor_id","job_id","project_id"}:
        raise ValueError("invalid reliable output batch cleanup")
    result=cleanup_batch_receipts(plugin.ctx.data,**payload)
    if result["remaining"]:
        plugin.host_enqueue_task("default","training_core.cleanup_reliable_output_batches",payload,
            idempotency_key=f"reliable-batch-cleanup:{payload['cursor_id']}:{result['remaining']}")
    return result


def publish_outbox_events_handler_v3(plugin: object, value: object) -> dict[str, int]:
    payload = _payload(value, allowed=frozenset({"event_id", "max_attempts"}))
    max_attempts_value = payload.get("max_attempts", 5)
    if type(max_attempts_value) is not int or not 1 <= max_attempts_value <= 20:
        raise ValueError("max_attempts 无效")
    service = outbox_publisher_service_v3(plugin)
    event_id = str(payload.get("event_id") or "").strip()
    if event_id:
        return service.publish_event(event_id, max_attempts=max_attempts_value)
    return service.drain(max_attempts=max_attempts_value)


def reconciler_service_v3(plugin: object, *, has_runner=None) -> JobReconcilerV3Service:
    settlement = settlement_service_v3(plugin)

    def settle(candidate: ReconcileCandidate, actual_gpu_hours: object) -> object:
        return settlement.settle(
            caller_plugin_id=SCHEDULER_PLUGIN_ID,
            actor=ActorContext(
                user_id=0,
                service_caller_plugin_id=SCHEDULER_PLUGIN_ID,
                _is_service=True,
            ),
            job_id=candidate.id,
            actual_gpu_hours=actual_gpu_hours,
            outcome=candidate.state,
            now=system_now(),
        )

    resolver = has_runner or (
        lambda kind: bool(plugin.host_resolve_runner(kind))
    )
    return JobReconcilerV3Service(
        plugin.ctx.data,
        has_runner=resolver,
        settle=settle,
    )


def settlement_service_v3(plugin: object) -> SettlementV3Service:
    def enqueue_outbox(event_id: object) -> object:
        return plugin.host_enqueue_task(
            "plugin-scheduler",
            "training_core.publish_outbox_events",
            {"event_id": str(event_id)},
            idempotency_key=f"training-core:outbox:{event_id}",
        )
    return SettlementV3Service(plugin.ctx.data, enqueue_outbox)


def reconcile_job_states_handler_v3(plugin: object, value: object, *, has_runner=None):
    payload = _payload(value, allowed=frozenset())
    return reconciler_service_v3(plugin, has_runner=has_runner).reconcile(
        payload,
        now=system_now(),
    )


def _payload(value: object, *, allowed: frozenset[str]) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError("worker payload 必须是对象")
    result = dict(value)
    if set(result) - allowed:
        raise ValueError("worker payload 包含未知字段")
    return result


def tensorboard_event_parse_handler_v3(plugin: object, value: object) -> dict[str, int]:
    payload = _payload(value, allowed=frozenset({"limit"}))
    return tensorboard_ingest_service_v3(plugin).scan(payload, now=system_now())


def tensorboard_ingest_service_v3(plugin: object) -> TensorBoardIngestV3Service:
    return TensorBoardIngestV3Service(
        plugin.ctx.data,
        TensorBoardIngestDependencies(
            storage_read=lambda key, limit: plugin.host_storage_read(
                key,
                max_bytes=limit,
            ),
        ),
    )


def _tensorboard_object_keys(plugin, prefix: str) -> tuple[str, ...]:
    keys: list[str] = []
    cursor = None
    while len(keys) <= MAX_EVENT_FILES:
        limit = min(1000, MAX_EVENT_FILES + 1 - len(keys))
        page = plugin.host_storage_list_page(prefix, cursor=cursor, limit=limit)
        rows = page["items"]
        if len(rows) > limit:
            raise RuntimeError("TensorBoard 对象列表超过分页限制")
        for row in rows:
            key = row.get("key") if isinstance(row, Mapping) else row.key
            if type(key) is not str or (keys and key <= keys[-1]):
                raise RuntimeError("TensorBoard 对象列表顺序无效")
            keys.append(key)
        cursor = page["next_cursor"]
        if cursor is None:
            return tuple(keys)
        if not rows or cursor != keys[-1]:
            raise RuntimeError("TensorBoard 对象分页游标无效")
    return tuple(keys)


def tensorboard_session_prepare_handler_v3(
    plugin: object,
    value: object,
) -> dict[str, object]:
    payload = _payload(value, allowed=frozenset({"session_id"}))
    session_id = payload.get("session_id")
    if type(session_id) is not str or not session_id:
        raise ValueError("session_id 必填")

    def start_runtime(service_id: str, logdir: str, proxy_path: str) -> bool:
        # ``{host}`` / ``{port}`` 由宿主本地服务端口解析：单进程部署为
        # 127.0.0.1；跨容器部署由 worker 侧 TENON_LOCAL_SERVICE_BIND_HOST /
        # TENON_LOCAL_SERVICE_REGISTRATION_HOST 给出监听接口与对端可达地址，
        # 使 django 进程能跨容器代理/查询/停止本进程拉起的服务。
        runtime = plugin.host_start_local_service(
            service_id,
            entry_point="tensorboard",
            args=(
                "--logdir",
                logdir,
                "--host",
                "{host}",
                "--port",
                "{port}",
                "--path_prefix",
                proxy_path,
            ),
            cwd=logdir.rsplit("/", 1)[0],
            health_path=f"{proxy_path}/",
            startup_timeout_seconds=60.0,
        )
        return bool(runtime.running)

    service = TensorBoardPrepareV3Service(
        plugin.ctx.data,
        TensorBoardPrepareDependencies(
            now=system_now,
            storage_list=lambda prefix: _tensorboard_object_keys(plugin, prefix),
            storage_read=lambda key, limit: bytes(
                plugin.host_storage_read(key, max_bytes=limit) or b"",
            ),
            ensure_data_dir=lambda path: str(plugin.ensure_data_dir(path)),
            write_file=lambda path, content: plugin.write_file(path, content, mode="wb"),
            start_runtime=start_runtime,
            stop_runtime=lambda service_id: plugin.host_stop_local_service(service_id),
        ),
    )
    return service.prepare(session_id)


def tensorboard_session_sweep_handler_v3(plugin: object, value: object) -> dict[str, int]:
    payload = _payload(value, allowed=frozenset())

    def enqueue_prepare(session_id: str, attempt: int) -> object:
        return plugin.host_enqueue_task(
            "default",
            "training_core.tensorboard_session.prepare",
            {"session_id": session_id},
            idempotency_key=f"tensorboard-session:{session_id}:a{attempt}",
        )

    service = TensorBoardSessionV3Service(
        plugin.ctx.data,
        TensorBoardSessionDependencies(
            now=system_now,
            enqueue_prepare=enqueue_prepare,
            stop_runtime=lambda session_id: plugin.host_stop_local_service(
                f"tensorboard-{session_id}",
            ),
            runtime_running=lambda session_id: bool(
                plugin.host_get_local_service_status(
                    f"tensorboard-{session_id}",
                ).running,
            ),
            audit=lambda _action, _actor, _session_id: None,
        ),
    )
    return service.sweep(payload)


def code_snapshot_materialize_handler_v3(plugin: object, value: object) -> dict[str, object]:
    from .managed_snapshot_sources import resolve as resolve_managed, finish as finish_managed
    payload = _payload(value, allowed=frozenset({"snapshot_id"}))
    secrets = ProjectSecretRepository(plugin.ctx.data)

    def resolve_credential(project_id: str, secret_ref: str) -> CredentialBinding:
        row = secrets.get_by_host_ref(project_id, secret_ref)
        if (
            row is None or not row.host_claim_token or not row.host_claim_id
            or row.host_claim_generation < 1
        ):
            raise ValueError("Git 凭据引用不存在、已吊销或缺少 claim")
        parsed = urlsplit(row.host_secret_ref)
        parts = tuple(part for part in parsed.path.split("/") if part)
        if parsed.scheme != "plugin-secret" or parsed.netloc != "training-core" or len(parts) != 2:
            raise ValueError("Git 凭据引用无效")
        return CredentialBinding(
            namespace=parts[0], key=parts[1], claim_token=row.host_claim_token,
            claim_id=row.host_claim_id, claim_generation=row.host_claim_generation,
            secret_id=row.id, project_id=row.project_id,
        )

    def revoke_credential(binding: CredentialBinding) -> None:
        plugin.host_delete_claimed_secret(
            binding.namespace, binding.key, binding.claim_token,
            binding.claim_id, binding.claim_generation,
        )
        current = secrets.get_by_host_ref(binding.project_id, (
            f"plugin-secret://training-core/{binding.namespace}/{binding.key}"
        ))
        if current is not None and current.id == binding.secret_id:
            secrets.update(current, {"revoked_at": system_now()})

    def create_git_archive(**values: object) -> SourceArchive:
        archive = plugin.host_create_git_source_archive(**values)
        return SourceArchive(
            object_key=str(archive.object_key),
            content_hash=str(archive.content_hash),
            size_bytes=int(archive.size_bytes),
            commit_sha=str(archive.commit_sha),
            commit_subject=archive.commit_subject,
            commit_author=archive.commit_author,
            committed_at=archive.committed_at,
        )

    def storage_head_size(key: str) -> int:
        metadata = plugin.host_storage_head(key)
        if metadata is None:
            return 0
        if isinstance(metadata, Mapping):
            return int(metadata.get("size_bytes", metadata.get("size", 0)) or 0)
        return int(metadata.size_bytes or 0)

    service = CodeSnapshotWorkerV3Service(
        plugin.ctx.data,
        CodeSnapshotWorkerDependencies(
            create_git_archive=create_git_archive,
            storage_head_size=storage_head_size,
            storage_sha256=plugin.host_storage_sha256,
            storage_delete=plugin.host_storage_delete,
            resolve_credential=resolve_credential,
            revoke_credential=revoke_credential,
            resolve_managed_credential=lambda claim: resolve_managed(plugin, claim),
            finish_managed_source=lambda claim: finish_managed(plugin, claim),
        ),
    )
    return service.materialize({"snapshot_id": payload.get("snapshot_id")}, now=system_now())


def archive_job_handler_v3(plugin: object, value: object) -> dict[str, object]:
    payload = _payload(
        value,
        allowed=frozenset({"job_id", "experiment_id", "project_id"}),
    )
    def retention_days() -> int | None:
        from .. import get_manifest_storage_retention_days

        return get_manifest_storage_retention_days(default=None)

    service = ArchivalV3Service(
        plugin.ctx.data,
        ArchivalDependencies(
            upload=lambda key, content, content_type: plugin.host_storage_write(
                key,
                content,
                content_type=content_type,
            ),
            read=lambda key: bytes(plugin.host_storage_read(key) or b""),
            delete=lambda key: plugin.host_storage_delete(key),
            retention_days=retention_days,
            resume=lambda job_id, version: plugin.host_enqueue_task(
                'default', 'training_core.archive_job', {'job_id': job_id},
                idempotency_key=f'archive:resume:{job_id}:{version}',
            ),
            immutable_write=lambda key,data,digest: plugin.ctx.object_storage.write_immutable(
                key,data,expected_sha256=digest,content_type='application/octet-stream'),
            immutable_read=lambda key,digest,size: plugin.ctx.object_storage.read_immutable(
                key,expected_sha256=digest,expected_size=size),
            immutable_read_many=lambda specs, timeout: plugin.ctx.object_storage.read_immutable_many(
                specs, timeout_seconds=timeout),
        ),
    )
    return service.archive(payload, now=system_now())


def _enqueue_log_observability(plugin: object, job_id: str, reason: str) -> object:
    """Coalesce routine log-triggered projections without losing failed-job tails."""
    from src.plugin_sdk.data import RecordKey
    from ..models import JobState

    reason = reason[:80]
    payload = {"job_id": job_id, "reason": reason}
    task_type = "training_core.materialize_job_observability"
    if reason != "runner.log_chunk":
        return plugin.host_enqueue_task(
            "default", task_type, payload,
            idempotency_key=f"job-observability:{job_id}:{reason}",
        )

    # The caller has already durably committed the log. A materializer for an
    # active/completed job only needs to know whether logs exist; real lifecycle
    # events are independently scheduled. Failed jobs also diagnose the latest
    # stderr tail, so a late receipt must get a new delivery, even if another
    # log projection is currently executing.
    try:
        job = plugin.ctx.data.repository("TrainingJob").get(
            key=RecordKey(str(job_id)), select=("state",),
        )
        state = job.fields.get("state") if job is not None else None
    except Exception:
        state = None
    if isinstance(state, str) and (state in JobState.ACTIVE or state == JobState.COMPLETED):
        return plugin.host_enqueue_task(
            "default", task_type, payload,
            coalesce_key=f"job-observability:{job_id}:log-chunk",
        )
    # Omit idempotency_key: the Host assigns a fresh delivery ID. Reusing the
    # previous key would suppress legitimate late failed-job diagnostics for 24h.
    return plugin.host_enqueue_task("default", task_type, payload)


def log_ingest_service_v3(plugin: object) -> LogIngestV3Service:
    def stream_id(job_id: str, stream: str) -> str:
        return f"jobs/{job_id}/{stream}"

    def ensure_stream(job_id: str, owner_user_id: int, stream: str) -> str:
        value = stream_id(job_id, stream)
        try:
            # shared=True：任务日志对项目成员共享（与历史日志读取同一授权
            # 模型）。订阅授权由 LogIngestV3Service._authorize 在签发票据前
            # 完成（超管/服务身份或项目成员），宿主内置 owner 门禁对共享流
            # 不再叠加，否则非提交者的项目成员会被误拒为“连接失败”。
            plugin.host_open_realtime_stream(
                value,
                owner_actor_context={
                    "user_id": owner_user_id,
                    "username": "",
                    "is_superuser": False,
                },
                transport="sse",
                metadata={"job_id": job_id, "stream": stream},
                shared=True,
            )
        except ValueError as exc:
            message = str(exc).lower()
            if "already exists" not in message and "流已存在" not in str(exc):
                raise
        return value

    def enqueue_observability(job_id: str, reason: str) -> object:
        return _enqueue_log_observability(plugin, job_id, reason)

    def push_log(
        job_id: str,
        owner_user_id: int,
        stream: str,
        offset: int,
        content: bytes,
        sequence: int,
        *, preparation: bool = False, exec_handle_id: str | None = None, execution_seq: int | None = None, gap_size: int | None = None,
    ) -> None:
        for destination in (stream, 'all'):
            plugin.host_push_realtime_event(
                ensure_stream(job_id, owner_user_id, destination),
                "training.log.chunk",
                {
                    "job_id": job_id,
                    "stream": stream,
                    "offset": offset,
                    "seq": sequence,
                    **({"exec_handle_id": exec_handle_id} if exec_handle_id else {}),
                    **({"execution_seq": execution_seq} if type(execution_seq) is int else {}),
                    **({"record_type":"gap","gap_size":gap_size} if type(gap_size) is int and gap_size>0 else {}),
                    "text": content.decode("utf-8", errors="replace"),
                    "preparation": preparation,
                    "preparation_kind": ("installer" if 20_000_000 <= offset < 90_000_000 else "stage") if preparation else None,
                },
                seq=sequence,
            )

    def push_preparation_log(job_id: str, owner_user_id: int, stream: str,
                             offset: int, content: bytes, sequence: int) -> None:
        push_log(job_id, owner_user_id, stream, offset, content, sequence, preparation=True)

    def issue_ticket(job_id: str, owner_user_id: int, actor: object, stream: str) -> dict[str, object]:
        value = ensure_stream(job_id, owner_user_id, stream)
        ticket = plugin.host_issue_stream_subscription_ticket(
            value,
            {
                "user_id": int(actor.user_id),
                "is_superuser": bool(actor.is_superuser),
            },
        )
        return {
            "url": str(ticket.url),
            "expires_at": int(ticket.expires_at),
            "stream_id": value,
        }

    return LogIngestV3Service(
        plugin.ctx.data,
        LogIngestDependencies(
            storage_delete=plugin.host_storage_delete,
            storage_read=lambda key, limit: bytes(
                plugin.host_storage_read(key, max_bytes=limit) or b"",
            ),
            storage_write=lambda key, content, content_type: plugin.host_storage_write(
                key,
                content,
                content_type=content_type,
            ),
            enqueue_observability=enqueue_observability,
            push_log=push_log,
            push_preparation_log=push_preparation_log,
            immutable_write=lambda key,data,digest: plugin.ctx.object_storage.write_immutable(
                key,data,expected_sha256=digest,content_type='application/octet-stream'),
            immutable_read=lambda key,digest,size: plugin.ctx.object_storage.read_immutable(
                key,expected_sha256=digest,expected_size=size),
            immutable_read_many=lambda specs, timeout: plugin.ctx.object_storage.read_immutable_many(
                specs, timeout_seconds=timeout),
            enqueue_metric_reconcile=lambda cursor_id: plugin.host_enqueue_task(
                "default","training_core.reliable_metric_reconcile",{"cursor_id":cursor_id},
                coalesce_key=f"reliable-metric:{cursor_id}"),
            business_commit_batch=lambda batch_id,bodies: plugin.ctx.business_logs.execution_commit_batch(batch_id=batch_id,bodies=bodies),
            business_commit_platform=lambda intent_id,body: plugin.ctx.business_logs.execution_commit_platform(intent_id=intent_id,body=body),
            business_commit_frame=lambda receipt_id,_reference,body: plugin.ctx.business_logs.execution_commit_frame(
                receipt_id=receipt_id,body=body),
            business_export_fence=lambda job_id: plugin.ctx.business_logs.execution_export_fence(job_id=job_id),
            business_read_export_range=lambda job_id,handle,start,end,stream: plugin.ctx.business_logs.execution_read_export_range(
                job_id=job_id,execution_id=handle,start=start,end=end,stream=stream),
            business_read_history=lambda job_id,handle,stream,limit,max_bytes: plugin.ctx.business_logs.execution_read_history(
                job_id=job_id,execution_id=handle,stream=stream,limit=limit,max_bytes=max_bytes),
            business_read_frame=lambda job_id,reference: plugin.ctx.business_logs.execution_read_frame(
                job_id=job_id,reference=reference),
            push_reliable_log=lambda job,owner,stream,offset,data,sequence,handle,execution_seq,gap_size=None: push_log(
                job,owner,stream,offset,data,sequence,exec_handle_id=handle,execution_seq=execution_seq,gap_size=gap_size),
            publish_reliable_event=lambda event_id: outbox_publisher_service_v3(plugin).publish_event(event_id),
            publish_reliable_event_inline=lambda event_id, inline_payloads: outbox_publisher_service_v3(
                plugin, inline_receipt_payloads=inline_payloads,
            ).publish_event(event_id),
            issue_ticket=issue_ticket,
        ),
    )


__all__ = (
    "archive_job_handler_v3",
    "log_ingest_service_v3",
    "outbox_publisher_service_v3",
    "publish_outbox_events_handler_v3",
    "reconcile_job_states_handler_v3",
    "reconciler_service_v3",
    "settlement_service_v3",
    "tensorboard_event_parse_handler_v3",
    "tensorboard_ingest_service_v3",
    "code_snapshot_materialize_handler_v3",
    "tensorboard_session_prepare_handler_v3",
    "tensorboard_session_sweep_handler_v3",
)
