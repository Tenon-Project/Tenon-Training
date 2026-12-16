from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from urllib.parse import urlsplit

from ..exceptions import WorkspaceProtocolError
from .external_url import is_loopback_hostname


def _is_direct_ip(value: str) -> bool:
    """判断主机名是否为直接 IP 字面量（IPv4/IPv6）。

    宿主运行时契约（runtime_control.contracts）要求 egress allowlist 使用
    DNS 主机名，拒绝直接 IP（回环仅允许 ``localhost``）。模板默认值校验
    必须与之一致，否则模板能通过注册却在运行时构建 spec 时才被契约拒绝。
    """
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


_DEFAULT_FIELDS = frozenset({
    "cpu_weight", "memory_high_percent", "memory_swap_max_bytes", "pids_max",
    "nofile_max", "inodes_logical_limit", "single_file_bytes", "tmpfs_bytes",
    "uid", "gid", "io", "network", "container_port", "image_pull_policy",
    "panel_public_url",
})
_OPTIONAL_FIELDS = frozenset({"panel_ca_secret_ref"})
_IO_FIELDS = frozenset({"read_bps", "write_bps", "read_iops", "write_iops"})
_NETWORK_FIELDS = frozenset({
    "egress_bps", "max_connections", "dns_policy", "allowed_hosts",
    "allowed_ports",
})
_HOSTNAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")


def _positive_integer(value: object, field: str, *, maximum: int | None = None) -> int:
    if type(value) is not int or value < 1 or (maximum is not None and value > maximum):
        raise WorkspaceProtocolError(f"Workspace Runtime template {field} is invalid")
    return value


def validate_runtime_defaults(value: object) -> dict[str, object]:
    if (
        not isinstance(value, Mapping)
        or not _DEFAULT_FIELDS.issubset(value)
        or set(value) - _DEFAULT_FIELDS - _OPTIONAL_FIELDS
    ):
        raise WorkspaceProtocolError("Workspace Runtime template defaults are invalid")
    defaults = dict(value)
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
        or len(hosts) != len(set(hosts))
        or len(ports) != len(set(ports))
        or any(
            type(host) is not str
            or host != host.strip()
            or not _HOSTNAME.fullmatch(host)
            for host in hosts
        )
        or any(type(port) is not int or not 1 <= port <= 65_535 for port in ports)
        or (policy == "allowlist" and (not hosts or not ports))
        or (policy == "deny_all" and (hosts or ports))
    ):
        raise WorkspaceProtocolError("Workspace Runtime template network allowlist is invalid")
    for host in hosts:
        if _is_direct_ip(host):
            raise WorkspaceProtocolError(
                "Workspace Runtime template network allowlist must use DNS hostnames, "
                "not direct IP addresses (use 'localhost' for loopback)"
            )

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
