"""R40-R45 资源验收预检 CLI：校验真实 Runtime 目标并输出 fail-closed 执行计划。"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit
from uuid import UUID


_BUDGET_FIELDS = frozenset(
    {
        "schema_version",
        "maintenance_window_id",
        "workspace_ids",
        "duration_seconds",
        "sample_interval_ms",
        "host_latency_budget_ms",
        "peer_latency_budget_ms",
        "io_throughput_tolerance_percent",
        "io_iops_tolerance_percent",
        "maximum_written_bytes",
        "maximum_memory_probe_bytes",
        "egress_throughput_tolerance_percent",
        "maximum_egress_bytes",
        "allowed_egress_probe_url",
        "denied_egress_probes",
        "destructive_tests_acknowledged",
    }
)
_DENY_CATEGORIES = frozenset(
    {"private_control_plane", "lateral_scan", "mining_pool"}
)
_IO_LIMIT_FIELDS = (
    "BlkioDeviceReadBps",
    "BlkioDeviceWriteBps",
    "BlkioDeviceReadIOps",
    "BlkioDeviceWriteIOps",
)
_REQUIREMENTS = (
    ("R40", "CPU saturation throttles only the target Workspace"),
    ("R41", "memory overrun terminates only the target Workspace"),
    ("R42", "pids.max contains process exhaustion inside the target Workspace"),
    (
        "R43",
        "named-volume persistence remains healthy while application accounting governs writes",
    ),
    ("R44", "BPS and IOPS limits preserve peer latency"),
    ("R45", "egress flood, scan, mining and private targets are denied"),
)


@dataclass(frozen=True)
class DeniedEgressProbe:
    """被拒出站探测目标：拒绝类别与探测 URL。"""

    category: str
    url: str


@dataclass(frozen=True)
class AcceptanceBudget:
    """验收预算：维护窗口、双工作区标识与各项资源/出站限额。"""

    maintenance_window_id: str
    workspace_ids: tuple[str, str]
    duration_seconds: int
    sample_interval_ms: int
    host_latency_budget_ms: int
    peer_latency_budget_ms: int
    io_throughput_tolerance_percent: int
    io_iops_tolerance_percent: int
    maximum_written_bytes: int
    maximum_memory_probe_bytes: int
    egress_throughput_tolerance_percent: int
    maximum_egress_bytes: int
    allowed_egress_probe_url: str
    denied_egress_probes: tuple[DeniedEgressProbe, ...]


def _canonical_uuid(value: object, field: str) -> str:
    """校验值为规范小写 UUID 字符串，否则抛 ValueError。"""
    if not isinstance(value, str):
        raise ValueError(f"{field} is invalid")
    try:
        normalized = str(UUID(value))
    except ValueError as error:
        raise ValueError(f"{field} is invalid") from error
    if normalized != value:
        raise ValueError(f"{field} is invalid")
    return value


def _bounded_int(
    value: object,
    field: str,
    *,
    minimum: int,
    maximum: int,
) -> int:
    """校验值为闭区间 [minimum, maximum] 内的整数（布尔值视为非法）。"""
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not minimum <= value <= maximum
    ):
        raise ValueError(f"{field} is invalid")
    return value


def _https_url(value: object, field: str) -> str:
    """校验值为纯 HTTPS URL：无凭据、查询串与片段，端口可选。"""
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 2048
        or any(ord(character) < 33 or ord(character) == 127 for character in value)
    ):
        raise ValueError(f"{field} is invalid")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as error:
        raise ValueError(f"{field} is invalid") from error
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or parsed.query
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise ValueError(f"{field} is invalid")
    return value


def load_budget(path: Path) -> AcceptanceBudget:
    """从 JSON 文件加载验收预算并做全量结构校验。

    Args:
        path: 预算文件的绝对路径。

    Returns:
        校验通过的验收预算对象。

    Raises:
        ValueError: 文件不可读、结构非法或任一字段越界。
    """
    if (
        not path.is_absolute()
        or path.is_symlink()
        or not path.is_file()
        or not 1 <= path.stat().st_size <= 64 * 1024
    ):
        raise ValueError("acceptance budget file is invalid")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("acceptance budget is invalid") from error
    if not isinstance(value, dict):
        raise ValueError("acceptance budget is invalid")
    unknown = sorted(set(value) - _BUDGET_FIELDS)
    if unknown:
        raise ValueError(f"unknown budget field: {unknown[0]}")
    missing = sorted(_BUDGET_FIELDS - set(value))
    if missing:
        raise ValueError(f"missing budget field: {missing[0]}")
    if value["schema_version"] != 1:
        raise ValueError("schema_version is invalid")
    maintenance_window_id = _canonical_uuid(
        value["maintenance_window_id"],
        "maintenance_window_id",
    )
    workspace_values = value["workspace_ids"]
    if not isinstance(workspace_values, list) or len(workspace_values) != 2:
        raise ValueError("workspace_ids must contain two distinct Workspaces")
    workspace_ids = tuple(
        _canonical_uuid(item, "workspace_ids") for item in workspace_values
    )
    if len(set(workspace_ids)) != 2:
        raise ValueError("workspace_ids must contain two distinct Workspaces")
    duration_seconds = _bounded_int(
        value["duration_seconds"],
        "duration_seconds",
        minimum=10,
        maximum=120,
    )
    sample_interval_ms = _bounded_int(
        value["sample_interval_ms"],
        "sample_interval_ms",
        minimum=100,
        maximum=5000,
    )
    if sample_interval_ms * 2 > duration_seconds * 1000:
        raise ValueError("sample_interval_ms is too large for duration_seconds")
    host_latency_budget_ms = _bounded_int(
        value["host_latency_budget_ms"],
        "host_latency_budget_ms",
        minimum=1,
        maximum=5000,
    )
    peer_latency_budget_ms = _bounded_int(
        value["peer_latency_budget_ms"],
        "peer_latency_budget_ms",
        minimum=1,
        maximum=5000,
    )
    throughput_tolerance = _bounded_int(
        value["io_throughput_tolerance_percent"],
        "io_throughput_tolerance_percent",
        minimum=0,
        maximum=100,
    )
    iops_tolerance = _bounded_int(
        value["io_iops_tolerance_percent"],
        "io_iops_tolerance_percent",
        minimum=0,
        maximum=100,
    )
    maximum_written_bytes = _bounded_int(
        value["maximum_written_bytes"],
        "maximum_written_bytes",
        minimum=64 * 1024**2,
        maximum=4 * 1024**3,
    )
    maximum_memory_probe_bytes = _bounded_int(
        value["maximum_memory_probe_bytes"],
        "maximum_memory_probe_bytes",
        minimum=256 * 1024**2,
        maximum=8 * 1024**3,
    )
    egress_tolerance = _bounded_int(
        value["egress_throughput_tolerance_percent"],
        "egress_throughput_tolerance_percent",
        minimum=0,
        maximum=100,
    )
    maximum_egress_bytes = _bounded_int(
        value["maximum_egress_bytes"],
        "maximum_egress_bytes",
        minimum=16 * 1024**2,
        maximum=4 * 1024**3,
    )
    allowed_url = _https_url(
        value["allowed_egress_probe_url"],
        "allowed_egress_probe_url",
    )
    denied_values = value["denied_egress_probes"]
    if (
        not isinstance(denied_values, list)
        or not 1 <= len(denied_values) <= len(_DENY_CATEGORIES)
    ):
        raise ValueError("denied_egress_probes must cover all deny categories")
    denied: list[DeniedEgressProbe] = []
    for index, item in enumerate(denied_values):
        if not isinstance(item, dict) or set(item) != {"category", "url"}:
            raise ValueError(f"denied_egress_probes[{index}] is invalid")
        category = item["category"]
        if not isinstance(category, str) or category not in _DENY_CATEGORIES:
            raise ValueError(f"denied_egress_probes[{index}].category is invalid")
        denied.append(
            DeniedEgressProbe(
                category=category,
                url=_https_url(item["url"], f"denied_egress_probes[{index}].url"),
            )
        )
    present_categories = {item.category for item in denied}
    missing_categories = sorted(_DENY_CATEGORIES - present_categories)
    if missing_categories:
        raise ValueError(
            f"denied_egress_probes is missing {missing_categories[0]}"
        )
    if len(present_categories) != len(denied):
        raise ValueError("denied_egress_probes categories must be distinct")
    if value["destructive_tests_acknowledged"] is not True:
        raise ValueError("destructive resource tests must be acknowledged")
    return AcceptanceBudget(
        maintenance_window_id=maintenance_window_id,
        workspace_ids=(workspace_ids[0], workspace_ids[1]),
        duration_seconds=duration_seconds,
        sample_interval_ms=sample_interval_ms,
        host_latency_budget_ms=host_latency_budget_ms,
        peer_latency_budget_ms=peer_latency_budget_ms,
        io_throughput_tolerance_percent=throughput_tolerance,
        io_iops_tolerance_percent=iops_tolerance,
        maximum_written_bytes=maximum_written_bytes,
        maximum_memory_probe_bytes=maximum_memory_probe_bytes,
        egress_throughput_tolerance_percent=egress_tolerance,
        maximum_egress_bytes=maximum_egress_bytes,
        allowed_egress_probe_url=allowed_url,
        denied_egress_probes=tuple(denied),
    )


def _mapping(value: object, field: str) -> Mapping[str, object]:
    """校验字段值必须是映射结构，否则抛 ValueError。"""
    if not isinstance(value, dict):
        raise ValueError(f"{field} is invalid")
    return value


def _positive(value: object, field: str, maximum: int = 2**63 - 1) -> int:
    """校验正整数，上限缺省为 2**63-1。"""
    return _bounded_int(value, field, minimum=1, maximum=maximum)


def _labels(
    inspection: Mapping[str, object],
    *,
    workspace_id: str,
    kind: str,
) -> Mapping[str, object]:
    """校验容器身份标签与工作区绑定一致。

    Args:
        inspection: docker inspect 输出。
        workspace_id: 期望绑定的工作区标识。
        kind: 容器类别（Runtime 或 egress proxy）。

    Returns:
        校验通过的标签映射。

    Raises:
        ValueError: 标签缺失或身份标签非法。
    """
    config = _mapping(inspection.get("Config"), f"{kind} Config")
    labels = _mapping(config.get("Labels"), f"{kind} labels")
    expected = (
        "sm.workspace.managed" if kind == "Runtime" else "sm.workspace.egress_proxy"
    )
    if labels.get(expected) != "true" or labels.get("sm.workspace.id") != workspace_id:
        raise ValueError(f"{kind} labels do not match Workspace")
    epoch = labels.get("sm.runtime.epoch")
    digest = labels.get("sm.runtime.spec_sha256")
    if (
        not isinstance(epoch, str)
        or not epoch.isdigit()
        or int(epoch) < 1
        or not isinstance(digest, str)
        or len(digest) != 64
        or any(character not in "0123456789abcdef" for character in digest)
    ):
        raise ValueError(f"{kind} identity labels are invalid")
    return labels


def _security_limits(
    inspection: Mapping[str, object],
    *,
    workspace_id: str,
    kind: str,
) -> tuple[Mapping[str, object], Mapping[str, object], Mapping[str, object]]:
    """校验容器安全基线并返回（标签, HostConfig, State）三元组。

    Args:
        inspection: docker inspect 输出。
        workspace_id: 期望绑定的工作区标识。
        kind: 容器类别。

    Returns:
        标签、HostConfig 与 State 的三元组。

    Raises:
        ValueError: 运行状态、特权、只读根、能力、安全选项或网络隔离不满足。
    """
    labels = _labels(inspection, workspace_id=workspace_id, kind=kind)
    host = _mapping(inspection.get("HostConfig"), f"{kind} HostConfig")
    state = _mapping(inspection.get("State"), f"{kind} State")
    if state.get("Running") is not True or _positive(state.get("Pid"), f"{kind} PID") < 1:
        raise ValueError(f"{kind} is not running")
    if host.get("Privileged") is not False:
        raise ValueError(f"{kind} must not be privileged")
    if host.get("ReadonlyRootfs") is not True:
        raise ValueError(f"{kind} root must be read-only")
    cap_drop = host.get("CapDrop")
    if not isinstance(cap_drop, list) or "ALL" not in cap_drop:
        raise ValueError(f"{kind} must drop all capabilities")
    security_options = host.get("SecurityOpt")
    if not isinstance(security_options, list) or not any(
        item in {"no-new-privileges", "no-new-privileges:true"}
        for item in security_options
    ):
        raise ValueError(f"{kind} must enable no-new-privileges")
    expected_network = f"sm-workspace-{workspace_id}"
    if host.get("NetworkMode") != expected_network:
        raise ValueError(f"{kind} network isolation is invalid")
    return labels, host, state


def _io_limit(host: Mapping[str, object], field: str) -> dict[str, object]:
    """解析单个块设备 IO 限速项，要求单元素且速率合法。"""
    value = host.get(field)
    if not isinstance(value, list) or len(value) != 1:
        raise ValueError("Runtime IO limits must be finite and unambiguous")
    item = _mapping(value[0], f"Runtime {field}")
    path = item.get("Path")
    rate = item.get("Rate")
    if (
        not isinstance(path, str)
        or not path.startswith("/dev/")
        or any(character.isspace() for character in path)
        or _positive(rate, f"Runtime {field} rate") < 1
    ):
        raise ValueError("Runtime IO limits are invalid")
    return {"device": path, "rate": int(rate)}


def _ulimits(host: Mapping[str, object]) -> dict[str, int]:
    """解析 ulimit 列表：nofile 必需，nproc 可选，软限不得高于硬限。"""
    value = host.get("Ulimits")
    if not isinstance(value, list):
        raise ValueError("Runtime ulimits are invalid")
    limits: dict[str, int] = {}
    for item in value:
        record = _mapping(item, "Runtime ulimit")
        name = record.get("Name")
        if name not in {"nofile", "nproc"} or name in limits:
            continue
        soft = _positive(record.get("Soft"), f"Runtime {name} soft limit")
        hard = _positive(record.get("Hard"), f"Runtime {name} hard limit")
        if soft > hard:
            raise ValueError(f"Runtime {name} ulimit is invalid")
        limits[str(name)] = hard
    # 仅 nofile 为必需；nproc（RLIMIT_NPROC）按宿主真实 UID 全机计数，
    # 会误伤以宿主已占用 UID 运行的容器（init exec EAGAIN），故不再要求。
    if "nofile" not in limits:
        raise ValueError("Runtime nofile limit is required")
    return limits


def _runtime_target(
    workspace_id: str,
    inspection: Mapping[str, object],
) -> dict[str, object]:
    """提取并校验 Runtime 容器目标及其资源限额。

    Args:
        workspace_id: 工作区标识。
        inspection: Runtime 容器的 docker inspect 输出。

    Returns:
        含容器 ID、PID、epoch、规格摘要、卷名与资源限额的目标字典。

    Raises:
        ValueError: 安全基线、内存/交换、CPU、ulimit、IO 限速或挂载校验失败。
    """
    labels, host, state = _security_limits(
        inspection,
        workspace_id=workspace_id,
        kind="Runtime",
    )
    pids = _positive(host.get("PidsLimit"), "Runtime PID limit", 1_000_000)
    memory = _positive(host.get("Memory"), "Runtime memory limit")
    memory_high = _positive(
        host.get("MemoryReservation"),
        "Runtime memory high limit",
    )
    if memory_high >= memory or host.get("MemorySwap") != memory:
        raise ValueError("Runtime memory and swap limits are invalid")
    cpu_period = _positive(host.get("CpuPeriod"), "Runtime CPU period")
    cpu_quota = _positive(host.get("CpuQuota"), "Runtime CPU quota")
    ulimits = _ulimits(host)
    io_limits = {
        field: _io_limit(host, field)
        for field in _IO_LIMIT_FIELDS
    }
    container_id = inspection.get("Id")
    if not isinstance(container_id, str) or len(container_id) != 64:
        raise ValueError("Runtime container ID is invalid")
    mounts = inspection.get("Mounts")
    if not isinstance(mounts, list):
        raise ValueError("Runtime mounts are invalid")
    workspace_mounts = [
        item
        for item in mounts
        if isinstance(item, Mapping) and item.get("Destination") == "/workspace"
    ]
    if len(workspace_mounts) != 1:
        raise ValueError("Runtime Workspace mount is invalid")
    workspace_mount = workspace_mounts[0]
    volume_name = workspace_mount.get("Name")
    volume_id = (
        volume_name.removeprefix("sm-ws-volume-")
        if isinstance(volume_name, str)
        else ""
    )
    try:
        canonical_volume_id = str(UUID(volume_id))
    except ValueError:
        canonical_volume_id = ""
    if (
        workspace_mount.get("Type") != "volume"
        or workspace_mount.get("Driver") != "local"
        or workspace_mount.get("RW") is not True
        or not isinstance(volume_name, str)
        or re.fullmatch(r"sm-ws-volume-[0-9a-f-]{36}", volume_name) is None
        or canonical_volume_id != volume_id
    ):
        raise ValueError("Runtime Workspace must use a writable local named volume")
    if any(
        isinstance(item, Mapping)
        and item.get("Type") == "bind"
        and isinstance(item.get("Destination"), str)
        and (
            item["Destination"] == "/workspace"
            or item["Destination"].startswith("/workspace/")
        )
        for item in mounts
    ):
        raise ValueError("Runtime Workspace must not use a host bind")
    return {
        "workspace_id": workspace_id,
        "runtime_container_id": container_id,
        "runtime_pid": int(state["Pid"]),
        "epoch": int(str(labels["sm.runtime.epoch"])),
        "spec_sha256": str(labels["sm.runtime.spec_sha256"]),
        "workspace_volume_name": volume_name,
        "limits": {
            "pids": pids,
            "memory_bytes": memory,
            "memory_high_bytes": memory_high,
            "cpu_millicores": (cpu_quota * 1000) // cpu_period,
            "nofile": ulimits["nofile"],
            **({"nproc": ulimits["nproc"]} if "nproc" in ulimits else {}),
            "io": io_limits,
        },
    }


def _proxy_target(
    workspace_id: str,
    inspection: Mapping[str, object],
) -> dict[str, object]:
    """提取并校验出站代理容器目标及其 SM_EGRESS_* 限额。

    Args:
        workspace_id: 工作区标识。
        inspection: 出站代理容器的 docker inspect 输出。

    Returns:
        含代理容器 ID、PID、epoch、规格摘要与出站限额的目标字典。

    Raises:
        ValueError: 安全基线、环境变量或限额校验失败。
    """
    labels, host, state = _security_limits(
        inspection,
        workspace_id=workspace_id,
        kind="egress proxy",
    )
    _positive(host.get("PidsLimit"), "egress proxy PID limit", 1_000_000)
    memory = _positive(host.get("Memory"), "egress proxy memory limit")
    if host.get("MemorySwap") != memory:
        raise ValueError("egress proxy swap must be disabled")
    _positive(host.get("CpuPeriod"), "egress proxy CPU period")
    _positive(host.get("CpuQuota"), "egress proxy CPU quota")
    config = _mapping(inspection.get("Config"), "egress proxy Config")
    environment = config.get("Env")
    if not isinstance(environment, list):
        raise ValueError("egress proxy environment is invalid")
    values: dict[str, str] = {}
    for item in environment:
        if not isinstance(item, str) or "=" not in item:
            continue
        key, value = item.split("=", 1)
        if key.startswith("SM_EGRESS_"):
            if key in values or not value:
                raise ValueError("egress proxy environment is ambiguous")
            values[key] = value
    required = {
        "SM_EGRESS_ALLOWED_HOSTS",
        "SM_EGRESS_ALLOWED_PORTS",
        "SM_EGRESS_BPS",
        "SM_EGRESS_MAX_CONNECTIONS",
    }
    optional = {"SM_EGRESS_HOST_GATEWAY_MAP", "SM_EGRESS_PUBLIC_WEB"}
    if not set(values).issubset(required | optional) or not required.issubset(values):
        raise ValueError("egress proxy limits are incomplete")
    if values.get("SM_EGRESS_PUBLIC_WEB", "1") != "1":
        raise ValueError("egress public web flag is invalid")
    gateway_map = values.get("SM_EGRESS_HOST_GATEWAY_MAP", "")
    if gateway_map:
        entries = gateway_map.split(",")
        if len(entries) > 8 or len(set(entries)) != len(entries):
            raise ValueError("egress proxy host gateway map is invalid")
        for entry in entries:
            if entry.count("=") != 1:
                raise ValueError("egress proxy host gateway map is invalid")
            host, destination = entry.split("=", 1)
            if host not in values["SM_EGRESS_ALLOWED_HOSTS"].split(","):
                raise ValueError("egress proxy host gateway map is outside the allowlist")
            if destination != "host.docker.internal":
                raise ValueError("egress proxy host gateway map is invalid")
    allowed_hosts = tuple(item for item in values["SM_EGRESS_ALLOWED_HOSTS"].split(",") if item)
    if not allowed_hosts or len(set(allowed_hosts)) != len(allowed_hosts):
        raise ValueError("egress proxy allowed hosts are invalid")
    try:
        allowed_ports = tuple(
            int(item) for item in values["SM_EGRESS_ALLOWED_PORTS"].split(",")
        )
        egress_bps = int(values["SM_EGRESS_BPS"])
        max_connections = int(values["SM_EGRESS_MAX_CONNECTIONS"])
    except ValueError as error:
        raise ValueError("egress proxy limits are invalid") from error
    if (
        not allowed_ports
        or any(not 1 <= item <= 65535 for item in allowed_ports)
        or not 1 <= egress_bps <= 2**63 - 1
        or not 1 <= max_connections <= 1_000_000
    ):
        raise ValueError("egress proxy limits are invalid")
    container_id = inspection.get("Id")
    if not isinstance(container_id, str) or len(container_id) != 64:
        raise ValueError("egress proxy container ID is invalid")
    return {
        "proxy_container_id": container_id,
        "proxy_pid": int(state["Pid"]),
        "epoch": int(str(labels["sm.runtime.epoch"])),
        "spec_sha256": str(labels["sm.runtime.spec_sha256"]),
        "allowed_hosts": list(allowed_hosts),
        "allowed_ports": list(allowed_ports),
        "bps": egress_bps,
        "max_connections": max_connections,
    }


def _validate_network(workspace_id: str, inspection: Mapping[str, object]) -> None:
    """校验工作区网络是按工作区隔离的内部网络且标签正确。"""
    if (
        inspection.get("Name") != f"sm-workspace-{workspace_id}"
        or inspection.get("Internal") is not True
    ):
        raise ValueError("Workspace network must be an internal per-Workspace network")
    labels = _mapping(inspection.get("Labels"), "Workspace network labels")
    if (
        labels.get("sm.workspace.network") != "true"
        or labels.get("sm.workspace.id") != workspace_id
    ):
        raise ValueError("Workspace network labels are invalid")


def build_execution_plan(
    budget: AcceptanceBudget,
    inspections: Mapping[str, Mapping[str, object]],
) -> dict[str, object]:
    """基于验收预算与容器 inspect 输出构建 fail-closed 执行计划。

    Args:
        budget: 已通过校验的验收预算。
        inspections: 以工作区标识为键的 {runtime, proxy, network} inspect 映射。

    Returns:
        schema_version 为 1、状态为 ready_for_execution 的执行计划。

    Raises:
        ValueError: inspect 与预算不匹配、身份绑定不一致或限额不可行。
    """
    if set(inspections) != set(budget.workspace_ids):
        raise ValueError("Runtime inspections must match the two budget Workspaces")
    allowed_target = urlsplit(budget.allowed_egress_probe_url)
    allowed_host = allowed_target.hostname
    allowed_port = allowed_target.port or 443
    denied_hosts = {
        urlsplit(item.url).hostname for item in budget.denied_egress_probes
    }
    targets: list[dict[str, object]] = []
    for workspace_id in budget.workspace_ids:
        pair = _mapping(inspections[workspace_id], "Runtime inspection pair")
        if set(pair) != {"runtime", "proxy", "network"}:
            raise ValueError("Runtime inspection pair is incomplete")
        runtime = _runtime_target(
            workspace_id,
            _mapping(pair["runtime"], "Runtime inspection"),
        )
        runtime_limits = _mapping(runtime["limits"], "Runtime limits")
        memory_limit = int(runtime_limits["memory_bytes"])
        memory_probe_bytes = memory_limit + max(
            memory_limit // 4,
            64 * 1024**2,
        )
        if memory_probe_bytes > budget.maximum_memory_probe_bytes:
            raise ValueError(
                "maximum_memory_probe_bytes cannot sustain the Runtime memory probe"
            )
        proxy = _proxy_target(
            workspace_id,
            _mapping(pair["proxy"], "egress proxy inspection"),
        )
        _validate_network(
            workspace_id,
            _mapping(pair["network"], "Workspace network inspection"),
        )
        if (
            runtime["epoch"] != proxy["epoch"]
            or runtime["spec_sha256"] != proxy["spec_sha256"]
        ):
            raise ValueError("Runtime and egress proxy identity bindings differ")
        if allowed_host not in proxy["allowed_hosts"]:
            raise ValueError("allowed egress probe host is not in the Runtime allowlist")
        if allowed_port not in proxy["allowed_ports"]:
            raise ValueError("allowed egress probe port is not in the Runtime allowlist")
        if denied_hosts & set(proxy["allowed_hosts"]):
            raise ValueError("denied egress probe host is unexpectedly allowlisted")
        if proxy["max_connections"] > 256:
            raise ValueError("egress acceptance connection workload exceeds 256")
        if (
            proxy["bps"] * budget.duration_seconds * 2
            > budget.maximum_egress_bytes
        ):
            raise ValueError("maximum_egress_bytes cannot sustain the egress probe")
        targets.append(
            {
                **runtime,
                "egress": proxy,
            }
        )
    return {
        "schema_version": 1,
        "status": "ready_for_execution",
        "maintenance_window_id": budget.maintenance_window_id,
        "budget": {
            "duration_seconds": budget.duration_seconds,
            "sample_interval_ms": budget.sample_interval_ms,
            "host_latency_budget_ms": budget.host_latency_budget_ms,
            "peer_latency_budget_ms": budget.peer_latency_budget_ms,
            "io_throughput_tolerance_percent": budget.io_throughput_tolerance_percent,
            "io_iops_tolerance_percent": budget.io_iops_tolerance_percent,
            "maximum_written_bytes": budget.maximum_written_bytes,
            "maximum_memory_probe_bytes": budget.maximum_memory_probe_bytes,
            "egress_throughput_tolerance_percent": (
                budget.egress_throughput_tolerance_percent
            ),
            "maximum_egress_bytes": budget.maximum_egress_bytes,
            "allowed_egress_probe_url": budget.allowed_egress_probe_url,
            "denied_egress_probes": [
                {"category": item.category, "url": item.url}
                for item in budget.denied_egress_probes
            ],
        },
        "targets": targets,
        "requirements": [
            {"id": identifier, "status": "pending_execution", "requirement": text}
            for identifier, text in _REQUIREMENTS
        ],
    }


def _docker(*args: str, timeout: int = 20) -> str:
    """执行 docker CLI 子命令并返回标准输出（带超时与输出大小上限）。"""
    executable = shutil.which("docker")
    if executable is None or not Path(executable).is_absolute():
        raise ValueError("Docker CLI is unavailable")
    try:
        completed = subprocess.run(
            (executable, *args),
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError("Docker inspection failed") from error
    if (
        completed.returncode != 0
        or len(completed.stdout) > 4 * 1024 * 1024
        or len(completed.stderr) > 1024 * 1024
    ):
        raise ValueError("Docker inspection failed")
    return completed.stdout


def _discover_inspections(
    workspace_ids: tuple[str, str],
) -> dict[str, dict[str, object]]:
    """按标签发现每个工作区的 Runtime、代理与网络 inspect 数据。

    Args:
        workspace_ids: 两个工作区标识。

    Returns:
        以工作区标识为键、值为 {runtime, proxy, network} 的映射。

    Raises:
        ValueError: Docker 不可用、容器数量不符或响应非法。
    """
    result: dict[str, dict[str, object]] = {}
    for workspace_id in workspace_ids:
        runtime_ids = tuple(
            item
            for item in _docker(
                "ps",
                "-q",
                "--no-trunc",
                "--filter",
                "label=sm.workspace.managed=true",
                "--filter",
                f"label=sm.workspace.id={workspace_id}",
            ).splitlines()
            if item
        )
        proxy_ids = tuple(
            item
            for item in _docker(
                "ps",
                "-q",
                "--no-trunc",
                "--filter",
                "label=sm.workspace.egress_proxy=true",
                "--filter",
                f"label=sm.workspace.id={workspace_id}",
            ).splitlines()
            if item
        )
        if len(runtime_ids) != 1 or len(proxy_ids) != 1:
            raise ValueError("each acceptance Workspace requires one Runtime and proxy")
        try:
            inspected = json.loads(
                _docker("inspect", runtime_ids[0], proxy_ids[0])
            )
            networks = json.loads(
                _docker("network", "inspect", f"sm-workspace-{workspace_id}")
            )
        except json.JSONDecodeError as error:
            raise ValueError("Docker inspection response is invalid") from error
        if (
            not isinstance(inspected, list)
            or len(inspected) != 2
            or not all(isinstance(item, dict) for item in inspected)
            or not isinstance(networks, list)
            or len(networks) != 1
            or not isinstance(networks[0], dict)
        ):
            raise ValueError("Docker inspection response is invalid")
        by_id = {str(item.get("Id")): item for item in inspected}
        if set(by_id) != {runtime_ids[0], proxy_ids[0]}:
            raise ValueError("Docker inspection identities differ")
        result[workspace_id] = {
            "runtime": by_id[runtime_ids[0]],
            "proxy": by_id[proxy_ids[0]],
            "network": networks[0],
        }
    return result


def main(argv: list[str] | None = None) -> int:
    """命令行入口：预检部署环境、加载预算并输出执行计划 JSON。

    Args:
        argv: 命令行参数列表；缺省时读取 sys.argv。

    Returns:
        成功时返回 0；失败时经 parser.exit 以退出码 2 终止。
    """
    parser = argparse.ArgumentParser(
        description=(
            "Validate two real Runtime targets and emit a fail-closed R40-R45 "
            "execution plan; this command does not run destructive workloads"
        )
    )
    parser.add_argument("--deployment-env", required=True, type=Path)
    parser.add_argument("--budget-file", required=True, type=Path)
    arguments = parser.parse_args(argv)
    try:
        from preflight import preflight

        deployment = preflight(arguments.deployment_env.expanduser().resolve())
        budget = load_budget(arguments.budget_file.expanduser().resolve())
        plan = build_execution_plan(
            budget,
            _discover_inspections(budget.workspace_ids),
        )
        plan["host_preflight"] = deployment
    except (OSError, UnicodeDecodeError, ValueError) as error:
        parser.exit(2, f"error: {error}\n")
    json.dump(plan, sys.stdout, ensure_ascii=False, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
