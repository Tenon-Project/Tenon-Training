"""独立训练栈 Redis 丢失后的真实节点命令回执恢复。"""
from __future__ import annotations

import json
import os
from pathlib import Path
from time import monotonic, sleep
from uuid import UUID

import pytest
import redis

from .disposable_stack import OWNER_LABEL, docker, read_state, network_for
from .live_http import Account, ApiClient, record


pytestmark = pytest.mark.e2e

_READBACK = '''
import django,json,os,sys,time
django.setup()
from django.core.cache import cache
from src.util.cache_keys import CACHE_KEY_NODE_ONLINE,CACHE_PREFIX_DOCKER_RESPONSE,CHANNEL_NODE_CLIENT
import redis
node,request,user,seconds=sys.argv[1:]
connection=redis.Redis.from_url(os.environ['REDIS_URL'])
deadline=time.monotonic()+float(seconds)
value=None
while time.monotonic()<deadline:
    value=cache.get(CACHE_PREFIX_DOCKER_RESPONSE+':'+node+':'+request)
    if value is not None: break
    time.sleep(.2)
result=value.get('result') if type(value) is dict else None
print(json.dumps({'received':type(value) is dict,
    'identity_matches':type(value) is dict and value.get('request_user_id')==int(user),
    'ok':type(result) is dict and result.get('ok') is True,
    'node_online':bool(cache.get(CACHE_KEY_NODE_ONLINE+'_'+node)),
    'group_members':connection.zcard('asgi:group:'+CHANNEL_NODE_CLIENT+'_'+node)}))
'''


def _docker_readback(client: ApiClient, *, panel: str, node_uuid: str, user_id: int, timeout: float = 10) -> dict[str, object]:
    """通过真实 HTTP 派发只读请求，在隔离 Panel 中核对绑定的实际节点回包。"""
    dispatched = record(client.request('GET', '/api/nodes/' + node_uuid + '/docker/container/list').success())
    request_id = str(UUID(str(dispatched['request_id'])))
    return record(json.loads(docker('exec', '-e', 'SKIP_READY_DB_ACCESS=1', panel,
        'python', '-c', _READBACK, node_uuid, request_id, str(user_id), str(timeout))))


def test_node_docker_readback_recovers_after_redis_data_loss() -> None:
    """Redis 真正重启丢数据后，保持 Panel/Node 进程不重启仍能取得真实 Docker 回包。"""
    location = os.environ.get('TRAINING_GPU_E2E_STATE')
    if not location:
        pytest.skip('需要独立验收栈')
    assert os.environ.get('TRAINING_E2E_DISPOSABLE') == '1'
    path = Path(location).absolute()
    state = read_state(path)
    owner = state['owner']
    names = {role: owner + '-' + role for role in ('panel', 'worker', 'scheduler', 'redis', 'postgres')}
    for name in names.values():
        assert docker('inspect', '--format', '{{index .Config.Labels "' + OWNER_LABEL + '"}}', name) == owner
    assert docker('exec', names['postgres'], 'psql', '-U', 'postgres', '-d', 'training_acceptance', '-Atc',
        "SELECT count(*) FROM plugin_training_core_training_job WHERE state NOT IN ('completed','failed','cancelled','preempted')") == '0'
    node_uuid = str(UUID(json.loads((path.parent / 'node.json').read_text())['uuid']))
    client = ApiClient(network_for(path).panel_url)
    connection = redis.Redis.from_url(network_for(path).redis_url)
    stopped: list[str] = []
    try:
        account = Account.parse(json.loads((path.parent / 'accounts.json').read_text())['admin'])
        user_id = client.login(account)
        before = _docker_readback(client, panel=names['panel'], node_uuid=node_uuid, user_id=user_id)
        assert before['received'] and before['identity_matches'] and before['ok'], before
        for role in ('scheduler', 'worker'):
            docker('stop', '--time', '10', names[role])
            stopped.append(names[role])
        connection.set(owner + ':redis-loss-probe', '1', ex=120)
        docker('restart', '--time', '10', names['redis'])
        connection.connection_pool.disconnect()
        deadline = monotonic() + 90
        while True:
            try:
                if connection.ping():
                    break
            except redis.ConnectionError:
                pass
            assert monotonic() < deadline, '独立 Redis 未恢复'
            sleep(.2)
        assert connection.get(owner + ':redis-loss-probe') is None
        while True:
            try:
                remaining = deadline - monotonic()
                assert remaining > 0, 'Redis 恢复后未在限定时间收到节点回包'
                after = _docker_readback(client, panel=names['panel'], node_uuid=node_uuid, user_id=user_id,
                    timeout=min(10, remaining))
                if after['received'] and after['identity_matches'] and after['ok']:
                    break
            except AssertionError:
                assert monotonic() < deadline, 'Redis 恢复后节点未恢复在线'
            assert monotonic() < deadline, json.dumps(after, sort_keys=True) if 'after' in locals() else '节点未就绪'
            sleep(min(1, max(0, deadline - monotonic())))
        assert after['received'] and after['identity_matches'] and after['ok'], json.dumps(after, sort_keys=True)
    finally:
        for name in reversed(stopped):
            docker('start', name)
        connection.close()
        client.close()
