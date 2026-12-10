from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


def _host() -> FakeHost:
    host = FakeHost(plugin_id="training-core")
    return host.declare_model(
        "TrainingJob",
        fields={
            "id": "uuid", "state": "str", "submitted_by_user_id": "int",
            "assigned_node_uuids_json": "json",
        },
        operations=("list",),
        readable_fields=("id", "state", "submitted_by_user_id", "assigned_node_uuids_json"),
        writable_fields=(),
        filters={"state": ("eq",)},
        ordering=("id",),
    )


def _job(host, *, state="running", user_id=7, nodes=()):
    row = {
        "id": str(uuid4()), "state": state, "submitted_by_user_id": user_id,
        "assigned_node_uuids_json": list(nodes),
    }
    host.gateway.declared_v3_models["TrainingJob"].rows.append(row)
    return row


def _plugin(stdout=""):
    plugin = MagicMock()
    handle = SimpleNamespace(handle_id="handle-1", stdout=stdout)
    plugin.host_execute_command_on_node.return_value = handle
    plugin.host_get_command_handle.return_value = handle
    plugin.host_request_node_artifact_upload.return_value = SimpleNamespace(handle_id="upload-1")
    return plugin


def _service(host, plugin):
    from backend.repositories.tensorboard_scan import TensorBoardScanRepository
    from backend.services.tensorboard_scan import TensorBoardScanService

    return TensorBoardScanService(
        TensorBoardScanRepository(host.context().data),
        plugin,
    )


def test_v3_tensorboard_scan_actor_uses_validated_job_submitter() -> None:
    from backend.repositories.tensorboard_scan import TensorBoardScanJob
    from backend.services.tensorboard_scan import _get_actor_context

    actor = _get_actor_context(TensorBoardScanJob(str(uuid4()), 37, ()))

    assert actor.user_id == 37
    assert actor.is_superuser is False


def test_v3_tensorboard_scan_filters_running_and_skips_unassigned_jobs() -> None:
    host = _host()
    _job(host, state="queued", nodes=(str(uuid4()),))
    _job(host, state="running", nodes=())
    plugin = _plugin()

    result = _service(host, plugin).scan({})

    assert result == {"scanned": 0, "uploaded": 0, "skipped": 1, "errors": 0}
    plugin.host_execute_command_on_node.assert_not_called()


def test_v3_tensorboard_scan_dispatches_per_job_marker_and_uploads_new_files() -> None:
    from backend.services.tensorboard_scan import _TB_LOGS_DIR, _TB_MARKER_PREFIX

    host = _host()
    node_uuid = str(uuid4())
    job = _job(host, nodes=(node_uuid,))
    plugin = _plugin(
        "/workspace/tb-logs/events.out.tfevents.1\n"
        "/workspace/tb-logs/events.out.tfevents.2\n"
    )

    result = _service(host, plugin).scan({})

    assert result == {"scanned": 1, "uploaded": 1, "skipped": 0, "errors": 0}
    find_call, touch_call = plugin.host_execute_command_on_node.call_args_list
    assert find_call.kwargs["node_uuid"] == node_uuid
    assert "find" in find_call.kwargs["shell"]
    assert _TB_LOGS_DIR in find_call.kwargs["shell"]
    assert _TB_MARKER_PREFIX in find_call.kwargs["shell"]
    assert job["id"] in find_call.kwargs["shell"]
    assert touch_call.kwargs["shell"].startswith("touch ")
    upload = plugin.host_request_node_artifact_upload.call_args.kwargs
    assert upload["node_uuid"] == node_uuid
    assert upload["namespace_key"] == f"tb-events/{job['id']}/"


def test_v3_tensorboard_scan_is_replay_safe_and_tolerates_one_unavailable_node() -> None:
    host = _host()
    bad_node, good_node = str(uuid4()), str(uuid4())
    _job(host, nodes=(bad_node, good_node))
    plugin = _plugin("/workspace/tb-logs/events.out.tfevents.1\n")
    original = plugin.host_execute_command_on_node.return_value

    def execute(**kwargs):
        if kwargs["node_uuid"] == bad_node:
            raise ConnectionError("node unavailable")
        return original

    plugin.host_execute_command_on_node.side_effect = execute
    service = _service(host, plugin)

    first = service.scan({})
    second = service.scan({})

    assert first == second == {"scanned": 2, "uploaded": 1, "skipped": 0, "errors": 1}
    assert plugin.host_request_node_artifact_upload.call_count == 2


def test_tensorboard_scan_skips_nodes_with_no_new_event_files() -> None:
    """仅扫描输出了新事件文件的节点会提交上传。"""
    host = _host()
    nodes = (str(uuid4()), str(uuid4()))
    _job(host, nodes=nodes)
    plugin = _plugin()

    assert _service(host, plugin).scan({}) == {
        "scanned": 2, "uploaded": 0, "skipped": 0, "errors": 0,
    }
    assert tuple(call.kwargs["node_uuid"] for call in plugin.host_execute_command_on_node.call_args_list) == nodes
    assert all("-newer" in call.kwargs["shell"] for call in plugin.host_execute_command_on_node.call_args_list)
    plugin.host_request_node_artifact_upload.assert_not_called()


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
