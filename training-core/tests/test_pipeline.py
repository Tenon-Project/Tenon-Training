"""流水线 DAG 服务测试：创建、校验、触发运行与推进步骤。"""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from backend.services.pipeline import (
    advance_pipeline_run,
    cancel_pipeline_run,
    create_pipeline,
    get_pipeline,
    get_pipeline_run,
    mark_step_failed,
    trigger_pipeline_run,
    validate_dag,
)
from backend.services import _common as _C
import training_core_test_factories as F


@pytest.fixture(autouse=True)
def declared_pipeline_data(monkeypatch):
    """为每个用例绑定声明式数据上下文的 worker 插件。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。
    """
    F.bind_declared_worker_plugin(monkeypatch)


def _create_project():
    """只建项目（不调度派发）的轻量夹具。"""
    return F.make_project(owner_user_id=1)


def _dispatch_ready(actor_user_id: int = 1):
    """创建触发-派发可真实成功的项目资源集（用户池+项目+实验+环境版本）。"""
    return F.make_dispatch_ready_project(actor_user_id)


def _make_steps(env_id: str = ''):
    """构造三步骤线性 DAG 的步骤定义：预处理 → 训练 → 评估。"""
    return [
        {'step_key': 'preprocess', 'name': '数据预处理',
         'job_spec_json': {'entrypoint': 'prep.py', 'env_preset_version_id': env_id}, 'order_index': 0},
        {'step_key': 'train', 'name': '模型训练',
         'job_spec_json': {'entrypoint': 'train.py', 'env_preset_version_id': env_id}, 'retry_limit': 2, 'order_index': 1},
        {'step_key': 'evaluate', 'name': '模型评估',
         'job_spec_json': {'entrypoint': 'eval.py', 'env_preset_version_id': env_id}, 'order_index': 2},
    ]


def _make_linear_edges():
    """构造线性依赖边：preprocess → train → evaluate。"""
    return [
        {'from_step_key': 'preprocess', 'to_step_key': 'train'},
        {'from_step_key': 'train', 'to_step_key': 'evaluate'},
    ]


def _make_diamond_edges():
    """构造菱形依赖边：preprocess → train_a / train_b → evaluate。"""
    return [
        {'from_step_key': 'preprocess', 'to_step_key': 'train_a'},
        {'from_step_key': 'preprocess', 'to_step_key': 'train_b'},
        {'from_step_key': 'train_a', 'to_step_key': 'evaluate'},
        {'from_step_key': 'train_b', 'to_step_key': 'evaluate'},
    ]


def _make_diamond_steps(env_id: str = ''):
    """构造菱形 DAG 的四个步骤定义（两路并行训练）。"""
    spec = {'entrypoint': 'step.py', 'env_preset_version_id': env_id}
    return [
        {'step_key': 'preprocess', 'name': '预处理', 'job_spec_json': dict(spec), 'order_index': 0},
        {'step_key': 'train_a', 'name': '训练A', 'job_spec_json': dict(spec), 'order_index': 1},
        {'step_key': 'train_b', 'name': '训练B', 'job_spec_json': dict(spec), 'order_index': 2},
        {'step_key': 'evaluate', 'name': '评估', 'job_spec_json': dict(spec), 'order_index': 3},
    ]


class TestValidateDag:
    """DAG 结构校验规则测试：连通性、成环与悬空引用。"""

    def test_valid_linear_dag(self):
        """线性三步骤 DAG 校验通过且无错误信息。"""
        steps = ['s1', 's2', 's3']
        edges = [{'from_step_id': 's1', 'to_step_id': 's2'}, {'from_step_id': 's2', 'to_step_id': 's3'}]
        is_valid, msg = validate_dag(steps, edges)
        assert is_valid is True
        assert msg == ''

    def test_valid_diamond_dag(self):
        """菱形（双分支汇聚）DAG 校验通过。"""
        steps = ['s1', 's2a', 's2b', 's3']
        edges = [
            {'from_step_id': 's1', 'to_step_id': 's2a'},
            {'from_step_id': 's1', 'to_step_id': 's2b'},
            {'from_step_id': 's2a', 'to_step_id': 's3'},
            {'from_step_id': 's2b', 'to_step_id': 's3'},
        ]
        is_valid, msg = validate_dag(steps, edges)
        assert is_valid is True

    def test_cycle_detected(self):
        """首尾相接形成环时校验失败并提示循环。"""
        steps = ['s1', 's2', 's3']
        edges = [
            {'from_step_id': 's1', 'to_step_id': 's2'},
            {'from_step_id': 's2', 'to_step_id': 's3'},
            {'from_step_id': 's3', 'to_step_id': 's1'},
        ]
        is_valid, msg = validate_dag(steps, edges)
        assert is_valid is False
        assert '循环' in msg

    def test_self_loop_detected(self):
        """步骤自环被识别为非法并提示自环。"""
        steps = ['s1']
        edges = [{'from_step_id': 's1', 'to_step_id': 's1'}]
        is_valid, msg = validate_dag(steps, edges)
        assert is_valid is False
        assert '自环' in msg

    def test_edge_references_nonexistent_step(self):
        """依赖边指向不存在的步骤时校验失败。"""
        steps = ['s1']
        edges = [{'from_step_id': 's1', 'to_step_id': 's999'}]
        is_valid, msg = validate_dag(steps, edges)
        assert is_valid is False
        assert '不存在' in msg

    def test_empty_steps(self):
        """步骤列表为空时校验失败。"""
        is_valid, msg = validate_dag([], [])
        assert is_valid is False

    def test_no_edges_is_valid(self):
        """步骤之间没有依赖边属于合法 DAG。"""
        # 彼此独立的步骤没有依赖关系，是合法的
        is_valid, msg = validate_dag(['s1', 's2'], [])
        assert is_valid is True


@pytest.mark.django_db(transaction=True)
class TestCreatePipeline:
    """流水线创建测试：DAG 落库、非法结构识别与必填校验。"""

    def test_create_linear_pipeline(self):
        """创建线性流水线后统计步骤数、边数并标记 DAG 合法。"""
        project, _, env = _dispatch_ready()
        result = create_pipeline(
            actor_user_id=1,
            project_id=str(project.id),
            name='Linear Pipeline',
            steps=_make_steps(str(env.id)),
            edges=_make_linear_edges(),
        )
        assert result['is_valid'] is True
        assert result['step_count'] == 3
        assert result['edge_count'] == 2
        assert result['pipeline_id']

    def test_create_diamond_pipeline(self):
        """创建菱形流水线时四步骤四依赖边全部落库。"""
        project, _, env = _dispatch_ready()
        result = create_pipeline(
            actor_user_id=1,
            project_id=str(project.id),
            name='Diamond Pipeline',
            steps=_make_diamond_steps(str(env.id)),
            edges=_make_diamond_edges(),
        )
        assert result['is_valid'] is True
        assert result['step_count'] == 4
        assert result['edge_count'] == 4

    def test_create_invalid_cycle_pipeline(self):
        """追加回边构成环时流水线仍落库但标记为非法并给出循环原因。"""
        project, _, env = _dispatch_ready()
        steps = _make_steps(str(env.id))
        edges = _make_linear_edges() + [{'from_step_key': 'evaluate', 'to_step_key': 'preprocess'}]
        result = create_pipeline(
            actor_user_id=1,
            project_id=str(project.id),
            name='Cycle Pipeline',
            steps=steps,
            edges=edges,
        )
        assert result['is_valid'] is False
        assert '循环' in result['validation_error']

    def test_empty_name_rejected(self):
        """流水线名称为空时拒绝创建。"""
        project = _create_project()
        with pytest.raises(Exception):
            create_pipeline(
                actor_user_id=1,
                project_id=str(project.id),
                name='',
            )

    def test_missing_project_rejected(self):
        """引用不存在的项目时拒绝创建孤儿流水线。"""
        with pytest.raises(Exception):
            create_pipeline(
                actor_user_id=1,
                project_id=str(uuid.uuid4()),
                name='Orphan Pipeline',
            )


@pytest.mark.django_db(transaction=True)
class TestGetPipeline:
    """流水线详情读取测试：结构完整性与不存在资源的处理。"""

    def test_get_pipeline_returns_structure(self):
        """详情返回名称、步骤、依赖边及正确的 step_key 集合。"""
        project, _, env = _dispatch_ready()
        result = create_pipeline(
            actor_user_id=1,
            project_id=str(project.id),
            name='Get Test Pipeline',
            steps=_make_steps(str(env.id)),
            edges=_make_linear_edges(),
        )
        pipeline = get_pipeline(result['pipeline_id'])
        assert pipeline['name'] == 'Get Test Pipeline'
        assert len(pipeline['steps']) == 3
        assert len(pipeline['edges']) == 2
        step_keys = {s['step_key'] for s in pipeline['steps']}
        assert step_keys == {'preprocess', 'train', 'evaluate'}

    def test_get_nonexistent_pipeline(self):
        """读取不存在的流水线抛出异常。"""
        with pytest.raises(Exception):
            get_pipeline(str(uuid.uuid4()))


@pytest.mark.django_db(transaction=True)
class TestTriggerPipelineRun:
    """触发流水线运行测试：入口识别、真实派发与前置校验。"""

    def test_trigger_linear_pipeline(self):
        """触发线性流水线后唯一入口步骤真实派发任务并进入 running。"""
        project, exp, env = _dispatch_ready()
        p = create_pipeline(
            actor_user_id=1,
            project_id=str(project.id),
            name='Run Test',
            steps=_make_steps(str(env.id)),
            edges=_make_linear_edges(),
        )
        run = trigger_pipeline_run(
            actor_user_id=1, pipeline_id=p['pipeline_id'], experiment_id=str(exp.id))
        assert run['state'] == 'running'
        assert run['total_steps'] == 3
        assert len(run['entry_steps']) == 1  # 只有 preprocess 是入口
        # 触发后入口步骤必须真实派发任务（不产生断链 pending）
        assert len(run['dispatched_jobs']) == 1
        detail = get_pipeline_run(run['run_id'])
        step_states = {s['step_key']: s['state'] for s in detail['steps']}
        assert step_states['preprocess'] == 'running'

    def test_trigger_diamond_pipeline(self):
        """菱形流水线只有 preprocess 一个入口步骤。"""
        project, exp, env = _dispatch_ready()
        p = create_pipeline(
            actor_user_id=1,
            project_id=str(project.id),
            name='Diamond Run',
            steps=_make_diamond_steps(str(env.id)),
            edges=_make_diamond_edges(),
        )
        run = trigger_pipeline_run(
            actor_user_id=1, pipeline_id=p['pipeline_id'], experiment_id=str(exp.id))
        assert len(run['entry_steps']) == 1  # 只有 preprocess 是入口

    def test_run_detail_follows_pipeline_step_order(self):
        """运行详情的步骤顺序跟随流水线定义顺序，不受 step_run 创建时间干扰。"""
        project, exp, env = _dispatch_ready()
        pipeline = create_pipeline(
            actor_user_id=1,
            project_id=str(project.id),
            name='Ordered Run',
            steps=_make_steps(str(env.id)),
            edges=_make_linear_edges(),
        )
        run = trigger_pipeline_run(
            actor_user_id=1,
            pipeline_id=pipeline['pipeline_id'],
            experiment_id=str(exp.id),
        )
        steps = get_pipeline(pipeline['pipeline_id'])['steps']
        step_runs = F.get_model('PipelineStepRun')
        now = timezone.now()
        for index, step in enumerate(steps):
            step_runs.objects.filter(
                pipeline_run_id=run['run_id'],
                pipeline_step_id=step['step_id'],
            ).update(created_at=now + timedelta(minutes=len(steps) - index))

        detail = get_pipeline_run(run['run_id'])
        assert [step['step_key'] for step in detail['steps']] == [
            'preprocess', 'train', 'evaluate',
        ]

    def test_trigger_no_deps_pipeline(self):
        """无依赖边的流水线中所有步骤都是入口并被全部派发。"""
        project, exp, env = _dispatch_ready()
        spec = {'entrypoint': 'step.py', 'env_preset_version_id': str(env.id)}
        steps = [
            {'step_key': 'a', 'name': 'A', 'job_spec_json': dict(spec)},
            {'step_key': 'b', 'name': 'B', 'job_spec_json': dict(spec)},
        ]
        p = create_pipeline(
            actor_user_id=1,
            project_id=str(project.id),
            name='No Deps',
            steps=steps,
            edges=[],
        )
        run = trigger_pipeline_run(
            actor_user_id=1, pipeline_id=p['pipeline_id'], experiment_id=str(exp.id))
        assert len(run['entry_steps']) == 2
        # 无依赖流水线：全部步骤均为入口，全部真实派发
        assert len(run['dispatched_jobs']) == 2

    def test_trigger_invalid_pipeline_rejected(self):
        """DAG 校验未通过的流水线禁止触发运行。"""
        project, exp, env = _dispatch_ready()
        steps = _make_steps(str(env.id))
        edges = _make_linear_edges() + [{'from_step_key': 'evaluate', 'to_step_key': 'preprocess'}]
        p = create_pipeline(
            actor_user_id=1,
            project_id=str(project.id),
            name='Invalid Run',
            steps=steps,
            edges=edges,
        )
        with pytest.raises(Exception, match='校验'):
            trigger_pipeline_run(
                actor_user_id=1, pipeline_id=p['pipeline_id'], experiment_id=str(exp.id))

    def test_trigger_without_experiment_rejected(self):
        """触发运行必须选择实验（Job 实验非空），缺省直接拒绝。"""
        project, exp, env = _dispatch_ready()
        p = create_pipeline(
            actor_user_id=1,
            project_id=str(project.id),
            name='No Experiment',
            steps=_make_steps(str(env.id)),
            edges=_make_linear_edges(),
        )
        with pytest.raises(Exception, match='必须选择实验'):
            trigger_pipeline_run(actor_user_id=1, pipeline_id=p['pipeline_id'])

    def test_trigger_with_foreign_experiment_rejected(self):
        """跨项目实验在创建运行前拒绝。"""
        other_project, other_exp, other_env = F.make_dispatch_ready_project(777)
        project, exp, env = _dispatch_ready()
        p = create_pipeline(
            actor_user_id=1,
            project_id=str(project.id),
            name='Foreign Experiment',
            steps=_make_steps(str(env.id)),
            edges=_make_linear_edges(),
        )
        with pytest.raises(Exception, match='不属于流水线所属项目'):
            trigger_pipeline_run(
                actor_user_id=1, pipeline_id=p['pipeline_id'],
                experiment_id=str(other_exp.id))


@pytest.mark.django_db(transaction=True)
class TestAdvancePipelineRun:
    """推进流水线运行测试：依赖解锁、汇聚等待与终态收敛。"""

    def _setup_linear(self):
        """准备线性流水线运行并返回运行结果与 step_key 到 step_id 的映射。"""
        project, exp, env = _dispatch_ready()
        p = create_pipeline(
            actor_user_id=1,
            project_id=str(project.id),
            name='Advance Test',
            steps=_make_steps(str(env.id)),
            edges=_make_linear_edges(),
        )
        run = trigger_pipeline_run(
            actor_user_id=1, pipeline_id=p['pipeline_id'], experiment_id=str(exp.id))
        pipeline = get_pipeline(p['pipeline_id'])
        key_to_id = {s['step_key']: s['step_id'] for s in pipeline['steps']}
        return run, key_to_id

    def test_advance_unblocks_downstream(self):
        """完成前置步骤后下游步骤被解锁，整体仍为 running。"""
        run, key_to_id = self._setup_linear()
        # 完成 preprocess 后应解锁 train
        result = advance_pipeline_run(
            run_id=run['run_id'],
            completed_step_id=key_to_id['preprocess'],
        )
        assert key_to_id['train'] in result['unblocked_steps']
        assert result['pipeline_state'] == 'running'

    def test_advance_to_completion(self):
        """按序完成全部步骤后流水线整体收敛为 completed。"""
        run, key_to_id = self._setup_linear()
        advance_pipeline_run(run_id=run['run_id'], completed_step_id=key_to_id['preprocess'])
        advance_pipeline_run(run_id=run['run_id'], completed_step_id=key_to_id['train'])
        result = advance_pipeline_run(run_id=run['run_id'], completed_step_id=key_to_id['evaluate'])
        assert result['pipeline_state'] == 'completed'

    def test_advance_diamond_waits_for_both(self):
        """菱形 DAG 中 evaluate 必须等 train_a 与 train_b 都完成才解锁。"""
        project, exp, env = _dispatch_ready()
        p = create_pipeline(
            actor_user_id=1,
            project_id=str(project.id),
            name='Diamond Advance',
            steps=_make_diamond_steps(str(env.id)),
            edges=_make_diamond_edges(),
        )
        run = trigger_pipeline_run(
            actor_user_id=1, pipeline_id=p['pipeline_id'], experiment_id=str(exp.id))
        pipeline = get_pipeline(p['pipeline_id'])
        key_to_id = {s['step_key']: s['step_id'] for s in pipeline['steps']}

        # 完成 preprocess 后 train_a 与 train_b 同时解锁
        r1 = advance_pipeline_run(run_id=run['run_id'], completed_step_id=key_to_id['preprocess'])
        assert key_to_id['train_a'] in r1['unblocked_steps']
        assert key_to_id['train_b'] in r1['unblocked_steps']

        # 只完成 train_a 时 evaluate 仍不能解锁（还缺 train_b）
        r2 = advance_pipeline_run(run_id=run['run_id'], completed_step_id=key_to_id['train_a'])
        assert key_to_id['evaluate'] not in r2['unblocked_steps']

        # 再完成 train_b，evaluate 才解锁
        r3 = advance_pipeline_run(run_id=run['run_id'], completed_step_id=key_to_id['train_b'])
        assert key_to_id['evaluate'] in r3['unblocked_steps']


@pytest.mark.django_db(transaction=True)
class TestMarkStepFailed:
    """步骤失败处理测试：传递跳过下游与限内自动重试。"""

    def test_step_failed_skips_downstream(self):
        """步骤失败后其全部后代（含隔层）被传递跳过。"""
        project, exp, env = _dispatch_ready()
        p = create_pipeline(
            actor_user_id=1,
            project_id=str(project.id),
            name='Fail Test',
            steps=_make_steps(str(env.id)),
            edges=_make_linear_edges(),
        )
        run = trigger_pipeline_run(
            actor_user_id=1, pipeline_id=p['pipeline_id'], experiment_id=str(exp.id))
        pipeline = get_pipeline(p['pipeline_id'])
        key_to_id = {s['step_key']: s['step_id'] for s in pipeline['steps']}

        result = mark_step_failed(
            run_id=run['run_id'],
            step_id=key_to_id['preprocess'],
            error_message='OOM',
        )
        assert result['action'] == 'failed'
        assert key_to_id['train'] in result['skipped_downstream']
        # 传递跳过：隔层后代也必须被跳过，否则永远停在 waiting_deps
        assert key_to_id['evaluate'] in result['skipped_downstream']

    def test_step_retry_within_limit(self):
        """步骤在 retry_limit 内失败时返回 retry 动作并累计重试次数。"""
        project, exp, env = _dispatch_ready()
        p = create_pipeline(
            actor_user_id=1,
            project_id=str(project.id),
            name='Retry Test',
            steps=_make_steps(str(env.id)),  # train 步骤的 retry_limit=2
            edges=_make_linear_edges(),
        )
        run = trigger_pipeline_run(
            actor_user_id=1, pipeline_id=p['pipeline_id'], experiment_id=str(exp.id))
        pipeline = get_pipeline(p['pipeline_id'])
        key_to_id = {s['step_key']: s['step_id'] for s in pipeline['steps']}

        # 先推进到 train 步骤
        advance_pipeline_run(run_id=run['run_id'], completed_step_id=key_to_id['preprocess'])

        # 首次失败触发重试（retry_limit=2）
        result = mark_step_failed(
            run_id=run['run_id'],
            step_id=key_to_id['train'],
            error_message='transient error',
        )
        assert result['action'] == 'retry'
        assert result['retry_attempt'] == 1


@pytest.mark.django_db(transaction=True)
class TestCancelPipelineRun:
    """取消流水线运行测试：任务回收、状态收敛与终态守卫。"""

    def test_cancel_running_pipeline(self):
        """取消运行中的流水线会回收已派发任务并让所有步骤脱离非终态。"""
        project, exp, env = _dispatch_ready()
        p = create_pipeline(
            actor_user_id=1,
            project_id=str(project.id),
            name='Cancel Test',
            steps=_make_steps(str(env.id)),
            edges=_make_linear_edges(),
        )
        run = trigger_pipeline_run(
            actor_user_id=1, pipeline_id=p['pipeline_id'], experiment_id=str(exp.id))
        result = cancel_pipeline_run(run_id=run['run_id'])
        assert result['state'] == 'cancelled'
        # 取消必须回收已派发任务（best-effort，但此处应成功）
        assert run['dispatched_jobs'] == result['cancelled_jobs']

        run_detail = get_pipeline_run(run['run_id'])
        non_terminal = [s for s in run_detail['steps'] if s['state'] not in ('completed', 'cancelled', 'failed', 'skipped')]
        assert len(non_terminal) == 0

    def test_cancel_completed_pipeline_rejected(self):
        """已完成的流水线不允许再取消（终态守卫）。"""
        project, exp, env = _dispatch_ready()
        p = create_pipeline(
            actor_user_id=1,
            project_id=str(project.id),
            name='Cancel Completed',
            steps=_make_steps(str(env.id)),
            edges=_make_linear_edges(),
        )
        run = trigger_pipeline_run(
            actor_user_id=1, pipeline_id=p['pipeline_id'], experiment_id=str(exp.id))
        pipeline = get_pipeline(p['pipeline_id'])
        key_to_id = {s['step_key']: s['step_id'] for s in pipeline['steps']}

        advance_pipeline_run(run_id=run['run_id'], completed_step_id=key_to_id['preprocess'])
        advance_pipeline_run(run_id=run['run_id'], completed_step_id=key_to_id['train'])
        advance_pipeline_run(run_id=run['run_id'], completed_step_id=key_to_id['evaluate'])

        with pytest.raises(Exception, match='终态'):
            cancel_pipeline_run(run_id=run['run_id'])


@pytest.mark.django_db(transaction=True)
class TestGetPipelineRun:
    """运行详情读取测试：状态汇总与不存在资源的处理。"""

    def test_get_run_details(self):
        """运行详情返回整体状态与全部三个步骤及其 step_key。"""
        project, exp, env = _dispatch_ready()
        p = create_pipeline(
            actor_user_id=1,
            project_id=str(project.id),
            name='Detail Test',
            steps=_make_steps(str(env.id)),
            edges=_make_linear_edges(),
        )
        run = trigger_pipeline_run(
            actor_user_id=1, pipeline_id=p['pipeline_id'], experiment_id=str(exp.id))
        detail = get_pipeline_run(run['run_id'])
        assert detail['state'] == 'running'
        assert len(detail['steps']) == 3
        step_keys = {s['step_key'] for s in detail['steps']}
        assert step_keys == {'preprocess', 'train', 'evaluate'}

    def test_get_nonexistent_run(self):
        """读取不存在的运行抛出异常。"""
        with pytest.raises(Exception):
            get_pipeline_run(str(uuid.uuid4()))
