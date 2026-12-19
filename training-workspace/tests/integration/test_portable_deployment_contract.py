from __future__ import annotations
from src.tests.plugin_modules import REPOSITORY_ROOT

from pathlib import Path

import pytest
import yaml


ROOT = REPOSITORY_ROOT
RUNTIME_PYTHON_ROOT = (
    ROOT / "src" / "plugins" / "training" / "training-workspace" / "python"
)
DATA_ROOT = (
    "${WORKSPACE_RUNTIME_DATA_ROOT_HOST_PATH:?"
    "WORKSPACE_RUNTIME_DATA_ROOT_HOST_PATH is required}"
)
AGENT_IMAGE = (
    "${WORKSPACE_RUNTIME_AGENT_IMAGE:?"
    "WORKSPACE_RUNTIME_AGENT_IMAGE must use an immutable sha256 digest}"
)


def _compose(path: str) -> dict[str, object]:
    return yaml.safe_load((ROOT / path).read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "path",
    ("docker-compose.yml", "docker-compose.loongarch.yml"),
)
def test_panel_local_agent_has_one_data_root_and_no_mount_capability(path):
    agent = _compose(path)["services"]["workspace_runtime_agent"]

    assert agent["image"] == AGENT_IMAGE
    assert set(agent["cap_add"]) == {"CHOWN", "DAC_OVERRIDE", "FOWNER"}
    assert agent["environment"]["WORKSPACE_RUNTIME_AGENT_IMAGE"] == AGENT_IMAGE
    assert agent["environment"]["WORKSPACE_RUNTIME_DATA_ROOT"] == DATA_ROOT
    assert f"{DATA_ROOT}:{DATA_ROOT}" in agent["volumes"]
    runtime_mounts = [
        mount
        for mount in agent["volumes"]
        if "docker.sock" not in mount and "/sys/fs/cgroup" not in mount
    ]
    assert runtime_mounts == [
        f"{DATA_ROOT}:{DATA_ROOT}",
        "Tenon_workspace_runtime_ipc:/run/workspace-runtime-agent/ipc",
    ]
    assert agent["network_mode"] == "host"
    assert agent["pid"] == "host"
    assert agent["cgroup"] == "host"
    assert "/sys/fs/cgroup:/sys/fs/cgroup:rw" in agent["volumes"]
    assert "networks" not in agent


def test_remote_agent_has_one_data_root_and_no_legacy_root_variables():
    agent = _compose("src/plugins/training/training-workspace/deploy/workspace-runtime-agent/docker-compose.yml")["services"][
        "workspace_runtime_agent"
    ]

    assert set(agent["cap_add"]) == {"CHOWN", "DAC_OVERRIDE", "FOWNER"}
    assert agent["pid"] == "host"
    assert agent["cgroup"] == "host"
    assert "/sys/fs/cgroup:/sys/fs/cgroup:rw" in agent["volumes"]
    assert agent["environment"]["WORKSPACE_RUNTIME_DATA_ROOT"] == DATA_ROOT
    assert f"{DATA_ROOT}:{DATA_ROOT}" in agent["volumes"]
    encoded = repr(agent)
    assert "WORKSPACE_RUNTIME_ROOT_HOST_PATH" not in encoded
    assert "WORKSPACE_RUNTIME_CONTROL_ROOT_HOST_PATH" not in encoded
    assert "WORKSPACE_RUNTIME_AGENT_STATE_HOST_PATH" not in encoded


def test_agent_config_exposes_one_data_root_without_legacy_path_fields(
    tmp_path,
    monkeypatch,
):
    from workspace_runtime_agent.main import load_config

    digest = "sha256:" + "a" * 64
    for name, value in {
        "WORKSPACE_RUNTIME_SECURITY_MODE": "trusted_single_tenant",
        "WORKSPACE_RUNTIME_AGENT_DIGEST": digest,
        "WORKSPACE_RUNTIME_AGENT_IMAGE": f"registry.example.com/agent@{digest}",
        "WORKSPACE_GATEWAY_HOST": "panel.example.com",
        "WORKSPACE_GATEWAY_SERVER_NAME": "runtime-gateway.internal",
        "WORKSPACE_GATEWAY_CERTIFICATE_SHA256": "b" * 64,
        "WORKSPACE_RUNTIME_HOST_ID": "123e4567-e89b-12d3-a456-426614174070",
        "WORKSPACE_RUNTIME_HOST_INSTANCE_ID": (
            "123e4567-e89b-12d3-a456-426614174071"
        ),
        "WORKSPACE_RUNTIME_DATA_ROOT": str(tmp_path / "runtime-data"),
        "WORKSPACE_RUNTIME_IPC_VOLUME_NAME": "tenon_workspace_runtime_ipc",
    }.items():
        monkeypatch.setenv(name, value)
    for name in (
        "WORKSPACE_RUNTIME_ROOT",
        "WORKSPACE_RUNTIME_SECRET_ROOT",
        "WORKSPACE_RUNTIME_IPC_ROOT",
        "WORKSPACE_RUNTIME_AGENT_DATABASE",
    ):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    for name in (
        "WORKSPACE_RUNTIME_IMAGE_CATALOG_FILE",
        "WORKSPACE_RUNTIME_CA_FILE",
        "WORKSPACE_AGENT_CERTIFICATE_FILE",
        "WORKSPACE_AGENT_PRIVATE_KEY_FILE",
    ):
        path = tmp_path / name.lower()
        path.write_text("fixture", encoding="utf-8")
        monkeypatch.setenv(name, str(path))

    config = load_config()

    assert config.data_root == tmp_path / "runtime-data"
    assert config.ipc_volume_name == "tenon_workspace_runtime_ipc"
    with pytest.raises(AttributeError):
        _ = config.workspace_root
    with pytest.raises(AttributeError):
        _ = config.secret_root
    with pytest.raises(AttributeError):
        _ = config.ipc_root
    with pytest.raises(AttributeError):
        _ = config.state_database


def test_agent_state_database_is_outside_managed_workspace_state_root():
    source = (RUNTIME_PYTHON_ROOT / "workspace_runtime_agent" / "main.py").read_text(
        encoding="utf-8"
    )

    assert 'state_database = layout.control_root / "agent.sqlite3"' in source
    assert 'state_database = layout.state_root / "agent.sqlite3"' not in source


def test_gateway_default_lifecycle_session_covers_default_workspace_runtime(tmp_path, monkeypatch):
    from workspace_runtime_gateway.main import load_config

    for name in (
        "WORKSPACE_RUNTIME_CA_FILE",
        "WORKSPACE_GATEWAY_CERTIFICATE_FILE",
        "WORKSPACE_GATEWAY_PRIVATE_KEY_FILE",
        "WORKSPACE_TICKET_PUBLIC_KEYS_FILE",
        "WORKSPACE_TRUSTED_HOSTS_FILE",
        "WORKSPACE_GATEWAY_MANAGEMENT_SECRET_FILE",
    ):
        path = tmp_path / name.lower()
        path.write_text("fixture", encoding="utf-8")
        monkeypatch.setenv(name, str(path))
    monkeypatch.setenv("WORKSPACE_GATEWAY_DATABASE", str(tmp_path / "gateway.sqlite3"))
    monkeypatch.delenv("WORKSPACE_GATEWAY_SESSION_TTL_SECONDS", raising=False)

    assert load_config().session_ttl_seconds == 43_200


def test_named_volume_manager_uses_the_agent_runtime_docker_policy():
    source = (RUNTIME_PYTHON_ROOT / "workspace_runtime_agent" / "main.py").read_text(
        encoding="utf-8"
    )

    assert "DockerNamedVolumeManager" in source
    assert "docker_executable=policy.runtime_executable" in source
    assert 'runtime_executable="/usr/bin/docker"' not in source
    assert "def _docker_executable()" in source
    assert 'shutil.which("docker")' in source


def test_agent_runtime_resolves_a_nonstandard_docker_cli_path(monkeypatch):
    from workspace_runtime_agent import main

    monkeypatch.setattr(main.shutil, "which", lambda name: "/opt/docker/bin/docker")

    assert main._docker_executable() == "/opt/docker/bin/docker"
