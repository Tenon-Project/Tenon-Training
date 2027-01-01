from __future__ import annotations

from types import SimpleNamespace

import pytest

from test_v3_scheduler_tick import _waiting_dispatch_fixture


pytestmark = pytest.mark.unit


def _job_payload() -> dict[str, object]:
    return {
        "id": "job-a",
        "project_id": "project-a",
        "submitted_by_user_id": 42,
        "state": "queued",
        "version": 7,
        "runner_kind": "docker",
        "gpu_request_json": {
            "count": 1,
            "vendor": "nvidia",
            "min_memory_gb": 80,
            "mig_profile": "",
        },
        "node_constraint_json": {"node_uuids": []},
        "compute_pool_limits": {"cpu_cores_limit": None, "memory_gib_limit": None, "cpu_model": ""},
        "env_preset_version_id": "env-a",
        "entrypoint": "train.py",
        "args": ["--epochs", "1"],
        "env_vars": {"MODE": "test"},
        "secret_refs": [],
        "secret_bindings": [],
        "service_endpoints": [],
        "working_dir": "/workspace",
        "timeout_seconds": 60,
        "max_runtime_seconds": 45,
        "repro_bundle": {},
        "dataset_version_refs": [],
        "code_repo_ref": {},
    }


@pytest.mark.parametrize("compute", [None, {"cpu_cores": 4, "memory_gib": 8, "cpu_model": "Example CPU"}, {"cpu_model": "Example CPU"}, {"cpu_architecture": "amd64"}, {"cpu_architecture": "x86_64", "cpu_model": "Example CPU"}, {"cpu_model": "x86_64"}])
def test_v3_host_adapter_resolves_authoritative_job_runner_and_envelope(compute) -> None:
    from backend.scheduler.services.scheduler_host_adapter_v3 import SchedulerHostAdapterV3
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    _host, repository, candidate = _waiting_dispatch_fixture()
    plugin = SimpleNamespace(
        get_inventory_nodes=lambda: (
            SimpleNamespace(
                node_id="node-a", status="online", cpu_model="Example CPU", architecture="x86_64",
                cpu_count=16, memory_bytes=64 * 1024**3, storage_total_bytes=100 * 1024**3, storage_free_bytes=70 * 1024**3,
            ),
        ),
        host_resolve_runner=lambda kind: (
            "training-runner-docker" if kind == "docker" else None
        ),
        call_plugin_api=lambda *_args, **_kwargs: None,
    )
    core_calls: list[str] = []

    def call_training_core(api_name: str, **_kwargs):
        core_calls.append(api_name)
        if api_name == "training.job.get":
            payload = _job_payload()
            if compute:
                payload["node_constraint_json"]["compute"] = compute
            return payload
        if api_name == "training.env.resolve":
            return {"kind": "docker", "spec_json": {"docker_image": "python:3.13", "cpu_limit_cores": 1.5, "memory_limit_bytes": 3 * 1024**3}}
        raise AssertionError(api_name)

    adapter = SchedulerHostAdapterV3(
        plugin,
        repository,
        call_training_core=call_training_core,
    )

    job = adapter.resolve_job("job-a")
    assert job is not None
    assert job.online_node_uuids == ("node-a",)
    assert job.min_gpu_memory_bytes == 80 * 1024**3
    runner = adapter.resolve_runner(job)
    assert runner is not None and runner.runner_plugin_id == "training-runner-docker"
    outcome = prepare_single_entry_dispatch(
        repository,
        candidate=candidate,
        resolve_job=adapter.resolve_job,
        resolve_runner=adapter.resolve_runner,
    )
    assert outcome.intent is not None
    envelope = adapter.build_envelope(outcome.intent)
    payload = envelope.to_event_payload()
    assert payload["job_spec"]["timeout_seconds"] == 45
    from dataclasses import replace
    with pytest.raises(ValueError, match="GPU 分配数"):
        adapter.build_envelope(replace(outcome.intent, allocations=()))

    assert payload["job_id"] == "job-a"
    assert payload["job_spec"]["env_preset_version_spec"]["kind"] == "docker"
    limits = payload["job_spec"]["env_preset_version_spec"]
    if compute and "cpu_cores" in compute:
        assert limits["cpu_limit_cores"] == 4
        assert limits["memory_limit_bytes"] == 8 * 1024**3
    else:
        assert limits["cpu_limit_cores"] == 1.5
        assert limits["memory_limit_bytes"] == 3 * 1024**3
    assert payload["allocation"]["assignments"] == [{
        "node_uuid": "node-a",
        "gpu_indices": [0],
        "rendezvous": None,
    }]
    assert payload["actor_context"]["user_id"] == 42
    assert core_calls.count("training.job.get") == 1
    assert core_calls.count("training.env.resolve") >= 1



@pytest.mark.parametrize("device_only", [False, True])
def test_v3_host_adapter_limits_online_nodes_to_project_resource_pool(monkeypatch, device_only) -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.scheduler_host_adapter_v3 import SchedulerHostAdapterV3

    _host, repository, _candidate = _waiting_dispatch_fixture()
    monkeypatch.setattr(
        SchedulerDataRepository,
        "get_resource_pool_by_slug",
        lambda self, slug: SimpleNamespace(id="pool-a", slug=slug, enabled=True),
    )
    monkeypatch.setattr(
        SchedulerDataRepository,
        "list_resource_pool_nodes",
        lambda self, pool_id: () if device_only else (("node-a", ""),),
    )
    payload = _job_payload()
    monkeypatch.setattr(
        SchedulerDataRepository, "list_resource_pool_devices",
        lambda self, pool_id: (("node-a", "gpu-1", ""),) if device_only else (),
    )
    payload["default_resource_pool_slug"] = "project-pool"
    plugin = SimpleNamespace(
        get_inventory_nodes=lambda: (
            SimpleNamespace(node_id="node-a", status="online", cpu_model="Example CPU", cpu_count=16, memory_bytes=64 * 1024**3, storage_total_bytes=100 * 1024**3, storage_free_bytes=70 * 1024**3),
            SimpleNamespace(node_id="node-outside", status="online", cpu_model="Example CPU", cpu_count=16, memory_bytes=64 * 1024**3, storage_total_bytes=100 * 1024**3, storage_free_bytes=70 * 1024**3),
        ),
        host_resolve_runner=lambda _kind: "training-runner-docker",
    )

    def call_training_core(api_name: str, **_kwargs):
        if api_name == "training.job.get":
            return dict(payload)
        if api_name == "training.env.resolve":
            return {"kind": "docker", "spec_json": {"docker_image": "python:3.13"}}
        raise AssertionError(api_name)

    job = SchedulerHostAdapterV3(
        plugin,
        repository,
        call_training_core=call_training_core,
    ).resolve_job("job-a")

    assert job is not None
    assert job.online_node_uuids == ("node-a",)
    scope = job.allocation_request().scope
    assert scope.allows("node-a", "gpu-1")
    assert scope.allows("node-a", "gpu-0") is not device_only


def test_v3_host_adapter_unions_only_bound_enabled_device_pools(monkeypatch) -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.scheduler_host_adapter_v3 import SchedulerHostAdapterV3

    _host, repository, _candidate = _waiting_dispatch_fixture()
    monkeypatch.setattr(
        SchedulerDataRepository, "get_resource_pool_by_slug",
        lambda self, slug: SimpleNamespace(id=slug, slug=slug, enabled=slug != "retired"),
    )
    monkeypatch.setattr(SchedulerDataRepository, "list_resource_pool_nodes", lambda self, pool_id: ())
    monkeypatch.setattr(
        SchedulerDataRepository, "list_resource_pool_devices",
        lambda self, pool_id: {
            "p4": (("node-a", "gpu-0", ""),),
            "v100": (("node-a", "gpu-1", ""),),
            "retired": (("node-z", "gpu-9", ""),),
        }[pool_id],
    )
    payload = _job_payload()
    payload["default_resource_pool_slug"] = "v100"
    payload["default_resource_pool_slugs"] = ["v100", "retired", "p4"]
    adapter = SchedulerHostAdapterV3(
        SimpleNamespace(get_inventory_nodes=lambda: (
            SimpleNamespace(node_id="node-a", status="online", cpu_model="Example CPU", cpu_count=16, memory_bytes=64 * 1024**3, storage_total_bytes=100 * 1024**3, storage_free_bytes=70 * 1024**3),
            SimpleNamespace(node_id="node-z", status="online", cpu_model="Example CPU", cpu_count=16, memory_bytes=64 * 1024**3, storage_total_bytes=100 * 1024**3, storage_free_bytes=70 * 1024**3),
        )),
        repository,
        call_training_core=lambda api_name, **_kwargs: (
            dict(payload) if api_name == "training.job.get"
            else {"kind": "docker", "spec_json": {"docker_image": "python:3.13"}}
        ),
    )
    job = adapter.resolve_job("job-a")
    assert job is not None and job.online_node_uuids == ("node-a",)
    scope = job.allocation_request().scope
    assert scope.allows("node-a", "gpu-0")
    assert scope.allows("node-a", "gpu-1")
    assert not scope.allows("node-a", "gpu-2")
    assert not scope.allows("node-z", "gpu-9")


def test_v3_host_adapter_waits_when_project_resource_pool_has_no_online_node(monkeypatch) -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.scheduler_host_adapter_v3 import SchedulerHostAdapterV3
    from backend.scheduler.services.scheduler_preparation_v3 import JobNotDispatchableError

    _host, repository, _candidate = _waiting_dispatch_fixture()
    monkeypatch.setattr(
        SchedulerDataRepository,
        "get_resource_pool_by_slug",
        lambda self, slug: SimpleNamespace(id="pool-a", slug=slug, enabled=True),
    )
    monkeypatch.setattr(
        SchedulerDataRepository,
        "list_resource_pool_nodes",
        lambda self, pool_id: (("node-offline", ""),),
    )
    monkeypatch.setattr(SchedulerDataRepository, "list_resource_pool_devices", lambda self, pool_id: ())
    payload = _job_payload()
    payload["default_resource_pool_slug"] = "project-pool"
    adapter = SchedulerHostAdapterV3(
        SimpleNamespace(
            get_inventory_nodes=lambda: (
                SimpleNamespace(node_id="node-a", status="online", cpu_model="Example CPU", cpu_count=16, memory_bytes=64 * 1024**3, storage_total_bytes=100 * 1024**3, storage_free_bytes=70 * 1024**3),
            ),
        ),
        repository,
        call_training_core=lambda api_name, **_kwargs: (
            dict(payload)
            if api_name == "training.job.get"
            else {"kind": "docker", "spec_json": {"docker_image": "python:3.13"}}
        ),
    )

    with pytest.raises(JobNotDispatchableError, match="没有在线节点"):
        adapter.resolve_job("job-a")


def test_v3_host_adapter_rejects_blank_gpu_vendor() -> None:
    from backend.scheduler.services.scheduler_host_adapter_v3 import SchedulerHostAdapterV3

    _host, repository, _candidate = _waiting_dispatch_fixture()
    payload = _job_payload()
    payload["gpu_request_json"]["vendor"] = ""
    plugin = SimpleNamespace(
        get_inventory_nodes=lambda: (SimpleNamespace(node_id="node-a", status="online", cpu_model="Example CPU", cpu_count=16, memory_bytes=64 * 1024**3, storage_total_bytes=100 * 1024**3, storage_free_bytes=70 * 1024**3),),
        host_resolve_runner=lambda _kind: "training-runner-docker",
    )
    adapter = SchedulerHostAdapterV3(
        plugin,
        repository,
        call_training_core=lambda api_name, **_kwargs: (
            payload if api_name == "training.job.get"
            else {"kind": "docker", "spec_json": {"docker_image": "python:3.13"}}
        ),
    )

    with pytest.raises(ValueError, match="gpu vendor"):
        adapter.resolve_job("job-a")


@pytest.mark.parametrize("mode", ["snapshot", "pending"])
def test_v3_host_adapter_resolves_uuid_gpu_without_historical_telemetry(monkeypatch, mode) -> None:
    import backend.scheduler as backend
    from backend.scheduler.services.scheduler_host_adapter_v3 import SchedulerHostAdapterV3
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    _host, repository, candidate = _waiting_dispatch_fixture()
    legacy = repository.list_online_gpu_devices(node_uuid="node-a", limit=10)[0]
    repository.set_gpu_device_state(legacy.id, state="drain")
    repository.save_gpu_device({
        "node_uuid": "node-a",
        "accelerator_id": "GPU-8fa1da64-201d-62cb-2dc5-cd1d5ceca4e8",
        "vendor": "nvidia",
        "model": "H100",
        "accelerator_backend": "cuda",
        "architecture": "",
        "generation": "",
        "sdk_family": "cuda",
        "sdk_version": "",
        "compute_capability": "",
        "total_memory_bytes": 80 * 1024**3,
        "mig_enabled": False,
        "mig_parent_id": None,
        "mig_profile": None,
        "state": "online",
    })
    collects=[]
    def collect(**kwargs):
        collects.append(kwargs)
        return SimpleNamespace(node_id=kwargs["node_id"],request_id="probe")
    plugin = SimpleNamespace(
        get_inventory_nodes=lambda: (SimpleNamespace(node_id="node-a", status="online", cpu_model="Example CPU", cpu_count=16, memory_bytes=64 * 1024**3, storage_total_bytes=100 * 1024**3, storage_free_bytes=70 * 1024**3),),
        host_resolve_runner=lambda _kind: "training-runner-docker",
        ctx=SimpleNamespace(nodes=SimpleNamespace(get_inventory_gpu_indices=lambda **kwargs: SimpleNamespace(
            node_id=kwargs["node_id"], devices=() if mode=="pending" else (SimpleNamespace(
                accelerator_id="GPU-8fa1da64-201d-62cb-2dc5-cd1d5ceca4e8", index=3),)
        ),collect_inventory_gpu_indices=collect)),
    )
    monkeypatch.setattr(
        backend,
        "_query_node_accelerator_telemetry",
        lambda *_: pytest.fail("whole NVIDIA GPU dispatch must not query historical telemetry"),
    )

    def call_training_core(api_name: str, **_kwargs):
        if api_name == "training.job.get":
            return _job_payload()
        if api_name == "training.env.resolve":
            return {"kind": "docker", "spec_json": {"docker_image": "python:3.13"}}
        raise AssertionError(api_name)

    adapter = SchedulerHostAdapterV3(plugin, repository, call_training_core=call_training_core)
    job = adapter.resolve_job("job-a")
    outcome = prepare_single_entry_dispatch(
        repository,
        candidate=candidate,
        resolve_job=lambda _job_id: job,
        resolve_runner=adapter.resolve_runner,
        verify_gpu_selection=adapter.verify_gpu_selection,
    )
    if mode=="pending":
        assert outcome.intent is None and outcome.status=="retryable" and outcome.reservation_retained is False
        entry=repository.get_queue_entry_by_job("job-a")
        assert entry.state=="waiting" and "可信 GPU 索引采集" in entry.last_error
        assert collects==[{"node_id":"node-a"}]
        return
    assert not collects

    envelope = adapter.build_envelope(outcome.intent)

    assert envelope.to_event_payload()["allocation"]["assignments"][0]["gpu_indices"] == [3]


@pytest.mark.parametrize("mode", ["ok", "missing", "duplicate_index", "duplicate_uuid", "invalid", "wrong_node", "non_nvidia", "mig"])
def test_v3_host_adapter_gpu_snapshot_when_telemetry_missing(monkeypatch, mode):
    import backend.scheduler as backend
    from backend.scheduler.services.scheduler_host_adapter_v3 import SchedulerHostAdapterV3
    from backend.scheduler.services.scheduler_tick_v3 import GpuIndexPendingError

    gpu = "GPU-8fa1da64-201d-62cb-2dc5-cd1d5ceca4e8"
    other = "GPU-42ca1d1b-a063-f498-b334-3ed8b138d4ce"
    _host, repository, _candidate = _waiting_dispatch_fixture()
    monkeypatch.setattr(backend, "_query_node_accelerator_telemetry", lambda *_: ())
    calls = []
    def read(**kwargs):
        assert kwargs["node_id"] == "node-a"
        calls.append(kwargs)
        devices = [SimpleNamespace(accelerator_id=gpu, index=3)]
        if mode == "missing":
            devices = [SimpleNamespace(accelerator_id=other, index=0)]
        elif mode == "duplicate_index":
            devices.append(SimpleNamespace(accelerator_id=other, index=3))
        elif mode == "duplicate_uuid":
            devices.append(SimpleNamespace(accelerator_id=gpu, index=0))
        elif mode == "invalid":
            devices = [SimpleNamespace(accelerator_id=gpu, index=-1)]
        return SimpleNamespace(node_id="node-b" if mode == "wrong_node" else "node-a", devices=tuple(devices))
    plugin = SimpleNamespace(ctx=SimpleNamespace(nodes=SimpleNamespace(
        get_inventory_gpu_indices=read,
        collect_inventory_gpu_indices=lambda **kwargs:SimpleNamespace(node_id=kwargs["node_id"],request_id="probe"),
    )))
    adapter = SchedulerHostAdapterV3(plugin, repository, call_training_core=lambda *_: None)
    kwargs = {"vendor": "AMD" if mode == "non_nvidia" else "NVIDIA", "mig_slice": mode == "mig"}
    if mode == "ok":
        assert adapter._physical_gpu_index("node-a", gpu, **kwargs) == 3
        assert adapter._physical_gpu_index("node-a", gpu, **kwargs) == 3
    elif mode=="missing":
        with pytest.raises(GpuIndexPendingError, match="可信 GPU 索引采集"):
            adapter._physical_gpu_index("node-a", gpu, **kwargs)
    else:
        with pytest.raises(ValueError, match="物理 GPU index|快照"):
            adapter._physical_gpu_index("node-a", gpu, **kwargs)
    assert len(calls) == (0 if mode in {"non_nvidia", "mig"} else 1)


def test_v3_host_adapter_normalizes_declared_empty_working_dir_to_runner_root() -> None:
    from backend.scheduler.services.scheduler_host_adapter_v3 import SchedulerHostAdapterV3
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    _host, repository, candidate = _waiting_dispatch_fixture()
    plugin = SimpleNamespace(
        get_inventory_nodes=lambda: (SimpleNamespace(node_id="node-a", status="online", cpu_model="Example CPU", cpu_count=16, memory_bytes=64 * 1024**3, storage_total_bytes=100 * 1024**3, storage_free_bytes=70 * 1024**3),),
        host_resolve_runner=lambda _kind: "training-runner-docker",
    )
    payload = _job_payload()
    payload["working_dir"] = ""

    def call_training_core(api_name: str, **_kwargs):
        if api_name == "training.job.get":
            return dict(payload)
        if api_name == "training.env.resolve":
            return {"kind": "docker", "spec_json": {"docker_image": "python:3.13"}}
        raise AssertionError(api_name)

    adapter = SchedulerHostAdapterV3(plugin, repository, call_training_core=call_training_core)
    job = adapter.resolve_job("job-a")
    outcome = prepare_single_entry_dispatch(
        repository,
        candidate=candidate,
        resolve_job=lambda _job_id: job,
        resolve_runner=adapter.resolve_runner,
    )

    envelope = adapter.build_envelope(outcome.intent)

    assert envelope.to_event_payload()["job_spec"]["working_dir"] == "/"


def test_v3_host_adapter_rebuilds_core_allocating_state_for_exact_dispatch_replay() -> None:
    from backend.scheduler.services.scheduler_host_adapter_v3 import SchedulerHostAdapterV3

    _host, repository, _candidate = _waiting_dispatch_fixture()
    plugin = SimpleNamespace(
        ctx=_host.context(),
        get_inventory_nodes=lambda: (
            SimpleNamespace(node_id="node-a", status="online", cpu_model="Example CPU", cpu_count=16, memory_bytes=64 * 1024**3, storage_total_bytes=100 * 1024**3, storage_free_bytes=70 * 1024**3),
        ),
        host_resolve_runner=lambda _kind: "training-runner-docker",
    )
    payload = _job_payload()
    payload["state"] = "allocating"
    payload["version"] = 8

    def call_training_core(api_name: str, **_kwargs):
        if api_name == "training.job.get":
            return dict(payload)
        if api_name == "training.env.resolve":
            return {"kind": "docker", "spec_json": {"docker_image": "python:3.13"}}
        raise AssertionError(api_name)

    job = SchedulerHostAdapterV3(
        plugin,
        repository,
        call_training_core=call_training_core,
    ).resolve_job("job-a")

    assert job is not None
    assert job.state == "queued"
    assert job.job_version == 7


def test_v3_host_adapter_rejects_untrusted_job_shape_before_local_write() -> None:
    from backend.scheduler.services.scheduler_host_adapter_v3 import SchedulerHostAdapterV3

    host, repository, _candidate = _waiting_dispatch_fixture()
    plugin = SimpleNamespace(
        get_nodes=lambda online_only=False: (
            SimpleNamespace(uuid="node-a", online=True),
        ),
        host_resolve_runner=lambda _kind: "training-runner-docker",
    )
    payload = _job_payload()
    payload["version"] = True
    adapter = SchedulerHostAdapterV3(
        plugin,
        repository,
        call_training_core=lambda _api_name, **_kwargs: dict(payload),
    )
    host.gateway.calls.clear()

    with pytest.raises(ValueError, match="job version"):
        adapter.resolve_job("job-a")

    assert not [
        name
        for name, _args, _kwargs in host.gateway.calls
        if name in {"data:QueueEntry:update", "data:GpuAllocation:create"}
    ]


def test_v3_host_adapter_defers_multi_node_jobs_to_gang_coordinator() -> None:
    from backend.scheduler.services.scheduler_host_adapter_v3 import SchedulerHostAdapterV3
    from backend.scheduler.services.scheduler_tick_v3 import RetryableDispatchResolutionError

    _host, repository, _candidate = _waiting_dispatch_fixture()
    payload = _job_payload()
    payload["node_constraint_json"] = {"node_uuids": ["node-a", "node-b"]}
    adapter = SchedulerHostAdapterV3(
        SimpleNamespace(get_nodes=lambda online_only=False: ()),
        repository,
        call_training_core=lambda _api_name, **_kwargs: dict(payload),
    )

    with pytest.raises(RetryableDispatchResolutionError, match="gang"):
        adapter.resolve_job("job-a")


def test_v3_host_adapter_preserves_venv_insecure_fallback_authorization() -> None:
    """应用 CPU 限额时不得覆盖预设层的弱隔离回退授权。

    回归背景：venv 分支在覆写 isolation 时硬编码 allow_insecure_fallback=False，
    即使预设已保存 allow_insecure_fallback=true 与审批凭据，节点也只能拒绝启动
    （缺少 systemd-run 时无 setpriv 降级路径），任务永久停在 allocating。
    """
    from backend.scheduler.services.scheduler_host_adapter_v3 import SchedulerHostAdapterV3
    from backend.scheduler.services.scheduler_tick_v3 import prepare_single_entry_dispatch

    _host, repository, candidate = _waiting_dispatch_fixture()
    payload = _job_payload()
    payload["runner_kind"] = "venv"
    payload["node_constraint_json"] = {
        "node_uuids": [],
        "compute": {"cpu_cores": 2, "memory_gib": 4},
    }
    isolation = {
        "allow_insecure_fallback": True,
        "fallback_approval_id": "env-preset:7:project-a",
        "fallback_approved_by_user_id": 7,
    }
    plugin = SimpleNamespace(
        get_inventory_nodes=lambda: (
            SimpleNamespace(
                node_id="node-a", status="online", cpu_model="Example CPU",
                cpu_count=16, memory_bytes=64 * 1024**3, storage_total_bytes=100 * 1024**3, storage_free_bytes=70 * 1024**3,
            ),
        ),
        host_resolve_runner=lambda kind: (
            "training-runner-venv" if kind == "venv" else None
        ),
        call_plugin_api=lambda *_args, **_kwargs: None,
    )

    def call_training_core(api_name: str, **_kwargs):
        if api_name == "training.job.get":
            return dict(payload)
        if api_name == "training.env.resolve":
            return {"kind": "venv", "spec_json": {"python_version": "3.11", "isolation": dict(isolation)}}
        raise AssertionError(api_name)

    adapter = SchedulerHostAdapterV3(plugin, repository, call_training_core=call_training_core)
    job = adapter.resolve_job("job-a")
    assert job is not None
    runner = adapter.resolve_runner(job)
    assert runner is not None
    outcome = prepare_single_entry_dispatch(
        repository,
        candidate=candidate,
        resolve_job=adapter.resolve_job,
        resolve_runner=adapter.resolve_runner,
    )
    assert outcome.intent is not None

    spec = adapter.build_envelope(outcome.intent).to_event_payload()["job_spec"]["env_preset_version_spec"]
    isolation_out = spec["isolation"]
    assert isolation_out["mode"] == "restricted"
    assert isolation_out["cpu_limit_percent"] == 200
    assert isolation_out["memory_limit_mb"] == 4096
    assert isolation_out["allow_insecure_fallback"] is True
    assert isolation_out["fallback_approval_id"] == "env-preset:7:project-a"
    assert isolation_out["fallback_approved_by_user_id"] == 7


@pytest.mark.parametrize("compute", [{"cpu_cores": 1, "memory_gib": 1, "cpu_model": "Absent CPU"}, {"cpu_model": "Absent CPU"}, {"cpu_architecture": "aarch64"}, {"cpu_architecture": "aarch64", "cpu_model": "x86_64"}])
def test_v3_host_adapter_waits_when_compute_filter_leaves_no_pinnable_node(compute) -> None:
    """compute 型号/约束过滤后为空必须是可恢复等待，而不是 TypeError。

    回归背景：``_placement`` 曾把过滤后的空 tuple 直接交给
    ``AuthoritativeSingleNodeJob``，其 ``__post_init__`` 抛
    ``TypeError: 在线节点 必须是非空 tuple``；该异常被派发准备按通用失败
    累计 attempts，耗尽后任务停在 allocating 且不再进入候选、也不记日志。
    """
    from backend.scheduler.services.scheduler_host_adapter_v3 import SchedulerHostAdapterV3
    from backend.scheduler.services.scheduler_preparation_v3 import JobNotDispatchableError

    _host, repository, _candidate = _waiting_dispatch_fixture()
    payload = _job_payload()
    payload["node_constraint_json"] = {
        "node_uuids": [],
        "compute": compute,
    }
    adapter = SchedulerHostAdapterV3(
        SimpleNamespace(
            get_inventory_nodes=lambda: (
                SimpleNamespace(
                    node_id="node-a", status="online", cpu_model="Example CPU", architecture="x86_64",
                    cpu_count=16, memory_bytes=64 * 1024**3, storage_total_bytes=100 * 1024**3, storage_free_bytes=70 * 1024**3,
                ),
            ),
        ),
        repository,
        call_training_core=lambda api_name, **_kwargs: (
            dict(payload)
            if api_name == "training.job.get"
            else {"kind": "docker", "spec_json": {"docker_image": "python:3.13"}}
        ),
    )

    with pytest.raises(JobNotDispatchableError, match="在线节点|CPU 架构约束互相冲突"):
        adapter.resolve_job("job-a")


def test_v3_host_adapter_waits_when_no_node_is_online() -> None:
    """零在线节点同样是可恢复等待，不得降级为 dataclass 的 TypeError。

    刻意不声明 ``compute``：一旦带上 compute 就会走「compute 过滤为空」那条
    分支，本用例将无法证明「无 compute + 零在线节点」这条路径也做了守卫。
    """
    from backend.scheduler.services.scheduler_host_adapter_v3 import SchedulerHostAdapterV3
    from backend.scheduler.services.scheduler_preparation_v3 import JobNotDispatchableError

    _host, repository, _candidate = _waiting_dispatch_fixture()
    payload = _job_payload()
    payload["node_constraint_json"] = {"node_uuids": []}
    adapter = SchedulerHostAdapterV3(
        SimpleNamespace(get_inventory_nodes=lambda: ()),
        repository,
        call_training_core=lambda api_name, **_kwargs: (
            dict(payload)
            if api_name == "training.job.get"
            else {"kind": "docker", "spec_json": {"docker_image": "python:3.13"}}
        ),
    )

    with pytest.raises(JobNotDispatchableError, match="在线节点"):
        adapter.resolve_job("job-a")


def test_v3_host_adapter_waits_when_constrained_node_is_offline() -> None:
    """任务钉在离线节点上属于等待节点上线，不是不可重试的数据非法。

    回归背景：``AuthoritativeSingleNodeJob.__post_init__`` 对「约束节点不在在线
    集合」抛裸 ValueError，被派发准备的通用 except 累计 attempts（每 tick 一次），
    用户只看到「重试中（第 N 次）」却没有可读的失败原因。
    """
    from backend.scheduler.services.scheduler_host_adapter_v3 import SchedulerHostAdapterV3
    from backend.scheduler.services.scheduler_preparation_v3 import JobNotDispatchableError

    _host, repository, _candidate = _waiting_dispatch_fixture()
    payload = _job_payload()
    payload["node_constraint_json"] = {"node_uuids": ["node-offline"]}
    adapter = SchedulerHostAdapterV3(
        SimpleNamespace(
            get_inventory_nodes=lambda: (
                SimpleNamespace(node_id="node-a", status="online", cpu_model="Example CPU", cpu_count=16, memory_bytes=64 * 1024**3, storage_total_bytes=100 * 1024**3, storage_free_bytes=70 * 1024**3),
            ),
        ),
        repository,
        call_training_core=lambda api_name, **_kwargs: (
            dict(payload)
            if api_name == "training.job.get"
            else {"kind": "docker", "spec_json": {"docker_image": "python:3.13"}}
        ),
    )

    with pytest.raises(JobNotDispatchableError, match="node-offline"):
        adapter.resolve_job("job-a")


@pytest.mark.parametrize("storage,expected", [({}, 20), ({"storage_gib": 27}, 27), ({"compute": {"storage_gb": 8}}, 8)])
def test_storage_dispatch_ignores_dataset_size_and_rejects_missing_disk(storage, expected):
    from backend.scheduler.services.scheduler_host_adapter_v3 import SchedulerHostAdapterV3
    from backend.scheduler.services.scheduler_preparation_v3 import JobNotDispatchableError
    from src.plugin_sdk.system.nodes import NodeSummary
    from dataclasses import replace

    _, repository, _ = _waiting_dispatch_fixture()
    node = NodeSummary("node-a", "A", "online", cpu_count=16, memory_bytes=64 << 30)
    adapter = SchedulerHostAdapterV3(SimpleNamespace(get_inventory_nodes=lambda: (node,)), repository,
                                     call_training_core=lambda *a, **kw: None)
    payload = _job_payload()
    payload["node_constraint_json"] = storage
    payload["dataset_version_refs"] = [{"size_bytes": 1000 << 30}]
    with pytest.raises(JobNotDispatchableError, match="存储"):
        adapter._placement(payload, (), env_spec={"kind": "docker"})
    node = replace(node, storage_total_bytes=100 << 30, storage_free_bytes=70 << 30)
    _, placement, _ = adapter._placement(payload, (), env_spec={"kind": "docker"})
    assert placement.request.storage_bytes == expected << 30
