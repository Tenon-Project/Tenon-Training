"""HPO 启动前置校验：创建者必须先成为项目成员。"""

import uuid

import pytest
import training_core_test_factories as F

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]


def test_start_requires_creator_membership_before_approval_and_running(monkeypatch: pytest.MonkeyPatch) -> None:
    """非项目成员启动研究时不触发审批也不产生 trial，成为成员后方可启动。"""
    F.bind_declared_worker_plugin(monkeypatch)
    from backend.services import hpo
    from backend.exceptions import IDORError
    project = F.make_project(owner_user_id=2002, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=2002)
    environment = F.make_env_preset_version(project_id=project.id)
    snapshot = F.get_model('CodeSnapshot').objects.create(id=uuid.uuid4(), project_id=project.id, created_by_id=2001, source_kind='git', status='ready')
    actor = F.actor(2001, is_superuser=True)
    created = hpo.create_study(actor, str(project.id), experiment_id=str(experiment.id), name='executor-membership', search_space={'lr': {'type': 'const', 'val': 0.01}}, job_template={'entrypoint': 'train.py', 'env_preset_version_id': str(environment.id), 'code_snapshot_id': str(snapshot.id)})
    calls: list[str] = []
    monkeypatch.setattr(hpo, '_request_study_start_approval', lambda *args: calls.append('approval') or (True, ''))
    row = F.get_model('HpoStudy').objects.get(id=created['id'])
    version = row.version
    with pytest.raises(IDORError):
        hpo.start_study(actor, str(project.id), created['id'])
    row.refresh_from_db()
    assert row.state == 'draft' and row.version == version
    assert calls == [] and F.get_model('HpoTrial').objects.count() == 0
    F.add_member(project.id, user_id=2001, role='developer')
    started = hpo.start_study(actor, str(project.id), created['id'])
    assert started['state'] == 'running' and calls == ['approval']
