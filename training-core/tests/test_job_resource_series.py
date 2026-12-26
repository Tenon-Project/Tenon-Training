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
        "state": "completed",
        "assigned_node_uuids": (NODE_A,),
        "assigned_gpu_alloc_ids": ("alloc-0", "alloc-1"),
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
    from backend.scheduler.repositories import SchedulerDataRepository

    monkeypatch.setattr(training_backend, "_get_plugin", lambda: plugin)
    monkeypatch.setattr(training_backend, "_require_plugin", lambda: plugin)
    monkeypatch.setattr(resource_series, "_data", lambda value=None: data or object())
    monkeypatch.setattr(job_queries.JobQueryRepository, "get", lambda self, job_id: job or _job())
    monkeypatch.setattr(
        project_access.ProjectAccessRepository, "require_member",
        lambda self, project_id, user_id=None: None,
    )
    monkeypatch.setattr(resource_series, "_assert_actor_authorized", lambda actor: False)
    monkeypatch.setattr(SchedulerDataRepository, "list_job_gpu_allocations", lambda self, jid: (
        SimpleNamespace(id="alloc-0", job_id=JOB_ID, gpu_device_id="device-0"),
        SimpleNamespace(id="alloc-1", job_id=JOB_ID, gpu_device_id="device-1"),
        SimpleNamespace(id="unassigned", job_id=JOB_ID, gpu_device_id="device-other"),
    ))
    devices = {"device-0": SimpleNamespace(node_uuid=NODE_A, accelerator_id="gpu-0", model="RTX 4090"),
               "device-1": SimpleNamespace(node_uuid=NODE_A, accelerator_id="gpu-1", model="RTX 4090"),
               "device-other": SimpleNamespace(node_uuid=NODE_A, accelerator_id="gpu-secret", model="other")}
    monkeypatch.setattr(SchedulerDataRepository, "get_gpu_device", lambda self, did: devices[did])
    return resource_series


def test_node_series_buckets_and_averages(monkeypatch):
    plugin = _RecordingPlugin({
        "st_node_usage": [TelemetryRow(START_MS+10_000, (("node_uuid", NODE_A),), (("cpu_usage", 99),))],
        "st_plugin_metric": [
            TelemetryRow(START_MS+10000, (("entity_id", JOB_ID), ("stream", "resource"), ("project_id", PROJECT_ID)), (("metric_name", "cpu_usage_pct"), ("numeric_value", 20), ("source", "venv_cgroup"))),
            TelemetryRow(START_MS+40000, (("entity_id", JOB_ID), ("stream", "resource"), ("project_id", PROJECT_ID)), (("metric_name", "cpu_usage_pct"), ("numeric_value", 40), ("source", "venv_cgroup"))),
        ],
    })
    svc = _install(monkeypatch, plugin)
    result = svc.resource_series(SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m")
    assert result["interval"] == "1m"
    assert result["start_ts"] == START_MS and result["end_ts"] == START_MS + 5*60000
    assert result["precision"]["node"] == "none" and result["node_series"] == []
    assert not any(call["super_table"] == "st_node_usage" for call in plugin.calls)
    assert result["task_series"][0]["ts"] == START_MS
    assert result["task_series"][0]["cpu_usage"] == 30.0
    assert result["task_series"][0]["cpu_used_cores"] == pytest.approx(.3)
    assert result["task_series"][0]["cpu_usage_percent"] is None
    assert result["task_cpu_capacity_cores"] is None
    assert result["task_series"][0]["memory_total"] is None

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
    assert result["precision"]["accelerator"] == "allocated_device"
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
                tags=(("entity_id", JOB_ID), ("stream", "resource"), ("project_id", PROJECT_ID)),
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
    rows = [
        TelemetryRow(ts=ts, tags=(("entity_id", JOB_ID), ("stream", "resource"), ("project_id", PROJECT_ID)),
                     values=(("metric_name", "cpu_usage_pct"), ("numeric_value", value), ("source", "venv_cgroup")))
        for ts,value in [(START_MS-60000,99),(START_MS+6*60000,98),(START_MS+30000,10)]
    ]
    plugin = _RecordingPlugin({"st_plugin_metric": rows})
    svc = _install(monkeypatch, plugin)
    result = svc.resource_series(SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m")
    assert [p["cpu_usage"] for p in result["task_series"]] == [10.0]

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
    plugin = _RecordingPlugin({"st_plugin_metric": [
        TelemetryRow(START_MS+5000, (("entity_id", JOB_ID), ("stream", "resource"), ("project_id", PROJECT_ID)),
                     (("metric_name", "cpu_usage_pct"), ("numeric_value", 30), ("source", "venv_cgroup")), from_fallback=True)
    ]})
    svc = _install(monkeypatch, plugin)
    result = svc.resource_series(SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m")
    assert result["task_series"][0]["cpu_usage"] == 30
    assert result["degraded"] == ["task_series"]

def test_telemetry_failure_degrades_segment(monkeypatch):
    plugin = _RecordingPlugin(failures={"st_plugin_metric"})
    svc = _install(monkeypatch, plugin)
    result = svc.resource_series(SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m")
    assert result["task_series"] == []
    assert "task_series" in result["degraded"]
    assert result["precision"]["task"] == "none"

def test_accelerator_failure_degrades_but_node_survives(monkeypatch):
    plugin = _RecordingPlugin(failures={"st_node_accelerator"}, responses={"st_plugin_metric": [
        TelemetryRow(START_MS+30000, (("entity_id", JOB_ID), ("stream", "resource"), ("project_id", PROJECT_ID)),
                     (("metric_name", "cpu_usage_pct"), ("numeric_value", 10), ("source", "venv_cgroup")))
    ]})
    svc = _install(monkeypatch, plugin)
    result = svc.resource_series(SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m")
    assert result["task_series"][0]["cpu_usage"] == 10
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

    assert result["precision"]["accelerator"] == "allocated_device"
    assert result["accelerator_series"][0]["gpu_util"] == 42.0


def test_node_scope_comes_only_from_job_assignment(monkeypatch):
    plugin = _RecordingPlugin()
    svc = _install(monkeypatch, plugin)
    svc.resource_series(SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m")
    assert not any(call["super_table"] == "st_node_usage" for call in plugin.calls)
    device_calls = [c for c in plugin.calls if c["super_table"] == "st_node_accelerator"]
    assert len(device_calls) == 1
    filters = {f.field: f for f in device_calls[0]["filters"]}
    assert filters["node_uuid"].value == NODE_A
    assert set(filters["accelerator_id"].value) == {"gpu-0", "gpu-1"}

def test_invalid_node_uuid_is_filtered_out(monkeypatch):
    plugin = _RecordingPlugin()
    svc = _install(monkeypatch, plugin, job=_job(assigned_node_uuids=(NODE_A, "not-a-uuid", "123")))
    svc.resource_series(SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m")
    device_calls = [c for c in plugin.calls if c["super_table"] == "st_node_accelerator"]
    assert len(device_calls) == 1
    assert device_calls[0]["filters"][0].value == NODE_A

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
    svc = _install(monkeypatch, plugin, job=_job(finished_at=None, state="running"))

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

    call = next(c for c in plugin.calls if c["super_table"] == "st_plugin_metric")
    assert call["time_range"].start_ts == START_MS // 1000
    assert call["time_range"].end_ts == (START_MS + 5 * 60_000 + 999) // 1000


def test_missing_memory_total_degrades_percentage(monkeypatch):
    plugin = _RecordingPlugin({"st_plugin_metric": [
        TelemetryRow(START_MS+30000, (("entity_id", JOB_ID), ("stream", "resource"), ("project_id", PROJECT_ID)),
                     (("metric_name", "memory_used_bytes"), ("numeric_value", 1000), ("source", "venv_cgroup")))
    ]})
    svc = _install(monkeypatch, plugin, job=_job(assigned_node_uuids=(NODE_B,)))
    result = svc.resource_series(SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m")
    point = result["task_series"][0]
    assert point["memory_used"] == 1000.0
    assert point["memory_total"] is None
    assert point["memory_usage"] is None

def test_cgroup_samples_have_real_counter_buckets_and_missing_fields(monkeypatch):
    rows = [
        TelemetryRow(ts=START_MS+ts, tags=(("entity_id", JOB_ID), ("stream", "resource"), ("project_id", PROJECT_ID)),
                     values=(("metric_name", field), ("numeric_value", value), ("source", "venv_cgroup")))
        for ts, field, value in [(5000,"cpu_usage_pct",10),(10000,"disk_write_bytes",4096),
                                 (20000,"disk_write_bytes",8192),(30000,"network_rx_bytes",0)]
    ]
    plugin = _RecordingPlugin({"st_plugin_metric": rows})
    svc = _install(monkeypatch, plugin)
    result = svc.resource_series(SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m")
    assert result["precision"]["task"] == "cgroup"
    point = result["task_series"][0]
    assert point["disk_write_bytes"] == 8192
    assert point["network_rx_bytes"] == 0
    assert point["network_tx_bytes"] is None and point["disk_read_bytes"] is None


def test_default_interval_is_1s_and_coarsens_long_windows(monkeypatch):
    plugin = _RecordingPlugin({"st_plugin_metric": []})
    svc = _install(monkeypatch, plugin)
    short = svc.resource_series(SimpleNamespace(user_id=7, is_superuser=False), JOB_ID)
    assert short["interval"] == "1s"
    coarsened_label, coarsened_ms = svc._clamp_interval_for_window("1s", 1_000, 24 * 3600 * 1000)
    assert coarsened_label == "30s"
    assert coarsened_ms == 30_000

@pytest.mark.parametrize("source,runner,capacity,raw,percent,over", [
    ("venv_cgroup","venv",4,120.77586494018118,30.193966235045295,False),
    ("docker","docker",2,120.0,60.0,False),
    ("venv_cgroup","venv",1,120.0,100.0,True),
    ("venv_cgroup","venv",1,0.0,0.0,False),
    ("venv","venv",4,120.0,None,None),
    ("docker","venv",4,120.0,None,None),
])
def test_cpu_percent_projection_preserves_raw_and_uses_bound_capacity(monkeypatch, source, runner, capacity, raw, percent, over):
    from backend.repositories import dispatch_ledger
    plugin = _RecordingPlugin({"st_plugin_metric": [
        TelemetryRow(ts=START_MS+5000,tags=(("entity_id",JOB_ID),("stream","resource"),("project_id",PROJECT_ID)),
                     values=(("metric_name","cpu_usage_pct"),("numeric_value",raw),("source",source))),
    ]})
    job = _job(runner_kind=runner)
    svc = _install(monkeypatch,plugin,job=job)
    monkeypatch.setattr(dispatch_ledger,"assigned_cpu_capacity",lambda data,selected: capacity if selected is job else None)
    result=svc.resource_series(SimpleNamespace(user_id=7,is_superuser=False),JOB_ID)
    point=result["task_series"][0]
    assert point["cpu_usage"] == raw
    assert point["cpu_used_cores"] == pytest.approx(raw/100)
    assert point["cpu_over_capacity"] is over
    assert point["cpu_usage_percent"] == (pytest.approx(percent) if percent is not None else None)
    assert result["task_cpu_capacity_cores"] == (capacity if percent is not None else None)


def test_immutable_cpu_dispatch_snapshot_rejects_wrong_execution_and_multi_node(monkeypatch):
    from backend.repositories import dispatch_ledger as ledger
    handle="dispatch-"+"a"*64
    job=_job(runner_exec_handle=handle,runner_kind="venv",experiment_id="exp",submitted_by_user_id=7,assigned_gpu_alloc_ids=())
    intent={"job_id":JOB_ID,"project_id":PROJECT_ID,"entry_version":1,"job_version":3,
            "node_uuid":NODE_A,"runner_kind":"venv","runner_plugin_id":"training-runner-venv","allocations":[]}
    request={"dispatch_id":handle[9:],"exec_handle_id":handle,"job_id":JOB_ID,"project_id":PROJECT_ID,
             "expected_job_version":3,"node_uuid":NODE_A,"runner_kind":"venv","runner_plugin_id":"training-runner-venv","allocation_ids":[]}
    payload={"intent":intent,"request":request,"actor_user_id":7,"experiment_id":"exp","compute":[{"cpu_count":4,"node_uuid":NODE_A}],
             "last_job_version":4,"advances":[],"phase":"done","compensation_type":""}
    row=SimpleNamespace(fields={"idempotency_key":"dispatch-ledger:"+handle[9:],"aggregate_id":JOB_ID,"project_id":PROJECT_ID,"payload_json":payload})
    monkeypatch.setattr(ledger,"_lookup",lambda data,selected: row if selected==handle else None)
    assert ledger.assigned_cpu_capacity(None,job)==4
    assert ledger.assigned_cpu_capacity(None,_job(**{**job.__dict__,"runner_exec_handle":"dispatch-"+"b"*64})) is None
    assert ledger.assigned_cpu_capacity(None,_job(**{**job.__dict__,"assigned_node_uuids":(NODE_A,NODE_B)})) is None
    assert ledger.assigned_cpu_capacity(None,_job(**{**job.__dict__,"project_id":"different"})) is None
    assert ledger.assigned_cpu_capacity(None,_job(**{**job.__dict__,"runner_kind":"docker"})) is None
    assert ledger.assigned_cpu_capacity(None,_job(**{**job.__dict__,"assigned_gpu_alloc_ids":("different",)})) is None
    payload["compute"][0]["cpu_count"]=False
    assert ledger.assigned_cpu_capacity(None,job) is None
