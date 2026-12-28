"""Docker runner 产物交付与必需产物门控的 e2e 验收。

验证两步流水线（训练产出必需产物 → 评估消费上游产物）在真实 Docker
节点上的完整链路：产物下载哈希一致、必需产物缺失时流水线失败且下游
不派发、容器创建事件与容器回收均被记录。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import time
import zipfile
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import requests

from .live_http import Account, ApiClient, record


pytestmark = pytest.mark.e2e
CORE = '/api/plugins/training-core'
WEIGHTS = b'{"slope": 2.0}\n'
VERIFIED = b'{"prediction_at_3": 6.0}\n'


def _wait(read, predicate, *, seconds=180):
    """轮询等待条件成立，超时抛 AssertionError。"""
    deadline = time.monotonic() + seconds
    while True:
        value = read()
        if predicate(value):
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f'状态等待超时：{value!r}')
        time.sleep(2)


def _object_url(client, url):
    """校验对象地址属于独立存储并改写为 Panel 可达 URL。"""
    parsed = urlsplit(url)
    if parsed.hostname not in (None, 'panel-internal', '127.0.0.1') or parsed.username or parsed.fragment:
        raise AssertionError('验收对象地址不属于独立存储')
    assert parsed.path.startswith('/api/s3/storage/object/')
    return client.base_url + parsed.path + ('?' + parsed.query if parsed.query else '')


def _code_snapshot(client, project_id):
    """构造代码快照：上传 artifact_job.py 压缩包并等待状态 ready。"""
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w') as output:
        output.writestr(
            'artifact_job.py',
            """import json
import os
import sys
from pathlib import Path

mode = sys.argv[1]
if mode == 'train':
    directory = Path(os.environ['SM_OUTPUT_DIR']) / 'weights'
    directory.mkdir()
    (directory / 'best.json').write_bytes(b'{"slope": 2.0}\\n')
elif mode == 'evaluate':
    source = Path(os.environ['SM_INPUT_DIR']) / 'incoming' / 'weights.json'
    weight = json.loads(source.read_bytes())
    assert weight['slope'] * 3 == 6.0
    (Path(os.environ['SM_OUTPUT_DIR']) / 'verified.json').write_bytes(b'{"prediction_at_3": 6.0}\\n')
else:
    assert mode == 'missing'
""",
        )
    content = archive.getvalue()
    upload = record(client.request('POST', f'{CORE}/code-uploads', body={
        'project_id': project_id, 'source_filename': 'artifact-acceptance.zip', 'size_bytes': len(content),
    }).success(201))
    with requests.Session() as session:
        session.trust_env = False
        response = session.put(_object_url(client, upload['presigned_put_url']), data=content,
                               allow_redirects=False, timeout=20)
        assert 200 <= response.status_code < 300
    result = record(client.request('POST', f'{CORE}/code-uploads/{upload["id"]}/complete', body={}).success(202))
    snapshot = record(result['snapshot'])
    snapshot_id = snapshot['id']
    ready = _wait(
        lambda: next(item for item in record(client.request(
            'GET', f'{CORE}/code-snapshots?project_id={project_id}',
        ).success())['list'] if item['id'] == snapshot_id),
        lambda item: item['status'] in {'ready', 'failed'},
    )
    assert ready['status'] == 'ready', ready
    return snapshot_id


def _assert_downloaded(client, job_id, expected_name, expected_bytes):
    """断言任务产物可经签名 URL 下载且内容与哈希完全一致。"""
    job = record(client.request('GET', f'{CORE}/jobs/{job_id}').success())
    assert job['state'] == 'completed' and job['exit_code'] == 0
    output = next(item for item in job['artifact_outputs'] if item['name'] == expected_name)
    assert output['status'] == 'ready'
    artifact_id = output['artifact_id']
    signed = record(client.request('POST', f'{CORE}/artifacts/{artifact_id}/download-url', body={}).success())
    assert signed['artifact']['sha256'] == hashlib.sha256(expected_bytes).hexdigest()
    with requests.Session() as session:
        session.trust_env = False
        response = session.get(_object_url(client, signed['download_url']), timeout=20, allow_redirects=False)
        assert response.status_code == 200
        assert response.content == expected_bytes


def _assert_docker_created(job_id, since):
    """断言 Docker 事件流记录了该任务的容器创建。"""
    result = subprocess.run([
        'docker', 'events', '--since', str(int(since)), '--until', str(int(time.time())),
        '--filter', 'type=container', '--filter', 'event=create',
        '--filter', f'label=sm.training.job_id={job_id}', '--format', '{{.Actor.ID}}',
    ], capture_output=True, text=True, timeout=12, check=True)
    assert result.stdout.strip(), f'Docker 未记录任务 {job_id} 的容器创建'


def _job_containers(job_id):
    """列出仍带任务标签的容器 ID（用于等待回收完成）。"""
    result = subprocess.run([
        'docker', 'ps', '-aq', '--filter', f'label=sm.training.job_id={job_id}',
    ], capture_output=True, text=True, timeout=12, check=True)
    return result.stdout.split()


def test_docker_pipeline_delivers_and_gates_required_artifacts():
    """验证产物交付流水线：必需产物缺失时失败且下游不派发。"""
    config = os.getenv('TRAINING_ARTIFACT_DOCKER_CONFIG')
    if not config or os.getenv('TRAINING_E2E_DISPOSABLE') != '1':
        pytest.skip('需要独立、连接真实 Docker 节点的验收栈')
    settings = json.loads(Path(config).read_text())
    client = ApiClient(settings['base_url'])
    client.login(Account.parse(settings['admin']))
    try:
        suffix = uuid4().hex[:10]
        project = record(client.request('POST', f'{CORE}/projects/create', body={
            'name': f'产物验收 {suffix}', 'slug': f'artifacts-{suffix}', 'pool_total_gpu_hours': 0,
        }).success(201))
        base = f'{CORE}/projects/{project["id"]}'
        experiment = record(client.request('POST', f'{base}/experiments/create',
                                           body={'name': '产物交付', 'description': ''},
                                           headers={'Idempotency-Key': f'artifact-experiment-{suffix}'}).success(201))
        version = record(client.request('POST', f'{base}/env-presets/create', body={
            'name': 'Python CPU', 'kind': 'docker', 'spec_json': {'docker_image': settings['image']},
        }, headers={'Idempotency-Key': f'artifact-env-{suffix}'}).success(201))
        snapshot = _code_snapshot(client, project['id'])
        shared = {
            'env_preset_version_id': version['id'], 'code_snapshot_id': snapshot,
            'entrypoint': 'python', 'working_dir': '/workspace/code',
            'gpu_request': {'count': 1, 'kind': 'cpu', 'vendor': 'cpu', 'min_memory_gb': 0},
            'max_runtime_seconds': 120, 'timeout_seconds': 120,
        }
        output = {'name': 'best-weights', 'path': 'weights/best.json', 'type': 'model', 'required': True}
        check = {'name': 'verification', 'path': 'verified.json', 'type': 'metric', 'required': True}
        binding = {'from_step_key': 'train', 'output_name': 'best-weights', 'path': 'incoming/weights.json'}
        for mode, final_state in (('train', 'completed'), ('missing', 'failed')):
            spec = {
                'name': f'产物交付 {mode}',
                'steps': [
                    {'step_key': 'train', 'job_spec_json': {
                        **shared, 'args': ['artifact_job.py', mode], 'outputs': [output],
                    }},
                    {'step_key': 'evaluate', 'job_spec_json': {
                        **shared, 'args': ['artifact_job.py', 'evaluate'], 'inputs': [binding], 'outputs': [check],
                    }},
                ],
                'edges': [{'from_step_key': 'train', 'to_step_key': 'evaluate'}],
            }
            pipeline = record(client.request('POST', f'{base}/pipelines/create', body=spec).success(201))
            since = time.time()
            run = record(client.request('POST', f'{CORE}/pipelines/{pipeline["pipeline_id"]}/run',
                                        body={'experiment_id': experiment['id']}).success(201))
            result = _wait(lambda: record(client.request('GET', f'{CORE}/pipeline-runs/{run["run_id"]}').success()),
                           lambda item: item['state'] in {'completed', 'failed', 'cancelled'})
            assert result['state'] == final_state, result
            steps = {step['step_key']: step for step in result['steps']}
            _assert_docker_created(steps['train']['job_id'], since)
            if mode == 'train':
                _assert_docker_created(steps['evaluate']['job_id'], since)
                _assert_downloaded(client, steps['train']['job_id'], 'best-weights', WEIGHTS)
                _assert_downloaded(client, steps['evaluate']['job_id'], 'verification', VERIFIED)
            else:
                assert steps['evaluate']['job_id'] is None
                assert 'best-weights' in steps['train']['error_message']
                job = record(client.request('GET', f'{CORE}/jobs/{steps["train"]["job_id"]}').success())
                assert job['state'] == 'completed' and job['artifact_outputs'][0]['status'] == 'missing'
            for step in steps.values():
                if step['job_id'] is not None:
                    _wait(lambda: _job_containers(step['job_id']), lambda containers: not containers, seconds=45)
    finally:
        client.close()
