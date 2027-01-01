"""资源心跳数据必须经真实宿主写入落盘，并经作用域限定的 HTTP 读取返回。"""
from datetime import timedelta
from uuid import uuid4

import pytest
from django.test import Client
from django.utils import timezone

import training_core_test_factories as F
from training_core_test_security import bootstrap_super_admin, bootstrap_plain_user, get_with_token
from security.test_resource_series_http import _submit_job, _grant_job_read, RESOURCE_PATH


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("configured", [False, True])
def test_real_resource_worker_fallback_and_http_scope(configured, settings, monkeypatch):
    """未配置时主库保留；已配置故障时丢弃资源历史，权限边界一致。"""
    monkeypatch.delenv("TDENGINE_URL", raising=False)
    settings.TDENGINE = {**settings.TDENGINE, "URL": "http://127.0.0.1:1" if configured else ""}

    from backend.services.resource_samples_worker import write_resource_samples
    from src.apps.tdengine import degradation
    from src.apps.tdengine.models import TelemetryPluginMetric

    owner, token = bootstrap_super_admin(username='resource-storage-owner')
    outsider, outsider_token = bootstrap_plain_user(username='resource-storage-outsider')
    _grant_job_read(outsider)
    job_id = _submit_job(owner)
    now = timezone.now()
    handle = 'resource-test-' + uuid4().hex
    job = F.get_model('TrainingJob')
    job.objects.filter(id=job_id).update(
        state='running', runner_kind='venv', runner_exec_handle=handle,
        started_at=now-timedelta(seconds=60), assigned_node_uuids_json=[str(uuid4())],
    )
    ts = int(now.timestamp()*1000)-1000
    payload = {'job_id':job_id, 'exec_handle_id':handle, 'source':'venv_cgroup', 'ts_ms':ts,
               'samples':{'cpu_usage_pct':82, 'memory_used_bytes':69529600, 'memory_limit_bytes':268435456,
                          'disk_read_bytes':4096,'disk_write_bytes':16777216,
                          'network_rx_bytes':3151776,'network_tx_bytes':None}}
    # 启用真实降级存储路径，但不额外发出异步降级通知。
    degradation._cache_set_degraded()
    try:
        result=write_resource_samples(payload)
        assert result['written']==(0 if configured else 6), result
        rows=TelemetryPluginMetric.objects.filter(entity_id=job_id,plugin_id='training-core',stream='resource')
        if configured:
            assert not rows.exists()
        else:
            assert {row.metric_name for row in rows}=={'cpu_usage_pct','memory_used_bytes','memory_total_bytes','disk_read_bytes','disk_write_bytes','network_rx_bytes'}
            assert all(row.source=='venv_cgroup' for row in rows)
        assert write_resource_samples({**payload,'exec_handle_id':'stale'})['skipped_reason']=='stale_handle'
        response=get_with_token(Client(),RESOURCE_PATH.format(job_id=job_id),token=token)
        assert response.status_code==200,response.content
        data=response.json()['data']
        assert data['node_series']==[]
        if configured:
            assert data['task_series']==[]
        else:
            assert data['precision']['task']=='cgroup',data
            point=data['task_series'][0]
            assert point['cpu_usage']==82 and point['memory_used']==69529600
            assert point['disk_write_bytes']==16777216 and point['network_rx_bytes']==3151776
            assert point['network_tx_bytes'] is None
        assert get_with_token(Client(),RESOURCE_PATH.format(job_id=job_id),token=outsider_token).status_code==403
    finally:
        degradation._cache_clear_degraded()
        # TelemetryPort 的同步写走常驻宿主事件循环；其线程敏感的 ORM
        # 连接必须在同一 executor 上关闭。
        from asgiref.sync import sync_to_async
        from django.db import connections
        from src.util.background_loop import run_in_background_loop

        async def close_background_connection():
            await sync_to_async(connections.close_all, thread_sensitive=True)()
        run_in_background_loop(close_background_connection(), timeout=10)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("degraded_mode,runner,source,capacity,raw,percent,over", [
    (True, "venv", "venv_cgroup", 4, 120.77586494018118, 30.193966235045295, False),
    (False, "docker", "docker", 1, 120.0, 100.0, True),
])
def test_real_cpu_capacity_projection_preserves_raw_storage_and_http_scope(
        degraded_mode, runner, source, capacity, raw, percent, over, settings, monkeypatch):
    """验证 CPU 容量投影保留原始采样值，并按分配账本换算核数与占比。"""
    if degraded_mode:
        monkeypatch.delenv("TDENGINE_URL", raising=False)
        settings.TDENGINE = {**settings.TDENGINE, "URL": ""}

    from backend.services.resource_samples_worker import write_resource_samples
    from backend.repositories.dispatch_ledger import EVENT
    from src.apps.tdengine import degradation
    from src.apps.tdengine.client import tdengine_client
    from src.apps.tdengine.models import TelemetryPluginMetric

    owner, token = bootstrap_super_admin(username='cpu-capacity-owner')
    outsider, outsider_token = bootstrap_plain_user(username='cpu-capacity-outsider')
    _grant_job_read(outsider)
    job_id = _submit_job(owner)
    now = timezone.now()
    node = str(uuid4())
    handle = 'dispatch-' + uuid4().hex + uuid4().hex
    model = F.get_model('TrainingJob')
    model.objects.filter(id=job_id).update(state='running', runner_kind=runner,
        runner_exec_handle=handle, started_at=now-timedelta(seconds=60),
        assigned_node_uuids_json=[node], assigned_gpu_alloc_ids_json=[])
    job = model.objects.get(id=job_id)
    project = str(job.project_id)
    expected_version = 1
    intent = {'job_id':str(job_id),'project_id':project,'entry_version':1,
        'job_version':expected_version,'node_uuid':node,'runner_kind':runner,
        'runner_plugin_id':'training-runner-'+runner,'allocations':[]}
    request = {'dispatch_id':handle[9:],'exec_handle_id':handle,'job_id':str(job_id),
        'project_id':project,'expected_job_version':expected_version,'node_uuid':node,
        'runner_kind':runner,'runner_plugin_id':'training-runner-'+runner,'allocation_ids':[]}
    ledger = F.get_model('JobOutboxEvent').objects.create(id=uuid4(), aggregate_id=job_id,
        project_id=job.project_id, event_type=EVENT, published=True,
        idempotency_key='dispatch-ledger:'+handle[9:],
        payload_json={'intent':intent,'request':request,'actor_user_id':job.submitted_by_user_id,
            'experiment_id':str(job.experiment_id),'compute':[{'id':str(uuid4()),'node_uuid':node,
                'cpu_count':capacity,'memory_bytes':8589934592,'version':1}],
            'last_job_version':expected_version+1,'advances':[],'phase':'done','compensation_type':''})
    ts = int(now.timestamp()*1000)-1000
    payload={'job_id':str(job_id),'exec_handle_id':handle,'source':source,'ts_ms':ts,
             'samples':{'cpu_usage_pct':raw,'memory_used_bytes':1024**3,'memory_limit_bytes':8589934592,
                        'disk_write_bytes':4096,'network_rx_bytes':0}}
    if degraded_mode:
        degradation._cache_set_degraded()
    else:
        degradation._cache_clear_degraded()
    try:
        result=write_resource_samples(payload)
        assert result['written']==5,result
        fallback=TelemetryPluginMetric.objects.filter(entity_id=str(job_id),plugin_id='training-core',stream='resource')
        if degraded_mode:
            assert fallback.get(metric_name='cpu_usage_pct').numeric_value==pytest.approx(raw)
        else:
            assert not fallback.exists()
            data=tdengine_client.query("SELECT metric_name,numeric_value,source FROM st_plugin_metric_samples "
                "WHERE plugin_id='training-core' AND project_id='"+project+"' AND `stream`='resource' "
                "AND entity_id='"+str(job_id)+"' AND metric_name='cpu_usage_pct'")
            assert len(data)==1 and float(data[0]['numeric_value'])==pytest.approx(raw)
            assert data[0]['source']==source
        response=get_with_token(Client(),RESOURCE_PATH.format(job_id=job_id),token=token)
        assert response.status_code==200,response.content
        data=response.json()['data']
        assert data['task_cpu_capacity_cores']==capacity
        assert data['task_cpu_capacity_source']=='dispatch_allocation'
        point=data['task_series'][0]
        assert point['cpu_usage']==pytest.approx(raw)
        assert point['cpu_used_cores']==pytest.approx(raw/100)
        assert point['cpu_usage_percent']==pytest.approx(percent)
        assert point['cpu_over_capacity'] is over
        assert point['network_rx_bytes']==0 and point['memory_used']==1024**3
        assert get_with_token(Client(),RESOURCE_PATH.format(job_id=job_id),token=outsider_token).status_code==403
        ledger.delete()
        response=get_with_token(Client(),RESOURCE_PATH.format(job_id=job_id),token=token)
        assert response.status_code==200,response.content
        data=response.json()['data']; point=data['task_series'][0]
        assert data['task_cpu_capacity_cores'] is None and point['cpu_usage_percent'] is None
        assert point['cpu_used_cores']==pytest.approx(raw/100) and point['cpu_usage']==pytest.approx(raw)
    finally:
        degradation._cache_clear_degraded()
        from asgiref.sync import sync_to_async
        from django.db import connections
        from src.util.background_loop import run_in_background_loop
        async def close_background_connection():
            await sync_to_async(connections.close_all, thread_sensitive=True)()
        run_in_background_loop(close_background_connection(), timeout=10)
