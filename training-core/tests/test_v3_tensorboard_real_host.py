from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest

import training_core_test_factories as F
from src.apps.core.plugin_services.contracts import PluginInvocationIdentity
from src.apps.plugin.core.manifest_v2 import normalize_api_v2_data_contract
from src.apps.plugin.core.plugin_data import PluginDataGateway
from src.plugin_sdk.data import DataClient


pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


class _Gateway:
    def __init__(self) -> None:
        from training_core_manifest_utils import effective_manifest

        manifest = effective_manifest()
        contract = normalize_api_v2_data_contract({
            "api_version": 2,
            "database_models": manifest["database_models"],
        })
        self._gateway = PluginDataGateway(
            plugin_id="training-core",
            identity=PluginInvocationIdentity(
                caller_plugin_id="training-core",
                final_user_id=1,
                project_ids=(),
                invocation_id=str(uuid4()),
                source="worker",
            ),
            grants=contract.plugin_models,
        )

    def call_data(self, repository: str, operation: str, request: object):
        return self._gateway.call(repository, operation, request)


def test_tensorboard_ingest_v3_runs_through_real_host_repository(monkeypatch) -> None:
    from backend.services import tensorboard_ingest_v3
    from backend.services.tensorboard_ingest_v3 import (
        TensorBoardIngestDependencies,
        TensorBoardIngestV3Service,
    )
    from test_v3_tensorboard_ingest import _parsed

    from test_guarded_owned_purge_db import _facts

    project, experiment, job = _facts("running", owner_user_id=1)
    project_id = project.id
    job_id = job.id
    experiment_id = experiment.id
    run_id = uuid4()
    F.get_model("TrackingRun").objects.create(
        id=run_id,
        project_id=project_id,
        experiment_id=experiment_id,
        job_id=job_id,
        name="real-host-run",
        status="running",
        source="tensorboard",
        started_at=datetime.now(timezone.utc),
    )
    object_key = f"tb-events/{job_id}/events.out.tfevents.real-host"
    objects = {object_key: b"event-bytes"}
    service = TensorBoardIngestV3Service(
        DataClient(_Gateway()),
        TensorBoardIngestDependencies(
            storage_read=lambda key, _limit: objects.get(key, b""),
        ),
    )
    now = datetime.now(timezone.utc)
    registered = service.register(
        job_id=str(job_id),
        project_id=str(project_id),
        run_id=str(run_id),
        object_key=object_key,
        now=now,
        size_bytes=len(objects[object_key]),
    )
    replayed = service.register(
        job_id=str(job_id),
        project_id=str(project_id),
        run_id=str(run_id),
        object_key=object_key,
        now=now,
        size_bytes=len(objects[object_key]),
    )
    monkeypatch.setattr(
        tensorboard_ingest_v3.parser,
        "parse_event_stream",
        lambda stream, **_values: _parsed(stream),
    )

    parsed = service.parse_file(registered["event_file_id"], now=now)
    parsed_replay = service.parse_file(registered["event_file_id"], now=now)

    assert registered["created"] is True
    assert replayed == {"event_file_id": registered["event_file_id"], "created": False}
    assert parsed["metrics_ingested"] == 1
    assert parsed_replay["replayed"] is True
    assert F.get_model("TensorBoardEventFile").objects.filter(
        job_id=job_id,
        object_key=object_key,
    ).count() == 1
    metrics = F.get_model("TrackingMetricSample").objects.filter(run_id=run_id)
    assert metrics.count() == 1
    metric = metrics.get()
    assert metric.write_idempotency_key
    assert F.get_model("TrackingTag").objects.filter(run_id=run_id).count() == 1
    assert F.get_model("ProfilerTraceSummary").objects.filter(run_id=run_id).count() == 1
