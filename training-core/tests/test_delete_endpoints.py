"""删除接口测试，覆盖审批门控下的级联删除。

每个场景通过 ``approval_gate`` 垫片打桩平台审批服务，使测试能够沿删除服务的
真实调用路径执行完整流程，而无需审批人实际介入。
"""
from __future__ import annotations

import uuid
from decimal import Decimal
from unittest.mock import patch

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def declared_data_gateway(monkeypatch):
    """绑定已声明的 worker 插件数据网关。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。

    Returns:
        None: 不返回夹具产物，仅在测试期间完成绑定。
    """
    F.bind_declared_worker_plugin(monkeypatch)


def _stub_gate(decision):
    """把审批门控的 request_approval 替换为固定裁决。

    Args:
        decision: 审批门控返回的裁决对象。

    Returns:
        patch 上下文对象，用 with 语句包裹待执行的删除调用。
    """
    from backend.services import approval_gate as G
    return patch.object(G, 'request_approval', return_value=decision)


def _decision(status, approval_id='APP-1', reason=''):
    """构造审批门控的裁决结果。

    Args:
        status: 审批状态字符串。
        approval_id: 审批单标识，默认为 'APP-1'。
        reason: 拒绝或降级原因，默认为空字符串。

    Returns:
        DecisionResult: 审批门控的裁决结果对象。
    """
    from backend.services.approval_gate import DecisionResult
    return DecisionResult(status=status, approval_id=approval_id, reason=reason)


@pytest.mark.django_db(transaction=True)
def test_delete_project_pending_approval_returns_approval_id():
    """删除项目遇审批待处理时返回审批单号且保留项目记录。"""
    project = F.make_project(owner_user_id=901)
    from backend.services.project import delete_project
    with _stub_gate(_decision('pending', approval_id='APP-DEL-PROJ')):
        result = delete_project(F.actor(901), str(project.id))
    assert result['deleted'] is False
    assert result['state'] == 'pending_approval'
    assert result['approval_id'] == 'APP-DEL-PROJ'
    Project = F.get_model('Project')
    assert Project.objects.filter(id=project.id).exists()


@pytest.mark.django_db(transaction=True)
def test_delete_project_approved_cascades_and_deletes():
    """项目审批通过后级联删除项目及其下的实验等资源。"""
    project = F.make_project(owner_user_id=902)
    exp = F.make_experiment(project_id=project.id)
    F.make_env_preset_version(project_id=project.id)
    F.make_dataset_version(project_id=project.id)
    from backend.services.project import delete_project
    with _stub_gate(_decision('approved')):
        result = delete_project(F.actor(902), str(project.id))
    assert result['deleted'] is True
    Project = F.get_model('Project')
    Experiment = F.get_model('Experiment')
    assert not Project.objects.filter(id=project.id).exists()
    assert not Experiment.objects.filter(id=exp.id).exists()


@pytest.mark.django_db(transaction=True)
def test_delete_project_denied_reports_approval_rejection():
    """项目审批被拒时回传拒绝原因，重试删除则重新发起审批。"""
    project = F.make_project(owner_user_id=903)
    from backend.services.project import delete_project
    with _stub_gate(_decision('denied', reason='not allowed')):
        result = delete_project(F.actor(903), str(project.id))
    assert result['state'] == 'denied'
    assert result['approval_id'] == 'APP-1'
    assert result['reason'] == 'not allowed'
    assert result['deleted'] is False
    with _stub_gate(_decision('pending', approval_id='APP-2')):
        retried = delete_project(F.actor(903), str(project.id), approval_token='retry-delete:APP-1')
    assert retried['state'] == 'pending_approval'
    assert retried['approval_id'] == 'APP-2'
    Project = F.get_model('Project')
    assert Project.objects.filter(id=project.id).exists()


@pytest.mark.django_db(transaction=True)
def test_delete_project_unavailable_returns_degraded_state():
    """审批服务不可用时删除降级为 pending_approval_unavailable 状态。"""
    project = F.make_project(owner_user_id=904)
    from backend.services.project import delete_project
    with _stub_gate(_decision('unavailable', approval_id='', reason='approval service down')):
        result = delete_project(F.actor(904), str(project.id))
    assert result['deleted'] is False
    assert result['state'] == 'pending_approval_unavailable'
    assert 'down' in (result.get('reason') or '')


@pytest.mark.django_db(transaction=True)
def test_delete_project_blocked_when_active_job_present():
    """项目下存在运行中的训练任务时拒绝删除并抛出冲突异常。"""
    project = F.make_project(owner_user_id=905)
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    TrainingJob = F.get_model('TrainingJob')
    TrainingJob.objects.create(
        id=uuid.uuid4(),
        experiment_id=exp.id,
        project_id=project.id,
        submitted_by_user_id=905,
        state='running',
        gpu_request_json={'count': 1, 'kind': 'gpu'},
        estimated_gpu_hours=Decimal('1'),
        reserved_gpu_hours=Decimal('1'),
        max_runtime_seconds=3600,
        env_preset_version_id=env.id,
        dataset_version_ids_json=[],
        entrypoint='train.py',
        args_json=[],
        env_vars_json={},
        repro_bundle_json={},
        assigned_node_uuids_json=[],
        assigned_gpu_alloc_ids_json=[],
    )
    from backend.services.project import delete_project
    from backend.exceptions import Conflict
    with _stub_gate(_decision('approved')):
        with pytest.raises(Conflict):
            delete_project(F.actor(905), str(project.id))


@pytest.mark.django_db(transaction=True)
def test_delete_project_idor_non_admin_refused():
    """非归属用户删除他人项目时抛出 IDOR 异常。"""
    project = F.make_project(owner_user_id=906)
    from backend.services.project import delete_project
    from backend.exceptions import IDORError
    with pytest.raises(IDORError):
        delete_project(F.actor(700), str(project.id))


@pytest.mark.django_db(transaction=True)
def test_delete_experiment_approved(monkeypatch):
    """实验审批通过后成功删除实验记录。"""
    project = F.make_project(owner_user_id=910)
    exp = F.make_experiment(project_id=project.id)
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    from backend.services.experiment import delete_experiment
    with _stub_gate(_decision('approved')):
        result = delete_experiment(F.actor(910), str(exp.id), data=plugin.ctx.data)
    assert result['deleted'] is True


@pytest.mark.django_db(transaction=True)
def test_delete_experiment_denied_raises(monkeypatch):
    """实验审批被拒时抛出审批拒绝异常。"""
    project = F.make_project(owner_user_id=911)
    exp = F.make_experiment(project_id=project.id)
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    from backend.services.experiment import delete_experiment
    from backend.exceptions import ApprovalRejected
    with _stub_gate(_decision('denied', reason='nope')):
        with pytest.raises(ApprovalRejected):
            delete_experiment(F.actor(911), str(exp.id), data=plugin.ctx.data)


@pytest.mark.django_db(transaction=True)
def test_delete_envpreset_approved_cascades_versions(monkeypatch):
    """环境预设审批通过后连同其全部版本一并级联删除。"""
    project = F.make_project(owner_user_id=920)
    env = F.make_env_preset_version(project_id=project.id)
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    EnvPreset = F.get_model('EnvPreset')
    EnvPresetVersion = F.get_model('EnvPresetVersion')
    preset_id = env.preset_id
    from backend.services.envpreset import delete_env_preset
    with _stub_gate(_decision('approved')):
        result = delete_env_preset(F.actor(920), str(preset_id), data=plugin.ctx.data)
    assert result['deleted'] is True
    assert not EnvPreset.objects.filter(id=preset_id).exists()
    assert not EnvPresetVersion.objects.filter(preset_id=preset_id).exists()


@pytest.mark.django_db(transaction=True)
def test_delete_envpreset_version_unavailable_keeps_record(monkeypatch):
    """审批服务不可用时保留环境预设版本记录并标记降级状态。"""
    project = F.make_project(owner_user_id=921)
    env = F.make_env_preset_version(project_id=project.id)
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    from backend.services.envpreset import delete_env_preset_version
    with _stub_gate(_decision('unavailable')):
        result = delete_env_preset_version(F.actor(921), str(env.id), data=plugin.ctx.data)
    assert result['deleted'] is False
    assert result['state'] == 'pending_approval_unavailable'
    EnvPresetVersion = F.get_model('EnvPresetVersion')
    assert EnvPresetVersion.objects.filter(id=env.id).exists()


@pytest.mark.django_db(transaction=True)
def test_delete_dataset_approved_cascades_versions():
    """数据集审批通过后连同其全部版本一并级联删除。"""
    project = F.make_project(owner_user_id=930)
    dsv = F.make_dataset_version(project_id=project.id)
    Dataset = F.get_model('Dataset')
    DatasetVersion = F.get_model('DatasetVersion')
    dataset_id = dsv.dataset_id
    from backend.services.dataset import delete_dataset
    with _stub_gate(_decision('approved')):
        result = delete_dataset(F.actor(930), str(dataset_id))
    assert result['deleted'] is True
    assert not Dataset.objects.filter(id=dataset_id).exists()
    assert not DatasetVersion.objects.filter(dataset_id=dataset_id).exists()


@pytest.mark.django_db(transaction=True)
def test_delete_dataset_version_pending_approval_state():
    """删除数据集版本遇审批待处理时返回审批单号且保留版本记录。"""
    project = F.make_project(owner_user_id=931)
    dsv = F.make_dataset_version(project_id=project.id)
    from backend.services.dataset import delete_dataset_version
    with _stub_gate(_decision('pending', approval_id='APPR-DV')):
        result = delete_dataset_version(F.actor(931), str(dsv.id))
    assert result['deleted'] is False
    assert result['state'] == 'pending_approval'
    assert result['approval_id'] == 'APPR-DV'
    DatasetVersion = F.get_model('DatasetVersion')
    assert DatasetVersion.objects.filter(id=dsv.id).exists()
