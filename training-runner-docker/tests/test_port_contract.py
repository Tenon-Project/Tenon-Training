"""TrainingRunnerDocker 对 RunnerPort 契约的合规性测试。

所有 RunnerPort 方法均已完整实现，不再抛 NotImplementedError。本文件仍验证：
- isinstance(plugin, RunnerPort) —— Protocol 合规
- capabilities() 返回正确的 RunnerCapability
- DTO 不可变性（上游仍强制 frozen=True）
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
    """以独立包名加载插件 backend/runner.py 并取出 Runner 类。

    Returns:
        type: TrainingRunnerDocker 类对象。
    """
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
    """最小网关替身，仅提供 Runner 加载所需的两个属性。"""

    is_api_v2 = True
    plugin_dir = ""


@pytest.fixture
def runner_instance():
    """返回已绑定插件上下文的 Runner 实例。"""
    plugin = RunnerCls()
    plugin.set_context(PluginContext("training-runner-docker", _StubGateway()))
    return plugin


def test_runner_implements_runner_port_protocol(runner_instance):
    """Runner 实例满足 RunnerPort 协议。"""
    assert isinstance(runner_instance, RunnerPort), (
        "TrainingRunnerDocker must satisfy RunnerPort protocol"
    )


def test_capabilities_returns_docker_kind(runner_instance):
    """能力声明返回 docker 类型且不带附加特性。"""
    cap = runner_instance.capabilities()
    assert isinstance(cap, RunnerCapability)
    assert cap.kind == RUNNER_KIND_DOCKER
    assert cap.features == frozenset()


def test_runner_capability_is_frozen():
    """RunnerCapability 为冻结数据类，字段不可改写。"""
    cap = RunnerCapability(kind=RUNNER_KIND_DOCKER, features=frozenset())
    with pytest.raises(AttributeError):
        cap.kind = "venv"


def test_runner_advertises_all_seven_runnerport_methods(runner_instance):
    """Runner 暴露契约要求的全部七个方法。"""
    # capabilities + 6 个生命周期方法 = 7
    for method in ("capabilities", "prepare", "launch", "signal", "probe",
                   "collect_logs", "cleanup"):
        assert callable(getattr(runner_instance, method)), (
            f"missing RunnerPort method {method!r}"
        )


def test_probe_preserves_terminal_finish_time(runner_instance, in_memory_cache, monkeypatch):
    """探测已结束的执行时保留状态缓存中的终态完成时间。"""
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
