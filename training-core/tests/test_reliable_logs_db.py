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
    assert len(ports.writes)==2
