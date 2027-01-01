"""可靠日志帧迁移的真实 Django 声明式数据数据库测试。"""
from decimal import Decimal
from uuid import uuid4
import pytest

import training_core_test_factories as F
from backend.repositories.log_ingest import LogIngestRepository
from backend.services.reliable_logs import ReliableLogStore, ReliableOutputScope, LOG_FRAME_EVENT
from backend.exceptions import IDORError, Conflict
from test_reliable_logs import Ports, frame

pytestmark=pytest.mark.django_db(transaction=True)


def test_real_cursor_receipt_storage_retry_and_derived_metric(monkeypatch):
    """验证帧存储失败留 pending 回执且重试成功、重复写入幂等、游标与回执推进、JSON 帧派生训练指标，以及跨节点与序列缺口被拒绝。"""
    plugin=F.bind_declared_worker_plugin(monkeypatch)
    data=plugin.ctx.data
    project=F.make_project(owner_user_id=7)
    exp=F.make_experiment(project_id=project.id)
    env=F.make_env_preset_version(project_id=project.id)
    job=F.get_model('TrainingJob').objects.create(
        id=uuid4(),project_id=project.id,experiment_id=exp.id,submitted_by_user_id=7,state='running',
        runner_kind='venv',runner_exec_handle='execution-1',assigned_node_uuids_json=['node-1'],
        env_preset_version_id=env.id,gpu_request_json={'count':0,'kind':'cpu'},
        estimated_gpu_hours=Decimal(0),reserved_gpu_hours=Decimal(0),max_runtime_seconds=3600,
        entrypoint='train.py',idempotency_key=f'job-{uuid4()}')
    jid=str(job.id)
    ports=Ports();store=ReliableLogStore(data,LogIngestRepository(data),ports.deps())
    store.open(ReliableOutputScope(jid,"execution-1","node-1","venv"))
    f0=frame(jid,0,'stdout',0,b'{"step": 2, "metrics": {"loss": ')
    f1=frame(jid,1,'stdout',len(f0.redacted),b'0.123}}\n',f0.redacted)
    receipt=F.get_model('TrainingReliableOutputReceipt');cursor=F.get_model('TrainingReliableOutputCursor')
    logs=F.get_model('TrainingJobLogChunk')
    ports.fail=True
    with pytest.raises(RuntimeError):store.store(f0)
    assert receipt.objects.filter(job_id=job.id,state='pending').count()==1
    assert logs.objects.filter(job_id=job.id).count()==0
    ports.fail=False
    assert store.store(f0)['ack_global_seq']==0
    assert store.store(f0)['ack_global_seq']==0
    assert store.store(f1)['ack_global_seq']==1
    assert cursor.objects.get(job_id=job.id).next_sequence==2
    assert receipt.objects.filter(job_id=job.id,state='committed').count()==2
    assert list(logs.objects.filter(job_id=job.id).order_by('seq').values_list('seq',flat=True))==[0,1]
    metric=F.get_model('TrainingJobMetric').objects.get(job_id=job.id)
    assert metric.name=='loss' and metric.value==Decimal('0.123')
    assert F.get_model('JobOutboxEvent').objects.filter(aggregate_id=job.id,event_type=LOG_FRAME_EVENT).count()==2
    with pytest.raises(IDORError):store.store(frame(jid,2,'stderr',0,b'cross',node='wrong'))
    with pytest.raises(Conflict):store.store(frame(jid,4,'stderr',0,b'gap'))
    assert len(ports.business_writes)==2 and not ports.writes


def test_real_deleted_or_missing_job_defers_only_authenticated_output_without_ack(monkeypatch):
    from types import SimpleNamespace
    from hashlib import sha256
    from backend.services import reliable_logs as mod, workers_live_v3
    from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context

    plugin = F.bind_declared_worker_plugin(monkeypatch)
    data = plugin.ctx.data
    ports = Ports()
    store = mod.ReliableLogStore(data, LogIngestRepository(data), ports.deps())
    adapter = SimpleNamespace(store_reliable_frame=store.store, reliable_output_scope=store.output_scope)
    monkeypatch.setattr(workers_live_v3, "log_ingest_service_v3", lambda _plugin: adapter)
    invocation = create_invocation_context(caller_plugin_id="training-runner-venv",
        target_plugin_id="training-core", capability="plugin.api", callable_name="training.logs.commit_frame")
    job, node = str(uuid4()), "node-1"
    handle = "dispatch-" + "a" * 64
    origin = (node, "plugin:training-runner-venv:output_frame")
    monkeypatch.setattr(mod, "get_node_action_origin", lambda: origin)
    args = dict(exec_handle_id=handle, sequence=0, stream="stdout", stream_offset=0,
        prefix_length=0, prefix_digest=sha256(b"").hexdigest(), tail_digest=sha256(b"x").hexdigest(),
        raw_digest=sha256(b"x").hexdigest(), data_base64="eA==")
    with InvocationContextManager(invocation):
        for _ in range(3):
            assert mod.api_commit_reliable_frame(job, **args) == {"status":"deferred","reason":"unknown_job"}
            assert mod.api_reliable_output_scope(job, exec_handle_id=handle, node_uuid=node) == {
                "status":"deferred","reason":"unknown_job"}
        assert not ports.writes and not ports.business_writes and not ports.pushes
        assert not F.get_model("TrainingReliableOutputCursor").objects.filter(job_id=job).exists()
        assert not F.get_model("TrainingReliableOutputReceipt").objects.filter(job_id=job).exists()
        with pytest.raises(mod.IDORError):
            mod.api_reliable_output_scope(job, exec_handle_id=handle, node_uuid="wrong-node")
        monkeypatch.setattr(mod, "get_node_action_origin", lambda: None)
        with pytest.raises(mod.IDORError):
            mod.api_commit_reliable_frame(job, **args)
        # Restore the exact execution binding to demonstrate no negative state
        # persists across authoritative lookup; the next replay may commit.
        monkeypatch.setattr(mod, "get_node_action_origin", lambda: origin)
        project = F.make_project(owner_user_id=7)
        exp = F.make_experiment(project_id=project.id)
        env = F.make_env_preset_version(project_id=project.id)
        F.get_model("TrainingJob").objects.create(
            id=job, project_id=project.id, experiment_id=exp.id, submitted_by_user_id=7,
            state="running", runner_kind="venv", runner_exec_handle=handle,
            assigned_node_uuids_json=[node], env_preset_version_id=env.id,
            gpu_request_json={"count":0,"kind":"cpu"}, estimated_gpu_hours=Decimal(0),
            reserved_gpu_hours=Decimal(0), max_runtime_seconds=3600, entrypoint="train.py",
            idempotency_key=f"job-{uuid4()}")
        store.open(mod.ReliableOutputScope(job, handle, node, "venv"))
        assert mod.api_commit_reliable_frame(job, **args)["ack_global_seq"] == 0
        assert F.get_model("TrainingReliableOutputCursor").objects.get(job_id=job).next_sequence == 1
        assert F.get_model("TrainingReliableOutputReceipt").objects.filter(job_id=job,state="committed").count() == 1
        assert len(ports.business_writes) == 1 and not ports.writes
