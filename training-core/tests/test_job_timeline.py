"""任务时间线测试，覆盖故障诊断、事件投影、诊断处置与清理重放。"""
from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone as dj_timezone

import training_core_test_factories as F


def test_launch_failure_timeline_uses_job_diagnosis():
    """启动失败事件在时间线上投影出错误码与错误摘要。"""
    from types import SimpleNamespace
    from backend.services.timeline import _event_to_timeline_item

    event = SimpleNamespace(
        id="event-1", created_at=dj_timezone.now(), event_type="training.job.state_changed",
        payload_json={"new_state": "failed", "failure_type": "entrypoint_missing",
                      "failure_reason": "训练入口文件不存在"},
    )
    item = _event_to_timeline_item(event)
    assert item["error_code"] == "entrypoint_missing"
    assert item["error_summary"] == "训练入口文件不存在"


def test_long_log_source_keys_are_bounded_stable_and_do_not_collide_on_shared_prefix():
    """长日志源键长度受限、幂等稳定，共享前缀也不会碰撞。"""
    from backend.services.timeline import _source_key_for_item
    prefix = 'job:log:0:jobs/' + 'x' * 200
    first = _source_key_for_item('job', {'source_key': prefix + '/first.bin'})
    second = _source_key_for_item('job', {'source_key': prefix + '/second.bin'})
    assert len(first) <= 128 and first != second
    assert first == _source_key_for_item('job', {'source_key': prefix + '/first.bin'})
    assert _source_key_for_item('job', {'source_key': 'existing-key'}) == 'existing-key'


@pytest.fixture(autouse=True)
def _declared_plugin(monkeypatch):
    """绑定已声明的 worker 插件数据网关。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。

    Returns:
        None: 不返回夹具产物，仅在测试期间完成绑定。
    """
    return F.bind_declared_worker_plugin(monkeypatch)


def _make_job(*, project, exp, env, user_id: int, state='failed', exit_code=137, max_runtime_seconds=3600):
    """创建一个带完整运行时字段的训练任务。

    Args:
        project: 所属项目模型实例。
        exp: 所属实验模型实例。
        env: 引用的环境预设版本模型实例。
        user_id: 提交人用户标识。
        state: 任务状态，默认 failed。
        exit_code: 退出码，默认 137。
        max_runtime_seconds: 最长运行秒数。

    Returns:
        TrainingJob: 新建的训练任务模型实例。
    """
    TrainingJob = F.get_model('TrainingJob')
    finished = dj_timezone.now()
    started = finished - timedelta(seconds=max_runtime_seconds + 5)
    return TrainingJob.objects.create(
        id=uuid.uuid4(),
        experiment_id=exp.id,
        project_id=project.id,
        submitted_by_user_id=user_id,
        state=state,
        gpu_request_json={'count': 1, 'kind': 'gpu'},
        estimated_gpu_hours=Decimal('1.0'),
        reserved_gpu_hours=Decimal('1.0'),
        actual_gpu_hours=Decimal('1.0') if state == 'completed' else None,
        max_runtime_seconds=max_runtime_seconds,
        env_preset_version_id=env.id,
        dataset_version_ids_json=[],
        entrypoint='train.py',
        args_json=[],
        env_vars_json={},
        repro_bundle_json={'git_commit_sha': 'a' * 40, 'image_digest_at_submit': 'sha256:a', 'seed': 42},
        assigned_node_uuids_json=['node-a'],
        assigned_gpu_alloc_ids_json=[],
        runner_exec_handle='runner-job-1',
        runner_kind='docker',
        state_changed_at=finished,
        started_at=started,
        finished_at=finished,
        exit_code=exit_code,
        idempotency_key=f'test-timeline-{uuid.uuid4().hex}',
    )


def _add_event(job, *, event_type='training.observed.runner.exec.state_changed', payload=None):
    """为指定任务写入一条未发布的 outbox 事件。

    Args:
        job: 目标训练任务模型实例。
        event_type: 事件类型，默认为 runner 执行状态变更。
        payload: 事件载荷，缺省为空字典。

    Returns:
        JobOutboxEvent: 新建的事件模型实例。
    """
    JobOutboxEvent = F.get_model('JobOutboxEvent')
    return JobOutboxEvent.objects.create(
        id=uuid.uuid4(),
        aggregate_id=job.id,
        project_id=job.project_id,
        event_type=event_type,
        payload_json=payload or {},
        published=False,
    )


@pytest.mark.django_db(transaction=True)
def test_job_timeline_detects_faults_timeout_and_no_logs():
    """时间线识别显存不足、异常退出、无日志与超时四类故障并落库，重复读取幂等。"""
    user_id = 820
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    job = _make_job(project=project, exp=exp, env=env, user_id=user_id)
    _add_event(
        job,
        payload={
            'new_state': 'failed',
            'caller_plugin_id': 'training-runner-docker',
            'error_message': 'CUDA out of memory while allocating tensor',
            'stderr_tail': 'RuntimeError: CUDA out of memory',
        },
    )

    from backend.services import timeline

    result = timeline.job_timeline(F.actor(user_id), str(job.id))
    codes = {item['code'] for item in result['diagnostics']}

    assert result['job_id'] == str(job.id)
    assert result['observability']['outbox_event_count'] == 1
    assert result['observability']['log_chunk_count'] == 0
    assert result['observability']['has_runner_exec_handle'] is True
    assert result['observability']['assigned_node_uuids'] == ['node-a']
    assert {'cuda_oom', 'nonzero_exit', 'no_logs', 'timeout'} <= codes
    assert any(item['label'] == '运行环境或进程失败' for item in result['timeline'])
    assert all(item['requires_approval'] is False for item in result['diagnostics'])

    by_code = {item['code']: item for item in result['diagnostics']}
    assert by_code['nonzero_exit']['title'] == '训练进程异常退出'
    assert '137' in by_code['nonzero_exit']['summary']
    assert 'exit_code=' not in by_code['nonzero_exit']['summary']
    assert by_code['cuda_oom']['title'] == 'GPU 显存不足'
    assert '从任务事件或错误摘要中识别到匹配特征' not in by_code['cuda_oom']['summary']
    assert 'max_runtime_seconds=' not in by_code['timeout']['summary']
    assert not any(item['label'] == '入队/等待' for item in result['timeline'])
    assert any(item['label'] == '排队等待' for item in result['timeline'])

    TrainingJobTimelineEvent = F.get_model('TrainingJobTimelineEvent')
    TrainingFailureDiagnosis = F.get_model('TrainingFailureDiagnosis')
    rows = list(TrainingJobTimelineEvent.objects.filter(job_id=job.id).order_by('source_key'))
    row_count = len(rows)
    assert row_count >= 5
    assert any(row.event_type == 'training.observed.runner.exec.state_changed' for row in rows)
    assert any(row.source_key.startswith(f'{job.id}:outbox:') for row in rows)
    persisted_codes = set(TrainingFailureDiagnosis.objects.filter(job_id=job.id).values_list('code', flat=True))
    assert {'cuda_oom', 'nonzero_exit', 'no_logs', 'timeout'} <= persisted_codes

    timeline.job_timeline(F.actor(user_id), str(job.id))
    assert TrainingJobTimelineEvent.objects.filter(job_id=job.id).count() == row_count
    assert TrainingFailureDiagnosis.objects.filter(job_id=job.id, code='cuda_oom').count() == 1


@pytest.mark.django_db(transaction=True)
def test_job_timeline_surfaces_incomplete_terminal_logs():
    """日志未完整落盘的已完成任务，诊断须落库且重复读取不产生重复行。"""
    user_id = 826
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    job = _make_job(project=project, exp=exp, env=env, user_id=user_id, state='completed', exit_code=0)
    _add_event(job, payload={
        'state': 'completed',
        'caller_plugin_id': 'training-runner-docker',
        'logs_incomplete': True,
    })

    from backend.services import timeline

    result = timeline.job_timeline(F.actor(user_id), str(job.id))
    by_code = {item['code']: item for item in result['diagnostics']}

    assert by_code['logs_incomplete']['title'] == '训练日志尾部未完整保存'
    assert by_code['logs_incomplete']['severity'] == 'warning'
    assert 'nonzero_exit' not in by_code

    TrainingFailureDiagnosis = F.get_model('TrainingFailureDiagnosis')
    timeline.job_timeline(F.actor(user_id), str(job.id))
    assert TrainingFailureDiagnosis.objects.filter(job_id=job.id, code='logs_incomplete').count() == 1


@pytest.mark.django_db(transaction=True)
def test_job_timeline_resolves_user_actor_without_exposing_numeric_id(monkeypatch):
    """时间线操作者显示为可读名称，不泄漏内部用户编号。"""
    user_id = 821
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    job = _make_job(project=project, exp=exp, env=env, user_id=user_id)

    from backend.services import identity, timeline

    monkeypatch.setattr(identity, 'user_summary', lambda _user_id: {
        'username': 'timeline-owner',
        'display_name': '时间线提交人',
    })

    result = timeline.job_timeline(F.actor(user_id), str(job.id))
    submit_item = next(item for item in result['timeline'] if item['phase'] == 'submit')

    assert submit_item['actor'] == '时间线提交人 (@timeline-owner)'
    assert f'user:{user_id}' not in submit_item['actor']


@pytest.mark.django_db(transaction=True)
def test_job_timeline_materializes_runner_cleanup_failure():
    """清理失败事件物化为 error 级时间线条目并生成需审批的诊断。"""
    user_id = 823
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    job = _make_job(project=project, exp=exp, env=env, user_id=user_id)
    _add_event(
        job,
        event_type='training.observed.runner.cleanup.failed',
        payload={
            'runner_kind': 'docker',
            'source_plugin': 'training-runner-docker',
            'exec_handle_id': 'runner-job-1',
            'node_uuid': 'node-a',
            'container_id': 'container-1',
            'error_code': 'runner.cleanup_failed',
            'error_summary': 'workspace_cleanup_failed: permission denied',
        },
    )

    from backend.services import timeline

    result = timeline.job_timeline(F.actor(user_id), str(job.id))
    codes = {item['code'] for item in result['diagnostics']}
    cleanup_items = [
        item for item in result['timeline']
        if item['event_type'] == 'training.observed.runner.cleanup.failed'
    ]

    assert 'runner_cleanup_failed' in codes
    assert cleanup_items[0]['label'] == '清理失败'
    assert cleanup_items[0]['status'] == 'error'
    assert cleanup_items[0]['actor'] == 'training-runner-docker'

    TrainingJobTimelineEvent = F.get_model('TrainingJobTimelineEvent')
    TrainingFailureDiagnosis = F.get_model('TrainingFailureDiagnosis')
    assert TrainingJobTimelineEvent.objects.filter(
        job_id=job.id,
        event_type='training.observed.runner.cleanup.failed',
        label='清理失败',
        status='error',
    ).exists()
    assert TrainingFailureDiagnosis.objects.filter(
        job_id=job.id,
        code='runner_cleanup_failed',
        requires_approval=True,
    ).exists()


@pytest.mark.django_db(transaction=True)
def test_resolve_job_diagnosis_is_idempotent_and_stays_resolved(monkeypatch):
    """诊断处置幂等，重复调用不产生新事件，已处置项从诊断列表移除。"""
    user_id = 824
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    job = _make_job(project=project, exp=exp, env=env, user_id=user_id)
    _add_event(
        job,
        event_type='training.observed.runner.cleanup.failed',
        payload={
            'runner_kind': 'docker',
            'source_plugin': 'training-runner-docker',
            'exec_handle_id': 'runner-job-1',
            'node_uuid': 'node-a',
            'container_id': 'container-1',
            'error_code': 'runner.cleanup_failed',
            'error_summary': 'workspace_cleanup_failed: permission denied',
        },
    )

    class FakePlugin:
        """替身插件：记录审计写入以便断言时间线落库。"""

        def __init__(self):
            """初始化空的审计记录列表。"""
            self.audits = []

        def write_audit(self, user_id, action, module, content):
            """记录一次审计写入。

            Args:
                user_id: 操作者用户标识。
                action: 审计动作名。
                module: 所属模块名。
                content: 审计正文。

            Returns:
                None: 只追加到内存列表，不返回结果。
            """
            self.audits.append((user_id, action, module, content))

    fake = F.bind_declared_data_context(F.bind_sdk_context(FakePlugin()))
    import backend as training_backend

    monkeypatch.setattr(training_backend, '_get_plugin', lambda: fake)

    from backend.services import timeline

    before = timeline.job_timeline(F.actor(user_id), str(job.id))
    assert {item['code'] for item in before['diagnostics']} >= {'runner_cleanup_failed'}

    first = timeline.resolve_job_diagnosis(
        F.actor(user_id),
        str(job.id),
        'runner_cleanup_failed',
        resolution_note='confirmed cleaned on node',
        idempotency_key='diag-resolve-1',
    )
    second = timeline.resolve_job_diagnosis(
        F.actor(user_id),
        str(job.id),
        'runner_cleanup_failed',
        resolution_note='confirmed cleaned on node',
        idempotency_key='diag-resolve-1',
    )
    after = timeline.job_timeline(F.actor(user_id), str(job.id))

    assert first['changed'] is True
    assert first['resolved_at'] is not None
    assert second['changed'] is False
    assert 'runner_cleanup_failed' not in {item['code'] for item in after['diagnostics']}
    assert any(item['label'] == '诊断已处理' for item in after['timeline'])

    JobOutboxEvent = F.get_model('JobOutboxEvent')
    resolved_events = list(JobOutboxEvent.objects.filter(
        aggregate_id=job.id,
        event_type='training.job.diagnosis.resolved',
    ))
    assert len(resolved_events) == 1
    assert resolved_events[0].payload_json['diagnosis_code'] == 'runner_cleanup_failed'
    assert resolved_events[0].payload_json['idempotency_key'] == 'diag-resolve-1'
    assert fake.audits == [(
        user_id,
        'training.job.diagnosis.resolved',
        'TrainingJobs',
        f'job_id={job.id} diagnosis_code=runner_cleanup_failed idempotency_key=diag-resolve-1',
    )]


@pytest.mark.django_db(transaction=True)
def test_resolve_job_diagnosis_requires_project_admin():
    """处置诊断需要项目管理员权限，普通成员被拒。"""
    owner_id = 825
    member_id = 826
    F.make_user_pool(user_id=owner_id, total=None)
    F.make_user_pool(user_id=member_id, total=None)
    project = F.make_project(owner_user_id=owner_id, pool_total='100')
    F.add_member(project.id, member_id, role='developer')
    exp = F.make_experiment(project_id=project.id, created_by_id=owner_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=owner_id)
    job = _make_job(project=project, exp=exp, env=env, user_id=owner_id)
    _add_event(job, event_type='training.observed.runner.cleanup.failed')

    from backend.exceptions import IDORError
    from backend.services import timeline

    timeline.job_timeline(F.actor(owner_id), str(job.id))
    with pytest.raises(IDORError):
        timeline.resolve_job_diagnosis(
            F.actor(member_id),
            str(job.id),
            'runner_cleanup_failed',
        )


@pytest.mark.django_db(transaction=True)
def test_replay_runner_cleanup_requires_approval_and_is_idempotent(monkeypatch):
    """清理重放经审批后只调一次 Runner，重复请求走幂等重放。"""
    user_id = 827
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    job = _make_job(project=project, exp=exp, env=env, user_id=user_id)
    _add_event(
        job,
        event_type='training.observed.runner.cleanup.failed',
        payload={
            'runner_kind': 'docker',
            'source_plugin': 'training-runner-docker',
            'exec_handle_id': 'runner-job-old',
            'node_uuid': 'node-old',
            'container_id': 'container-old',
            'error_code': 'runner.cleanup_failed',
            'error_summary': 'older cleanup failure',
        },
    )
    cleanup_event = _add_event(
        job,
        event_type='training.observed.runner.cleanup.failed',
        payload={
            'runner_kind': 'docker',
            'source_plugin': 'training-runner-docker',
            'exec_handle_id': 'runner-job-1',
            'node_uuid': 'node-a',
            'container_id': 'container-1',
            'error_code': 'runner.cleanup_failed',
            'error_summary': 'workspace_cleanup_failed: permission denied',
        },
    )

    class FakePlugin:
        """替身插件：记录插件 API 调用与审计写入。"""

        def __init__(self):
            """初始化插件调用与审计记录列表。"""
            self.calls = []
            self.audits = []

        def call_plugin_api(self, target_plugin_id, api_name, payload):
            """记录一次插件 API 调用并返回清理完成回执。

            Args:
                target_plugin_id: 目标插件标识。
                api_name: 插件 API 名称。
                payload: 调用载荷。

            Returns:
                dict: 含 replayed 标记与空错误列表的回执。
            """
            self.calls.append((target_plugin_id, api_name, dict(payload)))
            return {'replayed': True, 'event': 'runner.cleanup.completed', 'errors': []}

        def write_audit(self, user_id, action, module, content):
            """记录一次审计写入。

            Args:
                user_id: 操作者用户标识。
                action: 审计动作名。
                module: 所属模块名。
                content: 审计正文。

            Returns:
                None: 只追加到内存列表，不返回结果。
            """
            self.audits.append((user_id, action, module, content))

    from backend.services.approval_gate import DecisionResult, STATUS_APPROVED
    import backend as training_backend
    from backend.services import approval_gate, timeline

    fake = F.bind_declared_data_context(F.bind_sdk_context(FakePlugin()))
    monkeypatch.setattr(training_backend, '_get_plugin', lambda: fake)
    monkeypatch.setattr(
        approval_gate,
        'request_approval',
        lambda **kwargs: DecisionResult(status=STATUS_APPROVED, approval_id='approval-cleanup-1'),
    )

    timeline.job_timeline(F.actor(user_id), str(job.id))
    first = timeline.replay_runner_cleanup_for_diagnosis(
        F.actor(user_id),
        str(job.id),
        'runner_cleanup_failed',
        reason='retry cleanup',
        idempotency_key='cleanup-replay-1',
    )
    second = timeline.replay_runner_cleanup_for_diagnosis(
        F.actor(user_id),
        str(job.id),
        'runner_cleanup_failed',
        reason='retry cleanup',
        idempotency_key='cleanup-replay-1',
    )

    assert first['state'] == 'replayed'
    assert first['replayed'] is True
    assert second['idempotency_replay'] is True
    assert len(fake.calls) == 1
    target_plugin_id, api_name, payload = fake.calls[0]
    assert target_plugin_id == 'training-runner-docker'
    assert api_name == 'training.runner.cleanup.replay'
    assert payload['cleanup_event_id'] == str(cleanup_event.id)
    assert payload['node_uuid'] == 'node-a'
    assert payload['container_id'] == 'container-1'
    assert payload['approval_id'] == 'approval-cleanup-1'

    JobOutboxEvent = F.get_model('JobOutboxEvent')
    replay_events = list(JobOutboxEvent.objects.filter(
        aggregate_id=job.id,
        event_type='training.job.cleanup.replay.requested',
    ))
    assert len(replay_events) == 1
    assert replay_events[0].payload_json['idempotency_key'] == 'cleanup-replay-1'
    assert replay_events[0].payload_json['state'] == 'replayed'
    assert fake.audits == [(
        user_id,
        'training.job.cleanup.replay.requested',
        'TrainingJobs',
        f'job_id={job.id} diagnosis_code=runner_cleanup_failed '
        'runner_plugin_id=training-runner-docker idempotency_key=cleanup-replay-1',
    )]


@pytest.mark.django_db(transaction=True)
def test_replay_runner_cleanup_pending_approval_does_not_call_runner(monkeypatch):
    """审批待处理时清理重放不下发 Runner，也不写重放事件。"""
    user_id = 828
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    job = _make_job(project=project, exp=exp, env=env, user_id=user_id)
    _add_event(
        job,
        event_type='training.observed.runner.cleanup.failed',
        payload={
            'runner_kind': 'docker',
            'source_plugin': 'training-runner-docker',
            'exec_handle_id': 'runner-job-1',
            'node_uuid': 'node-a',
            'container_id': 'container-1',
        },
    )

    class FakePlugin:
        """替身插件：任何插件 API 调用都视为审批未通过即触达 Runner 的违约。"""

        def call_plugin_api(self, target_plugin_id, api_name, payload):
            """任何调用都视为违约并抛错。

            Args:
                target_plugin_id: 目标插件标识。
                api_name: 插件 API 名称。
                payload: 调用载荷。

            Raises:
                AssertionError: 审批未通过时不应触达 Runner。
            """
            raise AssertionError('runner cleanup replay must wait for approval')

    from backend.services.approval_gate import DecisionResult, STATUS_PENDING
    import backend as training_backend
    from backend.services import approval_gate, timeline

    fake = F.bind_declared_data_context(F.bind_sdk_context(FakePlugin()))
    monkeypatch.setattr(training_backend, '_get_plugin', lambda: fake)
    monkeypatch.setattr(
        approval_gate,
        'request_approval',
        lambda **kwargs: DecisionResult(status=STATUS_PENDING, approval_id='approval-pending-1'),
    )

    timeline.job_timeline(F.actor(user_id), str(job.id))
    result = timeline.replay_runner_cleanup_for_diagnosis(
        F.actor(user_id),
        str(job.id),
        'runner_cleanup_failed',
        idempotency_key='cleanup-replay-pending',
    )

    assert result['state'] == 'pending_approval'
    assert result['approval_id'] == 'approval-pending-1'
    JobOutboxEvent = F.get_model('JobOutboxEvent')
    assert not JobOutboxEvent.objects.filter(
        aggregate_id=job.id,
        event_type='training.job.cleanup.replay.requested',
    ).exists()


@pytest.mark.django_db(transaction=True)
def test_job_timeline_uses_log_chunks_to_clear_no_logs_warning():
    """已有日志分块时撤销无日志告警，并自动结算陈旧的无日志诊断。"""
    user_id = 821
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    job = _make_job(project=project, exp=exp, env=env, user_id=user_id, state='completed', exit_code=0)
    TrainingJobLogChunk = F.get_model('TrainingJobLogChunk')
    TrainingFailureDiagnosis = F.get_model('TrainingFailureDiagnosis')
    TrainingJobLogChunk.objects.create(
        job_id=job.id,
        project_id=job.project_id,
        seq=1,
        object_key=f'logs/{job.id}/0001.log',
        byte_size=128,
        lines_count=4,
        level='info',
    )
    TrainingFailureDiagnosis.objects.create(
        id=uuid.uuid4(),
        job_id=job.id,
        project_id=job.project_id,
        code='stale_no_logs',
        title='旧无日志诊断',
        severity='warning',
    )

    from backend.services import timeline

    result = timeline.job_timeline(F.actor(user_id), str(job.id))
    codes = {item['code'] for item in result['diagnostics']}

    assert result['observability']['log_chunk_count'] == 1
    assert 'no_logs' not in codes
    assert all('object_key=' not in (item.get('error_summary') or '') for item in result['timeline'])
    stale = TrainingFailureDiagnosis.objects.get(job_id=job.id, code='stale_no_logs')
    assert stale.resolved_at is not None


@pytest.mark.django_db(transaction=True)
def test_timeline_excludes_normal_receipts_before_limit_and_preserves_failures_and_evidence():
    """海量正常回执不占用核心时间线与分页，失败投递与结算证据保留且脱敏。"""
    import json
    from types import SimpleNamespace
    from django.test import RequestFactory
    from backend.api.jobs import get_job_timeline
    from backend.services import timeline, unified_timeline
    from backend.exceptions import IDORError

    user_id = 843
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    job = _make_job(project=project, exp=exp, env=env, user_id=user_id, state='completed', exit_code=0)
    Outbox = F.get_model('JobOutboxEvent')
    Logs = F.get_model('TrainingJobLogChunk')
    normal_type = 'training.job.reliable_log.committed'
    rows = [Outbox(id=uuid.uuid4(), aggregate_id=job.id, project_id=project.id,
                   event_type=normal_type, payload_json={'receipt_id': str(uuid.uuid4())}, published=True)
            for _ in range(510)]
    Outbox.objects.bulk_create(rows)
    Logs.objects.bulk_create([Logs(job_id=job.id, project_id=project.id, seq=i,
        object_key=f'jobs/{job.id}/logs/stdout/{i}.bin', byte_size=2, lines_count=1, level='stdout') for i in range(510)])
    retry = _add_event(job, event_type='training.job.auto_retry_created', payload={'new_state': 'queued'})
    failed_delivery = _add_event(job, event_type=normal_type, payload={'receipt_id': str(uuid.uuid4())})
    failed_delivery.failure_count = 2
    failed_delivery.dead_lettered_at = dj_timezone.now()
    failed_delivery.save(update_fields=['failure_count', 'dead_lettered_at'])
    final = _add_event(job, event_type='training.job.settled', payload={'new_state': 'completed'})
    actor = F.actor(user_id)
    result = timeline.job_timeline(actor, str(job.id))
    assert result['observability']['technical_event_count'] == 510
    assert result['observability']['log_chunk_count'] == 510
    assert result['observability']['outbox_event_count'] == 513
    assert not result['timeline_has_more']
    core_ids = [item['audit_event_id'] for item in result['timeline'] if item['audit_event_id']]
    assert core_ids == [str(retry.id), str(failed_delivery.id), str(final.id)]
    failure = next(item for item in result['timeline'] if item['audit_event_id'] == str(failed_delivery.id))
    assert failure['status'] == 'error' and failure['error_code'] == 'internal_event_delivery_failed'
    first = timeline.job_timeline(actor, str(job.id), view='events', limit=50, page=1)
    last = timeline.job_timeline(actor, str(job.id), view='events', limit=50, page=11)
    assert len(first['events']) == 50 and first['has_more'] and first['total'] == 510
    assert len(last['events']) == 10 and not last['has_more']
    assert not set(item['audit_event_id'] for item in first['events']) & set(item['audit_event_id'] for item in last['events'])
    assert all(item['error_summary'] == '' and 'receipt_id' not in item for item in first['events'])
    request = RequestFactory().get('/?view=events&limit=50&page=11')
    request.context = SimpleNamespace(principal=SimpleNamespace(user_id=user_id, username='fixture-owner',
        is_superuser=False, is_anonymous=False))
    response = get_job_timeline(request, str(job.id))
    assert response.status_code == 200 and json.loads(response.content)['data'] == last
    invalid = RequestFactory().get('/?view=events&limit=0&page=1')
    invalid.context = request.context
    assert get_job_timeline(invalid, str(job.id)).status_code == 400
    assert Outbox.objects.filter(aggregate_id=job.id, event_type=normal_type).count() == 511
    assert Logs.objects.filter(job_id=job.id).count() == 510
    with pytest.raises(IDORError):
        timeline.job_timeline(F.actor(user_id + 1), str(job.id), view='events', limit=50)

    # 历史遗留的噪音投影行不得占据统一时间线列表与摘要；
    # 正常回执行与源 outbox 记录必须保持原样。
    unified_timeline.record_unified_event(project_id=str(project.id), job_id=str(job.id),
        source='sdk', event_type=normal_type, status='info', source_key='historical-noise')
    unified_timeline.record_unified_event(project_id=str(project.id), job_id=str(job.id),
        source='sdk', event_type=normal_type, status='error', source_key='historical-technical-failure',
        payload={'object_key': 'internal/fixture-private-storage'}, summary='internal/fixture-private-storage')
    unified_timeline.materialize_unified_timeline_from_outbox(job_id=str(job.id), project_id=str(project.id))
    unified = unified_timeline.list_unified_timeline(actor, project_id=str(project.id), job_id=str(job.id))
    assert all(row['status'] == 'error' for row in unified['events'] if row['event_type'] == normal_type)
    assert all(row['payload'] == {} and 'fixture-private-storage' not in row['summary']
               for row in unified['events'] if row['event_type'] == normal_type)
    assert any(row['event_type'] == 'training.job.settled' for row in unified['events'])
    summary = unified_timeline.get_unified_timeline_summary(actor, project_id=str(project.id), job_id=str(job.id))
    assert summary['total'] == unified['total']
    assert F.get_model('TrainingUnifiedTimelineEvent').objects.filter(source_key='historical-noise').exists()


@pytest.mark.django_db(transaction=True)
def test_materialize_job_observability_emits_outbox_events_idempotently():
    """可观测性物化首次发出时间线与诊断事件，重复执行不再发事件。"""
    user_id = 822
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    job = _make_job(project=project, exp=exp, env=env, user_id=user_id)
    _add_event(
        job,
        payload={
            'new_state': 'failed',
            'caller_plugin_id': 'training-runner-docker',
            'error_message': 'CUDA out of memory',
        },
    )

    from backend.services import timeline

    first = timeline.materialize_job_observability(str(job.id), reason='test', emit_events=True)
    second = timeline.materialize_job_observability(str(job.id), reason='test', emit_events=True)

    assert first['materialized'] is True
    assert first['emitted_events'] == ['training.job.timeline.recorded', 'training.job.diagnosis.updated']
    assert second['materialized'] is True
    assert second['emitted_events'] == []

    JobOutboxEvent = F.get_model('JobOutboxEvent')
    event_types = list(
        JobOutboxEvent.objects.filter(aggregate_id=job.id)
        .order_by('event_type')
        .values_list('event_type', flat=True)
    )
    assert event_types.count('training.job.timeline.recorded') == 1
    assert event_types.count('training.job.diagnosis.updated') == 1


@pytest.mark.parametrize(
    ('log_text', 'expected_code'),
    [
        # E2E 实测：未选数据集时训练脚本只输出这一行，然后 exit 2。
        ('[yolo-e2e] dataset yaml not found; entries=[]', 'dataset_not_attached'),
        ("python: can't open file '//train.py'", 'code_not_attached'),
        ('FileNotFoundError: /workspace/data/coco128.yaml', 'dataset_missing'),
        ('RuntimeError: CUDA out of memory', 'cuda_oom'),
    ],
)
def test_diagnose_matches_log_tail_keywords(log_text, expected_code):
    """日志尾部正文必须参与故障特征匹配。

    此前 ``_diagnose`` 只读事件载荷，Runner 不上报 tail 时所有基于日志关键词
    的规则都不会命中，用户只能看到泛化的 nonzero_exit。
    """
    from types import SimpleNamespace

    from backend.services.timeline import _diagnose

    job = SimpleNamespace(
        state='failed', exit_code=2, started_at=None, finished_at=None,
        max_runtime_seconds=0,
    )
    codes = {
        item['code']
        for item in _diagnose(
            job, [], log_chunk_count=1, log_tail_text=log_text,
        )
    }
    assert expected_code in codes


def test_diagnose_without_log_tail_only_reports_generic_exit():
    """没有日志正文时不得凭空产出关键词类诊断（避免误报）。"""
    from types import SimpleNamespace

    from backend.services.timeline import _diagnose

    job = SimpleNamespace(
        state='failed', exit_code=2, started_at=None, finished_at=None,
        max_runtime_seconds=0,
    )
    codes = {item['code'] for item in _diagnose(job, [], log_chunk_count=1)}
    assert 'nonzero_exit' in codes
    assert 'dataset_not_attached' not in codes
    assert 'code_not_attached' not in codes
    assert 'cuda_oom' not in codes


def test_diagnose_reports_incomplete_logs_only_from_marked_runner_terminal_events():
    """Runner 声明日志未完整落盘时诊断须说明尾部可能缺失，其余情况不得误报。"""
    from types import SimpleNamespace

    from backend.services.timeline import _diagnose

    def event(event_type: str, payload: dict) -> SimpleNamespace:
        """构造一条用于诊断的轻量事件对象。

        Args:
            event_type: 事件类型。
            payload: 事件载荷。

        Returns:
            SimpleNamespace: 含 id、created_at、event_type 与载荷的事件替身。
        """
        return SimpleNamespace(
            id='event-1', created_at=dj_timezone.now(), event_type=event_type, payload_json=payload,
        )

    job = SimpleNamespace(
        state='completed', exit_code=0, started_at=None, finished_at=None, max_runtime_seconds=0,
    )
    marked = event('training.observed.runner.exec.state_changed', {'state': 'completed', 'logs_incomplete': True})
    diagnostics = {item['code']: item for item in _diagnose(job, [marked], log_chunk_count=3)}

    assert diagnostics['logs_incomplete']['severity'] == 'warning'
    assert diagnostics['logs_incomplete']['requires_approval'] is False
    assert diagnostics['logs_incomplete']['title'] == '训练日志尾部未完整保存'
    assert 'nonzero_exit' not in diagnostics

    for unmarked in (
        event('training.observed.runner.exec.state_changed', {'state': 'completed'}),
        event('training.observed.runner.exec.state_changed', {'state': 'completed', 'logs_incomplete': False}),
        event('training.observed.runner.exec.state_changed', {'state': 'completed', 'logs_incomplete': 'true'}),
        event('training.observed.runner.cleanup.completed', {'logs_incomplete': True}),
    ):
        assert 'logs_incomplete' not in {item['code'] for item in _diagnose(job, [unmarked], log_chunk_count=3)}


def test_latest_dispatch_id_is_read_from_dispatch_events():
    """dispatch_id 只随派发事件落库，管理面重置 uncertain 时要能取到。"""
    from types import SimpleNamespace

    from backend.services.timeline import _latest_dispatch_id

    first = 'a' * 64
    second = 'b' * 64
    events = [
        SimpleNamespace(event_type='training.job.submitted', payload_json={}),
        SimpleNamespace(
            event_type='training.job.dispatch_committed.v3',
            payload_json={'dispatch_id': first},
        ),
        SimpleNamespace(
            event_type='training.job.dispatch_committed.v3',
            payload_json={'dispatch_id': second},
        ),
        # 非派发事件里即便带同名字段也不采纳。
        SimpleNamespace(
            event_type='training.observed.runner.exec.state_changed',
            payload_json={'dispatch_id': 'c' * 64},
        ),
    ]
    assert _latest_dispatch_id(events) == second


def test_latest_dispatch_id_is_empty_without_dispatch_events():
    """没有派发记录时返回空串，前端据此隐藏重置入口。"""
    from backend.services.timeline import _latest_dispatch_id

    assert _latest_dispatch_id([]) == ''


def test_base_phase_items_separates_queue_wait_from_environment_initialization():
    """排队等待不应把环境初始化耗时算入自身，需按里程碑拆出环境初始化阶段。"""
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from backend.services.timeline import _base_phase_items, _label_for_event, _status_for_event
    from backend.timeline_visibility import TECHNICAL_EVENT_LABELS

    t0 = datetime(2026, 12, 25, 4, 13, 0, tzinfo=timezone.utc)
    t_sched = datetime(2026, 12, 25, 4, 13, 5, tzinfo=timezone.utc)
    t_init = datetime(2026, 12, 25, 4, 13, 8, tzinfo=timezone.utc)
    t_start = datetime(2026, 12, 25, 4, 19, 17, tzinfo=timezone.utc)
    t_end = datetime(2026, 12, 25, 4, 24, 39, tzinfo=timezone.utc)

    job = SimpleNamespace(
        submitted_at=t0,
        started_at=t_start,
        state_changed_at=t_end,
        finished_at=t_end,
        actual_gpu_hours='0.09',
        state='failed',
        exit_code=1,
        submitted_by_user_id=1,
    )
    events = [
        SimpleNamespace(
            event_type='training.observed.scheduler.gpu.allocated',
            payload_json={},
            created_at=t_sched,
        ),
        SimpleNamespace(
            event_type='training.observed.scheduler.job.dispatched',
            payload_json={},
            created_at=t_init,
        ),
    ]
    phases = {item['phase']: item for item in _base_phase_items(job, events)}
    assert phases['queue']['duration_seconds'] == 5
    assert phases['initializing']['label'] == '环境初始化'
    assert phases['initializing']['duration_seconds'] == int((t_start - t_sched).total_seconds())
    assert _label_for_event('training.observed.scheduler.job.failed', {}) == '调度任务失败'
    assert _status_for_event('training.observed.scheduler.job.failed', {}) == 'error'
    assert 'training.job.storage_cleanup_requested' in TECHNICAL_EVENT_LABELS
    assert 'training.job.guarded_object.tombstone' in TECHNICAL_EVENT_LABELS


def test_base_phase_items_respects_requeue_cycle_and_naive_datetimes():
    """发生 requeue 后只采纳最新周期的调度/初始化里程碑，且兼容 naive/aware 时间与排队中状态。"""
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from backend.services.timeline import _base_phase_items

    t0 = datetime(2026, 12, 25, 4, 0, 0)  # 不带时区的朴素时间
    t_old_alloc = datetime(2026, 12, 25, 4, 1, 0, tzinfo=timezone.utc)
    t_requeue = datetime(2026, 12, 25, 4, 2, 0, tzinfo=timezone.utc)
    t_new_alloc = datetime(2026, 12, 25, 4, 12, 0, tzinfo=timezone.utc)
    t_start = datetime(2026, 12, 25, 4, 15, 0, tzinfo=timezone.utc)
    t_end = datetime(2026, 12, 25, 4, 20, 0, tzinfo=timezone.utc)

    job = SimpleNamespace(
        submitted_at=t0,
        started_at=t_start,
        state_changed_at=t_end,
        finished_at=t_end,
        actual_gpu_hours='0.10',
        state='completed',
        exit_code=0,
        submitted_by_user_id=1,
    )
    events = [
        SimpleNamespace(event_type='training.observed.scheduler.gpu.allocated', payload_json={}, created_at=t_old_alloc),
        SimpleNamespace(event_type='training.job.state_changed', payload_json={'old_state': 'allocating', 'new_state': 'queued'}, created_at=t_requeue),
        SimpleNamespace(event_type='training.observed.scheduler.gpu.allocated', payload_json={}, created_at=t_new_alloc),
    ]
    phases = {item['phase']: item for item in _base_phase_items(job, events)}
    assert phases['queue']['duration_seconds'] == int((t_new_alloc - t0.replace(tzinfo=timezone.utc)).total_seconds())
    assert phases['initializing']['duration_seconds'] == int((t_start - t_new_alloc).total_seconds())

    queued_job = SimpleNamespace(
        submitted_at=t0,
        started_at=None,
        state_changed_at=t_requeue,
        finished_at=None,
        actual_gpu_hours=None,
        state='queued',
        exit_code=None,
        submitted_by_user_id=1,
    )
    queued_phases = {item['phase']: item for item in _base_phase_items(queued_job, [])}
    assert queued_phases['queue']['status'] == 'running'
    assert queued_phases['queue']['ended_at'] is None
