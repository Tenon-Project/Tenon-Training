import pytest
from uuid import uuid4

import training_core_test_factories as F

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]


@pytest.fixture(autouse=True)
def declared_plugin(monkeypatch):
    F.bind_declared_worker_plugin(monkeypatch)


def conditional_run(condition_type='on_failure', condition_expr='', *, legacy=True, retry_limit=0, output_contract=False):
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
    event = PluginEvent(name='training.scheduler.job.completed', source_plugin='training-scheduler',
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
    on_job_terminal(PluginEvent(name='training.scheduler.job.failed', source_plugin='training-scheduler',
        data={**event.data, 'job_id': str(job.pk), 'state': 'failed'}))
    steps['branch'].refresh_from_db()
    assert steps['branch'].state == 'pending' and steps['branch'].retry_attempt == 1
    pipeline.reconcile_stale_runs()
    steps['branch'].refresh_from_db()
    assert steps['branch'].state == 'running' and steps['branch'].job_id != job.pk
    assert F.get_model('TrainingJob').objects.get(pk=steps['branch'].job_id).args_json == []


def test_conditions_and_output_contracts_are_frozen_for_the_run():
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
    on_job_terminal(PluginEvent(name='training.scheduler.job.completed', source_plugin='training-scheduler',
        data={'job_id': str(steps['source'].job_id), 'state': 'completed',
            'released_allocations': 1, 'actual_gpu_hours': '0.01'}))
    run.refresh_from_db()
    steps['branch'].refresh_from_db()
    assert run.state == 'completed' and steps['branch'].state == 'skipped'


def test_old_run_without_snapshot_keeps_completed_job_but_does_not_guess_a_plan():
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
    from backend.exceptions import ValidationError
    from backend.repositories.pipeline_definitions import PipelineDefinition

    run, _ = conditional_run(legacy=False)
    value = run.definition_snapshot
    mutation(value)
    with pytest.raises(ValidationError):
        PipelineDefinition.from_payload(value, pipeline_id=str(run.pipeline_id), project_id=str(run.project_id))


def test_snapshot_payload_and_record_do_not_share_mutable_job_parameters():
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
    from backend.services.pipeline import advance_with_conditionals

    run, steps = conditional_run(legacy=False)
    result = advance_with_conditionals(run_id=str(run.id), completed_step_id=str(steps['source'].pipeline_step_id),
        completed_job_id=str(steps['source'].job_id), step_context={'status': 'completed'})
    for key in ('branch', 'tail'):
        steps[key].refresh_from_db()
        assert steps[key].state == 'skipped' and steps[key].job_id is None
    assert result['pipeline_state'] == 'completed'


def test_recovery_outbox_failure_rolls_back_states_without_dispatch(monkeypatch):
    from backend.repositories.pipelines import PipelineRepository
    from backend.services.pipeline import reconcile_stale_runs

    run, steps = conditional_run()
    before = F.get_model('JobOutboxEvent').objects.count()
    def unavailable(*args, **kwargs):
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
    from backend.services import pipeline
    from backend.services.scheduler_hooks import on_job_terminal
    from src.plugin_sdk.events import PluginEvent

    run, steps = conditional_run('expr', 'params != "x"', legacy=False, retry_limit=2)
    on_job_terminal(PluginEvent(name='training.scheduler.job.completed', source_plugin='training-scheduler',
        data={'job_id': str(steps['source'].job_id), 'state': 'completed',
            'released_allocations': 1, 'actual_gpu_hours': '0.01'}))
    steps['branch'].refresh_from_db()
    first_job = steps['branch'].job_id
    assert steps['branch'].state == 'running'
    F.get_model('TrainingJob').objects.filter(pk=first_job).update(state='failed')
    on_job_terminal(PluginEvent(name='training.scheduler.job.failed', source_plugin='training-scheduler',
        data={'job_id': str(first_job), 'state': 'failed', 'released_allocations': 1, 'actual_gpu_hours': '0.01'}))
    pipeline.reconcile_stale_runs()
    steps['branch'].refresh_from_db()
    assert steps['branch'].state == 'running' and steps['branch'].retry_attempt == 1
    assert steps['branch'].job_id != first_job
    assert F.get_model('TrainingJob').objects.count() == 3


def test_old_history_does_not_adopt_a_replacement_definition():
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
