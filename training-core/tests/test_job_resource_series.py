"""训练任务资源曲线（resource_series）的正反向测试。

覆盖：分桶聚合、空数据、时间窗边界、非法 interval、节点范围来源、
telemetry 端口异常降级、跨项目 IDOR、accelerator 归因优选。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.plugin_sdk.telemetry import TelemetryRow


NODE_A = "11111111-1111-1111-1111-111111111111"
NODE_B = "22222222-2222-2222-2222-222222222222"
JOB_ID = "33333333-3333-3333-3333-333333333333"
PROJECT_ID = "44444444-4444-4444-4444-444444444444"

START = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
START_MS = int(START.timestamp() * 1000)


def _job(**overrides):
    base = {
        "id": JOB_ID,
        "project_id": PROJECT_ID,
        "assigned_node_uuids": (NODE_A,),
        "started_at": START,
        "finished_at": START + timedelta(minutes=5),
        "submitted_at": START - timedelta(minutes=1),
    }
    base.update(overrides)
    return SimpleNamespace(**base)


class _RecordingPlugin:
    """记录 telemetry 查询并按超级表返回预设行。"""

    def __init__(self, responses: dict[str, list[TelemetryRow]] | None = None,
                 failures: set[str] | None = None):
        self.responses = responses or {}
        self.failures = failures or set()
        self.calls: list[dict] = []
        self.node_details = {NODE_A: SimpleNamespace(memory_total=64_000_000_000)}

    def host_query_telemetry(self, actor_context, super_table, *, filters=(), time_range=None, aggregation=None):
        self.calls.append({
            "actor_context": actor_context,
            "super_table": super_table,
            "filters": filters,
            "time_range": time_range,
        })
        if super_table in self.failures:
            raise RuntimeError(f"tdengine unavailable for {super_table}")
        return self.responses.get(super_table, [])

    def get_node(self, node_uuid):
        return self.node_details.get(node_uuid)


def _install(monkeypatch, plugin, *, job=None, data=None):
    import backend as training_backend
    from backend.services import resource_series
    from backend.repositories import job_queries, project_access

    monkeypatch.setattr(training_backend, "_get_plugin", lambda: plugin)
    monkeypatch.setattr(training_backend, "_require_plugin", lambda: plugin)
    monkeypatch.setattr(resource_series, "_data", lambda value=None: data or object())
    monkeypatch.setattr(job_queries.JobQueryRepository, "get", lambda self, job_id: job or _job())
    monkeypatch.setattr(
        project_access.ProjectAccessRepository, "require_member",
        lambda self, project_id, user_id=None: None,
    )
    monkeypatch.setattr(resource_series, "_assert_actor_authorized", lambda actor: False)
    return resource_series


def test_node_series_buckets_and_averages(monkeypatch):
    plugin = _RecordingPlugin({
        "st_node_usage": [
            TelemetryRow(
                ts=START_MS + 10_000,
                tags=(("node_uuid", NODE_A),),
                values=(("cpu_usage", 20), ("memory_used", 8_000_000_000),
                        ("swap_used", 0), ("loadavg_1m", 1.0),
                        ("loadavg_5m", 1.5), ("loadavg_15m", 2.0)),
            ),
            TelemetryRow(
                ts=START_MS + 40_000,
                tags=(("node_uuid", NODE_A),),
                values=(("cpu_usage", 40), ("memory_used", 12_000_000_000),
                        ("swap_used", 0), ("loadavg_1m", 3.0),
                        ("loadavg_5m", 3.5), ("loadavg_15m", 4.0)),
            ),
        ],
    })
    svc = _install(monkeypatch, plugin)

    result = svc.resource_series(
        SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
    )

    assert result["interval"] == "1m"
    assert result["start_ts"] == START_MS
    assert result["end_ts"] == START_MS + 5 * 60_000
    assert result["precision"]["node"] == "node"
    assert len(result["node_series"]) == 1
    point = result["node_series"][0]
    assert point["ts"] == START_MS
    assert point["cpu_usage"] == 30.0
    assert point["memory_used"] == 10_000_000_000.0
    # 节点端口契约不提供内存总量，因此不给百分比而保留绝对字节。
    assert point["memory_total"] is None
    assert point["memory_usage"] is None
    assert point["loadavg_1m"] == 2.0


def test_accelerator_series_grouped_per_device(monkeypatch):
    plugin = _RecordingPlugin({
        "st_node_usage": [],
        "st_node_accelerator": [
            TelemetryRow(
                ts=START_MS + 5_000,
                tags=(("node_uuid", NODE_A), ("accelerator_id", "gpu-0"),
                      ("name", "RTX 4090"), ("device_index", 0)),
                values=(("usage", 60.0), ("memory_used", 100), ("memory_total", 1000),
                        ("memory_usage", 10.0), ("temperature", 70.0), ("power", 300.0)),
            ),
            TelemetryRow(
                ts=START_MS + 5_000,
                tags=(("node_uuid", NODE_A), ("accelerator_id", "gpu-1"),
                      ("name", "RTX 4090"), ("device_index", 1)),
                values=(("usage", 20.0), ("memory_used", 50), ("memory_total", 1000),
                        ("memory_usage", 5.0), ("temperature", 50.0), ("power", 100.0)),
            ),
        ],
    })
    svc = _install(monkeypatch, plugin)

    result = svc.resource_series(
        SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
    )

    devices = {item["accelerator_id"] for item in result["accelerator_series"]}
    assert devices == {"gpu-0", "gpu-1"}
    assert result["precision"]["accelerator"] == "node"
    gpu0 = next(item for item in result["accelerator_series"] if item["accelerator_id"] == "gpu-0")
    assert gpu0["gpu_util"] == 60.0
    assert gpu0["label"] == "RTX 4090 #0"


def test_process_rows_take_precedence_for_accelerator(monkeypatch):
    plugin = _RecordingPlugin({
        "st_node_usage": [],
        "st_node_accelerator": [
            TelemetryRow(
                ts=START_MS + 5_000,
                tags=(("node_uuid", NODE_A), ("accelerator_id", "gpu-0"), ("name", "GPU")),
                values=(("usage", 99.0),),
            ),
        ],
        "st_node_accelerator_process": [
            TelemetryRow(
                ts=START_MS + 5_000,
                tags=(("node_uuid", NODE_A), ("accelerator_id", "gpu-0"),
                      ("pid", 41), ("job_id_hint", JOB_ID)),
                values=(("sm_util_pct", 15.0), ("gpu_mem_used_bytes", 2048)),
            ),
        ],
    })
    svc = _install(monkeypatch, plugin)

    result = svc.resource_series(
        SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
    )

    assert result["precision"]["accelerator"] == "process"
    assert result["accelerator_series"][0]["gpu_util"] == 15.0
    # 整机曲线未被采用
    assert result["accelerator_series"][0]["gpu_util"] != 99.0


def test_task_series_reports_container_precision(monkeypatch):
    plugin = _RecordingPlugin({
        "st_node_usage": [],
        "st_plugin_metric": [
            TelemetryRow(
                ts=START_MS + 30_000,
                tags=(("entity_id", JOB_ID), ("stream", "resource"), ("project_id", PROJECT_ID)),
                values=(("metric_name", "cpu_usage_pct"), ("numeric_value", 120.0),
                        ("source", "docker"), ("sequence", START_MS + 30_000)),
            ),
            TelemetryRow(
                ts=START_MS + 30_000,
                tags=(("entity_id", JOB_ID), ("stream", "resource"), ("project_id", PROJECT_ID)),
                values=(("metric_name", "memory_used_bytes"), ("numeric_value", 4_000_000_000.0),
                        ("source", "docker"), ("sequence", START_MS + 30_000)),
            ),
            TelemetryRow(
                ts=START_MS + 30_000,
                tags=(("entity_id", JOB_ID), ("stream", "resource"), ("project_id", PROJECT_ID)),
                values=(("metric_name", "memory_total_bytes"), ("numeric_value", 8_000_000_000.0),
                        ("source", "docker"), ("sequence", START_MS + 30_000)),
            ),
        ],
    })
    svc = _install(monkeypatch, plugin)

    result = svc.resource_series(
        SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
    )

    assert result["precision"]["task"] == "container"
    point = result["task_series"][0]
    assert point["cpu_usage"] == 120.0
    assert point["memory_used"] == 4_000_000_000.0
    assert point["memory_usage"] == pytest.approx(50.0)


def test_task_series_venv_source_is_process_precision(monkeypatch):
    plugin = _RecordingPlugin({
        "st_plugin_metric": [
            TelemetryRow(
                ts=START_MS + 30_000,
                tags=(("entity_id", JOB_ID), ("stream", "resource")),
                values=(("metric_name", "cpu_usage_pct"), ("numeric_value", 50.0),
                        ("source", "venv"), ("sequence", START_MS + 30_000)),
            ),
        ],
    })
    svc = _install(monkeypatch, plugin)

    result = svc.resource_series(
        SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
    )

    assert result["precision"]["task"] == "process"


def test_empty_job_returns_empty_series(monkeypatch):
    plugin = _RecordingPlugin()
    svc = _install(monkeypatch, plugin, job=_job(assigned_node_uuids=()))

    result = svc.resource_series(
        SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
    )

    assert result["node_series"] == []
    assert result["accelerator_series"] == []
    assert result["task_series"] == []
    assert result["precision"] == {"node": "none", "accelerator": "none", "task": "none"}
    assert result["degraded"] == []
    # 无分配节点时不应发起任何 telemetry 查询
    assert plugin.calls == []


def test_out_of_window_rows_are_dropped(monkeypatch):
    plugin = _RecordingPlugin({
        "st_node_usage": [
            TelemetryRow(ts=START_MS - 60_000, tags=(("node_uuid", NODE_A),),
                         values=(("cpu_usage", 99),)),
            TelemetryRow(ts=START_MS + 6 * 60_000, tags=(("node_uuid", NODE_A),),
                         values=(("cpu_usage", 98),)),
            TelemetryRow(ts=START_MS + 30_000, tags=(("node_uuid", NODE_A),),
                         values=(("cpu_usage", 10),)),
        ],
    })
    svc = _install(monkeypatch, plugin)

    result = svc.resource_series(
        SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
    )

    assert [p["cpu_usage"] for p in result["node_series"]] == [10.0]


def test_end_before_start_is_rejected(monkeypatch):
    from backend.exceptions import ValidationError

    plugin = _RecordingPlugin()
    svc = _install(monkeypatch, plugin)

    with pytest.raises(ValidationError):
        svc.resource_series(
            SimpleNamespace(user_id=7, is_superuser=False), JOB_ID,
            start_ts=str(START_MS), end_ts=str(START_MS - 1000),
        )


@pytest.mark.parametrize("bad_interval", ["", "1", "m", "1x", "1m30s", "-1m", "1m;drop"])
def test_invalid_interval_is_rejected(monkeypatch, bad_interval):
    from backend.exceptions import ValidationError

    plugin = _RecordingPlugin()
    svc = _install(monkeypatch, plugin)

    with pytest.raises(ValidationError):
        svc.resource_series(
            SimpleNamespace(user_id=7, is_superuser=False), JOB_ID,
            interval=bad_interval,
        )


def test_job_not_found_raises(monkeypatch):
    from backend.exceptions import NotFound

    plugin = _RecordingPlugin()
    svc = _install(monkeypatch, plugin, job=None)
    import backend as training_backend
    from backend.repositories import job_queries
    monkeypatch.setattr(job_queries.JobQueryRepository, "get", lambda self, job_id: None)

    with pytest.raises(NotFound):
        svc.resource_series(
            SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
        )


def test_non_member_is_rejected(monkeypatch):
    from backend.exceptions import IDORError

    plugin = _RecordingPlugin()
    svc = _install(monkeypatch, plugin)
    from backend.repositories import project_access
    monkeypatch.setattr(
        project_access.ProjectAccessRepository, "require_member",
        lambda self, project_id, user_id=None: (_ for _ in ()).throw(PermissionError("not member")),
    )

    with pytest.raises(IDORError):
        svc.resource_series(
            SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
        )


def test_superuser_skips_membership_check(monkeypatch):
    plugin = _RecordingPlugin()
    svc = _install(monkeypatch, plugin)
    from backend.repositories import project_access
    called = []
    monkeypatch.setattr(
        project_access.ProjectAccessRepository, "require_member",
        lambda self, project_id, user_id=None: called.append(project_id),
    )

    svc.resource_series(
        SimpleNamespace(user_id=1, is_superuser=True), JOB_ID, interval="1m",
    )

    assert called == []


def test_fallback_data_marks_only_affected_segment(monkeypatch):
    plugin = _RecordingPlugin({"st_node_usage": [
        TelemetryRow(START_MS + 5000, (("node_uuid", NODE_A),), (("cpu_usage", 30),), from_fallback=True),
    ]})
    svc = _install(monkeypatch, plugin)
    result = svc.resource_series(SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m")
    assert result["node_series"]
    assert result["degraded"] == ["node_series"]


def test_telemetry_failure_degrades_segment(monkeypatch):
    plugin = _RecordingPlugin(failures={"st_node_usage"})
    svc = _install(monkeypatch, plugin)

    result = svc.resource_series(
        SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
    )

    assert result["node_series"] == []
    assert "node_series" in result["degraded"]
    assert result["precision"]["node"] == "none"


def test_accelerator_failure_degrades_but_node_survives(monkeypatch):
    plugin = _RecordingPlugin(
        failures={"st_node_accelerator"},
        responses={"st_node_usage": [
            TelemetryRow(ts=START_MS + 30_000, tags=(("node_uuid", NODE_A),),
                         values=(("cpu_usage", 10),)),
        ]},
    )
    svc = _install(monkeypatch, plugin)

    result = svc.resource_series(
        SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
    )

    assert result["node_series"]
    assert result["accelerator_series"] == []
    assert "accelerator_series" in result["degraded"]


def test_process_query_failure_falls_back_to_node(monkeypatch):
    plugin = _RecordingPlugin(
        failures={"st_node_accelerator_process"},
        responses={"st_node_accelerator": [
            TelemetryRow(ts=START_MS + 30_000,
                         tags=(("node_uuid", NODE_A), ("accelerator_id", "gpu-0")),
                         values=(("usage", 42.0),)),
        ]},
    )
    svc = _install(monkeypatch, plugin)

    result = svc.resource_series(
        SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
    )

    assert result["precision"]["accelerator"] == "node"
    assert result["accelerator_series"][0]["gpu_util"] == 42.0


def test_node_scope_comes_only_from_job_assignment(monkeypatch):
    plugin = _RecordingPlugin()
    svc = _install(monkeypatch, plugin)

    svc.resource_series(
        SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
    )

    node_calls = [c for c in plugin.calls if c["super_table"] == "st_node_usage"]
    assert len(node_calls) == 1
    node_filter = node_calls[0]["filters"][0]
    assert node_filter.field == "node_uuid"
    assert node_filter.op == "in"
    assert node_filter.value == (NODE_A,)


def test_invalid_node_uuid_is_filtered_out(monkeypatch):
    plugin = _RecordingPlugin()
    svc = _install(
        monkeypatch, plugin,
        job=_job(assigned_node_uuids=(NODE_A, "not-a-uuid", "123")),
    )

    svc.resource_series(
        SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
    )

    node_calls = [c for c in plugin.calls if c["super_table"] == "st_node_usage"]
    assert node_calls[0]["filters"][0].value == (NODE_A,)


def test_normalized_node_uuids_dedupes():
    from backend.services.resource_series import _normalized_node_uuids

    values = _normalized_node_uuids([NODE_A, NODE_A.upper(), "bad", ""])
    assert values == [NODE_A]


def test_default_window_uses_job_start_and_finish(monkeypatch):
    plugin = _RecordingPlugin()
    svc = _install(monkeypatch, plugin)

    result = svc.resource_series(
        SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
    )

    assert result["start_ts"] == START_MS
    assert result["end_ts"] == START_MS + 5 * 60_000


def test_finished_job_does_not_use_now(monkeypatch):
    plugin = _RecordingPlugin()
    svc = _install(monkeypatch, plugin)

    result = svc.resource_series(
        SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
    )

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    assert result["end_ts"] < now_ms


def test_running_job_uses_now(monkeypatch):
    plugin = _RecordingPlugin()
    svc = _install(monkeypatch, plugin, job=_job(finished_at=None))

    result = svc.resource_series(
        SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
    )

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    assert abs(result["end_ts"] - now_ms) < 5_000


def test_time_range_converted_to_seconds(monkeypatch):
    plugin = _RecordingPlugin()
    svc = _install(monkeypatch, plugin)

    svc.resource_series(
        SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
    )

    call = next(c for c in plugin.calls if c["super_table"] == "st_node_usage")
    assert call["time_range"].start_ts == START_MS // 1000
    assert call["time_range"].end_ts == (START_MS + 5 * 60_000 + 999) // 1000


def test_missing_memory_total_degrades_percentage(monkeypatch):
    plugin = _RecordingPlugin({
        "st_node_usage": [
            TelemetryRow(ts=START_MS + 30_000, tags=(("node_uuid", NODE_B),),
                         values=(("cpu_usage", 10), ("memory_used", 1000))),
        ],
    })
    plugin.node_details = {}
    svc = _install(
        monkeypatch, plugin,
        job=_job(assigned_node_uuids=(NODE_B,)),
    )

    result = svc.resource_series(
        SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
    )

    point = result["node_series"][0]
    assert point["memory_used"] == 1000.0
    assert point["memory_total"] is None
    assert point["memory_usage"] is None
