"""流水线条件分支与陈旧运行恢复的安全与一致性测试。

聚焦三类边界：

- 冻结语义：运行一旦触发，条件边、输出契约与作业参数以 definition_snapshot 冻结，
  后续编辑流水线定义不得影响正在运行的计划与历史详情；
- 恢复纪律：陈旧运行只能凭权威的终态作业事实推进，快照缺失、外来定义或不可重建的
  表达式上下文一律失败而不臆测计划，且不重复派发作业；
- 原子性：outbox 写入失败时状态回滚，坏快照不影响其它运行的恢复。
"""
import pytest
from uuid import uuid4

import training_core_test_factories as F

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]


@pytest.fixture(autouse=True)
def declared_plugin(monkeypatch):
    """把插件绑定为声明式数据的工作队列适配器形态。"""
    F.bind_declared_worker_plugin(monkeypatch)


def conditional_run(condition_type='on_failure', condition_expr='', *, legacy=True, retry_limit=0, output_contract=False):
    """构造一条含条件边的三步流水线并触发运行，返回运行与步骤运行映射。

    Args:
        condition_type: source→branch 条件边类型（always/on_success/on_failure/expr）。
        condition_expr: 表达式条件类型的求值表达式。
        legacy: 是否模拟无 definition_snapshot 的历史运行形态。
        retry_limit: branch 步骤的重试上限。
        output_contract: 是否为 source 步骤声明必需的输出契约。

    Returns:
        (流水线运行对象, {步骤 key: PipelineStepRun}) 二元组。
    """
    from backend.services import pipeline

    project, experiment, env = F.make_dispatch_ready_project(131)
    spec = {'entrypoint': 'train.py', 'env_preset_version_id': str(env.id)}
    created = pipeline.create_pipeline(actor_user_id=131, project_id=str(project.id), name='条件恢复',
        steps=[{'step_key': key, 'name': key, 'job_spec_json': spec, 'order_index': index}
            for index, key in enumerate(('source', 'branch', 'tail'))],
        edges=[{'from_step_key': 'source', 'to_step_key': 'branch'},
            {'from_step_key': 'branch', 'to_step_key': 'tail'}])
    detail = pipeline.get_pipeline(created['pipeline_id'])
    ids = {step['step_key']: step['step_id'] for step in detail['steps']}
    F.get_model('PipelineStep').objects.filter(pk=ids['branch']).update(retry_limit=retry_limit)
    pipeline.set_conditional_edge(pipeline_id=created['pipeline_id'],
        from_step_id=ids['source'], to_step_id=ids['branch'],
        condition_type=condition_type, condition_expr=condition_expr)
    if output_contract:
        pipeline.set_step_contract(pipeline_step_id=ids['source'], pipeline_id=created['pipeline_id'],
            project_id=str(project.id), contract_type='output', name='weights', required=True)
    triggered = pipeline.trigger_pipeline_run(actor_user_id=131,
        pipeline_id=created['pipeline_id'], experiment_id=str(experiment.id))
    steps = {key: F.get_model('PipelineStepRun').objects.get(
        pipeline_run_id=triggered['run_id'], pipeline_step_id=value) for key, value in ids.items()}
    F.get_model('TrainingJob').objects.filter(pk=steps['source'].job_id).update(state='completed', exit_code=0)
    if legacy:
        F.get_model('PipelineRun').objects.filter(pk=triggered['run_id']).update(definition_snapshot=None)
        F.get_model('PipelineStepRun').objects.filter(pk=steps['source'].pk).update(state='completed')
        F.get_model('PipelineStepRun').objects.filter(pk=steps['branch'].pk).update(state='pending')
    return F.get_model('PipelineRun').objects.get(pk=triggered['run_id']), steps


def test_running_plan_and_history_keep_their_frozen_steps_after_edit():
    """运行中编辑流水线定义后，派发计划与历史详情仍沿用冻结的步骤与重试上限。"""
    from backend.services import pipeline
    from backend.services.scheduler_hooks import on_job_terminal
    from src.plugin_sdk.events import PluginEvent

    run, steps = conditional_run('on_success', legacy=False, retry_limit=2)
    original = pipeline.get_pipeline(str(run.pipeline_id))
    original_version = original['version']
    pipeline.update_pipeline(131, pipeline_id=str(run.pipeline_id), name='新版本',
        steps=[{key: value for key, value in {**step, 'name': '新名称',
            'job_spec_json': {**step['job_spec_json'], 'args': ['--edited']}, 'retry_limit': 0}.items()
            if key != 'step_id'} for step in original['steps']],
        edges=[{'from_step_key': 'source', 'to_step_key': 'branch'},
            {'from_step_key': 'branch', 'to_step_key': 'tail'}])
    event = PluginEvent(name='training.scheduler.job.completed', source_plugin='training-core',
        data={'job_id': str(steps['source'].job_id), 'state': 'completed',
            'released_allocations': 1, 'actual_gpu_hours': '0.01'})
    on_job_terminal(event)
    steps['branch'].refresh_from_db()
    assert steps['branch'].state == 'running'
    job = F.get_model('TrainingJob').objects.get(pk=steps['branch'].job_id)
    assert job.args_json == []
    historical = pipeline.get_pipeline_run(str(run.id))
    assert historical['pipeline_name'] == '条件恢复'
    assert historical['pipeline_version'] == original_version
    assert [step['step_name'] for step in historical['steps']] == ['source', 'branch', 'tail']
    assert historical['steps'][1]['retry_limit'] == 2
    lineage = pipeline.get_pipeline_lineage(str(run.pipeline_id), run_id=str(run.id))
    assert {node['id'] for node in lineage['nodes']} == {str(step.pipeline_step_id) for step in steps.values()}
    F.get_model('TrainingJob').objects.filter(pk=job.pk).update(state='failed')
    on_job_terminal(PluginEvent(name='training.scheduler.job.failed', source_plugin='training-core',
        data={**event.data, 'job_id': str(job.pk), 'state': 'failed'}))
    steps['branch'].refresh_from_db()
    assert steps['branch'].state == 'pending' and steps['branch'].retry_attempt == 1
    pipeline.reconcile_stale_runs()
    steps['branch'].refresh_from_db()
    assert steps['branch'].state == 'running' and steps['branch'].job_id != job.pk
    assert F.get_model('TrainingJob').objects.get(pk=steps['branch'].job_id).args_json == []


def test_conditions_and_output_contracts_are_frozen_for_the_run():
    """条件边与输出契约按运行冻结，事后修改定义不改变本次运行的判定结果。"""
    from backend.services import pipeline
    from backend.services.scheduler_hooks import on_job_terminal
    from src.plugin_sdk.events import PluginEvent

    run, steps = conditional_run(legacy=False, output_contract=True)
    pipeline.set_conditional_edge(pipeline_id=str(run.pipeline_id),
        from_step_id=str(steps['source'].pipeline_step_id), to_step_id=str(steps['branch'].pipeline_step_id),
        condition_type='on_success')
    pipeline.set_step_contract(pipeline_step_id=str(steps['source'].pipeline_step_id),
        pipeline_id=str(run.pipeline_id), project_id=str(run.project_id),
        contract_type='output', name='weights', required=False)
    assert pipeline.validate_contract_output(str(steps['source'].id), [])['valid'] is False
    assert pipeline.validate_contract_output(str(steps['source'].id), [{'name': 'weights'}])['valid'] is True
    on_job_terminal(PluginEvent(name='training.scheduler.job.completed', source_plugin='training-core',
        data={'job_id': str(steps['source'].job_id), 'state': 'completed',
            'released_allocations': 1, 'actual_gpu_hours': '0.01'}))
    run.refresh_from_db()
    steps['branch'].refresh_from_db()
    assert run.state == 'completed' and steps['branch'].state == 'skipped'


def test_old_run_without_snapshot_keeps_completed_job_but_does_not_guess_a_plan():
    """无快照的历史运行保留已完成的作业，但下游步骤直接失败而不臆测计划。"""
    from backend.services.pipeline import reconcile_stale_runs

    run, steps = conditional_run('on_success')
    F.get_model('PipelineRun').objects.filter(pk=run.pk).update(definition_snapshot=None)
    result = reconcile_stale_runs()
    run.refresh_from_db()
    for key in ('branch', 'tail'):
        steps[key].refresh_from_db()
        assert steps[key].state == 'failed' and steps[key].job_id is None
        assert '重新运行' in steps[key].error_message
    assert run.state == 'failed' and result['failed_steps'] == 2
    assert F.get_model('TrainingJob').objects.get(pk=steps['source'].job_id).state == 'completed'
    assert F.get_model('TrainingJob').objects.count() == 1


@pytest.mark.parametrize('mutation', [
    lambda value: value.update(extra='unknown'),
    lambda value: value.update(format_version=True),
    lambda value: value.update(version=True),
    lambda value: value.update(project_id=str(uuid4())),
    lambda value: value.update(pipeline_id=str(uuid4())),
    lambda value: value['steps'].append(value['steps'][0].copy()),
    lambda value: value['steps'][0].update(job_spec_json=[]),
    lambda value: value['steps'][0].update(job_spec_json={'env_vars': ['invalid']}),
    lambda value: value['conditionals'][0].update(condition_type='unknown'),
    lambda value: value['edges'][0].update(to_step_id=str(uuid4())),
    lambda value: value['edges'][0].update(from_step_id=[]),
    lambda value: value['conditionals'][0].update(from_step_id=[]),
    lambda value: value['edges'].append({'id': str(uuid4()),
        'from_step_id': value['steps'][-1]['id'], 'to_step_id': value['steps'][0]['id']}),
])
def test_snapshot_parser_rejects_foreign_and_malformed_definitions(mutation):
    """快照解析器拒绝外来标识、类型篡改、重复步骤与非法条件/边定义。"""
    from backend.exceptions import ValidationError
    from backend.repositories.pipeline_definitions import PipelineDefinition

    run, _ = conditional_run(legacy=False)
    value = run.definition_snapshot
    mutation(value)
    with pytest.raises(ValidationError):
        PipelineDefinition.from_payload(value, pipeline_id=str(run.pipeline_id), project_id=str(run.project_id))


def test_snapshot_payload_and_record_do_not_share_mutable_job_parameters():
    """快照 payload 与解析后的定义不共享可变作业参数，双向修改互不污染。"""
    from backend.repositories.pipeline_definitions import PipelineDefinition

    run, _ = conditional_run(legacy=False)
    value = run.definition_snapshot
    definition = PipelineDefinition.from_payload(value,
        pipeline_id=str(run.pipeline_id), project_id=str(run.project_id))
    value['steps'][0]['job_spec_json']['args'] = ['--changed']
    output = definition.to_payload()
    assert 'args' not in output['steps'][0]['job_spec_json']
    output['steps'][0]['job_spec_json']['args'] = ['--changed-again']
    assert 'args' not in definition.steps[0].job_spec_json


def test_legacy_branch_is_not_dispatched_without_a_frozen_definition():
    """缺少冻结定义时不派发下游分支，且重复对账不产生新的 outbox 事件。"""
    from backend.services.pipeline import reconcile_stale_runs

    run, steps = conditional_run()
    reconcile_stale_runs()
    for key in ('branch', 'tail'):
        steps[key].refresh_from_db()
        assert steps[key].state == 'failed' and steps[key].job_id is None
    run.refresh_from_db()
    assert run.state == 'failed'
    assert F.get_model('TrainingJob').objects.count() == 1
    before = F.get_model('JobOutboxEvent').objects.count()
    reconcile_stale_runs()
    assert F.get_model('JobOutboxEvent').objects.count() == before


@pytest.mark.parametrize('expression', ['accuracy == "0.95"', 'metrics', 'params != "x"'])
def test_legacy_context_that_cannot_be_rebuilt_fails_without_running_a_branch(expression):
    """无法重建的表达式上下文直接失败，不运行分支也不新建作业。"""
    from backend.services.pipeline import reconcile_stale_runs

    run, steps = conditional_run('expr', expression)
    reconcile_stale_runs()
    steps['branch'].refresh_from_db()
    steps['tail'].refresh_from_db()
    run.refresh_from_db()
    assert steps['branch'].state == 'failed' and steps['branch'].job_id is None
    assert '重新运行' in steps['branch'].error_message
    assert steps['tail'].state == 'failed'
    assert run.state == 'failed'
    assert F.get_model('TrainingJob').objects.count() == 1


@pytest.mark.parametrize('kind,expression', [('always', ''), ('on_success', ''), ('expr', 'exit_code == "0"')])
def test_atomically_allowed_branch_can_be_recovered_after_dispatch_interruption(kind, expression):
    """原子放行的分支在派发中断后可被对账恢复并正常派发新作业。"""
    from backend.services.pipeline import advance_with_conditionals, reconcile_stale_runs

    run, steps = conditional_run(kind, expression, legacy=False)
    result = advance_with_conditionals(run_id=str(run.id),
        completed_step_id=str(steps['source'].pipeline_step_id), completed_job_id=str(steps['source'].job_id),
        step_context={'status': 'completed', 'exit_code': 0})
    assert result['unblocked_steps'] == [str(steps['branch'].pipeline_step_id)]
    reconcile_stale_runs()
    steps['branch'].refresh_from_db()
    assert steps['branch'].state == 'running' and steps['branch'].job_id
    assert F.get_model('TrainingJob').objects.count() == 2


def test_new_skipped_branch_propagates_to_descendants_and_finishes_run():
    """条件不放行的分支被跳过，跳过状态向下游传播并使运行整体完成。"""
    from backend.services.pipeline import advance_with_conditionals

    run, steps = conditional_run(legacy=False)
    result = advance_with_conditionals(run_id=str(run.id), completed_step_id=str(steps['source'].pipeline_step_id),
        completed_job_id=str(steps['source'].job_id), step_context={'status': 'completed'})
    for key in ('branch', 'tail'):
        steps[key].refresh_from_db()
        assert steps[key].state == 'skipped' and steps[key].job_id is None
    assert result['pipeline_state'] == 'completed'


def test_recovery_outbox_failure_rolls_back_states_without_dispatch(monkeypatch):
    """恢复过程中 outbox 不可用时状态整体回滚，不派发作业也不留事件。"""
    from backend.repositories.pipelines import PipelineRepository
    from backend.services.pipeline import reconcile_stale_runs

    run, steps = conditional_run()
    before = F.get_model('JobOutboxEvent').objects.count()
    def unavailable(*args, **kwargs):
        """模拟 outbox 发布器不可用。"""
        raise RuntimeError('outbox unavailable')
    monkeypatch.setattr(PipelineRepository, 'emit_event', unavailable)
    with pytest.raises(RuntimeError, match='outbox unavailable'):
        reconcile_stale_runs()
    for step in steps.values():
        step.refresh_from_db()
    run.refresh_from_db()
    assert (steps['branch'].state, steps['tail'].state, run.state) == ('pending', 'waiting_deps', 'running')
    assert F.get_model('TrainingJob').objects.count() == 1
    assert F.get_model('JobOutboxEvent').objects.count() == before


@pytest.mark.parametrize('invalid_fact', ['running', 'other_project'])
def test_recovery_requires_matching_authoritative_terminal_job(invalid_fact):
    """恢复要求权威终态作业匹配：作业仍在运行或属其他项目时不推进下游。"""
    from backend.services.pipeline import reconcile_stale_runs

    run, steps = conditional_run('on_success')
    if invalid_fact == 'running':
        F.get_model('TrainingJob').objects.filter(pk=steps['source'].job_id).update(state='running')
    else:
        other = F.make_project(owner_user_id=132)
        F.get_model('TrainingJob').objects.filter(pk=steps['source'].job_id).update(project_id=other.id)
    result = reconcile_stale_runs()
    steps['branch'].refresh_from_db()
    run.refresh_from_db()
    assert steps['branch'].state == 'failed' and steps['branch'].job_id is None
    assert run.state == ('running' if invalid_fact == 'running' else 'failed')
    assert result['failed_steps'] == 2
    assert F.get_model('TrainingJob').objects.count() == 1


def test_allowed_custom_context_branch_retries_without_re_evaluating_its_condition():
    """已放行的自定义上下文分支失败后按重试上限重试，不重新求值条件。"""
    from backend.services import pipeline
    from backend.services.scheduler_hooks import on_job_terminal
    from src.plugin_sdk.events import PluginEvent

    run, steps = conditional_run('expr', 'params != "x"', legacy=False, retry_limit=2)
    on_job_terminal(PluginEvent(name='training.scheduler.job.completed', source_plugin='training-core',
        data={'job_id': str(steps['source'].job_id), 'state': 'completed',
            'released_allocations': 1, 'actual_gpu_hours': '0.01'}))
    steps['branch'].refresh_from_db()
    first_job = steps['branch'].job_id
    assert steps['branch'].state == 'running'
    F.get_model('TrainingJob').objects.filter(pk=first_job).update(state='failed')
    on_job_terminal(PluginEvent(name='training.scheduler.job.failed', source_plugin='training-core',
        data={'job_id': str(first_job), 'state': 'failed', 'released_allocations': 1, 'actual_gpu_hours': '0.01'}))
    pipeline.reconcile_stale_runs()
    steps['branch'].refresh_from_db()
    assert steps['branch'].state == 'running' and steps['branch'].retry_attempt == 1
    assert steps['branch'].job_id != first_job
    assert F.get_model('TrainingJob').objects.count() == 3


def test_old_history_does_not_adopt_a_replacement_definition():
    """旧历史运行不采纳替换后的新定义，血缘与步骤详情仍按原冻结记录呈现。"""
    from backend.services import pipeline

    run, steps = conditional_run()
    pipeline.update_pipeline(131, pipeline_id=str(run.pipeline_id), name='替换计划',
        steps=[{'step_key': 'replacement', 'name': '替换步骤', 'job_spec_json': {}, 'order_index': 0}], edges=[])
    detail = pipeline.get_pipeline_run(str(run.id))
    assert detail['pipeline_name'] == str(run.id) and detail['pipeline_version'] is None
    assert detail['inputs']['entrypoints'] == []
    assert {step['step_id'] for step in detail['steps']} == {str(step.pipeline_step_id) for step in steps.values()}
    assert all(step['retry_limit'] is None and step['step_name'] != '替换步骤' for step in detail['steps'])
    lineage = pipeline.get_pipeline_lineage(str(run.pipeline_id), run_id=str(run.id))
    assert lineage['nodes'] == [] and lineage['edges'] == []


def test_bad_snapshot_does_not_stop_recovery_of_other_runs():
    """坏快照只让自身运行失败，不影响同批健康运行的恢复。"""
    from backend.services.pipeline import reconcile_stale_runs

    broken, _ = conditional_run(legacy=False)
    value = broken.definition_snapshot
    value['format_version'] = True
    F.get_model('PipelineRun').objects.filter(pk=broken.pk).update(definition_snapshot=value)
    healthy, _ = conditional_run(legacy=False)
    reconcile_stale_runs()
    broken.refresh_from_db()
    healthy.refresh_from_db()
    assert (broken.state, healthy.state) == ('failed', 'completed')
    assert '重新运行' in broken.error_message
    assert F.get_model('TrainingJob').objects.count() == 2
