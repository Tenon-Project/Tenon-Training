from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import importlib.util
import sys
from pathlib import Path
from uuid import UUID

import pytest


PLUGIN_ROOT = plugin_paths_for(__file__).root


def _load_canary_module():
    module_name = "workspace_runtime_named_volume_canary"
    module_path = PLUGIN_ROOT / "deploy/workspace-runtime-agent/managed_volume_canary.py"
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load named volume canary module")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


CANARY = _load_canary_module()


def test_canary_ids_are_canonical_and_deterministic():
    ids = CANARY.CanaryIds.create(UUID("123e4567-e89b-12d3-a456-426614174099"))

    assert str(UUID(ids.maintenance_id)) == ids.maintenance_id
    assert str(UUID(ids.workspace_id)) == ids.workspace_id
    assert str(UUID(ids.volume_id)) == ids.volume_id
    assert len({ids.maintenance_id, ids.workspace_id, ids.volume_id}) == 3



def test_canary_import_does_not_require_docker_but_runtime_fails_closed(tmp_path, monkeypatch):
    # Pure contract checks must be importable on a Panel/test runner without
    # Docker; actually running the canary still requires the real executable.
    monkeypatch.setattr(CANARY.shutil, "which", lambda _: None)
    module = _load_canary_module()
    assert module.CanaryIds.create().workspace_id
    with pytest.raises(module.ManagedVolumeCanaryError, match="Docker executable is unavailable"):
        module.run_canary(tmp_path, "sha256:" + "b" * 64)

def test_canary_accepts_only_immutable_agent_images():
    assert CANARY._IMAGE.fullmatch("registry.example.com/runtime@sha256:" + "a" * 64)
    assert CANARY._IMAGE.fullmatch("sha256:" + "b" * 64)
    assert CANARY._IMAGE.fullmatch("runtime:latest") is None


def test_canary_is_a_named_volume_contract_not_a_loop_or_enospc_contract():
    source = (
        PLUGIN_ROOT / "deploy/workspace-runtime-agent/managed_volume_canary.py"
    ).read_text(encoding="utf-8")

    for field in (
        "label_verified",
        "workspace_layout_initialized",
        "cross_container_persistence",
        "usage_measured",
        "remount",
        "crash_recovery",
        "cleanup_verified",
    ):
        assert field in source
    assert "DockerNamedVolumeManager" in source
    assert "DockerManagedVolumeHelper" not in source
    assert "byte_enospc" not in source
    assert "inode_enospc" not in source
    assert "mount_propagation" not in source
    assert "losetup" not in source


def test_r43_named_volume_e2e_proves_application_accounting_without_host_bind():
    source = (
        PLUGIN_ROOT / "tests/e2e/workspace_runtime_named_volume_e2e.sh"
    ).read_text(encoding="utf-8")

    for evidence in (
        '"default_local_named_volume":true',
        '"host_bind_absent":true',
        '"hard_quota_claimed":false',
        '"logical_over_limit_write_observed":true',
        '"reconcile_repaired_writer_drift":true',
        '"cleanup_verified":true',
    ):
        assert evidence in source
    assert "{{.Driver}}" in source
    assert "{{json .Options}}" in source
    assert 'mounts[0].get("Type") != "volume"' in source
    assert 'container.get("HostConfig")' in source
    assert "binds not in (None, [])" in source
    assert "byte_enospc" not in source
    assert "inode_enospc" not in source
    assert "ENOSPC" not in source


def test_managed_volume_contract_names_limits_as_logical_not_hard():
    source = (
        PLUGIN_ROOT
        / "python"
        / "workspace_runtime_agent"
        / "managed_volume_contracts.py"
    ).read_text(encoding="utf-8")

    assert 'field="bytes logical limit"' in source
    assert 'field="inodes logical limit"' in source
    assert "bytes hard limit" not in source
    assert "inodes hard limit" not in source
