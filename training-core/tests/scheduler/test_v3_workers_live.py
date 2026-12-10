from __future__ import annotations

from types import SimpleNamespace

import pytest

from test_v3_gpu_alerts import _host as gpu_host
from test_v3_queue_alerts import _host as queue_alert_host
from test_v3_queue_orphan_reconciliation import _repository
from test_v3_terminal_reconciliation import _host as terminal_host


pytestmark = pytest.mark.unit


def test_v3_live_workers_skip_external_ports_for_empty_declared_data() -> None:
    from backend.scheduler.services.workers_live_v3 import (
        scan_allocation_leaks_handler_v3,
        scan_low_gpu_utilization_handler_v3,
        scan_queue_orphans_handler_v3,
        scan_queue_wait_alerts_handler_v3,
    )

    external: list[str] = []
    def plugin(host):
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
    import backend.scheduler.services.workers_live_v3 as workers

    host, _repository_instance = _repository()
    plugin = SimpleNamespace(ctx=host.context())
    with pytest.raises(ValueError):
        getattr(workers, handler_name)(plugin, payload)
