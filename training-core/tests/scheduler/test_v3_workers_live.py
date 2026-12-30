"""校验 v3 在线巡检 worker 对空数据的短路行为与载荷严格校验。

四个扫描 handler 在声明数据为空时必须返回全零统计，且不得触发任何插件 API
调用、事件发布或遥测查询；同时拒绝隐式类型转换（如 ``{"limit": True}``）与
未知参数，防止调度载荷被宽松解析。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from test_v3_gpu_alerts import _host as gpu_host
from test_v3_queue_alerts import _host as queue_alert_host
from test_v3_queue_orphan_reconciliation import _repository
from test_v3_terminal_reconciliation import _host as terminal_host


pytestmark = pytest.mark.unit


def test_v3_live_workers_skip_external_ports_for_empty_declared_data() -> None:
    """校验数据为空时四个巡检 handler 返回零统计且不触碰任何外部端口。"""
    from backend.scheduler.services.workers_live_v3 import (
        scan_allocation_leaks_handler_v3,
        scan_low_gpu_utilization_handler_v3,
        scan_queue_orphans_handler_v3,
        scan_queue_wait_alerts_handler_v3,
    )

    external: list[str] = []
    def plugin(host):
        """构造只记录外部副作用的假插件，ctx 绑定到给定的宿主夹具。"""
        return SimpleNamespace(
            ctx=host.context(),
            call_plugin_api=lambda *_args, **_kwargs: external.append("api"),
            publish_event=lambda *_args, **_kwargs: external.append("event"),
            host_query_telemetry=lambda *_args, **_kwargs: external.append("telemetry"),
        )

    queue = scan_queue_wait_alerts_handler_v3(plugin(queue_alert_host()), {})
    gpu = scan_low_gpu_utilization_handler_v3(plugin(gpu_host()), {})
    leaks = scan_allocation_leaks_handler_v3(plugin(terminal_host()), {})
    orphan_host, _repository_instance = _repository()
    orphans = scan_queue_orphans_handler_v3(plugin(orphan_host), {})

    assert queue == {"scanned_entries": 0, "alert_intents": 0, "skipped_entries": 0}
    assert gpu == {
        "scanned_allocations": 0,
        "events_published": 0,
        "recovery_events_published": 0,
        "skipped_allocations": 0,
    }
    assert leaks == {"scanned": 0, "orphaned": 0, "recovered": 0, "errors": 0}
    assert orphans == {
        "scanned": 0,
        "orphaned": 0,
        "cleaned": 0,
        "errors": 0,
        "dry_run": False,
    }
    assert external == []


@pytest.mark.parametrize(
    ("handler_name", "payload"),
    (
        ("scan_queue_wait_alerts_handler_v3", {"limit": True}),
        ("scan_low_gpu_utilization_handler_v3", {"min_samples": 0}),
        ("scan_allocation_leaks_handler_v3", {"unknown": True}),
        ("scan_queue_orphans_handler_v3", {"dry_run": 1}),
    ),
)
def test_v3_live_workers_reject_coercive_or_unknown_payloads(
    handler_name: str,
    payload: dict[str, object],
) -> None:
    """校验巡检 handler 拒绝对载荷做隐式类型转换与未知参数。"""
    import backend.scheduler.services.workers_live_v3 as workers

    host, _repository_instance = _repository()
    plugin = SimpleNamespace(ctx=host.context())
    with pytest.raises(ValueError):
        getattr(workers, handler_name)(plugin, payload)


def test_orphan_scan_reads_only_authoritative_state_not_runner_archive(monkeypatch):
    from backend import scheduler
    from backend.scheduler.services.workers_live_v3 import scan_queue_orphans_handler_v3
    host, repo = _repository()
    job_id = "00000000-0000-0000-0000-000000000211"
    repo.enqueue_queue_entry(job_id=job_id, priority=10)
    calls = []
    def core(name, **kwargs):
        assert name == "training.job.get"
        assert kwargs["include_dataset_refs"] is False
        calls.append(kwargs)
        return {"id": job_id, "state": "queued"}
    monkeypatch.setattr(scheduler, "call_training_core", core)
    plugin = SimpleNamespace(ctx=host.context(), publish_event=lambda *_: pytest.fail("unexpected recovery"))
    result = scan_queue_orphans_handler_v3(plugin, {"dry_run": True})
    assert result == {"scanned": 1, "orphaned": 0, "cleaned": 0, "errors": 0, "dry_run": True}
    assert len(calls) == 1 and repo.get_queue_entry_by_job(job_id).state == "waiting"
