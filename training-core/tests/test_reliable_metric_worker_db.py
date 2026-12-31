"""Real business-log storage and declared-data metric reconciliation regression tests."""
from contextlib import contextmanager
from decimal import Decimal
from hashlib import sha256
from threading import Event, Thread
from uuid import UUID, uuid4, NAMESPACE_URL, uuid5

import pytest
from django.db import connections
from django.db.models import F as Field
from django.utils import timezone

import training_core_test_factories as F
from backend.repositories.log_ingest import LogIngestRepository
from test_business_output_new_storage import setup
from backend.services import reliable_metric_worker as worker
from src.apps.core.business_logs.contracts import LogEventV1, LogScope
from src.apps.core.business_logs.routing import ensure_default_routing
from src.apps.core.business_logs.service import BusinessLogService
from src.apps.core.business_logs import execution_metric_range as host
from src.apps.plugin.core.invocation import PluginInvocationContext, InvocationContextManager
from src.apps.plugin.core.manager import plugin_manager
from src.plugin_sdk.runtime import bind_context

pytestmark = pytest.mark.django_db(transaction=True)

_EMPTY = sha256(b'').hexdigest()


@contextmanager
def _metric_context(caller='training-core', name='reconcile_reliable_metrics', capability='plugin.worker', actor=None, projects=()):
    invocation = PluginInvocationContext(caller, 'training-core', capability, name, actor_user_id=actor, project_ids=projects)
    with InvocationContextManager(invocation):
        context = plugin_manager.registry.get_plugin('training-core')._bound_sdk_context()
        with bind_context(context):
            yield context


def _job():
    project = F.make_project(owner_user_id=7)
    experiment = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    return F.get_model('TrainingJob').objects.create(
        id=uuid4(), project_id=project.id, experiment_id=experiment.id, submitted_by_user_id=7,
        state='completed', runner_kind='venv', runner_exec_handle='metric-execution', assigned_node_uuids_json=['node-1'],
        env_preset_version_id=env.id, gpu_request_json={'count': 0, 'kind': 'cpu'},
        estimated_gpu_hours=Decimal(0), reserved_gpu_hours=Decimal(0), max_runtime_seconds=3600,
        entrypoint='train.py', idempotency_key=f'job-{uuid4()}',
    )


def _cursor(job, *, key=None, handle=None, frames=(), old_last=-1, old_stdout=b'', terminal=True):
    handle = handle or job.runner_exec_handle
    offsets = {'stdout': len(old_stdout), 'stderr': 0}
    for stream, body in frames:
        offsets[stream] += body if type(body) is int else len(body)
    end = old_last + 1 + len(frames)
    import base64
    return F.get_model('TrainingReliableOutputCursor').objects.create(
        id=key or uuid4(), idempotency_key=f'metric-cursor-{uuid4()}',
        job_id=job.id, project_id=job.project_id, exec_handle_id=handle, node_uuid='node-1', runner_kind='venv',
        next_sequence=end, metric_next_sequence=old_last + 1, old_last_seq=old_last,
        stdout_offset=offsets['stdout'], stderr_offset=offsets['stderr'],
        stdout_tail_digest=_EMPTY, stderr_tail_digest=_EMPTY,
        stdout_metric_tail=base64.b64encode(old_stdout).decode('ascii'),
        stderr_diagnostic_tail='',
        terminal_final_sequence=end - 1 if terminal else None, terminal_ack_sequence=end - 1 if terminal else None,
    )


def _append(cursor, frames, *, start=None, offsets=None, historical=False):
    ensure_default_routing()
    start = cursor.old_last_seq + 1 if start is None else start
    offsets = dict(offsets or {'stdout': 0, 'stderr': 0})
    scope = LogScope('training-core', str(cursor.project_id), ('output',),
                     allowed_resource_ids=(str(cursor.job_id),), allowed_execution_ids=(cursor.exec_handle_id,))
    now = timezone.now()
    events = []
    for sequence, (stream, body) in enumerate(frames, start):
        event_id = str(uuid5(NAMESPACE_URL, f'tenon:training_output:{cursor.project_id}:{cursor.job_id}:{cursor.exec_handle_id}:{sequence}'))
        events.append(LogEventV1(
            event_id=event_id, owner='training-core', scope_id=str(cursor.project_id), kind='output',
            resource_type='training_job', resource_id=str(cursor.job_id), execution_id=cursor.exec_handle_id,
            stream=stream, seq=sequence, source_offset=offsets[stream], stored_offset=offsets[stream],
            occurred_at=now, accepted_at=now, record_type='gap' if type(body) is int else 'fragment',
            body=b'' if type(body) is int else body,
            attrs=({'history_only': historical, 'gap_size': body, 'observed_from_ms': 100, 'observed_to_ms': 101}
                   if type(body) is int else {'history_only': historical}),
        ))
        offsets[stream] += body if type(body) is int else len(body)
    result = BusinessLogService().append_batch(scope, tuple(events), prefer_queue=False, fallback_to_staging=True)
    assert [item.status for item in result.items] == ['accepted'] * len(frames)
    return offsets


def test_legacy_boundary_terminal_projection_no_receipts_and_repeat(monkeypatch):
    job = _job()
    old = b'{"step":2,"metrics":{"loss":'
    frames = [('stderr', b'diagnostic\n'), ('stdout', b'0.123}}\n'),
              ('stdout', b'{"step":3,"metric":"loss","value":0.11}\n')]
    cursor = _cursor(job, frames=frames, old_last=4, old_stdout=old)
    _append(cursor, frames, offsets={'stdout': len(old), 'stderr': 0})
    assert not F.get_model('TrainingReliableOutputBatchReceipt').objects.filter(cursor_id=cursor.id).exists()
    seen = []
    monkeypatch.setattr('backend.services.job_telemetry_stream.publish_job_telemetry_update',
                        lambda *a, **kw: seen.append(kw['kind']))
    with _metric_context() as context:
        with pytest.raises(PermissionError):
            context.business_logs.execution_read_confirmed_range(cursor_id=str(cursor.id), start=4, end=6)
        with pytest.raises(PermissionError):
            context.business_logs.execution_read_confirmed_range(cursor_id=str(cursor.id), start=5, end=9)
        rows = context.business_logs.execution_read_confirmed_range(cursor_id=str(cursor.id), start=5, end=8)
        assert [row['sequence'] for row in rows['frames']] == [5, 6, 7]
        assert worker.process_metric_cursor(context, str(cursor.id)) == (3, 2)
        assert worker.process_metric_cursor(context, str(cursor.id)) == (0, 0)
    cursor.refresh_from_db()
    assert cursor.next_sequence == cursor.metric_next_sequence == 8
    assert cursor.terminal_final_sequence == cursor.terminal_ack_sequence == 7
    assert cursor.stderr_diagnostic_tail == ''
    assert seen == ['job_metric']
    assert list(F.get_model('TrainingJobMetric').objects.filter(job_id=job.id).order_by('step').values_list('step', 'name', 'value')) == [
        (2, 'loss', Decimal('0.123')), (3, 'loss', Decimal('0.11')),
    ]


def test_host_range_permission_unknown_worker_route_and_plugin():
    job = _job()
    frames = [('stdout', b'{"step":1,"loss":0.5}\n')]
    cursor = _cursor(job, frames=frames)
    _append(cursor, frames)
    for caller, name, capability, actor in (
        ('other-plugin', 'reconcile_reliable_metrics', 'plugin.worker', None),
        ('training-core', 'unknown_worker', 'plugin.worker', None),
        ('training-core', 'reconcile_reliable_metrics', 'plugin.route', None),
        ('training-core', 'reconcile_reliable_metrics', 'plugin.worker', 2),
    ):
        with _metric_context(caller=caller, name=name, capability=capability, actor=actor):
            with pytest.raises(PermissionError):
                host.execution_read_confirmed_range('training-core', cursor_id=str(cursor.id), start=0, end=1)
            with pytest.raises(PermissionError):
                host.execution_pending_metric_cursors('training-core', limit=16)
    with _metric_context(projects=(str(uuid4()),)):
        with pytest.raises(PermissionError):
            host.execution_read_confirmed_range('training-core', cursor_id=str(cursor.id), start=0, end=1)
        assert host.execution_pending_metric_cursors('training-core', limit=16)['cursor_ids'] == []
    with _metric_context():
        with pytest.raises(PermissionError):
            host.execution_read_confirmed_range('other-plugin', cursor_id=str(cursor.id), start=0, end=1)
        with pytest.raises(ValueError):
            host.execution_read_confirmed_range('training-core', cursor_id=str(cursor.id), start=0, end=33)
        with pytest.raises(PermissionError):
            host.execution_read_confirmed_range('training-core', cursor_id=str(uuid4()), start=0, end=1)


def test_metric_write_failure_rolls_back_and_retries(monkeypatch):
    job = _job()
    frames = [('stdout', b'{"step":1,"loss":0.5}\n')]
    cursor = _cursor(job, frames=frames)
    _append(cursor, frames)
    original = LogIngestRepository.record_reliable_json_metrics_in_transaction

    def fail_after_write(self, *args, **kwargs):
        original(self, *args, **kwargs)
        raise RuntimeError('synthetic relational error')

    monkeypatch.setattr(LogIngestRepository, 'record_reliable_json_metrics_in_transaction', fail_after_write)
    with _metric_context() as context:
        with pytest.raises(RuntimeError, match='synthetic relational error'):
            worker.process_metric_cursor(context, str(cursor.id))
        cursor.refresh_from_db()
        assert cursor.metric_next_sequence == 0 and cursor.next_sequence == 1
        assert not F.get_model('TrainingJobMetric').objects.filter(job_id=job.id).exists()
        monkeypatch.setattr(LogIngestRepository, 'record_reliable_json_metrics_in_transaction', original)
        monkeypatch.setattr('backend.services.job_telemetry_stream.publish_job_telemetry_update', lambda *a, **kw: None)
        assert worker.process_metric_cursor(context, str(cursor.id)) == (1, 1)
        assert worker.process_metric_cursor(context, str(cursor.id)) == (0, 0)
    assert F.get_model('TrainingJobMetric').objects.filter(job_id=job.id).count() == 1


def test_slow_parse_does_not_lock_confirmed_cursor_and_does_not_overwrite_new_ack(monkeypatch):
    job = _job()
    frames = [('stdout', b'{"step":1,"loss":0.5}\n')]
    cursor = _cursor(job, frames=frames, terminal=False)
    offsets = _append(cursor, frames)
    entered, release = Event(), Event()
    original = worker._parse_frames
    errors, results = [], []

    def slow_parse(*args):
        entered.set()
        if not release.wait(10):
            raise RuntimeError('test release timeout')
        return original(*args)

    monkeypatch.setattr(worker, '_parse_frames', slow_parse)
    monkeypatch.setattr('backend.services.job_telemetry_stream.publish_job_telemetry_update', lambda *a, **kw: None)

    def reconcile():
        try:
            with _metric_context() as context:
                results.append(worker.process_metric_cursor(context, str(cursor.id)))
        except BaseException as exc:
            errors.append(exc)
        finally:
            connections.close_all()

    thread = Thread(target=reconcile)
    thread.start()
    try:
        assert entered.wait(10)
        # A separate connection commits new confirmed output while the metric
        # parser is deliberately blocked outside its relational transaction.
        next_frames = [('stdout', b'{"step":2,"loss":0.4}\n')]
        _append(cursor, next_frames, start=1, offsets=offsets)
        model = F.get_model('TrainingReliableOutputCursor')
        assert model.objects.filter(id=cursor.id, next_sequence=1).update(
            next_sequence=2, stdout_offset=offsets['stdout'] + len(next_frames[0][1]), version=Field('version') + 1,
        ) == 1
        cursor.refresh_from_db()
        assert cursor.next_sequence == 2 and cursor.metric_next_sequence == 0
    finally:
        release.set()
        thread.join(10)
    assert not thread.is_alive() and not errors
    assert results == [(1, 1)]
    cursor.refresh_from_db()
    assert cursor.next_sequence == 2 and cursor.metric_next_sequence == 1
    monkeypatch.setattr(worker, '_parse_frames', original)
    with _metric_context() as context:
        assert worker.process_metric_cursor(context, str(cursor.id)) == (1, 1)
    cursor.refresh_from_db()
    assert cursor.next_sequence == cursor.metric_next_sequence == 2


def test_sweep_advances_past_failure_and_wraps_for_retry(monkeypatch):
    job = _job()
    ids = []
    for index in range(1, 18):
        cursor = _cursor(job, key=UUID(int=index), handle=f'metric-scan-{index}', frames=[('stdout', b'log')])
        ids.append(str(cursor.id))
    attempted = []
    def process(_context, cursor_id):
        attempted.append(cursor_id)
        if cursor_id == ids[0]:
            raise RuntimeError('synthetic backend unavailable')
        return 1, 0
    monkeypatch.setattr(worker, 'process_metric_cursor', process)
    with _metric_context() as context:
        cache = context.cache.namespace(worker._SCAN_CACHE)
        cache.set(key=worker._SCAN_KEY, value='', ttl_seconds=worker._SCAN_TTL)
        first = worker.reconcile_reliable_metrics({})
        assert first == {'scanned': 16, 'processed': 15, 'written': 0, 'failed': 1}
        assert cache.get(key=worker._SCAN_KEY) == ids[15]
        second = worker.reconcile_reliable_metrics({})
        assert second == {'scanned': 1, 'processed': 1, 'written': 0, 'failed': 0}
        assert attempted[-1] == ids[16]
        assert cache.get(key=worker._SCAN_KEY) == ''
        third = worker.reconcile_reliable_metrics({})
        assert third['failed'] == 1
        assert attempted.count(ids[0]) == 2


def test_actual_batch_ack_and_cleanup_continue_while_metrics_are_slow(setup, monkeypatch):
    from dataclasses import fields
    from time import monotonic
    from test_reliable_logs import frame as make_frame
    from test_business_output_new_storage import batch_invocation
    from backend.services.reliable_logs import ReliableFrame, ReliableOutputScope
    from backend.services.reliable_batches import cleanup_batch_receipts
    from src.apps.plugin.core.invocation import bind_authenticated_node_action

    job, _client, store, _invocation, _ports = setup
    jid = str(job.id)
    def typed(*args):
        value = make_frame(*args)
        return ReliableFrame(**{field.name: getattr(value, field.name) for field in fields(value)})

    first = typed(jid, 0, 'stdout', 0, b'{"step":1,"loss":0.5}\n')
    second = typed(jid, 1, 'stdout', len(first.redacted), b'{"step":2,"loss":0.4}\n', first.redacted)
    with InvocationContextManager(batch_invocation()), bind_authenticated_node_action('node-1', 'plugin:training-runner-venv:output_batch'):
        assert store.store_batch((first,))['ack_global_seq'] == 0
    cursor = F.get_model('TrainingReliableOutputCursor').objects.get(job_id=job.id)
    assert cursor.metric_next_sequence == 0
    assert not F.get_model('TrainingJobMetric').objects.filter(job_id=job.id).exists()

    entered, release = Event(), Event()
    original = worker._parse_frames
    errors, results = [], []
    def slow_parse(*args):
        entered.set()
        if not release.wait(15):
            raise RuntimeError('test release timeout')
        return original(*args)
    monkeypatch.setattr(worker, '_parse_frames', slow_parse)
    monkeypatch.setattr('backend.services.job_telemetry_stream.publish_job_telemetry_update', lambda *a, **kw: None)
    def reconcile():
        try:
            with _metric_context() as context:
                results.append(worker.process_metric_cursor(context, str(cursor.id)))
        except BaseException as exc:
            errors.append(exc)
        finally:
            connections.close_all()
    thread = Thread(target=reconcile)
    thread.start()
    try:
        assert entered.wait(10)
        started = monotonic()
        with InvocationContextManager(batch_invocation()), bind_authenticated_node_action('node-1', 'plugin:training-runner-venv:output_batch'):
            assert store.store_batch((second,))['ack_global_seq'] == 1
        assert monotonic() - started < 10
        store.seal(ReliableOutputScope(jid, 'execution-1', 'node-1', 'venv'), 1, False, 1)
        outcome = cleanup_batch_receipts(store.data, str(cursor.id), jid, str(job.project_id))
        assert outcome['remaining'] == 0
        assert not F.get_model('TrainingReliableOutputBatchReceipt').objects.filter(cursor_id=cursor.id).exists()
        cursor.refresh_from_db()
        assert cursor.next_sequence == 2 and cursor.metric_next_sequence == 0
    finally:
        release.set()
        thread.join(15)
    assert not thread.is_alive() and not errors
    assert results == [(1, 1)]
    monkeypatch.setattr(worker, '_parse_frames', original)
    with _metric_context():
        assert worker.reconcile_reliable_metrics({'cursor_id': str(cursor.id)}) == {
            'scanned': 1, 'processed': 1, 'written': 1, 'failed': 0,
        }
    cursor.refresh_from_db()
    assert cursor.next_sequence == cursor.metric_next_sequence == 2
    assert F.get_model('TrainingJobMetric').objects.filter(job_id=job.id).count() == 2


def test_historical_attempt_advances_only_its_cursor_and_does_not_modify_current_curves(monkeypatch):
    from backend.repositories.log_ingest import LogMetricDraft
    from src.plugin_sdk.errors import PluginConflictError
    job = _job()
    F.get_model('TrainingJobAttempt').objects.create(
        id=uuid4(), job_id=job.id, project_id=job.project_id, experiment_id=job.experiment_id,
        runner_exec_handle='previous-execution', runner_kind='venv', assigned_node_uuids_json=['node-1'],
        state='completed', idempotency_key=f'old-attempt-{uuid4()}',
    )
    frames = [('stdout', b'{"step":1,"loss":9.9}\n')]
    old_cursor = _cursor(job, handle='previous-execution', frames=frames)
    _append(old_cursor, frames)
    monkeypatch.setattr('backend.services.job_telemetry_stream.publish_job_telemetry_update', lambda *a, **kw: None)
    with _metric_context() as context:
        assert worker.process_metric_cursor(context, str(old_cursor.id)) == (1, 0)
        assert not F.get_model('TrainingJobMetric').objects.filter(job_id=job.id).exists()
        repository = LogIngestRepository(context.data)
        metrics = ((3, (LogMetricDraft(1, 'loss', Decimal('0.5')),)),)
        with context.data.transaction() as tx:
            assert repository.record_reliable_json_metrics_in_transaction(tx, str(job.id), job.runner_exec_handle, metrics) == 1
        with context.data.transaction() as tx:
            assert repository.record_reliable_json_metrics_in_transaction(tx, str(job.id), job.runner_exec_handle, metrics) == 0
        with pytest.raises(PluginConflictError):
            with context.data.transaction() as tx:
                repository.record_reliable_json_metrics_in_transaction(tx, str(job.id), job.runner_exec_handle,
                    ((3, (LogMetricDraft(1, 'loss', Decimal('0.4')),)),))
    old_cursor.refresh_from_db()
    assert old_cursor.metric_next_sequence == old_cursor.next_sequence == 1
    assert list(F.get_model('TrainingJobMetric').objects.filter(job_id=job.id).values_list('name', 'value')) == [
        ('loss', Decimal('0.5')),
    ]


def test_confirmed_typed_gap_advances_metrics_without_splicing_or_changing_ack(monkeypatch):
    job = _job()
    first = b'{"step":1,"loss":'
    suffix = b'{"step":99,"loss":0.01}\n'
    frames = [('stdout', first), ('stdout', 99), ('stdout', suffix),
              ('stdout', b'{"step":2,"loss":'), ('stderr', 31), ('stdout', b'0.4}\n')]
    cursor = _cursor(job, frames=frames)
    _append(cursor, frames)
    now = timezone.now()
    scope = LogScope('training-core', str(cursor.project_id), ('output',),
                     allowed_resource_ids=(str(cursor.job_id),), allowed_execution_ids=(cursor.exec_handle_id,))
    terminal_gap = LogEventV1(
        event_id=str(uuid5(NAMESPACE_URL, f'tenon:training_output_gap:{cursor.project_id}:{cursor.job_id}:{cursor.exec_handle_id}')),
        owner='training-core', scope_id=str(cursor.project_id), kind='output',
        resource_type='training_job', resource_id=str(cursor.job_id), execution_id=cursor.exec_handle_id,
        occurred_at=now, accepted_at=now, record_type='gap',
        attrs={'reason': 'capture_incomplete', 'terminal_final_sequence': cursor.terminal_final_sequence},
    )
    assert BusinessLogService().append_batch(scope, (terminal_gap,), prefer_queue=False, fallback_to_staging=True).items[0].status == 'accepted'
    monkeypatch.setattr('backend.services.job_telemetry_stream.publish_job_telemetry_update', lambda *a, **kw: None)
    with _metric_context() as context:
        rows = context.business_logs.execution_read_confirmed_range(cursor_id=str(cursor.id), start=0, end=6)['frames']
        assert rows[1]['gap_size'] == 99 and rows[1]['body'] == b''
        assert rows[4]['gap_size'] == 31 and rows[4]['stream'] == 'stderr'
        assert rows[2]['offset'] == len(first) + 99
        assert worker.process_metric_cursor(context, str(cursor.id)) == (6, 1)
        assert worker.process_metric_cursor(context, str(cursor.id)) == (0, 0)
    cursor.refresh_from_db()
    assert cursor.next_sequence == cursor.metric_next_sequence == 6
    assert cursor.terminal_final_sequence == cursor.terminal_ack_sequence == 5
    assert cursor.stderr_diagnostic_tail == ''
    assert list(F.get_model('TrainingJobMetric').objects.filter(job_id=job.id).values_list('step', 'name', 'value')) == [
        (2, 'loss', Decimal('0.4')),
    ]


def test_gap_claim_exceeding_confirmed_stream_offset_is_rejected():
    job = _job()
    cursor = _cursor(job, frames=[('stdout', 2)])
    _append(cursor, [('stdout', 3)])
    with _metric_context() as context:
        with pytest.raises(RuntimeError, match='exceeds stored stream offset'):
            context.business_logs.execution_read_confirmed_range(cursor_id=str(cursor.id), start=0, end=1)
    cursor.refresh_from_db()
    assert cursor.next_sequence == 1 and cursor.metric_next_sequence == 0



def test_real_gap_ack_receipt_cleanup_and_metric_recovery(setup, monkeypatch):
    from dataclasses import fields
    from test_reliable_logs import frame as make_frame
    from test_business_output_new_storage import batch_invocation
    from backend.services.reliable_logs import ReliableFrame, ReliableGap, ReliableOutputScope
    from backend.services.reliable_batches import cleanup_batch_receipts
    from src.apps.plugin.core.invocation import bind_authenticated_node_action

    job, _client, store, _invocation, _ports = setup
    jid = str(job.id)
    first_body = b'{"step":1,"loss":'
    suffix_body = b'{"step":99,"loss":0.01}\n{"step":2,"loss":0.4}\n'
    def typed(*args):
        value = make_frame(*args)
        return ReliableFrame(**{field.name: getattr(value, field.name) for field in fields(value)})

    first = typed(jid, 0, 'stdout', 0, first_body)
    gap = ReliableGap.parse(jid, 'execution-1', 'node-1', 'venv', sequence=1, stream='stdout',
                            stream_offset=len(first_body), gap_size=99,
                            observed_from_ms=1760000000000, observed_to_ms=1760000000001)
    following = typed(jid, 2, 'stdout', len(first_body) + 99, suffix_body)
    from src.apps.plugin.core.invocation import create_invocation_context
    gap_call = create_invocation_context(caller_plugin_id='training-runner-venv', target_plugin_id='training-core',
                                         capability='plugin.api', callable_name='training.logs.commit_gap')
    with InvocationContextManager(batch_invocation()), bind_authenticated_node_action('node-1', 'plugin:training-runner-venv:output_batch'):
        assert store.store_batch((first,))['ack_global_seq'] == 0
    with InvocationContextManager(gap_call), bind_authenticated_node_action('node-1', 'plugin:training-runner-venv:output_batch'):
        assert store.store_batch((gap,))['ack_global_seq'] == 1
    with InvocationContextManager(batch_invocation()), bind_authenticated_node_action('node-1', 'plugin:training-runner-venv:output_batch'):
        assert store.store_batch((following,))['ack_global_seq'] == 2
    cursor = F.get_model('TrainingReliableOutputCursor').objects.get(job_id=job.id)
    assert cursor.next_sequence == 3 and cursor.metric_next_sequence == 0
    assert not F.get_model('TrainingJobMetric').objects.filter(job_id=job.id).exists()
    store.seal(ReliableOutputScope(jid, 'execution-1', 'node-1', 'venv'), 2, True, 2)
    assert cleanup_batch_receipts(store.data, str(cursor.id), jid, str(job.project_id))['remaining'] == 0
    monkeypatch.setattr('backend.services.job_telemetry_stream.publish_job_telemetry_update', lambda *a, **kw: None)
    with _metric_context() as context:
        assert worker.process_metric_cursor(context, str(cursor.id)) == (3, 1)
    cursor.refresh_from_db()
    assert cursor.metric_next_sequence == cursor.next_sequence == 3
    assert list(F.get_model('TrainingJobMetric').objects.filter(job_id=job.id).values_list('step', 'name', 'value')) == [
        (2, 'loss', Decimal('0.4')),
    ]
