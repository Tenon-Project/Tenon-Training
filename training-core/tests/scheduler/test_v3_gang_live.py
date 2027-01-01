from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from src.plugin_sdk.system.nodes import NodeDetail, NodeSummary

from test_v3_device_repository import _rendezvous_port_lease_host
from test_v3_queue_orphan_reconciliation import _device_snapshot, _repository
from test_v3_scheduler_delivery import _core_result, _receipt_payload


pytestmark = pytest.mark.unit


def _job(job_id: str) -> dict[str, object]:
    return {
        "id": job_id,
        "project_id": "00000000-0000-0000-0000-000000000202",
        "submitted_by_user_id": 42,
        "state": "queued",
        "version": 7,
        "runner_kind": "docker",
        "gpu_request_json": {"count": 1, "vendor": "nvidia", "min_memory_gb": 1},
        "node_constraint_json": {"node_uuids": ["node-a", "node-b"]},
        "compute_pool_limits": {"cpu_cores_limit": 4, "memory_gib_limit": 8, "cpu_model": "Example CPU"},
        "env_preset_version_spec": {"kind": "docker", "docker_image": "python:3.13"},
        "entrypoint": "train.py",
        "args": [],
        "env_vars": {},
        "secret_refs": [],
        "secret_bindings": [],
        "service_endpoints": [],
        "working_dir": "/workspace",
        "timeout_seconds": 3600,
        "max_runtime_seconds": 3600,
        "repro_bundle": {},
        "dataset_version_refs": [],
        "code_repo_ref": {},
    }


@pytest.mark.parametrize("scenario", ["ready", "interrupted", "unreachable"])
def test_v3_gang_live_dispatches_all_members_with_stable_rendezvous(monkeypatch, scenario) -> None:
    from backend.scheduler.services.gang_live_v3 import dispatch_waiting_gangs_v3
    import backend.scheduler.services.gang_live_v3 as gang_live

    base_host, repository = _repository()
    host = _rendezvous_port_lease_host(base_host)
    job_id = "00000000-0000-0000-0000-000000000201"
    repository.enqueue_queue_entry(job_id=job_id, priority=10)
    repository.save_gpu_device(_device_snapshot(node_uuid="node-a", accelerator_id="gpu-0"))
    repository.save_gpu_device(_device_snapshot(node_uuid="node-b", accelerator_id="gpu-0"))
    calls: list[tuple[str, str, dict[str, object]]] = []
    job_state = _job(job_id)
    launches = []
    dataset_ref_reads = []

    def call_plugin_api(plugin_id: str, api_name: str, payload: dict[str, object] | None = None, **kwargs):
        if api_name == "training.job.gang.network.record":
            assert kwargs["report"]["ready"] is (scenario != "unreachable")
            return None
        if api_name == "training.job.update_state":
            job_state["state"] = kwargs["new_state"]
            return None
        if api_name == "training.budget.settle":
            return None
        calls.append((plugin_id, api_name, payload))
        if api_name == "training.job.gang.members.ensure":
            return {"members": {member["dispatch_id"]: "member-token" for member in payload["members"]},
                    "network": "network-token", "network_previously_ready": bool(launches)}
        if plugin_id == "training-core":
            if api_name == "training.job.dispatch.ensure.v3":
                job_state.update(state="allocating", version=8)
            else:
                job_state.update(state="dispatching", version=9)
            return _core_result(
                payload,
                phase="prepared" if api_name.endswith("ensure.v3") else "committed",
            )
        return _receipt_payload(payload)

    def call_delegated(plugin_id, api_name, reference, purpose, payload):
        if api_name == "training.runner.gang.network.prepare":
            assert reference == "network-token"
            assert purpose == f'training-network:{payload["gang_id"]}'
            return {"ready": scenario != "unreachable"}
        assert reference == "member-token"
        assert purpose == f'training-dispatch:{payload["dispatch_id"]}'
        launches.append(payload["dispatch_id"])
        if scenario == "interrupted" and len(launches) == 2:
            raise TimeoutError("Runner 回执暂不可用")
        return call_plugin_api(plugin_id, api_name, payload)

    node_summaries = (
        NodeSummary(node_id="node-a", name="node-a", status="online", cpu_model="Example CPU", cpu_count=16, memory_bytes=64 * 1024**3, storage_total_bytes=100 * 1024**3, storage_free_bytes=70 * 1024**3),
        NodeSummary(node_id="node-b", name="node-b", status="online", cpu_model="Example CPU", cpu_count=16, memory_bytes=64 * 1024**3, storage_total_bytes=100 * 1024**3, storage_free_bytes=70 * 1024**3),
    )
    node_details = {
        "node-a": NodeDetail(
            node_id="node-a", name="node-a", status="online", hostname="node-a",
        ),
        "node-b": NodeDetail(
            node_id="node-b", name="node-b", status="online", hostname="node-b",
        ),
    }
    plugin = SimpleNamespace(
        ctx=host.context(),
        get_inventory_nodes=lambda: node_summaries,
        get_node=lambda node_uuid: node_details.get(node_uuid),
        host_resolve_runner=lambda kind: "training-runner-docker" if kind == "docker" else None,
        call_plugin_api=call_plugin_api,
        call_plugin_api_delegated=call_delegated,
        publish_event=lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        gang_live,
        "ensure_persisted_gang_rendezvous_secret",
        lambda *_args, **_kwargs: SimpleNamespace(
            material=SimpleNamespace(value="a" * 64),
        ),
    )
    if scenario == "unreachable":
        monkeypatch.setattr("backend.scheduler.services.terminal_events_v3._release_gang_rendezvous", lambda *_: None)

    def call_training_core(api_name: str, payload=None, **kwargs):
        if api_name == "training.job.get":
            dataset_ref_reads.append(kwargs.get("include_dataset_refs", True))
            return dict(job_state)
        if api_name == "training.job.dispatch.ensure.v3":
            job_state.update(state="allocating", version=8)
            return _core_result(payload, phase="prepared")
        if api_name == "training.job.dispatch.commit.v3":
            job_state.update(state="dispatching", version=9)
            return _core_result(payload, phase="committed")
        if api_name == "training.job.gang.members.ensure":
            return {
                "members": {
                    member["dispatch_id"]: "member-token"
                    for member in payload["members"]
                },
                "network": "network-token",
                "network_previously_ready": bool(launches),
            }
        if api_name == "training.job.gang.network.record":
            assert kwargs["report"]["ready"] is (scenario != "unreachable")
            return None
        if api_name == "training.job.update_state":
            job_state["state"] = kwargs["new_state"]
            return None
        if api_name == "training.budget.settle":
            return None
        raise AssertionError(api_name)

    def dispatch():
        # 分布式派发在失败路径会回调终态处理器，其 core 直调经包级缝；测试把
        # 该缝也指向同一 stub，保证 time/settle 等调用可观察且不触真实校验。
        from backend import scheduler as scheduler_package

        previous = scheduler_package.call_training_core
        scheduler_package.call_training_core = call_training_core
        try:
            return dispatch_waiting_gangs_v3(
                plugin, repository,
                call_training_core=call_training_core,
                now=datetime(2030, 1, 1, tzinfo=timezone.utc),
            )
        finally:
            scheduler_package.call_training_core = previous

    stats = dispatch()
    assert dataset_ref_reads[:2] == [False, True]
    if scenario == "unreachable":
        assert stats["dispatched"] == 0
        assert not launches
        assert not repository.list_active_gpu_allocations()
        assert repository.reserved_compute(job_id) == {}
        assert job_state["state"] == "failed"
        assert repository.get_queue_entry_by_job(job_id).state == "done"
        return
    if scenario == "interrupted":
        assert stats["errors"] == 1
        assert len(repository.list_active_gpu_allocations()) == 2
        assert repository.get_queue_entry_by_job(job_id).state == "allocating"
        before = tuple(item.id for item in repository.list_active_gpu_allocations())
        calls.clear()
        stats = dispatch()
        assert launches[:2] == launches[2:]
        assert tuple(item.id for item in repository.list_active_gpu_allocations()) == before

    assert stats == {
        "scanned": 1,
        "gangs": 1,
        "dispatched": 1,
        "no_capacity": 0,
        "no_runner": 0,
        "errors": 0,
        "last_error": "",
    }
    runner_calls = [payload for plugin_id, _api, payload in calls if plugin_id != "training-core"]
    assert len(runner_calls) == 2
    assert {item["allocation"]["assignments"][0]["rendezvous"]["node_rank"] for item in runner_calls} == {0, 1}
    assert {item["allocation"]["assignments"][0]["rendezvous"]["world_size"] for item in runner_calls} == {2}
    assert len({item["dispatch_id"] for item in runner_calls}) == 2
    entry = repository.get_queue_entry_by_job(job_id)
    assert entry is not None and entry.state == "dispatched" and entry.gang_id is not None
    assert {item["allocation"]["assignments"][0]["rendezvous"]["master_addr"] for item in runner_calls} == {
        f"sm-training-{entry.gang_id}-0",
    }
    assert repository.list_active_gpu_allocations() and len(repository.list_active_gpu_allocations()) == 2
    from backend.scheduler.compute_resources import ComputeResources
    assert repository.reserved_compute(job_id) == {node: ComputeResources(4, 8 * 1024**3, 20 * 1024**3) for node in ("node-a", "node-b")}


def test_gang_discovery_of_single_node_never_resolves_runner_dataset_refs():
    from backend.scheduler.services.gang_live_v3 import dispatch_waiting_gangs_v3
    host, repository = _repository()
    job_id = "00000000-0000-0000-0000-000000000211"
    repository.enqueue_queue_entry(job_id=job_id, priority=10)
    reads = []
    def core(api_name, payload=None, **kwargs):
        assert api_name == "training.job.get"
        assert kwargs["include_dataset_refs"] is False
        reads.append(kwargs)
        return {**_job(job_id), "node_constraint_json": {"compute": {"cpu_cores": 4}}}
    report = dispatch_waiting_gangs_v3(SimpleNamespace(ctx=host.context()), repository,
        call_training_core=core, now=datetime(2030, 1, 1, tzinfo=timezone.utc))
    assert report["scanned"] == 1 and report["gangs"] == 0 and report["dispatched"] == 0
    assert len(reads) == 1
    assert repository.get_queue_entry_by_job(job_id).state == "waiting"
    assert not repository.list_active_gpu_allocations()


def test_gang_archive_pending_never_claims_gpu_or_rendezvous():
    from backend.scheduler.services.gang_live_v3 import dispatch_waiting_gangs_v3
    host, repository = _repository()
    job_id = "00000000-0000-0000-0000-000000000212"
    repository.enqueue_queue_entry(job_id=job_id, priority=10)
    reads = []
    def core(api_name, payload=None, **kwargs):
        assert api_name == "training.job.get"
        reads.append(kwargs)
        return {**_job(job_id), "dataset_archive_pending": kwargs.get("include_dataset_refs", True)}
    report = dispatch_waiting_gangs_v3(SimpleNamespace(ctx=host.context()), repository,
        call_training_core=core, now=datetime(2030, 1, 1, tzinfo=timezone.utc))
    assert report["scanned"] == 1 and report["gangs"] == 0 and report["dispatched"] == 0
    assert [read.get("include_dataset_refs", True) for read in reads] == [False, True]
    assert reads[1]["require_ready_archives"] is True
    entry = repository.get_queue_entry_by_job(job_id)
    assert entry.state == "waiting" and entry.attempts == 0
    assert entry.last_error == "preparation:正在准备数据集归档"
    assert not repository.list_active_gpu_allocations()
    assert repository.reserved_compute(job_id) == {}
