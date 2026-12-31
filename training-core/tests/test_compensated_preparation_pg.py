"""PostgreSQL compensation and authenticated stale preparation regression."""
import base64
from uuid import uuid4

import pytest
from django.utils import timezone
from src.apps.plugin.core.invocation import bind_authenticated_node_action
from src.apps.core.business_logs.models import DjangoLogRecord, LogDelivery
from src.plugin_sdk.data import RecordKey, UpdateRecord
from src.plugin_sdk.errors import PluginConflictError
from src.plugin_sdk.runner_dispatch import RunnerDispatchCompensatedError
from backend.repositories import dispatch_ledger as ledger
from backend.services.job_deletion import touch_job
from backend.scheduler.repositories import SchedulerDataRepository
from backend.scheduler.services.scheduler_delivery_v3 import deliver_prepared_single_entries
from test_dispatch_ledger_pg import _prepare
from test_reliable_logs import Ports
import training_core_test_factories as F

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.postgresql]


def _prepare_proven(monkeypatch, error=RunnerDispatchCompensatedError):
    data, repo, job, batch, build, core = _prepare('venv')
    seen = []
    original = SchedulerDataRepository.retry_compensated_queue_entry

    def crash(*args, **kwargs):
        raise RuntimeError('test restart after compensation proof')
    monkeypatch.setattr(SchedulerDataRepository, 'retry_compensated_queue_entry', crash)

    def runner(_plugin, _api, _ref, payload):
        handle = 'dispatch-' + payload['dispatch_id']
        from backend.services.tracking import _repo, _ensure_attempt_row
        with data.transaction() as tx:
            touch_job(tx, str(job.id), str(job.project_id), dispatch_source='tracking-attempt')
            current = F.get_model('TrainingJob').objects.get(pk=job.id)
            _ensure_attempt_row(_repo(tx), current, runner_exec_handle=handle,
                                runner_kind='venv', assigned_node_uuids=('node-1',),
                                assigned_gpu_alloc_ids=(), state='running')
        seen.append(handle)
        raise error('fixture confirms no runtime admitted')

    outcome = deliver_prepared_single_entries(batch, repo, build_envelope=build,
        deliver_core=core, deliver_runner=runner, durable_dispatch=True)
    assert outcome.counts.uncertain == 1 and len(seen) == 1
    monkeypatch.setattr(SchedulerDataRepository, 'retry_compensated_queue_entry', original)
    job.refresh_from_db()
    assert ledger._payload(ledger._lookup(data, seen[0]))['phase'] == 'compensating'
    return data, repo, job, seen[0]


def _requeue(data, repo, job, handle):
    def reset(tx):
        rows = tx.repository('TrainingJob')
        current = rows.get(key=RecordKey(str(job.id)))
        rows.update(current.key, UpdateRecord({
            'state': 'queued', 'runner_exec_handle': '', 'runner_kind': '',
            'assigned_node_uuids_json': [], 'assigned_gpu_alloc_ids_json': [],
            'state_changed_at': timezone.now(),
        }), expected_version=current.version)
        repo.complete_dispatch_compensation_in_transaction(tx, handle)
    return repo.retry_compensated_queue_entry(job_id=str(job.id), error_message='proven compensation',
        retry_limit=5, sync_job=reset, ledger_handle=handle)


def _log_api(monkeypatch, data):
    from backend.services import log_ingest
    from backend.services.log_ingest_v3 import IDORError, LogIngestDependencies, LogIngestV3Service
    ports = Ports()
    service = LogIngestV3Service(data, ports.deps(dependency_type=LogIngestDependencies))
    monkeypatch.setattr(log_ingest, 'log_ingest_service_v3', lambda _plugin: service)
    return log_ingest.api_store_runner_log_chunk, ports, IDORError


def _call(api, job, handle, *, preparation=True, caller='training-runner-venv',
          node='node-1', action='plugin:training-runner-venv:output', projects=(), offset=1):
    def invoke():
        return api(str(job.id), stream='stderr', offset=offset,
            data_base64=base64.b64encode(b'[pip] bounded test record\n').decode(),
            exec_handle_id=handle, preparation=preparation)
    with F.sdk_call_context(caller_plugin_id=caller, callable_name='training.logs.store_chunk', project_ids=projects):
        if node is None:
            return invoke()
        with bind_authenticated_node_action(node, action):
            return invoke()


def test_exact_compensation_closes_only_matching_attempt_and_stale_prep_is_terminal(monkeypatch):
    data, repo, job, handle = _prepare_proven(monkeypatch)
    Attempts = F.get_model('TrainingJobAttempt')
    exact = Attempts.objects.get(job_id=job.id, runner_exec_handle=handle)
    other = Attempts.objects.create(job_id=job.id, project_id=job.project_id, experiment_id=job.experiment_id,
        attempt_no=exact.attempt_no + 1, runner_exec_handle='dispatch-'+'e'*64, runner_kind='venv',
        assigned_node_uuids_json=['node-1'], state='running', idempotency_key=f'test-{uuid4()}')
    assert _requeue(data, repo, job, handle)['retried']
    exact.refresh_from_db(); other.refresh_from_db(); job.refresh_from_db()
    assert exact.state == 'failed' and exact.finished_at is not None
    assert exact.failure_type == 'dispatch_compensated' and '执行资源已回收' in exact.failure_reason
    assert exact.exit_code is None and other.state == 'running' and other.finished_at is None
    assert job.state == 'queued' and not job.runner_exec_handle
    assert ledger._payload(ledger._lookup(data, handle))['phase'] == 'compensated'
    # A later attempt may already own the current binding. Old preparation
    # acknowledgement must not update job, write a blob, event or log row.
    F.get_model('TrainingJob').objects.filter(pk=job.id).update(
        runner_exec_handle=other.runner_exec_handle, runner_kind='venv', state='allocating',
        assigned_node_uuids_json=['node-1'])
    job.refresh_from_db()
    initial_version = job.version
    outbox = F.get_model('JobOutboxEvent').objects.filter(aggregate_id=job.id).count()
    api, ports, idor_error = _log_api(monkeypatch, data)
    for _ in range(3):
        assert _call(api, job, handle, projects=(str(job.project_id),)) == {
            'stored': False, 'status': 'stale_compensated'}
    for args in (
        {'node': None}, {'node': 'wrong-node'}, {'action': 'plugin:training-runner-venv:output_frame'},
        {'caller': 'training-runner-docker'}, {'projects': (str(uuid4()),)}, {'preparation': False},
        {'offset': 100_000_001},
    ):
        with pytest.raises(idor_error):
            _call(api, job, handle, **args)
    for wrong in ('dispatch-'+'f'*64,):
        with pytest.raises(idor_error):
            _call(api, job, wrong)
    job.refresh_from_db(); other.refresh_from_db()
    assert job.version == initial_version and other.state == 'running'
    assert not ports.writes and not ports.business_writes and not ports.pushes
    assert F.get_model('JobOutboxEvent').objects.filter(aggregate_id=job.id).count() == outbox
    assert not F.get_model('TrainingJobLogChunk').objects.filter(job_id=job.id).exists()
    assert not DjangoLogRecord.objects.filter(resource_id=str(job.id)).exists()
    assert not LogDelivery.objects.filter(resource_id=str(job.id)).exists()


def test_wrong_attempt_binding_aborts_compensation_transaction(monkeypatch):
    data, repo, job, handle = _prepare_proven(monkeypatch)
    row = F.get_model('TrainingJobAttempt').objects.get(job_id=job.id, runner_exec_handle=handle)
    F.get_model('TrainingJobAttempt').objects.filter(pk=row.pk).update(assigned_node_uuids_json=['wrong-node'])
    with pytest.raises(PluginConflictError, match='binding mismatch'):
        _requeue(data, repo, job, handle)
    job.refresh_from_db(); row.refresh_from_db()
    assert job.state == 'allocating' and job.runner_exec_handle == handle
    assert row.state == 'running' and row.finished_at is None
    assert repo.get_queue_entry_by_job(str(job.id)).state == 'allocating'
    assert F.get_model('NodeComputeReservation').objects.filter(job_id=job.id, active=True).count() == 1
    assert ledger._payload(ledger._lookup(data, handle))['phase'] == 'compensating'



def test_terminal_compensation_preserves_specific_proven_failure(monkeypatch):
    class RunnerDependencyMissingError(RunnerDispatchCompensatedError):
        pass
    data, repo, job, handle = _prepare_proven(monkeypatch, RunnerDependencyMissingError)
    F.get_model('TrainingJob').objects.filter(pk=job.id).update(
        state='failed', finished_at=timezone.now(), actual_gpu_hours=0)
    repo.complete_terminal_queue_entry(job_id=str(job.id), last_error='dependency_missing')
    repo.finalize_terminal_dispatch_compensation(handle)
    attempt = F.get_model('TrainingJobAttempt').objects.get(job_id=job.id, runner_exec_handle=handle)
    assert attempt.state == 'failed' and attempt.finished_at is not None
    assert attempt.failure_type == 'dependency_missing' and '训练启动依赖缺失' in attempt.failure_reason
    assert attempt.exit_code is None
    previous = (attempt.version, attempt.finished_at, attempt.failure_reason)
    repo.finalize_terminal_dispatch_compensation(handle)
    attempt.refresh_from_db()
    assert (attempt.version, attempt.finished_at, attempt.failure_reason) == previous
    assert ledger._payload(ledger._lookup(data, handle))['phase'] == 'compensated'
