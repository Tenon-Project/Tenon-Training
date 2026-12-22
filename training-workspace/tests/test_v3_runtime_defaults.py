"""runtime_defaults 网络 allowlist 校验契约测试。

宿主运行时契约（runtime_control.contracts._hostname）与模板默认值校验保持一致：
allowlist 接受 DNS 主机名与 IP 字面量（IP 部署的面板没有域名），端口只受
1..65535 数值约束。
"""

from __future__ import annotations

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
    result = validate_runtime_defaults(_defaults())
    assert result["network"]["allowed_hosts"] == ["panel.example.test"]


@pytest.mark.parametrize("host", [
    "127.0.0.1", "192.168.1.112", "10.0.0.8", "localhost", "panel.example.test",
])
def test_ipv4_and_dns_allowed_hosts_pass(host: str) -> None:
    """IPv4 字面量与 DNS 主机名一样可以进入 allowlist 并作为 Panel URL 主机。"""
    defaults = _defaults()
    network = defaults["network"]
    assert isinstance(network, dict)
    network["allowed_hosts"] = [host]
    network["allowed_ports"] = [8080]
    defaults["panel_public_url"] = f"https://{host}:8080"
    result = validate_runtime_defaults(defaults)
    assert result["network"]["allowed_hosts"] == [host]


@pytest.mark.parametrize("host", ["192.168.1.112", "10.20.30.40"])
def test_ip_panel_origin_with_non_standard_port_pass(host: str) -> None:
    """IP 部署面板的非标准端口（如 18443）必须通过校验。"""
    defaults = _defaults()
    network = defaults["network"]
    assert isinstance(network, dict)
    network["allowed_hosts"] = [host]
    network["allowed_ports"] = [18443, 2222]
    defaults["panel_public_url"] = f"https://{host}:18443"
    result = validate_runtime_defaults(defaults)
    assert result["panel_public_url"] == f"https://{host}:18443"


def test_ipv6_allowed_hosts_pass() -> None:
    """IPv6 字面量同样放行，并写成规范形式。"""
    defaults = _defaults()
    network = defaults["network"]
    assert isinstance(network, dict)
    network["allowed_hosts"] = ["::1", "fe80::1"]
    network["allowed_ports"] = [8080]
    defaults["panel_public_url"] = "https://[::1]:8080"
    result = validate_runtime_defaults(defaults)
    assert result["network"]["allowed_hosts"] == ["::1", "fe80::1"]


def test_ipv6_literals_are_canonicalised_in_allowlist() -> None:
    """IP 字面量写成规范形式，避免与运行时推导的主机名不一致。"""
    defaults = _defaults()
    network = defaults["network"]
    assert isinstance(network, dict)
    network["allowed_hosts"] = ["0:0:0:0:0:0:0:1"]
    network["allowed_ports"] = [8080]
    defaults["panel_public_url"] = "https://[::1]:8080"
    result = validate_runtime_defaults(defaults)
    assert result["network"]["allowed_hosts"] == ["::1"]


def test_canonicalisation_duplicate_is_rejected() -> None:
    """规范后相互重复的主机条目必须被拒绝。"""
    defaults = _defaults()
    network = defaults["network"]
    assert isinstance(network, dict)
    network["allowed_hosts"] = ["::1", "0:0:0:0:0:0:0:1"]
    network["allowed_ports"] = [8080]
    with pytest.raises(WorkspaceProtocolError, match="allowlist"):
        validate_runtime_defaults(defaults)


def test_panel_host_not_in_allowlist_is_rejected() -> None:
    """Panel URL 主机不在 allowlist 时仍被拒绝。"""
    defaults = _defaults()
    network = defaults["network"]
    assert isinstance(network, dict)
    network["allowed_hosts"] = ["192.168.1.112"]
    network["allowed_ports"] = [18443]
    defaults["panel_public_url"] = "https://192.168.1.99:18443"
    with pytest.raises(WorkspaceProtocolError, match="Panel URL"):
        validate_runtime_defaults(defaults)


def test_panel_port_not_in_allowlist_is_rejected() -> None:
    """Panel URL 端口不在 allowlist 时被拒绝（端口本身不设白名单）。"""
    defaults = _defaults()
    network = defaults["network"]
    assert isinstance(network, dict)
    network["allowed_hosts"] = ["192.168.1.112"]
    network["allowed_ports"] = [2222]
    defaults["panel_public_url"] = "https://192.168.1.112:18443"
    with pytest.raises(WorkspaceProtocolError, match="Panel URL"):
        validate_runtime_defaults(defaults)


def test_non_numeric_or_out_of_range_port_is_rejected() -> None:
    """端口只受 1..65535 数值约束。"""
    defaults = _defaults()
    network = defaults["network"]
    assert isinstance(network, dict)
    network["allowed_hosts"] = ["192.168.1.112"]
    network["allowed_ports"] = [70000]
    with pytest.raises(WorkspaceProtocolError, match="allowlist"):
        validate_runtime_defaults(defaults)
