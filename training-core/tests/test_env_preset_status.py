"""环境预设运行时状态解析与状态筛选测试。"""
from __future__ import annotations

import uuid

import pytest
from django.test import Client

pytestmark = pytest.mark.usefixtures("enabled_env_preset_runners")

import training_core_test_factories as F
from training_core_test_security import (
    bootstrap_super_admin,
    get_with_token,
)


@pytest.fixture
def _declared_plugin(monkeypatch):
    """绑定已声明的 worker 插件，为服务层提供数据网关上下文。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。

    Returns:
        已绑定 SDK 上下文的插件对象。
    """
    return F.bind_declared_worker_plugin(monkeypatch)


def _make_wheelhouse(*, project_id, env, status: str) -> None:
    """为指定环境预设版本创建一条 wheelhouse 构建记录。

    Args:
        project_id: 所属项目标识。
        env: 环境预设版本模型实例。
        status: 构建状态字符串。

    Returns:
        None: 只写库，不返回结果。
    """
    EnvWheelhouseBuild = F.get_model('EnvWheelhouseBuild')
    EnvWheelhouseBuild.objects.create(
        id=uuid.uuid4(),
        env_preset_version_id=env.id,
        preset_id=env.preset_id,
        project_id=project_id,
        status=status,
        cache_key=f'cache-{uuid.uuid4().hex}',
        python_version='3.11',
        platform='linux',
        architecture='x86_64',
        cuda_version='',
        requirements_object_key=f'env-requirements/{env.id}/req.txt',
        requirements_sha256='a' * 64,
        created_by_id=1,
    )


def _venv_spec() -> dict[str, str]:
    """构造一份标准的 venv 环境预设规格。

    Returns:
        dict[str, str]: 含 Python 版本、平台、架构与依赖文本的规格字典。
    """
    return {
        'python_version': '3.11',
        'platform': 'linux',
        'architecture': 'x86_64',
        'requirements_text': 'torch==2.4\n',
    }


@pytest.mark.django_db(transaction=True)
def test_env_preset_list_reports_real_runtime_status_per_latest_version(_declared_plugin):
    """列表按各预设最新版本解析真实运行时状态，覆盖可用/构建中/失败/未构建。"""
    user, token = bootstrap_super_admin(username='sb-env-status-http')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')

    from backend.services import envpreset as ep

    docker = ep.create_env_preset(
        F.actor(user.id), project_id=str(project.id), name='status-docker',
        kind='docker', spec_json={'image': 'r:1'},
        idempotency_key='status-docker',
    )
    ready = ep.create_env_preset(
        F.actor(user.id), project_id=str(project.id), name='status-me',
        kind='venv', spec_json=_venv_spec(),
        idempotency_key='status-ready',
    )
    _make_wheelhouse(project_id=project.id, env=ready, status='ready')
    building = ep.create_env_preset(
        F.actor(user.id), project_id=str(project.id), name='status-building',
        kind='venv', spec_json=_venv_spec(),
        idempotency_key='status-building',
    )
    _make_wheelhouse(project_id=project.id, env=building, status='building')
    failed = ep.create_env_preset(
        F.actor(user.id), project_id=str(project.id), name='status-failed',
        kind='venv', spec_json=_venv_spec(),
        idempotency_key='status-failed',
    )
    _make_wheelhouse(project_id=project.id, env=failed, status='failed')
    unbuilt = ep.create_env_preset(
        F.actor(user.id), project_id=str(project.id), name='status-unbuilt',
        kind='venv', spec_json=_venv_spec(),
        idempotency_key='status-unbuilt',
    )

    client = Client()
    resp = get_with_token(
        client,
        f'/api/plugins/training-core/projects/{project.id}/env-presets?pageSize=50',
        token=token,
    )
    assert resp.status_code == 200, resp.content
    rows = {row['name']: row for row in resp.json()['data']['list']}
    assert rows['status-docker']['status'] == 'available'
    assert rows['status-me']['status'] == 'available'
    assert rows['status-building']['status'] == 'building'
    assert rows['status-failed']['status'] == 'failed'
    assert rows['status-unbuilt']['status'] == 'not_built'
    assert docker.preset_id and building.preset_id and failed.preset_id and unbuilt.preset_id


@pytest.mark.django_db(transaction=True)
def test_env_preset_list_filters_by_runtime_status(_declared_plugin):
    """按运行时状态筛选时只返回命中项，归档预设走独立的 archived 分支。"""
    user, token = bootstrap_super_admin(username='sb-env-status-filter')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')

    from backend.services import envpreset as ep

    ep.create_env_preset(
        F.actor(user.id), project_id=str(project.id), name='filter-docker',
        kind='docker', spec_json={'image': 'r:1'},
        idempotency_key='filter-docker',
    )
    failed = ep.create_env_preset(
        F.actor(user.id), project_id=str(project.id), name='filter-failed',
        kind='venv', spec_json=_venv_spec(),
        idempotency_key='filter-failed',
    )
    _make_wheelhouse(project_id=project.id, env=failed, status='failed')
    ep.create_env_preset(
        F.actor(user.id), project_id=str(project.id), name='filter-unbuilt',
        kind='venv', spec_json=_venv_spec(),
        idempotency_key='filter-unbuilt',
    )
    EnvPreset = F.get_model('EnvPreset')
    EnvPreset.objects.create(
        id=uuid.uuid4(), project_id=project.id, name='filter-archived', archived=True,
    )

    client = Client()
    base = f'/api/plugins/training-core/projects/{project.id}/env-presets'

    failed_resp = get_with_token(client, f'{base}?status=failed&pageSize=50', token=token)
    assert failed_resp.status_code == 200, failed_resp.content
    assert [row['name'] for row in failed_resp.json()['data']['list']] == ['filter-failed']

    unbuilt_resp = get_with_token(client, f'{base}?status=not_built&pageSize=50', token=token)
    assert unbuilt_resp.status_code == 200, unbuilt_resp.content
    assert [row['name'] for row in unbuilt_resp.json()['data']['list']] == ['filter-unbuilt']

    archived_resp = get_with_token(client, f'{base}?status=archived&pageSize=50', token=token)
    assert archived_resp.status_code == 200, archived_resp.content
    assert [row['name'] for row in archived_resp.json()['data']['list']] == ['filter-archived']

    available_resp = get_with_token(client, f'{base}?status=available&pageSize=50', token=token)
    assert available_resp.status_code == 200, available_resp.content
    assert [row['name'] for row in available_resp.json()['data']['list']] == ['filter-docker']


@pytest.mark.django_db(transaction=True)
def test_other_versions_keep_distinct_status_through_build_cycle(_declared_plugin):
    user, token = bootstrap_super_admin(username='sb-env-status-multi')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    from backend.services import envpreset as ep
    first = ep.create_env_preset(
        F.actor(user.id), project_id=str(project.id), name='multi',
        kind='venv', spec_json=_venv_spec(), idempotency_key='multi',
    )
    _make_wheelhouse(project_id=project.id, env=first, status='ready')
    second = ep.create_env_preset_version(
        F.actor(user.id), preset_id=first.preset_id, kind='venv',
        spec_json=_venv_spec(), idempotency_key='multi-v2',
    )
    _make_wheelhouse(project_id=project.id, env=second, status='pending')
    model = F.get_model('EnvWheelhouseBuild')
    def read():
        result = get_with_token(Client(), f'/api/plugins/training-core/projects/{project.id}/env-presets', token=token)
        assert result.status_code == 200, result.content
        return result.json()['data']['list'][0]
    row = read()
    assert row['latest_version'] == 2 and row['status'] == 'building'
    assert row['other_version_status_counts'] == {'available': 1}
    for latest in ('failed', 'ready'):
        model.objects.filter(env_preset_version_id=second.id).update(status=latest)
        row = read()
        assert row['status'] == ('available' if latest == 'ready' else latest)
        assert row['other_version_status_counts'] == {'available': 1}
    model.objects.filter(env_preset_version_id=first.id).update(status='building')
    row = read()
    assert row['status'] == 'available'
    assert row['other_version_status_counts'] == {'building': 1}


def test_resolve_env_preset_status_priority_and_archival():
    """状态解析的优先级：归档最高，其次按类型与构建状态推导。"""
    from backend.env_preset_status import resolve_env_preset_status

    spec = _venv_spec()
    assert resolve_env_preset_status(
        archived=True, kind='venv', spec_json=spec, wheelhouse_status='ready',
    ) == 'archived'
    assert resolve_env_preset_status(
        archived=False, kind='docker', spec_json={'docker_image': 'r:1'}, wheelhouse_status=None,
    ) == 'available'
    assert resolve_env_preset_status(
        archived=False, kind='venv', spec_json=spec, wheelhouse_status='ready',
    ) == 'available'
    assert resolve_env_preset_status(
        archived=False, kind='venv', spec_json=spec, wheelhouse_status='building',
    ) == 'building'
    assert resolve_env_preset_status(
        archived=False, kind='venv', spec_json=spec, wheelhouse_status='pending',
    ) == 'building'
    assert resolve_env_preset_status(
        archived=False, kind='venv', spec_json=spec, wheelhouse_status='failed',
    ) == 'failed'
    assert resolve_env_preset_status(
        archived=False, kind='venv', spec_json=spec, wheelhouse_status=None,
    ) == 'not_built'
    assert resolve_env_preset_status(
        archived=False, kind=None, spec_json=None, wheelhouse_status=None,
    ) == 'available'
