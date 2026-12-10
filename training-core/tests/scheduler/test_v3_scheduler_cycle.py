from __future__ import annotations

from datetime import datetime, timezone

import pytest

from test_v3_scheduler_delivery import (
    _build_envelope,
    _core_result,
    _receipt_payload,
)
from test_v3_scheduler_tick import _authoritative_job, _runner, _waiting_dispatch_fixture


pytestmark = pytest.mark.unit


def _config():
    from backend.scheduler.services.scheduler_planning_v3 import SchedulerPlanningConfig

    return SchedulerPlanningConfig(
        aging=None,
        fair_share=None,
        dispatch_limit=10,
        waiting_scan_limit=10,
    )


def test_v3_scheduler_cycle_runs_full_delivery_order_and_acknowledges() -> None:
    from backend.scheduler.services.scheduler_cycle_v3 import run_single_entry_scheduler_cycle

    _host, repository, _candidate = _waiting_dispatch_fixture()
    calls: list[str] = []

    def deliver_core(api_name: str, payload: dict[str, object]) -> object:
        calls.append(api_name)
        return _core_result(
            payload,
            phase="prepared" if api_name.endswith("ensure.v3") else "committed",
        )

    def deliver_runner(
        _plugin_id: str,
        _api_name: str,
        delegation_reference: str,
        payload: dict[str, object],
    ):
        calls.append("runner")
        assert delegation_reference == "delegation-ref"
        return _receipt_payload(payload)

    result = run_single_entry_scheduler_cycle(
        repository,
        now=datetime(2030, 1, 1, tzinfo=timezone.utc),
        config=_config(),
        resolve_fair_share_job_identity=lambda _job_id: None,
        resolve_candidate_identity=lambda _job_id: None,
        resolve_job=lambda job_id: _authoritative_job(job_id),
        resolve_runner=lambda job: _runner(job.job_id),
        build_envelope=_build_envelope,
        deliver_core=deliver_core,
        deliver_runner=deliver_runner,
    )

    assert result.preparation.counts.prepared == 1
    assert result.delivery.counts.acknowledged == 1
    assert result.delivery.items[0].status == "acknowledged"
    assert calls == [
        "training.job.dispatch.ensure.v3",
        "runner",
        "training.job.dispatch.commit.v3",
    ]
    entry = repository.get_queue_entry_by_job(result.delivery.items[0].job_id)
    assert entry is not None and entry.state == "dispatched"


def test_v3_scheduler_cycle_empty_queue_has_no_external_effects() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.scheduler_cycle_v3 import run_single_entry_scheduler_cycle
    from test_v3_terminal_reconciliation import _host_with_allocation_relation

    repository = SchedulerDataRepository(_host_with_allocation_relation().context().data)
    calls: list[str] = []

    def forbidden(*_args, **_kwargs):
        calls.append("external")
        raise AssertionError("空队列不得调用外部 callback")

    result = run_single_entry_scheduler_cycle(
        repository,
        now=datetime(2030, 1, 1, tzinfo=timezone.utc),
        config=_config(),
        resolve_fair_share_job_identity=forbidden,
        resolve_candidate_identity=forbidden,
        resolve_job=forbidden,
        resolve_runner=forbidden,
        build_envelope=forbidden,
        deliver_core=forbidden,
        deliver_runner=forbidden,
    )

    assert result.preparation.counts.scanned == 0
    assert result.delivery.counts.total == 0
    assert calls == []
