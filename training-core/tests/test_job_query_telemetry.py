"""训练任务 GPU 序列的遥测端口回归测试。"""

from __future__ import annotations

from types import SimpleNamespace


def test_gpu_series_queries_host_telemetry_port(monkeypatch):
    """GPU 序列经宿主遥测端口查询，非法 UUID 被过滤且采样值取均值。"""
    import backend as training_backend
    from backend.services import job_query
    from src.plugin_sdk.telemetry import TelemetryRow

    node_uuid = "11111111-1111-1111-1111-111111111111"
    other_node_uuid = "22222222-2222-2222-2222-222222222222"
    start_ms = 1_700_000_000_000
    end_ms = start_ms + 60_000
    calls = []

    class FakePlugin:
        """替身插件：捕获遥测查询参数并返回预置遥测行。"""

        def host_query_telemetry(self, actor_context, super_table, *, filters=(), time_range=None, aggregation=None):
            """记录查询参数并返回预置的遥测行。

            Args:
                actor_context: 调用方身份上下文。
                super_table: 目标超级表名。
                filters: 过滤条件序列。
                time_range: 时间范围对象。
                aggregation: 聚合配置。

            Returns:
                list[TelemetryRow]: 含目标节点两帧与越界帧的遥测行。
            """
            calls.append({
                "actor_context": actor_context,
                "super_table": super_table,
                "filters": filters,
                "time_range": time_range,
                "aggregation": aggregation,
            })
            return [
                TelemetryRow(
                    ts=start_ms + 10_000,
                    tags=(("node_uuid", node_uuid),),
                    values=(
                        ("usage", 10),
                        ("memory_used", 100),
                        ("memory_total", 1000),
                        ("memory_usage", 10),
                        ("temperature", 50),
                        ("power", 200),
                    ),
                ),
                TelemetryRow(
                    ts=start_ms + 50_000,
                    tags=(("node_uuid", node_uuid),),
                    values=(
                        ("usage", 30),
                        ("memory_used", 300),
                        ("memory_total", 1000),
                        ("memory_usage", 30),
                        ("temperature", 70),
                        ("power", 220),
                    ),
                ),
                TelemetryRow(
                    ts=end_ms + 10_000,
                    tags=(("node_uuid", other_node_uuid),),
                    values=(("usage", 90),),
                ),
            ]

    monkeypatch.setattr(training_backend, "_get_plugin", lambda: FakePlugin())

    actor = SimpleNamespace(user_id=7, is_superuser=False)
    rows = job_query._query_gpu_series_from_tdengine(
        [node_uuid, "not-a-uuid"],
        start_ms,
        end_ms,
        "1m",
        actor=actor,
    )

    assert len(calls) == 1
    call = calls[0]
    assert call["super_table"] == "st_node_accelerator"
    assert call["actor_context"] == {
        "user_id": 7,
        "is_superuser": False,
        "service_caller_plugin_id": "training-core",
    }
    assert call["time_range"].start_ts == start_ms // 1000
    assert call["time_range"].end_ts == end_ms // 1000
    assert len(call["filters"]) == 1
    assert call["filters"][0].field == "node_uuid"
    assert call["filters"][0].op == "in"
    assert call["filters"][0].value == (node_uuid,)

    assert len(rows) == 1
    assert rows[0].pop("timestamp") == "2023-11-14T22:13:20+00:00"
    assert rows[0] == {
        "ts": start_ms,
        "gpu_util": 20.0,
        "memory_used": 200.0,
        "memory_total": 1000.0,
        "memory_usage": 20.0,
        "temperature": 60.0,
        "power_usage": 210.0,
    }
