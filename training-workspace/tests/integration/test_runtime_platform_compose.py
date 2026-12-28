"""Workspace 插件 Runtime 部署契约。"""

from __future__ import annotations
from src.tests.plugin_modules import REPOSITORY_ROOT

from pathlib import Path

import yaml


ROOT = REPOSITORY_ROOT


def _compose(filename: str) -> dict:
    """读取并解析指定的 docker compose 文件。"""
    return yaml.safe_load((ROOT / filename).read_text(encoding="utf-8"))


def test_runtime_agent_recovery_points_share_the_quota_controlled_workspace_mount():
    """验证恢复点与工作区挂载共用同一受配额控制的数据根，且 IPC 卷命名可覆盖。"""
    for filename in ("docker-compose.yml", "docker-compose.loongarch.yml"):
        document = _compose(filename)
        service = document["services"]["workspace_runtime_agent"]
        environment = service["environment"]

        data_root = (
            "${WORKSPACE_RUNTIME_DATA_ROOT_HOST_PATH:?"
            "WORKSPACE_RUNTIME_DATA_ROOT_HOST_PATH is required}"
        )
        assert environment["WORKSPACE_RUNTIME_DATA_ROOT"] == data_root
        assert "WORKSPACE_RUNTIME_RECOVERY_ROOT" not in environment
        assert environment["WORKSPACE_RUNTIME_RECOVERY_MAX_BYTES"] == (
            "${WORKSPACE_RUNTIME_RECOVERY_MAX_BYTES:-107374182400}"
        )
        assert f"{data_root}:{data_root}" in service["volumes"]
        assert environment["WORKSPACE_RUNTIME_IPC_VOLUME_NAME"] == (
            "${WORKSPACE_RUNTIME_IPC_VOLUME_NAME:-tenon_workspace_runtime_ipc}"
        )
        assert (
            "Tenon_workspace_runtime_ipc:/run/workspace-runtime-agent/ipc"
            in service["volumes"]
        )
        assert document["volumes"]["Tenon_workspace_runtime_ipc"]["name"] == (
            "${WORKSPACE_RUNTIME_IPC_VOLUME_NAME:-tenon_workspace_runtime_ipc}"
        )


def test_read_only_runtime_agent_has_a_private_writable_runtime_directory():
    """验证只读的运行时 Agent 仍拥有受限的私有可写 tmpfs 目录。"""
    for filename in ("docker-compose.yml", "docker-compose.loongarch.yml"):
        service = _compose(filename)["services"]["workspace_runtime_agent"]

        assert service["read_only"] is True
        assert (
            "/run/workspace-runtime-agent:rw,noexec,nosuid,nodev,size=16m,mode=0700"
            in service["tmpfs"]
        )
