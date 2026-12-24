"""Delete-endpoint tests covering approval-gated cascading deletes.

Each scenario stubs the platform approval service via the ``approval_gate``
shim so the test exercises the real service path through the delete service
without needing reviewers to act.
"""
from __future__ import annotations

import uuid
from decimal import Decimal
from unittest.mock import patch

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def declared_data_gateway(monkeypatch):
    F.bind_declared_worker_plugin(monkeypatch)


def _stub_gate(decision):
    from backend.services import approval_gate as G
    return patch.object(G, 'request_approval', return_value=decision)


def _decision(status, approval_id='APP-1', reason=''):
    from backend.services.approval_gate import DecisionResult
    return DecisionResult(status=status, approval_id=approval_id, reason=reason)


@pytest.mark.django_db(transaction=True)
def test_delete_project_pending_approval_returns_approval_id():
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
    project = F.make_project(owner_user_id=904)
    from backend.services.project import delete_project
    with _stub_gate(_decision('unavailable', approval_id='', reason='approval service down')):
        result = delete_project(F.actor(904), str(project.id))
    assert result['deleted'] is False
    assert result['state'] == 'pending_approval_unavailable'
    assert 'down' in (result.get('reason') or '')


@pytest.mark.django_db(transaction=True)
def test_delete_project_blocked_when_active_job_present():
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
    project = F.make_project(owner_user_id=906)
    from backend.services.project import delete_project
    from backend.exceptions import IDORError
    with pytest.raises(IDORError):
        delete_project(F.actor(700), str(project.id))


@pytest.mark.django_db(transaction=True)
def test_delete_experiment_approved(monkeypatch):
    project = F.make_project(owner_user_id=910)
    exp = F.make_experiment(project_id=project.id)
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    from backend.services.experiment import delete_experiment
    with _stub_gate(_decision('approved')):
        result = delete_experiment(F.actor(910), str(exp.id), data=plugin.ctx.data)
    assert result['deleted'] is True


@pytest.mark.django_db(transaction=True)
def test_delete_experiment_denied_raises(monkeypatch):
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
