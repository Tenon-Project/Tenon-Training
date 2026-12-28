"""V3 归档物化服务测试。

基于 FakeHost 声明 v3 模型，验证归档打包提交与重放幂等（不二次上传）、
outbox 失败回滚与上传清理、零保留期日志删除失败行保留、未结算任务拒绝
归档，以及被取代（superseded）Worker 删除自身带版本号的对象。
"""
from __future__ import annotations

import io
import json
import tarfile
from datetime import datetime, timezone

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost
from src.plugin_sdk.testing.fake_host import FakeHostGateway


NOW = datetime(2026, 7, 17, 16, 0, tzinfo=timezone.utc)


class _FailingOutboxGateway(FakeHostGateway):
    """可注入故障的宿主网关桩：按需让 JobOutboxEvent 创建失败。"""

    fail_outbox = False

    def call_data(self, repository: str, operation: str, request: object):
        if self.fail_outbox and repository == "JobOutboxEvent" and operation == "create":
            raise RuntimeError("injected archival outbox failure")
        return super().call_data(repository, operation, request)


def _host(gateway: FakeHostGateway | None = None) -> FakeHost:
    """构造声明归档相关 v3 模型的 FakeHost。

    Args:
        gateway: 可选的自定义网关桩，缺省使用默认 FakeHostGateway。

    Returns:
        已声明游标、任务、认领、归档、指标、日志块与 outbox 模型的 FakeHost。
    """
    return FakeHost(plugin_id="training-core", gateway=gateway).declare_model(
        "TrainingReliableOutputCursor", fields={"id":"uuid","job_id":"uuid","terminal_final_sequence":"bigint",
            "terminal_ack_sequence":"bigint","next_sequence":"bigint","capture_incomplete":"bool"},operations=("list",),
        readable_fields=("terminal_final_sequence","terminal_ack_sequence","next_sequence","capture_incomplete"),writable_fields=(),
        filters={"job_id":("eq",)}, ordering=("id",), version_field="",
    ).declare_model(
        "TrainingJob",
        fields={
            "id": "uuid", "experiment_id": "uuid", "project_id": "uuid", "state": "str",
            "reserved_gpu_hours": "decimal", "actual_gpu_hours": "decimal",
            "submitted_at": "datetime", "started_at": "datetime", "finished_at": "datetime",
            "exit_code": "int", "entrypoint": "str", "env_preset_version_id": "uuid",
            "repro_bundle_json": "json", "idempotency_key": "str", "version": "int",
        },
        operations=("get", "create"),
        readable_fields=(
            "experiment_id", "project_id", "state", "reserved_gpu_hours", "actual_gpu_hours",
            "submitted_at", "started_at", "finished_at", "exit_code", "entrypoint",
            "env_preset_version_id", "repro_bundle_json",
        ),
        writable_fields=(
            "experiment_id", "project_id", "state", "reserved_gpu_hours", "actual_gpu_hours",
            "submitted_at", "started_at", "finished_at", "exit_code", "entrypoint",
            "env_preset_version_id", "repro_bundle_json",
        ), filters={}, version_field="version", idempotency_field="idempotency_key",
    ).declare_model(
        "ExperimentArchiveClaim",
        fields={
            "id": "uuid", "job_id": "uuid", "experiment_id": "uuid", "project_id": "uuid",
            "state": "str", "claimed_at": "datetime", "bundle_object_key": "str",
            "bundle_size_bytes": "int", "bundle_sha256": "str", "error_message": "str",
            "version": "int", "idempotency_key": "str",
        },
        operations=("list", "create", "update"),
        readable_fields=(
            "job_id", "experiment_id", "project_id", "state", "claimed_at",
            "bundle_object_key", "bundle_size_bytes", "bundle_sha256", "error_message", "version",
        ),
        writable_fields=(
            "job_id", "experiment_id", "project_id", "state", "claimed_at",
            "bundle_object_key", "bundle_size_bytes", "bundle_sha256", "error_message",
        ), filters={"job_id": ("eq",)}, version_field="version",
        idempotency_field="idempotency_key",
    ).declare_model(
        "ExperimentArchive",
        fields={
            "id": "uuid", "experiment_id": "uuid", "project_id": "uuid", "job_id": "uuid",
            "bundle_object_key": "str", "bundle_size_bytes": "int", "bundle_sha256": "str",
            "summary_json": "json", "archived_at": "datetime", "idempotency_key": "str",
        },
        operations=("list", "create"),
        readable_fields=(
            "experiment_id", "project_id", "job_id", "bundle_object_key",
            "bundle_size_bytes", "bundle_sha256", "summary_json", "archived_at",
        ),
        writable_fields=(
            "experiment_id", "project_id", "job_id", "bundle_object_key",
            "bundle_size_bytes", "bundle_sha256", "summary_json",
        ), filters={"job_id": ("eq",)}, version_field="",
        idempotency_field="idempotency_key", auto_now_add_fields=("archived_at",),
    ).declare_model(
        "TrainingJobMetric",
        fields={
            "id": "uuid", "job_id": "uuid", "step": "int", "name": "str",
            "value": "decimal", "recorded_at": "datetime",
        },
        operations=("list", "create"), readable_fields=("step", "name", "value", "recorded_at"),
        writable_fields=("job_id", "step", "name", "value", "recorded_at"),
        filters={"job_id": ("eq",)}, ordering=("recorded_at", "id"), version_field="",
    ).declare_model(
        "TrainingJobLogChunk",
        fields={"id": "uuid", "job_id": "uuid", "object_key": "str", "seq": "int", "level": "str", "byte_size": "int"},
        operations=("list", "create", "delete"), readable_fields=("object_key", "seq", "level", "byte_size"),
        writable_fields=("job_id", "object_key", "seq", "level", "byte_size"),
        filters={"job_id": ("eq",)}, ordering=("seq", "id"), version_field="",
    ).declare_model(
        "JobOutboxEvent",
        fields={
            "id": "uuid", "aggregate_id": "uuid", "project_id": "uuid", "event_type": "str",
            "payload_json": "json", "published": "bool", "version": "int", "idempotency_key": "str",
        },
        operations=("create","list"), readable_fields=("event_type","payload_json"),
        writable_fields=("aggregate_id", "project_id", "event_type", "payload_json", "published"),
        filters={"aggregate_id":("eq",),"event_type":("eq",)}, ordering=("id",),
        version_field="version", idempotency_field="idempotency_key",
    )


def _facts(host: FakeHost, *, logs: bool = True) -> str:
    """创建已完成任务的存量事实数据（指标，可选日志块）。

    Args:
        host: FakeHost 实例，数据写入其宿主上下文。
        logs: 是否同时创建 stdout/stderr 日志块。

    Returns:
        创建出的任务 ID 字符串。
    """
    data = host.context().data
    job = data.repository("TrainingJob").create(CreateRecord({
        "experiment_id": "00000000-0000-0000-0000-000000000011",
        "project_id": "00000000-0000-0000-0000-000000000022", "state": "completed",
        "reserved_gpu_hours": "1", "actual_gpu_hours": "0.8", "submitted_at": NOW,
        "started_at": NOW, "finished_at": NOW, "exit_code": 0, "entrypoint": "train.py",
        "env_preset_version_id": "00000000-0000-0000-0000-000000000033",
        "repro_bundle_json": {"seed": 7},
    }), idempotency_key="job")
    job_id = str(job.key.id)
    data.repository("TrainingJobMetric").create(CreateRecord({
        "job_id": job_id, "step": 1, "name": "loss", "value": "0.2", "recorded_at": NOW,
    }), idempotency_key="metric")
    if logs:
        data.repository("TrainingJobLogChunk").create(CreateRecord({
            "job_id": job_id, "object_key": "logs/stdout", "seq": 1, "level": "info", "byte_size": 0,
        }), idempotency_key="stdout")
        data.repository("TrainingJobLogChunk").create(CreateRecord({
            "job_id": job_id, "object_key": "logs/stderr", "seq": 2, "level": "stderr", "byte_size": 0,
        }), idempotency_key="stderr")
    return job_id


def _service(host: FakeHost, *, uploaded: dict, deleted: list, retention=30):
    """构造 ArchivalV3Service 并注入记录上传/删除的依赖桩。

    Args:
        host: FakeHost 实例，提供数据上下文。
        uploaded: 收集上传对象键与内容的字典。
        deleted: 收集被删除对象键的列表。
        retention: 日志保留天数，缺省 30。

    Returns:
        注入依赖桩后的 ArchivalV3Service 实例。
    """
    from backend.services.archival_v3 import ArchivalDependencies, ArchivalV3Service

    def upload(key, payload, content_type):
        assert content_type == "application/gzip"
        uploaded[key] = bytes(payload)

    return ArchivalV3Service(host.context().data, ArchivalDependencies(
        upload=upload, read=lambda key: {"logs/stdout": b"out\n", "logs/stderr": b"err\n"}[key],
        delete=deleted.append, retention_days=lambda: retention,
    ))


def test_v3_archival_packs_commits_and_replays_without_second_upload() -> None:
    """验证归档打包提交归档行与 outbox 事件，重放幂等跳过且不二次上传。"""
    host = _host()
    job_id = _facts(host)
    host.gateway.declared_v3_models['TrainingJob'].rows[0]['repro_bundle_json']['_submission_intent_sha256'] = 'a' * 64
    uploaded, deleted = {}, []
    service = _service(host, uploaded=uploaded, deleted=deleted)

    first = service.archive({"job_id": job_id}, now=NOW)
    replay = service.archive({"job_id": job_id}, now=NOW)

    assert first["archived"] is True and replay["idempotent_skip"] is True
    assert len(uploaded) == 1
    with tarfile.open(fileobj=io.BytesIO(next(iter(uploaded.values()))), mode="r:gz") as bundle:
        assert sorted(bundle.getnames()) == [
            "metrics.jsonl", "repro_bundle.json", "stderr.log", "stdout.log", "summary.json",
        ]
        assert json.load(bundle.extractfile('repro_bundle.json')) == {'seed': 7}
    assert len(host.gateway.declared_v3_models["ExperimentArchive"].rows) == 1
    assert len(host.gateway.declared_v3_models["JobOutboxEvent"].rows) == 1


def test_v3_archival_outbox_failure_rolls_back_archive_and_cleans_upload() -> None:
    """验证 outbox 创建失败时归档行回滚、认领置 failed 且已上传对象被清理。"""
    gateway = _FailingOutboxGateway(plugin_id="training-core")
    host = _host(gateway)
    job_id = _facts(host)
    uploaded, deleted = {}, []
    gateway.fail_outbox = True

    result = _service(host, uploaded=uploaded, deleted=deleted).archive({"job_id": job_id}, now=NOW)

    assert result["archived"] is False and result["retryable"] is True
    assert host.gateway.declared_v3_models["ExperimentArchive"].rows == []
    assert host.gateway.declared_v3_models["ExperimentArchiveClaim"].rows[0]["state"] == "failed"
    assert deleted == list(uploaded)


def test_v3_archival_zero_retention_keeps_failed_object_delete_row() -> None:
    """验证零保留期下对象删除失败的日志块行被保留（其余行正常删除）。"""
    from backend.services.archival_v3 import ArchivalDependencies, ArchivalV3Service

    host = _host()
    job_id = _facts(host)
    deleted = []

    def delete(key):
        if key == "logs/stderr":
            raise RuntimeError("storage unavailable")
        deleted.append(key)

    service = ArchivalV3Service(host.context().data, ArchivalDependencies(
        upload=lambda *_args: None,
        read=lambda key: {"logs/stdout": b"out", "logs/stderr": b"err"}[key],
        delete=delete, retention_days=lambda: 0,
    ))
    result = service.archive({"job_id": job_id}, now=NOW)

    assert result["log_chunks_deleted"] == 1
    rows = host.gateway.declared_v3_models["TrainingJobLogChunk"].rows
    assert [row["object_key"] for row in rows] == ["logs/stderr"]


def test_v3_archival_rejects_unsettled_job_before_claim_or_upload() -> None:
    """验证未终态结算的任务在认领或上传前即被拒绝归档。"""
    host = _host()
    job_id = _facts(host, logs=False)
    host.gateway.declared_v3_models["TrainingJob"].rows[0]["actual_gpu_hours"] = None
    uploaded, deleted = {}, []

    try:
        _service(host, uploaded=uploaded, deleted=deleted).archive({"job_id": job_id}, now=NOW)
    except Exception as exc:
        assert "尚未终态结算" in str(exc)
    else:
        raise AssertionError("unsettled job must fail")
    assert uploaded == {}
    assert host.gateway.declared_v3_models["ExperimentArchiveClaim"].rows == []


def test_v3_archival_superseded_worker_deletes_own_versioned_object() -> None:
    """验证被取代的 Worker 检出 superseded 后删除自身带版本号的对象且不落归档。"""
    from src.plugin_sdk.data import RecordKey, UpdateRecord
    from backend.services.archival_v3 import ArchivalDependencies, ArchivalV3Service

    host = _host()
    job_id = _facts(host, logs=False)
    deleted = []

    def upload(_key, _payload, _content_type):
        row = host.gateway.declared_v3_models["ExperimentArchiveClaim"].rows[0]
        host.context().data.repository("ExperimentArchiveClaim").update(
            RecordKey(row["id"]), UpdateRecord({"error_message": "new owner"}),
            expected_version=row["version"], select=("state", "version"),
        )

    service = ArchivalV3Service(host.context().data, ArchivalDependencies(
        upload=upload, read=lambda _key: b"", delete=deleted.append,
        retention_days=lambda: 30,
    ))
    result = service.archive({"job_id": job_id}, now=NOW)

    assert result == {
        "archived": False, "reason": "superseded", "retryable": True, "job_id": job_id,
    }
    assert len(deleted) == 1 and deleted[0].endswith("claim-1.tar.gz")
    assert host.gateway.declared_v3_models["ExperimentArchive"].rows == []
    assert host.gateway.declared_v3_models["JobOutboxEvent"].rows == []
