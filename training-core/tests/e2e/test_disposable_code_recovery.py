"""验证 Redis 任务丢失后待处理代码快照仍能恢复为 ready。"""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import urlsplit
from uuid import UUID, uuid4
import zipfile

import pytest
import redis
import requests

from .disposable_stack import docker, read_state, network_for
from .live_http import Account, ApiClient, record

pytestmark = pytest.mark.e2e


def test_pending_code_upload_recovers_when_redis_loses_its_task():
    """停掉调度与 Worker 并重启 Redis 清空队列后，代码快照仍能自行恢复到 ready。"""
    location = os.environ.get('TRAINING_GPU_E2E_STATE')
    if not location:
        pytest.skip('需要独立运行栈')
    assert os.environ.get('TRAINING_E2E_DISPOSABLE') == '1'
    path = Path(location).absolute()
    state = read_state(path)
    owner = state['owner']
    names = {role: owner + '-' + role for role in ('worker', 'scheduler', 'redis', 'postgres')}
    for name in names.values():
        assert docker('inspect', '--format', '{{index .Config.Labels "tenon.training.acceptance"}}', name) == owner
    active = docker('exec', names['postgres'], 'psql', '-U', 'postgres', '-d', 'training_acceptance', '-Atc',
        "SELECT count(*) FROM plugin_training_core_training_job WHERE state NOT IN ('completed','failed','cancelled','preempted')")
    assert active == '0', '故障测试需要本轮训练任务全部终止'
    resources = json.loads((path.parent / 'job.json').read_text())
    project_id = str(UUID(resources['project_id']))
    client = ApiClient(network_for(path).panel_url)
    cache = redis.Redis.from_url(network_for(path).redis_url)
    stopped = []
    snapshot_id = ''
    try:
        client.login(Account.parse(json.loads((path.parent / 'accounts.json').read_text())['admin']))
        for role in ('scheduler', 'worker'):
            docker('stop', '--time', '10', names[role])
            stopped.append(names[role])
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as archive:
            archive.writestr('train.py', "print('CODE_RECOVERY_VERIFIED')\n")
        content = buffer.getvalue()
        digest = hashlib.sha256(content).hexdigest()
        upload = record(client.request('POST', '/api/plugins/training-core/code-uploads', body={
            'project_id': project_id, 'source_filename': 'recovery-' + uuid4().hex + '.zip',
            'size_bytes': len(content)}).success(201))
        target = urlsplit(upload['presigned_put_url'])
        assert target.scheme == 'https' and target.hostname == state['address'] and target.port == network_for(path).storage_tls_port
        assert target.username is None and target.password is None and not target.fragment
        with requests.Session() as session:
            session.trust_env = False
            try:
                response = session.put(upload['presigned_put_url'], data=content,
                    verify=str(path.parent / 'tls/ca.pem'), allow_redirects=False, timeout=(5, 30))
            except requests.RequestException:
                raise AssertionError('独立对象存储上传失败') from None
            assert response.status_code == 200
            response.close()
        completed = record(client.request('POST', '/api/plugins/training-core/code-uploads/' + upload['id'] + '/complete', body={}).success(202))
        snapshot = record(completed['snapshot'])
        snapshot_id = str(UUID(snapshot['id']))
        assert snapshot['status'] == 'pending'
        queue = 'sm:worker:queue:default'
        assert any(json.loads(value).get('payload', {}).get('snapshot_id') == snapshot_id for value in cache.lrange(queue, 0, -1))
        docker('restart', '--time', '10', names['redis'])
        cache.connection_pool.disconnect()
        deadline = monotonic() + 30
        while True:
            try:
                if cache.ping():
                    break
            except redis.exceptions.ConnectionError:
                pass
            assert monotonic() < deadline
            sleep(0.2)
        assert cache.llen(queue) == 0
        changed = docker('exec', names['postgres'], 'psql', '-U', 'postgres', '-d', 'training_acceptance', '-Atc',
            "UPDATE plugin_training_core_code_snapshot SET updated_at=NOW()-INTERVAL '20 minutes' "
            f"WHERE id='{snapshot_id}' AND project_id='{project_id}' AND status='pending' RETURNING id")
        assert changed.splitlines()[0] == snapshot_id
        for name in reversed(stopped):
            docker('start', name)
        stopped.clear()
        deadline = monotonic() + 180
        while True:
            listing = record(client.request('GET', '/api/plugins/training-core/code-snapshots?project_id=' + project_id).success())
            matches = [item for item in listing['list'] if item['id'] == snapshot_id]
            assert len(matches) == 1
            snapshot = matches[0]
            assert snapshot['status'] != 'failed'
            if snapshot['status'] == 'ready':
                assert snapshot['content_hash'] == digest and snapshot['size_bytes'] == len(content)
                break
            assert monotonic() < deadline, '持久快照未从丢失的 Redis 任务恢复'
            sleep(2)
        repeated = record(client.request('POST', '/api/plugins/training-core/code-uploads/' + upload['id'] + '/complete', body={}).success(202))
        assert record(repeated['snapshot'])['id'] == snapshot_id and repeated['status'] == 'ready'
        print('Redis 任务丢失后代码快照已恢复：' + snapshot_id)
    finally:
        for name in reversed(stopped):
            docker('start', name)
        cache.close()
        client.close()
