"""在真实 1+1+2 GPU 节点拓扑上验证分配、排队、取消和离线恢复。"""
from decimal import Decimal
import json
import os
from pathlib import Path
import re
from time import monotonic, sleep
from uuid import uuid4

import pytest

from .disposable_stack import docker, private_write, read_state, network_for
from .disposable_node import _docker_environment, require_idle_gpu_node
from .live_http import Account, ApiClient, record
from .test_disposable_gpu_job import _uploaded_cuda_spec, TERMINAL_JOB_STATES

pytestmark = pytest.mark.e2e
POOL = 'acceptance-gpu-topology'
CUDA_SOURCE = '''import argparse,json,time
import torch
p=argparse.ArgumentParser()
p.add_argument('--expected-gpus',type=int,required=True)
p.add_argument('--hold-seconds',type=int,default=240)
a=p.parse_args()
assert torch.cuda.is_available()
assert torch.cuda.device_count()==a.expected_gpus
torch.set_num_threads(1)
values=[]
for i in range(a.expected_gpus):
    x=torch.ones((1024,1024),device=f'cuda:{i}')
    y=x@x
    torch.cuda.synchronize(i)
    assert y[0,0].item()==1024
    values.append((x,y))
print('TOPOLOGY_CUDA_READY',json.dumps({'count':len(values)}),flush=True)
time.sleep(a.hold_seconds)
'''


def wait_for(check, *, timeout=180, message):
    """轮询条件直到其为真；超时则按给定信息断言失败。"""
    deadline = monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        assert monotonic() < deadline, message
        sleep(2)


@pytest.fixture
def topology_stack():
    """搭建 1+1+2 GPU 拓扑验收栈：校验节点空闲、建池建项目并上传 CUDA 脚本。"""
    configured = os.environ.get('TRAINING_GPU_E2E_STATE')
    if not configured:
        pytest.skip('需要显式配置独立 GPU 拓扑验收栈')
    assert os.environ.get('TRAINING_E2E_DISPOSABLE') == '1'
    path = Path(configured).absolute()
    state = read_state(path)
    topology_path = path.parent / 'gpu-topology.json'
    assert not topology_path.is_symlink() and not topology_path.stat().st_mode & 0o077
    topology = json.loads(topology_path.read_text())
    assert topology['owner'] == state['owner']
    assert re.fullmatch(r'[a-z_][a-z0-9_-]*@(?:[0-9]{1,3}\.){3}[0-9]{1,3}', topology['host'])
    nodes = {item['slot']: item for item in topology['nodes']}
    assert {slot: item['devices'] for slot, item in nodes.items()} == {
        'single-a': ['0'], 'single-b': ['1'], 'dual': ['2', '3']}
    environment = _docker_environment(topology['host'])
    dual = state['owner'] + '-node-dual'
    for slot in nodes:
        require_idle_gpu_node(state['owner'], state['owner'] + '-node-' + slot, environment)
    client = ApiClient(network_for(path).panel_url)
    jobs = []
    try:
        account = Account.parse(json.loads((path.parent / 'http-accounts.json').read_text())['apiadmin'])
        client.login(account)
        client.request('POST', f'/api/plugins/training-core/pools/users/{account.user_id}/update', body={
            'total_gpu_hours_per_month': '100', 'gpu_cards_limit': 4, 'training_concurrency_limit': 4}).success()
        pool_body = {'slug': POOL, 'name': 'GPU 拓扑验收', 'node_uuids': [item['node_uuid'] for item in nodes.values()]}
        client.request('POST', '/api/plugins/training-scheduler/gpu-pools/upsert', body=pool_body).success()
        original_node = json.loads((path.parent / 'node.json').read_text())
        pools = record(client.request('GET', '/api/plugins/training-scheduler/gpu-pools').success())['list']
        previous = next((item for item in pools if item['slug'] == 'acceptance-gpu'), None)
        if previous is not None:
            assert previous['node_uuids'] == [original_node['uuid']]
            client.request('POST', '/api/plugins/training-scheduler/gpu-pools/upsert', body={
                'slug': 'acceptance-gpu', 'name': previous['name'], 'node_uuids': previous['node_uuids'], 'enabled': False}).success()
        resources_path = path.parent / 'gpu-topology-job.json'
        if resources_path.exists():
            assert not resources_path.is_symlink() and not resources_path.stat().st_mode & 0o077
            resources = json.loads(resources_path.read_text())
            assert resources['owner'] == state['owner']
        else:
            project = record(client.request('POST', '/api/plugins/training-core/projects/create', body={
                'name': 'GPU 拓扑调度验收', 'slug': 'gpu-topology-' + state['owner'][-12:], 'pool_total_gpu_hours': '1'},
                headers={'Idempotency-Key': state['owner'] + ':topology-project'}).success(201))
            project_id = project['id']
            client.request('POST', f'/api/plugins/training-core/projects/{project_id}/resource-pool', body={'slug': POOL}).success()
            experiment = record(client.request('POST', f'/api/plugins/training-core/projects/{project_id}/experiments/create',
                body={'name': '混合 GPU 拓扑'}, headers={'Idempotency-Key': state['owner'] + ':topology-experiment'}).success(201))
            base = json.loads((path.parent / 'job.json').read_text())
            version = record(client.request('POST', f'/api/plugins/training-core/projects/{project_id}/env-presets/create', body={
                'name': 'CUDA 拓扑验收', 'kind': 'docker', 'spec_json': {'docker_image': base['image'],
                    'memory_limit_bytes': 2 * 1024**3, 'cpu_limit_cores': 2, 'framework': 'ultralytics'}},
                headers={'Idempotency-Key': state['owner'] + ':topology-environment'}).success(201))
            resources = {'owner': state['owner'], 'project_id': project_id, 'experiment_id': experiment['id'],
                'payload': {**base['payload'], 'env_preset_version_id': version['id']}, 'image': base['image']}
            private_write(resources_path, json.dumps(resources))
        spec = _uploaded_cuda_spec(client, resources, source=CUDA_SOURCE, state_path=path)
        spec['repro_bundle'] = spec.pop('repro_bundle_input')
        yield client, resources, spec, nodes, jobs, dual, environment
    finally:
        networks = json.loads(docker('inspect', '--format', '{{json .NetworkSettings.Networks}}', dual, environment=environment))
        if 'bridge' not in networks:
            docker('network', 'connect', 'bridge', dual, environment=environment)
        for job_id in jobs:
            current = record(client.request('GET', '/api/plugins/training-core/jobs/' + job_id).success())
            if current['state'] not in TERMINAL_JOB_STATES:
                client.request('POST', '/api/plugins/training-core/jobs/' + job_id + '/cancel', body={}).success()
        client.close()


def test_mixed_topology_dispatch_queue_cancellation_and_network_recovery(topology_stack):
    """混合拓扑下验证派发、排队、取消、断网摘除与复网自动恢复的完整链路。"""
    client, resources, spec, nodes, jobs, dual_container, environment = topology_stack
    pool_path = '/api/plugins/training-scheduler/gpu-pools/' + POOL
    project_path = '/api/plugins/training-core/projects/' + resources['project_id']
    def capacity():
        """读取当前 GPU 池容量视图。"""
        return record(client.request('GET', pool_path + '/capacity').success())
    def allocations():
        """读取当前活跃的设备分配列表。"""
        return record(client.request('GET', pool_path + '/allocations').success())['list']
    def job(job_id):
        """读取指定作业的最新状态。"""
        return record(client.request('GET', '/api/plugins/training-core/jobs/' + job_id).success())
    def submit(count):
        """提交指定 GPU 数量的作业并登记到清理列表。"""
        payload = {**spec, 'gpu_request': {**spec['gpu_request'], 'count': count},
            'args': ['train.py', '--expected-gpus', str(count), '--hold-seconds', '240'],
            'idempotency_key': 'topology-' + uuid4().hex}
        created = record(client.request('POST', f'/api/plugins/training-core/experiments/{resources["experiment_id"]}/jobs/submit',
            body=payload).success(201))
        jobs.append(created['job_id'])
        return created['job_id'], payload
    def ready(job_id, count):
        """判断作业日志中是否已出现指定卡数的 CUDA 就绪标记。"""
        current = job(job_id)
        assert current['state'] not in TERMINAL_JOB_STATES, '拓扑 CUDA 任务提前结束'
        logs = json.dumps(client.request('GET', '/api/plugins/training-core/jobs/' + job_id + '/logs').success())
        return current if 'TOPOLOGY_CUDA_READY' in logs and f'\\"count\\": {count}' in logs else False
    wait_for(lambda: capacity()['idle_capacity'] == 4, message='三节点未形成四卡可调度库存')
    inventory = record(client.request('GET', '/api/plugins/training-scheduler/gpu-inventory').success())['nodes']
    for slot, item in nodes.items():
        entry = next(row for row in inventory if row['node_id'] == item['node_uuid'])
        assert entry['total_gpus'] == len(item['devices']) and entry['schedulable'] is True
    assert capacity()['active_allocations'] == 0 and allocations() == []
    networks = json.loads(docker('inspect', '--format', '{{json .NetworkSettings.Networks}}', dual_container, environment=environment))
    assert set(networks) == {'bridge'}
    docker('network', 'disconnect', 'bridge', dual_container, environment=environment)
    wait_for(lambda: capacity()['idle_capacity'] == 2, message='双卡节点断网后未退出可调度集合')
    dual_job, _ = submit(2)
    sleep(5)
    assert job(dual_job)['state'] == 'queued'
    assert allocations() == []
    docker('network', 'connect', 'bridge', dual_container, environment=environment)
    dual_running = wait_for(lambda: ready(dual_job, 2), message='双卡节点恢复后任务没有自动派发')
    assert dual_running['assigned_node_uuids'] == [nodes['dual']['node_uuid']]
    singles = [submit(1)[0], submit(1)[0]]
    running = [wait_for(lambda job_id=job_id: ready(job_id, 1), message='单卡节点 CUDA 任务未就绪') for job_id in singles]
    assert {item['assigned_node_uuids'][0] for item in running} == {nodes['single-a']['node_uuid'], nodes['single-b']['node_uuid']}
    active = allocations()
    assert len(active) == 4 and len({(item['node_uuid'], item['accelerator_id']) for item in active}) == 4
    wait_for(lambda: capacity()['idle_capacity'] == 0, message='满载后 GPU 仍被计为空闲')
    before_queued = record(client.request('GET', project_path).success())
    queued, payload = submit(1)
    replay = record(client.request('POST', f'/api/plugins/training-core/experiments/{resources["experiment_id"]}/jobs/submit', body=payload).success())
    assert replay['job_id'] == queued and replay['idempotency_replay'] is True
    sleep(5)
    assert job(queued)['state'] == 'queued' and len(allocations()) == 4
    for _ in range(2):
        assert record(client.request('POST', '/api/plugins/training-core/jobs/' + queued + '/cancel', body={}).success())['state'] == 'cancelled'
    wait_for(lambda: Decimal(record(client.request('GET', project_path).success())['pool_reserved_gpu_hours'])
        == Decimal(before_queued['pool_reserved_gpu_hours']), message='排队任务取消后预算未正确归还')
    released_node = running[0]['assigned_node_uuids'][0]
    client.request('POST', '/api/plugins/training-core/jobs/' + singles[0] + '/cancel', body={}).success()
    wait_for(lambda: job(singles[0])['state'] == 'cancelled' and capacity()['idle_capacity'] == 1,
        message='运行中任务取消后 GPU 未释放')
    replacement, _ = submit(1)
    replaced = wait_for(lambda: ready(replacement, 1), message='释放出的 GPU 未被重新调度')
    assert replaced['assigned_node_uuids'] == [released_node]
    for job_id in jobs:
        if job(job_id)['state'] not in TERMINAL_JOB_STATES:
            client.request('POST', '/api/plugins/training-core/jobs/' + job_id + '/cancel', body={}).success()
    wait_for(lambda: capacity()['idle_capacity'] == 4 and allocations() == []
        and Decimal(record(client.request('GET', project_path).success())['pool_reserved_gpu_hours']) == 0,
        message='拓扑验收结束后 GPU 或预算仍有占用')
    assert all(job(job_id)['state'] == 'cancelled' for job_id in jobs)
    queued_rows = record(client.request('GET', '/api/plugins/training-scheduler/queue').success())['list']
    assert not any(row['job_id'] in jobs for row in queued_rows)
