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
    """构造一个带默认资源归属的内存任务对象。

    Args:
        **overrides: 需要覆盖的字段键值。

    Returns:
        SimpleNamespace: 任务替身对象。
    """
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
        """初始化预设响应、故障表与调用记录。

        Args:
            responses: 按超级表索引的预设遥测行。
            failures: 需要抛出异常的超级表名集合。
        """
        self.responses = responses or {}
        self.failures = failures or set()
        self.calls: list[dict] = []
        self.node_details = {NODE_A: SimpleNamespace(memory_total=64_000_000_000)}

    def host_query_telemetry(self, actor_context, super_table, *, filters=(), time_range=None, aggregation=None):
        """记录查询参数，按超级表返回预设行或抛异常。

        Args:
            actor_context: 调用方身份上下文。
            super_table: 目标超级表名。
            filters: 过滤条件序列。
            time_range: 时间范围对象。
            aggregation: 聚合配置。

        Returns:
            list[TelemetryRow]: 该超级表的预设遥测行。

        Raises:
            RuntimeError: 当该超级表在故障表中时抛出，用于模拟 TDengine 不可用。
        """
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
        """按节点标识读取节点详情。

        Args:
            node_uuid: 节点标识。

        Returns:
            节点详情对象，未登记时返回 None。
        """
        return self.node_details.get(node_uuid)


def _install(monkeypatch, plugin, *, job=None, data=None):
    """把资源曲线服务依赖的插件、仓储与授权检查全部替换为受控替身。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。
        plugin: 用于替换宿主插件的替身对象。
        job: 任务仓储返回的任务对象，缺省时使用默认任务。
        data: 数据网关替身，缺省时使用空对象。

    Returns:
        module: 已打桩的 resource_series 服务模块。
    """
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
    """任务曲线按分钟分桶取均值，且不查询整机 CPU 表。"""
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
    """加速器曲线按分配到的设备分组，精度标记为 allocated_device。"""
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
    """存在进程级采样时优先采用进程数据，而非整机加速器曲线。"""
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
    """docker 来源的指标标记为容器精度，并正确换算内存占用百分比。"""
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
    """venv 来源的指标标记为进程精度而非容器精度。"""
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
    """任务无分配节点时三段曲线均为空且不发起任何遥测查询。"""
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
    """时间窗外的采样点被丢弃，只保留窗口内的数据。"""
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
    """结束时间早于开始时间时抛出校验错误。"""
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
    """空串、缺单位、注入片段等非法 interval 一律被拒。"""
    from backend.exceptions import ValidationError

    plugin = _RecordingPlugin()
    svc = _install(monkeypatch, plugin)

    with pytest.raises(ValidationError):
        svc.resource_series(
            SimpleNamespace(user_id=7, is_superuser=False), JOB_ID,
            interval=bad_interval,
        )


def test_job_not_found_raises(monkeypatch):
    """任务不存在时抛出 NotFound 异常。"""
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
    """非项目成员读取资源曲线时抛出 IDOR 异常。"""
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
    """超管跳过项目成员校验，不触发成员查询。"""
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
    """来自主库降级表的数据只把任务曲线标记为降级段。"""
    plugin = _RecordingPlugin({"st_plugin_metric": [
        TelemetryRow(START_MS+5000, (("entity_id", JOB_ID), ("stream", "resource"), ("project_id", PROJECT_ID)),
                     (("metric_name", "cpu_usage_pct"), ("numeric_value", 30), ("source", "venv_cgroup")), from_fallback=True)
    ]})
    svc = _install(monkeypatch, plugin)
    result = svc.resource_series(SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m")
    assert result["task_series"][0]["cpu_usage"] == 30
    assert result["degraded"] == ["task_series"]

def test_telemetry_failure_degrades_segment(monkeypatch):
    """指标表查询失败时任务曲线降级为空并记入降级清单。"""
    plugin = _RecordingPlugin(failures={"st_plugin_metric"})
    svc = _install(monkeypatch, plugin)
    result = svc.resource_series(SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m")
    assert result["task_series"] == []
    assert "task_series" in result["degraded"]
    assert result["precision"]["task"] == "none"

def test_accelerator_failure_degrades_but_node_survives(monkeypatch):
    """加速器表查询失败只降级加速器段，任务曲线不受影响。"""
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
    """进程级采样查询失败时回退到已分配设备的整机曲线。"""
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
    """节点范围只取自任务分配，过滤条件精确到分配到的加速器。"""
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
    """非法节点标识在发起查询前被过滤掉。"""
    plugin = _RecordingPlugin()
    svc = _install(monkeypatch, plugin, job=_job(assigned_node_uuids=(NODE_A, "not-a-uuid", "123")))
    svc.resource_series(SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m")
    device_calls = [c for c in plugin.calls if c["super_table"] == "st_node_accelerator"]
    assert len(device_calls) == 1
    assert device_calls[0]["filters"][0].value == NODE_A

def test_normalized_node_uuids_dedupes():
    """节点标识归一化后去重，并剔除非法与空值。"""
    from backend.services.resource_series import _normalized_node_uuids

    values = _normalized_node_uuids([NODE_A, NODE_A.upper(), "bad", ""])
    assert values == [NODE_A]


def test_default_window_uses_job_start_and_finish(monkeypatch):
    """未指定时间窗时默认取任务的起止时间。"""
    plugin = _RecordingPlugin()
    svc = _install(monkeypatch, plugin)

    result = svc.resource_series(
        SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
    )

    assert result["start_ts"] == START_MS
    assert result["end_ts"] == START_MS + 5 * 60_000


def test_finished_job_does_not_use_now(monkeypatch):
    """已结束任务的窗口不延伸到当前时间。"""
    plugin = _RecordingPlugin()
    svc = _install(monkeypatch, plugin)

    result = svc.resource_series(
        SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
    )

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    assert result["end_ts"] < now_ms


def test_running_job_uses_now(monkeypatch):
    """运行中任务的窗口右边界取当前时间。"""
    plugin = _RecordingPlugin()
    svc = _install(monkeypatch, plugin, job=_job(finished_at=None, state="running"))

    result = svc.resource_series(
        SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
    )

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    assert abs(result["end_ts"] - now_ms) < 5_000


def test_time_range_converted_to_seconds(monkeypatch):
    """毫秒时间窗转为秒级并对上界向上取整。"""
    plugin = _RecordingPlugin()
    svc = _install(monkeypatch, plugin)

    svc.resource_series(
        SimpleNamespace(user_id=7, is_superuser=False), JOB_ID, interval="1m",
    )

    call = next(c for c in plugin.calls if c["super_table"] == "st_plugin_metric")
    assert call["time_range"].start_ts == START_MS // 1000
    assert call["time_range"].end_ts == (START_MS + 5 * 60_000 + 999) // 1000


def test_missing_memory_total_degrades_percentage(monkeypatch):
    """缺少内存总量时只回显已用值，百分比留空不猜测。"""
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
    """cgroup 计数器型指标取最新值入桶，未采集的字段留空。"""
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
    """默认分桶为 1 秒，长窗口自动放宽到 30 秒。"""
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
    """CPU 百分比按已分配核数换算，同时保留原始值并标注是否超配。"""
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
    """CPU 分配快照不可变，执行句柄、项目、运行器或分配不匹配时一律拒绝。"""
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
