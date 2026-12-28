"""Real declared-data persistence: formal V8 Venv frames preserve V6 actual metrics."""
from decimal import Decimal
from uuid import uuid4

import pytest

import training_core_test_factories as F
from backend.repositories.log_ingest import LogIngestRepository
from backend.services.framework_log_metrics import parse_framework_metrics
from backend.services.log_ingest_v3 import LogIngestDependencies, LogIngestV3Service
from backend.services.reliable_logs import ReliableLogStore, ReliableOutputScope
from backend.dtos import ActorContext
from test_framework_log_metrics import PPO
from test_reliable_logs import Ports, frame

pytestmark = pytest.mark.django_db(transaction=True)

# Production retained formal stdout from actual Producer P4 YOLO26 and Campus
# P4 YOLO11 runs. CR progress and one repeated best-model validation are kept
# distinct, without treating partial batches as epoch data.
PRODUCER = b'''      Epoch    GPU_mem   box_loss   cls_loss    l1_loss  Instances       Size\r\n        1/1     0.502G      2.019      7.868    0.01399         40        320: 0%\r        1/1     0.512G      2.141       8.15    0.01169         45        320: 100% 13/13 2.0it/s 6.7s\r\n                 Class     Images  Instances      Box(P          R      mAP50  mAP50-95): 100% 2/2 2.8it/s 0.7s\r\n                   all         13        160     0.0037      0.016   0.000678   0.000424\r\n                 Class     Images  Instances      Box(P          R      mAP50  mAP50-95): 100% 2/2\n                   all         13        160    0.00341      0.016   0.000633   0.000392\n'''
CAMPUS = b'''      Epoch    GPU_mem   box_loss   cls_loss   dfl_loss  Instances       Size\n        1/1     0.447G       5.48      3.839      3.902         20        320: 100% 83/83 3.3it/s 24.9s\r\nClass Images Instances Box(P R mAP50 mAP50-95): 100% 4/4\r\nall 32 267 0 0 0 0\r\nClass Images Instances Box(P R mAP50 mAP50-95): 100% 4/4\nall 32 267 0 0 0 0\n'''


def _make_job(project, exp, env):
    return F.get_model('TrainingJob').objects.create(
        id=uuid4(), project_id=project.id, experiment_id=exp.id, submitted_by_user_id=7,
        state='running', runner_kind='venv', runner_exec_handle='execution-1',
        assigned_node_uuids_json=['node-1'], env_preset_version_id=env.id,
        gpu_request_json={'count': 0, 'kind': 'cpu'}, estimated_gpu_hours=Decimal(0),
        reserved_gpu_hours=Decimal(0), max_runtime_seconds=3600, entrypoint='train.py',
        idempotency_key=f'job-{uuid4()}')


def _rows(job):
    return {(step, name, value) for step, name, value in F.get_model('TrainingJobMetric').objects
            .filter(job_id=job.id).values_list('step', 'name', 'value')}


def test_actual_framework_frames_are_atomic_replay_safe_and_keep_legacy_preview(monkeypatch):
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    data = plugin.ctx.data
    project = F.make_project(owner_user_id=7)
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    for source, step_size in ((PPO, 219), (PRODUCER, 97), (CAMPUS, 83)):
        job = _make_job(project, exp, env)
        jid = str(job.id)
        ports = Ports()
        service = LogIngestV3Service(data, ports.deps(LogIngestDependencies))
        service.open_reliable_output(ReliableOutputScope(jid,"execution-1","node-1","venv"))
        frames = [frame(jid, 0, 'stderr', 0, PPO)]  # Never parse stderr.
        # Force a CR/LF split in addition to ordinary arbitrary byte boundaries.
        cuts = sorted({0, len(source), *range(0, len(source), step_size),
                       *(p+1 for p in range(len(source)-1) if source[p:p+2] == b'\r\n')})
        for i, (offset, end) in enumerate(zip(cuts, cuts[1:]), start=1):
            frames.append(frame(jid, i, 'stdout', offset, source[offset:end], source[max(0, offset-65536):offset]))
        for f in frames:
            assert service.store_reliable_frame(f)['ack_global_seq'] == f.sequence
        expected = {(x.draft.step, x.draft.name, x.draft.value) for x in parse_framework_metrics(source)}
        assert expected and _rows(job) == expected
        assert len(expected) == F.get_model('TrainingJobMetric').objects.filter(job_id=job.id).count()
        for f in frames:
            assert service.store_reliable_frame(f)['ack_global_seq'] == frames[-1].sequence
        assert _rows(job) == expected
        assert len(expected) == F.get_model('TrainingJobMetric').objects.filter(job_id=job.id).count()
        assert len(ports.writes) == len(frames)
        if source == PPO:
            assert (64, 'sb3/rollout/ep_rew_mean', Decimal('-5.72')) in expected
            assert (128, 'sb3/train/loss', Decimal('3.37')) in expected
        if source == PRODUCER:
            assert (1, 'yolo/train/l1_loss', Decimal('0.01169')) in expected
            assert (1, 'yolo/val/mAP50', Decimal('0.000678')) in expected
            assert not any(name == 'yolo/val/mAP50' and value == Decimal('0.000633') for _,name,value in expected)
        if source == CAMPUS:
            assert (1, 'yolo/train/dfl_loss', Decimal('3.902')) in expected
            assert (1, 'yolo/val/mAP50', Decimal('0.0')) in expected
        admin = ActorContext(1, is_superuser=True)
        preview = service.preview_framework_metrics(admin, jid, exec_handle_id='execution-1')
        assert {(m.step,m.name,m.value) for m in preview} == expected
        assert service.backfill_framework_metrics(admin, jid, exec_handle_id='execution-1', runner_kind='venv') == 0
        # Simulate an existing terminal job whose earlier release had not
        # ingested metrics: its actual retained frames remain the sole source.
        from backend.services import job_query, workers_live_v3
        F.get_model("TrainingJob").objects.filter(id=job.id).update(state="completed")
        F.get_model("TrainingJobMetric").objects.filter(job_id=job.id).delete()
        before_receipts = F.get_model("TrainingReliableOutputReceipt").objects.filter(job_id=job.id).count()
        monkeypatch.setattr(workers_live_v3, "log_ingest_service_v3", lambda plugin: service)
        query_actor = job_query._assert_actor_authorized.__globals__["ActorContext"](1, is_superuser=True)
        rows = job_query.job_metrics(query_actor, jid)
        assert {(m["step"], m["name"], Decimal(m["value"])) for m in rows} == expected
        assert all(m["recorded_at"] is None for m in rows)
        assert not _rows(job)
        assert F.get_model("TrainingReliableOutputReceipt").objects.filter(job_id=job.id).count() == before_receipts



def test_projection_failure_rolls_back_log_receipt_and_recovers_exact_frame(monkeypatch):
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    data = plugin.ctx.data
    project = F.make_project(owner_user_id=7)
    exp = F.make_experiment(project_id=project.id)
    env = F.make_env_preset_version(project_id=project.id)
    job = _make_job(project, exp, env)
    jid = str(job.id)
    ports = Ports()
    store = ReliableLogStore(data, LogIngestRepository(data), ports.deps())
    store.open(ReliableOutputScope(jid,"execution-1","node-1","venv"))
    f = frame(jid, 0, 'stdout', 0, CAMPUS)
    real = LogIngestRepository.record_framework_metrics_in_transaction
    calls = []
    def fail_once(self, *args, **kwargs):
        result = real(self, *args, **kwargs)
        calls.append(result)
        if len(calls) == 1:
            raise RuntimeError('simulated worker crash before receipt finalize')
        return result
    monkeypatch.setattr(LogIngestRepository, 'record_framework_metrics_in_transaction', fail_once)
    with pytest.raises(RuntimeError):
        store.store(f)
    assert not _rows(job)
    assert F.get_model('TrainingReliableOutputReceipt').objects.get(job_id=job.id).state == 'pending'
    assert not F.get_model('TrainingJobLogChunk').objects.filter(job_id=job.id).exists()
    assert store.store(f)['ack_global_seq'] == 0
    assert _rows(job)
    assert F.get_model('TrainingReliableOutputReceipt').objects.get(job_id=job.id).state == 'committed'
    assert F.get_model('TrainingJobLogChunk').objects.filter(job_id=job.id).count() == 1


def test_bounded_framework_window_discards_truncated_long_json_line_and_recovers():
    from types import SimpleNamespace
    from base64 import b64decode
    from backend.services.reliable_logs import METRIC_TAIL_BYTES
    facts = {'stdout_metric_tail': '', 'stdout_metric_discard': False}
    offset = 0
    collected = []
    framework = []
    # A 64KiB+ junk line must not be interpreted as a valid JSON metric merely
    # because its tail happens to look like one after rolling-window truncation.
    pieces = [b'x' * 8192] * 9 + [b'{"step": 777, "metrics": {"fake": 7}}\n',
              b'{"step": 2, "metrics": {"loss": ', b'0.123}}\n']
    pieces += [CAMPUS[i:i+37] for i in range(0, len(CAMPUS), 37)]
    for piece in pieces:
        generic, derived, update = ReliableLogStore._metrics_and_tail(SimpleNamespace(fields=facts),
            SimpleNamespace(stream='stdout', stream_offset=offset, redacted=piece))
        collected.extend(generic); framework.extend(derived); facts.update(update)
        offset += len(piece)
        assert len(b64decode(facts['stdout_metric_tail'])) <= METRIC_TAIL_BYTES
    assert [(m.step, m.name, m.value) for m in collected] == [(2, 'loss', Decimal('0.123'))]
    assert (1, 'yolo/train/dfl_loss', Decimal('3.902')) in {(m.step,m.name,m.value) for m in framework}
