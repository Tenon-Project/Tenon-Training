from __future__ import annotations

import base64
from datetime import datetime, timezone

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost
from src.plugin_sdk.testing.fake_host import FakeHostGateway


NOW = datetime(2026, 7, 17, 17, 0, tzinfo=timezone.utc)


class _FailingMetricGateway(FakeHostGateway):
    fail_metric = False

    def call_data(self, repository: str, operation: str, request: object):
        if self.fail_metric and repository == "TrainingJobMetric" and operation == "create":
            raise RuntimeError("injected metric failure")
        return super().call_data(repository, operation, request)


def _host(gateway: FakeHostGateway | None = None) -> FakeHost:
    return FakeHost(plugin_id="training-core", gateway=gateway).declare_model(
        "TrainingReliableOutputCursor",fields={"id":"uuid","job_id":"uuid","exec_handle_id":"str"},
        operations=("list",),readable_fields=("job_id",),writable_fields=(),
        filters={"job_id":("eq",),"exec_handle_id":("eq",)},ordering=("id",),version_field="",
    ).declare_model(
        "JobOutboxEvent",fields={"id":"uuid","aggregate_id":"uuid","event_type":"str"},
        operations=("list",),readable_fields=("event_type",),writable_fields=(),
        filters={"aggregate_id":("eq",),"event_type":("eq",)},ordering=("id",),version_field="",
    ).declare_model(
        "TrainingJob",
        fields={
            "id": "uuid", "project_id": "uuid", "submitted_by_user_id": "int",
            "idempotency_key": "str", "version": "int",
            "runner_kind": "str", "runner_exec_handle": "str",
        }, operations=("get", "create"),
        readable_fields=("project_id", "submitted_by_user_id", "runner_kind", "runner_exec_handle"),
        writable_fields=("project_id", "submitted_by_user_id", "runner_kind", "runner_exec_handle"), filters={},
        version_field="version", idempotency_field="idempotency_key",
    ).declare_model(
        "TrainingJobLogChunk",
        fields={
            "id": "uuid", "job_id": "uuid", "project_id": "uuid", "seq": "int",
            "object_key": "str", "byte_size": "int", "lines_count": "int", "level": "str",
            "created_at": "datetime", "idempotency_key": "str",
        }, operations=("list", "create"),
        readable_fields=(
            "project_id", "job_id", "seq", "object_key", "byte_size", "lines_count", "level",
            "created_at", "idempotency_key",
        ), writable_fields=(
            "job_id", "project_id", "seq", "object_key", "byte_size", "lines_count", "level",
        ), filters={"idempotency_key": ("eq",), "job_id": ("eq",), "level": ("eq", "in"), "object_key": ("startswith",), "seq": ("lt", "gt")},
        ordering=("seq", "id"), version_field="", idempotency_field="idempotency_key",
        auto_now_add_fields=("created_at",),
        named_queries=({
            "name": "log_max_seq_by_job", "result": "scalar",
            "filters": {"job_id": ("eq",)}, "aggregate": "max", "field": "seq",
        },),
    ).declare_model(
        "TrainingJobMetric",
        fields={
            "id": "uuid", "job_id": "uuid", "project_id": "uuid", "step": "int",
            "name": "str", "value": "decimal", "idempotency_key": "str",
        }, operations=("create",), readable_fields=("name",),
        writable_fields=("job_id", "project_id", "step", "name", "value"), filters={},
        version_field="", idempotency_field="idempotency_key",
    ).declare_model(
        "Project",
        fields={"id": "uuid", "owner_user_id": "int"},
        operations=("list", "create"), readable_fields=("owner_user_id",),
        writable_fields=("owner_user_id",),
        filters={"id": ("eq",), "owner_user_id": ("eq",)}, version_field="",
    ).declare_model(
        "ProjectMember",
        fields={"id": "uuid", "project_id": "uuid", "user_id": "int", "role": "str"},
        operations=("list", "create"), readable_fields=("project_id", "user_id", "role"),
        writable_fields=("project_id", "user_id", "role"),
        filters={"project_id": ("eq",), "user_id": ("eq",), "role": ("in",)}, version_field="",
    )


def _facts(host: FakeHost) -> str:
    data = host.context().data
    job = data.repository("TrainingJob").create(CreateRecord({
        "project_id": "project-a", "submitted_by_user_id": 7, "runner_kind": "docker", "runner_exec_handle": "execution-1",
    }), idempotency_key="job")
    data.repository("ProjectMember").create(CreateRecord({
        "project_id": "project-a", "user_id": 7, "role": "developer",
    }), idempotency_key="member")
    return str(job.key.id)


def _service(host: FakeHost, objects: dict[str, bytes], *, observability=None, pushes=None, writes=None):
    from backend.services.log_ingest_v3 import LogIngestDependencies, LogIngestV3Service

    observability = [] if observability is None else observability
    pushes = [] if pushes is None else pushes
    writes = [] if writes is None else writes
    return LogIngestV3Service(host.context().data, LogIngestDependencies(
        storage_delete=lambda key: objects.pop(key, None),
        storage_read=lambda key, _limit: objects.get(key, b""),
        storage_write=lambda key, data, content_type: (
            objects.__setitem__(key, bytes(data)), writes.append((key, content_type))
        ),
        enqueue_observability=lambda job_id, reason: observability.append((job_id, reason)),
        push_log=lambda *args: pushes.append(args),
        issue_ticket=lambda job_id, _owner, _actor, stream: {
            "url": f"/events/{job_id}", "expires_at": 99, "stream_id": f"jobs/{job_id}/{stream}",
        },
    ))


def test_v3_log_ingest_persists_chunk_metrics_once_and_enqueues_after_commit() -> None:
    host = _host()
    job_id = _facts(host)
    key = f"jobs/{job_id}/logs/stdout/000.bin"
    objects = {key: b'{"step": 3, "metrics": {"loss": 0.25}}\n'}
    observability = []
    service = _service(host, objects, observability=observability)

    first = service.ingest_event({"job_id": job_id, "stream": "stdout", "object_key": key})
    replay = service.ingest_event({"data": {"job_id": job_id, "stream": "stdout", "object_key": key}})

    assert first["created"] is True and first["metrics_created"] == 1
    assert replay["created"] is False and replay["metrics_created"] == 0
    assert len(host.gateway.declared_v3_models["TrainingJobLogChunk"].rows) == 1
    assert len(host.gateway.declared_v3_models["TrainingJobMetric"].rows) == 1
    assert observability == [(job_id, "runner.log_chunk")]


def test_v3_log_ingest_metric_failure_rolls_back_chunk() -> None:
    gateway = _FailingMetricGateway(plugin_id="training-core")
    host = _host(gateway)
    job_id = _facts(host)
    key = f"jobs/{job_id}/logs/stdout/000.bin"
    gateway.fail_metric = True

    with pytest.raises(RuntimeError, match="injected metric"):
        _service(host, {key: b'{"loss": 1}\n'}).ingest_event({
            "job_id": job_id, "stream": "stdout", "object_key": key,
        })
    assert host.gateway.declared_v3_models["TrainingJobLogChunk"].rows == []
    assert host.gateway.declared_v3_models["TrainingJobMetric"].rows == []


def test_v3_log_ingest_uses_inline_metrics_when_object_read_fails() -> None:
    from backend.services.log_ingest_v3 import LogIngestDependencies, LogIngestV3Service

    host = _host()
    job_id = _facts(host)

    def fail_read(_key, _limit):
        raise RuntimeError("object storage unavailable")

    service = LogIngestV3Service(host.context().data, LogIngestDependencies(
        storage_delete=lambda _key: None,
        storage_read=fail_read,
        storage_write=lambda *_args: None,
        enqueue_observability=lambda *_args: None,
        push_log=lambda *_args: None,
        issue_ticket=lambda *_args: {},
    ))

    result = service.ingest_event({
        "job_id": job_id,
        "stream": "stdout",
        "object_key": f"jobs/{job_id}/logs/stdout/000.bin",
        "byte_size": 99,
        "lines_count": 2,
        "metrics": [
            {"step": 7, "name": "loss", "value": 0.125},
            {"step": 7, "name": "accuracy", "value": 0.875},
        ],
    })

    assert result["created"] is True and result["metrics_created"] == 2
    assert len(host.gateway.declared_v3_models["TrainingJobMetric"].rows) == 2


def test_v3_log_store_writes_owned_object_then_persists_and_pushes() -> None:
    host = _host()
    job_id = _facts(host)
    objects, pushes, writes = {}, [], []
    result = _service(host, objects, pushes=pushes, writes=writes).store(
        job_id, stream="stderr", offset=12,
        data_base64=base64.b64encode(b"failure\n").decode(),
        exec_handle_id="execution-1", runner_kind="docker",
    )

    assert result["object_key"].endswith("/00000000000000000012.bin")
    assert writes == [(result["object_key"], "application/octet-stream")]
    assert pushes[0][0:4] == (job_id, 7, "stderr", 12)
    assert host.gateway.declared_v3_models["TrainingJobLogChunk"].rows[0]["level"] == "stderr"


def test_v3_log_replay_cannot_overwrite_persisted_content_or_metadata() -> None:
    from backend.exceptions import Conflict
    host = _host()
    job_id = _facts(host)
    objects = {}
    service = _service(host, objects)
    arguments = dict(stream='stdout', offset=0, exec_handle_id='execution-1', runner_kind='docker')
    original = service.store(job_id, data_base64=base64.b64encode(b'first\n').decode(), **arguments)
    replay = service.store(job_id, data_base64=base64.b64encode(b'first\n').decode(), **arguments)
    assert replay['ingest']['seq'] == original['ingest']['seq']
    with pytest.raises(Conflict):
        service.store(job_id, data_base64=base64.b64encode(b'changed and longer\n').decode(), **arguments)
    assert objects[original['object_key']] == b'first\n'
    rows = host.gateway.declared_v3_models['TrainingJobLogChunk'].rows
    assert len(rows) == 1 and rows[0]['byte_size'] == 6
    assert list(objects) == [original['object_key']]


@pytest.mark.parametrize('offset', [True, -1, 1.2, '1', 2**63])
def test_v3_log_offsets_reject_coercion_and_overflow(offset):
    from backend.exceptions import ValidationError
    host = _host()
    job_id = _facts(host)
    objects = {}
    with pytest.raises(ValidationError):
        _service(host, objects).store(job_id, stream='stdout', offset=offset,
            exec_handle_id='execution-1', runner_kind='docker', data_base64='YQ==')
    assert not objects


def test_v3_log_history_is_authorized_bounded_and_chronological() -> None:
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError

    host = _host()
    job_id = _facts(host)
    objects = {}
    service = _service(host, objects)
    for offset, text in ((0, b"first\n"), (10, b"second\n")):
        service.store(
            job_id, stream="stdout", offset=offset,
            data_base64=base64.b64encode(text).decode(),
            exec_handle_id="execution-1", runner_kind="docker",
        )
    result = service.history(
        ActorContext(user_id=7), job_id, stream="stdout",
        limit=2, max_bytes=2 * 1024 * 1024,
    )
    assert [item["text"] for item in result["chunks"]] == ["first\n", "second\n"]
    assert result["total_chunks"] == 2 and result["truncated"] is False
    with pytest.raises(IDORError):
        service.history(ActorContext(user_id=8), job_id, max_bytes=2 * 1024 * 1024)


def test_v3_combined_logs_preserve_sequence_stream_and_scope() -> None:
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError, ValidationError

    host = _host()
    job_id = _facts(host)
    objects = {}
    service = _service(host, objects)
    for stream, text in (('stdout', b'out\n'), ('stderr', b'error\n')):
        service.store(job_id, stream=stream, offset=0,
            data_base64=base64.b64encode(text).decode(),
            exec_handle_id='execution-1', runner_kind='docker')
    actor = ActorContext(user_id=7)
    result = service.history(actor, job_id, stream='all')
    assert [(item['seq'], item['stream'], item['offset'], item['text']) for item in result['chunks']] == [
        (0, 'stdout', 0, 'out\n'), (1, 'stderr', 0, 'error\n'),
    ]
    assert service.ticket(actor, job_id, stream='all')['stream_id'] == f'jobs/{job_id}/all'
    assert service.history(actor, job_id, stream=' STDOUT ')['stream'] == 'stdout'
    with pytest.raises(IDORError):
        service.ticket(ActorContext(user_id=8), job_id, stream='all')
    with pytest.raises(IDORError):
        service.history(ActorContext(user_id=8), job_id, stream='all')
    for invalid in (True, 1, [], 'terminal'):
        with pytest.raises(ValidationError):
            service.ticket(actor, job_id, stream=invalid)
        with pytest.raises(ValidationError):
            service.history(actor, job_id, stream=invalid)
    with pytest.raises(ValidationError):
        service.store(job_id, stream='all', offset=0, data_base64='YQ==',
            exec_handle_id='execution-1', runner_kind='docker')
    assert len(objects) == 2


def test_job_history_cursor_paginates_both_directions_without_reading_extra_objects():
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError, ValidationError

    class CountedObjects(dict):
        reads = []

        def get(self, key, default=None):
            self.reads.append(key)
            return super().get(key, default)

    host = _host()
    job_id = _facts(host)
    objects = CountedObjects()
    service = _service(host, objects)
    actor = ActorContext(user_id=7)
    for offset in range(6):
        service.store(job_id, stream='stderr' if offset % 2 else 'stdout', offset=offset,
            data_base64=base64.b64encode(f'{offset}\n'.encode()).decode(), exec_handle_id='execution-1', runner_kind='docker')
    objects.reads.clear()
    latest = service.history(actor, job_id, stream='all', limit=2)
    assert [row['seq'] for row in latest['chunks']] == [4, 5]
    assert latest['has_more'] and latest['next_before_seq'] == 4 and latest['next_after_seq'] is None
    assert len(objects.reads) == 2
    older = service.history(actor, job_id, stream='all', limit=2, before_seq=4)
    assert [row['seq'] for row in older['chunks']] == [2, 3]
    service.store(job_id, stream='stdout', offset=9, data_base64='bmV3Cg==', exec_handle_id='execution-1', runner_kind='docker')
    oldest = service.history(actor, job_id, stream='all', limit=2, before_seq=2)
    assert [row['seq'] for row in oldest['chunks']] == [0, 1] and not oldest['has_more']
    newer = service.history(actor, job_id, stream='all', limit=2, after_seq=3)
    assert [row['seq'] for row in newer['chunks']] == [4, 5]
    assert newer['has_more'] and newer['next_after_seq'] == 5
    tail = service.history(actor, job_id, stream='all', limit=2, after_seq=5)
    assert [row['seq'] for row in tail['chunks']] == [6] and not tail['has_more']
    assert not service.history(actor, job_id, before_seq=0)['chunks']
    first = service.history(actor, job_id, stream='stderr', limit=1, after_seq=-1)
    assert [row['seq'] for row in first['chunks']] == [1] and first['next_after_seq'] == 1
    reads_before = len(objects.reads)
    with pytest.raises(IDORError):
        service.history(ActorContext(user_id=8), job_id, before_seq=4)
    for kwargs in ({'before_seq': True}, {'after_seq': -2}, {'before_seq': 1, 'after_seq': 0},
                   {'exec_handle_id': 'execution-1', 'after_seq': 0}):
        with pytest.raises(ValidationError):
            service.history(actor, job_id, **kwargs)
    assert len(objects.reads) == reads_before


def test_cursor_byte_budget_checks_metadata_before_next_object_read():
    from backend.dtos import ActorContext
    from backend.repositories.log_ingest import LogIngestRepository

    class CountedObjects(dict):
        reads = []

        def get(self, key, default=None):
            self.reads.append(key)
            return super().get(key, default)

    host = _host()
    job_id = _facts(host)
    objects = CountedObjects()
    service = _service(host, objects)
    repo = LogIngestRepository(host.context().data)
    content = b'x' * (1500 * 1024)
    for offset in range(3):
        key = f'jobs/{job_id}/logs/stdout/{offset}.bin'
        objects[key] = content
        repo.ingest(job_id=job_id, object_key=key, byte_size=len(content), lines_count=1, level='stdout', metrics=())
    page = service.history(ActorContext(user_id=7), job_id, stream='all', limit=3, max_bytes=2 * 1024 * 1024)
    assert [row['seq'] for row in page['chunks']] == [2] and page['has_more'] and page['next_before_seq'] == 2
    assert len(objects.reads) == 1


def test_job_history_rejects_mismatched_legacy_object_without_reading():
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError
    from backend.repositories.log_ingest import LogIngestRepository

    class NoReads(dict):
        def get(self, *_):
            pytest.fail('cross-job object must not be requested')

    host = _host()
    job_id = _facts(host)
    repo = LogIngestRepository(host.context().data)
    repo.ingest(job_id=job_id, object_key='jobs/another-job/logs/stdout/0.bin',
                byte_size=1, lines_count=1, level='stdout', metrics=())
    with pytest.raises(IDORError):
        _service(host, NoReads()).history(ActorContext(user_id=7), job_id)
