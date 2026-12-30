"""统一训练时间线服务测试。

覆盖：
- record_unified_event 幂等写入
- list_unified_timeline 查询、过滤、分页
- get_unified_timeline_summary 来源/状态分布
- materialize_unified_timeline_from_outbox 从 outbox 投影
- 权限隔离（非项目成员 IDOR）
- 非法 source / status 拒绝
"""
from __future__ import annotations

import pytest
from uuid import uuid4

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _declared_timeline_plugin(monkeypatch):
    """绑定声明式 Worker 插件到当前测试的调用上下文。

    Args:
        monkeypatch: pytest 猴子补丁夹具，测试结束后自动还原绑定。
    """
    return F.bind_declared_worker_plugin(monkeypatch)


def _timeline_service():
    """获取统一时间线服务模块。

    Returns:
        backend.services.unified_timeline 模块对象。
    """
    from backend.services import unified_timeline
    return unified_timeline


def _exc():
    """惰性获取 backend.exceptions 模块。

    Returns:
        backend.exceptions 模块对象。
    """
    from backend import exceptions
    return exceptions


def _make_project(user_id: int = 1101):
    """创建用户资源池与名下项目。

    Args:
        user_id: 项目所有者的用户 ID。

    Returns:
        创建出的 Project 实例。
    """
    F.make_user_pool(user_id=user_id, total=None)
    return F.make_project(owner_user_id=user_id, pool_total='100')


def _make_job_with_run(user_id: int = 1102):
    """创建项目、实验、环境并提交任务，随后开始一个 Tracking Run。

    Args:
        user_id: 提交者与项目所有者的用户 ID。

    Returns:
        (项目, 实验, 任务, 已开始的 TrackingRun) 四元组。
    """
    from backend.services.submission import SubmissionService
    from backend.services import tracking

    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    result = SubmissionService.submit(
        F.actor(user_id),
        F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id),
    )
    TrainingJob = F.get_model('TrainingJob')
    job = TrainingJob.objects.get(id=result.job_id)
    started = tracking.start_run(
        F.actor(user_id),
        str(project.id),
        str(exp.id),
        job_id=str(job.id),
        name='run-unified',
        framework='pytorch',
        params={},
        tags={},
        input_datasets=[],
        issue_token=False,
    )
    return project, exp, job, started


@pytest.mark.django_db(transaction=True)
def test_long_outbox_keys_preserve_distinct_suffixes_and_replay():
    project = _make_project(1299)
    record = _timeline_service().record_unified_event
    event = 'training.observed.runner.cleanup.completed.verified'
    values = dict(project_id=str(project.id), job_id=str(project.id), source='runner', event_type=event)
    key = f'outbox:{project.id}:{event}:{uuid4()}'
    first = record(**values, source_key=key)
    replay = record(**values, source_key=key)
    assert first['created'] and not replay['created']
    assert first['event_id'] == replay['event_id']
    prefix = key + 'x' * 100
    assert record(**values, source_key=prefix + 'a')['event_id'] != record(**values, source_key=prefix + 'b')['event_id']


@pytest.mark.django_db(transaction=True)
def test_record_unified_event_creates_row():
    """验证记录统一事件创建时间线行并返回事件 ID。"""
    project = _make_project(1201)
    svc = _timeline_service()

    result = svc.record_unified_event(
        project_id=str(project.id),
        run_id=None,
        job_id=str(project.id),
        source='sdk',
        event_type='run.started',
        label='Run 启动',
        status='success',
        step=0,
        wall_time='2024-01-01T00:00:00Z',
        actor_name='user1201',
        summary='run started',
        payload={'framework': 'pytorch'},
    )
    assert result['created'] is True
    assert result['event_id']


@pytest.mark.django_db(transaction=True)
def test_record_unified_event_is_idempotent_by_source_key():
    """验证相同 source_key 重复记录幂等：返回同一事件且不重复创建。"""
    project = _make_project(1202)
    svc = _timeline_service()

    args = dict(
        project_id=str(project.id),
        job_id=str(project.id),
        source='sdk',
        event_type='run.started',
        source_key='sdk:run.started:test-1',
    )
    first = svc.record_unified_event(**args)
    second = svc.record_unified_event(**args)
    assert first['created'] is True
    assert second['created'] is False
    assert first['event_id'] == second['event_id']


@pytest.mark.django_db(transaction=True)
def test_record_unified_event_rejects_invalid_source():
    """验证非法 source 值被校验拒绝。"""
    project = _make_project(1203)
    svc = _timeline_service()
    with pytest.raises(_exc().ValidationError):
        svc.record_unified_event(
            project_id=str(project.id),
            job_id=str(project.id),
            source='invalid_source',
            event_type='test',
        )


@pytest.mark.django_db(transaction=True)
def test_record_unified_event_rejects_invalid_status():
    """验证非法 status 值被校验拒绝。"""
    project = _make_project(1204)
    svc = _timeline_service()
    with pytest.raises(_exc().ValidationError):
        svc.record_unified_event(
            project_id=str(project.id),
            job_id=str(project.id),
            source='sdk',
            event_type='test',
            status='invalid_status',
        )


@pytest.mark.django_db(transaction=True)
def test_record_unified_event_requires_run_or_job():
    """验证既无 run 也无 job 的事件记录被校验拒绝。"""
    project = _make_project(1205)
    svc = _timeline_service()
    with pytest.raises(_exc().ValidationError):
        svc.record_unified_event(
            project_id=str(project.id),
            source='sdk',
            event_type='test',
        )


@pytest.mark.django_db(transaction=True)
def test_list_unified_timeline_filters_by_source():
    """验证时间线查询按 source 过滤且结果与记录一致。"""
    project, _exp, job, started = _make_job_with_run(1210)
    actor = F.actor(1210)
    svc = _timeline_service()

    svc.record_unified_event(
        project_id=str(project.id), run_id=started['id'], source='sdk',
        event_type='metric.batch', status='info', wall_time='2024-01-01T00:01:00Z',
    )
    svc.record_unified_event(
        project_id=str(project.id), run_id=started['id'], source='tensorboard',
        event_type='event.file.uploaded', status='info', wall_time='2024-01-01T00:02:00Z',
    )
    svc.record_unified_event(
        project_id=str(project.id), run_id=started['id'], source='runner',
        event_type='log.chunk', status='info', wall_time='2024-01-01T00:00:30Z',
    )

    all_events = svc.list_unified_timeline(actor, project_id=str(project.id))
    assert len(all_events['events']) == 3

    sdk_only = svc.list_unified_timeline(actor, project_id=str(project.id), source='sdk')
    assert len(sdk_only['events']) == 1
    assert sdk_only['events'][0]['source'] == 'sdk'

    tb_only = svc.list_unified_timeline(actor, project_id=str(project.id), source='tensorboard')
    assert len(tb_only['events']) == 1
    assert tb_only['events'][0]['source'] == 'tensorboard'


@pytest.mark.django_db(transaction=True)
def test_list_unified_timeline_filters_by_node_and_rank():
    """多节点多 rank 事件必须可独立查询且保留响应维度。"""
    project, _exp, _job, started = _make_job_with_run(1217)
    actor = F.actor(1217)
    svc = _timeline_service()
    node_a = 'node-a'
    node_b = 'node-b'
    svc.record_unified_event(
        project_id=str(project.id), run_id=started['id'], source='runner',
        event_type='runner.rank.zero', node_uuid=node_a, rank=0,
        source_key='runner:node-a:rank-0',
    )
    svc.record_unified_event(
        project_id=str(project.id), run_id=started['id'], source='runner',
        event_type='runner.rank.one', node_uuid=node_b, rank=1,
        source_key='runner:node-b:rank-1',
    )

    result = svc.list_unified_timeline(
        actor,
        project_id=str(project.id),
        node_uuid=node_b,
        rank=1,
    )

    assert len(result['events']) == 1
    assert result['events'][0]['node_uuid'] == node_b
    assert result['events'][0]['rank'] == 1
    summary = svc.get_unified_timeline_summary(actor, project_id=str(project.id))
    assert set(summary['node_uuids']) == {node_a, node_b}
    assert set(summary['ranks']) == {0, 1}


@pytest.mark.django_db(transaction=True)
def test_list_unified_timeline_orders_by_wall_time_ascending():
    """验证时间线按 wall_time 升序返回事件。"""
    project, _exp, job, started = _make_job_with_run(1211)
    actor = F.actor(1211)
    svc = _timeline_service()

    svc.record_unified_event(
        project_id=str(project.id), run_id=started['id'], source='sdk',
        event_type='e3', wall_time='2024-01-01T00:03:00Z',
    )
    svc.record_unified_event(
        project_id=str(project.id), run_id=started['id'], source='sdk',
        event_type='e1', wall_time='2024-01-01T00:01:00Z',
    )
    svc.record_unified_event(
        project_id=str(project.id), run_id=started['id'], source='sdk',
        event_type='e2', wall_time='2024-01-01T00:02:00Z',
    )

    payload = svc.list_unified_timeline(actor, project_id=str(project.id))
    events = payload['events']
    assert [e['event_type'] for e in events] == ['e1', 'e2', 'e3']


@pytest.mark.django_db(transaction=True)
def test_run_timeline_includes_only_verified_single_attempt_unbound_job_events_and_pages_ties(monkeypatch):
    """验证 Run 时间线仅纳入已验证单 attempt 的未绑定任务事件：同 wall_time 分页平票不重不漏，跨 attempt 记录不被旧 Run 吸收，且带 IDOR/参数校验。"""
    project, exp, job, started = _make_job_with_run(1250)
    actor = F.actor(1250)
    svc = _timeline_service()
    Attempt = F.get_model('TrainingJobAttempt')
    Run = F.get_model('TrackingRun')
    attempt = Attempt.objects.create(job_id=job.id, project_id=project.id, experiment_id=exp.id,
                                     attempt_no=1, runner_exec_handle='attempt-one', state='completed',
                                     idempotency_key=f'fixture-attempt-one:{job.id}')
    Run.objects.filter(id=started['id']).update(attempt_id=attempt.id)
    same_time = '2024-01-01T00:00:00Z'
    exact = svc.record_unified_event(project_id=str(project.id), run_id=started['id'], source='sdk',
        event_type='run.exact', wall_time=same_time, source_key='run-fallback-exact')
    legacy = svc.record_unified_event(project_id=str(project.id), job_id=str(job.id), source='scheduler',
        event_type='job.legacy', wall_time=same_time, source_key='run-fallback-legacy')
    explicit = svc.record_unified_event(project_id=str(project.id), job_id=str(job.id), experiment_id=str(exp.id),
        source='runner', event_type='job.explicit', wall_time=same_time, source_key='run-fallback-explicit')
    svc.record_unified_event(project_id=str(project.id), job_id=str(job.id), experiment_id=str(uuid4()),
        source='runner', event_type='job.wrong-experiment', wall_time=same_time, source_key='run-fallback-wrong-experiment')
    svc.record_unified_event(project_id=str(project.id), job_id=str(uuid4()), source='runner',
        event_type='job.other', wall_time=same_time, source_key='run-fallback-other-job')
    cursor, read = None, []
    for _ in range(4):
        page = svc.list_unified_timeline(actor, project_id=str(project.id), run_id=started['id'], limit=1,
                                         cursor_wall_time=cursor)
        read.extend(page['events'])
        cursor = page['next_cursor']
        if not cursor:
            break
    assert cursor is None
    assert {event['id'] for event in read} == {exact['event_id'], legacy['event_id'], explicit['event_id']}
    assert len(read) == 3
    assert next(event for event in read if event['id'] == legacy['event_id'])['run_id'] is None
    assert svc.get_unified_timeline_summary(actor, project_id=str(project.id), run_id=started['id'])['total'] == 3
    with pytest.raises(_exc().IDORError):
        svc.list_unified_timeline(F.actor(1251), project_id=str(project.id), run_id=started['id'])
    with pytest.raises(_exc().IDORError):
        svc.list_unified_timeline(actor, project_id=str(project.id), run_id=started['id'], job_id=str(uuid4()))
    with pytest.raises(_exc().ValidationError):
        svc.list_unified_timeline(actor, project_id=str(project.id), run_id=started['id'], cursor_wall_time='v1.bad')

    # 在范围解析与分页读取之间新 admit 的 attempt，绝不能让旧 Run
    # 吸收该新 attempt 的未绑定记录。
    from backend.repositories.unified_timeline import UnifiedTimelineRepository
    actual_list = UnifiedTimelineRepository.list
    inserted = False

    def admit_second_attempt(repository, *args, **kwargs):
        nonlocal inserted
        if not inserted:
            inserted = True
            other_attempt = Attempt.objects.create(job_id=job.id, project_id=project.id, experiment_id=exp.id,
                attempt_no=2, runner_exec_handle='attempt-two', state='completed',
                idempotency_key=f'fixture-attempt-two:{job.id}')
            other_run = Run.objects.create(job_id=job.id, project_id=project.id, experiment_id=exp.id,
                attempt_id=other_attempt.id, status='finished', name='second-attempt',
                offline_resume_key=f'fixture-run-two:{job.id}', idempotency_key=f'fixture-run-two:{job.id}')
            svc.record_unified_event(project_id=str(project.id), run_id=str(other_run.id), job_id=str(job.id),
                source='runner', event_type='other.attempt', wall_time=same_time, source_key='other-attempt-row')
        return actual_list(repository, *args, **kwargs)

    monkeypatch.setattr(UnifiedTimelineRepository, 'list', admit_second_attempt)
    ambiguous = svc.list_unified_timeline(actor, project_id=str(project.id), run_id=started['id'])
    assert [row['id'] for row in ambiguous['events']] == [exact['event_id']]
    assert svc.get_unified_timeline_summary(actor, project_id=str(project.id), run_id=started['id'])['total'] == 1


@pytest.mark.django_db(transaction=True)
def test_list_unified_timeline_pagination_uses_cursor():
    """验证时间线分页使用 wall_time 游标翻页且游标指向正确位置。"""
    project, _exp, job, started = _make_job_with_run(1212)
    actor = F.actor(1212)
    svc = _timeline_service()

    for i in range(5):
        svc.record_unified_event(
            project_id=str(project.id), run_id=started['id'], source='sdk',
            event_type=f'e{i}', wall_time=f'2024-01-01T00:0{i}:00Z',
        )

    page1 = svc.list_unified_timeline(actor, project_id=str(project.id), limit=2)
    assert len(page1['events']) == 2
    assert page1['next_cursor'] is not None

    page2 = svc.list_unified_timeline(
        actor, project_id=str(project.id), limit=2, cursor_wall_time=page1['next_cursor'],
    )
    assert len(page2['events']) == 2
    assert page2['events'][0]['wall_time'] > page1['events'][-1]['wall_time']


@pytest.mark.django_db(transaction=True)
def test_list_unified_timeline_rejects_non_member():
    """验证非项目成员查询时间线被 IDOR 拦截。"""
    project = _make_project(1213)
    svc = _timeline_service()
    svc.record_unified_event(
        project_id=str(project.id), job_id=str(project.id),
        source='sdk', event_type='test',
    )
    with pytest.raises(_exc().IDORError):
        svc.list_unified_timeline(F.actor(9999), project_id=str(project.id))


@pytest.mark.django_db(transaction=True)
def test_get_unified_timeline_summary_returns_distribution():
    """验证时间线摘要返回来源/状态分布与首末墙钟时间。"""
    project, _exp, job, started = _make_job_with_run(1214)
    actor = F.actor(1214)
    svc = _timeline_service()

    for i in range(3):
        svc.record_unified_event(
            project_id=str(project.id), run_id=started['id'], source='sdk',
            event_type='m', status='info', wall_time=f'2024-01-01T00:01:{i:02d}Z',
            source_key=f'sdk:m:{i}',
        )
    for i in range(2):
        svc.record_unified_event(
            project_id=str(project.id), run_id=started['id'], source='runner',
            event_type='r', status='success', wall_time=f'2024-01-01T00:02:{i:02d}Z',
            source_key=f'runner:r:{i}',
        )

    summary = svc.get_unified_timeline_summary(actor, project_id=str(project.id))
    assert summary['total'] == 5
    assert summary['by_source'].get('sdk') == 3
    assert summary['by_source'].get('runner') == 2
    assert summary['by_status'].get('info') == 3
    assert summary['by_status'].get('success') == 2
    assert summary['first_wall_time'] is not None
    assert summary['last_wall_time'] is not None


@pytest.mark.django_db(transaction=True)
def test_materialize_from_outbox_projects_events():
    """验证从 outbox 物化事件：按前缀解析来源、生成中文标签与状态并写入时间线。"""
    project, _exp, job, _started = _make_job_with_run(1215)
    svc = _timeline_service()

    JobOutboxEvent = F.get_model('JobOutboxEvent')
    JobOutboxEvent.objects.create(
        id='12345678-1234-5678-1234-567812345678',
        aggregate_id=job.id,
        project_id=project.id,
        event_type='training.job.submitted',
        payload_json={'label': '任务已提交'},
        published=False,
    )
    JobOutboxEvent.objects.create(
        id='12345678-1234-5678-1234-567812345679',
        aggregate_id=job.id,
        project_id=project.id,
        event_type='training.observed.runner.exec.state_changed',
        payload_json={'state': 'running'},
        published=False,
    )

    result = svc.materialize_unified_timeline_from_outbox(
        job_id=str(job.id), project_id=str(project.id),
    )
    # 至少包含手动添加的 2 个；可能还包含 _make_job_with_run 产生的 outbox
    assert result['projected'] >= 2

    actor = F.actor(1215)
    timeline = svc.list_unified_timeline(actor, project_id=str(project.id))
    assert len(timeline['events']) >= 2
    sources = {e['source'] for e in timeline['events']}
    assert 'sdk' in sources
    assert 'runner' in sources
    runner_event = next(
        e for e in timeline['events']
        if e['event_type'] == 'training.observed.runner.exec.state_changed'
    )
    assert runner_event['label'] != 'training.observed.runner.exec.state_changed'
    assert '运行中' in runner_event['label']
    assert runner_event['status'] == 'info'


def test_default_outbox_label_and_status_humanization():
    """验证 outbox 事件默认标签中文化与默认状态映射规则。"""
    svc = _timeline_service()
    assert svc._default_outbox_label('training.job.dispatch_committed.v3', {}) == '已提交派发'
    assert svc._default_outbox_label('training.job.state_changed', {'new_state': 'deleted'}) == '任务状态更新为已删除'
    assert svc._default_outbox_status('training.observed.runner.cleanup.failed', {}) == 'error'
    assert svc._default_outbox_status('training.job.state_changed', {'new_state': 'failed'}) == 'error'
    assert svc._default_outbox_status('training.job.cancelled', {}) == 'warning'
    assert svc._default_outbox_status('training.job.settled', {}) == 'success'
    assert svc._default_outbox_status('training.job.submitted', {}) == 'info'


@pytest.mark.django_db(transaction=True)
def test_materialize_from_outbox_is_idempotent():
    """验证 outbox 物化幂等：重复投影全部跳过不产生重复事件。"""
    project, _exp, job, _started = _make_job_with_run(1216)

    JobOutboxEvent = F.get_model('JobOutboxEvent')
    JobOutboxEvent.objects.create(
        id='12345678-1234-5678-1234-567812345681',
        aggregate_id=job.id,
        project_id=project.id,
        event_type='training.job.submitted',
        payload_json={},
        published=False,
    )

    svc = _timeline_service()
    first = svc.materialize_unified_timeline_from_outbox(
        job_id=str(job.id), project_id=str(project.id),
    )
    # _make_job_with_run 会触发 SubmissionService.submit，产生 1 个 outbox 事件；
    # 加上本测试手动创建的 1 个，共 2 个 outbox 事件
    assert first['projected'] >= 1
    second = svc.materialize_unified_timeline_from_outbox(
        job_id=str(job.id), project_id=str(project.id),
    )
    assert second['projected'] == 0
    assert second['skipped'] == first['projected']


@pytest.mark.django_db(transaction=True)
def test_materialize_from_outbox_filters_to_requested_event():
    """单事件投影不得顺带物化同一任务的其他 Outbox 事件。"""
    project, _exp, job, _started = _make_job_with_run(1217)
    JobOutboxEvent = F.get_model('JobOutboxEvent')
    UnifiedEvent = F.get_model('TrainingUnifiedTimelineEvent')
    first = JobOutboxEvent.objects.create(
        id='12345678-1234-5678-1234-567812345682',
        aggregate_id=job.id,
        project_id=project.id,
        event_type='training.test.first',
        payload_json={},
        published=False,
    )
    second = JobOutboxEvent.objects.create(
        id='12345678-1234-5678-1234-567812345683',
        aggregate_id=job.id,
        project_id=project.id,
        event_type='training.test.second',
        payload_json={},
        published=False,
    )

    result = _timeline_service().materialize_unified_timeline_from_outbox(
        job_id=str(job.id),
        project_id=str(project.id),
        event_id=str(first.id),
        limit=1,
    )

    assert result == {'projected': 1, 'skipped': 0}
    assert UnifiedEvent.objects.filter(source_key=f'outbox:{job.id}:training.test.first:{first.id}').exists()
    assert not UnifiedEvent.objects.filter(source_key=f'outbox:{job.id}:training.test.second:{second.id}').exists()


@pytest.mark.django_db(transaction=True)
def test_materialize_handler_validates_payload():
    """验证物化 handler 对缺失 ID 的 payload 返回 missing_ids 拒绝。"""
    svc = _timeline_service()
    result = svc.materialize_unified_timeline_handler({})
    assert result['projected'] == 0
    assert result['reason'] == 'missing_ids'


def test_resolve_source_by_event_type_prefix():
    """验证按事件类型前缀解析事件来源的映射规则及未知回退。"""
    svc = _timeline_service()
    assert svc._resolve_source('runner.exec.log_chunk') == 'runner'
    assert svc._resolve_source('scheduler.queue.allocated') == 'scheduler'
    assert svc._resolve_source('training.observed.scheduler.job.dispatched') == 'scheduler'
    assert svc._resolve_source('training.observed.runner.exec.state_changed') == 'runner'
    assert svc._resolve_source('training.tensorboard.event.uploaded') == 'tensorboard'
    assert svc._resolve_source('training.tracking.run.started') == 'sdk'
    assert svc._resolve_source('training.checkpoint.created') == 'checkpoint'
    assert svc._resolve_source('unknown.event.type') == 'sdk'
    assert svc._resolve_source('') == 'sdk'
