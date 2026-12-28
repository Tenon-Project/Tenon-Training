"""隔离 PostgreSQL 正常重启及进程崩溃后的提交/回滚验证。"""
import json
import os
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import psycopg2
import pytest
import requests

from .disposable_stack import OWNER_LABEL, docker, read_state, network_for
from .live_http import Account, ApiClient, record


pytestmark = pytest.mark.e2e


@pytest.mark.parametrize('crash', [False, True], ids=['graceful', 'sigkill'])
def test_committed_project_survives_and_uncommitted_update_rolls_back(crash):
    """验证已提交项目跨 PostgreSQL 重启存活且未提交更新回滚。"""
    configured = os.getenv('TRAINING_DATABASE_E2E_STATE')
    if not configured:
        pytest.skip('需要显式配置独立 PostgreSQL 验收环境')
    assert os.getenv('TRAINING_E2E_DISPOSABLE') == '1'
    path = Path(configured).absolute()
    state = read_state(path)
    names = {role: state['owner'] + '-' + role for role in ('postgres', 'worker', 'scheduler')}
    for name in names.values():
        assert docker('inspect', '--format', '{{index .Config.Labels "' + OWNER_LABEL + '"}}', name) == state['owner']
    active = docker('exec', names['postgres'], 'psql', '-U', 'postgres', '-d', 'training_acceptance', '-Atc',
        "SELECT count(*) FROM plugin_training_core_training_job WHERE state NOT IN ('completed','failed','cancelled','preempted')")
    assert active == '0', '验收数据库中存在未结束任务，拒绝中断'
    client = ApiClient(network_for(path).panel_url)
    pending = None
    stopped = []
    try:
        client.login(Account.parse(json.loads((path.parent / 'http-accounts.json').read_text())['apiadmin']))
        for role in ('worker', 'scheduler'):
            docker('stop', names[role])
            stopped.append(names[role])
        marker = uuid4().hex
        project = record(client.request('POST', '/api/plugins/training-core/projects/create', body={
            'name': '数据库持久化验收-' + marker[:8], 'slug': 'db-recovery-' + marker,
            'description': marker, 'pool_total_gpu_hours': '1'},
            headers={'Idempotency-Key': 'db-recovery-' + marker}).success(201))
        project_path = '/api/plugins/training-core/projects/' + project['id']
        before = record(client.request('GET', project_path).success())
        assert before['description'] == marker
        pending = psycopg2.connect(host=network_for(path).bind_host, port=network_for(path).database_port, dbname='training_acceptance',
            user='postgres', password=state['database_password'], connect_timeout=5)
        with pending.cursor() as cursor:
            for setting in ('fsync', 'synchronous_commit', 'full_page_writes'):
                cursor.execute('SELECT current_setting(%s)', (setting,))
                assert cursor.fetchone() == ('on',)
            cursor.execute('UPDATE plugin_training_core_project SET description=%s WHERE id=%s',
                ('uncommitted-' + marker, project['id']))
            assert cursor.rowcount == 1
        assert record(client.request('GET', project_path).success())['description'] == marker
        if crash:
            docker('kill', '--signal=KILL', names['postgres'])
        else:
            docker('stop', names['postgres'])
        with requests.Session() as anonymous:
            anonymous.trust_env = False
            for endpoint in ('/api/install/status', '/api/install/initial-data', '/api/settings/server-config'):
                response = anonymous.get(client.base_url + endpoint, timeout=(5, 10), allow_redirects=False)
                assert response.status_code == 503, '数据库故障不能打开安装入口：' + endpoint
                unavailable = response.json()
                assert unavailable['status'] == 0 and unavailable['code'] == 'INSTALL_STATE_UNAVAILABLE'
                assert not unavailable.get('data'), '故障响应不得包含安装凭据或初始化配置'
        docker('start', names['postgres'])
        deadline = monotonic() + 90
        while True:
            try:
                restored = client.request('GET', project_path)
                if restored.http == 200:
                    after = record(restored.success())
                    break
            except AssertionError:
                pass
            assert monotonic() < deadline, '数据库重启后项目 API 未恢复'
            sleep(1)
        assert after['id'] == before['id']
        assert after['description'] == marker
        assert after['pool_reserved_gpu_hours'] == before['pool_reserved_gpu_hours']
        assert after['pool_used_gpu_hours'] == before['pool_used_gpu_hours']
        with requests.Session() as anonymous:
            anonymous.trust_env = False
            restored_status = anonymous.get(client.base_url + '/api/install/status', timeout=(5, 10))
            assert restored_status.status_code == 200 and restored_status.json()['data']['installed'] is True
            assert anonymous.get(client.base_url + '/api/install/initial-data', timeout=(5, 10)).status_code == 403
        docker('exec', names['postgres'], 'pg_amcheck', '-U', 'postgres', '--database=training_acceptance', '--heapallindexed')
    finally:
        if pending is not None:
            pending.close()
        docker('start', names['postgres'])
        for name in reversed(stopped):
            docker('start', name)
        client.close()
