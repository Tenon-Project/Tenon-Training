from __future__ import annotations


def test_tensorboard_live_v3_access_contract_compiles_with_exact_grants() -> None:
    from src.apps.plugin.core.manifest_v2 import normalize_api_v2_data_contract
    from training_core_manifest_utils import effective_manifest

    manifest = effective_manifest()
    contract = normalize_api_v2_data_contract({
        "api_version": 2,
        "database_models": manifest["database_models"],
    })
    grants = {grant.name: grant for grant in contract.plugin_models}

    event = grants["TensorBoardEventFile"]
    # Approved project/experiment reclamation removes only the owned event rows.
    # test_actual_reference_writer_fences_parent_delete checks the real DB path.
    assert event.operations == frozenset({"get", "list", "count", "create", "update", "delete"})
    assert dict(event.filters) == {
        "status": frozenset({"eq", "in"}),
        "job_id": frozenset({"eq"}),
        "object_key": frozenset({"eq", "startswith"}),
        "project_id": frozenset({"eq"}),
        "run_id": frozenset({"eq"}),
    }
    assert event.concurrency.version_field == "version"
    assert event.concurrency.idempotency_field == "idempotency_key"

    metric = grants["TrackingMetricSample"]
    assert metric.concurrency.idempotency_field == "write_idempotency_key"
    assert "write_idempotency_key" not in metric.writable_fields
    assert metric.max_page_size == 500
    assert {field for field, _operators in metric.filters} <= metric.readable_fields

    session = grants["TensorBoardSession"]
    # Reclamation is allowed only after the session is stopped and scoped to its project.
    assert session.operations == frozenset({"get", "list", "create", "update", "delete"})
    assert session.concurrency.version_field == "version"
    assert session.concurrency.idempotency_field == "idempotency_key"
    assert session.max_page_size == 500

    project = grants["Project"]
    assert {"list", "update"} <= project.operations
    assert project.concurrency.version_field == "version"
    assert {
        "pool_used_gpu_hours", "pool_reserved_gpu_hours", "over_committed",
    } <= project.writable_fields

    job = grants["TrainingJob"]
    assert {"get", "list", "create", "update"} <= job.operations
    assert job.concurrency.version_field == "version"
    assert job.concurrency.idempotency_field == "idempotency_key"
    assert {"state", "actual_gpu_hours", "finished_at"} <= job.writable_fields

    pool = grants["UserResourcePool"]
    assert {"list", "update"} <= pool.operations
    assert pool.concurrency.version_field == "version"

    attempt = grants["TrainingJobAttempt"]
    assert {"list", "update"} <= attempt.operations
    assert attempt.concurrency.version_field == "version"
    assert dict(attempt.filters)["runner_exec_handle"] == frozenset({"eq"})

    outbox = grants["JobOutboxEvent"]
    assert "idempotency_key" in outbox.readable_fields
    assert dict(outbox.filters)["idempotency_key"] == frozenset({"eq"})

    for grant in grants.values():
        assert {field for field, _operators in grant.filters} <= (grant.readable_fields | {"id"})
