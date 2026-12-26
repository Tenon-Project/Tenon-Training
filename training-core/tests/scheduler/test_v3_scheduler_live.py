from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from test_v3_scheduler_delivery import _core_result, _receipt_payload
from test_v3_scheduler_host_adapter import _job_payload
from test_v3_scheduler_tick import _waiting_dispatch_fixture


pytestmark = pytest.mark.unit


def test_v3_live_tick_runs_real_host_and_data_adapter_cycle() -> None:
    from backend.scheduler.services.scheduler_live_v3 import run_scheduler_tick_v3

    host, repository, _candidate = _waiting_dispatch_fixture()
    plugin_calls: list[tuple[str, str]] = []
    core_calls: list[str] = []

    def call_plugin_api(plugin_id: str, api_name: str, payload: dict[str, object]):
        plugin_calls.append((plugin_id, api_name))
        if plugin_id == "training-core":
            return _core_result(
                payload,
                phase="prepared" if api_name.endswith("ensure.v3") else "committed",
            )
        return _receipt_payload(payload)

    plugin = SimpleNamespace(
        ctx=host.context(),
        get_inventory_nodes=lambda: (
            SimpleNamespace(node_id="node-a", status="online"),
        ),
        host_resolve_runner=lambda kind: (
            "training-runner-docker" if kind == "docker" else None
        ),
        call_plugin_api=call_plugin_api,
        call_plugin_api_delegated=(
            lambda plugin_id, api_name, _reference, _purpose, payload:
            call_plugin_api(plugin_id, api_name, payload)
        ),
    )

    update_calls: list[dict[str, object]] = []

    def call_training_core(api_name: str, payload=None, **kwargs):
        if api_name == "training.job.get":
            return _job_payload()
        if api_name == "training.env.resolve":
            return {"kind": "docker", "spec_json": {"docker_image": "python:3.13"}}
        if api_name == "training.job.dispatch.ensure.v3":
            core_calls.append(api_name)
            return _core_result(payload, phase="prepared")
        if api_name == "training.job.dispatch.commit.v3":
            core_calls.append(api_name)
            return _core_result(payload, phase="committed")
        if api_name == "training.job.update_state":
            core_calls.append(api_name)
            update_calls.append(dict(kwargs))
            return {"id": kwargs["job_id"], "state": kwargs["new_state"]}
        raise AssertionError(api_name)

    stats = run_scheduler_tick_v3(
        plugin,
        {
            "scheduling_strategy": {
                "aging": {"enabled": False},
                "fair_share": {"enabled": False},
                "dispatch_limit": 10,
                "waiting_scan_limit": 10,
            },
        },
        now=datetime(2030, 1, 1, tzinfo=timezone.utc),
        call_training_core=call_training_core,
    )

    assert stats["scanned"] == stats["prepared"] == stats["dispatched"] == 1
    assert stats["no_capacity"] == stats["no_runner"] == 0
    # ensure / commit / running 推进走进程内直调（call_training_core），Runner 派发仍经宿主网关。
    assert plugin_calls == [
        ("training-runner-docker", "training.runner.dispatch.v3"),
    ]
    assert core_calls == [
        "training.job.dispatch.ensure.v3",
        "training.job.dispatch.commit.v3",
        "training.job.update_state",
    ]
    assert len(update_calls) == 1
    assert update_calls[0]["job_id"] == "job-a"
    assert update_calls[0]["new_state"] == "running"
    assert update_calls[0]["runner_kind"] == "docker"
    assert str(update_calls[0]["runner_exec_handle"]).startswith("dispatch-")
    entry = repository.get_queue_entry_by_job("job-a")
    assert entry is not None and entry.state == "dispatched"


def test_v3_live_tick_rejects_unknown_payload_before_host_or_data_access() -> None:
    from backend.scheduler.services.scheduler_live_v3 import run_scheduler_tick_v3

    with pytest.raises(ValueError, match="未知字段"):
        run_scheduler_tick_v3(object(), {"unexpected": True})


@pytest.mark.parametrize(
    "strategy",
    (
        {"aging": {"enabled": 1}},
        {"fair_share": {"weight": True}},
        {"dispatch_limit": True},
        {"waiting_scan_limit": 151},
    ),
)
def test_v3_live_tick_rejects_coercive_configuration(strategy: dict[str, object]) -> None:
    from backend.scheduler.services.scheduler_live_v3 import run_scheduler_tick_v3

    with pytest.raises((TypeError, ValueError)):
        run_scheduler_tick_v3(object(), {"scheduling_strategy": strategy})


def test_promote_dispatched_job_running_uses_attempt_started_at() -> None:
    from backend.scheduler.services.scheduler_live_v3 import promote_dispatched_job_running

    attempt_started = datetime(2030, 1, 1, 0, 5, 0, tzinfo=timezone.utc)
    record = SimpleNamespace(
        fields={
            "job_id": "job-a",
            "runner_exec_handle": "dispatch-" + "a" * 64,
            "started_at": attempt_started,
        },
    )
    repo = SimpleNamespace(list=lambda _query: SimpleNamespace(records=[record]))
    plugin = SimpleNamespace(
        ctx=SimpleNamespace(data=SimpleNamespace(repository=lambda _name: repo)),
    )
    calls: list[tuple[str, dict[str, object]]] = []

    ok = promote_dispatched_job_running(
        plugin,
        lambda api_name, payload: calls.append((api_name, dict(payload))),
        job_id="job-a",
        exec_handle_id="dispatch-" + "a" * 64,
        runner_kind="venv",
    )

    assert ok is True
    assert calls == [
        (
            "training.job.update_state",
            {
                "actor_context": {
                    "user_id": 0,
                    "service_caller_plugin_id": "training-scheduler",
                },
                "job_id": "job-a",
                "new_state": "running",
                "runner_exec_handle": "dispatch-" + "a" * 64,
                "runner_kind": "venv",
                "started_at_ts": int(attempt_started.timestamp()),
            },
        )
    ]


def test_promote_dispatched_job_running_swallows_update_error() -> None:
    from backend.scheduler.services.scheduler_live_v3 import promote_dispatched_job_running

    repo = SimpleNamespace(list=lambda _query: SimpleNamespace(records=[]))
    plugin = SimpleNamespace(
        ctx=SimpleNamespace(data=SimpleNamespace(repository=lambda _name: repo)),
    )

    def _boom(_api_name, _payload):
        raise RuntimeError("already terminal")

    ok = promote_dispatched_job_running(
        plugin,
        _boom,
        job_id="job-a",
        exec_handle_id="dispatch-" + "a" * 64,
        runner_kind="docker",
    )

    assert ok is False


def test_promote_dispatched_job_running_skips_already_running_job(monkeypatch) -> None:
    from backend.repositories import job_queries
    from backend.scheduler.services.scheduler_live_v3 import promote_dispatched_job_running

    monkeypatch.setattr(
        job_queries.JobQueryRepository,
        "get",
        lambda self, job_id: SimpleNamespace(id=job_id, state="running"),
    )
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=SimpleNamespace(repository=lambda _n: None)))
    calls: list[tuple[str, dict[str, object]]] = []

    ok = promote_dispatched_job_running(
        plugin,
        lambda api_name, payload: calls.append((api_name, dict(payload))),
        job_id="job-a",
        exec_handle_id="dispatch-" + "a" * 64,
        runner_kind="docker",
    )

    assert ok is True
    assert calls == []


