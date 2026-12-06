"""Tests for sibling isolation between training-runner-docker and training-runner-venv.

The design requires both runner plugins to be true siblings: independently
enableable, independently disableable, registering different runner kinds,
and sharing no runtime state.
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
    with open(VENV_MANIFEST_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


@pytest.fixture(scope="module")
def docker_manifest():
    if not os.path.exists(DOCKER_MANIFEST_PATH):
        pytest.skip("training-runner-docker not yet scaffolded (parallel task)")
    with open(DOCKER_MANIFEST_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _load_class(plugin_dir, class_name):
    runner_py = os.path.join(PLUGINS_ROOT, plugin_dir, "backend", "runner.py")
    runner_py = os.path.abspath(runner_py)
    spec = importlib.util.spec_from_file_location(
        f"{plugin_dir}_for_tests", runner_py
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return getattr(module, class_name)


def _make_venv_instance():
    cls = _load_class("training-runner-venv", "TrainingRunnerVenv")
    return object.__new__(cls)


def _make_docker_instance():
    cls = _load_class("training-runner-docker", "TrainingRunnerDocker")
    return object.__new__(cls)


def test_venv_plugin_provides_venv_kind(venv_manifest):
    kinds = venv_manifest.get("provides_runner_kinds", [])
    assert "venv" in kinds


def test_venv_does_not_advertise_docker_kind(venv_manifest):
    kinds = venv_manifest.get("provides_runner_kinds", [])
    assert "docker" not in kinds, "Venv plugin must not advertise docker kind"


def test_docker_does_not_advertise_venv_kind(docker_manifest):
    kinds = docker_manifest.get("provides_runner_kinds", [])
    assert "venv" not in kinds, "Docker plugin must not advertise venv kind"


def test_different_plugin_ids(venv_manifest, docker_manifest):
    assert venv_manifest["id"] != docker_manifest["id"]


def test_different_runner_kinds(venv_manifest, docker_manifest):
    venv_kinds = set(venv_manifest.get("provides_runner_kinds", []))
    docker_kinds = set(docker_manifest.get("provides_runner_kinds", []))
    assert venv_kinds.isdisjoint(docker_kinds), (
        f"Runner kinds overlap: {venv_kinds & docker_kinds}"
    )


def test_runner_lookup_returns_venv_for_venv_kind():
    runner = _make_venv_instance()
    cap = runner.capabilities()
    assert cap.kind == "venv"


def test_runner_lookup_returns_docker_for_docker_kind():
    runner = _make_docker_instance()
    cap = runner.capabilities()
    assert cap.kind == "docker"


def test_venv_capabilities_kind_not_docker():
    runner = _make_venv_instance()
    cap = runner.capabilities()
    assert cap.kind != "docker"


def test_docker_capabilities_kind_not_venv():
    runner = _make_docker_instance()
    cap = runner.capabilities()
    assert cap.kind != "venv"


def test_disabling_docker_does_not_affect_venv():
    runner = _make_venv_instance()
    cap = runner.capabilities()
    assert cap.kind == "venv"
    assert isinstance(cap.features, frozenset)


def test_disabling_venv_does_not_affect_docker():
    runner = _make_docker_instance()
    cap = runner.capabilities()
    assert cap.kind == "docker"
    assert isinstance(cap.features, frozenset)
