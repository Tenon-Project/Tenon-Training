from __future__ import annotations

from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


def _host() -> FakeHost:
    host = FakeHost(plugin_id="training-core")
    host.declare_model(
        "TrainingJob",
        fields={
            "id": "uuid", "state": "str", "submitted_by_user_id": "int",
            "assigned_node_uuids_json": "json", "project_id": "uuid", "runner_kind": "str", "runner_exec_handle": "str", "version": "int",
        },
        operations=("get", "list", "update"),
        readable_fields=("id", "state", "submitted_by_user_id", "assigned_node_uuids_json", "project_id", "runner_kind", "runner_exec_handle"),
        writable_fields=("state",),
        filters={"state": ("eq",)},
        ordering=("id",),
    )
    fields = {"aggregate_id": "str", "project_id": "str", "event_type": "str",
              "payload_json": "json", "published": "bool", "idempotency_key": "str",
              "version": "int"}
    host.declare_model("JobOutboxEvent", fields={"id": "uuid", **fields},
        operations=("get", "list", "create", "update"),
        readable_fields=tuple(fields),
        writable_fields=tuple(k for k in fields if k not in ("version", "idempotency_key")),
        filters={"aggregate_id": ("eq",), "event_type": ("eq",)},
        idempotency_field="idempotency_key", ordering=("id",))
    return host


def _job(host, *, state="running", user_id=7, nodes=()):
    row = {
        "id": str(uuid4()), "state": state, "submitted_by_user_id": user_id,
        "assigned_node_uuids_json": list(nodes),
        "project_id": str(uuid4()), "runner_kind": "venv", "runner_exec_handle": "dispatch-1", "version": 1,
    }
    host.gateway.declared_v3_models["TrainingJob"].rows.append(row)
    return row


def _plugin():
    return MagicMock()


def _service(host, plugin):
    from backend.repositories.tensorboard_scan import TensorBoardScanRepository
    from backend.services.tensorboard_scan import TensorBoardScanService

    return TensorBoardScanService(
        TensorBoardScanRepository(host.context().data),
        plugin,
    )


def test_v3_tensorboard_scan_filters_running_and_skips_unassigned_jobs() -> None:
    host = _host()
    _job(host, state="queued", nodes=(str(uuid4()),))
    _job(host, state="running", nodes=())
    plugin = _plugin()

    result = _service(host, plugin).scan({})

    assert result == {"scanned": 0, "uploaded": 0, "skipped": 1, "errors": 0}
    plugin.call_plugin_api.assert_not_called()


def test_scan_uploads_once_in_job_scope(monkeypatch):
    register = MagicMock()
    monkeypatch.setattr("backend.services.tensorboard_scan.register_event_file", register)
    host = _host()
    node = str(uuid4())
    job = _job(host, nodes=(node,))
    plugin = _plugin()
    listing = {"files": [{"path": path, "size_bytes": 3} for path in (
        "../events.out.tfevents.secret", "run/events.out.tfevents.1",
    )]}
    plugin.call_plugin_api.side_effect = [
        listing, {"files": [{"index": 0, "status": "uploaded", "size_bytes": 3, "sha256": "a"*64}]}, listing,
    ]
    plugin.host_storage_head.side_effect = [None, {"size_bytes": 3}, {"size_bytes": 3}]
    plugin.host_storage_presigned_put.return_value = {"url": "https://storage.example/p"}
    plugin.host_storage_sha256.return_value = "a"*64
    service = _service(host, plugin)
    assert service.scan({})["uploaded"] == 1
    assert service.scan({})["uploaded"] == 0
    assert plugin.call_plugin_api.call_args_list[0].args == (
        "training-runner-venv", "training.runner.tensorboard.collect",
        {"job_id": job["id"], "node_uuid": node, "handle": "dispatch-1", "files": []},
    )
    assert register.call_args.kwargs["object_key"].startswith(f"tb-events/{job['id']}/")
    plugin.host_storage_presigned_put.assert_called_once()
    from src.plugin_sdk.data import DataQuery
    from backend.services.job_deletion import EXTERNAL_WRITE_ISSUED
    claims = host.context().data.repository("JobOutboxEvent").list(DataQuery(page_size=2))
    assert claims.total == 1
    claim = claims.records[0].fields
    assert claim["event_type"] == EXTERNAL_WRITE_ISSUED
    assert claim["aggregate_id"] == job["id"]
    assert claim["payload_json"]["object_key"] == register.call_args.kwargs["object_key"]
    assert claim["payload_json"]["safe_after"]
    plugin.host_execute_command_on_node.assert_not_called()


def test_scan_isolates_unavailable_node():
    host = _host()
    _job(host, nodes=(str(uuid4()), str(uuid4())))
    plugin = _plugin()
    plugin.call_plugin_api.side_effect = [TimeoutError(), {"files": []}]
    assert _service(host, plugin).scan({}) == {"scanned": 2, "uploaded": 0, "errors": 1, "skipped": 0}
    plugin.host_storage_presigned_put.assert_not_called()


def test_v3_tensorboard_scan_rejects_payload_and_unbounded_snapshot_before_side_effects() -> None:
    host = _host()
    plugin = _plugin()
    service = _service(host, plugin)

    with pytest.raises(ValueError, match="empty object"):
        service.scan({"limit": 1})
    for _ in range(501):
        _job(host, nodes=(str(uuid4()),))
    with pytest.raises(ValueError, match="hard limit"):
        service.scan({})

    plugin.host_execute_command_on_node.assert_not_called()


def test_list_running_accepts_host_hex_form_and_skips_malformed_rows() -> None:
    """宿主节点 id 惯例是 32 位无连字符 hex——必须接受而非拒绝。

    真实 node_list 存储无连字符 hex；此前强制「连字符规范形」的校验让
    周期扫描被一条正常任务行整体打断，陷入「失败 → 死信 → 重新入队」
    的永久循环。真非法值（无法解析为 UUID）仍跳过该行并告警。
    """
    from src.plugin_sdk import Log

    from backend.repositories.tensorboard_scan import TensorBoardScanRepository

    host = _host()
    hex_form = uuid4().hex  # 宿主惯例：无连字符
    good = _job(host, nodes=(hex_form,))
    _job(host, nodes=("not-a-uuid",))  # 真非法值

    warnings: list[str] = []
    original_warning = Log.warning
    Log.warning = lambda message, *a, **k: warnings.append(str(message))
    try:
        jobs = TensorBoardScanRepository(host.context().data).list_running()
    finally:
        Log.warning = original_warning

    assert [job.id for job in jobs] == [good["id"]]
    assert jobs[0].assigned_node_uuids == (hex_form,)
    assert any("skip malformed running job" in message for message in warnings)
