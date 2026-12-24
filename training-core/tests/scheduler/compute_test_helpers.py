from src.plugin_sdk.testing import FakeHost


def compute_test_host() -> FakeHost:
    host = FakeHost(plugin_id="training-scheduler")
    fields = {"node_uuid": "str", "version": "int", "idempotency_key": "str"}
    host.declare_model(
        "NodeComputeGuard", fields={"id": "uuid", **fields},
        operations=("list", "create", "update"),
        readable_fields=tuple(fields),
        writable_fields=("node_uuid",),
        filters={"node_uuid": ("eq",)},
        ordering=("node_uuid", "id"),
        idempotency_field="idempotency_key",
    )
    resources = {"job_id": "str", "cpu_count": "int", "memory_bytes": "int", "active": "bool"}
    host.declare_model(
        "NodeComputeReservation", fields={"id": "uuid", **fields, **resources},
        operations=("list", "create", "update"),
        readable_fields=(*fields, *resources),
        writable_fields=("node_uuid", *resources),
        filters={"node_uuid": ("eq",), "job_id": ("eq",), "active": ("eq",)},
        ordering=("id",),
        idempotency_field="idempotency_key",
    )
    # Current declared scheduler data contract includes the private durable
    # cancel/dispatch ledger. Legacy unit fixtures start with these models empty.
    outbox={"aggregate_id":"str","project_id":"str","event_type":"str","idempotency_key":"str",
            "payload_json":"json","published":"bool","publish_claimed_at":"datetime","publish_claim_token":"str",
            "failure_count":"int","created_at":"datetime","version":"int"}
    host.declare_model("JobOutboxEvent",fields={"id":"uuid",**outbox},operations=("get","list","create","update"),
        readable_fields=("id",*outbox),writable_fields=tuple(k for k in outbox if k not in ("version","created_at")),
        filters={"aggregate_id":("eq",),"event_type":("eq",),"idempotency_key":("eq",),"published":("eq",),
            "publish_claimed_at":("lt","is_null"),"publish_claim_token":("eq",)},ordering=("created_at","id"),idempotency_field="idempotency_key")
    job_fields={"project_id":"str","state":"str","runner_kind":"str","runner_exec_handle":"str",
        "assigned_node_uuids_json":"json","assigned_gpu_alloc_ids_json":"json","started_at":"datetime",
        "finished_at":"datetime","actual_gpu_hours":"decimal","version":"int"}
    host.declare_model("TrainingJob",fields={"id":"str",**job_fields},operations=("get","list","update"),
        readable_fields=tuple(job_fields),writable_fields=tuple(k for k in job_fields if k!='version'),filters={"id":("eq",)},ordering=("id",))
    return host
