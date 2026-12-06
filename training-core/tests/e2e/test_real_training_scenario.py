"""通过独立栈的真实认证验证 GPU 资源池写入与权限边界。"""
from collections.abc import Iterator
from dataclasses import dataclass
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from .disposable_stack import read_state, network_for
from .live_http import Account, ApiClient, record

pytestmark = pytest.mark.e2e
BASE = '/api/plugins/training-scheduler/gpu-pools'


@dataclass(frozen=True)
class PoolActors:
    """隔离环境中的真实账号与受管节点。"""
    admin: ApiClient
    member: ApiClient
    noperm: ApiClient
    anonymous: ApiClient
    node_uuid: str


@pytest.fixture(scope='session')
def pool_actors() -> Iterator[PoolActors]:
    """仅使用明确指定的独立栈，不修改已有资源池。"""
    raw = os.environ.get('TRAINING_GPU_E2E_STATE')
    if not raw:
        pytest.skip('需要独立验收栈 TRAINING_GPU_E2E_STATE')
    path = Path(raw).absolute()
    read_state(path)
    accounts = json.loads((path.parent / 'accounts.json').read_text())
    clients = [ApiClient(network_for(path).panel_url) for _ in range(4)]
    try:
        identities = [client.login(Account.parse(accounts[name]))
            for client, name in zip(clients, ('admin', 'member', 'noperm'))]
        assert len(set(identities)) == 3
        node = json.loads((path.parent / 'node.json').read_text())
        yield PoolActors(*clients, node['uuid'])
    finally:
        for client in clients:
            client.close()


def pool_exists(client: ApiClient, slug: str) -> bool:
    """读取包含禁用项的资源池目录，核对真实最终状态。"""
    result = record(client.request('GET', BASE + '?include_disabled=true').success())
    rows = result['list']
    assert type(rows) is list and result['maxPage'] in {0, 1}
    return any(record(row)['slug'] == slug for row in rows)


def test_admin_can_create_gpu_pool(pool_actors: PoolActors) -> None:
    """管理员创建禁用资源池、重新读取，再精确回收本轮资源。"""
    slug = 'tc-e2e-' + uuid4().hex
    created = False
    try:
        result = record(pool_actors.admin.request('POST', BASE + '/upsert',
            body={'slug': slug, 'name': slug, 'enabled': False,
                'node_uuids': [pool_actors.node_uuid]}).success())
        created = True
        assert result['slug'] == slug and pool_exists(pool_actors.admin, slug)
        capacity = record(pool_actors.admin.request('GET', BASE + '/' + slug + '/capacity').success())
        assert capacity['slug'] == slug and capacity['enabled'] is False
        assert capacity['active_allocations'] == 0
    finally:
        if created:
            pool_actors.admin.request('POST', BASE + '/' + slug + '/delete', body={}).success()
    assert not pool_exists(pool_actors.admin, slug)


@pytest.mark.parametrize('identity', ['member', 'noperm', 'anonymous'])
def test_plain_user_cannot_create_gpu_pool(pool_actors: PoolActors, identity: str) -> None:
    """成员、无权限用户与匿名请求不能创建资源池，也不能遗留资源。"""
    clients = {'member': pool_actors.member, 'noperm': pool_actors.noperm, 'anonymous': pool_actors.anonymous}
    slug = 'tc-e2e-denied-' + uuid4().hex
    clients[identity].request('POST', BASE + '/upsert',
        body={'slug': slug, 'name': slug, 'enabled': False,
            'node_uuids': [pool_actors.node_uuid]}).denied(
            403, 'TOKEN_MISSING' if identity == 'anonymous' else 'PERMISSION_DENIED')
    assert not pool_exists(pool_actors.admin, slug)
