"""环境预设列表 latest-version 聚合测试（P07 UI/UX 重构）。

覆盖：
1. service list_presets 为每个预设挂载最新版本（多版本 / 单版本 / 无版本）
2. HTTP 列表行包含 kind / latest_version / latest_version_at，且不泄漏跨项目数据
3. 非项目成员无法列出环境预设（IDOR，service 与 HTTP 双层）
"""
from __future__ import annotations

import uuid

import pytest
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.db import connection

pytestmark = pytest.mark.usefixtures("enabled_env_preset_runners")

import training_core_test_factories as F
from training_core_test_security import (
    bootstrap_plain_user,
    bootstrap_super_admin,
    grant_permissions,
    get_with_token,
)


@pytest.fixture(autouse=True)
def _declared_plugin(monkeypatch):
    """绑定已声明的 worker 插件，为服务层提供数据网关上下文。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。

    Returns:
        已绑定 SDK 上下文的插件对象。
    """
    return F.bind_declared_worker_plugin(monkeypatch)


@pytest.mark.django_db(transaction=True)
def test_version_http_waits_for_approval_before_writing(monkeypatch):
    """创建版本按审批状态决定落库时机：待审/降级返 202，通过返 201 并写库。"""
    from backend.services import envpreset
    from src.plugin_sdk.services import business_approval

    user, token = bootstrap_super_admin(username='preset-approval-http')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    initial = envpreset.create_env_preset(
        F.actor(user.id), project_id=str(project.id), name='approval', kind='docker',
        spec_json={'image': 'r:1'}, idempotency_key='initial',
    )
    versions = F.get_model('EnvPresetVersion').objects.filter(preset_id=initial.preset_id)
    client = Client()
    for status, expected in [('pending', 202), ('unavailable', 202), ('approved', 201), ('approved', 201)]:
        monkeypatch.setattr(business_approval, 'request',
                            lambda intent: business_approval.BusinessApprovalDecision(status=status, approval_id='approval'))
        response = client.post(
            f'/api/plugins/training-core/env-presets/{initial.preset_id}/versions/create',
            {'kind': 'docker', 'spec_json': {'image': 'r:2'}}, content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {token}', HTTP_IDEMPOTENCY_KEY='publish-v2',
        )
        assert response.status_code == expected, response.content
        body = response.json()['data']
        if expected == 202:
            assert body['state'] == ('pending_approval' if status == 'pending' else 'pending_approval_unavailable')
            assert versions.count() == 1
        else:
            assert body['version'] == 2
            assert versions.count() == 2


@pytest.mark.django_db(transaction=True)
def test_list_presets_attaches_latest_version_per_preset():
    """列表为每个预设挂载最新版本，多版本取最高号、单版本取首版。"""
    F.make_user_pool(user_id=501, total=None)
    project = F.make_project(owner_user_id=501, pool_total='100')

    from backend.services import envpreset as ep

    multi = ep.create_env_preset(
        F.actor(501), project_id=str(project.id), name='multi', kind='docker',
        spec_json={'image': 'a:1'}, idempotency_key='p07-multi',
    )
    ep.create_env_preset_version(
        F.actor(501), preset_id=multi.preset_id, kind='docker',
        spec_json={'image': 'a:2'}, idempotency_key='p07-multi-v2',
    )
    ep.create_env_preset(
        F.actor(501), project_id=str(project.id), name='single', kind='docker',
        spec_json={'image': 's:1'}, idempotency_key='p07-single',
    )

    page = ep.list_presets(F.actor(501), str(project.id))
    assert {row.name for row in page.records} == {'multi', 'single'}

    multi_latest = page.latest_versions[multi.preset_id]
    assert multi_latest.version == 2
    assert multi_latest.kind == 'docker'
    assert multi_latest.spec_json == {'image': 'a:2'}

    single_preset_id = next(
        row.id for row in page.records if row.name == 'single'
    )
    single_latest = page.latest_versions[single_preset_id]
    assert single_latest.version == 1
    assert single_latest.spec_json == {'image': 's:1'}


@pytest.mark.django_db(transaction=True)
def test_latest_versions_for_presets_uses_two_batch_queries():
    """回归 F-15：最新版本读取不应随环境预设行数线性增长。"""
    F.make_user_pool(user_id=504, total=None)
    project = F.make_project(owner_user_id=504, pool_total='100')

    from backend import _get_plugin
    from backend.repositories.env_presets import EnvPresetRepository
    from backend.services import envpreset as ep

    created = []
    for index in range(3):
        preset = ep.create_env_preset(
            F.actor(504), project_id=str(project.id), name=f'batch-{index}',
            kind='docker', spec_json={'image': f'b:{index}'},
            idempotency_key=f'p07-batch-{index}',
        )
        ep.create_env_preset_version(
            F.actor(504), preset_id=preset.preset_id, kind='docker',
            spec_json={'image': f'b:{index}-2'},
            idempotency_key=f'p07-batch-{index}-v2',
        )
        created.append(preset.preset_id)

    repository = EnvPresetRepository(_get_plugin().ctx.data)
    with CaptureQueriesContext(connection) as captured:
        latest = repository.latest_versions_for_presets(created)

    assert {record.version for record in latest.values()} == {2}
    # 一个分组 max 聚合；SDK 的批量版本读取会执行 count + select 两条。
    assert len(captured) == 3


@pytest.mark.django_db(transaction=True)
def test_env_preset_list_rows_expose_latest_version_fields_and_project_scope():
    """HTTP 列表行暴露最新版本字段，且不泄漏其他项目的预设。"""
    user, token = bootstrap_super_admin(username='sb-p07-env-latest')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    other_project = F.make_project(owner_user_id=user.id, pool_total='100')

    from backend.services import envpreset as ep

    multi = ep.create_env_preset(
        F.actor(user.id), project_id=str(project.id), name='row-multi', kind='docker',
        spec_json={'image': 'r:1'}, idempotency_key='p07-http-multi',
    )
    ep.create_env_preset_version(
        F.actor(user.id), preset_id=multi.preset_id, kind='docker',
        spec_json={'image': 'r:2'}, idempotency_key='p07-http-multi-v2',
    )
    EnvPreset = F.get_model('EnvPreset')
    EnvPreset.objects.create(
        id=uuid.uuid4(), project_id=project.id, name='row-bare', archived=False,
    )
    EnvPreset.objects.create(
        id=uuid.uuid4(), project_id=other_project.id, name='other-project', archived=False,
    )

    client = Client()
    resp = get_with_token(
        client,
        f'/api/plugins/training-core/projects/{project.id}/env-presets?pageSize=50',
        token=token,
    )
    assert resp.status_code == 200, resp.content
    assert resp.json()['data']['project_name'] == project.name
    rows = {row['name']: row for row in resp.json()['data']['list']}
    assert set(rows) == {'row-multi', 'row-bare'}

    multi_row = rows['row-multi']
    assert multi_row['kind'] == 'docker'
    assert multi_row['latest_version'] == 2
    assert multi_row['latest_version_at']

    bare_row = rows['row-bare']
    assert bare_row['kind'] is None
    assert bare_row['latest_version'] is None
    assert bare_row['latest_version_at'] is None


@pytest.mark.django_db(transaction=True)
def test_list_presets_denies_non_member():
    """服务层拒绝非项目成员列出环境预设（IDOR）。"""
    F.make_user_pool(user_id=502, total=None)
    F.make_user_pool(user_id=503, total=None)
    project = F.make_project(owner_user_id=502, pool_total='100')

    from backend.exceptions import IDORError
    from backend.services import envpreset as ep

    ep.create_env_preset(
        F.actor(502), project_id=str(project.id), name='guarded', kind='docker',
        spec_json={'image': 'g:1'}, idempotency_key='p07-guarded',
    )
    with pytest.raises(IDORError):
        ep.list_presets(F.actor(503), str(project.id))


@pytest.mark.django_db(transaction=True)
def test_env_preset_list_http_denies_non_member_even_with_plugin_permission():
    """仅有插件权限但非项目成员的用户访问列表返回 403。"""
    owner, _ = bootstrap_super_admin(username='sb-p07-env-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')

    from backend.services import envpreset as ep

    ep.create_env_preset(
        F.actor(owner.id), project_id=str(project.id), name='owned', kind='docker',
        spec_json={'image': 'o:1'}, idempotency_key='p07-owned',
    )

    outsider, outsider_token = bootstrap_plain_user('sb-p07-env-outsider')
    grant_permissions(outsider, ('plugin.training-core.env.read',))

    client = Client()
    resp = get_with_token(
        client,
        f'/api/plugins/training-core/projects/{project.id}/env-presets',
        token=outsider_token,
    )
    assert resp.status_code == 403, resp.content


def _create_job(*, project, experiment_id, env_version_id, user_id: int, state='queued', job_id=None):
    """创建引用指定环境预设版本的训练任务。

    Args:
        project: 所属项目模型实例。
        experiment_id: 所属实验标识。
        env_version_id: 引用的环境预设版本标识。
        user_id: 提交人用户标识。
        state: 任务状态，默认 queued。
        job_id: 指定任务主键，缺省时自动生成。

    Returns:
        TrainingJob: 新建的训练任务模型实例。
    """
    TrainingJob = F.get_model('TrainingJob')
    return TrainingJob.objects.create(
        id=job_id or uuid.uuid4(),
        experiment_id=experiment_id,
        project_id=project.id,
        submitted_by_user_id=user_id,
        state=state,
        env_preset_version_id=env_version_id,
        gpu_request_json={'count': 1, 'kind': 'gpu'},
        entrypoint='train.py',
        idempotency_key=f'p07-jobcount-{uuid.uuid4().hex}',
    )


@pytest.mark.django_db(transaction=True)
def test_list_presets_aggregates_job_reference_counts():
    """按预设聚合任务引用数，映射只含被引用过的预设。"""
    F.make_user_pool(user_id=505, total=None)
    project = F.make_project(owner_user_id=505, pool_total='100')
    experiment = F.make_experiment(project_id=project.id)

    from backend.services import envpreset as ep

    docker = ep.create_env_preset(
        F.actor(505), project_id=str(project.id), name='jc-docker', kind='docker',
        spec_json={'docker_image': 'pytorch:2.4', 'runtime': 'cuda12.4'},
        idempotency_key='p07-jc-docker',
    )
    docker_v2 = ep.create_env_preset_version(
        F.actor(505), preset_id=docker.preset_id, kind='docker',
        spec_json={'docker_image': 'pytorch:2.4.1', 'runtime': 'cuda12.4'},
        idempotency_key='p07-jc-docker-v2',
    )
    venv = ep.create_env_preset(
        F.actor(505), project_id=str(project.id), name='jc-venv', kind='venv',
        spec_json={'python_version': '3.11', 'cuda_version': '12.1'},
        idempotency_key='p07-jc-venv',
    )
    bare = ep.create_env_preset(
        F.actor(505), project_id=str(project.id), name='jc-bare', kind='docker',
        spec_json={'docker_image': 'bare:1'}, idempotency_key='p07-jc-bare',
    )

    # docker 预设：3 个任务引用 v1 + 2 个任务引用 v2 => 5
    _create_job(project=project, experiment_id=experiment.id, env_version_id=docker.id, user_id=505)
    _create_job(project=project, experiment_id=experiment.id, env_version_id=docker.id, user_id=505, state='completed')
    _create_job(project=project, experiment_id=experiment.id, env_version_id=docker.id, user_id=505, state='failed')
    _create_job(project=project, experiment_id=experiment.id, env_version_id=docker_v2.id, user_id=505)
    _create_job(project=project, experiment_id=experiment.id, env_version_id=docker_v2.id, user_id=505)
    # venv 预设：1 个任务引用
    _create_job(project=project, experiment_id=experiment.id, env_version_id=venv.id, user_id=505)
    page = ep.list_presets(F.actor(505), str(project.id))
    assert page.job_counts is not None
    # 稀疏映射：仅包含至少被一个任务引用的预设；未引用预设在 API 层落 0
    assert set(page.job_counts) == {docker.preset_id, venv.preset_id}
    assert page.job_counts[docker.preset_id] == 5
    assert page.job_counts[venv.preset_id] == 1
    assert page.job_counts.get(bare.preset_id, 0) == 0


@pytest.mark.django_db(transaction=True)
def test_env_preset_list_rows_expose_spec_display_and_job_count_fields():
    """列表行按最新版本解析展示字段，未知 spec 键一律解析为空。"""
    user, token = bootstrap_super_admin(username='sb-p07-env-display')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id)

    from backend.services import envpreset as ep

    docker = ep.create_env_preset(
        F.actor(user.id), project_id=str(project.id), name='api-docker', kind='docker',
        spec_json={'docker_image': 'pytorch/pytorch:2.4.0-cuda12.4-runtime',
                   'runtime': 'cuda12.4'},
        idempotency_key='p07-api-docker',
    )
    ep.create_env_preset_version(
        F.actor(user.id), preset_id=docker.preset_id, kind='docker',
        spec_json={'docker_image': 'pytorch/pytorch:2.4.1-cuda12.4-runtime',
                   'runtime': 'cuda12.4', 'framework': 'PyTorch',
                   'image_source_type': 'docker_build', 'image_name': 'pytorch/pytorch',
                   'image_tag': '2.4.1-cuda12.4-runtime',
                   'description': 'GPU 训练基础镜像',
                   'environment_variable_names': ['HF_HOME', 'TORCH_HOME']},
        idempotency_key='p07-api-docker-v2',
    )
    venv = ep.create_env_preset(
        F.actor(user.id), project_id=str(project.id), name='api-venv', kind='venv',
        spec_json={'python_version': '3.11', 'cuda_version': '12.1', 'framework': 'Python'},
        idempotency_key='p07-api-venv',
    )
    ep.create_env_preset(
        F.actor(user.id), project_id=str(project.id), name='api-unknown-spec',
        kind='venv', spec_json={'unknown_key': 'x'},
        idempotency_key='p07-api-unknown',
    )
    EnvPreset = F.get_model('EnvPreset')
    EnvPreset.objects.create(
        id=uuid.uuid4(), project_id=project.id, name='api-bare', archived=False,
    )

    _create_job(project=project, experiment_id=experiment.id, env_version_id=docker.id, user_id=user.id)
    _create_job(project=project, experiment_id=experiment.id, env_version_id=docker.id, user_id=user.id)
    _create_job(project=project, experiment_id=experiment.id, env_version_id=venv.id, user_id=user.id)

    client = Client()
    resp = get_with_token(
        client,
        f'/api/plugins/training-core/projects/{project.id}/env-presets?pageSize=50',
        token=token,
    )
    assert resp.status_code == 200, resp.content
    rows = {row['name']: row for row in resp.json()['data']['list']}
    assert set(rows) == {'api-docker', 'api-venv', 'api-unknown-spec', 'api-bare'}

    docker_row = rows['api-docker']
    # 展示字段取自最新版本 v2 的 spec
    assert docker_row['latest_version'] == 2
    assert docker_row['latest_cuda_version'] == 'cuda12.4'
    assert docker_row['latest_python_version'] is None
    assert docker_row['latest_docker_image'] == 'pytorch/pytorch:2.4.1-cuda12.4-runtime'
    assert docker_row['latest_framework'] == 'PyTorch'
    assert docker_row['latest_image_source_type'] == 'docker_build'
    assert docker_row['latest_image_name'] == 'pytorch/pytorch'
    assert docker_row['latest_image_tag'] == '2.4.1-cuda12.4-runtime'
    assert docker_row['latest_description'] == 'GPU 训练基础镜像'
    assert docker_row['latest_environment_variable_names'] == ['HF_HOME', 'TORCH_HOME']
    assert docker_row['version_count'] == 2
    assert docker_row['job_count'] == 2

    venv_row = rows['api-venv']
    assert venv_row['latest_cuda_version'] == '12.1'
    assert venv_row['latest_python_version'] == '3.11'
    assert venv_row['latest_framework'] == 'Python'
    assert venv_row['latest_docker_image'] is None
    assert venv_row['job_count'] == 1

    unknown_row = rows['api-unknown-spec']
    # 未知 spec 键一律解析为 None，不得猜测
    assert unknown_row['latest_cuda_version'] is None
    assert unknown_row['latest_python_version'] is None
    assert unknown_row['latest_docker_image'] is None
    assert unknown_row['job_count'] == 0

    bare_row = rows['api-bare']
    assert bare_row['job_count'] == 0
    assert bare_row['latest_cuda_version'] is None
    assert bare_row['latest_python_version'] is None
    assert bare_row['latest_docker_image'] is None


@pytest.mark.django_db(transaction=True)
def test_env_preset_framework_filter_uses_latest_version_snapshot_and_rejects_unknown_query_fields():
    """框架筛选基于最新版本快照，未知查询字段返回 400。"""
    user, token = bootstrap_super_admin(username='sb-p07-env-framework-filter')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')

    from backend.services import envpreset as ep

    preset = ep.create_env_preset(
        F.actor(user.id), project_id=str(project.id), name='latest-framework', kind='venv',
        spec_json={'framework': 'PyTorch', 'python_version': '3.11'},
        idempotency_key='p07-framework-filter-v1',
    )
    ep.create_env_preset_version(
        F.actor(user.id), preset_id=preset.preset_id, kind='venv',
        spec_json={'framework': 'TensorFlow', 'python_version': '3.11'},
        idempotency_key='p07-framework-filter-v2',
    )
    ep.create_env_preset(
        F.actor(user.id), project_id=str(project.id), name='pytorch-current', kind='venv',
        spec_json={'framework': 'PyTorch', 'python_version': '3.12'},
        idempotency_key='p07-framework-filter-current',
    )

    client = Client()
    response = get_with_token(
        client,
        f'/api/plugins/training-core/projects/{project.id}/env-presets?framework=PyTorch&pageSize=50',
        token=token,
    )
    assert response.status_code == 200, response.content
    assert [row['name'] for row in response.json()['data']['list']] == ['pytorch-current']

    empty = get_with_token(
        client,
        f'/api/plugins/training-core/projects/{project.id}/env-presets?framework=JAX&pageSize=50',
        token=token,
    )
    assert empty.status_code == 200
    assert empty.json()['data']['list'] == []

    unknown = get_with_token(
        client,
        f'/api/plugins/training-core/projects/{project.id}/env-presets?unexpected=true',
        token=token,
    )
    assert unknown.status_code == 400


@pytest.mark.django_db(transaction=True)
def test_env_preset_metadata_validation_rejects_invalid_names_and_sources():
    """非法环境变量名与非法镜像来源类型在创建时被校验拒绝。"""
    F.make_user_pool(user_id=507, total=None)
    project = F.make_project(owner_user_id=507, pool_total='100')

    from backend.exceptions import ValidationError
    from backend.services import envpreset as ep

    with pytest.raises(ValidationError):
        ep.create_env_preset(
            F.actor(507), project_id=str(project.id), name='bad-env-name', kind='venv',
            spec_json={'environment_variable_names': ['HF_HOME', 'not-valid-name']},
            idempotency_key='p07-invalid-env-name',
        )
    with pytest.raises(ValidationError):
        ep.create_env_preset(
            F.actor(507), project_id=str(project.id), name='bad-source', kind='docker',
            spec_json={'image_source_type': 'free_text'},
            idempotency_key='p07-invalid-image-source',
        )
