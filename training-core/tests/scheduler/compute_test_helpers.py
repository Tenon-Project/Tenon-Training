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
    return host
