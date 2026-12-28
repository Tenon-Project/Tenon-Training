"""GPU 告警回归：低利用率与恢复意图、遥测校验与配置边界。"""
from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
import json

import pytest

from src.plugin_sdk.data import CreateRecord, RecordDTO, RecordKey, RelationPath
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


def _host() -> FakeHost:
    """构造声明 GpuDevice、GpuAllocation 及其关系的测试宿主。"""
    host = FakeHost(plugin_id="training-scheduler").declare_model(
        "GpuDevice",
        fields={
            "id": "uuid",
            "node_uuid": "str",
            "accelerator_id": "str",
            "vendor": "str",
            "model": "str",
            "accelerator_backend": "str",
            "architecture": "str",
            "generation": "str",
            "sdk_family": "str",
            "sdk_version": "str",
            "compute_capability": "str",
            "total_memory_bytes": "int",
            "mig_enabled": "bool",
            "mig_parent_id": "str",
            "mig_profile": "str",
            "state": "str",
            "version": "int",
            "idempotency_key": "str",
        },
        operations=("get", "list", "create", "update"),
        readable_fields=(
            "node_uuid",
            "accelerator_id",
            "vendor",
            "model",
            "accelerator_backend",
            "architecture",
            "generation",
            "sdk_family",
            "sdk_version",
            "compute_capability",
            "total_memory_bytes",
            "mig_enabled",
            "mig_parent_id",
            "mig_profile",
            "state",
            "version",
            "idempotency_key",
        ),
        writable_fields=(
            "node_uuid",
            "accelerator_id",
            "vendor",
            "model",
            "accelerator_backend",
            "architecture",
            "generation",
            "sdk_family",
            "sdk_version",
            "compute_capability",
            "total_memory_bytes",
            "mig_enabled",
            "mig_parent_id",
            "mig_profile",
            "state",
        ),
        filters={"node_uuid": ("eq",), "accelerator_id": ("eq",), "state": ("eq",)},
        ordering=("node_uuid", "accelerator_id", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )
    host.declare_model(
        "GpuAllocation",
        fields={
            "id": "uuid",
            "gpu_device": "str",
            "job_id": "str",
            "state": "str",
            "mig_slice_id": "str",
            "reserved_at": "datetime",
            "released_at": "datetime",
            "version": "int",
            "idempotency_key": "str",
        },
        operations=("get", "list", "create", "update"),
        readable_fields=(
            "gpu_device",
            "job_id",
            "state",
            "mig_slice_id",
            "reserved_at",
            "released_at",
            "version",
            "idempotency_key",
        ),
        writable_fields=(
            "gpu_device",
            "job_id",
            "state",
            "mig_slice_id",
            "reserved_at",
            "released_at",
        ),
        filters={
            "gpu_device": ("eq", "in"),
            "job_id": ("eq",),
            "state": ("eq", "in"),
            "reserved_at": ("lte",),
        },
        ordering=("reserved_at", "id"),
        scope="plugin",
        idempotency_field="idempotency_key",
    )
    return host.declare_relation(
        "GpuAllocation",
        name="device",
        target="GpuDevice",
        direction="forward",
        local_field="gpu_device",
        remote_field="id",
        cardinality="one",
        max_page_size=1,
    )


def _create_device(
    host: FakeHost,
    *,
    node_uuid: str = "node-a",
    accelerator_id: str = "gpu-0",
    vendor: str = "NVIDIA",
    model: str = "H100 SXM",
) -> str:
    """写入一块在线 GPU 设备并返回其主键。"""
    record = host.context().data.repository("GpuDevice").create(
        CreateRecord({
            "node_uuid": node_uuid,
            "accelerator_id": accelerator_id,
            "vendor": vendor,
            "model": model,
            "accelerator_backend": "cuda",
            "architecture": "hopper",
            "generation": "h100",
            "sdk_family": "cuda",
            "sdk_version": "12.4",
            "compute_capability": "9.0",
            "total_memory_bytes": 80 * 1024**3,
            "mig_enabled": False,
            "mig_parent_id": None,
            "mig_profile": None,
            "state": "online",
        }),
        idempotency_key=f"device:{node_uuid}:{accelerator_id}",
    )
    return str(record.key.id)


def _create_allocation(
    host: FakeHost,
    *,
    device_id: str,
    job_id: str,
    state: str,
    reserved_at: datetime,
) -> str:
    """写入一条指定状态与预留时间的 GPU 分配并返回其主键。"""
    record = host.context().data.repository("GpuAllocation").create(
        CreateRecord({
            "gpu_device": device_id,
            "job_id": job_id,
            "state": state,
            "mig_slice_id": "",
            "reserved_at": reserved_at,
            "released_at": None,
        }),
        idempotency_key=f"allocation:{job_id}",
    )
    return str(record.key.id)


def test_v3_gpu_alert_repository_filters_orders_and_includes_device_once() -> None:
    """候选查询按状态过滤、稳定排序，且每块卡只带出一份设备关系。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    cutoff = datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc)
    host = _host()
    device_id = _create_device(host)
    _create_allocation(
        host,
        device_id=device_id,
        job_id="old",
        state="active",
        reserved_at=cutoff - timedelta(seconds=1),
    )
    first_tie_id = _create_allocation(
        host,
        device_id=device_id,
        job_id="tie-a",
        state="active",
        reserved_at=cutoff,
    )
    second_tie_id = _create_allocation(
        host,
        device_id=device_id,
        job_id="tie-b",
        state="active",
        reserved_at=cutoff,
    )
    _create_allocation(
        host,
        device_id=device_id,
        job_id="recent",
        state="active",
        reserved_at=cutoff + timedelta(microseconds=1),
    )
    _create_allocation(
        host,
        device_id=device_id,
        job_id="reserved",
        state="reserved",
        reserved_at=cutoff - timedelta(days=1),
    )
    _create_allocation(
        host,
        device_id=device_id,
        job_id="released",
        state="released",
        reserved_at=cutoff - timedelta(days=1),
    )
    host.gateway.calls.clear()

    rows = SchedulerDataRepository(host.context().data).list_gpu_utilization_alert_candidates(
        cutoff=cutoff,
        limit=500,
    )

    tie_jobs_by_id = {first_tie_id: "tie-a", second_tie_id: "tie-b"}
    expected_tie_ids = tuple(sorted(tie_jobs_by_id))
    assert tuple(row.job_id for row in rows) == (
        "old",
        *(tie_jobs_by_id[row_id] for row_id in expected_tie_ids),
    )
    assert tuple(row.id for row in rows[1:]) == expected_tie_ids
    assert all(row.state == "active" for row in rows)
    assert all(row.device is not None and row.device.id == device_id for row in rows)
    list_calls = [
        args[0]
        for operation, args, _kwargs in host.gateway.calls
        if operation == "data:GpuAllocation:list"
    ]
    assert len(list_calls) == 1
    query = list_calls[0]
    assert query.page == 1
    assert query.page_size == 500
    assert query.include == (RelationPath("device"),)
    assert not [call for call in host.gateway.calls if call[0] == "data:GpuDevice:get"]


def test_v3_gpu_alert_repository_keeps_missing_or_mismatched_device_closed() -> None:
    """设备缺失、关系不匹配或非法编码时候选保持 device 为 None。"""
    from backend.scheduler.repositories import GpuUtilizationAlertCandidate, SchedulerDataRepository

    cutoff = datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc)
    host = _host()
    _create_allocation(
        host,
        device_id="00000000-0000-0000-0000-000000000099",
        job_id="missing-device",
        state="active",
        reserved_at=cutoff,
    )
    rows = SchedulerDataRepository(host.context().data).list_gpu_utilization_alert_candidates(
        cutoff=cutoff,
    )
    assert len(rows) == 1
    assert rows[0].device is None

    device = RecordDTO(
        RecordKey("device-other"),
        {
            "node_uuid": "node-a",
            "accelerator_id": "gpu-0",
            "vendor": "NVIDIA",
            "model": "H100",
            "accelerator_backend": "cuda",
            "architecture": "hopper",
            "generation": "h100",
            "sdk_family": "cuda",
            "sdk_version": "12.4",
            "compute_capability": "9.0",
            "total_memory_bytes": 1,
            "mig_enabled": False,
            "mig_parent_id": None,
            "mig_profile": None,
            "state": "online",
        },
        version=1,
    )
    allocation = RecordDTO(
        RecordKey("allocation-a"),
        {
            "gpu_device": "device-expected",
            "job_id": "job-a",
            "state": "active",
            "reserved_at": cutoff,
        },
        version=1,
        relations={"device": device},
    )
    assert GpuUtilizationAlertCandidate.from_dto(allocation).device is None
    malformed = RecordDTO(
        allocation.key,
        allocation.fields,
        version=allocation.version,
        relations={"device": {"id": "device-expected"}},  # type: ignore[arg-type]
    )
    assert GpuUtilizationAlertCandidate.from_dto(malformed).device is None

    serialized_device = RecordDTO(
        RecordKey("device-expected"),
        device.fields,
        version=device.version,
    )
    serialized_allocation = RecordDTO(
        allocation.key,
        {**dict(allocation.fields), "reserved_at": cutoff.isoformat()},
        version=allocation.version,
        relations={"device": serialized_device},
    )
    serialized_candidate = GpuUtilizationAlertCandidate.from_dto(serialized_allocation)
    assert serialized_candidate.reserved_at == cutoff
    assert serialized_candidate.device is not None

    invalid_utf8_device = RecordDTO(
        RecordKey("device-expected"),
        {**dict(device.fields), "node_uuid": f"node-{chr(0xD800)}"},
        version=device.version,
    )
    invalid_utf8_allocation = RecordDTO(
        allocation.key,
        allocation.fields,
        version=allocation.version,
        relations={"device": invalid_utf8_device},
    )
    assert GpuUtilizationAlertCandidate.from_dto(invalid_utf8_allocation).device is None


def test_v3_gpu_alert_repository_uses_one_page_at_limit_500() -> None:
    """候选查询在上限处只发一次单页请求。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    cutoff = datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc)
    host = _host()
    device_id = _create_device(host)
    for index in range(505):
        _create_allocation(
            host,
            device_id=device_id,
            job_id=f"job-{index:04d}",
            state="active",
            reserved_at=cutoff - timedelta(seconds=505 - index),
        )
    host.gateway.calls.clear()

    rows = SchedulerDataRepository(host.context().data).list_gpu_utilization_alert_candidates(
        cutoff=cutoff,
        limit=500,
    )

    assert len(rows) == 500
    queries = [
        args[0]
        for operation, args, _kwargs in host.gateway.calls
        if operation == "data:GpuAllocation:list"
    ]
    assert [(query.page, query.page_size) for query in queries] == [(1, 500)]


@pytest.mark.parametrize("limit", (0, 501, "500", 500.0, True))
def test_v3_gpu_alert_repository_rejects_invalid_or_multi_page_limit(limit: object) -> None:
    """候选扫描上限拒绝越界与非精确整数取值。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    with pytest.raises(ValueError, match="1 到 500"):
        SchedulerDataRepository(_host().context().data).list_gpu_utilization_alert_candidates(
            cutoff=datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc),
            limit=limit,
        )


@pytest.mark.parametrize(
    "cutoff",
    (
        datetime(2026, 7, 15, 8, 0),
        "2026-07-15T08:00:00+00:00",
        None,
    ),
)
def test_v3_gpu_alert_repository_rejects_invalid_cutoff(cutoff: object) -> None:
    """截止时间必须是带时区的 datetime，其它类型直接拒绝。"""
    from backend.scheduler.repositories import SchedulerDataRepository

    with pytest.raises(ValueError, match="cutoff"):
        SchedulerDataRepository(_host().context().data).list_gpu_utilization_alert_candidates(
            cutoff=cutoff,
        )


def test_v3_gpu_alert_service_builds_low_and_recovery_intents_after_query() -> None:
    """扫描在查询完成后依次解析遥测与归属，分别产出低利用率与恢复事件。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.gpu_alerts_v3 import (
        EVENT_GPU_LOW_UTILIZATION,
        EVENT_GPU_LOW_UTILIZATION_RECOVERED,
        GpuAlertConfig,
        GpuJobIdentity,
        GpuTelemetrySummary,
        scan_gpu_utilization_alerts,
    )

    now = datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc)
    host = _host()
    low_device_id = _create_device(
        host,
        node_uuid="node-low",
        accelerator_id="gpu-low",
        vendor="NVIDIA Corporation",
        model="H100 SXM",
    )
    recovered_device_id = _create_device(
        host,
        node_uuid="node-recovered",
        accelerator_id="gpu-recovered",
        vendor="Advanced Micro Devices",
        model="MI300X Accelerator",
    )
    low_allocation_id = _create_allocation(
        host,
        device_id=low_device_id,
        job_id="job-low",
        state="active",
        reserved_at=now - timedelta(seconds=300),
    )
    recovered_allocation_id = _create_allocation(
        host,
        device_id=recovered_device_id,
        job_id="job-recovered",
        state="active",
        reserved_at=now - timedelta(seconds=301),
    )
    host.gateway.calls.clear()
    callback_order: list[tuple[str, str]] = []

    def resolve_telemetry(
        node_uuid: str,
        accelerator_id: str,
        window_seconds: int,
    ) -> GpuTelemetrySummary:
        """断言遥测解析发生在候选查询之后，并返回对应平均利用率。"""
        list_calls = [call for call in host.gateway.calls if call[0] == "data:GpuAllocation:list"]
        assert len(list_calls) == 1
        callback_order.append(("telemetry", accelerator_id))
        average = 3.1415926 if accelerator_id == "gpu-low" else 45.6789123
        return GpuTelemetrySummary(
            node_uuid=node_uuid,
            accelerator_id=accelerator_id,
            average_utilization=average,
            sample_count=9,
        )

    def resolve_job(job_id: str) -> GpuJobIdentity:
        """按作业名解析出项目归属身份。"""
        callback_order.append(("job", job_id))
        return GpuJobIdentity(project_id=f"project-{job_id}", job_id=job_id)

    result = scan_gpu_utilization_alerts(
        SchedulerDataRepository(host.context().data),
        now=now,
        config=GpuAlertConfig(
            limit=500,
            window_seconds=900,
            min_runtime_seconds=300,
            utilization_threshold=10,
            min_samples=2,
        ),
        resolve_telemetry=resolve_telemetry,
        resolve_job_identity=resolve_job,
    )

    assert result.scanned_allocations == 2
    assert result.events_published == 1
    assert result.recovery_events_published == 1
    assert result.skipped_allocations == 0
    by_job = {intent.job_id: intent for intent in result.intents}
    low = by_job["job-low"]
    assert low.event_name == EVENT_GPU_LOW_UTILIZATION
    assert dict(low.payload) == {
        "project_id": "project-job-low",
        "job_id": "job-low",
        "allocation_id": low_allocation_id,
        "gpu_device_id": low_device_id,
        "node_uuid": "node-low",
        "accelerator_id": "gpu-low",
        "allocation_state": "active",
        "reserved_at": (now - timedelta(seconds=300)).isoformat(),
        "runtime_seconds": 300,
        "window_seconds": 900,
        "sample_count": 9,
        "average_utilization": 3.1416,
        "threshold": 10.0,
        "vendor": "NVIDIA Corporation",
        "model": "H100 SXM",
    }
    recovered = by_job["job-recovered"]
    assert recovered.event_name == EVENT_GPU_LOW_UTILIZATION_RECOVERED
    assert dict(recovered.payload) == {
        "project_id": "project-job-recovered",
        "job_id": "job-recovered",
        "allocation_id": recovered_allocation_id,
        "gpu_device_id": recovered_device_id,
        "node_uuid": "node-recovered",
        "accelerator_id": "gpu-recovered",
        "allocation_state": "active",
        "reserved_at": (now - timedelta(seconds=301)).isoformat(),
        "runtime_seconds": 301,
        "window_seconds": 900,
        "sample_count": 9,
        "average_utilization": 45.6789,
        "threshold": 10.0,
        "vendor": "Advanced Micro Devices",
        "model": "MI300X Accelerator",
        "resolved": True,
    }
    assert callback_order.count(("job", "job-low")) == 1
    assert callback_order.count(("job", "job-recovered")) == 1
    assert callback_order.index(("telemetry", "gpu-low")) < callback_order.index(("job", "job-low"))
    assert callback_order.index(("telemetry", "gpu-recovered")) < callback_order.index(
        ("job", "job-recovered")
    )
    with pytest.raises(FrozenInstanceError):
        low.runtime_seconds = 0  # type: ignore[misc]
    with pytest.raises(TypeError):
        low.payload["threshold"] = 90.0  # type: ignore[index]
    with pytest.raises(FrozenInstanceError):
        result.skipped_allocations = 2  # type: ignore[misc]


def test_v3_gpu_alert_service_skips_bad_telemetry_and_continues() -> None:
    """遥测异常、缺失、类型不符或样本不足的分配被跳过后继续扫描。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.gpu_alerts_v3 import (
        GpuAlertConfig,
        GpuJobIdentity,
        GpuTelemetrySummary,
        scan_gpu_utilization_alerts,
    )

    now = datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc)
    host = _host()
    kinds = ("error", "none", "mapping", "few", "mismatch", "good")
    for index, kind in enumerate(kinds):
        device_id = _create_device(
            host,
            node_uuid=f"node-{kind}",
            accelerator_id=f"gpu-{kind}",
        )
        _create_allocation(
            host,
            device_id=device_id,
            job_id=f"job-{kind}",
            state="active",
            reserved_at=now - timedelta(seconds=600 + index),
        )
    job_calls: list[str] = []

    def resolve_telemetry(
        node_uuid: str,
        accelerator_id: str,
        _window_seconds: int,
    ) -> GpuTelemetrySummary | None:
        """按加速卡名返回异常、空值、样本不足或节点不匹配的遥测摘要。"""
        kind = accelerator_id.removeprefix("gpu-")
        if kind == "error":
            raise RuntimeError("telemetry unavailable")
        if kind == "none":
            return None
        if kind == "mapping":
            return {"average_utilization": 1, "sample_count": 8}  # type: ignore[return-value]
        if kind == "few":
            return GpuTelemetrySummary(node_uuid, accelerator_id, 1.0, 1)
        if kind == "mismatch":
            return GpuTelemetrySummary("node-other", accelerator_id, 1.0, 8)
        return GpuTelemetrySummary(node_uuid, accelerator_id, 1.0, 8)

    def resolve_job(job_id: str) -> GpuJobIdentity:
        """为全部作业返回同一项目归属。"""
        job_calls.append(job_id)
        return GpuJobIdentity(project_id="project-a", job_id=job_id)

    result = scan_gpu_utilization_alerts(
        SchedulerDataRepository(host.context().data),
        now=now,
        config=GpuAlertConfig(min_samples=2),
        resolve_telemetry=resolve_telemetry,
        resolve_job_identity=resolve_job,
    )

    assert result.scanned_allocations == 6
    assert result.skipped_allocations == 5
    assert result.events_published == 1
    assert result.recovery_events_published == 0
    assert tuple(intent.job_id for intent in result.intents) == ("job-good",)
    assert job_calls == ["job-good"]


def test_v3_gpu_alert_classifies_with_unrounded_average_and_keeps_old_runtime() -> None:
    """分类用未取整的平均利用率判定，运行时长取真实分配时长。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.gpu_alerts_v3 import (
        EVENT_GPU_LOW_UTILIZATION,
        GpuAlertConfig,
        GpuJobIdentity,
        GpuTelemetrySummary,
        scan_gpu_utilization_alerts,
    )

    now = datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc)
    host = _host()
    device_id = _create_device(host)
    _create_allocation(
        host,
        device_id=device_id,
        job_id="job-boundary",
        state="active",
        reserved_at=now - timedelta(days=30),
    )

    result = scan_gpu_utilization_alerts(
        SchedulerDataRepository(host.context().data),
        now=now,
        config=GpuAlertConfig(utilization_threshold=10),
        resolve_telemetry=lambda node, accelerator, _window: GpuTelemetrySummary(
            node,
            accelerator,
            9.99996,
            10,
        ),
        resolve_job_identity=lambda job_id: GpuJobIdentity("project-a", job_id),
    )

    assert result.events_published == 1
    assert result.recovery_events_published == 0
    assert result.intents[0].event_name == EVENT_GPU_LOW_UTILIZATION
    assert result.intents[0].average_utilization == 10.0
    assert result.intents[0].runtime_seconds == 30 * 86_400


def test_v3_gpu_alert_raw_classification_survives_rounding_across_precise_threshold() -> None:
    """平均利用率取整后越过阈值时，判定仍以原始值为准。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.gpu_alerts_v3 import (
        EVENT_GPU_LOW_UTILIZATION_RECOVERED,
        GpuAlertConfig,
        GpuJobIdentity,
        GpuTelemetrySummary,
        scan_gpu_utilization_alerts,
    )

    now = datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc)
    host = _host()
    device_id = _create_device(host)
    _create_allocation(
        host,
        device_id=device_id,
        job_id="job-precise-threshold",
        state="active",
        reserved_at=now - timedelta(seconds=600),
    )

    result = scan_gpu_utilization_alerts(
        SchedulerDataRepository(host.context().data),
        now=now,
        config=GpuAlertConfig(utilization_threshold=9.99992),
        resolve_telemetry=lambda node, accelerator, _window: GpuTelemetrySummary(
            node,
            accelerator,
            9.99994,
            10,
        ),
        resolve_job_identity=lambda job_id: GpuJobIdentity("project-a", job_id),
    )

    assert result.events_published == 0
    assert result.recovery_events_published == 1
    assert result.intents[0].event_name == EVENT_GPU_LOW_UTILIZATION_RECOVERED
    assert result.intents[0].average_utilization == 9.9999
    assert result.intents[0].threshold == 9.99992


def test_v3_gpu_alert_service_skips_bad_job_resolvers_and_missing_device() -> None:
    """归属解析异常或缺失设备的分配被跳过，且不浪费遥测查询。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.gpu_alerts_v3 import (
        GpuAlertConfig,
        GpuJobIdentity,
        GpuTelemetrySummary,
        scan_gpu_utilization_alerts,
    )

    now = datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc)
    host = _host()
    for index, kind in enumerate(("error", "none", "mapping", "mismatch", "good")):
        device_id = _create_device(
            host,
            node_uuid=f"node-{kind}",
            accelerator_id=f"gpu-{kind}",
        )
        _create_allocation(
            host,
            device_id=device_id,
            job_id=f"job-{kind}",
            state="active",
            reserved_at=now - timedelta(seconds=600 + index),
        )
    _create_allocation(
        host,
        device_id="00000000-0000-0000-0000-000000000099",
        job_id="job-missing-device",
        state="active",
        reserved_at=now - timedelta(seconds=700),
    )
    telemetry_calls: list[str] = []

    def resolve_telemetry(
        node_uuid: str,
        accelerator_id: str,
        _window_seconds: int,
    ) -> GpuTelemetrySummary:
        """记录被查询的加速卡并返回统一低利用率摘要。"""
        telemetry_calls.append(accelerator_id)
        return GpuTelemetrySummary(node_uuid, accelerator_id, 1.0, 8)

    def resolve_job(job_id: str) -> GpuJobIdentity | None:
        """按作业名返回异常、空值、字典、不匹配或正常归属。"""
        kind = job_id.removeprefix("job-")
        if kind == "error":
            raise RuntimeError("training-core unavailable")
        if kind == "none":
            return None
        if kind == "mapping":
            return {"project_id": "project-a", "job_id": job_id}  # type: ignore[return-value]
        if kind == "mismatch":
            return GpuJobIdentity(project_id="project-a", job_id="job-other")
        return GpuJobIdentity(project_id="project-a", job_id=job_id)

    result = scan_gpu_utilization_alerts(
        SchedulerDataRepository(host.context().data),
        now=now,
        config=GpuAlertConfig(),
        resolve_telemetry=resolve_telemetry,
        resolve_job_identity=resolve_job,
    )

    assert result.scanned_allocations == 6
    assert result.skipped_allocations == 5
    assert result.events_published == 1
    assert tuple(intent.job_id for intent in result.intents) == ("job-good",)
    assert "job-missing-device" not in telemetry_calls


@pytest.mark.parametrize(
    "kwargs",
    (
        {"limit": 0},
        {"limit": 501},
        {"limit": "500"},
        {"limit": 500.0},
        {"limit": True},
        {"window_seconds": 59},
        {"window_seconds": 86_401},
        {"window_seconds": True},
        {"min_runtime_seconds": 59},
        {"min_runtime_seconds": 86_401},
        {"min_runtime_seconds": 60.0},
        {"utilization_threshold": True},
        {"utilization_threshold": float("nan")},
        {"utilization_threshold": float("inf")},
        pytest.param({"utilization_threshold": 10**10_000}, id="huge-threshold"),
        {"utilization_threshold": -0.1},
        {"utilization_threshold": 100.1},
        {"min_samples": 0},
        {"min_samples": 10_001},
        {"min_samples": 1.0},
    ),
)
def test_v3_gpu_alert_rejects_invalid_config(kwargs: dict[str, object]) -> None:
    """告警配置的上限、窗口、阈值与样本数拒绝非法取值。"""
    from backend.scheduler.services.gpu_alerts_v3 import GpuAlertConfig

    with pytest.raises(ValueError):
        GpuAlertConfig(**kwargs)


@pytest.mark.parametrize(
    ("average", "sample_count"),
    (
        (None, 1),
        (0.0, 0),
        (float("nan"), 1),
        (float("inf"), 1),
        pytest.param(10**10_000, 1, id="huge-average"),
        (-0.1, 1),
        (100.1, 1),
        (True, 1),
        (1.0, True),
        (1.0, -1),
        (1.0, 1.0),
    ),
)
def test_v3_gpu_alert_rejects_invalid_telemetry_summary(
    average: object,
    sample_count: object,
) -> None:
    """遥测摘要的平均利用率与样本数拒绝非精确类型与越界值。"""
    from backend.scheduler.services.gpu_alerts_v3 import GpuTelemetrySummary

    with pytest.raises(ValueError):
        GpuTelemetrySummary("node-a", "gpu-0", average, sample_count)


def test_v3_gpu_alert_rejects_unbounded_telemetry_sample_count() -> None:
    """样本数超过上限时遥测摘要构造被拒绝。"""
    from backend.scheduler.services.gpu_alerts_v3 import (
        MAX_GPU_TELEMETRY_SAMPLE_COUNT,
        GpuTelemetrySummary,
    )

    with pytest.raises(ValueError, match="sample_count"):
        GpuTelemetrySummary(
            "node-a",
            "gpu-0",
            1.0,
            MAX_GPU_TELEMETRY_SAMPLE_COUNT + 1,
        )


def test_v3_gpu_alert_accepts_explicit_empty_telemetry_summary() -> None:
    """显式声明零样本的空遥测摘要被接受。"""
    from backend.scheduler.services.gpu_alerts_v3 import GpuTelemetrySummary

    assert GpuTelemetrySummary("node-a", "gpu-0", None, 0).sample_count == 0


@pytest.mark.parametrize(
    ("factory", "args"),
    (
        ("identity", (" project-a", "job-a")),
        ("identity", ("project a", "job-a")),
        ("identity", ("project\u2003a", "job-a")),
        ("identity", ("project-a", "job\ta")),
        ("identity", (f"project-{chr(0xD800)}", "job-a")),
        ("telemetry", ("node a", "gpu-0", 1.0, 1)),
        ("telemetry", ("node-a", "gpu\u20030", 1.0, 1)),
        ("telemetry", ("node\x00a", "gpu-0", 1.0, 1)),
        ("telemetry", (f"node-{chr(0xD800)}", "gpu-0", 1.0, 1)),
    ),
)
def test_v3_gpu_alert_rejects_invalid_identity_text(factory: str, args: tuple[object, ...]) -> None:
    """身份与遥测摘要的文本字段拒绝空白、控制字符与非法码点。"""
    from backend.scheduler.services.gpu_alerts_v3 import GpuJobIdentity, GpuTelemetrySummary

    with pytest.raises(ValueError):
        if factory == "identity":
            GpuJobIdentity(*args)
        else:
            GpuTelemetrySummary(*args)


def test_v3_gpu_alert_rejects_invalid_now_and_contract_objects() -> None:
    """扫描拒绝无时区的 now 与非契约类型的配置对象。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.gpu_alerts_v3 import GpuAlertConfig, scan_gpu_utilization_alerts

    repository = SchedulerDataRepository(_host().context().data)
    with pytest.raises(ValueError, match="now"):
        scan_gpu_utilization_alerts(
            repository,
            now=datetime(2026, 7, 15, 8, 0),
            config=GpuAlertConfig(),
            resolve_telemetry=lambda *_args: None,
            resolve_job_identity=lambda _job_id: None,
        )
    with pytest.raises(TypeError, match="config"):
        scan_gpu_utilization_alerts(
            repository,
            now=datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc),
            config=object(),
            resolve_telemetry=lambda *_args: None,
            resolve_job_identity=lambda _job_id: None,
        )


def test_v3_gpu_alert_intent_rejects_unsafe_direct_text_and_stays_within_budget() -> None:
    """告警意图的载荷受字节预算约束，且直接构造非法文本被拒绝。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services import gpu_alerts_v3

    now = datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc)
    host = _host()
    device_id = _create_device(host)
    _create_allocation(
        host,
        device_id=device_id,
        job_id="job-safe",
        state="active",
        reserved_at=now - timedelta(seconds=600),
    )
    intent = gpu_alerts_v3.scan_gpu_utilization_alerts(
        SchedulerDataRepository(host.context().data),
        now=now,
        config=gpu_alerts_v3.GpuAlertConfig(),
        resolve_telemetry=lambda node, accelerator, _window: gpu_alerts_v3.GpuTelemetrySummary(
            node,
            accelerator,
            1.0,
            3,
        ),
        resolve_job_identity=lambda job_id: gpu_alerts_v3.GpuJobIdentity("project-a", job_id),
    ).intents[0]

    serialized = json.dumps(
        dict(intent.payload),
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    assert len(serialized) <= gpu_alerts_v3.MAX_GPU_ALERT_PAYLOAD_BYTES
    for field_name, unsafe in (
        ("project_id", "project other"),
        ("job_id", "job\u2003other"),
        ("allocation_id", " allocation"),
        ("node_uuid", "node\tother"),
        ("accelerator_id", "gpu\nother"),
        ("vendor", " NVIDIA"),
        ("vendor", "NVIDIA\u2003Corp"),
        ("model", "H100\x00SXM"),
        ("model", f"H100-{chr(0xD800)}"),
    ):
        with pytest.raises(ValueError):
            replace(intent, **{field_name: unsafe})
    with pytest.raises(ValueError):
        replace(intent, average_utilization=float("nan"))
    with pytest.raises(ValueError):
        replace(intent, threshold=float("inf"))
    with pytest.raises(ValueError, match="resolved"):
        replace(intent, resolved=True)
    with pytest.raises(ValueError):
        replace(intent, average_utilization=90.0)


def test_v3_gpu_alert_source_has_no_host_orm_or_side_effect_escape_hatch() -> None:
    """告警服务与仓储源码不含宿主、ORM、副作用或动态属性调用。"""
    from backend.scheduler import repositories
    from backend.scheduler.services import gpu_alerts_v3

    forbidden = (
        "from django",
        "import django",
        "src.plugin_sdk.database",
        "._models",
        "PluginService",
        "get_context(",
        "publish_event",
        "call_plugin_api",
        ".transaction(",
        "getattr(",
        "setattr(",
        "hasattr(",
    )
    service_source = open(gpu_alerts_v3.__file__, encoding="utf-8").read()
    assert not [token for token in forbidden if token in service_source]
    repository_source = open(repositories.__file__, encoding="utf-8").read()
    assert "select_related" not in repository_source
