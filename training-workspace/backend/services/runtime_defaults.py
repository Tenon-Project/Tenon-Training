"""运行时模板默认值的校验与规范化。

集中校验 CPU、内存、IO、网络出口与面板地址等模板默认项，并把 IP 字面量
归一为规范形式，使运行时 allowlist 比对与 Panel/Git 推导出的主机名一致。
"""
from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from urllib.parse import urlsplit

from ..exceptions import WorkspaceProtocolError
from .external_url import is_loopback_hostname


def _is_ip_literal(value: str) -> bool:
    """判断主机名是否为 IP 字面量（IPv4 或带/不带方括号的 IPv6）。

    allowlist 同时接受 DNS 主机名与 IP 字面量：IP 部署的面板没有域名。
    """
    try:
        ipaddress.ip_address(value.strip("[]"))
    except ValueError:
        return False
    return True


def _canonical_host(value: str) -> str:
    """把 IP 字面量写成规范形式，DNS 主机名原样返回。

    运行时把 allowlist 与从 Panel URL / Git 远端推导的主机名逐字比对，
    规范形式（``10.0.0.1`` 而不是 ``10.0.0.01``）让两种来源必然一致。
    """
    try:
        address = ipaddress.ip_address(value.strip("[]"))
    except ValueError:
        return value
    return str(address)


_DEFAULT_FIELDS = frozenset({
    "cpu_weight", "memory_high_percent", "memory_swap_max_bytes", "pids_max",
    "nofile_max", "inodes_logical_limit", "single_file_bytes", "tmpfs_bytes",
    "uid", "gid", "io", "network", "container_port", "image_pull_policy",
    "panel_public_url",
})
_OPTIONAL_FIELDS = frozenset({"panel_ca_secret_ref", "git_ssh_broker"})
_IO_FIELDS = frozenset({"read_bps", "write_bps", "read_iops", "write_iops"})
_NETWORK_FIELDS = frozenset({
    "egress_bps", "max_connections", "dns_policy", "allowed_hosts",
    "allowed_ports",
})
_HOSTNAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")


def _positive_integer(value: object, field: str, *, maximum: int | None = None) -> int:
    """校验字段是不小于 1 且不超过上限的整数。"""
    if type(value) is not int or value < 1 or (maximum is not None and value > maximum):
        raise WorkspaceProtocolError(f"Workspace Runtime template {field} is invalid")
    return value


def validate_runtime_defaults(value: object) -> dict[str, object]:
    """校验并规范化运行时模板默认值。

    Args:
        value: 待校验的默认值映射。

    Returns:
        校验通过、IP 字面量已归一的默认值字典。

    Raises:
        WorkspaceProtocolError: 字段集合、任一数值边界、IO 或网络策略、
            允许清单、Panel CA SecretRef 或面板地址不合法时抛出。
    """
    if (
        not isinstance(value, Mapping)
        or not _DEFAULT_FIELDS.issubset(value)
        or set(value) - _DEFAULT_FIELDS - _OPTIONAL_FIELDS
    ):
        raise WorkspaceProtocolError("Workspace Runtime template defaults are invalid")
    defaults = dict(value)
    if "git_ssh_broker" in defaults and type(defaults["git_ssh_broker"]) is not bool:
        raise WorkspaceProtocolError("Workspace Runtime template Git SSH broker flag is invalid")
    for field in (
        "cpu_weight", "pids_max", "nofile_max", "inodes_logical_limit",
        "single_file_bytes", "tmpfs_bytes", "uid", "gid", "container_port",
    ):
        _positive_integer(defaults[field], field)
    if type(defaults["memory_swap_max_bytes"]) is not int or defaults["memory_swap_max_bytes"] < 0:
        raise WorkspaceProtocolError("Workspace Runtime template memory swap limit is invalid")
    if (
        type(defaults["memory_high_percent"]) is not int
        or not 50 <= defaults["memory_high_percent"] <= 100
    ):
        raise WorkspaceProtocolError("Workspace Runtime template memory threshold is invalid")
    if defaults["image_pull_policy"] not in {"never", "if_not_present"}:
        raise WorkspaceProtocolError("Workspace Runtime template image pull policy is invalid")

    io = defaults["io"]
    if not isinstance(io, Mapping) or set(io) != _IO_FIELDS:
        raise WorkspaceProtocolError("Workspace Runtime template IO policy is invalid")
    for field in _IO_FIELDS:
        _positive_integer(io[field], f"io.{field}")

    network = defaults["network"]
    if not isinstance(network, Mapping) or set(network) != _NETWORK_FIELDS:
        raise WorkspaceProtocolError("Workspace Runtime template network policy is invalid")
    _positive_integer(network["egress_bps"], "network.egress_bps")
    _positive_integer(
        network["max_connections"],
        "network.max_connections",
        maximum=65_535,
    )
    policy = network["dns_policy"]
    if policy not in {"deny_all", "allowlist"}:
        raise WorkspaceProtocolError("Workspace Runtime template DNS policy is invalid")
    hosts = network["allowed_hosts"]
    ports = network["allowed_ports"]
    if (
        type(hosts) is not list
        or type(ports) is not list
        or len(hosts) > 128
        or len(ports) > 128
        or any(
            type(host) is not str
            or host != host.strip()
            or host != host.lower()
            for host in hosts
        )
        or any(
            type(host) is not str
            or not (_HOSTNAME.fullmatch(host) or _is_ip_literal(host))
            for host in hosts
        )
        or any(type(port) is not int or not 1 <= port <= 65_535 for port in ports)
        or len(ports) != len(set(ports))
        or (policy == "allowlist" and (not hosts or not ports))
        or (policy == "deny_all" and (hosts or ports))
    ):
        raise WorkspaceProtocolError("Workspace Runtime template network allowlist is invalid")
    # IP 字面量以规范形式存储，使运行时比对的 allowlist 与从面板 URL 和
    # Git 远端推导出的主机名保持一致。
    hosts = [_canonical_host(host) for host in hosts]
    if len(hosts) != len(set(hosts)):
        raise WorkspaceProtocolError("Workspace Runtime template network allowlist is invalid")
    network["allowed_hosts"] = hosts

    panel_ca = str(defaults.get("panel_ca_secret_ref") or "")
    if panel_ca:
        parsed_ca = urlsplit(panel_ca)
        if (
            parsed_ca.scheme != "plugin-secret"
            or parsed_ca.netloc != "training-workspace"
            or parsed_ca.query
            or parsed_ca.fragment
            or len(tuple(part for part in parsed_ca.path.split("/") if part)) != 2
        ):
            raise WorkspaceProtocolError(
                "Workspace Runtime template Panel CA SecretRef is invalid"
            )
    panel_url = urlsplit(str(defaults["panel_public_url"] or ""))
    try:
        default_port = 443 if panel_url.scheme == "https" else 80
        panel_port = panel_url.port or default_port
    except ValueError as exc:
        raise WorkspaceProtocolError(
            "Workspace Runtime template Panel URL is invalid"
        ) from exc
    local_http = (
        panel_url.scheme == "http"
        and is_loopback_hostname(panel_url.hostname)
    )
    if (
        panel_url.scheme not in {"https", "http"}
        or (panel_url.scheme == "http" and not local_http)
        or not panel_url.hostname
        or panel_url.username
        or panel_url.password
        or panel_url.query
        or panel_url.fragment
        or panel_url.path not in {"", "/"}
        or panel_url.hostname.lower() not in {host.lower() for host in hosts}
        or panel_port not in ports
    ):
        raise WorkspaceProtocolError("Workspace Runtime template Panel URL is invalid")
    return defaults


__all__ = ["validate_runtime_defaults"]
