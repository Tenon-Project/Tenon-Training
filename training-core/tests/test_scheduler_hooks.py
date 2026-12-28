"""scheduler_hooks 测试 — 调度器域事件观测处理器（2026-12 调度器并入 core 后为进程内事件）。"""

import uuid

import pytest
from src.plugin_sdk.events import PluginEvent

import training_core_test_factories as F

from backend.services.scheduler_hooks import (
    _extract_aggregate_id,
    _record_observation,
    on_gpu_allocated,
    on_job_cancelled,
    on_job_terminal,
    on_job_dispatched,
    on_runner_cleanup_completed,
    on_runner_cleanup_failed,
    on_runner_heartbeat,
    on_runner_state_changed,
)
from backend.services import _common as _C


@pytest.fixture(autouse=True)
def _declared_plugin(monkeypatch):
    """绑定声明式 Worker 插件到当前测试的调用上下文。

    Args:
        monkeypatch: pytest 猴子补丁夹具，测试结束后自动还原绑定。
    """
    return F.bind_declared_worker_plugin(monkeypatch)


class TestExtractAggregateId:
    def test_prefers_job_id(self):
        """验证提取聚合 ID 时优先使用 job_id。"""
        result = _extract_aggregate_id({'job_id': 'abc', 'aggregate_id': 'def', 'id': 'ghi'})
        assert result == 'abc'

    def test_falls_back_to_aggregate_id(self):
        """验证缺少 job_id 时回退使用 aggregate_id。"""
        result = _extract_aggregate_id({'aggregate_id': 'def', 'id': 'ghi'})
        assert result == 'def'

    def test_falls_back_to_id(self):
        """验证前两者均缺失时回退使用 id。"""
        result = _extract_aggregate_id({'id': 'ghi'})
        assert result == 'ghi'

    def test_generates_uuid_when_empty(self):
        """验证空映射时生成随机 UUID 作为聚合 ID。"""
        result = _extract_aggregate_id({})
        assert isinstance(result, uuid.UUID)

    def test_generates_uuid_when_not_mapping(self):
        """验证非映射载荷时生成随机 UUID 作为聚合 ID。"""
        result = _extract_aggregate_id('not-a-mapping')
        assert isinstance(result, uuid.UUID)


@pytest.mark.django_db(transaction=True)
@pytest.mark.django_db(transaction=True)
class TestRecordObservation:
    def test_creates_outbox_row(self):
        """验证有效观测写入 outbox 行且事件类型带 training.observed 前缀。"""
        JobOutboxEvent = F.get_model('JobOutboxEvent')
        JobOutboxEvent.objects.all().delete()  # 清理前序测试的残留数据
        _record_observation('training.scheduler.gpu.allocated', {'job_id': '11111111-1111-1111-1111-111111111111', 'project_id': '11111111-1111-1111-1111-111111111111'})
        rows = list(JobOutboxEvent.objects.all())
        assert len(rows) == 1
        assert rows[0].event_type == 'training.observed.scheduler.gpu.allocated'
        assert str(rows[0].aggregate_id) == '11111111-1111-1111-1111-111111111111'

    def test_skips_when_no_aggregate(self):
        """验证缺少聚合 ID 的观测被跳过、不落 outbox。"""
        JobOutboxEvent = F.get_model('JobOutboxEvent')
        before = JobOutboxEvent.objects.count()
        _record_observation('training.scheduler.gpu.allocated', {'project_id': '11111111-1111-1111-1111-111111111111'})
        after = JobOutboxEvent.objects.count()
        assert after == before

    def test_skips_when_not_mapping(self):
        """验证非映射载荷的观测被跳过、不落 outbox。"""
        JobOutboxEvent = F.get_model('JobOutboxEvent')
        before = JobOutboxEvent.objects.count()
        _record_observation('training.scheduler.gpu.allocated', 'not-a-mapping')
        after = JobOutboxEvent.objects.count()
        assert after == before

    def test_enqueues_observability_materialization_after_valid_observation(self, _declared_plugin):
        """验证有效观测后以幂等键入队任务可观测性物化任务。"""
        _record_observation(
            'runner.exec.state_changed',
            {
                'job_id': '11111111-1111-1111-1111-111111111111',
                'project_id': '11111111-1111-1111-1111-111111111111',
            },
        )

        assert _declared_plugin.enqueued_tasks == [(
            'default',
            'training_core.materialize_job_observability',
            {
                'job_id': '11111111-1111-1111-1111-111111111111',
                'reason': 'hook.runner.exec.state_changed',
            },
            'job-observability:11111111-1111-1111-1111-111111111111:hook.runner.exec.state_changed',
        )]


@pytest.mark.django_db(transaction=True)
class TestObservationHooks:
    def test_on_gpu_allocated(self):
        """验证 GPU 分配观测钩子返回 observed 并写入对应 outbox 事件。"""
        result = on_gpu_allocated(job_id='11111111-1111-1111-1111-111111111111', project_id='11111111-1111-1111-1111-111111111111')
        assert result == {'observed': True}
        JobOutboxEvent = F.get_model('JobOutboxEvent')
        assert JobOutboxEvent.objects.filter(event_type='training.observed.scheduler.gpu.allocated').exists()

    def test_on_job_dispatched(self):
        """验证任务派发观测钩子写入 dispatched 事件。"""
        result = on_job_dispatched(job_id='11111111-1111-1111-1111-111111111111', project_id='11111111-1111-1111-1111-111111111111')
        assert result == {'observed': True}
        JobOutboxEvent = F.get_model('JobOutboxEvent')
        assert JobOutboxEvent.objects.filter(event_type='training.observed.scheduler.job.dispatched').exists()

    def test_on_runner_state_changed(self):
        """验证 Runner 状态变更观测钩子写入 state_changed 事件。"""
        result = on_runner_state_changed(job_id='11111111-1111-1111-1111-111111111111', project_id='11111111-1111-1111-1111-111111111111')
        assert result == {'observed': True}
        JobOutboxEvent = F.get_model('JobOutboxEvent')
        assert JobOutboxEvent.objects.filter(event_type='training.observed.runner.exec.state_changed').exists()

    def test_on_runner_cleanup_completed(self):
        """验证 Runner 清理完成观测钩子写入 cleanup.completed 事件。"""
        result = on_runner_cleanup_completed(
            job_id='11111111-1111-1111-1111-111111111111',
            project_id='11111111-1111-1111-1111-111111111111',
            runner_kind='docker',
        )
        assert result == {'observed': True}
        JobOutboxEvent = F.get_model('JobOutboxEvent')
        assert JobOutboxEvent.objects.filter(
            event_type='training.observed.runner.cleanup.completed',
        ).exists()

    def test_on_runner_cleanup_failed(self):
        """验证 Runner 清理失败观测钩子写入 cleanup.failed 事件并携带错误码。"""
        result = on_runner_cleanup_failed(
            job_id='11111111-1111-1111-1111-111111111111',
            project_id='11111111-1111-1111-1111-111111111111',
            runner_kind='venv',
            error_code='runner.cleanup_failed',
        )
        assert result == {'observed': True}
        JobOutboxEvent = F.get_model('JobOutboxEvent')
        assert JobOutboxEvent.objects.filter(
            event_type='training.observed.runner.cleanup.failed',
        ).exists()

    def test_on_runner_heartbeat(self):
        """验证 Runner 心跳钩子不写观察事件、无 resource 时不产生资源样本入队。"""
        JobOutboxEvent = F.get_model('JobOutboxEvent')
        before = JobOutboxEvent.objects.count()
        result = on_runner_heartbeat(job_id='11111111-1111-1111-1111-111111111111', project_id='11111111-1111-1111-1111-111111111111')
        # 心跳不写观察事件；未携带 resource 时不产生资源样本入队。
        assert result == {'observed': True, 'resource_enqueued': False}
        # 心跳不记录 observation
        after = JobOutboxEvent.objects.count()
        assert after == before


def _setup_pipeline():
    """创建含两个步骤的最小流水线用于钩子测试。

    返回 (pipeline_id, project_id, experiment_id)：触发运行必须归属实验，
    步骤 job spec 必须引用环境版本才能真实派发。
    """
    from backend.services.pipeline import create_pipeline
    project, exp, env = F.make_dispatch_ready_project(1)
    spec = {'entrypoint': 'step.py', 'env_preset_version_id': str(env.id)}
    result = create_pipeline(
        actor_user_id=1,
        project_id=str(project.id),
        name='Hook Pipeline',
        steps=[
            {'step_key': 'preprocess', 'name': '预处理', 'job_spec_json': dict(spec), 'order_index': 0},
            {'step_key': 'train', 'name': '训练', 'job_spec_json': dict(spec), 'order_index': 1},
        ],
        edges=[
            {'from_step_key': 'preprocess', 'to_step_key': 'train'},
        ],
    )
    return result['pipeline_id'], str(project.id), str(exp.id)


@pytest.mark.django_db(transaction=True)
class TestOnJobCompletedPipeline:
    def test_advances_pipeline_step(self):
        """验证任务完成终态事件推进流水线步骤：当前步置 completed 且下游步被解锁重派为 running。"""
        from backend.services.pipeline import trigger_pipeline_run, get_pipeline
        pipeline_id, project_id, exp_id = _setup_pipeline()
        run = trigger_pipeline_run(
            actor_user_id=1, pipeline_id=pipeline_id, experiment_id=exp_id)
        # 模拟 preprocess 步骤已被分配 job_id
        PipelineStepRun = F.get_model('PipelineStepRun')
        PipelineStep = F.get_model('PipelineStep')
        steps = list(PipelineStep.objects.filter(pipeline_id=pipeline_id))
        step_id = str(steps[0].id)
        job_id = str(PipelineStepRun.objects.get(pipeline_run_id=run['run_id'], pipeline_step_id=step_id).job_id)
        F.get_model('TrainingJob').objects.filter(pk=job_id).update(state='completed')

        result = on_job_terminal(PluginEvent(name='training.scheduler.job.completed', source_plugin='training-core', data={
            'job_id': job_id, 'state': 'completed', 'released_allocations': 1, 'actual_gpu_hours': '0.1'}))
        assert result == {'observed': True}

        # 流水线步骤应置 completed，下游步骤解除阻塞
        step_runs = list(PipelineStepRun.objects.filter(pipeline_run_id=run['run_id']))
        states = {str(sr.pipeline_step_id): sr.state for sr in step_runs}
        assert states[step_id] == 'completed'
        # train 步骤解除阻塞并以运行触发者身份重新派发（running）
        train_step_id = str(steps[1].id)
        assert states[train_step_id] == 'running'


@pytest.mark.django_db(transaction=True)
class TestOnJobFailedPipeline:
    def test_fails_pipeline_step(self):
        """验证任务失败终态事件将流水线步骤置为 failed。"""
        from backend.services.pipeline import trigger_pipeline_run
        pipeline_id, project_id, exp_id = _setup_pipeline()
        run = trigger_pipeline_run(
            actor_user_id=1, pipeline_id=pipeline_id, experiment_id=exp_id)
        PipelineStepRun = F.get_model('PipelineStepRun')
        PipelineStep = F.get_model('PipelineStep')
        steps = list(PipelineStep.objects.filter(pipeline_id=pipeline_id))
        step_id = str(steps[0].id)
        job_id = str(PipelineStepRun.objects.get(pipeline_run_id=run['run_id'], pipeline_step_id=step_id).job_id)
        F.get_model('TrainingJob').objects.filter(pk=job_id).update(state='failed')

        result = on_job_terminal(PluginEvent(name='training.scheduler.job.failed', source_plugin='training-core', data={
            'job_id': job_id, 'state': 'failed', 'released_allocations': 1, 'actual_gpu_hours': '0.1'}))
        assert result == {'observed': True}

        sr = PipelineStepRun.objects.get(pipeline_run_id=run['run_id'], pipeline_step_id=step_id)
        assert sr.state == 'failed'


@pytest.mark.django_db(transaction=True)
class TestOnJobCancelledPipeline:
    def test_cancels_pipeline_step(self):
        """验证任务取消事件将流水线步骤置为 failed（取消映射为 failed）。"""
        from backend.services.pipeline import trigger_pipeline_run
        pipeline_id, project_id, exp_id = _setup_pipeline()
        run = trigger_pipeline_run(
            actor_user_id=1, pipeline_id=pipeline_id, experiment_id=exp_id)
        PipelineStepRun = F.get_model('PipelineStepRun')
        PipelineStep = F.get_model('PipelineStep')
        steps = list(PipelineStep.objects.filter(pipeline_id=pipeline_id))
        step_id = str(steps[0].id)
        job_id = str(uuid.uuid4())
        PipelineStepRun.objects.filter(pipeline_run_id=run['run_id'], pipeline_step_id=step_id).update(job_id=job_id)

        result = on_job_cancelled(job_id=job_id, project_id=project_id)
        assert result == {'observed': True}

        # 步骤应为 failed（流水线中取消映射为 failed）
        sr = PipelineStepRun.objects.get(pipeline_run_id=run['run_id'], pipeline_step_id=step_id)
        assert sr.state == 'failed'
