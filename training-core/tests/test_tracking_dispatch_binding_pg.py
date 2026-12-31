"""真实派发事务中执行尝试身份回归。"""
import pytest

from test_dispatch_ledger_pg import _prepare, _receipt, deliver_prepared_single_entries, F, _store, Ports, ReliableOutputScope
from backend.services import tracking

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.postgresql]


@pytest.mark.parametrize('kind,gpu', [('docker', False), ('venv', False), ('docker', True), ('venv', True)])
def test_dispatch_tracking_attempt_is_created_with_exact_generation(kind, gpu):
    _data, repo, job, batch, build, core = _prepare(kind, gpu)
    attempts = F.get_model('TrainingJobAttempt')
    anonymous = attempts.objects.create(
        job_id=job.id, project_id=job.project_id, experiment_id=job.experiment_id,
        runner_kind=kind, state='pending', attempt_no=1,
    )

    def runner(_plugin, _api, _ref, payload):
        handle = 'dispatch-' + payload['dispatch_id']
        identity = dict(
            runner_exec_handle=handle, runner_kind=kind,
            project_id=payload['job_spec']['project_id'], node_uuid='node-1',
            attempt_generation=payload['queue_entry_version'], issue_token=False,
        )
        with F.sdk_call_context(caller_plugin_id='training-runner-' + kind,
                                callable_name='training.tracking.start_run_for_job'):
            for changed in (
                {'attempt_generation': identity['attempt_generation'] + 1},
                {'node_uuid': 'another-node'},
                {'project_id': '00000000-0000-4000-8000-000000000001'},
            ):
                with pytest.raises(tracking.Conflict):
                    tracking.api_start_run_for_job(str(job.id), **(identity | changed))
            first = tracking.api_start_run_for_job(str(job.id), **identity)
            second = tracking.api_start_run_for_job(str(job.id), **identity)
        assert first['attempt']['id'] == second['attempt']['id']
        assert first['attempt']['id'] != str(anonymous.id)
        anonymous.refresh_from_db()
        assert anonymous.runner_exec_handle == ''
        assert attempts.objects.filter(job_id=job.id, runner_exec_handle=handle).count() == 1
        scope = ReliableOutputScope(str(job.id), handle, 'node-1', kind)
        store = _store(job, Ports())
        assert store.open(scope)['opened']
        with F.sdk_call_context(caller_plugin_id='training-runner-' + kind,
                                callable_name='training.runner.execution.register'):
            registered = tracking.api_register_runner_execution(
                job_id=str(job.id), exec_handle_id=handle, resource_id='verified-runner-resource',
                node_uuid='node-1', runner_kind=kind, project_id=identity['project_id'],
                attempt_generation=identity['attempt_generation'],
            )
        assert registered['id'] == first['attempt']['id']
        assert attempts.objects.filter(job_id=job.id, runner_exec_handle=handle).count() == 1
        return _receipt(payload, kind)

    result = deliver_prepared_single_entries(
        batch, repo, build_envelope=build, deliver_core=core, deliver_runner=runner, durable_dispatch=True,
    )
    assert result.counts.acknowledged == 1, result.items
    job.refresh_from_db()
    assert attempts.objects.filter(job_id=job.id, runner_exec_handle=job.runner_exec_handle).count() == 1
