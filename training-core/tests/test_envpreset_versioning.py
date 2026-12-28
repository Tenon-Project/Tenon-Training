"""环境预设版本管理测试，覆盖版本递增、幂等重放与跨项目越权。"""
from __future__ import annotations

import pytest
import uuid
from unittest.mock import patch

pytestmark = pytest.mark.usefixtures("enabled_env_preset_runners")

import training_core_test_factories as F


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
def test_new_version_creates_new_row_and_keeps_prior_intact():
    """新增版本创建独立数据行，原有版本内容保持不变。"""
    F.make_user_pool(user_id=300, total=None)
    project = F.make_project(owner_user_id=300, pool_total='100')

    from backend.services.envpreset import create_env_preset, create_env_preset_version

    v1 = create_env_preset(F.actor(300), project_id=str(project.id), name='preset1', kind='docker', spec_json={'image': 'a'}, idempotency_key=str(uuid.uuid4()))
    create_env_preset_version(F.actor(300), preset_id=v1.preset_id, kind='docker', spec_json={'image': 'b'}, idempotency_key=str(uuid.uuid4()))

    EnvPresetVersion = F.get_model('EnvPresetVersion')
    rows = list(EnvPresetVersion.objects.filter(preset_id=v1.preset_id).order_by('version'))
    assert len(rows) == 2
    assert rows[0].spec_json == {'image': 'a'}
    assert rows[1].spec_json == {'image': 'b'}


@pytest.mark.django_db(transaction=True)
def test_version_numbers_are_monotonic_per_preset():
    """同一预设的版本号单调递增，从 1 开始连续编号。"""
    F.make_user_pool(user_id=301, total=None)
    project = F.make_project(owner_user_id=301, pool_total='100')

    from backend.services.envpreset import create_env_preset, create_env_preset_version

    p1 = create_env_preset(F.actor(301), project_id=str(project.id), name='alpha', kind='docker', spec_json={}, idempotency_key=str(uuid.uuid4()))
    v2 = create_env_preset_version(F.actor(301), preset_id=p1.preset_id, kind='docker', spec_json={}, idempotency_key=str(uuid.uuid4()))
    v3 = create_env_preset_version(F.actor(301), preset_id=p1.preset_id, kind='docker', spec_json={}, idempotency_key=str(uuid.uuid4()))

    assert p1.version == 1
    assert v2.version == 2
    assert v3.version == 3


@pytest.mark.django_db(transaction=True)
def test_env_preset_and_version_replay_are_idempotent(_declared_plugin):
    """相同幂等键重放返回同一记录，且不产生重复的版本事件。"""
    F.make_user_pool(user_id=311, total=None)
    project = F.make_project(owner_user_id=311, pool_total='100')
    from backend.services.envpreset import create_env_preset, create_env_preset_version

    preset_key = 'env-preset-replay'
    first = create_env_preset(
        F.actor(311), project_id=str(project.id), name='replay', kind='docker',
        spec_json={}, idempotency_key=preset_key,
    )
    replay = create_env_preset(
        F.actor(311), project_id=str(project.id), name='replay', kind='docker',
        spec_json={}, idempotency_key=preset_key,
    )
    version_key = 'env-version-replay'
    second = create_env_preset_version(
        F.actor(311), preset_id=first.preset_id, kind='docker', spec_json={},
        idempotency_key=version_key,
    )
    second_replay = create_env_preset_version(
        F.actor(311), preset_id=first.preset_id, kind='docker', spec_json={},
        idempotency_key=version_key,
    )

    assert replay.id == first.id
    assert second_replay.id == second.id
    assert F.get_model('EnvPresetVersion').objects.filter(preset_id=first.preset_id).count() == 2
    assert F.get_model('JobOutboxEvent').objects.filter(
        event_type='training.envpreset.version.created', project_id=project.id,
    ).count() == 2


@pytest.mark.django_db(transaction=True)
def test_delete_env_version_with_historical_job_rolls_back(_declared_plugin):
    """版本仍被历史任务引用时删除失败并回滚，不留下删除事件。"""
    F.make_user_pool(user_id=312, total=None)
    project = F.make_project(owner_user_id=312, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=312)
    from backend.exceptions import Conflict
    from backend.services.approval_gate import DecisionResult
    from backend.services.envpreset import create_env_preset, delete_env_preset_version
    from backend.services.submission import SubmissionService

    version = create_env_preset(
        F.actor(312), project_id=str(project.id), name='in-use', kind='docker',
        spec_json={}, idempotency_key='env-in-use',
    )
    SubmissionService.submit(
        F.actor(312),
        F.make_job_spec(
            project_id=project.id, experiment_id=experiment.id, env_version_id=version.id,
        ),
    )
    with patch(
        'backend.services.approval_gate.request_approval',
        return_value=DecisionResult(status='approved', approval_id='env-delete-approved'),
    ):
        with pytest.raises(Conflict, match='仍被任务引用'):
            delete_env_preset_version(
                F.actor(312), version.id, data=_declared_plugin.ctx.data,
            )
    assert F.get_model('EnvPresetVersion').objects.filter(id=version.id).exists()
    assert not F.get_model('JobOutboxEvent').objects.filter(
        aggregate_id=version.id, event_type='training.envpreset.version.deleted',
    ).exists()


@pytest.mark.django_db(transaction=True)
def test_duplicate_preset_name_rejected():
    """同一项目内重名的环境预设在创建时被拒绝。"""
    F.make_user_pool(user_id=302, total=None)
    project = F.make_project(owner_user_id=302, pool_total='100')

    from backend.exceptions import Conflict
    from backend.services.envpreset import create_env_preset

    create_env_preset(F.actor(302), project_id=str(project.id), name='dup', kind='docker', idempotency_key=str(uuid.uuid4()))
    with pytest.raises(Conflict):
        create_env_preset(F.actor(302), project_id=str(project.id), name='dup', kind='docker', idempotency_key=str(uuid.uuid4()))


@pytest.mark.django_db(transaction=True)
def test_existing_job_keeps_pointing_at_old_version_after_new_version_created(monkeypatch):
    """新版本创建后，已有任务仍指向提交时绑定的旧版本。"""
    F.bind_declared_worker_plugin(monkeypatch)
    F.make_user_pool(user_id=303, total=None)
    project = F.make_project(owner_user_id=303, pool_total='100')
    exp = F.make_experiment(project_id=project.id)

    from backend.services.envpreset import create_env_preset, create_env_preset_version
    from backend.services.submission import SubmissionService

    v1 = create_env_preset(F.actor(303), project_id=str(project.id), name='pp', kind='docker', spec_json={}, idempotency_key=str(uuid.uuid4()))
    spec = F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=v1.id)
    result = SubmissionService.submit(F.actor(303), spec)

    create_env_preset_version(F.actor(303), preset_id=v1.preset_id, kind='docker', spec_json={'image': 'new'}, idempotency_key=str(uuid.uuid4()))

    TrainingJob = F.get_model('TrainingJob')
    job = TrainingJob.objects.get(id=result.job_id)
    assert str(job.env_preset_version_id) == v1.id


@pytest.mark.django_db(transaction=True)
def test_cross_project_user_cannot_create_version():
    """跨项目用户为他人预设创建版本时抛出 IDOR 异常。"""
    F.make_user_pool(user_id=304, total=None)
    F.make_user_pool(user_id=305, total=None)
    project = F.make_project(owner_user_id=304, pool_total='100')

    from backend.exceptions import IDORError
    from backend.services.envpreset import create_env_preset, create_env_preset_version

    v1 = create_env_preset(F.actor(304), project_id=str(project.id), name='shared', kind='docker', spec_json={}, idempotency_key=str(uuid.uuid4()))
    with pytest.raises(IDORError):
        create_env_preset_version(F.actor(305), preset_id=v1.preset_id, kind='docker', spec_json={}, idempotency_key=str(uuid.uuid4()))


@pytest.mark.django_db(transaction=True)
def test_venv_insecure_fallback_requires_project_admin_or_owner():
    """弱隔离回退需项目管理员或所有者，并自动固化审批凭据。"""
    F.make_user_pool(user_id=308, total=None)
    F.make_user_pool(user_id=309, total=None)
    project = F.make_project(owner_user_id=308, pool_total='100')
    F.add_member(project.id, 309, role='developer')

    from backend.exceptions import IDORError
    from backend.services.envpreset import create_env_preset, create_env_preset_version

    insecure_spec = {
        'python_version': '3.11',
        'isolation': {
            'allow_insecure_fallback': True,
        },
    }

    v1 = create_env_preset(
        F.actor(308),
        project_id=str(project.id),
        name='venv-insecure',
        kind='venv',
        spec_json=insecure_spec,
        idempotency_key=str(uuid.uuid4()),
    )
    assert v1.spec_json['isolation']['allow_insecure_fallback'] is True
    # 弱隔离回退必须同时固化审批凭据：Runner 侧 fail-closed 校验要求这两个
    # 字段，缺失时任务会在派发阶段才失败（表现为卡在排队/分配中）。
    assert v1.spec_json['isolation']['fallback_approved_by_user_id'] == 308
    assert v1.spec_json['isolation']['fallback_approval_id'].startswith('env-preset:308:')

    with pytest.raises(IDORError, match='项目管理员|所有者'):
        create_env_preset_version(
            F.actor(309),
            preset_id=v1.preset_id,
            kind='venv',
            spec_json=insecure_spec,
            idempotency_key=str(uuid.uuid4()),
        )


@pytest.mark.django_db(transaction=True)
def test_resolve_version_denies_cross_project():
    """解析版本时跨项目访问被拒绝，抛出 IDOR 异常。"""
    F.make_user_pool(user_id=306, total=None)
    F.make_user_pool(user_id=307, total=None)
    project = F.make_project(owner_user_id=306, pool_total='100')

    from backend.exceptions import IDORError
    from backend.services.envpreset import create_env_preset, resolve_version

    v1 = create_env_preset(F.actor(306), project_id=str(project.id), name='res', kind='docker', spec_json={}, idempotency_key=str(uuid.uuid4()))
    with pytest.raises(IDORError):
        resolve_version(F.actor(307), v1.id)


@pytest.mark.django_db(transaction=True)
def test_resolve_version_for_runner_uses_project_default_image_for_docker():
    """Docker 预设缺少镜像时，Runner 快照使用项目默认镜像。"""
    F.make_user_pool(user_id=310, total=None)
    project = F.make_project(owner_user_id=310, pool_total='100')
    project.default_image = 'registry.local/project/base:cuda'
    project.save(update_fields=['default_image'])

    from backend.services.envpreset import create_env_preset, resolve_version, resolve_version_for_runner

    version = create_env_preset(
        F.actor(310),
        project_id=str(project.id),
        name='docker-default-image',
        kind='docker',
        spec_json={'kind': 'docker'},
        idempotency_key=str(uuid.uuid4()),
    )

    stored = resolve_version(F.actor(310), str(version.id))
    resolved = resolve_version_for_runner(F.actor(310), str(version.id))

    assert 'docker_image' not in stored.spec_json
    assert resolved.spec_json['docker_image'] == 'registry.local/project/base:cuda'
