"""HPO环境/Ready快照引用和启动前置安全边界。"""
from __future__ import annotations
import uuid
import pytest
import training_core_test_factories as F

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]

@pytest.fixture(autouse=True)
def declared_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    """使用插件声明的数据边界。"""
    F.bind_declared_worker_plugin(monkeypatch)

def test_missing_resources_refused_before_approval_and_state_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """不完整草稿不能进入审批或running，既有状态版本保持。"""
    from backend.services import hpo
    from backend.exceptions import ValidationError
    project = F.make_project(owner_user_id=2001, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=2001)
    environment = F.make_env_preset_version(project_id=project.id)
    calls: list[str] = []
    monkeypatch.setattr(hpo, '_request_study_start_approval', lambda *args: calls.append('approval'))
    for index, template in enumerate(({'entrypoint':'train.py'}, {'entrypoint':'train.py','env_preset_version_id':str(environment.id)})):
        study = hpo.create_study(F.actor(2001), str(project.id), experiment_id=str(experiment.id), name=f'incomplete-{index}', search_space={'lr':{'type':'const','val':0.1}}, job_template=template)
        row = F.get_model('HpoStudy').objects.get(id=study['id']); before = row.version
        with pytest.raises(ValidationError): hpo.start_study(F.actor(2001), str(project.id), study['id'])
        row.refresh_from_db(); assert row.state == 'draft' and row.version == before
    assert calls == []
    assert F.get_model('HpoTrial').objects.count() == 0

def test_cross_project_and_pending_snapshot_rejected_without_study_write() -> None:
    """管理员也不能把其他项目或未Ready快照绑定到本项目Study。"""
    from backend.services import hpo
    from backend.exceptions import NotFound
    project = F.make_project(owner_user_id=2001, pool_total='100')
    other = F.make_project(owner_user_id=2002, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=2001)
    foreign = F.make_hpo_job_template(project_id=other.id)
    pending = F.get_model('CodeSnapshot').objects.create(id=uuid.uuid4(), project_id=project.id, created_by_id=2001, status='pending')
    baseline = F.get_model('HpoStudy').objects.count()
    for template in ({'entrypoint':'train.py','env_preset_version_id':foreign['env_preset_version_id']}, {'entrypoint':'train.py','code_snapshot_id':foreign['code_snapshot_id']}, {'entrypoint':'train.py','code_snapshot_id':str(pending.id)}):
        with pytest.raises(NotFound): hpo.create_study(F.actor(2001), str(project.id), experiment_id=str(experiment.id), name='invalid-reference', search_space={'lr':{'type':'const','val':0.1}}, job_template=template)
        assert F.get_model('HpoStudy').objects.count() == baseline

def test_plaintext_sensitive_environment_rejected_before_persistence() -> None:
    """敏感环境变量只能引用Secret，不存入可读模板。"""
    from backend.schemas.hpo import parse_job_template
    from backend.exceptions import ValidationError
    with pytest.raises(ValidationError): parse_job_template({'env_vars': {'API_TOKEN': 'private-value'}})
