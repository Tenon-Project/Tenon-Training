"""runtime_defaults 网络 allowlist 校验契约测试。

宿主运行时契约（runtime_control.contracts._hostname）要求 egress allowlist
使用 DNS 主机名并拒绝直接 IP（回环仅允许 ``localhost``）。模板默认值校验
必须与之一致，否则模板能通过注册却在运行时构建 spec 时才被契约拒绝。
"""

from __future__ import annotations

import copy

import pytest

from backend.services.runtime_defaults import validate_runtime_defaults
from backend.exceptions import WorkspaceProtocolError


def _defaults() -> dict[str, object]:
    """构造一份通过校验的合法模板默认值。"""
    return {
        "cpu_weight": 100, "memory_high_percent": 80, "memory_swap_max_bytes": 0,
        "pids_max": 256, "nofile_max": 1024, "inodes_logical_limit": 10000,
        "single_file_bytes": 1024**3, "tmpfs_bytes": 1024**2, "uid": 1000, "gid": 1000,
        "io": {
            "read_bps": 104857600, "write_bps": 52428800,
            "read_iops": 5000, "write_iops": 2500,
        },
        "network": {
            "egress_bps": 20971520, "max_connections": 64, "dns_policy": "allowlist",
            "allowed_hosts": ["panel.example.test"], "allowed_ports": [443],
        },
        "container_port": 8080, "image_pull_policy": "if_not_present",
        "panel_public_url": "https://panel.example.test",
        "panel_ca_secret_ref": "plugin-secret://training-workspace/panel/ca",
    }


def test_valid_defaults_pass() -> None:
    """合法的 https 面板 + DNS 主机名 allowlist 应通过校验。"""
    defaults = _defaults()
    result = validate_runtime_defaults(defaults)
    assert result["network"]["allowed_hosts"] == ["panel.example.test"]


@pytest.mark.parametrize("host", ["127.0.0.1", "192.168.1.10", "10.0.0.8"])
def test_direct_ipv4_in_allowed_hosts_is_rejected(host: str) -> None:
    """allowlist 中的直接 IPv4 字面量必须被拒绝（与宿主契约一致）。"""
    defaults = _defaults()
    network = defaults["network"]
    assert isinstance(network, dict)
    network["allowed_hosts"] = [host]
    network["allowed_ports"] = [80]
    defaults["panel_public_url"] = f"http://{host}"
    with pytest.raises(WorkspaceProtocolError, match="direct IP"):
        validate_runtime_defaults(defaults)


@pytest.mark.parametrize("host", ["::1", "fe80::1"])
def test_direct_ipv6_in_allowed_hosts_is_rejected(host: str) -> None:
    """allowlist 中的直接 IPv6 字面量（含回环 ::1）必须被拒绝（fail-closed）。

    IPv6 字面量含冒号，先被主机名正则拒绝；与 IPv4 一样不得进入 egress
    allowlist。
    """
    defaults = _defaults()
    network = defaults["network"]
    assert isinstance(network, dict)
    network["allowed_hosts"] = [host]
    network["allowed_ports"] = [80]
    defaults["panel_public_url"] = f"http://[{host}]"
    with pytest.raises(WorkspaceProtocolError):
        validate_runtime_defaults(defaults)


def test_loopback_localhost_allowed_hosts_pass() -> None:
    """回环应使用 ``localhost``（DNS 主机名），允许通过校验。"""
    defaults = _defaults()
    network = defaults["network"]
    assert isinstance(network, dict)
    network["allowed_hosts"] = ["localhost"]
    network["allowed_ports"] = [80]
    defaults["panel_public_url"] = "http://localhost"
    result = validate_runtime_defaults(defaults)
    assert result["network"]["allowed_hosts"] == ["localhost"]

