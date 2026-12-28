"""流水线条件分支测试。

测试条件分支的设置、评估和推进行为。
"""
import pytest

from training_core_test_factories import (
    actor,
    bind_declared_worker_plugin,
    get_model,
    make_dispatch_ready_project,
)


def _spec(env) -> dict:
    """可真实派发的步骤 job spec（含环境版本引用）。"""
    return {'entrypoint': 'step.py', 'env_preset_version_id': str(env.id)}


@pytest.fixture(autouse=True)
def declared_pipeline_data(monkeypatch):
    """为每个用例绑定声明式数据上下文的 worker 插件。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。
    """
    bind_declared_worker_plugin(monkeypatch)


@pytest.mark.django_db(transaction=True, reset_sequences=True)
class TestEvaluateCondition:
    """条件评估测试。"""

    def test_always_true(self):
        """always 类型始终为 True。"""
        from backend.services.pipeline import evaluate_condition

        assert evaluate_condition('always', '', {}) is True
        assert evaluate_condition('always', '', {'status': 'failed'}) is True

    def test_on_success_completed(self):
        """on_success 条件在步骤状态为 completed 时判定为真。"""
        from backend.services.pipeline import evaluate_condition

        assert evaluate_condition('on_success', '', {'status': 'completed'}) is True

    def test_on_success_failed(self):
        """on_success 条件在步骤状态为 failed 时判定为假。"""
        from backend.services.pipeline import evaluate_condition

        assert evaluate_condition('on_success', '', {'status': 'failed'}) is False

    def test_on_failure_failed(self):
        """on_failure 条件在步骤状态为 failed 时判定为真。"""
        from backend.services.pipeline import evaluate_condition

        assert evaluate_condition('on_failure', '', {'status': 'failed'}) is True

    def test_on_failure_completed(self):
        """on_failure 条件在步骤状态为 completed 时判定为假。"""
        from backend.services.pipeline import evaluate_condition

        assert evaluate_condition('on_failure', '', {'status': 'completed'}) is False

    def test_expr_equal_true(self):
        """表达式 == 匹配时为 True。"""
        from backend.services.pipeline import evaluate_condition

        ctx = {'accuracy': '0.95'}
        assert evaluate_condition('expr', 'accuracy == "0.95"', ctx) is True

    def test_expr_equal_false(self):
        """表达式 == 不匹配时为 False。"""
        from backend.services.pipeline import evaluate_condition

        ctx = {'accuracy': '0.90'}
        assert evaluate_condition('expr', 'accuracy == "0.95"', ctx) is False

    def test_expr_not_equal_true(self):
        """表达式 != 不匹配时为 True。"""
        from backend.services.pipeline import evaluate_condition

        ctx = {'status': 'failed'}
        assert evaluate_condition('expr', 'status != "completed"', ctx) is True

    def test_expr_not_equal_false(self):
        """表达式 != 匹配时为 False。"""
        from backend.services.pipeline import evaluate_condition

        ctx = {'status': 'completed'}
        assert evaluate_condition('expr', 'status != "completed"', ctx) is False

    def test_expr_empty_returns_true(self):
        """空表达式返回 True。"""
        from backend.services.pipeline import evaluate_condition

        assert evaluate_condition('expr', '', {}) is True

    def test_expr_key_existence(self):
        """无操作符表达式检查键存在性。"""
        from backend.services.pipeline import evaluate_condition

        assert evaluate_condition('expr', 'has_gpu', {'has_gpu': True}) is True
        assert evaluate_condition('expr', 'has_gpu', {}) is False

    def test_single_quotes(self):
        """表达式支持单引号。"""
        from backend.services.pipeline import evaluate_condition

        ctx = {'status': 'completed'}
        assert evaluate_condition('expr', "status == 'completed'", ctx) is True


@pytest.mark.django_db(transaction=True, reset_sequences=True)
class TestConditionalEdge:
    """条件分支 CRUD 测试。"""

    def _setup_pipeline(self, user_id=1):
        """创建带两个步骤的流水线，返回 (project, experiment, pipeline_id, step_ids)。"""
        from backend.services.pipeline import create_pipeline, get_pipeline

        project, exp, env = make_dispatch_ready_project(user_id)
        result = create_pipeline(
            user_id,
            project_id=str(project.id),
            name='cond-test-pipeline',
            steps=[
                {'step_key': 'train', 'name': '训练', 'job_spec_json': _spec(env), 'order_index': 0},
                {'step_key': 'evaluate', 'name': '评估', 'job_spec_json': _spec(env), 'order_index': 1},
            ],
            edges=[{'from_step_key': 'train', 'to_step_key': 'evaluate'}],
        )
        detail = get_pipeline(result['pipeline_id'])
        step_ids = {s['step_key']: s['step_id'] for s in detail['steps']}
        return project, exp, result['pipeline_id'], step_ids

    def test_set_conditional_edge(self):
        """创建条件分支。"""
        from backend.services.pipeline import set_conditional_edge

        project, exp, pipeline_id, step_ids = self._setup_pipeline()
        result = set_conditional_edge(
            pipeline_id=pipeline_id,
            from_step_id=step_ids['train'],
            to_step_id=step_ids['evaluate'],
            condition_type='on_success',
            priority=1,
        )
        assert result['condition_type'] == 'on_success'
        assert result['priority'] == 1

    def test_conditional_upsert(self):
        """同条件分支应更新而非重复创建。"""
        from backend.services.pipeline import get_conditionals, set_conditional_edge

        project, exp, pipeline_id, step_ids = self._setup_pipeline()
        set_conditional_edge(
            pipeline_id=pipeline_id,
            from_step_id=step_ids['train'],
            to_step_id=step_ids['evaluate'],
            condition_type='on_success',
        )
        set_conditional_edge(
            pipeline_id=pipeline_id,
            from_step_id=step_ids['train'],
            to_step_id=step_ids['evaluate'],
            condition_type='on_failure',
        )
        conds = get_conditionals(pipeline_id)
        assert len(conds) == 1
        assert conds[0]['condition_type'] == 'on_failure'

    def test_invalid_condition_type(self):
        """非法 condition_type 应抛出异常。"""
        from backend.services.pipeline import set_conditional_edge
        from backend.exceptions import ValidationError

        project, exp, pipeline_id, step_ids = self._setup_pipeline()
        with pytest.raises(ValidationError):
            set_conditional_edge(
                pipeline_id=pipeline_id,
                from_step_id=step_ids['train'],
                to_step_id=step_ids['evaluate'],
                condition_type='invalid',
            )

    def test_get_conditionals_ordered(self):
        """条件分支按优先级降序排列。"""
        from backend.services.pipeline import get_conditionals, set_conditional_edge

        project, exp, pipeline_id, step_ids = self._setup_pipeline()
        set_conditional_edge(
            pipeline_id=pipeline_id,
            from_step_id=step_ids['train'],
            to_step_id=step_ids['evaluate'],
            condition_type='on_success',
            priority=1,
        )
        set_conditional_edge(
            pipeline_id=pipeline_id,
            from_step_id=step_ids['train'],
            to_step_id=step_ids['evaluate'],
            condition_type='on_failure',
            priority=5,
        )
        conds = get_conditionals(pipeline_id)
        # upsert 意味着只有 1 条记录（同 from/to）
        assert len(conds) == 1

    def test_get_conditionals_empty(self):
        """无条件分支时返回空列表。"""
        from backend.services.pipeline import get_conditionals

        project, exp, pipeline_id, step_ids = self._setup_pipeline()
        conds = get_conditionals(pipeline_id)
        assert conds == []

    def test_advance_with_conditionals_excludes_skipped_downstream(self):
        """条件不满足时，下游步骤不得同时出现在 unblocked_steps。"""
        from backend.services.pipeline import (
            advance_with_conditionals,
            set_conditional_edge,
            trigger_pipeline_run,
        )

        project, exp, pipeline_id, step_ids = self._setup_pipeline()
        set_conditional_edge(
            pipeline_id=pipeline_id,
            from_step_id=step_ids['train'],
            to_step_id=step_ids['evaluate'],
            condition_type='on_success',
            priority=1,
        )
        run = trigger_pipeline_run(
            actor_user_id=1, pipeline_id=pipeline_id, experiment_id=str(exp.id))
        result = advance_with_conditionals(
            run_id=run['run_id'],
            completed_step_id=step_ids['train'],
            step_context={'status': 'failed'},
        )

        assert step_ids['evaluate'] in result['skipped_steps']
        assert step_ids['evaluate'] not in result['unblocked_steps']
        assert result['pipeline_state'] == 'completed'
        assert get_model('PipelineRun').objects.get(pk=run['run_id']).state == 'completed'

    def test_condition_failure_rolls_back_completion_then_reconcile_skips_branch(self, monkeypatch):
        """条件评估失败时步骤完成被整体回滚，后续对账把该分支标记为跳过。"""
        from backend.services import pipeline

        _, exp, pipeline_id, step_ids = self._setup_pipeline()
        pipeline.set_conditional_edge(pipeline_id=pipeline_id,
            from_step_id=step_ids['train'], to_step_id=step_ids['evaluate'],
            condition_type='on_failure')
        run = pipeline.trigger_pipeline_run(actor_user_id=1, pipeline_id=pipeline_id,
            experiment_id=str(exp.id))
        source = get_model('PipelineStepRun').objects.get(pipeline_run_id=run['run_id'],
            pipeline_step_id=step_ids['train'])
        get_model('TrainingJob').objects.filter(pk=source.job_id).update(state='completed')
        before = get_model('JobOutboxEvent').objects.count()
        with monkeypatch.context() as patch:
            def fail_condition(*args, **kwargs):
                """模拟条件评估不可用。

                Args:
                    *args: 未被使用的位置参数。
                    **kwargs: 未被使用的关键字参数。

                Raises:
                    RuntimeError: 固定抛出条件评估不可用错误。
                """
                raise RuntimeError('condition unavailable')
            patch.setattr(pipeline, 'evaluate_condition', fail_condition)
            with pytest.raises(RuntimeError, match='condition unavailable'):
                pipeline.advance_with_conditionals(run_id=run['run_id'],
                    completed_step_id=step_ids['train'], completed_job_id=str(source.job_id),
                    step_context={'status': 'completed'})
        source.refresh_from_db()
        assert source.state == 'running'
        assert get_model('PipelineStepRun').objects.get(pipeline_run_id=run['run_id'],
            pipeline_step_id=step_ids['evaluate']).state == 'waiting_deps'
        assert get_model('JobOutboxEvent').objects.count() == before
        pipeline.reconcile_stale_runs()
        target = get_model('PipelineStepRun').objects.get(pipeline_run_id=run['run_id'],
            pipeline_step_id=step_ids['evaluate'])
        assert target.state == 'skipped' and target.job_id is None
        assert get_model('TrainingJob').objects.count() == 1
        assert get_model('PipelineRun').objects.get(pk=run['run_id']).state == 'completed'

    @pytest.mark.parametrize('lost_event', [False, True])
    def test_event_and_reconcile_use_the_same_authoritative_exit_code(self, lost_event):
        """事件驱动与对账两条路径都依据权威退出码判定条件，结果一致。"""
        from backend.services import pipeline
        from backend.services.scheduler_hooks import on_job_terminal
        from src.plugin_sdk.events import PluginEvent

        _, exp, pipeline_id, step_ids = self._setup_pipeline()
        pipeline.set_conditional_edge(pipeline_id=pipeline_id,
            from_step_id=step_ids['train'], to_step_id=step_ids['evaluate'],
            condition_type='expr', condition_expr='exit_code == "0"')
        run = pipeline.trigger_pipeline_run(actor_user_id=1, pipeline_id=pipeline_id,
            experiment_id=str(exp.id))
        source = get_model('PipelineStepRun').objects.get(pipeline_run_id=run['run_id'],
            pipeline_step_id=step_ids['train'])
        get_model('TrainingJob').objects.filter(pk=source.job_id).update(state='completed', exit_code=0)
        if lost_event:
            pipeline.reconcile_stale_runs()
        else:
            on_job_terminal(PluginEvent(name='training.scheduler.job.completed', source_plugin='training-core',
                data={'job_id': str(source.job_id), 'state': 'completed',
                    'released_allocations': 1, 'actual_gpu_hours': '0.01'}))
        target = get_model('PipelineStepRun').objects.get(pipeline_run_id=run['run_id'],
            pipeline_step_id=step_ids['evaluate'])
        assert target.state == 'running' and target.job_id
        assert get_model('TrainingJob').objects.count() == 2
