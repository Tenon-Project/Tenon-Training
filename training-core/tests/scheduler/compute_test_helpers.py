"""为调度器计算资源用例构造声明了算力守卫与作业账本的 FakeHost。"""
from src.plugin_sdk.testing import FakeHost


def compute_test_host() -> FakeHost:
    """返回预声明 NodeComputeGuard、算力预留、Outbox 与训练作业模型的测试宿主。"""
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
    resources = {"job_id": "str", "cpu_count": "int", "memory_bytes": "int", "storage_bytes": "bigint", "active": "bool"}
    host.declare_model(
        "NodeComputeReservation", fields={"id": "uuid", **fields, **resources},
        operations=("list", "create", "update"),
        readable_fields=(*fields, *resources),
        writable_fields=("node_uuid", *resources),
        filters={"node_uuid": ("eq",), "job_id": ("eq",), "active": ("eq",)},
        ordering=("id",),
        idempotency_field="idempotency_key",
    )
    # 当前声明的调度器数据契约包含私有的持久化取消/派发账本。
    # 传统单元测试夹具以这些模型为空作为起点。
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
