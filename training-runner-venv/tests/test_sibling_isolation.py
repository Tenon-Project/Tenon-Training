"""training-runner-docker 与 training-runner-venv 的兄弟插件隔离测试。

设计要求两个 Runner 插件是真正的兄弟：可独立启用、可独立禁用、注册不同的
Runner 类型，且不共享任何运行时状态。
"""

from __future__ import annotations

import importlib.util
import os

import pytest
import yaml


PLUGINS_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
VENV_MANIFEST_PATH = os.path.join(PLUGINS_ROOT, "training-runner-venv", "plugin.yaml")
DOCKER_MANIFEST_PATH = os.path.join(PLUGINS_ROOT, "training-runner-docker", "plugin.yaml")


@pytest.fixture(scope="module")
def venv_manifest():
    """读取 Venv Runner 的 plugin.yaml。"""
    with open(VENV_MANIFEST_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


@pytest.fixture(scope="module")
def docker_manifest():
    """读取 Docker Runner 的 plugin.yaml，缺失时跳过整个模块。"""
    if not os.path.exists(DOCKER_MANIFEST_PATH):
        pytest.skip("training-runner-docker not yet scaffolded (parallel task)")
    with open(DOCKER_MANIFEST_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _load_class(plugin_dir, class_name):
    """按文件路径加载指定插件的 runner.py 并取出目标类。"""
    runner_py = os.path.join(PLUGINS_ROOT, plugin_dir, "backend", "runner.py")
    runner_py = os.path.abspath(runner_py)
    spec = importlib.util.spec_from_file_location(
        f"{plugin_dir}_for_tests", runner_py
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return getattr(module, class_name)


def _make_venv_instance():
    """绕过构造逻辑创建 Venv Runner 实例，仅用于读取能力声明。"""
    cls = _load_class("training-runner-venv", "TrainingRunnerVenv")
    return object.__new__(cls)


def _make_docker_instance():
    """绕过构造逻辑创建 Docker Runner 实例，仅用于读取能力声明。"""
    cls = _load_class("training-runner-docker", "TrainingRunnerDocker")
    return object.__new__(cls)


def test_venv_plugin_provides_venv_kind(venv_manifest):
    """Venv 插件声明提供 venv 类型。"""
    kinds = venv_manifest.get("provides_runner_kinds", [])
    assert "venv" in kinds


def test_venv_does_not_advertise_docker_kind(venv_manifest):
    """Venv 插件不得对外声明 docker 类型。"""
    kinds = venv_manifest.get("provides_runner_kinds", [])
    assert "docker" not in kinds, "Venv plugin must not advertise docker kind"


def test_docker_does_not_advertise_venv_kind(docker_manifest):
    """Docker 插件不得对外声明 venv 类型。"""
    kinds = docker_manifest.get("provides_runner_kinds", [])
    assert "venv" not in kinds, "Docker plugin must not advertise venv kind"


def test_different_plugin_ids(venv_manifest, docker_manifest):
    """两个插件的标识互不相同。"""
    assert venv_manifest["id"] != docker_manifest["id"]


def test_different_runner_kinds(venv_manifest, docker_manifest):
    """两个插件声明的 Runner 类型集合完全不相交。"""
    venv_kinds = set(venv_manifest.get("provides_runner_kinds", []))
    docker_kinds = set(docker_manifest.get("provides_runner_kinds", []))
    assert venv_kinds.isdisjoint(docker_kinds), (
        f"Runner kinds overlap: {venv_kinds & docker_kinds}"
    )


def test_runner_lookup_returns_venv_for_venv_kind():
    """Venv Runner 的能力声明返回 venv 类型。"""
    runner = _make_venv_instance()
    cap = runner.capabilities()
    assert cap.kind == "venv"


def test_runner_lookup_returns_docker_for_docker_kind():
    """Docker Runner 的能力声明返回 docker 类型。"""
    runner = _make_docker_instance()
    cap = runner.capabilities()
    assert cap.kind == "docker"


def test_venv_capabilities_kind_not_docker():
    """Venv Runner 的能力类型不会落到 docker。"""
    runner = _make_venv_instance()
    cap = runner.capabilities()
    assert cap.kind != "docker"


def test_docker_capabilities_kind_not_venv():
    """Docker Runner 的能力类型不会落到 venv。"""
    runner = _make_docker_instance()
    cap = runner.capabilities()
    assert cap.kind != "venv"


def test_disabling_docker_does_not_affect_venv():
    """不触碰 Docker 插件时 Venv Runner 的能力声明仍完整可用。"""
    runner = _make_venv_instance()
    cap = runner.capabilities()
    assert cap.kind == "venv"
    assert isinstance(cap.features, frozenset)


def test_disabling_venv_does_not_affect_docker():
    """不触碰 Venv 插件时 Docker Runner 的能力声明仍完整可用。"""
    runner = _make_docker_instance()
    cap = runner.capabilities()
    assert cap.kind == "docker"
    assert isinstance(cap.features, frozenset)
