"""跨插件 plugin_api 契约测试。

验证 ``training.job.update_state``、``training.budget.snapshot``、
``training.dataset.resolve`` 等接口按调用上下文正确门控：调度器/Runner
专用路径仅接受可信调用方，actor 上下文路径遵循成员归属与 IDOR 约束。
"""
from __future__ import annotations

import time
from decimal import Decimal

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _declared_data_plugin(monkeypatch):
    """绑定声明式 Worker 插件到当前测试的调用上下文。

    Args:
        monkeypatch: pytest 猴子补丁夹具，测试结束后自动还原绑定。
    """
    F.bind_declared_worker_plugin(monkeypatch)


def _ctx(caller='training-scheduler'):
    """构造跨插件调用的 SDK 调用上下文。

    Args:
        caller: 发起调用的插件 ID，默认为调度器插件。

    Returns:
        绑定调用方、目标插件与 plugin.api 能力的调用上下文对象。
    """
    return F.sdk_call_context(
        caller_plugin_id=caller,
        target_plugin_id='training-core',
        capability='plugin.api',
        callable_name='test',
    )


def _job_in_queued_state(*, user_id):
    """创建用户资源池、项目、实验与环境预设并提交任务，使任务进入 queued 状态。

    Args:
        user_id: 任务提交者与项目所有者的用户 ID。

    Returns:
        包含 (项目对象, 任务 ID) 的元组。
    """
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    spec = F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id)
    from backend.services.submission import SubmissionService
    result = SubmissionService.submit(F.actor(user_id), spec)
    return project, result.job_id


@pytest.mark.django_db(transaction=True)
def test_update_state_rejects_non_scheduler_non_runner_caller():
    """验证非调度器、非 Runner 的调用方（含空调用方）更新任务状态时被跨插件授权拒绝。"""
    _, job_id = _job_in_queued_state(user_id=500)

    from backend.exceptions import CrossPluginAuthzError
    from backend.services.job_query import update_state

    with pytest.raises(CrossPluginAuthzError):
        update_state(caller_plugin_id='agent-core', job_id=job_id, new_state='allocating')
    with pytest.raises(CrossPluginAuthzError):
        update_state(caller_plugin_id='', job_id=job_id, new_state='allocating')


@pytest.mark.django_db(transaction=True)
def test_update_state_accepts_scheduler_caller():
    """验证调度器调用方可将 queued 任务推进为 allocating，且返回携带版本号的 DTO。"""
    _, job_id = _job_in_queued_state(user_id=501)

    from backend.services.job_query import update_state

    dto = update_state(caller_plugin_id='training-scheduler', job_id=job_id, new_state='allocating')
    assert dto.state == 'allocating'
    assert dto.version >= 1


@pytest.mark.django_db(transaction=True)
def test_update_state_can_enter_pending_approval():
    """调度器可把 queued 任务置为 pending_approval，供审批门控恢复。"""
    _, job_id = _job_in_queued_state(user_id=521)

    from backend.models import JobState
    from backend.services.job_query import update_state

    dto = update_state(
        caller_plugin_id='training-scheduler',
        job_id=job_id,
        new_state=JobState.PENDING_APPROVAL,
    )
    assert dto.state == JobState.PENDING_APPROVAL


@pytest.mark.django_db(transaction=True)
def test_update_state_can_preempt_running_job_and_sync_attempt():
    """Runner 可把 running 任务置为 preempted，并同步 attempt 退出信息。"""
    _, job_id = _job_in_queued_state(user_id=522)
    TrainingJobAttempt = F.get_model('TrainingJobAttempt')

    from backend.models import JobState
    from backend.services.job_query import update_state
    from backend.services.tracking import ensure_attempt_for_job

    ensure_attempt_for_job(F.actor(522), job_id, runner_kind='docker')
    update_state(caller_plugin_id='training-scheduler', job_id=job_id, new_state=JobState.ALLOCATING,
        runner_exec_handle='execution-522', runner_kind='docker')
    update_state(caller_plugin_id='training-scheduler', job_id=job_id, new_state=JobState.DISPATCHING)
    update_state(caller_plugin_id='training-runner-docker', job_id=job_id, new_state=JobState.RUNNING,
        runner_exec_handle='execution-522', runner_kind='docker')
    dto = update_state(
        caller_plugin_id='training-runner-docker',
        job_id=job_id,
        new_state=JobState.PREEMPTED,
        runner_exec_handle='execution-522', runner_kind='docker',
        failure_type='resource',
        failure_reason='preempted by higher priority job',
        exit_code=143,
    )

    attempt = TrainingJobAttempt.objects.filter(job_id=job_id).latest('attempt_no')
    assert dto.state == JobState.PREEMPTED
    assert attempt.state == 'preempted'
    assert attempt.failure_type == 'resource'
    assert attempt.exit_code == 143


@pytest.mark.django_db(transaction=True)
def test_update_state_accepts_runner_caller():
    """验证 Runner 调用方可将任务置为 running，并正确记录执行句柄与 runner 类型。"""
    _, job_id = _job_in_queued_state(user_id=502)

    from backend.services.job_query import update_state

    update_state(caller_plugin_id='training-scheduler', job_id=job_id, new_state='allocating',
        runner_exec_handle='cnt-abc', runner_kind='docker')
    update_state(caller_plugin_id='training-scheduler', job_id=job_id, new_state='dispatching')
    dto = update_state(
        caller_plugin_id='training-runner-docker',
        job_id=job_id,
        new_state='running',
        runner_exec_handle='cnt-abc',
        runner_kind='docker',
    )
    assert dto.state == 'running'
    assert dto.runner_kind == 'docker'
    assert dto.runner_exec_handle == 'cnt-abc'


@pytest.mark.django_db(transaction=True)
def test_update_state_completed_persists_zero_exit_code_on_job_and_attempt():
    """成功终态的退出码 0 必须写入 Job、Attempt 与状态事件。"""
    _, job_id = _job_in_queued_state(user_id=523)
    TrainingJob = F.get_model('TrainingJob')
    TrainingJobAttempt = F.get_model('TrainingJobAttempt')
    JobOutboxEvent = F.get_model('JobOutboxEvent')

    from backend.models import JobState
    from backend.services.job_query import update_state
    from backend.services.tracking import ensure_attempt_for_job

    ensure_attempt_for_job(F.actor(523), job_id, runner_kind='docker')
    update_state(caller_plugin_id='training-scheduler', job_id=job_id, new_state=JobState.ALLOCATING,
        runner_exec_handle='execution-523', runner_kind='docker')
    update_state(caller_plugin_id='training-scheduler', job_id=job_id, new_state=JobState.DISPATCHING)
    update_state(caller_plugin_id='training-runner-docker', job_id=job_id, new_state=JobState.RUNNING,
        runner_exec_handle='execution-523', runner_kind='docker')
    dto = update_state(
        caller_plugin_id='training-runner-docker',
        job_id=job_id,
        new_state=JobState.COMPLETED,
        runner_exec_handle='execution-523', runner_kind='docker',
        exit_code=0,
    )

    job = TrainingJob.objects.get(id=job_id)
    attempt = TrainingJobAttempt.objects.filter(job_id=job_id).latest('attempt_no')
    event = JobOutboxEvent.objects.filter(
        aggregate_id=job_id,
        event_type='training.job.state_changed',
    ).latest('created_at')
    assert dto.exit_code == 0
    assert job.exit_code == 0
    assert attempt.exit_code == 0
    assert event.payload_json['exit_code'] == 0


@pytest.mark.django_db(transaction=True)
def test_update_state_uses_runner_timestamps_and_syncs_assignments_to_attempt():
    """验证 Runner 上报的起止时间戳与节点/GPU 分配信息同步写入 Job 与 Attempt。"""
    _, job_id = _job_in_queued_state(user_id=524)
    TrainingJob = F.get_model('TrainingJob')
    TrainingJobAttempt = F.get_model('TrainingJobAttempt')

    from backend.models import JobState
    from backend.services.job_query import update_state
    from backend.services.tracking import ensure_attempt_for_job

    ensure_attempt_for_job(F.actor(524), job_id, runner_kind='docker')
    update_state(caller_plugin_id='training-scheduler', job_id=job_id, new_state=JobState.ALLOCATING,
        runner_exec_handle='execution-524', runner_kind='docker')
    update_state(
        caller_plugin_id='training-scheduler',
        job_id=job_id,
        new_state=JobState.DISPATCHING,
        assigned_node_uuids=('node-a',),
        assigned_gpu_alloc_ids=('alloc-a', 'alloc-b'),
    )
    started_at_ts = 1_700_000_000
    finished_at_ts = started_at_ts + 45
    update_state(
        caller_plugin_id='training-runner-docker',
        job_id=job_id,
        new_state=JobState.RUNNING,
        started_at_ts=started_at_ts,
        runner_exec_handle='execution-524', runner_kind='docker',
    )
    update_state(
        caller_plugin_id='training-runner-docker',
        job_id=job_id,
        new_state=JobState.COMPLETED,
        finished_at_ts=finished_at_ts,
        runner_exec_handle='execution-524', runner_kind='docker',
        exit_code=0,
    )

    job = TrainingJob.objects.get(id=job_id)
    attempt = TrainingJobAttempt.objects.filter(job_id=job_id).latest('attempt_no')
    assert int(job.started_at.timestamp()) == started_at_ts
    assert int(job.finished_at.timestamp()) == finished_at_ts
    assert job.assigned_node_uuids_json == ['node-a']
    assert job.assigned_gpu_alloc_ids_json == ['alloc-a', 'alloc-b']
    assert int(attempt.started_at.timestamp()) == started_at_ts
    assert int(attempt.finished_at.timestamp()) == finished_at_ts
    assert attempt.assigned_node_uuids_json == ['node-a']
    assert attempt.assigned_gpu_alloc_ids_json == ['alloc-a', 'alloc-b']


@pytest.mark.django_db(transaction=True)
def test_update_state_rejects_invalid_runner_timestamps_without_mutation():
    """验证非法 Runner 时间戳（布尔、非数字、小数、未来时间）被拒绝且不产生任何状态变更。"""
    _, job_id = _job_in_queued_state(user_id=525)
    TrainingJob = F.get_model('TrainingJob')

    from backend.exceptions import ValidationError
    from backend.models import JobState
    from backend.services.job_query import update_state

    update_state(caller_plugin_id='training-scheduler', job_id=job_id, new_state=JobState.ALLOCATING,
        runner_exec_handle='execution-525', runner_kind='docker')
    update_state(caller_plugin_id='training-scheduler', job_id=job_id, new_state=JobState.DISPATCHING)
    original_version = TrainingJob.objects.get(id=job_id).version

    invalid_values = (True, 'not-a-timestamp', '1700000000.5', int(time.time()) + 172800)
    for invalid_value in invalid_values:
        with pytest.raises(ValidationError):
            update_state(
                caller_plugin_id='training-runner-docker',
                job_id=job_id,
                new_state=JobState.RUNNING,
                started_at_ts=invalid_value,
                runner_exec_handle='execution-525', runner_kind='docker',
            )

    job = TrainingJob.objects.get(id=job_id)
    assert job.state == JobState.DISPATCHING
    assert job.version == original_version
    assert job.started_at is None


@pytest.mark.django_db(transaction=True)
def test_scheduler_service_actor_can_request_cancel_for_running_job(monkeypatch):
    """调度器服务身份可代表调度管理员请求取消运行中任务。

    该路径只产生 ``training.job.cancel_requested`` 事件，不直接把运行中
    任务改成 cancelled，避免绕过 runner/scheduler 的资源清理流程。
    """
    _, job_id = _job_in_queued_state(user_id=520)
    TrainingJob = F.get_model('TrainingJob')
    JobOutboxEvent = F.get_model('JobOutboxEvent')
    from backend.models import JobState
    from backend.services import submission
    from backend.services.job_query import api_job_cancel

    TrainingJob.objects.filter(id=job_id).update(
        state=JobState.RUNNING,
        runner_kind='docker',
        runner_exec_handle='docker-exec-520',
    )
    enqueued_event_ids = []
    monkeypatch.setattr(submission, '_URGENT_OUTBOX_DISPATCHERS', [enqueued_event_ids.append])

    with F.sdk_call_context(
        caller_plugin_id='training-scheduler',
        callable_name='training.job.cancel',
    ):
        result = api_job_cancel(
            {
                'user_id': 999,
                'username': 'scheduler-admin',
                'service_caller_plugin_id': 'training-scheduler',
            },
            job_id,
        )

    assert result['state'] == JobState.RUNNING
    job = TrainingJob.objects.get(id=job_id)
    assert job.state == JobState.RUNNING
    event = JobOutboxEvent.objects.filter(
        aggregate_id=job_id,
        event_type='training.job.cancel_requested',
    ).latest('created_at')
    assert event.payload_json['cancelled_by_user_id'] == 999
    assert event.payload_json['runner_kind'] == 'docker'
    assert event.payload_json['runner_exec_handle'] == 'docker-exec-520'
    assert enqueued_event_ids == [str(event.id)]
    event.refresh_from_db()
    assert event.published is False


@pytest.mark.django_db(transaction=True)
def test_actor_required_cancel_seam_rejects_forged_service_and_accepts_bound_scheduler():
    """actor_required 只认可与可信 invocation caller 一致的服务身份。"""

    _, job_id = _job_in_queued_state(user_id=522)
    TrainingJob = F.get_model('TrainingJob')
    from backend.exceptions import IDORError
    from backend.models import JobState
    from backend.services.job_query import api_job_cancel

    TrainingJob.objects.filter(id=job_id).update(state=JobState.RUNNING)
    with F.sdk_call_context(
        caller_plugin_id='training-scheduler',
        callable_name='training.job.cancel',
    ):
        with pytest.raises(IDORError):
            api_job_cancel(
                {
                    'user_id': 999,
                    'username': 'scheduler-admin',
                    'service_caller_plugin_id': 'evil-plugin',
                    '_is_service': True,
                },
                job_id,
            )
        result = api_job_cancel(
            {
                'user_id': 999,
                'username': 'scheduler-admin',
                'service_caller_plugin_id': 'training-scheduler',
            },
            job_id,
        )

    assert result['state'] == JobState.RUNNING


@pytest.mark.django_db(transaction=True)
def test_update_state_optimistic_lock_conflict_raises():
    """验证携带过期期望版本更新任务状态时抛出乐观锁冲突。"""
    _, job_id = _job_in_queued_state(user_id=503)

    from backend.exceptions import OptimisticLockConflict
    from backend.services.job_query import update_state

    update_state(caller_plugin_id='training-scheduler', job_id=job_id, new_state='allocating')
    with pytest.raises(OptimisticLockConflict):
        update_state(
            caller_plugin_id='training-scheduler',
            job_id=job_id,
            new_state='dispatching',
            version_expected=0,
        )


@pytest.mark.django_db(transaction=True)
def test_update_state_rejects_invalid_transition():
    """验证跳过中间状态的非法迁移（queued 直接 running）被拒绝。"""
    _, job_id = _job_in_queued_state(user_id=504)

    from backend.exceptions import InvalidStateTransition
    from backend.services.job_query import update_state

    with pytest.raises(InvalidStateTransition):
        update_state(caller_plugin_id='training-scheduler', job_id=job_id, new_state='running')


@pytest.mark.django_db(transaction=True)
def test_budget_snapshot_returns_real_decimals():
    """验证预算快照返回项目与用户资源池的真实 Decimal 数值。"""
    F.make_user_pool(user_id=505, total='1000', reserved='10', used='5')
    project = F.make_project(owner_user_id=505, pool_total='200', pool_used='3.5', pool_reserved='1.25')

    from backend.services.job_query import budget_snapshot

    snap = budget_snapshot(F.actor(505), str(project.id))

    assert isinstance(snap.pool_total_gpu_hours, Decimal)
    assert isinstance(snap.pool_used_gpu_hours, Decimal)
    assert isinstance(snap.pool_reserved_gpu_hours, Decimal)
    assert snap.pool_total_gpu_hours == Decimal('200')
    assert snap.user_pool is not None
    assert isinstance(snap.user_pool.used_this_cycle, Decimal)


@pytest.mark.django_db(transaction=True)
def test_dataset_resolve_cross_project_denied():
    """验证非项目成员解析数据集版本时被 IDOR 校验拒绝。"""
    F.make_user_pool(user_id=506, total=None)
    F.make_user_pool(user_id=507, total=None)
    project = F.make_project(owner_user_id=506, pool_total='100')
    dsv = F.make_dataset_version(project_id=project.id)

    from backend.exceptions import IDORError
    from backend.services.job_query import resolve_dataset_version

    with pytest.raises(IDORError):
        resolve_dataset_version(F.actor(507), str(dsv.id))


@pytest.mark.django_db(transaction=True)
def test_env_resolve_cross_project_denied():
    """验证非项目成员解析环境预设版本时被 IDOR 校验拒绝。"""
    F.make_user_pool(user_id=508, total=None)
    F.make_user_pool(user_id=509, total=None)
    project = F.make_project(owner_user_id=508, pool_total='100')
    env = F.make_env_preset_version(project_id=project.id)

    from backend.exceptions import IDORError
    from backend.services.job_query import resolve_env_version

    with pytest.raises(IDORError):
        resolve_env_version(F.actor(509), str(env.id))


@pytest.mark.django_db(transaction=True)
def test_list_jobs_filters_to_member_projects():
    """验证 list_jobs 仅返回调用者所属项目的任务。"""
    F.make_user_pool(user_id=510, total=None)
    F.make_user_pool(user_id=511, total=None)
    project_a = F.make_project(owner_user_id=510, pool_total='100')
    project_b = F.make_project(owner_user_id=511, pool_total='100')

    exp_a = F.make_experiment(project_id=project_a.id)
    env_a = F.make_env_preset_version(project_id=project_a.id)
    exp_b = F.make_experiment(project_id=project_b.id)
    env_b = F.make_env_preset_version(project_id=project_b.id)

    from backend.services.submission import SubmissionService

    SubmissionService.submit(F.actor(510), F.make_job_spec(project_id=project_a.id, experiment_id=exp_a.id, env_version_id=env_a.id))
    SubmissionService.submit(F.actor(511), F.make_job_spec(project_id=project_b.id, experiment_id=exp_b.id, env_version_id=env_b.id))

    from backend.services.job_query import list_jobs

    rows_510, _total_510 = list_jobs(F.actor(510))
    rows_511, _total_511 = list_jobs(F.actor(511))

    project_a_id = str(project_a.id)
    project_b_id = str(project_b.id)
    assert all(r.project_id == project_a_id for r in rows_510)
    assert all(r.project_id == project_b_id for r in rows_511)


@pytest.mark.django_db(transaction=True)
def test_api_job_list_filters_by_experiment_and_page_size_contract():
    """验证任务列表 API 按实验过滤并遵守 pageSize 分页契约。"""
    F.make_user_pool(user_id=512, total=None)
    project = F.make_project(owner_user_id=512, pool_total='100')
    exp_a = F.make_experiment(project_id=project.id)
    exp_b = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)

    from backend.services.submission import SubmissionService

    first = SubmissionService.submit(
        F.actor(512),
        F.make_job_spec(project_id=project.id, experiment_id=exp_a.id, env_version_id=env.id),
    )
    SubmissionService.submit(
        F.actor(512),
        F.make_job_spec(project_id=project.id, experiment_id=exp_b.id, env_version_id=env.id),
    )

    from backend.services.job_query import api_job_list

    rows = api_job_list(
        F.actor(512),
        filters={
            'project_id': str(project.id),
            'experiment_id': str(exp_a.id),
            'pageSize': 1,
        },
    )

    assert [row['id'] for row in rows] == [str(first.job_id)]


@pytest.mark.django_db(transaction=True)
def test_list_jobs_active_excludes_terminal():
    """验证 list_jobs(active=True) 排除所有终态（TERMINAL）任务。"""
    from backend.services.job_query import list_jobs
    from backend.services.submission import SubmissionService
    from backend.models import JobState

    F.make_user_pool(user_id=520, total=None)
    project = F.make_project(owner_user_id=520, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    result = SubmissionService.submit(F.actor(520), F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id))
    TrainingJob = F.get_model('TrainingJob')
    TrainingJob.objects.filter(id=result.job_id).update(state=JobState.COMPLETED)

    rows_all, total_all = list_jobs(F.actor(520))
    rows_active, total_active = list_jobs(F.actor(520), active=True)

    assert total_all == 1
    assert total_active == 0
    assert len(rows_active) == 0


@pytest.mark.django_db(transaction=True)
def test_archive_job_hides_terminal_record_without_deleting_history():
    """终态任务归档仅从默认列表隐藏，详情和关联历史仍可追溯。"""
    from backend.models import JobState
    from backend.services.job_query import archive_job, get_job, list_jobs
    from backend.services.submission import SubmissionService

    F.make_user_pool(user_id=522, total=None)
    project = F.make_project(owner_user_id=522, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=522)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=522)
    result = SubmissionService.submit(
        F.actor(522),
        F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id),
    )
    TrainingJob = F.get_model('TrainingJob')
    TrainingJob.objects.filter(id=result.job_id).update(state=JobState.COMPLETED)

    archived = archive_job(F.actor(522), result.job_id)

    assert archived.archived_at is not None
    assert archived.archived_by_user_id == 522
    rows, total = list_jobs(F.actor(522), experiment_id=str(exp.id))
    archived_rows, archived_total = list_jobs(
        F.actor(522),
        experiment_id=str(exp.id),
        include_archived=True,
    )
    assert rows == []
    assert total == 0
    assert archived_total == 1
    assert archived_rows[0].id == result.job_id
    assert get_job(F.actor(522), result.job_id).id == result.job_id


@pytest.mark.django_db(transaction=True)
def test_archive_job_rejects_active_and_cross_project_users():
    """归档只能由提交人或项目管理员对终态任务执行。"""
    from backend.exceptions import Conflict, IDORError
    from backend.models import JobState
    from backend.services.job_query import archive_job
    from backend.services.submission import SubmissionService

    F.make_user_pool(user_id=523, total=None)
    F.make_user_pool(user_id=524, total=None)
    project = F.make_project(owner_user_id=523, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=523)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=523)
    result = SubmissionService.submit(
        F.actor(523),
        F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id),
    )

    with pytest.raises(Conflict):
        archive_job(F.actor(523), result.job_id)

    TrainingJob = F.get_model('TrainingJob')
    TrainingJob.objects.filter(id=result.job_id).update(state=JobState.FAILED)
    with pytest.raises(IDORError):
        archive_job(F.actor(524), result.job_id)


@pytest.mark.django_db(transaction=True)
def test_list_jobs_node_uuid_filters_by_assigned_nodes():
    """验证 list_jobs(node_uuid=X) 仅返回 assigned_node_uuids_json 包含 X 的任务。"""
    from backend.services.job_query import list_jobs
    from backend.services.submission import SubmissionService

    F.make_user_pool(user_id=521, total=None)
    project = F.make_project(owner_user_id=521, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    r1 = SubmissionService.submit(F.actor(521), F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id))
    r2 = SubmissionService.submit(F.actor(521), F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id))

    TrainingJob = F.get_model('TrainingJob')
    TrainingJob.objects.filter(id=r1.job_id).update(assigned_node_uuids_json=['node-A'])
    TrainingJob.objects.filter(id=r2.job_id).update(assigned_node_uuids_json=['node-B'])

    rows_a, total_a = list_jobs(F.actor(521), node_uuid='node-A')
    rows_b, total_b = list_jobs(F.actor(521), node_uuid='node-B')
    rows_unknown, total_unknown = list_jobs(F.actor(521), node_uuid='node-Z')

    assert total_a == 1 and rows_a[0].id == str(r1.job_id)
    assert total_b == 1 and rows_b[0].id == str(r2.job_id)
    assert total_unknown == 0


@pytest.mark.django_db(transaction=True)
def test_get_job_cross_project_denied():
    """验证跨项目读取任务详情时被 IDOR 校验拒绝。"""
    F.make_user_pool(user_id=512, total=None)
    F.make_user_pool(user_id=513, total=None)
    project = F.make_project(owner_user_id=512, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    from backend.services.submission import SubmissionService
    result = SubmissionService.submit(F.actor(512), F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id))

    from backend.exceptions import IDORError
    from backend.services.job_query import get_job

    with pytest.raises(IDORError):
        get_job(F.actor(513), result.job_id)


@pytest.mark.django_db(transaction=True)
def test_api_job_update_state_joins_caller_transaction():
    """inprocess_api 入口必须透传调用方数据事务，且回滚语义随外层事务。

    调度器补偿重试的 sync_job 经 deliver_core → call_core_api 链以
    ``transaction=`` 参数加入队列条目事务；此前 ``api_job_update_state``
    没有该参数，真实调用直接 TypeError（旧单测用假 call_training_core
    掩盖了断链）。
    """
    F.make_user_pool(user_id=604, total=None)
    project = F.make_project(owner_user_id=604, pool_total='100')
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    from backend import _get_plugin
    from backend.services.job_query import api_job_update_state, get_job, update_state

    spec = F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id)
    from backend.services.submission import SubmissionService
    job_id = SubmissionService.submit(F.actor(604), spec).job_id

    # 真实补偿重试前状态：allocating 且已绑定执行句柄
    update_state(
        caller_plugin_id='training-scheduler', job_id=job_id, new_state='allocating',
        runner_exec_handle='dispatch-h1', runner_kind='venv',
        assigned_node_uuids=('node-x',),
    )
    actor_context = {'user_id': 0, 'service_caller_plugin_id': 'training-scheduler'}
    data = _get_plugin().ctx.data

    # 提交路径：同事务写入，commit 后落库
    with data.transaction() as transaction:
        result = api_job_update_state(
            actor_context=actor_context, job_id=job_id, new_state='queued',
            runner_exec_handle='', runner_kind='',
            assigned_node_uuids=(), assigned_gpu_alloc_ids=(),
            transaction=transaction,
        )
    assert result['state'] == 'queued'
    # 清空执行绑定：DTO 把空句柄归一为 None
    assert not result['runner_exec_handle']
    assert not result['runner_kind']
    committed = get_job(F.actor(604), job_id)
    assert committed.state == 'queued' and not committed.runner_exec_handle

    # 回滚路径：外层事务失败时任务行不得残留半 requeue 状态
    update_state(
        caller_plugin_id='training-scheduler', job_id=job_id, new_state='allocating',
        runner_exec_handle='dispatch-h2', runner_kind='venv',
        assigned_node_uuids=('node-x',),
    )
    with pytest.raises(RuntimeError, match='simulate'):
        with data.transaction() as transaction:
            api_job_update_state(
                actor_context=actor_context, job_id=job_id, new_state='queued',
                runner_exec_handle='', runner_kind='',
                assigned_node_uuids=(), assigned_gpu_alloc_ids=(),
                transaction=transaction,
            )
            raise RuntimeError('simulate outer transaction failure')
    rolled_back = get_job(F.actor(604), job_id)
    assert rolled_back.state == 'allocating'
    assert rolled_back.runner_exec_handle == 'dispatch-h2'
