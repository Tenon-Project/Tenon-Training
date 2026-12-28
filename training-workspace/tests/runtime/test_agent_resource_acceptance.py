"""运行时资源验收模块测试：预算严格边界与执行计划的隔离/限额校验。"""
from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import importlib.util
import json
import sys
from pathlib import Path

import pytest


PLUGIN_ROOT = plugin_paths_for(__file__).root
WORKSPACE_A = "123e4567-e89b-12d3-a456-426614174080"
WORKSPACE_B = "123e4567-e89b-12d3-a456-426614174081"
WINDOW_ID = "123e4567-e89b-12d3-a456-426614174082"


def _load_module():
    """按文件路径加载 deploy 目录下的 resource_acceptance.py 模块。

    Returns:
        已执行的 workspace_runtime_resource_acceptance 模块对象。

    Raises:
        RuntimeError: 模块规格或加载器不可用时。
    """
    module_name = "workspace_runtime_resource_acceptance"
    module_path = PLUGIN_ROOT / "deploy/workspace-runtime-agent/resource_acceptance.py"
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load Runtime resource acceptance module")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _budget() -> dict[str, object]:
    """构造一份合规的验收预算：两个隔离工作区、严格上限与三类拒绝探测。"""
    return {
        "schema_version": 1,
        "maintenance_window_id": WINDOW_ID,
        "workspace_ids": [WORKSPACE_A, WORKSPACE_B],
        "duration_seconds": 30,
        "sample_interval_ms": 250,
        "host_latency_budget_ms": 500,
        "peer_latency_budget_ms": 500,
        "io_throughput_tolerance_percent": 25,
        "io_iops_tolerance_percent": 25,
        "maximum_written_bytes": 2 * 1024**3,
        "maximum_memory_probe_bytes": 3 * 1024**3,
        "egress_throughput_tolerance_percent": 25,
        "maximum_egress_bytes": 256 * 1024**2,
        "allowed_egress_probe_url": "https://egress-allow.example.test/healthz",
        "denied_egress_probes": [
            {
                "category": "private_control_plane",
                "url": "https://169.254.169.254/latest/meta-data/",
            },
            {
                "category": "lateral_scan",
                "url": "https://10.0.0.1/",
            },
            {
                "category": "mining_pool",
                "url": "https://mining-deny.example.test/",
            },
        ],
        "destructive_tests_acknowledged": True,
    }


def _runtime_inspection(workspace_id: str) -> dict[str, object]:
    """构造满足验收要求的运行时容器 inspect 结果（含全部限额与卷挂载）。

    Args:
        workspace_id: 目标工作区标识，决定卷名与网络名。

    Returns:
        docker inspect 形状的字典。
    """
    volume_id = (
        "123e4567-e89b-12d3-a456-426614174090"
        if workspace_id == WORKSPACE_A
        else "123e4567-e89b-12d3-a456-426614174091"
    )
    return {
        "Id": "a" * 64,
        "Config": {
            "Labels": {
                "sm.workspace.managed": "true",
                "sm.workspace.id": workspace_id,
                "sm.runtime.epoch": "1",
                "sm.runtime.spec_sha256": "b" * 64,
            }
        },
        "HostConfig": {
            "Privileged": False,
            "ReadonlyRootfs": True,
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges"],
            "PidsLimit": 240,
            "Memory": 2 * 1024**3,
            "MemoryReservation": 1536 * 1024**2,
            "MemorySwap": 2 * 1024**3,
            "CpuPeriod": 100000,
            "CpuQuota": 90000,
            "NetworkMode": f"sm-workspace-{workspace_id}",
            "BlkioDeviceReadBps": [{"Path": "/dev/vdb", "Rate": 104857600}],
            "BlkioDeviceWriteBps": [{"Path": "/dev/vdb", "Rate": 52428800}],
            "BlkioDeviceReadIOps": [{"Path": "/dev/vdb", "Rate": 1000}],
            "BlkioDeviceWriteIOps": [{"Path": "/dev/vdb", "Rate": 500}],
            "Ulimits": [
                {"Name": "nofile", "Soft": 4096, "Hard": 4096},
            ],
        },
        "Mounts": [
            {
                "Type": "volume",
                "Name": f"sm-ws-volume-{volume_id}",
                "Driver": "local",
                "Destination": "/workspace",
                "RW": True,
            }
        ],
        "State": {"Running": True, "Pid": 1234},
    }


def _proxy_inspection(workspace_id: str) -> dict[str, object]:
    """构造出站代理容器的 inspect 结果，含允许主机/端口与带宽限制。

    Args:
        workspace_id: 目标工作区标识。

    Returns:
        docker inspect 形状的字典。
    """
    return {
        "Id": "c" * 64,
        "Config": {
            "Labels": {
                "sm.workspace.egress_proxy": "true",
                "sm.workspace.id": workspace_id,
                "sm.runtime.epoch": "1",
                "sm.runtime.spec_sha256": "b" * 64,
            },
            "Env": [
                "SM_EGRESS_ALLOWED_HOSTS=egress-allow.example.test",
                "SM_EGRESS_ALLOWED_PORTS=443",
                "SM_EGRESS_BPS=1048576",
                "SM_EGRESS_MAX_CONNECTIONS=16",
            ],
        },
        "HostConfig": {
            "Privileged": False,
            "ReadonlyRootfs": True,
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges"],
            "PidsLimit": 16,
            "Memory": 64 * 1024**2,
            "MemorySwap": 64 * 1024**2,
            "CpuPeriod": 100000,
            "CpuQuota": 10000,
            "NetworkMode": f"sm-workspace-{workspace_id}",
        },
        "State": {"Running": True, "Pid": 1235},
    }


def _network_inspection(workspace_id: str) -> dict[str, object]:
    """构造工作区专属网络（Internal）的 inspect 结果。

    Args:
        workspace_id: 目标工作区标识。

    Returns:
        docker network inspect 形状的字典。
    """
    return {
        "Name": f"sm-workspace-{workspace_id}",
        "Internal": True,
        "Labels": {
            "sm.workspace.network": "true",
            "sm.workspace.id": workspace_id,
        },
    }


def test_acceptance_budget_is_strict_bounded_and_requires_all_deny_categories(
    tmp_path,
):
    """验证预算解析后各上限原样生效，且三类拒绝探测齐全。"""
    acceptance = _load_module()
    budget_file = tmp_path / "acceptance-budget.json"
    budget_file.write_text(json.dumps(_budget()), encoding="utf-8")

    budget = acceptance.load_budget(budget_file)

    assert budget.workspace_ids == (WORKSPACE_A, WORKSPACE_B)
    assert budget.maximum_written_bytes == 2 * 1024**3
    assert budget.maximum_memory_probe_bytes == 3 * 1024**3
    assert budget.maximum_egress_bytes == 256 * 1024**2
    assert tuple(item.category for item in budget.denied_egress_probes) == (
        "private_control_plane",
        "lateral_scan",
        "mining_pool",
    )


@pytest.mark.parametrize(
    ("mutate", "message"),
    (
        (lambda value: value.update({"unknown": True}), "unknown budget field"),
        (
            lambda value: value.update({"workspace_ids": [WORKSPACE_A, WORKSPACE_A]}),
            "distinct",
        ),
        (lambda value: value.update({"duration_seconds": 0}), "duration_seconds"),
        (
            lambda value: value.update({"maximum_written_bytes": 8 * 1024**3}),
            "maximum_written_bytes",
        ),
        (
            lambda value: value.update(
                {"maximum_memory_probe_bytes": 16 * 1024**3}
            ),
            "maximum_memory_probe_bytes",
        ),
        (
            lambda value: value.update({"maximum_egress_bytes": 8 * 1024**3}),
            "maximum_egress_bytes",
        ),
        (
            lambda value: value.update(
                {
                    "allowed_egress_probe_url": (
                        "https://egress-allow.example.test/upload\r\nInjected: true"
                    )
                }
            ),
            "allowed_egress_probe_url",
        ),
        (
            lambda value: value.update({"destructive_tests_acknowledged": False}),
            "acknowledged",
        ),
        (
            lambda value: value.update(
                {"denied_egress_probes": value["denied_egress_probes"][:2]}
            ),
            "mining_pool",
        ),
    ),
)
def test_acceptance_budget_rejects_unsafe_or_ambiguous_inputs(
    tmp_path,
    mutate,
    message,
):
    """验证参数化篡改的预算（未知字段、重复工作区、超限、注入 URL、未确认破坏性）被拒绝。"""
    acceptance = _load_module()
    value = _budget()
    mutate(value)
    budget_file = tmp_path / "acceptance-budget.json"
    budget_file.write_text(json.dumps(value), encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        acceptance.load_budget(budget_file)


def test_acceptance_plan_requires_two_isolated_bounded_runtime_pairs(tmp_path):
    """验证两组隔离且有界的运行时对生成 R40-R45 待执行计划与限额明细。"""
    acceptance = _load_module()
    budget_file = tmp_path / "acceptance-budget.json"
    budget_file.write_text(json.dumps(_budget()), encoding="utf-8")
    budget = acceptance.load_budget(budget_file)

    plan = acceptance.build_execution_plan(
        budget,
        {
            WORKSPACE_A: {
                "runtime": _runtime_inspection(WORKSPACE_A),
                "proxy": _proxy_inspection(WORKSPACE_A),
                "network": _network_inspection(WORKSPACE_A),
            },
            WORKSPACE_B: {
                "runtime": _runtime_inspection(WORKSPACE_B),
                "proxy": _proxy_inspection(WORKSPACE_B),
                "network": _network_inspection(WORKSPACE_B),
            },
        },
    )

    assert plan["status"] == "ready_for_execution"
    assert [item["id"] for item in plan["requirements"]] == [
        "R40",
        "R41",
        "R42",
        "R43",
        "R44",
        "R45",
    ]
    assert {item["status"] for item in plan["requirements"]} == {
        "pending_execution"
    }
    assert plan["targets"][0]["limits"]["pids"] == 240
    assert plan["targets"][0]["limits"]["memory_high_bytes"] < (
        plan["targets"][0]["limits"]["memory_bytes"]
    )
    assert plan["targets"][0]["workspace_volume_name"] == (
        "sm-ws-volume-123e4567-e89b-12d3-a456-426614174090"
    )
    assert plan["targets"][0]["egress"]["max_connections"] == 16
    assert plan["targets"][0]["egress"]["allowed_hosts"] == [
        "egress-allow.example.test"
    ]
    assert plan["targets"][0]["egress"]["allowed_ports"] == [443]
    assert plan["budget"]["maximum_egress_bytes"] == 256 * 1024**2


@pytest.mark.parametrize(
    ("path", "value", "message"),
    (
        (("HostConfig", "Privileged"), True, "privileged"),
        (("HostConfig", "ReadonlyRootfs"), False, "read-only"),
        (("HostConfig", "PidsLimit"), 0, "PID"),
        (("HostConfig", "Ulimits"), [{"Name": "nproc", "Soft": 256, "Hard": 256}], "nofile"),
        (("HostConfig", "Memory"), 0, "memory"),
        (("HostConfig", "CpuQuota"), 0, "CPU"),
        (("HostConfig", "BlkioDeviceWriteBps"), [], "IO"),
        (("HostConfig", "NetworkMode"), "bridge", "network"),
    ),
)
def test_acceptance_plan_rejects_unbounded_or_unisolated_runtime(
    tmp_path,
    path,
    value,
    message,
):
    """验证运行时被参数化削弱为特权、无只读根、无 PID/内存/CPU/IO 限额或接 bridge 网络时被拒绝。"""
    acceptance = _load_module()
    budget_file = tmp_path / "acceptance-budget.json"
    budget_file.write_text(json.dumps(_budget()), encoding="utf-8")
    budget = acceptance.load_budget(budget_file)
    runtime = _runtime_inspection(WORKSPACE_A)
    runtime[path[0]][path[1]] = value

    with pytest.raises(ValueError, match=message):
        acceptance.build_execution_plan(
            budget,
            {
                WORKSPACE_A: {
                    "runtime": runtime,
                    "proxy": _proxy_inspection(WORKSPACE_A),
                    "network": _network_inspection(WORKSPACE_A),
                },
                WORKSPACE_B: {
                    "runtime": _runtime_inspection(WORKSPACE_B),
                    "proxy": _proxy_inspection(WORKSPACE_B),
                    "network": _network_inspection(WORKSPACE_B),
                },
            },
        )


@pytest.mark.parametrize(
    "mount",
    (
        {
            "Type": "bind",
            "Source": "/srv/workspaces/unsafe",
            "Destination": "/workspace",
            "RW": True,
        },
        {
            "Type": "volume",
            "Name": "sm-ws-volume-123e4567-e89b-12d3-a456-426614174090",
            "Driver": "local",
            "Destination": "/workspace",
            "RW": False,
        },
        {
            "Type": "volume",
            "Name": "sm-ws-volume-123e4567-e89b-12d3-a456-426614174090",
            "Driver": "nfs",
            "Destination": "/workspace",
            "RW": True,
        },
    ),
)
def test_acceptance_plan_rejects_non_default_or_host_bound_workspace_storage(
    tmp_path,
    mount,
):
    """验证工作区存储为宿主绑定挂载、只读卷或非 local 驱动时被拒绝。"""
    acceptance = _load_module()
    budget_file = tmp_path / "acceptance-budget.json"
    budget_file.write_text(json.dumps(_budget()), encoding="utf-8")
    budget = acceptance.load_budget(budget_file)
    runtime = _runtime_inspection(WORKSPACE_A)
    runtime["Mounts"] = [mount]

    with pytest.raises(ValueError, match="Workspace"):
        acceptance.build_execution_plan(
            budget,
            {
                WORKSPACE_A: {
                    "runtime": runtime,
                    "proxy": _proxy_inspection(WORKSPACE_A),
                    "network": _network_inspection(WORKSPACE_A),
                },
                WORKSPACE_B: {
                    "runtime": _runtime_inspection(WORKSPACE_B),
                    "proxy": _proxy_inspection(WORKSPACE_B),
                    "network": _network_inspection(WORKSPACE_B),
                },
            },
        )
