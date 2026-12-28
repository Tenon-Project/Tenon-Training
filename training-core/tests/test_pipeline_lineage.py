"""流水线血缘与恢复测试。

测试数据血缘图查询和卡住运行的自动恢复。
"""
import uuid

import pytest

from training_core_test_factories import (
    actor,
    bind_declared_worker_plugin,
    get_model,
    make_dispatch_ready_project,
)


@pytest.fixture(autouse=True)
def declared_pipeline_data(monkeypatch):
    """为每个用例绑定声明式数据上下文的 worker 插件。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。
    """
    bind_declared_worker_plugin(monkeypatch)


def _spec(env) -> dict:
    """可真实派发的步骤 job spec。"""
    return {'entrypoint': 'step.py', 'env_preset_version_id': str(env.id)}


@pytest.mark.django_db(transaction=True, reset_sequences=True)
class TestPipelineLineage:
    """数据血缘测试。"""

    def _setup_pipeline(self, user_id=1):
        """创建含步骤和依赖边的流水线。"""
        from backend.services.pipeline import create_pipeline

        project, _, env = make_dispatch_ready_project(user_id)
        result = create_pipeline(
            user_id,
            project_id=str(project.id),
            name='lineage-pipeline',
            steps=[
                {'step_key': 'prepare', 'name': '准备', 'job_spec_json': _spec(env), 'order_index': 0},
                {'step_key': 'train', 'name': '训练', 'job_spec_json': _spec(env), 'order_index': 1},
                {'step_key': 'evaluate', 'name': '评估', 'job_spec_json': _spec(env), 'order_index': 2},
            ],
            edges=[
                {'from_step_key': 'prepare', 'to_step_key': 'train'},
                {'from_step_key': 'train', 'to_step_key': 'evaluate'},
            ],
        )
        return project, result['pipeline_id']

    def test_lineage_returns_nodes(self):
        """血缘图返回所有步骤节点。"""
        from backend.services.pipeline import get_pipeline_lineage

        project, pipeline_id = self._setup_pipeline()
        lineage = get_pipeline_lineage(pipeline_id)

        assert len(lineage['nodes']) == 3
        node_keys = [n['step_key'] for n in lineage['nodes']]
        assert 'prepare' in node_keys
        assert 'train' in node_keys
        assert 'evaluate' in node_keys

    def test_lineage_returns_dependency_edges(self):
        """血缘图返回依赖边。"""
        from backend.services.pipeline import get_pipeline_lineage

        project, pipeline_id = self._setup_pipeline()
        lineage = get_pipeline_lineage(pipeline_id)

        dep_edges = [e for e in lineage['edges'] if e['type'] == 'dependency']
        assert len(dep_edges) == 2

    def test_lineage_includes_conditional_edges(self):
        """血缘图包含条件分支边。"""
        from backend.services.pipeline import (
            create_pipeline, get_pipeline, get_pipeline_lineage, set_conditional_edge,
        )

        project, _, env = make_dispatch_ready_project(1)
        result = create_pipeline(
            1, project_id=str(project.id), name='cond-lineage-pipeline',
            steps=[
                {'step_key': 'a', 'name': 'A', 'job_spec_json': _spec(env), 'order_index': 0},
                {'step_key': 'b', 'name': 'B', 'job_spec_json': _spec(env), 'order_index': 1},
            ],
            edges=[{'from_step_key': 'a', 'to_step_key': 'b'}],
        )
        detail = get_pipeline(result['pipeline_id'])
        step_ids = {s['step_key']: s['step_id'] for s in detail['steps']}

        set_conditional_edge(
            pipeline_id=result['pipeline_id'],
            from_step_id=step_ids['a'],
            to_step_id=step_ids['b'],
            condition_type='on_success',
        )

        lineage = get_pipeline_lineage(result['pipeline_id'])
        cond_edges = [e for e in lineage['edges'] if e['type'] == 'conditional']
        assert len(cond_edges) == 1
        assert cond_edges[0]['condition_type'] == 'on_success'

    def test_lineage_with_run_id(self):
        """带 run_id 的血缘图包含运行状态。"""
        from backend.services.pipeline import (
            create_pipeline, get_pipeline_lineage, trigger_pipeline_run,
        )

        project, exp, env = make_dispatch_ready_project(1)
        result = create_pipeline(
            1, project_id=str(project.id), name='run-lineage-pipeline',
            steps=[{'step_key': 'train', 'name': '训练', 'job_spec_json': _spec(env)}],
        )

        run_result = trigger_pipeline_run(
            1, pipeline_id=result['pipeline_id'], experiment_id=str(exp.id))
        lineage = get_pipeline_lineage(result['pipeline_id'], run_id=run_result['run_id'])

        assert len(lineage['run_states']) > 0
        for state in lineage['run_states'].values():
            assert 'state' in state

    def test_lineage_pipeline_not_found(self):
        """不存在的流水线应抛出异常。"""
        from backend.services.pipeline import get_pipeline_lineage
        from backend.exceptions import NotFound

        with pytest.raises(NotFound):
            get_pipeline_lineage(str(uuid.uuid4()))

    def test_lineage_artifacts_linked_to_steps(self):
        """血缘图将 artifact 关联到步骤运行。"""
        from backend.services.pipeline import (
            create_pipeline, get_pipeline, get_pipeline_lineage, trigger_pipeline_run,
        )
        from backend.services._common import to_uuid_str

        project, exp, env = make_dispatch_ready_project(1)
        result = create_pipeline(
            1, project_id=str(project.id), name='art-lineage-pipeline',
            steps=[{'step_key': 'train', 'name': '训练', 'job_spec_json': _spec(env)}],
        )

        run_result = trigger_pipeline_run(
            1, pipeline_id=result['pipeline_id'], experiment_id=str(exp.id))

        # 查询 step_run 及其 job_id
        PipelineStepRun = get_model('PipelineStepRun')
        sr = PipelineStepRun.objects.filter(pipeline_run_id=run_result['run_id']).first()
        assert sr is not None

        if sr.job_id:
            TrainingArtifact = get_model('TrainingArtifact')
            TrainingArtifact.objects.create(
                id=uuid.uuid4(),
                project_id=project.id,
                experiment_id=exp.id,
                job_id=sr.job_id,
                artifact_type='checkpoint',
                name='model.pt',
                object_key='s3://bucket/model.pt',
                size_bytes=1024,
                sha256='a' * 64,
                content_type='application/octet-stream',
                source='runner',
                metadata_json={},
                created_by_user_id=1,
                created_by_plugin='training-runner-docker',
                deleted=False,
            )

            lineage = get_pipeline_lineage(result['pipeline_id'], run_id=run_result['run_id'])
            assert len(lineage['artifacts']) >= 1
            art = lineage['artifacts'][0]
            assert art['artifact_type'] == 'checkpoint'
            assert art['name'] == 'model.pt'
            assert art['size_bytes'] == 1024
            assert art['object_key'] == 's3://bucket/model.pt'


@pytest.mark.django_db(transaction=True, reset_sequences=True)
class TestReconcileStaleRuns:
    """卡住运行的自动恢复测试。"""

    def test_reconcile_all_terminal_completed(self):
        """所有步骤终态且无失败 -> run 标记 completed。"""
        from backend.services.pipeline import (
            create_pipeline, reconcile_stale_runs, trigger_pipeline_run,
        )
        from backend.services._common import to_uuid_str

        project, exp, env = make_dispatch_ready_project(1)
        result = create_pipeline(
            1, project_id=str(project.id), name='reconcile-pipeline',
            steps=[{'step_key': 'train', 'name': '训练', 'job_spec_json': _spec(env)}],
        )
        run_result = trigger_pipeline_run(
            1, pipeline_id=result['pipeline_id'], experiment_id=str(exp.id))

        # 手动将所有 step_run 标记为 completed
        PipelineStepRun = get_model('PipelineStepRun')
        PipelineStepRun.objects.filter(pipeline_run_id=run_result['run_id']).update(
            state='completed',
        )

        reconcile_result = reconcile_stale_runs()
        assert reconcile_result['reconciled_count'] >= 1

        PipelineRun = get_model('PipelineRun')
        run = PipelineRun.objects.get(id=run_result['run_id'])
        assert run.state == 'completed'

    def test_reconcile_all_terminal_with_failure(self):
        """有失败步骤 -> run 标记 failed。"""
        from backend.services.pipeline import (
            create_pipeline, reconcile_stale_runs, trigger_pipeline_run,
        )

        project, exp, env = make_dispatch_ready_project(1)
        result = create_pipeline(
            1, project_id=str(project.id), name='reconcile-fail-pipeline',
            steps=[{'step_key': 'train', 'name': '训练', 'job_spec_json': _spec(env)}],
        )
        run_result = trigger_pipeline_run(
            1, pipeline_id=result['pipeline_id'], experiment_id=str(exp.id))

        PipelineStepRun = get_model('PipelineStepRun')
        PipelineStepRun.objects.filter(pipeline_run_id=run_result['run_id']).update(
            state='failed',
        )

        reconcile_stale_runs()

        PipelineRun = get_model('PipelineRun')
        run = PipelineRun.objects.get(id=run_result['run_id'])
        assert run.state == 'failed'

    def test_reconcile_skips_non_terminal(self):
        """仍有非终态步骤时 run 不变。"""
        from backend.services.pipeline import (
            create_pipeline, reconcile_stale_runs, trigger_pipeline_run,
        )

        project, exp, env = make_dispatch_ready_project(1)
        result = create_pipeline(
            1, project_id=str(project.id), name='reconcile-skip-pipeline',
            steps=[{'step_key': 'train', 'name': '训练', 'job_spec_json': _spec(env)}],
        )
        run_result = trigger_pipeline_run(
            1, pipeline_id=result['pipeline_id'], experiment_id=str(exp.id))

        # step_run 仍为 pending/running -> 不应被 reconcile
        PipelineStepRun = get_model('PipelineStepRun')
        PipelineStepRun.objects.filter(pipeline_run_id=run_result['run_id']).update(
            state='running',
        )

        reconcile_result = reconcile_stale_runs()
        # 该 run 不应被 reconcile（有非终态步骤）
        PipelineRun = get_model('PipelineRun')
        run = PipelineRun.objects.get(id=run_result['run_id'])
        assert run.state == 'running'

    def test_reconcile_handler(self):
        """pipeline_reconcile_handler 正确委托。"""
        from backend.services.pipeline import (
            create_pipeline, pipeline_reconcile_handler, trigger_pipeline_run,
        )

        project, exp, env = make_dispatch_ready_project(1)
        result = create_pipeline(
            1, project_id=str(project.id), name='handler-pipeline',
            steps=[{'step_key': 'train', 'name': '训练', 'job_spec_json': _spec(env)}],
        )
        run_result = trigger_pipeline_run(
            1, pipeline_id=result['pipeline_id'], experiment_id=str(exp.id))

        PipelineStepRun = get_model('PipelineStepRun')
        PipelineStepRun.objects.filter(pipeline_run_id=run_result['run_id']).update(
            state='completed',
        )

        handler_result = pipeline_reconcile_handler({})
        assert 'reconciled_count' in handler_result

    def test_reconcile_no_active_runs(self):
        """无活跃运行时返回 0。"""
        from backend.services.pipeline import reconcile_stale_runs

        result = reconcile_stale_runs()
        assert result['reconciled_count'] == 0

    def test_reconcile_idempotent(self):
        """重复调用 reconcile 不产生副作用。"""
        from backend.services.pipeline import (
            create_pipeline, reconcile_stale_runs, trigger_pipeline_run,
        )

        project, exp, env = make_dispatch_ready_project(1)
        result = create_pipeline(
            1, project_id=str(project.id), name='idempotent-pipeline',
            steps=[{'step_key': 'train', 'name': '训练', 'job_spec_json': _spec(env)}],
        )
        run_result = trigger_pipeline_run(
            1, pipeline_id=result['pipeline_id'], experiment_id=str(exp.id))

        PipelineStepRun = get_model('PipelineStepRun')
        PipelineStepRun.objects.filter(pipeline_run_id=run_result['run_id']).update(
            state='completed',
        )

        first = reconcile_stale_runs()
        second = reconcile_stale_runs()

        # 第二次不应重复 reconcile
        assert second['reconciled_count'] == 0
