"""V3 实验服务测试。

验证实验创建的幂等与单 outbox 事件、同键不同请求冲突拒绝、
项目缺失 NotFound、读取的项目作用域隔离、分析结果不泄漏内部
提交指纹，以及删除实验级联自有行写 outbox 与活动任务回滚。
"""
from __future__ import annotations

import uuid
from decimal import Decimal
from unittest.mock import patch

import pytest

import training_core_test_factories as F


@pytest.fixture
def declared_plugin(monkeypatch):
    """绑定声明式 Worker 插件到当前测试的调用上下文。

    Args:
        monkeypatch: pytest 猴子补丁夹具，测试结束后自动还原绑定。

    Returns:
        声明式插件上下文对象（提供 ctx.data 数据面）。
    """
    return F.bind_declared_worker_plugin(monkeypatch)


@pytest.mark.django_db(transaction=True)
def test_create_experiment_is_idempotent_with_single_outbox(declared_plugin):
    """验证实验创建幂等：同键重放复用同一实验且仅产生一条 outbox 事件。"""
    project = F.make_project(owner_user_id=1201)
    from backend.services.experiment import create_experiment

    first = create_experiment(
        F.actor(1201), project_id=str(project.id), name="exp-a",
        idempotency_key="experiment-create-a", data=declared_plugin.ctx.data,
    )
    replay = create_experiment(
        F.actor(1201), project_id=str(project.id), name="exp-a",
        idempotency_key="experiment-create-a", data=declared_plugin.ctx.data,
    )

    assert replay.id == first.id
    Experiment = F.get_model("Experiment")
    JobOutboxEvent = F.get_model("JobOutboxEvent")
    assert Experiment.objects.filter(id=first.id).count() == 1
    assert JobOutboxEvent.objects.filter(
        aggregate_id=first.id, event_type="training.experiment.created",
    ).count() == 1


@pytest.mark.django_db(transaction=True)
def test_create_experiment_rejects_same_key_for_different_request(declared_plugin):
    """验证同幂等键用于不同请求时被拒绝（冲突检测）。"""
    project = F.make_project(owner_user_id=1202)
    from backend.exceptions import ValidationError
    from backend.services.experiment import create_experiment

    create_experiment(
        F.actor(1202), project_id=str(project.id), name="exp-a",
        idempotency_key="experiment-create-conflict", data=declared_plugin.ctx.data,
    )
    with pytest.raises(ValidationError, match="不同请求"):
        create_experiment(
            F.actor(1202), project_id=str(project.id), name="exp-b",
            idempotency_key="experiment-create-conflict", data=declared_plugin.ctx.data,
        )


@pytest.mark.django_db(transaction=True)
def test_create_experiment_rejects_missing_project_for_superuser(declared_plugin):
    """验证超管为不存在的项目创建实验时返回 NotFound（不因特权放行）。"""
    from backend.exceptions import NotFound
    from backend.services.experiment import create_experiment

    with pytest.raises(NotFound, match="项目不存在"):
        create_experiment(
            F.actor(1, is_superuser=True), project_id=str(uuid.uuid4()), name="orphan",
            idempotency_key="orphan-project", data=declared_plugin.ctx.data,
        )


@pytest.mark.django_db(transaction=True)
def test_experiment_reads_are_project_scoped(declared_plugin):
    """验证实验列表与详情读取限定项目作用域，非成员被 IDOR 拦截。"""
    project = F.make_project(owner_user_id=1203)
    experiment = F.make_experiment(project_id=project.id, created_by_id=1203)
    from backend.exceptions import IDORError
    from backend.services.experiment import get_experiment, list_experiments

    page = list_experiments(
        F.actor(1203), str(project.id), page=1, page_size=20,
        data=declared_plugin.ctx.data,
    )
    assert [row.id for row in page.records] == [str(experiment.id)]
    assert get_experiment(
        F.actor(1203), str(experiment.id), data=declared_plugin.ctx.data,
    ).id == str(experiment.id)
    with pytest.raises(IDORError):
        get_experiment(F.actor(9999), str(experiment.id), data=declared_plugin.ctx.data)


def _job(project, experiment, *, state: str):
    """在项目与实验下创建指定状态的训练任务。

    Args:
        project: 项目对象。
        experiment: 实验对象。
        state: 任务状态。

    Returns:
        创建出的 TrainingJob 实例。
    """
    env = F.make_env_preset_version(project_id=project.id, created_by_id=project.owner_user_id)
    TrainingJob = F.get_model("TrainingJob")
    return TrainingJob.objects.create(
        id=uuid.uuid4(), experiment_id=experiment.id, project_id=project.id,
        submitted_by_user_id=project.owner_user_id, state=state,
        gpu_request_json={"count": 1, "kind": "gpu"}, estimated_gpu_hours=Decimal("1"),
        reserved_gpu_hours=Decimal("1"), max_runtime_seconds=3600,
        env_preset_version_id=env.id, dataset_version_ids_json=[], entrypoint="train.py",
        args_json=[], env_vars_json={}, repro_bundle_json={}, assigned_node_uuids_json=[],
        assigned_gpu_alloc_ids_json=[], idempotency_key=f"job-{uuid.uuid4()}",
    )


@pytest.mark.django_db(transaction=True)
def test_experiment_analysis_does_not_expose_internal_submission_fingerprint(declared_plugin):
    """验证实验分析结果剥离内部提交指纹字段，仅保留业务 repro_bundle。"""
    from backend.services.experiment import experiment_analysis

    project = F.make_project(owner_user_id=1250)
    experiment = F.make_experiment(project_id=project.id, created_by_id=1250)
    job = _job(project, experiment, state='completed')
    job.repro_bundle_json = {'seed': 7, '_submission_intent_sha256': 'a' * 64}
    job.save(update_fields=['repro_bundle_json'])
    result = experiment_analysis(F.actor(1250), str(experiment.id), data=declared_plugin.ctx.data)
    assert result['job_summaries'][0]['repro_bundle'] == {'seed': 7}


@pytest.mark.django_db(transaction=True)
def test_delete_experiment_cascades_owned_rows_and_writes_outbox(declared_plugin):
    """验证审批通过后删除实验级联自有任务/指标/日志/归档行并写删除 outbox。"""
    project = F.make_project(owner_user_id=1204)
    experiment = F.make_experiment(project_id=project.id, created_by_id=1204)
    job = _job(project, experiment, state="completed")
    metric = F.get_model("TrainingJobMetric").objects.create(
        job_id=job.id, project_id=project.id, step=1, name="loss", value=Decimal("0.1"),
    )
    log = F.get_model("TrainingJobLogChunk").objects.create(
        job_id=job.id, project_id=project.id, seq=1, object_key="logs/1.txt",
    )
    archive = F.get_model("ExperimentArchive").objects.create(
        id=uuid.uuid4(), experiment_id=experiment.id, project_id=project.id,
        job_id=job.id, bundle_object_key="archives/a.tar.gz",
    )
    from backend.services.approval_gate import DecisionResult
    from backend.services.experiment import delete_experiment

    with patch(
        "backend.services.approval_gate.request_approval",
        return_value=DecisionResult(status="approved", approval_id="approval-delete"),
    ):
        result = delete_experiment(
            F.actor(1204), str(experiment.id), data=declared_plugin.ctx.data,
        )
    assert result["deleted"] is True
    for model_name, row_id in (
        ("Experiment", experiment.id), ("TrainingJob", job.id),
        ("TrainingJobMetric", metric.id), ("TrainingJobLogChunk", log.id),
        ("ExperimentArchive", archive.id),
    ):
        assert not F.get_model(model_name).objects.filter(id=row_id).exists()
    assert F.get_model("JobOutboxEvent").objects.filter(
        aggregate_id=experiment.id, event_type="training.experiment.deleted",
    ).count() == 1


@pytest.mark.django_db(transaction=True)
def test_delete_experiment_active_job_rolls_back_without_outbox(declared_plugin):
    """验证存在未结束任务时删除被 Conflict 拒绝且全部回滚不写 outbox。"""
    project = F.make_project(owner_user_id=1205)
    experiment = F.make_experiment(project_id=project.id, created_by_id=1205)
    job = _job(project, experiment, state="running")
    from backend.exceptions import Conflict
    from backend.services.approval_gate import DecisionResult
    from backend.services.experiment import delete_experiment

    with patch(
        "backend.services.approval_gate.request_approval",
        return_value=DecisionResult(status="approved", approval_id="approval-active"),
    ):
        with pytest.raises(Conflict, match="未结束任务"):
            delete_experiment(
                F.actor(1205), str(experiment.id), data=declared_plugin.ctx.data,
            )
    assert F.get_model("Experiment").objects.filter(id=experiment.id).exists()
    assert F.get_model("TrainingJob").objects.filter(id=job.id).exists()
    assert not F.get_model("JobOutboxEvent").objects.filter(
        aggregate_id=experiment.id, event_type="training.experiment.deleted",
    ).exists()
