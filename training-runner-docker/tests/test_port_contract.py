"""Tests for TrainingRunnerDocker RunnerPort contract compliance.

All RunnerPort methods are fully implemented — they no longer raise
NotImplementedError. We still verify:
- isinstance(plugin, RunnerPort) — Protocol compliance
- capabilities() returns the correct RunnerCapability
- DTO immutability (frozen=True still enforced upstream)
"""

from __future__ import annotations

import importlib.util
import os
import sys
from types import ModuleType

import pytest

from src.apps.plugin.ports.workload_runner import (
    RUNNER_KIND_DOCKER,
    ExecHandle,
    RunnerCapability,
    RunnerPort,
)
from src.plugin_sdk.context import PluginContext


def _load_runner_class():
    backend_dir = os.path.abspath(os.path.join(
        os.path.dirname(__file__), os.pardir, "backend",
    ))
    runner_py = os.path.join(backend_dir, "runner.py")
    package_name = "training_runner_docker_backend"
    package = ModuleType(package_name)
    package.__path__ = [backend_dir]
    sys.modules[package_name] = package
    spec = importlib.util.spec_from_file_location(
        f"{package_name}.runner", runner_py
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.TrainingRunnerDocker


RunnerCls = _load_runner_class()


class _StubGateway:
    is_api_v2 = True
    plugin_dir = ""


@pytest.fixture
def runner_instance():
    plugin = RunnerCls()
    plugin.set_context(PluginContext("training-runner-docker", _StubGateway()))
    return plugin


def test_runner_implements_runner_port_protocol(runner_instance):
    assert isinstance(runner_instance, RunnerPort), (
        "TrainingRunnerDocker must satisfy RunnerPort protocol"
    )


def test_capabilities_returns_docker_kind(runner_instance):
    cap = runner_instance.capabilities()
    assert isinstance(cap, RunnerCapability)
    assert cap.kind == RUNNER_KIND_DOCKER
    assert cap.features == frozenset()


def test_runner_capability_is_frozen():
    cap = RunnerCapability(kind=RUNNER_KIND_DOCKER, features=frozenset())
    with pytest.raises(AttributeError):
        cap.kind = "venv"


def test_runner_advertises_all_seven_runnerport_methods(runner_instance):
    # capabilities + 6 lifecycle methods = 7
    for method in ("capabilities", "prepare", "launch", "signal", "probe",
                   "collect_logs", "cleanup"):
        assert callable(getattr(runner_instance, method)), (
            f"missing RunnerPort method {method!r}"
        )


def test_probe_preserves_terminal_finish_time(runner_instance, in_memory_cache, monkeypatch):
    from training_runner_docker_backend.services import state_cache

    monkeypatch.setattr(state_cache, "_namespace_factory", in_memory_cache.namespace)

    state_cache.save_exec_state("handle-finished", {
        "node_uuid": "node-1",
        "container_id": "container-1",
        "job_id": "job-1",
        "last_known_state": "completed",
        "exit_code": 0,
        "finished_at": 1_700_000_010,
    })
    result = runner_instance.probe(ExecHandle(
        handle_id="handle-finished",
        runner_kind=RUNNER_KIND_DOCKER,
        container_ids=("container-1",),
        started_at=1_700_000_000_000,
    ))

    assert result.state == "completed"
    assert result.finished_at == 1_700_000_010


def test_runner_registers_monitor_and_cleanup_worker_handlers(
    runner_instance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runner 加载时必须同时注册监控与异步清理处理器。"""
    registrations: list[tuple[str, object]] = []

    def register(task_type: str, handler: object) -> None:
        """记录 worker handler 注册。"""
        registrations.append((task_type, handler))

    monkeypatch.setattr(runner_instance, "host_register_worker_handler", register)

    runner_instance.on_load()

    assert [task_type for task_type, _handler in registrations] == [
        "training_runner_docker.monitor_tick",
        "training_runner_docker.cleanup",
        "training_runner_docker.recover_artifact_cleanup",
    ]
