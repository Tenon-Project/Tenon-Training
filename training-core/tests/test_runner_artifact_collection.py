"""Runner 侧产物收集链（training.artifacts.prepare / finish）。

这条链此前**零测试覆盖**，我因此误判成「功能未实现」——实际 core 两个
plugin_api、runner 调用（`training.artifacts.prepare` + 节点
`docker:workspace:collect`）、节点实现全都已存在。没有测试就没有存在感，
也意味着它一旦回归没人会发现。

覆盖点：
1. 任务未配 `artifact_outputs` → prepare 返回空 files（不收集）。
2. 任务配了输出但未到终态 → pending（runner 会 10s 后重试）。
3. 任务 completed + 有 attempt 和正式派发凭据 → 返回受控分块计划（含 transfer_id），不暴露预签名凭据。
4. finish 的 missing 回执 → 记录 status 而非报错。
5. finish 重复调用 → 幂等返回 finished。
"""
from __future__ import annotations

import uuid as uuid_mod
from dataclasses import replace as dc_replace

import pytest
from django.utils import timezone as dj_timezone

import training_core_test_factories as F


pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _declared_submission_plugin(monkeypatch):
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    from backend.services import workers_live_v3
    from backend.services.log_ingest_v3 import LogIngestV3Service, LogIngestDependencies
    from test_reliable_logs import Ports

    from types import SimpleNamespace
    from src.apps.core.business_logs.routing import ensure_default_routing, invalidate_routing_cache
    from src.apps.plugin.core.sdk_adapter import PluginCapabilityGateway
    from src.plugin_sdk.business_logs import BusinessLogsClient

    ports = Ports()
    ensure_default_routing()
    invalidate_routing_cache()
    client = BusinessLogsClient(PluginCapabilityGateway(SimpleNamespace(plugin_id="training-core", context=None), {}))
    def commit_collection(intent_id, body):
        with F.sdk_call_context(caller_plugin_id="training-runner-venv", target_plugin_id="training-core",
                                capability="plugin.api", callable_name="training.artifacts.finish"):
            return client.execution_commit_platform(intent_id=intent_id, body=body)
    deps = dc_replace(ports.deps(dependency_type=LogIngestDependencies),
                      business_commit_platform=commit_collection)
    monkeypatch.setattr(workers_live_v3, "log_ingest_service_v3", lambda active:
        LogIngestV3Service(active.ctx.data, deps))
    return plugin


class _Storage:
    """最小对象存储桩：只实现产物校验用到的方法。"""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def presigned_put(self, key: str, **kwargs):
        # _presigned_put_to_response 认的是 'url' / 'presigned_url'。
        return {
            'url': f'https://s3.test/{key}?method=put',
            'headers': {},
            'content_type': 'application/octet-stream',
            'max_size_bytes': kwargs.get('max_size_bytes') or 0,
        }

    def presigned_get(self, key: str, *, expires_seconds: int, absolute: bool = False):
        return f'https://s3.test/{key}'

    def head(self, key: str):
        if key not in self.objects:
            return None
        return {'size': len(self.objects[key])}

    def sha256(self, key: str) -> str:
        import hashlib

        return hashlib.sha256(self.objects[key]).hexdigest()

    def write(self, key: str, data: bytes) -> None:
        self.objects[key] = data

    def compose(self, key: str, sources) -> None:
        self.objects.setdefault(key, b'')

    def delete(self, key: str) -> None:
        self.objects.pop(key, None)


def _runner_job(*, outputs, state: str = 'completed', runner_kind: str = 'venv'):
    """提交任务并把状态改成 runner 侧可识别的形态。

    ``outputs`` 是 ``(name, path, type, required)`` 四元组列表；JobSpec 的
    ``outputs`` 字段接受 ``ArtifactOutput``，落库后进入
    ``repro_bundle['artifact_outputs']``，这正是 prepare 的判定依据。

    Returns:
        ``(job, handle, node_uuid)``。
    """
    from backend.artifact_delivery import ArtifactOutput

    F.make_user_pool(user_id=7401, total=None)
    project = F.make_project(owner_user_id=7401, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=7401)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=7401)
    spec = dc_replace(
        F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id),
        outputs=tuple(
            item if isinstance(item, ArtifactOutput) else ArtifactOutput(*item)
            for item in outputs
        ),
    )
    from backend.services.submission import SubmissionService

    result = SubmissionService.submit(F.actor(7401), spec)
    job = F.get_model('TrainingJob').objects.get(id=result.job_id)
    dispatch_id = uuid_mod.uuid4().hex + uuid_mod.uuid4().hex
    handle = f'dispatch-{dispatch_id}'
    node_uuid = str(uuid_mod.uuid4())
    F.get_model('TrainingJob').objects.filter(id=job.id).update(
        runner_kind=runner_kind,
        runner_exec_handle=handle,
        assigned_node_uuids_json=[node_uuid],
        state='allocating' if runner_kind == 'venv' and outputs else state,
        finished_at=dj_timezone.now(),
    )
    if runner_kind == 'venv' and outputs:
        # Record the exact real dispatch generation while the queue is allocating,
        # using the same repository operation as the production scheduler.
        from backend import _get_plugin
        from backend.scheduler.repositories import SchedulerDataRepository
        repo = SchedulerDataRepository(_get_plugin().ctx.data)
        entry = repo.enqueue_queue_entry(job_id=str(job.id), priority=0)
        claimed = repo.claim_queue_entry(entry.id)
        repo.record_venv_dispatch_identity(
            entry_id=entry.id, job_id=str(job.id), project_id=str(project.id),
            dispatch_id=dispatch_id, node_uuid=node_uuid, queue_entry_version=claimed.version,
        )
        repo.mark_queue_entry_dispatched(entry.id)
        F.get_model('TrainingJob').objects.filter(id=job.id).update(state=state)
    # 建 attempt 行：prepare 依赖它拿 transfer_id 与投递记录。
    F.get_model('TrainingJobAttempt').objects.create(
        id=uuid_mod.uuid4(),
        job_id=job.id,
        project_id=project.id,
        experiment_id=exp.id,
        attempt_no=1,
        runner_exec_handle=handle,
        runner_kind=runner_kind,
        assigned_node_uuids_json=[node_uuid],
        artifact_delivery_json={},
        idempotency_key=f'attempt-{uuid_mod.uuid4().hex}',
    )
    job.refresh_from_db()
    return job, handle, node_uuid


def _wire(monkeypatch, storage: _Storage):
    """绑定 caller 身份（runner）与存储桩。"""
    from backend.services import _auth, artifact_delivery

    class _Plugin:
        def host_storage_presigned_get(self, key: str, **kwargs):
            return f'https://s3.test/{key}'

    plugin = F.bind_declared_data_context(F.bind_sdk_context(_Plugin()))
    import backend

    monkeypatch.setattr(backend, '_get_plugin', lambda: plugin)
    monkeypatch.setattr(artifact_delivery, '_artifact_storage', lambda: storage)
    # caller_required 装饰器读 _auth 模块内的同名函数，两处都要替换。
    monkeypatch.setattr(_auth, '_current_caller_plugin_id', lambda: 'training-runner-venv')
    monkeypatch.setattr(
        artifact_delivery, '_current_caller_plugin_id', lambda: 'training-runner-venv',
    )
    return artifact_delivery


def test_prepare_returns_no_files_without_declared_outputs(monkeypatch) -> None:
    """未声明 artifact_outputs 的任务不应产生收集计划。"""
    job, handle, node_uuid = _runner_job(outputs=[])
    delivery = _wire(monkeypatch, _Storage())

    plan = delivery.api_prepare_runner_artifacts(
        job_id=str(job.id), exec_handle_id=handle, node_uuid=node_uuid,
    )

    assert plan == {'files': []}


def test_prepare_is_pending_before_terminal_state(monkeypatch) -> None:
    """任务未完成时 runner 应拿到 pending 而不是空计划。"""
    job, handle, node_uuid = _runner_job(
        outputs=[('best.pt', 'best.pt', 'model', True)],
        state='running',
    )
    delivery = _wire(monkeypatch, _Storage())

    plan = delivery.api_prepare_runner_artifacts(
        job_id=str(job.id), exec_handle_id=handle, node_uuid=node_uuid,
    )

    assert plan.get('pending') is True
    assert plan['files'] == []


def test_prepare_issues_guarded_chunk_plan_for_completed_job(monkeypatch) -> None:
    """任务完成后应给出带 transfer_id 的上传计划。"""
    job, handle, node_uuid = _runner_job(
        outputs=[
            ('best.pt', 'weights/best.pt', 'model', True),
            ('results.csv', 'results.csv', 'metric', False),
        ],
    )
    delivery = _wire(monkeypatch, _Storage())

    plan = delivery.api_prepare_runner_artifacts(
        job_id=str(job.id), exec_handle_id=handle, node_uuid=node_uuid,
    )

    assert plan.get('pending') is not True
    assert plan['transfer_id']
    assert [f['path'] for f in plan['files']] == ['weights/best.pt', 'results.csv']
    from backend.services import guarded_artifacts
    assert plan["protocol"] == guarded_artifacts.PROTOCOL
    assert type(plan["attempt_generation"]) is int and plan["attempt_generation"] > 0
    assert all("presigned_url" not in f and f["next_offset"] == 0 for f in plan["files"])
    assert "https://s3.test/" not in str(plan)
    assert plan['working_dir'] == job.working_dir


def test_prepare_rejects_unverified_dispatch_generation(monkeypatch):
    from backend.exceptions import Conflict

    job, handle, node_uuid = _runner_job(outputs=[('best.pt', 'best.pt', 'model', True)])
    F.get_model('JobOutboxEvent').objects.filter(
        aggregate_id=job.id, event_type='training.job.dispatch_identity',
        idempotency_key='dispatch-identity:' + handle[9:],
    ).delete()
    storage = _Storage()
    delivery = _wire(monkeypatch, storage)
    with pytest.raises(Conflict, match='guarded artifact dispatch generation unverified'):
        delivery.api_prepare_runner_artifacts(job_id=str(job.id), exec_handle_id=handle, node_uuid=node_uuid)
    assert F.get_model('TrainingJobAttempt').objects.get(job_id=job.id).artifact_delivery_json == {}
    assert storage.objects == {}


def test_finish_records_missing_receipt_as_status_not_error(monkeypatch) -> None:
    """产物缺失是可接受结果（required=False），必须记录状态而非抛错。"""
    job, handle, node_uuid = _runner_job(
        outputs=[('results.csv', 'results.csv', 'metric', False)],
    )
    delivery = _wire(monkeypatch, _Storage())
    plan = delivery.api_prepare_runner_artifacts(
        job_id=str(job.id), exec_handle_id=handle, node_uuid=node_uuid,
    )

    result = delivery.api_finish_runner_artifacts(
        job_id=str(job.id), exec_handle_id=handle, node_uuid=node_uuid,
        transfer_id=plan['transfer_id'],
        receipts=[{'index': 0, 'status': 'missing'}],
    )

    assert result['finished'] is True
    # output_results 读的是 DTO（TrainingJobDTO），不是 ORM 模型；
    # 复用 delivery 自己的解析函数拿同一份 DTO。
    dto = delivery._runner_job(
        job_id=str(job.id), exec_handle_id=handle, node_uuid=node_uuid,
    )
    assert delivery.output_results(dto)[0]['status'] == 'missing'


def test_required_missing_is_reported_on_replay(monkeypatch):
    job, handle, node_uuid = _runner_job(outputs=[
        ('best', 'weights/best.pt', 'model', True),
        ('metrics', 'results.csv', 'metric', False),
    ])
    delivery = _wire(monkeypatch, _Storage())
    binding = dict(job_id=str(job.id), exec_handle_id=handle, node_uuid=node_uuid)
    plan = delivery.api_prepare_runner_artifacts(**binding)
    for _ in range(2):
        result = delivery.api_finish_runner_artifacts(
            **binding, transfer_id=plan['transfer_id'],
            receipts=[{'index': i, 'status': 'missing'} for i in range(2)],
        )
        assert result['failed_required'] == ['best']
        assert result['failed_paths'] == [plan['files'][0]['path']]
    from src.apps.core.business_logs.models import DjangoLogRecord
    from src.apps.core.business_logs.adapters.django_db import _decompress_block
    row, = DjangoLogRecord.objects.filter(owner="training-core", resource_id=str(job.id)).select_related("block")
    raw = _decompress_block(row.block)[row.block_start:row.block_start + row.byte_len]
    assert raw.decode() == "[产物收集] 必需产物文件不存在：weights/best.pt\n"
    assert F.get_model("TrainingJobLogChunk").objects.filter(job_id=job.id, object_key__startswith="business-log:platform:").count() == 1



def test_finish_is_idempotent_on_replay(monkeypatch) -> None:
    """重复 finish 必须幂等，不能重复登记产物。"""
    job, handle, node_uuid = _runner_job(
        outputs=[('best.pt', 'best.pt', 'model', True)],
    )
    delivery = _wire(monkeypatch, _Storage())
    plan = delivery.api_prepare_runner_artifacts(
        job_id=str(job.id), exec_handle_id=handle, node_uuid=node_uuid,
    )

    first = delivery.api_finish_runner_artifacts(
        job_id=str(job.id), exec_handle_id=handle, node_uuid=node_uuid,
        transfer_id=plan['transfer_id'],
        receipts=[{'index': 0, 'status': 'failed'}],
    )
    second = delivery.api_finish_runner_artifacts(
        job_id=str(job.id), exec_handle_id=handle, node_uuid=node_uuid,
        transfer_id=plan['transfer_id'],
        receipts=[{'index': 0, 'status': 'failed'}],
    )

    assert first['finished'] is True
    assert second['finished'] is True


def test_finish_persists_failure_detail_for_user_display(monkeypatch) -> None:
    """失败回执的 detail 必须落库并随 output_results 返回。"""
    job, handle, node_uuid = _runner_job(
        outputs=[('best.pt', 'best.pt', 'model', True)],
    )
    delivery = _wire(monkeypatch, _Storage())
    plan = delivery.api_prepare_runner_artifacts(
        job_id=str(job.id), exec_handle_id=handle, node_uuid=node_uuid,
    )

    delivery.api_finish_runner_artifacts(
        job_id=str(job.id), exec_handle_id=handle, node_uuid=node_uuid,
        transfer_id=plan['transfer_id'],
        receipts=[{'index': 0, 'status': 'failed', 'detail': '节点磁盘只读'}],
    )

    dto = delivery._runner_job(
        job_id=str(job.id), exec_handle_id=handle, node_uuid=node_uuid,
    )
    assert delivery.output_results(dto)[0]['detail'] == '节点磁盘只读'


def test_cleanup_done_records_collection_failure_reason(monkeypatch) -> None:
    """放弃收集时也要把原因写进产物结果，供详情页展示与重试判断。"""
    job, handle, node_uuid = _runner_job(
        outputs=[('best.pt', 'best.pt', 'model', True)],
    )
    delivery = _wire(monkeypatch, _Storage())
    delivery.api_prepare_runner_artifacts(
        job_id=str(job.id), exec_handle_id=handle, node_uuid=node_uuid,
    )
    F.get_model('TrainingJobAttempt').objects.filter(job_id=job.id).update(
        artifact_cleanup_pending=True,
    )

    delivery.api_runner_artifact_cleanup_done(
        job_id=str(job.id), exec_handle_id=handle, node_uuid=node_uuid,
        reason='节点产物上传失败: HTTP 503',
    )

    dto = delivery._runner_job(
        job_id=str(job.id), exec_handle_id=handle, node_uuid=node_uuid,
    )
    result = delivery.output_results(dto)[0]
    assert result['status'] == 'failed'
    assert result['detail'] == '节点产物上传失败: HTTP 503'


def test_retry_artifact_collection_resumes_same_verified_transfer(monkeypatch) -> None:
    """A pause can resume only the active exact transfer; it must not reset evidence."""
    job, handle, node_uuid = _runner_job(
        outputs=[('best.pt', 'best.pt', 'model', True)], state='running',
    )
    delivery = _wire(monkeypatch, _Storage())
    attempt_model = F.get_model('TrainingJobAttempt')
    from backend.repositories.job_queries import JobQueryRepository
    dto = JobQueryRepository(delivery._data()).get(str(job.id))
    event = {"job_id": str(job.id), "handle_id": handle, "runner_kind": "venv",
             "node_uuid": node_uuid, "state": "completed", "exit_code": 0,
             "finished_at": 123, "started_at": 100}
    assert delivery.stage_process_terminal(dto, event, data=delivery._data()) is None
    binding = dict(job_id=str(job.id), exec_handle_id=handle, node_uuid=node_uuid)
    plan = delivery.api_prepare_runner_artifacts(**binding)
    paused = delivery.api_runner_artifact_cleanup_done(**binding, finalize_only=True, reason='timeout')
    assert paused['publication_paused'] is True
    before = attempt_model.objects.get(job_id=job.id).artifact_delivery_json
    assert before['transfer_id'] == plan['transfer_id'] and 'publication_pause' in before
    result = delivery.api_retry_artifact_collection(F.actor(7401), str(job.id))
    assert result == {'accepted': True, 'publication_epoch': 1}
    resumed = delivery.api_prepare_runner_artifacts(**binding)
    assert resumed['transfer_id'] == plan['transfer_id']
    assert resumed['publication_epoch'] == 1
    assert resumed['attempt_generation'] == plan['attempt_generation']
    attempt = attempt_model.objects.get(job_id=job.id)
    assert attempt.artifact_cleanup_pending and 'publication_pause' not in attempt.artifact_delivery_json


def test_retry_artifact_collection_rejects_fully_collected_job(monkeypatch) -> None:
    """全部产物已就绪时不应允许重复收集。"""
    from backend.exceptions import Conflict

    job, _handle, _node_uuid = _runner_job(
        outputs=[('results.csv', 'results.csv', 'metric', False)],
    )
    F.get_model('TrainingJobAttempt').objects.filter(job_id=job.id).update(
        artifact_delivery_json={'results': {'results.csv': {'status': 'ready'}}},
    )
    delivery = _wire(monkeypatch, _Storage())

    with pytest.raises(Conflict, match='不存在可恢复的上传'):
        delivery.api_retry_artifact_collection(F.actor(7401), str(job.id))


def test_successful_process_capture_failure_collects_before_failed_settlement(monkeypatch):
    from backend.repositories.job_queries import JobQueryRepository
    job, handle, node = _runner_job(outputs=[("results.csv", "results.csv", "other", True)], state="running")
    delivery = _wire(monkeypatch, _Storage())
    dto = JobQueryRepository(delivery._data()).get(str(job.id))
    event = {"job_id": str(job.id), "handle_id": handle, "runner_kind": "venv", "node_uuid": node,
             "state": "completed", "exit_code": 0, "finished_at": 123, "started_at": 100,
             "logs_incomplete": True, "failure_type": "logs_incomplete"}
    assert delivery.stage_process_terminal(dto, event, data=delivery._data()) is None
    attempt = F.get_model("TrainingJobAttempt").objects.get(job_id=job.id)
    assert attempt.artifact_cleanup_pending
    assert attempt.artifact_delivery_json["process_terminal"]["event"]["failure_type"] == "logs_incomplete"
    # A replay must never settle until all declared output outcomes exist.
    assert delivery.stage_process_terminal(dto, event, data=delivery._data()) is None
    attempt.artifact_delivery_json = {**attempt.artifact_delivery_json, "results": {
        "results.csv": {"status": "ready"}}}
    attempt.save(update_fields=["artifact_delivery_json"])
    decision = delivery.stage_process_terminal(dto, event, data=delivery._data())
    assert decision["state"] == "failed" and decision["failure_type"] == "logs_incomplete"
    assert decision["finished_at"] == 123


def test_successful_process_capture_failure_without_outputs_settles_failed(monkeypatch):
    from backend.repositories.job_queries import JobQueryRepository
    job, handle, node = _runner_job(outputs=[], state="running")
    delivery = _wire(monkeypatch, _Storage())
    dto = JobQueryRepository(delivery._data()).get(str(job.id))
    event = {"job_id": str(job.id), "handle_id": handle, "runner_kind": "venv", "node_uuid": node,
             "state": "completed", "exit_code": 0, "finished_at": 123, "started_at": 100,
             "logs_incomplete": True, "failure_type": "logs_incomplete"}
    decision = delivery.stage_process_terminal(dto, event, data=delivery._data())
    assert decision["state"] == "failed" and decision["failure_type"] == "logs_incomplete"

def test_contradictory_success_and_unproven_capture_never_settle_success(monkeypatch):
    from backend.exceptions import Conflict
    from backend.repositories.job_queries import JobQueryRepository
    from backend.services import reliable_exit
    job, handle, node = _runner_job(outputs=[], state="running")
    delivery = _wire(monkeypatch, _Storage())
    dto = JobQueryRepository(delivery._data()).get(str(job.id))
    event = dict(job_id=str(job.id), handle_id=handle, runner_kind="venv", node_uuid=node,
                 state="completed", exit_code=0, finished_at=123, logs_incomplete=True)
    facts = dict(handle=handle, node_uuid=node, released=False,
                 process=dict(status="failed", exit_code=0, finished_at=123, quiescence_receipt=None))
    monkeypatch.setattr(reliable_exit, "current_exit", lambda *_: facts)
    monkeypatch.setattr(reliable_exit, "delivery_complete", lambda *_: True)
    for status, code in [("failed", 0), ("completed", 7), ("killed", 143)]:
        facts["process"].update(status=status, exit_code=code)
        with pytest.raises(Conflict, match="进程退出结果"):
            delivery.stage_process_terminal(dto, event, data=delivery._data())
    facts["process"].update(status="completed", exit_code=0)
    result = delivery.stage_process_terminal(dto, event, data=delivery._data())
    assert result["state"] == "failed" and result["failure_type"] == "logs_incomplete"
