"""外部 HTTP 验收身份与专属项目，不访问运行服务的ORM。"""
from __future__ import annotations

import json
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from .live_http import Account, ApiClient, record

CORE = '/api/plugins/training-core'


@dataclass(frozen=True)
class LiveActors:
    """真实登录后的验收身份与固定API目标。"""
    admin: ApiClient
    reviewer: ApiClient
    member: ApiClient
    noperm: ApiClient
    anonymous: ApiClient
    admin_id: int
    member_id: int


@dataclass(frozen=True)
class OwnedProject:
    """只允许清理本轮创建并核对过的项目。"""
    id: str
    slug: str
    name: str


def project_record(value: object) -> dict[str, object]:
    """校验公开项目身份与核心字段。"""
    data = record(value)
    identity = data.get('id')
    if type(identity) is not str or str(UUID(identity)) != identity:
        raise AssertionError('Project ID is invalid')
    if type(data.get('name')) is not str or type(data.get('slug')) is not str:
        raise AssertionError('Project metadata is invalid')
    return data


def delete_owned_project(actors: LiveActors, project: OwnedProject) -> None:
    """沿真实审批链删除本轮项目，不绕过确认或扩大资源范围。"""
    path = f'{CORE}/projects/{project.id}'
    current = actors.admin.request('GET', path)
    if current.http == 404:
        current.denied(404, 'training.not_found')
        return
    before = project_record(current.success())
    if before['slug'] != project.slug or before.get('owner_user_id') != actors.admin_id or not project.slug.startswith('tc-e2e-'):
        raise AssertionError('Refusing to delete a project outside this test run')
    reply = actors.admin.request('POST', path + '/delete', body={})
    if reply.http == 202:
        pending = record(reply.success(202))
        if pending.get('state') != 'pending_approval' or pending.get('deleted') is not False:
            raise AssertionError('Project deletion approval is unavailable')
        approval_id = pending.get('approval_id')
        if type(approval_id) is not str or str(UUID(approval_id)) != approval_id:
            raise AssertionError('Deletion approval ID is invalid')
        approval_path = f'/api/approval/requests/{approval_id}'
        detail = actors.reviewer.request('GET', approval_path)
        if detail.http != 200:
            raise AssertionError('Deletion approval detail is unavailable')
        approval = record(detail.envelope.get('data'))
        if ((approval.get('subject_type'), approval.get('subject_id'), approval.get('requester_id'))
            != ('training.delete.project', project.id, actors.admin_id)):
            raise AssertionError('Deletion approval scope differs')
        decision = actors.reviewer.request('POST', approval_path + '/approve', body={'note': '清理本轮功能验收项目'})
        if decision.http != 200:
            raise AssertionError('Deletion approval failed')
        confirmed = actors.reviewer.request('GET', approval_path)
        if confirmed.http != 200 or record(confirmed.envelope.get('data')).get('status') != 'approved':
            raise AssertionError('Deletion approval was not recorded')
        reply = actors.admin.request('POST', path + '/delete', body={})
    deleted = record(reply.success())
    if deleted.get('deleted') is not True or deleted.get('project_id') != project.id:
        raise AssertionError('Project deletion did not complete')
    actors.admin.request('GET', path).denied(404, 'training.not_found')


@pytest.fixture(scope='session')
def live_actors() -> Iterator[LiveActors]:
    """从私有账户文件登录，缺失显式目标时不执行外部写入。"""
    base = os.environ.get('E2E_BASE_URL', '')
    if not base:
        pytest.skip('E2E_BASE_URL is required for external HTTP acceptance')
    path = Path(os.environ.get('TRAINING_E2E_ACCOUNTS_FILE', ''))
    if not path.is_file() or path.stat().st_mode & 0o077:
        pytest.fail('TRAINING_E2E_ACCOUNTS_FILE must name a private credential file')
    accounts = record(json.loads(path.read_text(encoding='utf-8')))
    identities = [Account.parse(accounts.get(key)) for key in ('apiadmin', 'admin', 'member', 'noperm')]
    clients = [ApiClient(base) for _ in range(5)]
    try:
        user_ids = [client.login(account) for client, account in zip(clients, identities)]
        if len(set(user_ids)) != 4:
            pytest.fail('E2E administrator, reviewer and users must be distinct')
        yield LiveActors(*clients, user_ids[0], user_ids[2])
    finally:
        for client in clients:
            client.close()


@pytest.fixture
def owned_project(live_actors: LiveActors) -> Iterator[OwnedProject]:
    """用真实API创建随机专属项目，并沿审批链回收。"""
    slug = 'tc-e2e-' + uuid4().hex
    created = project_record(live_actors.admin.request('POST', CORE + '/projects/create', body={
        'name': slug, 'slug': slug, 'description': '训练功能验收', 'pool_total_gpu_hours': '0'},
        headers={'Idempotency-Key': slug}).success(201))
    project = OwnedProject(str(created['id']), slug, slug)
    try:
        yield project
    finally:
        delete_owned_project(live_actors, project)
