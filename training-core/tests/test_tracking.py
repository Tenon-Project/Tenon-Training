"""Tracking 服务测试。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from django.utils import timezone

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _declared_submission_plugin(monkeypatch):
    """绑定声明式 Worker 插件到当前测试的调用上下文。

    Args:
        monkeypatch: pytest 猴子补丁夹具，测试结束后自动还原绑定。
    """
    return F.bind_declared_worker_plugin(monkeypatch)


def _tracking_service():
    """延迟导入 tracking 服务，避免插件加载前后的模块身份漂移。"""
    from backend.services import tracking
    return tracking


def _exceptions():
    """延迟导入异常类，保持与服务层同一模块实例。"""
    from backend import exceptions
    return exceptions


def _submitted_job(user_id: int = 701):
    """创建一个真实提交后的 TrainingJob。"""
    from backend.services.submission import SubmissionService

    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    result = SubmissionService.submit(
        F.actor(user_id),
        F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id),
    )
    TrainingJob = F.get_model('TrainingJob')
    return project, exp, TrainingJob.objects.get(id=result.job_id)


@pytest.mark.django_db(transaction=True)
def test_start_flush_and_end_tracking_run_writes_real_rows_and_outbox():
    """start/flush/end 应写入真实 tracking 表并生成 outbox 事件。"""
    project, exp, job = _submitted_job()
    dataset_version = F.make_dataset_version(project_id=project.id, created_by_id=701)
    actor = F.actor(701)
    tracking = _tracking_service()

    started = tracking.start_run(
        actor,
        str(project.id),
        str(exp.id),
        job_id=str(job.id),
        name='train-resnet',
        framework='pytorch',
        params={'lr': 0.01, 'batch_size': 32},
        tags={'stage': 'dev'},
        input_datasets=[{'dataset_version_id': str(dataset_version.id), 'role': 'train'}],
        offline_resume_key='resume-key-1',
        issue_token=True,
    )

    assert started['status'] == 'running'
    assert started['tracking_token']['token'].startswith('smt_')

    flushed = tracking.flush_run(
        actor,
        str(started['id']),
        batch_id='batch-1',
        metrics=[
            {'name': 'loss', 'value': '0.8', 'step': 1},
            {'name': 'accuracy', 'value': '0.7', 'step': 1, 'rank': 0},
        ],
        tags={'framework': 'torch'},
    )

    assert flushed['metrics_created'] == 2
    assert flushed['tags_changed'] == 1

    replay = tracking.flush_run(
        actor,
        str(started['id']),
        batch_id='batch-1',
        metrics=[
            {'name': 'loss', 'value': '0.8', 'step': 1},
            {'name': 'accuracy', 'value': '0.7', 'step': 1, 'rank': 0},
        ],
        tags={'framework': 'torch'},
    )
    assert replay['idempotency_replay'] is True

    ended = tracking.end_run(actor, str(started['id']), status='finished')
    assert ended['status'] == 'finished'
    assert ended['ended_at'] is not None

    TrackingRun = F.get_model('TrackingRun')
    TrackingParam = F.get_model('TrackingParam')
    TrackingMetricSample = F.get_model('TrackingMetricSample')
    TrackingInputDataset = F.get_model('TrackingInputDataset')
    TrackingTokenGrant = F.get_model('TrackingTokenGrant')
    TrainingJobMetric = F.get_model('TrainingJobMetric')
    JobOutboxEvent = F.get_model('JobOutboxEvent')

    run = TrackingRun.objects.get(id=started['id'])
    assert run.framework == 'pytorch'
    assert TrackingParam.objects.filter(run_id=run.id).count() == 2
    assert TrackingMetricSample.objects.filter(run_id=run.id).count() == 2
    assert TrackingInputDataset.objects.filter(run_id=run.id).count() == 1
    assert TrainingJobMetric.objects.filter(job_id=job.id, name='loss', step=1).exists()
    token_row = TrackingTokenGrant.objects.get(run_id=run.id)
    assert token_row.token_hash
    assert started['tracking_token']['token'] not in token_row.token_hash
    event_types = set(JobOutboxEvent.objects.filter(aggregate_id=run.id).values_list('event_type', flat=True))
    assert {
        'training.tracking.run.started',
        'training.tracking.batch.ingested',
        'training.tracking.run.ended',
    } <= event_types


@pytest.mark.django_db(transaction=True)
def test_tracking_token_ingest_is_hash_only_and_idempotent():
    """SDK token ingest 应只依赖 hash grant，并按 batch_id 幂等。"""
    project, exp, job = _submitted_job(711)
    actor = F.actor(711)
    tracking = _tracking_service()
    started = tracking.start_run(
        actor,
        str(project.id),
        str(exp.id),
        job_id=str(job.id),
        issue_token=True,
    )
    token = str(started['tracking_token']['token'])

    first = tracking.ingest_batch_with_token(
        token,
        batch_id='sdk-batch-1',
        metrics=[{'name': 'map50', 'value': '0.42', 'step': 10, 'source': 'framework'}],
        tags={'framework': 'yolo'},
    )
    second = tracking.ingest_batch_with_token(
        token,
        batch_id='sdk-batch-1',
        metrics=[{'name': 'map50', 'value': '0.42', 'step': 10, 'source': 'framework'}],
        tags={'framework': 'yolo'},
    )

    assert first['metrics_created'] == 1
    assert second['idempotency_replay'] is True

    TrackingTokenGrant = F.get_model('TrackingTokenGrant')
    grant = TrackingTokenGrant.objects.get(run_id=started['id'])
    assert grant.token_hash != token
    with pytest.raises(_exceptions().Forbidden):
        tracking.ingest_batch_with_token('smt_invalid', batch_id='x')


@pytest.mark.django_db(transaction=True)
def test_tracking_token_uploads_artifact_and_binds_run(monkeypatch):
    """SDK artifact token 应通过预签名上传后登记产物并绑定 run。"""
    project, exp, job = _submitted_job(715)
    actor = F.actor(715)
    tracking = _tracking_service()
    started = tracking.start_run(
        actor,
        str(project.id),
        str(exp.id),
        job_id=str(job.id),
        issue_token=True,
    )
    token = str(started['tracking_token']['token'])
    from backend.services import artifacts

    calls: list[tuple[str, int, str, int]] = []

    class _Storage:
        """记录预签名 PUT 参数的假对象存储。"""

        def presigned_put(self, key: str, *, expires_seconds: int, content_type: str, max_size_bytes: int):
            """返回测试用预签名 PUT 响应。"""
            calls.append((key, expires_seconds, content_type, max_size_bytes))
            return {
                'url': f'https://s3.test/{key}',
                'headers': {'Content-Type': content_type},
                'expires_at': expires_seconds,
                'max_size_bytes': max_size_bytes,
                'content_type': content_type,
            }

    monkeypatch.setattr(artifacts, '_artifact_storage', lambda: _Storage())

    prepared = tracking.prepare_artifact_upload_with_token(
        token,
        run_id=str(started['id']),
        file_name='model.pt',
        artifact_type='model',
        content_type='application/octet-stream',
        size_bytes=128,
        logical_path='models/model.pt',
    )

    assert prepared['object_key'].startswith(f'artifacts/{project.id}/{job.id}/{started["id"]}/')
    assert prepared['presigned_put_url'].startswith('https://s3.test/artifacts/')
    assert calls[0][2:] == ('application/octet-stream', 128)

    completed = tracking.complete_artifact_upload_with_token(
        token,
        run_id=str(started['id']),
        object_key=str(prepared['object_key']),
        artifact_type='model',
        name='model.pt',
        size_bytes=128,
        sha256='a' * 64,
        content_type='application/octet-stream',
        logical_path='models/model.pt',
        metadata={'framework': 'torch'},
    )

    assert completed['artifact']['source'] == 'sdk'
    assert completed['artifact_refs_created'] == 1
    TrainingArtifact = F.get_model('TrainingArtifact')
    TrackingArtifactRef = F.get_model('TrackingArtifactRef')
    artifact = TrainingArtifact.objects.get(id=completed['artifact']['id'])
    assert artifact.job_id == job.id
    assert artifact.metadata_json['framework'] == 'torch'
    assert artifact.metadata_json['run_id'] == str(started['id'])
    ref = TrackingArtifactRef.objects.get(run_id=started['id'], artifact_id=artifact.id)
    assert ref.logical_path == 'models/model.pt'


@pytest.mark.django_db(transaction=True)
def test_tracking_artifact_upload_rejects_token_without_artifact_scope():
    """缺少 artifact:write scope 的 token 不能准备 artifact 上传。"""
    project, exp, job = _submitted_job(716)
    actor = F.actor(716)
    tracking = _tracking_service()
    started = tracking.start_run(actor, str(project.id), str(exp.id), job_id=str(job.id))
    token = tracking.issue_tracking_token(
        actor,
        str(started['id']),
        scopes=('tracking:write',),
    )

    with pytest.raises(_exceptions().Forbidden):
        tracking.prepare_artifact_upload_with_token(
            str(token['token']),
            run_id=str(started['id']),
            file_name='model.pt',
        )


@pytest.mark.django_db(transaction=True)
def test_tracking_batch_rejects_same_batch_id_with_different_payload():
    """相同 batch_id 的不同 payload 必须冲突，避免重放覆盖。"""
    project, exp, _job = _submitted_job(721)
    actor = F.actor(721)
    tracking = _tracking_service()
    started = tracking.start_run(actor, str(project.id), str(exp.id))

    tracking.flush_run(
        actor,
        str(started['id']),
        batch_id='dup',
        metrics=[{'name': 'loss', 'value': '1.0', 'step': 1}],
    )
    with pytest.raises(_exceptions().Conflict):
        tracking.flush_run(
            actor,
            str(started['id']),
            batch_id='dup',
            metrics=[{'name': 'loss', 'value': '0.9', 'step': 1}],
        )


@pytest.mark.django_db(transaction=True)
def test_tracking_rejects_cross_project_dataset_lineage():
    """输入数据 lineage 必须限制在 run 所属项目内。"""
    project, exp, _job = _submitted_job(731)
    other_project = F.make_project(owner_user_id=732, pool_total='100')
    other_dataset = F.make_dataset_version(project_id=other_project.id, created_by_id=732)
    actor = F.actor(731)
    tracking = _tracking_service()
    started = tracking.start_run(actor, str(project.id), str(exp.id))

    with pytest.raises(_exceptions().NotFound):
        tracking.flush_run(
            actor,
            str(started['id']),
            batch_id='bad-dataset',
            input_datasets=[{'dataset_version_id': str(other_dataset.id), 'role': 'train'}],
        )


@pytest.mark.django_db(transaction=True)
def test_non_member_cannot_start_tracking_run():
    """非项目成员不能创建 TrackingRun。"""
    project, exp, _job = _submitted_job(741)
    with pytest.raises(_exceptions().IDORError):
        _tracking_service().start_run(F.actor(742), str(project.id), str(exp.id))


@pytest.mark.django_db(transaction=True)
def test_runner_plugin_api_creates_attempt_run_and_token():
    """Runner plugin_api 应创建 attempt、run 和短期 token。"""
    _project, _exp, job = _submitted_job(751)
    tracking = _tracking_service()

    with F.sdk_call_context(
        caller_plugin_id='training-runner-docker',
        callable_name='training.tracking.start_run_for_job',
    ):
        result = tracking.api_start_run_for_job(
            str(job.id),
            runner_exec_handle='container-1',
            runner_kind='docker',
            framework='lightning',
        )

    assert result['source'] == 'runner'
    assert result['framework'] == 'lightning'
    assert result['tracking_token']['token'].startswith('smt_')
    assert result['attempt']['runner_exec_handle'] == 'container-1'

    TrainingJobAttempt = F.get_model('TrainingJobAttempt')
    TrackingRun = F.get_model('TrackingRun')
    assert TrainingJobAttempt.objects.filter(job_id=job.id, attempt_no=1).exists()
    assert TrackingRun.objects.filter(job_id=job.id, attempt_id=result['attempt']['id']).exists()


@pytest.mark.django_db(transaction=True)
def test_scheduler_plugin_api_updates_attempt_lifecycle_fields():
    """Scheduler plugin_api 应回写 attempt 时间戳、退出码和分配信息。"""
    _project, _exp, job = _submitted_job(752)
    tracking = _tracking_service()
    started_ts = int(timezone.now().timestamp()) - 30
    finished_ts = int(timezone.now().timestamp())

    with F.sdk_call_context(
        caller_plugin_id='training-scheduler',
        callable_name='training.tracking.update_attempt',
    ):
        result = tracking.api_update_attempt_lifecycle(
            str(job.id),
            state='failed',
            runner_exec_handle='venv-exec-752',
            runner_kind='venv',
            started_at_ts=started_ts,
            finished_at_ts=finished_ts,
            exit_code=137,
            failure_type='infrastructure',
            failure_reason='node lost',
            assigned_node_uuids=('node-a',),
            assigned_gpu_alloc_ids=('alloc-1', 'alloc-2'),
        )

    assert result['state'] == 'failed'
    assert result['runner_exec_handle'] == 'venv-exec-752'
    assert result['runner_kind'] == 'venv'
    assert result['started_at'] is not None
    assert result['finished_at'] is not None
    assert result['exit_code'] == 137
    assert result['failure_type'] == 'infrastructure'
    assert result['failure_reason'] == 'node lost'
    assert result['assigned_node_uuids'] == ['node-a']
    assert result['assigned_gpu_alloc_ids'] == ['alloc-1', 'alloc-2']


@pytest.mark.django_db(transaction=True)
def test_runner_execution_registry_is_idempotent_and_caller_scoped():
    """持久恢复索引必须绑定任务派发，且 Docker/Venv 不能互相枚举。"""

    project, _exp, job = _submitted_job(753)
    tracking = _tracking_service()
    handle = f'dispatch-{"a" * 64}'
    tracking.ensure_attempt_for_job(
        F.actor(753),
        str(job.id),
        runner_exec_handle=handle,
        runner_kind='docker',
        assigned_node_uuids=('node-a',),
    )
    from backend.services.job_query import update_state

    update_state(
        caller_plugin_id='training-scheduler',
        job_id=str(job.id),
        new_state='allocating',
        runner_exec_handle=handle,
        runner_kind='docker',
        assigned_node_uuids=('node-a',),
        assigned_gpu_alloc_ids=('alloc-1',),
    )
    with F.sdk_call_context(
        caller_plugin_id='training-runner-docker',
        callable_name='training.runner.execution.register',
    ):
        first = tracking.api_register_runner_execution(
            job_id=str(job.id),
            exec_handle_id=handle,
            resource_id='container-a',
            node_uuid='node-a',
            runner_kind='docker',
        )
        replay = tracking.api_register_runner_execution(
            job_id=str(job.id),
            exec_handle_id=handle,
            resource_id='container-a',
            node_uuid='node-a',
            runner_kind='docker',
        )
        with pytest.raises(_exceptions().Conflict):
            tracking.api_register_runner_execution(
                job_id=str(job.id),
                exec_handle_id=handle,
                resource_id='container-forged',
                node_uuid='node-a',
                runner_kind='docker',
            )
    assert first['runner_resource_id'] == 'container-a'
    assert replay['runner_resource_id'] == 'container-a'

    update_state(
        caller_plugin_id='training-scheduler',
        job_id=str(job.id),
        new_state='dispatching',
    )
    with F.sdk_call_context(
        caller_plugin_id='training-runner-docker',
        callable_name='training.runner.execution.list_active',
    ):
        active_page = tracking.api_list_active_runner_executions()
    active = active_page['items']
    assert active_page['total'] == 1
    assert active_page['next_page'] is None
    assert active == [{
        'job_id': str(job.id),
        'project_id': str(project.id),
        'exec_handle_id': handle,
        'resource_id': 'container-a',
        'node_uuid': 'node-a',
        'runner_kind': 'docker',
        'runner_plugin_id': 'training-runner-docker',
        'started_at_ms': active[0]['started_at_ms'],
        'actor_context': {
            'user_id': 753,
            'service_caller_plugin_id': 'training-runner-docker',
        },
    }]
    assert active[0]['started_at_ms'] > 0

    with F.sdk_call_context(
        caller_plugin_id='training-runner-docker',
        callable_name='training.runner.execution.get',
    ):
        persisted = tracking.api_get_runner_execution(
            job_id=str(job.id), exec_handle_id=handle,
        )
    assert persisted == active[0]

    with F.sdk_call_context(
        caller_plugin_id='training-runner-venv',
        callable_name='training.runner.execution.list_active',
    ):
        assert tracking.api_list_active_runner_executions() == {
            'items': [], 'total': 0, 'next_page': None,
        }
    with F.sdk_call_context(
        caller_plugin_id='training-runner-venv',
        callable_name='training.runner.execution.get',
    ):
        assert tracking.api_get_runner_execution(
            job_id=str(job.id), exec_handle_id=handle,
        ) is None


def test_no_active_jobs_skips_stale_attempts(monkeypatch):
    tracking = _tracking_service()
    def empty(query):
        assert query.select == ('id',) and query.page_size == 1
        assert query.filters == (tracking.DataFilter('state', 'in', ('allocating', 'dispatching', 'running')),)
        return SimpleNamespace(total=0, records=())

    def repository(name):
        assert name == 'TrainingJob'
        return SimpleNamespace(list=empty)

    monkeypatch.setattr(tracking, '_data', lambda: SimpleNamespace(repository=repository))
    for kind in ('docker', 'venv'):
        with F.sdk_call_context(caller_plugin_id='training-runner-' + kind,
                                callable_name='training.runner.execution.list_active'):
            assert tracking.api_list_active_runner_executions() == {'items': [], 'total': 0, 'next_page': None}


def test_active_runner_execution_api_pages_beyond_500(monkeypatch):
    """验证活跃 Runner 执行列表 API 在超过 500 条时正确分页并返回真实 total。"""
    tracking = _tracking_service()
    now = timezone.now()
    rows = [SimpleNamespace(
        runner_resource_id=f'container-{index}',
        runner_exec_handle=f'exec-{index}',
        assigned_node_uuids_json=('node-a',),
        job_id=f'job-{index}',
        started_at=now,
    ) for index in range(501)]

    class _Repository:
        """假仓库：按页切片预置 attempt 行。"""

        def page(self, model, filters, *, ordering, page, page_size):
            """模拟按页取数，仅允许 TrainingJobAttempt 模型。"""
            assert model == 'TrainingJobAttempt'
            start = (page - 1) * page_size
            return tuple(rows[start:start + page_size]), len(rows)

    class _JobQueries:
        """假任务查询：按 ID 批量构造任务摘要。"""

        def __init__(self, data):
            """吸收数据上下文参数（测试内不使用）。"""
            pass

        def get_many(self, job_ids):
            """批量返回与 job_ids 对应的任务摘要映射。"""
            return {
                job_id: SimpleNamespace(
                    id=job_id,
                    project_id='project-a',
                    state='running',
                    runner_kind='docker',
                    runner_exec_handle=f'exec-{int(job_id.removeprefix("job-"))}',
                    assigned_node_uuids=('node-a',),
                    submitted_by_user_id=7,
                    repro_bundle={},
                )
                for job_id in job_ids
            }

    monkeypatch.setattr(tracking, '_repo', lambda source=None: _Repository())
    active = SimpleNamespace(list=lambda query: SimpleNamespace(total=501, records=(object(),)))
    monkeypatch.setattr(tracking, '_data', lambda: SimpleNamespace(repository=lambda name: active))
    monkeypatch.setattr(tracking, 'JobQueryRepository', _JobQueries)
    with F.sdk_call_context(
        caller_plugin_id='training-runner-docker',
        callable_name='training.runner.execution.list_active',
    ):
        first = tracking.api_list_active_runner_executions(page=1, page_size=500)
        second = tracking.api_list_active_runner_executions(page=2, page_size=500)

    assert len(first['items']) == 500
    assert first['total'] == 501
    assert first['next_page'] == 2
    assert [item['exec_handle_id'] for item in second['items']] == ['exec-500']
    assert second['total'] == 501
    assert second['next_page'] is None


def _make_tracking_run(tracking, actor, project, exp, *, index: int) -> dict[str, object]:
    """创建一条 running 状态 TrackingRun（分页测试用）。"""
    return tracking.start_run(
        actor,
        str(project.id),
        str(exp.id),
        name=f'page-test-{index:02d}',
        framework='pytorch',
    )


@pytest.mark.django_db(transaction=True)
def test_list_runs_page_returns_real_pages_and_true_total():
    """命中总数超过声明单页上限时不抛错，逐页返回真实数据与真实 total。

    回归：list_project_runs 曾复用有界单页 repo.list()，total 超上限抛 ValueError（API 500）。
    """
    tracking = _tracking_service()
    project = F.make_project(owner_user_id=701)
    exp = F.make_experiment(project_id=project.id, created_by_id=701)
    actor = F.actor(701)

    all_ids = {
        str(_make_tracking_run(tracking, actor, project, exp, index=i)['id'])
        for i in range(25)
    }
    assert len(all_ids) == 25

    first, total = tracking.list_runs_page(actor, str(project.id), page=1, page_size=20)
    assert total == 25
    assert len(first) == 20
    first_ids = {row['id'] for row in first}
    assert first_ids <= all_ids

    second, total_second = tracking.list_runs_page(actor, str(project.id), page=2, page_size=20)
    assert total_second == 25
    assert len(second) == 5
    second_ids = {row['id'] for row in second}
    assert not (first_ids & second_ids)
    assert first_ids | second_ids == all_ids


@pytest.mark.django_db(transaction=True)
def test_list_runs_page_out_of_range_page_returns_empty_with_total():
    """越界页返回空数据但 total 保持真实命中数；page ≤ 0 归一为第 1 页。"""
    tracking = _tracking_service()
    project = F.make_project(owner_user_id=701)
    exp = F.make_experiment(project_id=project.id, created_by_id=701)
    actor = F.actor(701)

    for i in range(3):
        _make_tracking_run(tracking, actor, project, exp, index=i)

    rows, total = tracking.list_runs_page(actor, str(project.id), page=99, page_size=20)
    assert rows == []
    assert total == 3

    clamped, total_clamped = tracking.list_runs_page(actor, str(project.id), page=0, page_size=20)
    assert total_clamped == 3
    assert len(clamped) == 3


@pytest.mark.django_db(transaction=True)
def test_list_runs_page_clamps_huge_page_size_and_applies_filters():
    """超大 page_size 被截断且不抛错；experiment_id / status 过滤生效。"""
    tracking = _tracking_service()
    project = F.make_project(owner_user_id=701)
    exp = F.make_experiment(project_id=project.id, created_by_id=701)
    other_exp = F.make_experiment(project_id=project.id, created_by_id=701)
    actor = F.actor(701)

    for i in range(25):
        _make_tracking_run(tracking, actor, project, exp, index=i)
    for i in range(3):
        _make_tracking_run(tracking, actor, project, other_exp, index=i)

    # page_size=10000 截断到 200，不得抛错；全部 28 条命中
    rows, total = tracking.list_runs_page(actor, str(project.id), page=1, page_size=10_000)
    assert total == 28
    assert len(rows) == 28

    # 实验过滤只命中本实验
    filtered, total_filtered = tracking.list_runs_page(
        actor, str(project.id), experiment_id=str(exp.id), page=1, page_size=200,
    )
    assert total_filtered == 25
    assert all(row['experiment_id'] == str(exp.id) for row in filtered)

    # status 过滤：全部 running 时命中 28，finished 命中 0
    _, total_running = tracking.list_runs_page(actor, str(project.id), status='running')
    assert total_running == 28
    finished, total_finished = tracking.list_runs_page(actor, str(project.id), status='finished')
    assert finished == []
    assert total_finished == 0


@pytest.mark.django_db(transaction=True)
def test_list_runs_page_rejects_non_member_actor():
    """非项目成员 actor 被拒绝（IDOR 防护）。"""
    tracking = _tracking_service()
    project = F.make_project(owner_user_id=701)

    with pytest.raises(_exceptions().IDORError):
        tracking.list_runs_page(F.actor(999), str(project.id), page=1, page_size=20)


@pytest.mark.django_db(transaction=True)
def test_list_runs_bounded_single_page_raises_beyond_limit():
    """锁定 list_runs 有界单页契约：命中总数超 limit 抛 ValueError（防止静默漂移为分页语义）。"""
    tracking = _tracking_service()
    project = F.make_project(owner_user_id=701)
    exp = F.make_experiment(project_id=project.id, created_by_id=701)
    actor = F.actor(701)

    for i in range(25):
        _make_tracking_run(tracking, actor, project, exp, index=i)

    with pytest.raises(ValueError, match='声明查询超过'):
        tracking.list_runs(actor, str(project.id), limit=20)

    # limit 覆盖总数时正常返回全部
    rows = tracking.list_runs(actor, str(project.id), limit=100)
    assert len(rows) == 25
