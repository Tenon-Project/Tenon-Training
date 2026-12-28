"""验证独立栈中已有真实训练输出的合并读取与授权。"""
import json
import os
from pathlib import Path
from uuid import UUID

import pytest

from .disposable_stack import read_state, network_for
from .live_http import Account, ApiClient, record


pytestmark = pytest.mark.e2e


def test_real_job_combines_stderr_and_stdout_with_scoped_ticket():
    """两路真实日志可按序号合并读取，且越权角色与匿名访问被拒。"""
    raw = os.environ.get('TRAINING_GPU_E2E_STATE')
    job_id = os.environ.get('TRAINING_LOG_E2E_JOB_ID')
    if not raw or not job_id:
        pytest.skip('需要独立栈和已产生两路日志的本轮训练任务')
    if os.environ.get('TRAINING_E2E_DISPOSABLE') != '1':
        pytest.fail('日志验收只允许显式的一次性环境')
    assert str(UUID(job_id)) == job_id
    path = Path(raw).absolute()
    read_state(path)
    resources = json.loads((path.parent / 'job.json').read_text())
    accounts = json.loads((path.parent / 'accounts.json').read_text())
    clients = {role: ApiClient(network_for(path).panel_url) for role in ('admin', 'member', 'noperm', 'anonymous')}
    try:
        for role, client in clients.items():
            if role != 'anonymous':
                client.login(Account.parse(accounts[role]))
        client = clients['admin']
        job_path = '/api/plugins/training-core/jobs/' + job_id
        job = record(client.request('GET', job_path).success())
        assert job['project_id'] == resources['project_id']
        separate = {stream: record(client.request('GET', job_path + '/logs?stream=' + stream).success())
            for stream in ('stdout', 'stderr')}
        assert all(result['chunks'] for result in separate.values()), '验收任务必须实际产生两路日志'
        combined = record(client.request('GET', job_path + '/logs?stream=all').success())
        expected = sorted([chunk for result in separate.values() for chunk in result['chunks']], key=lambda item: item['seq'])
        assert combined['stream'] == 'all' and combined['chunks'] == expected
        ticket = record(client.request('POST', job_path + '/log-stream-ticket', body={'stream': 'all'}).success())
        assert ticket['stream_id'] == 'jobs/' + job_id + '/all'
        for role in ('member', 'noperm'):
            clients[role].request('GET', job_path + '/logs?stream=all').denied(403, 'PERMISSION_DENIED')
            clients[role].request('POST', job_path + '/log-stream-ticket', body={'stream': 'all'}).denied(403, 'PERMISSION_DENIED')
        clients['anonymous'].request('GET', job_path + '/logs?stream=all').denied(403, 'TOKEN_MISSING')
        clients['anonymous'].request('POST', job_path + '/log-stream-ticket', body={'stream': 'all'}).denied(403, 'TOKEN_MISSING')
        client.request('POST', job_path + '/log-stream-ticket', body={'stream': 'terminal'}).denied(400, 'training.validation_error')
    finally:
        for client in clients.values():
            client.close()
