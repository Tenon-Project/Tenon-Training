"""提交服务契约测试（P1A-CORE-C）。

覆盖严格一致性的双层资源池扣减路径、IDOR、幂等性、over_committed
强制约束以及复现包（repro bundle）捕获。
"""
from __future__ import annotations

from decimal import Decimal
from dataclasses import replace

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _declared_submission_plugin(monkeypatch):
    """绑定声明式 Worker 插件到当前测试的调用上下文。

    Args:
        monkeypatch: pytest 猴子补丁夹具，测试结束后自动还原绑定。
    """
    return F.bind_declared_worker_plugin(monkeypatch)


def _refresh(obj):
    """从数据库重新加载对象实例并返回。

    Args:
        obj: 需要刷新的模型实例。

    Returns:
        刷新后的同一模型实例。
    """
    obj.refresh_from_db()
    return obj


@pytest.mark.django_db(transaction=True)
def test_submit_happy_path_decrements_both_pools():
    """验证提交成功路径按 GPU 数与时长同时扣减项目池与用户池预留额度。"""
    F.make_user_pool(user_id=1, total='100', reserved='0', used='0')
    project = F.make_project(owner_user_id=1, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    spec = F.make_job_spec(
        project_id=project.id,
        experiment_id=exp.id,
        env_version_id=env.id,
        gpu_count=2,
        runtime_seconds=7200,
    )

    from backend.services.submission import SubmissionService

    result = SubmissionService.submit(F.actor(1), spec)

    assert result.state == 'queued'
    assert result.estimated_gpu_hours == Decimal('4.000000')
    assert result.reserved_gpu_hours == Decimal('4.000000')
    assert not result.idempotency_replay

    project.refresh_from_db()
    user_pool = F.get_model('UserResourcePool').objects.get(user_id=1)
    assert project.pool_reserved_gpu_hours == Decimal('4.000000')
    assert user_pool.reserved_this_cycle == Decimal('4.000000')


@pytest.mark.django_db(transaction=True)
def test_submit_gang_job_budgets_gpu_count_per_node_times_node_count():
    """多节点任务按每节点 GPU 数乘以节点数预留额度。"""
    F.make_user_pool(user_id=101, total='100', reserved='0', used='0')
    project = F.make_project(owner_user_id=101, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=101)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=101)
    base = F.make_job_spec(
        project_id=project.id,
        experiment_id=exp.id,
        env_version_id=env.id,
        gpu_count=2,
        runtime_seconds=3600,
    )
    spec = replace(base, node_constraint={'node_uuids': ['node-a', 'node-b', 'node-c']})

    from backend.services.submission import SubmissionService

    result = SubmissionService.submit(F.actor(101), spec)

    assert result.estimated_gpu_hours == Decimal('6.000000')
    project.refresh_from_db()
    assert project.pool_reserved_gpu_hours == Decimal('6.000000')


@pytest.mark.django_db(transaction=True)
def test_submit_reserves_the_sum_of_individual_gpu_counts():
    """验证按节点异构 GPU 配置提交时预留额度为各节点 GPU 数之和。"""
    F.make_user_pool(user_id=101, total='100', reserved='0', used='0')
    project = F.make_project(owner_user_id=101, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=101)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=101)
    base = F.make_job_spec(
        project_id=project.id, experiment_id=exp.id, env_version_id=env.id,
        gpu_count=1, runtime_seconds=3600,
    )
    spec = replace(base, node_constraint={
        'node_uuids': ['node-a', 'node-b'], 'gpu_counts': {'node-a': 1, 'node-b': 3},
    })

    from backend.services.submission import SubmissionService

    result = SubmissionService.submit(F.actor(101), spec)

    assert result.reserved_gpu_hours == Decimal('4.000000')


@pytest.mark.django_db(transaction=True)
def test_submit_with_idempotency_key_returns_existing_job():
    """验证相同幂等键重复提交返回既有任务并标记重放。"""
    F.make_user_pool(user_id=2, total=None)
    project = F.make_project(owner_user_id=2)
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    spec = F.make_job_spec(
        project_id=project.id,
        experiment_id=exp.id,
        env_version_id=env.id,
        idempotency_key='key-A',
    )

    from backend.services.submission import SubmissionService

    first = SubmissionService.submit(F.actor(2), spec)
    second = SubmissionService.submit(F.actor(2), spec)

    assert first.job_id == second.job_id
    assert second.idempotency_replay is True


@pytest.mark.django_db(transaction=True)
def test_submit_insufficient_project_quota_refused():
    """验证项目池额度不足时提交被拒绝且异常携带请求额度。"""
    F.make_user_pool(user_id=3, total=None)
    project = F.make_project(owner_user_id=3, pool_total='1')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    spec = F.make_job_spec(
        project_id=project.id,
        experiment_id=exp.id,
        env_version_id=env.id,
        gpu_count=4,
        runtime_seconds=3600,
    )

    from backend.exceptions import InsufficientProjectQuota
    from backend.services.submission import SubmissionService

    with pytest.raises(InsufficientProjectQuota) as exc_info:
        SubmissionService.submit(F.actor(3), spec)
    assert exc_info.value.requested == Decimal('4.000000')


@pytest.mark.django_db(transaction=True)
def test_submit_insufficient_user_quota_refused_when_capped():
    """验证用户池有上限且额度不足时提交被用户配额拒绝。"""
    F.make_user_pool(user_id=4, total='2')
    project = F.make_project(owner_user_id=4, pool_total='1000')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    spec = F.make_job_spec(
        project_id=project.id,
        experiment_id=exp.id,
        env_version_id=env.id,
        gpu_count=4,
        runtime_seconds=3600,
    )

    from backend.exceptions import InsufficientUserQuota
    from backend.services.submission import SubmissionService

    with pytest.raises(InsufficientUserQuota):
        SubmissionService.submit(F.actor(4), spec)


@pytest.mark.django_db(transaction=True)
def test_submit_unlimited_user_pool_skips_user_check():
    """验证用户池无上限（null）时跳过用户级配额检查。"""
    F.make_user_pool(user_id=5, total=None)
    project = F.make_project(owner_user_id=5, pool_total='10000')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    spec = F.make_job_spec(
        project_id=project.id,
        experiment_id=exp.id,
        env_version_id=env.id,
        gpu_count=100,
        runtime_seconds=3600,
    )

    from backend.services.submission import SubmissionService

    result = SubmissionService.submit(F.actor(5), spec)
    assert result.state == 'queued'


@pytest.mark.django_db(transaction=True)
def test_submit_over_committed_project_refused():
    """验证超承诺项目提交任务被拒绝。"""
    F.make_user_pool(user_id=6, total=None)
    project = F.make_project(owner_user_id=6, over_committed=True, pool_total='1000')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    spec = F.make_job_spec(
        project_id=project.id,
        experiment_id=exp.id,
        env_version_id=env.id,
    )

    from backend.exceptions import OverCommittedError
    from backend.services.submission import SubmissionService

    with pytest.raises(OverCommittedError):
        SubmissionService.submit(F.actor(6), spec)


@pytest.mark.django_db(transaction=True)
def test_cross_project_user_cannot_submit_to_others_project():
    """验证跨项目用户向他人项目提交任务时被 IDOR 拒绝。"""
    F.make_user_pool(user_id=7, total=None)
    F.make_user_pool(user_id=8, total=None)
    project_owned_by_7 = F.make_project(owner_user_id=7, pool_total='100')
    exp = F.make_experiment(project_id=project_owned_by_7.id)
    env = F.make_env_preset_version(project_id=project_owned_by_7.id)
    spec = F.make_job_spec(
        project_id=project_owned_by_7.id,
        experiment_id=exp.id,
        env_version_id=env.id,
    )

    from backend.exceptions import IDORError
    from backend.services.submission import SubmissionService

    with pytest.raises(IDORError):
        SubmissionService.submit(F.actor(8), spec)


@pytest.mark.django_db(transaction=True)
def test_submit_captures_dataset_hashes_into_repro_bundle():
    """验证提交时按数据集顺序捕获内容哈希到复现包。"""
    F.make_user_pool(user_id=9, total=None)
    project = F.make_project(owner_user_id=9, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    ds1 = F.make_dataset_version(project_id=project.id, content_hash='b' * 64, version='v1')
    ds2 = F.make_dataset_version(project_id=project.id, content_hash='c' * 64, version='v2')
    spec = F.make_job_spec(
        project_id=project.id,
        experiment_id=exp.id,
        env_version_id=env.id,
        dataset_version_ids=[ds1.id, ds2.id],
    )

    from backend.services.submission import SubmissionService

    result = SubmissionService.submit(F.actor(9), spec)
    hashes = result.repro_bundle.get('dataset_hashes')
    assert hashes == ['b' * 64, 'c' * 64]


@pytest.mark.django_db(transaction=True)
def test_submit_computes_env_digest_deterministically():
    """验证环境预设摘要确定性计算：相同内容的环境版本产生相同 64 位摘要。"""
    F.make_user_pool(user_id=10, total=None)
    project_a = F.make_project(owner_user_id=10, pool_total='100')
    project_b = F.make_project(owner_user_id=10, pool_total='100')
    exp_a = F.make_experiment(project_id=project_a.id)
    exp_b = F.make_experiment(project_id=project_b.id)
    env_a = F.make_env_preset_version(project_id=project_a.id)
    env_b = F.make_env_preset_version(project_id=project_b.id)
    spec_a = F.make_job_spec(project_id=project_a.id, experiment_id=exp_a.id, env_version_id=env_a.id)
    spec_b = F.make_job_spec(project_id=project_b.id, experiment_id=exp_b.id, env_version_id=env_b.id)

    from backend.services.submission import SubmissionService

    a = SubmissionService.submit(F.actor(10), spec_a)
    b = SubmissionService.submit(F.actor(10), spec_b)
    assert a.repro_bundle['env_digest'] == b.repro_bundle['env_digest']
    assert len(a.repro_bundle['env_digest']) == 64


@pytest.mark.django_db(transaction=True)
def test_submit_agent_requires_max_runtime_seconds():
    """验证 Agent 提交的任务必须携带正数最长运行时长，0 值被拒绝。"""
    F.make_user_pool(user_id=11, total=None)
    project = F.make_project(owner_user_id=11, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    spec = F.make_job_spec(
        project_id=project.id,
        experiment_id=exp.id,
        env_version_id=env.id,
        submitted_via='agent',
        runtime_seconds=0,
    )

    from backend.exceptions import ValidationError
    from backend.services.submission import SubmissionService

    with pytest.raises(ValidationError):
        SubmissionService.submit(F.actor(11), spec)


@pytest.mark.django_db(transaction=True)
def test_submit_rejects_max_runtime_above_168h():
    """验证最长运行时长超过 168 小时的提交被校验拒绝。"""
    F.make_user_pool(user_id=12, total=None)
    project = F.make_project(owner_user_id=12, pool_total='10000')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    spec = F.make_job_spec(
        project_id=project.id,
        experiment_id=exp.id,
        env_version_id=env.id,
        runtime_seconds=169 * 3600,
    )

    from backend.exceptions import ValidationError
    from backend.services.submission import SubmissionService

    with pytest.raises(ValidationError):
        SubmissionService.submit(F.actor(12), spec)


@pytest.mark.django_db(transaction=True)
def test_submit_human_allows_unlimited_runtime():
    """max_runtime_seconds=0 表示无限制运行时长，人工提交允许。"""
    F.make_user_pool(user_id=120, total=None)
    project = F.make_project(owner_user_id=120, pool_total='10000')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    spec = F.make_job_spec(
        project_id=project.id,
        experiment_id=exp.id,
        env_version_id=env.id,
        runtime_seconds=0,
        submitted_via='human',
    )

    from backend.services.submission import SubmissionService
    from backend.services import _common as _C
    result = SubmissionService.submit(F.actor(120), spec)
    TrainingJob = F.get_model('TrainingJob')
    job = TrainingJob.objects.get(id=result.job_id)
    assert int(job.max_runtime_seconds) == 0


@pytest.mark.django_db(transaction=True)
def test_idempotency_key_owned_by_other_user_blocks():
    """验证幂等键归属其他用户时，同键提交被 IDOR 拒绝。"""
    F.make_user_pool(user_id=13, total=None)
    F.make_user_pool(user_id=14, total=None)
    project = F.make_project(owner_user_id=13, pool_total='100')
    F.add_member(project.id, 14)
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)

    from backend.exceptions import IDORError
    from backend.services.submission import SubmissionService

    spec1 = F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id, idempotency_key='shared')
    SubmissionService.submit(F.actor(13), spec1)
    spec2 = F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id, idempotency_key='shared')
    with pytest.raises(IDORError):
        SubmissionService.submit(F.actor(14), spec2)


@pytest.mark.django_db(transaction=True)
def test_submit_writes_outbox_event():
    """验证提交成功后写入 training.job.submitted outbox 事件。"""
    F.make_user_pool(user_id=15, total=None)
    project = F.make_project(owner_user_id=15, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    spec = F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id)

    from backend.services.submission import SubmissionService

    result = SubmissionService.submit(F.actor(15), spec)

    JobOutboxEvent = F.get_model('JobOutboxEvent')
    events = list(JobOutboxEvent.objects.filter(event_type='training.job.submitted', published=False))
    assert any(str(e.aggregate_id) == result.job_id for e in events)


@pytest.mark.django_db(transaction=True)
def test_retry_failed_job_resubmits_through_budget_and_records_lineage(monkeypatch):
    """验证失败任务重试经预算重新预留并记录 retry 血缘（parent/derived 指向原任务、计数为 1）。"""
    F.bind_declared_worker_plugin(monkeypatch)
    F.make_user_pool(user_id=16, total=None)
    project = F.make_project(owner_user_id=16, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    spec = F.make_job_spec(
        project_id=project.id,
        experiment_id=exp.id,
        env_version_id=env.id,
        gpu_count=2,
        runtime_seconds=3600,
    )

    from backend.models import JobState
    from backend.services.settlement import SettlementService
    from backend.services.submission import SubmissionService, retry_job

    first = SubmissionService.submit(F.actor(16), spec)
    TrainingJob = F.get_model('TrainingJob')
    TrainingJob.objects.filter(id=first.job_id).update(state=JobState.RUNNING)
    SettlementService.settle(
        caller_plugin_id='training-scheduler',
        actor=F.actor(16),
        job_id=first.job_id,
        actual_gpu_hours=Decimal('1.000000'),
        outcome=JobState.FAILED,
    )

    retried = retry_job(F.actor(16), first.job_id, idempotency_key='retry-1')

    assert retried.job_id != first.job_id
    retry_row = TrainingJob.objects.get(id=retried.job_id)
    assert str(retry_row.parent_job_id) == first.job_id
    assert str(retry_row.derived_from_job_id) == first.job_id
    assert retry_row.clone_source_job_id is None
    assert retry_row.retry_attempt == 1
    assert retry_row.lineage_kind == 'retry'
    project.refresh_from_db()
    assert project.pool_reserved_gpu_hours == Decimal('2.000000')
    assert project.pool_used_gpu_hours == Decimal('1.000000')


@pytest.mark.django_db(transaction=True)
def test_retry_failed_job_waits_for_settlement():
    """验证未完成结算的失败任务重试被非法状态迁移拒绝。"""
    F.make_user_pool(user_id=160, total=None)
    project = F.make_project(owner_user_id=160, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)

    from backend.exceptions import InvalidStateTransition
    from backend.models import JobState
    from backend.services.submission import SubmissionService, retry_job

    first = SubmissionService.submit(
        F.actor(160),
        F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id),
    )
    F.get_model('TrainingJob').objects.filter(id=first.job_id).update(state=JobState.FAILED)

    with pytest.raises(InvalidStateTransition):
        retry_job(F.actor(160), first.job_id)


@pytest.mark.django_db(transaction=True)
def test_retry_running_job_is_rejected():
    """验证运行中任务重试被非法状态迁移拒绝。"""
    F.make_user_pool(user_id=17, total=None)
    project = F.make_project(owner_user_id=17, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)

    from backend.exceptions import InvalidStateTransition
    from backend.models import JobState
    from backend.services.submission import SubmissionService, retry_job

    first = SubmissionService.submit(F.actor(17), F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id))
    F.get_model('TrainingJob').objects.filter(id=first.job_id).update(state=JobState.RUNNING)

    with pytest.raises(InvalidStateTransition):
        retry_job(F.actor(17), first.job_id)


@pytest.mark.django_db(transaction=True)
def test_clone_completed_job_allows_spec_override_and_records_source():
    """验证克隆完成任务允许覆盖入口/参数/GPU 配置并记录 clone 血缘。"""
    F.make_user_pool(user_id=18, total=None)
    project = F.make_project(owner_user_id=18, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)

    from backend.models import JobState
    from backend.services.submission import SubmissionService, clone_job

    first = SubmissionService.submit(F.actor(18), F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id))
    TrainingJob = F.get_model('TrainingJob')
    TrainingJob.objects.filter(id=first.job_id).update(state=JobState.COMPLETED)

    cloned = clone_job(
        F.actor(18),
        first.job_id,
        idempotency_key='clone-1',
        entrypoint='finetune.py',
        args=('--epochs', '3'),
        gpu_request={'count': 2, 'kind': 'gpu'},
    )

    clone_row = TrainingJob.objects.get(id=cloned.job_id)
    assert str(clone_row.parent_job_id) == first.job_id
    assert str(clone_row.derived_from_job_id) == first.job_id
    assert str(clone_row.clone_source_job_id) == first.job_id
    assert clone_row.retry_attempt == 0
    assert clone_row.lineage_kind == 'clone'
    assert clone_row.entrypoint == 'finetune.py'
    assert clone_row.args_json == ['--epochs', '3']
    assert clone_row.gpu_request_json['count'] == 2


@pytest.mark.django_db(transaction=True)
def test_clone_job_preserves_secret_bindings_and_service_endpoints():
    """普通任务克隆必须保留类型化 Secret 绑定与服务端点契约。"""
    import uuid

    F.make_user_pool(user_id=181, total=None)
    project = F.make_project(owner_user_id=181, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    F.get_model('TrainingProjectSecret').objects.create(
        id=uuid.uuid4(),
        project_id=project.id,
        name='clone-secret',
        description='test',
        host_secret_ref='secret://clone-secret',
        masked_value='***',
        metadata_json={},
        expires_at=None,
        revoked_at=None,
        last_used_at=None,
        created_by_id=181,
        updated_by_id=181,
    )

    from backend.models import JobState
    from backend.services.submission import SubmissionService, clone_job

    base = F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id)
    spec = replace(
        base,
        secret_bindings=({'env_name': 'API_TOKEN', 'secret_ref': 'clone-secret'},),
        service_endpoints=({
            'name': 'dashboard',
            'protocol': 'http',
            'container_port': 6006,
            'base_path': '/tensorboard/',
        },),
    )
    first = SubmissionService.submit(F.actor(181), spec)
    TrainingJob = F.get_model('TrainingJob')
    TrainingJob.objects.filter(id=first.job_id).update(state=JobState.COMPLETED)

    cloned = clone_job(F.actor(181), first.job_id, idempotency_key='clone-contracts')
    clone_row = TrainingJob.objects.get(id=cloned.job_id)

    assert clone_row.secret_bindings_json == [
        {'env_name': 'API_TOKEN', 'secret_ref': 'clone-secret'},
    ]
    assert clone_row.service_endpoints_json == [{
        'name': 'dashboard',
        'protocol': 'http',
        'container_port': 6006,
        'base_path': '/tensorboard/',
    }]


def test_job_spec_has_no_legacy_workspace_workload_discriminator():
    """IDE Workspace 已迁出训练域，JobSpec 不再暴露特殊 workload 类型。"""
    from backend.services.submission import JobSpec

    assert 'workload_kind' not in JobSpec.__dataclass_fields__


@pytest.mark.django_db(transaction=True)
def test_cross_project_user_cannot_retry_visible_foreign_job():
    """验证跨项目用户重试他人可见的失败任务时被 IDOR 拒绝。"""
    F.make_user_pool(user_id=19, total=None)
    F.make_user_pool(user_id=190, total=None)
    project = F.make_project(owner_user_id=19, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)

    from backend.exceptions import IDORError
    from backend.models import JobState
    from backend.services.submission import SubmissionService, retry_job

    first = SubmissionService.submit(F.actor(19), F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id))
    F.get_model('TrainingJob').objects.filter(id=first.job_id).update(state=JobState.FAILED)

    with pytest.raises(IDORError):
        retry_job(F.actor(190), first.job_id)


@pytest.mark.django_db(transaction=True)
def test_unknown_field_in_repro_bundle_rejected_by_serializer():
    """验证复现包含未知字段时被序列化器拒绝（默认拒绝未知字段）。"""
    from backend.exceptions import UnknownFieldError
    from backend.serializers import parse_repro_bundle

    with pytest.raises(UnknownFieldError):
        parse_repro_bundle({
            'git_commit_sha': 'a' * 40,
            'image_digest': 'sha256:zzz',
            'seed': 1,
            'extra_field': 'bad',
        })


@pytest.mark.django_db(transaction=True)
def test_retry_policy_serializer_rejects_unknown_nested_field():
    """验证重试策略含未知嵌套字段时被序列化器拒绝。"""
    from backend.exceptions import UnknownFieldError
    from backend.serializers import parse_retry_policy

    with pytest.raises(UnknownFieldError):
        parse_retry_policy({
            'enabled': True,
            'max_attempts': 2,
            'backoff_seconds': 60,
            'failure_types': ['infrastructure'],
            'extra': 'bad',
        })


@pytest.mark.django_db(transaction=True)
def test_submit_persists_retry_policy():
    """验证提交时持久化自动重试策略（开关、次数、退避与默认失败类型）。"""
    F.make_user_pool(user_id=200, total=None)
    project = F.make_project(owner_user_id=200, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)

    from backend.services.submission import SubmissionService

    result = SubmissionService.submit(
        F.actor(200),
        F.make_job_spec(
            project_id=project.id,
            experiment_id=exp.id,
            env_version_id=env.id,
            auto_retry_enabled=True,
            auto_retry_max_attempts=2,
            auto_retry_backoff_seconds=30,
        ),
    )

    job = F.get_model('TrainingJob').objects.get(id=result.job_id)
    assert job.auto_retry_enabled is True
    assert job.auto_retry_max_attempts == 2
    assert job.auto_retry_backoff_seconds == 30
    assert job.auto_retry_failure_types_json == ['infrastructure']


@pytest.mark.django_db(transaction=True)
def test_cancel_queued_job_refunds_reservation():
    """验证取消 queued 任务后项目池预留额度全额退回。"""
    F.make_user_pool(user_id=20, total=None)
    project = F.make_project(owner_user_id=20, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    spec = F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id, gpu_count=2, runtime_seconds=3600)

    from backend.services.submission import SubmissionService, cancel_job

    result = SubmissionService.submit(F.actor(20), spec)
    job_id = result.job_id

    project.refresh_from_db()
    assert project.pool_reserved_gpu_hours == Decimal('2.000000')

    dto = cancel_job(F.actor(20), job_id)
    assert dto.state == 'cancelled'

    project.refresh_from_db()
    assert project.pool_reserved_gpu_hours == Decimal('0.000000')


@pytest.mark.django_db(transaction=True)
def test_non_submitter_non_admin_cannot_cancel():
    """验证非提交者且非管理员的普通成员取消任务时被 IDOR 拒绝。"""
    F.make_user_pool(user_id=21, total=None)
    F.make_user_pool(user_id=22, total=None)
    project = F.make_project(owner_user_id=21, pool_total='100')
    F.add_member(project.id, 22, role='developer')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    spec = F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id)

    from backend.exceptions import IDORError
    from backend.services.submission import SubmissionService, cancel_job

    result = SubmissionService.submit(F.actor(21), spec)
    with pytest.raises(IDORError):
        cancel_job(F.actor(22), result.job_id)


@pytest.mark.django_db(transaction=True)
def test_job_name_defaults_to_entrypoint_and_timestamp():
    """未填任务名时按「入口脚本 · 提交时间」生成，使同项目任务可区分。"""
    from backend.services.submission import SubmissionService

    user_id = 61
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    spec = replace(
        F.make_job_spec(
            project_id=project.id, experiment_id=experiment.id, env_version_id=env.id,
        ),
        entrypoint='scripts/train_yolo.py',
        name='',
    )
    result = SubmissionService.submit(F.actor(user_id), spec)
    job = F.get_model('TrainingJob').objects.get(id=result.job_id)
    assert job.name.startswith('train_yolo.py · ')
    assert len(job.name) <= 200


@pytest.mark.django_db(transaction=True)
def test_job_name_uses_explicit_value_when_provided():
    """用户填了任务名就原样保存，不再拼接时间戳。"""
    from backend.services.submission import SubmissionService

    user_id = 62
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    spec = replace(
        F.make_job_spec(
            project_id=project.id, experiment_id=experiment.id, env_version_id=env.id,
        ),
        name='基线复现实验 A',
    )
    result = SubmissionService.submit(F.actor(user_id), spec)
    job = F.get_model('TrainingJob').objects.get(id=result.job_id)
    assert job.name == '基线复现实验 A'
