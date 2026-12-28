"""本机无 GPU 节点与远端 GPU 节点的真实故障隔离。"""
from decimal import Decimal
import json
import os
from pathlib import Path
from time import sleep
from uuid import uuid4

import pytest

from .disposable_node import _docker_environment
from .disposable_stack import OWNER_LABEL, docker, read_state, network_for
from .live_http import Account, ApiClient, record
from .test_disposable_gpu_job import _uploaded_cuda_spec, TERMINAL_JOB_STATES
from .test_gpu_topology_scheduler import CUDA_SOURCE, wait_for


pytestmark = pytest.mark.e2e


def test_local_cpu_outage_does_not_disrupt_remote_cuda_or_receive_gpu_jobs():
    """本机无 GPU 节点断网不影响远端 CUDA 运行，且不会接到 GPU 作业。"""
    configured = os.getenv('TRAINING_MULTIHOST_E2E_STATE')
    if not configured:
        pytest.skip('需要本机节点和远端 GPU 节点的独立环境')
    assert os.getenv('TRAINING_E2E_DISPOSABLE') == '1'
    path = Path(configured).absolute()
    state = read_state(path)
    local_state = read_state(path.parent / 'local-cpu/state.json')
    assert local_state['owner'] == state['owner']
    local_node = json.loads((path.parent / 'local-cpu/node.json').read_text())['uuid']
    topology = json.loads((path.parent / 'gpu-topology.json').read_text())
    assert topology['owner'] == state['owner']
    remote_nodes = {row['node_uuid'] for row in topology['nodes']}
    assert local_node not in remote_nodes
    local_environment = _docker_environment(None)
    remote_environment = _docker_environment(topology['host'])
    container = state['owner'] + '-node'
    assert docker('inspect', '--format', '{{index .Config.Labels "' + OWNER_LABEL + '"}}', container,
        environment=local_environment) == state['owner']
    assert docker('info', '--format', '{{.ID}}', environment=local_environment) != docker(
        'info', '--format', '{{.ID}}', environment=remote_environment)
    client = ApiClient(network_for(path).panel_url)
    jobs = []
    try:
        client.login(Account.parse(json.loads((path.parent / 'http-accounts.json').read_text())['apiadmin']))
        def inventory_node():
            """从 GPU 清单中取出本机节点条目。"""
            rows = record(client.request('GET', '/api/plugins/training-core/gpu-inventory').success())['nodes']
            return next((row for row in rows if row['node_id'] == local_node), None)
        local = wait_for(lambda: inventory_node(), message='本机节点没有进入真实目录')
        assert local['total_gpus'] == 0 and local['devices'] == []
        wait_for(lambda: inventory_node()['status'] == 'online', message='本机节点未上线')
        pool = 'local-cpu-' + uuid4().hex[:12]
        client.request('POST', '/api/plugins/training-core/gpu-pools/upsert', body={
            'slug': pool, 'name': '本机 CPU 隔离验收', 'node_uuids': [local_node]}).denied(400, 'training.scheduler.validation_error')
        pools = record(client.request('GET', '/api/plugins/training-core/gpu-pools').success())['list']
        assert not any(row['slug'] == pool for row in pools)
        resources = json.loads((path.parent / 'gpu-topology-job.json').read_text())
        project_path = '/api/plugins/training-core/projects/' + resources['project_id']
        before = record(client.request('GET', project_path).success())
        assert Decimal(before['pool_reserved_gpu_hours']) == 0
        payload = {**resources['payload'], 'node_constraint': {'node_uuids': [local_node]},
            'idempotency_key': pool + ':job'}
        queued = record(client.request('POST', '/api/plugins/training-core/experiments/' + resources['experiment_id'] + '/jobs/submit',
            body=payload).success(201))['job_id']
        jobs.append(queued)
        sleep(6)
        current = record(client.request('GET', '/api/plugins/training-core/jobs/' + queued).success())
        assert current['state'] == 'queued' and current['assigned_node_uuids'] == []
        allocated = record(client.request('GET', '/api/plugins/training-core/gpu-pools/acceptance-gpu-topology/allocations').success())['list']
        assert not any(row['job_id'] == queued for row in allocated)
        for _ in range(2):
            assert record(client.request('POST', '/api/plugins/training-core/jobs/' + queued + '/cancel', body={}).success())['state'] == 'cancelled'
        wait_for(lambda: Decimal(record(client.request('GET', project_path).success())['pool_reserved_gpu_hours']) == 0,
            message='本机不可派发任务取消后预算未释放')
        spec = _uploaded_cuda_spec(client, resources, source=CUDA_SOURCE, state_path=path)
        spec['repro_bundle'] = spec.pop('repro_bundle_input')
        spec.update({'gpu_request': {**spec['gpu_request'], 'count': 1},
            'args': ['train.py', '--expected-gpus', '1', '--hold-seconds', '240'], 'idempotency_key': pool + ':remote'})
        remote_job = record(client.request('POST', '/api/plugins/training-core/experiments/' + resources['experiment_id'] + '/jobs/submit',
            body=spec).success(201))['job_id']
        jobs.append(remote_job)
        job_path = '/api/plugins/training-core/jobs/' + remote_job
        def cuda_ready():
            """等待远端作业日志出现 CUDA 就绪标记，提前结束则断言失败。"""
            current = record(client.request('GET', job_path).success())
            assert current['state'] not in TERMINAL_JOB_STATES
            logs = json.dumps(client.request('GET', job_path + '/logs').success())
            return current if 'TOPOLOGY_CUDA_READY' in logs else False
        running = wait_for(cuda_ready, message='远端 CUDA 任务未就绪')
        assert set(running['assigned_node_uuids']) <= remote_nodes and running['assigned_node_uuids']
        networks = json.loads(docker('inspect', '--format', '{{json .NetworkSettings.Networks}}', container, environment=local_environment))
        assert set(networks) == {'bridge'}
        docker('network', 'disconnect', 'bridge', container, environment=local_environment)
        wait_for(lambda: inventory_node()['status'] == 'offline', message='本机断网后仍被计为在线')
        current = record(client.request('GET', job_path).success())
        assert current['state'] == 'running' and current['assigned_node_uuids'] == running['assigned_node_uuids']
        docker('network', 'connect', 'bridge', container, environment=local_environment)
        wait_for(lambda: inventory_node()['status'] == 'online', message='本机网络恢复后未自动上线')
        current = record(client.request('GET', job_path).success())
        assert current['state'] == 'running' and current['assigned_node_uuids'] == running['assigned_node_uuids']
        client.request('POST', job_path + '/cancel', body={}).success()
        def resources_released():
            """判断作业已取消且 GPU 分配与预留额度均已归还。"""
            current = record(client.request('GET', job_path).success())
            project = record(client.request('GET', project_path).success())
            allocated = record(client.request('GET', '/api/plugins/training-core/gpu-pools/acceptance-gpu-topology/allocations').success())['list']
            return (current['state'] == 'cancelled'
                and Decimal(project['pool_reserved_gpu_hours']) == 0
                and not any(row['job_id'] in jobs for row in allocated))
        wait_for(resources_released, message='双主机验收取消后 GPU 或预算未释放')
        queue = record(client.request('GET', '/api/plugins/training-core/queue').success())['list']
        assert not any(row['job_id'] in jobs for row in queue)
    finally:
        networks = json.loads(docker('inspect', '--format', '{{json .NetworkSettings.Networks}}', container, environment=local_environment))
        if 'bridge' not in networks:
            docker('network', 'connect', 'bridge', container, environment=local_environment)
        for job_id in jobs:
            current = record(client.request('GET', '/api/plugins/training-core/jobs/' + job_id).success())
            if current['state'] not in TERMINAL_JOB_STATES:
                client.request('POST', '/api/plugins/training-core/jobs/' + job_id + '/cancel', body={}).success()
        client.close()
