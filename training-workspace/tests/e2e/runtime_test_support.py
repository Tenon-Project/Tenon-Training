from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import shutil
import uuid
from datetime import timedelta
from pathlib import Path

import pytest


WORKSPACE_ID = "123e4567-e89b-12d3-a456-426614174001"
PROJECT_ID = "123e4567-e89b-12d3-a456-426614174002"
HOST_ID = "123e4567-e89b-12d3-a456-426614174004"
PLACEMENT_ID = "123e4567-e89b-12d3-a456-426614174005"
LEASE_ID = "123e4567-e89b-12d3-a456-426614174006"
IMAGE_DIGEST = "sha256:" + "a" * 64
AGENT_DIGEST = "sha256:" + "b" * 64


@pytest.fixture
def ipc_root():
    path = Path("/tmp") / f"smipc-{uuid.uuid4().hex[:12]}"
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def runtime_spec_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema_version": 2,
        "workspace_id": WORKSPACE_ID,
        "owner_user_id": 42,
        "project_id": PROJECT_ID,
        "image_digest": IMAGE_DIGEST,
        "resources": {
            "cpu_millicores": 2000,
            "cpu_weight": 100,
            "memory_high_bytes": 3 * 1024**3,
            "memory_max_bytes": 4 * 1024**3,
            "memory_swap_max_bytes": 0,
            "pids_max": 512,
            "nofile_max": 4096,
            "max_runtime_seconds": 12 * 3600,
        },
        "volume": {
            "volume_ref": f"workspace-volume://{WORKSPACE_ID}",
            "storage_mode": "node_local",
            "bytes_logical_limit": 20 * 1024**3,
            "inodes_logical_limit": 500_000,
            "single_file_bytes": 4 * 1024**3,
            "tmpfs_bytes": 512 * 1024**2,
            "uid": 1000,
            "gid": 1000,
        },
        "io": {
            "read_bps": 100 * 1024**2,
            "write_bps": 50 * 1024**2,
            "read_iops": 5000,
            "write_iops": 2500,
        },
        "network": {
            "egress_bps": 20 * 1024**2,
            "max_connections": 256,
            "dns_policy": "allowlist",
            "allowed_hosts": ["git.panel.example.com", "panel.example.com"],
            "allowed_ports": [443],
        },
        "secret_files": [
            {
                "secret_ref": "workspace-secret://workspace-capability",
                "mount_path": "/run/secrets/workspace-capability",
                "mode": 0o400,
            },
            {
                "secret_ref": "workspace-secret://workspace-git-key",
                "mount_path": "/run/secrets/workspace-git/id_ed25519",
                "mode": 0o400,
            },
            {
                "secret_ref": "workspace-secret://workspace-git-known-hosts",
                "mount_path": "/run/secrets/workspace-git/known_hosts",
                "mode": 0o400,
            },
        ],
        "environment": {
            "SM_RUNTIME_IDLE_TIMEOUT_SECONDS": "1800",
        },
        "plugin_environment": {},
        "container_port": 3000,
        "base_path": "/",
        "image_pull_policy": "if_not_present",
    }
    payload.update(overrides)
    return payload


def lease_payload(
    *,
    epoch: int = 7,
    lease_id: str = LEASE_ID,
    placement_version: int = 3,
) -> dict[str, object]:
    return {
        "lease_id": lease_id,
        "workspace_id": WORKSPACE_ID,
        "placement_id": PLACEMENT_ID,
        "placement_version": placement_version,
        "host_id": HOST_ID,
        "runtime_id": f"runtime-{epoch:04d}",
        "holder_gateway_id": "gateway-a",
        "fencing_epoch": epoch,
        "state": "acquiring",
        "issued_at": 1_752_355_200,
        "renewed_at": 1_752_355_200,
        "expires_at": 1_752_355_380,
        "config_version": 1,
    }


def start_payload(
    *,
    epoch: int = 7,
    lease_id: str = LEASE_ID,
    placement_version: int = 3,
    idempotency_key: str = "agent-start-0001",
    spec: dict[str, object] | None = None,
) -> dict[str, object]:
    runtime_spec = copy.deepcopy(spec or runtime_spec_payload())
    canonical = json.dumps(
        runtime_spec,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    return {
        "request_id": str(uuid.uuid4()),
        "idempotency_key": idempotency_key,
        "lease": lease_payload(
            epoch=epoch,
            lease_id=lease_id,
            placement_version=placement_version,
        ),
        "spec": runtime_spec,
        "spec_sha256": hashlib.sha256(canonical).hexdigest(),
    }


def ipc_request(
    *,
    message_type: str,
    payload: object,
    nonce: str | None = None,
    deadline: int = 1_752_355_205_000,
    lease_id: str = LEASE_ID,
    fencing_epoch: int = 7,
) -> dict[str, object]:
    return {
        "workspace_id": WORKSPACE_ID,
        "lease_id": lease_id,
        "fencing_epoch": fencing_epoch,
        "nonce": nonce or str(uuid.uuid4()),
        "deadline": deadline,
        "type": message_type,
        "payload": payload,
    }


async def write_message(writer: asyncio.StreamWriter, value: object) -> None:
    writer.write(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
        + b"\n"
    )
    await writer.drain()


async def read_message(reader: asyncio.StreamReader) -> dict[str, object]:
    raw = await asyncio.wait_for(reader.readline(), timeout=2)
    assert raw.endswith(b"\n")
    value = json.loads(raw)
    assert isinstance(value, dict)
    return value


def capability_payload() -> dict[str, object]:
    return {
        "schema_version": 1,
        "contract": "runtime.v1",
        "host_id": HOST_ID,
        "host_instance_id": str(uuid.uuid4()),
        "agent_version": "1.0.0",
        "agent_digest": AGENT_DIGEST,
        "architecture": "x86_64",
        "challenge": "challenge-0123456789abcdef0123456789abcdef",
        "reported_at": 1_752_355_200,
        "container": True,
        "non_root": True,
        "cgroup_v2": True,
        "disk_hard_quota": True,
        "inode_quota": True,
        "io_limit": True,
        "network_namespace": True,
        "reverse_proxy": True,
        "reverse_tunnel": True,
        "storage_modes": ["node_local", "shared"],
    }


def create_inventory_host(
    *,
    host_kind: str = "dedicated",
    architecture: str = "x86_64",
    hostile: bool = True,
    status: str = "ready",
    draining: bool = False,
    probe_expired: bool = False,
    labels: dict[str, str] | None = None,
    running_count: int = 0,
    starting_count: int = 0,
    allocated_cpu_millicores: int = 0,
    allocated_memory_bytes: int = 0,
    allocated_disk_bytes: int = 0,
):
    from django.utils import timezone

    from src.apps.core.runtime_control.models import RuntimeHost

    host_id = uuid.uuid4()
    host_instance_id = uuid.uuid4()
    now = timezone.now()
    capabilities = capability_payload()
    capabilities.update(
        {
            "host_id": str(host_id),
            "host_instance_id": str(host_instance_id),
            "architecture": architecture,
        }
    )
    if not hostile:
        capabilities["disk_hard_quota"] = False
        capabilities["inode_quota"] = False
        capabilities["io_limit"] = False
    host = RuntimeHost(
        id=host_id,
        display_name="host-" + host_id.hex[:8],
        host_kind=host_kind,
        host_instance_id=host_instance_id,
        status=status,
        architecture=architecture,
        labels=labels or {},
        capabilities=capabilities,
        storage_modes=["node_local", "shared"],
        agent_version="1.0.0",
        agent_digest=AGENT_DIGEST,
        control_endpoint_ref=f"runtime-control://{host_id}",
        capability_verified_at=now - timedelta(minutes=1),
        probe_expires_at=(
            now - timedelta(seconds=1)
            if probe_expired
            else now + timedelta(minutes=10)
        ),
        last_seen_at=now,
        cpu_capacity_millicores=8000,
        memory_capacity_bytes=16 * 1024**3,
        disk_capacity_bytes=100 * 1024**3,
        allocated_cpu_millicores=allocated_cpu_millicores,
        allocated_memory_bytes=allocated_memory_bytes,
        allocated_disk_bytes=allocated_disk_bytes,
        max_running=4,
        max_starting=2,
        running_count=running_count,
        starting_count=starting_count,
        draining=draining,
    )
    host.full_clean()
    host.save()
    return host


def create_pool(
    *,
    target_kind: str = "dedicated_hosts",
    security_mode: str = "hostile_multi_tenant",
    **overrides: object,
):
    from src.apps.core.runtime_control.models import RuntimePool

    values: dict[str, object] = {
        "name": "pool-" + uuid.uuid4().hex[:8],
        "target_kind": target_kind,
        "architectures": ["x86_64"],
        "label_selector": {"workspace": "enabled"},
        "security_mode": security_mode,
        "storage_mode": "node_local",
        "allowed_image_digests": [IMAGE_DIGEST],
        "cpu_capacity_millicores": 16_000,
        "memory_capacity_bytes": 32 * 1024**3,
        "disk_capacity_bytes": 200 * 1024**3,
        "max_running": 8,
        "max_starting": 4,
    }
    values.update(overrides)
    pool = RuntimePool(**values)
    pool.full_clean()
    pool.save()
    return pool


def create_runtime_inventory():
    from src.apps.core.runtime_control.models import RuntimePoolHostMembership

    pool = create_pool()
    host = create_inventory_host(labels={"workspace": "enabled"})
    RuntimePoolHostMembership.objects.create(pool=pool, host=host)
    return pool, host


class FakeGateway:
    def __init__(self) -> None:
        self.starts: list[dict[str, object]] = []
        self.stops: list[dict[str, object]] = []
        self.renewals: list[dict[str, object]] = []
        self.stop_notices: list[dict[str, object]] = []
        self.fail_renew = False
        self.fail_stop_notice = False
        self.forced_with_unsaved_risk = False
        self.stop_notice_result = True

    def start(self, payload):
        self.starts.append(payload)
        return {"status": "running"}

    def stop(self, payload):
        self.stops.append(payload)
        return {
            "status": "stopped",
            "forced_with_unsaved_risk": self.forced_with_unsaved_risk,
        }

    def renew(self, payload):
        self.renewals.append(payload)
        if self.fail_renew:
            raise RuntimeError("renew failed")
        return {"status": "renewed"}

    def stop_notice(self, payload):
        self.stop_notices.append(payload)
        if self.fail_stop_notice:
            raise RuntimeError("stop notice gateway failed")
        command = payload["command"]
        return {
            "status": "notified",
            "notified": self.stop_notice_result,
            "workspace_id": command["workspace_id"],
            "lease_id": command["lease_id"],
            "fencing_epoch": command["fencing_epoch"],
            "placement_version": command["placement_version"],
        }
