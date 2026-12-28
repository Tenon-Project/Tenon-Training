"""在专属栈上验证 API、调度、Docker Runner 和真实 CUDA 训练。"""
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
from time import monotonic, sleep
from uuid import uuid4
from urllib.parse import urlsplit
import zipfile

import pytest
import requests

from .disposable_stack import read_state, network_for
from .live_http import Account, ApiClient, record


pytestmark = pytest.mark.e2e
TERMINAL_JOB_STATES = frozenset({'completed', 'failed', 'cancelled', 'preempted'})


@pytest.fixture
def gpu_stack():
    """提供独占 GPU 验收栈的 API 客户端、作业资源与作业登记簿，并在收尾时取消未结束作业。"""
    raw_path = os.environ.get('TRAINING_GPU_E2E_STATE')
    if not raw_path:
        pytest.skip('需要显式配置独立 GPU 验收栈')
    if os.environ.get('TRAINING_E2E_DISPOSABLE') != '1':
        pytest.fail('GPU E2E 只允许一次性环境')
    path = Path(raw_path).absolute()
    read_state(path)
    resources = json.loads((path.parent / 'job.json').read_text())
    client = ApiClient(network_for(path).panel_url)
    jobs = []
    try:
        role = os.environ.get('TRAINING_GPU_E2E_ACCOUNT_ROLE', 'admin')
        assert role in {'admin', 'apiadmin'}
        account_file = 'http-accounts.json' if role == 'apiadmin' else 'accounts.json'
        client.login(Account.parse(json.loads((path.parent / account_file).read_text())[role]))
        yield client, resources, jobs
    finally:
        try:
            for job_id in jobs:
                job_path = '/api/plugins/training-core/jobs/' + job_id
                current = record(client.request('GET', job_path).success())
                if current['state'] not in TERMINAL_JOB_STATES:
                    client.request('POST', job_path + '/cancel', body={}).success()
        finally:
            client.close()


def test_real_cuda_job_completes_and_replay_does_not_duplicate_budget(gpu_stack):
    """真实 CUDA 任务完成，且幂等重放不会重复扣减 GPU 额度。"""
    client, resources, jobs = gpu_stack
    completed = False
    capacity = record(client.request('GET', '/api/plugins/training-core/gpu-pools/acceptance-gpu/capacity').success())
    if type(capacity.get('idle_capacity')) is not int or capacity['idle_capacity'] < 1:
        pytest.fail('独立 GPU 资源池没有空闲设备；不能绕过调度检查使用既有推理占用的 GPU')
    project_path = '/api/plugins/training-core/projects/' + resources['project_id']
    before = record(client.request('GET', project_path).success())
    payload = {**resources['payload'], 'entrypoint': '/opt/acceptance/gpu_smoke_training.py',
        'args': [], 'idempotency_key': 'cuda-acceptance-' + uuid4().hex}
    submit_path = f'/api/plugins/training-core/experiments/{resources["experiment_id"]}/jobs/submit'
    job = record(client.request('POST', submit_path, body=payload).success(201))
    job_id = job['job_id']
    jobs.append(job_id)
    replay = record(client.request('POST', submit_path, body=payload).success())
    assert replay['job_id'] == job_id and replay['idempotency_replay'] is True
    deadline = monotonic() + 600
    while monotonic() < deadline:
        current = record(client.request('GET', '/api/plugins/training-core/jobs/' + job_id).success())
        if current['state'] in TERMINAL_JOB_STATES:
            assert current['state'] == 'completed', f'GPU 任务终态：{current["state"]}，job={job_id}'
            assert current['exit_code'] == 0
            completed = True
            break
        sleep(3)
    assert completed, f'GPU 任务未在限定时间结束，job={job_id}'
    logs = client.request('GET', f'/api/plugins/training-core/jobs/{job_id}/logs').success()
    text = json.dumps(logs)
    assert 'CUDA_TRAINING_VERIFIED' in text and 'cuda:0' in text
    merged = record(client.request('GET', f'/api/plugins/training-core/jobs/{job_id}/logs?stream=all').success())
    separate = [record(client.request('GET', f'/api/plugins/training-core/jobs/{job_id}/logs?stream={stream}').success())
        for stream in ('stdout', 'stderr')]
    assert all(item['chunks'] for item in separate), '真实训练必须产生 stdout 与 stderr'
    assert merged['chunks'] == sorted([chunk for item in separate for chunk in item['chunks']], key=lambda chunk: chunk['seq'])
    after = record(client.request('GET', project_path).success())
    assert Decimal(after['pool_reserved_gpu_hours']) == Decimal(before['pool_reserved_gpu_hours'])
    assert Decimal(after['pool_used_gpu_hours']) >= Decimal(before['pool_used_gpu_hours'])
    replay = record(client.request('POST', submit_path, body=payload).success())
    assert replay['job_id'] == job_id
    final = record(client.request('GET', project_path).success())
    assert final['pool_used_gpu_hours'] == after['pool_used_gpu_hours']
    assert final['pool_reserved_gpu_hours'] == after['pool_reserved_gpu_hours']
    client.request('POST', submit_path, body={**payload, 'args': ['changed-intent']}).denied(409, 'training.conflict')
    unchanged = record(client.request('GET', project_path).success())
    assert unchanged['pool_used_gpu_hours'] == final['pool_used_gpu_hours']
    assert unchanged['pool_reserved_gpu_hours'] == final['pool_reserved_gpu_hours']


def test_busy_gpu_job_cancellation_releases_reservation_once(gpu_stack):
    """GPU 满载时排队任务取消后，预留额度只归还一次且不产生用量。"""
    client, resources, jobs = gpu_stack
    capacity = record(client.request('GET', '/api/plugins/training-core/gpu-pools/acceptance-gpu/capacity').success())
    if capacity.get('idle_capacity') != 0:
        pytest.skip('本场景要求真实 GPU 忙碌，不伪造设备状态')
    project_path = '/api/plugins/training-core/projects/' + resources['project_id']
    before = record(client.request('GET', project_path).success())
    assert Decimal(before['pool_reserved_gpu_hours']) == 0
    payload = {**resources['payload'], 'entrypoint': '/opt/acceptance/gpu_smoke_training.py',
        'args': [], 'idempotency_key': 'queued-cancel-' + uuid4().hex}
    submit_path = f'/api/plugins/training-core/experiments/{resources["experiment_id"]}/jobs/submit'
    created = record(client.request('POST', submit_path, body=payload).success(201))
    job_id = created['job_id']
    jobs.append(job_id)
    replay = record(client.request('POST', submit_path, body=payload).success())
    assert replay['job_id'] == job_id and replay['idempotency_replay'] is True
    reserved = record(client.request('GET', project_path).success())
    assert Decimal(reserved['pool_reserved_gpu_hours']) > 0
    job_path = '/api/plugins/training-core/jobs/' + job_id
    assert record(client.request('GET', job_path).success())['state'] == 'queued'
    for _ in range(2):
        cancelled = record(client.request('POST', job_path + '/cancel', body={}).success())
        assert cancelled['state'] == 'cancelled'
    deadline = monotonic() + 30
    while True:
        final = record(client.request('GET', project_path).success())
        if Decimal(final['pool_reserved_gpu_hours']) == 0:
            break
        assert monotonic() < deadline, '排队取消后额度未归还'
        sleep(1)
    assert final['pool_used_gpu_hours'] == before['pool_used_gpu_hours']
    queue = record(client.request('GET', '/api/plugins/training-core/queue').success())
    assert all(row['job_id'] != job_id for row in queue['list'])
    assert record(client.request('GET', job_path).success())['state'] == 'cancelled'


def test_real_runner_failure_streams_stderr_and_releases_budget(gpu_stack):
    """Runner 参数错误失败时 stderr 实时可见，且预算不被重复占用。"""
    client, resources, jobs = gpu_stack
    project_path = '/api/plugins/training-core/projects/' + resources['project_id']
    before = record(client.request('GET', project_path).success())
    payload = {**resources['payload'], 'entrypoint': '/opt/acceptance/gpu_smoke_training.py',
        'args': ['--invalid-acceptance-argument'], 'idempotency_key': 'log-failure-' + uuid4().hex}
    submit_path = f'/api/plugins/training-core/experiments/{resources["experiment_id"]}/jobs/submit'
    created = record(client.request('POST', submit_path, body=payload).success(201))
    job_id = created['job_id']
    jobs.append(job_id)
    job_path = '/api/plugins/training-core/jobs/' + job_id
    ticket = record(client.request('POST', job_path + '/log-stream-ticket', body={'stream': 'all'}).success())
    assert ticket['stream_id'] == f'jobs/{job_id}/all'
    assert ticket['url'].startswith(f'/api/plugins/training-core/streams/jobs/{job_id}/all/sse?')
    seen, size = {}, 0
    deadline = monotonic() + 120
    with requests.Session() as session:
        session.trust_env = False
        with session.get(client.base_url + ticket['url'], stream=True, timeout=(5, 20), allow_redirects=False) as response:
            assert response.status_code == 200
            assert response.headers['Content-Type'].startswith('text/event-stream')
            for line in response.iter_lines(chunk_size=1):
                size += len(line)
                assert monotonic() < deadline and size < 4 * 1024**2, '真实日志流等待或大小超限'
                if not line.startswith(b'data:') or not line[5:].strip():
                    continue
                envelope = record(json.loads(line[5:]))
                if envelope.get('event_type') != 'training.log.chunk':
                    continue
                assert envelope['stream_id'] == f'plugin/training-core/jobs/{job_id}/all'
                data = record(envelope['data'])
                assert data['job_id'] == job_id and data['stream'] in {'stdout', 'stderr'}
                assert type(data['seq']) is int and data['seq'] == envelope['seq']
                seen.setdefault(data['stream'], []).append(data['text'])
                if set(seen) == {'stdout', 'stderr'}:
                    break
    assert set(seen) == {'stdout', 'stderr'}
    assert 'unrecognized arguments' in ''.join(seen['stderr'])
    while True:
        current = record(client.request('GET', job_path).success())
        if current['state'] in TERMINAL_JOB_STATES:
            assert current['state'] == 'failed' and current['exit_code'] == 2
            break
        assert monotonic() < deadline, '失败任务未进入终态'
        sleep(2)
    merged = record(client.request('GET', job_path + '/logs?stream=all').success())
    assert 'unrecognized arguments' in ''.join(chunk['text'] for chunk in merged['chunks'])
    after = record(client.request('GET', project_path).success())
    assert Decimal(after['pool_reserved_gpu_hours']) == Decimal(before['pool_reserved_gpu_hours'])
    assert record(client.request('POST', submit_path, body=payload).success())['job_id'] == job_id
    final = record(client.request('GET', project_path).success())
    assert final['pool_used_gpu_hours'] == after['pool_used_gpu_hours']
    assert final['pool_reserved_gpu_hours'] == after['pool_reserved_gpu_hours']


def _uploaded_cuda_spec(client, resources, *, source=None, state_path=None):
    """上传 CUDA 冒烟脚本并等待快照就绪，返回可直接提交的任务规格。

    Args:
        client: 已登录的验收栈 API 客户端。
        resources: 项目、实验与基础 payload 资源。
        source: 自定义训练脚本源码，缺省使用通用 CUDA 冒烟脚本。
        state_path: 验收栈状态文件路径，缺省读取环境变量。

    Returns:
        指向就绪代码快照的任务提交规格。
    """
    configured = state_path or os.getenv('TRAINING_GPU_E2E_STATE')
    if not configured:
        raise ValueError('代码上传需要独立验收状态路径')
    path = Path(configured).absolute()
    state = read_state(path)
    if source is None:
        source = ("import argparse\nimport torch\nassert torch.cuda.is_available()\n"
            "assert torch.ones(8, device='cuda').sum().item() == 8\n"
            "print('PIPELINE_CUDA_READY', flush=True)\nargparse.ArgumentParser().parse_args()\n")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w') as output:
        output.writestr('train.py', source)
    content = archive.getvalue()
    upload = record(client.request('POST', '/api/plugins/training-core/code-uploads', body={
        'project_id': resources['project_id'], 'source_filename': 'pipeline-log-acceptance.zip',
        'size_bytes': len(content)}).success(201))
    target = urlsplit(upload['presigned_put_url'])
    assert target.scheme == 'https' and target.hostname == state['address'] and target.port == network_for(path).storage_tls_port
    assert target.username is None and target.password is None and not target.fragment
    with requests.Session() as session:
        session.trust_env = False
        try:
            response = session.put(upload['presigned_put_url'], data=content, verify=str(path.parent / 'tls/ca.pem'),
                allow_redirects=False, timeout=(5, 30))
        except requests.RequestException:
            raise AssertionError('独立制品 HTTPS 上传失败') from None
        assert response.status_code == 200
        response.close()
    snapshot = record(record(client.request('POST', f'/api/plugins/training-core/code-uploads/{upload["id"]}/complete', body={}).success(202))['snapshot'])
    deadline = monotonic() + 120
    while True:
        listing = record(client.request('GET', '/api/plugins/training-core/code-snapshots?project_id=' + resources['project_id']).success())
        snapshot = next(item for item in listing['list'] if item['id'] == snapshot['id'])
        assert snapshot['status'] != 'failed', '真实代码快照准备失败'
        if snapshot['status'] == 'ready':
            break
        assert monotonic() < deadline, '上传代码快照未就绪'
        sleep(2)
    spec = {**resources['payload'], 'code_snapshot_id': snapshot['id'], 'entrypoint': 'python',
        'working_dir': '/workspace/code', 'args': ['train.py']}
    spec['repro_bundle_input'] = spec.pop('repro_bundle')
    return spec


def test_real_pipeline_failure_keeps_job_logs_readable(gpu_stack):
    """流水线步骤失败后，作业日志仍可读取并保留失败前的 CUDA 输出。"""
    client, resources, jobs = gpu_stack
    spec = _uploaded_cuda_spec(client, resources)
    spec['args'].append('--invalid-acceptance-argument')
    pipeline = record(client.request('POST', f'/api/plugins/training-core/projects/{resources["project_id"]}/pipelines/create', body={
        'name': '日志验收-' + uuid4().hex[:8], 'steps': [
            {'step_key': 'train', 'name': '训练', 'job_spec_json': spec, 'retry_limit': 0, 'order_index': 0}],
        'edges': []}).success(201))
    run = record(client.request('POST', f'/api/plugins/training-core/pipelines/{pipeline["pipeline_id"]}/run',
        body={'experiment_id': resources['experiment_id']}).success(201))
    jobs.extend(run['dispatched_jobs'])
    assert len(jobs) == 1
    run_path = '/api/plugins/training-core/pipeline-runs/' + run['run_id']
    deadline = monotonic() + 120
    try:
        while True:
            current = record(client.request('GET', run_path).success())
            if current['state'] in {'completed', 'failed', 'cancelled'}:
                assert current['state'] == 'failed'
                assert len(current['steps']) == 1 and current['steps'][0]['state'] == 'failed'
                assert current['steps'][0]['job_id'] == jobs[0]
                break
            assert monotonic() < deadline, 'Runner 失败后流水线未收敛'
            sleep(2)
        logs = record(client.request('GET', '/api/plugins/training-core/jobs/' + jobs[0] + '/logs?stream=all').success())
        text = ''.join(chunk['text'] for chunk in logs['chunks'])
        assert 'unrecognized arguments' in text and 'PIPELINE_CUDA_READY' in text
        print('已验证流水线运行 ID：' + run['run_id'])
    finally:
        current = record(client.request('GET', run_path).success())
        if current['state'] not in {'completed', 'failed', 'cancelled'}:
            client.request('POST', run_path + '/cancel', body={}).success()


def test_real_running_pipeline_keeps_its_definition_when_edited(gpu_stack):
    """运行中的流水线被编辑后，本次运行仍按冻结的原始定义收敛。"""
    client, resources, jobs = gpu_stack
    spec = _uploaded_cuda_spec(client, resources, source=(
        "import argparse,time,torch\nparser=argparse.ArgumentParser()\n"
        "parser.add_argument('--hold',type=int,default=0)\nargs=parser.parse_args()\n"
        "assert torch.cuda.is_available()\nassert torch.ones(8,device='cuda').sum().item()==8\n"
        "print('PIPELINE_CUDA_READY',flush=True)\ntime.sleep(args.hold)\n"
        "print('FROZEN_SOURCE_COMPLETED',flush=True)\n"))
    created = record(client.request('POST', f'/api/plugins/training-core/projects/{resources["project_id"]}/pipelines/create',
        body={'name': '原始运行-' + uuid4().hex[:8], 'steps': [
            {'step_key': key, 'name': key, 'job_spec_json': {**spec,
                'args': ['train.py', '--hold', '30'] if key == 'source' else ['train.py']},
                'retry_limit': 0, 'order_index': index}
            for index, key in enumerate(('source', 'branch', 'tail'))],
            'edges': [{'from_step_key': 'source', 'to_step_key': 'branch'},
                {'from_step_key': 'branch', 'to_step_key': 'tail'}]}).success(201))
    pipeline_path = '/api/plugins/training-core/pipelines/' + created['pipeline_id']
    detail = record(client.request('GET', pipeline_path).success())
    ids = {step['step_key']: step['step_id'] for step in detail['steps']}
    client.request('POST', pipeline_path + '/conditionals/set', body={'from_step_id': ids['source'],
        'to_step_id': ids['branch'], 'condition_type': 'on_failure'}).success(201)
    original_version = record(client.request('GET', pipeline_path).success())['version']
    run = record(client.request('POST', pipeline_path + '/run', body={
        'experiment_id': resources['experiment_id']}).success(201))
    jobs.extend(run['dispatched_jobs'])
    assert len(jobs) == 1
    run_path = '/api/plugins/training-core/pipeline-runs/' + run['run_id']
    job_path = '/api/plugins/training-core/jobs/' + jobs[0]
    try:
        deadline = monotonic() + 120
        while True:
            job = record(client.request('GET', job_path).success())
            logs = record(client.request('GET', job_path + '/logs?stream=all').success())
            if 'PIPELINE_CUDA_READY' in ''.join(chunk['text'] for chunk in logs['chunks']):
                break
            assert job['state'] not in TERMINAL_JOB_STATES and monotonic() < deadline
            sleep(2)
        assert job['state'] == 'running'
        assert record(client.request('GET', run_path).success())['state'] == 'running'
        client.request('POST', pipeline_path + '/update', body={'name': '后续版本', 'steps': [
            {'step_key': key, 'name': '新名称-' + key, 'job_spec_json': {**spec,
                'args': ['train.py', '--edited-must-not-run']}, 'retry_limit': 0, 'order_index': index}
            for index, key in enumerate(('source', 'branch', 'tail'))],
            'edges': [{'from_step_key': 'source', 'to_step_key': 'branch'},
                {'from_step_key': 'branch', 'to_step_key': 'tail'}]}).success()
        edited = record(client.request('GET', pipeline_path).success())
        new_ids = {step['step_key']: step['step_id'] for step in edited['steps']}
        client.request('POST', pipeline_path + '/conditionals/set', body={'from_step_id': new_ids['source'],
            'to_step_id': new_ids['branch'], 'condition_type': 'on_success'}).success(201)
        assert record(client.request('GET', job_path).success())['state'] == 'running'
        while True:
            current = record(client.request('GET', run_path).success())
            if current['state'] in {'completed', 'failed', 'cancelled'}:
                break
            assert monotonic() < deadline, '修改流水线后原运行未收敛'
            sleep(2)
        assert current['state'] == 'completed'
        assert current['pipeline_version'] == original_version
        assert current['pipeline_name'] == detail['name']
        assert [step['step_name'] for step in current['steps']] == ['source', 'branch', 'tail']
        assert [step['state'] for step in current['steps']] == ['completed', 'skipped', 'skipped']
        assert [step['job_id'] for step in current['steps']] == [jobs[0], None, None]
        assert record(client.request('GET', job_path).success())['exit_code'] == 0
        print('已验证运行中编辑的冻结快照：' + run['run_id'])
    finally:
        current = record(client.request('GET', run_path).success())
        if current['state'] not in {'completed', 'failed', 'cancelled'}:
            client.request('POST', run_path + '/cancel', body={}).success()


@pytest.mark.parametrize('fault', ['worker_restart', 'scheduler_restart', 'node_restart', 'redis_loss'])
def test_worker_restart_keeps_secret_logs_redacted_and_settles_once(gpu_stack, fault):
    """注入 Worker/调度器/节点/Redis 故障后，密钥日志保持脱敏且任务只结算一次。"""
    client, resources, jobs = gpu_stack
    path = Path(os.environ['TRAINING_GPU_E2E_STATE']).absolute()
    state = read_state(path)
    receipt = json.loads((path.parent / 'worker.json').read_text())
    worker = state['owner'] + '-worker'
    if receipt.get('owner') != state['owner'] or receipt.get('container') != worker:
        pytest.fail('Worker 回执与本轮资源不一致')
    from .disposable_stack import docker, network_for
    actual = docker('inspect', '--format', '{{index .Config.Labels "tenon.training.acceptance"}}', worker)
    if actual != state['owner']:
        pytest.fail('拒绝重启非本轮 Worker')
    project_path = '/api/plugins/training-core/projects/' + resources['project_id']
    before = record(client.request('GET', project_path).success())
    canary = 'acceptance-canary-' + secrets.token_hex(24)
    name = 'CANARY_' + uuid4().hex[:12].upper()
    secret = record(client.request('POST', project_path + '/secrets/create', body={
        'name': name, 'value': canary}).success(201))
    try:
        version = record(client.request('POST', project_path + '/env-presets/create', body={
            'name': 'Worker 恢复验收 ' + uuid4().hex[:8], 'kind': 'docker',
            'spec_json': {'docker_image': resources['image'] + '-recovery',
                'memory_limit_bytes': 2 * 1024**3, 'cpu_limit_cores': 2, 'framework': 'ultralytics'}},
            headers={'Idempotency-Key': 'recovery-environment-' + uuid4().hex}).success(201))
        payload = {**resources['payload'], 'env_preset_version_id': version['id'],
            'entrypoint': '/opt/acceptance/gpu_smoke_training.py', 'args': ['--recovery-probe', '--canary-env', name],
            'secret_refs': [name],
            'idempotency_key': 'worker-restart-' + uuid4().hex}
        submit_path = f'/api/plugins/training-core/experiments/{resources["experiment_id"]}/jobs/submit'
        job = record(client.request('POST', submit_path, body=payload).success(201))
        job_id = job['job_id']
        jobs.append(job_id)
        job_path = '/api/plugins/training-core/jobs/' + job_id
        deadline = monotonic() + 300
        while True:
            current = record(client.request('GET', job_path).success())
            logs = json.dumps(client.request('GET', job_path + '/logs').success())
            if canary in logs:
                pytest.fail('Worker 重启前已出现未脱敏凭据')
            if 'CUDA_RECOVERY_READY' in logs:
                break
            assert current['state'] not in TERMINAL_JOB_STATES, '恢复探针提前结束'
            assert monotonic() < deadline, '恢复探针未就绪'
            sleep(2)
        if fault == 'redis_loss':
            import redis
            cache = redis.Redis.from_url(network_for(path).redis_url)
            marker = state['owner'] + ':fault-marker:' + uuid4().hex
            cache.set(marker, 'temporary', ex=120)
            redis_name = state['owner'] + '-redis'
            if docker('inspect', '--format', '{{index .Config.Labels "tenon.training.acceptance"}}', redis_name) != state['owner']:
                pytest.fail('Redis 不属于本轮验收')
            subprocess.run(['docker', 'restart', '--time', '10', redis_name], check=True,
                capture_output=True, text=True, timeout=60)
            cache.connection_pool.disconnect()
            ready_deadline = monotonic() + 30
            while True:
                try:
                    if cache.ping():
                        break
                except redis.exceptions.ConnectionError:
                    pass
                assert monotonic() < ready_deadline, '独占 Redis 未在重启后恢复连接'
                sleep(0.2)
            assert cache.get(marker) is None, 'Redis 重启后测试数据未丢失'
            cache.close()
        if fault in {'redis_loss', 'node_restart'}:
            from .disposable_node import assigned_node_target
            assigned = current['assigned_node_uuids']
            assert type(assigned) is list and len(assigned) == 1
            host, node = assigned_node_target(path, assigned[0])
            from .disposable_node import _docker_environment
            remote_environment = _docker_environment(host)
            inspected = docker('inspect', '--format',
                '{{index .Config.Labels "tenon.training.acceptance"}}', node, environment=remote_environment)
            assert inspected == state['owner']
            docker('restart', '--time', '10', node, environment=remote_environment)
        if fault == 'scheduler_restart':
            scheduler = state['owner'] + '-scheduler'
            assert docker('inspect', '--format', '{{index .Config.Labels "tenon.training.acceptance"}}', scheduler) == state['owner']
            subprocess.run(['docker', 'restart', '--time', '10', scheduler], check=True,
                capture_output=True, text=True, timeout=60)
        elif fault in {'worker_restart', 'redis_loss'}:
            subprocess.run(['docker', 'restart', '--time', '10', worker], check=True,
                capture_output=True, text=True, timeout=60)
        deadline = monotonic() + 360
        while True:
            current = record(client.request('GET', job_path).success())
            if current['state'] in TERMINAL_JOB_STATES:
                break
            assert monotonic() < deadline, 'Worker 重启后任务未结束'
            sleep(3)
        assert current['state'] == 'completed' and current['exit_code'] == 0
        logs = json.dumps(client.request('GET', job_path + '/logs').success())
        if canary in logs:
            pytest.fail('Worker 重启后日志泄露了运行时凭据')
        assert 'CANARY_AFTER_RESTART=[REDACTED_SECRET]' in logs
        assert 'CUDA_TRAINING_VERIFIED' in logs
        after = record(client.request('GET', project_path).success())
        assert after['pool_reserved_gpu_hours'] == before['pool_reserved_gpu_hours']
        replay = record(client.request('POST', submit_path, body=payload).success())
        assert replay['job_id'] == job_id and replay['idempotency_replay'] is True
        final = record(client.request('GET', project_path).success())
        assert final['pool_used_gpu_hours'] == after['pool_used_gpu_hours']
        assert final['pool_reserved_gpu_hours'] == after['pool_reserved_gpu_hours']
    finally:
        client.request('POST', project_path + '/secrets/' + secret['id'] + '/delete', body={}).success()
