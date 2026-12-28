from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost
from training_core_manifest_utils import declare_fake_guard
from src.plugin_sdk.testing.fake_host import FakeHostGateway


NOW = datetime(2026, 7, 17, 18, 0, tzinfo=timezone.utc)


class _FailingProfilerGateway(FakeHostGateway):
    fail_profiler = False

    def call_data(self, repository: str, operation: str, request: object):
        if self.fail_profiler and repository == "ProfilerTraceSummary" and operation == "create":
            raise RuntimeError("injected profiler failure")
        return super().call_data(repository, operation, request)


def _host(gateway: FakeHostGateway | None = None) -> FakeHost:
    event_fields = {
        "id": "uuid", "job_id": "uuid", "project_id": "uuid", "run_id": "uuid",
        "attempt_id": "uuid", "node_uuid": "str", "rank": "int", "object_key": "str",
        "size_bytes": "int", "sha256": "str", "first_wall_time": "datetime",
        "last_wall_time": "datetime", "last_step": "int", "parser_cursor": "int",
        "status": "str", "error": "str", "metrics_ingested": "int",
        "hparams_ingested": "int", "profiler_ingested": "int", "uploaded_at": "datetime",
        "parsed_at": "datetime", "version": "int", "idempotency_key": "str",
        "created_at": "datetime", "updated_at": "datetime",
    }
    return declare_fake_guard(FakeHost(plugin_id="training-core", gateway=gateway), "ProjectDeletionIntent").declare_model(
        "TensorBoardEventFile", fields=event_fields,
        operations=("get", "list", "count", "create", "update"),
        readable_fields=tuple(name for name in event_fields if name not in {"id", "idempotency_key", "created_at", "updated_at"}),
        writable_fields=tuple(name for name in event_fields if name not in {"id", "version", "idempotency_key", "created_at", "updated_at"}),
        filters={
            "status": ("eq", "in"), "job_id": ("eq",),
            "object_key": ("eq", "startswith"), "project_id": ("eq",),
            "run_id": ("eq",),
        },
        ordering=("uploaded_at", "created_at", "id"), version_field="version",
        idempotency_field="idempotency_key", auto_now_add_fields=("created_at",),
        auto_now_fields=("updated_at",),
    ).declare_model(
        "Project", fields={"id":"uuid","membership_version":"int"},
        operations=("get","update"), readable_fields=("membership_version",), writable_fields=("membership_version",),
    ).declare_model(
        "TrainingJob", fields={"id":"uuid","project_id":"uuid","state":"str"},
        operations=("get","update"), readable_fields=("project_id","state"), writable_fields=("state",),
    ).declare_model(
        "TrackingRun",
        fields={"id": "uuid", "job_id": "uuid", "experiment_id": "uuid", "created_at": "datetime"},
        operations=("get", "list", "create"), readable_fields=("experiment_id",),
        writable_fields=("job_id", "experiment_id", "created_at"), filters={"job_id": ("eq",)},
        ordering=("created_at", "id"), version_field="",
    ).declare_model(
        "TrackingMetricSample",
        fields={
            "id": "uuid", "run_id": "uuid", "attempt_id": "uuid", "project_id": "uuid",
            "experiment_id": "uuid", "job_id": "uuid", "name": "str", "step": "int",
            "wall_time": "datetime", "value_decimal": "decimal", "source": "str", "rank": "int",
            "node_uuid": "str", "series_key": "str", "idempotency_key": "str",
            "write_idempotency_key": "str",
        }, operations=("list", "count", "create"),
        readable_fields=("name", "run_id", "idempotency_key", "project_id", "source", "job_id"),
        writable_fields=(
            "run_id", "attempt_id", "project_id", "experiment_id", "job_id", "name", "step",
            "wall_time", "value_decimal", "source", "rank", "node_uuid", "series_key", "idempotency_key",
        ), filters={
            "run_id": ("eq",), "idempotency_key": ("eq",),
            "project_id": ("eq",), "source": ("eq",), "job_id": ("eq",),
        }, version_field="",
        idempotency_field="write_idempotency_key",
    ).declare_model(
        "TrackingTag",
        fields={
            "id": "uuid", "run_id": "uuid", "project_id": "uuid", "experiment_id": "uuid",
            "key": "str", "value_text": "str", "idempotency_key": "str",
        }, operations=("list", "create"), readable_fields=("key",),
        writable_fields=("run_id", "project_id", "experiment_id", "key", "value_text"),
        filters={"run_id": ("eq",), "key": ("eq",)}, version_field="",
        idempotency_field="idempotency_key",
    ).declare_model(
        "ProfilerTraceSummary",
        fields={
            "id": "uuid", "run_id": "uuid", "attempt_id": "uuid", "job_id": "uuid",
            "project_id": "uuid", "event_file_id": "uuid", "rank": "int",
            "step_range_json": "json", "summary_json": "json", "trace_artifact_id": "uuid",
            "wall_time": "datetime", "idempotency_key": "str",
        }, operations=("create",), readable_fields=("rank",),
        writable_fields=(
            "run_id", "attempt_id", "job_id", "project_id", "event_file_id", "rank",
            "step_range_json", "summary_json", "trace_artifact_id", "wall_time",
        ), filters={}, version_field="", idempotency_field="idempotency_key",
    )


def _run(host: FakeHost, job_id: str) -> str:
    host.gateway.declared_v3_models["Project"].rows.append({"id":"00000000-0000-0000-0000-000000000022","membership_version":1})
    host.gateway.declared_v3_models["TrainingJob"].rows.append({"id":job_id,"project_id":"00000000-0000-0000-0000-000000000022","state":"running"})
    run = host.context().data.repository("TrackingRun").create(CreateRecord({
        "job_id": job_id, "experiment_id": "00000000-0000-0000-0000-000000000033",
        "created_at": NOW,
    }), idempotency_key="run")
    return str(run.key.id)


def _service(host: FakeHost, objects: dict[str, bytes]):
    from backend.services.tensorboard_ingest_v3 import (
        TensorBoardIngestDependencies, TensorBoardIngestV3Service,
    )

    return TensorBoardIngestV3Service(
        host.context().data,
        TensorBoardIngestDependencies(storage_read=lambda key, _limit: objects.get(key, b"")),
    )


def _parsed(stream):
    from backend.services.tensorboard_parser import (
        ParsedHParamEvent, ParsedProfilerEvent, ParsedTensorBoardEvent, ScalarSample,
    )

    start = stream.tell()
    stream.seek(0, 2)
    if start:
        return ParsedTensorBoardEvent(records_read=0)
    return ParsedTensorBoardEvent(
        scalars=[ScalarSample("loss", 0.25, 3, 1_700_000_000.0)],
        hparam_events=[ParsedHParamEvent("experiment", "optimizer=adam")],
        profiler_events=[ParsedProfilerEvent("profile", 3, 1_700_000_001.0, "trace.json")],
        first_wall_time=1_700_000_000.0, last_wall_time=1_700_000_001.0,
        last_step=3, records_read=3,
    )


def test_v3_tensorboard_register_parse_and_replay_are_idempotent(monkeypatch) -> None:
    from backend.services import tensorboard_ingest_v3

    host = _host()
    job_id = "00000000-0000-0000-0000-000000000011"
    run_id = _run(host, job_id)
    objects = {"tb/events": b"event-bytes"}
    service = _service(host, objects)
    registered = service.register(
        job_id=job_id, project_id="00000000-0000-0000-0000-000000000022",
        object_key="tb/events", run_id=run_id, now=NOW, size_bytes=len(objects["tb/events"]),
    )
    replay_registration = service.register(
        job_id=job_id, project_id="00000000-0000-0000-0000-000000000022",
        object_key="tb/events", run_id=run_id, now=NOW, size_bytes=len(objects["tb/events"]),
    )
    monkeypatch.setattr(tensorboard_ingest_v3.parser, "parse_event_stream", lambda stream, **_: _parsed(stream))

    first = service.parse_file(registered["event_file_id"], now=NOW)
    replay = service.parse_file(registered["event_file_id"], now=NOW)

    assert registered["created"] is True and replay_registration["created"] is False
    assert first["metrics_ingested"] == first["hparams_ingested"] == first["profiler_ingested"] == 1
    assert replay["replayed"] is True
    assert len(host.gateway.declared_v3_models["TrackingMetricSample"].rows) == 1
    assert len(host.gateway.declared_v3_models["TrackingTag"].rows) == 1
    assert len(host.gateway.declared_v3_models["ProfilerTraceSummary"].rows) == 1


def test_v3_tensorboard_profiler_failure_rolls_back_all_rows_and_cursor(monkeypatch) -> None:
    from backend.services import tensorboard_ingest_v3

    gateway = _FailingProfilerGateway(plugin_id="training-core")
    host = _host(gateway)
    job_id = "00000000-0000-0000-0000-000000000011"
    run_id = _run(host, job_id)
    service = _service(host, {"tb/events": b"event-bytes"})
    event = service.register(
        job_id=job_id, project_id="00000000-0000-0000-0000-000000000022",
        object_key="tb/events", run_id=run_id, now=NOW,
    )
    monkeypatch.setattr(tensorboard_ingest_v3.parser, "parse_event_stream", lambda stream, **_: _parsed(stream))
    gateway.fail_profiler = True

    with pytest.raises(RuntimeError, match="injected profiler"):
        service.parse_file(event["event_file_id"], now=NOW)
    assert host.gateway.declared_v3_models["TrackingMetricSample"].rows == []
    assert host.gateway.declared_v3_models["TrackingTag"].rows == []
    assert host.gateway.declared_v3_models["TensorBoardEventFile"].rows[0]["parser_cursor"] == 0


def test_v3_tensorboard_scan_isolates_empty_object_failure(monkeypatch) -> None:
    from backend.services import tensorboard_ingest_v3

    host = _host()
    job_id = "00000000-0000-0000-0000-000000000011"
    run_id = _run(host, job_id)
    service = _service(host, {"tb/good": b"good"})
    for key in ("tb/good", "tb/missing"):
        service.register(
            job_id=job_id, project_id="00000000-0000-0000-0000-000000000022",
            object_key=key, run_id=run_id, now=NOW,
        )
    monkeypatch.setattr(tensorboard_ingest_v3.parser, "parse_event_stream", lambda stream, **_: _parsed(stream))

    result = service.scan({}, now=NOW)
    assert result == {"scanned": 2, "parsed": 1, "failed": 1, "skipped": 0, "metrics_created": 1}


def test_v3_tensorboard_rejects_unbounded_scan_payload() -> None:
    host = _host()
    service = _service(host, {})
    with pytest.raises(ValueError):
        service.scan({"limit": 201}, now=NOW)
    with pytest.raises(ValueError):
        service.scan({"unknown": True}, now=NOW)
